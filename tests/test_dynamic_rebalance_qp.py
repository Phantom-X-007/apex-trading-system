"""Offline deterministic verification suite for apex.fund.dynamic_rebalance_qp.

Verifies:
1. Exact Discrete-Time Algebraic Riccati Equation (DARE) residual < 1e-9, SPD guarantees,
   exact scalar closed-form agreement, and strict monotonicity of trade rate R in market impact Lambda.
2. Multi-horizon Aim Portfolio assigns strictly higher weight to slower-decaying alphas than
   equally strong fast-decaying noisy alphas, and matches the GP (2013) Theorem 2 forward-looking
   exponentially weighted Markowitz sum.
3. Exact closed-form projection & L1 fee no-trade band enforce hard pilot caps
   (`max_coin = 0.05`, `max_gross = 2.0`, optional dollar neutrality `|sum(w)| <= 1e-10`) on every bar,
   including zero-trade KKT certificates and risk-reduction trimming of drifted holdings.
4. Head-to-head strictly causal backtest proves Garleanu-Pedersen Dynamic Aim Control achieves
   strictly lower turnover, lower cost drag, and strictly higher Net Sharpe than Naive Full-Rebalance
   Markowitz under realistic Hyperliquid taker fees + quadratic L2 impact (both fixed & rolling causal cov).
5. Mandatory `GROUND_TRUTH.md §0.6` bit-for-bit causal lookahead shuffling invariance test and
   shuffled-label null control test on `simulate_gp_vs_naive_causal`.
6. Strict `json.dumps(..., allow_nan=False)` serialization and full AST zero-network/signing/I/O audit.
"""
from __future__ import annotations

import ast
import json
import math
from pathlib import Path

import numpy as np
import pytest

import apex.fund.dynamic_rebalance_qp as gp_mod
from apex.fund.dynamic_rebalance_qp import (
    AlphaPredictorSpec,
    DynamicBacktestComparison,
    DynamicControlConfig,
    DynamicTradeDecision,
    RiccatiSolution,
    compute_aim_portfolio,
    decay_speed_from_half_life,
    default_apex_horizon_specs,
    generate_multi_horizon_market,
    half_life_from_decay_speed,
    project_pilot_constraints,
    simulate_gp_vs_naive_causal,
    solve_gp_riccati,
    step_dynamic_rebalance,
)


def _make_spd_pair(n: int = 8, seed: int = 7) -> tuple[np.ndarray, np.ndarray]:
    rng = np.random.default_rng(seed)
    a = rng.normal(0.0, 0.02, size=(n, n))
    sigma = a @ a.T + np.diag(rng.uniform(4e-4, 1.8e-3, size=n))
    sigma = 0.5 * (sigma + sigma.T)
    b = rng.normal(0.0, 0.01, size=(n, n))
    lam = 0.2 * (b @ b.T) + np.diag(rng.uniform(0.02, 0.08, size=n))
    lam = 0.5 * (lam + lam.T)
    return sigma, lam


# ------------------------------------------------------------------------------------------------ 1. Riccati DARE tests
def test_riccati_exact_scalar_closed_form_and_residual():
    sigma = np.array([[0.0016]], dtype=np.float64)
    lam = np.array([[0.04]], dtype=np.float64)
    gamma = 10.0
    rho = 0.999

    sol = solve_gp_riccati(sigma, lam, risk_aversion=gamma, discount_rho=rho)
    assert sol.converged is True
    assert sol.residual_norm < 1e-12

    # Exact scalar quadratic formula:
    # a = q + rho * a - rho * a^2 / (lam + a)
    # => a^2 + (lam*(1 - rho) - q)*a - q*lam = 0
    q = gamma * 0.0016
    l_val = 0.04
    b_coef = l_val * (1.0 - rho) - q
    a_exact = 0.5 * (-b_coef + math.sqrt(b_coef * b_coef + 4.0 * q * l_val))
    r_exact = a_exact / (l_val + a_exact)

    assert math.isclose(float(sol.a_matrix[0, 0]), a_exact, rel_tol=1e-12, abs_tol=1e-13)
    assert math.isclose(float(sol.trade_rate[0, 0]), r_exact, rel_tol=1e-12, abs_tol=1e-13)
    assert 0.0 < sol.trade_rate_eigs_min <= sol.trade_rate_eigs_max < 1.0


