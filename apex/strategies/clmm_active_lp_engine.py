"""Delta-Hedged Active Concentrated Liquidity (CLMM) LP & LVR Optimization Engine.

Pure offline mathematical & strictly causal replay library: Python stdlib + numpy only.
Zero network calls, zero filesystem I/O, zero transaction signing or key material.
All exported dicts are strictly JSON-safe (no NaN or Infinity values).

Adheres strictly to docs/GROUND_TRUTH.md sections 0, 1, 5, and 6 (math spec first,
pure deterministic functions, causal timestamp discipline, execution realism).
Full formal specification: docs/pending/STRAT_CLMM_ACTIVE_LP_LVR.md.

Mathematical Specification (Summary)
------------------------------------
1. Exact Uniswap V3/V4 Concentrated Liquidity Inventory & Greeks on [Pa, Pb]:
   Let s = sqrt(P), sa = sqrt(Pa), sb = sqrt(Pb), s_tilde = clip(s, sa, sb).
       x(P)     = L * (1 / s_tilde - 1 / sb)          (base token reserves)
       y(P)     = L * (s_tilde - sa)                  (quote USD reserves)
       V(P)     = x(P) * P + y(P)                     (total USD value, C^1 continuous)
       Delta(P) = dV/dP = x(P)                        (exact everywhere)
       Gamma(P) = d^2V/dP^2 = -0.5 * L * P^(-3/2)     if Pa < P < Pb (short gamma)
                            = 0.0                     if P <= Pa or P >= Pb
       M(P)     = 2 * sqrt(P) / (2*sqrt(P) - sa - P/sb)  if Pa < P < Pb else 0.0
                (exact active capital concentration multiplier vs full-range Uniswap V2)

2. Closed-Form Instantaneous LVR (Milionis-Moallemi-Roughgarden-Zhang 2022):
       dLVR/dt  = 0.5 * |Gamma(P)| * sigma^2 * P^2 = 0.25 * L * sqrt(P) * sigma^2
       LVR_APR  = (dLVR/dt) / V(P) = (sigma^2 / 8) * M(P; Pa, Pb)
   Properties: exact V2 limit sigma^2 / 8, quadratic in sigma (2x vol -> 4x LVR),
   inversely proportional to range half-width w, zero outside (Pa, Pb).

3. Pool Economics, Friction & Anti-Toxicity Gate (Hyperliquid Perp Hedge Baseline):
   - Hyperliquid perp fee baseline (docs/GROUND_TRUTH.md §1.1): 4.5 bp taker / 1.5 bp maker.
   - Hyperliquid funding sign (docs/GROUND_TRUTH.md §1.1): positive rate means longs pay
     shorts; our short perp hedge receives +alpha_base * hedge_funding_ann.
   - Expected range exits/year (Brownian first-exit theorem):
       lambda_recenter = sigma^2 / (|ln(1 - w)| * ln(1 + w))
   - Deploy iff Fee_APR > 0 and
       Fee_APR + Hedge_Funding_APR > LVR_APR + Gas_APR + Recenter_Swap_APR
                                     + Hedge_Slippage_APR + Safety_Hurdle_APR.

4. Causal Bar-by-Bar Replay (simulate_delta_hedged_clmm):
   Processes bars t = 0..N-1 strictly causally using observations <= t only.
   Compares Unhedged CLMM LP vs Delta-Hedged Active CLMM LP vs 50/50 HODL with exact
   bar-by-bar LVR = x_{t-1}*(P_t - P_{t-1}) - (V_t - V_{t-1}) >= 0 and full P&L
   conservation to float64 precision.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any, Dict, FrozenSet, List, Optional, Sequence, Tuple

import numpy as np

EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False

BP_DIVISOR = 10_000.0
DAYS_PER_YEAR = 365.0
HOURS_PER_YEAR = 8_760.0

# Hyperliquid perpetual fee defaults (docs/GROUND_TRUTH.md §1.1)
DEFAULT_HL_TAKER_BP = 4.5
DEFAULT_HL_MAKER_BP = 1.5

DEFAULT_HEDGE_BAND_DELTA_FRAC = 0.05
DEFAULT_SAFETY_HURDLE_APR = 0.05
DEFAULT_WIDTH_GRID_PCT: Tuple[float, ...] = (0.02, 0.05, 0.08, 0.12, 0.20, 0.35)

STATUS_OPTIMAL_RANGE_FOUND = "OPTIMAL_RANGE_FOUND"
STATUS_NO_VIABLE_RANGE = "NO_VIABLE_RANGE"


def _json_safe_float(val: float) -> Optional[float]:
    """Return a clean JSON-safe Python float, converting non-finite values to None."""
    if not math.isfinite(val):
        return None
    return float(val)


def _validate_positive_finite(val: float, name: str) -> float:
    fval = float(val)
    if not math.isfinite(fval) or fval <= 0.0:
        raise ValueError(f"{name} must be finite and > 0, got {val!r}")
    return fval


def _validate_nonneg_finite(val: float, name: str) -> float:
    fval = float(val)
    if not math.isfinite(fval) or fval < 0.0:
        raise ValueError(f"{name} must be finite and >= 0, got {val!r}")
    return fval


def _validate_range(pa: float, pb: float) -> Tuple[float, float]:
    fpa = _validate_positive_finite(pa, "pa")
    fpb = _validate_positive_finite(pb, "pb")
    if fpb <= fpa:
        raise ValueError(f"pb must be strictly greater than pa, got pa={pa!r}, pb={pb!r}")
    return fpa, fpb


def _validate_half_width(width_pct: float) -> float:
    fw = float(width_pct)
    if not math.isfinite(fw) or not (0.0 < fw < 1.0):
        raise ValueError(f"range_half_width_pct must be finite and in (0, 1), got {width_pct!r}")
    return fw


@dataclass(frozen=True)
class CLMMPosition:
    """Immutable snapshot of a Uniswap V3/V4 or HyperEVM CLMM liquidity position."""

    pool_id: str
    liquidity: float
    pa: float
    pb: float
    entry_price: float
    capital_usd: float
    fee_tier: float = 0.0005
    base_symbol: str = "ETH"
    quote_symbol: str = "USDC"

    def __post_init__(self) -> None:
        if not self.pool_id:
            raise ValueError("pool_id must be non-empty")
        _validate_nonneg_finite(self.liquidity, "liquidity")
        _validate_range(self.pa, self.pb)
        _validate_positive_finite(self.entry_price, "entry_price")
        _validate_nonneg_finite(self.capital_usd, "capital_usd")
        ft = float(self.fee_tier)
        if not math.isfinite(ft) or not (0.0 <= ft < 1.0):
            raise ValueError(f"fee_tier must be finite and in [0, 1), got {self.fee_tier!r}")

    @classmethod
    def from_capital(
        cls,
        pool_id: str,
        capital_usd: float,
        price: float,
        pa: float,
        pb: float,
        *,
        fee_tier: float = 0.0005,
        base_symbol: str = "ETH",
        quote_symbol: str = "USDC",
    ) -> "CLMMPosition":
        """Construct a CLMMPosition by solving exact liquidity L from USD capital."""
        liq = clmm_liquidity_from_capital(capital_usd, price, pa, pb)
        return cls(
            pool_id=pool_id,
            liquidity=liq,
            pa=float(pa),
            pb=float(pb),
            entry_price=float(price),
            capital_usd=float(capital_usd),
            fee_tier=float(fee_tier),
            base_symbol=base_symbol,
            quote_symbol=quote_symbol,
        )

    def state_at(self, price: float) -> Dict[str, Any]:
        """Evaluate exact reserves, USD value, delta, gamma, and concentration at price."""
        return clmm_state_at_price(self.liquidity, price, self.pa, self.pb)

    def lvr_apr_at(self, price: float, ann_vol: float) -> float:
        """Evaluate exact instantaneous LVR APR at price and annualized volatility."""
        return compute_instantaneous_lvr_apr(price, self.pa, self.pb, ann_vol)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "pool_id": self.pool_id,
            "base_symbol": self.base_symbol,
            "quote_symbol": self.quote_symbol,
            "liquidity": float(self.liquidity),
            "pa": float(self.pa),
            "pb": float(self.pb),
            "entry_price": float(self.entry_price),
            "capital_usd": float(self.capital_usd),
            "fee_tier": float(self.fee_tier),
        }


@dataclass(frozen=True)
class PoolEconomics:
    """Economic profile of a concentrated liquidity pool for LVR vs fee scoring."""

    pool_id: str
    base_symbol: str
    quote_symbol: str
    spot_price: float
    daily_volume_usd: float
    pool_tvl_usd: float
    fee_tier: float
    ann_vol: float
    active_liquidity_tvl_share: float = 1.0
    pool_avg_concentration: float = 1.0
    protocol: str = "uniswap_v3"
    chain: str = "arbitrum"

    def __post_init__(self) -> None:
        if not self.pool_id:
            raise ValueError("pool_id must be non-empty")
        _validate_positive_finite(self.spot_price, "spot_price")
        _validate_nonneg_finite(self.daily_volume_usd, "daily_volume_usd")
        _validate_positive_finite(self.pool_tvl_usd, "pool_tvl_usd")
        ft = float(self.fee_tier)
        if not math.isfinite(ft) or not (0.0 <= ft < 1.0):
            raise ValueError(f"fee_tier must be finite and in [0, 1), got {self.fee_tier!r}")
        _validate_nonneg_finite(self.ann_vol, "ann_vol")
        share = float(self.active_liquidity_tvl_share)
        if not math.isfinite(share) or not (0.0 < share <= 1.0):
            raise ValueError(
                f"active_liquidity_tvl_share must be finite and in (0, 1], got {self.active_liquidity_tvl_share!r}"
            )
        conc = float(self.pool_avg_concentration)
        if not math.isfinite(conc) or conc < 1.0:
            raise ValueError(
                f"pool_avg_concentration must be finite and >= 1.0, got {self.pool_avg_concentration!r}"
            )

    @property
    def active_tvl_usd(self) -> float:
        return float(self.pool_tvl_usd * self.active_liquidity_tvl_share)

    @property
    def base_v2_fee_apr(self) -> float:
        """Full-range V2-equivalent annualized fee yield per unit of virtual depth."""
        return float(
            DAYS_PER_YEAR
            * self.daily_volume_usd
            * self.fee_tier
            / (self.active_tvl_usd * self.pool_avg_concentration)
        )

    @property
    def base_v2_lvr_apr(self) -> float:
        """Full-range Uniswap V2 LVR APR = sigma^2 / 8."""
        return float(0.125 * self.ann_vol * self.ann_vol)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "pool_id": self.pool_id,
            "base_symbol": self.base_symbol,
            "quote_symbol": self.quote_symbol,
            "spot_price": float(self.spot_price),
            "daily_volume_usd": float(self.daily_volume_usd),
            "pool_tvl_usd": float(self.pool_tvl_usd),
            "fee_tier": float(self.fee_tier),
            "ann_vol": float(self.ann_vol),
            "active_liquidity_tvl_share": float(self.active_liquidity_tvl_share),
            "pool_avg_concentration": float(self.pool_avg_concentration),
            "protocol": self.protocol,
            "chain": self.chain,
            "base_v2_fee_apr": self.base_v2_fee_apr,
            "base_v2_lvr_apr": self.base_v2_lvr_apr,
        }


# ---------------------------------------------------------------------------
# 1. Exact Uniswap V3/V4 Concentrated Liquidity Math & Greeks
# ---------------------------------------------------------------------------


def clmm_liquidity_from_capital(
    capital_usd: float,
    price: float,
    pa: float,
    pb: float,
) -> float:
    """Compute exact Uniswap V3/V4 liquidity L from USD capital at spot price in [pa, pb].

    Works across all three price regions (below pa, inside (pa, pb), above pb) via the
    continuous clamped-sqrt-price unit-value identity:
        v_unit(P) = (1 / s_tilde - 1 / sqrt(pb)) * P + (s_tilde - sqrt(pa)) > 0
        L = capital_usd / v_unit(P)
    """
    cap = _validate_nonneg_finite(capital_usd, "capital_usd")
    px = _validate_positive_finite(price, "price")
    fpa, fpb = _validate_range(pa, pb)
    if cap == 0.0:
        return 0.0

    sp = math.sqrt(px)
    sa = math.sqrt(fpa)
    sb = math.sqrt(fpb)
    s_tilde = min(max(sp, sa), sb)

    x_unit = (1.0 / s_tilde) - (1.0 / sb)
    y_unit = s_tilde - sa
    v_unit = x_unit * px + y_unit
    return float(cap / v_unit)


def clmm_state_at_price(
    liquidity: float,
    price: float,
    pa: float,
    pb: float,
) -> Dict[str, Any]:
    """Compute exact CLMM reserves, USD value, Greeks (delta, gamma), and V2 multiplier.

    Active interior convention:
        - in_range is True iff pa < price < pb (both reserves positive, short gamma).
        - Outside or on range boundaries (price <= pa or price >= pb), inventory is
          single-sided, gamma_base_per_usd == 0.0, and active concentration_multiplier == 0.0.
    """
    liq = _validate_nonneg_finite(liquidity, "liquidity")
    px = _validate_positive_finite(price, "price")
    fpa, fpb = _validate_range(pa, pb)

    sp = math.sqrt(px)
    sa = math.sqrt(fpa)
    sb = math.sqrt(fpb)

    if px <= fpa:
        in_range = False
        range_status = "BELOW_RANGE"
        x_base = liq * ((1.0 / sa) - (1.0 / sb))
        y_quote = 0.0
        gamma_base_per_usd = 0.0
        concentration_multiplier = 0.0
    elif px >= fpb:
        in_range = False
        range_status = "ABOVE_RANGE"
        x_base = 0.0
        y_quote = liq * (sb - sa)
        gamma_base_per_usd = 0.0
        concentration_multiplier = 0.0
    else:
        in_range = True
        range_status = "IN_RANGE"
        x_base = liq * ((1.0 / sp) - (1.0 / sb))
        y_quote = liq * (sp - sa)
        gamma_base_per_usd = -0.5 * liq * (px ** -1.5)
        unit_val = 2.0 * sp - sa - (px / sb)
        concentration_multiplier = (2.0 * sp) / unit_val

    base_value_usd = x_base * px
    quote_value_usd = y_quote
    value_usd = base_value_usd + quote_value_usd

    # Exact envelope-theorem identity: dV/dP == x(P) everywhere (continuous at Pa and Pb)
    delta_base = x_base
    delta_usd = delta_base * px
    dollar_gamma_usd = 0.5 * gamma_base_per_usd * px * px

    if value_usd > 0.0:
        base_weight = base_value_usd / value_usd
        quote_weight = quote_value_usd / value_usd
    else:
        base_weight = 0.0
        quote_weight = 0.0

    return {
        "price": float(px),
        "pa": float(fpa),
        "pb": float(fpb),
        "liquidity": float(liq),
        "x": float(x_base),
        "y": float(y_quote),
        "base_value_usd": float(base_value_usd),
        "quote_value_usd": float(quote_value_usd),
        "value_usd": float(value_usd),
        "base_weight": float(base_weight),
        "quote_weight": float(quote_weight),
        "in_range": bool(in_range),
        "range_status": range_status,
        "delta_base": float(delta_base),
        "delta_usd": float(delta_usd),
        "gamma_base_per_usd": float(gamma_base_per_usd),
        "dollar_gamma_usd": float(dollar_gamma_usd),
        "concentration_multiplier": float(concentration_multiplier),
    }


# ---------------------------------------------------------------------------
# 2. Closed-Form Instantaneous LVR & Pool Economics Scoring
# ---------------------------------------------------------------------------


def compute_instantaneous_lvr_usd_per_year(
    liquidity: float,
    price: float,
    pa: float,
    pb: float,
    ann_vol: float,
) -> float:
    """Compute exact instantaneous dollar LVR bleed per year: 0.25 * L * sqrt(P) * sigma^2.

    Equals 0.5 * |gamma(P)| * sigma^2 * P^2 inside (pa, pb), and 0.0 outside.
    """
    liq = _validate_nonneg_finite(liquidity, "liquidity")
    px = _validate_positive_finite(price, "price")
    fpa, fpb = _validate_range(pa, pb)
    vol = _validate_nonneg_finite(ann_vol, "ann_vol")

    if not (fpa < px < fpb) or vol == 0.0 or liq == 0.0:
        return 0.0
    return float(0.25 * liq * math.sqrt(px) * vol * vol)


def compute_instantaneous_lvr_apr(
    price: float,
    pa: float,
    pb: float,
    ann_vol: float,
) -> float:
    """Compute scale-invariant instantaneous LVR APR for a CLMM range [pa, pb].

    Exact formula (Milionis-Moallemi-Roughgarden-Zhang 2022):
        LVR_APR = (0.5 * |gamma(P)| * sigma^2 * P^2) / V(P)
                = (sigma^2 / 8) * M(P; pa, pb)
    where M(P; pa, pb) = 2*sqrt(P) / (2*sqrt(P) - sqrt(pa) - P/sqrt(pb)).
    Returns 0.0 outside (pa, pb) or when ann_vol == 0.
    """
    px = _validate_positive_finite(price, "price")
    fpa, fpb = _validate_range(pa, pb)
    vol = _validate_nonneg_finite(ann_vol, "ann_vol")

    if not (fpa < px < fpb) or vol == 0.0:
        return 0.0

    sp = math.sqrt(px)
    sa = math.sqrt(fpa)
    sb = math.sqrt(fpb)
    concentration = (2.0 * sp) / (2.0 * sp - sa - (px / sb))
    return float(0.125 * vol * vol * concentration)


def expected_recenters_per_year(
    range_half_width_pct: float,
    ann_vol: float,
) -> float:
    """Expected annual range-exit frequency from Brownian first-passage theory.

    For log-price Z_t = sigma * W_t exiting (ln(1 - w), ln(1 + w)):
        E[tau] = |ln(1 - w)| * ln(1 + w) / sigma^2
        lambda = 1 / E[tau] = sigma^2 / (|ln(1 - w)| * ln(1 + w))
    """
    w = _validate_half_width(range_half_width_pct)
    vol = _validate_nonneg_finite(ann_vol, "ann_vol")
    if vol == 0.0:
        return 0.0
    log_product = abs(math.log(1.0 - w)) * math.log(1.0 + w)
    return float((vol * vol) / log_product)


def score_clmm_pool_economics(
    pool_econ: PoolEconomics,
    range_half_width_pct: float,
    capital_usd: float,
    hedge_funding_ann: float = 0.0,
    gas_usd_per_rebalance: float = 2.0,
    hedge_fee_bp: float = DEFAULT_HL_TAKER_BP,
    *,
    hedge_slippage_bp: float = 0.0,
    hedge_band_delta_frac: float = DEFAULT_HEDGE_BAND_DELTA_FRAC,
    safety_hurdle_apr: float = DEFAULT_SAFETY_HURDLE_APR,
    rebalance_checks_per_year: float = HOURS_PER_YEAR,
) -> Dict[str, Any]:
    """Score a CLMM pool + range width on Fee APR, LVR APR, funding carry, and friction.

    Deployment Gate:
        deploy_recommended == True iff
            fee_apr > 0
            AND fee_apr + hedge_funding_apr > lvr_apr + rebalance_gas_apr
                                              + recenter_swap_apr + hedge_slippage_apr
                                              + safety_hurdle_apr.
    """
    if not isinstance(pool_econ, PoolEconomics):
        raise TypeError(f"pool_econ must be PoolEconomics, got {type(pool_econ).__name__}")
    w = _validate_half_width(range_half_width_pct)
    cap = _validate_positive_finite(capital_usd, "capital_usd")
    fund_ann = float(hedge_funding_ann)
    if not math.isfinite(fund_ann):
        raise ValueError(f"hedge_funding_ann must be finite, got {hedge_funding_ann!r}")
    gas = _validate_nonneg_finite(gas_usd_per_rebalance, "gas_usd_per_rebalance")
    h_fee_bp = _validate_nonneg_finite(hedge_fee_bp, "hedge_fee_bp")
    h_slip_bp = _validate_nonneg_finite(hedge_slippage_bp, "hedge_slippage_bp")
    band = _validate_positive_finite(hedge_band_delta_frac, "hedge_band_delta_frac")
    hurdle = _validate_nonneg_finite(safety_hurdle_apr, "safety_hurdle_apr")
    checks_yr = _validate_positive_finite(rebalance_checks_per_year, "rebalance_checks_per_year")

    px = pool_econ.spot_price
    pa = px * (1.0 - w)
    pb = px * (1.0 + w)

    liq = clmm_liquidity_from_capital(cap, px, pa, pb)
    state = clmm_state_at_price(liq, px, pa, pb)
    conc = state["concentration_multiplier"]
    alpha_base = state["base_weight"]

    # Finite-pool active liquidity share (prevents >100% fee capture / captures self-dilution)
    pool_equiv_depth = pool_econ.active_tvl_usd * pool_econ.pool_avg_concentration
    ours_equiv_depth = cap * conc
    active_fee_share = ours_equiv_depth / (pool_equiv_depth + ours_equiv_depth)

    fee_apr = (DAYS_PER_YEAR * pool_econ.daily_volume_usd * pool_econ.fee_tier * active_fee_share) / cap
    lvr_apr = compute_instantaneous_lvr_apr(px, pa, pb, pool_econ.ann_vol)
    lvr_usd_yr = compute_instantaneous_lvr_usd_per_year(liq, px, pa, pb, pool_econ.ann_vol)

    # Short perp hedge receives positive funding (GROUND_TRUTH.md §1.1)
    hedge_funding_apr = alpha_base * fund_ann

    # Brownian first-exit recentering frequency
    recenters_yr = expected_recenters_per_year(w, pool_econ.ann_vol)
    expected_dwell_days = _json_safe_float(DAYS_PER_YEAR / recenters_yr) if recenters_yr > 0.0 else None

    rebalance_gas_apr = (recenters_yr * gas) / cap
    recenter_swap_apr = 0.5 * recenters_yr * pool_econ.fee_tier

    # Discrete perp delta-hedge turnover: band renewal bounded by Leland discrete-grid cadence
    vol = pool_econ.ann_vol
    if vol > 0.0:
        turnover_band = (vol * vol) * (conc * conc) / (16.0 * band)
        turnover_grid = 0.25 * conc * math.sqrt(2.0 / math.pi) * vol * math.sqrt(checks_yr)
        in_range_hedge_turnover = min(turnover_band, turnover_grid)
    else:
        in_range_hedge_turnover = 0.0
    recenter_hedge_turnover = 0.5 * recenters_yr
    expected_hedge_turnover_ann = in_range_hedge_turnover + recenter_hedge_turnover

    hedge_cost_rate = (h_fee_bp + h_slip_bp) / BP_DIVISOR
    hedge_slippage_apr = expected_hedge_turnover_ann * hedge_cost_rate

    gross_yield_apr = fee_apr + hedge_funding_apr
    total_rebalance_cost_apr = rebalance_gas_apr + recenter_swap_apr + hedge_slippage_apr
    total_drag_apr = lvr_apr + total_rebalance_cost_apr
    net_expected_apr = gross_yield_apr - total_drag_apr
    excess_over_hurdle_apr = net_expected_apr - hurdle

    rejection_reasons: List[str] = []
    if fee_apr <= 0.0:
        rejection_reasons.append("zero_fee_volume")
    if gross_yield_apr <= lvr_apr:
        rejection_reasons.append("lvr_exceeds_fee_and_funding")
    if net_expected_apr <= 0.0:
        rejection_reasons.append("negative_net_expected_apr")
    elif net_expected_apr <= hurdle:
        rejection_reasons.append("below_safety_hurdle")

    deploy_recommended = bool((fee_apr > 0.0) and (net_expected_apr > hurdle))

    return {
        "pool_id": pool_econ.pool_id,
        "base_symbol": pool_econ.base_symbol,
        "quote_symbol": pool_econ.quote_symbol,
        "spot_price": float(px),
        "range_half_width_pct": float(w),
        "pa": float(pa),
        "pb": float(pb),
        "capital_usd": float(cap),
        "liquidity": float(liq),
        "concentration_multiplier": float(conc),
        "active_fee_share": float(active_fee_share),
        "initial_base_weight": float(alpha_base),
        "fee_apr": float(fee_apr),
        "hedge_funding_apr": float(hedge_funding_apr),
        "gross_yield_apr": float(gross_yield_apr),
        "lvr_apr": float(lvr_apr),
        "lvr_usd_per_year": float(lvr_usd_yr),
        "rebalance_gas_apr": float(rebalance_gas_apr),
        "recenter_swap_apr": float(recenter_swap_apr),
        "hedge_slippage_apr": float(hedge_slippage_apr),
        "gas_and_rebalance_apr": float(total_rebalance_cost_apr),
        "total_drag_apr": float(total_drag_apr),
        "net_expected_apr": float(net_expected_apr),
        "safety_hurdle_apr": float(hurdle),
        "excess_over_hurdle_apr": float(excess_over_hurdle_apr),
        "expected_recenters_per_year": float(recenters_yr),
        "expected_dwell_days": expected_dwell_days,
        "expected_hedge_turnover_ann": float(expected_hedge_turnover_ann),
        "hedge_fee_bp": float(h_fee_bp),
        "hedge_slippage_bp": float(h_slip_bp),
        "gas_usd_per_rebalance": float(gas),
        "deploy_recommended": deploy_recommended,
        "rejection_reasons": rejection_reasons,
    }


def optimize_clmm_range_width(
    pool_econ: PoolEconomics,
    capital_usd: float,
    width_grid_pct: Sequence[float] = DEFAULT_WIDTH_GRID_PCT,
    hedge_funding_ann: float = 0.0,
    gas_usd_per_rebalance: float = 2.0,
    hedge_fee_bp: float = DEFAULT_HL_TAKER_BP,
    *,
    hedge_slippage_bp: float = 0.0,
    hedge_band_delta_frac: float = DEFAULT_HEDGE_BAND_DELTA_FRAC,
    safety_hurdle_apr: float = DEFAULT_SAFETY_HURDLE_APR,
    rebalance_checks_per_year: float = HOURS_PER_YEAR,
) -> Dict[str, Any]:
    """Scan candidate range half-widths and pick the optimal width maximizing Net APR.

    Returns status == 'NO_VIABLE_RANGE' and deploy_recommended == False if every
    candidate width loses to LVR + friction or fails the safety hurdle.
    """
    widths = list(width_grid_pct)
    if not widths:
        raise ValueError("width_grid_pct must contain at least one candidate width")

    candidates: List[Dict[str, Any]] = []
    for w in widths:
        score = score_clmm_pool_economics(
            pool_econ=pool_econ,
            range_half_width_pct=w,
            capital_usd=capital_usd,
            hedge_funding_ann=hedge_funding_ann,
            gas_usd_per_rebalance=gas_usd_per_rebalance,
            hedge_fee_bp=hedge_fee_bp,
            hedge_slippage_bp=hedge_slippage_bp,
            hedge_band_delta_frac=hedge_band_delta_frac,
            safety_hurdle_apr=safety_hurdle_apr,
            rebalance_checks_per_year=rebalance_checks_per_year,
        )
        candidates.append(score)

    viable = [c for c in candidates if c["deploy_recommended"]]
    if viable:
        # Maximize net_expected_apr; break exact ties in favor of wider (lower-gamma) range
        best = max(viable, key=lambda c: (c["net_expected_apr"], c["range_half_width_pct"]))
        return {
            "status": STATUS_OPTIMAL_RANGE_FOUND,
            "deploy_recommended": True,
            "pool_id": pool_econ.pool_id,
            "capital_usd": float(capital_usd),
            "safety_hurdle_apr": float(safety_hurdle_apr),
            "optimal_range_half_width_pct": float(best["range_half_width_pct"]),
            "optimal_pa": float(best["pa"]),
            "optimal_pb": float(best["pb"]),
            "best_net_expected_apr": float(best["net_expected_apr"]),
            "optimal_score": best,
            "rejection_reason": None,
            "candidates": candidates,
        }

    least_bad = max(candidates, key=lambda c: (c["net_expected_apr"], c["range_half_width_pct"]))
    return {
        "status": STATUS_NO_VIABLE_RANGE,
        "deploy_recommended": False,
        "pool_id": pool_econ.pool_id,
        "capital_usd": float(capital_usd),
        "safety_hurdle_apr": float(safety_hurdle_apr),
        "optimal_range_half_width_pct": None,
        "optimal_pa": None,
        "optimal_pb": None,
        "best_net_expected_apr": float(least_bad["net_expected_apr"]),
        "optimal_score": None,
        "rejection_reason": (
            f"All {len(candidates)} candidate widths fail LVR + friction + safety hurdle "
            f"(best net APR {least_bad['net_expected_apr']:.4f} vs hurdle {safety_hurdle_apr:.4f})"
        ),
        "candidates": candidates,
    }


# ---------------------------------------------------------------------------
# 3. Strictly Causal Bar-by-Bar Replay Simulator
# ---------------------------------------------------------------------------


def _in_range_overlap_fraction(prev_price: float, curr_price: float, pa: float, pb: float) -> float:
    """Fraction of the bar's price segment [min(p0, p1), max(p0, p1)] inside [pa, pb]."""
    if prev_price == curr_price:
        return 1.0 if (pa < curr_price < pb) else 0.0
    lo = min(prev_price, curr_price)
    hi = max(prev_price, curr_price)
    overlap = max(0.0, min(hi, pb) - max(lo, pa))
    return float(overlap / (hi - lo))


