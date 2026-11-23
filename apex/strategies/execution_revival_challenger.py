"""APEX Wave 16B Engine #3 — Registered Execution Revival Challenger.

Strictly implements the ONLY two empirically verified cost-killed execution
revival experiments across all 320 `docs/HL_EDGE.md` clusters — WITHOUT
refitting frozen signals, WITHOUT opening sealed holdouts, and WITHOUT
revisiting dead negative-gross ideas (C76/87, C254/255, C317, etc.):

  * **Arm A — Same-Asset HIP-3 Twins Execution Challenger (C256 / C258-260):**
    Frozen same-asset dual-listing convergence signal (`SKHX/SKHY`,
    `KR200/EWY`, `JP225/EWJ`, and same-asset cross-dex pairs; C256 earned
    +1.80 before-cost Sharpe / -0.20 net under 4h rank-slippage taker fees).
    Compares `IMMEDIATE_TOUCH_CROSS` (both legs immediately cross executable
    opposing touch + taker fee) against `SELECTIVE_PASSIVE_CHALLENGER`
    (strictly causal passive post-only entry on Leg 1 behind displayed queue
    + bounded timeout + mandatory taker fallback cross on Leg 2), charging
    explicit paired execution costs AND explicit orphan-leg adverse selection
    loss whenever Leg 1 fills passively and Leg 2 misses.

  * **Arm B — C293 Registered Execution Harness (C243 Primary + C46 Secondary):**
    Frozen signal-to-order construction and conservative tape execution
    pricing for:
      - `C243` (primary arm): BTC hourly shock lead-lag into alts
        (`|r_btc| > k * sd_btc`, vol-scaled `sign(beta * r_btc - r_alt)`).
      - `C46` (secondary arm): Hyperliquid vs Binance funding + basis carry
        (3-day trailing annualized funding gap >= 30%/yr enter, <= 10%/yr or
        flip exit, max 10 pairs, 10% per side), explicitly enforcing the
        registered **single-leg cost constraint**: ONLY the Hyperliquid leg's
        execution cost can move; the Binance leg remains a fixed taker order
        (`binance_leg_saving_bp == 0`).
    Prices `IMMEDIATE_IOC`, `PASSIVE_BOUNDED_FALLBACK`, and
    `QUEUE_SELECTIVE_MAKER` on identical frozen order lists, computes both
    analytic (mean - 2*SE) and deterministic circular block-bootstrap 95%
    lower-bound execution savings (bps) clustered by decision cycle, and
    enforces the registered C293 acceptance bar:
      - Minimum `56` distinct tape days AND `30` decision cycles
        (strictly fail-closed `INSUFFICIENT_SAMPLE` below either threshold).
      - Conservative lower-bound annualized saving must cover the full
        historical cost deficit (`PASS_DEFICIT_COVERED` vs
        `FAIL_DEFICIT_UNCOVERED`).

================================================================================
FORMAL MATHEMATICAL SPECIFICATION (docs/GROUND_TRUTH.md §0, §1, §2, §4, §6)
================================================================================

1. Constitutional Execution & Provenance Boundaries
   - `EXECUTION_MODE = "PAPER_SHADOW_ONLY"`
   - `LIVE_ORDER_CAPABLE = False`
   - `FEE_SCHEDULE_VERIFIED = False`  (base-tier rates per `apex/venue_profiles.py`
     remain unverified against live venue fee schedules)
   - `CANDIDATE_STATUS = "UNREGISTERED_RESEARCH_CANDIDATE"`
   - Any call with `live=True` fails closed immediately with `PermissionError`.
   - 100% pure Python stdlib ONLY (zero network calls, zero disk I/O, zero
     ambient wall-clock reads, zero secrets). All monetary, fee, slippage,
     PnL, orphan-loss, saving, and deficit arithmetic uses exact
     `decimal.Decimal` with `ROUND_HALF_UP`.

2. Clock Domains, Open-Labelled Bars & Arrival Latency (§0.2, §2, §6.1)
   - All timestamps are naive UTC integer milliseconds.
   - Bars are open-labelled: a bar with open `open_ts_ms` and length
     `bar_duration_ms` closes at `event_ts_ms = open_ts_ms + bar_duration_ms`.
   - Local reception time `arrival_ts_ms` must satisfy `arrival_ts_ms >= event_ts_ms`.
   - Causal visibility at evaluation clock `decision_ts_ms`:
       * Reject (`UNARRIVED_DATA`) if `arrival_ts_ms > decision_ts_ms`.
       * Reject (`STALE_QUOTE`) if `decision_ts_ms - event_ts_ms > max_age_ms`
         (`MAX_BBO_AGE_MS = 30_000 ms` for tape quotes; `MAX_SIGNAL_STALENESS_MS
         = 48h` for daily/hourly signal bars).
       * Reject (`CLOCK_SKEW_EXCEEDED`) if `|clock_skew_ms| > MAX_CLOCK_SKEW_MS`
         (`5_000 ms`).
   - Non-monotonic `event_ts_ms` raises `ValueError`. Non-finite (`NaN`, `±Inf`),
     boolean-as-number, or crossed/non-positive quotes (`bid <= 0` or `ask <= bid`)
     fail closed immediately without entering rolling state or triggering fills.

3. Arm A — HIP-3 Twins Convergence & Orphan-Leg Accounting (C256 / C258-260)
   - Causal log-ratio and trailing median baseline over strictly closed bars `<= t`:
       ratio_t    = ln(mid_{A,t} / mid_{B,t})
       baseline_t = median({ratio_s : max(0, t - W + 1) <= s <= t})
       gap_t      = ratio_t - baseline_t
   - Frozen entry rule (when flat):
       |gap_t| >= theta_enter  AND  |gap_t| * 1e4 >= GATE * RT_touch_bp
     where `GATE = 3.0`,
       hs_k         = ((ask_k - bid_k) / (ask_k + bid_k)) * 1e4
       RT_touch_bp  = 2 * (hs_A + hs_B) + 2 * (f_taker_A + f_taker_B)
     with HIP-3 base-tier fees (`growth`: `0.3 / 0.9 bp`, `standard`: `3.0 / 9.0 bp`).
   - Direction: `sign = +1` if `gap_t > 0` (`side_A = -1` short rich, `side_B = +1`
     long cheap); `sign = -1` if `gap_t < 0` (`side_A = +1`, `side_B = -1`).
   - Frozen exit rule (when paired open):
       sign * gap_t <= theta_leave  OR  (decision_ts_ms - entry_ts_ms) >= max_hold_ms
   - No-mid-fill executable pricing:
       buy_taker_px  = ask * (1 + taker_slip_bp * 1e-4)
       sell_taker_px = bid * (1 - taker_slip_bp * 1e-4)
   - `SELECTIVE_PASSIVE_CHALLENGER` strict causality & orphan accounting:
     * At decision bar `t`, Leg 1 posts post-only at passive touch (`bid_1(t)` buy
       or `ask_1(t)` sell) behind `queue_ahead = queue_frac * touch_sz_1(t)`.
     * Zero bar-close cancel lookahead: passive fills are evaluated ONLY on
       strictly subsequent bars `s > t` from opposing aggressive print volume
       (at-price prints drain `queue_ahead` before filling; through-price prints
       fill up to their size; cancellations ahead are never credited).
     * When Leg 1 fills `q_1 > 0` at bar `s` at `p_lim`, Leg 2 immediately
       attempts mandatory taker cross for matched quantity `q_2`.
       - If Leg 2 fills at `s`: paired entry completes; fees = Leg 1 maker + Leg 2 taker.
       - If Leg 2 MISSES at `s` (IOC rejection, insufficient depth, or stale/invalid
         quote): portfolio holds unhedged orphan Leg 1 until fallback bar `s_fb > s`
         when Leg 2 crosses at `p_{2,fb}(s_fb)` (or Leg 1 emergency-flattens after
         `max_orphan_bars`). Explicit orphan adverse-selection PnL is booked:
           orphan_adverse_pnl = side_2 * q_2 * (p_{2,ref}(s) - p_{2,fb}(s_fb))
         (negative when Leg 2 moves adversely against the unhedged position!).
     * Exact fill-to-close MTM on newly filled inventory at bar `s`:
         mtm_new(s) = side * q * (close_mid(s) - p_fill)
     * Funding sign convention (§1.1): positive funding rate means longs pay shorts:
         funding_pnl = -side * notional * rate
     * Exact accounting identity (Decimal `ROUND_HALF_UP`, zero residual):
         equity_t = initial_equity + realized_net_pnl_t + unrealized_mtm_t
         realized_net_pnl = sum(leg_price_pnl) - total_fee_usd + total_funding_usd

4. Arm B — C293 Execution Harness (C243 Primary + C46 Secondary)
   - Hyperliquid 5-significant-figure causal tick (pure point-in-time `Decimal`,
     zero global/future tick inference):
       tick(p) = 10^(floor(log10(p)) - 4) = Decimal(1).scaleb(p.adjusted() - 4)
   - Funding annualization (§1.2, 365-day crypto year, `h in {1, 4, 8}`):
       A_fund(r, h) = r * (24 / h) * 365
   - Implementation shortfall per order against causal arrival mid `m_0` (bp):
       IS_hl = side * ((avg_exec_px - m_0) / m_0) * 1e4 + avg_fee_bp
     For `C46`, the fixed Binance taker leg cost `IS_bn` is identical under all
     three policies (`IMMEDIATE_IOC`, `PASSIVE_BOUNDED_FALLBACK`,
     `QUEUE_SELECTIVE_MAKER`), so `binance_leg_saving_bp == 0` identically.
   - Decision-cycle clustered saving (orders sharing a cycle share market drift):
       Delta_c(P) = sum_{i in c}(u_i * (IS_{i,IOC} - IS_{i,P})) / sum_{i in c}(u_i)
   - Conservative lower-bound saving (bps):
       LB_analytic  = mean(Delta) - 2 * SE(Delta)
       LB_bootstrap = P_05(CircularBlockBootstrap(Delta, B=500))
       LB_cons      = min(LB_analytic, LB_bootstrap)
   - Annualized equity impact (% of equity/yr):
       annual_saving_lb_pct = LB_cons * 0.01 * annual_hl_turnover_x_equity
   - C293 Acceptance Gate (fail-closed):
       * `distinct_tape_days < 56` OR `decision_cycles < 30` -> `INSUFFICIENT_SAMPLE`
       * Else `annual_saving_lb_pct >= historical_deficit_pct`
         AND `LB_cons >= required_deficit_bp`
         AND (if control given: `mean(Delta) > control_saved_bp`)
         -> `PASS_DEFICIT_COVERED`
       * Else -> `FAIL_DEFICIT_UNCOVERED`
================================================================================
"""
from __future__ import annotations

import bisect
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_DOWN, ROUND_HALF_UP
import hashlib
import json
import math
import random
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union

# ---------------------------------------------------------------------------
# Constitutional Safety & Venue Microstructure Constants
# ---------------------------------------------------------------------------
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
LIVE_ORDER_CAPABLE: bool = False
FEE_SCHEDULE_VERIFIED: bool = False
CANDIDATE_STATUS: str = "UNREGISTERED_RESEARCH_CANDIDATE"
ADVISORY_ONLY: bool = True

SCHEMA_VERSION: str = "APEX_WAVE16B_EXECUTION_REVIVAL_V1"

# Arm A Policies (C256 / C258-260)
POLICY_IMMEDIATE_TOUCH_CROSS: str = "IMMEDIATE_TOUCH_CROSS"
POLICY_SELECTIVE_PASSIVE_CHALLENGER: str = "SELECTIVE_PASSIVE_CHALLENGER"
TWIN_POLICIES: Tuple[str, ...] = (
    POLICY_IMMEDIATE_TOUCH_CROSS,
    POLICY_SELECTIVE_PASSIVE_CHALLENGER,
)

# Arm B Policies (C293)
POLICY_IMMEDIATE_IOC: str = "IMMEDIATE_IOC"
POLICY_PASSIVE_BOUNDED_FALLBACK: str = "PASSIVE_BOUNDED_FALLBACK"
POLICY_QUEUE_SELECTIVE_MAKER: str = "QUEUE_SELECTIVE_MAKER"
C293_POLICIES: Tuple[str, ...] = (
    POLICY_IMMEDIATE_IOC,
    POLICY_PASSIVE_BOUNDED_FALLBACK,
    POLICY_QUEUE_SELECTIVE_MAKER,
)
C293_CHALLENGER_POLICIES: Tuple[str, ...] = (
    POLICY_PASSIVE_BOUNDED_FALLBACK,
    POLICY_QUEUE_SELECTIVE_MAKER,
)

# Arm B Arms & Verdicts
ARM_C243: str = "C243"
ARM_C46: str = "C46"
VALID_C293_ARMS: Tuple[str, ...] = (ARM_C243, ARM_C46)

VERDICT_PASS_DEFICIT_COVERED: str = "PASS_DEFICIT_COVERED"
VERDICT_FAIL_DEFICIT_UNCOVERED: str = "FAIL_DEFICIT_UNCOVERED"
VERDICT_INSUFFICIENT_SAMPLE: str = "INSUFFICIENT_SAMPLE"

# Clock, Staleness & Sample Gates (docs/GROUND_TRUTH.md §1, §2, §5; maker_46_243.py)
MS_PER_SECOND: int = 1_000
MS_PER_MINUTE: int = 60_000
MS_PER_HOUR: int = 3_600_000
MS_PER_DAY: int = 86_400_000

MAX_BBO_AGE_MS: int = 30_000                 # GROUND_TRUTH.md §6.1: 30s tape quote freshness
MAX_CLOCK_SKEW_MS: int = 5_000               # AGENTS.md §1 / §4: 5s max clock skew
MAX_SIGNAL_STALENESS_MS: int = 48 * MS_PER_HOUR  # GROUND_TRUTH.md §2: 48h max bar/target staleness

MIN_TAPE_DAYS: int = 56                      # C293 registered minimum: 8 weeks of tape
MIN_DECISION_CYCLES: int = 30                # C293 registered minimum: 30 decision times

# Base-Tier Unverified Fee Schedules (bp, docs/GROUND_TRUTH.md §1.1-1.2)
GROWTH_MAKER_BP: Decimal = Decimal("0.3")
GROWTH_TAKER_BP: Decimal = Decimal("0.9")
STANDARD_MAKER_BP: Decimal = Decimal("3.0")
STANDARD_TAKER_BP: Decimal = Decimal("9.0")

HL_PERP_MAKER_BP: Decimal = Decimal("1.5")
HL_PERP_TAKER_BP: Decimal = Decimal("4.5")
HL_TOP10_SLIP_BP: Decimal = Decimal("2.0")
HL_NON_TOP10_SLIP_BP: Decimal = Decimal("6.0")

BINANCE_TAKER_BP: Decimal = Decimal("5.0")
BINANCE_TAKER_SLIP_BP: Decimal = Decimal("2.0")
BINANCE_DEFAULT_HALF_SPREAD_BP: Decimal = Decimal("1.5")

MIN_ORDER_USD: Decimal = Decimal("10.00")    # GROUND_TRUTH.md §1.1: $10 HL minimum order
COST_GATE_MULT: Decimal = Decimal("3.0")     # C256/C258-260: |gap| >= 3x touch round-trip

# Frozen C243 / C46 Reference Constants (docs/HL_EDGE.md §122; apex/maker_46_243.py)
C243_FROZEN_LOOKBACK_HOURS: int = 720        # 30 days of 1h bars
C243_FROZEN_K_SIGMA: Decimal = Decimal("2.0")
C243_FROZEN_HOLD_HOURS: int = 4
C243_FROZEN_TARGET_VOL: Decimal = Decimal("0.40")
C243_FROZEN_MAX_WEIGHT: Decimal = Decimal("2.0")
C243_DEFAULT_ANNUAL_DEFICIT_PCT: Decimal = Decimal("3.60")
C243_DEFAULT_ANNUAL_HL_TURNOVER_X: Decimal = Decimal("80.0")

C46_FROZEN_MEAN_WINDOW_BARS: int = 3         # 3-day trailing mean gap
C46_FROZEN_ENTER_GAP_ANN: Decimal = Decimal("0.30")   # 30 %/yr
C46_FROZEN_LEAVE_GAP_ANN: Decimal = Decimal("0.10")   # 10 %/yr
C46_FROZEN_MAX_PAIRS: int = 10
C46_FROZEN_WEIGHT_PER_SIDE: Decimal = Decimal("0.10")
C46_HISTORICAL_DEFICIT_PCT: Decimal = Decimal("1.90")  # HL_EDGE §122: 9.6% - 7.7% = 1.9%/yr
C46_DEFAULT_ANNUAL_HL_TURNOVER_X: Decimal = Decimal("20.0")

VALID_FUNDING_INTERVALS_H: Tuple[int, ...] = (1, 4, 8)

# Decimal quantization units (ROUND_HALF_UP)
_Q_USD = Decimal("0.00000001")
_Q_BP = Decimal("0.0001")
_Q_QTY = Decimal("0.00000001")
_Q_PX = Decimal("0.00000001")
_Q_RATIO = Decimal("0.00000001")
_ZERO = Decimal("0")
_ONE = Decimal("1")
_TWO = Decimal("2")
_BP_DIV = Decimal("10000")
_PCT_PER_BP = Decimal("0.01")


# ---------------------------------------------------------------------------
# Fail-Closed Guards, Exact Decimal Math & Strict RFC-8259 JSON Helpers
# ---------------------------------------------------------------------------
def _require_paper_shadow(live: bool) -> None:
    """Fail-closed live-execution guard (PAPER_SHADOW_ONLY boundary)."""
    if live:
        raise PermissionError(
            "LIVE_ORDER_CAPABLE=False: execution_revival_challenger operates strictly "
            "in PAPER_SHADOW_ONLY mode and cannot execute live orders."
        )


def _normalize_zero(d: Decimal) -> Decimal:
    """Eliminate signed negative zero (-0.0) from Decimal values."""
    return _ZERO if d == _ZERO else d


def _q(val: Decimal, unit: Decimal) -> Decimal:
    """Quantize a finite Decimal with ROUND_HALF_UP and normalize -0."""
    if not val.is_finite():
        raise ValueError(f"non-finite Decimal encountered: {val!r}")
    return _normalize_zero(val.quantize(unit, rounding=ROUND_HALF_UP))


def _q_usd(val: Decimal) -> Decimal:
    return _q(val, _Q_USD)


def _q_bp(val: Decimal) -> Decimal:
    return _q(val, _Q_BP)


def _q_qty(val: Decimal) -> Decimal:
    return _q(val, _Q_QTY)


def _q_qty_down(val: Decimal) -> Decimal:
    """Quantize an executable fill quantity DOWN to lot precision (never exceeds displayed depth)."""
    if not val.is_finite():
        raise ValueError(f"non-finite Decimal encountered: {val!r}")
    return _normalize_zero(val.quantize(_Q_QTY, rounding=ROUND_DOWN))


def _q_px(val: Decimal) -> Decimal:
    return _q(val, _Q_PX)


def _q_ratio(val: Decimal) -> Decimal:
    return _q(val, _Q_RATIO)


def _to_decimal(val: Any, name: str = "value") -> Decimal:
    """Strictly convert a finite numeric input (rejecting bool/None/NaN/Inf) to Decimal."""
    if isinstance(val, bool) or val is None:
        raise ValueError(f"{name} must be a finite numeric value, got {val!r}")
    if isinstance(val, Decimal):
        if not val.is_finite():
            raise ValueError(f"{name} must be finite, got {val!r}")
        return _normalize_zero(val)
    if isinstance(val, int):
        return Decimal(val)
    if isinstance(val, float):
        if not math.isfinite(val):
            raise ValueError(f"{name} must be finite, got {val!r}")
        return _normalize_zero(Decimal(str(val)))
    if isinstance(val, str):
        s = val.strip()
        if not s:
            raise ValueError(f"{name} cannot be empty string")
        try:
            d = Decimal(s)
        except InvalidOperation as exc:
            raise ValueError(f"{name} is not a valid Decimal: {val!r}") from exc
        if not d.is_finite():
            raise ValueError(f"{name} must be finite, got {val!r}")
        return _normalize_zero(d)
    raise ValueError(f"{name} unsupported numeric type {type(val).__name__}")


def _try_decimal(val: Any) -> Tuple[Optional[Decimal], Optional[str]]:
    """Non-raising strict parser returning (Decimal, None) or (None, reason_code)."""
    if isinstance(val, bool):
        return None, "BOOL_AS_NUMBER"
    if val is None:
        return None, "MISSING_VALUE"
    try:
        d = _to_decimal(val)
    except ValueError:
        return None, "NAN_OR_INF"
    return d, None


def _to_strict_int(val: Any, name: str = "timestamp") -> int:
    """Validate an integer timestamp/counter, rejecting bool, float, None, or NaN."""
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValueError(f"{name} must be an integer, got {val!r}")
    return val


def _try_strict_int(val: Any) -> Tuple[Optional[int], Optional[str]]:
    if isinstance(val, bool):
        return None, "BOOL_AS_NUMBER"
    if not isinstance(val, int):
        return None, "INVALID_INTEGER"
    return val, None


def hl_tick_decimal(price: Decimal) -> Decimal:
    """Pure point-in-time Hyperliquid 5-significant-figure tick size (GROUND_TRUTH.md §1.1).

    Formula: tick(p) = 10^(floor(log10(p)) - 4) = Decimal(1).scaleb(p.adjusted() - 4).
    Strictly causal — depends ONLY on the current price, never on future tape prices.
    """
    p = _to_decimal(price, "price")
    if p <= _ZERO:
        raise ValueError(f"price must be > 0 for tick calculation, got {p}")
    return Decimal("1").scaleb(p.adjusted() - 4)


def _is_valid_funding_interval(interval_h: Any) -> bool:
    """Strictly validate funding interval hours (rejecting bool and non-int before membership)."""
    return (
        not isinstance(interval_h, bool)
        and isinstance(interval_h, int)
        and interval_h in VALID_FUNDING_INTERVALS_H
    )


def annualize_funding_rate(rate: Decimal, interval_h: int) -> Decimal:
    """Normalize per-interval funding rate onto the 365-day annualized clock (§1.2).

    Formula: A_fund(r, h) = r * (24 / h) * 365.
    Sign convention (§1.1): positive rate means longs pay shorts.
    """
    r = _to_decimal(rate, "funding_rate")
    if not _is_valid_funding_interval(interval_h):
        raise ValueError(
            f"interval_h must be an integer in {VALID_FUNDING_INTERVALS_H}, got {interval_h!r}"
        )
    periods_per_day = Decimal(24) / Decimal(interval_h)
    return r * periods_per_day * Decimal(365)


def _decimal_median(values: Sequence[Decimal]) -> Decimal:
    """Exact Decimal median over a non-empty sequence."""
    if not values:
        raise ValueError("cannot compute median of empty sequence")
    ordered = sorted(values)
    n = len(ordered)
    mid = n // 2
    if n % 2 == 1:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / _TWO


def _decimal_mean_and_std(values: Sequence[Decimal]) -> Tuple[Decimal, Decimal]:
    """Exact Decimal mean and sample std (ddof=1); returns std=0 if len < 2."""
    n = len(values)
    if n == 0:
        return _ZERO, _ZERO
    mean = sum(values, _ZERO) / Decimal(n)
    if n < 2:
        return mean, _ZERO
    var = sum((v - mean) * (v - mean) for v in values) / Decimal(n - 1)
    if var <= _ZERO:
        return mean, _ZERO
    return mean, var.sqrt()


def _decimal_cov_var(xs: Sequence[Decimal], ys: Sequence[Decimal]) -> Tuple[Decimal, Decimal]:
    """Sample covariance Cov(xs, ys) and sample variance Var(ys) (ddof=1)."""
    n = len(xs)
    if n < 2 or n != len(ys):
        return _ZERO, _ZERO
    mx = sum(xs, _ZERO) / Decimal(n)
    my = sum(ys, _ZERO) / Decimal(n)
    denom = Decimal(n - 1)
    cov = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / denom
    var_y = sum((y - my) * (y - my) for y in ys) / denom
    return cov, var_y


def _clean_float_strict(val: float) -> float:
    x = float(val)
    if not math.isfinite(x):
        raise ValueError(f"non-finite float cannot be serialized under RFC-8259: {val!r}")
    return 0.0 if x == 0.0 else x


