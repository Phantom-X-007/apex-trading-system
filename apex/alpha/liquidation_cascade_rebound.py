"""APEX Wave 10 Alpha Engine #2 — Post-Cascade Mechanical Liquidation Rebound.

================================================================================
FORMAL MATHEMATICAL SPECIFICATION (docs/GROUND_TRUTH.md §0, §1, §2, §6)
================================================================================

1. Economic Mechanism & Anti-Knife-Catching Invariant
   Provides post-liquidation liquidity mean-reversion ONLY after forced leverage
   deleveraging has demonstrably exhausted itself. Strictly offline, pure Python
   stdlib only, zero network calls, zero live execution paths
   (`EXECUTION_MODE = "PAPER_SHADOW_ONLY"`, `LIVE_ORDER_CAPABLE = False`).

2. Clock Domains & Causal Integrity
   - Explicit UTC ms timestamps: `event_ts_ms`, `arrival_ts_ms >= event_ts_ms`,
     and `decision_ts_ms`.
   - Fail-closed on unarrived data (`arrival_ts_ms > decision_ts_ms`), stale
     quotes (`decision_ts_ms - event_ts_ms > max_staleness_ms`), NaN/Inf,
     non-positive prices/OI, or crossed bid/ask books.
   - CRITICAL OI UNIT RULE (GROUND_TRUTH.md §3): `oi_base` MUST be base-asset
     contract Open Interest (never USD notional OI, so a pure price drop cannot
     fabricate a phantom OI flush).

3. Four-Gate Strictly Causal Exhaustion Confirmation
   A rebound entry fires at bar `t` (using strictly `<= t` data) IF AND ONLY IF
   all four mechanical gates pass simultaneously and NO Toxic Continuation Veto
   is active:
   (a) Lagged OI Flush Confirmation:
         oi_flush_pct(t) = max(0, (max_{s in [t-W, t-1]} OI_s - OI_t) / max_{s in [t-W, t-1]} OI_s)
         Requires `oi_flush_pct(t) >= min_oi_flush_pct` AND `OI_t <= OI_{t-1}`
         (forced positions destroyed; zero fresh toxic position expansion).
   (b) Funding Sign Compression:
         Pre-cascade funding peak `f_peak = max_{s in [t-W, t-1]} |f_s|`.
         Requires `|f_t| <= funding_compress_ratio * f_peak` OR funding flipped
         opposite to the flushed side (`f_t * cascade_dir <= 0`).
   (c) Orderbook Bid/Ask Replenishment & Spread Normalization:
         Long rebound (after crash):  `replenish_ratio = bid_depth_usd / ask_depth_usd >= min_replenish_ratio`
         Short fade (after squeeze):  `replenish_ratio = ask_depth_usd / bid_depth_usd >= min_replenish_ratio`
         AND full top-of-book spread `spread_bp <= max_entry_spread_bp`.
   (d) Hawkes Self-Exciting Liquidation Intensity Decay from Peak:
         lambda(t) = mu + exp(-beta * dt_h) * max(0, lambda(t-1) - mu) + alpha * impulse(t)
         where `impulse(t) = liquidation_vol_usd(t) / max(EMA_{t-1}(total_vol_usd), 1.0)`.
         Running cascade peak `lambda_peak(t) = max(lambda_peak(t-1), lambda(t))`.
         Entry is STRICTLY BLOCKED while `lambda(t) > decay_ratio * lambda_peak(t)`
         (prevents catching a falling knife during active liquidation acceleration).
         Entry requires `lambda_peak >= min_cascade_lambda` AND
         `lambda(t) <= decay_ratio * lambda_peak(t)`.

4. Hard Toxicity Veto, ATR Hard Stop & Time-Decay Exit
   - Toxic Continuation Veto: If a sharp move (`|r_t| >= toxic_shock_atr * atr_pct`)
     occurs while base-unit OI EXPANDS (`dOI/OI > toxic_oi_rise_pct`), immediately
     veto entry / force flat (`state = "TOXIC_VETO"`).
   - ATR-scaled hard stop: `stop_px = entry_px - dir * stop_atr_mult * entry_atr`,
     evaluated conservatively against intrabar `low_px` (long) / `high_px` (short)
     with extra adverse stop slippage (`stop_slip_bp`).
   - Time-decay exit: target weight decays linearly `1 - age / max_hold_bars` and
     closes flat at `age >= max_hold_bars`, or immediately if Hawkes intensity
     re-accelerates past `reaccel_ratio * entry_peak_lambda`.

5. Execution Realism (No Mid Fills)
   Every entry/exit crosses executable ask/bid (`half_spread_bp`), pays venue
   taker/maker fee (`4.5 bp` HL perp taker default) + dynamic slippage, rounds to
   tick & lot, enforces `$10` minimum notional, caps partial fills by book depth,
   and settles hourly perp funding (`-held_w * funding_1h`).
================================================================================
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import math
import random
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
from apex.trials import REGISTRY_TRIALS

# ---------------------------------------------------------------------------
# Constitutional Safety Constants
# ---------------------------------------------------------------------------
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
LIVE_ORDER_CAPABLE: bool = False
CANDIDATE_STATUS: str = "UNREGISTERED_RESEARCH_CANDIDATE"
ADVISORY_ONLY: bool = True

FIRM_REGISTRY_TRIALS: int = REGISTRY_TRIALS
FIRM_SR_SD: float = 0.91
EULER_GAMMA: float = 0.5772156649015329
HOURS_PER_YEAR: float = 8760.0
MIN_ORDER_USD_DEFAULT: float = 10.0


# ---------------------------------------------------------------------------
# Pure Math & Serialization Helpers
# ---------------------------------------------------------------------------
def _is_finite_number(val: Any) -> bool:
    if isinstance(val, bool) or val is None:
        return False
    try:
        return math.isfinite(float(val))
    except (TypeError, ValueError):
        return False


def _clean_float(val: float, digits: Optional[int] = None) -> float:
    x = float(val)
    if not math.isfinite(x):
        raise ValueError(f"non-finite float encountered: {val!r}")
    if abs(x) < 1e-15:
        x = 0.0
    if digits is not None:
        x = round(x, digits)
        if abs(x) < 1e-15:
            x = 0.0
    return x


def to_json_safe(obj: Any) -> Any:
    if obj is None or isinstance(obj, (bool, str, int)):
        return obj
    if isinstance(obj, float):
        return _clean_float(obj)
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        return to_json_safe(obj.to_dict())
    if isinstance(obj, Mapping):
        return {str(k): to_json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [to_json_safe(v) for v in obj]
    return str(obj)


def dumps_strict_json(obj: Any) -> str:
    return json.dumps(to_json_safe(obj), allow_nan=False, sort_keys=True)


def _round_to_tick(price: float, tick_size: float, side: str) -> float:
    steps = price / tick_size
    if side == "buy":
        return max(tick_size, round(math.ceil(steps - 1e-12) * tick_size, 10))
    return max(tick_size, round(math.floor(steps + 1e-12) * tick_size, 10))


def _round_to_lot(qty: float, lot_size: float) -> float:
    return max(0.0, round(math.floor((qty / lot_size) + 1e-12) * lot_size, 10))


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(float(x) / math.sqrt(2.0)))


def _norm_ppf(p: float) -> float:
    p = min(max(float(p), 1e-15), 1.0 - 1e-15)
    a = (
        -3.969683028665376e01, 2.209460984245205e02, -2.759285104469687e02,
        1.383577518672690e02, -3.066479806614716e01, 2.506628277459239e00,
    )
    b = (
        -5.447609879822406e01, 1.615858368580409e02, -1.556989798598866e02,
        6.680131188771972e01, -1.328068155288572e01,
    )
    c = (
        -7.784894002430293e-03, -3.223964580411365e-01, -2.400758277161838e00,
        -2.549732539343734e00, 4.374664141464968e00, 2.938163982698783e00,
    )
    d = (
        7.784695709041462e-03, 3.224671290700398e-01,
        2.445134137142996e00, 3.754408661907416e00,
    )
    plow = 0.02425
    if p < plow:
        q = math.sqrt(-2.0 * math.log(p))
        x = (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / (
            (((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0
        )
    elif p <= 1.0 - plow:
        q = p - 0.5
        r = q * q
        x = (((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5]) * q / (
            ((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r + 1.0
        )
    else:
        q = math.sqrt(-2.0 * math.log(1.0 - p))
        x = -(((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / (
            (((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0
        )
    err = _norm_cdf(x) - p
    u = err * math.sqrt(2.0 * math.pi) * math.exp(0.5 * x * x)
    denom = 1.0 + 0.5 * x * u
    if abs(denom) > 1e-12:
        x -= u / denom
    return float(x)


def _compute_stats(
    returns: Sequence[float],
    periods_per_year: float = HOURS_PER_YEAR,
    trials: int = FIRM_REGISTRY_TRIALS,
    sr_sd: float = FIRM_SR_SD,
) -> Dict[str, float]:
    n = len(returns)
    if n < 2:
        return {
            "n_bars": float(n),
            "cumulative_return": 0.0,
            "annualized_vol": 0.0,
            "sharpe": 0.0,
            "sortino": 0.0,
            "max_drawdown": 0.0,
            "psr": 0.5,
            "dsr": 0.0,
        }
    mu = sum(returns) / n
    var = sum((r - mu) ** 2 for r in returns) / (n - 1)
    sd = math.sqrt(max(var, 0.0))
    down_sd = math.sqrt(sum(min(0.0, r) ** 2 for r in returns) / n)

    eq = 1.0
    peak = 1.0
    max_dd = 0.0
    for r in returns:
        eq *= max(1e-9, 1.0 + r)
        if eq > peak:
            peak = eq
        dd = (peak - eq) / peak if peak > 0.0 else 0.0
        if dd > max_dd:
            max_dd = dd

    sr_bar = mu / sd if sd > 1e-12 else 0.0
    sharpe = sr_bar * math.sqrt(periods_per_year)
    sortino = (mu / down_sd) * math.sqrt(periods_per_year) if down_sd > 1e-12 else 0.0

    if sd > 1e-12 and n >= 4:
        m2 = sum((r - mu) ** 2 for r in returns) / n
        m3 = sum((r - mu) ** 3 for r in returns) / n
        m4 = sum((r - mu) ** 4 for r in returns) / n
        skew = m3 / (m2 ** 1.5) if m2 > 1e-24 else 0.0
        kurt = m4 / (m2 ** 2) if m2 > 1e-24 else 3.0
    else:
        skew = 0.0
        kurt = 3.0

    denom_sq = max(1e-9, 1.0 - skew * sr_bar + ((kurt - 1.0) / 4.0) * (sr_bar ** 2))
    sr_se = math.sqrt(denom_sq / max(n - 1, 1))
    psr = _norm_cdf(sr_bar / sr_se) if sr_se > 1e-12 else 0.5

    t_eff = max(int(trials), 1)
    if t_eff <= 1:
        sr_star_ann = 0.0
    else:
        z1 = _norm_ppf(1.0 - 1.0 / t_eff)
        z2 = _norm_ppf(1.0 - 1.0 / (t_eff * math.e))
        sr_star_ann = sr_sd * ((1.0 - EULER_GAMMA) * z1 + EULER_GAMMA * z2)
    sr_star_bar = sr_star_ann / math.sqrt(periods_per_year)
    dsr = _norm_cdf((sr_bar - sr_star_bar) / sr_se) if sr_se > 1e-12 else 0.0

    return {
        "n_bars": float(n),
        "cumulative_return": _clean_float(eq - 1.0, 6),
        "annualized_vol": _clean_float(sd * math.sqrt(periods_per_year), 6),
        "sharpe": _clean_float(sharpe, 4),
        "sortino": _clean_float(sortino, 4),
        "max_drawdown": _clean_float(max_dd, 6),
        "psr": _clean_float(psr, 4),
        "dsr": _clean_float(dsr, 4),
    }


# ---------------------------------------------------------------------------
# Data Contracts
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class CascadeBar:
    """Single closed-bar perpetual market + liquidation + orderbook snapshot."""

    event_ts_ms: int
    arrival_ts_ms: int
    symbol: str
    open_px: float
    high_px: float
    low_px: float
    close_px: float
    bid_px: float
    ask_px: float
    oi_base: float               # BASE-UNIT contract OI (NOT USD notional!)
    funding_1h: float            # Hourly funding rate (long pays positive)
    liquidation_vol_usd: float   # Forced liquidation volume over bar
    total_vol_usd: float         # Total traded USD volume over bar
    bid_depth_usd: float         # Top-of-book (top-5) bid replenishment depth USD
    ask_depth_usd: float         # Top-of-book (top-5) ask replenishment depth USD
    bar_hours: float = 1.0


@dataclass(frozen=True)
class CascadeReboundConfig:
    """Configuration for Post-Cascade Mechanical Liquidation Rebound Engine."""

    execution_mode: str = EXECUTION_MODE
    live_order_capable: bool = LIVE_ORDER_CAPABLE
    oi_lookback_bars: int = 12
    funding_lookback_bars: int = 12
    atr_window: int = 14
    min_oi_flush_pct: float = 0.06          # >= 6% lagged base-OI flush required
    funding_compress_ratio: float = 0.55    # |funding| <= 55% of pre-cascade peak
    min_replenish_ratio: float = 1.15       # Defending-side depth / opposing-side depth > 1.15
    hawkes_mu: float = 0.05                 # Baseline Hawkes intensity
    hawkes_alpha: float = 3.5               # Liquidation jump excitation
    hawkes_beta: float = 0.45               # Hourly exponential decay rate
    min_cascade_lambda: float = 0.60        # Minimum peak intensity to qualify as a cascade
    decay_ratio: float = 0.60               # Must decay to <= 60% of lambda_peak before entry!
    reaccel_ratio: float = 0.95             # Exit immediately if intensity re-spikes near peak
    min_shock_atr: float = 1.5              # Minimum cascade price displacement in ATR units
    toxic_shock_atr: float = 1.8            # Sharp move + rising OI -> Toxic Continuation Veto
    toxic_oi_rise_pct: float = 0.015        # +1.5% OI rise on sharp move vetoes contrarian entry
    stop_atr_mult: float = 1.75             # Hard ATR stop distance
    take_profit_atr_mult: float = 2.50      # Profit target in ATR units
    max_hold_bars: int = 6                  # Linear time-decay exit horizon (hours)
    max_entry_spread_bp: float = 30.0       # Spread normalization gate (full bid-ask bp)
    taker_fee_bp: float = 4.5               # Hyperliquid perp taker fee (GROUND_TRUTH.md §1.1)
    maker_fee_bp: float = 1.5               # Reference maker fee
    use_maker_exit: bool = False            # Conservative default: taker both sides
    base_slip_bp: float = 3.0
    stop_slip_bp: float = 8.0               # Extra adverse slippage on stop-loss fills
    cost_mult: float = 1.0
    max_weight: float = 0.15                # Max single-sleeve weight
    target_risk_per_trade: float = 0.008    # 80 bp stop-scaled risk budget per cascade event
    max_depth_participation: float = 0.25
    max_staleness_ms: int = 3_600_000       # 1 hour staleness cutoff
    min_order_usd: float = MIN_ORDER_USD_DEFAULT
    tick_size: float = 0.01
    lot_size: float = 0.001

    def __post_init__(self) -> None:
        if self.execution_mode != EXECUTION_MODE:
            raise ValueError(f"Fail-closed: execution_mode must be {EXECUTION_MODE!r}, got {self.execution_mode!r}")
        if self.live_order_capable is not False:
            raise ValueError("Fail-closed: live_order_capable must be False")
        if not (0.05 <= self.decay_ratio < 1.0):
            raise ValueError("decay_ratio must be in [0.05, 1.0) to prevent knife catching")
        if self.max_hold_bars < 1 or self.atr_window < 2:
            raise ValueError("max_hold_bars >= 1 and atr_window >= 2 required")
        if self.stop_atr_mult <= 0.0 or self.cost_mult <= 0.0:
            raise ValueError("stop_atr_mult and cost_mult must be > 0")
        if not (0.0 < self.max_weight <= 1.0):
            raise ValueError("max_weight must be in (0, 1]")


@dataclass(frozen=True)
class CascadeSignal:
    """Strictly causal bar-level output of the Liquidation Cascade Rebound Engine."""

    event_ts_ms: int
    decision_ts_ms: int
    symbol: str
    state: str
    direction: int
    target_weight: float
    hawkes_lambda: float
    hawkes_peak: float
    oi_flush_pct: float
    funding_compressed: bool
    replenish_ratio: float
    spread_bp: float
    causal_atr: float
    stop_px: Optional[float]
    take_profit_px: Optional[float]
    hold_age_bars: int
    execution_mode: str = EXECUTION_MODE
    live_order_capable: bool = LIVE_ORDER_CAPABLE

    def to_dict(self) -> Dict[str, Any]:
        return {
            "event_ts_ms": int(self.event_ts_ms),
            "decision_ts_ms": int(self.decision_ts_ms),
            "symbol": self.symbol,
            "state": self.state,
            "direction": int(self.direction),
            "target_weight": _clean_float(self.target_weight, 6),
            "hawkes_lambda": _clean_float(self.hawkes_lambda, 6),
            "hawkes_peak": _clean_float(self.hawkes_peak, 6),
            "oi_flush_pct": _clean_float(self.oi_flush_pct, 6),
            "funding_compressed": bool(self.funding_compressed),
            "replenish_ratio": _clean_float(self.replenish_ratio, 6),
            "spread_bp": _clean_float(self.spread_bp, 4),
            "causal_atr": _clean_float(self.causal_atr, 6),
            "stop_px": None if self.stop_px is None else _clean_float(self.stop_px, 6),
            "take_profit_px": None if self.take_profit_px is None else _clean_float(self.take_profit_px, 6),
            "hold_age_bars": int(self.hold_age_bars),
            "execution_mode": self.execution_mode,
            "live_order_capable": bool(self.live_order_capable),
        }


# ---------------------------------------------------------------------------
# Pure Signal Generator (Strictly Causal State Machine)
# ---------------------------------------------------------------------------
def _validate_cascade_bar(bar: CascadeBar, decision_ts_ms: int, max_staleness_ms: int) -> Optional[str]:
    """Return error state string if bar fails closed, else None."""
    if (
        not isinstance(bar.event_ts_ms, int)
        or not isinstance(bar.arrival_ts_ms, int)
        or isinstance(bar.event_ts_ms, bool)
        or isinstance(bar.arrival_ts_ms, bool)
        or bar.event_ts_ms <= 0
        or bar.arrival_ts_ms < bar.event_ts_ms
    ):
        return "REJECT_INVALID_TIMESTAMP"
    if bar.arrival_ts_ms > decision_ts_ms:
        return "REJECT_UNARRIVED"
    if (decision_ts_ms - bar.event_ts_ms) > max_staleness_ms:
        return "REJECT_STALE"

    strict_pos = (
        bar.open_px,
        bar.high_px,
        bar.low_px,
        bar.close_px,
        bar.bid_px,
        bar.ask_px,
        bar.oi_base,
        bar.bar_hours,
    )
    if any((not _is_finite_number(v)) or float(v) <= 0.0 for v in strict_pos):
        return "REJECT_INVALID"
    non_neg = (bar.liquidation_vol_usd, bar.total_vol_usd, bar.bid_depth_usd, bar.ask_depth_usd)
    if any((not _is_finite_number(v)) or float(v) < 0.0 for v in non_neg):
        return "REJECT_INVALID"
    if not _is_finite_number(bar.funding_1h):
        return "REJECT_INVALID"
    if bar.high_px < bar.low_px or bar.bid_px >= bar.ask_px:
        return "REJECT_INVALID_BOOK"
    if bar.high_px < max(bar.open_px, bar.close_px) or bar.low_px > min(bar.open_px, bar.close_px):
        return "REJECT_INVALID_OHLC"
    return None


def generate_cascade_rebound_signals(
    bars: Sequence[CascadeBar],
    cfg: Optional[CascadeReboundConfig] = None,
    decision_ts_series: Optional[Sequence[int]] = None,
) -> List[CascadeSignal]:
    """Generate strictly causal post-cascade mechanical liquidation rebound signals."""
    config = cfg or CascadeReboundConfig()
    if decision_ts_series is not None and len(decision_ts_series) != len(bars):
        raise ValueError("decision_ts_series length must match bars length")

    signals: List[CascadeSignal] = []

    # Causal rolling buffers (updated strictly with bars <= t)
    tr_hist: List[float] = []
    oi_hist: List[float] = []
    funding_hist: List[float] = []
    close_hist: List[float] = []

    ema_vol: Optional[float] = None
    hawkes_lambda: float = config.hawkes_mu
    prev_event_ts: int = -1
    prev_close: Optional[float] = None

    # Active cascade monitoring state (before entry)
    cascade_armed: bool = False
    cascade_dir: int = 0          # -1 for downward long-liquidation crash, +1 for upward short-squeeze
    cascade_lambda_peak: float = 0.0
    cascade_pre_funding_peak: float = 0.0
    cascade_bars_since_peak: int = 0

    # Active position state
    pos_dir: int = 0              # +1 long rebound, -1 short fade, 0 flat
    pos_base_weight: float = 0.0
    pos_stop_px: Optional[float] = None
    pos_tp_px: Optional[float] = None
    pos_entry_peak_lambda: float = 0.0
    pos_age: int = 0

    for idx, bar in enumerate(bars):
        dec_ts = int(decision_ts_series[idx]) if decision_ts_series is not None else int(bar.arrival_ts_ms)
        err = _validate_cascade_bar(bar, dec_ts, config.max_staleness_ms)

        if err is None and prev_event_ts > 0 and bar.event_ts_ms < prev_event_ts:
            err = "REJECT_NON_MONOTONIC_TS"

        if err is not None:
            # Fail-closed: flatten active state on invalid/stale/unarrived bar
            pos_dir = 0
            pos_base_weight = 0.0
            pos_stop_px = None
            pos_tp_px = None
            pos_age = 0
            cascade_armed = False
            cascade_lambda_peak = 0.0
            ev_ts = int(bar.event_ts_ms) if isinstance(bar.event_ts_ms, int) and not isinstance(bar.event_ts_ms, bool) else 0
            signals.append(
                CascadeSignal(
                    event_ts_ms=ev_ts,
                    decision_ts_ms=dec_ts,
                    symbol=str(bar.symbol),
                    state=err,
                    direction=0,
                    target_weight=0.0,
                    hawkes_lambda=hawkes_lambda,
                    hawkes_peak=cascade_lambda_peak,
                    oi_flush_pct=0.0,
                    funding_compressed=False,
                    replenish_ratio=0.0,
                    spread_bp=0.0,
                    causal_atr=0.0,
                    stop_px=None,
                    take_profit_px=None,
                    hold_age_bars=0,
                )
            )
            continue

        # 1. Causal ATR update
        if prev_close is None:
            tr = bar.high_px - bar.low_px
            bar_ret = 0.0
        else:
            tr = max(
                bar.high_px - bar.low_px,
                abs(bar.high_px - prev_close),
                abs(bar.low_px - prev_close),
            )
            bar_ret = (bar.close_px - prev_close) / prev_close

        tr_hist.append(tr)
        if len(tr_hist) > config.atr_window:
            tr_hist.pop(0)
        causal_atr = sum(tr_hist) / len(tr_hist)
        atr_pct = causal_atr / max(bar.close_px, 1e-9)

        # 2. Lagged volume baseline + Hawkes self-exciting intensity recursion
        vol_baseline = ema_vol if ema_vol is not None else max(bar.total_vol_usd, 1.0)
        liq_impulse = min(5.0, bar.liquidation_vol_usd / max(vol_baseline, 1.0))
        dt_h = (
            max((bar.event_ts_ms - prev_event_ts) / 3_600_000.0, 1e-6)
            if prev_event_ts > 0
            else float(bar.bar_hours)
        )
        hawkes_lambda = (
            config.hawkes_mu
            + math.exp(-config.hawkes_beta * dt_h) * max(0.0, hawkes_lambda - config.hawkes_mu)
            + config.hawkes_alpha * liq_impulse
        )
        # Update EMA volume causally AFTER computing impulse against lagged baseline
        vol_alpha = 2.0 / 25.0
        ema_vol = bar.total_vol_usd if ema_vol is None else (vol_alpha * bar.total_vol_usd + (1.0 - vol_alpha) * ema_vol)

        # 3. Strictly lagged OI flush & funding compression calculations
        oi_peak_lagged = max(oi_hist) if oi_hist else bar.oi_base
        oi_prev = oi_hist[-1] if oi_hist else bar.oi_base
        oi_change_pct = (bar.oi_base - oi_prev) / max(oi_prev, 1e-12)
        oi_flush_pct = max(0.0, (oi_peak_lagged - bar.oi_base) / max(oi_peak_lagged, 1e-12))

        pre_funding_peak = max((abs(f) for f in funding_hist), default=abs(bar.funding_1h))
        spread_bp = ((bar.ask_px - bar.bid_px) / (0.5 * (bar.ask_px + bar.bid_px))) * 1e4

        # Trailing 4-bar directional displacement (strictly <= t)
        ref_close = close_hist[max(0, len(close_hist) - 4)] if close_hist else bar.open_px
        move_4bar = (bar.close_px - ref_close) / max(ref_close, 1e-9)

        # Update lagged history buffers strictly for NEXT bar's lagged lookups
        # (Wait: compute all decisions using `oi_peak_lagged`, `pre_funding_peak` BEFORE appending!)
        # 4. Toxic Continuation Veto (sharp price move + rising OI -> informed flow, NOT mechanical flush)
        shock_atr_units = abs(bar_ret) / max(atr_pct, 1e-6)
        toxic_veto = (shock_atr_units >= config.toxic_shock_atr) and (oi_change_pct > config.toxic_oi_rise_pct)

        state = "NEUTRAL"
        target_weight = 0.0
        out_dir = 0
        funding_compressed = False
        replenish_ratio = bar.bid_depth_usd / max(bar.ask_depth_usd, 1e-9)

        if toxic_veto:
            pos_dir = 0
            pos_base_weight = 0.0
            pos_stop_px = None
            pos_tp_px = None
            pos_age = 0
            cascade_armed = False
            cascade_lambda_peak = 0.0
            state = "TOXIC_VETO"
        elif pos_dir != 0:
            # Manage existing rebound position: check hard stop, TP, Hawkes re-acceleration, or time decay
            pos_age += 1
            hit_stop = (
                (pos_dir > 0 and pos_stop_px is not None and bar.low_px <= pos_stop_px)
                or (pos_dir < 0 and pos_stop_px is not None and bar.high_px >= pos_stop_px)
            )
            hit_tp = (
                (pos_dir > 0 and pos_tp_px is not None and bar.high_px >= pos_tp_px)
                or (pos_dir < 0 and pos_tp_px is not None and bar.low_px <= pos_tp_px)
            )
            reaccel = hawkes_lambda > (config.reaccel_ratio * max(pos_entry_peak_lambda, 1e-6))

            if hit_stop:
                pos_dir = 0
                pos_base_weight = 0.0
                pos_stop_px = None
                pos_tp_px = None
                pos_age = 0
                state = "STOPPED_OUT"
            elif hit_tp:
                pos_dir = 0
                pos_base_weight = 0.0
                pos_stop_px = None
                pos_tp_px = None
                pos_age = 0
                state = "TAKE_PROFIT_EXIT"
            elif reaccel:
                pos_dir = 0
                pos_base_weight = 0.0
                pos_stop_px = None
                pos_tp_px = None
                pos_age = 0
                state = "HAWKES_REACCEL_EXIT"
            elif pos_age >= config.max_hold_bars:
                pos_dir = 0
                pos_base_weight = 0.0
                pos_stop_px = None
                pos_tp_px = None
                pos_age = 0
                state = "TIME_EXIT"
            else:
                decay_mult = max(0.0, 1.0 - (float(pos_age) / float(config.max_hold_bars)))
                target_weight = float(pos_dir) * pos_base_weight * decay_mult
                out_dir = pos_dir
                state = "REBOUND_LONG" if pos_dir > 0 else "SQUEEZE_FADE_SHORT"
        else:
            # Flat: monitor for cascade arming and strict 4-gate exhaustion confirmation
            warmup_ready = len(tr_hist) >= min(4, config.atr_window) and len(oi_hist) >= 2
            if warmup_ready and hawkes_lambda >= config.min_cascade_lambda:
                if not cascade_armed:
                    # Only arm if price moved materially in a direction and OI did not expand toxically
                    if abs(move_4bar) / max(atr_pct, 1e-6) >= config.min_shock_atr and oi_change_pct <= config.toxic_oi_rise_pct:
                        cascade_armed = True
                        cascade_dir = -1 if move_4bar < 0.0 else 1
                        cascade_lambda_peak = hawkes_lambda
                        cascade_pre_funding_peak = max(pre_funding_peak, abs(bar.funding_1h), 1e-6)
                        cascade_bars_since_peak = 0
                else:
                    if hawkes_lambda >= cascade_lambda_peak:
                        cascade_lambda_peak = hawkes_lambda
                        cascade_bars_since_peak = 0
                    else:
                        cascade_bars_since_peak += 1
                    cascade_pre_funding_peak = max(cascade_pre_funding_peak, pre_funding_peak)
            elif cascade_armed:
                cascade_bars_since_peak += 1
                # Expire stale armed cascade after 10 bars without confirmation
                if cascade_bars_since_peak > 10:
                    cascade_armed = False
                    cascade_lambda_peak = 0.0

            if cascade_armed:
                rebound_dir = -cascade_dir  # crash (-1) -> long rebound (+1); squeeze (+1) -> short fade (-1)
                replenish_ratio = (
                    (bar.bid_depth_usd / max(bar.ask_depth_usd, 1e-9))
                    if rebound_dir > 0
                    else (bar.ask_depth_usd / max(bar.bid_depth_usd, 1e-9))
                )
                # Gate 1: Lagged OI flush >= threshold & non-expanding OI
                oi_ok = (oi_flush_pct >= config.min_oi_flush_pct) and (oi_change_pct <= 0.005)
                # Gate 2: Funding sign compression (crowded funding reduced or flipped)
                funding_compressed = (
                    abs(bar.funding_1h) <= config.funding_compress_ratio * max(cascade_pre_funding_peak, 1e-6)
                    or (bar.funding_1h * cascade_dir >= 0.0)  # e.g. long flush (dir=-1) with funding <= 0
                )
                # Gate 3: Orderbook replenishment & spread normalization
                book_ok = (replenish_ratio >= config.min_replenish_ratio) and (spread_bp <= config.max_entry_spread_bp)
                # Gate 4: Hawkes intensity decay from peak (NEVER catch a falling knife!)
                hawkes_decayed = (
                    cascade_lambda_peak >= config.min_cascade_lambda
                    and hawkes_lambda <= (config.decay_ratio * cascade_lambda_peak)
                )

                if not hawkes_decayed:
                    state = "CASCADE_ACTIVE_WAIT"
                elif oi_ok and funding_compressed and book_ok and hawkes_decayed:
                    # Confirmed mechanical exhaustion! Size inversely to ATR stop distance
                    stop_dist_px = max(config.stop_atr_mult * causal_atr, 1e-6)
                    stop_frac = stop_dist_px / max(bar.close_px, 1e-9)
                    raw_w = config.target_risk_per_trade / max(stop_frac, 1e-4)
                    # Scale slightly by exhaustion strength (bounded strictly by max_weight)
                    exhaust_mult = min(1.0, max(0.35, oi_flush_pct / max(config.min_oi_flush_pct * 1.5, 1e-6)))
                    pos_base_weight = min(config.max_weight, raw_w * exhaust_mult)
                    pos_dir = rebound_dir
                    pos_age = 0
                    entry_ref = bar.ask_px if pos_dir > 0 else bar.bid_px
                    pos_stop_px = entry_ref - float(pos_dir) * stop_dist_px
                    pos_tp_px = entry_ref + float(pos_dir) * (config.take_profit_atr_mult * causal_atr)
                    pos_entry_peak_lambda = cascade_lambda_peak

                    target_weight = float(pos_dir) * pos_base_weight
                    out_dir = pos_dir
                    state = "REBOUND_LONG" if pos_dir > 0 else "SQUEEZE_FADE_SHORT"
                    # Disarm latch once position opened
                    cascade_armed = False
                else:
                    state = "EXHAUSTION_INCOMPLETE_WAIT"

        signals.append(
            CascadeSignal(
                event_ts_ms=bar.event_ts_ms,
                decision_ts_ms=dec_ts,
                symbol=bar.symbol,
                state=state,
                direction=out_dir,
                target_weight=_clean_float(target_weight, 6),
                hawkes_lambda=_clean_float(hawkes_lambda, 6),
                hawkes_peak=_clean_float(cascade_lambda_peak if cascade_armed else pos_entry_peak_lambda, 6),
                oi_flush_pct=_clean_float(oi_flush_pct, 6),
                funding_compressed=bool(funding_compressed),
                replenish_ratio=_clean_float(replenish_ratio, 6),
                spread_bp=_clean_float(spread_bp, 4),
                causal_atr=_clean_float(causal_atr, 6),
                stop_px=None if pos_stop_px is None else _clean_float(pos_stop_px, 6),
                take_profit_px=None if pos_tp_px is None else _clean_float(pos_tp_px, 6),
                hold_age_bars=pos_age,
            )
        )

        # Append current bar into rolling causal buffers for strictly subsequent bars `> t`
        oi_hist.append(bar.oi_base)
        if len(oi_hist) > config.oi_lookback_bars:
            oi_hist.pop(0)
        funding_hist.append(bar.funding_1h)
        if len(funding_hist) > config.funding_lookback_bars:
            funding_hist.pop(0)
        close_hist.append(bar.close_px)
        if len(close_hist) > max(config.oi_lookback_bars, 16):
            close_hist.pop(0)
        prev_close = bar.close_px
        prev_event_ts = bar.event_ts_ms

    return signals


# ---------------------------------------------------------------------------
# Offline Execution-Realistic Backtest
# ---------------------------------------------------------------------------
def backtest_cascade_rebound(
    bars: Sequence[CascadeBar],
    cfg: Optional[CascadeReboundConfig] = None,
    initial_equity_usd: float = 100_000.0,
    decision_ts_series: Optional[Sequence[int]] = None,
) -> Dict[str, Any]:
    """Offline execution-realistic backtest with intrabar ATR stops, spread, fees, funding & partial fills."""
    config = cfg or CascadeReboundConfig()
    if initial_equity_usd <= 0.0 or not math.isfinite(initial_equity_usd):
        raise ValueError("initial_equity_usd must be finite > 0")

    signals = generate_cascade_rebound_signals(bars, config, decision_ts_series=decision_ts_series)

    gross_returns: List[float] = []
    net_returns: List[float] = []
    held_weights: List[float] = []
    executed_weights: List[float] = []

    equity = float(initial_equity_usd)
    exec_w = 0.0
    active_stop: Optional[float] = None
    active_tp: Optional[float] = None

    total_trades = 0
    total_turnover = 0.0
    partial_fills = 0
    rejected_orders = 0
    stop_exits = 0
    cost_breakdown = {
        "spread_cost": 0.0,
        "fee_cost": 0.0,
        "slippage_cost": 0.0,
        "stop_slip_cost": 0.0,
        "funding_pnl": 0.0,
    }

    for t, (bar, sig) in enumerate(zip(bars, signals)):
        held_w = exec_w
        held_weights.append(_clean_float(held_w, 6))

        bar_gross = 0.0
        bar_spread = 0.0
        bar_fee = 0.0
        bar_slip = 0.0
        bar_stop_slip = 0.0
        bar_funding = 0.0
        stopped_intrabar = False

        # 1. Realize PnL over (t-1, t] on held_w
        if t > 0 and abs(held_w) > 1e-12:
            prev_bar = bars[t - 1]
            valid_mtm = (
                _is_finite_number(prev_bar.close_px) and prev_bar.close_px > 0.0
                and _is_finite_number(bar.close_px) and bar.close_px > 0.0
                and _is_finite_number(bar.low_px) and _is_finite_number(bar.high_px)
                and bar.low_px > 0.0 and bar.high_px >= bar.low_px
            )
            if valid_mtm:
                # Check conservative intrabar ATR hard stop first!
                if held_w > 0.0 and active_stop is not None and bar.low_px <= active_stop:
                    exit_px = min(bar.open_px, active_stop) if bar.open_px < active_stop else active_stop
                    px_ret = (exit_px - prev_bar.close_px) / prev_bar.close_px
                    bar_gross = held_w * px_ret
                    bar_stop_slip = abs(held_w) * (config.stop_slip_bp * 1e-4) * config.cost_mult
                    stopped_intrabar = True
                    stop_exits += 1
                elif held_w < 0.0 and active_stop is not None and bar.high_px >= active_stop:
                    exit_px = max(bar.open_px, active_stop) if bar.open_px > active_stop else active_stop
                    px_ret = (exit_px - prev_bar.close_px) / prev_bar.close_px
                    bar_gross = held_w * px_ret
                    bar_stop_slip = abs(held_w) * (config.stop_slip_bp * 1e-4) * config.cost_mult
                    stopped_intrabar = True
                    stop_exits += 1
                else:
                    px_ret = (bar.close_px - prev_bar.close_px) / prev_bar.close_px
                    bar_gross = held_w * px_ret

                # Hourly funding settlement (long pays positive rate)
                f_rate = float(bar.funding_1h) if _is_finite_number(bar.funding_1h) else 0.0
                bar_funding = -held_w * f_rate * (float(bar.bar_hours) if _is_finite_number(bar.bar_hours) and bar.bar_hours > 0 else 1.0)
                bar_gross += bar_funding

        # 2. Execute target rebalance at bar `t` close
        desired_w = 0.0 if stopped_intrabar else sig.target_weight
        delta_w = desired_w - held_w

        if abs(delta_w) > 1e-9:
            is_reduction = abs(desired_w) < abs(held_w) and (desired_w * held_w >= 0.0)
            valid_book = (
                _is_finite_number(bar.bid_px) and _is_finite_number(bar.ask_px)
                and bar.bid_px > 0.0 and bar.ask_px > bar.bid_px
                and _is_finite_number(bar.bid_depth_usd) and _is_finite_number(bar.ask_depth_usd)
            )
            if not valid_book:
                if not is_reduction:
                    rejected_orders += 1
                    delta_w = 0.0
                else:
                    bar_slip += abs(delta_w) * 0.005 * config.cost_mult
                    exec_w = desired_w
                    total_turnover += abs(delta_w)
                    total_trades += 1
            else:
                side = "buy" if delta_w > 0 else "sell"
                exec_px = _round_to_tick(bar.ask_px if side == "buy" else bar.bid_px, config.tick_size, side)
                avail_depth = bar.ask_depth_usd if side == "buy" else bar.bid_depth_usd
                req_usd = abs(delta_w) * max(equity, 1.0)
                max_fill_usd = config.max_depth_participation * max(avail_depth, 0.0)

                if req_usd > max_fill_usd and not is_reduction:
                    fill_usd = max_fill_usd
                    partial_fills += 1
                else:
                    fill_usd = req_usd

                qty = _round_to_lot(fill_usd / max(exec_px, 1e-9), config.lot_size)
                fill_rounded_usd = qty * exec_px
                is_full_close = abs(desired_w) < 1e-12 and abs(held_w) > 0.0

                if fill_rounded_usd < config.min_order_usd and not is_full_close:
                    rejected_orders += 1
                    delta_w = 0.0
                else:
                    actual_delta = (1.0 if delta_w > 0 else -1.0) * (fill_rounded_usd / max(equity, 1.0)) if not is_full_close else delta_w
                    if abs(actual_delta) > abs(delta_w):
                        actual_delta = delta_w
                    hs_bp = ((bar.ask_px - bar.bid_px) / (bar.ask_px + bar.bid_px)) * 1e4
                    fee_bp = config.maker_fee_bp if (config.use_maker_exit and is_reduction and not stopped_intrabar) else config.taker_fee_bp

                    turn = abs(actual_delta)
                    bar_spread = turn * (hs_bp * 1e-4) * config.cost_mult
                    bar_fee = turn * (fee_bp * 1e-4) * config.cost_mult
                    bar_slip = turn * (config.base_slip_bp * 1e-4) * config.cost_mult

                    exec_w = held_w + actual_delta
                    if abs(exec_w) < 1e-12:
                        exec_w = 0.0
                        active_stop = None
                        active_tp = None
                    else:
                        active_stop = sig.stop_px
                        active_tp = sig.take_profit_px
                    total_turnover += turn
                    total_trades += 1

        executed_weights.append(_clean_float(exec_w, 6))
        total_cost = bar_spread + bar_fee + bar_slip + bar_stop_slip
        bar_net = bar_gross - total_cost
        equity *= max(1e-6, 1.0 + bar_net)

        gross_returns.append(_clean_float(bar_gross, 8))
        net_returns.append(_clean_float(bar_net, 8))

        cost_breakdown["spread_cost"] += bar_spread
        cost_breakdown["fee_cost"] += bar_fee
        cost_breakdown["slippage_cost"] += bar_slip
        cost_breakdown["stop_slip_cost"] += bar_stop_slip
        cost_breakdown["funding_pnl"] += bar_funding

    bar_h = float(bars[0].bar_hours) if bars and _is_finite_number(bars[0].bar_hours) and bars[0].bar_hours > 0 else 1.0
    periods_per_year = HOURS_PER_YEAR / bar_h

    return {
        "engine": "liquidation_cascade_rebound",
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "candidate_status": CANDIDATE_STATUS,
        "advisory_only": ADVISORY_ONLY,
        "gross_metrics": _compute_stats(gross_returns, periods_per_year=periods_per_year),
        "net_metrics": _compute_stats(net_returns, periods_per_year=periods_per_year),
        "gross_returns": gross_returns,
        "net_returns": net_returns,
        "held_weights": held_weights,
        "executed_weights": executed_weights,
        "total_trades": int(total_trades),
        "total_turnover": _clean_float(total_turnover, 6),
        "stop_exits": int(stop_exits),
        "partial_fills": int(partial_fills),
        "rejected_orders": int(rejected_orders),
        "final_equity_usd": _clean_float(equity, 2),
        "cost_breakdown": {k: _clean_float(v, 8) for k, v in cost_breakdown.items()},
        "signals_summary": {
            "total_bars": len(signals),
            "rebound_entries": sum(1 for i, s in enumerate(signals) if s.state in ("REBOUND_LONG", "SQUEEZE_FADE_SHORT") and (i == 0 or signals[i - 1].direction == 0)),
            "knife_waits": sum(1 for s in signals if s.state == "CASCADE_ACTIVE_WAIT"),
            "toxic_vetoes": sum(1 for s in signals if s.state == "TOXIC_VETO"),
            "rejected_bars": sum(1 for s in signals if s.state.startswith("REJECT_")),
        },
    }


# ---------------------------------------------------------------------------
# Lookahead Shuffling Test & Deterministic Synthetic Fixture
# ---------------------------------------------------------------------------
def run_lookahead_shuffling_test(
    bars: Sequence[CascadeBar],
    cfg: Optional[CascadeReboundConfig] = None,
    cutoff_idx: Optional[int] = None,
    seed: int = 20261122,
) -> Dict[str, Any]:
    """Shuffle/mutate all bars strictly > cutoff_idx and assert bit-identical signals <= cutoff_idx."""
    config = cfg or CascadeReboundConfig()
    n = len(bars)
    if n < 8:
        raise ValueError("need at least 8 bars for lookahead shuffling test")
    cut = (n // 2) if cutoff_idx is None else int(cutoff_idx)
    if not (2 <= cut < n - 1):
        raise ValueError(f"cutoff_idx must be in [2, {n - 2}], got {cut}")

    base_signals = generate_cascade_rebound_signals(bars, config)
    rng = random.Random(seed)
    tail = list(bars[cut + 1 :])
    rng.shuffle(tail)

    mutated_tail: List[CascadeBar] = []
    for k, b in enumerate(tail):
        orig = bars[cut + 1 + k]
        s = rng.uniform(0.6, 1.6)
        o_px = max(1.0, b.open_px * s)
        c_px = max(1.0, b.close_px * s)
        hi = max(o_px, c_px) * (1.0 + rng.uniform(0.001, 0.03))
        lo = min(o_px, c_px) * (1.0 - rng.uniform(0.001, 0.03))
        mutated_tail.append(
            CascadeBar(
                event_ts_ms=orig.event_ts_ms,
                arrival_ts_ms=orig.arrival_ts_ms,
                symbol=b.symbol,
                open_px=round(o_px, 4),
                high_px=round(hi, 4),
                low_px=round(lo, 4),
                close_px=round(c_px, 4),
                bid_px=round(c_px * 0.9996, 4),
                ask_px=round(c_px * 1.0004, 4),
                oi_base=max(10.0, b.oi_base * rng.uniform(0.5, 1.5)),
                funding_1h=rng.uniform(-0.0004, 0.0004),
                liquidation_vol_usd=b.liquidation_vol_usd * rng.uniform(0.1, 4.0),
                total_vol_usd=max(1000.0, b.total_vol_usd * rng.uniform(0.3, 3.0)),
                bid_depth_usd=max(1000.0, b.bid_depth_usd * rng.uniform(0.2, 3.0)),
                ask_depth_usd=max(1000.0, b.ask_depth_usd * rng.uniform(0.2, 3.0)),
                bar_hours=orig.bar_hours,
            )
        )

    mutated_bars = list(bars[: cut + 1]) + mutated_tail
    mutated_signals = generate_cascade_rebound_signals(mutated_bars, config)

    mismatches = sum(1 for i in range(cut + 1) if base_signals[i] != mutated_signals[i])
    digest = hashlib.sha256(
        dumps_strict_json([s.to_dict() for s in base_signals[: cut + 1]]).encode("utf-8")
    ).hexdigest()[:16]

    return {
        "passed": mismatches == 0,
        "cutoff_idx": cut,
        "checked_prefix_bars": cut + 1,
        "mismatches": mismatches,
        "prefix_sha256_16": digest,
    }


def make_synthetic_cascade_series(
    n_bars: int = 260,
    seed: int = 42,
    symbol: str = "ETH",
) -> List[CascadeBar]:
    """Generate deterministic hourly bars with mechanical liquidation cascades + a toxic informed crash."""
    rng = random.Random(seed)
    bars: List[CascadeBar] = []
    base_ts = 1_735_689_600_000
    hour_ms = 3_600_000

    px = 3_000.0
    oi_base = 100_000.0
    funding = 0.00004

    # Mechanical liquidation cascade anchor bars (long flush followed by Hawkes decay & rebound)
    cascade_starts = {45, 115, 195}
    # Toxic informed crash anchor bar (price drops sharply while OI EXPANDS!)
    toxic_bar = 160

    for t in range(n_bars):
        open_px = px
        ret = rng.gauss(0.0, 0.0045)
        liq_vol = rng.uniform(10_000.0, 60_000.0)
        tot_vol = rng.uniform(1_200_000.0, 2_200_000.0)
        bid_depth = rng.uniform(140_000.0, 210_000.0)
        ask_depth = rng.uniform(140_000.0, 210_000.0)
        spread_frac = 0.0004  # 4 bp full spread

        # Pre-cascade crowding buildup
        for cs in cascade_starts:
            if cs - 6 <= t < cs:
                oi_base *= 1.014
                funding = 0.00018 + rng.uniform(0.0, 0.00005)
                ret += 0.002
            elif t == cs:
                # Peak forced long liquidation cascade bar (knife falling -> MUST NOT enter!)
                ret = -0.042
                oi_base *= 0.925
                liq_vol = 2_400_000.0
                tot_vol = 6_000_000.0
                funding = 0.00012
                bid_depth = 55_000.0
                ask_depth = 220_000.0
                spread_frac = 0.0042  # 42 bp blown-out spread
            elif t == cs + 1:
                # Secondary aftershock (still elevated Hawkes intensity -> wait!)
                ret = -0.014
                oi_base *= 0.965
                liq_vol = 650_000.0
                tot_vol = 3_200_000.0
                funding = 0.00005
                bid_depth = 120_000.0
                ask_depth = 170_000.0
                spread_frac = 0.0022
            elif t == cs + 2:
                # Exhaustion confirmed: Hawkes decayed, OI flushed, funding compressed, bids replenished
                ret = 0.004
                oi_base *= 0.995
                liq_vol = 30_000.0
                tot_vol = 1_600_000.0
                funding = -0.00002
                bid_depth = 290_000.0
                ask_depth = 160_000.0
                spread_frac = 0.0007
            elif cs + 3 <= t <= cs + 6:
                # Post-flush mechanical rebound with realistic noise
                ret = 0.009 + rng.gauss(0.0, 0.0035)
                oi_base *= 1.003
                funding = 0.00002

        if t == toxic_bar:
            # Informed fundamental crash: sharp drop + RISING OI -> MUST trigger TOXIC_VETO!
            ret = -0.045
            oi_base *= 1.045
            liq_vol = 900_000.0
            tot_vol = 5_000_000.0
            bid_depth = 80_000.0
            ask_depth = 240_000.0
            spread_frac = 0.0028

        close_px = max(100.0, open_px * (1.0 + ret))
        wick_up = abs(rng.gauss(0.002, 0.001))
        wick_dn = abs(rng.gauss(0.002, 0.001))
        high_px = max(open_px, close_px) * (1.0 + wick_up)
        low_px = min(open_px, close_px) * (1.0 - wick_dn)

        ev_ts = base_ts + t * hour_ms
        arr_ts = ev_ts + 180

        bars.append(
            CascadeBar(
                event_ts_ms=ev_ts,
                arrival_ts_ms=arr_ts,
                symbol=symbol,
                open_px=round(open_px, 2),
                high_px=round(high_px, 2),
                low_px=round(low_px, 2),
                close_px=round(close_px, 2),
                bid_px=round(close_px * (1.0 - 0.5 * spread_frac), 2),
                ask_px=round(close_px * (1.0 + 0.5 * spread_frac), 2),
                oi_base=round(oi_base, 2),
                funding_1h=round(funding, 8),
                liquidation_vol_usd=round(liq_vol, 2),
                total_vol_usd=round(tot_vol, 2),
                bid_depth_usd=round(bid_depth, 2),
                ask_depth_usd=round(ask_depth, 2),
                bar_hours=1.0,
            )
        )
        px = close_px
        funding = 0.85 * funding + 0.15 * 0.000025

    return bars


# ===========================================================================
# Wave 33-C opt-in infrastructure overlay (Lane A: offline, advisory, PAPER_SHADOW_ONLY)
# ---------------------------------------------------------------------------
# Nothing below places, signs, routes or cancels an order, and nothing here is imported by the live
# money path. The helper is opt-in (no existing function in this module changed), self-contained
# (stdlib only, zero `apex.live.*` import) and fail-closed: a missing (under `strict`), stale,
# future-dated, non-finite or `bool` telemetry block blocks risk-ADDING requests. `reduce_only`,
# `HALT`, `FLATTEN` and the other exit actions bypass every gate unconditionally. Rates, fees and bp
# thresholds are exact `Decimal`; see the helper docstring for the module-specific telemetry blocks.
# ===========================================================================
from decimal import Decimal as _W33_N, InvalidOperation as _W33InvalidOp  # noqa: E402

WAVE33_OVERLAY_SCHEMA = "apex.wave33c.liquidation_cascade_rebound.v1"
WAVE33_OVERLAY_EXECUTION_MODE = "PAPER_SHADOW_ONLY"
WAVE33_OVERLAY_LIVE_ORDER_CAPABLE = False

_W33_ZERO = _W33_N("0")
_W33_ONE = _W33_N("1")
_W33_MAX_AGE_MS = 3_600_000
_W33_MAX_TS_MS = 253_402_300_799_999  # 9999-12-31T23:59:59.999Z
_W33_MAX_ABS = _W33_N("1e15")  # bound on any parsed number: keeps later arithmetic from overflowing
_W33_EXIT_ACTIONS = frozenset({"HALT", "FLATTEN", "REDUCE_ONLY", "REDUCE", "CLOSE", "EXIT"})


def _w33_val(value):
    """Strict finite `Decimal` or None: `bool`, None, NaN, +/-Inf and non-numeric input all fail closed."""
    if value is None or isinstance(value, bool):
        return None
    try:
        if isinstance(value, _W33_N):
            out = value
        elif isinstance(value, int):
            out = _W33_N(value)
        elif isinstance(value, float):
            out = _W33_N(repr(value))
        elif isinstance(value, str):
            text = value.strip()
            if not text or len(text) > 64:
                return None
            out = _W33_N(text)
        else:
            return None
    except (_W33InvalidOp, ValueError):
        return None
    return out if out.is_finite() and out.copy_abs() <= _W33_MAX_ABS else None


def _w33_get(obj, key, default=None):
    """Read `key` from a mapping, or the attribute of that name from an object; never raises."""
    getter = getattr(obj, "get", None)
    if callable(getter):
        try:
            return getter(key, default)
        except (TypeError, ValueError):
            return default
    return getattr(obj, key, default)


def _w33_is_map(obj):
    return callable(getattr(obj, "get", None)) and callable(getattr(obj, "keys", None))


def _w33_ts(value):
    """Strict integer epoch-ms or None (no `bool`, no floats, bounded)."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if 0 <= value <= _W33_MAX_TS_MS else None


