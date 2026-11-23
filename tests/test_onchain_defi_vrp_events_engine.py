"""Comprehensive offline test suite for APEX Wave 17 Engine #7:
Options Variance Risk Premium (BVOL IV-RV w/ Capped Wings), On-Chain DeFi
TVL/Stablecoin Flow & Macro-Crypto Event Calendar Engine.
"""
from __future__ import annotations

import ast
from dataclasses import replace
from decimal import Decimal
import json
import math
from pathlib import Path
import sys
from typing import Any, Dict

import pytest

import apex.strategies.onchain_defi_vrp_events_engine as eng
from apex.strategies.onchain_defi_vrp_events_engine import (
    CANDIDATE_STATUS,
    COT_MACRO_COLUMNS,
    DEFI_TVL_UNIVERSE,
    EXECUTION_MODE,
    FEE_SCHEDULE_VERIFIED,
    FIRM_REGISTRY_TRIALS,
    FIRM_SR_SD,
    LIVE_ORDER_CAPABLE,
    PROVENANCE_TIER_OFFLINE,
    SLEEVE_DEFI_FLOW,
    SLEEVE_MACRO_EVENTS,
    SLEEVE_ONCHAIN_ARB,
    SLEEVE_ORDER,
    SLEEVE_VRP,
    OnChainVrpDailyBar,
    OnChainVrpEventsConfig,
    OnChainVrpEventsPanel,
    _apply_deadband_preserving_reductions,
    assert_paper_shadow_only,
    bsm_iron_butterfly_day_mtm,
    bsm_otm_wing_daily_premium_frac,
    build_onchain_vrp_events_summary,
    build_onchain_vrp_fixture_panel,
    compute_almgren_chriss_capacity_curve,
    compute_cscv_pbo,
    compute_meucci_sleeve_orthogonality,
    compute_psr_dsr,
    evaluate_seven_crypto_crises,
    load_onchain_vrp_events_panel_from_disk,
    project_dollar_neutral_box,
    run_cost_stress_ladder,
    run_purged_walk_forward_oos,
    simulate_onchain_vrp_events_engine,
    strict_json_dumps,
    verify_onchain_vrp_lookahead_invariance,
)
from apex.trials import REGISTRY_TRIALS


@pytest.fixture(scope="module")
def fixture_panel() -> OnChainVrpEventsPanel:
    return build_onchain_vrp_fixture_panel(n_days=420, seed=20261123)


@pytest.fixture(scope="module")
def baseline_sim(fixture_panel: OnChainVrpEventsPanel) -> Dict[str, Any]:
    return simulate_onchain_vrp_events_engine(fixture_panel, live=False)


# ---------------------------------------------------------------------------
# 1. Constitutional Safety, Purity & Lazy-Import Isolation
# ---------------------------------------------------------------------------
def test_constitutional_safety_and_live_fail_closed(fixture_panel: OnChainVrpEventsPanel) -> None:
    assert EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert LIVE_ORDER_CAPABLE is False
    assert eng.live_order_capable is False
    assert FEE_SCHEDULE_VERIFIED is False
    assert eng.fee_schedule_verified is False
    assert CANDIDATE_STATUS == "UNREGISTERED_RESEARCH_CANDIDATE"

    with pytest.raises(PermissionError):
        assert_paper_shadow_only(live=True)
    with pytest.raises(PermissionError):
        simulate_onchain_vrp_events_engine(fixture_panel, live=True)
    with pytest.raises(PermissionError):
        build_onchain_vrp_events_summary(fixture_panel, live=True)


def test_pure_stdlib_top_level_and_lazy_pandas_isolation() -> None:
    src_path = Path(eng.__file__).resolve()
    src = src_path.read_text(encoding="utf-8")
    tree = ast.parse(src, filename=str(src_path))

    stdlib_names = set(getattr(sys, "stdlib_module_names", set())) | {"__future__"}
    forbidden_anywhere = {
        "eth_account",
        "web3",
        "ccxt",
        "hyperliquid",
        "solana",
        "solders",
        "requests",
        "httpx",
        "urllib",
        "aiohttp",
        "apex",
    }

    # Check top-level imports are 100% Python stdlib ONLY
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                assert top in stdlib_names, f"Non-stdlib top-level import: {alias.name}"
                assert top != "pandas"
        elif isinstance(node, ast.ImportFrom) and node.module and getattr(node, "module", None) != "apex.trials":
            top = node.module.split(".")[0]
            assert top in stdlib_names, f"Non-stdlib top-level from-import: {node.module}"
            assert top != "pandas"

    # Check pandas is ONLY imported inside load_onchain_vrp_events_panel_from_disk
    pandas_import_parents: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef):
            for sub in ast.walk(node):
                if isinstance(sub, ast.Import):
                    for alias in sub.names:
                        top = alias.name.split(".")[0]
                        assert top not in forbidden_anywhere
                        if top == "pandas":
                            pandas_import_parents.append(node.name)
                elif isinstance(sub, ast.ImportFrom) and sub.module and getattr(sub, "module", None) != "apex.trials":
                    top = sub.module.split(".")[0]
                    assert top not in forbidden_anywhere
                    if top == "pandas":
                        pandas_import_parents.append(node.name)

    assert pandas_import_parents == ["load_onchain_vrp_events_panel_from_disk"]

    # Zero ambient wall-clock AST calls (datetime.now / utcnow / time.time)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr in {"now", "utcnow", "today"} and isinstance(node.func.value, ast.Name) and node.func.value.id in {"datetime", "date"}:
                raise AssertionError(f"Forbidden ambient wall-clock call at line {node.lineno}")
            if node.func.attr == "time" and isinstance(node.func.value, ast.Name) and node.func.value.id == "time":
                raise AssertionError(f"Forbidden time.time() call at line {node.lineno}")