def _compute_equity_metrics(equity_curve: Sequence[float], bars_per_year: float) -> Dict[str, float]:
    """Compute exact return, annualized Sharpe ratio, and max drawdown from equity series."""
    eq = np.asarray(equity_curve, dtype=np.float64)
    n = int(eq.size)
    if n == 0:
        return {
            "final_equity_usd": 0.0,
            "total_return": 0.0,
            "total_return_pct": 0.0,
            "net_sharpe": 0.0,
            "max_drawdown": 0.0,
            "max_drawdown_pct": 0.0,
        }

    init_eq = float(eq[0])
    final_eq = float(eq[-1])
    total_ret = ((final_eq - init_eq) / init_eq) if init_eq > 0.0 else 0.0

    # Max drawdown (positive fraction in [0, 1])
    running_peak = np.maximum.accumulate(eq)
    with np.errstate(divide="ignore", invalid="ignore"):
        dds = np.where(running_peak > 0.0, (running_peak - eq) / running_peak, 0.0)
    max_dd = float(np.max(dds)) if dds.size > 0 else 0.0
    if not math.isfinite(max_dd) or max_dd < 0.0:
        max_dd = 0.0

    # Bar-to-bar simple returns for annualized Sharpe
    if n >= 2:
        prev = eq[:-1]
        curr = eq[1:]
        with np.errstate(divide="ignore", invalid="ignore"):
            rets = np.where(prev > 0.0, (curr - prev) / prev, 0.0)
        rets = np.where(np.isfinite(rets), rets, 0.0)
        mean_r = float(np.mean(rets))
        std_r = float(np.std(rets, ddof=1)) if rets.size > 1 else 0.0
        sharpe = (mean_r / std_r) * math.sqrt(bars_per_year) if std_r > 1e-12 else 0.0
    else:
        sharpe = 0.0

    if not math.isfinite(sharpe):
        sharpe = 0.0

    return {
        "final_equity_usd": float(final_eq),
        "total_return": float(total_ret),
        "total_return_pct": float(total_ret * 100.0),
        "net_sharpe": float(sharpe),
        "max_drawdown": float(max_dd),
        "max_drawdown_pct": float(max_dd * 100.0),
    }


