"""Offline deterministic unit & property tests for `apex.strategies.stat_arb_pca`.

Covers:
  1. MANDATORY GROUND_TRUTH.md §0.6 Lookahead Shuffling Test (bit-for-bit equality <= t0).
  2. Causal PCA eigenportfolio SVD recovery, orthogonality, EVR & out-of-sample projection.
  3. Closed-form OU AR(1) parameter recovery on synthetic mean-reverting process vs
     rejection on pure random walk, explosive walk, and out-of-bounds half-life.
  4. Engle-Granger cointegration detection vs independent random walks + CUSUM break filter.
  5. Strict dollar neutrality (|sum(w)| < 1e-9), lagged factor neutrality, gross cap,
     and per-coin weight cap across all active bars.
  6. Fee & spread monotonicity, funding PnL sign convention (long pays positive),
     and turnover throttling (min_trade_delta + prev_weights).
  7. Zero-NaN handling on newly listed, delisted, all-NaN, and constant-price coins,
     plus strict RFC-8259 JSON-safe summary output (`allow_nan=False`).
"""
from __future__ import annotations

import json
import math

import numpy as np
import pandas as pd
import pytest

from apex.strategies.stat_arb_pca import (
    StatArbPCAConfig,
    engle_granger_screen,
    estimate_ou_params,
    fit_causal_pca_residuals,
    generate_stat_arb_weights,
    simulate_stat_arb,
)


def _make_synthetic_factor_ou_prices(
    n_bars: int = 360,
    n_assets: int = 12,
    n_factors: int = 3,
    half_life_h: float = 10.0,
    factor_vol: float = 0.012,
    ou_eq_vol: float = 0.035,
    seed: int = 42,
) -> pd.DataFrame:
    """Generate deterministic multi-factor + stationary OU idiosyncratic log-price panel."""
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2026-01-01", periods=n_bars, freq="1h")
    cols = [f"COIN{i:02d}" for i in range(n_assets)]

    # Common random-walk factor returns (market, L1/DeFi, high-beta alt factor).
    f_ret = rng.normal(0.0, factor_vol, size=(n_bars, n_factors))
    loadings = rng.uniform(-1.0, 1.0, size=(n_assets, n_factors))
    loadings[:, 0] = rng.uniform(0.6, 1.4, size=n_assets)  # common market beta
    f_cum = np.cumsum(f_ret, axis=0)

    # Stationary idiosyncratic OU spreads per coin.
    kappa = math.log(2.0) / half_life_h
    b = math.exp(-kappa * 1.0)
    sigma_eta = ou_eq_vol * math.sqrt(1.0 - b * b)
    ou = np.zeros((n_bars, n_assets), dtype=float)
    for t in range(1, n_bars):
        ou[t] = b * ou[t - 1] + rng.normal(0.0, sigma_eta, size=n_assets)

    log_p = math.log(100.0) + f_cum @ loadings.T + ou
    prices = np.exp(log_p)
    return pd.DataFrame(prices, index=idx, columns=cols, dtype=float)


# ---------------------------------------------------------------------------
# 1. MANDATORY GROUND_TRUTH.md §0.6 Lookahead Shuffling Test
# ---------------------------------------------------------------------------


