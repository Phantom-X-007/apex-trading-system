"""Offline deterministic tests for HyperEVM <-> HyperCore cross-domain arb simulator.

Covers:
  1. Ground-truth Hyperliquid fee tiers and tick/minimum constants.
  2. Exact L2 orderbook walk vs. mid-fill mirage rejection and thin-book handling.
  3. $10 minimum order rejection (input notional and post-impact Core notional).
  4. Strict monotonicity of latency adverse-selection drag in delay_ms, ann_vol, z_adverse.
  5. HIP-3 builder growth (0.9 bp) vs. standard (9.0 bp) fee sensitivity.
  6. Exact additive PnL accounting identity for constant-product and concentrated-liquidity pools.
  7. Deterministic optimal sizing vs. closed-form analytical optimum, dense brute-force sweep, and caps.
  8. Chronological causality, out-of-order/stale/future quote rejection, and lookahead perturbation invariance.
  9. AST + regex static safety (pure stdlib + numpy only; zero wallet/key/web3/signing/network tokens).
"""
from __future__ import annotations

import ast
import math
from pathlib import Path
import re

import numpy as np
import pytest

from apex.strategies import hyperevm_arb as arb

MODULE_PATH = Path(arb.__file__).resolve()


# ---------------------------------------------------------------------------
# 1. Ground-truth venue constants
# ---------------------------------------------------------------------------
def test_ground_truth_constants_match_spec() -> None:
    assert arb.HL_PERP_TAKER_BP == 4.5
    assert arb.HL_PERP_MAKER_BP == 1.5
    assert arb.HL_SPOT_TAKER_BP == 7.0
    assert arb.HL_SPOT_MAKER_BP == 4.0
    assert arb.HIP3_GROWTH_TAKER_BP == 0.9
    assert arb.HIP3_GROWTH_MAKER_BP == 0.3
    assert arb.HIP3_STANDARD_TAKER_BP == 9.0
    assert arb.HIP3_STANDARD_MAKER_BP == 3.0
    assert arb.MIN_ORDER_USD == 10.0
    assert arb.SECONDS_PER_YEAR == 365.0 * 86_400.0
    assert arb.hl_tick_size(25.0) == pytest.approx(0.001)
    assert arb.hl_tick_size(100_000.0) == pytest.approx(10.0)


# ---------------------------------------------------------------------------
# 2. Exact L2 orderbook walk vs. mid-fill rejection & thin books
# ---------------------------------------------------------------------------
def test_walk_core_book_exact_multilevel_and_formats() -> None:
    bids = [(100.0, 3.0), (99.9, 3.0), (99.8, 4.0)]
    res = arb.walk_core_book(bids, 8.0)
    expected_notional = 3.0 * 100.0 + 3.0 * 99.9 + 2.0 * 99.8
    assert res.is_full_fill is True
    assert res.filled_qty == pytest.approx(8.0)
    assert res.unfilled_qty == 0.0
    assert res.notional_usd == pytest.approx(expected_notional)
    assert res.vwap == pytest.approx(expected_notional / 8.0)
    assert res.worst_px == pytest.approx(99.8)
    assert res.top_px == pytest.approx(100.0)
    assert res.levels_consumed == 3

    # Hyperliquid dict-shaped levels + IEEE-754 boundary sum (0.1 + 0.2 + 0.7 == 1.0)
    hl_asks = [
        {"px": "50.0", "sz": "0.1", "n": 1},
        {"px": "50.1", "sz": "0.2", "n": 2},
        {"px": "50.2", "sz": "0.7", "n": 4},
    ]
    res_exact = arb.walk_core_book(hl_asks, 1.0)
    assert res_exact.is_full_fill is True
    assert res_exact.filled_qty == pytest.approx(1.0)
    assert res_exact.unfilled_qty == 0.0
    assert res_exact.vwap == pytest.approx((0.1 * 50.0 + 0.2 * 50.1 + 0.7 * 50.2) / 1.0)
    assert res_exact.worst_px == pytest.approx(50.2)

    # Partial fill on thin book
    partial = arb.walk_core_book(bids, 15.0)
    assert partial.is_full_fill is False
    assert partial.filled_qty == pytest.approx(10.0)
    assert partial.unfilled_qty == pytest.approx(5.0)
    assert partial.worst_px == pytest.approx(99.8)

    # Empty book
    empty = arb.walk_core_book([], 5.0)
    assert empty.is_full_fill is False
    assert empty.filled_qty == 0.0
    assert empty.unfilled_qty == pytest.approx(5.0)
    assert math.isnan(empty.vwap)
    assert math.isnan(empty.worst_px)