def simulate_delta_hedged_clmm(
    price_series: Sequence[float],
    volume_series: Sequence[float],
    pool_tvl_usd: float,
    fee_tier: float,
    capital_usd: float,
    range_half_width_pct: float = 0.08,
    hedge_band_delta_frac: float = DEFAULT_HEDGE_BAND_DELTA_FRAC,
    gas_usd: float = 2.0,
    hedge_fee_bp: float = DEFAULT_HL_TAKER_BP,
    funding_series: Optional[Sequence[float]] = None,
    *,
    bar_hours: float = 1.0,
    pool_avg_concentration: float = 1.0,
    active_liquidity_tvl_share: float = 1.0,
    recenter_on_exit: bool = True,
    recenter_swap_fee_mult: float = 1.0,
    hedge_slippage_bp: float = 0.0,
) -> Dict[str, Any]:
    """Deterministic, strictly causal bar-by-bar replay of CLMM LP strategies.

    Compares three matched portfolios initialized at bar 0 with identical capital_usd:
      1. unhedged_clmm:     Active CLMM LP (earns swap fees, recenters on range exit).
      2. delta_hedged_clmm: Active CLMM LP + dynamic short perpetual hedge targeting
                            q_perp = -x(P) within hedge_band_delta_frac tolerance band.
      3. hodl_50_50:        Passive 50% base / 50% quote buy-and-hold benchmark.

    Causal Invariant (docs/GROUND_TRUTH.md §0.2, §6.1, §6.5):
      Every bar t computation depends strictly on inputs at indices <= t.
      Scrambling prices, volumes, or funding at indices > t0 leaves all bar outputs
      at indices <= t0 bit-for-bit invariant.

    Funding Convention (docs/GROUND_TRUTH.md §1.1):
      funding_series[t] is the fractional funding rate settled at bar t close
      (e.g., 0.0000125 per hourly bar = 10.95%/yr). Positive rate means longs pay
      shorts, so a short perp hedge receives +(-q_perp) * P_t * funding_series[t].
    """
    prices = [float(p) for p in price_series]
    volumes = [float(v) for v in volume_series]
    n_bars = len(prices)
    if n_bars == 0:
        raise ValueError("price_series must be non-empty")
    if len(volumes) != n_bars:
        raise ValueError(
            f"volume_series length ({len(volumes)}) must match price_series length ({n_bars})"
        )

    if funding_series is None:
        funding = [0.0] * n_bars
    else:
        funding = [float(r) for r in funding_series]
        if len(funding) != n_bars:
            raise ValueError(
                f"funding_series length ({len(funding)}) must match price_series length ({n_bars})"
            )

    for idx in range(n_bars):
        if not math.isfinite(prices[idx]) or prices[idx] <= 0.0:
            raise ValueError(f"price_series[{idx}] must be finite and > 0, got {prices[idx]!r}")
        if not math.isfinite(volumes[idx]) or volumes[idx] < 0.0:
            raise ValueError(f"volume_series[{idx}] must be finite and >= 0, got {volumes[idx]!r}")
        if not math.isfinite(funding[idx]):
            raise ValueError(f"funding_series[{idx}] must be finite, got {funding[idx]!r}")

    tvl = _validate_positive_finite(pool_tvl_usd, "pool_tvl_usd")
    ft = float(fee_tier)
    if not math.isfinite(ft) or not (0.0 <= ft < 1.0):
        raise ValueError(f"fee_tier must be finite and in [0, 1), got {fee_tier!r}")
    cap = _validate_positive_finite(capital_usd, "capital_usd")
    w = _validate_half_width(range_half_width_pct)
    band = _validate_nonneg_finite(hedge_band_delta_frac, "hedge_band_delta_frac")
    gas = _validate_nonneg_finite(gas_usd, "gas_usd")
    h_fee_bp = _validate_nonneg_finite(hedge_fee_bp, "hedge_fee_bp")
    h_slip_bp = _validate_nonneg_finite(hedge_slippage_bp, "hedge_slippage_bp")
    b_hours = _validate_positive_finite(bar_hours, "bar_hours")
    p_conc = float(pool_avg_concentration)
    if not math.isfinite(p_conc) or p_conc < 1.0:
        raise ValueError(f"pool_avg_concentration must be finite and >= 1.0, got {pool_avg_concentration!r}")
    act_share = float(active_liquidity_tvl_share)
    if not math.isfinite(act_share) or not (0.0 < act_share <= 1.0):
        raise ValueError(
            f"active_liquidity_tvl_share must be finite and in (0, 1], got {active_liquidity_tvl_share!r}"
        )
    swap_mult = _validate_nonneg_finite(recenter_swap_fee_mult, "recenter_swap_fee_mult")

    perp_cost_rate = (h_fee_bp + h_slip_bp) / BP_DIVISOR
    pool_equiv_tvl = tvl * act_share * p_conc
    bars_per_year = HOURS_PER_YEAR / b_hours

    # --- Bar 0 Initialization (uses strictly price[0] only) ---
    p0 = prices[0]
    pa0 = p0 * (1.0 - w)
    pb0 = p0 * (1.0 + w)
    liq0 = clmm_liquidity_from_capital(cap, p0, pa0, pb0)
    st0 = clmm_state_at_price(liq0, p0, pa0, pb0)

    # Benchmark: 50/50 HODL
    hodl_x = (0.5 * cap) / p0
    hodl_y = 0.5 * cap

    # Unhedged CLMM state
    u_pa, u_pb, u_liq = pa0, pb0, liq0
    u_x, u_y, u_val = st0["x"], st0["y"], st0["value_usd"]
    u_cash = 0.0
    u_fee_cum = 0.0
    u_lp_pnl_cum = 0.0
    u_lvr_cum = 0.0
    u_gas_cum = 0.0
    u_swap_cum = 0.0
    u_recenter_count = 0

    # Delta-Hedged CLMM state
    h_pa, h_pb, h_liq = pa0, pb0, liq0
    h_x, h_y, h_val = st0["x"], st0["y"], st0["value_usd"]
    h_q_perp = -h_x  # Short perp matching initial base delta
    init_hedge_fee = abs(h_q_perp) * p0 * perp_cost_rate
    h_cash = -init_hedge_fee
    h_fee_cum = 0.0
    h_lp_pnl_cum = 0.0
    h_lvr_cum = 0.0
    h_hedge_price_pnl_cum = 0.0
    h_funding_pnl_cum = 0.0
    h_gas_cum = 0.0
    h_swap_cum = 0.0
    h_hedge_fee_cum = init_hedge_fee
    h_recenter_count = 0
    h_hedge_rebal_count = 0

    unhedged_equity_series: List[float] = [u_val + u_cash]
    hedged_equity_series: List[float] = [h_val + h_cash]
    hodl_equity_series: List[float] = [hodl_x * p0 + hodl_y]

    bars: List[Dict[str, Any]] = [
        {
            "bar": 0,
            "price": float(p0),
            "volume_usd": float(volumes[0]),
            "funding_rate": float(funding[0]),
            "unhedged": {
                "pa": float(u_pa),
                "pb": float(u_pb),
                "in_range": bool(st0["in_range"]),
                "x": float(u_x),
                "y": float(u_y),
                "lp_value_usd": float(u_val),
                "cash_usd": float(u_cash),
                "equity_usd": float(u_val + u_cash),
                "bar_fee_usd": 0.0,
                "bar_lvr_usd": 0.0,
                "bar_gas_usd": 0.0,
                "bar_recenter_swap_usd": 0.0,
                "recentered": False,
            },
            "delta_hedged": {
                "pa": float(h_pa),
                "pb": float(h_pb),
                "in_range": bool(st0["in_range"]),
                "x": float(h_x),
                "y": float(h_y),
                "lp_value_usd": float(h_val),
                "cash_usd": float(h_cash),
                "equity_usd": float(h_val + h_cash),
                "perp_units": float(h_q_perp),
                "net_delta_base": float(h_x + h_q_perp),
                "bar_fee_usd": 0.0,
                "bar_lvr_usd": 0.0,
                "bar_hedge_price_pnl_usd": 0.0,
                "bar_funding_pnl_usd": 0.0,
                "bar_gas_usd": 0.0,
                "bar_recenter_swap_usd": 0.0,
                "bar_hedge_fee_usd": float(init_hedge_fee),
                "recentered": False,
                "hedge_rebalanced": False,
            },
            "hodl_50_50": {
                "equity_usd": float(hodl_x * p0 + hodl_y),
            },
        }
    ]

    # --- Strict Causal Bar Walk: t = 1 .. n_bars - 1 ---
    for t in range(1, n_bars):
        p_prev = prices[t - 1]
        p_curr = prices[t]
        vol_t = volumes[t]
        fund_t = funding[t]
        dp = p_curr - p_prev

        # ------------------------------------------------------------------
        # A. Unhedged CLMM transition (t-1 -> t)
        # ------------------------------------------------------------------
        u_st = clmm_state_at_price(u_liq, p_curr, u_pa, u_pb)
        u_val_new = u_st["value_usd"]
        u_lp_dpnl = u_val_new - u_val
        u_bar_lvr = max(0.0, u_x * dp - u_lp_dpnl)

        # Causal swap fee earned on interval overlap with [u_pa, u_pb]
        u_overlap = _in_range_overlap_fraction(p_prev, p_curr, u_pa, u_pb)
        if u_overlap > 0.0 and vol_t > 0.0 and u_liq > 0.0 and ft > 0.0:
            p_mid = min(max(0.5 * (p_prev + p_curr), u_pa), u_pb)
            l_pool = pool_equiv_tvl / (2.0 * math.sqrt(p_mid))
            u_share = u_liq / (l_pool + u_liq)
            u_bar_fee = u_overlap * vol_t * ft * u_share
        else:
            u_bar_fee = 0.0

        u_cash += u_bar_fee
        u_fee_cum += u_bar_fee
        u_lp_pnl_cum += u_lp_dpnl
        u_lvr_cum += u_bar_lvr
        u_x, u_y, u_val = u_st["x"], u_st["y"], u_val_new
        u_in_range = u_st["in_range"]

        u_bar_gas = 0.0
        u_bar_swap = 0.0
        u_recentered = False

        if recenter_on_exit and (not u_in_range) and u_val > 0.0:
            new_pa = p_curr * (1.0 - w)
            new_pb = p_curr * (1.0 + w)
            new_liq = clmm_liquidity_from_capital(u_val, p_curr, new_pa, new_pb)
            new_st = clmm_state_at_price(new_liq, p_curr, new_pa, new_pb)
            swap_notional = abs(new_st["x"] - u_x) * p_curr
            u_bar_swap = swap_notional * ft * swap_mult
            u_bar_gas = gas

            u_cash -= (u_bar_gas + u_bar_swap)
            u_gas_cum += u_bar_gas
            u_swap_cum += u_bar_swap
            u_pa, u_pb, u_liq = new_pa, new_pb, new_liq
            u_x, u_y, u_val = new_st["x"], new_st["y"], new_st["value_usd"]
            u_in_range = new_st["in_range"]
            u_recenter_count += 1
            u_recentered = True

        u_eq = u_val + u_cash
        unhedged_equity_series.append(u_eq)

        # ------------------------------------------------------------------
        # B. Delta-Hedged Active CLMM transition (t-1 -> t)
        # ------------------------------------------------------------------
        h_st = clmm_state_at_price(h_liq, p_curr, h_pa, h_pb)
        h_val_new = h_st["value_usd"]
        h_lp_dpnl = h_val_new - h_val
        h_bar_lvr = max(0.0, h_x * dp - h_lp_dpnl)

        # Swap fees over (t-1, t]
        h_overlap = _in_range_overlap_fraction(p_prev, p_curr, h_pa, h_pb)
        if h_overlap > 0.0 and vol_t > 0.0 and h_liq > 0.0 and ft > 0.0:
            p_mid_h = min(max(0.5 * (p_prev + p_curr), h_pa), h_pb)
            l_pool_h = pool_equiv_tvl / (2.0 * math.sqrt(p_mid_h))
            h_share = h_liq / (l_pool_h + h_liq)
            h_bar_fee = h_overlap * vol_t * ft * h_share
        else:
            h_bar_fee = 0.0

        # Perp mark-to-market price PnL & funding settlement on position held into bar t
        h_bar_hedge_pnl = h_q_perp * dp
        h_bar_funding_pnl = (-h_q_perp) * p_curr * fund_t

        h_cash += h_bar_fee + h_bar_hedge_pnl + h_bar_funding_pnl
        h_fee_cum += h_bar_fee
        h_lp_pnl_cum += h_lp_dpnl
        h_lvr_cum += h_bar_lvr
        h_hedge_price_pnl_cum += h_bar_hedge_pnl
        h_funding_pnl_cum += h_bar_funding_pnl
        h_x, h_y, h_val = h_st["x"], h_st["y"], h_val_new
        h_in_range = h_st["in_range"]

        h_bar_gas = 0.0
        h_bar_swap = 0.0
        h_recentered = False

        if recenter_on_exit and (not h_in_range):
            pre_recenter_eq = h_val + h_cash
            target_lp_cap = min(cap, max(0.0, pre_recenter_eq))
            if target_lp_cap > 0.0:
                new_pa_h = p_curr * (1.0 - w)
                new_pb_h = p_curr * (1.0 + w)
                new_liq_h = clmm_liquidity_from_capital(target_lp_cap, p_curr, new_pa_h, new_pb_h)
                new_st_h = clmm_state_at_price(new_liq_h, p_curr, new_pa_h, new_pb_h)
                # Conserve total equity across LP/cash transfer before friction
                h_cash += (h_val - new_st_h["value_usd"])
                swap_notional_h = abs(new_st_h["x"] - h_x) * p_curr
                h_bar_swap = swap_notional_h * ft * swap_mult
                h_bar_gas = gas

                h_cash -= (h_bar_gas + h_bar_swap)
                h_gas_cum += h_bar_gas
                h_swap_cum += h_bar_swap
                h_pa, h_pb, h_liq = new_pa_h, new_pb_h, new_liq_h
                h_x, h_y, h_val = new_st_h["x"], new_st_h["y"], new_st_h["value_usd"]
                h_in_range = new_st_h["in_range"]
                h_recenter_count += 1
                h_recentered = True

        # Perp delta-hedge band check (rebalance on recenter OR band breach)
        net_delta = h_x + h_q_perp
        ref_notional = max(h_val, 1e-12)
        delta_err_frac = (abs(net_delta) * p_curr) / ref_notional
        should_rebalance_hedge = h_recentered or (
            delta_err_frac > band if band > 0.0 else abs(net_delta) > 1e-12
        )

        h_bar_hedge_fee = 0.0
        h_hedge_rebalanced = False
        if should_rebalance_hedge and abs(net_delta) > 1e-12:
            target_q_perp = -h_x
            dq = target_q_perp - h_q_perp
            trade_notional = abs(dq) * p_curr
            h_bar_hedge_fee = trade_notional * perp_cost_rate
            h_cash -= h_bar_hedge_fee
            h_hedge_fee_cum += h_bar_hedge_fee
            h_q_perp = target_q_perp
            h_hedge_rebal_count += 1
            h_hedge_rebalanced = True

        h_eq = h_val + h_cash
        hedged_equity_series.append(h_eq)

        # ------------------------------------------------------------------
        # C. 50/50 HODL benchmark
        # ------------------------------------------------------------------
        hodl_eq = hodl_x * p_curr + hodl_y
        hodl_equity_series.append(hodl_eq)

        bars.append(
            {
                "bar": t,
                "price": float(p_curr),
                "volume_usd": float(vol_t),
                "funding_rate": float(fund_t),
                "unhedged": {
                    "pa": float(u_pa),
                    "pb": float(u_pb),
                    "in_range": bool(u_in_range),
                    "x": float(u_x),
                    "y": float(u_y),
                    "lp_value_usd": float(u_val),
                    "cash_usd": float(u_cash),
                    "equity_usd": float(u_eq),
                    "bar_fee_usd": float(u_bar_fee),
                    "bar_lvr_usd": float(u_bar_lvr),
                    "bar_gas_usd": float(u_bar_gas),
                    "bar_recenter_swap_usd": float(u_bar_swap),
                    "recentered": bool(u_recentered),
                },
                "delta_hedged": {
                    "pa": float(h_pa),
                    "pb": float(h_pb),
                    "in_range": bool(h_in_range),
                    "x": float(h_x),
                    "y": float(h_y),
                    "lp_value_usd": float(h_val),
                    "cash_usd": float(h_cash),
                    "equity_usd": float(h_eq),
                    "perp_units": float(h_q_perp),
                    "net_delta_base": float(h_x + h_q_perp),
                    "bar_fee_usd": float(h_bar_fee),
                    "bar_lvr_usd": float(h_bar_lvr),
                    "bar_hedge_price_pnl_usd": float(h_bar_hedge_pnl),
                    "bar_funding_pnl_usd": float(h_bar_funding_pnl),
                    "bar_gas_usd": float(h_bar_gas),
                    "bar_recenter_swap_usd": float(h_bar_swap),
                    "bar_hedge_fee_usd": float(h_bar_hedge_fee),
                    "recentered": bool(h_recentered),
                    "hedge_rebalanced": bool(h_hedge_rebalanced),
                },
                "hodl_50_50": {
                    "equity_usd": float(hodl_eq),
                },
            }
        )

    # --- Summary Metrics across all three strategies ---
    u_metrics = _compute_equity_metrics(unhedged_equity_series, bars_per_year)
    h_metrics = _compute_equity_metrics(hedged_equity_series, bars_per_year)
    hodl_metrics = _compute_equity_metrics(hodl_equity_series, bars_per_year)

    hodl_final = hodl_equity_series[-1]
    u_principal_only_final = cap + u_lp_pnl_cum
    realized_il_vs_hodl_usd = hodl_final - u_principal_only_final

    u_summary = {
        **u_metrics,
        "initial_capital_usd": float(cap),
        "net_pnl_usd": float(unhedged_equity_series[-1] - cap),
        "fee_income_usd": float(u_fee_cum),
        "lp_price_pnl_usd": float(u_lp_pnl_cum),
        "realized_lvr_usd": float(u_lvr_cum),
        "realized_lvr_pct": float((u_lvr_cum / cap) * 100.0),
        "realized_il_vs_hodl_usd": float(realized_il_vs_hodl_usd),
        "realized_il_vs_hodl_pct": float((realized_il_vs_hodl_usd / cap) * 100.0),
        "hedge_price_pnl_usd": 0.0,
        "hedge_funding_pnl_usd": 0.0,
        "hedge_fee_burn_usd": 0.0,
        "hedge_net_pnl_usd": 0.0,
        "gas_burn_usd": float(u_gas_cum),
        "recenter_swap_cost_usd": float(u_swap_cum),
        "range_recenter_count": int(u_recenter_count),
        "hedge_rebalance_count": 0,
        "rebalance_count": int(u_recenter_count),
    }

    h_hedge_net_pnl = h_hedge_price_pnl_cum + h_funding_pnl_cum - h_hedge_fee_cum
    h_summary = {
        **h_metrics,
        "initial_capital_usd": float(cap),
        "net_pnl_usd": float(hedged_equity_series[-1] - cap),
        "fee_income_usd": float(h_fee_cum),
        "lp_price_pnl_usd": float(h_lp_pnl_cum),
        "realized_lvr_usd": float(h_lvr_cum),
        "realized_lvr_pct": float((h_lvr_cum / cap) * 100.0),
        "realized_il_vs_hodl_usd": float(hodl_final - (cap + h_lp_pnl_cum)),
        "realized_il_vs_hodl_pct": float(((hodl_final - (cap + h_lp_pnl_cum)) / cap) * 100.0),
        "hedge_price_pnl_usd": float(h_hedge_price_pnl_cum),
        "hedge_funding_pnl_usd": float(h_funding_pnl_cum),
        "hedge_fee_burn_usd": float(h_hedge_fee_cum),
        "hedge_net_pnl_usd": float(h_hedge_net_pnl),
        "gas_burn_usd": float(h_gas_cum),
        "recenter_swap_cost_usd": float(h_swap_cum),
        "range_recenter_count": int(h_recenter_count),
        "hedge_rebalance_count": int(h_hedge_rebal_count),
        "rebalance_count": int(h_recenter_count + h_hedge_rebal_count),
    }

    hodl_summary = {
        **hodl_metrics,
        "initial_capital_usd": float(cap),
        "net_pnl_usd": float(hodl_final - cap),
        "fee_income_usd": 0.0,
        "realized_lvr_usd": 0.0,
        "gas_burn_usd": 0.0,
        "rebalance_count": 0,
    }

    drawdown_reduction_abs = u_summary["max_drawdown"] - h_summary["max_drawdown"]
    drawdown_reduction_rel = (
        (drawdown_reduction_abs / u_summary["max_drawdown"])
        if u_summary["max_drawdown"] > 1e-12
        else 0.0
    )

    return {
        "config": {
            "n_bars": int(n_bars),
            "pool_tvl_usd": float(tvl),
            "fee_tier": float(ft),
            "capital_usd": float(cap),
            "range_half_width_pct": float(w),
            "hedge_band_delta_frac": float(band),
            "gas_usd": float(gas),
            "hedge_fee_bp": float(h_fee_bp),
            "hedge_slippage_bp": float(h_slip_bp),
            "bar_hours": float(b_hours),
            "pool_avg_concentration": float(p_conc),
            "active_liquidity_tvl_share": float(act_share),
            "recenter_on_exit": bool(recenter_on_exit),
            "recenter_swap_fee_mult": float(swap_mult),
        },
        "unhedged_clmm": u_summary,
        "delta_hedged_clmm": h_summary,
        "hodl_50_50": hodl_summary,
        "comparison": {
            "hedged_minus_unhedged_pnl_usd": float(
                h_summary["net_pnl_usd"] - u_summary["net_pnl_usd"]
            ),
            "hedged_minus_hodl_pnl_usd": float(
                h_summary["net_pnl_usd"] - hodl_summary["net_pnl_usd"]
            ),
            "drawdown_reduction_abs": float(drawdown_reduction_abs),
            "drawdown_reduction_rel": float(drawdown_reduction_rel),
            "price_return_pct": float(((prices[-1] / prices[0]) - 1.0) * 100.0),
        },
        "bars": bars,
    }