def test_riccati_multi_asset_residual_spd_and_impact_monotonicity():
    sigma, lam_base = _make_spd_pair(n=10, seed=19)
    gamma = 12.0
    rho = 0.999

    scales = (0.1, 0.5, 1.0, 3.0, 10.0, 40.0)
    prev_mean_r = 1.0
    prev_eigs = None

    for scale in scales:
        lam = lam_base * scale
        sol = solve_gp_riccati(sigma, lam, risk_aversion=gamma, discount_rho=rho)
        assert sol.converged is True
        assert sol.residual_norm < 1e-9
        assert sol.min_eigenvalue_a > 0.0
        assert sol.min_eigenvalue_aww > 0.0
        assert 0.0 < sol.trade_rate_eigs_min <= sol.trade_rate_eigs_max < 1.0

        # Direct independent verification of the Riccati equation residual
        q_mat = gamma * sigma
        r_mat = np.linalg.solve(lam + sol.a_matrix, sol.a_matrix)
        direct_res = float(
            np.linalg.norm(
                sol.a_matrix - (q_mat + rho * sol.a_matrix - rho * sol.a_matrix @ r_mat),
                ord="fro",
            )
        )
        assert direct_res < 1e-9

        # Every eigenvalue and trace/mean of R must strictly decrease as Lambda scales up
        r_eigs = np.sort(np.real(np.linalg.eigvals(sol.trade_rate)))
        assert sol.mean_trade_rate < prev_mean_r
        if prev_eigs is not None:
            assert np.all(r_eigs < prev_eigs)
        prev_mean_r = sol.mean_trade_rate
        prev_eigs = r_eigs


def test_riccati_zero_impact_limit_recovers_markowitz_and_validation():
    sigma, _ = _make_spd_pair(n=5, seed=3)
    gamma = 8.0
    lam_tiny = np.eye(5) * 1e-11
    sol = solve_gp_riccati(sigma, lam_tiny, risk_aversion=gamma, discount_rho=0.999)
    assert sol.residual_norm < 1e-9
    assert np.allclose(sol.trade_rate, np.eye(5), atol=1e-5)
    assert np.allclose(sol.a_matrix, gamma * sigma, rtol=1e-5)

    # Validation rejects non-SPD, NaN, bad rho/gamma
    bad_cov = np.array([[1.0, 2.0], [2.0, 1.0]])
    with pytest.raises(ValueError, match="SPD"):
        solve_gp_riccati(bad_cov, np.eye(2) * 0.05, risk_aversion=5.0)
    with pytest.raises(ValueError, match="discount_rho"):
        solve_gp_riccati(np.eye(2), np.eye(2) * 0.05, risk_aversion=5.0, discount_rho=1.0)
    with pytest.raises(ValueError, match="risk_aversion"):
        solve_gp_riccati(np.eye(2), np.eye(2) * 0.05, risk_aversion=0.0)


