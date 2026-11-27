"""Offline tests for the causal systemic regime detector (absorption ratio, turbulence, sleeve tilts)."""
from __future__ import annotations

import ast
import json
import random
import subprocess
import sys
from decimal import ROUND_UP, Decimal as D, localcontext
from pathlib import Path

import pytest

import apex.regime_detector_engine as engine
from apex.regime_detector_engine import (
    FAIL_CLOSED_SLEEVE_WEIGHTS,
    REGIME_CORRELATION_CRISIS,
    REGIME_GROSS_CAP,
    REGIME_LIQUIDITY_CRUNCH,
    REGIME_MEAN_REVERTING,
    REGIME_SLEEVE_TILTS,
    REGIME_TRENDING_CALM,
    REGIME_UNDETERMINED,
    REGIME_VOL_EXPANSION,
    REGIMES,
    SLEEVES,
    STRATEGIC_BASELINE_WEIGHTS,
    RegimeDetectorConfig,
    RegimeInputError,
    build_regime_snapshot,
    classify_market_regime,
    compute_absorption_ratio,
    compute_trend_strength,
    compute_turbulence_index,
    compute_vol_ratio,
    jacobi_eigen,
    mahalanobis_turbulence,
    regime_digest_series,
    sample_mean_covariance,
    verify_regime_snapshot,
)
from apex.replay_harness import prove_causality

ROOT = Path(__file__).resolve().parents[1]
NOW = engine.SAMPLE_NOW_MS
HOUR = 3_600_000
SMALL = RegimeDetectorConfig(fast_window=6, slow_window=10, min_window=4)
ASSETS4 = ("BTC", "ETH", "SOL", "HYPE")


# --------------------------------------------------------------------------- fixtures


def _noise_rows(t: int, n: int, seed: int, *, beta: D = D(0), scale: D = D("0.01")) -> list[list[D]]:
    """Deterministic uniform-noise factor returns: r = scale * (beta * f + e), f and e in [-1, 1]."""
    rng = random.Random(seed)
    unit = D(10_000)
    rows = []
    for _ in range(t):
        f = D(rng.randint(-10_000, 10_000)) / unit
        rows.append([
            (scale * (beta * f + D(rng.randint(-10_000, 10_000)) / unit)).quantize(D("0.00000001"))
            for _ in range(n)
        ])
    return rows


def _frames(rows: list[list[D]], assets=ASSETS4, end: int = NOW) -> list[dict]:
    n = len(rows)
    return [
        {"close_ts_ms": end - (n - 1 - i) * HOUR, "returns": dict(zip(assets, row))}
        for i, row in enumerate(rows)
    ]


def _small_frames(n_bars: int = 14, seed: int = 3, beta: D = D("0.5")) -> list[dict]:
    return _frames(_noise_rows(n_bars, len(ASSETS4), seed, beta=beta))


def _hadamard(order: int) -> list[list[int]]:
    h = [[1]]
    while len(h) < order:
        h = [row + row for row in h] + [row + [-x for x in row] for row in h]
    return h


def _det(matrix: list[list[D]]) -> D:
    with localcontext() as ctx:
        ctx.prec = 60
        a = [row[:] for row in matrix]
        n = len(a)
        det = D(1)
        for col in range(n):
            pivot = max(range(col, n), key=lambda r: abs(a[r][col]))
            if a[pivot][col] == 0:
                return D(0)
            if pivot != col:
                a[col], a[pivot] = a[pivot], a[col]
                det = -det
            det *= a[col][col]
            for r in range(col + 1, n):
                factor = a[r][col] / a[col][col]
                for c in range(col, n):
                    a[r][c] -= factor * a[col][c]
        return det


def _metrics(snap: dict) -> tuple:
    return (
        snap["regime"], snap["absorption_ratio"], snap["ar_shift_z"], snap["turbulence_index"],
        snap["vol_ratio"], snap["trend_strength"], snap["advisory_sleeve_weights"],
        snap["recommended_gross_cap_multiplier"],
    )


def _reasons(snap: dict) -> set[str]:
    return {r["reason"] for r in snap["rejections"]}


# --------------------------------------------------------------------------- safety & purity


def test_module_constants_and_zero_live_or_network_imports():
    assert engine.PAPER_SHADOW_ONLY is True
    assert engine.LIVE_ORDER_CAPABLE is False
    assert engine.SCHEMA == "apex.regime_detector.v1"
    source = Path(engine.__file__).read_text(encoding="utf-8")
    imported: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
    banned_roots = {"socket", "ssl", "urllib", "http", "requests", "httpx", "aiohttp", "websocket", "websockets",
                    "subprocess", "numpy", "pandas", "scipy"}
    assert not {name for name in imported if name.split(".")[0] in banned_roots}
    assert not any(name.startswith("apex.live") for name in imported)
    assert not any(name.startswith("apex.") for name in imported)
    for banned in ("time.time", "datetime.now", "utcnow", "getenv", "os.environ"):
        assert banned not in source


