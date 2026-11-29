"""Offline perp margin-tier calibration, cascade bad-debt stress and collateral haircuts.

Research and risk-parameter modelling only: nothing here sends, signs or sizes
real orders. Inputs are anonymous aggregate notional buckets and public book
statistics; any individual customer, wallet, order or credential key is a hard
Three-Plane Isolation refusal.

Book model (one side, USD notional x walked from the touch). The terminal
price move is piecewise linear: tick/mark at x = 0, +1 % at the 1 % depth,
+5 % at the 5 % depth, and the same slope beyond. The liquidation cost of a
position N is the integral of that curve over [0, N].

Margin tiers. Tier k covers notional (cap_{k-1}, cap_k]. Its marginal
maintenance rate is ceil(max(slip(cap_k) + jump_buffer, floor_mmr)), carried
forward so it never falls. The maintenance requirement is
N * mmr_k - deduction_k with deduction_{k+1} = deduction_k + cap_k * (mmr_{k+1} - mmr_k),
so the requirement is continuous and convex in N and is never below
liquidation cost + jump_buffer * N. Max leverage is floor(1 / (2 * mmr_k))
capped by the venue cap, and IMR = 1 / max leverage, so IMR >= 2 * MMR > MMR.

Cascade stress. A signed shock s moves the mark to P0 * (1 + s). Crossed
buckets liquidate in waves. After each wave the move becomes
s + impact_coeff * (short_liquidated - long_liquidated) / depth_5pct and the wave
fills at that price. The default impact_coeff of 0.05 matches the book model
(one 5 %-depth of notional moves the price 5 %). A bucket at leverage L has bankruptcy price
P0 * (1 -/+ 1 / L) for long/short; fills beyond it are bad debt. Bad debt
draws the insurance fund first and any remainder is socialised through ADL,
so drawdown + adl == bad debt exactly.

Collateral weight = 1 - (base + depeg + liquidity + wrong-way haircut), clamped to
[0, 1]. A depeg of at least 200 bp, a stale quote or a corrupt quote gives weight 0.

Money uses decimal.Decimal under an isolated high-precision context. Every
public entry point takes an explicit ``now_ms``; nothing reads the wall clock.
"""
from __future__ import annotations

import argparse
import hmac
import json
import os
import re
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, fields, is_dataclass, replace
from decimal import (
    ROUND_CEILING, ROUND_FLOOR, Context, Decimal, DivisionByZero, InvalidOperation,
    Overflow, localcontext,
)
from hashlib import sha256
from pathlib import Path

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
THREE_PLANE_ISOLATED = True
SCHEMA = "apex.margin_tier.v1"

__all__ = [
    "PAPER_SHADOW_ONLY", "LIVE_ORDER_CAPABLE", "THREE_PLANE_ISOLATED", "SCHEMA",
    "DEFAULT_SHOCKS", "SURVIVAL_GRADES", "ThreePlaneIsolationError", "StaleInputError",
    "MarginCalibrationError", "AssetLiquidityProfile", "MarginRiskConfig", "MarginTier",
    "MarginCalibration", "AggregateOIBucket", "CascadeScenario", "CascadeStressReport",
    "CollateralAssetSpec", "CollateralConfig", "CollateralHaircut", "calibrate_margin_tiers",
    "maintenance_requirement_usd", "initial_requirement_usd", "liquidation_cost_usd",
    "simulate_cascade_bad_debt", "compute_collateral_haircuts", "build_margin_tier_snapshot",
    "verify_margin_tier_snapshot", "margin_tier_digest_series", "mask_addresses", "main",
    "assess_tier_cliff_proximity", "apply_mesh_leverage_haircut", "extract_margin_tier_mesh_signal",
]

_CTX = Context(prec=60, traps=[InvalidOperation, DivisionByZero, Overflow])
_ZERO = Decimal(0)
_ONE = Decimal(1)
_BP = Decimal(10_000)
_ONE_PCT = Decimal("0.01")
_FIVE_PCT = Decimal("0.05")
_RATE_STEP = Decimal("0.000001")
_IMR_STEP = Decimal("0.00000001")
_HAIRCUT_STEP = Decimal("0.00000001")
_USD = Decimal(1)
_CENT = Decimal("0.01")
_MOVE_STEP = Decimal("0.0000000001")
_DAY_MS = 86_400_000
_HOUR_MS = 3_600_000
_MAX_EPOCH_MS = 253_402_300_799_999
_MAX_BUCKETS = 10_000
_MOVE_FLOOR = Decimal("-0.99")
_MOVE_CEILING = Decimal(10)

DEFAULT_SHOCKS: tuple[Decimal, ...] = tuple(
    Decimal(s) for s in ("-0.10", "-0.20", "-0.35", "-0.50", "0.20", "0.35", "0.50")
)
SURVIVAL_GRADES: tuple[str, ...] = ("SAFE", "WATCH", "REDUCE_CAPS", "EMERGENCY_DELEVERAGE")

_ADDRESS = re.compile(r"0x[a-fA-F0-9]{40}")
_IDENTIFIER = re.compile(r"[A-Za-z0-9_.:/-]{1,96}")
_DECIMAL_TEXT = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
_FORBIDDEN_KEYS = frozenset({
    "customerid", "customer", "customers", "customername", "customeremail", "customerwallet",
    "userid", "user", "users", "username", "useraddress", "userpositions", "userorders",
    "walletaddress", "wallet", "wallets", "address", "accountid", "account", "accounts",
    "subaccount", "subaccountid", "traderid", "trader", "clientid", "clientorders",
    "clientorderid", "cloid", "orderid", "orders", "positions", "privatekey", "apikey",
    "apisecret", "secret", "secretkey", "seed", "seedphrase", "mnemonic", "password",
    "passphrase", "token", "accesstoken", "refreshtoken", "sessiontoken", "authorization",
    "credential", "credentials", "signingkey", "email", "phone", "phonenumber", "ipaddress",
    "fullname", "firstname", "lastname", "ssn", "pii", "kyc",
})


class ThreePlaneIsolationError(ValueError):
    """Input carried individual customer, wallet, order or credential data."""


class StaleInputError(ValueError):
    """A quote is older than the allowed age or dated after ``now_ms``."""


class MarginCalibrationError(ValueError):
    """The asset cannot be given a safe tier schedule under the risk budget."""


@dataclass(frozen=True, slots=True)
class AssetLiquidityProfile:
    symbol: str
    mark_price: object
    l2_depth_1pct_usd: object
    l2_depth_5pct_usd: object
    daily_volume_usd: object
    sigma_1d: object
    max_1h_jump_pct: object
    oracle_cadence_ms: int
    tick_size: object
    timestamp_ms: int


@dataclass(frozen=True, slots=True)
class MarginRiskConfig:
    insurance_fund_usd: object
    target_liquidation_horizon_min: int = 15
    max_bad_debt_ratio: object = Decimal("0.25")
    max_leverage_cap: int = 50
    floor_mmr: object = Decimal("0.005")
    tier_count: int = 5
    vol_z: object = Decimal(3)
    max_participation_rate: object = Decimal("0.10")
    stress_liquidation_fraction: object = Decimal("0.25")
    max_quote_age_ms: int = 60_000