# ------------------------------------------------------------------------------------------------ 2. Aim Portfolio tests
def test_aim_portfolio_weights_slower_decaying_alpha_strictly_higher():
    sigma, lam = _make_spd_pair(n=8, seed=11)
    gamma = 10.0
    rho = 0.999
    sol = solve_gp_riccati(sigma, lam, risk_aversion=gamma, discount_rho=rho)

    # 4 horizons with strictly decreasing decay speeds (increasing half-lives)
    specs = (
        AlphaPredictorSpec("fast_1h", half_life_periods=0.25),
        AlphaPredictorSpec("medium_24h", half_life_periods=1.5),
        AlphaPredictorSpec("slow_7d", half_life_periods=7.0),
        AlphaPredictorSpec("macro_30d", half_life_periods=30.0),
    )

    rng = np.random.default_rng(101)
    common_alpha = rng.normal(0.0, 0.0020, size=8)
    common_alpha -= np.mean(common_alpha)
    factor_alphas = np.column_stack([common_alpha for _ in specs])

    aim_total, breakdown = compute_aim_portfolio(
        factor_alphas, specs, sigma, sol, risk_aversion=gamma, discount_rho=rho, return_breakdown=True
    )
    assert np.allclose(aim_total, sum(breakdown.values()), atol=1e-13)

    # Alignment mu^T w_k^{aim} and L2/L1 norms must strictly increase with half-life
    alignments = [float(np.dot(common_alpha, breakdown[s.name])) for s in specs]
    l2_norms = [float(np.linalg.norm(breakdown[s.name])) for s in specs]
    markowitz_w = np.linalg.solve(gamma * sigma, common_alpha)
    mkw_align = float(np.dot(common_alpha, markowitz_w))

    for idx in range(len(specs) - 1):
        assert alignments[idx] < alignments[idx + 1]
        assert l2_norms[idx] < l2_norms[idx + 1]
    assert alignments[-1] < mkw_align  # Strictly bounded above by permanent-alpha Markowitz

    # Verify loading-matrix representation produces identical Aim Portfolio
    loadings = np.column_stack([common_alpha for _ in specs])
    aim_from_loadings = compute_aim_portfolio(
        np.ones(len(specs)),
        specs,
        sigma,
        sol,
        risk_aversion=gamma,
        discount_rho=rho,
        factor_loadings=loadings,
    )
    assert np.allclose(aim_from_loadings, aim_total, atol=1e-13)


def test_aim_portfolio_matches_gp_theorem2_forward_markowitz_sum():
    """Verify exact equivalence: w_aim = sum_{tau=0}^inf rho^tau (I-R)^tau [I - rho(I-R)] E_t[w_{t+tau}^{Mkw}]."""
    sigma, lam = _make_spd_pair(n=6, seed=23)
    gamma = 10.0
    rho = 0.995
    sol = solve_gp_riccati(sigma, lam, risk_aversion=gamma, discount_rho=rho)

    specs = (
        AlphaPredictorSpec("fast", half_life_periods=0.5),
        AlphaPredictorSpec("med", half_life_periods=4.0),
        AlphaPredictorSpec("slow", half_life_periods=20.0),
    )
    rng = np.random.default_rng(29)
    factor_alphas = rng.normal(0.0, 0.0025, size=(6, 3))

    w_aim = compute_aim_portfolio(
        factor_alphas, specs, sigma, sol, risk_aversion=gamma, discount_rho=rho
    )

    eye_n = np.eye(6)
    ret_mat = sol.retention_rate  # I - R
    base_weight = eye_n - rho * ret_mat
    q_inv = np.linalg.inv(gamma * sigma)
    phis = np.array([s.effective_decay_speed for s in specs])

    w_series = np.zeros(6, dtype=np.float64)
    pow_ret = eye_n.copy()
    rho_pow = 1.0
    for tau in range(400):
        expected_mu_tau = factor_alphas @ ((1.0 - phis) ** tau)
        expected_mkw_tau = q_inv @ expected_mu_tau
        w_series += rho_pow * (pow_ret @ (base_weight @ expected_mkw_tau))
        pow_ret = pow_ret @ ret_mat
        rho_pow *= rho

    assert np.allclose(w_aim, w_series, rtol=1e-9, atol=1e-11)


# ------------------------------------------------------------------------------------------------ 3. Projection & L1 no-trade band
def test_project_pilot_constraints_exact_satisfaction():
    rng = np.random.default_rng(77)
    cases = [
        rng.normal(0.15, 0.25, size=20),  # shifted all-heavy
        rng.normal(-0.30, 0.40, size=51),  # odd N, saturated gross
        np.full(12, 0.20),  # all identical
        np.array([0.8, 0.4, -0.01, -0.02, -0.03]),  # strongly asymmetric
        np.linspace(-0.5, 0.5, 60),  # active gross cap 2.0 with max_coin 0.05
    ]

    for vec in cases:
        w_dn = project_pilot_constraints(vec, max_coin=0.05, max_gross=2.0, dollar_neutral=True)
        assert float(np.max(np.abs(w_dn))) <= 0.05 + 1e-12
        assert float(np.sum(np.abs(w_dn))) <= 2.0 + 1e-11
        assert abs(float(np.sum(w_dn))) <= 1e-10

        w_free = project_pilot_constraints(vec, max_coin=0.05, max_gross=2.0, dollar_neutral=False)
        assert float(np.max(np.abs(w_free))) <= 0.05 + 1e-12
        assert float(np.sum(np.abs(w_free))) <= 2.0 + 1e-11