# ---------------------------------------------------------------------------
# 2. Exact Decimal NAV Accounting & Cost Conservation
# ---------------------------------------------------------------------------
def test_exact_decimal_nav_and_cost_conservation(baseline_sim: Dict[str, Any]) -> None:
    acct = baseline_sim["nav_accounting"]
    assert acct["rounding_mode"] == "ROUND_HALF_UP"
    assert acct["nav_conservation_residual_usd"] == 0.0
    assert acct["nav_conservation_residual_usd_exact"] == "0.00"
    assert acct["sleeve_attribution_residual_usd"] == 0.0
    assert acct["sleeve_attribution_residual_usd_exact"] == "0.00"

    nav0 = Decimal(acct["initial_nav_usd_exact"])
    nav_end = Decimal(acct["final_nav_usd_exact"])
    gross = Decimal(acct["total_gross_pnl_usd_exact"])
    funding = Decimal(acct["total_funding_pnl_usd_exact"])
    cost = Decimal(acct["total_cost_usd_exact"])
    assert (nav_end - nav0) == (gross + funding - cost)

    # Exact penny equality across per-sleeve net attribution
    sleeve_sum = sum(
        Decimal(baseline_sim["sleeve_attribution"][s]["net_pnl_usd_exact"])
        for s in SLEEVE_ORDER
    )
    assert sleeve_sum == (nav_end - nav0)

    # Exact penny equality across detailed cost breakdown sub-components
    cb = baseline_sim["cost_breakdown_usd"]
    sub_sum = sum(
        Decimal(f"{cb[k]:.2f}")
        for k in (
            "vrp_deribit_fee_usd",
            "vrp_vega_and_delta_slip_usd",
            "vrp_otm_wing_premium_usd",
            "defi_hl_exec_usd",
            "events_hl_exec_usd",
            "onchain_gas_bridge_exec_usd",
        )
    )
    assert sub_sum == Decimal(f"{cb['total_cost_usd']:.2f}")
    assert sub_sum == cost


# ---------------------------------------------------------------------------
# 3. Four Orthogonal Sleeves — Mechanics, Caps & Pause Gates
# ---------------------------------------------------------------------------
def test_vrp_wing_cap_activation_and_pause_gates(baseline_sim: Dict[str, Any]) -> None:
    assert baseline_sim["wing_cap_activations"] >= 2
    diag = baseline_sim["diagnostics"]
    assert diag["vrp_pause_days_iv_rv_ratio"] > 0
    assert diag["vrp_pause_days_bvol_p90"] > 0

    # Verify explicit pause behavior when IV/RV < 1.05 on a controlled panel
    panel = build_onchain_vrp_fixture_panel(n_days=140, seed=42)
    low_iv_bars = [
        replace(b, btc_bvol_iv=0.18, eth_bvol_iv=0.20) if i >= 40 else b
        for i, b in enumerate(panel.bars)
    ]
    low_iv_sim = simulate_onchain_vrp_events_engine(
        OnChainVrpEventsPanel(bars=tuple(low_iv_bars), defi_universe=panel.defi_universe)
    )
    # After day 45 (once RV_20d >> 0.18), VRP sleeve must pause (zero BTC/ETH VRP weight)
    late_rows = low_iv_sim["decision_audit_rows"][50:]
    assert all(r["vrp_w"]["BTC"] == 0.0 and r["vrp_w"]["ETH"] == 0.0 for r in late_rows)


def test_vrp_deribit_fee_vega_slippage_and_wing_premium_deducted(baseline_sim: Dict[str, Any]) -> None:
    cb = baseline_sim["cost_breakdown_usd"]
    assert cb["vrp_deribit_fee_usd"] > 0.0
    assert cb["vrp_vega_and_delta_slip_usd"] > 0.0
    assert cb["vrp_otm_wing_premium_usd"] > 0.0

    # BSM wing daily premium increases with IV and decreases as wing strike moves further OTM
    p_lo_iv = bsm_otm_wing_daily_premium_frac(0.40, wing_cap_sigma=3.0)
    p_hi_iv = bsm_otm_wing_daily_premium_frac(0.80, wing_cap_sigma=3.0)
    p_far_wing = bsm_otm_wing_daily_premium_frac(0.80, wing_cap_sigma=4.0)
    assert 0.0 < p_lo_iv < p_hi_iv
    assert 0.0 < p_far_wing < p_hi_iv


def test_defi_tvl_stablecoin_flow_exact_dollar_neutrality_and_caps(baseline_sim: Dict[str, Any]) -> None:
    assert baseline_sim["diagnostics"]["max_defi_dollar_neutral_imbalance"] <= 1.0e-12
    for row in baseline_sim["decision_audit_rows"]:
        dw = row["defi_w"]
        if dw:
            assert abs(sum(dw.values())) <= 1.0e-5
            assert all(abs(v) <= 0.05 + 1.0e-6 for v in dw.values())

    # Direct stress test on skewed scores with tight per-coin box caps
    skewed = {"AAVE": 10.0, "UNI": -0.2, "LDO": -0.3, "PENDLE": -0.4, "CRV": -0.5, "GMX": -0.6}
    proj = project_dollar_neutral_box(skewed, gross_budget=0.25, max_coin_weight=0.05)
    assert abs(sum(proj.values())) <= 1.0e-12
    assert all(abs(v) <= 0.05 + 1.0e-12 for v in proj.values())
    assert sum(abs(v) for v in proj.values()) <= 0.25 + 1.0e-12


def test_macro_crypto_event_calendar_all_five_signals_fire(baseline_sim: Dict[str, Any]) -> None:
    diag = baseline_sim["diagnostics"]
    assert diag["fomc_pre_drift_days"] >= 6
    assert diag["fomc_post_crush_days"] >= 10
    assert diag["fg_extreme_days"] >= 15
    assert diag["hashrate_recovery_days"] == 60
    assert diag["hack_hedge_days"] == 10
    assert baseline_sim["sleeve_attribution"][SLEEVE_MACRO_EVENTS]["active_days"] >= 100


def test_onchain_yield_atomic_arb_capacity_cap_and_solvency_veto(
    fixture_panel: OnChainVrpEventsPanel,
    baseline_sim: Dict[str, Any],
) -> None:
    assert baseline_sim["diagnostics"]["lst_veto_days"] >= 1
    assert baseline_sim["cost_breakdown_usd"]["onchain_gas_bridge_exec_usd"] > 0.0
    assert baseline_sim["onchain_capacity_scale"] == 1.0

    # At $25M AUM against $5M hard capacity cap, Sleeve 4 deploys strictly at 20% utilization
    hi_aum_sim = simulate_onchain_vrp_events_engine(
        fixture_panel, starting_capital_usd=1_000_000.0, aum_usd=25_000_000.0
    )
    assert math.isclose(hi_aum_sim["onchain_capacity_scale"], 0.20, rel_tol=1.0e-9)
    max_s4_base = max(r["onchain_w"]["lst"] + r["onchain_w"]["atomic"] for r in baseline_sim["decision_audit_rows"])
    max_s4_hi = max(r["onchain_w"]["lst"] + r["onchain_w"]["atomic"] for r in hi_aum_sim["decision_audit_rows"])
    assert max_s4_hi < max_s4_base * 0.30


