"""APEX Wave 13 Engine #3 — Intraday High-Breadth Multi-Timeframe (5m/15m/1h) Alpha Engine.

================================================================================
FORMAL MATHEMATICAL SPECIFICATION (docs/GROUND_TRUTH.md §0, §1, §2, §4, §6)
================================================================================

1. Economic Foundation — Grinold's Fundamental Law of Active Management
   Grinold (1989) and Clarke-de Silva-Thorley (2002) express the annualized
   Information Ratio (IR) of an active portfolio as:

       IR = TC * IC * sqrt(BR_eff)

   where:
     * IC     = Information Coefficient (causal correlation between lagged
                forecast score s_{t-1} and realized next-bar return r_t).
     * TC     = Transfer Coefficient capturing implementation friction from
                cost-gating, deadband holding, and risk/depth caps.
     * BR_eff = Effective independent annual breadth (number of orthogonal,
                cost-clearing active bets per 365-day crypto year).

   A daily (1x/day) sleeve has at most 365 raw decision slots per year. Moving
   four structurally orthogonal micro-signals onto an intraday multi-timeframe
   cadence (5m / 15m / 1h) multiplies raw annual decision frequency by 24x-288x
   and expands effective independent annual breadth BR_eff by 6x-12x relative
   to a daily strategy:

       BR_eff = N_eff_bets_ann * ENB_signals * clamp((1 - rho_1) / (1 + rho_1), 0.15, 1.50)

   where `ENB_signals = (sum_k |a_k|)^2 / sum_k a_k^2` measures orthogonal
   sub-signal dispersion and `rho_1` is the lag-1 autocorrelation of active bar
   returns.

   CRITICAL COST DISCIPLINE: Intraday breadth destroys capital if turnover is
   unbounded. Every trade MUST pass BOTH:
     (a) Cost-Gated Edge Hurdle:
           expected_edge_bp > edge_to_cost_ratio * total_round_trip_cost_bp
     (b) Turnover Deadband (No-Trade Zone):
           |target_weight - current_weight| >= min_rebalance_delta
         (risk-reducing flattens and fail-closed halts are NEVER blocked).

2. Open-Labelled Bar Convention & Strict Clock Domains (GROUND_TRUTH.md §0.2, §2)
   - Every bar carries explicit UTC integer millisecond timestamps:
       * `bar_open_ts_ms`  : bar open instant (open-labelled convention).
       * `bar_duration_ms` : exact bar length (e.g. 300_000 for 5m, 900_000
                             for 15m, 3_600_000 for 1h).
       * `bar_close_ts_ms` = `bar_open_ts_ms + bar_duration_ms`.
       * `arrival_ts_ms`   : local receipt timestamp (`arrival_ts_ms >= bar_close_ts_ms`).
       * `decision_ts_ms`  : evaluation clock (defaults to `arrival_ts_ms`).
   - A bar stamped `t` of duration `dt` is usable ONLY once `t + dt <= arrival_ts_ms <= decision_ts_ms`
     and `decision_ts_ms - (t + dt) <= max_bar_staleness_ms`.
   - Strict >= 1-bar execution lag:
       * Signal `S_t` is computed at close of bar `t` using strictly `bars[0..t]`.
       * `S_t` executes at the OPEN of bar `t + 1` (never contemporaneous with
         bar `t`'s own return, never at mid!).
       * Bar `t` realizes:
           1) Inter-bar gap on prior held weight `w_{t-1}`: `w_{t-1} * (open_t - close_{t-1}) / close_{t-1}`
           2) Rebalance at `open_t` from `w_{t-1}` toward `S_{t-1}.target_weight`
              crossing executable half-spread + maker/taker blended fee +
              latency slippage, rounded conservatively to tick & lot, enforcing
              `$10` minimum notional and depth-capped partial fills.
           3) Intrabar return on new weight `w_t`: `w_t * (close_t - open_t) / open_t`
           4) Hourly funding settlement `-w_t * funding_rate_1h` ONLY when
              `bar_close_ts_ms` lands on a whole UTC hour boundary (Hyperliquid
              hourly clock; long pays positive rate, short receives).
   - Fail-closed invariants:
       * Non-finite (`NaN`/`Inf`), non-positive prices, crossed books (`ask <= bid`),
         unclosed bars, unarrived data, or stale timestamps fail closed (`score = 0.0`).
       * Non-monotonic or invalid timestamps trigger `UNKNOWN_TIMESTAMP_HALT`
         (flattening target exposure to `0.0` fail-closed).

3. Four Orthogonal Intraday Causal Sub-Signals (Zero Lookahead)
   (1) Multi-Timeframe Vol-Normalized Breakout (`score_intraday_breakout_causal`):
       Causal Donchian breakout + EWMA-slope confluence across 15m, 1h, and 4h
       rolling horizons derived purely from `bars[0..t]` (channel bounds strictly
       lagged `< t`), gated by causal volatility expansion (`sigma_fast / sigma_slow`)
       and strictly lagged volume participation (`vol_t / EMA_{t-1}(vol)`).
   (2) Cross-Venue Lead-Lag Impulse (`score_lead_lag_impulse_causal`):
       Causal lagged price-discovery impulse from liquid reference venue (e.g.
       Binance perp) to follower venue (e.g. Hyperliquid perp):
         impulse_t = (r_ref(t) - r_fol(t)) + 0.5 * (log(ref_t / fol_t) - basis_ema_{t-1})
       Explicitly penalized by transport latency `latency_ms = ref_arrival - ref_event`:
         decay = exp(-latency_ms / half_life_ms) * exp(-extra_age_ms / age_decay_ms)
       and rejected fail-closed (`0.0`) if unarrived, negative latency, or stale
       (`latency_ms > max_lead_lag_latency_ms` or `ref_age_ms > max_ref_staleness_ms`).
   (3) Hourly / 8h Funding-Settlement Boundary Reversion
       (`score_funding_boundary_reversion_causal`):
       Normalizes venue funding to annualized 365-day rate `r * (24 / h) * 365`.
       Active ONLY around settlement boundaries when `|f_ann| >= funding_extreme_ann`:
         * Pre-settlement (`HH:50-HH:59` UTC on settlement hour): trades against
           crowded payers into the settlement print (`-sign(f)`), pricing both
           settlement carry and pre-settlement drift.
         * Post-settlement (`HH:00-HH:15` UTC immediately after settlement):
           captures post-print mean-reversion snap-back opposite to the
           pre-settlement crowding dislocation, strictly cost-gated.
   (4) Contagion-Gated Overshoot Rebound (`score_intraday_overshoot_causal`):
       Fast 5m/15m forced-liquidation exhaustion rebound requiring volatility-
       normalized overshoot, liquidation volume confirmation, directional
       alignment with signed liquidation imbalance, and spread/depth normalization.
       HARD HAWKES VETO: Strictly returns `0.0` whenever contagion is accelerating
       (`contagion_slope > 0`) OR intensity is elevated (`hawkes_score >= 0.75`)
       — never catches a falling knife!

4. Constitutional & Research Safety Boundaries
   - `EXECUTION_MODE = "PAPER_SHADOW_ONLY"`
   - `LIVE_ORDER_CAPABLE = False` (`live_order_capable = False`)
   - `CANDIDATE_STATUS = "UNREGISTERED_RESEARCH_CANDIDATE"`
   - `FEE_SCHEDULE_VERIFIED = False` (base-tier HL 4.5/1.5 bp, Binance 5.0/2.0 bp
     per docs/GROUND_TRUTH.md §1.1-1.2; unverified live fee tiers).
   - Pure Python stdlib ONLY. Zero network calls, zero file I/O, zero secret
     reads. Raises `PermissionError` fail-closed on any `live=True` request.
   - Strict RFC-8259 JSON serialization (`allow_nan=False`).
================================================================================
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone
from decimal import Decimal, ROUND_FLOOR
import hashlib
import itertools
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
live_order_capable: bool = False  # lowercase alias for telemetry/contract checks
CANDIDATE_STATUS: str = "UNREGISTERED_RESEARCH_CANDIDATE"
ADVISORY_ONLY: bool = True
FEE_SCHEDULE_VERIFIED: bool = False  # docs/GROUND_TRUTH.md §1.1-1.2

# Firm-wide statistical skepticism constants (docs/GROUND_TRUTH.md §5; read-only mirror)
FIRM_REGISTRY_TRIALS: int = REGISTRY_TRIALS
FIRM_SR_SD: float = 0.91
EULER_GAMMA: float = 0.5772156649015329
DAYS_PER_YEAR: float = 365.0
HOURS_PER_YEAR: float = 8760.0
MS_PER_MINUTE: int = 60_000
MS_PER_HOUR: int = 3_600_000
MS_PER_DAY: int = 86_400_000
MIN_ORDER_USD_DEFAULT: float = 10.0  # docs/GROUND_TRUTH.md §1.1
VALID_FUNDING_INTERVALS_H: Tuple[int, ...] = (1, 4, 8)

SUBSIGNAL_NAMES: Tuple[str, ...] = (
    "intraday_breakout",
    "lead_lag_impulse",
    "funding_boundary_reversion",
    "intraday_overshoot",
)

# Venue base-tier schedules (bp, unverified live tiers per docs/GROUND_TRUTH.md §1.1-1.2)
VENUE_FEE_SCHEDULE_BP: Mapping[str, Mapping[str, Any]] = {
    "hyperliquid": {
        "taker_bp": 4.5,
        "maker_bp": 1.5,
        "default_interval_h": 1,
        "fee_schedule_verified": False,
    },
    "binance": {
        "taker_bp": 5.0,
        "maker_bp": 2.0,
        "default_interval_h": 8,
        "fee_schedule_verified": False,
    },
}

DEFAULT_AUM_TIERS_USD: Tuple[float, ...] = (
    100_000.0,
    500_000.0,
    1_000_000.0,
    5_000_000.0,
    10_000_000.0,
    25_000_000.0,
    50_000_000.0,
    100_000_000.0,
    250_000_000.0,
)

DEFAULT_COST_STRESS_MULTS: Tuple[float, ...] = (1.0, 1.5, 2.0, 3.0)


# ---------------------------------------------------------------------------
# Pure Helpers — Finite Math, Rounding, Serialization, Statistical Rigor
# ---------------------------------------------------------------------------
def enforce_paper_shadow_only(live: bool = False, cfg: Optional["IntradayBreadthConfig"] = None) -> None:
    """Fail-closed guard refusing live execution or non-paper modes."""
    if live:
        raise PermissionError(
            "intraday_breadth_engine is strictly PAPER_SHADOW_ONLY "
            "(live_order_capable=False); live=True is forbidden."
        )
    if cfg is not None:
        if cfg.live_order_capable or cfg.execution_mode != EXECUTION_MODE:
            raise PermissionError(
                "IntradayBreadthConfig must remain execution_mode='PAPER_SHADOW_ONLY' "
                "and live_order_capable=False."
            )


def _is_finite_number(val: Any) -> bool:
    if isinstance(val, bool) or val is None:
        return False
    try:
        return math.isfinite(float(val))
    except (TypeError, ValueError):
        return False


def _is_valid_ts_ms(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool) and val >= 0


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
    """Recursively sanitize structures to strict RFC-8259 JSON-safe primitives."""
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
    """Serialize strictly under RFC-8259 (`allow_nan=False`)."""
    return json.dumps(to_json_safe(obj), allow_nan=False, sort_keys=True)


def _clamp(val: float, lo: float, hi: float) -> float:
    return lo if val < lo else (hi if val > hi else val)


def _sign(val: float) -> float:
    if val > 1e-12:
        return 1.0
    if val < -1e-12:
        return -1.0
    return 0.0


def round_to_tick(price: float, tick_size: float, side: str) -> float:
    """Round price conservatively against the trader (ceil on buy, floor on sell)."""
    if not _is_finite_number(price) or price <= 0.0:
        raise ValueError(f"price must be finite > 0, got {price!r}")
    if not _is_finite_number(tick_size) or tick_size <= 0.0:
        raise ValueError(f"tick_size must be finite > 0, got {tick_size!r}")
    steps = float(price) / float(tick_size)
    s = side.lower()
    if s == "buy":
        rounded = math.ceil(steps - 1e-12) * float(tick_size)
    elif s == "sell":
        rounded = math.floor(steps + 1e-12) * float(tick_size)
    else:
        raise ValueError(f"side must be 'buy' or 'sell', got {side!r}")
    return max(float(tick_size), round(rounded, 10))


def round_to_lot(qty: float, lot_size: float) -> float:
    """Floor base quantity to venue lot step using exact Decimal arithmetic (idempotent, never rounds up)."""
    if not _is_finite_number(qty) or qty < 0.0:
        raise ValueError(f"qty must be finite >= 0, got {qty!r}")
    if not _is_finite_number(lot_size) or lot_size <= 0.0:
        raise ValueError(f"lot_size must be finite > 0, got {lot_size!r}")
    q_dec = Decimal(str(float(qty)))
    l_dec = Decimal(str(float(lot_size)))
    steps = (q_dec / l_dec).to_integral_value(rounding=ROUND_FLOOR)
    return max(0.0, round(float(steps * l_dec), 10))


def annualize_funding_rate(rate_per_interval: float, interval_h: int) -> float:
    """Normalize funding rate to 365-day annualized rate on its venue clock."""
    if not _is_finite_number(rate_per_interval):
        raise ValueError(f"non-finite funding rate: {rate_per_interval!r}")
    if isinstance(interval_h, bool) or int(interval_h) not in VALID_FUNDING_INTERVALS_H:
        raise ValueError(f"interval_h must be in {VALID_FUNDING_INTERVALS_H}, got {interval_h!r}")
    return float(rate_per_interval) * (24.0 / float(int(interval_h))) * DAYS_PER_YEAR


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(float(x) / math.sqrt(2.0)))


def _norm_ppf(p: float) -> float:
    """Acklam rational inverse normal CDF + one Halley polish step (pure stdlib)."""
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


def compute_deflated_sharpe_stats(
    returns: Sequence[float],
    periods_per_year: float,
    trials: int = FIRM_REGISTRY_TRIALS,
    sr_sd: float = FIRM_SR_SD,
) -> Dict[str, float]:
    """Compute Sharpe, Sortino, MaxDD, Calmar, PSR, and Bailey-Lopez de Prado DSR."""
    n = len(returns)
    ppy = float(periods_per_year)
    if n < 2 or not math.isfinite(ppy) or ppy <= 0.0:
        return {
            "n_bars": float(n),
            "cumulative_return": 0.0,
            "annualized_return": 0.0,
            "annualized_vol": 0.0,
            "sharpe": 0.0,
            "sortino": 0.0,
            "max_drawdown": 0.0,
            "calmar": 0.0,
            "skewness": 0.0,
            "kurtosis": 3.0,
            "psr": 0.5,
            "dsr": 0.0,
            "sr_star_annualized": 0.0,
            "trials": float(max(int(trials), 1)),
            "firm_sr_sd": _clean_float(sr_sd, 4),
        }

    vals = [float(r) for r in returns]
    mu = sum(vals) / n
    var = sum((r - mu) ** 2 for r in vals) / (n - 1)
    sd = math.sqrt(max(var, 0.0))
    down_sd = math.sqrt(sum(min(0.0, r) ** 2 for r in vals) / n)

    eq = 1.0
    peak = 1.0
    max_dd = 0.0
    for r in vals:
        eq *= max(1e-9, 1.0 + r)
        if eq > peak:
            peak = eq
        dd = (peak - eq) / peak if peak > 0.0 else 0.0
        if dd > max_dd:
            max_dd = dd

    cum_ret = eq - 1.0
    # Annualized arithmetic & geometric-safe return (clamped exponent to avoid overflow on tiny windows)
    years = max(n / ppy, 1e-6)
    if eq > 1e-9 and years >= 0.02:
        log_ann = math.log(eq) / years
        ann_ret = math.expm1(_clamp(log_ann, -10.0, 5.0))
    else:
        ann_ret = mu * ppy
    ann_vol = sd * math.sqrt(ppy)
    sr_bar = mu / sd if sd > 1e-12 else 0.0
    sharpe = sr_bar * math.sqrt(ppy)
    sortino = (mu / down_sd) * math.sqrt(ppy) if down_sd > 1e-12 else 0.0
    calmar = (ann_ret / max_dd) if max_dd > 1e-9 else (ann_ret * 10.0 if ann_ret > 0.0 else 0.0)

    if sd > 1e-12 and n >= 4:
        m2 = sum((r - mu) ** 2 for r in vals) / n
        m3 = sum((r - mu) ** 3 for r in vals) / n
        m4 = sum((r - mu) ** 4 for r in vals) / n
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
        sr_star_ann = float(sr_sd) * ((1.0 - EULER_GAMMA) * z1 + EULER_GAMMA * z2)
    sr_star_bar = sr_star_ann / math.sqrt(ppy)
    dsr = _norm_cdf((sr_bar - sr_star_bar) / sr_se) if sr_se > 1e-12 else 0.0

    return {
        "n_bars": float(n),
        "cumulative_return": _clean_float(cum_ret, 6),
        "annualized_return": _clean_float(ann_ret, 6),
        "annualized_vol": _clean_float(ann_vol, 6),
        "sharpe": _clean_float(sharpe, 4),
        "sortino": _clean_float(sortino, 4),
        "max_drawdown": _clean_float(max_dd, 6),
        "calmar": _clean_float(calmar, 4),
        "skewness": _clean_float(skew, 4),
        "kurtosis": _clean_float(kurt, 4),
        "psr": _clean_float(psr, 4),
        "dsr": _clean_float(dsr, 4),
        "sr_star_annualized": _clean_float(sr_star_ann, 4),
        "trials": float(t_eff),
        "firm_sr_sd": _clean_float(sr_sd, 4),
    }


def _pearson_corr(xs: Sequence[float], ys: Sequence[float]) -> float:
    n = min(len(xs), len(ys))
    if n < 3:
        return 0.0
    mx = sum(xs[:n]) / n
    my = sum(ys[:n]) / n
    num = 0.0
    dx2 = 0.0
    dy2 = 0.0
    for i in range(n):
        dx = xs[i] - mx
        dy = ys[i] - my
        num += dx * dy
        dx2 += dx * dx
        dy2 += dy * dy
    denom = math.sqrt(max(dx2 * dy2, 0.0))
    return _clamp(num / denom, -1.0, 1.0) if denom > 1e-12 else 0.0


# ---------------------------------------------------------------------------
# Data Contracts & Configuration
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class IntradayBar:
    """Single open-labelled intraday perp market + cross-venue + funding + Hawkes bar."""

    bar_open_ts_ms: int
    bar_duration_ms: int
    arrival_ts_ms: int
    symbol: str
    open_px: float
    high_px: float
    low_px: float
    close_px: float
    bid_px: float
    ask_px: float
    volume_usd: float
    bid_depth_usd: float
    ask_depth_usd: float
    ref_venue_close_px: float
    ref_venue_event_ts_ms: int
    ref_venue_arrival_ts_ms: int
    funding_rate_1h: float
    funding_interval_h: int = 1
    liquidation_usd: float = 0.0
    signed_liq_imbalance: float = 0.0  # [-1, +1]: -1 long liqs (sell flush), +1 short liqs (squeeze)
    hawkes_score: float = 0.0          # [0, 1] causal Hawkes contagion intensity
    contagion_slope: float = 0.0       # causal d(hawkes_score)/dt (> 0 = accelerating -> VETO!)
    open_bid_px: Optional[float] = None
    open_ask_px: Optional[float] = None
    open_bid_depth_usd: Optional[float] = None
    open_ask_depth_usd: Optional[float] = None
    decision_ts_ms: Optional[int] = None

    @property
    def bar_close_ts_ms(self) -> int:
        return int(self.bar_open_ts_ms) + int(self.bar_duration_ms)


@dataclass(frozen=True)
class IntradayBreadthConfig:
    """Configuration for APEX Wave 13 Engine #3 (Intraday High-Breadth Engine)."""

    execution_mode: str = EXECUTION_MODE
    live_order_capable: bool = LIVE_ORDER_CAPABLE
    fee_schedule_verified: bool = FEE_SCHEDULE_VERIFIED

    # Clock & staleness boundaries
    max_bar_staleness_ms: int = 30_000
    max_lead_lag_latency_ms: int = 4_000
    max_ref_staleness_ms: int = 20_000
    lead_lag_half_life_ms: float = 1_500.0
    lead_lag_age_decay_ms: float = 10_000.0

    # Sub-Signal 1: Multi-timeframe vol-normalized breakout (15m / 1h / 4h)
    breakout_min_vol_expansion: float = 1.08
    breakout_min_volume_ratio: float = 1.15
    breakout_vol_floor_ratio: float = 0.85
    breakout_edge_vol_mult: float = 0.42

    # Sub-Signal 2: Cross-venue lead-lag impulse
    lead_lag_min_z: float = 2.25
    lead_lag_capture_frac: float = 0.55

    # Sub-Signal 3: Hourly / 8h funding-settlement boundary reversion
    funding_extreme_ann: float = 0.30          # 30% annualized (~3.4 bp/h)
    funding_pre_start_min: int = 50            # HH:50-HH:59 UTC
    funding_pre_end_min: int = 59
    funding_post_start_min: int = 0            # HH:00-HH:15 UTC (post-print snapback)
    funding_post_end_min: int = 15
    funding_snapback_frac: float = 0.55

    # Sub-Signal 4: Contagion-gated overshoot rebound
    hawkes_veto_threshold: float = 0.75        # HARD VETO if hawkes_score >= 0.75 or slope > 0
    overshoot_min_z: float = 1.85
    overshoot_min_liq_ratio: float = 0.035
    overshoot_max_spread_bp: float = 28.0
    overshoot_min_replenish_ratio: float = 0.90
    overshoot_rebound_frac: float = 0.38

    # Combiner: Causal inverse-vol risk parity, cost-gating & deadband
    sub_vol_ewma_alpha: float = 0.08
    sub_vol_floor: float = 0.0015
    min_sub_weight: float = 0.12
    max_sub_weight: float = 0.45
    active_signal_gain: float = 1.65
    max_gross_weight: float = 0.65
    edge_to_cost_ratio: float = 1.65           # MUST satisfy edge > ratio * round_trip_cost
    min_rebalance_delta: float = 0.14          # Turnover deadband / no-trade zone
    max_hold_bars: int = 8                     # Fast intraday time-decay exit horizon

    # Execution realism (Hyperliquid base tier defaults, unverified)
    taker_fee_bp: float = 4.5
    maker_fee_bp: float = 1.5
    maker_share: float = 0.0                   # 0.0 = 100% conservative HL 4.5 bp taker
    base_slippage_bp: float = 1.2
    latency_slip_bp_per_sec: float = 1.5
    cost_mult: float = 1.0
    tick_size: float = 0.01
    lot_size: float = 0.001
    min_order_usd: float = MIN_ORDER_USD_DEFAULT
    max_depth_participation: float = 0.25

    # Risk guardrails (fail-closed)
    max_drawdown_halt: float = 0.15

    # Almgren-Chriss AUM capacity scaling defaults (multi-asset liquid perp universe ADV)
    effective_adv_usd: float = 5_000_000_000.0
    impact_y_temp: float = 0.35
    impact_y_perm: float = 0.15
    target_sharpe_breakeven: float = 1.0

    def __post_init__(self) -> None:
        if self.execution_mode != EXECUTION_MODE or self.live_order_capable:
            raise PermissionError(
                "IntradayBreadthConfig is PAPER_SHADOW_ONLY (live_order_capable=False)."
            )
        if not _is_finite_number(self.cost_mult) or self.cost_mult <= 0.0:
            raise ValueError(f"cost_mult must be finite > 0, got {self.cost_mult!r}")
        if not _is_finite_number(self.maker_share) or not (0.0 <= self.maker_share <= 1.0):
            raise ValueError(f"maker_share must be in [0, 1], got {self.maker_share!r}")
        if not _is_finite_number(self.edge_to_cost_ratio) or self.edge_to_cost_ratio <= 0.0:
            raise ValueError(f"edge_to_cost_ratio must be > 0, got {self.edge_to_cost_ratio!r}")
        if not _is_finite_number(self.min_rebalance_delta) or self.min_rebalance_delta < 0.0:
            raise ValueError(f"min_rebalance_delta must be >= 0, got {self.min_rebalance_delta!r}")
        if not _is_finite_number(self.max_gross_weight) or not (0.0 < self.max_gross_weight <= 2.0):
            raise ValueError(f"max_gross_weight must be in (0, 2.0], got {self.max_gross_weight!r}")
        if not _is_finite_number(self.hawkes_veto_threshold) or not (0.0 < self.hawkes_veto_threshold <= 1.0):
            raise ValueError(f"hawkes_veto_threshold must be in (0, 1], got {self.hawkes_veto_threshold!r}")


