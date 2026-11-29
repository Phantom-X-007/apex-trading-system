"""Offline verification suite for apex/strategies/solana_atomic_arb.py.

Covers:
1. CPMM & CLMM active-band swap invariants, limiting equivalence, and band-cap clamping.
2. Multi-hop route composition, cycle validation, and token-continuity enforcement.
3. Jito atomic bundle zero-revert-burn superiority over public priority-fee tx under contention.
4. Deterministic borrow-size optimizer optimality vs. exact closed-form CPMM solution and CLMM kinks.
5. Cross-venue Solana-DEX vs. Hyperliquid-Perp L2 walk (no mid fills!), min notional, & delay-drift monotonicity.
6. Strict chronological causality, staleness guards, and lookahead perturbation invariance.
7. AST + regex static safety audit (stdlib + numpy only; zero keypair/signing/RPC/network code).
"""
from __future__ import annotations

import ast
import math
from pathlib import Path
import re

import numpy as np
import pytest

from apex.strategies.solana_atomic_arb import (
    L2Book,
    SolanaPool,
    SolanaStreamEvent,
    delay_drift_penalty_bp,
    evaluate_jito_atomic_arb,
    evaluate_solana_hl_basis,
    jito_land_probability,
    optimize_jito_bundle_size,
    scan_solana_stream,
    simulate_hop,
    simulate_route,
)

MODULE_PATH = Path(__file__).resolve().parents[1] / "apex" / "strategies" / "solana_atomic_arb.py"


# ---------------------------------------------------------------------------
# 1. CPMM & CLMM Active-Band Swap Invariants
# ---------------------------------------------------------------------------


def test_cpmm_constant_product_and_monotonic_impact() -> None:
    pool = SolanaPool(
        pool_id="ray_sol_usdc",
        venue="raydium",
        token0="USDC",
        token1="SOL",
        pool_type="cpmm",
        fee_bp=25.0,
        reserve0=1_000_000.0,
        reserve1=10_000.0,
    )
    k0 = pool.reserve0 * pool.reserve1

    prev_out = 0.0
    prev_impact = -1.0
    for amt in (1.0, 100.0, 10_000.0, 100_000.0):
        h = simulate_hop(pool, amt, zero_for_one=True)
        assert not h.exhausted_band
        assert h.amount_out > prev_out
        assert h.price_impact_bp > prev_impact
        # Exact constant-product invariant on effective post-fee input
        amt_eff = amt * (1.0 - 25.0 / 10_000.0)
        k_after = (pool.reserve0 + amt_eff) * (pool.reserve1 - h.amount_out)
        assert math.isclose(k_after, k0, rel_tol=1e-12)
        prev_out = h.amount_out
        prev_impact = h.price_impact_bp

    # Tiny trade approaches zero curve impact and marginal spot * (1 - fee)
    tiny = simulate_hop(pool, 1e-4, zero_for_one=True)
    assert tiny.price_impact_bp < 1e-5
    assert math.isclose(tiny.effective_px, pool.spot_price_0_to_1 * (1.0 - pool.fee_rate), rel_tol=1e-7)

    # Reverse direction (SOL -> USDC)
    rev = simulate_hop(pool, 50.0, zero_for_one=False)
    assert rev.token_in == "SOL" and rev.token_out == "USDC"
    expected_out = (1_000_000.0 * 50.0 * (1.0 - 0.0025)) / (10_000.0 + 50.0 * (1.0 - 0.0025))
    assert math.isclose(rev.amount_out, expected_out, rel_tol=1e-12)


def test_clmm_active_band_exact_math_and_wide_band_cpmm_equivalence() -> None:
    # Wide CLMM band must match CPMM with virtual reserves (L/s, L*s) to machine precision
    L = 50_000.0
    price = 100.0  # token1 / token0 (USDC per SOL)
    s = math.sqrt(price)
    clmm_wide = SolanaPool.from_clmm_prices(
        pool_id="orca_wide",
        venue="orca",
        token0="SOL",
        token1="USDC",
        price=price,
        price_lower=1e-6,
        price_upper=1e12,
        liquidity=L,
        fee_bp=5.0,
    )
    cpmm_equiv = SolanaPool(
        pool_id="cpmm_equiv",
        venue="raydium",
        token0="SOL",
        token1="USDC",
        pool_type="cpmm",
        fee_bp=5.0,
        reserve0=L / s,
        reserve1=L * s,
    )
    for zfo, amt in ((True, 25.0), (False, 2_500.0)):
        hc = simulate_hop(clmm_wide, amt, zero_for_one=zfo)
        hm = simulate_hop(cpmm_equiv, amt, zero_for_one=zfo)
        assert not hc.exhausted_band
        assert math.isclose(hc.amount_out, hm.amount_out, rel_tol=1e-12)
        assert math.isclose(hc.effective_px, hm.effective_px, rel_tol=1e-12)
        assert math.isclose(hc.price_impact_bp, hm.price_impact_bp, rel_tol=1e-12)


def test_clmm_band_exhaustion_clamping_both_directions() -> None:
    # Tight active band [98, 102] around spot 100 USDC/SOL
    pool = SolanaPool.from_clmm_prices(
        pool_id="orca_tight",
        venue="orca",
        token0="SOL",
        token1="USDC",
        price=100.0,
        price_lower=98.0,
        price_upper=102.0,
        liquidity=20_000.0,
        fee_bp=4.0,
    )
    x_real, y_real = pool.real_reserves
    s = pool.sqrt_price
    sa = pool.sqrt_price_lower
    sb = pool.sqrt_price_upper
    f = pool.fee_rate

    # zero_for_one=True (sell SOL for USDC, capped by y_real)
    max_sol_in = pool.liquidity * (1.0 / sa - 1.0 / s) / (1.0 - f)
    inside = simulate_hop(pool, 0.99 * max_sol_in, zero_for_one=True)
    capped_1 = simulate_hop(pool, 1.05 * max_sol_in, zero_for_one=True)
    capped_2 = simulate_hop(pool, 5.00 * max_sol_in, zero_for_one=True)

    assert not inside.exhausted_band
    assert inside.amount_out < y_real
    assert capped_1.exhausted_band and capped_2.exhausted_band
    assert math.isclose(capped_1.amount_out, y_real, rel_tol=1e-12)
    assert math.isclose(capped_2.amount_out, y_real, rel_tol=1e-12)
    assert capped_1.amount_in_unfilled > 0.0
    assert capped_2.price_impact_bp > capped_1.price_impact_bp > inside.price_impact_bp

    # zero_for_one=False (sell USDC for SOL, capped by x_real)
    max_usdc_in = pool.liquidity * (sb - s) / (1.0 - f)
    inside_r = simulate_hop(pool, 0.99 * max_usdc_in, zero_for_one=False)
    capped_r = simulate_hop(pool, 2.00 * max_usdc_in, zero_for_one=False)
    assert not inside_r.exhausted_band
    assert inside_r.amount_out < x_real
    assert capped_r.exhausted_band
    assert math.isclose(capped_r.amount_out, x_real, rel_tol=1e-12)
    assert capped_r.price_impact_bp > inside_r.price_impact_bp

    # Boundary-pinned pool (spot == lower) produces zero output and exhausted_band=True cleanly
    pinned = SolanaPool.from_clmm_prices(
        pool_id="orca_pinned",
        venue="orca",
        token0="SOL",
        token1="USDC",
        price=98.0,
        price_lower=98.0,
        price_upper=102.0,
        liquidity=20_000.0,
        fee_bp=4.0,
    )
    res_pin = simulate_hop(pinned, 10.0, zero_for_one=True)
    assert res_pin.exhausted_band
    assert res_pin.amount_out == 0.0
    assert res_pin.price_impact_bp == 10_000.0


def test_multihop_route_continuity_and_three_hop_cycle() -> None:
    p1 = SolanaPool("p1", "raydium", "USDC", "SOL", "cpmm", 5.0, 1_000_000.0, 10_000.0)   # 100 USDC/SOL
    p2 = SolanaPool("p2", "orca", "SOL", "JUP", "cpmm", 5.0, 10_000.0, 1_050_000.0)      # 105 JUP/SOL
    p3 = SolanaPool("p3", "meteora", "JUP", "USDC", "cpmm", 5.0, 1_000_000.0, 1_000_000.0)  # 1.00 USDC/JUP

    route = simulate_route([p1, p2, p3], 5_000.0, start_token="USDC")
    assert route.is_cycle
    assert route.token_in == "USDC" and route.token_out == "USDC"
    assert len(route.hops) == 3
    assert route.amount_out > 5_000.0  # ~5% gross triangle dislocation beats 15 bp fees + impact
    assert route.price_impact_bp > 0.0
    assert not route.exhausted_band

    # Disconnected route must raise ValueError
    p_bad = SolanaPool("p_bad", "orca", "BONK", "WIF", "cpmm", 5.0, 1e6, 1e6)
    with pytest.raises(ValueError, match="disconnected"):
        simulate_route([p1, p_bad], 1_000.0)


# ---------------------------------------------------------------------------
# 2. Jito Atomic Bundle vs. Public Priority-Fee Economics
# ---------------------------------------------------------------------------


def _two_pool_arb_pair(spread_pct: float = 0.015) -> list[SolanaPool]:
    # Pool A sells SOL cheap (100 USDC/SOL); Pool B buys SOL rich (100 * (1 + spread_pct))
    pool_a = SolanaPool(
        pool_id="ray_cheap",
        venue="raydium",
        token0="USDC",
        token1="SOL",
        pool_type="cpmm",
        fee_bp=5.0,
        reserve0=1_000_000.0,
        reserve1=10_000.0,
    )
    pool_b = SolanaPool(
        pool_id="orca_rich",
        venue="orca",
        token0="USDC",
        token1="SOL",
        pool_type="cpmm",
        fee_bp=5.0,
        reserve0=1_000_000.0 * (1.0 + spread_pct),
        reserve1=10_000.0,
    )
    return [pool_a, pool_b]


