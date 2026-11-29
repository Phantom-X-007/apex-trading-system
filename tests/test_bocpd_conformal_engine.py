"""Comprehensive test suite for Wave 31-A: Online BOCPD + Adaptive Conformal Sizing Engine."""
from __future__ import annotations

import ast
import json
import math
import random
from decimal import Decimal
from pathlib import Path

import pytest

from apex import bocpd_conformal_engine as eng
from apex import intel_aggregator
from apex.bocpd_conformal_engine import (
    APEX_SLEEVES,
    APEX_STREAMS,
    AdaptiveConformalConfig,
    AdaptiveConformalSizer,
    BOCPDConfig,
    BOCPDDetector,
    BOCPDInputError,
    EXECUTION_MODE,
    HazardConfig,
    LIVE_ORDER_CAPABLE,
    MAX_SIZE_MULTIPLIER,
    MAX_STOP_WIDTH_MULTIPLIER,
    MIN_SIZE_MULTIPLIER,
    MIN_STOP_WIDTH_MULTIPLIER,
    MultiStreamRegimeSentinel,
    PAPER_SHADOW_ONLY,
    PoissonBOCPD,
    PoissonBOCPDConfig,
    SAMPLE_NOW_MS,
    SCHEMA,
    STATE_CHANGEPOINT_TRIGGER,
    STATE_POST_SHOCK_STABILIZING,
    STATE_STABLE,
    STATE_TRANSITION_WATCH,
    STATE_UNDETERMINED,
    bocpd_digest_series,
    build_bocpd_conformal_snapshot,
    is_viewer_safe_snapshot,
    live_order_capable,
    main as cli_main,
    synthetic_multistream_fixture,
    verify_bocpd_conformal_snapshot,
    verify_bocpd_prefix_causality,
)
from apex.replay_harness import prove_causality


def _sample_poisson(rng: random.Random, rate: float) -> int:
    limit = math.exp(-rate)
    k = 0
    prod = 1.0
    while True:
        k += 1
        prod *= rng.random()
        if prod <= limit:
            return k - 1


# --------------------------------------------------------------------------- 1. Lane A purity & markers

