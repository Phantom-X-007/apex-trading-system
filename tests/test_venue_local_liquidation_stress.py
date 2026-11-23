"""Comprehensive institutional unit & property tests for APEX Wave 16A Engine #2:
Multi-Venue Independent-Price Liquidation, Margin-Bracket & ADL Crisis Stress Engine.
"""
from __future__ import annotations

import ast
from decimal import Decimal
import json
import math
from pathlib import Path
import pytest

from apex import adl as apex_adl
from apex.risk import venue_local_liquidation_stress as vlls
from apex.risk.venue_local_liquidation_stress import (
    ADL_HIGH,
    ADL_WATCH,
    BRACKET_SCHEDULE_VERIFIED,
    DEFAULT_AUM_LADDER_USD,
    EXECUTION_MODE,
    FEE_SCHEDULE_VERIFIED,
    LIVE_ORDER_CAPABLE,
    MANDATORY_7_CRISIS_IDS,
    PAPER_SHADOW_ONLY,
    SUPPORTED_VENUES,
    build_default_delta_neutral_book,
    build_venue_liquidation_stress_summary,
    compute_adl_queue_index,
    compute_tiered_margin_requirement,
    evaluate_venue_local_liquidation_step,
    find_safe_max_venue_leverage,
    simulate_independent_price_7_crises,
    to_strict_json,
)


# ---------------------------------------------------------------------------
# 1. Core Proof #1: 0% Global-Price Delta-Neutral Book Liquidates Locally
#    Under Independent Venue Mark/Index Basis Divergence (+250 bp vs -250 bp)
# ---------------------------------------------------------------------------

def test_delta_neutral_zero_global_pnl_liquidates_locally_under_basis_divergence():
    """Prove that a delta-neutral book with 0.00% global-price PnL CAN liquidate locally
    when Venue A (short) trades +250 bp rich vs Venue B (long) trading -250 bp cheap,
    and that the engine catches the local liquidation, adverse exit slippage, and
    stranded naked residual delta on the surviving venue."""
    # Exact 0.00% delta-neutral $10M cross-venue book ($1.8M total equity = $900k per venue):
    #   Venue A (hyperliquid): Short $10,000,000 BTC-PERP (collateral $900,000; Tier 3/4 MMR ~6.73%+)
    #   Venue B (binance):     Long  $10,000,000 BTC-PERP (collateral $900,000)
    # Global BTC price move = 0.00% => naive single-price PnL is literally $0.00 (0.00%)!
    venue_states = {
        "hyperliquid": {
            "venue": "hyperliquid",
            "asset": "BTC",
            "side": "short",
            "collateral_usd": Decimal("900000.00"),
            "signed_notional_usd": Decimal("-10000000.00"),
            "entry_price": Decimal("100000.00"),
        },
        "binance": {
            "venue": "binance",
            "asset": "BTC",
            "side": "long",
            "collateral_usd": Decimal("900000.00"),
            "signed_notional_usd": Decimal("10000000.00"),
            "entry_price": Decimal("100000.00"),
        },
    }

    # Verify global-price PnL is strictly $0.00 (0% global price move + 0 net delta)
    naive_global_pnl = sum(st["signed_notional_usd"] * Decimal("0.0") for st in venue_states.values())
    assert naive_global_pnl == Decimal("0.00")
    assert sum(st["signed_notional_usd"] for st in venue_states.values()) == Decimal("0.00")

    # Apply 0% global shock with +250 bp mark premium on Venue A (short) vs -250 bp discount on Venue B (long)
    shocks = {
        "hyperliquid": {
            "global_price_shock_pct": Decimal("0.0"),
            "mark_basis_divergence_bp": Decimal("250"),
            "index_basis_divergence_bp": Decimal("40"),
            "slippage_multiplier": Decimal("6.0"),
            "funding_rate_hourly": Decimal("0.0"),
            "horizon_hours": Decimal("24"),
        },
        "binance": {
            "global_price_shock_pct": Decimal("0.0"),
            "mark_basis_divergence_bp": Decimal("-250"),
            "index_basis_divergence_bp": Decimal("-30"),
            "slippage_multiplier": Decimal("5.0"),
            "funding_rate_hourly": Decimal("0.0"),
            "horizon_hours": Decimal("24"),
        },
    }

    res = evaluate_venue_local_liquidation_step(venue_states, shocks)

    # Engine MUST catch Venue A's local liquidation despite 0% global price move!
    assert res["initial_net_delta_usd"] == 0.0
    assert res["cross_venue_basis_spread_bp"] == 500.0
    assert res["any_venue_liquidated"] is True
    assert "hyperliquid" in res["liquidated_venues"]
    assert res["book_survived"] is False

    hl = res["venues"]["hyperliquid"]
    bn = res["venues"]["binance"]

    # Independent mark prices diverged symmetrically (+250 bp vs -250 bp)
    assert hl["mark_price"] == 102500.0
    assert bn["mark_price"] == 97500.0
    assert hl["mark_to_index_basis_bp"] == 210.0
    assert bn["mark_to_index_basis_bp"] == -220.0

    # Both venues suffered -$250,000 adverse local mark PnL simultaneously!
    assert Decimal(hl["mark_pnl_usd_exact"]) == Decimal("-250000.00")
    assert Decimal(bn["mark_pnl_usd_exact"]) == Decimal("-250000.00")

    # Hyperliquid equity dropped to $650,000 while Tier-4 stepped MM at $10.25M jumped to $703,750 => LIQUIDATED!
    assert Decimal(hl["equity_pre_liq_usd_exact"]) == Decimal("650000.00")
    assert Decimal(hl["maintenance_margin_usd_exact"]) == Decimal("703750.00")
    assert hl["liquidated"] is True
    # No mid fill: forced liquidation incurs positive adverse crisis exit cost & worse exit price for short
    assert hl["crisis_exit_price"] > hl["mark_price"]
    assert Decimal(hl["forced_liquidation_loss_usd_exact"]) > Decimal("0.00")

    # Binance survived locally, leaving the entire Binance long leg stranded naked!
    assert bn["liquidated"] is False
    assert Decimal(res["naked_residual_delta_usd_exact"]) == Decimal("9750000.00")
    assert res["conservation_check"]["exact"] is True