def test_jito_zero_revert_burn_superiority_under_high_contention() -> None:
    route = _two_pool_arb_pair(spread_pct=0.015)
    borrow_usd = 5_000.0

    # High-contention slot: 70% tip share, 65% revert probability on public mempool
    jito = evaluate_jito_atomic_arb(
        route,
        borrow_usd=borrow_usd,
        flash_fee_bp=0.0,  # Kamino / Marginfi zero-fee flash liquidity
        jito_tip_frac=0.70,
        base_fee_usd=0.01,
        p_land=0.50,
        mode="jito_bundle",
        revert_prob=0.65,
    )
    pub = evaluate_jito_atomic_arb(
        route,
        borrow_usd=borrow_usd,
        flash_fee_bp=0.0,
        jito_tip_frac=0.70,
        base_fee_usd=0.01,
        p_land=0.50,
        mode="public_tx",
        revert_prob=0.65,
    )

    assert jito.accepted
    assert jito.expected_revert_loss_usd == 0.0
    assert jito.expected_profit_usd > 0.0
    # Exact formula check: P_land * (gross - flash_fee - base_fee - tip)
    expected_jito = jito.p_land * (
        jito.gross_profit_usd - jito.flash_fee_usd - jito.base_fee_usd - jito.tip_or_priority_fee_usd
    )
    assert math.isclose(jito.expected_profit_usd, expected_jito, rel_tol=1e-12)

    # Under high contention, public priority-fee tx suffers revert burn and turns negative EV
    assert pub.expected_revert_loss_usd > 0.0
    assert pub.expected_profit_usd < 0.0
    assert not pub.accepted
    assert pub.reject_reason == "negative_expected_value"
    assert jito.expected_profit_usd > pub.expected_profit_usd

    # Exact identity: E[jito] - E[pub] == P_land * revert_prob * (surplus + base_fee)
    diff_expected = 0.50 * 0.65 * (jito.surplus_pre_tip_usd + jito.base_fee_usd)
    assert math.isclose(jito.expected_profit_usd - pub.expected_profit_usd, diff_expected, rel_tol=1e-12)

    # Zero contention (revert_prob == 0) collapses public tx to Jito bundle exactly
    pub_no_revert = evaluate_jito_atomic_arb(
        route, borrow_usd, 0.0, 0.70, 0.01, 0.50, mode="public_tx", revert_prob=0.0
    )
    assert math.isclose(pub_no_revert.expected_profit_usd, jito.expected_profit_usd, rel_tol=1e-12)


def test_jito_rejects_non_positive_surplus_and_supports_callable_p_land() -> None:
    # Identical pools: fees make surplus strictly negative -> rejected with 0 tip
    flat_a = SolanaPool("a", "raydium", "USDC", "SOL", "cpmm", 25.0, 1_000_000.0, 10_000.0)
    flat_b = SolanaPool("b", "orca", "USDC", "SOL", "cpmm", 25.0, 1_000_000.0, 10_000.0)
    res_flat = evaluate_jito_atomic_arb([flat_a, flat_b], 1_000.0, 0.0, 0.5, 0.01, 0.5)
    assert not res_flat.accepted
    assert res_flat.reject_reason == "non_positive_surplus"
    assert res_flat.expected_profit_usd == 0.0
    assert res_flat.tip_or_priority_fee_usd == 0.0

    # Callable P_land(tip_share) has interior optimal tip share
    route = _two_pool_arb_pair(spread_pct=0.015)
    ev_low = evaluate_jito_atomic_arb(route, 5_000.0, 0.0, 0.05, 0.01, jito_land_probability).expected_profit_usd
    ev_mid = evaluate_jito_atomic_arb(route, 5_000.0, 0.0, 0.50, 0.01, jito_land_probability).expected_profit_usd
    ev_hi = evaluate_jito_atomic_arb(route, 5_000.0, 0.0, 0.99, 0.01, jito_land_probability).expected_profit_usd
    assert ev_mid > ev_low and ev_mid > ev_hi


# ---------------------------------------------------------------------------
# 3. Deterministic Borrow-Size Optimizer Optimality Check
# ---------------------------------------------------------------------------


def test_optimizer_matches_exact_analytical_cpmm_optimum() -> None:
    pool_a, pool_b = _two_pool_arb_pair(spread_pct=0.02)
    flash_fee_bp = 1.0
    f_a = pool_a.fee_rate
    f_b = pool_b.fee_rate
    f_fl = flash_fee_bp / 10_000.0

    # Exact closed-form optimum for 2-hop CPMM cycle (USDC -> SOL on A, SOL -> USDC on B):
    # z(B) = (a * B) / (c * B + d)
    a = (1.0 - f_a) * (1.0 - f_b) * pool_a.reserve1 * pool_b.reserve0
    c = (1.0 - f_a) * (pool_b.reserve1 + (1.0 - f_b) * pool_a.reserve1)
    d = pool_a.reserve0 * pool_b.reserve1
    b_analytic = (math.sqrt(a * d / (1.0 + f_fl)) - d) / c

    opt = optimize_jito_bundle_size(
        [pool_a, pool_b],
        min_borrow_usd=10.0,
        max_borrow_usd=500_000.0,
        flash_fee_bp=flash_fee_bp,
        jito_tip_frac=0.50,
        base_fee_usd=0.01,
        p_land=0.60,
        mode="jito_bundle",
    )

    assert opt.accepted
    assert math.isclose(opt.optimal_borrow_usd, b_analytic, rel_tol=1e-5)

    # Must strictly beat nearby perturbations on both sides
    ev_star = opt.expected_profit_usd
    for factor in (0.5, 0.95, 1.05, 1.5):
        ev_other = evaluate_jito_atomic_arb(
            [pool_a, pool_b],
            opt.optimal_borrow_usd * factor,
            flash_fee_bp=flash_fee_bp,
            jito_tip_frac=0.50,
            base_fee_usd=0.01,
            p_land=0.60,
        ).expected_profit_usd
        assert ev_star >= ev_other + 1e-6

    # Determinism check: identical call produces bit-for-bit identical result
    opt2 = optimize_jito_bundle_size(
        [pool_a, pool_b],
        min_borrow_usd=10.0,
        max_borrow_usd=500_000.0,
        flash_fee_bp=flash_fee_bp,
        jito_tip_frac=0.50,
        base_fee_usd=0.01,
        p_land=0.60,
        mode="jito_bundle",
    )
    assert opt == opt2


def test_optimizer_handles_clmm_band_cap_kink_without_overshoot() -> None:
    # Tight CLMM pool selling cheap SOL (100 USDC/SOL, band [99.5, 100.5]) + deep rich CPMM (103 USDC/SOL)
    clmm_cheap = SolanaPool.from_clmm_prices(
        pool_id="orca_clmm_cheap",
        venue="orca",
        token0="SOL",
        token1="USDC",
        price=100.0,
        price_lower=99.5,
        price_upper=100.5,
        liquidity=40_000.0,
        fee_bp=4.0,
    )
    cpmm_rich = SolanaPool(
        pool_id="ray_cpmm_rich",
        venue="raydium",
        token0="SOL",
        token1="USDC",
        pool_type="cpmm",
        fee_bp=5.0,
        reserve0=50_000.0,
        reserve1=5_150_000.0,  # 103 USDC/SOL
    )
    # Max USDC input before clmm_cheap hits upper price bound (selling USDC for SOL, zero_for_one=False)
    cap_usdc = clmm_cheap.liquidity * (clmm_cheap.sqrt_price_upper - clmm_cheap.sqrt_price) / (
        1.0 - clmm_cheap.fee_rate
    )

    opt = optimize_jito_bundle_size(
        [clmm_cheap, cpmm_rich],
        min_borrow_usd=10.0,
        max_borrow_usd=50_000.0,
        start_token="USDC",
        flash_fee_bp=0.0,
        jito_tip_frac=0.50,
        base_fee_usd=0.01,
        p_land=0.50,
    )
    assert opt.accepted
    # Because spread is 300 bp >> band width (50 bp), optimum sits right at the CLMM cap kink
    assert math.isclose(opt.optimal_borrow_usd, cap_usdc, rel_tol=1e-4)
    ev_over = evaluate_jito_atomic_arb(
        [clmm_cheap, cpmm_rich],
        cap_usdc * 1.25,
        start_token="USDC",
        flash_fee_bp=0.0,
        jito_tip_frac=0.50,
        base_fee_usd=0.01,
        p_land=0.50,
    )
    assert ev_over.exhausted_band
    assert opt.expected_profit_usd > ev_over.expected_profit_usd

    # Second-hop CLMM cap kink (hop 0 is deep CPMM, hop 1 is tight CLMM)
    cpmm_cheap = SolanaPool(
        pool_id="ray_cpmm_cheap",
        venue="raydium",
        token0="SOL",
        token1="USDC",
        pool_type="cpmm",
        fee_bp=5.0,
        reserve0=50_000.0,
        reserve1=5_000_000.0,  # 100 USDC/SOL
    )
    clmm_rich_hop1 = SolanaPool.from_clmm_prices(
        pool_id="orca_clmm_rich",
        venue="orca",
        token0="SOL",
        token1="USDC",
        price=103.0,
        price_lower=102.5,
        price_upper=103.5,
        liquidity=30_000.0,
        fee_bp=4.0,
    )
    opt_hop1 = optimize_jito_bundle_size(
        [cpmm_cheap, clmm_rich_hop1],
        min_borrow_usd=10.0,
        max_borrow_usd=50_000.0,
        start_token="USDC",
        flash_fee_bp=0.0,
        jito_tip_frac=0.50,
        base_fee_usd=0.01,
        p_land=0.50,
    )
    assert opt_hop1.accepted
    for mult in (0.75, 0.95, 1.05, 1.25):
        ev_chk = evaluate_jito_atomic_arb(
            [cpmm_cheap, clmm_rich_hop1],
            opt_hop1.optimal_borrow_usd * mult,
            start_token="USDC",
            flash_fee_bp=0.0,
            jito_tip_frac=0.50,
            base_fee_usd=0.01,
            p_land=0.50,
        ).expected_profit_usd
        assert opt_hop1.expected_profit_usd >= ev_chk - 1e-6


# ---------------------------------------------------------------------------
# 4. Cross-Venue Solana DEX vs. Hyperliquid Perp L2 Walk & Delay-Drift Monotonicity
# ---------------------------------------------------------------------------


