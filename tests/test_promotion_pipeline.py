"""Offline deterministic tests for APEX's Research Promotion Pipeline.

Verifies all six institutional gates defined in
`docs/pending/RESEARCH_PROMOTION_PIPELINE_SPEC.md` and implemented in
`apex/validation/promotion_pipeline.py`:
1. Lookahead Shuffling Gate
2. Deflated Sharpe Ratio (DSR)
3. Combinatorial Purged Cross-Validation (CPCV) & PBO
4. Multiple-Testing Correction (BH-FDR + Bonferroni / Holm-Bonferroni)
5. Execution Realism & Stress Degradation Gate
6. Honest Verdict State Machine, JSON serialization, and Markdown scorecard rendering
"""
from __future__ import annotations

import ast
import json
import math
from pathlib import Path

import numpy as np
import pytest

import apex.trials as apex_trials
from apex.backtest.metrics import deflated_sharpe as repo_deflated_sharpe
from apex.backtest.metrics import expected_max_sharpe as repo_expected_max_sharpe
from apex.validation.promotion_pipeline import (
    FIRM_SR_SD,
    REGISTRY_TRIALS,
    VERDICT_READY_FOR_SHADOW,
    VERDICT_REJECT,
    VERDICT_SANDBOX_ONLY,
    benjamini_hochberg_fdr,
    bonferroni_holm_correction,
    cpcv_pbo,
    deflated_sharpe_ratio,
    evaluate_strategy_promotion,
    execution_stress_gate,
    render_scorecard_markdown,
    run_lookahead_shuffling_gate,
)
from apex.trials import REGISTRY_TRIALS


# --------------------------------------------------------------------------- helpers / synthetic fixtures
def _causal_ma_signal(prices: np.ndarray, fast: int = 5, slow: int = 20) -> np.ndarray:
    """Strictly causal moving-average crossover signal using only bars <= t."""
    p = np.asarray(prices, dtype=float)
    n = len(p)
    sig = np.full(n, np.nan, dtype=float)
    for t in range(slow - 1, n):
        ma_fast = float(np.mean(p[t - fast + 1 : t + 1]))
        ma_slow = float(np.mean(p[t - slow + 1 : t + 1]))
        sig[t] = (ma_fast - ma_slow) / ma_slow
    return sig


def _leaky_centered_ma_signal(prices: np.ndarray, half_window: int = 2) -> np.ndarray:
    """Intentionally leaky centered moving average peaking `half_window` bars into the future."""
    p = np.asarray(prices, dtype=float)
    n = len(p)
    sig = np.zeros(n, dtype=float)
    for t in range(n):
        lo = max(0, t - half_window)
        hi = min(n, t + half_window + 1)
        sig[t] = float(np.mean(p[lo:hi])) - p[t]
    return sig


def _leaky_next_bar_signal(prices: np.ndarray) -> np.ndarray:
    """Intentionally leaky 1-bar future peek signal."""
    p = np.asarray(prices, dtype=float)
    sig = np.zeros(len(p), dtype=float)
    sig[:-1] = p[1:] - p[:-1]
    return sig


def _leaky_full_sample_zscore(prices: np.ndarray) -> np.ndarray:
    """Order-invariant full-sample mean/std lookahead leak."""
    p = np.asarray(prices, dtype=float)
    return (p - float(np.mean(p))) / float(np.std(p, ddof=1))


def _make_strong_returns(n_obs: int = 900, seed: int = 101) -> np.ndarray:
    """Generate a deterministic high-Sharpe return stream that clears N=320 DSR."""
    rng = np.random.default_rng(seed)
    return rng.normal(loc=0.0028, scale=0.010, size=n_obs)


def _make_dominant_candidate_matrix(
    strong_returns: np.ndarray,
    n_noise: int = 19,
    seed: int = 202,
) -> np.ndarray:
    """1 genuine strong signal + `n_noise` independent zero-mean noise candidates."""
    rng = np.random.default_rng(seed)
    n_obs = len(strong_returns)
    noise = rng.normal(loc=0.0, scale=0.010, size=(n_obs, n_noise))
    return np.column_stack([strong_returns, noise])


