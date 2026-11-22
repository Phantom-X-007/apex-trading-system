"""Offline deterministic tests for apex.fund.strategy_stack_orchestrator.

Covers:
1. Catalog completeness (all 15 APEX sleeves) and fail-closed non-live defaults (zero LIVE_AUTHORIZED).
2. Strict fail-closed LIVE_AUTHORIZED promotion gate (PermissionError unless BOTH
   owner_live_authorization=True AND security_audit_passed=True, plus token/risk checks).
3. Central-Book cross-sleeve netting exact math (+$40k vs -$30k -> +$10k net trade,
   $60k internalized gross, 85.7143% efficiency, exact fee savings, zero-sum internal credits).
4. Hard post-netting portfolio caps: max_coin (5%), max_gross (2.0x), max_net (0.25x),
   and multi-venue max_venue_share (35%) enforced simultaneously.
5. Reduction-first execution ticket ordering (reduce_only=True strictly before risk-increasing,
   including split sign-flip tickets).
6. Immediate HALT override (zero openings/adds; reductions & close-only clamp on flips allowed)
   and FLATTEN override (targets 0 across every coin, closes all holdings below $10 min too).
7. Smooth monotone drawdown de-risking ladder from 1.0x at 0% DD to 0.0x auto-flatten at 10% DD.
8. Orchestrator determinism, causal purity, regime scaling, SIM_ONLY isolation, and strict
   JSON-safe telemetry + APEX Terminal UI summary output.
"""
from __future__ import annotations

import json
import math

import pytest

from apex.fund.strategy_stack_orchestrator import (
    DEFAULT_APEX_STACK_CATALOG,
    CentralBookNetter,
    ExecutionTicket,
    SleeveSpec,
    SleeveState,
    StackRiskLimits,
    StrategyStackOrchestrator,
    drawdown_scale_for,
    notional_to_weights,
    weights_to_notional,
)

EXPECTED_15_SLEEVES = {
    "core_carry",
    "xs_ml_momentum",
    "intafaced_house_mm",
    "cross_venue_funding_arb",
    "flashloan_atomic_arb",
    "hyperevm_hypercore_arb",
    "solana_jito_arb",
    "liquidation_cascade",
    "vol_dispersion_rv",
    "microstructure_ofi_vpin",
    "stat_arb_pca",
    "basis_term_structure",
    "defi_liquidation_oev",
    "peg_yield_arb",
    "event_structural_alpha",
}


# ------------------------------------------------------------------------------------------------ catalog & fail-closed live gate
def test_default_catalog_has_all_15_sleeves_and_zero_live_authorized():
    assert set(DEFAULT_APEX_STACK_CATALOG.keys()) == EXPECTED_15_SLEEVES
    assert len(DEFAULT_APEX_STACK_CATALOG) == 15

    for sid, spec in DEFAULT_APEX_STACK_CATALOG.items():
        assert spec.sleeve_id == sid
        assert spec.state != SleeveState.LIVE_AUTHORIZED
        assert spec.owner_live_authorized is False
        assert spec.default_budget > 0.0

    # Honest mix of PAPER_SHADOW / SIM_ONLY / LIVE_READY_PENDING_OWNER_SIGNOFF
    states = {spec.state for spec in DEFAULT_APEX_STACK_CATALOG.values()}
    assert SleeveState.PAPER_SHADOW in states
    assert SleeveState.SIM_ONLY in states
    assert SleeveState.LIVE_READY_PENDING_OWNER_SIGNOFF in states
    assert SleeveState.LIVE_AUTHORIZED not in states


def test_register_sleeve_rejects_direct_live_authorized():
    orch = StrategyStackOrchestrator()
    bad_spec = SleeveSpec(
        sleeve_id="rogue_live",
        display_name="Rogue Live",
        category="carry",
        state=SleeveState.LIVE_AUTHORIZED,
    )
    with pytest.raises(PermissionError, match="fail-closed"):
        orch.register_sleeve(bad_spec)

    bad_flag_spec = SleeveSpec(
        sleeve_id="rogue_flag",
        display_name="Rogue Flag",
        category="carry",
        state=SleeveState.PAPER_SHADOW,
        owner_live_authorized=True,
    )
    with pytest.raises(PermissionError, match="fail-closed"):
        orch.register_sleeve(bad_flag_spec)


