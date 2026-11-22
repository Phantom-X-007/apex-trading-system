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


# ---------------------------------------------------------------------------
# 1. Constitutional Safety, Pure Stdlib Audit & Fail-Closed Live Guard
# ---------------------------------------------------------------------------
def test_constitutional_constants_and_live_permission_error() -> None:
    assert atso.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert atso.LIVE_ORDER_CAPABLE is False
    assert atso.CANDIDATE_STATUS == "UNREGISTERED_RESEARCH_CANDIDATE"
    assert atso.FEE_SCHEDULE_VERIFIED is False
    assert atso.ADVISORY_ONLY is True
    assert atso.FIRM_REGISTRY_TRIALS == 320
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
        elif isinstance(node, ast.ImportFrom) and node.module:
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
