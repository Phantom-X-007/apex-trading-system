"""W66 (audit R-197 / RSCH-2): a pure-noise strategy must not certify; a caller's word must not certify.

Offline tests of apex/fund/benchmark_certifier.py (Lane A, PAPER_SHADOW_ONLY). All series are synthetic and seeded;
no market data and no sealed holdout window is read.

The first three classes fail on the pre-W66 certifier:
  * the audit's noise strategy (luckiest of 320 noise series, declared n_trials=1, a hand-picked candidate set and
    every flag set True) certified CERTIFIED_PILOT, grade A;
  * a strong record whose causal tests and no-mid-fill claim were only the caller's word certified;
  * a declared n_trials below REGISTRY_TRIALS was accepted.
The last class shows the fix does not cut a genuine edge: with correlated registered trials the measured effective
N is far below the raw count and a strong record still certifies where the raw N would fail it.
"""
from __future__ import annotations

import math
import random
import statistics
from decimal import Decimal
from typing import Dict, List, Sequence, Tuple

import pytest

import apex.fund.benchmark_certifier as BC
from apex.fund.benchmark_certifier import CANONICAL_CRISIS_SCENARIOS
from apex.trials import REGISTRY_TRIALS

ALL_FLAGS = {name: True for name in (
    "lookahead_shuffle_passed", "future_perturbation_passed", "arrival_latency_modeled", "no_mid_fills_verified",
    "purged_cv_embargo_verified", "live_order_path_verified", "idempotent_cloid_verified", "reconciliation_verified",
    "kill_switch_verified", "reductions_never_blocked", "paper_live_separation_verified", "nan_inf_guard_verified",
    "closed_bar_only_verified", "schema_hash_verified", "hash_chain_ledger_verified", "deterministic_replay_verified",
    "registry_trial_logged",
)}
# Flags the certifier still cannot check from a returns vector (platform / data / ledger; R-197 residual).
PLATFORM_FLAGS = {k: v for k, v in ALL_FLAGS.items() if k not in (
    "lookahead_shuffle_passed", "future_perturbation_passed", "no_mid_fills_verified", "purged_cv_embargo_verified")}
GOOD_BOOK = dict(
    holdout_sharpe=1.5, forward_sharpe=1.0, day_late_sharpe=0.8, crisis_drawdowns={c: 0.08 for c in CANONICAL_CRISIS_SCENARIOS},
    effective_num_bets=5.0, max_pairwise_corr=0.2, btc_beta_abs=0.05, trade_count=500, effective_adv_usd=1e9,
)
DAILY_SD = 0.10 / math.sqrt(365)


def _exact_sharpe(n: int, ann_sharpe: float, seed: int) -> Tuple[float, ...]:
    """Daily returns at 10 % vol whose sample annualised Sharpe is exactly `ann_sharpe`."""
    rng = random.Random(seed)
    z = [rng.gauss(0.0, 1.0) for _ in range(n)]
    m, s = statistics.mean(z), statistics.stdev(z)
    return tuple(ann_sharpe * 0.10 / 365 + DAILY_SD * (x - m) / s for x in z)


def _ann_sharpe(xs: Sequence[float]) -> float:
    return statistics.mean(xs) / statistics.stdev(xs) * math.sqrt(365)


def _causal_ema(xs: Sequence[float]) -> List[float]:
    out: List[float] = []
    acc = 0.0
    for i, x in enumerate(xs):
        acc = x if i == 0 else 0.8 * acc + 0.2 * x
        out.append(acc)
    return out


def _peek_next_sign(xs: Sequence[float]) -> List[float]:
    return [1.0 if i + 1 < len(xs) and xs[i + 1] > xs[i] else 0.0 for i in range(len(xs))]


SIGNAL_SERIES = tuple(100.0 + math.sin(i / 5.0) + 0.02 * i for i in range(200))


def _noise_universe() -> Tuple[Tuple[float, ...], Dict[str, Tuple[float, ...]], Dict[str, Tuple[float, ...]]]:
    """The audit's setup: 320 pure-noise trials (3 years each); the luckiest is 'selected'; the caller's candidate
    set is the selected series plus the 19 worst trials (so the computed CSCV PBO looks clean)."""
    rng = random.Random(2026)
    series = [tuple(rng.gauss(0.0, DAILY_SD) for _ in range(1095)) for _ in range(REGISTRY_TRIALS)]
    order = sorted(range(len(series)), key=lambda i: _ann_sharpe(series[i]), reverse=True)
    best = series[order[0]]
    cands = {"selected": best, **{f"worst_{k:02d}": series[order[-k]] for k in range(1, 20)}}
    trials = {f"trial_{i:03d}": s for i, s in enumerate(series)}
    return best, cands, trials


