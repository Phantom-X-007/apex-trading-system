"""Comprehensive offline test suite for apex/multichain_mev_venue_scorer.py (Wave 13-G, Lane A)."""

from __future__ import annotations

import ast
import copy
import json
import random
import re
import subprocess
import sys
from decimal import Decimal as D, localcontext
from pathlib import Path

import pytest

from apex import multichain_mev_venue_scorer as m
from apex import replay_harness as replay

ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / "apex" / "multichain_mev_venue_scorer.py"


def _venue(**overrides) -> m.VenueSpec:
    base = dict(
        venue_id="test_hyperevm_arb",
        chain="HyperEVM",
        chain_family=m.CHAIN_FAMILY_EVM,
        vertical="FLASH_ARB",
        dex_volume_24h_usd=D("50000000"),
        lending_borrows_usd=D("100000000"),
        pool_fragmentation_score=D("0.75"),
        ordering_model="PRIORITY_FEE_BURN",
        oev_skim_fraction=D("0.00"),
        competitor_saturation=D("0.40"),
        sealed_executor_compat="DROP_IN_V21",
        collateral_required_usd=D("0"),
        monthly_infra_usd=D("60"),
        gas_float_usd=D("40"),
        eng_days_to_live=D("1.5"),
        tvl_usd=D("300000000"),
        flash_fee_bps=D("0"),
        oev_solver_enabled=False,
        oev_solver_bid_share=D("0.78"),
        exclusivity_group="",
        notes="synthetic test venue",
    )
    base.update(overrides)
    return m.VenueSpec(**base)


# ---------------------------------------------------------------------------
# 1. Lane A purity, AST import isolation & module invariants
# ---------------------------------------------------------------------------


def test_lane_a_flags_and_schema_constants():
    assert m.PAPER_SHADOW_ONLY is True
    assert m.LIVE_ORDER_CAPABLE is False
    assert m.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert m.THREE_PLANE_ISOLATED is True
    assert m.SCHEMA == "apex.multichain_mev_venue_scorer.v1"


def test_ast_zero_live_money_network_or_wallclock_imports():
    tree = ast.parse(MODULE_PATH.read_text(encoding="utf-8"), filename=str(MODULE_PATH))
    forbidden_prefixes = (
        "apex.live",
        "apex.desk.execution",
        "apex.fund.ledger",
        "apex.ratelimit",
        "apex.risk_guardrails",
        "apex.carry_exec",
        "urllib",
        "http",
        "socket",
        "requests",
        "httpx",
        "aiohttp",
        "websockets",
        "web3",
        "ccxt",
        "eth_account",
        "hyperliquid",
        "solana",
        "solders",
        "time",
        "datetime",
    )
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.append(node.module)
    for mod in imported:
        for bad in forbidden_prefixes:
            assert mod != bad and not mod.startswith(bad + "."), f"forbidden import: {mod}"


def test_source_has_no_raw_addresses_hex64_or_key_primitives():
    src = MODULE_PATH.read_text(encoding="utf-8")
    assert re.search(r"0x[0-9a-fA-F]{40}", src) is None
    assert re.search(r"0x[0-9a-fA-F]{64}", src) is None
    assert re.search(r"\b(?:sign_transaction|sign_message|Account\.from_key)\b", src) is None


def test_source_has_no_hardcoded_host_paths():
    src = MODULE_PATH.read_text(encoding="utf-8")
    assert re.search(r"[A-Za-z]:\\Users\\", src) is None
    assert "/home/" not in src.replace('r"(?:/Users/|/home/|/root/)[^\\s\'\\"`<>|]+"', "")


def test_all_exports_exist_on_module():
    for name in m.__all__:
        assert hasattr(m, name), f"missing export {name}"


# ---------------------------------------------------------------------------
# 2. Multi-Chain & Multi-Vertical Registry Coverage
# ---------------------------------------------------------------------------


def test_default_registry_covers_all_13_evm_and_3_non_evm_chains():
    reg = m.default_multichain_venue_registry()
    chains = {v.chain for v in reg}
    assert set(m.EVM_CHAINS) <= chains
    assert set(m.NON_EVM_CHAINS) <= chains
    assert len(m.EVM_CHAINS) == 13
    assert len(m.NON_EVM_CHAINS) == 3
    for v in reg:
        if v.chain in m.EVM_CHAINS:
            assert v.chain_family == m.CHAIN_FAMILY_EVM
        elif v.chain in m.NON_EVM_CHAINS:
            assert v.chain_family == m.CHAIN_FAMILY_NON_EVM


def test_default_registry_covers_all_7_verticals_7_orderings_and_5_compat_types():
    reg = m.default_multichain_venue_registry()
    assert {v.vertical for v in reg} == set(m.VALID_VERTICALS)
    assert {v.ordering_model for v in reg} == set(m.VALID_ORDERING_MODELS)
    assert {v.sealed_executor_compat for v in reg} == set(m.VALID_EXECUTOR_COMPAT)
    assert len({v.venue_id for v in reg}) == len(reg)


