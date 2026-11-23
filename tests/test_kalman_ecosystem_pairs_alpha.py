"""Institutional verification suite for APEX Wave 14 Engine #4:
Adaptive Kalman-Filter Ecosystem Pairs & Cross-Asset Dispersion Alpha.
"""
from __future__ import annotations

import ast
import json
import math
from pathlib import Path
import random
import sys

import pytest

from apex.strategies import kalman_ecosystem_pairs_alpha as kpa
from apex.strategies.kalman_ecosystem_pairs_alpha import (
    CRISIS_SCENARIO_SPECS,
    DEFAULT_AUM_TIERS_USD,
    DEFAULT_COST_MULTIPLIERS,
    ECOSYSTEM_PAIR_SPECS,
    EXECUTION_MODE,
    FEE_SCHEDULE_VERIFIED,
    FIRM_REGISTRY_TRIALS,
    FIRM_SR_SD,
    HL_PERP_TAKER_BP,
    LIVE_ORDER_CAPABLE,
    PAIR_CLUSTERS,
    KalmanPairFilter,
    KalmanPairsConfig,
    PairBar,
    build_kalman_pairs_summary,
    compute_aum_capacity_decay,
    compute_cscv_pbo,
    dumps_strict_json,
    estimate_causal_ou_half_life,
    generate_kalman_pair_weights_causal,
    live_order_capable,
    make_synthetic_kalman_pairs_dataset,
    project_bounded_neutral_weights,
    run_lookahead_shuffling_audit,
    run_seven_crisis_stress_suite,
    simulate_kalman_pairs_portfolio,
)
from apex.trials import REGISTRY_TRIALS


# ---------------------------------------------------------------------------
# 1. Pure-Stdlib Purity, Constitutional Safety & Cluster Completeness
# ---------------------------------------------------------------------------
def test_pure_stdlib_only_no_external_or_io_imports() -> None:
    src_path = Path(kpa.__file__).resolve()
    tree = ast.parse(src_path.read_text(encoding="utf-8"), filename=str(src_path))
    stdlib_names = set(sys.stdlib_module_names)
    forbidden_stdlib = {
        "os",
        "pathlib",
        "socket",
        "urllib",
        "http",
        "subprocess",
        "shutil",
        "tempfile",
        "sqlite3",
        "pickle",
        "marshal",
        "time",
        "datetime",
    }

    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module and getattr(node, "module", None) != "apex.trials":
            imported.add(node.module.split(".")[0])

    assert imported <= stdlib_names, f"Non-stdlib import(s) detected: {imported - stdlib_names}"
    assert imported.isdisjoint(forbidden_stdlib), f"Disallowed I/O/clock/network imports: {imported & forbidden_stdlib}"


def test_constitutional_paper_shadow_locks_and_live_permission_error() -> None:
    assert EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert LIVE_ORDER_CAPABLE is False
    assert live_order_capable is False
    assert FEE_SCHEDULE_VERIFIED is False
    assert FIRM_REGISTRY_TRIALS == REGISTRY_TRIALS
    assert FIRM_SR_SD == pytest.approx(0.91)
    assert HL_PERP_TAKER_BP == pytest.approx(4.5)

    with pytest.raises(PermissionError):
        KalmanPairsConfig(execution_mode="LIVE")
    with pytest.raises(PermissionError):
        KalmanPairsConfig(live_order_capable=True)

    ds = make_synthetic_kalman_pairs_dataset(n_bars=60, seed=11)
    with pytest.raises(PermissionError):
        generate_kalman_pair_weights_causal(ds, live=True)
    with pytest.raises(PermissionError):
        simulate_kalman_pairs_portfolio(ds, live=True)
    with pytest.raises(PermissionError):
        build_kalman_pairs_summary(starting_capital_usd=200_000.0, pair_series=ds, live=True)
    with pytest.raises(PermissionError):
        run_seven_crisis_stress_suite(live=True)


def test_four_institutional_clusters_and_twelve_pairs_complete() -> None:
    expected = {
        "L1_ROTATION": ("ETH/BTC", "SOL/ETH", "HYPE/SOL"),
        "SOL_ECOSYSTEM": ("JUP/SOL", "WIF/SOL", "BONK/SOL"),
        "ETH_DEFI_L2": ("ARB/ETH", "OP/ETH", "PENDLE/ETH", "LDO/ETH"),
        "CRYPTO_EQUITY_HIP3": ("MSTR/BTC", "COIN/ETH"),
    }
    assert set(PAIR_CLUSTERS.keys()) == set(expected.keys())
    all_pairs: list[str] = []
    for cl, pairs in expected.items():
        assert PAIR_CLUSTERS[cl] == pairs
        all_pairs.extend(pairs)
    assert len(all_pairs) == 12
    assert set(ECOSYSTEM_PAIR_SPECS.keys()) == set(all_pairs)
    for pid, spec in ECOSYSTEM_PAIR_SPECS.items():
        assert spec.fee_schedule_verified is False
        assert spec.half_spread_y_bp > 0.0
        assert spec.half_spread_x_bp > 0.0
        assert spec.taker_fee_y_bp == pytest.approx(4.5)
        assert spec.taker_fee_x_bp == pytest.approx(4.5)