def test_l2_walk_rejects_mid_fill_mirage() -> None:
    """An opportunity profitable at Core mid and even top-of-book must fail under real L2 depth."""
    # EVM spot = $100.00, Core best bid = $100.25, Core best ask = $100.45 -> mid = $100.35 (+35 bp!)
    # Deep bid levels drop steeply: only 2 base at $100.25, rest at $99.60.
    pool = arb.EvmPool(coin="HYPE", reserve_base=100_000.0, reserve_quote=10_000_000.0)
    core_book = arb.CoreL2Book(
        bids=((100.25, 2.0), (99.60, 500.0)),
        asks=((100.45, 500.0),),
    )

    # Naive mid-fill illusion would think +35 bp - 5 bp EVM - 4.5 bp Core > +25 bp positive!
    naive_mid_edge_bp = 10_000.0 * (core_book.mid - pool.spot_px) / pool.spot_px
    assert naive_mid_edge_bp == pytest.approx(35.0)

    # Real L2 walk for $5,000 (~50 base) consumes 2 @ 100.25 and ~48 @ 99.60 -> strongly negative
    res = arb.evaluate_cross_domain_arb(
        coin="HYPE",
        evm_pool=pool,
        core_l2_levels=core_book,
        side="buy_evm_sell_core",
        size_usd=5_000.0,
        evm_fee_bp=5.0,
        core_fee_bp=arb.HL_PERP_TAKER_BP,
        gas_usd=0.20,
        delay_ms=1_500.0,
        ann_vol=0.80,
        z_adverse=1.0,
    )
    assert res.core_vwap < core_book.best_bid < core_book.mid
    assert res.core_worst_px == pytest.approx(99.60)
    assert res.core_impact_usd > 0.0
    assert res.net_usd < 0.0
    assert res.accepted is False
    assert "negative_net_edge" in res.rejection_reasons


def test_thin_core_book_rejection_and_unwind_cost() -> None:
    pool = arb.EvmPool(coin="HYPE", reserve_base=50_000.0, reserve_quote=5_000_000.0)
    thin_bids = [(101.0, 2.0), (100.8, 3.0)]  # Only 5 base (~$504) available
    res = arb.evaluate_cross_domain_arb(
        coin="HYPE",
        evm_pool=pool,
        core_l2_levels=thin_bids,
        side="buy_evm_sell_core",
        size_usd=2_000.0,  # Needs ~20 base
        evm_fee_bp=10.0,
        core_fee_bp=arb.HL_PERP_TAKER_BP,
        gas_usd=0.25,
        delay_ms=2_000.0,
        ann_vol=0.80,
        z_adverse=1.0,
    )
    assert res.accepted is False
    assert "thin_core_book" in res.rejection_reasons
    assert "below_min_order" not in res.rejection_reasons
    assert res.core_filled_qty == pytest.approx(5.0)
    assert res.core_unfilled_qty > 14.0
    assert res.unwind_cost_usd > 0.0

    # Empty Core ask book on sell_evm_buy_core
    res_empty = arb.evaluate_cross_domain_arb(
        coin="HYPE",
        evm_pool=pool,
        core_l2_levels=[],
        side="sell_evm_buy_core",
        size_usd=500.0,
        evm_fee_bp=10.0,
        core_fee_bp=arb.HL_PERP_TAKER_BP,
        gas_usd=0.25,
        delay_ms=2_000.0,
        ann_vol=0.80,
        z_adverse=1.0,
    )
    assert res_empty.accepted is False
    assert "thin_core_book" in res_empty.rejection_reasons
    assert "below_min_order" not in res_empty.rejection_reasons