def test_l1_no_trade_band_zero_trade_certificate_and_drift_trimming():
    sigma, lam = _make_spd_pair(n=10, seed=55)
    specs = default_apex_horizon_specs(365.0)
    cfg = DynamicControlConfig(
        risk_aversion=10.0,
        discount_rho=0.999,
        taker_fee_bp=4.5,
        half_spread_bp=2.0,
        l1_cost_multiplier=1.0,
        max_coin=0.05,
        max_gross=2.0,
        dollar_neutral=True,
    )
    sol = solve_gp_riccati(sigma, lam, cfg.risk_aversion, cfg.discount_rho)

    # Start at a feasible dollar-neutral portfolio
    w_prev = np.array([0.04, 0.03, 0.02, 0.01, 0.0, 0.0, -0.01, -0.02, -0.03, -0.04])
    # Tiny alpha signal whose marginal utility gain is strictly inside the L1 fee band
    tiny_alphas = np.zeros((10, 4))
    tiny_alphas[:, 3] = sol.a_matrix @ w_prev * 0.0  # force small aim deviation
    # Construct alpha that sets w_aim == w_prev + tiny perturbation
    pert = np.array([1e-4, -1e-4, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0])
    m_macro = cfg.risk_aversion * sigma + cfg.discount_rho * specs[3].effective_decay_speed * sol.value_curvature
    tiny_alphas[:, 3] = m_macro @ (w_prev + pert)

    dec_hold = step_dynamic_rebalance(w_prev, tiny_alphas, specs, sigma, lam, cfg, riccati=sol)
    assert dec_hold.zero_trade_certificate is True
    assert dec_hold.turnover == 0.0
    assert dec_hold.total_execution_cost == 0.0
    assert dec_hold.no_trade_band_active_count == 10
    assert dec_hold.constraints_satisfied is True

    # Higher fee / min_trade_bp strictly lowers turnover on a meaningful alpha shock
    rng = np.random.default_rng(88)
    shock_alphas = rng.normal(0.0, 0.0020, size=(10, 4))
    shock_alphas -= np.mean(shock_alphas, axis=0, keepdims=True)
    cfg_zero_fee = DynamicControlConfig(
        risk_aversion=10.0, taker_fee_bp=0.0, half_spread_bp=0.0, l1_cost_multiplier=0.0
    )
    cfg_high_band = DynamicControlConfig(
        risk_aversion=10.0, taker_fee_bp=9.0, half_spread_bp=4.0, l1_cost_multiplier=1.5, min_trade_bp=40.0
    )
    dec_free = step_dynamic_rebalance(w_prev, shock_alphas, specs, sigma, lam, cfg_zero_fee, riccati=sol)
    dec_band = step_dynamic_rebalance(w_prev, shock_alphas, specs, sigma, lam, cfg_high_band, riccati=sol)
    assert dec_band.turnover < dec_free.turnover
    assert dec_band.constraints_satisfied is True

    # Drifted infeasible prev_weights exceeding max_coin=0.05 must ALWAYS be trimmed back inside limits
    w_breached = np.array([0.075, 0.062, 0.04, 0.02, 0.01, -0.02, -0.03, -0.04, -0.055, -0.062])
    dec_trim = step_dynamic_rebalance(
        w_breached, np.zeros((10, 4)), specs, sigma, lam, cfg, riccati=sol
    )
    assert dec_trim.constraints_satisfied is True
    assert dec_trim.max_abs_weight <= 0.05 + 1e-10
    assert dec_trim.gross_exposure <= 2.0 + 1e-9
    assert abs(dec_trim.net_exposure) <= 1e-10


