"""Comprehensive Wave 30-A test suite: Unified Risk x Credit x Margin x Factor x SLA x Surveillance Mesh."""
from __future__ import annotations

import ast
import copy
import json
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest

from apex import compliance_surveillance as cs
from apex import counterparty_credit_engine as cce
from apex import factor_hedge_engine as fhe
from apex import margin_tier_engine as mte
from apex import unified_risk_credit_mesh as mesh
from apex import venue_sla_engine as vse
from apex.fund import portfolio_risk_engine as pre
from apex.replay_harness import prove_causality

D = Decimal
NOW = mesh.SAMPLE_NOW_MS
ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# Fixtures & clean baseline builders
# ---------------------------------------------------------------------------


def _nominal_inputs(now_ms: int = NOW) -> dict:
    return {
        "now_ms": now_ms,
        "portfolio_risk": mesh.PortfolioRiskInput(
            timestamp_ms=now_ms - 1_000,
            var_95_pct=D("0.80"),
            var_99_pct=D("1.20"),
            es_99_pct=D("1.80"),
            dd_velocity_pct_per_day=D("0.30"),
            stress_loss_pct=D("5.00"),
            survived_crises_count=7,
            crises_total=7,
            risk_grade="A",
        ),
        "counterparty_credit": mesh.CounterpartyCreditInput(
            timestamp_ms=now_ms - 2_000,
            total_fund_nav_usd=D("1000000"),
            counterparties=(
                mesh.CounterpartyVenueCreditRow(
                    venue="hyperliquid",
                    custody_type="SELF_CUSTODY_ONCHAIN",
                    nav_exposure_usd=D("250000"),
                    por_coverage_ratio=D("1.15"),
                    clean_reserve_pct=D("100"),
                    outflow_24h_pct=D("1.0"),
                    withdrawal_latency_min=D("2"),
                    withdrawals_halted=False,
                    timestamp_ms=now_ms - 2_000,
                ),
                mesh.CounterpartyVenueCreditRow(
                    venue="binance",
                    custody_type="CEX_CUSTODIAL",
                    nav_exposure_usd=D("200000"),
                    por_coverage_ratio=D("1.12"),
                    clean_reserve_pct=D("98"),
                    outflow_24h_pct=D("1.5"),
                    withdrawal_latency_min=D("5"),
                    withdrawals_halted=False,
                    timestamp_ms=now_ms - 2_000,
                ),
            ),
            contagion_solvency_grade="FORTRESS",
        ),
        "margin_tier": mesh.MarginTierInput(
            timestamp_ms=now_ms - 1_000,
            symbol="BTC",
            venue="hyperliquid",
            position_notional_usd=D("150000"),
            max_single_position_usd=D("2000000"),
            tier_cliff_distance_pct=D("55"),
            margin_buffer_pct=D("60"),
            leverage_utilization_pct=D("30"),
            oi_utilization=D("0.40"),
            worst_survival_grade="SAFE",
        ),
        "factor_hedge": mesh.FactorHedgeInput(
            timestamp_ms=now_ms - 1_000,
            gross_notional_usd=D("450000"),
            factor_exposures={
                "BTC_BETA": D("0.10"),
                "ETH_BETA": D("0.08"),
                "ALT_BETA": D("-0.05"),
                "EQUITY_BETA": D("0.04"),
            },
            factor_variance_share_pct=D("25"),
            available_hedge_venues=("hyperliquid", "binance"),
        ),
        "venue_sla": mesh.VenueSLAInput(
            timestamp_ms=now_ms - 1_000,
            venues=(
                mesh.VenueSLARow(venue="hyperliquid", timestamp_ms=now_ms - 1_000),
                mesh.VenueSLARow(venue="binance", timestamp_ms=now_ms - 1_000),
            ),
        ),
        "surveillance": mesh.SurveillanceInput(
            timestamp_ms=now_ms - 1_000,
            compliance_verdict="CLEAR",
        ),
    }


# ---------------------------------------------------------------------------
# 1. Constitutional Lane A & Static Import Purity Tests
# ---------------------------------------------------------------------------