# ---------------------------------------------------------------------------
# 2. Exact 2x2 Kalman Filter Equations & Prior-Before-Update Verification
# ---------------------------------------------------------------------------
def test_kalman_pair_filter_exact_two_state_equations() -> None:
    """Verify exact 2x2 predict -> innovate -> z-score -> gain -> Joseph update to 1e-12."""
    kf = KalmanPairFilter(
        initial_alpha=0.5,
        initial_beta=1.2,
        p00=0.04,
        p01=0.01,
        p11=0.09,
        q_alpha=0.001,
        q_beta=0.002,
        r_obs=0.01,
        adaptive_r=False,
    )

    x1, y1 = 2.0, 3.1
    # Hand calculation of step 1 (strictly prior t|t-1 BEFORE update)
    p00_p = 0.04 + 0.001
    p01_p = 0.01
    p11_p = 0.09 + 0.002
    y_hat = 0.5 + 1.2 * x1
    e1 = y1 - y_hat
    s1 = p00_p + 2.0 * x1 * p01_p + (x1 * x1) * p11_p + 0.01
    z1 = e1 / math.sqrt(s1)
    k0 = (p00_p + x1 * p01_p) / s1
    k1 = (p01_p + x1 * p11_p) / s1
    a_post = 0.5 + k0 * e1
    b_post = 1.2 + k1 * e1

    # Standard (I - KH) P equals Joseph form in exact arithmetic
    p00_post = (1.0 - k0) * p00_p - k0 * x1 * p01_p
    p01_post = (1.0 - k0) * p01_p - k0 * x1 * p11_p
    p11_post = -k1 * p01_p + (1.0 - k1 * x1) * p11_p

    res = kf.step(x1, y1)
    assert res.valid is True
    assert res.prior_alpha == pytest.approx(0.5, abs=1e-15)
    assert res.prior_beta == pytest.approx(1.2, abs=1e-15)
    assert res.y_hat_prior == pytest.approx(y_hat, abs=1e-12)
    assert res.innovation == pytest.approx(e1, abs=1e-12)
    assert res.innovation_var == pytest.approx(s1, abs=1e-12)
    assert res.z_score == pytest.approx(z1, abs=1e-12)
    assert res.kalman_gain[0] == pytest.approx(k0, abs=1e-12)
    assert res.kalman_gain[1] == pytest.approx(k1, abs=1e-12)
    assert res.alpha == pytest.approx(a_post, abs=1e-12)
    assert res.beta == pytest.approx(b_post, abs=1e-12)
    assert res.p00 == pytest.approx(p00_post, abs=1e-12)
    assert res.p01 == pytest.approx(p01_post, abs=1e-12)
    assert res.p11 == pytest.approx(p11_post, abs=1e-12)
    assert res.cov[0][1] == res.cov[1][0]
    assert (res.p00 * res.p11 - res.p01 * res.p01) > 0.0

    # Verify z_score was STRICTLY computed from prior (NOT posterior residual!)
    post_resid = y1 - (res.alpha + res.beta * x1)
    assert abs(post_resid) < abs(res.innovation)
    assert res.z_score == pytest.approx(res.innovation / math.sqrt(res.innovation_var), abs=1e-12)


def test_kalman_filter_tracks_time_varying_beta_and_stays_spd() -> None:
    rng = random.Random(101)
    kf = KalmanPairFilter(
        initial_alpha=0.0,
        initial_beta=1.0,
        p00=0.05,
        p11=0.05,
        q_alpha=1e-4,
        q_beta=5e-4,
        r_obs=1e-4,
        adaptive_r=True,
    )
    x = 5.0
    for t in range(300):
        x += rng.gauss(0.0, 0.08)
        true_beta = 1.0 if t < 150 else 1.75
        y = 0.25 + true_beta * x + rng.gauss(0.0, 0.01)
        st = kf.step(x, y)
        assert st.valid is True
        assert st.p00 > 0.0 and st.p11 > 0.0
        assert (st.p00 * st.p11 - st.p01 * st.p01) > 0.0
        if t == 140:
            beta_phase1 = st.beta
        if t == 299:
            beta_phase2 = st.beta

    assert abs(beta_phase1 - 1.0) < 0.12
    assert abs(beta_phase2 - 1.75) < 0.15


# ---------------------------------------------------------------------------
# 3. Bit-for-Bit Lookahead Shuffling Invariance Proofs (All 3 Layers)
# ---------------------------------------------------------------------------
def test_lookahead_shuffling_invariance_kalman_filter() -> None:
    rng = random.Random(77)
    n = 120
    cut = 60
    xs = [8.0 + 0.05 * math.sin(i / 5.0) + rng.gauss(0.0, 0.03) for i in range(n)]
    ys = [-1.2 + 1.3 * xs[i] + rng.gauss(0.0, 0.015) for i in range(n)]

    kf1 = KalmanPairFilter(initial_beta=1.2)
    out1 = [kf1.step(xs[i], ys[i]) for i in range(n)]

    xs_mut = list(xs[: cut + 1]) + [v * rng.uniform(0.5, 2.0) + rng.gauss(0.0, 1.0) for v in xs[cut + 1 :]]
    ys_mut = list(ys[: cut + 1]) + [v * rng.uniform(0.5, 2.0) + rng.gauss(0.0, 1.0) for v in ys[cut + 1 :]]
    rng.shuffle(xs_mut[cut + 1 :])

    kf2 = KalmanPairFilter(initial_beta=1.2)
    out2 = [kf2.step(xs_mut[i], ys_mut[i]) for i in range(n)]

    for i in range(cut + 1):
        assert out1[i] == out2[i], f"Lookahead leak in KalmanPairFilter at bar {i}"


def test_lookahead_shuffling_invariance_weights_and_portfolio_sim() -> None:
    ds = make_synthetic_kalman_pairs_dataset(n_bars=180, seed=2026)
    cfg = KalmanPairsConfig()
    audit = run_lookahead_shuffling_audit(ds, cfg, cutoff_idx=90, seed=999)
    assert audit["passed"] is True
    assert audit["weight_mismatches"] == 0
    assert audit["signal_mismatches"] == 0
    assert audit["sim_mismatches"] == 0
    assert audit["checked_prefix_bars"] == 91
    assert len(audit["prefix_sha256_16"]) == 16

    # Also test a second independent cutoff near the tail
    audit2 = run_lookahead_shuffling_audit(ds, cfg, cutoff_idx=140, seed=1234)
    assert audit2["passed"] is True
    assert audit2["weight_mismatches"] == 0
    assert audit2["sim_mismatches"] == 0


