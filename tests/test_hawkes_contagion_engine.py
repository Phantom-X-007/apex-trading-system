"""Offline deterministic test suite for Diamond #13 — Multivariate Hawkes Contagion Engine.

Proves:
  1. Exact O(N) recursive log-likelihood matches O(N^2) brute-force double-sum to < 1e-10
     (1D, 2D, 3D, unmarked, marked, strictly ordered and simultaneous/tied timestamps).
  2. Exact analytical gradient matches central finite differences to < 1e-6.
  3. Deterministic Ogata thinning simulator matches stationary theoretical mean intensity
     E[lambda] = (I - Gamma)^{-1} mu.
  4. Exact L-BFGS-B MLE accurately recovers planted baseline mu and branching ratio rho(Gamma)
     on Ogata-simulated paths for both calm (rho ~ 0.25) and clustered (rho ~ 0.78) regimes,
     plus 3D cross-venue spillover recovery (Binance -> Hyperliquid -> Liquidations).
  5. Synthetic flash-crash liquidation cascade drives rho(Gamma) into CRITICAL_CONTAGION,
     triggers House MM defensive PULL_QUOTES (3.0x, toxic_side="bid"), suppresses fade during
     criticality, and detects post-cascade peak-decay into fade readiness (fade_direction="long").
  6. Mandatory GROUND_TRUTH.md §0.6 / §6.5 bit-for-bit causal lookahead shuffling invariance
     on both compute_hawkes_intensities_causal and evaluate_contagion_stream_causal, plus
     mixed clock-domain rejection.
  7. Strict json.dumps(..., allow_nan=False) serialization across all public dataclasses and
     AST zero-network/signing/disk/clock I/O purity audit.
"""
from __future__ import annotations

import ast
import json
from pathlib import Path

import numpy as np
import pytest

from apex.micro.hawkes_contagion_engine import (
    ACTION_NORMAL,
    ACTION_PULL,
    ACTION_WIDEN,
    REGIME_CALM,
    REGIME_CRITICAL,
    REGIME_ELEVATED,
    ContagionRegimeAlert,
    HawkesContagionState,
    HawkesParams,
    PointEvent,
    _compress_timestamps,
    _recursive_ll_and_grad,
    classify_contagion_regime,
    compute_branching_matrix,
    compute_cross_venue_spillover,
    compute_hawkes_intensities_causal,
    compute_mm_defense,
    compute_spectral_radius,
    evaluate_contagion_stream_causal,
    fit_multivariate_hawkes_mle,
    hawkes_log_likelihood_bruteforce,
    hawkes_log_likelihood_recursive,
    simulate_hawkes_ogata,
    validate_events,
)


# ---------------------------------------------------------------------------
# 1. Exact O(N) Recursive vs O(N^2) Brute-Force Log-Likelihood (< 1e-10)
# ---------------------------------------------------------------------------


def test_recursive_log_likelihood_matches_bruteforce_2d_and_3d() -> None:
    """Exact O(N) recursive log-likelihood must match brute-force O(N^2) to < 1e-10."""
    # 2D bivariate order-flow (asymmetric alpha and asymmetric beta)
    params_2d = HawkesParams(
        mu=(0.45, 0.35),
        alpha=((0.70, 0.25), (0.30, 0.85)),
        beta=((2.20, 1.40), (1.80, 2.50)),
        dim_names=("buy_aggressor", "sell_aggressor"),
    )
    events_2d = simulate_hawkes_ogata(params_2d, t_end=120.0, seed=101)
    assert len(events_2d) > 60

    ll_rec_2d = hawkes_log_likelihood_recursive(events_2d, params_2d, t_start=0.0, t_end=120.0)
    ll_bf_2d = hawkes_log_likelihood_bruteforce(events_2d, params_2d, t_start=0.0, t_end=120.0)
    assert abs(ll_rec_2d - ll_bf_2d) < 1e-10

    # 3D cross-venue (Binance trades -> Hyperliquid trades -> HL liquidations)
    params_3d = HawkesParams(
        mu=(0.60, 0.30, 0.08),
        alpha=(
            (0.90, 0.15, 0.05),
            (0.80, 0.50, 0.20),
            (0.45, 0.65, 0.70),
        ),
        beta=(
            (3.00, 2.00, 1.50),
            (2.50, 2.20, 1.80),
            (1.60, 2.10, 2.40),
        ),
        dim_names=("binance_trades", "hyperliquid_trades", "hl_liquidations"),
    )
    events_3d = simulate_hawkes_ogata(params_3d, t_end=100.0, seed=202)
    assert len(events_3d) > 100

    ll_rec_3d = hawkes_log_likelihood_recursive(events_3d, params_3d, t_start=0.0, t_end=100.0)
    ll_bf_3d = hawkes_log_likelihood_bruteforce(events_3d, params_3d, t_start=0.0, t_end=100.0)
    assert abs(ll_rec_3d - ll_bf_3d) < 1e-10