def test_lookahead_shuffling_bit_for_bit_identical() -> None:
    """Scrambling ALL future returns strictly after t0 must leave weights <= t0 bit-for-bit equal."""
    prices = _make_synthetic_factor_ou_prices(n_bars=320, n_assets=12, half_life_h=10.0, seed=101)
    returns = prices.pct_change(fill_method=None)
    t0 = 240
    lookback = 120

    w_orig = generate_stat_arb_weights(
        returns,
        lookback=lookback,
        n_factors=3,
        entry_s=1.5,
        exit_s=0.35,
        max_half_life_h=72.0,
        gross_cap=2.0,
        max_coin_weight=0.05,
        min_trade_delta=0.005,
    )
    # Sanity check: the strategy actually took non-zero positions on or before t0.
    assert float(w_orig.iloc[: t0 + 1].abs().sum().sum()) > 0.0

    # Perturbation A: randomly scramble all future bars & coins strictly after t0.
    rng = np.random.default_rng(999)
    ret_scrambled = returns.copy()
    future_vals = ret_scrambled.iloc[t0 + 1 :].to_numpy(copy=True)
    flat = future_vals.ravel()
    rng.shuffle(flat)
    ret_scrambled.iloc[t0 + 1 :] = flat.reshape(future_vals.shape)

    w_scrambled = generate_stat_arb_weights(
        ret_scrambled,
        lookback=lookback,
        n_factors=3,
        entry_s=1.5,
        exit_s=0.35,
        max_half_life_h=72.0,
        gross_cap=2.0,
        max_coin_weight=0.05,
        min_trade_delta=0.005,
    )
    np.testing.assert_array_equal(
        w_orig.iloc[: t0 + 1].to_numpy(),
        w_scrambled.iloc[: t0 + 1].to_numpy(),
    )

    # Perturbation B: adversarial extreme crash, sign flip, and NaN injection strictly after t0.
    ret_extreme = returns.copy()
    ret_extreme.iloc[t0 + 1 :] = -0.75 * ret_extreme.iloc[t0 + 1 :] - 0.15
    ret_extreme.iloc[t0 + 5 :, :3] = np.nan

    w_extreme = generate_stat_arb_weights(
        ret_extreme,
        lookback=lookback,
        n_factors=3,
        entry_s=1.5,
        exit_s=0.35,
        max_half_life_h=72.0,
        gross_cap=2.0,
        max_coin_weight=0.05,
        min_trade_delta=0.005,
    )
    np.testing.assert_array_equal(
        w_orig.iloc[: t0 + 1].to_numpy(),
        w_extreme.iloc[: t0 + 1].to_numpy(),
    )

    # Perturbation C: full backtest equity curve & held weights through t0 match bit-for-bit.
    prices_scrambled = prices.copy()
    fut_p = prices_scrambled.iloc[t0 + 1 :].to_numpy(copy=True)
    rng.shuffle(fut_p)
    prices_scrambled.iloc[t0 + 1 :] = fut_p * 3.0
    cfg = StatArbPCAConfig(lookback=lookback, n_factors=3, min_trade_delta=0.005)
    bt_orig = simulate_stat_arb(prices, config=cfg)
    bt_scram = simulate_stat_arb(prices_scrambled, config=cfg)
    np.testing.assert_array_equal(
        bt_orig.weights.iloc[: t0 + 1].to_numpy(),
        bt_scram.weights.iloc[: t0 + 1].to_numpy(),
    )
    np.testing.assert_array_equal(
        bt_orig.equity_curve.iloc[: t0 + 1].to_numpy(),
        bt_scram.equity_curve.iloc[: t0 + 1].to_numpy(),
    )


# ---------------------------------------------------------------------------
# 2. Causal PCA Eigenportfolio SVD Properties
# ---------------------------------------------------------------------------