def test_mapping_input_produces_identical_score_to_dataclass():
    v = _venue()
    as_dict = {
        "venue_id": v.venue_id,
        "chain": v.chain,
        "chain_family": v.chain_family,
        "vertical": v.vertical,
        "dex_volume_24h_usd": str(v.dex_volume_24h_usd),
        "lending_borrows_usd": str(v.lending_borrows_usd),
        "pool_fragmentation_score": str(v.pool_fragmentation_score),
        "ordering_model": v.ordering_model,
        "oev_skim_fraction": str(v.oev_skim_fraction),
        "competitor_saturation": str(v.competitor_saturation),
        "sealed_executor_compat": v.sealed_executor_compat,
        "collateral_required_usd": str(v.collateral_required_usd),
        "monthly_infra_usd": str(v.monthly_infra_usd),
        "gas_float_usd": str(v.gas_float_usd),
        "eng_days_to_live": str(v.eng_days_to_live),
        "tvl_usd": str(v.tvl_usd),
        "flash_fee_bps": str(v.flash_fee_bps),
        "oev_solver_enabled": v.oev_solver_enabled,
        "oev_solver_bid_share": str(v.oev_solver_bid_share),
        "exclusivity_group": v.exclusivity_group,
        "notes": v.notes,
    }
    assert m.score_extraction_venue(v) == m.score_extraction_venue(as_dict)


# ---------------------------------------------------------------------------
# 3. Exact-Decimal Math, Conservation Identities & Precision Isolation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("vertical", "expected_raw"),
    [
        ("FLASH_ARB", D("50000000") * (D("0.15") + D("0.85") * D("0.75")) / D("10000")),
        ("FLASH_LIQUIDATION", D("100000000") * D("0.000030")),
        ("OEV_AUCTION", D("100000000") * D("0.000035")),
        ("CDP_DIRECT_LIQ", D("100000000") * D("0.000028")),
        ("INTENT_FLASH_FILL", D("50000000") * (D("0.15") + D("0.45") * D("0.75")) / D("10000")),
        (
            "PROTOCOL_DUTCH_AUCTION",
            (D("50000000") * D("0.000008") + D("100000000") * D("0.000018"))
            * (D("0.60") + D("0.40") * D("0.75")),
        ),
        (
            "PERP_KEEPER_LIQ",
            D("50000000") * D("0.000020") + D("100000000") * D("0.000025"),
        ),
    ],
)
def test_exact_raw_addressable_formula_per_vertical(vertical, expected_raw):
    score = m.score_extraction_venue(_venue(vertical=vertical, flash_fee_bps=D("0")))
    assert score.raw_addressable_daily_usd == expected_raw


def test_exact_daily_pnl_conservation_across_full_registry():
    ranked = m.rank_extraction_venues(m.default_multichain_venue_registry())
    with localcontext(m._CTX):
        for s in ranked:
            assert s.gross_addressable_daily_usd == (
                s.raw_addressable_daily_usd * (D("1") - s.effective_oev_skim_fraction)
            )
            assert s.gross_captured_daily_usd == s.gross_addressable_daily_usd * s.capture_probability
            assert s.priority_and_bid_burn_daily_usd == s.gross_captured_daily_usd * s.effective_burn_fraction
            assert s.amortized_daily_infra_usd == s.monthly_infra_usd / D("30")
            assert s.expected_net_daily_usd == (
                s.gross_captured_daily_usd
                - s.priority_and_bid_burn_daily_usd
                - s.revert_gas_drag_daily_usd
                - s.amortized_daily_infra_usd
            )
            assert s.launch_cost_usd == s.monthly_infra_usd + s.gas_float_usd
            assert s.total_capital_required_usd == s.launch_cost_usd + s.collateral_required_usd
            assert s.net_daily_per_eng_day == s.expected_net_daily_usd / s.eng_days_to_live
            if s.monthly_infra_usd > D("0"):
                assert s.net_daily_per_100_infra == (s.expected_net_daily_usd * D("100")) / s.monthly_infra_usd
            if s.expected_net_daily_usd <= D("0"):
                assert s.payback_days is None
                assert s.payback_status == "UNPROFITABLE"
            else:
                assert s.payback_days == s.launch_cost_usd / s.expected_net_daily_usd
                assert s.payback_status == "PROFITABLE"


def test_localcontext_60_digit_isolation_from_low_precision_caller():
    reg = m.default_multichain_venue_registry()
    baseline = m.rank_extraction_venues(reg)
    with localcontext() as ctx:
        ctx.prec = 6
        under_low_prec = m.rank_extraction_venues(reg)
    assert under_low_prec == baseline


def test_zero_monthly_infra_and_zero_launch_cost_edge_cases():
    s = m.score_extraction_venue(_venue(monthly_infra_usd=D("0"), gas_float_usd=D("0")))
    assert s.amortized_daily_infra_usd == D("0")
    assert s.net_daily_per_100_infra is None
    assert s.expected_net_daily_usd > D("0")
    assert s.payback_days == D("0")
    assert s.payback_status == "PROFITABLE"


def test_payback_days_returns_none_unprofitable_when_net_zero_or_negative():
    s_neg = m.score_extraction_venue(
        _venue(dex_volume_24h_usd=D("0"), lending_borrows_usd=D("0"), monthly_infra_usd=D("90"))
    )
    assert s_neg.expected_net_daily_usd < D("0")
    assert s_neg.payback_days is None
    assert s_neg.payback_status == "UNPROFITABLE"

    s_zero = m.score_extraction_venue(
        _venue(
            dex_volume_24h_usd=D("0"),
            lending_borrows_usd=D("0"),
            competitor_saturation=D("0"),
            monthly_infra_usd=D("0"),
            gas_float_usd=D("50"),
        )
    )
    assert s_zero.expected_net_daily_usd == D("0")
    assert s_zero.payback_days is None
    assert s_zero.payback_status == "UNPROFITABLE"