def test_stale_quote_and_ioc_slippage_cap_rejections() -> None:
    pool = arb.EvmPool(
        coin="HYPE",
        reserve_base=50_000.0,
        reserve_quote=5_000_000.0,
        timestamp_ms=1_000_000,
    )
    book = arb.CoreL2Book(
        bids=((101.0, 5.0), (100.3, 500.0)),  # 69.3 bp drop to level 2 (> 50 bp IOC cap)
        asks=((101.1, 500.0),),
        timestamp_ms=1_000_200,
    )

    # Stale quote via explicit quote_age_ms
    stale_explicit = arb.evaluate_cross_domain_arb(
        coin="HYPE",
        evm_pool=pool,
        core_l2_levels=book,
        side="buy_evm_sell_core",
        size_usd=200.0,
        evm_fee_bp=5.0,
        core_fee_bp=arb.HL_PERP_TAKER_BP,
        gas_usd=0.10,
        delay_ms=1_000.0,
        ann_vol=0.70,
        z_adverse=1.0,
        quote_age_ms=6_000.0,
        max_quote_age_ms=5_000.0,
    )
    assert stale_explicit.accepted is False
    assert "stale_quote" in stale_explicit.rejection_reasons

    # Stale quote inferred from now_ms vs pool.timestamp_ms
    stale_now = arb.evaluate_cross_domain_arb(
        coin="HYPE",
        evm_pool=pool,
        core_l2_levels=book,
        side="buy_evm_sell_core",
        size_usd=200.0,
        evm_fee_bp=5.0,
        core_fee_bp=arb.HL_PERP_TAKER_BP,
        gas_usd=0.10,
        delay_ms=1_000.0,
        ann_vol=0.70,
        z_adverse=1.0,
        now_ms=1_008_000,
        max_quote_age_ms=5_000.0,
    )
    assert stale_now.accepted is False
    assert "stale_quote" in stale_now.rejection_reasons

    # Hyperliquid 50 bp IOC slippage cap triggered when walking into $100.30 level
    ioc_reject = arb.evaluate_cross_domain_arb(
        coin="HYPE",
        evm_pool=pool,
        core_l2_levels=book,
        side="buy_evm_sell_core",
        size_usd=2_000.0,
        evm_fee_bp=5.0,
        core_fee_bp=arb.HL_PERP_TAKER_BP,
        gas_usd=0.10,
        delay_ms=500.0,
        ann_vol=0.50,
        z_adverse=1.0,
        max_core_slippage_bp=arb.HL_IOC_MAX_SLIPPAGE_BP,
    )
    assert ioc_reject.accepted is False
    assert "core_slippage_cap" in ioc_reject.rejection_reasons


# ---------------------------------------------------------------------------
# 3. $10 minimum order rejection
# ---------------------------------------------------------------------------
def test_ten_dollar_minimum_order_rejection() -> None:
    pool = arb.EvmPool(coin="HYPE", reserve_base=100_000.0, reserve_quote=10_000_000.0)
    bids = [(102.0, 1_000.0)]  # Huge 200 bp edge so profit would be positive if allowed

    # Strictly below $10 notional -> rejected
    below = arb.evaluate_cross_domain_arb(
        coin="HYPE",
        evm_pool=pool,
        core_l2_levels=bids,
        side="buy_evm_sell_core",
        size_usd=9.99,
        evm_fee_bp=5.0,
        core_fee_bp=arb.HL_PERP_TAKER_BP,
        gas_usd=0.01,
        delay_ms=500.0,
        ann_vol=0.60,
        z_adverse=1.0,
    )
    assert below.accepted is False
    assert "below_min_order" in below.rejection_reasons

    # Exactly $10 on EVM where fee drops Core sell notional below $10 -> rejected
    edge_thin_core_notional = arb.evaluate_cross_domain_arb(
        coin="HYPE",
        evm_pool=pool,
        core_l2_levels=[(100.05, 1_000.0)],
        side="buy_evm_sell_core",
        size_usd=10.0,
        evm_fee_bp=30.0,  # 0.30% EVM fee -> ~0.0997 base -> Core notional ~$9.975 < $10
        core_fee_bp=arb.HIP3_GROWTH_TAKER_BP,
        gas_usd=0.0,
        delay_ms=0.0,
        ann_vol=0.0,
        z_adverse=0.0,
    )
    assert edge_thin_core_notional.core_notional_usd < 10.0
    assert edge_thin_core_notional.accepted is False
    assert "below_min_order" in edge_thin_core_notional.rejection_reasons

    # Valid $10.00 order clearing min notional on both legs -> accepted
    valid = arb.evaluate_cross_domain_arb(
        coin="HYPE",
        evm_pool=pool,
        core_l2_levels=bids,
        side="buy_evm_sell_core",
        size_usd=10.0,
        evm_fee_bp=5.0,
        core_fee_bp=arb.HL_PERP_TAKER_BP,
        gas_usd=0.01,
        delay_ms=500.0,
        ann_vol=0.60,
        z_adverse=1.0,
    )
    assert valid.core_notional_usd >= 10.0
    assert valid.accepted is True
    assert valid.net_usd > 0.0