def test_recursive_log_likelihood_matches_bruteforce_with_ties_and_marks() -> None:
    """Simultaneous millisecond timestamps and marks must still match brute-force < 1e-10."""
    params = HawkesParams(
        mu=(0.40, 0.50),
        alpha=((0.60, 0.30), (0.20, 0.75)),
        beta=((1.80, 1.20), (2.40, 2.10)),
    )
    # Deliberate tied timestamps across same & different dimensions + non-unit marks
    events = [
        PointEvent(ts=1.000, dim=0, mark=1.5),
        PointEvent(ts=1.000, dim=1, mark=2.0),
        PointEvent(ts=1.000, dim=0, mark=0.5),
        PointEvent(ts=1.250, dim=1, mark=1.2),
        PointEvent(ts=1.250, dim=1, mark=0.8),
        PointEvent(ts=2.000, dim=0, mark=3.0),
        PointEvent(ts=2.001, dim=1, mark=1.0),
        PointEvent(ts=5.500, dim=0, mark=2.5),
        PointEvent(ts=5.500, dim=1, mark=1.1),
        PointEvent(ts=6.000, dim=0, mark=1.0),
    ]
    for use_marks in (False, True):
        ll_rec = hawkes_log_likelihood_recursive(events, params, t_start=0.0, t_end=10.0, use_marks=use_marks)
        ll_bf = hawkes_log_likelihood_bruteforce(events, params, t_start=0.0, t_end=10.0, use_marks=use_marks)
        assert abs(ll_rec - ll_bf) < 1e-10

    # Permutation of simultaneous events at ts=1.000 must leave strict < t_k intensities identical
    lam_orig = compute_hawkes_intensities_causal(events, params)
    # All three events at ts=1.000 see strictly prior empty history -> mu
    assert np.allclose(lam_orig[0], [0.40, 0.50], atol=1e-15)
    assert np.allclose(lam_orig[1], [0.40, 0.50], atol=1e-15)
    assert np.allclose(lam_orig[2], [0.40, 0.50], atol=1e-15)
    # Both tied events at ts=1.250 see identical strictly prior history from ts=1.000
    assert np.allclose(lam_orig[3], lam_orig[4], atol=1e-15)


