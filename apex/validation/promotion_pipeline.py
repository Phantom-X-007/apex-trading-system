"""APEX Institutional Research Gatekeeper & Automated Strategy Promotion Pipeline.

Operationalizes `docs/GROUND_TRUTH.md` §5 and §6 into deterministic, strictly offline,
read-only Python code (stdlib + numpy/scipy only; zero disk writes; zero network calls;
JSON-safe outputs).

Gates implemented:
1. Lookahead Shuffling Gate (`run_lookahead_shuffling_gate`): verifies bit-for-bit causal
   invariance of signals `<= t0` when market data rows strictly after `t0` are scrambled
   (both row-permuted and distribution-perturbed to catch global normalization leaks).
2. Deflated Sharpe Ratio (`deflated_sharpe_ratio`): Bailey & López de Prado (2014) DSR
   accounting for sample skewness, excess kurtosis, sample length `T`, APEX's firm-wide
   cross-trial Sharpe spread (`FIRM_SR_SD = 0.91`), and read-only `REGISTRY_TRIALS`.
3. Combinatorial Purged Cross-Validation & PBO (`cpcv_pbo`): deterministic combinatorial
   splits with explicit purge + embargo gaps returning PBO, logit summary, and IS/OOS
   rank correlation.
4. Multiple-Testing Correction (`benjamini_hochberg_fdr`, `bonferroni_holm_correction`):
   exact Benjamini-Hochberg step-up FDR q-values plus Holm-Bonferroni & Bonferroni FWER.
5. Execution Realism & Stress Degradation Gate (`execution_stress_gate`): evaluates
   baseline net Sharpe, 2x cost (fees + slippage) Sharpe, +1-bar delayed-execution Sharpe,
   combined stress Sharpe, and degradation ratio.
6. Honest Verdict State Machine (`evaluate_strategy_promotion`, `render_scorecard_markdown`):
   emits `REJECT`, `SANDBOX_ONLY`, or `READY_FOR_SHADOW_REGISTRATION` with explicit
   blocking reasons. Strictly read-only — never auto-registers or promotes to live.

Mathematical specification: `docs/pending/RESEARCH_PROMOTION_PIPELINE_SPEC.md`.
"""
from __future__ import annotations

import itertools
import math
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import numpy as np
from scipy import stats

try:
    from apex.trials import REGISTRY_TRIALS as _REGISTRY_TRIALS
except Exception:  # pragma: no cover - standalone import fallback
    _REGISTRY_TRIALS = 320

# Read-only firm constants aligned with docs/GROUND_TRUTH.md §5 and apex/hl_edge.py.
REGISTRY_TRIALS: int = int(_REGISTRY_TRIALS)
FIRM_SR_SD: float = 0.91
EULER_GAMMA: float = 0.5772156649015329
SCHEMA_VERSION: str = "1.0.0"

VERDICT_REJECT: str = "REJECT"
VERDICT_SANDBOX_ONLY: str = "SANDBOX_ONLY"
VERDICT_READY_FOR_SHADOW: str = "READY_FOR_SHADOW_REGISTRATION"

DEFAULT_PROMOTION_CONFIG: Dict[str, Any] = {
    "periods_per_year": 365.0,
    "base_cost_bp": 6.0,
    "fee_mult": 2.0,
    "slippage_bp": None,
    "slippage_mult": None,
    "delay_bars": 1,
    "sr_sd_annual": FIRM_SR_SD,
    "min_obs": 60,
    "min_net_sharpe": 0.75,
    "min_psr": 0.95,
    "min_dsr": 0.90,
    "min_profit_factor": 1.2,
    "max_drawdown": 0.25,
    "reject_max_drawdown": 0.50,
    "cpcv_n_splits": 6,
    "cpcv_n_test_splits": 2,
    "cpcv_purge_bars": 2,
    "cpcv_embargo_bars": 2,
    "max_pbo_promote": 0.25,
    "max_pbo_reject": 0.50,
    "fdr_alpha": 0.05,
    "require_holm_fwer": False,
    "min_stress_cost_sharpe": 0.0,
    "min_delayed_sharpe": 0.0,
    "max_stress_degradation": 0.85,
    "lookahead_cutoffs": None,
    "lookahead_seed": 42,
    "require_lookahead_gate": True,
    "require_cpcv_gate": True,
    "peer_p_values": None,
    "delayed_gross_returns": None,
    "positions": None,
    "asset_returns": None,
}

_OHLC_KEYS = frozenset({"open", "high", "low", "close", "o", "h", "l", "c"})


# --------------------------------------------------------------------------- internal helpers
def _is_duck_pandas(obj: Any) -> bool:
    return hasattr(obj, "iloc") and hasattr(obj, "copy") and hasattr(obj, "to_numpy")


def _to_numpy_float(obj: Any) -> np.ndarray:
    if _is_duck_pandas(obj):
        return np.asarray(obj.to_numpy(), dtype=float)
    return np.asarray(obj, dtype=float)


def _as_clean_1d_float(values: Any, name: str, *, min_len: int = 1) -> np.ndarray:
    arr = _to_numpy_float(values)
    if arr.ndim != 1:
        raise ValueError(f"{name} must be 1-dimensional, got shape {arr.shape}")
    if len(arr) < min_len:
        raise ValueError(f"{name} must contain at least {min_len} observations, got {len(arr)}")
    if not np.isfinite(arr).all():
        raise ValueError(f"{name} must contain only finite values")
    return arr


def _as_clean_2d_float(values: Any, name: str) -> np.ndarray:
    arr = _to_numpy_float(values)
    if arr.ndim != 2:
        raise ValueError(f"{name} must be 2-dimensional (T x M), got shape {arr.shape}")
    if arr.shape[0] < 4 or arr.shape[1] < 2:
        raise ValueError(f"{name} must have shape (T>=4, M>=2), got {arr.shape}")
    if not np.isfinite(arr).all():
        raise ValueError(f"{name} must contain only finite values")
    return arr


def _safe_float(value: float, fallback: float = 0.0) -> float:
    f = float(value)
    return f if math.isfinite(f) else float(fallback)


def _annualized_sharpe(returns: np.ndarray, periods_per_year: float) -> float:
    if len(returns) < 2:
        return 0.0
    sd = float(np.std(returns, ddof=1))
    if not math.isfinite(sd) or sd <= 0.0:
        return 0.0
    return _safe_float((float(np.mean(returns)) / sd) * math.sqrt(periods_per_year))


def _per_period_sharpe_columns(matrix: np.ndarray) -> np.ndarray:
    means = np.mean(matrix, axis=0)
    stds = np.std(matrix, axis=0, ddof=1)
    out = np.zeros(matrix.shape[1], dtype=float)
    valid = stds > 1e-15
    out[valid] = means[valid] / stds[valid]
    return out


def _safe_spearman(x: np.ndarray, y: np.ndarray) -> float:
    if len(x) < 2 or len(y) < 2:
        return 0.0
    if float(np.std(x)) <= 1e-15 or float(np.std(y)) <= 1e-15:
        return 0.0
    res = stats.spearmanr(x, y)
    corr = float(res.statistic)
    return corr if math.isfinite(corr) else 0.0


def _infer_time_length(market_data: Any) -> int:
    if isinstance(market_data, Mapping):
        if len(market_data) == 0:
            raise ValueError("market_data mapping must not be empty")
        lengths = []
        for k, v in market_data.items():
            if _is_duck_pandas(v):
                lengths.append(len(v))
            else:
                arr = np.asarray(v)
                if arr.ndim < 1:
                    raise ValueError(f"market_data[{k!r}] must be at least 1-dimensional")
                lengths.append(int(arr.shape[0]))
        if len(set(lengths)) != 1:
            raise ValueError(f"market_data mapping entries must share the same time length, got {lengths}")
        return lengths[0]
    if _is_duck_pandas(market_data):
        return int(len(market_data))
    arr = np.asarray(market_data)
    if arr.ndim < 1:
        raise ValueError("market_data must be at least 1-dimensional")
    return int(arr.shape[0])


def _clone_market_data(market_data: Any) -> Any:
    if isinstance(market_data, Mapping):
        return {k: _clone_market_data(v) for k, v in market_data.items()}
    if _is_duck_pandas(market_data):
        return market_data.copy(deep=True)
    if isinstance(market_data, list):
        return [row.copy() if hasattr(row, "copy") else (list(row) if isinstance(row, list) else row) for row in market_data]
    if isinstance(market_data, tuple):
        return tuple(row.copy() if hasattr(row, "copy") else row for row in market_data)
    return np.array(market_data, copy=True)