# ---------------------------------------------------------------------------
# 4. Adverse-drift monotonicity in delay_ms, ann_vol, z_adverse
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("side", ["buy_evm_sell_core", "sell_evm_buy_core"])
def test_delay_and_vol_adverse_drift_monotonicity(side: str) -> None:
    pool = arb.EvmPool(coin="HYPE", reserve_base=100_000.0, reserve_quote=10_000_000.0)
    levels = [(100.60, 500.0)] if side == "buy_evm_sell_core" else [(99.40, 500.0)]

    # Strictly increasing delay_ms -> strictly larger drag, strictly lower net_usd
    delays = [0.0, 250.0, 1_000.0, 2_500.0, 5_000.0, 12_000.0]
    delay_results = [
        arb.evaluate_cross_domain_arb(
            coin="HYPE",
            evm_pool=pool,
            core_l2_levels=levels,
            side=side,
            size_usd=2_000.0,
            evm_fee_bp=5.0,
            core_fee_bp=arb.HL_PERP_TAKER_BP,
            gas_usd=0.20,
            delay_ms=d,
            ann_vol=0.90,
            z_adverse=1.25,
        )
        for d in delays
    ]
    for a, b in zip(delay_results, delay_results[1:]):
        assert b.latency_drag_usd > a.latency_drag_usd
        assert b.net_usd < a.net_usd

    # Verify exact analytical formula at delay_ms = 5_000
    r5 = delay_results[4]
    expected_drag = (
        r5.core_notional_usd * 0.90 * math.sqrt(5.0 / arb.SECONDS_PER_YEAR) * 1.25
    )
    assert r5.latency_drag_usd == pytest.approx(expected_drag, rel=1e-12)

    # Strictly increasing ann_vol -> strictly larger drag, strictly lower net_usd
    vols = [0.10, 0.40, 0.80, 1.20, 2.00]
    vol_results = [
        arb.evaluate_cross_domain_arb(
            coin="HYPE",
            evm_pool=pool,
            core_l2_levels=levels,
            side=side,
            size_usd=2_000.0,
            evm_fee_bp=5.0,
            core_fee_bp=arb.HL_PERP_TAKER_BP,
            gas_usd=0.20,
            delay_ms=2_000.0,
            ann_vol=v,
            z_adverse=1.0,
        )
        for v in vols
    ]
    for a, b in zip(vol_results, vol_results[1:]):
        assert b.latency_drag_usd > a.latency_drag_usd
        assert b.net_usd < a.net_usd


# ---------------------------------------------------------------------------
# 5. HIP-3 builder growth (0.9 bp) vs. standard (9.0 bp) fee sensitivity
# ---------------------------------------------------------------------------
def test_hip3_builder_growth_vs_standard_fee_sensitivity() -> None:
    # xyz:NVDA opportunity with ~14 bp gross edge: profitable at 0.9 bp growth taker,
    # unprofitable when deployer exits growth mode to 9.0 bp standard taker.
    pool = arb.EvmPool(coin="xyz:NVDA", reserve_base=200_000.0, reserve_quote=20_000_000.0)
    bids = [(100.14, 2_000.0)]

    growth = arb.evaluate_cross_domain_arb(
        coin="xyz:NVDA",
        evm_pool=pool,
        core_l2_levels=bids,
        side="buy_evm_sell_core",
        size_usd=5_000.0,
        evm_fee_bp=5.0,
        core_fee_bp=arb.HIP3_GROWTH_TAKER_BP,
        gas_usd=0.20,
        delay_ms=1_000.0,
        ann_vol=0.50,
        z_adverse=1.0,
    )
    standard = arb.evaluate_cross_domain_arb(
        coin="xyz:NVDA",
        evm_pool=pool,
        core_l2_levels=bids,
        side="buy_evm_sell_core",
        size_usd=5_000.0,
        evm_fee_bp=5.0,
        core_fee_bp=arb.HIP3_STANDARD_TAKER_BP,
        gas_usd=0.20,
        delay_ms=1_000.0,
        ann_vol=0.50,
        z_adverse=1.0,
    )

    assert growth.accepted is True
    assert growth.net_usd > 0.0
    assert standard.accepted is False
    assert standard.net_usd < 0.0
    assert "negative_net_edge" in standard.rejection_reasons

    # Exact 8.1 bp difference on Core notional
    expected_delta = (
        (arb.HIP3_STANDARD_TAKER_BP - arb.HIP3_GROWTH_TAKER_BP)
        * 1e-4
        * growth.core_notional_usd
    )
    assert (growth.net_usd - standard.net_usd) == pytest.approx(expected_delta, rel=1e-12)
    assert (standard.core_fee_usd - growth.core_fee_usd) == pytest.approx(
        expected_delta, rel=1e-12
    )