def test_analytical_gradient_matches_finite_differences() -> None:
    """Exact O(N) analytical gradient wrt (mu, alpha, beta) matches central FD to < 1e-6."""
    params = HawkesParams(
        mu=(0.55, 0.40),
        alpha=((0.50, 0.25), (0.35, 0.65)),
        beta=((1.90, 1.30), (2.20, 2.60)),
    )
    events = simulate_hawkes_ogata(params, t_end=60.0, seed=77)
    ev_tuple = validate_events(events, n_dims=2)
    _, dt, n_occ, mark_sum, dim_events = _compress_timestamps(ev_tuple, 2, use_marks=False)

    mu = params.mu_array()
    alpha = params.alpha_array()
    beta = params.beta_array()
    _, g_mu, g_alpha, g_beta = _recursive_ll_and_grad(
        mu, alpha, beta, dt, n_occ, mark_sum, dim_events, 0.0, 60.0, compute_grad=True
    )

    eps = 1e-6
    for i in range(2):
        mp, mm = mu.copy(), mu.copy()
        mp[i] += eps
        mm[i] -= eps
        ll_p, *_ = _recursive_ll_and_grad(mp, alpha, beta, dt, n_occ, mark_sum, dim_events, 0.0, 60.0, False)
        ll_m, *_ = _recursive_ll_and_grad(mm, alpha, beta, dt, n_occ, mark_sum, dim_events, 0.0, 60.0, False)
        fd = (ll_p - ll_m) / (2.0 * eps)
        assert abs(g_mu[i] - fd) < 1e-6

    for i in range(2):
        for j in range(2):
            ap, am = alpha.copy(), alpha.copy()
            ap[i, j] += eps
            am[i, j] -= eps
            ll_p, *_ = _recursive_ll_and_grad(mu, ap, beta, dt, n_occ, mark_sum, dim_events, 0.0, 60.0, False)
            ll_m, *_ = _recursive_ll_and_grad(mu, am, beta, dt, n_occ, mark_sum, dim_events, 0.0, 60.0, False)
            assert abs(g_alpha[i, j] - (ll_p - ll_m) / (2.0 * eps)) < 1e-6

            bp, bm = beta.copy(), beta.copy()
            bp[i, j] += eps
            bm[i, j] -= eps
            ll_p, *_ = _recursive_ll_and_grad(mu, alpha, bp, dt, n_occ, mark_sum, dim_events, 0.0, 60.0, False)
            ll_m, *_ = _recursive_ll_and_grad(mu, alpha, bm, dt, n_occ, mark_sum, dim_events, 0.0, 60.0, False)
            assert abs(g_beta[i, j] - (ll_p - ll_m) / (2.0 * eps)) < 1e-6


# ---------------------------------------------------------------------------
# 2. Ogata Simulator Determinism & MLE Recovery (Calm rho~0.25 & Clustered rho~0.78)
# ---------------------------------------------------------------------------


def test_ogata_determinism_and_stationary_mean_rate() -> None:
    """Ogata thinning is bit-for-bit reproducible and matches E[lambda] = (I - Gamma)^{-1} mu."""
    params = HawkesParams(
        mu=(0.50, 0.30),
        alpha=((0.40, 0.20), (0.15, 0.50)),
        beta=((2.00, 2.00), (2.00, 2.00)),
    )
    e1 = simulate_hawkes_ogata(params, t_end=1500.0, seed=2026)
    e2 = simulate_hawkes_ogata(params, t_end=1500.0, seed=2026)
    e3 = simulate_hawkes_ogata(params, t_end=1500.0, seed=2027)

    assert e1 == e2
    assert e1 != e3

    expected_rates = params.stationary_intensities()
    assert expected_rates is not None
    emp_rates = [sum(1 for e in e1 if e.dim == d) / 1500.0 for d in range(2)]
    for emp, exp_r in zip(emp_rates, expected_rates):
        assert abs(emp - exp_r) / exp_r < 0.08


