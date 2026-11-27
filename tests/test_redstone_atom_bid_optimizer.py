"""Comprehensive test suite for apex/redstone_atom_bid_optimizer.py (Wave 13-F, Lane A)."""
from __future__ import annotations

import ast
import json
import math
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import pytest

import apex.redstone_atom_bid_optimizer as mod
from apex.redstone_atom_bid_optimizer import (
    ACTION_BID,
    ACTION_SKIP,
    BOND_MAX_HYPE,
    BOND_MIN_HYPE,
    CRASH_DAY_HYPE_MULTIPLIER,
    DEFAULT_BOND_LADDER_HYPE,
    DEFAULT_PROTOCOL_PROFILES,
    EXECUTION_MODE,
    HARD_MAX_BID_SHARE_CEILING,
    HARD_MIN_NET_PROFIT_FLOOR_USD,
    HYPERLEND_V36_PROFILE,
    LIVE_ORDER_CAPABLE,
    MORPHO_BLUE_PROFILE,
    PAPER_SHADOW_ONLY,
    PUBLIC_PGA_BID_SHARE,
    REGIME_CRASH_DAY,
    REGIME_NORMAL,
    REGIME_QUIET,
    SAMPLE_NOW_MS,
    SCHEMA,
    THREE_PLANE_ISOLATED,
    AtomBidOptimizerConfig,
    AuctionOpportunity,
    BondBudgetConfig,
    ProtocolProfile,
    RegimeSpec,
    RivalBidDistribution,
    ThreePlaneIsolationError,
    calibrate_bond_economics,
    causal_auction_digest_series,
    compare_protocol_tiers,
    evaluate_bid_grid,
    evaluate_hype_budget_mismatch,
    expected_net_profit,
    main,
    optimize_atom_bidding,
    prove_causality,
    sample_historical_auctions,
    scrub_hex_identifiers,
    solve_auction_equilibrium,
    verify_optimization_snapshot,
    win_probability,
)
from apex.replay_harness import prove_causality as harness_prove_causality


D = Decimal


# ---------------------------------------------------------------------------
# 1. Paper/shadow & static Lane A safety boundaries
# ---------------------------------------------------------------------------


def test_module_paper_shadow_constants():
    assert PAPER_SHADOW_ONLY is True
    assert LIVE_ORDER_CAPABLE is False
    assert EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert THREE_PLANE_ISOLATED is True
    assert SCHEMA == "apex.redstone_atom_bid_optimizer.v1"