def test_fit_causal_pca_residuals_rank_recovery_and_orthogonality() -> None:
    """SVD recovers exact rank-3 noiseless factor subspace and produces orthogonal residuals."""
    rng = np.random.default_rng(7)
    w_len, n_assets, k = 120, 10, 3
    factors = rng.normal(0.0, 0.02, size=(w_len, k))
    betas = rng.normal(0.0, 1.0, size=(n_assets, k))
    exact_ret = factors @ betas.T
    cols = [f"A{i}" for i in range(n_assets)]
    df_exact = pd.DataFrame(exact_ret, columns=cols)

    pca_exact = fit_causal_pca_residuals(df_exact, n_factors=k)
    assert pca_exact.n_factors == k
    assert pca_exact.explained_variance_ratio.shape == (k,)
    assert abs(float(np.sum(pca_exact.explained_variance_ratio)) - 1.0) < 1e-12
    assert float(np.max(np.abs(pca_exact.residuals.to_numpy()))) < 1e-12

    # Add idiosyncratic noise and verify orthogonality + determinism + ndarray support.
    noisy_ret = exact_ret + rng.normal(0.0, 0.005, size=(w_len, n_assets))
    df_noisy = pd.DataFrame(noisy_ret, columns=cols)
    pca1 = fit_causal_pca_residuals(df_noisy, n_factors=k)
    pca2 = fit_causal_pca_residuals(df_noisy, n_factors=k)
    np.testing.assert_array_equal(
        pca1.factor_loadings.to_numpy(), pca2.factor_loadings.to_numpy()
    )
    np.testing.assert_array_equal(pca1.residuals.to_numpy(), pca2.residuals.to_numpy())

    # Factors are orthogonal to residuals, residuals are zero-mean per column.
    f_mat = pca1.factor_returns.to_numpy()
    eps_mat = pca1.residuals.to_numpy()
    assert float(np.max(np.abs(f_mat.T @ eps_mat))) < 1e-11
    assert float(np.max(np.abs(np.mean(eps_mat, axis=0)))) < 1e-12
    assert np.all(np.diff(pca1.explained_variance_ratio) <= 1e-12)
    assert 0.5 < float(np.sum(pca1.explained_variance_ratio)) < 1.0

    # OOS projection on a pure factor move produces ~0 residual on exact rank-3 model.
    new_f = np.array([0.03, -0.02, 0.01])
    new_r = pd.Series(new_f @ betas.T, index=cols)
    oos_eps = pca_exact.project_oos(new_r)
    assert float(np.max(np.abs(oos_eps.to_numpy()))) < 1e-12

    # Raw numpy ndarray input works identically.
    pca_np = fit_causal_pca_residuals(noisy_ret, n_factors=k)
    assert isinstance(pca_np.residuals, np.ndarray)
    np.testing.assert_allclose(pca_np.residuals, eps_mat, atol=1e-14)


# ---------------------------------------------------------------------------
# 3. Ornstein-Uhlenbeck Recovery vs Pure Random Walk Rejection
# ---------------------------------------------------------------------------


def test_ou_recovery_on_synthetic_process_vs_random_walk_rejection() -> None:
    """Closed-form OLS AR(1) accurately recovers true OU parameters and rejects random walks."""
    rng = np.random.default_rng(2026)
    dt_h = 1.0
    true_hl = 12.0
    true_kappa = math.log(2.0) / true_hl
    true_mu = 0.05
    true_sigma_eq = 0.025
    b_true = math.exp(-true_kappa * dt_h)
    sigma_eta = true_sigma_eq * math.sqrt(1.0 - b_true * b_true)

    n = 3000
    x = np.empty(n, dtype=float)
    x[0] = true_mu
    for t in range(1, n):
        x[t] = true_mu * (1.0 - b_true) + b_true * x[t - 1] + rng.normal(0.0, sigma_eta)

    ou = estimate_ou_params(x, dt_hours=dt_h)
    assert ou.is_mean_reverting is True
    assert 0.0 < ou.b < 1.0
    assert abs(ou.kappa - true_kappa) / true_kappa < 0.15
    assert abs(ou.half_life_h - true_hl) / true_hl < 0.15
    assert abs(ou.mu - true_mu) < 0.008
    assert abs(ou.sigma_eq - true_sigma_eq) / true_sigma_eq < 0.10
    expected_s = (x[-1] - ou.mu) / ou.sigma_eq
    assert abs(ou.s_score - expected_s) < 1e-12

    # Bar-spacing dt_hours=4.0 scales half-life by 4x and kappa by 1/4x identically.
    ou_4h = estimate_ou_params(x, dt_hours=4.0, max_half_life_h=200.0)
    assert ou_4h.is_mean_reverting is True
    assert abs(ou_4h.half_life_h - 4.0 * ou.half_life_h) < 1e-10
    assert abs(ou_4h.kappa - ou.kappa / 4.0) < 1e-10

    # Pure random walk: half-life explodes beyond max_half_life_h -> rejected!
    rw = np.cumsum(rng.normal(0.0, 0.01, size=2500))
    ou_rw = estimate_ou_params(rw, dt_hours=1.0, max_half_life_h=72.0)
    assert ou_rw.is_mean_reverting is False

    # Explosive process (b = 1.02 > 1) -> rejected!
    exp_s = np.empty(120, dtype=float)
    exp_s[0] = 0.01
    for t in range(1, 120):
        exp_s[t] = 1.02 * exp_s[t - 1] + rng.normal(0.0, 1e-4)
    assert estimate_ou_params(exp_s, dt_hours=1.0).is_mean_reverting is False

    # Oscillating process (b < 0) -> rejected!
    osc = np.empty(200, dtype=float)
    osc[0] = 0.0
    for t in range(1, 200):
        osc[t] = -0.4 * osc[t - 1] + rng.normal(0.0, 0.01)
    assert estimate_ou_params(osc, dt_hours=1.0).is_mean_reverting is False