# ------------------------------------------------------------------------------------------------ 4. Head-to-head causal backtest
def test_gp_beats_naive_markowitz_in_turnover_cost_and_net_sharpe():
    mkt = generate_multi_horizon_market(
        n_periods=420,
        n_assets=20,
        seed=42,
        periods_per_year=365.0,
        horizon_alpha_bps=(26.0, 15.0, 11.0, 8.0),
        impact_diag_scale=0.06,
    )
    cfg = DynamicControlConfig(
        risk_aversion=10.0,
        discount_rho=0.999,
        taker_fee_bp=4.5,
        maker_fee_bp=1.5,
        maker_fraction=0.0,
        half_spread_bp=2.0,
        l1_cost_multiplier=1.0,
        max_coin=0.05,
        max_gross=2.0,
        dollar_neutral=True,
        periods_per_year=365.0,
    )

    comp = simulate_gp_vs_naive_causal(
        mkt["asset_returns"],
        mkt["factor_alphas_panel"],
        mkt["predictor_specs"],
        cov_matrix=mkt["cov_matrix"],
        impact_matrix=mkt["impact_matrix"],
        config=cfg,
        asset_names=mkt["asset_names"],
    )

    assert comp.all_constraints_verified is True
    assert comp.riccati_residual < 1e-9
    assert 0.0 < comp.mean_trade_rate < 1.0

    # Hard pilot constraints verified on EVERY SINGLE BAR for both strategies
    gp_w = np.asarray(comp.gp_weights_history, dtype=np.float64)
    nv_w = np.asarray(comp.naive_weights_history, dtype=np.float64)
    for w_hist in (gp_w, nv_w):
        assert np.all(np.max(np.abs(w_hist), axis=1) <= 0.05 + 1e-10)
        assert np.all(np.sum(np.abs(w_hist), axis=1) <= 2.0 + 1e-9)
        assert np.all(np.abs(np.sum(w_hist, axis=1)) <= 1e-10)

    # Core economic theorem: GP strictly beats Naive Full-Rebalance Markowitz under HL friction
    assert comp.gp_metrics.annualized_turnover < comp.naive_metrics.annualized_turnover
    assert comp.turnover_reduction_ratio > 0.30
    assert comp.gp_metrics.cost_drag_bps_per_year < comp.naive_metrics.cost_drag_bps_per_year
    assert comp.cost_savings_bps_per_year > 0.0
    assert comp.gp_metrics.net_sharpe > comp.naive_metrics.net_sharpe
    assert comp.net_sharpe_uplift > 0.0


def test_rolling_causal_covariance_and_funding_sign_convention():
    mkt = generate_multi_horizon_market(n_periods=120, n_assets=12, seed=99)
    cfg = DynamicControlConfig(risk_aversion=10.0, max_coin=0.05, max_gross=2.0, dollar_neutral=True)

    # Rolling causal Ledoit-Wolf covariance (cov_matrix=None)
    comp_roll = simulate_gp_vs_naive_causal(
        mkt["asset_returns"],
        mkt["factor_alphas_panel"],
        mkt["predictor_specs"],
        cov_matrix=None,
        impact_matrix=mkt["impact_matrix"],
        config=cfg,
        cov_window=40,
    )
    assert comp_roll.all_constraints_verified is True
    assert comp_roll.riccati_residual < 1e-9
    assert comp_roll.gp_metrics.annualized_turnover < comp_roll.naive_metrics.annualized_turnover

    # Funding sign check (GROUND_TRUTH.md §1.1): long pays positive funding, short receives
    T, N = 20, 4
    rets = np.zeros((T, N))
    alphas = np.zeros((T, N, 1))
    alphas[:, 0, 0] = 0.01  # Long asset 0
    alphas[:, 1, 0] = -0.01  # Short asset 1
    specs = (AlphaPredictorSpec("carry", half_life_periods=10.0),)
    fund = np.zeros((T, N))
    fund[:, 0] = 0.0010  # Positive funding on long -> pays
    fund[:, 1] = -0.0010  # Negative funding on short -> pays

    comp_f = simulate_gp_vs_naive_causal(
        rets,
        alphas,
        specs,
        cov_matrix=np.eye(N) * 0.001,
        impact_matrix=np.eye(N) * 0.01,
        config=DynamicControlConfig(taker_fee_bp=0.0, half_spread_bp=0.0, l1_cost_multiplier=0.0),
        funding_rates=fund,
    )
    # After t=0 establishes long asset 0 and short asset 1, gross returns on t>=1 must be negative
    assert all(r < 0.0 for r in comp_f.gp_gross_returns[1:])