@pytest.fixture(scope="module")
def noise_universe():
    return _noise_universe()


def _correlated_trials(selected: Sequence[float], *, n_fam: int, per_fam: int, rho: float, seed: int) -> Dict[str, Tuple[float, ...]]:
    """n_fam families x per_fam registered trials, correlation ~rho inside a family and ~0 across; the selected
    series is trial f00_00 and family 0 is built around it."""
    rng = random.Random(seed)
    a, b = math.sqrt(rho), math.sqrt(1.0 - rho)
    trials: Dict[str, Tuple[float, ...]] = {}
    for f in range(n_fam):
        base = list(selected) if f == 0 else [rng.gauss(0.0, DAILY_SD) for _ in range(len(selected))]
        for k in range(per_fam):
            if f == 0 and k == 0:
                trials["f00_00"] = tuple(selected)
            else:
                trials[f"f{f:02d}_{k:02d}"] = tuple(a * x + b * rng.gauss(0.0, DAILY_SD) for x in base)
    return trials


def _weak_candidates(selected: Sequence[float], n: int) -> Dict[str, Tuple[float, ...]]:
    return {"selected": tuple(selected), **{f"weak_{k}": _exact_sharpe(n, 0.3 * k, 100 + k) for k in range(1, 6)}}


# --------------------------------------------------------------------------- the audit's noise strategy
class TestAuditNoiseStrategyNoLongerCertifies:
    def test_noise_universe_matches_the_audit(self, noise_universe) -> None:
        best, _, _ = noise_universe
        assert 1.2 < _ann_sharpe(best) < 2.0  # a lucky in-sample Sharpe from nothing but noise

    def test_declared_single_trial_is_refused(self, noise_universe) -> None:
        # pre-W66: CERTIFIED_PILOT, grade A, DSR 0.994, PBO 0.04 (DSR = PSR at N = 1)
        best, cands, _ = noise_universe
        with pytest.raises(ValueError, match="REGISTRY_TRIALS"):
            BC.StrategyBenchmarkInput(strategy_id="noise", returns=best, n_trials=1, candidate_returns=cands,
                                      **GOOD_BOOK, **ALL_FLAGS)

    def test_one_claimed_family_at_correlation_one_is_refused(self, noise_universe) -> None:
        # pre-W66: the caller labelled all 320 trials one family at rho = 1 -> N_eff = 1 -> DSR = PSR
        best, cands, _ = noise_universe
        with pytest.raises(ValueError, match="trial_families are refused"):
            BC.StrategyBenchmarkInput(strategy_id="noise", returns=best, candidate_returns=cands,
                                      trial_families={"all": {"trials": REGISTRY_TRIALS, "avg_corr": 1.0}},
                                      **GOOD_BOOK, **ALL_FLAGS)

    def test_noise_fails_at_the_measured_effective_n(self, noise_universe) -> None:
        # with the registered trials measured by the certifier, independent noise stays ~320 independent trials
        best, cands, trials = noise_universe
        inp = BC.StrategyBenchmarkInput(
            strategy_id="noise", returns=best, candidate_returns=cands, registered_trial_returns=trials,
            returns_are_net_of_base_costs=False, signal_fn=_causal_ema, signal_series=SIGNAL_SERIES,
            **GOOD_BOOK, **PLATFORM_FLAGS,
        )
        rep = BC.certify_strategy_or_stack(inp)
        assert rep.effective_n_method == BC.EFFECTIVE_N_METHOD_MEASURED
        assert rep.n_trials_effective > 0.95 * REGISTRY_TRIALS
        assert rep.dsr < BC.DSR_GATE
        assert rep.verdict == "FAIL" and rep.grade == "F"
        assert any("below the 0.90 gate" in r for r in rep.hard_fail_reasons)


# --------------------------------------------------------------------------- caller attestations only cap
def _strong_raw_n_input(**overrides) -> BC.StrategyBenchmarkInput:
    """A Sharpe-3.6, 4-year record that clears every computed gate at the raw registry N (computed CSCV PBO,
    computed purged walk-forward), with every attestation the caller can make set True."""
    rets = _exact_sharpe(1460, 3.6, 7)
    kw = dict(strategy_id="strong_raw", returns=rets, candidate_returns=_weak_candidates(rets, 1460), **GOOD_BOOK, **ALL_FLAGS)
    kw.update(overrides)
    return BC.StrategyBenchmarkInput(**kw)