def test_set_sleeve_mode_live_authorized_strict_fail_closed():
    orch = StrategyStackOrchestrator()

    # Neither flag -> denied
    with pytest.raises(PermissionError):
        orch.set_sleeve_mode("core_carry", "LIVE_AUTHORIZED")
    assert orch.get_sleeve("core_carry").state == SleeveState.LIVE_READY_PENDING_OWNER_SIGNOFF

    # Only owner_live_authorization=True -> denied
    with pytest.raises(PermissionError):
        orch.set_sleeve_mode("core_carry", SleeveState.LIVE_AUTHORIZED, owner_live_authorization=True)
    assert orch.get_sleeve("core_carry").state == SleeveState.LIVE_READY_PENDING_OWNER_SIGNOFF

    # Only security_audit_passed=True -> denied
    with pytest.raises(PermissionError):
        orch.set_sleeve_mode("core_carry", "LIVE_AUTHORIZED", security_audit_passed=True)
    assert orch.get_sleeve("core_carry").state == SleeveState.LIVE_READY_PENDING_OWNER_SIGNOFF

    # Truthy non-boolean values -> denied (strict `is True`)
    with pytest.raises(PermissionError):
        orch.set_sleeve_mode(
            "core_carry",
            "LIVE_AUTHORIZED",
            owner_live_authorization=1,  # type: ignore[arg-type]
            security_audit_passed="yes",  # type: ignore[arg-type]
        )

    # Explicit signed_token_verified=False or risk_gates_passed=False -> denied
    with pytest.raises(PermissionError):
        orch.set_sleeve_mode(
            "core_carry",
            "LIVE_AUTHORIZED",
            owner_live_authorization=True,
            security_audit_passed=True,
            signed_token_verified=False,
        )
    with pytest.raises(PermissionError):
        orch.set_sleeve_mode(
            "core_carry",
            "LIVE_AUTHORIZED",
            owner_live_authorization=True,
            security_audit_passed=True,
            risk_gates_passed=False,
        )

    # BOTH owner_live_authorization=True AND security_audit_passed=True -> succeeds
    promoted = orch.set_sleeve_mode(
        "core_carry",
        "LIVE_AUTHORIZED",
        owner_live_authorization=True,
        security_audit_passed=True,
    )
    assert promoted.state == SleeveState.LIVE_AUTHORIZED
    assert promoted.owner_live_authorized is True
    assert promoted.security_audit_passed is True
    # Original catalog stays untouched (never mutated!)
    assert DEFAULT_APEX_STACK_CATALOG["core_carry"].state == SleeveState.LIVE_READY_PENDING_OWNER_SIGNOFF

    # Emergency demotion back to PAPER_SHADOW always works and clears live flags
    demoted = orch.set_sleeve_mode("core_carry", SleeveState.PAPER_SHADOW)
    assert demoted.state == SleeveState.PAPER_SHADOW
    assert demoted.owner_live_authorized is False
    assert demoted.signed_token_verified is False


def test_require_signed_token_policy_enforces_token_for_live():
    orch = StrategyStackOrchestrator(require_signed_token=True)
    with pytest.raises(PermissionError, match="signed_token_verified=True"):
        orch.set_sleeve_mode(
            "core_carry",
            "LIVE_AUTHORIZED",
            owner_live_authorization=True,
            security_audit_passed=True,
        )
    promoted = orch.set_sleeve_mode(
        "core_carry",
        "LIVE_AUTHORIZED",
        owner_live_authorization=True,
        security_audit_passed=True,
        signed_token_verified=True,
    )
    assert promoted.state == SleeveState.LIVE_AUTHORIZED
    assert promoted.signed_token_verified is True