def test_solana_hl_basis_l2_walk_forbids_mid_fills_and_enforces_depth() -> None:
    # Wide HL spread: bid 99.80, ask 100.60 -> mid = 100.20 (+20 bp over sol_dex_px=100.0)
    # A naive mid-fill model would claim +20 bp; L2 walk MUST reject.
    wide_book = L2Book(bids=((99.80, 500.0),), asks=((100.60, 500.0),))
    res_wide = evaluate_solana_hl_basis(
        coin="SOL",
        sol_dex_px=100.0,
        sol_impact_bp=0.0,
        hl_perp_l2=wide_book,
        size_usd=1_000.0,
        hl_fee_bp=0.0,
        sol_fee_bp=0.0,
        transfer_delay_s=0.0,
    )
    assert res_wide.raw_mid_basis_bp > 15.0
    assert res_wide.gross_edge_bp < 0.0
    assert not res_wide.accepted

    # Crossed HL book must be rejected cleanly
    crossed = {"bids": [{"px": "101.0", "sz": "10"}], "asks": [{"px": "100.5", "sz": "10"}]}
    res_crossed = evaluate_solana_hl_basis("SOL", 100.0, 2.0, crossed, size_usd=500.0)
    assert not res_crossed.executable and res_crossed.reject_reason == "crossed_hl_book"

    # Multi-level HL book: larger size walks deeper into worse levels (strictly worse VWAP than best touch)
    deep_book = {
        "bids": [(101.00, 50.0), (100.80, 50.0), (100.50, 200.0)],
        "asks": [(101.10, 50.0), (101.30, 50.0), (101.60, 200.0)],
    }
    small = evaluate_solana_hl_basis("SOL", 100.0, 2.0, deep_book, size_usd=2_000.0)
    large = evaluate_solana_hl_basis("SOL", 100.0, 2.0, deep_book, size_usd=15_000.0)
    assert small.accepted and large.accepted
    assert small.direction == "buy_sol_sell_hl" and large.direction == "buy_sol_sell_hl"
    assert small.hl_levels_consumed == 1
    assert large.hl_levels_consumed == 3
    assert large.hl_vwap_px < small.hl_vwap_px < small.hl_mid_px
    assert large.hl_depth_impact_bp > small.hl_depth_impact_bp >= 0.0
    assert large.net_edge_bp < small.net_edge_bp

    # Reverse direction (Solana DEX rich vs. HL perp asks)
    rev = evaluate_solana_hl_basis("SOL", 102.5, 3.0, deep_book, size_usd=8_000.0)
    assert rev.accepted
    assert rev.direction == "sell_sol_buy_hl"
    assert rev.hl_vwap_px > rev.hl_best_px > rev.hl_mid_px
    assert rev.hl_levels_consumed == 2

    # Insufficient HL depth -> rejected
    too_big = evaluate_solana_hl_basis("SOL", 100.0, 2.0, deep_book, size_usd=500_000.0)
    assert not too_big.executable and not too_big.accepted
    assert too_big.reject_reason == "insufficient_hl_depth"

    # Below HL $10 min notional -> rejected
    dust = evaluate_solana_hl_basis("SOL", 100.0, 2.0, deep_book, size_usd=5.0)
    assert not dust.executable and not dust.accepted
    assert dust.reject_reason == "below_hl_min_order"


def test_solana_hl_basis_delay_drift_monotonicity() -> None:
    book = L2Book(bids=((101.00, 500.0),), asks=((101.10, 500.0),))
    delays = (0.0, 5.0, 30.0, 120.0, 600.0)
    penalties = [delay_drift_penalty_bp(d, ann_vol=0.80, z_adverse=1.0) for d in delays]
    assert penalties[0] == 0.0
    assert all(penalties[i] < penalties[i + 1] for i in range(len(penalties) - 1))

    # Monotonic decrease in net edge with delay, vol, and z_adverse
    edges_delay = [
        evaluate_solana_hl_basis("SOL", 100.0, 2.0, book, 5_000.0, transfer_delay_s=d).net_edge_bp
        for d in delays
    ]
    assert all(edges_delay[i] > edges_delay[i + 1] for i in range(len(edges_delay) - 1))

    edges_vol = [
        evaluate_solana_hl_basis("SOL", 100.0, 2.0, book, 5_000.0, ann_vol=v).net_edge_bp
        for v in (0.20, 0.50, 0.80, 1.50)
    ]
    assert all(edges_vol[i] > edges_vol[i + 1] for i in range(len(edges_vol) - 1))

    edges_z = [
        evaluate_solana_hl_basis("SOL", 100.0, 2.0, book, 5_000.0, z_adverse=z).net_edge_bp
        for z in (0.5, 1.0, 2.0, 3.0)
    ]
    assert all(edges_z[i] > edges_z[i + 1] for i in range(len(edges_z) - 1))


# ---------------------------------------------------------------------------
# 5. Chronological Causality, Staleness Guard, and Lookahead Perturbation Invariance
# ---------------------------------------------------------------------------


def _build_mixed_stream() -> list[SolanaStreamEvent]:
    p_a1 = SolanaPool("ray_a", "raydium", "USDC", "SOL", "cpmm", 5.0, 1_000_000.0, 10_000.0)
    p_b1 = SolanaPool("orca_b", "orca", "USDC", "SOL", "cpmm", 5.0, 1_015_000.0, 10_000.0)
    p_a2 = SolanaPool("ray_a", "raydium", "USDC", "SOL", "cpmm", 5.0, 1_014_000.0, 10_000.0)
    p_b2 = SolanaPool("orca_b", "orca", "USDC", "SOL", "cpmm", 5.0, 1_040_000.0, 10_000.0)
    hl_1 = L2Book(bids=((101.20, 300.0),), asks=((101.30, 300.0),))
    hl_2 = L2Book(bids=((103.00, 300.0),), asks=((103.10, 300.0),))

    return [
        SolanaStreamEvent(recv_ms=1_000, event_ms=950, kind="pool_update", slot=100, pool=p_a1),
        SolanaStreamEvent(recv_ms=1_200, event_ms=1_150, kind="pool_update", slot=101, pool=p_b1),
        SolanaStreamEvent(recv_ms=1_300, event_ms=1_260, kind="hl_l2", coin="SOL", hl_l2=hl_1),
        SolanaStreamEvent(recv_ms=1_400, event_ms=1_350, kind="sol_spot", slot=101, coin="SOL", sol_dex_px=100.0, sol_impact_bp=2.0),
        # Cutoff at idx == 3 (recv_ms == 1400); events below are strictly in the future
        SolanaStreamEvent(recv_ms=1_800, event_ms=1_750, kind="pool_update", slot=102, pool=p_a2),
        SolanaStreamEvent(recv_ms=2_000, event_ms=1_960, kind="pool_update", slot=103, pool=p_b2),
        SolanaStreamEvent(recv_ms=2_100, event_ms=2_050, kind="hl_l2", coin="SOL", hl_l2=hl_2),
        SolanaStreamEvent(recv_ms=2_200, event_ms=2_150, kind="sol_spot", slot=103, coin="SOL", sol_dex_px=100.5, sol_impact_bp=2.0),
    ]


def test_stream_lookahead_perturbation_invariance() -> None:
    base_events = _build_mixed_stream()
    cutoff_idx = 3

    base_scan = scan_solana_stream(base_events, max_age_ms=2_000, basis_size_usd=5_000.0)
    prefix_base = [d for d in base_scan.decisions if d.event_idx <= cutoff_idx]
    assert len(prefix_base) > 0
    assert any(d.accepted for d in prefix_base)

    # Perturb every event strictly after cutoff_idx violently (reserves, books, prices, extra events)
    rng = np.random.default_rng(20261122)
    mutated = list(base_events[: cutoff_idx + 1])
    for k, ev in enumerate(base_events[cutoff_idx + 1 :], start=cutoff_idx + 1):
        scale = float(rng.uniform(0.3, 4.0))
        if ev.kind == "pool_update" and ev.pool is not None:
            p = SolanaPool(
                ev.pool.pool_id,
                ev.pool.venue,
                ev.pool.token0,
                ev.pool.token1,
                "cpmm",
                ev.pool.fee_bp,
                ev.pool.reserve0 * scale,
                ev.pool.reserve1 / scale,
            )
            mutated.append(SolanaStreamEvent(ev.recv_ms + 50, ev.event_ms + 50, "pool_update", slot=(ev.slot or 0) + 5, pool=p))
        elif ev.kind == "hl_l2":
            mutated.append(
                SolanaStreamEvent(
                    ev.recv_ms + 50,
                    ev.event_ms + 50,
                    "hl_l2",
                    coin=ev.coin,
                    hl_l2=L2Book(bids=((100.0 * scale, 50.0),), asks=((100.0 * scale + 5.0, 50.0),)),
                )
            )
        else:
            mutated.append(
                SolanaStreamEvent(
                    ev.recv_ms + 50,
                    ev.event_ms + 50,
                    "sol_spot",
                    slot=ev.slot,
                    coin=ev.coin,
                    sol_dex_px=50.0 * scale,
                    sol_impact_bp=15.0,
                )
            )

    # Test 1: mutated future
    mut_scan = scan_solana_stream(mutated, max_age_ms=2_000, basis_size_usd=5_000.0)
    prefix_mut = [d for d in mut_scan.decisions if d.event_idx <= cutoff_idx]
    assert prefix_mut == prefix_base

    # Test 2: truncated future (stream ends right at cutoff_idx) via single-pass generator
    trunc_scan = scan_solana_stream(iter(base_events[: cutoff_idx + 1]), max_age_ms=2_000, basis_size_usd=5_000.0)
    assert list(trunc_scan.decisions) == prefix_base