def to_json_safe(obj: Any) -> Any:
    """Recursively convert objects/Decimals to strict RFC-8259 JSON-safe primitives."""
    if obj is None or isinstance(obj, (bool, str, int)):
        return obj
    if isinstance(obj, Decimal):
        if not obj.is_finite():
            raise ValueError(f"non-finite Decimal cannot be serialized: {obj!r}")
        return str(_normalize_zero(obj))
    if isinstance(obj, float):
        return _clean_float_strict(obj)
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        return to_json_safe(obj.to_dict())
    if isinstance(obj, Mapping):
        return {str(k): to_json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [to_json_safe(v) for v in obj]
    raise TypeError(f"unsupported type for strict JSON serialization: {type(obj).__name__}")


def dumps_strict_json(obj: Any) -> str:
    """Serialize strictly under RFC-8259 (`allow_nan=False`, deterministic key order)."""
    return json.dumps(to_json_safe(obj), allow_nan=False, sort_keys=True, separators=(",", ":"))


def _sha256_canonical(obj: Any) -> str:
    """Compute a 64-hex lowercase SHA-256 over canonical strict RFC-8259 JSON."""
    payload = dumps_strict_json(obj).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


# ---------------------------------------------------------------------------
# Arm A — Same-Asset HIP-3 Twins Execution Challenger (C256 / C258-260)
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class TwinExecutionConfig:
    """Frozen configuration for Arm A (C256 / C258-260 Same-Asset HIP-3 Twins)."""

    initial_equity_usd: Decimal = Decimal("10000.00")
    leg_notional_usd: Decimal = Decimal("1333.33333333")  # $10,000 / 5 / 1.5 (twin_tape.py)
    baseline_window: int = 180
    baseline_min_bars: int = 60
    enter_gap: Decimal = Decimal("0.01")           # 1.00% (C256/C258-259); 0.003 for C260 twin_tight
    leave_gap: Decimal = Decimal("0.0025")         # 0.25% (C256/C258-259); 0.001 for C260 twin_tight
    cost_gate_mult: Decimal = COST_GATE_MULT       # |gap| >= 3x touch round trip
    max_hold_ms: int = 5 * MS_PER_DAY              # 5 days max holding period
    passive_timeout_bars: int = 1                  # bounded timeout before cancelling unfilled passive entry / sweeping exit
    passive_timeout_ms: int = 5 * MS_PER_MINUTE    # 5-minute passive deadline
    queue_frac: Decimal = Decimal("1.0")           # conservative back-of-queue (100% displayed size ahead)
    taker_slip_bp: Decimal = Decimal("1.0")        # HIP-3 top-10 builder taker slippage fallback (bp)
    max_bbo_age_ms: int = MAX_BBO_AGE_MS
    max_clock_skew_ms: int = MAX_CLOCK_SKEW_MS
    max_orphan_bars: int = 3                       # emergency flatten orphan Leg 1 if Leg 2 stays dead
    enforce_depth: bool = True                     # require opposing touch size >= qty on taker cross
    timeout_cross_on_entry: bool = False           # selective passive entry: cancel unfilled entry at timeout
    passive_leg_mode: str = "WIDER_SPREAD_OR_A"    # "LEG_A" or "WIDER_SPREAD_OR_A" (strictly causal at bar t)

    def __post_init__(self) -> None:
        _to_decimal(self.initial_equity_usd, "initial_equity_usd")
        _to_decimal(self.leg_notional_usd, "leg_notional_usd")
        _to_decimal(self.enter_gap, "enter_gap")
        _to_decimal(self.leave_gap, "leave_gap")
        _to_decimal(self.cost_gate_mult, "cost_gate_mult")
        _to_decimal(self.queue_frac, "queue_frac")
        _to_decimal(self.taker_slip_bp, "taker_slip_bp")
        if self.initial_equity_usd <= _ZERO:
            raise ValueError("initial_equity_usd must be > 0")
        if self.leg_notional_usd < MIN_ORDER_USD:
            raise ValueError(f"leg_notional_usd must be >= {MIN_ORDER_USD}")
        if self.baseline_window < 1 or self.baseline_min_bars < 1 or self.baseline_min_bars > self.baseline_window:
            raise ValueError("invalid baseline_window / baseline_min_bars")
        if self.enter_gap <= _ZERO or self.leave_gap < _ZERO or self.leave_gap >= self.enter_gap:
            raise ValueError("require 0 <= leave_gap < enter_gap")
        if self.queue_frac < _ZERO:
            raise ValueError("queue_frac must be >= 0")
        if self.taker_slip_bp < _ZERO:
            raise ValueError("taker_slip_bp must be >= 0")
        if self.passive_timeout_bars < 1 or self.passive_timeout_ms < 1:
            raise ValueError("passive timeout must be >= 1")
        if self.max_orphan_bars < 1:
            raise ValueError("max_orphan_bars must be >= 1")
        if self.passive_leg_mode not in ("LEG_A", "WIDER_SPREAD_OR_A"):
            raise ValueError(f"invalid passive_leg_mode: {self.passive_leg_mode!r}")


@dataclass(frozen=True)
class TwinQuoteBar:
    """Single causal quote & trade-flow bar for a same-asset HIP-3 twin pair."""

    pair_id: str
    open_ts_ms: int
    bar_duration_ms: int
    arrival_ts_ms: int
    bid_a: Any
    ask_a: Any
    bid_b: Any
    ask_b: Any
    bid_sz_a: Any = Decimal("1000")
    ask_sz_a: Any = Decimal("1000")
    bid_sz_b: Any = Decimal("1000")
    ask_sz_b: Any = Decimal("1000")
    decision_ts_ms: Optional[int] = None
    clock_skew_ms: int = 0
    close_mid_a: Optional[Any] = None
    close_mid_b: Optional[Any] = None
    sell_vol_at_bid_a: Any = Decimal("0")
    sell_vol_through_bid_a: Any = Decimal("0")
    buy_vol_at_ask_a: Any = Decimal("0")
    buy_vol_through_ask_a: Any = Decimal("0")
    trade_low_a: Optional[Any] = None
    trade_high_a: Optional[Any] = None
    sell_vol_at_bid_b: Any = Decimal("0")
    sell_vol_through_bid_b: Any = Decimal("0")
    buy_vol_at_ask_b: Any = Decimal("0")
    buy_vol_through_ask_b: Any = Decimal("0")
    trade_low_b: Optional[Any] = None
    trade_high_b: Optional[Any] = None
    funding_rate_a: Any = Decimal("0")
    funding_rate_b: Any = Decimal("0")
    growth_mode_a: bool = True
    growth_mode_b: bool = True
    leg_a_ioc_rejected: bool = False
    leg_b_ioc_rejected: bool = False
    baseline_log_ratio: Optional[Any] = None


@dataclass(frozen=True)
class TwinBarSnapshot:
    """Per-bar strictly causal audit snapshot (basis for prefix_sha256 proof)."""

    bar_index: int
    pair_id: str
    event_ts_ms: int
    arrival_ts_ms: int
    decision_ts_ms: int
    status: str
    rejected_reason: Optional[str]
    gap: Optional[Decimal]
    baseline: Optional[Decimal]
    action: str
    open_qty_a: Decimal
    open_qty_b: Decimal
    orphan_active: bool
    fill_to_close_mtm_usd: Decimal
    unrealized_mtm_usd: Decimal
    realized_net_pnl_usd: Decimal
    equity_usd: Decimal

    def to_dict(self) -> Dict[str, Any]:
        return {
            "bar_index": self.bar_index,
            "pair_id": self.pair_id,
            "event_ts_ms": self.event_ts_ms,
            "arrival_ts_ms": self.arrival_ts_ms,
            "decision_ts_ms": self.decision_ts_ms,
            "status": self.status,
            "rejected_reason": self.rejected_reason,
            "gap": None if self.gap is None else str(self.gap),
            "baseline": None if self.baseline is None else str(self.baseline),
            "action": self.action,
            "open_qty_a": str(self.open_qty_a),
            "open_qty_b": str(self.open_qty_b),
            "orphan_active": self.orphan_active,
            "fill_to_close_mtm_usd": str(self.fill_to_close_mtm_usd),
            "unrealized_mtm_usd": str(self.unrealized_mtm_usd),
            "realized_net_pnl_usd": str(self.realized_net_pnl_usd),
            "equity_usd": str(self.equity_usd),
        }


@dataclass(frozen=True)
class TwinTradeRecord:
    """Completed round-trip twin trade (or emergency orphan unwind) with exact Decimal breakdown."""

    trade_id: str
    pair_id: str
    policy: str
    sign: int
    passive_leg: str
    entry_signal_ts_ms: int
    entry_fill_ts_ms: int
    exit_fill_ts_ms: int
    qty_a: Decimal
    qty_b: Decimal
    entry_px_a: Decimal
    entry_px_b: Decimal
    exit_px_a: Decimal
    exit_px_b: Decimal
    gross_mid_pnl_usd: Decimal
    paired_exec_cost_usd: Decimal
    waiting_drift_pnl_usd: Decimal
    orphan_adverse_selection_pnl_usd: Decimal
    fee_usd: Decimal
    funding_usd: Decimal
    net_pnl_usd: Decimal
    passive_share: Decimal
    orphan_event: bool
    emergency_orphan_unwind: bool

    def to_dict(self) -> Dict[str, Any]:
        return {
            "trade_id": self.trade_id,
            "pair_id": self.pair_id,
            "policy": self.policy,
            "sign": self.sign,
            "passive_leg": self.passive_leg,
            "entry_signal_ts_ms": self.entry_signal_ts_ms,
            "entry_fill_ts_ms": self.entry_fill_ts_ms,
            "exit_fill_ts_ms": self.exit_fill_ts_ms,
            "qty_a": str(self.qty_a),
            "qty_b": str(self.qty_b),
            "entry_px_a": str(self.entry_px_a),
            "entry_px_b": str(self.entry_px_b),
            "exit_px_a": str(self.exit_px_a),
            "exit_px_b": str(self.exit_px_b),
            "gross_mid_pnl_usd": str(self.gross_mid_pnl_usd),
            "paired_exec_cost_usd": str(self.paired_exec_cost_usd),
            "waiting_drift_pnl_usd": str(self.waiting_drift_pnl_usd),
            "orphan_adverse_selection_pnl_usd": str(self.orphan_adverse_selection_pnl_usd),
            "fee_usd": str(self.fee_usd),
            "funding_usd": str(self.funding_usd),
            "net_pnl_usd": str(self.net_pnl_usd),
            "passive_share": str(self.passive_share),
            "orphan_event": self.orphan_event,
            "emergency_orphan_unwind": self.emergency_orphan_unwind,
        }


@dataclass(frozen=True)
class TwinExecutionResult:
    """Complete deterministic output of Arm A twin execution evaluation."""

    execution_mode: str
    live_order_capable: bool
    fee_schedule_verified: bool
    candidate_status: str
    policy: str
    bars_processed: int
    bars_valid: int
    bars_rejected: int
    rejection_counts: Dict[str, int]
    closed_trades: int
    open_positions_at_end: int
    orphan_events_count: int
    orphan_emergency_unwinds: int
    initial_equity_usd: Decimal
    total_gross_mid_pnl_usd: Decimal
    total_paired_exec_cost_usd: Decimal
    total_waiting_drift_pnl_usd: Decimal
    total_orphan_adverse_selection_pnl_usd: Decimal
    total_fee_usd: Decimal
    total_funding_usd: Decimal
    total_realized_net_pnl_usd: Decimal
    ending_unrealized_mtm_usd: Decimal
    total_net_pnl_usd: Decimal
    ending_equity_usd: Decimal
    passive_fill_share: Decimal
    reconciliation_diff_usd: Decimal
    trades: Tuple[TwinTradeRecord, ...]
    bar_snapshots: Tuple[TwinBarSnapshot, ...]
    prefix_sha256: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "execution_mode": self.execution_mode,
            "live_order_capable": self.live_order_capable,
            "fee_schedule_verified": self.fee_schedule_verified,
            "candidate_status": self.candidate_status,
            "policy": self.policy,
            "bars_processed": self.bars_processed,
            "bars_valid": self.bars_valid,
            "bars_rejected": self.bars_rejected,
            "rejection_counts": dict(sorted(self.rejection_counts.items())),
            "closed_trades": self.closed_trades,
            "open_positions_at_end": self.open_positions_at_end,
            "orphan_events_count": self.orphan_events_count,
            "orphan_emergency_unwinds": self.orphan_emergency_unwinds,
            "initial_equity_usd": str(self.initial_equity_usd),
            "total_gross_mid_pnl_usd": str(self.total_gross_mid_pnl_usd),
            "total_paired_exec_cost_usd": str(self.total_paired_exec_cost_usd),
            "total_waiting_drift_pnl_usd": str(self.total_waiting_drift_pnl_usd),
            "total_orphan_adverse_selection_pnl_usd": str(self.total_orphan_adverse_selection_pnl_usd),
            "total_fee_usd": str(self.total_fee_usd),
            "total_funding_usd": str(self.total_funding_usd),
            "total_realized_net_pnl_usd": str(self.total_realized_net_pnl_usd),
            "ending_unrealized_mtm_usd": str(self.ending_unrealized_mtm_usd),
            "total_net_pnl_usd": str(self.total_net_pnl_usd),
            "ending_equity_usd": str(self.ending_equity_usd),
            "passive_fill_share": str(self.passive_fill_share),
            "reconciliation_diff_usd": str(self.reconciliation_diff_usd),
            "trades": [t.to_dict() for t in self.trades],
            "bar_snapshots": [s.to_dict() for s in self.bar_snapshots],
            "prefix_sha256": self.prefix_sha256,
        }


def _hip3_fee_bp(growth_mode: bool, is_maker: bool) -> Decimal:
    if is_maker:
        return GROWTH_MAKER_BP if growth_mode else STANDARD_MAKER_BP
    return GROWTH_TAKER_BP if growth_mode else STANDARD_TAKER_BP


def _executable_taker_px(side: int, bid: Decimal, ask: Decimal, taker_slip_bp: Decimal) -> Decimal:
    """Executable no-mid taker fill price crossing the opposing touch + slippage."""
    slip = taker_slip_bp / _BP_DIV
    if side > 0:
        return _q_px(ask * (_ONE + slip))
    return _q_px(bid * (_ONE - slip))


def _half_spread_bp(bid: Decimal, ask: Decimal) -> Decimal:
    return ((ask - bid) / (ask + bid)) * _BP_DIV


def _coerce_twin_bar(item: Union[TwinQuoteBar, Mapping[str, Any]]) -> TwinQuoteBar:
    if isinstance(item, TwinQuoteBar):
        return item
    if isinstance(item, Mapping):
        return TwinQuoteBar(**dict(item))
    raise TypeError(f"expected TwinQuoteBar or mapping, got {type(item).__name__}")