def test_sleeve_tables_are_exact_simplexes_and_caps_ladder():
    for table in (STRATEGIC_BASELINE_WEIGHTS, FAIL_CLOSED_SLEEVE_WEIGHTS, *REGIME_SLEEVE_TILTS.values()):
        assert tuple(table) == SLEEVES
        assert sum(table.values(), D(0)) == D("1.00")
    assert set(REGIME_SLEEVE_TILTS) == set(REGIMES)
    assert REGIME_GROSS_CAP[REGIME_MEAN_REVERTING] == REGIME_GROSS_CAP[REGIME_TRENDING_CALM] == D("1.00")
    assert REGIME_GROSS_CAP[REGIME_LIQUIDITY_CRUNCH] == D("0.25")
    ladder = [REGIME_GROSS_CAP[r] for r in REGIMES]
    assert ladder == sorted(ladder)  # precedence order is monotone non-decreasing in allowed gross


# --------------------------------------------------------------------------- Jacobi eigen solver


def test_jacobi_recovers_known_tridiagonal_eigenpairs_and_orthonormal_vectors():
    a = [[D(2), D(-1), D(0)], [D(-1), D(2), D(-1)], [D(0), D(-1), D(2)]]
    values, vectors = jacobi_eigen(a)
    with localcontext() as ctx:
        ctx.prec = 50
        root2 = D(2).sqrt()
        expected = [D(2) + root2, D(2), D(2) - root2]
        for got, want in zip(values, expected):
            assert abs(got - want) < D("1e-20")
        for lam, vec in zip(values, vectors):
            residual = max(abs(sum(a[i][j] * vec[j] for j in range(3)) - lam * vec[i]) for i in range(3))
            assert residual < D("1e-20")
        for i in range(3):
            for j in range(3):
                dot = sum(vectors[i][k] * vectors[j][k] for k in range(3))
                assert abs(dot - (1 if i == j else 0)) < D("1e-20")


def test_jacobi_eigenvalues_match_trace_and_determinant_of_sample_covariance():
    rows = _noise_rows(40, 6, seed=11, beta=D("0.7"))
    _, cov = sample_mean_covariance(rows)
    values, _ = jacobi_eigen(cov, with_vectors=False)
    assert values == sorted(values, reverse=True)
    assert all(v > 0 for v in values)
    with localcontext() as ctx:
        ctx.prec = 60
        trace = sum(cov[i][i] for i in range(6))
        assert abs(sum(values) - trace) / trace < D("1e-30")
        product = D(1)
        for v in values:
            product *= v
        det = _det(cov)
        assert abs(product - det) / det < D("1e-15")


@pytest.mark.parametrize(
    "matrix, reason",
    [
        ([[1, 2], [3, 4]], "matrix_not_symmetric"),
        ([[1, 2, 3], [2, 1]], "matrix_not_square"),
        ([[1, float("nan")], [float("nan"), 1]], "non_finite_number"),
        ([[1, D("Infinity")], [D("Infinity"), 1]], "non_finite_number"),
        ([[True, 0], [0, 1]], "invalid_number"),
        ([], "invalid_matrix"),
    ],
)
def test_jacobi_rejects_malformed_matrices(matrix, reason):
    with pytest.raises(RegimeInputError) as err:
        jacobi_eigen(matrix)
    assert err.value.reason == reason


# --------------------------------------------------------------------------- Component 1: absorption ratio


def test_absorption_ratio_one_factor_lockstep_is_exactly_one():
    factor = [row[0] for row in _noise_rows(30, 1, seed=5)]
    identical = [[f, f, f, f] for f in factor]
    betas = (D(1), D(2), D("0.5"), D(3))
    scaled = [[b * f for b in betas] for f in factor]
    for rows in (identical, scaled):
        out = compute_absorption_ratio(rows, NOW)
        assert out["absorption_ratio"] == D("1.000000")
        assert out["eigenvalue_shares"][0] == D("1.00000000")
        assert out["top_k"] == 1 and out["n_assets"] == 4 and out["now_ms"] == NOW


def test_absorption_ratio_independent_equal_vol_assets_equals_k_over_n():
    cfg = RegimeDetectorConfig(fast_window=8, slow_window=10, min_window=8)
    h8 = _hadamard(8)
    rows5 = [[D(x) * D("0.01") for x in row[1:6]] for row in h8]  # orthogonal zero-mean equal-norm columns
    out = compute_absorption_ratio(rows5, NOW, cfg=cfg)
    assert out["top_k"] == 1
    assert out["absorption_ratio"] == D("0.200000")  # k / N = 1 / 5
    assert out["eigenvalue_shares"] == [D("0.20000000")] * 5
    assert out["ar_shift_z"] is None and out["ar_reference_count"] == 0  # T < slow_window
    assert compute_absorption_ratio(rows5, NOW, cfg=cfg, top_k=3)["absorption_ratio"] == D("0.600000")

    cfg16 = RegimeDetectorConfig(fast_window=16, slow_window=18, min_window=16)
    rows10 = [[D(x) * D("0.02") for x in row[1:11]] for row in _hadamard(16)]
    out10 = compute_absorption_ratio(rows10, NOW, cfg=cfg16)
    assert out10["top_k"] == 2  # ceil(0.20 * 10)
    assert out10["absorption_ratio"] == D("0.200000")
    half = RegimeDetectorConfig(fast_window=16, slow_window=18, min_window=16, top_k_fraction=D("0.5"))
    assert compute_absorption_ratio(rows10, NOW, cfg=half)["absorption_ratio"] == D("0.500000")