def test_payback_epsilon_guards_sub_epsilon_positive_net_ev():
    # Construct tiny positive net daily EV < epsilon (1e-6)
    v = _venue(
        vertical="FLASH_LIQUIDATION",
        lending_borrows_usd=D("0.0001"),
        competitor_saturation=D("0"),
        monthly_infra_usd=D("0"),
        gas_float_usd=D("10"),
    )
    cfg = m.ScoringConfig(payback_epsilon_usd=D("0.001"))
    s = m.score_extraction_venue(v, cfg)
    assert D("0") < s.expected_net_daily_usd < cfg.payback_epsilon_usd
    assert s.payback_days == D("10") / cfg.payback_epsilon_usd
    assert s.payback_status == "PROFITABLE"


def test_flash_fee_hurdle_drag_zero_bp_beats_4bp_and_5bp():
    s0 = m.score_extraction_venue(_venue(flash_fee_bps=D("0")))
    s4 = m.score_extraction_venue(_venue(flash_fee_bps=D("4")))
    s5 = m.score_extraction_venue(_venue(flash_fee_bps=D("5")))
    assert s0.raw_addressable_daily_usd > s4.raw_addressable_daily_usd > s5.raw_addressable_daily_usd
    assert s0.expected_net_daily_usd > s4.expected_net_daily_usd > s5.expected_net_daily_usd


def test_saturation_nonlinear_decay_strictly_monotonic_and_zero_at_one():
    sats = (D("0.0"), D("0.2"), D("0.4"), D("0.6"), D("0.8"), D("0.95"), D("1.0"))
    scores = [m.score_extraction_venue(_venue(competitor_saturation=s)) for s in sats]
    for prev, nxt in zip(scores, scores[1:]):
        assert prev.capture_probability > nxt.capture_probability
        assert prev.expected_net_daily_usd > nxt.expected_net_daily_usd
    assert scores[-1].capture_probability == D("0")
    assert scores[-1].gross_captured_daily_usd == D("0")
    assert scores[-1].expected_net_daily_usd < D("0")


def test_infra_tier_capture_monotonicity():
    tiers = ("PUBLIC_RPC", "LEAN_VPS", "DEDICATED_NODE", "COLOCATED_RUST")
    scores = [m.score_extraction_venue(_venue(), m.ScoringConfig(infra_tier=t)) for t in tiers]
    for prev, nxt in zip(scores, scores[1:]):
        assert prev.capture_probability < nxt.capture_probability
        assert prev.expected_net_daily_usd < nxt.expected_net_daily_usd


def test_underfunded_infra_budget_penalizes_capture_probability():
    v = _venue(monthly_infra_usd=D("400"), gas_float_usd=D("50"))
    unconstrained = m.score_extraction_venue(v, m.ScoringConfig(max_monthly_infra_budget_usd=None))
    underfunded = m.score_extraction_venue(v, m.ScoringConfig(max_monthly_infra_budget_usd=D("200")))
    # (200 / 400)^2 = 0.25 adequacy factor
    assert underfunded.capture_probability == unconstrained.capture_probability * D("0.25")
    assert underfunded.expected_net_daily_usd < unconstrained.expected_net_daily_usd


# ---------------------------------------------------------------------------
# 4. Strategic Domain Proofs: Saturated L2s vs Greenfield & OEV Unlock
# ---------------------------------------------------------------------------


def test_base_and_arbitrum_score_avoid_saturated_at_200_budget():
    reg = m.default_multichain_venue_registry()
    cfg200 = m.ScoringConfig(infra_tier="LEAN_VPS", max_monthly_infra_budget_usd=D("200"))
    by_id = {s.venue_id: s for s in m.rank_extraction_venues(reg, cfg200)}

    for saturated_id in (
        "base_flashblocks_flash_arb",
        "arbitrum_timeboost_flash_arb",
        "optimism_flashblocks_liq",
        "unichain_flashblocks_arb",
        "polygon_pga_flash_liq",
        "ethereum_pbs_flash_arb",
    ):
        s = by_id[saturated_id]
        assert s.tier == "AVOID_SATURATED", f"{saturated_id} unexpectedly scored {s.tier}"
        assert s.expected_net_daily_usd < D("0")
        assert s.payback_days is None
        assert s.payback_status == "UNPROFITABLE"


def test_hyperevm_sui_and_emerging_low_saturation_venues_rank_top():
    reg = m.default_multichain_venue_registry()
    cfg200 = m.ScoringConfig(infra_tier="LEAN_VPS", max_monthly_infra_budget_usd=D("200"))
    ranked = m.rank_extraction_venues(reg, cfg200)
    top_ids = [s.venue_id for s in ranked[:5]]
    by_id = {s.venue_id: s for s in ranked}

    assert "sui_ptb_open_flash_liq" in top_ids
    assert "hyperevm_flash_arb_v21" in top_ids
    assert "hyperevm_felix_cdp_direct_liq" in top_ids
    assert "sonic_flash_arb_v21" in top_ids
    assert "monad_open_flash_liq" in top_ids

    for vid in top_ids:
        assert by_id[vid].tier == "DEPLOY_NOW"
        assert by_id[vid].expected_net_daily_usd > D("0")
        assert by_id[vid].payback_days is not None and by_id[vid].payback_days < D("10")

    assert by_id["hyperevm_flash_arb_v21"].rank < by_id["base_flashblocks_flash_arb"].rank
    assert by_id["hyperevm_flash_arb_v21"].rank < by_id["arbitrum_timeboost_flash_arb"].rank
    assert by_id["sui_ptb_open_flash_liq"].rank < by_id["ethereum_pbs_flash_arb"].rank