def test_no_live_or_network_imports_in_source():
    src = Path(mod.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    forbidden = {
        "apex.live", "requests", "urllib", "http", "socket", "aiohttp",
        "httpx", "websockets", "web3", "eth_account", "ccxt", "hyperliquid",
        "time", "datetime",
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                assert alias.name not in forbidden and root not in forbidden
                assert not alias.name.startswith("apex.live")
        elif isinstance(node, ast.ImportFrom) and node.module:
            root = node.module.split(".")[0]
            assert node.module not in forbidden and root not in forbidden
            assert not node.module.startswith("apex.live")


# ---------------------------------------------------------------------------
# 2. Rival bid distribution & win_probability exact Decimal CDF
# ---------------------------------------------------------------------------


def test_empirical_hyperevm_incumbent_quantiles():
    dist = RivalBidDistribution.empirical_hyperevm_incumbent()
    assert dist.p50 == D("0.78")
    assert dist.p75 == D("0.84")
    assert dist.p90 == D("0.88")
    assert win_probability(D("0.78"), dist) == D("0.50")
    assert win_probability(D("0.84"), dist) == D("0.75")
    assert win_probability(D("0.88"), dist) == D("0.90")
    assert win_probability(D("0.95"), dist) == D("1")
    assert win_probability(D("1.00"), dist) == D("1")
    assert win_probability(D("0.00"), dist) == D("0")
    assert win_probability(D("0.30"), dist) == D("0")


def test_win_probability_strictly_monotone_across_support():
    dist = RivalBidDistribution.empirical_hyperevm_incumbent()
    shares = [D(i) / D("100") for i in range(55, 96)]
    probs = [win_probability(s, dist) for s in shares]
    for a, b in zip(probs, probs[1:]):
        assert b > a


def test_win_probability_piecewise_linear_interpolation_exact():
    dist = RivalBidDistribution.empirical_hyperevm_incumbent()
    # Midpoint between p50=0.78 (0.50) and p75=0.84 (0.75) is 0.81 -> exact 0.625.
    assert win_probability(D("0.81"), dist) == D("0.625")
    # Midpoint between p75=0.84 (0.75) and p90=0.88 (0.90) is 0.86 -> exact 0.825.
    assert win_probability(D("0.86"), dist) == D("0.825")


def test_rival_dist_from_observed_bids_smooth_and_valid():
    obs = [D("0.74"), D("0.79"), D("0.82"), D("0.85"), D("0.89")]
    dist = RivalBidDistribution.from_observed_bids(obs, prior=RivalBidDistribution(), prior_weight=2)
    assert D("0") <= dist.p0 <= dist.p25 <= dist.p50 <= dist.p75 <= dist.p90 <= dist.p100 <= D("1")
    assert dist.p100 > dist.p0


def test_rival_dist_from_identical_bids_non_degenerate():
    dist = RivalBidDistribution.from_observed_bids([D("0.80"), D("0.80"), D("0.80")], prior=None, prior_weight=0)
    assert dist.p0 == D("0.79")
    assert dist.p100 == D("0.81")
    assert win_probability(D("0.80"), dist) == D("0.50")


@pytest.mark.parametrize(
    "kwargs",
    [
        {"p0": D("0.80"), "p25": D("0.75")},
        {"p50": D("0.86"), "p75": D("0.84")},
        {"p0": D("0.80"), "p25": D("0.80"), "p50": D("0.80"), "p75": D("0.80"), "p90": D("0.80"), "p100": D("0.80")},
        {"p0": D("-0.01")},
        {"p100": D("1.01")},
    ],
)
def test_rival_dist_rejects_invalid_quantiles(kwargs):
    with pytest.raises(ValueError):
        RivalBidDistribution(**kwargs)


# ---------------------------------------------------------------------------
# 3. Exact Decimal auction EV formula & 0%..95% grid equilibrium
# ---------------------------------------------------------------------------


def test_expected_net_profit_exact_formula_zero_revert():
    p_win, net_won, e_net = expected_net_profit(
        bid_share=D("0.81"),
        gross_bonus_usd=D("500"),
        swap_slippage_usd=D("15"),
        base_gas_usd=D("1.50"),
        revert_gas_usd=D("0"),
    )
    assert p_win == D("0.625")
    assert net_won == D("500") * D("0.19") - D("16.50")
    assert net_won == D("78.50")
    assert e_net == D("0.625") * D("78.50")
    assert e_net == D("49.0625")


def test_expected_net_profit_exact_formula_with_revert_gas():
    p_win, net_won, e_net = expected_net_profit(
        bid_share=D("0.78"),
        gross_bonus_usd=D("500"),
        swap_slippage_usd=D("15"),
        base_gas_usd=D("1.50"),
        revert_gas_usd=D("2.00"),
    )
    assert p_win == D("0.50")
    assert net_won == D("93.50")
    assert e_net == D("0.50") * D("93.50") - D("0.50") * D("2.00")
    assert e_net == D("45.75")


def test_30pct_loses_contested_atom_auction_while_optimal_78_to_85_maximizes_net():
    opp = AuctionOpportunity(
        auction_id="contested-morpho-1",
        protocol="morpho_blue",
        gross_bonus_usd=D("500"),
        swap_slippage_usd=D("12.00"),
        base_gas_usd=D("1.50"),
        revert_gas_usd=D("0.00"),
    )
    res = solve_auction_equilibrium(opp)
    assert res.should_bid is True
    assert res.action == ACTION_BID
    assert res.skip_reason is None
    assert res.pga_30pct_win_probability == D("0")
    assert res.pga_30pct_expected_net_usd == D("0")
    assert D("0.78") <= res.optimal_bid_share <= D("0.85")
    assert res.optimal_win_probability > D("0.50")
    assert res.net_profit_if_won_usd >= D("1.00")
    assert res.expected_net_profit_usd > D("45")
    assert res.atom_vs_pga_30pct_ev_uplift_usd == res.expected_net_profit_usd


def test_30pct_has_negative_ev_with_pga_revert_gas():
    opp = AuctionOpportunity(
        auction_id="contested-pga-revert",
        protocol="hyperlend_v3_6",
        gross_bonus_usd=D("600"),
        swap_slippage_usd=D("15.00"),
        base_gas_usd=D("1.50"),
        revert_gas_usd=D("0.75"),
    )
    res = solve_auction_equilibrium(opp)
    assert res.pga_30pct_win_probability == D("0")
    assert res.pga_30pct_expected_net_usd == D("-0.75")
    assert res.should_bid is True
    assert D("0.78") <= res.optimal_bid_share <= D("0.85")
    assert res.atom_vs_pga_30pct_ev_uplift_usd == res.expected_net_profit_usd - D("-0.75")


def test_exact_closed_form_optimum_matches_analytical_calculus():
    # For bonus=2000, costs=20 (c=0.01), revert=0 on [0.78, 0.84]:
    # P(s) = (25/6)*s - 2.75, E[net]/B = P(s)*(0.99 - s) -> peak at s* = 0.825 exactly.
    opp = AuctionOpportunity(
        auction_id="exact-peak-2000",
        protocol="morpho_blue",
        gross_bonus_usd=D("2000"),
        swap_slippage_usd=D("18.50"),
        base_gas_usd=D("1.50"),
        revert_gas_usd=D("0"),
    )
    res = solve_auction_equilibrium(opp)
    assert res.should_bid is True
    assert res.optimal_bid_share == D("0.825")
    assert res.optimal_win_probability == D("0.6875")
    assert res.net_profit_if_won_usd == D("330")
    assert res.expected_net_profit_usd == D("226.875")
    # Every grid point must have E[net] <= exact continuous optimum.
    for pt in res.grid:
        if pt.feasible:
            assert pt.expected_net_profit_usd <= res.expected_net_profit_usd


def test_grid_covers_0_to_95_percent_with_96_points():
    opp = AuctionOpportunity(
        auction_id="grid-check",
        protocol="morpho_blue",
        gross_bonus_usd=D("500"),
        swap_slippage_usd=D("10"),
        base_gas_usd=D("1.50"),
    )
    grid = evaluate_bid_grid(opp)
    assert len(grid) == 96
    assert grid[0].bid_share == D("0.00")
    assert grid[-1].bid_share == D("0.95")
    # Shares above 0.90 must be marked infeasible (hard ceiling <= 0.90).
    for pt in grid:
        if pt.bid_share > D("0.90"):
            assert pt.within_bid_share_cap is False
            assert pt.feasible is False


def test_hard_max_bid_share_ceiling_enforced_when_unconstrained_peak_exceeds_cap():
    # Extreme rival distribution centered around 0.92 with custom cap 0.85.
    aggressive_rivals = RivalBidDistribution(
        p0=D("0.80"), p25=D("0.88"), p50=D("0.92"), p75=D("0.94"), p90=D("0.96"), p100=D("0.98")
    )
    cfg = AtomBidOptimizerConfig(max_bid_share_cap=D("0.85"))
    opp = AuctionOpportunity(
        auction_id="capped-bid",
        protocol="hyperlend_v3_6",
        gross_bonus_usd=D("10000"),
        swap_slippage_usd=D("10"),
        base_gas_usd=D("1.50"),
    )
    res = solve_auction_equilibrium(opp, aggressive_rivals, cfg)
    assert res.should_bid is True
    assert res.optimal_bid_share <= D("0.85")
    assert res.optimal_bid_share == D("0.85")


def test_min_profit_floor_clamps_bid_share_downward():
    # bonus = 50, costs = 12, floor = 5 -> max share = (50 - 12 - 5)/50 = 0.66
    opp = AuctionOpportunity(
        auction_id="floor-clamped",
        protocol="morpho_blue",
        gross_bonus_usd=D("50"),
        swap_slippage_usd=D("10.50"),
        base_gas_usd=D("1.50"),
    )
    cfg = AtomBidOptimizerConfig(min_net_profit_usd=D("5.00"))
    res = solve_auction_equilibrium(opp, config=cfg)
    assert res.should_bid is True
    assert res.max_feasible_bid_share == D("0.66")
    assert res.optimal_bid_share <= D("0.66")
    assert res.net_profit_if_won_usd >= D("5.00")


def test_higher_revert_gas_shifts_optimal_bid_share_upward():
    opp_zero_rev = AuctionOpportunity(
        auction_id="rev-0",
        protocol="morpho_blue",
        gross_bonus_usd=D("500"),
        swap_slippage_usd=D("15"),
        base_gas_usd=D("1.50"),
        revert_gas_usd=D("0"),
    )
    opp_high_rev = AuctionOpportunity(
        auction_id="rev-10",
        protocol="morpho_blue",
        gross_bonus_usd=D("500"),
        swap_slippage_usd=D("15"),
        base_gas_usd=D("1.50"),
        revert_gas_usd=D("10"),
    )
    r0 = solve_auction_equilibrium(opp_zero_rev)
    r1 = solve_auction_equilibrium(opp_high_rev)
    assert r0.should_bid and r1.should_bid
    assert r1.optimal_bid_share > r0.optimal_bid_share
    assert r1.expected_net_profit_usd < r0.expected_net_profit_usd


# ---------------------------------------------------------------------------
# 4. Negative-EV, high-slippage, stale/future telemetry fail-closed skips
# ---------------------------------------------------------------------------


def test_high_slippage_fails_closed_skip():
    opp = AuctionOpportunity(
        auction_id="high-slip-skip",
        protocol="morpho_blue",
        gross_bonus_usd=D("100"),
        swap_slippage_usd=D("99.50"),
        base_gas_usd=D("1.50"),
    )
    res = solve_auction_equilibrium(opp)
    assert res.should_bid is False
    assert res.action == ACTION_SKIP
    assert res.skip_reason == "HIGH_SLIPPAGE_OR_GAS"
    assert res.optimal_bid_share is None
    assert res.optimal_bid_usd is None


def test_below_min_profit_floor_fails_closed_skip():
    opp = AuctionOpportunity(
        auction_id="dust-skip",
        protocol="hyperlend_v3_6",
        gross_bonus_usd=D("10.00"),
        swap_slippage_usd=D("8.00"),
        base_gas_usd=D("1.50"),  # max net at 0% bid = $0.50 < $1.00 floor
    )
    res = solve_auction_equilibrium(opp)
    assert res.should_bid is False
    assert res.action == ACTION_SKIP
    assert res.skip_reason == "BELOW_MIN_PROFIT_FLOOR"
    assert res.optimal_bid_share is None


def test_zero_win_probability_at_max_feasible_share_fails_closed():
    # bonus = 20, costs = 9, floor = 1 -> max feasible share = 0.50 < p0 = 0.55 -> P_win = 0
    opp = AuctionOpportunity(
        auction_id="zero-pwin-skip",
        protocol="morpho_blue",
        gross_bonus_usd=D("20"),
        swap_slippage_usd=D("7.50"),
        base_gas_usd=D("1.50"),
    )
    res = solve_auction_equilibrium(opp)
    assert res.should_bid is False
    assert res.action == ACTION_SKIP
    assert res.skip_reason == "ZERO_WIN_PROBABILITY"
    assert res.max_feasible_bid_share == D("0.50")


def test_negative_ev_due_to_high_revert_gas_fails_closed():
    opp = AuctionOpportunity(
        auction_id="neg-ev-revert",
        protocol="morpho_blue",
        gross_bonus_usd=D("40"),
        swap_slippage_usd=D("10"),
        base_gas_usd=D("2"),
        revert_gas_usd=D("25"),  # even at max feasible share, E[net] < 0
    )
    res = solve_auction_equilibrium(opp)
    assert res.should_bid is False
    assert res.action == ACTION_SKIP
    assert res.skip_reason == "NEGATIVE_EV"


def test_stale_and_future_telemetry_fail_closed():
    opp_stale = AuctionOpportunity(
        auction_id="stale-opp",
        protocol="morpho_blue",
        gross_bonus_usd=D("500"),
        swap_slippage_usd=D("10"),
        base_gas_usd=D("1.50"),
        timestamp_ms=SAMPLE_NOW_MS - 10_000,
    )
    r_stale = solve_auction_equilibrium(opp_stale, now_ms=SAMPLE_NOW_MS)
    assert r_stale.should_bid is False
    assert r_stale.skip_reason == "STALE_TELEMETRY"

    opp_future = AuctionOpportunity(
        auction_id="future-opp",
        protocol="morpho_blue",
        gross_bonus_usd=D("500"),
        swap_slippage_usd=D("10"),
        base_gas_usd=D("1.50"),
        timestamp_ms=SAMPLE_NOW_MS + 1,
    )
    r_future = solve_auction_equilibrium(opp_future, now_ms=SAMPLE_NOW_MS)
    assert r_future.should_bid is False
    assert r_future.skip_reason == "FUTURE_TIMESTAMP"


# ---------------------------------------------------------------------------
# 5. Morpho Blue (80%, $314k/30d) & HyperLend v3.6 (90%, $64k/7d) tier contrast
# ---------------------------------------------------------------------------


def test_protocol_profiles_match_hyperevm_forensics():
    assert MORPHO_BLUE_PROFILE.atom_share == D("0.80")
    assert MORPHO_BLUE_PROFILE.public_remainder_share == D("0.20")
    assert MORPHO_BLUE_PROFILE.historical_bonus_usd == D("314000")
    assert MORPHO_BLUE_PROFILE.historical_window_days == 30
    assert MORPHO_BLUE_PROFILE.flash_fee_bps == D("0")

    assert HYPERLEND_V36_PROFILE.atom_share == D("0.90")
    assert HYPERLEND_V36_PROFILE.public_remainder_share == D("0.10")
    assert HYPERLEND_V36_PROFILE.historical_bonus_usd == D("64000")
    assert HYPERLEND_V36_PROFILE.historical_window_days == 7
    assert HYPERLEND_V36_PROFILE.flash_fee_bps == D("4")


def test_compare_protocol_tiers_atom_decisively_beats_public_pga_30pct():
    comps = compare_protocol_tiers()
    assert len(comps) == 2
    by_id = {c.protocol_id: c for c in comps}

    morpho = by_id["morpho_blue"]
    hl = by_id["hyperlend_v3_6"]

    for comp in (morpho, hl):
        assert comp.public_pga_bid_share == PUBLIC_PGA_BID_SHARE
        assert comp.public_pga_atom_auction_win_prob == D("0")
        assert comp.atom_optimal_bid_share is not None
        assert D("0.70") <= comp.atom_optimal_bid_share <= D("0.90")
        assert comp.atom_expected_daily_net_usd > comp.public_pga_expected_daily_net_usd
        assert comp.daily_net_uplift_usd > D("0")
        assert comp.uplift_multiple is not None and comp.uplift_multiple > D("2")
        with mod.localcontext(mod._CTX):
            assert comp.atom_expected_monthly_net_usd == comp.atom_expected_daily_net_usd * D("30")

    # HyperLend has 90% Atom vs 10% public (9:1 pool ratio), so uplift multiple > Morpho's 4:1 ratio.
    assert hl.uplift_multiple > morpho.uplift_multiple


# ---------------------------------------------------------------------------
# 6. HYPE bond calibration (0.1..5.0 HYPE) & payback days monotonicity
# ---------------------------------------------------------------------------


def test_bond_payback_matrix_covers_all_regimes_and_bond_sizes():
    bcfg = BondBudgetConfig(hype_usd=D("25.00"))
    rows = calibrate_bond_economics(D("100.00"), bcfg)
    assert len(rows) == 3 * len(DEFAULT_BOND_LADDER_HYPE)
    regimes_seen = {r.regime for r in rows}
    assert regimes_seen == {REGIME_QUIET, REGIME_NORMAL, REGIME_CRASH_DAY}
    bonds_seen = {r.bond_hype for r in rows}
    assert min(bonds_seen) == BOND_MIN_HYPE
    assert max(bonds_seen) == BOND_MAX_HYPE


def test_bond_payback_days_strictly_monotone_in_bond_size():
    bcfg = BondBudgetConfig(hype_usd=D("30.00"))
    rows = calibrate_bond_economics(D("250.00"), bcfg)
    for reg_id in (REGIME_QUIET, REGIME_NORMAL, REGIME_CRASH_DAY):
        reg_rows = [r for r in rows if r.regime == reg_id]
        for a, b in zip(reg_rows, reg_rows[1:]):
            assert b.bond_hype > a.bond_hype
            assert b.payback_days_entry_usd > a.payback_days_entry_usd
            assert b.payback_days_regime_usd > a.payback_days_regime_usd


def test_bond_payback_days_strictly_ordered_across_regimes():
    bcfg = BondBudgetConfig(hype_usd=D("25.00"))
    rows = calibrate_bond_economics(D("200.00"), bcfg)
    by_key = {(r.regime, r.bond_hype): r for r in rows}
    for b in DEFAULT_BOND_LADDER_HYPE:
        q = by_key[(REGIME_QUIET, b)]
        n = by_key[(REGIME_NORMAL, b)]
        c = by_key[(REGIME_CRASH_DAY, b)]
        # Crash day (-20% HYPE, 3x volume) pays back fastest; quiet pays back slowest.
        assert c.hype_usd == D("25.00") * CRASH_DAY_HYPE_MULTIPLIER
        assert c.payback_days_entry_usd < n.payback_days_entry_usd < q.payback_days_entry_usd
        assert c.payback_days_regime_usd < c.payback_days_entry_usd
        assert c.payback_days_regime_usd < n.payback_days_regime_usd < q.payback_days_regime_usd


def test_bond_payback_exact_arithmetic():
    bcfg = BondBudgetConfig(hype_usd=D("20.00"), bond_ladder_hype=(D("1.0"), D("5.0")))
    rows = calibrate_bond_economics(D("100.00"), bcfg)
    by_key = {(r.regime, r.bond_hype): r for r in rows}
    normal_1 = by_key[(REGIME_NORMAL, D("1.0"))]
    assert normal_1.bond_cost_entry_usd == D("20.00")
    assert normal_1.daily_expected_net_profit_usd == D("100.00")
    assert normal_1.payback_days_entry_usd == D("0.2")
    assert normal_1.payback_viable is True

    crash_5 = by_key[(REGIME_CRASH_DAY, D("5.0"))]
    assert crash_5.hype_usd == D("16.00")
    assert crash_5.bond_cost_entry_usd == D("100.00")
    assert crash_5.bond_cost_regime_usd == D("80.00")
    assert crash_5.daily_expected_net_profit_usd == D("300.00")
    with mod.localcontext(mod._CTX):
        assert crash_5.payback_days_entry_usd == D("100") / D("300")
        assert crash_5.payback_days_regime_usd == D("80") / D("300")


def test_bond_payback_zero_daily_profit_fails_closed_unviable():
    rows = calibrate_bond_economics(D("0"))
    assert all(r.payback_viable is False for r in rows)
    assert all(r.payback_days_entry_usd is None and r.payback_days_regime_usd is None for r in rows)


# ---------------------------------------------------------------------------
# 7. HYPE-vs-USD budget mismatch (choke detection)
# ---------------------------------------------------------------------------


def test_budget_mismatch_detects_silent_choke():
    # 0.50 HYPE * $25 = $12.50 << $250 priority budget -> CHOKED!
    bcfg = BondBudgetConfig(
        hype_usd=D("25.00"),
        max_daily_gas_hype=D("0.50"),
        max_daily_priority_spend_usd=D("250.00"),
        per_tx_priority_cap_usd=D("100.00"),
    )
    rep = evaluate_hype_budget_mismatch(bcfg)
    assert rep.daily_gas_budget_usd == D("12.50")
    assert rep.mismatch_detected is True
    assert rep.shortfall_usd == D("237.50")
    assert rep.choke_ratio == D("0.05")
    assert rep.effective_daily_spend_cap_usd == D("12.50")
    assert rep.per_tx_cap_choked is True
    assert rep.recommended_min_daily_gas_hype == D("10.000000")
    assert rep.crash_day_hype_usd == D("20.00")
    assert rep.crash_day_daily_gas_budget_usd == D("10.00")
    assert rep.crash_day_mismatch_detected is True
    assert rep.recommended_crash_safe_daily_gas_hype == D("12.500000")
    assert rep.severity == "CHOKED"


def test_budget_mismatch_crash_at_risk_when_spot_ok_but_crash_chokes():
    # 10 HYPE * $25 = $250 (exact spot coverage), but -20% crash -> $200 < $250 -> CRASH_AT_RISK!
    bcfg = BondBudgetConfig(
        hype_usd=D("25.00"),
        max_daily_gas_hype=D("10.00"),
        max_daily_priority_spend_usd=D("250.00"),
        per_tx_priority_cap_usd=D("250.00"),
    )
    rep = evaluate_hype_budget_mismatch(bcfg)
    assert rep.mismatch_detected is False
    assert rep.shortfall_usd == D("0")
    assert rep.crash_day_mismatch_detected is True
    assert rep.crash_day_shortfall_usd == D("50.00")
    assert rep.severity == "CRASH_AT_RISK"


def test_budget_mismatch_healthy_when_crash_safe():
    # 15 HYPE * $25 = $375 spot, $300 crash >= $250 -> HEALTHY!
    bcfg = BondBudgetConfig(
        hype_usd=D("25.00"),
        max_daily_gas_hype=D("15.00"),
        max_daily_priority_spend_usd=D("250.00"),
        per_tx_priority_cap_usd=D("250.00"),
    )
    rep = evaluate_hype_budget_mismatch(bcfg)
    assert rep.mismatch_detected is False
    assert rep.crash_day_mismatch_detected is False
    assert rep.per_tx_cap_choked is False
    assert rep.effective_daily_spend_cap_usd == D("250.00")
    assert rep.severity == "HEALTHY"


def test_budget_mismatch_exact_boundary_equality_not_choked():
    # 12.5 HYPE * $25 = $312.50 spot, 12.5 * $20 = $250.00 crash == $250.00 -> HEALTHY
    bcfg = BondBudgetConfig(
        hype_usd=D("25.00"),
        max_daily_gas_hype=D("12.50"),
        max_daily_priority_spend_usd=D("250.00"),
        per_tx_priority_cap_usd=D("250.00"),
    )
    rep = evaluate_hype_budget_mismatch(bcfg)
    assert rep.mismatch_detected is False
    assert rep.crash_day_mismatch_detected is False
    assert rep.severity == "HEALTHY"


def test_budget_recommended_hype_rounds_up_ceiling():
    # $100 / $30 = 3.3333333... -> ceil to 6 decimals = 3.333334 so hype * price >= target.
    bcfg = BondBudgetConfig(
        hype_usd=D("30.00"),
        max_daily_gas_hype=D("1.00"),
        max_daily_priority_spend_usd=D("100.00"),
    )
    rep = evaluate_hype_budget_mismatch(bcfg)
    assert rep.recommended_min_daily_gas_hype == D("3.333334")
    assert rep.recommended_min_daily_gas_hype * D("30.00") >= D("100.00")


# ---------------------------------------------------------------------------
# 8. Deterministic causality proof (prefix_sha256) & lookahead negative control
# ---------------------------------------------------------------------------


def test_prove_causality_default_sample_passes_all_cuts():
    proof = prove_causality()
    assert proof["passed"] is True
    assert proof["offending_index"] is None
    assert proof["cuts_checked"] == len(sample_historical_auctions()) - 1
    assert len(proof["prefix_sha256"]) == len(sample_historical_auctions()) - 1
    for digest in proof["prefix_sha256"].values():
        assert len(digest) == 64


def test_prove_causality_is_deterministic_across_repeated_runs():
    p1 = prove_causality(seed=42)
    p2 = prove_causality(seed=42)
    assert p1 == p2


def test_causal_digest_series_passes_replay_harness_prove_causality():
    auctions = [
        {
            "auction_id": a.auction_id,
            "protocol": a.protocol,
            "gross_bonus_usd": a.gross_bonus_usd,
            "swap_slippage_usd": a.swap_slippage_usd,
            "base_gas_usd": a.base_gas_usd,
            "revert_gas_usd": a.revert_gas_usd,
            "timestamp_ms": a.timestamp_ms,
            "observed_rival_winning_share": a.observed_rival_winning_share,
        }
        for a in sample_historical_auctions()
    ]
    res = harness_prove_causality(causal_auction_digest_series, auctions, seed=7)
    assert res["passed"] is True
    assert res["offending_index"] is None


def test_prove_causality_negative_control_catches_future_lookahead():
    # Deliberately leaky function: uses the LAST auction's observed rival share for every index!
    def leaky_signal(seq):
        last_bonus = D("0")
        for row in seq:
            b = row.gross_bonus_usd if isinstance(row, AuctionOpportunity) else D(str(row["gross_bonus_usd"]))
            last_bonus = b
        return [last_bonus for _ in seq]

    proof = prove_causality(sample_historical_auctions(), fn=leaky_signal)
    assert proof["passed"] is False
    assert proof["offending_index"] == 0


def test_causal_series_online_update_depends_only_on_strict_past():
    auctions = sample_historical_auctions()
    d_full = causal_auction_digest_series(auctions)
    d_prefix = causal_auction_digest_series(auctions[:4])
    assert d_full[:4] == d_prefix


# ---------------------------------------------------------------------------
# 9. Fail-closed validation: NaN, Inf, bool, negative, out-of-range, forbidden keys
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_val",
    [
        D("NaN"),
        D("sNaN"),
        D("Infinity"),
        D("-Infinity"),
        float("nan"),
        float("inf"),
        float("-inf"),
        "NaN",
        "Infinity",
        "",
        "abc",
        None,
        True,
        False,
    ],
)
def test_win_probability_rejects_non_finite_and_invalid_types(bad_val):
    with pytest.raises(ValueError):
        win_probability(bad_val)


@pytest.mark.parametrize("bad_share", [D("-0.0001"), D("-1"), D("1.0001"), D("2.5")])
def test_win_probability_rejects_out_of_range_bid_share(bad_share):
    with pytest.raises(ValueError):
        win_probability(bad_share)


@pytest.mark.parametrize(
    "field,val",
    [
        ("gross_bonus_usd", D("0")),
        ("gross_bonus_usd", D("-100")),
        ("gross_bonus_usd", D("NaN")),
        ("gross_bonus_usd", D("Infinity")),
        ("swap_slippage_usd", D("-0.01")),
        ("swap_slippage_usd", D("NaN")),
        ("base_gas_usd", D("-1")),
        ("base_gas_usd", D("Infinity")),
        ("revert_gas_usd", D("-0.5")),
        ("timestamp_ms", -1),
        ("timestamp_ms", True),
        ("observed_rival_winning_share", D("1.05")),
        ("observed_rival_winning_share", D("-0.1")),
    ],
)
def test_auction_opportunity_rejects_invalid_inputs(field, val):
    base = dict(
        auction_id="valid-01",
        protocol="morpho_blue",
        gross_bonus_usd=D("500"),
        swap_slippage_usd=D("10"),
        base_gas_usd=D("1.50"),
        revert_gas_usd=D("0"),
        timestamp_ms=SAMPLE_NOW_MS,
        observed_rival_winning_share=D("0.80"),
    )
    base[field] = val
    with pytest.raises(ValueError):
        AuctionOpportunity(**base)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"min_net_profit_usd": D("0.99")},
        {"min_net_profit_usd": D("0")},
        {"min_net_profit_usd": D("-5")},
        {"min_net_profit_usd": D("NaN")},
        {"max_bid_share_cap": D("0.91")},
        {"max_bid_share_cap": D("0")},
        {"max_bid_share_cap": D("1.0")},
        {"public_pga_bid_share": D("-0.1")},
        {"public_pga_bid_share": D("1.1")},
        {"grid_min_share": D("0.95"), "grid_max_share": D("0.95")},
        {"grid_step": D("0")},
        {"grid_step": D("-0.01")},
        {"grid_step": D("0.25")},
        {"max_telemetry_age_ms": -1},
        {"max_telemetry_age_ms": False},
    ],
)
def test_optimizer_config_enforces_hard_bounds(kwargs):
    with pytest.raises(ValueError):
        AtomBidOptimizerConfig(**kwargs)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"hype_usd": D("0")},
        {"hype_usd": D("-25")},
        {"hype_usd": D("NaN")},
        {"bond_ladder_hype": ()},
        {"bond_ladder_hype": (D("0.05"),)},
        {"bond_ladder_hype": (D("5.1"),)},
        {"bond_ladder_hype": (D("1.0"), D("0.5"))},
        {"bond_ladder_hype": (D("1.0"), D("1.0"))},
        {"max_daily_gas_hype": D("-0.1")},
        {"max_daily_priority_spend_usd": D("-1")},
        {"per_tx_priority_cap_usd": D("-1")},
    ],
)
def test_bond_budget_config_rejects_invalid_inputs(kwargs):
    with pytest.raises(ValueError):
        BondBudgetConfig(**kwargs)