def _make_pure_noise_candidate_matrix(
    n_obs: int = 360,
    n_candidates: int = 35,
    seed: int = 7,
) -> np.ndarray:
    """Pure noise candidate matrix with no true OOS edge (selects noise IS -> PBO > 0.50)."""
    rng = np.random.default_rng(seed)
    return rng.normal(loc=0.0, scale=0.010, size=(n_obs, n_candidates))


# --------------------------------------------------------------------------- Gate 1: Lookahead Shuffling
class TestLookaheadShufflingGate:
    def test_passes_on_strictly_causal_moving_average(self):
        rng = np.random.default_rng(11)
        prices = 100.0 * np.exp(np.cumsum(rng.normal(0.0005, 0.015, size=200)))
        prices_snapshot = prices.copy()

        res = run_lookahead_shuffling_gate(_causal_ma_signal, prices, cutoffs=[50, 100, 150], seed=42)

        assert res["passed"] is True
        assert res["n_cutoffs_passed"] == 3
        assert res["n_cutoffs_failed"] == 0
        assert res["first_mismatch_index"] is None
        assert res["first_failing_cutoff"] is None
        assert res["max_abs_diff"] == 0.0
        # Caller input must never be mutated
        assert np.array_equal(prices, prices_snapshot)
        # Future response should reflect the scrambled tail
        assert all(c["tail_response_changed"] for c in res["cutoff_results"])

    def test_fails_and_pinpoints_centered_moving_average_leak(self):
        rng = np.random.default_rng(12)
        prices = 100.0 * np.exp(np.cumsum(rng.normal(0.0, 0.02, size=120)))

        res = run_lookahead_shuffling_gate(
            lambda x: _leaky_centered_ma_signal(x, half_window=2),
            prices,
            cutoffs=[60],
            seed=42,
        )

        assert res["passed"] is False
        assert res["n_cutoffs_failed"] == 1
        assert res["first_failing_cutoff"] == 60
        # Centered window with half_window=2 reads index t+2, so index 59 (60-1) reads 61 (scrambled!)
        assert res["first_mismatch_index"] == 59
        assert res["max_abs_diff"] > 0.0

    def test_fails_and_pinpoints_one_bar_future_peek(self):
        rng = np.random.default_rng(13)
        prices = 100.0 * np.exp(np.cumsum(rng.normal(0.0, 0.02, size=100)))

        res = run_lookahead_shuffling_gate(_leaky_next_bar_signal, prices, cutoffs=[40, 70], seed=42)

        assert res["passed"] is False
        assert res["first_failing_cutoff"] == 40
        # Bar 40 reads price[41], which is strictly after cutoff 40
        assert res["first_mismatch_index"] == 40

    def test_catches_order_invariant_global_zscore_leak(self):
        rng = np.random.default_rng(14)
        prices = 100.0 * np.exp(np.cumsum(rng.normal(0.0, 0.015, size=100)))

        res = run_lookahead_shuffling_gate(_leaky_full_sample_zscore, prices, cutoffs=[50], seed=42)

        assert res["passed"] is False
        assert res["first_mismatch_index"] == 0

    def test_supports_ohlc_dict_and_multi_output_mapping(self):
        rng = np.random.default_rng(15)
        close = 100.0 * np.exp(np.cumsum(rng.normal(0.0002, 0.01, size=120)))
        ohlc = {
            "open": close * 0.999,
            "high": close * 1.01,
            "low": close * 0.99,
            "close": close,
            "funding": rng.normal(0.0001, 0.0002, size=120),
        }

        def causal_dict_signal(d):
            assert np.all(d["high"] >= d["low"])
            assert np.all(d["close"] > 0.0)
            return {
                "trend": _causal_ma_signal(d["close"], fast=3, slow=10),
                "carry": -np.asarray(d["funding"], dtype=float),
            }

        res = run_lookahead_shuffling_gate(causal_dict_signal, ohlc, seed=42)
        assert res["passed"] is True
        assert len(res["cutoffs_tested"]) == 3