def test_lane_a_safety_markers_and_zero_live_or_network_imports() -> None:
    assert PAPER_SHADOW_ONLY is True
    assert LIVE_ORDER_CAPABLE is False
    assert live_order_capable is False
    assert EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert SCHEMA == "apex.bocpd_conformal.v1"

    src_path = Path(eng.__file__).resolve()
    tree = ast.parse(src_path.read_text(encoding="utf-8"))
    forbidden_roots = {"requests", "urllib", "http", "socket", "ssl", "aiohttp", "httpx", "ccxt", "subprocess", "web3"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("apex.live"), alias.name
                assert alias.name.split(".")[0] not in forbidden_roots, alias.name
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith("apex.live"), node.module
            assert node.module.split(".")[0] not in forbidden_roots, node.module


# --------------------------------------------------------------------------- 2. NIG Student-t BOCPD

def test_nig_bocpd_exact_first_step_and_sum_to_one_with_truncation() -> None:
    # Verify exact Adams & MacKay step 1 posterior: P(r_1 = 0) = H(0), P(r_1 = 1) = 1 - H(0)
    # because both branches share the single prior predictive density pi_1^(0).
    lam = Decimal("50")
    det = BOCPDDetector(hazard_lambda=lam, max_run_length=25, short_run_window=5)
    u1 = det.update(Decimal("0.42"))
    post1 = det.posterior()
    assert len(post1) == 2
    assert abs(post1[0] - (1.0 / 50.0)) < 1e-12
    assert abs(post1[1] - (49.0 / 50.0)) < 1e-12
    assert sum(det.posterior_decimal(), Decimal("0")) == Decimal("1")
    assert u1.posterior_sum == Decimal("1")

    # Run 180 bars past max_run_length=25 to exercise saturated tail-mass preservation.
    rng = random.Random(101)
    tail_seen = False
    for step in range(2, 181):
        upd = det.update(rng.gauss(0.0, 1.0))
        post_f = det.posterior()
        post_d = det.posterior_decimal()
        assert len(post_f) <= 26  # indices 0..25 inclusive
        assert abs(math.fsum(post_f) - 1.0) <= 1e-12
        assert sum(post_d, Decimal("0")) == Decimal("1")
        assert upd.posterior_sum == Decimal("1")
        assert all(p >= 0.0 for p in post_f)
        if step >= 30 and upd.tail_mass > Decimal("0.10"):
            tail_seen = True
    assert tail_seen, "Saturated tail bucket r >= max_run_length must preserve exact tail mass"


def test_nig_bocpd_detects_mean_step_change_within_7_bars_and_stabilizes() -> None:
    for seed in (11, 42, 77):
        rng = random.Random(seed)
        series = [rng.gauss(0.0, 1.0) for _ in range(80)] + [rng.gauss(3.5, 1.0) for _ in range(45)]
        det = BOCPDDetector(BOCPDConfig(hazard=HazardConfig(kind="constant", hazard_lambda=Decimal("80"))))
        updates = det.update_batch(series)

        # Pre-shift false alarms stay tightly controlled.
        pre_triggers = sum(1 for u in updates[:80] if u.regime_state == STATE_CHANGEPOINT_TRIGGER)
        assert pre_triggers <= 3, f"seed={seed}: too many pre-shift triggers ({pre_triggers})"

        # Changepoint must trigger within <= 7 bars of index 80.
        latency = next(
            (i - 80 + 1 for i in range(80, 125) if updates[i].regime_state == STATE_CHANGEPOINT_TRIGGER),
            None,
        )
        assert latency is not None and latency <= 7, f"seed={seed}: mean-shift latency={latency}"

        # Run-length MAP must collapse onto the new regime (<< 80).
        min_post_map = min(u.run_length_map for u in updates[80:90])
        assert min_post_map <= 7

        # After settling into the new regime, FSM enters POST_SHOCK_STABILIZING and returns to STABLE.
        post_states = {u.regime_state for u in updates[85:]}
        assert STATE_POST_SHOCK_STABILIZING in post_states
        assert updates[-1].regime_state == STATE_STABLE


def test_nig_bocpd_detects_volatility_step_change_within_7_bars() -> None:
    for seed in (7, 19, 55):
        rng = random.Random(seed)
        series = [rng.gauss(0.0, 1.0) for _ in range(100)] + [rng.gauss(0.0, 4.5) for _ in range(40)]
        det = BOCPDDetector()
        updates = det.update_batch(series)

        latency = next(
            (i - 100 + 1 for i in range(100, 140) if updates[i].regime_state == STATE_CHANGEPOINT_TRIGGER),
            None,
        )
        assert latency is not None and latency <= 7, f"seed={seed}: vol-shift latency={latency}"


def test_nig_bocpd_stationary_false_alarm_control_and_logistic_hazard() -> None:
    rng = random.Random(123)
    stationary = [rng.gauss(0.0, 1.0) for _ in range(500)]
    det = BOCPDDetector()
    updates = det.update_batch(stationary)
    false_triggers = sum(1 for u in updates if u.regime_state == STATE_CHANGEPOINT_TRIGGER)
    assert false_triggers / len(stationary) < 0.03, f"false alarm rate too high: {false_triggers}/500"
    assert sum(1 for u in updates if u.regime_state == STATE_STABLE) > 440

    # Logistic hazard: strictly increasing with run length when steepness > 0, bounded in (0, 1).
    log_haz = HazardConfig(
        kind="logistic",
        h_min=Decimal("0.005"),
        h_max=Decimal("0.12"),
        steepness=Decimal("0.10"),
        midpoint=Decimal("30"),
    )
    h_vals = [log_haz.evaluate(r) for r in (0, 15, 30, 60, 200)]
    assert all(0.0 < h < 1.0 for h in h_vals)
    assert h_vals == sorted(h_vals) and h_vals[0] < h_vals[-1]

    det_log = BOCPDDetector(hazard=log_haz, max_run_length=40)
    ups_log = det_log.update_batch(stationary[:100])
    assert all(u.posterior_sum == Decimal("1") for u in ups_log)


def test_nig_bocpd_log_sum_exp_stability_under_extreme_outlier() -> None:
    det = BOCPDDetector(max_run_length=50)
    for _ in range(60):
        det.update(Decimal("0.01"))
    # Extreme 500-sigma shock must never underflow/NaN.
    shock = det.update(Decimal("500.0"))
    assert shock.posterior_sum == Decimal("1")
    assert Decimal("0") <= shock.changepoint_prob <= Decimal("1")
    assert Decimal("0") <= shock.regime_shock_score <= Decimal("1")
    rec = det.update(Decimal("0.01"))
    assert rec.posterior_sum == Decimal("1")


# --------------------------------------------------------------------------- 3. Gamma-Poisson BOCPD

def test_poisson_bocpd_exact_negbin_sum_to_one_and_truncation() -> None:
    pdet = PoissonBOCPD(alpha0=Decimal("1.5"), beta0=Decimal("1.0"), hazard_lambda=Decimal("60"), max_run_length=20)
    # Verify exact step-1 posterior invariant & Negative-Binomial log-evidence against closed form.
    k0 = 3
    u1 = pdet.update(k0)
    expected_log_ev = (
        math.lgamma(1.5 + k0)
        - math.lgamma(1.5)
        - math.lgamma(k0 + 1)
        + 1.5 * math.log(1.0 / 2.0)
        - k0 * math.log(2.0)
    )
    assert abs(float(u1.log_evidence) - expected_log_ev) < 1e-5
    assert abs(pdet.posterior()[0] - (1.0 / 60.0)) < 1e-12
    assert sum(pdet.posterior_decimal(), Decimal("0")) == Decimal("1")

    rng = random.Random(303)
    tail_mass_seen = False
    for step in range(2, 130):
        upd = pdet.update(_sample_poisson(rng, 1.5))
        post = pdet.posterior()
        assert len(post) <= 21
        assert abs(math.fsum(post) - 1.0) <= 1e-12
        assert sum(pdet.posterior_decimal(), Decimal("0")) == Decimal("1")
        assert upd.posterior_sum == Decimal("1")
        if step >= 25 and upd.tail_mass > Decimal("0.10"):
            tail_mass_seen = True
    assert tail_mass_seen


def test_poisson_bocpd_detects_rate_step_changes_within_7_bars_and_controls_false_alarms() -> None:
    for seed in (9, 99, 202):
        rng = random.Random(seed)
        series = [_sample_poisson(rng, 1.0) for _ in range(80)] + [_sample_poisson(rng, 6.5) for _ in range(40)]
        pdet = PoissonBOCPD(alpha0=Decimal("1.0"), beta0=Decimal("1.0"), hazard_lambda=Decimal("60"))
        ups = pdet.update_batch(series)

        pre_triggers = sum(1 for u in ups[:80] if u.regime_state == STATE_CHANGEPOINT_TRIGGER)
        assert pre_triggers <= 3
        latency = next(
            (i - 80 + 1 for i in range(80, 120) if ups[i].regime_state == STATE_CHANGEPOINT_TRIGGER),
            None,
        )
        assert latency is not None and latency <= 7, f"seed={seed}: poisson rate-shift latency={latency}"

    # Stationary Poisson(1.5) false alarm control over 400 bars.
    rng_s = random.Random(777)
    stat_counts = [_sample_poisson(rng_s, 1.5) for _ in range(400)]
    pdet_s = PoissonBOCPD(alpha0=Decimal("1.5"), beta0=Decimal("1.0"), hazard_lambda=Decimal("80"))
    ups_s = pdet_s.update_batch(stat_counts)
    fa = sum(1 for u in ups_s if u.regime_state == STATE_CHANGEPOINT_TRIGGER)
    assert fa / len(stat_counts) < 0.03, f"Poisson stationary false alarms too high: {fa}/400"


# --------------------------------------------------------------------------- 4. Adaptive Conformal Sizer

def test_adaptive_conformal_exact_alpha_update_and_readonly_predict() -> None:
    acs = AdaptiveConformalSizer(alpha=Decimal("0.10"), gamma=Decimal("0.05"), initial_half_width=Decimal("1.0"))
    # Read-only predict must not mutate step or alpha.
    iv1 = acs.predict_interval(Decimal("0"))
    iv2 = acs.predict_interval(Decimal("0"))
    assert iv1 == iv2
    assert iv1.lower == Decimal("-1.00000000") and iv1.upper == Decimal("1.00000000")

    # Step 1: covered (y=0.2 in [-1, 1]) -> err_t = 0 -> alpha_next = 0.10 + 0.05 * 0.10 = 0.105
    u1 = acs.update(Decimal("0.2"), Decimal("0"))
    assert u1.covered is True and u1.err_t == 0
    assert u1.alpha_t == Decimal("0.100000")
    assert u1.alpha_next == Decimal("0.105000")
    assert u1.lower <= u1.y_true <= u1.upper

    # Step 2: missed (y=5.0 outside interval) -> err_t = 1 -> alpha_next = 0.105 + 0.05 * (0.10 - 1) = 0.060
    u2 = acs.update(Decimal("5.0"), Decimal("0"))
    assert u2.covered is False and u2.err_t == 1
    assert u2.alpha_t == Decimal("0.105000")
    assert u2.alpha_next == Decimal("0.060000")
    assert not (u2.lower <= u2.y_true <= u2.upper)


def test_adaptive_conformal_coverage_convergence_under_regime_shift() -> None:
    for target_alpha in (Decimal("0.10"), Decimal("0.20")):
        rng = random.Random(2026)
        acs = AdaptiveConformalSizer(
            AdaptiveConformalConfig(
                alpha=target_alpha,
                gamma=Decimal("0.05"),
                window_size=80,
                initial_half_width=Decimal("0.02"),
            )
        )
        # Dramatic mid-stream shift: N(0, 0.01) -> N(0.02, 0.04) (mean + 4x vol jump).
        y_stream = [rng.gauss(0.0, 0.01) for _ in range(150)] + [rng.gauss(0.02, 0.04) for _ in range(300)]
        updates = [acs.update(y, 0.0) for y in y_stream]

        target_cov = float(Decimal("1") - target_alpha)
        overall_cov = float(updates[-1].empirical_coverage)
        post_shift_cov = sum(1 for u in updates[150:] if u.covered) / 300.0
        assert abs(overall_cov - target_cov) <= 0.04, f"alpha={target_alpha}: overall_cov={overall_cov}"
        assert abs(post_shift_cov - target_cov) <= 0.05, f"alpha={target_alpha}: post_shift_cov={post_shift_cov}"

        # Every single step must respect interval-coverage consistency and [0.15, 1.00] sizing bounds.
        for u in updates:
            assert (u.lower <= u.y_true <= u.upper) is u.covered
            assert MIN_SIZE_MULTIPLIER <= u.recommended_size_multiplier <= MAX_SIZE_MULTIPLIER
            assert u.risk_reduction_blocked is False
            assert u.halt_flatten_always_allowed is True

        # During shock onset, multiplier must drop substantially below calm baseline.
        calm_median = sorted(u.recommended_size_multiplier for u in updates[40:145])[52]
        shock_min = min(u.recommended_size_multiplier for u in updates[150:190])
        assert calm_median >= Decimal("0.80")
        assert shock_min <= Decimal("0.35")


def test_adaptive_conformal_never_blocks_risk_reductions_halt_or_flatten() -> None:
    acs = AdaptiveConformalSizer(alpha=Decimal("0.10"), gamma=Decimal("0.05"))
    # Drive multiplier down to the 0.15 floor via shock misses.
    for _ in range(10):
        acs.update(Decimal("10.0"), Decimal("0.0"))
    assert acs.recommended_size_multiplier == MIN_SIZE_MULTIPLIER

    # 1. Pure risk reduction from +1000 to +200 -> MUST execute unmodified (1.0000x).
    red_long = acs.apply_size_multiplier(target_notional=Decimal("200"), current_notional=Decimal("1000"))
    assert red_long["effective_target_notional"] == Decimal("200.0000")
    assert red_long["applied_multiplier"] == Decimal("1.0000")
    assert red_long["is_risk_reduction"] is True
    assert red_long["blocked"] is False

    # 2. Pure risk reduction on short (-1000 to -300) and full close to 0 -> NEVER blocked.
    red_short = acs.apply_size_multiplier(target_notional=Decimal("-300"), current_notional=Decimal("-1000"))
    assert red_short["effective_target_notional"] == Decimal("-300.0000")
    assert red_short["applied_multiplier"] == Decimal("1.0000")
    assert red_short["blocked"] is False

    # 3. Explicit HALT and FLATTEN actions ALWAYS flatten to 0 with zero block.
    for act in ("HALT", "FLATTEN"):
        res = acs.apply_size_multiplier(target_notional=Decimal("500"), current_notional=Decimal("1000"), action=act)
        assert res["effective_target_notional"] == Decimal("0.0000")
        assert res["applied_multiplier"] == Decimal("1.0000")
        assert res["blocked"] is False

    # 4. Risk expansion (+1000 to +2000) scales ONLY the +1000 incremental leg by 0.15 -> +1150.
    exp = acs.apply_size_multiplier(target_notional=Decimal("2000"), current_notional=Decimal("1000"))
    assert exp["effective_target_notional"] == Decimal("1150.0000")
    assert exp["applied_multiplier"] == Decimal("0.1500")
    assert exp["is_risk_reduction"] is False

    # 5. Sign flip (+1000 to -1000): closing leg (+1000 -> 0) unblocked, new short leg scaled to -150.
    flip = acs.apply_size_multiplier(target_notional=Decimal("-1000"), current_notional=Decimal("1000"))
    assert flip["effective_target_notional"] == Decimal("-150.0000")
    assert flip["close_leg_unblocked"] is True
    assert flip["blocked"] is False


# --------------------------------------------------------------------------- 5. Multi-Stream Sentinel & Snapshots

def test_multistream_sentinel_fusion_sleeves_and_atomic_rejection() -> None:
    calm_snap = build_bocpd_conformal_snapshot(scenario="CALM_STATIONARY")
    shock_snap = build_bocpd_conformal_snapshot(scenario="SHOCK_TRANSITION")
    rec_snap = build_bocpd_conformal_snapshot(scenario="POST_SHOCK_RECOVERY")

    for snap in (calm_snap, shock_snap, rec_snap):
        assert verify_bocpd_conformal_snapshot(snap) is True
        assert is_viewer_safe_snapshot(snap) is True
        assert snap["fail_closed"] is False
        assert set(snap["streams"].keys()) == set(APEX_STREAMS)
        assert set(snap["sleeves"].keys()) == set(APEX_SLEEVES)
        for sleeve_data in snap["sleeves"].values():
            m = Decimal(sleeve_data["recommended_size_multiplier"])
            sw = Decimal(sleeve_data["stop_width_multiplier"])
            assert MIN_SIZE_MULTIPLIER <= m <= MAX_SIZE_MULTIPLIER
            assert MIN_STOP_WIDTH_MULTIPLIER <= sw <= MAX_STOP_WIDTH_MULTIPLIER
            assert sleeve_data["risk_reductions_allowed"] is True
            assert sleeve_data["halt_flatten_blocked"] is False

    assert calm_snap["joint_regime_state"] == STATE_STABLE
    assert calm_snap["severity"] == "OK"
    assert shock_snap["joint_regime_state"] == STATE_CHANGEPOINT_TRIGGER
    assert shock_snap["severity"] == "CRIT"
    assert len(shock_snap["trigger_streams"]) >= 3
    assert Decimal(shock_snap["joint_early_warning_index"]) > Decimal(calm_snap["joint_early_warning_index"])
    assert Decimal(shock_snap["recommended_size_multiplier"]) < Decimal(calm_snap["recommended_size_multiplier"])
    assert rec_snap["joint_regime_state"] == STATE_POST_SHOCK_STABILIZING
    assert rec_snap["severity"] == "WARN"

    # Atomic step rejection: bad observation in stream 5 must NOT partially advance streams 1..4.
    sentinel = MultiStreamRegimeSentinel()
    good_bar = {
        "btc_return": Decimal("0.005"),
        "funding_dispersion": Decimal("10"),
        "box_rate_stress_r2": Decimal("35"),
        "onchain_velocity_g2": 1,
        "liq_intensity_o2": 1,
    }
    sentinel.step(good_bar)
    assert sentinel.step_count == 1
    bad_bar = dict(good_bar, liq_intensity_o2=float("nan"))
    with pytest.raises(BOCPDInputError):
        sentinel.step(bad_bar)
    assert sentinel.step_count == 1
    for det in sentinel.detectors.values():
        assert det.step_count == 1


def test_snapshot_viewer_safety_zero_secrets_and_state_dir(tmp_path: Path) -> None:
    snap = build_bocpd_conformal_snapshot()
    assert verify_bocpd_conformal_snapshot(snap) is True
    # Pure JSON with allow_nan=False and zero floats.
    raw_json = json.dumps(snap, sort_keys=True, allow_nan=False)
    assert "http://" not in raw_json and "https://" not in raw_json
    assert "0x" not in raw_json.lower()

    # Tampering breaks SHA-256 verification.
    tampered = dict(snap)
    tampered["joint_early_warning_index"] = "0.000000"
    assert verify_bocpd_conformal_snapshot(tampered) is False

    # Viewer-safety check explicitly rejects raw floats, URLs, wallet addresses, and forbidden keys.
    with_float = dict(snap)
    with_float["bad_float"] = 0.5
    assert is_viewer_safe_snapshot(with_float) is False

    with_url = dict(snap)
    with_url["note"] = "https://rpc.example.com/v1"
    assert is_viewer_safe_snapshot(with_url) is False

    with_addr = dict(snap)
    with_addr["note"] = "0x1234567890abcdef1234567890abcdef12345678"
    assert is_viewer_safe_snapshot(with_addr) is False

    with_secret_key = dict(snap)
    with_secret_key["api_key"] = "redacted"
    assert is_viewer_safe_snapshot(with_secret_key) is False

    # Valid offline state_dir loading (and zero filesystem path leakage).
    fx = synthetic_multistream_fixture("CALM_STATIONARY", n_bars=40)
    payload = {
        "last_bar_ts_ms": SAMPLE_NOW_MS - 60_000,
        "streams": {k: [str(v) if isinstance(v, Decimal) else v for v in vals] for k, vals in fx.items()},
    }
    (tmp_path / "bocpd_conformal_streams.json").write_text(json.dumps(payload), encoding="utf-8")
    dir_snap = build_bocpd_conformal_snapshot(state_dir=tmp_path, now_ms=SAMPLE_NOW_MS)
    assert dir_snap["fail_closed"] is False
    assert dir_snap["data_source"] == "STATE_DIR_OFFLINE"
    assert verify_bocpd_conformal_snapshot(dir_snap) is True
    assert str(tmp_path) not in json.dumps(dir_snap)

    # Missing state_dir stream file fails closed cleanly without leaking directory path.
    empty_dir = tmp_path / "empty_state"
    empty_dir.mkdir()
    missing_snap = build_bocpd_conformal_snapshot(state_dir=empty_dir, now_ms=SAMPLE_NOW_MS)
    assert missing_snap["fail_closed"] is True
    assert missing_snap["joint_regime_state"] == STATE_UNDETERMINED
    assert missing_snap["recommended_size_multiplier"] == "0.1500"
    assert verify_bocpd_conformal_snapshot(missing_snap) is True
    assert str(empty_dir) not in json.dumps(missing_snap)


# --------------------------------------------------------------------------- 6. Strict Prefix Causality Proof

def test_prefix_sha256_causal_lookahead_shuffling_proof() -> None:
    rng = random.Random(2027)
    nig_series = [Decimal(f"{rng.gauss(0.0, 0.015):.6f}") for _ in range(40)] + [
        Decimal(f"{rng.gauss(-0.04, 0.035):.6f}") for _ in range(20)
    ]
    res_nig = verify_bocpd_prefix_causality(nig_series, cuts=[10, 25, 45], seed=17, model="nig")
    assert res_nig["passed"] is True
    assert res_nig["offending_index"] is None
    assert len(res_nig["baseline_prefix_sha256"]) == 64

    pois_series = [_sample_poisson(rng, 1.2) for _ in range(35)] + [_sample_poisson(rng, 7.0) for _ in range(20)]
    res_pois = verify_bocpd_prefix_causality(pois_series, cuts=[10, 30, 45], seed=23, model="poisson")
    assert res_pois["passed"] is True
    assert res_pois["offending_index"] is None

    multi_fx = synthetic_multistream_fixture("SHOCK_TRANSITION", n_bars=60, shock_at=45)
    res_multi = verify_bocpd_prefix_causality(multi_fx, cuts=[15, 35, 50], seed=31)
    assert res_multi["passed"] is True
    assert res_multi["offending_index"] is None

    # Verify compatibility with APEX's replay_harness.prove_causality.
    replay_proof = prove_causality(
        lambda rows: bocpd_digest_series(rows, model="nig"),
        nig_series[:30],
        cuts=[8, 15, 22],
        seed=5,
    )
    assert replay_proof["passed"] is True
    assert replay_proof["offending_index"] is None

    # Negative sanity check: a non-causal future-peeking function must fail prove_causality.
    leaky = prove_causality(
        lambda rows: [sum(rows) for _ in rows],
        nig_series[:16],
        cuts=[8],
        seed=5,
    )
    assert leaky["passed"] is False


# --------------------------------------------------------------------------- 7. Fail-Closed Validation & CLI

@pytest.mark.parametrize(
    "bad_val",
    [float("nan"), float("inf"), float("-inf"), Decimal("NaN"), Decimal("Infinity"), True, False, None, "abc", 1e20],
)
def test_nig_and_conformal_fail_closed_on_invalid_inputs(bad_val: object) -> None:
    det = BOCPDDetector()
    with pytest.raises(BOCPDInputError):
        det.update(bad_val)  # type: ignore[arg-type]

    acs = AdaptiveConformalSizer()
    with pytest.raises(BOCPDInputError):
        acs.update(bad_val, Decimal("0"))  # type: ignore[arg-type]
    with pytest.raises(BOCPDInputError):
        acs.update(Decimal("0"), bad_val)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "bad_count",
    [-1, -5, 1.5, Decimal("2.25"), float("nan"), float("inf"), True, False, None, "3.14"],
)
def test_poisson_bocpd_fail_closed_on_invalid_counts(bad_count: object) -> None:
    pdet = PoissonBOCPD()
    with pytest.raises(BOCPDInputError):
        pdet.update(bad_count)  # type: ignore[arg-type]