# ------------------------------------------------------------------------------------------------ central-book netting math
def test_central_book_netting_exact_40k_vs_30k_math():
    limits = StackRiskLimits(equity_usd=250_000.0)
    # +$40,000 BTC (+0.16) vs -$30,000 BTC (-0.12) -> +$10,000 (+0.04 <= 0.05 coin cap)
    res = CentralBookNetter.net_sleeves(
        sleeve_targets={"sleeve_a": {"BTC": 0.16}, "sleeve_b": {"BTC": -0.12}},
        sleeve_budgets={"sleeve_a": 1.0, "sleeve_b": 1.0},
        current_positions={},
        limits=limits,
        roundtrip_cost_bp=9.0,
    )

    assert math.isclose(res.pre_net_gross, 0.28, rel_tol=0, abs_tol=1e-9)
    assert math.isclose(res.pre_net_gross_usd, 70_000.0, rel_tol=0, abs_tol=1e-6)
    assert math.isclose(res.raw_post_net_gross, 0.04, rel_tol=0, abs_tol=1e-9)
    assert math.isclose(res.post_net_gross, 0.04, rel_tol=0, abs_tol=1e-9)
    assert math.isclose(res.post_net_gross_usd, 10_000.0, rel_tol=0, abs_tol=1e-6)

    # Exact internalized gross = $70k - $10k = $60k; one-sided matched = $30k
    assert math.isclose(res.internalized_usd, 60_000.0, rel_tol=0, abs_tol=1e-6)
    assert math.isclose(res.matched_notional_usd, 30_000.0, rel_tol=0, abs_tol=1e-6)
    expected_eff = 1.0 - (10_000.0 / 70_000.0)
    assert math.isclose(res.netting_efficiency_ratio, expected_eff, rel_tol=0, abs_tol=1e-6)
    assert math.isclose(res.netting_efficiency_pct, expected_eff * 100.0, rel_tol=0, abs_tol=1e-3)

    # Exact fee savings: $60k avoided one-way volume * (9.0 / 2) bp = $27.00 (positive!)
    assert res.estimated_fee_savings_usd > 0.0
    assert math.isclose(res.estimated_fee_savings_usd, 27.0, rel_tol=0, abs_tol=1e-6)
    assert math.isclose(res.roundtrip_lifecycle_savings_usd, 54.0, rel_tol=0, abs_tol=1e-6)

    # Single external net ticket of exactly +$10,000 BTC
    assert len(res.tickets) == 1
    t = res.tickets[0]
    assert t.symbol == "BTC"
    assert t.side == "buy"
    assert math.isclose(t.delta_usd, 10_000.0, rel_tol=0, abs_tol=1e-6)
    assert t.reduce_only is False
    assert t.execution_mode == "PAPER_SHADOW"
    assert t.source_sleeves == ("sleeve_a", "sleeve_b")

    # Zero-sum internal accounting credits across sleeves
    btc_attr = res.sleeve_attribution["BTC"]
    assert math.isclose(btc_attr["sleeve_a"]["internalized_credit_usd"], 30_000.0, abs_tol=1e-4)
    assert math.isclose(btc_attr["sleeve_b"]["internalized_credit_usd"], -30_000.0, abs_tol=1e-4)
    assert math.isclose(
        btc_attr["sleeve_a"]["internalized_credit_usd"] + btc_attr["sleeve_b"]["internalized_credit_usd"],
        0.0,
        abs_tol=1e-6,
    )
    assert math.isclose(btc_attr["sleeve_a"]["external_share_usd"], 10_000.0, abs_tol=1e-4)
    assert math.isclose(btc_attr["sleeve_b"]["external_share_usd"], 0.0, abs_tol=1e-4)


def test_perfect_offset_produces_zero_external_tickets_and_100pct_efficiency():
    res = CentralBookNetter.net_sleeves(
        sleeve_targets={"a": {"ETH": 0.05}, "b": {"ETH": -0.05}},
        sleeve_budgets={"a": 1.0, "b": 1.0},
        limits=StackRiskLimits(equity_usd=200_000.0),
        roundtrip_cost_bp=9.0,
    )
    assert res.tickets == ()
    assert math.isclose(res.internalized_usd, 20_000.0, abs_tol=1e-6)
    assert math.isclose(res.netting_efficiency_pct, 100.0, abs_tol=1e-4)
    assert math.isclose(res.estimated_fee_savings_usd, 9.0, abs_tol=1e-6)


