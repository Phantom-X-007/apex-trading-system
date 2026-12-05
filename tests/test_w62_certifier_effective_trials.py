"""W62 F1/F7/F11: effective-N DSR, hard statistical gates, honest previews and a stronger causal check.

Pure offline tests of apex/fund/benchmark_certifier.py (Lane A, PAPER_SHADOW_ONLY). No sealed holdout data is read.
"""
from __future__ import annotations

import math
import random
import statistics
from dataclasses import replace
from typing import List, Sequence

import pytest

import apex.fund.benchmark_certifier as BC
from apex.trials import REGISTRY_TRIALS

ATTESTATION_FIELDS = (
    "lookahead_shuffle_passed", "future_perturbation_passed", "arrival_latency_modeled", "no_mid_fills_verified",
    "purged_cv_embargo_verified", "live_order_path_verified", "idempotent_cloid_verified", "reconciliation_verified",
    "kill_switch_verified", "reductions_never_blocked", "paper_live_separation_verified", "nan_inf_guard_verified",
    "closed_bar_only_verified", "schema_hash_verified", "hash_chain_ledger_verified", "deterministic_replay_verified",
    "registry_trial_logged",
)


def _exact_sharpe_returns(n: int, ann_sharpe: float, ann_vol: float = 0.10, seed: int = 7, ppy: int = 365) -> List[float]:
    """Daily returns whose sample annualised Sharpe is exactly `ann_sharpe` (standardised Gaussian draws)."""
    rng = random.Random(seed)
    z = [rng.gauss(0.0, 1.0) for _ in range(n)]
    m, s = statistics.mean(z), statistics.stdev(z)
    sd = ann_vol / math.sqrt(ppy)
    mu = ann_sharpe * ann_vol / ppy
    return [mu + sd * (x - m) / s for x in z]


def _equicorr(m: int, rho: float) -> List[List[float]]:
    return [[1.0 if i == j else rho for j in range(m)] for i in range(m)]


def _even_families(n_fam: int, per_fam: int, rho: float) -> dict:
    return {f"family_{i:02d}": {"trials": per_fam, "avg_corr": rho} for i in range(n_fam)}


def _correlated_trials(selected: Sequence[float], *, n_fam: int, per_fam: int, rho: float, seed: int) -> dict:
    """n_fam families of per_fam registered trials, pairwise correlation ~rho inside a family and ~0 across.
    Family 0 is built around the selected series, which is included verbatim as trial f00_00."""
    rng = random.Random(seed)
    n = len(selected)
    sd = statistics.pstdev(selected)
    a, b = math.sqrt(rho), math.sqrt(1.0 - rho)
    trials = {}
    for f in range(n_fam):
        base = list(selected) if f == 0 else [rng.gauss(0.0, sd) for _ in range(n)]
        for k in range(per_fam):
            if f == 0 and k == 0:
                trials["f00_00"] = tuple(selected)
            else:
                trials[f"f{f:02d}_{k:02d}"] = tuple(a * x + b * rng.gauss(0.0, sd) for x in base)
    return trials