def test_ar_shift_z_spikes_on_sudden_coupling_but_not_on_stable_structure():
    cfg = RegimeDetectorConfig(fast_window=6, slow_window=18, min_window=4)
    independent = _noise_rows(18, 4, seed=21)
    lockstep_tail = [[f, f, f, f] for f in (row[0] for row in _noise_rows(6, 1, seed=22))]
    coupled = independent[:12] + lockstep_tail
    spike = compute_absorption_ratio(coupled, NOW, cfg=cfg)
    assert spike["absorption_ratio"] == D("1.000000")
    assert spike["ar_reference_count"] == 12
    assert spike["ar_shift_z"] > D("2.0")
    calm = compute_absorption_ratio(independent, NOW, cfg=cfg)
    assert abs(calm["ar_shift_z"]) < D("2.0")
    assert calm["absorption_ratio"] < D("0.75")


@pytest.mark.parametrize(
    "rows, reason",
    [
        ([[D("0.01"), float("nan"), D("0.02")]] * 12, "non_finite_number"),
        ([[D("0.01"), float("inf"), D("0.02")]] * 12, "non_finite_number"),
        ([[D("0.01"), D("-Infinity"), D("0.02")]] * 12, "non_finite_number"),
        ([[D("0.01"), D("sNaN"), D("0.02")]] * 12, "non_finite_number"),
        ([[D("0.01"), True, D("0.02")]] * 12, "invalid_number"),
        ([[D("0.01"), "abc", D("0.02")]] * 12, "invalid_number"),
        ([[D("0.01"), D("-1"), D("0.02")]] * 12, "implausible_return"),
        ([[D("0.01"), D("0.02"), D("0.03")]] * 11 + [[D("0.01"), D("0.02")]], "ragged_matrix"),
        ([[D("0.01"), D("0.02")]] * 12, "insufficient_assets"),
        ([[D("0.01"), D("0.02"), D("0.03")]] * 3, "insufficient_history"),
        ([[D(0), D(0), D(0)]] * 12, "degenerate_covariance"),
        ("not a matrix", "invalid_matrix"),
    ],
)
def test_compute_functions_fail_closed_on_bad_matrices(rows, reason):
    with pytest.raises(RegimeInputError) as err:
        compute_absorption_ratio(rows, NOW, cfg=SMALL)
    assert err.value.reason == reason


def test_top_k_and_clock_validation():
    rows = _noise_rows(12, 4, seed=1)
    with pytest.raises(RegimeInputError) as err:
        compute_absorption_ratio(rows, NOW, cfg=SMALL, top_k=4)
    assert err.value.reason == "top_k_exceeds_assets"
    for bad_now in (True, -1, 1.5, engine.MAX_NOW_MS + 1, "1"):
        with pytest.raises(ValueError):
            compute_absorption_ratio(rows, bad_now, cfg=SMALL)
        with pytest.raises(ValueError):
            build_regime_snapshot(_small_frames(), bad_now, cfg=SMALL)


# --------------------------------------------------------------------------- Component 2: turbulence


def _correlated_history(seed: int = 31, t: int = 40) -> list[list[D]]:
    return _noise_rows(t, 4, seed, beta=D(2))  # rho ~ 0.8 equicorrelation


def test_turbulence_moments_exclude_the_current_bar_and_older_history():
    history = _correlated_history()
    current = [D("0.015"), D("-0.004"), D("0.020"), D("0.001")]
    cfg = RegimeDetectorConfig(fast_window=10, slow_window=30, min_window=10)
    out = compute_turbulence_index(history, current, NOW, cfg=cfg)
    assert out["history_bars"] == 30
    mean, cov = sample_mean_covariance(history[-30:])
    assert out["turbulence_index"] == mahalanobis_turbulence(current, mean, cov, cfg=cfg)
    # A leaky estimator that lets bar t into its own moments reads a smaller distance.
    mean_in, cov_in = sample_mean_covariance(history[-30:] + [current])
    assert mahalanobis_turbulence(current, mean_in, cov_in, cfg=cfg) < out["turbulence_index"]
    # Bars older than slow_window never enter the moments.
    wild = [[D("0.5"), D("-0.4"), D("0.3"), D("-0.2")]] * 7
    assert compute_turbulence_index(wild + history, current, NOW, cfg=cfg) == out


def test_turbulence_spikes_on_magnitude_shock():
    history = _correlated_history()
    mean, cov = sample_mean_covariance(history)
    with localcontext() as ctx:
        ctx.prec = 50
        current = [mean[j] + D(6) * cov[j][j].sqrt() for j in range(4)]  # aligned with the common factor
    out = compute_turbulence_index(history, current, NOW, cfg=RegimeDetectorConfig(fast_window=10, slow_window=40, min_window=10))
    assert out["turbulence_spike"] is True
    assert out["turbulence_index"] >= D("3.0")
    assert out["shock_type"] == "MAGNITUDE"
    assert out["correlation_surprise"] < D("1")
    assert out["magnitude_surprise"] > D("30")