# ---------------------------------------------------------------------------
# 4. Engle-Granger Cointegration Screen & CUSUM Structural Break Filter
# ---------------------------------------------------------------------------


def test_engle_granger_cointegration_detection_rejection_and_cusum_break() -> None:
    """Detects true cointegrated pair, rejects independent random walks, flags CUSUM break."""
    rng = np.random.default_rng(314)
    n = 300
    idx = pd.date_range("2026-01-01", periods=n, freq="1h")

    log_base = math.log(100.0) + np.cumsum(rng.normal(0.0, 0.015, size=n))
    # True stationary OU spread (half-life ~ 4h).
    spread = np.zeros(n, dtype=float)
    for t in range(1, n):
        spread[t] = 0.84 * spread[t - 1] + rng.normal(0.0, 0.012)
    log_coint = 0.25 + 1.35 * log_base + spread

    # Independent non-cointegrated random walk.
    log_indep = math.log(50.0) + np.cumsum(rng.normal(0.0, 0.018, size=n))

    # Pair with a severe mid-sample structural break (regime shift +0.35 in log-spread).
    broken_spread = spread.copy()
    broken_spread[n // 2 :] += 0.35
    log_broken = 0.25 + 1.35 * log_base + broken_spread

    prices = pd.DataFrame(
        {
            "BASE": np.exp(log_base),
            "COINT": np.exp(log_coint),
            "INDEP": np.exp(log_indep),
            "BROKEN": np.exp(log_broken),
        },
        index=idx,
    )

    screen = engle_granger_screen(prices, min_obs=60, adf_t_threshold=-2.86)
    assert len(screen) == 6  # C(4, 2)

    def _pair_row(a: str, b: str) -> pd.Series:
        m = ((screen["asset_a"] == a) & (screen["asset_b"] == b)) | (
            (screen["asset_a"] == b) & (screen["asset_b"] == a)
        )
        return screen.loc[m].iloc[0]

    # True cointegrated pair passes both DF t-test and CUSUM stability.
    r_coint = _pair_row("BASE", "COINT")
    assert bool(r_coint["is_cointegrated"]) is True
    assert bool(r_coint["cusum_stable"]) is True
    assert float(r_coint["adf_t"]) < -2.86
    # Since BASE is asset_a and COINT is asset_b, hedge_ratio ~ 1 / 1.35.
    assert abs(float(r_coint["hedge_ratio"]) - (1.0 / 1.35)) < 0.08

    # Independent random walks fail cointegration.
    r_indep = _pair_row("BASE", "INDEP")
    assert bool(r_indep["is_cointegrated"]) is False
    assert float(r_indep["adf_t"]) > -2.86

    # Structural break pair is caught and rejected by CUSUM / DF filter.
    r_broken = _pair_row("BASE", "BROKEN")
    assert bool(r_broken["cusum_stable"]) is False
    assert bool(r_broken["is_cointegrated"]) is False


# ---------------------------------------------------------------------------
# 5. Strict Dollar Neutrality, Factor Neutrality, Gross Cap & Per-Coin Cap
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "gross_cap,max_coin_weight,min_trade_delta",
    [
        (2.0, 0.05, 0.0),
        (2.0, 0.05, 0.005),
        (0.6, 0.04, 0.005),
        (1.0, 0.05, 0.02),
    ],
)
def test_strict_dollar_neutrality_gross_cap_and_per_coin_cap(
    gross_cap: float, max_coin_weight: float, min_trade_delta: float
) -> None:
    """Every bar must satisfy |sum(w)| < 1e-9, sum(|w|) <= gross_cap, max(|w|) <= max_coin_weight."""
    prices = _make_synthetic_factor_ou_prices(n_bars=260, n_assets=16, half_life_h=9.0, seed=55)
    returns = prices.pct_change(fill_method=None)
    lookback = 100

    w = generate_stat_arb_weights(
        returns,
        lookback=lookback,
        n_factors=3,
        entry_s=1.4,
        exit_s=0.35,
        max_half_life_h=72.0,
        gross_cap=gross_cap,
        max_coin_weight=max_coin_weight,
        min_trade_delta=min_trade_delta,
    )
    w_arr = w.to_numpy()
    assert not np.any(np.isnan(w_arr))
    assert float(np.sum(np.abs(w_arr))) > 0.0

    net_per_bar = np.abs(np.sum(w_arr, axis=1))
    gross_per_bar = np.sum(np.abs(w_arr), axis=1)
    max_coin_per_bar = np.max(np.abs(w_arr), axis=1)

    assert float(np.max(net_per_bar)) < 1e-9
    assert float(np.max(gross_per_bar)) <= gross_cap + 1e-12
    assert float(np.max(max_coin_per_bar)) <= max_coin_weight + 1e-12

    # When min_trade_delta == 0.0, verify exact lagged PCA factor neutralization B_K^T w ~ 0.
    if min_trade_delta == 0.0:
        r_vals = returns.to_numpy()
        active_checked = 0
        for t in range(lookback, len(returns)):
            if gross_per_bar[t] <= 1e-9:
                continue
            pca_t = fit_causal_pca_residuals(r_vals[t - lookback : t], n_factors=3)
            factor_exp = pca_t.factor_loadings.T @ w_arr[t]
            assert float(np.max(np.abs(factor_exp))) < 1e-9
            active_checked += 1
        assert active_checked > 20


