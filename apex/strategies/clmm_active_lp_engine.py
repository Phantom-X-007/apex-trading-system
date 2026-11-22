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
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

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
]