@dataclass(frozen=True)
class SubSignalReading:
    """Single causal bar output from one of the 4 orthogonal intraday sub-signals."""

    bar_index: int
    bar_open_ts_ms: int
    bar_close_ts_ms: int
    signal_name: str
    score: float
    expected_edge_bp: float
    valid: bool
    veto_reason: str
    diagnostics: Mapping[str, float]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "bar_index": int(self.bar_index),
            "bar_open_ts_ms": int(self.bar_open_ts_ms),
            "bar_close_ts_ms": int(self.bar_close_ts_ms),
            "signal_name": self.signal_name,
            "score": _clean_float(self.score, 6),
            "expected_edge_bp": _clean_float(self.expected_edge_bp, 4),
            "valid": bool(self.valid),
            "veto_reason": self.veto_reason,
            "diagnostics": {str(k): _clean_float(v, 6) for k, v in self.diagnostics.items()},
        }


@dataclass(frozen=True)
class CombinedIntradaySignal:
    """Combined cost-gated & turnover-banded target emitted at bar `t` close."""

    bar_index: int
    bar_open_ts_ms: int
    bar_close_ts_ms: int
    raw_combined_score: float
    expected_edge_bp: float
    round_trip_cost_bp: float
    edge_to_cost_multiple: float
    proposed_weight: float
    target_weight: float
    cost_gated: bool
    deadband_held: bool
    halted: bool
    status: str
    sub_weights: Mapping[str, float]
    sub_scores: Mapping[str, float]
    sub_edges_bp: Mapping[str, float]
    signal_arrival_ts_ms: Optional[int] = None
    symbol: Optional[str] = None
    decision_ts_ms: Optional[int] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "bar_index": int(self.bar_index),
            "bar_open_ts_ms": int(self.bar_open_ts_ms),
            "bar_close_ts_ms": int(self.bar_close_ts_ms),
            "signal_arrival_ts_ms": None if self.signal_arrival_ts_ms is None else int(self.signal_arrival_ts_ms),
            "symbol": self.symbol,
            "decision_ts_ms": None if self.decision_ts_ms is None else int(self.decision_ts_ms),
            "raw_combined_score": _clean_float(self.raw_combined_score, 6),
            "expected_edge_bp": _clean_float(self.expected_edge_bp, 4),
            "round_trip_cost_bp": _clean_float(self.round_trip_cost_bp, 4),
            "edge_to_cost_multiple": _clean_float(self.edge_to_cost_multiple, 4),
            "proposed_weight": _clean_float(self.proposed_weight, 6),
            "target_weight": _clean_float(self.target_weight, 6),
            "cost_gated": bool(self.cost_gated),
            "deadband_held": bool(self.deadband_held),
            "halted": bool(self.halted),
            "status": self.status,
            "sub_weights": {str(k): _clean_float(v, 6) for k, v in self.sub_weights.items()},
            "sub_scores": {str(k): _clean_float(v, 6) for k, v in self.sub_scores.items()},
            "sub_edges_bp": {str(k): _clean_float(v, 4) for k, v in self.sub_edges_bp.items()},
        }


# ---------------------------------------------------------------------------
# Strict Causal Bar Validation (Fail-Closed)
# ---------------------------------------------------------------------------
def _validate_bar_causal(
    bar: IntradayBar,
    prev_valid_open_ts_ms: Optional[int],
    cfg: IntradayBreadthConfig,
) -> Tuple[bool, str, int, int]:
    """Validate single bar strictly causally.

    Returns `(is_valid, reason, safe_open_ts_ms, safe_close_ts_ms)`.
    Non-monotonic or invalid timestamps return `"UNKNOWN_TIMESTAMP_HALT"`.
    """
    if not _is_valid_ts_ms(bar.bar_open_ts_ms):
        return False, "UNKNOWN_TIMESTAMP_HALT", 0, 0
    if not _is_valid_ts_ms(bar.bar_duration_ms) or bar.bar_duration_ms <= 0:
        return False, "UNKNOWN_TIMESTAMP_HALT", int(bar.bar_open_ts_ms), int(bar.bar_open_ts_ms)
    if not _is_valid_ts_ms(bar.arrival_ts_ms):
        return False, "UNKNOWN_TIMESTAMP_HALT", int(bar.bar_open_ts_ms), int(bar.bar_open_ts_ms + bar.bar_duration_ms)

    open_ts = int(bar.bar_open_ts_ms)
    close_ts = open_ts + int(bar.bar_duration_ms)
    if prev_valid_open_ts_ms is not None and open_ts <= prev_valid_open_ts_ms:
        return False, "UNKNOWN_TIMESTAMP_HALT", open_ts, close_ts

    dec_ts = bar.arrival_ts_ms if bar.decision_ts_ms is None else bar.decision_ts_ms
    if not _is_valid_ts_ms(dec_ts):
        return False, "UNKNOWN_TIMESTAMP_HALT", open_ts, close_ts

    # Open-labelled bar rule: bar [open, open + dt] is NOT usable until close_ts <= arrival_ts <= decision_ts
    if int(bar.arrival_ts_ms) < close_ts:
        return False, "REJECT_UNCLOSED_BAR", open_ts, close_ts
    if int(bar.arrival_ts_ms) > int(dec_ts):
        return False, "REJECT_UNARRIVED_DATA", open_ts, close_ts
    if int(dec_ts) - close_ts > int(cfg.max_bar_staleness_ms):
        return False, "REJECT_STALE_BAR", open_ts, close_ts

    # Finite OHLC + executable BBO + depth checks
    required_pos = (bar.open_px, bar.high_px, bar.low_px, bar.close_px, bar.bid_px, bar.ask_px)
    if not all(_is_finite_number(x) and float(x) > 0.0 for x in required_pos):
        return False, "REJECT_NON_FINITE_PRICE", open_ts, close_ts
    if float(bar.ask_px) <= float(bar.bid_px):
        return False, "REJECT_CROSSED_BOOK", open_ts, close_ts
    if float(bar.low_px) > float(bar.high_px):
        return False, "REJECT_INVALID_OHLC", open_ts, close_ts
    if float(bar.high_px) < max(float(bar.open_px), float(bar.close_px)) - 1e-12:
        return False, "REJECT_INVALID_OHLC", open_ts, close_ts
    if float(bar.low_px) > min(float(bar.open_px), float(bar.close_px)) + 1e-12:
        return False, "REJECT_INVALID_OHLC", open_ts, close_ts
    if not all(_is_finite_number(x) and float(x) >= 0.0 for x in (bar.volume_usd, bar.bid_depth_usd, bar.ask_depth_usd, bar.liquidation_usd)):
        return False, "REJECT_NON_FINITE_FLOW", open_ts, close_ts
    if not _is_finite_number(bar.funding_rate_1h):
        return False, "REJECT_NON_FINITE_FUNDING", open_ts, close_ts
    if isinstance(bar.funding_interval_h, bool) or int(bar.funding_interval_h) not in VALID_FUNDING_INTERVALS_H:
        return False, "REJECT_INVALID_FUNDING_INTERVAL", open_ts, close_ts

    return True, "OK", open_ts, close_ts


def _blended_fee_bp(cfg: IntradayBreadthConfig) -> float:
    return float(cfg.maker_share) * float(cfg.maker_fee_bp) + (1.0 - float(cfg.maker_share)) * float(cfg.taker_fee_bp)


def _estimate_bar_round_trip_cost_bp(bar: IntradayBar, cfg: IntradayBreadthConfig, cost_mult_override: Optional[float] = None) -> float:
    """Compute realistic executable round-trip cost in bp (2x one-way: half-spread + fee + latency slip)."""
    hs_bp = ((float(bar.ask_px) - float(bar.bid_px)) / (float(bar.ask_px) + float(bar.bid_px))) * 1e4
    fee_bp = _blended_fee_bp(cfg)
    close_ts = int(bar.bar_open_ts_ms) + int(bar.bar_duration_ms)
    arr_lat_ms = max(0, int(bar.arrival_ts_ms) - close_ts)
    slip_bp = float(cfg.base_slippage_bp) + float(cfg.latency_slip_bp_per_sec) * (arr_lat_ms / 1000.0)
    mult = float(cfg.cost_mult if cost_mult_override is None else cost_mult_override)
    return 2.0 * (hs_bp + fee_bp + slip_bp) * mult


# ---------------------------------------------------------------------------
# Sub-Signal 1: Multi-Timeframe Vol-Normalized Breakout (15m / 1h / 4h)
# ---------------------------------------------------------------------------
def score_intraday_breakout_causal(
    bars: Sequence[IntradayBar],
    cfg: Optional[IntradayBreadthConfig] = None,
) -> List[SubSignalReading]:
    """Causal multi-timeframe (15m + 1h + 4h) Donchian/EMA-slope breakout signal.

    Strictly uses bars `<= t` (with Donchian channel bounds strictly `< t`),
    gated by causal volatility expansion and lagged volume participation.
    """
    config = cfg or IntradayBreadthConfig()
    enforce_paper_shadow_only(live=False, cfg=config)

    readings: List[SubSignalReading] = []
    prev_open_ts: Optional[int] = None
    prev_close: Optional[float] = None

    highs: List[float] = []
    lows: List[float] = []
    closes: List[float] = []

    # Causal EWMA state (updated strictly bar-by-bar)
    ema_15_f: Optional[float] = None
    ema_15_s: Optional[float] = None
    ema_1h_f: Optional[float] = None
    ema_1h_s: Optional[float] = None
    ema_4h_f: Optional[float] = None
    ema_4h_s: Optional[float] = None
    vol_fast_var: Optional[float] = None
    vol_slow_var: Optional[float] = None
    atr_ema: Optional[float] = None
    vol_usd_ema: Optional[float] = None

    for idx, bar in enumerate(bars):
        ok, reason, open_ts, close_ts = _validate_bar_causal(bar, prev_open_ts, config)
        if not ok:
            readings.append(
                SubSignalReading(
                    bar_index=idx,
                    bar_open_ts_ms=open_ts,
                    bar_close_ts_ms=close_ts,
                    signal_name="intraday_breakout",
                    score=0.0,
                    expected_edge_bp=0.0,
                    valid=False,
                    veto_reason=reason,
                    diagnostics={"vol_expansion": 0.0, "volume_ratio": 0.0, "confluence": 0.0},
                )
            )
            continue

        prev_open_ts = open_ts
        c = float(bar.close_px)
        h = float(bar.high_px)
        lo = float(bar.low_px)
        v_usd = float(bar.volume_usd)

        # Map 15m, 1h, 4h timeframes causally from this bar's own duration
        bar_ms = max(int(bar.bar_duration_ms), 1)
        b_15m = max(1, int(round(900_000.0 / bar_ms)))
        b_1h = max(1, int(round(3_600_000.0 / bar_ms)))
        b_4h = max(2, int(round(14_400_000.0 / bar_ms)))

        # Strictly lagged volume baseline BEFORE updating with bar `t`
        lagged_vol_baseline = vol_usd_ema if vol_usd_ema is not None else max(v_usd, 1.0)
        vol_ratio = v_usd / max(lagged_vol_baseline, 1.0)

        # Bar return & true range
        bar_ret = ((c - prev_close) / prev_close) if (prev_close is not None and prev_close > 0.0) else 0.0
        tr = max(h - lo, abs(h - prev_close), abs(lo - prev_close)) if prev_close is not None else (h - lo)

        # Causal EWMA updates using strictly <= t data
        a_15f = 2.0 / (max(3, 2 * b_15m) + 1.0)
        a_15s = 2.0 / (max(6, 5 * b_15m) + 1.0)
        a_1hf = 2.0 / (max(4, 2 * b_1h) + 1.0)
        a_1hs = 2.0 / (max(10, 5 * b_1h) + 1.0)
        a_4hf = 2.0 / (max(8, 2 * b_4h) + 1.0)
        a_4hs = 2.0 / (max(20, 4 * b_4h) + 1.0)

        if ema_15_f is None:
            ema_15_f = ema_15_s = ema_1h_f = ema_1h_s = ema_4h_f = ema_4h_s = c
            vol_fast_var = max(bar_ret * bar_ret, 1e-7)
            vol_slow_var = max(bar_ret * bar_ret, 1e-7)
            atr_ema = max(tr, c * 1e-4)
            vol_usd_ema = max(v_usd, 1.0)
        else:
            ema_15_f = a_15f * c + (1.0 - a_15f) * ema_15_f
            ema_15_s = a_15s * c + (1.0 - a_15s) * ema_15_s
            ema_1h_f = a_1hf * c + (1.0 - a_1hf) * ema_1h_f
            ema_1h_s = a_1hs * c + (1.0 - a_1hs) * ema_1h_s
            ema_4h_f = a_4hf * c + (1.0 - a_4hf) * ema_4h_f
            ema_4h_s = a_4hs * c + (1.0 - a_4hs) * ema_4h_s
            a_vf = 2.0 / (max(6, 2 * b_15m) + 1.0)
            a_vs = 2.0 / (max(24, 3 * b_1h) + 1.0)
            vol_fast_var = a_vf * (bar_ret * bar_ret) + (1.0 - a_vf) * vol_fast_var
            vol_slow_var = a_vs * (bar_ret * bar_ret) + (1.0 - a_vs) * vol_slow_var
            atr_ema = 0.12 * tr + 0.88 * atr_ema
            vol_usd_ema = 0.08 * v_usd + 0.92 * vol_usd_ema

        sigma_fast = math.sqrt(max(vol_fast_var, 1e-10))
        sigma_slow = math.sqrt(max(vol_slow_var, 1e-10))
        vol_expansion = sigma_fast / max(sigma_slow, 1e-6)

        # Require sufficient causal history for multi-timeframe Donchian channels
        l_15 = max(4, 3 * b_15m)
        l_1h = max(8, 2 * b_1h)
        l_4h = max(16, b_4h)

        score = 0.0
        edge_bp = 0.0
        veto_reason = "OK"
        confluence = 0.0

        if len(highs) >= l_1h:
            def _frame_score(lookback: int, ef: float, es: float, scale_bars: int) -> float:
                win_len = min(len(highs), lookback)
                # Strictly lagged channel bounds (< t)
                prior_hi = max(highs[-win_len:])
                prior_lo = min(lows[-win_len:])
                ch_width = max(prior_hi - prior_lo, atr_ema, c * 1e-4)
                if c > prior_hi:
                    brk = 1.0 + min(1.5, (c - prior_hi) / max(atr_ema, c * 1e-4))
                elif c < prior_lo:
                    brk = -1.0 - min(1.5, (prior_lo - c) / max(atr_ema, c * 1e-4))
                else:
                    # Inside channel: smooth position in [-0.6, +0.6]
                    brk = 0.6 * (2.0 * (c - prior_lo) / ch_width - 1.0)
                slope_z = (ef - es) / max(c * sigma_slow * math.sqrt(max(scale_bars, 1)), 1e-6)
                return math.tanh(0.60 * brk + 0.40 * slope_z)

            s_15 = _frame_score(l_15, ema_15_f, ema_15_s, b_15m)
            s_1h = _frame_score(l_1h, ema_1h_f, ema_1h_s, b_1h)
            s_4h = _frame_score(l_4h, ema_4h_f, ema_4h_s, b_4h)

            raw_blend = 0.35 * s_15 + 0.40 * s_1h + 0.25 * s_4h
            sign_15 = _sign(s_15)
            sign_1h = _sign(s_1h)
            sign_4h = _sign(s_4h)

            if sign_15 != 0.0 and sign_15 == sign_1h:
                confluence = 1.0 if (sign_4h == sign_1h or abs(s_4h) < 0.15) else 0.65
            else:
                confluence = 0.25

            # Causal volatility expansion & volume participation gates
            if vol_expansion < config.breakout_min_vol_expansion:
                vol_gate = _clamp((vol_expansion - 0.85) / max(config.breakout_min_vol_expansion - 0.85, 1e-6), 0.0, 0.45)
                if vol_gate <= 0.05:
                    veto_reason = "LOW_VOL_EXPANSION"
            else:
                vol_gate = min(1.25, 0.85 + 0.40 * (vol_expansion - config.breakout_min_vol_expansion))

            if vol_ratio < config.breakout_vol_floor_ratio:
                part_gate = 0.0
                veto_reason = "LOW_VOLUME_PARTICIPATION"
            elif vol_ratio < config.breakout_min_volume_ratio:
                part_gate = 0.55 * (
                    (vol_ratio - config.breakout_vol_floor_ratio)
                    / max(config.breakout_min_volume_ratio - config.breakout_vol_floor_ratio, 1e-6)
                )
            else:
                part_gate = min(1.20, 0.90 + 0.25 * (vol_ratio - config.breakout_min_volume_ratio))

            score = _clamp(raw_blend * confluence * vol_gate * part_gate, -1.0, 1.0)
            if abs(score) < 0.30:
                score = 0.0
                edge_bp = 0.0
            else:
                # Calibrated expected multi-bar move in bp proportional to causal volatility
                horizon_scale = math.sqrt(max(float(b_1h), 1.0))
                edge_bp = abs(score) * (sigma_fast * 1e4) * horizon_scale * config.breakout_edge_vol_mult
        else:
            veto_reason = "WARMUP"

        # Append bar `t` to history AFTER strictly-lagged channel evaluation
        highs.append(h)
        lows.append(lo)
        closes.append(c)
        prev_close = c
        # Trim history to bounded causal lookback (memory-safe)
        max_hist = max(l_4h + 8, 96)
        if len(highs) > max_hist:
            highs = highs[-max_hist:]
            lows = lows[-max_hist:]
            closes = closes[-max_hist:]

        readings.append(
            SubSignalReading(
                bar_index=idx,
                bar_open_ts_ms=open_ts,
                bar_close_ts_ms=close_ts,
                signal_name="intraday_breakout",
                score=_clean_float(score, 6),
                expected_edge_bp=_clean_float(max(0.0, edge_bp), 4),
                valid=True,
                veto_reason=veto_reason,
                diagnostics={
                    "vol_expansion": _clean_float(vol_expansion, 4),
                    "volume_ratio": _clean_float(vol_ratio, 4),
                    "confluence": _clean_float(confluence, 4),
                    "sigma_fast_bp": _clean_float(sigma_fast * 1e4, 4),
                },
            )
        )

    return readings