def test_future_funding_rebates_cannot_resurrect_intraday_wick_liquidation():
    """Fail-closed intraday wick guard: a long liquidated by an immediate -45% crash wick
    cannot be rescued by 24h of future negative-funding rebates that only accrue post-liquidation."""
    venue_states = {
        "binance": {
            "venue": "binance",
            "side": "long",
            "collateral_usd": Decimal("100000.00"),
            "signed_notional_usd": Decimal("220000.00"),  # -45% wick => -$99k => $1k <= $1,210 MM!
            "entry_price": Decimal("100000.00"),
        }
    }
    shocks = {
        "binance": {
            "global_price_shock_pct": Decimal("-0.45"),
            "funding_rate_hourly": Decimal("-0.0025"),  # Would pay +$13,200 over 24h if not liquidated!
            "horizon_hours": Decimal("24"),
            "slippage_multiplier": Decimal("8.0"),
        }
    }
    res = evaluate_venue_local_liquidation_step(venue_states, shocks)
    bn = res["venues"]["binance"]
    assert bn["liquidated"] is True
    assert Decimal(bn["funding_pnl_usd_exact"]) == Decimal("0.00")
    assert bn["funding_settlements_charged"] == 0
    assert res["conservation_check"]["exact"] is True


# ---------------------------------------------------------------------------
# 2. Core Proof #2: Tiered Margin-Bracket Monotonicity & Exact Decimal Math
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("venue", SUPPORTED_VENUES)
def test_tiered_margin_bracket_monotonicity_and_exact_conservation(venue: str):
    """For every venue, $50M notional must require strictly higher effective MMR% and
    strictly lower max leverage than $200k, with continuous stepped-tier conservation."""
    probes = [
        Decimal("0.00"),
        Decimal("200000.00"),
        Decimal("500000.00"),
        Decimal("1000000.00"),
        Decimal("2000000.00"),
        Decimal("10000000.00"),
        Decimal("50000000.00"),
        Decimal("75000000.00"),
    ]
    results = [compute_tiered_margin_requirement(venue, n) for n in probes]

    # Zero notional produces $0.00 IM/MM
    assert Decimal(results[0]["maintenance_margin_usd_exact"]) == Decimal("0.00")
    assert Decimal(results[0]["initial_margin_usd_exact"]) == Decimal("0.00")

    # Strictly increasing MM/IM dollars across strictly increasing positive notionals
    for prev, curr in zip(results[:-1], results[1:]):
        assert Decimal(curr["maintenance_margin_usd_exact"]) > Decimal(prev["maintenance_margin_usd_exact"])
        assert Decimal(curr["initial_margin_usd_exact"]) > Decimal(prev["initial_margin_usd_exact"])
        assert Decimal(curr["initial_margin_usd_exact"]) > Decimal(curr["maintenance_margin_usd_exact"])
        # Non-decreasing effective MMR and non-increasing max leverage
        assert Decimal(curr["effective_mmr_exact"]) >= Decimal(prev["effective_mmr_exact"])
        assert Decimal(curr["effective_max_leverage_exact"]) <= Decimal(prev["effective_max_leverage_exact"])

    # Mandatory strict scaling proof: $50M strictly higher effective MMR than $200k
    r_200k = compute_tiered_margin_requirement(venue, Decimal("200000.00"))
    r_50m = compute_tiered_margin_requirement(venue, Decimal("50000000.00"))
    assert Decimal(r_50m["effective_mmr_exact"]) > Decimal(r_200k["effective_mmr_exact"])
    assert Decimal(r_50m["effective_imr_exact"]) > Decimal(r_200k["effective_imr_exact"])
    assert Decimal(r_50m["effective_max_leverage_exact"]) < Decimal(r_200k["effective_max_leverage_exact"])
    assert r_200k["active_tier"] == 1
    assert r_50m["active_tier"] == 4

    # Exact stepped tier-slice conservation: sum(tier_mm) == total_mm and sum(tier_im) == total_im
    for r in results[1:]:
        sum_mm = sum((Decimal(t["tier_mm_usd_exact"]) for t in r["bracket_breakdown"]), Decimal("0.00"))
        sum_im = sum((Decimal(t["tier_im_usd_exact"]) for t in r["bracket_breakdown"]), Decimal("0.00"))
        sum_slices = sum((Decimal(t["slice_notional_usd_exact"]) for t in r["bracket_breakdown"]), Decimal("0.00"))
        assert sum_mm == Decimal(r["maintenance_margin_usd_exact"])
        assert sum_im == Decimal(r["initial_margin_usd_exact"])
        assert sum_slices == Decimal(r["notional_usd_exact"])

    # Continuity check across tier boundary ($500,000.00 -> $500,000.01 has no cliff jump)
    below = compute_tiered_margin_requirement(venue, Decimal("500000.00"))
    above = compute_tiered_margin_requirement(venue, Decimal("500000.01"))
    diff = Decimal(above["maintenance_margin_usd_exact"]) - Decimal(below["maintenance_margin_usd_exact"])
    assert Decimal("0.00") <= diff <= Decimal("0.01")


# ---------------------------------------------------------------------------
# 3. Core Proof #3: Hyperliquid ADL Queue Formula Parity & Forced Clip Test
# ---------------------------------------------------------------------------

def test_adl_formula_matches_apex_adl_module_for_long_and_short():
    """Exact Decimal ADL sorting index must match apex/adl.py verified formula."""
    # Profitable long: mark = 135k, entry = 100k, notional = 540k, acct = 240k
    res_long = compute_adl_queue_index(
        mark_price=Decimal("135000"),
        entry_price=Decimal("100000"),
        notional_usd=Decimal("540000"),
        account_value_usd=Decimal("240000"),
        unrealized_pnl_usd=Decimal("140000"),
        side="long",
    )
    ref_long = apex_adl.adl_priority(135000.0, 100000.0, 540000.0, 240000.0, upnl=140000.0, side="long")
    assert math.isclose(res_long["adl_index"], ref_long, rel_tol=1e-4, abs_tol=1e-4)
    assert res_long["adl_band"] == "HIGH"  # 1.35 * 2.25 = 3.0375 >= 3.0

    # Profitable short: mark = 80k, entry = 100k, notional = 400k, acct = 160k
    res_short = compute_adl_queue_index(
        mark_price=Decimal("80000"),
        entry_price=Decimal("100000"),
        notional_usd=Decimal("400000"),
        account_value_usd=Decimal("160000"),
        unrealized_pnl_usd=Decimal("100000"),
        side="short",
    )
    ref_short = apex_adl.adl_priority(80000.0, 100000.0, 400000.0, 160000.0, upnl=100000.0, side="short")
    assert math.isclose(res_short["adl_index"], ref_short, rel_tol=1e-4, abs_tol=1e-4)
    assert res_short["adl_band"] == "HIGH"  # 1.25 * 2.50 = 3.1250 >= 3.0

    # WATCH band check (1.5 <= score < 3.0)
    res_watch = compute_adl_queue_index(
        mark_price=Decimal("110000"),
        entry_price=Decimal("100000"),
        notional_usd=Decimal("220000"),
        account_value_usd=Decimal("120000"),
        unrealized_pnl_usd=Decimal("20000"),
        side="long",
    )
    assert Decimal("1.5") <= Decimal(res_watch["adl_index_exact"]) < Decimal("3.0")
    assert res_watch["adl_band"] == "WATCH"

    # Losing position has strictly 0.0 ADL index
    res_loss = compute_adl_queue_index(
        mark_price=Decimal("90000"),
        entry_price=Decimal("100000"),
        notional_usd=Decimal("360000"),
        account_value_usd=Decimal("60000"),
        unrealized_pnl_usd=Decimal("-40000"),
        side="long",
    )
    assert Decimal(res_loss["adl_index_exact"]) == Decimal("0.0000")
    assert res_loss["adl_band"] == "LOW"