def test_turbulence_spikes_on_correlation_inversion_with_modest_individual_moves():
    history = _correlated_history()
    cfg = RegimeDetectorConfig(fast_window=10, slow_window=40, min_window=10)
    mean, cov = sample_mean_covariance(history)
    with localcontext() as ctx:
        ctx.prec = 50
        signs = (1, -1, 1, -1)
        current = [mean[j] + D("1.5") * signs[j] * cov[j][j].sqrt() for j in range(4)]
    out = compute_turbulence_index(history, current, NOW, cfg=cfg)
    assert out["magnitude_surprise"] < D("3.0")  # each asset alone moved only ~1.5 sd
    assert out["turbulence_spike"] is True
    assert out["turbulence_index"] >= D("3.0")
    assert out["shock_type"] == "CORRELATION_INVERSION"
    assert out["correlation_surprise"] >= D("1.5")


def test_turbulence_is_zero_at_the_mean_and_rejects_bad_inputs():
    history = _correlated_history()
    cfg = RegimeDetectorConfig(fast_window=10, slow_window=40, min_window=10)
    mean, _ = sample_mean_covariance(history)
    calm = compute_turbulence_index(history, mean, NOW, cfg=cfg)
    assert calm["turbulence_index"] == D("0.000000")
    assert calm["turbulence_spike"] is False and calm["shock_type"] == "NONE"
    for bad, reason in (([D("0.01"), float("nan"), D(0), D(0)], "non_finite_number"),
                        ([D("0.01"), False, D(0), D(0)], "invalid_number"),
                        ([D("0.01"), D(0), D(0)], "dimension_mismatch")):
        with pytest.raises(RegimeInputError) as err:
            compute_turbulence_index(history, bad, NOW, cfg=cfg)
        assert err.value.reason == reason
    with pytest.raises(RegimeInputError) as err:
        compute_turbulence_index(history[:5], mean, NOW, cfg=cfg)
    assert err.value.reason == "insufficient_history"


# --------------------------------------------------------------------------- Component 3: vol, trend, classifier


def test_vol_ratio_and_trend_strength_primitives():
    flat_vol = [[D("0.01") * (1 if t % 2 else -1)] * 4 for t in range(20)]
    vol = compute_vol_ratio(flat_vol, NOW, cfg=SMALL)
    assert vol["vol_ratio"] == D("1.000000")
    burst = _noise_rows(30, 4, seed=8, scale=D("0.002")) + _noise_rows(6, 4, seed=9, scale=D("0.02"))
    assert compute_vol_ratio(burst, NOW, cfg=SMALL)["vol_ratio"] >= D("1.5")

    trend = compute_trend_strength([[D("0.004")] * 4] * 20, NOW, cfg=SMALL)
    assert trend["trend_strength"] == D("1.000000")
    assert trend["variance_ratio"] == D("1.000000")  # zero variance falls back to neutral VR
    zigzag = compute_trend_strength(flat_vol, NOW, cfg=SMALL)
    assert zigzag["trend_strength"] == D("0.000000")
    assert zigzag["variance_ratio"] == D("0.000000")  # perfect bar-to-bar reversal


CALM = {"absorption_ratio": D("0.30"), "turbulence_index": D("0.8"), "vol_ratio": D("1.0"), "trend_strength": D("0.10")}


@pytest.mark.parametrize(
    "overrides, regime, triggers",
    [
        ({"absorption_ratio": D("0.85"), "turbulence_index": D("2.0"), "spread_mult": D("4.0")},
         REGIME_LIQUIDITY_CRUNCH, {"absorption_high", "spread_crunch"}),
        ({"absorption_ratio": D("0.80"), "turbulence_index": D("15")},
         REGIME_LIQUIDITY_CRUNCH, {"absorption_high", "turbulence_extreme", "turbulence_spike"}),
        ({"absorption_ratio": D("0.80"), "funding_dispersion_bp": D("150")},
         REGIME_LIQUIDITY_CRUNCH, {"absorption_high", "funding_dispersion_extreme"}),
        ({"absorption_ratio": D("0.50"), "turbulence_index": D("5.0")},
         REGIME_CORRELATION_CRISIS, {"turbulence_spike"}),
        ({"absorption_ratio": D("0.95")}, REGIME_CORRELATION_CRISIS, {"absorption_critical", "absorption_high"}),
        ({"absorption_ratio": D("0.78"), "ar_shift_z": D("3.0")},
         REGIME_CORRELATION_CRISIS, {"absorption_high", "ar_shift_spike"}),
        ({"vol_ratio": D("1.80")}, REGIME_VOL_EXPANSION, {"vol_expansion"}),
        ({"ar_shift_z": D("3.0"), "vol_ratio": D("1.6")}, REGIME_VOL_EXPANSION, {"ar_shift_spike", "vol_expansion"}),
        ({"trend_strength": D("0.70")}, REGIME_TRENDING_CALM, {"trend_persistence"}),
        ({}, REGIME_MEAN_REVERTING, set()),
    ],
)
def test_classifier_reaches_all_five_regimes_with_exact_sleeve_simplex(overrides, regime, triggers):
    out = classify_market_regime(**{**CALM, **overrides}, now_ms=NOW)
    assert out["regime"] == regime
    assert set(out["triggers"]) == triggers
    weights = out["advisory_sleeve_weights"]
    assert tuple(weights) == SLEEVES
    assert sum(weights.values(), D(0)) == D("1.00")
    assert all(w >= 0 and w == w.quantize(D("0.01")) for w in weights.values())
    assert D(50) <= out["confidence_pct"] <= D(100)
    assert out["recommended_gross_cap_multiplier"] == REGIME_GROSS_CAP[regime]