# ---------------------------------------------------------------------------
# Sub-Signal 2: Cross-Venue Lead-Lag Impulse (Reference -> Follower)
# ---------------------------------------------------------------------------
def score_lead_lag_impulse_causal(
    bars: Sequence[IntradayBar],
    cfg: Optional[IntradayBreadthConfig] = None,
) -> List[SubSignalReading]:
    """Causal cross-venue price-discovery lead-lag impulse with arrival-latency decay.

    Rejects unarrived, negative-latency, non-finite, or stale reference impulses
    fail-closed (`score = 0.0`, `expected_edge_bp = 0.0`).
    """
    config = cfg or IntradayBreadthConfig()
    enforce_paper_shadow_only(live=False, cfg=config)

    readings: List[SubSignalReading] = []
    prev_open_ts: Optional[int] = None
    prev_ref_px: Optional[float] = None
    prev_fol_px: Optional[float] = None
    basis_ema: Optional[float] = None
    imp_var_ema: Optional[float] = None
    n_obs = 0

    for idx, bar in enumerate(bars):
        ok, reason, open_ts, close_ts = _validate_bar_causal(bar, prev_open_ts, config)
        if not ok:
            readings.append(
                SubSignalReading(
                    bar_index=idx,
                    bar_open_ts_ms=open_ts,
                    bar_close_ts_ms=close_ts,
                    signal_name="lead_lag_impulse",
                    score=0.0,
                    expected_edge_bp=0.0,
                    valid=False,
                    veto_reason=reason,
                    diagnostics={"latency_ms": 0.0, "ref_age_ms": 0.0, "decay": 0.0, "z_impulse": 0.0},
                )
            )
            continue

        prev_open_ts = open_ts
        dec_ts = int(bar.arrival_ts_ms if bar.decision_ts_ms is None else bar.decision_ts_ms)

        # Reference venue timestamp & price validation (strictly fail-closed)
        if not (_is_finite_number(bar.ref_venue_close_px) and float(bar.ref_venue_close_px) > 0.0):
            readings.append(
                SubSignalReading(
                    bar_index=idx,
                    bar_open_ts_ms=open_ts,
                    bar_close_ts_ms=close_ts,
                    signal_name="lead_lag_impulse",
                    score=0.0,
                    expected_edge_bp=0.0,
                    valid=False,
                    veto_reason="REJECT_NON_FINITE_REF_PX",
                    diagnostics={"latency_ms": 0.0, "ref_age_ms": 0.0, "decay": 0.0, "z_impulse": 0.0},
                )
            )
            continue

        if not (_is_valid_ts_ms(bar.ref_venue_event_ts_ms) and _is_valid_ts_ms(bar.ref_venue_arrival_ts_ms)):
            readings.append(
                SubSignalReading(
                    bar_index=idx,
                    bar_open_ts_ms=open_ts,
                    bar_close_ts_ms=close_ts,
                    signal_name="lead_lag_impulse",
                    score=0.0,
                    expected_edge_bp=0.0,
                    valid=False,
                    veto_reason="REJECT_INVALID_REF_TIMESTAMP",
                    diagnostics={"latency_ms": 0.0, "ref_age_ms": 0.0, "decay": 0.0, "z_impulse": 0.0},
                )
            )
            continue

        ref_ev = int(bar.ref_venue_event_ts_ms)
        ref_arr = int(bar.ref_venue_arrival_ts_ms)
        if ref_arr > dec_ts:
            readings.append(
                SubSignalReading(
                    bar_index=idx,
                    bar_open_ts_ms=open_ts,
                    bar_close_ts_ms=close_ts,
                    signal_name="lead_lag_impulse",
                    score=0.0,
                    expected_edge_bp=0.0,
                    valid=False,
                    veto_reason="REJECT_REF_UNARRIVED",
                    diagnostics={"latency_ms": 0.0, "ref_age_ms": 0.0, "decay": 0.0, "z_impulse": 0.0},
                )
            )
            continue

        if ref_arr < ref_ev:
            readings.append(
                SubSignalReading(
                    bar_index=idx,
                    bar_open_ts_ms=open_ts,
                    bar_close_ts_ms=close_ts,
                    signal_name="lead_lag_impulse",
                    score=0.0,
                    expected_edge_bp=0.0,
                    valid=False,
                    veto_reason="REJECT_NEGATIVE_LATENCY",
                    diagnostics={"latency_ms": float(ref_arr - ref_ev), "ref_age_ms": 0.0, "decay": 0.0, "z_impulse": 0.0},
                )
            )
            continue

        latency_ms = ref_arr - ref_ev
        ref_age_ms = max(0, dec_ts - ref_ev)
        ref_px = float(bar.ref_venue_close_px)
        fol_px = float(bar.close_px)
        log_basis = math.log(ref_px / fol_px)

        if latency_ms > int(config.max_lead_lag_latency_ms) or ref_age_ms > int(config.max_ref_staleness_ms):
            # Still advance strictly causal reference prices ONLY if not corrupt, or keep fail-closed with 0 score
            prev_ref_px = ref_px
            prev_fol_px = fol_px
            readings.append(
                SubSignalReading(
                    bar_index=idx,
                    bar_open_ts_ms=open_ts,
                    bar_close_ts_ms=close_ts,
                    signal_name="lead_lag_impulse",
                    score=0.0,
                    expected_edge_bp=0.0,
                    valid=False,
                    veto_reason="REJECT_LATENCY_STALE",
                    diagnostics={
                        "latency_ms": float(latency_ms),
                        "ref_age_ms": float(ref_age_ms),
                        "decay": 0.0,
                        "z_impulse": 0.0,
                    },
                )
            )
            continue

        score = 0.0
        edge_bp = 0.0
        z_imp = 0.0
        decay = math.exp(-float(latency_ms) / max(config.lead_lag_half_life_ms, 1.0)) * math.exp(
            -float(max(0, ref_age_ms - latency_ms)) / max(config.lead_lag_age_decay_ms, 1.0)
        )
        veto_reason = "OK"

        if prev_ref_px is not None and prev_fol_px is not None and basis_ema is not None and imp_var_ema is not None:
            r_ref = (ref_px - prev_ref_px) / prev_ref_px
            r_fol = (fol_px - prev_fol_px) / prev_fol_px
            # Lagged basis deviation + cross-venue return lead
            impulse = (r_ref - r_fol) + 0.45 * (log_basis - basis_ema)
            sigma_imp = math.sqrt(max(imp_var_ema, 1e-10))
            z_imp = impulse / max(sigma_imp, 1e-5)

            if n_obs >= 8 and abs(z_imp) >= config.lead_lag_min_z:
                raw_score = math.tanh(z_imp / 2.2) * decay
                lat_pen_bp = config.latency_slip_bp_per_sec * (float(latency_ms) / 1000.0)
                est_edge_bp = abs(impulse) * 1e4 * config.lead_lag_capture_frac * decay - lat_pen_bp
                if est_edge_bp > 0.0:
                    score = _clamp(raw_score, -1.0, 1.0)
                    edge_bp = est_edge_bp
                else:
                    veto_reason = "LATENCY_ERODED_EDGE"
            elif n_obs < 8:
                veto_reason = "WARMUP"

            # Update causal state AFTER scoring bar `t`
            basis_ema = 0.06 * log_basis + 0.94 * basis_ema
            imp_var_ema = 0.08 * (impulse * impulse) + 0.92 * imp_var_ema
        else:
            basis_ema = log_basis
            imp_var_ema = (0.0008 ** 2)
            veto_reason = "WARMUP"

        prev_ref_px = ref_px
        prev_fol_px = fol_px
        n_obs += 1

        readings.append(
            SubSignalReading(
                bar_index=idx,
                bar_open_ts_ms=open_ts,
                bar_close_ts_ms=close_ts,
                signal_name="lead_lag_impulse",
                score=_clean_float(score, 6),
                expected_edge_bp=_clean_float(max(0.0, edge_bp), 4),
                valid=True,
                veto_reason=veto_reason,
                diagnostics={
                    "latency_ms": float(latency_ms),
                    "ref_age_ms": float(ref_age_ms),
                    "decay": _clean_float(decay, 6),
                    "z_impulse": _clean_float(z_imp, 4),
                },
            )
        )

    return readings


# ---------------------------------------------------------------------------
# Sub-Signal 3: Hourly / 8h Funding-Settlement Boundary Reversion
# ---------------------------------------------------------------------------
def score_funding_boundary_reversion_causal(
    bars: Sequence[IntradayBar],
    cfg: Optional[IntradayBreadthConfig] = None,
) -> List[SubSignalReading]:
    """Causal funding-settlement boundary pressure & post-settlement reversion signal.

    Active ONLY during pre-settlement (`HH:50-HH:59` UTC) and post-settlement
    (`HH:00-HH:15` UTC) around active hourly/4h/8h funding clocks when annualized
    funding is extreme (`|f_ann| >= funding_extreme_ann`).
    """
    config = cfg or IntradayBreadthConfig()
    enforce_paper_shadow_only(live=False, cfg=config)

    readings: List[SubSignalReading] = []
    prev_open_ts: Optional[int] = None
    pre_window_anchor_px: Optional[float] = None
    settled_funding_ann: float = 0.0
    settled_pre_dislocation: float = 0.0
    last_settlement_hour_key: Optional[int] = None

    for idx, bar in enumerate(bars):
        ok, reason, open_ts, close_ts = _validate_bar_causal(bar, prev_open_ts, config)
        if not ok:
            readings.append(
                SubSignalReading(
                    bar_index=idx,
                    bar_open_ts_ms=open_ts,
                    bar_close_ts_ms=close_ts,
                    signal_name="funding_boundary_reversion",
                    score=0.0,
                    expected_edge_bp=0.0,
                    valid=False,
                    veto_reason=reason,
                    diagnostics={"funding_ann": 0.0, "minute_utc": 0.0, "phase": 0.0},
                )
            )
            continue

        prev_open_ts = open_ts
        c = float(bar.close_px)
        interval_h = int(bar.funding_interval_h)
        f_rate = float(bar.funding_rate_1h)
        f_ann = annualize_funding_rate(f_rate, interval_h)

        close_dt = datetime.fromtimestamp(close_ts / 1000.0, tz=timezone.utc)
        minute_utc = close_dt.minute
        hour_utc = close_dt.hour
        hour_bucket = close_ts // MS_PER_HOUR

        # Determine if upcoming or just-passed hour is a settlement boundary for this venue clock
        is_pre_settlement_hour = ((hour_utc + 1) % interval_h == 0)
        is_post_settlement_hour = (hour_utc % interval_h == 0)

        # For 15m bars, minute 45 is the final pre-settlement bar before HH:00
        pre_start = config.funding_pre_start_min
        if int(bar.bar_duration_ms) >= 900_000:
            pre_start = min(pre_start, 45)

        in_pre_window = is_pre_settlement_hour and (pre_start <= minute_utc <= config.funding_pre_end_min)
        in_post_window = is_post_settlement_hour and (config.funding_post_start_min <= minute_utc <= config.funding_post_end_min)

        # Anchor price before pre-settlement crowding starts (around HH:35-HH:45)
        if 30 <= minute_utc < pre_start:
            pre_window_anchor_px = c

        score = 0.0
        edge_bp = 0.0
        phase = 0.0  # -1 = pre-settlement, +1 = post-settlement, 0 = inactive
        veto_reason = "OUTSIDE_SETTLEMENT_WINDOW"

        if in_pre_window:
            phase = -1.0
            if abs(f_ann) >= config.funding_extreme_ann:
                # Crowded side pays positive funding (>0 -> longs pay -> short into settlement)
                direction = -_sign(f_ann)
                intensity = math.tanh((abs(f_ann) - config.funding_extreme_ann) / 0.45 + 0.55)
                score = _clamp(direction * intensity, -1.0, 1.0)
                # Expected edge = single-interval funding payout + pre-settlement unwind pressure
                payout_bp = abs(f_rate) * 1e4
                crowd_pressure_bp = min(18.0, abs(f_ann) * 12.0)
                edge_bp = payout_bp + crowd_pressure_bp
                veto_reason = "OK"
            else:
                veto_reason = "FUNDING_NOT_EXTREME"

        elif in_post_window:
            phase = 1.0
            # Snapshot settled funding & pre-settlement dislocation at the first bar of post-window
            if last_settlement_hour_key != hour_bucket:
                last_settlement_hour_key = hour_bucket
                settled_funding_ann = f_ann
                if pre_window_anchor_px is not None and pre_window_anchor_px > 0.0:
                    settled_pre_dislocation = (c - pre_window_anchor_px) / pre_window_anchor_px
                else:
                    settled_pre_dislocation = 0.0

            if abs(settled_funding_ann) >= config.funding_extreme_ann:
                # Post-settlement snap-back: fade pre-settlement crowding dislocation
                # (when positive funding pushed price down pre-settlement, snap-back is LONG!)
                expected_pre_dir = -_sign(settled_funding_ann)
                disloc_bp = abs(settled_pre_dislocation) * 1e4
                if settled_pre_dislocation * expected_pre_dir > 0.0 and disloc_bp >= 4.0:
                    snap_dir = -_sign(settled_pre_dislocation)
                    decay_time = 1.0 - (float(minute_utc) / max(float(config.funding_post_end_min) + 5.0, 1.0))
                    intensity = math.tanh((abs(settled_funding_ann) / 0.55) * (disloc_bp / 18.0)) * decay_time
                    score = _clamp(snap_dir * intensity, -1.0, 1.0)
                    edge_bp = disloc_bp * config.funding_snapback_frac * max(decay_time, 0.25)
                    veto_reason = "OK"
                else:
                    veto_reason = "NO_PRE_SETTLEMENT_DISLOCATION"
            else:
                veto_reason = "FUNDING_NOT_EXTREME"

        readings.append(
            SubSignalReading(
                bar_index=idx,
                bar_open_ts_ms=open_ts,
                bar_close_ts_ms=close_ts,
                signal_name="funding_boundary_reversion",
                score=_clean_float(score, 6),
                expected_edge_bp=_clean_float(max(0.0, edge_bp), 4),
                valid=True,
                veto_reason=veto_reason,
                diagnostics={
                    "funding_ann": _clean_float(f_ann, 4),
                    "minute_utc": float(minute_utc),
                    "phase": phase,
                    "pre_dislocation_bp": _clean_float(settled_pre_dislocation * 1e4, 4),
                },
            )
        )

    return readings


# ---------------------------------------------------------------------------
# Sub-Signal 4: Contagion-Gated Overshoot Rebound (Hard Hawkes Veto)
# ---------------------------------------------------------------------------
def score_intraday_overshoot_causal(
    bars: Sequence[IntradayBar],
    cfg: Optional[IntradayBreadthConfig] = None,
) -> List[SubSignalReading]:
    """Fast 5m/15m forced-liquidation exhaustion rebound with HARD Hawkes veto.

    STRICT INVARIANT: Returns `score = 0.0`, `expected_edge_bp = 0.0` whenever
    `contagion_slope > 0` OR `hawkes_score >= hawkes_veto_threshold` (0.75) —
    never catches a falling knife!
    """
    config = cfg or IntradayBreadthConfig()
    enforce_paper_shadow_only(live=False, cfg=config)

    readings: List[SubSignalReading] = []
    prev_open_ts: Optional[int] = None
    prev_close: Optional[float] = None
    ret_var_ema: Optional[float] = None
    vol_usd_ema: Optional[float] = None

    recent_rets: List[float] = []
    recent_liqs: List[float] = []
    recent_signed_liqs: List[float] = []

    for idx, bar in enumerate(bars):
        ok, reason, open_ts, close_ts = _validate_bar_causal(bar, prev_open_ts, config)
        if not ok:
            readings.append(
                SubSignalReading(
                    bar_index=idx,
                    bar_open_ts_ms=open_ts,
                    bar_close_ts_ms=close_ts,
                    signal_name="intraday_overshoot",
                    score=0.0,
                    expected_edge_bp=0.0,
                    valid=False,
                    veto_reason=reason,
                    diagnostics={"hawkes_score": 0.0, "contagion_slope": 0.0, "z_overshoot": 0.0, "liq_ratio": 0.0},
                )
            )
            continue

        prev_open_ts = open_ts

        # Validate Hawkes / liquidation fields fail-closed
        if not (
            _is_finite_number(bar.hawkes_score)
            and _is_finite_number(bar.contagion_slope)
            and _is_finite_number(bar.signed_liq_imbalance)
            and 0.0 <= float(bar.hawkes_score) <= 1.0
        ):
            readings.append(
                SubSignalReading(
                    bar_index=idx,
                    bar_open_ts_ms=open_ts,
                    bar_close_ts_ms=close_ts,
                    signal_name="intraday_overshoot",
                    score=0.0,
                    expected_edge_bp=0.0,
                    valid=False,
                    veto_reason="REJECT_NON_FINITE_HAWKES",
                    diagnostics={"hawkes_score": 0.0, "contagion_slope": 0.0, "z_overshoot": 0.0, "liq_ratio": 0.0},
                )
            )
            continue

        c = float(bar.close_px)
        v_usd = float(bar.volume_usd)
        liq_usd = float(bar.liquidation_usd)
        s_imb = _clamp(float(bar.signed_liq_imbalance), -1.0, 1.0)
        hawkes = float(bar.hawkes_score)
        c_slope = float(bar.contagion_slope)

        bar_ret = ((c - prev_close) / prev_close) if (prev_close is not None and prev_close > 0.0) else 0.0

        # Strictly lagged volatility & volume baselines before updating with bar `t`
        lagged_sigma = math.sqrt(max(ret_var_ema, 1e-10)) if ret_var_ema is not None else max(abs(bar_ret), 0.002)
        lagged_vol = vol_usd_ema if vol_usd_ema is not None else max(v_usd, 1.0)

        # Rolling 15m overshoot window (~3 bars on 5m, 1-2 bars on 15m)
        w_short = max(2, min(4, int(round(900_000.0 / max(int(bar.bar_duration_ms), 1)))))
        recent_rets.append(bar_ret)
        recent_liqs.append(liq_usd)
        recent_signed_liqs.append(liq_usd * s_imb)
        if len(recent_rets) > w_short + 1:
            recent_rets = recent_rets[-(w_short + 1) :]
            recent_liqs = recent_liqs[-(w_short + 1) :]
            recent_signed_liqs = recent_signed_liqs[-(w_short + 1) :]

        cum_ret = sum(recent_rets[-w_short:])
        cum_liq = sum(recent_liqs[-w_short:])
        net_signed_liq = sum(recent_signed_liqs[-w_short:])
        avg_signed_imb = (net_signed_liq / cum_liq) if cum_liq > 1e-9 else 0.0

        z_over = cum_ret / max(lagged_sigma * math.sqrt(float(len(recent_rets[-w_short:]))), 1e-5)
        liq_ratio = cum_liq / max(lagged_vol * float(len(recent_liqs[-w_short:])), 1.0)
        spread_bp = ((float(bar.ask_px) - float(bar.bid_px)) / (float(bar.ask_px) + float(bar.bid_px))) * 2e4

        score = 0.0
        edge_bp = 0.0
        veto_reason = "OK"

        # HARD HAWKES CONTAGION VETO (checked FIRST, unconditionally!)
        if c_slope > 0.0 or hawkes >= config.hawkes_veto_threshold:
            veto_reason = "HAWKES_CONTAGION_VETO"
        elif ret_var_ema is None or idx < 8:
            veto_reason = "WARMUP"
        elif abs(z_over) < config.overshoot_min_z:
            veto_reason = "BELOW_OVERSHOOT_THRESHOLD"
        elif liq_ratio < config.overshoot_min_liq_ratio:
            veto_reason = "INSUFFICIENT_LIQUIDATION_FLUSH"
        elif avg_signed_imb * cum_ret < 0.0:
            # Forced liquidation sign disagrees with move -> informed toxic flow, veto!
            veto_reason = "TOXIC_FLOW_MISMATCH"
        elif spread_bp > config.overshoot_max_spread_bp:
            veto_reason = "SPREAD_TOO_WIDE"
        else:
            rebound_dir = -_sign(cum_ret)
            # Book replenishment check on the side supporting our rebound
            if rebound_dir > 0.0:
                replenish = float(bar.bid_depth_usd) / max(float(bar.ask_depth_usd), 1.0)
            else:
                replenish = float(bar.ask_depth_usd) / max(float(bar.bid_depth_usd), 1.0)

            if replenish < config.overshoot_min_replenish_ratio:
                veto_reason = "BOOK_NOT_REPLENISHED"
            else:
                hawkes_comfort = _clamp(1.0 - (hawkes / max(config.hawkes_veto_threshold, 1e-6)), 0.15, 1.0)
                strength = math.tanh((abs(z_over) - config.overshoot_min_z + 0.85) / 1.75)
                score = _clamp(rebound_dir * strength * hawkes_comfort, -1.0, 1.0)
                edge_bp = abs(cum_ret) * 1e4 * config.overshoot_rebound_frac * (0.55 + 0.45 * hawkes_comfort)

        # Update causal baselines AFTER bar `t` evaluation
        if ret_var_ema is None:
            ret_var_ema = max(bar_ret * bar_ret, 1e-7)
            vol_usd_ema = max(v_usd, 1.0)
        else:
            ret_var_ema = 0.06 * (bar_ret * bar_ret) + 0.94 * ret_var_ema
            vol_usd_ema = 0.06 * v_usd + 0.94 * vol_usd_ema
        prev_close = c

        readings.append(
            SubSignalReading(
                bar_index=idx,
                bar_open_ts_ms=open_ts,
                bar_close_ts_ms=close_ts,
                signal_name="intraday_overshoot",
                score=_clean_float(score, 6),
                expected_edge_bp=_clean_float(max(0.0, edge_bp), 4),
                valid=True,
                veto_reason=veto_reason,
                diagnostics={
                    "hawkes_score": _clean_float(hawkes, 4),
                    "contagion_slope": _clean_float(c_slope, 4),
                    "z_overshoot": _clean_float(z_over, 4),
                    "liq_ratio": _clean_float(liq_ratio, 4),
                    "spread_bp": _clean_float(spread_bp, 4),
                },
            )
        )

    return readings