# ---------------------------------------------------------------------------
# 6. Additive PnL identity, concentrated liquidity, flash fee & leg-risk
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("side", ["buy_evm_sell_core", "sell_evm_buy_core"])
@pytest.mark.parametrize("pool_type", ["constant_product", "concentrated_liquidity"])
def test_exact_additive_pnl_identity_both_pool_types(side: str, pool_type: str) -> None:
    if pool_type == "constant_product":
        pool = arb.EvmPool(coin="HYPE", reserve_base=50_000.0, reserve_quote=5_000_000.0)
    else:
        pool = arb.EvmPool.from_concentrated_liquidity(
            coin="HYPE",
            spot_price=100.0,
            liquidity=500_000.0,
            price_lower=95.0,
            price_upper=105.0,
        )

    levels = (
        [(100.55, 25.0), (100.45, 50.0), (100.35, 100.0)]
        if side == "buy_evm_sell_core"
        else [(99.45, 25.0), (99.55, 50.0), (99.65, 100.0)]
    )

    res = arb.evaluate_cross_domain_arb(
        coin="HYPE",
        evm_pool=pool,
        core_l2_levels=levels,
        side=side,
        size_usd=6_000.0,
        evm_fee_bp=5.0,
        core_fee_bp=arb.HL_PERP_TAKER_BP,
        gas_usd=0.35,
        delay_ms=2_000.0,
        ann_vol=0.75,
        z_adverse=1.1,
        flash_fee_bp=2.0,
        leg_fail_prob=0.03,
    )
    assert res.accepted is True
    reconstructed = (
        res.gross_edge_usd
        - res.evm_impact_usd
        - res.evm_fee_usd
        - res.core_impact_usd
        - res.core_fee_usd
        - res.flash_fee_usd
        - res.gas_usd
        - res.latency_drag_usd
        - res.leg_risk_usd
    )
    assert res.net_usd == pytest.approx(reconstructed, abs=1e-10)
    assert res.leg_risk_usd == pytest.approx(0.03 * res.unwind_cost_usd, rel=1e-12)

    # Also verify concentrated-liquidity boundary exhaustion rejects with thin_evm_pool
    if pool_type == "concentrated_liquidity":
        huge = arb.evaluate_cross_domain_arb(
            coin="HYPE",
            evm_pool=pool,
            core_l2_levels=[(100.55, 100_000.0)] if side == "buy_evm_sell_core" else [(99.45, 100_000.0)],
            side=side,
            size_usd=10_000_000.0,
            evm_fee_bp=5.0,
            core_fee_bp=arb.HL_PERP_TAKER_BP,
            gas_usd=0.35,
            delay_ms=2_000.0,
            ann_vol=0.75,
            z_adverse=1.0,
        )
        assert huge.accepted is False
        assert "thin_evm_pool" in huge.rejection_reasons


# ---------------------------------------------------------------------------
# 7. Deterministic optimizer optimality & strict cap adherence
# ---------------------------------------------------------------------------
def test_optimizer_matches_closed_form_analytical_optimum() -> None:
    """On a deep flat Core bid, optimal_cross_domain_size must match exact calculus S*."""
    rx, ry = 10_000.0, 1_000_000.0  # spot = 100.0
    pool = arb.EvmPool(coin="HYPE", reserve_base=rx, reserve_quote=ry)
    p_core = 101.20  # +120 bp gross spread
    evm_fee_bp = 10.0
    core_fee_bp = arb.HL_PERP_TAKER_BP
    flash_fee_bp = 1.0
    delay_ms = 2_000.0
    ann_vol = 0.80
    z_adverse = 1.0
    gas_usd = 0.50

    f_evm = evm_fee_bp * 1e-4
    f_core = core_fee_bp * 1e-4
    f_flash = flash_fee_bp * 1e-4
    d_lat = arb.latency_adverse_drag_fraction(delay_ms, ann_vol, z_adverse)
    p_eff = p_core * (1.0 - f_core - d_lat)
    s_analytic = (
        math.sqrt((p_eff * rx * ry * (1.0 - f_evm)) / (1.0 + f_flash)) - ry
    ) / (1.0 - f_evm)

    opt = arb.optimal_cross_domain_size(
        coin="HYPE",
        evm_pool=pool,
        core_l2_levels=[(p_core, 10_000.0)],
        side="buy_evm_sell_core",
        evm_fee_bp=evm_fee_bp,
        core_fee_bp=core_fee_bp,
        gas_usd=gas_usd,
        delay_ms=delay_ms,
        ann_vol=ann_vol,
        z_adverse=z_adverse,
        flash_fee_bp=flash_fee_bp,
        max_notional_usd=100_000.0,
        max_pool_fraction=0.25,
    )
    assert opt.evaluation.accepted is True
    assert opt.optimal_size_usd == pytest.approx(s_analytic, rel=1e-4)
    assert opt.net_usd > 0.0