# ---------------------------------------------------------------------------
# 6. Fee & Spread Monotonicity, Funding Sign Convention & Turnover Throttling
# ---------------------------------------------------------------------------


def test_fee_spread_monotonicity_and_funding_sign() -> None:
    """Higher fee or spread strictly lowers net return; long pays positive funding."""
    prices = _make_synthetic_factor_ou_prices(n_bars=300, n_assets=12, half_life_h=10.0, seed=77)
    base_kw = dict(lookback=100, n_factors=3, min_trade_delta=0.005)

    res_zero = simulate_stat_arb(
        prices,
        config=StatArbPCAConfig(**base_kw, taker_fee_bp=0.0, maker_fee_bp=0.0, half_spread_bp=0.0),
    )
    res_maker = simulate_stat_arb(
        prices,
        config=StatArbPCAConfig(
            **base_kw, maker_ratio=1.0, maker_fee_bp=1.5, half_spread_bp=0.0
        ),
    )
    res_taker = simulate_stat_arb(
        prices,
        config=StatArbPCAConfig(**base_kw, taker_fee_bp=4.5, half_spread_bp=0.0),
    )
    res_taker_spread = simulate_stat_arb(
        prices,
        config=StatArbPCAConfig(**base_kw, taker_fee_bp=4.5, half_spread_bp=2.0),
    )
    res_double = simulate_stat_arb(
        prices,
        config=StatArbPCAConfig(**base_kw, taker_fee_bp=4.5, half_spread_bp=2.0, cost_mult=2.0),
    )

    assert res_zero.summary["total_turnover"] > 1.0
    # Gross returns are identical across all cost tiers.
    assert abs(res_zero.summary["total_return_gross"] - res_double.summary["total_return_gross"]) < 1e-12
    # Net returns strictly decrease as fees and half-spread increase.
    assert res_zero.summary["total_return_net"] > res_maker.summary["total_return_net"]
    assert res_maker.summary["total_return_net"] > res_taker.summary["total_return_net"]
    assert res_taker.summary["total_return_net"] > res_taker_spread.summary["total_return_net"]
    assert res_taker_spread.summary["total_return_net"] > res_double.summary["total_return_net"]

    # Verify Hyperliquid funding sign convention: positive funding on held longs reduces PnL.
    held = res_taker_spread.held_weights
    # Construct funding strictly aligned with sign of held positions (+0.001 where long, -0.001 where short).
    adverse_funding = np.sign(held) * 0.001
    favorable_funding = -adverse_funding
    res_adv = simulate_stat_arb(
        prices,
        funding_df=adverse_funding,
        config=StatArbPCAConfig(**base_kw),
    )
    res_fav = simulate_stat_arb(
        prices,
        funding_df=favorable_funding,
        config=StatArbPCAConfig(**base_kw),
    )
    assert res_adv.summary["total_funding_pnl"] < -0.01
    assert res_fav.summary["total_funding_pnl"] > 0.01
    assert res_fav.summary["total_return_net"] > res_taker_spread.summary["total_return_net"]
    assert res_taker_spread.summary["total_return_net"] > res_adv.summary["total_return_net"]