# ---------------------------------------------------------------------------
# 4. Cointegration Breakdown Stop-Loss (Anti-Regime-Break Guard)
# ---------------------------------------------------------------------------
def _make_single_pair_bars(
    px_x_list: list[float],
    px_y_list: list[float],
    *,
    pair_id: str = "JUP/SOL",
    cluster: str = "SOL_ECOSYSTEM",
    sym_y: str = "JUP",
    sym_x: str = "SOL",
    hs_y: float = 3.0,
    hs_x: float = 2.0,
    funding_y: float = 0.0003,
    funding_x: float = 0.0002,
) -> list[PairBar]:
    base_ts = 1_735_689_600_000
    day_ms = 86_400_000
    bars: list[PairBar] = []
    for t, (px, py) in enumerate(zip(px_x_list, px_y_list)):
        ev = base_ts + t * day_ms
        bars.append(
            PairBar(
                event_ts_ms=ev,
                arrival_ts_ms=ev + 200,
                pair_id=pair_id,
                cluster=cluster,
                symbol_y=sym_y,
                symbol_x=sym_x,
                px_y=py,
                px_x=px,
                half_spread_y_bp=hs_y,
                half_spread_x_bp=hs_x,
                funding_y=funding_y,
                funding_x=funding_x,
                available_depth_usd=1_000_000.0,
                bar_hours=24.0,
            )
        )
    return bars


def test_stop_z_structural_depeg_flattens_instead_of_averaging_down() -> None:
    """When |z_t| > stop_z (4.0) from a sudden token depeg/hack, pair MUST flatten to 0.0."""
    rng = random.Random(314)
    n = 70
    px_x: list[float] = []
    px_y: list[float] = []
    x = 150.0
    u = 0.0
    for t in range(n):
        if t > 0:
            x *= math.exp(rng.gauss(0.0, 0.02))
        if t < 40:
            # Calm cointegrated warmup
            u = 0.6 * u + rng.gauss(0.0, 0.012)
        elif t == 40:
            # Moderate tradeable entry dislocation (~ -2.6 sigma -> enters LONG spread)
            u = -0.036
        elif t == 41:
            # Sudden structural exploit / depeg (-45% collapse -> |z| >> 4.0)
            u = -0.60
        else:
            # Continued broken coin bleeding lower (must NEVER double down!)
            u = -0.60 - 0.05 * (t - 41)
        px_x.append(x)
        px_y.append(math.exp(-4.5 + 1.15 * math.log(x) + u))

    bars = _make_single_pair_bars(px_x, px_y)
    cfg = KalmanPairsConfig(
        warmup_bars=24,
        entry_z=2.0,
        exit_z=0.4,
        stop_z=4.0,
        max_variance_ratio=6.0,
        breakdown_cooldown_bars=12,
        q_alpha=5e-6,
        q_beta=5e-6,
        r_obs_init=2.5e-4,
    )
    res = generate_kalman_pair_weights_causal(bars, cfg, live=False)
    sigs = res.pair_signals["JUP/SOL"]

    # Bar 40 should enter long spread (JUP cheap vs SOL)
    assert sigs[40].position_dir == 1
    assert sigs[40].weight_y > 0.0
    assert sigs[40].weight_x < 0.0

    # Bar 41 exploit shock MUST immediately flatten fail-closed to 0.0!
    assert abs(sigs[41].z_score) > cfg.stop_z
    assert sigs[41].breakdown_triggered is True
    assert sigs[41].breakdown_reason == "STOP_Z_BREAKDOWN"
    assert sigs[41].position_dir == 0
    assert sigs[41].weight_y == 0.0
    assert sigs[41].weight_x == 0.0
    assert res.coin_weights[41]["JUP"] == 0.0
    assert res.coin_weights[41]["SOL"] == 0.0

    # Must remain flat (never averaging down into the broken coin!) during aftermath
    for t in range(41, 53):
        assert sigs[t].position_dir == 0
        assert sigs[t].weight_y == 0.0
        assert sigs[t].weight_x == 0.0


def test_innovation_variance_explosion_flattens_even_without_stop_z() -> None:
    """When S_t / S_base > 6.0 from sustained volatility explosion, pair MUST flatten fail-closed."""
    rng = random.Random(2718)
    px_x: list[float] = []
    px_y: list[float] = []
    x = 200.0
    for t in range(80):
        if t > 0:
            x *= math.exp(rng.gauss(0.0, 0.015))
        if t < 35:
            # Very calm ~0.8% spread std during warmup
            u = rng.gauss(0.0, 0.008)
        else:
            # Volatility regime explosion (~3.3% alternating swings) driving S_t / S_base > 6.0
            sign = 1.0 if (t % 2 == 0) else -1.0
            u = sign * 0.032
        px_x.append(x)
        px_y.append(math.exp(-3.0 + 1.1 * math.log(x) + u))

    bars = _make_single_pair_bars(px_x, px_y, pair_id="WIF/SOL", sym_y="WIF", sym_x="SOL")
    cfg = KalmanPairsConfig(
        warmup_bars=24,
        entry_z=2.0,
        exit_z=0.4,
        stop_z=5.5,  # High stop_z so variance explosion triggers cleanly on its own
        max_variance_ratio=6.0,
        r_obs_init=1e-4,
        r_adapt_lambda=0.30,
        q_alpha=1e-6,
        q_beta=1e-6,
    )
    res = generate_kalman_pair_weights_causal(bars, cfg, live=False)
    sigs = res.pair_signals["WIF/SOL"]

    var_stop_bars = [s for s in sigs if s.breakdown_reason == "STOP_VARIANCE_EXPLOSION"]
    assert len(var_stop_bars) > 0, "Expected STOP_VARIANCE_EXPLOSION to fire when S_t / S_base > 6.0"
    for s in var_stop_bars:
        assert s.variance_ratio > cfg.max_variance_ratio
        assert s.position_dir == 0
        assert s.weight_y == 0.0
        assert s.weight_x == 0.0