@pytest.mark.parametrize("bad_key", ["private_key", "api_key", "customer_id", "customer_email", "solverKey", "mnemonic"])
def test_three_plane_isolation_rejects_forbidden_keys(bad_key):
    payload = {
        "auction_id": "forbid-01",
        "protocol": "morpho_blue",
        "gross_bonus_usd": "500",
        "swap_slippage_usd": "10",
        "base_gas_usd": "1.50",
        bad_key: "redacted-test-value",
    }
    with pytest.raises(ThreePlaneIsolationError):
        optimize_atom_bidding([payload])


def test_scrub_hex_identifiers_masks_addresses_and_hashes():
    addr = "0x" + "ab" * 20
    txh = "0x" + "cd" * 32
    scrubbed = scrub_hex_identifiers(f"pool={addr} tx={txh}")
    assert addr not in scrubbed
    assert txh not in scrubbed
    assert "[redacted]-" in scrubbed
    assert "[redacted64]-" in scrubbed


# ---------------------------------------------------------------------------
# 10. End-to-end snapshot, tamper detection, determinism & CLI JSON verification
# ---------------------------------------------------------------------------


def test_optimize_atom_bidding_end_to_end_and_snapshot_verification():
    snap = optimize_atom_bidding()
    assert verify_optimization_snapshot(snap) is True
    assert snap["paper_shadow_only"] is True
    assert snap["live_order_capable"] is False
    assert snap["summary"]["bid_count"] == 7
    assert snap["summary"]["skip_count"] == 1
    assert snap["summary"]["budget_mismatch_detected"] is True
    assert snap["summary"]["budget_severity"] == "CHOKED"
    assert snap["summary"]["causality_passed"] is True
    assert len(snap["protocol_comparisons"]) == 2
    assert len(snap["bond_payback_matrix"]) == 3 * len(DEFAULT_BOND_LADDER_HYPE)