@dataclass(frozen=True, slots=True)
class MarginTier:
    tier_index: int
    notional_floor_usd: Decimal
    notional_cap_usd: Decimal
    max_leverage: int
    initial_margin_rate: Decimal
    maintenance_margin_rate: Decimal
    maintenance_deduction_usd: Decimal
    initial_deduction_usd: Decimal
    liquidation_slippage_rate: Decimal


@dataclass(frozen=True, slots=True)
class MarginCalibration:
    symbol: str
    timestamp_ms: int
    jump_buffer: Decimal
    bad_debt_budget_usd: Decimal
    max_single_position_usd: Decimal
    max_position_liquidation_cost_usd: Decimal
    recommended_oi_cap_usd: Decimal
    liquidation_capacity_usd: Decimal
    binding_constraint: str
    tiers: tuple[MarginTier, ...]


@dataclass(frozen=True, slots=True)
class AggregateOIBucket:
    side: str
    liquidation_price: object
    notional_usd: object
    effective_leverage: object


@dataclass(frozen=True, slots=True)
class CascadeScenario:
    shock_pct: Decimal
    final_shock_pct: Decimal
    iterations: int
    converged: bool
    initial_liquidated_usd: Decimal
    cascade_liquidated_usd: Decimal
    total_liquidated_usd: Decimal
    long_liquidated_usd: Decimal
    short_liquidated_usd: Decimal
    gross_bad_debt_usd: Decimal
    insurance_fund_drawdown_usd: Decimal
    insurance_fund_remaining_usd: Decimal
    adl_triggered: bool
    adl_socialized_loss_usd: Decimal
    survival_grade: str


@dataclass(frozen=True, slots=True)
class CascadeStressReport:
    symbol: str
    insurance_fund_usd: Decimal
    total_oi_usd: Decimal
    long_oi_usd: Decimal
    short_oi_usd: Decimal
    worst_survival_grade: str
    worst_shock_pct: Decimal | None
    max_gross_bad_debt_usd: Decimal
    scenarios: tuple[CascadeScenario, ...]


@dataclass(frozen=True, slots=True)
class CollateralAssetSpec:
    asset: str
    spot_price: object
    peg_target: object
    depeg_bps: object
    sigma_1d: object
    l2_depth_2pct_usd: object
    is_stablecoin: bool
    correlation_to_exposure: object
    timestamp_ms: int


@dataclass(frozen=True, slots=True)
class CollateralConfig:
    liquidation_horizon_days: object = Decimal(2)
    confidence_z: object = Decimal("2.33")
    stable_base_floor: object = Decimal("0.005")
    volatile_base_floor: object = Decimal("0.05")
    depeg_watch_bps: object = Decimal(10)
    depeg_multiplier: object = Decimal(3)
    depeg_zero_bps: object = Decimal(200)
    wrong_way_coeff: object = Decimal(1)
    reference_posted_usd: object = Decimal(1_000_000)
    max_quote_age_ms: int = 60_000


@dataclass(frozen=True, slots=True)
class CollateralHaircut:
    asset: str
    status: str
    effective_depeg_bps: Decimal
    base_haircut: Decimal
    depeg_haircut: Decimal
    liquidity_haircut: Decimal
    wrong_way_haircut: Decimal
    total_haircut: Decimal
    collateral_weight: Decimal


# --------------------------------------------------------------------------- validation


def _norm_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.lower())


def mask_addresses(value: str) -> str:
    """Mask every 0x-prefixed 40-hex address to ``0xabcd...wxyz``."""
    return _ADDRESS.sub(lambda m: m[0][:6] + "..." + m[0][-4:], value)


def _refuse_pii(value: object, *, forbid_addresses: bool = False) -> None:
    """Walk mappings/sequences; refuse forbidden keys (and raw addresses if asked)."""
    pending, seen = [value], set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if is_dataclass(current) and not isinstance(current, type):
            current = {f.name: getattr(current, f.name) for f in fields(current)}
        if isinstance(current, Mapping):
            for key, item in current.items():
                if not isinstance(key, str):
                    raise ThreePlaneIsolationError("non-string key in aggregate input")
                if _norm_key(key) in _FORBIDDEN_KEYS:
                    raise ThreePlaneIsolationError(
                        "Three-Plane Isolation: individual customer/wallet/order/credential "
                        "keys are refused; supply anonymous aggregate buckets only")
                pending.append(item)
        elif isinstance(current, (list, tuple)):
            pending.extend(current)
        elif forbid_addresses and isinstance(current, str) and _ADDRESS.search(current):
            raise ThreePlaneIsolationError("Three-Plane Isolation: wallet address in aggregate input")


def _record(value: object, model, *, allow_defaults: bool = False) -> dict:
    if isinstance(value, model):
        return {f.name: getattr(value, f.name) for f in fields(model)}
    if not isinstance(value, Mapping):
        raise ValueError(f"expected {model.__name__} or a mapping")
    _refuse_pii(value)
    names = {f.name for f in fields(model)}
    extra = set(value) - names
    if extra:
        raise ValueError(f"unknown {model.__name__} fields: {sorted(extra)}")
    if not allow_defaults and set(value) != names:
        raise ValueError(f"missing {model.__name__} fields: {sorted(names - set(value))}")
    try:
        built = model(**value)  # dataclass defaults fill optional config fields
        return {f.name: getattr(built, f.name) for f in fields(model)}
    except TypeError:
        raise ValueError(f"invalid {model.__name__} fields") from None


def _decimal(value: object, name: str) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{name} must be a finite decimal")
    if isinstance(value, float):
        value = repr(value)
    if isinstance(value, str):
        if len(value) > 96 or not _DECIMAL_TEXT.fullmatch(value.strip()):
            raise ValueError(f"{name} must be a finite decimal")
        value = value.strip()
    elif not isinstance(value, (Decimal, int)):
        raise ValueError(f"{name} must be a finite decimal")
    try:
        number = Decimal(value)
    except (InvalidOperation, ValueError):
        raise ValueError(f"{name} must be a finite decimal") from None
    if not number.is_finite():
        raise ValueError(f"{name} must be a finite decimal")
    if number and (number.adjusted() > 30 or number.adjusted() < -30):
        raise ValueError(f"{name} is outside the supported scale")
    return +number


def _positive(value: object, name: str) -> Decimal:
    number = _decimal(value, name)
    if number <= 0:
        raise ValueError(f"{name} must be positive")
    return number


def _bounded(value: object, name: str, low: Decimal, high: Decimal, *,
             low_open: bool = False) -> Decimal:
    number = _decimal(value, name)
    if number > high or number < low or (low_open and number == low):
        raise ValueError(f"{name} is outside [{low}, {high}]")
    return number


def _integer(value: object, name: str, low: int, high: int) -> int:
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"{name} must be an integer in [{low}, {high}]")
    return value


def _identifier(value: object, name: str) -> str:
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise ValueError(f"{name} must be an opaque identifier")
    return value


def _fresh(timestamp_ms: object, now_ms: int | None, max_age_ms: int, name: str) -> int:
    ts = _integer(timestamp_ms, f"{name}.timestamp_ms", 0, _MAX_EPOCH_MS)
    if now_ms is not None:
        if ts > now_ms:
            raise StaleInputError(f"{name} is dated after now_ms")
        if now_ms - ts > max_age_ms:
            raise StaleInputError(f"{name} is stale")
    return ts