def test_decisive_metrics_give_full_tilt_and_full_confidence():
    out = classify_market_regime(absorption_ratio=D("0.10"), turbulence_index=D("0.5"), vol_ratio=D("0.5"),
                                 trend_strength=D("0.05"), now_ms=NOW)
    assert out["regime"] == REGIME_MEAN_REVERTING
    assert out["confidence_pct"] == D("100.00")
    assert out["advisory_sleeve_weights"] == REGIME_SLEEVE_TILTS[REGIME_MEAN_REVERTING]
    crunch = classify_market_regime(absorption_ratio=D("1"), turbulence_index=D("40"), vol_ratio=D("3"),
                                    trend_strength=D("0.05"), spread_mult=D("9"), now_ms=NOW)
    assert crunch["regime"] == REGIME_LIQUIDITY_CRUNCH
    assert crunch["advisory_sleeve_weights"] == REGIME_SLEEVE_TILTS[REGIME_LIQUIDITY_CRUNCH]
    assert crunch["recommended_gross_cap_multiplier"] == D("0.25")


def test_sleeve_weights_are_continuous_across_a_regime_boundary_while_gross_cap_steps_down():
    below = classify_market_regime(**{**CALM, "vol_ratio": D("1.4999")}, now_ms=NOW)
    above = classify_market_regime(**{**CALM, "vol_ratio": D("1.5001")}, now_ms=NOW)
    assert below["regime"] == REGIME_MEAN_REVERTING and above["regime"] == REGIME_VOL_EXPANSION
    assert below["advisory_sleeve_weights"] == above["advisory_sleeve_weights"] == STRATEGIC_BASELINE_WEIGHTS
    assert below["confidence_pct"] <= D("50.01") and above["confidence_pct"] <= D("50.01")
    assert below["recommended_gross_cap_multiplier"] == D("1.00")
    assert above["recommended_gross_cap_multiplier"] == D("0.75")


def test_liquidity_stress_overlay_caps_gross_without_coupling():
    out = classify_market_regime(**CALM, spread_mult=D("4.0"), now_ms=NOW)
    assert out["regime"] == REGIME_MEAN_REVERTING
    assert out["recommended_gross_cap_multiplier"] == D("0.50")
    assert "liquidity_stress_overlay" in out["triggers"]


@pytest.mark.parametrize(
    "overrides, reason",
    [
        ({"absorption_ratio": float("nan")}, "non_finite_number"),
        ({"turbulence_index": D("Infinity")}, "non_finite_number"),
        ({"vol_ratio": True}, "invalid_number"),
        ({"absorption_ratio": D("1.01")}, "out_of_range"),
        ({"trend_strength": D("1.5")}, "out_of_range"),
        ({"turbulence_index": D("-0.1")}, "negative_value"),
        ({"spread_mult": D("0")}, "non_positive_value"),
        ({"funding_dispersion_bp": D("-5")}, "negative_value"),
        ({"ar_shift_z": D("NaN")}, "non_finite_number"),
    ],
)
def test_classifier_rejects_bad_metrics(overrides, reason):
    with pytest.raises(RegimeInputError) as err:
        classify_market_regime(**{**CALM, **overrides}, now_ms=NOW)
    assert err.value.reason == reason


# --------------------------------------------------------------------------- Component 4: snapshot


@pytest.mark.parametrize("scenario", REGIMES)
def test_offline_scenarios_classify_end_to_end(scenario):
    snap = engine.offline_sample_snapshot(scenario)
    assert verify_regime_snapshot(snap) is True
    assert snap["fail_closed"] is False and snap["rejections"] == []
    assert snap["regime"] == scenario
    assert snap["recommended_gross_cap_multiplier"] == format(REGIME_GROSS_CAP[scenario], "f")
    assert sum((D(w) for w in snap["advisory_sleeve_weights"].values()), D(0)) == D("1.00")
    assert snap["window"]["bars"] == 181 and snap["window"]["n_assets"] == 8
    assert snap["diagnostics"]["top_k"] == 2
    if scenario == REGIME_CORRELATION_CRISIS:
        assert snap["turbulence_spike"] is True
        assert snap["diagnostics"]["shock_type"] == "CORRELATION_INVERSION"
    if scenario == REGIME_LIQUIDITY_CRUNCH:
        assert D(snap["absorption_ratio"]) >= D("0.75")
        assert "spread_crunch" in snap["triggers"]


