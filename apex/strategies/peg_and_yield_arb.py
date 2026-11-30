"""Pure Causal Stablecoin Peg-Dislocation, LST/LRT Unstake & Yield Strip Arbitrage Engine.

Pure offline quantitative strategy & simulation module: Python stdlib + numpy + pandas only,
zero network/file/execution I/O, zero signing or credential primitives, and JSON-safe outputs.
Adheres strictly to docs/GROUND_TRUTH.md sections 0, 1, 4, 5, and 6.

Mathematical Specification (full pre-registration in docs/pending/STRAT_PEG_AND_YIELD_ARB.md)
---------------------------------------------------------------------------------------------
1. Stablecoin Peg-Dislocation & Primary Mint/Redeem Arb (USDC, USDT, USDe, sUSDe, DAI, FDUSD):
   - Time-value-adjusted fair value (par_value = 1.0 for fiat-pegged; NAV for sUSDe):
       P_fair = par_value * (1 - redeem_fee) / (1 + cost_of_capital_apr * redeem_days / 365)
   - Discount leg (market_px <= par_value):
       P_eff = market_px * (1 + slippage)
       Q = notional_usd / P_eff
       net_profit_usd = Q * P_fair - notional_usd - gas_usd
       annualized_roe = (net_profit_usd / (notional_usd + gas_usd)) * (365 / max(redeem_days, min_lockup_days))
   - Premium leg (market_px > par_value, if allow_mint_premium):
       P_fair_mint = par_value * (1 + redeem_fee) * (1 + cost_of_capital_apr * redeem_days / 365)
       P_eff = market_px * (1 - slippage)
       net_profit_usd = notional_usd * (P_eff / P_fair_mint - 1) - gas_usd
   - Mandatory Solvency / Death-Spiral Circuit Breaker:
       Blocks entry (solvency_veto=True, action="VETO_SOLVENCY_RISK") if:
         (a) backing_ratio < min_backing_ratio (default 0.98), OR
         (b) |depeg_velocity_bp_per_h| > max_depeg_velocity_bp_per_h (default 150.0 bp/h), OR
         (c) market_px < min_price_floor_frac * par_value (default 0.50 * par_value), OR
         (d) non-finite/non-positive price or non-finite solvency telemetry.

2. LST/LRT Discount-to-Unstake Delta-Neutral Arb (wstETH, weETH, jitoSOL, kHYPE, stHYPE):
   - Per $1 spot LST bought + $1 underlying perp shorted (equity locked K = 1 + perp_margin_req):
       d = redemption_ratio / market_ratio - 1
       c = (entry_cost_bp + exit_cost_bp) * 1e-4
       T = unstake_days / 365
       ROE_ann = ((d - c) / T + staking_apr + perp_funding_ann) / (1 + perp_margin_req)
   - Perp funding sign follows GROUND_TRUTH.md section 1.1 (positive = longs pay shorts;
     our short perp hedge receives +perp_funding_ann).
   - Closed-form break-even unstake delay D_BE and break-even funding inversion rate:
       r_fund* = -(staking_apr + (d - c) * 365 / unstake_days)
       d(ROE_ann) / d(r_fund) = 1 / (1 + perp_margin_req).

3. Fixed-vs-Floating Yield Strip Arb (Pendle PT/YT vs Hedged Perp Funding):
   - Exact PT implied fixed APY:
       r_fixed = (1 / P_PT)^(365 / DTE) - 1   <=>   P_PT = (1 + r_fixed)^(-DTE / 365)
   - Annualized round-trip fee drag + basis uncertainty buffer:
       c_ann = 2 * (amm_fee_bp + perp_fee_bp) * 1e-4 * (365 / DTE)
       hurdle_ann = c_ann + safety_buffer_apr
       net_edge_ann = |r_fixed - expected_funding_ann| - hurdle_ann
   - Direction: LONG_PT_SHORT_FLOAT if r_fixed - r_float > hurdle_ann;
     SHORT_PT_LONG_FLOAT if r_float - r_fixed > hurdle_ann; else FLAT.

4. Strictly Causal Bar-by-Bar Portfolio Simulator:
   - Weights at bar t use ONLY observations at timestamps <= t (no future peek, no global stats).
   - Held weights w[t-1] earn bar t returns/carry minus turnover execution costs (shift(1) rule).
   - Hard per-coin (max_coin), gross (max_gross), and solvency circuit-breaker exits enforced
     on every bar; reductions and solvency flattens are never blocked by the rebalance deadband.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import math
from typing import Any, Dict, List, Mapping, Optional, Tuple, Union

import numpy as np
import pandas as pd

PAPER_SHADOW_ONLY: bool = True
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
LIVE_ORDER_CAPABLE: bool = False
live_order_capable: bool = False
WAVE33_INFRA_UPGRADED: bool = True

BP_DIVISOR = 10_000.0
DAYS_PER_YEAR = 365.0
HOURS_PER_YEAR = 365.0 * 24.0
SECONDS_PER_DAY = 86_400.0
SECONDS_PER_YEAR = DAYS_PER_YEAR * SECONDS_PER_DAY

# Venue baseline execution costs from docs/GROUND_TRUTH.md section 1.1
HL_PERP_TAKER_BP = 4.5
HL_SPOT_TAKER_BP = 7.0
HL_SLIP_LARGE_BP = 2.0
HL_SLIP_SMALL_BP = 6.0
DELIST_PENALTY_BP = 100.0

# Canonical action / direction enums (JSON-safe strings)
ACTION_ARB_MINT_REDEEM = "ARB_MINT_REDEEM"
ACTION_VETO_SOLVENCY_RISK = "VETO_SOLVENCY_RISK"
ACTION_NO_EDGE = "NO_EDGE"
ACTION_ARB_LST_UNSTAKE = "ARB_LST_UNSTAKE"

DIR_LONG_PT_SHORT_FLOAT = "LONG_PT_SHORT_FLOAT"
DIR_SHORT_PT_LONG_FLOAT = "SHORT_PT_LONG_FLOAT"
DIR_FLAT = "FLAT"

SLEEVE_STABLECOIN = "stablecoin"
SLEEVE_LST = "lst"
SLEEVE_YIELD_STRIP = "yield_strip"


@dataclass(frozen=True)
class StablecoinProfile:
    """Reference primary mint/redeem operational profile for a stablecoin."""

    symbol: str
    default_redeem_fee_bp: float
    default_redeem_days: float
    default_slippage_bp: float
    default_gas_usd: float
    min_backing_ratio: float = 0.98
    yield_bearing: bool = False


@dataclass(frozen=True)
class LstProfile:
    """Reference native unstake operational profile for an LST/LRT."""

    symbol: str
    underlying: str
    default_unstake_days: float
    default_staking_apr: float
    default_entry_cost_bp: float
    default_perp_margin_req: float = 0.20


STABLECOIN_PROFILES: Dict[str, StablecoinProfile] = {
    "USDC": StablecoinProfile("USDC", 5.0, 2.0, 4.0, 10.0, 0.98, False),
    "USDT": StablecoinProfile("USDT", 10.0, 2.0, 4.0, 10.0, 0.98, False),
    "USDe": StablecoinProfile("USDe", 10.0, 1.0, 6.0, 15.0, 0.98, False),
    "sUSDe": StablecoinProfile("sUSDe", 10.0, 7.0, 8.0, 15.0, 0.98, True),
    "DAI": StablecoinProfile("DAI", 1.0, 0.25, 4.0, 12.0, 0.98, False),
    "FDUSD": StablecoinProfile("FDUSD", 5.0, 2.0, 5.0, 10.0, 0.98, False),
}

LST_PROFILES: Dict[str, LstProfile] = {
    "wstETH": LstProfile("wstETH", "ETH", 5.0, 0.032, 16.0, 0.20),
    "weETH": LstProfile("weETH", "ETH", 10.0, 0.035, 20.0, 0.20),
    "jitoSOL": LstProfile("jitoSOL", "SOL", 2.5, 0.075, 16.0, 0.20),
    "kHYPE": LstProfile("kHYPE", "HYPE", 7.0, 0.023, 20.0, 0.25),
    "stHYPE": LstProfile("stHYPE", "HYPE", 7.0, 0.023, 20.0, 0.25),
}


@dataclass(frozen=True)
class PegYieldConfig:
    """Configuration for causal multi-sleeve peg & yield arbitrage portfolio engine."""

    max_coin: float = 0.20
    max_gross: float = 1.00
    portfolio_capital_usd: float = 100_000.0
    cost_of_capital_apr: float = 0.08
    min_backing_ratio: float = 0.98
    max_depeg_velocity_bp_per_h: float = 150.0
    min_price_floor_frac: float = 0.50
    solvency_cooldown_bars: int = 6
    allow_mint_premium: bool = True
    funding_ema_span: int = 7
    default_lst_margin_req: float = 0.20
    default_lst_entry_cost_bp: float = 18.0
    default_lst_exit_cost_bp: float = 0.0
    default_amm_fee_bp: float = 10.0
    default_perp_fee_bp: float = HL_PERP_TAKER_BP
    default_safety_buffer_apr: float = 0.02
    edge_scale_apr: float = 0.20
    min_entry_roe_ann: float = 0.02
    rebalance_deadband: float = 0.005
    cost_mult: float = 1.0
    delist_penalty_bp: float = DELIST_PENALTY_BP
    bars_per_year: Optional[float] = None
    use_panel_expected_funding: bool = False


def _resolve_config(config: Optional[Union[PegYieldConfig, Mapping[str, Any]]]) -> PegYieldConfig:
    """Resolve None, PegYieldConfig, or partial mapping into a validated PegYieldConfig."""
    if config is None:
        cfg = PegYieldConfig()
    elif isinstance(config, PegYieldConfig):
        cfg = config
    elif isinstance(config, Mapping):
        valid_fields = set(PegYieldConfig.__dataclass_fields__.keys())
        unknown = set(config.keys()) - valid_fields
        if unknown:
            raise ValueError(f"Unknown PegYieldConfig field(s): {sorted(unknown)}")
        cfg = PegYieldConfig(**dict(config))
    else:
        raise TypeError("config must be None, PegYieldConfig, or a mapping")

    if not math.isfinite(cfg.max_coin) or cfg.max_coin <= 0.0:
        raise ValueError("max_coin must be finite and > 0")
    if not math.isfinite(cfg.max_gross) or cfg.max_gross <= 0.0:
        raise ValueError("max_gross must be finite and > 0")
    if not math.isfinite(cfg.portfolio_capital_usd) or cfg.portfolio_capital_usd <= 0.0:
        raise ValueError("portfolio_capital_usd must be finite and > 0")
    if not math.isfinite(cfg.cost_of_capital_apr) or cfg.cost_of_capital_apr < 0.0:
        raise ValueError("cost_of_capital_apr must be finite and >= 0")
    if not math.isfinite(cfg.min_backing_ratio) or cfg.min_backing_ratio <= 0.0:
        raise ValueError("min_backing_ratio must be finite and > 0")
    if not math.isfinite(cfg.max_depeg_velocity_bp_per_h) or cfg.max_depeg_velocity_bp_per_h < 0.0:
        raise ValueError("max_depeg_velocity_bp_per_h must be finite and >= 0")
    if cfg.solvency_cooldown_bars < 0:
        raise ValueError("solvency_cooldown_bars must be >= 0")
    if cfg.funding_ema_span < 1:
        raise ValueError("funding_ema_span must be >= 1")
    if not math.isfinite(cfg.edge_scale_apr) or cfg.edge_scale_apr <= 0.0:
        raise ValueError("edge_scale_apr must be finite and > 0")
    if not math.isfinite(cfg.rebalance_deadband) or cfg.rebalance_deadband < 0.0:
        raise ValueError("rebalance_deadband must be finite and >= 0")
    if not math.isfinite(cfg.cost_mult) or cfg.cost_mult < 0.0:
        raise ValueError("cost_mult must be finite and >= 0")
    if cfg.bars_per_year is not None and (not math.isfinite(cfg.bars_per_year) or cfg.bars_per_year <= 0.0):
        raise ValueError("bars_per_year must be finite and > 0 when supplied")
    return cfg


def _clean_float(val: float, default: float = 0.0) -> float:
    """Convert to native JSON-safe finite Python float."""
    f = float(val)
    return f if math.isfinite(f) else float(default)


def _validate_nonneg_finite(name: str, val: float) -> float:
    f = float(val)
    if not math.isfinite(f) or f < 0.0:
        raise ValueError(f"{name} must be finite and >= 0, got {val!r}")
    return f


def _validate_pos_finite(name: str, val: float) -> float:
    f = float(val)
    if not math.isfinite(f) or f <= 0.0:
        raise ValueError(f"{name} must be finite and > 0, got {val!r}")
    return f


def pt_price_from_implied_apy(implied_apy: float, dte_days: float) -> float:
    """Exact inverse Pendle PT pricing identity: P_PT = (1 + r_fixed)^(-DTE / 365)."""
    r = float(implied_apy)
    dte = _validate_pos_finite("dte_days", dte_days)
    if not math.isfinite(r) or r <= -1.0:
        raise ValueError(f"implied_apy must be finite and > -1.0, got {implied_apy!r}")
    return float((1.0 + r) ** (-dte / DAYS_PER_YEAR))


def score_stablecoin_peg_arb(
    symbol: str,
    market_px: float,
    redeem_fee_bp: float,
    redeem_days: float,
    slippage_bp: float,
    gas_usd: float,
    notional_usd: float,
    backing_ratio: float = 1.0,
    depeg_velocity_bp_per_h: float = 0.0,
    cost_of_capital_apr: float = 0.08,
    *,
    par_value: float = 1.0,
    min_backing_ratio: float = 0.98,
    max_depeg_velocity_bp_per_h: float = 150.0,
    min_price_floor_frac: float = 0.50,
    min_net_profit_usd: float = 0.0,
    min_roe_ann: float = 0.0,
    allow_mint_premium: bool = True,
    min_lockup_days: float = 1.0 / 24.0,
) -> Dict[str, Any]:
    """Score a stablecoin peg dislocation & primary mint/redeem arbitrage opportunity.

    Computes exact time-value-adjusted fair value:
        P_fair = par_value * (1 - redeem_fee) / (1 + cost_of_capital_apr * redeem_days / 365)
    evaluates secondary-market execution net of slippage and gas, and enforces the mandatory
    Solvency / Death-Spiral Circuit Breaker separating temporary liquidity panics from terminal
    insolvency cascades.
    """
    sym = str(symbol)
    r_fee_bp = _validate_nonneg_finite("redeem_fee_bp", redeem_fee_bp)
    r_days = _validate_nonneg_finite("redeem_days", redeem_days)
    slip_bp = _validate_nonneg_finite("slippage_bp", slippage_bp)
    gas = _validate_nonneg_finite("gas_usd", gas_usd)
    notional = _validate_pos_finite("notional_usd", notional_usd)
    r_cap = _validate_nonneg_finite("cost_of_capital_apr", cost_of_capital_apr)
    par = _validate_pos_finite("par_value", par_value)
    min_back = _validate_pos_finite("min_backing_ratio", min_backing_ratio)
    max_vel = _validate_nonneg_finite("max_depeg_velocity_bp_per_h", max_depeg_velocity_bp_per_h)
    min_px_frac = _validate_nonneg_finite("min_price_floor_frac", min_price_floor_frac)
    lock_floor = _validate_pos_finite("min_lockup_days", min_lockup_days)

    redeem_fee = r_fee_bp / BP_DIVISOR
    if redeem_fee >= 1.0:
        raise ValueError(f"redeem_fee_bp must be < 10000, got {redeem_fee_bp!r}")
    slippage = slip_bp / BP_DIVISOR
    if slippage >= 1.0:
        raise ValueError(f"slippage_bp must be < 10000, got {slippage_bp!r}")

    discount_factor = 1.0 + r_cap * (r_days / DAYS_PER_YEAR)
    fair_value = par * (1.0 - redeem_fee) / discount_factor
    mint_fair_value = par * (1.0 + redeem_fee) * discount_factor
    lockup_days = max(r_days, lock_floor)
    capital_usd = notional + gas

    mkt_px = float(market_px)
    back = float(backing_ratio)
    vel = float(depeg_velocity_bp_per_h)

    veto_reasons: List[str] = []
    if not math.isfinite(mkt_px) or mkt_px <= 0.0:
        veto_reasons.append("INVALID_MARKET_PRICE")
    elif mkt_px < min_px_frac * par:
        veto_reasons.append(f"SEVERE_DEPEG_FLOOR_BREACH({mkt_px:.4f}<{min_px_frac * par:.4f})")

    if not math.isfinite(back):
        veto_reasons.append("INVALID_BACKING_RATIO")
    elif back < min_back:
        veto_reasons.append(f"BACKING_RATIO_BELOW_FLOOR({back:.4f}<{min_back:.4f})")

    if not math.isfinite(vel):
        veto_reasons.append("INVALID_DEPEG_VELOCITY")
    elif abs(vel) > max_vel:
        veto_reasons.append(f"DEPEG_VELOCITY_EXCEEDS_THRESHOLD({abs(vel):.1f}>{max_vel:.1f}bp/h)")

    solvency_veto = len(veto_reasons) > 0
    veto_reason = "; ".join(veto_reasons)

    # Compute leg economics whenever market_px is valid
    if math.isfinite(mkt_px) and mkt_px > 0.0:
        if mkt_px <= par or not allow_mint_premium:
            candidate_dir = "BUY_REDEEM"
            effective_px = mkt_px * (1.0 + slippage)
            tokens = notional / effective_px
            gross_proceeds = tokens * par * (1.0 - redeem_fee)
            pv_proceeds = tokens * fair_value
            gross_profit_usd = gross_proceeds - notional - gas
            raw_net_profit_usd = pv_proceeds - notional - gas
            discount_to_fair_bp = ((fair_value / effective_px) - 1.0) * BP_DIVISOR
            eff_backing = min(max(back, 0.0), 1.0) if math.isfinite(back) else 0.0
            recovery_fair = eff_backing * fair_value
            recovery_profit_usd = tokens * recovery_fair - notional - gas
        else:
            candidate_dir = "MINT_SELL"
            effective_px = mkt_px * (1.0 - slippage)
            tokens = notional / (par * (1.0 + redeem_fee))
            gross_proceeds = tokens * effective_px
            pv_proceeds = gross_proceeds / discount_factor
            gross_profit_usd = gross_proceeds - notional - gas
            raw_net_profit_usd = pv_proceeds - notional - gas
            discount_to_fair_bp = ((effective_px / mint_fair_value) - 1.0) * BP_DIVISOR
            eff_backing = min(max(back, 0.0), 1.0) if math.isfinite(back) else 0.0
            recovery_fair = eff_backing * fair_value
            recovery_profit_usd = raw_net_profit_usd

        raw_annualized_roe = (raw_net_profit_usd / capital_usd) * (DAYS_PER_YEAR / lockup_days)
        gross_annualized_roe = (gross_profit_usd / capital_usd) * (DAYS_PER_YEAR / lockup_days)
    else:
        candidate_dir = "NONE"
        effective_px = 0.0
        gross_profit_usd = 0.0
        raw_net_profit_usd = 0.0
        discount_to_fair_bp = 0.0
        recovery_fair = 0.0
        recovery_profit_usd = 0.0
        raw_annualized_roe = 0.0
        gross_annualized_roe = 0.0

    if solvency_veto:
        action = ACTION_VETO_SOLVENCY_RISK
        direction = "NONE"
        net_profit_usd = 0.0
        annualized_roe = 0.0
    elif raw_net_profit_usd > float(min_net_profit_usd) and raw_annualized_roe >= float(min_roe_ann):
        action = ACTION_ARB_MINT_REDEEM
        direction = candidate_dir
        net_profit_usd = raw_net_profit_usd
        annualized_roe = raw_annualized_roe
    else:
        action = ACTION_NO_EDGE
        direction = "NONE"
        net_profit_usd = raw_net_profit_usd
        annualized_roe = raw_annualized_roe

    return {
        "symbol": sym,
        "action": action,
        "direction": direction,
        "market_px": _clean_float(mkt_px),
        "par_value": _clean_float(par),
        "fair_value": _clean_float(fair_value),
        "mint_fair_value": _clean_float(mint_fair_value),
        "effective_px": _clean_float(effective_px),
        "discount_to_fair_bp": _clean_float(discount_to_fair_bp),
        "net_profit_usd": _clean_float(net_profit_usd),
        "unvetoed_net_profit_usd": _clean_float(raw_net_profit_usd),
        "gross_profit_usd": _clean_float(gross_profit_usd),
        "annualized_roe": _clean_float(annualized_roe),
        "gross_annualized_roe": _clean_float(gross_annualized_roe),
        "recovery_adjusted_fair_value": _clean_float(recovery_fair),
        "recovery_adjusted_profit_usd": _clean_float(recovery_profit_usd),
        "solvency_veto": bool(solvency_veto),
        "veto_reason": veto_reason,
        "backing_ratio": _clean_float(back),
        "depeg_velocity_bp_per_h": _clean_float(vel),
        "redeem_fee_bp": _clean_float(r_fee_bp),
        "redeem_days": _clean_float(r_days),
        "lockup_days": _clean_float(lockup_days),
        "slippage_bp": _clean_float(slip_bp),
        "gas_usd": _clean_float(gas),
        "notional_usd": _clean_float(notional),
        "cost_of_capital_apr": _clean_float(r_cap),
    }


def score_lst_unstake_arb(
    symbol: str,
    market_ratio: float,
    redemption_ratio: float,
    unstake_days: float,
    staking_apr: float,
    perp_funding_ann: float,
    entry_cost_bp: float,
    perp_margin_req: float = 0.20,
    *,
    exit_cost_bp: float = 0.0,
    cost_of_capital_apr: float = 0.08,
    min_roe_ann: float = 0.0,
) -> Dict[str, Any]:
    """Score a delta-neutral LST/LRT discount-to-unstake arbitrage opportunity.

    Long 1 unit of discounted LST spot + short 1 unit of underlying perp while queued for
    native unstaking over `unstake_days`. Perp funding follows GROUND_TRUTH.md section 1.1
    (positive funding means longs pay shorts, so the short hedge receives +perp_funding_ann).
    """
    sym = str(symbol)
    q_mkt = _validate_pos_finite("market_ratio", market_ratio)
    q_red = _validate_pos_finite("redemption_ratio", redemption_ratio)
    d_days = _validate_pos_finite("unstake_days", unstake_days)
    r_stake = float(staking_apr)
    r_fund = float(perp_funding_ann)
    if not math.isfinite(r_stake):
        raise ValueError(f"staking_apr must be finite, got {staking_apr!r}")
    if not math.isfinite(r_fund):
        raise ValueError(f"perp_funding_ann must be finite, got {perp_funding_ann!r}")
    c_entry_bp = _validate_nonneg_finite("entry_cost_bp", entry_cost_bp)
    c_exit_bp = _validate_nonneg_finite("exit_cost_bp", exit_cost_bp)
    m_req = _validate_nonneg_finite("perp_margin_req", perp_margin_req)
    r_cap = _validate_nonneg_finite("cost_of_capital_apr", cost_of_capital_apr)

    hold_years = d_days / DAYS_PER_YEAR
    discount_frac = (q_red / q_mkt) - 1.0
    discount_bp = discount_frac * BP_DIVISOR
    total_cost_bp = c_entry_bp + c_exit_bp
    total_cost_frac = total_cost_bp / BP_DIVISOR
    net_discount_frac = discount_frac - total_cost_frac

    capital_multiplier = 1.0 + m_req
    capital_efficiency = 1.0 / capital_multiplier

    net_carry_ann = r_stake + r_fund
    cycle_return_notional = net_discount_frac + net_carry_ann * hold_years
    cycle_roe = cycle_return_notional * capital_efficiency
    annualized_roe = ((net_discount_frac / hold_years) + net_carry_ann) * capital_efficiency

    # Break-even unstake delay (solving cycle_return_notional(D) = 0)
    breakeven_unstake_days: Optional[float]
    if net_discount_frac > 0.0 and net_carry_ann < 0.0:
        breakeven_unstake_days = _clean_float(DAYS_PER_YEAR * net_discount_frac / (-net_carry_ann))
        breakeven_bound_type = "MAX_DELAY"
    elif net_discount_frac <= 0.0 and net_carry_ann > 0.0:
        breakeven_unstake_days = _clean_float(DAYS_PER_YEAR * (-net_discount_frac) / net_carry_ann)
        breakeven_bound_type = "MIN_HOLD"
    elif net_discount_frac > 0.0 and net_carry_ann >= 0.0:
        breakeven_unstake_days = None
        breakeven_bound_type = "UNBOUNDED_PROFITABLE"
    else:
        breakeven_unstake_days = 0.0
        breakeven_bound_type = "NEVER_PROFITABLE"

    # Hurdle break-even delay against cost_of_capital_apr
    hurdle_deficit = capital_multiplier * r_cap - net_carry_ann
    hurdle_breakeven_unstake_days: Optional[float]
    if net_discount_frac > 0.0 and hurdle_deficit > 0.0:
        hurdle_breakeven_unstake_days = _clean_float(DAYS_PER_YEAR * net_discount_frac / hurdle_deficit)
    else:
        hurdle_breakeven_unstake_days = None

    # Funding-inversion sensitivity diagnostics
    d_roe_d_funding = capital_efficiency
    breakeven_funding_ann = -(r_stake + (net_discount_frac / hold_years))
    funding_cushion_ann = r_fund - breakeven_funding_ann
    roe_at_m20 = ((net_discount_frac / hold_years) + r_stake - 0.20) * capital_efficiency
    roe_at_m50 = ((net_discount_frac / hold_years) + r_stake - 0.50) * capital_efficiency

    action = (
        ACTION_ARB_LST_UNSTAKE
        if (discount_frac >= 0.0 and annualized_roe > float(min_roe_ann))
        else ACTION_NO_EDGE
    )

    funding_sens = {
        "d_roe_d_funding": _clean_float(d_roe_d_funding),
        "roe_change_per_100bp_funding": _clean_float(0.01 * d_roe_d_funding),
        "breakeven_funding_ann": _clean_float(breakeven_funding_ann),
        "funding_cushion_ann": _clean_float(funding_cushion_ann),
        "roe_at_minus_20pct_funding": _clean_float(roe_at_m20),
        "roe_at_minus_50pct_funding": _clean_float(roe_at_m50),
    }

    return {
        "symbol": sym,
        "action": action,
        "market_ratio": _clean_float(q_mkt),
        "redemption_ratio": _clean_float(q_red),
        "discount_frac": _clean_float(discount_frac),
        "discount_bp": _clean_float(discount_bp),
        "entry_cost_bp": _clean_float(c_entry_bp),
        "exit_cost_bp": _clean_float(c_exit_bp),
        "total_cost_bp": _clean_float(total_cost_bp),
        "net_discount_frac": _clean_float(net_discount_frac),
        "unstake_days": _clean_float(d_days),
        "staking_apr": _clean_float(r_stake),
        "perp_funding_ann": _clean_float(r_fund),
        "perp_margin_req": _clean_float(m_req),
        "capital_multiplier": _clean_float(capital_multiplier),
        "capital_efficiency": _clean_float(capital_efficiency),
        "cycle_return_notional": _clean_float(cycle_return_notional),
        "cycle_roe": _clean_float(cycle_roe),
        "annualized_roe": _clean_float(annualized_roe),
        "breakeven_unstake_days": breakeven_unstake_days,
        "breakeven_bound_type": breakeven_bound_type,
        "hurdle_breakeven_unstake_days": hurdle_breakeven_unstake_days,
        "d_roe_d_funding": _clean_float(d_roe_d_funding),
        "breakeven_funding_ann": _clean_float(breakeven_funding_ann),
        "funding_cushion_ann": _clean_float(funding_cushion_ann),
        "roe_at_minus_20pct_funding": _clean_float(roe_at_m20),
        "roe_at_minus_50pct_funding": _clean_float(roe_at_m50),
        "funding_inversion_sensitivity": funding_sens,
    }


def score_yield_strip_arb(
    pt_price: float,
    dte_days: float,
    expected_funding_ann: float,
    amm_fee_bp: float,
    perp_fee_bp: float,
    safety_buffer_apr: float = 0.02,
    *,
    symbol: str = "PT",
) -> Dict[str, Any]:
    """Score a fixed-vs-floating yield strip arb (Pendle PT/YT vs hedged perp funding).

    Implied fixed APY identity:
        r_fixed = (1 / P_PT)^(365 / DTE) - 1  <=>  P_PT = (1 + r_fixed)^(-DTE / 365).
    Compares r_fixed against causal expected floating perp funding carry and trades only when
    the spread exceeds annualized round-trip AMM + perp fees plus safety_buffer_apr.
    """
    p_pt = _validate_pos_finite("pt_price", pt_price)
    dte = _validate_pos_finite("dte_days", dte_days)
    r_float = float(expected_funding_ann)
    if not math.isfinite(r_float):
        raise ValueError(f"expected_funding_ann must be finite, got {expected_funding_ann!r}")
    f_amm = _validate_nonneg_finite("amm_fee_bp", amm_fee_bp)
    f_perp = _validate_nonneg_finite("perp_fee_bp", perp_fee_bp)
    buf = _validate_nonneg_finite("safety_buffer_apr", safety_buffer_apr)

    # Exact, cancellation-free evaluation of (1 / pt_price)^(365 / dte_days) - 1
    log_exponent = (DAYS_PER_YEAR / dte) * (-math.log(p_pt))
    if log_exponent > 700.0:
        raise ValueError("pt_price and dte_days imply overflowed fixed APY (> exp(700))")
    implied_fixed_apy = math.expm1(log_exponent)
    yt_implied_price = 1.0 - p_pt

    raw_spread_ann = implied_fixed_apy - r_float
    roundtrip_fee_bp = 2.0 * (f_amm + f_perp)
    annualized_fee_drag_apr = (roundtrip_fee_bp / BP_DIVISOR) * (DAYS_PER_YEAR / dte)
    total_hurdle_apr = annualized_fee_drag_apr + buf

    abs_spread = abs(raw_spread_ann)
    net_spread_after_fees_ann = abs_spread - annualized_fee_drag_apr
    net_edge_ann = abs_spread - total_hurdle_apr

    if raw_spread_ann > total_hurdle_apr:
        direction = DIR_LONG_PT_SHORT_FLOAT
        signed_net_edge_ann = net_edge_ann
    elif -raw_spread_ann > total_hurdle_apr:
        direction = DIR_SHORT_PT_LONG_FLOAT
        signed_net_edge_ann = -net_edge_ann
    else:
        direction = DIR_FLAT
        signed_net_edge_ann = 0.0

    return {
        "symbol": str(symbol),
        "direction": direction,
        "pt_price": _clean_float(p_pt),
        "yt_implied_price": _clean_float(yt_implied_price),
        "dte_days": _clean_float(dte),
        "implied_fixed_apy": _clean_float(implied_fixed_apy),
        "expected_funding_ann": _clean_float(r_float),
        "raw_spread_ann": _clean_float(raw_spread_ann),
        "amm_fee_bp": _clean_float(f_amm),
        "perp_fee_bp": _clean_float(f_perp),
        "roundtrip_fee_bp": _clean_float(roundtrip_fee_bp),
        "annualized_fee_drag_apr": _clean_float(annualized_fee_drag_apr),
        "safety_buffer_apr": _clean_float(buf),
        "total_hurdle_apr": _clean_float(total_hurdle_apr),
        "net_spread_after_fees_ann": _clean_float(net_spread_after_fees_ann),
        "net_edge_ann": _clean_float(net_edge_ann),
        "signed_net_edge_ann": _clean_float(signed_net_edge_ann),
    }


def _infer_sleeve(row: Mapping[str, Any], symbol: str) -> str:
    """Deterministically infer opportunity sleeve from explicit column or populated fields."""
    raw = row.get("sleeve")
    if isinstance(raw, str) and raw.strip():
        norm = raw.strip().lower()
        if norm in (SLEEVE_STABLECOIN, "stable", "peg"):
            return SLEEVE_STABLECOIN
        if norm in (SLEEVE_LST, "lrt", "lst_unstake"):
            return SLEEVE_LST
        if norm in (SLEEVE_YIELD_STRIP, "pt", "pendle", "pt_yt", "yield"):
            return SLEEVE_YIELD_STRIP
        raise ValueError(f"Unsupported sleeve {raw!r} for symbol {symbol!r}")

    pt_px = row.get("pt_price")
    if pt_px is not None and pd.notna(pt_px):
        return SLEEVE_YIELD_STRIP
    m_ratio = row.get("market_ratio")
    if m_ratio is not None and pd.notna(m_ratio):
        return SLEEVE_LST
    if symbol in LST_PROFILES:
        return SLEEVE_LST
    if symbol.upper().startswith("PT_") or symbol.upper().startswith("PT-"):
        return SLEEVE_YIELD_STRIP
    return SLEEVE_STABLECOIN


def _opt_float(row: Mapping[str, Any], key: str, default: float) -> float:
    val = row.get(key)
    if val is None or pd.isna(val):
        return float(default)
    return float(val)


def _timestamp_diff_seconds(ts_curr: Any, ts_prev: Any) -> float:
    """Compute positive elapsed seconds between two ordered timestamps."""
    if isinstance(ts_curr, (pd.Timestamp, np.datetime64)) and isinstance(ts_prev, (pd.Timestamp, np.datetime64)):
        dt_s = float((pd.Timestamp(ts_curr) - pd.Timestamp(ts_prev)).total_seconds())
        return max(dt_s, 1.0)
    try:
        diff = float(ts_curr) - float(ts_prev)
        # Heuristic: integer bar indices (1, 2, 3...) default to daily steps (86400 s)
        # while epoch milliseconds (~1e12) convert via / 1000.0
        if abs(float(ts_curr)) > 1e11:
            return max(diff / 1000.0, 1.0)
        if abs(float(ts_curr)) > 1e8:
            return max(diff, 1.0)
        return max(diff * SECONDS_PER_DAY, 1.0)
    except (TypeError, ValueError):
        return SECONDS_PER_DAY


def _format_ts(ts: Any) -> str:
    """Format timestamp to a deterministic JSON-safe string."""
    if isinstance(ts, (pd.Timestamp, np.datetime64)):
        return pd.Timestamp(ts).isoformat()
    return str(ts)


def _prepare_panel(panel_df: pd.DataFrame) -> pd.DataFrame:
    """Return a non-mutating copy of panel_df with explicit `timestamp` and `symbol` columns."""
    if not isinstance(panel_df, pd.DataFrame):
        raise TypeError("panel_df must be a pandas DataFrame")
    if panel_df.empty:
        return pd.DataFrame(columns=["timestamp", "symbol"])

    df = panel_df.copy()
    if "timestamp" not in df.columns:
        df["timestamp"] = df.index
    if "symbol" not in df.columns:
        raise ValueError("panel_df must contain a 'symbol' column")

    df["symbol"] = df["symbol"].astype(str)
    # Deterministic stable sort by (timestamp, symbol); never mutates caller input
    df = df.sort_values(["timestamp", "symbol"], kind="mergesort").reset_index(drop=True)
    return df


def _enforce_caps(weights: Dict[str, float], max_coin: float, max_gross: float) -> Dict[str, float]:
    """Enforce hard per-coin and gross leverage limits without leaking across bars."""
    clipped = {sym: float(np.clip(w, -max_coin, max_coin)) for sym, w in weights.items()}
    gross = sum(abs(v) for v in clipped.values())
    if gross > max_gross and gross > 0.0:
        scale = max_gross / gross
        clipped = {sym: v * scale for sym, v in clipped.items()}
    return clipped


def _run_causal_engine(
    panel_df: pd.DataFrame,
    cfg: PegYieldConfig,
) -> Tuple[pd.DataFrame, List[Any], List[str], Dict[Any, Dict[str, Dict[str, Any]]], List[Dict[str, Any]]]:
    """Core strictly causal bar-by-bar weight generator and per-cell diagnostic recorder.

    Every decision at bar `t` uses strictly state accumulated from timestamps `<= t`.
    """
    df = _prepare_panel(panel_df)
    if df.empty:
        return pd.DataFrame(dtype=float), [], [], {}, []

    timestamps = list(pd.unique(df["timestamp"]))
    symbols = sorted(df["symbol"].unique().tolist())

    # Group rows by timestamp in strictly ascending order
    grouped: Dict[Any, List[Dict[str, Any]]] = {ts: [] for ts in timestamps}
    for rec in df.to_dict(orient="records"):
        grouped[rec["timestamp"]].append(rec)

    # Strictly causal per-symbol running state
    ema_alpha = 2.0 / (float(cfg.funding_ema_span) + 1.0)
    funding_ema: Dict[str, float] = {}
    prev_stable_depeg_bp: Dict[str, float] = {}
    prev_stable_ts: Dict[str, Any] = {}
    cooldown_left: Dict[str, int] = {}
    prev_weights: Dict[str, float] = {sym: 0.0 for sym in symbols}

    weight_rows: List[List[float]] = []
    bar_diag: Dict[Any, Dict[str, Dict[str, Any]]] = {}
    veto_log: List[Dict[str, Any]] = []

    for ts in timestamps:
        rows_t = grouped[ts]
        rows_by_sym: Dict[str, Dict[str, Any]] = {str(r["symbol"]): r for r in rows_t}

        raw_targets: Dict[str, float] = {}
        hard_zero_syms: set = set()
        diag_t: Dict[str, Dict[str, Any]] = {}

        for sym in sorted(rows_by_sym.keys()):
            row = rows_by_sym[sym]
            sleeve = _infer_sleeve(row, sym)

            # Update causal rolling funding EMA whenever perp_funding_ann is observed
            obs_funding = row.get("perp_funding_ann")
            if obs_funding is not None and pd.notna(obs_funding) and math.isfinite(float(obs_funding)):
                f_val = float(obs_funding)
                if sym not in funding_ema:
                    funding_ema[sym] = f_val
                else:
                    funding_ema[sym] = ema_alpha * f_val + (1.0 - ema_alpha) * funding_ema[sym]

            if sleeve == SLEEVE_STABLECOIN:
                prof = STABLECOIN_PROFILES.get(sym)
                mkt_px = _opt_float(row, "market_px", float("nan"))
                par_val = _opt_float(row, "par_value", 1.0)
                r_fee = _opt_float(row, "redeem_fee_bp", prof.default_redeem_fee_bp if prof else 10.0)
                r_days = _opt_float(row, "redeem_days", prof.default_redeem_days if prof else 2.0)
                slip_bp = _opt_float(row, "slippage_bp", prof.default_slippage_bp if prof else 5.0)
                gas_usd = _opt_float(row, "gas_usd", prof.default_gas_usd if prof else 10.0)
                backing = _opt_float(row, "backing_ratio", 1.0)
                r_cap = _opt_float(row, "cost_of_capital_apr", cfg.cost_of_capital_apr)
                notional = _opt_float(
                    row, "notional_usd", max(1.0, cfg.portfolio_capital_usd * cfg.max_coin)
                )

                # Causal bar-over-bar depeg widening velocity (past-only difference)
                causal_vel = 0.0
                if math.isfinite(mkt_px) and mkt_px > 0.0 and math.isfinite(par_val) and par_val > 0.0:
                    cur_depeg_bp = abs((mkt_px / par_val) - 1.0) * BP_DIVISOR
                    if sym in prev_stable_depeg_bp and sym in prev_stable_ts:
                        dt_h = max(_timestamp_diff_seconds(ts, prev_stable_ts[sym]) / 3600.0, 1.0 / 3600.0)
                        causal_vel = max(0.0, (cur_depeg_bp - prev_stable_depeg_bp[sym]) / dt_h)
                    prev_stable_depeg_bp[sym] = cur_depeg_bp
                    prev_stable_ts[sym] = ts

                provided_vel_raw = row.get("depeg_velocity_bp_per_h")
                if provided_vel_raw is not None and pd.notna(provided_vel_raw):
                    prov_vel = float(provided_vel_raw)
                    eff_vel = prov_vel if (not math.isfinite(prov_vel) or abs(prov_vel) >= causal_vel) else causal_vel
                else:
                    eff_vel = causal_vel

                res = score_stablecoin_peg_arb(
                    symbol=sym,
                    market_px=mkt_px,
                    redeem_fee_bp=r_fee,
                    redeem_days=r_days,
                    slippage_bp=slip_bp,
                    gas_usd=gas_usd,
                    notional_usd=notional,
                    backing_ratio=backing,
                    depeg_velocity_bp_per_h=eff_vel,
                    cost_of_capital_apr=r_cap,
                    par_value=par_val,
                    min_backing_ratio=cfg.min_backing_ratio,
                    max_depeg_velocity_bp_per_h=cfg.max_depeg_velocity_bp_per_h,
                    min_price_floor_frac=cfg.min_price_floor_frac,
                    min_roe_ann=cfg.min_entry_roe_ann,
                    allow_mint_premium=cfg.allow_mint_premium,
                )

                if res["solvency_veto"]:
                    cooldown_left[sym] = cfg.solvency_cooldown_bars
                    hard_zero_syms.add(sym)
                    raw_targets[sym] = 0.0
                    veto_log.append(
                        {
                            "timestamp": _format_ts(ts),
                            "symbol": sym,
                            "veto_reason": res["veto_reason"],
                            "backing_ratio": res["backing_ratio"],
                            "depeg_velocity_bp_per_h": res["depeg_velocity_bp_per_h"],
                        }
                    )
                elif cooldown_left.get(sym, 0) > 0:
                    cooldown_left[sym] -= 1
                    hard_zero_syms.add(sym)
                    raw_targets[sym] = 0.0
                elif res["action"] == ACTION_ARB_MINT_REDEEM:
                    sign = 1.0 if res["direction"] == "BUY_REDEEM" else -1.0
                    mag = cfg.max_coin * min(1.0, max(0.0, res["annualized_roe"] / cfg.edge_scale_apr))
                    raw_targets[sym] = sign * mag
                else:
                    raw_targets[sym] = 0.0

                diag_t[sym] = {"sleeve": sleeve, "row": row, "score": res}

            elif sleeve == SLEEVE_LST:
                prof = LST_PROFILES.get(sym)
                q_mkt = _opt_float(row, "market_ratio", float("nan"))
                q_red = _opt_float(row, "redemption_ratio", float("nan"))
                u_days = _opt_float(row, "unstake_days", prof.default_unstake_days if prof else 7.0)
                s_apr = _opt_float(row, "staking_apr", prof.default_staking_apr if prof else 0.03)
                e_cost = _opt_float(row, "entry_cost_bp", prof.default_entry_cost_bp if prof else cfg.default_lst_entry_cost_bp)
                x_cost = _opt_float(row, "exit_cost_bp", cfg.default_lst_exit_cost_bp)
                m_req = _opt_float(row, "perp_margin_req", prof.default_perp_margin_req if prof else cfg.default_lst_margin_req)

                if cfg.use_panel_expected_funding and row.get("expected_funding_ann") is not None and pd.notna(row.get("expected_funding_ann")):
                    exp_fund = float(row["expected_funding_ann"])
                else:
                    exp_fund = funding_ema.get(sym, _opt_float(row, "perp_funding_ann", 0.0))

                if math.isfinite(q_mkt) and q_mkt > 0.0 and math.isfinite(q_red) and q_red > 0.0 and u_days > 0.0:
                    res = score_lst_unstake_arb(
                        symbol=sym,
                        market_ratio=q_mkt,
                        redemption_ratio=q_red,
                        unstake_days=u_days,
                        staking_apr=s_apr,
                        perp_funding_ann=exp_fund,
                        entry_cost_bp=e_cost,
                        perp_margin_req=m_req,
                        exit_cost_bp=x_cost,
                        cost_of_capital_apr=cfg.cost_of_capital_apr,
                        min_roe_ann=cfg.min_entry_roe_ann,
                    )
                    if res["action"] == ACTION_ARB_LST_UNSTAKE:
                        mag = cfg.max_coin * min(1.0, max(0.0, res["annualized_roe"] / cfg.edge_scale_apr))
                        raw_targets[sym] = mag
                    else:
                        raw_targets[sym] = 0.0
                else:
                    res = {"symbol": sym, "action": ACTION_NO_EDGE, "annualized_roe": 0.0}
                    hard_zero_syms.add(sym)
                    raw_targets[sym] = 0.0

                diag_t[sym] = {"sleeve": sleeve, "row": row, "score": res}

            elif sleeve == SLEEVE_YIELD_STRIP:
                p_pt = _opt_float(row, "pt_price", float("nan"))
                dte = _opt_float(row, "dte_days", float("nan"))
                amm_bp = _opt_float(row, "amm_fee_bp", cfg.default_amm_fee_bp)
                perp_bp = _opt_float(row, "perp_fee_bp", cfg.default_perp_fee_bp)
                buf_apr = _opt_float(row, "safety_buffer_apr", cfg.default_safety_buffer_apr)

                if cfg.use_panel_expected_funding and row.get("expected_funding_ann") is not None and pd.notna(row.get("expected_funding_ann")):
                    exp_fund = float(row["expected_funding_ann"])
                else:
                    exp_fund = funding_ema.get(sym, _opt_float(row, "expected_funding_ann", 0.0))

                if math.isfinite(p_pt) and p_pt > 0.0 and math.isfinite(dte) and dte > 0.0:
                    res = score_yield_strip_arb(
                        pt_price=p_pt,
                        dte_days=dte,
                        expected_funding_ann=exp_fund,
                        amm_fee_bp=amm_bp,
                        perp_fee_bp=perp_bp,
                        safety_buffer_apr=buf_apr,
                        symbol=sym,
                    )
                    if res["direction"] == DIR_LONG_PT_SHORT_FLOAT and res["net_edge_ann"] >= cfg.min_entry_roe_ann:
                        mag = cfg.max_coin * min(1.0, max(0.0, res["net_edge_ann"] / cfg.edge_scale_apr))
                        raw_targets[sym] = mag
                    elif res["direction"] == DIR_SHORT_PT_LONG_FLOAT and res["net_edge_ann"] >= cfg.min_entry_roe_ann:
                        mag = cfg.max_coin * min(1.0, max(0.0, res["net_edge_ann"] / cfg.edge_scale_apr))
                        raw_targets[sym] = -mag
                    else:
                        raw_targets[sym] = 0.0
                else:
                    res = {"symbol": sym, "direction": DIR_FLAT, "net_edge_ann": 0.0}
                    hard_zero_syms.add(sym)
                    raw_targets[sym] = 0.0

                diag_t[sym] = {"sleeve": sleeve, "row": row, "score": res}

        # Symbols absent at bar t flatten to 0.0 (strictly causal: never carry a missing/delisted instrument)
        for sym in symbols:
            if sym not in raw_targets:
                raw_targets[sym] = 0.0
                hard_zero_syms.add(sym)

        # Enforce hard per-coin and gross caps on raw targets
        capped = _enforce_caps(raw_targets, cfg.max_coin, cfg.max_gross)

        # Apply causal rebalance deadband while NEVER blocking reductions or hard solvency exits
        final_w: Dict[str, float] = {}
        for sym in symbols:
            tgt = capped[sym]
            prev = prev_weights[sym]
            if sym in hard_zero_syms or tgt == 0.0:
                final_w[sym] = 0.0
            elif abs(tgt) < abs(prev) and (tgt * prev >= 0.0):
                # Risk reduction is never blocked by deadband
                final_w[sym] = tgt
            elif abs(tgt - prev) <= cfg.rebalance_deadband:
                final_w[sym] = prev
            else:
                final_w[sym] = tgt

        # Re-enforce hard caps post-deadband so invariant holds strictly on every bar
        final_w = _enforce_caps(final_w, cfg.max_coin, cfg.max_gross)
        prev_weights = final_w

        weight_rows.append([final_w[sym] for sym in symbols])
        bar_diag[ts] = diag_t

    weights_df = pd.DataFrame(weight_rows, index=timestamps, columns=symbols, dtype=float)
    weights_df.index.name = "timestamp"
    return weights_df, timestamps, symbols, bar_diag, veto_log


def generate_peg_yield_weights_causal(
    panel_df: pd.DataFrame,
    config: Optional[Union[PegYieldConfig, Mapping[str, Any]]] = None,
) -> pd.DataFrame:
    """Generate strictly causal bar-by-bar target portfolio weights across peg/LST/PT sleeves.

    Guarantees:
      - Bit-for-bit causal invariance: mutating or scrambling any rows with timestamp > t0
        leaves every weight row at timestamp <= t0 strictly unchanged.
      - Hard per-coin cap (|w[t, s]| <= config.max_coin) and gross cap (sum |w[t, s]| <= config.max_gross).
      - Hard solvency circuit breaker: vetoed stablecoins are forced to 0.0 immediately.
    """
    cfg = _resolve_config(config)
    weights_df, _, _, _, _ = _run_causal_engine(panel_df, cfg)
    return weights_df


def _infer_bars_per_year(timestamps: List[Any], cfg: PegYieldConfig) -> float:
    if cfg.bars_per_year is not None:
        return float(cfg.bars_per_year)
    if len(timestamps) < 2:
        return DAYS_PER_YEAR
    dts = [
        _timestamp_diff_seconds(timestamps[i], timestamps[i - 1])
        for i in range(1, len(timestamps))
    ]
    med_s = float(np.median(dts))
    if not math.isfinite(med_s) or med_s <= 0.0:
        return DAYS_PER_YEAR
    return SECONDS_PER_YEAR / med_s


def simulate_peg_yield_book(
    panel_df: pd.DataFrame,
    config: Optional[Union[PegYieldConfig, Mapping[str, Any]]] = None,
) -> Dict[str, Any]:
    """Run strictly causal bar-by-bar portfolio backtest across stablecoin, LST, and PT sleeves.

    Held weight w[t-1] earns bar t return/carry; turnover |w[t] - w[t-1]| pays realistic
    sleeve-specific execution fees, slippage, and gas scaled by config.cost_mult.
    Returns a 100% JSON-safe summary dictionary.
    """
    cfg = _resolve_config(config)
    weights_df, timestamps, symbols, bar_diag, veto_log = _run_causal_engine(panel_df, cfg)

    empty_summary = {
        "n_bars": 0,
        "bars_per_year": _clean_float(cfg.bars_per_year if cfg.bars_per_year is not None else DAYS_PER_YEAR),
        "total_return": 0.0,
        "cagr": 0.0,
        "annualized_vol": 0.0,
        "net_sharpe": 0.0,
        "gross_sharpe": 0.0,
        "max_drawdown": 0.0,
        "avg_gross_exposure": 0.0,
        "max_gross_exposure": 0.0,
        "max_single_coin_exposure": 0.0,
        "total_turnover": 0.0,
        "annualized_turnover": 0.0,
        "total_cost": 0.0,
        "solvency_veto_events": 0,
        "sleeve_pnl": {
            SLEEVE_STABLECOIN: 0.0,
            SLEEVE_LST: 0.0,
            SLEEVE_YIELD_STRIP: 0.0,
        },
    }
    if weights_df.empty:
        return {
            "summary": empty_summary,
            "config": asdict(cfg),
            "bars": [],
            "weights": {},
            "veto_log": [],
        }

    bars_per_year = _infer_bars_per_year(timestamps, cfg)
    sym_to_col = {sym: col_idx for col_idx, sym in enumerate(symbols)}

    # Per-symbol previous state for realized mark-to-market return calculation
    prev_state: Dict[str, Dict[str, Any]] = {}
    prev_w: Dict[str, float] = {sym: 0.0 for sym in symbols}

    gross_rets: List[float] = []
    costs: List[float] = []
    net_rets: List[float] = []
    turnovers: List[float] = []
    gross_exps: List[float] = []
    max_coin_obs = 0.0

    sleeve_gross_pnl: Dict[str, float] = {
        SLEEVE_STABLECOIN: 0.0,
        SLEEVE_LST: 0.0,
        SLEEVE_YIELD_STRIP: 0.0,
    }

    equity = 1.0
    peak_equity = 1.0
    max_dd = 0.0
    bar_records: List[Dict[str, Any]] = []
    weights_json: Dict[str, Dict[str, float]] = {}

    for idx, ts in enumerate(timestamps):
        dt_s = _timestamp_diff_seconds(ts, timestamps[idx - 1]) if idx > 0 else (SECONDS_PER_YEAR / bars_per_year)
        dt_years = dt_s / SECONDS_PER_YEAR
        diag_t = bar_diag[ts]

        bar_gross = 0.0
        bar_cost = 0.0
        bar_turn = 0.0
        bar_vetoes = 0

        w_row_json: Dict[str, float] = {}
        curr_w: Dict[str, float] = {}

        for sym in symbols:
            w_t = float(weights_df.iat[idx, sym_to_col[sym]])
            curr_w[sym] = w_t
            w_row_json[sym] = _clean_float(w_t)
            if abs(w_t) > max_coin_obs:
                max_coin_obs = abs(w_t)

            held = prev_w[sym]
            dw = abs(w_t - held)
            bar_turn += dw

            cell = diag_t.get(sym)
            if cell is None:
                # Instrument absent/delisted on bar t
                if abs(held) > 0.0:
                    delist_c = abs(held) * (cfg.delist_penalty_bp * cfg.cost_mult / BP_DIVISOR)
                    bar_cost += delist_c
                continue

            sleeve = cell["sleeve"]
            row = cell["row"]
            score = cell["score"]
            if sleeve == SLEEVE_STABLECOIN and score.get("solvency_veto", False):
                bar_vetoes += 1

            # 1. Realized return earned on held weight from bar t-1 -> bar t
            if abs(held) > 0.0 and sym in prev_state:
                p_prev = prev_state[sym]
                custom_ret = row.get("bar_return")
                if custom_ret is not None and pd.notna(custom_ret) and math.isfinite(float(custom_ret)):
                    sym_ret = float(custom_ret)
                elif sleeve == SLEEVE_STABLECOIN:
                    px_now = _opt_float(row, "market_px", float("nan"))
                    px_prev = p_prev.get("market_px", float("nan"))
                    carry_r = _opt_float(row, "carry_return", 0.0)
                    if math.isfinite(px_now) and px_now > 0.0 and math.isfinite(px_prev) and px_prev > 0.0:
                        sym_ret = (px_now / px_prev) - 1.0 + carry_r
                    else:
                        sym_ret = carry_r
                elif sleeve == SLEEVE_LST:
                    q_now = _opt_float(row, "market_ratio", float("nan"))
                    q_prev = p_prev.get("market_ratio", float("nan"))
                    r_now = _opt_float(row, "redemption_ratio", float("nan"))
                    r_prev = p_prev.get("redemption_ratio", float("nan"))
                    s_apr = _opt_float(row, "staking_apr", 0.0)
                    f_ann = _opt_float(row, "perp_funding_ann", 0.0)
                    mkt_ret = ((q_now / q_prev) - 1.0) if (math.isfinite(q_now) and q_now > 0.0 and math.isfinite(q_prev) and q_prev > 0.0) else 0.0
                    nav_ret = ((r_now / r_prev) - 1.0) if (math.isfinite(r_now) and r_now > 0.0 and math.isfinite(r_prev) and r_prev > 0.0) else 0.0
                    extra_stake = max(0.0, s_apr * dt_years - nav_ret)
                    sym_ret = mkt_ret + extra_stake + f_ann * dt_years
                else:  # SLEEVE_YIELD_STRIP
                    pt_now = _opt_float(row, "pt_price", float("nan"))
                    pt_prev = p_prev.get("pt_price", float("nan"))
                    dte_now = _opt_float(row, "dte_days", float("nan"))
                    dte_prev = p_prev.get("dte_days", float("nan"))
                    f_ann = _opt_float(row, "perp_funding_ann", 0.0)
                    if (
                        math.isfinite(pt_now)
                        and pt_now > 0.0
                        and math.isfinite(pt_prev)
                        and pt_prev > 0.0
                        and (not math.isfinite(dte_now) or not math.isfinite(dte_prev) or dte_now <= dte_prev + 1e-9)
                    ):
                        pt_ret = (pt_now / pt_prev) - 1.0
                    elif math.isfinite(p_prev.get("implied_fixed_apy", float("nan"))):
                        # Contract rolled to a longer maturity; accrue prior bar's fixed carry cleanly
                        pt_ret = ((1.0 + p_prev["implied_fixed_apy"]) ** dt_years) - 1.0
                    else:
                        pt_ret = 0.0
                    sym_ret = pt_ret - f_ann * dt_years

                leg_pnl = held * sym_ret
                bar_gross += leg_pnl
                sleeve_gross_pnl[sleeve] += leg_pnl

            # 2. Realistic execution cost on turnover |w[t] - w[t-1]|
            if dw > 1e-12:
                if sleeve == SLEEVE_STABLECOIN:
                    prof = STABLECOIN_PROFILES.get(sym)
                    r_fee = _opt_float(row, "redeem_fee_bp", prof.default_redeem_fee_bp if prof else 10.0)
                    slip_bp = _opt_float(row, "slippage_bp", prof.default_slippage_bp if prof else 5.0)
                    gas_usd = _opt_float(row, "gas_usd", prof.default_gas_usd if prof else 10.0)
                    one_way_bp = 0.5 * r_fee + slip_bp
                    bar_cost += (dw * (one_way_bp / BP_DIVISOR) + (gas_usd / cfg.portfolio_capital_usd)) * cfg.cost_mult
                elif sleeve == SLEEVE_LST:
                    prof = LST_PROFILES.get(sym)
                    e_bp = _opt_float(row, "entry_cost_bp", prof.default_entry_cost_bp if prof else cfg.default_lst_entry_cost_bp)
                    x_bp = _opt_float(row, "exit_cost_bp", cfg.default_lst_exit_cost_bp)
                    one_way_bp = 0.5 * (e_bp + x_bp)
                    bar_cost += dw * (one_way_bp / BP_DIVISOR) * cfg.cost_mult
                else:  # SLEEVE_YIELD_STRIP
                    amm_bp = _opt_float(row, "amm_fee_bp", cfg.default_amm_fee_bp)
                    perp_bp = _opt_float(row, "perp_fee_bp", cfg.default_perp_fee_bp)
                    one_way_bp = amm_bp + perp_bp
                    bar_cost += dw * (one_way_bp / BP_DIVISOR) * cfg.cost_mult

            # Update causal state for bar t -> t+1 return computation
            prev_state[sym] = {
                "market_px": _opt_float(row, "market_px", float("nan")),
                "market_ratio": _opt_float(row, "market_ratio", float("nan")),
                "redemption_ratio": _opt_float(row, "redemption_ratio", float("nan")),
                "pt_price": _opt_float(row, "pt_price", float("nan")),
                "dte_days": _opt_float(row, "dte_days", float("nan")),
                "implied_fixed_apy": float(score.get("implied_fixed_apy", float("nan"))),
            }

        bar_net = bar_gross - bar_cost
        held_gross = sum(abs(v) for v in prev_w.values())
        target_gross = sum(abs(v) for v in curr_w.values())
        target_net = sum(curr_w.values())

        equity = max(0.0, equity * (1.0 + bar_net))
        if equity > peak_equity:
            peak_equity = equity
        dd = (1.0 - (equity / peak_equity)) if peak_equity > 0.0 else 0.0
        if dd > max_dd:
            max_dd = dd

        gross_rets.append(bar_gross)
        costs.append(bar_cost)
        net_rets.append(bar_net)
        turnovers.append(bar_turn)
        gross_exps.append(target_gross)

        ts_str = _format_ts(ts)
        weights_json[ts_str] = w_row_json
        bar_records.append(
            {
                "timestamp": ts_str,
                "gross_return": _clean_float(bar_gross),
                "cost": _clean_float(bar_cost),
                "net_return": _clean_float(bar_net),
                "equity": _clean_float(equity),
                "drawdown": _clean_float(dd),
                "held_gross_exposure": _clean_float(held_gross),
                "gross_exposure": _clean_float(target_gross),
                "net_exposure": _clean_float(target_net),
                "turnover": _clean_float(bar_turn),
                "solvency_vetoes": int(bar_vetoes),
            }
        )
        prev_w = curr_w

    n_bars = len(net_rets)
    net_arr = np.asarray(net_rets, dtype=float)
    gross_arr = np.asarray(gross_rets, dtype=float)
    turn_arr = np.asarray(turnovers, dtype=float)
    gexp_arr = np.asarray(gross_exps, dtype=float)

    net_std = float(np.std(net_arr, ddof=1)) if n_bars > 1 else 0.0
    gross_std = float(np.std(gross_arr, ddof=1)) if n_bars > 1 else 0.0
    net_sharpe = (float(np.mean(net_arr)) / net_std) * math.sqrt(bars_per_year) if net_std > 1e-12 else 0.0
    gross_sharpe = (float(np.mean(gross_arr)) / gross_std) * math.sqrt(bars_per_year) if gross_std > 1e-12 else 0.0
    ann_vol = net_std * math.sqrt(bars_per_year)

    years = max(float(n_bars) / bars_per_year, 1e-9)
    total_return = equity - 1.0
    cagr = (equity ** (1.0 / years) - 1.0) if equity > 0.0 else -1.0

    summary = {
        "n_bars": int(n_bars),
        "bars_per_year": _clean_float(bars_per_year),
        "total_return": _clean_float(total_return),
        "cagr": _clean_float(cagr),
        "annualized_vol": _clean_float(ann_vol),
        "net_sharpe": _clean_float(net_sharpe),
        "gross_sharpe": _clean_float(gross_sharpe),
        "max_drawdown": _clean_float(max_dd),
        "avg_gross_exposure": _clean_float(float(np.mean(gexp_arr))),
        "max_gross_exposure": _clean_float(float(np.max(gexp_arr))),
        "max_single_coin_exposure": _clean_float(max_coin_obs),
        "total_turnover": _clean_float(float(np.sum(turn_arr))),
        "annualized_turnover": _clean_float(float(np.mean(turn_arr)) * bars_per_year),
        "total_cost": _clean_float(float(np.sum(costs))),
        "solvency_veto_events": int(len(veto_log)),
        "sleeve_pnl": {k: _clean_float(v) for k, v in sleeve_gross_pnl.items()},
    }

    return {
        "summary": summary,
        "config": asdict(cfg),
        "bars": bar_records,
        "weights": weights_json,
        "veto_log": veto_log,
    }


# ---------------------------------------------------------------------------
# Wave 33-D: Native Institutional Infrastructure Overlay
#   5-Sigma Depeg Liquidation Buffer + Sanctum Stale-NAV Guard +
#   Kamino Ceiling 1-bp Floor / u64::MAX Guard + Drift Hard-Block
# ---------------------------------------------------------------------------

_W33_KAMINO_SF_SCALE: int = 1 << 60
_W33_KAMINO_U64_MAX: int = (1 << 64) - 1
_W33_SANCTUM_MAX_NAV_AGE_MS: int = 30_000
_W33_DRIFT_PROGRAM_ID: str = "dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH"
_W33_BLOCKED_DRIFT_TOKENS = frozenset({
    "drift",
    "drift_v2",
    "driftv2",
    "drift-v2",
    "drift_protocol",
    "driftprotocol",
    _W33_DRIFT_PROGRAM_ID.lower(),
})
_W33_KAMINO_ALIASES = frozenset({"kamino", "klend", "kamino_lend", "solana_kamino"})
_W33_MARGINFI_ALIASES = frozenset({"marginfi", "marginfi_v2", "solana_marginfi"})
_W33_RISK_REDUCTION_INTENTS = frozenset({
    "REDUCE_ONLY",
    "HALT",
    "FLATTEN",
    "EMERGENCY_CLOSE",
    "STOP_EXIT",
    "CLOSE",
    "DELEVER",
    "RISK_REDUCTION",
})


def _w33_is_drift_blocked(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    norm = value.strip().lower()
    if not norm:
        return False
    if norm in _W33_BLOCKED_DRIFT_TOKENS or _W33_DRIFT_PROGRAM_ID.lower() in norm:
        return True
    tokens: List[str] = []
    buf: List[str] = []
    for ch in norm:
        if ch.isalnum():
            buf.append(ch)
        elif buf:
            tokens.append("".join(buf))
            buf.clear()
    if buf:
        tokens.append("".join(buf))
    return any(tok in ("drift", "driftv2", "driftprotocol") for tok in tokens)


def _w33_rat_norm(num: int, den: int) -> Tuple[int, int]:
    if den == 0:
        raise ValueError("Zero denominator in exact rational arithmetic")
    if den < 0:
        num, den = -num, -den
    if num == 0:
        return 0, 1
    g = math.gcd(abs(num), den)
    return num // g, den // g


def _w33_parse_dec_str(raw: str, name: str) -> Tuple[int, int]:
    s = raw.strip()
    if not s:
        raise ValueError(f"{name} cannot be empty")
    if s.lower() in ("nan", "+nan", "-nan", "inf", "+inf", "-inf", "infinity", "+infinity", "-infinity"):
        raise ValueError(f"{name} must be finite, got {raw!r}")
    sign = -1 if s[0] == "-" else 1
    if s[0] in "+-":
        s = s[1:]
    if not s:
        raise ValueError(f"{name} is not a valid decimal: {raw!r}")
    exp = 0
    if "e" in s or "E" in s:
        idx = s.lower().find("e")
        mant, exp_s = s[:idx], s[idx + 1 :]
        try:
            exp = int(exp_s)
        except ValueError as exc:
            raise ValueError(f"{name} has invalid exponent: {raw!r}") from exc
    else:
        mant = s
    if mant.count(".") > 1:
        raise ValueError(f"{name} is not a valid decimal: {raw!r}")
    int_p, frac_p = mant.split(".", 1) if "." in mant else (mant, "")
    digits = int_p + frac_p
    if not digits or not digits.isdigit():
        raise ValueError(f"{name} is not a valid decimal: {raw!r}")
    scale_exp = exp - len(frac_p)
    num = sign * int(digits)
    if scale_exp >= 0:
        return _w33_rat_norm(num * (10**scale_exp), 1)
    return _w33_rat_norm(num, 10 ** (-scale_exp))


def _w33_parse_rat(
    value: Any,
    name: str,
    *,
    allow_negative: bool = False,
    allow_zero: bool = True,
) -> Tuple[int, int]:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{name} must be a finite numeric value, got {value!r}")
    if isinstance(value, (int, np.integer)):
        num, den = int(value), 1
    elif hasattr(value, "is_finite") and hasattr(value, "as_integer_ratio"):
        if not value.is_finite():
            raise ValueError(f"{name} must be finite, got {value!r}")
        num, den = value.as_integer_ratio()
    elif isinstance(value, str):
        num, den = _w33_parse_dec_str(value, name)
    elif isinstance(value, (float, np.floating)):
        fv = float(value)
        if not math.isfinite(fv):
            raise ValueError(f"{name} must be finite, got {value!r}")
        num, den = _w33_parse_dec_str(repr(fv), name)
    else:
        raise ValueError(f"{name} has unsupported numeric type {type(value).__name__}")
    num, den = _w33_rat_norm(num, den)
    if not allow_negative and num < 0:
        raise ValueError(f"{name} must be >= 0, got {value!r}")
    if not allow_zero and num == 0:
        raise ValueError(f"{name} must be non-zero, got {value!r}")
    return num, den


def _w33_rat_sub(a: Tuple[int, int], b: Tuple[int, int]) -> Tuple[int, int]:
    return _w33_rat_norm(a[0] * b[1] - b[0] * a[1], a[1] * b[1])


def _w33_rat_mul(a: Tuple[int, int], b: Tuple[int, int]) -> Tuple[int, int]:
    return _w33_rat_norm(a[0] * b[0], a[1] * b[1])


def _w33_rat_div(a: Tuple[int, int], b: Tuple[int, int]) -> Tuple[int, int]:
    return _w33_rat_norm(a[0] * b[1], a[1] * b[0])


def _w33_rat_abs(a: Tuple[int, int]) -> Tuple[int, int]:
    return abs(a[0]), a[1]


def _w33_rat_cmp(a: Tuple[int, int], b: Tuple[int, int]) -> int:
    lhs = a[0] * b[1]
    rhs = b[0] * a[1]
    return -1 if lhs < rhs else (1 if lhs > rhs else 0)


def _w33_rat_str(r: Tuple[int, int], places: int = 6, *, round_ceil: bool = False) -> str:
    num, den = r
    neg = num < 0
    abs_n = abs(num)
    scale = 10**places
    scaled = abs_n * scale
    if round_ceil and not neg:
        q = 0 if scaled == 0 else -((-scaled) // den)
    else:
        q, rem = divmod(scaled, den)
        if 2 * rem > den or (2 * rem == den and (q % 2 == 1)):
            q += 1
    if q == 0:
        return "0"
    whole, frac = divmod(q, scale)
    prefix = "-" if neg else ""
    if places == 0 or frac == 0:
        return f"{prefix}{whole}"
    return f"{prefix}{whole}.{str(frac).rjust(places, '0').rstrip('0')}"


def _w33_check_clock(
    telemetry_ts_ms: Optional[int],
    now_ms: Optional[int],
    max_age_ms: int,
) -> Tuple[bool, Optional[int], str]:
    if isinstance(max_age_ms, bool) or not isinstance(max_age_ms, int) or max_age_ms < 0:
        raise ValueError(f"max_age_ms must be non-negative int, got {max_age_ms!r}")
    if telemetry_ts_ms is None and now_ms is None:
        return True, None, "CLOCK_NOT_SUPPLIED"
    if telemetry_ts_ms is None or now_ms is None:
        return False, None, "INCOMPLETE_TELEMETRY_CLOCK"
    if isinstance(telemetry_ts_ms, bool) or not isinstance(telemetry_ts_ms, int) or telemetry_ts_ms < 0:
        raise ValueError(f"telemetry_ts_ms must be non-negative int, got {telemetry_ts_ms!r}")
    if isinstance(now_ms, bool) or not isinstance(now_ms, int) or now_ms < 0:
        raise ValueError(f"now_ms must be non-negative int, got {now_ms!r}")
    age_ms = now_ms - telemetry_ts_ms
    if age_ms < 0:
        return False, age_ms, "FUTURE_TELEMETRY_FAIL_CLOSED"
    if age_ms > max_age_ms:
        return False, age_ms, "STALE_TELEMETRY_FAIL_CLOSED"
    return True, age_ms, "FRESH"


def apply_wave33_infra_overlay(
    *,
    asset: str = "jitoSOL",
    protocol: str = "sanctum",
    venue: str = "solana_defi_jito",
    flash_provider: str = "kamino",
    base_notional_usd: Any = "10000",
    depeg_sigma: Any = "0.004",
    liquidation_buffer: Any = "0.05",
    max_five_sigma_cap: Any = "0.10",
    onchain_nav: Any = "1.1200",
    quoted_nav: Any = "1.1190",
    nav_ts_ms: Optional[int] = None,
    max_nav_age_ms: int = _W33_SANCTUM_MAX_NAV_AGE_MS,
    max_nav_divergence_bp: Any = "150",
    flash_fee_bps: Optional[Any] = None,
    kamino_reserve_decoded: bool = False,
    kamino_flash_loan_fee_sf: Optional[int] = None,
    verified_marginfi_v2: bool = False,
    telemetry_ts_ms: Optional[int] = None,
    now_ms: Optional[int] = None,
    max_age_ms: int = 3_600_000,
    reduce_only: bool = False,
    order_intent: str = "ENTRY",
    live: bool = False,
) -> Dict[str, Any]:
    """Wave 33-D native infrastructure overlay for `peg_and_yield_arb`.

    Enforces:
      - Exact 5-sigma depeg liquidation buffer survival (`liquidation_buffer >= 5 * depeg_sigma`)
      - Sanctum stale-NAV age & on-chain NAV divergence guard (`<= 30s`, `<= 150 bp`)
      - Kamino ceiling 1-bp floor, 0-bp unverified refusal, & u64::MAX disabled-reserve guard
      - Drift Protocol permanent hard-block & unconditional risk-reduction immunity
    """
    if live is not False:
        raise PermissionError("PAPER_SHADOW_ONLY: peg_and_yield_arb refuses live=True")
    for bval, bname in (
        (reduce_only, "reduce_only"),
        (kamino_reserve_decoded, "kamino_reserve_decoded"),
        (verified_marginfi_v2, "verified_marginfi_v2"),
    ):
        if not isinstance(bval, bool):
            raise ValueError(f"{bname} must be bool, got {bval!r}")
    if isinstance(max_nav_age_ms, bool) or not isinstance(max_nav_age_ms, int) or max_nav_age_ms < 0:
        raise ValueError(f"max_nav_age_ms must be non-negative int, got {max_nav_age_ms!r}")
    if nav_ts_ms is not None and (isinstance(nav_ts_ms, bool) or not isinstance(nav_ts_ms, int) or nav_ts_ms < 0):
        raise ValueError(f"nav_ts_ms must be non-negative int, got {nav_ts_ms!r}")
    if kamino_flash_loan_fee_sf is not None:
        if isinstance(kamino_flash_loan_fee_sf, bool) or not isinstance(kamino_flash_loan_fee_sf, int) or kamino_flash_loan_fee_sf < 0:
            raise ValueError(f"kamino_flash_loan_fee_sf must be non-negative int, got {kamino_flash_loan_fee_sf!r}")

    notional_r = _w33_parse_rat(base_notional_usd, "base_notional_usd", allow_negative=False)
    sigma_r = _w33_parse_rat(depeg_sigma, "depeg_sigma", allow_negative=False)
    liq_buf_r = _w33_parse_rat(liquidation_buffer, "liquidation_buffer", allow_negative=False)
    max_5s_r = _w33_parse_rat(max_five_sigma_cap, "max_five_sigma_cap", allow_negative=False, allow_zero=False)
    oc_nav_r = _w33_parse_rat(onchain_nav, "onchain_nav", allow_negative=False, allow_zero=False)
    q_nav_r = _w33_parse_rat(quoted_nav, "quoted_nav", allow_negative=False, allow_zero=False)
    max_div_r = _w33_parse_rat(max_nav_divergence_bp, "max_nav_divergence_bp", allow_negative=False)
    supplied_fl_r = None if flash_fee_bps is None else _w33_parse_rat(flash_fee_bps, "flash_fee_bps", allow_negative=False)

    is_fresh, age_ms, clock_status = _w33_check_clock(telemetry_ts_ms, now_ms, max_age_ms)
    intent = str(order_intent or "ENTRY").strip().upper()
    risk_red = bool(reduce_only or intent in _W33_RISK_REDUCTION_INTENTS)

    raw_vetoes: List[str] = []
    if not is_fresh:
        raw_vetoes.append(clock_status)

    drift_blocked = any(_w33_is_drift_blocked(x) for x in (protocol, venue, flash_provider, asset))
    if drift_blocked:
        raw_vetoes.append("DRIFT_PROTOCOL_BLOCKED")

    # 5-sigma depeg liquidation buffer check
    five_sigma_r = _w33_rat_mul((5, 1), sigma_r)
    buf_surplus_r = _w33_rat_sub(liq_buf_r, five_sigma_r)
    if buf_surplus_r[0] < 0:
        raw_vetoes.append("FIVE_SIGMA_DEPEG_BUFFER_BREACH")
    if _w33_rat_cmp(five_sigma_r, max_5s_r) > 0:
        raw_vetoes.append("FIVE_SIGMA_DEPEG_SHOCK_EXCEEDS_CAP")

    # Sanctum stale-NAV guard
    nav_div_bp_r = _w33_rat_mul(_w33_rat_div(_w33_rat_abs(_w33_rat_sub(q_nav_r, oc_nav_r)), oc_nav_r), (10_000, 1))
    nav_status = "VERIFIED_ONCHAIN_NAV"
    nav_age_ms: Optional[int] = None
    if nav_ts_ms is not None:
        if now_ms is None:
            nav_status = "UNPRICED_STALE_NAV"
            raw_vetoes.append("UNPRICED_STALE_NAV")
        else:
            nav_age_ms = now_ms - nav_ts_ms
            if nav_age_ms < 0 or nav_age_ms > max_nav_age_ms:
                nav_status = "UNPRICED_STALE_NAV"
                raw_vetoes.append("UNPRICED_STALE_NAV")
    if _w33_rat_cmp(nav_div_bp_r, max_div_r) > 0:
        nav_status = "UNPRICED_STALE_NAV"
        raw_vetoes.append("SANCTUM_NAV_DIVERGENCE_BREACH")

    # Kamino ceiling 1-bp floor & u64::MAX guard
    prov_norm = str(flash_provider or "").strip().lower()
    resolved_fl_bp_r: Tuple[int, int] = (0, 1)
    if prov_norm in _W33_KAMINO_ALIASES:
        if kamino_flash_loan_fee_sf is not None:
            if kamino_flash_loan_fee_sf == _W33_KAMINO_U64_MAX:
                raw_vetoes.append("KAMINO_FLASH_LOAN_DISABLED_U64_MAX")
                resolved_fl_bp_r = (1, 1)
            elif kamino_flash_loan_fee_sf > _W33_KAMINO_SF_SCALE:
                raw_vetoes.append("KAMINO_INVALID_SF")
                resolved_fl_bp_r = (1, 1)
            else:
                decoded_r = _w33_rat_norm(kamino_flash_loan_fee_sf * 10_000, _W33_KAMINO_SF_SCALE)
                if supplied_fl_r is not None and _w33_rat_cmp(supplied_fl_r, decoded_r) < 0:
                    raw_vetoes.append("KAMINO_FLASH_FEE_UNDERSTATED")
                    resolved_fl_bp_r = decoded_r
                else:
                    resolved_fl_bp_r = decoded_r if supplied_fl_r is None else supplied_fl_r
        elif supplied_fl_r is None:
            resolved_fl_bp_r = (1, 1)
        elif supplied_fl_r[0] == 0 and not kamino_reserve_decoded:
            raw_vetoes.append("KAMINO_ZERO_BP_UNVERIFIED")
            resolved_fl_bp_r = (1, 1)
        elif _w33_rat_cmp(supplied_fl_r, (1, 1)) < 0 and not kamino_reserve_decoded:
            raw_vetoes.append("KAMINO_BELOW_1BP_CEILING_FLOOR")
            resolved_fl_bp_r = (1, 1)
        else:
            resolved_fl_bp_r = supplied_fl_r
    elif prov_norm in _W33_MARGINFI_ALIASES:
        if not verified_marginfi_v2 and (supplied_fl_r is None or supplied_fl_r[0] == 0):
            raw_vetoes.append("MARGINFI_V2_UNVERIFIED")
            resolved_fl_bp_r = (1, 1)
        else:
            resolved_fl_bp_r = (0, 1) if supplied_fl_r is None else supplied_fl_r
    elif supplied_fl_r is not None:
        resolved_fl_bp_r = supplied_fl_r

    if risk_red:
        allowed = True
        eff_mult_r = (1, 1)
        veto_reasons: List[str] = []
        bypassed_vetoes = list(raw_vetoes)
        action = f"ALLOW_{intent}"
    else:
        allowed = len(raw_vetoes) == 0
        eff_mult_r = (1, 1) if allowed else (0, 1)
        veto_reasons = list(raw_vetoes)
        bypassed_vetoes = []
        action = "ALLOW_PEG_YIELD_ARB" if allowed else "BLOCKED_ENTRY"

    eff_notional_r = _w33_rat_mul(notional_r, eff_mult_r)

    return {
        "strategy": "peg_and_yield_arb",
        "wave33_infra_upgraded": WAVE33_INFRA_UPGRADED,
        "execution_mode": EXECUTION_MODE,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "asset": str(asset).strip(),
        "protocol": str(protocol).strip().lower(),
        "flash_provider": prov_norm,
        "order_intent": intent,
        "reduce_only": risk_red,
        "risk_reduction_bypass": risk_red,
        "allowed": allowed,
        "action": action,
        "five_sigma_depeg_shock": _w33_rat_str(five_sigma_r, 6),
        "liquidation_buffer": _w33_rat_str(liq_buf_r, 6),
        "five_sigma_buffer_surplus": _w33_rat_str(buf_surplus_r, 6),
        "sanctum_nav_status": nav_status,
        "nav_divergence_bp": _w33_rat_str(nav_div_bp_r, 4),
        "nav_age_ms": nav_age_ms,
        "resolved_flash_fee_bps": _w33_rat_str(resolved_fl_bp_r, 4, round_ceil=True),
        "drift_blocked": drift_blocked,
        "effective_size_mult": _w33_rat_str(eff_mult_r, 4),
        "base_notional_usd": _w33_rat_str(notional_r, 4),
        "effective_notional_usd": _w33_rat_str(eff_notional_r, 4),
        "telemetry_fresh": is_fresh,
        "telemetry_age_ms": age_ms,
        "clock_status": clock_status,
        "veto_reasons": veto_reasons,
        "bypassed_vetoes": bypassed_vetoes,
    }