def _now(now_ms: object) -> int:
    return _integer(now_ms, "now_ms", 0, _MAX_EPOCH_MS)


@dataclass(frozen=True, slots=True)
class _Profile:
    symbol: str
    mark: Decimal
    d1: Decimal
    d5: Decimal
    volume: Decimal
    sigma: Decimal
    jump: Decimal
    oracle_ms: int
    tick: Decimal
    ts: int


def _profile(raw: object, now_ms: int | None, max_age_ms: int) -> _Profile:
    row = _record(raw, AssetLiquidityProfile)
    p = _Profile(
        symbol=_identifier(row["symbol"], "symbol"),
        mark=_positive(row["mark_price"], "mark_price"),
        d1=_positive(row["l2_depth_1pct_usd"], "l2_depth_1pct_usd"),
        d5=_positive(row["l2_depth_5pct_usd"], "l2_depth_5pct_usd"),
        volume=_positive(row["daily_volume_usd"], "daily_volume_usd"),
        sigma=_bounded(row["sigma_1d"], "sigma_1d", _ZERO, Decimal(5), low_open=True),
        jump=_bounded(row["max_1h_jump_pct"], "max_1h_jump_pct", _ZERO, _ONE, low_open=True),
        oracle_ms=_integer(row["oracle_cadence_ms"], "oracle_cadence_ms", 1, _HOUR_MS),
        tick=_positive(row["tick_size"], "tick_size"),
        ts=_fresh(row["timestamp_ms"], now_ms, max_age_ms, "profile"),
    )
    if p.d5 <= p.d1:
        raise ValueError("l2_depth_5pct_usd must exceed l2_depth_1pct_usd")
    if p.tick >= p.mark * _ONE_PCT:
        raise ValueError("tick_size must be below 1% of mark_price")
    return p


@dataclass(frozen=True, slots=True)
class _Risk:
    insurance: Decimal
    horizon_min: int
    bad_debt_ratio: Decimal
    lev_cap: int
    floor_mmr: Decimal
    tiers: int
    vol_z: Decimal
    participation: Decimal
    stress_fraction: Decimal
    max_age_ms: int


def _risk(raw: object) -> _Risk:
    row = _record(raw, MarginRiskConfig, allow_defaults=True)
    return _Risk(
        insurance=_positive(row["insurance_fund_usd"], "insurance_fund_usd"),
        horizon_min=_integer(row["target_liquidation_horizon_min"],
                             "target_liquidation_horizon_min", 1, 1440),
        bad_debt_ratio=_bounded(row["max_bad_debt_ratio"], "max_bad_debt_ratio", _ZERO, _ONE,
                                low_open=True),
        lev_cap=_integer(row["max_leverage_cap"], "max_leverage_cap", 1, 200),
        floor_mmr=_bounded(row["floor_mmr"], "floor_mmr", _ZERO, Decimal("0.25"), low_open=True),
        tiers=_integer(row["tier_count"], "tier_count", 1, 12),
        vol_z=_bounded(row["vol_z"], "vol_z", _ZERO, Decimal(10), low_open=True),
        participation=_bounded(row["max_participation_rate"], "max_participation_rate", _ZERO,
                               _ONE),
        stress_fraction=_bounded(row["stress_liquidation_fraction"],
                                 "stress_liquidation_fraction", _ZERO, _ONE, low_open=True),
        max_age_ms=_integer(row["max_quote_age_ms"], "max_quote_age_ms", 1, _DAY_MS),
    )


# --------------------------------------------------------------------------- tier calibration


def _ceil(value: Decimal, step: Decimal) -> Decimal:
    return value.quantize(step, rounding=ROUND_CEILING)


def _floor(value: Decimal, step: Decimal) -> Decimal:
    return value.quantize(step, rounding=ROUND_FLOOR)


def _slip(p: _Profile, x: Decimal) -> Decimal:
    """Terminal price move after walking USD notional ``x`` of book."""
    tick_rate = p.tick / p.mark
    if x <= p.d1:
        return tick_rate + _ONE_PCT * x / p.d1
    return tick_rate + _ONE_PCT + (_FIVE_PCT - _ONE_PCT) * (x - p.d1) / (p.d5 - p.d1)


def _cost(p: _Profile, x: Decimal) -> Decimal:
    """USD cost of liquidating ``x``: the integral of the terminal move over [0, x]."""
    tick_rate = p.tick / p.mark
    if x <= p.d1:
        return tick_rate * x + _ONE_PCT * x * x / (2 * p.d1)
    beyond = x - p.d1
    return (tick_rate * x + _ONE_PCT * p.d1 / 2 + _ONE_PCT * beyond
            + (_FIVE_PCT - _ONE_PCT) * beyond * beyond / (2 * (p.d5 - p.d1)))


def _jump_buffer(p: _Profile, r: _Risk) -> Decimal:
    exposure_ms = r.horizon_min * 60_000 + p.oracle_ms
    diffusive = r.vol_z * p.sigma * (Decimal(exposure_ms) / _DAY_MS).sqrt()
    jump = p.jump * min(_ONE, Decimal(exposure_ms) / _HOUR_MS)
    return max(diffusive, jump)


def _calibrate(p: _Profile, r: _Risk) -> MarginCalibration:
    budget = r.bad_debt_ratio * r.insurance
    hi = int(_floor(p.d5, _USD))
    if hi < 1 or _cost(p, _ONE) > budget:
        raise MarginCalibrationError("bad-debt budget cannot absorb a one-dollar liquidation")
    if _cost(p, Decimal(hi)) <= budget:
        max_pos, binding = hi, "L2_DEPTH_5PCT"
    else:
        lo = 1  # invariant: cost(lo) <= budget < cost(hi)
        while hi - lo > 1:
            mid = (lo + hi) // 2
            if _cost(p, Decimal(mid)) <= budget:
                lo = mid
            else:
                hi = mid
        max_pos, binding = lo, "BAD_DEBT_BUDGET"
    if max_pos < 2 ** (r.tiers - 1):
        raise MarginCalibrationError("max position too small for the requested tier count")

    jump = _jump_buffer(p, r)
    caps = [Decimal(max_pos >> (r.tiers - k)) for k in range(1, r.tiers + 1)]
    tiers: list[MarginTier] = []
    floor_usd = _ZERO
    mmr_prev = imr_prev = _ZERO
    mded = ided = _ZERO
    for index, cap in enumerate(caps, start=1):
        slip = _slip(p, cap)
        mmr = max(_ceil(max(slip + jump, r.floor_mmr), _RATE_STEP), mmr_prev)
        if mmr >= Decimal("0.5"):
            raise MarginCalibrationError("maintenance margin would reach 50%: asset not listable")
        leverage = min(r.lev_cap, int((_ONE / (2 * mmr)).to_integral_value(rounding=ROUND_FLOOR)))
        imr = max(_ceil(_ONE / leverage, _IMR_STEP), imr_prev)
        if tiers:
            mded += floor_usd * (mmr - mmr_prev)
            ided += floor_usd * (imr - imr_prev)
        tiers.append(MarginTier(index, floor_usd, cap, leverage, imr, mmr, mded, ided,
                                _ceil(slip, _RATE_STEP)))
        floor_usd, mmr_prev, imr_prev = cap, mmr, imr

    horizon_volume = p.volume * r.horizon_min / 1440
    capacity = p.d5 + r.participation * horizon_volume
    oi_cap = max(_floor(capacity / r.stress_fraction, _USD), Decimal(max_pos))
    return MarginCalibration(
        symbol=p.symbol, timestamp_ms=p.ts, jump_buffer=_ceil(jump, _RATE_STEP),
        bad_debt_budget_usd=budget, max_single_position_usd=Decimal(max_pos),
        max_position_liquidation_cost_usd=_ceil(_cost(p, Decimal(max_pos)), Decimal("0.01")),
        recommended_oi_cap_usd=oi_cap, liquidation_capacity_usd=_floor(capacity, _USD),
        binding_constraint=binding, tiers=tuple(tiers),
    )