def _w33_check_age(max_age_ms):
    if isinstance(max_age_ms, bool) or not isinstance(max_age_ms, int) or max_age_ms <= 0:
        raise ValueError("max_age_ms must be a positive int (milliseconds)")
    return max_age_ms


def _w33_block(ctx, name, now_ms, max_age_ms, strict, reasons):
    """The named telemetry block when present and fresh. A stale / future-dated / un-stamped block is a
    fail-closed reason; a missing one is a reason only under `strict`."""
    block = _w33_get(ctx, name)
    tag = name.upper()
    if block is None:
        if strict:
            reasons.append("W33_MISSING_" + tag)
        return None
    ts = _w33_ts(_w33_get(block, "ts_ms")) if _w33_is_map(block) else None
    if ts is None or now_ms is None or ts > now_ms or now_ms - ts > max_age_ms:
        reasons.append("W33_STALE_OR_INVALID_" + tag)
        return None
    return block


def _w33_risk_reducing(ctx):
    """True for `reduce_only=True` (a strict bool) or an exit action: such requests are never gated."""
    if _w33_get(ctx, "reduce_only") is True:
        return True
    action = _w33_get(ctx, "action")
    return isinstance(action, str) and action.strip().upper() in _W33_EXIT_ACTIONS


def _w33_symbol(signal, ctx):
    for src in (ctx, signal):
        for key in ("symbol", "pair"):
            value = _w33_get(src, key)
            if isinstance(value, str) and value.strip():
                return value.strip().upper()
    return None


