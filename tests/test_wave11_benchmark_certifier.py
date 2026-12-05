"""Offline verification test suite for Wave 11 Benchmark Certification Engine."""
from __future__ import annotations

import ast
import copy
import json
import math
from pathlib import Path
from typing import Dict, List

import pytest

from apex.fund import benchmark_certifier as bc
from apex.fund.benchmark_certifier import (
    CANONICAL_CRISIS_SCENARIOS,
    DEFAULT_AUM_TIERS_USD,
    DEFAULT_COST_MULTIPLIERS,
    EXECUTION_MODE_GUARD,
    FLAGSHIP_STACK_IDS,
    PILLAR_ORDER,
    PILLAR_WEIGHTS,
    PREVIEW_MODE_TAG,
    CapacityPoint,
    CertificationReport,
    FeeStressResult,
    PillarScore,
    StrategyBenchmarkInput,
    build_benchmark_dashboard_payload,
    certify_strategy_or_stack,
    check_causal_invariance,
    compute_aum_capacity_curve,
    compute_certificate_fingerprint,
    compute_effective_num_bets,
    compute_psr_dsr,
    compute_sleeve_orthogonality,
    compute_tail_metrics,
    run_cost_multiplier_stress,
    verify_certificate_integrity,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
ENGINE_PATH = REPO_ROOT / "apex" / "fund" / "benchmark_certifier.py"
SPEC_PATH = REPO_ROOT / "docs" / "pending" / "BENCHMARK_CERTIFICATION_SPEC.md"

ALLOWED_STDLIB_IMPORTS = frozenset(
    {
        "__future__",
        "dataclasses",
        "datetime",
        "decimal",
        "hashlib",
        "json",
        "math",
        "statistics",
        "typing",
    }
)


def _full_crises(loss: float = 0.12) -> Dict[str, float]:
    return {cid: loss for cid in CANONICAL_CRISIS_SCENARIOS}


def _healthy_returns(n: int = 730, ann_return: float = 0.28, ann_vol: float = 0.11, seed: str = "healthy") -> List[float]:
    return list(
        bc._deterministic_preview_returns(
            seed,
            n,
            target_ann_return=ann_return,
            target_ann_vol=ann_vol,
            tail_shock_scale=0.6,
        )
    )


def _causal_ema_signal(xs):
    out, acc = [], 0.0
    for i, x in enumerate(xs):
        acc = x if i == 0 else 0.8 * acc + 0.2 * x
        out.append(acc)
    return out


def _make_healthy_input(**overrides) -> StrategyBenchmarkInput:
    # 4-year track record (1460 bars) with verified anti-overfit evidence so DSR >= 0.90
    # even after deflating across all N=320 firm trials (E[max SR_ann] ~= 2.65).
    kwargs = dict(
        strategy_id="test_alpha_stack",
        display_name="Test Alpha Stack",
        archetype="multi_sleeve",
        returns=tuple(_healthy_returns(n=1460, ann_return=0.36, ann_vol=0.10, seed="healthy_inst")),
        annual_turnover=36.5,
        base_fee_bp=4.5,
        half_spread_bp=1.5,
        base_slippage_bp=2.0,
        returns_are_net_of_base_costs=True,
        effective_adv_usd=1_000_000_000.0,
        asset_daily_vol=0.04,
        day_late_sharpe=1.8,
        crisis_drawdowns=_full_crises(0.10),
        effective_num_bets=5.0,
        max_pairwise_corr=0.20,
        btc_beta_abs=0.08,
        pbo=0.10,
        holdout_sharpe=1.7,
        trade_count=500,
        lookahead_shuffle_passed=True,
        future_perturbation_passed=True,
        arrival_latency_modeled=True,
        no_mid_fills_verified=True,
        purged_cv_embargo_verified=True,
        live_order_path_verified=True,
        idempotent_cloid_verified=True,
        reconciliation_verified=True,
        kill_switch_verified=True,
        reductions_never_blocked=True,
        paper_live_separation_verified=True,
        nan_inf_guard_verified=True,
        closed_bar_only_verified=True,
        schema_hash_verified=True,
        hash_chain_ledger_verified=True,
        deterministic_replay_verified=True,
        registry_trial_logged=True,
    )
    kwargs.update(overrides)
    return StrategyBenchmarkInput(**kwargs)


# --------------------------------------------------------------------------- 1. AST & Stdlib Purity
class TestStdlibPurityAndSafetyBoundaries:
    def test_ast_pure_stdlib_imports_only(self) -> None:
        assert ENGINE_PATH.is_file()
        assert SPEC_PATH.is_file()
        source = ENGINE_PATH.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(ENGINE_PATH))

        imported_roots = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported_roots.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom) and getattr(node, "module", None) != "apex.trials":
                assert node.level == 0, "No relative imports allowed in standalone pure-stdlib engine"
                assert node.module is not None
                imported_roots.add(node.module.split(".")[0])

        disallowed = imported_roots - ALLOWED_STDLIB_IMPORTS
        assert not disallowed, f"Disallowed imports found: {sorted(disallowed)}"
        assert imported_roots == ALLOWED_STDLIB_IMPORTS

    def test_no_network_io_wall_clock_or_unsafe_calls(self) -> None:
        source = ENGINE_PATH.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(ENGINE_PATH))
        forbidden_names = {"open", "eval", "exec", "__import__", "compile", "input"}
        forbidden_attrs = {"now", "utcnow", "today", "system", "popen", "urlopen", "request"}

        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                if isinstance(node.func, ast.Name):
                    assert node.func.id not in forbidden_names, f"Forbidden call: {node.func.id}"
                elif isinstance(node.func, ast.Attribute):
                    assert node.func.attr not in forbidden_attrs, f"Forbidden attr call: .{node.func.attr}()"

    def test_pillar_weights_exact_sum_and_execution_guard(self) -> None:
        assert len(PILLAR_ORDER) == 10
        assert set(PILLAR_WEIGHTS.keys()) == set(PILLAR_ORDER)
        assert sum(PILLAR_WEIGHTS.values()) == bc.Decimal("1.00")
        assert EXECUTION_MODE_GUARD == "PAPER_SHADOW_ONLY"