def test_snapshot_fails_closed_on_insufficient_history():
    snap = build_regime_snapshot(_small_frames(n_bars=10), NOW, cfg=SMALL)  # needs slow_window + 1 = 11
    assert snap["fail_closed"] is True
    assert snap["regime"] == REGIME_UNDETERMINED
    assert snap["recommended_gross_cap_multiplier"] == "0.00"
    assert snap["confidence_pct"] == "0.00"
    assert snap["advisory_sleeve_weights"] == {s: format(w, "f") for s, w in FAIL_CLOSED_SLEEVE_WEIGHTS.items()}
    assert snap["absorption_ratio"] is None and snap["turbulence_index"] is None
    assert _reasons(snap) == {"insufficient_history"}
    assert verify_regime_snapshot(snap) is True
    empty = build_regime_snapshot([], NOW, cfg=SMALL)
    assert empty["fail_closed"] is True and empty["window"] is None
    assert build_regime_snapshot("garbage", NOW, cfg=SMALL)["rejections"][0]["reason"] == "malformed_return_frames"


@pytest.mark.parametrize(
    "bad, reason",
    [
        (float("nan"), "non_finite_number"),
        (float("inf"), "non_finite_number"),
        (float("-inf"), "non_finite_number"),
        (D("NaN"), "non_finite_number"),
        (D("sNaN"), "non_finite_number"),
        (D("Infinity"), "non_finite_number"),
        (True, "invalid_number"),
        (False, "invalid_number"),
        (None, "invalid_number"),
        ("abc", "invalid_number"),
        (D("-1.5"), "implausible_return"),
        (D("1e500"), "implausible_magnitude"),
    ],
)
def test_snapshot_bad_value_drops_bar_and_gap_fails_closed(bad, reason):
    frames = _small_frames()
    frames[-4]["returns"]["ETH"] = bad
    snap = build_regime_snapshot(frames, NOW, cfg=SMALL)
    assert snap["fail_closed"] is True and snap["regime"] == REGIME_UNDETERMINED
    dropped = [r for r in snap["rejections"] if r["frame_index"] == len(frames) - 4]
    assert dropped and dropped[0]["reason"] == reason
    assert "bar_gap_in_window" in _reasons(snap)
    assert verify_regime_snapshot(snap) is True


def test_snapshot_latest_bar_corruption_and_staleness():
    frames = _small_frames()
    frames[-1]["returns"]["SOL"] = float("nan")
    # One bar old is still within max_bar_age_ms: last good window is used, the drop is recorded.
    held = build_regime_snapshot(frames, NOW, cfg=SMALL)
    assert held["fail_closed"] is False
    assert held["window"]["last_close_ts_ms"] == NOW - HOUR
    assert _reasons(held) == {"non_finite_number"}
    stale = build_regime_snapshot(frames, NOW + 1, cfg=SMALL)
    assert stale["fail_closed"] is True and "stale_latest_bar" in _reasons(stale)
    clean_stale = build_regime_snapshot(_small_frames(), NOW + 2 * HOUR, cfg=SMALL)
    assert clean_stale["fail_closed"] is True and _reasons(clean_stale) == {"stale_latest_bar"}


def test_future_out_of_order_and_duplicate_bars_never_change_metrics():
    frames = _small_frames()
    base = build_regime_snapshot(frames, NOW, cfg=SMALL)
    assert base["fail_closed"] is False

    future = frames + [{"close_ts_ms": NOW + HOUR, "returns": {a: D("0.9") for a in ASSETS4}}]
    with_future = build_regime_snapshot(future, NOW, cfg=SMALL)
    assert _metrics(with_future) == _metrics(base)
    assert _reasons(with_future) == {"future_bar"}

    late = frames + [{"close_ts_ms": NOW - 5 * HOUR, "returns": {a: D("0.3") for a in ASSETS4}}]
    with_late = build_regime_snapshot(late, NOW, cfg=SMALL)
    assert _metrics(with_late) == _metrics(base) and _reasons(with_late) == {"non_monotonic_timestamp"}

    dup = frames + [dict(frames[-1])]
    with_dup = build_regime_snapshot(dup, NOW, cfg=SMALL)
    assert _metrics(with_dup) == _metrics(base) and _reasons(with_dup) == {"duplicate_bar"}

    conflict = frames + [{"close_ts_ms": NOW, "returns": {a: D("0.02") for a in ASSETS4}}]
    with_conflict = build_regime_snapshot(conflict, NOW, cfg=SMALL)
    assert with_conflict["fail_closed"] is True and "conflicting_duplicate_bar" in _reasons(with_conflict)


def test_open_labelled_bars_match_close_labelled_bars():
    frames = _small_frames()
    opened = [{"open_ts_ms": f["close_ts_ms"] - HOUR, "returns": f["returns"]} for f in frames]
    assert build_regime_snapshot(opened, NOW, cfg=SMALL) == build_regime_snapshot(frames, NOW, cfg=SMALL)
    conflicting = [dict(f) for f in frames]
    conflicting[-1]["open_ts_ms"] = conflicting[-1]["close_ts_ms"]  # claims the bar opened at its own close
    snap = build_regime_snapshot(conflicting, NOW, cfg=SMALL)
    assert "conflicting_bar_labels" in _reasons(snap)
    missing = [dict(f) for f in frames]
    del missing[3]["close_ts_ms"]
    assert "missing_timestamp" in _reasons(build_regime_snapshot(missing, NOW, cfg=SMALL))