def _validate_twin_bar(
    bar: TwinQuoteBar,
    cfg: TwinExecutionConfig,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Fail-closed validation of one TwinQuoteBar (clocks, freshness, finite BBO)."""
    open_ts, err = _try_strict_int(bar.open_ts_ms)
    if err or open_ts is None:
        return None, err or "INVALID_OPEN_TS"
    dur_ms, err = _try_strict_int(bar.bar_duration_ms)
    if err or dur_ms is None or dur_ms <= 0:
        return None, err or "INVALID_BAR_DURATION"
    arr_ts, err = _try_strict_int(bar.arrival_ts_ms)
    if err or arr_ts is None:
        return None, err or "INVALID_ARRIVAL_TS"
    dec_ts_raw = bar.arrival_ts_ms if bar.decision_ts_ms is None else bar.decision_ts_ms
    dec_ts, err = _try_strict_int(dec_ts_raw)
    if err or dec_ts is None:
        return None, err or "INVALID_DECISION_TS"
    skew_ms, err = _try_strict_int(bar.clock_skew_ms)
    if err or skew_ms is None:
        return None, err or "INVALID_CLOCK_SKEW"

    event_ts = open_ts + dur_ms
    if arr_ts < event_ts:
        return None, "ARRIVAL_BEFORE_EVENT"
    if arr_ts > dec_ts:
        return None, "UNARRIVED_DATA"
    if dec_ts - event_ts > cfg.max_bbo_age_ms:
        return None, "STALE_QUOTE"
    if abs(skew_ms) > cfg.max_clock_skew_ms:
        return None, "CLOCK_SKEW_EXCEEDED"

    fields: Dict[str, Decimal] = {}
    for fname in (
        "bid_a", "ask_a", "bid_b", "ask_b",
        "bid_sz_a", "ask_sz_a", "bid_sz_b", "ask_sz_b",
        "sell_vol_at_bid_a", "sell_vol_through_bid_a", "buy_vol_at_ask_a", "buy_vol_through_ask_a",
        "sell_vol_at_bid_b", "sell_vol_through_bid_b", "buy_vol_at_ask_b", "buy_vol_through_ask_b",
        "funding_rate_a", "funding_rate_b",
    ):
        val, ferr = _try_decimal(getattr(bar, fname))
        if ferr or val is None:
            return None, ferr or "NAN_OR_INF"
        fields[fname] = val

    if (
        fields["bid_a"] <= _ZERO
        or fields["ask_a"] <= fields["bid_a"]
        or fields["bid_b"] <= _ZERO
        or fields["ask_b"] <= fields["bid_b"]
    ):
        return None, "INVALID_BOOK"

    for sz_name in (
        "bid_sz_a", "ask_sz_a", "bid_sz_b", "ask_sz_b",
        "sell_vol_at_bid_a", "sell_vol_through_bid_a", "buy_vol_at_ask_a", "buy_vol_through_ask_a",
        "sell_vol_at_bid_b", "sell_vol_through_bid_b", "buy_vol_at_ask_b", "buy_vol_through_ask_b",
    ):
        if fields[sz_name] < _ZERO:
            return None, "NEGATIVE_SIZE"

    opt_fields: Dict[str, Optional[Decimal]] = {}
    for opt_name in ("close_mid_a", "close_mid_b", "trade_low_a", "trade_high_a", "trade_low_b", "trade_high_b", "baseline_log_ratio"):
        raw = getattr(bar, opt_name)
        if raw is None:
            opt_fields[opt_name] = None
        else:
            val, ferr = _try_decimal(raw)
            if ferr or val is None:
                return None, ferr or "NAN_OR_INF"
            if opt_name != "baseline_log_ratio" and val <= _ZERO:
                return None, "INVALID_OPTIONAL_PRICE"
            opt_fields[opt_name] = val

    mid_a = (fields["bid_a"] + fields["ask_a"]) / _TWO
    mid_b = (fields["bid_b"] + fields["ask_b"]) / _TWO
    close_mid_a = mid_a if opt_fields["close_mid_a"] is None else opt_fields["close_mid_a"]
    close_mid_b = mid_b if opt_fields["close_mid_b"] is None else opt_fields["close_mid_b"]

    return {
        **fields,
        **opt_fields,
        "pair_id": str(bar.pair_id),
        "event_ts_ms": event_ts,
        "arrival_ts_ms": arr_ts,
        "decision_ts_ms": dec_ts,
        "mid_a": mid_a,
        "mid_b": mid_b,
        "close_mid_a": close_mid_a,
        "close_mid_b": close_mid_b,
        "growth_mode_a": bool(bar.growth_mode_a),
        "growth_mode_b": bool(bar.growth_mode_b),
        "leg_a_ioc_rejected": bool(bar.leg_a_ioc_rejected),
        "leg_b_ioc_rejected": bool(bar.leg_b_ioc_rejected),
    }, None


def _twin_leg_fields(parsed: Mapping[str, Any], leg: str) -> Dict[str, Any]:
    sfx = "a" if leg == "A" else "b"
    return {
        "bid": parsed[f"bid_{sfx}"],
        "ask": parsed[f"ask_{sfx}"],
        "bid_sz": parsed[f"bid_sz_{sfx}"],
        "ask_sz": parsed[f"ask_sz_{sfx}"],
        "mid": parsed[f"mid_{sfx}"],
        "close_mid": parsed[f"close_mid_{sfx}"],
        "sell_at": parsed[f"sell_vol_at_bid_{sfx}"],
        "sell_through": parsed[f"sell_vol_through_bid_{sfx}"],
        "buy_at": parsed[f"buy_vol_at_ask_{sfx}"],
        "buy_through": parsed[f"buy_vol_through_ask_{sfx}"],
        "trade_low": parsed[f"trade_low_{sfx}"],
        "trade_high": parsed[f"trade_high_{sfx}"],
        "growth": parsed[f"growth_mode_{sfx}"],
        "ioc_rejected": parsed[f"leg_{sfx}_ioc_rejected"],
    }


def _passive_bar_fill_qty(
    side: int,
    p_lim: Decimal,
    remaining_qty: Decimal,
    queue_ahead: Decimal,
    leg_data: Mapping[str, Any],
) -> Tuple[Decimal, Decimal]:
    """Conservative causal queue-fill progression on a single subsequent bar.

    Cancellations ahead are NEVER credited. Same-side prints NEVER fill us.
    Returns `(filled_qty, updated_queue_ahead)`.
    """
    bid = leg_data["bid"]
    ask = leg_data["ask"]
    if side > 0:
        # Resting BUY at p_lim: filled strictly by aggressive seller prints <= p_lim
        through_vol = leg_data["sell_through"]
        at_vol = leg_data["sell_at"]
        trade_low = leg_data["trade_low"]
        if p_lim > bid:
            # Market moved down strictly through our resting bid -> queue cleared, fill up to available sell prints
            avail = through_vol + at_vol
            fill = min(remaining_qty, avail)
            return _q_qty_down(fill), _ZERO
        if p_lim == bid:
            # At touch: through prints clear queue; at-price prints drain queue first
            fill = _ZERO
            q = queue_ahead
            if through_vol > _ZERO:
                take_through = min(remaining_qty, through_vol)
                fill += take_through
                q = _ZERO
            rem_after = remaining_qty - fill
            if rem_after > _ZERO and at_vol > _ZERO:
                eat = min(q, at_vol)
                q -= eat
                leftover = at_vol - eat
                if leftover > _ZERO:
                    fill += min(rem_after, leftover)
            return _q_qty_down(fill), _q_qty(max(q, _ZERO))
        # p_lim < bid (market moved above our resting bid): only prints strictly reaching <= p_lim can fill
        if trade_low is not None and trade_low <= p_lim and through_vol > _ZERO:
            fill = min(remaining_qty, through_vol)
            return _q_qty_down(fill), _ZERO
        return _ZERO, queue_ahead

    # Resting SELL at p_lim: filled strictly by aggressive buyer prints >= p_lim
    through_vol = leg_data["buy_through"]
    at_vol = leg_data["buy_at"]
    trade_high = leg_data["trade_high"]
    if p_lim < ask:
        avail = through_vol + at_vol
        fill = min(remaining_qty, avail)
        return _q_qty_down(fill), _ZERO
    if p_lim == ask:
        fill = _ZERO
        q = queue_ahead
        if through_vol > _ZERO:
            take_through = min(remaining_qty, through_vol)
            fill += take_through
            q = _ZERO
        rem_after = remaining_qty - fill
        if rem_after > _ZERO and at_vol > _ZERO:
            eat = min(q, at_vol)
            q -= eat
            leftover = at_vol - eat
            if leftover > _ZERO:
                fill += min(rem_after, leftover)
        return _q_qty_down(fill), _q_qty(max(q, _ZERO))
    if trade_high is not None and trade_high >= p_lim and through_vol > _ZERO:
        fill = min(remaining_qty, through_vol)
        return _q_qty_down(fill), _ZERO
    return _ZERO, queue_ahead


def _can_cross_taker(side: int, qty: Decimal, leg_data: Mapping[str, Any], enforce_depth: bool) -> bool:
    if leg_data["ioc_rejected"]:
        return False
    if enforce_depth:
        opp_sz = leg_data["ask_sz"] if side > 0 else leg_data["bid_sz"]
        if opp_sz < qty:
            return False
    return True


def _taker_fill_qty_twin(
    side: int,
    qty: Decimal,
    leg_data: Mapping[str, Any],
    enforce_depth: bool,
) -> Decimal:
    """Executable taker fill quantity strictly bounded by IOC rejection and displayed depth."""
    if qty <= _ZERO or leg_data["ioc_rejected"]:
        return _ZERO
    if enforce_depth:
        opp_sz = leg_data["ask_sz"] if side > 0 else leg_data["bid_sz"]
        if opp_sz <= _ZERO:
            return _ZERO
        return _q_qty_down(min(qty, opp_sz))
    return _q_qty_down(qty)


def _make_twin_open_pos(
    *,
    pair_id: str,
    sign: int,
    passive_leg: str,
    side_a: int,
    side_b: int,
    qty_a: Decimal,
    qty_b: Decimal,
    entry_px_a: Decimal,
    entry_px_b: Decimal,
    entry_signal_mid_a: Decimal,
    entry_signal_mid_b: Decimal,
    entry_signal_ts_ms: int,
    entry_fill_ts_ms: int,
    entry_fee_usd: Decimal,
    entry_paired_cost_usd: Decimal,
    entry_waiting_drift_usd: Decimal,
    orphan_adverse_usd: Decimal,
    funding_usd: Decimal,
    entry_passive_notional: Decimal,
    entry_total_notional: Decimal,
    orphan_event: bool,
) -> Dict[str, Any]:
    return {
        "pair_id": pair_id,
        "sign": sign,
        "passive_leg": passive_leg,
        "side_a": side_a,
        "side_b": side_b,
        "orig_qty_a": qty_a,
        "orig_qty_b": qty_b,
        "qty_a": qty_a,
        "qty_b": qty_b,
        "entry_px_a": entry_px_a,
        "entry_px_b": entry_px_b,
        "entry_signal_mid_a": entry_signal_mid_a,
        "entry_signal_mid_b": entry_signal_mid_b,
        "entry_signal_ts_ms": entry_signal_ts_ms,
        "entry_fill_ts_ms": entry_fill_ts_ms,
        "entry_fee_usd": entry_fee_usd,
        "entry_paired_cost_usd": entry_paired_cost_usd,
        "entry_waiting_drift_usd": entry_waiting_drift_usd,
        "orphan_adverse_usd": orphan_adverse_usd,
        "funding_usd": funding_usd,
        "entry_passive_notional": entry_passive_notional,
        "entry_total_notional": entry_total_notional,
        "orphan_event": orphan_event,
        "realized_exit_qty_a": _ZERO,
        "realized_exit_qty_b": _ZERO,
        "realized_exit_notional_a": _ZERO,
        "realized_exit_notional_b": _ZERO,
        "realized_exit_mid_notional_a": _ZERO,
        "realized_exit_mid_notional_b": _ZERO,
        "realized_exit_fee_usd": _ZERO,
        "realized_exit_exec_cost_usd": _ZERO,
        "realized_exit_passive_notional": _ZERO,
        "realized_slice_price_pnl_exact": _ZERO,
        "exiting": False,
    }


def evaluate_twin_execution_challenger(
    quote_bars: Sequence[Union[TwinQuoteBar, Mapping[str, Any]]],
    *,
    policy: str = POLICY_SELECTIVE_PASSIVE_CHALLENGER,
    config: Optional[TwinExecutionConfig] = None,
    live: bool = False,
) -> TwinExecutionResult:
    """Strictly causal Arm A evaluation of C256 / C258-260 Same-Asset HIP-3 Twins.

    Compares `IMMEDIATE_TOUCH_CROSS` vs `SELECTIVE_PASSIVE_CHALLENGER` on
    identical quote bars with exact Decimal (`ROUND_HALF_UP`) accounting,
    explicit paired-leg and orphan-leg adverse selection loss, zero bar-close
    cancel lookahead, persistent partial exit slices, rejection/depth-bounded
    exits, exact fill-to-close MTM on newly filled inventory, and non-circular
    double-entry fill-ledger reconciliation.
    """
    _require_paper_shadow(live)
    if policy not in TWIN_POLICIES:
        raise ValueError(f"policy must be one of {TWIN_POLICIES}, got {policy!r}")
    cfg = config or TwinExecutionConfig()

    bars = [_coerce_twin_bar(b) for b in quote_bars]
    rejection_counts: Dict[str, int] = {}
    snapshots: List[TwinBarSnapshot] = []
    trades: List[TwinTradeRecord] = []

    # Independent double-entry execution & funding ledgers (non-circular reconciliation)
    fill_ledger: List[Dict[str, Any]] = []
    funding_ledger: List[Decimal] = []

    log_ratio_history: List[Decimal] = []
    prev_event_ts: Optional[int] = None

    # Active position / pending execution state (single pair stream)
    open_pos: Optional[Dict[str, Any]] = None
    pending_entry: Optional[Dict[str, Any]] = None
    pending_exit: Optional[Dict[str, Any]] = None
    orphan_state: Optional[Dict[str, Any]] = None

    realized_net_pnl_exact = _ZERO
    total_gross_mid = _ZERO
    total_paired_exec_cost = _ZERO
    total_waiting_drift = _ZERO
    total_orphan_adverse = _ZERO
    orphan_events_count = 0
    orphan_emergency_unwinds = 0
    passive_notional_sum = _ZERO
    total_traded_notional_sum = _ZERO

    last_valid_mid_a: Optional[Decimal] = None
    last_valid_mid_b: Optional[Decimal] = None
    bars_valid = 0
    bars_rejected = 0
    trade_seq = 0

    def _rec_reject(reason: str) -> None:
        rejection_counts[reason] = rejection_counts.get(reason, 0) + 1

    def _record_fill(
        leg: str,
        side: int,
        qty: Decimal,
        px: Decimal,
        fee_usd: Decimal,
        is_maker: bool,
        ts_ms: int,
    ) -> None:
        nonlocal passive_notional_sum, total_traded_notional_sum
        fill_ledger.append(
            {
                "leg": leg,
                "side": side,
                "qty": qty,
                "px": px,
                "fee_usd": fee_usd,
                "is_maker": is_maker,
                "ts_ms": ts_ms,
            }
        )
        ntl = _q_usd(qty * px)
        total_traded_notional_sum += ntl
        if is_maker:
            passive_notional_sum += ntl

    def _apply_open_pos_exit_slice(
        pos: Dict[str, Any],
        leg: str,
        exit_side: int,
        qty: Decimal,
        px: Decimal,
        bar_mid: Decimal,
        growth_mode: bool,
        is_maker: bool,
        ts_ms: int,
    ) -> None:
        nonlocal realized_net_pnl_exact
        sfx = "a" if leg == "A" else "b"
        fee_slice = _q_usd(qty * px * (_hip3_fee_bp(growth_mode, is_maker=is_maker) / _BP_DIV))
        _record_fill(leg, exit_side, qty, px, fee_slice, is_maker, ts_ms)
        slice_price_pnl = Decimal(pos[f"side_{sfx}"]) * qty * (px - pos[f"entry_px_{sfx}"])
        pos[f"qty_{sfx}"] = _q_qty(max(pos[f"qty_{sfx}"] - qty, _ZERO))
        pos[f"realized_exit_qty_{sfx}"] += qty
        pos[f"realized_exit_notional_{sfx}"] += qty * px
        pos[f"realized_exit_mid_notional_{sfx}"] += qty * bar_mid
        pos["realized_exit_fee_usd"] += fee_slice
        pos["realized_exit_exec_cost_usd"] += Decimal(exit_side) * qty * (px - bar_mid) + fee_slice
        if is_maker:
            pos["realized_exit_passive_notional"] += qty * px
        pos["realized_slice_price_pnl_exact"] += slice_price_pnl
        realized_net_pnl_exact += slice_price_pnl - fee_slice

    def _finalize_closed_open_pos(pos: Dict[str, Any], ts_ms: int) -> None:
        nonlocal realized_net_pnl_exact, total_gross_mid, total_paired_exec_cost
        nonlocal total_waiting_drift, total_orphan_adverse, trade_seq

        # Move entry fee & accrued funding from open MTM to realized PnL
        realized_net_pnl_exact += pos["funding_usd"] - pos["entry_fee_usd"]

        exit_px_a = (
            _q_px(pos["realized_exit_notional_a"] / pos["orig_qty_a"])
            if pos["orig_qty_a"] > _ZERO
            else _ZERO
        )
        exit_px_b = (
            _q_px(pos["realized_exit_notional_b"] / pos["orig_qty_b"])
            if pos["orig_qty_b"] > _ZERO
            else _ZERO
        )
        avg_exit_mid_a = (
            pos["realized_exit_mid_notional_a"] / pos["orig_qty_a"]
            if pos["orig_qty_a"] > _ZERO
            else _ZERO
        )
        avg_exit_mid_b = (
            pos["realized_exit_mid_notional_b"] / pos["orig_qty_b"]
            if pos["orig_qty_b"] > _ZERO
            else _ZERO
        )
        gross_mid = _q_usd(
            Decimal(pos["side_a"]) * pos["orig_qty_a"] * (avg_exit_mid_a - pos["entry_signal_mid_a"])
            + Decimal(pos["side_b"]) * pos["orig_qty_b"] * (avg_exit_mid_b - pos["entry_signal_mid_b"])
        )
        tot_fee = _q_usd(pos["entry_fee_usd"] + pos["realized_exit_fee_usd"])
        paired_cost = _q_usd(pos["entry_paired_cost_usd"] + pos["realized_exit_exec_cost_usd"])
        fund = _q_usd(pos["funding_usd"])
        net = _q_usd(pos["realized_slice_price_pnl_exact"] - tot_fee + fund)

        total_gross_mid = _q_usd(total_gross_mid + gross_mid)
        total_paired_exec_cost = _q_usd(total_paired_exec_cost + paired_cost)
        total_waiting_drift = _q_usd(total_waiting_drift + pos["entry_waiting_drift_usd"])
        total_orphan_adverse = _q_usd(total_orphan_adverse + pos["orphan_adverse_usd"])

        exit_tot_ntl = pos["realized_exit_notional_a"] + pos["realized_exit_notional_b"]
        tot_tr_ntl = pos["entry_total_notional"] + exit_tot_ntl
        pas_tr_ntl = pos["entry_passive_notional"] + pos["realized_exit_passive_notional"]

        trade_seq += 1
        trades.append(
            TwinTradeRecord(
                trade_id=f"{pos['pair_id']}-{policy}-{trade_seq:04d}",
                pair_id=pos["pair_id"],
                policy=policy,
                sign=pos["sign"],
                passive_leg=pos["passive_leg"],
                entry_signal_ts_ms=pos["entry_signal_ts_ms"],
                entry_fill_ts_ms=pos["entry_fill_ts_ms"],
                exit_fill_ts_ms=ts_ms,
                qty_a=pos["orig_qty_a"],
                qty_b=pos["orig_qty_b"],
                entry_px_a=pos["entry_px_a"],
                entry_px_b=pos["entry_px_b"],
                exit_px_a=exit_px_a,
                exit_px_b=exit_px_b,
                gross_mid_pnl_usd=gross_mid,
                paired_exec_cost_usd=paired_cost,
                waiting_drift_pnl_usd=pos["entry_waiting_drift_usd"],
                orphan_adverse_selection_pnl_usd=pos["orphan_adverse_usd"],
                fee_usd=tot_fee,
                funding_usd=fund,
                net_pnl_usd=net,
                passive_share=_q_ratio(pas_tr_ntl / max(tot_tr_ntl, Decimal("1e-12"))),
                orphan_event=bool(pos["orphan_event"]),
                emergency_orphan_unwind=False,
            )
        )

    def _compute_open_mtm_exact(c_mid_a: Optional[Decimal], c_mid_b: Optional[Decimal]) -> Decimal:
        mtm = _ZERO
        if open_pos is not None and c_mid_a is not None and c_mid_b is not None:
            mtm += Decimal(open_pos["side_a"]) * open_pos["qty_a"] * (c_mid_a - open_pos["entry_px_a"])
            mtm += Decimal(open_pos["side_b"]) * open_pos["qty_b"] * (c_mid_b - open_pos["entry_px_b"])
            mtm += open_pos["funding_usd"] - open_pos["entry_fee_usd"]
        if orphan_state is not None:
            c_leg1 = c_mid_a if orphan_state["leg1"] == "A" else c_mid_b
            if c_leg1 is not None:
                mtm += (
                    Decimal(orphan_state["side_1"])
                    * orphan_state["qty_1"]
                    * (c_leg1 - orphan_state["fill_px_1"])
                )
                mtm += orphan_state["funding_usd"] - orphan_state["fee_1"]
        return mtm

    for idx, bar in enumerate(bars):
        # Monotonicity check on open_ts_ms + bar_duration_ms (fail closed with ValueError)
        o_ts, o_err = _try_strict_int(bar.open_ts_ms)
        d_ms, d_err = _try_strict_int(bar.bar_duration_ms)
        if not o_err and not d_err and o_ts is not None and d_ms is not None and d_ms > 0:
            ev_ts_check = o_ts + d_ms
            if prev_event_ts is not None and ev_ts_check < prev_event_ts:
                raise ValueError(
                    f"non-monotonic event_ts_ms at bar {idx}: {ev_ts_check} < {prev_event_ts}"
                )
            prev_event_ts = ev_ts_check

        parsed, reject_reason = _validate_twin_bar(bar, cfg)
        if reject_reason is not None or parsed is None:
            bars_rejected += 1
            _rec_reject(reject_reason or "INVALID_BAR")
            unrl_exact = _compute_open_mtm_exact(last_valid_mid_a, last_valid_mid_b)
            # Represent open inventory honestly even on rejected bar
            oq_a = open_pos["qty_a"] if open_pos is not None else (
                orphan_state["qty_1"] if (orphan_state is not None and orphan_state["leg1"] == "A") else _ZERO
            )
            oq_b = open_pos["qty_b"] if open_pos is not None else (
                orphan_state["qty_1"] if (orphan_state is not None and orphan_state["leg1"] == "B") else _ZERO
            )
            ev_ts_safe = (o_ts + d_ms) if (o_ts is not None and d_ms is not None) else 0
            arr_safe = bar.arrival_ts_ms if isinstance(bar.arrival_ts_ms, int) and not isinstance(bar.arrival_ts_ms, bool) else 0
            dec_raw = bar.arrival_ts_ms if bar.decision_ts_ms is None else bar.decision_ts_ms
            dec_safe = dec_raw if isinstance(dec_raw, int) and not isinstance(dec_raw, bool) else arr_safe
            snapshots.append(
                TwinBarSnapshot(
                    bar_index=idx,
                    pair_id=str(bar.pair_id),
                    event_ts_ms=ev_ts_safe,
                    arrival_ts_ms=arr_safe,
                    decision_ts_ms=dec_safe,
                    status="FAIL_CLOSED_REJECTED",
                    rejected_reason=reject_reason,
                    gap=None,
                    baseline=None,
                    action="FAIL_CLOSED_SKIP",
                    open_qty_a=_q_qty(oq_a),
                    open_qty_b=_q_qty(oq_b),
                    orphan_active=orphan_state is not None,
                    fill_to_close_mtm_usd=_ZERO,
                    unrealized_mtm_usd=_q_usd(unrl_exact),
                    realized_net_pnl_usd=_q_usd(realized_net_pnl_exact),
                    equity_usd=_q_usd(cfg.initial_equity_usd + realized_net_pnl_exact + unrl_exact),
                )
            )
            continue

        bars_valid += 1
        dec_ts = parsed["decision_ts_ms"]
        ev_ts = parsed["event_ts_ms"]
        arr_ts = parsed["arrival_ts_ms"]
        mid_a: Decimal = parsed["mid_a"]
        mid_b: Decimal = parsed["mid_b"]
        close_mid_a: Decimal = parsed["close_mid_a"]
        close_mid_b: Decimal = parsed["close_mid_b"]
        last_valid_mid_a = close_mid_a
        last_valid_mid_b = close_mid_b

        action = "HOLD"
        fill_to_close_mtm = _ZERO

        # 1. Accrue funding strictly on ALREADY-OPEN inventory (never on entry bar itself)
        if open_pos is not None:
            fund_a = _q_usd(-Decimal(open_pos["side_a"]) * open_pos["qty_a"] * mid_a * parsed["funding_rate_a"])
            fund_b = _q_usd(-Decimal(open_pos["side_b"]) * open_pos["qty_b"] * mid_b * parsed["funding_rate_b"])
            fund_delta = _q_usd(fund_a + fund_b)
            if fund_delta != _ZERO:
                funding_ledger.append(fund_delta)
                open_pos["funding_usd"] = _q_usd(open_pos["funding_usd"] + fund_delta)
        if orphan_state is not None:
            f_rate = parsed["funding_rate_a"] if orphan_state["leg1"] == "A" else parsed["funding_rate_b"]
            m_leg1 = mid_a if orphan_state["leg1"] == "A" else mid_b
            f_orph = _q_usd(-Decimal(orphan_state["side_1"]) * orphan_state["qty_1"] * m_leg1 * f_rate)
            if f_orph != _ZERO:
                funding_ledger.append(f_orph)
                orphan_state["funding_usd"] = _q_usd(orphan_state["funding_usd"] + f_orph)

        # 2. Causal baseline & gap computation (strictly bars <= idx)
        log_ratio = (mid_a / mid_b).ln()
        log_ratio_history.append(log_ratio)
        if len(log_ratio_history) > cfg.baseline_window:
            log_ratio_history.pop(0)

        baseline: Optional[Decimal] = None
        if parsed["baseline_log_ratio"] is not None:
            baseline = _q_ratio(parsed["baseline_log_ratio"])
        elif len(log_ratio_history) >= cfg.baseline_min_bars:
            baseline = _q_ratio(_decimal_median(log_ratio_history))
        gap: Optional[Decimal] = None if baseline is None else _q_ratio(log_ratio - baseline)

        # 3. Resolve active ORPHAN-LEG hedge fallback first (highest risk priority)
        if orphan_state is not None:
            leg2 = orphan_state["leg2"]
            leg1 = orphan_state["leg1"]
            side_2 = orphan_state["side_2"]
            side_1 = orphan_state["side_1"]
            qty_2 = orphan_state["qty_2"]
            qty_1 = orphan_state["qty_1"]
            leg2_data = _twin_leg_fields(parsed, leg2)
            leg1_data = _twin_leg_fields(parsed, leg1)
            orphan_state["bars_orphaned"] += 1

            if (not orphan_state["unwinding"]) and _can_cross_taker(side_2, qty_2, leg2_data, cfg.enforce_depth):
                fb_px_2 = _executable_taker_px(side_2, leg2_data["bid"], leg2_data["ask"], cfg.taker_slip_bp)
                fee_2 = _q_usd(qty_2 * fb_px_2 * (_hip3_fee_bp(leg2_data["growth"], is_maker=False) / _BP_DIV))
                _record_fill(leg2, side_2, qty_2, fb_px_2, fee_2, False, dec_ts)
                # Explicit orphan-leg adverse selection PnL: side_2 * qty_2 * (ref_touch_at_leg1_fill - fb_px_2)
                orphan_adv = _q_usd(Decimal(side_2) * qty_2 * (orphan_state["leg2_ref_touch"] - fb_px_2))
                # Fill-to-close MTM on newly filled Leg 2
                fill_to_close_mtm = _q_usd(
                    fill_to_close_mtm + Decimal(side_2) * qty_2 * (leg2_data["close_mid"] - fb_px_2)
                )
                entry_paired_cost = _q_usd(
                    orphan_state["leg1_exec_cost_usd"]
                    + Decimal(side_2) * qty_2 * (orphan_state["leg2_ref_touch"] - orphan_state["leg2_ref_mid"])
                    + orphan_state["fee_1"]
                    + fee_2
                )
                open_pos = _make_twin_open_pos(
                    pair_id=parsed["pair_id"],
                    sign=orphan_state["sign"],
                    passive_leg=leg1,
                    side_a=side_1 if leg1 == "A" else side_2,
                    side_b=side_2 if leg1 == "A" else side_1,
                    qty_a=qty_1 if leg1 == "A" else qty_2,
                    qty_b=qty_2 if leg1 == "A" else qty_1,
                    entry_px_a=orphan_state["fill_px_1"] if leg1 == "A" else fb_px_2,
                    entry_px_b=fb_px_2 if leg1 == "A" else orphan_state["fill_px_1"],
                    entry_signal_mid_a=orphan_state["signal_mid_a"],
                    entry_signal_mid_b=orphan_state["signal_mid_b"],
                    entry_signal_ts_ms=orphan_state["signal_ts_ms"],
                    entry_fill_ts_ms=dec_ts,
                    entry_fee_usd=_q_usd(orphan_state["fee_1"] + fee_2),
                    entry_paired_cost_usd=entry_paired_cost,
                    entry_waiting_drift_usd=orphan_state["waiting_drift_usd"],
                    orphan_adverse_usd=orphan_adv,
                    funding_usd=orphan_state["funding_usd"],
                    entry_passive_notional=_q_usd(qty_1 * orphan_state["fill_px_1"]),
                    entry_total_notional=_q_usd(qty_1 * orphan_state["fill_px_1"] + qty_2 * fb_px_2),
                    orphan_event=True,
                )
                orphan_state = None
                action = "ORPHAN_LEG2_FALLBACK_FILLED"
            elif orphan_state["unwinding"] or orphan_state["bars_orphaned"] >= cfg.max_orphan_bars:
                # Emergency risk-reducing unwind of orphan Leg 1 (depth & rejection bounded!)
                orphan_state["unwinding"] = True
                unwind_q = _taker_fill_qty_twin(-side_1, orphan_state["qty_1"], leg1_data, cfg.enforce_depth)
                if unwind_q > _ZERO:
                    unwind_px_1 = _executable_taker_px(-side_1, leg1_data["bid"], leg1_data["ask"], cfg.taker_slip_bp)
                    fee_unwind = _q_usd(
                        unwind_q * unwind_px_1 * (_hip3_fee_bp(leg1_data["growth"], is_maker=False) / _BP_DIV)
                    )
                    _record_fill(leg1, -side_1, unwind_q, unwind_px_1, fee_unwind, False, dec_ts)
                    slice_pnl = Decimal(side_1) * unwind_q * (unwind_px_1 - orphan_state["fill_px_1"])
                    orphan_state["qty_1"] = _q_qty(max(orphan_state["qty_1"] - unwind_q, _ZERO))
                    orphan_state["unwound_qty_1"] += unwind_q
                    orphan_state["unwound_notional_1"] += unwind_q * unwind_px_1
                    orphan_state["unwind_fee_1"] += fee_unwind
                    orphan_state["unwind_price_pnl_exact"] += slice_pnl
                    realized_net_pnl_exact += slice_pnl - fee_unwind

                    if orphan_state["qty_1"] == _ZERO:
                        realized_net_pnl_exact += orphan_state["funding_usd"] - orphan_state["fee_1"]
                        orig_q1 = orphan_state["orig_qty_1"]
                        avg_unwind_px = _q_px(orphan_state["unwound_notional_1"] / orig_q1)
                        price_pnl = _q_usd(orphan_state["unwind_price_pnl_exact"])
                        tot_fee = _q_usd(orphan_state["fee_1"] + orphan_state["unwind_fee_1"])
                        fund = _q_usd(orphan_state["funding_usd"])
                        net = _q_usd(orphan_state["unwind_price_pnl_exact"] - tot_fee + fund)
                        total_orphan_adverse = _q_usd(total_orphan_adverse + price_pnl)
                        orphan_emergency_unwinds += 1
                        trade_seq += 1
                        trades.append(
                            TwinTradeRecord(
                                trade_id=f"{parsed['pair_id']}-{policy}-{trade_seq:04d}",
                                pair_id=parsed["pair_id"],
                                policy=policy,
                                sign=orphan_state["sign"],
                                passive_leg=leg1,
                                entry_signal_ts_ms=orphan_state["signal_ts_ms"],
                                entry_fill_ts_ms=orphan_state["leg1_fill_ts_ms"],
                                exit_fill_ts_ms=dec_ts,
                                qty_a=orig_q1 if leg1 == "A" else _ZERO,
                                qty_b=orig_q1 if leg1 == "B" else _ZERO,
                                entry_px_a=orphan_state["fill_px_1"] if leg1 == "A" else _ZERO,
                                entry_px_b=orphan_state["fill_px_1"] if leg1 == "B" else _ZERO,
                                exit_px_a=avg_unwind_px if leg1 == "A" else _ZERO,
                                exit_px_b=avg_unwind_px if leg1 == "B" else _ZERO,
                                gross_mid_pnl_usd=_ZERO,
                                paired_exec_cost_usd=tot_fee,
                                waiting_drift_pnl_usd=orphan_state["waiting_drift_usd"],
                                orphan_adverse_selection_pnl_usd=price_pnl,
                                fee_usd=tot_fee,
                                funding_usd=fund,
                                net_pnl_usd=net,
                                passive_share=_q_ratio(
                                    (orig_q1 * orphan_state["fill_px_1"])
                                    / max(
                                        orig_q1 * orphan_state["fill_px_1"] + orphan_state["unwound_notional_1"],
                                        Decimal("1e-12"),
                                    )
                                ),
                                orphan_event=True,
                                emergency_orphan_unwind=True,
                            )
                        )
                        orphan_state = None
                        action = "ORPHAN_EMERGENCY_UNWIND"
                    else:
                        _rec_reject("ORPHAN_UNWIND_PARTIAL_REJECTED")
                        action = "ORPHAN_EMERGENCY_UNWIND_PARTIAL"
                else:
                    _rec_reject("ORPHAN_UNWIND_LIQUIDITY_REJECTED")
                    action = "ORPHAN_UNWIND_REJECTED"

        # 4. Resolve pending PASSIVE ENTRY from a strictly earlier bar
        elif pending_entry is not None:
            leg1 = pending_entry["leg1"]
            leg2 = pending_entry["leg2"]
            side_1 = pending_entry["side_1"]
            side_2 = pending_entry["side_2"]
            leg1_data = _twin_leg_fields(parsed, leg1)
            leg2_data = _twin_leg_fields(parsed, leg2)
            pending_entry["bars_waited"] += 1

            filled_1, new_q = _passive_bar_fill_qty(
                side_1,
                pending_entry["p_lim"],
                pending_entry["remaining_qty_1"],
                pending_entry["queue_ahead"],
                leg1_data,
            )
            pending_entry["queue_ahead"] = new_q

            if filled_1 > _ZERO:
                p_fill_1 = pending_entry["p_lim"]
                fill_frac = filled_1 / pending_entry["target_qty_1"]
                qty_2 = _q_qty(pending_entry["target_qty_2"] * fill_frac)
                fee_1 = _q_usd(filled_1 * p_fill_1 * (_hip3_fee_bp(leg1_data["growth"], is_maker=True) / _BP_DIV))
                _record_fill(leg1, side_1, filled_1, p_fill_1, fee_1, True, dec_ts)
                fill_to_close_mtm = _q_usd(
                    fill_to_close_mtm + Decimal(side_1) * filled_1 * (leg1_data["close_mid"] - p_fill_1)
                )
                # Waiting drift from decision mid to bar-s mid on both legs
                drift_1 = _q_usd(Decimal(side_1) * filled_1 * (pending_entry["signal_mid_1"] - leg1_data["mid"]))
                drift_2 = _q_usd(Decimal(side_2) * qty_2 * (pending_entry["signal_mid_2"] - leg2_data["mid"]))
                waiting_drift = _q_usd(drift_1 + drift_2)
                leg1_exec_cost = _q_usd(Decimal(side_1) * filled_1 * (p_fill_1 - leg1_data["mid"]))
                leg2_ref_touch = _executable_taker_px(side_2, leg2_data["bid"], leg2_data["ask"], cfg.taker_slip_bp)

                # Mandatory taker cross on Leg 2
                if _can_cross_taker(side_2, qty_2, leg2_data, cfg.enforce_depth):
                    px_2 = leg2_ref_touch
                    fee_2 = _q_usd(qty_2 * px_2 * (_hip3_fee_bp(leg2_data["growth"], is_maker=False) / _BP_DIV))
                    _record_fill(leg2, side_2, qty_2, px_2, fee_2, False, dec_ts)
                    fill_to_close_mtm = _q_usd(
                        fill_to_close_mtm + Decimal(side_2) * qty_2 * (leg2_data["close_mid"] - px_2)
                    )
                    leg2_exec_cost = _q_usd(Decimal(side_2) * qty_2 * (px_2 - leg2_data["mid"]))
                    paired_cost = _q_usd(leg1_exec_cost + leg2_exec_cost + fee_1 + fee_2)
                    open_pos = _make_twin_open_pos(
                        pair_id=parsed["pair_id"],
                        sign=pending_entry["sign"],
                        passive_leg=leg1,
                        side_a=side_1 if leg1 == "A" else side_2,
                        side_b=side_2 if leg1 == "A" else side_1,
                        qty_a=filled_1 if leg1 == "A" else qty_2,
                        qty_b=qty_2 if leg1 == "A" else filled_1,
                        entry_px_a=p_fill_1 if leg1 == "A" else px_2,
                        entry_px_b=px_2 if leg1 == "A" else p_fill_1,
                        entry_signal_mid_a=pending_entry["signal_mid_a"],
                        entry_signal_mid_b=pending_entry["signal_mid_b"],
                        entry_signal_ts_ms=pending_entry["signal_ts_ms"],
                        entry_fill_ts_ms=dec_ts,
                        entry_fee_usd=_q_usd(fee_1 + fee_2),
                        entry_paired_cost_usd=paired_cost,
                        entry_waiting_drift_usd=waiting_drift,
                        orphan_adverse_usd=_ZERO,
                        funding_usd=_ZERO,
                        entry_passive_notional=_q_usd(filled_1 * p_fill_1),
                        entry_total_notional=_q_usd(filled_1 * p_fill_1 + qty_2 * px_2),
                        orphan_event=False,
                    )
                    pending_entry = None
                    action = "PASSIVE_LEG1_FILLED_LEG2_CROSSED"
                else:
                    # Leg 1 filled passively, Leg 2 MISSED -> explicit ORPHAN LEG state!
                    orphan_events_count += 1
                    _rec_reject("LEG2_IOC_MISSED_ORPHAN")
                    orphan_state = {
                        "pair_id": parsed["pair_id"],
                        "sign": pending_entry["sign"],
                        "leg1": leg1,
                        "leg2": leg2,
                        "side_1": side_1,
                        "side_2": side_2,
                        "orig_qty_1": filled_1,
                        "qty_1": filled_1,
                        "qty_2": qty_2,
                        "fill_px_1": p_fill_1,
                        "fee_1": fee_1,
                        "leg1_fill_ts_ms": dec_ts,
                        "leg2_ref_touch": leg2_ref_touch,
                        "leg2_ref_mid": leg2_data["mid"],
                        "leg1_exec_cost_usd": leg1_exec_cost,
                        "waiting_drift_usd": waiting_drift,
                        "signal_mid_a": pending_entry["signal_mid_a"],
                        "signal_mid_b": pending_entry["signal_mid_b"],
                        "signal_ts_ms": pending_entry["signal_ts_ms"],
                        "funding_usd": _ZERO,
                        "bars_orphaned": 0,
                        "unwinding": False,
                        "unwound_qty_1": _ZERO,
                        "unwound_notional_1": _ZERO,
                        "unwind_fee_1": _ZERO,
                        "unwind_price_pnl_exact": _ZERO,
                    }
                    pending_entry = None
                    action = "ORPHAN_LEG1_FILLED_LEG2_MISSED"
            else:
                # No passive fill on this bar -> check strictly causal bounded timeout
                timed_out = (
                    pending_entry["bars_waited"] >= cfg.passive_timeout_bars
                    or (dec_ts - pending_entry["signal_ts_ms"]) >= cfg.passive_timeout_ms
                )
                if timed_out:
                    if cfg.timeout_cross_on_entry:
                        if _can_cross_taker(side_1, pending_entry["target_qty_1"], leg1_data, cfg.enforce_depth) and _can_cross_taker(
                            side_2, pending_entry["target_qty_2"], leg2_data, cfg.enforce_depth
                        ):
                            px_1 = _executable_taker_px(side_1, leg1_data["bid"], leg1_data["ask"], cfg.taker_slip_bp)
                            px_2 = _executable_taker_px(side_2, leg2_data["bid"], leg2_data["ask"], cfg.taker_slip_bp)
                            q1, q2 = pending_entry["target_qty_1"], pending_entry["target_qty_2"]
                            fee_1 = _q_usd(q1 * px_1 * (_hip3_fee_bp(leg1_data["growth"], False) / _BP_DIV))
                            fee_2 = _q_usd(q2 * px_2 * (_hip3_fee_bp(leg2_data["growth"], False) / _BP_DIV))
                            _record_fill(leg1, side_1, q1, px_1, fee_1, False, dec_ts)
                            _record_fill(leg2, side_2, q2, px_2, fee_2, False, dec_ts)
                            fill_to_close_mtm = _q_usd(
                                Decimal(side_1) * q1 * (leg1_data["close_mid"] - px_1)
                                + Decimal(side_2) * q2 * (leg2_data["close_mid"] - px_2)
                            )
                            drift = _q_usd(
                                Decimal(side_1) * q1 * (pending_entry["signal_mid_1"] - leg1_data["mid"])
                                + Decimal(side_2) * q2 * (pending_entry["signal_mid_2"] - leg2_data["mid"])
                            )
                            pcost = _q_usd(
                                Decimal(side_1) * q1 * (px_1 - leg1_data["mid"])
                                + Decimal(side_2) * q2 * (px_2 - leg2_data["mid"])
                                + fee_1
                                + fee_2
                            )
                            open_pos = _make_twin_open_pos(
                                pair_id=parsed["pair_id"],
                                sign=pending_entry["sign"],
                                passive_leg=leg1,
                                side_a=side_1 if leg1 == "A" else side_2,
                                side_b=side_2 if leg1 == "A" else side_1,
                                qty_a=q1 if leg1 == "A" else q2,
                                qty_b=q2 if leg1 == "A" else q1,
                                entry_px_a=px_1 if leg1 == "A" else px_2,
                                entry_px_b=px_2 if leg1 == "A" else px_1,
                                entry_signal_mid_a=pending_entry["signal_mid_a"],
                                entry_signal_mid_b=pending_entry["signal_mid_b"],
                                entry_signal_ts_ms=pending_entry["signal_ts_ms"],
                                entry_fill_ts_ms=dec_ts,
                                entry_fee_usd=_q_usd(fee_1 + fee_2),
                                entry_paired_cost_usd=pcost,
                                entry_waiting_drift_usd=drift,
                                orphan_adverse_usd=_ZERO,
                                funding_usd=_ZERO,
                                entry_passive_notional=_ZERO,
                                entry_total_notional=_q_usd(q1 * px_1 + q2 * px_2),
                                orphan_event=False,
                            )
                            action = "PASSIVE_ENTRY_TIMEOUT_FALLBACK_CROSS"
                        else:
                            action = "PASSIVE_ENTRY_TIMEOUT_CANCELLED"
                    else:
                        action = "PASSIVE_ENTRY_TIMEOUT_CANCELLED"
                    pending_entry = None
                else:
                    action = "PASSIVE_ENTRY_RESTING"

        # 5. Resolve pending PASSIVE EXIT (persist every partial slice; keep rejected/zero-depth qty OPEN!)
        elif pending_exit is not None and open_pos is not None:
            leg1 = pending_exit["leg1"]
            leg2 = pending_exit["leg2"]
            qty1_key = "qty_a" if leg1 == "A" else "qty_b"
            qty2_key = "qty_b" if leg1 == "A" else "qty_a"
            orig1_key = "orig_qty_a" if leg1 == "A" else "orig_qty_b"
            orig2_key = "orig_qty_b" if leg1 == "A" else "orig_qty_a"
            exit_side_1 = pending_exit["exit_side_1"]
            exit_side_2 = pending_exit["exit_side_2"]
            leg1_data = _twin_leg_fields(parsed, leg1)
            leg2_data = _twin_leg_fields(parsed, leg2)
            pending_exit["bars_waited"] += 1

            filled_passive_1 = _ZERO
            filled_any_this_bar = False
            leg2_rejected_this_bar = False

            # Fix #14: ONE shared per-bar executable taker depth budget across proportional
            # close (5a), stub sweep (5b), and timeout sweep (5c) so a single bar can NEVER
            # consume more than its displayed opposing depth across multiple exit paths!
            remaining_depth_bar: Dict[str, Optional[Decimal]] = {
                leg1: (
                    _q_qty_down(max(leg1_data["ask_sz"] if exit_side_1 > 0 else leg1_data["bid_sz"], _ZERO))
                    if cfg.enforce_depth
                    else None
                ),
                leg2: (
                    _q_qty_down(max(leg2_data["ask_sz"] if exit_side_2 > 0 else leg2_data["bid_sz"], _ZERO))
                    if cfg.enforce_depth
                    else None
                ),
            }

            def _take_bar_depth(leg_id: str, req_qty: Decimal, l_data: Mapping[str, Any]) -> Decimal:
                if req_qty <= _ZERO or l_data["ioc_rejected"]:
                    return _ZERO
                avail = remaining_depth_bar[leg_id]
                if avail is not None:
                    if avail <= _ZERO:
                        return _ZERO
                    fill_q = _q_qty_down(min(req_qty, avail))
                    remaining_depth_bar[leg_id] = _normalize_zero(max(avail - fill_q, _ZERO))
                    return fill_q
                return _q_qty_down(req_qty)

            # Step 5a: Attempt passive fill on remaining Leg 1 while not yet in timeout sweep
            if open_pos[qty1_key] > _ZERO and not pending_exit["timed_out"]:
                filled_passive_1, new_q = _passive_bar_fill_qty(
                    exit_side_1,
                    pending_exit["p_lim"],
                    open_pos[qty1_key],
                    pending_exit["queue_ahead"],
                    leg1_data,
                )
                pending_exit["queue_ahead"] = new_q

                if filled_passive_1 > _ZERO:
                    filled_any_this_bar = True
                    _apply_open_pos_exit_slice(
                        open_pos,
                        leg1,
                        exit_side_1,
                        filled_passive_1,
                        pending_exit["p_lim"],
                        leg1_data["mid"],
                        leg1_data["growth"],
                        is_maker=True,
                        ts_ms=dec_ts,
                    )
                    # Hedge-close matching proportion on Leg 2 immediately within shared bar depth
                    if open_pos[qty2_key] > _ZERO:
                        if open_pos[qty1_key] == _ZERO:
                            q2_target = open_pos[qty2_key]
                        else:
                            q2_prop = _q_qty(open_pos[orig2_key] * (filled_passive_1 / open_pos[orig1_key]))
                            q2_target = min(open_pos[qty2_key], q2_prop)
                        fill_2 = _take_bar_depth(leg2, q2_target, leg2_data)
                        if fill_2 > _ZERO:
                            px_2 = _executable_taker_px(exit_side_2, leg2_data["bid"], leg2_data["ask"], cfg.taker_slip_bp)
                            _apply_open_pos_exit_slice(
                                open_pos,
                                leg2,
                                exit_side_2,
                                fill_2,
                                px_2,
                                leg2_data["mid"],
                                leg2_data["growth"],
                                is_maker=False,
                                ts_ms=dec_ts,
                            )
                        if fill_2 < q2_target:
                            _rec_reject("EXIT_LEG2_LIQUIDITY_REJECTED")
                            leg2_rejected_this_bar = True

            # Step 5b: If Leg 1 is already flat but Leg 2 still has open stub, sweep ONLY remaining bar depth
            if open_pos[qty1_key] == _ZERO and open_pos[qty2_key] > _ZERO and not pending_exit["timed_out"]:
                rem_2_stub = open_pos[qty2_key]
                fill_2_stub = _take_bar_depth(leg2, rem_2_stub, leg2_data)
                if fill_2_stub > _ZERO:
                    filled_any_this_bar = True
                    px_2_stub = _executable_taker_px(exit_side_2, leg2_data["bid"], leg2_data["ask"], cfg.taker_slip_bp)
                    _apply_open_pos_exit_slice(
                        open_pos,
                        leg2,
                        exit_side_2,
                        fill_2_stub,
                        px_2_stub,
                        leg2_data["mid"],
                        leg2_data["growth"],
                        is_maker=False,
                        ts_ms=dec_ts,
                    )
                if fill_2_stub < rem_2_stub and not leg2_rejected_this_bar:
                    _rec_reject("EXIT_LEG2_LIQUIDITY_REJECTED")
                    leg2_rejected_this_bar = True

            # Step 5c: Bounded timeout taker sweep of ONLY remaining open quantities (within shared bar depth!)
            timed_out = (
                pending_exit["timed_out"]
                or pending_exit["bars_waited"] >= cfg.passive_timeout_bars
                or (dec_ts - pending_exit["signal_ts_ms"]) >= cfg.passive_timeout_ms
            )
            if timed_out and (open_pos["qty_a"] > _ZERO or open_pos["qty_b"] > _ZERO):
                pending_exit["timed_out"] = True
                if open_pos[qty1_key] > _ZERO:
                    rem_1 = open_pos[qty1_key]
                    take_1 = _take_bar_depth(leg1, rem_1, leg1_data)
                    if take_1 > _ZERO:
                        filled_any_this_bar = True
                        pending_exit["used_taker_fallback_leg1"] = True
                        taker_px_1 = _executable_taker_px(exit_side_1, leg1_data["bid"], leg1_data["ask"], cfg.taker_slip_bp)
                        _apply_open_pos_exit_slice(
                            open_pos,
                            leg1,
                            exit_side_1,
                            take_1,
                            taker_px_1,
                            leg1_data["mid"],
                            leg1_data["growth"],
                            is_maker=False,
                            ts_ms=dec_ts,
                        )
                    if take_1 < rem_1:
                        _rec_reject("EXIT_LEG1_LIQUIDITY_REJECTED")
                if open_pos[qty2_key] > _ZERO:
                    rem_2 = open_pos[qty2_key]
                    take_2 = _take_bar_depth(leg2, rem_2, leg2_data)
                    if take_2 > _ZERO:
                        filled_any_this_bar = True
                        taker_px_2 = _executable_taker_px(exit_side_2, leg2_data["bid"], leg2_data["ask"], cfg.taker_slip_bp)
                        _apply_open_pos_exit_slice(
                            open_pos,
                            leg2,
                            exit_side_2,
                            take_2,
                            taker_px_2,
                            leg2_data["mid"],
                            leg2_data["growth"],
                            is_maker=False,
                            ts_ms=dec_ts,
                        )
                    if take_2 < rem_2 and not leg2_rejected_this_bar:
                        _rec_reject("EXIT_LEG2_LIQUIDITY_REJECTED")
                        leg2_rejected_this_bar = True

            pending_exit["qty_1"] = open_pos[qty1_key]
            pending_exit["qty_2"] = open_pos[qty2_key]

            if open_pos["qty_a"] == _ZERO and open_pos["qty_b"] == _ZERO:
                used_fallback = bool(pending_exit["used_taker_fallback_leg1"])
                _finalize_closed_open_pos(open_pos, dec_ts)
                open_pos = None
                pending_exit = None
                action = "PASSIVE_EXIT_TIMEOUT_FALLBACK" if used_fallback else "PASSIVE_EXIT_FILLED"
            elif pending_exit["timed_out"]:
                action = "PASSIVE_EXIT_TIMEOUT_PARTIAL" if filled_any_this_bar else "PASSIVE_EXIT_TIMEOUT_REJECTED"
            elif filled_passive_1 > _ZERO or filled_any_this_bar:
                action = "PASSIVE_EXIT_PARTIAL_FILL"
            else:
                action = "PASSIVE_EXIT_RESTING"

        # 6. Fresh signal evaluation at bar idx (only when no pending order / orphan active)
        elif gap is not None:
            if open_pos is None:
                # Check frozen convergence entry gate
                if abs(gap) >= cfg.enter_gap:
                    hs_a = _half_spread_bp(parsed["bid_a"], parsed["ask_a"])
                    hs_b = _half_spread_bp(parsed["bid_b"], parsed["ask_b"])
                    rt_bp = _TWO * (hs_a + hs_b) + _TWO * (
                        _hip3_fee_bp(parsed["growth_mode_a"], False)
                        + _hip3_fee_bp(parsed["growth_mode_b"], False)
                    )
                    if abs(gap) * _BP_DIV >= cfg.cost_gate_mult * rt_bp:
                        sign = 1 if gap > _ZERO else -1
                        side_a = -sign
                        side_b = sign
                        qty_a = _q_qty(cfg.leg_notional_usd / mid_a)
                        qty_b = _q_qty(cfg.leg_notional_usd / mid_b)
                        leg_a_data = _twin_leg_fields(parsed, "A")
                        leg_b_data = _twin_leg_fields(parsed, "B")

                        if policy == POLICY_IMMEDIATE_TOUCH_CROSS:
                            if _can_cross_taker(side_a, qty_a, leg_a_data, cfg.enforce_depth) and _can_cross_taker(
                                side_b, qty_b, leg_b_data, cfg.enforce_depth
                            ):
                                px_a = _executable_taker_px(side_a, parsed["bid_a"], parsed["ask_a"], cfg.taker_slip_bp)
                                px_b = _executable_taker_px(side_b, parsed["bid_b"], parsed["ask_b"], cfg.taker_slip_bp)
                                fee_a = _q_usd(qty_a * px_a * (_hip3_fee_bp(parsed["growth_mode_a"], False) / _BP_DIV))
                                fee_b = _q_usd(qty_b * px_b * (_hip3_fee_bp(parsed["growth_mode_b"], False) / _BP_DIV))
                                _record_fill("A", side_a, qty_a, px_a, fee_a, False, dec_ts)
                                _record_fill("B", side_b, qty_b, px_b, fee_b, False, dec_ts)
                                entry_ntl = _q_usd(qty_a * px_a + qty_b * px_b)
                                fill_to_close_mtm = _q_usd(
                                    Decimal(side_a) * qty_a * (close_mid_a - px_a)
                                    + Decimal(side_b) * qty_b * (close_mid_b - px_b)
                                )
                                entry_cost = _q_usd(
                                    Decimal(side_a) * qty_a * (px_a - mid_a)
                                    + Decimal(side_b) * qty_b * (px_b - mid_b)
                                    + fee_a
                                    + fee_b
                                )
                                open_pos = _make_twin_open_pos(
                                    pair_id=parsed["pair_id"],
                                    sign=sign,
                                    passive_leg="NONE",
                                    side_a=side_a,
                                    side_b=side_b,
                                    qty_a=qty_a,
                                    qty_b=qty_b,
                                    entry_px_a=px_a,
                                    entry_px_b=px_b,
                                    entry_signal_mid_a=mid_a,
                                    entry_signal_mid_b=mid_b,
                                    entry_signal_ts_ms=dec_ts,
                                    entry_fill_ts_ms=dec_ts,
                                    entry_fee_usd=_q_usd(fee_a + fee_b),
                                    entry_paired_cost_usd=entry_cost,
                                    entry_waiting_drift_usd=_ZERO,
                                    orphan_adverse_usd=_ZERO,
                                    funding_usd=_ZERO,
                                    entry_passive_notional=_ZERO,
                                    entry_total_notional=entry_ntl,
                                    orphan_event=False,
                                )
                                action = "IMMEDIATE_ENTER"
                            else:
                                _rec_reject("IMMEDIATE_ENTRY_LIQUIDITY_REJECTED")
                                action = "ENTRY_REJECTED"
                        else:
                            # SELECTIVE_PASSIVE_CHALLENGER: choose passive Leg 1 strictly causally at bar t
                            if cfg.passive_leg_mode == "WIDER_SPREAD_OR_A" and hs_b > hs_a:
                                leg1, leg2 = "B", "A"
                                side_1, side_2 = side_b, side_a
                                qty_1, qty_2 = qty_b, qty_a
                                leg1_d = leg_b_data
                                sig_mid_1, sig_mid_2 = mid_b, mid_a
                            else:
                                leg1, leg2 = "A", "B"
                                side_1, side_2 = side_a, side_b
                                qty_1, qty_2 = qty_a, qty_b
                                leg1_d = leg_a_data
                                sig_mid_1, sig_mid_2 = mid_a, mid_b

                            p_lim = leg1_d["bid"] if side_1 > 0 else leg1_d["ask"]
                            touch_sz = leg1_d["bid_sz"] if side_1 > 0 else leg1_d["ask_sz"]
                            pending_entry = {
                                "sign": sign,
                                "leg1": leg1,
                                "leg2": leg2,
                                "side_1": side_1,
                                "side_2": side_2,
                                "target_qty_1": qty_1,
                                "remaining_qty_1": qty_1,
                                "target_qty_2": qty_2,
                                "p_lim": _q_px(p_lim),
                                "queue_ahead": _q_qty(cfg.queue_frac * touch_sz),
                                "signal_mid_1": sig_mid_1,
                                "signal_mid_2": sig_mid_2,
                                "signal_mid_a": mid_a,
                                "signal_mid_b": mid_b,
                                "signal_ts_ms": dec_ts,
                                "bars_waited": 0,
                            }
                            action = f"PASSIVE_ENTRY_POSTED_{leg1}"
            else:
                # Check frozen exit rule (convergence, max hold duration, or continuing previously rejected/partial exit)
                should_exit = (
                    bool(open_pos["exiting"])
                    or Decimal(open_pos["sign"]) * gap <= cfg.leave_gap
                    or (dec_ts - open_pos["entry_fill_ts_ms"]) >= cfg.max_hold_ms
                )
                if should_exit:
                    open_pos["exiting"] = True
                    exit_side_a = -open_pos["side_a"]
                    exit_side_b = -open_pos["side_b"]
                    if policy == POLICY_IMMEDIATE_TOUCH_CROSS:
                        leg_a_data = _twin_leg_fields(parsed, "A")
                        leg_b_data = _twin_leg_fields(parsed, "B")
                        req_a = open_pos["qty_a"]
                        req_b = open_pos["qty_b"]
                        fill_a = _taker_fill_qty_twin(exit_side_a, req_a, leg_a_data, cfg.enforce_depth)
                        fill_b = _taker_fill_qty_twin(exit_side_b, req_b, leg_b_data, cfg.enforce_depth)

                        if fill_a > _ZERO:
                            px_a = _executable_taker_px(exit_side_a, parsed["bid_a"], parsed["ask_a"], cfg.taker_slip_bp)
                            _apply_open_pos_exit_slice(
                                open_pos,
                                "A",
                                exit_side_a,
                                fill_a,
                                px_a,
                                mid_a,
                                parsed["growth_mode_a"],
                                is_maker=False,
                                ts_ms=dec_ts,
                            )
                        if fill_b > _ZERO:
                            px_b = _executable_taker_px(exit_side_b, parsed["bid_b"], parsed["ask_b"], cfg.taker_slip_bp)
                            _apply_open_pos_exit_slice(
                                open_pos,
                                "B",
                                exit_side_b,
                                fill_b,
                                px_b,
                                mid_b,
                                parsed["growth_mode_b"],
                                is_maker=False,
                                ts_ms=dec_ts,
                            )

                        if open_pos["qty_a"] == _ZERO and open_pos["qty_b"] == _ZERO:
                            _finalize_closed_open_pos(open_pos, dec_ts)
                            open_pos = None
                            action = "IMMEDIATE_EXIT"
                        elif fill_a > _ZERO or fill_b > _ZERO:
                            _rec_reject("IMMEDIATE_EXIT_PARTIAL_REJECTED")
                            action = "IMMEDIATE_EXIT_PARTIAL"
                        else:
                            _rec_reject("IMMEDIATE_EXIT_LIQUIDITY_REJECTED")
                            action = "IMMEDIATE_EXIT_REJECTED"
                    else:
                        leg1 = open_pos["passive_leg"] if open_pos["passive_leg"] in ("A", "B") else "A"
                        leg2 = "B" if leg1 == "A" else "A"
                        exit_s1 = exit_side_a if leg1 == "A" else exit_side_b
                        exit_s2 = exit_side_b if leg1 == "A" else exit_side_a
                        q1 = open_pos["qty_a"] if leg1 == "A" else open_pos["qty_b"]
                        q2 = open_pos["qty_b"] if leg1 == "A" else open_pos["qty_a"]
                        leg1_d = _twin_leg_fields(parsed, leg1)
                        p_lim = leg1_d["bid"] if exit_s1 > 0 else leg1_d["ask"]
                        touch_sz = leg1_d["bid_sz"] if exit_s1 > 0 else leg1_d["ask_sz"]
                        pending_exit = {
                            "leg1": leg1,
                            "leg2": leg2,
                            "exit_side_1": exit_s1,
                            "exit_side_2": exit_s2,
                            "qty_1": q1,
                            "qty_2": q2,
                            "p_lim": _q_px(p_lim),
                            "queue_ahead": _q_qty(cfg.queue_frac * touch_sz),
                            "signal_ts_ms": dec_ts,
                            "bars_waited": 0,
                            "timed_out": False,
                            "used_taker_fallback_leg1": False,
                        }
                        action = f"PASSIVE_EXIT_POSTED_{leg1}"

        # 7. Exact bar-close MTM & equity reconciliation
        unrl_exact = _compute_open_mtm_exact(close_mid_a, close_mid_b)
        oq_a = open_pos["qty_a"] if open_pos is not None else (
            orphan_state["qty_1"] if (orphan_state is not None and orphan_state["leg1"] == "A") else _ZERO
        )
        oq_b = open_pos["qty_b"] if open_pos is not None else (
            orphan_state["qty_1"] if (orphan_state is not None and orphan_state["leg1"] == "B") else _ZERO
        )
        snapshots.append(
            TwinBarSnapshot(
                bar_index=idx,
                pair_id=parsed["pair_id"],
                event_ts_ms=ev_ts,
                arrival_ts_ms=arr_ts,
                decision_ts_ms=dec_ts,
                status="OK",
                rejected_reason=None,
                gap=gap,
                baseline=baseline,
                action=action,
                open_qty_a=_q_qty(oq_a),
                open_qty_b=_q_qty(oq_b),
                orphan_active=orphan_state is not None,
                fill_to_close_mtm_usd=_q_usd(fill_to_close_mtm),
                unrealized_mtm_usd=_q_usd(unrl_exact),
                realized_net_pnl_usd=_q_usd(realized_net_pnl_exact),
                equity_usd=_q_usd(cfg.initial_equity_usd + realized_net_pnl_exact + unrl_exact),
            )
        )

    # Independent double-entry reconciliation from raw fill_ledger + funding_ledger + ending MTM
    ledger_signed_a = _ZERO
    ledger_signed_b = _ZERO
    ledger_cash_pnl = _ZERO
    ledger_fee_total = _ZERO
    for fl in fill_ledger:
        signed_q = Decimal(fl["side"]) * fl["qty"]
        if fl["leg"] == "A":
            ledger_signed_a += signed_q
        else:
            ledger_signed_b += signed_q
        ledger_cash_pnl += -signed_q * fl["px"] - fl["fee_usd"]
        ledger_fee_total += fl["fee_usd"]
    ledger_funding_total = sum(funding_ledger, _ZERO)
    ledger_cash_pnl += ledger_funding_total

    ledger_open_mtm = _ZERO
    if ledger_signed_a != _ZERO and last_valid_mid_a is not None:
        ledger_open_mtm += ledger_signed_a * last_valid_mid_a
    if ledger_signed_b != _ZERO and last_valid_mid_b is not None:
        ledger_open_mtm += ledger_signed_b * last_valid_mid_b
    ledger_total_net_exact = ledger_cash_pnl + ledger_open_mtm

    reported_signed_a = (
        Decimal(open_pos["side_a"]) * open_pos["qty_a"]
        if open_pos is not None
        else (
            Decimal(orphan_state["side_1"]) * orphan_state["qty_1"]
            if (orphan_state is not None and orphan_state["leg1"] == "A")
            else _ZERO
        )
    )
    reported_signed_b = (
        Decimal(open_pos["side_b"]) * open_pos["qty_b"]
        if open_pos is not None
        else (
            Decimal(orphan_state["side_1"]) * orphan_state["qty_1"]
            if (orphan_state is not None and orphan_state["leg1"] == "B")
            else _ZERO
        )
    )
    ending_unrl_exact = _compute_open_mtm_exact(last_valid_mid_a, last_valid_mid_b)
    total_net_exact = realized_net_pnl_exact + ending_unrl_exact

    inv_mismatch_usd = _ZERO
    if reported_signed_a != ledger_signed_a:
        ref_a = last_valid_mid_a if last_valid_mid_a is not None else _ONE
        inv_mismatch_usd += abs(reported_signed_a - ledger_signed_a) * ref_a
    if reported_signed_b != ledger_signed_b:
        ref_b = last_valid_mid_b if last_valid_mid_b is not None else _ONE
        inv_mismatch_usd += abs(reported_signed_b - ledger_signed_b) * ref_b

    reconcil_diff = _q_usd(total_net_exact - ledger_total_net_exact)
    if reconcil_diff == _ZERO and inv_mismatch_usd > _ZERO:
        reconcil_diff = _q_usd(inv_mismatch_usd)

    realized_net_pnl = _q_usd(realized_net_pnl_exact)
    ending_unrl = _q_usd(ending_unrl_exact)
    total_net = _q_usd(total_net_exact)
    ending_eq = _q_usd(cfg.initial_equity_usd + total_net)
    total_fee = _q_usd(ledger_fee_total)
    total_funding = _q_usd(ledger_funding_total)
    passive_share = (
        _q_ratio(passive_notional_sum / total_traded_notional_sum)
        if total_traded_notional_sum > _ZERO
        else _ZERO
    )
    open_end = (1 if open_pos is not None else 0) + (1 if orphan_state is not None else 0)
    prefix_digest = _sha256_canonical([s.to_dict() for s in snapshots])

    return TwinExecutionResult(
        execution_mode=EXECUTION_MODE,
        live_order_capable=LIVE_ORDER_CAPABLE,
        fee_schedule_verified=FEE_SCHEDULE_VERIFIED,
        candidate_status=CANDIDATE_STATUS,
        policy=policy,
        bars_processed=len(bars),
        bars_valid=bars_valid,
        bars_rejected=bars_rejected,
        rejection_counts=rejection_counts,
        closed_trades=len(trades),
        open_positions_at_end=open_end,
        orphan_events_count=orphan_events_count,
        orphan_emergency_unwinds=orphan_emergency_unwinds,
        initial_equity_usd=_q_usd(cfg.initial_equity_usd),
        total_gross_mid_pnl_usd=_q_usd(total_gross_mid),
        total_paired_exec_cost_usd=_q_usd(total_paired_exec_cost),
        total_waiting_drift_pnl_usd=_q_usd(total_waiting_drift),
        total_orphan_adverse_selection_pnl_usd=_q_usd(total_orphan_adverse),
        total_fee_usd=total_fee,
        total_funding_usd=total_funding,
        total_realized_net_pnl_usd=realized_net_pnl,
        ending_unrealized_mtm_usd=ending_unrl,
        total_net_pnl_usd=total_net,
        ending_equity_usd=ending_eq,
        passive_fill_share=passive_share,
        reconciliation_diff_usd=reconcil_diff,
        trades=tuple(trades),
        bar_snapshots=tuple(snapshots),
        prefix_sha256=prefix_digest,
    )


def compare_twin_execution_policies(
    quote_bars: Sequence[Union[TwinQuoteBar, Mapping[str, Any]]],
    *,
    config: Optional[TwinExecutionConfig] = None,
    live: bool = False,
) -> Dict[str, Any]:
    """Run Arm A control (`IMMEDIATE_TOUCH_CROSS`) vs challenger (`SELECTIVE_PASSIVE_CHALLENGER`)."""
    _require_paper_shadow(live)
    ctrl = evaluate_twin_execution_challenger(
        quote_bars,
        policy=POLICY_IMMEDIATE_TOUCH_CROSS,
        config=config,
        live=False,
    )
    chal = evaluate_twin_execution_challenger(
        quote_bars,
        policy=POLICY_SELECTIVE_PASSIVE_CHALLENGER,
        config=config,
        live=False,
    )
    net_delta = _q_usd(chal.total_net_pnl_usd - ctrl.total_net_pnl_usd)
    fee_saved = _q_usd(ctrl.total_fee_usd - chal.total_fee_usd)
    return {
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
        "candidate_status": CANDIDATE_STATUS,
        "control_policy": POLICY_IMMEDIATE_TOUCH_CROSS,
        "challenger_policy": POLICY_SELECTIVE_PASSIVE_CHALLENGER,
        "challenger_minus_control_net_pnl_usd": str(net_delta),
        "challenger_fee_savings_usd": str(fee_saved),
        "challenger_orphan_events": chal.orphan_events_count,
        "challenger_orphan_adverse_selection_pnl_usd": str(chal.total_orphan_adverse_selection_pnl_usd),
        "control": ctrl.to_dict(),
        "challenger": chal.to_dict(),
    }


# ---------------------------------------------------------------------------
# Arm B — C293 Registered Execution Harness (C243 Primary + C46 Secondary)
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class C243SignalBar:
    """Hourly BTC + alts closed-bar observation for frozen C243 lead-lag order generation."""

    open_ts_ms: int
    arrival_ts_ms: int
    btc_close: Any
    alt_closes: Mapping[str, Any]
    bar_duration_ms: int = MS_PER_HOUR
    decision_ts_ms: Optional[int] = None
    clock_skew_ms: int = 0


@dataclass(frozen=True)
class C46SignalBar:
    """Closed-bar observation for frozen C46 HL-vs-Binance funding+basis carry (HL leg only mutable)."""

    open_ts_ms: int
    arrival_ts_ms: int
    hl_funding_rates: Mapping[str, Any]         # per-interval HL funding rate (default 1h)
    binance_funding_rates: Mapping[str, Any]    # per-interval Binance funding rate (default 8h)
    hl_mids: Mapping[str, Any]
    bar_duration_ms: int = MS_PER_DAY
    decision_ts_ms: Optional[int] = None
    hl_funding_interval_h: int = 1
    binance_funding_interval_h: int = 8
    clock_skew_ms: int = 0


@dataclass(frozen=True)
class C293Order:
    """Deterministic frozen target order emitted by C243 or C46."""

    order_id: str
    arm: str
    cycle_id: str
    decision_ts_ms: int
    coin: str
    side: int                          # +1 buy, -1 sell on Hyperliquid
    notional_usd: Decimal
    reference_mid: Decimal
    qty: Decimal
    venue: str = "hyperliquid"
    hl_only_cost_mutable: bool = True
    paired_fixed_taker_venue: Optional[str] = None
    paired_fixed_taker_cost_bp: Decimal = _ZERO
    is_reduce_only: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "order_id": self.order_id,
            "arm": self.arm,
            "cycle_id": self.cycle_id,
            "decision_ts_ms": self.decision_ts_ms,
            "coin": self.coin,
            "side": self.side,
            "notional_usd": str(self.notional_usd),
            "reference_mid": str(self.reference_mid),
            "qty": str(self.qty),
            "venue": self.venue,
            "hl_only_cost_mutable": self.hl_only_cost_mutable,
            "paired_fixed_taker_venue": self.paired_fixed_taker_venue,
            "paired_fixed_taker_cost_bp": str(self.paired_fixed_taker_cost_bp),
            "is_reduce_only": self.is_reduce_only,
        }


@dataclass(frozen=True)
class C293OrderList:
    """Frozen causal order list produced by `build_c293_frozen_order_list`."""

    arm: str
    orders: Tuple[C293Order, ...]
    bars_processed: int
    bars_rejected: int
    rejection_counts: Dict[str, int]
    hl_only_cost_mutable: bool
    fixed_external_leg_venue: Optional[str]
    prefix_sha256: str

    def __len__(self) -> int:
        return len(self.orders)

    def __iter__(self):
        return iter(self.orders)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "arm": self.arm,
            "order_count": len(self.orders),
            "bars_processed": self.bars_processed,
            "bars_rejected": self.bars_rejected,
            "rejection_counts": dict(sorted(self.rejection_counts.items())),
            "hl_only_cost_mutable": self.hl_only_cost_mutable,
            "fixed_external_leg_venue": self.fixed_external_leg_venue,
            "prefix_sha256": self.prefix_sha256,
            "orders": [o.to_dict() for o in self.orders],
        }


@dataclass(frozen=True)
class TapeQuoteEvent:
    """Single causal BBO + trade-print + optional L2 event on Hyperliquid tape."""

    coin: str
    event_ts_ms: int
    arrival_ts_ms: int
    bid: Any
    ask: Any
    bid_sz: Any = Decimal("1000")
    ask_sz: Any = Decimal("1000")
    trade_px: Optional[Any] = None
    trade_sz: Any = Decimal("0")
    trade_aggressor: str = ""          # "A"/"S" (seller hits bid) or "B" (buyer lifts ask)
    l2_asks: Tuple[Tuple[Any, Any], ...] = ()
    l2_bids: Tuple[Tuple[Any, Any], ...] = ()
    clock_skew_ms: int = 0


@dataclass(frozen=True)
class C293Config:
    """Frozen configuration for Arm B (C293 registered execution harness)."""

    equity_usd: Decimal = Decimal("10000.00")
    # C243 frozen signal parameters (apex/maker_46_243.py:events_243)
    c243_lookback_bars: int = C243_FROZEN_LOOKBACK_HOURS
    c243_k_sigma: Decimal = C243_FROZEN_K_SIGMA
    c243_hold_bars: int = C243_FROZEN_HOLD_HOURS
    c243_target_vol: Decimal = C243_FROZEN_TARGET_VOL
    c243_max_weight: Decimal = C243_FROZEN_MAX_WEIGHT
    c243_historical_deficit_pct: Decimal = C243_DEFAULT_ANNUAL_DEFICIT_PCT
    c243_annual_hl_turnover_x: Decimal = C243_DEFAULT_ANNUAL_HL_TURNOVER_X
    # C46 frozen signal parameters (docs/HL_EDGE.md §122)
    c46_mean_window_bars: int = C46_FROZEN_MEAN_WINDOW_BARS
    c46_enter_gap_ann: Decimal = C46_FROZEN_ENTER_GAP_ANN
    c46_leave_gap_ann: Decimal = C46_FROZEN_LEAVE_GAP_ANN
    c46_max_pairs: int = C46_FROZEN_MAX_PAIRS
    c46_weight_per_side: Decimal = C46_FROZEN_WEIGHT_PER_SIDE
    c46_historical_deficit_pct: Decimal = C46_HISTORICAL_DEFICIT_PCT
    c46_annual_hl_turnover_x: Decimal = C46_DEFAULT_ANNUAL_HL_TURNOVER_X
    c46_binance_fixed_taker_cost_bp: Decimal = (
        BINANCE_TAKER_BP + BINANCE_TAKER_SLIP_BP + BINANCE_DEFAULT_HALF_SPREAD_BP
    )
    # Execution & microstructure parameters
    hl_maker_fee_bp: Decimal = HL_PERP_MAKER_BP
    hl_taker_fee_bp: Decimal = HL_PERP_TAKER_BP
    hl_taker_slip_bp: Decimal = HL_TOP10_SLIP_BP
    passive_timeout_ms: int = 5 * MS_PER_MINUTE
    requote_ms: int = MS_PER_MINUTE
    max_reprices: int = 2
    reprice_drift_bp: Decimal = Decimal("5.0")
    abort_drift_bp: Decimal = Decimal("15.0")
    queue_frac: Decimal = Decimal("1.0")
    selective_max_queue_multiple: Decimal = Decimal("5.0")
    # Freshness & sample gates
    max_signal_staleness_ms: int = MAX_SIGNAL_STALENESS_MS
    max_bbo_age_ms: int = MAX_BBO_AGE_MS
    max_clock_skew_ms: int = MAX_CLOCK_SKEW_MS
    min_tape_days: int = MIN_TAPE_DAYS
    min_decision_cycles: int = MIN_DECISION_CYCLES
    bootstrap_resamples: int = 500
    bootstrap_seed: int = 293001
    registered_policy: Optional[str] = None  # optional pre-registered single challenger policy

    def __post_init__(self) -> None:
        for fname in (
            "equity_usd",
            "c243_k_sigma",
            "c243_target_vol",
            "c243_max_weight",
            "c243_historical_deficit_pct",
            "c243_annual_hl_turnover_x",
            "c46_enter_gap_ann",
            "c46_leave_gap_ann",
            "c46_weight_per_side",
            "c46_historical_deficit_pct",
            "c46_annual_hl_turnover_x",
            "c46_binance_fixed_taker_cost_bp",
            "hl_maker_fee_bp",
            "hl_taker_fee_bp",
            "hl_taker_slip_bp",
            "reprice_drift_bp",
            "abort_drift_bp",
            "queue_frac",
            "selective_max_queue_multiple",
        ):
            _to_decimal(getattr(self, fname), fname)
        if self.equity_usd <= _ZERO:
            raise ValueError("equity_usd must be > 0")
        if self.c243_lookback_bars < 2:
            raise ValueError("c243_lookback_bars must be >= 2")
        if self.c243_hold_bars < 1:
            raise ValueError("c243_hold_bars must be >= 1")
        if self.c46_mean_window_bars < 1:
            raise ValueError("c46_mean_window_bars must be >= 1")
        if self.passive_timeout_ms < 1 or self.requote_ms < 1:
            raise ValueError("passive_timeout_ms and requote_ms must be >= 1")
        if self.min_tape_days < 1 or self.min_decision_cycles < 1:
            raise ValueError("sample gate thresholds must be >= 1")
        if self.bootstrap_resamples < 20:
            raise ValueError("bootstrap_resamples must be >= 20")
        if self.registered_policy is not None and self.registered_policy not in C293_CHALLENGER_POLICIES:
            raise ValueError(
                f"registered_policy must be None or in {C293_CHALLENGER_POLICIES}, got {self.registered_policy!r}"
            )


@dataclass(frozen=True)
class C293PricedOrder:
    """Single order priced under one C293 execution policy."""

    order_id: str
    arm: str
    cycle_id: str
    coin: str
    side: int
    policy: str
    on_tape: bool
    rejection_reason: Optional[str]
    notional_usd: Decimal
    arrival_mid: Decimal
    avg_exec_px: Decimal
    hl_price_is_bp: Decimal
    hl_fee_bp: Decimal
    hl_total_cost_bp: Decimal
    fixed_external_leg_cost_bp: Decimal
    combined_two_leg_cost_bp: Decimal
    passive_share: Decimal
    full_passive: bool
    aborted_adverse_drift: bool
    timed_out: bool
    reprices: int
    wait_ms: int
    requested_qty: Decimal = _ZERO
    filled_qty: Decimal = _ZERO
    unfilled_qty: Decimal = _ZERO
    fill_ratio: Decimal = _ZERO
    filled_notional_usd: Decimal = _ZERO
    unfilled_notional_usd: Decimal = _ZERO
    ioc_cancelled: bool = False
    pricing_end_ts_ms: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "order_id": self.order_id,
            "arm": self.arm,
            "cycle_id": self.cycle_id,
            "coin": self.coin,
            "side": self.side,
            "policy": self.policy,
            "on_tape": self.on_tape,
            "rejection_reason": self.rejection_reason,
            "notional_usd": str(self.notional_usd),
            "arrival_mid": str(self.arrival_mid),
            "avg_exec_px": str(self.avg_exec_px),
            "hl_price_is_bp": str(self.hl_price_is_bp),
            "hl_fee_bp": str(self.hl_fee_bp),
            "hl_total_cost_bp": str(self.hl_total_cost_bp),
            "fixed_external_leg_cost_bp": str(self.fixed_external_leg_cost_bp),
            "combined_two_leg_cost_bp": str(self.combined_two_leg_cost_bp),
            "passive_share": str(self.passive_share),
            "full_passive": self.full_passive,
            "aborted_adverse_drift": self.aborted_adverse_drift,
            "timed_out": self.timed_out,
            "reprices": self.reprices,
            "wait_ms": self.wait_ms,
            "requested_qty": str(self.requested_qty),
            "filled_qty": str(self.filled_qty),
            "unfilled_qty": str(self.unfilled_qty),
            "fill_ratio": str(self.fill_ratio),
            "filled_notional_usd": str(self.filled_notional_usd),
            "unfilled_notional_usd": str(self.unfilled_notional_usd),
            "ioc_cancelled": self.ioc_cancelled,
            "pricing_end_ts_ms": self.pricing_end_ts_ms,
        }


@dataclass(frozen=True)
class C293PolicyMetrics:
    """Aggregated cycle-clustered performance & savings vs IMMEDIATE_IOC for one policy."""

    policy: str
    orders_priced: int
    decision_cycles: int
    mean_hl_cost_bp: Decimal
    mean_fixed_external_cost_bp: Decimal
    mean_combined_cost_bp: Decimal
    mean_passive_share: Decimal
    full_passive_rate: Decimal
    adverse_abort_rate: Decimal
    mean_saved_vs_ioc_bp: Decimal
    binance_leg_saving_bp: Decimal
    se_saved_bp: Decimal
    analytic_lower_bound_bp: Decimal
    block_bootstrap_lower_bound_bp: Decimal
    conservative_lower_bound_bp: Decimal
    annual_saving_mean_pct: Decimal
    annual_saving_lower_bound_pct: Decimal
    required_deficit_bp: Decimal
    historical_deficit_pct: Decimal
    deficit_covered: bool
    total_requested_qty: Decimal = _ZERO
    total_filled_qty: Decimal = _ZERO
    total_unfilled_qty: Decimal = _ZERO
    total_unfilled_notional_usd: Decimal = _ZERO
    mean_fill_ratio: Decimal = _ZERO
    ioc_cancelled_orders: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "policy": self.policy,
            "orders_priced": self.orders_priced,
            "decision_cycles": self.decision_cycles,
            "mean_hl_cost_bp": str(self.mean_hl_cost_bp),
            "mean_fixed_external_cost_bp": str(self.mean_fixed_external_cost_bp),
            "mean_combined_cost_bp": str(self.mean_combined_cost_bp),
            "mean_passive_share": str(self.mean_passive_share),
            "full_passive_rate": str(self.full_passive_rate),
            "adverse_abort_rate": str(self.adverse_abort_rate),
            "mean_saved_vs_ioc_bp": str(self.mean_saved_vs_ioc_bp),
            "binance_leg_saving_bp": str(self.binance_leg_saving_bp),
            "se_saved_bp": str(self.se_saved_bp),
            "analytic_lower_bound_bp": str(self.analytic_lower_bound_bp),
            "block_bootstrap_lower_bound_bp": str(self.block_bootstrap_lower_bound_bp),
            "conservative_lower_bound_bp": str(self.conservative_lower_bound_bp),
            "annual_saving_mean_pct": str(self.annual_saving_mean_pct),
            "annual_saving_lower_bound_pct": str(self.annual_saving_lower_bound_pct),
            "required_deficit_bp": str(self.required_deficit_bp),
            "historical_deficit_pct": str(self.historical_deficit_pct),
            "deficit_covered": self.deficit_covered,
            "total_requested_qty": str(self.total_requested_qty),
            "total_filled_qty": str(self.total_filled_qty),
            "total_unfilled_qty": str(self.total_unfilled_qty),
            "total_unfilled_notional_usd": str(self.total_unfilled_notional_usd),
            "mean_fill_ratio": str(self.mean_fill_ratio),
            "ioc_cancelled_orders": self.ioc_cancelled_orders,
        }


@dataclass(frozen=True)
class C293EvaluationResult:
    """Complete C293 execution revival evaluation with sample gate & honest verdict."""

    execution_mode: str
    live_order_capable: bool
    fee_schedule_verified: bool
    candidate_status: str
    arm: str
    hl_only_cost_mutable: bool
    fixed_external_leg_venue: Optional[str]
    total_orders_submitted: int
    common_orders_priced: int
    rejected_orders: int
    rejection_counts: Dict[str, int]
    distinct_tape_days: int
    tape_span_days: Decimal
    decision_cycles: int
    min_tape_days_required: int
    min_decision_cycles_required: int
    sample_gate_passed: bool
    judged_policy: str
    verdict: str
    verdict_reason: str
    historical_deficit_pct: Decimal
    annual_hl_turnover_x_equity: Decimal
    control_saved_bp: Optional[Decimal]
    policies: Dict[str, C293PolicyMetrics]
    priced_orders: Tuple[C293PricedOrder, ...]
    prefix_sha256: str
    cohort_coverage_days: int = 0
    raw_tape_days: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "execution_mode": self.execution_mode,
            "live_order_capable": self.live_order_capable,
            "fee_schedule_verified": self.fee_schedule_verified,
            "candidate_status": self.candidate_status,
            "arm": self.arm,
            "hl_only_cost_mutable": self.hl_only_cost_mutable,
            "fixed_external_leg_venue": self.fixed_external_leg_venue,
            "total_orders_submitted": self.total_orders_submitted,
            "common_orders_priced": self.common_orders_priced,
            "rejected_orders": self.rejected_orders,
            "rejection_counts": dict(sorted(self.rejection_counts.items())),
            "distinct_tape_days": self.distinct_tape_days,
            "cohort_coverage_days": self.cohort_coverage_days,
            "raw_tape_days": self.raw_tape_days,
            "tape_span_days": str(self.tape_span_days),
            "decision_cycles": self.decision_cycles,
            "min_tape_days_required": self.min_tape_days_required,
            "min_decision_cycles_required": self.min_decision_cycles_required,
            "sample_gate_passed": self.sample_gate_passed,
            "judged_policy": self.judged_policy,
            "verdict": self.verdict,
            "verdict_reason": self.verdict_reason,
            "historical_deficit_pct": str(self.historical_deficit_pct),
            "annual_hl_turnover_x_equity": str(self.annual_hl_turnover_x_equity),
            "control_saved_bp": None if self.control_saved_bp is None else str(self.control_saved_bp),
            "policies": {k: v.to_dict() for k, v in self.policies.items()},
            "priced_orders": [p.to_dict() for p in self.priced_orders],
            "prefix_sha256": self.prefix_sha256,
        }


def _cycle_id_from_ts(ts_ms: int) -> str:
    """Deterministic UTC hour bucket ID from epoch milliseconds (zero datetime/wall-clock calls)."""
    hour_index = ts_ms // MS_PER_HOUR
    return f"H{hour_index:08d}"


def _deterministic_order_id(arm: str, cycle_id: str, coin: str, seq: int) -> str:
    raw = f"c293|{arm}|{cycle_id}|{coin}|{seq}".encode("utf-8")
    return "ord_" + hashlib.sha256(raw).hexdigest()[:16]


def _coerce_c243_bar(item: Union[C243SignalBar, Mapping[str, Any]]) -> C243SignalBar:
    if isinstance(item, C243SignalBar):
        return item
    if isinstance(item, Mapping):
        return C243SignalBar(**dict(item))
    raise TypeError(f"expected C243SignalBar or mapping, got {type(item).__name__}")


def _coerce_c46_bar(item: Union[C46SignalBar, Mapping[str, Any]]) -> C46SignalBar:
    if isinstance(item, C46SignalBar):
        return item
    if isinstance(item, Mapping):
        return C46SignalBar(**dict(item))
    raise TypeError(f"expected C46SignalBar or mapping, got {type(item).__name__}")


def _coerce_tape_event(item: Union[TapeQuoteEvent, Mapping[str, Any]]) -> TapeQuoteEvent:
    if isinstance(item, TapeQuoteEvent):
        return item
    if isinstance(item, Mapping):
        return TapeQuoteEvent(**dict(item))
    raise TypeError(f"expected TapeQuoteEvent or mapping, got {type(item).__name__}")


def build_c293_frozen_order_list(
    signal_bars: Sequence[Union[C243SignalBar, C46SignalBar, Mapping[str, Any]]],
    arm: str = ARM_C243,
    *,
    config: Optional[C293Config] = None,
) -> C293OrderList:
    """Construct deterministic frozen target orders from strictly causal signal bars.

    Supported arms:
      * `arm="C243"`: BTC hourly shock lead-lag into alts (primary arm).
      * `arm="C46"`: HL vs Binance funding+basis carry — emits ONLY the
        Hyperliquid leg for execution revival, explicitly tagging the Binance
        leg as a fixed non-mutable taker leg (`hl_only_cost_mutable=True`).
    """
    if arm not in VALID_C293_ARMS:
        raise ValueError(f"arm must be one of {VALID_C293_ARMS}, got {arm!r}")
    cfg = config or C293Config()

    if arm == ARM_C243:
        return _build_c243_orders(signal_bars, cfg)
    return _build_c46_orders(signal_bars, cfg)


def _build_c243_orders(
    signal_bars: Sequence[Union[C243SignalBar, Mapping[str, Any]]],
    cfg: C293Config,
) -> C293OrderList:
    bars = [_coerce_c243_bar(b) for b in signal_bars]
    rejection_counts: Dict[str, int] = {}
    orders: List[C293Order] = []

    prev_event_ts: Optional[int] = None
    valid_rows: List[Dict[str, Any]] = []
    bars_rejected = 0
    order_seq = 0
    ann_factor = Decimal(8760).sqrt()

    def _rej(reason: str) -> None:
        rejection_counts[reason] = rejection_counts.get(reason, 0) + 1

    for idx, bar in enumerate(bars):
        o_ts, o_err = _try_strict_int(bar.open_ts_ms)
        dur_ms, d_err = _try_strict_int(bar.bar_duration_ms)
        if not o_err and not d_err and o_ts is not None and dur_ms is not None and dur_ms > 0:
            ev_ts_chk = o_ts + dur_ms
            if prev_event_ts is not None and ev_ts_chk < prev_event_ts:
                raise ValueError(
                    f"non-monotonic C243 signal bar timestamp at index {idx}: {ev_ts_chk} < {prev_event_ts}"
                )
            prev_event_ts = ev_ts_chk

        arr_ts, arr_err = _try_strict_int(bar.arrival_ts_ms)
        dec_raw = bar.arrival_ts_ms if bar.decision_ts_ms is None else bar.decision_ts_ms
        dec_ts, dec_err = _try_strict_int(dec_raw)
        skew_ms, sk_err = _try_strict_int(bar.clock_skew_ms)

        if (
            o_err or d_err or arr_err or dec_err or sk_err
            or o_ts is None or dur_ms is None or dur_ms <= 0
            or arr_ts is None or dec_ts is None or skew_ms is None
        ):
            bars_rejected += 1
            _rej("INVALID_TIMESTAMP")
            continue

        ev_ts = o_ts + dur_ms
        if arr_ts < ev_ts:
            bars_rejected += 1
            _rej("ARRIVAL_BEFORE_EVENT")
            continue
        if arr_ts > dec_ts:
            bars_rejected += 1
            _rej("UNARRIVED_DATA")
            continue
        if dec_ts - ev_ts > cfg.max_signal_staleness_ms:
            bars_rejected += 1
            _rej("STALE_SIGNAL_BAR")
            continue
        if abs(skew_ms) > cfg.max_clock_skew_ms:
            bars_rejected += 1
            _rej("CLOCK_SKEW_EXCEEDED")
            continue

        # Defensively reject bool/non-int funding interval if attached to bar
        bad_interval = False
        for _attr in ("funding_interval_h", "hl_funding_interval_h", "binance_funding_interval_h"):
            _ival = getattr(bar, _attr, None)
            if _ival is not None and not _is_valid_funding_interval(_ival):
                bad_interval = True
                break
        if bad_interval:
            bars_rejected += 1
            _rej("INVALID_FUNDING_INTERVAL")
            continue

        btc_px, btc_err = _try_decimal(bar.btc_close)
        if btc_err or btc_px is None or btc_px <= _ZERO:
            bars_rejected += 1
            _rej(btc_err or "INVALID_BTC_PRICE")
            continue

        parsed_alts: Dict[str, Decimal] = {}
        bad_alt_reason: Optional[str] = None
        for coin, raw_px in sorted(bar.alt_closes.items()):
            px, aerr = _try_decimal(raw_px)
            if aerr or px is None or px <= _ZERO:
                bad_alt_reason = aerr or "INVALID_ALT_PRICE"
                break
            parsed_alts[str(coin)] = px
        if bad_alt_reason is not None or not parsed_alts:
            bars_rejected += 1
            _rej(bad_alt_reason or "EMPTY_ALT_CLOSES")
            continue

        valid_rows.append(
            {
                "orig_idx": idx,
                "ev_ts": ev_ts,
                "arr_ts": arr_ts,
                "dec_ts": dec_ts,
                "btc_px": btc_px,
                "alts": parsed_alts,
            }
        )

    # Strictly evaluate on a monotonic decision clock using ONLY rows with arrival_ts_ms <= decision_ts_ms
    decision_times = sorted({r["dec_ts"] for r in valid_rows})
    book: Dict[str, Decimal] = {}
    expire_bar: Optional[int] = None
    win = cfg.c243_lookback_bars

    for step_idx, dec_ts in enumerate(decision_times):
        avail = [r for r in valid_rows if r["arr_ts"] <= dec_ts]
        avail.sort(key=lambda r: (r["ev_ts"], r["arr_ts"], r["orig_idx"]))
        if len(avail) < 2:
            continue

        current_alts: Dict[str, Decimal] = avail[-1]["alts"]
        new_book = dict(book)
        if expire_bar is not None and step_idx >= expire_bar:
            new_book = {}
            expire_bar = None

        if len(avail) >= win + 2:
            tail = avail[-(win + 2) :]
            btc_rets_win = [
                (tail[j]["btc_px"] - tail[j - 1]["btc_px"]) / tail[j - 1]["btc_px"]
                for j in range(1, len(tail))
            ]
            # Strictly causal lag-1 statistics: sd_btc and beta use ONLY returns strictly BEFORE current bar
            lag_btc = btc_rets_win[:-1]
            r_btc = btc_rets_win[-1]
            _, sd_btc = _decimal_mean_and_std(lag_btc)
            if sd_btc > _ZERO and abs(r_btc) > cfg.c243_k_sigma * sd_btc:
                live_entries: List[Tuple[str, Decimal, Decimal]] = []
                for c in sorted(current_alts.keys()):
                    c_rets_raw: List[Optional[Decimal]] = []
                    for j in range(1, len(tail)):
                        p_prev = tail[j - 1]["alts"].get(c)
                        p_curr = tail[j]["alts"].get(c)
                        if p_prev is not None and p_curr is not None:
                            c_rets_raw.append((p_curr - p_prev) / p_prev)
                        else:
                            c_rets_raw.append(None)
                    lag_alt_raw = c_rets_raw[:-1]
                    cur_alt_window_raw = c_rets_raw[1:]
                    if any(v is None for v in lag_alt_raw) or any(v is None for v in cur_alt_window_raw):
                        continue
                    lag_alt = [v for v in lag_alt_raw if v is not None]
                    cur_alt_w = [v for v in cur_alt_window_raw if v is not None]
                    cov, var_b = _decimal_cov_var(lag_alt, lag_btc)
                    if var_b <= _ZERO:
                        continue
                    beta = cov / var_b
                    _, alt_sd = _decimal_mean_and_std(cur_alt_w)
                    ann_vol = alt_sd * ann_factor
                    if ann_vol <= _ZERO:
                        continue
                    scale = min(cfg.c243_target_vol / ann_vol, cfg.c243_max_weight)
                    r_c = cur_alt_w[-1]
                    gap_c = beta * r_btc - r_c
                    if gap_c != _ZERO:
                        live_entries.append((c, gap_c, scale))

                if live_entries:
                    n_live = Decimal(len(live_entries))
                    new_book = {}
                    for c, gap_c, scale in live_entries:
                        sign_c = _ONE if gap_c > _ZERO else -_ONE
                        new_book[c] = _q_ratio(sign_c * scale / n_live)
                    expire_bar = step_idx + cfg.c243_hold_bars
                else:
                    new_book = {}
                    expire_bar = None

        cycle_id = _cycle_id_from_ts(dec_ts)
        for c in sorted(set(book.keys()) | set(new_book.keys())):
            prev_w = book.get(c, _ZERO)
            next_w = new_book.get(c, _ZERO)
            dw = next_w - prev_w
            if dw == _ZERO or c not in current_alts:
                continue
            notional = _q_usd(abs(dw) * cfg.equity_usd)
            is_reduce = (prev_w != _ZERO) and (
                next_w == _ZERO or (prev_w * next_w > _ZERO and abs(next_w) < abs(prev_w))
            )
            if notional < MIN_ORDER_USD and not is_reduce:
                continue
            if notional <= _ZERO:
                continue
            side = 1 if dw > _ZERO else -1
            ref_mid = _q_px(current_alts[c])
            qty = _q_qty(notional / ref_mid)
            if qty <= _ZERO:
                continue
            order_seq += 1
            orders.append(
                C293Order(
                    order_id=_deterministic_order_id(ARM_C243, cycle_id, c, order_seq),
                    arm=ARM_C243,
                    cycle_id=cycle_id,
                    decision_ts_ms=dec_ts,
                    coin=c,
                    side=side,
                    notional_usd=notional,
                    reference_mid=ref_mid,
                    qty=qty,
                    venue="hyperliquid",
                    hl_only_cost_mutable=True,
                    paired_fixed_taker_venue=None,
                    paired_fixed_taker_cost_bp=_ZERO,
                    is_reduce_only=is_reduce,
                )
            )
        book = new_book

    digest = _sha256_canonical([o.to_dict() for o in orders])
    return C293OrderList(
        arm=ARM_C243,
        orders=tuple(orders),
        bars_processed=len(bars),
        bars_rejected=bars_rejected,
        rejection_counts=rejection_counts,
        hl_only_cost_mutable=True,
        fixed_external_leg_venue=None,
        prefix_sha256=digest,
    )


def _build_c46_orders(
    signal_bars: Sequence[Union[C46SignalBar, Mapping[str, Any]]],
    cfg: C293Config,
) -> C293OrderList:
    """Build frozen C46 HL-leg-only orders with Binance explicitly locked as fixed taker."""
    bars = [_coerce_c46_bar(b) for b in signal_bars]
    rejection_counts: Dict[str, int] = {}
    orders: List[C293Order] = []

    prev_event_ts: Optional[int] = None
    valid_rows: List[Dict[str, Any]] = []
    bars_rejected = 0
    order_seq = 0

    def _rej(reason: str) -> None:
        rejection_counts[reason] = rejection_counts.get(reason, 0) + 1

    for idx, bar in enumerate(bars):
        o_ts, o_err = _try_strict_int(bar.open_ts_ms)
        dur_ms, d_err = _try_strict_int(bar.bar_duration_ms)
        if not o_err and not d_err and o_ts is not None and dur_ms is not None and dur_ms > 0:
            ev_ts_chk = o_ts + dur_ms
            if prev_event_ts is not None and ev_ts_chk < prev_event_ts:
                raise ValueError(
                    f"non-monotonic C46 signal bar timestamp at index {idx}: {ev_ts_chk} < {prev_event_ts}"
                )
            prev_event_ts = ev_ts_chk

        arr_ts, arr_err = _try_strict_int(bar.arrival_ts_ms)
        dec_raw = bar.arrival_ts_ms if bar.decision_ts_ms is None else bar.decision_ts_ms
        dec_ts, dec_err = _try_strict_int(dec_raw)
        skew_ms, sk_err = _try_strict_int(bar.clock_skew_ms)

        if (
            o_err or d_err or arr_err or dec_err or sk_err
            or o_ts is None or dur_ms is None or dur_ms <= 0
            or arr_ts is None or dec_ts is None or skew_ms is None
        ):
            bars_rejected += 1
            _rej("INVALID_TIMESTAMP")
            continue

        ev_ts = o_ts + dur_ms
        if arr_ts < ev_ts:
            bars_rejected += 1
            _rej("ARRIVAL_BEFORE_EVENT")
            continue
        if arr_ts > dec_ts:
            bars_rejected += 1
            _rej("UNARRIVED_DATA")
            continue
        if dec_ts - ev_ts > cfg.max_signal_staleness_ms:
            bars_rejected += 1
            _rej("STALE_SIGNAL_BAR")
            continue
        if abs(skew_ms) > cfg.max_clock_skew_ms:
            bars_rejected += 1
            _rej("CLOCK_SKEW_EXCEEDED")
            continue
        if (
            not _is_valid_funding_interval(bar.hl_funding_interval_h)
            or not _is_valid_funding_interval(bar.binance_funding_interval_h)
        ):
            bars_rejected += 1
            _rej("INVALID_FUNDING_INTERVAL")
            continue

        common_coins = sorted(
            set(bar.hl_funding_rates.keys())
            & set(bar.binance_funding_rates.keys())
            & set(bar.hl_mids.keys())
        )
        valid_coins: Dict[str, Tuple[Decimal, Decimal]] = {}
        bad_coin_err: Optional[str] = None
        for c in common_coins:
            hl_r, e1 = _try_decimal(bar.hl_funding_rates[c])
            bn_r, e2 = _try_decimal(bar.binance_funding_rates[c])
            mid_c, e3 = _try_decimal(bar.hl_mids[c])
            if e1 or e2 or e3 or hl_r is None or bn_r is None or mid_c is None or mid_c <= _ZERO:
                bad_coin_err = e1 or e2 or e3 or "INVALID_C46_FIELD"
                break
            hl_ann = annualize_funding_rate(hl_r, bar.hl_funding_interval_h)
            bn_ann = annualize_funding_rate(bn_r, bar.binance_funding_interval_h)
            valid_coins[str(c)] = (hl_ann - bn_ann, mid_c)

        if bad_coin_err is not None or not valid_coins:
            bars_rejected += 1
            _rej(bad_coin_err or "EMPTY_C46_COINS")
            continue

        valid_rows.append(
            {
                "orig_idx": idx,
                "ev_ts": ev_ts,
                "arr_ts": arr_ts,
                "dec_ts": dec_ts,
                "valid_coins": valid_coins,
            }
        )

    # Strictly evaluate on a monotonic decision clock using ONLY rows with arrival_ts_ms <= decision_ts_ms
    decision_times = sorted({r["dec_ts"] for r in valid_rows})
    open_sides: Dict[str, int] = {}  # coin -> HL side (+1 long HL / short BN, -1 short HL / long BN)
    win = cfg.c46_mean_window_bars

    for dec_ts in decision_times:
        avail = [r for r in valid_rows if r["arr_ts"] <= dec_ts]
        avail.sort(key=lambda r: (r["ev_ts"], r["arr_ts"], r["orig_idx"]))
        trigger_rows = [r for r in avail if r["dec_ts"] == dec_ts]
        active_coins = sorted(set().union(*(r["valid_coins"].keys() for r in trigger_rows)))

        mean_gaps: Dict[str, Decimal] = {}
        latest_mids: Dict[str, Decimal] = {}
        for c in active_coins:
            coin_rows = [r for r in avail if c in r["valid_coins"]]
            if not coin_rows:
                continue
            latest_mids[c] = coin_rows[-1]["valid_coins"][c][1]
            if len(coin_rows) >= win:
                win_rows = coin_rows[-win:]
                mean_gaps[c] = sum((r["valid_coins"][c][0] for r in win_rows), _ZERO) / Decimal(len(win_rows))

        new_sides: Dict[str, int] = dict(open_sides)

        # Exits first (leave if signed gap <= leave_gap_ann or sign flips)
        for c in sorted(list(open_sides.keys())):
            if c not in mean_gaps:
                continue
            mg = mean_gaps[c]
            hl_side = open_sides[c]
            # If hl_side == -1 (short HL / long BN), we earn when hl_ann - bn_ann > 0 -> signed = -hl_side * mg
            signed_carry = Decimal(-hl_side) * mg
            if signed_carry <= cfg.c46_leave_gap_ann:
                del new_sides[c]

        # Entries sorted deterministically by largest absolute annualized gap, capped at c46_max_pairs
        candidates: List[Tuple[Decimal, str, int]] = []
        for c, mg in mean_gaps.items():
            if c in new_sides:
                continue
            if abs(mg) >= cfg.c46_enter_gap_ann:
                # Positive hl_ann - bn_ann -> short HL (-1) to collect HL funding
                hl_side = -1 if mg > _ZERO else 1
                candidates.append((abs(mg), c, hl_side))
        candidates.sort(key=lambda t: (-t[0], t[1]))
        for _, c, hl_side in candidates:
            if len(new_sides) >= cfg.c46_max_pairs:
                break
            new_sides[c] = hl_side

        cycle_id = _cycle_id_from_ts(dec_ts)
        leg_notional = _q_usd(cfg.equity_usd * cfg.c46_weight_per_side)

        for c in sorted(set(open_sides.keys()) | set(new_sides.keys())):
            prev_s = open_sides.get(c, 0)
            next_s = new_sides.get(c, 0)
            if prev_s == next_s or c not in latest_mids:
                continue
            ref_mid = _q_px(latest_mids[c])
            delta_s = next_s - prev_s
            side = 1 if delta_s > 0 else -1
            mult = Decimal(abs(delta_s))  # 1 for enter/exit, 2 for flip
            notional = _q_usd(leg_notional * mult)
            is_reduce = prev_s != 0 and next_s == 0
            if notional < MIN_ORDER_USD and not is_reduce:
                continue
            qty = _q_qty(notional / ref_mid)
            if qty <= _ZERO:
                continue
            order_seq += 1
            orders.append(
                C293Order(
                    order_id=_deterministic_order_id(ARM_C46, cycle_id, c, order_seq),
                    arm=ARM_C46,
                    cycle_id=cycle_id,
                    decision_ts_ms=dec_ts,
                    coin=c,
                    side=side,
                    notional_usd=notional,
                    reference_mid=ref_mid,
                    qty=qty,
                    venue="hyperliquid",
                    hl_only_cost_mutable=True,
                    paired_fixed_taker_venue="binance_usdm",
                    paired_fixed_taker_cost_bp=_q_bp(cfg.c46_binance_fixed_taker_cost_bp),
                    is_reduce_only=is_reduce,
                )
            )
        open_sides = new_sides

    digest = _sha256_canonical([o.to_dict() for o in orders])
    return C293OrderList(
        arm=ARM_C46,
        orders=tuple(orders),
        bars_processed=len(bars),
        bars_rejected=bars_rejected,
        rejection_counts=rejection_counts,
        hl_only_cost_mutable=True,
        fixed_external_leg_venue="binance_usdm",
        prefix_sha256=digest,
    )


def _validate_tape_event(ev: TapeQuoteEvent, cfg: C293Config) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    ev_ts, e1 = _try_strict_int(ev.event_ts_ms)
    arr_ts, e2 = _try_strict_int(ev.arrival_ts_ms)
    skew, e3 = _try_strict_int(ev.clock_skew_ms)
    if e1 or e2 or e3 or ev_ts is None or arr_ts is None or skew is None:
        return None, e1 or e2 or e3 or "INVALID_TIMESTAMP"
    if arr_ts < ev_ts:
        return None, "ARRIVAL_BEFORE_EVENT"
    if abs(skew) > cfg.max_clock_skew_ms:
        return None, "CLOCK_SKEW_EXCEEDED"

    bid, eb = _try_decimal(ev.bid)
    ask, ea = _try_decimal(ev.ask)
    bid_sz, ebs = _try_decimal(ev.bid_sz)
    ask_sz, eas = _try_decimal(ev.ask_sz)
    tr_sz, ets = _try_decimal(ev.trade_sz)
    if eb or ea or ebs or eas or ets or bid is None or ask is None or bid_sz is None or ask_sz is None or tr_sz is None:
        return None, eb or ea or ebs or eas or ets or "NAN_OR_INF"
    if bid <= _ZERO or ask <= bid or bid_sz < _ZERO or ask_sz < _ZERO or tr_sz < _ZERO:
        return None, "INVALID_BOOK"

    tr_px: Optional[Decimal] = None
    if ev.trade_px is not None:
        tr_px, etp = _try_decimal(ev.trade_px)
        if etp or tr_px is None or tr_px <= _ZERO:
            return None, etp or "INVALID_TRADE_PX"

    def _parse_levels(raw_levels: Sequence[Tuple[Any, Any]]) -> Tuple[Optional[Tuple[Tuple[Decimal, Decimal], ...]], Optional[str]]:
        out: List[Tuple[Decimal, Decimal]] = []
        for px_raw, sz_raw in raw_levels:
            p, pe = _try_decimal(px_raw)
            s, se = _try_decimal(sz_raw)
            if pe or se or p is None or s is None or p <= _ZERO or s < _ZERO:
                return None, pe or se or "INVALID_L2_LEVEL"
            out.append((p, s))
        return tuple(out), None

    l2_asks, e_la = _parse_levels(ev.l2_asks)
    l2_bids, e_lb = _parse_levels(ev.l2_bids)
    if e_la or e_lb or l2_asks is None or l2_bids is None:
        return None, e_la or e_lb or "INVALID_L2_LEVEL"

    return {
        "coin": str(ev.coin),
        "event_ts_ms": ev_ts,
        "arrival_ts_ms": arr_ts,
        "bid": bid,
        "ask": ask,
        "mid": (bid + ask) / _TWO,
        "bid_sz": bid_sz,
        "ask_sz": ask_sz,
        "trade_px": tr_px,
        "trade_sz": tr_sz,
        "trade_aggressor": str(ev.trade_aggressor).strip().upper(),
        "l2_asks": l2_asks,
        "l2_bids": l2_bids,
    }, None


def _walk_l2_or_touch(
    side: int,
    qty: Decimal,
    ev: Mapping[str, Any],
    taker_slip_bp: Decimal,
) -> Tuple[Decimal, Decimal, Decimal]:
    """Depth-bounded taker walk returning exact `(filled_qty, vwap_price, unfilled_qty)`.

    Strictly bounded by displayed book depth (L2 levels when provided, else
    displayed opposing touch size `ask_sz`/`bid_sz`) quantized DOWN (`ROUND_DOWN`)
    to supported lot precision (`_Q_QTY`). ZERO synthetic overflow liquidity is
    ever invented beyond the recorded book.
    """
    if qty <= _ZERO:
        return _ZERO, _ZERO, _ZERO

    req_qty = _q_qty_down(qty)
    if req_qty <= _ZERO:
        return _ZERO, _ZERO, _normalize_zero(qty)

    levels: Tuple[Tuple[Decimal, Decimal], ...] = ev["l2_asks"] if side > 0 else ev["l2_bids"]
    if levels:
        ordered = sorted(levels, key=lambda lv: lv[0], reverse=(side < 0))
        left = req_qty
        filled = _ZERO
        cost = _ZERO
        for px, sz in ordered:
            if sz <= _ZERO:
                continue
            take = _q_qty_down(min(left, sz))
            if take <= _ZERO:
                continue
            filled = _normalize_zero(filled + take)
            cost += take * px
            left = _normalize_zero(left - take)
            if left <= _ZERO:
                break
        filled_q = _q_qty_down(filled)
        unfilled_q = _normalize_zero(max(qty - filled_q, _ZERO))
        vwap_px = _q_px(cost / filled_q) if filled_q > _ZERO else _ZERO
        return filled_q, vwap_px, unfilled_q

    opp_sz: Decimal = ev["ask_sz"] if side > 0 else ev["bid_sz"]
    filled_q = _q_qty_down(min(req_qty, max(opp_sz, _ZERO)))
    unfilled_q = _normalize_zero(max(qty - filled_q, _ZERO))
    if filled_q <= _ZERO:
        return _ZERO, _ZERO, _normalize_zero(qty)
    exec_px = _executable_taker_px(side, ev["bid"], ev["ask"], taker_slip_bp)
    return filled_q, exec_px, unfilled_q


def _is_opposing_aggressor(side: int, aggressor: str) -> bool:
    if side > 0:
        # Resting buy is hit by aggressive sellers ("A" in HL tape, or "S"/"SELL")
        return aggressor in ("A", "S", "SELL")
    # Resting sell is lifted by aggressive buyers ("B" in HL tape, or "BUY")
    return aggressor in ("B", "BUY")


def _price_single_c293_order(
    order: C293Order,
    coin_events: Sequence[Mapping[str, Any]],
    arrival_times: Sequence[int],
    policy: str,
    cfg: C293Config,
) -> C293PricedOrder:
    """Strictly causal single-order execution simulation under one C293 policy."""
    fixed_ext_bp = _q_bp(order.paired_fixed_taker_cost_bp)
    qty = order.qty

    def _reject(
        reason: str,
        *,
        ioc_cancelled: bool = False,
        arrival_mid: Decimal = _ZERO,
    ) -> C293PricedOrder:
        return C293PricedOrder(
            order_id=order.order_id,
            arm=order.arm,
            cycle_id=order.cycle_id,
            coin=order.coin,
            side=order.side,
            policy=policy,
            on_tape=False,
            rejection_reason=reason,
            notional_usd=order.notional_usd,
            arrival_mid=_q_px(arrival_mid) if arrival_mid > _ZERO else _ZERO,
            avg_exec_px=_ZERO,
            hl_price_is_bp=_ZERO,
            hl_fee_bp=_ZERO,
            hl_total_cost_bp=_ZERO,
            fixed_external_leg_cost_bp=fixed_ext_bp,
            combined_two_leg_cost_bp=fixed_ext_bp,
            passive_share=_ZERO,
            full_passive=False,
            aborted_adverse_drift=False,
            timed_out=False,
            reprices=0,
            wait_ms=0,
            requested_qty=qty,
            filled_qty=_ZERO,
            unfilled_qty=qty,
            fill_ratio=_ZERO,
            filled_notional_usd=_ZERO,
            unfilled_notional_usd=order.notional_usd,
            ioc_cancelled=ioc_cancelled,
        )

    if order.notional_usd < MIN_ORDER_USD and not order.is_reduce_only:
        return _reject("BELOW_MIN_NOTIONAL")
    if not coin_events:
        return _reject("MISSING_COIN_TAPE")

    t0 = order.decision_ts_ms
    # Latest tape event causally arrived at or before t0
    pos0 = bisect.bisect_right(arrival_times, t0) - 1
    if pos0 < 0:
        return _reject("UNARRIVED_OR_MISSING_QUOTE")
    ev0 = coin_events[pos0]
    if t0 - ev0["event_ts_ms"] > cfg.max_bbo_age_ms:
        return _reject("STALE_QUOTE")

    m0: Decimal = ev0["mid"]
    side = order.side

    def _finish(
        parts: Sequence[Tuple[Decimal, Decimal, Decimal]],
        passive_qty: Decimal,
        aborted: bool,
        timed_out: bool,
        reprices: int,
        last_fill_ts: int,
        ioc_cancelled: bool,
        pricing_end_ts_ms: int,
    ) -> C293PricedOrder:
        filled_q = _q_qty_down(sum((q for q, _, _ in parts), _ZERO))
        unfilled_q = _normalize_zero(max(qty - filled_q, _ZERO))
        is_ioc_cancel = bool(ioc_cancelled or unfilled_q > _ZERO)
        if filled_q <= _ZERO:
            return _reject(
                "iocCancelRejected" if is_ioc_cancel else "ZERO_FILL",
                ioc_cancelled=is_ioc_cancel,
                arrival_mid=m0,
            )
        avg_px = _q_px(sum((q * p for q, p, _ in parts), _ZERO) / filled_q)
        avg_fee = _q_bp(sum((q * f for q, _, f in parts), _ZERO) / filled_q)
        price_is = _q_bp(Decimal(side) * ((avg_px - m0) / m0) * _BP_DIV)
        hl_tot = _q_bp(price_is + avg_fee)
        comb = _q_bp(hl_tot + fixed_ext_bp)
        p_share = _q_ratio(passive_qty / filled_q)
        fill_ratio = _q_ratio(filled_q / qty) if qty > _ZERO else _ZERO
        filled_ntl = _q_usd(order.notional_usd * (filled_q / qty)) if qty > _ZERO else _ZERO
        unfilled_ntl = _q_usd(max(order.notional_usd - filled_ntl, _ZERO))
        return C293PricedOrder(
            order_id=order.order_id,
            arm=order.arm,
            cycle_id=order.cycle_id,
            coin=order.coin,
            side=side,
            policy=policy,
            on_tape=True,
            rejection_reason="iocCancelRejected" if is_ioc_cancel else None,
            notional_usd=order.notional_usd,
            arrival_mid=_q_px(m0),
            avg_exec_px=avg_px,
            hl_price_is_bp=price_is,
            hl_fee_bp=avg_fee,
            hl_total_cost_bp=hl_tot,
            fixed_external_leg_cost_bp=fixed_ext_bp,
            combined_two_leg_cost_bp=comb,
            passive_share=p_share,
            full_passive=(unfilled_q == _ZERO and passive_qty >= qty),
            aborted_adverse_drift=aborted,
            timed_out=timed_out,
            reprices=reprices,
            wait_ms=max(0, last_fill_ts - t0),
            requested_qty=qty,
            filled_qty=filled_q,
            unfilled_qty=unfilled_q,
            fill_ratio=fill_ratio,
            filled_notional_usd=filled_ntl,
            unfilled_notional_usd=unfilled_ntl,
            ioc_cancelled=is_ioc_cancel,
            pricing_end_ts_ms=max(t0, pricing_end_ts_ms),
        )

    # Policy 1: IMMEDIATE_IOC (control, strictly bounded by displayed depth)
    if policy == POLICY_IMMEDIATE_IOC:
        filled_q, px, unfilled_q = _walk_l2_or_touch(side, qty, ev0, cfg.hl_taker_slip_bp)
        ioc_parts = [(filled_q, px, cfg.hl_taker_fee_bp)] if filled_q > _ZERO else []
        return _finish(ioc_parts, _ZERO, False, False, 0, t0, unfilled_q > _ZERO, t0)

    # Policy 2 & 3 initial placement (strictly causal on ev0 ONLY)
    tick = hl_tick_decimal(m0)
    touch_sz = ev0["bid_sz"] if side > 0 else ev0["ask_sz"]

    if policy == POLICY_QUEUE_SELECTIVE_MAKER:
        spread = ev0["ask"] - ev0["bid"]
        if spread > _TWO * tick:
            # Post 1 tick inside spread (strictly post-only, zero queue ahead)
            p_lim = _q_px(ev0["bid"] + tick) if side > 0 else _q_px(ev0["ask"] - tick)
            # Safety guard: rounded inside price must NEVER cross opposing touch
            if (side > 0 and p_lim >= ev0["ask"]) or (side < 0 and p_lim <= ev0["bid"]):
                p_lim = _q_px(ev0["bid"] if side > 0 else ev0["ask"])
                queue_ahead = _q_qty(cfg.queue_frac * touch_sz)
            else:
                queue_ahead = _ZERO
        elif touch_sz <= cfg.selective_max_queue_multiple * qty:
            p_lim = _q_px(ev0["bid"] if side > 0 else ev0["ask"])
            queue_ahead = _q_qty(cfg.queue_frac * touch_sz)
        else:
            # Queue-selective gate: deep queue on tight spread -> cross immediately (depth-bounded IOC)
            filled_q, px, unfilled_q = _walk_l2_or_touch(side, qty, ev0, cfg.hl_taker_slip_bp)
            ioc_parts = [(filled_q, px, cfg.hl_taker_fee_bp)] if filled_q > _ZERO else []
            return _finish(ioc_parts, _ZERO, False, False, 0, t0, unfilled_q > _ZERO, t0)
    else:
        # PASSIVE_BOUNDED_FALLBACK: post-only at touch, back of displayed queue
        p_lim = _q_px(ev0["bid"] if side > 0 else ev0["ask"])
        queue_ahead = _q_qty(cfg.queue_frac * touch_sz)

    # Exchange-effective timestamp of active passive quote (strictly > for conservative queue priority)
    quote_effective_ts_ms = t0
    deadline_ms = t0 + cfg.passive_timeout_ms
    next_requote_ms = t0 + cfg.requote_ms
    remaining = qty
    passive_filled = _ZERO
    parts: List[Tuple[Decimal, Decimal, Decimal]] = []
    reprices = 0
    aborted = False
    timed_out = False
    ioc_cancelled = False
    last_fill_ts = t0
    pricing_end_ts = t0
    last_ev = ev0

    # Iterate strictly causal tape events observed in (t0, deadline_ms]
    end_pos = bisect.bisect_right(arrival_times, deadline_ms)
    for k in range(pos0 + 1, end_pos):
        ev = coin_events[k]
        ts = ev["arrival_ts_ms"]
        if ev["event_ts_ms"] >= last_ev["event_ts_ms"]:
            last_ev = ev
        if remaining <= _ZERO:
            break

        # 1. Conservative fill matching on opposing trade print executed STRICTLY AFTER quote placement/reprice
        tr_px: Optional[Decimal] = ev["trade_px"]
        tr_sz: Decimal = ev["trade_sz"]
        if (
            tr_px is not None
            and tr_sz > _ZERO
            and ev["event_ts_ms"] > quote_effective_ts_ms
            and _is_opposing_aggressor(side, ev["trade_aggressor"])
        ):
            # Buy resting at p_lim: opposing sells with tr_px <= p_lim can fill
            # Sell resting at p_lim: opposing buys with tr_px >= p_lim can fill
            if (side > 0 and tr_px < p_lim) or (side < 0 and tr_px > p_lim):
                # Strictly through our limit price -> queue cleared, size-limited fill (ROUND_DOWN)
                queue_ahead = _ZERO
                take = _q_qty_down(min(remaining, tr_sz))
                if take > _ZERO:
                    parts.append((take, p_lim, cfg.hl_maker_fee_bp))
                    remaining = _normalize_zero(max(remaining - take, _ZERO))
                    passive_filled = _normalize_zero(passive_filled + take)
                    last_fill_ts = ts
            elif tr_px == p_lim:
                # At our limit price -> drain queue ahead first (no cancellation credit)
                eat = min(queue_ahead, tr_sz)
                queue_ahead = _q_qty(max(queue_ahead - eat, _ZERO))
                avail = _q_qty_down(max(tr_sz - eat, _ZERO))
                if avail > _ZERO:
                    take = _q_qty_down(min(remaining, avail))
                    if take > _ZERO:
                        parts.append((take, p_lim, cfg.hl_maker_fee_bp))
                        remaining = _normalize_zero(max(remaining - take, _ZERO))
                        passive_filled = _normalize_zero(passive_filled + take)
                        last_fill_ts = ts

        if remaining <= _ZERO:
            pricing_end_ts = last_fill_ts
            break

        # 2. Hard arrival-anchored adverse-drift abort (cuts short-gamma runaway tail, depth-bounded IOC)
        mid_now: Decimal = last_ev["mid"]
        drift_from_arrival_bp = Decimal(side) * ((mid_now - m0) / m0) * _BP_DIV
        if drift_from_arrival_bp >= cfg.abort_drift_bp:
            filled_q, px_abort, unfilled_q = _walk_l2_or_touch(side, remaining, last_ev, cfg.hl_taker_slip_bp)
            if filled_q > _ZERO:
                parts.append((filled_q, px_abort, cfg.hl_taker_fee_bp))
                last_fill_ts = ts
            remaining = unfilled_q
            if unfilled_q > _ZERO:
                ioc_cancelled = True
            aborted = True
            pricing_end_ts = ts
            break

        # 3. Bounded passive step-up on requote cadence
        if ts >= next_requote_ms and reprices < cfg.max_reprices:
            next_requote_ms = ts + cfg.requote_ms
            drift_from_lim_bp = Decimal(side) * ((mid_now - p_lim) / p_lim) * _BP_DIV
            if drift_from_lim_bp > cfg.reprice_drift_bp:
                tick_now = hl_tick_decimal(mid_now)
                if policy == POLICY_QUEUE_SELECTIVE_MAKER and (last_ev["ask"] - last_ev["bid"]) > _TWO * tick_now:
                    cand = _q_px(last_ev["bid"] + tick_now) if side > 0 else _q_px(last_ev["ask"] - tick_now)
                    if (side > 0 and cand < last_ev["ask"]) or (side < 0 and cand > last_ev["bid"]):
                        if cand != p_lim:
                            p_lim = cand
                            queue_ahead = _ZERO
                            reprices += 1
                            quote_effective_ts_ms = ts
                    else:
                        want = _q_px(last_ev["bid"] if side > 0 else last_ev["ask"])
                        if want != p_lim:
                            p_lim = want
                            queue_ahead = _q_qty(cfg.queue_frac * (last_ev["bid_sz"] if side > 0 else last_ev["ask_sz"]))
                            reprices += 1
                            quote_effective_ts_ms = ts
                else:
                    want = _q_px(last_ev["bid"] if side > 0 else last_ev["ask"])
                    if want != p_lim:
                        p_lim = want
                        queue_ahead = _q_qty(cfg.queue_frac * (last_ev["bid_sz"] if side > 0 else last_ev["ask_sz"]))
                        reprices += 1
                        quote_effective_ts_ms = ts

    # 4. Bounded timeout mandatory taker fallback sweep (strictly depth-bounded IOC)
    if remaining > _ZERO and not aborted:
        timed_out = True
        pricing_end_ts = deadline_ms
        if deadline_ms - last_ev["event_ts_ms"] > cfg.max_bbo_age_ms:
            if not parts:
                return _reject("STALE_DEADLINE_QUOTE", arrival_mid=m0)
            ioc_cancelled = True
        else:
            filled_q, px_fb, unfilled_q = _walk_l2_or_touch(side, remaining, last_ev, cfg.hl_taker_slip_bp)
            if filled_q > _ZERO:
                parts.append((filled_q, px_fb, cfg.hl_taker_fee_bp))
                last_fill_ts = deadline_ms
            remaining = unfilled_q
            if unfilled_q > _ZERO:
                ioc_cancelled = True

    return _finish(
        parts,
        passive_filled,
        aborted,
        timed_out,
        reprices,
        last_fill_ts,
        ioc_cancelled,
        pricing_end_ts,
    )


def _circular_block_bootstrap_p05(
    series: Sequence[Decimal],
    n_resamples: int,
    seed: int,
) -> Decimal:
    """Deterministic circular block bootstrap 5th-percentile lower bound on cycle savings."""
    n = len(series)
    if n == 0:
        return _ZERO
    if n == 1:
        return _q_bp(series[0])
    block_len = max(1, min(5, n // 6))
    rng = random.Random(seed)
    n_blocks = (n + block_len - 1) // block_len
    means: List[Decimal] = []
    n_dec = Decimal(n)
    for _ in range(n_resamples):
        total = _ZERO
        count = 0
        for _b in range(n_blocks):
            start = rng.randrange(n)
            for offset in range(block_len):
                if count >= n:
                    break
                total += series[(start + offset) % n]
                count += 1
        means.append(total / n_dec)
    means.sort()
    p05_idx = max(0, int(math.floor(0.05 * (len(means) - 1))))
    return _q_bp(means[p05_idx])


def evaluate_c293_execution_policies(
    order_list: Union[C293OrderList, Sequence[C293Order]],
    quote_tape: Union[Sequence[Union[TapeQuoteEvent, Mapping[str, Any]]], Mapping[str, Sequence[Union[TapeQuoteEvent, Mapping[str, Any]]]]],
    *,
    arm: Optional[str] = None,
    config: Optional[C293Config] = None,
    control_saved_bp: Optional[Union[Decimal, float, int, str]] = None,
    live: bool = False,
) -> C293EvaluationResult:
    """Price all 3 C293 policies on identical frozen orders and test the C293 acceptance bar.

    Policies priced on identical orders:
      1. `IMMEDIATE_IOC` (control)
      2. `PASSIVE_BOUNDED_FALLBACK` (challenger 1)
      3. `QUEUE_SELECTIVE_MAKER` (challenger 2)

    Enforces:
      - Fail-closed `PermissionError` on `live=True`.
      - Strict `C46` single-leg cost constraint (`binance_leg_saving_bp == 0`).
      - Minimum `56` distinct tape days AND `30` decision cycles gate
        (explicitly emits `INSUFFICIENT_SAMPLE` below either threshold).
      - Conservative lower-bound savings = `min(mean - 2*SE, block_bootstrap_p05)`
        tested against full historical cost deficit (`PASS_DEFICIT_COVERED` vs
        `FAIL_DEFICIT_UNCOVERED`).
    """
    _require_paper_shadow(live)
    cfg = config or C293Config()

    if isinstance(order_list, C293OrderList):
        orders = list(order_list.orders)
        resolved_arm = arm or order_list.arm
    else:
        orders = list(order_list)
        if arm is not None:
            resolved_arm = arm
        elif orders:
            resolved_arm = orders[0].arm
        else:
            resolved_arm = ARM_C243

    if resolved_arm not in VALID_C293_ARMS:
        raise ValueError(f"arm must be one of {VALID_C293_ARMS}, got {resolved_arm!r}")

    ctrl_bp: Optional[Decimal] = None
    if control_saved_bp is not None:
        ctrl_bp = _q_bp(_to_decimal(control_saved_bp, "control_saved_bp"))

    # Flatten & validate quote tape per coin (enforcing monotonic event_ts_ms per coin)
    raw_events: List[TapeQuoteEvent] = []
    if isinstance(quote_tape, Mapping):
        for coin_key in sorted(quote_tape.keys()):
            for item in quote_tape[coin_key]:
                raw_events.append(_coerce_tape_event(item))
    else:
        for item in quote_tape:
            raw_events.append(_coerce_tape_event(item))

    rejection_counts: Dict[str, int] = {}

    def _rec_rej(reason: str) -> None:
        rejection_counts[reason] = rejection_counts.get(reason, 0) + 1

    per_coin_events: Dict[str, List[Dict[str, Any]]] = {}
    prev_ts_by_coin: Dict[str, int] = {}
    distinct_utc_days: set[int] = set()
    min_tape_ts: Optional[int] = None
    max_tape_ts: Optional[int] = None

    for idx, ev in enumerate(raw_events):
        ev_ts_chk, t_err = _try_strict_int(ev.event_ts_ms)
        coin_key = str(ev.coin)
        if not t_err and ev_ts_chk is not None:
            if coin_key in prev_ts_by_coin and ev_ts_chk < prev_ts_by_coin[coin_key]:
                raise ValueError(
                    f"non-monotonic quote_tape event_ts_ms for {coin_key} at index {idx}: "
                    f"{ev_ts_chk} < {prev_ts_by_coin[coin_key]}"
                )
            prev_ts_by_coin[coin_key] = ev_ts_chk

        parsed, rej = _validate_tape_event(ev, cfg)
        if rej is not None or parsed is None:
            _rec_rej(f"TAPE_{rej or 'INVALID'}")
            continue

        per_coin_events.setdefault(parsed["coin"], []).append(parsed)
        distinct_utc_days.add(parsed["event_ts_ms"] // MS_PER_DAY)
        if min_tape_ts is None or parsed["event_ts_ms"] < min_tape_ts:
            min_tape_ts = parsed["event_ts_ms"]
        if max_tape_ts is None or parsed["event_ts_ms"] > max_tape_ts:
            max_tape_ts = parsed["event_ts_ms"]

    # Sort per-coin events stably by arrival_ts_ms for causal binary search
    per_coin_arrivals: Dict[str, List[int]] = {}
    for coin_key, evs in per_coin_events.items():
        evs.sort(key=lambda e: (e["arrival_ts_ms"], e["event_ts_ms"]))
        per_coin_arrivals[coin_key] = [e["arrival_ts_ms"] for e in evs]

    raw_tape_days_count = len(distinct_utc_days)

    # Price every order across all 3 registered policies
    priced_by_order: Dict[str, Dict[str, C293PricedOrder]] = {}
    all_priced: List[C293PricedOrder] = []
    order_decision_ts: Dict[str, int] = {}

    for order in orders:
        if order.arm != resolved_arm:
            raise ValueError(f"mixed arms in order_list: expected {resolved_arm}, got {order.arm}")
        order_decision_ts[order.order_id] = order.decision_ts_ms
        evs = per_coin_events.get(order.coin, [])
        arrs = per_coin_arrivals.get(order.coin, [])
        per_pol: Dict[str, C293PricedOrder] = {}
        for pol in C293_POLICIES:
            pr = _price_single_c293_order(order, evs, arrs, pol, cfg)
            per_pol[pol] = pr
            all_priced.append(pr)
            if pr.rejection_reason:
                _rec_rej(f"ORDER_{pr.rejection_reason}")
        priced_by_order[order.order_id] = per_pol

    # Common-set filter: only orders cleanly priced across ALL 3 policies (maker_46_243.py:saving)
    common_orders = [
        o
        for o in orders
        if all(priced_by_order[o.order_id][pol].on_tape for pol in C293_POLICIES)
    ]
    common_order_ids = [o.order_id for o in common_orders]
    rejected_orders_count = len(orders) - len(common_order_ids)

    # Fix #22: Compute cohort tape coverage STRICTLY PER POLICY over the UNION of that
    # policy's own actual per-order pricing windows `[t0 - max_bbo_age_ms, pricing_end_ts_ms]`
    # so no policy can ever borrow later tape days from another policy!
    policy_cohort_utc_days: Dict[str, set[int]] = {pol: set() for pol in C293_POLICIES}
    policy_min_cohort_ts: Dict[str, Optional[int]] = {pol: None for pol in C293_POLICIES}
    policy_max_cohort_ts: Dict[str, Optional[int]] = {pol: None for pol in C293_POLICIES}
    if common_orders:
        for ord_item in common_orders:
            evs_c = per_coin_events.get(ord_item.coin, ())
            arrs_c = per_coin_arrivals.get(ord_item.coin, ())
            if not evs_c:
                continue
            t0 = ord_item.decision_ts_ms
            win_lo = t0 - cfg.max_bbo_age_ms
            pos0 = bisect.bisect_right(arrs_c, t0) - 1
            start_idx = max(0, pos0)
            for pol in C293_POLICIES:
                pol_end_ts = priced_by_order[ord_item.order_id][pol].pricing_end_ts_ms
                win_hi = min(t0 + cfg.passive_timeout_ms, max(t0, pol_end_ts))
                end_pos = bisect.bisect_right(arrs_c, win_hi)
                days_set = policy_cohort_utc_days[pol]
                for k in range(start_idx, end_pos):
                    ev = evs_c[k]
                    ev_t = ev["event_ts_ms"]
                    arr_t = ev["arrival_ts_ms"]
                    if win_lo <= ev_t <= win_hi and arr_t <= win_hi:
                        covered_ts = t0 if ev_t < t0 else ev_t
                        days_set.add(covered_ts // MS_PER_DAY)
                        cur_min = policy_min_cohort_ts[pol]
                        cur_max = policy_max_cohort_ts[pol]
                        if cur_min is None or ev_t < cur_min:
                            policy_min_cohort_ts[pol] = ev_t
                        if cur_max is None or ev_t > cur_max:
                            policy_max_cohort_ts[pol] = ev_t

    policy_cohort_days_count: Dict[str, int] = {
        pol: len(policy_cohort_utc_days[pol]) for pol in C293_POLICIES
    }

    # Group common orders by decision cycle (ordered deterministically by earliest decision_ts_ms, then cycle_id)
    cycles_map: Dict[str, List[str]] = {}
    cycle_first_ts: Dict[str, int] = {}
    for oid in common_order_ids:
        cid = priced_by_order[oid][POLICY_IMMEDIATE_IOC].cycle_id
        cycles_map.setdefault(cid, []).append(oid)
        dts = order_decision_ts[oid]
        if cid not in cycle_first_ts or dts < cycle_first_ts[cid]:
            cycle_first_ts[cid] = dts

    ordered_cycles = sorted(cycles_map.keys(), key=lambda c: (cycle_first_ts[c], c))
    n_cycles = len(ordered_cycles)

    if resolved_arm == ARM_C46:
        hist_deficit_pct = _q_bp(cfg.c46_historical_deficit_pct)
        ann_hl_turnover = _q_bp(cfg.c46_annual_hl_turnover_x)
        fixed_ext_venue: Optional[str] = "binance_usdm"
    else:
        hist_deficit_pct = _q_bp(cfg.c243_historical_deficit_pct)
        ann_hl_turnover = _q_bp(cfg.c243_annual_hl_turnover_x)
        fixed_ext_venue = None

    denom_ann = _PCT_PER_BP * ann_hl_turnover
    req_deficit_bp = _q_bp(hist_deficit_pct / denom_ann) if denom_ann > _ZERO else _ZERO

    ioc_all_records = [priced_by_order[o.order_id][POLICY_IMMEDIATE_IOC] for o in orders]
    ioc_total_unfilled_ntl = _q_usd(sum((r.unfilled_notional_usd for r in ioc_all_records), _ZERO))

    policy_metrics: Dict[str, C293PolicyMetrics] = {}
    for pol_idx, pol in enumerate(C293_POLICIES):
        all_pol_records = [priced_by_order[o.order_id][pol] for o in orders]
        tot_req_q = _q_qty(sum((r.requested_qty for r in all_pol_records), _ZERO))
        tot_fill_q = _q_qty(sum((r.filled_qty for r in all_pol_records), _ZERO))
        tot_unfill_q = _q_qty(sum((r.unfilled_qty for r in all_pol_records), _ZERO))
        tot_unfill_ntl = _q_usd(sum((r.unfilled_notional_usd for r in all_pol_records), _ZERO))
        ioc_cancels = sum(1 for r in all_pol_records if r.ioc_cancelled)
        mean_fill_ratio = (
            _q_ratio(sum((r.fill_ratio for r in all_pol_records), _ZERO) / Decimal(len(all_pol_records)))
            if all_pol_records
            else _ZERO
        )

        pol_records = [priced_by_order[oid][pol] for oid in common_order_ids]
        n_ord = len(pol_records)
        if n_ord == 0:
            policy_metrics[pol] = C293PolicyMetrics(
                policy=pol,
                orders_priced=0,
                decision_cycles=0,
                mean_hl_cost_bp=_ZERO,
                mean_fixed_external_cost_bp=_ZERO,
                mean_combined_cost_bp=_ZERO,
                mean_passive_share=_ZERO,
                full_passive_rate=_ZERO,
                adverse_abort_rate=_ZERO,
                mean_saved_vs_ioc_bp=_ZERO,
                binance_leg_saving_bp=_ZERO,
                se_saved_bp=_ZERO,
                analytic_lower_bound_bp=_ZERO,
                block_bootstrap_lower_bound_bp=_ZERO,
                conservative_lower_bound_bp=_ZERO,
                annual_saving_mean_pct=_ZERO,
                annual_saving_lower_bound_pct=_ZERO,
                required_deficit_bp=req_deficit_bp,
                historical_deficit_pct=hist_deficit_pct,
                deficit_covered=False,
                total_requested_qty=tot_req_q,
                total_filled_qty=tot_fill_q,
                total_unfilled_qty=tot_unfill_q,
                total_unfilled_notional_usd=tot_unfill_ntl,
                mean_fill_ratio=mean_fill_ratio,
                ioc_cancelled_orders=ioc_cancels,
            )
            continue

        n_ord_dec = Decimal(n_ord)
        mean_hl = _q_bp(sum((r.hl_total_cost_bp for r in pol_records), _ZERO) / n_ord_dec)
        mean_ext = _q_bp(sum((r.fixed_external_leg_cost_bp for r in pol_records), _ZERO) / n_ord_dec)
        mean_comb = _q_bp(sum((r.combined_two_leg_cost_bp for r in pol_records), _ZERO) / n_ord_dec)
        mean_pas = _q_ratio(sum((r.passive_share for r in pol_records), _ZERO) / n_ord_dec)
        fp_rate = _q_ratio(Decimal(sum(1 for r in pol_records if r.full_passive)) / n_ord_dec)
        ab_rate = _q_ratio(Decimal(sum(1 for r in pol_records if r.aborted_adverse_drift)) / n_ord_dec)

        # Per-cycle executed-notional-weighted savings vs IMMEDIATE_IOC (ONLY HL leg moves; Binance saving == 0)
        cycle_savings: List[Decimal] = []
        binance_saving_diffs: List[Decimal] = []
        for cid in ordered_cycles:
            oids = cycles_map[cid]
            num = _ZERO
            den = _ZERO
            for oid in oids:
                ioc_rec = priced_by_order[oid][POLICY_IMMEDIATE_IOC]
                pol_rec = priced_by_order[oid][pol]
                # Combined saving == HL saving because fixed external leg is strictly identical across policies!
                diff_combined = ioc_rec.combined_two_leg_cost_bp - pol_rec.combined_two_leg_cost_bp
                diff_bn = ioc_rec.fixed_external_leg_cost_bp - pol_rec.fixed_external_leg_cost_bp
                binance_saving_diffs.append(diff_bn)
                exec_weight = min(ioc_rec.filled_notional_usd, pol_rec.filled_notional_usd)
                num += exec_weight * diff_combined
                den += exec_weight
            if den > _ZERO:
                cycle_savings.append(num / den)

        bn_sav = _q_bp(
            sum(binance_saving_diffs, _ZERO) / Decimal(len(binance_saving_diffs))
            if binance_saving_diffs
            else _ZERO
        )

        if pol == POLICY_IMMEDIATE_IOC or not cycle_savings:
            mean_sav = _ZERO
            se_sav = _ZERO
            lb_analytic = _ZERO
            lb_boot = _ZERO
            lb_cons = _ZERO
        else:
            raw_mean, raw_sd = _decimal_mean_and_std(cycle_savings)
            mean_sav = _q_bp(raw_mean)
            se_sav = _q_bp(raw_sd / Decimal(len(cycle_savings)).sqrt()) if len(cycle_savings) > 1 else _ZERO
            lb_analytic = _q_bp(raw_mean - _TWO * (raw_sd / Decimal(len(cycle_savings)).sqrt())) if len(cycle_savings) > 1 else mean_sav
            lb_boot = _circular_block_bootstrap_p05(
                cycle_savings,
                n_resamples=cfg.bootstrap_resamples,
                seed=cfg.bootstrap_seed + pol_idx * 97,
            )
            lb_cons = min(lb_analytic, lb_boot)

        ann_mean_pct = _q_bp(mean_sav * denom_ann)
        ann_lb_pct = _q_bp(lb_cons * denom_ann)
        beats_ctrl = True if ctrl_bp is None else (mean_sav > ctrl_bp)
        pol_cov_days = policy_cohort_days_count[pol]
        covered = (
            pol != POLICY_IMMEDIATE_IOC
            and n_cycles >= cfg.min_decision_cycles
            and pol_cov_days >= cfg.min_tape_days
            and tot_unfill_ntl <= ioc_total_unfilled_ntl
            and ann_lb_pct >= hist_deficit_pct
            and lb_cons >= req_deficit_bp
            and beats_ctrl
        )

        policy_metrics[pol] = C293PolicyMetrics(
            policy=pol,
            orders_priced=n_ord,
            decision_cycles=n_cycles,
            mean_hl_cost_bp=mean_hl,
            mean_fixed_external_cost_bp=mean_ext,
            mean_combined_cost_bp=mean_comb,
            mean_passive_share=mean_pas,
            full_passive_rate=fp_rate,
            adverse_abort_rate=ab_rate,
            mean_saved_vs_ioc_bp=mean_sav,
            binance_leg_saving_bp=bn_sav,
            se_saved_bp=se_sav,
            analytic_lower_bound_bp=lb_analytic,
            block_bootstrap_lower_bound_bp=lb_boot,
            conservative_lower_bound_bp=lb_cons,
            annual_saving_mean_pct=ann_mean_pct,
            annual_saving_lower_bound_pct=ann_lb_pct,
            required_deficit_bp=req_deficit_bp,
            historical_deficit_pct=hist_deficit_pct,
            deficit_covered=covered,
            total_requested_qty=tot_req_q,
            total_filled_qty=tot_fill_q,
            total_unfilled_qty=tot_unfill_q,
            total_unfilled_notional_usd=tot_unfill_ntl,
            mean_fill_ratio=mean_fill_ratio,
            ioc_cancelled_orders=ioc_cancels,
        )

    # Choose judged challenger policy (pre-registered if specified, else highest conservative LB)
    if cfg.registered_policy is not None:
        judged_policy = cfg.registered_policy
    else:
        p_fb = policy_metrics[POLICY_PASSIVE_BOUNDED_FALLBACK]
        p_qs = policy_metrics[POLICY_QUEUE_SELECTIVE_MAKER]
        judged_policy = (
            POLICY_QUEUE_SELECTIVE_MAKER
            if p_qs.conservative_lower_bound_bp > p_fb.conservative_lower_bound_bp
            else POLICY_PASSIVE_BOUNDED_FALLBACK
        )

    cohort_coverage_days_count = policy_cohort_days_count[judged_policy]
    judged_min_ts = policy_min_cohort_ts[judged_policy]
    judged_max_ts = policy_max_cohort_ts[judged_policy]
    tape_span_days = (
        _q_ratio(Decimal(judged_max_ts - judged_min_ts) / Decimal(MS_PER_DAY))
        if (judged_min_ts is not None and judged_max_ts is not None and judged_max_ts >= judged_min_ts)
        else _ZERO
    )

    sample_gate_passed = (
        (cohort_coverage_days_count >= cfg.min_tape_days)
        and (n_cycles >= cfg.min_decision_cycles)
    )
    judged_m = policy_metrics[judged_policy]

    if not sample_gate_passed:
        verdict = VERDICT_INSUFFICIENT_SAMPLE
        verdict_reason = (
            f"FAIL_CLOSED sample gate: observed {cohort_coverage_days_count}/{cfg.min_tape_days} "
            f"cohort coverage days (raw_tape_days={raw_tape_days_count}) "
            f"and {n_cycles}/{cfg.min_decision_cycles} decision cycles."
        )
    elif judged_m.deficit_covered:
        verdict = VERDICT_PASS_DEFICIT_COVERED
        verdict_reason = (
            f"{judged_policy} conservative lower-bound saving {judged_m.conservative_lower_bound_bp} bp "
            f"({judged_m.annual_saving_lower_bound_pct}%/yr) covers full {resolved_arm} deficit "
            f"{hist_deficit_pct}%/yr ({req_deficit_bp} bp) over {cohort_coverage_days_count} cohort days and {n_cycles} cycles "
            f"(OFFLINE_RESEARCH_CANDIDATE — authorizes forward paper book only, NEVER live capital)."
        )
    else:
        verdict = VERDICT_FAIL_DEFICIT_UNCOVERED
        verdict_reason = (
            f"{judged_policy} conservative lower-bound saving {judged_m.conservative_lower_bound_bp} bp "
            f"({judged_m.annual_saving_lower_bound_pct}%/yr) fails to cover full {resolved_arm} deficit "
            f"{hist_deficit_pct}%/yr ({req_deficit_bp} bp)"
            + (
                f" or control {ctrl_bp} bp"
                if (ctrl_bp is not None and judged_m.mean_saved_vs_ioc_bp <= ctrl_bp)
                else ""
            )
            + "."
        )

    prefix_digest = _sha256_canonical([p.to_dict() for p in all_priced])

    return C293EvaluationResult(
        execution_mode=EXECUTION_MODE,
        live_order_capable=LIVE_ORDER_CAPABLE,
        fee_schedule_verified=FEE_SCHEDULE_VERIFIED,
        candidate_status=CANDIDATE_STATUS,
        arm=resolved_arm,
        hl_only_cost_mutable=True,
        fixed_external_leg_venue=fixed_ext_venue,
        total_orders_submitted=len(orders),
        common_orders_priced=len(common_order_ids),
        rejected_orders=rejected_orders_count,
        rejection_counts=rejection_counts,
        distinct_tape_days=cohort_coverage_days_count,
        cohort_coverage_days=cohort_coverage_days_count,
        raw_tape_days=raw_tape_days_count,
        tape_span_days=tape_span_days,
        decision_cycles=n_cycles,
        min_tape_days_required=cfg.min_tape_days,
        min_decision_cycles_required=cfg.min_decision_cycles,
        sample_gate_passed=sample_gate_passed,
        judged_policy=judged_policy,
        verdict=verdict,
        verdict_reason=verdict_reason,
        historical_deficit_pct=hist_deficit_pct,
        annual_hl_turnover_x_equity=ann_hl_turnover,
        control_saved_bp=ctrl_bp,
        policies=policy_metrics,
        priced_orders=tuple(all_priced),
        prefix_sha256=prefix_digest,
    )


# ---------------------------------------------------------------------------
# Deterministic Offline Fixtures, Lookahead Shuffling Proof & Summary Builder
# ---------------------------------------------------------------------------
def _build_default_twin_fixture(
    n_bars: int = 80,
    include_orphan_event: bool = True,
) -> Tuple[List[TwinQuoteBar], TwinExecutionConfig]:
    """Build deterministic offline HIP-3 twin bars (pure stdlib, zero live claims)."""
    cfg = TwinExecutionConfig(
        baseline_window=20,
        baseline_min_bars=10,
        enter_gap=Decimal("0.01"),
        leave_gap=Decimal("0.0025"),
        passive_timeout_bars=2,
        passive_timeout_ms=10 * MS_PER_MINUTE,
        queue_frac=Decimal("1.0"),
        taker_slip_bp=Decimal("1.0"),
    )
    base_ts = 1_760_000_000_000  # fixed deterministic UTC epoch ms
    dur = 5 * MS_PER_MINUTE
    bars: List[TwinQuoteBar] = []

    for i in range(n_bars):
        open_ts = base_ts + i * dur
        ev_ts = open_ts + dur
        arr_ts = ev_ts + 250  # 250 ms arrival latency

        # Default parity near 100.00 / 100.00
        mid_a = Decimal("100.00")
        mid_b = Decimal("100.00")
        sell_at_a = Decimal("5")
        buy_at_a = Decimal("5")
        sell_th_a = Decimal("0")
        buy_th_a = Decimal("0")
        leg_b_rej = False

        # Episode 1 (bars 15..20): clean convergence where Leg 1 passive fills & Leg 2 crosses cleanly
        if i == 15:
            mid_a = Decimal("101.60")   # +1.59% rich -> short A passively at ask=101.64, long B
            mid_b = Decimal("100.00")
        elif i == 16:
            mid_a = Decimal("101.60")   # buyers lift resting short ask at 101.64
            mid_b = Decimal("100.05")
            buy_at_a = Decimal("60")    # clears queue_ahead=25 and fills Leg A passively
            buy_th_a = Decimal("40")
        elif i == 17:
            mid_a = Decimal("100.80")
            mid_b = Decimal("100.20")
        elif i == 18:
            mid_a = Decimal("100.15")   # gap converged <= 0.0025 -> passive buy exit at bid=100.11
            mid_b = Decimal("100.05")
        elif i == 19:
            mid_a = Decimal("100.15")   # sellers hit resting buy cover at 100.11
            mid_b = Decimal("100.06")
            sell_at_a = Decimal("60")
            sell_th_a = Decimal("40")

        # Episode 2 (bars 35..42): explicit ORPHAN-LEG adverse selection event
        elif i == 35:
            mid_a = Decimal("101.80")   # +1.78% rich -> short A passively at ask=101.84, long B
            mid_b = Decimal("100.00")
        elif i == 36:
            mid_a = Decimal("101.80")   # Leg A passive short fills at 101.84!
            mid_b = Decimal("100.10")
            buy_at_a = Decimal("70")
            buy_th_a = Decimal("40")
            leg_b_rej = include_orphan_event  # Leg B misses IOC -> orphan!
        elif i == 37:
            mid_a = Decimal("101.70")
            # Market moves adversely against unhedged Leg B buy (+1.50 higher ask!)
            mid_b = Decimal("101.60") if include_orphan_event else Decimal("100.50")
        elif i == 39:
            mid_a = Decimal("100.50")
            mid_b = Decimal("100.40")
        elif i == 40:
            mid_a = Decimal("100.50")
            mid_b = Decimal("100.40")
            sell_at_a = Decimal("60")
            sell_th_a = Decimal("40")

        # Episode 3 (bars 55..62): second clean convergence cycle
        elif i == 55:
            mid_a = Decimal("98.40")    # -1.61% cheap -> long A passively at bid=98.36, short B
            mid_b = Decimal("100.00")
        elif i == 56:
            mid_a = Decimal("98.40")    # sellers hit resting long bid at 98.36
            mid_b = Decimal("99.95")
            sell_at_a = Decimal("70")
            sell_th_a = Decimal("40")
        elif i == 59:
            mid_a = Decimal("99.85")
            mid_b = Decimal("99.95")
        elif i == 60:
            mid_a = Decimal("99.85")    # buyers lift resting sell exit at 99.89
            mid_b = Decimal("99.94")
            buy_at_a = Decimal("70")
            buy_th_a = Decimal("40")

        hs_a = Decimal("0.04")  # 4 bp half-spread on Leg A
        hs_b = Decimal("0.02")  # 2 bp half-spread on Leg B -> Leg A wider spread (selected passive)
        bars.append(
            TwinQuoteBar(
                pair_id="SKHX|SKHY",
                open_ts_ms=open_ts,
                bar_duration_ms=dur,
                arrival_ts_ms=arr_ts,
                decision_ts_ms=arr_ts,
                bid_a=_q_px(mid_a - hs_a),
                ask_a=_q_px(mid_a + hs_a),
                bid_b=_q_px(mid_b - hs_b),
                ask_b=_q_px(mid_b + hs_b),
                bid_sz_a=Decimal("25"),
                ask_sz_a=Decimal("25"),
                bid_sz_b=Decimal("200"),
                ask_sz_b=Decimal("200"),
                close_mid_a=mid_a,
                close_mid_b=mid_b,
                sell_vol_at_bid_a=sell_at_a,
                sell_vol_through_bid_a=sell_th_a,
                buy_vol_at_ask_a=buy_at_a,
                buy_vol_through_ask_a=buy_th_a,
                funding_rate_a=Decimal("0.0000125"),
                funding_rate_b=Decimal("0.0000125"),
                growth_mode_a=True,
                growth_mode_b=True,
                leg_b_ioc_rejected=leg_b_rej,
            )
        )
    return bars, cfg


def _build_default_c243_fixture(
    n_days: int = 60,
    lookback_bars: int = 24,
) -> Tuple[List[C243SignalBar], List[TapeQuoteEvent], C293Config]:
    """Build deterministic offline C243 signal bars & quote tape spanning `n_days` days."""
    cfg = C293Config(
        c243_lookback_bars=lookback_bars,
        c243_k_sigma=Decimal("2.0"),
        c243_hold_bars=3,
        c243_historical_deficit_pct=Decimal("2.40"),
        c243_annual_hl_turnover_x=Decimal("60.0"),
        bootstrap_resamples=200,
        bootstrap_seed=293001,
    )
    base_ts = 1_760_000_000_000
    # 3 bars/day (8h spacing) with shocks every 6 bars (p = 1/6 < 1/k^2 = 1/4 so 2-sigma triggers reliably)
    step_ms = 8 * MS_PER_HOUR
    total_bars = lookback_bars + 2 + n_days * 3
    signal_bars: List[C243SignalBar] = []
    tape: List[TapeQuoteEvent] = []

    btc = Decimal("60000.00")
    eth = Decimal("3000.00")
    sol = Decimal("150.00")

    for i in range(total_bars):
        open_ts = base_ts + i * step_ms
        ev_ts = open_ts + MS_PER_HOUR
        arr_ts = ev_ts + 200

        # Small baseline oscillation + periodic >2-sigma BTC shocks every 6 bars after warmup
        if i <= lookback_bars + 1:
            btc_r = Decimal("0.0010") if (i % 2 == 0) else Decimal("-0.0009")
            eth_r = btc_r * Decimal("1.10") + Decimal("0.0002")
            sol_r = btc_r * Decimal("1.30") - Decimal("0.0002")
        elif (i - lookback_bars) % 6 == 0:
            sign = Decimal("1") if (((i - lookback_bars) // 6) % 2 == 0) else Decimal("-1")
            btc_r = sign * Decimal("0.0150")
            eth_r = sign * Decimal("0.0020")  # alt lags BTC -> clear gap
            sol_r = sign * Decimal("0.0025")
        else:
            btc_r = Decimal("0.0008") if (i % 2 == 0) else Decimal("-0.0007")
            eth_r = btc_r * Decimal("1.05")
            sol_r = btc_r * Decimal("1.20")

        btc = _q_px(btc * (_ONE + btc_r))
        eth = _q_px(eth * (_ONE + eth_r))
        sol = _q_px(sol * (_ONE + sol_r))

        signal_bars.append(
            C243SignalBar(
                open_ts_ms=open_ts,
                arrival_ts_ms=arr_ts,
                decision_ts_ms=arr_ts,
                btc_close=btc,
                alt_closes={"ETH": eth, "SOL": sol},
                bar_duration_ms=MS_PER_HOUR,
            )
        )

        # Populate matching causal tape around every bar's decision_ts_ms
        for coin, px, touch_sz in (("ETH", eth, Decimal("20")), ("SOL", sol, Decimal("100"))):
            hs = _q_px(px * Decimal("0.0004"))  # 4 bp half-spread (8 bp full spread > 2 ticks)
            bid = _q_px(px - hs)
            ask = _q_px(px + hs)
            tape.append(
                TapeQuoteEvent(
                    coin=coin,
                    event_ts_ms=ev_ts,
                    arrival_ts_ms=arr_ts,
                    bid=bid,
                    ask=ask,
                    bid_sz=touch_sz,
                    ask_sz=touch_sz,
                )
            )
            # Subsequent opposing prints within 60s with cycle-varying drift so BOTH
            # PASSIVE_BOUNDED_FALLBACK and QUEUE_SELECTIVE_MAKER exercise realistic queue fills & variance
            tick = hl_tick_decimal(px)
            drift_adj = Decimal(((i // 3) % 5) - 2) * tick
            trade_bid = _q_px(bid + (tick if ((i // 3) % 3 == 0) else _ZERO))
            trade_ask = _q_px(ask - (tick if ((i // 3) % 3 == 0) else _ZERO))
            tape.append(
                TapeQuoteEvent(
                    coin=coin,
                    event_ts_ms=ev_ts + 20_000,
                    arrival_ts_ms=arr_ts + 20_000,
                    bid=_q_px(bid + drift_adj),
                    ask=_q_px(ask + drift_adj),
                    bid_sz=touch_sz,
                    ask_sz=touch_sz,
                    trade_px=trade_bid,
                    trade_sz=Decimal("500"),
                    trade_aggressor="A",
                )
            )
            tape.append(
                TapeQuoteEvent(
                    coin=coin,
                    event_ts_ms=ev_ts + 40_000,
                    arrival_ts_ms=arr_ts + 40_000,
                    bid=_q_px(bid + drift_adj),
                    ask=_q_px(ask + drift_adj),
                    bid_sz=touch_sz,
                    ask_sz=touch_sz,
                    trade_px=trade_ask,
                    trade_sz=Decimal("500"),
                    trade_aggressor="B",
                )
            )
            tape.append(
                TapeQuoteEvent(
                    coin=coin,
                    event_ts_ms=ev_ts + 290_000,
                    arrival_ts_ms=arr_ts + 290_000,
                    bid=_q_px(bid + drift_adj),
                    ask=_q_px(ask + drift_adj),
                    bid_sz=touch_sz,
                    ask_sz=touch_sz,
                )
            )

    return signal_bars, tape, cfg


def _build_default_c46_fixture(
    n_days: int = 60,
) -> Tuple[List[C46SignalBar], List[TapeQuoteEvent], C293Config]:
    """Build deterministic offline C46 HL-vs-Binance carry bars & tape (HL leg only mutable)."""
    cfg = C293Config(
        c46_historical_deficit_pct=C46_HISTORICAL_DEFICIT_PCT,
        c46_annual_hl_turnover_x=C46_DEFAULT_ANNUAL_HL_TURNOVER_X,
        bootstrap_resamples=200,
        bootstrap_seed=293046,
    )
    base_ts = 1_760_000_000_000
    bars: List[C46SignalBar] = []
    tape: List[TapeQuoteEvent] = []

    for d in range(n_days + 4):
        open_ts = base_ts + d * MS_PER_DAY
        ev_ts = open_ts + MS_PER_DAY
        arr_ts = ev_ts + 500

        # Alternate high/low funding gap regimes to generate regular entries & exits
        phase = d % 6
        hl_rate = Decimal("0.000060") if phase < 3 else Decimal("0.0000125")  # 1h: ~52.6%/yr vs ~10.95%/yr
        bn_rate = Decimal("0.000100")  # 8h: ~10.95%/yr
        mid = _q_px(Decimal("100.00") + Decimal(d % 5) * Decimal("0.20"))

        bars.append(
            C46SignalBar(
                open_ts_ms=open_ts,
                arrival_ts_ms=arr_ts,
                decision_ts_ms=arr_ts,
                hl_funding_rates={"ARB": hl_rate},
                binance_funding_rates={"ARB": bn_rate},
                hl_mids={"ARB": mid},
            )
        )
        hs = Decimal("0.03")  # 3 bp half-spread
        bid = _q_px(mid - hs)
        ask = _q_px(mid + hs)
        tape.append(
            TapeQuoteEvent(
                coin="ARB",
                event_ts_ms=ev_ts,
                arrival_ts_ms=arr_ts,
                bid=bid,
                ask=ask,
                bid_sz=Decimal("100"),
                ask_sz=Decimal("100"),
            )
        )
        tape.append(
            TapeQuoteEvent(
                coin="ARB",
                event_ts_ms=ev_ts + 25_000,
                arrival_ts_ms=arr_ts + 25_000,
                bid=bid,
                ask=ask,
                bid_sz=Decimal("100"),
                ask_sz=Decimal("100"),
                trade_px=bid,
                trade_sz=Decimal("500"),
                trade_aggressor="A",
            )
        )
        tape.append(
            TapeQuoteEvent(
                coin="ARB",
                event_ts_ms=ev_ts + 45_000,
                arrival_ts_ms=arr_ts + 45_000,
                bid=bid,
                ask=ask,
                bid_sz=Decimal("100"),
                ask_sz=Decimal("100"),
                trade_px=ask,
                trade_sz=Decimal("500"),
                trade_aggressor="B",
            )
        )
        tape.append(
            TapeQuoteEvent(
                coin="ARB",
                event_ts_ms=ev_ts + 290_000,
                arrival_ts_ms=arr_ts + 290_000,
                bid=bid,
                ask=ask,
                bid_sz=Decimal("100"),
                ask_sz=Decimal("100"),
            )
        )

    return bars, tape, cfg


@dataclass(frozen=True)
class LookaheadProofResult:
    """Bit-for-bit prefix_sha256 lookahead shuffling proof across Arm A and Arm B."""

    passed: bool
    arm_a_passed: bool
    arm_b_passed: bool
    arm_a_cut_index: int
    arm_b_cut_ts_ms: int
    arm_a_digests: Dict[str, Dict[str, str]]
    arm_b_order_digests: Dict[str, str]
    arm_b_pricing_digests: Dict[str, str]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "passed": self.passed,
            "arm_a_passed": self.arm_a_passed,
            "arm_b_passed": self.arm_b_passed,
            "arm_a_cut_index": self.arm_a_cut_index,
            "arm_b_cut_ts_ms": self.arm_b_cut_ts_ms,
            "arm_a_digests": self.arm_a_digests,
            "arm_b_order_digests": self.arm_b_order_digests,
            "arm_b_pricing_digests": self.arm_b_pricing_digests,
        }


def run_lookahead_shuffling_proof(
    twin_quote_bars: Optional[Sequence[Union[TwinQuoteBar, Mapping[str, Any]]]] = None,
    c293_signal_bars: Optional[Sequence[Union[C243SignalBar, C46SignalBar, Mapping[str, Any]]]] = None,
    c293_quote_tape: Optional[Sequence[Union[TapeQuoteEvent, Mapping[str, Any]]]] = None,
    *,
    arm: str = ARM_C243,
    cut_fraction: float = 0.60,
    seed: int = 20261122,
    twin_config: Optional[TwinExecutionConfig] = None,
    c293_config: Optional[C293Config] = None,
    live: bool = False,
) -> LookaheadProofResult:
    """Prove bit-for-bit prefix_sha256 invariance on BOTH Arm A and Arm B.

    Mutates all observations strictly after the causal cut via:
      1. Future truncation (drop bars/events > cut),
      2. Future row permutation (deterministically shuffle future quote/trade payloads
         while keeping timestamps monotonic),
      3. Extreme future distribution perturbation (10x price shock, 50x volume spike,
         reversed spreads — catching any hidden global normalization or tick leak).
    """
    _require_paper_shadow(live)
    if not (0.1 <= cut_fraction <= 0.9):
        raise ValueError("cut_fraction must be within [0.1, 0.9]")

    rng = random.Random(seed)

    # --- Arm A Proof (both IMMEDIATE_TOUCH_CROSS and SELECTIVE_PASSIVE_CHALLENGER) ---
    if twin_quote_bars is None:
        raw_twin_bars, default_twin_cfg = _build_default_twin_fixture()
        t_cfg = twin_config or default_twin_cfg
    else:
        raw_twin_bars = [_coerce_twin_bar(b) for b in twin_quote_bars]
        t_cfg = twin_config or TwinExecutionConfig()

    if len(raw_twin_bars) < 4:
        raise ValueError("twin_quote_bars must contain at least 4 bars for lookahead proof")
    cut_a = max(1, min(len(raw_twin_bars) - 2, int(len(raw_twin_bars) * cut_fraction)))

    prefix_a = list(raw_twin_bars[: cut_a + 1])
    suffix_a = list(raw_twin_bars[cut_a + 1 :])

    # Permutation keeping monotonic timestamps on suffix
    perm_idx_a = list(range(len(suffix_a)))
    rng.shuffle(perm_idx_a)
    suffix_a_perm: List[TwinQuoteBar] = []
    for slot_i, src_i in enumerate(perm_idx_a):
        orig_ts_bar = suffix_a[slot_i]
        donor = suffix_a[src_i]
        suffix_a_perm.append(
            TwinQuoteBar(
                pair_id=orig_ts_bar.pair_id,
                open_ts_ms=orig_ts_bar.open_ts_ms,
                bar_duration_ms=orig_ts_bar.bar_duration_ms,
                arrival_ts_ms=orig_ts_bar.arrival_ts_ms,
                decision_ts_ms=orig_ts_bar.decision_ts_ms,
                bid_a=donor.bid_a,
                ask_a=donor.ask_a,
                bid_b=donor.bid_b,
                ask_b=donor.ask_b,
                bid_sz_a=donor.bid_sz_a,
                ask_sz_a=donor.ask_sz_a,
                bid_sz_b=donor.bid_sz_b,
                ask_sz_b=donor.ask_sz_b,
                close_mid_a=donor.close_mid_a,
                close_mid_b=donor.close_mid_b,
                sell_vol_at_bid_a=donor.sell_vol_at_bid_a,
                sell_vol_through_bid_a=donor.sell_vol_through_bid_a,
                buy_vol_at_ask_a=donor.buy_vol_at_ask_a,
                buy_vol_through_ask_a=donor.buy_vol_through_ask_a,
                funding_rate_a=donor.funding_rate_a,
                funding_rate_b=donor.funding_rate_b,
                growth_mode_a=donor.growth_mode_a,
                growth_mode_b=donor.growth_mode_b,
                leg_a_ioc_rejected=donor.leg_a_ioc_rejected,
                leg_b_ioc_rejected=donor.leg_b_ioc_rejected,
            )
        )

    # Extreme distribution perturbation on suffix (10x price shock + 50x volume + reversed funding)
    suffix_a_dist: List[TwinQuoteBar] = []
    for b in suffix_a:
        ba = _to_decimal(b.bid_a) * Decimal("10")
        aa = _to_decimal(b.ask_a) * Decimal("10") + Decimal("0.50")
        bb = _to_decimal(b.bid_b) * Decimal("3.5")
        ab = _to_decimal(b.ask_b) * Decimal("3.5") + Decimal("0.25")
        suffix_a_dist.append(
            TwinQuoteBar(
                pair_id=b.pair_id,
                open_ts_ms=b.open_ts_ms,
                bar_duration_ms=b.bar_duration_ms,
                arrival_ts_ms=b.arrival_ts_ms,
                decision_ts_ms=b.decision_ts_ms,
                bid_a=ba,
                ask_a=aa,
                bid_b=bb,
                ask_b=ab,
                bid_sz_a=_to_decimal(b.bid_sz_a) * Decimal("50"),
                ask_sz_a=_to_decimal(b.ask_sz_a) * Decimal("50"),
                bid_sz_b=_to_decimal(b.bid_sz_b) * Decimal("50"),
                ask_sz_b=_to_decimal(b.ask_sz_b) * Decimal("50"),
                sell_vol_at_bid_a=Decimal("99999"),
                buy_vol_at_ask_a=Decimal("99999"),
                funding_rate_a=-_to_decimal(b.funding_rate_a) * Decimal("100"),
                funding_rate_b=_to_decimal(b.funding_rate_b) * Decimal("100"),
                leg_b_ioc_rejected=not b.leg_b_ioc_rejected,
            )
        )

    arm_a_digests: Dict[str, Dict[str, str]] = {}
    arm_a_passed = True
    for pol in TWIN_POLICIES:
        r_base = evaluate_twin_execution_challenger(raw_twin_bars, policy=pol, config=t_cfg, live=False)
        r_trunc = evaluate_twin_execution_challenger(prefix_a, policy=pol, config=t_cfg, live=False)
        r_perm = evaluate_twin_execution_challenger(prefix_a + suffix_a_perm, policy=pol, config=t_cfg, live=False)
        r_dist = evaluate_twin_execution_challenger(prefix_a + suffix_a_dist, policy=pol, config=t_cfg, live=False)

        d_base = _sha256_canonical([s.to_dict() for s in r_base.bar_snapshots[: cut_a + 1]])
        d_trunc = _sha256_canonical([s.to_dict() for s in r_trunc.bar_snapshots[: cut_a + 1]])
        d_perm = _sha256_canonical([s.to_dict() for s in r_perm.bar_snapshots[: cut_a + 1]])
        d_dist = _sha256_canonical([s.to_dict() for s in r_dist.bar_snapshots[: cut_a + 1]])

        arm_a_digests[pol] = {
            "baseline": d_base,
            "truncated": d_trunc,
            "permuted_future": d_perm,
            "perturbed_future": d_dist,
        }
        if not (d_base == d_trunc == d_perm == d_dist):
            arm_a_passed = False

    # --- Arm B Proof (Order Construction + All 3 Execution Policies) ---
    if c293_signal_bars is None or c293_quote_tape is None:
        if arm == ARM_C46:
            sig_bars, tape_evs, default_b_cfg = _build_default_c46_fixture(n_days=20)
        else:
            sig_bars, tape_evs, default_b_cfg = _build_default_c243_fixture(n_days=20, lookback_bars=12)
        b_cfg = c293_config or default_b_cfg
    else:
        sig_bars = (
            [_coerce_c46_bar(b) for b in c293_signal_bars]
            if arm == ARM_C46
            else [_coerce_c243_bar(b) for b in c293_signal_bars]
        )
        tape_evs = [_coerce_tape_event(e) for e in c293_quote_tape]
        b_cfg = c293_config or C293Config()

    if len(sig_bars) < 4:
        raise ValueError("c293_signal_bars must contain at least 4 bars for lookahead proof")
    cut_b = max(1, min(len(sig_bars) - 2, int(len(sig_bars) * cut_fraction)))
    cut_bar = sig_bars[cut_b]
    cut_b_ts = cut_bar.arrival_ts_ms if cut_bar.decision_ts_ms is None else cut_bar.decision_ts_ms
    tape_horizon_cut_ts = cut_b_ts + b_cfg.passive_timeout_ms

    prefix_sig = list(sig_bars[: cut_b + 1])
    suffix_sig = list(sig_bars[cut_b + 1 :])

    # Permuted & perturbed future signal bars
    perm_idx_b = list(range(len(suffix_sig)))
    rng.shuffle(perm_idx_b)
    suffix_sig_perm: List[Any] = []
    suffix_sig_dist: List[Any] = []
    for slot_i, src_i in enumerate(perm_idx_b):
        orig_b = suffix_sig[slot_i]
        donor_b = suffix_sig[src_i]
        if arm == ARM_C46:
            assert isinstance(orig_b, C46SignalBar) and isinstance(donor_b, C46SignalBar)
            suffix_sig_perm.append(
                C46SignalBar(
                    open_ts_ms=orig_b.open_ts_ms,
                    arrival_ts_ms=orig_b.arrival_ts_ms,
                    decision_ts_ms=orig_b.decision_ts_ms,
                    hl_funding_rates=donor_b.hl_funding_rates,
                    binance_funding_rates=donor_b.binance_funding_rates,
                    hl_mids=donor_b.hl_mids,
                    bar_duration_ms=orig_b.bar_duration_ms,
                    hl_funding_interval_h=orig_b.hl_funding_interval_h,
                    binance_funding_interval_h=orig_b.binance_funding_interval_h,
                )
            )
            suffix_sig_dist.append(
                C46SignalBar(
                    open_ts_ms=orig_b.open_ts_ms,
                    arrival_ts_ms=orig_b.arrival_ts_ms,
                    decision_ts_ms=orig_b.decision_ts_ms,
                    hl_funding_rates={k: -_to_decimal(v) * Decimal("50") for k, v in orig_b.hl_funding_rates.items()},
                    binance_funding_rates={k: _to_decimal(v) * Decimal("50") for k, v in orig_b.binance_funding_rates.items()},
                    hl_mids={k: _to_decimal(v) * Decimal("12") for k, v in orig_b.hl_mids.items()},
                    bar_duration_ms=orig_b.bar_duration_ms,
                    hl_funding_interval_h=orig_b.hl_funding_interval_h,
                    binance_funding_interval_h=orig_b.binance_funding_interval_h,
                )
            )
        else:
            assert isinstance(orig_b, C243SignalBar) and isinstance(donor_b, C243SignalBar)
            suffix_sig_perm.append(
                C243SignalBar(
                    open_ts_ms=orig_b.open_ts_ms,
                    arrival_ts_ms=orig_b.arrival_ts_ms,
                    decision_ts_ms=orig_b.decision_ts_ms,
                    btc_close=donor_b.btc_close,
                    alt_closes=donor_b.alt_closes,
                    bar_duration_ms=orig_b.bar_duration_ms,
                )
            )
            suffix_sig_dist.append(
                C243SignalBar(
                    open_ts_ms=orig_b.open_ts_ms,
                    arrival_ts_ms=orig_b.arrival_ts_ms,
                    decision_ts_ms=orig_b.decision_ts_ms,
                    btc_close=_to_decimal(orig_b.btc_close) * Decimal("9.5"),
                    alt_closes={k: _to_decimal(v) * Decimal("11.2") for k, v in orig_b.alt_closes.items()},
                    bar_duration_ms=orig_b.bar_duration_ms,
                )
            )

    ol_base = build_c293_frozen_order_list(sig_bars, arm=arm, config=b_cfg)
    ol_trunc = build_c293_frozen_order_list(prefix_sig, arm=arm, config=b_cfg)
    ol_perm = build_c293_frozen_order_list(prefix_sig + suffix_sig_perm, arm=arm, config=b_cfg)
    ol_dist = build_c293_frozen_order_list(prefix_sig + suffix_sig_dist, arm=arm, config=b_cfg)

    def _prefix_orders_digest(ol: C293OrderList) -> str:
        return _sha256_canonical([o.to_dict() for o in ol.orders if o.decision_ts_ms <= cut_b_ts])

    arm_b_order_digests = {
        "baseline": _prefix_orders_digest(ol_base),
        "truncated": _prefix_orders_digest(ol_trunc),
        "permuted_future": _prefix_orders_digest(ol_perm),
        "perturbed_future": _prefix_orders_digest(ol_dist),
    }

    # Perturb quote_tape strictly AFTER tape_horizon_cut_ts (keeping prefix events untouched)
    tape_prefix = [e for e in tape_evs if e.arrival_ts_ms <= tape_horizon_cut_ts]
    tape_suffix = [e for e in tape_evs if e.arrival_ts_ms > tape_horizon_cut_ts]

    tape_suffix_dist: List[TapeQuoteEvent] = []
    for e in tape_suffix:
        nb = _to_decimal(e.bid) * Decimal("8")
        na = _to_decimal(e.ask) * Decimal("8") + Decimal("1.25")
        tape_suffix_dist.append(
            TapeQuoteEvent(
                coin=e.coin,
                event_ts_ms=e.event_ts_ms,
                arrival_ts_ms=e.arrival_ts_ms,
                bid=nb,
                ask=na,
                bid_sz=Decimal("999999"),
                ask_sz=Decimal("999999"),
                trade_px=nb if e.trade_px is not None else None,
                trade_sz=Decimal("999999") if e.trade_px is not None else _ZERO,
                trade_aggressor="B" if e.trade_aggressor == "A" else "A",
            )
        )

    tape_suffix_perm = list(tape_suffix)
    if len(tape_suffix_perm) > 1:
        # Permute quotes/sizes within each coin keeping monotonic timestamps
        by_c: Dict[str, List[TapeQuoteEvent]] = {}
        for e in tape_suffix:
            by_c.setdefault(e.coin, []).append(e)
        tape_suffix_perm = []
        for c_key in sorted(by_c.keys()):
            c_list = by_c[c_key]
            idxs = list(range(len(c_list)))
            rng.shuffle(idxs)
            for s_i, d_i in enumerate(idxs):
                o_e = c_list[s_i]
                d_e = c_list[d_i]
                tape_suffix_perm.append(
                    TapeQuoteEvent(
                        coin=o_e.coin,
                        event_ts_ms=o_e.event_ts_ms,
                        arrival_ts_ms=o_e.arrival_ts_ms,
                        bid=d_e.bid,
                        ask=d_e.ask,
                        bid_sz=d_e.bid_sz,
                        ask_sz=d_e.ask_sz,
                        trade_px=d_e.trade_px,
                        trade_sz=d_e.trade_sz,
                        trade_aggressor=d_e.trade_aggressor,
                    )
                )

    ev_base = evaluate_c293_execution_policies(ol_base, tape_evs, arm=arm, config=b_cfg, live=False)
    ev_trunc = evaluate_c293_execution_policies(ol_trunc, tape_prefix, arm=arm, config=b_cfg, live=False)
    ev_perm = evaluate_c293_execution_policies(
        ol_perm, tape_prefix + tape_suffix_perm, arm=arm, config=b_cfg, live=False
    )
    ev_dist = evaluate_c293_execution_policies(
        ol_dist, tape_prefix + tape_suffix_dist, arm=arm, config=b_cfg, live=False
    )

    prefix_oids = {o.order_id for o in ol_base.orders if o.decision_ts_ms <= cut_b_ts}

    def _prefix_pricing_digest(ev_res: C293EvaluationResult) -> str:
        subset = [p.to_dict() for p in ev_res.priced_orders if p.order_id in prefix_oids]
        return _sha256_canonical(subset)

    arm_b_pricing_digests = {
        "baseline": _prefix_pricing_digest(ev_base),
        "truncated": _prefix_pricing_digest(ev_trunc),
        "permuted_future": _prefix_pricing_digest(ev_perm),
        "perturbed_future": _prefix_pricing_digest(ev_dist),
    }

    arm_b_orders_ok = len(set(arm_b_order_digests.values())) == 1
    arm_b_pricing_ok = len(set(arm_b_pricing_digests.values())) == 1
    arm_b_passed = arm_b_orders_ok and arm_b_pricing_ok

    return LookaheadProofResult(
        passed=arm_a_passed and arm_b_passed,
        arm_a_passed=arm_a_passed,
        arm_b_passed=arm_b_passed,
        arm_a_cut_index=cut_a,
        arm_b_cut_ts_ms=cut_b_ts,
        arm_a_digests=arm_a_digests,
        arm_b_order_digests=arm_b_order_digests,
        arm_b_pricing_digests=arm_b_pricing_digests,
    )


def build_execution_revival_summary(
    *,
    twin_quote_bars: Optional[Sequence[Union[TwinQuoteBar, Mapping[str, Any]]]] = None,
    c243_signal_bars: Optional[Sequence[Union[C243SignalBar, Mapping[str, Any]]]] = None,
    c243_quote_tape: Optional[Sequence[Union[TapeQuoteEvent, Mapping[str, Any]]]] = None,
    c46_signal_bars: Optional[Sequence[Union[C46SignalBar, Mapping[str, Any]]]] = None,
    c46_quote_tape: Optional[Sequence[Union[TapeQuoteEvent, Mapping[str, Any]]]] = None,
    live: bool = False,
) -> Dict[str, Any]:
    """Build strict RFC-8259 JSON summary proving prefix invariance & honest cost-deficit accounting."""
    _require_paper_shadow(live)

    if twin_quote_bars is None:
        t_bars, t_cfg = _build_default_twin_fixture(n_bars=80, include_orphan_event=True)
    else:
        t_bars = [_coerce_twin_bar(b) for b in twin_quote_bars]
        t_cfg = TwinExecutionConfig()

    if c243_signal_bars is None or c243_quote_tape is None:
        c243_bars, c243_tape, c243_cfg = _build_default_c243_fixture(n_days=60, lookback_bars=24)
    else:
        c243_bars = [_coerce_c243_bar(b) for b in c243_signal_bars]
        c243_tape = [_coerce_tape_event(e) for e in c243_quote_tape]
        c243_cfg = C293Config()

    if c46_signal_bars is None or c46_quote_tape is None:
        c46_bars, c46_tape, c46_cfg = _build_default_c46_fixture(n_days=60)
    else:
        c46_bars = [_coerce_c46_bar(b) for b in c46_signal_bars]
        c46_tape = [_coerce_tape_event(e) for e in c46_quote_tape]
        c46_cfg = C293Config()

    arm_a_cmp = compare_twin_execution_policies(t_bars, config=t_cfg, live=False)
    c243_orders = build_c293_frozen_order_list(c243_bars, arm=ARM_C243, config=c243_cfg)
    c243_eval = evaluate_c293_execution_policies(c243_orders, c243_tape, arm=ARM_C243, config=c243_cfg, live=False)
    c46_orders = build_c293_frozen_order_list(c46_bars, arm=ARM_C46, config=c46_cfg)
    c46_eval = evaluate_c293_execution_policies(c46_orders, c46_tape, arm=ARM_C46, config=c46_cfg, live=False)

    proof_c243 = run_lookahead_shuffling_proof(
        t_bars,
        c243_bars,
        c243_tape,
        arm=ARM_C243,
        twin_config=t_cfg,
        c293_config=c243_cfg,
        live=False,
    )
    proof_c46 = run_lookahead_shuffling_proof(
        t_bars,
        c46_bars,
        c46_tape,
        arm=ARM_C46,
        twin_config=t_cfg,
        c293_config=c46_cfg,
        live=False,
    )

    body: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "provenance_tier": "OFFLINE_CERTIFICATION_PREVIEW",
        "is_live_data": False,
        "live_claims": False,
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
        "candidate_status": CANDIDATE_STATUS,
        "advisory_only": ADVISORY_ONLY,
        "scope_attestation": {
            "revival_arms": ["C256/C258-260_HIP3_TWINS", "C293_C243_LEAD_LAG", "C293_C46_CARRY_BASIS"],
            "frozen_signals_refitted": False,
            "sealed_holdouts_opened": False,
            "excluded_dead_negative_gross_clusters": ["C76/87", "C254/255", "C317"],
        },
        "arm_a_hip3_twins": {
            "control_policy": arm_a_cmp["control_policy"],
            "challenger_policy": arm_a_cmp["challenger_policy"],
            "challenger_minus_control_net_pnl_usd": arm_a_cmp["challenger_minus_control_net_pnl_usd"],
            "challenger_fee_savings_usd": arm_a_cmp["challenger_fee_savings_usd"],
            "challenger_orphan_events": arm_a_cmp["challenger_orphan_events"],
            "challenger_orphan_adverse_selection_pnl_usd": arm_a_cmp[
                "challenger_orphan_adverse_selection_pnl_usd"
            ],
            "control_net_pnl_usd": arm_a_cmp["control"]["total_net_pnl_usd"],
            "challenger_net_pnl_usd": arm_a_cmp["challenger"]["total_net_pnl_usd"],
            "control_reconciliation_diff_usd": arm_a_cmp["control"]["reconciliation_diff_usd"],
            "challenger_reconciliation_diff_usd": arm_a_cmp["challenger"]["reconciliation_diff_usd"],
            "control_closed_trades": arm_a_cmp["control"]["closed_trades"],
            "challenger_closed_trades": arm_a_cmp["challenger"]["closed_trades"],
            "control_prefix_sha256": arm_a_cmp["control"]["prefix_sha256"],
            "challenger_prefix_sha256": arm_a_cmp["challenger"]["prefix_sha256"],
        },
        "arm_b_c293_c243": {
            "arm": c243_eval.arm,
            "verdict": c243_eval.verdict,
            "verdict_reason": c243_eval.verdict_reason,
            "distinct_tape_days": c243_eval.distinct_tape_days,
            "cohort_coverage_days": c243_eval.cohort_coverage_days,
            "raw_tape_days": c243_eval.raw_tape_days,
            "decision_cycles": c243_eval.decision_cycles,
            "sample_gate_passed": c243_eval.sample_gate_passed,
            "judged_policy": c243_eval.judged_policy,
            "hl_only_cost_mutable": c243_eval.hl_only_cost_mutable,
            "fixed_external_leg_venue": c243_eval.fixed_external_leg_venue,
            "policies": {k: v.to_dict() for k, v in c243_eval.policies.items()},
            "order_list_prefix_sha256": c243_orders.prefix_sha256,
            "pricing_prefix_sha256": c243_eval.prefix_sha256,
        },
        "arm_b_c293_c46": {
            "arm": c46_eval.arm,
            "verdict": c46_eval.verdict,
            "verdict_reason": c46_eval.verdict_reason,
            "distinct_tape_days": c46_eval.distinct_tape_days,
            "cohort_coverage_days": c46_eval.cohort_coverage_days,
            "raw_tape_days": c46_eval.raw_tape_days,
            "decision_cycles": c46_eval.decision_cycles,
            "sample_gate_passed": c46_eval.sample_gate_passed,
            "judged_policy": c46_eval.judged_policy,
            "hl_only_cost_mutable": c46_eval.hl_only_cost_mutable,
            "fixed_external_leg_venue": c46_eval.fixed_external_leg_venue,
            "policies": {k: v.to_dict() for k, v in c46_eval.policies.items()},
            "order_list_prefix_sha256": c46_orders.prefix_sha256,
            "pricing_prefix_sha256": c46_eval.prefix_sha256,
        },
        "lookahead_shuffling_proof": {
            "all_passed": proof_c243.passed and proof_c46.passed,
            "c243_proof": proof_c243.to_dict(),
            "c46_proof": proof_c46.to_dict(),
        },
    }
    body["summary_sha256"] = _sha256_canonical(body)
    # Validate strict RFC-8259 JSON compliance before returning
    _ = dumps_strict_json(body)
    return body