def _scramble_array_tail(
    arr: np.ndarray,
    cutoff: int,
    rng: np.random.Generator,
    perm: np.ndarray,
    shared_pos_row_factors: Optional[np.ndarray] = None,
) -> np.ndarray:
    """Scramble rows strictly after `cutoff` via permutation + value perturbation.

    Preserves rows `0..cutoff` bit-for-bit, preserves strict positivity on price-like
    series, and breaks order-invariant global moments (mean, std, min, max) so full-sample
    normalization leaks cannot hide behind pure row permutations.
    """
    is_int_dtype = np.issubdtype(arr.dtype, np.integer)
    out = np.array(arr, copy=True)
    tail = out[cutoff + 1 :].copy()
    tail = tail[perm]

    if is_int_dtype:
        offsets = rng.integers(1, 7, size=tail.shape, dtype=arr.dtype)
        signs = rng.choice(np.array([-1, 1], dtype=arr.dtype), size=tail.shape)
        if np.all(arr > 0):
            tail = tail + offsets
        else:
            tail = tail + signs * offsets
        out[cutoff + 1 :] = tail
        return out

    tail_f = np.asarray(tail, dtype=float)
    full_f = np.asarray(arr, dtype=float)
    fin_tail = np.isfinite(tail_f)
    fin_full = np.isfinite(full_f)

    if np.any(fin_tail):
        strictly_positive = bool(np.any(fin_full) and np.all(full_f[fin_full] > 0.0))
        if strictly_positive:
            if shared_pos_row_factors is not None:
                shape_bcast = (len(perm),) + (1,) * (tail_f.ndim - 1)
                factors = shared_pos_row_factors.reshape(shape_bcast)
            else:
                factors = rng.uniform(0.55, 1.75, size=tail_f.shape)
                factors = np.where(
                    np.abs(factors - 1.0) < 0.15,
                    np.where(factors >= 1.0, 1.35, 0.70),
                    factors,
                )
            tail_f = np.where(fin_tail, tail_f * factors, tail_f)
        else:
            scale = float(np.std(full_f[fin_full])) if np.any(fin_full) else 1.0
            if not math.isfinite(scale) or scale < 1e-8:
                scale = 1.0
            factors = rng.uniform(0.55, 1.65, size=tail_f.shape)
            shift = rng.normal(0.0, 0.5 * scale, size=tail_f.shape)
            shift = np.where(
                np.abs(shift) < 0.05 * scale,
                np.where(shift >= 0.0, 0.25 * scale, -0.25 * scale),
                shift,
            )
            tail_f = np.where(fin_tail, tail_f * factors + shift, tail_f)

    out[cutoff + 1 :] = tail_f.astype(out.dtype, copy=False)
    return out


def _make_non_identity_permutation(tail_len: int, rng: np.random.Generator) -> np.ndarray:
    perm = rng.permutation(tail_len)
    if tail_len >= 2 and np.array_equal(perm, np.arange(tail_len)):
        perm = np.roll(perm, 1)
    return perm


def _scramble_market_data_after(market_data: Any, cutoff: int, rng: np.random.Generator) -> Any:
    T = _infer_time_length(market_data)
    tail_len = T - 1 - cutoff
    perm = _make_non_identity_permutation(tail_len, rng)

    if isinstance(market_data, Mapping):
        lower_keys = {str(k).lower() for k in market_data.keys()}
        has_ohlc = len(lower_keys & _OHLC_KEYS) >= 2
        shared_ohlc_factors: Optional[np.ndarray] = None
        if has_ohlc:
            shared_ohlc_factors = rng.uniform(0.55, 1.75, size=tail_len)
            shared_ohlc_factors = np.where(
                np.abs(shared_ohlc_factors - 1.0) < 0.15,
                np.where(shared_ohlc_factors >= 1.0, 1.35, 0.70),
                shared_ohlc_factors,
            )

        scrambled: Dict[Any, Any] = {}
        for k, v in market_data.items():
            use_shared = shared_ohlc_factors if (has_ohlc and str(k).lower() in _OHLC_KEYS) else None
            if _is_duck_pandas(v):
                v_copy = v.copy(deep=True)
                arr = _scramble_array_tail(v_copy.to_numpy(), cutoff, rng, perm, use_shared)
                v_copy.iloc[cutoff + 1 :] = arr[cutoff + 1 :]
                scrambled[k] = v_copy
            elif isinstance(v, (list, tuple)):
                arr = _scramble_array_tail(np.asarray(v), cutoff, rng, perm, use_shared)
                scrambled[k] = arr.tolist() if isinstance(v, list) else tuple(arr.tolist())
            else:
                scrambled[k] = _scramble_array_tail(np.asarray(v), cutoff, rng, perm, use_shared)
        return scrambled

    if _is_duck_pandas(market_data):
        df_copy = market_data.copy(deep=True)
        raw = df_copy.to_numpy()
        arr = _scramble_array_tail(raw, cutoff, rng, perm)
        df_copy.iloc[cutoff + 1 :] = arr[cutoff + 1 :]
        return df_copy

    if isinstance(market_data, (list, tuple)):
        arr = _scramble_array_tail(np.asarray(market_data), cutoff, rng, perm)
        return arr.tolist() if isinstance(market_data, list) else tuple(arr.tolist())

    return _scramble_array_tail(np.asarray(market_data), cutoff, rng, perm)


def _normalize_signal_output(output: Any, expected_len: int) -> Dict[str, np.ndarray]:
    if isinstance(output, Mapping):
        if len(output) == 0:
            raise ValueError("signal_fn returned an empty mapping")
        out: Dict[str, np.ndarray] = {}
        for k, v in output.items():
            arr = _to_numpy_float(v)
            if arr.ndim < 1 or arr.shape[0] != expected_len:
                raise ValueError(
                    f"signal_fn output[{k!r}] must have axis-0 length {expected_len}, got shape {arr.shape}"
                )
            out[str(k)] = arr
        return out

    arr = _to_numpy_float(output)
    if arr.ndim < 1 or arr.shape[0] != expected_len:
        raise ValueError(
            f"signal_fn output must have axis-0 length {expected_len}, got shape {arr.shape}"
        )
    return {"signal": arr}


def _compare_signal_prefixes(
    orig_map: Dict[str, np.ndarray],
    scram_map: Dict[str, np.ndarray],
    cutoff: int,
) -> Tuple[bool, Optional[int], float, bool, int, bool]:
    """Compare all arrays in orig_map vs scram_map on inclusive prefix `[:cutoff + 1]`."""
    if set(orig_map.keys()) != set(scram_map.keys()):
        return False, 0, 0.0, False, cutoff + 1, True

    first_mismatch: Optional[int] = None
    max_abs_diff = 0.0
    has_nan_mismatch = False
    mismatched_bars_mask = np.zeros(cutoff + 1, dtype=bool)
    tail_changed = False

    for key in sorted(orig_map.keys()):
        a = orig_map[key]
        b = scram_map[key]
        if a.shape != b.shape:
            return False, 0, 0.0, False, cutoff + 1, True

        a_pre = a[: cutoff + 1]
        b_pre = b[: cutoff + 1]
        equal_pre = (a_pre == b_pre) | (np.isnan(a_pre) & np.isnan(b_pre))
        if equal_pre.ndim > 1:
            row_equal = np.all(equal_pre, axis=tuple(range(1, equal_pre.ndim)))
        else:
            row_equal = equal_pre

        row_mismatch = ~row_equal
        mismatched_bars_mask |= row_mismatch
        if np.any(row_mismatch):
            idx = int(np.flatnonzero(row_mismatch)[0])
            if first_mismatch is None or idx < first_mismatch:
                first_mismatch = idx
            nan_diff = np.isnan(a_pre) ^ np.isnan(b_pre)
            if np.any(nan_diff):
                has_nan_mismatch = True
            both_finite = np.isfinite(a_pre) & np.isfinite(b_pre) & (~equal_pre)
            if np.any(both_finite):
                diff = float(np.max(np.abs(a_pre[both_finite] - b_pre[both_finite])))
                if math.isfinite(diff) and diff > max_abs_diff:
                    max_abs_diff = diff

        a_tail = a[cutoff + 1 :]
        b_tail = b[cutoff + 1 :]
        if a_tail.size > 0 and not np.array_equal(a_tail, b_tail, equal_nan=True):
            tail_changed = True

    n_mismatched_bars = int(np.sum(mismatched_bars_mask))
    passed = first_mismatch is None
    return passed, first_mismatch, _safe_float(max_abs_diff), has_nan_mismatch, n_mismatched_bars, tail_changed