def test_asset_set_mismatch_and_too_few_assets_fail_closed():
    frames = _small_frames()
    del frames[-3]["returns"]["HYPE"]
    snap = build_regime_snapshot(frames, NOW, cfg=SMALL)
    assert snap["fail_closed"] is True and "asset_set_mismatch" in _reasons(snap)
    two = _frames(_noise_rows(14, 2, seed=4), assets=("BTC", "ETH"))
    assert "insufficient_assets" in _reasons(build_regime_snapshot(two, NOW, cfg=SMALL))


@pytest.mark.parametrize(
    "kwargs, field, reason",
    [
        ({"spread_mult": float("nan")}, "spread_mult", "non_finite_number"),
        ({"spread_mult": D(0)}, "spread_mult", "non_positive_value"),
        ({"spread_mult": True}, "spread_mult", "invalid_number"),
        ({"funding_dispersion_bp": D("-1")}, "funding_dispersion_bp", "negative_value"),
        ({"funding_dispersion_bp": D("Infinity")}, "funding_dispersion_bp", "non_finite_number"),
    ],
)
def test_invalid_optional_stress_inputs_fail_closed(kwargs, field, reason):
    snap = build_regime_snapshot(_small_frames(), NOW, cfg=SMALL, **kwargs)
    assert snap["fail_closed"] is True
    assert {"reason": reason, "field": field, "frame_index": None, "detail": None} in snap["rejections"]


def test_forbidden_keys_dropped_and_wallet_like_asset_ids_masked():
    frames = _small_frames()
    frames[2]["api_key"] = "nope"
    snap = build_regime_snapshot(frames, NOW, cfg=SMALL)
    assert {"reason": "forbidden_key", "field": None, "frame_index": 2, "detail": None} in snap["rejections"]

    address = "0x" + "ab12" + "c" * 32 + "ef34"
    masked = [{"close_ts_ms": f["close_ts_ms"], "returns": {address if a == "HYPE" else a: v for a, v in f["returns"].items()}}
              for f in _small_frames()]
    snap = build_regime_snapshot(masked, NOW, cfg=SMALL)
    assert snap["fail_closed"] is False
    assert "0xab12...ef34" in snap["window"]["assets"]
    assert address not in engine.canonical_json(snap)
    assert not engine._has_forbidden_keys(snap)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"fast_window": 3},
        {"min_window": 3},
        {"slow_window": 21},
        {"fast_window": True},
        {"ewma_fast_lambda": D("0.995")},
        {"ewma_slow_lambda": D("1")},
        {"ar_high": D("0.95")},
        {"ar_critical": D("1.1")},
        {"ridge": D(0)},
        {"turbulence_threshold": float("nan")},
        {"turbulence_extreme": D("2")},
        {"vol_expansion_ratio": D("1.0")},
        {"trend_threshold": D("1.5")},
        {"top_k": 0},
        {"top_k_fraction": D("1.2")},
        {"max_bar_age_ms": -1},
        {"variance_ratio_q": 29},
        {"variance_ratio_q": 1},
    ],
)
def test_invalid_config_raises(kwargs):
    with pytest.raises(ValueError):
        RegimeDetectorConfig(**kwargs)


def test_mapping_config_resolution_and_forbidden_config_keys():
    snap = build_regime_snapshot(_small_frames(), NOW, cfg={"fast_window": 6, "slow_window": 10, "min_window": 4})
    assert snap == build_regime_snapshot(_small_frames(), NOW, cfg=SMALL)
    for bad in ({"api_key": "x"}, {"unknown": 1}, "cfg"):
        with pytest.raises(ValueError):
            build_regime_snapshot(_small_frames(), NOW, cfg=bad)


def test_snapshot_verification_detects_tampering():
    snap = build_regime_snapshot(_small_frames(), NOW, cfg=SMALL, spread_mult=D("1.2"))
    assert verify_regime_snapshot(snap) is True
    assert verify_regime_snapshot(json.loads(engine.canonical_json(snap))) is True
    tampered = [
        {**snap, "regime": REGIME_TRENDING_CALM if snap["regime"] != REGIME_TRENDING_CALM else REGIME_MEAN_REVERTING},
        {**snap, "recommended_gross_cap_multiplier": "1.00" if snap["recommended_gross_cap_multiplier"] != "1.00" else "0.50"},
        {**snap, "advisory_sleeve_weights": {**snap["advisory_sleeve_weights"], "prop_mm": "0.90"}},
        {**snap, "turbulence_index": "0.000000"},
        {**snap, "live_order_capable": True},
        {**snap, "paper_shadow_only": False},
        {**snap, "schema": "apex.regime_detector.v0"},
        {**snap, "regime": "MOON"},
        {**snap, "snapshot_sha256": "0" * 64},
        {**snap, "snapshot_sha256": "xyz"},
    ]
    for doc in tampered:
        assert verify_regime_snapshot(doc) is False
    assert verify_regime_snapshot("not a mapping") is False


