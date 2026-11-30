"""APEX Wave 13 Engine #2 — Multi-Venue Post-Only Maker-Rebate & Queue-Priority Spread Harvester.

================================================================================
FORMAL MATHEMATICAL SPECIFICATION (docs/GROUND_TRUTH.md §0, §1, §2, §4, §6)
================================================================================

1. Economic Thesis: Flipping -9 bp Taker Drag into Positive Maker Expectancy
   Directional taker strategies on crypto perpetual venues pay roughly 4.5 bp
   one-way taker fee (Hyperliquid base tier; 5.0-5.5 bp on Binance/OKX/Bybit)
   plus 1-3 bp half-spread crossing and slippage — a ~11-15 bp round-trip cost
   hurdle (9.0 bp in taker fees alone on Hyperliquid). At $200k-$10M scale, a
   disciplined post-only market maker that harvests passive bid/ask spread while
   qualifying for VIP maker rebates (-0.30 to -0.50 bp fee, i.e. +0.30 to +0.50
   bp rebate earned per fill) flips fee drag from negative to positive:

       E[Net Edge_bp] = spread_capture_bp
                        + maker_rebate_bp
                        - adverse_selection_markout_bp
                        - infra_friction_bp
                        + funding_carry_bp

   Sign conventions (strictly enforced everywhere in this module):
     - `maker_fee_bp > 0`: fee PAID by maker (e.g. Hyperliquid base = +1.5 bp).
     - `maker_fee_bp < 0`: rebate EARNED by maker (e.g. VIP tier = -0.30 to -0.50 bp).
     - `maker_rebate_bp = -maker_fee_bp`: positive = cash rebate received;
       negative = maker fee paid.
     - `adverse_selection_markout_bp >= 0`: adverse-selection cost incurred by a
       filled passive quote (higher = worse).
     - `funding_rate`: per venue interval as published; long pays `rate * notional`
       when `rate > 0`, short receives (GROUND_TRUTH.md §1.1).

   CRITICAL HONESTY DISCLOSURE (AGENTS.md & GROUND_TRUTH.md §1.1-§1.2):
     - Hyperliquid base perp tier (1.5 bp maker / 4.5 bp taker) matches the
       repository's base constants (`hl_maker.py:20`, `desk/execution.py:45`,
       `apex/venue_profiles.py`), where `verified` has no fee entry; it is
       explicitly marked `fee_schedule_verified = False` until live account-tier
       verification.
     - Hyperliquid VIP maker-rebate tier and ALL non-HL CEX / Intafaced VIP
       maker-rebate tiers (`binance`, `bybit`, `okx`, `intafaced`) are likewise
       explicitly marked `fee_schedule_verified = False` until real account volume
       qualifies and exchange fee schedules are independently verified.
     - This module is strictly `EXECUTION_MODE = "PAPER_SHADOW_ONLY"`,
       `LIVE_ORDER_CAPABLE = False`, `CANDIDATE_STATUS = "UNREGISTERED_RESEARCH_CANDIDATE"`.
       Passing `live=True` to any entry point raises `PermissionError` immediately.

2. Clock Domains & Causal Integrity (GROUND_TRUTH.md §0.2, §2, §6.1)
   - Bars are open-labelled (`bar_open_ms`) and become available strictly at
     `bar_close_ms = bar_open_ms + bar_duration_ms`.
   - Separate clock domains are maintained: `event_ms` (exchange), `recv_ms`
     (local receipt, `recv_ms >= event_ms`), and `decision_ms` (evaluation clock).
   - Fail-closed halts (`mode = "CANCEL_TOXIC"`): missing/negative/non-finite
     timestamps or non-monotonic `event_ms < prev_event_ms` (`UNKNOWN_TIMESTAMP`),
     unarrived data (`recv_ms > decision_ms`), stale quotes
     (`decision_ms - event_ms > max_quote_age_ms`), crossed/locked books
     (`best_bid >= best_ask`, `spread_bp <= 0`), or any `NaN`/`Inf` input.
   - Decision quotes for bar `t` use ONLY inputs available at bar `t`'s open
     (`bids`, `asks`, causal `vpin`, causal `hawkes_intensity`, causal realized
     volatility from `<= t-1`, prior inventory `Q_{t-1}`) and NEVER inspect
     bar `t`'s subsequent `close_mid_px`, `agg_buy_vol_usd`, `agg_sell_vol_usd`,
     or any bar `> t`.

3. Stoikov L1/L2 Microprice & Avellaneda-Stoikov Toxicity-Adjusted Quoting
   (a) L1/L2 Depth-Weighted Microprice & Orderbook Imbalance:
         w_l = decay^l   for level l in {0, 1, ..., L-1}
         I_L1 = (V_b,0 - V_a,0) / (V_b,0 + V_a,0) in [-1, +1]
         I_L2 = sum_l w_l * (V_b,l - V_a,l) / sum_l w_l * (V_b,l + V_a,l)
         s_L1 = (p_b * V_a,0 + p_a * V_b,0) / (V_b,0 + V_a,0)
              = m + 0.5 * (p_a - p_b) * I_L1
         s_micro = clamp(m + 0.5 * (p_a - p_b) * I_L2, p_b, p_a)
       Notice when L = 1 (touch-only book), I_L2 == I_L1 and s_micro == s_L1
       identically.

   (b) Avellaneda-Stoikov Reservation Price:
         r = s_micro - q * gamma * sigma^2 * tau
       In dimensionless fractional form (exact scaling across any price level):
         q_norm = clamp(inventory_usd / max_inventory_usd, -1.0, +1.0)
         skew_frac = q_norm * gamma * (sigma^2) * tau_years
         r = s_micro * (1.0 - skew_frac)
       where `sigma` is annualized fractional volatility and
       `tau_years = tau_seconds / 31_536_000.0`.
       When long (`q_norm > 0`), `r < s_micro`, lowering both bid and ask to
       discourage additional longs and accelerate inventory reduction.

   (c) Optimal Half-Spread with Adverse-Selection Toxicity Widening:
         delta_AS_frac = 0.5 * gamma * (sigma^2) * tau_years
                         + (1.0 / gamma) * ln(1.0 + gamma / k_arrival)
         delta_AS_bp = 1e4 * delta_AS_frac
         delta*_bp = delta_AS_bp + kappa_vpin * VPIN + kappa_hawkes * lambda_hawkes
       Fee-aware floor: positive maker fees lift the minimum quoted half-spread
       (`base_min_half_spread_bp + maker_fee_bp`), whereas maker rebates permit
       tighter touch-joining (`max(tick_bp, base_min_half_spread_bp + maker_fee_bp)`).

   (d) Strict Post-Only Non-Crossing Guard & Exact Decimal Tick/Lot Rounding:
         quote_bid_px = min(floor_tick(r * (1 - delta*_bp * 1e-4)),
                            floor_tick(best_ask - tick_size))   < best_ask
         quote_ask_px = max(ceil_tick(r * (1 + delta*_bp * 1e-4)),
                            ceil_tick(best_bid + tick_size))    > best_bid
         size_base = floor_lot(notional_usd / quote_px, lot_size)
       Enforces `quote_bid_px < best_ask`, `quote_ask_px > best_bid`,
       `quote_bid_px < quote_ask_px`, and `$10.0` minimum order notional
       (except whole-position reduce-only closes per GROUND_TRUTH.md §1.1).

   (e) Adverse-Selection Cancel Shield & Reduce-Only Inventory Cap:
       - If `vpin >= 0.72` OR `hawkes_intensity >= 0.70` OR `spread_bp <= 0` OR
         invalid/stale/non-finite book/timestamp: immediately pull BOTH quotes
         (`mode = "CANCEL_TOXIC"`, zero active size).
       - Else if `abs(inventory_usd) >= max_inventory_usd`: pull the risk-
         increasing side completely and quote ONLY the risk-reducing side
         (`mode = "REDUCE_ONLY_CAP"`, `reduce_only = True`, notional capped at
         `min(quote_size_usd, abs(inventory_usd))` so fills never flip sign).

4. Realistic FIFO Queue-Position Fill Mechanics & Adverse-Selection Markout
   Passive fills are NEVER assumed to execute at mid and NEVER receive fantasy
   100% fill probability:
     - Effective queue ahead (`q_ahead_eff`) scales with resting L1 queue depth
       and ticks behind the touch (`1 + 0.85 * ticks_behind`).
     - Queue depletion compares aggressive market volume (`V_mkt`: `agg_sell_vol_usd`
       against our bid, `agg_buy_vol_usd` against our ask) against `q_ahead_eff`:
         excess_vol = max(0, V_mkt - q_ahead_eff)
       with a strictly bounded queue-churn tail ONLY when `V_mkt >= 0.35 * q_ahead_eff`,
       so `V_mkt << q_ahead_eff` yields zero fills.
     - Causal Pre-Fill Cancellation (zero lookahead on `close_mid`):
       Pre-fill cancellation is driven strictly by pre-bar causal toxicity
       observations (`vpin >= vpin_caution_threshold` or
       `hawkes_intensity >= hawkes_caution_threshold`) and cancel-ack latency
       (`cancel_ack_ms = cancel_send_ms + latency_ms < trade_arrival_ms` when
       explicit timestamps are given, or symmetric pre-bar latency survival
       factor `p_cancel = exp(-latency_ms / tau_sweep_ms) * clamp(1 - 0.35 *
       toxicity_mult * max(VPIN, lambda_hawkes), 0.05, 0.95)` in aggregate bar
       mode). It NEVER inspects `close_mid` or completed-bar adverse move
       direction to cancel fills retroactively; passive fills arriving at or
       before cancel ack stand in full.
     - Exact Fill-to-Close MTM & Accounting Reconciliation (zero double-counting):
       Every newly filled order books exact signed mark-to-market from fill price
       to bar close: `signed_fill_qty * (close_mid - fill_px)` — which identically
       equals `spread_capture_usd - realized_mid_drift_cost_usd` with zero
       double-counting against pre-fill spread — plus explicit venue maker
       rebate/fee, residual sub-bar conditional toxicity/latency pickoff friction,
       and operational infra friction. Inventory average cost basis and equity
       reconcile identically across all bars.

5. Capacity Saturation ($100k -> $250M), Purged WF OOS, DSR, PBO & 7 Crises
   - Maker capacity combines queue-ahead crowding (`quote_size / l1_depth`
     degrading fill probability & spread capture) with Almgren-Chriss square-root
     inventory-rebalancing impact (`1e4 * (Y_temp + Y_perm) * sigma_daily * sqrt(Q / ADV)`),
     demonstrating realistic capacity saturation beyond ~$5M-$15M AUM.
   - Deflated Sharpe Ratio uses Bailey & Lopez de Prado (2014) against the firm
     registry (`N = 320`, `FIRM_SR_SD = 0.91`), accompanied by Purged Walk-Forward
     OOS with embargo, empirical CSCV PBO, and all 7 canonical crypto crises
     (`2020-03`, `2021-05`, `2022-05`, `2022-11`, `2023-03`, `2024-08`, `2025-10`).
================================================================================
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP
import hashlib
import itertools
import json
import math
import statistics
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union
from apex.trials import REGISTRY_TRIALS

# ---------------------------------------------------------------------------
# 1. Constitutional Safety Constants & Fail-Closed Live Guard
# ---------------------------------------------------------------------------

EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
live_order_capable: bool = False
CANDIDATE_STATUS: str = "UNREGISTERED_RESEARCH_CANDIDATE"
ADVISORY_ONLY: bool = True

FIRM_REGISTRY_TRIALS: int = REGISTRY_TRIALS
FIRM_SR_SD: float = 0.91
EULER_GAMMA: float = 0.5772156649015329
HOURS_PER_YEAR: float = 8_760.0
SECONDS_PER_YEAR: float = 31_536_000.0
DAYS_PER_YEAR: float = 365.0
BP_PER_UNIT: float = 10_000.0

DEFAULT_VPIN_CANCEL_THRESHOLD: float = 0.72
DEFAULT_HAWKES_CANCEL_THRESHOLD: float = 0.70
DEFAULT_MIN_ORDER_USD: float = 10.0
DEFAULT_MAX_QUOTE_AGE_MS: int = 30_000
DEFAULT_STARTING_CAPITAL_USD: float = 200_000.0
DEFAULT_AUM_TIERS_USD: Tuple[float, ...] = (
    100_000.0,
    200_000.0,
    1_000_000.0,
    5_000_000.0,
    10_000_000.0,
    50_000_000.0,
    250_000_000.0,
)
DEFAULT_STRESS_MULTIPLIERS: Tuple[float, ...] = (1.0, 1.5, 2.0, 3.0)

CANONICAL_SEVEN_CRISES: Tuple[str, ...] = (
    "2020-03",
    "2021-05",
    "2022-05",
    "2022-11",
    "2023-03",
    "2024-08",
    "2025-10",
)

MODE_ACTIVE_TWO_SIDED: str = "ACTIVE_TWO_SIDED"
MODE_WIDENED_CAUTION: str = "WIDENED_CAUTION"
MODE_REDUCE_ONLY_CAP: str = "REDUCE_ONLY_CAP"
MODE_CANCEL_TOXIC: str = "CANCEL_TOXIC"

_EPS: float = 1e-12
_SQRT_2: float = math.sqrt(2.0)


def require_paper_shadow_mode(live: bool = False) -> None:
    """Fail closed with PermissionError if any caller attempts live execution."""
    if not isinstance(live, bool):
        raise ValueError(f"live flag must be a bool, got {type(live).__name__}")
    if live:
        raise PermissionError(
            "maker_rebate_queue_engine is strictly PAPER_SHADOW_ONLY "
            "(live_order_capable=False, UNREGISTERED_RESEARCH_CANDIDATE); "
            "live order placement is prohibited without explicit registration and authorization."
        )


# ---------------------------------------------------------------------------
# 2. Pure-Stdlib Math, Decimal Tick/Lot Quantization & Strict RFC-8259 JSON
# ---------------------------------------------------------------------------


def _is_finite_number(val: Any) -> bool:
    if isinstance(val, bool) or val is None:
        return False
    if isinstance(val, Decimal):
        return val.is_finite()
    if not isinstance(val, (int, float)):
        return False
    return math.isfinite(float(val))


def _require_finite(val: Any, name: str) -> float:
    if not _is_finite_number(val):
        raise ValueError(f"{name} must be a finite real number, got {val!r}")
    out = float(val)
    return 0.0 if abs(out) < 1e-15 else out


def _require_positive(val: Any, name: str) -> float:
    out = _require_finite(val, name)
    if out <= 0.0:
        raise ValueError(f"{name} must be > 0, got {out!r}")
    return out


def _require_non_negative(val: Any, name: str) -> float:
    out = _require_finite(val, name)
    if out < 0.0:
        raise ValueError(f"{name} must be >= 0, got {out!r}")
    return out


def _clean_float(val: float, digits: Optional[int] = None) -> float:
    x = _require_finite(val, "float_value")
    if digits is not None:
        x = round(x, digits)
    return 0.0 if abs(x) < 1e-15 else x


def _to_decimal(val: Union[float, int, Decimal, str], name: str = "value") -> Decimal:
    if isinstance(val, bool) or val is None:
        raise ValueError(f"{name} must be a finite numeric value, got {val!r}")
    if isinstance(val, Decimal):
        dec = val
    elif isinstance(val, int):
        dec = Decimal(val)
    elif isinstance(val, float):
        if not math.isfinite(val):
            raise ValueError(f"{name} must be finite, got {val!r}")
        dec = Decimal(str(val))
    elif isinstance(val, str):
        try:
            dec = Decimal(val.strip())
        except InvalidOperation as exc:
            raise ValueError(f"{name} is not a valid decimal: {val!r}") from exc
    else:
        raise ValueError(f"{name} has unsupported type: {type(val).__name__}")
    if not dec.is_finite():
        raise ValueError(f"{name} must be finite, got {val!r}")
    return dec


def _decimal_money(val: float) -> Decimal:
    return _to_decimal(val, "money").quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def to_json_safe(obj: Any) -> Any:
    """Recursively sanitize to strict RFC-8259 JSON-compatible values (rejecting NaN/Inf)."""
    if obj is None or isinstance(obj, (bool, str, int)):
        return obj
    if isinstance(obj, Decimal):
        if not obj.is_finite():
            raise ValueError(f"non-finite Decimal in JSON output: {obj!r}")
        f = float(obj)
        return 0.0 if abs(f) < 1e-15 else f
    if isinstance(obj, float):
        if not math.isfinite(obj):
            raise ValueError(f"non-finite float in JSON output: {obj!r}")
        return 0.0 if abs(obj) < 1e-15 else obj
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        return to_json_safe(obj.to_dict())
    if isinstance(obj, Mapping):
        return {str(k): to_json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [to_json_safe(v) for v in obj]
    raise TypeError(f"unsupported type for strict JSON serialization: {type(obj).__name__}")


def dumps_strict_json(obj: Any, *, indent: Optional[int] = None) -> str:
    """Serialize strictly per RFC-8259 with allow_nan=False and deterministic key sorting."""
    clean = to_json_safe(obj)
    if indent is None:
        return json.dumps(clean, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    return json.dumps(clean, sort_keys=True, indent=indent, ensure_ascii=True, allow_nan=False)


def _canonical_sha256(obj: Any) -> str:
    return hashlib.sha256(dumps_strict_json(obj).encode("utf-8")).hexdigest()


def hl_tick(price: float) -> float:
    """Hyperliquid 5-significant-figure tick rule (GROUND_TRUTH.md §1.1)."""
    px = _require_positive(price, "price")
    exponent = math.floor(math.log10(px)) - 4
    return float(Decimal("10") ** exponent)


def quantize_post_only_price(
    side: str,
    target_px: float,
    best_bid: float,
    best_ask: float,
    tick_size: float,
) -> float:
    """Quantize a post-only price onto the exact Decimal tick grid without crossing touch.

    Invariants:
      - side == 'bid': rounded DOWN to tick_size, strictly < best_ask and > 0.
      - side == 'ask': rounded UP to tick_size, strictly > best_bid.
    """
    side_norm = str(side).strip().lower()
    if side_norm not in ("bid", "ask"):
        raise ValueError(f"side must be 'bid' or 'ask', got {side!r}")

    t_dec = _to_decimal(_require_positive(tick_size, "tick_size"), "tick_size")
    p_dec = _to_decimal(_require_positive(target_px, "target_px"), "target_px")
    bb_dec = _to_decimal(_require_positive(best_bid, "best_bid"), "best_bid")
    ba_dec = _to_decimal(_require_positive(best_ask, "best_ask"), "best_ask")

    if bb_dec >= ba_dec:
        raise ValueError(f"crossed or locked book: best_bid={best_bid} >= best_ask={best_ask}")

    if side_norm == "bid":
        raw_ticks = (p_dec / t_dec).to_integral_value(rounding=ROUND_FLOOR)
        max_ticks = ((ba_dec - t_dec) / t_dec).to_integral_value(rounding=ROUND_FLOOR)
        while max_ticks * t_dec >= ba_dec and max_ticks > 0:
            max_ticks -= 1
        final_ticks = min(raw_ticks, max_ticks)
        if final_ticks <= 0:
            raise ValueError(
                f"unable to place positive post-only bid below best_ask={best_ask} with tick_size={tick_size}"
            )
        out_dec = final_ticks * t_dec
        out_f = float(out_dec)
        if not (0.0 < out_f < float(ba_dec)):
            out_dec = (final_ticks - 1) * t_dec
            out_f = float(out_dec)
            if not (0.0 < out_f < float(ba_dec)):
                raise ValueError("post-only bid clamp violated strict non-crossing bound")
        return out_f

    raw_ticks = (p_dec / t_dec).to_integral_value(rounding=ROUND_CEILING)
    min_ticks = ((bb_dec + t_dec) / t_dec).to_integral_value(rounding=ROUND_CEILING)
    while min_ticks * t_dec <= bb_dec:
        min_ticks += 1
    final_ticks = max(raw_ticks, min_ticks)
    out_dec = final_ticks * t_dec
    out_f = float(out_dec)
    if not (out_f > float(bb_dec)):
        out_dec = (final_ticks + 1) * t_dec
        out_f = float(out_dec)
        if not (out_f > float(bb_dec)):
            raise ValueError("post-only ask clamp violated strict non-crossing bound")
    return out_f


def quantize_lot_size(qty_base: float, lot_size: float) -> float:
    """Round base order size DOWN onto the exact Decimal lot grid."""
    q_dec = _to_decimal(_require_non_negative(qty_base, "qty_base"), "qty_base")
    l_dec = _to_decimal(_require_positive(lot_size, "lot_size"), "lot_size")
    if q_dec == 0:
        return 0.0
    lots = (q_dec / l_dec).to_integral_value(rounding=ROUND_FLOOR)
    if lots <= 0:
        return 0.0
    return float(lots * l_dec)


def _norm_cdf(x: float) -> float:
    if x < -6.0:
        return 0.5 * math.erfc(-x / _SQRT_2)
    return 0.5 * (1.0 + math.erf(x / _SQRT_2))


def _norm_ppf(p: float) -> float:
    prob = min(max(float(p), 1e-15), 1.0 - 1e-15)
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
    if prob < plow:
        q = math.sqrt(-2.0 * math.log(prob))
        x = (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / (
            (((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0
        )
    elif prob <= 1.0 - plow:
        q = prob - 0.5
        r = q * q
        x = (((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5]) * q / (
            ((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r + 1.0
        )
    else:
        q = math.sqrt(-2.0 * math.log(1.0 - prob))
        x = -(((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / (
            (((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0
        )
    err = _norm_cdf(x) - prob
    u = err * math.sqrt(2.0 * math.pi) * math.exp(0.5 * x * x)
    denom = 1.0 + 0.5 * x * u
    if abs(denom) > 1e-12:
        x -= u / denom
    return float(x)


def compute_deflated_sharpe_ratio(
    returns: Sequence[float],
    *,
    periods_per_year: float = HOURS_PER_YEAR,
    n_trials: int = FIRM_REGISTRY_TRIALS,
    firm_sr_sd: float = FIRM_SR_SD,
) -> Dict[str, float]:
    """Compute Bailey & Lopez de Prado (2014) PSR and Deflated Sharpe Ratio (DSR).

    Uses per-period Sharpe for the standard-error denominator and scales the
    annualized cross-trial variance threshold `firm_sr_sd` to per-period units
    matching `apex/backtest/metrics.py` & `docs/GROUND_TRUTH.md §5`.
    """
    n = len(returns)
    if n < 3:
        return {
            "sharpe_ann": 0.0,
            "sr_star_ann": 0.0,
            "psr": 0.5,
            "dsr": 0.5,
            "skewness": 0.0,
            "kurtosis": 3.0,
            "n_trials": float(n_trials),
            "firm_sr_sd": float(firm_sr_sd),
        }
    vals = [_require_finite(r, "return") for r in returns]
    mean_r = math.fsum(vals) / n
    var_r = math.fsum((r - mean_r) ** 2 for r in vals) / (n - 1)
    std_r = math.sqrt(max(var_r, 0.0))
    if std_r <= _EPS:
        return {
            "sharpe_ann": 0.0,
            "sr_star_ann": 0.0,
            "psr": 0.5,
            "dsr": 0.5,
            "skewness": 0.0,
            "kurtosis": 3.0,
            "n_trials": float(n_trials),
            "firm_sr_sd": float(firm_sr_sd),
        }

    sr_bar = mean_r / std_r
    ann_scale = math.sqrt(float(periods_per_year))
    sr_ann = sr_bar * ann_scale

    m3 = math.fsum(((r - mean_r) / std_r) ** 3 for r in vals) / n
    m4 = math.fsum(((r - mean_r) / std_r) ** 4 for r in vals) / n
    kurt = max(1.0, m4)

    # Expected maximum annualized SR across N independent trials (False Strategy Theorem)
    n_eff = max(1, int(n_trials))
    if n_eff <= 1 or firm_sr_sd <= 0.0:
        sr_star_ann = 0.0
    else:
        z1 = _norm_ppf(1.0 - 1.0 / n_eff)
        z2 = _norm_ppf(1.0 - 1.0 / (n_eff * math.e))
        sr_star_ann = float(firm_sr_sd) * ((1.0 - EULER_GAMMA) * z1 + EULER_GAMMA * z2)

    sr_star_bar = sr_star_ann / ann_scale

    denom_psr = math.sqrt(max(1e-12, 1.0 - m3 * sr_bar + 0.25 * (kurt - 1.0) * (sr_bar ** 2)))
    z_psr = (sr_bar * math.sqrt(n - 1.0)) / denom_psr
    psr = _norm_cdf(z_psr)

    denom_dsr = math.sqrt(max(1e-12, 1.0 - m3 * sr_bar + 0.25 * (kurt - 1.0) * (sr_bar ** 2)))
    z_dsr = ((sr_bar - sr_star_bar) * math.sqrt(n - 1.0)) / denom_dsr
    dsr = _norm_cdf(z_dsr)

    return {
        "sharpe_ann": _clean_float(sr_ann, 6),
        "sr_star_ann": _clean_float(sr_star_ann, 6),
        "psr": _clean_float(psr, 6),
        "dsr": _clean_float(dsr, 6),
        "skewness": _clean_float(m3, 6),
        "kurtosis": _clean_float(kurt, 6),
        "n_trials": float(n_eff),
        "firm_sr_sd": _clean_float(firm_sr_sd, 4),
    }


def compute_return_stats(
    returns: Sequence[float],
    *,
    periods_per_year: float = HOURS_PER_YEAR,
    n_trials: int = FIRM_REGISTRY_TRIALS,
    firm_sr_sd: float = FIRM_SR_SD,
) -> Dict[str, float]:
    """Compute complete risk, return, tail, and DSR/PSR statistics on a return stream."""
    n = len(returns)
    if n < 2:
        return {
            "n_bars": float(n),
            "total_return": 0.0,
            "annualized_return": 0.0,
            "cagr": 0.0,
            "annualized_vol": 0.0,
            "sharpe": 0.0,
            "sortino": 0.0,
            "calmar": 0.0,
            "max_drawdown": 0.0,
            "profit_factor": 0.0,
            "win_rate": 0.0,
            "var_95": 0.0,
            "cvar_99": 0.0,
            "psr": 0.5,
            "dsr": 0.5,
            "sr_star_ann": 0.0,
        }

    vals = [_require_finite(r, "return") for r in returns]
    mean_r = math.fsum(vals) / n
    var_r = math.fsum((r - mean_r) ** 2 for r in vals) / (n - 1)
    std_r = math.sqrt(max(var_r, 0.0))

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

    total_ret = eq - 1.0
    years = max(n / float(periods_per_year), 1e-9)
    cagr = (eq ** (1.0 / years) - 1.0) if eq > 0.0 else -1.0
    cagr = max(-1.0, min(100.0, cagr))

    ann_ret = mean_r * float(periods_per_year)
    ann_vol = std_r * math.sqrt(float(periods_per_year))
    sharpe = (ann_ret / ann_vol) if ann_vol > _EPS else 0.0

    neg_sq = [min(0.0, r) ** 2 for r in vals]
    down_std = math.sqrt(math.fsum(neg_sq) / n)
    down_ann = down_std * math.sqrt(float(periods_per_year))
    sortino = (ann_ret / down_ann) if down_ann > _EPS else (10.0 if ann_ret > 0.0 else 0.0)
    calmar = (ann_ret / max_dd) if max_dd > 1e-6 else (10.0 if ann_ret > 0.0 else 0.0)

    pos_sum = math.fsum(r for r in vals if r > 0.0)
    neg_sum = abs(math.fsum(r for r in vals if r < 0.0))
    profit_factor = (pos_sum / neg_sum) if neg_sum > _EPS else (10.0 if pos_sum > 0.0 else 0.0)
    nonzero = [r for r in vals if abs(r) > 1e-12]
    win_rate = (sum(1 for r in nonzero if r > 0.0) / len(nonzero)) if nonzero else 0.0

    sorted_r = sorted(vals)
    idx_95 = max(0, min(n - 1, int(math.floor(0.05 * n))))
    idx_99 = max(1, min(n, int(math.ceil(0.01 * n))))
    var_95 = max(0.0, -sorted_r[idx_95])
    cvar_99 = max(0.0, -(math.fsum(sorted_r[:idx_99]) / idx_99))

    dsr_info = compute_deflated_sharpe_ratio(
        vals,
        periods_per_year=periods_per_year,
        n_trials=n_trials,
        firm_sr_sd=firm_sr_sd,
    )

    return {
        "n_bars": float(n),
        "total_return": _clean_float(total_ret, 6),
        "annualized_return": _clean_float(ann_ret, 6),
        "cagr": _clean_float(cagr, 6),
        "annualized_vol": _clean_float(ann_vol, 6),
        "sharpe": _clean_float(sharpe, 6),
        "sortino": _clean_float(min(50.0, max(-50.0, sortino)), 6),
        "calmar": _clean_float(min(50.0, max(-50.0, calmar)), 6),
        "max_drawdown": _clean_float(max_dd, 6),
        "profit_factor": _clean_float(min(50.0, profit_factor), 6),
        "win_rate": _clean_float(win_rate, 6),
        "var_95": _clean_float(var_95, 8),
        "cvar_99": _clean_float(cvar_99, 8),
        "psr": dsr_info["psr"],
        "dsr": dsr_info["dsr"],
        "sr_star_ann": dsr_info["sr_star_ann"],
    }


def _sharpe_of_slice(vals: Sequence[float], periods_per_year: float) -> float:
    n = len(vals)
    if n < 2:
        return 0.0
    m = math.fsum(vals) / n
    v = math.fsum((x - m) ** 2 for x in vals) / (n - 1)
    sd = math.sqrt(max(v, 0.0))
    if sd <= _EPS:
        return 0.0
    return (m / sd) * math.sqrt(float(periods_per_year))


def compute_purged_walk_forward(
    returns: Sequence[float],
    *,
    n_splits: int = 5,
    embargo_bars: int = 6,
    periods_per_year: float = HOURS_PER_YEAR,
) -> Dict[str, Any]:
    """Evaluate Purged Walk-Forward Out-of-Sample stability with an explicit embargo gap."""
    vals = [_require_finite(r, "return") for r in returns]
    n = len(vals)
    if n_splits < 2:
        raise ValueError("n_splits must be >= 2")
    if embargo_bars < 0:
        raise ValueError("embargo_bars must be >= 0")

    fold_len = n // (n_splits + 1)
    if fold_len < 10:
        raise ValueError(f"insufficient bars ({n}) for {n_splits} purged walk-forward splits")

    folds: List[Dict[str, Any]] = []
    oos_all: List[float] = []
    is_sharpes: List[float] = []
    oos_sharpes: List[float] = []

    for k in range(1, n_splits + 1):
        is_end = k * fold_len
        oos_start = is_end + embargo_bars
        oos_end = min(n, (k + 1) * fold_len)
        if oos_start >= oos_end - 2:
            continue
        is_slice = vals[:is_end]
        oos_slice = vals[oos_start:oos_end]
        sr_is = _sharpe_of_slice(is_slice, periods_per_year)
        sr_oos = _sharpe_of_slice(oos_slice, periods_per_year)
        oos_ret = math.prod(max(1e-9, 1.0 + r) for r in oos_slice) - 1.0
        folds.append(
            {
                "fold": k,
                "is_bars": len(is_slice),
                "embargo_bars": int(embargo_bars),
                "oos_bars": len(oos_slice),
                "is_sharpe": _clean_float(sr_is, 4),
                "oos_sharpe": _clean_float(sr_oos, 4),
                "oos_return": _clean_float(oos_ret, 6),
                "oos_positive": bool(sr_oos > 0.0),
            }
        )
        oos_all.extend(oos_slice)
        is_sharpes.append(sr_is)
        oos_sharpes.append(sr_oos)

    mean_is = (math.fsum(is_sharpes) / len(is_sharpes)) if is_sharpes else 0.0
    mean_oos = (math.fsum(oos_sharpes) / len(oos_sharpes)) if oos_sharpes else 0.0
    stitched_oos_sr = _sharpe_of_slice(oos_all, periods_per_year)
    retention = (mean_oos / mean_is) if abs(mean_is) > 1e-6 else 0.0

    return {
        "n_folds": len(folds),
        "embargo_bars": int(embargo_bars),
        "mean_is_sharpe": _clean_float(mean_is, 4),
        "mean_oos_sharpe": _clean_float(mean_oos, 4),
        "stitched_oos_sharpe": _clean_float(stitched_oos_sr, 4),
        "oos_positive_fold_ratio": _clean_float(
            sum(1 for f in folds if f["oos_positive"]) / max(1, len(folds)), 4
        ),
        "oos_is_retention": _clean_float(retention, 4),
        "folds": folds,
    }


def compute_cscv_pbo(
    strategy_return_matrix: Mapping[str, Sequence[float]],
    *,
    n_blocks: int = 8,
    periods_per_year: float = HOURS_PER_YEAR,
) -> Dict[str, Any]:
    """Compute Bailey-Borwein-Lopez de Prado-Zhu CSCV Probability of Backtest Overfitting (PBO)."""
    if not strategy_return_matrix or len(strategy_return_matrix) < 2:
        raise ValueError("CSCV PBO requires at least 2 candidate return series")
    if n_blocks < 4 or n_blocks % 2 != 0:
        raise ValueError("n_blocks must be an even integer >= 4")

    names = sorted(strategy_return_matrix.keys())
    matrix = [[_require_finite(x, f"{nm}[{i}]") for i, x in enumerate(strategy_return_matrix[nm])] for nm in names]
    t_len = len(matrix[0])
    if any(len(row) != t_len for row in matrix):
        raise ValueError("all candidate series in CSCV matrix must have identical length")

    block_len = t_len // n_blocks
    if block_len < 4:
        raise ValueError(f"series length {t_len} too short for {n_blocks} CSCV blocks")

    # Pre-partition each candidate into S contiguous blocks
    blocks: List[List[List[float]]] = [
        [row[b * block_len : (b + 1) * block_len] for b in range(n_blocks)]
        for row in matrix
    ]

    half = n_blocks // 2
    all_idx = tuple(range(n_blocks))
    logits: List[float] = []
    overfit_count = 0
    total_splits = 0

    for is_combo in itertools.combinations(all_idx, half):
        is_set = set(is_combo)
        oos_combo = tuple(i for i in all_idx if i not in is_set)

        is_scores: List[float] = []
        oos_scores: List[float] = []
        for s_idx in range(len(names)):
            is_r = [x for b in is_combo for x in blocks[s_idx][b]]
            oos_r = [x for b in oos_combo for x in blocks[s_idx][b]]
            is_scores.append(_sharpe_of_slice(is_r, periods_per_year))
            oos_scores.append(_sharpe_of_slice(oos_r, periods_per_year))

        best_is_idx = max(range(len(names)), key=lambda i: is_scores[i])
        best_oos_score = oos_scores[best_is_idx]

        # Relative rank w_bar in (0, 1) of the IS-winner inside OOS
        n_below = sum(1 for x in oos_scores if x < best_oos_score)
        n_equal = sum(1 for x in oos_scores if abs(x - best_oos_score) <= 1e-12)
        rank_frac = (n_below + 0.5 * n_equal) / float(len(names))
        w_bar = min(max(rank_frac, 1e-4), 1.0 - 1e-4)
        logit = math.log(w_bar / (1.0 - w_bar))
        logits.append(logit)
        if logit <= 0.0:
            overfit_count += 1
        total_splits += 1

    pbo = overfit_count / float(max(1, total_splits))
    mean_logit = math.fsum(logits) / float(max(1, len(logits)))
    return {
        "pbo": _clean_float(pbo, 6),
        "n_candidates": len(names),
        "n_blocks": int(n_blocks),
        "n_combinations": int(total_splits),
        "mean_rank_logit": _clean_float(mean_logit, 6),
    }


# ---------------------------------------------------------------------------
# 3. Explicit Multi-Venue Maker Fee & Rebate Schedules (Honest Verification)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class VenueMakerProfile:
    """Explicit venue post-only maker/taker fee, rebate, and microstructure profile.

    Fee sign convention:
      - `maker_fee_bp > 0`: maker pays fee (e.g., Hyperliquid base = +1.5 bp).
      - `maker_fee_bp < 0`: maker earns rebate (e.g., VIP tier = -0.30 to -0.50 bp).
      - `maker_rebate_bp` property returns `-maker_fee_bp` (positive = rebate earned).

    `fee_schedule_verified` MUST remain `False` for every VIP rebate tier and
    every non-Hyperliquid CEX/Intafaced tier until volume qualification and live
    venue schedules are independently confirmed (AGENTS.md & GROUND_TRUTH.md §1).
    """

    profile_id: str
    venue: str
    tier: str
    maker_fee_bp: float
    taker_fee_bp: float
    base_maker_fee_bp: float
    vip_maker_fee_bp: float
    fee_schedule_verified: bool
    vip_fee_schedule_verified: bool
    funding_interval_h: float
    post_only_tif: str
    min_order_usd: float
    default_tick_size: float
    default_lot_size: float
    typical_latency_ms: float
    effective_adv_usd: float
    l1_typical_depth_usd: float
    use_hl_5sig_tick: bool = False
    order_path: str = "none"
    verification_note: str = ""

    def __post_init__(self) -> None:
        _require_finite(self.maker_fee_bp, "maker_fee_bp")
        _require_non_negative(self.taker_fee_bp, "taker_fee_bp")
        _require_finite(self.base_maker_fee_bp, "base_maker_fee_bp")
        _require_finite(self.vip_maker_fee_bp, "vip_maker_fee_bp")
        _require_positive(self.funding_interval_h, "funding_interval_h")
        if 24.0 % self.funding_interval_h != 0.0:
            raise ValueError(f"funding_interval_h must divide 24, got {self.funding_interval_h}")
        _require_positive(self.min_order_usd, "min_order_usd")
        _require_positive(self.default_tick_size, "default_tick_size")
        _require_positive(self.default_lot_size, "default_lot_size")
        _require_positive(self.typical_latency_ms, "typical_latency_ms")
        _require_positive(self.effective_adv_usd, "effective_adv_usd")
        _require_positive(self.l1_typical_depth_usd, "l1_typical_depth_usd")
        if not isinstance(self.fee_schedule_verified, bool):
            raise ValueError("fee_schedule_verified must be bool")
        if not isinstance(self.vip_fee_schedule_verified, bool):
            raise ValueError("vip_fee_schedule_verified must be bool")

    @property
    def maker_rebate_bp(self) -> float:
        """Signed rebate in bp: positive = cash rebate earned, negative = maker fee paid."""
        return _clean_float(-self.maker_fee_bp, 6)

    @property
    def roundtrip_taker_fee_drag_bp(self) -> float:
        """Two-way taker fee drag in bp (e.g. 9.0 bp on Hyperliquid base)."""
        return _clean_float(2.0 * self.taker_fee_bp, 6)

    def resolve_tick_size(self, price: float, explicit_tick: Optional[float] = None) -> float:
        if explicit_tick is not None:
            return _require_positive(explicit_tick, "tick_size")
        if self.use_hl_5sig_tick:
            return hl_tick(price)
        return self.default_tick_size

    def to_dict(self) -> Dict[str, Any]:
        return {
            "profile_id": self.profile_id,
            "venue": self.venue,
            "tier": self.tier,
            "maker_fee_bp": _clean_float(self.maker_fee_bp, 4),
            "maker_rebate_bp": _clean_float(self.maker_rebate_bp, 4),
            "taker_fee_bp": _clean_float(self.taker_fee_bp, 4),
            "roundtrip_taker_fee_drag_bp": _clean_float(self.roundtrip_taker_fee_drag_bp, 4),
            "base_maker_fee_bp": _clean_float(self.base_maker_fee_bp, 4),
            "vip_maker_fee_bp": _clean_float(self.vip_maker_fee_bp, 4),
            "fee_schedule_verified": bool(self.fee_schedule_verified),
            "vip_fee_schedule_verified": bool(self.vip_fee_schedule_verified),
            "funding_interval_h": _clean_float(self.funding_interval_h, 4),
            "post_only_tif": self.post_only_tif,
            "min_order_usd": _clean_float(self.min_order_usd, 2),
            "default_tick_size": _clean_float(self.default_tick_size, 8),
            "default_lot_size": _clean_float(self.default_lot_size, 8),
            "typical_latency_ms": _clean_float(self.typical_latency_ms, 2),
            "effective_adv_usd": _clean_float(self.effective_adv_usd, 2),
            "l1_typical_depth_usd": _clean_float(self.l1_typical_depth_usd, 2),
            "use_hl_5sig_tick": bool(self.use_hl_5sig_tick),
            "order_path": self.order_path,
            "verification_note": self.verification_note,
        }


VENUE_MAKER_PROFILES: Dict[str, VenueMakerProfile] = {
    "hyperliquid": VenueMakerProfile(
        profile_id="hyperliquid",
        venue="hyperliquid",
        tier="base",
        maker_fee_bp=1.5,
        taker_fee_bp=4.5,
        base_maker_fee_bp=1.5,
        vip_maker_fee_bp=-0.30,
        fee_schedule_verified=False,
        vip_fee_schedule_verified=False,
        funding_interval_h=1.0,
        post_only_tif="Alo",
        min_order_usd=10.0,
        default_tick_size=0.01,
        default_lot_size=0.001,
        typical_latency_ms=35.0,
        effective_adv_usd=450_000_000.0,
        l1_typical_depth_usd=130_000.0,
        use_hl_5sig_tick=True,
        order_path="paper_shadow_only",
        verification_note=(
            "Base perp tier 1.5 bp maker / 4.5 bp taker matches repo constants "
            "(GROUND_TRUTH.md §1.1, apex/venue_profiles.py), which has no verified "
            "fee entry; explicitly UNVERIFIED (fee_schedule_verified=False) until "
            "live account-tier confirmation. VIP rebate tier (-0.30 bp) is also UNVERIFIED."
        ),
    ),
    "hyperliquid_vip": VenueMakerProfile(
        profile_id="hyperliquid_vip",
        venue="hyperliquid",
        tier="vip_mm_rebate",
        maker_fee_bp=-0.30,
        taker_fee_bp=4.5,
        base_maker_fee_bp=1.5,
        vip_maker_fee_bp=-0.30,
        fee_schedule_verified=False,
        vip_fee_schedule_verified=False,
        funding_interval_h=1.0,
        post_only_tif="Alo",
        min_order_usd=10.0,
        default_tick_size=0.01,
        default_lot_size=0.001,
        typical_latency_ms=25.0,
        effective_adv_usd=450_000_000.0,
        l1_typical_depth_usd=130_000.0,
        use_hl_5sig_tick=True,
        order_path="paper_shadow_only",
        verification_note=(
            "Prospective Hyperliquid VIP/MM maker rebate (-0.30 bp = +0.30 bp rebate). "
            "Explicitly UNVERIFIED (fee_schedule_verified=False) until account volume qualifies."
        ),
    ),
    "binance": VenueMakerProfile(
        profile_id="binance",
        venue="binance",
        tier="vip_mm_rebate",
        maker_fee_bp=-0.50,
        taker_fee_bp=5.0,
        base_maker_fee_bp=2.0,
        vip_maker_fee_bp=-0.50,
        fee_schedule_verified=False,
        vip_fee_schedule_verified=False,
        funding_interval_h=8.0,
        post_only_tif="GTX",
        min_order_usd=10.0,
        default_tick_size=0.01,
        default_lot_size=0.001,
        typical_latency_ms=12.0,
        effective_adv_usd=2_500_000_000.0,
        l1_typical_depth_usd=350_000.0,
        use_hl_5sig_tick=False,
        order_path="none",
        verification_note=(
            "Binance USD-M prospective MM rebate tier (-0.50 bp; base 2.0/5.0 bp per "
            "GROUND_TRUTH.md §1.2). Explicitly UNVERIFIED (fee_schedule_verified=False); "
            "order_path='none'."
        ),
    ),
    "bybit": VenueMakerProfile(
        profile_id="bybit",
        venue="bybit",
        tier="vip_mm_rebate",
        maker_fee_bp=-0.50,
        taker_fee_bp=5.5,
        base_maker_fee_bp=2.0,
        vip_maker_fee_bp=-0.50,
        fee_schedule_verified=False,
        vip_fee_schedule_verified=False,
        funding_interval_h=8.0,
        post_only_tif="PostOnly",
        min_order_usd=10.0,
        default_tick_size=0.01,
        default_lot_size=0.001,
        typical_latency_ms=18.0,
        effective_adv_usd=1_100_000_000.0,
        l1_typical_depth_usd=210_000.0,
        use_hl_5sig_tick=False,
        order_path="none",
        verification_note=(
            "Bybit perp prospective Pro/MM rebate tier (-0.50 bp; base 2.0/5.5 bp per "
            "GROUND_TRUTH.md §1.2). Explicitly UNVERIFIED (fee_schedule_verified=False); "
            "order_path='none'."
        ),
    ),
    "okx": VenueMakerProfile(
        profile_id="okx",
        venue="okx",
        tier="vip_mm_rebate",
        maker_fee_bp=-0.50,
        taker_fee_bp=5.0,
        base_maker_fee_bp=2.0,
        vip_maker_fee_bp=-0.50,
        fee_schedule_verified=False,
        vip_fee_schedule_verified=False,
        funding_interval_h=8.0,
        post_only_tif="post_only",
        min_order_usd=10.0,
        default_tick_size=0.01,
        default_lot_size=0.001,
        typical_latency_ms=18.0,
        effective_adv_usd=950_000_000.0,
        l1_typical_depth_usd=190_000.0,
        use_hl_5sig_tick=False,
        order_path="none",
        verification_note=(
            "OKX perp prospective MM rebate tier (-0.50 bp; base 2.0/5.0 bp per "
            "GROUND_TRUTH.md §1.2). Explicitly UNVERIFIED (fee_schedule_verified=False); "
            "order_path='none'."
        ),
    ),
    "intafaced": VenueMakerProfile(
        profile_id="intafaced",
        venue="intafaced",
        tier="vip_mm_rebate",
        maker_fee_bp=-0.40,
        taker_fee_bp=4.0,
        base_maker_fee_bp=1.0,
        vip_maker_fee_bp=-0.40,
        fee_schedule_verified=False,
        vip_fee_schedule_verified=False,
        funding_interval_h=1.0,
        post_only_tif="PostOnly",
        min_order_usd=10.0,
        default_tick_size=0.01,
        default_lot_size=0.001,
        typical_latency_ms=10.0,
        effective_adv_usd=250_000_000.0,
        l1_typical_depth_usd=100_000.0,
        use_hl_5sig_tick=False,
        order_path="none",
        verification_note=(
            "Intafaced Exchange prospective house/VIP MM rebate tier (-0.40 bp). "
            "Explicitly UNVERIFIED (fee_schedule_verified=False); no venue adapter "
            "exists in APEX yet (GROUND_TRUTH.md §0.1)."
        ),
    ),
}


def get_venue_maker_profile(venue: Union[str, VenueMakerProfile]) -> VenueMakerProfile:
    """Resolve a venue identifier or pass through a validated VenueMakerProfile."""
    if isinstance(venue, VenueMakerProfile):
        return venue
    if not isinstance(venue, str) or not venue.strip():
        raise ValueError(f"venue must be a non-empty string or VenueMakerProfile, got {venue!r}")
    key = venue.strip().lower()
    if key not in VENUE_MAKER_PROFILES:
        valid = ", ".join(sorted(VENUE_MAKER_PROFILES))
        raise ValueError(f"unknown venue profile {venue!r}; expected one of: {valid}")
    return VENUE_MAKER_PROFILES[key]


def annualize_funding_rate(rate_per_interval: float, funding_interval_h: float) -> float:
    """Annualize a venue funding rate onto its own settlement clock (GROUND_TRUTH.md §1.2)."""
    r = _require_finite(rate_per_interval, "rate_per_interval")
    iv = _require_positive(funding_interval_h, "funding_interval_h")
    if 24.0 % iv != 0.0:
        raise ValueError(f"funding_interval_h must divide 24, got {iv}")
    return r * (24.0 / iv) * DAYS_PER_YEAR


def normalize_funding_to_bar(
    rate_per_interval: float,
    funding_interval_h: float,
    bar_hours: float,
) -> float:
    """Convert a venue-clock funding rate to the pro-rata funding accrual over `bar_hours`."""
    r = _require_finite(rate_per_interval, "rate_per_interval")
    iv = _require_positive(funding_interval_h, "funding_interval_h")
    bh = _require_positive(bar_hours, "bar_hours")
    return r * (bh / iv)


# ---------------------------------------------------------------------------
# 4. Data Structures (Frozen & Strictly JSON-Safe)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MicropriceSnapshot:
    """Result of causal Stoikov L1/L2 depth-weighted microprice & imbalance computation."""

    best_bid: float
    best_ask: float
    mid_px: float
    spread_px: float
    spread_bp: float
    l1_imbalance: float
    l2_imbalance: float
    imbalance: float
    l1_microprice: float
    microprice: float
    bid_depth_usd: float
    ask_depth_usd: float
    levels_used: int

    def to_dict(self) -> Dict[str, Any]:
        return {
            "best_bid": _clean_float(self.best_bid, 8),
            "best_ask": _clean_float(self.best_ask, 8),
            "mid_px": _clean_float(self.mid_px, 8),
            "spread_px": _clean_float(self.spread_px, 8),
            "spread_bp": _clean_float(self.spread_bp, 4),
            "l1_imbalance": _clean_float(self.l1_imbalance, 6),
            "l2_imbalance": _clean_float(self.l2_imbalance, 6),
            "imbalance": _clean_float(self.imbalance, 6),
            "l1_microprice": _clean_float(self.l1_microprice, 8),
            "microprice": _clean_float(self.microprice, 8),
            "bid_depth_usd": _clean_float(self.bid_depth_usd, 2),
            "ask_depth_usd": _clean_float(self.ask_depth_usd, 2),
            "levels_used": int(self.levels_used),
        }


@dataclass(frozen=True)
class MakerQuoteConfig:
    """Parameters governing Avellaneda-Stoikov quoting, toxicity shield, and FIFO simulation."""

    gamma: float = 16.0
    k_arrival: float = 14_000.0
    tau_seconds: float = 3_600.0
    kappa_vpin_bp: float = 3.2
    kappa_hawkes_bp: float = 2.8
    vpin_cancel_threshold: float = DEFAULT_VPIN_CANCEL_THRESHOLD
    hawkes_cancel_threshold: float = DEFAULT_HAWKES_CANCEL_THRESHOLD
    vpin_caution_threshold: float = 0.50
    hawkes_caution_threshold: float = 0.48
    base_min_half_spread_bp: float = 1.6
    max_half_spread_bp: float = 45.0
    max_quote_age_ms: int = DEFAULT_MAX_QUOTE_AGE_MS
    depth_levels: int = 5
    depth_decay: float = 0.50
    quote_notional_frac: float = 0.11
    max_inventory_frac: float = 0.22
    queue_churn_threshold_ratio: float = 0.55
    queue_churn_max_frac: float = 0.14
    tau_sweep_ms: float = 65.0
    as_base_bp: float = 0.50
    as_vpin_bp: float = 1.65
    as_hawkes_bp: float = 1.50
    base_infra_friction_bp: float = 0.25
    vol_lookback_bars: int = 24
    default_annual_vol: float = 0.55
    cancel_before_sweep_enabled: bool = True

    def __post_init__(self) -> None:
        _require_positive(self.gamma, "gamma")
        _require_positive(self.k_arrival, "k_arrival")
        _require_positive(self.tau_seconds, "tau_seconds")
        _require_non_negative(self.kappa_vpin_bp, "kappa_vpin_bp")
        _require_non_negative(self.kappa_hawkes_bp, "kappa_hawkes_bp")
        _require_positive(self.vpin_cancel_threshold, "vpin_cancel_threshold")
        _require_positive(self.hawkes_cancel_threshold, "hawkes_cancel_threshold")
        _require_non_negative(self.base_min_half_spread_bp, "base_min_half_spread_bp")
        _require_positive(self.max_half_spread_bp, "max_half_spread_bp")
        if self.max_quote_age_ms <= 0:
            raise ValueError("max_quote_age_ms must be > 0")
        if self.depth_levels < 1:
            raise ValueError("depth_levels must be >= 1")
        if not (0.0 < self.depth_decay <= 1.0):
            raise ValueError("depth_decay must lie in (0, 1]")
        if not (0.0 < self.quote_notional_frac <= 1.0):
            raise ValueError("quote_notional_frac must lie in (0, 1]")
        if not (0.0 < self.max_inventory_frac <= 2.0):
            raise ValueError("max_inventory_frac must lie in (0, 2]")
        _require_positive(self.tau_sweep_ms, "tau_sweep_ms")
        _require_non_negative(self.as_base_bp, "as_base_bp")
        _require_non_negative(self.as_vpin_bp, "as_vpin_bp")
        _require_non_negative(self.as_hawkes_bp, "as_hawkes_bp")
        _require_non_negative(self.base_infra_friction_bp, "base_infra_friction_bp")
        if self.vol_lookback_bars < 2:
            raise ValueError("vol_lookback_bars must be >= 2")
        _require_positive(self.default_annual_vol, "default_annual_vol")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "gamma": _clean_float(self.gamma, 4),
            "k_arrival": _clean_float(self.k_arrival, 2),
            "tau_seconds": _clean_float(self.tau_seconds, 2),
            "kappa_vpin_bp": _clean_float(self.kappa_vpin_bp, 4),
            "kappa_hawkes_bp": _clean_float(self.kappa_hawkes_bp, 4),
            "vpin_cancel_threshold": _clean_float(self.vpin_cancel_threshold, 4),
            "hawkes_cancel_threshold": _clean_float(self.hawkes_cancel_threshold, 4),
            "vpin_caution_threshold": _clean_float(self.vpin_caution_threshold, 4),
            "hawkes_caution_threshold": _clean_float(self.hawkes_caution_threshold, 4),
            "base_min_half_spread_bp": _clean_float(self.base_min_half_spread_bp, 4),
            "max_half_spread_bp": _clean_float(self.max_half_spread_bp, 4),
            "max_quote_age_ms": int(self.max_quote_age_ms),
            "depth_levels": int(self.depth_levels),
            "depth_decay": _clean_float(self.depth_decay, 4),
            "quote_notional_frac": _clean_float(self.quote_notional_frac, 4),
            "max_inventory_frac": _clean_float(self.max_inventory_frac, 4),
            "tau_sweep_ms": _clean_float(self.tau_sweep_ms, 2),
            "as_base_bp": _clean_float(self.as_base_bp, 4),
            "as_vpin_bp": _clean_float(self.as_vpin_bp, 4),
            "as_hawkes_bp": _clean_float(self.as_hawkes_bp, 4),
            "base_infra_friction_bp": _clean_float(self.base_infra_friction_bp, 4),
            "vol_lookback_bars": int(self.vol_lookback_bars),
            "default_annual_vol": _clean_float(self.default_annual_vol, 4),
            "cancel_before_sweep_enabled": bool(self.cancel_before_sweep_enabled),
        }


@dataclass(frozen=True)
class PostOnlyQuoteDecision:
    """Strictly causal post-only bid/ask quote decision with toxicity cancel shield."""

    mode: str
    cancel_reason: str
    venue_profile_id: str
    execution_mode: str
    live_order_capable: bool
    bid_active: bool
    ask_active: bool
    bid_reduce_only: bool
    ask_reduce_only: bool
    quote_bid_px: Optional[float]
    quote_ask_px: Optional[float]
    bid_size_base: float
    ask_size_base: float
    bid_notional_usd: float
    ask_notional_usd: float
    best_bid: float
    best_ask: float
    mid_px: float
    microprice: float
    imbalance: float
    spread_bp: float
    reservation_price: float
    inventory_skew_bp: float
    as_half_spread_bp: float
    toxicity_widening_bp: float
    optimal_half_spread_bp: float
    tick_size: float
    lot_size: float
    vpin: float
    hawkes_intensity: float
    inventory_usd: float
    max_inventory_usd: float

    def to_dict(self) -> Dict[str, Any]:
        return {
            "mode": self.mode,
            "cancel_reason": self.cancel_reason,
            "venue_profile_id": self.venue_profile_id,
            "execution_mode": self.execution_mode,
            "live_order_capable": bool(self.live_order_capable),
            "bid_active": bool(self.bid_active),
            "ask_active": bool(self.ask_active),
            "bid_reduce_only": bool(self.bid_reduce_only),
            "ask_reduce_only": bool(self.ask_reduce_only),
            "quote_bid_px": None if self.quote_bid_px is None else _clean_float(self.quote_bid_px, 8),
            "quote_ask_px": None if self.quote_ask_px is None else _clean_float(self.quote_ask_px, 8),
            "bid_size_base": _clean_float(self.bid_size_base, 8),
            "ask_size_base": _clean_float(self.ask_size_base, 8),
            "bid_notional_usd": _clean_float(self.bid_notional_usd, 2),
            "ask_notional_usd": _clean_float(self.ask_notional_usd, 2),
            "best_bid": _clean_float(self.best_bid, 8),
            "best_ask": _clean_float(self.best_ask, 8),
            "mid_px": _clean_float(self.mid_px, 8),
            "microprice": _clean_float(self.microprice, 8),
            "imbalance": _clean_float(self.imbalance, 6),
            "spread_bp": _clean_float(self.spread_bp, 4),
            "reservation_price": _clean_float(self.reservation_price, 8),
            "inventory_skew_bp": _clean_float(self.inventory_skew_bp, 4),
            "as_half_spread_bp": _clean_float(self.as_half_spread_bp, 4),
            "toxicity_widening_bp": _clean_float(self.toxicity_widening_bp, 4),
            "optimal_half_spread_bp": _clean_float(self.optimal_half_spread_bp, 4),
            "tick_size": _clean_float(self.tick_size, 8),
            "lot_size": _clean_float(self.lot_size, 8),
            "vpin": _clean_float(self.vpin, 6),
            "hawkes_intensity": _clean_float(self.hawkes_intensity, 6),
            "inventory_usd": _clean_float(self.inventory_usd, 2),
            "max_inventory_usd": _clean_float(self.max_inventory_usd, 2),
        }


@dataclass(frozen=True)
class MakerBar:
    """Single open-labelled market-making bar separating decision-time inputs from intrabar flow.

    Decision-time fields (known at `bar_open_ms` / `arrival_ms`):
      - `bids`, `asks`: L1/L2 book levels `((price, size_base), ...)`.
      - `vpin`: causal prior VPIN in [0, 1].
      - `hawkes_intensity`: causal prior normalized Hawkes intensity in [0, 1+].
      - `bid_queue_ahead_usd`, `ask_queue_ahead_usd`: resting queue ahead at touch.
      - `funding_rate_interval`: venue funding rate per venue settlement interval.

    Intrabar execution fields (realized during `[bar_open_ms, bar_close_ms]`):
      - `agg_buy_vol_usd`: aggressive market buy volume hitting asks.
      - `agg_sell_vol_usd`: aggressive market sell volume hitting bids.
      - `close_mid_px`: mid price at bar close (used for post-fill markout & MTM).
      - `high_px`, `low_px`: intrabar extremes.
    """

    bar_open_ms: int
    bar_duration_ms: int
    arrival_ms: int
    bids: Tuple[Tuple[float, float], ...]
    asks: Tuple[Tuple[float, float], ...]
    vpin: float
    hawkes_intensity: float
    bid_queue_ahead_usd: float
    ask_queue_ahead_usd: float
    agg_buy_vol_usd: float
    agg_sell_vol_usd: float
    close_mid_px: float
    high_px: float
    low_px: float
    funding_rate_interval: float = 0.0000125
    symbol: str = "ETH-PERP"
    tick_size: Optional[float] = None
    lot_size: Optional[float] = None

    @property
    def bar_close_ms(self) -> int:
        return int(self.bar_open_ms) + int(self.bar_duration_ms)

    @property
    def bar_hours(self) -> float:
        return float(self.bar_duration_ms) / 3_600_000.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "bar_open_ms": int(self.bar_open_ms),
            "bar_duration_ms": int(self.bar_duration_ms),
            "bar_close_ms": int(self.bar_close_ms),
            "arrival_ms": int(self.arrival_ms),
            "bids": [[_clean_float(p, 8), _clean_float(q, 8)] for p, q in self.bids],
            "asks": [[_clean_float(p, 8), _clean_float(q, 8)] for p, q in self.asks],
            "vpin": _clean_float(self.vpin, 6),
            "hawkes_intensity": _clean_float(self.hawkes_intensity, 6),
            "bid_queue_ahead_usd": _clean_float(self.bid_queue_ahead_usd, 2),
            "ask_queue_ahead_usd": _clean_float(self.ask_queue_ahead_usd, 2),
            "agg_buy_vol_usd": _clean_float(self.agg_buy_vol_usd, 2),
            "agg_sell_vol_usd": _clean_float(self.agg_sell_vol_usd, 2),
            "close_mid_px": _clean_float(self.close_mid_px, 8),
            "high_px": _clean_float(self.high_px, 8),
            "low_px": _clean_float(self.low_px, 8),
            "funding_rate_interval": _clean_float(self.funding_rate_interval, 8),
            "symbol": self.symbol,
            "tick_size": None if self.tick_size is None else _clean_float(self.tick_size, 8),
            "lot_size": None if self.lot_size is None else _clean_float(self.lot_size, 8),
        }


@dataclass(frozen=True)
class QueueFillStepResult:
    """Output of a single FIFO queue-position passive fill & markout step."""

    bid_filled: bool
    ask_filled: bool
    bid_fill_px: Optional[float]
    ask_fill_px: Optional[float]
    bid_fill_qty: float
    ask_fill_qty: float
    bid_fill_usd: float
    ask_fill_usd: float
    bid_fill_prob: float
    ask_fill_prob: float
    bid_eff_queue_ahead_usd: float
    ask_eff_queue_ahead_usd: float
    cancel_before_sweep_prob: float
    total_fill_usd: float
    spread_capture_usd: float
    maker_rebate_usd: float
    adverse_selection_usd: float
    infra_friction_usd: float
    net_fill_edge_usd: float
    spread_capture_bp: float
    maker_rebate_bp: float
    adverse_selection_markout_bp: float
    infra_friction_bp: float
    net_edge_bp: float
    taker_counterfactual_fee_usd: float
    rejected_min_notional: int
    bid_fill_mtm_usd: float = 0.0
    ask_fill_mtm_usd: float = 0.0
    new_fill_mtm_usd: float = 0.0
    cond_pickoff_usd: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "bid_filled": bool(self.bid_filled),
            "ask_filled": bool(self.ask_filled),
            "bid_fill_px": None if self.bid_fill_px is None else _clean_float(self.bid_fill_px, 8),
            "ask_fill_px": None if self.ask_fill_px is None else _clean_float(self.ask_fill_px, 8),
            "bid_fill_qty": _clean_float(self.bid_fill_qty, 8),
            "ask_fill_qty": _clean_float(self.ask_fill_qty, 8),
            "bid_fill_usd": _clean_float(self.bid_fill_usd, 2),
            "ask_fill_usd": _clean_float(self.ask_fill_usd, 2),
            "bid_fill_prob": _clean_float(self.bid_fill_prob, 6),
            "ask_fill_prob": _clean_float(self.ask_fill_prob, 6),
            "bid_eff_queue_ahead_usd": _clean_float(self.bid_eff_queue_ahead_usd, 2),
            "ask_eff_queue_ahead_usd": _clean_float(self.ask_eff_queue_ahead_usd, 2),
            "cancel_before_sweep_prob": _clean_float(self.cancel_before_sweep_prob, 6),
            "total_fill_usd": _clean_float(self.total_fill_usd, 2),
            "spread_capture_usd": _clean_float(self.spread_capture_usd, 4),
            "maker_rebate_usd": _clean_float(self.maker_rebate_usd, 4),
            "adverse_selection_usd": _clean_float(self.adverse_selection_usd, 4),
            "infra_friction_usd": _clean_float(self.infra_friction_usd, 4),
            "net_fill_edge_usd": _clean_float(self.net_fill_edge_usd, 4),
            "spread_capture_bp": _clean_float(self.spread_capture_bp, 4),
            "maker_rebate_bp": _clean_float(self.maker_rebate_bp, 4),
            "adverse_selection_markout_bp": _clean_float(self.adverse_selection_markout_bp, 4),
            "infra_friction_bp": _clean_float(self.infra_friction_bp, 4),
            "net_edge_bp": _clean_float(self.net_edge_bp, 4),
            "taker_counterfactual_fee_usd": _clean_float(self.taker_counterfactual_fee_usd, 4),
            "rejected_min_notional": int(self.rejected_min_notional),
            "bid_fill_mtm_usd": _clean_float(self.bid_fill_mtm_usd, 4),
            "ask_fill_mtm_usd": _clean_float(self.ask_fill_mtm_usd, 4),
            "new_fill_mtm_usd": _clean_float(self.new_fill_mtm_usd, 4),
            "cond_pickoff_usd": _clean_float(self.cond_pickoff_usd, 4),
        }


@dataclass(frozen=True)
class MakerBacktestRecord:
    """Single-bar audit record from causal maker-rebate backtest replay."""

    bar_index: int
    bar_open_ms: int
    mode: str
    cancel_reason: str
    quote_bid_px: Optional[float]
    quote_ask_px: Optional[float]
    bid_fill_usd: float
    ask_fill_usd: float
    inventory_base: float
    inventory_usd: float
    spread_capture_usd: float
    maker_rebate_usd: float
    adverse_selection_usd: float
    infra_friction_usd: float
    inventory_mtm_usd: float
    funding_usd: float
    net_pnl_usd: float
    bar_return: float
    equity_usd: float
    new_fill_mtm_usd: float = 0.0
    cond_pickoff_usd: float = 0.0
    avg_cost_px: float = 0.0
    realized_pnl_usd: float = 0.0
    unrealized_mtm_pnl_usd: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "bar_index": int(self.bar_index),
            "bar_open_ms": int(self.bar_open_ms),
            "mode": self.mode,
            "cancel_reason": self.cancel_reason,
            "quote_bid_px": None if self.quote_bid_px is None else _clean_float(self.quote_bid_px, 8),
            "quote_ask_px": None if self.quote_ask_px is None else _clean_float(self.quote_ask_px, 8),
            "bid_fill_usd": _clean_float(self.bid_fill_usd, 2),
            "ask_fill_usd": _clean_float(self.ask_fill_usd, 2),
            "inventory_base": _clean_float(self.inventory_base, 8),
            "inventory_usd": _clean_float(self.inventory_usd, 2),
            "spread_capture_usd": _clean_float(self.spread_capture_usd, 4),
            "maker_rebate_usd": _clean_float(self.maker_rebate_usd, 4),
            "adverse_selection_usd": _clean_float(self.adverse_selection_usd, 4),
            "infra_friction_usd": _clean_float(self.infra_friction_usd, 4),
            "inventory_mtm_usd": _clean_float(self.inventory_mtm_usd, 4),
            "new_fill_mtm_usd": _clean_float(self.new_fill_mtm_usd, 4),
            "cond_pickoff_usd": _clean_float(self.cond_pickoff_usd, 4),
            "funding_usd": _clean_float(self.funding_usd, 4),
            "net_pnl_usd": _clean_float(self.net_pnl_usd, 4),
            "bar_return": _clean_float(self.bar_return, 8),
            "equity_usd": _clean_float(self.equity_usd, 2),
            "avg_cost_px": _clean_float(self.avg_cost_px, 8),
            "realized_pnl_usd": _clean_float(self.realized_pnl_usd, 4),
            "unrealized_mtm_pnl_usd": _clean_float(self.unrealized_mtm_pnl_usd, 4),
        }


# ---------------------------------------------------------------------------
# 5. Core Pure Causal Functions
# ---------------------------------------------------------------------------


def compute_microprice_and_imbalance(
    bids: Sequence[Tuple[float, float]],
    asks: Sequence[Tuple[float, float]],
    *,
    depth_levels: int = 5,
    decay: float = 0.50,
) -> MicropriceSnapshot:
    """Compute Stoikov L1/L2 depth-weighted microprice and orderbook imbalance.

    Fails closed (raises `ValueError`) on empty, NaN/Inf, non-positive price,
    negative size, unordered book levels, zero liquidity, or crossed/locked book
    (`best_bid >= best_ask`).
    """
    if isinstance(depth_levels, bool) or not isinstance(depth_levels, int) or depth_levels < 1:
        raise ValueError(f"depth_levels must be an int >= 1, got {depth_levels!r}")
    dec_w = _require_positive(decay, "decay")
    if dec_w > 1.0:
        raise ValueError(f"decay must lie in (0, 1], got {dec_w!r}")

    if not bids or not asks:
        raise ValueError("orderbook bids and asks must both be non-empty")

    norm_bids: List[Tuple[float, float]] = []
    prev_bp: Optional[float] = None
    for idx, lvl in enumerate(bids):
        if not isinstance(lvl, (tuple, list)) or len(lvl) != 2:
            raise ValueError(f"bids[{idx}] must be a (price, size) pair")
        px = _require_positive(lvl[0], f"bids[{idx}].price")
        sz = _require_non_negative(lvl[1], f"bids[{idx}].size")
        if prev_bp is not None and px >= prev_bp:
            raise ValueError(f"bids must be strictly descending in price at index {idx}: {px} >= {prev_bp}")
        prev_bp = px
        norm_bids.append((px, sz))

    norm_asks: List[Tuple[float, float]] = []
    prev_ap: Optional[float] = None
    for idx, lvl in enumerate(asks):
        if not isinstance(lvl, (tuple, list)) or len(lvl) != 2:
            raise ValueError(f"asks[{idx}] must be a (price, size) pair")
        px = _require_positive(lvl[0], f"asks[{idx}].price")
        sz = _require_non_negative(lvl[1], f"asks[{idx}].size")
        if prev_ap is not None and px <= prev_ap:
            raise ValueError(f"asks must be strictly ascending in price at index {idx}: {px} <= {prev_ap}")
        prev_ap = px
        norm_asks.append((px, sz))

    best_bid, best_bid_sz = norm_bids[0]
    best_ask, best_ask_sz = norm_asks[0]
    if best_bid >= best_ask:
        raise ValueError(f"crossed or locked orderbook: best_bid={best_bid} >= best_ask={best_ask}")

    mid_px = 0.5 * (best_bid + best_ask)
    spread_px = best_ask - best_bid
    spread_bp = (spread_px / mid_px) * BP_PER_UNIT

    k_levels = min(depth_levels, len(norm_bids), len(norm_asks))
    l1_total = best_bid_sz + best_ask_sz

    w_bid_sum = 0.0
    w_ask_sum = 0.0
    bid_depth_usd = 0.0
    ask_depth_usd = 0.0
    for lvl_idx in range(k_levels):
        w = dec_w ** lvl_idx
        bp, bq = norm_bids[lvl_idx]
        ap, aq = norm_asks[lvl_idx]
        w_bid_sum += w * bq
        w_ask_sum += w * aq
        bid_depth_usd += bp * bq
        ask_depth_usd += ap * aq

    w_total = w_bid_sum + w_ask_sum
    if w_total <= _EPS:
        raise ValueError("orderbook has zero liquidity across top levels")

    if l1_total > _EPS:
        l1_imbalance = (best_bid_sz - best_ask_sz) / l1_total
        l1_microprice = (best_bid * best_ask_sz + best_ask * best_bid_sz) / l1_total
    else:
        l1_imbalance = 0.0
        l1_microprice = mid_px

    l2_imbalance = (w_bid_sum - w_ask_sum) / w_total
    l2_imbalance = max(-1.0, min(1.0, l2_imbalance))
    l1_imbalance = max(-1.0, min(1.0, l1_imbalance))

    # When L == 1, l2_imbalance == l1_imbalance and microprice == l1_microprice identically.
    microprice = mid_px + 0.5 * spread_px * l2_imbalance
    microprice = max(best_bid, min(best_ask, microprice))

    return MicropriceSnapshot(
        best_bid=best_bid,
        best_ask=best_ask,
        mid_px=mid_px,
        spread_px=spread_px,
        spread_bp=spread_bp,
        l1_imbalance=l1_imbalance,
        l2_imbalance=l2_imbalance,
        imbalance=l2_imbalance,
        l1_microprice=l1_microprice,
        microprice=microprice,
        bid_depth_usd=bid_depth_usd,
        ask_depth_usd=ask_depth_usd,
        levels_used=k_levels,
    )


def _cancel_decision(
    *,
    cancel_reason: str,
    venue_profile_id: str,
    best_bid: float = 0.0,
    best_ask: float = 0.0,
    mid_px: float = 0.0,
    microprice: float = 0.0,
    imbalance: float = 0.0,
    spread_bp: float = 0.0,
    reservation_price: float = 0.0,
    inventory_skew_bp: float = 0.0,
    as_half_spread_bp: float = 0.0,
    toxicity_widening_bp: float = 0.0,
    optimal_half_spread_bp: float = 0.0,
    tick_size: float = 0.01,
    lot_size: float = 0.001,
    vpin: float = 0.0,
    hawkes_intensity: float = 0.0,
    inventory_usd: float = 0.0,
    max_inventory_usd: float = 0.0,
) -> PostOnlyQuoteDecision:
    return PostOnlyQuoteDecision(
        mode=MODE_CANCEL_TOXIC,
        cancel_reason=cancel_reason,
        venue_profile_id=venue_profile_id,
        execution_mode=EXECUTION_MODE,
        live_order_capable=LIVE_ORDER_CAPABLE,
        bid_active=False,
        ask_active=False,
        bid_reduce_only=False,
        ask_reduce_only=False,
        quote_bid_px=None,
        quote_ask_px=None,
        bid_size_base=0.0,
        ask_size_base=0.0,
        bid_notional_usd=0.0,
        ask_notional_usd=0.0,
        best_bid=best_bid if math.isfinite(best_bid) else 0.0,
        best_ask=best_ask if math.isfinite(best_ask) else 0.0,
        mid_px=mid_px if math.isfinite(mid_px) else 0.0,
        microprice=microprice if math.isfinite(microprice) else 0.0,
        imbalance=imbalance if math.isfinite(imbalance) else 0.0,
        spread_bp=spread_bp if math.isfinite(spread_bp) else 0.0,
        reservation_price=reservation_price if math.isfinite(reservation_price) else 0.0,
        inventory_skew_bp=inventory_skew_bp if math.isfinite(inventory_skew_bp) else 0.0,
        as_half_spread_bp=as_half_spread_bp if math.isfinite(as_half_spread_bp) else 0.0,
        toxicity_widening_bp=toxicity_widening_bp if math.isfinite(toxicity_widening_bp) else 0.0,
        optimal_half_spread_bp=optimal_half_spread_bp if math.isfinite(optimal_half_spread_bp) else 0.0,
        tick_size=tick_size if (math.isfinite(tick_size) and tick_size > 0.0) else 0.01,
        lot_size=lot_size if (math.isfinite(lot_size) and lot_size > 0.0) else 0.001,
        vpin=vpin if math.isfinite(vpin) else 0.0,
        hawkes_intensity=hawkes_intensity if math.isfinite(hawkes_intensity) else 0.0,
        inventory_usd=inventory_usd if math.isfinite(inventory_usd) else 0.0,
        max_inventory_usd=max_inventory_usd if math.isfinite(max_inventory_usd) else 0.0,
    )


def compute_post_only_quotes_causal(
    bids: Sequence[Tuple[float, float]],
    asks: Sequence[Tuple[float, float]],
    *,
    inventory_usd: float = 0.0,
    max_inventory_usd: float = 70_000.0,
    quote_size_usd: float = 20_000.0,
    volatility: float = 0.55,
    vpin: float = 0.20,
    hawkes_intensity: float = 0.15,
    venue: Union[str, VenueMakerProfile] = "hyperliquid_vip",
    cfg: Optional[MakerQuoteConfig] = None,
    tick_size: Optional[float] = None,
    lot_size: Optional[float] = None,
    event_ms: Optional[int] = None,
    recv_ms: Optional[int] = None,
    decision_ms: Optional[int] = None,
    prev_event_ms: Optional[int] = None,
    live: bool = False,
) -> PostOnlyQuoteDecision:
    """Compute strictly causal Avellaneda-Stoikov post-only bid/ask quotes with Cancel Shield.

    Guarantees:
      - Raises `PermissionError` immediately if `live=True`.
      - Fails closed (`mode="CANCEL_TOXIC"`, zero active quotes) on any NaN/Inf,
        non-monotonic/negative/unarrived/stale timestamp, crossed/locked book
        (`spread_bp <= 0`), or toxic flow (`vpin >= 0.72` or `hawkes_intensity >= 0.70`).
      - When `abs(inventory_usd) >= max_inventory_usd` (and flow is non-toxic),
        pulls the risk-increasing side and quotes ONLY the reducing side
        (`mode="REDUCE_ONLY_CAP"`, `reduce_only=True`).
      - Strictly enforces post-only non-crossing (`quote_bid_px < best_ask`,
        `quote_ask_px > best_bid`, `quote_bid_px < quote_ask_px`) on the exact
        Decimal tick and lot grid with venue minimum order notional ($10 default).
    """
    require_paper_shadow_mode(live=live)

    config = cfg or MakerQuoteConfig()
    profile = get_venue_maker_profile(venue)

    # 1. Fail-closed timestamp & clock-domain validation
    for ts_name, ts_val in (
        ("event_ms", event_ms),
        ("recv_ms", recv_ms),
        ("decision_ms", decision_ms),
        ("prev_event_ms", prev_event_ms),
    ):
        if ts_val is not None:
            if isinstance(ts_val, bool) or not isinstance(ts_val, int) or ts_val < 0:
                return _cancel_decision(
                    cancel_reason="UNKNOWN_TIMESTAMP",
                    venue_profile_id=profile.profile_id,
                    tick_size=profile.default_tick_size,
                    lot_size=profile.default_lot_size,
                )

    if event_ms is not None and prev_event_ms is not None and event_ms < prev_event_ms:
        return _cancel_decision(
            cancel_reason="UNKNOWN_TIMESTAMP",
            venue_profile_id=profile.profile_id,
            tick_size=profile.default_tick_size,
            lot_size=profile.default_lot_size,
        )

    if event_ms is not None and recv_ms is not None and recv_ms < event_ms:
        return _cancel_decision(
            cancel_reason="UNKNOWN_TIMESTAMP",
            venue_profile_id=profile.profile_id,
            tick_size=profile.default_tick_size,
            lot_size=profile.default_lot_size,
        )

    if decision_ms is not None:
        if (event_ms is not None and event_ms > decision_ms) or (
            recv_ms is not None and recv_ms > decision_ms
        ):
            return _cancel_decision(
                cancel_reason="UNARRIVED_DATA",
                venue_profile_id=profile.profile_id,
                tick_size=profile.default_tick_size,
                lot_size=profile.default_lot_size,
            )
        if event_ms is not None and (decision_ms - event_ms) > config.max_quote_age_ms:
            return _cancel_decision(
                cancel_reason="STALE_BOOK",
                venue_profile_id=profile.profile_id,
                tick_size=profile.default_tick_size,
                lot_size=profile.default_lot_size,
            )

    # 2. Fail-closed numeric scalar validation (rejects NaN / Inf / invalid domains)
    if not (
        _is_finite_number(inventory_usd)
        and _is_finite_number(max_inventory_usd)
        and _is_finite_number(quote_size_usd)
        and _is_finite_number(volatility)
        and _is_finite_number(vpin)
        and _is_finite_number(hawkes_intensity)
    ):
        return _cancel_decision(
            cancel_reason="NON_FINITE_INPUT",
            venue_profile_id=profile.profile_id,
            tick_size=profile.default_tick_size,
            lot_size=profile.default_lot_size,
        )

    inv_usd = float(inventory_usd)
    max_inv = float(max_inventory_usd)
    q_size_usd = float(quote_size_usd)
    sigma = float(volatility)
    vpin_val = float(vpin)
    hawkes_val = float(hawkes_intensity)

    if max_inv <= 0.0 or q_size_usd <= 0.0 or sigma < 0.0 or vpin_val < 0.0 or hawkes_val < 0.0:
        return _cancel_decision(
            cancel_reason="INVALID_PARAMETER_DOMAIN",
            venue_profile_id=profile.profile_id,
            tick_size=profile.default_tick_size,
            lot_size=profile.default_lot_size,
            vpin=max(0.0, vpin_val),
            hawkes_intensity=max(0.0, hawkes_val),
            inventory_usd=inv_usd,
            max_inventory_usd=max(0.0, max_inv),
        )

    if tick_size is not None and (not _is_finite_number(tick_size) or float(tick_size) <= 0.0):
        return _cancel_decision(
            cancel_reason="NON_FINITE_INPUT",
            venue_profile_id=profile.profile_id,
            inventory_usd=inv_usd,
            max_inventory_usd=max_inv,
        )
    if lot_size is not None and (not _is_finite_number(lot_size) or float(lot_size) <= 0.0):
        return _cancel_decision(
            cancel_reason="NON_FINITE_INPUT",
            venue_profile_id=profile.profile_id,
            inventory_usd=inv_usd,
            max_inventory_usd=max_inv,
        )

    # 3. Validate orderbook & compute Stoikov L1/L2 microprice
    try:
        book = compute_microprice_and_imbalance(
            bids,
            asks,
            depth_levels=config.depth_levels,
            decay=config.depth_decay,
        )
    except ValueError:
        return _cancel_decision(
            cancel_reason="CROSSED_OR_INVALID_BOOK",
            venue_profile_id=profile.profile_id,
            tick_size=profile.default_tick_size if tick_size is None else float(tick_size),
            lot_size=profile.default_lot_size if lot_size is None else float(lot_size),
            vpin=vpin_val,
            hawkes_intensity=hawkes_val,
            inventory_usd=inv_usd,
            max_inventory_usd=max_inv,
        )

    if book.spread_bp <= 0.0:
        return _cancel_decision(
            cancel_reason="NONPOSITIVE_SPREAD",
            venue_profile_id=profile.profile_id,
            best_bid=book.best_bid,
            best_ask=book.best_ask,
            mid_px=book.mid_px,
            microprice=book.microprice,
            imbalance=book.imbalance,
            spread_bp=book.spread_bp,
            vpin=vpin_val,
            hawkes_intensity=hawkes_val,
            inventory_usd=inv_usd,
            max_inventory_usd=max_inv,
        )

    eff_tick = profile.resolve_tick_size(book.mid_px, explicit_tick=tick_size)
    eff_lot = profile.default_lot_size if lot_size is None else float(lot_size)

    # 4. Avellaneda-Stoikov reservation price & toxicity-adjusted optimal half-spread
    tau_years = config.tau_seconds / SECONDS_PER_YEAR
    q_norm = max(-1.0, min(1.0, inv_usd / max_inv))
    sigma_sq_tau = (sigma * sigma) * tau_years
    inv_skew_frac = q_norm * config.gamma * sigma_sq_tau
    inv_skew_bp = inv_skew_frac * BP_PER_UNIT
    reservation_px = book.microprice * (1.0 - inv_skew_frac)

    as_half_frac = (
        0.5 * config.gamma * sigma_sq_tau
        + (1.0 / config.gamma) * math.log(1.0 + config.gamma / config.k_arrival)
    )
    as_half_bp = as_half_frac * BP_PER_UNIT
    tox_widening_bp = config.kappa_vpin_bp * vpin_val + config.kappa_hawkes_bp * hawkes_val

    tick_bp = (eff_tick / book.mid_px) * BP_PER_UNIT
    fee_adjusted_floor_bp = max(tick_bp, config.base_min_half_spread_bp + profile.maker_fee_bp)
    opt_half_bp = min(
        config.max_half_spread_bp,
        max(fee_adjusted_floor_bp, as_half_bp + tox_widening_bp),
    )

    # 5. Adverse-Selection Cancel Shield (hard quote pull on toxic flow)
    vpin_breach = vpin_val >= config.vpin_cancel_threshold
    hawkes_breach = hawkes_val >= config.hawkes_cancel_threshold
    if vpin_breach or hawkes_breach:
        if vpin_breach and hawkes_breach:
            reason = "TOXIC_VPIN_AND_HAWKES"
        elif vpin_breach:
            reason = "TOXIC_VPIN"
        else:
            reason = "TOXIC_HAWKES"
        return _cancel_decision(
            cancel_reason=reason,
            venue_profile_id=profile.profile_id,
            best_bid=book.best_bid,
            best_ask=book.best_ask,
            mid_px=book.mid_px,
            microprice=book.microprice,
            imbalance=book.imbalance,
            spread_bp=book.spread_bp,
            reservation_price=reservation_px,
            inventory_skew_bp=inv_skew_bp,
            as_half_spread_bp=as_half_bp,
            toxicity_widening_bp=tox_widening_bp,
            optimal_half_spread_bp=opt_half_bp,
            tick_size=eff_tick,
            lot_size=eff_lot,
            vpin=vpin_val,
            hawkes_intensity=hawkes_val,
            inventory_usd=inv_usd,
            max_inventory_usd=max_inv,
        )

    # 6. Inventory Cap Gate: strictly reduce-only when |inventory_usd| >= max_inventory_usd
    allow_bid = True
    allow_ask = True
    bid_reduce_only = False
    ask_reduce_only = False
    bid_target_usd = q_size_usd
    ask_target_usd = q_size_usd
    mode = MODE_ACTIVE_TWO_SIDED
    reason = "NONE"

    if abs(inv_usd) >= max_inv:
        mode = MODE_REDUCE_ONLY_CAP
        if inv_usd > 0.0:
            allow_bid = False
            allow_ask = True
            ask_reduce_only = True
            ask_target_usd = min(q_size_usd, abs(inv_usd))
            reason = "INVENTORY_CAP_LONG"
        else:
            allow_bid = True
            allow_ask = False
            bid_reduce_only = True
            bid_target_usd = min(q_size_usd, abs(inv_usd))
            reason = "INVENTORY_CAP_SHORT"
    else:
        # Cap risk-increasing side to remaining inventory headroom so a fill never breaches cap
        if inv_usd > 0.0:
            bid_target_usd = min(q_size_usd, max(0.0, max_inv - inv_usd))
        elif inv_usd < 0.0:
            ask_target_usd = min(q_size_usd, max(0.0, max_inv - abs(inv_usd)))

        if vpin_val >= config.vpin_caution_threshold or hawkes_val >= config.hawkes_caution_threshold:
            mode = MODE_WIDENED_CAUTION
            reason = "ELEVATED_TOXICITY_WIDENED"

    # 7. Exact Decimal tick quantization + strict post-only non-crossing clamp
    raw_bid = reservation_px * (1.0 - opt_half_bp / BP_PER_UNIT)
    raw_ask = reservation_px * (1.0 + opt_half_bp / BP_PER_UNIT)

    q_bid_px: Optional[float] = None
    q_ask_px: Optional[float] = None
    try:
        if allow_bid:
            q_bid_px = quantize_post_only_price("bid", raw_bid, book.best_bid, book.best_ask, eff_tick)
        if allow_ask:
            q_ask_px = quantize_post_only_price("ask", raw_ask, book.best_bid, book.best_ask, eff_tick)
    except ValueError:
        return _cancel_decision(
            cancel_reason="TICK_NON_CROSSING_UNFEASIBLE",
            venue_profile_id=profile.profile_id,
            best_bid=book.best_bid,
            best_ask=book.best_ask,
            mid_px=book.mid_px,
            microprice=book.microprice,
            imbalance=book.imbalance,
            spread_bp=book.spread_bp,
            reservation_price=reservation_px,
            inventory_skew_bp=inv_skew_bp,
            as_half_spread_bp=as_half_bp,
            toxicity_widening_bp=tox_widening_bp,
            optimal_half_spread_bp=opt_half_bp,
            tick_size=eff_tick,
            lot_size=eff_lot,
            vpin=vpin_val,
            hawkes_intensity=hawkes_val,
            inventory_usd=inv_usd,
            max_inventory_usd=max_inv,
        )

    # Guarantee zero self-crossing when both sides active
    if q_bid_px is not None and q_ask_px is not None and q_bid_px >= q_ask_px:
        return _cancel_decision(
            cancel_reason="SELF_CROSS_GUARD",
            venue_profile_id=profile.profile_id,
            best_bid=book.best_bid,
            best_ask=book.best_ask,
            mid_px=book.mid_px,
            microprice=book.microprice,
            imbalance=book.imbalance,
            spread_bp=book.spread_bp,
            reservation_price=reservation_px,
            inventory_skew_bp=inv_skew_bp,
            as_half_spread_bp=as_half_bp,
            toxicity_widening_bp=tox_widening_bp,
            optimal_half_spread_bp=opt_half_bp,
            tick_size=eff_tick,
            lot_size=eff_lot,
            vpin=vpin_val,
            hawkes_intensity=hawkes_val,
            inventory_usd=inv_usd,
            max_inventory_usd=max_inv,
        )

    # 8. Exact Decimal lot quantization + $10 minimum notional enforcement
    bid_qty = 0.0
    bid_ntl = 0.0
    bid_active = False
    if allow_bid and q_bid_px is not None and bid_target_usd > 0.0:
        bid_qty = quantize_lot_size(bid_target_usd / q_bid_px, eff_lot)
        bid_ntl = bid_qty * q_bid_px
        is_full_reduce = bid_reduce_only and bid_target_usd >= abs(inv_usd) - 1e-6
        if bid_qty > 0.0 and (bid_ntl >= profile.min_order_usd or is_full_reduce):
            bid_active = True
        else:
            bid_qty = 0.0
            bid_ntl = 0.0
            q_bid_px = None

    ask_qty = 0.0
    ask_ntl = 0.0
    ask_active = False
    if allow_ask and q_ask_px is not None and ask_target_usd > 0.0:
        ask_qty = quantize_lot_size(ask_target_usd / q_ask_px, eff_lot)
        ask_ntl = ask_qty * q_ask_px
        is_full_reduce = ask_reduce_only and ask_target_usd >= abs(inv_usd) - 1e-6
        if ask_qty > 0.0 and (ask_ntl >= profile.min_order_usd or is_full_reduce):
            ask_active = True
        else:
            ask_qty = 0.0
            ask_ntl = 0.0
            q_ask_px = None

    if not bid_active and not ask_active:
        mode = MODE_CANCEL_TOXIC
        reason = "BELOW_MIN_NOTIONAL"

    return PostOnlyQuoteDecision(
        mode=mode,
        cancel_reason=reason,
        venue_profile_id=profile.profile_id,
        execution_mode=EXECUTION_MODE,
        live_order_capable=LIVE_ORDER_CAPABLE,
        bid_active=bid_active,
        ask_active=ask_active,
        bid_reduce_only=bool(bid_active and bid_reduce_only),
        ask_reduce_only=bool(ask_active and ask_reduce_only),
        quote_bid_px=q_bid_px,
        quote_ask_px=q_ask_px,
        bid_size_base=bid_qty,
        ask_size_base=ask_qty,
        bid_notional_usd=bid_ntl,
        ask_notional_usd=ask_ntl,
        best_bid=book.best_bid,
        best_ask=book.best_ask,
        mid_px=book.mid_px,
        microprice=book.microprice,
        imbalance=book.imbalance,
        spread_bp=book.spread_bp,
        reservation_price=reservation_px,
        inventory_skew_bp=inv_skew_bp,
        as_half_spread_bp=as_half_bp,
        toxicity_widening_bp=tox_widening_bp,
        optimal_half_spread_bp=opt_half_bp,
        tick_size=eff_tick,
        lot_size=eff_lot,
        vpin=vpin_val,
        hawkes_intensity=hawkes_val,
        inventory_usd=inv_usd,
        max_inventory_usd=max_inv,
    )


def compute_post_only_quote_series_causal(
    bars: Sequence[MakerBar],
    *,
    venue: Union[str, VenueMakerProfile] = "hyperliquid_vip",
    cfg: Optional[MakerQuoteConfig] = None,
    starting_capital_usd: float = DEFAULT_STARTING_CAPITAL_USD,
    live: bool = False,
) -> List[PostOnlyQuoteDecision]:
    """Generate a strictly causal sequence of post-only quotes across `bars` (zero lookahead).

    Causal realized volatility at bar `t` is computed exclusively from opening mid
    returns across bars `<= t` (never touching `close_mid_px` of bar `t` or any bar `> t`).
    """
    require_paper_shadow_mode(live=live)
    config = cfg or MakerQuoteConfig()
    profile = get_venue_maker_profile(venue)
    cap = _require_positive(starting_capital_usd, "starting_capital_usd")

    quote_size_usd = cap * config.quote_notional_frac
    max_inventory_usd = cap * config.max_inventory_frac

    decisions: List[PostOnlyQuoteDecision] = []
    open_mids: List[float] = []
    prev_event_ms: Optional[int] = None

    for bar in bars:
        # Causal opening mid volatility from bars <= t ONLY
        bar_open_mid: Optional[float] = None
        if bar.bids and bar.asks and _is_finite_number(bar.bids[0][0]) and _is_finite_number(bar.asks[0][0]):
            bb, ba = float(bar.bids[0][0]), float(bar.asks[0][0])
            if bb > 0.0 and ba > bb:
                bar_open_mid = 0.5 * (bb + ba)

        sigma = config.default_annual_vol
        if bar_open_mid is not None:
            open_mids.append(bar_open_mid)
            if len(open_mids) >= 3:
                w_mids = open_mids[-(config.vol_lookback_bars + 1) :]
                rets = [
                    math.log(w_mids[i] / w_mids[i - 1])
                    for i in range(1, len(w_mids))
                    if w_mids[i] > 0.0 and w_mids[i - 1] > 0.0
                ]
                if len(rets) >= 2:
                    bar_h = max(1e-6, bar.bar_hours) if _is_finite_number(bar.bar_hours) else 1.0
                    ppy = HOURS_PER_YEAR / bar_h
                    sd = statistics.stdev(rets)
                    sigma = max(0.10, min(4.0, sd * math.sqrt(ppy)))

        dec = compute_post_only_quotes_causal(
            bar.bids,
            bar.asks,
            inventory_usd=0.0,
            max_inventory_usd=max_inventory_usd,
            quote_size_usd=quote_size_usd,
            volatility=sigma,
            vpin=bar.vpin,
            hawkes_intensity=bar.hawkes_intensity,
            venue=profile,
            cfg=config,
            tick_size=bar.tick_size,
            lot_size=bar.lot_size,
            event_ms=bar.bar_open_ms,
            recv_ms=bar.arrival_ms,
            decision_ms=bar.arrival_ms,
            prev_event_ms=prev_event_ms,
            live=False,
        )
        decisions.append(dec)
        if isinstance(bar.bar_open_ms, int) and not isinstance(bar.bar_open_ms, bool) and bar.bar_open_ms >= 0:
            prev_event_ms = bar.bar_open_ms

    return decisions


# ---------------------------------------------------------------------------
# 6. Realistic FIFO Queue-Position Fill Simulator
# ---------------------------------------------------------------------------


def simulate_queue_fill_step(
    quote: PostOnlyQuoteDecision,
    *,
    agg_buy_vol_usd: float,
    agg_sell_vol_usd: float,
    bid_queue_ahead_usd: float,
    ask_queue_ahead_usd: float,
    post_fill_mid_px: float,
    intrabar_high_px: Optional[float] = None,
    intrabar_low_px: Optional[float] = None,
    venue: Union[str, VenueMakerProfile] = "hyperliquid_vip",
    cfg: Optional[MakerQuoteConfig] = None,
    latency_ms: Optional[float] = None,
    cost_mult: float = 1.0,
    toxicity_mult: float = 1.0,
    cancel_send_ms: Optional[int] = None,
    trade_arrival_ms: Optional[int] = None,
    live: bool = False,
) -> QueueFillStepResult:
    """Simulate realistic FIFO queue-position fills and exact fill-to-close MTM.

    Never fills at mid and never grants fantasy 100% passive fills:
      - Passive fills occur strictly at `quote.quote_bid_px` / `quote.quote_ask_px`.
      - Strict price-reach qualification BEFORE FIFO queue depletion:
          * Resting BUY/bid at `quote_px` can ONLY fill if `intrabar_low_px` is
            explicitly supplied AND `intrabar_low_px <= quote_px` (omitting
            `intrabar_low_px` or `intrabar_low_px > quote_px` fails closed with
            price-qualified flow strictly `0.0`).
          * Resting SELL/ask at `quote_px` can ONLY fill if `intrabar_high_px` is
            explicitly supplied AND `intrabar_high_px >= quote_px` (omitting
            `intrabar_high_px` or `intrabar_high_px < quote_px` fails closed with
            price-qualified flow strictly `0.0`).
          * When the traded range partially overlaps or crosses `quote_px`, price-qualified
            aggressive flow is conservatively bounded by the tick-inclusive fraction of
            the traded price range reaching at or through `quote_px` rather than assuming
            100% of aggregate bar volume traded at the resting quote.
      - FIFO queue depletion requires price-qualified aggressive market flow
        (`agg_sell_vol_usd` / `agg_buy_vol_usd`) to clear effective queue ahead
        (`q_ahead_eff`, which grows with distance behind touch).
      - Pre-fill cancellation is driven strictly by causal pre-bar toxicity
        observations (`vpin`, `hawkes_intensity`) and cancel-ack latency BEFORE
        trade arrival — NEVER inspecting `post_fill_mid_px` (`close_mid`) or
        completed-bar adverse move direction to cancel fills retroactively.
        Earlier passive fills occurring at or before cancel ack stand in full.
      - Every newly filled unit books exact signed mark-to-market from execution
        price to bar close: `signed_fill_qty * (post_fill_mid_px - fill_px)`
        (zero double-counting with pre-fill spread capture) plus explicit venue
        maker fee/rebate, residual sub-bar conditional pickoff, and infra friction.
    """
    require_paper_shadow_mode(live=live)
    config = cfg or MakerQuoteConfig()
    profile = get_venue_maker_profile(venue)

    agg_buy = _require_non_negative(agg_buy_vol_usd, "agg_buy_vol_usd")
    agg_sell = _require_non_negative(agg_sell_vol_usd, "agg_sell_vol_usd")
    q_bid_ahead = _require_non_negative(bid_queue_ahead_usd, "bid_queue_ahead_usd")
    q_ask_ahead = _require_non_negative(ask_queue_ahead_usd, "ask_queue_ahead_usd")
    next_mid = _require_positive(post_fill_mid_px, "post_fill_mid_px")
    c_mult = _require_positive(cost_mult, "cost_mult")
    t_mult = _require_positive(toxicity_mult, "toxicity_mult")
    lat_ms = profile.typical_latency_ms if latency_ms is None else _require_non_negative(latency_ms, "latency_ms")

    hi_px: Optional[float] = None
    lo_px: Optional[float] = None
    if intrabar_high_px is not None:
        hi_px = _require_positive(intrabar_high_px, "intrabar_high_px")
    if intrabar_low_px is not None:
        lo_px = _require_positive(intrabar_low_px, "intrabar_low_px")
    if hi_px is not None and lo_px is not None and hi_px < lo_px:
        raise ValueError(f"intrabar_high_px ({hi_px}) must be >= intrabar_low_px ({lo_px})")
    if cancel_send_ms is not None:
        if isinstance(cancel_send_ms, bool) or not isinstance(cancel_send_ms, int) or cancel_send_ms < 0:
            raise ValueError(f"cancel_send_ms must be non-negative int, got {cancel_send_ms!r}")
    if trade_arrival_ms is not None:
        if isinstance(trade_arrival_ms, bool) or not isinstance(trade_arrival_ms, int) or trade_arrival_ms < 0:
            raise ValueError(f"trade_arrival_ms must be non-negative int, got {trade_arrival_ms!r}")

    # Strictly causal pre-bar cancel-before-sweep probability (depends ONLY on pre-bar
    # vpin, hawkes_intensity, and latency_ms — NEVER on post_fill_mid_px / close_mid!).
    # Kept invariant to stress `toxicity_mult` so `toxicity_mult` stresses adverse-selection
    # severity monotonically on an identical fill tape.
    max_tox = max(quote.vpin, quote.hawkes_intensity)
    tox_cancel_factor = max(0.05, min(0.95, 1.0 - 0.35 * max_tox))
    cancel_win_prob = math.exp(-lat_ms / config.tau_sweep_ms) * tox_cancel_factor
    cancel_win_prob = max(0.0, min(0.95, cancel_win_prob))

    if quote.mode == MODE_CANCEL_TOXIC or (not quote.bid_active and not quote.ask_active):
        return QueueFillStepResult(
            bid_filled=False,
            ask_filled=False,
            bid_fill_px=None,
            ask_fill_px=None,
            bid_fill_qty=0.0,
            ask_fill_qty=0.0,
            bid_fill_usd=0.0,
            ask_fill_usd=0.0,
            bid_fill_prob=0.0,
            ask_fill_prob=0.0,
            bid_eff_queue_ahead_usd=q_bid_ahead,
            ask_eff_queue_ahead_usd=q_ask_ahead,
            cancel_before_sweep_prob=cancel_win_prob,
            total_fill_usd=0.0,
            spread_capture_usd=0.0,
            maker_rebate_usd=0.0,
            adverse_selection_usd=0.0,
            infra_friction_usd=0.0,
            net_fill_edge_usd=0.0,
            spread_capture_bp=0.0,
            maker_rebate_bp=0.0,
            adverse_selection_markout_bp=0.0,
            infra_friction_bp=0.0,
            net_edge_bp=0.0,
            taker_counterfactual_fee_usd=0.0,
            rejected_min_notional=0,
            bid_fill_mtm_usd=0.0,
            ask_fill_mtm_usd=0.0,
            new_fill_mtm_usd=0.0,
            cond_pickoff_usd=0.0,
        )

    # Effective maker rebate / fee under cost_mult stress:
    # - Positive maker_fee_bp (fee paid) scales UP linearly with cost_mult.
    # - Negative maker_fee_bp (rebate earned) erodes inversely with cost_mult.
    if profile.maker_fee_bp >= 0.0:
        eff_rebate_bp = -(profile.maker_fee_bp * c_mult)
    else:
        eff_rebate_bp = (-profile.maker_fee_bp) / c_mult

    # Operational/requote/infrastructure friction strictly scales with cost_mult
    infra_bp = config.base_infra_friction_bp * c_mult

    # Residual sub-bar conditional Glosten-Milgrom pickoff cost per filled side
    # (strictly causal pre-bar toxicity & latency; never double-counts price MTM)
    latency_penalty = 1.0 + 0.22 * (lat_ms / 50.0)
    cond_pickoff_bp = (
        t_mult
        * (
            config.as_base_bp
            + config.as_vpin_bp * quote.vpin
            + config.as_hawkes_bp * quote.hawkes_intensity
        )
        * latency_penalty
    )

    observable_elevated = (
        quote.vpin >= config.vpin_caution_threshold
        or quote.hawkes_intensity >= config.hawkes_caution_threshold
    )

    def _simulate_side(
        *,
        is_bid: bool,
        active: bool,
        reduce_only: bool,
        quote_px: Optional[float],
        order_notional: float,
        touch_px: float,
        queue_ahead: float,
        agg_vol: float,
    ) -> Tuple[bool, Optional[float], float, float, float, float, float, float, float, float, int, float, float]:
        if not active or quote_px is None or order_notional <= 0.0:
            return (False, None, 0.0, 0.0, 0.0, queue_ahead, 0.0, 0.0, 0.0, 0.0, 0, 0.0, 0.0)

        if is_bid:
            distance_behind_bp = ((touch_px - quote_px) / max(quote.mid_px, _EPS)) * BP_PER_UNIT
        else:
            distance_behind_bp = ((quote_px - touch_px) / max(quote.mid_px, _EPS)) * BP_PER_UNIT

        if distance_behind_bp < -1e-9:
            # Price improvement inside spread: ahead of L1, only fast latency front-runners ahead
            eff_q_ahead = queue_ahead * min(0.35, 0.15 * (lat_ms / 50.0))
        else:
            # Tick-size-invariant depth behind touch: cumulative queue grows with bp behind BBO
            eff_q_ahead = queue_ahead * (1.0 + 0.45 * max(0.0, distance_behind_bp))

        # Strict price-reach qualification BEFORE FIFO queue depletion (Finding H3):
        # Resting bid can ONLY fill when trade_low is explicitly supplied and
        # trade_low <= quote_px; resting ask can ONLY fill when trade_high is
        # explicitly supplied and trade_high >= quote_px. Omitting trade-range
        # evidence (`intrabar_low_px=None` for bid, `intrabar_high_px=None` for ask)
        # MUST fail closed (`price_qual_frac = 0.0`, strictly $0.00 FIFO fill).
        tick_span = max(float(quote.tick_size), _EPS)
        if is_bid:
            if lo_px is not None:
                if lo_px > quote_px:
                    price_qual_frac = 0.0
                else:
                    ref_hi = hi_px if hi_px is not None else max(quote.best_ask, quote.mid_px, quote_px)
                    if ref_hi <= quote_px:
                        price_qual_frac = 1.0
                    else:
                        overlap_span = max(0.0, quote_px - lo_px) + tick_span
                        total_span = max(0.0, ref_hi - lo_px) + tick_span
                        price_qual_frac = min(1.0, overlap_span / max(total_span, _EPS))
            else:
                price_qual_frac = 0.0
        else:
            if hi_px is not None:
                if hi_px < quote_px:
                    price_qual_frac = 0.0
                else:
                    ref_lo = lo_px if lo_px is not None else min(quote.best_bid, quote.mid_px, quote_px)
                    if ref_lo >= quote_px:
                        price_qual_frac = 1.0
                    else:
                        overlap_span = max(0.0, hi_px - quote_px) + tick_span
                        total_span = max(0.0, hi_px - ref_lo) + tick_span
                        price_qual_frac = min(1.0, overlap_span / max(total_span, _EPS))
            else:
                price_qual_frac = 0.0

        qualified_agg_vol = agg_vol * price_qual_frac

        # FIFO queue-depletion fill probability (STRICTLY no fantasy 100% passive fills
        # and ZERO dependency on post_fill_mid_px / close_mid!).
        if qualified_agg_vol <= 0.0:
            raw_fill_frac = 0.0
        else:
            excess_vol = max(0.0, qualified_agg_vol - eff_q_ahead)
            fifo_frac = excess_vol / max(order_notional, _EPS)
            if fifo_frac > 0.0:
                raw_fill_frac = min(1.0, fifo_frac)
            elif eff_q_ahead > _EPS and (qualified_agg_vol / eff_q_ahead) >= config.queue_churn_threshold_ratio:
                # Bounded queue-cancellation churn fraction ONLY once qualified flow clears >= 55% of queue ahead
                churn_progress = (
                    (qualified_agg_vol / eff_q_ahead) - config.queue_churn_threshold_ratio
                ) / max(1e-6, 1.0 - config.queue_churn_threshold_ratio)
                raw_fill_frac = min(0.25, config.queue_churn_max_frac * (churn_progress ** 2))
            else:
                raw_fill_frac = 0.0

        # Strictly causal pre-fill cancellation from pre-bar toxicity & cancel-ack race ONLY.
        # NEVER inspects `post_fill_mid_px` (`close_mid`) or completed-bar adverse direction!
        if config.cancel_before_sweep_enabled and observable_elevated and raw_fill_frac > 0.0:
            if cancel_send_ms is not None and trade_arrival_ms is not None:
                cancel_ack_ms = float(cancel_send_ms) + lat_ms
                if cancel_ack_ms < float(trade_arrival_ms):
                    # Cancel ack arrived strictly BEFORE trade arrival -> order cancelled cleanly
                    eff_fill_frac = 0.0
                else:
                    # Passive fill arrived BEFORE (or at) cancel ack -> earlier fill MUST stand!
                    eff_fill_frac = raw_fill_frac
            else:
                # Bar-level pre-bar toxicity throttle (symmetric, completely independent of close_mid)
                eff_fill_frac = raw_fill_frac * (1.0 - 0.55 * cancel_win_prob)
        else:
            eff_fill_frac = raw_fill_frac

        eff_fill_frac = max(0.0, min(1.0, eff_fill_frac))
        target_fill_usd = order_notional * eff_fill_frac
        qty = quantize_lot_size(target_fill_usd / quote_px, quote.lot_size)
        fill_usd = qty * quote_px

        if fill_usd <= 0.0:
            return (False, None, 0.0, 0.0, eff_fill_frac, eff_q_ahead, 0.0, 0.0, 0.0, 0.0, 0, 0.0, 0.0)

        if fill_usd < profile.min_order_usd and not reduce_only:
            return (False, None, 0.0, 0.0, eff_fill_frac, eff_q_ahead, 0.0, 0.0, 0.0, 0.0, 1, 0.0, 0.0)

        # Exact signed mark-to-market on newly filled inventory: signed_qty * (close_mid - fill_px).
        # Algebraic decomposition (ZERO double-counting with pre-fill spread):
        #   fill_mtm_usd == spread_usd - realized_drift_cost_usd
        # where:
        #   bid: spread_usd = qty * (mid_open - fill_px), realized_drift_cost = qty * (mid_open - close_mid)
        #   ask: spread_usd = qty * (fill_px - mid_open), realized_drift_cost = qty * (close_mid - mid_open)
        if is_bid:
            fill_mtm_usd = qty * (next_mid - quote_px)
            spread_usd = qty * (quote.mid_px - quote_px)
            realized_drift_cost_usd = qty * (quote.mid_px - next_mid)
        else:
            fill_mtm_usd = (-qty) * (next_mid - quote_px)
            spread_usd = qty * (quote_px - quote.mid_px)
            realized_drift_cost_usd = qty * (next_mid - quote.mid_px)

        cond_pickoff_usd = fill_usd * (cond_pickoff_bp / BP_PER_UNIT)
        as_usd = realized_drift_cost_usd + cond_pickoff_usd
        rebate_usd = fill_usd * (eff_rebate_bp / BP_PER_UNIT)
        inf_usd = fill_usd * (infra_bp / BP_PER_UNIT)

        return (
            True,
            quote_px,
            qty,
            fill_usd,
            eff_fill_frac,
            eff_q_ahead,
            spread_usd,
            rebate_usd,
            as_usd,
            inf_usd,
            0,
            fill_mtm_usd,
            cond_pickoff_usd,
        )

    bid_res = _simulate_side(
        is_bid=True,
        active=quote.bid_active,
        reduce_only=quote.bid_reduce_only,
        quote_px=quote.quote_bid_px,
        order_notional=quote.bid_notional_usd,
        touch_px=quote.best_bid,
        queue_ahead=q_bid_ahead,
        agg_vol=agg_sell,
    )
    ask_res = _simulate_side(
        is_bid=False,
        active=quote.ask_active,
        reduce_only=quote.ask_reduce_only,
        quote_px=quote.quote_ask_px,
        order_notional=quote.ask_notional_usd,
        touch_px=quote.best_ask,
        queue_ahead=q_ask_ahead,
        agg_vol=agg_buy,
    )

    total_fill_usd = bid_res[3] + ask_res[3]
    spread_usd = bid_res[6] + ask_res[6]
    rebate_usd = bid_res[7] + ask_res[7]
    as_usd = bid_res[8] + ask_res[8]
    inf_usd = bid_res[9] + ask_res[9]
    rejected_min = bid_res[10] + ask_res[10]
    bid_fill_mtm_usd = bid_res[11]
    ask_fill_mtm_usd = ask_res[11]
    new_fill_mtm_usd = bid_fill_mtm_usd + ask_fill_mtm_usd
    cond_pickoff_usd = bid_res[12] + ask_res[12]
    # Exact fill edge: signed fill-to-close MTM + venue rebate/fee - sub-bar pickoff - infra friction
    # (algebraically identical to spread_usd + rebate_usd - as_usd - inf_usd; zero double-counting!)
    net_edge_usd = new_fill_mtm_usd + rebate_usd - cond_pickoff_usd - inf_usd

    if total_fill_usd > _EPS:
        sc_bp = (spread_usd / total_fill_usd) * BP_PER_UNIT
        rb_bp = (rebate_usd / total_fill_usd) * BP_PER_UNIT
        as_bp_tot = (as_usd / total_fill_usd) * BP_PER_UNIT
        inf_bp_tot = (inf_usd / total_fill_usd) * BP_PER_UNIT
        net_bp = (net_edge_usd / total_fill_usd) * BP_PER_UNIT
    else:
        sc_bp = 0.0
        rb_bp = 0.0
        as_bp_tot = 0.0
        inf_bp_tot = 0.0
        net_bp = 0.0

    taker_cf_fee_usd = total_fill_usd * ((profile.taker_fee_bp * c_mult) / BP_PER_UNIT)

    return QueueFillStepResult(
        bid_filled=bid_res[0],
        ask_filled=ask_res[0],
        bid_fill_px=bid_res[1],
        ask_fill_px=ask_res[1],
        bid_fill_qty=bid_res[2],
        ask_fill_qty=ask_res[2],
        bid_fill_usd=bid_res[3],
        ask_fill_usd=ask_res[3],
        bid_fill_prob=bid_res[4],
        ask_fill_prob=ask_res[4],
        bid_eff_queue_ahead_usd=bid_res[5],
        ask_eff_queue_ahead_usd=ask_res[5],
        cancel_before_sweep_prob=cancel_win_prob,
        total_fill_usd=total_fill_usd,
        spread_capture_usd=spread_usd,
        maker_rebate_usd=rebate_usd,
        adverse_selection_usd=as_usd,
        infra_friction_usd=inf_usd,
        net_fill_edge_usd=net_edge_usd,
        spread_capture_bp=sc_bp,
        maker_rebate_bp=rb_bp,
        adverse_selection_markout_bp=as_bp_tot,
        infra_friction_bp=inf_bp_tot,
        net_edge_bp=net_bp,
        taker_counterfactual_fee_usd=taker_cf_fee_usd,
        rejected_min_notional=rejected_min,
        bid_fill_mtm_usd=bid_fill_mtm_usd,
        ask_fill_mtm_usd=ask_fill_mtm_usd,
        new_fill_mtm_usd=new_fill_mtm_usd,
        cond_pickoff_usd=cond_pickoff_usd,
    )


# ---------------------------------------------------------------------------
# 7. Deterministic Synthetic Bar & 7-Crisis Tape Generators (Pure Stdlib LCG)
# ---------------------------------------------------------------------------


class _DeterministicPRNG:
    """Pure-stdlib deterministic LCG + Box-Muller generator (reproducible across Python versions)."""

    def __init__(self, seed: int) -> None:
        self._state = (int(seed) & 0xFFFFFFFF) or 1

    def uniform(self, low: float = 0.0, high: float = 1.0) -> float:
        self._state = (self._state * 1664525 + 1013904223) & 0xFFFFFFFF
        u = (self._state + 0.5) / 4294967296.0
        return low + (high - low) * u

    def gauss(self, mu: float = 0.0, sigma: float = 1.0) -> float:
        u1 = max(1e-12, self.uniform(0.0, 1.0))
        u2 = self.uniform(0.0, 1.0)
        z = math.sqrt(-2.0 * math.log(u1)) * math.cos(2.0 * math.pi * u2)
        return mu + sigma * z


def _make_l2_book(
    mid_px: float,
    spread_bp: float,
    tick_size: float,
    bid_l1_usd: float,
    ask_l1_usd: float,
    levels: int = 5,
) -> Tuple[Tuple[Tuple[float, float], ...], Tuple[Tuple[float, float], ...]]:
    half_px = max(tick_size, 0.5 * mid_px * (spread_bp / BP_PER_UNIT))
    t_dec = _to_decimal(tick_size, "tick_size")
    bb_raw = _to_decimal(max(tick_size, mid_px - half_px), "bb")
    ba_raw = _to_decimal(mid_px + half_px, "ba")
    bb_dec = (bb_raw / t_dec).to_integral_value(rounding=ROUND_FLOOR) * t_dec
    ba_dec = (ba_raw / t_dec).to_integral_value(rounding=ROUND_CEILING) * t_dec
    if bb_dec >= ba_dec:
        ba_dec = bb_dec + t_dec
    if bb_dec <= 0:
        bb_dec = t_dec
        ba_dec = t_dec * 2

    bids: List[Tuple[float, float]] = []
    asks: List[Tuple[float, float]] = []
    for lvl in range(levels):
        bp = float(bb_dec - lvl * t_dec)
        ap = float(ba_dec + lvl * t_dec)
        if bp <= 0.0:
            break
        depth_mult = 1.0 + 0.35 * lvl
        bids.append((bp, max(0.01, round((bid_l1_usd * depth_mult) / bp, 4))))
        asks.append((ap, max(0.01, round((ask_l1_usd * depth_mult) / ap, 4))))
    return tuple(bids), tuple(asks)


def make_synthetic_maker_bars(
    n_bars: int = 720,
    *,
    seed: int = 20261122,
    initial_mid_px: float = 3_000.0,
    bar_duration_ms: int = 3_600_000,
    symbol: str = "ETH-PERP",
    tick_size: float = 0.01,
    lot_size: float = 0.001,
) -> List[MakerBar]:
    """Generate realistic multi-regime deterministic hourly L2 & aggressive flow bars.

    Regimes mixed cleanly across time:
      - ~76% Calm balanced two-sided order flow (spread 5.5-8.5 bp, VPIN 0.14-0.36,
        Hawkes 0.08-0.28, balanced aggressive volume around L1 queue depth).
      - ~15% Elevated volatility / asymmetric flow (spread 8-14 bp, VPIN 0.45-0.67,
        Hawkes 0.42-0.64, directional drift).
      - ~9% Toxic informed sweeps / liquidation bursts (VPIN 0.74-0.93, Hawkes
        0.72-0.95, 1.5%-4.5% directional jumps where the Cancel Shield MUST pull).
    """
    if n_bars < 12:
        raise ValueError(f"n_bars must be >= 12, got {n_bars}")

    rng = _DeterministicPRNG(seed)
    base_ts = 1_760_000_000_000
    mid = _require_positive(initial_mid_px, "initial_mid_px")
    bars: List[MakerBar] = []

    for idx in range(n_bars):
        # Symmetric regime cycling with balanced down & up liquidation bursts
        cycle = idx % 64
        in_toxic_down = cycle in (29, 30)
        in_toxic_up = cycle in (59, 60)
        in_elevated = cycle in (14, 15, 28, 31, 44, 45, 58, 61)

        if in_toxic_down:
            spread_bp = rng.uniform(16.0, 32.0)
            vpin = rng.uniform(0.75, 0.93)
            hawkes = rng.uniform(0.73, 0.95)
            bid_l1_usd = rng.uniform(35_000.0, 65_000.0)
            ask_l1_usd = rng.uniform(140_000.0, 230_000.0)
            agg_sell = rng.uniform(440_000.0, 960_000.0)
            agg_buy = rng.uniform(50_000.0, 150_000.0)
            ret = -rng.uniform(0.012, 0.032)
            funding = -rng.uniform(0.00004, 0.00018)
            wick_mean = 0.0020
        elif in_toxic_up:
            spread_bp = rng.uniform(16.0, 32.0)
            vpin = rng.uniform(0.75, 0.93)
            hawkes = rng.uniform(0.73, 0.95)
            bid_l1_usd = rng.uniform(140_000.0, 230_000.0)
            ask_l1_usd = rng.uniform(35_000.0, 65_000.0)
            agg_buy = rng.uniform(440_000.0, 960_000.0)
            agg_sell = rng.uniform(50_000.0, 150_000.0)
            ret = rng.uniform(0.012, 0.032)
            funding = rng.uniform(0.00004, 0.00018)
            wick_mean = 0.0020
        elif in_elevated:
            spread_bp = rng.uniform(9.0, 14.5)
            vpin = rng.uniform(0.46, 0.66)
            hawkes = rng.uniform(0.43, 0.64)
            bid_l1_usd = rng.uniform(75_000.0, 125_000.0)
            ask_l1_usd = rng.uniform(75_000.0, 125_000.0)
            ret = rng.gauss(0.0, 0.0022)
            flow_base = rng.uniform(171_000.0, 323_000.0)
            imb_tilt = max(-0.18, min(0.18, ret * 8.0))
            agg_buy = max(40_000.0, flow_base * (1.0 + imb_tilt) * rng.uniform(0.85, 1.15))
            agg_sell = max(40_000.0, flow_base * (1.0 - imb_tilt) * rng.uniform(0.85, 1.15))
            funding = rng.uniform(-0.00003, 0.00008)
            wick_mean = 0.0028
        else:
            # Calm balanced two-sided order flow (zero artificial mean-reversion alpha!)
            spread_bp = rng.uniform(6.8, 10.2)
            vpin = rng.uniform(0.14, 0.34)
            hawkes = rng.uniform(0.08, 0.28)
            bid_l1_usd = rng.uniform(95_000.0, 155_000.0)
            ask_l1_usd = rng.uniform(95_000.0, 155_000.0)
            ret = rng.gauss(0.0, 0.00135)
            # Realistic two-sided order-flow volume relative to L1 queue under honest
            # price-reach range qualification & full fill-to-close MTM adverse selection
            flow_base = rng.uniform(180_000.0, 340_000.0)
            imb_tilt = max(-0.12, min(0.12, ret * 5.0))
            agg_buy = max(40_000.0, flow_base * (1.0 + imb_tilt) * rng.uniform(0.85, 1.15))
            agg_sell = max(40_000.0, flow_base * (1.0 - imb_tilt) * rng.uniform(0.85, 1.15))
            funding = rng.uniform(0.000008, 0.000035)
            wick_mean = 0.0028

        bids, asks = _make_l2_book(mid, spread_bp, tick_size, bid_l1_usd, ask_l1_usd, levels=5)
        open_mid = 0.5 * (bids[0][0] + asks[0][0])
        close_mid = max(tick_size * 20.0, round(open_mid * (1.0 + ret), 4))
        wick_up = abs(rng.gauss(wick_mean, wick_mean * 0.35))
        wick_dn = abs(rng.gauss(wick_mean, wick_mean * 0.35))
        hi = round(max(open_mid, close_mid) * (1.0 + wick_up), 4)
        lo = round(max(tick_size * 10.0, min(open_mid, close_mid) * (1.0 - wick_dn)), 4)

        # Queue ahead is a realistic fraction (40%-72%) of resting L1 touch depth
        bid_q_ahead = round(bid_l1_usd * rng.uniform(0.40, 0.72), 2)
        ask_q_ahead = round(ask_l1_usd * rng.uniform(0.40, 0.72), 2)

        open_ms = base_ts + idx * bar_duration_ms
        arrival_ms = open_ms + 40

        bars.append(
            MakerBar(
                bar_open_ms=open_ms,
                bar_duration_ms=bar_duration_ms,
                arrival_ms=arrival_ms,
                bids=bids,
                asks=asks,
                vpin=round(vpin, 4),
                hawkes_intensity=round(hawkes, 4),
                bid_queue_ahead_usd=bid_q_ahead,
                ask_queue_ahead_usd=ask_q_ahead,
                agg_buy_vol_usd=round(agg_buy, 2),
                agg_sell_vol_usd=round(agg_sell, 2),
                close_mid_px=close_mid,
                high_px=hi,
                low_px=lo,
                funding_rate_interval=round(funding, 8),
                symbol=symbol,
                tick_size=tick_size,
                lot_size=lot_size,
            )
        )
        mid = close_mid

    return bars


_CRISIS_SPECS: Dict[str, Dict[str, Any]] = {
    "2020-03": {
        "name": "Black Thursday Crash (2020-03)",
        "shock_ret": -0.45,
        "peak_vpin": 0.93,
        "peak_hawkes": 0.96,
        "peak_spread_bp": 180.0,
        "shock_bars": 12,
        "aftershock_vol": 0.018,
    },
    "2021-05": {
        "name": "May 2021 Liquidation Crash (2021-05)",
        "shock_ret": -0.32,
        "peak_vpin": 0.89,
        "peak_hawkes": 0.92,
        "peak_spread_bp": 125.0,
        "shock_bars": 10,
        "aftershock_vol": 0.015,
    },
    "2022-05": {
        "name": "LUNA/UST Contagion (2022-05)",
        "shock_ret": -0.38,
        "peak_vpin": 0.87,
        "peak_hawkes": 0.90,
        "peak_spread_bp": 140.0,
        "shock_bars": 14,
        "aftershock_vol": 0.014,
    },
    "2022-11": {
        "name": "FTX Venue Insolvency Shock (2022-11)",
        "shock_ret": -0.28,
        "peak_vpin": 0.91,
        "peak_hawkes": 0.94,
        "peak_spread_bp": 165.0,
        "shock_bars": 10,
        "aftershock_vol": 0.013,
    },
    "2023-03": {
        "name": "USDC/SVB Depeg Shock (2023-03)",
        "shock_ret": -0.14,
        "peak_vpin": 0.81,
        "peak_hawkes": 0.83,
        "peak_spread_bp": 88.0,
        "shock_bars": 8,
        "aftershock_vol": 0.009,
    },
    "2024-08": {
        "name": "Yen Carry Unwind Cascade (2024-08)",
        "shock_ret": -0.22,
        "peak_vpin": 0.85,
        "peak_hawkes": 0.88,
        "peak_spread_bp": 100.0,
        "shock_bars": 9,
        "aftershock_vol": 0.011,
    },
    "2025-10": {
        "name": "Perp ADL Liquidation Cascade (2025-10)",
        "shock_ret": -0.30,
        "peak_vpin": 0.92,
        "peak_hawkes": 0.95,
        "peak_spread_bp": 155.0,
        "shock_bars": 11,
        "aftershock_vol": 0.014,
    },
}


def make_crisis_maker_bars(
    crisis_id: str,
    *,
    n_bars: int = 96,
    seed: int = 20261122,
    initial_mid_px: float = 3_000.0,
) -> List[MakerBar]:
    """Generate a deterministic crisis microstructure tape for one of the 7 canonical crypto crises."""
    if crisis_id not in _CRISIS_SPECS:
        valid = ", ".join(CANONICAL_SEVEN_CRISES)
        raise ValueError(f"unknown crisis_id {crisis_id!r}; expected one of: {valid}")
    if n_bars < 36:
        raise ValueError("n_bars must be >= 36 for crisis simulation")

    spec = _CRISIS_SPECS[crisis_id]
    rng = _DeterministicPRNG(seed + sum(ord(c) for c in crisis_id) * 97)
    base_ts = 1_760_000_000_000
    hour_ms = 3_600_000
    mid = initial_mid_px
    tick_size = 0.01
    lot_size = 0.001

    shock_start = 24
    shock_len = int(spec["shock_bars"])
    shock_end = shock_start + shock_len
    per_bar_crash = (1.0 + float(spec["shock_ret"])) ** (1.0 / shock_len) - 1.0

    bars: List[MakerBar] = []
    for idx in range(n_bars):
        if idx < shock_start:
            # Calm pre-crisis baseline
            spread_bp = rng.uniform(6.0, 8.5)
            vpin = rng.uniform(0.16, 0.34)
            hawkes = rng.uniform(0.10, 0.28)
            bid_l1 = rng.uniform(95_000.0, 140_000.0)
            ask_l1 = rng.uniform(95_000.0, 140_000.0)
            agg_buy = rng.uniform(130_000.0, 240_000.0)
            agg_sell = rng.uniform(130_000.0, 240_000.0)
            ret = rng.gauss(0.0, 0.0025)
            funding = 0.00002
        elif shock_start <= idx < shock_end:
            # Severe liquidation waterfall: high VPIN/Hawkes, thin bids, heavy forced sells
            intensity = 1.0 - 0.15 * abs((idx - shock_start) - 0.4 * shock_len) / max(1.0, shock_len)
            spread_bp = float(spec["peak_spread_bp"]) * rng.uniform(0.65, 1.05) * intensity
            vpin = min(0.98, float(spec["peak_vpin"]) * rng.uniform(0.90, 1.02))
            hawkes = min(0.99, float(spec["peak_hawkes"]) * rng.uniform(0.90, 1.02))
            bid_l1 = rng.uniform(18_000.0, 42_000.0)
            ask_l1 = rng.uniform(180_000.0, 320_000.0)
            agg_sell = rng.uniform(420_000.0, 950_000.0)
            agg_buy = rng.uniform(15_000.0, 55_000.0)
            ret = per_bar_crash * rng.uniform(0.75, 1.30)
            funding = -rng.uniform(0.0002, 0.0008)
        elif shock_end <= idx < shock_end + 12:
            # Post-crash volatile aftershock
            spread_bp = rng.uniform(18.0, 42.0)
            vpin = rng.uniform(0.55, 0.78)
            hawkes = rng.uniform(0.50, 0.75)
            bid_l1 = rng.uniform(55_000.0, 95_000.0)
            ask_l1 = rng.uniform(75_000.0, 130_000.0)
            agg_buy = rng.uniform(110_000.0, 250_000.0)
            agg_sell = rng.uniform(120_000.0, 260_000.0)
            ret = rng.gauss(0.002, float(spec["aftershock_vol"]))
            funding = -0.00005
        else:
            # Post-crisis normalization
            spread_bp = rng.uniform(7.0, 11.0)
            vpin = rng.uniform(0.20, 0.40)
            hawkes = rng.uniform(0.14, 0.34)
            bid_l1 = rng.uniform(85_000.0, 130_000.0)
            ask_l1 = rng.uniform(85_000.0, 130_000.0)
            agg_buy = rng.uniform(130_000.0, 230_000.0)
            agg_sell = rng.uniform(130_000.0, 230_000.0)
            ret = rng.gauss(0.0005, 0.004)
            funding = 0.0000125

        bids, asks = _make_l2_book(mid, spread_bp, tick_size, bid_l1, ask_l1, levels=5)
        open_mid = 0.5 * (bids[0][0] + asks[0][0])
        close_mid = max(tick_size * 20.0, round(open_mid * (1.0 + ret), 4))
        hi = round(max(open_mid, close_mid) * (1.0 + abs(rng.gauss(0.002, 0.001))), 4)
        lo = round(max(tick_size * 10.0, min(open_mid, close_mid) * (1.0 - abs(rng.gauss(0.002, 0.001)))), 4)

        open_ms = base_ts + idx * hour_ms
        bars.append(
            MakerBar(
                bar_open_ms=open_ms,
                bar_duration_ms=hour_ms,
                arrival_ms=open_ms + 40,
                bids=bids,
                asks=asks,
                vpin=round(vpin, 4),
                hawkes_intensity=round(hawkes, 4),
                bid_queue_ahead_usd=round(bid_l1 * 0.55, 2),
                ask_queue_ahead_usd=round(ask_l1 * 0.55, 2),
                agg_buy_vol_usd=round(agg_buy, 2),
                agg_sell_vol_usd=round(agg_sell, 2),
                close_mid_px=close_mid,
                high_px=hi,
                low_px=lo,
                funding_rate_interval=round(funding, 8),
                symbol=f"CRISIS-{crisis_id}",
                tick_size=tick_size,
                lot_size=lot_size,
            )
        )
        mid = close_mid

    return bars


# ---------------------------------------------------------------------------
# 8. Deterministic Backtest, Stress Matrix, Capacity, 7-Crisis & Summary
# ---------------------------------------------------------------------------


def run_maker_rebate_backtest(
    bars: Sequence[MakerBar],
    *,
    venue: Union[str, VenueMakerProfile] = "hyperliquid_vip",
    cfg: Optional[MakerQuoteConfig] = None,
    starting_capital_usd: float = DEFAULT_STARTING_CAPITAL_USD,
    cost_mult: float = 1.0,
    toxicity_mult: float = 1.0,
    latency_ms: Optional[float] = None,
    live: bool = False,
) -> Dict[str, Any]:
    """Run strictly causal multi-bar FIFO queue-priority maker-rebate backtest.

    Every decision at bar `t` uses strictly data from bars `<= t` (and NEVER
    peeks at bar `t`'s `close_mid_px`, aggressive flow, or any bar `> t`).
    Raises `PermissionError` immediately on `live=True`.
    """
    require_paper_shadow_mode(live=live)
    if not bars:
        raise ValueError("bars must be non-empty")

    config = cfg or MakerQuoteConfig()
    profile = get_venue_maker_profile(venue)
    start_cap = _require_positive(starting_capital_usd, "starting_capital_usd")
    c_mult = _require_positive(cost_mult, "cost_mult")
    t_mult = _require_positive(toxicity_mult, "toxicity_mult")
    eff_lat = profile.typical_latency_ms if latency_ms is None else _require_non_negative(latency_ms, "latency_ms")

    equity = start_cap
    equity_unfloored = start_cap
    inventory_base = 0.0
    avg_cost_px = 0.0
    realized_pnl_usd = 0.0
    last_marked_mid: Optional[float] = None
    prev_event_ms: Optional[int] = None
    open_mids_history: List[float] = []

    records: List[MakerBacktestRecord] = []
    bar_returns: List[float] = []

    active_bars = 0
    cancel_toxic_bars = 0
    reduce_only_bars = 0
    bid_fills = 0
    ask_fills = 0
    rejected_min_notional = 0
    total_volume_usd = 0.0
    max_abs_inv_usd = 0.0
    queue_ahead_acc = 0.0
    cancel_prob_acc = 0.0

    tot_spread_usd = 0.0
    tot_rebate_usd = 0.0
    tot_as_usd = 0.0
    tot_infra_usd = 0.0
    tot_cond_pickoff_usd = 0.0
    tot_mtm_usd = 0.0
    tot_new_fill_mtm_usd = 0.0
    tot_funding_usd = 0.0
    tot_taker_cf_fee_usd = 0.0

    def _apply_fill_to_cost_basis(
        cur_inv: float,
        cur_avg_cost: float,
        cur_realized: float,
        signed_qty: float,
        fill_px: float,
    ) -> Tuple[float, float, float]:
        if abs(signed_qty) <= 1e-12:
            return cur_inv, cur_avg_cost, cur_realized
        if abs(cur_inv) <= 1e-12:
            return signed_qty, fill_px, cur_realized
        if cur_inv * signed_qty > 0.0:
            new_inv = cur_inv + signed_qty
            new_avg = (abs(cur_inv) * cur_avg_cost + abs(signed_qty) * fill_px) / abs(new_inv)
            return new_inv, new_avg, cur_realized
        # Reducing or flipping existing inventory against average cost basis
        close_qty = min(abs(cur_inv), abs(signed_qty))
        if cur_inv > 0.0:
            # Closing long by selling at fill_px
            cur_realized += close_qty * (fill_px - cur_avg_cost)
        else:
            # Covering short by buying at fill_px
            cur_realized += close_qty * (cur_avg_cost - fill_px)
        new_inv = cur_inv + signed_qty
        if abs(new_inv) <= 1e-12:
            return 0.0, 0.0, cur_realized
        if cur_inv * new_inv < 0.0:
            # Flipped sign: remaining position opens at fill_px
            return new_inv, fill_px, cur_realized
        return new_inv, cur_avg_cost, cur_realized

    for idx, bar in enumerate(bars):
        # Extract bar open mid safely (fail-closed on corrupted book)
        open_mid: Optional[float] = None
        if (
            bar.bids
            and bar.asks
            and _is_finite_number(bar.bids[0][0])
            and _is_finite_number(bar.asks[0][0])
        ):
            bb0 = float(bar.bids[0][0])
            ba0 = float(bar.asks[0][0])
            if bb0 > 0.0 and ba0 > bb0:
                open_mid = 0.5 * (bb0 + ba0)

        # Book overnight / inter-bar open gap MTM on pre-existing inventory strictly at bar t open
        gap_mtm_usd = 0.0
        if last_marked_mid is not None and open_mid is not None and abs(inventory_base) > _EPS:
            gap_mtm_usd = inventory_base * (open_mid - last_marked_mid)

        # Causal annualized volatility strictly from opening mids <= t
        sigma = config.default_annual_vol
        if open_mid is not None:
            open_mids_history.append(open_mid)
            if len(open_mids_history) >= 3:
                w_mids = open_mids_history[-(config.vol_lookback_bars + 1) :]
                lrets = [
                    math.log(w_mids[i] / w_mids[i - 1])
                    for i in range(1, len(w_mids))
                    if w_mids[i] > 0.0 and w_mids[i - 1] > 0.0
                ]
                if len(lrets) >= 2:
                    bh_vol = max(1e-6, bar.bar_hours) if _is_finite_number(bar.bar_hours) else 1.0
                    ppy_vol = HOURS_PER_YEAR / bh_vol
                    sigma = max(0.10, min(4.0, statistics.stdev(lrets) * math.sqrt(ppy_vol)))

        ref_mid_for_inv = open_mid if open_mid is not None else (last_marked_mid or 1.0)
        inv_usd_open = inventory_base * ref_mid_for_inv
        # Fixed risk-desk notional limits anchored to starting capital (prevents
        # unrealized MTM noise from causing discontinuous lot-rounding jumps across stress runs)
        quote_size_usd = max(profile.min_order_usd, start_cap * config.quote_notional_frac)
        max_inv_usd = max(profile.min_order_usd * 2.0, start_cap * config.max_inventory_frac)

        # 1. Strictly causal post-only quote generation
        quote = compute_post_only_quotes_causal(
            bar.bids,
            bar.asks,
            inventory_usd=inv_usd_open,
            max_inventory_usd=max_inv_usd,
            quote_size_usd=quote_size_usd,
            volatility=sigma,
            vpin=bar.vpin,
            hawkes_intensity=bar.hawkes_intensity,
            venue=profile,
            cfg=config,
            tick_size=bar.tick_size,
            lot_size=bar.lot_size,
            event_ms=bar.bar_open_ms,
            recv_ms=bar.arrival_ms,
            decision_ms=bar.arrival_ms,
            prev_event_ms=prev_event_ms,
            live=False,
        )

        if quote.mode == MODE_CANCEL_TOXIC:
            cancel_toxic_bars += 1
        elif quote.mode == MODE_REDUCE_ONLY_CAP:
            reduce_only_bars += 1
            active_bars += 1
        else:
            active_bars += 1

        # 2. Validate bar execution observables (fail-closed on NaN/Inf intrabar data)
        exec_valid = (
            open_mid is not None
            and _is_finite_number(bar.close_mid_px)
            and float(bar.close_mid_px) > 0.0
            and _is_finite_number(bar.high_px)
            and float(bar.high_px) > 0.0
            and _is_finite_number(bar.low_px)
            and float(bar.low_px) > 0.0
            and float(bar.high_px) >= float(bar.low_px)
            and _is_finite_number(bar.agg_buy_vol_usd)
            and float(bar.agg_buy_vol_usd) >= 0.0
            and _is_finite_number(bar.agg_sell_vol_usd)
            and float(bar.agg_sell_vol_usd) >= 0.0
            and _is_finite_number(bar.bid_queue_ahead_usd)
            and float(bar.bid_queue_ahead_usd) >= 0.0
            and _is_finite_number(bar.ask_queue_ahead_usd)
            and float(bar.ask_queue_ahead_usd) >= 0.0
        )

        if exec_valid and quote.mode != MODE_CANCEL_TOXIC:
            fill = simulate_queue_fill_step(
                quote,
                agg_buy_vol_usd=bar.agg_buy_vol_usd,
                agg_sell_vol_usd=bar.agg_sell_vol_usd,
                bid_queue_ahead_usd=bar.bid_queue_ahead_usd,
                ask_queue_ahead_usd=bar.ask_queue_ahead_usd,
                post_fill_mid_px=bar.close_mid_px,
                intrabar_high_px=bar.high_px,
                intrabar_low_px=bar.low_px,
                venue=profile,
                cfg=config,
                latency_ms=eff_lat,
                cost_mult=c_mult,
                toxicity_mult=t_mult,
                live=False,
            )
        else:
            fill = QueueFillStepResult(
                bid_filled=False,
                ask_filled=False,
                bid_fill_px=None,
                ask_fill_px=None,
                bid_fill_qty=0.0,
                ask_fill_qty=0.0,
                bid_fill_usd=0.0,
                ask_fill_usd=0.0,
                bid_fill_prob=0.0,
                ask_fill_prob=0.0,
                bid_eff_queue_ahead_usd=float(bar.bid_queue_ahead_usd) if _is_finite_number(bar.bid_queue_ahead_usd) else 0.0,
                ask_eff_queue_ahead_usd=float(bar.ask_queue_ahead_usd) if _is_finite_number(bar.ask_queue_ahead_usd) else 0.0,
                cancel_before_sweep_prob=0.0,
                total_fill_usd=0.0,
                spread_capture_usd=0.0,
                maker_rebate_usd=0.0,
                adverse_selection_usd=0.0,
                infra_friction_usd=0.0,
                net_fill_edge_usd=0.0,
                spread_capture_bp=0.0,
                maker_rebate_bp=0.0,
                adverse_selection_markout_bp=0.0,
                infra_friction_bp=0.0,
                net_edge_bp=0.0,
                taker_counterfactual_fee_usd=0.0,
                rejected_min_notional=0,
                bid_fill_mtm_usd=0.0,
                ask_fill_mtm_usd=0.0,
                new_fill_mtm_usd=0.0,
                cond_pickoff_usd=0.0,
            )

        if fill.bid_filled:
            bid_fills += 1
        if fill.ask_filled:
            ask_fills += 1
        rejected_min_notional += fill.rejected_min_notional
        total_volume_usd += fill.total_fill_usd
        queue_ahead_acc += 0.5 * (fill.bid_eff_queue_ahead_usd + fill.ask_eff_queue_ahead_usd)
        cancel_prob_acc += fill.cancel_before_sweep_prob

        # 3. Exact carried-inventory MTM + exact newly-filled inventory MTM + cost basis update.
        # - Carried inventory Q_{t-1} bears exact MTM: Q_{t-1} * (close_mid_eff - last_marked_mid).
        # - Newly filled inventory bears exact signed fill-to-close MTM:
        #     bid_fill_qty * (close_mid_eff - bid_fill_px) + (-ask_fill_qty) * (close_mid_eff - ask_fill_px)
        #   which already embeds pre-fill spread capture (ZERO double-counting!).
        close_mid_eff = (
            float(bar.close_mid_px)
            if (_is_finite_number(bar.close_mid_px) and float(bar.close_mid_px) > 0.0)
            else ref_mid_for_inv
        )
        intrabar_mtm_usd = 0.0
        if last_marked_mid is not None and abs(inventory_base) > _EPS:
            if open_mid is not None:
                intrabar_mtm_usd = inventory_base * (close_mid_eff - open_mid)
            else:
                intrabar_mtm_usd = inventory_base * (close_mid_eff - last_marked_mid)
        bar_mtm_usd = gap_mtm_usd + intrabar_mtm_usd

        # Update average cost basis & realized trade PnL cleanly across matched & directional fills
        q_b = fill.bid_fill_qty if (fill.bid_filled and fill.bid_fill_px is not None) else 0.0
        q_a = fill.ask_fill_qty if (fill.ask_filled and fill.ask_fill_px is not None) else 0.0
        matched_qty = min(q_b, q_a)
        if matched_qty > 1e-12 and fill.bid_fill_px is not None and fill.ask_fill_px is not None:
            realized_pnl_usd += matched_qty * (fill.ask_fill_px - fill.bid_fill_px)
        rem_b = q_b - matched_qty
        rem_a = q_a - matched_qty
        if rem_b > 1e-12 and fill.bid_fill_px is not None:
            inventory_base, avg_cost_px, realized_pnl_usd = _apply_fill_to_cost_basis(
                inventory_base, avg_cost_px, realized_pnl_usd, rem_b, fill.bid_fill_px
            )
        if rem_a > 1e-12 and fill.ask_fill_px is not None:
            inventory_base, avg_cost_px, realized_pnl_usd = _apply_fill_to_cost_basis(
                inventory_base, avg_cost_px, realized_pnl_usd, -rem_a, fill.ask_fill_px
            )
        if abs(inventory_base) < 1e-12:
            inventory_base = 0.0
            avg_cost_px = 0.0

        bar_new_fill_mtm_usd = fill.new_fill_mtm_usd
        unrealized_mtm_usd = (
            inventory_base * (close_mid_eff - avg_cost_px)
            if abs(inventory_base) > _EPS
            else 0.0
        )

        # Venue-clock normalized funding (long pays positive rate per GROUND_TRUTH.md §1.1-§1.2)
        bar_funding_usd = 0.0
        if (
            abs(inventory_base) > _EPS
            and _is_finite_number(bar.funding_rate_interval)
            and _is_finite_number(bar.bar_hours)
            and bar.bar_hours > 0.0
        ):
            bar_f_rate = normalize_funding_to_bar(
                float(bar.funding_rate_interval),
                profile.funding_interval_h,
                bar.bar_hours,
            )
            bar_funding_usd = -(inventory_base * close_mid_eff) * bar_f_rate

        # Exact bar net PnL (ZERO double-counting with pre-fill spread!):
        # bar_mtm_usd + bar_new_fill_mtm_usd == delta(realized_pnl + unrealized_mtm)
        bar_net_pnl_usd = (
            bar_mtm_usd
            + bar_new_fill_mtm_usd
            + fill.maker_rebate_usd
            - fill.cond_pickoff_usd
            - fill.infra_friction_usd
            + bar_funding_usd
        )

        prev_equity = equity
        bar_ret = bar_net_pnl_usd / max(prev_equity, 1.0)
        equity_unfloored += bar_net_pnl_usd
        equity = max(1.0, prev_equity + bar_net_pnl_usd)
        inv_usd_close = inventory_base * close_mid_eff
        if abs(inv_usd_close) > max_abs_inv_usd:
            max_abs_inv_usd = abs(inv_usd_close)

        tot_spread_usd += fill.spread_capture_usd
        tot_rebate_usd += fill.maker_rebate_usd
        tot_as_usd += fill.adverse_selection_usd
        tot_infra_usd += fill.infra_friction_usd
        tot_cond_pickoff_usd += fill.cond_pickoff_usd
        tot_mtm_usd += bar_mtm_usd
        tot_new_fill_mtm_usd += bar_new_fill_mtm_usd
        tot_funding_usd += bar_funding_usd
        tot_taker_cf_fee_usd += fill.taker_counterfactual_fee_usd

        bar_returns.append(_clean_float(bar_ret, 8))
        records.append(
            MakerBacktestRecord(
                bar_index=idx,
                bar_open_ms=(
                    int(bar.bar_open_ms)
                    if isinstance(bar.bar_open_ms, int) and not isinstance(bar.bar_open_ms, bool)
                    else -1
                ),
                mode=quote.mode,
                cancel_reason=quote.cancel_reason,
                quote_bid_px=quote.quote_bid_px,
                quote_ask_px=quote.quote_ask_px,
                bid_fill_usd=fill.bid_fill_usd,
                ask_fill_usd=fill.ask_fill_usd,
                inventory_base=inventory_base,
                inventory_usd=inv_usd_close,
                spread_capture_usd=fill.spread_capture_usd,
                maker_rebate_usd=fill.maker_rebate_usd,
                adverse_selection_usd=fill.adverse_selection_usd,
                infra_friction_usd=fill.infra_friction_usd,
                inventory_mtm_usd=bar_mtm_usd,
                funding_usd=bar_funding_usd,
                net_pnl_usd=bar_net_pnl_usd,
                bar_return=bar_ret,
                equity_usd=equity,
                new_fill_mtm_usd=bar_new_fill_mtm_usd,
                cond_pickoff_usd=fill.cond_pickoff_usd,
                avg_cost_px=avg_cost_px,
                realized_pnl_usd=realized_pnl_usd,
                unrealized_mtm_pnl_usd=unrealized_mtm_usd,
            )
        )

        last_marked_mid = close_mid_eff
        if isinstance(bar.bar_open_ms, int) and not isinstance(bar.bar_open_ms, bool) and bar.bar_open_ms >= 0:
            prev_event_ms = bar.bar_open_ms

    bar_h_ref = bars[0].bar_hours if (_is_finite_number(bars[0].bar_hours) and bars[0].bar_hours > 0.0) else 1.0
    periods_per_year = HOURS_PER_YEAR / bar_h_ref
    stats = compute_return_stats(
        bar_returns,
        periods_per_year=periods_per_year,
        n_trials=FIRM_REGISTRY_TRIALS,
        firm_sr_sd=FIRM_SR_SD,
    )

    n_bars = len(bars)
    years_elapsed = max(n_bars / periods_per_year, 1e-9)
    avg_equity = max(1.0, 0.5 * (start_cap + equity))
    annualized_turnover = (total_volume_usd / avg_equity) / years_elapsed
    total_fills = bid_fills + ask_fills
    fill_rate = total_fills / float(max(1, 2 * active_bars))

    if total_volume_usd > _EPS:
        sc_bp_avg = (tot_spread_usd / total_volume_usd) * BP_PER_UNIT
        rb_bp_avg = (tot_rebate_usd / total_volume_usd) * BP_PER_UNIT
        as_bp_avg = (tot_as_usd / total_volume_usd) * BP_PER_UNIT
        inf_bp_avg = (tot_infra_usd / total_volume_usd) * BP_PER_UNIT
        fund_bp_avg = (tot_funding_usd / total_volume_usd) * BP_PER_UNIT
        net_edge_bp_avg = sc_bp_avg + rb_bp_avg - as_bp_avg - inf_bp_avg + fund_bp_avg
        taker_cf_bp = (tot_taker_cf_fee_usd / total_volume_usd) * BP_PER_UNIT
    else:
        sc_bp_avg = rb_bp_avg = as_bp_avg = inf_bp_avg = fund_bp_avg = net_edge_bp_avg = 0.0
        taker_cf_bp = profile.taker_fee_bp * c_mult

    ending_unrealized_mtm_usd = (
        inventory_base * (last_marked_mid - avg_cost_px)
        if (last_marked_mid is not None and abs(inventory_base) > _EPS)
        else 0.0
    )
    realized_and_mtm_pnl_usd = realized_pnl_usd + ending_unrealized_mtm_usd
    net_rebates_minus_fees_and_friction_usd = (
        tot_rebate_usd - tot_infra_usd - tot_cond_pickoff_usd
    )
    reconciled_equity_usd = (
        start_cap
        + realized_and_mtm_pnl_usd
        + net_rebates_minus_fees_and_friction_usd
        + tot_funding_usd
    )
    reconciliation_diff_usd = equity_unfloored - reconciled_equity_usd

    net_pnl_usd = equity - start_cap
    taker_counterfactual_net_pnl_usd = (
        net_pnl_usd - tot_rebate_usd - tot_spread_usd - tot_taker_cf_fee_usd
    )

    result: Dict[str, Any] = {
        "engine": "maker_rebate_queue_engine",
        "wave": "wave13_engine2",
        "execution_mode": EXECUTION_MODE,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "candidate_status": CANDIDATE_STATUS,
        "advisory_only": ADVISORY_ONLY,
        "venue_profile": profile.to_dict(),
        "config": config.to_dict(),
        "stress": {
            "cost_mult": _clean_float(c_mult, 4),
            "toxicity_mult": _clean_float(t_mult, 4),
            "latency_ms": _clean_float(eff_lat, 2),
        },
        "capital": {
            "starting_capital_usd": float(_decimal_money(start_cap)),
            "final_equity_usd": float(_decimal_money(equity)),
            "net_pnl_usd": float(_decimal_money(net_pnl_usd)),
            "realized_pnl_usd": _clean_float(realized_pnl_usd, 4),
            "unrealized_mtm_pnl_usd": _clean_float(ending_unrealized_mtm_usd, 4),
            "realized_and_mtm_pnl_usd": _clean_float(realized_and_mtm_pnl_usd, 4),
            "venue_rebates_minus_fees_usd": _clean_float(tot_rebate_usd, 4),
            "infra_friction_usd": _clean_float(tot_infra_usd, 4),
            "cond_pickoff_usd": _clean_float(tot_cond_pickoff_usd, 4),
            "rebates_minus_fees_usd": _clean_float(net_rebates_minus_fees_and_friction_usd, 4),
            "funding_usd": _clean_float(tot_funding_usd, 4),
            "ending_inventory_base": _clean_float(inventory_base, 8),
            "ending_avg_cost_px": _clean_float(avg_cost_px, 8),
            "reconciliation_diff_usd": _clean_float(reconciliation_diff_usd, 6),
            "taker_counterfactual_net_pnl_usd": float(_decimal_money(taker_counterfactual_net_pnl_usd)),
        },
        "metrics": stats,
        "sharpe_skepticism_flag": bool(stats["sharpe"] >= 3.0),
        "markout_decomposition": {
            "spread_capture_bp": _clean_float(sc_bp_avg, 4),
            "maker_rebate_bp": _clean_float(rb_bp_avg, 4),
            "adverse_selection_markout_bp": _clean_float(as_bp_avg, 4),
            "infra_friction_bp": _clean_float(inf_bp_avg, 4),
            "funding_carry_bp": _clean_float(fund_bp_avg, 4),
            "net_edge_bp": _clean_float(net_edge_bp_avg, 4),
            "taker_fee_drag_oneway_bp": _clean_float(taker_cf_bp, 4),
            "rebate_vs_taker_swing_bp": _clean_float(rb_bp_avg + taker_cf_bp, 4),
            "spread_capture_usd": _clean_float(tot_spread_usd, 2),
            "maker_rebate_usd": _clean_float(tot_rebate_usd, 2),
            "adverse_selection_usd": _clean_float(tot_as_usd, 2),
            "cond_pickoff_usd": _clean_float(tot_cond_pickoff_usd, 2),
            "infra_friction_usd": _clean_float(tot_infra_usd, 2),
            "inventory_mtm_usd": _clean_float(tot_mtm_usd, 2),
            "new_fill_mtm_usd": _clean_float(tot_new_fill_mtm_usd, 2),
            "realized_and_mtm_pnl_usd": _clean_float(realized_and_mtm_pnl_usd, 2),
            "funding_usd": _clean_float(tot_funding_usd, 2),
        },
        "microstructure_telemetry": {
            "total_bars": int(n_bars),
            "active_quote_bars": int(active_bars),
            "cancel_toxic_bars": int(cancel_toxic_bars),
            "reduce_only_bars": int(reduce_only_bars),
            "bid_fills": int(bid_fills),
            "ask_fills": int(ask_fills),
            "total_fills": int(total_fills),
            "fill_rate": _clean_float(fill_rate, 6),
            "rejected_min_notional": int(rejected_min_notional),
            "total_volume_usd": _clean_float(total_volume_usd, 2),
            "annualized_turnover": _clean_float(annualized_turnover, 2),
            "max_abs_inventory_usd": _clean_float(max_abs_inv_usd, 2),
            "avg_eff_queue_ahead_usd": _clean_float(queue_ahead_acc / max(1, n_bars), 2),
            "avg_cancel_before_sweep_prob": _clean_float(cancel_prob_acc / max(1, n_bars), 4),
        },
        "bar_returns": bar_returns,
        "records": [rec.to_dict() for rec in records],
    }

    clean = to_json_safe(result)
    clean["result_sha256"] = _canonical_sha256(clean)
    # Enforce strict RFC-8259 JSON guarantee
    json.dumps(clean, allow_nan=False)
    return clean


def run_lookahead_shuffling_test(
    bars: Sequence[MakerBar],
    *,
    venue: Union[str, VenueMakerProfile] = "hyperliquid_vip",
    cfg: Optional[MakerQuoteConfig] = None,
    starting_capital_usd: float = DEFAULT_STARTING_CAPITAL_USD,
    cutoff_idx: Optional[int] = None,
    seed: int = 20261122,
) -> Dict[str, Any]:
    """Mandatory GROUND_TRUTH §6.5 Lookahead Shuffling & Future-Mutation Proof.

    Checks THREE causal invariance conditions simultaneously:
      1. Full future-tail shuffle & strong mutation (`bars[cut+1:]`): every quote
         and every backtest record at `0..cut` MUST remain bit-for-bit identical.
      2. Prefix truncation (`bars[:cut+1]`): every quote and backtest record at
         `0..cut` MUST remain bit-for-bit identical.
      3. Intrabar non-lookahead: mutating `close_mid_px`, `agg_buy_vol_usd`, and
         `agg_sell_vol_usd` on bar `cut` leaves bar `cut`'s quote decision
         (`compute_post_only_quote_series_causal`) bit-for-bit identical.
    """
    n = len(bars)
    if n < 10:
        raise ValueError(f"need at least 10 bars for lookahead shuffling test, got {n}")
    cut = (n // 2) if cutoff_idx is None else int(cutoff_idx)
    if not (2 <= cut < n - 2):
        raise ValueError(f"cutoff_idx must lie in [2, {n - 3}], got {cut}")

    base_bt = run_maker_rebate_backtest(
        bars, venue=venue, cfg=cfg, starting_capital_usd=starting_capital_usd
    )
    trunc_bt = run_maker_rebate_backtest(
        bars[: cut + 1], venue=venue, cfg=cfg, starting_capital_usd=starting_capital_usd
    )
    base_quotes = compute_post_only_quote_series_causal(
        bars, venue=venue, cfg=cfg, starting_capital_usd=starting_capital_usd
    )

    # Deterministic Fisher-Yates shuffle + aggressive mutation strictly on bars > cut
    rng = _DeterministicPRNG(seed)
    tail_idx = list(range(cut + 1, n))
    for i in range(len(tail_idx) - 1, 0, -1):
        j = int(rng.uniform(0.0, float(i + 1))) % (i + 1)
        tail_idx[i], tail_idx[j] = tail_idx[j], tail_idx[i]

    mutated_tail: List[MakerBar] = []
    for target_pos, src_pos in zip(range(cut + 1, n), tail_idx):
        orig = bars[target_pos]
        src = bars[src_pos]
        scale = 1.45 if (target_pos % 2 == 0) else 0.58
        mut_bids = tuple((round(p * scale, 4), round(q * 1.7, 4)) for p, q in src.bids)
        mut_asks = tuple((round(p * scale, 4), round(q * 0.6, 4)) for p, q in src.asks)
        mutated_tail.append(
            MakerBar(
                bar_open_ms=orig.bar_open_ms,
                bar_duration_ms=orig.bar_duration_ms,
                arrival_ms=orig.arrival_ms,
                bids=mut_bids,
                asks=mut_asks,
                vpin=min(0.99, max(0.01, 1.0 - src.vpin)),
                hawkes_intensity=min(0.99, max(0.01, 1.0 - src.hawkes_intensity)),
                bid_queue_ahead_usd=src.bid_queue_ahead_usd * 2.1,
                ask_queue_ahead_usd=src.ask_queue_ahead_usd * 0.4,
                agg_buy_vol_usd=src.agg_sell_vol_usd * 2.3,
                agg_sell_vol_usd=src.agg_buy_vol_usd * 0.3,
                close_mid_px=round(src.close_mid_px * scale, 4),
                high_px=round(src.high_px * scale * 1.04, 4),
                low_px=round(max(0.01, src.low_px * scale * 0.96), 4),
                funding_rate_interval=-src.funding_rate_interval * 3.0,
                symbol=orig.symbol,
                tick_size=orig.tick_size,
                lot_size=orig.lot_size,
            )
        )

    mutated_bars = list(bars[: cut + 1]) + mutated_tail
    mut_bt = run_maker_rebate_backtest(
        mutated_bars, venue=venue, cfg=cfg, starting_capital_usd=starting_capital_usd
    )
    mut_quotes = compute_post_only_quote_series_causal(
        mutated_bars, venue=venue, cfg=cfg, starting_capital_usd=starting_capital_usd
    )

    # Intrabar mutation on bar `cut` (mutates close & aggressive flow, leaves open book untouched)
    cut_bar = bars[cut]
    intrabar_mut_bars = list(bars[:cut]) + [
        MakerBar(
            bar_open_ms=cut_bar.bar_open_ms,
            bar_duration_ms=cut_bar.bar_duration_ms,
            arrival_ms=cut_bar.arrival_ms,
            bids=cut_bar.bids,
            asks=cut_bar.asks,
            vpin=cut_bar.vpin,
            hawkes_intensity=cut_bar.hawkes_intensity,
            bid_queue_ahead_usd=cut_bar.bid_queue_ahead_usd,
            ask_queue_ahead_usd=cut_bar.ask_queue_ahead_usd,
            agg_buy_vol_usd=cut_bar.agg_buy_vol_usd * 4.5,
            agg_sell_vol_usd=cut_bar.agg_sell_vol_usd * 0.1,
            close_mid_px=round(cut_bar.close_mid_px * 1.25, 4),
            high_px=round(cut_bar.high_px * 1.30, 4),
            low_px=round(max(0.01, cut_bar.low_px * 0.70), 4),
            funding_rate_interval=-cut_bar.funding_rate_interval * 5.0,
            symbol=cut_bar.symbol,
            tick_size=cut_bar.tick_size,
            lot_size=cut_bar.lot_size,
        )
    ]
    intrabar_quotes = compute_post_only_quote_series_causal(
        intrabar_mut_bars, venue=venue, cfg=cfg, starting_capital_usd=starting_capital_usd
    )

    bt_shuffle_mismatches = sum(
        1 for i in range(cut + 1) if base_bt["records"][i] != mut_bt["records"][i]
    )
    bt_trunc_mismatches = sum(
        1 for i in range(cut + 1) if base_bt["records"][i] != trunc_bt["records"][i]
    )
    quote_shuffle_mismatches = sum(
        1 for i in range(cut + 1) if base_quotes[i] != mut_quotes[i]
    )
    intrabar_quote_mismatch = 0 if base_quotes[cut] == intrabar_quotes[cut] else 1

    total_mismatches = (
        bt_shuffle_mismatches
        + bt_trunc_mismatches
        + quote_shuffle_mismatches
        + intrabar_quote_mismatch
    )
    prefix_sha = _canonical_sha256(base_bt["records"][: cut + 1])[:16]

    return {
        "passed": total_mismatches == 0,
        "cutoff_idx": int(cut),
        "checked_prefix_bars": int(cut + 1),
        "backtest_shuffle_mismatches": int(bt_shuffle_mismatches),
        "backtest_truncation_mismatches": int(bt_trunc_mismatches),
        "quote_shuffle_mismatches": int(quote_shuffle_mismatches),
        "intrabar_quote_mismatch": int(intrabar_quote_mismatch),
        "total_mismatches": int(total_mismatches),
        "prefix_sha256_16": prefix_sha,
    }


def compute_maker_capacity_scaling(
    base_result: Mapping[str, Any],
    venue_profile: VenueMakerProfile,
    *,
    aum_tiers_usd: Sequence[float] = DEFAULT_AUM_TIERS_USD,
    asset_daily_vol: float = 0.032,
    impact_y_temp: float = 0.50,
    impact_y_perm: float = 0.20,
    target_sharpe: float = 1.0,
) -> Dict[str, Any]:
    """Model realistic passive maker queue-capacity saturation + Almgren-Chriss impact ($100k -> $250M).

    Passive market makers face TWO physical capacity ceilings:
      1. Queue-Crowding & Self-Adverse-Selection Ceiling: as quoted order size
         `Q_quote = AUM * quote_frac` grows beyond typical resting L1 depth
         `L1_depth`, passive fill ratio decays via `1 / (1 + alpha_q * Q_quote / L1_depth)`
         and spread capture compresses as competing HFT makers step 1 tick inside.
      2. Almgren-Chriss Square-Root Inventory Impact: residual inventory rebalancing
         incurs square-root temporary + permanent impact proportional to
         `1e4 * (Y_temp + Y_perm) * sigma_daily * sqrt(Q_daily / ADV)`.
    """
    metrics = base_result["metrics"]
    telemetry = base_result["microstructure_telemetry"]
    cfg_d = base_result["config"]

    base_ann_ret = float(metrics["annualized_return"])
    base_ann_vol = max(float(metrics["annualized_vol"]), 1e-6)
    base_sharpe = float(metrics["sharpe"])
    base_turn = max(float(telemetry["annualized_turnover"]), 1.0)
    quote_frac = float(cfg_d["quote_notional_frac"])
    base_aum = float(base_result["capital"]["starting_capital_usd"])

    # Multi-venue aggregated L1 touch depth across top liquid perp books
    effective_l1_pool_usd = venue_profile.l1_typical_depth_usd * 14.0
    adv_usd = venue_profile.effective_adv_usd * 3.0

    # Calibrate zero-crowding gross edge EXACTLY to baseline AUM run
    base_q_ratio = (base_aum * quote_frac) / effective_l1_pool_usd
    base_fill_eff = 1.0 / (1.0 + 0.50 * base_q_ratio)
    base_daily_q = base_aum * (base_turn / DAYS_PER_YEAR) * 0.10
    base_ac_bp = BP_PER_UNIT * (impact_y_temp + impact_y_perm) * asset_daily_vol * math.sqrt(base_daily_q / adv_usd)
    base_ac_drag = (base_turn * 0.10) * (base_ac_bp / BP_PER_UNIT)
    base_crowding_drag = 0.014 * max(0.0, math.log1p(base_q_ratio))
    raw_edge_ann = (base_ann_ret + base_ac_drag + base_crowding_drag) / max(base_fill_eff, 1e-6)

    tiers: List[Dict[str, Any]] = []
    breakeven_aum = 0.0
    optimal_aum = float(aum_tiers_usd[0])
    max_dollar_alpha = -1e18

    for raw_aum in sorted(float(x) for x in aum_tiers_usd):
        aum = _require_positive(raw_aum, "aum_tier_usd")
        q_quote_usd = aum * quote_frac
        l1_crowd_ratio = q_quote_usd / effective_l1_pool_usd

        # Queue crowding reduces fill rate & compresses effective deployed turnover
        queue_fill_efficiency = 1.0 / (1.0 + 0.50 * l1_crowd_ratio)
        eff_turnover = base_turn * queue_fill_efficiency

        # Almgren-Chriss impact on inventory rebalancing flow (~10% of maker turnover)
        daily_rebal_usd = aum * (eff_turnover / DAYS_PER_YEAR) * 0.10
        pov = daily_rebal_usd / adv_usd
        sqrt_pov = math.sqrt(max(0.0, pov))
        temp_bp = BP_PER_UNIT * impact_y_temp * asset_daily_vol * sqrt_pov
        perm_bp = BP_PER_UNIT * impact_y_perm * asset_daily_vol * sqrt_pov
        ac_impact_bp = temp_bp + perm_bp
        ac_ann_drag = (eff_turnover * 0.10) * (ac_impact_bp / BP_PER_UNIT)

        # Adverse-selection crowding penalty when our quote dominates L1 (> 1x L1 depth)
        crowding_drag = 0.014 * max(0.0, math.log1p(l1_crowd_ratio))

        net_ann_ret = raw_edge_ann * queue_fill_efficiency - ac_ann_drag - crowding_drag
        net_sharpe = net_ann_ret / base_ann_vol
        dollar_alpha = aum * max(0.0, net_ann_ret)
        if net_sharpe >= target_sharpe:
            breakeven_aum = aum
        if dollar_alpha > max_dollar_alpha and net_sharpe > 0.0:
            max_dollar_alpha = dollar_alpha
            optimal_aum = aum

        tiers.append(
            {
                "aum_usd": float(_decimal_money(aum)),
                "quote_size_usd": float(_decimal_money(q_quote_usd)),
                "l1_crowding_ratio": _clean_float(l1_crowd_ratio, 4),
                "queue_fill_efficiency": _clean_float(queue_fill_efficiency, 4),
                "effective_annual_turnover": _clean_float(eff_turnover, 2),
                "inventory_pov": _clean_float(pov, 6),
                "almgren_chriss_impact_bp": _clean_float(ac_impact_bp, 4),
                "annual_net_return": _clean_float(net_ann_ret, 6),
                "net_sharpe": _clean_float(net_sharpe, 4),
                "annual_dollar_pnl_usd": float(_decimal_money(aum * net_ann_ret)),
                "above_target_sharpe": bool(net_sharpe >= target_sharpe),
            }
        )

    return {
        "model": "FIFO_Queue_Crowding_plus_Almgren_Chriss_Sqrt_Impact",
        "baseline_aum_usd": float(_decimal_money(base_aum)),
        "baseline_sharpe": _clean_float(base_sharpe, 4),
        "target_sharpe_floor": _clean_float(target_sharpe, 2),
        "effective_l1_pool_usd": float(_decimal_money(effective_l1_pool_usd)),
        "effective_adv_usd": float(_decimal_money(adv_usd)),
        "optimal_dollar_pnl_aum_usd": float(_decimal_money(optimal_aum)),
        "highest_tier_above_target_sharpe_usd": float(_decimal_money(breakeven_aum)),
        "tiers": tiers,
    }


def run_seven_crisis_stress(
    *,
    venue: Union[str, VenueMakerProfile] = "hyperliquid_vip",
    starting_capital_usd: float = DEFAULT_STARTING_CAPITAL_USD,
    cfg: Optional[MakerQuoteConfig] = None,
    seed: int = 20261122,
) -> Dict[str, Any]:
    """Stress the engine across all 7 historical crypto crises vs an unshielded counterfactual."""
    config = cfg or MakerQuoteConfig()
    unshielded_cfg = MakerQuoteConfig(
        gamma=config.gamma,
        k_arrival=config.k_arrival,
        tau_seconds=config.tau_seconds,
        kappa_vpin_bp=0.0,
        kappa_hawkes_bp=0.0,
        vpin_cancel_threshold=1.50,
        hawkes_cancel_threshold=1.50,
        vpin_caution_threshold=1.50,
        hawkes_caution_threshold=1.50,
        base_min_half_spread_bp=config.base_min_half_spread_bp,
        max_half_spread_bp=config.max_half_spread_bp,
        quote_notional_frac=config.quote_notional_frac,
        max_inventory_frac=config.max_inventory_frac,
        cancel_before_sweep_enabled=False,
    )

    crises_out: Dict[str, Dict[str, Any]] = {}
    worst_shielded_dd = 0.0
    worst_unshielded_dd = 0.0
    all_shielded_protected = True

    for cid in CANONICAL_SEVEN_CRISES:
        c_bars = make_crisis_maker_bars(cid, n_bars=96, seed=seed)
        shielded = run_maker_rebate_backtest(
            c_bars,
            venue=venue,
            cfg=config,
            starting_capital_usd=starting_capital_usd,
            cost_mult=1.5,
            toxicity_mult=1.5,
        )
        naive = run_maker_rebate_backtest(
            c_bars,
            venue=venue,
            cfg=unshielded_cfg,
            starting_capital_usd=starting_capital_usd,
            cost_mult=1.5,
            toxicity_mult=1.5,
        )

        s_dd = float(shielded["metrics"]["max_drawdown"])
        u_dd = float(naive["metrics"]["max_drawdown"])
        dd_saved = max(0.0, u_dd - s_dd)
        s_ret = float(shielded["metrics"]["total_return"])
        u_ret = float(naive["metrics"]["total_return"])
        cancel_bars = int(shielded["microstructure_telemetry"]["cancel_toxic_bars"])

        if s_dd > worst_shielded_dd:
            worst_shielded_dd = s_dd
        if u_dd > worst_unshielded_dd:
            worst_unshielded_dd = u_dd

        protected = bool(s_dd < u_dd and s_dd < 0.08 and cancel_bars > 0)
        if not protected:
            all_shielded_protected = False

        crises_out[cid] = {
            "crisis_id": cid,
            "name": _CRISIS_SPECS[cid]["name"],
            "market_shock_return": _clean_float(float(_CRISIS_SPECS[cid]["shock_ret"]), 4),
            "shielded_total_return": _clean_float(s_ret, 6),
            "shielded_max_drawdown": _clean_float(s_dd, 6),
            "shielded_cancel_toxic_bars": cancel_bars,
            "unshielded_total_return": _clean_float(u_ret, 6),
            "unshielded_max_drawdown": _clean_float(u_dd, 6),
            "drawdown_saved": _clean_float(dd_saved, 6),
            "cancel_shield_effective": protected,
        }

    return {
        "n_crises": len(CANONICAL_SEVEN_CRISES),
        "all_crises_protected": bool(all_shielded_protected),
        "worst_shielded_max_drawdown": _clean_float(worst_shielded_dd, 6),
        "worst_unshielded_max_drawdown": _clean_float(worst_unshielded_dd, 6),
        "crises": crises_out,
    }


def build_maker_rebate_summary(
    starting_capital_usd: float = DEFAULT_STARTING_CAPITAL_USD,
    *,
    venue: Union[str, VenueMakerProfile] = "hyperliquid_vip",
    n_bars: int = 720,
    seed: int = 20261122,
    cfg: Optional[MakerQuoteConfig] = None,
    live: bool = False,
) -> Dict[str, Any]:
    """Build complete institutional Wave 13 Engine #2 certification & benchmark summary.

    Includes:
      - Baseline `$200k` multi-bar backtest + exact markout decomposition.
      - Side-by-side multi-venue comparison (Hyperliquid verified base + all VIP
        unverified rebate tiers: hyperliquid_vip, binance, bybit, okx, intafaced).
      - `1.0x / 1.5x / 2.0x / 3.0x` cost & toxicity stress ladders.
      - Queue-crowding + Almgren-Chriss AUM capacity curve (`$100k -> $250M`).
      - Purged Walk-Forward OOS (with embargo), DSR (`N=320`, `FIRM_SR_SD=0.91`),
        and empirical CSCV PBO.
      - All 7 canonical crypto crisis survival checks (shielded vs unshielded).
      - Mandatory bit-for-bit lookahead shuffling proof.
      - Strict RFC-8259 JSON verification (`allow_nan=False`) + SHA-256 fingerprint.
    """
    require_paper_shadow_mode(live=live)
    start_cap = _require_positive(starting_capital_usd, "starting_capital_usd")
    config = cfg or MakerQuoteConfig()
    primary_profile = get_venue_maker_profile(venue)

    bars = make_synthetic_maker_bars(n_bars=n_bars, seed=seed)

    # 1. Primary baseline backtest
    baseline = run_maker_rebate_backtest(
        bars,
        venue=primary_profile,
        cfg=config,
        starting_capital_usd=start_cap,
        cost_mult=1.0,
        toxicity_mult=1.0,
    )

    # 2. Multi-venue comparison (honest verified base vs unverified VIP rebate tiers)
    venue_comparison: Dict[str, Dict[str, Any]] = {}
    for prof_id, prof in VENUE_MAKER_PROFILES.items():
        if prof_id == primary_profile.profile_id:
            v_res = baseline
        else:
            v_res = run_maker_rebate_backtest(
                bars,
                venue=prof,
                cfg=config,
                starting_capital_usd=start_cap,
                cost_mult=1.0,
                toxicity_mult=1.0,
            )
        venue_comparison[prof_id] = {
            "venue": prof.venue,
            "tier": prof.tier,
            "maker_fee_bp": _clean_float(prof.maker_fee_bp, 4),
            "maker_rebate_bp": _clean_float(prof.maker_rebate_bp, 4),
            "taker_fee_bp": _clean_float(prof.taker_fee_bp, 4),
            "fee_schedule_verified": bool(prof.fee_schedule_verified),
            "funding_interval_h": _clean_float(prof.funding_interval_h, 2),
            "order_path": prof.order_path,
            "net_sharpe": v_res["metrics"]["sharpe"],
            "annualized_return": v_res["metrics"]["annualized_return"],
            "max_drawdown": v_res["metrics"]["max_drawdown"],
            "net_edge_bp": v_res["markout_decomposition"]["net_edge_bp"],
            "net_pnl_usd": v_res["capital"]["net_pnl_usd"],
            "taker_counterfactual_net_pnl_usd": v_res["capital"]["taker_counterfactual_net_pnl_usd"],
        }

    # 3. Cost & Toxicity Stress Matrix (1.0x / 1.5x / 2.0x / 3.0x)
    cost_stress: List[Dict[str, Any]] = []
    for mult in DEFAULT_STRESS_MULTIPLIERS:
        res_m = (
            baseline
            if abs(mult - 1.0) <= 1e-9
            else run_maker_rebate_backtest(
                bars,
                venue=primary_profile,
                cfg=config,
                starting_capital_usd=start_cap,
                cost_mult=mult,
                toxicity_mult=1.0,
            )
        )
        cost_stress.append(
            {
                "cost_mult": _clean_float(mult, 2),
                "toxicity_mult": 1.0,
                "net_pnl_usd": res_m["capital"]["net_pnl_usd"],
                "annualized_return": res_m["metrics"]["annualized_return"],
                "net_sharpe": res_m["metrics"]["sharpe"],
                "max_drawdown": res_m["metrics"]["max_drawdown"],
                "net_edge_bp": res_m["markout_decomposition"]["net_edge_bp"],
            }
        )

    toxicity_stress: List[Dict[str, Any]] = []
    for t_mult in DEFAULT_STRESS_MULTIPLIERS:
        res_t = (
            baseline
            if abs(t_mult - 1.0) <= 1e-9
            else run_maker_rebate_backtest(
                bars,
                venue=primary_profile,
                cfg=config,
                starting_capital_usd=start_cap,
                cost_mult=1.0,
                toxicity_mult=t_mult,
            )
        )
        toxicity_stress.append(
            {
                "cost_mult": 1.0,
                "toxicity_mult": _clean_float(t_mult, 2),
                "net_pnl_usd": res_t["capital"]["net_pnl_usd"],
                "annualized_return": res_t["metrics"]["annualized_return"],
                "net_sharpe": res_t["metrics"]["sharpe"],
                "max_drawdown": res_t["metrics"]["max_drawdown"],
                "adverse_selection_markout_bp": res_t["markout_decomposition"]["adverse_selection_markout_bp"],
                "net_edge_bp": res_t["markout_decomposition"]["net_edge_bp"],
            }
        )

    joint_2x = run_maker_rebate_backtest(
        bars,
        venue=primary_profile,
        cfg=config,
        starting_capital_usd=start_cap,
        cost_mult=2.0,
        toxicity_mult=2.0,
    )

    # 4. Queue-Crowding & Almgren-Chriss Capacity Scaling ($100k -> $250M)
    capacity_scaling = compute_maker_capacity_scaling(baseline, primary_profile)

    # 5. Purged Walk-Forward OOS + DSR + Empirical CSCV PBO
    bar_h_ref = bars[0].bar_hours
    ppy = HOURS_PER_YEAR / bar_h_ref
    purged_wf = compute_purged_walk_forward(
        baseline["bar_returns"], n_splits=5, embargo_bars=6, periods_per_year=ppy
    )
    dsr_report = compute_deflated_sharpe_ratio(
        baseline["bar_returns"],
        periods_per_year=ppy,
        n_trials=FIRM_REGISTRY_TRIALS,
        firm_sr_sd=FIRM_SR_SD,
    )

    # Empirical CSCV PBO across 8 honest parameterizations around default gamma/toxicity
    cscv_grid: Dict[str, List[float]] = {}
    grid_specs = (
        ("g10_kv30_kh26", 10.0, 3.0, 2.6),
        ("g12_kv33_kh29", 12.0, 3.3, 2.9),
        ("g14_kv36_kh32", 14.0, 3.6, 3.2),
        ("g16_kv40_kh36", 16.0, 4.0, 3.6),
        ("g18_kv44_kh40", 18.0, 4.4, 4.0),
        ("g22_kv48_kh44", 22.0, 4.8, 4.4),
        ("g12_kv28_kh38", 12.0, 2.8, 3.8),
        ("g16_kv42_kh28", 16.0, 4.2, 2.8),
    )
    for label, g_val, kv_val, kh_val in grid_specs:
        if (
            abs(g_val - config.gamma) < 1e-9
            and abs(kv_val - config.kappa_vpin_bp) < 1e-9
            and abs(kh_val - config.kappa_hawkes_bp) < 1e-9
        ):
            cscv_grid[label] = list(baseline["bar_returns"])
        else:
            c_alt = MakerQuoteConfig(gamma=g_val, kappa_vpin_bp=kv_val, kappa_hawkes_bp=kh_val)
            r_alt = run_maker_rebate_backtest(
                bars,
                venue=primary_profile,
                cfg=c_alt,
                starting_capital_usd=start_cap,
            )
            cscv_grid[label] = list(r_alt["bar_returns"])
    cscv_pbo = compute_cscv_pbo(cscv_grid, n_blocks=8, periods_per_year=ppy)

    # 6. All 7 Historical Crypto Crises (Shielded vs Unshielded)
    seven_crises = run_seven_crisis_stress(
        venue=primary_profile,
        starting_capital_usd=start_cap,
        cfg=config,
        seed=seed,
    )

    # 7. Mandatory Lookahead Shuffling Proof
    lookahead_audit = run_lookahead_shuffling_test(
        bars,
        venue=primary_profile,
        cfg=config,
        starting_capital_usd=start_cap,
        seed=seed,
    )

    summary: Dict[str, Any] = {
        "schema_version": "apex.micro.maker_rebate_queue_engine.v1",
        "engine": "maker_rebate_queue_engine",
        "wave": "wave13_engine2",
        "execution_mode": EXECUTION_MODE,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "candidate_status": CANDIDATE_STATUS,
        "advisory_only": ADVISORY_ONLY,
        "starting_capital_usd": float(_decimal_money(start_cap)),
        "primary_venue_profile": primary_profile.to_dict(),
        "venue_profiles": {k: v.to_dict() for k, v in VENUE_MAKER_PROFILES.items()},
        "baseline_backtest": {
            "capital": baseline["capital"],
            "metrics": baseline["metrics"],
            "markout_decomposition": baseline["markout_decomposition"],
            "microstructure_telemetry": baseline["microstructure_telemetry"],
            "sharpe_skepticism_flag": baseline["sharpe_skepticism_flag"],
            "result_sha256": baseline["result_sha256"],
        },
        "venue_comparison": venue_comparison,
        "cost_stress_ladder": cost_stress,
        "toxicity_stress_ladder": toxicity_stress,
        "joint_2x_cost_2x_toxicity": {
            "net_pnl_usd": joint_2x["capital"]["net_pnl_usd"],
            "annualized_return": joint_2x["metrics"]["annualized_return"],
            "net_sharpe": joint_2x["metrics"]["sharpe"],
            "max_drawdown": joint_2x["metrics"]["max_drawdown"],
            "net_edge_bp": joint_2x["markout_decomposition"]["net_edge_bp"],
        },
        "capacity_scaling": capacity_scaling,
        "purged_walk_forward_oos": purged_wf,
        "dsr_discipline": dsr_report,
        "cscv_pbo": cscv_pbo,
        "seven_crisis_stress": seven_crises,
        "lookahead_audit": lookahead_audit,
        "governance_invariants": {
            "pure_stdlib_only": True,
            "zero_network_io": True,
            "zero_file_io": True,
            "no_mid_fills": True,
            "no_fantasy_100pct_passive_fills": True,
            "live_flag_raises_permission_error": True,
            "all_fee_schedules_explicitly_unverified": all(
                not p.fee_schedule_verified for p in VENUE_MAKER_PROFILES.values()
            ),
            "vip_fee_schedules_explicitly_unverified": all(
                not p.fee_schedule_verified
                for k, p in VENUE_MAKER_PROFILES.items()
                if k != "hyperliquid"
            ),
            "hl_base_tier_verified": bool(VENUE_MAKER_PROFILES["hyperliquid"].fee_schedule_verified),
        },
    }

    clean = to_json_safe(summary)
    clean["summary_sha256"] = _canonical_sha256(clean)
    json.dumps(clean, allow_nan=False)
    return clean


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

WAVE33_OVERLAY_SCHEMA = "apex.wave33c.maker_rebate_queue_engine.v1"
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


# HL base fee tiers by 14-day weighted volume: (min volume USD, maker bp, taker bp). Weighted volume = perp
# volume + 2 x spot volume (HL counts spot at 2x towards the fee tier). Tier 0 is verified in repo code, the
# rest are flagged unverified in the microstructure clock engine.
_W33_HL_CORE_TIERS = (
    (_W33_N("0"), _W33_N("1.5"), _W33_N("4.5")),
    (_W33_N("5000000"), _W33_N("1.2"), _W33_N("4.0")),
    (_W33_N("25000000"), _W33_N("0.8"), _W33_N("3.5")),
    (_W33_N("100000000"), _W33_N("0.4"), _W33_N("3.0")),
    (_W33_N("500000000"), _W33_N("0"), _W33_N("2.8")),
    (_W33_N("2000000000"), _W33_N("0"), _W33_N("2.6")),
    (_W33_N("7000000000"), _W33_N("0"), _W33_N("2.4")),
)
_W33_HL_SPOT_TIERS = (
    (_W33_N("0"), _W33_N("4.0"), _W33_N("7.0")),
    (_W33_N("5000000"), _W33_N("3.0"), _W33_N("6.0")),
    (_W33_N("25000000"), _W33_N("2.0"), _W33_N("5.0")),
    (_W33_N("100000000"), _W33_N("1.0"), _W33_N("4.0")),
    (_W33_N("500000000"), _W33_N("0"), _W33_N("3.5")),
    (_W33_N("2000000000"), _W33_N("0"), _W33_N("3.0")),
    (_W33_N("7000000000"), _W33_N("0"), _W33_N("2.5")),
)
_W33_GROWTH_SCALE = _W33_N("0.1")  # HIP-3 growth mode removes 90 % of the fee
_W33_SPOT_VOLUME_WEIGHT = _W33_N("2")
_W33_MARKET_CLASSES = ("CORE_PERP", "HIP3_STANDARD", "HIP3_GROWTH", "SPOT")


def _w33_fee_schedule(profile, reasons):
    """Exact HL fee schedule (`fee_profile`: `market_class`, `perp_14d_vol_usd`, `spot_14d_vol_usd`) ->
    dict with maker / taker bp, the weighted volume, and how much SPOT-only volume reaches the next tier
    (spot counts 2x). HIP-3 standard is 2x the core tier, growth mode takes 90 % off that."""
    market = _w33_get(profile, "market_class")
    market = market.strip().upper() if isinstance(market, str) else None
    perp = _w33_opt(profile, "perp_14d_vol_usd", _W33_ZERO)
    spot = _w33_opt(profile, "spot_14d_vol_usd", _W33_ZERO)
    if market not in _W33_MARKET_CLASSES or perp is None or spot is None or perp < _W33_ZERO or spot < _W33_ZERO:
        reasons.append("W33_INVALID_FEE_PROFILE")
        return None
    weighted = perp + _W33_SPOT_VOLUME_WEIGHT * spot
    table = _W33_HL_SPOT_TIERS if market == "SPOT" else _W33_HL_CORE_TIERS
    index = max(i for i, row in enumerate(table) if weighted >= row[0])
    _floor, maker, taker = table[index]
    if market in ("HIP3_STANDARD", "HIP3_GROWTH"):
        maker, taker = (maker * 2 if maker > _W33_ZERO else maker), taker * 2
        if market == "HIP3_GROWTH":
            maker, taker = (maker * _W33_GROWTH_SCALE if maker > _W33_ZERO else maker), taker * _W33_GROWTH_SCALE
    next_floor = table[index + 1][0] if index + 1 < len(table) else None
    return {
        "market_class": market,
        "tier_index": index,
        "weighted_14d_vol_usd": weighted,
        "maker_fee_bp": maker,
        "taker_fee_bp": taker,
        "spot_only_volume_to_next_tier_usd": None if next_floor is None else (next_floor - weighted) / _W33_SPOT_VOLUME_WEIGHT,
    }


def apply_wave33_infra_overlay(signal, context=None, *, strict=False, max_age_ms=_W33_MAX_AGE_MS):
    """Opt-in Wave 33 overlay for a `PostOnlyQuoteDecision`. Pure and advisory: returns a decision record (it
    never mutates `signal` and places nothing).

    `context` keys (optional; bad blocks fail closed, missing ones only under `strict`):
      * `fee_profile`: exact HL fee schedule. HIP-3 growth mode applies the 90 % discount, spot volume counts 2x
        towards the 14-day tier and the record reports the spot-only volume that reaches the next tier;
      * `cancel_priority`: HL cancel-priority free-cancel option (`capture` in [0, 1], `adverse_bp` >= 0). The quote
        keeps the toxic fills the cancel does not dodge: net edge = half spread - maker fee - adverse x (1 - capture);
        a non-positive net edge vetoes the quote;
      * `o4`, `venue`, `flash_lender`, `flash_fee_bp`: O4 / Drift / Kamino 0 bp safety vetoes.
    A decision with no active side, `reduce_only=True` or an exit `action` (HALT, FLATTEN, ...) is never gated."""
    max_age_ms = _w33_check_age(max_age_ms)
    ctx = {} if context is None else context
    symbol = _w33_symbol(signal, ctx)
    idle = _w33_get(signal, "bid_active") is False and _w33_get(signal, "ask_active") is False
    if idle or _w33_risk_reducing(ctx):
        return _w33_result("maker_rebate_queue_engine", symbol, True, (), _W33_ONE, {})
    now_ms = _w33_ts(_w33_get(ctx, "now_ms"))
    reasons = _w33_safety_vetoes(ctx, symbol, now_ms, max_age_ms, strict)
    comps = {}
    profile = _w33_get(ctx, "fee_profile")
    schedule = None
    if profile is not None:
        schedule = _w33_fee_schedule(profile, reasons)
    elif strict:
        reasons.append("W33_MISSING_FEE_PROFILE")
    comps["fee_schedule"] = schedule
    cancel = _w33_block(ctx, "cancel_priority", now_ms, max_age_ms, strict, reasons)
    if cancel is not None and schedule is not None:
        capture = _w33_val(_w33_get(cancel, "capture"))
        adverse = _w33_val(_w33_get(cancel, "adverse_bp"))
        half = _w33_val(_w33_get(signal, "optimal_half_spread_bp"))
        if capture is None or adverse is None or half is None or not (_W33_ZERO <= capture <= _W33_ONE) or adverse < _W33_ZERO:
            reasons.append("W33_INVALID_CANCEL_PRIORITY")
        else:
            net = half - schedule["maker_fee_bp"] - adverse * (_W33_ONE - capture)
            comps["cancel_priority"] = {"capture": capture, "free_cancel_value_bp": adverse * capture, "net_edge_bp": net}
            if net <= _W33_ZERO:
                reasons.append("W33_MAKER_NET_EDGE_NOT_POSITIVE")
    return _w33_result("maker_rebate_queue_engine", symbol, False, reasons, _W33_ONE, comps)