def test_oev_solver_unlock_flips_hyperevm_lending_net_ev_cleanly():
    reg = m.default_multichain_venue_registry()
    public_morpho = next(v for v in reg if v.venue_id == "hyperevm_morpho_public_liq")
    unlocked_morpho = m.with_oev_solver_unlock(public_morpho, bid_share=D("0.78"))

    before = m.score_extraction_venue(public_morpho)
    after = m.score_extraction_venue(unlocked_morpho)

    # Skim dropped 0.85 -> 0 while bid share rose 0.38 -> 0.78, and revert burn dropped to 0
    assert before.effective_oev_skim_fraction == D("0.85")
    assert after.effective_oev_skim_fraction == D("0")
    assert after.effective_burn_fraction == D("0.78")
    assert after.effective_burn_fraction > before.effective_burn_fraction
    assert before.revert_gas_drag_daily_usd > D("0")
    assert after.revert_gas_drag_daily_usd == D("0")

    # Gross addressable expanded by exact 1 / (1 - 0.85) = 20/3
    assert after.gross_addressable_daily_usd == before.raw_addressable_daily_usd
    assert after.gross_addressable_daily_usd > before.gross_addressable_daily_usd * D("6")

    # Clean sign & tier flip: unprofitable WATCHLIST -> profitable DEPLOY_NOW
    assert before.expected_net_daily_usd < D("0")
    assert before.payback_days is None
    assert before.tier == "WATCHLIST"
    assert after.expected_net_daily_usd > D("20")
    assert after.payback_days is not None and after.payback_days < D("10")
    assert after.tier == "DEPLOY_NOW"


def test_oev_unlock_higher_bid_share_strictly_reduces_net_ev():
    pub = next(v for v in m.default_multichain_venue_registry() if v.venue_id == "hyperevm_morpho_public_liq")
    s_70 = m.score_extraction_venue(m.with_oev_solver_unlock(pub, bid_share=D("0.70")))
    s_82 = m.score_extraction_venue(m.with_oev_solver_unlock(pub, bid_share=D("0.82")))
    s_95 = m.score_extraction_venue(m.with_oev_solver_unlock(pub, bid_share=D("0.95")))
    assert s_70.expected_net_daily_usd > s_82.expected_net_daily_usd > s_95.expected_net_daily_usd


def test_drop_in_v21_outranks_identical_new_rust_program():
    v_drop = _venue(venue_id="chain_a_v21", sealed_executor_compat="DROP_IN_V21", eng_days_to_live=D("2.0"))
    v_rust = _venue(venue_id="chain_a_rust", sealed_executor_compat="NEW_RUST_PROGRAM", eng_days_to_live=D("2.0"))
    ranked = m.rank_extraction_venues([v_rust, v_drop])
    assert ranked[0].venue_id == "chain_a_v21"
    assert ranked[0].tier == "DEPLOY_NOW"
    assert ranked[1].tier == "NEXT_WAVE"
    assert ranked[0].composite_score > ranked[1].composite_score


def test_ranking_is_strictly_invariant_to_input_permutation():
    reg = list(m.default_multichain_venue_registry())
    baseline = m.rank_extraction_venues(reg)
    rng = random.Random(2026)
    for _ in range(5):
        shuffled = reg.copy()
        rng.shuffle(shuffled)
        assert m.rank_extraction_venues(shuffled) == baseline


def test_ranking_tie_breaks_deterministically_by_venue_id():
    v_b = _venue(venue_id="venue_b")
    v_a = _venue(venue_id="venue_a")
    v_c = _venue(venue_id="venue_c")
    ranked = m.rank_extraction_venues([v_c, v_a, v_b])
    assert [s.venue_id for s in ranked] == ["venue_a", "venue_b", "venue_c"]
    assert [s.rank for s in ranked] == [1, 2, 3]


def test_tier_ordering_is_strictly_monotonic_across_ranked_output():
    ranked = m.rank_extraction_venues(m.default_multichain_venue_registry())
    priorities = [m.TIER_PRIORITY[s.tier] for s in ranked]
    assert priorities == sorted(priorities)
    assert [s.rank for s in ranked] == list(range(1, len(ranked) + 1))


# ---------------------------------------------------------------------------
# 5. Budget-Constrained Optimal Non-Overlapping Portfolio Allocation
# ---------------------------------------------------------------------------


def test_portfolio_250_budget_respects_cap_and_zero_collateral_only():
    reg = m.default_multichain_venue_registry()
    sel = m.select_optimal_venue_stack(reg, D("250"), D("14"), zero_collateral_only=True)
    assert sel.conservation_ok is True
    assert sel.solver_mode == "EXACT_BRANCH_AND_BOUND"
    assert sel.total_launch_cost_usd <= D("250")
    assert sel.remaining_budget_usd == D("250") - sel.total_launch_cost_usd >= D("0")
    assert sel.total_collateral_usd == D("0")
    assert sel.total_eng_days <= D("14")
    assert len(sel.selected_venues) >= 2
    assert sel.total_expected_net_daily_usd > D("150")
    assert sel.portfolio_payback_status == "PROFITABLE"
    assert sel.portfolio_payback_days is not None and sel.portfolio_payback_days < D("5")

    selected_ids = {s.venue_id for s in sel.selected_venues}
    assert "bnb_intent_flash_fill" not in selected_ids
    assert ("bnb_intent_flash_fill", "COLLATERAL_REQUIRED") in sel.excluded_venues
    for s in sel.selected_venues:
        assert s.collateral_required_usd == D("0")
        assert s.tier != "AVOID_SATURATED"
        assert s.expected_net_daily_usd > D("0")