def _w33_safety_vetoes(ctx, symbol, now_ms, max_age_ms, strict):
    """O4 manipulation-radar self-defence (no hold in an attacked market), Drift hard-block and the
    Kamino 0 bp flash-fee refusal. Returns fail-closed reasons for a risk-adding request."""
    reasons = []
    if strict and symbol is None:
        reasons.append("W33_MISSING_SYMBOL")
    o4 = _w33_block(ctx, "o4", now_ms, max_age_ms, strict, reasons)
    if o4 is not None:
        symbols = _w33_get(o4, "symbols")
        if not isinstance(symbols, (list, tuple, set, frozenset)) or not all(isinstance(s, str) for s in symbols):
            reasons.append("W33_INVALID_O4")
        elif symbol is not None and symbol in {s.strip().upper() for s in symbols}:
            reasons.append("W33_O4_APEX_SELF_DEFENCE_NO_HOLD")
    for key in ("venue", "flash_lender"):
        name = _w33_get(ctx, key)
        if isinstance(name, str) and "drift" in name.strip().lower():
            reasons.append("W33_DRIFT_PROTOCOL_HARD_BLOCKED")
            break
    lender = _w33_get(ctx, "flash_lender")
    if isinstance(lender, str) and "kamino" in lender.strip().lower():
        fee = _w33_val(_w33_get(ctx, "flash_fee_bp"))
        if fee is None or fee < _W33_ONE:
            reasons.append("W33_KAMINO_ZERO_BP_REFUSED")
    return reasons