def test_hyperliquid_adl_trigger_clips_winning_leg_and_strands_opposite_venue():
    """When Hyperliquid winning leg reaches adl_index >= 3.0, engine forcibly clips the winning
    leg, reports exact naked residual delta on the opposite venue, and charges post-ADL
    unhedged continuation + crisis exit loss to the stranded venue."""
    # Short $500k on Hyperliquid (collateral $100k, 5x), Long $500k on Binance (collateral $250k, 2x)
    # BTC drops -10%: HL short profits +$50k (equity=$150k, notional=$450k, gain=1/0.9=1.1111,
    # size/eq=3.0 => adl_index = 3.3333 >= 3.0 => HIGH ADL TRIGGER!)
    # Binance long loses -$50k (equity=$200k, survives primary step, then gets STRANDED NAKED!)
    venue_states = [
        {
            "venue": "hyperliquid",
            "side": "short",
            "collateral_usd": Decimal("100000.00"),
            "signed_notional_usd": Decimal("-500000.00"),
            "entry_price": Decimal("100000.00"),
        },
        {
            "venue": "binance",
            "side": "long",
            "collateral_usd": Decimal("250000.00"),
            "signed_notional_usd": Decimal("500000.00"),
            "entry_price": Decimal("100000.00"),
        },
    ]
    shocks = {
        "hyperliquid": {
            "global_price_shock_pct": Decimal("-0.10"),
            "mark_basis_divergence_bp": Decimal("0"),
            "index_basis_divergence_bp": Decimal("0"),
            "slippage_multiplier": Decimal("8.0"),
            "funding_rate_hourly": Decimal("0"),
            "horizon_hours": Decimal("12"),
            "adl_queue_active": True,
            "adl_clip_fraction": Decimal("1.0"),
            "post_adl_adverse_move_bp": Decimal("500"),
        },
        "binance": {
            "global_price_shock_pct": Decimal("-0.10"),
            "mark_basis_divergence_bp": Decimal("0"),
            "index_basis_divergence_bp": Decimal("0"),
            "slippage_multiplier": Decimal("5.0"),
            "funding_rate_hourly": Decimal("0"),
            "horizon_hours": Decimal("12"),
            "adl_queue_active": False,
        },
    }

    res = evaluate_venue_local_liquidation_step(venue_states, shocks)
    hl = res["venues"]["hyperliquid"]
    bn = res["venues"]["binance"]

    assert res["any_venue_liquidated"] is False
    assert res["any_adl_triggered"] is True
    assert res["adl_triggered_venues"] == ["hyperliquid"]
    assert hl["adl_triggered"] is True
    assert hl["adl_band"] == "HIGH"
    assert Decimal(hl["adl_index_exact"]) == Decimal("3.3333")
    assert Decimal(hl["adl_clipped_notional_usd_exact"]) == Decimal("450000.00")
    assert Decimal(hl["remaining_signed_notional_usd_exact"]) == Decimal("0.00")

    # Opposite venue (Binance) is now stranded naked with +$450,000 unhedged long delta!
    assert res["stranded_venues"] == ["binance"]
    assert Decimal(res["naked_residual_delta_usd_exact"]) == Decimal("450000.00")
    assert Decimal(res["adl_induced_naked_notional_usd_exact"]) == Decimal("450000.00")
    assert Decimal(bn["stranded_by_adl_notional_usd_exact"]) == Decimal("450000.00")
    assert Decimal(bn["adl_unhedged_loss_usd_exact"]) > Decimal("20000.00")
    assert Decimal(res["adl_unhedged_loss_usd_exact"]) == Decimal(bn["adl_unhedged_loss_usd_exact"])
    assert res["conservation_check"]["exact"] is True


def test_adl_stranded_loss_can_trigger_secondary_liquidation_on_opposite_venue():
    """Verify secondary liquidation triggers when post-ADL unhedged continuation overwhelms
    the stranded opposite venue's remaining margin buffer."""
    venue_states = {
        "hyperliquid": {
            "venue": "hyperliquid",
            "side": "short",
            "collateral_usd": Decimal("100000.00"),
            "signed_notional_usd": Decimal("-500000.00"),
            "entry_price": Decimal("100000.00"),
        },
        "binance": {
            "venue": "binance",
            "side": "long",
            "collateral_usd": Decimal("68000.00"),  # Survives -10% (-$50k => $18k > $4.5k MM), then dies on ADL continuation!
            "signed_notional_usd": Decimal("500000.00"),
            "entry_price": Decimal("100000.00"),
        },
    }
    shocks = {
        "hyperliquid": {
            "global_price_shock_pct": Decimal("-0.10"),
            "adl_queue_active": True,
            "adl_clip_fraction": Decimal("1.0"),
            "post_adl_adverse_move_bp": Decimal("500"),
        },
        "binance": {
            "global_price_shock_pct": Decimal("-0.10"),
            "slippage_multiplier": Decimal("5.0"),
            "adl_queue_active": False,
        },
    }
    res = evaluate_venue_local_liquidation_step(venue_states, shocks)
    assert res["any_venue_liquidated"] is False
    assert res["any_adl_triggered"] is True
    assert res["any_secondary_liquidation"] is True
    assert res["secondary_liquidation_venues"] == ["binance"]
    assert res["venues"]["binance"]["secondary_liquidation_after_adl"] is True
    assert res["book_survived"] is False
    assert res["conservation_check"]["exact"] is True