def test_portfolio_scales_monotonically_across_250_500_1000_budgets():
    reg = m.default_multichain_venue_registry()
    p250 = m.select_optimal_venue_stack(reg, D("250"), D("14"), zero_collateral_only=True)
    p500 = m.select_optimal_venue_stack(reg, D("500"), D("14"), zero_collateral_only=True)
    p1000 = m.select_optimal_venue_stack(reg, D("1000"), D("14"), zero_collateral_only=True)

    for p, cap in ((p250, D("250")), (p500, D("500")), (p1000, D("1000"))):
        assert p.conservation_ok is True
        assert p.total_launch_cost_usd <= cap
        assert p.total_collateral_usd == D("0")
        assert p.total_eng_days <= D("14")

    assert p250.total_expected_net_daily_usd < p500.total_expected_net_daily_usd < p1000.total_expected_net_daily_usd
    assert len(p250.selected_venues) < len(p500.selected_venues) < len(p1000.selected_venues)


def test_exact_branch_and_bound_beats_greedy_on_knapsack_counterexample():
    # Classic 0/1 knapsack trap under $250 budget:
    # A: launch_cost=$160, higher net/cost ratio (~$130/d), leaves $90 unusable
    # B & C: launch_cost=$120 each, slightly lower ratio (~$90/d each) -> B+C=$180/d > $130/d!
    v_a = _venue(
        venue_id="trap_a",
        chain="HyperEVM",
        vertical="FLASH_ARB",
        dex_volume_24h_usd=D("100000000"),
        competitor_saturation=D("0.40"),
        monthly_infra_usd=D("100"),
        gas_float_usd=D("60"),
        eng_days_to_live=D("1.0"),
    )
    v_b = _venue(
        venue_id="pair_b",
        chain="Sonic",
        vertical="FLASH_ARB",
        dex_volume_24h_usd=D("72000000"),
        competitor_saturation=D("0.40"),
        monthly_infra_usd=D("80"),
        gas_float_usd=D("40"),
        eng_days_to_live=D("1.0"),
    )
    v_c = _venue(
        venue_id="pair_c",
        chain="Monad",
        vertical="FLASH_ARB",
        dex_volume_24h_usd=D("72000000"),
        competitor_saturation=D("0.40"),
        monthly_infra_usd=D("80"),
        gas_float_usd=D("40"),
        eng_days_to_live=D("1.0"),
    )
    s_a = m.score_extraction_venue(v_a)
    s_b = m.score_extraction_venue(v_b)
    assert (s_a.expected_net_daily_usd / s_a.launch_cost_usd) > (s_b.expected_net_daily_usd / s_b.launch_cost_usd)
    assert s_b.expected_net_daily_usd * D("2") > s_a.expected_net_daily_usd

    sel = m.select_optimal_venue_stack([v_a, v_b, v_c], D("250"), D("10"), zero_collateral_only=True)
    assert sel.solver_mode == "EXACT_BRANCH_AND_BOUND"
    assert {s.venue_id for s in sel.selected_venues} == {"pair_b", "pair_c"}
    assert sel.total_launch_cost_usd == D("240")
    assert sel.total_expected_net_daily_usd > s_a.expected_net_daily_usd


def test_portfolio_enforces_mutual_exclusivity_groups():
    # Two profitable venues in the SAME exclusivity_group: optimizer must pick ONLY the better one!
    v_low = _venue(
        venue_id="hl_liq_v1",
        dex_volume_24h_usd=D("30000000"),
        exclusivity_group="hyperevm::shared_pool",
    )
    v_high = _venue(
        venue_id="hl_liq_v2",
        dex_volume_24h_usd=D("90000000"),
        exclusivity_group="hyperevm::shared_pool",
    )
    sel = m.select_optimal_venue_stack([v_low, v_high], D("10000"), D("30"), zero_collateral_only=True)
    assert [s.venue_id for s in sel.selected_venues] == ["hl_liq_v2"]
    assert ("hl_liq_v1", "EXCLUSIVITY_CONFLICT") in sel.excluded_venues


def test_portfolio_same_chain_different_vertical_toggle():
    reg = m.default_multichain_venue_registry()
    multi = m.select_optimal_venue_stack(
        reg, D("1000"), D("20"), zero_collateral_only=True, allow_same_chain_different_vertical=True
    )
    single = m.select_optimal_venue_stack(
        reg, D("1000"), D("20"), zero_collateral_only=True, allow_same_chain_different_vertical=False
    )
    multi_hl = [s for s in multi.selected_venues if s.chain == "HyperEVM"]
    single_chains = [s.chain for s in single.selected_venues]
    assert len(multi_hl) >= 2
    assert len(single_chains) == len(set(single_chains))
    assert multi.total_expected_net_daily_usd > single.total_expected_net_daily_usd


def test_portfolio_zero_collateral_false_includes_bonded_venue_only_when_budget_covers_bond():
    reg = m.default_multichain_venue_registry()
    # BNB intent requires $130 + $50 + $2500 = $2680 total capital
    tight = m.select_optimal_venue_stack(reg, D("1000"), D("30"), zero_collateral_only=False)
    assert "bnb_intent_flash_fill" not in {s.venue_id for s in tight.selected_venues}
    assert ("bnb_intent_flash_fill", "OVER_BUDGET") in tight.excluded_venues

    funded = m.select_optimal_venue_stack(reg, D("5000"), D("30"), zero_collateral_only=False)
    assert "bnb_intent_flash_fill" in {s.venue_id for s in funded.selected_venues}
    assert funded.total_collateral_usd == D("2500")
    assert funded.total_launch_cost_usd <= D("5000")
    assert funded.conservation_ok is True