# --------------------------------------------------------------------------- effective-N formulas on known structures
class TestEffectiveTrialsFormulas:
    @pytest.mark.parametrize(
        "m, rho, expected",
        [(10, 0.0, 10.0), (10, 1.0, 1.0), (10, 0.5, 5.5), (40, 0.6, 16.6), (1, 0.3, 1.0), (10, -0.4, 10.0)],
    )
    def test_avg_corr_formula(self, m: int, rho: float, expected: float) -> None:
        # Bailey & Lopez de Prado (2014): N = rho + (1 - rho) M; anti-correlation never counts above M
        assert BC.effective_trials_avg_corr(m, rho) == pytest.approx(expected, abs=1e-12)

    @pytest.mark.parametrize("bad", [1.5, -1.01, float("nan"), float("inf")])
    def test_avg_corr_rejects_out_of_range(self, bad: float) -> None:
        with pytest.raises(ValueError):
            BC.effective_trials_avg_corr(10, bad)

    def test_eigen_identity_and_all_ones(self) -> None:
        assert BC.effective_trials_eigen(_equicorr(6, 0.0)) == pytest.approx(6.0, abs=1e-9)
        assert BC.effective_trials_eigen(_equicorr(6, 1.0)) == pytest.approx(1.0, abs=1e-9)
        assert BC.effective_trials_eigen([[1.0]]) == 1.0

    @pytest.mark.parametrize("m, rho", [(6, 0.5), (12, 0.3), (5, 0.9)])
    def test_eigen_equicorrelated_closed_form(self, m: int, rho: float) -> None:
        # eigenvalues 1+(M-1)rho once and 1-rho (M-1) times -> Var(ddof=1) = M rho^2 -> N = 1 + (M-1)(1 - rho^2)
        assert BC.effective_trials_eigen(_equicorr(m, rho)) == pytest.approx(1.0 + (m - 1) * (1.0 - rho * rho), abs=1e-7)

    def test_eigen_rejects_malformed_matrices(self) -> None:
        with pytest.raises(ValueError):
            BC.effective_trials_eigen([[1.0, 0.2], [0.3, 1.0]])  # asymmetric
        with pytest.raises(ValueError):
            BC.effective_trials_eigen([[0.9, 0.2], [0.2, 1.0]])  # diagonal != 1
        with pytest.raises(ValueError):
            BC.effective_trials_eigen([[1.0, 0.2, 0.1], [0.2, 1.0]])  # not square
        with pytest.raises(ValueError):
            BC.effective_trials_eigen([])

    def test_families_are_summed_independently(self) -> None:
        # two perfectly redundant families of 3 -> 2 independent trials, plus one independent family of 4
        info = BC.compute_effective_trials(
            {"trend": {"corr_matrix": _equicorr(3, 1.0)}, "carry": {"corr_matrix": _equicorr(3, 1.0)},
             "fade": {"trials": 4, "avg_corr": 0.0}},
            n_trials_raw=10,
        )
        assert info["n_trials_raw"] == 10
        assert info["n_trials_effective"] == pytest.approx(6.0, abs=1e-9)
        assert {r["family"]: r["method"] for r in info["families"]} == {
            "carry": "nyholt_eigen", "fade": "avg_pairwise_corr", "trend": "nyholt_eigen"}

    def test_effective_n_never_below_family_count_nor_above_raw(self) -> None:
        info = BC.compute_effective_trials(_even_families(8, 40, 1.0), n_trials_raw=320)
        assert info["n_trials_effective"] == pytest.approx(8.0)
        info = BC.compute_effective_trials(_even_families(8, 40, 0.0), n_trials_raw=320)
        assert info["n_trials_effective"] == pytest.approx(320.0)