def test_stream_chronological_guard_and_staleness_rejection() -> None:
    p_a = SolanaPool("ray_a", "raydium", "USDC", "SOL", "cpmm", 5.0, 1_000_000.0, 10_000.0)
    p_b = SolanaPool("orca_b", "orca", "USDC", "SOL", "cpmm", 5.0, 1_020_000.0, 10_000.0)

    # Non-chronological recv_ms raises in strict mode
    with pytest.raises(ValueError, match="non-chronological"):
        scan_solana_stream(
            [
                SolanaStreamEvent(recv_ms=2_000, event_ms=1_950, kind="pool_update", pool=p_a),
                SolanaStreamEvent(recv_ms=1_500, event_ms=1_450, kind="pool_update", pool=p_b),
            ],
            strict_order=True,
        )

    # Pool A goes stale before Pool B arrives -> stale_pool rejection
    stale_scan = scan_solana_stream(
        [
            SolanaStreamEvent(recv_ms=1_000, event_ms=950, kind="pool_update", slot=100, pool=p_a),
            SolanaStreamEvent(recv_ms=5_000, event_ms=4_950, kind="pool_update", slot=110, pool=p_b),
        ],
        max_age_ms=1_500,
    )
    assert stale_scan.stale_rejections == 2  # both auto-discovered directions rejected as stale
    assert len(stale_scan.accepted_decisions) == 0
    assert all(d.reject_reason == "stale_pool" for d in stale_scan.decisions)

    # Slot-lag guard rejects pools separated by too many slots even with close recv_ms
    slot_lag_scan = scan_solana_stream(
        [
            SolanaStreamEvent(recv_ms=1_000, event_ms=990, kind="pool_update", slot=100, pool=p_a),
            SolanaStreamEvent(recv_ms=1_100, event_ms=1_090, kind="pool_update", slot=106, pool=p_b),
        ],
        max_age_ms=2_000,
        max_slot_lag=2,
    )
    assert slot_lag_scan.stale_rejections == 2
    assert len(slot_lag_scan.accepted_decisions) == 0

    # Explicit 3-hop triangle route executes cleanly when all 3 pools are fresh
    p1 = SolanaPool("t1", "raydium", "USDC", "SOL", "cpmm", 5.0, 1_000_000.0, 10_000.0)
    p2 = SolanaPool("t2", "orca", "SOL", "JUP", "cpmm", 5.0, 10_000.0, 1_050_000.0)
    p3 = SolanaPool("t3", "meteora", "JUP", "USDC", "cpmm", 5.0, 1_000_000.0, 1_000_000.0)
    tri_scan = scan_solana_stream(
        [
            SolanaStreamEvent(recv_ms=1_000, event_ms=980, kind="pool_update", slot=50, pool=p1),
            SolanaStreamEvent(recv_ms=1_100, event_ms=1_080, kind="pool_update", slot=50, pool=p2),
            SolanaStreamEvent(recv_ms=1_200, event_ms=1_180, kind="pool_update", slot=51, pool=p3),
        ],
        routes=[("t1", "t2", "t3")],
        max_age_ms=2_000,
        max_slot_lag=2,
    )
    assert len(tri_scan.accepted_decisions) == 1
    assert tri_scan.accepted_decisions[0].target_id == "t1->t2->t3"
    assert tri_scan.total_expected_profit_usd > 0.0

    # Delayed arrival latency (recv_ms - event_ms > max_age_ms) on cross-venue quote -> stale_quote
    hl_book = L2Book(bids=((102.0, 500.0),), asks=((102.1, 500.0),))
    stale_quote_scan = scan_solana_stream(
        [
            SolanaStreamEvent(recv_ms=10_000, event_ms=9_900, kind="hl_l2", coin="SOL", hl_l2=hl_book),
            SolanaStreamEvent(recv_ms=10_100, event_ms=6_000, kind="sol_spot", coin="SOL", sol_dex_px=100.0),
        ],
        max_age_ms=2_000,
    )
    assert stale_quote_scan.stale_rejections == 1
    assert len(stale_quote_scan.accepted_decisions) == 0
    assert stale_quote_scan.decisions[0].reject_reason == "stale_quote"

    # Out-of-order older event_ms must NOT overwrite newer snapshot for the same pool
    p_b_old_crazy = SolanaPool("orca_b", "orca", "USDC", "SOL", "cpmm", 5.0, 2_000_000.0, 10_000.0)
    p_b_fair = SolanaPool("orca_b", "orca", "USDC", "SOL", "cpmm", 5.0, 1_000_000.0, 10_000.0)
    no_regress = scan_solana_stream(
        [
            SolanaStreamEvent(recv_ms=1_000, event_ms=950, kind="pool_update", pool=p_a),
            SolanaStreamEvent(recv_ms=1_100, event_ms=1_050, kind="pool_update", pool=p_b_fair),
            SolanaStreamEvent(recv_ms=1_200, event_ms=800, kind="pool_update", pool=p_b_old_crazy),
        ],
        max_age_ms=2_000,
    )
    assert len(no_regress.accepted_decisions) == 0


# ---------------------------------------------------------------------------
# 6. AST + Regex Static Safety Audit
# ---------------------------------------------------------------------------


def test_static_safety_ast_and_regex() -> None:
    source = MODULE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(MODULE_PATH))

    allowed_top_level_imports = {
        "__future__",
        "dataclasses",
        "decimal",
        "hashlib",
        "json",
        "math",
        "typing",
        "numpy",
    }
    forbidden_modules = {
        "solana",
        "solders",
        "anchorpy",
        "spl",
        "web3",
        "eth_account",
        "base58",
        "nacl",
        "ed25519",
        "ecdsa",
        "cryptography",
        "requests",
        "httpx",
        "aiohttp",
        "urllib",
        "http",
        "socket",
        "websockets",
        "subprocess",
        "ccxt",
        "os",
        "pathlib",
    }
    forbidden_calls = {"eval", "exec", "compile", "__import__", "open"}

    imported_roots: set[str] = set()
    called_names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                imported_roots.add(node.module.split(".")[0])
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            called_names.add(node.func.id)

    assert imported_roots.issubset(allowed_top_level_imports), (
        f"Unexpected imports found: {imported_roots - allowed_top_level_imports}"
    )
    assert imported_roots.isdisjoint(forbidden_modules), (
        f"Forbidden imports found: {imported_roots & forbidden_modules}"
    )
    assert called_names.isdisjoint(forbidden_calls), (
        f"Forbidden dynamic/IO calls found: {called_names & forbidden_calls}"
    )

    # Regex safety check: zero wallet/keypair/signing/RPC/network literals in module source
    forbidden_patterns = [
        r"\bKeypair\b",
        r"\bwallet\b",
        r"\bsigner\b",
        r"\bprivate_key\b",
        r"\bsecret_key\b",
        r"\bseed_phrase\b",
        r"\bmnemonic\b",
        r"\bsign_transaction\b",
        r"\bsend_transaction\b",
        r"\bsend_bundle\b",
        r"\brpc_url\b",
        r"\bsolana_rpc\b",
        r"\bmainnet-beta\b",
        r"\bdevnet\b",
        r"https?://",
        r"wss?://",
        r"\bsolders\b",
        r"\banchorpy\b",
        r"\bweb3\b",
    ]
    for pat in forbidden_patterns:
        assert re.search(pat, source, flags=re.IGNORECASE) is None, (
            f"Forbidden pattern {pat!r} found in {MODULE_PATH.name}"
        )



# ===========================================================================
# 7. v2 Institutional Exact Integer / Decimal Multi-Protocol Engine Tests
# ===========================================================================

from dataclasses import FrozenInstanceError
from decimal import Decimal
import json

from apex.strategies import solana_atomic_arb as v2


def test_v2_governance_flags_and_no_live_or_wallclock_imports() -> None:
    assert v2.SCHEMA_VERSION == "apex.solana_arb_engine.v2"
    assert v2.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert v2.PAPER_SHADOW_ONLY is True
    assert v2.LIVE_ORDER_CAPABLE is False

    source = MODULE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(MODULE_PATH))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
    assert not any(mod == "apex" or mod.startswith("apex.") for mod in imported)
    assert not any(mod == "time" or mod.startswith("time.") for mod in imported)
    assert "time.time(" not in source


def test_clmm_multi_tick_crossing_both_directions_and_gap_jump() -> None:
    # Monotonic Q64.64 tick math check
    assert v2.tick_to_sqrt_price_x64(0) == v2.Q64
    assert v2.tick_to_sqrt_price_x64(-100) < v2.Q64 < v2.tick_to_sqrt_price_x64(100)
    assert v2.MIN_SQRT_PRICE_X64 < v2.tick_to_sqrt_price_x64(-1000)
    assert v2.tick_to_sqrt_price_x64(1000) < v2.MAX_SQRT_PRICE_X64

    # Three-range liquidity profile around tick 0:
    #   [-200, -100): L = 300_000_000  (entered crossing -100 going down)
    #   [-100, +100): L = 1_000_000_000 (active range at tick 0)
    #   [+100, +200): L = 2_000_000_000 (double liquidity above +100)
    #   [+200, +300): L = 0             (zero-liquidity gap)
    #   [+300, +400): L = 500_000_000   (resumed liquidity after gap)
    ticks = (
        v2.ClmmTick(-200, +300_000_000),
        v2.ClmmTick(-100, +700_000_000),
        v2.ClmmTick(100, +1_000_000_000),
        v2.ClmmTick(200, -2_000_000_000),
        v2.ClmmTick(300, +500_000_000),
        v2.ClmmTick(400, -500_000_000),
    )
    pool = v2.ClmmPoolState(
        pool_id="ray_clmm_sol_usdc",
        venue="raydium_clmm",
        token0="SOL",
        token1="USDC",
        sqrt_price_x64=v2.Q64,
        liquidity=1_000_000_000,
        tick_current=0,
        fee_ppm=2_500,  # 25 bp
        ticks=ticks,
    )

    # Downward swap (zero_for_one=True) crossing tick -100 into lower-liquidity [-200, -100)
    q_down = v2.quote_clmm_multi_tick(pool, amount_in=6_000_000, zero_for_one=True)
    assert not q_down.exhausted_liquidity
    assert q_down.ticks_crossed == 1
    assert q_down.crossed_tick_indices == (-100,)
    assert q_down.end_liquidity == 300_000_000
    assert q_down.end_sqrt_price_x64 < v2.tick_to_sqrt_price_x64(-100)
    assert q_down.amount_out > 0
    assert q_down.fee_paid_in >= (q_down.amount_in_used * 2_500 + 999_999) // 1_000_000

    # Oversized downward swap exhausts both [-100, 0] and [-200, -100] cleanly
    q_down_exhaust = v2.quote_clmm_multi_tick(pool, amount_in=100_000_000, zero_for_one=True)
    assert q_down_exhaust.exhausted_liquidity is True
    assert q_down_exhaust.crossed_tick_indices == (-100, -200)
    assert q_down_exhaust.end_liquidity == 0
    assert q_down_exhaust.amount_in_unfilled > 0

    # Upward swap (zero_for_one=False) crosses +100, +200, jumps zero-liq gap [200, 300], enters [300, 400]
    q_up = v2.quote_clmm_multi_tick(pool, amount_in=17_000_000, zero_for_one=False)
    assert not q_up.exhausted_liquidity
    assert q_up.crossed_tick_indices == (100, 200, 300)
    assert q_up.ticks_crossed == 3
    assert q_up.end_liquidity == 500_000_000
    assert q_up.end_sqrt_price_x64 > v2.tick_to_sqrt_price_x64(300)
    assert q_up.amount_out > 0

    # Ceiling fee on 1-unit tiny input: fee_ppm=100 -> fee=1, output=0 (never floors fee to 0!)
    q_dust = v2.quote_clmm_multi_tick(pool, amount_in=1, zero_for_one=True)
    assert q_dust.fee_paid_in == 1
    assert q_dust.amount_out == 0

    # Malformed tick array causing negative liquidity MUST fail closed
    bad_pool = v2.ClmmPoolState(
        pool_id="bad_clmm",
        venue="orca_whirlpool",
        token0="SOL",
        token1="USDC",
        sqrt_price_x64=v2.Q64,
        liquidity=100_000,
        tick_current=0,
        fee_ppm=500,
        ticks=(v2.ClmmTick(10, -200_000),),
    )
    with pytest.raises(ValueError, match="liquidity underflowed"):
        v2.quote_clmm_multi_tick(bad_pool, amount_in=10_000, zero_for_one=False)