# ---------------------------------------------------------------------------
# 4. Core Proof #4: 7-Crisis Single-Price vs Independent-Price & AUM Ladder
# ---------------------------------------------------------------------------

def test_7_crises_expose_hidden_liquidations_and_adl_missed_by_naive_model():
    """All 7 mandatory crypto crises execute side-by-side (naive vs independent-price),
    exposing hidden local liquidations, funding-clock divergence, USDC depeg asymmetry,
    and Hyperliquid ADL triggers missed by single-price stress."""
    report = simulate_independent_price_7_crises(starting_capital_usd=200_000.0, venue_leverage=4.0)

    assert report["mandatory_crises_count"] == 7
    assert tuple(report["crises"].keys()) == MANDATORY_7_CRISIS_IDS
    assert report["all_conservation_exact"] is True

    # Naive single-price model severely overestimates survival vs independent-price engine
    assert report["naive_crises_survived"] > report["independent_crises_survived"]
    assert len(report["hidden_liquidation_crises"]) >= 4
    assert "black_thursday_2020" in report["hidden_liquidation_crises"]
    assert "hl_adl_cascade_2025" in report["adl_triggered_crises"]
    assert "usdc_depeg_2023" in report["adl_triggered_crises"]

    # Check Black Thursday: naive price PnL is literally $0.00 on delta-neutral book, yet longs liquidate locally!
    bt = report["crises"]["black_thursday_2020"]
    assert bt["single_price_naive"]["global_price_pnl_usd"] == 0.0
    assert bt["single_price_naive"]["liquidated"] is False
    assert bt["independent_price_stress"]["any_venue_liquidated"] is True
    assert bt["blind_spot_delta"]["hidden_local_liquidation_detected"] is True
    assert bt["blind_spot_delta"]["missed_by_naive_model"] is True

    # Check USDC Depeg 2023: USDC-margined venues (hyperliquid, deribit) take 13% haircut; USDT venues take $0
    usdc = report["crises"]["usdc_depeg_2023"]["independent_price_stress"]["venues"]
    assert Decimal(usdc["hyperliquid"]["collateral_haircut_usd_exact"]) > Decimal("0.00")
    assert Decimal(usdc["deribit"]["collateral_haircut_usd_exact"]) > Decimal("0.00")
    assert Decimal(usdc["binance"]["collateral_haircut_usd_exact"]) == Decimal("0.00")
    assert Decimal(usdc["bybit"]["collateral_haircut_usd_exact"]) == Decimal("0.00")
    assert Decimal(usdc["okx"]["collateral_haircut_usd_exact"]) == Decimal("0.00")

    # Check HL ADL Cascade 2025: 18h horizon charges 18 hourly settlements on HL vs 2 8h settlements on Binance!
    hl_adl = report["crises"]["hl_adl_cascade_2025"]["independent_price_stress"]
    assert hl_adl["venues"]["hyperliquid"]["funding_settlements_charged"] == 18
    assert hl_adl["venues"]["binance"]["funding_settlements_charged"] == 2
    assert hl_adl["any_adl_triggered"] is True
    assert "hyperliquid" in hl_adl["adl_triggered_venues"]
    assert Decimal(hl_adl["adl_unhedged_loss_usd_exact"]) > Decimal("0.00")


def test_aum_ladder_and_safe_max_venue_leverage_soundness():
    """Verify $200k -> $1M -> $10M -> $50M AUM ladder escalates effective MMR monotonically,
    compresses safe_max_venue_leverage at $50M vs $200k, and proves exact soundness of the ceiling."""
    summary = build_venue_liquidation_stress_summary(starting_capital_usd=200_000.0)
    ladder = summary["baseline_7_crisis_report"]["aum_ladder"]

    assert [Decimal(row["aum_usd_exact"]) for row in ladder] == list(DEFAULT_AUM_LADDER_USD)

    # Effective portfolio MMR strictly increases from $200k to $50M
    mmrs = [Decimal(row["effective_portfolio_mmr_exact"]) for row in ladder]
    assert mmrs == sorted(mmrs)
    assert mmrs[-1] > mmrs[0]

    # Safe per-venue leverage ceiling is non-increasing and strictly lower at $50M than $200k
    safe_all = [Decimal(row["safe_max_venue_leverage_exact"]) for row in ladder]
    safe_m6 = [Decimal(row["safe_max_venue_leverage_market_6_crises_exact"]) for row in ladder]
    assert safe_all == sorted(safe_all, reverse=True)
    assert safe_m6 == sorted(safe_m6, reverse=True)
    assert safe_all[-1] < safe_all[0]
    assert safe_m6[-1] < safe_m6[0]
    for s_all, s_m6 in zip(safe_all, safe_m6):
        assert Decimal("0.00") < s_all <= s_m6

    # Property soundness proof: at safe_max_venue_leverage, ALL 7 crises survive with ZERO
    # liquidations and ZERO ADL triggers; bumping by +0.05x MUST breach at least one constraint!
    for row in ladder:
        aum = Decimal(row["aum_usd_exact"])
        safe_lev = Decimal(row["safe_max_venue_leverage_exact"])
        rep_safe = simulate_independent_price_7_crises(
            starting_capital_usd=aum,
            venue_leverage=safe_lev,
            include_aum_ladder=False,
        )
        assert rep_safe["independent_crises_survived"] == 7
        assert rep_safe["hidden_liquidation_crises"] == []
        assert rep_safe["adl_triggered_crises"] == []

        # Above the ceiling (+0.05x) must fail IM feasibility, liquidation, or ADL on at least one crisis
        bumped = safe_lev + Decimal("0.05")
        assert not vlls._is_book_safe_across_crises(aum, bumped, vlls.CRISIS_7_SCENARIOS)


# ---------------------------------------------------------------------------
# 5. Security, Execution Boundaries, Fail-Closed Inputs & Pure-Stdlib AST Audit
# ---------------------------------------------------------------------------