def test_cost_gate_rejects_tiny_spread_noise_below_2_5x_round_trip_cost() -> None:
    """Signals where expected_reversion_bp <= 2.5 * pair_rt_cost_bp MUST be cost-gated to 0.0."""
    rng = random.Random(88)
    px_x: list[float] = []
    px_y: list[float] = []
    x = 3000.0
    for t in range(55):
        if t > 0:
            x *= math.exp(rng.gauss(0.0, 0.005))
        # Ultra-tiny 8 bp spread std -> even a 2.5 sigma dislocation is ~17 bp << 2.5 * ~35 bp
        u = rng.gauss(0.0, 0.0008) if t != 40 else -0.0022
        px_x.append(x)
        px_y.append(math.exp(-2.0 + 1.0 * math.log(x) + u))

    bars = _make_single_pair_bars(
        px_x,
        px_y,
        pair_id="ARB/ETH",
        cluster="ETH_DEFI_L2",
        sym_y="ARB",
        sym_x="ETH",
        hs_y=4.0,
        hs_x=2.0,
    )
    cfg = KalmanPairsConfig(
        warmup_bars=24,
        entry_z=2.0,
        exit_z=0.4,
        stop_z=4.0,
        cost_gate_mult=2.5,
        r_obs_init=1e-6,
        r_min=1e-7,
        q_alpha=1e-8,
        q_beta=1e-8,
    )
    res = generate_kalman_pair_weights_causal(bars, cfg, live=False)
    assert res.diagnostics["cost_gated_bars"] > 0
    assert res.diagnostics["entries"] == 0
    for sig in res.pair_signals["ARB/ETH"]:
        assert sig.weight_y == 0.0
        assert sig.weight_x == 0.0


# ---------------------------------------------------------------------------
# 5. Beta-Neutrality, Dollar-Neutrality & Cap Conservation
# ---------------------------------------------------------------------------
def test_beta_neutrality_and_per_leg_coin_cap_conservation() -> None:
    ds = make_synthetic_kalman_pairs_dataset(n_bars=240, seed=42)

    # Mode 1: beta_neutral (default)
    cfg_bn = KalmanPairsConfig(neutrality_mode="beta_neutral", enforce_net_beta_neutral=True)
    res_bn = generate_kalman_pair_weights_causal(ds, cfg_bn, live=False)
    assert res_bn.diagnostics["entries"] > 10
    assert res_bn.diagnostics["max_abs_net_beta"] < 1e-9
    assert res_bn.diagnostics["max_abs_pair_leg_weight"] <= 0.05 + 1e-12
    assert res_bn.diagnostics["max_abs_coin_weight"] <= 0.05 + 1e-12
    assert res_bn.diagnostics["max_gross_leverage"] <= 2.0 + 1e-12

    for t in range(len(res_bn.timestamps_ms)):
        w = res_bn.coin_weights[t]
        b = res_bn.coin_betas_to_btc[t]
        recomputed_beta = math.fsum(w[c] * b[c] for c in res_bn.coins)
        assert abs(recomputed_beta) < 1e-8
        assert all(abs(v) <= 0.05 + 1e-12 for v in w.values())

    # Mode 2: dollar_neutral
    cfg_dn = KalmanPairsConfig(neutrality_mode="dollar_neutral", enforce_net_beta_neutral=True)
    res_dn = generate_kalman_pair_weights_causal(ds, cfg_dn, live=False)
    assert res_dn.diagnostics["entries"] > 10
    assert res_dn.diagnostics["max_abs_net_dollar"] < 1e-9
    assert res_dn.diagnostics["max_abs_coin_weight"] <= 0.05 + 1e-12
    for pid in res_dn.pair_ids:
        for sig in res_dn.pair_signals[pid]:
            assert abs(sig.weight_y + sig.weight_x) < 1e-12


def test_lagrange_projection_exactness_under_tight_caps() -> None:
    raw = {"BTC": -0.14, "ETH": 0.12, "SOL": 0.09, "ARB": -0.02, "MSTR": 0.04}
    betas = {"BTC": 1.0, "ETH": 1.2, "SOL": 1.5, "ARB": 1.4, "MSTR": 1.8}
    proj = project_bounded_neutral_weights(
        raw,
        betas,
        list(raw.keys()),
        max_coin_weight=0.05,
        max_gross_leverage=2.0,
        neutrality_mode="beta_neutral",
    )
    assert all(abs(v) <= 0.05 + 1e-12 for v in proj.values())
    assert abs(sum(proj[c] * betas[c] for c in proj)) < 1e-11