def test_verify_optimization_snapshot_detects_tampering():
    snap = optimize_atom_bidding()
    assert verify_optimization_snapshot(snap) is True

    tampered = json.loads(json.dumps(snap))
    tampered["summary"]["bid_count"] = 999
    assert verify_optimization_snapshot(tampered) is False

    tampered_flag = json.loads(json.dumps(snap))
    tampered_flag["live_order_capable"] = True
    assert verify_optimization_snapshot(tampered_flag) is False


def test_optimize_atom_bidding_is_byte_for_byte_deterministic():
    s1 = optimize_atom_bidding()
    s2 = optimize_atom_bidding()
    assert s1["content_sha256"] == s2["content_sha256"]
    assert s1 == s2


def test_cli_offline_sample_writes_valid_verified_json(tmp_path: Path, capsys):
    out_file = tmp_path / "nested" / "redstone_atom_bid_optimizer.json"
    rc = main(["--offline-sample", "--out", str(out_file)])
    assert rc == 0
    assert out_file.is_file()

    stdout_data = json.loads(capsys.readouterr().out)
    disk_data = json.loads(out_file.read_text(encoding="utf-8"))
    assert verify_optimization_snapshot(disk_data) is True
    assert stdout_data["content_sha256"] == disk_data["content_sha256"]
    assert stdout_data["schema"] == SCHEMA
    assert disk_data["paper_shadow_only"] is True
    assert disk_data["live_order_capable"] is False
    assert disk_data["budget_mismatch"]["mismatch_detected"] is True