# ---------------------------------------------------------------------------
# Cost-Gated Combiner & Turnover Banding (Causal Inverse-Vol Risk Parity)
# ---------------------------------------------------------------------------
def combine_intraday_signals_causal(
    bars: Sequence[IntradayBar],
    cfg: Optional[IntradayBreadthConfig] = None,
    sub_signals: Optional[Mapping[str, Sequence[SubSignalReading]]] = None,
) -> List[CombinedIntradaySignal]:
    """Combine the 4 orthogonal sub-signals via causal inverse-vol risk parity,
    strict cost-gating (`expected_edge_bp > edge_to_cost_ratio * round_trip_cost_bp`),
    and turnover deadband (`|target - current| < min_rebalance_delta` -> hold).
    """
    config = cfg or IntradayBreadthConfig()
    enforce_paper_shadow_only(live=False, cfg=config)

    if sub_signals is None:
        s_map: Dict[str, List[SubSignalReading]] = {
            "intraday_breakout": score_intraday_breakout_causal(bars, config),
            "lead_lag_impulse": score_lead_lag_impulse_causal(bars, config),
            "funding_boundary_reversion": score_funding_boundary_reversion_causal(bars, config),
            "intraday_overshoot": score_intraday_overshoot_causal(bars, config),
        }
    else:
        s_map = {name: list(sub_signals[name]) for name in SUBSIGNAL_NAMES}
        for name in SUBSIGNAL_NAMES:
            if len(s_map[name]) != len(bars):
                raise ValueError(f"sub-signal '{name}' length {len(s_map[name])} != len(bars) {len(bars)}")

    combined: List[CombinedIntradaySignal] = []

    # Causal EWMA variance of each sub-signal's lagged shadow returns (strictly <= t)
    sub_var: Dict[str, float] = {name: (config.sub_vol_floor ** 2) for name in SUBSIGNAL_NAMES}
    prev_sub_scores: Dict[str, float] = {name: 0.0 for name in SUBSIGNAL_NAMES}
    prev_close: Optional[float] = None
    prev_open_ts: Optional[int] = None
    prev_target: float = 0.0
    hold_age: int = 0
    halted_sticky: bool = False

    for idx, bar in enumerate(bars):
        ok, reason, open_ts, close_ts = _validate_bar_causal(bar, prev_open_ts, config)
        if reason == "UNKNOWN_TIMESTAMP_HALT":
            halted_sticky = True

        # Update causal sub-signal realized volatility using strictly lagged prev_sub_scores * realized_ret_t
        if ok and prev_close is not None and prev_close > 0.0:
            bar_ret = (float(bar.close_px) - prev_close) / prev_close
            a_v = config.sub_vol_ewma_alpha
            for name in SUBSIGNAL_NAMES:
                shadow_r = prev_sub_scores[name] * bar_ret
                if abs(prev_sub_scores[name]) > 1e-6:
                    sub_var[name] = a_v * (shadow_r * shadow_r) + (1.0 - a_v) * sub_var[name]

        # Compute causal inverse-vol risk parity weights (bounded and normalized to 1.0)
        inv_vols = {
            name: 1.0 / max(math.sqrt(max(sub_var[name], 1e-12)), config.sub_vol_floor)
            for name in SUBSIGNAL_NAMES
        }
        inv_sum = sum(inv_vols.values())
        raw_w = {name: inv_vols[name] / max(inv_sum, 1e-12) for name in SUBSIGNAL_NAMES}
        clamped_w = {name: _clamp(raw_w[name], config.min_sub_weight, config.max_sub_weight) for name in SUBSIGNAL_NAMES}
        c_sum = sum(clamped_w.values())
        sub_weights = {name: clamped_w[name] / max(c_sum, 1e-12) for name in SUBSIGNAL_NAMES}

        cur_scores = {name: float(s_map[name][idx].score) for name in SUBSIGNAL_NAMES}
        cur_edges = {name: float(s_map[name][idx].expected_edge_bp) for name in SUBSIGNAL_NAMES}

        sig_arr_ts: Optional[int] = None
        if _is_valid_ts_ms(bar.arrival_ts_ms):
            sig_arr_ts = max(close_ts, int(bar.arrival_ts_ms))
            if bar.decision_ts_ms is not None and _is_valid_ts_ms(bar.decision_ts_ms):
                sig_arr_ts = max(sig_arr_ts, int(bar.decision_ts_ms))
        sig_dec_ts: Optional[int] = (
            int(bar.decision_ts_ms)
            if bar.decision_ts_ms is not None and _is_valid_ts_ms(bar.decision_ts_ms)
            else None
        )

        if halted_sticky or not ok:
            status = "UNKNOWN_TIMESTAMP_HALT" if halted_sticky else reason
            target_w = 0.0
            prev_target = 0.0
            hold_age = 0
            combined.append(
                CombinedIntradaySignal(
                    bar_index=idx,
                    bar_open_ts_ms=open_ts,
                    bar_close_ts_ms=close_ts,
                    raw_combined_score=0.0,
                    expected_edge_bp=0.0,
                    round_trip_cost_bp=0.0,
                    edge_to_cost_multiple=0.0,
                    proposed_weight=0.0,
                    target_weight=0.0,
                    cost_gated=False,
                    deadband_held=False,
                    halted=halted_sticky,
                    status=status,
                    sub_weights=sub_weights,
                    sub_scores=cur_scores,
                    sub_edges_bp=cur_edges,
                    signal_arrival_ts_ms=sig_arr_ts,
                    symbol=bar.symbol,
                    decision_ts_ms=sig_dec_ts,
                )
            )
            continue

        prev_open_ts = open_ts
        prev_close = float(bar.close_px)
        prev_sub_scores = dict(cur_scores)

        # Combine orthogonal scores & conviction-weighted directional expected edge
        weighted_score_sum = sum(sub_weights[name] * cur_scores[name] for name in SUBSIGNAL_NAMES)
        active_conv_sum = sum(sub_weights[name] * abs(cur_scores[name]) for name in SUBSIGNAL_NAMES)

        if active_conv_sum > 1e-9:
            signed_edge_num = sum(
                sub_weights[name] * abs(cur_scores[name]) * math.copysign(cur_edges[name], cur_scores[name])
                for name in SUBSIGNAL_NAMES
                if abs(cur_scores[name]) > 1e-9
            )
            net_signed_edge_bp = signed_edge_num / active_conv_sum
            expected_edge_bp = abs(net_signed_edge_bp)
            raw_combined = _clamp(math.tanh(weighted_score_sum * config.active_signal_gain), -1.0, 1.0)
        else:
            expected_edge_bp = 0.0
            raw_combined = 0.0

        rt_cost_bp = _estimate_bar_round_trip_cost_bp(bar, config)
        edge_to_cost_mult = expected_edge_bp / max(rt_cost_bp, 1e-6)

        # Proposed target before cost-gate and deadband
        proposed_w = _clamp(raw_combined * config.max_gross_weight, -config.max_gross_weight, config.max_gross_weight)
        cost_hurdle_met = expected_edge_bp > (config.edge_to_cost_ratio * rt_cost_bp)

        cost_gated = False
        deadband_held = False
        status = "ACTIVE"

        if abs(proposed_w) <= 1e-9:
            # No active signal: time-decay hold if already positioned, else flat
            if abs(prev_target) > 1e-9:
                hold_age += 1
                if hold_age >= config.max_hold_bars:
                    target_w = 0.0
                    hold_age = 0
                    status = "TIME_EXIT_FLAT"
                else:
                    # Hold through quiet bars inside max_hold_bars to avoid needless churn
                    target_w = prev_target
                    deadband_held = True
                    status = "HOLD_DECAY_WINDOW"
            else:
                target_w = 0.0
                status = "FLAT_NO_SIGNAL"
        elif not cost_hurdle_met:
            cost_gated = True
            if abs(prev_target) > 1e-9:
                # Never block risk reduction if signal opposes held position; otherwise hold or time-exit
                if proposed_w * prev_target < 0.0:
                    target_w = 0.0
                    hold_age = 0
                    status = "COST_GATED_FLATTEN"
                else:
                    hold_age += 1
                    if hold_age >= config.max_hold_bars:
                        target_w = 0.0
                        hold_age = 0
                        status = "COST_GATED_TIME_EXIT"
                    else:
                        target_w = prev_target
                        deadband_held = True
                        status = "COST_GATED_HOLD"
            else:
                target_w = 0.0
                status = "COST_GATED_FLAT"
        else:
            # Cost hurdle met! Apply deadband / no-trade zone to prevent churn
            delta = abs(proposed_w - prev_target)
            if delta < config.min_rebalance_delta:
                target_w = prev_target
                deadband_held = True
                hold_age = hold_age + 1 if abs(prev_target) > 1e-9 else 0
                status = "DEADBAND_HOLD"
            else:
                target_w = proposed_w
                hold_age = 0
                status = "REBALANCE_EXECUTED"

        prev_target = target_w
        combined.append(
            CombinedIntradaySignal(
                bar_index=idx,
                bar_open_ts_ms=open_ts,
                bar_close_ts_ms=close_ts,
                raw_combined_score=_clean_float(raw_combined, 6),
                expected_edge_bp=_clean_float(expected_edge_bp, 4),
                round_trip_cost_bp=_clean_float(rt_cost_bp, 4),
                edge_to_cost_multiple=_clean_float(edge_to_cost_mult, 4),
                proposed_weight=_clean_float(proposed_w, 6),
                target_weight=_clean_float(target_w, 6),
                cost_gated=cost_gated,
                deadband_held=deadband_held,
                halted=False,
                status=status,
                sub_weights=sub_weights,
                sub_scores=cur_scores,
                sub_edges_bp=cur_edges,
                signal_arrival_ts_ms=sig_arr_ts,
                symbol=bar.symbol,
                decision_ts_ms=sig_dec_ts,
            )
        )

    return combined