def _w33_opt(src, key, default):
    """Optional numeric field: a missing key takes `default`, a present-but-invalid one returns None."""
    raw = _w33_get(src, key)
    return default if raw is None else _w33_val(raw)


def _w33_result(module, symbol, risk_reducing, reasons, multiplier, components, **extra):
    """Uniform decision record. Any reason blocks a risk-adding request (size 0); risk reductions pass at 1."""
    reasons = () if risk_reducing else tuple(dict.fromkeys(reasons))
    allowed = not reasons
    if risk_reducing:
        size = _W33_ONE
    elif not allowed:
        size = _W33_ZERO
    else:
        size = min(max(multiplier, _W33_ZERO), _W33_ONE)
    out = {
        "schema": WAVE33_OVERLAY_SCHEMA,
        "module": module,
        "execution_mode": WAVE33_OVERLAY_EXECUTION_MODE,
        "live_order_capable": WAVE33_OVERLAY_LIVE_ORDER_CAPABLE,
        "symbol": symbol,
        "risk_reducing": risk_reducing,
        "allowed": allowed,
        "size_multiplier": size,
        "reasons": reasons,
        "components": components,
    }
    out.update(extra)
    return out


def _w33_scaled_weight(signal, size):
    """`target_weight` x `size` as a float (the module's own signal field type), or None if unreadable."""
    weight = _w33_val(_w33_get(signal, "target_weight"))
    return None if weight is None else float(weight * size)