def test_turnover_throttling_and_prev_weights_behavior() -> None:
    """Higher min_trade_delta reduces turnover; prev_weights within band holds unchanged."""
    prices = _make_synthetic_factor_ou_prices(n_bars=280, n_assets=12, half_life_h=10.0, seed=88)
    returns = prices.pct_change(fill_method=None)

    def _total_turnover(delta: float) -> float:
        w = generate_stat_arb_weights(
            returns,
            lookback=100,
            n_factors=3,
            min_trade_delta=delta,
        )
        return float(w.diff().abs().fillna(w.abs()).sum().sum())

    to_0 = _total_turnover(0.0)
    to_005 = _total_turnover(0.005)
    to_020 = _total_turnover(0.020)
    to_150 = _total_turnover(0.150)

    assert to_0 > 0.0
    assert to_0 >= to_005 >= to_020 >= to_150
    assert to_0 > to_020
    assert to_150 == 0.0  # larger than max possible single-coin weight (0.05) -> never trades

    # Incremental single-bar check with prev_weights close to target.
    sub_ret = returns.iloc[:102]  # lookback=100 -> first active bar at index 100, second at 101
    w_no_prev = generate_stat_arb_weights(sub_ret, lookback=100, n_factors=3, min_trade_delta=0.0)
    target_100 = w_no_prev.iloc[100]
    if float(target_100.abs().sum()) > 0.0:
        w_with_prev = generate_stat_arb_weights(
            returns.iloc[:101],
            lookback=100,
            n_factors=3,
            prev_weights=target_100,
            min_trade_delta=0.01,
        )
        np.testing.assert_allclose(w_with_prev.iloc[100].to_numpy(), target_100.to_numpy(), atol=1e-12)


# ---------------------------------------------------------------------------
# 7. Zero-NaN Handling on Missing / Newly Listed / Delisted Coins & JSON-Safe Output
# ---------------------------------------------------------------------------