@pytest.mark.parametrize("side", ["buy_evm_sell_core", "sell_evm_buy_core"])
def test_optimizer_beats_dense_sweep_on_multilevel_l2_and_respects_caps(side: str) -> None:
    pool = arb.EvmPool(coin="HYPE", reserve_base=20_000.0, reserve_quote=2_000_000.0)
    levels = (
        [(100.80, 15.0), (100.55, 25.0), (100.30, 40.0), (100.05, 100.0)]
        if side == "buy_evm_sell_core"
        else [(99.20, 15.0), (99.45, 25.0), (99.70, 40.0), (99.95, 100.0)]
    )

    opt = arb.optimal_cross_domain_size(
        coin="HYPE",
        evm_pool=pool,
        core_l2_levels=levels,
        side=side,
        evm_fee_bp=10.0,
        core_fee_bp=arb.HL_PERP_TAKER_BP,
        gas_usd=0.30,
        delay_ms=1_500.0,
        ann_vol=0.70,
        z_adverse=1.0,
        max_notional_usd=25_000.0,
        max_pool_fraction=0.10,
    )
    assert opt.evaluation.accepted is True
    assert arb.MIN_ORDER_USD <= opt.optimal_size_usd <= opt.effective_cap_usd

    # Dense 500-point brute-force check across [min_order_usd, effective_cap_usd]
    sweep = np.linspace(arb.MIN_ORDER_USD, opt.effective_cap_usd, 500)
    for s in sweep:
        cand = arb.evaluate_cross_domain_arb(
            coin="HYPE",
            evm_pool=pool,
            core_l2_levels=levels,
            side=side,
            size_usd=float(s),
            evm_fee_bp=10.0,
            core_fee_bp=arb.HL_PERP_TAKER_BP,
            gas_usd=0.30,
            delay_ms=1_500.0,
            ann_vol=0.70,
            z_adverse=1.0,
        )
        if cand.accepted:
            assert opt.net_usd >= cand.net_usd - 1e-5

    # Strict notional cap enforcement
    tight_cap = 500.0
    capped = arb.optimal_cross_domain_size(
        coin="HYPE",
        evm_pool=pool,
        core_l2_levels=levels,
        side=side,
        evm_fee_bp=10.0,
        core_fee_bp=arb.HL_PERP_TAKER_BP,
        gas_usd=0.30,
        delay_ms=1_500.0,
        ann_vol=0.70,
        z_adverse=1.0,
        max_notional_usd=tight_cap,
        max_pool_fraction=0.10,
    )
    assert capped.optimal_size_usd <= tight_cap + 1e-9
    assert capped.optimal_size_usd == pytest.approx(tight_cap, rel=1e-4)

    # Unprofitable opportunity returns size 0.0
    flat_levels = [(100.0, 500.0)]
    no_trade = arb.optimal_cross_domain_size(
        coin="HYPE",
        evm_pool=pool,
        core_l2_levels=flat_levels,
        side=side,
        evm_fee_bp=10.0,
        core_fee_bp=arb.HL_PERP_TAKER_BP,
        gas_usd=0.30,
        delay_ms=1_500.0,
        ann_vol=0.70,
        z_adverse=1.0,
    )
    assert no_trade.optimal_size_usd == 0.0
    assert no_trade.evaluation.accepted is False


def test_optimizer_handles_concentrated_liquidity_pool_and_respects_range_cap() -> None:
    cl_pool = arb.EvmPool.from_concentrated_liquidity(
        coin="HYPE",
        spot_price=100.0,
        liquidity=200_000.0,
        price_lower=98.0,
        price_upper=102.0,
    )
    opt = arb.optimal_cross_domain_size(
        coin="HYPE",
        evm_pool=cl_pool,
        core_l2_levels=[(101.0, 2_000.0)],
        side="buy_evm_sell_core",
        evm_fee_bp=5.0,
        core_fee_bp=arb.HL_PERP_TAKER_BP,
        gas_usd=0.25,
        delay_ms=1_500.0,
        ann_vol=0.75,
        z_adverse=1.0,
        max_notional_usd=500_000.0,
        max_pool_fraction=0.50,
    )
    assert opt.evaluation.accepted is True
    assert arb.MIN_ORDER_USD <= opt.optimal_size_usd <= opt.pool_cap_usd + 1e-9
    assert opt.net_usd > 0.0