def test_snapshot_fail_closed_on_empty_missing_nan_bool_stale_and_future() -> None:
    # Empty mapping
    s_empty = build_bocpd_conformal_snapshot(streams={})
    assert s_empty["fail_closed"] is True and verify_bocpd_conformal_snapshot(s_empty)
    assert s_empty["recommended_size_multiplier"] == "0.1500"

    # Missing required stream
    fx = synthetic_multistream_fixture("CALM_STATIONARY", n_bars=20)
    partial = {k: v for k, v in fx.items() if k != "liq_intensity_o2"}
    s_partial = build_bocpd_conformal_snapshot(streams=partial)
    assert s_partial["fail_closed"] is True and verify_bocpd_conformal_snapshot(s_partial)

    # NaN / Inf / bool inside a stream
    for bad in (float("nan"), float("inf"), True):
        corrupted = {k: list(v) for k, v in fx.items()}
        corrupted["btc_return"][5] = bad  # type: ignore[assignment]
        s_bad = build_bocpd_conformal_snapshot(streams=corrupted)
        assert s_bad["fail_closed"] is True and verify_bocpd_conformal_snapshot(s_bad)

    # Empty stream list
    empty_series = {k: list(v) for k, v in fx.items()}
    empty_series["btc_return"] = []
    s_es = build_bocpd_conformal_snapshot(streams=empty_series)
    assert s_es["fail_closed"] is True and verify_bocpd_conformal_snapshot(s_es)

    # Stale telemetry (> max_age_ms) and future timestamp (> now_ms)
    s_stale = build_bocpd_conformal_snapshot(
        streams=fx,
        now_ms=SAMPLE_NOW_MS,
        last_bar_ts_ms=SAMPLE_NOW_MS - 7_200_000,
        max_age_ms=3_600_000,
    )
    assert s_stale["fail_closed"] is True
    assert s_stale["rejections"][0]["reason"] == "stale_telemetry"
    assert verify_bocpd_conformal_snapshot(s_stale)

    s_future = build_bocpd_conformal_snapshot(
        streams=fx,
        now_ms=SAMPLE_NOW_MS,
        last_bar_ts_ms=SAMPLE_NOW_MS + 1_000,
    )
    assert s_future["fail_closed"] is True
    assert s_future["rejections"][0]["reason"] == "future_bar_timestamp"
    assert verify_bocpd_conformal_snapshot(s_future)