def test_safety_constants_and_live_true_permission_error():
    """Verify PAPER_SHADOW_ONLY invariants and PermissionError on live=True across every API."""
    assert EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert PAPER_SHADOW_ONLY is True
    assert LIVE_ORDER_CAPABLE is False
    assert FEE_SCHEDULE_VERIFIED is False
    assert BRACKET_SCHEDULE_VERIFIED is False

    sample_book = build_default_delta_neutral_book(200_000.0)
    sample_shocks = vlls.CRISIS_7_SCENARIOS[0]["venue_shocks"]

    with pytest.raises(PermissionError):
        compute_tiered_margin_requirement("hyperliquid", 100_000, live=True)
    with pytest.raises(PermissionError):
        compute_adl_queue_index(110_000, 100_000, 200_000, 100_000, 20_000, "long", live=True)
    with pytest.raises(PermissionError):
        evaluate_venue_local_liquidation_step(sample_book, sample_shocks, live=True)
    with pytest.raises(PermissionError):
        build_default_delta_neutral_book(200_000, live=True)
    with pytest.raises(PermissionError):
        find_safe_max_venue_leverage(200_000, live=True)
    with pytest.raises(PermissionError):
        simulate_independent_price_7_crises(200_000, live=True)
    with pytest.raises(PermissionError):
        build_venue_liquidation_stress_summary(200_000, live=True)


@pytest.mark.parametrize("bad_val", [float("nan"), float("inf"), float("-inf"), True, False, None, -1, -0.01, "nan", "Inf", ""])
def test_fail_closed_bad_numeric_inputs(bad_val):
    """NaN, Inf, bool, None, negative, and invalid strings fail closed immediately."""
    with pytest.raises((ValueError, TypeError)):
        compute_tiered_margin_requirement("hyperliquid", bad_val)


def test_fail_closed_domain_and_secret_guards():
    """Unknown venues, missing shock venues, mid-fill bypass, invalid shocks, and secret fields fail closed."""
    with pytest.raises(ValueError):
        compute_tiered_margin_requirement("ftx_unknown", 100_000)

    book = {
        "hyperliquid": {"venue": "hyperliquid", "collateral_usd": 100_000, "signed_notional_usd": -200_000},
        "binance": {"venue": "binance", "collateral_usd": 100_000, "signed_notional_usd": 200_000},
    }
    # Missing binance shock fails closed
    with pytest.raises(ValueError, match="missing shock specification"):
        evaluate_venue_local_liquidation_step(book, {"hyperliquid": {"global_price_shock_pct": -0.10}})

    # Disabling no-mid-fill guard fails closed
    with pytest.raises(ValueError, match="Mid-price fills are forbidden"):
        evaluate_venue_local_liquidation_step(
            book,
            {"hyperliquid": {"global_price_shock_pct": 0}, "binance": {"global_price_shock_pct": 0}},
            enforce_no_mid_fill=False,
        )

    # Zero explicit exit slippage fails closed under no-mid-fill mandate
    with pytest.raises(ValueError, match="exit_slippage_bp must be > 0"):
        evaluate_venue_local_liquidation_step(
            book,
            {
                "hyperliquid": {"global_price_shock_pct": 0, "exit_slippage_bp": 0},
                "binance": {"global_price_shock_pct": 0, "exit_slippage_bp": 10},
            },
        )

    # Impossible <= -100% price shock fails closed
    with pytest.raises(ValueError):
        evaluate_venue_local_liquidation_step(
            book,
            {
                "hyperliquid": {"global_price_shock_pct": -1.0},
                "binance": {"global_price_shock_pct": -0.1},
            },
        )

    # Secret/private key fields rejected recursively without echoing values
    secret_book = {
        "hyperliquid": {
            "venue": "hyperliquid",
            "collateral_usd": 100_000,
            "signed_notional_usd": -200_000,
            "private_key": "DO_NOT_ECHO_THIS_SENTINEL",
        }
    }
    with pytest.raises(ValueError) as exc_info:
        evaluate_venue_local_liquidation_step(secret_book, {"hyperliquid": {"global_price_shock_pct": 0}})
    assert "DO_NOT_ECHO_THIS_SENTINEL" not in str(exc_info.value)


def test_pure_stdlib_zero_io_ast_invariants():
    """Verify venue_local_liquidation_stress.py imports ONLY pure stdlib math/data modules
    with zero network, file I/O, wall-clock, RNG, or signing libraries."""
    mod_path = Path(vlls.__file__)
    tree = ast.parse(mod_path.read_text(encoding="utf-8"), filename=str(mod_path))
    allowed_top_modules = frozenset({
        "__future__",
        "collections",
        "dataclasses",
        "decimal",
        "hashlib",
        "json",
        "math",
        "re",
        "typing",
    })
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                assert top in allowed_top_modules, f"Forbidden import detected: {alias.name}"
        elif isinstance(node, ast.ImportFrom) and node.module:
            top = node.module.split(".")[0]
            assert top in allowed_top_modules, f"Forbidden from-import detected: {node.module}"


# ---------------------------------------------------------------------------
# 6. Exact Decimal Conservation, Strict RFC-8259 JSON & Deterministic Replay
# ---------------------------------------------------------------------------

def test_exact_decimal_conservation_strict_json_and_deterministic_replay():
    """Verify exact Decimal conservation across all crises, strict RFC-8259 allow_nan=False
    JSON serialization, zero -0.0, and bit-for-bit identical deterministic replay."""
    run1 = build_venue_liquidation_stress_summary(starting_capital_usd=200_000.0)
    run2 = build_venue_liquidation_stress_summary(starting_capital_usd=200_000.0)

    json1 = to_strict_json(run1)
    json2 = to_strict_json(run2)
    assert json1 == json2
    assert run1["deterministic_sha256"] == run2["deterministic_sha256"]
    assert len(run1["deterministic_sha256"]) == 64

    # Direct json.dumps(..., allow_nan=False) round-trip with zero NaN/Inf/-0.0
    reparsed = json.loads(json.dumps(run1, allow_nan=False))
    assert reparsed["deterministic_sha256"] == run1["deterministic_sha256"]
    assert "-0.0," not in json1 and "-0.0}" not in json1 and "-0.00\"" not in json1

    # Verify exact Decimal balance-sheet conservation on EVERY crisis and EVERY venue
    crises = run1["baseline_7_crisis_report"]["crises"]
    for cid, c_rec in crises.items():
        indep = c_rec["independent_price_stress"]
        assert indep["conservation_check"]["exact"] is True, f"Conservation failed on {cid}"
        assert indep["conservation_check"]["portfolio_residual_usd_exact"] == "0.00"

        sum_eq_before = Decimal("0.00")
        sum_eq_after = Decimal("0.00")
        sum_pnl = Decimal("0.00")
        for v_name, v_rec in indep["venues"].items():
            eq_b = Decimal(v_rec["collateral_before_usd_exact"])
            eq_a = Decimal(v_rec["equity_after_usd_exact"])
            pnl_v = Decimal(v_rec["total_pnl_usd_exact"])
            decomp = (
                Decimal(v_rec["mark_pnl_usd_exact"])
                + Decimal(v_rec["funding_pnl_usd_exact"])
                - Decimal(v_rec["collateral_haircut_usd_exact"])
                - Decimal(v_rec["insolvency_loss_usd_exact"])
                - Decimal(v_rec["forced_liquidation_loss_usd_exact"])
                - Decimal(v_rec["adl_unhedged_loss_usd_exact"])
            )
            assert eq_a - eq_b == pnl_v == decomp, f"Venue {v_name} conservation mismatch in {cid}"
            sum_eq_before += eq_b
            sum_eq_after += eq_a
            sum_pnl += pnl_v

        assert sum_eq_before == Decimal(indep["equity_before_usd_exact"])
        assert sum_eq_after == Decimal(indep["equity_after_usd_exact"])
        assert sum_pnl == Decimal(indep["total_pnl_usd_exact"])


