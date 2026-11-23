"""Comprehensive verification suite for APEX Wave 15 System Engine #3:
`apex/fund/apex_total_system_orchestrator.py`.

Covers:
1. Constitutional & safety boundaries (`PAPER_SHADOW_ONLY`, `LIVE_ORDER_CAPABLE=False`,
   `CANDIDATE_STATUS="UNREGISTERED_RESEARCH_CANDIDATE"`, `FEE_SCHEDULE_VERIFIED=False`,
   `live=True` -> `PermissionError`, pure Python stdlib AST import audit).
2. 12x12 correlation matrix symmetry, unit diagonal, strict positive definiteness
   (Jacobi eigenvalues > 0 + Cholesky), and crisis correlation convergence (`>= 0.75`
   crowded cluster vs negative convex offsets on `svi_options_tail_hedge` &
   `oracle_mark_backstop_arb`).
3. Bit-for-bit prefix-invariance lookahead shuffling proof (`prefix_sha256`) on BOTH
   `allocate_total_system_causal` AND `simulate_total_apex_system`, plus shuffled-label
   null control.
4. Fail-closed telemetry handling (NaN/Inf/bool-as-number/unknown regime -> zero weights),
   single-pillar cap (`<= 20%`), single-venue cap (`<= 35%`), margin utilization (`<= 80%`),
   VPIN/Hawkes cancel shield, and unblockable risk reduction under stress.
5. Exact `decimal.Decimal` (`ROUND_HALF_UP`) NAV conservation (`residual == "0.00"`),
   SVI funding-financed OTM put budget `<= 25%` of positive funding surplus with `$0.00`
   principal borrowed.
6. Strict `1.0x -> 1.5x -> 2.0x -> 3.0x` execution cost stress monotonicity and
   positive 2.0x-cost return.
7. Strict `$100k -> $250M` Almgren-Chriss AUM capacity Sharpe decay monotonicity,
   exact closed-form optimal AUM for maximum dollar profit (`4/9 * zero_alpha_aum`),
   and honest `daily_compounding_gap_analysis` vs `1%/day` (`+3,678%/yr`).
8. 7-crisis historical crypto stress survival (`DYNAMIC_RATCHET_TOTAL` survives all 7
   mandatory crises `2020-03..2025-10` without liquidation).
9. Purged Walk-Forward OOS, Bailey-Lopez de Prado DSR (`N=320`, `FIRM_SR_SD=0.91`),
   CSCV PBO, strict RFC-8259 JSON (`allow_nan=False`), and deterministic replay.
"""
from __future__ import annotations

import ast
from dataclasses import replace
from decimal import Decimal
import hashlib
import json
import math
from pathlib import Path
import random
import re
import sys
import pytest

from apex.fund import apex_total_system_orchestrator as atso
from apex.trials import REGISTRY_TRIALS


# ---------------------------------------------------------------------------
# 1. Constitutional Safety, Pure Stdlib Audit & Fail-Closed Live Guard
# ---------------------------------------------------------------------------
def test_constitutional_constants_and_live_permission_error() -> None:
    assert atso.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert atso.LIVE_ORDER_CAPABLE is False
    assert atso.CANDIDATE_STATUS == "UNREGISTERED_RESEARCH_CANDIDATE"
    assert atso.FEE_SCHEDULE_VERIFIED is False
    assert atso.ADVISORY_ONLY is True
    assert atso.FIRM_REGISTRY_TRIALS == REGISTRY_TRIALS
    assert math.isclose(atso.FIRM_SR_SD, 0.91, rel_tol=0.0, abs_tol=1e-12)
    assert len(atso.PILLAR_IDS) == 12
    assert len(atso.VOL_PROFILE_IDS) == 5
    assert len(atso.CANONICAL_CRISIS_IDS) == 7

    panel = atso.generate_total_system_panel(n_days=60, seed=101)

    with pytest.raises(PermissionError, match="PAPER_SHADOW_ONLY"):
        atso.guard_paper_shadow_only(live=True)

    with pytest.raises(PermissionError, match="PAPER_SHADOW_ONLY"):
        atso.allocate_total_system_causal(
            panel["pillar_returns"],
            panel["pillar_vols"],
            atso.REGIME_CALM_CARRY,
            0.2,
            0.2,
            0.0,
            live=True,
        )

    with pytest.raises(PermissionError, match="PAPER_SHADOW_ONLY"):
        atso.simulate_total_apex_system(
            starting_capital_usd=200_000.0,
            n_days=60,
            custom_panel=panel,
            live=True,
        )

    with pytest.raises(PermissionError, match="PAPER_SHADOW_ONLY"):
        atso.build_total_system_summary(starting_capital_usd=200_000.0, n_days=120, live=True)


def test_pure_python_stdlib_only_no_io_or_network() -> None:
    mod_path = Path(atso.__file__).resolve()
    tree = ast.parse(mod_path.read_text(encoding="utf-8"))
    stdlib_names = set(sys.stdlib_module_names)
    forbidden_stdlib = {
        "os",
        "pathlib",
        "urllib",
        "http",
        "socket",
        "subprocess",
        "shutil",
        "datetime",
        "time",
        "requests",
        "httpx",
        "aiohttp",
        "ccxt",
        "numpy",
        "scipy",
        "pandas",
        "web3",
        "eth_account",
    }

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                assert top in stdlib_names, f"non-stdlib import detected: {alias.name}"
                assert top not in forbidden_stdlib, f"forbidden I/O/network/clock import: {alias.name}"
        elif isinstance(node, ast.ImportFrom) and node.module and getattr(node, "module", None) != "apex.trials":
            top = node.module.split(".")[0]
            assert top in stdlib_names, f"non-stdlib from-import detected: {node.module}"
            assert top not in forbidden_stdlib, f"forbidden I/O/network/clock import: {node.module}"
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id != "open", "disk file I/O open() is forbidden in pure orchestrator"


# ---------------------------------------------------------------------------
# 2. 12x12 Correlation Matrix Symmetry, SPD & Crisis Correlation Convergence
# ---------------------------------------------------------------------------
def test_12_pillar_correlation_matrix_spd_and_crisis_convergence() -> None:
    normal_corr = atso.build_12_pillar_correlation_matrix(stress_mode=False)
    crisis_corr = atso.build_12_pillar_correlation_matrix(stress_mode=True)

    assert len(normal_corr) == 12 and all(len(row) == 12 for row in normal_corr)
    assert len(crisis_corr) == 12 and all(len(row) == 12 for row in crisis_corr)

    normal_audit = atso.verify_correlation_matrix_spd(normal_corr)
    crisis_audit = atso.verify_correlation_matrix_spd(crisis_corr)

    for audit in (normal_audit, crisis_audit):
        assert audit["is_symmetric"] is True
        assert audit["is_unit_diagonal"] is True
        assert audit["is_spd"] is True
        assert audit["cholesky_succeeded"] is True
        assert audit["min_eigenvalue"] > 0.05

    # Normal regime has low cross-pillar correlation; crisis spikes crowded cluster to >= 0.75
    assert normal_audit["avg_off_diagonal_corr"] < 0.25
    assert crisis_audit["crowded_cluster_avg_corr"] >= 0.75
    assert crisis_audit["crowded_cluster_min_corr"] >= 0.74
    assert crisis_audit["crowded_cluster_avg_corr"] > normal_audit["crowded_cluster_avg_corr"] + 0.50

    # Convex crisis-offset pillars flip strongly negative vs crowded risk cluster in crises
    assert crisis_audit["svi_vs_crowded_avg_corr"] <= -0.55
    assert crisis_audit["oracle_backstop_vs_crowded_avg_corr"] <= -0.42
    # And SVI + Oracle Backstop correlate positively with each other during crashes
    svi_i = atso.PILLAR_INDEX["svi_options_tail_hedge"]
    orc_i = atso.PILLAR_INDEX["oracle_mark_backstop_arb"]
    assert crisis_corr[svi_i][orc_i] >= 0.50


# ---------------------------------------------------------------------------
# 3. Lookahead Shuffling Proof (Bit-for-Bit Prefix Invariance)
# ---------------------------------------------------------------------------
def test_allocate_total_system_causal_bit_for_bit_prefix_invariance() -> None:
    panel = atso.generate_total_system_panel(n_days=140, seed=777)
    cutoff = 70

    rng = random.Random(9991)
    mut_returns = {}
    mut_vols = {}
    for pid in atso.PILLAR_IDS:
        r_orig = list(panel["pillar_returns"][pid])
        tail = list(r_orig[cutoff + 1 :])
        rng.shuffle(tail)
        mut_returns[pid] = r_orig[: cutoff + 1] + [x * rng.uniform(-4.0, 4.0) + 0.02 for x in tail]

        v_orig = list(panel["pillar_vols"][pid])
        mut_vols[pid] = v_orig[: cutoff + 1] + [rng.uniform(0.002, 0.09) for _ in range(len(v_orig) - cutoff - 1)]

    # Check every bar t <= cutoff produces bit-for-bit identical allocator output
    base_prefix = []
    mut_prefix = []
    for t in range(10, cutoff + 1, 5):
        ctx = panel["context_bars"][t]
        out_base = atso.allocate_total_system_causal(
            panel["pillar_returns"],
            panel["pillar_vols"],
            ctx.regime_label,
            ctx.hawkes_score,
            ctx.vpin_score,
            0.03,
            profile="DYNAMIC_RATCHET_TOTAL",
            as_of_index=t,
        )
        out_mut = atso.allocate_total_system_causal(
            mut_returns,
            mut_vols,
            ctx.regime_label,
            ctx.hawkes_score,
            ctx.vpin_score,
            0.03,
            profile="DYNAMIC_RATCHET_TOTAL",
            as_of_index=t,
        )
        assert out_base == out_mut, f"causal allocator leaked future data at bar {t}"
        base_prefix.append(out_base)
        mut_prefix.append(out_mut)

    sha_base = hashlib.sha256(atso.dumps_strict_json(base_prefix).encode("utf-8")).hexdigest()
    sha_mut = hashlib.sha256(atso.dumps_strict_json(mut_prefix).encode("utf-8")).hexdigest()
    assert sha_base == sha_mut


def test_simulate_total_apex_system_lookahead_shuffling_proof() -> None:
    panel = atso.generate_total_system_panel(n_days=220, seed=20261122)
    proof = atso.run_total_system_lookahead_proof(
        panel=panel,
        starting_capital_usd=200_000.0,
        profile="DYNAMIC_RATCHET_TOTAL",
        cutoff_idx=110,
        seed=20261122,
    )
    assert proof["passed"] is True
    assert proof["weight_mismatches"] == 0
    assert proof["levered_weight_mismatches"] == 0
    assert proof["regime_mismatches"] == 0
    assert proof["net_return_mismatches"] == 0
    assert proof["nav_mismatches"] == 0
    assert proof["prefix_sha256"] == proof["mutated_prefix_sha256"]
    assert len(proof["prefix_sha256"]) == 64
    assert proof["null_control_passed"] is True


# ---------------------------------------------------------------------------
# 4. Fail-Closed Telemetry, Polytope Caps & VPIN/Hawkes Shield
# ---------------------------------------------------------------------------
def test_allocator_fail_closed_and_hard_caps() -> None:
    panel = atso.generate_total_system_panel(n_days=80, seed=55)

    # Normal active call verifies caps
    res_ok = atso.allocate_total_system_causal(
        panel["pillar_returns"],
        panel["pillar_vols"],
        atso.REGIME_CALM_CARRY,
        hawkes_score=0.20,
        vpin_score=0.20,
        current_dd=0.01,
        profile="DYNAMIC_RATCHET_TOTAL",
    )
    assert res_ok["fail_closed_triggered"] is False
    assert res_ok["max_pillar_share"] <= 0.20 + 1e-6
    assert res_ok["max_venue_share"] <= 0.35 + 1e-6
    assert res_ok["portfolio_margin_util"] <= 0.80 + 1e-6
    assert res_ok["active_pillar_count"] >= 6
    assert res_ok["enb"] >= 4.0

    # High VPIN/Hawkes triggers cancel shield and cuts MM/HFT relative allocation
    res_toxic = atso.allocate_total_system_causal(
        panel["pillar_returns"],
        panel["pillar_vols"],
        atso.REGIME_CRISIS_CONTAGION,
        hawkes_score=0.92,
        vpin_score=0.90,
        current_dd=0.06,
        profile="DYNAMIC_RATCHET_TOTAL",
        prev_weights=res_ok["levered_weights"],
    )
    assert res_toxic["vpin_cancel_shield_active"] is True
    assert res_toxic["gross_leverage"] < res_ok["gross_leverage"]
    assert res_toxic["normalized_weights"]["maker_rebate_queue_hft"] < res_ok["normalized_weights"]["maker_rebate_queue_hft"]
    assert res_toxic["normalized_weights"]["svi_options_tail_hedge"] > res_ok["normalized_weights"]["svi_options_tail_hedge"]

    # Fail-closed on NaN, Inf, bool-as-number, unknown regime, or NaN in history
    bad_cases = [
        (atso.REGIME_FAIL_CLOSED_HALT, 0.2, 0.2, 0.01),
        ("UNKNOWN_REGIME", 0.2, 0.2, 0.01),
        (atso.REGIME_CALM_CARRY, float("nan"), 0.2, 0.01),
        (atso.REGIME_CALM_CARRY, 0.2, float("inf"), 0.01),
        (atso.REGIME_CALM_CARRY, 0.2, 0.2, -0.05),
        (atso.REGIME_CALM_CARRY, True, 0.2, 0.01),
    ]
    for reg, hk, vp, dd in bad_cases:
        out = atso.allocate_total_system_causal(
            panel["pillar_returns"],
            panel["pillar_vols"],
            reg,
            hk,
            vp,
            dd,
            profile="DYNAMIC_RATCHET_TOTAL",
        )
        assert out["fail_closed_triggered"] is True
        assert out["gross_leverage"] == 0.0
        assert all(w == 0.0 for w in out["levered_weights"].values())

    bad_hist = {pid: list(panel["pillar_returns"][pid]) for pid in atso.PILLAR_IDS}
    bad_hist["hl_core_perp_carry_trend"][-1] = float("nan")
    out_nan = atso.allocate_total_system_causal(
        bad_hist,
        panel["pillar_vols"],
        atso.REGIME_CALM_CARRY,
        0.2,
        0.2,
        0.01,
    )
    assert out_nan["fail_closed_triggered"] is True
    assert out_nan["gross_leverage"] == 0.0