# ---------------------------------------------------------------------------
# 8. Chronological causality & lookahead perturbation invariance
# ---------------------------------------------------------------------------
def _make_stream(n_events: int = 24, t0: int = 1_760_000_000_000) -> list[arb.CrossDomainEvent]:
    rng = np.random.default_rng(20261122)
    events: list[arb.CrossDomainEvent] = []
    px = 100.0
    for i in range(n_events):
        ts = t0 + i * 2_000
        px *= math.exp(float(rng.normal(0.0, 0.002)))
        # Alternate mild and wide cross-domain dislocations
        basis_bp = float(rng.choice([-45.0, -5.0, 0.0, 8.0, 55.0]))
        evm_px = px * (1.0 - basis_bp * 1e-4)
        rx = 30_000.0
        ry = rx * evm_px
        pool = arb.EvmPool(coin="HYPE", reserve_base=rx, reserve_quote=ry, timestamp_ms=ts - 150)
        bids = (
            (px * 0.9999, 20.0),
            (px * 0.9994, 40.0),
            (px * 0.9985, 80.0),
        )
        asks = (
            (px * 1.0001, 20.0),
            (px * 1.0006, 40.0),
            (px * 1.0015, 80.0),
        )
        events.append(
            arb.CrossDomainEvent(
                timestamp_ms=ts,
                coin="HYPE",
                evm_pool=pool,
                core_bids=bids,
                core_asks=asks,
                evm_quote_ms=ts - 150,
                core_quote_ms=ts - 80,
                gas_usd=0.20 + 0.05 * (i % 3),
            )
        )
    return events


@pytest.mark.parametrize("cutoff", [4, 11, 18])
def test_stream_lookahead_perturbation_invariance(cutoff: int) -> None:
    """Mutating, reordering, or truncating events strictly after `cutoff` must not change steps <= cutoff."""
    base_events = _make_stream(25)
    base_summary = arb.simulate_cross_domain_stream(
        base_events,
        evm_fee_bp=5.0,
        core_fee_bp=arb.HL_PERP_TAKER_BP,
        delay_ms=1_500.0,
        z_adverse=1.0,
        max_quote_age_ms=2_000.0,
    )
    assert base_summary.n_trades > 0

    # Violently perturb everything strictly after `cutoff`
    mutated = list(base_events[: cutoff + 1])
    for j, ev in enumerate(base_events[cutoff + 1 :], start=cutoff + 1):
        wild_px = 777.0 + j * 13.0
        wild_pool = arb.EvmPool(
            coin=ev.coin,
            reserve_base=500.0,
            reserve_quote=500.0 * wild_px,
            timestamp_ms=ev.timestamp_ms - 50,
        )
        mutated.append(
            arb.CrossDomainEvent(
                timestamp_ms=ev.timestamp_ms,
                coin=ev.coin,
                evm_pool=wild_pool,
                core_bids=((wild_px * 1.25, 1_000.0),),
                core_asks=((wild_px * 1.26, 1_000.0),),
                evm_quote_ms=ev.timestamp_ms - 50,
                core_quote_ms=ev.timestamp_ms - 50,
                gas_usd=50.0,
                delay_ms=25_000.0,
            )
        )

    mutated_summary = arb.simulate_cross_domain_stream(
        mutated,
        evm_fee_bp=5.0,
        core_fee_bp=arb.HL_PERP_TAKER_BP,
        delay_ms=1_500.0,
        z_adverse=1.0,
        max_quote_age_ms=2_000.0,
    )
    prefix_summary = arb.simulate_cross_domain_stream(
        base_events[: cutoff + 1],
        evm_fee_bp=5.0,
        core_fee_bp=arb.HL_PERP_TAKER_BP,
        delay_ms=1_500.0,
        z_adverse=1.0,
        max_quote_age_ms=2_000.0,
    )

    assert base_summary.steps[: cutoff + 1] == mutated_summary.steps[: cutoff + 1]
    assert base_summary.steps[: cutoff + 1] == prefix_summary.steps