# ---------------------------------------------------------------------------
# 7. Wave 16 Adversarial Audit Regression Probes (Findings #2 & #18)
# ---------------------------------------------------------------------------

def test_regression_finding2_secondary_liquidation_settles_exposure_and_exit_cost():
    """Finding #2 (HIGH): Two-venue ADL scenario where Binance short suffers secondary liquidation.

    Must settle the secondary close completely:
      - Binance remaining signed exposure is $0.00 (NOT -$10,600.00 left on the book).
      - Binance forced_liquidation_loss_usd > $0.00 (priced at post-continuation mark + adverse exit cost,
        charged once with exact Decimal balance-sheet conservation).
      - Portfolio naked_residual_delta_usd reflects the zeroed closed quantity ($0.00).
      - Binance crisis_exit_price is strictly worse (higher for a short) than post-continuation mark.
    """
    venue_states = {
        "hyperliquid": {
            "venue": "hyperliquid",
            "side": "long",
            "collateral_usd": Decimal("2800.00"),   # +6% move => eq=$3,400, N=$10,600, ADL=1.06*(10600/3400)=3.3047 >= 3.0
            "signed_notional_usd": Decimal("10000.00"),
            "entry_price": Decimal("100000.00"),
            "adl_eligible": True,
        },
        "binance": {
            "venue": "binance",
            "side": "short",
            "collateral_usd": Decimal("1000.00"),   # +6% move => eq=$400 > MM=$106 (survives primary), then +5% cont => -$530 -> secondary liq!
            "signed_notional_usd": Decimal("-10000.00"),
            "entry_price": Decimal("100000.00"),
            "adl_eligible": False,
        },
    }
    shocks = {
        "hyperliquid": {
            "global_price_shock_pct": Decimal("0.06"),
            "mark_basis_divergence_bp": Decimal("0"),
            "index_basis_divergence_bp": Decimal("0"),
            "slippage_multiplier": Decimal("5.0"),
            "adl_queue_active": True,
            "adl_clip_fraction": Decimal("1.0"),
            "post_adl_adverse_move_bp": Decimal("500"),
        },
        "binance": {
            "global_price_shock_pct": Decimal("0.06"),
            "mark_basis_divergence_bp": Decimal("0"),
            "index_basis_divergence_bp": Decimal("0"),
            "slippage_multiplier": Decimal("5.0"),
            "adl_queue_active": False,
        },
    }

    res = evaluate_venue_local_liquidation_step(venue_states, shocks)
    hl = res["venues"]["hyperliquid"]
    bn = res["venues"]["binance"]

    # Hyperliquid long is clipped via ADL
    assert hl["adl_triggered"] is True
    assert Decimal(hl["adl_clipped_notional_usd_exact"]) == Decimal("10600.00")
    assert Decimal(hl["remaining_signed_notional_usd_exact"]) == Decimal("0.00")

    # Binance short survives primary step, then suffers secondary liquidation and is FULLY CLOSED
    assert bn["liquidated"] is False
    assert bn["secondary_liquidation_after_adl"] is True
    assert res["any_secondary_liquidation"] is True
    assert res["secondary_liquidation_venues"] == ["binance"]
    assert Decimal(bn["remaining_signed_notional_usd_exact"]) == Decimal("0.00")
    assert bn["remaining_signed_notional_usd"] == 0.0
    assert Decimal(res["naked_residual_delta_usd_exact"]) == Decimal("0.00")
    assert res["abs_naked_residual_delta_usd"] == 0.0

    # Secondary close priced at post-continuation mark ($106k * 1.05 = $111,300) + adverse exit cost (53.5 bp)
    # Post-continuation notional = $10,600 * 1.05 = $11,130.00; forced liq loss = $11,130 * 53.5 / 10000 = $59.55
    assert Decimal(bn["forced_liquidation_loss_usd_exact"]) == Decimal("59.55")
    assert Decimal(res["forced_liquidation_loss_usd_exact"]) == Decimal("59.55")
    assert Decimal(bn["adl_unhedged_loss_usd_exact"]) == Decimal("530.00")
    assert bn["crisis_exit_price"] > 111300.0

    # Exact Decimal balance-sheet conservation (residual == 0.00, exit cost charged once)
    assert Decimal(bn["equity_after_usd_exact"]) == Decimal("-189.55")
    assert res["conservation_check"]["exact"] is True
    assert res["conservation_check"]["portfolio_residual_usd_exact"] == "0.00"
    assert res["book_survived"] is False