# ---------------------------------------------------------------------------
# 5. Exact Decimal Equity Conservation & SVI Put Budget Invariants
# ---------------------------------------------------------------------------
def test_exact_decimal_nav_conservation_and_svi_put_budget() -> None:
    sim = atso.simulate_total_apex_system(
        starting_capital_usd=Decimal("200000.00"),
        cost_mult=1.0,
        n_days=730,
        profile="DYNAMIC_RATCHET_TOTAL",
        seed=20261122,
    )
    acc = sim["decimal_nav_accounting"]
    assert acc["rounding_mode"] == "ROUND_HALF_UP"
    assert acc["starting_nav_usd"] == "200000.00"
    assert acc["conservation_residual_usd"] == "0.00"
    assert acc["exact_conservation_passed"] is True

    start_d = Decimal(acc["starting_nav_usd"])
    end_d = Decimal(acc["ending_nav_usd"])
    sum_pnl_d = Decimal(acc["sum_daily_net_pnl_usd"])
    assert end_d - start_d == sum_pnl_d
    assert end_d > start_d
    assert sim["liquidated"] is False

    # SVI funding-financed OTM put invariant: <= 25% of positive funding surplus, $0.00 borrow
    put_b = sim["svi_put_hedge_budget"]
    assert put_b["enabled"] is True
    assert put_b["principal_borrowed_usd"] == "0.00"
    assert put_b["within_25pct_surplus_cap"] is True
    assert 0.0 < put_b["surplus_utilization_ratio"] <= 0.25 + 1e-9

    # VaR <= CVaR tail monotonicity
    nm = sim["net_metrics"]
    assert nm["var_95"] <= nm["cvar_95"] + 1e-12
    assert nm["var_99"] <= nm["cvar_99"] + 1e-12
    assert nm["var_95"] <= nm["var_99"] + 1e-12
    assert nm["cvar_95"] <= nm["cvar_99"] + 1e-12


# ---------------------------------------------------------------------------
# 6. Master Summary: Cost Monotonicity, Capacity Decay, 7-Crisis Survival, JSON
# ---------------------------------------------------------------------------
@pytest.fixture(scope="module")
def master_summary() -> dict:
    return atso.build_total_system_summary(starting_capital_usd=200_000.0, n_days=730, seed=20261122)


def test_cost_stress_1x_to_3x_monotonicity(master_summary: dict) -> None:
    ladder = master_summary["cost_stress_ladder"]
    rows = ladder["results"]
    assert [r["cost_mult"] for r in rows] == [1.0, 1.5, 2.0, 3.0]

    # Strict monotonic decay of net annualized return, CAGR, net Sharpe, and ending NAV
    for i in range(len(rows) - 1):
        assert rows[i]["annualized_net_return"] > rows[i + 1]["annualized_net_return"]
        assert rows[i]["cagr"] > rows[i + 1]["cagr"]
        assert rows[i]["net_sharpe"] > rows[i + 1]["net_sharpe"]
        assert Decimal(rows[i]["ending_nav_usd"]) > Decimal(rows[i + 1]["ending_nav_usd"])

    # Institutional gate: 2.0x cost stress MUST remain strongly net-positive
    row_2x = next(r for r in rows if r["cost_mult"] == 2.0)
    assert row_2x["passes_positive_return"] is True
    assert row_2x["net_sharpe"] > 1.0
    assert ladder["cost_breakeven_mult"] > 3.0


def test_aum_capacity_decay_100k_to_250m_and_optimal_aum(master_summary: dict) -> None:
    cap = master_summary["aum_capacity_scaling"]
    pts = cap["points"]
    assert pts[0]["aum_usd"] == 100_000.0
    assert pts[-1]["aum_usd"] == 250_000_000.0

    # Strict monotonic increase in impact drag and strict monotonic decay in net Sharpe
    for i in range(len(pts) - 1):
        assert pts[i]["aum_usd"] < pts[i + 1]["aum_usd"]
        assert pts[i]["annual_impact_drag"] < pts[i + 1]["annual_impact_drag"]
        assert pts[i]["annual_net_return"] > pts[i + 1]["annual_net_return"]
        assert pts[i]["net_sharpe"] > pts[i + 1]["net_sharpe"]

    # Closed-form Almgren-Chriss optimal dollar-profit AUM identity: A_opt == (4/9) * A_zero
    opt_aum = cap["optimal_aum_for_max_profit_usd"]
    zero_aum = cap["zero_alpha_aum_usd"]
    assert opt_aum > 1_000_000.0
    assert math.isclose(opt_aum, (4.0 / 9.0) * zero_aum, rel_tol=1e-4)
    assert cap["breakeven_aum_usd_sr1"] > 1_000_000.0
    assert Decimal(cap["max_annual_dollar_profit_usd"]) > Decimal("1000000.00")


def test_seven_crisis_survival_and_svi_convexity(master_summary: dict) -> None:
    suite = master_summary["seven_crisis_stress_suite"]
    assert set(suite.keys()) == set(atso.VOL_PROFILE_IDS)

    dyn = suite["DYNAMIC_RATCHET_TOTAL"]
    assert dyn["scenario_count"] == 7
    assert [s["scenario_id"] for s in dyn["scenarios"]] == list(atso.CANONICAL_CRISIS_IDS)
    assert dyn["survived_count"] == 7
    assert dyn["all_crises_survived"] is True
    assert dyn["all_within_25pct_dd"] is True
    assert dyn["worst_crisis_drawdown"] < 0.25

    # Dynamic ratchet dramatically reduces worst-case crisis drawdown vs static 50V Half-Kelly
    max_p = suite["MAX_PROP_50V"]
    assert dyn["worst_crisis_drawdown"] < max_p["worst_crisis_drawdown"]

    # Every crisis scenario shows positive convex crisis offset from SVI + Oracle Backstop + Keeper
    for sc in dyn["scenarios"]:
        assert sc["convex_crisis_offset_pct"] > 0.0
        assert sc["survived_no_liquidation"] is True

    # SVI OTM put crash convexity audit covers -10%..-50% shocks with $0 borrow
    svi = master_summary["svi_tail_hedge_audit"]
    assert svi["principal_borrowed_usd"] == "0.00"
    assert [r["spot_shock_pct"] for r in svi["convex_shock_payoffs"]] == [-0.1, -0.2, -0.3, -0.4, -0.5]
    payoffs = [Decimal(r["gross_convex_payoff_usd"]) for r in svi["convex_shock_payoffs"]]
    assert payoffs[-1] > payoffs[1] >= payoffs[0]


def test_daily_compounding_gap_analysis_honesty_and_validation_gates(master_summary: dict) -> None:
    gap = master_summary["daily_compounding_gap_analysis"]
    assert gap["starting_capital_usd"] == "200000.00"
    assert gap["founder_benchmark"]["target_daily_geo_pct"] == 1.0
    assert gap["founder_benchmark"]["target_annual_cagr_pct"] > 3600.0

    # NEVER fabricates 1%/day every day
    assert gap["kelly_variance_drag_bounds"]["can_honestly_claim_1pct_every_day"] is False
    assert gap["flagship_achieved_dynamic_ratchet"]["avg_daily_geo_pct"] < 1.0
    assert gap["flagship_achieved_dynamic_ratchet"]["daily_gap_bp"] > 0.0
    assert gap["kelly_variance_drag_bounds"]["required_sharpe_for_1pct_day_at_50pct_vol"] > 7.0
    assert "Kelly" in gap["mathematical_explanation"]
    assert "Almgren-Chriss" in gap["mathematical_explanation"]

    # All 5 profiles present with exact Decimal conservation
    table = master_summary["profile_benchmark_table"]
    assert [row["profile"] for row in table] == list(atso.VOL_PROFILE_IDS)
    for row in table:
        assert row["exact_nav_conservation"] is True
        assert row["starting_nav_usd"] == "200000.00"
        assert Decimal(row["yr2_nav_usd"]) > Decimal("200000.00")

    # Statistical validation suite (Purged Walk-Forward, DSR N=320, CSCV PBO, Lookahead)
    val = master_summary["statistical_validation"]
    pwf = val["purged_walk_forward_oos"]
    assert pwf["purge_bars"] == 5
    assert pwf["embargo_bars"] == 5
    assert pwf["n_splits"] == 4
    assert pwf["oos_net_metrics"]["sharpe"] > 1.0
    assert 0.0 <= val["flagship_dsr_320_trials"] <= 1.0
    assert val["cscv_pbo"]["n_cscv_splits"] == 70
    assert 0.0 <= val["cscv_pbo"]["pbo"] <= 1.0
    assert val["lookahead_shuffling_proof"]["passed"] is True


