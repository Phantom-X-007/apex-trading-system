"""Offline deterministic verification suite for apex/strategies/clmm_active_lp_engine.py.

Covers:
  1. Exact CLMM liquidity sizing, reserve calculation, value continuity at boundaries
     Pa and Pb, and capital concentration multiplier vs full-range Uniswap V2.
  2. Finite-difference verification of exact Delta (dV/dP == x(P)) everywhere and
     exact Short Gamma (d^2V/dP^2 == -0.5 * L * P^(-3/2)) inside range, plus
     Gamma == 0 strictly outside range.
  3. Exact instantaneous LVR APR: Milionis-Moallemi-Roughgarden-Zhang V2 limit (sigma^2/8),
     identity with 0.5 * |gamma| * sigma^2 * P^2 / V(P), exact quadratic volatility
     scaling (2x vol -> 4x LVR), inverse range-width scaling, and zero outside range.
  4. Pool economics scoring & optimal range width selection:
     - Honest rejection (deploy_recommended=False, NO_VIABLE_RANGE) of high-vol /
       low-volume toxic pools.
     - Interior width optimization balancing Fee APR vs LVR + Gas + Hedge drag.
     - Hyperliquid short-perp funding carry sign convention (positive funding adds yield,
       negative funding drags yield).
  5. Causal bar-by-bar simulation:
     - Exact P&L conservation & non-negative bar LVR invariant on every bar.
     - Delta-hedged CLMM sharply slashes directional drawdown during a -40% price crash
       versus unhedged CLMM LP and 50/50 HODL.
     - Positive vs negative perp funding carry verification and range recentering /
       hedge band rebalance counting.
  6. MANDATORY docs/GROUND_TRUTH.md §0.6 / §6.5 lookahead shuffling test:
     scrambling all future prices, volumes, and funding strictly after bar t0 leaves
     all bar decisions, reserves, hedges, fees, costs, and equity at bars <= t0
     bit-for-bit identical (while verifying future bars > t0 actually change).
  7. Strict JSON safety (allow_nan=False) across all outputs, input validation guards,
     and static AST zero-I/O / zero-network / zero-signing security audit.
"""
from __future__ import annotations

import ast
import json
import math
from pathlib import Path
import re

import numpy as np
import pytest