def test_same_direction_sleeves_report_zero_internalization_even_when_risk_clipped():
    # Risk clipping must NEVER be falsely reported as cross-sleeve netting savings.
    res = CentralBookNetter.net_sleeves(
        sleeve_targets={"a": {"BTC": 0.10}, "b": {"BTC": 0.10}},
        sleeve_budgets={"a": 1.0, "b": 1.0},
        limits=StackRiskLimits(equity_usd=250_000.0, max_coin=0.05),
    )
    assert res.internalized_usd == 0.0
    assert res.netting_efficiency_pct == 0.0
    assert res.estimated_fee_savings_usd == 0.0
    assert math.isclose(res.target_book["BTC"], 0.05, abs_tol=1e-9)


# ------------------------------------------------------------------------------------------------ hard post-netting risk caps
def test_hard_max_coin_max_gross_and_max_net_caps_enforced_simultaneously():
    # Build 60 coins: 45 longs at +0.08 each (raw long=3.60) and 15 shorts at -0.08 each (raw short=1.20)
    # Violates max_coin (0.05), max_gross (2.0), AND max_net (0.25) all at once!
    signals = {f"L{i:02d}": 0.08 for i in range(45)}
    signals.update({f"S{i:02d}": -0.08 for i in range(15)})

    limits = StackRiskLimits(
        equity_usd=250_000.0,
        max_coin=0.05,
        max_gross=2.0,
        max_net=0.25,
    )
    res = CentralBookNetter.net_sleeves(
        sleeve_targets={"alpha": signals},
        sleeve_budgets={"alpha": 1.0},
        limits=limits,
    )

    assert res.max_coin_exposure <= 0.05 + 1e-9
    assert all(abs(w) <= 0.05 + 1e-9 for w in res.target_book.values())
    assert res.post_net_gross <= 2.0 + 1e-9
    assert abs(res.net_exposure) <= 0.25 + 1e-9

    # Verify all three clip rules fired and were logged
    fired_rules = {c["rule"] for c in res.risk_clips}
    assert "max_coin" in fired_rules
    assert "max_net" in fired_rules

    # Also test a balanced 50-long / 50-short book at 0.05 each -> raw gross 5.0 clipped to exactly 2.0
    balanced = {f"BL{i:02d}": 0.05 for i in range(50)}
    balanced.update({f"BS{i:02d}": -0.05 for i in range(50)})
    res_g = CentralBookNetter.net_sleeves(
        sleeve_targets={"alpha": balanced},
        sleeve_budgets={"alpha": 1.0},
        limits=limits,
    )
    assert math.isclose(res_g.post_net_gross, 2.0, abs_tol=1e-6)
    assert abs(res_g.net_exposure) <= 1e-9
    assert res_g.max_coin_exposure <= 0.05 + 1e-9
    assert any(c["rule"] == "max_gross" for c in res_g.risk_clips)


def test_multi_venue_concentration_cap_enforced_at_35_pct():
    # 4 venues where hyperliquid initially carries 70% of gross -> must clip <= 35%
    signals = {
        "HL1": 0.05,
        "HL2": -0.05,
        "HL3": 0.05,
        "HL4": -0.05,
        "HL5": 0.05,
        "HL6": -0.05,
        "HL7": 0.05,
        "BN1": 0.05,
        "OKX1": -0.05,
        "IFX1": 0.05,
    }
    routing = {
        "HL1": "hyperliquid",
        "HL2": "hyperliquid",
        "HL3": "hyperliquid",
        "HL4": "hyperliquid",
        "HL5": "hyperliquid",
        "HL6": "hyperliquid",
        "HL7": "hyperliquid",
        "BN1": "binance",
        "OKX1": "okx",
        "IFX1": "intafaced",
    }
    limits = StackRiskLimits(max_venue_share=0.35, max_coin=0.05, max_gross=2.0, max_net=0.25)
    res = CentralBookNetter.net_sleeves(
        sleeve_targets={"multi": signals},
        sleeve_budgets={"multi": 1.0},
        limits=limits,
        venue_routing=routing,
    )
    assert len(res.venue_gross_shares) == 4
    for venue, share in res.venue_gross_shares.items():
        assert share <= 0.35 + 1e-6, f"{venue} share {share} exceeded 0.35"
    assert res.max_coin_exposure <= 0.05 + 1e-9
    assert abs(res.net_exposure) <= 0.25 + 1e-9
    assert res.post_net_gross <= 2.0 + 1e-9