# ---------------------------------------------------------------------------
# 4. Mandatory Lookahead Shuffling Proof & Deterministic Replay
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("cutoff_idx", [140, 210, 300])
def test_mandatory_lookahead_shuffling_proof_and_null_control(
    fixture_panel: OnChainVrpEventsPanel,
    cutoff_idx: int,
) -> None:
    proof = verify_onchain_vrp_lookahead_invariance(
        fixture_panel, cutoff_idx=cutoff_idx, seed=20261123 + cutoff_idx, n_null_trials=16
    )
    assert proof["passed"] is True
    assert proof["row_mismatches"] == 0
    assert proof["return_and_nav_mismatches"] == 0
    assert proof["prefix_hash_equal"] is True
    assert proof["base_prefix_sha256_16"] == proof["mutated_prefix_sha256_16"]
    assert len(proof["base_prefix_sha256_16"]) == 16
    assert proof["null_control"]["beats_null_mean"] is True
    assert abs(proof["null_control"]["null_mean_sharpe"]) < 0.75


def test_deterministic_bit_for_bit_replay(fixture_panel: OnChainVrpEventsPanel) -> None:
    sim_a = simulate_onchain_vrp_events_engine(fixture_panel)
    sim_b = simulate_onchain_vrp_events_engine(fixture_panel)
    assert sim_a["prefix_sha256_16"] == sim_b["prefix_sha256_16"]
    assert sim_a["final_nav_usd_exact"] == sim_b["final_nav_usd_exact"]
    assert sim_a["daily_net_returns"] == sim_b["daily_net_returns"]


# ---------------------------------------------------------------------------
# 5. Cost Stress, 7 Crises, Purged WF, CSCV PBO, DSR, Capacity & ENB
# ---------------------------------------------------------------------------
def test_cost_stress_ladder_monotonicity_and_breakeven(fixture_panel: OnChainVrpEventsPanel) -> None:
    ladder = run_cost_stress_ladder(fixture_panel)
    rows = ladder["results"]
    assert [r["cost_mult"] for r in rows] == [1.0, 1.5, 2.0, 3.0]
    for i in range(len(rows) - 1):
        assert rows[i + 1]["total_cost_usd"] >= rows[i]["total_cost_usd"]
        assert rows[i + 1]["net_cumulative_return"] <= rows[i]["net_cumulative_return"] + 1.0e-6
        assert rows[i + 1]["net_sharpe"] <= rows[i]["net_sharpe"] + 1.0e-6
    # 2.0x cost stress remains positive net return
    row_2x = next(r for r in rows if r["cost_mult"] == 2.0)
    assert row_2x["passes_positive_return"] is True
    assert ladder["cost_breakeven_mult"] > 2.0


def test_seven_crypto_crises_wing_caps_prevent_short_vol_blowup() -> None:
    crises = evaluate_seven_crypto_crises()
    expected_ids = {
        "black_thursday_2020",
        "may_2021_liquidation_crash",
        "luna_ust_contagion_2022",
        "ftx_venue_insolvency_2022",
        "usdc_depeg_2023",
        "yen_carry_shock_2024",
        "hl_adl_cascade_2025",
    }
    assert crises["crisis_count"] == 7
    assert {s["crisis_id"] for s in crises["scenarios"]} == expected_ids
    assert crises["all_seven_survived"] is True
    assert crises["insolvency_count_capped"] == 0
    assert crises["insolvency_count_uncapped_benchmark"] >= 2
    assert crises["wing_caps_prevented_blowup"] is True
    assert crises["worst_capped_drawdown"] < 0.15
    assert crises["worst_uncapped_drawdown"] > crises["worst_capped_drawdown"]

    by_id = {s["crisis_id"]: s for s in crises["scenarios"]}
    for cid in ("black_thursday_2020", "luna_ust_contagion_2022", "ftx_venue_insolvency_2022"):
        assert by_id[cid]["wing_cap_triggered"] is True
        assert by_id[cid]["wing_protection_saved_pct"] > 0.0
        assert by_id[cid]["survived"] is True
    # Deep Black Thursday crash (-50% / -54%) breaches K_put (~0.671) cleanly and saves >4% NAV
    assert by_id["black_thursday_2020"]["wing_protection_saved_pct"] > 0.04
    # Moderate sub-strike shocks (e.g. USDC depeg -12% / -15%) MUST NOT falsely trigger 14d wing strike
    assert by_id["usdc_depeg_2023"]["wing_cap_triggered"] is False
    assert by_id["usdc_depeg_2023"]["wing_protection_saved_pct"] < 0.005


def test_purged_walk_forward_oos_purge_and_embargo_gaps(fixture_panel: OnChainVrpEventsPanel) -> None:
    wf = run_purged_walk_forward_oos(fixture_panel, n_splits=4, purge_days=5, embargo_days=5, min_train_days=90)
    assert wf["n_splits"] == 4
    assert wf["purge_days"] == 5
    assert wf["embargo_days"] == 5
    assert wf["total_oos_days"] >= 200
    assert wf["oos_net_metrics"]["sharpe"] > 0.50

    # Verify strict purge gap between train_end and test_start on every fold
    prev_test_end = -1
    for fold in wf["folds"]:
        tr_end = fold["train_range"][1]
        te_start, te_end = fold["test_range"]
        assert te_start - tr_end == 6  # 5 purge days strictly between train_end and test_start
        assert te_start > prev_test_end
        prev_test_end = te_end


def test_cscv_pbo_and_dsr_at_firm_registry_trials(
    fixture_panel: OnChainVrpEventsPanel,
    baseline_sim: Dict[str, Any],
) -> None:
    cscv = compute_cscv_pbo(fixture_panel, n_blocks=8)
    assert cscv["n_combinations"] == 70
    assert 0.0 <= cscv["pbo"] <= 1.0
    assert cscv["passes_pbo_gate"] is True

    dsr_firm = compute_psr_dsr(baseline_sim["daily_net_returns"], n_trials=FIRM_REGISTRY_TRIALS, firm_sr_sd=FIRM_SR_SD)
    dsr_low_n = compute_psr_dsr(baseline_sim["daily_net_returns"], n_trials=10, firm_sr_sd=FIRM_SR_SD)
    assert dsr_firm["n_trials"] == REGISTRY_TRIALS
    assert dsr_firm["firm_sr_sd"] == 0.91
    assert 0.0 <= dsr_firm["dsr"] <= dsr_firm["psr"] <= 1.0
    assert dsr_firm["dsr"] <= dsr_low_n["dsr"]