# ---------------------------------------------------------------------------
# Realistic Execution Simulator (>= 1 Bar Lag, No Mid Fills, Hourly Funding)
# ---------------------------------------------------------------------------
def simulate_intraday_breadth_engine(
    bars: Sequence[IntradayBar],
    cfg: Optional[IntradayBreadthConfig] = None,
    starting_capital_usd: float = 200_000.0,
    live: bool = False,
    precomputed_signals: Optional[Sequence[CombinedIntradaySignal]] = None,
    cost_mult_override: Optional[float] = None,
) -> Dict[str, Any]:
    """Simulate the Intraday High-Breadth Engine with strict >= 1 bar lag & no mid fills.

    Signal emitted at close of bar `t - 1` executes at open of bar `t`, crossing
    executable half-spread + maker/taker blended fee + latency slippage, with
    tick/lot rounding, $10 minimum notional, depth-capped partial fills, and
    exact UTC hourly funding settlement.
    """
    config = cfg or IntradayBreadthConfig()
    enforce_paper_shadow_only(live=live, cfg=config)
    if not _is_finite_number(starting_capital_usd) or float(starting_capital_usd) <= 0.0:
        raise ValueError(f"starting_capital_usd must be finite > 0, got {starting_capital_usd!r}")
    if cost_mult_override is not None and (not _is_finite_number(cost_mult_override) or float(cost_mult_override) <= 0.0):
        raise ValueError(f"cost_mult_override must be finite > 0, got {cost_mult_override!r}")

    if not bars:
        return {
            "engine": "intraday_breadth_engine",
            "execution_mode": EXECUTION_MODE,
            "live_order_capable": LIVE_ORDER_CAPABLE,
            "candidate_status": CANDIDATE_STATUS,
            "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
            "gross_metrics": compute_deflated_sharpe_stats([], periods_per_year=HOURS_PER_YEAR),
            "net_metrics": compute_deflated_sharpe_stats([], periods_per_year=HOURS_PER_YEAR),
            "gross_returns": [],
            "net_returns": [],
            "held_weights": [],
            "executed_weights": [],
            "equity_curve": [],
            "total_trades": 0,
            "total_turnover": 0.0,
            "partial_fills": 0,
            "rejected_orders": 0,
            "final_equity_usd": _clean_float(starting_capital_usd, 2),
            "cost_breakdown": {
                "spread_cost": 0.0,
                "fee_cost": 0.0,
                "slippage_cost": 0.0,
                "funding_pnl": 0.0,
                "total_exec_cost": 0.0,
            },
            "breadth_diagnostics": {
                "annualized_trades": 0.0,
                "effective_breadth_annual": 0.0,
                "breadth_multiplier_vs_daily": 0.0,
                "realized_ic": 0.0,
                "implied_grinold_ir": 0.0,
                "signal_enb": 0.0,
                "lag1_return_autocorr": 0.0,
            },
            "signals_summary": {
                "total_bars": 0,
                "cost_gated_bars": 0,
                "deadband_held_bars": 0,
                "halted_bars": 0,
            },
        }

    signals = list(precomputed_signals) if precomputed_signals is not None else combine_intraday_signals_causal(bars, config)
    if len(signals) != len(bars):
        raise ValueError("precomputed_signals length must match bars length")

    eff_cost_mult = float(config.cost_mult if cost_mult_override is None else cost_mult_override)
    fee_bp = _blended_fee_bp(config)

    equity = float(starting_capital_usd)
    peak_equity = equity
    dd_halted = False
    open_halted_sticky = False
    exec_w = 0.0
    held_qty = 0.0
    pending_reduce_only = False
    pending_reduction_target_w: Optional[float] = None
    pending_reduction_sig_idx: Optional[int] = None
    prev_valid_close: Optional[float] = None
    prev_seen_open_ts: Optional[int] = None
    prev_close_valid_open_ts: Optional[int] = None

    # Strictly causal prior arrived state: only signals & closing BBO/depth whose
    # arrival timestamp <= bar_t.bar_open_ts_ms are visible at bar t open!
    # Tuple: (bar_idx, sig_arrival_ts_ms, signal, close_hs_frac, close_bid_depth, close_ask_depth)
    pending_arrivals: List[Tuple[int, int, CombinedIntradaySignal, Optional[float], Optional[float], Optional[float]]] = []
    latest_arrived_sig_idx: Optional[int] = None
    latest_arrived_sig: Optional[CombinedIntradaySignal] = None
    prior_hs_frac: Optional[float] = None
    prior_bid_depth: Optional[float] = None
    prior_ask_depth: Optional[float] = None

    gross_returns: List[float] = []
    net_returns: List[float] = []
    held_weights: List[float] = []
    executed_weights: List[float] = []
    equity_curve: List[float] = []
    open_exec_prices: List[Optional[float]] = []
    open_exec_deltas: List[float] = []
    open_exec_signal_indices: List[Optional[int]] = []

    total_trades = 0
    total_turnover = 0.0
    partial_fills = 0
    rejected_orders = 0
    deferred_late_signals = 0
    cost_breakdown = {
        "spread_cost": 0.0,
        "fee_cost": 0.0,
        "slippage_cost": 0.0,
        "funding_pnl": 0.0,
        "total_exec_cost": 0.0,
    }

    # For IC and breadth diagnostics
    lagged_scores_for_ic: List[float] = []
    next_bar_rets_for_ic: List[float] = []
    sub_activity_totals: Dict[str, float] = {name: 0.0 for name in SUBSIGNAL_NAMES}

    for t, (bar, sig_t) in enumerate(zip(bars, signals)):
        prev_w = exec_w
        held_weights.append(_clean_float(prev_w, 6))

        bar_gap_pnl = 0.0
        bar_intrabar_pnl = 0.0
        bar_funding = 0.0
        bar_spread = 0.0
        bar_fee = 0.0
        bar_slip = 0.0
        bar_open_exec_px: Optional[float] = None
        bar_open_exec_delta: float = 0.0
        bar_open_sig_idx: Optional[int] = None

        # -------------------------------------------------------------------
        # Phase 1: BAR `t` OPEN — strictly causal prior state ONLY!
        # NEVER consults `sig_t`, bar `t`'s closing validation, closing BBO,
        # closing depth, volume, or close price!
        # -------------------------------------------------------------------
        open_ts_valid = _is_valid_ts_ms(bar.bar_open_ts_ms) and (
            prev_seen_open_ts is None or int(bar.bar_open_ts_ms) > prev_seen_open_ts
        )
        if not open_ts_valid:
            open_halted_sticky = True
            open_ts_cur = int(bar.bar_open_ts_ms) if _is_valid_ts_ms(bar.bar_open_ts_ms) else 0
        else:
            open_ts_cur = int(bar.bar_open_ts_ms)
            prev_seen_open_ts = open_ts_cur

        # Promote ONLY prior signals & closing BBO/depth that actually arrived
        # AT OR BEFORE bar `t`'s open (`sig_arrival_ts_ms <= bar_t.bar_open_ts_ms`).
        if open_ts_valid and pending_arrivals:
            still_pending: List[
                Tuple[int, int, CombinedIntradaySignal, Optional[float], Optional[float], Optional[float]]
            ] = []
            for ev in pending_arrivals:
                ev_idx, ev_arr_ts, ev_sig, ev_hs, ev_bd, ev_ad = ev
                if ev_arr_ts <= open_ts_cur:
                    latest_arrived_sig_idx = ev_idx
                    latest_arrived_sig = ev_sig
                    if ev_hs is not None:
                        prior_hs_frac = ev_hs
                    if ev_bd is not None:
                        prior_bid_depth = ev_bd
                    if ev_ad is not None:
                        prior_ask_depth = ev_ad
                else:
                    still_pending.append(ev)
                    deferred_late_signals += 1
            pending_arrivals = still_pending

        open_px_valid = _is_finite_number(bar.open_px) and float(bar.open_px) > 0.0

        # Decide opening desired weight strictly from prior arrived causal state
        if open_halted_sticky or dd_halted:
            signal_desired_w = 0.0
        elif latest_arrived_sig is None:
            signal_desired_w = prev_w
        elif latest_arrived_sig.halted:
            signal_desired_w = 0.0
        else:
            signal_desired_w = float(latest_arrived_sig.target_weight)

        # Finding H5: Explicit non-overridable pending reduction target.
        # Once a close or risk reduction is pending (e.g., deferred due to zero depth,
        # sub-$10 partial depth, invalid quote, or invalid/duplicate timestamp), a newer
        # opening long/short signal CANNOT overwrite or loosen it until the pending
        # reduction executes. Only a strictly tighter same-side reduction toward 0.0 may
        # further tighten the pending target.
        active_sig_idx = latest_arrived_sig_idx
        if abs(prev_w) <= 1e-12:
            pending_reduction_target_w = None
            pending_reduction_sig_idx = None
            pending_reduce_only = False
            desired_w = signal_desired_w
        elif pending_reduction_target_w is not None:
            if (
                abs(signal_desired_w) < abs(pending_reduction_target_w) - 1e-12
                and (signal_desired_w * prev_w >= 0.0)
            ):
                pending_reduction_target_w = 0.0 if abs(signal_desired_w) < 1e-12 else signal_desired_w
                pending_reduction_sig_idx = latest_arrived_sig_idx
            desired_w = (
                0.0
                if abs(pending_reduction_target_w) < 1e-12
                else math.copysign(min(abs(prev_w), abs(pending_reduction_target_w)), prev_w)
            )
            pending_reduce_only = True
            if pending_reduction_sig_idx is not None:
                active_sig_idx = pending_reduction_sig_idx
        else:
            desired_w = signal_desired_w

        is_full_close_req = abs(desired_w) < 1e-12 and abs(prev_w) > 1e-12
        is_reduction_req = (
            abs(prev_w) > 1e-12
            and abs(desired_w) < abs(prev_w) - 1e-12
            and (desired_w * prev_w >= 0.0)
        )

        if open_ts_valid and open_px_valid:
            o_px = float(bar.open_px)
            if prev_valid_close is not None and prev_valid_close > 0.0 and abs(prev_w) > 1e-12:
                bar_gap_pnl = prev_w * ((o_px - prev_valid_close) / prev_valid_close)

            # Execute rebalance at bar `t` OPEN from `prev_w` -> `desired_w` (NO MID FILLS!)
            delta_w = desired_w - prev_w
            skip_dust_topup = (
                not is_full_close_req
                and not is_reduction_req
                and abs(prev_w) > 1e-9
                and abs(delta_w) < config.min_rebalance_delta
            )
            if abs(delta_w) > 1e-9 and not skip_dust_topup:
                is_reduction = is_reduction_req
                is_full_close = is_full_close_req
                side = "buy" if delta_w > 0.0 else "sell"

                # Construct open-of-bar executable bid/ask strictly from opening quotes
                # OR prior-bar already-arrived half-spread (NEVER bar `t`'s closing BBO!)
                open_quote_valid = True
                if bar.open_bid_px is not None or bar.open_ask_px is not None:
                    if (
                        bar.open_bid_px is not None
                        and bar.open_ask_px is not None
                        and _is_finite_number(bar.open_bid_px)
                        and _is_finite_number(bar.open_ask_px)
                        and float(bar.open_ask_px) > float(bar.open_bid_px) > 0.0
                    ):
                        o_bid = float(bar.open_bid_px)
                        o_ask = float(bar.open_ask_px)
                    else:
                        open_quote_valid = False
                        o_bid = 0.0
                        o_ask = 0.0
                else:
                    eff_hs_frac = prior_hs_frac if (prior_hs_frac is not None and prior_hs_frac > 0.0) else 1.5e-4
                    o_bid = o_px * (1.0 - eff_hs_frac)
                    o_ask = o_px * (1.0 + eff_hs_frac)
                    open_quote_valid = o_ask > o_bid > 0.0

                # Opening liquidity depth strictly from opening depth OR prior-bar
                # already-arrived depth (NEVER bar `t`'s closing depth!)
                if side == "buy":
                    if bar.open_ask_depth_usd is not None:
                        avail_depth = (
                            float(bar.open_ask_depth_usd)
                            if _is_finite_number(bar.open_ask_depth_usd) and float(bar.open_ask_depth_usd) >= 0.0
                            else 0.0
                        )
                    elif prior_ask_depth is not None and prior_ask_depth >= 0.0:
                        avail_depth = prior_ask_depth
                    else:
                        avail_depth = 0.0
                else:
                    if bar.open_bid_depth_usd is not None:
                        avail_depth = (
                            float(bar.open_bid_depth_usd)
                            if _is_finite_number(bar.open_bid_depth_usd) and float(bar.open_bid_depth_usd) >= 0.0
                            else 0.0
                        )
                    elif prior_bid_depth is not None and prior_bid_depth >= 0.0:
                        avail_depth = prior_bid_depth
                    else:
                        avail_depth = 0.0

                # Finding H5: Route ALL orders (opens, additions, reductions, AND full closes)
                # through the EXACT SAME valid-quote, depth-participation, lot-rounding, and
                # $10 minimum-notional checks. Keep pending reduce-only intent locked until
                # executed — never phantom-fill when quote/depth/min-notional fails.
                req_usd = abs(delta_w) * max(equity, 1.0)
                max_fill_usd = config.max_depth_participation * max(avail_depth, 0.0)
                new_held_qty = held_qty
                exec_px = round_to_tick(o_ask if side == "buy" else o_bid, config.tick_size, side) if open_quote_valid else 0.0

                if (not open_quote_valid) or exec_px <= 0.0 or avail_depth <= 0.0 or max_fill_usd <= 0.0:
                    rejected_orders += 1
                    actual_delta = 0.0
                    if is_reduction or is_full_close:
                        pending_reduction_target_w = 0.0 if is_full_close else desired_w
                        if pending_reduction_sig_idx is None:
                            pending_reduction_sig_idx = active_sig_idx
                        pending_reduce_only = True
                else:
                    if is_full_close and abs(held_qty) > 1e-12:
                        req_notional_usd = abs(held_qty) * exec_px
                        depth_limited = (req_notional_usd > max_fill_usd) or (req_usd > max_fill_usd)
                        if depth_limited:
                            qty = min(
                                abs(held_qty),
                                round_to_lot(max_fill_usd / max(exec_px, 1e-9), config.lot_size),
                            )
                        else:
                            qty = round_to_lot(abs(held_qty), config.lot_size)
                    else:
                        depth_limited = req_usd > max_fill_usd
                        fill_usd = max_fill_usd if depth_limited else req_usd
                        qty = round_to_lot(fill_usd / max(exec_px, 1e-9), config.lot_size)
                        if is_reduction and abs(held_qty) > 1e-12:
                            qty = min(abs(held_qty), qty)

                    fill_rounded_usd = qty * exec_px
                    sub_min_notional = fill_rounded_usd < config.min_order_usd

                    if qty <= 0.0 or sub_min_notional:
                        rejected_orders += 1
                        actual_delta = 0.0
                        if is_full_close or (is_reduction and (depth_limited or req_usd >= config.min_order_usd)):
                            pending_reduction_target_w = 0.0 if is_full_close else desired_w
                            if pending_reduction_sig_idx is None:
                                pending_reduction_sig_idx = active_sig_idx
                            pending_reduce_only = True
                    else:
                        if depth_limited:
                            partial_fills += 1
                        if is_full_close and abs(held_qty) > 1e-12:
                            if (not depth_limited) and qty >= abs(held_qty) - 1e-12:
                                actual_delta = delta_w
                                new_held_qty = 0.0
                                pending_reduction_target_w = None
                                pending_reduction_sig_idx = None
                                pending_reduce_only = False
                            else:
                                close_frac = min(1.0, qty / max(abs(held_qty), 1e-12))
                                actual_delta = delta_w * close_frac
                                new_held_qty = held_qty + math.copysign(qty, delta_w)
                                if abs(new_held_qty) <= 1e-12 or abs(prev_w + actual_delta) < 1e-12:
                                    actual_delta = -prev_w
                                    new_held_qty = 0.0
                                    pending_reduction_target_w = None
                                    pending_reduction_sig_idx = None
                                    pending_reduce_only = False
                                else:
                                    pending_reduction_target_w = 0.0
                                    if pending_reduction_sig_idx is None:
                                        pending_reduction_sig_idx = active_sig_idx
                                    pending_reduce_only = True
                        else:
                            actual_delta = math.copysign(
                                min(abs(delta_w), fill_rounded_usd / max(equity, 1.0)),
                                delta_w,
                            )
                            new_held_qty = held_qty + math.copysign(qty, delta_w)
                            if is_reduction or is_full_close:
                                post_w_est = prev_w + actual_delta
                                if (not depth_limited) or abs(post_w_est) < 1e-12:
                                    pending_reduction_target_w = None
                                    pending_reduction_sig_idx = None
                                    pending_reduce_only = False
                                else:
                                    pending_reduction_target_w = 0.0 if is_full_close else desired_w
                                    if pending_reduction_sig_idx is None:
                                        pending_reduction_sig_idx = active_sig_idx
                                    pending_reduce_only = True
                            else:
                                pending_reduction_target_w = None
                                pending_reduction_sig_idx = None
                                pending_reduce_only = False

                if abs(actual_delta) > 1e-12:
                    hs_bp = ((o_ask - o_bid) / (o_ask + o_bid)) * 1e4
                    if (
                        active_sig_idx is not None
                        and _is_valid_ts_ms(bars[active_sig_idx].arrival_ts_ms)
                        and _is_valid_ts_ms(bars[active_sig_idx].bar_open_ts_ms)
                    ):
                        src_bar = bars[active_sig_idx]
                        prev_arr_lat_ms = max(
                            0,
                            int(src_bar.arrival_ts_ms) - (int(src_bar.bar_open_ts_ms) + int(src_bar.bar_duration_ms)),
                        )
                    else:
                        prev_arr_lat_ms = 0
                    slip_bp = config.base_slippage_bp + config.latency_slip_bp_per_sec * (prev_arr_lat_ms / 1000.0)

                    turn = abs(actual_delta)
                    bar_spread = turn * (hs_bp * 1e-4) * eff_cost_mult
                    bar_fee = turn * (fee_bp * 1e-4) * eff_cost_mult
                    bar_slip = turn * (slip_bp * 1e-4) * eff_cost_mult

                    exec_w = prev_w + actual_delta
                    held_qty = round(new_held_qty, 10)
                    if abs(exec_w) < 1e-12:
                        exec_w = 0.0
                        held_qty = 0.0
                        pending_reduction_target_w = None
                        pending_reduction_sig_idx = None
                        pending_reduce_only = False
                    total_turnover += turn
                    total_trades += 1
                    bar_open_exec_px = exec_px
                    bar_open_exec_delta = actual_delta
                    bar_open_sig_idx = active_sig_idx
        else:
            # Finding H5(a): Invalid/duplicate opening timestamp or corrupt open_px ->
            # ZERO execution! Preserve open position (no phantom close with missing
            # execution price) and lock pending reduce-only close for the next valid bar.
            if is_reduction_req or is_full_close_req or (open_halted_sticky and abs(prev_w) > 1e-12):
                rejected_orders += 1
                pending_reduction_target_w = 0.0 if (is_full_close_req or open_halted_sticky) else desired_w
                if pending_reduction_sig_idx is None:
                    pending_reduction_sig_idx = active_sig_idx
                pending_reduce_only = True

        # -------------------------------------------------------------------
        # Phase 2: BAR `t` CLOSE — mark-to-market, funding & enqueue bar `t`
        # signal + closing BBO/depth strictly gated on arrival timestamp!
        # -------------------------------------------------------------------
        close_ok, close_reason, close_open_ts, close_ts = _validate_bar_causal(
            bar, prev_close_valid_open_ts, config
        )
        close_hs_for_next: Optional[float] = None
        close_bd_for_next: Optional[float] = None
        close_ad_for_next: Optional[float] = None

        if close_ok:
            prev_close_valid_open_ts = close_open_ts
            c_px = float(bar.close_px)
            if open_ts_valid and open_px_valid:
                o_px = float(bar.open_px)
                if latest_arrived_sig is not None:
                    lagged_scores_for_ic.append(float(latest_arrived_sig.raw_combined_score))
                    next_bar_rets_for_ic.append((c_px - o_px) / o_px)

                # Realize intrabar return on post-rebalance weight `exec_w`
                if abs(exec_w) > 1e-12:
                    bar_intrabar_pnl = exec_w * ((c_px - o_px) / o_px)

                    # Exact hourly (or venue interval) funding settlement at bar close boundary
                    interval_ms = int(bar.funding_interval_h) * MS_PER_HOUR
                    if interval_ms > 0 and (close_ts % interval_ms == 0):
                        # Long pays positive funding rate, short receives (GROUND_TRUTH.md §1.1)
                        bar_funding = -exec_w * float(bar.funding_rate_1h)

            prev_valid_close = c_px
            close_hs_for_next = (float(bar.ask_px) - float(bar.bid_px)) / (float(bar.ask_px) + float(bar.bid_px))
            close_bd_for_next = float(bar.bid_depth_usd)
            close_ad_for_next = float(bar.ask_depth_usd)

        # Finding H4: Validate cached signal identity, source-bar alignment, and provenance
        # timestamps against the ACTUAL current `bar` passed into simulation. Compute:
        #   earliest_executable_ts_ms = max(source_bar.close_ts_ms, source_bar.arrival_ts_ms,
        #                                   source_bar.decision_ts_ms, sig.decision_ts_ms,
        #                                   sig.signal_arrival_ts_ms, sig.arrival_ts_ms)
        # so a cached signal from a timely feed can NEVER execute before its actual source bar arrives!
        if not isinstance(sig_t, CombinedIntradaySignal):
            raise TypeError(f"signals[{t}] must be CombinedIntradaySignal, got {type(sig_t).__name__}")
        if isinstance(sig_t.bar_index, bool) or int(sig_t.bar_index) != t:
            raise ValueError(
                f"cached signal alignment mismatch at index {t}: sig.bar_index={sig_t.bar_index!r}"
            )
        if sig_t.symbol is not None and str(sig_t.symbol) != str(bar.symbol):
            raise ValueError(
                f"cached signal symbol mismatch at index {t}: sig.symbol={sig_t.symbol!r} != bar.symbol={bar.symbol!r}"
            )

        bar_has_valid_bounds = (
            _is_valid_ts_ms(bar.bar_open_ts_ms)
            and _is_valid_ts_ms(bar.bar_duration_ms)
            and int(bar.bar_duration_ms) > 0
        )
        if bar_has_valid_bounds:
            actual_open_ts = int(bar.bar_open_ts_ms)
            actual_close_ts = actual_open_ts + int(bar.bar_duration_ms)
            if (
                isinstance(sig_t.bar_open_ts_ms, bool)
                or int(sig_t.bar_open_ts_ms) != actual_open_ts
                or isinstance(sig_t.bar_close_ts_ms, bool)
                or int(sig_t.bar_close_ts_ms) != actual_close_ts
            ):
                raise ValueError(
                    f"cached signal bar-timestamp mismatch at index {t}: "
                    f"sig=[{sig_t.bar_open_ts_ms}, {sig_t.bar_close_ts_ms}] != "
                    f"bar=[{actual_open_ts}, {actual_close_ts}]"
                )
        else:
            actual_close_ts = 0

        sig_ts_candidates: List[int] = []
        if sig_t.signal_arrival_ts_ms is not None:
            if not _is_valid_ts_ms(sig_t.signal_arrival_ts_ms):
                raise ValueError(
                    f"signals[{t}] has invalid signal_arrival_ts_ms={sig_t.signal_arrival_ts_ms!r}"
                )
            sig_ts_candidates.append(int(sig_t.signal_arrival_ts_ms))
        sig_dec_ts = getattr(sig_t, "decision_ts_ms", None)
        if sig_dec_ts is not None:
            if not _is_valid_ts_ms(sig_dec_ts):
                raise ValueError(f"signals[{t}] has invalid decision_ts_ms={sig_dec_ts!r}")
            sig_ts_candidates.append(int(sig_dec_ts))
        sig_raw_arr_ts = getattr(sig_t, "arrival_ts_ms", None)
        if sig_raw_arr_ts is not None:
            if not _is_valid_ts_ms(sig_raw_arr_ts):
                raise ValueError(f"signals[{t}] has invalid arrival_ts_ms={sig_raw_arr_ts!r}")
            sig_ts_candidates.append(int(sig_raw_arr_ts))

        eff_sig_t = sig_t
        if not close_ok:
            if close_reason == "UNKNOWN_TIMESTAMP_HALT":
                open_halted_sticky = True
                eff_sig_t = replace(
                    sig_t,
                    raw_combined_score=0.0,
                    expected_edge_bp=0.0,
                    proposed_weight=0.0,
                    target_weight=0.0,
                    halted=True,
                    status="UNKNOWN_TIMESTAMP_HALT",
                )
            else:
                # Finding H4: ANY source-bar validation rejection (non-finite OHLC/volume/
                # funding, low > high, crossed book, unclosed/unarrived/stale bar, etc.) MUST
                # suppress cached/precomputed targets completely while keeping the arrival gate intact!
                eff_sig_t = replace(
                    sig_t,
                    raw_combined_score=0.0,
                    expected_edge_bp=0.0,
                    proposed_weight=0.0,
                    target_weight=0.0,
                    halted=bool(sig_t.halted),
                    status=close_reason,
                )

        earliest_executable_ts_ms: Optional[int] = None
        if bar_has_valid_bounds and _is_valid_ts_ms(bar.arrival_ts_ms):
            ts_bounds: List[int] = [actual_close_ts, int(bar.arrival_ts_ms)]
            if bar.decision_ts_ms is not None and _is_valid_ts_ms(bar.decision_ts_ms):
                ts_bounds.append(int(bar.decision_ts_ms))
            ts_bounds.extend(sig_ts_candidates)
            earliest_executable_ts_ms = max(ts_bounds)
        elif eff_sig_t.halted and open_ts_valid:
            earliest_executable_ts_ms = max([open_ts_cur] + sig_ts_candidates)

        if earliest_executable_ts_ms is not None:
            pending_arrivals.append(
                (t, int(earliest_executable_ts_ms), eff_sig_t, close_hs_for_next, close_bd_for_next, close_ad_for_next)
            )

        # Track sub-signal conviction contributions for ENB diagnostic
        for name in SUBSIGNAL_NAMES:
            sub_activity_totals[name] += abs(float(sig_t.sub_scores.get(name, 0.0)))

        bar_gross = bar_gap_pnl + bar_intrabar_pnl + bar_funding
        bar_exec_cost = bar_spread + bar_fee + bar_slip
        bar_net = bar_gross - bar_exec_cost

        equity *= max(1e-6, 1.0 + bar_net)
        if equity > peak_equity:
            peak_equity = equity
        cur_dd = (peak_equity - equity) / peak_equity if peak_equity > 0.0 else 0.0
        if cur_dd >= config.max_drawdown_halt:
            dd_halted = True

        executed_weights.append(_clean_float(exec_w, 6))
        gross_returns.append(_clean_float(bar_gross, 8))
        net_returns.append(_clean_float(bar_net, 8))
        equity_curve.append(_clean_float(equity, 2))
        open_exec_prices.append(None if bar_open_exec_px is None else _clean_float(bar_open_exec_px, 8))
        open_exec_deltas.append(_clean_float(bar_open_exec_delta, 6))
        open_exec_signal_indices.append(bar_open_sig_idx)

        cost_breakdown["spread_cost"] += bar_spread
        cost_breakdown["fee_cost"] += bar_fee
        cost_breakdown["slippage_cost"] += bar_slip
        cost_breakdown["funding_pnl"] += bar_funding
        cost_breakdown["total_exec_cost"] += bar_exec_cost

    # Infer periods/year causally from bar 0's duration (invariant to future truncation/shuffling!)
    first_dur_ms = int(bars[0].bar_duration_ms) if _is_valid_ts_ms(bars[0].bar_duration_ms) and bars[0].bar_duration_ms > 0 else 300_000
    periods_per_year = (DAYS_PER_YEAR * float(MS_PER_DAY)) / float(first_dur_ms)
    n_bars = len(bars)

    gross_stats = compute_deflated_sharpe_stats(gross_returns, periods_per_year=periods_per_year)
    net_stats = compute_deflated_sharpe_stats(net_returns, periods_per_year=periods_per_year)

    # Effective breadth BR diagnostic (Grinold's Fundamental Law)
    years_elapsed = max(float(n_bars) / periods_per_year, 1e-6)
    ann_trades = float(total_trades) / years_elapsed
    act_sum = sum(sub_activity_totals.values())
    if act_sum > 1e-12:
        shares = [v / act_sum for v in sub_activity_totals.values()]
        hhi = sum(p * p for p in shares)
        signal_enb = 1.0 / max(hhi, 1e-9)
    else:
        signal_enb = 0.0

    # Lag-1 autocorrelation of active bar returns
    active_rets = [r for r, w in zip(net_returns, executed_weights) if abs(w) > 1e-9]
    rho1 = _pearson_corr(active_rets[:-1], active_rets[1:]) if len(active_rets) >= 4 else 0.0
    serial_adj = _clamp((1.0 - rho1) / max(1.0 + rho1, 0.25), 0.20, 1.50)

    # Effective independent annual breadth (accounting for round-trip pairs + signal ENB + autocorrelation)
    eff_bets_ann = 0.5 * ann_trades * max(signal_enb / 2.0, 0.5) * serial_adj
    breadth_mult = eff_bets_ann / DAYS_PER_YEAR
    realized_ic = _pearson_corr(lagged_scores_for_ic, next_bar_rets_for_ic)
    implied_ir = realized_ic * math.sqrt(max(eff_bets_ann, 0.0))

    cb_rounded = {
        "spread_cost": _clean_float(cost_breakdown["spread_cost"], 8),
        "fee_cost": _clean_float(cost_breakdown["fee_cost"], 8),
        "slippage_cost": _clean_float(cost_breakdown["slippage_cost"], 8),
        "funding_pnl": _clean_float(cost_breakdown["funding_pnl"], 8),
    }
    cb_rounded["total_exec_cost"] = _clean_float(
        cb_rounded["spread_cost"] + cb_rounded["fee_cost"] + cb_rounded["slippage_cost"], 8
    )

    return {
        "engine": "intraday_breadth_engine",
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "candidate_status": CANDIDATE_STATUS,
        "advisory_only": ADVISORY_ONLY,
        "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
        "periods_per_year": _clean_float(periods_per_year, 2),
        "cost_mult": _clean_float(eff_cost_mult, 4),
        "gross_metrics": gross_stats,
        "net_metrics": net_stats,
        "gross_returns": gross_returns,
        "net_returns": net_returns,
        "held_weights": held_weights,
        "executed_weights": executed_weights,
        "equity_curve": equity_curve,
        "open_exec_prices": open_exec_prices,
        "open_exec_deltas": open_exec_deltas,
        "open_exec_signal_indices": open_exec_signal_indices,
        "deferred_late_signals": int(deferred_late_signals),
        "total_trades": int(total_trades),
        "total_turnover": _clean_float(total_turnover, 6),
        "annualized_turnover": _clean_float(total_turnover / years_elapsed, 4),
        "partial_fills": int(partial_fills),
        "rejected_orders": int(rejected_orders),
        "pending_reduce_only": bool(pending_reduce_only),
        "pending_reduction_target_w": (
            None if pending_reduction_target_w is None else _clean_float(pending_reduction_target_w, 6)
        ),
        "starting_capital_usd": _clean_float(starting_capital_usd, 2),
        "final_equity_usd": _clean_float(equity, 2),
        "cost_breakdown": cb_rounded,
        "breadth_diagnostics": {
            "annualized_trades": _clean_float(ann_trades, 2),
            "effective_breadth_annual": _clean_float(eff_bets_ann, 2),
            "breadth_multiplier_vs_daily": _clean_float(breadth_mult, 3),
            "realized_ic": _clean_float(realized_ic, 4),
            "implied_grinold_ir": _clean_float(implied_ir, 4),
            "signal_enb": _clean_float(signal_enb, 4),
            "lag1_return_autocorr": _clean_float(rho1, 4),
        },
        "signals_summary": {
            "total_bars": int(n_bars),
            "cost_gated_bars": sum(1 for s in signals if s.cost_gated),
            "deadband_held_bars": sum(1 for s in signals if s.deadband_held),
            "halted_bars": sum(1 for s in signals if s.halted),
            "active_target_bars": sum(1 for s in signals if abs(s.target_weight) > 1e-9),
        },
    }