__all__ = [
    "EXECUTION_MODE",
    "PAPER_SHADOW_ONLY",
    "LIVE_ORDER_CAPABLE",
    "BP_DIVISOR",
    "DAYS_PER_YEAR",
    "HOURS_PER_YEAR",
    "DEFAULT_HL_TAKER_BP",
    "DEFAULT_HL_MAKER_BP",
    "DEFAULT_HEDGE_BAND_DELTA_FRAC",
    "DEFAULT_SAFETY_HURDLE_APR",
    "DEFAULT_WIDTH_GRID_PCT",
    "STATUS_OPTIMAL_RANGE_FOUND",
    "STATUS_NO_VIABLE_RANGE",
    "CLMMPosition",
    "PoolEconomics",
    "clmm_liquidity_from_capital",
    "clmm_state_at_price",
    "compute_instantaneous_lvr_usd_per_year",
    "compute_instantaneous_lvr_apr",
    "expected_recenters_per_year",
    "score_clmm_pool_economics",
    "optimize_clmm_range_width",
    "simulate_delta_hedged_clmm",
    # Wave 29-A opt-in exact-precision multi-tick CLMM, Token-2022 & LVR breakeven helpers
    "DRIFT_PROGRAM_ID",
    "Q64",
    "FEE_RATE_DENOM_PPM",
    "MIN_SQRT_PRICE_X64",
    "MAX_SQRT_PRICE_X64",
    "DriftBlockedError",
    "is_drift_blocked",
    "assert_not_drift",
    "Token2022TransferFeeTier",
    "Token2022TransferFeeConfig",
    "evaluate_token2022_transfer_fee",
    "ClmmTickNode",
    "ClmmMultiTickPoolSpec",
    "ClmmMultiTickQuote",
    "price_to_sqrt_price_x64",
    "quote_clmm_multi_tick_exact",
    "compute_lvr_fee_tier_breakeven",
]