def test_snapshot_is_deterministic_and_ambient_context_invariant():
    frames = _small_frames()
    first = build_regime_snapshot(frames, NOW, cfg=SMALL, funding_dispersion_bp=D("12.5"))
    assert build_regime_snapshot(frames, NOW, cfg=SMALL, funding_dispersion_bp=D("12.5")) == first
    with localcontext() as ctx:
        ctx.prec = 5
        ctx.rounding = ROUND_UP
        assert build_regime_snapshot(frames, NOW, cfg=SMALL, funding_dispersion_bp=D("12.5")) == first
        assert verify_regime_snapshot(first) is True
    assert first["funding_dispersion_bp"] == "12.5000"


# --------------------------------------------------------------------------- causality proof


def _replay_frames() -> list[dict]:
    rows = _noise_rows(24, 4, seed=41, beta=D("1.5"))
    with localcontext() as ctx:
        ctx.prec = 50
        rows[18] = [D("0.03"), D("-0.03"), D("0.03"), D("-0.03")]  # correlation inversion mid-replay
    frames = _frames(rows)
    for i in (5, 12, 19):
        frames[i]["spread_mult"] = D("1.5") + D(i) / D(10)
    return frames


REPLAY_CUTS = (1, 5, 10, 11, 12, 15, 18, 19, 22, 23)


def test_regime_digest_series_passes_prove_causality():
    frames = _replay_frames()
    series = regime_digest_series(frames, cfg=SMALL)
    assert len(series) == len(frames) and len(set(series)) == len(series)
    proof = prove_causality(lambda rows: regime_digest_series(rows, cfg=SMALL), frames, cuts=REPLAY_CUTS, seed=42)
    assert proof["passed"] is True
    assert proof["offending_index"] is None
    assert sorted(proof["prefix_sha256"]) == list(REPLAY_CUTS)


def test_leaky_full_sample_covariance_control_fails_prove_causality():
    frames = _replay_frames()
    permissive = RegimeDetectorConfig(fast_window=6, slow_window=10, min_window=4, max_abs_return=D("1e9"))

    def leaky_full_sample_turbulence(rows):
        vectors = [[D(str(frame["returns"][a])) for a in ASSETS4] for frame in rows]
        if len(vectors) < 2:
            return [D(0)] * len(vectors)
        mean, cov = sample_mean_covariance(vectors, cfg=permissive)  # uses the WHOLE sample, future included
        return [mahalanobis_turbulence(v, mean, cov, cfg=permissive) for v in vectors]

    leaky = prove_causality(leaky_full_sample_turbulence, frames, cuts=REPLAY_CUTS, seed=42)
    assert leaky["passed"] is False
    assert leaky["offending_index"] == 0


def test_digest_series_survives_malformed_frames_and_clock_rewinds():
    frames = _small_frames()
    mixed = frames[:5] + ["garbage", {"returns": {}}, {"close_ts_ms": True}, frames[2], {"now_ms": -1}] + frames[5:]
    series = regime_digest_series(mixed, cfg=SMALL)
    assert len(series) == len(mixed)
    assert all(isinstance(x, int) and not isinstance(x, bool) for x in series)
    # Rejected frames never advance the clock: the honest tail still produces real snapshots.
    tail = build_regime_snapshot(mixed, NOW, cfg=SMALL)
    assert series[-1] == int(tail["snapshot_sha256"], 16)


# --------------------------------------------------------------------------- CLI


def test_cli_offline_sample_writes_atomic_verifiable_snapshot(tmp_path):
    out_file = tmp_path / "nested" / "regime_detector.json"
    proc = subprocess.run(
        [sys.executable, "-X", "specialize=0", "-m", "apex.regime_detector_engine", "--offline-sample", "--out", str(out_file)],
        cwd=ROOT, capture_output=True, text=True, check=True,
    )
    assert out_file.is_file()
    assert [p.name for p in out_file.parent.iterdir()] == ["regime_detector.json"]  # no stray temp files
    doc = json.loads(out_file.read_text(encoding="utf-8"))
    assert doc == json.loads(proc.stdout)
    assert verify_regime_snapshot(doc) is True
    assert doc["schema"] == "apex.regime_detector.v1"
    assert doc["paper_shadow_only"] is True and doc["live_order_capable"] is False
    assert doc["regime"] == REGIME_CORRELATION_CRISIS
    assert doc["now_ms"] == NOW
    assert not engine._has_forbidden_keys(doc)


def test_cli_main_scenario_and_refuses_without_offline_flag(tmp_path, capsys):
    target = tmp_path / "crunch.json"
    target.write_text("old", encoding="utf-8")
    assert engine.main(["--offline-sample", "--scenario", REGIME_LIQUIDITY_CRUNCH, "--out", str(target)]) == 0
    doc = json.loads(target.read_text(encoding="utf-8"))
    assert doc["regime"] == REGIME_LIQUIDITY_CRUNCH and doc["recommended_gross_cap_multiplier"] == "0.25"
    assert json.loads(capsys.readouterr().out) == doc
    with pytest.raises(SystemExit):
        engine.main([])
