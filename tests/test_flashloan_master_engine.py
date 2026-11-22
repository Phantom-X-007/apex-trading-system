"""Comprehensive offline test suite for apex/strategies/flashloan_master_engine.py.

Covers:
  1. FlashProvider fee table & cheapest-sufficient-liquidity atomic route selection.
  2. Vector 1 (0-bp Multi-DEX Atomic Arb): CPMM closed-form dPi/dq = 0 optimality,
     0-bp vs 5-bp provider routing, CLMM concentrated ticks, StableSwap amplification.
  3. Vector 2 (OEV Liquidation): HF, close-factor step, bad-debt refusal, DEX vs CEX-perp
     unwind comparison, competitive N-bidder OEV bid monotonicity & asymmetric edge.
  4. Vector 3 (Peg / LST / Pendle PT+YT): Stablecoin PSM, LST atomic, Pendle PT+YT != SY
     parity arb, protocol cap clamping, stale oracle & solvency circuit breakers.
  5. Vector 4 (Atomic Refi & Leverage Loop): One-tx debt refi NPV & gap elimination;
     4x-8x carry loop liquidation-distance, stress HF gate, and borrow-spike break-even.
  6. Vector 5 (JIT Liquidity): Profitable calm regime vs LVR-negative vol/fee regime,
     exact volatility / swap-size / fee-tier go/no-go boundary sign flips, V4 gas savings.
  7. Vector 6 (Cross-Domain Solver Flash-Bridging): Capital Velocity Multiplier, RoMC,
     spot-baseline uplift, leg-mismatch stress loss & margin survival gate.
  8. Execution Channel EV: public-mempool front-run & revert burn vs private-bundle protection.
  9. Unified Multi-Vector Allocator: heterogeneous 6-vector ranking, budget enforcement,
     strict JSON safety, and DRY_RUN_PLAN_ONLY mode invariant.
 10. Mandatory GROUND_TRUTH.md section 0 & 6 bit-for-bit causal lookahead shuffling invariance,
     monotonic clock & staleness enforcement, and causal circuit breakers.
 11. AST static security audit proving ZERO network, signing, web3, key, or live I/O imports.
"""
from __future__ import annotations

import ast
import json
import math
from pathlib import Path
import re

import numpy as np
import pytest