def test_mle_recovers_calm_and_clustered_hawkes_parameters() -> None:
    """MLE accurately recovers planted baseline mu and spectral radius rho(Gamma) in both regimes."""
    # Case A: Low-branching calm exogenous regime (exact rho(Gamma) = 0.25)
    # Gamma = [[0.20, 0.05], [0.05, 0.20]] -> eigenvalues 0.25, 0.15 -> rho = 0.25
    beta_calm = 2.0
    params_calm = HawkesParams(
        mu=(0.60, 0.50),
        alpha=((0.20 * beta_calm, 0.05 * beta_calm), (0.05 * beta_calm, 0.20 * beta_calm)),
        beta=((beta_calm, beta_calm), (beta_calm, beta_calm)),
        dim_names=("buy", "sell"),
    )
    assert abs(params_calm.spectral_radius() - 0.25) < 1e-12

    events_calm = simulate_hawkes_ogata(params_calm, t_end=1800.0, seed=13)
    fit_calm = fit_multivariate_hawkes_mle(
        events_calm,
        n_dims=2,
        t_start=0.0,
        t_end=1800.0,
        dim_names=("buy", "sell"),
    )
    assert fit_calm.converged
    assert abs(fit_calm.spectral_radius - 0.25) < 0.06
    assert classify_contagion_regime(fit_calm.spectral_radius) == REGIME_CALM
    assert abs(fit_calm.params.mu[0] - 0.60) < 0.08
    assert abs(fit_calm.params.mu[1] - 0.50) < 0.08

    # Case B: High-branching clustered regime (exact rho(Gamma) = 0.78)
    # Gamma = [[0.58, 0.20], [0.20, 0.58]] -> eigenvalues 0.78, 0.38 -> rho = 0.78
    beta_clust = 2.5
    params_clust = HawkesParams(
        mu=(0.35, 0.35),
        alpha=((0.58 * beta_clust, 0.20 * beta_clust), (0.20 * beta_clust, 0.58 * beta_clust)),
        beta=((beta_clust, beta_clust), (beta_clust, beta_clust)),
        dim_names=("buy", "sell"),
    )
    assert abs(params_clust.spectral_radius() - 0.78) < 1e-12

    events_clust = simulate_hawkes_ogata(params_clust, t_end=1000.0, seed=31)
    fit_clust = fit_multivariate_hawkes_mle(
        events_clust,
        n_dims=2,
        t_start=0.0,
        t_end=1000.0,
        dim_names=("buy", "sell"),
    )
    assert fit_clust.converged
    assert abs(fit_clust.spectral_radius - 0.78) < 0.06
    assert classify_contagion_regime(fit_clust.spectral_radius) == REGIME_ELEVATED
    assert abs(fit_clust.params.mu[0] - 0.35) < 0.08
    assert abs(fit_clust.params.mu[1] - 0.35) < 0.08


def test_cross_venue_spillover_attribution_binance_to_hyperliquid() -> None:
    """3D Hawkes accurately quantifies share of Hyperliquid/liquidation activity triggered by Binance."""
    # Dim 0: binance_trades, Dim 1: hyperliquid_trades, Dim 2: hl_liquidations
    # Strong one-way lead from Binance -> Hyperliquid -> HL liquidations
    beta = 2.0
    gamma_true = np.array(
        [
            [0.35, 0.02, 0.00],  # Binance mostly self-exciting
            [0.45, 0.20, 0.05],  # Hyperliquid strongly excited by Binance
            [0.10, 0.35, 0.30],  # Liquidations triggered by HL trades + Binance
        ],
        dtype=np.float64,
    )
    params = HawkesParams(
        mu=(0.80, 0.15, 0.05),
        alpha=tuple(tuple(float(v) for v in row) for row in (gamma_true * beta)),
        beta=((beta, beta, beta), (beta, beta, beta), (beta, beta, beta)),
        dim_names=("binance_trades", "hyperliquid_trades", "hl_liquidations"),
    )
    true_spill = compute_cross_venue_spillover(params, source_dims=(0,), target_dims=(1, 2))
    assert 0.55 < true_spill["equilibrium_spillover"] < 0.90

    events = simulate_hawkes_ogata(params, t_end=1200.0, seed=99)
    fit = fit_multivariate_hawkes_mle(
        events,
        n_dims=3,
        t_start=0.0,
        t_end=1200.0,
        shared_beta=True,
        dim_names=("binance_trades", "hyperliquid_trades", "hl_liquidations"),
    )
    est_spill = compute_cross_venue_spillover(fit.params, source_dims=(0,), target_dims=(1, 2))
    assert abs(est_spill["equilibrium_spillover"] - true_spill["equilibrium_spillover"]) < 0.10
    assert abs(fit.spectral_radius - params.spectral_radius()) < 0.08


# ---------------------------------------------------------------------------
# 3. Synthetic Flash-Crash Liquidation Cascade -> Quote Pull -> Post-Cascade Fade
# ---------------------------------------------------------------------------