def test_missing_newly_listed_delisted_coins_and_json_safe_summary() -> None:
    """Missing, newly listed, delisted, and constant coins never emit NaNs; summary is JSON-safe."""
    prices = _make_synthetic_factor_ou_prices(n_bars=340, n_assets=12, half_life_h=10.0, seed=123)
    # Newly listed coin: NaN for first 140 bars.
    prices["NEW_LIST"] = prices["COIN00"].copy() * 1.1
    prices.loc[prices.index[:140], "NEW_LIST"] = np.nan
    # Delisted coin: disappears at bar 220.
    prices["DELISTED"] = prices["COIN01"].copy() * 0.9
    prices.loc[prices.index[220:], "DELISTED"] = np.nan
    # Completely missing coin.
    prices["ALL_NAN"] = np.nan
    # Zero-variance constant coin.
    prices["CONST"] = 1.0

    cfg = StatArbPCAConfig(lookback=100, n_factors=3, min_trade_delta=0.005)
    res = simulate_stat_arb(prices, config=cfg)

    # Zero NaNs in weights, held weights, equity curve, and returns frame.
    assert not res.weights.isna().any().any()
    assert not res.held_weights.isna().any().any()
    assert not res.equity_curve.isna().any()
    assert not res.returns.isna().any().any()

    # Ineligible/missing/constant coins strictly receive 0.0 weight.
    assert float(res.weights["ALL_NAN"].abs().max()) == 0.0
    assert float(res.weights["CONST"].abs().max()) == 0.0
    # Newly listed coin stays 0.0 until a full lagged lookback of finite returns exists.
    assert float(res.weights["NEW_LIST"].iloc[: 140 + 101].abs().max()) == 0.0
    # Delisted coin is strictly 0.0 at and after delisting bar 220.
    assert float(res.weights["DELISTED"].iloc[220:].abs().max()) == 0.0

    # Neutrality & caps still hold on every bar despite missing/delisted coins.
    w_arr = res.weights.to_numpy()
    assert float(np.max(np.abs(np.sum(w_arr, axis=1)))) < 1e-9
    assert float(np.max(np.sum(np.abs(w_arr), axis=1))) <= cfg.gross_cap + 1e-12
    assert float(np.max(np.abs(w_arr))) <= cfg.max_coin_weight + 1e-12

    # Strict RFC-8259 JSON serialization (allow_nan=False rejects NaN/Inf).
    serialized = json.dumps(res.summary, allow_nan=False)
    decoded = json.loads(serialized)
    for key in (
        "net_sharpe",
        "gross_sharpe",
        "sortino",
        "max_drawdown",
        "calmar",
        "psr",
        "dsr",
        "total_turnover",
        "walk_forward",
    ):
        assert key in decoded
    assert 0.0 <= decoded["psr"] <= 1.0
    assert 0.0 <= decoded["dsr"] <= 1.0
    assert decoded["dsr"] <= decoded["psr"] + 1e-12


# ---------------------------------------------------------------------------
# 8. End-to-End Synthetic Mean-Reverting Alpha & Cointegration Screen Integration
# ---------------------------------------------------------------------------


def test_end_to_end_synthetic_alpha_and_walk_forward_diagnostics() -> None:
    """Engine captures positive gross alpha on synthetic OU residuals with valid DSR & WF stats."""
    prices = _make_synthetic_factor_ou_prices(
        n_bars=480, n_assets=14, n_factors=3, half_life_h=8.0, ou_eq_vol=0.04, seed=2027
    )
    cfg = StatArbPCAConfig(
        lookback=120,
        n_factors=3,
        entry_s=1.5,
        exit_s=0.35,
        max_half_life_h=72.0,
        min_trade_delta=0.005,
        wf_folds=4,
        wf_embargo_bars=12,
    )
    res = simulate_stat_arb(prices, config=cfg)

    assert res.gross_sharpe > 0.5
    assert res.summary["total_return_gross"] > 0.0
    assert res.walk_forward["n_folds"] == 4
    assert len(res.walk_forward["fold_sharpes"]) == 4
    assert 0.0 <= res.max_drawdown <= 1.0

    # Exercise optional causal Engle-Granger cointegration screen inside simulate_stat_arb.
    cfg_coint = StatArbPCAConfig(
        lookback=120,
        n_factors=2,
        use_cointegration_screen=True,
        eg_min_obs=60,
        eg_rebalance_every=48,
        wf_folds=3,
    )
    res_coint = simulate_stat_arb(prices.iloc[:260, :8], config=cfg_coint)
    assert not res_coint.weights.isna().any().any()
    assert json.dumps(res_coint.summary, allow_nan=False)