# ------------------------------------------------------------------------------------------------ 5. Mandatory GROUND_TRUTH §0.6 lookahead shuffling invariance
@pytest.mark.parametrize("use_rolling_cov", [False, True])
def test_ground_truth_0_6_bit_for_bit_lookahead_invariance(use_rolling_cov: bool):
    """Mandatory GROUND_TRUTH.md §0.6 test: altering/shuffling future data changes NOTHING before cutoff."""
    mkt = generate_multi_horizon_market(n_periods=110, n_assets=10, seed=314)
    cfg = DynamicControlConfig(risk_aversion=10.0, max_coin=0.05, max_gross=2.0, dollar_neutral=True)
    cov_arg = None if use_rolling_cov else mkt["cov_matrix"]

    base = simulate_gp_vs_naive_causal(
        mkt["asset_returns"],
        mkt["factor_alphas_panel"],
        mkt["predictor_specs"],
        cov_matrix=cov_arg,
        impact_matrix=mkt["impact_matrix"],
        config=cfg,
        cov_window=30,
    )

    cutoff = 55
    rng = np.random.default_rng(2026)
    corrupted_rets = mkt["asset_returns"].copy()
    corrupted_alphas = mkt["factor_alphas_panel"].copy()

    # Wildly shuffle and distort strictly future bars (indices > cutoff)
    fut_perm = rng.permutation(corrupted_rets.shape[0] - (cutoff + 1))
    corrupted_rets[cutoff + 1 :] = corrupted_rets[cutoff + 1 :][fut_perm] * -3.7 + 0.05
    corrupted_alphas[cutoff + 1 :] = corrupted_alphas[cutoff + 1 :][fut_perm] * -4.2 - 0.01

    mutated = simulate_gp_vs_naive_causal(
        corrupted_rets,
        corrupted_alphas,
        mkt["predictor_specs"],
        cov_matrix=cov_arg,
        impact_matrix=mkt["impact_matrix"],
        config=cfg,
        cov_window=30,
    )

    # Bit-for-bit equality on every bar <= cutoff (zero float drift)
    assert base.gp_weights_history[: cutoff + 1] == mutated.gp_weights_history[: cutoff + 1]
    assert base.naive_weights_history[: cutoff + 1] == mutated.naive_weights_history[: cutoff + 1]
    assert base.gp_net_returns[: cutoff + 1] == mutated.gp_net_returns[: cutoff + 1]
    assert base.naive_net_returns[: cutoff + 1] == mutated.naive_net_returns[: cutoff + 1]
    assert base.gp_turnovers[: cutoff + 1] == mutated.gp_turnovers[: cutoff + 1]
    assert base.naive_turnovers[: cutoff + 1] == mutated.naive_turnovers[: cutoff + 1]

    # Sanity: future bars actually diverged so the corruption was non-trivial
    assert base.gp_weights_history[cutoff + 1 :] != mutated.gp_weights_history[cutoff + 1 :]


def test_shuffled_labels_null_control_destroys_edge():
    """Shuffling return bars across time destroys predictability; no spurious high Sharpe appears."""
    mkt = generate_multi_horizon_market(n_periods=350, n_assets=16, seed=123)
    cfg = DynamicControlConfig(risk_aversion=10.0, taker_fee_bp=4.5, half_spread_bp=2.0)

    real_comp = simulate_gp_vs_naive_causal(
        mkt["asset_returns"],
        mkt["factor_alphas_panel"],
        mkt["predictor_specs"],
        cov_matrix=mkt["cov_matrix"],
        impact_matrix=mkt["impact_matrix"],
        config=cfg,
    )

    rng = np.random.default_rng(999)
    null_sharpes = []
    for _ in range(5):
        perm = rng.permutation(mkt["asset_returns"].shape[0])
        shuf_comp = simulate_gp_vs_naive_causal(
            mkt["asset_returns"][perm],
            mkt["factor_alphas_panel"],
            mkt["predictor_specs"],
            cov_matrix=mkt["cov_matrix"],
            impact_matrix=mkt["impact_matrix"],
            config=cfg,
        )
        null_sharpes.append(shuf_comp.gp_metrics.net_sharpe)

    assert float(np.mean(null_sharpes)) < 0.5
    assert real_comp.gp_metrics.net_sharpe > float(np.mean(null_sharpes)) + 1.0