def test_stream_rejects_out_of_order_stale_and_future_quotes() -> None:
    t0 = 1_760_000_000_000
    pool_ok = arb.EvmPool(coin="HYPE", reserve_base=50_000.0, reserve_quote=5_000_000.0)
    good_bids = ((100.80, 500.0),)
    good_asks = ((100.90, 500.0),)

    events = [
        # 0: fresh valid event -> accepted
        arb.CrossDomainEvent(
            timestamp_ms=t0,
            coin="HYPE",
            evm_pool=pool_ok,
            core_bids=good_bids,
            core_asks=good_asks,
            evm_quote_ms=t0 - 100,
            core_quote_ms=t0 - 50,
        ),
        # 1: out-of-order stream timestamp (regresses before t0) -> rejected
        arb.CrossDomainEvent(
            timestamp_ms=t0 - 500,
            coin="HYPE",
            evm_pool=pool_ok,
            core_bids=good_bids,
            core_asks=good_asks,
            evm_quote_ms=t0 - 600,
            core_quote_ms=t0 - 550,
        ),
        # 2: stale EVM quote beyond max_quote_age_ms (2_000 ms) -> rejected
        arb.CrossDomainEvent(
            timestamp_ms=t0 + 4_000,
            coin="HYPE",
            evm_pool=pool_ok,
            core_bids=good_bids,
            core_asks=good_asks,
            evm_quote_ms=t0 + 500,  # age = 3_500 ms > 2_000 ms
            core_quote_ms=t0 + 3_950,
        ),
        # 3: future-dated Core quote (core_quote_ms > timestamp_ms) -> rejected
        arb.CrossDomainEvent(
            timestamp_ms=t0 + 6_000,
            coin="HYPE",
            evm_pool=pool_ok,
            core_bids=good_bids,
            core_asks=good_asks,
            evm_quote_ms=t0 + 5_900,
            core_quote_ms=t0 + 6_250,  # 250 ms in the future!
        ),
        # 4: out-of-order per-coin quote timestamp (older than step 2's core_quote_ms) -> rejected
        arb.CrossDomainEvent(
            timestamp_ms=t0 + 7_000,
            coin="HYPE",
            evm_pool=pool_ok,
            core_bids=good_bids,
            core_asks=good_asks,
            evm_quote_ms=t0 + 6_900,
            core_quote_ms=t0 + 3_900,  # regressed below t0 + 3_950
        ),
        # 5: fresh chronological event -> accepted cleanly
        arb.CrossDomainEvent(
            timestamp_ms=t0 + 8_000,
            coin="HYPE",
            evm_pool=pool_ok,
            core_bids=good_bids,
            core_asks=good_asks,
            evm_quote_ms=t0 + 7_900,
            core_quote_ms=t0 + 7_950,
        ),
    ]

    summary = arb.simulate_cross_domain_stream(
        events,
        evm_fee_bp=5.0,
        core_fee_bp=arb.HL_PERP_TAKER_BP,
        gas_usd=0.20,
        delay_ms=1_000.0,
        max_quote_age_ms=2_000.0,
    )
    assert summary.n_events == 6
    assert summary.n_trades == 2
    assert summary.steps[0].accepted is True
    assert summary.steps[1].accepted is False and "out_of_order" in summary.steps[1].rejection_reasons
    assert summary.steps[2].accepted is False and "stale_quote" in summary.steps[2].rejection_reasons
    assert summary.steps[3].accepted is False and "future_quote" in summary.steps[3].rejection_reasons
    assert "stale_quote" in summary.steps[3].rejection_reasons
    assert summary.steps[4].accepted is False and "out_of_order" in summary.steps[4].rejection_reasons
    assert summary.steps[5].accepted is True
    assert summary.total_net_usd == pytest.approx(
        summary.steps[0].net_usd + summary.steps[5].net_usd, abs=1e-12
    )


# ---------------------------------------------------------------------------
# 9. AST + regex static safety checks (zero wallet/key/web3/signing/network)
# ---------------------------------------------------------------------------
def test_ast_and_regex_static_safety() -> None:
    source = MODULE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(MODULE_PATH))

    allowed_top_modules = {"__future__", "dataclasses", "math", "typing", "numpy"}
    forbidden_modules = {
        "web3",
        "eth_account",
        "eth_keys",
        "eth_utils",
        "eth_abi",
        "mnemonic",
        "ccxt",
        "hyperliquid",
        "requests",
        "urllib",
        "http",
        "socket",
        "ssl",
        "aiohttp",
        "httpx",
        "websockets",
        "subprocess",
        "cryptography",
        "ecdsa",
        "os",
        "pathlib",
        "shutil",
        "sqlite3",
    }

    imported_top: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_top.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                imported_top.add(node.module.split(".")[0])
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id not in {"eval", "exec", "compile", "__import__", "open"}

    assert imported_top <= allowed_top_modules, (
        f"Unexpected imports in {MODULE_PATH.name}: {imported_top - allowed_top_modules}"
    )
    assert imported_top.isdisjoint(forbidden_modules)

    # Regex static scan over full module source
    forbidden_patterns = [
        r"\bweb3\b",
        r"\beth_account\b",
        r"\beth_keys\b",
        r"\bprivate_key\b",
        r"\bsecret_key\b",
        r"\bseed_phrase\b",
        r"\bmnemonic\b",
        r"\bsign_transaction\b",
        r"\bsign_message\b",
        r"\bAccount\.from_key\b",
        r"\bwallet\b",
        r"0x[0-9a-fA-F]{64}",
        r"https?://",
        r"wss?://",
        r"\bstate/",
        r"\bdata/",
        r"\bHL_EDGE\.md\b",
        r"\btrials\.py\b",
    ]
    for pat in forbidden_patterns:
        assert re.search(pat, source, flags=re.IGNORECASE) is None, (
            f"Forbidden pattern {pat!r} matched in {MODULE_PATH.name}"
        )