# ---------------------------------------------------------------------------
# Cost Stress (1.0x / 1.5x / 2.0x / 3.0x) & Almgren-Chriss Capacity Scaling
# ---------------------------------------------------------------------------
def run_cost_stress_sweep(
    bars: Sequence[IntradayBar],
    cfg: Optional[IntradayBreadthConfig] = None,
    starting_capital_usd: float = 200_000.0,
    multipliers: Sequence[float] = DEFAULT_COST_STRESS_MULTS,
) -> Dict[str, Any]:
    """Evaluate identical base-gated execution path across 1.0x / 1.5x / 2.0x / 3.0x cost stress."""
    config = cfg or IntradayBreadthConfig()
    enforce_paper_shadow_only(live=False, cfg=config)
    ordered_mults = sorted(float(m) for m in multipliers)
    base_signals = combine_intraday_signals_causal(bars, config)

    rows: List[Dict[str, Any]] = []
    for mult in ordered_mults:
        sim = simulate_intraday_breadth_engine(
            bars,
            cfg=config,
            starting_capital_usd=starting_capital_usd,
            live=False,
            precomputed_signals=base_signals,
            cost_mult_override=mult,
        )
        rows.append(
            {
                "cost_mult": _clean_float(mult, 2),
                "net_sharpe": sim["net_metrics"]["sharpe"],
                "gross_sharpe": sim["gross_metrics"]["sharpe"],
                "cumulative_return": sim["net_metrics"]["cumulative_return"],
                "max_drawdown": sim["net_metrics"]["max_drawdown"],
                "final_equity_usd": sim["final_equity_usd"],
                "total_trades": sim["total_trades"],
                "total_turnover": sim["total_turnover"],
                "total_exec_cost": sim["cost_breakdown"]["total_exec_cost"],
                "dsr": sim["net_metrics"]["dsr"],
            }
        )

    sharpes = [r["net_sharpe"] for r in rows]
    costs = [r["total_exec_cost"] for r in rows]
    monotonic_sharpe = all(sharpes[i] >= sharpes[i + 1] - 1e-9 for i in range(len(sharpes) - 1))
    monotonic_cost = all(costs[i] <= costs[i + 1] + 1e-9 for i in range(len(costs) - 1))

    return {
        "multipliers": [_clean_float(m, 2) for m in ordered_mults],
        "rows": rows,
        "monotonic_sharpe_decay": bool(monotonic_sharpe),
        "monotonic_cost_increase": bool(monotonic_cost),
    }


def compute_almgren_chriss_capacity_curve(
    sim_result: Mapping[str, Any],
    cfg: Optional[IntradayBreadthConfig] = None,
    aum_tiers_usd: Sequence[float] = DEFAULT_AUM_TIERS_USD,
    asset_daily_vol: float = 0.035,
) -> Dict[str, Any]:
    """Almgren-Chriss square-root temporary + permanent market impact curve ($100k -> $250M).

        impact_bp(AUM) = 10_000 * (Y_temp + Y_perm) * sigma_daily * sqrt(Q_daily / ADV)
        Q_daily = AUM * daily_turnover
    """
    config = cfg or IntradayBreadthConfig()
    enforce_paper_shadow_only(live=False, cfg=config)

    tiers = sorted(float(x) for x in aum_tiers_usd)
    if not tiers or tiers[0] <= 0.0:
        raise ValueError("aum_tiers_usd must contain positive finite values")

    gross_rets = [float(x) for x in sim_result.get("gross_returns", [])]
    ppy = float(sim_result.get("periods_per_year", HOURS_PER_YEAR * 12.0))
    ann_turn = float(sim_result.get("annualized_turnover", 0.0))
    daily_turn = ann_turn / DAYS_PER_YEAR

    n = len(gross_rets)
    if n < 2:
        gross_ann_ret = 0.0
        ann_vol = 0.0
    else:
        mu = sum(gross_rets) / n
        var = sum((r - mu) ** 2 for r in gross_rets) / (n - 1)
        gross_ann_ret = mu * ppy
        ann_vol = math.sqrt(max(var, 0.0)) * math.sqrt(ppy)

    base_fee_bp = _blended_fee_bp(config)
    base_half_spread_bp = 1.5
    fixed_oneway_bp = base_fee_bp + base_half_spread_bp + config.base_slippage_bp
    fixed_drag_ann = ann_turn * (fixed_oneway_bp / 10_000.0)
    mu_zero_impact = gross_ann_ret - fixed_drag_ann
    sr_zero_impact = (mu_zero_impact / ann_vol) if ann_vol > 1e-12 else 0.0

    y_total = config.impact_y_temp + config.impact_y_perm
    adv = max(float(config.effective_adv_usd), 1.0)
    vol_d = max(float(asset_daily_vol), 1e-4)

    points: List[Dict[str, Any]] = []
    for aum in tiers:
        q_daily = aum * daily_turn
        pov = q_daily / adv
        sqrt_pov = math.sqrt(max(pov, 0.0))
        temp_bp = 10_000.0 * config.impact_y_temp * vol_d * sqrt_pov
        perm_bp = 10_000.0 * config.impact_y_perm * vol_d * sqrt_pov
        impact_bp = temp_bp + perm_bp
        total_oneway_bp = fixed_oneway_bp + impact_bp
        ann_drag = ann_turn * (total_oneway_bp / 10_000.0)
        ann_net = gross_ann_ret - ann_drag
        net_sr = (ann_net / ann_vol) if ann_vol > 1e-12 else 0.0

        points.append(
            {
                "aum_usd": _clean_float(aum, 2),
                "daily_notional_usd": _clean_float(q_daily, 2),
                "participation_rate": _clean_float(pov, 6),
                "temp_impact_bp": _clean_float(temp_bp, 4),
                "perm_impact_bp": _clean_float(perm_bp, 4),
                "market_impact_bp": _clean_float(impact_bp, 4),
                "total_oneway_cost_bp": _clean_float(total_oneway_bp, 4),
                "annual_cost_drag": _clean_float(ann_drag, 6),
                "annual_net_return": _clean_float(ann_net, 6),
                "net_sharpe": _clean_float(net_sr, 4),
                "sharpe_decay": _clean_float(sr_zero_impact - net_sr, 4),
                "above_target_sharpe": bool(net_sr >= config.target_sharpe_breakeven),
            }
        )

    def _solve_breakeven(sr_floor: float) -> float:
        if ann_vol <= 1e-12 or sr_zero_impact <= sr_floor or ann_turn <= 1e-12 or daily_turn <= 1e-12:
            return 0.0
        allowed_impact_drag = (sr_zero_impact - sr_floor) * ann_vol
        coeff = ann_turn * y_total * vol_d * math.sqrt(daily_turn / adv)
        if coeff <= 1e-15:
            return float(tiers[-1])
        return (allowed_impact_drag / coeff) ** 2

    be_sr1 = _solve_breakeven(config.target_sharpe_breakeven)
    be_sr0 = _solve_breakeven(0.0)
    sharpes = [p["net_sharpe"] for p in points]
    impacts = [p["market_impact_bp"] for p in points]

    return {
        "effective_adv_usd": _clean_float(adv, 2),
        "annualized_turnover": _clean_float(ann_turn, 4),
        "zero_impact_sharpe": _clean_float(sr_zero_impact, 4),
        "breakeven_aum_sr1_usd": _clean_float(min(be_sr1, 1e12), 2),
        "breakeven_aum_sr0_usd": _clean_float(min(be_sr0, 1e12), 2),
        "monotonic_sharpe_decay": bool(all(sharpes[i] >= sharpes[i + 1] - 1e-9 for i in range(len(sharpes) - 1))),
        "monotonic_impact_increase": bool(all(impacts[i] <= impacts[i + 1] + 1e-9 for i in range(len(impacts) - 1))),
        "points": points,
    }


