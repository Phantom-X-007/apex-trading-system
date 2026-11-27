"""Comprehensive tests for Wave 15-E Multi-Regime MEV Bidding, PGA Game Theory & Latency Optimizer."""
from __future__ import annotations

import ast
import copy
import json
import math
from decimal import Decimal
from pathlib import Path

import pytest

import apex.mev_gas_and_pga_game_theory as mod
from apex.mev_gas_and_pga_game_theory import (
    ACTION_BID,
    ACTION_SKIP,
    ALL_REGIMES,
    AVALANCHE_CHAIN_ID,
    BASE_CHAIN_ID,
    DEFAULT_DEDICATED_NODE_MONTHLY_USD,
    DEFAULT_VPS_MONTHLY_USD,
    EXECUTION_MODE,
    FLARE_CHAIN_ID,
    FLASHBLOCKS_SUB_SLOT_MS,
    HARD_OEV_MIN_NET_USD,
    HYPEREVM_CHAIN_ID,
    HYPEREVM_MAX_TX_GAS,
    INFRA_TIER_DEDICATED_NODE,
    INFRA_TIER_VPS,
    LIVE_ORDER_CAPABLE,
    PAPER_SHADOW_ONLY,
    POLYGON_CHAIN_ID,
    RAIL_BURNED_PRIORITY,
    RAIL_DIRECT_PGA,
    RAIL_FLASHBLOCKS,
    RAIL_NONE,
    RAIL_SEALED_OEV,
    RAIL_SUI_DIRECT_PGA,
    RAIL_SUI_SHIO_SIP19,
    REGIME_BURNED_PRIORITY_GAS,
    REGIME_FLASHBLOCKS_200MS,
    REGIME_PUBLIC_EIP1559_PGA,
    REGIME_SEALED_BID_OEV,
    REGIME_SUI_PGA_SHIO,
    SAMPLE_NOW_MS,
    SCHEMA,
    SEALED_OEV_WINDOW_MS,
    THREE_PLANE_ISOLATED,
    XLAYER_CHAIN_ID,
    BidScenario,
    RivalBidQuantiles,
    causal_pga_digest_series,
    evaluate_pga_suite,
    main,
    optimize_mev_bid,
    prove_causality,
    sample_pga_scenarios,
    value_of_latency_ms,
    verify_pga_report,
)

D = Decimal
NOW = SAMPLE_NOW_MS


# ===========================================================================
# 1. Module boundaries & static safety
# ===========================================================================


def test_module_safety_constants():
    assert PAPER_SHADOW_ONLY is True
    assert LIVE_ORDER_CAPABLE is False
    assert EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert THREE_PLANE_ISOLATED is True
    assert SCHEMA == "apex.mev_gas_and_pga_game_theory.v1"
    assert len(ALL_REGIMES) == 5