# ------------------------------------------------------------------------------------------------ 6. Determinism, JSON safety, and AST purity audit
def test_strict_json_allow_nan_false_and_determinism():
    mkt = generate_multi_horizon_market(n_periods=60, n_assets=8, seed=17)
    cfg = DynamicControlConfig(risk_aversion=10.0, min_trade_bp=5.0)
    sol = solve_gp_riccati(mkt["cov_matrix"], mkt["impact_matrix"], cfg.risk_aversion, cfg.discount_rho)
    dec = step_dynamic_rebalance(
        np.zeros(8),
        mkt["factor_alphas_panel"][0],
        mkt["predictor_specs"],
        mkt["cov_matrix"],
        mkt["impact_matrix"],
        cfg,
        riccati=sol,
    )
    comp1 = simulate_gp_vs_naive_causal(
        mkt["asset_returns"],
        mkt["factor_alphas_panel"],
        mkt["predictor_specs"],
        cov_matrix=mkt["cov_matrix"],
        impact_matrix=mkt["impact_matrix"],
        config=cfg,
        asset_names=mkt["asset_names"],
    )
    comp2 = simulate_gp_vs_naive_causal(
        mkt["asset_returns"],
        mkt["factor_alphas_panel"],
        mkt["predictor_specs"],
        cov_matrix=mkt["cov_matrix"],
        impact_matrix=mkt["impact_matrix"],
        config=cfg,
        asset_names=mkt["asset_names"],
    )

    for obj in (mkt["predictor_specs"][0], cfg, sol, dec, comp1.gp_metrics, comp1):
        payload = json.dumps(obj.to_dict(), allow_nan=False, sort_keys=True)
        parsed = json.loads(payload)
        assert isinstance(parsed, dict)

    assert json.dumps(comp1.to_dict(), allow_nan=False, sort_keys=True) == json.dumps(
        comp2.to_dict(), allow_nan=False, sort_keys=True
    )

    # Half-life <-> decay_speed roundtrip sanity
    for h in (0.1, 1.0, 7.0, 30.0, 168.0):
        phi = decay_speed_from_half_life(h)
        assert math.isclose(half_life_from_decay_speed(phi), h, rel_tol=1e-12)


def test_ast_zero_network_signing_io_purity_audit():
    """Verify apex/fund/dynamic_rebalance_qp.py contains ZERO network, signing, or disk/OS I/O."""
    src_path = Path(gp_mod.__file__).resolve()
    tree = ast.parse(src_path.read_text(encoding="utf-8"), filename=str(src_path))

    allowed_roots = {"__future__", "dataclasses", "math", "typing", "numpy", "scipy"}
    forbidden_modules = {
        "os",
        "sys",
        "pathlib",
        "io",
        "socket",
        "http",
        "urllib",
        "requests",
        "httpx",
        "aiohttp",
        "websockets",
        "subprocess",
        "shutil",
        "tempfile",
        "pickle",
        "sqlite3",
        "ssl",
        "ccxt",
        "eth_account",
        "web3",
        "hmac",
        "hashlib",
        "dotenv",
        "datetime",
        "time",
    }
    forbidden_calls = {"open", "eval", "exec", "compile", "__import__", "input", "breakpoint"}

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                assert root not in forbidden_modules, f"Forbidden import: {alias.name}"
                assert root in allowed_roots, f"Unexpected non-whitelisted import: {alias.name}"
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            root = mod.split(".")[0]
            assert root not in forbidden_modules, f"Forbidden from-import: {mod}"
            assert root in allowed_roots, f"Unexpected non-whitelisted from-import: {mod}"
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                assert node.func.id not in forbidden_calls, f"Forbidden call: {node.func.id}"
            elif isinstance(node.func, ast.Attribute):
                assert node.func.attr not in {
                    "read_text",
                    "write_text",
                    "read_bytes",
                    "write_bytes",
                    "urlopen",
                    "create_order",
                    "sign_message",
                    "send_raw_transaction",
                }, f"Forbidden I/O or signing method call: {node.func.attr}"