# --------------------------------------------------------------------------- families must account for the registry
class TestFamiliesMustSumToRegistry:
    def test_registry_partition_accepted(self) -> None:
        assert REGISTRY_TRIALS % 40 == 0  # the fixture below partitions the registry exactly
        fams = _even_families(REGISTRY_TRIALS // 40, 40, 0.6)
        info = BC.compute_effective_trials(fams, n_trials_raw=REGISTRY_TRIALS)
        assert sum(r["trials"] for r in info["families"]) == REGISTRY_TRIALS
        assert info["n_trials_effective"] == pytest.approx((REGISTRY_TRIALS // 40) * 16.6)

    @pytest.mark.parametrize("delta", [-1, +1, None])
    def test_families_that_drop_or_add_trials_are_rejected(self, delta) -> None:
        fams = _even_families(REGISTRY_TRIALS // 40, 40, 0.6)
        if delta is None:
            del fams["family_00"]  # a whole family left out
        else:
            fams["family_00"] = {"trials": 40 + delta, "avg_corr": 0.6}
        with pytest.raises(ValueError, match="every trial must be in a family"):
            BC.compute_effective_trials(fams, n_trials_raw=REGISTRY_TRIALS)

    def test_input_construction_fails_closed_on_partial_trials(self) -> None:
        rets = _exact_sharpe_returns(200, 2.0)
        rng = random.Random(3)
        trials = {f"t{i:03d}": tuple(rng.gauss(0.0, 0.005) for _ in range(200)) for i in range(REGISTRY_TRIALS - 2)}
        trials["selected"] = tuple(rets)
        with pytest.raises(ValueError, match="every trial must be in a family"):
            BC.StrategyBenchmarkInput(strategy_id="x", returns=rets, registered_trial_returns=trials)

    def test_caller_labelled_families_are_refused(self) -> None:
        # W66 (R-197): one claimed family at correlation 1 used to deflate by N = 1; labels are no longer accepted
        rets = _exact_sharpe_returns(1095, 2.0)
        with pytest.raises(ValueError, match="trial_families are refused"):
            BC.StrategyBenchmarkInput(strategy_id="x", returns=rets, trial_families=_even_families(8, 40, 0.6))

    @pytest.mark.parametrize(
        "spec",
        [{"trials": 40}, {"trials": 40, "avg_corr": 0.5, "corr_matrix": _equicorr(40, 0.5)}, {"avg_corr": 0.5}],
    )
    def test_family_spec_needs_exactly_one_measure(self, spec: dict) -> None:
        with pytest.raises(ValueError):
            BC.compute_effective_trials({"only": spec}, n_trials_raw=40)

    def test_corr_matrix_size_must_match_declared_trials(self) -> None:
        with pytest.raises(ValueError, match="disagrees"):
            BC.compute_effective_trials({"f": {"trials": 5, "corr_matrix": _equicorr(4, 0.2)}}, n_trials_raw=5)


# --------------------------------------------------------------------------- DSR at raw vs effective N
class TestDeflatedSharpeEffectiveN:
    def test_without_effective_n_the_output_is_unchanged(self) -> None:
        rets = _exact_sharpe_returns(1095, 2.0)
        out = BC.compute_psr_dsr(rets, n_trials=320)
        assert set(out) == {"psr", "dsr", "expected_max_sharpe_period", "expected_max_sharpe_ann"}
        assert BC.compute_psr_dsr(rets, n_trials=320, n_trials_effective=320.0)["dsr"] == out["dsr"]

    def test_true_sharpe_two_over_three_years(self) -> None:
        rets = _exact_sharpe_returns(1095, 2.0)
        raw = BC.compute_psr_dsr(rets, n_trials=320)
        assert raw["expected_max_sharpe_ann"] == pytest.approx(2.653, abs=1e-3)
        assert raw["dsr"] < 0.20  # deflated as if all 320 trials were independent
        prev = raw["dsr"]
        for neff in (132.8, 40.0, 20.0, 10.0):
            out = BC.compute_psr_dsr(rets, n_trials=320, n_trials_effective=neff)
            assert out["dsr_raw_n"] == raw["dsr"] and out["n_trials_raw"] == 320
            assert out["dsr_effective_n"] == out["dsr"] and out["dsr"] > prev
            assert out["expected_max_sharpe_ann_raw_n"] == raw["expected_max_sharpe_ann"]
            prev = out["dsr"]
        # one independent trial: the deflation vanishes and DSR equals PSR
        one = BC.compute_psr_dsr(rets, n_trials=320, n_trials_effective=1.0)
        assert one["dsr"] == pytest.approx(one["psr"], abs=1e-9)

    @pytest.mark.parametrize("bad", [0.5, 320.5, float("nan")])
    def test_effective_n_out_of_range_rejected(self, bad: float) -> None:
        with pytest.raises(ValueError):
            BC.compute_psr_dsr(_exact_sharpe_returns(200, 1.0), n_trials=320, n_trials_effective=bad)

    def test_report_shows_raw_and_effective_n(self) -> None:
        rets = _exact_sharpe_returns(400, 2.0)
        rep = BC.certify_strategy_or_stack(BC.StrategyBenchmarkInput(strategy_id="raw", returns=rets))
        assert rep.effective_n_method == BC.EFFECTIVE_N_METHOD_RAW
        assert rep.n_trials_raw == 320 and rep.n_trials_effective == pytest.approx(320.0)
        assert rep.verdict == "FAIL" and any("below the 0.90 gate" in r for r in rep.hard_fail_reasons)

        # 8 measured families of 40 trials (the selected one in family 0); the certifier builds the families itself
        trials = _correlated_trials(rets, n_fam=8, per_fam=40, rho=0.6, seed=21)
        rep2 = BC.certify_strategy_or_stack(BC.StrategyBenchmarkInput(strategy_id="eff", returns=rets, registered_trial_returns=trials))
        payload = rep2.to_dict()
        assert payload["effective_n_method"] == BC.EFFECTIVE_N_METHOD_MEASURED
        assert payload["n_trials_raw"] == 320 and 8.0 <= payload["n_trials_effective"] < 320.0
        assert payload["dsr_raw_n"] == pytest.approx(rep.dsr, abs=1e-6)
        assert payload["dsr_effective_n"] > payload["dsr_raw_n"]
        assert payload["dsr_gate"] == BC.DSR_GATE
        p7 = next(p for p in rep2.pillar_scores if p.pillar_id == "dsr_pbo_discipline")
        assert p7.metrics["effective_n_family_count"] == 8 and len(p7.metrics["effective_n_families"]) == 8
        assert p7.metrics["dsr_raw_n"] == payload["dsr_raw_n"]
        ok, _ = BC.verify_certificate_integrity(payload)
        assert ok is True


# --------------------------------------------------------------------------- hard statistical gates (F7)
def _strong_input(**overrides) -> BC.StrategyBenchmarkInput:
    """A Sharpe-3.6, 4-year record that clears the DSR gate even at the raw registry N (W66: n_trials can no longer
    be declared below REGISTRY_TRIALS), so the other gates are isolated."""
    kw = dict(strategy_id="gate_probe", returns=_exact_sharpe_returns(1460, 3.6), pbo=0.10,
              holdout_sharpe=1.5, forward_sharpe=1.0)
    kw.update(overrides)
    return BC.StrategyBenchmarkInput(**kw)


class TestHardStatisticalGates:
    def test_probe_itself_is_not_hard_failed(self) -> None:
        rep = BC.certify_strategy_or_stack(_strong_input())
        assert rep.dsr >= BC.DSR_GATE and not rep.hard_fail_reasons

    @pytest.mark.parametrize(
        "overrides, needle",
        [
            ({"pbo": 0.51}, "PBO=0.510 > 0.50"),
            ({"holdout_sharpe": 0.49}, "holdout survival gate"),
            ({"forward_sharpe": 0.0}, "Forward paper-run Sharpe"),
            ({"forward_sharpe": -0.3}, "Forward paper-run Sharpe"),
            ({"returns": _exact_sharpe_returns(1460, 2.0)}, "below the 0.90 gate"),
        ],
    )
    def test_each_gate_is_a_hard_fail(self, overrides: dict, needle: str) -> None:
        rep = BC.certify_strategy_or_stack(_strong_input(**overrides))
        assert rep.verdict == "FAIL"
        assert any(needle in r for r in rep.hard_fail_reasons), rep.hard_fail_reasons

    def test_caller_values_only_cap(self) -> None:
        # caller-attested PBO / missing forward run can never certify: they cap at CONDITIONAL
        rep = BC.certify_strategy_or_stack(_strong_input())
        assert rep.verdict != "CERTIFIED_INSTITUTIONAL" and rep.pbo_source == "CALLER_ATTESTED"
        assert any("pbo is caller-supplied" in r for r in rep.conditional_cap_reasons)
        rep = BC.certify_strategy_or_stack(_strong_input(forward_sharpe=None))
        assert any("forward paper-run Sharpe not supplied" in r for r in rep.conditional_cap_reasons)

    def test_computed_pbo_overrides_a_flattering_caller_value(self) -> None:
        # the "selected" series is no better than its siblings (all pure noise): the computed PBO is used
        rng = random.Random(11)
        n = 240
        cands = {f"c{k}": tuple(rng.gauss(0.0, 0.01) for _ in range(n)) for k in range(6)}
        rep = BC.certify_strategy_or_stack(
            _strong_input(returns=cands["c0"], candidate_returns=cands, pbo=0.01))
        assert rep.pbo_source == "COMPUTED_CSCV"
        assert rep.pbo != pytest.approx(0.01)
        assert any("disagrees with computed CSCV PBO" in w for w in rep.warnings)

    def test_candidate_set_must_contain_the_selected_series(self) -> None:
        rets = _exact_sharpe_returns(240, 2.0)
        with pytest.raises(ValueError, match="selected strategy"):
            _strong_input(returns=rets, candidate_returns={"a": tuple(r * 0.5 for r in rets), "b": tuple(r * 0.3 for r in rets)})

    def test_computed_purged_walk_forward_overrides_attestation(self) -> None:
        losing = _exact_sharpe_returns(400, -1.0, seed=3)
        rep = BC.certify_strategy_or_stack(_strong_input(returns=losing, purged_cv_embargo_verified=True))
        assert rep.purged_cv_source == "COMPUTED_PURGED_WALK_FORWARD"
        p7 = next(p for p in rep.pillar_scores if p.pillar_id == "dsr_pbo_discipline")
        assert p7.metrics["purged_cv_embargo_verified"] is False

    def test_short_record_purged_cv_attestation_only_caps(self) -> None:
        rep = BC.certify_strategy_or_stack(_strong_input(returns=_exact_sharpe_returns(40, 2.0), purged_cv_embargo_verified=True))
        assert rep.purged_cv_source == "CALLER_ATTESTED"
        assert any("purged CV is caller-attested" in r for r in rep.conditional_cap_reasons)


# --------------------------------------------------------------------------- previews never print a grade (F7)
class TestSyntheticPreviewsNeverGraded:
    def test_preview_inputs_attest_nothing(self) -> None:
        inputs = BC._flagship_preview_inputs("2026-11-22T00:00:00Z")
        assert len(inputs) == 5
        for inp in inputs:
            assert inp.is_synthetic_preview is True
            for name in ATTESTATION_FIELDS:
                assert getattr(inp, name) is not True, (inp.strategy_id, name)

    def test_dashboard_prints_no_grade_or_certified_verdict(self) -> None:
        payload = BC.build_benchmark_dashboard_payload()
        rows = list(payload["stacks"]) + list(payload["summary_table"])
        assert len(payload["stacks"]) == 5 and len(payload["summary_table"]) == 5
        for row in rows:
            assert row["verdict"] == BC.PREVIEW_SYNTHETIC_VERDICT
            assert row["grade"] == BC.PREVIEW_SYNTHETIC_GRADE
        for st in payload["stacks"]:
            cert = st["certificate_report"]
            assert cert["is_synthetic_preview"] is True and cert["grade"] == "PREVIEW"
            assert not cert["verdict"].startswith("CERTIFIED")

    def test_flag_overrides_even_a_strong_record(self) -> None:
        rep = BC.certify_strategy_or_stack(replace(_strong_input(), is_synthetic_preview=True))
        assert (rep.verdict, rep.grade) == ("PREVIEW_SYNTHETIC", "PREVIEW")
        assert any(w.startswith("PREVIEW_SYNTHETIC") for w in rep.warnings)


# --------------------------------------------------------------------------- causal check negative controls (F11)
def _causal_ema(xs: Sequence[float]) -> List[float]:
    out: List[float] = []
    acc = 0.0
    for i, x in enumerate(xs):
        acc = x if i == 0 else 0.8 * acc + 0.2 * x
        out.append(acc)
    return out


def _peek_next_sign(xs: Sequence[float]) -> List[float]:
    # the classic leak: "go long if tomorrow closes higher"
    return [1.0 if i + 1 < len(xs) and xs[i + 1] > xs[i] else 0.0 for i in range(len(xs))]


def _future_max_normalised(xs: Sequence[float]) -> List[float]:
    hi = max(abs(v) for v in xs) or 1.0
    return [x / hi for x in xs]


def _peek_last_bar(xs: Sequence[float]) -> List[float]:
    return [1.0 if xs[-1] > xs[0] else -1.0 for _ in xs]


def _centered_ma(xs: Sequence[float]) -> List[float]:
    n = len(xs)
    return [sum(xs[max(0, i - 2): min(n, i + 3)]) / len(xs[max(0, i - 2): min(n, i + 3)]) for i in range(n)]


def _peek_full_length(xs: Sequence[float]) -> List[float]:
    # reads only the LENGTH of the input (e.g. a "percent of sample elapsed" feature)
    return [i / len(xs) for i in range(len(xs))]


class TestCausalCheckNegativeControls:
    SERIES = tuple(100.0 + math.sin(i / 3.0) + 0.05 * i for i in range(80))

    def test_causal_function_passes(self) -> None:
        assert BC.check_causal_invariance(_causal_ema, self.SERIES, split_index=40) is True

    @pytest.mark.parametrize("fn", [_peek_next_sign, _future_max_normalised, _peek_last_bar, _centered_ma, _peek_full_length])
    def test_peeking_functions_fail(self, fn) -> None:
        assert BC.check_causal_invariance(fn, self.SERIES, split_index=40) is False

    def test_sign_peek_survives_a_small_upward_drift_alone(self) -> None:
        # why F11 exists: on a rising series a small upward shift of the future does not change the peeked
        # sign, so the pre-W62 single-perturbation test passed this leak.
        rising = tuple(float(i) for i in range(60))
        drifted = rising[:30] + tuple(v + 0.25 * (1.0 + (i - 30) * 0.1) for i, v in enumerate(rising) if i >= 30)
        assert _peek_next_sign(rising)[:30] == _peek_next_sign(drifted)[:30]
        assert BC.check_causal_invariance(_peek_next_sign, rising, split_index=30) is False