def test_constitutional_flags_and_zero_live_or_network_imports():
    assert mesh.PAPER_SHADOW_ONLY is True
    assert mesh.LIVE_ORDER_CAPABLE is False
    assert mesh.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert mesh.THREE_PLANE_ISOLATED is True
    assert mesh.PROHIBITS_PRICE_PUSHING is True
    assert mesh.SCHEMA == "apex.unified_risk_credit_mesh.v1"

    tree = ast.parse((ROOT / "apex" / "unified_risk_credit_mesh.py").read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
    forbidden_prefixes = (
        "apex.live", "apex.desk.execution", "apex.fund.ledger", "apex.ratelimit",
        "apex.risk_guardrails", "requests", "urllib", "httpx", "aiohttp",
        "socket", "http", "websocket", "ccxt", "eth_account", "web3", "solders", "solana",
    )
    assert not [m for m in imported if m.startswith(forbidden_prefixes)]
    assert "time" not in imported


# ---------------------------------------------------------------------------
# 2. Nominal 6-Pillar Snapshot, Canonical SHA-256 Verification & Tamper Check
# ---------------------------------------------------------------------------


def test_nominal_mesh_snapshot_verifies_and_detects_tampering():
    snap = mesh.build_unified_risk_credit_mesh_snapshot(**_nominal_inputs())
    assert snap["schema"] == "apex.unified_risk_credit_mesh.v1"
    assert snap["paper_shadow_only"] is True
    assert snap["live_order_capable"] is False
    assert snap["drift_executable_allowed"] is False
    assert snap["mesh_defcon"] == mesh.DEFCON_5_NOMINAL
    assert snap["global_gross_cap_multiplier"] == "1.0000"
    assert snap["quarantined_venues"] == []
    assert snap["fail_closed_pillars"] == []
    assert snap["required_factor_hedge"]["hedge_required"] is False
    assert mesh.verify_unified_risk_credit_mesh_snapshot(snap) is True

    # Ensure strictly JSON-safe without NaN
    encoded = json.dumps(snap, allow_nan=False)
    assert json.loads(encoded) == snap

    # Tamper detection
    tampered = copy.deepcopy(snap)
    tampered["global_gross_cap_multiplier"] = "0.9999"
    assert mesh.verify_unified_risk_credit_mesh_snapshot(tampered) is False

    tampered_live = copy.deepcopy(snap)
    tampered_live["live_order_capable"] = True
    assert mesh.verify_unified_risk_credit_mesh_snapshot(tampered_live) is False


# ---------------------------------------------------------------------------
# 3. Individual 6 Pillars Escalation Tests
# ---------------------------------------------------------------------------


def test_pillar1_portfolio_risk_var_es_dd_velocity_and_stress_escalation():
    base = _nominal_inputs()
    # High ES + fast DD velocity -> SEVERE
    base["portfolio_risk"] = replace(
        base["portfolio_risk"],
        var_99_pct=D("6.50"),
        es_99_pct=D("9.00"),
        dd_velocity_pct_per_day=D("5.50"),
        stress_loss_pct=D("38.00"),
        liquidation_vulnerable_venues=("okx",),
    )
    snap = mesh.build_unified_risk_credit_mesh_snapshot(**base)
    p1 = snap["pillars"]["portfolio_risk"]
    assert p1["pillar_defcon"] == mesh.DEFCON_2_SEVERE
    assert snap["mesh_defcon"] == mesh.DEFCON_2_SEVERE
    assert D(snap["global_gross_cap_multiplier"]) <= D("0.2500")
    assert "okx" in snap["reduce_only_venues"]

    # Extreme crisis lockdown
    base["portfolio_risk"] = replace(
        base["portfolio_risk"],
        var_99_pct=D("11.00"),
        es_99_pct=D("14.00"),
        stress_loss_pct=D("55.00"),
        risk_grade="F",
    )
    snap_lock = mesh.build_unified_risk_credit_mesh_snapshot(**base)
    assert snap_lock["mesh_defcon"] == mesh.DEFCON_1_LOCKDOWN
    assert snap_lock["global_gross_cap_multiplier"] == "0.0000"


def test_pillar2_counterparty_credit_solvency_withdrawal_halt_and_drift_hard_block():
    base = _nominal_inputs()
    # Drift injected with artificially perfect solvency metrics AND zero exposure -> STILL hard-blocked!
    drift_row = mesh.CounterpartyVenueCreditRow(
        venue="drift_v2",
        custody_type="SELF_CUSTODY_ONCHAIN",
        nav_exposure_usd=D("0"),
        por_coverage_ratio=D("2.00"),
        clean_reserve_pct=D("100"),
        outflow_24h_pct=D("0"),
        withdrawal_latency_min=D("0"),
        withdrawals_halted=False,
        timestamp_ms=NOW - 1_000,
        program_id=mesh.DRIFT_PROGRAM_ID,
    )
    base["counterparty_credit"] = replace(
        base["counterparty_credit"],
        counterparties=base["counterparty_credit"].counterparties + (drift_row,),
    )
    snap = mesh.build_unified_risk_credit_mesh_snapshot(**base)
    assert "drift_v2" in snap["quarantined_venues"]
    assert "drift_v2" in snap["drift_hard_blocked_venues"]
    assert "DRIFT_HARD_BLOCKED" in snap["venue_quarantine_reasons"]["drift_v2"]
    assert snap["drift_executable_allowed"] is False

    # Drift with nonzero exposure -> immediate DEFCON_1_LOCKDOWN
    drift_exposed = replace(drift_row, nav_exposure_usd=D("25000"))
    base["counterparty_credit"] = replace(
        base["counterparty_credit"],
        counterparties=(base["counterparty_credit"].counterparties[0], drift_exposed),
    )
    snap_drift_exp = mesh.build_unified_risk_credit_mesh_snapshot(**base)
    assert snap_drift_exp["mesh_defcon"] == mesh.DEFCON_1_LOCKDOWN
    assert snap_drift_exp["global_gross_cap_multiplier"] == "0.0000"

    # Exchange withdrawals halted + undercovered PoR -> quarantine + DEFCON_1_LOCKDOWN
    base2 = _nominal_inputs()
    bad_cex = replace(
        base2["counterparty_credit"].counterparties[1],
        por_coverage_ratio=D("0.92"),
        withdrawals_halted=True,
        withdrawal_latency_min=D("240"),
    )
    base2["counterparty_credit"] = replace(
        base2["counterparty_credit"],
        counterparties=(base2["counterparty_credit"].counterparties[0], bad_cex),
    )
    snap_cex = mesh.build_unified_risk_credit_mesh_snapshot(**base2)
    assert "binance" in snap_cex["quarantined_venues"]
    assert "WITHDRAWALS_HALTED" in snap_cex["venue_quarantine_reasons"]["binance"]
    assert "POR_UNDERCOVERED" in snap_cex["venue_quarantine_reasons"]["binance"]
    assert snap_cex["mesh_defcon"] == mesh.DEFCON_1_LOCKDOWN


def test_pillar3_margin_tier_cliff_proximity_and_leverage_haircut():
    base = _nominal_inputs()
    base["margin_tier"] = replace(
        base["margin_tier"],
        tier_cliff_distance_pct=D("8"),
        margin_buffer_pct=D("12"),
        worst_survival_grade="REDUCE_CAPS",
        zero_weight_collateral_count=1,
    )
    snap = mesh.build_unified_risk_credit_mesh_snapshot(**base)
    p3 = snap["pillars"]["margin_tier"]
    assert p3["pillar_defcon"] == mesh.DEFCON_2_SEVERE
    assert D(snap["effective_leverage_haircut"]) <= D("0.2500")

    # ADL triggered -> LOCKDOWN + venue quarantine
    base["margin_tier"] = replace(base["margin_tier"], adl_triggered=True, worst_survival_grade="EMERGENCY_DELEVERAGE")
    snap_adl = mesh.build_unified_risk_credit_mesh_snapshot(**base)
    assert snap_adl["mesh_defcon"] == mesh.DEFCON_1_LOCKDOWN
    assert "hyperliquid" in snap_adl["quarantined_venues"]


def test_pillar4_factor_hedge_beta_drift_and_quarantined_venue_exclusion():
    base = _nominal_inputs()
    # Unintended BTC + EQUITY beta drift while binance is quarantined by SLA
    base["factor_hedge"] = mesh.FactorHedgeInput(
        timestamp_ms=NOW - 1_000,
        gross_notional_usd=D("500000"),
        factor_exposures={
            "BTC_BETA": D("0.55"),
            "ETH_BETA": D("-0.45"),
            "ALT_BETA": D("0.10"),
            "EQUITY_BETA": D("0.35"),
        },
        factor_variance_share_pct=D("80"),
        available_hedge_venues=("binance", "drift_v2", "hyperliquid"),
    )
    base["venue_sla"] = mesh.VenueSLAInput(
        timestamp_ms=NOW - 1_000,
        venues=(
            mesh.VenueSLARow(venue="hyperliquid", timestamp_ms=NOW - 1_000),
            mesh.VenueSLARow(
                venue="binance",
                timestamp_ms=NOW - 1_000,
                state=vse.CIRCUIT_OPEN,
                reject_rate_pct=D("15"),
                order_ack_p99_ms=D("6000"),
                ws_connected=False,
                ws_uptime_pct=D("50"),
            ),
        ),
    )
    snap = mesh.build_unified_risk_credit_mesh_snapshot(**base)
    req = snap["required_factor_hedge"]
    assert req["hedge_required"] is True
    assert set(req["breached_factors"]) == {"BTC_BETA", "ETH_BETA", "EQUITY_BETA"}
    assert "binance" in req["excluded_quarantined_venues"]
    assert "drift_v2" in req["excluded_quarantined_venues"]
    assert req["eligible_hedge_venues"] == ["hyperliquid"]
    assert all(leg["venue"] == "hyperliquid" for leg in req["proposed_legs"])
    assert all(leg["dry_run_only"] is True and leg["requires_owner_approval"] is True for leg in req["proposed_legs"])
    # Check signed hedge direction: positive BTC_BETA -> negative hedge notional, negative ETH_BETA -> positive
    assert D(req["target_hedge_notional_usd"]["BTC_BETA"]) == D("-150000")
    assert D(req["target_hedge_notional_usd"]["ETH_BETA"]) == D("100000")


def test_pillar5_venue_sla_api_errors_p99_latency_and_ws_drops():
    base = _nominal_inputs()
    base["venue_sla"] = mesh.VenueSLAInput(
        timestamp_ms=NOW - 1_000,
        venues=(
            mesh.VenueSLARow(
                venue="hyperliquid",
                timestamp_ms=NOW - 1_000,
                state=vse.REDUCE_ONLY,
                reject_rate_pct=D("6.5"),
                order_ack_p99_ms=D("3100"),
                ws_connected=True,
                ws_uptime_pct=D("99"),
            ),
            mesh.VenueSLARow(
                venue="binance",
                timestamp_ms=NOW - 1_000,
                state=vse.DEGRADED,
                reject_rate_pct=D("12.0"),
                order_ack_p99_ms=D("5500"),
                ws_connected=False,
                ws_uptime_pct=D("70"),
            ),
        ),
    )
    snap = mesh.build_unified_risk_credit_mesh_snapshot(**base)
    assert "binance" in snap["quarantined_venues"]
    assert "SLA_WS_DROP_CRITICAL" in snap["venue_quarantine_reasons"]["binance"]
    assert "SLA_P99_LATENCY_CRITICAL" in snap["venue_quarantine_reasons"]["binance"]
    assert "SLA_API_ERROR_RATE_CRITICAL" in snap["venue_quarantine_reasons"]["binance"]
    # All venues either quarantined or reduce-only -> global routing halt -> DEFCON_1_LOCKDOWN
    assert snap["pillars"]["venue_sla"]["global_routing_halt"] is True
    assert snap["mesh_defcon"] == mesh.DEFCON_1_LOCKDOWN


def test_pillar6_surveillance_o4_manipulation_stp_and_hard_line_1():
    # O4 manipulation alert -> APEX_SELF_DEFENCE_NO_HOLD quarantines venue & symbol, SEVERE DEFCON
    base = _nominal_inputs()
    base["surveillance"] = mesh.SurveillanceInput(
        timestamp_ms=NOW - 1_000,
        compliance_verdict="REVIEW_REQUIRED",
        o4_manipulation_alerts=({"venue": "hyperliquid", "symbol": "JELLY", "active": True},),
        self_trade_prevented_events=({"venue": "binance", "count": 2},),
    )
    snap_o4 = mesh.build_unified_risk_credit_mesh_snapshot(**base)
    assert "hyperliquid" in snap_o4["quarantined_venues"]
    assert "O4_SELF_DEFENCE_NO_HOLD" in snap_o4["venue_quarantine_reasons"]["hyperliquid"]
    assert "JELLY" in snap_o4["o4_attacked_symbols"]
    assert snap_o4["pillars"]["compliance_surveillance"]["self_trade_prevented_count"] == 2
    assert mesh.DEFCON_RANK[snap_o4["mesh_defcon"]] <= mesh.DEFCON_RANK[mesh.DEFCON_2_SEVERE]

    # Hard Line 1 violation (wash / spoof / price pushing) -> immediate DEFCON_1_LOCKDOWN
    base2 = _nominal_inputs()
    base2["surveillance"] = mesh.SurveillanceInput(
        timestamp_ms=NOW - 1_000,
        compliance_verdict="REVIEW_REQUIRED",
        wash_alerts=1,
        hard_line_1_flags=("PRICE_PUSHING",),
    )
    snap_hl1 = mesh.build_unified_risk_credit_mesh_snapshot(**base2)
    assert snap_hl1["mesh_defcon"] == mesh.DEFCON_1_LOCKDOWN
    assert snap_hl1["global_gross_cap_multiplier"] == "0.0000"
    assert snap_hl1["pillars"]["compliance_surveillance"]["hard_line_1_breach"] is True


# ---------------------------------------------------------------------------
# 4. Joint Cross-Pillar Amplification Tests
# ---------------------------------------------------------------------------


def test_cross_pillar_compound_escalation_and_credit_sla_liquidity_trap():
    # Two separate pillars at SEVERE (Portfolio Risk + Margin Tier) -> compound escalation to LOCKDOWN
    base = _nominal_inputs()
    base["portfolio_risk"] = replace(base["portfolio_risk"], var_99_pct=D("6.50"), es_99_pct=D("8.50"))
    base["margin_tier"] = replace(base["margin_tier"], tier_cliff_distance_pct=D("8"), margin_buffer_pct=D("12"))
    snap = mesh.build_unified_risk_credit_mesh_snapshot(**base)
    assert "MULTI_PILLAR_SEVERE_ESCALATION" in snap["cross_pillar_triggers"]
    assert "RISK_X_MARGIN_CLIFF_AMPLIFICATION" in snap["cross_pillar_triggers"]
    assert snap["mesh_defcon"] == mesh.DEFCON_1_LOCKDOWN
    assert snap["global_gross_cap_multiplier"] == "0.0000"

    # Credit x SLA Liquidity Trap on same venue (mild credit watch + mild SLA degraded -> promoted to quarantine!)
    base_trap = _nominal_inputs()
    stressed_bn = replace(base_trap["counterparty_credit"].counterparties[1], outflow_24h_pct=D("12"), withdrawal_latency_min=D("40"))
    base_trap["counterparty_credit"] = replace(
        base_trap["counterparty_credit"],
        counterparties=(base_trap["counterparty_credit"].counterparties[0], stressed_bn),
    )
    base_trap["venue_sla"] = mesh.VenueSLAInput(
        timestamp_ms=NOW - 1_000,
        venues=(
            mesh.VenueSLARow(venue="hyperliquid", timestamp_ms=NOW - 1_000),
            mesh.VenueSLARow(venue="binance", timestamp_ms=NOW - 1_000, state=vse.DEGRADED, order_ack_p99_ms=D("1400")),
        ),
    )
    snap_trap = mesh.build_unified_risk_credit_mesh_snapshot(**base_trap)
    assert "CREDIT_X_SLA_LIQUIDITY_TRAP" in snap_trap["cross_pillar_triggers"]
    assert "binance" in snap_trap["quarantined_venues"]
    assert "CREDIT_X_SLA_LIQUIDITY_TRAP" in snap_trap["venue_quarantine_reasons"]["binance"]
    # Escalated by +1 notch from GUARDED -> ELEVATED
    assert mesh.DEFCON_RANK[snap_trap["mesh_defcon"]] <= mesh.DEFCON_RANK[mesh.DEFCON_3_ELEVATED]


# ---------------------------------------------------------------------------
# 5. Action Gate & Unconditional reduce_only / HALT / FLATTEN Immunity
# ---------------------------------------------------------------------------


def test_action_gate_never_blocks_reduce_only_halt_flatten_even_in_lockdown_or_drift():
    # Worst-case DEFCON_1_LOCKDOWN with Drift, O4, Hard Line 1, and quarantined venues
    base = _nominal_inputs()
    base["surveillance"] = mesh.SurveillanceInput(
        timestamp_ms=NOW - 1_000,
        compliance_verdict="ESCALATE_CRIT",
        wash_alerts=2,
        three_plane_breaches=1,
        o4_manipulation_alerts=({"venue": "hyperliquid", "symbol": "JELLY", "active": True},),
        hard_line_1_flags=("PRICE_PUSHING",),
    )
    snap_lock = mesh.build_unified_risk_credit_mesh_snapshot(**base)
    assert snap_lock["mesh_defcon"] == mesh.DEFCON_1_LOCKDOWN

    # New risk MUST be blocked across all dangerous dimensions
    g_open = mesh.evaluate_risk_mesh_action_gate(snap_lock, action="OPEN_RISK", venue="binance", symbol="BTC", notional_usd=D("50000"))
    assert g_open["allowed"] is False
    assert g_open["reason"] == "DEFCON_1_LOCKDOWN"

    # Even on nominal snapshot, Drift is hard-blocked for OPEN_RISK and FACTOR_HEDGE
    snap_nom = mesh.build_unified_risk_credit_mesh_snapshot(**_nominal_inputs())
    for drift_v in ("drift", "drift_v2", mesh.DRIFT_PROGRAM_ID):
        g_drift = mesh.evaluate_risk_mesh_action_gate(snap_nom, action="OPEN_RISK", venue=drift_v, symbol="SOL", notional_usd=D("10000"))
        assert g_drift["allowed"] is False
        assert g_drift["reason"] == "DRIFT_HARD_BLOCKED"

    # Risk reductions (reduce_only, HALT, FLATTEN) are NEVER blocked — even in LOCKDOWN, on Drift, on O4 symbol, or None snapshot!
    for snap_arg in (snap_lock, None, {"schema": "tampered"}):
        for act, ro in (("REDUCE_ONLY", True), ("HALT", False), ("FLATTEN", False), ("OPEN_RISK", True)):
            for target_venue in ("hyperliquid", "drift_v2", mesh.DRIFT_PROGRAM_ID):
                res = mesh.evaluate_risk_mesh_action_gate(
                    snap_arg,
                    action=act,
                    venue=target_venue,
                    symbol="JELLY",
                    notional_usd=D("50000"),
                    reduce_only=ro,
                )
                assert res["allowed"] is True
                assert res["risk_reduction_exempt"] is True
                assert res["effective_cap_multiplier"] == "1.0000"
                assert res["reason"] == "RISK_REDUCTION_NEVER_BLOCKED"

    # Tampered snapshot blocks new risk fail-closed
    bad_snap = copy.deepcopy(snap_nom)
    bad_snap["mesh_defcon"] = mesh.DEFCON_5_NOMINAL
    bad_snap["snapshot_sha256"] = "0" * 64
    g_bad = mesh.evaluate_risk_mesh_action_gate(bad_snap, action="OPEN_RISK", venue="hyperliquid", notional_usd=D("10000"))
    assert g_bad["allowed"] is False
    assert g_bad["reason"] == "FAIL_CLOSED_INVALID_OR_TAMPERED_SNAPSHOT"

    # Capped notional scaling under ELEVATED DEFCON, O4 symbol veto, and reduce-only venue block
    base_o4 = _nominal_inputs()
    base_o4["surveillance"] = mesh.SurveillanceInput(
        timestamp_ms=NOW - 1_000,
        o4_manipulation_alerts=({"venue": "okx", "symbol": "JELLY", "active": True},),
    )
    base_o4["venue_sla"] = mesh.VenueSLAInput(
        timestamp_ms=NOW - 1_000,
        venues=(
            mesh.VenueSLARow(venue="hyperliquid", timestamp_ms=NOW - 1_000),
            mesh.VenueSLARow(venue="binance", timestamp_ms=NOW - 1_000, state=vse.REDUCE_ONLY, reject_rate_pct=D("6")),
        ),
    )
    snap_o4 = mesh.build_unified_risk_credit_mesh_snapshot(**base_o4)
    g_o4_sym = mesh.evaluate_risk_mesh_action_gate(snap_o4, action="OPEN_RISK", venue="hyperliquid", symbol="JELLY", notional_usd=D("10000"))
    assert g_o4_sym["allowed"] is False
    assert g_o4_sym["reason"] == cs.APEX_SELF_DEFENCE_NO_HOLD
    g_ro_venue = mesh.evaluate_risk_mesh_action_gate(snap_o4, action="OPEN_RISK", venue="binance", symbol="BTC", notional_usd=D("10000"))
    assert g_ro_venue["allowed"] is False
    assert g_ro_venue["reason"] == "VENUE_REDUCE_ONLY"
    g_ok_scaled = mesh.evaluate_risk_mesh_action_gate(snap_o4, action="OPEN_RISK", venue="hyperliquid", symbol="BTC", notional_usd=D("10000"))
    assert g_ok_scaled["allowed"] is True
    assert D(g_ok_scaled["scaled_notional_usd"]) == D("10000") * D(snap_o4["global_gross_cap_multiplier"])
    g_hedge = mesh.evaluate_risk_mesh_action_gate(snap_o4, action="FACTOR_HEDGE", venue="hyperliquid", symbol="BTC", notional_usd=D("10000"), is_hedge=True)
    assert g_hedge["allowed"] is True

    # live=True is unconditionally blocked
    with pytest.raises(mesh.RiskMeshLiveBlockedError):
        mesh.evaluate_risk_mesh_action_gate(snap_nom, action="OPEN_RISK", venue="hyperliquid", live=True)


def test_three_pillar_elevated_confluence_and_native_probe_sequences():
    base = _nominal_inputs()
    # 3 pillars simultaneously ELEVATED -> MULTI_PILLAR_ELEVATED_CONFLUENCE escalates to SEVERE
    base["portfolio_risk"] = replace(base["portfolio_risk"], var_99_pct=D("4.50"), es_99_pct=D("5.50"))
    base["factor_hedge"] = replace(
        base["factor_hedge"],
        factor_exposures={"BTC_BETA": D("0.45"), "ETH_BETA": D("0.05")},
    )
    base["venue_sla"] = mesh.VenueSLAInput(
        timestamp_ms=NOW - 1_000,
        venues=(
            mesh.VenueSLARow(venue="hyperliquid", timestamp_ms=NOW - 1_000),
            mesh.VenueSLARow(venue="binance", timestamp_ms=NOW - 1_000, state=vse.REDUCE_ONLY, reject_rate_pct=D("6")),
        ),
    )
    snap = mesh.build_unified_risk_credit_mesh_snapshot(**base)
    assert "MULTI_PILLAR_ELEVATED_CONFLUENCE" in snap["cross_pillar_triggers"]
    assert mesh.DEFCON_RANK[snap["mesh_defcon"]] <= mesh.DEFCON_RANK[mesh.DEFCON_2_SEVERE]
    assert D(snap["global_gross_cap_multiplier"]) < D("0.2500")

    # Direct raw CounterpartyTelemetry and VenueProbeSample sequences accepted cleanly
    base_raw = _nominal_inputs()
    base_raw["counterparty_credit"] = (
        cce.CounterpartyTelemetry("hyperliquid", "SELF_CUSTODY_ONCHAIN", 200_000, "1.15", 100, 0, 0, 1, False, 6, 0, NOW - 1_000),
        cce.CounterpartyTelemetry("binance", "CEX_CUSTODIAL", 50_000, "1.12", 98, 1, 2, 5, False, 5, 1, NOW - 1_000),
    )
    base_raw["venue_sla"] = (
        vse.VenueProbeSample("hyperliquid", NOW - 1_000, 35, 25, 70, 40, 10, 0, 100, 0, 15, True),
        vse.VenueProbeSample("binance", NOW - 1_000, 40, 30, 80, 50, 10, 0, 100, 0, 20, True),
    )
    snap_raw = mesh.build_unified_risk_credit_mesh_snapshot(**base_raw)
    assert mesh.verify_unified_risk_credit_mesh_snapshot(snap_raw) is True
    assert snap_raw["mesh_defcon"] == mesh.DEFCON_5_NOMINAL

    # Concentrated CEX share (>15% single-default NAV loss) escalates cleanly via contagion_solvency_grade
    base_conc = copy.deepcopy(base_raw)
    base_conc["counterparty_credit"] = (
        cce.CounterpartyTelemetry("hyperliquid", "SELF_CUSTODY_ONCHAIN", 200_000, "1.15", 100, 0, 0, 1, False, 6, 0, NOW - 1_000),
        cce.CounterpartyTelemetry("binance", "CEX_CUSTODIAL", 100_000, "1.12", 98, 1, 2, 5, False, 5, 1, NOW - 1_000),
    )
    snap_conc = mesh.build_unified_risk_credit_mesh_snapshot(**base_conc)
    assert snap_conc["pillars"]["counterparty_credit"]["contagion_solvency_grade"] == "CONCENTRATED"
    assert snap_conc["mesh_defcon"] == mesh.DEFCON_3_ELEVATED


# ---------------------------------------------------------------------------
# 6. NaN / Inf / Float / Stale / Future / Missing Fail-Closed Tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_val", [D("NaN"), D("sNaN"), D("Infinity"), D("-Infinity"), 1.25, True, "bad", None])
def test_nan_inf_float_bool_fail_closed_in_portfolio_pillar(bad_val):
    base = _nominal_inputs()
    base["portfolio_risk"] = {
        "timestamp_ms": NOW - 1_000,
        "var_95_pct": D("1"),
        "var_99_pct": bad_val,
        "es_99_pct": D("2"),
        "dd_velocity_pct_per_day": D("0.1"),
        "stress_loss_pct": D("5"),
    }
    snap = mesh.build_unified_risk_credit_mesh_snapshot(**base)
    assert "portfolio_risk" in snap["fail_closed_pillars"]
    assert snap["pillars"]["portfolio_risk"]["fail_closed"] is True
    assert mesh.DEFCON_RANK[snap["mesh_defcon"]] <= mesh.DEFCON_RANK[mesh.DEFCON_2_SEVERE]
    assert D(snap["global_gross_cap_multiplier"]) <= D("0.2500")


def test_stale_future_and_multi_missing_pillars_fail_closed_to_lockdown():
    # Single stale pillar -> fail closed to SEVERE
    base = _nominal_inputs()
    base["margin_tier"] = replace(base["margin_tier"], timestamp_ms=NOW - 120_000)
    snap_stale = mesh.build_unified_risk_credit_mesh_snapshot(**base)
    assert snap_stale["pillars"]["margin_tier"]["fail_closed"] is True
    assert snap_stale["pillars"]["margin_tier"]["fail_closed_code"] == "STALE_TELEMETRY"
    assert snap_stale["mesh_defcon"] == mesh.DEFCON_2_SEVERE

    # Future timestamp -> fail closed
    base2 = _nominal_inputs()
    base2["factor_hedge"] = replace(base2["factor_hedge"], timestamp_ms=NOW + 1)
    snap_fut = mesh.build_unified_risk_credit_mesh_snapshot(**base2)
    assert snap_fut["pillars"]["factor_hedge"]["fail_closed"] is True
    assert snap_fut["pillars"]["factor_hedge"]["fail_closed_code"] == "FUTURE_TELEMETRY"

    # Two missing/failed pillars -> escalate to DEFCON_1_LOCKDOWN (cap = 0), reductions still allowed!
    base3 = _nominal_inputs()
    base3["portfolio_risk"] = None
    base3["venue_sla"] = None
    snap_2fail = mesh.build_unified_risk_credit_mesh_snapshot(**base3)
    assert set(snap_2fail["fail_closed_pillars"]) == {"portfolio_risk", "venue_sla"}
    assert "MULTI_PILLAR_FAIL_CLOSED_LOCKDOWN" in snap_2fail["cross_pillar_triggers"]
    assert snap_2fail["mesh_defcon"] == mesh.DEFCON_1_LOCKDOWN
    assert snap_2fail["global_gross_cap_multiplier"] == "0.0000"
    assert mesh.evaluate_risk_mesh_action_gate(snap_2fail, action="FLATTEN")["allowed"] is True


# ---------------------------------------------------------------------------
# 7. Viewer Safety, Secret Rejection & Address Masking
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_key", ["private_key", "apiSecret", "mnemonic", "customerEmail", "seed_phrase"])
def test_viewer_safety_rejects_secrets_without_echo(bad_key):
    secret_val = "ULTRA_SENSITIVE_VALUE_999"
    base = _nominal_inputs()
    base["surveillance"] = {
        "timestamp_ms": NOW - 1_000,
        "compliance_verdict": "CLEAR",
        bad_key: secret_val,
    }
    with pytest.raises(mesh.RiskMeshPrivacyError) as exc_info:
        mesh.build_unified_risk_credit_mesh_snapshot(**base)
    assert secret_val not in str(exc_info.value)


def test_viewer_safety_masks_evm_addresses_and_rejects_urls():
    raw_addr = "0xAbCdEf0123456789aBcDeF0123456789AbCdEf01"
    base = _nominal_inputs()
    base["margin_tier"] = replace(base["margin_tier"], venue=f"venue-{raw_addr}")
    snap = mesh.build_unified_risk_credit_mesh_snapshot(**base)
    serialized = json.dumps(snap)
    assert raw_addr.lower() not in serialized.lower()
    assert "0xabcd...ef01" in serialized.lower()
    assert mesh.verify_unified_risk_credit_mesh_snapshot(snap) is True

    # URL rejected
    base_url = _nominal_inputs()
    base_url["margin_tier"] = replace(base_url["margin_tier"], venue="https://private.rpc.example/key")
    with pytest.raises(mesh.RiskMeshPrivacyError):
        mesh.build_unified_risk_credit_mesh_snapshot(**base_url)


# ---------------------------------------------------------------------------
# 8. Prefix-SHA256 Causality Proof & Future-Leak Falsification
# ---------------------------------------------------------------------------


def test_prove_risk_mesh_causality_passes_and_catches_leaky_function():
    proof = mesh.prove_risk_mesh_causality(seed=42)
    assert proof["passed"] is True
    assert proof["causal_ok"] is True
    assert proof["offending_index"] is None
    assert proof["future_timestamp_probe_failed_closed"] is True
    assert proof["cuts_checked"] == 5
    assert all(len(h) == 64 for h in proof["prefix_sha256"].values())

    # Cross-verify via apex.replay_harness.prove_causality as well!
    timeline = mesh.build_offline_sample_risk_mesh_timeline()
    harness_proof = prove_causality(
        lambda rows: mesh.risk_mesh_digest_series(rows),
        timeline,
        cuts=[1, 2, 3, 4],
        seed=7,
    )
    assert harness_proof["passed"] is True

    # Deliberately non-causal signal function MUST be caught
    def leaky_fn(seq):
        digests = mesh.risk_mesh_digest_series(seq)
        # Leak last element into first element
        if len(digests) >= 2:
            digests[0] = digests[0] ^ digests[-1]
        return digests

    caught = mesh.prove_risk_mesh_causality(timeline, cuts=[2], seed=0, fn=leaky_fn)
    assert caught["passed"] is False
    assert caught["offending_index"] == 0


# ---------------------------------------------------------------------------
# 9. End-to-End Integration of All 6 Native Engine Snapshots & Opt-In Hooks
# ---------------------------------------------------------------------------


def test_all_six_opt_in_hooks_and_native_snapshot_ingestion():
    # 1. Portfolio Risk hook + native snapshot
    accounts, returns = pre.offline_sample_inputs(n_obs=40)
    dd_vel = pre.compute_drawdown_velocity(returns, window_bars=5)
    assert isinstance(dd_vel["dd_velocity_pct_per_bar"], Decimal)
    pr_snap = pre.build_portfolio_risk_snapshot(accounts, returns, NOW - 1_000)
    pr_sig = pre.extract_portfolio_risk_mesh_signal(pr_snap, dd_velocity_pct_per_day=dd_vel["dd_velocity_pct_per_bar"])
    assert pr_sig["pillar"] == "portfolio_risk"
    pr_overlaid = pre.apply_mesh_overlay_to_portfolio_risk(
        pr_snap, mesh_defcon=mesh.DEFCON_3_ELEVATED, global_gross_cap_multiplier=D("0.50"), quarantined_venues=("okx",),
    )
    assert pr_overlaid["mesh_overlay"]["reduce_only_always_allowed"] is True
    assert "okx" in pr_overlaid["mesh_overlay"]["quarantined_venues"]

    # 2. Counterparty Credit hook + Drift hard-block
    credit_rows = [
        cce.CounterpartyTelemetry("hyperliquid", "SELF_CUSTODY_ONCHAIN", 200_000, "1.15", 100, 0, 0, 1, False, 6, 0, NOW - 2_000),
        cce.CounterpartyTelemetry("binance", "CEX_CUSTODIAL", 150_000, "1.12", 95, 1, 2, 5, False, 5, 5, NOW - 2_000),
        cce.CounterpartyTelemetry("drift_v2", "SELF_CUSTODY_ONCHAIN", 0, "1.50", 100, 0, 0, 0, False, 10, 0, NOW - 2_000),
    ]
    credit_screen = cce.screen_counterparty_credit_for_mesh(
        credit_rows, now_ms=NOW, total_fund_nav_usd=1_000_000, defcon=mesh.DEFCON_5_NOMINAL,
    )
    assert credit_screen["drift_hard_blocked_venues"] == ["drift_v2"]
    assert "drift_v2" in credit_screen["quarantined_venues"]
    assert credit_screen["drift_executable_allowed"] is False

    # 3. Margin Tier hooks + native snapshot
    prof = mte.AssetLiquidityProfile(
        "BTC", D(95_000), D(8_000_000), D(60_000_000), D(2_000_000_000),
        D("0.03"), D("0.02"), 3_000, D(1), NOW - 1_000,
    )
    rcfg = mte.MarginRiskConfig(insurance_fund_usd=D(20_000_000))
    cal = mte.calibrate_margin_tiers(prof, rcfg, now_ms=NOW)
    cliff = mte.assess_tier_cliff_proximity(
        cal, cal.tiers[0].notional_cap_usd * D("0.95"), effective_leverage=D("5"), margin_buffer_pct=D("12"),
    )
    assert cliff["cliff_severity"] in {"HIGH", "CRITICAL"}
    assert cliff["reduce_only_always_allowed"] is True
    cal_cut = mte.apply_mesh_leverage_haircut(cal, leverage_haircut_multiplier=D("0.50"), gross_cap_multiplier=D("0.50"))
    assert cal_cut.max_single_position_usd <= cal.max_single_position_usd
    assert all(new_t.max_leverage <= old_t.max_leverage for new_t, old_t in zip(cal_cut.tiers, cal.tiers))
    buckets = [
        mte.AggregateOIBucket("LONG", D(90_000), D(10_000_000), D(10)),
        mte.AggregateOIBucket("SHORT", D(100_000), D(10_000_000), D(10)),
    ]
    coll = [
        mte.CollateralAssetSpec("USDC", D("0.9999"), D(1), D(1), D("0.0005"), D(500_000_000), True, D(0), NOW - 1_000),
    ]
    mt_snap = mte.build_margin_tier_snapshot(prof, rcfg, buckets, coll, now_ms=NOW)
    mt_sig = mte.extract_margin_tier_mesh_signal(mt_snap, venue="hyperliquid", position_notional_usd=D("100000"), margin_buffer_pct=D("50"))
    assert mt_sig["pillar"] == "margin_tier"

    # 4. Factor Hedge hooks + native snapshot
    assets, factors = [], []
    for i, (mkt, carry) in enumerate(((1, 1), (-1, 1), (1, -1), (-1, -1))):
        ts = NOW - (4 - i) * 60_000
        factors.append(fhe.FactorReturnBar(ts, {"BTC_BETA": D(mkt) / 100, "FUNDING_CARRY": D(carry) / 1000}))
        assets.append(fhe.AssetReturnBar(ts, {"ALT": D(2 * mkt + carry) / 100}))
    model = fhe.estimate_factor_model(assets, factors, now_ms=NOW)
    positions = [fhe.PositionExposure("ALT", D(10_000), "core")]
    instruments = [
        fhe.HedgeInstrument("BTC-PERP", "drift_v2", {"BTC_BETA": D(1), "FUNDING_CARRY": D(0)}, D(2), D(1), D(100_000), D(100_000), D(10)),
        fhe.HedgeInstrument("BTC-PERP", "hyperliquid", {"BTC_BETA": D(1), "FUNDING_CARRY": D(0)}, D(4), D(2), D(100_000), D(100_000), D(10)),
    ]
    mesh_basket = fhe.solve_mesh_aware_hedge_basket(
        model, positions, instruments, now_ms=NOW, defcon_level=mesh.DEFCON_3_ELEVATED, quarantined_venues=("binance",),
    )
    assert "drift_v2" in mesh_basket["excluded_quarantined_venues"]
    assert all(t["venue"] == "hyperliquid" for t in mesh_basket["hedge_trades"])
    fh_snap = fhe.build_factor_hedge_snapshot(assets, factors, positions, instruments, now_ms=NOW)
    fh_sig = fhe.extract_factor_hedge_mesh_signal(fh_snap, quarantined_venues=("binance",))
    assert fh_sig["pillar"] == "factor_hedge"

    # 5. Venue SLA hooks + native snapshot
    probes = [
        vse.VenueProbeSample("hyperliquid", NOW - 1_000, 40, 30, 80, 50, 10, 0, 100, 0, 20, True),
        vse.VenueProbeSample("binance", NOW - 1_000, 45, 35, 90, 60, 12, 0, 100, 0, 25, True),
        vse.VenueProbeSample("drift_v2", NOW - 1_000, 30, 20, 60, 40, 5, 0, 100, 0, 10, True),
    ]
    reports = vse.evaluate_venue_sla(probes, now_ms=NOW)
    cond_plan = vse.compute_mesh_conditioned_failover_plan(
        reports, now_ms=NOW, quarantined_venues=("binance",), mesh_defcon=mesh.DEFCON_3_ELEVATED,
    )
    assert cond_plan.venues["binance"].state == vse.CIRCUIT_OPEN
    assert cond_plan.venues["binance"].reduce_only_allowed is True
    assert cond_plan.venues["drift_v2"].state == vse.CIRCUIT_OPEN
    assert cond_plan.venues["drift_v2"].reduce_only_allowed is True
    assert cond_plan.venues["hyperliquid"].new_risk_weight == D("1.0000")
    sla_snap = vse.build_venue_sla_snapshot(probes[:2], now_ms=NOW)
    sla_sig = vse.extract_venue_sla_mesh_signal(sla_snap)
    assert sla_sig["pillar"] == "venue_sla"

    # 6. Compliance Surveillance hooks + native snapshot
    mandate = cs.FundMandatePolicy("apex-fund", ("FROZEN",), (), D("0.50"), D("0.80"), D("2.00"))
    prop_open = cs.ProposedOrder("o1", "hyperliquid", "BTC", "buy", D("1000"), False, "house", "core", NOW - 1_000)
    prop_ro = replace(prop_open, order_id="o2", reduce_only=True)
    comp_snap = cs.build_compliance_snapshot(mandate, D("100000"), {"BTC": D("5000")}, {"hyperliquid": D("5000")}, [prop_open], [], NOW - 1_000)
    surv_overlay = cs.evaluate_mesh_surveillance_overlay(
        comp_snap,
        o4_manipulation_alerts=({"venue": "okx", "symbol": "JELLY", "active": True},),
        self_trade_prevented_events=({"venue": "hyperliquid", "count": 1},),
    )
    assert surv_overlay["o4_manipulation_active"] is True
    assert "okx" in surv_overlay["o4_attacked_venues"]
    assert "JELLY" in surv_overlay["o4_attacked_symbols"]

    # Screen order with risk mesh: opening blocked under LOCKDOWN/quarantine, reduce_only ALWAYS allowed
    scr_open = cs.screen_order_with_risk_mesh(
        mandate, D("100000"), {"BTC": D("5000")}, {"hyperliquid": D("5000")}, prop_open, NOW,
        quarantined_venues=("hyperliquid",), mesh_defcon=mesh.DEFCON_1_LOCKDOWN,
    )
    assert scr_open["allowed"] is False
    scr_ro = cs.screen_order_with_risk_mesh(
        mandate, D("100000"), {"BTC": D("5000")}, {"hyperliquid": D("5000")}, prop_ro, NOW,
        quarantined_venues=("hyperliquid",), mesh_defcon=mesh.DEFCON_1_LOCKDOWN,
    )
    assert scr_ro["allowed"] is True
    assert scr_ro["risk_reduction_exempt"] is True

    # Feed ALL 6 native engine snapshots / hook outputs directly into the unified mesh!
    joint_snap = mesh.build_unified_risk_credit_mesh_snapshot(
        now_ms=NOW,
        portfolio_risk=pr_snap,
        counterparty_credit=credit_screen,
        margin_tier=mt_snap,
        factor_hedge=fh_snap,
        venue_sla=sla_snap,
        surveillance=comp_snap,
    )
    assert mesh.verify_unified_risk_credit_mesh_snapshot(joint_snap) is True
    assert "drift_v2" in joint_snap["quarantined_venues"]
    assert joint_snap["drift_executable_allowed"] is False


def test_offline_sample_and_cli_smoke(capsys):
    sample = mesh.build_offline_sample_risk_mesh_snapshot()
    assert mesh.verify_unified_risk_credit_mesh_snapshot(sample) is True
    assert mesh.main(["--offline-sample"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert mesh.verify_unified_risk_credit_mesh_snapshot(out) is True
    assert mesh.main(["--prove-causality"]) == 0
    proof = json.loads(capsys.readouterr().out)
    assert proof["passed"] is True