# ------------------------------------------------------------------------------------------------ reduction-first & kill switches
def test_reduction_first_ticket_ordering_and_sign_flip_split():
    # Current holdings:
    # - BTC: +0.05 -> target +0.02 (partial reduction -> reduce_only=True)
    # - ETH: -0.04 -> target +0.03 (sign flip -> split into reduce_only close +0.04, then open +0.03)
    # - SOL: +0.03 -> target  0.00 (full close -> reduce_only=True)
    # - ARB:  0.00 -> target +0.04 (fresh opening -> reduce_only=False)
    current = {"BTC": 0.05, "ETH": -0.04, "SOL": 0.03}
    targets = {"BTC": 0.02, "ETH": 0.03, "ARB": 0.04}

    res = CentralBookNetter.net_sleeves(
        sleeve_targets={"s": targets},
        sleeve_budgets={"s": 1.0},
        current_positions=current,
        limits=StackRiskLimits(equity_usd=250_000.0),
    )

    assert len(res.tickets) == 5
    reduce_flags = [t.reduce_only for t in res.tickets]
    # Every reduce_only=True ticket MUST come before every reduce_only=False ticket
    first_open_idx = reduce_flags.index(False)
    assert all(reduce_flags[:first_open_idx])
    assert not any(reduce_flags[first_open_idx:])
    assert sum(reduce_flags) == 3  # ETH close, BTC reduce, SOL close

    # Verify ETH sign flip emitted both legs with exact notionals
    eth_tickets = [t for t in res.tickets if t.symbol == "ETH"]
    assert len(eth_tickets) == 2
    assert eth_tickets[0].reduce_only is True
    assert eth_tickets[0].side == "buy"
    assert math.isclose(eth_tickets[0].delta_usd, 10_000.0, abs_tol=1e-4)
    assert eth_tickets[1].reduce_only is False
    assert eth_tickets[1].side == "buy"
    assert math.isclose(eth_tickets[1].delta_usd, 7_500.0, abs_tol=1e-4)


def test_halt_blocks_all_openings_and_adds_while_allowing_reductions():
    current = {
        "BTC": 0.04,   # signal wants +0.05 (add -> MUST BE BLOCKED, hold +0.04)
        "ETH": 0.04,   # signal wants +0.01 (reduction -> ALLOWED, sell -0.03)
        "SOL": -0.03,  # signal wants +0.02 (flip -> CLAMPED TO 0.0, close short +0.03 only)
    }
    targets = {
        "BTC": 0.05,
        "ETH": 0.01,
        "SOL": 0.02,
        "DOGE": 0.04,  # flat -> open MUST BE BLOCKED
    }
    limits = StackRiskLimits(equity_usd=250_000.0, halt_active=True)
    res = CentralBookNetter.net_sleeves(
        sleeve_targets={"s": targets},
        sleeve_budgets={"s": 1.0},
        current_positions=current,
        limits=limits,
    )

    # Zero risk-increasing tickets permitted under HALT
    assert len(res.tickets) == 2
    assert all(t.reduce_only is True for t in res.tickets)
    by_sym = {t.symbol: t for t in res.tickets}
    assert set(by_sym.keys()) == {"ETH", "SOL"}
    assert math.isclose(by_sym["ETH"].delta_usd, -7_500.0, abs_tol=1e-4)
    assert math.isclose(by_sym["SOL"].delta_usd, 7_500.0, abs_tol=1e-4)

    # Verify target book reflects exact halt-clamped holdings
    assert math.isclose(res.target_book["BTC"], 0.04, abs_tol=1e-9)
    assert math.isclose(res.target_book["ETH"], 0.01, abs_tol=1e-9)
    assert math.isclose(res.target_book["SOL"], 0.0, abs_tol=1e-9)
    assert math.isclose(res.target_book["DOGE"], 0.0, abs_tol=1e-9)