def test_cli_custom_healthy_budget_flags(tmp_path: Path, capsys):
    out_file = tmp_path / "healthy.json"
    rc = main([
        "--offline-sample",
        "--out",
        str(out_file),
        "--hype-usd",
        "25.00",
        "--max-daily-gas-hype",
        "15.00",
        "--max-daily-priority-spend-usd",
        "250.00",
    ])
    assert rc == 0
    _ = capsys.readouterr()
    disk_data = json.loads(out_file.read_text(encoding="utf-8"))
    assert verify_optimization_snapshot(disk_data) is True
    assert disk_data["budget_mismatch"]["mismatch_detected"] is False
    assert disk_data["budget_mismatch"]["severity"] == "HEALTHY"


def test_cli_module_invocation_via_subprocess(tmp_path: Path):
    out_file = tmp_path / "subproc_out.json"
    proc = subprocess.run(
        [sys.executable, "-X", "specialize=0", "-m", "apex.redstone_atom_bid_optimizer", "--offline-sample", "--out", str(out_file)],
        capture_output=True,
        text=True,
        check=True,
    )
    summary = json.loads(proc.stdout)
    disk = json.loads(out_file.read_text(encoding="utf-8"))
    assert summary["content_sha256"] == disk["content_sha256"]
    assert verify_optimization_snapshot(disk) is True