# --------------------------------------------------------------------------- 2. Almgren-Chriss AUM Capacity Scaling
class TestAumCapacityScaling:
    def test_monotonic_impact_and_sharpe_decay_across_tiers(self) -> None:
        inp = _make_healthy_input(
            annual_turnover=50.0,
            effective_adv_usd=500_000_000.0,
            asset_daily_vol=0.04,
            impact_y_temp=0.50,
            impact_y_perm=0.20,
        )
        res = compute_aum_capacity_curve(inp)
        assert [pt.aum_usd for pt in res.points] == list(DEFAULT_AUM_TIERS_USD)

        for prev, nxt in zip(res.points, res.points[1:]):
            assert isinstance(prev, CapacityPoint)
            assert nxt.daily_notional_usd > prev.daily_notional_usd
            assert nxt.participation_rate > prev.participation_rate
            assert nxt.temp_impact_bp > prev.temp_impact_bp
            assert nxt.perm_impact_bp > prev.perm_impact_bp
            assert nxt.impact_bp > prev.impact_bp
            assert nxt.annual_alpha_decay > prev.annual_alpha_decay
            assert nxt.sharpe_decay > prev.sharpe_decay
            assert nxt.net_sharpe < prev.net_sharpe

        # Verify exact Almgren-Chriss square-root scaling ratio: 100x AUM -> 10x market impact component
        pt_100k = res.points[0]
        pt_10m = res.points[2]
        assert pt_100k.aum_usd == 100_000.0
        assert pt_10m.aum_usd == 10_000_000.0
        impact_only_100k = pt_100k.impact_bp - inp.half_spread_bp
        impact_only_10m = pt_10m.impact_bp - inp.half_spread_bp
        assert math.isclose(impact_only_10m / impact_only_100k, 10.0, rel_tol=1e-9)

    def test_closed_form_breakeven_aum_hits_target_sharpe_exactly(self) -> None:
        inp = _make_healthy_input(
            annual_turnover=45.0,
            effective_adv_usd=400_000_000.0,
            asset_daily_vol=0.045,
            target_sharpe_breakeven=1.0,
        )
        res = compute_aum_capacity_curve(inp)
        assert res.breakeven_aum_usd > 0.0
        assert res.zero_alpha_aum_usd > res.breakeven_aum_usd

        # Re-evaluating the curve directly at breakeven_aum_usd must produce net_sharpe == 1.0
        check = compute_aum_capacity_curve(inp, aum_tiers_usd=(res.breakeven_aum_usd,))
        assert math.isclose(check.points[0].net_sharpe, 1.0, abs_tol=1e-5)

        # Re-evaluating at zero_alpha_aum_usd must produce net_sharpe == 0.0
        check_zero = compute_aum_capacity_curve(inp, aum_tiers_usd=(res.zero_alpha_aum_usd,))
        assert math.isclose(check_zero.points[0].net_sharpe, 0.0, abs_tol=1e-5)

    def test_breakeven_aum_zero_when_zero_impact_sharpe_below_target(self) -> None:
        weak_returns = _healthy_returns(365, ann_return=0.04, ann_vol=0.20, seed="weak_cap")
        res = compute_aum_capacity_curve(weak_returns, annual_turnover=30.0, effective_adv_usd=200_000_000.0, target_sharpe=1.0)
        assert res.breakeven_aum_usd == 0.0
        assert all(not pt.above_target_sharpe for pt in res.points)