_W33_O2_MIN_CLUSTER_USD = _W33_N("1000000")  # O2_MIN_CLUSTER_USD: what counts as a dense liquidation cluster


def apply_wave33_infra_overlay(signal, context=None, *, strict=False, max_age_ms=_W33_MAX_AGE_MS):
    """Opt-in Wave 33 overlay for a `CascadeSignal`. Pure and advisory: returns a decision record (it never
    mutates `signal` and places nothing).

    The rebound is a FADE of the cascade, and C244 measured that cascades continue. `context["o2"]` (the O2 HL
    liquidation map: `active` strict bool, `cluster_usd`, optional `min_cluster_usd`, default 1,000,000) vetoes a
    rebound while a cascade is still running into a dense cluster; the record then names
    `cascade_follow_direction` (the opposite side) as a shadow hand-off, never an order.
    Also: `o4`, `venue`, `flash_lender`, `flash_fee_bp` for the O4 / Drift / Kamino 0 bp safety vetoes.
    Bad blocks fail closed, missing ones only under `strict`. A flat signal (`direction == 0`),
    `reduce_only=True` or an exit `action` (HALT, FLATTEN, ...) is never gated."""
    max_age_ms = _w33_check_age(max_age_ms)
    ctx = {} if context is None else context
    symbol = _w33_symbol(signal, ctx)
    direction = _w33_get(signal, "direction")
    flat = isinstance(direction, int) and not isinstance(direction, bool) and direction == 0
    if flat or _w33_risk_reducing(ctx):
        return _w33_result("liquidation_cascade_rebound", symbol, True, (), _W33_ONE, {})
    now_ms = _w33_ts(_w33_get(ctx, "now_ms"))
    reasons = _w33_safety_vetoes(ctx, symbol, now_ms, max_age_ms, strict)
    if isinstance(direction, bool) or direction not in (1, -1):
        reasons.append("W33_INVALID_DIRECTION")
    comps = {}
    follow = None
    o2 = _w33_block(ctx, "o2", now_ms, max_age_ms, strict, reasons)
    if o2 is not None:
        active = _w33_get(o2, "active")
        cluster = _w33_val(_w33_get(o2, "cluster_usd"))
        floor = _w33_opt(o2, "min_cluster_usd", _W33_O2_MIN_CLUSTER_USD)
        if not isinstance(active, bool) or cluster is None or cluster < _W33_ZERO or floor is None or floor <= _W33_ZERO:
            reasons.append("W33_INVALID_O2")
        else:
            dense = active and cluster >= floor
            comps["o2"] = {"active": active, "cluster_usd": cluster, "min_cluster_usd": floor, "dense_cascade": dense}
            if dense:
                reasons.append("W33_O2_CASCADES_CONTINUE_C244")
                if direction in (1, -1):
                    follow = -direction
    res = _w33_result("liquidation_cascade_rebound", symbol, False, reasons, _W33_ONE, comps,
                      cascade_follow_direction=follow)
    res["adjusted_target_weight"] = _w33_scaled_weight(signal, res["size_multiplier"])
    return res