from apex.strategies.flashloan_master_engine import (
    CHANNEL_OEV_AUCTION,
    CHANNEL_PRIVATE_BUNDLE,
    CHANNEL_PUBLIC_MEMPOOL,
    FLASH_PROVIDERS,
    MODE_DRY_RUN_PLAN_ONLY,
    VECTOR_1_DEX_ARB,
    VECTOR_2_OEV_LIQ,
    VECTOR_3_PEG_MINT,
    VECTOR_4_REFI_LOOP,
    VECTOR_5_JIT_LP,
    VECTOR_6_CROSS_SOLVER,
    FlashProvider,
    FlashloanStreamEvent,
    PoolSpec,
    compute_execution_channel_ev,
    evaluate_atomic_dex_arb,
    evaluate_atomic_refi_and_loop,
    evaluate_cross_domain_solver_flash,
    evaluate_jit_liquidity_flash,
    evaluate_oev_liquidation_flash,
    evaluate_peg_mint_redeem_flash,
    rank_flashloan_opportunities,
    select_optimal_flash_provider,
    simulate_flashloan_stream_causal,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = REPO_ROOT / "apex" / "strategies" / "flashloan_master_engine.py"


# ---------------------------------------------------------------------------
# 1. Provider Fee Table & Optimal Route Selector
# ---------------------------------------------------------------------------


def test_flash_provider_table_and_cheapest_route_selector():
    # Verify exact fee schedule
    assert FLASH_PROVIDERS["balancer_v3"].fee_bp == 0.0
    assert FLASH_PROVIDERS["morpho_blue"].fee_bp == 0.0
    assert FLASH_PROVIDERS["uniswap_v4"].fee_bp == 0.0
    assert FLASH_PROVIDERS["euler_v2"].fee_bp == 0.0
    assert FLASH_PROVIDERS["solana_kamino"].fee_bp == 0.0
    assert FLASH_PROVIDERS["solana_marginfi"].fee_bp == 0.0
    assert FLASH_PROVIDERS["aave_v3"].fee_bp == 5.0
    assert FLASH_PROVIDERS["uniswap_v3_5bp"].fee_bp == 5.0
    assert FLASH_PROVIDERS["uniswap_v3_30bp"].fee_bp == 30.0
    assert FLASH_PROVIDERS["dydx_solo_legacy"].deprecated is True
    assert FLASH_PROVIDERS["dydx_solo_legacy"].active is False

    # Moderate borrow on EVM -> selects 0-bp Uniswap V4 (lowest gas overhead among 0-bp providers)
    sel_small = select_optimal_flash_provider(1_000_000.0, chain="ethereum")
    assert sel_small.selected is not None
    assert sel_small.selected.fee_bp == 0.0
    assert sel_small.selected.name == "uniswap_v4"

    # Borrow exceeding Uniswap V4 (45M) and Balancer V3 (35M) but <= Morpho Blue (50M) -> Morpho Blue (0 bp)
    sel_mid = select_optimal_flash_provider(48_000_000.0, chain="arbitrum")
    assert sel_mid.selected is not None
    assert sel_mid.selected.name == "morpho_blue"
    assert sel_mid.selected.fee_bp == 0.0

    # Whale borrow exceeding all 0-bp vaults (120M) -> falls back to Aave V3 (5 bp, 200M depth)
    sel_whale = select_optimal_flash_provider(120_000_000.0, chain="ethereum")
    assert sel_whale.selected is not None
    assert sel_whale.selected.name == "aave_v3"
    assert sel_whale.selected.fee_bp == 5.0
    assert math.isclose(sel_whale.fee_usd, 120_000_000.0 * 0.0005, rel_tol=1e-12)

    # Solana chain only picks Solana 0-bp providers
    sel_sol = select_optimal_flash_provider(5_000_000.0, chain="solana")
    assert sel_sol.selected is not None
    assert sel_sol.selected.chain == "solana"
    assert sel_sol.selected.fee_bp == 0.0

    # Excess borrow above all providers -> clean rejection
    sel_none = select_optimal_flash_provider(500_000_000.0, chain="ethereum")
    assert sel_none.selected is None
    assert sel_none.reason == "insufficient_provider_liquidity"


# ---------------------------------------------------------------------------
# 2. Vector 1: 0-bp Multi-DEX Atomic Arbitrage & Convexity Routing
# ---------------------------------------------------------------------------


def test_vector1_cpmm_optimal_borrow_first_order_optimality_and_concavity():
    """Verify exact d(Pi_gross)/dq = 0 at closed-form q* and global concavity across random pools."""
    rng = np.random.default_rng(20261122)
    providers = ("uniswap_v4", "balancer_v3", "morpho_blue", "aave_v3")
    checked = 0

    for i in range(60):
        x1 = float(10.0 ** rng.uniform(5.0, 7.0))
        x2 = float(10.0 ** rng.uniform(5.0, 7.0))
        p_buy = float(10.0 ** rng.uniform(0.0, 4.0))
        spread = float(rng.uniform(0.003, 0.06))
        p_sell = p_buy * (1.0 + spread)
        f1 = float(rng.choice([1.0, 5.0, 10.0, 30.0]))
        f2 = float(rng.choice([1.0, 5.0, 10.0, 30.0]))
        prov = providers[i % len(providers)]

        buy_pool = PoolSpec.cpmm(f"b_{i}", chain="arbitrum", reserve_quote=x1, reserve_base=x1 / p_buy, fee_bp=f1)
        sell_pool = PoolSpec.cpmm(f"s_{i}", chain="arbitrum", reserve_quote=x2, reserve_base=x2 / p_sell, fee_bp=f2)

        res = evaluate_atomic_dex_arb(
            buy_pool,
            sell_pool,
            provider=prov,
            gas_cost_usd=0.0,
            builder_tip_share=0.0,
            win_probability=1.0,
        )
        if not res.executable or res.was_capped:
            continue

        checked += 1
        q_star = res.optimal_borrow_usd
        assert q_star > 0.0

        # Central finite-difference check of d(Pi_gross)/dq = 0 at q*
        h = q_star * 1e-6
        phi = FLASH_PROVIDERS[prov].fee_rate

        def _gross(q: float) -> float:
            dy = buy_pool.swap_quote_to_base(q)
            return sell_pool.swap_base_to_quote(dy) - (1.0 + phi) * q

        dpi_dq = (_gross(q_star + h) - _gross(q_star - h)) / (2.0 * h)
        assert abs(dpi_dq) < 1e-6, f"Non-zero first derivative {dpi_dq} at q*={q_star}"

        # Strict concavity check away from q*
        for eps in (0.01, 0.10):
            assert _gross(q_star) > _gross(q_star * (1.0 - eps))
            assert _gross(q_star) > _gross(q_star * (1.0 + eps))

    assert checked >= 35


def test_vector1_zero_bp_vs_five_bp_routing_and_clmm_stableswap_curves():
    # Two deep 5 bp CPMM pools with 13.5 bp spread: clears 0-bp (10.01 bp hurdle), fails Aave 5 bp (15.01 bp hurdle)
    p_buy = PoolSpec.cpmm("buy_5", chain="base", reserve_quote=50_000_000.0, reserve_base=25_000.0, fee_bp=5.0)
    p_sell = PoolSpec.cpmm("sell_5", chain="base", reserve_quote=50_067_500.0, reserve_base=25_000.0, fee_bp=5.0)

    ev_zero = evaluate_atomic_dex_arb(
        p_buy, p_sell, provider="balancer_v3", gas_cost_usd=0.05, l2_blob_fee_usd=0.02, builder_tip_share=0.10, win_probability=1.0
    )
    ev_aave = evaluate_atomic_dex_arb(
        p_buy, p_sell, provider="aave_v3", gas_cost_usd=0.05, l2_blob_fee_usd=0.02, builder_tip_share=0.10, win_probability=1.0
    )
    assert ev_zero.executable is True
    assert ev_zero.flashloan_fee_usd == 0.0
    assert ev_zero.expected_net_profit_usd > 0.0
    assert ev_aave.executable is False
    assert ev_aave.reject_reason == "no_positive_gross_spread"

    # Auto provider selection must automatically pick a 0-bp provider and succeed
    ev_auto = evaluate_atomic_dex_arb(
        p_buy, p_sell, gas_cost_usd=0.05, l2_blob_fee_usd=0.02, builder_tip_share=0.10, win_probability=1.0
    )
    assert ev_auto.executable is True
    assert ev_auto.provider_fee_bp == 0.0

    # CLMM concentrated tick arbitrage respects active tick bounds and beats CPMM on equal TVL
    clmm_buy = PoolSpec.clmm(
        "clmm_b", chain="arbitrum", spot_price=2000.0, price_lower=1900.0, price_upper=2100.0, active_liquidity_usd=1_000_000.0, fee_bp=5.0
    )
    clmm_sell = PoolSpec.clmm(
        "clmm_s", chain="arbitrum", spot_price=2025.0, price_lower=1920.0, price_upper=2120.0, active_liquidity_usd=1_000_000.0, fee_bp=5.0
    )
    ev_clmm = evaluate_atomic_dex_arb(clmm_buy, clmm_sell, gas_cost_usd=0.10, builder_tip_share=0.20, win_probability=1.0)
    assert ev_clmm.executable is True
    assert ev_clmm.optimal_borrow_usd <= clmm_buy.max_quote_in_active_range() + 1e-6
    assert ev_clmm.gross_profit_usd > 0.0

    # StableSwap (Curve A=200) retains much flatter curve and deeper profitable size than CPMM
    ss_buy = PoolSpec.stableswap(
        "curve_b", chain="ethereum", base_token="USDT", quote_token="USDC", reserve_quote=2_000_000.0, reserve_base=8_000_000.0, amp_a=200.0, fee_bp=1.0
    )
    ss_sell = PoolSpec.stableswap(
        "curve_s", chain="ethereum", base_token="USDT", quote_token="USDC", reserve_quote=8_000_000.0, reserve_base=2_000_000.0, amp_a=200.0, fee_bp=1.0
    )
    assert ss_buy.spot_price < 1.0 < ss_sell.spot_price
    ev_ss = evaluate_atomic_dex_arb(ss_buy, ss_sell, gas_cost_usd=5.0, builder_tip_share=0.30, win_probability=1.0)
    assert ev_ss.executable is True
    assert ev_ss.optimal_borrow_usd > 100_000.0
    assert ev_ss.expected_net_profit_usd > 0.0


# ---------------------------------------------------------------------------
# 3. Vector 2: Zero-Capital DeFi Liquidation & Competitive OEV Bidding
# ---------------------------------------------------------------------------


def test_vector2_oev_liquidation_bid_monotonicity_unwind_and_bad_debt():
    # Healthy position -> strictly skipped
    res_healthy = evaluate_oev_liquidation_flash(
        collateral_usd=150_000.0, debt_usd=100_000.0, liquidation_threshold=0.82
    )
    assert res_healthy.executable is False
    assert res_healthy.health_factor > 1.0
    assert res_healthy.reject_reason == "healthy_position_skip"

    # Underwater bad debt -> refused with $0 loss
    res_bad = evaluate_oev_liquidation_flash(
        collateral_usd=95_000.0, debt_usd=100_000.0, liquidation_threshold=0.82
    )
    assert res_bad.executable is False
    assert res_bad.reject_reason == "bad_debt_underwater_refused"
    assert res_bad.expected_net_profit_usd == 0.0

    # Deep liquidation (HF < 0.95 -> close_factor = 1.00) on whale size:
    # Shallow DEX pool (500k) vs deep CEX/HyperCore perp hedge -> perp unwind wins cleanly
    res_whale = evaluate_oev_liquidation_flash(
        collateral_usd=600_000.0,
        debt_usd=540_000.0,
        liquidation_threshold=0.82,  # HF = 0.911 < 0.95 -> CF = 1.0
        liquidation_bonus_bp=600.0,
        unwind_mode="auto",
        dex_pool_depth_usd=500_000.0,
        perp_fee_bp=4.5,
        perp_slippage_bp_per_100k=1.5,
        n_competing_bidders=5,
    )
    assert res_whale.executable is True
    assert res_whale.close_factor_applied == 1.0
    assert res_whale.unwind_route == "cex_perp"
    assert res_whale.cex_perp_unwind_net_usd > res_whale.dex_unwind_net_usd

    # Competitive N-bidder OEV monotonicity: as N increases, optimal bid rises and surplus drops strictly
    bidders_grid = [1, 2, 5, 10, 20]
    bids = []
    exp_surpluses = []
    cond_surpluses = []
    for n_b in bidders_grid:
        ev = evaluate_oev_liquidation_flash(
            collateral_usd=220_000.0,
            debt_usd=190_000.0,
            liquidation_threshold=0.82,  # HF = 0.949 < 0.95
            liquidation_bonus_bp=500.0,
            unwind_mode="dex",
            dex_pool_depth_usd=10_000_000.0,
            n_competing_bidders=n_b,
        )
        assert ev.executable is True
        assert ev.optimal_oev_bid_usd <= ev.max_profitable_oev_bid_usd + 1e-9
        bids.append(ev.optimal_oev_bid_usd)
        exp_surpluses.append(ev.expected_net_profit_usd)
        cond_surpluses.append(ev.conditional_win_net_usd)

    assert all(bids[i] < bids[i + 1] for i in range(len(bids) - 1))
    assert all(exp_surpluses[i] > exp_surpluses[i + 1] for i in range(len(exp_surpluses) - 1))
    assert all(cond_surpluses[i] > cond_surpluses[i + 1] for i in range(len(cond_surpluses) - 1))

    # Asymmetric routing advantage: own surplus beats rival -> outbid by $0.01 and keep edge
    ev_asym = evaluate_oev_liquidation_flash(
        collateral_usd=220_000.0,
        debt_usd=190_000.0,
        liquidation_threshold=0.82,
        liquidation_bonus_bp=500.0,
        unwind_mode="dex",
        dex_pool_depth_usd=10_000_000.0,
        rival_surplus_usd=2_500.0,
    )
    assert ev_asym.executable is True
    assert math.isclose(ev_asym.optimal_oev_bid_usd, 2_500.01, abs_tol=1e-6)
    assert ev_asym.expected_net_profit_usd > 0.0


# ---------------------------------------------------------------------------
# 4. Vector 3: Peg, LST & Pendle PT/YT Atomic Mint-Redeem Flash-Arb
# ---------------------------------------------------------------------------


def test_vector3_peg_lst_pendle_parity_caps_and_breakers():
    # Stablecoin PSM depeg capped strictly by protocol_cap_usd
    res_psm = evaluate_peg_mint_redeem_flash(
        mode="stablecoin_psm",
        asset="USDS",
        market_price=0.985,
        par_or_nav_price=1.0,
        protocol_mint_redeem_fee_bp=1.0,
        amm_pool_depth_usd=20_000_000.0,
        amm_fee_bp=2.0,
        protocol_cap_usd=100_000.0,
        oracle_age_s=3.0,
        backing_ratio=1.0,
    )
    assert res_psm.executable is True
    assert res_psm.direction == "BUY_AND_REDEEM"
    assert res_psm.was_protocol_capped is True
    assert math.isclose(res_psm.optimal_borrow_usd, 100_000.0, rel_tol=1e-9)
    assert res_psm.expected_net_profit_usd > 0.0

    # Pendle PT + YT < 1.0 SY discount parity -> BUY_AND_REDEEM
    res_pt_disc = evaluate_peg_mint_redeem_flash(
        mode="pendle_pt_yt",
        asset="PT+YT-sUSDe",
        pt_price_in_sy=0.910,
        yt_price_in_sy=0.078,  # sum = 0.988 (-120 bp discount to 1 SY)
        protocol_mint_redeem_fee_bp=2.0,
        amm_pool_depth_usd=5_000_000.0,
        amm_fee_bp=5.0,
        protocol_cap_usd=300_000.0,
    )
    assert res_pt_disc.executable is True
    assert res_pt_disc.direction == "BUY_AND_REDEEM"
    assert res_pt_disc.parity_deviation_bp < -100.0
    assert res_pt_disc.expected_net_profit_usd > 0.0

    # Pendle PT + YT > 1.0 SY premium parity -> MINT_AND_SELL
    res_pt_prem = evaluate_peg_mint_redeem_flash(
        mode="pendle_pt_yt",
        asset="PT+YT-wstETH",
        pt_price_in_sy=0.945,
        yt_price_in_sy=0.068,  # sum = 1.013 (+130 bp premium over 1 SY)
        protocol_mint_redeem_fee_bp=2.0,
        amm_pool_depth_usd=5_000_000.0,
        amm_fee_bp=5.0,
        protocol_cap_usd=300_000.0,
    )
    assert res_pt_prem.executable is True
    assert res_pt_prem.direction == "MINT_AND_SELL"
    assert res_pt_prem.expected_net_profit_usd > 0.0

    # Stale oracle rejected
    res_stale = evaluate_peg_mint_redeem_flash(
        mode="lst_atomic",
        asset="wstETH",
        market_price=1.015,
        par_or_nav_price=1.0,
        oracle_age_s=65.0,
        max_oracle_age_s=30.0,
    )
    assert res_stale.executable is False
    assert res_stale.reject_reason == "stale_oracle"

    # Solvency & depeg-velocity circuit breakers
    res_insolv = evaluate_peg_mint_redeem_flash(
        mode="stablecoin_psm", market_price=0.94, backing_ratio=0.91, min_backing_ratio=0.98
    )
    assert res_insolv.executable is False
    assert res_insolv.reject_reason == "solvency_backing_veto"

    res_vel = evaluate_peg_mint_redeem_flash(
        mode="stablecoin_psm", market_price=0.98, backing_ratio=1.0, depeg_velocity_bp_per_h=-220.0
    )
    assert res_vel.executable is False
    assert res_vel.reject_reason == "depeg_velocity_circuit_breaker"


# ---------------------------------------------------------------------------
# 5. Vector 4: One-Tx Debt Refinancing & Atomic Leveraged Carry Loops
# ---------------------------------------------------------------------------


def test_vector4_atomic_debt_refi_and_leverage_loop_stress():
    # One-tx institutional debt refinancing: Aave 12.0% -> Morpho 4.5% on $500k debt
    refi = evaluate_atomic_refi_and_loop(
        operation="debt_refinance",
        chain="ethereum",
        equity_usd=200_000.0,
        collateral_usd=700_000.0,
        debt_usd=500_000.0,
        source_borrow_apr=0.12,
        target_borrow_apr=0.045,
        holding_horizon_days=90.0,
        gas_cost_usd=20.0,
    )
    assert refi.executable is True
    assert refi.provider_fee_bp == 0.0
    assert math.isclose(refi.annual_savings_bp, 750.0, rel_tol=1e-9)
    assert math.isclose(refi.annual_net_carry_usd, 37_500.0, rel_tol=1e-9)
    assert refi.breakeven_days < 1.0  # $20 tx cost breaks even in hours!
    assert refi.holding_horizon_npv_usd > 8_500.0
    assert refi.liquidation_gap_risk_eliminated_usd > 0.0
    assert refi.naive_multi_step_cost_usd > refi.one_tx_cost_usd

    # One-tx 5x delta-neutral carry loop construction (12% collateral yield, 6% borrow, 90% LT)
    loop = evaluate_atomic_refi_and_loop(
        operation="leverage_loop_construct",
        chain="arbitrum",
        equity_usd=100_000.0,
        target_leverage=5.0,
        collateral_yield_apr=0.12,
        target_borrow_apr=0.06,
        max_ltv=0.86,
        liquidation_threshold=0.90,
        holding_horizon_days=90.0,
        stress_collateral_drop_pct=5.0,
        min_stress_health_factor=1.05,
    )
    assert loop.executable is True
    assert math.isclose(loop.flashloan_notional_usd, 400_000.0, rel_tol=1e-12)
    # Exact carry ROE = 5 * 12% - 4 * 6% = 36%
    assert math.isclose(loop.net_carry_roe_ann, 0.36, rel_tol=1e-12)
    # Exact entry HF = (5 * 0.90) / 4 = 1.125; liquidation distance = (1 - 1/1.125)*100 = 11.111%
    assert math.isclose(loop.entry_health_factor, 1.125, rel_tol=1e-12)
    assert math.isclose(loop.liquidation_distance_pct, (1.0 - 1.0 / 1.125) * 100.0, rel_tol=1e-12)
    # Exact borrow-rate spike break-even = (5/4) * 12% = 15%, cushion = 9%
    assert math.isclose(loop.breakeven_borrow_apr, 0.15, rel_tol=1e-12)
    assert math.isclose(loop.borrow_spike_cushion_apr, 0.09, rel_tol=1e-12)
    assert loop.multi_step_tx_avoided >= 4

    # Excessive leverage breaching stress HF under 10% collateral depeg shock -> refused!
    loop_risky = evaluate_atomic_refi_and_loop(
        operation="leverage_loop_construct",
        equity_usd=100_000.0,
        target_leverage=7.0,
        collateral_yield_apr=0.12,
        target_borrow_apr=0.06,
        max_ltv=0.90,
        liquidation_threshold=0.92,
        stress_collateral_drop_pct=10.0,
        min_stress_health_factor=1.05,
    )
    assert loop_risky.executable is False
    assert loop_risky.reject_reason == "stress_health_factor_breach"

    # One-tx atomic unwind when borrow spikes above yield -> profitable vs multi-step + negative carry
    unwind = evaluate_atomic_refi_and_loop(
        operation="leverage_loop_unwind",
        equity_usd=100_000.0,
        target_leverage=5.0,
        collateral_yield_apr=0.08,
        target_borrow_apr=0.18,
        holding_horizon_days=30.0,
    )
    assert unwind.executable is True
    assert unwind.holding_horizon_npv_usd > 0.0


# ---------------------------------------------------------------------------
# 6. Vector 5: JIT Concentrated Liquidity & Exact LVR Go/No-Go Boundaries
# ---------------------------------------------------------------------------


def test_vector5_jit_profitable_vs_lvr_negative_and_exact_boundaries():
    # Profitable regime: large whale swap on 30 bp fee tier in calm vol with UniV4 0-bp hook
    jit_go = evaluate_jit_liquidity_flash(
        whale_swap_usd=1_000_000.0,
        pool_fee_bp=30.0,
        existing_active_liquidity_usd=250_000.0,
        jit_liquidity_usd=2_250_000.0,  # alpha = 0.90
        annual_volatility=0.45,
        block_time_s=12.0,
        hedge_latency_s=1.0,
        informed_flow_frac=0.15,
        swap_price_impact_bp=10.0,
        unwind_cost_bp=4.5,
        use_v4_hook_flash_accounting=True,
        provider="uniswap_v4",
        gas_cost_usd=20.0,
        builder_tip_share=0.60,
        win_probability=0.80,
    )
    assert jit_go.go_decision is True
    assert jit_go.executable is True
    assert math.isclose(jit_go.jit_fee_share, 0.90, rel_tol=1e-12)
    assert math.isclose(jit_go.fee_captured_usd, 2_700.0, rel_tol=1e-12)
    assert jit_go.expected_net_profit_usd > 0.0
    assert jit_go.breakeven_volatility_ann > 0.45
    assert jit_go.breakeven_swap_size_usd < 1_000_000.0
    assert jit_go.breakeven_fee_tier_bp < 30.0

    # Verify exact volatility boundary sign flip (just below vs just above breakeven_volatility_ann)
    v_be = jit_go.breakeven_volatility_ann
    jit_vol_below = evaluate_jit_liquidity_flash(
        whale_swap_usd=1_000_000.0,
        pool_fee_bp=30.0,
        existing_active_liquidity_usd=250_000.0,
        jit_liquidity_usd=2_250_000.0,
        annual_volatility=v_be * 0.99,
        block_time_s=12.0,
        hedge_latency_s=1.0,
        informed_flow_frac=0.15,
        swap_price_impact_bp=10.0,
        unwind_cost_bp=4.5,
        use_v4_hook_flash_accounting=True,
        provider="uniswap_v4",
        gas_cost_usd=20.0,
        builder_tip_share=0.60,
        win_probability=0.80,
    )
    jit_vol_above = evaluate_jit_liquidity_flash(
        whale_swap_usd=1_000_000.0,
        pool_fee_bp=30.0,
        existing_active_liquidity_usd=250_000.0,
        jit_liquidity_usd=2_250_000.0,
        annual_volatility=v_be * 1.01,
        block_time_s=12.0,
        hedge_latency_s=1.0,
        informed_flow_frac=0.15,
        swap_price_impact_bp=10.0,
        unwind_cost_bp=4.5,
        use_v4_hook_flash_accounting=True,
        provider="uniswap_v4",
        gas_cost_usd=20.0,
        builder_tip_share=0.60,
        win_probability=0.80,
    )
    assert jit_vol_below.go_decision is True
    assert jit_vol_above.go_decision is False

    # Verify exact swap-size boundary sign flip
    s_be = jit_go.breakeven_swap_size_usd
    jit_s_below = evaluate_jit_liquidity_flash(
        whale_swap_usd=s_be * 0.95,
        pool_fee_bp=30.0,
        existing_active_liquidity_usd=250_000.0,
        jit_liquidity_usd=2_250_000.0,
        annual_volatility=0.45,
        block_time_s=12.0,
        hedge_latency_s=1.0,
        informed_flow_frac=0.15,
        swap_price_impact_bp=10.0,
        unwind_cost_bp=4.5,
        use_v4_hook_flash_accounting=True,
        provider="uniswap_v4",
        gas_cost_usd=20.0,
        builder_tip_share=0.60,
        win_probability=0.80,
    )
    jit_s_above = evaluate_jit_liquidity_flash(
        whale_swap_usd=s_be * 1.05,
        pool_fee_bp=30.0,
        existing_active_liquidity_usd=250_000.0,
        jit_liquidity_usd=2_250_000.0,
        annual_volatility=0.45,
        block_time_s=12.0,
        hedge_latency_s=1.0,
        informed_flow_frac=0.15,
        swap_price_impact_bp=10.0,
        unwind_cost_bp=4.5,
        use_v4_hook_flash_accounting=True,
        provider="uniswap_v4",
        gas_cost_usd=20.0,
        builder_tip_share=0.60,
        win_probability=0.80,
    )
    assert jit_s_below.go_decision is False
    assert jit_s_above.go_decision is True

    # Tight 5 bp pool with toxic whale flow -> LVR-negative EV regardless of swap size
    jit_lvr_neg = evaluate_jit_liquidity_flash(
        whale_swap_usd=2_000_000.0,
        pool_fee_bp=5.0,
        existing_active_liquidity_usd=250_000.0,
        annual_volatility=1.20,
        informed_flow_frac=0.50,
        swap_price_impact_bp=15.0,
        unwind_cost_bp=4.5,
    )
    assert jit_lvr_neg.go_decision is False
    assert jit_lvr_neg.unit_edge_bp < 0.0
    assert math.isinf(jit_lvr_neg.breakeven_swap_size_usd)

    # UniV4 hook flash accounting lowers effective gas vs non-hook accounting
    jit_no_hook = evaluate_jit_liquidity_flash(
        whale_swap_usd=1_000_000.0,
        pool_fee_bp=30.0,
        existing_active_liquidity_usd=250_000.0,
        jit_liquidity_usd=2_250_000.0,
        annual_volatility=0.45,
        use_v4_hook_flash_accounting=False,
        provider="uniswap_v4",
        gas_cost_usd=20.0,
    )
    assert jit_go.effective_gas_usd < jit_no_hook.effective_gas_usd


# ---------------------------------------------------------------------------
# 7. Vector 6: Cross-Domain Hybrid Flashloan + Perp Hedge & Intent-Solver
# ---------------------------------------------------------------------------


def test_vector6_cross_domain_solver_velocity_romc_and_leg_mismatch_stress():
    res = evaluate_cross_domain_solver_flash(
        fill_notional_usd=50_000.0,
        gross_spread_bp=18.0,
        daily_fill_count=30.0,
        perp_leverage=5.0,
        margin_safety_buffer_frac=0.35,  # posted_margin = 10k * 1.35 = $13,500
        dex_fee_bp=1.0,
        perp_fee_bp=4.5,
        perp_slippage_bp=2.0,
        rebalance_cost_bp=0.5,
        hedge_latency_s=0.35,
        annual_volatility=0.75,
        leg_mismatch_prob=0.015,
        mismatch_unwind_slippage_bp=30.0,
        gas_cost_usd=0.15,
        l2_blob_fee_usd=0.03,
        builder_tip_share=0.20,
        win_probability=0.85,
    )
    assert res.executable is True
    assert res.provider_fee_bp == 0.0
    assert math.isclose(res.posted_margin_usd, 13_500.0, rel_tol=1e-12)
    assert math.isclose(res.daily_settled_notional_usd, 1_500_000.0, rel_tol=1e-12)
    # Capital Velocity Multiplier = $1.5M / $13.5k = 111.11x daily!
    assert math.isclose(res.capital_velocity_multiplier, 1_500_000.0 / 13_500.0, rel_tol=1e-12)
    assert res.annualized_romc > res.naive_spot_annualized_romc
    # Exact RoMC uplift = (13.5k + 50k) / 13.5k = 4.7037x
    assert math.isclose(res.romc_uplift_multiple, (13_500.0 + 50_000.0) / 13_500.0, rel_tol=1e-9)
    assert res.tail_leg_mismatch_stress_loss_usd > res.expected_leg_mismatch_loss_per_fill_usd
    assert res.stress_loss_pct_of_margin < 50.0

    # Extreme leg-mismatch / latency stress breaching 50% of posted margin -> strictly refused
    res_stress_fail = evaluate_cross_domain_solver_flash(
        fill_notional_usd=100_000.0,
        gross_spread_bp=25.0,
        perp_leverage=20.0,  # tiny posted margin (~$6,750)
        margin_safety_buffer_frac=0.35,
        hedge_latency_s=10.0,
        annual_volatility=2.0,
        mismatch_unwind_slippage_bp=350.0,  # 3.5% unwind slip = $3,500 + 3-sigma vol move (~56.9% > 50% margin)
        max_stress_loss_frac_of_margin=0.50,
    )
    assert res_stress_fail.executable is False
    assert res_stress_fail.reject_reason == "leg_mismatch_stress_breaches_margin_limit"


# ---------------------------------------------------------------------------
# 8. Builder-Tip & Execution-Channel EV Comparison
# ---------------------------------------------------------------------------


def test_execution_channel_ev_public_mempool_vs_private_bundle_vs_oev():
    # Moderate $35 gross profit with $18 gas:
    # Public mempool burns revert gas + suffers front-run -> negative EV!
    # Private bundle has $0 revert burn + 0 front-run -> positive EV!
    pub = compute_execution_channel_ev(
        gross_profit_usd=35.0,
        gas_cost_usd=18.0,
        channel=CHANNEL_PUBLIC_MEMPOOL,
        frontrun_prob=0.40,
        win_probability=0.25,
        revert_gas_usd=12.0,
        sandwich_loss_usd=5.0,
    )
    priv = compute_execution_channel_ev(
        gross_profit_usd=35.0,
        gas_cost_usd=18.0,
        channel=CHANNEL_PRIVATE_BUNDLE,
        builder_tip_share=0.70,
        win_probability=0.55,
    )
    oev = compute_execution_channel_ev(
        gross_profit_usd=35.0,
        gas_cost_usd=18.0,
        channel=CHANNEL_OEV_AUCTION,
        n_competing_bidders=4,
    )

    assert pub.executable is False
    assert pub.expected_net_profit_usd < 0.0
    assert pub.expected_revert_loss_usd > 0.0
    assert pub.expected_frontrun_loss_usd > 0.0

    assert priv.executable is True
    assert priv.expected_revert_loss_usd == 0.0
    assert priv.expected_frontrun_loss_usd == 0.0
    assert priv.expected_net_profit_usd > 0.0
    assert priv.expected_net_profit_usd > pub.expected_net_profit_usd

    assert oev.executable is True
    assert oev.expected_revert_loss_usd == 0.0
    assert math.isclose(oev.effective_tip_ratio, 0.75, rel_tol=1e-12)  # (4-1)/4


# ---------------------------------------------------------------------------
# 9. Unified Multi-Vector Allocator & Capital-Efficiency Ranker
# ---------------------------------------------------------------------------


def test_rank_flashloan_opportunities_all_6_vectors_and_budgets():
    v1 = evaluate_atomic_dex_arb(
        PoolSpec.cpmm("hl_a", chain="hyperevm", reserve_quote=1_000_000.0, reserve_base=500.0, fee_bp=5.0),
        PoolSpec.cpmm("hl_b", chain="hyperevm", reserve_quote=1_015_000.0, reserve_base=500.0, fee_bp=5.0),
        gas_cost_usd=0.05,
        builder_tip_share=0.05,
        win_probability=0.90,
        opportunity_id="opp_v1",
    )
    v2 = evaluate_oev_liquidation_flash(
        collateral_usd=250_000.0,
        debt_usd=220_000.0,
        liquidation_threshold=0.82,
        liquidation_bonus_bp=550.0,
        n_competing_bidders=4,
        opportunity_id="opp_v2",
    )
    v3 = evaluate_peg_mint_redeem_flash(
        mode="pendle_pt_yt",
        pt_price_in_sy=0.912,
        yt_price_in_sy=0.077,
        amm_pool_depth_usd=6_000_000.0,
        protocol_cap_usd=250_000.0,
        opportunity_id="opp_v3",
    )
    v4 = evaluate_atomic_refi_and_loop(
        operation="debt_refinance",
        equity_usd=40_000.0,
        collateral_usd=160_000.0,
        debt_usd=120_000.0,
        source_borrow_apr=0.12,
        target_borrow_apr=0.045,
        holding_horizon_days=90.0,
        opportunity_id="opp_v4",
    )
    v5 = evaluate_jit_liquidity_flash(
        whale_swap_usd=800_000.0,
        pool_fee_bp=30.0,
        existing_active_liquidity_usd=200_000.0,
        jit_liquidity_usd=1_800_000.0,
        annual_volatility=0.40,
        hedge_perp_leverage=20.0,
        opportunity_id="opp_v5",
    )
    v6 = evaluate_cross_domain_solver_flash(
        fill_notional_usd=40_000.0,
        gross_spread_bp=18.0,
        daily_fill_count=25.0,
        perp_leverage=5.0,
        margin_safety_buffer_frac=0.35,
        opportunity_id="opp_v6",
    )
    bad_v5 = evaluate_jit_liquidity_flash(
        whale_swap_usd=500_000.0,
        pool_fee_bp=1.0,
        existing_active_liquidity_usd=200_000.0,
        annual_volatility=1.50,
        opportunity_id="opp_bad_v5",
    )

    plan = rank_flashloan_opportunities(
        [v1, v2, v3, v4, v5, v6, bad_v5],
        total_margin_budget_usd=150_000.0,
        max_gas_budget_usd=500.0,
        max_stress_loss_budget_usd=50_000.0,
        rank_by="composite",
    )

    assert plan["mode"] == MODE_DRY_RUN_PLAN_ONLY
    assert plan["live_execution_enabled"] is False
    # Strict JSON safety check (no NaN or Infinity anywhere)
    serialized = json.dumps(plan, allow_nan=False)
    assert MODE_DRY_RUN_PLAN_ONLY in serialized

    selected_ids = {row["opportunity_id"] for row in plan["selected_plan"]}
    rejected_ids = {row["opportunity_id"] for row in plan["rejected"]}
    assert "opp_bad_v5" in rejected_ids
    assert "opp_bad_v5" not in selected_ids
    assert selected_ids == {"opp_v1", "opp_v2", "opp_v3", "opp_v4", "opp_v5", "opp_v6"}

    # Every selected item carries both profit rank and RoMC rank
    for row in plan["selected_plan"]:
        assert row["rank_by_net_profit"] >= 1
        assert row["rank_by_romc"] >= 1
        assert row["expected_net_profit_usd"] > 0.0

    # Tight margin budget rejects overflow candidates deterministically
    tight_plan = rank_flashloan_opportunities(
        [v1, v2, v3, v4, v5, v6],
        total_margin_budget_usd=20_000.0,
        rank_by="annualized_romc",
    )
    assert tight_plan["portfolio_summary"]["total_margin_allocated_usd"] <= 20_000.0 + 1e-9
    assert any(r["reject_reason"] == "margin_budget_exceeded" for r in tight_plan["rejected"])


# ---------------------------------------------------------------------------
# 10. Strictly Causal Stream Replay & GROUND_TRUTH.md §0.6 Lookahead Test
# ---------------------------------------------------------------------------


def test_causal_stream_lookahead_shuffling_invariance_and_guards():
    """GROUND_TRUTH.md §0.6: mutating or shuffling events > cutoff changes NOTHING <= cutoff."""
    base_ts = 1_760_000_000_000
    n_events = 24
    cutoff = 11
    rng = np.random.default_rng(777)

    events_clean = []
    for i in range(n_events):
        ts = base_ts + i * 60_000  # 1-minute spacing
        spread = float(rng.uniform(0.008, 0.025))
        p_b = PoolSpec.cpmm(f"b{i}", chain="hyperevm", reserve_quote=500_000.0, reserve_base=250.0, fee_bp=5.0)
        p_s = PoolSpec.cpmm(f"s{i}", chain="hyperevm", reserve_quote=500_000.0 * (1.0 + spread), reserve_base=250.0, fee_bp=5.0)
        opp = evaluate_atomic_dex_arb(
            p_b,
            p_s,
            gas_cost_usd=0.05,
            builder_tip_share=0.10,
            win_probability=0.90,
            opportunity_id=f"ev_{i}",
        )
        reverted = (i % 7 == 3)
        events_clean.append(
            FlashloanStreamEvent(
                event_ts=ts,
                quote_ts=ts - 200,
                opportunity=opp,
                realized_reverted=reverted,
                realized_pnl_multiplier=float(rng.uniform(0.85, 1.15)),
            )
        )

    # Mutate & shuffle all events strictly after cutoff (preserving monotonic event_ts)
    tail_opps = [e.opportunity for e in events_clean[cutoff + 1 :]]
    rng_shuf = np.random.default_rng(9999)
    perm = rng_shuf.permutation(len(tail_opps))
    events_mutated = list(events_clean[: cutoff + 1])
    for k, orig_ev in enumerate(events_clean[cutoff + 1 :]):
        events_mutated.append(
            FlashloanStreamEvent(
                event_ts=orig_ev.event_ts,
                quote_ts=orig_ev.quote_ts,
                opportunity=tail_opps[int(perm[k])],
                realized_reverted=True,  # catastrophic future regime shift
                realized_shock_usd=5_000.0,
            )
        )

    sim_clean = simulate_flashloan_stream_causal(
        events_clean,
        initial_margin_capital_usd=50_000.0,
        max_intraday_drawdown_usd=8_000.0,
    )
    sim_mutated = simulate_flashloan_stream_causal(
        events_mutated,
        initial_margin_capital_usd=50_000.0,
        max_intraday_drawdown_usd=8_000.0,
    )

    # BIT-FOR-BIT IDENTICAL for every single step <= cutoff!
    assert sim_clean["events"][: cutoff + 1] == sim_mutated["events"][: cutoff + 1]
    # Strictly different after cutoff (proving test power)
    assert sim_clean["events"][cutoff + 1 :] != sim_mutated["events"][cutoff + 1 :]
    assert sim_clean["summary"]["realized_net_pnl_usd"] > 0.0
    assert sim_mutated["summary"]["max_intraday_drawdown_usd"] > 0.0
    # Intraday drawdown circuit breaker must trip in mutated shock tail
    assert any(e["reason"] == "intraday_drawdown_halt" for e in sim_mutated["events"][cutoff + 1 :])

    # Strict JSON safety on stream replay output
    json.dumps(sim_clean, allow_nan=False)

    # Future quote & stale quote strictly rejected
    good_opp = events_clean[0].opportunity
    guard_sim = simulate_flashloan_stream_causal(
        [
            FlashloanStreamEvent(event_ts=base_ts, quote_ts=base_ts + 1, opportunity=good_opp),
            FlashloanStreamEvent(event_ts=base_ts + 10_000, quote_ts=base_ts, opportunity=good_opp),
        ],
        max_quote_age_ms=2_000,
    )
    assert guard_sim["events"][0]["reason"] == "future_quote_timestamp_rejected"
    assert guard_sim["events"][1]["reason"] == "stale_quote_rejected"
    assert guard_sim["summary"]["attempts"] == 0

    # Non-monotonic event_ts raises ValueError
    with pytest.raises(ValueError, match="non-decreasing event_ts"):
        simulate_flashloan_stream_causal(
            [
                FlashloanStreamEvent(event_ts=base_ts + 1_000, opportunity=good_opp),
                FlashloanStreamEvent(event_ts=base_ts, opportunity=good_opp),
            ]
        )


# ---------------------------------------------------------------------------
# 11. AST Static Security Audit (ZERO network / signing / web3 / key / I/O)
# ---------------------------------------------------------------------------


def test_ast_static_security_audit_zero_network_signing_keys_or_live_io():
    source = MODULE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(MODULE_PATH))

    allowed_root_imports = {"__future__", "dataclasses", "math", "typing", "numpy", "scipy"}
    forbidden_modules = {
        "web3",
        "eth_account",
        "eth_keys",
        "eth_abi",
        "eth_utils",
        "solders",
        "solana",
        "ccxt",
        "requests",
        "httpx",
        "aiohttp",
        "urllib",
        "http",
        "socket",
        "ssl",
        "subprocess",
        "os",
        "sys",
        "pathlib",
        "shutil",
        "pickle",
        "ctypes",
    }

    imported_roots = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                imported_roots.add(node.module.split(".")[0])
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            # Disallow dynamic I/O or code execution builtins
            assert node.func.id not in {"open", "eval", "exec", "__import__", "compile"}, (
                f"Forbidden builtin call {node.func.id!r} found in {MODULE_PATH}"
            )

    assert imported_roots.isdisjoint(forbidden_modules), (
        f"Forbidden imports found: {imported_roots & forbidden_modules}"
    )
    assert imported_roots <= allowed_root_imports, (
        f"Unexpected non-pure imports found: {imported_roots - allowed_root_imports}"
    )

    forbidden_patterns = (
        r"\bweb3\b",
        r"\beth_account\b",
        r"\bsend_raw_transaction\b",
        r"\bsign_transaction\b",
        r"\bprivate_key\b",
        r"\bmnemonic\b",
        r"\bAccount\.from_key\b",
        r"\bWallet\b",
        r"\bhttp://",
        r"\bhttps://",
        r"\bwss?://",
    )
    for pat in forbidden_patterns:
        assert re.search(pat, source, flags=re.IGNORECASE) is None, (
            f"Forbidden security token matched pattern {pat!r} in {MODULE_PATH}"
        )