# --------------------------------------------------------------------------- 3. Execution Cost Multiplier Stress (1x/1.5x/2x/3x)
class TestExecutionCostMultiplierStress:
    def test_monotonic_degradation_and_exact_breakeven_multiplier(self) -> None:
        inp = _make_healthy_input(
            annual_turnover=50.0,
            base_fee_bp=4.5,
            half_spread_bp=1.5,
            base_slippage_bp=2.0,
        )
        summary = run_cost_multiplier_stress(inp)
        assert [r.cost_multiplier for r in summary.results] == list(DEFAULT_COST_MULTIPLIERS)
        assert summary.baseline_oneway_cost_bp == 8.0

        for prev, nxt in zip(summary.results, summary.results[1:]):
            assert isinstance(prev, FeeStressResult)
            assert nxt.effective_oneway_cost_bp > prev.effective_oneway_cost_bp
            assert nxt.annual_cost_drag > prev.annual_cost_drag
            assert nxt.annual_net_return < prev.annual_net_return
            assert nxt.net_sharpe < prev.net_sharpe
            assert nxt.cagr < prev.cagr

        # Evaluating at cost_breakeven_mult must yield annual_net_return == 0.0 and net_sharpe == 0.0
        assert summary.cost_breakeven_mult > 3.0
        at_be = run_cost_multiplier_stress(inp, cost_multipliers=(summary.cost_breakeven_mult,))
        assert math.isclose(at_be.results[0].annual_net_return, 0.0, abs_tol=1e-5)
        assert math.isclose(at_be.results[0].net_sharpe, 0.0, abs_tol=1e-5)

    def test_gross_vs_net_return_flag_consistency(self) -> None:
        raw_gross = _healthy_returns(365, ann_return=0.25, ann_vol=0.10, seed="gross_check")
        turn = 36.5
        base_bp = 8.0  # 4.5 + 1.5 + 2.0
        bar_drag = (turn / 365.0) * (base_bp / 10_000.0)
        net_1x = [r - bar_drag for r in raw_gross]

        s_from_gross = run_cost_multiplier_stress(
            raw_gross,
            annual_turnover=turn,
            base_fee_bp=4.5,
            half_spread_bp=1.5,
            base_slippage_bp=2.0,
            returns_are_net_of_base_costs=False,
        )
        s_from_net = run_cost_multiplier_stress(
            net_1x,
            annual_turnover=turn,
            base_fee_bp=4.5,
            half_spread_bp=1.5,
            base_slippage_bp=2.0,
            returns_are_net_of_base_costs=True,
        )
        assert math.isclose(s_from_gross.cost_breakeven_mult, s_from_net.cost_breakeven_mult, abs_tol=1e-5)
        for a, b in zip(s_from_gross.results, s_from_net.results):
            assert math.isclose(a.net_sharpe, b.net_sharpe, abs_tol=1e-5)
            assert math.isclose(a.annual_net_return, b.annual_net_return, abs_tol=1e-5)