def test_almgren_chriss_capacity_curve_monotone_and_exact_breakeven(baseline_sim: Dict[str, Any]) -> None:
    cap = compute_almgren_chriss_capacity_curve(
        baseline_sim["daily_gross_returns"],
        annual_turnover=baseline_sim["annual_turnover"],
        onchain_hard_capacity_usd=5_000_000.0,
    )
    assert math.isclose(cap["impact_y_total"], 0.70, rel_tol=1.0e-9)
    pts = cap["points"]
    assert [p["aum_usd"] for p in pts] == [100_000.0, 1_000_000.0, 10_000_000.0, 50_000_000.0, 250_000_000.0]
    for i in range(len(pts) - 1):
        assert pts[i + 1]["net_sharpe"] <= pts[i]["net_sharpe"]
        assert pts[i + 1]["onchain_sleeve_utilization"] <= pts[i]["onchain_sleeve_utilization"]
        assert pts[i + 1]["total_oneway_cost_bp"] >= pts[i]["total_oneway_cost_bp"]

    # Exact consistency between breakeven_aum_usd and the tier curve
    be = cap["breakeven_aum_usd"]
    assert 100_000.0 < be < 50_000_000.0
    assert cap["zero_alpha_aum_usd"] >= be


def test_vrp_stateful_vintage_tranches_breach_put_on_consecutive_crash_days() -> None:
    """Codex Re-Audit H2: surviving 14-day vintage put strikes stay frozen at creation spot,
    so consecutive -10% and -18% days at 50% IV breach the surviving ~0.745*S0 put instead
    of resetting the strike down to ~0.671*S0."""
    tr, _ = eng.open_vrp_vintage_tranche(
        "BTC",
        open_idx=0,
        spot_entry=100_000.0,
        iv_entry=0.50,
        weight=0.10,
        wing_cap_sigma=3.0,
        roll_days=14,
    )
    expected_k_put = 100_000.0 * math.exp(-3.0 * 0.50 * math.sqrt(14.0 / 365.0))
    assert tr.k_put == pytest.approx(expected_k_put, rel=1e-6)
    assert 74_000.0 < tr.k_put < 75_500.0  # ~0.745 * S_0

    # Day 1: -10% -> spot = 90,000 (above 74.5k strike); strike MUST stay frozen!
    m1 = eng.mark_vrp_vintage_tranche(tr, 1, 90_000.0, 0.50)
    assert tr.k_put == pytest.approx(expected_k_put, rel=1e-12)
    assert m1["wing_strike_breached"] is False

    # Day 2: -18% -> spot = 73,800 (strictly BELOW frozen 74.5k strike -> genuine breach!)
    m2 = eng.mark_vrp_vintage_tranche(tr, 2, 73_800.0, 0.50)
    assert tr.k_put == pytest.approx(expected_k_put, rel=1e-12)
    assert m2["wing_strike_breached"] is True
    assert m2["wing_total_mtm_pnl"] > 0.0


def test_meucci_enb_and_sleeve_orthogonality(baseline_sim: Dict[str, Any]) -> None:
    assert 2.5 < baseline_sim["meucci_enb"] <= 4.0
    mat = baseline_sim["sleeve_correlation_matrix"]
    for s1 in SLEEVE_ORDER:
        assert math.isclose(mat[s1][s1], 1.0, abs_tol=1.0e-9)
        for s2 in SLEEVE_ORDER:
            assert math.isclose(mat[s1][s2], mat[s2][s1], abs_tol=1.0e-9)

    # Analytical sanity: identical sleeves => ENB == 1.0; orthogonal Walsh basis => ENB == 4.0
    base = [1.0, -1.0, 1.0, -1.0, 1.0, -1.0, 1.0, -1.0]
    dup = compute_meucci_sleeve_orthogonality({"a": base, "b": base, "c": base, "d": base})
    assert math.isclose(dup["effective_num_bets"], 1.0, abs_tol=1.0e-6)

    ortho = compute_meucci_sleeve_orthogonality(
        {
            "a": [1, 1, 1, 1, -1, -1, -1, -1],
            "b": [1, 1, -1, -1, 1, 1, -1, -1],
            "c": [1, -1, 1, -1, 1, -1, 1, -1],
            "d": [1, -1, -1, 1, -1, 1, 1, -1],
        }
    )
    assert math.isclose(ortho["effective_num_bets"], 4.0, abs_tol=1.0e-6)


# ---------------------------------------------------------------------------
# 6. Fail-Closed Guards, Reductions, Funding Sign & Strict JSON
# ---------------------------------------------------------------------------
def test_fail_closed_on_corrupt_stale_nan_and_non_monotonic_inputs(
    fixture_panel: OnChainVrpEventsPanel,
) -> None:
    b0, b1 = fixture_panel.bars[0], fixture_panel.bars[1]

    # Non-monotonic timestamps raise ValueError
    with pytest.raises(ValueError):
        OnChainVrpEventsPanel(bars=(b1, b0))

    # arrival_ts_ms < event_ts_ms raises ValueError
    with pytest.raises(ValueError):
        replace(b0, arrival_ts_ms=b0.event_ts_ms - 1)

    # bool-as-number rejected in config
    with pytest.raises(ValueError):
        OnChainVrpEventsConfig(vrp_rv_window=True)  # type: ignore[arg-type]

    # Stale (>48h), NaN IV, and corrupt-flagged bars fail closed safely with zero target risk
    mut_bars = list(fixture_panel.bars[:120])
    mut_bars[60] = replace(mut_bars[60], arrival_ts_ms=mut_bars[60].event_ts_ms + 49 * 3_600_000)
    mut_bars[70] = replace(mut_bars[70], btc_bvol_iv=float("nan"))
    mut_bars[80] = replace(mut_bars[80], data_stale_or_corrupt=True)
    sim = simulate_onchain_vrp_events_engine(OnChainVrpEventsPanel(bars=tuple(mut_bars)))
    assert sim["diagnostics"]["fail_closed_bars"] == 3
    for idx in (60, 70, 80):
        row = sim["decision_audit_rows"][idx]
        assert row["vrp_w"] == {"BTC": 0.0, "ETH": 0.0}
        assert row["defi_w"] == {}
        assert row["events_w"] == {"BTC": 0.0, "DEFI_HEDGE": 0.0, "ETH": 0.0}
        assert row["onchain_w"] == {"atomic": 0.0, "lst": 0.0}
    # Output stays 100% finite strict JSON even after NaN telemetry input
    assert json.loads(strict_json_dumps(sim))["diagnostics"]["fail_closed_bars"] == 3