def _build_flash_crash_stream() -> list[PointEvent]:
    """Build deterministic 3-phase synthetic order-flow stream:
      Phase 1 [0, 240s):    Calm exogenous balanced buy/sell flow (rho ~ 0.15)
      Phase 2 [240, 300s):  Violent self-exciting sell/liquidation cascade burst
      Phase 3 [300, 620s):  Post-crash calm exogenous recovery
    """
    calm_params = HawkesParams(
        mu=(0.35, 0.35),
        alpha=((0.20, 0.05), (0.05, 0.20)),
        beta=((2.0, 2.0), (2.0, 2.0)),
        dim_names=("buy_aggressor", "sell_aggressor"),
    )
    # Explosive sell-side cascade with strong sell self-excitation
    crash_params = HawkesParams(
        mu=(0.15, 0.40),
        alpha=((0.30, 0.10), (0.20, 1.88)),
        beta=((2.0, 2.0), (2.0, 2.0)),
        dim_names=("buy_aggressor", "sell_aggressor"),
    )

    p1 = simulate_hawkes_ogata(
        calm_params,
        t_start=0.0,
        t_end=240.0,
        seed=501,
        dim_venues=("hyperliquid", "hyperliquid"),
        dim_sides=("buy", "sell"),
    )
    p2 = simulate_hawkes_ogata(
        crash_params,
        t_start=240.0,
        t_end=300.0,
        seed=502,
        allow_supercritical=False,
        dim_venues=("hyperliquid", "hyperliquid"),
        dim_sides=("buy", "sell"),
    )
    # Inject a deterministic high-frequency liquidation flurry inside [275, 295s]
    rng = np.random.default_rng(503)
    flurry: list[PointEvent] = []
    t_f = 275.0
    for _ in range(95):
        t_f += float(rng.exponential(0.18))
        if t_f >= 299.5:
            break
        flurry.append(PointEvent(ts=t_f, dim=1, mark=1.0, venue="hyperliquid", side="sell"))

    p3 = simulate_hawkes_ogata(
        calm_params,
        t_start=300.0,
        t_end=620.0,
        seed=504,
        dim_venues=("hyperliquid", "hyperliquid"),
        dim_sides=("buy", "sell"),
    )

    combined = sorted(p1 + p2 + flurry + p3, key=lambda e: e.ts)
    return combined


def test_flash_crash_cascade_triggers_quote_pull_then_post_cascade_fade() -> None:
    """Flash-crash liquidation burst must trigger CRITICAL_CONTAGION & PULL_QUOTES, then fade."""
    events = _build_flash_crash_stream()

    states, alerts = evaluate_contagion_stream_causal(
        events,
        window_s=120.0,
        n_dims=2,
        refit_interval_s=20.0,
        min_window_s=120.0,
        buy_dims=(0,),
        sell_dims=(1,),
        shared_beta=True,
        dim_names=("buy_aggressor", "sell_aggressor"),
    )
    assert len(states) >= 15

    # Phase 1 [<= 240s]: calm regime, normal quoting, no premature fade
    pre_crash = [s for s in states if s.ts <= 240.0]
    assert len(pre_crash) >= 3
    assert all(s.regime == REGIME_CALM for s in pre_crash)
    assert all(s.mm_quote_action == ACTION_NORMAL for s in pre_crash)
    assert all(s.mm_spread_multiplier == 1.0 for s in pre_crash)
    assert all(not s.post_cascade_fade_ready for s in pre_crash)

    # Phase 2: CRITICAL_CONTAGION triggered with House MM quote pull on bid side
    critical_states = [s for s in states if s.regime == REGIME_CRITICAL]
    assert len(critical_states) >= 1
    assert any(
        s.mm_quote_action == ACTION_PULL
        and s.mm_spread_multiplier == 3.0
        and s.toxic_side == "bid"
        for s in critical_states
    )
    # Never fire contrarian fade while criticality is still active
    assert all(not s.post_cascade_fade_ready for s in critical_states)

    # Phase 3: Once criticality drops below 0.80 and sell intensity decays, fade triggers long
    post_critical_t = critical_states[0].ts
    fade_states = [s for s in states if s.ts > post_critical_t and s.post_cascade_fade_ready]
    assert len(fade_states) >= 1
    first_fade = fade_states[0]
    assert first_fade.spectral_radius < 0.80
    assert first_fade.cascade_decay_ratio <= 0.50
    assert first_fade.fade_direction == "long"

    # Alerts must include both CRITICAL_CONTAGION_PULL_QUOTES and POST_CASCADE_FADE_READY
    alert_types = [a.alert_type for a in alerts]
    assert "CRITICAL_CONTAGION_PULL_QUOTES" in alert_types
    assert "POST_CASCADE_FADE_READY" in alert_types


