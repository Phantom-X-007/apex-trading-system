"""APEX Wave 10 Alpha Engine #3 — LST/LRT & Yield-Curve Peg-Dislocation Arbitrage.

================================================================================
FORMAL MATHEMATICAL SPECIFICATION (docs/GROUND_TRUTH.md §0, §1, §2, §6)
================================================================================

1. Economic Mechanism & Scope
   Captures mechanical secondary-market discounts (and permitted premia) on
   liquid staking/restaking tokens and yield-bearing collateral (`wstETH/ETH`,
   `jitoSOL/SOL`, `sUSDe/USDe`, `USDY/USDC`) relative to deterministic protocol
   redemption NAV, hedged delta-neutral where applicable.
   Strictly offline, pure Python stdlib only, zero network calls, zero live
   execution paths (`EXECUTION_MODE = "PAPER_SHADOW_ONLY"`,
   `LIVE_ORDER_CAPABLE = False`).

2. Clock Domains & Causal Integrity
   - Explicit UTC ms timestamps: `event_ts_ms`, `arrival_ts_ms >= event_ts_ms`,
     and `decision_ts_ms`.
   - Fail-closed on unarrived data (`arrival_ts_ms > decision_ts_ms`), stale
     quotes (`decision_ts_ms - event_ts_ms > max_staleness_ms`), NaN/Inf,
     non-positive prices/NAV, negative queue days, or crossed books.
   - Causal depeg widening velocity is computed from bar `t-1` to `t` only:
       depeg_bp(t) = |(mid(t) / NAV(t)) - 1| * 1e4
       v_causal(t) = max(0, (depeg_bp(t) - depeg_bp(t-1)) / dt_hours)

3. Exact Peg-Dislocation & Friction Deduction (Zero Mid Fills)
   Let `NAV` be deterministic protocol redemption exchange rate, `bid < ask` the
   secondary-market quotes, `mid = 0.5 * (bid + ask)`, and `half_spread_bp =
   ((ask - bid) / (ask + bid)) * 1e4`.
   For a secondary-market discount (`ask < NAV`, buy secondary -> redeem/converge):
     - Gross reference discount (bp):
         D_gross_bp = ((NAV - mid) / mid) * 1e4
     - Executable secondary + hedge friction (bp, zero mid fills):
         C_dex_bp   = (half_spread_bp + dex_fee_bp + swap_impact_bp) * cost_mult
         C_perp_bp  = 2 * (perp_half_spread_bp + perp_fee_bp) * cost_mult   (if hedged)
         C_prot_bp  = protocol_redeem_fee_bp
         C_gas_bp   = ((gas_usd + bridge_fee_usd) / notional_ref_usd) * 1e4 * cost_mult
         C_exec_bp  = C_dex_bp + C_perp_bp + C_prot_bp + C_gas_bp
     - Unstaking Queue Carry Latency Deduction (bp):
         C_queue_bp = (queue_days / 365) * max(0, queue_funding_rate_apr) * 1e4
         C_fdrag_bp = (queue_days / 365) * max(0, -perp_funding_apr) * 1e4
         (Positive perp funding during queue is conservatively NOT relied upon
          above `positive_funding_credit_mult = 0.0` by default to keep hurdle strict.)
     - Protocol Credit-Score Haircut & Incomplete-Telemetry Conservative Cap:
         * Complete credit telemetry (`credit_score`, `collateral_backing_ratio`,
           `tvl_usd`, `depeg_velocity_bp_per_h` all present & finite):
             H_credit_bp = max(0, (100 - credit_score) / 100) * max_credit_haircut_bp
             w_cap       = max_position_weight
         * Incomplete credit telemetry (any field missing):
             H_credit_bp = max(incomplete_credit_haircut_bp, partial_haircut)
             w_cap       = max_position_weight * incomplete_credit_weight_cap_mult
         * Hard Solvency / Death-Spiral Vetoes (unconditional flat `w = 0`):
             - `credit_score < min_credit_score`
             - `collateral_backing_ratio < min_backing_ratio`
             - `max(reported_vel, v_causal) > max_depeg_velocity_bp_per_h`
             - `tvl_usd < min_tvl_usd`
             - `ask < 0.70 * NAV` (severe collapse floor)
     - Net Dislocation Edge & Margin-Adjusted ROE:
         E_net_bp  = D_gross_bp - C_exec_bp - C_queue_bp - C_fdrag_bp - H_credit_bp
         K         = 1 + perp_margin_req
         ROE_net   = ((E_net_bp * 1e-4) / K) * (365 / max(queue_days, min_settlement_days))
   Entry accepted iff `E_net_bp >= min_net_edge_bp` and `ROE_net >= min_roe_ann`.
================================================================================
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_CEILING, localcontext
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
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
CANDIDATE_STATUS: str = "UNREGISTERED_RESEARCH_CANDIDATE"
ADVISORY_ONLY: bool = True

FIRM_REGISTRY_TRIALS: int = REGISTRY_TRIALS
FIRM_SR_SD: float = 0.91
EULER_GAMMA: float = 0.5772156649015329
DAYS_PER_YEAR: float = 365.0
MIN_ORDER_USD_DEFAULT: float = 10.0

CANONICAL_LST_PAIRS: Tuple[str, ...] = (
    "wstETH/ETH",
    "jitoSOL/SOL",
    "sUSDe/USDe",
    "USDY/USDC",
)


# ---------------------------------------------------------------------------
# Pure Helpers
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
    periods_per_year: float = DAYS_PER_YEAR,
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
class LstPegBar:
    """Single closed-bar LST/LRT or yield-bearing peg-dislocation snapshot."""

    event_ts_ms: int
    arrival_ts_ms: int
    pair: str                        # e.g. "wstETH/ETH", "jitoSOL/SOL", "sUSDe/USDe", "USDY/USDC"
    market_bid: float                # Secondary market bid (underlying per 1 LST)
    market_ask: float                # Secondary market ask (underlying per 1 LST)
    redemption_nav: float            # Deterministic protocol redemption ratio (underlying per 1 LST)
    queue_days: float                # Unstaking / redemption queue latency in days
    queue_funding_rate_apr: float    # Opportunity/funding carry rate during unstaking queue (APR)
    perp_funding_apr: float = 0.05   # Underlying perp hedge annualized funding (positive = short receives)
    dex_fee_bp: float = 5.0          # DEX pool / CEX swap fee (bp)
    swap_impact_bp: float = 4.0      # AMM / L2 swap impact (bp)
    perp_fee_bp: float = 4.5         # Perp hedge taker fee (Hyperliquid base 4.5 bp)
    perp_half_spread_bp: float = 2.0 # Perp hedge half-spread (bp)
    protocol_redeem_fee_bp: float = 1.0
    gas_usd: float = 8.0             # On-chain gas cost (USD)
    bridge_fee_usd: float = 4.0      # Cross-chain bridge cost (USD)
    available_depth_usd: float = 250_000.0
    credit_score: Optional[float] = 90.0            # 0..100; None triggers conservative cap/haircut!
    collateral_backing_ratio: Optional[float] = 1.0 # 1.0 = fully backed; None = incomplete telemetry
    tvl_usd: Optional[float] = 500_000_000.0
    depeg_velocity_bp_per_h: Optional[float] = 0.0
    requires_perp_hedge: bool = True
    bar_hours: float = 24.0


@dataclass(frozen=True)
class LstPegConfig:
    """Configuration for LST/LRT & Yield-Curve Peg-Dislocation Arb."""

    execution_mode: str = EXECUTION_MODE
    live_order_capable: bool = LIVE_ORDER_CAPABLE
    notional_ref_usd: float = 20_000.0
    perp_margin_req: float = 0.20
    cost_mult: float = 1.0
    min_net_edge_bp: float = 12.0
    min_roe_ann: float = 0.06
    roe_scale_ann: float = 0.30
    min_settlement_days: float = 0.25             # Floor to avoid divide-by-zero on instant redemption
    allow_premium_arb: bool = False               # Conservative default: discount-to-redeem only
    min_credit_score: float = 55.0
    min_backing_ratio: float = 0.97
    min_tvl_usd: float = 25_000_000.0
    max_depeg_velocity_bp_per_h: float = 150.0
    max_credit_haircut_bp: float = 200.0          # At credit_score=0 -> 200 bp; at 90 -> 20 bp
    incomplete_credit_haircut_bp: float = 150.0   # Conservative haircut when telemetry incomplete
    incomplete_credit_weight_cap_mult: float = 0.25  # Cap weight to 25% of max if telemetry incomplete
    max_position_weight: float = 0.15
    max_spread_bp: float = 50.0
    max_staleness_ms: int = 3_600_000
    max_depth_participation: float = 0.25
    min_order_usd: float = MIN_ORDER_USD_DEFAULT
    lot_size: float = 0.001
    solvency_cooldown_bars: int = 4

    def __post_init__(self) -> None:
        if self.execution_mode != EXECUTION_MODE:
            raise ValueError(f"Fail-closed: execution_mode must be {EXECUTION_MODE!r}, got {self.execution_mode!r}")
        if self.live_order_capable is not False:
            raise ValueError("Fail-closed: live_order_capable must be False")
        if self.notional_ref_usd <= 0.0 or self.cost_mult <= 0.0:
            raise ValueError("notional_ref_usd and cost_mult must be > 0")
        if not (0.0 < self.incomplete_credit_weight_cap_mult <= 1.0):
            raise ValueError("incomplete_credit_weight_cap_mult must be in (0, 1]")
        if not (0.0 < self.max_position_weight <= 1.0):
            raise ValueError("max_position_weight must be in (0, 1]")


@dataclass(frozen=True)
class LstPegSignal:
    """Strictly causal per-bar output of the LST/LRT Peg-Dislocation Arb Engine."""

    event_ts_ms: int
    decision_ts_ms: int
    pair: str
    action: str
    direction: int
    target_weight: float
    gross_dislocation_bp: float
    exec_cost_bp: float
    gas_bridge_bp: float
    queue_carry_cost_bp: float
    perp_funding_drag_bp: float
    credit_haircut_bp: float
    net_edge_bp: float
    net_roe_ann: float
    credit_telemetry_complete: bool
    effective_weight_cap: float
    causal_depeg_velocity_bp_per_h: float
    execution_mode: str = EXECUTION_MODE
    live_order_capable: bool = LIVE_ORDER_CAPABLE

    def to_dict(self) -> Dict[str, Any]:
        return {
            "event_ts_ms": int(self.event_ts_ms),
            "decision_ts_ms": int(self.decision_ts_ms),
            "pair": self.pair,
            "action": self.action,
            "direction": int(self.direction),
            "target_weight": _clean_float(self.target_weight, 6),
            "gross_dislocation_bp": _clean_float(self.gross_dislocation_bp, 4),
            "exec_cost_bp": _clean_float(self.exec_cost_bp, 4),
            "gas_bridge_bp": _clean_float(self.gas_bridge_bp, 4),
            "queue_carry_cost_bp": _clean_float(self.queue_carry_cost_bp, 4),
            "perp_funding_drag_bp": _clean_float(self.perp_funding_drag_bp, 4),
            "credit_haircut_bp": _clean_float(self.credit_haircut_bp, 4),
            "net_edge_bp": _clean_float(self.net_edge_bp, 4),
            "net_roe_ann": _clean_float(self.net_roe_ann, 6),
            "credit_telemetry_complete": bool(self.credit_telemetry_complete),
            "effective_weight_cap": _clean_float(self.effective_weight_cap, 6),
            "causal_depeg_velocity_bp_per_h": _clean_float(self.causal_depeg_velocity_bp_per_h, 4),
            "execution_mode": self.execution_mode,
            "live_order_capable": bool(self.live_order_capable),
        }


# ---------------------------------------------------------------------------
# Pure Signal Functions
# ---------------------------------------------------------------------------
def _reject_lst_signal(
    bar: LstPegBar,
    decision_ts_ms: int,
    action: str,
    credit_complete: bool = False,
    weight_cap: float = 0.0,
    causal_vel: float = 0.0,
) -> LstPegSignal:
    ev_ts = int(bar.event_ts_ms) if isinstance(bar.event_ts_ms, int) and not isinstance(bar.event_ts_ms, bool) else 0
    return LstPegSignal(
        event_ts_ms=ev_ts,
        decision_ts_ms=int(decision_ts_ms),
        pair=str(bar.pair),
        action=action,
        direction=0,
        target_weight=0.0,
        gross_dislocation_bp=0.0,
        exec_cost_bp=0.0,
        gas_bridge_bp=0.0,
        queue_carry_cost_bp=0.0,
        perp_funding_drag_bp=0.0,
        credit_haircut_bp=0.0,
        net_edge_bp=0.0,
        net_roe_ann=0.0,
        credit_telemetry_complete=credit_complete,
        effective_weight_cap=_clean_float(weight_cap, 6),
        causal_depeg_velocity_bp_per_h=_clean_float(causal_vel, 4),
    )


def compute_lst_peg_signal_bar(
    bar: LstPegBar,
    decision_ts_ms: int,
    cfg: LstPegConfig,
    prev_depeg_bp: Optional[float] = None,
    cooldown_remaining: int = 0,
) -> Tuple[LstPegSignal, Optional[float], int]:
    """Pure single-bar causal LST/LRT & yield-curve peg-dislocation evaluator.

    Returns `(signal, current_depeg_bp, next_cooldown_remaining)`.
    """
    # 1. Fail-closed timestamp & arrival checks
    if (
        not isinstance(bar.event_ts_ms, int)
        or not isinstance(bar.arrival_ts_ms, int)
        or isinstance(bar.event_ts_ms, bool)
        or isinstance(bar.arrival_ts_ms, bool)
        or bar.event_ts_ms <= 0
        or bar.arrival_ts_ms < bar.event_ts_ms
    ):
        return _reject_lst_signal(bar, decision_ts_ms, "REJECT_INVALID_TIMESTAMP"), prev_depeg_bp, cooldown_remaining

    if bar.arrival_ts_ms > decision_ts_ms:
        return _reject_lst_signal(bar, decision_ts_ms, "REJECT_UNARRIVED"), prev_depeg_bp, cooldown_remaining

    if (decision_ts_ms - bar.event_ts_ms) > cfg.max_staleness_ms:
        return _reject_lst_signal(bar, decision_ts_ms, "REJECT_STALE"), prev_depeg_bp, cooldown_remaining

    # 2. Fail-closed numeric market checks
    strict_pos = (bar.market_bid, bar.market_ask, bar.redemption_nav, bar.available_depth_usd, bar.bar_hours)
    if any((not _is_finite_number(v)) or float(v) <= 0.0 for v in strict_pos):
        return _reject_lst_signal(bar, decision_ts_ms, "REJECT_INVALID"), prev_depeg_bp, cooldown_remaining

    non_neg = (
        bar.queue_days,
        bar.dex_fee_bp,
        bar.swap_impact_bp,
        bar.perp_fee_bp,
        bar.perp_half_spread_bp,
        bar.protocol_redeem_fee_bp,
        bar.gas_usd,
        bar.bridge_fee_usd,
    )
    if any((not _is_finite_number(v)) or float(v) < 0.0 for v in non_neg):
        return _reject_lst_signal(bar, decision_ts_ms, "REJECT_INVALID"), prev_depeg_bp, cooldown_remaining

    if not _is_finite_number(bar.queue_funding_rate_apr) or not _is_finite_number(bar.perp_funding_apr):
        return _reject_lst_signal(bar, decision_ts_ms, "REJECT_INVALID"), prev_depeg_bp, cooldown_remaining

    if bar.market_bid >= bar.market_ask:
        return _reject_lst_signal(bar, decision_ts_ms, "REJECT_CROSSED_BOOK"), prev_depeg_bp, cooldown_remaining

    # Optional credit telemetry finiteness check (None is allowed -> triggers conservative cap; NaN/Inf fails closed!)
    opt_credit = (bar.credit_score, bar.collateral_backing_ratio, bar.tvl_usd, bar.depeg_velocity_bp_per_h)
    for field_val in opt_credit:
        if field_val is not None and not _is_finite_number(field_val):
            return _reject_lst_signal(bar, decision_ts_ms, "REJECT_INVALID_CREDIT"), prev_depeg_bp, cooldown_remaining

    credit_complete = all(v is not None for v in opt_credit)

    # 3. Reference mid, spread & causal depeg widening velocity
    mid_px = 0.5 * (bar.market_bid + bar.market_ask)
    half_spread_bp = ((bar.market_ask - bar.market_bid) / (bar.market_ask + bar.market_bid)) * 1e4
    current_depeg_bp = abs((mid_px / bar.redemption_nav) - 1.0) * 1e4

    dt_h = max(float(bar.bar_hours), 1e-3)
    causal_vel = (
        max(0.0, (current_depeg_bp - prev_depeg_bp) / dt_h)
        if prev_depeg_bp is not None
        else 0.0
    )
    eff_vel = max(causal_vel, abs(float(bar.depeg_velocity_bp_per_h))) if bar.depeg_velocity_bp_per_h is not None else causal_vel

    # 4. Hard solvency / death-spiral vetoes
    if bar.market_ask < 0.70 * bar.redemption_nav:
        return _reject_lst_signal(bar, decision_ts_ms, "VETO_SEVERE_COLLAPSE", credit_complete, 0.0, causal_vel), current_depeg_bp, cfg.solvency_cooldown_bars
    if bar.credit_score is not None and float(bar.credit_score) < cfg.min_credit_score:
        return _reject_lst_signal(bar, decision_ts_ms, "VETO_CREDIT_SCORE", credit_complete, 0.0, causal_vel), current_depeg_bp, cfg.solvency_cooldown_bars
    if bar.collateral_backing_ratio is not None and float(bar.collateral_backing_ratio) < cfg.min_backing_ratio:
        return _reject_lst_signal(bar, decision_ts_ms, "VETO_BACKING_BREACH", credit_complete, 0.0, causal_vel), current_depeg_bp, cfg.solvency_cooldown_bars
    if bar.tvl_usd is not None and float(bar.tvl_usd) < cfg.min_tvl_usd:
        return _reject_lst_signal(bar, decision_ts_ms, "VETO_LOW_TVL", credit_complete, 0.0, causal_vel), current_depeg_bp, cfg.solvency_cooldown_bars
    if eff_vel > cfg.max_depeg_velocity_bp_per_h:
        return _reject_lst_signal(bar, decision_ts_ms, "VETO_DEPEG_VELOCITY", credit_complete, 0.0, causal_vel), current_depeg_bp, cfg.solvency_cooldown_bars

    if cooldown_remaining > 0:
        return _reject_lst_signal(bar, decision_ts_ms, "VETO_COOLDOWN", credit_complete, 0.0, causal_vel), current_depeg_bp, cooldown_remaining - 1

    if 2.0 * half_spread_bp > cfg.max_spread_bp:
        return _reject_lst_signal(bar, decision_ts_ms, "REJECT_SPREAD", credit_complete, 0.0, causal_vel), current_depeg_bp, 0

    # 5. Credit-score haircut & conservative incomplete-telemetry cap
    if credit_complete and bar.credit_score is not None:
        clamped_score = min(100.0, max(0.0, float(bar.credit_score)))
        credit_haircut_bp = ((100.0 - clamped_score) / 100.0) * cfg.max_credit_haircut_bp
        effective_weight_cap = cfg.max_position_weight
    else:
        partial_haircut = (
            ((100.0 - min(100.0, max(0.0, float(bar.credit_score)))) / 100.0) * cfg.max_credit_haircut_bp
            if bar.credit_score is not None
            else cfg.incomplete_credit_haircut_bp
        )
        credit_haircut_bp = max(cfg.incomplete_credit_haircut_bp, partial_haircut)
        effective_weight_cap = cfg.max_position_weight * cfg.incomplete_credit_weight_cap_mult

    # 6. Dislocation, execution frictions, unstaking queue carry latency & ROE
    # Discount direction (+1): buy discounted LST on secondary, redeem at NAV (or converge)
    raw_disc_bp = ((bar.redemption_nav - mid_px) / mid_px) * 1e4
    raw_prem_bp = ((mid_px - bar.redemption_nav) / bar.redemption_nav) * 1e4

    if raw_disc_bp >= 0.0:
        direction = 1
        gross_dislocation_bp = raw_disc_bp
    elif cfg.allow_premium_arb and raw_prem_bp > 0.0:
        direction = -1
        gross_dislocation_bp = raw_prem_bp
    else:
        direction = 0
        gross_dislocation_bp = raw_disc_bp

    dex_swap_bp = (half_spread_bp + float(bar.dex_fee_bp) + float(bar.swap_impact_bp)) * cfg.cost_mult
    perp_hedge_bp = (
        2.0 * (float(bar.perp_half_spread_bp) + float(bar.perp_fee_bp)) * cfg.cost_mult
        if bar.requires_perp_hedge
        else 0.0
    )
    protocol_fee_bp = float(bar.protocol_redeem_fee_bp)
    gas_bridge_bp = ((float(bar.gas_usd) + float(bar.bridge_fee_usd)) / cfg.notional_ref_usd) * 1e4 * cfg.cost_mult
    exec_cost_bp = dex_swap_bp + perp_hedge_bp + protocol_fee_bp + gas_bridge_bp

    # Explicit unstaking queue carry latency deduction (`queue_days * funding_rate`)
    queue_carry_cost_bp = (float(bar.queue_days) / DAYS_PER_YEAR) * max(0.0, float(bar.queue_funding_rate_apr)) * 1e4
    # Perp hedge funding drag when short perp must pay negative funding during queue
    perp_funding_drag_bp = (
        (float(bar.queue_days) / DAYS_PER_YEAR) * max(0.0, -float(bar.perp_funding_apr)) * 1e4
        if (bar.requires_perp_hedge and direction > 0)
        else (
            (float(bar.queue_days) / DAYS_PER_YEAR) * max(0.0, float(bar.perp_funding_apr)) * 1e4
            if (bar.requires_perp_hedge and direction < 0)
            else 0.0
        )
    )

    net_edge_bp = gross_dislocation_bp - exec_cost_bp - queue_carry_cost_bp - perp_funding_drag_bp - credit_haircut_bp
    capital_factor = 1.0 + (cfg.perp_margin_req if bar.requires_perp_hedge else 0.0)
    eff_days = max(float(bar.queue_days), cfg.min_settlement_days)
    net_roe_ann = ((net_edge_bp * 1e-4) / capital_factor) * (DAYS_PER_YEAR / eff_days)

    if direction != 0 and net_edge_bp >= cfg.min_net_edge_bp and net_roe_ann >= cfg.min_roe_ann:
        scale = min(1.0, max(0.25, net_roe_ann / max(cfg.roe_scale_ann, 1e-6)))
        target_weight = float(direction) * effective_weight_cap * scale
        action = "ARB_DISCOUNT_REDEEM" if direction > 0 else "ARB_PREMIUM_MINT"
    else:
        direction = 0
        target_weight = 0.0
        action = "NO_EDGE"

    return LstPegSignal(
        event_ts_ms=bar.event_ts_ms,
        decision_ts_ms=decision_ts_ms,
        pair=bar.pair,
        action=action,
        direction=direction,
        target_weight=_clean_float(target_weight, 6),
        gross_dislocation_bp=gross_dislocation_bp,
        exec_cost_bp=exec_cost_bp,
        gas_bridge_bp=gas_bridge_bp,
        queue_carry_cost_bp=queue_carry_cost_bp,
        perp_funding_drag_bp=perp_funding_drag_bp,
        credit_haircut_bp=credit_haircut_bp,
        net_edge_bp=net_edge_bp,
        net_roe_ann=net_roe_ann,
        credit_telemetry_complete=credit_complete,
        effective_weight_cap=effective_weight_cap,
        causal_depeg_velocity_bp_per_h=causal_vel,
    ), current_depeg_bp, 0


def generate_lst_peg_signals(
    bars: Sequence[LstPegBar],
    cfg: Optional[LstPegConfig] = None,
    decision_ts_series: Optional[Sequence[int]] = None,
) -> List[LstPegSignal]:
    """Generate strictly causal LST/LRT peg-dislocation signals bar by bar."""
    config = cfg or LstPegConfig()
    if decision_ts_series is not None and len(decision_ts_series) != len(bars):
        raise ValueError("decision_ts_series length must match bars length")

    signals: List[LstPegSignal] = []
    prev_depeg_bp: Optional[float] = None
    cooldown = 0
    prev_event_ts = -1

    for idx, bar in enumerate(bars):
        dec_ts = int(decision_ts_series[idx]) if decision_ts_series is not None else int(bar.arrival_ts_ms)
        if isinstance(bar.event_ts_ms, int) and not isinstance(bar.event_ts_ms, bool) and prev_event_ts > 0 and bar.event_ts_ms < prev_event_ts:
            signals.append(_reject_lst_signal(bar, dec_ts, "REJECT_NON_MONOTONIC_TS"))
            continue

        sig, prev_depeg_bp, cooldown = compute_lst_peg_signal_bar(
            bar=bar,
            decision_ts_ms=dec_ts,
            cfg=config,
            prev_depeg_bp=prev_depeg_bp,
            cooldown_remaining=cooldown,
        )
        signals.append(sig)
        if isinstance(bar.event_ts_ms, int) and not isinstance(bar.event_ts_ms, bool) and bar.event_ts_ms > prev_event_ts:
            prev_event_ts = bar.event_ts_ms

    return signals


# ---------------------------------------------------------------------------
# Offline Execution-Realistic Backtest
# ---------------------------------------------------------------------------
def backtest_lst_peg_arb(
    bars: Sequence[LstPegBar],
    cfg: Optional[LstPegConfig] = None,
    initial_equity_usd: float = 100_000.0,
    decision_ts_series: Optional[Sequence[int]] = None,
) -> Dict[str, Any]:
    """Offline delta-neutral LST/LRT peg-arb backtest with swap impact, gas/bridge, queue carry & partial fills."""
    config = cfg or LstPegConfig()
    if initial_equity_usd <= 0.0 or not math.isfinite(initial_equity_usd):
        raise ValueError("initial_equity_usd must be finite > 0")

    signals = generate_lst_peg_signals(bars, config, decision_ts_series=decision_ts_series)

    gross_returns: List[float] = []
    net_returns: List[float] = []
    held_weights: List[float] = []
    executed_weights: List[float] = []

    equity = float(initial_equity_usd)
    exec_w = 0.0
    total_trades = 0
    total_turnover = 0.0
    partial_fills = 0
    rejected_orders = 0
    cost_breakdown = {
        "dex_swap_cost": 0.0,
        "perp_hedge_cost": 0.0,
        "gas_bridge_cost": 0.0,
        "queue_carry_cost": 0.0,
        "perp_funding_pnl": 0.0,
    }

    for t, (bar, sig) in enumerate(zip(bars, signals)):
        held_w = exec_w
        held_weights.append(_clean_float(held_w, 6))

        bar_gross = 0.0
        bar_queue_carry = 0.0
        bar_funding_pnl = 0.0

        # 1. Realize delta-neutral peg convergence & carry over (t-1, t]
        if t > 0 and abs(held_w) > 1e-12:
            prev_bar = bars[t - 1]
            valid_mtm = (
                _is_finite_number(prev_bar.market_bid) and _is_finite_number(prev_bar.market_ask)
                and _is_finite_number(bar.market_bid) and _is_finite_number(bar.market_ask)
                and prev_bar.market_bid > 0.0 and bar.market_bid > 0.0
                and _is_finite_number(prev_bar.redemption_nav) and _is_finite_number(bar.redemption_nav)
                and prev_bar.redemption_nav > 0.0 and bar.redemption_nav > 0.0
            )
            if valid_mtm:
                m0 = 0.5 * (prev_bar.market_bid + prev_bar.market_ask)
                m1 = 0.5 * (bar.market_bid + bar.market_ask)
                dt_days = max(float(bar.bar_hours) / 24.0, 1e-6) if _is_finite_number(bar.bar_hours) and bar.bar_hours > 0 else 1.0

                # Delta-neutral peg return: ratio convergence + staking NAV accrual
                ratio_ret = (m1 - m0) / m0
                # Underlying perp hedge funding (short perp receives positive funding when held_w > 0)
                if bar.requires_perp_hedge and _is_finite_number(bar.perp_funding_apr):
                    bar_funding_pnl = held_w * float(bar.perp_funding_apr) * (dt_days / DAYS_PER_YEAR)
                if _is_finite_number(bar.queue_funding_rate_apr):
                    bar_queue_carry = abs(held_w) * max(0.0, float(bar.queue_funding_rate_apr)) * (dt_days / DAYS_PER_YEAR)

                bar_gross = held_w * ratio_ret + bar_funding_pnl

        # 2. Execute rebalance at bar `t` close
        desired_w = sig.target_weight
        delta_w = desired_w - held_w
        bar_dex_cost = 0.0
        bar_perp_cost = 0.0
        bar_gas_cost = 0.0

        if abs(delta_w) > 1e-9:
            is_reduction = abs(desired_w) < abs(held_w) and (desired_w * held_w >= 0.0)
            valid_book = (
                _is_finite_number(bar.market_bid) and _is_finite_number(bar.market_ask)
                and bar.market_bid > 0.0 and bar.market_ask > bar.market_bid
                and _is_finite_number(bar.available_depth_usd) and bar.available_depth_usd > 0.0
            )
            if not valid_book:
                if not is_reduction:
                    rejected_orders += 1
                    delta_w = 0.0
                else:
                    bar_dex_cost = abs(delta_w) * 0.005 * config.cost_mult
                    exec_w = desired_w
                    total_turnover += abs(delta_w)
                    total_trades += 1
            else:
                req_usd = abs(delta_w) * max(equity, 1.0)
                max_fill_usd = config.max_depth_participation * float(bar.available_depth_usd)
                if req_usd > max_fill_usd and not is_reduction:
                    fill_usd = max_fill_usd
                    partial_fills += 1
                else:
                    fill_usd = req_usd

                exec_px = bar.market_ask if delta_w > 0 else bar.market_bid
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
                    turn = abs(actual_delta)
                    hs_bp = ((bar.market_ask - bar.market_bid) / (bar.market_ask + bar.market_bid)) * 1e4

                    bar_dex_cost = turn * ((hs_bp + float(bar.dex_fee_bp) + float(bar.swap_impact_bp) + 0.5 * float(bar.protocol_redeem_fee_bp)) * 1e-4) * config.cost_mult
                    if bar.requires_perp_hedge:
                        bar_perp_cost = turn * ((float(bar.perp_half_spread_bp) + float(bar.perp_fee_bp)) * 1e-4) * config.cost_mult
                    bar_gas_cost = ((float(bar.gas_usd) + float(bar.bridge_fee_usd)) / max(equity, 1.0)) * config.cost_mult

                    exec_w = held_w + actual_delta
                    if abs(exec_w) < 1e-12:
                        exec_w = 0.0
                    total_turnover += turn
                    total_trades += 1

        executed_weights.append(_clean_float(exec_w, 6))
        bar_net = bar_gross - (bar_dex_cost + bar_perp_cost + bar_gas_cost + bar_queue_carry)
        equity *= max(1e-6, 1.0 + bar_net)

        gross_returns.append(_clean_float(bar_gross, 8))
        net_returns.append(_clean_float(bar_net, 8))

        cost_breakdown["dex_swap_cost"] += bar_dex_cost
        cost_breakdown["perp_hedge_cost"] += bar_perp_cost
        cost_breakdown["gas_bridge_cost"] += bar_gas_cost
        cost_breakdown["queue_carry_cost"] += bar_queue_carry
        cost_breakdown["perp_funding_pnl"] += bar_funding_pnl

    bar_h = float(bars[0].bar_hours) if bars and _is_finite_number(bars[0].bar_hours) and bars[0].bar_hours > 0 else 24.0
    periods_per_year = (DAYS_PER_YEAR * 24.0) / bar_h

    return {
        "engine": "lst_peg_yield_arb",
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
        "partial_fills": int(partial_fills),
        "rejected_orders": int(rejected_orders),
        "final_equity_usd": _clean_float(equity, 2),
        "cost_breakdown": {k: _clean_float(v, 8) for k, v in cost_breakdown.items()},
        "signals_summary": {
            "total_bars": len(signals),
            "active_arb_bars": sum(1 for s in signals if abs(s.target_weight) > 0.0),
            "solvency_vetoes": sum(1 for s in signals if s.action.startswith("VETO_")),
            "incomplete_credit_bars": sum(1 for s in signals if not s.credit_telemetry_complete),
            "rejected_bars": sum(1 for s in signals if s.action.startswith("REJECT_")),
        },
    }


# ---------------------------------------------------------------------------
# Lookahead Shuffling Test & Deterministic Synthetic Fixture
# ---------------------------------------------------------------------------
def run_lookahead_shuffling_test(
    bars: Sequence[LstPegBar],
    cfg: Optional[LstPegConfig] = None,
    cutoff_idx: Optional[int] = None,
    seed: int = 20261122,
) -> Dict[str, Any]:
    """Shuffle/mutate all bars strictly > cutoff_idx and assert bit-identical signals <= cutoff_idx."""
    config = cfg or LstPegConfig()
    n = len(bars)
    if n < 6:
        raise ValueError("need at least 6 bars for lookahead shuffling test")
    cut = (n // 2) if cutoff_idx is None else int(cutoff_idx)
    if not (1 <= cut < n - 1):
        raise ValueError(f"cutoff_idx must be in [1, {n - 2}], got {cut}")

    base_signals = generate_lst_peg_signals(bars, config)
    rng = random.Random(seed)
    tail = list(bars[cut + 1 :])
    rng.shuffle(tail)

    mutated_tail: List[LstPegBar] = []
    for k, b in enumerate(tail):
        orig = bars[cut + 1 + k]
        nav = orig.redemption_nav * rng.uniform(0.95, 1.05)
        disc = rng.uniform(-0.005, 0.04)
        mid = nav * (1.0 - disc)
        mutated_tail.append(
            LstPegBar(
                event_ts_ms=orig.event_ts_ms,
                arrival_ts_ms=orig.arrival_ts_ms,
                pair=orig.pair,
                market_bid=round(mid * 0.9994, 6),
                market_ask=round(mid * 1.0006, 6),
                redemption_nav=round(nav, 6),
                queue_days=rng.uniform(1.0, 20.0),
                queue_funding_rate_apr=rng.uniform(0.01, 0.15),
                perp_funding_apr=rng.uniform(-0.15, 0.25),
                dex_fee_bp=rng.uniform(1.0, 15.0),
                swap_impact_bp=rng.uniform(1.0, 12.0),
                perp_fee_bp=b.perp_fee_bp,
                perp_half_spread_bp=b.perp_half_spread_bp,
                protocol_redeem_fee_bp=b.protocol_redeem_fee_bp,
                gas_usd=rng.uniform(1.0, 40.0),
                bridge_fee_usd=rng.uniform(0.0, 20.0),
                available_depth_usd=b.available_depth_usd * rng.uniform(0.3, 2.0),
                credit_score=rng.uniform(40.0, 99.0),
                collateral_backing_ratio=rng.uniform(0.95, 1.01),
                tvl_usd=rng.uniform(1e7, 1e9),
                depeg_velocity_bp_per_h=rng.uniform(0.0, 200.0),
                requires_perp_hedge=orig.requires_perp_hedge,
                bar_hours=orig.bar_hours,
            )
        )

    mutated_bars = list(bars[: cut + 1]) + mutated_tail
    mutated_signals = generate_lst_peg_signals(mutated_bars, config)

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


def make_synthetic_lst_peg_series(
    n_bars: int = 240,
    seed: int = 42,
    pair: str = "wstETH/ETH",
) -> List[LstPegBar]:
    """Generate deterministic daily LST/LRT peg-dislocation series with temporary liquidity discounts."""
    rng = random.Random(seed)
    bars: List[LstPegBar] = []
    base_ts = 1_735_689_600_000
    day_ms = 86_400_000

    pair_defaults = {
        "wstETH/ETH": (1.18, 0.036, 4.0, True),
        "jitoSOL/SOL": (1.14, 0.072, 3.0, True),
        "sUSDe/USDe": (1.11, 0.110, 7.0, False),
        "USDY/USDC": (1.06, 0.048, 2.0, False),
    }
    nav, stake_apr, base_queue_days, req_hedge = pair_defaults.get(pair, (1.10, 0.045, 5.0, True))
    discount = 0.0020  # 20 bp baseline discount

    # Periodic DeFi deleveraging liquidity discounts that mean-revert cleanly
    dislocation_bars = {35, 95, 155, 205}

    for t in range(n_bars):
        nav *= 1.0 + (stake_apr / DAYS_PER_YEAR)
        if t in dislocation_bars:
            discount = 0.0110 + rng.uniform(0.0, 0.0040)  # 110-150 bp temporary discount
        else:
            # Mean reversion toward 15 bp equilibrium with realistic noise
            discount = max(-0.0010, 0.72 * discount + 0.28 * 0.0015 + rng.gauss(0.0, 0.0012))

        mid = nav * (1.0 - discount)
        hs = 0.00035  # 3.5 bp half-spread
        ev_ts = base_ts + t * day_ms
        arr_ts = ev_ts + 300

        bars.append(
            LstPegBar(
                event_ts_ms=ev_ts,
                arrival_ts_ms=arr_ts,
                pair=pair,
                market_bid=round(mid * (1.0 - hs), 6),
                market_ask=round(mid * (1.0 + hs), 6),
                redemption_nav=round(nav, 6),
                queue_days=base_queue_days + (1.5 if discount > 0.008 else 0.0),
                queue_funding_rate_apr=0.055 + rng.uniform(-0.005, 0.01),
                perp_funding_apr=0.06 + rng.gauss(0.0, 0.03),
                dex_fee_bp=4.0,
                swap_impact_bp=3.5 if discount < 0.008 else 6.0,
                perp_fee_bp=4.5,
                perp_half_spread_bp=2.0,
                protocol_redeem_fee_bp=1.0,
                gas_usd=6.0,
                bridge_fee_usd=3.0,
                available_depth_usd=300_000.0,
                credit_score=92.0,
                collateral_backing_ratio=1.0,
                tvl_usd=1_200_000_000.0,
                depeg_velocity_bp_per_h=min(45.0, abs(discount) * 2500.0),
                requires_perp_hedge=req_hedge,
                bar_hours=24.0,
            )
        )

    return bars


# ---------------------------------------------------------------------------
# Wave 29-A Opt-In: Sanctum Stale-NAV Guard & Kamino Ceiling Flash-Fee Deduction
# ---------------------------------------------------------------------------

STATUS_UNPRICED_STALE_NAV: str = "UNPRICED_STALE_NAV"
STATUS_VERIFIED_ONCHAIN_NAV: str = "VERIFIED_ONCHAIN_NAV"
SANCTUM_MAX_NAV_DIVERGENCE_BP: Decimal = Decimal("150")
SANCTUM_DEFAULT_MAX_NAV_AGE_MS: int = 30_000

DRIFT_PROGRAM_ID: str = "dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH"
_BLOCKED_DRIFT_IDS: frozenset[str] = frozenset(
    {
        "drift",
        "drift_v2",
        "driftv2",
        "drift-v2",
        "drift_protocol",
        "driftprotocol",
        DRIFT_PROGRAM_ID.lower(),
    }
)

KAMINO_MAIN_MARKET: str = "7u3HeHxYDLhnCoErrtycNokbQYbWGzLs6JSDqGAv5PfF"
KAMINO_KLEND_PROGRAM_ID: str = "KLend2g3cP87fffoy8q1mQqGKjrxjC8boSyAYavgmjD"
MARGINFI_V2_PROGRAM_ID: str = "MFv2hWf31Z9kbCa1snEPYctwafyhdvnV7FZnsebVacA"
KAMINO_FRACTION_ONE_SF: int = 1 << 60
KAMINO_U64_MAX: int = (1 << 64) - 1
KAMINO_MIN_ASSUMED_FEE_BP: Decimal = Decimal("1")
KAMINO_MAX_ASSUMED_FEE_BP: Decimal = Decimal("500")
_BPS_DEC: Decimal = Decimal("10000")
_FEE_DEC_PREC: int = 120

_KAMINO_ALIASES: frozenset[str] = frozenset(
    {"kamino", "klend", "solana_kamino", "solana_kamino_reserve_fee", "kamino_lend"}
)
_MARGINFI_ALIASES: frozenset[str] = frozenset(
    {"marginfi", "marginfi_v2", "solana_marginfi", "solana_marginfi_v2_0bp"}
)


class DriftBlockedError(ValueError):
    """Raised fail-closed whenever blocked Drift identifiers appear in LST peg evaluation."""


def _w29_tokenize_alnum(raw: str) -> Tuple[str, ...]:
    tokens: List[str] = []
    buf: List[str] = []
    for ch in raw.lower():
        if ch.isalnum():
            buf.append(ch)
        elif buf:
            tokens.append("".join(buf))
            buf.clear()
    if buf:
        tokens.append("".join(buf))
    return tuple(tokens)


def is_drift_blocked(value: Any) -> bool:
    if value is None or not isinstance(value, str):
        return False
    norm = value.strip().lower()
    if not norm:
        return False
    if norm in _BLOCKED_DRIFT_IDS or DRIFT_PROGRAM_ID.lower() in norm:
        return True
    return any(tok in ("drift", "driftv2", "driftprotocol") for tok in _w29_tokenize_alnum(norm))


def assert_not_drift(*values: Any, context: str = "lst_peg_yield_arb") -> None:
    for val in values:
        if is_drift_blocked(val):
            raise DriftBlockedError(f"DRIFT_PROTOCOL_BLOCKED ({context}): rejected {val!r}")


def _w29_strict_decimal(
    value: Any,
    name: str,
    *,
    min_zero: bool = True,
    strictly_positive: bool = False,
) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{name} must be a finite numeric value, got {value!r}")
    if isinstance(value, Decimal):
        dec = value
    elif isinstance(value, int):
        dec = Decimal(value)
    elif isinstance(value, str):
        s = value.strip()
        if not s:
            raise ValueError(f"{name} cannot be empty")
        try:
            dec = Decimal(s)
        except InvalidOperation as exc:
            raise ValueError(f"{name} is not a valid Decimal: {value!r}") from exc
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{name} must be finite, got {value!r}")
        dec = Decimal(repr(value))
    else:
        raise ValueError(f"{name} has unsupported numeric type: {type(value).__name__}")
    if not dec.is_finite():
        raise ValueError(f"{name} must be finite, got {value!r}")
    if strictly_positive and dec <= Decimal(0):
        raise ValueError(f"{name} must be > 0, got {value!r}")
    if min_zero and dec < Decimal(0):
        raise ValueError(f"{name} must be >= 0, got {value!r}")
    return Decimal(0) if dec == Decimal(0) else dec


def _w29_strict_int(
    value: Any,
    name: str,
    *,
    min_value: int = 0,
    max_value: Optional[int] = None,
) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be a strict int, got {value!r}")
    if value < min_value:
        raise ValueError(f"{name} must be >= {min_value}, got {value}")
    if max_value is not None and value > max_value:
        raise ValueError(f"{name} must be <= {max_value}, got {value}")
    return value


def _w29_ceil_dec(val: Decimal) -> int:
    with localcontext() as ctx:
        ctx.prec = _FEE_DEC_PREC
        return int(val.to_integral_value(rounding=ROUND_CEILING))


def _w29_dec_str(val: Decimal, max_places: int = 8) -> str:
    with localcontext() as ctx:
        ctx.prec = 40
        q = Decimal(10) ** (-max_places)
        rounded = val.quantize(q)
        if rounded == Decimal(0):
            return "0"
        rendered = format(rounded.normalize(), "f")
        if "." in rendered:
            rendered = rendered.rstrip("0").rstrip(".")
        return "0" if rendered in ("", "-0") else rendered


def evaluate_sanctum_nav_guard(
    *,
    pair: str,
    offchain_nav: Any,
    offchain_nav_ts_ms: Optional[int],
    decision_ts_ms: int,
    onchain_pool_price: Optional[Any] = None,
    onchain_pool_verified: bool = False,
    max_divergence_bp: Any = SANCTUM_MAX_NAV_DIVERGENCE_BP,
    max_nav_age_ms: int = SANCTUM_DEFAULT_MAX_NAV_AGE_MS,
    source_venue: str = "sanctum_infinity",
) -> Dict[str, Any]:
    """Opt-in Wave 29 **Sanctum Stale-NAV Guard** (exact ``Decimal``).

    Flags any untimestamped, future-dated, age-stale, unverified, or ``> 150 bp`` diverged
    off-chain NAV feed as ``UNPRICED_STALE_NAV``, requiring on-chain pool verification before
    the quote can enter peg-arb pricing.
    """
    if not isinstance(pair, str) or not pair.strip():
        raise ValueError("pair must be a non-empty string")
    assert_not_drift(pair, source_venue, context="evaluate_sanctum_nav_guard")
    nav_dec = _w29_strict_decimal(offchain_nav, "offchain_nav", strictly_positive=True)
    dec_ts = _w29_strict_int(decision_ts_ms, "decision_ts_ms", min_value=1)
    max_age = _w29_strict_int(max_nav_age_ms, "max_nav_age_ms", min_value=0)
    max_div_bp = _w29_strict_decimal(max_divergence_bp, "max_divergence_bp", strictly_positive=True)
    if not isinstance(onchain_pool_verified, bool):
        raise ValueError("onchain_pool_verified must be a bool")

    onchain_dec: Optional[Decimal] = (
        None
        if onchain_pool_price is None
        else _w29_strict_decimal(onchain_pool_price, "onchain_pool_price", strictly_positive=True)
    )

    reasons: List[str] = []
    nav_age_ms: Optional[int] = None

    if (
        offchain_nav_ts_ms is None
        or isinstance(offchain_nav_ts_ms, bool)
        or not isinstance(offchain_nav_ts_ms, int)
        or offchain_nav_ts_ms <= 0
    ):
        reasons.append("UNTIMESTAMPED_OFFCHAIN_NAV")
    elif offchain_nav_ts_ms > dec_ts:
        reasons.append("FUTURE_NAV_TIMESTAMP")
    else:
        nav_age_ms = dec_ts - offchain_nav_ts_ms
        if nav_age_ms > max_age:
            reasons.append("STALE_NAV_TIMESTAMP")

    divergence_bp: Optional[Decimal] = None
    if onchain_dec is None or not onchain_pool_verified:
        reasons.append("ONCHAIN_POOL_VERIFICATION_REQUIRED")
    if onchain_dec is not None:
        with localcontext() as ctx:
            ctx.prec = 40
            divergence_bp = abs((nav_dec - onchain_dec) / onchain_dec) * _BPS_DEC
        if divergence_bp > max_div_bp:
            reasons.append("NAV_DIVERGENCE_EXCEEDS_THRESHOLD")

    is_stale_unpriced = len(reasons) > 0
    return {
        "pair": pair.strip(),
        "source_venue": str(source_venue).strip().lower(),
        "status": STATUS_UNPRICED_STALE_NAV if is_stale_unpriced else STATUS_VERIFIED_ONCHAIN_NAV,
        "usable_for_pricing": not is_stale_unpriced,
        "requires_onchain_pool_verification": is_stale_unpriced,
        "offchain_nav_dec": _w29_dec_str(nav_dec, 8),
        "onchain_pool_price_dec": None if onchain_dec is None else _w29_dec_str(onchain_dec, 8),
        "divergence_bp_dec": None if divergence_bp is None else _w29_dec_str(divergence_bp, 4),
        "max_divergence_bp_dec": _w29_dec_str(max_div_bp, 4),
        "nav_age_ms": nav_age_ms,
        "reasons": reasons,
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": LIVE_ORDER_CAPABLE,
    }


def compute_kamino_lst_flash_fee_ceil(
    borrow_lamports: int,
    *,
    flash_provider: str = "kamino",
    flash_loan_fee_sf: Optional[int] = None,
    referral_fee_bps: int = 0,
    assumed_fee_bp: Any = KAMINO_MIN_ASSUMED_FEE_BP,
    lending_market: str = KAMINO_MAIN_MARKET,
    program_id: str = "",
    verified_marginfi_v2: bool = False,
) -> Dict[str, Any]:
    """Exact ``Decimal`` ``ROUND_CEILING`` flash-loan fee deduction for Solana LST peg arbitrage.

    Hard-blocks Drift, refuses Kamino 0-bp assumptions and ``u64::MAX`` disabled reserves,
    and reserves 0 bp strictly for verified MarginFi V2.
    """
    if not isinstance(flash_provider, str) or not flash_provider.strip():
        raise ValueError("flash_provider must be a non-empty string")
    prov = flash_provider.strip().lower()
    assert_not_drift(prov, lending_market, program_id, context="compute_kamino_lst_flash_fee_ceil")
    amt = _w29_strict_int(borrow_lamports, "borrow_lamports", min_value=1, max_value=10**30)
    ref_bps = _w29_strict_int(referral_fee_bps, "referral_fee_bps", min_value=0, max_value=10_000)

    with localcontext() as ctx:
        ctx.prec = _FEE_DEC_PREC
        if prov in _KAMINO_ALIASES:
            if str(lending_market).strip() != KAMINO_MAIN_MARKET:
                raise ValueError(
                    f"UNVERIFIED_KAMINO_MARKET: expected {KAMINO_MAIN_MARKET!r}, got {lending_market!r}"
                )
            if flash_loan_fee_sf is None:
                bp_dec = _w29_strict_decimal(assumed_fee_bp, "assumed_fee_bp", min_zero=True)
                if bp_dec < KAMINO_MIN_ASSUMED_FEE_BP:
                    raise ValueError(
                        "KAMINO_ZERO_BP_REFUSED: Kamino flash fee must be >= 1 bp "
                        "(0 bp is reserved strictly for verified MarginFi V2)"
                    )
                if bp_dec > KAMINO_MAX_ASSUMED_FEE_BP:
                    raise ValueError("assumed_fee_bp exceeds 500 bp ceiling")
                proto_fee = max(1, _w29_ceil_dec(Decimal(amt) * bp_dec / _BPS_DEC))
                source = "ASSUMED_CONSERVATIVE_BP_FLOOR"
                sf_out: Optional[int] = None
            else:
                sf = _w29_strict_int(flash_loan_fee_sf, "flash_loan_fee_sf", min_value=0, max_value=KAMINO_U64_MAX)
                if sf == KAMINO_U64_MAX:
                    raise ValueError("KAMINO_FLASH_LOANS_DISABLED: reserve flashLoanFeeSf == u64::MAX")
                if sf > KAMINO_FRACTION_ONE_SF:
                    raise ValueError("KAMINO_INVALID_FEE_SF: flash_loan_fee_sf > 2**60")
                if sf == 0:
                    raise ValueError(
                        "KAMINO_ZERO_BP_REFUSED: Kamino 0 bp flash fee is hard-refused; "
                        "0 bp is reserved strictly for verified MarginFi V2"
                    )
                proto_fee = max(1, _w29_ceil_dec(Decimal(amt) * Decimal(sf) / Decimal(KAMINO_FRACTION_ONE_SF)))
                source = "DECODED_RESERVE_SF"
                sf_out = sf

            ref_fee = (
                max(1, _w29_ceil_dec(Decimal(proto_fee) * Decimal(ref_bps) / _BPS_DEC))
                if (proto_fee > 0 and ref_bps > 0)
                else 0
            )
            total_fee = proto_fee + ref_fee
            eff_bp_ceil = _w29_ceil_dec(Decimal(total_fee) * _BPS_DEC / Decimal(amt))
            eff_bp_exact = (Decimal(total_fee) * _BPS_DEC) / Decimal(amt)
            return {
                "flash_provider": "solana_kamino",
                "program_id": program_id.strip() if program_id.strip() else KAMINO_KLEND_PROGRAM_ID,
                "borrow_lamports": int(amt),
                "protocol_fee_lamports": int(proto_fee),
                "referral_fee_lamports": int(ref_fee),
                "total_fee_lamports": int(total_fee),
                "repay_total_lamports": int(amt + total_fee),
                "effective_fee_bp_ceil": int(eff_bp_ceil),
                "effective_fee_bp_dec": _w29_dec_str(eff_bp_exact, 6),
                "flash_loan_fee_sf": sf_out,
                "verified_zero_bp": False,
                "rounding_mode": "ROUND_CEILING",
                "source": source,
                "execution_mode": EXECUTION_MODE,
                "live_order_capable": LIVE_ORDER_CAPABLE,
            }

        if prov in _MARGINFI_ALIASES:
            pid = program_id.strip() if program_id.strip() else MARGINFI_V2_PROGRAM_ID
            assert_not_drift(pid, context="compute_kamino_lst_flash_fee_ceil")
            if not isinstance(verified_marginfi_v2, bool) or not verified_marginfi_v2:
                raise ValueError(
                    "MARGINFI_V2_UNVERIFIED_0BP: 0 bp Solana flash loan requires verified_marginfi_v2=True"
                )
            if pid != MARGINFI_V2_PROGRAM_ID:
                raise ValueError(
                    f"MARGINFI_V2_PROGRAM_MISMATCH: expected {MARGINFI_V2_PROGRAM_ID!r}, got {pid!r}"
                )
            return {
                "flash_provider": "solana_marginfi_v2",
                "program_id": pid,
                "borrow_lamports": int(amt),
                "protocol_fee_lamports": 0,
                "referral_fee_lamports": 0,
                "total_fee_lamports": 0,
                "repay_total_lamports": int(amt),
                "effective_fee_bp_ceil": 0,
                "effective_fee_bp_dec": "0",
                "flash_loan_fee_sf": 0,
                "verified_zero_bp": True,
                "rounding_mode": "EXACT_ZERO_VERIFIED",
                "source": "MARGINFI_V2_VERIFIED_0BP",
                "execution_mode": EXECUTION_MODE,
                "live_order_capable": LIVE_ORDER_CAPABLE,
            }

    raise ValueError(f"UNSUPPORTED_LST_FLASH_PROVIDER: {flash_provider!r}")


def evaluate_lst_peg_with_sanctum_and_kamino(
    *,
    pair: str,
    market_ask: Any,
    offchain_nav: Any,
    offchain_nav_ts_ms: Optional[int],
    decision_ts_ms: int,
    onchain_pool_price: Optional[Any],
    onchain_pool_verified: bool,
    borrow_lamports: int,
    dex_and_protocol_cost_bp: Any = Decimal("6"),
    min_net_edge_bp: Any = Decimal("5"),
    flash_provider: str = "kamino",
    flash_loan_fee_sf: Optional[int] = None,
    referral_fee_bps: int = 0,
    assumed_kamino_fee_bp: Any = KAMINO_MIN_ASSUMED_FEE_BP,
    verified_marginfi_v2: bool = False,
    max_divergence_bp: Any = SANCTUM_MAX_NAV_DIVERGENCE_BP,
    max_nav_age_ms: int = SANCTUM_DEFAULT_MAX_NAV_AGE_MS,
    source_venue: str = "sanctum_infinity",
) -> Dict[str, Any]:
    """Combined opt-in Wave 29 LST peg-arb evaluator enforcing Sanctum Stale-NAV Guard + Kamino ceiling fee."""
    ask_dec = _w29_strict_decimal(market_ask, "market_ask", strictly_positive=True)
    other_cost_bp = _w29_strict_decimal(dex_and_protocol_cost_bp, "dex_and_protocol_cost_bp", min_zero=True)
    min_edge_bp = _w29_strict_decimal(min_net_edge_bp, "min_net_edge_bp", min_zero=True)

    nav_guard = evaluate_sanctum_nav_guard(
        pair=pair,
        offchain_nav=offchain_nav,
        offchain_nav_ts_ms=offchain_nav_ts_ms,
        decision_ts_ms=decision_ts_ms,
        onchain_pool_price=onchain_pool_price,
        onchain_pool_verified=onchain_pool_verified,
        max_divergence_bp=max_divergence_bp,
        max_nav_age_ms=max_nav_age_ms,
        source_venue=source_venue,
    )
    flash_fee = compute_kamino_lst_flash_fee_ceil(
        borrow_lamports,
        flash_provider=flash_provider,
        flash_loan_fee_sf=flash_loan_fee_sf,
        referral_fee_bps=referral_fee_bps,
        assumed_fee_bp=assumed_kamino_fee_bp,
        verified_marginfi_v2=verified_marginfi_v2,
    )

    if not nav_guard["usable_for_pricing"]:
        return {
            "pair": pair.strip(),
            "action": STATUS_UNPRICED_STALE_NAV,
            "executable": False,
            "requires_onchain_pool_verification": True,
            "nav_guard": nav_guard,
            "flash_fee": flash_fee,
            "gross_dislocation_bp_dec": "0",
            "flash_fee_bp_ceil_dec": str(flash_fee["effective_fee_bp_ceil"]),
            "other_cost_bp_dec": _w29_dec_str(other_cost_bp, 4),
            "net_edge_bp_dec": "0",
            "execution_mode": EXECUTION_MODE,
            "live_order_capable": LIVE_ORDER_CAPABLE,
        }

    with localcontext() as ctx:
        ctx.prec = 40
        verified_nav = _w29_strict_decimal(offchain_nav, "offchain_nav", strictly_positive=True)
        gross_disc_bp = ((verified_nav - ask_dec) / ask_dec) * _BPS_DEC
        flash_bp_ceil = Decimal(flash_fee["effective_fee_bp_ceil"])
        net_edge_bp = gross_disc_bp - other_cost_bp - flash_bp_ceil
        executable = bool(net_edge_bp >= min_edge_bp and gross_disc_bp > Decimal(0))

    return {
        "pair": pair.strip(),
        "action": "ARB_VERIFIED_FLASH_LST" if executable else "NO_EDGE",
        "executable": executable,
        "requires_onchain_pool_verification": False,
        "nav_guard": nav_guard,
        "flash_fee": flash_fee,
        "gross_dislocation_bp_dec": _w29_dec_str(gross_disc_bp, 4),
        "flash_fee_bp_ceil_dec": _w29_dec_str(flash_bp_ceil, 4),
        "other_cost_bp_dec": _w29_dec_str(other_cost_bp, 4),
        "net_edge_bp_dec": _w29_dec_str(net_edge_bp, 4),
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": LIVE_ORDER_CAPABLE,
    }