class TestCallerAttestationAloneCannotCertify:
    @pytest.mark.parametrize(
        "overrides, needles",
        [
            # causal tests only attested (costs are charged by the certifier on gross returns)
            ({"returns_are_net_of_base_costs": False}, ("causal tests are caller-attested",)),
            # both the causal tests and the no-mid-fill claim are only the caller's word
            ({}, ("causal tests are caller-attested", "no_mid_fills_verified is caller-attested")),
        ],
    )
    def test_attested_evidence_caps_at_conditional(self, overrides: dict, needles: Tuple[str, ...]) -> None:
        rep = BC.certify_strategy_or_stack(_strong_raw_n_input(**overrides))
        assert not rep.hard_fail_reasons
        assert rep.verdict == "CONDITIONAL" and not rep.verdict.startswith("CERTIFIED")
        for needle in needles:
            assert any(needle in r for r in rep.conditional_cap_reasons), (needle, rep.conditional_cap_reasons)

    def test_no_mid_fill_claim_on_net_returns_caps_even_with_computed_causality(self) -> None:
        rep = BC.certify_strategy_or_stack(_strong_raw_n_input(signal_fn=_causal_ema, signal_series=SIGNAL_SERIES))
        assert rep.verdict == "CONDITIONAL"
        assert [r for r in rep.conditional_cap_reasons if "UNVERIFIED_ATTESTATION" in r] == [
            "UNVERIFIED_ATTESTATION: no_mid_fills_verified is caller-attested on returns declared net of costs "
            "(supply gross returns, returns_are_net_of_base_costs=False, so the certifier charges the costs itself)"
        ]

    def test_the_certifiers_own_checks_lift_it(self) -> None:
        rep = BC.certify_strategy_or_stack(_strong_raw_n_input(
            returns_are_net_of_base_costs=False, signal_fn=_causal_ema, signal_series=SIGNAL_SERIES))
        assert rep.verdict == "CERTIFIED_INSTITUTIONAL", (rep.hard_fail_reasons, rep.conditional_cap_reasons)
        by_id = {p.pillar_id: p for p in rep.pillar_scores}
        assert by_id["causal_integrity"].metrics["causal_source"] == BC.EVIDENCE_COMPUTED_CAUSAL
        assert by_id["execution_cost_resilience"].metrics["execution_realism_source"] == BC.EVIDENCE_COMPUTED_COSTS
        assert rep.pbo_source == "COMPUTED_CSCV" and rep.purged_cv_source == "COMPUTED_PURGED_WALK_FORWARD"

    def test_a_leaky_signal_hard_fails_whatever_the_caller_attests(self) -> None:
        rep = BC.certify_strategy_or_stack(_strong_raw_n_input(
            returns_are_net_of_base_costs=False, signal_fn=_peek_next_sign, signal_series=SIGNAL_SERIES))
        assert rep.verdict == "FAIL"
        assert any("Computed causal invariance FAILED" in r for r in rep.hard_fail_reasons)
        p1 = next(p for p in rep.pillar_scores if p.pillar_id == "causal_integrity")
        assert p1.metrics["lookahead_shuffle_passed"] is False and p1.metrics["future_perturbation_passed"] is False

    def test_a_signal_that_raises_is_not_proven_causal(self) -> None:
        def _needs_full_length(xs: Sequence[float]) -> List[float]:
            if len(xs) < len(SIGNAL_SERIES):
                raise IndexError("reads past the prefix")
            return list(xs)

        rep = BC.certify_strategy_or_stack(_strong_raw_n_input(
            returns_are_net_of_base_costs=False, signal_fn=_needs_full_length, signal_series=SIGNAL_SERIES))
        assert rep.verdict == "FAIL"

    def test_a_failure_the_caller_reports_is_never_overridden(self) -> None:
        rep = BC.certify_strategy_or_stack(_strong_raw_n_input(
            returns_are_net_of_base_costs=False, signal_fn=_causal_ema, signal_series=SIGNAL_SERIES,
            lookahead_shuffle_passed=False))
        assert rep.verdict == "FAIL"
        assert any("Lookahead label-shuffling test FAILED" in r for r in rep.hard_fail_reasons)

    def test_signal_fn_and_series_come_together(self) -> None:
        with pytest.raises(ValueError, match="together"):
            _strong_raw_n_input(signal_fn=_causal_ema)
        with pytest.raises(ValueError, match="together"):
            _strong_raw_n_input(signal_series=SIGNAL_SERIES)
        with pytest.raises(ValueError):
            _strong_raw_n_input(signal_fn=_causal_ema, signal_series=SIGNAL_SERIES[:5])


