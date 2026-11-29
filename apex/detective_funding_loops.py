"""Detective File Funding & Settlement Loops (H5–H8) — Pure Lane A Research Engine.

Implements four strictly causal, exact-Decimal funding and settlement dislocation
models from ``docs/APEX_MASTER_STRATEGY.md`` Section 14B and pre-registered in
``docs/pending/detective_funding_loops_h5_h8.md``:

  - H5 (Settlement-Hour Drift): Measures and scores predictable hedge flows into
    and out of fixed discrete CEX settlement timestamps (00:00 / 08:00 / 16:00 UTC
    for 8h symbols; 4h grid for 4h symbols) versus Hyperliquid's continuous 1h
    averaged premium, net of HL maker (1.5 bp/side) and taker (4.5 bp/side) fees
    with a deterministic 200-draw random-hour control, 1-bar-late stress, and
    2x-cost stress.
  - H6 (Schedule-Mismatch Carry): Models holding Leg A across its discrete
    settlement timestamp and Leg B off-schedule (including dynamic interval
    shortening 8h -> 4h / 1h at extreme funding) to capture dual-venue timing
    carry net of 4-leg cross-venue fees, slippage, and basis haircut.
  - H7 (Funding-Cap Dislocation Convergence): Detects when perp premium blows past
    a venue's funding cap (e.g., HL native +/-0.50%/h measured binding on
    2026-11-26, or CEX caps) leaving perp dislocated from spot, waits while cap
    pressure is still pinned/accelerating, and scores convergence upon release.
  - H8 (New Listing / Hyperp First-Hours Extreme Carry): Scores hedged first-72h
    listing and pre-market ("hyperp") extreme funding carry with strict orderbook
    liquidity, borrow-cost, borrow-availability, and pre-market risk caps.

Hard invariants:
  - ``PAPER_SHADOW_ONLY = True``, ``LIVE_ORDER_CAPABLE = False``.
  - Zero ``apex.live`` imports, zero network I/O, zero key/secret reads, zero order paths.
  - Exact ``decimal.Decimal`` arithmetic for all prices, rates, bps, fees, and sizing;
    rejects ``float``, ``bool``, ``NaN``, ``Inf``, negative notionals/prices, future
    timestamps, and stale telemetry fail-closed.
  - Strict ``prefix_sha256`` lookahead invariance proofs and deterministic
    ``snapshot_sha256`` on every decision and empirical report.
  - Authoritative DSR trial count imported directly from ``apex.trials.REGISTRY_TRIALS``.

CLI:
  python -m apex.detective_funding_loops --run-local-data [--data-root PATH] [--json]
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import math
import random
import re
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from decimal import Context, Decimal, InvalidOperation, ROUND_HALF_EVEN, localcontext
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from apex.trials import REGISTRY_TRIALS

PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
SCHEMA: str = "apex.detective_funding_loops.v1"

# --------------------------------------------------------------------------- constants
_CALC_CTX = Context(prec=50)
_ZERO = Decimal("0")
_ONE = Decimal("1")
_TWO = Decimal("2")
_HUNDRED = Decimal("100")
_BPS = Decimal("10000")
_HOURS_PER_DAY = Decimal("24")
_DAYS_PER_YEAR = Decimal("365")
_HOURS_PER_YEAR = Decimal("8760")
_Q4 = Decimal("0.0001")
_Q6 = Decimal("0.000001")
_HOUR_MS = 3_600_000
_MIN_MS = 60_000

# Firm DSR cross-trial Sharpe SD (docs/GROUND_TRUTH.md §5)
FIRM_SR_SD = Decimal("0.91")
FIRM_VAR_SR_365 = (float(FIRM_SR_SD) ** 2) / 365.0

# Venue base-tier fees in bp per side (docs/GROUND_TRUTH.md §1.1–§1.2, apex/venue_profiles.py)
HL_MAKER_FEE_BP = Decimal("1.5")
HL_TAKER_FEE_BP = Decimal("4.5")
BINANCE_MAKER_FEE_BP = Decimal("2.0")
BINANCE_TAKER_FEE_BP = Decimal("5.0")
BYBIT_MAKER_FEE_BP = Decimal("2.0")
BYBIT_TAKER_FEE_BP = Decimal("5.5")
OKX_MAKER_FEE_BP = Decimal("2.0")
OKX_TAKER_FEE_BP = Decimal("5.0")
DERIBIT_MAKER_FEE_BP = Decimal("1.5")
DERIBIT_TAKER_FEE_BP = Decimal("3.5")

VENUE_FEES_BP: Mapping[str, Tuple[Decimal, Decimal]] = {
    "hyperliquid": (HL_MAKER_FEE_BP, HL_TAKER_FEE_BP),
    "binance": (BINANCE_MAKER_FEE_BP, BINANCE_TAKER_FEE_BP),
    "bybit": (BYBIT_MAKER_FEE_BP, BYBIT_TAKER_FEE_BP),
    "okx": (OKX_MAKER_FEE_BP, OKX_TAKER_FEE_BP),
    "deribit": (DERIBIT_MAKER_FEE_BP, DERIBIT_TAKER_FEE_BP),
}

VENUE_DEFAULT_INTERVAL_H: Mapping[str, int] = {
    "hyperliquid": 1,
    "binance": 8,
    "bybit": 8,
    "okx": 8,
    "deribit": 8,
}

# Hyperliquid measured funding bounds (docs/GROUND_TRUTH.md §1.1, measured 2026-11-26)
HL_FUNDING_CAP_HOURLY = Decimal("0.005")          # +/- 0.50%/h = 50 bp/h
HL_FUNDING_FLOOR_HOURLY = Decimal("0.0000125")    # 0.00125%/h = 10.95%/yr
HL_EMERGENCY_RATE_HOURLY = Decimal("0.004")       # 0.40%/h emergency cap threshold
BINANCE_DEFAULT_CAP_8H = Decimal("0.0075")        # Representative 8h funding cap

DEFAULT_SETTLE_HOURS_8H: Tuple[int, ...] = (0, 8, 16)
DEFAULT_SETTLE_HOURS_4H: Tuple[int, ...] = (0, 4, 8, 12, 16, 20)

# H5–H8 pre-registered thresholds (docs/pending/detective_funding_loops_h5_h8.md)
H5_DEFAULT_MIN_CEX_RATE = Decimal("0.00015")      # 1.5 bp per CEX settlement
H5_DEFAULT_MIN_HL_RATE = Decimal("0.000025")      # 0.25 bp/h HL hourly equivalent
H5_DEFAULT_CONTROL_DRAWS = 200
H5_DEFAULT_SEED = 20261129

H6_DEFAULT_MIN_NET_BP = Decimal("5")
H6_DEFAULT_BASIS_HAIRCUT_BP = Decimal("2")

H7_CAP_PIN_RATIO = Decimal("0.90")                # >= 90% of venue cap counts as pinned
H7_NEAR_CAP_HOURLY_THRESHOLD = Decimal("0.0005")  # 5 bp/h (438%/yr) extreme dislocation monitor
H7_MIN_CONVERGENCE_PREMIUM = Decimal("0.0025")    # 25 bp residual premium for convergence entry
H7_CONVERGENCE_CAPTURE_FRAC = Decimal("0.60")     # Conservative 60% basis capture

H8_MAX_LISTING_AGE_HOURS = Decimal("72")
H8_DEFAULT_MIN_DEPTH_USD = Decimal("50000")
H8_DEFAULT_MAX_DEPTH_FRAC = Decimal("0.10")
H8_DEFAULT_MAX_BORROW_APR = Decimal("0.80")       # 80%/yr borrow cap
H8_DEFAULT_DECAY_FACTOR = Decimal("0.60")
H8_DEFAULT_MIN_NET_CARRY_BP = Decimal("25")
H8_DEFAULT_HYPERP_CAP_USD = Decimal("10000")
H8_DEFAULT_HYPERP_HAIRCUT_BP = Decimal("20")

_COIN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9:._-]{0,31}$")


# --------------------------------------------------------------------------- validation & hashing
def _decimal(
    value: object,
    name: str,
    *,
    minimum: Optional[Decimal] = None,
    maximum: Optional[Decimal] = None,
) -> Decimal:
    """Strictly parse exact Decimal inputs; fail closed on float, bool, NaN, Inf."""
    if isinstance(value, bool) or not isinstance(value, (Decimal, str, int)):
        raise ValueError(f"{name} must be Decimal, int, or decimal string (got {type(value).__name__})")
    try:
        num = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError(f"{name} is not a valid decimal: {value!r}") from exc
    if not num.is_finite():
        raise ValueError(f"{name} must be finite (NaN/Inf rejected)")
    if num != _ZERO:
        sign, digits, exp = num.as_tuple()
        trailing = next(i for i, d in enumerate(reversed(digits)) if d)
        if exp + trailing < -36 or num.adjusted() > 24:
            raise ValueError(f"{name} exceeds supported fixed-point bounds")
        if trailing:
            num = Decimal((sign, digits[:-trailing], exp + trailing))
    else:
        num = _ZERO
    if minimum is not None and num < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {num}")
    if maximum is not None and num > maximum:
        raise ValueError(f"{name} must be <= {maximum}, got {num}")
    return num


def _positive(value: object, name: str) -> Decimal:
    num = _decimal(value, name, minimum=_ZERO)
    if num <= _ZERO:
        raise ValueError(f"{name} must be strictly positive")
    return num


def _non_negative(value: object, name: str) -> Decimal:
    return _decimal(value, name, minimum=_ZERO)


def _integer(value: object, name: str, *, minimum: int = 0, maximum: Optional[int] = None) -> int:
    if type(value) is not int:
        raise ValueError(f"{name} must be an int (got {type(value).__name__})")
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {value}")
    if maximum is not None and value > maximum:
        raise ValueError(f"{name} must be <= {maximum}, got {value}")
    return value


def _timestamp_ms(value: object, name: str) -> int:
    return _integer(value, name, minimum=0)


def _check_freshness(timestamp_ms: int, now_ms: int, max_age_ms: int, label: str = "telemetry") -> None:
    ts = _timestamp_ms(timestamp_ms, f"{label}_timestamp_ms")
    now = _timestamp_ms(now_ms, "now_ms")
    cap = _integer(max_age_ms, "max_age_ms", minimum=0)
    age = now - ts
    if age < 0:
        raise ValueError(f"{label} timestamp {ts} is in the future relative to now_ms={now}")
    if age > cap:
        raise ValueError(f"{label} is stale: age_ms={age} > max_age_ms={cap}")


def _validate_coin(coin: object, name: str = "coin") -> str:
    if not isinstance(coin, str) or not _COIN_RE.fullmatch(coin.strip()):
        raise ValueError(f"{name} must be a valid coin symbol, got {coin!r}")
    return coin.strip().upper()


def _validate_venue(venue: object, name: str = "venue") -> str:
    if not isinstance(venue, str) or not venue.strip():
        raise ValueError(f"{name} must be a non-empty venue name")
    v = venue.strip().lower()
    if v not in VENUE_FEES_BP:
        raise ValueError(f"{name} must be one of {sorted(VENUE_FEES_BP)}, got {venue!r}")
    return v


def _validate_interval_h(interval_h: object, name: str = "interval_h") -> int:
    iv = _integer(interval_h, name, minimum=1, maximum=24)
    if 24 % iv != 0:
        raise ValueError(f"{name} must divide 24 hours evenly, got {iv}")
    return iv


def _q(val: Decimal, quant: Decimal = _Q4) -> Decimal:
    with localcontext(_CALC_CTX):
        return val.quantize(quant, rounding=ROUND_HALF_EVEN)


def _dec_str(val: Decimal) -> str:
    if val == _ZERO:
        return "0"
    norm = val.normalize()
    s = format(norm, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return "0" if s in ("-0", "") else s


def _normalize_for_json(obj: Any) -> Any:
    if isinstance(obj, Decimal):
        return _dec_str(obj)
    if isinstance(obj, Mapping):
        return {str(k): _normalize_for_json(v) for k, v in sorted(obj.items(), key=lambda kv: str(kv[0]))}
    if isinstance(obj, (list, tuple)):
        return [_normalize_for_json(v) for v in obj]
    if hasattr(obj, "__dataclass_fields__"):
        return _normalize_for_json(asdict(obj))
    return obj


def canonical_json(obj: Any) -> str:
    return json.dumps(_normalize_for_json(obj), sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def compute_snapshot_sha256(payload: Mapping[str, Any]) -> str:
    cleaned = {k: v for k, v in payload.items() if k != "snapshot_sha256"}
    return hashlib.sha256(canonical_json(cleaned).encode("utf-8")).hexdigest()


def annualize_funding_rate(rate: Decimal, interval_h: int) -> Decimal:
    """Annualize a per-interval funding rate on its own venue clock (GROUND_TRUTH.md §1.2)."""
    r = _decimal(rate, "rate")
    iv = _validate_interval_h(interval_h, "interval_h")
    with localcontext(_CALC_CTX):
        return r * (_HOURS_PER_DAY / Decimal(iv)) * _DAYS_PER_YEAR


def count_settlements_in_window(
    entry_ms: int,
    exit_ms: int,
    interval_h: int,
    anchor_h: int = 0,
) -> int:
    """Count exact UTC funding settlements falling strictly inside half-open (entry_ms, exit_ms]."""
    start = _timestamp_ms(entry_ms, "entry_ms")
    end = _timestamp_ms(exit_ms, "exit_ms")
    if end < start:
        raise ValueError(f"exit_ms ({end}) must be >= entry_ms ({start})")
    iv = _validate_interval_h(interval_h, "interval_h")
    anchor = _integer(anchor_h, "anchor_h", minimum=0, maximum=23) % iv
    if end == start:
        return 0
    step_ms = iv * _HOUR_MS
    anchor_ms = anchor * _HOUR_MS
    # Smallest settlement timestamp strictly > start
    offset = start - anchor_ms
    k_first = (offset // step_ms) + 1
    first_settle = anchor_ms + k_first * step_ms
    if first_settle > end:
        return 0
    return ((end - first_settle) // step_ms) + 1


def _utc_hour(ts_ms: int) -> int:
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).hour


def _sign(val: Decimal) -> int:
    if val > _ZERO:
        return 1
    if val < _ZERO:
        return -1
    return 0


# --------------------------------------------------------------------------- data classes
@dataclass(frozen=True)
class HourlyBar:
    """Closed 1h bar labelled by its naive UTC open timestamp (closes at timestamp_ms + 1h)."""

    timestamp_ms: int
    close: Decimal
    volume: Decimal = _ZERO
    available_ms: Optional[int] = None

    def __post_init__(self) -> None:
        ts = _timestamp_ms(self.timestamp_ms, "timestamp_ms")
        close = _positive(self.close, "close")
        vol = _non_negative(self.volume, "volume")
        avail = ts + _HOUR_MS if self.available_ms is None else _timestamp_ms(self.available_ms, "available_ms")
        if avail < ts:
            raise ValueError("available_ms cannot precede bar open timestamp_ms")
        object.__setattr__(self, "timestamp_ms", ts)
        object.__setattr__(self, "close", close)
        object.__setattr__(self, "volume", vol)
        object.__setattr__(self, "available_ms", avail)


@dataclass(frozen=True)
class FundingPrint:
    """Single settled funding payment at UTC timestamp_ms."""

    timestamp_ms: int
    rate: Decimal
    venue: str = "hyperliquid"
    interval_h: int = 1
    available_ms: Optional[int] = None
    premium: Optional[Decimal] = None

    def __post_init__(self) -> None:
        ts = _timestamp_ms(self.timestamp_ms, "timestamp_ms")
        rate = _decimal(self.rate, "rate")
        venue = _validate_venue(self.venue, "venue")
        iv = _validate_interval_h(self.interval_h, "interval_h")
        avail = ts if self.available_ms is None else _timestamp_ms(self.available_ms, "available_ms")
        if avail < ts:
            raise ValueError("available_ms cannot precede settlement timestamp_ms")
        prem = None if self.premium is None else _decimal(self.premium, "premium")
        object.__setattr__(self, "timestamp_ms", ts)
        object.__setattr__(self, "rate", rate)
        object.__setattr__(self, "venue", venue)
        object.__setattr__(self, "interval_h", iv)
        object.__setattr__(self, "available_ms", avail)
        object.__setattr__(self, "premium", prem)


@dataclass(frozen=True)
class H5DriftDecision:
    coin: str
    decision_ms: int
    window_phase: str
    settlement_ms: int
    cex_venue: str
    cex_interval_h: int
    signal_funding_rate: Decimal
    hl_hourly_funding_rate: Decimal
    funding_divergence_hourly: Decimal
    direction: int
    expected_gross_drift_bp: Decimal
    maker_rt_fee_bp: Decimal
    taker_rt_fee_bp: Decimal
    slippage_rt_bp: Decimal
    expected_net_maker_bp: Decimal
    expected_net_taker_bp: Decimal
    tradeable_maker: bool
    tradeable_taker: bool
    reason: str
    snapshot_sha256: str


@dataclass(frozen=True)
class H5TradeRecord:
    coin: str
    entry_ms: int
    exit_ms: int
    leg: str
    direction: int
    signal_rate: Decimal
    price_return_bp: Decimal
    hl_funding_cost_bp: Decimal
    gross_pnl_bp: Decimal
    net_maker_bp: Decimal
    net_taker_bp: Decimal
    net_maker_2x_bp: Decimal
    net_taker_2x_bp: Decimal


@dataclass(frozen=True)
class H5BacktestSummary:
    coins: Tuple[str, ...]
    n_trades: int
    n_pre_trades: int
    n_post_trades: int
    mean_gross_bp: Decimal
    mean_maker_net_bp: Decimal
    mean_taker_net_bp: Decimal
    mean_maker_2x_bp: Decimal
    mean_taker_2x_bp: Decimal
    total_gross_bp: Decimal
    total_maker_net_bp: Decimal
    total_taker_net_bp: Decimal
    win_rate_gross: Decimal
    win_rate_maker: Decimal
    win_rate_taker: Decimal
    sharpe_gross: Decimal
    sharpe_maker: Decimal
    sharpe_taker: Decimal
    psr_maker: Decimal
    dsr_maker: Decimal
    registry_trials_used: int
    late_1bar_mean_gross_bp: Decimal
    late_1bar_mean_maker_bp: Decimal
    late_1bar_mean_taker_bp: Decimal
    control_draws: int
    control_mean_gross_bp: Decimal
    control_std_gross_bp: Decimal
    control_mean_maker_bp: Decimal
    control_std_maker_bp: Decimal
    z_vs_control_gross: Decimal
    z_vs_control_maker: Decimal
    beats_control_2sd_maker: bool
    verdict: str
    prefix_sha256_full: str
    snapshot_sha256: str


@dataclass(frozen=True)
class H6ScheduleMismatchDecision:
    coin: str
    now_ms: int
    leg_a_venue: str
    leg_b_venue: str
    leg_a_settlement_ms: int
    entry_ms: int
    exit_ms: int
    base_interval_a_h: int
    active_interval_a_h: int
    interval_shortened: bool
    shortening_transition: str
    interval_b_h: int
    leg_b_settlements_in_window: int
    rate_a: Decimal
    rate_b: Decimal
    annualized_rate_a: Decimal
    annualized_rate_b: Decimal
    annualized_spread: Decimal
    direction_leg_a: int
    gross_carry_bp: Decimal
    maker_4leg_fee_bp: Decimal
    taker_4leg_fee_bp: Decimal
    slippage_and_basis_haircut_bp: Decimal
    net_maker_bp: Decimal
    net_taker_bp: Decimal
    action: str
    reject_reasons: Tuple[str, ...]
    snapshot_sha256: str


@dataclass(frozen=True)
class H7CapDislocationDecision:
    coin: str
    venue: str
    now_ms: int
    funding_rate_hourly: Decimal
    prev_funding_rate_hourly: Decimal
    venue_cap_hourly: Decimal
    cap_utilization: Decimal
    perp_spot_premium: Decimal
    prev_perp_spot_premium: Decimal
    premium_excess_over_cap: Decimal
    regime: str
    direction: int
    expected_convergence_gross_bp: Decimal
    expected_residual_funding_bp: Decimal
    maker_rt_fee_bp: Decimal
    taker_rt_fee_bp: Decimal
    slippage_rt_bp: Decimal
    expected_net_maker_bp: Decimal
    expected_net_taker_bp: Decimal
    action: str
    reason: str
    snapshot_sha256: str


@dataclass(frozen=True)
class H8NewListingCarryDecision:
    coin: str
    now_ms: int
    listing_timestamp_ms: int
    hours_since_listing: Decimal
    remaining_window_hours: Decimal
    is_hyperp_premarket: bool
    hl_funding_rate_hourly: Decimal
    hl_funding_apr: Decimal
    hedge_venue: str
    hedge_funding_or_borrow_apr: Decimal
    direction_hl: int
    approved_notional_usd: Decimal
    expected_hold_hours: Decimal
    decayed_gross_carry_bp: Decimal
    hedge_cost_bp: Decimal
    maker_fees_bp: Decimal
    taker_fees_bp: Decimal
    slippage_bp: Decimal
    hyperp_haircut_bp: Decimal
    expected_net_maker_bp: Decimal
    expected_net_taker_bp: Decimal
    action: str
    reject_reasons: Tuple[str, ...]
    snapshot_sha256: str


# --------------------------------------------------------------------------- H5: Settlement-Hour Drift
def evaluate_h5_settlement_drift(
    *,
    coin: str,
    now_ms: int,
    telemetry_timestamp_ms: int,
    cex_funding_rate: Decimal,
    hl_hourly_funding_rate: Decimal,
    cex_venue: str = "binance",
    cex_interval_h: int = 8,
    expected_drift_multiplier: Decimal = Decimal("0.50"),
    min_signal_rate: Decimal = H5_DEFAULT_MIN_CEX_RATE,
    maker_fee_bp: Decimal = HL_MAKER_FEE_BP,
    taker_fee_bp: Decimal = HL_TAKER_FEE_BP,
    slippage_side_bp: Decimal = _ZERO,
    max_age_ms: int = 3_600_000,
) -> H5DriftDecision:
    """Point-in-time causal scorer for H5 settlement-hour drift on Hyperliquid vs CEX clock.

    Window classification at UTC decision instant ``now_ms``:
      - ``PRE_SETTLEMENT``: within 60 minutes strictly prior to a CEX settlement timestamp ``S``;
        trades WITH funding payers unwinding into ``S`` (``direction = -sign(cex_funding_rate)``).
      - ``POST_SETTLEMENT``: within 60 minutes at or after a CEX settlement timestamp ``S``;
        trades WITH funding payers re-entering out of ``S`` (``direction = +sign(cex_funding_rate)``).
      - ``OFF_WINDOW``: outside ``[S - 1h, S + 1h)``; stays flat (``direction = 0``).
    """
    sym = _validate_coin(coin)
    now = _timestamp_ms(now_ms, "now_ms")
    _check_freshness(telemetry_timestamp_ms, now, max_age_ms, label="h5_telemetry")
    venue = _validate_venue(cex_venue, "cex_venue")
    iv = _validate_interval_h(cex_interval_h, "cex_interval_h")
    cex_r = _decimal(cex_funding_rate, "cex_funding_rate")
    hl_r = _decimal(hl_hourly_funding_rate, "hl_hourly_funding_rate")
    drift_mult = _positive(expected_drift_multiplier, "expected_drift_multiplier")
    min_sig = _non_negative(min_signal_rate, "min_signal_rate")
    m_fee = _non_negative(maker_fee_bp, "maker_fee_bp")
    t_fee = _non_negative(taker_fee_bp, "taker_fee_bp")
    slip = _non_negative(slippage_side_bp, "slippage_side_bp")

    step_ms = iv * _HOUR_MS
    prev_settle = (now // step_ms) * step_ms
    next_settle = prev_settle + step_ms

    if now - prev_settle < _HOUR_MS:
        phase = "POST_SETTLEMENT"
        settle_ms = prev_settle
    elif next_settle - now <= _HOUR_MS:
        phase = "PRE_SETTLEMENT"
        settle_ms = next_settle
    else:
        phase = "OFF_WINDOW"
        settle_ms = next_settle

    with localcontext(_CALC_CTX):
        cex_hourly_equiv = cex_r / Decimal(iv)
        divergence = cex_hourly_equiv - hl_r
        maker_rt = _TWO * m_fee
        taker_rt = _TWO * t_fee
        slip_rt = _TWO * slip

        if phase == "OFF_WINDOW":
            direction = 0
            gross_bp = _ZERO
            reason = "OUTSIDE_SETTLEMENT_WINDOW"
        elif abs(cex_r) < min_sig:
            direction = 0
            gross_bp = _ZERO
            reason = "FUNDING_BELOW_SIGNAL_THRESHOLD"
        else:
            direction = -_sign(cex_r) if phase == "PRE_SETTLEMENT" else _sign(cex_r)
            # Modeled drift scales with discrete funding pressure plus divergence vs HL 1h clock
            gross_bp = (abs(cex_r) * drift_mult + abs(divergence)) * _BPS
            reason = f"ACTIVE_{phase}_DRIFT"

        net_maker = gross_bp - maker_rt - slip_rt if direction != 0 else _ZERO
        net_taker = gross_bp - taker_rt - slip_rt if direction != 0 else _ZERO
        tradeable_maker = direction != 0 and net_maker > _ZERO
        tradeable_taker = direction != 0 and net_taker > _ZERO

    payload: Dict[str, Any] = {
        "coin": sym,
        "decision_ms": now,
        "window_phase": phase,
        "settlement_ms": settle_ms,
        "cex_venue": venue,
        "cex_interval_h": iv,
        "signal_funding_rate": cex_r,
        "hl_hourly_funding_rate": hl_r,
        "funding_divergence_hourly": _q(divergence, _Q6),
        "direction": direction,
        "expected_gross_drift_bp": _q(gross_bp),
        "maker_rt_fee_bp": _q(maker_rt),
        "taker_rt_fee_bp": _q(taker_rt),
        "slippage_rt_bp": _q(slip_rt),
        "expected_net_maker_bp": _q(net_maker),
        "expected_net_taker_bp": _q(net_taker),
        "tradeable_maker": tradeable_maker,
        "tradeable_taker": tradeable_taker,
        "reason": reason,
    }
    return H5DriftDecision(**payload, snapshot_sha256=compute_snapshot_sha256(payload))


def _infer_causal_interval_h(
    funding_times: Sequence[int],
    idx: int,
    default_interval_h: int = 8,
) -> int:
    """Infer CEX settlement interval strictly causally from the last two settled prints."""
    if idx <= 0:
        return default_interval_h
    diff_ms = funding_times[idx] - funding_times[idx - 1]
    if diff_ms > 0 and diff_ms % _HOUR_MS == 0:
        hours = diff_ms // _HOUR_MS
        if hours in (1, 4, 8):
            return hours
    return default_interval_h


def _generate_h5_trades_for_coin(
    coin: str,
    bars: Sequence[HourlyBar],
    cex_funding: Sequence[FundingPrint],
    hl_funding: Sequence[FundingPrint],
    *,
    min_signal_rate: Decimal,
    maker_fee_bp: Decimal,
    taker_fee_bp: Decimal,
    slippage_side_bp: Decimal,
    delay_bars: int = 0,
    include_pre: bool = True,
    include_post: bool = True,
    default_interval_h: int = 8,
) -> Tuple[List[H5TradeRecord], List[Dict[str, Any]], List[Tuple[int, Decimal, Decimal]]]:
    """Generate strictly causal H5 trades, decision audit rows, and non-settlement control candidates."""
    sym = _validate_coin(coin)
    if not bars:
        return [], [], []

    # Validate strictly increasing timestamps
    for i in range(1, len(bars)):
        if bars[i].timestamp_ms <= bars[i - 1].timestamp_ms:
            raise ValueError(f"{sym}: bars must have strictly increasing timestamps")

    cex_sorted = sorted(cex_funding, key=lambda f: f.timestamp_ms)
    for i in range(1, len(cex_sorted)):
        if cex_sorted[i].timestamp_ms <= cex_sorted[i - 1].timestamp_ms:
            raise ValueError(f"{sym}: cex_funding must have strictly increasing timestamps")

    hl_by_ts: Dict[int, Decimal] = {}
    hl_sorted = sorted(hl_funding, key=lambda f: f.timestamp_ms)
    for fp in hl_sorted:
        hl_by_ts[fp.timestamp_ms] = fp.rate

    bar_idx_by_ts: Dict[int, int] = {b.timestamp_ms: i for i, b in enumerate(bars)}
    cex_times = [f.timestamp_ms for f in cex_sorted]
    cex_avail = [f.available_ms if f.available_ms is not None else f.timestamp_ms for f in cex_sorted]

    maker_rt = _TWO * maker_fee_bp + _TWO * slippage_side_bp
    taker_rt = _TWO * taker_fee_bp + _TWO * slippage_side_bp
    maker_2x = _TWO * maker_rt
    taker_2x = _TWO * taker_rt

    trades: List[H5TradeRecord] = []
    decisions: List[Dict[str, Any]] = []
    control_candidates: List[Tuple[int, Decimal, Decimal]] = []

    cex_ptr = -1
    hl_ptr = -1
    hl_times = [f.timestamp_ms for f in hl_sorted]
    hl_avail = [f.available_ms if f.available_ms is not None else f.timestamp_ms for f in hl_sorted]

    # Walk bar-by-bar strictly causally: at bar open `t`, we know bars closing <= t
    # (i.e., bar at `t - 1h`) and funding prints with `available_ms <= t`.
    for i, bar in enumerate(bars):
        entry_ms = bar.timestamp_ms
        exit_ms = entry_ms + _HOUR_MS

        # Advance causal pointers strictly to available_ms <= entry_ms
        while cex_ptr + 1 < len(cex_sorted) and cex_avail[cex_ptr + 1] <= entry_ms:
            cex_ptr += 1
        while hl_ptr + 1 < len(hl_sorted) and hl_avail[hl_ptr + 1] <= entry_ms:
            hl_ptr += 1

        # Determine causal funding signal and causal CEX interval
        if cex_ptr >= 0:
            sig_rate = cex_sorted[cex_ptr].rate
            iv_h = _infer_causal_interval_h(cex_times, cex_ptr, default_interval_h)
            use_threshold = min_signal_rate
        elif hl_ptr >= 0:
            # Fallback to HL hourly funding if CEX series is absent
            sig_rate = hl_sorted[hl_ptr].rate
            iv_h = default_interval_h
            use_threshold = min_signal_rate / Decimal(iv_h)
        else:
            continue

        if abs(sig_rate) < use_threshold:
            continue

        # Need contiguous prior close (at entry_ms - 1h) and current bar close (at entry_ms)
        # Wait: bar labelled `t` has close at `t + 1h`! So price at decision instant `entry_ms`
        # is the close of the bar labelled `entry_ms - 1h` (closed at `entry_ms`), and exit price
        # at `entry_ms + 1h` is the close of the bar labelled `entry_ms`!
        prev_bar_idx = bar_idx_by_ts.get(entry_ms - _HOUR_MS)
        if prev_bar_idx is None:
            continue

        # Apply optional 1-bar-late execution delay strictly forward
        exec_idx = i + delay_bars
        exec_prev_idx = prev_bar_idx + delay_bars
        if exec_idx >= len(bars) or exec_prev_idx >= len(bars):
            continue
        exec_bar = bars[exec_idx]
        exec_prev = bars[exec_prev_idx]
        if exec_bar.timestamp_ms - exec_prev.timestamp_ms != _HOUR_MS:
            continue

        hour_utc = _utc_hour(entry_ms)
        step_hours = iv_h if iv_h in (4, 8) else default_interval_h
        is_post = (hour_utc % step_hours) == 0
        is_pre = ((hour_utc + 1) % step_hours) == 0

        with localcontext(_CALC_CTX):
            raw_ret = (exec_bar.close / exec_prev.close) - _ONE
            exec_exit_ms = exec_bar.timestamp_ms + _HOUR_MS
            # HL funding paid strictly for the hour ending at exec_exit_ms
            hl_r_exit = hl_by_ts.get(exec_exit_ms, _ZERO)

            if is_post and include_post:
                leg = "POST_SETTLEMENT"
                direction = _sign(sig_rate)
            elif is_pre and include_pre:
                leg = "PRE_SETTLEMENT"
                direction = -_sign(sig_rate)
            else:
                # Non-settlement hour candidate for matched random-hour control
                ctrl_dir = _sign(sig_rate)
                ctrl_price_bp = Decimal(ctrl_dir) * raw_ret * _BPS
                ctrl_fund_bp = Decimal(ctrl_dir) * hl_r_exit * _BPS
                ctrl_gross = ctrl_price_bp - ctrl_fund_bp
                ctrl_maker = ctrl_gross - maker_rt
                control_candidates.append((entry_ms, ctrl_gross, ctrl_maker))
                continue

            decisions.append({
                "coin": sym,
                "entry_ms": entry_ms,
                "leg": leg,
                "direction": direction,
                "signal_rate": _dec_str(sig_rate),
                "interval_h": step_hours,
            })

            price_ret_bp = Decimal(direction) * raw_ret * _BPS
            fund_cost_bp = Decimal(direction) * hl_r_exit * _BPS
            gross_bp = price_ret_bp - fund_cost_bp
            net_maker = gross_bp - maker_rt
            net_taker = gross_bp - taker_rt
            net_m2x = gross_bp - maker_2x
            net_t2x = gross_bp - taker_2x

        trades.append(
            H5TradeRecord(
                coin=sym,
                entry_ms=exec_bar.timestamp_ms,
                exit_ms=exec_exit_ms,
                leg=leg,
                direction=direction,
                signal_rate=sig_rate,
                price_return_bp=_q(price_ret_bp),
                hl_funding_cost_bp=_q(fund_cost_bp),
                gross_pnl_bp=_q(gross_bp),
                net_maker_bp=_q(net_maker),
                net_taker_bp=_q(net_taker),
                net_maker_2x_bp=_q(net_m2x),
                net_taker_2x_bp=_q(net_t2x),
            )
        )

    return trades, decisions, control_candidates


def h5_decision_prefix_sha256(
    bars_by_coin: Mapping[str, Sequence[HourlyBar]],
    cex_funding_by_coin: Mapping[str, Sequence[FundingPrint]],
    hl_funding_by_coin: Mapping[str, Sequence[FundingPrint]],
    *,
    cutoff_ms: int,
    min_signal_rate: Decimal = H5_DEFAULT_MIN_CEX_RATE,
    maker_fee_bp: Decimal = HL_MAKER_FEE_BP,
    taker_fee_bp: Decimal = HL_TAKER_FEE_BP,
    slippage_side_bp: Decimal = _ZERO,
) -> str:
    """Compute canonical SHA-256 of all H5 causal entry decisions with ``entry_ms <= cutoff_ms``.

    Lookahead invariance guarantee: mutating or appending bars or funding prints strictly
    after ``cutoff_ms`` MUST produce the exact same SHA-256 digest.
    """
    cut = _timestamp_ms(cutoff_ms, "cutoff_ms")
    min_sig = _non_negative(min_signal_rate, "min_signal_rate")
    m_fee = _non_negative(maker_fee_bp, "maker_fee_bp")
    t_fee = _non_negative(taker_fee_bp, "taker_fee_bp")
    slip = _non_negative(slippage_side_bp, "slippage_side_bp")

    all_decisions: List[Dict[str, Any]] = []
    for coin in sorted(bars_by_coin.keys()):
        _, decs, _ = _generate_h5_trades_for_coin(
            coin,
            bars_by_coin[coin],
            cex_funding_by_coin.get(coin, ()),
            hl_funding_by_coin.get(coin, ()),
            min_signal_rate=min_sig,
            maker_fee_bp=m_fee,
            taker_fee_bp=t_fee,
            slippage_side_bp=slip,
        )
        all_decisions.extend(d for d in decs if d["entry_ms"] <= cut)
    all_decisions.sort(key=lambda d: (d["entry_ms"], d["coin"], d["leg"]))
    return hashlib.sha256(canonical_json(all_decisions).encode("utf-8")).hexdigest()


def _daily_series_stats(trades: Sequence[H5TradeRecord], field_name: str) -> Tuple[Decimal, Decimal, Decimal]:
    """Compute daily-aggregated annualized Sharpe, PSR, and firm-trial DSR (GROUND_TRUTH.md §5)."""
    if not trades:
        return _ZERO, _ZERO, _ZERO
    daily_bp: Dict[int, Decimal] = {}
    for tr in trades:
        day_key = tr.exit_ms // (24 * _HOUR_MS)
        daily_bp[day_key] = daily_bp.get(day_key, _ZERO) + getattr(tr, field_name)
    if len(daily_bp) < 2:
        return _ZERO, _ZERO, _ZERO

    min_day, max_day = min(daily_bp), max(daily_bp)
    vals = [float(daily_bp.get(d, _ZERO) / _BPS) for d in range(min_day, max_day + 1)]
    n = len(vals)
    if n < 2:
        return _ZERO, _ZERO, _ZERO
    mean_v = sum(vals) / n
    var_v = sum((x - mean_v) ** 2 for x in vals) / (n - 1)
    sd_v = math.sqrt(var_v) if var_v > 0.0 else 0.0
    if sd_v <= 0.0:
        return _ZERO, _ZERO, _ZERO
    ann_sr = (mean_v / sd_v) * math.sqrt(365.0)
    try:
        import pandas as pd
        from apex.backtest.metrics import deflated_sharpe, probabilistic_sharpe

        s = pd.Series(vals, dtype="float64")
        psr = probabilistic_sharpe(s, sr_benchmark=0.0)
        dsr = deflated_sharpe(s, n_trials=int(REGISTRY_TRIALS), var_sr_trials=FIRM_VAR_SR_365)
    except Exception:
        psr = 0.0
        dsr = 0.0
    return (
        _q(Decimal(str(round(ann_sr, 6))), _Q4),
        _q(Decimal(str(round(psr, 6))), _Q4),
        _q(Decimal(str(round(dsr, 6))), _Q4),
    )


def backtest_h5_settlement_drift(
    bars_by_coin: Mapping[str, Sequence[HourlyBar]],
    cex_funding_by_coin: Mapping[str, Sequence[FundingPrint]],
    hl_funding_by_coin: Mapping[str, Sequence[FundingPrint]],
    *,
    min_signal_rate: Decimal = H5_DEFAULT_MIN_CEX_RATE,
    maker_fee_bp: Decimal = HL_MAKER_FEE_BP,
    taker_fee_bp: Decimal = HL_TAKER_FEE_BP,
    slippage_side_bp: Decimal = _ZERO,
    control_draws: int = H5_DEFAULT_CONTROL_DRAWS,
    seed: int = H5_DEFAULT_SEED,
    include_pre: bool = True,
    include_post: bool = True,
) -> Tuple[H5BacktestSummary, List[H5TradeRecord]]:
    """Run strictly causal multi-coin H5 settlement-hour drift backtest with controls and stresses."""
    min_sig = _non_negative(min_signal_rate, "min_signal_rate")
    m_fee = _non_negative(maker_fee_bp, "maker_fee_bp")
    t_fee = _non_negative(taker_fee_bp, "taker_fee_bp")
    slip = _non_negative(slippage_side_bp, "slippage_side_bp")
    n_draws = _integer(control_draws, "control_draws", minimum=1, maximum=5000)
    rng_seed = _integer(seed, "seed", minimum=0)

    coins = tuple(sorted(_validate_coin(c) for c in bars_by_coin.keys()))
    coin_map = {_validate_coin(k): v for k, v in bars_by_coin.items()}
    cex_map = {_validate_coin(k): v for k, v in cex_funding_by_coin.items()}
    hl_map = {_validate_coin(k): v for k, v in hl_funding_by_coin.items()}

    all_trades: List[H5TradeRecord] = []
    all_decisions: List[Dict[str, Any]] = []
    all_controls: List[Tuple[int, Decimal, Decimal]] = []
    late_trades: List[H5TradeRecord] = []

    for sym in coins:
        tr, decs, ctrls = _generate_h5_trades_for_coin(
            sym,
            coin_map[sym],
            cex_map.get(sym, ()),
            hl_map.get(sym, ()),
            min_signal_rate=min_sig,
            maker_fee_bp=m_fee,
            taker_fee_bp=t_fee,
            slippage_side_bp=slip,
            delay_bars=0,
            include_pre=include_pre,
            include_post=include_post,
        )
        all_trades.extend(tr)
        all_decisions.extend(decs)
        all_controls.extend(ctrls)

        tr_late, _, _ = _generate_h5_trades_for_coin(
            sym,
            coin_map[sym],
            cex_map.get(sym, ()),
            hl_map.get(sym, ()),
            min_signal_rate=min_sig,
            maker_fee_bp=m_fee,
            taker_fee_bp=t_fee,
            slippage_side_bp=slip,
            delay_bars=1,
            include_pre=include_pre,
            include_post=include_post,
        )
        late_trades.extend(tr_late)

    all_trades.sort(key=lambda t: (t.entry_ms, t.coin, t.leg))
    all_decisions.sort(key=lambda d: (d["entry_ms"], d["coin"], d["leg"]))
    prefix_full = hashlib.sha256(canonical_json(all_decisions).encode("utf-8")).hexdigest()

    n = len(all_trades)
    n_pre = sum(1 for t in all_trades if t.leg == "PRE_SETTLEMENT")
    n_post = sum(1 for t in all_trades if t.leg == "POST_SETTLEMENT")

    with localcontext(_CALC_CTX):
        if n > 0:
            n_dec = Decimal(n)
            tot_gross = sum((t.gross_pnl_bp for t in all_trades), _ZERO)
            tot_maker = sum((t.net_maker_bp for t in all_trades), _ZERO)
            tot_taker = sum((t.net_taker_bp for t in all_trades), _ZERO)
            tot_m2x = sum((t.net_maker_2x_bp for t in all_trades), _ZERO)
            tot_t2x = sum((t.net_taker_2x_bp for t in all_trades), _ZERO)
            mean_gross = tot_gross / n_dec
            mean_maker = tot_maker / n_dec
            mean_taker = tot_taker / n_dec
            mean_m2x = tot_m2x / n_dec
            mean_t2x = tot_t2x / n_dec
            win_gross = Decimal(sum(1 for t in all_trades if t.gross_pnl_bp > _ZERO)) / n_dec
            win_maker = Decimal(sum(1 for t in all_trades if t.net_maker_bp > _ZERO)) / n_dec
            win_taker = Decimal(sum(1 for t in all_trades if t.net_taker_bp > _ZERO)) / n_dec
        else:
            tot_gross = tot_maker = tot_taker = _ZERO
            mean_gross = mean_maker = mean_taker = mean_m2x = mean_t2x = _ZERO
            win_gross = win_maker = win_taker = _ZERO

        if late_trades:
            nl = Decimal(len(late_trades))
            late_gross = sum((t.gross_pnl_bp for t in late_trades), _ZERO) / nl
            late_maker = sum((t.net_maker_bp for t in late_trades), _ZERO) / nl
            late_taker = sum((t.net_taker_bp for t in late_trades), _ZERO) / nl
        else:
            late_gross = late_maker = late_taker = _ZERO

    sr_gross, _, _ = _daily_series_stats(all_trades, "gross_pnl_bp")
    sr_maker, psr_maker, dsr_maker = _daily_series_stats(all_trades, "net_maker_bp")
    sr_taker, _, _ = _daily_series_stats(all_trades, "net_taker_bp")

    # Random-hour control: group non-settlement candidates by UTC hour timestamp to preserve
    # cross-coin correlation, then sample matched hour-count draws deterministically.
    ctrl_by_ts: Dict[int, List[Tuple[Decimal, Decimal]]] = {}
    for ts, g_bp, m_bp in all_controls:
        ctrl_by_ts.setdefault(ts, []).append((g_bp, m_bp))
    ctrl_ts_list = sorted(ctrl_by_ts.keys())
    ctrl_bucket_gross = [
        sum((x[0] for x in ctrl_by_ts[ts]), _ZERO) / Decimal(len(ctrl_by_ts[ts]))
        for ts in ctrl_ts_list
    ]
    ctrl_bucket_maker = [
        sum((x[1] for x in ctrl_by_ts[ts]), _ZERO) / Decimal(len(ctrl_by_ts[ts]))
        for ts in ctrl_ts_list
    ]
    n_event_ts = len({t.entry_ms for t in all_trades})
    sample_k = min(max(n_event_ts, 1), len(ctrl_ts_list))

    rng = random.Random(rng_seed)
    draw_means_g: List[Decimal] = []
    draw_means_m: List[Decimal] = []
    if ctrl_ts_list and n > 0:
        with localcontext(_CALC_CTX):
            k_dec = Decimal(sample_k)
            for _ in range(n_draws):
                picks = rng.sample(range(len(ctrl_ts_list)), sample_k)
                mg = sum((ctrl_bucket_gross[p] for p in picks), _ZERO) / k_dec
                mm = sum((ctrl_bucket_maker[p] for p in picks), _ZERO) / k_dec
                draw_means_g.append(mg)
                draw_means_m.append(mm)
            c_mean_g = sum(draw_means_g, _ZERO) / Decimal(n_draws)
            c_mean_m = sum(draw_means_m, _ZERO) / Decimal(n_draws)
            if n_draws > 1:
                var_g = sum(((x - c_mean_g) ** 2 for x in draw_means_g), _ZERO) / Decimal(n_draws - 1)
                var_m = sum(((x - c_mean_m) ** 2 for x in draw_means_m), _ZERO) / Decimal(n_draws - 1)
                c_std_g = var_g.sqrt() if var_g > _ZERO else _ZERO
                c_std_m = var_m.sqrt() if var_m > _ZERO else _ZERO
            else:
                c_std_g = c_std_m = _ZERO
            z_g = (mean_gross - c_mean_g) / c_std_g if c_std_g > _ZERO else _ZERO
            z_m = (mean_maker - c_mean_m) / c_std_m if c_std_m > _ZERO else _ZERO
    else:
        c_mean_g = c_std_g = c_mean_m = c_std_m = z_g = z_m = _ZERO

    beats_2sd = z_m >= _TWO and mean_maker > _ZERO

    if n < 30:
        verdict = "INSUFFICIENT_SAMPLE"
    elif (
        n >= 100
        and sr_maker >= Decimal("0.75")
        and mean_m2x > _ZERO
        and late_maker > _ZERO
        and beats_2sd
        and dsr_maker >= Decimal("0.90")
    ):
        verdict = "PASS"
    elif mean_gross > _ZERO and z_g >= _TWO and mean_maker <= _ZERO:
        verdict = "REAL_BUT_UNTRADEABLE"
    else:
        verdict = "NO_EDGE"

    payload: Dict[str, Any] = {
        "coins": coins,
        "n_trades": n,
        "n_pre_trades": n_pre,
        "n_post_trades": n_post,
        "mean_gross_bp": _q(mean_gross),
        "mean_maker_net_bp": _q(mean_maker),
        "mean_taker_net_bp": _q(mean_taker),
        "mean_maker_2x_bp": _q(mean_m2x),
        "mean_taker_2x_bp": _q(mean_t2x),
        "total_gross_bp": _q(tot_gross),
        "total_maker_net_bp": _q(tot_maker),
        "total_taker_net_bp": _q(tot_taker),
        "win_rate_gross": _q(win_gross),
        "win_rate_maker": _q(win_maker),
        "win_rate_taker": _q(win_taker),
        "sharpe_gross": sr_gross,
        "sharpe_maker": sr_maker,
        "sharpe_taker": sr_taker,
        "psr_maker": psr_maker,
        "dsr_maker": dsr_maker,
        "registry_trials_used": int(REGISTRY_TRIALS),
        "late_1bar_mean_gross_bp": _q(late_gross),
        "late_1bar_mean_maker_bp": _q(late_maker),
        "late_1bar_mean_taker_bp": _q(late_taker),
        "control_draws": n_draws,
        "control_mean_gross_bp": _q(c_mean_g),
        "control_std_gross_bp": _q(c_std_g),
        "control_mean_maker_bp": _q(c_mean_m),
        "control_std_maker_bp": _q(c_std_m),
        "z_vs_control_gross": _q(z_g),
        "z_vs_control_maker": _q(z_m),
        "beats_control_2sd_maker": beats_2sd,
        "verdict": verdict,
        "prefix_sha256_full": prefix_full,
    }
    return H5BacktestSummary(**payload, snapshot_sha256=compute_snapshot_sha256(payload)), all_trades


# --------------------------------------------------------------------------- H6: Schedule-Mismatch Carry
def evaluate_h6_schedule_mismatch_carry(
    *,
    coin: str,
    now_ms: int,
    telemetry_timestamp_ms: int,
    leg_a_venue: str,
    leg_b_venue: str,
    leg_a_settlement_ms: int,
    entry_lead_minutes: int,
    exit_lag_minutes: int,
    rate_a: Decimal,
    rate_b: Decimal,
    base_interval_a_h: int = 8,
    active_interval_a_h: int = 8,
    interval_b_h: int = 1,
    anchor_b_h: int = 0,
    slippage_a_rt_bp: Decimal = _ZERO,
    slippage_b_rt_bp: Decimal = _ZERO,
    basis_drift_haircut_bp: Decimal = H6_DEFAULT_BASIS_HAIRCUT_BP,
    min_net_capture_bp: Decimal = H6_DEFAULT_MIN_NET_BP,
    use_maker_for_gate: bool = True,
    max_age_ms: int = 300_000,
) -> H6ScheduleMismatchDecision:
    """Score dual-venue H6 schedule-mismatch carry including dynamic interval shortening.

    Holds Leg A across its discrete settlement ``leg_a_settlement_ms`` from
    ``entry_ms = leg_a_settlement_ms - entry_lead_minutes`` to
    ``exit_ms = leg_a_settlement_ms + exit_lag_minutes``, while incurring only
    the exact count of Leg B settlements strictly inside ``(entry_ms, exit_ms]``.
    """
    sym = _validate_coin(coin)
    now = _timestamp_ms(now_ms, "now_ms")
    _check_freshness(telemetry_timestamp_ms, now, max_age_ms, label="h6_telemetry")
    va = _validate_venue(leg_a_venue, "leg_a_venue")
    vb = _validate_venue(leg_b_venue, "leg_b_venue")
    if va == vb:
        raise ValueError("leg_a_venue and leg_b_venue must be distinct venues")
    settle_a = _timestamp_ms(leg_a_settlement_ms, "leg_a_settlement_ms")
    lead_m = _integer(entry_lead_minutes, "entry_lead_minutes", minimum=1, maximum=240)
    lag_m = _integer(exit_lag_minutes, "exit_lag_minutes", minimum=1, maximum=240)
    ra = _decimal(rate_a, "rate_a")
    rb = _decimal(rate_b, "rate_b")
    base_iv_a = _validate_interval_h(base_interval_a_h, "base_interval_a_h")
    act_iv_a = _validate_interval_h(active_interval_a_h, "active_interval_a_h")
    iv_b = _validate_interval_h(interval_b_h, "interval_b_h")
    anc_b = _integer(anchor_b_h, "anchor_b_h", minimum=0, maximum=23)
    slip_a = _non_negative(slippage_a_rt_bp, "slippage_a_rt_bp")
    slip_b = _non_negative(slippage_b_rt_bp, "slippage_b_rt_bp")
    basis_hc = _non_negative(basis_drift_haircut_bp, "basis_drift_haircut_bp")
    min_net = _non_negative(min_net_capture_bp, "min_net_capture_bp")

    entry_ms = settle_a - lead_m * _MIN_MS
    exit_ms = settle_a + lag_m * _MIN_MS
    if entry_ms < 0:
        raise ValueError("entry_ms cannot be negative")

    # Verify settle_a aligns with active_interval_a_h (whole UTC hour divisible by active_interval_a_h)
    reject_reasons: List[str] = []
    if settle_a % (act_iv_a * _HOUR_MS) != 0:
        reject_reasons.append("SETTLEMENT_TIMESTAMP_OFF_ACTIVE_CLOCK")
    if now > settle_a:
        reject_reasons.append("SETTLEMENT_ALREADY_PASSED")

    shortened = act_iv_a < base_iv_a
    transition = f"{base_iv_a}h->{act_iv_a}h" if shortened else f"{act_iv_a}h_UNCHANGED"

    n_b = count_settlements_in_window(entry_ms, exit_ms, iv_b, anchor_h=anc_b)
    ann_a = annualize_funding_rate(ra, act_iv_a)
    ann_b = annualize_funding_rate(rb, iv_b)

    maker_a, taker_a = VENUE_FEES_BP[va]
    maker_b, taker_b = VENUE_FEES_BP[vb]

    with localcontext(_CALC_CTX):
        ann_spread = ann_a - ann_b
        # If short Leg A / long Leg B: receive ra, pay n_b * rb -> net_short_a = ra - n_b * rb
        # If long Leg A / short Leg B: pay ra, receive n_b * rb -> net_long_a = -ra + n_b * rb
        net_short_a = ra - Decimal(n_b) * rb
        if net_short_a > _ZERO:
            direction_a = -1  # Short A, Long B
            gross_carry_bp = net_short_a * _BPS
        elif net_short_a < _ZERO:
            direction_a = 1   # Long A, Short B
            gross_carry_bp = (-net_short_a) * _BPS
        else:
            direction_a = 0
            gross_carry_bp = _ZERO

        maker_4leg = _TWO * (maker_a + maker_b)
        taker_4leg = _TWO * (taker_a + taker_b)
        haircut_total = slip_a + slip_b + basis_hc
        net_maker = gross_carry_bp - maker_4leg - haircut_total
        net_taker = gross_carry_bp - taker_4leg - haircut_total

    if direction_a == 0:
        reject_reasons.append("ZERO_SCHEDULE_EDGE")
    gate_net = net_maker if use_maker_for_gate else net_taker
    if gate_net < min_net:
        reject_reasons.append("NET_CAPTURE_BELOW_MIN_THRESHOLD")

    action = "ENTER_SCHEDULE_CARRY" if not reject_reasons else "SKIP"
    if action == "SKIP":
        direction_a = 0

    payload: Dict[str, Any] = {
        "coin": sym,
        "now_ms": now,
        "leg_a_venue": va,
        "leg_b_venue": vb,
        "leg_a_settlement_ms": settle_a,
        "entry_ms": entry_ms,
        "exit_ms": exit_ms,
        "base_interval_a_h": base_iv_a,
        "active_interval_a_h": act_iv_a,
        "interval_shortened": shortened,
        "shortening_transition": transition,
        "interval_b_h": iv_b,
        "leg_b_settlements_in_window": n_b,
        "rate_a": ra,
        "rate_b": rb,
        "annualized_rate_a": _q(ann_a),
        "annualized_rate_b": _q(ann_b),
        "annualized_spread": _q(ann_spread),
        "direction_leg_a": direction_a,
        "gross_carry_bp": _q(gross_carry_bp),
        "maker_4leg_fee_bp": _q(maker_4leg),
        "taker_4leg_fee_bp": _q(taker_4leg),
        "slippage_and_basis_haircut_bp": _q(haircut_total),
        "net_maker_bp": _q(net_maker),
        "net_taker_bp": _q(net_taker),
        "action": action,
        "reject_reasons": tuple(reject_reasons),
    }
    return H6ScheduleMismatchDecision(**payload, snapshot_sha256=compute_snapshot_sha256(payload))


# --------------------------------------------------------------------------- H7: Funding-Cap Dislocation
def evaluate_h7_funding_cap_dislocation(
    *,
    coin: str,
    now_ms: int,
    telemetry_timestamp_ms: int,
    funding_rate_hourly: Decimal,
    prev_funding_rate_hourly: Decimal,
    perp_spot_premium: Decimal,
    prev_perp_spot_premium: Decimal,
    venue: str = "hyperliquid",
    venue_cap_hourly: Decimal = HL_FUNDING_CAP_HOURLY,
    prior_cap_pinned: bool = False,
    expected_hold_hours: Decimal = Decimal("6"),
    convergence_capture_frac: Decimal = H7_CONVERGENCE_CAPTURE_FRAC,
    min_convergence_premium: Decimal = H7_MIN_CONVERGENCE_PREMIUM,
    slippage_side_bp: Decimal = Decimal("2"),
    max_age_ms: int = 300_000,
) -> H7CapDislocationDecision:
    """Detect venue funding-cap breaches and score post-peak basis convergence trades."""
    sym = _validate_coin(coin)
    now = _timestamp_ms(now_ms, "now_ms")
    _check_freshness(telemetry_timestamp_ms, now, max_age_ms, label="h7_telemetry")
    v = _validate_venue(venue, "venue")
    r_now = _decimal(funding_rate_hourly, "funding_rate_hourly")
    r_prev = _decimal(prev_funding_rate_hourly, "prev_funding_rate_hourly")
    p_now = _decimal(perp_spot_premium, "perp_spot_premium")
    p_prev = _decimal(prev_perp_spot_premium, "prev_perp_spot_premium")
    cap = _positive(venue_cap_hourly, "venue_cap_hourly")
    hold_h = _positive(expected_hold_hours, "expected_hold_hours")
    capture = _decimal(convergence_capture_frac, "convergence_capture_frac", minimum=Decimal("0.01"), maximum=_ONE)
    min_prem = _non_negative(min_convergence_premium, "min_convergence_premium")
    slip_side = _non_negative(slippage_side_bp, "slippage_side_bp")
    if not isinstance(prior_cap_pinned, bool):
        raise ValueError("prior_cap_pinned must be bool")

    maker_side, taker_side = VENUE_FEES_BP[v]

    with localcontext(_CALC_CTX):
        util_now = abs(r_now) / cap
        util_prev = abs(r_prev) / cap
        excess_over_cap = max(_ZERO, abs(p_now) - cap)
        was_pinned = prior_cap_pinned or util_prev >= H7_CAP_PIN_RATIO or abs(p_prev) > cap
        pressure_releasing = (abs(r_now) < abs(r_prev)) or (abs(p_now) < abs(p_prev))
        still_pinned_or_building = (util_now >= H7_CAP_PIN_RATIO) and (abs(p_now) >= abs(p_prev))

        maker_rt = _TWO * maker_side
        taker_rt = _TWO * taker_side
        slip_rt = _TWO * slip_side

        if still_pinned_or_building and abs(p_now) > cap:
            regime = "CAP_BREACHED_PINNED"
            action = "WAIT_FOR_CAP_RELEASE"
            direction = 0
            gross_conv_bp = _ZERO
            resid_fund_bp = _ZERO
            net_maker = _ZERO
            net_taker = _ZERO
            reason = "CAP_STILL_PINNED_AND_ACCELERATING_DO_NOT_FADE_YET"
        elif was_pinned and pressure_releasing and abs(p_now) >= min_prem:
            regime = "CAP_RELEASE_CONVERGENCE"
            # Short perp / long spot if perp trades above spot (p_now > 0); opposite if p_now < 0
            direction = -_sign(p_now)
            gross_conv_bp = abs(p_now) * capture * _BPS
            # When short perp during positive funding (direction=-1, r_now>0), we RECEIVE funding (+).
            # Conservative 50% decay on residual hourly funding over hold_h.
            resid_fund_bp = (-Decimal(direction)) * r_now * hold_h * Decimal("0.5") * _BPS
            net_maker = gross_conv_bp + resid_fund_bp - maker_rt - slip_rt
            net_taker = gross_conv_bp + resid_fund_bp - taker_rt - slip_rt
            if net_maker > _ZERO:
                action = "ENTER_CONVERGENCE"
                reason = "CAP_PRESSURE_RELEASING_WITH_POSITIVE_CONVERGENCE_EDGE"
            else:
                action = "NO_SIGNAL"
                direction = 0
                reason = "CONVERGENCE_EDGE_BELOW_COSTS"
        elif abs(r_now) >= H7_NEAR_CAP_HOURLY_THRESHOLD or abs(p_now) >= cap:
            regime = "NEAR_CAP_EXTREME"
            action = "MONITOR_NEAR_CAP"
            direction = 0
            gross_conv_bp = _ZERO
            resid_fund_bp = _ZERO
            net_maker = _ZERO
            net_taker = _ZERO
            reason = "EXTREME_FUNDING_BELOW_HARD_CAP_RELEASE_TRIGGER"
        else:
            regime = "NORMAL"
            action = "NO_SIGNAL"
            direction = 0
            gross_conv_bp = _ZERO
            resid_fund_bp = _ZERO
            net_maker = _ZERO
            net_taker = _ZERO
            reason = "WITHIN_NORMAL_FUNDING_BAND"

    payload: Dict[str, Any] = {
        "coin": sym,
        "venue": v,
        "now_ms": now,
        "funding_rate_hourly": r_now,
        "prev_funding_rate_hourly": r_prev,
        "venue_cap_hourly": cap,
        "cap_utilization": _q(util_now),
        "perp_spot_premium": p_now,
        "prev_perp_spot_premium": p_prev,
        "premium_excess_over_cap": _q(excess_over_cap, _Q6),
        "regime": regime,
        "direction": direction,
        "expected_convergence_gross_bp": _q(gross_conv_bp),
        "expected_residual_funding_bp": _q(resid_fund_bp),
        "maker_rt_fee_bp": _q(maker_rt),
        "taker_rt_fee_bp": _q(taker_rt),
        "slippage_rt_bp": _q(slip_rt),
        "expected_net_maker_bp": _q(net_maker),
        "expected_net_taker_bp": _q(net_taker),
        "action": action,
        "reason": reason,
    }
    return H7CapDislocationDecision(**payload, snapshot_sha256=compute_snapshot_sha256(payload))


def backtest_h7_extreme_convergence(
    bars_by_coin: Mapping[str, Sequence[HourlyBar]],
    hl_funding_by_coin: Mapping[str, Sequence[FundingPrint]],
    *,
    peak_rate_threshold: Decimal = H7_NEAR_CAP_HOURLY_THRESHOLD,
    hold_hours: int = 6,
    maker_fee_bp: Decimal = HL_MAKER_FEE_BP,
    taker_fee_bp: Decimal = HL_TAKER_FEE_BP,
    slippage_side_bp: Decimal = _ZERO,
    control_draws: int = H5_DEFAULT_CONTROL_DRAWS,
    seed: int = H5_DEFAULT_SEED,
) -> Dict[str, Any]:
    """Strictly causal H7 post-peak extreme-funding convergence backtest on hourly bars & funding.

    Entry rule at hour ``t`` (using only funding settled ``<= t``):
      - Prior hour ``t - 1h`` reached ``|r_{t-1}| >= peak_rate_threshold``
      - Current hour ``t`` begins releasing: ``|r_t| < |r_{t-1}|`` and ``sign(r_t) == sign(r_{t-1})``
      - Enter ``direction = -sign(r_{t-1})`` at bar-close ``t`` and hold for ``hold_hours``
        contiguous hourly bars, accounting for all HL hourly funding settlements in ``(t, t + hold_hours]``.
    """
    thresh = _positive(peak_rate_threshold, "peak_rate_threshold")
    hold_h = _integer(hold_hours, "hold_hours", minimum=1, maximum=72)
    m_fee = _non_negative(maker_fee_bp, "maker_fee_bp")
    t_fee = _non_negative(taker_fee_bp, "taker_fee_bp")
    slip = _non_negative(slippage_side_bp, "slippage_side_bp")
    n_draws = _integer(control_draws, "control_draws", minimum=1, maximum=5000)
    rng_seed = _integer(seed, "seed", minimum=0)

    maker_rt = _TWO * (m_fee + slip)
    taker_rt = _TWO * (t_fee + slip)

    events: List[Dict[str, Any]] = []
    control_pool: List[Tuple[Decimal, Decimal]] = []

    for raw_coin in sorted(bars_by_coin.keys()):
        sym = _validate_coin(raw_coin)
        bars = bars_by_coin[raw_coin]
        f_prints = sorted(hl_funding_by_coin.get(raw_coin, ()), key=lambda x: x.timestamp_ms)
        if not bars or len(f_prints) < 2:
            continue
        bar_map = {b.timestamp_ms: b for b in bars}
        fund_map = {f.timestamp_ms: f.rate for f in f_prints}
        next_allowed_entry_ms = 0

        for idx in range(1, len(f_prints)):
            f_prev = f_prints[idx - 1]
            f_cur = f_prints[idx]
            if f_cur.timestamp_ms - f_prev.timestamp_ms != _HOUR_MS:
                continue
            entry_ms = f_cur.timestamp_ms
            exit_ms = entry_ms + hold_h * _HOUR_MS
            # Price at entry_ms is close of bar opening at entry_ms - 1h;
            # Price at exit_ms is close of bar opening at exit_ms - 1h.
            entry_bar = bar_map.get(entry_ms - _HOUR_MS)
            exit_bar = bar_map.get(exit_ms - _HOUR_MS)
            if entry_bar is None or exit_bar is None:
                continue

            # Sum HL funding strictly in (entry_ms, exit_ms]
            fund_sum = _ZERO
            for h_step in range(1, hold_h + 1):
                fund_sum += fund_map.get(entry_ms + h_step * _HOUR_MS, _ZERO)

            with localcontext(_CALC_CTX):
                raw_ret = (exit_bar.close / entry_bar.close) - _ONE

                is_release = (
                    entry_ms >= next_allowed_entry_ms
                    and abs(f_prev.rate) >= thresh
                    and abs(f_cur.rate) < abs(f_prev.rate)
                    and _sign(f_cur.rate) == _sign(f_prev.rate)
                )
                if is_release:
                    next_allowed_entry_ms = exit_ms
                    direction = -_sign(f_prev.rate)
                    price_bp = Decimal(direction) * raw_ret * _BPS
                    # Holding short (direction=-1) when funding > 0 earns funding (-direction * fund_sum)
                    fund_pnl_bp = (-Decimal(direction)) * fund_sum * _BPS
                    gross_bp = price_bp + fund_pnl_bp
                    net_m = gross_bp - maker_rt
                    net_t = gross_bp - taker_rt
                    events.append({
                        "coin": sym,
                        "entry_ms": entry_ms,
                        "exit_ms": exit_ms,
                        "peak_rate": _dec_str(f_prev.rate),
                        "release_rate": _dec_str(f_cur.rate),
                        "direction": direction,
                        "price_return_bp": _q(price_bp),
                        "funding_pnl_bp": _q(fund_pnl_bp),
                        "gross_pnl_bp": _q(gross_bp),
                        "net_maker_bp": _q(net_m),
                        "net_taker_bp": _q(net_t),
                    })
                else:
                    ctrl_dir = -_sign(f_prev.rate) if f_prev.rate != _ZERO else -1
                    c_gross = (Decimal(ctrl_dir) * raw_ret + (-Decimal(ctrl_dir)) * fund_sum) * _BPS
                    control_pool.append((c_gross, c_gross - maker_rt))

    n = len(events)
    with localcontext(_CALC_CTX):
        if n > 0:
            n_dec = Decimal(n)
            mean_g = sum((e["gross_pnl_bp"] for e in events), _ZERO) / n_dec
            mean_m = sum((e["net_maker_bp"] for e in events), _ZERO) / n_dec
            mean_t = sum((e["net_taker_bp"] for e in events), _ZERO) / n_dec
            win_g = Decimal(sum(1 for e in events if e["gross_pnl_bp"] > _ZERO)) / n_dec
            win_m = Decimal(sum(1 for e in events if e["net_maker_bp"] > _ZERO)) / n_dec
        else:
            mean_g = mean_m = mean_t = win_g = win_m = _ZERO

        rng = random.Random(rng_seed)
        if n > 0 and control_pool:
            sample_k = min(n, len(control_pool))
            k_dec = Decimal(sample_k)
            cg_draws: List[Decimal] = []
            cm_draws: List[Decimal] = []
            for _ in range(n_draws):
                picks = rng.sample(range(len(control_pool)), sample_k)
                cg_draws.append(sum((control_pool[p][0] for p in picks), _ZERO) / k_dec)
                cm_draws.append(sum((control_pool[p][1] for p in picks), _ZERO) / k_dec)
            c_mean_g = sum(cg_draws, _ZERO) / Decimal(n_draws)
            c_mean_m = sum(cm_draws, _ZERO) / Decimal(n_draws)
            var_m = (
                sum(((x - c_mean_m) ** 2 for x in cm_draws), _ZERO) / Decimal(n_draws - 1)
                if n_draws > 1
                else _ZERO
            )
            c_std_m = var_m.sqrt() if var_m > _ZERO else _ZERO
            z_m = (mean_m - c_mean_m) / c_std_m if c_std_m > _ZERO else _ZERO
        else:
            c_mean_g = c_mean_m = c_std_m = z_m = _ZERO

    prefix_sig = hashlib.sha256(
        canonical_json([
            {
                "coin": e["coin"],
                "entry_ms": e["entry_ms"],
                "direction": e["direction"],
                "peak_rate": e["peak_rate"],
                "release_rate": e["release_rate"],
            }
            for e in events
        ]).encode("utf-8")
    ).hexdigest()

    out: Dict[str, Any] = {
        "peak_rate_threshold": _dec_str(thresh),
        "hold_hours": hold_h,
        "n_events": n,
        "mean_gross_bp": _q(mean_g),
        "mean_maker_net_bp": _q(mean_m),
        "mean_taker_net_bp": _q(mean_t),
        "win_rate_gross": _q(win_g),
        "win_rate_maker": _q(win_m),
        "control_draws": n_draws,
        "control_mean_gross_bp": _q(c_mean_g),
        "control_mean_maker_bp": _q(c_mean_m),
        "control_std_maker_bp": _q(c_std_m),
        "z_vs_control_maker": _q(z_m),
        "events": events[:25],
        "prefix_sha256_full": prefix_sig,
    }
    out["snapshot_sha256"] = compute_snapshot_sha256(out)
    return out


def h7_signal_prefix_sha256(
    bars_by_coin: Mapping[str, Sequence[HourlyBar]],
    hl_funding_by_coin: Mapping[str, Sequence[FundingPrint]],
    *,
    cutoff_ms: int,
    peak_rate_threshold: Decimal = H7_NEAR_CAP_HOURLY_THRESHOLD,
    hold_hours: int = 6,
) -> str:
    """Canonical SHA-256 of all non-overlapping H7 peak-release entry signals with ``entry_ms <= cutoff_ms``."""
    cut = _timestamp_ms(cutoff_ms, "cutoff_ms")
    thresh = _positive(peak_rate_threshold, "peak_rate_threshold")
    hold_h = _integer(hold_hours, "hold_hours", minimum=1, maximum=72)
    signals: List[Dict[str, Any]] = []
    for raw_coin in sorted(bars_by_coin.keys()):
        sym = _validate_coin(raw_coin)
        f_prints = sorted(hl_funding_by_coin.get(raw_coin, ()), key=lambda x: x.timestamp_ms)
        next_allowed_entry_ms = 0
        for idx in range(1, len(f_prints)):
            f_prev = f_prints[idx - 1]
            f_cur = f_prints[idx]
            if f_cur.timestamp_ms > cut:
                continue
            if f_cur.timestamp_ms - f_prev.timestamp_ms != _HOUR_MS:
                continue
            if (
                f_cur.timestamp_ms >= next_allowed_entry_ms
                and abs(f_prev.rate) >= thresh
                and abs(f_cur.rate) < abs(f_prev.rate)
                and _sign(f_cur.rate) == _sign(f_prev.rate)
            ):
                next_allowed_entry_ms = f_cur.timestamp_ms + hold_h * _HOUR_MS
                signals.append({
                    "coin": sym,
                    "entry_ms": f_cur.timestamp_ms,
                    "direction": -_sign(f_prev.rate),
                    "peak_rate": _dec_str(f_prev.rate),
                    "release_rate": _dec_str(f_cur.rate),
                })
    signals.sort(key=lambda s: (s["entry_ms"], s["coin"]))
    return hashlib.sha256(canonical_json(signals).encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- H8: New Listing / Hyperp Carry
def evaluate_h8_new_listing_carry(
    *,
    coin: str,
    now_ms: int,
    telemetry_timestamp_ms: int,
    listing_timestamp_ms: int,
    hl_funding_rate_hourly: Decimal,
    hl_orderbook_depth_usd: Decimal,
    hedge_venue: str,
    hedge_orderbook_depth_usd: Decimal,
    desired_notional_usd: Decimal,
    hedge_venue_available: bool = True,
    is_hyperp_premarket: bool = False,
    hedge_funding_rate_apr: Decimal = _ZERO,
    borrow_rate_apr: Decimal = _ZERO,
    borrow_available_usd: Decimal = _ZERO,
    expected_hold_hours: Decimal = Decimal("12"),
    decay_factor: Decimal = H8_DEFAULT_DECAY_FACTOR,
    max_listing_age_hours: Decimal = H8_MAX_LISTING_AGE_HOURS,
    min_depth_usd: Decimal = H8_DEFAULT_MIN_DEPTH_USD,
    max_depth_fraction: Decimal = H8_DEFAULT_MAX_DEPTH_FRAC,
    max_borrow_rate_apr: Decimal = H8_DEFAULT_MAX_BORROW_APR,
    min_net_carry_bp: Decimal = H8_DEFAULT_MIN_NET_CARRY_BP,
    hyperp_size_cap_usd: Decimal = H8_DEFAULT_HYPERP_CAP_USD,
    hyperp_haircut_bp: Decimal = H8_DEFAULT_HYPERP_HAIRCUT_BP,
    slippage_total_bp: Decimal = Decimal("6"),
    use_maker_for_gate: bool = False,
    max_age_ms: int = 300_000,
) -> H8NewListingCarryDecision:
    """Score hedged H8 first-72h new-listing / hyperp extreme funding carry with hard liquidity & borrow caps."""
    sym = _validate_coin(coin)
    now = _timestamp_ms(now_ms, "now_ms")
    _check_freshness(telemetry_timestamp_ms, now, max_age_ms, label="h8_telemetry")
    listed_at = _timestamp_ms(listing_timestamp_ms, "listing_timestamp_ms")
    if listed_at > now:
        raise ValueError(f"listing_timestamp_ms ({listed_at}) cannot be in the future relative to now_ms ({now})")
    hl_r = _decimal(hl_funding_rate_hourly, "hl_funding_rate_hourly")
    hl_depth = _non_negative(hl_orderbook_depth_usd, "hl_orderbook_depth_usd")
    if not isinstance(hedge_venue, str) or not hedge_venue.strip():
        raise ValueError("hedge_venue must be a non-empty string")
    h_venue = hedge_venue.strip().lower()
    h_depth = _non_negative(hedge_orderbook_depth_usd, "hedge_orderbook_depth_usd")
    notional = _positive(desired_notional_usd, "desired_notional_usd")
    if not isinstance(hedge_venue_available, bool):
        raise ValueError("hedge_venue_available must be bool")
    if not isinstance(is_hyperp_premarket, bool):
        raise ValueError("is_hyperp_premarket must be bool")
    h_fund_apr = _decimal(hedge_funding_rate_apr, "hedge_funding_rate_apr")
    b_rate_apr = _non_negative(borrow_rate_apr, "borrow_rate_apr")
    b_avail = _non_negative(borrow_available_usd, "borrow_available_usd")
    hold_h = _positive(expected_hold_hours, "expected_hold_hours")
    decay = _decimal(decay_factor, "decay_factor", minimum=Decimal("0.05"), maximum=_ONE)
    max_age_h = _positive(max_listing_age_hours, "max_listing_age_hours")
    min_d = _positive(min_depth_usd, "min_depth_usd")
    max_d_frac = _decimal(max_depth_fraction, "max_depth_fraction", minimum=Decimal("0.01"), maximum=_ONE)
    max_b_apr = _non_negative(max_borrow_rate_apr, "max_borrow_rate_apr")
    min_net = _non_negative(min_net_carry_bp, "min_net_carry_bp")
    hyp_cap = _positive(hyperp_size_cap_usd, "hyperp_size_cap_usd")
    hyp_hc = _non_negative(hyperp_haircut_bp, "hyperp_haircut_bp") if is_hyperp_premarket else _ZERO
    slip_bp = _non_negative(slippage_total_bp, "slippage_total_bp")

    reject_reasons: List[str] = []

    with localcontext(_CALC_CTX):
        age_hours = Decimal(now - listed_at) / Decimal(_HOUR_MS)
        rem_hours = max(_ZERO, max_age_h - age_hours)
        eff_hold = min(hold_h, rem_hours) if rem_hours > _ZERO else _ZERO
        hl_apr = annualize_funding_rate(hl_r, 1)

        if age_hours > max_age_h or rem_hours <= _ZERO:
            reject_reasons.append("LISTING_WINDOW_EXPIRED")
        if not hedge_venue_available:
            reject_reasons.append("NO_EXECUTABLE_HEDGE_VENUE")
        if hl_depth < min_d:
            reject_reasons.append("INSUFFICIENT_HL_ORDERBOOK_DEPTH")
        if h_depth < min_d:
            reject_reasons.append("INSUFFICIENT_HEDGE_ORDERBOOK_DEPTH")

        depth_cap = min(hl_depth, h_depth) * max_d_frac
        approved_size = min(notional, depth_cap)
        if is_hyperp_premarket:
            approved_size = min(approved_size, hyp_cap)
        if approved_size < Decimal("10"):
            reject_reasons.append("APPROVED_NOTIONAL_BELOW_MIN_ORDER")

        if hl_r == _ZERO:
            direction_hl = 0
            reject_reasons.append("ZERO_HL_FUNDING")
        else:
            # Positive HL funding -> short HL perp (-1), long hedge; negative -> long HL perp (+1), short hedge
            direction_hl = -1 if hl_r > _ZERO else 1

        # Borrow checks apply when we must short the hedge leg (direction_hl == +1, i.e., long HL perp / short hedge)
        needs_short_borrow = direction_hl == 1 and ("spot" in h_venue or b_rate_apr > _ZERO)
        if needs_short_borrow:
            if b_rate_apr > max_b_apr:
                reject_reasons.append("BORROW_RATE_CAP_EXCEEDED")
            if b_avail < approved_size:
                reject_reasons.append("INSUFFICIENT_BORROW_AVAILABILITY")

        # Hedge venue fees (default to Binance spot/perp tier if custom spot hedge)
        h_maker, h_taker = VENUE_FEES_BP.get(h_venue, (BINANCE_MAKER_FEE_BP, BINANCE_TAKER_FEE_BP))
        maker_fees_bp = _TWO * (HL_MAKER_FEE_BP + h_maker)
        taker_fees_bp = _TWO * (HL_TAKER_FEE_BP + h_taker)

        decayed_gross_bp = abs(hl_r) * decay * eff_hold * _BPS
        # Cost of hedge leg over eff_hold:
        # If direction_hl == -1 (long hedge): long hedge pays positive hedge_funding_rate_apr
        # If direction_hl == +1 (short hedge): short hedge pays borrow_rate_apr and receives positive hedge funding
        if direction_hl == -1:
            eff_hedge_apr = h_fund_apr
        elif direction_hl == 1:
            eff_hedge_apr = b_rate_apr - h_fund_apr
        else:
            eff_hedge_apr = _ZERO
        hedge_cost_bp = (eff_hedge_apr * (eff_hold / _HOURS_PER_YEAR)) * _BPS

        net_maker_bp = decayed_gross_bp - hedge_cost_bp - maker_fees_bp - slip_bp - hyp_hc
        net_taker_bp = decayed_gross_bp - hedge_cost_bp - taker_fees_bp - slip_bp - hyp_hc

        gate_net = net_maker_bp if use_maker_for_gate else net_taker_bp
        if gate_net < min_net:
            reject_reasons.append("NET_CARRY_BELOW_MIN_THRESHOLD")

    action = "ENTER_HEDGED_CARRY" if not reject_reasons else "REJECT"
    if action == "REJECT":
        direction_hl = 0
        approved_size = _ZERO

    payload: Dict[str, Any] = {
        "coin": sym,
        "now_ms": now,
        "listing_timestamp_ms": listed_at,
        "hours_since_listing": _q(age_hours),
        "remaining_window_hours": _q(rem_hours),
        "is_hyperp_premarket": is_hyperp_premarket,
        "hl_funding_rate_hourly": hl_r,
        "hl_funding_apr": _q(hl_apr),
        "hedge_venue": h_venue,
        "hedge_funding_or_borrow_apr": _q(eff_hedge_apr),
        "direction_hl": direction_hl,
        "approved_notional_usd": _q(approved_size),
        "expected_hold_hours": _q(eff_hold),
        "decayed_gross_carry_bp": _q(decayed_gross_bp),
        "hedge_cost_bp": _q(hedge_cost_bp),
        "maker_fees_bp": _q(maker_fees_bp),
        "taker_fees_bp": _q(taker_fees_bp),
        "slippage_bp": _q(slip_bp),
        "hyperp_haircut_bp": _q(hyp_hc),
        "expected_net_maker_bp": _q(net_maker_bp),
        "expected_net_taker_bp": _q(net_taker_bp),
        "action": action,
        "reject_reasons": tuple(reject_reasons),
    }
    return H8NewListingCarryDecision(**payload, snapshot_sha256=compute_snapshot_sha256(payload))


# --------------------------------------------------------------------------- local data I/O & empirical study
def _index_to_hour_ms_list(index: Any) -> List[int]:
    """Vectorized conversion of a pandas DatetimeIndex (UTC/naive) floored to whole UTC hour epoch ms."""
    import pandas as pd

    idx = pd.DatetimeIndex(index)
    if idx.tz is not None:
        idx = idx.tz_convert("UTC").tz_localize(None)
    floored = idx.floor("h")
    return [int(ns // 1_000_000) for ns in floored.asi8.tolist()]


def _float_to_decimal_safe(val: Any) -> Optional[Decimal]:
    if val is None:
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f):
        return None
    return Decimal(f"{f:.12f}").normalize()


def load_local_funding_and_hl_data(
    data_root: Path,
) -> Tuple[
    Dict[str, List[HourlyBar]],
    Dict[str, List[FundingPrint]],
    Dict[str, List[FundingPrint]],
    Dict[str, List[FundingPrint]],
]:
    """Read local parquet caches under ``data/live_hl`` and ``data/funding`` (read-only).

    Returns:
      - ``live_hl_bars``: hourly OHLCV closes from ``data/live_hl/<COIN>_1h.parquet``
      - ``live_hl_funding``: hourly HL funding from ``data/live_hl/<COIN>_funding.parquet``
      - ``archive_bn_funding``: discrete Binance funding from ``data/funding/binance_<COIN>USDT.parquet``
      - ``archive_hl_funding``: full 2024–2026 HL funding from ``data/funding/hyperliquid_<COIN>.parquet``
    """
    import pandas as pd

    root = Path(data_root)
    live_dir = root / "live_hl"
    fund_dir = root / "funding"
    if not live_dir.is_dir() and not fund_dir.is_dir():
        raise FileNotFoundError(f"Neither {live_dir} nor {fund_dir} exists")

    live_bars: Dict[str, List[HourlyBar]] = {}
    live_fund: Dict[str, List[FundingPrint]] = {}
    bn_fund: Dict[str, List[FundingPrint]] = {}
    hl_arch: Dict[str, List[FundingPrint]] = {}

    if live_dir.is_dir():
        for bar_path in sorted(live_dir.glob("*_1h.parquet")):
            coin = bar_path.stem.replace("_1h", "").upper()
            df = pd.read_parquet(bar_path)
            rows_by_ts: Dict[int, HourlyBar] = {}
            ts_list = _index_to_hour_ms_list(df.index)
            closes = df["close"].tolist() if "close" in df.columns else []
            vols = df["volume"].tolist() if "volume" in df.columns else [0.0] * len(closes)
            for t_ms, c_raw, v_raw in zip(ts_list, closes, vols):
                c_dec = _float_to_decimal_safe(c_raw)
                v_dec = _float_to_decimal_safe(v_raw)
                if c_dec is None or c_dec <= _ZERO or v_dec is None or v_dec < _ZERO:
                    continue
                rows_by_ts[t_ms] = HourlyBar(timestamp_ms=t_ms, close=c_dec, volume=v_dec)
            if rows_by_ts:
                live_bars[coin] = [rows_by_ts[k] for k in sorted(rows_by_ts)]

        for fp_path in sorted(live_dir.glob("*_funding.parquet")):
            coin = fp_path.stem.replace("_funding", "").upper()
            df = pd.read_parquet(fp_path)
            prints_by_ts: Dict[int, FundingPrint] = {}
            ts_list = _index_to_hour_ms_list(df.index)
            rates = df["rate"].tolist() if "rate" in df.columns else []
            for t_ms, r_raw in zip(ts_list, rates):
                r_dec = _float_to_decimal_safe(r_raw)
                if r_dec is None:
                    continue
                prints_by_ts[t_ms] = FundingPrint(
                    timestamp_ms=t_ms, rate=r_dec, venue="hyperliquid", interval_h=1
                )
            if prints_by_ts:
                live_fund[coin] = [prints_by_ts[k] for k in sorted(prints_by_ts)]

    if fund_dir.is_dir():
        for bn_path in sorted(fund_dir.glob("binance_*USDT.parquet")):
            stem = bn_path.stem
            if stem.endswith("_2022"):
                continue
            coin = stem[len("binance_") : -len("USDT")].upper()
            df = pd.read_parquet(bn_path)
            raw_pts: Dict[int, Decimal] = {}
            ts_list = _index_to_hour_ms_list(df.index)
            rates = df["rate"].tolist() if "rate" in df.columns else []
            for t_ms, r_raw in zip(ts_list, rates):
                r_dec = _float_to_decimal_safe(r_raw)
                if r_dec is None:
                    continue
                raw_pts[t_ms] = r_dec
            sorted_ts = sorted(raw_pts)
            prints: List[FundingPrint] = []
            for idx, t_ms in enumerate(sorted_ts):
                iv = _infer_causal_interval_h(sorted_ts, idx, default_interval_h=8)
                prints.append(FundingPrint(timestamp_ms=t_ms, rate=raw_pts[t_ms], venue="binance", interval_h=iv))
            if prints:
                bn_fund[coin] = prints

        for hl_path in sorted(fund_dir.glob("hyperliquid_*.parquet")):
            coin = hl_path.stem[len("hyperliquid_") :].upper()
            df = pd.read_parquet(hl_path)
            raw_pts = {}
            ts_list = _index_to_hour_ms_list(df.index)
            rates = df["rate"].tolist() if "rate" in df.columns else []
            for t_ms, r_raw in zip(ts_list, rates):
                r_dec = _float_to_decimal_safe(r_raw)
                if r_dec is None:
                    continue
                raw_pts[t_ms] = r_dec
            if raw_pts:
                hl_arch[coin] = [
                    FundingPrint(timestamp_ms=t_ms, rate=raw_pts[t_ms], venue="hyperliquid", interval_h=1)
                    for t_ms in sorted(raw_pts)
                ]

    return live_bars, live_fund, bn_fund, hl_arch


def _audit_cap_episodes(
    funding_by_coin: Mapping[str, Sequence[FundingPrint]],
    cap_threshold: Decimal,
    reversion_hours: int = 24,
) -> Dict[str, Any]:
    """Audit hard-cap or extreme funding episodes and subsequent funding mean-reversion."""
    thresh = _positive(cap_threshold, "cap_threshold")
    episodes: List[Dict[str, Any]] = []
    reversion_ratios: List[Decimal] = []
    for coin in sorted(funding_by_coin.keys()):
        prints = funding_by_coin[coin]
        if not prints:
            continue
        by_ts = {p.timestamp_ms: p.rate for p in prints}
        in_ep = False
        for p in prints:
            if abs(p.rate) >= thresh:
                if not in_ep:
                    in_ep = True
                    fut = by_ts.get(p.timestamp_ms + reversion_hours * _HOUR_MS)
                    rev_pct: Optional[Decimal] = None
                    if fut is not None and abs(p.rate) > _ZERO:
                        with localcontext(_CALC_CTX):
                            rev_pct = (abs(p.rate) - abs(fut)) / abs(p.rate)
                        reversion_ratios.append(rev_pct)
                    episodes.append({
                        "coin": coin,
                        "timestamp_ms": p.timestamp_ms,
                        "rate": _dec_str(p.rate),
                        "rate_after_24h": None if fut is None else _dec_str(fut),
                        "reversion_fraction_24h": None if rev_pct is None else _dec_str(_q(rev_pct)),
                    })
            else:
                in_ep = False

    with localcontext(_CALC_CTX):
        mean_rev = (
            sum(reversion_ratios, _ZERO) / Decimal(len(reversion_ratios))
            if reversion_ratios
            else _ZERO
        )
        reverted_share = (
            Decimal(sum(1 for r in reversion_ratios if r > _ZERO)) / Decimal(len(reversion_ratios))
            if reversion_ratios
            else _ZERO
        )
    return {
        "threshold": _dec_str(thresh),
        "n_coins_scanned": len(funding_by_coin),
        "n_distinct_episodes": len(episodes),
        "mean_24h_abs_rate_reversion_frac": _q(mean_rev),
        "reverted_within_24h_share": _q(reverted_share),
        "sample_episodes": episodes[:15],
    }


def run_local_data_study(
    data_root: Path,
    *,
    control_draws: int = H5_DEFAULT_CONTROL_DRAWS,
    seed: int = H5_DEFAULT_SEED,
) -> Dict[str, Any]:
    """Execute H5 and H7 empirical tests on local ``data/funding`` and ``data/live_hl`` caches."""
    live_bars, live_fund, bn_fund, hl_arch = load_local_funding_and_hl_data(data_root)

    # Overlap universe where HL 1h prices, HL funding, and Binance funding all exist
    overlap_coins = sorted(set(live_bars) & set(live_fund) & set(bn_fund))
    # Restrict overlap bars to the period covered by Binance archive (avoid silent fallback)
    overlap_bars: Dict[str, List[HourlyBar]] = {}
    overlap_hl: Dict[str, List[FundingPrint]] = {}
    overlap_bn: Dict[str, List[FundingPrint]] = {}
    for c in overlap_coins:
        bn_max_ts = bn_fund[c][-1].timestamp_ms
        bn_min_ts = bn_fund[c][0].timestamp_ms
        overlap_bars[c] = [b for b in live_bars[c] if bn_min_ts <= b.timestamp_ms <= bn_max_ts]
        overlap_hl[c] = [f for f in live_fund[c] if bn_min_ts <= f.timestamp_ms <= bn_max_ts + _HOUR_MS]
        overlap_bn[c] = bn_fund[c]

    h5_bn_summary, _ = backtest_h5_settlement_drift(
        overlap_bars,
        overlap_bn,
        overlap_hl,
        min_signal_rate=H5_DEFAULT_MIN_CEX_RATE,
        maker_fee_bp=HL_MAKER_FEE_BP,
        taker_fee_bp=HL_TAKER_FEE_BP,
        control_draws=control_draws,
        seed=seed,
    )

    h5_hl_only_summary, _ = backtest_h5_settlement_drift(
        live_bars,
        {},
        live_fund,
        min_signal_rate=H5_DEFAULT_MIN_CEX_RATE,
        maker_fee_bp=HL_MAKER_FEE_BP,
        taker_fee_bp=HL_TAKER_FEE_BP,
        control_draws=control_draws,
        seed=seed,
    )

    # H7 Hard-Cap Audit (90% of HL 0.50%/h native cap = 0.0045)
    h7_hard_cap_live_hl = _audit_cap_episodes(live_fund, cap_threshold=Decimal("0.0045"))
    h7_hard_cap_archive_hl = _audit_cap_episodes(hl_arch, cap_threshold=Decimal("0.0045"))
    h7_extreme_archive_hl = _audit_cap_episodes(hl_arch, cap_threshold=H7_NEAR_CAP_HOURLY_THRESHOLD)
    h7_extreme_archive_bn = _audit_cap_episodes(bn_fund, cap_threshold=Decimal("0.0020"))

    # H7 Price+Funding Convergence on live_hl (extreme >= 5 bp/h and stressed >= 2 bp/h)
    h7_conv_5bp = backtest_h7_extreme_convergence(
        live_bars,
        live_fund,
        peak_rate_threshold=H7_NEAR_CAP_HOURLY_THRESHOLD,
        hold_hours=6,
        maker_fee_bp=HL_MAKER_FEE_BP,
        taker_fee_bp=HL_TAKER_FEE_BP,
        control_draws=control_draws,
        seed=seed,
    )
    h7_conv_2bp = backtest_h7_extreme_convergence(
        live_bars,
        live_fund,
        peak_rate_threshold=Decimal("0.0002"),
        hold_hours=6,
        maker_fee_bp=HL_MAKER_FEE_BP,
        taker_fee_bp=HL_TAKER_FEE_BP,
        control_draws=control_draws,
        seed=seed,
    )

    report: Dict[str, Any] = {
        "schema": SCHEMA,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "registry_trials_used": int(REGISTRY_TRIALS),
        "universe": {
            "live_hl_coins": len(live_bars),
            "binance_funding_coins": len(bn_fund),
            "archive_hl_funding_coins": len(hl_arch),
            "overlap_coins_count": len(overlap_coins),
            "overlap_coins": overlap_coins,
        },
        "h5_binance_signal_on_live_hl": asdict(h5_bn_summary),
        "h5_hl_continuous_8h_window_on_live_hl": asdict(h5_hl_only_summary),
        "h7_hard_cap_audit_live_hl_0p45pct_h": h7_hard_cap_live_hl,
        "h7_hard_cap_audit_archive_hl_0p45pct_h": h7_hard_cap_archive_hl,
        "h7_extreme_funding_reversion_archive_hl_5bp_h": h7_extreme_archive_hl,
        "h7_extreme_funding_reversion_archive_bn_20bp_settle": h7_extreme_archive_bn,
        "h7_price_convergence_live_hl_5bp_h": h7_conv_5bp,
        "h7_price_convergence_live_hl_2bp_h": h7_conv_2bp,
    }
    report["snapshot_sha256"] = compute_snapshot_sha256(report)
    return report


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="APEX Detective Funding Loops (H5–H8) offline CLI")
    ap.add_argument("--run-local-data", action="store_true", help="Run H5 & H7 empirical tests on local data/")
    ap.add_argument("--data-root", default="data", help="Path to local APEX data directory")
    ap.add_argument("--control-draws", type=int, default=H5_DEFAULT_CONTROL_DRAWS, help="Random-hour control draws")
    ap.add_argument("--seed", type=int, default=H5_DEFAULT_SEED, help="Deterministic PRNG seed")
    ap.add_argument("--json", action="store_true", help="Print compact canonical JSON output")
    args = ap.parse_args(argv)

    if not args.run_local_data:
        print(
            f"{SCHEMA} (PAPER_SHADOW_ONLY={PAPER_SHADOW_ONLY}, LIVE_ORDER_CAPABLE={LIVE_ORDER_CAPABLE}). "
            "Pass --run-local-data --data-root <path> to run H5/H7 empirical evaluation."
        )
        return 0

    report = run_local_data_study(
        Path(args.data_root),
        control_draws=args.control_draws,
        seed=args.seed,
    )
    if args.json:
        print(canonical_json(report))
    else:
        print(json.dumps(_normalize_for_json(report), indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