# --------------------------------------------------------------------------- Gate 2: Deflated Sharpe Ratio
class TestDeflatedSharpeRatio:
    def test_dsr_strictly_decreases_as_n_trials_increases(self):
        # Moderate positive Sharpe (~2.3 annualized over 500 days) stays away from 0/1 saturation
        rng = np.random.default_rng(21)
        returns = rng.normal(loc=0.0012, scale=0.010, size=500)

        r1 = deflated_sharpe_ratio(returns, n_trials=1, periods_per_year=365.0)
        r10 = deflated_sharpe_ratio(returns, n_trials=10, periods_per_year=365.0)
        r320 = deflated_sharpe_ratio(returns, n_trials=320, periods_per_year=365.0)

        assert 0.0 <= r320["dsr"] < r10["dsr"] < r1["dsr"] <= 1.0
        assert 0.0 == r1["sr_star"] < r10["sr_star"] < r320["sr_star"]
        # For N=1, DSR equals PSR identically
        assert r1["dsr"] == pytest.approx(r1["psr"], abs=1e-12)

    def test_matches_repo_metrics_formula_exactly(self):
        import pandas as pd

        rng = np.random.default_rng(22)
        returns = rng.normal(loc=0.0018, scale=0.010, size=600)
        res = deflated_sharpe_ratio(returns, n_trials=REGISTRY_TRIALS, periods_per_year=365.0)

        var_sr_per = (FIRM_SR_SD ** 2) / 365.0
        expected_dsr = repo_deflated_sharpe(pd.Series(returns), REGISTRY_TRIALS, var_sr_per)
        expected_star_per = repo_expected_max_sharpe(REGISTRY_TRIALS, var_sr_per)

        assert REGISTRY_TRIALS == apex_trials.REGISTRY_TRIALS
        assert res["dsr"] == pytest.approx(expected_dsr, abs=1e-12)
        assert res["sr_star_per_period"] == pytest.approx(expected_star_per, abs=1e-12)
        assert res["sr_star"] == pytest.approx(expected_star_per * math.sqrt(365.0), abs=1e-12)

    def test_negative_skewness_penalizes_dsr_at_matched_mean_and_std(self):
        # Construct symmetric vs negatively skewed distributions with identical mean, std, and T
        n = 500
        # Symmetric two-point +/-1 with zero skew
        sym = np.array(([1.0, -1.0] * (n // 2)), dtype=float)
        # Negatively skewed: many small wins (+0.25) and rare large crashes (-4.0), exact zero mean
        # 16 * (+0.25) + 1 * (-4.0) = 0 -> repeat 29 times + 7 zeros (n=500)
        neg_raw = np.array(([0.25] * 16 + [-4.0]) * 29 + [0.0] * 7, dtype=float)
        assert len(neg_raw) == n

        def _standardize_to(arr: np.ndarray, target_mean: float, target_std: float) -> np.ndarray:
            z = (arr - np.mean(arr)) / np.std(arr, ddof=1)
            return target_mean + target_std * z

        r_sym = _standardize_to(sym, target_mean=0.0022, target_std=0.010)
        r_neg = _standardize_to(neg_raw, target_mean=0.0022, target_std=0.010)

        d_sym = deflated_sharpe_ratio(r_sym, n_trials=10, periods_per_year=365.0)
        d_neg = deflated_sharpe_ratio(r_neg, n_trials=10, periods_per_year=365.0)

        assert d_sym["raw_sharpe"] == pytest.approx(d_neg["raw_sharpe"], abs=1e-12)
        assert abs(d_sym["skewness"]) < 1e-10
        assert d_neg["skewness"] < -3.0
        assert d_neg["sr_se_per_period"] > d_sym["sr_se_per_period"]
        assert d_neg["dsr"] < d_sym["dsr"]

    def test_fat_tails_penalize_dsr_at_matched_mean_std_and_zero_skew(self):
        # Both series are exactly symmetric (skewness == 0) with identical mean and std,
        # but `fat` has much higher excess kurtosis.
        n = 400
        thin = np.array(([1.0, -1.0] * (n // 2)), dtype=float)  # excess kurtosis = -2
        fat = np.array(([0.1, -0.1] * 195 + [5.0, -5.0] * 5), dtype=float)  # high excess kurtosis

        def _standardize_to(arr: np.ndarray, target_mean: float, target_std: float) -> np.ndarray:
            z = (arr - np.mean(arr)) / np.std(arr, ddof=1)
            return target_mean + target_std * z

        r_thin = _standardize_to(thin, target_mean=0.0020, target_std=0.010)
        r_fat = _standardize_to(fat, target_mean=0.0020, target_std=0.010)

        d_thin = deflated_sharpe_ratio(r_thin, n_trials=10, periods_per_year=365.0)
        d_fat = deflated_sharpe_ratio(r_fat, n_trials=10, periods_per_year=365.0)

        assert d_thin["raw_sharpe"] == pytest.approx(d_fat["raw_sharpe"], abs=1e-12)
        assert abs(d_thin["skewness"]) < 1e-10
        assert abs(d_fat["skewness"]) < 1e-10
        assert d_fat["excess_kurtosis"] > 20.0
        assert d_fat["excess_kurtosis"] > d_thin["excess_kurtosis"]
        assert d_fat["sr_se_per_period"] > d_thin["sr_se_per_period"]
        assert d_fat["dsr"] < d_thin["dsr"]

    def test_constant_returns_safe_degenerate_output(self):
        res = deflated_sharpe_ratio(np.zeros(100), n_trials=320)
        assert res["dsr"] == 0.0
        assert res["psr"] == 0.0
        assert res["raw_sharpe"] == 0.0
        assert res["sr_star"] > 0.0
        json.dumps(res, allow_nan=False)


# --------------------------------------------------------------------------- Gate 3: CPCV & PBO
class TestCpcvPbo:
    def test_low_pbo_when_true_signal_dominates_noise(self):
        rng = np.random.default_rng(31)
        # Candidate 0 carries a strong genuine edge while candidates 1..19 range from weak to noise
        drifts = np.concatenate([[0.0040], np.linspace(0.0012, -0.0012, 19)])
        mat = rng.normal(loc=0.0, scale=0.010, size=(360, 20)) + drifts[None, :]

        res = cpcv_pbo(mat, n_splits=6, n_test_splits=2, purge_bars=2, embargo_bars=2)

        assert res["n_combinations"] == 15  # C(6, 2)
        assert 0.0 <= res["pbo"] < 0.25
        assert res["lambda_median"] > 0.0
        assert res["is_oos_rank_corr"] > 0.30
        assert res["mean_purged_embargoed_bars"] > 0.0

    def test_high_pbo_on_pure_noise_selection(self):
        mat = _make_pure_noise_candidate_matrix(n_obs=360, n_candidates=35, seed=7)
        res = cpcv_pbo(mat, n_splits=6, n_test_splits=2, purge_bars=2, embargo_bars=2)

        assert res["n_combinations"] == 15
        assert 0.50 < res["pbo"] <= 1.0
        assert res["lambda_median"] <= 0.0
        assert abs(res["is_oos_rank_corr"]) < 0.30

    def test_purge_and_embargo_reduce_is_bars_deterministically(self):
        rng = np.random.default_rng(33)
        mat = rng.normal(0.001, 0.01, size=(120, 6))

        no_gap = cpcv_pbo(mat, n_splits=6, n_test_splits=2, purge_bars=0, embargo_bars=0)
        with_gap = cpcv_pbo(mat, n_splits=6, n_test_splits=2, purge_bars=3, embargo_bars=4)
        with_gap_repeat = cpcv_pbo(mat, n_splits=6, n_test_splits=2, purge_bars=3, embargo_bars=4)

        assert no_gap["mean_purged_embargoed_bars"] == 0.0
        assert with_gap["mean_purged_embargoed_bars"] > 0.0
        assert with_gap["min_is_bars"] < no_gap["min_is_bars"]
        assert with_gap == with_gap_repeat


# --------------------------------------------------------------------------- Gate 4: Multiple Testing
class TestMultipleTestingCorrection:
    def test_benjamini_hochberg_exact_numerical_values_and_monotonicity(self):
        # Unsorted p-values where backward cummin monotonicity strictly activates:
        # Sorted: [0.001, 0.03, 0.04, 0.50], m=4
        # Raw (m/k)*p_(k): [0.004, 0.06, 0.16/3 = 0.053333..., 0.50]
        # Backward cummin: [0.004, 0.053333..., 0.053333..., 0.50]
        p_vals = [0.04, 0.001, 0.50, 0.03]
        res = benjamini_hochberg_fdr(p_vals, alpha=0.05)

        expected_q = [0.16 / 3.0, 0.004, 0.50, 0.16 / 3.0]
        assert res["n_tests"] == 4
        assert res["q_values"] == pytest.approx(expected_q, abs=1e-12)
        assert res["rejected"] == [False, True, False, False]
        assert res["n_rejected"] == 1
        assert res["fdr_threshold_p"] == pytest.approx(0.001, abs=1e-12)

    def test_benjamini_hochberg_boundary_step_up_rejection(self):
        # Classic step-up boundary case: m=5, alpha=0.05
        # p_(1)=0.005 (q=0.025), p_(2)=0.01 (q=0.025), p_(3)=0.03 (q=0.05), p_(4)=0.04 (q=0.05), p_(5)=0.20 (q=0.20)
        p_vals = [0.03, 0.20, 0.005, 0.04, 0.01]
        res = benjamini_hochberg_fdr(p_vals, alpha=0.05)

        assert res["q_values"] == pytest.approx([0.05, 0.20, 0.025, 0.05, 0.025], abs=1e-12)
        assert res["rejected"] == [True, False, True, True, True]
        assert res["n_rejected"] == 4
        assert res["fdr_threshold_p"] == pytest.approx(0.04, abs=1e-12)

    def test_bonferroni_holm_dominance_invariant(self):
        p_vals = [0.004, 0.012, 0.021, 0.045, 0.30]
        bh = benjamini_hochberg_fdr(p_vals, alpha=0.05)
        fwer = bonferroni_holm_correction(p_vals, alpha=0.05)

        # Exact Holm values for sorted [0.004, 0.012, 0.021, 0.045, 0.30] with mults [5,4,3,2,1]:
        # raw = [0.020, 0.048, 0.063, 0.090, 0.300]
        assert fwer["holm_p_values"] == pytest.approx([0.020, 0.048, 0.063, 0.090, 0.300], abs=1e-12)
        assert fwer["holm_rejected"] == [True, True, False, False, False]
        assert fwer["bonferroni_p_values"] == pytest.approx([0.020, 0.060, 0.105, 0.225, 1.0], abs=1e-12)
        assert fwer["bonferroni_rejected"] == [True, False, False, False, False]

        # Dominance invariant: q_BH <= p_Holm <= p_Bonferroni everywhere
        for q, h, b in zip(bh["q_values"], fwer["holm_p_values"], fwer["bonferroni_p_values"]):
            assert q <= h + 1e-12
            assert h <= b + 1e-12

    def test_empty_and_invalid_p_values(self):
        empty = benjamini_hochberg_fdr([], alpha=0.05)
        assert empty["n_tests"] == 0 and empty["q_values"] == [] and empty["rejected"] == []

        with pytest.raises(ValueError):
            benjamini_hochberg_fdr([-0.01, 0.2], alpha=0.05)
        with pytest.raises(ValueError):
            benjamini_hochberg_fdr([0.1, 1.2], alpha=0.05)


# --------------------------------------------------------------------------- Gate 5: Execution Stress
class TestExecutionStressGate:
    def test_penalizes_high_turnover_fragile_strategy_under_2x_cost(self):
        rng = np.random.default_rng(51)
        # Gross mean = 0.0014/bar (~14 bp/bar), turnover = 1.6/bar:
        # - Baseline 6 bp cost = 9.6 bp/bar -> net +4.4 bp/bar (positive baseline net Sharpe!)
        # - 2x cost (12 bp) = 19.2 bp/bar -> net -5.2 bp/bar (negative 2x-cost Sharpe -> FAIL!)
        gross = rng.normal(loc=0.0014, scale=0.008, size=400)
        high_to = np.full(400, 1.6)
        low_to = np.full(400, 0.05)

        fragile = execution_stress_gate(gross, high_to, base_cost_bp=6.0, fee_mult=2.0, delay_bars=1)
        robust = execution_stress_gate(gross, low_to, base_cost_bp=6.0, fee_mult=2.0, delay_bars=1)

        assert fragile["baseline_net_sharpe"] > 0.0
        assert fragile["stress_cost_sharpe"] < 0.0
        assert fragile["cost_degradation_ratio"] > 1.0
        assert fragile["passed"] is False

        assert robust["baseline_net_sharpe"] > fragile["baseline_net_sharpe"]
        assert robust["stress_cost_sharpe"] > 0.0
        assert robust["delayed_net_sharpe"] > 0.0
        assert robust["degradation_ratio"] < 0.15
        assert robust["passed"] is True

    def test_catches_one_bar_delay_decay_in_reduced_form_and_exact_replay(self):
        # 1) Reduced-form turnover-persistence model: high-turnover fast-decaying alpha
        rng = np.random.default_rng(52)
        n = 500
        # Alternating spike + reversal creates negative lag-1 autocorrelation with positive mean
        eps = rng.normal(0.0, 0.006, size=n)
        osc = np.where(np.arange(n) % 2 == 0, 0.005, -0.002)
        gross_fast = osc + eps  # mean ~ +15 bp/bar, negative lag-1 autocorr
        to_fast = np.full(n, 1.2)

        res_fast = execution_stress_gate(gross_fast, to_fast, base_cost_bp=4.0, fee_mult=2.0, delay_bars=1)
        res_no_delay = execution_stress_gate(gross_fast, to_fast, base_cost_bp=4.0, fee_mult=2.0, delay_bars=0)

        assert res_no_delay["delayed_net_sharpe"] == pytest.approx(res_no_delay["baseline_net_sharpe"], abs=1e-12)
        assert res_fast["lag_autocorr"] < 0.0
        assert res_fast["delayed_net_sharpe"] < res_fast["baseline_net_sharpe"]
        assert res_fast["delay_degradation_ratio"] > 0.50

        # 2) Exact position-replay mode: 1-bar transient signal loses its edge completely when delayed 1 bar
        rng2 = np.random.default_rng(53)
        asset_ret = rng2.normal(0.0, 0.015, size=400)
        # Predictive signal aligned with bar t only (e.g. short-horizon microstructure alpha)
        pos = np.sign(asset_ret + rng2.normal(0.0, 0.012, size=400))
        gross_exact = pos * asset_ret
        to_exact = np.abs(np.diff(pos, prepend=0.0))

        res_exact = execution_stress_gate(
            gross_exact,
            to_exact,
            base_cost_bp=2.0,
            fee_mult=2.0,
            delay_bars=1,
            positions=pos,
            asset_returns=asset_ret,
        )
        assert res_exact["delay_model"] == "exact_position_replay"
        assert res_exact["baseline_net_sharpe"] > 3.0
        assert res_exact["delayed_net_sharpe"] < 1.0
        assert res_exact["delay_degradation_ratio"] > 0.70


# --------------------------------------------------------------------------- Gate 6: Verdict State Machine
class TestVerdictStateMachineAndScorecard:
    def _build_passing_inputs(self):
        rng = np.random.default_rng(61)
        n = 900
        prices = 100.0 * np.exp(np.cumsum(rng.normal(0.0005, 0.012, size=n)))
        gross = _make_strong_returns(n_obs=n, seed=101)
        turnover = np.full(n, 0.04)  # low-turnover durable sleeve
        cand_mat = _make_dominant_candidate_matrix(gross, n_noise=19, seed=202)
        return prices, gross, turnover, cand_mat

    def test_ready_for_shadow_registration_when_all_gates_pass(self):
        prices, gross, turnover, cand_mat = self._build_passing_inputs()

        scorecard = evaluate_strategy_promotion(
            name="causal_carry_v1",
            gross_returns=gross,
            turnover=turnover,
            signal_fn=_causal_ma_signal,
            market_data=prices,
            n_trials=320,
            candidate_matrix=cand_mat,
        )

        assert scorecard["verdict"] == VERDICT_READY_FOR_SHADOW
        assert scorecard["passed_all_gates"] is True
        assert scorecard["blocking_reasons"] == []
        assert scorecard["hard_blockers"] == []
        assert scorecard["soft_blockers"] == []

        # Strictly read-only governance contract
        gov = scorecard["governance"]
        assert gov["read_only"] is True
        assert gov["auto_registered"] is False
        assert gov["live_promotion_authorized"] is False
        assert gov["registry_trials_reference"] == REGISTRY_TRIALS
        assert gov["n_trials_evaluated"] == REGISTRY_TRIALS

        # JSON serialization must be strictly valid without NaN/Inf
        serialized = json.dumps(scorecard, allow_nan=False)
        roundtrip = json.loads(serialized)
        assert roundtrip["verdict"] == VERDICT_READY_FOR_SHADOW

        # Markdown renderer checks
        md = render_scorecard_markdown(scorecard)
        assert "# APEX Research Promotion Scorecard: `causal_carry_v1`" in md
        assert VERDICT_READY_FOR_SHADOW in md
        assert "Read-Only" in md
        assert "Lookahead Shuffling" in md
        assert "Deflated Sharpe Ratio" in md
        assert "CPCV / PBO" in md
        assert "Multiple Testing" in md
        assert "Execution Stress" in md

    def test_rejects_on_lookahead_failure_even_with_stellar_metrics(self):
        prices, gross, turnover, cand_mat = self._build_passing_inputs()

        scorecard = evaluate_strategy_promotion(
            name="leaky_stellar_alpha",
            gross_returns=gross,
            turnover=turnover,
            signal_fn=_leaky_centered_ma_signal,
            market_data=prices,
            n_trials=320,
            candidate_matrix=cand_mat,
        )

        assert scorecard["verdict"] == VERDICT_REJECT
        assert scorecard["passed_all_gates"] is False
        assert scorecard["gates"]["lookahead"]["passed"] is False
        assert any("Lookahead gate FAILED" in b for b in scorecard["hard_blockers"])
        md = render_scorecard_markdown(scorecard)
        assert "[HARD REJECT]" in md
        assert VERDICT_REJECT in md

    def test_rejects_on_high_pbo(self):
        prices, gross, turnover, _ = self._build_passing_inputs()
        noisy_candidates = _make_pure_noise_candidate_matrix(n_obs=360, n_candidates=35, seed=7)

        scorecard = evaluate_strategy_promotion(
            name="overfit_grid_winner",
            gross_returns=gross,
            turnover=turnover,
            signal_fn=_causal_ma_signal,
            market_data=prices,
            n_trials=320,
            candidate_matrix=noisy_candidates,
        )

        assert scorecard["gates"]["cpcv_pbo"]["pbo"] > 0.50
        assert scorecard["verdict"] == VERDICT_REJECT
        assert any("CPCV/PBO" in b for b in scorecard["hard_blockers"])

    def test_rejects_on_negative_2x_cost_sharpe(self):
        prices, _, _, cand_mat = self._build_passing_inputs()
        rng = np.random.default_rng(64)
        # Positive net at 6 bp (mean 13 bp - 9.6 bp = +3.4 bp), negative at 12 bp (13 - 19.2 = -6.2 bp)
        fragile_gross = rng.normal(loc=0.0013, scale=0.007, size=len(prices))
        high_turnover = np.full(len(prices), 1.6)

        scorecard = evaluate_strategy_promotion(
            name="fragile_high_turnover",
            gross_returns=fragile_gross,
            turnover=high_turnover,
            signal_fn=_causal_ma_signal,
            market_data=prices,
            n_trials=320,
            candidate_matrix=cand_mat,
        )

        assert scorecard["gates"]["execution_stress"]["baseline_net_sharpe"] > 0.0
        assert scorecard["gates"]["execution_stress"]["stress_cost_sharpe"] < 0.0
        assert scorecard["verdict"] == VERDICT_REJECT
        assert any("2x-cost" in b for b in scorecard["hard_blockers"])

    def test_sandbox_only_when_hard_gates_pass_but_dsr_or_audit_incomplete(self):
        prices, gross, turnover, cand_mat = self._build_passing_inputs()

        # Case 1: Omitting lookahead & CPCV gates keeps a strong strategy in SANDBOX_ONLY
        sc_unaudited = evaluate_strategy_promotion(
            name="unaudited_strong_alpha",
            gross_returns=gross,
            turnover=turnover,
            signal_fn=None,
            market_data=None,
            n_trials=320,
            candidate_matrix=None,
        )
        assert sc_unaudited["verdict"] == VERDICT_SANDBOX_ONLY
        assert sc_unaudited["hard_blockers"] == []
        assert len(sc_unaudited["soft_blockers"]) >= 2
        json.dumps(sc_unaudited, allow_nan=False)

        # Case 2: Moderate positive strategy that survives 2x cost & delay (>0), passes
        # lookahead & low PBO, but fails DSR at N=320 trials -> SANDBOX_ONLY
        rng = np.random.default_rng(65)
        moderate_gross = rng.normal(loc=0.0009, scale=0.009, size=len(prices))  # net SR ~ 1.8 < SR* 2.65
        moderate_cand = _make_dominant_candidate_matrix(moderate_gross, n_noise=19, seed=205)

        sc_mod = evaluate_strategy_promotion(
            name="moderate_edge_v1",
            gross_returns=moderate_gross,
            turnover=turnover,
            signal_fn=_causal_ma_signal,
            market_data=prices,
            n_trials=320,
            candidate_matrix=moderate_cand,
        )
        assert sc_mod["gates"]["lookahead"]["passed"] is True
        assert sc_mod["gates"]["execution_stress"]["stress_cost_sharpe"] > 0.0
        assert sc_mod["gates"]["execution_stress"]["delayed_net_sharpe"] > 0.0
        assert sc_mod["gates"]["dsr"]["dsr"] < 0.90
        assert sc_mod["verdict"] == VERDICT_SANDBOX_ONLY
        assert sc_mod["hard_blockers"] == []
        assert any("Deflated Sharpe Ratio" in b for b in sc_mod["soft_blockers"])

    def test_rejects_on_negative_delayed_sharpe_and_validates_inputs(self):
        prices, gross, turnover, cand_mat = self._build_passing_inputs()
        # Inject an explicitly negative delayed return stream (signal vanishes at +1 bar)
        rng = np.random.default_rng(66)
        negative_delayed = rng.normal(loc=-0.0005, scale=0.010, size=len(gross))

        sc = evaluate_strategy_promotion(
            name="delay_fragile_alpha",
            gross_returns=gross,
            turnover=turnover,
            signal_fn=_causal_ma_signal,
            market_data=prices,
            n_trials=320,
            candidate_matrix=cand_mat,
            config={"delayed_gross_returns": negative_delayed},
        )
        assert sc["gates"]["execution_stress"]["delayed_net_sharpe"] < 0.0
        assert sc["verdict"] == VERDICT_REJECT
        assert any("Delayed (+1-bar)" in b for b in sc["hard_blockers"])

        with pytest.raises(ValueError, match="Unknown promotion config"):
            evaluate_strategy_promotion("bad_cfg", gross, turnover, config={"bogus_key": 1})
        with pytest.raises(ValueError, match="both be provided or both be None"):
            evaluate_strategy_promotion("half_la", gross, turnover, signal_fn=_causal_ma_signal)

    def test_module_purity_stdlib_numpy_scipy_only_and_no_disk_or_network_io(self):
        module_path = Path(__file__).resolve().parents[1] / "apex" / "validation" / "promotion_pipeline.py"
        source = module_path.read_text(encoding="utf-8")
        tree = ast.parse(source)

        imported_roots = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported_roots.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported_roots.add(node.module.split(".")[0])

        forbidden = {"pandas", "requests", "urllib", "http", "socket", "subprocess", "pathlib", "os", "shutil"}
        assert imported_roots.isdisjoint(forbidden), f"Unexpected imports: {imported_roots & forbidden}"
        assert "open(" not in source
