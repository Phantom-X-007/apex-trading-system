"""Offline funded-account capital scaling, L2 capacity curve & staged rollout engine.

Research, capacity-planning and staged-rollout advisory modelling only: nothing in
this module sends, signs, cancels or sizes live orders, holds credentials, or
touches the network.

Mathematical model
------------------
1. Per-asset liquidity-constrained capacity & slippage decay (`evaluate_capital_tier`):
   Given funded equity ``E`` and target portfolio legs ``i`` with target weight
   ``w_i``, daily turnover ``tau_i``, gross annualized edge ``g_i`` (%), one-sided
   10-bps L2 book depth ``D_i`` (USD), and 24h volume ``V_i`` (USD):

   - Position notional: ``N_i = E * w_i``
   - Daily traded notional: ``T_i = N_i * tau_i``
   - Per-pass order notional: ``O_i = T_i / P`` when ``tau_i > 0`` (else ``N_i``),
     where ``P = rebalance_passes_per_day``.
   - Sub-minimum-order dust check: if ``N_i < min_order_usd`` or
     (``tau_i > 0`` and ``O_i < min_order_usd``), leg ``i`` cannot execute on
     Hyperliquid and is skipped as dust (recording its foregone edge in
     ``dust_loss_apr_pct`` and ``dust_loss_usd``).
   - Square-root market impact slippage (bps) on active legs:
     ``raw_impact_bps_i = impact_coeff_bps * sqrt(O_i / D_i)``
     with default ``impact_coeff_bps = 10`` (consuming 100% of 10-bps depth
     costs 10 bps). Effective slippage blends taker (100% impact) and maker
     (``maker_impact_factor`` adverse-selection fraction, default ``0.25``):
     ``eff_slip_bps_i = raw_impact_bps_i * ((1 - m_i) + maker_impact_factor * m_i)``
     where ``m_i = maker_share_pct_i / 100``.
   - Effective fee (bps):
     ``eff_fee_bps_i = (1 - m_i) * hl_fee_bps_i + m_i * hl_maker_fee_bps_i``.
   - Annualized cost drags (in % of total portfolio equity):
     ``fee_drag_apr_pct_i = w_i * tau_i * 365 * eff_fee_bps_i / 100``
     ``slip_drag_apr_pct_i = w_i * tau_i * 365 * eff_slip_bps_i / 100``
   - Net annual profit is strictly concave in ``E`` for active legs with positive
     turnover: ``NetProfit(E) = c_net * E - c_slip * E^(3/2)``, yielding an exact
     analytical peak capacity ``E* = (2 * c_net / (3 * c_slip))^2`` on each
     dust-free equity interval.
   - Hyperliquid rate-limit weight utilization: each active leg splits its order
     into ``ceil(O_i / (child_slice_depth_fraction * D_i))`` child slices,
     multiplied by ``orders_per_active_leg_per_pass * weight_per_order * burst_passes_per_minute``
     against the ``1,200/min`` Hyperliquid weight cap.
   - Liquidity bottlenecks flag any active leg breaching ``max_depth_participation``
     (``O_i / D_i``) or ``max_adv_participation`` (``T_i / V_i``).

2. Staged real-money capital ramp & promotion gatekeeper (`plan_capital_ramp`):
   Default stages: ``$30,000 -> $75,000 -> $150,000 -> $250,000 -> $500,000``.
   Fail-closed ``DE_RISK_DOWN_STAGE`` if any of:
   - ``recon_breaks_count > 0``
   - ``failed_orders_count > 0``
   - ``realized_vs_model_slippage_ratio > 1.50``
   - ``max_drawdown_pct >= 0.05``
   - ``defcon_level <= 3``
   - ``max_safe_aum_usd`` supplied and ``current_stage_equity_usd > max_safe_aum_usd``
   Promotes (``PROMOTE_NEXT_STAGE``, ``requires_owner_approval = True``) only when
   all safety, live-day, slippage, drawdown, DEFCON, and capacity gates pass;
   otherwise returns ``HOLD_STAGE``.

All monetary and ratio calculations use ``decimal.Decimal`` inside an isolated
high-precision ``localcontext``. Every public entry point requires an explicit
``now_ms: int`` and never reads wall-clock time.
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
    ROUND_CEILING,
    ROUND_FLOOR,
    ROUND_HALF_EVEN,
    Context,
    Decimal,
    DivisionByZero,
    InvalidOperation,
    Overflow,
    localcontext,
)
from hashlib import sha256
from pathlib import Path

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
THREE_PLANE_ISOLATED = True
SCHEMA = "apex.capital_scaling.v1"

DEFAULT_EQUITY_TIERS_USD: tuple[Decimal, ...] = (
    Decimal("10000"),
    Decimal("30000"),
    Decimal("50000"),
    Decimal("100000"),
    Decimal("250000"),
    Decimal("500000"),
    Decimal("1000000"),
)
DEFAULT_RAMP_STAGES_USD: tuple[Decimal, ...] = (
    Decimal("30000"),
    Decimal("75000"),
    Decimal("150000"),
    Decimal("250000"),
    Decimal("500000"),
)

HL_TAKER_FEE_BPS = Decimal("4.5")
HL_MAKER_FEE_BPS = Decimal("1.5")
HL_RATE_LIMIT_WEIGHT_PER_MIN = Decimal("1200")
MIN_ORDER_USD_DEFAULT = Decimal("10")
DAYS_PER_YEAR = Decimal("365")

HOLD_STAGE = "HOLD_STAGE"
PROMOTE_NEXT_STAGE = "PROMOTE_NEXT_STAGE"
DE_RISK_DOWN_STAGE = "DE_RISK_DOWN_STAGE"
RAMP_ACTIONS: tuple[str, ...] = (HOLD_STAGE, PROMOTE_NEXT_STAGE, DE_RISK_DOWN_STAGE)

__all__ = [
    "PAPER_SHADOW_ONLY",
    "LIVE_ORDER_CAPABLE",
    "THREE_PLANE_ISOLATED",
    "SCHEMA",
    "DEFAULT_EQUITY_TIERS_USD",
    "DEFAULT_RAMP_STAGES_USD",
    "HL_TAKER_FEE_BPS",
    "HL_MAKER_FEE_BPS",
    "HL_RATE_LIMIT_WEIGHT_PER_MIN",
    "MIN_ORDER_USD_DEFAULT",
    "HOLD_STAGE",
    "PROMOTE_NEXT_STAGE",
    "DE_RISK_DOWN_STAGE",
    "RAMP_ACTIONS",
    "ThreePlaneIsolationError",
    "StaleInputError",
    "CapitalScalingError",
    "SleeveAssetTarget",
    "CapitalScalingConfig",
    "AssetTierMetrics",
    "CapitalTierEvaluation",
    "CapacityCurveReport",
    "RealizedLiveTelemetry",
    "CapitalRampConfig",
    "CapitalRampDecision",
    "mask_addresses",
    "evaluate_capital_tier",
    "evaluate_capacity_curve",
    "plan_capital_ramp",
    "build_capital_scaling_snapshot",
    "verify_capital_scaling_snapshot",
    "capital_scaling_digest_series",
    "main",
]

_CTX = Context(prec=60, rounding=ROUND_HALF_EVEN, traps=[InvalidOperation, DivisionByZero, Overflow])
_ZERO = Decimal(0)
_ONE = Decimal(1)
_TWO = Decimal(2)
_THREE = Decimal(3)
_HUNDRED = Decimal(100)
_TEN_THOUSAND = Decimal(10_000)
_CENT = Decimal("0.01")
_APR_STEP = Decimal("0.0001")
_SHARPE_STEP = Decimal("0.0001")
_BPS_STEP = Decimal("0.000001")
_RATIO_STEP = Decimal("0.000001")
_MAX_EPOCH_MS = 253_402_300_799_999
_MAX_TARGETS = 256
_MAX_TIERS = 128

_ADDRESS = re.compile(r"0x[a-fA-F0-9]{40}")
_IDENTIFIER = re.compile(r"[A-Za-z0-9_.:/@-]{1,96}")
_DECIMAL_TEXT = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
_FORBIDDEN_KEYS = frozenset({
    "customerid", "customer", "customers", "customername", "customeremail", "customerwallet",
    "userid", "user", "users", "username", "useraddress", "userpositions", "userorders",
    "walletaddress", "wallet", "wallets", "address", "accountid", "account", "accounts",
    "subaccount", "subaccountid", "traderid", "trader", "clientid", "clientorders",
    "clientorderid", "cloid", "orderid", "orders", "privatekey", "apikey", "apisecret",
    "secret", "secretkey", "seed", "seedphrase", "mnemonic", "password", "passphrase",
    "token", "accesstoken", "refreshtoken", "sessiontoken", "authorization", "credential",
    "credentials", "signingkey", "email", "phone", "phonenumber", "ipaddress", "fullname",
    "firstname", "lastname", "ssn", "pii", "kyc",
})


class ThreePlaneIsolationError(ValueError):
    """Input contained forbidden individual customer, wallet, order, or credential keys."""


class StaleInputError(ValueError):
    """Input timestamp is stale beyond allowed age or dated in the future."""


class CapitalScalingError(ValueError):
    """Configuration or portfolio parameters violate capital-scaling invariants."""


@dataclass(frozen=True, slots=True)
class SleeveAssetTarget:
    """Single sleeve/asset liquidity, turnover, edge, and participation target."""

    symbol: str
    target_weight: object
    daily_turnover: object
    gross_edge_apr_pct: object
    l2_depth_10bps_usd: object
    daily_volume_usd: object
    timestamp_ms: int
    hl_fee_bps: object = HL_TAKER_FEE_BPS
    hl_maker_fee_bps: object = HL_MAKER_FEE_BPS
    maker_share_pct: object = Decimal("0")
    min_order_usd: object = MIN_ORDER_USD_DEFAULT
    max_depth_participation: object = Decimal("0.25")
    max_adv_participation: object = Decimal("0.02")
    annual_vol_pct: object = Decimal("20")


@dataclass(frozen=True, slots=True)
class CapitalScalingConfig:
    """Model assumptions and hard safety limits for capacity curve evaluation."""

    rebalance_passes_per_day: int = 1
    orders_per_active_leg_per_pass: int = 2
    weight_per_order: object = Decimal("1")
    burst_passes_per_minute: int = 1
    hl_rate_limit_weight_per_min: object = HL_RATE_LIMIT_WEIGHT_PER_MIN
    max_rate_limit_utilization: object = Decimal("0.70")
    impact_coeff_bps: object = Decimal("10")
    maker_impact_factor: object = Decimal("0.25")
    child_slice_depth_fraction: object = Decimal("0.10")
    max_gross_leverage: object = Decimal("3.0")
    max_margin_utilization: object = Decimal("0.80")
    asset_correlation: object = Decimal("0.35")
    max_quote_age_ms: int = 300_000


@dataclass(frozen=True, slots=True)
class AssetTierMetrics:
    """Evaluated execution, cost, and participation metrics for one asset at one AUM."""

    symbol: str
    target_weight: Decimal
    position_notional_usd: Decimal
    daily_traded_notional_usd: Decimal
    order_notional_usd: Decimal
    is_dust_skipped: bool
    dust_loss_apr_pct: Decimal
    dust_loss_usd: Decimal
    effective_fee_bps: Decimal
    raw_impact_slippage_bps: Decimal
    effective_slippage_bps: Decimal
    fee_drag_apr_pct: Decimal
    slippage_drag_apr_pct: Decimal
    gross_annual_profit_usd: Decimal
    annual_fee_cost_usd: Decimal
    annual_slippage_cost_usd: Decimal
    net_annual_profit_usd: Decimal
    leg_net_apr_pct: Decimal
    depth_participation: Decimal
    adv_participation: Decimal
    depth_breached: bool
    adv_breached: bool
    is_bottleneck: bool
    bottleneck_reasons: tuple[str, ...]
    child_order_slices: int
    orders_per_pass: int


@dataclass(frozen=True, slots=True)
class CapitalTierEvaluation:
    """Portfolio-level capital-scaling evaluation at a single equity tier."""

    equity_usd: Decimal
    active_asset_count: int
    dust_skipped_count: int
    dust_skipped_symbols: tuple[str, ...]
    dust_skipped_weight: Decimal
    dust_loss_apr_pct: Decimal
    dust_loss_usd: Decimal
    active_gross_weight: Decimal
    gross_leverage: Decimal
    margin_utilization: Decimal
    margin_breached: bool
    gross_apr_pct: Decimal
    fee_drag_apr_pct: Decimal
    slippage_drag_apr_pct: Decimal
    total_cost_drag_apr_pct: Decimal
    net_apr_pct: Decimal
    portfolio_annual_vol_pct: Decimal
    gross_sharpe: Decimal
    net_sharpe: Decimal
    gross_annual_profit_usd: Decimal
    annual_fee_cost_usd: Decimal
    annual_slippage_cost_usd: Decimal
    net_annual_profit_usd: Decimal
    weighted_avg_impact_bps: Decimal
    max_asset_impact_bps: Decimal
    orders_per_pass: int
    projected_rate_limit_weight_per_min: Decimal
    hl_rate_limit_weight_per_min: Decimal
    rate_limit_utilization: Decimal
    rate_limit_utilization_pct: Decimal
    rate_limit_breached: bool
    bottleneck_assets: tuple[str, ...]
    is_safe_tier: bool
    unsafe_reasons: tuple[str, ...]
    assets: tuple[AssetTierMetrics, ...]


@dataclass(frozen=True, slots=True)
class CapacityCurveReport:
    """Full equity-tier capacity curve with optimal profit AUM and max safe cap."""

    now_ms: int
    tiers: tuple[CapitalTierEvaluation, ...]
    optimal_aum_usd: Decimal
    peak_net_annual_profit_usd: Decimal
    best_evaluated_tier_aum_usd: Decimal
    max_safe_aum_usd: Decimal
    binding_safe_constraint: str


@dataclass(frozen=True, slots=True)
class RealizedLiveTelemetry:
    """Realized live execution & risk telemetry for staged capital promotion checks."""

    live_days_completed: int
    realized_vs_model_slippage_ratio: object
    recon_breaks_count: int
    failed_orders_count: int
    max_drawdown_pct: object
    defcon_level: int
    timestamp_ms: int


@dataclass(frozen=True, slots=True)
class CapitalRampConfig:
    """Stage ladder and fail-closed promotion/de-risk thresholds."""

    stages_usd: tuple[Decimal, ...] = DEFAULT_RAMP_STAGES_USD
    min_live_days_per_stage: int = 14
    max_promote_slippage_ratio: object = Decimal("1.25")
    derisk_slippage_ratio: object = Decimal("1.50")
    max_promote_drawdown_pct: object = Decimal("0.03")
    derisk_drawdown_pct: object = Decimal("0.05")
    min_promote_defcon_level: int = 4
    derisk_defcon_level: int = 3
    min_floor_equity_usd: object = Decimal("10000")
    max_telemetry_age_ms: int = 300_000


@dataclass(frozen=True, slots=True)
class CapitalRampDecision:
    """Mechanical stage hold / promotion / de-risk decision."""

    action: str
    current_stage_index: int
    target_stage_index: int
    current_stage_equity_usd: Decimal
    recommended_equity_usd: Decimal
    requires_owner_approval: bool
    max_safe_aum_usd: Decimal | None
    reasons: tuple[str, ...]
    now_ms: int
    telemetry_timestamp_ms: int


# --------------------------------------------------------------------------- validation & sanitization


def _norm_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.lower())


def mask_addresses(value: str) -> str:
    """Mask every 0x-prefixed 40-hex address to ``0xabcd...wxyz``."""
    return _ADDRESS.sub(lambda m: m[0][:6] + "..." + m[0][-4:], value)


def _refuse_pii(value: object) -> None:
    """Walk nested records/mappings/sequences and refuse forbidden keys."""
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
                    raise ThreePlaneIsolationError("non-string key in capital scaling input")
                if _norm_key(key) in _FORBIDDEN_KEYS:
                    raise ThreePlaneIsolationError(
                        "Three-Plane Isolation: individual customer, wallet, order, or "
                        "credential keys are refused"
                    )
                pending.append(item)
        elif isinstance(current, (list, tuple)):
            pending.extend(current)


def _record(value: object, model, *, allow_defaults: bool = False) -> dict:
    if isinstance(value, model):
        raw = {f.name: getattr(value, f.name) for f in fields(model)}
        _refuse_pii(raw)
        return raw
    if not isinstance(value, Mapping):
        raise ValueError(f"expected {model.__name__} or a mapping")
    _refuse_pii(value)
    names = {f.name for f in fields(model)}
    extra = set(value) - names
    if extra:
        raise ValueError(f"unknown {model.__name__} fields: {sorted(extra)}")
    if not allow_defaults:
        missing = {f.name for f in fields(model) if f.default is f.default_factory} - set(value)
        if missing:
            raise ValueError(f"missing {model.__name__} fields: {sorted(missing)}")
    try:
        built = model(**value)
    except TypeError:
        raise ValueError(f"invalid {model.__name__} fields") from None
    return {f.name: getattr(built, f.name) for f in fields(model)}


def _decimal(value: object, name: str) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{name} must be a finite decimal (bool/None rejected)")
    if isinstance(value, float):
        value = repr(value)
    if isinstance(value, str):
        text = value.strip()
        if len(text) > 96 or not _DECIMAL_TEXT.fullmatch(text):
            raise ValueError(f"{name} must be a finite decimal")
        value = text
    elif not isinstance(value, (Decimal, int)):
        raise ValueError(f"{name} must be a finite decimal")
    try:
        number = Decimal(value)
    except (InvalidOperation, ValueError):
        raise ValueError(f"{name} must be a finite decimal") from None
    if not number.is_finite():
        raise ValueError(f"{name} must be finite (NaN/Inf rejected)")
    if number and (number.adjusted() > 30 or number.adjusted() < -30):
        raise ValueError(f"{name} is outside supported decimal scale")
    return +number


def _positive(value: object, name: str) -> Decimal:
    number = _decimal(value, name)
    if number <= _ZERO:
        raise ValueError(f"{name} must be > 0")
    return number


def _bounded(
    value: object,
    name: str,
    low: Decimal,
    high: Decimal,
    *,
    low_open: bool = False,
    high_open: bool = False,
) -> Decimal:
    number = _decimal(value, name)
    if number < low or (low_open and number == low):
        raise ValueError(f"{name} must be {'>' if low_open else '>='} {low}")
    if number > high or (high_open and number == high):
        raise ValueError(f"{name} must be {'<' if high_open else '<='} {high}")
    return number


def _integer(value: object, name: str, low: int, high: int) -> int:
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"{name} must be an int in [{low}, {high}]")
    return value


def _now(now_ms: object) -> int:
    return _integer(now_ms, "now_ms", 1, _MAX_EPOCH_MS)


def _fresh(timestamp_ms: object, now_ms: int, max_age_ms: int, label: str) -> int:
    ts = _integer(timestamp_ms, f"{label}.timestamp_ms", 1, _MAX_EPOCH_MS)
    if ts > now_ms:
        raise StaleInputError(f"{label} timestamp {ts} is after now_ms {now_ms}")
    if now_ms - ts > max_age_ms:
        raise StaleInputError(
            f"{label} timestamp {ts} is stale (age {now_ms - ts}ms > {max_age_ms}ms)"
        )
    return ts


def _symbol(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("symbol must be a non-empty string")
    cleaned = value.strip()
    if not cleaned or not _IDENTIFIER.fullmatch(cleaned):
        raise ValueError("symbol must match [A-Za-z0-9_.:/@-]{1,96}")
    return mask_addresses(cleaned)


def _quantize(value: Decimal, step: Decimal, rounding=ROUND_HALF_EVEN) -> Decimal:
    out = value.quantize(step, rounding=rounding)
    return _ZERO if out.is_zero() else out


def _ceil_int(value: Decimal) -> int:
    return int(value.to_integral_value(rounding=ROUND_CEILING))


@dataclass(frozen=True, slots=True)
class _NormTarget:
    symbol: str
    target_weight: Decimal
    daily_turnover: Decimal
    gross_edge_apr_pct: Decimal
    l2_depth_10bps_usd: Decimal
    daily_volume_usd: Decimal
    timestamp_ms: int
    hl_fee_bps: Decimal
    hl_maker_fee_bps: Decimal
    maker_share_pct: Decimal
    min_order_usd: Decimal
    max_depth_participation: Decimal
    max_adv_participation: Decimal
    annual_vol_pct: Decimal


@dataclass(frozen=True, slots=True)
class _NormScalingConfig:
    rebalance_passes_per_day: int
    orders_per_active_leg_per_pass: int
    weight_per_order: Decimal
    burst_passes_per_minute: int
    hl_rate_limit_weight_per_min: Decimal
    max_rate_limit_utilization: Decimal
    impact_coeff_bps: Decimal
    maker_impact_factor: Decimal
    child_slice_depth_fraction: Decimal
    max_gross_leverage: Decimal
    max_margin_utilization: Decimal
    asset_correlation: Decimal
    max_quote_age_ms: int


def _norm_scaling_config(config: object) -> _NormScalingConfig:
    if config is None:
        raw = _record(CapitalScalingConfig(), CapitalScalingConfig, allow_defaults=True)
    else:
        raw = _record(config, CapitalScalingConfig, allow_defaults=True)
    return _NormScalingConfig(
        rebalance_passes_per_day=_integer(raw["rebalance_passes_per_day"], "rebalance_passes_per_day", 1, 1440),
        orders_per_active_leg_per_pass=_integer(
            raw["orders_per_active_leg_per_pass"], "orders_per_active_leg_per_pass", 1, 100
        ),
        weight_per_order=_positive(raw["weight_per_order"], "weight_per_order"),
        burst_passes_per_minute=_integer(raw["burst_passes_per_minute"], "burst_passes_per_minute", 1, 60),
        hl_rate_limit_weight_per_min=_positive(
            raw["hl_rate_limit_weight_per_min"], "hl_rate_limit_weight_per_min"
        ),
        max_rate_limit_utilization=_bounded(
            raw["max_rate_limit_utilization"], "max_rate_limit_utilization", _ZERO, _ONE, low_open=True
        ),
        impact_coeff_bps=_bounded(raw["impact_coeff_bps"], "impact_coeff_bps", _ZERO, Decimal("1000"), low_open=True),
        maker_impact_factor=_bounded(
            raw["maker_impact_factor"], "maker_impact_factor", _ZERO, _ONE, low_open=True
        ),
        child_slice_depth_fraction=_bounded(
            raw["child_slice_depth_fraction"], "child_slice_depth_fraction", _ZERO, _ONE, low_open=True
        ),
        max_gross_leverage=_bounded(raw["max_gross_leverage"], "max_gross_leverage", _ZERO, Decimal("50"), low_open=True),
        max_margin_utilization=_bounded(
            raw["max_margin_utilization"], "max_margin_utilization", _ZERO, _ONE, low_open=True
        ),
        asset_correlation=_bounded(raw["asset_correlation"], "asset_correlation", _ZERO, _ONE),
        max_quote_age_ms=_integer(raw["max_quote_age_ms"], "max_quote_age_ms", 0, 86_400_000 * 30),
    )


def _norm_target(raw_item: object, now_ms: int | None, max_age_ms: int) -> _NormTarget:
    row = _record(raw_item, SleeveAssetTarget, allow_defaults=False)
    sym = _symbol(row["symbol"])
    if now_ms is None:
        ts = _integer(row["timestamp_ms"], f"{sym}.timestamp_ms", 1, _MAX_EPOCH_MS)
    else:
        ts = _fresh(row["timestamp_ms"], now_ms, max_age_ms, sym)
    return _NormTarget(
        symbol=sym,
        target_weight=_bounded(row["target_weight"], f"{sym}.target_weight", _ZERO, Decimal("20"), low_open=True),
        daily_turnover=_bounded(row["daily_turnover"], f"{sym}.daily_turnover", _ZERO, Decimal("1000")),
        gross_edge_apr_pct=_bounded(
            row["gross_edge_apr_pct"], f"{sym}.gross_edge_apr_pct", Decimal("-1000"), Decimal("10000")
        ),
        l2_depth_10bps_usd=_positive(row["l2_depth_10bps_usd"], f"{sym}.l2_depth_10bps_usd"),
        daily_volume_usd=_positive(row["daily_volume_usd"], f"{sym}.daily_volume_usd"),
        timestamp_ms=ts,
        hl_fee_bps=_bounded(row["hl_fee_bps"], f"{sym}.hl_fee_bps", _ZERO, Decimal("500")),
        hl_maker_fee_bps=_bounded(row["hl_maker_fee_bps"], f"{sym}.hl_maker_fee_bps", Decimal("-50"), Decimal("500")),
        maker_share_pct=_bounded(row["maker_share_pct"], f"{sym}.maker_share_pct", _ZERO, _HUNDRED),
        min_order_usd=_positive(row["min_order_usd"], f"{sym}.min_order_usd"),
        max_depth_participation=_bounded(
            row["max_depth_participation"], f"{sym}.max_depth_participation", _ZERO, _ONE, low_open=True
        ),
        max_adv_participation=_bounded(
            row["max_adv_participation"], f"{sym}.max_adv_participation", _ZERO, _ONE, low_open=True
        ),
        annual_vol_pct=_bounded(row["annual_vol_pct"], f"{sym}.annual_vol_pct", _ZERO, Decimal("1000"), low_open=True),
    )


def _norm_targets(targets: object, now_ms: int, max_age_ms: int) -> tuple[_NormTarget, ...]:
    if not isinstance(targets, (list, tuple)) or not targets or len(targets) > _MAX_TARGETS:
        raise ValueError(f"targets must be a non-empty sequence of at most {_MAX_TARGETS} assets")
    _refuse_pii(targets)
    out: list[_NormTarget] = []
    seen: set[str] = set()
    for item in targets:
        t = _norm_target(item, now_ms, max_age_ms)
        if t.symbol in seen:
            raise ValueError(f"duplicate target symbol: {t.symbol}")
        seen.add(t.symbol)
        out.append(t)
    return tuple(sorted(out, key=lambda x: x.symbol))


def _norm_equity_tiers(tiers: object) -> tuple[Decimal, ...]:
    if tiers is None:
        return DEFAULT_EQUITY_TIERS_USD
    if not isinstance(tiers, (list, tuple)) or not tiers or len(tiers) > _MAX_TIERS:
        raise ValueError(f"equity_tiers_usd must be a non-empty sequence of at most {_MAX_TIERS} tiers")
    vals = [_positive(v, "equity_tier_usd") for v in tiers]
    ordered = tuple(sorted(set(vals)))
    if len(ordered) != len(vals):
        raise ValueError("equity_tiers_usd must not contain duplicate values")
    return ordered


# --------------------------------------------------------------------------- core capacity math


def _asset_is_dust(t: _NormTarget, equity_usd: Decimal, passes_per_day: int) -> bool:
    pos_usd = equity_usd * t.target_weight
    if pos_usd < t.min_order_usd:
        return True
    if t.daily_turnover > _ZERO:
        order_usd = pos_usd * t.daily_turnover / Decimal(passes_per_day)
        if order_usd < t.min_order_usd:
            return True
    return False


def _dust_threshold_equity(t: _NormTarget, passes_per_day: int) -> Decimal:
    """Minimum equity at which asset ``t`` ceases to be sub-min-order dust."""
    pos_thresh = t.min_order_usd / t.target_weight
    if t.daily_turnover > _ZERO:
        order_thresh = t.min_order_usd * Decimal(passes_per_day) / (t.target_weight * t.daily_turnover)
        return max(pos_thresh, order_thresh)
    return pos_thresh


def _effective_fee_bps(t: _NormTarget) -> Decimal:
    maker_frac = t.maker_share_pct / _HUNDRED
    taker_frac = _ONE - maker_frac
    return taker_frac * t.hl_fee_bps + maker_frac * t.hl_maker_fee_bps


def _impact_multiplier(t: _NormTarget, cfg: _NormScalingConfig) -> Decimal:
    maker_frac = t.maker_share_pct / _HUNDRED
    taker_frac = _ONE - maker_frac
    return cfg.impact_coeff_bps * (taker_frac + cfg.maker_impact_factor * maker_frac)


def _evaluate_tier_internal(
    targets: tuple[_NormTarget, ...],
    equity_usd: Decimal,
    cfg: _NormScalingConfig,
) -> CapitalTierEvaluation:
    passes = Decimal(cfg.rebalance_passes_per_day)
    asset_metrics: list[AssetTierMetrics] = []
    dust_symbols: list[str] = []
    dust_weight = _ZERO
    dust_loss_apr = _ZERO
    dust_loss_usd = _ZERO

    active_weight = _ZERO
    gross_apr = _ZERO
    fee_drag_apr = _ZERO
    slip_drag_apr = _ZERO
    gross_profit_usd = _ZERO
    annual_fee_usd = _ZERO
    annual_slip_usd = _ZERO
    weighted_impact_num = _ZERO
    weighted_impact_den = _ZERO
    max_impact_bps = _ZERO
    total_orders_per_pass = 0
    bottleneck_assets: list[str] = []
    active_vol_components: list[Decimal] = []

    for t in targets:
        pos_usd = equity_usd * t.target_weight
        daily_traded = pos_usd * t.daily_turnover
        order_usd = (daily_traded / passes) if t.daily_turnover > _ZERO else pos_usd
        eff_fee = _effective_fee_bps(t)

        if _asset_is_dust(t, equity_usd, cfg.rebalance_passes_per_day):
            missed_apr = t.target_weight * max(t.gross_edge_apr_pct, _ZERO)
            missed_usd = equity_usd * missed_apr / _HUNDRED
            dust_symbols.append(t.symbol)
            dust_weight += t.target_weight
            dust_loss_apr += missed_apr
            dust_loss_usd += missed_usd
            asset_metrics.append(
                AssetTierMetrics(
                    symbol=t.symbol,
                    target_weight=t.target_weight,
                    position_notional_usd=_quantize(pos_usd, _CENT),
                    daily_traded_notional_usd=_quantize(daily_traded, _CENT),
                    order_notional_usd=_quantize(order_usd, _CENT),
                    is_dust_skipped=True,
                    dust_loss_apr_pct=_quantize(missed_apr, _APR_STEP),
                    dust_loss_usd=_quantize(missed_usd, _CENT),
                    effective_fee_bps=_quantize(eff_fee, _BPS_STEP),
                    raw_impact_slippage_bps=_ZERO,
                    effective_slippage_bps=_ZERO,
                    fee_drag_apr_pct=_ZERO,
                    slippage_drag_apr_pct=_ZERO,
                    gross_annual_profit_usd=_ZERO,
                    annual_fee_cost_usd=_ZERO,
                    annual_slippage_cost_usd=_ZERO,
                    net_annual_profit_usd=_ZERO,
                    leg_net_apr_pct=_ZERO,
                    depth_participation=_ZERO,
                    adv_participation=_ZERO,
                    depth_breached=False,
                    adv_breached=False,
                    is_bottleneck=False,
                    bottleneck_reasons=(),
                    child_order_slices=0,
                    orders_per_pass=0,
                )
            )
            continue

        depth_part = order_usd / t.l2_depth_10bps_usd
        adv_part = daily_traded / t.daily_volume_usd
        raw_impact = cfg.impact_coeff_bps * depth_part.sqrt()
        eff_slip = _impact_multiplier(t, cfg) * depth_part.sqrt()

        leg_gross_apr_contrib = t.target_weight * t.gross_edge_apr_pct
        leg_fee_drag_apr = t.target_weight * t.daily_turnover * DAYS_PER_YEAR * eff_fee / _HUNDRED
        leg_slip_drag_apr = t.target_weight * t.daily_turnover * DAYS_PER_YEAR * eff_slip / _HUNDRED

        leg_gross_usd = pos_usd * t.gross_edge_apr_pct / _HUNDRED
        leg_fee_usd = daily_traded * DAYS_PER_YEAR * eff_fee / _TEN_THOUSAND
        leg_slip_usd = daily_traded * DAYS_PER_YEAR * eff_slip / _TEN_THOUSAND
        leg_net_usd = leg_gross_usd - leg_fee_usd - leg_slip_usd
        leg_net_apr = (
            t.gross_edge_apr_pct
            - t.daily_turnover * DAYS_PER_YEAR * (eff_fee + eff_slip) / _HUNDRED
        )

        depth_breached = depth_part > t.max_depth_participation
        adv_breached = adv_part > t.max_adv_participation
        b_reasons: list[str] = []
        if depth_breached:
            b_reasons.append("DEPTH_PARTICIPATION_BREACH")
        if adv_breached:
            b_reasons.append("ADV_PARTICIPATION_BREACH")
        is_bottleneck = bool(b_reasons)
        if is_bottleneck:
            bottleneck_assets.append(t.symbol)

        slice_cap_usd = t.l2_depth_10bps_usd * cfg.child_slice_depth_fraction
        slices = max(1, _ceil_int(order_usd / slice_cap_usd)) if order_usd > _ZERO else 1
        leg_orders = cfg.orders_per_active_leg_per_pass * slices

        active_weight += t.target_weight
        gross_apr += leg_gross_apr_contrib
        fee_drag_apr += leg_fee_drag_apr
        slip_drag_apr += leg_slip_drag_apr
        gross_profit_usd += leg_gross_usd
        annual_fee_usd += leg_fee_usd
        annual_slip_usd += leg_slip_usd
        if daily_traded > _ZERO:
            weighted_impact_num += eff_slip * daily_traded
            weighted_impact_den += daily_traded
        else:
            weighted_impact_num += eff_slip * pos_usd
            weighted_impact_den += pos_usd
        if eff_slip > max_impact_bps:
            max_impact_bps = eff_slip
        total_orders_per_pass += leg_orders
        active_vol_components.append(t.target_weight * t.annual_vol_pct)

        asset_metrics.append(
            AssetTierMetrics(
                symbol=t.symbol,
                target_weight=t.target_weight,
                position_notional_usd=_quantize(pos_usd, _CENT),
                daily_traded_notional_usd=_quantize(daily_traded, _CENT),
                order_notional_usd=_quantize(order_usd, _CENT),
                is_dust_skipped=False,
                dust_loss_apr_pct=_ZERO,
                dust_loss_usd=_ZERO,
                effective_fee_bps=_quantize(eff_fee, _BPS_STEP),
                raw_impact_slippage_bps=_quantize(raw_impact, _BPS_STEP),
                effective_slippage_bps=_quantize(eff_slip, _BPS_STEP),
                fee_drag_apr_pct=_quantize(leg_fee_drag_apr, _APR_STEP),
                slippage_drag_apr_pct=_quantize(leg_slip_drag_apr, _APR_STEP),
                gross_annual_profit_usd=_quantize(leg_gross_usd, _CENT),
                annual_fee_cost_usd=_quantize(leg_fee_usd, _CENT),
                annual_slippage_cost_usd=_quantize(leg_slip_usd, _CENT),
                net_annual_profit_usd=_quantize(leg_net_usd, _CENT),
                leg_net_apr_pct=_quantize(leg_net_apr, _APR_STEP),
                depth_participation=_quantize(depth_part, _RATIO_STEP),
                adv_participation=_quantize(adv_part, _RATIO_STEP),
                depth_breached=depth_breached,
                adv_breached=adv_breached,
                is_bottleneck=is_bottleneck,
                bottleneck_reasons=tuple(b_reasons),
                child_order_slices=slices,
                orders_per_pass=leg_orders,
            )
        )

    total_drag_apr = fee_drag_apr + slip_drag_apr
    net_apr = gross_apr - total_drag_apr
    net_profit_usd = gross_profit_usd - annual_fee_usd - annual_slip_usd

    # Portfolio annualized volatility with constant pairwise correlation rho:
    # var = (1 - rho) * sum(x_i^2) + rho * (sum(x_i))^2
    if active_vol_components:
        sum_x = sum(active_vol_components, _ZERO)
        sum_x2 = sum((x * x for x in active_vol_components), _ZERO)
        port_var = (_ONE - cfg.asset_correlation) * sum_x2 + cfg.asset_correlation * sum_x * sum_x
        port_vol = port_var.sqrt() if port_var > _ZERO else _ZERO
    else:
        port_vol = _ZERO

    gross_sharpe = (gross_apr / port_vol) if port_vol > _ZERO else _ZERO
    net_sharpe = (net_apr / port_vol) if port_vol > _ZERO else _ZERO

    gross_leverage = sum((t.target_weight for t in targets), _ZERO)
    margin_util = gross_leverage / cfg.max_gross_leverage
    margin_breached = margin_util > cfg.max_margin_utilization

    projected_rl_weight = (
        Decimal(total_orders_per_pass) * cfg.weight_per_order * Decimal(cfg.burst_passes_per_minute)
    )
    rl_util = projected_rl_weight / cfg.hl_rate_limit_weight_per_min
    rl_util_pct = rl_util * _HUNDRED
    rl_breached = rl_util > cfg.max_rate_limit_utilization

    weighted_avg_impact = (
        (weighted_impact_num / weighted_impact_den) if weighted_impact_den > _ZERO else _ZERO
    )

    net_apr_q = _quantize(net_apr, _APR_STEP)
    net_profit_q = _quantize(net_profit_usd, _CENT)

    active_count = len(targets) - len(dust_symbols)
    unsafe_reasons: list[str] = []
    if active_count == 0:
        unsafe_reasons.append("ALL_LEGS_DUST_SKIPPED")
    if net_apr <= _ZERO or net_apr_q <= _ZERO or net_profit_q <= _ZERO:
        unsafe_reasons.append("NON_POSITIVE_NET_EDGE")
    if bottleneck_assets:
        unsafe_reasons.append("LIQUIDITY_PARTICIPATION_BREACH")
    if margin_breached:
        unsafe_reasons.append("MARGIN_UTILIZATION_BREACH")
    if rl_breached:
        unsafe_reasons.append("RATE_LIMIT_UTILIZATION_BREACH")

    return CapitalTierEvaluation(
        equity_usd=_quantize(equity_usd, _CENT),
        active_asset_count=active_count,
        dust_skipped_count=len(dust_symbols),
        dust_skipped_symbols=tuple(dust_symbols),
        dust_skipped_weight=_quantize(dust_weight, _RATIO_STEP),
        dust_loss_apr_pct=_quantize(dust_loss_apr, _APR_STEP),
        dust_loss_usd=_quantize(dust_loss_usd, _CENT),
        active_gross_weight=_quantize(active_weight, _RATIO_STEP),
        gross_leverage=_quantize(gross_leverage, _RATIO_STEP),
        margin_utilization=_quantize(margin_util, _RATIO_STEP),
        margin_breached=margin_breached,
        gross_apr_pct=_quantize(gross_apr, _APR_STEP),
        fee_drag_apr_pct=_quantize(fee_drag_apr, _APR_STEP),
        slippage_drag_apr_pct=_quantize(slip_drag_apr, _APR_STEP),
        total_cost_drag_apr_pct=_quantize(total_drag_apr, _APR_STEP),
        net_apr_pct=net_apr_q,
        portfolio_annual_vol_pct=_quantize(port_vol, _APR_STEP),
        gross_sharpe=_quantize(gross_sharpe, _SHARPE_STEP),
        net_sharpe=_quantize(net_sharpe, _SHARPE_STEP),
        gross_annual_profit_usd=_quantize(gross_profit_usd, _CENT),
        annual_fee_cost_usd=_quantize(annual_fee_usd, _CENT),
        annual_slippage_cost_usd=_quantize(annual_slip_usd, _CENT),
        net_annual_profit_usd=net_profit_q,
        weighted_avg_impact_bps=_quantize(weighted_avg_impact, _BPS_STEP),
        max_asset_impact_bps=_quantize(max_impact_bps, _BPS_STEP),
        orders_per_pass=total_orders_per_pass,
        projected_rate_limit_weight_per_min=_quantize(projected_rl_weight, _CENT),
        hl_rate_limit_weight_per_min=_quantize(cfg.hl_rate_limit_weight_per_min, _CENT),
        rate_limit_utilization=_quantize(rl_util, _RATIO_STEP),
        rate_limit_utilization_pct=_quantize(rl_util_pct, _APR_STEP),
        rate_limit_breached=rl_breached,
        bottleneck_assets=tuple(bottleneck_assets),
        is_safe_tier=not unsafe_reasons,
        unsafe_reasons=tuple(unsafe_reasons),
        assets=tuple(asset_metrics),
    )


def _exact_net_profit_coeffs(
    active: Sequence[_NormTarget], cfg: _NormScalingConfig
) -> tuple[Decimal, Decimal]:
    """Return ``(c_net, c_slip)`` such that ``NetProfit(E) = c_net * E - c_slip * E^(3/2)``."""
    passes = Decimal(cfg.rebalance_passes_per_day)
    c_net = _ZERO
    c_slip = _ZERO
    for t in active:
        eff_fee = _effective_fee_bps(t)
        c_net += t.target_weight * (
            t.gross_edge_apr_pct / _HUNDRED
            - t.daily_turnover * DAYS_PER_YEAR * eff_fee / _TEN_THOUSAND
        )
        if t.daily_turnover > _ZERO:
            imp_mult = _impact_multiplier(t, cfg)
            # slip_usd = E^(3/2) * w * tau * 365 * (imp_mult / 10000) * sqrt(w * tau / (passes * depth))
            scale = (t.target_weight * t.daily_turnover / (passes * t.l2_depth_10bps_usd)).sqrt()
            c_slip += (
                t.target_weight * t.daily_turnover * DAYS_PER_YEAR * imp_mult / _TEN_THOUSAND * scale
            )
    return c_net, c_slip


def _find_optimal_aum(
    targets: tuple[_NormTarget, ...],
    cfg: _NormScalingConfig,
    evaluated_tiers: tuple[CapitalTierEvaluation, ...],
    max_safe_aum: Decimal,
) -> tuple[Decimal, Decimal]:
    """Find global maximizer ``(optimal_aum_usd, peak_net_annual_profit_usd)``."""
    thresholds = sorted(
        {_dust_threshold_equity(t, cfg.rebalance_passes_per_day) for t in targets}
    )
    candidates: list[Decimal] = [t.equity_usd for t in evaluated_tiers]
    if max_safe_aum > _ZERO:
        candidates.append(max_safe_aum)

    # Examine every dust-activation regime [lo, hi) analytically.
    for idx, lo in enumerate(thresholds):
        hi = thresholds[idx + 1] if idx + 1 < len(thresholds) else None
        lo_rounded = _quantize(lo, _CENT, rounding=ROUND_CEILING)
        candidates.append(lo_rounded)
        probe = lo_rounded if hi is None else (lo + hi) / _TWO
        active = [t for t in targets if not _asset_is_dust(t, probe, cfg.rebalance_passes_per_day)]
        if not active:
            continue
        c_net, c_slip = _exact_net_profit_coeffs(active, cfg)
        if c_net > _ZERO and c_slip > _ZERO:
            e_star = (_TWO * c_net / (_THREE * c_slip)) ** 2
            if e_star >= lo and (hi is None or e_star < hi):
                candidates.append(_quantize(e_star, _CENT))
                candidates.append(_quantize(e_star, _CENT, rounding=ROUND_FLOOR))
                candidates.append(_quantize(e_star, _CENT, rounding=ROUND_CEILING))
        if hi is not None:
            hi_below = _quantize(hi, _CENT, rounding=ROUND_FLOOR) - _CENT
            if hi_below > lo_rounded:
                candidates.append(hi_below)

    best_aum = _ZERO
    best_profit = _ZERO
    for cand in candidates:
        if cand <= _ZERO:
            continue
        ev = _evaluate_tier_internal(targets, cand, cfg)
        if ev.net_annual_profit_usd > best_profit or (
            ev.net_annual_profit_usd == best_profit and best_profit > _ZERO and cand < best_aum
        ):
            best_profit = ev.net_annual_profit_usd
            best_aum = ev.equity_usd
    return best_aum, best_profit


def _find_max_safe_aum(
    targets: tuple[_NormTarget, ...],
    cfg: _NormScalingConfig,
) -> tuple[Decimal, str]:
    """Find the exact maximum equity where net edge > 0 and all safety bounds hold."""
    passes = Decimal(cfg.rebalance_passes_per_day)

    # Portfolio target margin utilization bound (fail-closed across all equity levels).
    target_gross_lev = sum((t.target_weight for t in targets), _ZERO)
    if target_gross_lev / cfg.max_gross_leverage > cfg.max_margin_utilization:
        return _ZERO, "MARGIN_UTILIZATION"

    thresholds = sorted(
        {_dust_threshold_equity(t, cfg.rebalance_passes_per_day) for t in targets}
    )

    best_safe = _ZERO
    best_binding = "NONE"

    # Compute analytical upper bound for each dust-free regime [lo, hi).
    for idx, lo in enumerate(thresholds):
        hi = thresholds[idx + 1] if idx + 1 < len(thresholds) else None
        lo_eq = _quantize(lo, _CENT, rounding=ROUND_CEILING)
        probe = lo_eq if hi is None else (lo + hi) / _TWO
        active = [t for t in targets if not _asset_is_dust(t, probe, cfg.rebalance_passes_per_day)]
        if not active:
            continue

        # 2. Participation bounds (depth & ADV) across all active legs.
        regime_cap: Decimal | None = None
        binding = "NONE"
        for t in active:
            if t.daily_turnover > _ZERO:
                depth_cap = (
                    t.max_depth_participation * t.l2_depth_10bps_usd * passes
                    / (t.target_weight * t.daily_turnover)
                )
                adv_cap = (
                    t.max_adv_participation * t.daily_volume_usd
                    / (t.target_weight * t.daily_turnover)
                )
            else:
                depth_cap = t.max_depth_participation * t.l2_depth_10bps_usd / t.target_weight
                adv_cap = None

            if regime_cap is None or depth_cap < regime_cap:
                regime_cap = depth_cap
                binding = "DEPTH_PARTICIPATION"
            if adv_cap is not None and adv_cap < regime_cap:
                regime_cap = adv_cap
                binding = "ADV_PARTICIPATION"

        # 3. Positive net-edge breakeven bound.
        c_net, c_slip = _exact_net_profit_coeffs(active, cfg)
        if c_net <= _ZERO:
            if best_safe == _ZERO:
                best_binding = "NET_EDGE_BREAKEVEN"
            continue
        if c_slip > _ZERO:
            edge_cap = (c_net / c_slip) ** 2 - _CENT
            if edge_cap <= _ZERO:
                if best_safe == _ZERO:
                    best_binding = "NET_EDGE_BREAKEVEN"
                continue
            if regime_cap is None or edge_cap < regime_cap:
                regime_cap = edge_cap
                binding = "NET_EDGE_BREAKEVEN"

        if regime_cap is None:
            continue

        upper = regime_cap
        if hi is not None:
            hi_cap = _quantize(hi, _CENT, rounding=ROUND_FLOOR) - _CENT
            if hi_cap < upper:
                upper = hi_cap

        upper = _quantize(upper, _CENT, rounding=ROUND_FLOOR)
        if upper < lo_eq:
            if best_safe == _ZERO and best_binding == "NONE":
                best_binding = binding
            continue

        # 4. Verify & tighten for rate-limit step function via exact binary search.
        ev_hi = _evaluate_tier_internal(targets, upper, cfg)
        if ev_hi.is_safe_tier:
            if upper > best_safe:
                best_safe = upper
                best_binding = binding
            continue

        # If upper failed due to rate limit or rounding boundary, binary search [lo_eq, upper].
        ev_lo = _evaluate_tier_internal(targets, lo_eq, cfg)
        if not ev_lo.is_safe_tier:
            if best_safe == _ZERO:
                if ev_lo.rate_limit_breached:
                    best_binding = "RATE_LIMIT"
                elif ev_lo.margin_breached:
                    best_binding = "MARGIN_UTILIZATION"
                elif ev_lo.bottleneck_assets:
                    best_binding = binding
                elif ev_lo.net_apr_pct <= _ZERO:
                    best_binding = "NET_EDGE_BREAKEVEN"
            continue

        lo_cents = int(lo_eq * _HUNDRED)
        hi_cents = int(upper * _HUNDRED)
        while lo_cents < hi_cents:
            mid_cents = (lo_cents + hi_cents + 1) // 2
            mid_eq = Decimal(mid_cents) / _HUNDRED
            if _evaluate_tier_internal(targets, mid_eq, cfg).is_safe_tier:
                lo_cents = mid_cents
            else:
                hi_cents = mid_cents - 1

        safe_eq = Decimal(lo_cents) / _HUNDRED
        if safe_eq > best_safe:
            best_safe = safe_eq
            probe_over = _evaluate_tier_internal(targets, safe_eq + _CENT, cfg)
            if probe_over.rate_limit_breached:
                best_binding = "RATE_LIMIT"
            elif probe_over.net_apr_pct <= _ZERO:
                best_binding = "NET_EDGE_BREAKEVEN"
            elif probe_over.bottleneck_assets:
                best_binding = binding
            elif probe_over.margin_breached:
                best_binding = "MARGIN_UTILIZATION"
            else:
                best_binding = binding

    return best_safe, best_binding


def evaluate_capital_tier(
    targets: Sequence[SleeveAssetTarget | Mapping],
    equity_usd: object,
    *,
    now_ms: int,
    config: CapitalScalingConfig | Mapping | None = None,
) -> CapitalTierEvaluation:
    """Evaluate exact Decimal execution costs, slippage, rate-limit, and bottlenecks at one AUM."""
    with localcontext(_CTX):
        now = _now(now_ms)
        cfg = _norm_scaling_config(config)
        eq = _positive(equity_usd, "equity_usd")
        norm_targets = _norm_targets(targets, now, cfg.max_quote_age_ms)
        return _evaluate_tier_internal(norm_targets, eq, cfg)


def evaluate_capacity_curve(
    targets: Sequence[SleeveAssetTarget | Mapping],
    *,
    now_ms: int,
    equity_tiers_usd: Sequence[object] | None = None,
    config: CapitalScalingConfig | Mapping | None = None,
) -> CapacityCurveReport:
    """Evaluate capacity across funded equity tiers and identify peak-profit & max-safe AUM."""
    with localcontext(_CTX):
        now = _now(now_ms)
        cfg = _norm_scaling_config(config)
        tiers_usd = _norm_equity_tiers(equity_tiers_usd)
        norm_targets = _norm_targets(targets, now, cfg.max_quote_age_ms)

        evaluated = tuple(_evaluate_tier_internal(norm_targets, eq, cfg) for eq in tiers_usd)
        max_safe, binding = _find_max_safe_aum(norm_targets, cfg)
        optimal_aum, peak_profit = _find_optimal_aum(norm_targets, cfg, evaluated, max_safe)

        best_tier = max(evaluated, key=lambda t: (t.net_annual_profit_usd, -t.equity_usd))
        best_tier_aum = best_tier.equity_usd if best_tier.net_annual_profit_usd > _ZERO else _ZERO

        return CapacityCurveReport(
            now_ms=now,
            tiers=evaluated,
            optimal_aum_usd=optimal_aum,
            peak_net_annual_profit_usd=peak_profit,
            best_evaluated_tier_aum_usd=best_tier_aum,
            max_safe_aum_usd=max_safe,
            binding_safe_constraint=binding,
        )


# --------------------------------------------------------------------------- staged capital ramp


@dataclass(frozen=True, slots=True)
class _NormRampConfig:
    stages_usd: tuple[Decimal, ...]
    min_live_days_per_stage: int
    max_promote_slippage_ratio: Decimal
    derisk_slippage_ratio: Decimal
    max_promote_drawdown_pct: Decimal
    derisk_drawdown_pct: Decimal
    min_promote_defcon_level: int
    derisk_defcon_level: int
    min_floor_equity_usd: Decimal
    max_telemetry_age_ms: int


def _norm_ramp_config(config: object) -> _NormRampConfig:
    if config is None:
        raw = _record(CapitalRampConfig(), CapitalRampConfig, allow_defaults=True)
    else:
        raw = _record(config, CapitalRampConfig, allow_defaults=True)

    raw_stages = raw["stages_usd"]
    if not isinstance(raw_stages, (list, tuple)) or not raw_stages or len(raw_stages) > 32:
        raise ValueError("stages_usd must be a non-empty sequence of at most 32 stages")
    stages = tuple(_positive(s, "stage_usd") for s in raw_stages)
    if any(stages[i] >= stages[i + 1] for i in range(len(stages) - 1)):
        raise ValueError("stages_usd must be strictly increasing")

    max_prom_slip = _bounded(raw["max_promote_slippage_ratio"], "max_promote_slippage_ratio", _ZERO, Decimal("10"))
    derisk_slip = _bounded(raw["derisk_slippage_ratio"], "derisk_slippage_ratio", _ZERO, Decimal("10"))
    if max_prom_slip > derisk_slip:
        raise CapitalScalingError("max_promote_slippage_ratio cannot exceed derisk_slippage_ratio")

    max_prom_dd = _bounded(raw["max_promote_drawdown_pct"], "max_promote_drawdown_pct", _ZERO, _ONE)
    derisk_dd = _bounded(raw["derisk_drawdown_pct"], "derisk_drawdown_pct", _ZERO, _ONE)
    if max_prom_dd > derisk_dd:
        raise CapitalScalingError("max_promote_drawdown_pct cannot exceed derisk_drawdown_pct")

    min_prom_defcon = _integer(raw["min_promote_defcon_level"], "min_promote_defcon_level", 1, 5)
    derisk_defcon = _integer(raw["derisk_defcon_level"], "derisk_defcon_level", 1, 5)
    if min_prom_defcon <= derisk_defcon:
        raise CapitalScalingError("min_promote_defcon_level must be strictly above derisk_defcon_level")

    floor_eq = _positive(raw["min_floor_equity_usd"], "min_floor_equity_usd")
    if floor_eq >= stages[0]:
        raise CapitalScalingError("min_floor_equity_usd must be strictly less than stages_usd[0]")

    return _NormRampConfig(
        stages_usd=stages,
        min_live_days_per_stage=_integer(raw["min_live_days_per_stage"], "min_live_days_per_stage", 1, 3650),
        max_promote_slippage_ratio=max_prom_slip,
        derisk_slippage_ratio=derisk_slip,
        max_promote_drawdown_pct=max_prom_dd,
        derisk_drawdown_pct=derisk_dd,
        min_promote_defcon_level=min_prom_defcon,
        derisk_defcon_level=derisk_defcon,
        min_floor_equity_usd=floor_eq,
        max_telemetry_age_ms=_integer(raw["max_telemetry_age_ms"], "max_telemetry_age_ms", 0, 86_400_000 * 30),
    )


def plan_capital_ramp(
    current_stage_equity_usd: object,
    telemetry: RealizedLiveTelemetry | Mapping,
    *,
    now_ms: int,
    config: CapitalRampConfig | Mapping | None = None,
    max_safe_aum_usd: object | None = None,
) -> CapitalRampDecision:
    """Mechanically decide HOLD_STAGE, PROMOTE_NEXT_STAGE, or DE_RISK_DOWN_STAGE."""
    with localcontext(_CTX):
        now = _now(now_ms)
        cfg = _norm_ramp_config(config)
        current_eq = _positive(current_stage_equity_usd, "current_stage_equity_usd")
        safe_cap = None if max_safe_aum_usd is None else _bounded(
            max_safe_aum_usd, "max_safe_aum_usd", _ZERO, Decimal("1e15")
        )

        row = _record(telemetry, RealizedLiveTelemetry, allow_defaults=False)
        ts = _fresh(row["timestamp_ms"], now, cfg.max_telemetry_age_ms, "telemetry")
        live_days = _integer(row["live_days_completed"], "live_days_completed", 0, 36_500)
        slip_ratio = _bounded(
            row["realized_vs_model_slippage_ratio"], "realized_vs_model_slippage_ratio", _ZERO, Decimal("1000")
        )
        recon_breaks = _integer(row["recon_breaks_count"], "recon_breaks_count", 0, 1_000_000)
        failed_orders = _integer(row["failed_orders_count"], "failed_orders_count", 0, 1_000_000)
        max_dd = _bounded(row["max_drawdown_pct"], "max_drawdown_pct", _ZERO, _ONE)
        defcon = _integer(row["defcon_level"], "defcon_level", 1, 5)

        stages = cfg.stages_usd
        # Locate current stage index, next stage, and down-step stage.
        if current_eq < stages[0]:
            cur_idx = 0
            prev_idx = 0
            prev_eq = min(cfg.min_floor_equity_usd, _quantize(current_eq / _TWO, _CENT))
            next_idx: int | None = 0
            next_eq: Decimal | None = stages[0]
        elif current_eq >= stages[-1]:
            cur_idx = len(stages) - 1
            prev_idx = max(0, cur_idx - 1)
            prev_eq = stages[prev_idx] if cur_idx > 0 else cfg.min_floor_equity_usd
            next_idx = None
            next_eq = None
        else:
            cur_idx = 0
            for idx, s in enumerate(stages):
                if current_eq >= s:
                    cur_idx = idx
            if current_eq == stages[cur_idx]:
                prev_idx = max(0, cur_idx - 1)
                prev_eq = stages[cur_idx - 1] if cur_idx > 0 else cfg.min_floor_equity_usd
            else:
                prev_idx = cur_idx
                prev_eq = stages[cur_idx]
            next_idx = cur_idx + 1 if cur_idx + 1 < len(stages) else None
            next_eq = stages[next_idx] if next_idx is not None else None

        # 1. Fail-closed DE_RISK triggers (risk reductions are never blocked).
        derisk_reasons: list[str] = []
        if recon_breaks > 0:
            derisk_reasons.append("RECON_BREAKS_NONZERO")
        if failed_orders > 0:
            derisk_reasons.append("FAILED_ORDERS_NONZERO")
        if slip_ratio > cfg.derisk_slippage_ratio:
            derisk_reasons.append("SLIPPAGE_RATIO_BREACH")
        if max_dd >= cfg.derisk_drawdown_pct:
            derisk_reasons.append("DRAWDOWN_BREACH")
        if defcon <= cfg.derisk_defcon_level:
            derisk_reasons.append("DEFCON_ELEVATED_OR_WORSE")
        if safe_cap is not None and current_eq > safe_cap:
            derisk_reasons.append("CURRENT_EQUITY_EXCEEDS_MAX_SAFE_AUM")

        if derisk_reasons:
            rec_eq = prev_eq
            if safe_cap is not None and rec_eq > safe_cap:
                rec_eq = safe_cap
            return CapitalRampDecision(
                action=DE_RISK_DOWN_STAGE,
                current_stage_index=cur_idx,
                target_stage_index=prev_idx,
                current_stage_equity_usd=_quantize(current_eq, _CENT),
                recommended_equity_usd=_quantize(rec_eq, _CENT),
                requires_owner_approval=False,
                max_safe_aum_usd=None if safe_cap is None else _quantize(safe_cap, _CENT),
                reasons=tuple(derisk_reasons),
                now_ms=now,
                telemetry_timestamp_ms=ts,
            )

        # 2. Promotion eligibility gates.
        hold_reasons: list[str] = []
        if next_eq is None or next_idx is None:
            hold_reasons.append("ALREADY_AT_MAX_STAGE")
        if live_days < cfg.min_live_days_per_stage:
            hold_reasons.append("MIN_LIVE_DAYS_NOT_MET")
        if slip_ratio > cfg.max_promote_slippage_ratio:
            hold_reasons.append("SLIPPAGE_ABOVE_PROMOTE_BAND")
        if max_dd >= cfg.max_promote_drawdown_pct:
            hold_reasons.append("DRAWDOWN_ABOVE_PROMOTE_BAND")
        if defcon < cfg.min_promote_defcon_level:
            hold_reasons.append("DEFCON_BELOW_PROMOTE_THRESHOLD")
        if safe_cap is not None and next_eq is not None and next_eq > safe_cap:
            hold_reasons.append("NEXT_STAGE_EXCEEDS_MAX_SAFE_AUM")

        if hold_reasons:
            return CapitalRampDecision(
                action=HOLD_STAGE,
                current_stage_index=cur_idx,
                target_stage_index=cur_idx,
                current_stage_equity_usd=_quantize(current_eq, _CENT),
                recommended_equity_usd=_quantize(current_eq, _CENT),
                requires_owner_approval=False,
                max_safe_aum_usd=None if safe_cap is None else _quantize(safe_cap, _CENT),
                reasons=tuple(hold_reasons),
                now_ms=now,
                telemetry_timestamp_ms=ts,
            )

        # 3. All gates passed -> PROMOTE_NEXT_STAGE (explicit owner approval required).
        assert next_eq is not None and next_idx is not None
        return CapitalRampDecision(
            action=PROMOTE_NEXT_STAGE,
            current_stage_index=cur_idx,
            target_stage_index=next_idx,
            current_stage_equity_usd=_quantize(current_eq, _CENT),
            recommended_equity_usd=_quantize(next_eq, _CENT),
            requires_owner_approval=True,
            max_safe_aum_usd=None if safe_cap is None else _quantize(safe_cap, _CENT),
            reasons=("ALL_PROMOTION_GATES_PASSED",),
            now_ms=now,
            telemetry_timestamp_ms=ts,
        )


# --------------------------------------------------------------------------- snapshot & causal replay


def _text(value: Decimal) -> str:
    return format(value.normalize() if value else _ZERO, "f")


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
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), allow_nan=False, ensure_ascii=True
    ).encode("ascii")


def build_capital_scaling_snapshot(
    targets: Sequence[SleeveAssetTarget | Mapping],
    *,
    now_ms: int,
    equity_tiers_usd: Sequence[object] | None = None,
    scaling_config: CapitalScalingConfig | Mapping | None = None,
    current_stage_equity_usd: object | None = None,
    live_telemetry: RealizedLiveTelemetry | Mapping | None = None,
    ramp_config: CapitalRampConfig | Mapping | None = None,
) -> dict:
    """Build a tamper-evident, viewer-safe JSON snapshot of capacity curve and ramp plan."""
    with localcontext(_CTX):
        now = _now(now_ms)
        curve = evaluate_capacity_curve(
            targets, now_ms=now, equity_tiers_usd=equity_tiers_usd, config=scaling_config
        )
        ramp: CapitalRampDecision | None = None
        if current_stage_equity_usd is not None or live_telemetry is not None:
            if current_stage_equity_usd is None or live_telemetry is None:
                raise ValueError(
                    "both current_stage_equity_usd and live_telemetry must be provided together"
                )
            ramp = plan_capital_ramp(
                current_stage_equity_usd,
                live_telemetry,
                now_ms=now,
                config=ramp_config,
                max_safe_aum_usd=curve.max_safe_aum_usd,
            )

        warnings: list[str] = []
        if curve.max_safe_aum_usd == _ZERO:
            warnings.append("ZERO_SAFE_CAPACITY")
        if curve.optimal_aum_usd == _ZERO:
            warnings.append("NO_POSITIVE_NET_EDGE_CAPACITY")
        for tier in curve.tiers:
            eq_tag = _text(tier.equity_usd)
            if tier.dust_skipped_count > 0:
                warnings.append(f"DUST_SKIPPED:{eq_tag}:{tier.dust_skipped_count}")
            if tier.rate_limit_breached:
                warnings.append(f"RATE_LIMIT_BREACH:{eq_tag}")
            if tier.bottleneck_assets:
                warnings.append(f"LIQUIDITY_BOTTLENECK:{eq_tag}:{','.join(tier.bottleneck_assets)}")
        if ramp is not None:
            if ramp.action == DE_RISK_DOWN_STAGE:
                warnings.append(f"RAMP_DE_RISK:{','.join(ramp.reasons)}")
            elif ramp.action == PROMOTE_NEXT_STAGE:
                warnings.append("RAMP_PROMOTION_REQUIRES_OWNER_APPROVAL")

        snapshot = {
            "schema": SCHEMA,
            "now_ms": now,
            "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE,
            "three_plane_isolated": THREE_PLANE_ISOLATED,
            "summary": {
                "asset_count": len(curve.tiers[0].assets),
                "tier_count": len(curve.tiers),
                "optimal_aum_usd": _text(curve.optimal_aum_usd),
                "peak_net_annual_profit_usd": _text(curve.peak_net_annual_profit_usd),
                "best_evaluated_tier_aum_usd": _text(curve.best_evaluated_tier_aum_usd),
                "max_safe_aum_usd": _text(curve.max_safe_aum_usd),
                "binding_safe_constraint": curve.binding_safe_constraint,
                "ramp_action": None if ramp is None else ramp.action,
                "recommended_equity_usd": None if ramp is None else _text(ramp.recommended_equity_usd),
                "requires_owner_approval": False if ramp is None else ramp.requires_owner_approval,
            },
            "capacity_curve": _jsonable(curve),
            "capital_ramp": None if ramp is None else _jsonable(ramp),
            "risk_warnings": warnings,
        }
        snapshot["content_sha256"] = sha256(_canonical(snapshot)).hexdigest()
        return snapshot


def verify_capital_scaling_snapshot(snapshot: object) -> bool:
    """Return True only for an untampered snapshot satisfying all offline & masking invariants."""
    if not isinstance(snapshot, Mapping) or snapshot.get("schema") != SCHEMA:
        return False
    if (
        snapshot.get("paper_shadow_only") is not True
        or snapshot.get("live_order_capable") is not False
        or snapshot.get("three_plane_isolated") is not True
    ):
        return False
    body = dict(snapshot)
    digest = body.pop("content_sha256", None)
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        return False
    try:
        canonical = _canonical(body)
    except (TypeError, ValueError, RecursionError):
        return False
    if _ADDRESS.search(canonical.decode("ascii")):
        return False
    expected = sha256(canonical).hexdigest()
    return hmac.compare_digest(digest, expected)


def capital_scaling_digest_series(
    bars: Sequence,
    *,
    equity_tiers_usd: Sequence[object] | None = None,
    config: CapitalScalingConfig | Mapping | None = None,
    ewma_lambda: object = Decimal("0.85"),
) -> list[int]:
    """Emit one causal capacity-curve digest per bar using strictly bars ``[0, i]``.

    Each bar may be either:
    - a single ``SleeveAssetTarget`` (or matching dict), or
    - a mapping ``{"timestamp_ms": int, "targets": Sequence[SleeveAssetTarget | Mapping]}``.

    Per-symbol liquidity estimates use conservative causal running state:
    ``min(bar_value, ewma_past_value)`` for ``l2_depth_10bps_usd`` and
    ``daily_volume_usd``. Invalid or out-of-order bars emit ``0`` without
    mutating state, while forbidden PII/credential keys still raise
    ``ThreePlaneIsolationError``.
    """
    with localcontext(_CTX):
        cfg = _norm_scaling_config(config)
        tiers_usd = _norm_equity_tiers(equity_tiers_usd)
        lam = _bounded(ewma_lambda, "ewma_lambda", _ZERO, _ONE, low_open=True)

        digests: list[int] = []
        depth_ewma: dict[str, Decimal] = {}
        vol_ewma: dict[str, Decimal] = {}
        latest_targets: dict[str, _NormTarget] = {}
        watermark = -1

        for bar in bars:
            _refuse_pii(bar)
            try:
                if isinstance(bar, Mapping) and "targets" in bar:
                    ts = _integer(bar["timestamp_ms"], "bar.timestamp_ms", 1, _MAX_EPOCH_MS)
                    raw_items = bar["targets"]
                    if not isinstance(raw_items, (list, tuple)) or not raw_items:
                        raise ValueError("bar.targets must be non-empty")
                    parsed = [_norm_target(item, ts, cfg.max_quote_age_ms) for item in raw_items]
                    if len({p.symbol for p in parsed}) != len(parsed):
                        raise ValueError("duplicate symbol in bar")
                else:
                    one = _norm_target(bar, None, cfg.max_quote_age_ms)
                    ts = one.timestamp_ms
                    parsed = [one]

                if ts < watermark:
                    raise ValueError("bars must be in non-decreasing timestamp order")

                next_depth = dict(depth_ewma)
                next_vol = dict(vol_ewma)
                next_targets = dict(latest_targets)
                for item in parsed:
                    sym = item.symbol
                    prev_d = next_depth.get(sym)
                    prev_v = next_vol.get(sym)
                    ewma_d = (
                        item.l2_depth_10bps_usd
                        if prev_d is None
                        else lam * prev_d + (_ONE - lam) * item.l2_depth_10bps_usd
                    )
                    ewma_v = (
                        item.daily_volume_usd
                        if prev_v is None
                        else lam * prev_v + (_ONE - lam) * item.daily_volume_usd
                    )
                    next_depth[sym] = ewma_d
                    next_vol[sym] = ewma_v
                    next_targets[sym] = replace(
                        item,
                        l2_depth_10bps_usd=min(item.l2_depth_10bps_usd, ewma_d),
                        daily_volume_usd=min(item.daily_volume_usd, ewma_v),
                        timestamp_ms=ts,
                    )

                active_universe = tuple(sorted(next_targets.values(), key=lambda x: x.symbol))
                evaluated = tuple(_evaluate_tier_internal(active_universe, eq, cfg) for eq in tiers_usd)
                max_safe, binding = _find_max_safe_aum(active_universe, cfg)
                optimal_aum, peak_profit = _find_optimal_aum(active_universe, cfg, evaluated, max_safe)
                best_tier = max(evaluated, key=lambda t: (t.net_annual_profit_usd, -t.equity_usd))
                report = CapacityCurveReport(
                    now_ms=ts,
                    tiers=evaluated,
                    optimal_aum_usd=optimal_aum,
                    peak_net_annual_profit_usd=peak_profit,
                    best_evaluated_tier_aum_usd=(
                        best_tier.equity_usd if best_tier.net_annual_profit_usd > _ZERO else _ZERO
                    ),
                    max_safe_aum_usd=max_safe,
                    binding_safe_constraint=binding,
                )
            except ThreePlaneIsolationError:
                raise
            except (ValueError, ArithmeticError):
                digests.append(0)
                continue

            depth_ewma = next_depth
            vol_ewma = next_vol
            latest_targets = next_targets
            watermark = ts
            digests.append(int(sha256(_canonical(_jsonable(report))).hexdigest(), 16))

        return digests


# --------------------------------------------------------------------------- atomic CLI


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


def _offline_sample_snapshot(now_ms: int) -> dict:
    targets = [
        SleeveAssetTarget(
            symbol="BTC-PERP",
            target_weight=Decimal("0.35"),
            daily_turnover=Decimal("0.20"),
            gross_edge_apr_pct=Decimal("26"),
            l2_depth_10bps_usd=Decimal("1200000"),
            daily_volume_usd=Decimal("1800000000"),
            timestamp_ms=now_ms,
            maker_share_pct=Decimal("40"),
            annual_vol_pct=Decimal("45"),
        ),
        SleeveAssetTarget(
            symbol="ETH-PERP",
            target_weight=Decimal("0.30"),
            daily_turnover=Decimal("0.25"),
            gross_edge_apr_pct=Decimal("30"),
            l2_depth_10bps_usd=Decimal("800000"),
            daily_volume_usd=Decimal("950000000"),
            timestamp_ms=now_ms,
            maker_share_pct=Decimal("35"),
            annual_vol_pct=Decimal("55"),
        ),
        SleeveAssetTarget(
            symbol="SOL-PERP",
            target_weight=Decimal("0.20"),
            daily_turnover=Decimal("0.35"),
            gross_edge_apr_pct=Decimal("38"),
            l2_depth_10bps_usd=Decimal("250000"),
            daily_volume_usd=Decimal("350000000"),
            timestamp_ms=now_ms,
            maker_share_pct=Decimal("25"),
            annual_vol_pct=Decimal("70"),
        ),
        SleeveAssetTarget(
            symbol="HYPE-PERP",
            target_weight=Decimal("0.15"),
            daily_turnover=Decimal("0.40"),
            gross_edge_apr_pct=Decimal("48"),
            l2_depth_10bps_usd=Decimal("90000"),
            daily_volume_usd=Decimal("120000000"),
            timestamp_ms=now_ms,
            maker_share_pct=Decimal("20"),
            annual_vol_pct=Decimal("85"),
        ),
    ]
    telemetry = RealizedLiveTelemetry(
        live_days_completed=16,
        realized_vs_model_slippage_ratio=Decimal("1.08"),
        recon_breaks_count=0,
        failed_orders_count=0,
        max_drawdown_pct=Decimal("0.018"),
        defcon_level=5,
        timestamp_ms=now_ms,
    )
    return build_capital_scaling_snapshot(
        targets,
        now_ms=now_ms,
        current_stage_equity_usd=Decimal("30000"),
        live_telemetry=telemetry,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Write an offline capital-scaling, L2 capacity curve & staged rollout snapshot"
    )
    parser.add_argument("--offline-sample", action="store_true", required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--now-ms", type=int, default=1_798_675_200_000)
    args = parser.parse_args(argv)
    snapshot = _offline_sample_snapshot(args.now_ms)
    _atomic_write(args.out, _canonical(snapshot) + b"\n")
    print(
        json.dumps(
            {
                "out": str(args.out),
                "content_sha256": snapshot["content_sha256"],
                "optimal_aum_usd": snapshot["summary"]["optimal_aum_usd"],
                "max_safe_aum_usd": snapshot["summary"]["max_safe_aum_usd"],
                "ramp_action": snapshot["summary"]["ramp_action"],
                "requires_owner_approval": snapshot["summary"]["requires_owner_approval"],
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