def calibrate_margin_tiers(profile, risk_config, *, now_ms: int) -> MarginCalibration:
    """Derive stepped, continuous margin tiers plus OI and single-position caps."""
    with localcontext(_CTX):
        now = _now(now_ms)
        r = _risk(risk_config)
        return _calibrate(_profile(profile, now, r.max_age_ms), r)


def _tier_for(calibration: MarginCalibration, notional: object) -> tuple[Decimal, MarginTier | None]:
    n = _decimal(notional, "notional_usd")
    if n < 0:
        raise ValueError("notional_usd must be non-negative")
    if n == 0:
        return n, None
    for tier in calibration.tiers:
        if n <= tier.notional_cap_usd:
            return n, tier
    raise ValueError("notional exceeds max_single_position_usd")


def maintenance_requirement_usd(calibration: MarginCalibration, notional_usd) -> Decimal:
    """N * MMR_k - deduction_k for the tier holding N (continuous across tiers)."""
    with localcontext(_CTX):
        n, tier = _tier_for(calibration, notional_usd)
        return _ZERO if tier is None else n * tier.maintenance_margin_rate - tier.maintenance_deduction_usd


def initial_requirement_usd(calibration: MarginCalibration, notional_usd) -> Decimal:
    """N * IMR_k - initial deduction_k for the tier holding N."""
    with localcontext(_CTX):
        n, tier = _tier_for(calibration, notional_usd)
        return _ZERO if tier is None else n * tier.initial_margin_rate - tier.initial_deduction_usd


def liquidation_cost_usd(profile, notional_usd, *, now_ms: int | None = None,
                         max_quote_age_ms: int = 60_000) -> Decimal:
    """Model cost of walking ``notional_usd`` through one side of the book."""
    with localcontext(_CTX):
        p = _profile(profile, None if now_ms is None else _now(now_ms), max_quote_age_ms)
        n = _decimal(notional_usd, "notional_usd")
        if n < 0:
            raise ValueError("notional_usd must be non-negative")
        return _cost(p, n)


# --------------------------------------------------------------------------- cascade stress


@dataclass(frozen=True, slots=True)
class _Bucket:
    is_long: bool
    liq: Decimal
    notional: Decimal
    bankrupt: Decimal


def _buckets(raw: object, p: _Profile) -> list[_Bucket]:
    if not isinstance(raw, (list, tuple)):
        raise ValueError("oi_buckets must be a sequence")
    if len(raw) > _MAX_BUCKETS:
        raise ValueError("too many OI buckets")
    _refuse_pii(raw, forbid_addresses=True)
    out = []
    for item in raw:
        row = _record(item, AggregateOIBucket)
        side = row["side"]
        if side not in ("LONG", "SHORT"):
            raise ValueError("bucket side must be LONG or SHORT")
        liq = _positive(row["liquidation_price"], "liquidation_price")
        notional = _positive(row["notional_usd"], "notional_usd")
        leverage = _bounded(row["effective_leverage"], "effective_leverage", _ONE, Decimal(200))
        is_long = side == "LONG"
        bankrupt = p.mark * (_ONE - _ONE / leverage) if is_long else p.mark * (_ONE + _ONE / leverage)
        if is_long and not bankrupt < liq < p.mark:
            raise ValueError("LONG liquidation_price must lie between bankruptcy price and mark")
        if not is_long and not p.mark < liq < bankrupt:
            raise ValueError("SHORT liquidation_price must lie between mark and bankruptcy price")
        out.append(_Bucket(is_long, liq, notional, bankrupt))
    return out


def _grade(adl: Decimal, drawdown: Decimal, budget: Decimal, bad_debt: Decimal,
           cascade: Decimal, converged: bool) -> str:
    if adl > 0:
        return "EMERGENCY_DELEVERAGE"
    if drawdown > budget or not converged:
        return "REDUCE_CAPS"
    if bad_debt > 0 or cascade > 0:
        return "WATCH"
    return "SAFE"


def _scenario(p: _Profile, buckets: list[_Bucket], fund: Decimal, shock: Decimal,
              impact: Decimal, max_iter: int, budget: Decimal) -> CascadeScenario:
    def clamp(move: Decimal) -> Decimal:
        return min(max(move, _MOVE_FLOOR), _MOVE_CEILING)

    done = [False] * len(buckets)
    move = clamp(shock)
    price = p.mark * (_ONE + move)
    long_usd = short_usd = initial = cascade = bad_debt = _ZERO
    iterations, converged = 0, True
    while True:
        wave = [i for i, b in enumerate(buckets) if not done[i]
                and (price <= b.liq if b.is_long else price >= b.liq)]
        if not wave:
            break
        if iterations >= max_iter:
            converged = False
            break
        iterations += 1
        wave_usd = _ZERO
        for i in wave:
            done[i] = True
            wave_usd += buckets[i].notional
            if buckets[i].is_long:
                long_usd += buckets[i].notional
            else:
                short_usd += buckets[i].notional
        move = clamp(shock + impact * (short_usd - long_usd) / p.d5)
        price = p.mark * (_ONE + move)
        for i in wave:
            b = buckets[i]
            gap = (b.bankrupt - price) if b.is_long else (price - b.bankrupt)
            if gap > 0:
                bad_debt += b.notional * gap / p.mark
        if iterations == 1:
            initial += wave_usd
        else:
            cascade += wave_usd
    bad_debt = _ceil(bad_debt, _CENT)  # round losses up to whole cents (conservative)
    drawdown = min(bad_debt, fund)
    adl = bad_debt - drawdown
    return CascadeScenario(
        shock_pct=shock, final_shock_pct=move.quantize(_MOVE_STEP), iterations=iterations, converged=converged,
        initial_liquidated_usd=initial, cascade_liquidated_usd=cascade,
        total_liquidated_usd=initial + cascade, long_liquidated_usd=long_usd,
        short_liquidated_usd=short_usd, gross_bad_debt_usd=bad_debt,
        insurance_fund_drawdown_usd=drawdown, insurance_fund_remaining_usd=fund - drawdown,
        adl_triggered=adl > 0, adl_socialized_loss_usd=adl,
        survival_grade=_grade(adl, drawdown, budget, bad_debt, cascade, converged),
    )