def test_strict_rfc8259_json_and_deterministic_replay(master_summary: dict) -> None:
    raw_json = json.dumps(master_summary, allow_nan=False, sort_keys=True)
    assert "NaN" not in raw_json
    assert "Infinity" not in raw_json
    assert re.search(r"-0\.0(?:[^0-9]|$)", raw_json) is None
    assert len(master_summary["summary_sha256"]) == 64

    # Deterministic bit-for-bit replay
    replay = atso.build_total_system_summary(starting_capital_usd=200_000.0, n_days=730, seed=20261122)
    assert replay["summary_sha256"] == master_summary["summary_sha256"]
    assert master_summary["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert master_summary["live_order_capable"] is False
    assert master_summary["candidate_status"] == "UNREGISTERED_RESEARCH_CANDIDATE"
    assert master_summary["fee_schedule_verified"] is False
    assert master_summary["is_live_data"] is False
    assert master_summary["live_claims"] is False


# ---------------------------------------------------------------------------
# 7. Standalone Regression Tests for ALL 15 Adversarial Audit Findings
# ---------------------------------------------------------------------------
def _clone_panel(panel: dict) -> dict:
    cloned = {
        "n_days": panel["n_days"],
        "seed": panel["seed"],
        "live_haircut_enabled": panel["live_haircut_enabled"],
        "pillar_gross_returns": {pid: list(panel["pillar_gross_returns"][pid]) for pid in atso.PILLAR_IDS},
        "pillar_returns": {pid: list(panel["pillar_returns"][pid]) for pid in atso.PILLAR_IDS},
        "pillar_vols": {pid: list(panel["pillar_vols"][pid]) for pid in atso.PILLAR_IDS},
        "context_bars": list(panel["context_bars"]),
    }
    if "settled_funding_cashflows" in panel:
        cf = panel["settled_funding_cashflows"]
        if isinstance(cf, dict):
            cloned["settled_funding_cashflows"] = {pid: list(seq) for pid, seq in cf.items()}
        elif isinstance(cf, (list, tuple)):
            cloned["settled_funding_cashflows"] = list(cf)
        else:
            cloned["settled_funding_cashflows"] = cf
    return cloned


def test_finding01_clock_stamping_and_violations_excluded_from_nav_and_bandit() -> None:
    """Finding #1 (HIGH): completed daily bars stamped at close + latency; clock violations excluded."""
    panel = atso.generate_total_system_panel(n_days=40, seed=2026)

    # Verify synthetic completed daily bars carry bar_close = open + 86_400_000 and arrival >= close
    for t, bar in enumerate(panel["context_bars"]):
        assert bar.bar_open_ts_ms == bar.event_ts_ms
        assert bar.bar_close_ts_ms == bar.bar_open_ts_ms + atso.DAY_MS
        assert bar.arrival_ts_ms == bar.bar_close_ts_ms + 400
        assert bar.decision_ts_ms is not None and bar.decision_ts_ms >= bar.arrival_ts_ms
        assert (bar.decision_ts_ms - bar.bar_close_ts_ms) <= atso.MAX_DATA_AGE_MS
        if t > 0:
            assert bar.bar_open_ts_ms > panel["context_bars"][t - 1].bar_open_ts_ms

    base_sim = atso.simulate_total_apex_system(
        starting_capital_usd=200_000.0,
        profile="DYNAMIC_RATCHET_TOTAL",
        custom_panel=panel,
    )
    bad_idx = 25
    orig_bar = panel["context_bars"][bad_idx]
    prev_bar = panel["context_bars"][bad_idx - 1]

    # All 6 clock violation modes with huge poison returns (+0.99) that must NOT enter NAV or bandit
    bad_bar_variants = [
        ("arrival_before_close", replace(orig_bar, arrival_ts_ms=orig_bar.bar_open_ts_ms + 400)),
        ("unarrived_after_decision", replace(orig_bar, arrival_ts_ms=orig_bar.decision_ts_ms + 5_000)),
        ("missing_decision_clock", replace(orig_bar, decision_ts_ms=None)),
        ("duplicate_bar_open", replace(orig_bar, event_ts_ms=prev_bar.event_ts_ms, bar_open_ts_ms=prev_bar.bar_open_ts_ms)),
        ("backdated_bar_open", replace(orig_bar, event_ts_ms=prev_bar.event_ts_ms - atso.DAY_MS, bar_open_ts_ms=prev_bar.bar_open_ts_ms - atso.DAY_MS)),
        ("stale_gt_48h", replace(orig_bar, decision_ts_ms=orig_bar.bar_close_ts_ms + atso.MAX_DATA_AGE_MS + 1)),
    ]

    for label, bad_bar in bad_bar_variants:
        p_mut = _clone_panel(panel)
        p_mut["context_bars"][bad_idx] = bad_bar
        for pid in atso.PILLAR_IDS:
            p_mut["pillar_returns"][pid][bad_idx] = 0.99
        sim_mut = atso.simulate_total_apex_system(
            starting_capital_usd=200_000.0,
            profile="DYNAMIC_RATCHET_TOTAL",
            custom_panel=p_mut,
        )
        # Prefix 0..24 bit-for-bit identical
        assert sim_mut["nav_history_usd"][:bad_idx] == base_sim["nav_history_usd"][:bad_idx], label
        assert sim_mut["bandit_tilts_history"][:bad_idx] == base_sim["bandit_tilts_history"][:bad_idx], label
        # Violated bar 25 excluded from NAV settlement AND allocator/bandit history
        assert sim_mut["regime_history"][bad_idx] == atso.REGIME_FAIL_CLOSED_HALT, label
        assert sim_mut["gross_returns"][bad_idx] == 0.0, label
        assert sim_mut["net_returns"][bad_idx] == 0.0, label
        assert sim_mut["gross_history"][bad_idx] == 0.0, label
        assert sim_mut["nav_history_usd"][bad_idx] == sim_mut["nav_history_usd"][bad_idx - 1], label
        assert sim_mut["bandit_tilts_history"][bad_idx] == sim_mut["bandit_tilts_history"][bad_idx - 1], label
        assert bad_idx in sim_mut["excluded_bar_indices"], label

    # Prove allocator history truly excluded bar 25: bar 26 bandit tilts match a panel without bar 25
    p_without = {
        "n_days": panel["n_days"] - 1,
        "seed": panel["seed"],
        "live_haircut_enabled": True,
        "pillar_returns": {pid: panel["pillar_returns"][pid][:bad_idx] + panel["pillar_returns"][pid][bad_idx + 1 :] for pid in atso.PILLAR_IDS},
        "pillar_vols": {pid: panel["pillar_vols"][pid][:bad_idx] + panel["pillar_vols"][pid][bad_idx + 1 :] for pid in atso.PILLAR_IDS},
        "settled_funding_cashflows": {
            pid: panel["settled_funding_cashflows"][pid][:bad_idx] + panel["settled_funding_cashflows"][pid][bad_idx + 1 :]
            for pid in atso.PILLAR_IDS
        },
        "context_bars": panel["context_bars"][:bad_idx] + panel["context_bars"][bad_idx + 1 :],
    }
    sim_without = atso.simulate_total_apex_system(
        starting_capital_usd=200_000.0,
        profile="DYNAMIC_RATCHET_TOTAL",
        custom_panel=p_without,
    )
    p_unarrived = _clone_panel(panel)
    p_unarrived["context_bars"][bad_idx] = replace(orig_bar, arrival_ts_ms=orig_bar.decision_ts_ms + 1_000)
    for pid in atso.PILLAR_IDS:
        p_unarrived["pillar_returns"][pid][bad_idx] = 0.99
    sim_unarrived = atso.simulate_total_apex_system(
        starting_capital_usd=200_000.0,
        profile="DYNAMIC_RATCHET_TOTAL",
        custom_panel=p_unarrived,
    )
    assert sim_unarrived["bandit_tilts_history"][bad_idx + 1] == sim_without["bandit_tilts_history"][bad_idx]

    # Direct allocator clock enforcement
    bad_alloc = atso.allocate_total_system_causal(
        panel["pillar_returns"],
        panel["pillar_vols"],
        atso.REGIME_CALM_CARRY,
        0.2,
        0.2,
        0.01,
        bar_open_ts_ms=orig_bar.bar_open_ts_ms,
        bar_close_ts_ms=orig_bar.bar_close_ts_ms,
        arrival_ts_ms=orig_bar.bar_close_ts_ms + 2_000,
        decision_ts_ms=orig_bar.bar_close_ts_ms + 1_000,
        require_clock=True,
    )
    assert bad_alloc["fail_closed_triggered"] is True
    assert bad_alloc["gross_leverage"] == 0.0


def test_finding02_replay_per_bar_telemetry_validation_fail_closed() -> None:
    """Finding #2 (HIGH): bool/None/NaN/Inf returns, vols, or Hawkes fail closed per-bar with zero P&L."""
    panel = atso.generate_total_system_panel(n_days=35, seed=303)
    base_sim = atso.simulate_total_apex_system(
        starting_capital_usd=200_000.0,
        profile="DYNAMIC_RATCHET_TOTAL",
        custom_panel=panel,
    )
    bad_t = 22

    def _make_corrupt(mode: str) -> dict:
        p = _clone_panel(panel)
        if mode == "bool_return":
            p["pillar_returns"]["hl_core_perp_carry_trend"][bad_t] = True  # type: ignore[assignment]
        elif mode == "none_return":
            p["pillar_returns"]["hl_core_perp_carry_trend"][bad_t] = None  # type: ignore[assignment]
        elif mode == "nan_return":
            p["pillar_returns"]["hl_core_perp_carry_trend"][bad_t] = float("nan")
        elif mode == "inf_vol":
            p["pillar_vols"]["hl_core_perp_carry_trend"][bad_t] = float("inf")
        elif mode == "nan_hawkes":
            p["context_bars"][bad_t] = replace(p["context_bars"][bad_t], hawkes_score=float("nan"))
        return p

    for mode in ("bool_return", "none_return", "nan_return", "inf_vol", "nan_hawkes"):
        sim = atso.simulate_total_apex_system(
            starting_capital_usd=200_000.0,
            profile="DYNAMIC_RATCHET_TOTAL",
            custom_panel=_make_corrupt(mode),
        )
        # Prefix 0..21 preserved cleanly and bit-for-bit identically without crashing
        assert sim["nav_history_usd"][:bad_t] == base_sim["nav_history_usd"][:bad_t], mode
        assert sim["net_returns"][:bad_t] == base_sim["net_returns"][:bad_t], mode
        assert sim["weight_history"][:bad_t] == base_sim["weight_history"][:bad_t], mode
        # Bad bar 22 fails closed with ZERO P&L booked, unchanged NAV, and unchanged bandit state
        assert sim["regime_history"][bad_t] == atso.REGIME_FAIL_CLOSED_HALT, mode
        assert sim["gross_returns"][bad_t] == 0.0, mode
        assert sim["net_returns"][bad_t] == 0.0, mode
        assert sim["nav_history_usd"][bad_t] == sim["nav_history_usd"][bad_t - 1], mode
        assert sim["gross_history"][bad_t] == 0.0, mode
        assert all(w == 0.0 for w in sim["levered_weight_history"][bad_t].values()), mode
        assert sim["bandit_tilts_history"][bad_t] == sim["bandit_tilts_history"][bad_t - 1], mode
        assert bad_t in sim["excluded_bar_indices"], mode


def test_finding03_standalone_undiscounted_margin_and_financing_caps() -> None:
    """Finding #3 (HIGH): zero unverified cross-venue margin or Layer 1/2 financing discounts."""
    panel = atso.generate_total_system_panel(n_days=90, seed=404)

    for profile_id in ("MAX_PROP_50V", "PROP_35V", "DYNAMIC_RATCHET_TOTAL"):
        sim = atso.simulate_total_apex_system(
            starting_capital_usd=200_000.0,
            profile=profile_id,
            custom_panel=panel,
            max_margin_util=0.80,
        )
        assert sim["portfolio_telemetry"]["margin_estimation_label"] == "aggregate_standalone_undiscounted_estimate"
        assert sim["portfolio_telemetry"]["max_standalone_margin_util"] <= 0.80 + 1e-6

        # Independently verify EVERY emitted bar obeys undiscounted standalone margin <= 80% (< 100% NAV)
        for lev in sim["levered_weight_history"]:
            standalone_util = sum(abs(lev[pid]) * atso.PILLAR_BY_ID[pid].margin_req_rate for pid in atso.PILLAR_IDS)
            assert standalone_util <= 0.80 + 1e-6, f"{profile_id} exceeded standalone margin cap: {standalone_util}"
            assert standalone_util < 1.0

    # Verify allocator refuses unverified cross-venue proofs and applies zero unverified discount
    alloc_default = atso.allocate_total_system_causal(
        panel["pillar_returns"],
        panel["pillar_vols"],
        atso.REGIME_CALM_CARRY,
        0.15,
        0.15,
        0.0,
        profile="MAX_PROP_50V",
        max_margin_util=0.80,
    )
    assert alloc_default["unverified_margin_discount_applied"] is False
    assert alloc_default["margin_efficiency_gain"] == 0.0
    assert alloc_default["portfolio_margin_util"] == alloc_default["standalone_margin_util"]
    assert alloc_default["standalone_margin_util"] <= 0.80 + 1e-6

    fake_cross_venue_proof = {
        "cross_venue_funding_basis": {
            "verified": True,
            "venue": "hyperliquid",  # Wrong venue (primary_venue is cex_multi) -> MUST be ignored!
            "proof_id": "cross-venue-attempt",
            "matched_offset_fraction": 0.50,
        },
        "intafaced_house_mm": {
            "verified": False,       # Unverified -> MUST be ignored!
            "venue": "intafaced",
            "proof_id": "unverified",
            "matched_offset_fraction": 0.50,
        },
    }
    alloc_fake = atso.allocate_total_system_causal(
        panel["pillar_returns"],
        panel["pillar_vols"],
        atso.REGIME_CALM_CARRY,
        0.15,
        0.15,
        0.0,
        profile="MAX_PROP_50V",
        max_margin_util=0.80,
        verified_venue_margin_offsets=fake_cross_venue_proof,
    )
    assert alloc_fake["margin_efficiency_gain"] == 0.0
    assert alloc_fake["standalone_margin_util"] <= 0.80 + 1e-6

    # Verify financing cost charges full undiscounted excess leverage above 1.0x (no 0.50 * layer12 discount)
    sim_prop = atso.simulate_total_apex_system(
        starting_capital_usd=200_000.0,
        profile="PROP_35V",
        custom_panel=panel,
    )
    prof = atso.VOL_PROFILES["PROP_35V"]
    expected_fin = Decimal("0.00")
    nav_list = [Decimal("200000.00")] + [Decimal(x) for x in sim_prop["nav_history_usd"]]
    for t in range(1, len(panel["context_bars"])):
        prev_gross = sum(abs(v) for v in sim_prop["levered_weight_history"][t - 1].values())
        fin_ret = max(0.0, prev_gross - 1.0) * (prof.financing_spread_ann / atso.DAYS_PER_YEAR)
        expected_fin += atso._to_decimal_cents(nav_list[t] * atso._to_decimal_exact(fin_ret))
    assert Decimal(sim_prop["decimal_nav_accounting"]["total_financing_cost_usd"]) == expected_fin


def test_finding04_same_bar_drawdown_hard_stop_and_liquidation_flatten() -> None:
    """Finding #4 (HIGH): NAV/peak/DD marked BEFORE sizing; hard-stop & $0 liquidation flatten same bar."""
    # Part A: Breach DYNAMIC_RATCHET_TOTAL 25% hard stop via -7% shock bar -> 0.0x target on THAT exact bar
    panel_dd = atso.generate_total_system_panel(n_days=30, seed=505)
    for t in range(30):
        panel_dd["context_bars"][t] = replace(
            panel_dd["context_bars"][t],
            regime_label=atso.REGIME_CALM_CARRY,
            hawkes_score=0.15,
            vpin_score=0.15,
            btc_ret=0.0,
            crisis_shock_intensity=0.0,
        )
    # Build up ~15% drawdown across bars 10..13 (still < 25% hard stop)
    for t in range(10, 14):
        for pid in atso.PILLAR_IDS:
            panel_dd["pillar_returns"][pid][t] = -0.012
    # Bar 14 takes a -7% shock breaching the 25% hard stop cleanly without hitting $0 NAV
    shock_t = 14
    for pid in atso.PILLAR_IDS:
        panel_dd["pillar_returns"][pid][shock_t] = -0.07

    sim_dd = atso.simulate_total_apex_system(
        starting_capital_usd=200_000.0,
        profile="DYNAMIC_RATCHET_TOTAL",
        custom_panel=panel_dd,
    )
    peak = Decimal("200000.00")
    first_breach_t = None
    for t, nav_s in enumerate(sim_dd["nav_history_usd"]):
        nav = Decimal(nav_s)
        if nav > peak:
            peak = nav
        dd = float((peak - nav) / peak) if peak > 0 else 1.0
        if dd >= atso.VOL_PROFILES["DYNAMIC_RATCHET_TOTAL"].dd_hard_stop:
            first_breach_t = t
            break
    assert first_breach_t == shock_t
    assert Decimal(sim_dd["nav_history_usd"][shock_t]) > Decimal("0.00")
    # Prior bar was active (> 0x gross); on THAT EXACT shock bar close target gross MUST be 0.0x!
    assert sim_dd["gross_history"][shock_t - 1] > 0.5
    assert sim_dd["gross_history"][shock_t] == 0.0
    assert all(w == 0.0 for w in sim_dd["levered_weight_history"][shock_t].values())
    # Next bar must have zero exposure and zero holding return / turnover
    assert sim_dd["gross_returns"][shock_t + 1] == 0.0
    assert sim_dd["turnover_history"][shock_t + 1] == 0.0

    # Part B: Severe -40% across-the-board shock wipes NAV to $0.00 -> immediate 0.0x target on shock bar
    panel_liq = atso.generate_total_system_panel(n_days=30, seed=506)
    for t in range(30):
        panel_liq["context_bars"][t] = replace(
            panel_liq["context_bars"][t],
            regime_label=atso.REGIME_CALM_CARRY,
            hawkes_score=0.15,
            vpin_score=0.15,
            btc_ret=0.0,
            crisis_shock_intensity=0.0,
        )
    liq_t = 12
    for pid in atso.PILLAR_IDS:
        panel_liq["pillar_returns"][pid][liq_t] = -0.40
    sim_liq = atso.simulate_total_apex_system(
        starting_capital_usd=200_000.0,
        profile="DYNAMIC_RATCHET_TOTAL",
        custom_panel=panel_liq,
    )
    assert sim_liq["liquidated"] is True
    assert sim_liq["nav_history_usd"][liq_t] == "0.00"
    assert sim_liq["gross_history"][liq_t] == 0.0
    assert all(w == 0.0 for w in sim_liq["levered_weight_history"][liq_t].values())
    assert Decimal(sim_liq["decimal_nav_accounting"]["liquidation_clip_adjustment_usd"]) > Decimal("0.00")
    assert sim_liq["decimal_nav_accounting"]["exact_attribution_reconciled"] is True


def test_finding05_svi_put_strictly_prior_funded_zero_premium_zero_payoff() -> None:
    """Finding #5 (HIGH): zero funded premium -> $0.00 put payoff; crash payoffs use only prior contracts."""
    # Part A: funding_rate = 1e-12 with BTC -50% crash -> $0.00 funding, $0.00 spend, $0.00 payoff
    panel_tiny = atso.generate_total_system_panel(n_days=30, seed=606)
    panel_tiny["context_bars"] = [
        replace(
            b,
            funding_surplus_rate=1e-12,
            btc_ret=(-0.50 if t == 15 else 0.0),
            crisis_shock_intensity=(1.0 if t == 15 else 0.0),
        )
        for t, b in enumerate(panel_tiny["context_bars"])
    ]
    sim_tiny = atso.simulate_total_apex_system(
        starting_capital_usd=200_000.0,
        profile="DYNAMIC_RATCHET_TOTAL",
        custom_panel=panel_tiny,
    )
    pb_tiny = sim_tiny["svi_put_hedge_budget"]
    assert pb_tiny["total_positive_funding_surplus_usd"] == "0.00"
    assert pb_tiny["total_put_spend_usd"] == "0.00"
    assert pb_tiny["total_purchased_put_notional_usd"] == "0.00"
    assert pb_tiny["total_put_payoff_usd"] == "0.00"

    # Part B: Zero/negative funding before bar 15, huge positive funding ON bar 15 with same-bar -50% crash
    panel_same_bar = atso.generate_total_system_panel(n_days=30, seed=607)
    panel_same_bar["context_bars"] = [
        replace(
            b,
            funding_surplus_rate=(0.01 if t == 15 else -0.0005),
            btc_ret=(-0.50 if t == 15 else 0.0),
            crisis_shock_intensity=(1.0 if t == 15 else 0.0),
        )
        for t, b in enumerate(panel_same_bar["context_bars"])
    ]
    sim_same = atso.simulate_total_apex_system(
        starting_capital_usd=200_000.0,
        profile="DYNAMIC_RATCHET_TOTAL",
        custom_panel=panel_same_bar,
    )
    # No contract was held BEFORE bar 15, so bar 15 crash MUST yield $0.00 payoff
    assert sim_same["svi_put_hedge_budget"]["total_put_payoff_usd"] == "0.00"

    # Part C: Prior settled positive funding buys explicit contract -> subsequent -50% crash pays out once
    panel_funded = atso.generate_total_system_panel(n_days=30, seed=608)
    panel_funded["context_bars"] = [
        replace(
            b,
            funding_surplus_rate=(0.001 if 1 <= t <= 14 else 0.0),
            btc_ret=(-0.50 if t == 15 else 0.0),
            crisis_shock_intensity=(1.0 if t == 15 else 0.0),
        )
        for t, b in enumerate(panel_funded["context_bars"])
    ]
    sim_funded = atso.simulate_total_apex_system(
        starting_capital_usd=200_000.0,
        profile="DYNAMIC_RATCHET_TOTAL",
        custom_panel=panel_funded,
    )
    pb_f = sim_funded["svi_put_hedge_budget"]
    assert Decimal(pb_f["total_put_spend_usd"]) > Decimal("0.00")
    assert Decimal(pb_f["total_purchased_put_notional_usd"]) > Decimal("0.00")
    assert Decimal(pb_f["total_put_payoff_usd"]) > Decimal("0.00")
    assert pb_f["principal_borrowed_usd"] == "0.00"
    assert pb_f["within_25pct_surplus_cap"] is True
    # Exercised contracts were retired on bar 15 -> ending active notional is $0.00
    assert pb_f["ending_active_put_notional_usd"] == "0.00"


def test_finding06_crisis_stress_day1_unthrottled_and_no_unfunded_put_bonus() -> None:
    """Finding #6 (HIGH): 4.0x HL core enters Black Thursday unthrottled (~62.9% Day-1 DD), no unfunded puts."""
    book_4x_hl = {pid: (4.0 if pid == "hl_core_perp_carry_trend" else 0.0) for pid in atso.PILLAR_IDS}
    suite = atso.run_seven_crisis_stress_suite({"DYNAMIC_RATCHET_TOTAL": book_4x_hl})
    dyn = suite["DYNAMIC_RATCHET_TOTAL"]
    assert dyn["scenario_methodology"] == "modeled_crisis_stress_scenarios"
    assert dyn["is_historical_tick_replay"] is False

    bt = next(s for s in dyn["scenarios"] if s["scenario_id"] == "black_thursday_2020")
    assert bt["day1_pre_shock_throttle"] == 1.0
    assert bt["day1_funded_put_payoff_pct"] == 0.0
    assert bt["day1_drawdown_pct"] >= 0.628
    assert bt["stress_drawdown_pct"] >= 0.628
    assert bt["survived_no_liquidation"] is False

    # Verify a smaller surviving book pays positive Stage-2 crisis exit slippage when de-risking
    book_1x_hl = {pid: (1.0 if pid == "hl_core_perp_carry_trend" else 0.0) for pid in atso.PILLAR_IDS}
    suite_1x = atso.run_seven_crisis_stress_suite({"DYNAMIC_RATCHET_TOTAL": book_1x_hl})
    bt_1x = next(s for s in suite_1x["DYNAMIC_RATCHET_TOTAL"]["scenarios"] if s["scenario_id"] == "black_thursday_2020")
    assert bt_1x["stage2_exit_slippage_pct"] > 0.0
    assert bt_1x["post_trigger_throttle"] < 1.0


def test_finding07_purged_walk_forward_isolates_purge_bars_bit_for_bit() -> None:
    """Finding #7 (HIGH): mutating purge bars 60..64 leaves fold-1 OOS Sharpe bit-for-bit identical."""
    panel = atso.generate_total_system_panel(n_days=180, seed=707)
    base_wf = atso.run_purged_walk_forward_oos(
        panel,
        starting_capital_usd=200_000.0,
        profile="DYNAMIC_RATCHET_TOTAL",
        n_splits=3,
        purge_bars=5,
        embargo_bars=5,
        min_train_bars=60,
    )
    assert base_wf["purge_state_isolated"] is True
    fold1_base = base_wf["folds"][0]
    assert fold1_base["train_range"] == [0, 59]
    assert fold1_base["purge_range"] == [60, 64]
    assert fold1_base["test_range"][0] == 65

    # Violently mutate purge bars 60..64 (including NaN!) AND fold-1 embargo bars
    mut_panel = _clone_panel(panel)
    for t in range(60, 65):
        for pid in atso.PILLAR_IDS:
            mut_panel["pillar_returns"][pid][t] = float("nan") if t == 62 else -0.85
            mut_panel["pillar_vols"][pid][t] = 0.99
        mut_panel["context_bars"][t] = replace(
            mut_panel["context_bars"][t],
            regime_label=atso.REGIME_CRISIS_CONTAGION,
            btc_ret=-0.60,
            hawkes_score=1.0,
            vpin_score=1.0,
        )
    emb_lo, emb_hi = fold1_base["embargo_range"]
    for t in range(emb_lo, emb_hi + 1):
        for pid in atso.PILLAR_IDS:
            mut_panel["pillar_returns"][pid][t] = 0.75

    mut_wf = atso.run_purged_walk_forward_oos(
        mut_panel,
        starting_capital_usd=200_000.0,
        profile="DYNAMIC_RATCHET_TOTAL",
        n_splits=3,
        purge_bars=5,
        embargo_bars=5,
        min_train_bars=60,
    )
    fold1_mut = mut_wf["folds"][0]
    assert fold1_mut["oos_net_sharpe"] == fold1_base["oos_net_sharpe"]
    assert fold1_mut["oos_cagr"] == fold1_base["oos_cagr"]
    assert fold1_mut["oos_max_drawdown"] == fold1_base["oos_max_drawdown"]


def test_finding08_capacity_per_period_turnover_and_no_baseline_addback() -> None:
    """Finding #8 (HIGH): per-period traded turnover distinguishes [0,2] vs [1,1]; 0.0 return yields <= $0 profit."""
    def _mock_sim(weight_seq: list[float], ann_ret: float = 0.25) -> dict:
        hist = [
            {pid: (w if pid == "hl_core_perp_carry_trend" else 0.0) for pid in atso.PILLAR_IDS}
            for w in weight_seq
        ]
        return {
            "net_metrics": {"annualized_return": ann_ret, "annualized_vol": 0.15},
            "decimal_nav_accounting": {"starting_nav_usd": "200000.00"},
            "portfolio_telemetry": {
                "latest_levered_weights": hist[-1],
                "avg_gross_leverage": sum(weight_seq) / len(weight_seq),
            },
            "levered_weight_history": hist,
        }

    cap_const = atso.compute_total_system_capacity_curve(_mock_sim([1.0, 1.0, 1.0, 1.0], ann_ret=0.25))
    cap_alt = atso.compute_total_system_capacity_curve(_mock_sim([0.0, 2.0, 0.0, 2.0], ann_ret=0.25))
    assert cap_alt["per_period_nonlinear_aggregation"] is True
    assert cap_alt["baseline_impact_added_back"] is False
    for pt_c, pt_a in zip(cap_const["points"], cap_alt["points"]):
        assert pt_a["annual_impact_drag"] > pt_c["annual_impact_drag"]

    # Zero input return MUST NOT manufacture positive profit via unbooked baseline add-back
    cap_zero = atso.compute_total_system_capacity_curve(_mock_sim([1.0, 1.0, 1.0, 1.0], ann_ret=0.0))
    assert cap_zero["zero_impact_annual_return"] == 0.0
    assert cap_zero["optimal_aum_for_max_profit_usd"] == 0.0
    assert Decimal(cap_zero["max_annual_dollar_profit_usd"]) <= Decimal("0.00")
    for pt in cap_zero["points"]:
        assert pt["annual_net_return"] <= 0.0
        assert Decimal(pt["annual_net_dollar_profit_usd"]) <= Decimal("0.00")


def test_finding09_decimal_pnl_attribution_exact_zero_reconciliation(master_summary: dict) -> None:
    """Finding #9 (MEDIUM): gross - cost - financing - premium + payoff + liq_clip == net to exact $0.00."""
    acc = master_summary["flagship_decimal_accounting"]
    assert acc["attribution_residual_usd"] == "0.00"
    assert acc["exact_attribution_reconciled"] is True
    reconstructed = (
        Decimal(acc["total_gross_pnl_usd"])
        - Decimal(acc["total_exec_cost_usd"])
        - Decimal(acc["total_financing_cost_usd"])
        - Decimal(acc["total_put_spend_usd"])
        + Decimal(acc["total_put_payoff_usd"])
        + Decimal(acc["liquidation_clip_adjustment_usd"])
    )
    assert reconstructed == Decimal(acc["sum_daily_net_pnl_usd"])
    assert reconstructed == Decimal(acc["ending_nav_usd"]) - Decimal(acc["starting_nav_usd"])
    assert acc["total_put_spend_usd"] == master_summary["flagship_svi_put_budget"]["total_put_spend_usd"]
    assert acc["total_put_payoff_usd"] == master_summary["flagship_svi_put_budget"]["total_put_payoff_usd"]


def test_finding10_constitutional_caps_rejected_and_infeasible_polytope_fails_closed() -> None:
    """Finding #10 (MEDIUM): reject >20%/>35%/>90% overrides; fail closed on infeasible 5% pillar cap."""
    panel = atso.generate_total_system_panel(n_days=60, seed=1010)

    with pytest.raises(ValueError, match="single_pillar_cap"):
        atso.allocate_total_system_causal(
            panel["pillar_returns"], panel["pillar_vols"], atso.REGIME_CALM_CARRY, 0.2, 0.2, 0.0,
            single_pillar_cap=0.45,
        )
    with pytest.raises(ValueError, match="single_venue_cap"):
        atso.allocate_total_system_causal(
            panel["pillar_returns"], panel["pillar_vols"], atso.REGIME_CALM_CARRY, 0.2, 0.2, 0.0,
            single_venue_cap=0.50,
        )
    with pytest.raises(ValueError, match="max_margin_util"):
        atso.allocate_total_system_causal(
            panel["pillar_returns"], panel["pillar_vols"], atso.REGIME_CALM_CARRY, 0.2, 0.2, 0.0,
            max_margin_util=0.98,
        )

    # 5% cap across 12 pillars -> max sum 0.60 < 1.0 -> MUST fail closed to 0.0x gross!
    infeasible = atso.allocate_total_system_causal(
        panel["pillar_returns"], panel["pillar_vols"], atso.REGIME_CALM_CARRY, 0.2, 0.2, 0.0,
        single_pillar_cap=0.05,
    )
    assert infeasible["fail_closed_triggered"] is True
    assert infeasible["gross_leverage"] == 0.0
    assert all(w == 0.0 for w in infeasible["normalized_weights"].values())
    assert all(w == 0.0 for w in infeasible["levered_weights"].values())

    # Valid call reconciles unit sum, caps, and gross leverage cleanly
    valid = atso.allocate_total_system_causal(
        panel["pillar_returns"], panel["pillar_vols"], atso.REGIME_CALM_CARRY, 0.2, 0.2, 0.0,
    )
    assert valid["fail_closed_triggered"] is False
    assert abs(sum(valid["normalized_weights"].values()) - 1.0) <= 1e-5
    assert abs(sum(valid["levered_weights"].values()) - valid["gross_leverage"]) <= 1e-5


def test_finding11_drifted_turnover_exceeds_naive_and_explicit_hl_spread() -> None:
    """Finding #11 (MEDIUM): explicit half_spread+fee+slippage (HL core >=1.5bp half-spread) & drift turnover."""
    for sp in atso.PILLAR_CATALOG:
        assert sp.half_spread_bp > 0.0
        assert sp.fee_bp >= 0.0
        assert sp.slippage_bp >= 0.0
        assert math.isclose(sp.roundtrip_cost_bp, 2.0 * (sp.half_spread_bp + sp.fee_bp + sp.slippage_bp), abs_tol=1e-9)

    hl = atso.PILLAR_BY_ID["hl_core_perp_carry_trend"]
    assert hl.fee_bp == 4.5
    assert hl.slippage_bp == 2.0
    assert hl.half_spread_bp >= 1.5
    assert hl.oneway_cost_bp >= 8.0

    # Create divergent cross-pillar returns in constant calm regime so intrabar weight drift > naive target diff
    panel = atso.generate_total_system_panel(n_days=40, seed=1111)
    for t in range(len(panel["context_bars"])):
        panel["context_bars"][t] = replace(
            panel["context_bars"][t],
            regime_label=atso.REGIME_CALM_CARRY,
            hawkes_score=0.10,
            vpin_score=0.10,
        )
        for i, pid in enumerate(atso.PILLAR_IDS):
            panel["pillar_returns"][pid][t] = 0.05 if (i % 2 == 0) else -0.04
            panel["pillar_vols"][pid][t] = 0.015

    sim = atso.simulate_total_apex_system(
        starting_capital_usd=200_000.0,
        profile="LP_10V",
        custom_panel=panel,
    )
    assert sim["execution_cost_model"]["turnover_basis"] == "marked_drifted_weights_abs_diff"
    assert sim["portfolio_telemetry"]["avg_daily_turnover"] > sim["portfolio_telemetry"]["avg_daily_naive_target_diff_turnover"]


def test_finding12_cost_breakeven_verified_zero_crossing_on_replay(master_summary: dict) -> None:
    """Finding #12 (MEDIUM): simulator-bracketed cost_breakeven_mult crosses 0% return on replay."""
    ver = master_summary["cost_stress_ladder"]["cost_breakeven_verification"]
    assert ver["method"] == "actual_simulator_bracket_bisection"
    assert ver["bracket_verified"] is True
    assert ver["bracket_low_ann_return"] > 0.0
    assert ver["bracket_high_ann_return"] <= 0.0

    # Fast standalone replay crossing verification on a 180-day panel
    panel = atso.generate_total_system_panel(n_days=180, seed=1212)
    be = atso.find_verified_cost_breakeven_mult(panel, profile="DYNAMIC_RATCHET_TOTAL")
    assert be["bracket_verified"] is True
    assert be["bracket_low_mult"] < be["cost_breakeven_mult"] < be["bracket_high_mult"]

    sim_below = atso.simulate_total_apex_system(
        starting_capital_usd=200_000.0,
        cost_mult=be["bracket_low_mult"],
        profile="DYNAMIC_RATCHET_TOTAL",
        custom_panel=panel,
    )
    sim_above = atso.simulate_total_apex_system(
        starting_capital_usd=200_000.0,
        cost_mult=be["bracket_high_mult"],
        profile="DYNAMIC_RATCHET_TOTAL",
        custom_panel=panel,
    )
    assert sim_below["net_metrics"]["annualized_return"] > 0.0
    assert sim_above["net_metrics"]["annualized_return"] <= 0.0


def test_finding13_lookahead_proof_requires_both_prefix_and_null_control() -> None:
    """Finding #13 (MEDIUM): lookahead proof exposes both flags and fails overall if null control fails."""
    panel = atso.generate_total_system_panel(n_days=90, seed=1313)
    ok_proof = atso.run_total_system_lookahead_proof(panel=panel, cutoff_idx=45, seed=1313)
    assert ok_proof["prefix_invariance_passed"] is True
    assert ok_proof["null_control_passed"] is True
    assert ok_proof["passed"] is True

    failed_null_proof = atso.run_total_system_lookahead_proof(
        panel=panel,
        cutoff_idx=45,
        seed=1313,
        null_control_max_sharpe=-10.0,
    )
    assert failed_null_proof["prefix_invariance_passed"] is True
    assert failed_null_proof["null_control_passed"] is False
    assert failed_null_proof["passed"] is False


def test_finding14_custom_panel_live_haircut_provenance() -> None:
    """Finding #14 (MEDIUM): custom_panel reads live_haircut_enabled metadata or marks 'unknown'."""
    p_false = atso.generate_total_system_panel(n_days=30, seed=1414, live_haircut_enabled=False)
    sim_false = atso.simulate_total_apex_system(
        starting_capital_usd=200_000.0,
        custom_panel=p_false,
        live_haircut_enabled=True,  # Caller default MUST NOT override custom panel metadata!
    )
    assert sim_false["live_haircut_enabled"] is False

    p_missing = {k: v for k, v in p_false.items() if k != "live_haircut_enabled"}
    sim_unknown = atso.simulate_total_apex_system(
        starting_capital_usd=200_000.0,
        custom_panel=p_missing,
        live_haircut_enabled=True,
    )
    assert sim_unknown["live_haircut_enabled"] == "unknown"

    p_true = atso.generate_total_system_panel(n_days=30, seed=1414, live_haircut_enabled=True)
    sim_true = atso.simulate_total_apex_system(
        starting_capital_usd=200_000.0,
        custom_panel=p_true,
        live_haircut_enabled=False,
    )
    assert sim_true["live_haircut_enabled"] is True


def test_finding15_to_json_safe_decimal_canonical_no_inf_no_cent_loss() -> None:
    """Finding #15 (LOW): normalize Decimal('-0'), reject NaN/Inf, preserve exact Decimal without inf overflow."""
    assert atso.to_json_safe(Decimal("-0")) == "0"
    assert atso.to_json_safe(Decimal("-0.00")) == "0.00"
    assert atso.to_json_safe(Decimal("-0E+50")) == "0"

    big_cents = Decimal("12345678901234567.89")
    assert atso.to_json_safe(big_cents) == "12345678901234567.89"
    assert Decimal(atso.to_json_safe(big_cents)) == big_cents

    huge = Decimal("1e400")
    safe_huge = atso.to_json_safe(huge)
    assert isinstance(safe_huge, str)
    assert Decimal(safe_huge) == huge
    raw = atso.dumps_strict_json({"huge": huge, "neg_zero": Decimal("-0.00"), "cents": big_cents})
    parsed = json.loads(raw)
    assert parsed["neg_zero"] == "0.00"
    assert parsed["cents"] == "12345678901234567.89"
    assert Decimal(parsed["huge"]) == huge

    for bad in (Decimal("NaN"), Decimal("Infinity"), Decimal("-Infinity")):
        with pytest.raises(ValueError, match="non-finite Decimal"):
            atso.to_json_safe(bad)


# ---------------------------------------------------------------------------
# 8. Standalone Regression Tests for Audit A Findings H11–H15 and M5
# ---------------------------------------------------------------------------
def test_audit_a_h11_non_monotonic_decision_clock_rejected_across_replay_and_wf() -> None:
    """Audit A H11 (HIGH): consecutive decisions 1732406403000 -> 1732406401000 MUST reject bar 1."""
    panel = atso.generate_total_system_panel(n_days=35, seed=303)
    # Bar 0 closes at 1732320000000; setting decision=1732406403000 is within 48h and >= arrival.
    # Bar 1 closes at 1732406400000 with decision=1732406401000 <= bar 0's decision 1732406403000!
    p_rev = _clone_panel(panel)
    bar0 = p_rev["context_bars"][0]
    bar1 = p_rev["context_bars"][1]
    assert bar1.decision_ts_ms == 1_732_406_401_000
    p_rev["context_bars"][0] = replace(bar0, decision_ts_ms=1_732_406_403_000)
    p_rev["context_bars"][1] = replace(bar1, decision_ts_ms=1_732_406_401_000)
    for pid in atso.PILLAR_IDS:
        p_rev["pillar_returns"][pid][1] = 0.25  # Poison return that must NOT settle on bar 0's book!

    sim = atso.simulate_total_apex_system(
        starting_capital_usd=200_000.0,
        profile="DYNAMIC_RATCHET_TOTAL",
        custom_panel=p_rev,
    )
    assert 0 not in sim["excluded_bar_indices"]
    assert 1 in sim["excluded_bar_indices"]
    assert sim["regime_history"][1] == atso.REGIME_FAIL_CLOSED_HALT
    assert sim["gross_returns"][1] == 0.0
    assert sim["net_returns"][1] == 0.0
    assert sim["nav_history_usd"][1] == sim["nav_history_usd"][0]
    ev1 = next(ev for ev in sim["fail_closed_events"] if ev["bar_index"] == 1)
    assert "non_monotonic_or_duplicate_decision_ts_ms" in ev1["reason"]

    # Direct allocator also rejects non-increasing decision clock
    bad_alloc = atso.allocate_total_system_causal(
        p_rev["pillar_returns"],
        p_rev["pillar_vols"],
        atso.REGIME_CALM_CARRY,
        0.2,
        0.2,
        0.0,
        bar_open_ts_ms=bar1.bar_open_ts_ms,
        bar_close_ts_ms=bar1.bar_close_ts_ms,
        arrival_ts_ms=bar1.arrival_ts_ms,
        decision_ts_ms=1_732_406_401_000,
        prior_bar_open_ts_ms=bar0.bar_open_ts_ms,
        prior_decision_ts_ms=1_732_406_403_000,
        require_clock=True,
    )
    assert bad_alloc["fail_closed_triggered"] is True
    assert "non_monotonic_or_duplicate_decision_ts_ms" in bad_alloc["fail_closed_reason"]
    assert bad_alloc["gross_leverage"] == 0.0

    # Walk-forward propagates last_accepted_decision_ts_ms from train -> OOS boundary
    p_wf = atso.generate_total_system_panel(n_days=90, seed=303)
    # With purge_bars=0 and train_end=29 -> test_start=30 (24h after bar 29 close).
    # Push bar 29's decision clock to bar 30's decision + 5s (24h + 6s <= 48h valid!) so bar 30 has reversed decision!
    b29 = p_wf["context_bars"][29]
    b30 = p_wf["context_bars"][30]
    pushed_dec_29 = b30.decision_ts_ms + 5_000
    assert pushed_dec_29 - b29.bar_close_ts_ms <= atso.MAX_DATA_AGE_MS
    p_wf["context_bars"][29] = replace(b29, decision_ts_ms=pushed_dec_29)
    for pid in atso.PILLAR_IDS:
        p_wf["pillar_returns"][pid][30] = 0.50  # Poison return on reversed-decision OOS bar 0

    # Verify train internal state carries last_accepted_decision_ts_ms and OOS replay excludes bar 30
    tr_sim = atso._run_total_system_replay(
        starting_capital_usd=200_000.0,
        cost_mult=1.0,
        profile="DYNAMIC_RATCHET_TOTAL",
        panel={
            "n_days": 30,
            "live_haircut_enabled": True,
            "pillar_returns": {pid: p_wf["pillar_returns"][pid][:30] for pid in atso.PILLAR_IDS},
            "pillar_vols": {pid: p_wf["pillar_vols"][pid][:30] for pid in atso.PILLAR_IDS},
            "context_bars": p_wf["context_bars"][:30],
        },
        effective_live_haircut=True,
        min_bars=1,
        return_internal_state=True,
    )
    tr_state = tr_sim["_internal_state"]
    assert tr_state["last_accepted_decision_ts_ms"] == pushed_dec_29
    oos_sim = atso._run_total_system_replay(
        starting_capital_usd=200_000.0,
        cost_mult=1.0,
        profile="DYNAMIC_RATCHET_TOTAL",
        panel={
            "n_days": 10,
            "live_haircut_enabled": True,
            "pillar_returns": {pid: p_wf["pillar_returns"][pid][30:40] for pid in atso.PILLAR_IDS},
            "pillar_vols": {pid: p_wf["pillar_vols"][pid][30:40] for pid in atso.PILLAR_IDS},
            "context_bars": p_wf["context_bars"][30:40],
        },
        effective_live_haircut=True,
        initial_valid_ret_rows=tr_state["valid_ret_rows"],
        initial_valid_vol_rows=tr_state["valid_vol_rows"],
        initial_prev_lev=tr_state["actual_held_weights"],
        initial_prior_open_ts_ms=tr_state["last_accepted_bar_open_ts_ms"],
        initial_prior_decision_ts_ms=tr_state["last_accepted_decision_ts_ms"],
        initial_pending_halt_flatten=tr_state["pending_halt_flatten"],
        min_bars=1,
        return_internal_state=False,
    )
    assert 0 in oos_sim["excluded_bar_indices"]
    assert oos_sim["gross_returns"][0] == 0.0
    assert "non_monotonic_or_duplicate_decision_ts_ms" in oos_sim["fail_closed_events"][0]["reason"]

    # Also verify run_purged_walk_forward_oos end-to-end propagates decision clock and ignores bar 30 poison return
    p_wf_alt = _clone_panel(p_wf)
    for pid in atso.PILLAR_IDS:
        p_wf_alt["pillar_returns"][pid][30] = -0.50
    wf_a = atso.run_purged_walk_forward_oos(
        p_wf,
        starting_capital_usd=200_000.0,
        profile="DYNAMIC_RATCHET_TOTAL",
        n_splits=2,
        purge_bars=0,
        embargo_bars=0,
        min_train_bars=30,
    )
    wf_b = atso.run_purged_walk_forward_oos(
        p_wf_alt,
        starting_capital_usd=200_000.0,
        profile="DYNAMIC_RATCHET_TOTAL",
        n_splits=2,
        purge_bars=0,
        embargo_bars=0,
        min_train_bars=30,
    )
    # Bar 30 was rejected by train->OOS decision clock monotonicity in BOTH runs -> fold 1 identical!
    assert wf_a["folds"][0]["oos_net_sharpe"] == wf_b["folds"][0]["oos_net_sharpe"]
    assert wf_a["folds"][0]["oos_cagr"] == wf_b["folds"][0]["oos_cagr"]


def test_audit_a_h12_excluded_bar_preserves_held_book_and_charges_honest_loss_and_flatten() -> None:
    """Audit A H12 (HIGH): delaying bar 12 by 1ms must NOT liquidate held book at 0 cost into -10% bar 13."""
    panel = atso.generate_total_system_panel(n_days=35, seed=303)
    p_delay_crash = _clone_panel(panel)
    bar12 = p_delay_crash["context_bars"][12]
    # Delay bar 12 arrival by exactly 1 ms past decision_ts_ms
    p_delay_crash["context_bars"][12] = replace(bar12, arrival_ts_ms=bar12.decision_ts_ms + 1)
    # Set every pillar's return on the next valid bar (bar 13) to -10%
    for pid in atso.PILLAR_IDS:
        p_delay_crash["pillar_returns"][pid][13] = -0.10

    sim = atso.simulate_total_apex_system(
        starting_capital_usd=200_000.0,
        profile="DYNAMIC_RATCHET_TOTAL",
        custom_panel=p_delay_crash,
    )
    held_gross_11 = sim["actual_held_gross_history"][11]
    assert held_gross_11 > 4.0

    # Bar 12 (excluded): target weights go to 0, but actual_held_weights stay INTACT and pending_halt_flatten=True
    assert 12 in sim["excluded_bar_indices"]
    assert sim["regime_history"][12] == atso.REGIME_FAIL_CLOSED_HALT
    assert sim["gross_history"][12] == 0.0
    assert all(w == 0.0 for w in sim["levered_weight_history"][12].values())
    assert sim["turnover_history"][12] == 0.0
    assert sim["actual_held_weight_history"][12] == sim["actual_held_weight_history"][11]
    assert sim["actual_held_gross_history"][12] == held_gross_11
    assert sim["pending_halt_flatten_history"][12] is True

    # Bar 13 (next valid executable bar): settles the held book's -10% loss AND executes/charges flatten turnover!
    expected_gross_ret_13 = -0.10 * held_gross_11
    assert math.isclose(sim["gross_returns"][13], expected_gross_ret_13, rel_tol=1e-5, abs_tol=1e-5)
    assert sim["gross_returns"][13] < -0.40
    assert 13 in sim["halt_flatten_executed_bar_indices"]
    assert sim["turnover_history"][13] > held_gross_11
    assert sim["actual_held_gross_history"][13] == 0.0
    assert sim["pending_halt_flatten_history"][13] is False
    assert Decimal(sim["nav_history_usd"][13]) < Decimal(sim["nav_history_usd"][12])
    assert sim["decimal_nav_accounting"]["exact_conservation_passed"] is True
    assert sim["decimal_nav_accounting"]["exact_attribution_reconciled"] is True

    # Even without a -10% crash on bar 13, delaying bar 12 STILL executes halt flatten with nonzero turnover & cost
    p_delay_norm = _clone_panel(panel)
    p_delay_norm["context_bars"][12] = replace(bar12, arrival_ts_ms=bar12.decision_ts_ms + 1)
    sim_norm = atso.simulate_total_apex_system(
        starting_capital_usd=200_000.0,
        profile="DYNAMIC_RATCHET_TOTAL",
        custom_panel=p_delay_norm,
    )
    assert sim_norm["actual_held_gross_history"][12] == sim_norm["actual_held_gross_history"][11]
    assert sim_norm["pending_halt_flatten_history"][12] is True
    assert 13 in sim_norm["halt_flatten_executed_bar_indices"]
    assert sim_norm["turnover_history"][13] > 3.0
    assert sim_norm["actual_held_gross_history"][13] == 0.0
    assert sim_norm["pending_halt_flatten_history"][13] is False


def test_audit_a_h13_margin_relief_rejects_unbound_metadata_and_requires_strict_bindings() -> None:
    """Audit A H13 (HIGH): unbound proof_id='fixture' rejected under 10% cap; bound pair proof strictly capped."""
    panel = atso.generate_total_system_panel(n_days=40, seed=303)
    ctx_last = panel["context_bars"][-1]

    # Probe 1 (exact Audit A probe): same-venue labels + proof_id='fixture' + matched_offset_fraction=0.5
    unbound_fixture_proofs = {
        pid: {
            "verified": True,
            "venue": sp.primary_venue,
            "proof_id": "fixture",
            "matched_offset_fraction": 0.50,
            "verified_financing_offset_fraction": 0.50,
        }
        for pid, sp in atso.PILLAR_BY_ID.items()
    }
    alloc_unbound = atso.allocate_total_system_causal(
        panel["pillar_returns"],
        panel["pillar_vols"],
        atso.REGIME_CALM_CARRY,
        0.15,
        0.15,
        0.0,
        profile="MAX_PROP_50V",
        bar_open_ts_ms=ctx_last.bar_open_ts_ms,
        bar_close_ts_ms=ctx_last.bar_close_ts_ms,
        arrival_ts_ms=ctx_last.arrival_ts_ms,
        decision_ts_ms=ctx_last.decision_ts_ms,
        require_clock=True,
        max_margin_util=0.10,
        verified_venue_margin_offsets=unbound_fixture_proofs,
    )
    assert alloc_unbound["fail_closed_triggered"] is False
    assert alloc_unbound["standalone_margin_util"] <= 0.10 + 1e-6
    assert alloc_unbound["portfolio_margin_util"] == alloc_unbound["standalone_margin_util"]
    assert alloc_unbound["margin_efficiency_gain"] == 0.0
    assert alloc_unbound["verified_margin_offset_applied"] is False
    assert alloc_unbound["margin_estimation_label"] == "aggregate_standalone_undiscounted_estimate"
    assert len(alloc_unbound["margin_offset_rejection_reasons"]) > 0

    # Replay also refuses unbound fixture proofs for BOTH margin AND financing and keeps honest label
    sim_unbound = atso.simulate_total_apex_system(
        starting_capital_usd=200_000.0,
        profile="MAX_PROP_50V",
        custom_panel=panel,
        max_margin_util=0.10,
        verified_venue_margin_offsets=unbound_fixture_proofs,
    )
    assert sim_unbound["portfolio_telemetry"]["verified_margin_offset_applied"] is False
    assert sim_unbound["portfolio_telemetry"]["margin_estimation_label"] == "aggregate_standalone_undiscounted_estimate"
    assert sim_unbound["portfolio_telemetry"]["max_standalone_margin_util"] <= 0.10 + 1e-6

    # Probe 2: properly position-, account-, venue-, timestamp-, and digest-bound paired proof within min(w_a, w_b)
    w_long = alloc_unbound["normalized_weights"]["intafaced_house_mm"]
    w_short = alloc_unbound["normalized_weights"]["kalman_ecosystem_pairs"]
    safe_matched = round(min(w_long, w_short) * 0.5, 6)
    assert safe_matched > 0.0
    valid_proof = atso.build_verified_venue_margin_offset_proof(
        proof_id="intafaced-pm-20241122-001",
        account_id="acct-intafaced-prime-01",
        venue="intafaced",
        long_pillar_id="intafaced_house_mm",
        short_pillar_id="kalman_ecosystem_pairs",
        long_position_id="pos-mm-long-901",
        short_position_id="pos-kalman-short-902",
        verified_matched_notional_frac=safe_matched,
        proof_as_of_ts_ms=ctx_last.decision_ts_ms - 1_000,
    )
    alloc_valid = atso.allocate_total_system_causal(
        panel["pillar_returns"],
        panel["pillar_vols"],
        atso.REGIME_CALM_CARRY,
        0.15,
        0.15,
        0.0,
        profile="MAX_PROP_50V",
        bar_open_ts_ms=ctx_last.bar_open_ts_ms,
        bar_close_ts_ms=ctx_last.bar_close_ts_ms,
        arrival_ts_ms=ctx_last.arrival_ts_ms,
        decision_ts_ms=ctx_last.decision_ts_ms,
        require_clock=True,
        max_margin_util=0.10,
        verified_venue_margin_offsets={"intafaced_pair": valid_proof},
    )
    assert alloc_valid["verified_margin_offset_applied"] is True
    assert alloc_valid["margin_estimation_label"] == "verified_venue_local_matched_offset_estimate"
    assert alloc_valid["portfolio_margin_util"] <= 0.10 + 1e-6
    assert alloc_valid["margin_efficiency_gain"] > 0.0
    assert alloc_valid["margin_offset_rejection_reasons"] == []

    # Probe 3: exceeding min(w_long, w_short), future/stale timestamp, or tampered digest MUST revert to standalone 10%
    oversized_proof = atso.build_verified_venue_margin_offset_proof(
        proof_id="intafaced-pm-oversized",
        account_id="acct-intafaced-prime-01",
        venue="intafaced",
        long_pillar_id="intafaced_house_mm",
        short_pillar_id="kalman_ecosystem_pairs",
        long_position_id="pos-mm-long-901",
        short_position_id="pos-kalman-short-902",
        verified_matched_notional_frac=min(0.49, max(w_long, w_short) + 0.05),
        proof_as_of_ts_ms=ctx_last.decision_ts_ms - 1_000,
    )
    future_proof = atso.build_verified_venue_margin_offset_proof(
        proof_id="intafaced-pm-future",
        account_id="acct-intafaced-prime-01",
        venue="intafaced",
        long_pillar_id="intafaced_house_mm",
        short_pillar_id="kalman_ecosystem_pairs",
        long_position_id="pos-mm-long-901",
        short_position_id="pos-kalman-short-902",
        verified_matched_notional_frac=safe_matched,
        proof_as_of_ts_ms=ctx_last.decision_ts_ms + 1,
    )
    stale_proof = atso.build_verified_venue_margin_offset_proof(
        proof_id="intafaced-pm-stale",
        account_id="acct-intafaced-prime-01",
        venue="intafaced",
        long_pillar_id="intafaced_house_mm",
        short_pillar_id="kalman_ecosystem_pairs",
        long_position_id="pos-mm-long-901",
        short_position_id="pos-kalman-short-902",
        verified_matched_notional_frac=safe_matched,
        proof_as_of_ts_ms=ctx_last.decision_ts_ms - atso.MAX_DATA_AGE_MS - 1,
    )
    tampered_proof = dict(valid_proof, attestation_sha256="0" * 64)

    for label, bad_p in (
        ("oversized", oversized_proof),
        ("future", future_proof),
        ("stale", stale_proof),
        ("tampered", tampered_proof),
    ):
        alloc_bad = atso.allocate_total_system_causal(
            panel["pillar_returns"],
            panel["pillar_vols"],
            atso.REGIME_CALM_CARRY,
            0.15,
            0.15,
            0.0,
            profile="MAX_PROP_50V",
            bar_open_ts_ms=ctx_last.bar_open_ts_ms,
            bar_close_ts_ms=ctx_last.bar_close_ts_ms,
            arrival_ts_ms=ctx_last.arrival_ts_ms,
            decision_ts_ms=ctx_last.decision_ts_ms,
            require_clock=True,
            max_margin_util=0.10,
            verified_venue_margin_offsets={"intafaced_pair": bad_p},
        )
        assert alloc_bad["verified_margin_offset_applied"] is False, label
        assert alloc_bad["standalone_margin_util"] <= 0.10 + 1e-6, label
        assert alloc_bad["margin_efficiency_gain"] == 0.0, label
        assert alloc_bad["margin_estimation_label"] == "aggregate_standalone_undiscounted_estimate", label


def test_audit_a_h14_zero_pillar_returns_reconcile_to_zero_spendable_funding_and_zero_put_spend() -> None:
    """Audit A H14 (HIGH): all pillar returns 0.0 + funding_surplus_rate=0.01 -> $0.00 spendable surplus & put spend."""
    panel = atso.generate_total_system_panel(n_days=35, seed=303)
    p_zero = _clone_panel(panel)
    for t in range(len(p_zero["context_bars"])):
        p_zero["context_bars"][t] = replace(p_zero["context_bars"][t], funding_surplus_rate=0.01)
        for pid in atso.PILLAR_IDS:
            p_zero["pillar_returns"][pid][t] = 0.0

    sim = atso.simulate_total_apex_system(
        starting_capital_usd=200_000.0,
        profile="DYNAMIC_RATCHET_TOTAL",
        custom_panel=p_zero,
    )
    acc = sim["decimal_nav_accounting"]
    pb = sim["svi_put_hedge_budget"]

    assert acc["total_gross_pnl_usd"] == "0.00"
    assert acc["total_put_spend_usd"] == "0.00"
    assert Decimal(pb["raw_funding_indicator_usd"]) > Decimal("0.00")
    assert pb["reconciled_spendable_funding_surplus_usd"] == "0.00"
    assert pb["total_positive_funding_surplus_usd"] == "0.00"
    assert pb["unbacked_funding_indicator_excluded_usd"] == pb["raw_funding_indicator_usd"]
    assert pb["ledger_reconciled_funding_only"] is True
    assert pb["total_put_spend_usd"] == "0.00"
    assert pb["total_purchased_put_notional_usd"] == "0.00"
    assert pb["principal_borrowed_usd"] == "0.00"
    assert pb["within_25pct_surplus_cap"] is True
    assert acc["exact_conservation_passed"] is True
    assert acc["exact_attribution_reconciled"] is True


def test_audit_a_h15_two_stage_crisis_gate_tracks_peak_drawdown_and_stage1_insolvency() -> None:
    """Audit A H15 (HIGH): 3.5x HL carry + 2.0x SVI Day-1 >25% DD bouncing to ~23.35% MUST fail 25% gate."""
    custom_book = {pid: 0.0 for pid in atso.PILLAR_IDS}
    custom_book["hl_core_perp_carry_trend"] = 3.5
    custom_book["svi_options_tail_hedge"] = 2.0

    suite = atso.run_seven_crisis_stress_suite({"DYNAMIC_RATCHET_TOTAL": custom_book})
    dyn = suite["DYNAMIC_RATCHET_TOTAL"]
    bt = next(s for s in dyn["scenarios"] if s["scenario_id"] == "black_thursday_2020")

    # Day 1 lost > 25%, Stage 2 bounced to end < 25% loss — peak DD gate MUST fail!
    assert bt["day1_drawdown_pct"] > 0.25
    assert bt["ending_crisis_loss"] < 0.25
    assert bt["peak_crisis_drawdown"] >= bt["day1_drawdown_pct"] > 0.25
    assert bt["stress_drawdown_pct"] == bt["peak_crisis_drawdown"]
    assert bt["nav_stage1"] < 0.75
    assert bt["nav_stage1_post_exit"] <= bt["nav_stage1"]
    assert bt["nav_stage2"] > 0.75
    assert bt["within_institutional_25pct"] is False
    assert dyn["all_within_25pct_dd"] is False
    assert bt["survived_no_liquidation"] is True

    # Stage-1 liquidation cannot bounce back in Stage 2 (set liquidation_threshold=0.25 to verify)
    suite_liq = atso.run_seven_crisis_stress_suite(
        {"DYNAMIC_RATCHET_TOTAL": custom_book},
        liquidation_threshold=0.25,
    )
    bt_liq = next(s for s in suite_liq["DYNAMIC_RATCHET_TOTAL"]["scenarios"] if s["scenario_id"] == "black_thursday_2020")
    assert bt_liq["liquidated_at_stage"] == "stage1"
    assert bt_liq["stage2_aftershock_pnl_pct"] == 0.0
    assert bt_liq["nav_stage2"] == bt_liq["nav_stage1"]
    assert bt_liq["survived_no_liquidation"] is False


def test_audit_a_m5_exact_published_pillar_subtotal_reconciliation_to_zero_cents() -> None:
    """Audit A M5 (MEDIUM): 35-day seed-303 published pillar gross PnL sums to total gross PnL to exact $0.00."""
    for profile_id in atso.VOL_PROFILE_IDS:
        sim = atso.simulate_total_apex_system(
            starting_capital_usd=200_000.0,
            n_days=35,
            profile=profile_id,
            seed=303,
        )
        acc = sim["decimal_nav_accounting"]
        pub_pillars = sim["portfolio_telemetry"]["pillar_gross_pnl_usd"]
        pub_sum = sum((Decimal(v) for v in pub_pillars.values()), Decimal("0.00"))

        assert pub_sum == Decimal(acc["total_gross_pnl_usd"]), profile_id
        assert acc["published_pillar_gross_subtotal_usd"] == acc["total_gross_pnl_usd"], profile_id
        assert acc["pillar_subtotal_residual_usd"] == "0.00", profile_id
        assert acc["attribution_residual_usd"] == "0.00", profile_id
        assert acc["exact_attribution_reconciled"] is True, profile_id
        assert acc["exact_conservation_passed"] is True, profile_id


# ---------------------------------------------------------------------------
# 9. Standalone Regression Tests for Audit A2 Edge Cases H12–H15
# ---------------------------------------------------------------------------
def test_audit_a2_h12_unexpired_funded_puts_settle_after_queued_flatten() -> None:
    """Audit A2 H12: unexpired funded SVI puts settle on bar 33 -30% BTC crash even after bar 32 flatten."""
    panel = atso.generate_total_system_panel(n_days=35, seed=303)
    p_crash = _clone_panel(panel)

    # Ensure bars 0..32 do not prematurely exercise puts, delay bar 31 past decision_ts_ms so bar 32
    # executes the queued halt-flatten (zeroing held pillar gross), then hit bar 33 with -30% BTC crash.
    for t in range(33):
        b = p_crash["context_bars"][t]
        p_crash["context_bars"][t] = replace(b, btc_ret=max(b.btc_ret, -0.04))
    bar31 = p_crash["context_bars"][31]
    p_crash["context_bars"][31] = replace(bar31, arrival_ts_ms=bar31.decision_ts_ms + 500)
    bar33 = p_crash["context_bars"][33]
    p_crash["context_bars"][33] = replace(bar33, btc_ret=-0.30, crisis_shock_intensity=1.0)

    # Control panel: identical except bar 33 has btc_ret = 0.0 (no crash exercise)
    p_ctrl = _clone_panel(p_crash)
    p_ctrl["context_bars"][33] = replace(bar33, btc_ret=0.0, crisis_shock_intensity=0.0)

    sim_crash = atso.simulate_total_apex_system(
        starting_capital_usd=200_000.0,
        profile="DYNAMIC_RATCHET_TOTAL",
        custom_panel=p_crash,
    )
    sim_ctrl = atso.simulate_total_apex_system(
        starting_capital_usd=200_000.0,
        profile="DYNAMIC_RATCHET_TOTAL",
        custom_panel=p_ctrl,
    )

    # Bar 31 excluded -> bar 32 executes queued flatten leaving zero held pillar gross entering bar 33
    assert 31 in sim_crash["excluded_bar_indices"]
    assert sim_crash["pending_halt_flatten_history"][31] is True
    assert 32 in sim_crash["halt_flatten_executed_bar_indices"]
    assert sim_crash["actual_held_gross_history"][32] == 0.0
    assert sim_crash["pending_halt_flatten_history"][32] is False
    assert sim_crash["gross_returns"][33] == 0.0

    # Unexpired puts funded prior to bar 32 MUST settle on bar 33's -30% BTC crash despite held_gross == 0!
    pb_crash = sim_crash["svi_put_hedge_budget"]
    acc_crash = sim_crash["decimal_nav_accounting"]
    assert Decimal(pb_crash["total_put_spend_usd"]) > Decimal("0.00")
    assert Decimal(pb_crash["total_purchased_put_notional_usd"]) > Decimal("0.00")
    assert Decimal(pb_crash["total_put_payoff_usd"]) > Decimal("0.00")
    assert acc_crash["total_put_payoff_usd"] == pb_crash["total_put_payoff_usd"]
    assert sim_ctrl["svi_put_hedge_budget"]["total_put_payoff_usd"] == "0.00"
    assert Decimal(sim_crash["nav_history_usd"][33]) > Decimal(sim_ctrl["nav_history_usd"][33])
    assert acc_crash["exact_conservation_passed"] is True
    assert acc_crash["exact_attribution_reconciled"] is True
    assert acc_crash["conservation_residual_usd"] == "0.00"
    assert acc_crash["attribution_residual_usd"] == "0.00"
    assert acc_crash["pillar_subtotal_residual_usd"] == "0.00"


def test_audit_a2_h13_margin_proof_position_lot_dedup_and_expiry_digest_binding() -> None:
    """Audit A2 H13: (a) duplicate position lot across distinct proof_ids cannot double-count relief;
    (b) mutating expires_ts_ms (1500 -> 2500) without re-signing invalidates digest and grants zero relief.
    """
    panel = atso.generate_total_system_panel(n_days=40, seed=303)
    ctx_last = panel["context_bars"][-1]

    alloc_base = atso.allocate_total_system_causal(
        panel["pillar_returns"],
        panel["pillar_vols"],
        atso.REGIME_CALM_CARRY,
        0.15,
        0.15,
        0.0,
        profile="MAX_PROP_50V",
        bar_open_ts_ms=ctx_last.bar_open_ts_ms,
        bar_close_ts_ms=ctx_last.bar_close_ts_ms,
        arrival_ts_ms=ctx_last.arrival_ts_ms,
        decision_ts_ms=ctx_last.decision_ts_ms,
        require_clock=True,
        max_margin_util=0.10,
    )
    w_long = alloc_base["normalized_weights"]["intafaced_house_mm"]
    w_short = alloc_base["normalized_weights"]["kalman_ecosystem_pairs"]
    unit_w = [alloc_base["normalized_weights"][pid] for pid in atso.PILLAR_IDS]
    small_matched = round(min(w_long, w_short) * 0.35, 6)
    assert small_matched > 0.0 and 2.0 * small_matched < min(w_long, w_short)

    # (a) Two proofs with DIFFERENT proof_ids targeting the SAME (account_id, venue, position_id) lot
    p1 = atso.build_verified_venue_margin_offset_proof(
        proof_id="intafaced-lot-proof-A",
        account_id="acct-intafaced-prime-01",
        venue="intafaced",
        long_pillar_id="intafaced_house_mm",
        short_pillar_id="kalman_ecosystem_pairs",
        long_position_id="pos-mm-long-777",
        short_position_id="pos-kalman-short-888",
        verified_matched_notional_frac=small_matched,
        proof_as_of_ts_ms=ctx_last.decision_ts_ms - 1_000,
        proof_expires_ts_ms=ctx_last.decision_ts_ms + 60_000,
    )
    p2 = atso.build_verified_venue_margin_offset_proof(
        proof_id="intafaced-lot-proof-B",
        account_id="acct-intafaced-prime-01",
        venue="intafaced",
        long_pillar_id="intafaced_house_mm",
        short_pillar_id="kalman_ecosystem_pairs",
        long_position_id="pos-mm-long-777",
        short_position_id="pos-kalman-short-888",
        verified_matched_notional_frac=small_matched,
        proof_as_of_ts_ms=ctx_last.decision_ts_ms - 1_000,
        proof_expires_ts_ms=ctx_last.decision_ts_ms + 60_000,
    )
    # Single valid proof lowers effective margin rate once
    eff_one, standalone_mr, applied_one, reasons_one = atso._compute_margin_rates(
        unit_w, [p1], decision_ts_ms=ctx_last.decision_ts_ms
    )
    assert applied_one is True
    assert reasons_one == []
    assert eff_one < standalone_mr

    # Submitting BOTH proof_ids for the exact same underlying position lot MUST NOT lower margin twice!
    eff_two, standalone_two, applied_two, reasons_two = atso._compute_margin_rates(
        unit_w, [p1, p2], decision_ts_ms=ctx_last.decision_ts_ms
    )
    assert applied_two is False
    assert eff_two == standalone_two
    assert eff_two > eff_one
    assert any("duplicate_position_lot_pledge" in r for r in reasons_two)

    # Also verify partial position overlap (same long_position_id, different short_position_id) fails closed
    p3_overlap = atso.build_verified_venue_margin_offset_proof(
        proof_id="intafaced-lot-proof-C",
        account_id="acct-intafaced-prime-01",
        venue="intafaced",
        long_pillar_id="intafaced_house_mm",
        short_pillar_id="kalman_ecosystem_pairs",
        long_position_id="pos-mm-long-777",
        short_position_id="pos-kalman-short-999",
        verified_matched_notional_frac=small_matched,
        proof_as_of_ts_ms=ctx_last.decision_ts_ms - 1_000,
        proof_expires_ts_ms=ctx_last.decision_ts_ms + 60_000,
    )
    eff_ov, standalone_ov, applied_ov, reasons_ov = atso._compute_margin_rates(
        unit_w, [p1, p3_overlap], decision_ts_ms=ctx_last.decision_ts_ms
    )
    assert applied_ov is False
    assert eff_ov == standalone_ov
    assert any("duplicate_position_lot_pledge" in r for r in reasons_ov)

    # Allocator end-to-end rejects duplicate-lot proofs and stays within standalone 10% cap
    alloc_dup = atso.allocate_total_system_causal(
        panel["pillar_returns"],
        panel["pillar_vols"],
        atso.REGIME_CALM_CARRY,
        0.15,
        0.15,
        0.0,
        profile="MAX_PROP_50V",
        bar_open_ts_ms=ctx_last.bar_open_ts_ms,
        bar_close_ts_ms=ctx_last.bar_close_ts_ms,
        arrival_ts_ms=ctx_last.arrival_ts_ms,
        decision_ts_ms=ctx_last.decision_ts_ms,
        require_clock=True,
        max_margin_util=0.10,
        verified_venue_margin_offsets=[p1, p2],
    )
    assert alloc_dup["verified_margin_offset_applied"] is False
    assert alloc_dup["margin_efficiency_gain"] == 0.0
    assert alloc_dup["standalone_margin_util"] <= 0.10 + 1e-6

    # (b) Mutating expiry (1500 -> 2500) without re-signing MUST invalidate digest and grant zero relief!
    p_exp_1500 = atso.build_verified_venue_margin_offset_proof(
        proof_id="intafaced-expiry-bound-001",
        account_id="acct-intafaced-prime-01",
        venue="intafaced",
        long_pillar_id="intafaced_house_mm",
        short_pillar_id="kalman_ecosystem_pairs",
        long_position_id="pos-mm-long-101",
        short_position_id="pos-kalman-short-102",
        verified_matched_notional_frac=small_matched,
        proof_as_of_ts_ms=1_000,
        proof_expires_ts_ms=1_500,
    )
    # Before expiry (decision=1400): accepted
    eff_pre, sa_pre, applied_pre, reasons_pre = atso._compute_margin_rates(
        unit_w, [p_exp_1500], decision_ts_ms=1_400
    )
    assert applied_pre is True and eff_pre < sa_pre and reasons_pre == []

    # After expiry (decision=2000): rejected as expired
    eff_expired, sa_expired, applied_expired, reasons_expired = atso._compute_margin_rates(
        unit_w, [p_exp_1500], decision_ts_ms=2_000
    )
    assert applied_expired is False and eff_expired == sa_expired
    assert any("expired_margin_offset_proof" in r for r in reasons_expired)

    # Mutate proof_expires_ts_ms 1500 -> 2500 without re-signing: digest MUST change & validation MUST fail!
    p_mut_canonical = dict(p_exp_1500, proof_expires_ts_ms=2_500)
    assert atso.compute_margin_offset_proof_digest(p_mut_canonical) != p_exp_1500["attestation_sha256"]
    eff_mut, sa_mut, applied_mut, reasons_mut = atso._compute_margin_rates(
        unit_w, [p_mut_canonical], decision_ts_ms=2_000
    )
    assert applied_mut is False and eff_mut == sa_mut
    assert any("attestation_sha256_mismatch" in r for r in reasons_mut)

    # Also test alias key expires_ts_ms (1500 -> 2500) without re-signing!
    p_alias_1500 = {k: v for k, v in p_exp_1500.items() if k not in ("proof_expires_ts_ms", "attestation_sha256")}
    p_alias_1500["expires_ts_ms"] = 1_500
    p_alias_1500["attestation_sha256"] = atso.compute_margin_offset_proof_digest(p_alias_1500)
    p_alias_2500 = dict(p_alias_1500, expires_ts_ms=2_500)
    assert atso.compute_margin_offset_proof_digest(p_alias_2500) != p_alias_1500["attestation_sha256"]
    eff_al, sa_al, applied_al, reasons_al = atso._compute_margin_rates(
        unit_w, [p_alias_2500], decision_ts_ms=2_000
    )
    assert applied_al is False and eff_al == sa_al
    assert any("attestation_sha256_mismatch" in r for r in reasons_al)


def test_audit_a2_h14_price_only_pnl_without_settled_funding_cashflows_cannot_fund_puts() -> None:
    """Audit A2 H14: +0.5% price PnL on funding-capable pillars with settled_funding_cashflows=0.0
    (or omitted) and funding_surplus_rate=0.01 MUST yield $0.00 spendable funding surplus & $0.00 put spend.
    """
    panel = atso.generate_total_system_panel(n_days=35, seed=303)
    assert "settled_funding_cashflows" in panel

    # Case A: explicit settled_funding_cashflows = 0.0 (dict form) + +0.5% price PnL + 1% funding indicator
    p_price_only = _clone_panel(panel)
    for t in range(len(p_price_only["context_bars"])):
        p_price_only["context_bars"][t] = replace(p_price_only["context_bars"][t], funding_surplus_rate=0.01)
        for pid in atso.PILLAR_IDS:
            sp = atso.PILLAR_BY_ID[pid]
            if sp.generates_funding_surplus:
                p_price_only["pillar_returns"][pid][t] = 0.005
            p_price_only["settled_funding_cashflows"][pid][t] = 0.0

    # Case B: explicit settled_funding_cashflows = [0.0] * 35 (sequence form)
    p_seq_zero = _clone_panel(p_price_only)
    p_seq_zero["settled_funding_cashflows"] = [0.0] * len(p_seq_zero["context_bars"])

    # Case C: settled_funding_cashflows omitted completely from custom panel
    p_omitted = {k: v for k, v in p_price_only.items() if k != "settled_funding_cashflows"}

    for label, custom_p in (
        ("zero_dict_cf", p_price_only),
        ("zero_seq_cf", p_seq_zero),
        ("omitted_cf", p_omitted),
    ):
        sim = atso.simulate_total_apex_system(
            starting_capital_usd=200_000.0,
            profile="DYNAMIC_RATCHET_TOTAL",
            custom_panel=custom_p,
        )
        acc = sim["decimal_nav_accounting"]
        pb = sim["svi_put_hedge_budget"]

        assert Decimal(acc["total_gross_pnl_usd"]) > Decimal("0.00"), label
        assert Decimal(pb["raw_funding_indicator_usd"]) > Decimal("0.00"), label
        assert pb["settled_funding_cashflow_required"] is True, label
        assert pb["settled_funding_cashflow_usd"] == "0.00", label
        assert pb["reconciled_spendable_funding_surplus_usd"] == "0.00", label
        assert pb["total_positive_funding_surplus_usd"] == "0.00", label
        assert pb["total_put_spend_usd"] == "0.00", label
        assert pb["total_purchased_put_notional_usd"] == "0.00", label
        assert acc["total_put_spend_usd"] == "0.00", label
        assert pb["principal_borrowed_usd"] == "0.00", label
        assert acc["conservation_residual_usd"] == "0.00", label
        assert acc["exact_conservation_passed"] is True, label
        assert acc["pillar_subtotal_residual_usd"] == "0.00", label
        assert acc["attribution_residual_usd"] == "0.00", label
        assert acc["exact_attribution_reconciled"] is True, label


def test_audit_a2_h15_crisis_drawdown_tracks_running_peak_nav_across_stages() -> None:
    """Audit A2 H15: Black Thursday 30.0x HL core carry + 12.65 funded puts under DYNAMIC_RATCHET_TOTAL
    rises to ~1.1858 in Stage 1 then drops to ~0.8176 in Stage 2 -> peak-to-trough DD ~31.05% >= 25% -> FAIL!
    """
    book_30x_hl = {pid: (30.0 if pid == "hl_core_perp_carry_trend" else 0.0) for pid in atso.PILLAR_IDS}
    suite = atso.run_seven_crisis_stress_suite(
        {"DYNAMIC_RATCHET_TOTAL": book_30x_hl},
        profile_funded_put_notional_frac={"DYNAMIC_RATCHET_TOTAL": 12.65},
    )
    dyn = suite["DYNAMIC_RATCHET_TOTAL"]
    bt = next(s for s in dyn["scenarios"] if s["scenario_id"] == "black_thursday_2020")

    assert math.isclose(bt["nav_stage1"], 1.185849, abs_tol=1e-3)
    assert math.isclose(bt["peak_stage_nav"], bt["nav_stage1"], abs_tol=1e-6)
    assert bt["day1_drawdown_pct"] == 0.0
    assert math.isclose(bt["nav_stage2"], 0.817639, abs_tol=1e-3)
    # Ending loss vs starting NAV 1.0 is only ~18.24%, but true peak-to-trough DD is ~31.05% >= 25%!
    assert bt["ending_crisis_loss"] < 0.25
    expected_dd = (bt["nav_stage1"] - bt["nav_stage2"]) / bt["nav_stage1"]
    assert math.isclose(bt["peak_crisis_drawdown"], expected_dd, abs_tol=1e-4)
    assert math.isclose(bt["peak_crisis_drawdown"], 0.310503, abs_tol=1e-3)
    assert bt["stress_drawdown_pct"] == bt["peak_crisis_drawdown"]
    assert bt["peak_crisis_drawdown"] >= 0.25
    assert bt["within_institutional_25pct"] is False
    assert dyn["all_within_25pct_dd"] is False
    assert bt["survived_no_liquidation"] is True


def test_audit_a3_h13_sub_6dp_fraction_mutation_fails_digest_and_float_expiry_alias_rejected() -> None:
    """Audit A3 H13: Sub-6dp relief fraction tampering MUST invalidate digest, and float expiry alias MUST fail."""
    dec_ts = 1_763_000_000_000
    unit_w = [0.0] * len(atso.PILLAR_IDS)
    unit_w[atso.PILLAR_INDEX["intafaced_house_mm"]] = 0.25
    unit_w[atso.PILLAR_INDEX["kalman_ecosystem_pairs"]] = 0.25
    other_pids = [p for p in atso.PILLAR_IDS if p not in ("intafaced_house_mm", "kalman_ecosystem_pairs")]
    unit_w[atso.PILLAR_INDEX[other_pids[0]]] = 0.25
    unit_w[atso.PILLAR_INDEX[other_pids[1]]] = 0.25

    valid_proof = atso.build_verified_venue_margin_offset_proof(
        proof_id="proof-a3-h13",
        account_id="acct-intafaced-01",
        venue="intafaced",
        long_pillar_id="intafaced_house_mm",
        short_pillar_id="kalman_ecosystem_pairs",
        long_position_id="pos-long-1",
        short_position_id="pos-short-1",
        verified_matched_notional_frac=0.1000000,
        verified_financing_offset_fraction=0.1000000,
        proof_as_of_ts_ms=dec_ts - 1_000,
        proof_expires_ts_ms=dec_ts + 60_000,
    )
    ok_list, ok_reasons = atso._validate_margin_offset_proof_bundle(
        unit_w, [valid_proof], decision_ts_ms=dec_ts
    )
    assert len(ok_list) == 1 and not ok_reasons

    # Mutate matched relief fraction from 0.1000000 -> 0.1000004 without recomputing digest -> MUST REJECT!
    tampered_matched = dict(valid_proof, verified_matched_notional_frac=0.1000004)
    bad_m, bad_m_reasons = atso._validate_margin_offset_proof_bundle(
        unit_w, [tampered_matched], decision_ts_ms=dec_ts
    )
    assert bad_m == []
    assert any("attestation_sha256_mismatch" in r for r in bad_m_reasons)

    # Mutate financing relief fraction from 0.1000000 -> 0.1000004 without recomputing digest -> MUST REJECT!
    tampered_fin = dict(valid_proof, verified_financing_offset_fraction=0.1000004)
    bad_f, bad_f_reasons = atso._validate_margin_offset_proof_bundle(
        unit_w, [tampered_fin], decision_ts_ms=dec_ts
    )
    assert bad_f == []
    assert any("attestation_sha256_mismatch" in r for r in bad_f_reasons)

    # Float expiry alias alongside valid int proof_expires_ts_ms -> MUST REJECT before comparing!
    float_exp = dict(valid_proof, expires_ts_ms=float(dec_ts + 60_000))
    bad_e, bad_e_reasons = atso._validate_margin_offset_proof_bundle(
        unit_w, [float_exp], decision_ts_ms=dec_ts
    )
    assert bad_e == []
    assert any("proof_expires_ts_ms" in r for r in bad_e_reasons)

    # Audit A4 H13: Sub-1e-12 float mutation (0.0 -> 5e-16) MUST invalidate digest (zero JSON sanitizer collapse!)
    zero_fin_proof = atso.build_verified_venue_margin_offset_proof(
        proof_id="proof-a4-h13-zero",
        account_id="acct-intafaced-01",
        venue="intafaced",
        long_pillar_id="intafaced_house_mm",
        short_pillar_id="kalman_ecosystem_pairs",
        long_position_id="pos-long-2",
        short_position_id="pos-short-2",
        verified_matched_notional_frac=0.10,
        verified_financing_offset_fraction=0.0,
        proof_as_of_ts_ms=dec_ts - 1_000,
        proof_expires_ts_ms=dec_ts + 60_000,
    )
    tampered_tiny = dict(zero_fin_proof, verified_financing_offset_fraction=5e-16)
    bad_tiny, bad_tiny_reasons = atso._validate_margin_offset_proof_bundle(
        unit_w, [tampered_tiny], decision_ts_ms=dec_ts
    )
    assert bad_tiny == []
    assert any("attestation_sha256_mismatch" in r for r in bad_tiny_reasons)


def test_audit_a3_h14_walk_forward_propagates_malformed_settled_funding_cashflows() -> None:
    """Audit A3 H14: Walk-forward MUST propagate malformed settled_funding_cashflows to fail-closed validation."""
    panel = atso.generate_total_system_panel(n_days=65, seed=303)
    bad_panel = dict(panel)
    bad_cf = dict(panel["settled_funding_cashflows"])
    funding_pid = next(pid for pid in atso.PILLAR_IDS if atso.PILLAR_BY_ID[pid].generates_funding_surplus)
    bad_cf[funding_pid] = "malformed"
    bad_panel["settled_funding_cashflows"] = bad_cf

    direct = atso.simulate_total_apex_system(
        starting_capital_usd=200_000.0,
        profile="DYNAMIC_RATCHET_TOTAL",
        custom_panel=bad_panel,
    )
    assert len(direct["excluded_bar_indices"]) == 65
    assert direct["net_metrics"]["sharpe"] == 0.0

    wf = atso.run_purged_walk_forward_oos(
        bad_panel,
        starting_capital_usd=200_000.0,
        profile="DYNAMIC_RATCHET_TOTAL",
        n_splits=2,
        purge_bars=2,
        embargo_bars=2,
        min_train_bars=25,
    )
    assert wf["oos_gross_metrics"]["sharpe"] == 0.0
    assert wf["oos_net_metrics"]["sharpe"] == 0.0
    assert all(f["oos_net_sharpe"] == 0.0 for f in wf["folds"])