# --------------------------------------------------------------------------- the registry count is a floor
class TestTrialCountFloor:
    @pytest.mark.parametrize("n", [1, 2, 20, REGISTRY_TRIALS - 1])
    def test_below_registry_is_refused(self, n: int) -> None:
        with pytest.raises(ValueError, match="REGISTRY_TRIALS"):
            BC.StrategyBenchmarkInput(strategy_id="x", returns=_exact_sharpe(100, 1.0, 1), n_trials=n)

    @pytest.mark.parametrize("n", [REGISTRY_TRIALS, REGISTRY_TRIALS + 7])
    def test_registry_or_more_is_accepted(self, n: int) -> None:
        assert BC.StrategyBenchmarkInput(strategy_id="x", returns=_exact_sharpe(100, 1.0, 1), n_trials=n).n_trials == n

    def test_default_is_the_registry_constant(self) -> None:
        assert BC.StrategyBenchmarkInput(strategy_id="x", returns=_exact_sharpe(100, 1.0, 1)).n_trials == REGISTRY_TRIALS
        assert BC.DEFAULT_FIRM_TRIALS is REGISTRY_TRIALS

    def test_a_mutated_input_is_refused_at_certification(self) -> None:
        inp = BC.StrategyBenchmarkInput(strategy_id="x", returns=_exact_sharpe(100, 1.0, 1))
        object.__setattr__(inp, "n_trials", 1)
        with pytest.raises(ValueError, match="REGISTRY_TRIALS"):
            BC.certify_strategy_or_stack(inp)

    def test_batch_path_refuses_too(self) -> None:
        rets = tuple(Decimal("0.01") if i % 4 else Decimal("-0.002") for i in range(160))
        cand = BC.BatchCertCandidate(spec_id="F01", spec_kind="FRONTIER", title="t", data_origin=BC.ORIGIN_CI_SYNTHETIC_FIXTURE,
                                     returns=rets, n_trials=1, causal_proof={"passed": True, "prefix_sha256": "a" * 64})
        with pytest.raises(ValueError, match="REGISTRY_TRIALS"):
            BC.certify_batch_candidates([cand])

    def test_registered_trials_must_be_complete_and_include_the_selected_series(self) -> None:
        rets = _exact_sharpe(120, 1.0, 1)
        rng = random.Random(4)
        others = {f"t{i:03d}": tuple(rng.gauss(0.0, DAILY_SD) for _ in range(120)) for i in range(REGISTRY_TRIALS)}
        with pytest.raises(ValueError, match="selected strategy"):
            BC.StrategyBenchmarkInput(strategy_id="x", returns=rets, registered_trial_returns=others)
        short = dict(list(others.items())[:-2], selected=rets)
        with pytest.raises(ValueError, match="every registered trial"):
            BC.StrategyBenchmarkInput(strategy_id="x", returns=rets, registered_trial_returns=short)
        misaligned = dict(list(others.items())[:-1], selected=rets[:-1])
        with pytest.raises(ValueError, match="length"):
            BC.StrategyBenchmarkInput(strategy_id="x", returns=rets, registered_trial_returns=misaligned)