def _shocks(raw: object) -> tuple[Decimal, ...]:
    if raw is None:
        return DEFAULT_SHOCKS
    if not isinstance(raw, (list, tuple)) or not 1 <= len(raw) <= 64:
        raise ValueError("shocks must be a non-empty sequence of at most 64 values")
    out = tuple(_bounded(s, "shock_pct", Decimal("-0.99"), Decimal(5)) for s in raw)
    if any(s == 0 for s in out):
        raise ValueError("shock_pct must be non-zero")
    return out


def _stress(p: _Profile, buckets: list[_Bucket], fund: Decimal, shocks: tuple[Decimal, ...],
            impact: Decimal, max_iter: int, ratio: Decimal) -> CascadeStressReport:
    budget = ratio * fund
    scenarios = tuple(_scenario(p, buckets, fund, s, impact, max_iter, budget) for s in shocks)
    worst = max(scenarios, key=lambda s: (SURVIVAL_GRADES.index(s.survival_grade),
                                          s.gross_bad_debt_usd))
    long_oi = sum((b.notional for b in buckets if b.is_long), _ZERO)
    short_oi = sum((b.notional for b in buckets if not b.is_long), _ZERO)
    return CascadeStressReport(
        symbol=p.symbol, insurance_fund_usd=fund, total_oi_usd=long_oi + short_oi,
        long_oi_usd=long_oi, short_oi_usd=short_oi, worst_survival_grade=worst.survival_grade,
        worst_shock_pct=worst.shock_pct if worst.survival_grade != "SAFE" else None,
        max_gross_bad_debt_usd=max(s.gross_bad_debt_usd for s in scenarios), scenarios=scenarios,
    )


def simulate_cascade_bad_debt(
    profile, oi_buckets, insurance_fund_usd, shocks=None, *, now_ms: int,
    impact_coeff=Decimal("0.05"), max_iterations: int = 64, max_bad_debt_ratio=Decimal("0.25"),
    max_quote_age_ms: int = 60_000,
) -> CascadeStressReport:
    """Stress anonymous aggregate OI with feedback-loop liquidation cascades."""
    with localcontext(_CTX):
        now = _now(now_ms)
        max_age = _integer(max_quote_age_ms, "max_quote_age_ms", 1, _DAY_MS)
        p = _profile(profile, now, max_age)
        return _stress(
            p, _buckets(oi_buckets, p), _positive(insurance_fund_usd, "insurance_fund_usd"),
            _shocks(shocks), _bounded(impact_coeff, "impact_coeff", _ZERO, Decimal(100)),
            _integer(max_iterations, "max_iterations", 1, 1024),
            _bounded(max_bad_debt_ratio, "max_bad_debt_ratio", _ZERO, _ONE, low_open=True),
        )


# --------------------------------------------------------------------------- collateral haircuts


def _collateral_config(raw: object) -> dict:
    row = _record(CollateralConfig() if raw is None else raw, CollateralConfig, allow_defaults=True)
    cfg = {
        "horizon": _bounded(row["liquidation_horizon_days"], "liquidation_horizon_days", _ZERO,
                            Decimal(30), low_open=True),
        "z": _bounded(row["confidence_z"], "confidence_z", _ZERO, Decimal(10), low_open=True),
        "stable_floor": _bounded(row["stable_base_floor"], "stable_base_floor", _ZERO, _ONE),
        "volatile_floor": _bounded(row["volatile_base_floor"], "volatile_base_floor", _ZERO, _ONE),
        "watch_bps": _bounded(row["depeg_watch_bps"], "depeg_watch_bps", _ZERO, _BP),
        "multiplier": _bounded(row["depeg_multiplier"], "depeg_multiplier", _ZERO, Decimal(100)),
        "zero_bps": _bounded(row["depeg_zero_bps"], "depeg_zero_bps", _ZERO, _BP, low_open=True),
        "wwr": _bounded(row["wrong_way_coeff"], "wrong_way_coeff", _ZERO, Decimal(10)),
        "posted": _positive(row["reference_posted_usd"], "reference_posted_usd"),
        "max_age": _integer(row["max_quote_age_ms"], "max_quote_age_ms", 1, _DAY_MS),
    }
    if cfg["watch_bps"] >= cfg["zero_bps"]:
        raise ValueError("depeg_watch_bps must be below depeg_zero_bps")
    return cfg


def _zero_weight(asset: str, status: str, depeg: Decimal = _ZERO) -> CollateralHaircut:
    return CollateralHaircut(asset, status, depeg, _ZERO, _ZERO, _ZERO, _ZERO, _ONE, _ZERO)


def _haircut(row: dict, now: int, cfg: dict, posted: Decimal) -> CollateralHaircut:
    asset = mask_addresses(row["asset"])
    try:
        _fresh(row["timestamp_ms"], now, cfg["max_age"], "collateral")
    except StaleInputError:
        return _zero_weight(asset, "STALE_QUOTE")
    except ValueError:
        return _zero_weight(asset, "CORRUPT_QUOTE")
    try:
        if type(row["is_stablecoin"]) is not bool:
            raise ValueError("is_stablecoin must be a boolean")
        stable = row["is_stablecoin"]
        spot = _positive(row["spot_price"], "spot_price")
        sigma = _bounded(row["sigma_1d"], "sigma_1d", _ZERO, Decimal(5))
        depth = _positive(row["l2_depth_2pct_usd"], "l2_depth_2pct_usd")
        rho = _bounded(row["correlation_to_exposure"], "correlation_to_exposure", -_ONE, _ONE)
        quoted = abs(_decimal(row["depeg_bps"], "depeg_bps"))
        if stable:
            peg = _positive(row["peg_target"], "peg_target")
            depeg = max(quoted, abs(spot - peg) / peg * _BP)
        else:
            if row["peg_target"] is not None or quoted != 0:
                raise ValueError("non-stable collateral cannot carry a peg")
            depeg = _ZERO
    except ValueError:
        return _zero_weight(asset, "CORRUPT_QUOTE")
    depeg = _ceil(depeg, Decimal("0.01"))
    if stable and depeg >= cfg["zero_bps"]:
        return _zero_weight(asset, "DEPEGGED_ZERO", depeg)
    vol = cfg["z"] * sigma * cfg["horizon"].sqrt()
    base = max(vol, cfg["stable_floor"] if stable else cfg["volatile_floor"])
    depeg_cut = cfg["multiplier"] * depeg / _BP if stable and depeg >= cfg["watch_bps"] else _ZERO
    liquidity = min(_ONE, _ONE_PCT * posted / depth)
    wrong_way = cfg["wwr"] * max(rho, _ZERO) * vol
    parts = [_ceil(min(x, _ONE), _HAIRCUT_STEP) for x in (base, depeg_cut, liquidity, wrong_way)]
    total = min(_ONE, sum(parts, _ZERO))
    status = "DEPEG_WATCH" if depeg_cut > 0 else "OK"
    if total >= _ONE:
        status = "ZERO_WEIGHT"
    return CollateralHaircut(asset, status, depeg, *parts, total, max(_ZERO, _ONE - total))


