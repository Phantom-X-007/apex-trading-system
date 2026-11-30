"""APEX Wave 10 Alpha Engine #1 — Dated-Futures Term-Structure Roll & Cash-and-Carry Basis Slope.

================================================================================
FORMAL MATHEMATICAL SPECIFICATION (docs/GROUND_TRUTH.md §0, §1, §2, §6)
================================================================================

1. Economic Mechanism & Scope
   Captures delta-neutral carry and calendar roll-down across perpetual swaps
   (Hyperliquid hourly perp) and dated futures (Deribit / OKX / Binance quarterly
   and bi-quarterly contracts). Strictly offline, pure Python stdlib only, zero
   network calls, zero live execution paths (`EXECUTION_MODE = "PAPER_SHADOW_ONLY"`,
   `LIVE_ORDER_CAPABLE = False`).

2. Clock Domains & Causal Integrity (GROUND_TRUTH.md §0.2, §2, §6.1)
   - Every observation carries explicit UTC millisecond timestamps:
       * `event_ts_ms`: exchange bar-close / quote timestamp.
       * `arrival_ts_ms`: local receipt timestamp (`arrival_ts_ms >= event_ts_ms`).
       * `decision_ts_ms`: decision evaluation clock.
   - Fail-closed arrival & staleness gates:
       * If `arrival_ts_ms > decision_ts_ms` (data not yet arrived): REJECT (`w = 0`).
       * If `decision_ts_ms - event_ts_ms > max_staleness_ms`: REJECT (`w = 0`).
   - Signal decided at bar `t` uses strictly bars `<= t` (causal EMA smoothing)
     and is executed at bar `t` close to become the held position over `(t, t+1]`.

3. Funding-Clock Normalization & Term-Structure Identities
   - Per-venue funding annualization (365-day crypto year, `h in {1, 4, 8}`):
       A_fund(r, h) = r * (24 / h) * 365
     Sign convention (GROUND_TRUTH.md §1.1): `r > 0` means longs pay shorts.
   - Annualized dated-future basis (`F > 0`, `S > 0`, `DTE > 0`):
       b_k = ((F_k - S) / S) * (365 / DTE_k)
   - Calendar basis slope & forward implied roll rate (`0 < DTE_1 < DTE_2`):
       slope_ann   = b_2 - b_1
       f_{1,2}     = ((F_2 - F_1) / F_1) * (365 / (DTE_2 - DTE_1))
       roll_down   = f_{1,2} - b_1
   - Perp-vs-quarterly carry spread (long perp / short front future when > 0):
       carry_spread_ann = b_1 - EMA_t(A_fund(r_perp, h_perp))

4. Margin Haircut, Liquidation Buffer & Execution Realism (No Mid Fills)
   - Executable one-way cost on leg `k` (never filled at mid):
       s_k = ((ask_k - bid_k) / (ask_k + bid_k)) * 1e4        (half-spread in bp)
       c_k = (s_k + fee_bp_k + slippage_bp) * 1e-4 * cost_mult
   - Conservative full round-trip cost over effective horizon `H_eff`:
       C_rt       = 2 * (c_1 + c_2)
       C_exec_ann = C_rt * (365 / H_eff)
   - Effective posted margin after collateral haircut `h in [0, 0.90)`:
       m_eff      = m_init * (1 - h)
       delta_liq  = (m_eff - m_maint) / (1 + m_maint)         (adverse move to MMR)
     Fail-closed if `delta_liq < min_liq_buffer_pct`.
   - Cross-venue capital deployed per $1 hedged notional:
       K = (2 * m_init) / max(1 - h, 0.10)
       Y_net_ann = G_ann - C_exec_ann - borrow_drag_ann
       ROE_net   = Y_net_ann / K
   - Entry hurdle: `G_ann > safety_mult * (C_exec_ann + borrow_drag_ann)` and
     `ROE_net >= entry_roe_min` and `DTE_1 > min_roll_dte_days`.
   - Order realism: tick/lot rounding, `$10` minimum notional, depth-capped
     partial fills, and explicit rejection counters (`iocCancelRejected`,
     `marketOrderNoLiquidityRejected`, `minNotionalRejected`).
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

FIRM_REGISTRY_TRIALS: int = REGISTRY_TRIALS  # read-only mirror of apex/trials.py
FIRM_SR_SD: float = 0.91         # docs/GROUND_TRUTH.md §5
EULER_GAMMA: float = 0.5772156649015329
DAYS_PER_YEAR: float = 365.0
MIN_ORDER_USD_DEFAULT: float = 10.0  # docs/GROUND_TRUTH.md §1.1

# Venue base-tier fee schedules (bp) grounded in docs/GROUND_TRUTH.md §1.1-1.2
# (Unverified venue schedules remain paper-shadow only until verified live.)
VENUE_FEE_SCHEDULE_BP: Mapping[str, Mapping[str, float]] = {
    "hyperliquid": {"taker_bp": 4.5, "maker_bp": 1.5, "default_interval_h": 1.0},
    "deribit": {"taker_bp": 5.0, "maker_bp": 0.0, "default_interval_h": 8.0},
    "okx": {"taker_bp": 5.0, "maker_bp": 2.0, "default_interval_h": 8.0},
    "binance": {"taker_bp": 5.0, "maker_bp": 2.0, "default_interval_h": 8.0},
    "bybit": {"taker_bp": 5.5, "maker_bp": 2.0, "default_interval_h": 8.0},
}

VALID_FUNDING_INTERVALS_H: Tuple[int, ...] = (1, 4, 8)


# ---------------------------------------------------------------------------
# Pure Helpers (Finite Math, Rounding, JSON Safety, Statistics)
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
    """Convert nested dataclasses/containers to strict RFC-8259 JSON-safe primitives."""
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


def round_to_tick(price: float, tick_size: float, side: str) -> float:
    """Round price conservatively to venue tick (worse for trader: ceil buy, floor sell)."""
    if not _is_finite_number(price) or price <= 0.0:
        raise ValueError(f"price must be finite > 0, got {price!r}")
    if not _is_finite_number(tick_size) or tick_size <= 0.0:
        raise ValueError(f"tick_size must be finite > 0, got {tick_size!r}")
    steps = price / tick_size
    if side.lower() == "buy":
        rounded = math.ceil(steps - 1e-12) * tick_size
    elif side.lower() == "sell":
        rounded = math.floor(steps + 1e-12) * tick_size
    else:
        raise ValueError(f"side must be 'buy' or 'sell', got {side!r}")
    return max(tick_size, round(rounded, 10))


def round_to_lot(qty: float, lot_size: float) -> float:
    """Floor base quantity to venue lot step (never round size up past risk cap)."""
    if not _is_finite_number(qty) or qty < 0.0:
        raise ValueError(f"qty must be finite >= 0, got {qty!r}")
    if not _is_finite_number(lot_size) or lot_size <= 0.0:
        raise ValueError(f"lot_size must be finite > 0, got {lot_size!r}")
    steps = math.floor((qty / lot_size) + 1e-12)
    return max(0.0, round(steps * lot_size, 10))


def annualize_funding_rate(rate_per_interval: float, interval_h: int) -> float:
    """Normalize per-settlement funding rate to simple 365-day annualized rate."""
    if not _is_finite_number(rate_per_interval):
        raise ValueError(f"non-finite funding rate: {rate_per_interval!r}")
    if int(interval_h) not in VALID_FUNDING_INTERVALS_H:
        raise ValueError(f"interval_h must be in {VALID_FUNDING_INTERVALS_H}, got {interval_h!r}")
    return float(rate_per_interval) * (24.0 / float(interval_h)) * DAYS_PER_YEAR


def compute_annualized_basis(spot_px: float, future_px: float, dte_days: float) -> float:
    """Compute simple annualized basis ((F - S) / S) * (365 / DTE)."""
    if not (_is_finite_number(spot_px) and _is_finite_number(future_px) and _is_finite_number(dte_days)):
        raise ValueError("spot_px, future_px, and dte_days must be finite")
    if spot_px <= 0.0 or future_px <= 0.0 or dte_days <= 0.0:
        raise ValueError("spot_px, future_px, and dte_days must be > 0")
    return ((float(future_px) - float(spot_px)) / float(spot_px)) * (DAYS_PER_YEAR / float(dte_days))


def compute_calendar_forward(front_px: float, back_px: float, front_dte: float, back_dte: float) -> float:
    """Compute annualized forward calendar rate ((F2 - F1) / F1) * (365 / (T2 - T1))."""
    if not all(_is_finite_number(x) for x in (front_px, back_px, front_dte, back_dte)):
        raise ValueError("calendar inputs must be finite")
    if front_px <= 0.0 or back_px <= 0.0 or front_dte <= 0.0 or back_dte <= front_dte:
        raise ValueError("require front_px > 0, back_px > 0, 0 < front_dte < back_dte")
    return ((float(back_px) - float(front_px)) / float(front_px)) * (DAYS_PER_YEAR / (float(back_dte) - float(front_dte)))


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


def _compute_return_stats(
    returns: Sequence[float],
    periods_per_year: float = DAYS_PER_YEAR,
    trials: int = FIRM_REGISTRY_TRIALS,
    sr_sd: float = FIRM_SR_SD,
) -> Dict[str, float]:
    """Compute Sharpe, Sortino, MaxDD, PSR, and DSR strictly in pure stdlib."""
    n = len(returns)
    if n < 2:
        return {
            "n_bars": float(n),
            "cumulative_return": 0.0,
            "annualized_return": 0.0,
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
    downside_var = sum(min(0.0, r) ** 2 for r in returns) / n
    downside_sd = math.sqrt(max(downside_var, 0.0))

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

    cum_ret = eq - 1.0
    ann_ret = (eq ** (periods_per_year / n)) - 1.0 if eq > 0.0 else -1.0
    ann_vol = sd * math.sqrt(periods_per_year)
    sr_bar = mu / sd if sd > 1e-12 else 0.0
    sharpe = sr_bar * math.sqrt(periods_per_year)
    sortino = (mu / downside_sd) * math.sqrt(periods_per_year) if downside_sd > 1e-12 else 0.0

    # Skewness and excess kurtosis for PSR / DSR (Bailey & Lopez de Prado 2014)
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
    sr_std_err = math.sqrt(denom_sq / max(n - 1, 1))

    psr = _norm_cdf(sr_bar / sr_std_err) if sr_std_err > 1e-12 else 0.5

    # Expected max SR under null across `trials` independent trials (per-bar scale)
    t_eff = max(int(trials), 1)
    if t_eff <= 1:
        sr_star_ann = 0.0
    else:
        z1 = _norm_ppf(1.0 - 1.0 / t_eff)
        z2 = _norm_ppf(1.0 - 1.0 / (t_eff * math.e))
        sr_star_ann = sr_sd * ((1.0 - EULER_GAMMA) * z1 + EULER_GAMMA * z2)
    sr_star_bar = sr_star_ann / math.sqrt(periods_per_year)
    dsr = _norm_cdf((sr_bar - sr_star_bar) / sr_std_err) if sr_std_err > 1e-12 else 0.0

    return {
        "n_bars": float(n),
        "cumulative_return": _clean_float(cum_ret, 6),
        "annualized_return": _clean_float(ann_ret, 6),
        "annualized_vol": _clean_float(ann_vol, 6),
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
class BasisBar:
    """Single closed-bar cross-venue perpetual + dated-futures snapshot."""

    event_ts_ms: int
    arrival_ts_ms: int
    symbol: str
    perp_venue: str
    fut_venue: str
    spot_px: float
    perp_bid: float
    perp_ask: float
    perp_funding_rate: float
    perp_funding_interval_h: int
    front_fut_bid: float
    front_fut_ask: float
    front_dte_days: float
    back_fut_bid: Optional[float] = None
    back_fut_ask: Optional[float] = None
    back_dte_days: Optional[float] = None
    available_depth_usd: float = 250_000.0
    borrow_apr: float = 0.02
    margin_haircut: float = 0.05
    bar_hours: float = 24.0


@dataclass(frozen=True)
class BasisConfig:
    """Configuration for Dated-Futures Term-Structure Roll & Cash-and-Carry Alpha."""

    execution_mode: str = EXECUTION_MODE
    live_order_capable: bool = LIVE_ORDER_CAPABLE
    use_maker_legs: bool = False
    slippage_bp: float = 2.0
    cost_mult: float = 1.0
    safety_mult: float = 1.5
    ema_span: int = 5
    target_hold_days: float = 14.0
    min_roll_dte_days: float = 5.0
    initial_margin_req: float = 0.20
    maint_margin_req: float = 0.05
    min_liq_buffer_pct: float = 0.10
    financing_apr: float = 0.04
    entry_roe_min: float = 0.04
    exit_roe_min: float = 0.01
    roe_scale_ann: float = 0.25
    min_slope_ann: float = 0.02
    allow_reverse_carry: bool = True
    max_position_weight: float = 0.20
    max_spread_bp: float = 35.0
    max_staleness_ms: int = 3_600_000  # 1 hour default staleness guard
    max_depth_participation: float = 0.25
    min_order_usd: float = MIN_ORDER_USD_DEFAULT
    tick_size: float = 0.01
    lot_size: float = 0.001

    def __post_init__(self) -> None:
        if self.execution_mode != EXECUTION_MODE:
            raise ValueError(f"Fail-closed: execution_mode must be {EXECUTION_MODE!r}, got {self.execution_mode!r}")
        if self.live_order_capable is not False:
            raise ValueError("Fail-closed: live_order_capable must be False")
        if self.ema_span < 1:
            raise ValueError("ema_span must be >= 1")
        if self.entry_roe_min <= self.exit_roe_min:
            raise ValueError("entry_roe_min must be strictly greater than exit_roe_min for hysteresis")
        if not (0.0 < self.maint_margin_req < self.initial_margin_req <= 1.0):
            raise ValueError("require 0 < maint_margin_req < initial_margin_req <= 1.0")
        if self.cost_mult <= 0.0 or not math.isfinite(self.cost_mult):
            raise ValueError("cost_mult must be finite > 0")
        if self.max_position_weight <= 0.0 or self.max_position_weight > 1.0:
            raise ValueError("max_position_weight must be in (0, 1]")


@dataclass(frozen=True)
class BasisSignal:
    """Strictly causal per-bar output of the Basis Term-Structure Alpha Engine."""

    event_ts_ms: int
    decision_ts_ms: int
    symbol: str
    status: str
    structure: str
    direction: int
    target_weight: float
    basis_front_ann: float
    basis_back_ann: Optional[float]
    basis_slope_ann: Optional[float]
    calendar_forward_ann: Optional[float]
    funding_ann: float
    ema_funding_ann: float
    carry_spread_ann: float
    roll_down_ann: Optional[float]
    gross_yield_ann: float
    exec_cost_ann: float
    borrow_drag_ann: float
    net_yield_ann: float
    net_roe_ann: float
    liq_buffer_pct: float
    fill_ratio_est: float
    execution_mode: str = EXECUTION_MODE
    live_order_capable: bool = LIVE_ORDER_CAPABLE

    def to_dict(self) -> Dict[str, Any]:
        return {
            "event_ts_ms": int(self.event_ts_ms),
            "decision_ts_ms": int(self.decision_ts_ms),
            "symbol": self.symbol,
            "status": self.status,
            "structure": self.structure,
            "direction": int(self.direction),
            "target_weight": _clean_float(self.target_weight, 6),
            "basis_front_ann": _clean_float(self.basis_front_ann, 6),
            "basis_back_ann": None if self.basis_back_ann is None else _clean_float(self.basis_back_ann, 6),
            "basis_slope_ann": None if self.basis_slope_ann is None else _clean_float(self.basis_slope_ann, 6),
            "calendar_forward_ann": None if self.calendar_forward_ann is None else _clean_float(self.calendar_forward_ann, 6),
            "funding_ann": _clean_float(self.funding_ann, 6),
            "ema_funding_ann": _clean_float(self.ema_funding_ann, 6),
            "carry_spread_ann": _clean_float(self.carry_spread_ann, 6),
            "roll_down_ann": None if self.roll_down_ann is None else _clean_float(self.roll_down_ann, 6),
            "gross_yield_ann": _clean_float(self.gross_yield_ann, 6),
            "exec_cost_ann": _clean_float(self.exec_cost_ann, 6),
            "borrow_drag_ann": _clean_float(self.borrow_drag_ann, 6),
            "net_yield_ann": _clean_float(self.net_yield_ann, 6),
            "net_roe_ann": _clean_float(self.net_roe_ann, 6),
            "liq_buffer_pct": _clean_float(self.liq_buffer_pct, 6),
            "fill_ratio_est": _clean_float(self.fill_ratio_est, 6),
            "execution_mode": self.execution_mode,
            "live_order_capable": bool(self.live_order_capable),
        }


# ---------------------------------------------------------------------------
# Pure Signal Functions (Zero I/O, Strictly Causal)
# ---------------------------------------------------------------------------
def _venue_fee_bp(venue: str, use_maker: bool) -> float:
    sched = VENUE_FEE_SCHEDULE_BP.get(venue.strip().lower())
    if sched is None:
        # Conservative unknown-venue fallback (fail-safe high taker fee)
        return 3.0 if use_maker else 6.0
    return float(sched["maker_bp"] if use_maker else sched["taker_bp"])


def _reject_signal(
    bar: BasisBar,
    decision_ts_ms: int,
    status: str,
    ema_funding: float = 0.0,
    liq_buffer_pct: float = 0.0,
) -> BasisSignal:
    ev_ts = int(bar.event_ts_ms) if isinstance(bar.event_ts_ms, int) else 0
    return BasisSignal(
        event_ts_ms=ev_ts,
        decision_ts_ms=int(decision_ts_ms),
        symbol=str(bar.symbol),
        status=status,
        structure="FLAT",
        direction=0,
        target_weight=0.0,
        basis_front_ann=0.0,
        basis_back_ann=None,
        basis_slope_ann=None,
        calendar_forward_ann=None,
        funding_ann=0.0,
        ema_funding_ann=_clean_float(ema_funding if math.isfinite(ema_funding) else 0.0),
        carry_spread_ann=0.0,
        roll_down_ann=None,
        gross_yield_ann=0.0,
        exec_cost_ann=0.0,
        borrow_drag_ann=0.0,
        net_yield_ann=0.0,
        net_roe_ann=0.0,
        liq_buffer_pct=_clean_float(liq_buffer_pct if math.isfinite(liq_buffer_pct) else 0.0),
        fill_ratio_est=0.0,
    )


def compute_basis_signal_bar(
    bar: BasisBar,
    decision_ts_ms: int,
    prev_ema_funding_ann: Optional[float],
    prev_weight: float,
    cfg: BasisConfig,
    reference_equity_usd: float = 100_000.0,
) -> Tuple[BasisSignal, Optional[float]]:
    """Pure single-bar causal basis & term-structure roll signal evaluator.

    Returns `(signal, updated_ema_funding_ann)`. Never touches I/O or future data.
    """
    # 1. Fail-closed timestamp & arrival-latency checks
    if (
        not isinstance(bar.event_ts_ms, int)
        or not isinstance(bar.arrival_ts_ms, int)
        or isinstance(bar.event_ts_ms, bool)
        or isinstance(bar.arrival_ts_ms, bool)
        or bar.event_ts_ms <= 0
        or bar.arrival_ts_ms < bar.event_ts_ms
    ):
        return _reject_signal(bar, decision_ts_ms, "REJECT_INVALID_TIMESTAMP", prev_ema_funding_ann or 0.0), prev_ema_funding_ann

    if bar.arrival_ts_ms > decision_ts_ms:
        # Data has not arrived at decision time -> strictly forbidden to use
        return _reject_signal(bar, decision_ts_ms, "REJECT_UNARRIVED", prev_ema_funding_ann or 0.0), prev_ema_funding_ann

    if (decision_ts_ms - bar.event_ts_ms) > cfg.max_staleness_ms:
        return _reject_signal(bar, decision_ts_ms, "REJECT_STALE", prev_ema_funding_ann or 0.0), prev_ema_funding_ann

    # 2. Fail-closed finite & positivity validation
    req_positive = (
        bar.spot_px,
        bar.perp_bid,
        bar.perp_ask,
        bar.front_fut_bid,
        bar.front_fut_ask,
        bar.front_dte_days,
        bar.available_depth_usd,
        bar.bar_hours,
    )
    if any((not _is_finite_number(x)) or float(x) <= 0.0 for x in req_positive):
        return _reject_signal(bar, decision_ts_ms, "REJECT_INVALID", prev_ema_funding_ann or 0.0), prev_ema_funding_ann

    if (
        not _is_finite_number(bar.perp_funding_rate)
        or not _is_finite_number(bar.borrow_apr)
        or not _is_finite_number(bar.margin_haircut)
        or float(bar.borrow_apr) < 0.0
        or not (0.0 <= float(bar.margin_haircut) < 0.90)
        or int(bar.perp_funding_interval_h) not in VALID_FUNDING_INTERVALS_H
    ):
        return _reject_signal(bar, decision_ts_ms, "REJECT_INVALID", prev_ema_funding_ann or 0.0), prev_ema_funding_ann

    if bar.perp_bid >= bar.perp_ask or bar.front_fut_bid >= bar.front_fut_ask:
        return _reject_signal(bar, decision_ts_ms, "REJECT_CROSSED_BOOK", prev_ema_funding_ann or 0.0), prev_ema_funding_ann

    # Optional back quarterly validation
    has_back = (
        bar.back_fut_bid is not None
        or bar.back_fut_ask is not None
        or bar.back_dte_days is not None
    )
    back_valid = False
    if has_back:
        if (
            _is_finite_number(bar.back_fut_bid)
            and _is_finite_number(bar.back_fut_ask)
            and _is_finite_number(bar.back_dte_days)
            and float(bar.back_fut_bid) > 0.0
            and float(bar.back_fut_ask) > float(bar.back_fut_bid)
            and float(bar.back_dte_days) > float(bar.front_dte_days)
        ):
            back_valid = True
        else:
            return _reject_signal(bar, decision_ts_ms, "REJECT_INVALID_BACK_LEG", prev_ema_funding_ann or 0.0), prev_ema_funding_ann

    # 3. Spread & liquidity checks
    perp_mid = 0.5 * (bar.perp_bid + bar.perp_ask)
    perp_half_spread_bp = ((bar.perp_ask - bar.perp_bid) / (bar.perp_ask + bar.perp_bid)) * 1e4
    front_mid = 0.5 * (bar.front_fut_bid + bar.front_fut_ask)
    front_half_spread_bp = ((bar.front_fut_ask - bar.front_fut_bid) / (bar.front_fut_ask + bar.front_fut_bid)) * 1e4

    if (2.0 * perp_half_spread_bp > cfg.max_spread_bp) or (2.0 * front_half_spread_bp > cfg.max_spread_bp):
        return _reject_signal(bar, decision_ts_ms, "REJECT_SPREAD", prev_ema_funding_ann or 0.0), prev_ema_funding_ann

    # 4. Margin haircut & exact short-leg liquidation buffer check
    m_eff = cfg.initial_margin_req * (1.0 - float(bar.margin_haircut))
    liq_buffer_pct = (m_eff - cfg.maint_margin_req) / (1.0 + cfg.maint_margin_req)
    if liq_buffer_pct < cfg.min_liq_buffer_pct:
        return _reject_signal(
            bar, decision_ts_ms, "REJECT_LIQ_BUFFER", prev_ema_funding_ann or 0.0, liq_buffer_pct
        ), prev_ema_funding_ann

    # 5. Causal funding annualization + EMA smoothing (strictly <= t)
    funding_ann = annualize_funding_rate(bar.perp_funding_rate, int(bar.perp_funding_interval_h))
    alpha = 2.0 / (float(cfg.ema_span) + 1.0)
    ema_funding_ann = funding_ann if prev_ema_funding_ann is None else (alpha * funding_ann + (1.0 - alpha) * prev_ema_funding_ann)

    # 6. Term-structure basis, carry spread & calendar roll-down
    basis_front_ann = compute_annualized_basis(bar.spot_px, front_mid, bar.front_dte_days)
    carry_spread_ann = basis_front_ann - ema_funding_ann

    basis_back_ann: Optional[float] = None
    basis_slope_ann: Optional[float] = None
    calendar_forward_ann: Optional[float] = None
    roll_down_ann: Optional[float] = None
    back_half_spread_bp = 0.0
    if back_valid and bar.back_fut_bid is not None and bar.back_fut_ask is not None and bar.back_dte_days is not None:
        back_mid = 0.5 * (bar.back_fut_bid + bar.back_fut_ask)
        back_half_spread_bp = ((bar.back_fut_ask - bar.back_fut_bid) / (bar.back_fut_ask + bar.back_fut_bid)) * 1e4
        basis_back_ann = compute_annualized_basis(bar.spot_px, back_mid, bar.back_dte_days)
        basis_slope_ann = basis_back_ann - basis_front_ann
        calendar_forward_ann = compute_calendar_forward(front_mid, back_mid, bar.front_dte_days, bar.back_dte_days)
        roll_down_ann = calendar_forward_ann - basis_front_ann

    # Near-expiry roll cutoff -> force flat to eliminate delivery/pin risk
    if bar.front_dte_days <= cfg.min_roll_dte_days:
        return BasisSignal(
            event_ts_ms=bar.event_ts_ms,
            decision_ts_ms=decision_ts_ms,
            symbol=bar.symbol,
            status="NEAR_EXPIRY_ROLL_FLAT",
            structure="FLAT",
            direction=0,
            target_weight=0.0,
            basis_front_ann=basis_front_ann,
            basis_back_ann=basis_back_ann,
            basis_slope_ann=basis_slope_ann,
            calendar_forward_ann=calendar_forward_ann,
            funding_ann=funding_ann,
            ema_funding_ann=ema_funding_ann,
            carry_spread_ann=carry_spread_ann,
            roll_down_ann=roll_down_ann,
            gross_yield_ann=0.0,
            exec_cost_ann=0.0,
            borrow_drag_ann=0.0,
            net_yield_ann=0.0,
            net_roe_ann=0.0,
            liq_buffer_pct=liq_buffer_pct,
            fill_ratio_est=0.0,
        ), ema_funding_ann

    h_eff = min(cfg.target_hold_days, max(bar.front_dte_days - cfg.min_roll_dte_days, 1.0))
    perp_fee_bp = _venue_fee_bp(bar.perp_venue, cfg.use_maker_legs)
    fut_fee_bp = _venue_fee_bp(bar.fut_venue, cfg.use_maker_legs)
    capital_factor = (2.0 * cfg.initial_margin_req) / max(1.0 - float(bar.margin_haircut), 0.10)
    haircut_financing = float(bar.margin_haircut) * cfg.financing_apr

    # Candidate A: Perp vs Front Quarterly Cash-and-Carry
    c_perp = (perp_half_spread_bp + perp_fee_bp + cfg.slippage_bp) * 1e-4 * cfg.cost_mult
    c_front = (front_half_spread_bp + fut_fee_bp + cfg.slippage_bp) * 1e-4 * cfg.cost_mult
    c_rt_a = 2.0 * (c_perp + c_front)
    exec_ann_a = c_rt_a * (DAYS_PER_YEAR / h_eff)
    dir_a = 1 if carry_spread_ann >= 0.0 else (-1 if cfg.allow_reverse_carry else 0)
    gross_a = abs(carry_spread_ann) if dir_a != 0 else 0.0
    borrow_a = float(bar.borrow_apr) + haircut_financing
    net_a = gross_a - exec_ann_a - borrow_a
    roe_a = net_a / capital_factor
    passes_a = (dir_a != 0) and (gross_a > cfg.safety_mult * (exec_ann_a + borrow_a)) and (net_a > 0.0)

    # Candidate B: Calendar Roll-Slope (Front Quarterly vs Bi-Quarterly)
    passes_b = False
    dir_b = 0
    gross_b = 0.0
    exec_ann_b = 0.0
    borrow_b = haircut_financing + 0.5 * float(bar.borrow_apr)
    net_b = -1e9
    roe_b = -1e9
    if (
        back_valid
        and calendar_forward_ann is not None
        and basis_slope_ann is not None
        and (2.0 * back_half_spread_bp <= cfg.max_spread_bp)
        and abs(basis_slope_ann) >= cfg.min_slope_ann
    ):
        c_back = (back_half_spread_bp + fut_fee_bp + cfg.slippage_bp) * 1e-4 * cfg.cost_mult
        c_rt_b = 2.0 * (c_front + c_back)
        exec_ann_b = c_rt_b * (DAYS_PER_YEAR / h_eff)
        dir_b = 1 if calendar_forward_ann >= 0.0 else (-1 if cfg.allow_reverse_carry else 0)
        gross_b = abs(calendar_forward_ann) if dir_b != 0 else 0.0
        net_b = gross_b - exec_ann_b - borrow_b
        roe_b = net_b / capital_factor
        passes_b = (dir_b != 0) and (gross_b > cfg.safety_mult * (exec_ann_b + borrow_b)) and (net_b > 0.0)

    # Select best valid structure (or report best diagnostics if neither passes)
    use_b = passes_b and ((not passes_a) or (roe_b > roe_a))
    if use_b:
        structure = "CALENDAR_ROLL_SLOPE"
        direction = dir_b
        gross_ann = gross_b
        exec_ann = exec_ann_b
        borrow_ann = borrow_b
        net_ann = net_b
        net_roe = roe_b
        hurdle_passed = True
    elif passes_a:
        structure = "PERP_VS_QUARTERLY"
        direction = dir_a
        gross_ann = gross_a
        exec_ann = exec_ann_a
        borrow_ann = borrow_a
        net_ann = net_a
        net_roe = roe_a
        hurdle_passed = True
    else:
        structure = "FLAT"
        direction = 0
        gross_ann = max(gross_a, gross_b if back_valid else 0.0)
        exec_ann = exec_ann_a
        borrow_ann = borrow_a
        net_ann = net_a
        net_roe = roe_a
        hurdle_passed = False

    # Hysteresis entry/exit check
    same_dir_held = (prev_weight > 0.0 and direction > 0) or (prev_weight < 0.0 and direction < 0)
    roe_threshold = cfg.exit_roe_min if same_dir_held else cfg.entry_roe_min

    if hurdle_passed and net_roe >= roe_threshold:
        scale = min(1.0, max(0.20, net_roe / max(cfg.roe_scale_ann, 1e-6)))
        target_weight = float(direction) * cfg.max_position_weight * scale
        req_notional = abs(target_weight) * reference_equity_usd
        max_fillable = cfg.max_depth_participation * float(bar.available_depth_usd)
        fill_ratio_est = min(1.0, max_fillable / max(req_notional, 1e-9)) if req_notional > 0.0 else 0.0
        status = "OK"
    else:
        structure = "FLAT"
        direction = 0
        target_weight = 0.0
        fill_ratio_est = 0.0
        status = "NO_EDGE"

    return BasisSignal(
        event_ts_ms=bar.event_ts_ms,
        decision_ts_ms=decision_ts_ms,
        symbol=bar.symbol,
        status=status,
        structure=structure,
        direction=direction,
        target_weight=_clean_float(target_weight, 6),
        basis_front_ann=basis_front_ann,
        basis_back_ann=basis_back_ann,
        basis_slope_ann=basis_slope_ann,
        calendar_forward_ann=calendar_forward_ann,
        funding_ann=funding_ann,
        ema_funding_ann=ema_funding_ann,
        carry_spread_ann=carry_spread_ann,
        roll_down_ann=roll_down_ann,
        gross_yield_ann=gross_ann,
        exec_cost_ann=exec_ann,
        borrow_drag_ann=borrow_ann,
        net_yield_ann=net_ann,
        net_roe_ann=net_roe,
        liq_buffer_pct=liq_buffer_pct,
        fill_ratio_est=fill_ratio_est,
    ), ema_funding_ann


def generate_basis_signals(
    bars: Sequence[BasisBar],
    cfg: Optional[BasisConfig] = None,
    decision_ts_series: Optional[Sequence[int]] = None,
    reference_equity_usd: float = 100_000.0,
) -> List[BasisSignal]:
    """Generate strictly causal basis term-structure signals bar by bar."""
    config = cfg or BasisConfig()
    if decision_ts_series is not None and len(decision_ts_series) != len(bars):
        raise ValueError("decision_ts_series length must match bars length")

    signals: List[BasisSignal] = []
    ema_funding: Optional[float] = None
    prev_weight: float = 0.0
    prev_event_ts: int = -1

    for idx, bar in enumerate(bars):
        dec_ts = int(decision_ts_series[idx]) if decision_ts_series is not None else int(bar.arrival_ts_ms)
        # Fail-closed non-monotonic event timestamp guard
        if isinstance(bar.event_ts_ms, int) and not isinstance(bar.event_ts_ms, bool) and prev_event_ts > 0 and bar.event_ts_ms < prev_event_ts:
            sig = _reject_signal(bar, dec_ts, "REJECT_NON_MONOTONIC_TS", ema_funding or 0.0)
            signals.append(sig)
            prev_weight = 0.0
            continue

        sig, ema_funding = compute_basis_signal_bar(
            bar=bar,
            decision_ts_ms=dec_ts,
            prev_ema_funding_ann=ema_funding,
            prev_weight=prev_weight,
            cfg=config,
            reference_equity_usd=reference_equity_usd,
        )
        signals.append(sig)
        prev_weight = sig.target_weight
        if isinstance(bar.event_ts_ms, int) and not isinstance(bar.event_ts_ms, bool) and bar.event_ts_ms > prev_event_ts:
            prev_event_ts = bar.event_ts_ms

    return signals


# ---------------------------------------------------------------------------
# Offline Deterministic Backtest (Execution Realism: Spread, Fees, Partial/Reject)
# ---------------------------------------------------------------------------
def backtest_basis_term_structure(
    bars: Sequence[BasisBar],
    cfg: Optional[BasisConfig] = None,
    initial_equity_usd: float = 100_000.0,
    decision_ts_series: Optional[Sequence[int]] = None,
) -> Dict[str, Any]:
    """Run a strictly causal, offline 2-leg execution-realistic backtest.

    Execution rules:
      - Decision `sig[t]` is computed strictly from bars `<= t` and executed at bar `t`
        close via realistic ask/bid crossing + fees + slippage + tick/lot rounding +
        `$10` minimum notional + depth-capped partial fills.
      - Executed position `exec_w[t]` is held across `(t, t+1]` (`held_t = exec_w[t-1]`).
      - Funding settles on held perp leg (`long pays positive rate`, `short receives`).
    """
    config = cfg or BasisConfig()
    if initial_equity_usd <= 0.0 or not math.isfinite(initial_equity_usd):
        raise ValueError("initial_equity_usd must be finite > 0")

    signals = generate_basis_signals(
        bars=bars,
        cfg=config,
        decision_ts_series=decision_ts_series,
        reference_equity_usd=initial_equity_usd,
    )

    gross_returns: List[float] = []
    net_returns: List[float] = []
    held_weights: List[float] = []
    executed_weights: List[float] = []
    cost_breakdown = {
        "spread_cost": 0.0,
        "fee_cost": 0.0,
        "slippage_cost": 0.0,
        "borrow_cost": 0.0,
        "funding_pnl": 0.0,
    }
    rejected_orders = 0
    partial_fills = 0
    total_trades = 0
    total_turnover = 0.0

    equity = float(initial_equity_usd)
    exec_w = 0.0
    exec_structure = "FLAT"

    for t, (bar, sig) in enumerate(zip(bars, signals)):
        # 1. Realize PnL over (t-1, t] from held position `exec_w` (decided at t-1!)
        held_w = exec_w
        held_weights.append(_clean_float(held_w, 6))

        bar_gross = 0.0
        bar_borrow = 0.0
        bar_funding = 0.0
        if t > 0 and abs(held_w) > 1e-12:
            prev_bar = bars[t - 1]
            # Validate prices for mark-to-market return; if invalid, conservative exit penalty
            valid_mtm = (
                _is_finite_number(prev_bar.perp_bid) and _is_finite_number(prev_bar.perp_ask)
                and _is_finite_number(bar.perp_bid) and _is_finite_number(bar.perp_ask)
                and _is_finite_number(prev_bar.front_fut_bid) and _is_finite_number(prev_bar.front_fut_ask)
                and _is_finite_number(bar.front_fut_bid) and _is_finite_number(bar.front_fut_ask)
                and prev_bar.perp_bid > 0.0 and bar.perp_bid > 0.0
                and prev_bar.front_fut_bid > 0.0 and bar.front_fut_bid > 0.0
            )
            if valid_mtm:
                p0 = 0.5 * (prev_bar.perp_bid + prev_bar.perp_ask)
                p1 = 0.5 * (bar.perp_bid + bar.perp_ask)
                f1_0 = 0.5 * (prev_bar.front_fut_bid + prev_bar.front_fut_ask)
                f1_1 = 0.5 * (bar.front_fut_bid + bar.front_fut_ask)
                dt_days = max(float(bar.bar_hours) / 24.0, 1e-6) if _is_finite_number(bar.bar_hours) and bar.bar_hours > 0 else 1.0

                if exec_structure == "CALENDAR_ROLL_SLOPE" and bar.back_fut_bid is not None and prev_bar.back_fut_bid is not None and bar.back_fut_ask is not None and prev_bar.back_fut_ask is not None:
                    f2_0 = 0.5 * (prev_bar.back_fut_bid + prev_bar.back_fut_ask)
                    f2_1 = 0.5 * (bar.back_fut_bid + bar.back_fut_ask)
                    r_leg1 = (f1_1 - f1_0) / f1_0
                    r_leg2 = (f2_1 - f2_0) / f2_0
                    pair_px_ret = held_w * (r_leg1 - r_leg2)
                    bar_funding = 0.0
                else:
                    # PERP_VS_QUARTERLY: +held_w long perp, -held_w short front future
                    r_perp = (p1 - p0) / p0
                    r_fut = (f1_1 - f1_0) / f1_0
                    pair_px_ret = held_w * (r_perp - r_fut)
                    # Exact funding sign: long pays positive rate, short receives
                    n_settlements = (float(bar.bar_hours) / float(bar.perp_funding_interval_h)) if (
                        _is_finite_number(bar.bar_hours) and int(bar.perp_funding_interval_h) in VALID_FUNDING_INTERVALS_H
                    ) else 0.0
                    f_rate = float(bar.perp_funding_rate) if _is_finite_number(bar.perp_funding_rate) else 0.0
                    bar_funding = -held_w * f_rate * n_settlements

                b_apr = float(bar.borrow_apr) if _is_finite_number(bar.borrow_apr) and bar.borrow_apr >= 0 else 0.0
                h_cut = float(bar.margin_haircut) if _is_finite_number(bar.margin_haircut) and 0 <= bar.margin_haircut < 0.9 else 0.05
                bar_borrow = abs(held_w) * (b_apr + h_cut * config.financing_apr) * (dt_days / DAYS_PER_YEAR)
                bar_gross = pair_px_ret + bar_funding

        # 2. Execute rebalance from `held_w` toward `sig.target_weight` at bar `t` close
        desired_w = sig.target_weight
        delta_w = desired_w - held_w
        bar_spread_cost = 0.0
        bar_fee_cost = 0.0
        bar_slip_cost = 0.0

        if abs(delta_w) > 1e-9:
            is_reduction = abs(desired_w) < abs(held_w) and (desired_w * held_w >= 0.0)
            valid_exec_book = (
                _is_finite_number(bar.perp_bid) and _is_finite_number(bar.perp_ask)
                and bar.perp_bid > 0.0 and bar.perp_ask > bar.perp_bid
                and _is_finite_number(bar.front_fut_bid) and _is_finite_number(bar.front_fut_ask)
                and bar.front_fut_bid > 0.0 and bar.front_fut_ask > bar.front_fut_bid
                and _is_finite_number(bar.available_depth_usd) and bar.available_depth_usd > 0.0
            )
            if not valid_exec_book:
                if not is_reduction:
                    rejected_orders += 1
                    delta_w = 0.0
                else:
                    # Conservative forced unwind penalty when quote unavailable on a risk reduction
                    bar_slip_cost = abs(delta_w) * 0.005 * config.cost_mult
                    exec_w = desired_w
                    total_turnover += abs(delta_w)
                    total_trades += 1
            else:
                req_usd = abs(delta_w) * max(equity, 1.0)
                perp_ref_px = round_to_tick(
                    bar.perp_ask if delta_w > 0 else bar.perp_bid,
                    config.tick_size,
                    "buy" if delta_w > 0 else "sell",
                )
                # Depth-capped partial fill
                max_fill_usd = config.max_depth_participation * float(bar.available_depth_usd)
                if req_usd > max_fill_usd and not is_reduction:
                    fill_usd = max_fill_usd
                    partial_fills += 1
                else:
                    fill_usd = req_usd

                # Lot rounding
                rounded_qty = round_to_lot(fill_usd / max(perp_ref_px, 1e-9), config.lot_size)
                rounded_usd = rounded_qty * perp_ref_px

                # $10 minimum notional filter (never blocks a full reduce-only close!)
                is_full_close = abs(desired_w) < 1e-12 and abs(held_w) > 0.0
                if rounded_usd < config.min_order_usd and not is_full_close:
                    rejected_orders += 1
                    delta_w = 0.0
                else:
                    actual_delta_w = (1.0 if delta_w > 0 else -1.0) * (rounded_usd / max(equity, 1.0)) if not is_full_close else delta_w
                    # Clamp so rounding never overshoots desired target
                    if abs(actual_delta_w) > abs(delta_w):
                        actual_delta_w = delta_w
                    perp_hs_bp = ((bar.perp_ask - bar.perp_bid) / (bar.perp_ask + bar.perp_bid)) * 1e4
                    fut_hs_bp = ((bar.front_fut_ask - bar.front_fut_bid) / (bar.front_fut_ask + bar.front_fut_bid)) * 1e4
                    perp_fee = _venue_fee_bp(bar.perp_venue, config.use_maker_legs)
                    fut_fee = _venue_fee_bp(bar.fut_venue, config.use_maker_legs)

                    turn = abs(actual_delta_w)
                    bar_spread_cost = turn * ((perp_hs_bp + fut_hs_bp) * 1e-4) * config.cost_mult
                    bar_fee_cost = turn * ((perp_fee + fut_fee) * 1e-4) * config.cost_mult
                    bar_slip_cost = turn * ((2.0 * config.slippage_bp) * 1e-4) * config.cost_mult

                    exec_w = held_w + actual_delta_w
                    if abs(exec_w) < 1e-12:
                        exec_w = 0.0
                        exec_structure = "FLAT"
                    elif sig.structure != "FLAT":
                        exec_structure = sig.structure
                    total_turnover += turn
                    total_trades += 1

        executed_weights.append(_clean_float(exec_w, 6))
        bar_total_cost = bar_spread_cost + bar_fee_cost + bar_slip_cost + bar_borrow
        bar_net = bar_gross - bar_total_cost

        equity *= max(1e-6, 1.0 + bar_net)
        gross_returns.append(_clean_float(bar_gross, 8))
        net_returns.append(_clean_float(bar_net, 8))

        cost_breakdown["spread_cost"] += bar_spread_cost
        cost_breakdown["fee_cost"] += bar_fee_cost
        cost_breakdown["slippage_cost"] += bar_slip_cost
        cost_breakdown["borrow_cost"] += bar_borrow
        cost_breakdown["funding_pnl"] += bar_funding

    # Infer periods/year causally from bar_hours of first bar
    bar_h = float(bars[0].bar_hours) if bars and _is_finite_number(bars[0].bar_hours) and bars[0].bar_hours > 0 else 24.0
    periods_per_year = (DAYS_PER_YEAR * 24.0) / bar_h

    return {
        "engine": "basis_term_structure_alpha",
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "candidate_status": CANDIDATE_STATUS,
        "advisory_only": ADVISORY_ONLY,
        "gross_metrics": _compute_return_stats(gross_returns, periods_per_year=periods_per_year),
        "net_metrics": _compute_return_stats(net_returns, periods_per_year=periods_per_year),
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
            "active_signal_bars": sum(1 for s in signals if abs(s.target_weight) > 0.0),
            "rejected_bars": sum(1 for s in signals if s.status.startswith("REJECT_")),
        },
    }


# ---------------------------------------------------------------------------
# Mandatory Lookahead Shuffling Test & Deterministic Synthetic Fixture
# ---------------------------------------------------------------------------
def run_lookahead_shuffling_test(
    bars: Sequence[BasisBar],
    cfg: Optional[BasisConfig] = None,
    cutoff_idx: Optional[int] = None,
    seed: int = 20261122,
) -> Dict[str, Any]:
    """Mutate/shuffle all bars strictly after `cutoff_idx` and assert bit-identical signals <= cutoff_idx."""
    config = cfg or BasisConfig()
    n = len(bars)
    if n < 6:
        raise ValueError("need at least 6 bars for lookahead shuffling test")
    cut = (n // 2) if cutoff_idx is None else int(cutoff_idx)
    if not (1 <= cut < n - 1):
        raise ValueError(f"cutoff_idx must be in [1, {n - 2}], got {cut}")

    base_signals = generate_basis_signals(bars, config)
    rng = random.Random(seed)

    tail = list(bars[cut + 1 :])
    rng.shuffle(tail)
    mutated_tail: List[BasisBar] = []
    for k, b in enumerate(tail):
        orig = bars[cut + 1 + k]
        scale = rng.uniform(0.65, 1.55)
        spot_m = max(1.0, b.spot_px * scale)
        perp_mid = spot_m * rng.uniform(0.995, 1.015)
        front_mid = spot_m * rng.uniform(0.99, 1.06)
        back_mid = spot_m * rng.uniform(0.99, 1.12)
        mutated_tail.append(
            BasisBar(
                event_ts_ms=orig.event_ts_ms,
                arrival_ts_ms=orig.arrival_ts_ms,
                symbol=b.symbol,
                perp_venue=b.perp_venue,
                fut_venue=b.fut_venue,
                spot_px=spot_m,
                perp_bid=perp_mid * 0.9997,
                perp_ask=perp_mid * 1.0003,
                perp_funding_rate=rng.uniform(-0.0005, 0.0008),
                perp_funding_interval_h=b.perp_funding_interval_h,
                front_fut_bid=front_mid * 0.9996,
                front_fut_ask=front_mid * 1.0004,
                front_dte_days=orig.front_dte_days,
                back_fut_bid=back_mid * 0.9995 if orig.back_fut_bid is not None else None,
                back_fut_ask=back_mid * 1.0005 if orig.back_fut_ask is not None else None,
                back_dte_days=orig.back_dte_days,
                available_depth_usd=b.available_depth_usd * rng.uniform(0.3, 2.0),
                borrow_apr=rng.uniform(0.0, 0.08),
                margin_haircut=rng.uniform(0.01, 0.15),
                bar_hours=orig.bar_hours,
            )
        )

    mutated_bars = list(bars[: cut + 1]) + mutated_tail
    mutated_signals = generate_basis_signals(mutated_bars, config)

    mismatches = 0
    for i in range(cut + 1):
        if base_signals[i] != mutated_signals[i]:
            mismatches += 1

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


def make_synthetic_basis_series(
    n_bars: int = 240,
    seed: int = 42,
    symbol: str = "BTC",
    perp_venue: str = "hyperliquid",
    fut_venue: str = "deribit",
) -> List[BasisBar]:
    """Generate a deterministic, realistic daily cross-venue basis term-structure series."""
    rng = random.Random(seed)
    bars: List[BasisBar] = []
    base_ts = 1_735_689_600_000  # 2025-01-01T00:00:00Z
    day_ms = 86_400_000

    spot = 60_000.0
    front_basis_ann = 0.14  # realistic 14% annualized contango
    back_basis_ann = 0.17   # realistic upward-sloping term curve
    funding_ann = 0.06

    for t in range(n_bars):
        # Geometric spot walk with realistic volatility
        spot_ret = rng.gauss(0.0003, 0.024)
        spot = max(5_000.0, spot * math.exp(spot_ret))

        # Mean-reverting basis + funding regimes with noise
        cycle = 0.05 * math.sin(2.0 * math.pi * t / 75.0)
        front_basis_ann = 0.88 * front_basis_ann + 0.12 * (0.12 + cycle) + rng.gauss(0.0, 0.015)
        back_basis_ann = 0.90 * back_basis_ann + 0.10 * (0.15 + 1.15 * cycle) + rng.gauss(0.0, 0.012)
        funding_ann = 0.82 * funding_ann + 0.18 * (0.05 + 0.55 * cycle) + rng.gauss(0.0, 0.025)

        # Deterministic quarterly roll schedule (cycles from 90 DTE down to 6 DTE)
        front_dte = float(90 - (t % 85))
        back_dte = front_dte + 90.0

        # Perp trades close to spot with small funding-coupled premium
        perp_mid = spot * (1.0 + 0.0003 * math.tanh(funding_ann * 4.0) + rng.gauss(0.0, 0.00025))
        front_mid = spot * (1.0 + front_basis_ann * (front_dte / DAYS_PER_YEAR))
        back_mid = spot * (1.0 + back_basis_ann * (back_dte / DAYS_PER_YEAR))

        perp_hs = 0.00018  # 1.8 bp half-spread
        fut_hs = 0.00025   # 2.5 bp half-spread
        back_hs = 0.00032  # 3.2 bp half-spread

        ev_ts = base_ts + t * day_ms
        arr_ts = ev_ts + 250  # 250 ms realistic receipt latency

        bars.append(
            BasisBar(
                event_ts_ms=ev_ts,
                arrival_ts_ms=arr_ts,
                symbol=symbol,
                perp_venue=perp_venue,
                fut_venue=fut_venue,
                spot_px=round(spot, 2),
                perp_bid=round(perp_mid * (1.0 - perp_hs), 2),
                perp_ask=round(perp_mid * (1.0 + perp_hs), 2),
                perp_funding_rate=funding_ann / 8760.0,
                perp_funding_interval_h=1,
                front_fut_bid=round(front_mid * (1.0 - fut_hs), 2),
                front_fut_ask=round(front_mid * (1.0 + fut_hs), 2),
                front_dte_days=front_dte,
                back_fut_bid=round(back_mid * (1.0 - back_hs), 2),
                back_fut_ask=round(back_mid * (1.0 + back_hs), 2),
                back_dte_days=back_dte,
                available_depth_usd=280_000.0 + rng.uniform(-40_000.0, 60_000.0),
                borrow_apr=0.02,
                margin_haircut=0.05,
                bar_hours=24.0,
            )
        )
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

WAVE33_OVERLAY_SCHEMA = "apex.wave33c.basis_term_structure_alpha.v1"
WAVE33_OVERLAY_EXECUTION_MODE = "PAPER_SHADOW_ONLY"
WAVE33_OVERLAY_LIVE_ORDER_CAPABLE = False

_W33_ZERO = _W33_N("0")
_W33_ONE = _W33_N("1")
_W33_HALF = _W33_N("0.5")
_W33_HUNDRED = _W33_N("100")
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

_W33_BOX_TIERS = (
    (_W33_N("130"), _W33_N("0.25"), "CRISIS"),
    (_W33_N("100"), _W33_N("0.50"), "STRESS"),
    (_W33_N("60"), _W33_N("0.75"), "ELEVATED"),
)
_W33_BOX_NO_FINANCE_BP = _W33_N("100")


def _w33_box(ctx, now_ms, max_age_ms, strict, reasons, require_european=False):
    """R2 box-stress throttle (`box_stress` block) -> (multiplier, stress_bp, tier, financing_allowed).
    stress = (box rate - T-bill rate) in bp: >= 60 -> 0.75x, >= 100 -> 0.50x (no new box financing),
    >= 130 -> 0.25x. A block that names a non-European exercise style, or omits it when
    `require_european`, is refused; a malformed one yields a zero multiplier."""
    block = _w33_block(ctx, "box_stress", now_ms, max_age_ms, strict, reasons)
    if block is None:
        return _W33_ONE, None, None, True
    style = _w33_get(block, "exercise_style")
    venue = _w33_get(block, "venue")
    if isinstance(venue, str) and "drift" in venue.strip().lower():
        reasons.append("W33_DRIFT_PROTOCOL_HARD_BLOCKED")
        return _W33_ZERO, None, None, False
    if (style is not None or require_european) and not (
        isinstance(style, str) and style.strip().upper() == "EUROPEAN"
    ):
        reasons.append("W33_BOX_NOT_EUROPEAN")
        return _W33_ZERO, None, None, False
    stress = _w33_val(_w33_get(block, "stress_bp"))
    if stress is None:
        rate = _w33_val(_w33_get(block, "box_rate_ann_pct"))
        bill = _w33_val(_w33_get(block, "tbill_rate_ann_pct"))
        stress = None if rate is None or bill is None else (rate - bill) * _W33_HUNDRED
    if stress is None:
        reasons.append("W33_INVALID_BOX_STRESS")
        return _W33_ZERO, None, None, False
    for floor, mult, tier in _W33_BOX_TIERS:
        if stress >= floor:
            return mult, stress, tier, stress < _W33_BOX_NO_FINANCE_BP
    return _W33_ONE, stress, "NORMAL", True

_W33_BOX_SPREAD_MIN_BP = _W33_N("200")  # R2: box-financed carry only while the spread is above 2 %/yr
_W33_H5_WINDOW_MIN = _W33_N("10")  # minutes before a funding settlement that count as the H5 drift window


def apply_wave33_infra_overlay(signal, context=None, *, strict=False, max_age_ms=_W33_MAX_AGE_MS):
    """Opt-in Wave 33 overlay for a `BasisSignal`. Pure and advisory: returns a decision record (it never
    mutates `signal` and places nothing); the caller applies `size_multiplier` / `adjusted_target_weight`.

    `context` keys (optional; bad blocks fail closed, missing ones only under `strict`):
      * `box_financed` (strict bool, default False): the carry leg is financed by a box spread. If so, R2 must
        show `(carry - box rate) > 200 bp` (carry = `carry_ann_pct`, else `signal.gross_yield_ann` x 100) and a
        European `box_stress` block whose stress is below 100 bp (no new box financing at 100 bp or more);
      * `box_stress`: R1/R2 box rate vs T-bill rate: throttles 0.75x / 0.50x / 0.25x at 60 / 100 / 130 bp;
      * `settlement_clock`: H5/H6 funding-settlement clock (`minutes_to_settlement`, `interval_h` in 1 | 4 | 8):
        inside the 10-minute H5 drift window size is halved; a non-8 h interval flags the H6 schedule mismatch;
      * `o4`, `venue`, `flash_lender`, `flash_fee_bp`: O4 / Drift / Kamino 0 bp safety vetoes.
    A flat signal (`direction == 0`), `reduce_only=True` or an exit `action` (HALT, FLATTEN, ...) is never
    gated."""
    max_age_ms = _w33_check_age(max_age_ms)
    ctx = {} if context is None else context
    symbol = _w33_symbol(signal, ctx)
    direction = _w33_get(signal, "direction")
    flat = isinstance(direction, int) and not isinstance(direction, bool) and direction == 0
    if flat or _w33_risk_reducing(ctx):
        return _w33_result("basis_term_structure_alpha", symbol, True, (), _W33_ONE, {})
    now_ms = _w33_ts(_w33_get(ctx, "now_ms"))
    reasons = _w33_safety_vetoes(ctx, symbol, now_ms, max_age_ms, strict)
    comps = {}
    financed = _w33_get(ctx, "box_financed", False)
    if not isinstance(financed, bool):
        reasons.append("W33_INVALID_BOX_FINANCED")
        financed = False
    box_mult, stress, tier, financing_ok = _w33_box(
        ctx, now_ms, max_age_ms, strict or financed, reasons, require_european=financed
    )
    comps["box_stress"] = {"stress_bp": stress, "tier": tier, "multiplier": box_mult}
    if financed:
        block = _w33_get(ctx, "box_stress")
        box_rate = _w33_val(_w33_get(block, "box_rate_ann_pct")) if block is not None else None
        carry = _w33_val(_w33_get(ctx, "carry_ann_pct"))
        if carry is None:
            gross = _w33_val(_w33_get(signal, "gross_yield_ann"))
            carry = None if gross is None else gross * _W33_HUNDRED
        if box_rate is None or carry is None:
            reasons.append("W33_INVALID_BOX_FINANCING_INPUTS")
        else:
            spread_bp = (carry - box_rate) * _W33_HUNDRED
            comps["box_financing"] = {"spread_bp": spread_bp, "min_spread_bp": _W33_BOX_SPREAD_MIN_BP}
            if spread_bp <= _W33_BOX_SPREAD_MIN_BP:
                reasons.append("W33_R2_BOX_SPREAD_NOT_ABOVE_200BP")
            if not financing_ok:
                reasons.append("W33_R2_BOX_FINANCING_BLOCKED_AT_STRESS")
    clock_mult = _W33_ONE
    h5 = h6 = False
    clock = _w33_block(ctx, "settlement_clock", now_ms, max_age_ms, strict, reasons)
    if clock is not None:
        minutes = _w33_val(_w33_get(clock, "minutes_to_settlement"))
        interval = _w33_get(clock, "interval_h")
        if minutes is None or minutes < _W33_ZERO or isinstance(interval, bool) or interval not in (1, 4, 8):
            reasons.append("W33_INVALID_SETTLEMENT_CLOCK")
        else:
            h5 = minutes <= _W33_H5_WINDOW_MIN
            h6 = interval != 8
            clock_mult = _W33_HALF if h5 else _W33_ONE
        comps["settlement_clock"] = {"h5_drift_window": h5, "h6_schedule_mismatch": h6, "multiplier": clock_mult}
    res = _w33_result("basis_term_structure_alpha", symbol, False, reasons, box_mult * clock_mult, comps,
                      h5_drift_window=h5, h6_schedule_mismatch=h6)
    res["adjusted_target_weight"] = _w33_scaled_weight(signal, res["size_multiplier"])
    return res