# ---------------------------------------------------------------------------
# Purged Walk-Forward OOS (with Explicit Purge + Embargo Gap) & CSCV PBO
# ---------------------------------------------------------------------------
def run_purged_walk_forward_oos(
    bars: Sequence[IntradayBar],
    cfg: Optional[IntradayBreadthConfig] = None,
    n_splits: int = 4,
    purge_bars: int = 12,
    embargo_bars: int = 12,
    starting_capital_usd: float = 200_000.0,
) -> Dict[str, Any]:
    """Expanding-window Purged Walk-Forward OOS validation with explicit purge + embargo gap.

    For each fold `k`, training/warmup ends at `train_end`, bars `[train_end, test_start)`
    are purged/embargoed (`purge_bars + embargo_bars`), and strictly OOS returns are
    extracted from `[test_start, test_end)` using a causal simulation truncated at `test_end`.
    """
    config = cfg or IntradayBreadthConfig()
    enforce_paper_shadow_only(live=False, cfg=config)

    n = len(bars)
    gap = int(purge_bars) + int(embargo_bars)
    if n < 120 or n_splits < 2:
        raise ValueError("need at least 120 bars and n_splits >= 2 for purged walk-forward OOS")

    min_train = max(48, n // 3)
    usable_oos = n - min_train - gap * n_splits
    fold_test_len = max(24, usable_oos // n_splits)

    folds: List[Dict[str, Any]] = []
    stitched_oos_net: List[float] = []
    stitched_oos_gross: List[float] = []

    first_dur_ms = int(bars[0].bar_duration_ms) if _is_valid_ts_ms(bars[0].bar_duration_ms) and bars[0].bar_duration_ms > 0 else 300_000
    ppy = (DAYS_PER_YEAR * float(MS_PER_DAY)) / float(first_dur_ms)

    cursor = min_train
    for fold_idx in range(n_splits):
        train_end = cursor
        test_start = train_end + gap
        test_end = min(n, test_start + fold_test_len)
        if test_end - test_start < 12:
            break

        # Run causal simulation strictly on prefix `bars[:test_end]` (zero future access!)
        sim_fold = simulate_intraday_breadth_engine(
            bars[:test_end],
            cfg=config,
            starting_capital_usd=starting_capital_usd,
            live=False,
        )
        fold_net = list(sim_fold["net_returns"][test_start:test_end])
        fold_gross = list(sim_fold["gross_returns"][test_start:test_end])
        stitched_oos_net.extend(fold_net)
        stitched_oos_gross.extend(fold_gross)

        f_stats = compute_deflated_sharpe_stats(fold_net, periods_per_year=ppy)
        folds.append(
            {
                "fold": fold_idx + 1,
                "train_range": [0, int(train_end)],
                "purge_bars": int(purge_bars),
                "embargo_bars": int(embargo_bars),
                "test_range": [int(test_start), int(test_end)],
                "test_bars": len(fold_net),
                "oos_net_sharpe": f_stats["sharpe"],
                "oos_max_drawdown": f_stats["max_drawdown"],
                "oos_cum_return": f_stats["cumulative_return"],
            }
        )
        cursor = test_end

    return {
        "n_splits": len(folds),
        "purge_bars": int(purge_bars),
        "embargo_bars": int(embargo_bars),
        "total_oos_bars": len(stitched_oos_net),
        "oos_net_metrics": compute_deflated_sharpe_stats(stitched_oos_net, periods_per_year=ppy),
        "oos_gross_metrics": compute_deflated_sharpe_stats(stitched_oos_gross, periods_per_year=ppy),
        "folds": folds,
    }


def compute_cscv_pbo(
    candidate_returns: Mapping[str, Sequence[float]],
    n_blocks: int = 8,
    periods_per_year: float = HOURS_PER_YEAR * 12.0,
) -> Dict[str, Any]:
    """Pure-stdlib CSCV Probability of Backtest Overfitting (Bailey et al. 2014)."""
    if n_blocks < 4 or n_blocks % 2 != 0:
        raise ValueError("n_blocks must be an even integer >= 4")
    names = sorted(candidate_returns.keys())
    m = len(names)
    if m < 2:
        raise ValueError("need at least 2 candidate return series for CSCV PBO")

    t_len = len(candidate_returns[names[0]])
    for name in names:
        if len(candidate_returns[name]) != t_len:
            raise ValueError("all candidate return series must have identical length")
    block_len = t_len // n_blocks
    if block_len < 4:
        raise ValueError("return series too short for requested n_blocks")

    usable_t = block_len * n_blocks
    blocks: List[List[List[float]]] = []
    for name in names:
        seq = [float(x) for x in candidate_returns[name][:usable_t]]
        blocks.append([seq[b * block_len : (b + 1) * block_len] for b in range(n_blocks)])

    sqrt_ppy = math.sqrt(max(float(periods_per_year), 1.0))

    def _sr(vals: Sequence[float]) -> float:
        k = len(vals)
        if k < 2:
            return 0.0
        mu = sum(vals) / k
        var = sum((x - mu) ** 2 for x in vals) / (k - 1)
        sd = math.sqrt(max(var, 0.0))
        return (mu / sd) * sqrt_ppy if sd > 1e-12 else 0.0

    half = n_blocks // 2
    all_idx = set(range(n_blocks))
    logits: List[float] = []
    underperform = 0

    for train_combo in itertools.combinations(range(n_blocks), half):
        test_combo = sorted(all_idx - set(train_combo))
        is_srs: List[float] = []
        oos_srs: List[float] = []
        for c_idx in range(m):
            tr_vals = [x for b in train_combo for x in blocks[c_idx][b]]
            te_vals = [x for b in test_combo for x in blocks[c_idx][b]]
            is_srs.append(_sr(tr_vals))
            oos_srs.append(_sr(te_vals))

        best_is = max(range(m), key=lambda i: (is_srs[i], -i))
        best_oos = oos_srs[best_is]
        rank = 1 + sum(1 for v in oos_srs if v < best_oos)
        omega = _clamp(rank / float(m + 1), 1e-6, 1.0 - 1e-6)
        logit = math.log(omega / (1.0 - omega))
        logits.append(logit)
        if logit <= 0.0:
            underperform += 1

    n_splits = len(logits)
    logits_sorted = sorted(logits)
    med_logit = logits_sorted[n_splits // 2] if n_splits > 0 else 0.0
    pbo = underperform / float(max(n_splits, 1))

    return {
        "pbo": _clean_float(pbo, 4),
        "median_logit": _clean_float(med_logit, 4),
        "n_blocks": int(n_blocks),
        "n_cscv_splits": int(n_splits),
        "candidate_count": int(m),
    }


# ---------------------------------------------------------------------------
# 7 Historical Crypto Crisis Intraday Replay Stress Suite
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class IntradayCrisisSpec:
    crisis_id: str
    period: str
    label: str
    shock_drop_pct: float
    spread_blowout_bp: float
    peak_hawkes_score: float
    latency_spike_ms: int
    funding_spike_1h: float
    adl_haircut_frac: float


SEVEN_CRYPTO_CRISES: Tuple[IntradayCrisisSpec, ...] = (
    IntradayCrisisSpec(
        crisis_id="black_thursday_2020_03",
        period="2020-03",
        label="COVID Black Thursday Liquidity Crash (Mar 2020)",
        shock_drop_pct=-0.42,
        spread_blowout_bp=65.0,
        peak_hawkes_score=0.96,
        latency_spike_ms=7_500,
        funding_spike_1h=-0.0008,
        adl_haircut_frac=0.04,
    ),
    IntradayCrisisSpec(
        crisis_id="may_2021_liquidation_crash",
        period="2021-05",
        label="China Ban & Leverage Flush (May 2021)",
        shock_drop_pct=-0.30,
        spread_blowout_bp=48.0,
        peak_hawkes_score=0.93,
        latency_spike_ms=6_200,
        funding_spike_1h=-0.0006,
        adl_haircut_frac=0.04,
    ),
    IntradayCrisisSpec(
        crisis_id="luna_ust_contagion_2022_05",
        period="2022-05",
        label="Terra/LUNA & 3AC Contagion (May 2022)",
        shock_drop_pct=-0.34,
        spread_blowout_bp=55.0,
        peak_hawkes_score=0.95,
        latency_spike_ms=5_800,
        funding_spike_1h=-0.0005,
        adl_haircut_frac=0.06,
    ),
    IntradayCrisisSpec(
        crisis_id="ftx_insolvency_2022_11",
        period="2022-11",
        label="FTX/Alameda Insolvency Shock (Nov 2022)",
        shock_drop_pct=-0.25,
        spread_blowout_bp=52.0,
        peak_hawkes_score=0.92,
        latency_spike_ms=6_500,
        funding_spike_1h=-0.0007,
        adl_haircut_frac=0.05,
    ),
    IntradayCrisisSpec(
        crisis_id="usdc_depeg_2023_03",
        period="2023-03",
        label="SVB / USDC Collateral Depeg (Mar 2023)",
        shock_drop_pct=-0.13,
        spread_blowout_bp=38.0,
        peak_hawkes_score=0.84,
        latency_spike_ms=4_800,
        funding_spike_1h=-0.0003,
        adl_haircut_frac=0.02,
    ),
    IntradayCrisisSpec(
        crisis_id="yen_carry_unwind_2024_08",
        period="2024-08",
        label="BoJ Yen Carry Unwind (Aug 2024)",
        shock_drop_pct=-0.19,
        spread_blowout_bp=42.0,
        peak_hawkes_score=0.88,
        latency_spike_ms=5_200,
        funding_spike_1h=-0.0004,
        adl_haircut_frac=0.03,
    ),
    IntradayCrisisSpec(
        crisis_id="tariff_adl_cascade_2025_10",
        period="2025-10",
        label="Oct 2025 Tariff & HL Thin-Book ADL Cascade (Oct 2025)",
        shock_drop_pct=-0.23,
        spread_blowout_bp=58.0,
        peak_hawkes_score=0.94,
        latency_spike_ms=6_800,
        funding_spike_1h=-0.0009,
        adl_haircut_frac=0.10,
    ),
)


def _make_crisis_intraday_tape(spec: IntradayCrisisSpec, seed: int) -> List[IntradayBar]:
    """Generate deterministic 72-bar (6h of 5m bars) intraday shock tape for one crisis."""
    rng = random.Random(seed)
    bar_ms = 300_000
    base_ts = 1_760_000_400_000  # aligned to whole UTC hour
    px = 3_000.0
    ref_px = 3_000.0
    bars: List[IntradayBar] = []

    # 24 calm warmup bars -> 18 accelerating cascade bars -> 12 exhaustion/stabilization -> 18 recovery
    cascade_steps = 18
    per_step_drop = (1.0 + spec.shock_drop_pct) ** (1.0 / float(cascade_steps)) - 1.0

    for t in range(72):
        open_px = px
        if t < 24:
            ret = rng.gauss(0.0, 0.0014)
            ref_ret = ret + rng.gauss(0.0, 0.0003)
            spread_bp = 3.0
            hawkes = 0.12 + rng.uniform(0.0, 0.08)
            c_slope = rng.uniform(-0.02, 0.01)
            liq_usd = rng.uniform(5_000.0, 20_000.0)
            s_imb = rng.uniform(-0.2, 0.2)
            vol_usd = rng.uniform(800_000.0, 1_400_000.0)
            bid_d = 180_000.0
            ask_d = 180_000.0
            lat_ms = 180
            f_1h = 0.00002
        elif t < 42:
            # Accelerating Hawkes liquidation cascade (MUST trigger Hawkes veto + spread cost-gate!)
            prog = (t - 23) / float(cascade_steps)
            ret = per_step_drop * (0.85 + 0.30 * rng.random())
            ref_ret = ret * 1.08
            spread_bp = 12.0 + spec.spread_blowout_bp * prog
            hawkes = min(0.99, 0.55 + (spec.peak_hawkes_score - 0.55) * prog)
            c_slope = 0.06 + 0.08 * prog
            liq_usd = 1_500_000.0 * (0.5 + prog)
            s_imb = -0.92
            vol_usd = 6_500_000.0
            bid_d = 45_000.0
            ask_d = 260_000.0
            lat_ms = int(spec.latency_spike_ms * (0.65 + 0.35 * prog))
            f_1h = spec.funding_spike_1h * prog
        elif t < 54:
            # Decelerating cascade -> exhaustion stabilization
            prog = (t - 41) / 12.0
            ret = rng.gauss(0.0022, 0.0025)
            ref_ret = ret + rng.gauss(0.0004, 0.0004)
            spread_bp = max(6.0, spec.spread_blowout_bp * (1.0 - 0.85 * prog))
            hawkes = max(0.25, spec.peak_hawkes_score * (1.0 - 0.65 * prog))
            c_slope = -0.09
            liq_usd = 240_000.0 * (1.0 - 0.7 * prog)
            s_imb = -0.75
            vol_usd = 2_400_000.0
            bid_d = 240_000.0
            ask_d = 160_000.0
            lat_ms = int(max(250, spec.latency_spike_ms * (1.0 - 0.85 * prog)))
            f_1h = spec.funding_spike_1h * (1.0 - 0.5 * prog)
        else:
            # Post-exhaustion mechanical mean-reversion recovery
            ret = rng.gauss(0.0018, 0.0018)
            ref_ret = ret + rng.gauss(0.0, 0.0003)
            spread_bp = 4.5
            hawkes = 0.22
            c_slope = -0.02
            liq_usd = 25_000.0
            s_imb = -0.10
            vol_usd = 1_400_000.0
            bid_d = 210_000.0
            ask_d = 190_000.0
            lat_ms = 220
            f_1h = 0.00001

        close_px = max(50.0, open_px * (1.0 + ret))
        ref_px = max(50.0, ref_px * (1.0 + ref_ret))
        hi = max(open_px, close_px) * (1.0 + abs(rng.gauss(0.0008, 0.0004)))
        lo = min(open_px, close_px) * (1.0 - abs(rng.gauss(0.0008, 0.0004)))
        hs_frac = (spread_bp * 1e-4) * 0.5

        ev_open = base_ts + t * bar_ms
        ev_close = ev_open + bar_ms
        bars.append(
            IntradayBar(
                bar_open_ts_ms=ev_open,
                bar_duration_ms=bar_ms,
                arrival_ts_ms=ev_close + min(lat_ms, 800),
                symbol="ETH",
                open_px=round(open_px, 4),
                high_px=round(hi, 4),
                low_px=round(lo, 4),
                close_px=round(close_px, 4),
                bid_px=round(close_px * (1.0 - hs_frac), 4),
                ask_px=round(close_px * (1.0 + hs_frac), 4),
                volume_usd=round(vol_usd, 2),
                bid_depth_usd=round(bid_d, 2),
                ask_depth_usd=round(ask_d, 2),
                ref_venue_close_px=round(ref_px, 4),
                ref_venue_event_ts_ms=ev_close - lat_ms,
                ref_venue_arrival_ts_ms=ev_close,
                funding_rate_1h=round(f_1h, 8),
                funding_interval_h=1,
                liquidation_usd=round(liq_usd, 2),
                signed_liq_imbalance=round(s_imb, 4),
                hawkes_score=round(hawkes, 4),
                contagion_slope=round(c_slope, 4),
            )
        )
        px = close_px
    return bars


def run_seven_crisis_intraday_stress(
    cfg: Optional[IntradayBreadthConfig] = None,
    starting_capital_usd: float = 200_000.0,
    survival_dd_limit: float = 0.15,
    seed: int = 20261122,
) -> Dict[str, Any]:
    """Replay all 7 historical crypto crises through the live intraday engine logic."""
    config = cfg or IntradayBreadthConfig()
    enforce_paper_shadow_only(live=False, cfg=config)

    results: List[Dict[str, Any]] = []
    for k, spec in enumerate(SEVEN_CRYPTO_CRISES):
        tape = _make_crisis_intraday_tape(spec, seed=seed + 101 * (k + 1))
        overshoot_sigs = score_intraday_overshoot_causal(tape, config)
        hawkes_vetoes = sum(1 for r in overshoot_sigs if r.veto_reason == "HAWKES_CONTAGION_VETO")

        sim = simulate_intraday_breadth_engine(
            tape,
            cfg=config,
            starting_capital_usd=starting_capital_usd,
            live=False,
        )
        # Apply conservative ADL haircut on profitable short-crisis gains
        raw_cum = float(sim["net_metrics"]["cumulative_return"])
        adj_cum = raw_cum * (1.0 - spec.adl_haircut_frac) if raw_cum > 0.0 else raw_cum
        max_dd = float(sim["net_metrics"]["max_drawdown"])
        survived = bool(max_dd <= survival_dd_limit)

        results.append(
            {
                "crisis_id": spec.crisis_id,
                "period": spec.period,
                "label": spec.label,
                "underlying_shock_pct": _clean_float(spec.shock_drop_pct, 4),
                "engine_net_return": _clean_float(adj_cum, 6),
                "engine_max_drawdown": _clean_float(max_dd, 6),
                "hawkes_veto_bars": int(hawkes_vetoes),
                "cost_gated_bars": int(sim["signals_summary"]["cost_gated_bars"]),
                "total_trades": int(sim["total_trades"]),
                "survived": survived,
            }
        )

    worst_dd = max((r["engine_max_drawdown"] for r in results), default=0.0)
    mean_dd = sum(r["engine_max_drawdown"] for r in results) / max(len(results), 1)
    all_survived = all(r["survived"] for r in results)

    return {
        "crisis_count": len(results),
        "survival_dd_limit": _clean_float(survival_dd_limit, 4),
        "all_crises_survived": bool(all_survived),
        "worst_crisis_drawdown": _clean_float(worst_dd, 6),
        "mean_crisis_drawdown": _clean_float(mean_dd, 6),
        "scenarios": results,
    }


# ---------------------------------------------------------------------------
# Mandatory Bit-For-Bit Lookahead Shuffling Audit
# ---------------------------------------------------------------------------
def run_lookahead_shuffling_audit(
    bars: Sequence[IntradayBar],
    cfg: Optional[IntradayBreadthConfig] = None,
    cutoffs: Optional[Sequence[int]] = None,
    seed: int = 20261122,
) -> Dict[str, Any]:
    """Mutate/shuffle all bars strictly `> cut` and prove bit-for-bit invariance `<= cut`
    across ALL 4 sub-signals, the combined signal stream, AND the portfolio simulator.
    """
    config = cfg or IntradayBreadthConfig()
    enforce_paper_shadow_only(live=False, cfg=config)
    n = len(bars)
    if n < 24:
        raise ValueError("need at least 24 bars for lookahead shuffling audit")

    if cutoffs is None:
        cuts = sorted({max(10, n // 3), max(12, n // 2), min(n - 3, (2 * n) // 3)})
    else:
        cuts = [int(c) for c in cutoffs]
        for c in cuts:
            if not (2 <= c < n - 1):
                raise ValueError(f"cutoff {c} must be in [2, {n - 2}]")

    base_s1 = score_intraday_breakout_causal(bars, config)
    base_s2 = score_lead_lag_impulse_causal(bars, config)
    base_s3 = score_funding_boundary_reversion_causal(bars, config)
    base_s4 = score_intraday_overshoot_causal(bars, config)
    base_comb = combine_intraday_signals_causal(bars, config)
    base_sim = simulate_intraday_breadth_engine(bars, config)

    cut_reports: List[Dict[str, Any]] = []
    all_passed = True

    for cut_i, cut in enumerate(cuts):
        rng = random.Random(seed + 37 * cut_i)
        tail = list(bars[cut + 1 :])
        rng.shuffle(tail)
        mut_tail: List[IntradayBar] = []
        for k, b in enumerate(tail):
            orig = bars[cut + 1 + k]
            scale = rng.uniform(0.65, 1.55)
            o_px = max(1.0, b.open_px * scale)
            c_px = max(1.0, b.close_px * scale)
            hi = max(o_px, c_px) * (1.0 + rng.uniform(0.001, 0.02))
            lo = min(o_px, c_px) * (1.0 - rng.uniform(0.001, 0.02))
            mut_tail.append(
                IntradayBar(
                    bar_open_ts_ms=orig.bar_open_ts_ms,
                    bar_duration_ms=orig.bar_duration_ms,
                    arrival_ts_ms=orig.arrival_ts_ms,
                    symbol=orig.symbol,
                    open_px=round(o_px, 4),
                    high_px=round(hi, 4),
                    low_px=round(lo, 4),
                    close_px=round(c_px, 4),
                    bid_px=round(c_px * 0.9995, 4),
                    ask_px=round(c_px * 1.0005, 4),
                    volume_usd=max(1000.0, b.volume_usd * rng.uniform(0.2, 4.0)),
                    bid_depth_usd=max(1000.0, b.bid_depth_usd * rng.uniform(0.2, 3.0)),
                    ask_depth_usd=max(1000.0, b.ask_depth_usd * rng.uniform(0.2, 3.0)),
                    ref_venue_close_px=round(c_px * rng.uniform(0.992, 1.008), 4),
                    ref_venue_event_ts_ms=orig.ref_venue_event_ts_ms,
                    ref_venue_arrival_ts_ms=orig.ref_venue_arrival_ts_ms,
                    funding_rate_1h=rng.uniform(-0.0008, 0.0008),
                    funding_interval_h=orig.funding_interval_h,
                    liquidation_usd=b.liquidation_usd * rng.uniform(0.0, 5.0),
                    signed_liq_imbalance=rng.uniform(-1.0, 1.0),
                    hawkes_score=rng.uniform(0.0, 0.98),
                    contagion_slope=rng.uniform(-0.15, 0.20),
                )
            )

        mut_bars = list(bars[: cut + 1]) + mut_tail
        trunc_bars = list(bars[: cut + 1])

        mut_s1 = score_intraday_breakout_causal(mut_bars, config)
        mut_s2 = score_lead_lag_impulse_causal(mut_bars, config)
        mut_s3 = score_funding_boundary_reversion_causal(mut_bars, config)
        mut_s4 = score_intraday_overshoot_causal(mut_bars, config)
        mut_comb = combine_intraday_signals_causal(mut_bars, config)
        mut_sim = simulate_intraday_breadth_engine(mut_bars, config)
        trunc_sim = simulate_intraday_breadth_engine(trunc_bars, config)

        m_s1 = sum(1 for i in range(cut + 1) if base_s1[i] != mut_s1[i])
        m_s2 = sum(1 for i in range(cut + 1) if base_s2[i] != mut_s2[i])
        m_s3 = sum(1 for i in range(cut + 1) if base_s3[i] != mut_s3[i])
        m_s4 = sum(1 for i in range(cut + 1) if base_s4[i] != mut_s4[i])
        m_comb = sum(1 for i in range(cut + 1) if base_comb[i] != mut_comb[i])
        m_sim = sum(
            1
            for i in range(cut + 1)
            if (
                base_sim["net_returns"][i] != mut_sim["net_returns"][i]
                or base_sim["gross_returns"][i] != mut_sim["gross_returns"][i]
                or base_sim["executed_weights"][i] != mut_sim["executed_weights"][i]
                or base_sim["held_weights"][i] != mut_sim["held_weights"][i]
                or base_sim["equity_curve"][i] != mut_sim["equity_curve"][i]
            )
        )
        m_trunc = sum(
            1
            for i in range(cut + 1)
            if (
                base_sim["net_returns"][i] != trunc_sim["net_returns"][i]
                or base_sim["executed_weights"][i] != trunc_sim["executed_weights"][i]
            )
        )

        total_m = m_s1 + m_s2 + m_s3 + m_s4 + m_comb + m_sim + m_trunc
        passed = total_m == 0
        if not passed:
            all_passed = False

        prefix_digest = hashlib.sha256(
            dumps_strict_json(
                {
                    "comb": [c.to_dict() for c in base_comb[: cut + 1]],
                    "net_returns": base_sim["net_returns"][: cut + 1],
                    "executed_weights": base_sim["executed_weights"][: cut + 1],
                }
            ).encode("utf-8")
        ).hexdigest()[:16]

        cut_reports.append(
            {
                "cutoff_idx": int(cut),
                "checked_prefix_bars": int(cut + 1),
                "passed": bool(passed),
                "mismatches": {
                    "intraday_breakout": int(m_s1),
                    "lead_lag_impulse": int(m_s2),
                    "funding_boundary_reversion": int(m_s3),
                    "intraday_overshoot": int(m_s4),
                    "combined_signals": int(m_comb),
                    "simulator_shuffled": int(m_sim),
                    "simulator_truncated": int(m_trunc),
                },
                "prefix_sha256_16": prefix_digest,
            }
        )

    return {
        "passed": bool(all_passed),
        "cutoffs_checked": len(cut_reports),
        "reports": cut_reports,
    }


# ---------------------------------------------------------------------------
# Deterministic Synthetic Multi-Timeframe 5m Intraday Series Builder
# ---------------------------------------------------------------------------
def make_synthetic_intraday_series(
    n_bars: int = 1_440,
    bar_duration_ms: int = 300_000,
    seed: int = 20261122,
    symbol: str = "ETH",
) -> List[IntradayBar]:
    """Generate realistic deterministic 5m (or 15m/1h) intraday perp bars with all 4
    orthogonal microstructure mechanisms, realistic whipsaws/false signals, and
    occasional cross-venue latency spikes.

    Calibrated to honest institutional signal-to-noise (credible net Sharpe < 3.0,
    realistic IC ~ 0.03-0.08, 6x-12x breadth expansion over daily, positive cost
    stress monotonicity across 1.0x-3.0x).
    """
    rng = random.Random(seed)
    base_ts = 1_761_955_200_000  # 2025-11-01 00:00:00 UTC (exact UTC hour boundary)
    bars: List[IntradayBar] = []

    px = 3_200.0
    pending_lead_lag_catchup = 0.0
    pending_post_funding_snap = 0.0
    pending_overshoot_rebound = 0.0
    active_trend_dir = 0.0
    active_trend_rem = 0
    active_trend_is_fakeout = False
    active_cascade_stage = 0  # 0=none, 1=peak_accel, 2=aftershock, 3=exhaustion
    cascade_dir = -1.0

    for t in range(n_bars):
        ev_open = base_ts + t * bar_duration_ms
        ev_close = ev_open + bar_duration_ms
        close_dt = datetime.fromtimestamp(ev_close / 1000.0, tz=timezone.utc)
        minute_utc = close_dt.minute
        hour_idx = t // max(1, int(round(MS_PER_HOUR / float(bar_duration_ms))))

        open_px = px
        # Baseline micro-noise (~32 bp per 5m bar -> realistic high-beta crypto perp intraday vol)
        ret = rng.gauss(0.0, 0.0032)
        vol_usd = rng.uniform(1_100_000.0, 1_850_000.0)
        bid_d = rng.uniform(280_000.0, 420_000.0)
        ask_d = rng.uniform(280_000.0, 420_000.0)
        spread_bp = rng.uniform(1.8, 3.0)
        liq_usd = rng.uniform(5_000.0, 25_000.0)
        s_imb = rng.uniform(-0.25, 0.25)
        hawkes = rng.uniform(0.08, 0.24)
        c_slope = rng.uniform(-0.02, 0.01)
        ref_extra_jump = 0.0
        lat_ms = rng.randint(120, 480)

        # Realize any lagged causal follow-through from prior bar's microstructure state
        if abs(pending_lead_lag_catchup) > 1e-9:
            ret += pending_lead_lag_catchup + rng.gauss(0.0, 0.0022)
            pending_lead_lag_catchup = 0.0
        if abs(pending_post_funding_snap) > 1e-9:
            ret += pending_post_funding_snap + rng.gauss(0.0, 0.0018)
            pending_post_funding_snap = 0.0
        if abs(pending_overshoot_rebound) > 1e-9:
            ret += pending_overshoot_rebound + rng.gauss(0.0, 0.0024)
            pending_overshoot_rebound = 0.0

        # 1. Multi-timeframe vol-expanding trend bursts WITH realistic ~33% whipsaw fakeouts
        if active_trend_rem > 0:
            if active_trend_is_fakeout:
                ret += -active_trend_dir * rng.uniform(0.0003, 0.0010)
            else:
                ret += active_trend_dir * rng.uniform(0.0010, 0.0020)
            vol_usd *= rng.uniform(1.45, 2.05)
            active_trend_rem -= 1
        elif t > 50 and (t % 145 == 18):
            burst_num = t // 145
            active_trend_dir = 1.0 if (burst_num % 2 == 0) else -1.0
            active_trend_is_fakeout = (burst_num % 3 == 2)
            active_trend_rem = 10
            ret += active_trend_dir * 0.0055
            vol_usd *= 2.50

        # 2. Cross-venue lead-lag impulse (Binance leads follower; ~25% fail + stale spikes)
        if t > 30 and (t % 67 == 23) and active_cascade_stage == 0:
            ev_num = t // 67
            impulse_dir = 1.0 if (ev_num % 2 == 0) else -1.0
            mag = rng.uniform(0.0046, 0.0064)
            ref_extra_jump = impulse_dir * mag
            if ev_num % 5 == 4:
                lat_ms = 5_800
            elif ev_num % 4 == 1:
                pending_lead_lag_catchup = -impulse_dir * mag * rng.uniform(0.10, 0.25)
            else:
                pending_lead_lag_catchup = impulse_dir * mag * rng.uniform(0.50, 0.70)

        # 3. Hourly funding-settlement boundary pressure & post-settlement snapback
        extreme_funding_hour = (hour_idx % 10 == 4)
        if extreme_funding_hour:
            f_idx = hour_idx // 10
            f_sign = 1.0 if (f_idx % 2 == 0) else -1.0
            f_1h = f_sign * rng.uniform(0.00010, 0.00016)
            fails_to_snap = (f_idx % 3 == 2)
            if 50 <= minute_utc <= 59:
                ret += -f_sign * rng.uniform(0.0012, 0.0022)
            elif minute_utc == 0:
                ret += -f_sign * 0.0010
                if fails_to_snap:
                    pending_post_funding_snap = -f_sign * rng.uniform(0.0005, 0.0010)
                else:
                    pending_post_funding_snap = f_sign * rng.uniform(0.0016, 0.0028)
            elif minute_utc == 5 and not fails_to_snap:
                pending_post_funding_snap = f_sign * rng.uniform(0.0006, 0.0014)
        else:
            f_1h = rng.uniform(-0.000015, 0.000025)

        # 4. Forced-liquidation cascade -> active accelerating Hawkes veto -> exhaustion rebound
        if t > 70 and (t % 210 == 95) and active_cascade_stage == 0:
            active_cascade_stage = 1
            cascade_dir = -1.0 if ((t // 210) % 2 == 0) else 1.0

        if active_cascade_stage == 1:
            ret = cascade_dir * rng.uniform(0.0110, 0.0145)
            liq_usd = rng.uniform(1_300_000.0, 1_900_000.0)
            vol_usd = 5_400_000.0
            s_imb = cascade_dir * 0.90
            hawkes = 0.86
            c_slope = 0.14
            spread_bp = 36.0
            bid_d = 65_000.0 if cascade_dir < 0 else 280_000.0
            ask_d = 280_000.0 if cascade_dir < 0 else 65_000.0
            active_cascade_stage = 2
        elif active_cascade_stage == 2:
            ret = cascade_dir * rng.uniform(0.0055, 0.0080)
            liq_usd = rng.uniform(580_000.0, 840_000.0)
            vol_usd = 3_400_000.0
            s_imb = cascade_dir * 0.85
            hawkes = 0.78
            c_slope = 0.03
            spread_bp = 26.0
            active_cascade_stage = 3
        elif active_cascade_stage == 3:
            ret = cascade_dir * rng.uniform(0.0012, 0.0022)
            liq_usd = rng.uniform(95_000.0, 160_000.0)
            vol_usd = 1_900_000.0
            s_imb = cascade_dir * 0.72
            hawkes = 0.36
            c_slope = -0.11
            spread_bp = 6.5
            if cascade_dir < 0:
                bid_d, ask_d = 360_000.0, 210_000.0
            else:
                bid_d, ask_d = 210_000.0, 360_000.0
            if ((t // 210) % 4) == 3:
                pending_overshoot_rebound = cascade_dir * rng.uniform(0.0012, 0.0024)
            else:
                pending_overshoot_rebound = -cascade_dir * rng.uniform(0.0032, 0.0050)
            active_cascade_stage = 0

        close_px = max(50.0, open_px * (1.0 + ret))
        ref_px = max(50.0, close_px * (1.0 + ref_extra_jump + rng.gauss(0.0, 0.00022)))
        wick_u = abs(rng.gauss(0.0007, 0.0003))
        wick_d = abs(rng.gauss(0.0007, 0.0003))
        hi = max(open_px, close_px) * (1.0 + wick_u)
        lo = min(open_px, close_px) * (1.0 - wick_d)
        hs_frac = (spread_bp * 1e-4) * 0.5

        bars.append(
            IntradayBar(
                bar_open_ts_ms=ev_open,
                bar_duration_ms=bar_duration_ms,
                arrival_ts_ms=ev_close + rng.randint(80, 240),
                symbol=symbol,
                open_px=round(open_px, 4),
                high_px=round(hi, 4),
                low_px=round(lo, 4),
                close_px=round(close_px, 4),
                bid_px=round(close_px * (1.0 - hs_frac), 4),
                ask_px=round(close_px * (1.0 + hs_frac), 4),
                volume_usd=round(vol_usd, 2),
                bid_depth_usd=round(bid_d, 2),
                ask_depth_usd=round(ask_d, 2),
                ref_venue_close_px=round(ref_px, 4),
                ref_venue_event_ts_ms=ev_close - lat_ms,
                ref_venue_arrival_ts_ms=ev_close,
                funding_rate_1h=round(f_1h, 8),
                funding_interval_h=1,
                liquidation_usd=round(liq_usd, 2),
                signed_liq_imbalance=round(s_imb, 4),
                hawkes_score=round(hawkes, 4),
                contagion_slope=round(c_slope, 4),
            )
        )
        px = close_px

    return bars


# ---------------------------------------------------------------------------
# Institutional Telemetry Summary Builder (Strict RFC-8259 JSON)
# ---------------------------------------------------------------------------
def build_intraday_breadth_summary(
    starting_capital_usd: float = 200_000.0,
    bars: Optional[Sequence[IntradayBar]] = None,
    cfg: Optional[IntradayBreadthConfig] = None,
    live: bool = False,
    seed: int = 20261122,
) -> Dict[str, Any]:
    """Build full strict RFC-8259 JSON telemetry for APEX Wave 13 Engine #3.

    Includes:
      * 4 orthogonal sub-signal diagnostics & pairwise orthogonality matrix
      * Realistic execution simulation & Grinold effective breadth BR diagnostics
      * 1.0x / 1.5x / 2.0x / 3.0x cost stress sweep
      * Almgren-Chriss AUM capacity scaling ($100k -> $250M)
      * Purged Walk-Forward OOS (with explicit purge + embargo gap)
      * Bailey-Lopez de Prado DSR (N=320, FIRM_SR_SD=0.91) & CSCV PBO
      * All 7 historical crypto crisis replays
      * Embedded multi-cutoff bit-for-bit lookahead shuffling audit
    """
    config = cfg or IntradayBreadthConfig()
    enforce_paper_shadow_only(live=live, cfg=config)
    if not _is_finite_number(starting_capital_usd) or float(starting_capital_usd) <= 0.0:
        raise ValueError(f"starting_capital_usd must be finite > 0, got {starting_capital_usd!r}")

    series = list(bars) if bars is not None else make_synthetic_intraday_series(n_bars=1_440, seed=seed)
    if len(series) < 120:
        raise ValueError(f"need at least 120 bars for summary benchmark, got {len(series)}")

    # 1. Sub-signal diagnostics & orthogonality matrix
    s_map = {
        "intraday_breakout": score_intraday_breakout_causal(series, config),
        "lead_lag_impulse": score_lead_lag_impulse_causal(series, config),
        "funding_boundary_reversion": score_funding_boundary_reversion_causal(series, config),
        "intraday_overshoot": score_intraday_overshoot_causal(series, config),
    }
    sub_score_vecs = {k: [r.score for r in v] for k, v in s_map.items()}
    sub_telemetry: Dict[str, Dict[str, Any]] = {}
    for name, readings in s_map.items():
        active = [r for r in readings if abs(r.score) > 1e-9]
        vetoed = [r for r in readings if r.veto_reason != "OK"]
        sub_telemetry[name] = {
            "total_bars": len(readings),
            "active_bars": len(active),
            "active_rate": _clean_float(len(active) / max(len(readings), 1), 4),
            "avg_active_edge_bp": _clean_float(
                sum(r.expected_edge_bp for r in active) / max(len(active), 1), 4
            ),
            "vetoed_or_inactive_bars": len(vetoed),
        }

    corr_matrix: Dict[str, Dict[str, float]] = {}
    off_diag_abs: List[float] = []
    for n1 in SUBSIGNAL_NAMES:
        corr_matrix[n1] = {}
        for n2 in SUBSIGNAL_NAMES:
            c_val = 1.0 if n1 == n2 else _pearson_corr(sub_score_vecs[n1], sub_score_vecs[n2])
            corr_matrix[n1][n2] = _clean_float(c_val, 4)
            if n1 < n2:
                off_diag_abs.append(abs(c_val))
    avg_abs_pair_corr = sum(off_diag_abs) / max(len(off_diag_abs), 1)

    # 2. Primary simulation
    combined = combine_intraday_signals_causal(series, config, sub_signals=s_map)
    sim = simulate_intraday_breadth_engine(
        series,
        cfg=config,
        starting_capital_usd=starting_capital_usd,
        live=False,
        precomputed_signals=combined,
    )

    # 3. Cost stress sweep (1.0x / 1.5x / 2.0x / 3.0x)
    cost_stress = run_cost_stress_sweep(
        series,
        cfg=config,
        starting_capital_usd=starting_capital_usd,
        multipliers=DEFAULT_COST_STRESS_MULTS,
    )

    # 4. Almgren-Chriss AUM capacity scaling ($100k -> $250M)
    capacity = compute_almgren_chriss_capacity_curve(
        sim,
        cfg=config,
        aum_tiers_usd=DEFAULT_AUM_TIERS_USD,
    )

    # 5. Purged Walk-Forward OOS (with explicit purge + embargo gap)
    pwf_oos = run_purged_walk_forward_oos(
        series,
        cfg=config,
        n_splits=4,
        purge_bars=12,
        embargo_bars=12,
        starting_capital_usd=starting_capital_usd,
    )

    # 6. CSCV PBO across structurally meaningful cost-gate / deadband variants
    variant_cfgs = {
        "v_base": config,
        "v_maker_blend": IntradayBreadthConfig(
            maker_share=0.50, edge_to_cost_ratio=config.edge_to_cost_ratio, min_rebalance_delta=config.min_rebalance_delta
        ),
        "v_strict_cost_gate": IntradayBreadthConfig(
            edge_to_cost_ratio=2.10, min_rebalance_delta=config.min_rebalance_delta
        ),
        "v_wide_deadband": IntradayBreadthConfig(
            edge_to_cost_ratio=config.edge_to_cost_ratio, min_rebalance_delta=0.22
        ),
        "v_ungated_churn": IntradayBreadthConfig(
            edge_to_cost_ratio=0.15, min_rebalance_delta=0.0
        ),
        "v_loose_gate_no_band": IntradayBreadthConfig(
            edge_to_cost_ratio=0.60, min_rebalance_delta=0.02
        ),
    }
    candidate_series: Dict[str, List[float]] = {}
    for v_name, v_cfg in variant_cfgs.items():
        if v_name == "v_base":
            candidate_series[v_name] = list(sim["net_returns"])
        else:
            v_sim = simulate_intraday_breadth_engine(
                series, cfg=v_cfg, starting_capital_usd=starting_capital_usd, live=False
            )
            candidate_series[v_name] = list(v_sim["net_returns"])

    cscv_pbo = compute_cscv_pbo(
        candidate_series,
        n_blocks=8,
        periods_per_year=float(sim["periods_per_year"]),
    )

    # 7. All 7 historical crypto crisis replays
    crisis_stress = run_seven_crisis_intraday_stress(
        cfg=config,
        starting_capital_usd=starting_capital_usd,
        survival_dd_limit=config.max_drawdown_halt,
        seed=seed,
    )

    # 8. Embedded lookahead audit
    lookahead_audit = run_lookahead_shuffling_audit(
        series,
        cfg=config,
        cutoffs=(len(series) // 3, (2 * len(series)) // 3),
        seed=seed,
    )

    payload: Dict[str, Any] = {
        "schema_version": "apex.wave13.intraday_breadth.v1",
        "engine_id": "intraday_breadth_engine",
        "wave": "wave_13_engine_3",
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "candidate_status": CANDIDATE_STATUS,
        "advisory_only": ADVISORY_ONLY,
        "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
        "firm_registry_trials": FIRM_REGISTRY_TRIALS,
        "firm_sr_sd": FIRM_SR_SD,
        "starting_capital_usd": _clean_float(starting_capital_usd, 2),
        "final_equity_usd": sim["final_equity_usd"],
        "net_metrics": sim["net_metrics"],
        "gross_metrics": sim["gross_metrics"],
        "execution_summary": {
            "total_trades": sim["total_trades"],
            "total_turnover": sim["total_turnover"],
            "annualized_turnover": sim["annualized_turnover"],
            "partial_fills": sim["partial_fills"],
            "rejected_orders": sim["rejected_orders"],
            "cost_breakdown": sim["cost_breakdown"],
            "signals_summary": sim["signals_summary"],
            "blended_fee_bp": _clean_float(_blended_fee_bp(config), 4),
            "edge_to_cost_ratio": _clean_float(config.edge_to_cost_ratio, 4),
            "min_rebalance_delta": _clean_float(config.min_rebalance_delta, 4),
        },
        "breadth_diagnostics": sim["breadth_diagnostics"],
        "sub_signals": sub_telemetry,
        "sub_signal_orthogonality": {
            "pairwise_corr": corr_matrix,
            "avg_abs_pairwise_corr": _clean_float(avg_abs_pair_corr, 4),
        },
        "cost_stress_sweep": cost_stress,
        "aum_capacity_scaling": capacity,
        "purged_walk_forward_oos": pwf_oos,
        "cscv_pbo": cscv_pbo,
        "seven_crisis_stress": crisis_stress,
        "lookahead_audit": lookahead_audit,
        "safety_invariants": {
            "paper_shadow_only": True,
            "live_order_capable": False,
            "no_mid_fills": True,
            "strict_one_bar_execution_lag": True,
            "hawkes_accelerating_contagion_veto": True,
            "unknown_timestamp_fail_closed_halt": True,
            "zero_network_io": True,
            "zero_file_io": True,
            "zero_secret_reads": True,
            "strict_rfc8259_json": True,
        },
        "disclosures": [
            "PAPER_SHADOW_ONLY: live_order_capable=False; zero live orders, zero exchange connections.",
            "UNREGISTERED_RESEARCH_CANDIDATE: docs/HL_EDGE.md and apex/trials.py untouched.",
            "Fee schedules (HL 4.5/1.5 bp, Binance 5.0/2.0 bp) are unverified base-tier estimates.",
            "DSR is deflated against firm-wide N=320 trials and FIRM_SR_SD=0.91.",
        ],
    }

    clean_payload = to_json_safe(payload)
    digest = hashlib.sha256(dumps_strict_json(clean_payload).encode("utf-8")).hexdigest()
    clean_payload["payload_sha256"] = digest
    # Final strict RFC-8259 validation (rejects NaN / Infinity)
    _ = json.dumps(clean_payload, allow_nan=False, sort_keys=True)
    return clean_payload


__all__ = [
    "ADVISORY_ONLY",
    "CANDIDATE_STATUS",
    "DEFAULT_AUM_TIERS_USD",
    "DEFAULT_COST_STRESS_MULTS",
    "EXECUTION_MODE",
    "FEE_SCHEDULE_VERIFIED",
    "FIRM_REGISTRY_TRIALS",
    "FIRM_SR_SD",
    "LIVE_ORDER_CAPABLE",
    "SEVEN_CRYPTO_CRISES",
    "SUBSIGNAL_NAMES",
    "VENUE_FEE_SCHEDULE_BP",
    "CombinedIntradaySignal",
    "IntradayBar",
    "IntradayBreadthConfig",
    "IntradayCrisisSpec",
    "SubSignalReading",
    "annualize_funding_rate",
    "apply_wave33_infra_overlay",
    "build_intraday_breadth_summary",
    "combine_intraday_signals_causal",
    "compute_almgren_chriss_capacity_curve",
    "compute_cscv_pbo",
    "compute_deflated_sharpe_stats",
    "dumps_strict_json",
    "enforce_paper_shadow_only",
    "live_order_capable",
    "make_synthetic_intraday_series",
    "round_to_lot",
    "round_to_tick",
    "run_cost_stress_sweep",
    "run_lookahead_shuffling_audit",
    "run_purged_walk_forward_oos",
    "run_seven_crisis_intraday_stress",
    "score_funding_boundary_reversion_causal",
    "score_intraday_breakout_causal",
    "score_intraday_overshoot_causal",
    "score_lead_lag_impulse_causal",
    "simulate_intraday_breadth_engine",
    "to_json_safe",
]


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

WAVE33_OVERLAY_SCHEMA = "apex.wave33c.intraday_breadth_engine.v1"
WAVE33_OVERLAY_EXECUTION_MODE = "PAPER_SHADOW_ONLY"
WAVE33_OVERLAY_LIVE_ORDER_CAPABLE = False

_W33_ZERO = _W33_N("0")
_W33_ONE = _W33_N("1")
_W33_HALF = _W33_N("0.5")
_W33_MAX_AGE_MS = 3_600_000
_W33_MAX_TS_MS = 253_402_300_799_999  # 9999-12-31T23:59:59.999Z
_W33_MAX_ABS = _W33_N("1e15")  # bound on any parsed number: keeps later arithmetic from overflowing
_W33_MIN_SIZE_MULT = _W33_N("0.15")  # floor of the BOCPD / conformal engines' size multiplier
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

_W33_BOCPD_STATE_MULT = {
    "STABLE": _W33_ONE,
    "TRANSITION_WATCH": _W33_N("0.75"),
    "POST_SHOCK_STABILIZING": _W33_HALF,
    "CHANGEPOINT_TRIGGER": _W33_N("0.25"),
}


def _w33_unc(ctx, name, now_ms, max_age_ms, strict, reasons, veto_on_trigger=False):
    """BOCPD / adaptive-conformal uncertainty sizing (`name` block) -> (multiplier, state). The engine's own
    `recommended_size_multiplier` (bounded [0.15, 1.00]) wins; a bare BOCPD `state` falls back to a fixed
    table. An unknown state or an out-of-range multiplier fails closed; with `veto_on_trigger` a
    CHANGEPOINT_TRIGGER state blocks risk-adding requests."""
    block = _w33_block(ctx, name, now_ms, max_age_ms, strict, reasons)
    if block is None:
        return _W33_ONE, None
    state = _w33_get(block, "state")
    state = state.strip().upper() if isinstance(state, str) else None
    mult = _w33_val(_w33_get(block, "recommended_size_multiplier"))
    if mult is None:
        mult = _W33_BOCPD_STATE_MULT.get(state)
    if mult is None or not (_W33_MIN_SIZE_MULT <= mult <= _W33_ONE):
        reasons.append("W33_INVALID_" + name.upper())
        return _W33_ZERO, state
    if veto_on_trigger and state == "CHANGEPOINT_TRIGGER":
        reasons.append("W33_" + name.upper() + "_CHANGEPOINT_TRIGGER")
        return _W33_ZERO, state
    return mult, state

_W33_S3_MIN_DRIFT_BP = _W33_N("2.0")
_W33_S3_MIN_T = _W33_N("1.5")


def _w33_s3_read(ctx, now_ms, max_age_ms, strict, reasons):
    """S3 session-drift telemetry (`session_drift` block: `net_drift_bp`, `t_stat`, optional
    `random_session_control_bp`) -> (drift, t, control) or None."""
    block = _w33_block(ctx, "session_drift", now_ms, max_age_ms, strict, reasons)
    if block is None:
        return None
    drift = _w33_val(_w33_get(block, "net_drift_bp"))
    t_stat = _w33_val(_w33_get(block, "t_stat"))
    control = _w33_opt(block, "random_session_control_bp", _W33_ZERO)
    if drift is None or t_stat is None or control is None:
        reasons.append("W33_INVALID_SESSION_DRIFT")
        return None
    return drift, t_stat, control


def _w33_s3_state(s3, side):
    """ALIGNED / NEUTRAL / ADVERSE for a trade of `side` (+1 long, -1 short) against the session drift."""
    drift, t_stat, control = (x * side for x in s3)
    if drift >= _W33_S3_MIN_DRIFT_BP and t_stat >= _W33_S3_MIN_T and drift > control:
        return "ALIGNED"
    if drift <= -_W33_S3_MIN_DRIFT_BP and t_stat <= -_W33_S3_MIN_T:
        return "ADVERSE"
    return "NEUTRAL"


def apply_wave33_infra_overlay(signal, context=None, *, strict=False, max_age_ms=_W33_MAX_AGE_MS):
    """Opt-in Wave 33 overlay for a `CombinedIntradaySignal`. Pure and advisory: returns a decision record (it
    never mutates `signal` and places nothing); the caller applies `size_multiplier` /
    `adjusted_target_weight`.

    `context` keys (optional; bad blocks fail closed, missing ones only under `strict`):
      * `bocpd`: BOCPD run on the breadth series. TRANSITION_WATCH is the early warning (0.75x), POST_SHOCK_STABILIZING
        takes 0.50x, and a CHANGEPOINT_TRIGGER (breadth collapse) vetoes new risk;
      * `session_drift`: S3 session conditioning for the signal's side (sign of `target_weight`). Aligned keeps
        size, unconfirmed takes 0.75x, adverse (<= -2.0 bp, t <= -1.5) vetoes;
      * `o4`, `venue`, `flash_lender`, `flash_fee_bp`: O4 / Drift / Kamino 0 bp safety vetoes.
    A flat or halted signal, `reduce_only=True` or an exit `action` (HALT, FLATTEN, ...) is never gated."""
    max_age_ms = _w33_check_age(max_age_ms)
    ctx = {} if context is None else context
    symbol = _w33_symbol(signal, ctx)
    weight = _w33_val(_w33_get(signal, "target_weight"))
    if _w33_get(signal, "halted") is True or (weight is not None and weight == _W33_ZERO) or _w33_risk_reducing(ctx):
        return _w33_result("intraday_breadth_engine", symbol, True, (), _W33_ONE, {})
    now_ms = _w33_ts(_w33_get(ctx, "now_ms"))
    reasons = _w33_safety_vetoes(ctx, symbol, now_ms, max_age_ms, strict)
    if weight is None:
        reasons.append("W33_INVALID_TARGET_WEIGHT")
    breadth_mult, state = _w33_unc(ctx, "bocpd", now_ms, max_age_ms, strict, reasons, veto_on_trigger=True)
    comps = {"bocpd": {"state": state, "multiplier": breadth_mult}}
    session_mult = _W33_ONE
    s3 = _w33_s3_read(ctx, now_ms, max_age_ms, strict, reasons)
    if s3 is not None and weight is not None:
        s3_state = _w33_s3_state(s3, 1 if weight > _W33_ZERO else -1)
        comps["session_drift"] = {"state": s3_state}
        if s3_state == "ADVERSE":
            reasons.append("W33_S3_ADVERSE_SESSION_DRIFT")
        elif s3_state == "NEUTRAL":
            session_mult = _W33_N("0.75")
    res = _w33_result("intraday_breadth_engine", symbol, False, reasons, breadth_mult * session_mult, comps,
                      breadth_collapse_warning=state in ("TRANSITION_WATCH", "CHANGEPOINT_TRIGGER"))
    res["adjusted_target_weight"] = _w33_scaled_weight(signal, res["size_multiplier"])
    return res