def test_risk_reductions_never_blocked_by_rebalance_deadband() -> None:
    # Small increase below deadband is suppressed
    assert _apply_deadband_preserving_reductions(0.10, 0.102, 0.005) == 0.10
    # Small reduction below deadband is NEVER blocked
    assert _apply_deadband_preserving_reductions(0.10, 0.098, 0.005) == 0.098
    assert _apply_deadband_preserving_reductions(-0.10, -0.098, 0.005) == -0.098
    # Full flatten is NEVER blocked
    assert _apply_deadband_preserving_reductions(0.003, 0.0, 0.005) == 0.0


def test_funding_sign_convention_long_pays_positive() -> None:
    # GROUND_TRUTH.md §1.1: positive funding => longs pay, shorts receive.
    # Sleeve 4 holds a short ETH perp hedge: positive funding => +funding_pnl, negative => -funding_pnl.
    panel = build_onchain_vrp_fixture_panel(n_days=120, seed=7)
    pos_fund_bars = tuple(
        replace(b, eth_funding_daily=0.0002, lst_peg_discount_bp=90.0, lst_unstake_days=5.0)
        for b in panel.bars
    )
    neg_fund_bars = tuple(
        replace(b, eth_funding_daily=-0.0002, lst_peg_discount_bp=90.0, lst_unstake_days=5.0)
        for b in panel.bars
    )
    cfg = OnChainVrpEventsConfig(
        vrp_sleeve_budget=0.0,
        defi_sleeve_budget=0.0,
        events_sleeve_budget=0.0,
        onchain_arb_sleeve_budget=0.25,
        lst_min_net_roe_apr=0.0,
    )
    sim_pos = simulate_onchain_vrp_events_engine(OnChainVrpEventsPanel(bars=pos_fund_bars), cfg)
    sim_neg = simulate_onchain_vrp_events_engine(OnChainVrpEventsPanel(bars=neg_fund_bars), cfg)
    assert sim_pos["sleeve_attribution"][SLEEVE_ONCHAIN_ARB]["funding_pnl_usd"] > 0.0
    assert sim_neg["sleeve_attribution"][SLEEVE_ONCHAIN_ARB]["funding_pnl_usd"] < 0.0

    # Sleeve 3 holding long BTC during capitulation (fear_greed=10): positive funding => pays (< 0)
    long_pos_bars = tuple(replace(b, fear_greed=10.0, btc_funding_daily=0.0005, eth_funding_daily=0.0005) for b in panel.bars)
    long_neg_bars = tuple(replace(b, fear_greed=10.0, btc_funding_daily=-0.0005, eth_funding_daily=-0.0005) for b in panel.bars)
    cfg_ev = OnChainVrpEventsConfig(
        vrp_sleeve_budget=0.0,
        defi_sleeve_budget=0.0,
        events_sleeve_budget=0.25,
        onchain_arb_sleeve_budget=0.0,
    )
    ev_pos = simulate_onchain_vrp_events_engine(OnChainVrpEventsPanel(bars=long_pos_bars), cfg_ev)
    ev_neg = simulate_onchain_vrp_events_engine(OnChainVrpEventsPanel(bars=long_neg_bars), cfg_ev)
    assert ev_pos["sleeve_attribution"][SLEEVE_MACRO_EVENTS]["funding_pnl_usd"] < 0.0
    assert ev_neg["sleeve_attribution"][SLEEVE_MACRO_EVENTS]["funding_pnl_usd"] > 0.0


def test_strict_rfc8259_json_serialization_and_no_negative_zero() -> None:
    dumped = strict_json_dumps({"neg_zero": -0.0, "dec_neg_zero": Decimal("-0.00")})
    assert "-0.0" not in dumped
    assert json.loads(dumped) == {"dec_neg_zero": 0.0, "neg_zero": 0.0}

    with pytest.raises(ValueError):
        strict_json_dumps({"bad": float("nan")})
    with pytest.raises(ValueError):
        strict_json_dumps({"bad": float("inf")})