# ---------------------------------------------------------------------------
# 6. NaN / Inf / Stale / Unarrived / Non-Monotonic Fail-Closed Verification
# ---------------------------------------------------------------------------
def test_nan_inf_and_bad_timestamp_fail_closed() -> None:
    # A. Direct KalmanPairFilter NaN/Inf fail-closed & bit-exact state preservation
    kf = KalmanPairFilter(initial_alpha=0.1, initial_beta=1.2)
    s0 = kf.step(5.0, 6.1)
    assert s0.valid is True
    state_before = (kf.alpha, kf.beta, kf.p00, kf.p01, kf.p11, kf.r_obs, kf.s_base, kf.n_obs)
    snap_before = kf.snapshot()

    for bad_x, bad_y in (
        (float("nan"), 6.1),
        (5.0, float("inf")),
        (float("-inf"), 6.1),
        (None, 6.1),
        (True, 6.1),
    ):
        bad_res = kf.step(bad_x, bad_y)  # type: ignore[arg-type]
        assert bad_res.valid is False
        assert bad_res.status == "FAIL_CLOSED_NON_FINITE"
        assert math.isfinite(bad_res.z_score) and bad_res.z_score == 0.0
        assert (kf.alpha, kf.beta, kf.p00, kf.p01, kf.p11, kf.r_obs, kf.s_base, kf.n_obs) == state_before
        assert kf.snapshot()["p00"] == snap_before["p00"]

    with pytest.raises(ValueError):
        kf.step(float("nan"), 6.1, raise_on_invalid=True)

    # B. Portfolio pipeline fail-closed on NaN price, Inf funding, unarrived data, non-monotonic ts
    ds = make_synthetic_kalman_pairs_dataset(n_bars=80, seed=55)
    corrupted = {pid: list(bars) for pid, bars in ds.items()}

    b40 = corrupted["ETH/BTC"][40]
    corrupted["ETH/BTC"][40] = PairBar(
        **{**b40.__dict__, "px_y": float("nan")}
    )
    b45 = corrupted["SOL/ETH"][45]
    corrupted["SOL/ETH"][45] = PairBar(
        **{**b45.__dict__, "funding_x": float("inf")}
    )
    b50 = corrupted["JUP/SOL"][50]
    corrupted["JUP/SOL"][50] = PairBar(
        **{**b50.__dict__, "arrival_ts_ms": b50.event_ts_ms + 5000, "decision_ts_ms": b50.event_ts_ms + 100}
    )
    b55 = corrupted["MSTR/BTC"][55]
    corrupted["MSTR/BTC"][55] = PairBar(
        **{**b55.__dict__, "event_ts_ms": corrupted["MSTR/BTC"][54].event_ts_ms - 1000}
    )

    w_res = generate_kalman_pair_weights_causal(corrupted, live=False)
    assert w_res.pair_signals["ETH/BTC"][40].state == "FAIL_CLOSED_NON_FINITE_PRICE"
    assert w_res.pair_signals["ETH/BTC"][40].weight_y == 0.0
    assert w_res.pair_signals["SOL/ETH"][45].state == "FAIL_CLOSED_NON_FINITE_FUNDING"
    assert w_res.pair_signals["SOL/ETH"][45].weight_y == 0.0
    assert w_res.pair_signals["JUP/SOL"][50].state == "FAIL_CLOSED_UNARRIVED_DATA"
    assert w_res.pair_signals["JUP/SOL"][50].weight_y == 0.0
    assert w_res.pair_signals["MSTR/BTC"][55].state == "FAIL_CLOSED_NON_MONOTONIC_TS"
    assert w_res.pair_signals["MSTR/BTC"][55].weight_y == 0.0
    assert w_res.diagnostics["fail_closed_bars"] >= 4

    sim = simulate_kalman_pairs_portfolio(corrupted, live=False)
    encoded = json.dumps(sim, allow_nan=False)
    assert "NaN" not in encoded and "Infinity" not in encoded


# ---------------------------------------------------------------------------
# 7. Lagged Execution Realism, Dual-Leg Funding & Cost Stress Monotonicity
# ---------------------------------------------------------------------------
def test_lagged_execution_and_dual_leg_funding_accounting() -> None:
    """Confirm weights(t) become held(t+1) and funding charges BOTH legs with exact sign."""
    # Construct deterministic pair that opens LONG Y / SHORT X at bar 30 and holds flat price
    n = 45
    px_x = [100.0] * n
    px_y = [100.0] * n
    # Mild oscillation during warmup so S_t is realistic, then -3 sigma drop at bar 30
    rng = random.Random(9)
    for t in range(1, 30):
        px_y[t] = 100.0 * math.exp(rng.gauss(0.0, 0.006))
    for t in range(30, n):
        # Held below equilibrium so pair stays open (long Y, short X) with constant prices from 30..44
        px_y[t] = 97.6

    # Positive funding on Y (+0.002/bar, long Y pays) and positive funding on X (+0.005/bar, short X receives)
    bars = _make_single_pair_bars(
        px_x,
        px_y,
        pair_id="ETH/BTC",
        cluster="L1_ROTATION",
        sym_y="ETH",
        sym_x="BTC",
        hs_y=2.0,
        hs_x=1.5,
        funding_y=0.002,
        funding_x=0.005,
    )
    cfg = KalmanPairsConfig(
        warmup_bars=24,
        entry_z=2.0,
        exit_z=0.4,
        stop_z=5.0,
        neutrality_mode="dollar_neutral",
        r_obs_init=4e-5,
        q_alpha=1e-7,
        q_beta=1e-7,
        taker_fee_bp=4.5,
    )
    sim = simulate_kalman_pairs_portfolio(bars, cfg, starting_capital_usd=200_000.0, live=False)

    # Bar 0 held weights MUST be zero (lagged execution)
    assert all(v == 0.0 for v in sim["held_weights"][0].values())
    for t in range(1, n):
        assert sim["held_weights"][t] == sim["executed_weights"][t - 1]

    # Verify entry occurred at bar 30 -> held at bar 31+ with zero price return, pure dual-leg funding!
    assert sim["executed_weights"][30]["ETH"] > 0.0
    assert sim["executed_weights"][30]["BTC"] < 0.0
    assert sim["held_weights"][30]["ETH"] == 0.0  # NOT held on decision bar 30 itself!
    assert sim["held_weights"][31]["ETH"] == pytest.approx(sim["executed_weights"][30]["ETH"])

    # On bar 31, prices didn't move (px_y[30]==px_y[31], px_x[30]==px_x[31]), so gross return == dual-leg funding!
    w_eth = sim["held_weights"][31]["ETH"]
    w_btc = sim["held_weights"][31]["BTC"]
    expected_funding = -w_eth * 0.002 - w_btc * 0.005
    assert sim["gross_returns"][31] == pytest.approx(expected_funding, abs=1e-7)
    # Transaction cost on bar 30 MUST reflect half-spread + 4.5 bp HL taker per leg!
    expected_entry_cost = abs(w_eth) * ((2.0 + 4.5) / 10_000.0) + abs(w_btc) * ((1.5 + 4.5) / 10_000.0)
    assert sim["net_returns"][30] == pytest.approx(sim["gross_returns"][30] - expected_entry_cost, abs=1e-6)