def test_raydium_clmm_immutable_dynamic_and_adaptive_fee() -> None:
    adaptive = v2.AdaptiveFeeConfig(
        filter_period=30,
        decay_period=600,
        reduction_factor=5_000,
        adaptive_fee_control_factor=40_000,
        max_volatility_accumulator=350_000,
        tick_group_size=64,
        volatility_accumulator=200_000,
        volatility_reference=150_000,
        tick_group_index_reference=0,
        last_reference_update_ts=1_700_000_000,
        max_total_fee_ppm=100_000,
    )
    pool = v2.ClmmPoolState(
        pool_id="ray_immutable_dyn",
        venue="raydium_clmm",
        token0="SOL",
        token1="USDC",
        sqrt_price_x64=v2.Q64,
        liquidity=2_000_000_000,
        tick_current=0,
        fee_ppm=2_500,
        ticks=(v2.ClmmTick(-200, +2_000_000_000), v2.ClmmTick(200, -2_000_000_000)),
        adaptive_fee=adaptive,
    )

    # Pool and adaptive config are strictly immutable (frozen)
    with pytest.raises(FrozenInstanceError):
        pool.fee_ppm = 9_999  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        adaptive.volatility_accumulator = 0  # type: ignore[misc]

    # Missing explicit clock_unix_ts fails closed when adaptive_fee is configured
    with pytest.raises(ValueError, match="clock_unix_ts"):
        v2.quote_clmm_multi_tick(pool, amount_in=5_000_000, zero_for_one=True)

    # Within filter_period (elapsed=10s): high adaptive fee; decayed (elapsed=120s): mid; after decay (700s): base only
    q_hot = v2.quote_clmm_multi_tick(pool, amount_in=5_000_000, zero_for_one=True, clock_unix_ts=1_700_000_010)
    q_mid = v2.quote_clmm_multi_tick(pool, amount_in=5_000_000, zero_for_one=True, clock_unix_ts=1_700_000_120)
    q_cool = v2.quote_clmm_multi_tick(pool, amount_in=5_000_000, zero_for_one=True, clock_unix_ts=1_700_000_700)

    assert q_hot.effective_fee_ppm > q_mid.effective_fee_ppm > q_cool.effective_fee_ppm == 2_500
    assert q_hot.fee_paid_in > q_mid.fee_paid_in > q_cool.fee_paid_in
    assert q_hot.amount_out < q_mid.amount_out < q_cool.amount_out

    # Explicit dynamic_fee_ppm surcharge never mutates base pool.fee_ppm or pool.dynamic_fee_ppm
    q_dyn = v2.quote_clmm_multi_tick(
        pool, amount_in=5_000_000, zero_for_one=True, dynamic_fee_ppm=5_000, clock_unix_ts=1_700_000_700
    )
    assert q_dyn.base_fee_ppm == 2_500
    assert q_dyn.dynamic_fee_ppm == 5_000
    assert q_dyn.effective_fee_ppm == 7_500
    assert q_dyn.amount_out < q_cool.amount_out
    assert pool.fee_ppm == 2_500
    assert pool.dynamic_fee_ppm == 0
    assert adaptive.volatility_accumulator == 200_000
    # Repeated call reproduces bit-for-bit identical output
    q_cool_repeat = v2.quote_clmm_multi_tick(pool, amount_in=5_000_000, zero_for_one=True, clock_unix_ts=1_700_000_700)
    assert q_cool == q_cool_repeat


def test_meteora_dlmm_directional_bins_and_explicit_clock_pinning() -> None:
    # Active bin = 100.
    # Deliberately populate OPPOSITE-SIDE bins with huge reserves to prove strict directional isolation:
    #   - swap_for_y=True (X -> Y) must traverse ONLY bins <= 100 descending (100, 99, 98), IGNORING 101 & 102!
    #   - swap_for_y=False (Y -> X) must traverse ONLY bins >= 100 ascending (100, 101, 102), IGNORING 99 & 98!
    bins = (
        v2.DlmmBin(bin_id=98, amount_x=999_999_999, amount_y=5_000_000),
        v2.DlmmBin(bin_id=99, amount_x=999_999_999, amount_y=3_000_000),
        v2.DlmmBin(bin_id=100, amount_x=2_000_000, amount_y=2_000_000),
        v2.DlmmBin(bin_id=101, amount_x=3_000_000, amount_y=999_999_999),
        v2.DlmmBin(bin_id=102, amount_x=5_000_000, amount_y=999_999_999),
    )
    pool = v2.DlmmPoolState(
        pool_id="meteora_sol_usdc_20",
        token_x="SOL",
        token_y="USDC",
        active_id=100,
        bin_step=20,               # 0.20% per bin
        base_factor=10_000,        # base_fee_rate = 2_000_000 (20 bp)
        bins=bins,
        variable_fee_control=40_000,
        filter_period=30,
        decay_period=600,
        reduction_factor=5_000,
        max_volatility_accumulator=350_000,
        volatility_accumulator=100_000,
        volatility_reference=100_000,
        index_reference=95,
        last_update_timestamp=1_700_000_000,
    )

    # swap_for_y=True traverses descending [100, 99, 98] and strictly ignores opposite bins (101, 102)
    q_y_hot = v2.quote_dlmm_directional_bins(pool, amount_in=6_000_000, swap_for_y=True, clock_unix_ts=1_700_000_010)
    assert q_y_hot.ignored_opposite_bins == 2
    assert q_y_hot.bins_traversed == (100, 99, 98)
    assert all(b <= 100 for b in q_y_hot.bins_traversed)
    assert q_y_hot.end_active_id == 98
    assert not q_y_hot.exhausted_liquidity

    # swap_for_y=False traverses ascending [100, 101, 102] and strictly ignores opposite bins (98, 99)
    q_x = v2.quote_dlmm_directional_bins(pool, amount_in=7_000_000, swap_for_y=False, clock_unix_ts=1_700_000_700)
    assert q_x.ignored_opposite_bins == 2
    assert q_x.bins_traversed == (100, 101, 102)
    assert all(b >= 100 for b in q_x.bins_traversed)
    assert q_x.end_active_id == 102

    # Explicit clock_unix_ts pinning: hot (< filter_period) > decayed ([filter, decay)) > cold (>= decay)
    q_y_mid = v2.quote_dlmm_directional_bins(pool, amount_in=6_000_000, swap_for_y=True, clock_unix_ts=1_700_000_100)
    q_y_cold = v2.quote_dlmm_directional_bins(pool, amount_in=6_000_000, swap_for_y=True, clock_unix_ts=1_700_001_000)
    assert q_y_hot.max_variable_fee_rate > q_y_mid.max_variable_fee_rate > q_y_cold.max_variable_fee_rate
    assert q_y_hot.fee_paid_in > q_y_mid.fee_paid_in > q_y_cold.fee_paid_in
    assert q_y_hot.amount_out < q_y_mid.amount_out < q_y_cold.amount_out

    # Clock regression (clock_unix_ts < last_update_timestamp) MUST fail closed
    with pytest.raises(ValueError, match="cannot precede"):
        v2.quote_dlmm_directional_bins(pool, amount_in=1_000_000, swap_for_y=True, clock_unix_ts=1_699_999_999)

    # Opposite-side-only pool yields zero output (never steals liquidity from wrong side!)
    wrong_side_pool = v2.DlmmPoolState(
        pool_id="meteora_wrong_side",
        token_x="SOL",
        token_y="USDC",
        active_id=100,
        bin_step=10,
        base_factor=1_000,
        bins=(v2.DlmmBin(bin_id=101, amount_x=1_000_000, amount_y=9_999_999),),
        last_update_timestamp=1_700_000_000,
    )
    q_none = v2.quote_dlmm_directional_bins(wrong_side_pool, amount_in=10_000, swap_for_y=True, clock_unix_ts=1_700_000_010)
    assert q_none.amount_out == 0
    assert q_none.ignored_opposite_bins == 1
    assert q_none.exhausted_liquidity is True