# --------------------------------------------------------------------------- 4. Tail Risk, Drawdown Duration, DSR & ENB
class TestTailRiskDsrAndEnb:
    def test_var_cvar_monotonicity_and_exact_drawdown_duration(self) -> None:
        # Explicit hand-verifiable equity trajectory:
        # E0=1.0 -> E1=1.10 (peak=1.10, dur=0)
        # -> E2=0.99 (dd=10%, dur=1) -> E3=1.0395 (dur=2) -> E4=1.06029 (dur=3)
        # -> E5=1.166319 (new peak, dur=0) -> E6=1.108003 (dur=1)
        seq = [0.10, -0.10, 0.05, 0.02, 0.10, -0.05]
        tm = compute_tail_metrics(seq, periods_per_year=365)
        assert tm.max_drawdown_duration_bars == 3
        assert math.isclose(tm.max_drawdown, 0.10, abs_tol=1e-6)
        assert tm.var_95 <= tm.cvar_95
        assert tm.var_99 <= tm.cvar_99
        assert tm.var_95 <= tm.var_99
        assert tm.cvar_95 <= tm.cvar_99
        assert tm.ulcer_index > 0.0
        assert tm.omega_ratio > 1.0

    def test_zero_variance_and_single_bar_edge_cases(self) -> None:
        tm_const = compute_tail_metrics([0.001] * 20)
        assert tm_const.annualized_volatility == 0.0
        assert tm_const.sharpe == 0.0
        assert tm_const.max_drawdown == 0.0
        assert tm_const.max_drawdown_duration_bars == 0
        assert tm_const.ulcer_index == 0.0
        assert math.isclose(tm_const.var_99, -0.001, abs_tol=1e-6)
        assert math.isclose(tm_const.cvar_99, -0.001, abs_tol=1e-6)
        assert json.dumps(tm_const.to_dict(), allow_nan=False)

        tm_one = compute_tail_metrics([-0.02])
        assert tm_one.n_observations == 1
        assert math.isclose(tm_one.var_99, 0.02, abs_tol=1e-6)
        assert math.isclose(tm_one.cvar_99, 0.02, abs_tol=1e-6)
        assert json.dumps(tm_one.to_dict(), allow_nan=False)

    def test_dsr_deflates_as_trial_count_increases(self) -> None:
        r = _healthy_returns(365, ann_return=0.22, ann_vol=0.12, seed="dsr_trials")
        d1 = compute_psr_dsr(r, n_trials=1)
        d50 = compute_psr_dsr(r, n_trials=50)
        d320 = compute_psr_dsr(r, n_trials=320)
        assert math.isclose(d1["dsr"], d1["psr"], abs_tol=1e-6)
        assert d1["dsr"] > d50["dsr"] >= d320["dsr"]
        assert d320["expected_max_sharpe_ann"] > d50["expected_max_sharpe_ann"] > 0.0

    def test_meucci_enb_independent_vs_collinear_sleeves(self) -> None:
        # 4 independent equal-variance sleeves -> ENB == 4.0
        cov_id = [[1.0 if i == j else 0.0 for j in range(4)] for i in range(4)]
        enb_indep = compute_effective_num_bets([0.25, 0.25, 0.25, 0.25], cov_id)
        assert math.isclose(enb_indep, 4.0, abs_tol=1e-4)

        # 4 perfectly correlated sleeves (rank 1) -> ENB == 1.0
        cov_rank1 = [[1.0] * 4 for _ in range(4)]
        enb_collinear = compute_effective_num_bets([0.25, 0.25, 0.25, 0.25], cov_rank1)
        assert math.isclose(enb_collinear, 1.0, abs_tol=1e-4)

        # Single-sleeve concentration on independent sleeves -> ENB == 1.0
        enb_single = compute_effective_num_bets([1.0, 0.0, 0.0, 0.0], cov_id)
        assert math.isclose(enb_single, 1.0, abs_tol=1e-4)

        # Continuity near identity: tiny positive correlation must NOT collapse ENB to 1.0
        cov_near_id = [[1.0 if i == j else 0.01 for j in range(4)] for i in range(4)]
        enb_near = compute_effective_num_bets([0.25, 0.25, 0.25, 0.25], cov_near_id)
        assert enb_near > 3.98

        # From raw independent sleeve returns mapping (zero shared tail shock)
        s1 = bc._deterministic_preview_returns("ortho_a", 300, target_ann_return=0.20, target_ann_vol=0.10)
        s2 = bc._deterministic_preview_returns("ortho_b", 300, target_ann_return=0.20, target_ann_vol=0.10)
        s3 = bc._deterministic_preview_returns("ortho_c", 300, target_ann_return=0.20, target_ann_vol=0.10)
        ortho = compute_sleeve_orthogonality({"a": s1, "b": s2, "c": s3})
        assert 2.8 <= ortho["effective_num_bets"] <= 3.0
        assert 0.0 <= ortho["max_pairwise_corr"] <= 0.25

    def test_causal_invariance_helper_catches_lookahead(self) -> None:
        series = [0.01 * ((i % 7) - 3) for i in range(40)]

        def causal_ma(xs):
            out = []
            acc = 0.0
            for idx, v in enumerate(xs):
                acc += v
                out.append(acc / (idx + 1))
            return out

        def leaky_centered(xs):
            total = sum(xs) / len(xs)
            return [v - total for v in xs]

        assert check_causal_invariance(causal_ma, series, split_index=20) is True
        assert check_causal_invariance(leaky_centered, series, split_index=20) is False