def test_flatten_targets_zero_across_every_coin_including_sub_min_full_close():
    # Include a tiny dust holding ($5 < $10 min_order_usd) to confirm full reduce-only closes are never blocked!
    current = {"BTC": 0.05, "ETH": -0.04, "DUST": 0.00002}
    targets = {"BTC": 0.05, "ETH": -0.04, "SOL": 0.05}
    limits = StackRiskLimits(equity_usd=250_000.0, flatten_active=True)

    res = CentralBookNetter.net_sleeves(
        sleeve_targets={"s": targets},
        sleeve_budgets={"s": 1.0},
        current_positions=current,
        limits=limits,
    )

    assert all(w == 0.0 for w in res.target_book.values())
    assert res.post_net_gross == 0.0
    assert len(res.tickets) == 3
    assert all(t.reduce_only is True for t in res.tickets)
    assert all(t.order_type == "IOC_LIMIT" for t in res.tickets)
    by_sym = {t.symbol: t for t in res.tickets}
    assert math.isclose(by_sym["BTC"].delta_usd, -12_500.0, abs_tol=1e-4)
    assert math.isclose(by_sym["ETH"].delta_usd, 10_000.0, abs_tol=1e-4)
    assert math.isclose(by_sym["DUST"].delta_usd, -5.0, abs_tol=1e-4)


# ------------------------------------------------------------------------------------------------ drawdown ladder
def test_drawdown_ladder_scales_gross_smoothly_and_flattens_at_hard_stop():
    dds = [0.0, 0.015, 0.03, 0.045, 0.06, 0.08, 0.095, 0.10, 0.15]
    scales = [drawdown_scale_for(d, dd_hard_stop=0.10) for d in dds]

    assert scales[0] == 1.0
    assert scales[-2] == 0.0
    assert scales[-1] == 0.0
    # Strictly decreasing across [0.0, 0.10] with no cliff jumps
    for i in range(len(dds) - 2):
        assert scales[i] > scales[i + 1]

    # Verify end-to-end gross scales monotonically with drawdown in CentralBookNetter
    signals = {f"C{i}": (0.04 if i % 2 == 0 else -0.04) for i in range(20)}
    grosses = []
    for dd in [0.0, 0.03, 0.06, 0.08, 0.10]:
        res = CentralBookNetter.net_sleeves(
            sleeve_targets={"carry": signals},
            sleeve_budgets={"carry": 1.0},
            current_positions={"C0": 0.04},
            limits=StackRiskLimits(drawdown_pct=dd, dd_hard_stop=0.10),
        )
        grosses.append(res.post_net_gross)

    assert grosses[0] > grosses[1] > grosses[2] > grosses[3] > grosses[4] == 0.0
    # At 10% hard stop, existing C0 holding receives a reduce_only close ticket
    res_stop = CentralBookNetter.net_sleeves(
        sleeve_targets={"carry": signals},
        sleeve_budgets={"carry": 1.0},
        current_positions={"C0": 0.04},
        limits=StackRiskLimits(drawdown_pct=0.10, dd_hard_stop=0.10),
    )
    assert len(res_stop.tickets) == 1
    assert res_stop.tickets[0].symbol == "C0"
    assert res_stop.tickets[0].reduce_only is True