def test_mm_defense_monotonicity_and_thresholds() -> None:
    """Verify exact House MM spread multiplier curve and toxic-side routing across all regimes."""
    assert classify_contagion_regime(0.0) == REGIME_CALM
    assert classify_contagion_regime(0.4999) == REGIME_CALM
    assert classify_contagion_regime(0.50) == REGIME_ELEVATED
    assert classify_contagion_regime(0.7999) == REGIME_ELEVATED
    assert classify_contagion_regime(0.80) == REGIME_CRITICAL
    assert classify_contagion_regime(0.95) == REGIME_CRITICAL

    m_calm, act_calm, side_calm = compute_mm_defense(0.30, -0.80)
    assert (m_calm, act_calm, side_calm) == (1.0, ACTION_NORMAL, "none")

    m_mid, act_mid, side_mid = compute_mm_defense(0.65, -0.80)
    assert act_mid == ACTION_WIDEN
    assert side_mid == "none"
    assert abs(m_mid - 2.0) < 1e-12

    m_crit_sell, act_crit_sell, side_sell = compute_mm_defense(0.85, -0.50)
    assert (m_crit_sell, act_crit_sell, side_sell) == (3.0, ACTION_PULL, "bid")

    m_crit_buy, act_crit_buy, side_buy = compute_mm_defense(0.85, +0.50)
    assert (m_crit_buy, act_crit_buy, side_buy) == (3.0, ACTION_PULL, "ask")

    m_crit_both, act_crit_both, side_both = compute_mm_defense(0.85, 0.05)
    assert (m_crit_both, act_crit_both, side_both) == (3.0, ACTION_PULL, "both")


# ---------------------------------------------------------------------------
# 4. Mandatory GROUND_TRUTH.md §0.6 / §6.5 Causal Lookahead Shuffling Invariance
# ---------------------------------------------------------------------------


def test_lookahead_shuffling_invariance_intensities_and_stream() -> None:
    """Mutating, shuffling, or deleting events strictly after T_cut changes NOTHING at <= T_cut."""
    params = HawkesParams(
        mu=(0.45, 0.40),
        alpha=((0.75, 0.25), (0.30, 0.80)),
        beta=((2.0, 1.5), (1.8, 2.2)),
    )
    base_events = simulate_hawkes_ogata(params, t_end=360.0, seed=777)
    t_cut = 180.0

    prefix = [e for e in base_events if e.ts <= t_cut]
    suffix = [e for e in base_events if e.ts > t_cut]
    assert len(prefix) > 80 and len(suffix) > 80

    # Construct violently mutated future (flipped dims, shuffled inter-arrivals, extra crash flurry)
    rng = np.random.default_rng(999)
    mutated_future: list[PointEvent] = []
    t_cursor = t_cut + 0.05
    for idx in rng.permutation(len(suffix)):
        src = suffix[int(idx)]
        t_cursor += float(rng.exponential(0.08))
        mutated_future.append(PointEvent(ts=t_cursor, dim=1 - src.dim, mark=src.mark * 3.0))
    # Also add an extra burst at the end
    for k in range(120):
        t_cursor += 0.02
        mutated_future.append(PointEvent(ts=t_cursor, dim=1, mark=2.0))

    mutated_events = prefix + mutated_future
    truncated_events = list(prefix)

    # (A) Bit-for-bit lookahead invariance on compute_hawkes_intensities_causal
    lam_base = compute_hawkes_intensities_causal(base_events, params)
    lam_mut = compute_hawkes_intensities_causal(mutated_events, params)
    lam_trunc = compute_hawkes_intensities_causal(truncated_events, params)

    n_pre = len(prefix)
    assert np.array_equal(lam_base[:n_pre], lam_mut[:n_pre])
    assert np.array_equal(lam_base[:n_pre], lam_trunc[:n_pre])

    # Strictly < t_k invariance: changing the LAST prefix event's dim must NOT change its own lambda(t_k^-)
    flipped_last = list(prefix)
    flipped_last[-1] = PointEvent(ts=prefix[-1].ts, dim=1 - prefix[-1].dim, mark=prefix[-1].mark)
    lam_flipped = compute_hawkes_intensities_causal(flipped_last, params)
    assert np.array_equal(lam_trunc, lam_flipped)

    # (B) Bit-for-bit lookahead invariance on evaluate_contagion_stream_causal
    kwargs = dict(
        window_s=90.0,
        n_dims=2,
        refit_interval_s=30.0,
        min_window_s=60.0,
        shared_beta=True,
    )
    states_base, alerts_base = evaluate_contagion_stream_causal(base_events, **kwargs)
    states_mut, alerts_mut = evaluate_contagion_stream_causal(mutated_events, **kwargs)
    states_trunc, alerts_trunc = evaluate_contagion_stream_causal(truncated_events, **kwargs)

    sb_pre = [s for s in states_base if s.ts <= t_cut]
    sm_pre = [s for s in states_mut if s.ts <= t_cut]
    st_pre = [s for s in states_trunc if s.ts <= t_cut]
    assert len(sb_pre) >= 3
    assert sb_pre == sm_pre
    assert sb_pre == st_pre

    ab_pre = [a for a in alerts_base if a.ts <= t_cut]
    am_pre = [a for a in alerts_mut if a.ts <= t_cut]
    at_pre = [a for a in alerts_trunc if a.ts <= t_cut]
    assert ab_pre == am_pre
    assert ab_pre == at_pre