# --------------------------------------------------------------------------- measured families
class TestMeasuredFamilies:
    def test_independent_trials_are_singletons_and_keep_the_raw_count(self) -> None:
        rng = random.Random(8)
        trials = {f"t{i:03d}": tuple(rng.gauss(0.0, 1.0) for _ in range(300)) for i in range(REGISTRY_TRIALS)}
        info = BC.compute_measured_effective_trials(trials, n_trials_raw=REGISTRY_TRIALS)
        assert info["method"] == BC.EFFECTIVE_N_METHOD_MEASURED
        assert info["n_families"] == REGISTRY_TRIALS and info["families"] == []
        assert info["n_trials_effective"] == pytest.approx(float(REGISTRY_TRIALS))

    def test_families_are_found_by_correlation_not_by_name(self) -> None:
        sel = _exact_sharpe(400, 1.0, 3)
        trials = _correlated_trials(sel, n_fam=8, per_fam=40, rho=0.9, seed=5)
        # shuffle the ids so a name carries no family information
        rng = random.Random(9)
        ids = list(trials)
        new_ids = [f"x{n:03d}" for n in rng.sample(range(1000), len(ids))]
        renamed = {new: trials[old] for old, new in zip(ids, new_ids)}
        info = BC.compute_measured_effective_trials(renamed, n_trials_raw=REGISTRY_TRIALS)
        assert info["n_families"] == 8 and sorted(len(f["members"]) for f in info["families"]) == [40] * 8
        # Nyholt per family at rho ~0.9: 1 + 39 (1 - 0.81) ~ 8.4, so N_eff ~ 67 of 320
        assert 50.0 < info["n_trials_effective"] < 90.0

    def test_constant_trial_stays_its_own_family(self) -> None:
        rng = random.Random(2)
        base = [rng.gauss(0.0, 1.0) for _ in range(100)]
        fams = BC.measure_trial_families({"a": tuple(base), "b": tuple(2.0 * v for v in base), "flat": tuple([0.0] * 100)})
        assert fams["members"] == {"family_a": ["a", "b"], "family_flat": ["flat"]}

    def test_measured_n_needs_the_full_registry(self) -> None:
        with pytest.raises(ValueError, match="REGISTRY_TRIALS"):
            BC.compute_measured_effective_trials({"a": (0.1, 0.2, 0.3), "b": (0.3, 0.1, 0.2)}, n_trials_raw=2)

    def test_trace_identity_matches_the_eigendecomposition(self) -> None:
        # Var(lambda) from sum_ij r_ij^2 equals the variance of the Jacobi eigenvalues (no approximation)
        rng = random.Random(6)
        cols = [[rng.gauss(0.0, 1.0) for _ in range(60)] for _ in range(7)]
        for j in range(1, 7):
            cols[j] = [0.6 * a + 0.8 * b for a, b in zip(cols[0], cols[j])]
        fams = BC.measure_trial_families({f"c{j}": tuple(c) for j, c in enumerate(cols)}, link_corr=0.0)
        mat = next(iter(fams["families"].values()))["corr_matrix"]
        eig, _ = BC._jacobi_eigen_symmetric(mat)
        m = len(mat)
        expected = 1.0 + (m - 1) * (1.0 - statistics.variance(eig) / m)
        assert BC.effective_trials_eigen(mat) == pytest.approx(expected, abs=1e-9)


# --------------------------------------------------------------------------- a genuine edge still certifies
class TestGenuineEdgeWithCorrelatedTrialsStillCertifies:
    @pytest.fixture(scope="class")
    def strong(self):
        sel = _exact_sharpe(1460, 2.8, 7)  # true Sharpe 2.8 over 4 years: below the raw-N luck bar of ~2.65 + noise
        trials = _correlated_trials(sel, n_fam=10, per_fam=32, rho=0.95, seed=5)
        kw = dict(strategy_id="strong_edge", returns=sel, candidate_returns=_weak_candidates(sel, 1460),
                  returns_are_net_of_base_costs=False, signal_fn=_causal_ema, signal_series=SIGNAL_SERIES,
                  **GOOD_BOOK, **PLATFORM_FLAGS)
        return kw, trials

    def test_certifies_at_the_measured_effective_n(self, strong) -> None:
        kw, trials = strong
        rep = BC.certify_strategy_or_stack(BC.StrategyBenchmarkInput(registered_trial_returns=trials, **kw))
        assert rep.effective_n_method == BC.EFFECTIVE_N_METHOD_MEASURED
        assert rep.n_trials_raw == REGISTRY_TRIALS
        assert rep.n_trials_effective < 0.2 * REGISTRY_TRIALS  # ~40: ten families of ~4 independent trials each
        assert rep.dsr_raw_n < BC.DSR_GATE <= rep.dsr
        assert not rep.hard_fail_reasons and not rep.conditional_cap_reasons
        assert rep.verdict == "CERTIFIED_INSTITUTIONAL"
        p7 = next(p for p in rep.pillar_scores if p.pillar_id == "dsr_pbo_discipline")
        assert p7.metrics["effective_n_family_count"] == 10
        ok, _ = BC.verify_certificate_integrity(rep.to_dict())
        assert ok is True

    def test_the_same_record_fails_at_the_raw_count(self, strong) -> None:
        kw, _ = strong
        rep = BC.certify_strategy_or_stack(BC.StrategyBenchmarkInput(**kw))
        assert rep.effective_n_method == BC.EFFECTIVE_N_METHOD_RAW
        assert rep.verdict == "FAIL" and any("below the 0.90 gate" in r for r in rep.hard_fail_reasons)