# ---------------------------------------------------------------------------
# 7. Real On-Disk Parquet Schema Loader Tests (Self-Contained in tmp_path)
# ---------------------------------------------------------------------------
def test_disk_loader_schema_compatibility_and_bvol_unit_conversion(tmp_path: Path) -> None:
    pd = pytest.importorskip("pandas")

    data_dir = tmp_path / "data"
    for sub in ("binance_bvol", "llama/tvl", "events", "hl/d1", "universe"):
        (data_dir / sub).mkdir(parents=True, exist_ok=True)

    dates = pd.date_range("2025-01-01", periods=130, freq="D")

    # 1. Binance BVOL in percentage points (42.8 -> 0.428 decimal IV!)
    pd.DataFrame({"iv": [42.8 + 0.1 * (i % 15) for i in range(len(dates))]}, index=dates).to_parquet(
        data_dir / "binance_bvol" / "BTC.parquet"
    )
    pd.DataFrame({"iv": [51.2 + 0.15 * (i % 15) for i in range(len(dates))]}, index=dates).to_parquet(
        data_dir / "binance_bvol" / "ETH.parquet"
    )

    # 2. BTC & ETH prices in hl/d1 (`c`) and funding in universe (`close`, `funding`)
    btc_px = [70_000.0 * (1.0 + 0.001 * math.sin(i / 5.0)) for i in range(len(dates))]
    eth_px = [3_000.0 * (1.0 + 0.0015 * math.cos(i / 4.0)) for i in range(len(dates))]
    pd.DataFrame({"o": btc_px, "h": btc_px, "l": btc_px, "c": btc_px, "v": [1e4] * len(dates)}, index=dates).to_parquet(
        data_dir / "hl" / "d1" / "BTC.parquet"
    )
    pd.DataFrame({"o": eth_px, "h": eth_px, "l": eth_px, "c": eth_px, "v": [2e4] * len(dates)}, index=dates).to_parquet(
        data_dir / "hl" / "d1" / "ETH.parquet"
    )
    pd.DataFrame({"close": btc_px, "qvol": [1e9] * len(dates), "funding": [0.0003] * len(dates)}, index=dates).to_parquet(
        data_dir / "universe" / "BTCUSDT.parquet"
    )

    # 3. Stablecoin supply & DeFi TVLs (including MKR -> SKY fallback alias!)
    pd.DataFrame({"supply": [200e9 + i * 2e8 for i in range(len(dates))]}, index=dates).to_parquet(
        data_dir / "llama" / "stable.parquet"
    )
    for idx, sym in enumerate(("AAVE", "UNI", "LDO", "PENDLE", "CRV", "COMP", "SUSHI", "GMX", "DYDX")):
        px = [10.0 + idx + 0.2 * math.sin(i / 6.0 + idx) for i in range(len(dates))]
        tvl = [1e9 * (1.0 + 0.05 * math.sin(i / 8.0 + idx)) for i in range(len(dates))]
        pd.DataFrame({"c": px}, index=dates).to_parquet(data_dir / "hl" / "d1" / f"{sym}.parquet")
        pd.DataFrame({"tvl": tvl}, index=dates).to_parquet(data_dir / "llama" / "tvl" / f"{sym}.parquet")
    # Provide SKY.parquet for MKR fallback
    pd.DataFrame({"c": [1500.0 + i for i in range(len(dates))]}, index=dates).to_parquet(data_dir / "hl" / "d1" / "MKR.parquet")
    pd.DataFrame({"tvl": [5e9 + i * 1e7 for i in range(len(dates))]}, index=dates).to_parquet(data_dir / "llama" / "tvl" / "SKY.parquet")

    # 4. Events: COT (weekly, check +3d lag!), FOMC, Fear & Greed, Hashrate, unsorted Hacks w/ None symbol
    cot_dates = pd.date_range("2025-01-07", periods=18, freq="7D")
    cot_data = {c: [0.15 * ((-1) ** i) for i in range(len(cot_dates))] for c in COT_MACRO_COLUMNS}
    pd.DataFrame(cot_data, index=cot_dates).to_parquet(data_dir / "events" / "cot.parquet")

    fomc_dates = pd.DatetimeIndex(["2025-01-29", "2025-03-19", "2025-05-07"])
    pd.DataFrame({"decision": [1, 1, 1]}, index=fomc_dates).to_parquet(data_dir / "events" / "fomc.parquet")

    pd.DataFrame({"value": [15.0 if i % 25 == 0 else 55.0 for i in range(len(dates))]}, index=dates).to_parquet(
        data_dir / "events" / "fear_greed.parquet"
    )
    pd.DataFrame({"value": [700e6 + i * 1e6 for i in range(len(dates))]}, index=dates).to_parquet(
        data_dir / "events" / "hashrate.parquet"
    )
    # Intentionally unsorted hacks with None symbol row
    pd.DataFrame(
        {
            "date": pd.to_datetime(["2025-03-10", "2025-02-05", "2025-03-10"]),
            "symbol": ["AAVE", None, "CRV"],
            "usd": [25_000_000.0, 12_000_000.0, 15_000_000.0],
            "name": ["ProtoA", "UnknownProto", "ProtoB"],
        }
    ).to_parquet(data_dir / "events" / "hacks.parquet")

    panel = load_onchain_vrp_events_panel_from_disk(tmp_path)
    assert panel.source_mode == "DISK_PARQUET"
    assert len(panel.bars) == 130
    # Verify exact BVOL percentage-points -> decimal IV conversion (42.8 -> 0.428)
    assert math.isclose(panel.bars[0].btc_bvol_iv, 0.428, rel_tol=1.0e-9)
    assert math.isclose(panel.bars[0].eth_bvol_iv, 0.512, rel_tol=1.0e-9)
    # Verify MKR fell back to SKY.parquet
    assert "MKR" in panel.provenance["loaded_tvl_protocols"]
    # Verify COT +3d arrival lag: Tuesday 2025-01-07 release is NOT visible on 2025-01-07..09, arrives 2025-01-10
    bar_by_date = {b.date_utc: b for b in panel.bars}
    assert bar_by_date["2025-01-09"].cot_positioning == {}
    assert "SPY" in bar_by_date["2025-01-10"].cot_positioning
    # Verify unsorted hacks aggregated cleanly per date
    assert math.isclose(bar_by_date["2025-03-10"].hack_usd_today, 40_000_000.0, rel_tol=1.0e-9)
    assert set(bar_by_date["2025-03-10"].hack_symbols_today) == {"AAVE", "CRV"}
    assert math.isclose(bar_by_date["2025-02-05"].hack_usd_today, 12_000_000.0, rel_tol=1.0e-9)
    # Verify FOMC pre-announcement & decision day alignment
    assert bar_by_date["2025-01-28"].days_to_next_fomc == 1
    assert bar_by_date["2025-01-29"].is_fomc_day is True

    sim = simulate_onchain_vrp_events_engine(panel)
    assert sim["nav_accounting"]["nav_conservation_residual_usd_exact"] == "0.00"