def compute_collateral_haircuts(
    specs, *, now_ms: int, posted_usd: Mapping | None = None, config=None,
) -> tuple[CollateralHaircut, ...]:
    """Haircut each collateral asset; stale or corrupt quotes get weight 0."""
    with localcontext(_CTX):
        now = _now(now_ms)
        cfg = _collateral_config(config)
        if not isinstance(specs, (list, tuple)) or len(specs) > 512:
            raise ValueError("collateral specs must be a sequence of at most 512 entries")
        _refuse_pii(specs)
        sizes: dict[str, Decimal] = {}
        if posted_usd is not None:
            if not isinstance(posted_usd, Mapping):
                raise ValueError("posted_usd must be a mapping of asset to USD")
            _refuse_pii(posted_usd)
            sizes = {_identifier(k, "asset"): _positive(v, "posted_usd") for k, v in posted_usd.items()}
        out, seen = [], set()
        for raw in specs:
            row = _record(raw, CollateralAssetSpec)
            asset = _identifier(row["asset"], "asset")
            if asset in seen:
                raise ValueError("duplicate collateral asset")
            seen.add(asset)
            out.append(_haircut(row, now, cfg, sizes.get(asset, cfg["posted"])))
        return tuple(out)


# --------------------------------------------------------------------------- snapshot & replay


def _text(value: Decimal) -> str:
    text = format(value.normalize() if value else _ZERO, "f")
    return text


def _jsonable(value: object) -> object:
    if isinstance(value, Decimal):
        return _text(value)
    if is_dataclass(value) and not isinstance(value, type):
        return {f.name: _jsonable(getattr(value, f.name)) for f in fields(value)}
    if isinstance(value, Mapping):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, str):
        return mask_addresses(value)
    return value


def _canonical(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False,
                      ensure_ascii=True).encode("ascii")


def build_margin_tier_snapshot(
    profile, risk_config, oi_buckets, collateral_specs, *, now_ms: int, shocks=None,
    posted_usd: Mapping | None = None, collateral_config=None, impact_coeff=Decimal("0.05"),
    max_iterations: int = 64,
) -> dict:
    """Tamper-evident, viewer-safe JSON snapshot of tiers, stress and haircuts."""
    with localcontext(_CTX):
        now = _now(now_ms)
        r = _risk(risk_config)
        p = _profile(profile, now, r.max_age_ms)
        calibration = _calibrate(p, r)
        stress = _stress(p, _buckets(oi_buckets, p), r.insurance, _shocks(shocks),
                         _bounded(impact_coeff, "impact_coeff", _ZERO, Decimal(100)),
                         _integer(max_iterations, "max_iterations", 1, 1024), r.bad_debt_ratio)
        haircuts = compute_collateral_haircuts(collateral_specs, now_ms=now, posted_usd=posted_usd,
                                               config=collateral_config)
        warnings: list[str] = []
        utilization = stress.total_oi_usd / calibration.recommended_oi_cap_usd
        if utilization > 1:
            warnings.append("OI_ABOVE_RECOMMENDED_CAP")
        for s in stress.scenarios:
            tag = _text(s.shock_pct)
            if s.adl_triggered:
                warnings.append(f"ADL_TRIGGERED:{tag}")
            elif s.insurance_fund_drawdown_usd > r.bad_debt_ratio * r.insurance:
                warnings.append(f"INSURANCE_DRAWDOWN_OVER_BUDGET:{tag}")
            if not s.converged:
                warnings.append(f"CASCADE_ITERATION_CAP:{tag}")
        for h in haircuts:
            if h.collateral_weight == 0:
                warnings.append(f"COLLATERAL_ZERO_WEIGHT:{h.asset}:{h.status}")
            elif h.status == "DEPEG_WATCH":
                warnings.append(f"COLLATERAL_DEPEG_WATCH:{h.asset}")
        snapshot = {
            "schema": SCHEMA, "now_ms": now,
            "paper_shadow_only": PAPER_SHADOW_ONLY, "live_order_capable": LIVE_ORDER_CAPABLE,
            "three_plane_isolated": THREE_PLANE_ISOLATED,
            "summary": {
                "symbol": mask_addresses(p.symbol), "profile_timestamp_ms": p.ts,
                "tier_count": len(calibration.tiers),
                "max_single_position_usd": _text(calibration.max_single_position_usd),
                "recommended_oi_cap_usd": _text(calibration.recommended_oi_cap_usd),
                "binding_constraint": calibration.binding_constraint,
                "current_oi_usd": _text(stress.total_oi_usd),
                "oi_utilization": _text(_ceil(utilization, _RATE_STEP)),
                "worst_survival_grade": stress.worst_survival_grade,
                "worst_shock_pct": None if stress.worst_shock_pct is None else _text(stress.worst_shock_pct),
                "max_gross_bad_debt_usd": _text(_ceil(stress.max_gross_bad_debt_usd, Decimal("0.01"))),
                "zero_weight_collateral": sum(1 for h in haircuts if h.collateral_weight == 0),
            },
            "margin_tiers": _jsonable(calibration),
            "cascade_stress": _jsonable(stress),
            "collateral_haircuts": _jsonable(list(haircuts)),
            "risk_warnings": warnings,
        }
        snapshot["content_sha256"] = sha256(_canonical(snapshot)).hexdigest()
        return snapshot


def verify_margin_tier_snapshot(snapshot: object) -> bool:
    """True only for an untampered snapshot carrying the offline invariants."""
    if not isinstance(snapshot, Mapping) or snapshot.get("schema") != SCHEMA:
        return False
    if (snapshot.get("paper_shadow_only") is not True or snapshot.get("live_order_capable") is not False
            or snapshot.get("three_plane_isolated") is not True):
        return False
    body = dict(snapshot)
    digest = body.pop("content_sha256", None)
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        return False
    try:
        expected = sha256(_canonical(body)).hexdigest()
    except (TypeError, ValueError, RecursionError):
        return False
    return hmac.compare_digest(digest, expected)


def margin_tier_digest_series(bars: Sequence, risk_config=None, *,
                              ewma_lambda=Decimal("0.94")) -> list[int]:
    """One calibration digest per bar using only bars [0, i].

    Volatility is max(bar sigma, EWMA of past sigmas) and the jump input is the
    running maximum, both conservative and causal. A bar that is invalid, out of
    order or not calibratable emits 0 and leaves the state untouched.
    """
    with localcontext(_CTX):
        r = _risk(risk_config if risk_config is not None
                  else MarginRiskConfig(insurance_fund_usd=Decimal(10_000_000)))
        lam = _bounded(ewma_lambda, "ewma_lambda", _ZERO, _ONE, low_open=True)
        digests: list[int] = []
        sigma_state: Decimal | None = None
        jump_state = _ZERO
        watermark = -1
        for bar in bars:
            try:
                p = _profile(bar, None, r.max_age_ms)
                if p.ts < watermark:
                    raise ValueError("bars must be in timestamp order")
                sigma_ewma = p.sigma if sigma_state is None else lam * sigma_state + (_ONE - lam) * p.sigma
                jump = max(jump_state, p.jump)
                calibration = _calibrate(replace(p, sigma=max(p.sigma, sigma_ewma), jump=jump), r)
            except ThreePlaneIsolationError:
                raise
            except (ValueError, ArithmeticError):
                digests.append(0)
                continue
            sigma_state, jump_state, watermark = sigma_ewma, jump, p.ts
            digests.append(int(sha256(_canonical(_jsonable(calibration))).hexdigest(), 16))
        return digests