# --------------------------------------------------------------------------- Gate 1: Lookahead Shuffling
def run_lookahead_shuffling_gate(
    signal_fn: Callable[[Any], Any],
    market_data: Any,
    cutoffs: Optional[Sequence[int]] = None,
    seed: int = 42,
) -> Dict[str, Any]:
    """Verify bit-for-bit causal invariance of signals `<= t0` under post-`t0` scrambling.

    For each cutoff `t0`, rows strictly after `t0` (`[t0 + 1 :]`) are row-permuted and
    distribution-perturbed while rows `0..t0` remain bit-for-bit identical. Any difference
    in `signal_fn`'s output on `0..t0` proves lookahead leakage or non-determinism.
    """
    if not callable(signal_fn):
        raise TypeError("signal_fn must be callable")
    n_obs = _infer_time_length(market_data)
    if n_obs < 2:
        raise ValueError(f"market_data must have at least 2 time rows, got {n_obs}")

    if cutoffs is None:
        if n_obs < 4:
            resolved_cutoffs = [0]
        else:
            raw = [n_obs // 4, n_obs // 2, (3 * n_obs) // 4]
            resolved_cutoffs = sorted({min(max(int(c), 0), n_obs - 2) for c in raw})
    else:
        resolved_cutoffs = []
        for c in cutoffs:
            if isinstance(c, bool) or not isinstance(c, (int, np.integer)):
                raise ValueError(f"Cutoff must be an integer, got {c!r}")
            ci = int(c)
            if ci < 0 or ci >= n_obs - 1:
                raise ValueError(f"Cutoff {ci} out of valid range [0, {n_obs - 2}]")
            resolved_cutoffs.append(ci)
        if not resolved_cutoffs:
            raise ValueError("cutoffs must not be empty")

    baseline_data = _clone_market_data(market_data)
    orig_output = _normalize_signal_output(signal_fn(baseline_data), n_obs)

    rng = np.random.default_rng(int(seed))
    cutoff_results: List[Dict[str, Any]] = []
    first_mismatch_overall: Optional[int] = None
    first_failing_cutoff: Optional[int] = None
    worst_abs_diff = 0.0
    any_nan_mismatch = False

    for t0 in resolved_cutoffs:
        scrambled_data = _scramble_market_data_after(market_data, t0, rng)
        scram_output = _normalize_signal_output(signal_fn(scrambled_data), n_obs)
        passed_c, first_idx, max_diff, nan_mm, n_mm, tail_changed = _compare_signal_prefixes(
            orig_output, scram_output, t0
        )
        cutoff_results.append(
            {
                "cutoff": int(t0),
                "passed": bool(passed_c),
                "first_mismatch_index": int(first_idx) if first_idx is not None else None,
                "max_abs_diff": _safe_float(max_diff),
                "has_nan_mismatch": bool(nan_mm),
                "n_mismatched_bars": int(n_mm),
                "tail_response_changed": bool(tail_changed),
            }
        )
        if not passed_c:
            if first_failing_cutoff is None:
                first_failing_cutoff = int(t0)
            if first_idx is not None and (first_mismatch_overall is None or first_idx < first_mismatch_overall):
                first_mismatch_overall = int(first_idx)
            if max_diff > worst_abs_diff:
                worst_abs_diff = max_diff
            any_nan_mismatch = any_nan_mismatch or nan_mm

    n_passed = sum(1 for r in cutoff_results if r["passed"])
    n_failed = len(cutoff_results) - n_passed
    passed = n_failed == 0
    if passed:
        reason = f"Passed bit-for-bit causal invariance across {n_passed}/{len(cutoff_results)} cutoffs."
    else:
        reason = (
            f"Lookahead or non-determinism detected: {n_failed}/{len(cutoff_results)} cutoffs failed "
            f"(first failing cutoff={first_failing_cutoff}, earliest mismatch index={first_mismatch_overall}, "
            f"max_abs_diff={worst_abs_diff:.6g})."
        )

    return {
        "passed": bool(passed),
        "n_obs": int(n_obs),
        "cutoffs_tested": [int(c) for c in resolved_cutoffs],
        "n_cutoffs_passed": int(n_passed),
        "n_cutoffs_failed": int(n_failed),
        "first_mismatch_index": first_mismatch_overall,
        "first_failing_cutoff": first_failing_cutoff,
        "max_abs_diff": _safe_float(worst_abs_diff),
        "has_nan_mismatch": bool(any_nan_mismatch),
        "cutoff_results": cutoff_results,
        "reason": reason,
    }


# --------------------------------------------------------------------------- Gate 2: Deflated Sharpe Ratio
def _expected_max_sharpe_per_period(n_trials: int, var_sr_per_period: float) -> float:
    if n_trials <= 1 or var_sr_per_period <= 0.0:
        return 0.0
    z1 = float(stats.norm.ppf(1.0 - 1.0 / n_trials))
    z2 = float(stats.norm.ppf(1.0 - 1.0 / (n_trials * math.e)))
    return float(math.sqrt(var_sr_per_period) * ((1.0 - EULER_GAMMA) * z1 + EULER_GAMMA * z2))


def deflated_sharpe_ratio(
    returns: Any,
    n_trials: int = REGISTRY_TRIALS,
    periods_per_year: float = 365.0,
    *,
    sr_sd_annual: Optional[float] = None,
    var_sr_trials: Optional[float] = None,
) -> Dict[str, Any]:
    """Compute Bailey & López de Prado (2014) Deflated Sharpe Ratio (DSR).

    Incorporates sample skewness, excess kurtosis, sample length `T`, and cumulative
    trial count `n_trials`. Cross-trial Sharpe variance defaults to APEX's documented
    `FIRM_SR_SD = 0.91` (`FIRM_VAR_SR = 0.91^2 / periods_per_year`, GROUND_TRUTH §5).
    """
    r = _as_clean_1d_float(returns, "returns", min_len=2)
    if isinstance(n_trials, bool) or not isinstance(n_trials, (int, np.integer)) or int(n_trials) < 1:
        raise ValueError(f"n_trials must be a positive integer >= 1, got {n_trials!r}")
    n_trials_int = int(n_trials)
    if not math.isfinite(periods_per_year) or periods_per_year <= 0.0:
        raise ValueError(f"periods_per_year must be positive and finite, got {periods_per_year!r}")
    ppy = float(periods_per_year)

    if var_sr_trials is not None:
        if not math.isfinite(var_sr_trials) or var_sr_trials < 0.0:
            raise ValueError(f"var_sr_trials must be finite and >= 0, got {var_sr_trials!r}")
        var_sr_per = float(var_sr_trials)
        effective_sr_sd_ann = float(math.sqrt(var_sr_per * ppy))
    else:
        effective_sr_sd_ann = FIRM_SR_SD if sr_sd_annual is None else float(sr_sd_annual)
        if not math.isfinite(effective_sr_sd_ann) or effective_sr_sd_ann < 0.0:
            raise ValueError(f"sr_sd_annual must be finite and >= 0, got {effective_sr_sd_ann!r}")
        var_sr_per = (effective_sr_sd_ann ** 2) / ppy

    sr_star_per = _expected_max_sharpe_per_period(n_trials_int, var_sr_per)
    sr_star_ann = float(sr_star_per * math.sqrt(ppy))

    n_obs = int(len(r))
    std_r = float(np.std(r, ddof=1))
    if n_obs < 3 or not math.isfinite(std_r) or std_r <= 1e-15:
        return {
            "dsr": 0.0,
            "psr": 0.0,
            "raw_sharpe": 0.0,
            "sr_per_period": 0.0,
            "sr_star": _safe_float(sr_star_ann),
            "sr_star_per_period": _safe_float(sr_star_per),
            "z_score": 0.0,
            "sr_se_per_period": 0.0,
            "skewness": 0.0,
            "excess_kurtosis": 0.0,
            "n_obs": n_obs,
            "n_trials": n_trials_int,
            "periods_per_year": ppy,
            "sr_sd_annual": _safe_float(effective_sr_sd_ann),
            "p_value_one_sided": 1.0,
            "dsr_p_value": 1.0,
        }

    sr_per = float(np.mean(r)) / std_r
    raw_sharpe = float(sr_per * math.sqrt(ppy))
    skewness = _safe_float(float(stats.skew(r, bias=True)))
    excess_kurtosis = _safe_float(float(stats.kurtosis(r, fisher=True, bias=True)))

    # Bailey & López de Prado (2014): denom^2 = 1 - g3 * SR + ((g4 - 1) / 4) * SR^2
    # where g4 - 1 = (excess_kurtosis + 3) - 1 = excess_kurtosis + 2.
    var_factor = max(1.0 - skewness * sr_per + ((excess_kurtosis + 2.0) / 4.0) * (sr_per ** 2), 1e-12)
    sr_se_per = float(math.sqrt(var_factor / (n_obs - 1)))

    psr_z = sr_per / sr_se_per
    dsr_z = (sr_per - sr_star_per) / sr_se_per

    psr = float(np.clip(stats.norm.cdf(psr_z), 0.0, 1.0))
    dsr = float(np.clip(stats.norm.cdf(dsr_z), 0.0, 1.0))

    return {
        "dsr": _safe_float(dsr),
        "psr": _safe_float(psr),
        "raw_sharpe": _safe_float(raw_sharpe),
        "sr_per_period": _safe_float(sr_per),
        "sr_star": _safe_float(sr_star_ann),
        "sr_star_per_period": _safe_float(sr_star_per),
        "z_score": _safe_float(dsr_z),
        "sr_se_per_period": _safe_float(sr_se_per),
        "skewness": _safe_float(skewness),
        "excess_kurtosis": _safe_float(excess_kurtosis),
        "n_obs": n_obs,
        "n_trials": n_trials_int,
        "periods_per_year": ppy,
        "sr_sd_annual": _safe_float(effective_sr_sd_ann),
        "p_value_one_sided": _safe_float(1.0 - psr),
        "dsr_p_value": _safe_float(1.0 - dsr),
    }


# --------------------------------------------------------------------------- Gate 3: CPCV & PBO
def cpcv_pbo(
    strategy_returns_matrix: Any,
    n_splits: int = 6,
    n_test_splits: int = 2,
    purge_bars: int = 2,
    embargo_bars: int = 2,
) -> Dict[str, Any]:
    """Deterministic Combinatorial Purged Cross-Validation (CPCV) & PBO.

    Splits rows into `n_splits` contiguous chronological blocks, enumerates all
    `C(n_splits, n_test_splits)` test assignments, purges `purge_bars` before each
    test block and embargoes `embargo_bars` after each test block from IS, and
    evaluates the OOS relative rank & logit of each IS-winning candidate.
    """
    mat = _as_clean_2d_float(strategy_returns_matrix, "strategy_returns_matrix")
    n_obs, n_candidates = mat.shape

    for pname, val in (
        ("n_splits", n_splits),
        ("n_test_splits", n_test_splits),
        ("purge_bars", purge_bars),
        ("embargo_bars", embargo_bars),
    ):
        if isinstance(val, bool) or not isinstance(val, (int, np.integer)):
            raise ValueError(f"{pname} must be an integer, got {val!r}")
    s_int = int(n_splits)
    k_int = int(n_test_splits)
    p_int = int(purge_bars)
    e_int = int(embargo_bars)

    if s_int < 2:
        raise ValueError(f"n_splits must be >= 2, got {s_int}")
    if k_int < 1 or k_int >= s_int:
        raise ValueError(f"n_test_splits must satisfy 1 <= n_test_splits < n_splits, got {k_int} vs {s_int}")
    if p_int < 0 or e_int < 0:
        raise ValueError(f"purge_bars and embargo_bars must be >= 0, got {p_int}, {e_int}")
    if n_obs < s_int * 2:
        raise ValueError(f"Not enough rows ({n_obs}) for n_splits={s_int}")

    blocks = np.array_split(np.arange(n_obs), s_int)
    lambdas: List[float] = []
    omegas: List[float] = []
    is_best_scores: List[float] = []
    oos_best_scores: List[float] = []
    cross_rank_corrs: List[float] = []
    purged_counts: List[int] = []
    is_lengths: List[int] = []
    oos_lengths: List[int] = []

    for test_groups in itertools.combinations(range(s_int), k_int):
        test_idx = np.concatenate([blocks[g] for g in test_groups])
        train_mask = np.ones(n_obs, dtype=bool)
        train_mask[test_idx] = False

        excluded_mask = np.zeros(n_obs, dtype=bool)
        for g in test_groups:
            blk = blocks[g]
            t_start = int(blk[0])
            t_end = int(blk[-1])
            if p_int > 0 and t_start > 0:
                excluded_mask[max(0, t_start - p_int) : t_start] = True
            if e_int > 0 and t_end + 1 < n_obs:
                excluded_mask[t_end + 1 : min(n_obs, t_end + 1 + e_int)] = True

        excluded_mask[test_idx] = False
        train_mask &= ~excluded_mask

        is_idx = np.flatnonzero(train_mask)
        oos_idx = np.sort(test_idx)
        if len(is_idx) < 2 or len(oos_idx) < 2:
            raise ValueError(
                f"Purge ({p_int}) + embargo ({e_int}) left too few IS ({len(is_idx)}) or "
                f"OOS ({len(oos_idx)}) bars for n_obs={n_obs}, n_splits={s_int}, n_test_splits={k_int}."
            )

        is_scores = _per_period_sharpe_columns(mat[is_idx])
        oos_scores = _per_period_sharpe_columns(mat[oos_idx])

        best_idx = int(np.argmax(is_scores))
        best_oos = float(oos_scores[best_idx])
        n_below = int(np.sum(oos_scores < best_oos))
        n_tied = int(np.sum(oos_scores == best_oos))
        rank = n_below + 0.5 * (n_tied - 1)
        omega = (rank + 1.0) / (n_candidates + 1.0)
        lam = math.log(omega / (1.0 - omega))

        lambdas.append(lam)
        omegas.append(omega)
        is_best_scores.append(float(is_scores[best_idx]))
        oos_best_scores.append(best_oos)
        cross_rank_corrs.append(_safe_spearman(is_scores, oos_scores))
        purged_counts.append(int(np.sum(excluded_mask)))
        is_lengths.append(int(len(is_idx)))
        oos_lengths.append(int(len(oos_idx)))

    lam_arr = np.asarray(lambdas, dtype=float)
    is_best_arr = np.asarray(is_best_scores, dtype=float)
    oos_best_arr = np.asarray(oos_best_scores, dtype=float)

    pbo = float(np.mean(lam_arr <= 0.0))
    is_oos_rank_corr = float(np.mean(cross_rank_corrs)) if cross_rank_corrs else 0.0
    winner_is_oos_corr = _safe_spearman(is_best_arr, oos_best_arr)

    if len(is_best_arr) >= 2 and float(np.std(is_best_arr)) > 1e-15:
        slope = _safe_float(float(np.polyfit(is_best_arr, oos_best_arr, 1)[0]))
    else:
        slope = 0.0

    q10, q25, q50, q75, q90 = np.percentile(lam_arr, [10, 25, 50, 75, 90])
    logit_summary = {
        "mean": _safe_float(float(np.mean(lam_arr))),
        "median": _safe_float(float(q50)),
        "std": _safe_float(float(np.std(lam_arr, ddof=1))) if len(lam_arr) > 1 else 0.0,
        "min": _safe_float(float(np.min(lam_arr))),
        "max": _safe_float(float(np.max(lam_arr))),
        "p10": _safe_float(float(q10)),
        "p25": _safe_float(float(q25)),
        "p75": _safe_float(float(q75)),
        "p90": _safe_float(float(q90)),
    }

    return {
        "pbo": _safe_float(pbo),
        "n_combinations": int(len(lambdas)),
        "n_obs": int(n_obs),
        "n_candidates": int(n_candidates),
        "n_splits": s_int,
        "n_test_splits": k_int,
        "purge_bars": p_int,
        "embargo_bars": e_int,
        "mean_purged_embargoed_bars": _safe_float(float(np.mean(purged_counts))),
        "min_is_bars": int(min(is_lengths)),
        "min_oos_bars": int(min(oos_lengths)),
        "logit_summary": logit_summary,
        "lambda_median": logit_summary["median"],
        "mean_oos_relative_rank": _safe_float(float(np.mean(omegas))),
        "is_oos_rank_corr": _safe_float(is_oos_rank_corr),
        "winner_is_oos_corr": _safe_float(winner_is_oos_corr),
        "is_oos_slope": _safe_float(slope),
        "p_oos_loss": _safe_float(float(np.mean(oos_best_arr < 0.0))),
    }


# --------------------------------------------------------------------------- Gate 4: Multiple Testing
def _validate_p_values_and_alpha(p_values: Sequence[float], alpha: float) -> Tuple[np.ndarray, float]:
    if not math.isfinite(alpha) or alpha <= 0.0 or alpha >= 1.0:
        raise ValueError(f"alpha must be strictly between 0 and 1, got {alpha!r}")
    p = _to_numpy_float(p_values)
    if p.ndim != 1:
        raise ValueError(f"p_values must be 1-dimensional, got shape {p.shape}")
    if p.size > 0:
        if not np.isfinite(p).all():
            raise ValueError("p_values must contain only finite values")
        if np.any((p < 0.0) | (p > 1.0)):
            raise ValueError("p_values must lie within [0.0, 1.0]")
    return p, float(alpha)


def benjamini_hochberg_fdr(p_values: Sequence[float], alpha: float = 0.05) -> Dict[str, Any]:
    """Exact Benjamini-Hochberg (1995) step-up FDR q-values and rejection flags."""
    p, alpha_f = _validate_p_values_and_alpha(p_values, alpha)
    m = int(len(p))
    if m == 0:
        return {
            "alpha": alpha_f,
            "n_tests": 0,
            "p_values": [],
            "q_values": [],
            "rejected": [],
            "n_rejected": 0,
            "fdr_threshold_p": 0.0,
        }

    order = np.argsort(p, kind="mergesort")
    p_sorted = p[order]
    ranks = np.arange(1, m + 1, dtype=float)
    raw_q = (p_sorted * float(m)) / ranks

    # Step-up backward monotonicity: q_(k) = min(q_(k+1), (m/k) * p_(k)), capped at 1.0
    q_sorted = np.minimum.accumulate(raw_q[::-1])[::-1]
    q_sorted = np.clip(q_sorted, 0.0, 1.0)

    q_values = np.empty(m, dtype=float)
    q_values[order] = q_sorted

    rejected_arr = q_values <= (alpha_f + 1e-15)
    rejected_p = p[rejected_arr]
    threshold_p = float(np.max(rejected_p)) if rejected_p.size > 0 else 0.0

    return {
        "alpha": alpha_f,
        "n_tests": m,
        "p_values": [_safe_float(v) for v in p.tolist()],
        "q_values": [_safe_float(v) for v in q_values.tolist()],
        "rejected": [bool(v) for v in rejected_arr.tolist()],
        "n_rejected": int(np.sum(rejected_arr)),
        "fdr_threshold_p": _safe_float(threshold_p),
    }


def bonferroni_holm_correction(p_values: Sequence[float], alpha: float = 0.05) -> Dict[str, Any]:
    """Exact Bonferroni and Holm-Bonferroni (1979) step-down FWER adjustments."""
    p, alpha_f = _validate_p_values_and_alpha(p_values, alpha)
    m = int(len(p))
    if m == 0:
        return {
            "alpha": alpha_f,
            "n_tests": 0,
            "p_values": [],
            "bonferroni_p_values": [],
            "bonferroni_rejected": [],
            "bonferroni_n_rejected": 0,
            "holm_p_values": [],
            "holm_rejected": [],
            "holm_n_rejected": 0,
        }

    bonf_p = np.clip(p * float(m), 0.0, 1.0)
    bonf_rej = bonf_p <= (alpha_f + 1e-15)

    order = np.argsort(p, kind="mergesort")
    p_sorted = p[order]
    multipliers = np.arange(m, 0, -1, dtype=float)
    raw_holm = p_sorted * multipliers
    # Step-down forward monotonicity: p_holm_(k) = max(p_holm_(k-1), (m - k + 1) * p_(k))
    holm_sorted = np.clip(np.maximum.accumulate(raw_holm), 0.0, 1.0)

    holm_p = np.empty(m, dtype=float)
    holm_p[order] = holm_sorted
    holm_rej = holm_p <= (alpha_f + 1e-15)

    return {
        "alpha": alpha_f,
        "n_tests": m,
        "p_values": [_safe_float(v) for v in p.tolist()],
        "bonferroni_p_values": [_safe_float(v) for v in bonf_p.tolist()],
        "bonferroni_rejected": [bool(v) for v in bonf_rej.tolist()],
        "bonferroni_n_rejected": int(np.sum(bonf_rej)),
        "holm_p_values": [_safe_float(v) for v in holm_p.tolist()],
        "holm_rejected": [bool(v) for v in holm_rej.tolist()],
        "holm_n_rejected": int(np.sum(holm_rej)),
    }


# --------------------------------------------------------------------------- Gate 5: Execution Stress
def _lag_autocorr(series: np.ndarray, lag: int) -> float:
    if lag <= 0 or lag >= len(series) - 1:
        return 0.0
    x = series[:-lag]
    y = series[lag:]
    sx = float(np.std(x, ddof=1))
    sy = float(np.std(y, ddof=1))
    if not math.isfinite(sx) or not math.isfinite(sy) or sx <= 1e-15 or sy <= 1e-15:
        return 0.0
    corr = float(np.corrcoef(x, y)[0, 1])
    if not math.isfinite(corr):
        return 0.0
    return float(np.clip(corr, -1.0, 1.0))


def _compute_delayed_gross_and_turnover(
    gross: np.ndarray,
    turnover: np.ndarray,
    delay_bars: int,
    *,
    delayed_gross_returns: Any = None,
    positions: Any = None,
    asset_returns: Any = None,
) -> Tuple[np.ndarray, np.ndarray, str, float]:
    n_obs = len(gross)
    lag_ac = _lag_autocorr(gross, delay_bars) if delay_bars > 0 else 1.0

    if delayed_gross_returns is not None:
        del_gross = _as_clean_1d_float(delayed_gross_returns, "delayed_gross_returns", min_len=2)
        if len(del_gross) != n_obs:
            raise ValueError(
                f"delayed_gross_returns length ({len(del_gross)}) must match gross_returns ({n_obs})"
            )
        del_to = np.zeros_like(turnover)
        if delay_bars == 0:
            del_to = turnover.copy()
        elif delay_bars < n_obs:
            del_to[delay_bars:] = turnover[:-delay_bars]
        return del_gross, del_to, "explicit_delayed_returns", lag_ac

    if positions is not None or asset_returns is not None:
        if positions is None or asset_returns is None:
            raise ValueError("Both positions and asset_returns must be provided together for exact replay")
        pos = _to_numpy_float(positions)
        aret = _to_numpy_float(asset_returns)
        if pos.shape != aret.shape or pos.shape[0] != n_obs:
            raise ValueError(
                f"positions {pos.shape} and asset_returns {aret.shape} must match shape with axis-0 length {n_obs}"
            )
        if not (np.isfinite(pos).all() and np.isfinite(aret).all()):
            raise ValueError("positions and asset_returns must contain only finite values")

        shifted_pos = np.zeros_like(pos)
        if delay_bars == 0:
            shifted_pos = pos.copy()
        elif delay_bars < n_obs:
            shifted_pos[delay_bars:] = pos[:-delay_bars]

        if pos.ndim == 1:
            del_gross = shifted_pos * aret
        else:
            del_gross = np.sum(shifted_pos * aret, axis=tuple(range(1, pos.ndim)))

        del_to = np.zeros_like(turnover)
        if delay_bars == 0:
            del_to = turnover.copy()
        elif delay_bars < n_obs:
            del_to[delay_bars:] = turnover[:-delay_bars]
        return del_gross, del_to, "exact_position_replay", lag_ac

    if delay_bars == 0:
        return gross.copy(), turnover.copy(), "zero_delay", 1.0

    # Reduced-form turnover-persistence decay model (spec §5.2):
    # Cumulative turnover over the `delay_bars` execution-delay window determines the
    # un-executed fresh-alpha fraction f_{t,d} = 1 - exp(-U_{t,d} / 2).
    # Stale positions retain full portfolio risk (gross - mean) while un-executed positive
    # alpha decays toward empirical lag-d persistence `lag_ac`.
    cum_to = np.zeros(n_obs, dtype=float)
    for j in range(delay_bars):
        if j == 0:
            cum_to += turnover
        elif j < n_obs:
            cum_to[j:] += turnover[:-j]
            cum_to[:j] += turnover[0]

    delayed_frac = 1.0 - np.exp(-0.5 * cum_to)
    mean_gross = float(np.mean(gross))
    if mean_gross > 0.0:
        retained_alpha = mean_gross * ((1.0 - delayed_frac) + delayed_frac * lag_ac)
        del_gross = retained_alpha + (gross - mean_gross)
    else:
        del_gross = gross.copy()
    return del_gross, turnover.copy(), "turnover_persistence_proxy", lag_ac


def execution_stress_gate(
    gross_returns: Any,
    turnover: Any,
    base_cost_bp: float = 6.0,
    fee_mult: float = 2.0,
    delay_bars: int = 1,
    periods_per_year: float = 365.0,
    *,
    slippage_bp: Optional[float] = None,
    slippage_mult: Optional[float] = None,
    delayed_gross_returns: Any = None,
    positions: Any = None,
    asset_returns: Any = None,
    min_stress_sharpe: float = 0.0,
    min_delayed_sharpe: float = 0.0,
    max_degradation_ratio: Optional[float] = None,
) -> Dict[str, Any]:
    """Evaluate baseline net Sharpe vs. 2x-cost Sharpe vs. delayed-execution Sharpe.

    Requires strictly positive net Sharpe survival across baseline, 2x cost (fees +
    slippage), and +`delay_bars` execution delay.
    """
    gross = _as_clean_1d_float(gross_returns, "gross_returns", min_len=2)
    to = _as_clean_1d_float(turnover, "turnover", min_len=2)
    if len(gross) != len(to):
        raise ValueError(f"gross_returns ({len(gross)}) and turnover ({len(to)}) must have equal length")
    if np.any(to < 0.0):
        raise ValueError("turnover must be non-negative")
    if not math.isfinite(base_cost_bp) or base_cost_bp < 0.0:
        raise ValueError(f"base_cost_bp must be finite and >= 0, got {base_cost_bp!r}")
    if not math.isfinite(fee_mult) or fee_mult < 1.0:
        raise ValueError(f"fee_mult must be finite and >= 1.0, got {fee_mult!r}")
    if isinstance(delay_bars, bool) or not isinstance(delay_bars, (int, np.integer)) or int(delay_bars) < 0:
        raise ValueError(f"delay_bars must be a non-negative integer, got {delay_bars!r}")
    if not math.isfinite(periods_per_year) or periods_per_year <= 0.0:
        raise ValueError(f"periods_per_year must be positive and finite, got {periods_per_year!r}")

    delay_int = int(delay_bars)
    ppy = float(periods_per_year)

    if slippage_bp is not None:
        if not math.isfinite(slippage_bp) or slippage_bp < 0.0:
            raise ValueError(f"slippage_bp must be finite and >= 0, got {slippage_bp!r}")
        s_mult = float(fee_mult if slippage_mult is None else slippage_mult)
        if not math.isfinite(s_mult) or s_mult < 1.0:
            raise ValueError(f"slippage_mult must be finite and >= 1.0, got {s_mult!r}")
        baseline_total_bp = float(base_cost_bp) + float(slippage_bp)
        stress_total_bp = float(base_cost_bp) * float(fee_mult) + float(slippage_bp) * s_mult
    else:
        baseline_total_bp = float(base_cost_bp)
        stress_total_bp = float(base_cost_bp) * float(fee_mult)

    base_cost_dec = baseline_total_bp * 1e-4
    stress_cost_dec = stress_total_bp * 1e-4

    baseline_net = gross - to * base_cost_dec
    stress_cost_net = gross - to * stress_cost_dec

    del_gross, del_to, delay_model, lag_ac = _compute_delayed_gross_and_turnover(
        gross,
        to,
        delay_int,
        delayed_gross_returns=delayed_gross_returns,
        positions=positions,
        asset_returns=asset_returns,
    )
    delayed_net = del_gross - del_to * base_cost_dec
    combined_stress_net = del_gross - del_to * stress_cost_dec

    gross_sr = _annualized_sharpe(gross, ppy)
    baseline_net_sr = _annualized_sharpe(baseline_net, ppy)
    stress_cost_sr = _annualized_sharpe(stress_cost_net, ppy)
    delayed_net_sr = _annualized_sharpe(delayed_net, ppy)
    combined_stress_sr = _annualized_sharpe(combined_stress_net, ppy)

    if baseline_net_sr > 0.0:
        cost_survival = stress_cost_sr / baseline_net_sr
        delay_survival = delayed_net_sr / baseline_net_sr
        cost_degradation = 1.0 - cost_survival
        delay_degradation = 1.0 - delay_survival
        degradation_ratio = max(cost_degradation, delay_degradation)
    else:
        cost_survival = 0.0
        delay_survival = 0.0
        cost_degradation = 1.0
        delay_degradation = 1.0
        degradation_ratio = 1.0

    blocking_reasons: List[str] = []
    if baseline_net_sr <= 0.0:
        blocking_reasons.append(f"Baseline net Sharpe is non-positive ({baseline_net_sr:.3f} <= 0.0).")
    if stress_cost_sr <= float(min_stress_sharpe):
        blocking_reasons.append(
            f"Stressed {fee_mult:g}x-cost net Sharpe failed survival bar "
            f"({stress_cost_sr:.3f} <= {float(min_stress_sharpe):.3f})."
        )
    if delayed_net_sr <= float(min_delayed_sharpe):
        blocking_reasons.append(
            f"Delayed (+{delay_int}-bar) net Sharpe failed survival bar "
            f"({delayed_net_sr:.3f} <= {float(min_delayed_sharpe):.3f})."
        )
    if max_degradation_ratio is not None and degradation_ratio > float(max_degradation_ratio):
        blocking_reasons.append(
            f"Stress degradation ratio exceeded cap "
            f"({degradation_ratio:.3f} > {float(max_degradation_ratio):.3f})."
        )

    mean_to = float(np.mean(to))
    return {
        "passed": len(blocking_reasons) == 0,
        "gross_sharpe": _safe_float(gross_sr),
        "baseline_net_sharpe": _safe_float(baseline_net_sr),
        "stress_cost_sharpe": _safe_float(stress_cost_sr),
        "delayed_net_sharpe": _safe_float(delayed_net_sr),
        "combined_stress_sharpe": _safe_float(combined_stress_sr),
        "cost_degradation_ratio": _safe_float(cost_degradation),
        "delay_degradation_ratio": _safe_float(delay_degradation),
        "degradation_ratio": _safe_float(degradation_ratio),
        "cost_survival_ratio": _safe_float(cost_survival),
        "delay_survival_ratio": _safe_float(delay_survival),
        "base_cost_bp": _safe_float(baseline_total_bp),
        "stress_cost_bp": _safe_float(stress_total_bp),
        "fee_mult": _safe_float(float(fee_mult)),
        "delay_bars": delay_int,
        "delay_model": delay_model,
        "lag_autocorr": _safe_float(lag_ac),
        "mean_turnover": _safe_float(mean_to),
        "annualized_turnover": _safe_float(mean_to * ppy),
        "annualized_base_cost_drag_bp": _safe_float(mean_to * ppy * baseline_total_bp),
        "annualized_stress_cost_drag_bp": _safe_float(mean_to * ppy * stress_total_bp),
        "periods_per_year": ppy,
        "blocking_reasons": blocking_reasons,
    }


# --------------------------------------------------------------------------- Gate 6: Promotion Pipeline & Scorecard
def _profit_factor_and_drawdown(net_returns: np.ndarray) -> Tuple[float, bool, float]:
    gains = float(np.sum(net_returns[net_returns > 0.0]))
    losses = float(-np.sum(net_returns[net_returns < 0.0]))
    if losses > 0.0:
        pf = min(gains / losses, 1e6)
        pf_inf = False
    elif gains > 0.0:
        pf = 1e6
        pf_inf = True
    else:
        pf = 0.0
        pf_inf = False

    wealth = np.cumprod(np.maximum(1.0 + net_returns, 0.0))
    peak = np.maximum(np.maximum.accumulate(wealth), 1.0)
    mdd = float(np.max(1.0 - wealth / peak)) if len(wealth) > 0 else 0.0
    return _safe_float(pf), pf_inf, _safe_float(float(np.clip(mdd, 0.0, 1.0)))


def evaluate_strategy_promotion(
    name: str,
    gross_returns: Any,
    turnover: Any,
    signal_fn: Optional[Callable[[Any], Any]] = None,
    market_data: Any = None,
    n_trials: int = REGISTRY_TRIALS,
    candidate_matrix: Any = None,
    config: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Run all APEX research promotion gates and emit a read-only JSON scorecard.

    Verdict state machine:
    - `REJECT`: lookahead failure, high PBO (>= max_pbo_reject), non-positive net / 2x-cost /
      delayed Sharpe, non-profitable PF <= 1.0, or ruinous drawdown (>= reject_max_drawdown).
    - `SANDBOX_ONLY`: survives hard disqualifiers, but fails one or more promotion bars
      (DSR, PSR, net Sharpe >= 0.75, BH-FDR, PF >= 1.2, MDD < 0.25, borderline PBO,
      insufficient sample length, or required causal/CPCV gates not executed).
    - `READY_FOR_SHADOW_REGISTRATION`: ALL gates executed and cleared. Strictly read-only —
      never auto-registers in `docs/HL_EDGE.md` or authorizes live capital.
    """
    if not isinstance(name, str) or not name.strip():
        raise ValueError("name must be a non-empty string")
    effective_n_trials = REGISTRY_TRIALS if n_trials is None else n_trials

    cfg: Dict[str, Any] = dict(DEFAULT_PROMOTION_CONFIG)
    if config is not None:
        unknown = set(config.keys()) - set(DEFAULT_PROMOTION_CONFIG.keys())
        if unknown:
            raise ValueError(f"Unknown promotion config keys: {sorted(unknown)}")
        cfg.update(config)

    gross = _as_clean_1d_float(gross_returns, "gross_returns", min_len=2)
    to = _as_clean_1d_float(turnover, "turnover", min_len=2)
    if len(gross) != len(to):
        raise ValueError(f"gross_returns ({len(gross)}) and turnover ({len(to)}) must have equal length")
    if np.any(to < 0.0):
        raise ValueError("turnover must be non-negative")

    ppy = float(cfg["periods_per_year"])
    base_cost_bp = float(cfg["base_cost_bp"])
    slippage_bp = cfg["slippage_bp"]
    baseline_total_bp = base_cost_bp + (float(slippage_bp) if slippage_bp is not None else 0.0)
    baseline_net = gross - to * (baseline_total_bp * 1e-4)

    hard_blockers: List[str] = []
    soft_blockers: List[str] = []

    # 1. Lookahead Shuffling Gate
    if signal_fn is not None and market_data is not None:
        lookahead_res = run_lookahead_shuffling_gate(
            signal_fn,
            market_data,
            cutoffs=cfg["lookahead_cutoffs"],
            seed=int(cfg["lookahead_seed"]),
        )
        lookahead_res["executed"] = True
        if not lookahead_res["passed"]:
            hard_blockers.append(
                f"Lookahead gate FAILED: {lookahead_res['reason']}"
            )
    elif signal_fn is not None or market_data is not None:
        raise ValueError("signal_fn and market_data must either both be provided or both be None")
    else:
        lookahead_res = {
            "executed": False,
            "passed": None,
            "n_obs": int(len(gross)),
            "cutoffs_tested": [],
            "n_cutoffs_passed": 0,
            "n_cutoffs_failed": 0,
            "first_mismatch_index": None,
            "first_failing_cutoff": None,
            "max_abs_diff": 0.0,
            "has_nan_mismatch": False,
            "cutoff_results": [],
            "reason": "Lookahead shuffling gate not executed (signal_fn and market_data not supplied).",
        }
        if cfg["require_lookahead_gate"]:
            soft_blockers.append(
                "Lookahead shuffling gate was not executed (provide signal_fn and market_data for shadow eligibility)."
            )

    # 2. Deflated Sharpe Ratio (evaluated strictly on net-of-cost returns)
    dsr_res = deflated_sharpe_ratio(
        baseline_net,
        n_trials=effective_n_trials,
        periods_per_year=ppy,
        sr_sd_annual=float(cfg["sr_sd_annual"]),
    )
    dsr_passed = bool(
        dsr_res["psr"] >= float(cfg["min_psr"]) and dsr_res["dsr"] >= float(cfg["min_dsr"])
    )
    dsr_res["passed"] = dsr_passed
    if dsr_res["psr"] < float(cfg["min_psr"]):
        soft_blockers.append(
            f"Probabilistic Sharpe Ratio below bar ({dsr_res['psr']:.4f} < {float(cfg['min_psr']):.2f})."
        )
    if dsr_res["dsr"] < float(cfg["min_dsr"]):
        soft_blockers.append(
            f"Deflated Sharpe Ratio below bar at N={dsr_res['n_trials']} trials "
            f"({dsr_res['dsr']:.4f} < {float(cfg['min_dsr']):.2f}; hurdle SR*={dsr_res['sr_star']:.2f})."
        )

    # 3. Combinatorial Purged CV & PBO
    cand_p_values: List[float] = []
    if candidate_matrix is not None:
        cand_mat = _as_clean_2d_float(candidate_matrix, "candidate_matrix")
        cpcv_res = cpcv_pbo(
            cand_mat,
            n_splits=int(cfg["cpcv_n_splits"]),
            n_test_splits=int(cfg["cpcv_n_test_splits"]),
            purge_bars=int(cfg["cpcv_purge_bars"]),
            embargo_bars=int(cfg["cpcv_embargo_bars"]),
        )
        cpcv_res["executed"] = True
        pbo_val = cpcv_res["pbo"]
        cpcv_res["passed"] = bool(pbo_val <= float(cfg["max_pbo_promote"]))
        if pbo_val >= float(cfg["max_pbo_reject"]):
            hard_blockers.append(
                f"CPCV/PBO indicates severe overfitting (PBO={pbo_val:.3f} >= {float(cfg['max_pbo_reject']):.2f})."
            )
        elif pbo_val > float(cfg["max_pbo_promote"]):
            soft_blockers.append(
                f"CPCV/PBO in caution band (PBO={pbo_val:.3f} > {float(cfg['max_pbo_promote']):.2f})."
            )

        for col_idx in range(cand_mat.shape[1]):
            col_dsr = deflated_sharpe_ratio(cand_mat[:, col_idx], n_trials=1, periods_per_year=ppy)
            cand_p_values.append(float(col_dsr["p_value_one_sided"]))
    else:
        cpcv_res = {
            "executed": False,
            "passed": None,
            "pbo": None,
            "n_combinations": 0,
            "n_obs": int(len(gross)),
            "n_candidates": 0,
            "n_splits": int(cfg["cpcv_n_splits"]),
            "n_test_splits": int(cfg["cpcv_n_test_splits"]),
            "purge_bars": int(cfg["cpcv_purge_bars"]),
            "embargo_bars": int(cfg["cpcv_embargo_bars"]),
            "mean_purged_embargoed_bars": 0.0,
            "min_is_bars": 0,
            "min_oos_bars": 0,
            "logit_summary": None,
            "lambda_median": None,
            "mean_oos_relative_rank": None,
            "is_oos_rank_corr": None,
            "winner_is_oos_corr": None,
            "is_oos_slope": None,
            "p_oos_loss": None,
        }
        if cfg["require_cpcv_gate"]:
            soft_blockers.append(
                "CPCV/PBO gate was not executed (provide candidate_matrix for shadow eligibility)."
            )

    # 4. Multiple-Testing Correction (BH-FDR + Bonferroni / Holm-Bonferroni)
    strategy_p = float(dsr_res["p_value_one_sided"])
    if cfg["peer_p_values"] is not None:
        family_p_values = [strategy_p] + [float(x) for x in cfg["peer_p_values"]]
    elif cand_p_values:
        family_p_values = [strategy_p] + cand_p_values
    else:
        family_p_values = [strategy_p]

    fdr_alpha = float(cfg["fdr_alpha"])
    bh_res = benjamini_hochberg_fdr(family_p_values, alpha=fdr_alpha)
    fwer_res = bonferroni_holm_correction(family_p_values, alpha=fdr_alpha)

    strategy_bh_q = float(bh_res["q_values"][0])
    strategy_bh_rejected = bool(bh_res["rejected"][0])
    strategy_holm_p = float(fwer_res["holm_p_values"][0])
    strategy_holm_rejected = bool(fwer_res["holm_rejected"][0])
    strategy_bonf_p = float(fwer_res["bonferroni_p_values"][0])
    strategy_bonf_rejected = bool(fwer_res["bonferroni_rejected"][0])

    mt_passed = strategy_bh_rejected and (not cfg["require_holm_fwer"] or strategy_holm_rejected)
    if not strategy_bh_rejected:
        soft_blockers.append(
            f"Multiple-testing BH-FDR did not reject null at alpha={fdr_alpha:.3f} "
            f"(q={strategy_bh_q:.4f}, n_tests={bh_res['n_tests']})."
        )
    if cfg["require_holm_fwer"] and not strategy_holm_rejected:
        soft_blockers.append(
            f"Holm-Bonferroni FWER did not reject null at alpha={fdr_alpha:.3f} "
            f"(p_holm={strategy_holm_p:.4f})."
        )

    multiple_testing_res = {
        "passed": bool(mt_passed),
        "alpha": fdr_alpha,
        "n_tests": int(bh_res["n_tests"]),
        "strategy_p_value": _safe_float(strategy_p),
        "strategy_bh_q_value": _safe_float(strategy_bh_q),
        "strategy_bh_rejected": strategy_bh_rejected,
        "strategy_holm_p_value": _safe_float(strategy_holm_p),
        "strategy_holm_rejected": strategy_holm_rejected,
        "strategy_bonferroni_p_value": _safe_float(strategy_bonf_p),
        "strategy_bonferroni_rejected": strategy_bonf_rejected,
        "benjamini_hochberg": bh_res,
        "bonferroni_holm": fwer_res,
    }

    # 5. Execution Realism & Stress Degradation Gate
    stress_res = execution_stress_gate(
        gross,
        to,
        base_cost_bp=base_cost_bp,
        fee_mult=float(cfg["fee_mult"]),
        delay_bars=int(cfg["delay_bars"]),
        periods_per_year=ppy,
        slippage_bp=slippage_bp,
        slippage_mult=cfg["slippage_mult"],
        delayed_gross_returns=cfg["delayed_gross_returns"],
        positions=cfg["positions"],
        asset_returns=cfg["asset_returns"],
        min_stress_sharpe=float(cfg["min_stress_cost_sharpe"]),
        min_delayed_sharpe=float(cfg["min_delayed_sharpe"]),
        max_degradation_ratio=cfg["max_stress_degradation"],
    )
    if stress_res["baseline_net_sharpe"] <= 0.0:
        hard_blockers.append(
            f"Baseline net Sharpe is non-positive ({stress_res['baseline_net_sharpe']:.3f} <= 0.0)."
        )
    elif stress_res["baseline_net_sharpe"] < float(cfg["min_net_sharpe"]):
        soft_blockers.append(
            f"Baseline net Sharpe below development bar "
            f"({stress_res['baseline_net_sharpe']:.3f} < {float(cfg['min_net_sharpe']):.2f})."
        )

    if stress_res["stress_cost_sharpe"] <= float(cfg["min_stress_cost_sharpe"]):
        hard_blockers.append(
            f"Stressed {float(cfg['fee_mult']):g}x-cost net Sharpe failed survival "
            f"({stress_res['stress_cost_sharpe']:.3f} <= {float(cfg['min_stress_cost_sharpe']):.2f})."
        )
    if stress_res["delayed_net_sharpe"] <= float(cfg["min_delayed_sharpe"]):
        hard_blockers.append(
            f"Delayed (+{int(cfg['delay_bars'])}-bar) net Sharpe failed survival "
            f"({stress_res['delayed_net_sharpe']:.3f} <= {float(cfg['min_delayed_sharpe']):.2f})."
        )
    if (
        cfg["max_stress_degradation"] is not None
        and stress_res["baseline_net_sharpe"] > 0.0
        and stress_res["degradation_ratio"] > float(cfg["max_stress_degradation"])
    ):
        soft_blockers.append(
            f"Execution stress degradation exceeded limit "
            f"({stress_res['degradation_ratio']:.3f} > {float(cfg['max_stress_degradation']):.2f})."
        )

    # 6. Sample Length, Profit Factor, & Realized Max Drawdown Guardrails
    n_obs = int(len(baseline_net))
    pf, pf_inf, max_dd = _profit_factor_and_drawdown(baseline_net)
    if n_obs < int(cfg["min_obs"]):
        soft_blockers.append(
            f"Sample length below minimum ({n_obs} < {int(cfg['min_obs'])} bars)."
        )
    if pf <= 1.0:
        hard_blockers.append(f"Net profit factor is non-profitable ({pf:.3f} <= 1.00).")
    elif pf < float(cfg["min_profit_factor"]):
        soft_blockers.append(
            f"Net profit factor below gate ({pf:.3f} < {float(cfg['min_profit_factor']):.2f})."
        )
    if max_dd >= float(cfg["reject_max_drawdown"]):
        hard_blockers.append(
            f"Net max drawdown breached ruin floor ({max_dd:.1%} >= {float(cfg['reject_max_drawdown']):.1%})."
        )
    elif max_dd >= float(cfg["max_drawdown"]):
        soft_blockers.append(
            f"Net max drawdown exceeded promotion gate ({max_dd:.1%} >= {float(cfg['max_drawdown']):.1%})."
        )

    sample_and_risk_res = {
        "passed": bool(
            n_obs >= int(cfg["min_obs"])
            and pf >= float(cfg["min_profit_factor"])
            and max_dd < float(cfg["max_drawdown"])
        ),
        "n_obs": n_obs,
        "profit_factor": _safe_float(pf),
        "profit_factor_infinite": bool(pf_inf),
        "max_drawdown": _safe_float(max_dd),
    }

    # Verdict State Machine (strict precedence: REJECT > SANDBOX_ONLY > READY_FOR_SHADOW_REGISTRATION)
    if hard_blockers:
        verdict = VERDICT_REJECT
    elif soft_blockers:
        verdict = VERDICT_SANDBOX_ONLY
    else:
        verdict = VERDICT_READY_FOR_SHADOW

    blocking_reasons = list(hard_blockers) + list(soft_blockers)
    next_action = (
        "Draft docs/pending/<strategy>.md and request human review before HL_EDGE.md registration "
        "and unfunded shadow forward paper run. Never auto-register or allocate live capital."
        if verdict == VERDICT_READY_FOR_SHADOW
        else "Keep offline in research sandbox and resolve all blocking reasons before re-evaluating."
    )

    # JSON-safe subset of config (exclude raw array inputs from config echo)
    safe_config = {
        k: v
        for k, v in cfg.items()
        if k not in {"delayed_gross_returns", "positions", "asset_returns", "peer_p_values"}
    }
    if safe_config.get("lookahead_cutoffs") is not None:
        safe_config["lookahead_cutoffs"] = [int(c) for c in safe_config["lookahead_cutoffs"]]

    return {
        "schema_version": SCHEMA_VERSION,
        "strategy_name": name.strip(),
        "verdict": verdict,
        "passed_all_gates": verdict == VERDICT_READY_FOR_SHADOW,
        "hard_blockers": hard_blockers,
        "soft_blockers": soft_blockers,
        "blocking_reasons": blocking_reasons,
        "governance": {
            "read_only": True,
            "auto_registered": False,
            "live_promotion_authorized": False,
            "registry_trials_reference": int(REGISTRY_TRIALS),
            "n_trials_evaluated": int(dsr_res["n_trials"]),
            "next_required_human_action": next_action,
        },
        "summary": {
            "n_obs": n_obs,
            "gross_sharpe": stress_res["gross_sharpe"],
            "baseline_net_sharpe": stress_res["baseline_net_sharpe"],
            "stress_cost_sharpe": stress_res["stress_cost_sharpe"],
            "delayed_net_sharpe": stress_res["delayed_net_sharpe"],
            "combined_stress_sharpe": stress_res["combined_stress_sharpe"],
            "degradation_ratio": stress_res["degradation_ratio"],
            "psr": dsr_res["psr"],
            "dsr": dsr_res["dsr"],
            "sr_star": dsr_res["sr_star"],
            "skewness": dsr_res["skewness"],
            "excess_kurtosis": dsr_res["excess_kurtosis"],
            "pbo": cpcv_res["pbo"],
            "bh_q_value": multiple_testing_res["strategy_bh_q_value"],
            "bh_rejected": multiple_testing_res["strategy_bh_rejected"],
            "holm_p_value": multiple_testing_res["strategy_holm_p_value"],
            "holm_rejected": multiple_testing_res["strategy_holm_rejected"],
            "profit_factor": sample_and_risk_res["profit_factor"],
            "max_drawdown": sample_and_risk_res["max_drawdown"],
        },
        "gates": {
            "lookahead": lookahead_res,
            "dsr": dsr_res,
            "cpcv_pbo": cpcv_res,
            "multiple_testing": multiple_testing_res,
            "execution_stress": stress_res,
            "sample_and_risk": sample_and_risk_res,
        },
        "config": safe_config,
    }


def _gate_status_label(executed: Optional[bool], passed: Optional[bool]) -> str:
    if executed is False:
        return "NOT RUN"
    if passed is True:
        return "PASS"
    if passed is False:
        return "FAIL"
    return "UNKNOWN"


def render_scorecard_markdown(scorecard: Mapping[str, Any]) -> str:
    """Render a deterministic human-readable Markdown scorecard from `evaluate_strategy_promotion`."""
    name = str(scorecard.get("strategy_name", "unnamed"))
    verdict = str(scorecard.get("verdict", VERDICT_REJECT))
    gov = scorecard.get("governance", {})
    gates = scorecard.get("gates", {})
    cfg = scorecard.get("config", {})
    blocking = list(scorecard.get("blocking_reasons", []))
    hard = list(scorecard.get("hard_blockers", []))
    soft = list(scorecard.get("soft_blockers", []))

    la = gates.get("lookahead", {})
    dsr = gates.get("dsr", {})
    cpcv = gates.get("cpcv_pbo", {})
    mt = gates.get("multiple_testing", {})
    st = gates.get("execution_stress", {})
    sr = gates.get("sample_and_risk", {})

    la_status = _gate_status_label(la.get("executed", True), la.get("passed"))
    if la.get("executed"):
        la_metric = (
            f"{la.get('n_cutoffs_passed', 0)}/{len(la.get('cutoffs_tested', []))} cutoffs invariant"
            + (
                f" (first mismatch idx={la.get('first_mismatch_index')})"
                if la.get("first_mismatch_index") is not None
                else ""
            )
        )
    else:
        la_metric = "Not executed"

    dsr_status = _gate_status_label(True, dsr.get("passed"))
    dsr_metric = (
        f"DSR={dsr.get('dsr', 0.0):.4f}, PSR={dsr.get('psr', 0.0):.4f}, "
        f"SR={dsr.get('raw_sharpe', 0.0):.2f} vs SR*={dsr.get('sr_star', 0.0):.2f} "
        f"(N={dsr.get('n_trials', 0)}, skew={dsr.get('skewness', 0.0):.2f}, "
        f"ex_kurt={dsr.get('excess_kurtosis', 0.0):.2f})"
    )

    cpcv_status = _gate_status_label(cpcv.get("executed", False), cpcv.get("passed"))
    if cpcv.get("executed"):
        cpcv_metric = (
            f"PBO={cpcv.get('pbo', 0.0):.3f}, med_logit={cpcv.get('lambda_median', 0.0):.2f}, "
            f"IS/OOS rank_corr={cpcv.get('is_oos_rank_corr', 0.0):.2f} "
            f"(C={cpcv.get('n_combinations', 0)}, purge={cpcv.get('purge_bars', 0)}, "
            f"embargo={cpcv.get('embargo_bars', 0)})"
        )
    else:
        cpcv_metric = "Not executed"

    mt_status = _gate_status_label(True, mt.get("passed"))
    mt_metric = (
        f"p={mt.get('strategy_p_value', 1.0):.4g}, BH q={mt.get('strategy_bh_q_value', 1.0):.4g} "
        f"({'PASS' if mt.get('strategy_bh_rejected') else 'FAIL'}), "
        f"Holm p={mt.get('strategy_holm_p_value', 1.0):.4g} "
        f"({'PASS' if mt.get('strategy_holm_rejected') else 'FAIL'}) "
        f"(m={mt.get('n_tests', 0)})"
    )

    st_status = _gate_status_label(True, st.get("passed"))
    st_metric = (
        f"Gross={st.get('gross_sharpe', 0.0):.2f} -> Net={st.get('baseline_net_sharpe', 0.0):.2f} -> "
        f"{st.get('fee_mult', 2.0):g}xCost={st.get('stress_cost_sharpe', 0.0):.2f}, "
        f"+{st.get('delay_bars', 1)}bar={st.get('delayed_net_sharpe', 0.0):.2f}, "
        f"degrad={st.get('degradation_ratio', 0.0):.1%}"
    )

    sr_status = _gate_status_label(True, sr.get("passed"))
    pf_val = sr.get("profit_factor", 0.0)
    pf_str = ">1e6 (no losing bars)" if sr.get("profit_factor_infinite") else f"{pf_val:.2f}"
    sr_metric = (
        f"T={sr.get('n_obs', 0)}, PF={pf_str}, MaxDD={sr.get('max_drawdown', 0.0):.1%}"
    )

    lines = [
        f"# APEX Research Promotion Scorecard: `{name}`",
        "",
        f"**Verdict:** `{verdict}`",
        "",
        "> **Governance Notice (Read-Only):** This scorecard is strictly offline and read-only. "
        f"`auto_registered={gov.get('auto_registered', False)}`, "
        f"`live_promotion_authorized={gov.get('live_promotion_authorized', False)}`, "
        f"`REGISTRY_TRIALS={gov.get('registry_trials_reference', REGISTRY_TRIALS)}` (unmodified).",
        "",
        "## Gate Summary",
        "",
        "| Gate | Status | Observed Metrics | Threshold / Policy |",
        "|---|---|---|---|",
        f"| 1. Lookahead Shuffling | **{la_status}** | {la_metric} | Bit-for-bit invariance `<= t0` |",
        f"| 2. Deflated Sharpe Ratio | **{dsr_status}** | {dsr_metric} | "
        f"DSR >= {cfg.get('min_dsr', 0.90):.2f}, PSR >= {cfg.get('min_psr', 0.95):.2f} |",
        f"| 3. CPCV / PBO | **{cpcv_status}** | {cpcv_metric} | "
        f"Promote <= {cfg.get('max_pbo_promote', 0.25):.2f}; Reject >= {cfg.get('max_pbo_reject', 0.50):.2f} |",
        f"| 4. Multiple Testing | **{mt_status}** | {mt_metric} | "
        f"BH-FDR alpha={cfg.get('fdr_alpha', 0.05):.2f} |",
        f"| 5. Execution Stress | **{st_status}** | {st_metric} | "
        f"Net >= {cfg.get('min_net_sharpe', 0.75):.2f}; 2x-Cost & Delay > 0 |",
        f"| 6. Sample & Risk | **{sr_status}** | {sr_metric} | "
        f"T >= {cfg.get('min_obs', 60)}, PF >= {cfg.get('min_profit_factor', 1.2):.2f}, "
        f"MDD < {cfg.get('max_drawdown', 0.25):.0%} |",
        "",
        "## Blocking Reasons",
        "",
    ]

    if not blocking:
        lines.append("- None. All mandatory offline research gates cleared.")
    else:
        for reason in hard:
            lines.append(f"- **[HARD REJECT]** {reason}")
        for reason in soft:
            lines.append(f"- **[SANDBOX BLOCKER]** {reason}")

    lines.extend(
        [
            "",
            "## Next Action",
            "",
            str(gov.get("next_required_human_action", "Review offline before any next step.")),
            "",
        ]
    )
    return "\n".join(lines)


__all__ = [
    "DEFAULT_PROMOTION_CONFIG",
    "EULER_GAMMA",
    "FIRM_SR_SD",
    "REGISTRY_TRIALS",
    "SCHEMA_VERSION",
    "VERDICT_READY_FOR_SHADOW",
    "VERDICT_REJECT",
    "VERDICT_SANDBOX_ONLY",
    "benjamini_hochberg_fdr",
    "bonferroni_holm_correction",
    "cpcv_pbo",
    "deflated_sharpe_ratio",
    "evaluate_strategy_promotion",
    "execution_stress_gate",
    "render_scorecard_markdown",
    "run_lookahead_shuffling_gate",
]