def test_clock_domain_and_input_validation_guards() -> None:
    """Mixed clock domains, unsorted timestamps, and non-stationary simulation guards must raise."""
    mixed = [
        PointEvent(ts=1.0, dim=0, ts_clock="exch"),
        PointEvent(ts=2.0, dim=1, ts_clock="recv"),
    ]
    with pytest.raises(ValueError, match="mixed clock domains"):
        validate_events(mixed, n_dims=2)

    unsorted = [PointEvent(ts=2.0, dim=0), PointEvent(ts=1.0, dim=0)]
    with pytest.raises(ValueError, match="non-decreasing"):
        validate_events(unsorted, n_dims=1)

    supercrit = HawkesParams(mu=(0.5,), alpha=((1.2,),), beta=((1.0,),))
    assert not supercrit.is_stationary()
    with pytest.raises(ValueError, match="non-stationary"):
        simulate_hawkes_ogata(supercrit, t_end=10.0, seed=1)


def test_1d_hawkes_eval_times_and_supercritical_stationarity_enforcement() -> None:
    """Verify 1D Hawkes exact recursion, eval_times query accuracy, and stationarity projection."""
    params_1d = HawkesParams(mu=(0.5,), alpha=((1.2,),), beta=((2.0,),), dim_names=("trades",))
    gamma = compute_branching_matrix(params_1d.alpha, params_1d.beta)
    assert abs(compute_spectral_radius(gamma) - 0.6) < 1e-12

    events_1d = simulate_hawkes_ogata(params_1d, t_end=80.0, seed=404)
    ll_rec = hawkes_log_likelihood_recursive(events_1d, params_1d, t_start=0.0, t_end=80.0)
    ll_bf = hawkes_log_likelihood_bruteforce(events_1d, params_1d, t_start=0.0, t_end=80.0)
    assert abs(ll_rec - ll_bf) < 1e-10

    # Verify causal eval_times against direct strict-< t_q formula
    q_times = [0.0, events_1d[0].ts, 10.0, 25.0, 50.0, 80.0]
    lam_q = compute_hawkes_intensities_causal(events_1d, params_1d, eval_times=q_times)
    for idx, t_q in enumerate(q_times):
        expected = 0.5 + sum(1.2 * np.exp(-2.0 * (t_q - e.ts)) for e in events_1d if e.ts < t_q)
        assert abs(lam_q[idx, 0] - expected) < 1e-12

    # Supercritical explosive burst still obeys enforce_stationarity=True (rho <= max_spectral_radius < 1)
    explosive_events: list[PointEvent] = []
    # 100s calm followed by 80 events packed into 1.5s
    for k in range(15):
        explosive_events.append(PointEvent(ts=float(k) * 6.0, dim=0))
    for k in range(80):
        explosive_events.append(PointEvent(ts=95.0 + k * 0.015, dim=0))
    fit_stat = fit_multivariate_hawkes_mle(
        explosive_events,
        n_dims=1,
        t_start=0.0,
        t_end=97.0,
        enforce_stationarity=True,
        max_spectral_radius=0.995,
    )
    assert fit_stat.spectral_radius <= 0.995 + 1e-12
    assert fit_stat.params.is_stationary()
    assert classify_contagion_regime(fit_stat.spectral_radius) == REGIME_CRITICAL