def test_offline_cli_atomic_write(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out_file = tmp_path / "bocpd_snapshot.json"
    rc = cli_main(["--offline-sample", "--scenario", "SHOCK_TRANSITION", "--out", str(out_file)])
    assert rc == 0
    captured = capsys.readouterr().out.strip()
    doc_stdout = json.loads(captured)
    doc_file = json.loads(out_file.read_text(encoding="utf-8"))
    assert doc_stdout == doc_file
    assert verify_bocpd_conformal_snapshot(doc_file) is True


def test_intel_aggregator_tree_compatibility_and_extra_edge_cases(tmp_path: Path) -> None:
    # 1. Every scenario snapshot passes apex.intel_aggregator._validate_tree strictly (no raw floats, no forbidden keys).
    for sc in ("CALM_STATIONARY", "SHOCK_TRANSITION", "POST_SHOCK_RECOVERY"):
        snap = build_bocpd_conformal_snapshot(scenario=sc)
        intel_aggregator._validate_tree(snap)

    # 2. Downward Poisson rate shift (8.0 -> 1.0) and logistic hazard on PoissonBOCPD.
    rng = random.Random(515)
    down_counts = [_sample_poisson(rng, 8.0) for _ in range(70)] + [_sample_poisson(rng, 1.0) for _ in range(40)]
    log_haz = HazardConfig(kind="logistic", h_min=Decimal("0.005"), h_max=Decimal("0.10"), steepness=Decimal("0.08"), midpoint=Decimal("35"))
    pdet = PoissonBOCPD(alpha0=Decimal("2.0"), beta0=Decimal("1.0"), hazard=log_haz, max_run_length=30)
    pups = pdet.update_batch(down_counts)
    down_lat = next((i - 70 + 1 for i in range(70, 110) if pups[i].regime_state == STATE_CHANGEPOINT_TRIGGER), None)
    assert down_lat is not None and down_lat <= 7
    assert all(u.posterior_sum == Decimal("1") for u in pups)

    # 3. Clone & reset determinism for BOCPDDetector, PoissonBOCPD, and AdaptiveConformalSizer.
    det = BOCPDDetector()
    det.update_batch([Decimal("0.1"), Decimal("-0.2"), Decimal("0.05")])
    dup = det.clone()
    assert det.update(Decimal("0.3")) == dup.update(Decimal("0.3"))
    det.reset()
    assert det.step_count == 0 and det.posterior() == (1.0,)

    acs = AdaptiveConformalSizer()
    acs.update(Decimal("0.01"), Decimal("0.0"))
    acs_dup = acs.clone()
    assert acs.update(Decimal("0.02"), Decimal("0.0")) == acs_dup.update(Decimal("0.02"), Decimal("0.0"))

    # 4. Fail-closed invalid config bounds.
    with pytest.raises(BOCPDInputError):
        HazardConfig(kind="constant", hazard_lambda=Decimal("1"))
    with pytest.raises(BOCPDInputError):
        HazardConfig(kind="invalid")
    with pytest.raises(BOCPDInputError):
        BOCPDConfig(max_run_length=1)
    with pytest.raises(BOCPDInputError):
        AdaptiveConformalConfig(alpha=Decimal("1.0"))
    with pytest.raises(BOCPDInputError):
        AdaptiveConformalConfig(min_size_multiplier=Decimal("0.05"))
    with pytest.raises(BOCPDInputError):
        AdaptiveConformalSizer().update(Decimal("0.1"), Decimal("0.0"), scale=Decimal("0"))

    # 5. Unequal stream lengths, unknown stream name, and corrupt state_dir JSON fail closed.
    fx = synthetic_multistream_fixture("CALM_STATIONARY", n_bars=20)
    unequal = dict(fx, btc_return=fx["btc_return"][:-2])
    s_uneq = build_bocpd_conformal_snapshot(streams=unequal)
    assert s_uneq["fail_closed"] is True and verify_bocpd_conformal_snapshot(s_uneq)

    unknown = dict(fx, rogue_stream=[1] * 20)
    s_unk = build_bocpd_conformal_snapshot(streams=unknown)
    assert s_unk["fail_closed"] is True and verify_bocpd_conformal_snapshot(s_unk)

    corrupt_dir = tmp_path / "corrupt"
    corrupt_dir.mkdir()
    (corrupt_dir / "bocpd_conformal_streams.json").write_text("{not valid json", encoding="utf-8")
    s_corrupt = build_bocpd_conformal_snapshot(state_dir=corrupt_dir)
    assert s_corrupt["fail_closed"] is True
    assert s_corrupt["rejections"][0]["reason"] == "state_file_corrupt"
    assert verify_bocpd_conformal_snapshot(s_corrupt)