def test_regression_finding18_watch_boundary_unrounded_adl_never_clips():
    """Finding #18 (MEDIUM): $10,000 long with $3,175.05 collateral and +5% mark move has raw ADL score
    1.05 * (10500 / 3675.05) = 2.999959... < 3.0 (WATCH), even though rounded 4-dp telemetry displays 3.0000.

    Must decide forced clipping strictly from the exact unrounded Decimal score/band so WATCH is NEVER clipped.
    """
    # Direct compute_adl_queue_index boundary check
    adl_direct = compute_adl_queue_index(
        mark_price=Decimal("105000.00"),
        entry_price=Decimal("100000.00"),
        notional_usd=Decimal("10500.00"),
        account_value_usd=Decimal("3675.05"),
        unrealized_pnl_usd=Decimal("500.00"),
        side="long",
    )
    assert Decimal(adl_direct["adl_index_unrounded_exact"]) < ADL_HIGH
    assert Decimal(adl_direct["adl_index_exact"]) == Decimal("3.0000")
    assert adl_direct["adl_band"] == "WATCH"

    # Full multi-venue stress step check: WATCH leg MUST NOT be clipped
    venue_states = {
        "hyperliquid": {
            "venue": "hyperliquid",
            "side": "long",
            "collateral_usd": Decimal("3175.05"),
            "signed_notional_usd": Decimal("10000.00"),
            "entry_price": Decimal("100000.00"),
            "adl_eligible": True,
        },
        "binance": {
            "venue": "binance",
            "side": "short",
            "collateral_usd": Decimal("5000.00"),
            "signed_notional_usd": Decimal("-10000.00"),
            "entry_price": Decimal("100000.00"),
            "adl_eligible": False,
        },
    }
    shocks = {
        "hyperliquid": {
            "global_price_shock_pct": Decimal("0.05"),
            "adl_queue_active": True,
            "adl_clip_fraction": Decimal("1.0"),
            "post_adl_adverse_move_bp": Decimal("500"),
        },
        "binance": {
            "global_price_shock_pct": Decimal("0.05"),
            "adl_queue_active": False,
        },
    }

    res = evaluate_venue_local_liquidation_step(venue_states, shocks)
    hl = res["venues"]["hyperliquid"]
    bn = res["venues"]["binance"]

    assert hl["adl_band"] == "WATCH"
    assert Decimal(hl["adl_index_exact"]) == Decimal("3.0000")
    assert Decimal(hl["adl_index_unrounded_exact"]) < Decimal("3.0")
    assert hl["adl_triggered"] is False
    assert res["any_adl_triggered"] is False
    assert res["adl_triggered_venues"] == []
    assert Decimal(hl["adl_clipped_notional_usd_exact"]) == Decimal("0.00")
    assert Decimal(hl["remaining_signed_notional_usd_exact"]) == Decimal("10500.00")
    assert Decimal(bn["stranded_by_adl_notional_usd_exact"]) == Decimal("0.00")
    assert Decimal(bn["adl_unhedged_loss_usd_exact"]) == Decimal("0.00")
    assert Decimal(res["naked_residual_delta_usd_exact"]) == Decimal("0.00")
    assert res["max_adl_band"] == "WATCH"
    assert res["conservation_check"]["exact"] is True


def test_regression_b2_2_secondary_liquidation_revalues_full_surviving_position():
    """Audit B2 #2: A 50% ADL clip strands half of a $10,600 short; a further +5% mark rise
    liquidates the ENTIRE $10,600 short and MUST book the full $530.00 continuation loss
    (equity -$289.55, NOT -$24.55) with forced exit cost charged once and exact $0.00 conservation.
    """
    venue_states = {
        "hyperliquid": {
            "venue": "hyperliquid",
            "side": "long",
            "collateral_usd": Decimal("2800.00"),   # +6% => eq=$3,400, N=$10,600, ADL=3.3047 >= 3.0
            "signed_notional_usd": Decimal("10000.00"),
            "entry_price": Decimal("100000.00"),
            "adl_eligible": True,
        },
        "binance": {
            "venue": "binance",
            "side": "short",
            "collateral_usd": Decimal("900.00"),    # +6% => eq=$300 > MM=$106 (survives primary), then +5% on FULL $10,600 => -$530 -> secondary liq!
            "signed_notional_usd": Decimal("-10000.00"),
            "entry_price": Decimal("100000.00"),
            "adl_eligible": False,
        },
    }
    shocks = {
        "hyperliquid": {
            "global_price_shock_pct": Decimal("0.06"),
            "mark_basis_divergence_bp": Decimal("0"),
            "index_basis_divergence_bp": Decimal("0"),
            "slippage_multiplier": Decimal("5.0"),
            "adl_queue_active": True,
            "adl_clip_fraction": Decimal("0.5"),     # 50% ADL clip strands $5,300 of Binance's $10,600 short
            "post_adl_adverse_move_bp": Decimal("500"),  # +5% continuation mark rise
        },
        "binance": {
            "global_price_shock_pct": Decimal("0.06"),
            "mark_basis_divergence_bp": Decimal("0"),
            "index_basis_divergence_bp": Decimal("0"),
            "slippage_multiplier": Decimal("5.0"),
            "adl_queue_active": False,
        },
    }

    res = evaluate_venue_local_liquidation_step(venue_states, shocks)
    hl = res["venues"]["hyperliquid"]
    bn = res["venues"]["binance"]

    assert hl["adl_triggered"] is True
    assert Decimal(hl["adl_clipped_notional_usd_exact"]) == Decimal("5300.00")
    assert Decimal(bn["stranded_by_adl_notional_usd_exact"]) == Decimal("5300.00")

    # Full surviving $10,600 short is liquidated at +5% continuation mark:
    # Full continuation loss = $10,600 * 5% = $530.00 (NOT $265.00!)
    # Forced exit cost (53.5 bp on $11,130 post-continuation notional) = $59.55 (charged ONCE)
    # Equity = $900 - $600 (primary) - $530 (full continuation) - $59.55 (exit) = -$289.55
    assert bn["liquidated"] is False
    assert bn["secondary_liquidation_after_adl"] is True
    assert Decimal(bn["remaining_signed_notional_usd_exact"]) == Decimal("0.00")
    assert Decimal(bn["adl_unhedged_loss_usd_exact"]) == Decimal("530.00")
    assert Decimal(bn["forced_liquidation_loss_usd_exact"]) == Decimal("59.55")
    assert Decimal(bn["equity_after_usd_exact"]) == Decimal("-289.55")
    assert bn["conservation_residual_usd_exact"] == "0.00"
    assert res["conservation_check"]["exact"] is True
    assert res["conservation_check"]["portfolio_residual_usd_exact"] == "0.00"
    assert res["book_survived"] is False

    # Maintenance-margin check must also use FULL surviving $10,600 revaluation:
    # With $1,050 collateral (eq_pre_liq=$450), stranded-only -$265 would leave $185 > MM=$111.30
    # (falsely surviving!), whereas full surviving -$530 leaves -$80 <= MM -> secondary liquidation!
    venue_states_mm = {
        "hyperliquid": dict(venue_states["hyperliquid"]),
        "binance": {**venue_states["binance"], "collateral_usd": Decimal("1050.00")},
    }
    res_mm = evaluate_venue_local_liquidation_step(venue_states_mm, shocks)
    bn_mm = res_mm["venues"]["binance"]
    assert bn_mm["secondary_liquidation_after_adl"] is True
    assert Decimal(bn_mm["adl_unhedged_loss_usd_exact"]) == Decimal("530.00")
    assert Decimal(bn_mm["forced_liquidation_loss_usd_exact"]) == Decimal("59.55")
    assert Decimal(bn_mm["equity_after_usd_exact"]) == Decimal("-139.55")
    assert res_mm["conservation_check"]["exact"] is True