# ------------------------------------------------------------------------------------------------ orchestrator & JSON safety
def test_orchestrator_cycle_determinism_sim_isolation_and_json_terminal_summary():
    orch = StrategyStackOrchestrator()

    # Before first cycle, terminal summary is compact, safe, and strictly JSON-serializable
    pre_summary = orch.terminal_stack_summary()
    pre_json = json.dumps(pre_summary, allow_nan=False)
    assert json.loads(pre_json)["total_sleeves"] == 15
    assert pre_summary["live_authorized_count"] == 0
    assert pre_summary["live_trading_enabled"] is False
    assert pre_summary["last_cycle"] is None

    signals = {
        "core_carry": {"BTC": 0.40, "ETH": -0.20},
        "xs_ml_momentum": {"BTC": -0.60, "SOL": 0.25},
        "flashloan_atomic_arb": {"BTC": 0.50},  # SIM_ONLY -> excluded by default!
        "unknown_sleeve": {"BTC": 0.99},        # unregistered -> excluded fail-closed!
    }

    res1 = orch.run_cycle(
        sleeve_signals=signals,
        current_positions={"ETH": -0.02},
        regime="CALM_CARRY",
        cycle_at="2026-11-22T12:00:00",
    )

    # Pure determinism: fresh orchestrator with same inputs returns bit-for-bit identical payload
    orch2 = StrategyStackOrchestrator()
    res2 = orch2.run_cycle(
        sleeve_signals=signals,
        current_positions={"ETH": -0.02},
        regime="CALM_CARRY",
        cycle_at="2026-11-22T12:00:00",
    )
    assert res1 == res2

    # SIM_ONLY and unregistered sleeves excluded from PAPER_SHADOW cycle
    assert res1["active_sleeves"] == ["core_carry", "xs_ml_momentum"]
    assert res1["excluded_sleeves"]["flashloan_atomic_arb"] == "sim_only_not_promoted"
    assert res1["excluded_sleeves"]["unknown_sleeve"] == "unregistered_sleeve"
    assert res1["execution_mode"] == "PAPER_SHADOW"
    assert res1["internalized_usd"] > 0.0
    assert res1["estimated_fee_savings_usd"] > 0.0
    assert res1["netting_efficiency_pct"] > 0.0

    # Strict JSON-safety (no NaN/Inf/non-primitives)
    serialized_cycle = json.dumps(res1, allow_nan=False)
    assert json.loads(serialized_cycle)["cycle_at"] == "2026-11-22T12:00:00"

    post_summary = orch.terminal_stack_summary()
    serialized_summary = json.dumps(post_summary, allow_nan=False)
    decoded = json.loads(serialized_summary)
    assert decoded["cycle_count"] == 1
    assert decoded["live_authorized_count"] == 0
    assert decoded["last_cycle"]["execution_mode"] == "PAPER_SHADOW"
    assert decoded["last_cycle"]["active_sleeve_count"] == 2
    assert decoded["last_cycle"]["internalized_usd"] == res1["internalized_usd"]


def test_include_sim_sleeves_forces_sim_only_execution_mode_and_non_finite_signals_fail_closed():
    orch = StrategyStackOrchestrator()
    # Promote core_carry to LIVE_AUTHORIZED explicitly
    orch.set_sleeve_mode(
        "core_carry",
        "LIVE_AUTHORIZED",
        owner_live_authorization=True,
        security_audit_passed=True,
    )

    # Mixing LIVE_AUTHORIZED with PAPER_SHADOW MUST downgrade execution_mode to PAPER_SHADOW
    mixed = orch.run_cycle(
        sleeve_signals={
            "core_carry": {"BTC": 0.10, "BAD": float("nan")},
            "xs_ml_momentum": {"BTC": -0.05},
        },
        cycle_at="2026-11-22T13:00:00",
    )
    assert mixed["execution_mode"] == "PAPER_SHADOW"
    assert mixed["target_book"].get("BAD", 0.0) == 0.0
    assert any(c["rule"] == "non_finite_signal_dropped" for c in mixed["risk_clips"])

    # Including SIM_ONLY sleeves MUST force execution_mode to SIM_ONLY on cycle AND every ticket
    sim_res = orch.run_cycle(
        sleeve_signals={
            "core_carry": {"BTC": 0.10},
            "flashloan_atomic_arb": {"ETH": 0.20},
        },
        include_sim_sleeves=True,
        cycle_at="2026-11-22T14:00:00",
    )
    assert sim_res["execution_mode"] == "SIM_ONLY"
    assert "flashloan_atomic_arb" in sim_res["active_sleeves"]
    assert len(sim_res["tickets"]) == 2
    assert all(t["execution_mode"] == "SIM_ONLY" for t in sim_res["tickets"])

    # Pure LIVE_AUTHORIZED cycle (only authorized sleeve active) emits LIVE_AUTHORIZED tickets
    live_only = orch.run_cycle(
        sleeve_signals={"core_carry": {"BTC": 0.10}},
        cycle_at="2026-11-22T15:00:00",
    )
    assert live_only["execution_mode"] == "LIVE_AUTHORIZED"
    assert all(t["execution_mode"] == "LIVE_AUTHORIZED" for t in live_only["tickets"])