def test_portfolio_respects_tight_eng_days_cap():
    reg = m.default_multichain_venue_registry()
    sel = m.select_optimal_venue_stack(reg, D("5000"), D("3.0"), zero_collateral_only=True)
    assert sel.total_eng_days <= D("3.0")
    assert sel.conservation_ok is True
    assert sel.total_expected_net_daily_usd > D("0")


def test_portfolio_never_selects_saturated_or_negative_ev_venues_even_with_huge_budget():
    reg = m.default_multichain_venue_registry()
    sel = m.select_optimal_venue_stack(reg, D("1000000"), D("1000"), zero_collateral_only=False)
    for s in sel.selected_venues:
        assert s.tier != "AVOID_SATURATED"
        assert s.expected_net_daily_usd > D("0")


def test_portfolio_zero_budget_or_zero_eng_days_returns_empty_cleanly():
    reg = m.default_multichain_venue_registry()
    p_zero_b = m.select_optimal_venue_stack(reg, D("0"), D("14"), zero_collateral_only=True)
    p_zero_e = m.select_optimal_venue_stack(reg, D("500"), D("0"), zero_collateral_only=True)
    for p in (p_zero_b, p_zero_e):
        assert p.selected_venues == ()
        assert p.total_expected_net_daily_usd == D("0")
        assert p.portfolio_payback_days is None
        assert p.portfolio_payback_status == "EMPTY"
        assert p.conservation_ok is True


def test_portfolio_greedy_fallback_handles_large_catalog_cleanly():
    # 28 distinct exclusivity groups > _MAX_EXACT_GROUPS (24) -> GREEDY_EFFICIENCY
    large = [
        _venue(
            venue_id=f"chain_{i:02d}_arb",
            chain=f"Chain{i:02d}",
            dex_volume_24h_usd=D(20_000_000 + i * 2_000_000),
            monthly_infra_usd=D("50"),
            gas_float_usd=D("25"),
            eng_days_to_live=D("1.0"),
        )
        for i in range(28)
    ]
    sel = m.select_optimal_venue_stack(large, D("300"), D("10"), zero_collateral_only=True)
    assert sel.solver_mode == "GREEDY_EFFICIENCY"
    assert sel.conservation_ok is True
    assert sel.total_launch_cost_usd <= D("300")
    assert sel.total_eng_days <= D("10")
    assert len(sel.selected_venues) == 4  # 4 * $75 = $300 exact


# ---------------------------------------------------------------------------
# 6. Fail-Closed Validation, Scrubbing & Three-Plane Isolation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("field_name", "bad_value"),
    [
        ("dex_volume_24h_usd", D("NaN")),
        ("dex_volume_24h_usd", D("sNaN")),
        ("dex_volume_24h_usd", D("Infinity")),
        ("dex_volume_24h_usd", D("-Infinity")),
        ("dex_volume_24h_usd", D("-1")),
        ("dex_volume_24h_usd", 50000.0),  # float refused
        ("dex_volume_24h_usd", True),  # bool refused
        ("lending_borrows_usd", D("NaN")),
        ("lending_borrows_usd", D("-0.01")),
        ("tvl_usd", D("-100")),
        ("tvl_usd", D("Infinity")),
        ("tvl_usd", float("nan")),
        ("pool_fragmentation_score", D("-0.01")),
        ("pool_fragmentation_score", D("1.01")),
        ("pool_fragmentation_score", D("NaN")),
        ("oev_skim_fraction", D("-0.01")),
        ("oev_skim_fraction", D("1.01")),
        ("oev_skim_fraction", D("Infinity")),
        ("competitor_saturation", D("-0.0001")),
        ("competitor_saturation", D("1.0001")),
        ("competitor_saturation", float("inf")),
        ("collateral_required_usd", D("-1")),
        ("monthly_infra_usd", D("-5")),
        ("gas_float_usd", D("-1")),
        ("eng_days_to_live", D("0")),
        ("eng_days_to_live", D("-2")),
        ("eng_days_to_live", D("NaN")),
        ("flash_fee_bps", D("-1")),
        ("flash_fee_bps", D("1001")),
        ("oev_solver_bid_share", D("-0.1")),
        ("oev_solver_bid_share", D("1.0")),
        ("oev_solver_enabled", 1),  # non-bool refused
        ("chain_family", "COSMOS"),
        ("vertical", "SANDWICH_ATTACK"),
        ("ordering_model", "MEMPOOL_MAGIC"),
        ("sealed_executor_compat", "CUSTOM_HACK"),
        ("venue_id", "   "),
        ("chain", ""),
    ],
)
def test_venue_spec_fails_closed_on_invalid_or_non_finite_fields(field_name, bad_value):
    with pytest.raises(ValueError):
        _venue(**{field_name: bad_value})


@pytest.mark.parametrize(
    ("kwargs",),
    [
        (dict(infra_tier="MAGIC_TIER"),),
        (dict(max_monthly_infra_budget_usd=D("0")),),
        (dict(max_monthly_infra_budget_usd=D("-10")),),
        (dict(max_monthly_infra_budget_usd=D("NaN")),),
        (dict(amortization_days=D("0")),),
        (dict(min_net_daily_for_deploy_usd=D("5"), min_net_daily_for_next_wave_usd=D("10")),),
        (dict(max_payback_days_deploy=D("60"), max_payback_days_next_wave=D("30")),),
        (dict(saturation_avoid_threshold=D("1.5")),),
        (dict(payback_epsilon_usd=D("0")),),
        (dict(payback_epsilon_usd=D("2")),),
    ],
)
def test_scoring_config_fails_closed_on_invalid_params(kwargs):
    with pytest.raises(ValueError):
        m.ScoringConfig(**kwargs)