def test_regression_b2_18_exact_rational_adl_threshold_comparison():
    """Audit B2 #18: $2,802 collateral, $10,000 long, +6% shock has exact ADL fraction
    11236 / 3402 = 5618 / 1701 = 3.302763080540858318636096413874..., which is STRICTLY
    less than adl_high = Decimal("3.302763080540858318636096414").
    Exact rational cross-multiplication MUST classify as WATCH and MUST NOT trigger ADL clip.
    """
    boundary_high = Decimal("3.302763080540858318636096414")

    # Direct compute_adl_queue_index check
    adl_direct = compute_adl_queue_index(
        mark_price=Decimal("106000.00"),
        entry_price=Decimal("100000.00"),
        notional_usd=Decimal("10600.00"),
        account_value_usd=Decimal("3402.00"),
        unrealized_pnl_usd=Decimal("600.00"),
        side="long",
        adl_high=boundary_high,
    )
    assert adl_direct["adl_index_rational_exact"] == "5618/1701"
    assert adl_direct["adl_band"] == "WATCH"

    # Also verify exact cross-multiplication on adl_watch boundary
    adl_watch_edge = compute_adl_queue_index(
        mark_price=Decimal("106000.00"),
        entry_price=Decimal("100000.00"),
        notional_usd=Decimal("10600.00"),
        account_value_usd=Decimal("3402.00"),
        unrealized_pnl_usd=Decimal("600.00"),
        side="long",
        adl_watch=boundary_high,
        adl_high=Decimal("4.0"),
    )
    assert adl_watch_edge["adl_band"] == "LOW"

    # Full multi-venue stress step check: strictly NOT clipped!
    venue_states = {
        "hyperliquid": {
            "venue": "hyperliquid",
            "side": "long",
            "collateral_usd": Decimal("2802.00"),
            "signed_notional_usd": Decimal("10000.00"),
            "entry_price": Decimal("100000.00"),
            "adl_eligible": True,
        },
        "binance": {
            "venue": "binance",
            "side": "short",
            "collateral_usd": Decimal("5000.00"),
            "signed_notional_usd": Decimal("-10000.00"),
            "entry_price": Decimal("100000.00"),
            "adl_eligible": False,
        },
    }
    shocks = {
        "hyperliquid": {
            "global_price_shock_pct": Decimal("0.06"),
            "adl_queue_active": True,
            "adl_clip_fraction": Decimal("1.0"),
            "post_adl_adverse_move_bp": Decimal("500"),
        },
        "binance": {
            "global_price_shock_pct": Decimal("0.06"),
            "adl_queue_active": False,
        },
    }

    res = evaluate_venue_local_liquidation_step(
        venue_states,
        shocks,
        adl_high=boundary_high,
    )
    hl = res["venues"]["hyperliquid"]
    assert hl["adl_band"] == "WATCH"
    assert hl["adl_triggered"] is False
    assert res["any_adl_triggered"] is False
    assert res["adl_triggered_venues"] == []
    assert Decimal(hl["adl_clipped_notional_usd_exact"]) == Decimal("0.00")
    assert Decimal(hl["remaining_signed_notional_usd_exact"]) == Decimal("10600.00")
    assert res["conservation_check"]["exact"] is True

    # Sanity control: threshold strictly BELOW 5618/1701 MUST trigger HIGH & clip
    res_below = evaluate_venue_local_liquidation_step(
        venue_states,
        shocks,
        adl_high=Decimal("3.302763080540858318636096413"),
    )
    assert res_below["venues"]["hyperliquid"]["adl_band"] == "HIGH"
    assert res_below["venues"]["hyperliquid"]["adl_triggered"] is True


def test_audit_b3_bug2_excessive_long_exit_slippage_rejected_and_clamped_loss_consistent() -> None:
    """Audit B3 #2: Reject exit slippage implying a nonpositive executable price on longs; verify exact exit_px consistency."""
    venue_states = [
        {
            "venue": "hyperliquid",
            "coin": "ETH",
            "collateral_usd": "3000.00",
            "signed_notional_usd": "-10000.00",
            "entry_price": "2000.00",
            "adl_eligible": True,
        },
        {
            "venue": "binance",
            "coin": "ETH",
            "collateral_usd": "1000.00",
            "signed_notional_usd": "10000.00",
            "entry_price": "2000.00",
            "adl_eligible": False,
        },
    ]
    # 12000 bp (120%) exit slippage on a long implies negative exit price -> MUST fail closed with ValueError!
    shocks_bad = {
        "hyperliquid": {
            "global_price_shock_pct": "-0.10",
            "adl_queue_active": True,
            "adl_clip_fraction": "0.50",
            "post_adl_continuation_bp": "500",
            "exit_slippage_bp": "50",
        },
        "binance": {
            "global_price_shock_pct": "-0.10",
            "exit_slippage_bp": "12000",
        },
    }
    with pytest.raises(ValueError, match="nonpositive executable exit price"):
        evaluate_venue_local_liquidation_step(
            venue_states, shocks_bad, adl_watch=Decimal("0.005"), adl_high=Decimal("0.01")
        )

    # Valid 500 bp (5%) slippage on surviving long -> exact algebraic consistency between exit_px and forced_liq_loss_usd
    shocks_ok = {
        "hyperliquid": shocks_bad["hyperliquid"],
        "binance": {
            "global_price_shock_pct": "-0.10",
            "exit_slippage_bp": "500",
        },
    }
    res_ok = evaluate_venue_local_liquidation_step(
        venue_states, shocks_ok, adl_watch=Decimal("0.005"), adl_high=Decimal("0.01")
    )
    b_out = res_ok["venues"]["binance"]
    assert b_out["crisis_exit_price"] == pytest.approx(1710.0, abs=1e-6)
    # Price slippage ($450.00 on $9,000) + Binance taker & liquidation fees ($40.50 = 45 bp) = $490.50!
    assert Decimal(b_out["forced_liquidation_loss_usd_exact"]) == Decimal("490.50")
    assert b_out["conservation_residual_usd_exact"] == "0.00"