# --------------------------------------------------------------------------- 5. Fail-Closed Institutional Gating
class TestFailClosedCertificationGating:
    def test_lookahead_failure_forces_hard_fail_even_with_sharpe_over_5(self) -> None:
        # Synthetic Sharpe > 5.0 series
        super_returns = _healthy_returns(730, ann_return=0.65, ann_vol=0.10, seed="sharpe_5")
        inp = _make_healthy_input(
            returns=tuple(super_returns),
            lookahead_shuffle_passed=False,
        )
        rep = certify_strategy_or_stack(inp)
        assert rep.tail_metrics.sharpe > 5.0
        assert rep.verdict == "FAIL"
        assert rep.grade == "F"
        assert any("Lookahead" in r for r in rep.hard_fail_reasons)
        p1 = next(p for p in rep.pillar_scores if p.pillar_id == "causal_integrity")
        assert p1.score == 0.0
        assert p1.hard_fail is True

    def test_nan_and_inf_rejected_fail_closed(self) -> None:
        base = _healthy_returns(50)
        for bad in (float("nan"), float("inf"), float("-inf")):
            corrupted = list(base)
            corrupted[10] = bad
            with pytest.raises(ValueError, match="finite"):
                StrategyBenchmarkInput(strategy_id="bad_ret", returns=tuple(corrupted))
            with pytest.raises(ValueError, match="finite"):
                compute_tail_metrics(corrupted)
            with pytest.raises(ValueError, match="finite"):
                compute_aum_capacity_curve(corrupted)
            with pytest.raises(ValueError, match="finite"):
                run_cost_multiplier_stress(corrupted)

        with pytest.raises(ValueError, match="finite"):
            _make_healthy_input(annual_turnover=float("nan"))
        with pytest.raises(ValueError, match="finite"):
            _make_healthy_input(pbo=float("inf"))
        with pytest.raises(ValueError, match="finite"):
            _make_healthy_input(day_late_sharpe=float("nan"))
        with pytest.raises(ValueError, match="finite"):
            _make_healthy_input(crisis_drawdowns={"black_thursday_2020": float("nan")})

    def test_unverified_live_order_path_or_non_paper_mode_forces_hard_fail(self) -> None:
        rep_unverified = certify_strategy_or_stack(_make_healthy_input(live_order_path_verified=False))
        assert rep_unverified.verdict == "FAIL"
        assert rep_unverified.grade == "F"
        assert any("live-order path" in r for r in rep_unverified.hard_fail_reasons)

        rep_live_mode = certify_strategy_or_stack(_make_healthy_input(execution_mode="LIVE_MAINNET"))
        assert rep_live_mode.verdict == "FAIL"
        assert rep_live_mode.grade == "F"
        assert any("PAPER_SHADOW_ONLY" in r for r in rep_live_mode.hard_fail_reasons)

        rep_no_kill = certify_strategy_or_stack(_make_healthy_input(kill_switch_verified=False))
        assert rep_no_kill.verdict == "FAIL"

        rep_blocked_red = certify_strategy_or_stack(_make_healthy_input(reductions_never_blocked=False))
        assert rep_blocked_red.verdict == "FAIL"

    def test_2x_cost_negative_return_forces_hard_fail(self) -> None:
        # High turnover + modest 1x net return -> positive at 1x, strongly negative at 2x cost!
        fragile_returns = _healthy_returns(500, ann_return=0.06, ann_vol=0.06, seed="cost_fragile")
        inp = _make_healthy_input(
            returns=tuple(fragile_returns),
            annual_turnover=200.0,  # 200 * 8 bp = 16% annual baseline cost -> +16% extra drag at 2x!
            base_fee_bp=4.5,
            half_spread_bp=1.5,
            base_slippage_bp=2.0,
            returns_are_net_of_base_costs=True,
        )
        rep = certify_strategy_or_stack(inp)
        s1 = next(x for x in rep.fee_stress if abs(x.cost_multiplier - 1.0) <= 1e-9)
        s2 = next(x for x in rep.fee_stress if abs(x.cost_multiplier - 2.0) <= 1e-9)
        assert s1.annual_net_return > 0.0
        assert s2.annual_net_return < 0.0
        assert rep.verdict == "FAIL"
        assert rep.grade == "F"
        assert any("2.0x execution cost stress" in r for r in rep.hard_fail_reasons)

    def test_high_sharpe_unproven_triggers_skepticism_cap_or_fail(self) -> None:
        # Sharpe ~4.5 on short series with high PBO -> High-Sharpe-is-a-Bug skepticism triggers!
        shiny = _healthy_returns(180, ann_return=0.45, ann_vol=0.10, seed="too_good_to_be_true")
        inp_cond = _make_healthy_input(
            returns=tuple(shiny),
            pbo=0.35,  # > 0.25 cap, <= 0.50 fail
            holdout_sharpe=None,
        )
        rep_cond = certify_strategy_or_stack(inp_cond)
        assert rep_cond.high_sharpe_skepticism_triggered is True
        assert rep_cond.verdict in ("CONDITIONAL", "FAIL")

        inp_fail = _make_healthy_input(
            returns=tuple(shiny),
            pbo=0.65,  # > 0.50 -> hard fail on unproven high Sharpe
            holdout_sharpe=None,
        )
        rep_fail = certify_strategy_or_stack(inp_fail)
        assert rep_fail.high_sharpe_skepticism_triggered is True
        assert rep_fail.verdict == "FAIL"

    def test_stale_data_triggers_conditional_and_severe_stale_triggers_fail(self) -> None:
        rep_stale = certify_strategy_or_stack(_make_healthy_input(data_age_hours=60.0, max_data_age_hours=48.0))
        assert rep_stale.verdict == "CONDITIONAL"
        assert any("Stale data" in r for r in rep_stale.conditional_cap_reasons)

        rep_ancient = certify_strategy_or_stack(_make_healthy_input(data_age_hours=120.0, max_data_age_hours=48.0))
        assert rep_ancient.verdict == "FAIL"
        assert any("Severely stale data" in r for r in rep_ancient.hard_fail_reasons)

    def test_crisis_coverage_and_insolvency_gating(self) -> None:
        # Missing canonical crises -> CONDITIONAL cap
        partial = {cid: 0.08 for cid in CANONICAL_CRISIS_SCENARIOS[:5]}
        rep_partial = certify_strategy_or_stack(_make_healthy_input(crisis_drawdowns=partial))
        assert rep_partial.verdict == "CONDITIONAL"
        assert any("Incomplete 7-crisis" in r for r in rep_partial.conditional_cap_reasons)

        # 2 insolvencies (>= 50% drawdown) -> hard FAIL
        broken = _full_crises(0.10)
        broken["black_thursday_2020"] = 0.60
        broken["ftx_venue_insolvency_2022"] = 0.75
        rep_broken = certify_strategy_or_stack(_make_healthy_input(crisis_drawdowns=broken))
        assert rep_broken.verdict == "FAIL"
        assert any("historical crisis" in r for r in rep_broken.hard_fail_reasons)

    def test_no_mid_fills_unverified_caps_at_conditional(self) -> None:
        rep = certify_strategy_or_stack(_make_healthy_input(no_mid_fills_verified=False))
        assert rep.verdict == "CONDITIONAL"
        assert any("no-mid-fills" in r for r in rep.conditional_cap_reasons)

    def test_healthy_institutional_strategy_certifies_cleanly(self) -> None:
        # W62 F7: a clean certificate needs a COMPUTED PBO (CSCV over the candidate set the strategy was selected
        # from) and a positive forward paper-run Sharpe; a caller-attested PBO alone now only caps the verdict.
        base = _make_healthy_input()
        assert certify_strategy_or_stack(base).verdict == "CONDITIONAL"
        cands = {"selected": base.returns}
        for k in range(5):
            weak = _healthy_returns(n=1460, ann_return=0.05, ann_vol=0.10, seed=f"healthy_cand_{k}")
            cands[f"variant_{k}"] = tuple(r * 0.5 - 0.0003 for r in weak)
        # W66 (R-197): the caller's causal and no-mid-fill attestations alone only cap the verdict ...
        attested = certify_strategy_or_stack(_make_healthy_input(candidate_returns=cands, forward_sharpe=1.2))
        assert attested.verdict == "CONDITIONAL"
        assert any("causal tests are caller-attested" in r for r in attested.conditional_cap_reasons)
        assert any("no_mid_fills_verified is caller-attested" in r for r in attested.conditional_cap_reasons)
        # ... the certifier's own checks lift it: it runs the causal test and charges the costs on gross returns
        inp = _make_healthy_input(
            candidate_returns=cands, forward_sharpe=1.2, returns_are_net_of_base_costs=False,
            signal_fn=_causal_ema_signal, signal_series=tuple(100.0 + math.sin(i / 4.0) + 0.02 * i for i in range(120)),
        )
        rep = certify_strategy_or_stack(inp)
        assert isinstance(rep, CertificationReport)
        assert len(rep.pillar_scores) == 10
        assert all(isinstance(p, PillarScore) for p in rep.pillar_scores)
        assert rep.dsr >= 0.90
        assert rep.verdict == "CERTIFIED_INSTITUTIONAL"
        assert rep.grade in ("A+", "A", "A-")
        assert rep.composite_score >= 85.0
        assert not rep.hard_fail_reasons
        assert not rep.conditional_cap_reasons
        assert rep.pbo_source == "COMPUTED_CSCV" and rep.purged_cv_source == "COMPUTED_PURGED_WALK_FORWARD"