def test_protocol_profile_and_regime_validation_errors():
    with pytest.raises(ValueError):
        ProtocolProfile(
            protocol_id="bad proto!",
            display_name="Bad",
            atom_share=D("0.8"),
            historical_bonus_usd=D("100"),
            historical_window_days=30,
            flash_fee_bps=D("0"),
            typical_bonus_per_auction_usd=D("100"),
            typical_swap_slippage_usd=D("1"),
            typical_base_gas_usd=D("1"),
        )
    with pytest.raises(ValueError):
        ProtocolProfile(
            protocol_id="ok_proto",
            display_name="Bad Bonus",
            atom_share=D("0.8"),
            historical_bonus_usd=D("-100"),
            historical_window_days=30,
            flash_fee_bps=D("0"),
            typical_bonus_per_auction_usd=D("100"),
            typical_swap_slippage_usd=D("1"),
            typical_base_gas_usd=D("1"),
        )
    with pytest.raises(ValueError):
        RegimeSpec(
            regime_id="bad_regime",
            hype_price_multiplier=D("0"),
            volume_multiplier=D("1"),
            description="Zero HYPE price must fail",
        )
    with pytest.raises(ValueError):
        RegimeSpec(
            regime_id="neg_vol",
            hype_price_multiplier=D("1"),
            volume_multiplier=D("-0.5"),
            description="Negative volume must fail",
        )


def test_expected_net_profit_rejects_negative_and_zero_bonus():
    with pytest.raises(ValueError):
        expected_net_profit(D("0.8"), D("0"), D("1"), D("1"))
    with pytest.raises(ValueError):
        expected_net_profit(D("0.8"), D("-50"), D("1"), D("1"))
    with pytest.raises(ValueError):
        expected_net_profit(D("0.8"), D("500"), D("-1"), D("1"))
    with pytest.raises(ValueError):
        expected_net_profit(D("0.8"), D("500"), D("1"), D("-1"))
    with pytest.raises(ValueError):
        expected_net_profit(D("0.8"), D("500"), D("1"), D("1"), D("-0.1"))


def test_prove_causality_rejects_too_few_rows():
    with pytest.raises(ValueError):
        prove_causality([sample_historical_auctions()[0]])


def test_calibrate_bond_economics_rejects_negative_daily_net():
    with pytest.raises(ValueError):
        calibrate_bond_economics(D("-1"))