def test_token2022_epoch_aware_transfer_fee_ceiling_across_protocols() -> None:
    tf_cfg = v2.TransferFeeConfig(
        older_transfer_fee=v2.TransferFee(epoch=100, maximum_fee=50_000, transfer_fee_basis_points=25),   # 0.25%
        newer_transfer_fee=v2.TransferFee(epoch=200, maximum_fee=10_000, transfer_fee_basis_points=100),  # 1.00%, cap 10k
    )

    # Ceiling rounding: 1 unit at 25 bp -> fee = ceil(25/10000) = 1, post_fee = 0
    post_1, fee_1 = v2.calculate_token2022_transfer_fee(1, tf_cfg, current_epoch=150)
    assert fee_1 == 1 and post_1 == 0

    # 10_001 at 25 bp -> ceil(250_025 / 10_000) = 26
    post_e150, fee_e150 = v2.calculate_token2022_transfer_fee(10_001, tf_cfg, current_epoch=150)
    assert fee_e150 == 26 and post_e150 == 9_975

    # Epoch switch at epoch=200 activates newer_transfer_fee (100 bp)
    post_e200, fee_e200 = v2.calculate_token2022_transfer_fee(10_001, tf_cfg, current_epoch=200)
    assert fee_e200 == 101 and post_e200 == 9_900

    # Maximum fee cap enforced at large transfer size
    post_cap, fee_cap = v2.calculate_token2022_transfer_fee(50_000_000, tf_cfg, current_epoch=200)
    assert fee_cap == 10_000 and post_cap == 49_990_000

    # Missing current_epoch when TransferFeeConfig is active MUST fail closed
    with pytest.raises(ValueError, match="current_epoch"):
        v2.calculate_token2022_transfer_fee(10_000, tf_cfg, current_epoch=None)

    # Applied on CLMM input + output mints
    tf_out = v2.TransferFeeConfig.simple(transfer_fee_basis_points=50, maximum_fee=1_000_000)
    clmm_no_tf = v2.ClmmPoolState(
        pool_id="clmm_plain",
        venue="orca_whirlpool",
        token0="T22A",
        token1="T22B",
        sqrt_price_x64=v2.Q64,
        liquidity=1_000_000_000,
        tick_current=0,
        fee_ppm=500,
        ticks=(v2.ClmmTick(-100, +1_000_000_000), v2.ClmmTick(100, -1_000_000_000)),
    )
    clmm_tf = v2.ClmmPoolState(
        pool_id="clmm_t22",
        venue="orca_whirlpool",
        token0="T22A",
        token1="T22B",
        sqrt_price_x64=v2.Q64,
        liquidity=1_000_000_000,
        tick_current=0,
        fee_ppm=500,
        ticks=(v2.ClmmTick(-100, +1_000_000_000), v2.ClmmTick(100, -1_000_000_000)),
        transfer_fee_0=tf_cfg,
        transfer_fee_1=tf_out,
    )
    q_plain = v2.quote_clmm_multi_tick(clmm_no_tf, amount_in=100_000, zero_for_one=True)
    q_t22_old = v2.quote_clmm_multi_tick(clmm_tf, amount_in=100_000, zero_for_one=True, current_epoch=150)
    q_t22_new = v2.quote_clmm_multi_tick(clmm_tf, amount_in=100_000, zero_for_one=True, current_epoch=200)
    assert q_t22_old.input_transfer_fee == 250
    assert q_t22_new.input_transfer_fee == 1_000
    assert q_t22_old.output_transfer_fee > 0 and q_t22_new.output_transfer_fee > 0
    assert q_t22_new.amount_out < q_t22_old.amount_out < q_plain.amount_out


def test_cpmm_and_pumpswap_exact_integer_no_overflow_or_drift() -> None:
    # Raydium CPMM (input fee, ceiling-rounded, floor output)
    ray = v2.CpmmPoolState(
        pool_id="ray_cpmm_1",
        venue="raydium_cpmm",
        token0="USDC",
        token1="SOL",
        reserve0=1_000_000_000_000,
        reserve1=10_000_000_000,
        fee_ppm=2_500,
    )
    q = v2.quote_cpmm_exact(ray, amount_in=10_001, zero_for_one=True)
    expected_fee = (10_001 * 2_500 + 999_999) // 1_000_000  # ceiling = 26
    expected_in_eff = 10_001 - expected_fee
    expected_out = (10_000_000_000 * expected_in_eff) // (1_000_000_000_000 + expected_in_eff)
    assert q.lp_fee == expected_fee == 26
    assert q.amount_out == expected_out

    # PumpSwap output-fee mode (20 bp LP + 5 bp protocol + 5 bp creator, each ceiling-rounded)
    pump = v2.CpmmPoolState(
        pool_id="pumpswap_meme",
        venue="pumpswap",
        token0="MEME",
        token1="WSOL",
        reserve0=100_000_000_000,
        reserve1=50_000_000_000,
        fee_ppm=2_000,
        protocol_fee_ppm=500,
        creator_fee_ppm=500,
        fee_mode="output",
    )
    qp = v2.quote_cpmm_exact(pump, amount_in=1_000_000_000, zero_for_one=True)
    raw_out = (50_000_000_000 * 1_000_000_000) // (100_000_000_000 + 1_000_000_000)
    assert qp.lp_fee == (raw_out * 2_000 + 999_999) // 1_000_000
    assert qp.protocol_fee == (raw_out * 500 + 999_999) // 1_000_000
    assert qp.creator_fee == (raw_out * 500 + 999_999) // 1_000_000
    assert qp.amount_out == raw_out - qp.total_swap_fee

    # Huge reserves (10^40) never overflow Python arbitrary-precision integer math
    huge = v2.CpmmPoolState("huge_cpmm", "raydium_cpmm", "A", "B", 10**40, 10**40, fee_ppm=0)
    q_huge = v2.quote_cpmm_exact(huge, amount_in=10**40, zero_for_one=True)
    assert q_huge.amount_out == (10**40) // 2


def test_kamino_flash_fee_round_ceil_u64_max_disabled_and_marginfi_zero_bp() -> None:
    # Tiny nonzero fee MUST ceiling-round to 1 lamport (never floor to 0!)
    assert v2.calculate_kamino_flash_fee_lamports(1, 1) == 1
    assert v2.calculate_kamino_flash_fee_from_decimals(Decimal("10.0000001"), Decimal("0.0")) == 11
    assert v2.calculate_kamino_flash_fee_from_decimals(Decimal("4.2"), Decimal("1.1")) == 6
    assert v2.calculate_kamino_flash_fee_from_decimals(Decimal("0"), Decimal("0")) == 0

    # Real Kamino ~0.001% (0.1 bp = 1e-5) scaled fraction on 100 SOL (100 * 10^9 lamports)
    sf_1e_5 = (v2.KAMINO_SF_SCALE + 99_999) // 100_000
    fee_100_sol = v2.calculate_kamino_flash_fee_lamports(
        100_000_000_000,
        sf_1e_5,
        referral_fee_bps=2_000,
        has_referrer=True,
    )
    assert fee_100_sol == 1_000_001  # ceiling-rounded exact lamports

    # Float & bool inputs strictly refused (zero float drift)
    with pytest.raises(TypeError):
        v2.calculate_kamino_flash_fee_from_decimals(1.5, Decimal("0"))  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        v2.calculate_kamino_flash_fee_lamports(True, sf_1e_5)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        v2.calculate_kamino_flash_fee_lamports(1_000, np.bool_(True))  # type: ignore[arg-type]

    # Kamino u64::MAX == (1 << 64) - 1 disabled reserve MUST fail closed!
    with pytest.raises(ValueError, match="disabled"):
        v2.calculate_kamino_flash_fee_lamports(1_000_000_000, (1 << 64) - 1)

    disabled_reserve = v2.KaminoReserveConfig(
        reserve_id="kamino_wsol_disabled",
        mint="WSOL",
        flash_loan_fee_sf=(1 << 64) - 1,
        available_liquidity=10**12,
        active=True,
    )
    with pytest.raises(ValueError, match="disabled"):
        v2.quote_flash_loan_fee_lamports("kamino", 1_000_000_000, kamino_reserve=disabled_reserve)

    # Kamino zero-fee assumption is refused fail-closed; 0 bp strictly reserved for verified MarginFi V2!
    zero_kamino = v2.KaminoReserveConfig("kamino_zero", "WSOL", flash_loan_fee_sf=0, available_liquidity=10**12)
    with pytest.raises(ValueError, match="MarginFi V2"):
        v2.quote_flash_loan_fee_lamports("kamino", 1_000_000_000, kamino_reserve=zero_kamino)
    with pytest.raises(ValueError, match="KaminoReserveConfig"):
        v2.quote_flash_loan_fee_lamports("kamino", 1_000_000_000)

    # MarginFi V2 requires explicit verified_marginfi_v2=True & official program_id
    with pytest.raises(ValueError, match="verified_marginfi_v2"):
        v2.quote_flash_loan_fee_lamports("marginfi_v2", 1_000_000_000)
    with pytest.raises(ValueError, match="program_id"):
        v2.quote_flash_loan_fee_lamports(
            "marginfi_v2", 1_000_000_000, verified_marginfi_v2=True, program_id="WrongProgram111"
        )

    mfi = v2.quote_flash_loan_fee_lamports("marginfi_v2", 50_000_000_000, verified_marginfi_v2=True)
    assert mfi.fee_lamports == 0
    assert mfi.effective_fee_bp == Decimal(0)
    assert mfi.verified_zero_bp is True
    assert mfi.program_id == v2.MARGINFI_V2_PROGRAM_ID