def test_cost_stress_monotonicity_1x_to_3x() -> None:
    ds = make_synthetic_kalman_pairs_dataset(n_bars=260, seed=20261122)
    cfg = KalmanPairsConfig()
    w = generate_kalman_pair_weights_causal(ds, cfg, live=False)

    sims = [
        simulate_kalman_pairs_portfolio(ds, cfg, cost_mult=m, precomputed_weights=w, live=False)
        for m in DEFAULT_COST_MULTIPLIERS
    ]
    for i in range(len(sims) - 1):
        assert sims[i]["cost_breakdown"]["total_exec_cost"] <= sims[i + 1]["cost_breakdown"]["total_exec_cost"] + 1e-12
        assert sims[i]["net_metrics"]["cumulative_return"] >= sims[i + 1]["net_metrics"]["cumulative_return"] - 1e-9
        assert sims[i]["net_metrics"]["sharpe"] >= sims[i + 1]["net_metrics"]["sharpe"] - 1e-9


def test_capacity_decay_100k_to_250m_monotone() -> None:
    ds = make_synthetic_kalman_pairs_dataset(n_bars=300, seed=20261122)
    sim = simulate_kalman_pairs_portfolio(ds, live=False)
    cap = compute_aum_capacity_decay(
        sim["gross_returns"],
        annual_turnover=max(sim["annual_turnover"], 10.0),
        base_fee_bp=HL_PERP_TAKER_BP,
        base_half_spread_bp=3.0,
        effective_adv_usd=150_000_000.0,
        aum_tiers_usd=DEFAULT_AUM_TIERS_USD,
    )
    tiers = cap["tiers"]
    assert tiers[0]["aum_usd"] == pytest.approx(100_000.0)
    assert tiers[-1]["aum_usd"] == pytest.approx(250_000_000.0)
    for i in range(len(tiers) - 1):
        assert tiers[i]["impact_bp"] < tiers[i + 1]["impact_bp"]
        assert tiers[i]["net_sharpe"] >= tiers[i + 1]["net_sharpe"] - 1e-9