# --------------------------------------------------------------------------- Wave 30-A mesh hooks


_MESH_DEFCON_HAIRCUT = {
    "DEFCON_5_NOMINAL": Decimal("1"),
    "DEFCON_4_GUARDED": Decimal("0.85"),
    "DEFCON_3_ELEVATED": Decimal("0.65"),
    "DEFCON_2_SEVERE": Decimal("0.40"),
    "DEFCON_1_LOCKDOWN": Decimal("0"),
}


def assess_tier_cliff_proximity(
    calibration: MarginCalibration,
    position_notional_usd,
    *,
    effective_leverage=None,
    margin_buffer_pct=None,
    mesh_defcon: str = "DEFCON_5_NOMINAL",
) -> dict:
    """Opt-in Wave 30-A hook: quantify tier-cliff liquidation proximity and leverage haircut."""
    if not isinstance(calibration, MarginCalibration):
        raise ValueError("calibration must be a MarginCalibration instance")
    if not isinstance(mesh_defcon, str) or mesh_defcon not in _MESH_DEFCON_HAIRCUT:
        raise ValueError(f"unknown mesh_defcon: {mesh_defcon!r}")
    with localcontext(_CTX):
        notional = _decimal(position_notional_usd, "position_notional_usd")
        if notional < _ZERO:
            raise ValueError("position_notional_usd must be non-negative")
        eff_lev = None if effective_leverage is None else _bounded(
            effective_leverage, "effective_leverage", _ZERO, Decimal(200),
        )
        buf_pct = None if margin_buffer_pct is None else _bounded(
            margin_buffer_pct, "margin_buffer_pct", Decimal(-100), Decimal(1000),
        )
        max_pos = calibration.max_single_position_usd
        breached_max_pos = notional > max_pos
        active_tier = calibration.tiers[-1]
        next_tier = None
        if notional > _ZERO and not breached_max_pos:
            for idx, tier in enumerate(calibration.tiers):
                if notional <= tier.notional_cap_usd:
                    active_tier = tier
                    if idx + 1 < len(calibration.tiers):
                        next_tier = calibration.tiers[idx + 1]
                    break
        elif notional == _ZERO:
            active_tier = calibration.tiers[0]
            next_tier = calibration.tiers[1] if len(calibration.tiers) > 1 else None

        if notional == _ZERO:
            dist_cliff = Decimal(100)
            dist_max = Decimal(100)
            mm_usd = _ZERO
            im_usd = _ZERO
        elif breached_max_pos:
            dist_cliff = _ZERO
            dist_max = _ZERO
            mm_usd = notional * active_tier.maintenance_margin_rate - active_tier.maintenance_deduction_usd
            im_usd = notional * active_tier.initial_margin_rate - active_tier.initial_deduction_usd
        else:
            dist_cliff = max(_ZERO, (active_tier.notional_cap_usd - notional) / active_tier.notional_cap_usd * Decimal(100))
            dist_max = max(_ZERO, (max_pos - notional) / max_pos * Decimal(100))
            mm_usd = notional * active_tier.maintenance_margin_rate - active_tier.maintenance_deduction_usd
            im_usd = notional * active_tier.initial_margin_rate - active_tier.initial_deduction_usd

        mmr_step = (next_tier.maintenance_margin_rate - active_tier.maintenance_margin_rate) if next_tier else _ZERO
        lev_util_pct = (
            _ZERO if eff_lev is None else (eff_lev / Decimal(active_tier.max_leverage) * Decimal(100))
        )

        reasons: list[str] = []
        severity = "NOMINAL"
        haircut = _ONE

        if breached_max_pos:
            reasons.append("EXCEEDS_MAX_SINGLE_POSITION")
            severity = "CRITICAL"
            haircut = min(haircut, Decimal("0.20"))
        if buf_pct is not None:
            if buf_pct <= Decimal(5):
                reasons.append("MARGIN_BUFFER_CRITICAL")
                severity = "CRITICAL"
                haircut = min(haircut, Decimal("0.20"))
            elif buf_pct <= Decimal(15):
                reasons.append("MARGIN_BUFFER_SEVERE")
                if severity != "CRITICAL":
                    severity = "HIGH"
                haircut = min(haircut, Decimal("0.45"))
            elif buf_pct <= Decimal(30):
                reasons.append("MARGIN_BUFFER_ELEVATED")
                if severity == "NOMINAL":
                    severity = "ELEVATED"
                haircut = min(haircut, Decimal("0.75"))
        if dist_cliff <= Decimal(3):
            reasons.append("TIER_CLIFF_IMMINENT")
            severity = "CRITICAL"
            haircut = min(haircut, Decimal("0.25"))
        elif dist_cliff <= Decimal(10):
            reasons.append("TIER_CLIFF_PROXIMITY_HIGH")
            if severity != "CRITICAL":
                severity = "HIGH"
            haircut = min(haircut, Decimal("0.50"))
        elif dist_cliff <= Decimal(25):
            reasons.append("TIER_CLIFF_PROXIMITY_ELEVATED")
            if severity == "NOMINAL":
                severity = "ELEVATED"
            haircut = min(haircut, Decimal("0.75"))
        if eff_lev is not None and lev_util_pct >= Decimal(100):
            reasons.append("TIER_MAX_LEVERAGE_EXCEEDED")
            severity = "CRITICAL"
            haircut = min(haircut, Decimal("0.25"))
        elif eff_lev is not None and lev_util_pct >= Decimal(85):
            reasons.append("TIER_LEVERAGE_NEAR_CAP")
            if severity != "CRITICAL":
                severity = "HIGH"
            haircut = min(haircut, Decimal("0.55"))

        defcon_mult = _MESH_DEFCON_HAIRCUT[mesh_defcon]
        effective_haircut = min(haircut, defcon_mult)
        return {
            "symbol": mask_addresses(calibration.symbol),
            "timestamp_ms": calibration.timestamp_ms,
            "position_notional_usd": notional,
            "active_tier_index": active_tier.tier_index,
            "active_tier_cap_usd": active_tier.notional_cap_usd,
            "active_tier_max_leverage": active_tier.max_leverage,
            "active_tier_mmr": active_tier.maintenance_margin_rate,
            "next_tier_mmr": None if next_tier is None else next_tier.maintenance_margin_rate,
            "mmr_cliff_step": mmr_step,
            "maintenance_requirement_usd": _ceil(mm_usd, _CENT),
            "initial_requirement_usd": _ceil(im_usd, _CENT),
            "tier_cliff_distance_pct": _floor(dist_cliff, _CENT),
            "max_position_distance_pct": _floor(dist_max, _CENT),
            "margin_buffer_pct": buf_pct,
            "leverage_utilization_pct": _ceil(lev_util_pct, _CENT),
            "breached_max_single_position": breached_max_pos,
            "cliff_severity": severity,
            "recommended_leverage_haircut": _floor(effective_haircut, Decimal("0.0001")),
            "reasons": reasons,
            "reduce_only_always_allowed": True,
            "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE,
            "three_plane_isolated": THREE_PLANE_ISOLATED,
        }