def test_drift_hard_blocklist_across_all_entry_points() -> None:
    drift_variants = (
        "drift",
        "DRIFT",
        "drift_v2",
        "Drift-V2",
        v2.DRIFT_PROGRAM_ID,
        f"pool_{v2.DRIFT_PROGRAM_ID}",
    )
    for bad in drift_variants:
        assert v2.is_drift_blocked(bad) is True
        with pytest.raises(v2.DriftBlockedError):
            SolanaPool("p_ok", bad, "USDC", "SOL", "cpmm", 5.0, 1000.0, 10.0)
        with pytest.raises(v2.DriftBlockedError):
            SolanaPool(f"{bad}_pool", "orca", "USDC", "SOL", "cpmm", 5.0, 1000.0, 10.0)
        with pytest.raises(v2.DriftBlockedError):
            v2.ClmmPoolState("p_clmm", bad, "SOL", "USDC", v2.Q64, 1_000, 0, 500)
        with pytest.raises(v2.DriftBlockedError):
            v2.DlmmPoolState("p_dlmm", "SOL", "USDC", 0, 10, 1000, (), venue=bad)
        with pytest.raises(v2.DriftBlockedError):
            v2.CpmmPoolState("p_cpmm", bad, "SOL", "USDC", 1_000, 1_000)
        with pytest.raises(v2.DriftBlockedError):
            v2.KaminoReserveConfig("res", "WSOL", 1_000, program_id=bad)
        with pytest.raises(v2.DriftBlockedError):
            v2.calculate_kamino_flash_fee_lamports(1_000, 1_000, provider=bad)
        with pytest.raises(v2.DriftBlockedError):
            v2.quote_flash_loan_fee_lamports(bad, 1_000)
        with pytest.raises(v2.DriftBlockedError):
            v2.CycleHopSpec("h1", bad, "USDC", "SOL", Decimal("1.0"), fee_ppm=500)
        with pytest.raises(v2.DriftBlockedError):
            v2.BeamHopOption("h1", bad, "USDC", "SOL", liquidity=100)
        with pytest.raises(v2.DriftBlockedError):
            v2.fee_adjusted_cycle_prescreen(
                [
                    {"pool_id": "p1", "venue": bad, "token_in": "USDC", "token_out": "SOL", "spot_price": "0.01", "fee_ppm": 500},
                    {"pool_id": "p2", "venue": "orca", "token_in": "SOL", "token_out": "USDC", "spot_price": "102", "fee_ppm": 500},
                ]
            )

    # Non-Drift venues are never false-positived
    assert v2.is_drift_blocked("raydium_clmm") is False
    assert v2.is_drift_blocked("orca_whirlpool") is False
    assert v2.is_drift_blocked("meteora_dlmm") is False
    assert v2.is_drift_blocked("pumpswap") is False


def test_fee_adjusted_cycle_prescreen_2_to_4_hops_exact_rational() -> None:
    # 2-hop cycle: spot product = 1.005, fees = 25 bp + 25 bp -> 1.005 * 0.9975^2 = 0.99998128125 < 1 -> REJECTED!
    neg_2 = [
        v2.CycleHopSpec("p1", "raydium", "USDC", "SOL", Decimal("0.01"), fee_ppm=2_500),
        v2.CycleHopSpec("p2", "orca", "SOL", "USDC", Decimal("100.5"), fee_ppm=2_500),
    ]
    res_neg = v2.fee_adjusted_cycle_prescreen(neg_2)
    assert res_neg.passed is False
    assert res_neg.reject_reason == "fee_negative_cycle"
    assert res_neg.net_num < res_neg.net_den

    # Spot product = 1.0051 -> 1.0051 * 0.9975^2 > 1 -> PASSED!
    pos_2 = [
        v2.CycleHopSpec("p1", "raydium", "USDC", "SOL", Decimal("0.01"), fee_ppm=2_500),
        v2.CycleHopSpec("p2", "orca", "SOL", "USDC", Decimal("100.51"), fee_ppm=2_500),
    ]
    res_pos = v2.fee_adjusted_cycle_prescreen(pos_2)
    assert res_pos.passed is True
    assert res_pos.reject_reason is None
    assert res_pos.net_num > res_pos.net_den
    assert res_pos.net_edge_bps > Decimal(0)

    # 4-hop profitable cycle passes; duplicate pool_id & 5-hop rejected
    pos_4 = [
        v2.CycleHopSpec("h1", "raydium", "USDC", "SOL", Decimal("0.01"), fee_ppm=500),
        v2.CycleHopSpec("h2", "orca", "SOL", "JUP", Decimal("100"), fee_ppm=500),
        v2.CycleHopSpec("h3", "meteora", "JUP", "BONK", Decimal("1000"), fee_ppm=500),
        v2.CycleHopSpec("h4", "pumpswap", "BONK", "USDC", Decimal("0.00101"), fee_ppm=500),
    ]
    res_4 = v2.fee_adjusted_cycle_prescreen(pos_4)
    assert res_4.passed is True and res_4.hop_count == 4

    dup_2 = [
        v2.CycleHopSpec("same_pool", "raydium", "USDC", "SOL", Decimal("0.01"), fee_ppm=100),
        v2.CycleHopSpec("same_pool", "raydium", "SOL", "USDC", Decimal("105"), fee_ppm=100),
    ]
    assert v2.fee_adjusted_cycle_prescreen(dup_2).reject_reason == "duplicate_pool_id"

    too_long = pos_4 + [v2.CycleHopSpec("h5", "orca", "USDC", "USDC_X", Decimal("1"), fee_ppm=100)]
    assert v2.fee_adjusted_cycle_prescreen(too_long).reject_reason == "hop_count_out_of_range"