def test_disk_loader_fails_closed_when_required_files_missing(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        load_onchain_vrp_events_panel_from_disk(tmp_path)


# ---------------------------------------------------------------------------
# 8. Config Validation & Full Institutional Summary Builder
# ---------------------------------------------------------------------------
def test_config_validation_rejects_invalid_and_unknown_parameters() -> None:
    with pytest.raises(ValueError):
        OnChainVrpEventsConfig(fg_capitulation_level=85.0, fg_euphoria_level=80.0)
    with pytest.raises(ValueError):
        OnChainVrpEventsConfig(stable_short_window=30, stable_long_window=14)
    with pytest.raises(ValueError):
        OnChainVrpEventsConfig(hashrate_fast_window=60, hashrate_slow_window=30)
    with pytest.raises(ValueError):
        eng._resolve_config({"nonexistent_knob": 123})


def test_summary_builder_end_to_end_provenance_and_completeness(fixture_panel: OnChainVrpEventsPanel) -> None:
    s1 = build_onchain_vrp_events_summary(fixture_panel)
    s2 = build_onchain_vrp_events_summary(fixture_panel)

    assert s1["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert s1["live_order_capable"] is False
    assert s1["fee_schedule_verified"] is False
    assert s1["provenance_tier"] == PROVENANCE_TIER_OFFLINE
    assert s1["is_live_data"] is False
    assert s1["live_claims"] is False
    assert len(s1["summary_sha256"]) == 64
    assert s1["summary_sha256_16"] == s1["summary_sha256"][:16]
    assert s1["summary_sha256"] == s2["summary_sha256"]

    # Every required proof-suite section present and RFC-8259 JSON serializable
    for key in (
        "baseline_1x",
        "lookahead_invariance_proof",
        "cost_stress_ladder",
        "seven_crypto_crises",
        "purged_walk_forward_oos",
        "statistical_discipline",
        "almgren_chriss_capacity",
    ):
        assert key in s1
    assert set(s1["baseline_1x"]["sleeve_attribution"].keys()) == set(SLEEVE_ORDER)
    assert len(DEFI_TVL_UNIVERSE) == 11
    parsed = json.loads(strict_json_dumps(s1))
    assert parsed["summary_sha256"] == s1["summary_sha256"]


# ---------------------------------------------------------------------------
# 9. Adversarial Audit W17-B Regressions: Horizon-Consistent BSM Wing MTM &
#    Bounded DeFiLlama Staleness/Lag + No Synthetic LST Quotes on Disk
# ---------------------------------------------------------------------------
def test_vrp_purchased_wing_consistent_strike_maturity_and_no_1day_cap_credit() -> None:
    # For iv=0.60, roll_days=14, wing_cap_sigma=3.0:
    #   log_m = 3.0 * 0.60 * sqrt(14/365) = 0.352525 => K_put = exp(-0.352525) = 0.702911
    # A -15% 1-day move (S1 = 0.85, log_r = -0.1625) exceeds 3.0*sigma_1d (9.42%)
    # yet stays FAR ABOVE the purchased 14-day put strike (0.7029).
    iv = 0.60
    r_15 = math.log(0.85)
    mtm_15 = bsm_iron_butterfly_day_mtm(
        iv, r_15, iv_mark=iv, wing_cap_sigma=3.0, wing_skew_mult=1.35, roll_days=14
    )
    expected_log_m_14d = 3.0 * iv * math.sqrt(14.0 / 365.0)
    assert mtm_15["log_moneyness"] == pytest.approx(expected_log_m_14d, rel=1e-12)
    assert mtm_15["k_put"] == pytest.approx(math.exp(-expected_log_m_14d), rel=1e-12)
    assert mtm_15["wing_strike_breached"] is False
    # Honest OTM BSM wing MTM on -15% move is small (< 1% of notional), NEVER a fake 9.42% cap!
    assert 0.0 < mtm_15["wing_total_mtm_pnl"] < 0.01
    assert mtm_15["net_iron_butterfly_pnl"] < -0.07
    # Exact telescoping conservation: wing_theta_cost == wing_entry_px / 14 & no double counting
    assert mtm_15["wing_theta_cost"] == pytest.approx(mtm_15["wing_entry_px"] / 14.0, rel=1e-12)
    assert (mtm_15["wing_mtm_payoff"] - mtm_15["wing_theta_cost"]) == pytest.approx(
        mtm_15["wing_total_mtm_pnl"], abs=1e-12
    )
    assert bsm_otm_wing_daily_premium_frac(iv, wing_cap_sigma=3.0, wing_skew_mult=1.35, roll_days=14) == pytest.approx(
        mtm_15["wing_theta_cost"] + mtm_15["wing_spread_cost"], rel=1e-12
    )

    # Deep crash past purchased 14-day strike (S1 = 0.50 < K_put = 0.7029) MUST trigger wing strike
    # and credit authentic Black-76 ITM protection at K_put
    mtm_50 = bsm_iron_butterfly_day_mtm(
        iv, math.log(0.50), iv_mark=iv, wing_cap_sigma=3.0, wing_skew_mult=1.35, roll_days=14
    )
    assert mtm_50["wing_strike_breached"] is True
    intrinsic_put_50 = mtm_50["k_put"] - 0.50
    assert mtm_50["wing_total_mtm_pnl"] > intrinsic_put_50 - mtm_50["wing_entry_px"] - 1e-3

    # 1-day maturity (roll_days=1) strikes at 3.0*sigma_1d (~9.42%) and settles at exact intrinsic payoff
    mtm_1d = bsm_iron_butterfly_day_mtm(
        iv, r_15, iv_mark=iv, wing_cap_sigma=3.0, wing_skew_mult=1.35, roll_days=1
    )
    expected_log_m_1d = 3.0 * iv / math.sqrt(365.0)
    assert mtm_1d["log_moneyness"] == pytest.approx(expected_log_m_1d, rel=1e-12)
    assert mtm_1d["wing_strike_breached"] is True
    assert mtm_1d["wing_mark_px"] == pytest.approx(mtm_1d["k_put"] - 0.85, abs=1e-12)

    # End-to-end simulator check: -15% shock with 14d wings must NOT trigger wing_cap_activations
    # and must match exact BSM MTM with $0.00 Decimal NAV conservation in PAPER_SHADOW_ONLY mode.
    base_panel = build_onchain_vrp_fixture_panel(n_days=120, seed=101)
    clean_bars = []
    btc_p = 50_000.0
    eth_p = 3_000.0
    for i, b in enumerate(base_panel.bars):
        if i == 50:
            # -15% shock (> 9.42% 1-day 3-sigma, still way above 14-day put strike K_put=0.7029)
            btc_p *= 0.85
            eth_p *= 0.85
        elif i > 0:
            step = 1.005 if i % 2 == 0 else 0.995
            btc_p *= step
            eth_p *= step
        clean_bars.append(
            replace(
                b,
                btc_close=round(btc_p, 4),
                eth_close=round(eth_p, 4),
                btc_bvol_iv=0.60,
                eth_bvol_iv=0.60,
            )
        )
    vrp_cfg = OnChainVrpEventsConfig(
        vrp_sleeve_budget=0.25,
        defi_sleeve_budget=0.0,
        events_sleeve_budget=0.0,
        onchain_arb_sleeve_budget=0.0,
        vrp_roll_days=14,
        vrp_wing_cap_sigma=3.0,
        vrp_pause_bvol_percentile=0.99,
    )
    sim_vrp = simulate_onchain_vrp_events_engine(
        OnChainVrpEventsPanel(bars=tuple(clean_bars), defi_universe=base_panel.defi_universe),
        vrp_cfg,
        starting_capital_usd=1_000_000.0,
    )
    assert sim_vrp["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert sim_vrp["live_order_capable"] is False
    assert sim_vrp["wing_cap_activations"] == 0
    assert sim_vrp["nav_accounting"]["nav_conservation_residual_usd_exact"] == "0.00"
    # Day 50 had active VRP weight and suffered honest un-capped -15% iron-butterfly MTM loss
    assert sim_vrp["decision_audit_rows"][49]["vrp_w"]["BTC"] > 0.05
    assert sim_vrp["daily_net_returns"][50] < -0.010


def test_disk_loader_bounded_staleness_llama_lag_and_no_synthetic_lst_quotes(tmp_path: Path) -> None:
    pd = pytest.importorskip("pandas")

    data_dir = tmp_path / "data"
    for sub in ("binance_bvol", "llama/tvl", "events", "hl/d1", "universe"):
        (data_dir / sub).mkdir(parents=True, exist_ok=True)

    n_days = 75
    dates = pd.date_range("2025-01-01", periods=n_days, freq="D")

    pd.DataFrame({"iv": [48.0] * n_days}, index=dates).to_parquet(data_dir / "binance_bvol" / "BTC.parquet")
    pd.DataFrame({"iv": [54.0] * n_days}, index=dates).to_parquet(data_dir / "binance_bvol" / "ETH.parquet")
    btc_px = [70_000.0 * (1.0 + 0.001 * math.sin(i / 4.0)) for i in range(n_days)]
    eth_px = [3_000.0 * (1.0 + 0.0012 * math.cos(i / 4.0)) for i in range(n_days)]
    pd.DataFrame({"c": btc_px}, index=dates).to_parquet(data_dir / "hl" / "d1" / "BTC.parquet")
    pd.DataFrame({"c": eth_px}, index=dates).to_parquet(data_dir / "hl" / "d1" / "ETH.parquet")
    pd.DataFrame({"close": eth_px, "funding": [0.0004] * n_days}, index=dates).to_parquet(
        data_dir / "universe" / "ETHUSDT.parquet"
    )

    # Stablecoin supply stops updating after day 39 (index 39 = 2025-02-09)
    stable_dates = dates[:40]
    stable_vals = [200e9 + i * 5e8 for i in range(len(stable_dates))]
    pd.DataFrame({"supply": stable_vals}, index=stable_dates).to_parquet(data_dir / "llama" / "stable.parquet")

    # AAVE TVL stops updating after day 44 (index 44 = 2025-02-14); others cover all 75 days
    for idx, sym in enumerate(("AAVE", "UNI", "LDO", "PENDLE", "CRV", "COMP")):
        px = [10.0 + idx + 0.25 * math.sin(i / 5.0 + idx) for i in range(n_days)]
        pd.DataFrame({"c": px}, index=dates).to_parquet(data_dir / "hl" / "d1" / f"{sym}.parquet")
        tvl_dates = dates[:45] if sym == "AAVE" else dates
        tvl_vals = [1e9 * (1.0 + 0.08 * math.sin(i / 7.0 + idx)) for i in range(len(tvl_dates))]
        pd.DataFrame({"tvl": tvl_vals}, index=tvl_dates).to_parquet(data_dir / "llama" / "tvl" / f"{sym}.parquet")

    # Guardrail checks: max_staleness_days > 2 and llama_arrival_lag_days < 1 MUST be rejected
    with pytest.raises(ValueError, match="max_staleness_days"):
        load_onchain_vrp_events_panel_from_disk(tmp_path, max_staleness_days=3)
    with pytest.raises(ValueError, match="llama_arrival_lag_days"):
        load_onchain_vrp_events_panel_from_disk(tmp_path, llama_arrival_lag_days=0)

    panel = load_onchain_vrp_events_panel_from_disk(
        tmp_path,
        protocols=("AAVE", "UNI", "LDO", "PENDLE", "CRV", "COMP"),
    )
    assert panel.provenance["llama_arrival_lag_days"] == 1
    assert panel.provenance["max_staleness_days"] == 2
    assert panel.provenance["lst_quotes_loaded"] is False

    # 1. Honest +1d publication lag on DeFiLlama snapshots:
    # Day 0 has NOT arrived yet; Day 1 carries Day 0's snapshot.
    assert panel.bars[0].stablecoin_supply_usd is None
    assert panel.bars[0].defi_tvl_usd["AAVE"] is None
    assert panel.bars[1].stablecoin_supply_usd == pytest.approx(stable_vals[0], rel=1e-12)

    # 2. Bounded forward-fill <= 2 days on stablecoin supply:
    # Last obs day 39 arrives day 40 (0d stale), forward-fills day 41 (1d) & day 42 (2d),
    # then emits None on day 43+ (3d+ stale > max_staleness_days=2)!
    assert panel.bars[40].stablecoin_supply_usd == pytest.approx(stable_vals[39], rel=1e-12)
    assert panel.bars[41].stablecoin_supply_usd == pytest.approx(stable_vals[39], rel=1e-12)
    assert panel.bars[42].stablecoin_supply_usd == pytest.approx(stable_vals[39], rel=1e-12)
    assert panel.bars[43].stablecoin_supply_usd is None
    assert panel.bars[60].stablecoin_supply_usd is None

    # 3. Bounded forward-fill <= 2 days on protocol TVL (AAVE last obs day 44 -> arrives day 45,
    # valid days 46 & 47, MUST emit None on day 48+):
    assert panel.bars[45].defi_tvl_usd["AAVE"] is not None
    assert panel.bars[47].defi_tvl_usd["AAVE"] is not None
    assert panel.bars[48].defi_tvl_usd["AAVE"] is None
    assert panel.bars[65].defi_tvl_usd["AAVE"] is None

    # 4. NEVER synthesize fake LST quotes (12 bp / 3.2% / 5d / $2M) when absent on disk!
    for bar in panel.bars:
        assert bar.lst_quote_observed is False
        assert bar.lst_peg_discount_bp is None
        assert bar.lst_staking_apr is None
        assert bar.lst_unstake_days is None
        assert bar.onchain_pool_depth_usd is None

    # 5. End-to-end fail-closed simulation:
    #   - LST weight MUST be 0.0 on EVERY bar when real LST quotes are absent
    #   - DeFi sleeve MUST fail closed to {} once stablecoin supply goes stale (bars >= 43)
    sim = simulate_onchain_vrp_events_engine(panel)
    assert sim["nav_accounting"]["nav_conservation_residual_usd_exact"] == "0.00"
    assert all(row["onchain_w"]["lst"] == 0.0 for row in sim["decision_audit_rows"])
    assert all(row["defi_w"] == {} for row in sim["decision_audit_rows"][43:])

    # 6. Direct LST entry gate guard: even with attractive numeric fields, lst_quote_observed=False => 0.0 weight
    unobs_bars = tuple(
        replace(
            b,
            lst_peg_discount_bp=95.0,
            lst_staking_apr=0.05,
            lst_unstake_days=4.0,
            onchain_pool_depth_usd=2_500_000.0,
            lst_quote_observed=False,
        )
        for b in panel.bars
    )
    sim_unobs = simulate_onchain_vrp_events_engine(
        OnChainVrpEventsPanel(bars=unobs_bars, defi_universe=panel.defi_universe)
    )
    assert all(row["onchain_w"]["lst"] == 0.0 for row in sim_unobs["decision_audit_rows"])