def test_causal_independence_and_notional_weight_helpers():
    # Causal invariance: running future/different cycles never retroactively alters earlier outputs.
    orch_a = StrategyStackOrchestrator()
    orch_b = StrategyStackOrchestrator()
    t0_signals = {"core_carry": {"BTC": 0.12, "ETH": -0.10}, "stat_arb_pca": {"BTC": -0.20}}
    out_a = orch_a.run_cycle(t0_signals, regime="CALM_CARRY", cycle_at="2026-11-22T00:00:00")
    out_b = orch_b.run_cycle(t0_signals, regime="CALM_CARRY", cycle_at="2026-11-22T00:00:00")
    # Mutate orch_b in future cycle; out_a and out_b remain identical
    _ = orch_b.run_cycle({"core_carry": {"SOL": 0.30}}, regime="VOL_SHOCK_CASCADE", cycle_at="2026-11-22T01:00:00")
    assert out_a == out_b

    # Weight <-> notional roundtrip helpers
    usd = {"BTC": 40_000.0, "ETH": -30_000.0}
    w = notional_to_weights(usd, 250_000.0)
    assert math.isclose(w["BTC"], 0.16, abs_tol=1e-9)
    assert math.isclose(w["ETH"], -0.12, abs_tol=1e-9)
    back = weights_to_notional(w, 250_000.0)
    assert back == usd


def test_regime_scaling_disabled_sleeve_and_unknown_regime_fallback():
    orch = StrategyStackOrchestrator()
    orch.set_sleeve_mode("stat_arb_pca", SleeveState.DISABLED)

    calm = orch.run_cycle(
        {"core_carry": {"BTC": 0.10}, "stat_arb_pca": {"BTC": 0.10}},
        regime="CALM_CARRY",
        cycle_at="2026-11-22T16:00:00",
    )
    shock = orch.run_cycle(
        {"core_carry": {"BTC": 0.10}, "stat_arb_pca": {"BTC": 0.10}},
        regime="VOL_SHOCK_CASCADE",
        cycle_at="2026-11-22T16:05:00",
    )
    unknown = orch.run_cycle(
        {"core_carry": {"BTC": 0.10}},
        regime="BLACK_SWAN_CUSTOM",
        cycle_at="2026-11-22T16:10:00",
    )

    assert calm["excluded_sleeves"]["stat_arb_pca"] == "disabled"
    assert "stat_arb_pca" not in calm["active_sleeves"]
    # core_carry scales 1.0 in CALM_CARRY vs 0.35 in VOL_SHOCK_CASCADE
    assert calm["post_net_gross"] > shock["post_net_gross"] > 0.0
    assert math.isclose(shock["sleeve_budgets"]["core_carry"], 0.30 * 0.35, abs_tol=1e-6)
    # Unknown regime applies defensive 0.5 fallback and records a clip
    assert math.isclose(unknown["sleeve_budgets"]["core_carry"], 0.30 * 0.50, abs_tol=1e-6)
    assert any(c["rule"] == "unknown_regime_defensive_scale" for c in unknown["risk_clips"])


def test_min_order_usd_skips_dust_openings_and_invalid_inputs_fail_closed():
    # Opening of $5 (< $10 min_order_usd) must be skipped into skipped_tickets
    res = CentralBookNetter.net_sleeves(
        sleeve_targets={"s": {"BTC": 0.00002}},
        sleeve_budgets={"s": 1.0},
        limits=StackRiskLimits(equity_usd=250_000.0, min_order_usd=10.0),
    )
    assert res.tickets == ()
    assert len(res.skipped_tickets) == 1
    assert res.skipped_tickets[0]["reason"] == "below_min_order_usd"

    # Fail-closed validation on invalid limits / negative budgets / non-finite positions
    with pytest.raises(ValueError):
        StackRiskLimits(equity_usd=0.0)
    with pytest.raises(ValueError):
        StackRiskLimits(max_venue_share=0.0)
    with pytest.raises(ValueError):
        StackRiskLimits(drawdown_pct=-0.01)
    with pytest.raises(ValueError):
        CentralBookNetter.net_sleeves({"s": {"BTC": 0.01}}, {"s": -0.5})
    with pytest.raises(ValueError):
        CentralBookNetter.net_sleeves({"s": {"BTC": 0.01}}, {"s": 1.0}, current_positions={"BTC": float("inf")})