# ---------------------------------------------------------------------------
# Wave 29-A Opt-In: Multi-Tick Exact CLMM Quoting, Zero-Liq Gap Crossing,
# Token-2022 Epoch Transfer-Fee Guard & Exact LVR vs Fee-Tier Breakeven
# ---------------------------------------------------------------------------

DRIFT_PROGRAM_ID: str = "dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH"
_BLOCKED_DRIFT_IDS: FrozenSet[str] = frozenset(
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

Q64: int = 1 << 64
FEE_RATE_DENOM_PPM: int = 1_000_000
BPS_DENOM_INT: int = 10_000
MIN_SQRT_PRICE_X64: int = 4_295_048_016
MAX_SQRT_PRICE_X64: int = 79_226_673_515_401_279_992_447_579_055
_DEC_SCALE: int = 10**18


class DriftBlockedError(ValueError):
    """Raised fail-closed whenever blocked Drift protocol identifiers appear in CLMM quoting."""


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


def assert_not_drift(*values: Any, context: str = "clmm_active_lp_engine") -> None:
    for val in values:
        if is_drift_blocked(val):
            raise DriftBlockedError(f"DRIFT_PROTOCOL_BLOCKED ({context}): rejected {val!r}")


def _w29_require_int(
    value: Any,
    name: str,
    *,
    min_value: Optional[int] = None,
    max_value: Optional[int] = None,
) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an exact int, got {value!r}")
    if min_value is not None and value < min_value:
        raise ValueError(f"{name} must be >= {min_value}, got {value}")
    if max_value is not None and value > max_value:
        raise ValueError(f"{name} must be <= {max_value}, got {value}")
    return value


def _w29_ceil_div(numerator: int, denominator: int) -> int:
    if denominator <= 0:
        raise ValueError("denominator must be > 0")
    if numerator < 0:
        raise ValueError("numerator must be >= 0")
    if numerator == 0:
        return 0
    return -((-numerator) // denominator)


def _w29_parse_dec_str(raw: str, name: str) -> Tuple[int, int]:
    s = raw.strip()
    if not s:
        raise ValueError(f"{name} cannot be empty")
    if s.lower() in {"nan", "+nan", "-nan", "inf", "+inf", "-inf", "infinity", "+infinity", "-infinity"}:
        raise ValueError(f"{name} must be finite, got {raw!r}")
    sign = 1
    if s[0] == "+":
        s = s[1:]
    elif s[0] == "-":
        sign = -1
        s = s[1:]
    if not s:
        raise ValueError(f"{name} is not a valid decimal: {raw!r}")
    exp10 = 0
    if "e" in s or "E" in s:
        parts = s.lower().split("e")
        if len(parts) != 2 or not parts[0] or not parts[1]:
            raise ValueError(f"{name} has invalid scientific notation: {raw!r}")
        mant_s, exp_s = parts
        try:
            exp10 = int(exp_s)
        except ValueError as exc:
            raise ValueError(f"{name} has invalid exponent: {raw!r}") from exc
        if abs(exp10) > 100:
            raise ValueError(f"{name} exponent out of range: {raw!r}")
    else:
        mant_s = s
    if "." in mant_s:
        parts = mant_s.split(".")
        if len(parts) != 2:
            raise ValueError(f"{name} has multiple decimal points: {raw!r}")
        w_s, f_s = parts
        if (not w_s and not f_s) or (w_s and not w_s.isdigit()) or (f_s and not f_s.isdigit()):
            raise ValueError(f"{name} is not a valid decimal: {raw!r}")
        digits = (w_s or "0") + f_s
        exp10 -= len(f_s)
    else:
        if not mant_s.isdigit():
            raise ValueError(f"{name} is not a valid decimal: {raw!r}")
        digits = mant_s
    num = sign * int(digits)
    if exp10 >= 0:
        num *= 10**exp10
        den = 1
    else:
        den = 10 ** (-exp10)
    g = math.gcd(abs(num), den)
    return num // g, den // g


def _w29_parse_rational(
    value: Any,
    name: str,
    *,
    non_negative: bool = True,
    strictly_positive: bool = False,
) -> Tuple[int, int]:
    """Parse ``Decimal`` / ``int`` / ``str`` / finite ``float`` into an exact reduced ratio (num, den)."""
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{name} must be a finite numeric value, got {value!r}")
    if isinstance(value, int):
        num, den = value, 1
    elif hasattr(value, "is_finite") and hasattr(value, "as_integer_ratio"):
        if not value.is_finite():
            raise ValueError(f"{name} must be finite, got {value!r}")
        num, den = value.as_integer_ratio()
    elif isinstance(value, str):
        num, den = _w29_parse_dec_str(value, name)
    elif isinstance(value, (float, np.floating)):
        fv = float(value)
        if not math.isfinite(fv):
            raise ValueError(f"{name} must be finite, got {value!r}")
        num, den = _w29_parse_dec_str(repr(fv), name)
    elif isinstance(value, np.integer):
        num, den = int(value), 1
    else:
        raise ValueError(f"{name} has unsupported numeric type: {type(value).__name__}")
    if strictly_positive and num <= 0:
        raise ValueError(f"{name} must be > 0, got {value!r}")
    if non_negative and num < 0:
        raise ValueError(f"{name} must be >= 0, got {value!r}")
    return num, den


def _w29_format_decimal(numerator: int, denominator: int, places: int = 12) -> str:
    if denominator <= 0:
        raise ValueError("denominator must be > 0")
    neg = numerator < 0
    abs_num = abs(numerator)
    scale = 10**places
    q, r = divmod(abs_num * scale, denominator)
    if 2 * r > denominator or (2 * r == denominator and (q % 2 == 1)):
        q += 1
    if q == 0:
        return "0"
    whole, frac = divmod(q, scale)
    prefix = "-" if neg else ""
    if places == 0 or frac == 0:
        return f"{prefix}{whole}"
    return f"{prefix}{whole}.{str(frac).rjust(places, '0').rstrip('0')}"


def price_to_sqrt_price_x64(price: Any) -> int:
    """Convert an exact positive ``Decimal`` / ``str`` / ``int`` price into exact Q64.64 sqrt price."""
    num, den = _w29_parse_rational(price, "price", non_negative=True, strictly_positive=True)
    sqrt_x64 = math.isqrt((num << 128) // den)
    if not (MIN_SQRT_PRICE_X64 <= sqrt_x64 <= MAX_SQRT_PRICE_X64):
        raise ValueError(
            f"sqrt_price_x64 ({sqrt_x64}) outside [{MIN_SQRT_PRICE_X64}, {MAX_SQRT_PRICE_X64}]"
        )
    return sqrt_x64


@dataclass(frozen=True)
class Token2022TransferFeeTier:
    """Single epoch schedule entry from a Token-2022 TransferFeeConfig extension."""

    epoch: int
    transfer_fee_bps: int
    maximum_fee: int

    def __post_init__(self) -> None:
        _w29_require_int(self.epoch, "epoch", min_value=0)
        _w29_require_int(self.transfer_fee_bps, "transfer_fee_bps", min_value=0, max_value=BPS_DENOM_INT)
        _w29_require_int(self.maximum_fee, "maximum_fee", min_value=0)


@dataclass(frozen=True)
class Token2022TransferFeeConfig:
    """Epoch-aware Token-2022 transfer fee & extension safety configuration."""

    older_transfer_fee: Token2022TransferFeeTier
    newer_transfer_fee: Token2022TransferFeeTier
    has_transfer_hook: bool = False
    has_unsupported_extension: bool = False
    mint: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.older_transfer_fee, Token2022TransferFeeTier):
            raise TypeError("older_transfer_fee must be Token2022TransferFeeTier")
        if not isinstance(self.newer_transfer_fee, Token2022TransferFeeTier):
            raise TypeError("newer_transfer_fee must be Token2022TransferFeeTier")
        if not isinstance(self.has_transfer_hook, bool):
            raise TypeError("has_transfer_hook must be a bool")
        if not isinstance(self.has_unsupported_extension, bool):
            raise TypeError("has_unsupported_extension must be a bool")
        assert_not_drift(self.mint, context="Token2022TransferFeeConfig")

    def active_tier(self, current_epoch: int) -> Token2022TransferFeeTier:
        ep = _w29_require_int(current_epoch, "current_epoch", min_value=0)
        if ep >= self.newer_transfer_fee.epoch:
            return self.newer_transfer_fee
        return self.older_transfer_fee


def evaluate_token2022_transfer_fee(
    amount_raw: int,
    config: Optional[Token2022TransferFeeConfig],
    current_epoch: Optional[int] = None,
    *,
    reject_hooks: bool = True,
) -> Dict[str, Any]:
    """Fail-closed Token-2022 epoch transfer-fee guard with exact integer ceiling deduction."""
    amt = _w29_require_int(amount_raw, "amount_raw", min_value=0)
    if config is None:
        return {
            "amount_raw": amt,
            "fee_raw": 0,
            "net_amount_raw": amt,
            "active_epoch": current_epoch,
            "transfer_fee_bps": 0,
            "maximum_fee": 0,
            "capped_at_max": False,
            "extension_present": False,
        }
    if not isinstance(config, Token2022TransferFeeConfig):
        raise TypeError("config must be Token2022TransferFeeConfig or None")
    if config.has_transfer_hook and reject_hooks:
        raise ValueError("TOKEN2022_TRANSFER_HOOK_FORBIDDEN: transfer hooks are refused fail-closed")
    if config.has_unsupported_extension:
        raise ValueError("TOKEN2022_UNSUPPORTED_EXTENSION: unknown Token-2022 extension refused fail-closed")
    if current_epoch is None:
        raise ValueError("TOKEN2022_EPOCH_REQUIRED: current_epoch is mandatory when TransferFeeConfig is set")

    tier = config.active_tier(current_epoch)
    if amt == 0 or tier.transfer_fee_bps == 0:
        fee_raw = 0
        capped = False
    else:
        uncapped = _w29_ceil_div(amt * tier.transfer_fee_bps, BPS_DENOM_INT)
        capped = uncapped > tier.maximum_fee
        fee_raw = min(tier.maximum_fee, uncapped)
    net_raw = max(0, amt - fee_raw)
    return {
        "amount_raw": amt,
        "fee_raw": fee_raw,
        "net_amount_raw": net_raw,
        "active_epoch": int(tier.epoch),
        "transfer_fee_bps": int(tier.transfer_fee_bps),
        "maximum_fee": int(tier.maximum_fee),
        "capped_at_max": bool(capped),
        "extension_present": True,
    }


@dataclass(frozen=True)
class ClmmTickNode:
    """Initialized CLMM tick boundary with exact Q64.64 sqrt price and signed liquidity delta."""

    tick_index: int
    liquidity_net: int
    sqrt_price_x64: Optional[int] = None
    price: Optional[Any] = None

    def __post_init__(self) -> None:
        _w29_require_int(self.tick_index, "tick_index")
        _w29_require_int(self.liquidity_net, "liquidity_net")
        if self.sqrt_price_x64 is not None:
            _w29_require_int(
                self.sqrt_price_x64,
                "sqrt_price_x64",
                min_value=MIN_SQRT_PRICE_X64,
                max_value=MAX_SQRT_PRICE_X64,
            )
        elif self.price is not None:
            resolved = price_to_sqrt_price_x64(self.price)
            object.__setattr__(self, "sqrt_price_x64", resolved)
        else:
            raise ValueError("ClmmTickNode requires either sqrt_price_x64 or exact price")

    @property
    def resolved_sqrt_price_x64(self) -> int:
        assert self.sqrt_price_x64 is not None
        return self.sqrt_price_x64


@dataclass(frozen=True)
class ClmmMultiTickPoolSpec:
    """Immutable multi-tick CLMM state for exact-integer/Decimal swap quoting with gap crossing."""

    pool_id: str
    venue: str
    token0: str
    token1: str
    sqrt_price_x64: int
    liquidity: int
    tick_current: int
    fee_ppm: int
    ticks: Tuple[ClmmTickNode, ...] = ()
    program_id: str = ""
    transfer_fee_0: Optional[Token2022TransferFeeConfig] = None
    transfer_fee_1: Optional[Token2022TransferFeeConfig] = None

    def __post_init__(self) -> None:
        if not self.pool_id or not self.venue:
            raise ValueError("pool_id and venue must be non-empty")
        assert_not_drift(self.pool_id, self.venue, self.program_id, context="ClmmMultiTickPoolSpec")
        if not self.token0 or not self.token1 or self.token0 == self.token1:
            raise ValueError("token0 and token1 must be distinct non-empty symbols")
        _w29_require_int(
            self.sqrt_price_x64,
            "sqrt_price_x64",
            min_value=MIN_SQRT_PRICE_X64,
            max_value=MAX_SQRT_PRICE_X64,
        )
        _w29_require_int(self.liquidity, "liquidity", min_value=0)
        _w29_require_int(self.tick_current, "tick_current")
        _w29_require_int(self.fee_ppm, "fee_ppm", min_value=0, max_value=FEE_RATE_DENOM_PPM - 1)


@dataclass(frozen=True)
class ClmmMultiTickQuote:
    """Exact multi-tick CLMM swap quote with gap-crossing & Token-2022 fee accounting."""

    pool_id: str
    venue: str
    token_in: str
    token_out: str
    zero_for_one: bool
    amount_in: int
    amount_in_after_transfer_fee: int
    amount_in_used: int
    amount_in_unfilled: int
    gross_amount_out: int
    amount_out: int
    fee_paid_in: int
    input_transfer_fee: int
    output_transfer_fee: int
    start_sqrt_price_x64: int
    end_sqrt_price_x64: int
    start_liquidity: int
    end_liquidity: int
    ticks_crossed: int
    crossed_tick_indices: Tuple[int, ...]
    zero_liquidity_gaps_crossed: int
    exhausted_liquidity: bool
    effective_price_dec_str: str
    execution_mode: str = EXECUTION_MODE
    live_order_capable: bool = LIVE_ORDER_CAPABLE

    def to_dict(self) -> Dict[str, Any]:
        return {
            "pool_id": self.pool_id,
            "venue": self.venue,
            "token_in": self.token_in,
            "token_out": self.token_out,
            "zero_for_one": bool(self.zero_for_one),
            "amount_in": int(self.amount_in),
            "amount_in_after_transfer_fee": int(self.amount_in_after_transfer_fee),
            "amount_in_used": int(self.amount_in_used),
            "amount_in_unfilled": int(self.amount_in_unfilled),
            "gross_amount_out": int(self.gross_amount_out),
            "amount_out": int(self.amount_out),
            "fee_paid_in": int(self.fee_paid_in),
            "input_transfer_fee": int(self.input_transfer_fee),
            "output_transfer_fee": int(self.output_transfer_fee),
            "start_sqrt_price_x64": int(self.start_sqrt_price_x64),
            "end_sqrt_price_x64": int(self.end_sqrt_price_x64),
            "start_liquidity": int(self.start_liquidity),
            "end_liquidity": int(self.end_liquidity),
            "ticks_crossed": int(self.ticks_crossed),
            "crossed_tick_indices": list(self.crossed_tick_indices),
            "zero_liquidity_gaps_crossed": int(self.zero_liquidity_gaps_crossed),
            "exhausted_liquidity": bool(self.exhausted_liquidity),
            "effective_price_dec_str": self.effective_price_dec_str,
            "execution_mode": self.execution_mode,
            "live_order_capable": bool(self.live_order_capable),
        }


def _clmm_amount0_delta_exact(sqrt_a: int, sqrt_b: int, liquidity: int, round_up: bool) -> int:
    lo, hi = (sqrt_a, sqrt_b) if sqrt_a <= sqrt_b else (sqrt_b, sqrt_a)
    if lo == hi or liquidity == 0:
        return 0
    num = (liquidity << 64) * (hi - lo)
    den = lo * hi
    return _w29_ceil_div(num, den) if round_up else (num // den)


def _clmm_amount1_delta_exact(sqrt_a: int, sqrt_b: int, liquidity: int, round_up: bool) -> int:
    lo, hi = (sqrt_a, sqrt_b) if sqrt_a <= sqrt_b else (sqrt_b, sqrt_a)
    if lo == hi or liquidity == 0:
        return 0
    num = liquidity * (hi - lo)
    return _w29_ceil_div(num, Q64) if round_up else (num // Q64)


def _clmm_next_sqrt_exact(sqrt_p: int, liquidity: int, amount_in_net: int, zero_for_one: bool) -> int:
    if amount_in_net == 0:
        return sqrt_p
    if zero_for_one:
        num = (liquidity << 64) * sqrt_p
        den = (liquidity << 64) + amount_in_net * sqrt_p
        return _w29_ceil_div(num, den)
    return sqrt_p + ((amount_in_net << 64) // liquidity)


def quote_clmm_multi_tick_exact(
    pool: ClmmMultiTickPoolSpec,
    amount_in: int,
    zero_for_one: bool,
    *,
    current_epoch: Optional[int] = None,
    sqrt_price_limit_x64: Optional[int] = None,
    max_ticks_crossed: Optional[int] = None,
) -> ClmmMultiTickQuote:
    """Exact Q64.64 multi-tick CLMM swap quote with zero-liquidity gap crossing & Token-2022 fees.

    Zero floating-point drift (floor outputs, ceil swap fees, ceil Token-2022 transfer fees).
    Crosses arbitrary zero-liquidity dead bands cleanly to the next initialized tick.
    """
    if not isinstance(pool, ClmmMultiTickPoolSpec):
        raise TypeError("pool must be a ClmmMultiTickPoolSpec")
    assert_not_drift(pool.pool_id, pool.venue, pool.program_id, context="quote_clmm_multi_tick_exact")
    amt_in = _w29_require_int(amount_in, "amount_in", min_value=1)
    if not isinstance(zero_for_one, bool):
        raise TypeError("zero_for_one must be a bool")
    zfo = zero_for_one

    tick_cap = (
        len(pool.ticks) + 1
        if max_ticks_crossed is None
        else _w29_require_int(max_ticks_crossed, "max_ticks_crossed", min_value=0)
    )
    if sqrt_price_limit_x64 is not None:
        limit_x64 = _w29_require_int(
            sqrt_price_limit_x64,
            "sqrt_price_limit_x64",
            min_value=MIN_SQRT_PRICE_X64,
            max_value=MAX_SQRT_PRICE_X64,
        )
        if zfo and limit_x64 >= pool.sqrt_price_x64:
            raise ValueError("for zero_for_one=True, sqrt_price_limit_x64 must be < pool.sqrt_price_x64")
        if (not zfo) and limit_x64 <= pool.sqrt_price_x64:
            raise ValueError("for zero_for_one=False, sqrt_price_limit_x64 must be > pool.sqrt_price_x64")
    else:
        limit_x64 = MIN_SQRT_PRICE_X64 if zfo else MAX_SQRT_PRICE_X64

    in_tf_cfg = pool.transfer_fee_0 if zfo else pool.transfer_fee_1
    out_tf_cfg = pool.transfer_fee_1 if zfo else pool.transfer_fee_0
    token_in = pool.token0 if zfo else pool.token1
    token_out = pool.token1 if zfo else pool.token0

    in_tf_res = evaluate_token2022_transfer_fee(amt_in, in_tf_cfg, current_epoch)
    eff_amt_in = int(in_tf_res["net_amount_raw"])
    in_tf_fee = int(in_tf_res["fee_raw"])

    cur_sqrt = pool.sqrt_price_x64
    cur_liq = pool.liquidity
    cur_tick = pool.tick_current
    amount_remaining = eff_amt_in
    total_out_gross = 0
    total_fee_in = 0
    crossed_indices: List[int] = []
    gaps_crossed = 0

    if zfo:
        ordered_ticks = [
            tk
            for tk in sorted(pool.ticks, key=lambda x: x.tick_index, reverse=True)
            if tk.tick_index <= cur_tick and tk.resolved_sqrt_price_x64 <= cur_sqrt
        ]
    else:
        ordered_ticks = [
            tk
            for tk in sorted(pool.ticks, key=lambda x: x.tick_index)
            if tk.tick_index > cur_tick and tk.resolved_sqrt_price_x64 > cur_sqrt
        ]

    tick_cursor = 0
    while amount_remaining > 0 and cur_sqrt != limit_x64:
        next_tick: Optional[ClmmTickNode] = None
        if tick_cursor < len(ordered_ticks):
            cand = ordered_ticks[tick_cursor]
            cand_sqrt = cand.resolved_sqrt_price_x64
            if (zfo and cand_sqrt >= limit_x64) or ((not zfo) and cand_sqrt <= limit_x64):
                next_tick = cand
                target_sqrt = cand_sqrt
            else:
                target_sqrt = limit_x64
        else:
            if cur_liq == 0:
                break
            target_sqrt = limit_x64

        if cur_liq == 0:
            # Zero-liquidity gap crossing: jump straight to next initialized tick without stalling
            if next_tick is None or len(crossed_indices) >= tick_cap:
                break
            cur_sqrt = target_sqrt
            cur_liq = cur_liq - next_tick.liquidity_net if zfo else cur_liq + next_tick.liquidity_net
            if cur_liq < 0:
                raise ValueError(
                    f"CLMM_LIQUIDITY_UNDERFLOW ({cur_liq}) crossing zero-liq gap tick {next_tick.tick_index}"
                )
            cur_tick = next_tick.tick_index - 1 if zfo else next_tick.tick_index
            crossed_indices.append(next_tick.tick_index)
            gaps_crossed += 1
            tick_cursor += 1
            continue

        rem_less_fee = (amount_remaining * (FEE_RATE_DENOM_PPM - pool.fee_ppm)) // FEE_RATE_DENOM_PPM
        if zfo:
            max_in_to_target = _clmm_amount0_delta_exact(target_sqrt, cur_sqrt, cur_liq, round_up=True)
        else:
            max_in_to_target = _clmm_amount1_delta_exact(cur_sqrt, target_sqrt, cur_liq, round_up=True)

        reached_target = rem_less_fee >= max_in_to_target
        if reached_target:
            sqrt_next = target_sqrt
            step_in = max_in_to_target
            step_fee = (
                _w29_ceil_div(step_in * pool.fee_ppm, FEE_RATE_DENOM_PPM - pool.fee_ppm)
                if pool.fee_ppm > 0
                else 0
            )
        else:
            sqrt_next = _clmm_next_sqrt_exact(cur_sqrt, cur_liq, rem_less_fee, zfo)
            if zfo and sqrt_next < target_sqrt:
                sqrt_next = target_sqrt
            elif (not zfo) and sqrt_next > target_sqrt:
                sqrt_next = target_sqrt
            step_in = rem_less_fee
            step_fee = amount_remaining - rem_less_fee

        if zfo:
            step_out = _clmm_amount1_delta_exact(sqrt_next, cur_sqrt, cur_liq, round_up=False)
        else:
            step_out = _clmm_amount0_delta_exact(cur_sqrt, sqrt_next, cur_liq, round_up=False)

        consumed = min(amount_remaining, step_in + step_fee)
        amount_remaining -= consumed
        total_fee_in += step_fee
        total_out_gross += step_out
        cur_sqrt = sqrt_next

        if reached_target and next_tick is not None and cur_sqrt == next_tick.resolved_sqrt_price_x64:
            if len(crossed_indices) >= tick_cap:
                break
            cur_liq = cur_liq - next_tick.liquidity_net if zfo else cur_liq + next_tick.liquidity_net
            if cur_liq < 0:
                raise ValueError(
                    f"CLMM_LIQUIDITY_UNDERFLOW ({cur_liq}) crossing tick {next_tick.tick_index}"
                )
            cur_tick = next_tick.tick_index - 1 if zfo else next_tick.tick_index
            crossed_indices.append(next_tick.tick_index)
            tick_cursor += 1
        elif not reached_target or next_tick is None:
            break

    out_tf_res = evaluate_token2022_transfer_fee(total_out_gross, out_tf_cfg, current_epoch)
    net_out = int(out_tf_res["net_amount_raw"])
    out_tf_fee = int(out_tf_res["fee_raw"])
    amt_used = eff_amt_in - amount_remaining
    eff_px_str = _w29_format_decimal(net_out, amt_used, places=12) if amt_used > 0 else "0"

    return ClmmMultiTickQuote(
        pool_id=pool.pool_id,
        venue=pool.venue,
        token_in=token_in,
        token_out=token_out,
        zero_for_one=zfo,
        amount_in=amt_in,
        amount_in_after_transfer_fee=eff_amt_in,
        amount_in_used=amt_used,
        amount_in_unfilled=amount_remaining,
        gross_amount_out=total_out_gross,
        amount_out=net_out,
        fee_paid_in=total_fee_in,
        input_transfer_fee=in_tf_fee,
        output_transfer_fee=out_tf_fee,
        start_sqrt_price_x64=pool.sqrt_price_x64,
        end_sqrt_price_x64=cur_sqrt,
        start_liquidity=pool.liquidity,
        end_liquidity=cur_liq,
        ticks_crossed=len(crossed_indices),
        crossed_tick_indices=tuple(crossed_indices),
        zero_liquidity_gaps_crossed=gaps_crossed,
        exhausted_liquidity=(amount_remaining > 0),
        effective_price_dec_str=eff_px_str,
    )


def compute_lvr_fee_tier_breakeven(
    *,
    spot_price: Any,
    pa: Any,
    pb: Any,
    fee_tier: Any,
    ann_vol: Any,
    daily_volume_usd: Any,
    active_tvl_usd: Any,
    pool_avg_concentration: Any = "1",
    token2022_transfer_fee_bps: int = 0,
) -> Dict[str, Any]:
    """Exact 18-decimal fixed-point LVR vs fee-tier breakeven evaluator (Milionis et al. 2022).

    Inside (pa, pb):
      - Concentration multiplier: M = 2*sqrt(P) / (2*sqrt(P) - sqrt(Pa) - P/sqrt(Pb))
      - Instantaneous LVR APR:    LVR_APR = (sigma^2 / 8) * M
      - Active LP Fee APR:        Fee_APR = 365 * (daily_volume / active_tvl) * f * (M / M_pool)
      - Breakeven fee tier:       f*      = (sigma^2 * M_pool) / (8 * 365 * (daily_volume / active_tvl))
      - Breakeven ann vol:        sigma*  = sqrt(8 * 365 * (daily_volume / active_tvl) * f / M_pool)
      - Breakeven daily turnover: (Vol/TVL)* = (sigma^2 * M_pool) / (8 * 365 * f)
    """
    p_n, p_d = _w29_parse_rational(spot_price, "spot_price", strictly_positive=True)
    pa_n, pa_d = _w29_parse_rational(pa, "pa", strictly_positive=True)
    pb_n, pb_d = _w29_parse_rational(pb, "pb", strictly_positive=True)
    if pb_n * pa_d <= pa_n * pb_d:
        raise ValueError("pb must be strictly greater than pa")
    f_n, f_d = _w29_parse_rational(fee_tier, "fee_tier", non_negative=True)
    if f_n >= f_d:
        raise ValueError("fee_tier must be in [0, 1)")
    vol_n, vol_d = _w29_parse_rational(ann_vol, "ann_vol", non_negative=True)
    dv_n, dv_d = _w29_parse_rational(daily_volume_usd, "daily_volume_usd", non_negative=True)
    tvl_n, tvl_d = _w29_parse_rational(active_tvl_usd, "active_tvl_usd", strictly_positive=True)
    mc_n, mc_d = _w29_parse_rational(pool_avg_concentration, "pool_avg_concentration", strictly_positive=True)
    if mc_n < mc_d:
        raise ValueError("pool_avg_concentration must be >= 1")
    t22_bps = _w29_require_int(token2022_transfer_fee_bps, "token2022_transfer_fee_bps", min_value=0, max_value=BPS_DENOM_INT)

    in_range = (pa_n * p_d < p_n * pa_d) and (p_n * pb_d < pb_n * p_d)
    # Exact 18-decimal scaled integers
    s_p = math.isqrt((p_n * _DEC_SCALE * _DEC_SCALE) // p_d)
    s_pa = math.isqrt((pa_n * _DEC_SCALE * _DEC_SCALE) // pa_d)
    s_pb = math.isqrt((pb_n * _DEC_SCALE * _DEC_SCALE) // pb_d)

    if in_range:
        # unit_val = 2*sqrt(P) - sqrt(Pa) - P / sqrt(Pb)  (all scaled by _DEC_SCALE)
        p_over_sb = (p_n * _DEC_SCALE * _DEC_SCALE) // (p_d * s_pb)
        unit_val = 2 * s_p - s_pa - p_over_sb
        if unit_val <= 0:
            raise ValueError("degenerate CLMM range concentration denominator")
        conc_scaled = (2 * s_p * _DEC_SCALE) // unit_val
    else:
        conc_scaled = 0

    # LVR_APR = (sigma^2 / 8) * M
    lvr_num = vol_n * vol_n * conc_scaled
    lvr_den = 8 * vol_d * vol_d * _DEC_SCALE

    # Daily turnover = daily_volume / active_tvl
    turn_num = dv_n * tvl_d
    turn_den = dv_d * tvl_n

    # Fee_APR = 365 * turnover * fee_tier * (M / pool_avg_concentration)
    fee_num = 365 * turn_num * f_n * conc_scaled * mc_d
    fee_den = turn_den * f_d * _DEC_SCALE * mc_n

    net_num = fee_num * lvr_den - lvr_num * fee_den
    net_den = fee_den * lvr_den

    # Breakeven metrics (scale-invariant in M while in_range)
    if turn_num > 0:
        be_fee_num = vol_n * vol_n * mc_n * turn_den
        be_fee_den = 8 * 365 * vol_d * vol_d * mc_d * turn_num
        be_fee_bp_str = _w29_format_decimal(be_fee_num * BPS_DENOM_INT, be_fee_den, places=6)
        be_fee_tier_str = _w29_format_decimal(be_fee_num, be_fee_den, places=10)
    else:
        be_fee_bp_str = None
        be_fee_tier_str = None

    # Breakeven ann_vol = sqrt(8 * 365 * turnover * fee_tier / pool_avg_concentration)
    be_vol_sq_num = 8 * 365 * turn_num * f_n * mc_d
    be_vol_sq_den = turn_den * f_d * mc_n
    be_vol_scaled = math.isqrt((be_vol_sq_num * _DEC_SCALE * _DEC_SCALE) // be_vol_sq_den)
    be_vol_str = _w29_format_decimal(be_vol_scaled, _DEC_SCALE, places=8)

    if f_n > 0:
        be_turn_num = vol_n * vol_n * mc_n * f_d
        be_turn_den = 8 * 365 * vol_d * vol_d * mc_d * f_n
        be_turn_str = _w29_format_decimal(be_turn_num, be_turn_den, places=8)
    else:
        be_turn_str = None

    # Effective swap fee friction including Token-2022 transfer fee (2 legs)
    total_trader_friction_bp_num = f_n * BPS_DENOM_INT + 2 * t22_bps * f_d
    total_trader_friction_bp_str = _w29_format_decimal(total_trader_friction_bp_num, f_d, places=4)

    fee_beats_lvr = bool(in_range and (net_num > 0))
    lvr_apr_str = _w29_format_decimal(lvr_num, lvr_den, places=8)
    fee_apr_str = _w29_format_decimal(fee_num, fee_den, places=8)
    net_apr_str = _w29_format_decimal(net_num, net_den, places=8)

    return {
        "in_range": bool(in_range),
        "concentration_multiplier_dec_str": _w29_format_decimal(conc_scaled, _DEC_SCALE, places=8),
        "lvr_apr_dec_str": lvr_apr_str,
        "fee_apr_dec_str": fee_apr_str,
        "net_fee_minus_lvr_apr_dec_str": net_apr_str,
        "lvr_apr": float(lvr_num / lvr_den),
        "fee_apr": float(fee_num / fee_den),
        "net_fee_minus_lvr_apr": float(net_num / net_den),
        "breakeven_fee_tier_dec_str": be_fee_tier_str,
        "breakeven_fee_tier_bp_dec_str": be_fee_bp_str,
        "breakeven_ann_vol_dec_str": be_vol_str,
        "breakeven_daily_turnover_dec_str": be_turn_str,
        "token2022_transfer_fee_bps": int(t22_bps),
        "total_trader_friction_bp_dec_str": total_trader_friction_bp_str,
        "fee_beats_lvr": fee_beats_lvr,
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": LIVE_ORDER_CAPABLE,
    }