def test_duplicate_venue_ids_and_invalid_portfolio_args_fail_closed():
    v = _venue(venue_id="dup_01")
    with pytest.raises(ValueError, match="duplicate venue_id"):
        m.rank_extraction_venues([v, v])

    reg = m.default_multichain_venue_registry()
    with pytest.raises(ValueError):
        m.select_optimal_venue_stack(reg, D("-10"), D("7"))
    with pytest.raises(ValueError):
        m.select_optimal_venue_stack(reg, D("NaN"), D("7"))
    with pytest.raises(ValueError):
        m.select_optimal_venue_stack(reg, D("250"), D("-1"))
    with pytest.raises(ValueError):
        m.select_optimal_venue_stack(reg, D("250"), D("7"), zero_collateral_only="yes")  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "forbidden_key",
    [
        "private_key",
        "api_key",
        "solver_key",
        "mnemonic",
        "secret",
        "customer_id",
        "customer_wallet",
        "email",
        "kyc_data",
        "bearer_token",
    ],
)
def test_forbidden_keys_raise_three_plane_isolation_error(forbidden_key):
    payload = {
        "venue_id": "bad_payload",
        "chain": "HyperEVM",
        "chain_family": m.CHAIN_FAMILY_EVM,
        "vertical": "FLASH_ARB",
        "dex_volume_24h_usd": D("1000000"),
        "lending_borrows_usd": D("0"),
        "pool_fragmentation_score": D("0.5"),
        "ordering_model": "PRIORITY_FEE_BURN",
        "oev_skim_fraction": D("0"),
        "competitor_saturation": D("0.5"),
        "sealed_executor_compat": "DROP_IN_V21",
        "collateral_required_usd": D("0"),
        "monthly_infra_usd": D("50"),
        "gas_float_usd": D("25"),
        "eng_days_to_live": D("1"),
        forbidden_key: "redacted-test-value",
    }
    with pytest.raises(m.ThreePlaneIsolationError):
        m.score_extraction_venue(payload)


def test_scrub_text_redacts_addresses_hex64_urls_tokens_and_host_paths():
    raw_addr = "0x" + ("ab" * 20)
    raw_hex64 = "0x" + ("cd" * 32)
    sample = (
        f"addr={raw_addr} key={raw_hex64} rpc=https://rpc.example/v2/secret "
        f"Bearer supersecrettoken12345 C:\\Users\\Alice\\repo /home/bob/secrets"
    )
    cleaned = m.scrub_text(sample)
    assert raw_addr not in cleaned
    assert raw_hex64 not in cleaned
    assert "rpc.example" not in cleaned
    assert "supersecrettoken12345" not in cleaned
    assert "Alice" not in cleaned
    assert "/home/bob" not in cleaned


# ---------------------------------------------------------------------------
# 7. Deterministic Causality Proof & Lookahead Negative Control
# ---------------------------------------------------------------------------


def test_prove_causality_passes_with_deterministic_prefix_sha256():
    proof1 = m.prove_causality(cuts=[2, 4, 6], seed=17)
    proof2 = m.prove_causality(cuts=[2, 4, 6], seed=17)
    assert proof1 == proof2
    assert proof1["passed"] is True
    assert proof1["offending_index"] is None
    assert set(proof1["prefix_sha256"].keys()) == {2, 4, 6}
    assert all(len(h) == 64 for h in proof1["prefix_sha256"].values())


def test_venue_ranking_digest_series_passes_replay_harness_prove_causality():
    frames = m.sample_causal_frames(8)
    proof = replay.prove_causality(m.venue_ranking_digest_series, frames, cuts=[2, 4, 6], seed=17)
    assert proof["passed"] is True
    assert proof["offending_index"] is None
    assert set(proof["prefix_sha256"]) == {2, 4, 6}
    assert all(len(h) == 64 for h in proof["prefix_sha256"].values())


def test_lookahead_future_volume_negative_control_is_caught():
    frames = m.sample_causal_frames(8)

    def leaky_series(seq):
        out = []
        base = m.venue_ranking_digest_series(seq)
        for idx, digest in enumerate(base):
            future_marker = None
            if idx + 1 < len(seq) and isinstance(seq[idx + 1], dict):
                future_marker = str(seq[idx + 1].get("now_ms"))
            leaked = m._sha256_payload({"base": str(digest), "future_now": future_marker})
            out.append(int(leaked, 16))
        return out

    p_internal = m.prove_causality(frames, cuts=[3, 5], seed=17, series_fn=leaky_series)
    assert p_internal["passed"] is False
    assert p_internal["offending_index"] == 2

    p_harness = replay.prove_causality(leaky_series, frames, cuts=[3, 5], seed=17)
    assert p_harness["passed"] is False
    assert p_harness["offending_index"] == 2


def test_digest_series_handles_malformed_and_non_monotonic_frames_fail_closed():
    frames = m.sample_causal_frames(4)
    mixed = [
        frames[0],
        {"now_ms": frames[0]["now_ms"], "venues": frames[0]["venues"]},  # non-advancing
        {"bad": "frame"},  # malformed
        frames[2],
    ]
    digests = m.venue_ranking_digest_series(mixed)
    assert len(digests) == 4
    assert digests[1] == digests[2]
    assert digests[0] != digests[1]
    assert digests[3] != digests[1]