# ---------------------------------------------------------------------------
# 5. Strict JSON-Safety (allow_nan=False) & AST Zero-I/O Purity Audit
# ---------------------------------------------------------------------------


def test_strict_json_serialization_allow_nan_false() -> None:
    """All public dataclasses serialize cleanly with json.dumps(..., allow_nan=False)."""
    events = _build_flash_crash_stream()
    states, alerts = evaluate_contagion_stream_causal(
        events,
        window_s=120.0,
        n_dims=2,
        refit_interval_s=30.0,
        min_window_s=120.0,
        shared_beta=True,
    )
    assert states and alerts

    fit = fit_multivariate_hawkes_mle(events[:150], n_dims=2, shared_beta=True)
    spill = compute_cross_venue_spillover(fit.params, source_dims=(0,), target_dims=(1,))

    payload = {
        "sample_event": events[0].to_dict(),
        "params": fit.params.to_dict(),
        "fit": fit.to_dict(),
        "spillover": spill,
        "states": [s.to_dict() for s in states],
        "alerts": [a.to_dict() for a in alerts],
    }
    encoded = json.dumps(payload, allow_nan=False)
    decoded = json.loads(encoded)
    assert len(decoded["states"]) == len(states)
    assert len(decoded["alerts"]) == len(alerts)
    assert isinstance(states[0], HawkesContagionState)
    assert isinstance(alerts[0], ContagionRegimeAlert)


def test_ast_zero_network_signing_disk_clock_purity_audit() -> None:
    """AST audit guarantees hawkes_contagion_engine.py has zero network/signing/disk/clock I/O."""
    mod_path = Path(__file__).resolve().parent.parent / "apex" / "micro" / "hawkes_contagion_engine.py"
    source = mod_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(mod_path))

    allowed_roots = {"__future__", "dataclasses", "math", "typing", "numpy", "scipy"}
    forbidden_modules = {
        "os",
        "sys",
        "pathlib",
        "socket",
        "http",
        "urllib",
        "requests",
        "httpx",
        "aiohttp",
        "websockets",
        "ccxt",
        "subprocess",
        "shutil",
        "tempfile",
        "sqlite3",
        "pickle",
        "time",
        "datetime",
        "hmac",
        "hashlib",
        "ssl",
        "web3",
        "eth_account",
    }
    forbidden_calls = {"open", "eval", "exec", "compile", "__import__", "input", "print"}

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                assert root not in forbidden_modules, f"forbidden import: {alias.name}"
                assert root in allowed_roots, f"unexpected import: {alias.name}"
        elif isinstance(node, ast.ImportFrom):
            assert node.module is not None
            root = node.module.split(".")[0]
            assert root not in forbidden_modules, f"forbidden from-import: {node.module}"
            assert root in allowed_roots, f"unexpected from-import: {node.module}"
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                assert node.func.id not in forbidden_calls, f"forbidden call: {node.func.id}"
            elif isinstance(node.func, ast.Attribute):
                assert node.func.attr not in {"urlopen", "request", "send_order", "sign_message", "read_text", "write_text"}, (
                    f"forbidden attribute call: {node.func.attr}"
                )