from apex.strategies.clmm_active_lp_engine import (
    CLMMPosition,
    DEFAULT_HL_MAKER_BP,
    DEFAULT_HL_TAKER_BP,
    PoolEconomics,
    STATUS_NO_VIABLE_RANGE,
    STATUS_OPTIMAL_RANGE_FOUND,
    clmm_liquidity_from_capital,
    clmm_state_at_price,
    compute_instantaneous_lvr_apr,
    compute_instantaneous_lvr_usd_per_year,
    expected_recenters_per_year,
    optimize_clmm_range_width,
    score_clmm_pool_economics,
    simulate_delta_hedged_clmm,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = REPO_ROOT / "apex" / "strategies" / "clmm_active_lp_engine.py"


# ---------------------------------------------------------------------------
# 1. Exact CLMM Reserves, Boundary Continuity & V2 Concentration Multiplier
# ---------------------------------------------------------------------------


def test_clmm_value_and_reserve_continuity_at_boundaries_pa_and_pb():
    capital = 100_000.0
    p0 = 3_000.0
    pa = 2_700.0
    pb = 3_300.0

    liq = clmm_liquidity_from_capital(capital, p0, pa, pb)
    assert liq > 0.0

    # Round-trip capital recovery at entry price
    st_mid = clmm_state_at_price(liq, p0, pa, pb)
    assert st_mid["value_usd"] == pytest.approx(capital, rel=1e-12)
    assert st_mid["in_range"] is True
    assert st_mid["x"] > 0.0 and st_mid["y"] > 0.0

    # Continuity at lower boundary Pa
    eps = 1e-6
    st_a_left = clmm_state_at_price(liq, pa - eps, pa, pb)
    st_a_exact = clmm_state_at_price(liq, pa, pa, pb)
    st_a_right = clmm_state_at_price(liq, pa + eps, pa, pb)

    assert st_a_left["in_range"] is False
    assert st_a_exact["in_range"] is False
    assert st_a_right["in_range"] is True
    assert st_a_exact["y"] == pytest.approx(0.0, abs=1e-12)
    assert st_a_left["value_usd"] == pytest.approx(st_a_exact["value_usd"], rel=1e-8)
    assert st_a_right["value_usd"] == pytest.approx(st_a_exact["value_usd"], rel=1e-8)
    assert st_a_left["x"] == pytest.approx(st_a_exact["x"], rel=1e-8)
    assert st_a_right["x"] == pytest.approx(st_a_exact["x"], rel=1e-8)
    assert st_a_left["delta_base"] == pytest.approx(st_a_right["delta_base"], rel=1e-8)

    # Continuity at upper boundary Pb
    st_b_left = clmm_state_at_price(liq, pb - eps, pa, pb)
    st_b_exact = clmm_state_at_price(liq, pb, pa, pb)
    st_b_right = clmm_state_at_price(liq, pb + eps, pa, pb)

    assert st_b_left["in_range"] is True
    assert st_b_exact["in_range"] is False
    assert st_b_right["in_range"] is False
    assert st_b_exact["x"] == pytest.approx(0.0, abs=1e-12)
    assert st_b_left["value_usd"] == pytest.approx(st_b_exact["value_usd"], rel=1e-8)
    assert st_b_right["value_usd"] == pytest.approx(st_b_exact["value_usd"], rel=1e-8)
    assert st_b_left["y"] == pytest.approx(st_b_exact["y"], rel=1e-8)
    assert st_b_right["y"] == pytest.approx(st_b_exact["y"], rel=1e-8)
    assert st_b_left["delta_base"] == pytest.approx(0.0, abs=1e-6)
    assert st_b_right["delta_base"] == pytest.approx(0.0, abs=1e-12)


def test_clmm_concentration_multiplier_matches_uniswap_v3_exact_identity():
    # Symmetric geometric range [P/k, k*P] has exact Uniswap V3 whitepaper efficiency
    # M = 1 / (1 - 1 / sqrt(k)) = sqrt(k) / (sqrt(k) - 1)
    p = 2_500.0
    k = 1.10
    pa = p / k
    pb = p * k
    cap = 50_000.0

    liq_v3 = clmm_liquidity_from_capital(cap, p, pa, pb)
    liq_v2 = cap / (2.0 * math.sqrt(p))
    st = clmm_state_at_price(liq_v3, p, pa, pb)

    expected_mult = 1.0 / (1.0 - 1.0 / math.sqrt(k))
    assert st["concentration_multiplier"] == pytest.approx(expected_mult, rel=1e-12)
    assert (liq_v3 / liq_v2) == pytest.approx(expected_mult, rel=1e-12)
    # Exact 50/50 base/quote split at geometric midpoint
    assert st["base_weight"] == pytest.approx(0.5, rel=1e-12)
    assert st["quote_weight"] == pytest.approx(0.5, rel=1e-12)

    # Full-range limit approaches 1.0 (Uniswap V2)
    st_full = clmm_state_at_price(liq_v2, p, 1e-12, 1e18)
    assert st_full["concentration_multiplier"] == pytest.approx(1.0, rel=1e-5)

    # CLMMPosition helper round-trip
    pos = CLMMPosition.from_capital("ETH-USDC-5BP", cap, p, pa, pb, fee_tier=0.0005)
    assert pos.liquidity == pytest.approx(liq_v3, rel=1e-12)
    assert pos.state_at(p)["value_usd"] == pytest.approx(cap, rel=1e-12)
    json.dumps(pos.to_dict(), allow_nan=False)


# ---------------------------------------------------------------------------
# 2. Finite-Difference Verification of Exact Delta and Exact Short Gamma
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("test_price", [2_800.0, 3_000.0, 3_180.0])
def test_exact_delta_and_gamma_inside_range_via_finite_differences(test_price: float):
    pa, pb = 2_700.0, 3_300.0
    liq = clmm_liquidity_from_capital(100_000.0, 3_000.0, pa, pb)

    # Optimal float64 steps balancing truncation vs roundoff on V(P) ~ 1e5, P ~ 3e3:
    # h_delta ~ P * eps^(1/3) ~ 0.02; h_gamma ~ P * eps^(1/4) ~ 0.5
    h_delta = 1e-2
    h_gamma = 0.5

    st_center = clmm_state_at_price(liq, test_price, pa, pb)
    st_dm = clmm_state_at_price(liq, test_price - h_delta, pa, pb)
    st_dp = clmm_state_at_price(liq, test_price + h_delta, pa, pb)
    st_gm = clmm_state_at_price(liq, test_price - h_gamma, pa, pb)
    st_gp = clmm_state_at_price(liq, test_price + h_gamma, pa, pb)

    # Central finite differences for dV/dP, d^2V/dP^2, and d(Delta)/dP
    fd_delta = (st_dp["value_usd"] - st_dm["value_usd"]) / (2.0 * h_delta)
    fd_gamma_from_v = (
        st_gp["value_usd"] - 2.0 * st_center["value_usd"] + st_gm["value_usd"]
    ) / (h_gamma * h_gamma)
    fd_gamma_from_delta = (st_dp["delta_base"] - st_dm["delta_base"]) / (2.0 * h_delta)

    expected_gamma = -0.5 * liq * (test_price ** -1.5)

    assert st_center["in_range"] is True
    assert st_center["delta_base"] == pytest.approx(st_center["x"], rel=1e-15)
    assert st_center["delta_base"] == pytest.approx(fd_delta, rel=1e-9)
    assert st_center["gamma_base_per_usd"] < 0.0
    assert st_center["gamma_base_per_usd"] == pytest.approx(expected_gamma, rel=1e-14)
    assert st_center["gamma_base_per_usd"] == pytest.approx(fd_gamma_from_v, rel=1e-7)
    assert st_center["gamma_base_per_usd"] == pytest.approx(fd_gamma_from_delta, rel=1e-10)


@pytest.mark.parametrize("outside_price", [1_800.0, 2_650.0, 2_700.0, 3_300.0, 3_500.0, 5_000.0])
def test_gamma_is_exact_zero_outside_range_and_delta_matches_fd(outside_price: float):
    pa, pb = 2_700.0, 3_300.0
    liq = clmm_liquidity_from_capital(100_000.0, 3_000.0, pa, pb)
    st = clmm_state_at_price(liq, outside_price, pa, pb)

    assert st["in_range"] is False
    assert st["gamma_base_per_usd"] == 0.0
    assert st["dollar_gamma_usd"] == 0.0
    assert st["concentration_multiplier"] == 0.0

    # Verify linear V(P) (zero curvature) strictly outside the boundary
    if outside_price < pa - 2.0 or outside_price > pb + 2.0:
        h = 1.0
        st_m = clmm_state_at_price(liq, outside_price - h, pa, pb)
        st_p = clmm_state_at_price(liq, outside_price + h, pa, pb)
        fd_delta = (st_p["value_usd"] - st_m["value_usd"]) / (2.0 * h)
        fd_gamma = (st_p["value_usd"] - 2.0 * st["value_usd"] + st_m["value_usd"]) / (h * h)
        assert st["delta_base"] == pytest.approx(fd_delta, abs=1e-9)
        assert fd_gamma == pytest.approx(0.0, abs=1e-9)
        assert st_p["delta_base"] == pytest.approx(st_m["delta_base"], abs=1e-15)


# ---------------------------------------------------------------------------
# 3. Closed-Form Instantaneous LVR Scaling Laws
# ---------------------------------------------------------------------------


def test_instantaneous_lvr_quadratic_vol_inverse_width_and_v2_limit():
    p = 3_000.0
    w_narrow = 0.04
    w_mid = 0.08
    w_wide = 0.16

    pa_m, pb_m = p * (1.0 - w_mid), p * (1.0 + w_mid)
    liq = clmm_liquidity_from_capital(100_000.0, p, pa_m, pb_m)
    st = clmm_state_at_price(liq, p, pa_m, pb_m)

    # Exact identity: LVR_APR == (0.5 * |gamma| * sigma^2 * P^2) / V(P) == (0.25 * L * sqrt(P) * sigma^2) / V(P)
    vol = 0.80
    lvr_apr = compute_instantaneous_lvr_apr(p, pa_m, pb_m, vol)
    lvr_usd_yr = compute_instantaneous_lvr_usd_per_year(liq, p, pa_m, pb_m, vol)
    lvr_from_gamma = 0.5 * abs(st["gamma_base_per_usd"]) * (vol ** 2) * (p ** 2)
    assert lvr_usd_yr == pytest.approx(lvr_from_gamma, rel=1e-13)
    assert lvr_apr == pytest.approx(lvr_usd_yr / st["value_usd"], rel=1e-13)

    # Exact quadratic scaling with annualized volatility: 2x vol -> 4x LVR
    lvr_vol_1 = compute_instantaneous_lvr_apr(p, pa_m, pb_m, 0.40)
    lvr_vol_2 = compute_instantaneous_lvr_apr(p, pa_m, pb_m, 0.80)
    lvr_vol_3 = compute_instantaneous_lvr_apr(p, pa_m, pb_m, 1.20)
    assert (lvr_vol_2 / lvr_vol_1) == pytest.approx(4.0, rel=1e-14)
    assert (lvr_vol_3 / lvr_vol_1) == pytest.approx(9.0, rel=1e-14)

    # Exact inverse scaling with range width (narrower range -> strictly higher LVR)
    lvr_narrow = compute_instantaneous_lvr_apr(p, p * (1.0 - w_narrow), p * (1.0 + w_narrow), vol)
    lvr_wide = compute_instantaneous_lvr_apr(p, p * (1.0 - w_wide), p * (1.0 + w_wide), vol)
    assert lvr_narrow > lvr_apr > lvr_wide > 0.0
    # Halving width roughly doubles LVR (~2x up to O(w) arithmetic-range asymmetry)
    assert 1.9 < (lvr_narrow / lvr_apr) < 2.1
    assert 1.9 < (lvr_apr / lvr_wide) < 2.1

    # Full-range Uniswap V2 limit: LVR_APR -> sigma^2 / 8
    lvr_v2 = compute_instantaneous_lvr_apr(p, 1e-12, 1e18, 1.0)
    assert lvr_v2 == pytest.approx(0.125, rel=1e-5)

    # Zero outside range and zero at zero volatility
    assert compute_instantaneous_lvr_apr(pa_m - 1.0, pa_m, pb_m, vol) == 0.0
    assert compute_instantaneous_lvr_apr(pb_m + 1.0, pa_m, pb_m, vol) == 0.0
    assert compute_instantaneous_lvr_apr(p, pa_m, pb_m, 0.0) == 0.0


# ---------------------------------------------------------------------------
# 4. Pool Economics Gate & Optimal Range Width Solver
# ---------------------------------------------------------------------------


def test_toxic_high_vol_low_volume_pool_honestly_rejected():
    """High-vol / low-volume pool must fail every width and return NO_VIABLE_RANGE."""
    toxic_pool = PoolEconomics(
        pool_id="MEME-USDC-30BP",
        base_symbol="MEME",
        quote_symbol="USDC",
        spot_price=1.50,
        daily_volume_usd=800_000.0,   # Low volume: Vol/TVL = 0.04/day -> V2 Fee APR = 4.38%
        pool_tvl_usd=20_000_000.0,
        fee_tier=0.0030,
        ann_vol=1.40,                 # High vol: V2 LVR APR = 24.5% (5.6x Fee APR!)
    )
    sc = score_clmm_pool_economics(
        toxic_pool,
        range_half_width_pct=0.12,
        capital_usd=50_000.0,
        hedge_funding_ann=0.0,
        gas_usd_per_rebalance=2.0,
        hedge_fee_bp=DEFAULT_HL_TAKER_BP,
    )
    assert sc["deploy_recommended"] is False
    assert sc["lvr_apr"] > sc["fee_apr"]
    assert sc["net_expected_apr"] < 0.0
    assert "lvr_exceeds_fee_and_funding" in sc["rejection_reasons"]

    opt = optimize_clmm_range_width(toxic_pool, capital_usd=50_000.0)
    assert opt["status"] == STATUS_NO_VIABLE_RANGE
    assert opt["deploy_recommended"] is False
    assert opt["optimal_range_half_width_pct"] is None
    assert opt["optimal_score"] is None
    assert opt["best_net_expected_apr"] < 0.0
    json.dumps(opt, allow_nan=False)


def test_viable_pool_selects_interior_optimal_width_and_prices_funding_sign():
    """High-volume pool picks an interior width maximizing Net APR over LVR + gas + hedge drag."""
    # Base V2 Fee APR = 365 * (28M / 50M) * 0.0005 = 10.22%; V2 LVR APR = 0.72^2 / 8 = 6.48%
    healthy_pool = PoolEconomics(
        pool_id="ETH-USDC-5BP",
        base_symbol="ETH",
        quote_symbol="USDC",
        spot_price=3_000.0,
        daily_volume_usd=28_000_000.0,
        pool_tvl_usd=50_000_000.0,
        fee_tier=0.0005,
        ann_vol=0.72,
    )
    opt = optimize_clmm_range_width(
        healthy_pool,
        capital_usd=25_000.0,
        width_grid_pct=(0.01, 0.02, 0.05, 0.08, 0.12, 0.20, 0.35),
        hedge_funding_ann=0.10,          # +10% positive HL funding received by short perp
        gas_usd_per_rebalance=5.0,
        hedge_fee_bp=DEFAULT_HL_TAKER_BP,
    )
    assert opt["status"] == STATUS_OPTIMAL_RANGE_FOUND
    assert opt["deploy_recommended"] is True
    assert opt["optimal_range_half_width_pct"] is not None
    # Ultra-narrow 1% width is punished by 1/w^2 gas & swap churn -> interior optimum > 0.01 and < 0.35
    assert 0.01 < opt["optimal_range_half_width_pct"] < 0.35
    assert opt["best_net_expected_apr"] > opt["safety_hurdle_apr"]

    # Check exact accounting identity on every candidate
    for cand in opt["candidates"]:
        expected_net = (
            cand["fee_apr"]
            + cand["hedge_funding_apr"]
            - cand["lvr_apr"]
            - cand["rebalance_gas_apr"]
            - cand["recenter_swap_apr"]
            - cand["hedge_slippage_apr"]
        )
        assert cand["net_expected_apr"] == pytest.approx(expected_net, rel=1e-12, abs=1e-12)

    # Funding sign convention: positive funding helps short perp, negative funding hurts
    sc_pos = score_clmm_pool_economics(healthy_pool, 0.08, 25_000.0, hedge_funding_ann=0.12)
    sc_zero = score_clmm_pool_economics(healthy_pool, 0.08, 25_000.0, hedge_funding_ann=0.0)
    sc_neg = score_clmm_pool_economics(healthy_pool, 0.08, 25_000.0, hedge_funding_ann=-0.12)
    assert sc_pos["hedge_funding_apr"] > 0.0
    assert sc_neg["hedge_funding_apr"] < 0.0
    assert sc_pos["net_expected_apr"] > sc_zero["net_expected_apr"] > sc_neg["net_expected_apr"]

    # Maker (1.5 bp) strictly lowers hedge drag vs taker (4.5 bp)
    sc_maker = score_clmm_pool_economics(
        healthy_pool, 0.08, 25_000.0, hedge_fee_bp=DEFAULT_HL_MAKER_BP
    )
    sc_taker = score_clmm_pool_economics(
        healthy_pool, 0.08, 25_000.0, hedge_fee_bp=DEFAULT_HL_TAKER_BP
    )
    assert sc_maker["hedge_slippage_apr"] < sc_taker["hedge_slippage_apr"]
    assert sc_maker["net_expected_apr"] > sc_taker["net_expected_apr"]

    # Brownian recenter frequency scales inversely with width squared
    lam_05 = expected_recenters_per_year(0.05, 0.80)
    lam_10 = expected_recenters_per_year(0.10, 0.80)
    assert 3.9 < (lam_05 / lam_10) < 4.1
    json.dumps(opt, allow_nan=False)


# ---------------------------------------------------------------------------
# 5. Causal Replay: -40% Crash Drawdown Protection & Exact P&L Conservation
# ---------------------------------------------------------------------------


def test_delta_hedged_lp_slashes_drawdown_during_40pct_crash():
    """During a -40% spot crash, delta-hedged CLMM drastically slashes max DD vs unhedged LP."""
    n_bars = 120
    # Smoothly declining -40% crash from $3,000 down to $1,800 with realistic hourly wiggle
    t = np.arange(n_bars, dtype=np.float64)
    drift_path = 3_000.0 * (0.60 ** (t / (n_bars - 1)))
    wiggle = 1.0 + 0.008 * np.sin(2.0 * np.pi * t / 11.0)
    wiggle[0] = 1.0
    wiggle[-1] = 1.0
    prices = (drift_path * wiggle).tolist()
    assert prices[-1] / prices[0] == pytest.approx(0.60, rel=1e-9)

    volumes = [1_200_000.0] * n_bars  # Hourly swap volume
    funding = [0.0000125] * n_bars    # Hyperliquid floor 0.00125%/h = 10.95%/yr

    res = simulate_delta_hedged_clmm(
        price_series=prices,
        volume_series=volumes,
        pool_tvl_usd=50_000_000.0,
        fee_tier=0.0005,
        capital_usd=100_000.0,
        range_half_width_pct=0.08,
        hedge_band_delta_frac=0.05,
        gas_usd=2.0,
        hedge_fee_bp=DEFAULT_HL_TAKER_BP,
        funding_series=funding,
    )

    u = res["unhedged_clmm"]
    h = res["delta_hedged_clmm"]
    hodl = res["hodl_50_50"]

    # 50/50 HODL loses exactly 20% on a -40% base crash
    assert hodl["total_return_pct"] == pytest.approx(-20.0, rel=1e-9)
    assert hodl["max_drawdown"] >= 0.199

    # Unhedged LP suffers heavy directional crash drawdown (> 18%)
    assert u["max_drawdown"] > 0.18
    assert u["range_recenter_count"] >= 4
    assert u["gas_burn_usd"] == pytest.approx(u["range_recenter_count"] * 2.0, rel=1e-12)

    # Delta-hedged LP earns large positive perp hedge PnL offsetting the crash
    assert h["hedge_price_pnl_usd"] > 20_000.0
    assert h["hedge_funding_pnl_usd"] > 0.0
    assert h["hedge_rebalance_count"] > 0
    assert h["rebalance_count"] == h["range_recenter_count"] + h["hedge_rebalance_count"]

    # Drawdown slashed by > 70% relative to unhedged LP
    assert h["max_drawdown"] < u["max_drawdown"] * 0.30
    assert h["max_drawdown"] < 0.06
    assert h["net_pnl_usd"] > u["net_pnl_usd"]
    assert h["net_pnl_usd"] > hodl["net_pnl_usd"]
    assert res["comparison"]["drawdown_reduction_rel"] > 0.70

    # Exact P&L conservation identity for both unhedged and delta-hedged sleeves
    u_reconstructed = (
        u["fee_income_usd"]
        + u["lp_price_pnl_usd"]
        - u["gas_burn_usd"]
        - u["recenter_swap_cost_usd"]
    )
    assert u["net_pnl_usd"] == pytest.approx(u_reconstructed, abs=1e-6)

    h_reconstructed = (
        h["fee_income_usd"]
        + h["lp_price_pnl_usd"]
        + h["hedge_price_pnl_usd"]
        + h["hedge_funding_pnl_usd"]
        - h["gas_burn_usd"]
        - h["recenter_swap_cost_usd"]
        - h["hedge_fee_burn_usd"]
    )
    assert h["net_pnl_usd"] == pytest.approx(h_reconstructed, abs=1e-6)

    # Concavity invariant: realized bar LVR >= 0 on every single bar
    for bar in res["bars"]:
        assert bar["unhedged"]["bar_lvr_usd"] >= 0.0
        assert bar["delta_hedged"]["bar_lvr_usd"] >= 0.0

    json.dumps(res, allow_nan=False)


def test_range_bound_high_volume_chop_generates_positive_hedged_yield():
    """In mean-reverting range-bound chop with high swap volume, delta-hedged LP profits net."""
    n_bars = 168  # 1 week hourly
    t = np.arange(n_bars, dtype=np.float64)
    # Mild +-3% oscillation well inside +-8% range -> zero recenter gas, steady fees
    prices = (3_000.0 * (1.0 + 0.025 * np.sin(2.0 * np.pi * t / 24.0))).tolist()
    volumes = [5_000_000.0] * n_bars
    funding = [0.000015] * n_bars

    res = simulate_delta_hedged_clmm(
        price_series=prices,
        volume_series=volumes,
        pool_tvl_usd=40_000_000.0,
        fee_tier=0.0005,
        capital_usd=100_000.0,
        range_half_width_pct=0.08,
        hedge_band_delta_frac=0.05,
        gas_usd=2.0,
        hedge_fee_bp=DEFAULT_HL_TAKER_BP,
        funding_series=funding,
    )
    h = res["delta_hedged_clmm"]
    assert h["range_recenter_count"] == 0
    assert h["gas_burn_usd"] == 0.0
    assert h["fee_income_usd"] > h["realized_lvr_usd"]
    assert h["net_pnl_usd"] > 0.0
    assert h["net_sharpe"] > 0.0


# ---------------------------------------------------------------------------
# 6. MANDATORY GROUND_TRUTH.md §0.6 / §6.5 Lookahead Shuffling Invariance Test
# ---------------------------------------------------------------------------


def test_mandatory_lookahead_shuffling_invariance_ground_truth_0_6():
    """Scrambling all future bars > t0 MUST leave all decisions/hedges <= t0 bit-for-bit identical."""
    rng = np.random.default_rng(20261122)
    n_bars = 100
    cutoff = 49

    # Build a rich trajectory that triggers both range recenters and hedge rebalances before & after t0
    log_rets = rng.normal(loc=-0.001, scale=0.022, size=n_bars)
    log_rets[0] = 0.0
    prices_clean = (2_500.0 * np.exp(np.cumsum(log_rets))).tolist()
    volumes_clean = rng.uniform(500_000.0, 4_500_000.0, size=n_bars).tolist()
    funding_clean = rng.normal(loc=0.0000125, scale=0.00005, size=n_bars).tolist()

    # Variant 1: violently scramble + scale future prices, volumes, and funding strictly after cutoff
    prices_scrambled = list(prices_clean)
    volumes_scrambled = list(volumes_clean)
    funding_scrambled = list(funding_clean)

    tail_idx = np.arange(cutoff + 1, n_bars)
    perm = rng.permutation(tail_idx)
    for dst, src in zip(tail_idx, perm):
        prices_scrambled[dst] = prices_clean[src] * 2.25
        volumes_scrambled[dst] = volumes_clean[src] * 5.0 + 10_000_000.0
        funding_scrambled[dst] = -funding_clean[src] * 8.0 + 0.0005

    # Variant 2: reverse the future tail
    prices_reversed = prices_clean[: cutoff + 1] + list(reversed(prices_clean[cutoff + 1 :]))
    volumes_reversed = volumes_clean[: cutoff + 1] + list(reversed(volumes_clean[cutoff + 1 :]))
    funding_reversed = funding_clean[: cutoff + 1] + list(reversed(funding_clean[cutoff + 1 :]))

    kwargs = dict(
        pool_tvl_usd=30_000_000.0,
        fee_tier=0.0005,
        capital_usd=100_000.0,
        range_half_width_pct=0.06,
        hedge_band_delta_frac=0.04,
        gas_usd=2.5,
        hedge_fee_bp=DEFAULT_HL_TAKER_BP,
    )

    out_clean = simulate_delta_hedged_clmm(
        prices_clean, volumes_clean, funding_series=funding_clean, **kwargs
    )
    out_scrambled = simulate_delta_hedged_clmm(
        prices_scrambled, volumes_scrambled, funding_series=funding_scrambled, **kwargs
    )
    out_reversed = simulate_delta_hedged_clmm(
        prices_reversed, volumes_reversed, funding_series=funding_reversed, **kwargs
    )

    # Bit-for-bit JSON equality on every single bar <= cutoff (reserves, ranges, hedges, fees, PnL, equity)
    prefix_clean = json.dumps(out_clean["bars"][: cutoff + 1], sort_keys=True, allow_nan=False)
    prefix_scrambled = json.dumps(
        out_scrambled["bars"][: cutoff + 1], sort_keys=True, allow_nan=False
    )
    prefix_reversed = json.dumps(
        out_reversed["bars"][: cutoff + 1], sort_keys=True, allow_nan=False
    )
    assert prefix_clean == prefix_scrambled
    assert prefix_clean == prefix_reversed

    # Test power: confirm meaningful activity occurred before cutoff AND future bars strictly differ
    hedges_before = sum(1 for b in out_clean["bars"][: cutoff + 1] if b["delta_hedged"]["hedge_rebalanced"])
    assert hedges_before >= 1
    assert out_clean["bars"][cutoff + 1 :] != out_scrambled["bars"][cutoff + 1 :]
    assert out_clean["bars"][cutoff + 1 :] != out_reversed["bars"][cutoff + 1 :]


# ---------------------------------------------------------------------------
# 7. Input Validation, Edge Cases, JSON Safety & AST Zero-I/O Security Audit
# ---------------------------------------------------------------------------


def test_input_validation_guards_and_json_safety():
    with pytest.raises(ValueError):
        clmm_liquidity_from_capital(1000.0, 100.0, 110.0, 90.0)  # pb <= pa
    with pytest.raises(ValueError):
        clmm_liquidity_from_capital(-10.0, 100.0, 90.0, 110.0)
    with pytest.raises(ValueError):
        clmm_state_at_price(100.0, 0.0, 90.0, 110.0)
    with pytest.raises(ValueError):
        compute_instantaneous_lvr_apr(100.0, 90.0, 110.0, -0.5)
    with pytest.raises(ValueError):
        simulate_delta_hedged_clmm([], [], 1e6, 0.0005, 1e4)
    with pytest.raises(ValueError):
        simulate_delta_hedged_clmm([100.0, 101.0], [1000.0], 1e6, 0.0005, 1e4)
    with pytest.raises(ValueError):
        simulate_delta_hedged_clmm([100.0, -5.0], [1000.0, 1000.0], 1e6, 0.0005, 1e4)

    # Zero-vol pool produces JSON-safe None for expected_dwell_days (never inf/nan)
    zero_vol_pool = PoolEconomics(
        pool_id="USDC-USDT-1BP",
        base_symbol="USDT",
        quote_symbol="USDC",
        spot_price=1.0,
        daily_volume_usd=50_000_000.0,
        pool_tvl_usd=50_000_000.0,
        fee_tier=0.0001,
        ann_vol=0.0,
    )
    sc_zv = score_clmm_pool_economics(zero_vol_pool, 0.02, 10_000.0)
    assert sc_zv["lvr_apr"] == 0.0
    assert sc_zv["expected_dwell_days"] is None
    json.dumps(sc_zv, allow_nan=False)

    # Single-bar simulation runs cleanly with JSON-safe output
    one_bar = simulate_delta_hedged_clmm([3_000.0], [100_000.0], 10_000_000.0, 0.0005, 50_000.0)
    assert one_bar["delta_hedged_clmm"]["net_sharpe"] == 0.0
    assert one_bar["delta_hedged_clmm"]["rebalance_count"] == 0
    json.dumps(one_bar, allow_nan=False)


def test_ast_static_security_zero_io_network_wallet_or_signing():
    """Static AST & regex audit verifying pure offline stdlib + numpy only."""
    source = MODULE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(MODULE_PATH))

    allowed_top_imports = {"__future__", "dataclasses", "math", "typing", "numpy"}
    forbidden_modules = {
        "web3",
        "eth_account",
        "eth_keys",
        "eth_abi",
        "eth_utils",
        "solders",
        "solana",
        "anchorpy",
        "ccxt",
        "requests",
        "httpx",
        "aiohttp",
        "urllib",
        "websockets",
        "socket",
        "subprocess",
        "os",
        "pathlib",
        "shutil",
        "sqlite3",
        "pickle",
    }

    imported_roots = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                imported_roots.add(node.module.split(".")[0])

    assert imported_roots.isdisjoint(forbidden_modules), (
        f"Forbidden imports found: {imported_roots & forbidden_modules}"
    )
    assert imported_roots <= allowed_top_imports, (
        f"Unexpected non-pure imports found: {imported_roots - allowed_top_imports}"
    )

    forbidden_calls = {"open", "eval", "exec", "__import__"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id not in forbidden_calls, f"Forbidden builtin call: {node.func.id}"

    forbidden_patterns = (
        r"\bweb3\b",
        r"\beth_account\b",
        r"\bsend_raw_transaction\b",
        r"\bsign_transaction\b",
        r"\bprivate_key\b",
        r"\bsecret_key\b",
        r"\bmnemonic\b",
        r"\bseed_phrase\b",
        r"\bAccount\.from_key\b",
        r"\bKeypair\b",
        r"\bWallet\b",
        r"https?://",
        r"wss?://",
    )
    for pat in forbidden_patterns:
        assert re.search(pat, source, flags=re.IGNORECASE) is None, (
            f"Forbidden security token matched pattern {pat!r} in {MODULE_PATH}"
        )