def test_prove_causality_rejects_insufficient_frames_or_bad_cuts():
    with pytest.raises(ValueError):
        m.prove_causality([m.sample_causal_frames(2)[0]])
    with pytest.raises(ValueError):
        m.prove_causality(m.sample_causal_frames(4), cuts=[4])


# ---------------------------------------------------------------------------
# 8. Tamper-Evident Snapshot & Atomic Host-Path-Free CLI
# ---------------------------------------------------------------------------


def test_snapshot_round_trip_and_verification():
    snap = m.build_venue_scoring_snapshot()
    assert m.verify_venue_scoring_snapshot(snap) is True
    assert snap["schema"] == m.SCHEMA
    assert snap["paper_shadow_only"] is True
    assert snap["live_order_capable"] is False
    assert snap["three_plane_isolated"] is True
    assert snap["summary"]["chains_covered"] == 16
    assert snap["summary"]["evm_chains_covered"] == 13
    assert snap["summary"]["non_evm_chains_covered"] == 3
    assert snap["summary"]["verticals_covered"] == 7
    assert snap["summary"]["causality_proof_passed"] is True
    assert set(snap["portfolios"].keys()) == {"usd_250", "usd_500", "usd_1000"}
    assert snap["oev_unlock_comparison"]["flipped_positive"] is True


@pytest.mark.parametrize(
    "tamper_fn",
    [
        lambda s: s.__setitem__("now_ms", s["now_ms"] + 1),
        lambda s: s.__setitem__("live_order_capable", True),
        lambda s: s.__setitem__("paper_shadow_only", False),
        lambda s: s.__setitem__("three_plane_isolated", False),
        lambda s: s.__setitem__("schema", "apex.other.v1"),
        lambda s: s["rankings"][0].__setitem__("expected_net_daily_usd", "999999"),
        lambda s: s.__setitem__("content_sha256", "0" * 64),
        lambda s: s.__setitem__("extra_injected_key", "evil"),
    ],
)
def test_snapshot_tamper_detection_fails_verification(tamper_fn):
    snap = m.build_venue_scoring_snapshot()
    assert m.verify_venue_scoring_snapshot(snap) is True
    mutated = copy.deepcopy(snap)
    tamper_fn(mutated)
    assert m.verify_venue_scoring_snapshot(mutated) is False


def test_verify_rejects_rehashed_snapshot_with_host_path_or_raw_address():
    snap = m.build_venue_scoring_snapshot()
    for bad_str in (
        "C:\\Users\\Operator\\secret\\report.json",
        "/home/operator/apex/state.json",
        "0x" + ("12" * 20),
    ):
        tampered = copy.deepcopy(snap)
        tampered["rankings"][0]["chain"] = bad_str
        body = {k: v for k, v in tampered.items() if k != "content_sha256"}
        tampered["content_sha256"] = m._sha256_payload(body)
        assert m.verify_venue_scoring_snapshot(tampered) is False


def test_atomic_cli_writes_verified_host_path_free_json(tmp_path):
    out_file = tmp_path / "nested" / "multichain_mev_venues.json"
    proc = subprocess.run(
        [
            sys.executable,
            "-X",
            "specialize=0",
            "-m",
            "apex.multichain_mev_venue_scorer",
            "--offline-sample",
            "--out",
            str(out_file),
            "--budget",
            "200",
        ],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    assert out_file.is_file()
    # Zero leftover temp files in destination folder
    assert [p.name for p in out_file.parent.iterdir()] == ["multichain_mev_venues.json"]

    raw_text = out_file.read_text(encoding="utf-8")
    stdout_text = proc.stdout.strip()
    stdout_json = json.loads(stdout_text)
    snapshot = json.loads(raw_text)

    assert m.verify_venue_scoring_snapshot(snapshot) is True
    assert stdout_json["content_sha256"] == snapshot["content_sha256"]
    assert stdout_json["written"] is True
    assert "usd_200" in snapshot["portfolios"]
    assert "usd_250" in snapshot["portfolios"]

    # Strictly host-path-free in both JSON artifact and stdout
    assert str(tmp_path) not in raw_text
    assert str(tmp_path) not in stdout_text
    assert re.search(r"[A-Za-z]:\\", raw_text) is None
    assert re.search(r"(?:/Users/|/home/|/root/)", raw_text) is None
    assert re.search(r"0x[0-9a-fA-F]{40}", raw_text) is None


def test_cli_rejects_invalid_budget_and_negative_now_ms():
    bad_budget = subprocess.run(
        [
            sys.executable,
            "-X",
            "specialize=0",
            "-m",
            "apex.multichain_mev_venue_scorer",
            "--offline-sample",
            "--budget",
            "-50",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    assert bad_budget.returncode != 0

    bad_now = subprocess.run(
        [
            sys.executable,
            "-X",
            "specialize=0",
            "-m",
            "apex.multichain_mev_venue_scorer",
            "--offline-sample",
            "--now-ms",
            "-1",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    assert bad_now.returncode != 0

def test_solana_keeper_registry_excludes_drift():
    venue = next(v for v in m.default_multichain_venue_registry() if v.venue_id == "solana_jito_perp_keeper_liq")
    assert "drift" not in venue.notes.casefold()
    assert all(name in venue.notes for name in ("Jupiter", "Kamino", "MarginFi"))