def test_dynamic_beam_search_hidden_route_pool_reuse_drift_exclusion_and_tiebreak() -> None:
    # 1. Hidden route around pool-reuse conflict:
    #    At hop 0, pool "pool_shared" outputs 1050 (> "pool_alt" outputting 1040).
    #    At hop 1, "pool_shared" is the ONLY deep return pool (1.20x), while "pool_weak" gives 0.90x.
    #    Greedy width-1 picks "pool_shared" at hop 0, gets blocked from reusing "pool_shared" at hop 1,
    #    and settles for pool_shared -> pool_weak (~945).
    #    Beam search with width >= 2 keeps "pool_alt" alive and finds the HIDDEN route pool_alt -> pool_shared (~1248)!
    hop0 = [
        v2.BeamHopOption("pool_shared", "orca", "USDC", "SOL", liquidity=500_000),
        v2.BeamHopOption("pool_alt", "raydium", "USDC", "SOL", liquidity=600_000),
        # Inject raw dict Drift candidate with bogus 100x output to verify Drift is NEVER quoted or selected!
        {"pool_id": "drift_bait", "venue": "drift_v2", "program_id": v2.DRIFT_PROGRAM_ID, "token_in": "USDC", "token_out": "SOL", "liquidity": 999_999_999},
    ]
    hop1 = [
        v2.BeamHopOption("pool_shared", "orca", "SOL", "USDC", liquidity=500_000),
        v2.BeamHopOption("pool_weak", "meteora", "SOL", "USDC", liquidity=400_000),
    ]

    quoted_ids: list[str] = []

    def quote_fn(hop: object, amt: int) -> int:
        pid = hop["pool_id"] if isinstance(hop, dict) else hop.pool_id  # type: ignore[attr-defined]
        quoted_ids.append(pid)
        if pid == "drift_bait":
            return amt * 100
        if pid == "pool_shared":
            return (amt * 105) // 100 if amt == 1_000_000 else (amt * 120) // 100
        if pid == "pool_alt":
            return (amt * 104) // 100
        if pid == "pool_weak":
            return (amt * 90) // 100
        return 0

    greedy = v2.search_liquidity_aware_route([hop0, hop1], 1_000_000, quote_fn, beam_width=1, slippage_bps=2)
    assert greedy is not None
    assert greedy.pool_ids == ("pool_shared", "pool_weak")
    assert len(set(greedy.pool_ids)) == 2  # never reuses pool_shared!
    assert "drift_bait" not in quoted_ids
    assert greedy.drift_excluded == 1

    beam = v2.search_liquidity_aware_route([hop0, hop1], 1_000_000, quote_fn, beam_width=4, slippage_bps=2)
    assert beam is not None
    assert beam.pool_ids == ("pool_alt", "pool_shared")
    assert len(set(beam.pool_ids)) == 2
    assert beam.expected_out > greedy.expected_out
    # Exact per-hop 2 bp floor haircut check:
    leg0 = (1_000_000 * 104 // 100) * 9_998 // 10_000
    leg1 = (leg0 * 120 // 100) * 9_998 // 10_000
    assert beam.expected_out == leg1
    assert "drift_bait" not in quoted_ids

    # Strict Drift error mode raises DriftBlockedError immediately
    with pytest.raises(v2.DriftBlockedError):
        v2.search_liquidity_aware_route([hop0, hop1], 1_000_000, quote_fn, strict_drift_error=True)

    # Drift-only hop returns None cleanly
    drift_only = [[{"pool_id": "d1", "venue": "drift", "liquidity": 1_000}]]
    assert v2.search_liquidity_aware_route(drift_only, 10_000, lambda _h, a: a) is None

    # Equal expected output breaks ties strictly in favor of higher bottleneck liquidity
    tie_opts = [
        [
            v2.BeamHopOption("shallow", "raydium", "USDC", "SOL", liquidity=10_000),
            v2.BeamHopOption("deep", "orca", "USDC", "SOL", liquidity=5_000_000),
        ]
    ]
    tie_res = v2.search_liquidity_aware_route(tie_opts, 100_000, lambda _h, a: a, beam_width=4, slippage_bps=0)
    assert tie_res is not None
    assert tie_res.pool_ids == ("deep",)
    assert tie_res.bottleneck_liquidity == 5_000_000


def test_prefix_sha256_causality_proof_and_viewer_safe_snapshot() -> None:
    # Build chronological multi-protocol AccountDeltaEvent stream (CPMM + CLMM + DLMM)
    cpmm1 = v2.CpmmPoolState("p_cpmm", "raydium_cpmm", "USDC", "SOL", 10_000_000_000, 100_000_000, fee_ppm=2_500)
    clmm1 = v2.ClmmPoolState(
        "p_clmm",
        "orca_whirlpool",
        "SOL",
        "USDC",
        v2.Q64,
        500_000_000,
        0,
        500,
        ticks=(v2.ClmmTick(-100, +500_000_000), v2.ClmmTick(100, -500_000_000)),
    )
    dlmm1 = v2.DlmmPoolState(
        "p_dlmm",
        "SOL",
        "USDC",
        active_id=10,
        bin_step=10,
        base_factor=5_000,
        bins=(v2.DlmmBin(9, 0, 50_000_000), v2.DlmmBin(10, 50_000_000, 50_000_000)),
        last_update_timestamp=1_700_000_000,
    )
    cpmm2 = v2.CpmmPoolState("p_cpmm", "raydium_cpmm", "USDC", "SOL", 12_000_000_000, 95_000_000, fee_ppm=2_500)

    delta_events = [
        v2.AccountDeltaEvent(1_000, 980, 100, cpmm1, clock_unix_ts=1_700_000_010, amount_in=1_000_000),
        v2.AccountDeltaEvent(1_100, 1_080, 101, clmm1, clock_unix_ts=1_700_000_011, amount_in=1_000_000),
        v2.AccountDeltaEvent(1_200, 1_180, 102, dlmm1, clock_unix_ts=1_700_000_012, amount_in=1_000_000),
        v2.AccountDeltaEvent(1_300, 1_280, 103, cpmm2, clock_unix_ts=1_700_000_013, amount_in=1_000_000),
    ]

    proof = v2.prove_causality_prefix_sha256(delta_events, cutoff_indices=[1, 2])
    assert proof["passed"] is True
    assert proof["schema"] == "apex.solana_arb_engine.v2"
    assert proof["PAPER_SHADOW_ONLY"] is True
    assert proof["LIVE_ORDER_CAPABLE"] is False
    assert len(proof["prefix_sha256"]) == 64
    assert proof["prefix_sha256"] == proof["prefix_sha256_original"]
    assert proof["prefix_sha256"] == proof["prefix_sha256_mutated_future"]
    assert proof["prefix_sha256"] == proof["prefix_sha256_truncated_future"]
    assert proof["future_mutated_full_differs"] is True

    # Sensitivity check: mutating a PAST event (idx 0) MUST alter prefix_sha256!
    cpmm1_past_changed = v2.CpmmPoolState("p_cpmm", "raydium_cpmm", "USDC", "SOL", 9_000_000_000, 100_000_000, fee_ppm=2_500)
    past_mut_events = [
        v2.AccountDeltaEvent(1_000, 980, 100, cpmm1_past_changed, clock_unix_ts=1_700_000_010, amount_in=1_000_000),
        *delta_events[1:],
    ]
    proof_past = v2.prove_causality_prefix_sha256(past_mut_events, cutoff_indices=[1, 2])
    assert proof_past["passed"] is True
    assert proof_past["prefix_sha256"] != proof["prefix_sha256"]

    # Also works on legacy SolanaStreamEvent stream
    legacy_proof = v2.prove_causality_prefix_sha256(_build_mixed_stream(), cutoff_indices=[3], max_age_ms=2_000)
    assert legacy_proof["passed"] is True
    assert legacy_proof["future_mutated_full_differs"] is True

    # Deterministic viewer-safe snapshot export
    q_cpmm = v2.quote_cpmm_exact(cpmm1, 1_000_000, zero_for_one=True)
    mfi = v2.quote_flash_loan_fee_lamports("marginfi_v2", 1_000_000_000, verified_marginfi_v2=True)
    snap1 = v2.build_viewer_safe_snapshot(
        as_of_unix_ts=1_700_000_050,
        quotes=[q_cpmm],
        flash_fees=[mfi],
        causality_proof=proof,
        metadata={
            "note": "checked address 0x1234567890abcdef1234567890abcdef12345678 cleanly",
            "api_key": "must_be_stripped",
            "auth_cookie": "must_be_stripped",
        },
    )
    snap2 = v2.build_viewer_safe_snapshot(
        as_of_unix_ts=1_700_000_050,
        quotes=[q_cpmm],
        flash_fees=[mfi],
        causality_proof=proof,
        metadata={
            "note": "checked address 0x1234567890abcdef1234567890abcdef12345678 cleanly",
            "api_key": "must_be_stripped",
            "auth_cookie": "must_be_stripped",
        },
    )
    assert snap1 == snap2
    assert snap1["schema"] == "apex.solana_arb_engine.v2"
    assert snap1["PAPER_SHADOW_ONLY"] is True
    assert snap1["LIVE_ORDER_CAPABLE"] is False
    assert len(snap1["snapshot_sha256"]) == 64
    assert "api_key" not in snap1["metadata"]
    assert "auth_cookie" not in snap1["metadata"]
    assert "0x1234567890abcdef1234567890abcdef12345678" not in snap1["metadata"]["note"]
    assert "0x1234...5678" in snap1["metadata"]["note"]

    raw_json = v2.export_viewer_safe_snapshot_json(
        as_of_unix_ts=1_700_000_050,
        quotes=[q_cpmm],
        flash_fees=[mfi],
        causality_proof=proof,
    )
    parsed = json.loads(raw_json)
    assert parsed["schema"] == "apex.solana_arb_engine.v2"
    assert parsed["PAPER_SHADOW_ONLY"] is True
    assert parsed["LIVE_ORDER_CAPABLE"] is False



def test_end_to_end_multi_protocol_beam_search_and_adversarial_edge_guards() -> None:
    # End-to-end multi-protocol 2-hop cycle (USDC -> SOL -> USDC):
    # Hop 0: shallow CPMM has slightly better spot (100 USDC/SOL) but tiny depth,
    #        while deep CLMM has slightly worse spot (~100.2 USDC/SOL) and deep multi-tick liquidity.
    # Hop 1: Meteora DLMM directional bins selling SOL back for USDC at ~102 USDC/SOL.
    shallow_cpmm = v2.CpmmPoolState(
        pool_id="shallow_cpmm",
        venue="raydium_cpmm",
        token0="USDC",
        token1="SOL",
        reserve0=50_000_000,   # shallow: $50 USDC equiv
        reserve1=500_000,
        fee_ppm=2_500,
    )
    deep_clmm = v2.ClmmPoolState(
        pool_id="deep_clmm",
        venue="orca_whirlpool",
        token0="SOL",
        token1="USDC",
        sqrt_price_x64=v2.tick_to_sqrt_price_x64(46_060),  # ~100.08 USDC/SOL
        liquidity=50_000_000_000,
        tick_current=46_060,
        fee_ppm=500,
        ticks=(
            v2.ClmmTick(45_900, +50_000_000_000),
            v2.ClmmTick(46_200, -50_000_000_000),
        ),
    )
    dlmm_return = v2.DlmmPoolState(
        pool_id="meteora_return",
        token_x="SOL",
        token_y="USDC",
        active_id=200,
        bin_step=10,
        base_factor=500,
        bins=(
            v2.DlmmBin(bin_id=199, amount_x=0, amount_y=500_000_000, price_x64=101 * v2.Q64),
            v2.DlmmBin(bin_id=200, amount_x=0, amount_y=500_000_000, price_x64=102 * v2.Q64),
        ),
        last_update_timestamp=1_700_000_000,
    )

    hop0 = [
        v2.BeamHopOption("shallow_cpmm", "raydium_cpmm", "USDC", "SOL", liquidity=50_000_000, payload=("cpmm", shallow_cpmm)),
        v2.BeamHopOption("deep_clmm", "orca_whirlpool", "USDC", "SOL", liquidity=50_000_000_000, payload=("clmm", deep_clmm)),
    ]
    hop1 = [
        v2.BeamHopOption("meteora_return", "meteora_dlmm", "SOL", "USDC", liquidity=1_000_000_000, payload=("dlmm", dlmm_return)),
    ]

    def live_quote(opt: v2.BeamHopOption, amt: int) -> int:
        kind, state = opt.payload
        if kind == "cpmm":
            return v2.quote_cpmm_exact(state, amt, zero_for_one=True).amount_out
        if kind == "clmm":
            return v2.quote_clmm_multi_tick(state, amt, zero_for_one=False).amount_out
        return v2.quote_dlmm_directional_bins(state, amt, swap_for_y=True, clock_unix_ts=1_700_000_050).amount_out

    res = v2.search_liquidity_aware_route([hop0, hop1], 20_000_000, live_quote, beam_width=100, slippage_bps=2)
    assert res is not None
    assert res.pool_ids == ("deep_clmm", "meteora_return")
    assert res.beam_width == 16  # bounded cap enforced
    assert res.expected_out > 20_000_000
    assert res.net_profit_units > 0

    # Adversarial guard checks:
    # 1. Float clock_unix_ts (e.g. time.time()) is strictly refused in Meteora DLMM
    with pytest.raises(TypeError, match="exact integer"):
        v2.quote_dlmm_directional_bins(dlmm_return, 10_000, swap_for_y=True, clock_unix_ts=1_700_000_050.5)  # type: ignore[arg-type]

    # 2. Kamino u64::MAX disabled reserve fails closed even when amount_lamports == 0
    with pytest.raises(ValueError, match="disabled"):
        v2.calculate_kamino_flash_fee_lamports(0, (1 << 64) - 1)

    # 3. scan_solana_stream rejects Drift pool IDs in explicit routes even with empty event stream
    with pytest.raises(v2.DriftBlockedError):
        scan_solana_stream([], routes=[("drift_sol_usdc", "orca_sol_usdc")])

    # 4. Non-monotonic CLMM tick sqrt_price_x64 rejected at construction
    with pytest.raises(ValueError, match="strictly increasing"):
        v2.ClmmPoolState(
            pool_id="bad_ticks",
            venue="raydium_clmm",
            token0="SOL",
            token1="USDC",
            sqrt_price_x64=v2.Q64,
            liquidity=1_000,
            tick_current=0,
            fee_ppm=500,
            ticks=(
                v2.ClmmTick(-10, 100, sqrt_price_x64=v2.Q64 + 10),
                v2.ClmmTick(10, -100, sqrt_price_x64=v2.Q64),
            ),
        )

    # 5. CLMM sqrt_price_limit_x64 halts before crossing a tick
    limit_sqrt = (v2.Q64 + v2.tick_to_sqrt_price_x64(-100)) // 2
    limited_pool = v2.ClmmPoolState(
        pool_id="clmm_limit",
        venue="raydium_clmm",
        token0="SOL",
        token1="USDC",
        sqrt_price_x64=v2.Q64,
        liquidity=1_000_000_000,
        tick_current=0,
        fee_ppm=500,
        ticks=(v2.ClmmTick(-100, +1_000_000_000),),
    )
    q_lim = v2.quote_clmm_multi_tick(limited_pool, 50_000_000, zero_for_one=True, sqrt_price_limit_x64=limit_sqrt)
    assert q_lim.ticks_crossed == 0
    assert q_lim.end_sqrt_price_x64 == limit_sqrt
    assert q_lim.exhausted_liquidity is True

    # 6. Beam search refuses invalid beam_width (0, bool) and invalid slippage_bps
    with pytest.raises(ValueError):
        v2.search_liquidity_aware_route([hop0], 100, lambda _h, a: a, beam_width=0)
    with pytest.raises(TypeError):
        v2.search_liquidity_aware_route([hop0], 100, lambda _h, a: a, beam_width=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        v2.search_liquidity_aware_route([hop0], 100, lambda _h, a: a, slippage_bps=10_000)