def test_module_has_zero_live_wallet_network_or_wallclock_imports():
    src = Path(mod.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    forbidden_roots = {
        "web3", "eth_account", "ccxt", "hyperliquid", "requests",
        "urllib", "http", "socket", "subprocess", "time", "datetime",
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("apex.live")
                assert alias.name.split(".")[0] not in forbidden_roots
        elif isinstance(node, ast.ImportFrom):
            m = node.module or ""
            assert not m.startswith("apex.live")
            assert m.split(".")[0] not in forbidden_roots


# ===========================================================================
# 2. Regime 1 — Burned Priority Gas (HyperEVM 999)
# ===========================================================================


def _r1_base(**overrides) -> BidScenario:
    kwargs = dict(
        scenario_id="r1-test",
        regime=REGIME_BURNED_PRIORITY_GAS,
        chain_id=HYPEREVM_CHAIN_ID,
        venue="hyperevm_999",
        gross_profit_usd=D("40.00"),
        slippage_usd=D("1.00"),
        base_gas_usd=D("0.01"),
        revert_gas_usd=D("0.02"),
        gas_limit=500_000,
        min_profit_usd=D("1.00"),
        max_bid_share=D("0.50"),
        target_bid_share=D("0.30"),
        decision_latency_ms=D("12"),
        observed_ms=NOW - 100,
        rival_count=3,
        hype_usd=D("25.00"),
        max_daily_gas_hype=D("10.00"),
        max_daily_priority_spend_usd=D("250.00"),
    )
    kwargs.update(overrides)
    return BidScenario(**kwargs)


def test_r1_burned_priority_optimal_bid_and_burned_gas():
    dec = optimize_mev_bid(_r1_base(), now_ms=NOW)
    assert dec.action == ACTION_BID
    assert dec.should_submit is True
    assert dec.selected_rail == RAIL_BURNED_PRIORITY
    assert dec.small_block_safe is True
    assert dec.budget_choke_detected is False
    assert dec.budget_choke_shortfall_usd == D("0")
    assert dec.optimal_bid_share == D("0.30")
    assert dec.optimal_priority_gwei is not None and dec.optimal_priority_gwei > 0
    assert dec.total_gas_burned_usd is not None
    assert dec.total_gas_burned_usd > dec.optimal_bid_usd  # includes burned base fee
    assert dec.net_profit_if_won_usd >= dec.min_profit_floor_usd
    assert dec.expected_net_usd > 0


def test_r1_small_block_exact_2_5m_boundary_allowed():
    dec = optimize_mev_bid(_r1_base(gas_limit=HYPEREVM_MAX_TX_GAS), now_ms=NOW)
    assert dec.small_block_safe is True
    assert dec.action == ACTION_BID


def test_r1_small_block_above_2_5m_rejected():
    dec = optimize_mev_bid(_r1_base(gas_limit=HYPEREVM_MAX_TX_GAS + 1), now_ms=NOW)
    assert dec.small_block_safe is False
    assert dec.action == ACTION_SKIP
    assert dec.should_submit is False
    assert "GAS_LIMIT_EXCEEDS_SMALL_BLOCK_CAP" in dec.skip_reasons
    assert dec.revert_gas_saved_usd == D("0.02")


def test_r1_small_block_ceiling_cannot_be_bypassed_by_higher_max_tx_gas():
    dec = optimize_mev_bid(_r1_base(gas_limit=2_600_000, max_tx_gas=3_000_000), now_ms=NOW)
    assert dec.small_block_safe is False
    assert dec.action == ACTION_SKIP
    assert "GAS_LIMIT_EXCEEDS_SMALL_BLOCK_CAP" in dec.skip_reasons


def test_r1_custom_stricter_max_tx_gas_enforced():
    dec = optimize_mev_bid(_r1_base(gas_limit=1_200_000, max_tx_gas=1_000_000), now_ms=NOW)
    assert dec.small_block_safe is False
    assert dec.action == ACTION_SKIP


def test_r1_detects_silent_hype_daily_budget_choke():
    # 0.50 HYPE * $25 = $12.50 < $250.00 configured max_daily_priority_spend_usd
    dec = optimize_mev_bid(
        _r1_base(
            gross_profit_usd=D("100.00"),
            max_daily_gas_hype=D("0.50"),
            hype_usd=D("25.00"),
            max_daily_priority_spend_usd=D("250.00"),
        ),
        now_ms=NOW,
    )
    assert dec.budget_choke_detected is True
    assert dec.effective_daily_budget_usd == D("12.50")
    assert dec.budget_choke_shortfall_usd == D("237.50")
    # Desired priority was 30% of ~$99 = ~$29.70, but silently choked to <= $12.50 total burned gas!
    assert dec.total_gas_burned_usd is not None
    assert dec.total_gas_burned_usd <= D("12.50")
    assert dec.optimal_bid_share < D("0.30")


def test_r1_hype_price_crash_triggers_budget_choke():
    calm = optimize_mev_bid(
        _r1_base(max_daily_gas_hype=D("10.00"), hype_usd=D("25.00"), max_daily_priority_spend_usd=D("250.00")),
        now_ms=NOW,
    )
    crash = optimize_mev_bid(
        _r1_base(max_daily_gas_hype=D("10.00"), hype_usd=D("20.00"), max_daily_priority_spend_usd=D("250.00")),
        now_ms=NOW,
    )
    assert calm.budget_choke_detected is False
    assert crash.budget_choke_detected is True
    assert crash.budget_choke_shortfall_usd == D("50.00")


def test_r1_daily_hype_budget_exhausted_skips():
    dec = optimize_mev_bid(
        _r1_base(max_daily_gas_hype=D("0.50"), daily_gas_spent_hype=D("0.50")),
        now_ms=NOW,
    )
    assert dec.action == ACTION_SKIP
    assert "DAILY_HYPE_BUDGET_EXHAUSTED" in dec.skip_reasons


def test_r1_onchain_min_profit_guard_enforced():
    dec = optimize_mev_bid(
        _r1_base(gross_profit_usd=D("2.00"), slippage_usd=D("0"), base_gas_usd=D("0.10"), onchain_min_profit_guard_usd=D("2.00")),
        now_ms=NOW,
    )
    assert dec.action == ACTION_SKIP
    assert "BELOW_ONCHAIN_MIN_PROFIT_GUARD" in dec.skip_reasons


def test_r1_onchain_min_profit_guard_caps_priority_bid():
    dec = optimize_mev_bid(
        _r1_base(
            gross_profit_usd=D("10.00"),
            slippage_usd=D("0"),
            base_gas_usd=D("0.01"),
            target_bid_share=D("0.50"),
            max_bid_share=D("0.50"),
            onchain_min_profit_guard_usd=D("8.50"),
        ),
        now_ms=NOW,
    )
    assert dec.action == ACTION_BID
    assert dec.net_profit_if_won_usd >= D("8.50")
    assert dec.optimal_bid_usd <= D("1.49")


def test_r1_bid_floor_exceeds_priority_cap_skips():
    dec = optimize_mev_bid(
        _r1_base(
            gross_profit_usd=D("2.00"),
            slippage_usd=D("0"),
            onchain_min_profit_guard_usd=D("1.90"),
            bid_floor_gwei=D("1000"),  # huge floor > affordable $0.09
            max_priority_gwei=D("50000"),
        ),
        now_ms=NOW,
    )
    assert dec.action == ACTION_SKIP
    assert "PRIORITY_CAP_BELOW_BID_FLOOR" in dec.skip_reasons


def test_r1_home_pc_26s_latency_skips_with_zero_inclusion():
    dec = optimize_mev_bid(_r1_base(decision_latency_ms=D("26000")), now_ms=NOW)
    assert dec.action == ACTION_SKIP
    assert dec.p_inclusion == D("0")
    assert dec.p_win == D("0")
    assert dec.expected_net_usd == D("0")
    assert "STALE_LATENCY_MISS" in dec.skip_reasons


def test_r1_high_revert_gas_negative_ev_skips():
    dec = optimize_mev_bid(
        _r1_base(gross_profit_usd=D("5.00"), revert_gas_usd=D("10.00"), rival_count=5),
        now_ms=NOW,
    )
    assert dec.action == ACTION_SKIP
    assert "NEGATIVE_EV_REVERT_RISK" in dec.skip_reasons


# ===========================================================================
# 3. Regime 2 — Public EIP-1559 PGA (Avalanche 43114, Flare 14, Polygon 137)
# ===========================================================================


def _r2_base(**overrides) -> BidScenario:
    kwargs = dict(
        scenario_id="r2-test",
        regime=REGIME_PUBLIC_EIP1559_PGA,
        chain_id=AVALANCHE_CHAIN_ID,
        venue="avalanche_43114",
        gross_profit_usd=D("100.00"),
        slippage_usd=D("0"),
        base_gas_usd=D("0"),
        revert_gas_usd=D("0"),
        gas_limit=450_000,
        min_profit_usd=D("0.50"),
        max_bid_share=D("0.95"),
        decision_latency_ms=D("0"),
        observed_ms=NOW - 100,
        rival_count=4,
        block_time_ms=D("1050"),
    )
    kwargs.update(overrides)
    return BidScenario(**kwargs)


@pytest.mark.parametrize("k", [1, 2, 3, 4, 5])
def test_r2_exact_symmetric_k_rival_bayes_nash_shading(k: int):
    dec = optimize_mev_bid(_r2_base(rival_count=k), now_ms=NOW)
    assert dec.action == ACTION_BID
    assert dec.selected_rail == RAIL_DIRECT_PGA
    # Verify exact 60-digit Decimal precision: k * bid_share* == k - 1
    assert abs(dec.unadjusted_bn_bid_share * D(k) - D(k - 1)) < D("1e-55")
    assert abs(dec.optimal_bid_share * D(k) - D(k - 1)) < D("1e-55")


def test_r2_hard_risk_ceiling_caps_bid_share():
    dec = optimize_mev_bid(_r2_base(rival_count=5, max_bid_share=D("0.50")), now_ms=NOW)
    assert dec.action == ACTION_BID
    assert dec.unadjusted_bn_bid_share == D("0.8")
    assert dec.optimal_bid_share == D("0.50")


def test_r2_revert_adjusted_shading_strictly_beats_unadjusted_bn():
    # V=100, R=5, k=3 -> s_bn = 2/3, s_adj = (2/3)*(1 + 5/100) = 0.70
    dec = optimize_mev_bid(_r2_base(rival_count=3, revert_gas_usd=D("5.00")), now_ms=NOW)
    assert dec.action == ACTION_BID
    assert dec.optimal_bid_share == D("0.7")
    # Compare against unadjusted s_bn = 2/3
    s_bn = D("2") / D("3")
    p_bn = s_bn ** 2
    ev_bn = p_bn * D("100") * (D("1") - s_bn) - (D("1") - p_bn) * D("5")
    assert dec.expected_net_usd > ev_bn


def test_r2_revert_gas_global_optimality_against_dense_grid():
    V = D("100")
    R = D("4")
    k = 4
    dec = optimize_mev_bid(_r2_base(gross_profit_usd=V, revert_gas_usd=R, rival_count=k, max_bid_share=D("0.90")), now_ms=NOW)
    assert dec.action == ACTION_BID
    for i in range(1, 901):
        s = D(i) / D("1000")
        p = s ** (k - 1)
        ev_grid = p * V * (D("1") - s) - (D("1") - p) * R
        assert dec.expected_net_usd >= ev_grid - D("1e-50")


def test_r2_never_bids_into_negative_ev():
    dec = optimize_mev_bid(
        _r2_base(gross_profit_usd=D("10.00"), revert_gas_usd=D("20.00"), rival_count=4, max_bid_share=D("0.75")),
        now_ms=NOW,
    )
    assert dec.action == ACTION_SKIP
    assert dec.should_submit is False
    assert dec.expected_net_usd == D("0")
    assert dec.revert_gas_saved_usd == D("20.00")
    assert "NEGATIVE_EV_REVERT_RISK" in dec.skip_reasons


def test_r2_flare_and_polygon_venues_work():
    flare = optimize_mev_bid(_r2_base(chain_id=FLARE_CHAIN_ID, venue="flare_14", rival_count=2, revert_gas_usd=D("0.002")), now_ms=NOW)
    poly = optimize_mev_bid(_r2_base(chain_id=POLYGON_CHAIN_ID, venue="polygon_137", rival_count=4, revert_gas_usd=D("0.05")), now_ms=NOW)
    assert flare.action == ACTION_BID and flare.chain_id == FLARE_CHAIN_ID
    assert poly.action == ACTION_BID and poly.chain_id == POLYGON_CHAIN_ID
    assert flare.expected_net_usd > poly.expected_net_usd


def test_r2_latency_beyond_block_time_skips():
    dec = optimize_mev_bid(_r2_base(decision_latency_ms=D("1050"), block_time_ms=D("1050")), now_ms=NOW)
    assert dec.action == ACTION_SKIP
    assert dec.p_inclusion == D("0")


def test_r2_surplus_below_min_profit_skips():
    dec = optimize_mev_bid(_r2_base(gross_profit_usd=D("0.40"), min_profit_usd=D("0.50")), now_ms=NOW)
    assert dec.action == ACTION_SKIP
    assert "BELOW_MIN_PROFIT" in dec.skip_reasons


# ===========================================================================
# 4. Regime 3 — 200ms Flashblocks Sub-Slots (X Layer 196, Base 8453)
# ===========================================================================


def _r3_base(**overrides) -> BidScenario:
    kwargs = dict(
        scenario_id="r3-test",
        regime=REGIME_FLASHBLOCKS_200MS,
        chain_id=XLAYER_CHAIN_ID,
        venue="xlayer_196",
        gross_profit_usd=D("25.00"),
        slippage_usd=D("0.50"),
        base_gas_usd=D("0.001"),
        revert_gas_usd=D("0.20"),
        gas_limit=400_000,
        min_profit_usd=D("0.50"),
        max_bid_share=D("0.75"),
        decision_latency_ms=D("15"),
        observed_ms=NOW - 100,
        rival_count=3,
        sub_slot_ms=FLASHBLOCKS_SUB_SLOT_MS,
    )
    kwargs.update(overrides)
    return BidScenario(**kwargs)


def test_r3_fast_send_succeeds_on_xlayer():
    dec = optimize_mev_bid(_r3_base(decision_latency_ms=D("15")), now_ms=NOW)
    assert dec.action == ACTION_BID
    assert dec.should_submit is True
    assert dec.selected_rail == RAIL_FLASHBLOCKS
    assert dec.p_inclusion == (D("185") / D("200")) ** 2
    assert dec.expected_net_usd > 0
    assert dec.max_profitable_latency_ms is not None
    assert D("0") < dec.max_profitable_latency_ms < FLASHBLOCKS_SUB_SLOT_MS


def test_r3_inclusion_decays_strictly_monotonically_to_200ms():
    latencies = [D("0"), D("20"), D("50"), D("100"), D("150"), D("190"), D("200")]
    probs = [optimize_mev_bid(_r3_base(decision_latency_ms=lat), now_ms=NOW).p_inclusion for lat in latencies]
    for a, b in zip(probs, probs[1:]):
        assert a > b
    assert probs[0] == D("1")
    assert probs[-1] == D("0")


@pytest.mark.parametrize("late_ms", [D("200"), D("201"), D("350"), D("1000")])
def test_r3_cutoff_at_or_above_200ms_drops_before_revert_gas(late_ms: Decimal):
    dec = optimize_mev_bid(_r3_base(decision_latency_ms=late_ms, revert_gas_usd=D("0.50")), now_ms=NOW)
    assert dec.action == ACTION_SKIP
    assert dec.should_submit is False
    assert dec.p_inclusion == D("0")
    assert dec.p_win == D("0")
    assert dec.revert_gas_saved_usd == D("0.50")
    assert "FLASHBLOCKS_SLOT_MISSED" in dec.skip_reasons


def test_r3_hopeless_stale_send_dropped_before_200ms_with_zero_revert_waste():
    # At 185ms on Base with $0.50 revert gas and $10 gross, EV < 0 well before 200ms!
    dec = optimize_mev_bid(
        _r3_base(
            chain_id=BASE_CHAIN_ID,
            venue="base_8453",
            gross_profit_usd=D("10.00"),
            revert_gas_usd=D("0.50"),
            decision_latency_ms=D("185"),
            rival_count=4,
        ),
        now_ms=NOW,
    )
    assert dec.action == ACTION_SKIP
    assert dec.should_submit is False
    assert dec.p_inclusion > 0  # still < 200ms, yet automatically dropped!
    assert dec.revert_gas_saved_usd == D("0.50")
    assert "FLASHBLOCKS_NEGATIVE_EV_CUTOFF" in dec.skip_reasons


def test_r3_exact_max_profitable_latency_boundary():
    ref = optimize_mev_bid(_r3_base(decision_latency_ms=D("10")), now_ms=NOW)
    cutoff = ref.max_profitable_latency_ms
    assert cutoff is not None
    below = optimize_mev_bid(_r3_base(decision_latency_ms=cutoff - D("0.5")), now_ms=NOW)
    above = optimize_mev_bid(_r3_base(decision_latency_ms=cutoff + D("0.5")), now_ms=NOW)
    assert below.action == ACTION_BID
    assert above.action == ACTION_SKIP


@pytest.mark.parametrize("exp", [1, 2, 3])
def test_r3_custom_decay_exponents_work_in_exact_decimal(exp: int):
    dec = optimize_mev_bid(_r3_base(decision_latency_ms=D("40"), latency_decay_exponent=exp), now_ms=NOW)
    assert dec.action == ACTION_BID
    assert dec.p_inclusion == (D("160") / D("200")) ** exp
    assert dec.max_profitable_latency_ms is not None and dec.max_profitable_latency_ms > D("40")


# ===========================================================================
# 5. Regime 4 — Sui Shared-Object PGA + Shio SIP-19 Soft-Bundle Auctions
# ===========================================================================


def _r4_base(**overrides) -> BidScenario:
    kwargs = dict(
        scenario_id="r4-test",
        regime=REGIME_SUI_PGA_SHIO,
        chain_id="sui",
        venue="sui_shio_vs_pga",
        gross_profit_usd=D("80.00"),
        slippage_usd=D("1.00"),
        base_gas_usd=D("0.006"),
        revert_gas_usd=D("0.50"),
        gas_limit=2_000,
        min_profit_usd=D("0.50"),
        max_bid_share=D("0.75"),
        decision_latency_ms=D("20"),
        observed_ms=NOW - 100,
        rival_count=5,
        shio_available=True,
    )
    kwargs.update(overrides)
    return BidScenario(**kwargs)


def test_r4_picks_shio_when_shio_maximizes_expected_net_usd():
    dec = optimize_mev_bid(_r4_base(rival_count=5, revert_gas_usd=D("0.50")), now_ms=NOW)
    assert dec.action == ACTION_BID
    assert dec.selected_rail == RAIL_SUI_SHIO_SIP19
    assert dec.sui_direct_pga is not None and dec.sui_shio_sip19 is not None
    assert dec.sui_shio_sip19.expected_net_usd >= dec.sui_direct_pga.expected_net_usd
    assert dec.zero_revert_verified is True
    assert dec.expected_revert_loss_usd == D("0")
    assert dec.revert_gas_saved_usd == D("0.50")


def test_r4_picks_direct_mist_pga_when_uncontested_or_higher_ev():
    # k=1 uncontested direct PGA keeps ~100% of profit vs Shio's rival quantile curve
    dec = optimize_mev_bid(_r4_base(rival_count=1, revert_gas_usd=D("0.005")), now_ms=NOW)
    assert dec.action == ACTION_BID
    assert dec.selected_rail == RAIL_SUI_DIRECT_PGA
    assert dec.sui_direct_pga is not None and dec.sui_shio_sip19 is not None
    assert dec.sui_direct_pga.expected_net_usd > dec.sui_shio_sip19.expected_net_usd
    assert dec.sui_direct_pga.gas_price_mist is not None
    assert dec.sui_direct_pga.gas_price_mist >= 1_000


def test_r4_falls_back_to_direct_pga_when_shio_unavailable():
    dec = optimize_mev_bid(_r4_base(shio_available=False, rival_count=2, revert_gas_usd=D("0.01")), now_ms=NOW)
    assert dec.action == ACTION_BID
    assert dec.selected_rail == RAIL_SUI_DIRECT_PGA
    assert dec.sui_shio_sip19 is not None and dec.sui_shio_sip19.feasible is False
    assert dec.sui_shio_sip19.skip_reason == "SHIO_UNAVAILABLE"


def test_r4_shio_window_missed_falls_back_to_direct_pga_within_checkpoint():
    # 250ms > 200ms Shio window, but < 400ms Sui checkpoint!
    dec = optimize_mev_bid(_r4_base(decision_latency_ms=D("250"), rival_count=2, revert_gas_usd=D("0.01")), now_ms=NOW)
    assert dec.action == ACTION_BID
    assert dec.selected_rail == RAIL_SUI_DIRECT_PGA
    assert dec.sui_shio_sip19 is not None and dec.sui_shio_sip19.feasible is False


def test_r4_both_rails_infeasible_skips():
    dec = optimize_mev_bid(_r4_base(decision_latency_ms=D("450")), now_ms=NOW)
    assert dec.action == ACTION_SKIP
    assert dec.selected_rail == RAIL_NONE
    assert dec.should_submit is False


def test_r4_mist_gas_price_ceiling_respected():
    dec = optimize_mev_bid(
        _r4_base(shio_available=False, rival_count=3, sui_max_gas_price_mist=500_000, revert_gas_usd=D("0.005")),
        now_ms=NOW,
    )
    assert dec.sui_direct_pga is not None
    assert dec.sui_direct_pga.gas_price_mist is not None
    assert dec.sui_direct_pga.gas_price_mist <= 500_000


def test_r4_shio_protocol_fee_reduces_shio_ev():
    no_fee = optimize_mev_bid(_r4_base(shio_protocol_fee_share=D("0")), now_ms=NOW)
    with_fee = optimize_mev_bid(_r4_base(shio_protocol_fee_share=D("0.20")), now_ms=NOW)
    assert no_fee.sui_shio_sip19 is not None and with_fee.sui_shio_sip19 is not None
    assert with_fee.sui_shio_sip19.expected_net_usd < no_fee.sui_shio_sip19.expected_net_usd


# ===========================================================================
# 6. Regime 5 — 300ms Sealed-Bid OEV Auctions (FastLane Atlas / SVR / Atom)
# ===========================================================================


def _r5_base(**overrides) -> BidScenario:
    kwargs = dict(
        scenario_id="r5-test",
        regime=REGIME_SEALED_BID_OEV,
        chain_id=HYPEREVM_CHAIN_ID,
        venue="redstone_atom_oev",
        gross_profit_usd=D("200.00"),
        slippage_usd=D("2.00"),
        base_gas_usd=D("0.02"),
        revert_gas_usd=D("0"),
        gas_limit=600_000,
        min_profit_usd=D("1.00"),
        max_bid_share=D("0.90"),
        decision_latency_ms=D("30"),
        observed_ms=NOW - 100,
        oev_window_ms=SEALED_OEV_WINDOW_MS,
        loser_included_onchain=False,
    )
    kwargs.update(overrides)
    return BidScenario(**kwargs)


def test_r5_bayes_nash_optimal_bid_in_empirical_75_90_band_and_globally_optimal():
    dec = optimize_mev_bid(_r5_base(), now_ms=NOW)
    assert dec.action == ACTION_BID
    assert dec.selected_rail == RAIL_SEALED_OEV
    assert D("0.75") <= dec.optimal_bid_share <= D("0.90")
    assert dec.zero_revert_verified is True
    assert dec.revert_risk_pct == D("0")
    assert dec.expected_revert_loss_usd == D("0")
    assert dec.net_profit_if_won_usd >= HARD_OEV_MIN_NET_USD

    # Verify exact global optimality against dense 0.002 grid
    q = RivalBidQuantiles.empirical_oev_incumbent()
    V = dec.net_surplus_before_bid_usd
    p_arr = dec.p_inclusion
    for i in range(0, 451):
        s = D(i) / D("500")  # 0.000 .. 0.900
        win_net = V * (D("1") - s)
        if win_net < HARD_OEV_MIN_NET_USD:
            continue
        ev_grid = p_arr * q.win_probability(s) * win_net
        assert dec.expected_net_usd >= ev_grid - D("1e-50")


def test_r5_enforces_hard_1_dollar_min_net_floor_even_if_caller_sets_lower():
    # Surplus = $6.00; optimal unconstrained share ~0.85 would leave $0.90 < $1.00.
    # Floor must cap bid share to <= (6 - 1)/6 = 0.83333... so win_net >= $1.00!
    dec = optimize_mev_bid(
        _r5_base(gross_profit_usd=D("6.00"), slippage_usd=D("0"), base_gas_usd=D("0"), min_profit_usd=D("0.10")),
        now_ms=NOW,
    )
    assert dec.action == ACTION_BID
    assert dec.min_profit_floor_usd == HARD_OEV_MIN_NET_USD
    assert dec.net_profit_if_won_usd >= HARD_OEV_MIN_NET_USD
    assert dec.optimal_bid_share * D("6") <= D("5")


def test_r5_repeating_decimal_affordability_ceiling_preserves_exact_floor():
    # Surplus = $3.00, floor = $1.00 => exact s_afford = 2/3 (repeating decimal); ROUND_FLOOR guarantees win_net >= $1.00
    dec = optimize_mev_bid(
        _r5_base(
            gross_profit_usd=D("3.00"),
            slippage_usd=D("0"),
            base_gas_usd=D("0"),
            oev_rival_quantiles=RivalBidQuantiles(D("0.50"), D("0.55"), D("0.60"), D("0.65"), D("0.70"), D("0.75")),
        ),
        now_ms=NOW,
    )
    assert dec.action == ACTION_BID
    assert dec.net_profit_if_won_usd >= HARD_OEV_MIN_NET_USD
    assert dec.optimal_bid_share * D("3") <= D("2")


def test_r5_skips_when_surplus_below_1_dollar_floor():
    dec = optimize_mev_bid(
        _r5_base(gross_profit_usd=D("0.99"), slippage_usd=D("0"), base_gas_usd=D("0")),
        now_ms=NOW,
    )
    assert dec.action == ACTION_SKIP
    assert "BELOW_OEV_MIN_NET_FLOOR" in dec.skip_reasons


def test_r5_verifies_zero_revert_risk_when_losers_excluded_onchain():
    # Even if revert_gas_usd is populated as an estimate, loser_included_onchain=False guarantees 0% revert risk
    dec = optimize_mev_bid(
        _r5_base(revert_gas_usd=D("5.00"), loser_included_onchain=False),
        now_ms=NOW,
    )
    assert dec.action == ACTION_BID
    assert dec.zero_revert_verified is True
    assert dec.revert_risk_pct == D("0")
    assert dec.expected_revert_loss_usd == D("0")
    assert dec.revert_gas_saved_usd == D("5.00")


def test_r5_flags_revert_risk_when_losers_included_onchain():
    dec = optimize_mev_bid(
        _r5_base(revert_gas_usd=D("5.00"), loser_included_onchain=True),
        now_ms=NOW,
    )
    assert dec.zero_revert_verified is False
    if dec.action == ACTION_BID:
        assert dec.expected_revert_loss_usd > D("0")
        assert dec.revert_risk_pct > D("0")


def test_r5_window_missed_at_300ms_skips():
    dec = optimize_mev_bid(_r5_base(decision_latency_ms=D("300")), now_ms=NOW)
    assert dec.action == ACTION_SKIP
    assert dec.p_inclusion == D("0")
    assert "OEV_AUCTION_WINDOW_MISSED" in dec.skip_reasons


def test_zero_revert_sealed_oev_beats_costly_revert_public_pga():
    # On a $12 opportunity with $3.00 revert gas and 5 rivals:
    # Public PGA has negative EV and MUST skip, while 0-revert sealed-bid OEV stays profitable!
    pga = optimize_mev_bid(
        _r2_base(gross_profit_usd=D("12.00"), revert_gas_usd=D("3.00"), rival_count=5, max_bid_share=D("0.85")),
        now_ms=NOW,
    )
    oev = optimize_mev_bid(
        _r5_base(gross_profit_usd=D("12.00"), slippage_usd=D("0"), base_gas_usd=D("0"), revert_gas_usd=D("3.00"), loser_included_onchain=False),
        now_ms=NOW,
    )
    assert pga.action == ACTION_SKIP
    assert oev.action == ACTION_BID
    assert oev.zero_revert_verified is True
    assert oev.expected_net_usd > pga.expected_net_usd


# ===========================================================================
# 7. Latency-Value Calculator (value_of_latency_ms)
# ===========================================================================


def test_latency_value_hyperevm_tokyo_12ms_vs_home_pc_26s():
    rep = value_of_latency_ms(
        _r1_base(),
        baseline_latency_ms=D("26000"),
        improved_latency_ms=D("12"),
        daily_opportunities=D("40"),
        now_ms=NOW,
    )
    assert rep.baseline_action == ACTION_SKIP
    assert rep.baseline_daily_ev_usd == D("0")
    assert rep.improved_action == ACTION_BID
    assert rep.improved_daily_ev_usd > D("0")
    assert rep.daily_ev_lift_usd == rep.improved_daily_ev_usd
    assert rep.latency_saved_ms == D("25988")


def test_latency_value_vps_50_beats_dedicated_1028_below_breakeven_and_flips_above():
    # Compare $50/mo VPS (15ms) vs $1,028/mo dedicated node (3ms) on HyperEVM
    low_vol = value_of_latency_ms(
        _r1_base(gross_profit_usd=D("40.00")),
        baseline_latency_ms=D("15"),
        improved_latency_ms=D("3"),
        daily_opportunities=D("40"),
        now_ms=NOW,
        vps_monthly_cost_usd=DEFAULT_VPS_MONTHLY_USD,
        dedicated_node_monthly_cost_usd=DEFAULT_DEDICATED_NODE_MONTHLY_USD,
    )
    assert low_vol.infra_cost_delta_monthly_usd == D("978.00")
    assert low_vol.recommended_infra_tier == INFRA_TIER_VPS
    assert low_vol.vps_net_monthly_usd > low_vol.dedicated_net_monthly_usd
    assert low_vol.breakeven_daily_opportunities is not None
    assert low_vol.breakeven_daily_gross_capture_usd is not None
    assert low_vol.breakeven_monthly_gross_capture_usd is not None

    be_opps = low_vol.breakeven_daily_opportunities
    just_below = value_of_latency_ms(
        _r1_base(gross_profit_usd=D("40.00")),
        baseline_latency_ms=D("15"),
        improved_latency_ms=D("3"),
        daily_opportunities=be_opps - D("1"),
        now_ms=NOW,
    )
    just_above = value_of_latency_ms(
        _r1_base(gross_profit_usd=D("40.00")),
        baseline_latency_ms=D("15"),
        improved_latency_ms=D("3"),
        daily_opportunities=be_opps + D("1"),
        now_ms=NOW,
    )
    assert just_below.recommended_infra_tier == INFRA_TIER_VPS
    assert just_below.net_upgrade_gain_monthly_usd < D("0")
    assert just_above.recommended_infra_tier == INFRA_TIER_DEDICATED_NODE
    assert just_above.net_upgrade_gain_monthly_usd > D("0")


@pytest.mark.parametrize(
    "scenario",
    [
        _r1_base(),
        _r2_base(revert_gas_usd=D("0.10")),
        _r3_base(),
        _r4_base(),
        _r5_base(),
    ],
    ids=list(ALL_REGIMES),
)
def test_latency_value_monotonicity_across_all_5_regimes(scenario: BidScenario):
    # Shaving progressively more latency monotonically increases daily EV lift
    r_small = value_of_latency_ms(
        scenario, baseline_latency_ms=D("150"), improved_latency_ms=D("120"), daily_opportunities=D("50"), now_ms=NOW
    )
    r_med = value_of_latency_ms(
        scenario, baseline_latency_ms=D("150"), improved_latency_ms=D("60"), daily_opportunities=D("50"), now_ms=NOW
    )
    r_big = value_of_latency_ms(
        scenario, baseline_latency_ms=D("150"), improved_latency_ms=D("10"), daily_opportunities=D("50"), now_ms=NOW
    )
    assert D("0") <= r_small.daily_ev_lift_usd <= r_med.daily_ev_lift_usd <= r_big.daily_ev_lift_usd
    assert r_big.daily_ev_lift_usd > D("0")
    assert r_big.shave_100ms_daily_lift_usd > D("0")


def test_latency_value_zero_delta_yields_zero_lift_and_vps():
    rep = value_of_latency_ms(
        _r2_base(), baseline_latency_ms=D("20"), improved_latency_ms=D("20"), daily_opportunities=D("50"), now_ms=NOW
    )
    assert rep.daily_ev_lift_usd == D("0")
    assert rep.normalized_lift_per_100ms_daily_usd == D("0")
    assert rep.breakeven_daily_opportunities is None
    assert rep.recommended_infra_tier == INFRA_TIER_VPS


def test_latency_value_flashblocks_shave_100ms_value_higher_than_slow_block_chain():
    # 100ms matters far more on a 200ms Flashblocks slot than a 1050ms Avalanche block!
    fb = value_of_latency_ms(
        _r3_base(gross_profit_usd=D("50.00"), slippage_usd=D("0"), base_gas_usd=D("0"), revert_gas_usd=D("0.01"), rival_count=3),
        baseline_latency_ms=D("120"),
        improved_latency_ms=D("20"),
        daily_opportunities=D("50"),
        now_ms=NOW,
    )
    pga = value_of_latency_ms(
        _r2_base(gross_profit_usd=D("50.00"), slippage_usd=D("0"), base_gas_usd=D("0"), revert_gas_usd=D("0.01"), rival_count=3, max_bid_share=D("0.75")),
        baseline_latency_ms=D("120"),
        improved_latency_ms=D("20"),
        daily_opportunities=D("50"),
        now_ms=NOW,
    )
    assert fb.shave_100ms_daily_lift_usd > pga.shave_100ms_daily_lift_usd


# ===========================================================================
# 8. Fail-closed validation guards (NaN / Inf / stale / future / bounds / PII)
# ===========================================================================


@pytest.mark.parametrize(
    "bad_val",
    [
        Decimal("NaN"),
        Decimal("Infinity"),
        Decimal("-Infinity"),
        "NaN",
        "Infinity",
        "-Infinity",
        float("nan"),
        float("inf"),
        float("-inf"),
        1.5,
        True,
        False,
    ],
)
def test_fail_closed_non_finite_float_and_bool_gross_profit(bad_val):
    with pytest.raises(ValueError):
        optimize_mev_bid(_r2_base(gross_profit_usd=bad_val), now_ms=NOW)


@pytest.mark.parametrize("bad_share", [D("-0.01"), D("1.01"), D("2"), "NaN", "Inf"])
def test_fail_closed_bid_share_out_of_range(bad_share):
    with pytest.raises(ValueError):
        optimize_mev_bid(_r2_base(max_bid_share=bad_share), now_ms=NOW)
    with pytest.raises(ValueError):
        optimize_mev_bid(_r1_base(target_bid_share=bad_share), now_ms=NOW)
    with pytest.raises(ValueError):
        optimize_mev_bid(_r4_base(shio_bid_share_cap=bad_share), now_ms=NOW)


@pytest.mark.parametrize("bad_gas", [0, -1, -500_000, True, False, 1.5])
def test_fail_closed_non_positive_gas_limit(bad_gas):
    with pytest.raises(ValueError):
        optimize_mev_bid(_r1_base(gas_limit=bad_gas), now_ms=NOW)


@pytest.mark.parametrize("bad_lat", [D("-1"), D("-0.0001"), Decimal("NaN"), Decimal("Infinity")])
def test_fail_closed_negative_or_non_finite_latency(bad_lat):
    with pytest.raises(ValueError):
        optimize_mev_bid(_r3_base(decision_latency_ms=bad_lat), now_ms=NOW)
    with pytest.raises(ValueError):
        value_of_latency_ms(
            _r3_base(), baseline_latency_ms=bad_lat, improved_latency_ms=D("10"), daily_opportunities=D("10"), now_ms=NOW
        )


def test_fail_closed_stale_and_future_telemetry():
    # Stale: age 5001ms > max_age_ms 5000ms
    with pytest.raises(ValueError, match="stale"):
        optimize_mev_bid(_r2_base(observed_ms=NOW - 5_001, max_age_ms=5_000), now_ms=NOW)
    # Exact boundary age == max_age_ms passes
    ok = optimize_mev_bid(_r2_base(observed_ms=NOW - 5_000, max_age_ms=5_000), now_ms=NOW)
    assert ok.action == ACTION_BID
    # Future-dated: observed_ms > now_ms
    with pytest.raises(ValueError, match="future"):
        optimize_mev_bid(_r2_base(observed_ms=NOW + 1), now_ms=NOW)


@pytest.mark.parametrize(
    "overrides",
    [
        {"regime": "unknown_regime"},
        {"rival_count": 0},
        {"rival_count": -2},
        {"hype_usd": D("0")},
        {"hype_usd": D("-5")},
        {"sui_usd": D("0")},
        {"block_time_ms": D("0")},
        {"sub_slot_ms": D("0")},
        {"oev_window_ms": D("0")},
        {"slippage_usd": D("-1")},
        {"base_gas_usd": D("-0.01")},
        {"revert_gas_usd": D("-0.01")},
        {"min_profit_usd": D("-0.50")},
        {"onchain_min_profit_guard_usd": D("0")},
        {"shio_protocol_fee_share": D("1")},
        {"max_priority_gwei": D("0.001"), "bid_floor_gwei": D("1")},
        {"sui_max_gas_price_mist": 500, "sui_reference_gas_price_mist": 1_000},
    ],
)
def test_fail_closed_invalid_domain_parameters(overrides: dict):
    with pytest.raises(ValueError):
        optimize_mev_bid(_r1_base(**overrides) if "onchain_min_profit_guard_usd" in overrides or "max_priority_gwei" in overrides else _r4_base(**overrides) if "sui_max_gas_price_mist" in overrides or "shio_protocol_fee_share" in overrides else _r2_base(**overrides), now_ms=NOW)


def test_fail_closed_non_monotonic_and_out_of_range_quantiles():
    with pytest.raises(ValueError):
        RivalBidQuantiles(D("0.80"), D("0.75"), D("0.80"), D("0.85"), D("0.90"), D("0.95"))
    with pytest.raises(ValueError):
        RivalBidQuantiles(D("-0.1"), D("0.2"), D("0.4"), D("0.6"), D("0.8"), D("1.0"))
    with pytest.raises(ValueError):
        RivalBidQuantiles(D("0.1"), D("0.2"), D("0.4"), D("0.6"), D("0.8"), D("1.05"))


@pytest.mark.parametrize("secret_key", ["private_key", "api_key", "HL_MAINNET_AGENT_KEY", "customer_wallet", "secret"])
def test_fail_closed_forbidden_secret_or_pii_keys_in_mapping(secret_key: str):
    payload = {
        "scenario_id": "dict-1",
        "regime": REGIME_PUBLIC_EIP1559_PGA,
        "chain_id": AVALANCHE_CHAIN_ID,
        "venue": "avalanche_43114",
        "gross_profit_usd": "50.00",
        "observed_ms": NOW,
        secret_key: "dummy",
    }
    with pytest.raises(ValueError, match="forbidden"):
        optimize_mev_bid(payload, now_ms=NOW)


@pytest.mark.parametrize(
    "bad_id",
    [
        "C:\\Users\\Alice\\secret",
        "/home/user/mev",
        "/Users/alice/keys",
        "0x" + "ab" * 32,
        "",
    ],
)
def test_fail_closed_host_path_or_hex64_in_identifier(bad_id: str):
    with pytest.raises(ValueError):
        optimize_mev_bid(_r2_base(scenario_id=bad_id), now_ms=NOW)


def test_mapping_input_coercion_succeeds_and_matches_dataclass():
    dc = _r2_base(gross_profit_usd=D("75.00"), rival_count=3, revert_gas_usd=D("0.25"))
    mp = {
        "scenario_id": dc.scenario_id,
        "regime": dc.regime,
        "chain_id": dc.chain_id,
        "venue": dc.venue,
        "gross_profit_usd": "75.00",
        "slippage_usd": "0",
        "base_gas_usd": "0",
        "revert_gas_usd": "0.25",
        "gas_limit": dc.gas_limit,
        "min_profit_usd": "0.50",
        "max_bid_share": "0.95",
        "decision_latency_ms": "0",
        "observed_ms": dc.observed_ms,
        "rival_count": 3,
        "block_time_ms": "1050",
    }
    assert optimize_mev_bid(mp, now_ms=NOW) == optimize_mev_bid(dc, now_ms=NOW)


# ===========================================================================
# 9. Causality proof, negative lookahead test, report integrity & atomic CLI
# ===========================================================================


def test_prove_causality_passes_all_5_counterfactuals():
    proof = prove_causality(sample_pga_scenarios(NOW), seed=42, now_ms=NOW)
    assert proof["passed"] is True
    assert proof["offending_index"] is None
    assert proof["perturbations_checked"] == ("truncate", "shuffle", "reverse", "negate", "perturb")
    assert proof["cuts_checked"] == len(sample_pga_scenarios(NOW)) - 1
    assert all(len(h) == 64 for h in proof["prefix_sha256"].values())


def test_causal_online_learning_uses_past_observations_only():
    # Two identical Regime 5 scenarios separated by a past observation:
    # Step 1 must respond to step 0's observed_rival_share, while step 0 must NOT respond to step 1's!
    s0_low = _r5_base(scenario_id="s0", observed_rival_share=D("0.65"))
    s0_high = _r5_base(scenario_id="s0", observed_rival_share=D("0.92"))
    s1_a = _r5_base(scenario_id="s1", observed_rival_share=D("0.60"))
    s1_b = _r5_base(scenario_id="s1", observed_rival_share=D("0.94"))

    d_low_a = causal_pga_digest_series([s0_low, s1_a], now_ms=NOW)
    d_low_b = causal_pga_digest_series([s0_low, s1_b], now_ms=NOW)
    d_high_a = causal_pga_digest_series([s0_high, s1_a], now_ms=NOW)

    # Future change at step 1 never affects step 0 (strict causality)
    assert d_low_a[0] == d_low_b[0]
    # Past change at step 0 DOES update step 1's causal posterior
    assert d_low_a[1] != d_high_a[1]


def test_negative_lookahead_test_detects_future_leak():
    def leaky_signal(seq):
        # Deliberately peeks at the last scenario's gross profit (future lookahead!)
        last_gross = Decimal(str(seq[-1].gross_profit_usd if isinstance(seq[-1], BidScenario) else seq[-1]["gross_profit_usd"]))
        return [int(last_gross * 100) for _ in seq]

    res = prove_causality(sample_pga_scenarios(NOW), cuts=[2, 5], seed=7, now_ms=NOW, fn=leaky_signal)
    assert res["passed"] is False
    assert res["offending_index"] == 0
    assert res["cut"] == 2
    assert res["perturbation"] in ("truncate", "shuffle", "reverse", "negate", "perturb")
    assert len(res["actual_sha256"]) == 64


def test_causal_digest_series_fails_closed_on_malformed_frame():
    good = _r2_base()
    bad = {"scenario_id": "broken", "regime": REGIME_PUBLIC_EIP1559_PGA, "chain_id": 1, "venue": "x", "gross_profit_usd": "NaN"}
    digests = causal_pga_digest_series([good, bad, good], now_ms=NOW)
    assert digests[0] > 0
    assert digests[1] == -1
    assert digests[2] == digests[0]


def test_evaluate_pga_suite_determinism_and_verify_pga_report():
    r1 = evaluate_pga_suite(sample_pga_scenarios(NOW), now_ms=NOW)
    r2 = evaluate_pga_suite(sample_pga_scenarios(NOW), now_ms=NOW)
    assert r1 == r2
    assert verify_pga_report(r1) is True
    assert r1["summary"]["regimes_covered"] == sorted(ALL_REGIMES)
    assert r1["summary"]["causality_passed"] is True
    assert r1["summary"]["budget_chokes_detected"] >= 1
    assert r1["hyperevm_home_vs_tokyo_proof"]["baseline_action"] == ACTION_SKIP
    assert r1["hyperevm_home_vs_tokyo_proof"]["improved_action"] == ACTION_BID
    assert r1["hyperevm_vps_vs_dedicated_proof"]["recommended_infra_tier"] == INFRA_TIER_VPS


def test_verify_pga_report_detects_tampering():
    report = evaluate_pga_suite(sample_pga_scenarios(NOW), now_ms=NOW)
    assert verify_pga_report(report) is True

    tampered_val = copy.deepcopy(report)
    tampered_val["summary"]["bid_count"] += 1
    assert verify_pga_report(tampered_val) is False

    tampered_hash = copy.deepcopy(report)
    tampered_hash["report_sha256"] = "0" * 64
    assert verify_pga_report(tampered_hash) is False

    tampered_live = copy.deepcopy(report)
    tampered_live["live_order_capable"] = True
    assert verify_pga_report(tampered_live) is False

    assert verify_pga_report({"schema": "wrong"}) is False


def test_cli_offline_sample_writes_atomic_host_path_free_report(tmp_path: Path, capsys):
    out_file = tmp_path / "nested" / "mev_pga_game_theory.json"
    rc = main(["--offline-sample", "--out", str(out_file), "--now-ms", str(NOW)])
    assert rc == 0
    assert out_file.is_file()

    stdout_text = capsys.readouterr().out.strip()
    stdout_obj = json.loads(stdout_text)
    assert stdout_obj["out_filename"] == "mev_pga_game_theory.json"
    assert stdout_obj["schema"] == SCHEMA

    raw_report_text = out_file.read_text(encoding="utf-8")
    report = json.loads(raw_report_text)
    assert verify_pga_report(report) is True
    assert stdout_obj["report_sha256"] == report["report_sha256"]

    # Verify strictly host-path-free in BOTH stdout and written JSON file
    for blob in (stdout_text, raw_report_text):
        assert str(tmp_path) not in blob
        assert "C:\\" not in blob
        assert "C:/" not in blob
        assert "/Users/" not in blob
        assert "/home/" not in blob
        assert "/tmp/" not in blob
        assert not math.isnan(0.0)


def test_evaluate_pga_suite_rejects_empty_scenarios():
    with pytest.raises(ValueError, match="non-empty"):
        evaluate_pga_suite([], now_ms=NOW)


def test_prove_causality_rejects_fewer_than_two_scenarios():
    with pytest.raises(ValueError, match="at least 2"):
        prove_causality([_r2_base()], now_ms=NOW)