# --------------------------------------------------------------------------- 6. SHA-256 Determinism, Tamper Detection & Strict RFC-8259 JSON
class TestCertificateCryptographyAndDashboard:
    def test_sha256_determinism_and_tamper_detection(self) -> None:
        inp = _make_healthy_input()
        rep1 = certify_strategy_or_stack(inp, certified_at_utc="2026-11-22T00:00:00Z")
        rep2 = certify_strategy_or_stack(inp, certified_at_utc="2026-11-22T00:00:00Z")

        assert len(rep1.certificate_sha256) == 64
        assert rep1.certificate_sha256 == rep2.certificate_sha256
        assert rep1.to_json() == rep2.to_json()

        ok, msg = verify_certificate_integrity(rep1)
        assert ok is True
        assert msg == "OK"

        # Tampering with ANY field invalidates the certificate immediately
        raw_dict = rep1.to_dict()
        ok_dict, _ = verify_certificate_integrity(raw_dict)
        assert ok_dict is True

        for field_name, bad_val in (
            ("verdict", "CERTIFIED_INSTITUTIONAL_FAKE"),
            ("composite_score", round(raw_dict["composite_score"] + 0.0001, 4)),
            ("breakeven_aum_usd", raw_dict["breakeven_aum_usd"] + 1.0),
            ("strategy_id", "renamed_stack"),
        ):
            tampered = copy.deepcopy(raw_dict)
            tampered[field_name] = bad_val
            valid, reason = verify_certificate_integrity(tampered)
            assert valid is False, f"Tampering {field_name} went undetected"
            assert "mismatch" in reason.lower()

        # Tampering nested pillar score also fails integrity check
        tampered_nested = copy.deepcopy(raw_dict)
        tampered_nested["pillar_scores"][0]["score"] = 99.99
        valid_nested, _ = verify_certificate_integrity(tampered_nested)
        assert valid_nested is False

        # Malformed hash fails closed
        bad_hash = copy.deepcopy(raw_dict)
        bad_hash["certificate_sha256"] = "not-a-valid-sha256"
        valid_bad, _ = verify_certificate_integrity(bad_hash)
        assert valid_bad is False

    def test_strict_rfc8259_json_serialization(self) -> None:
        rep = certify_strategy_or_stack(_make_healthy_input())
        serialized = json.dumps(rep.to_dict(), allow_nan=False, sort_keys=True)
        parsed = json.loads(serialized)
        assert parsed["certificate_sha256"] == rep.certificate_sha256
        assert verify_certificate_integrity(parsed) == (True, "OK")

        # Direct fingerprint helper rejects NaN payloads fail-closed
        with pytest.raises(ValueError):
            compute_certificate_fingerprint({"bad": float("nan")})

    def test_dashboard_payload_flagship_stacks_honest_preview(self) -> None:
        payload1 = build_benchmark_dashboard_payload()
        payload2 = build_benchmark_dashboard_payload()

        assert payload1 == payload2
        assert payload1["mode"] == PREVIEW_MODE_TAG
        assert payload1["execution_guard"] == EXECUTION_MODE_GUARD
        assert payload1["is_live_data"] is False
        assert payload1["live_claims"] is False
        assert "OFFLINE_CERTIFICATION_PREVIEW" in payload1["disclaimer"]
        assert "ZERO live" in payload1["disclaimer"]
        assert payload1["stack_ids"] == list(FLAGSHIP_STACK_IDS)
        assert payload1["stack_count"] == 5

        # Strict RFC-8259 JSON round-trip
        encoded = json.dumps(payload1, allow_nan=False, sort_keys=True)
        decoded = json.loads(encoded)
        assert decoded["payload_sha256"] == payload1["payload_sha256"]

        # Verify payload-level SHA-256 seal
        body_no_hash = {k: v for k, v in decoded.items() if k != "payload_sha256"}
        assert compute_certificate_fingerprint(body_no_hash) == decoded["payload_sha256"]

        # Verify every flagship stack entry
        for stack in decoded["stacks"]:
            assert stack["data_provenance"] == PREVIEW_MODE_TAG
            assert stack["execution_mode"] == EXECUTION_MODE_GUARD
            assert stack["live_verified"] is False
            assert len(stack["pillar_scores"]) == 10
            assert len(stack["capacity_curve"]) == 5
            assert len(stack["fee_stress"]) == 4
            assert verify_certificate_integrity(stack["certificate_report"]) == (True, "OK")

            # Verify monotonic AUM decay & cost stress degradation on every flagship stack
            cap_sharpes = [pt["net_sharpe"] for pt in stack["capacity_curve"]]
            assert all(a > b for a, b in zip(cap_sharpes, cap_sharpes[1:]))
            stress_sharpes = [fs["net_sharpe"] for fs in stack["fee_stress"]]
            assert all(a > b for a, b in zip(stress_sharpes, stress_sharpes[1:]))