def apply_mesh_leverage_haircut(
    calibration: MarginCalibration,
    *,
    leverage_haircut_multiplier=Decimal(1),
    gross_cap_multiplier=Decimal(1),
) -> MarginCalibration:
    """Opt-in Wave 30-A hook: conservatively scale tier max leverage & OI caps under mesh stress."""
    if not isinstance(calibration, MarginCalibration):
        raise ValueError("calibration must be a MarginCalibration instance")
    with localcontext(_CTX):
        lev_mult = _bounded(leverage_haircut_multiplier, "leverage_haircut_multiplier", _ZERO, _ONE)
        cap_mult = _bounded(gross_cap_multiplier, "gross_cap_multiplier", _ZERO, _ONE)
        eff_lev_mult = min(lev_mult, cap_mult) if cap_mult > _ZERO else _ZERO
        adjusted_tiers: list[MarginTier] = []
        imr_prev = _ZERO
        ided = _ZERO
        floor_usd = _ZERO
        for tier in calibration.tiers:
            new_lev = max(1, int((Decimal(tier.max_leverage) * eff_lev_mult).to_integral_value(rounding=ROUND_FLOOR)))
            new_imr = max(_ceil(_ONE / Decimal(new_lev), _IMR_STEP), tier.initial_margin_rate, imr_prev)
            if adjusted_tiers:
                ided += floor_usd * (new_imr - imr_prev)
            adjusted_tiers.append(replace(
                tier,
                max_leverage=new_lev,
                initial_margin_rate=new_imr,
                initial_deduction_usd=ided,
            ))
            floor_usd = tier.notional_cap_usd
            imr_prev = new_imr
        return replace(
            calibration,
            max_single_position_usd=_floor(calibration.max_single_position_usd * cap_mult, _USD),
            recommended_oi_cap_usd=_floor(calibration.recommended_oi_cap_usd * cap_mult, _USD),
            tiers=tuple(adjusted_tiers),
        )


def extract_margin_tier_mesh_signal(
    snapshot: Mapping,
    *,
    venue: str = "hyperliquid",
    position_notional_usd=None,
    margin_buffer_pct=None,
) -> dict:
    """Opt-in Wave 30-A hook: verify and extract a Pillar 3 margin-tier signal from a snapshot."""
    if not verify_margin_tier_snapshot(snapshot):
        raise ValueError("margin tier snapshot failed canonical verification")
    _refuse_pii(snapshot)
    with localcontext(_CTX):
        summary = snapshot["summary"]
        tiers = snapshot["margin_tiers"]["tiers"]
        now = _now(snapshot["now_ms"])
        max_pos = _positive(summary["max_single_position_usd"], "max_single_position_usd")
        oi_util = _decimal(summary["oi_utilization"], "oi_utilization")
        grade = str(summary["worst_survival_grade"])
        if grade not in SURVIVAL_GRADES:
            raise ValueError("invalid worst_survival_grade")
        scenarios = snapshot["cascade_stress"]["scenarios"]
        adl_triggered = any(bool(s.get("adl_triggered")) for s in scenarios)
        haircuts = snapshot["collateral_haircuts"]
        zero_weight = sum(1 for h in haircuts if _decimal(h["collateral_weight"], "collateral_weight") == _ZERO)
        depeg_watch = sum(1 for h in haircuts if h.get("status") == "DEPEG_WATCH")

        dist_cliff = Decimal(100)
        pos_usd = _ZERO if position_notional_usd is None else _decimal(position_notional_usd, "position_notional_usd")
        if pos_usd < _ZERO:
            raise ValueError("position_notional_usd must be non-negative")
        if pos_usd > _ZERO:
            if pos_usd > max_pos:
                dist_cliff = _ZERO
            else:
                for t in tiers:
                    cap = _positive(t["notional_cap_usd"], "notional_cap_usd")
                    if pos_usd <= cap:
                        dist_cliff = max(_ZERO, (cap - pos_usd) / cap * Decimal(100))
                        break
        buf = None if margin_buffer_pct is None else _bounded(
            margin_buffer_pct, "margin_buffer_pct", Decimal(-100), Decimal(1000),
        )
        return {
            "pillar": "margin_tier",
            "source_schema": SCHEMA,
            "timestamp_ms": now,
            "profile_timestamp_ms": _integer(summary["profile_timestamp_ms"], "profile_timestamp_ms", 0, _MAX_EPOCH_MS),
            "symbol": mask_addresses(str(summary["symbol"])),
            "venue": _identifier(venue, "venue").lower(),
            "position_notional_usd": pos_usd,
            "max_single_position_usd": max_pos,
            "tier_cliff_distance_pct": _floor(dist_cliff, _CENT),
            "margin_buffer_pct": buf,
            "oi_utilization": oi_util,
            "worst_survival_grade": grade,
            "adl_triggered": adl_triggered,
            "zero_weight_collateral_count": zero_weight,
            "collateral_depeg_watch_count": depeg_watch,
            "risk_warnings": list(snapshot.get("risk_warnings", ())),
            "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE,
            "three_plane_isolated": THREE_PLANE_ISOLATED,
        }


# --------------------------------------------------------------------------- CLI


def _atomic_write(path: Path, data: bytes) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def _sample(now_ms: int) -> dict:
    profile = AssetLiquidityProfile(
        "BTC", Decimal(95_000), Decimal(8_000_000), Decimal(60_000_000), Decimal(2_000_000_000),
        Decimal("0.03"), Decimal("0.02"), 3_000, Decimal(1), now_ms,
    )
    risk = MarginRiskConfig(insurance_fund_usd=Decimal(20_000_000))
    buckets = [
        AggregateOIBucket("LONG", Decimal(90_000), Decimal(40_000_000), Decimal(10)),
        AggregateOIBucket("LONG", Decimal(82_000), Decimal(90_000_000), Decimal(6)),
        AggregateOIBucket("LONG", Decimal(70_000), Decimal(120_000_000), Decimal(3)),
        AggregateOIBucket("SHORT", Decimal(100_000), Decimal(35_000_000), Decimal(12)),
        AggregateOIBucket("SHORT", Decimal(115_000), Decimal(80_000_000), Decimal(4)),
    ]
    collateral = [
        CollateralAssetSpec("USDC", Decimal("0.9999"), Decimal(1), Decimal(1), Decimal("0.0005"),
                            Decimal(500_000_000), True, Decimal(0), now_ms),
        CollateralAssetSpec("FDUSD", Decimal("0.9949"), Decimal(1), Decimal(-51), Decimal("0.002"),
                            Decimal(40_000_000), True, Decimal("0.1"), now_ms),
        CollateralAssetSpec("BTC", Decimal(95_000), None, Decimal(0), Decimal("0.03"),
                            Decimal(150_000_000), False, Decimal("0.95"), now_ms),
    ]
    return build_margin_tier_snapshot(profile, risk, buckets, collateral, now_ms=now_ms)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Write an offline margin-tier risk sample")
    parser.add_argument("--offline-sample", action="store_true", required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--now-ms", type=int, default=1_798_675_200_000)
    args = parser.parse_args(argv)
    snapshot = _sample(args.now_ms)
    _atomic_write(args.out, _canonical(snapshot) + b"\n")
    print(json.dumps({"out": str(args.out), "content_sha256": snapshot["content_sha256"],
                      "worst_survival_grade": snapshot["summary"]["worst_survival_grade"]}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
