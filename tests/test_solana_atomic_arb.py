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

    allowed_top_level_imports = {"__future__", "dataclasses", "math", "typing", "numpy"}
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