# ---------------------------------------------------------------------------
# 8. Full Institutional Summary Builder & Strict RFC-8259 JSON Check
# ---------------------------------------------------------------------------
def test_build_kalman_pairs_summary_full_institutional_suite() -> None:
    summary = build_kalman_pairs_summary(starting_capital_usd=200_000.0, n_bars=360, seed=20261122)

    # Strict RFC-8259 JSON serialization (allow_nan=False) & determinism
    raw_json = json.dumps(summary, allow_nan=False)
    assert "NaN" not in raw_json and "Infinity" not in raw_json
    parsed = json.loads(raw_json)
    assert parsed["summary_sha256"] == summary["summary_sha256"]
    assert len(summary["summary_sha256"]) == 64

    summary_repeat = build_kalman_pairs_summary(starting_capital_usd=200_000.0, n_bars=360, seed=20261122)
    assert summary_repeat["summary_sha256"] == summary["summary_sha256"]

    # Constitutional & metadata fields
    assert summary["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert summary["live_order_capable"] is False
    assert summary["fee_schedule_verified"] is False
    assert summary["starting_capital_usd"] == pytest.approx(200_000.0)
    assert summary["starting_capital_usd_str"] == "200000.00"
    assert summary["pair_count"] == 12
    assert set(summary["clusters"].keys()) == set(PAIR_CLUSTERS.keys())

    # Baseline realistic performance (positive net alpha, NOT absurdly fake)
    base_net = summary["baseline"]["net_metrics"]
    assert summary["baseline"]["total_trades"] > 20
    assert base_net["sharpe"] > 0.5
    assert base_net["max_drawdown"] < 0.15
    assert summary["baseline"]["signal_diagnostics"]["max_abs_net_beta"] < 1e-8
    assert summary["baseline"]["signal_diagnostics"]["max_abs_coin_weight"] <= 0.05 + 1e-9

    # Anti-regime-break guard actually exercised by mid-sample structural shock
    sd = summary["baseline"]["signal_diagnostics"]
    assert (sd["stop_z_triggers"] + sd["stop_variance_triggers"] + sd["stop_half_life_triggers"]) > 0

    # Cost stress 1.0x / 1.5x / 2.0x / 3.0x monotonicity
    cs = summary["cost_stress"]
    assert cs["multipliers"] == [1.0, 1.5, 2.0, 3.0]
    assert cs["monotonic"] is True
    assert cs["rows"][0]["positive_net_return"] is True
    assert cs["rows"][2]["positive_net_return"] is True  # Survives 2.0x costs

    # Capacity scaling $100k -> $250M
    cap = summary["capacity_decay"]
    assert cap["tiers"][0]["aum_usd"] == pytest.approx(100_000.0)
    assert cap["tiers"][-1]["aum_usd"] == pytest.approx(250_000_000.0)
    assert cap["breakeven_aum_usd"] > 100_000.0

    # Purged Walk-Forward OOS
    wf = summary["purged_walk_forward_oos"]
    assert wf["n_folds"] == 5
    assert wf["purge_bars"] == 5
    assert wf["embargo_bars"] == 5
    assert wf["positive_oos_folds"] >= 3

    # DSR (N=320, FIRM_SR_SD=0.91) & CSCV PBO
    dsr_d = summary["dsr_discipline"]
    assert dsr_d["n_trials"] == REGISTRY_TRIALS
    assert dsr_d["firm_sr_sd"] == pytest.approx(0.91)
    assert 0.0 <= dsr_d["psr"] <= 1.0
    assert 0.0 <= dsr_d["dsr"] <= 1.0

    pbo_d = summary["cscv_pbo"]
    assert pbo_d["n_combinations"] == 70
    assert pbo_d["n_configs"] == 12
    assert 0.0 <= pbo_d["pbo"] <= 1.0

    # All 7 historical crypto crises
    crises = summary["seven_crisis_stress"]
    assert crises["total_scenarios"] == 7
    expected_ids = {s["id"] for s in CRISIS_SCENARIO_SPECS}
    actual_ids = {row["crisis_id"] for row in crises["scenarios"]}
    assert actual_ids == expected_ids
    assert crises["all_survived"] is True
    assert crises["worst_crisis_drawdown"] < 0.15

    # Built-in lookahead audit passed
    assert summary["lookahead_audit"]["passed"] is True
    assert summary["lookahead_audit"]["weight_mismatches"] == 0
    assert summary["lookahead_audit"]["sim_mismatches"] == 0


def test_ou_half_life_and_cscv_pbo_unit_properties() -> None:
    # Fast mean-reverting AR(1) phi=0.7 -> half-life = -ln(2)/ln(0.7) ~ 1.94 bars
    rng = random.Random(12)
    series = [0.0]
    for _ in range(120):
        series.append(0.7 * series[-1] + rng.gauss(0.0, 0.01))
    hl, phi, is_stat = estimate_causal_ou_half_life(series)
    assert is_stat is True
    assert 0.4 < phi < 0.9
    assert 0.5 < hl < 6.0

    # Explosive / trending series -> non-stationary broken half-life
    explosive = [0.01 * (1.08 ** k) for k in range(40)]
    hl_e, phi_e, is_stat_e = estimate_causal_ou_half_life(explosive)
    assert is_stat_e is False
    assert phi_e >= 1.0
    assert math.isfinite(hl_e)

    # CSCV PBO on pure deterministic alpha vs noisy configs
    r_good = [0.002 + 0.0005 * math.sin(i) for i in range(160)]
    r_bad1 = [-0.001 + 0.002 * math.cos(i) for i in range(160)]
    r_bad2 = [0.0001 * math.sin(i * 1.7) for i in range(160)]
    res = compute_cscv_pbo([r_good, r_bad1, r_bad2], n_splits=8)
    assert res["n_combinations"] == 70
    assert res["pbo"] == pytest.approx(0.0)
    assert json.dumps(dumps_strict_json(res), allow_nan=False)


# ---------------------------------------------------------------------------
# 9. Audit Regression Tests (Finding #15)
# ---------------------------------------------------------------------------
def test_finding15_unarrived_and_stale_pair_rows_do_not_contaminate_beta_tracker_or_healthy_pairs() -> None:
    """Finding #15: pairs join strictly by common decision_ts_ms and validate arrival/freshness
    BEFORE updating the shared BTC-beta tracker, Kalman states, marks, or fills."""
    full_ds = make_synthetic_kalman_pairs_dataset(n_bars=90, seed=1515, include_structural_shock=False)
    subset_keys = ("ETH/BTC", "SOL/ETH", "JUP/SOL")

    # Baseline where JUP/SOL has an unarrived row at bar 45 and a stale row at bar 55
    ds_a = {pid: list(full_ds[pid]) for pid in subset_keys}
    b45 = ds_a["JUP/SOL"][45]
    ds_a["JUP/SOL"][45] = PairBar(
        **{**b45.__dict__, "arrival_ts_ms": b45.event_ts_ms + 5_000, "decision_ts_ms": b45.event_ts_ms + 250}
    )
    b55 = ds_a["JUP/SOL"][55]
    ds_a["JUP/SOL"][55] = PairBar(
        **{**b55.__dict__, "event_ts_ms": b55.event_ts_ms - 7_200_000, "arrival_ts_ms": b55.event_ts_ms + 250}
    )

    # Adversarial twin: wildly mutate the unarrived (bar 45) & stale (bar 55) JUP/SOL rows
    # including shared coin SOL (px_x), JUP (px_y), btc_px, and funding!
    ds_b = {pid: list(ds_a[pid]) for pid in subset_keys}
    ds_b["JUP/SOL"][45] = PairBar(
        **{
            **ds_a["JUP/SOL"][45].__dict__,
            "px_y": b45.px_y * 12.0,
            "px_x": b45.px_x * 12.0,
            "btc_px": (b45.btc_px or 85_000.0) * 8.0,
            "funding_x": 0.45,
            "funding_y": -0.45,
        }
    )
    ds_b["JUP/SOL"][55] = PairBar(
        **{
            **ds_a["JUP/SOL"][55].__dict__,
            "px_y": b55.px_y * 0.08,
            "px_x": b55.px_x * 15.0,
            "btc_px": (b55.btc_px or 85_000.0) * 0.15,
            "funding_x": -0.50,
            "funding_y": 0.50,
        }
    )

    cfg = KalmanPairsConfig()
    w_a = generate_kalman_pair_weights_causal(ds_a, cfg, live=False)
    w_b = generate_kalman_pair_weights_causal(ds_b, cfg, live=False)

    assert w_a.pair_signals["JUP/SOL"][45].state == "FAIL_CLOSED_UNARRIVED_DATA"
    assert w_a.pair_signals["JUP/SOL"][55].state == "FAIL_CLOSED_STALE_DATA"
    assert w_b.pair_signals["JUP/SOL"][45].state == "FAIL_CLOSED_UNARRIVED_DATA"
    assert w_b.pair_signals["JUP/SOL"][55].state == "FAIL_CLOSED_STALE_DATA"

    # Shared BTC-beta tracker, healthy pairs' signals, and ALL projected weights MUST be bit-for-bit identical!
    assert w_a.coin_betas_to_btc == w_b.coin_betas_to_btc
    assert w_a.coin_weights == w_b.coin_weights
    assert w_a.pair_signals["ETH/BTC"] == w_b.pair_signals["ETH/BTC"]
    assert w_a.pair_signals["SOL/ETH"] == w_b.pair_signals["SOL/ETH"]

    # Portfolio simulator marks, funding, returns & equity curve MUST also be bit-for-bit identical!
    sim_a = simulate_kalman_pairs_portfolio(ds_a, cfg, precomputed_weights=w_a, live=False)
    sim_b = simulate_kalman_pairs_portfolio(ds_b, cfg, precomputed_weights=w_b, live=False)
    assert sim_a["net_returns"] == sim_b["net_returns"]
    assert sim_a["equity_curve_usd"] == sim_b["equity_curve_usd"]

    # Also verify shifted-pair alignment by common decision_ts_ms (1-bar forward shift never leaks at t=0!)
    n_sub = 50
    shifted_a = {
        "ETH/BTC": list(full_ds["ETH/BTC"][:n_sub]),
        "JUP/SOL": list(full_ds["JUP/SOL"][1 : n_sub + 1]),
    }
    shifted_b = {
        "ETH/BTC": list(full_ds["ETH/BTC"][:n_sub]),
        "JUP/SOL": [
            PairBar(**{**shifted_a["JUP/SOL"][0].__dict__, "px_y": 999.0, "px_x": 9999.0, "btc_px": 999_999.0})
        ] + list(shifted_a["JUP/SOL"][1:]),
    }
    ws_a = generate_kalman_pair_weights_causal(shifted_a, cfg, live=False)
    ws_b = generate_kalman_pair_weights_causal(shifted_b, cfg, live=False)
    assert len(ws_a.timestamps_ms) == n_sub + 1
    assert ws_a.pair_signals["JUP/SOL"][0].state == "FAIL_CLOSED_MISSING_BAR"
    assert ws_a.coin_betas_to_btc[0] == ws_b.coin_betas_to_btc[0]
    assert ws_a.coin_weights[0] == ws_b.coin_weights[0]


def test_audit_h8_unarrived_quote_preserves_holdings_and_records_pending_reduction() -> None:
    """Audit A Finding H8: NEVER execute fills on missing/unarrived quotes.

    Delaying bar 31 by 1 ms beyond decision on the ETH/BTC funding fixture MUST book
    zero fills on bar 31, preserve both ~5% holdings unchanged with pending reduction
    intents recorded, incur zero phantom unwind return on bar 31, and execute reductions
    only when arrived executable quotes & depth resume on bar 32.
    """
    n = 45
    px_x = [100.0] * n
    px_y = [100.0] * n
    rng = random.Random(9)
    for t in range(1, 30):
        px_y[t] = 100.0 * math.exp(rng.gauss(0.0, 0.006))
    for t in range(30, n):
        px_y[t] = 97.6

    bars = _make_single_pair_bars(
        px_x,
        px_y,
        pair_id="ETH/BTC",
        cluster="L1_ROTATION",
        sym_y="ETH",
        sym_x="BTC",
        hs_y=2.0,
        hs_x=1.5,
        funding_y=0.002,
        funding_x=0.005,
    )
    # Delay bar 31 by exactly 1 ms beyond decision_ts_ms -> unarrived at decision!
    b31 = bars[31]
    bars[31] = PairBar(
        **{
            **b31.__dict__,
            "arrival_ts_ms": b31.event_ts_ms + 201,
            "decision_ts_ms": b31.event_ts_ms + 200,
        }
    )

    # Adversarial twin with wildly mutated unarrived bar 31 marks & funding -> bit-for-bit identical!
    bars_mut = list(bars)
    bars_mut[31] = PairBar(
        **{
            **bars[31].__dict__,
            "px_y": 500.0,
            "px_x": 20.0,
            "funding_y": 0.40,
            "funding_x": -0.40,
        }
    )

    cfg = KalmanPairsConfig(
        warmup_bars=24,
        entry_z=2.0,
        exit_z=0.4,
        stop_z=5.0,
        neutrality_mode="dollar_neutral",
        r_obs_init=4e-5,
        q_alpha=1e-7,
        q_beta=1e-7,
        taker_fee_bp=4.5,
    )

    sim_through_30 = simulate_kalman_pairs_portfolio(bars[:31], cfg, starting_capital_usd=200_000.0, live=False)
    sim_through_31 = simulate_kalman_pairs_portfolio(bars[:32], cfg, starting_capital_usd=200_000.0, live=False)
    sim_full = simulate_kalman_pairs_portfolio(bars, cfg, starting_capital_usd=200_000.0, live=False)
    sim_mut = simulate_kalman_pairs_portfolio(bars_mut, cfg, starting_capital_usd=200_000.0, live=False)

    # Bar 30 opened ~+5% ETH / ~-5% BTC
    w30 = sim_full["executed_weights"][30]
    assert w30["ETH"] > 0.04
    assert w30["BTC"] < -0.04

    # 1. Bar 31 (unarrived by 1 ms): ZERO fills booked, ZERO turnover added, ZERO phantom unwind return!
    assert sim_through_31["total_trades"] == sim_through_30["total_trades"]
    assert sim_through_31["total_turnover"] == sim_through_30["total_turnover"]
    assert sim_full["gross_returns"][31] == 0.0
    assert sim_full["net_returns"][31] == 0.0
    assert sim_full["equity_curve_usd"][31] == sim_full["equity_curve_usd"][30]

    # 2. Holdings preserved unchanged across unarrived bar 31 & pending reductions recorded for BOTH legs!
    assert sim_full["held_weights"][31] == w30
    assert sim_full["executed_weights"][31] == w30
    assert sim_through_31["pending_reductions"] == {"BTC": 0.0, "ETH": 0.0}
    assert sim_full["pending_reduction_count"] >= 2
    ev31 = [ev for ev in sim_full["pending_reduction_events"] if ev["bar_index"] == 31]
    assert {ev["coin"] for ev in ev31} == {"ETH", "BTC"}
    assert all(ev["target_weight"] == 0.0 and ev["reason"] == "UNARRIVED_OR_MISSING_QUOTE" for ev in ev31)

    # 3. Bar 32 (arrived quotes & depth resume): pending reductions execute cleanly with real costs!
    assert sim_full["held_weights"][32] == w30
    assert sim_full["executed_weights"][32]["ETH"] == 0.0
    assert sim_full["executed_weights"][32]["BTC"] == 0.0
    assert sim_full["pending_reductions"] == {}

    # 4. Mutating unarrived bar 31 leaves entire simulation bit-for-bit identical & strict RFC-8259 JSON!
    assert sim_full["net_returns"] == sim_mut["net_returns"]
    assert sim_full["executed_weights"] == sim_mut["executed_weights"]
    assert sim_full["equity_curve_usd"] == sim_mut["equity_curve_usd"]
    json.dumps(sim_full, allow_nan=False)
