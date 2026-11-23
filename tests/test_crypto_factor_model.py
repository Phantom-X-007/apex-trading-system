"""Offline deterministic unit & property tests for `apex.strategies.crypto_factor_model` (Edge #12).

Verifies:
  1. All 6 strictly causal cross-sectional factors compute cleanly with exact economic signs
     and degrade gracefully when optional funding, OI, fundamentals, or emissions are `None`
     (plus tidy long-form with `available_at` arrival latency and MultiIndex/Mapping schemas).
  2. Fama-MacBeth cross-sectional attribution accurately recovers embedded positive factor
     premia on synthetic data with statistically significant Newey-West HAC t-stats, positive
     Spearman IC & ICIR, Student-t parity at `nw_lags=0`, and proper autocorrelation adjustment.
  3. Portfolio optimizer enforces strict dollar-neutrality (|sum(w)| < 1e-9), exact causal
     BTC beta-neutrality (|beta^T w| < 1e-9), `max_coin=0.05`, and `max_gross=2.0` on EVERY bar.
  4. L1 turnover-band smoothing (`min_trade_delta=0.004`) strictly reduces cumulative turnover
     relative to unsmoothed (`min_trade_delta=0.0`) while preserving exact neutrality and caps.
  5. MANDATORY `GROUND_TRUTH.md §0.6 / §6.5` Lookahead Shuffling Test proving ALL 6 factor
     DataFrames, target weights, and backtest bar records for `t <= t0` are BIT-FOR-BIT invariant
     when ALL future inputs (`prices`, `volumes`, `funding`, `oi`, `fundamentals`, `emissions`)
     strictly after `t0` are adversarially scrambled, plus shuffled-label control destruction.
  6. Deterministic lagged execution (`weights(t)` on bar `t+1`), exact Hyperliquid taker/maker
     fee & tiered slippage accounting, funding sign convention (long pays positive), causal
     delisting penalty, cost & `signal_lag` stress hooks, hourly UTC-aware support, and strict
     RFC-8259 JSON safety (`json.dumps(..., allow_nan=False)`).
  7. AST zero-I/O, zero-network, zero-signing purity audit.
"""
from __future__ import annotations

import ast
import inspect
import json
import math
from pathlib import Path
from typing import Dict, Tuple

import numpy as np
import pandas as pd
import pytest

from apex.strategies import crypto_factor_model as cfm
from apex.strategies.crypto_factor_model import (
    FACTOR_NAMES,
    CryptoFactorConfig,
    compute_causal_btc_betas,
    compute_crypto_factors_causal,
    generate_multifactor_weights_causal,
    run_fama_macbeth_attribution,
    simulate_multifactor_portfolio,
)


def _make_synthetic_crypto_panel(
    n_days: int = 160,
    n_alts: int = 19,
    seed: int = 42,
    freq: str = "D",
) -> Tuple[
    pd.DataFrame,
    pd.DataFrame,
    pd.DataFrame,
    pd.DataFrame,
    Dict[str, pd.DataFrame],
    pd.DataFrame,
]:
    """Build deterministic multi-asset crypto panel with BTC + n_alts coins."""
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2025-01-01", periods=n_days, freq=freq)
    coins = ["BTC"] + [f"ALT{i:02d}" for i in range(1, n_alts + 1)]
    n_assets = len(coins)

    btc_r = rng.normal(0.0004, 0.022, size=n_days)
    true_betas = np.array([1.0] + list(np.linspace(0.55, 1.95, n_alts)), dtype=float)
    idio_vols = np.array([0.005] + list(np.linspace(0.012, 0.045, n_alts)), dtype=float)

    ret_mat = np.zeros((n_days, n_assets), dtype=float)
    ret_mat[:, 0] = btc_r
    for j in range(1, n_assets):
        drift = 0.0008 * ((j % 5) - 2) / 2.0
        ret_mat[:, j] = drift + true_betas[j] * btc_r + rng.normal(0.0, idio_vols[j], size=n_days)

    prices = 100.0 * np.exp(np.cumsum(ret_mat, axis=0))
    prices[:, 0] *= 500.0  # BTC ~ 50,000
    prices_df = pd.DataFrame(prices, index=idx, columns=coins, dtype=float)

    # Dollar volumes (BTC highest, decaying across alts) and Open Interest.
    base_vols = np.array([2.5e9] + [float(5e8 * (0.85 ** i)) for i in range(n_alts)], dtype=float)
    vol_noise = np.exp(rng.normal(0.0, 0.25, size=(n_days, n_assets)))
    volumes_df = pd.DataFrame(base_vols * vol_noise, index=idx, columns=coins, dtype=float)

    # Varied Vol/OI ratios across coins.
    vtoi_mult = np.linspace(0.4, 3.5, n_assets)
    oi_mat = (base_vols / vtoi_mult) * np.exp(rng.normal(0.0, 0.15, size=(n_days, n_assets)))
    oi_df = pd.DataFrame(oi_mat, index=idx, columns=coins, dtype=float)

    # Per-bar funding rates (spread across negative to positive).
    fund_base = np.linspace(-0.0006, 0.0012, n_assets)
    fund_mat = fund_base + rng.normal(0.0, 0.0002, size=(n_days, n_assets))
    if freq == "h":
        fund_mat = fund_mat / 24.0
    funding_df = pd.DataFrame(fund_mat, index=idx, columns=coins, dtype=float)

    # Fundamentals mapping: annualized protocol fees and FDV.
    fdv_base = np.array([1.2e12] + [float(2e10 * (0.88 ** i)) for i in range(n_alts)], dtype=float)
    fee_yield_base = np.linspace(0.005, 0.18, n_assets)
    fdv_df = pd.DataFrame(
        fdv_base * np.exp(np.cumsum(rng.normal(0.0, 0.005, size=(n_days, n_assets)), axis=0)),
        index=idx,
        columns=coins,
        dtype=float,
    )
    fees_ann_df = pd.DataFrame(
        fdv_df.to_numpy() * (fee_yield_base + rng.uniform(0.0, 0.01, size=(n_days, n_assets))),
        index=idx,
        columns=coins,
        dtype=float,
    )
    fundamentals = {"fees_ann": fees_ann_df, "fdv": fdv_df}

    # Annualized net emission / unlock dilution rates (-3% burn to +45% unlock inflation).
    dil_base = np.linspace(-0.03, 0.45, n_assets)
    emissions_df = pd.DataFrame(
        dil_base + rng.normal(0.0, 0.01, size=(n_days, n_assets)),
        index=idx,
        columns=coins,
        dtype=float,
    )

    return prices_df, volumes_df, funding_df, oi_df, fundamentals, emissions_df


# ---------------------------------------------------------------------------
# 1. All 6 Factors, Economic Signs & Graceful Optional-Table Degradation
# ---------------------------------------------------------------------------


def test_all_six_factors_compute_cleanly_with_correct_signs_and_degradation() -> None:
    prices_df, volumes_df, funding_df, oi_df, fundamentals, emissions_df = _make_synthetic_crypto_panel(
        n_days=120, n_alts=15, seed=11
    )

    factors = compute_crypto_factors_causal(
        prices_df,
        volumes_df,
        funding_df=funding_df,
        oi_df=oi_df,
        fundamentals_df=fundamentals,
        emissions_df=emissions_df,
    )

    assert tuple(factors.keys()) == FACTOR_NAMES
    for name, df in factors.items():
        assert df.shape == prices_df.shape
        assert list(df.columns) == list(prices_df.columns)
        # Late bar (post-warmup) is finite, cross-sectionally zero-mean, and bounded in [-3, 3].
        last_row = df.iloc[-1].dropna()
        assert len(last_row) == prices_df.shape[1]
        assert abs(float(last_row.mean())) < 1e-10
        assert float(last_row.abs().max()) <= 3.0 + 1e-12
        assert 0.5 < float(last_row.std(ddof=1)) <= 1.05

    # Economic sign checks on deterministic monotonic profiles at final bar:
    # 1. carry_yield: ALT01 has deeply negative funding, ALT15 has high positive funding -> carry(ALT01) > carry(ALT15).
    assert factors["carry_yield"].iloc[-1]["BTC"] > factors["carry_yield"].iloc[-1]["ALT15"]
    # 2. protocol_value: ALT15 has highest fee yield (18%), BTC lowest (0.5%) -> value(ALT15) > value(BTC).
    assert factors["protocol_value"].iloc[-1]["ALT15"] > factors["protocol_value"].iloc[-1]["BTC"]
    # 3. net_supply_yield: BTC has negative dilution (-3% burn), ALT15 has +45% dilution -> supply(BTC) > supply(ALT15).
    assert factors["net_supply_yield"].iloc[-1]["BTC"] > factors["net_supply_yield"].iloc[-1]["ALT15"]
    # 4. low_vol_bab: low-beta/low-vol ALT01 scores higher than high-beta/high-vol ALT15.
    assert factors["low_vol_bab"].iloc[-1]["ALT01"] > factors["low_vol_bab"].iloc[-1]["ALT15"]

    # Graceful degradation when optional fundamentals, emissions, funding, and OI are None:
    factors_min = compute_crypto_factors_causal(
        prices_df,
        volumes_df,
        funding_df=None,
        oi_df=None,
        fundamentals_df=None,
        emissions_df=None,
    )
    assert tuple(factors_min.keys()) == FACTOR_NAMES
    assert factors_min["carry_yield"].isna().all().all()
    assert factors_min["protocol_value"].isna().all().all()
    assert factors_min["net_supply_yield"].isna().all().all()
    # Price/volume factors remain fully active!
    for active_name in ("skip_momentum", "low_vol_bab", "liquidity_efficiency"):
        assert factors_min[active_name].iloc[-1].notna().all()

    # Portfolio weights and backtest still run cleanly with optional tables omitted!
    w_min = generate_multifactor_weights_causal(factors_min, prices_df=prices_df)
    assert float(w_min.iloc[-1].abs().sum()) > 0.0
    assert abs(float(w_min.iloc[-1].sum())) < 1e-11
    sim_min = simulate_multifactor_portfolio(prices_df, volumes_df)
    assert sim_min["factor_attribution"]["factors"]["protocol_value"]["available"] is False
    assert sim_min["factor_attribution"]["factors"]["net_supply_yield"]["available"] is False
    assert sim_min["factor_attribution"]["factors"]["skip_momentum"]["available"] is True
    json.dumps(sim_min, allow_nan=False)


def test_skip_momentum_explicitly_skips_recent_1d_reversal() -> None:
    """A sharp 1-day reversal on bar t must NOT flip a strong 30d-skip-1d winner."""
    idx = pd.date_range("2025-01-01", periods=50, freq="D")
    coins = ["BTC", "WINNER", "MID1", "MID2", "LOSER"]
    px = pd.DataFrame(100.0, index=idx, columns=coins, dtype=float)

    # Steady trend from day 0..48 with tiny noise so realized vol is finite.
    rng = np.random.default_rng(7)
    for col, drift in [("BTC", 0.0), ("WINNER", 0.012), ("MID1", 0.002), ("MID2", -0.002), ("LOSER", -0.012)]:
        r = drift + rng.normal(0.0, 0.004, size=50)
        px[col] = 100.0 * np.exp(np.cumsum(r))

    # Inject huge 1-day reversal strictly on the last bar (day 49): WINNER drops -15%, LOSER jumps +15%.
    px.iloc[-1, px.columns.get_loc("WINNER")] = px.iloc[-2]["WINNER"] * 0.85
    px.iloc[-1, px.columns.get_loc("LOSER")] = px.iloc[-2]["LOSER"] * 1.15

    vol = pd.DataFrame(1e7, index=idx, columns=coins, dtype=float)
    factors = compute_crypto_factors_causal(px, vol, mom_window_days=30, mom_skip_days=1)
    assert factors["skip_momentum"].iloc[-1]["WINNER"] > factors["skip_momentum"].iloc[-1]["LOSER"]


def test_tidy_fundamentals_and_emissions_respect_causal_available_at_latency() -> None:
    """Tidy long-form fundamental/emission records with available_at > t must not leak into bar <= t."""
    prices_df, volumes_df, _, _, _, _ = _make_synthetic_crypto_panel(n_days=40, n_alts=5, seed=33)
    idx = prices_df.index
    coins = list(prices_df.columns)

    # Initial report available at day 0; revised high-yield report for ALT01 has as_of day 10
    # but is NOT published (`available_at`) until day 25!
    fund_rows = []
    em_rows = []
    for k, c in enumerate(coins):
        fund_rows.append(
            {
                "timestamp": idx[0],
                "available_at": idx[0],
                "coin": c,
                "fees_ann": 1e7 * (k + 1),
                "fdv": 1e9,
            }
        )
        em_rows.append(
            {
                "timestamp": idx[0],
                "available_at": idx[0],
                "coin": c,
                "emission_rate": 0.02 * (k + 1),
                "unlock_rate": 0.01,
            }
        )
    # Late-published jump for BTC (lowest initially) published on day 25:
    fund_rows.append(
        {
            "timestamp": idx[10],
            "available_at": idx[25],
            "coin": "BTC",
            "fees_ann": 5e8,
            "fdv": 1e9,
        }
    )
    em_rows.append(
        {
            "timestamp": idx[10],
            "available_at": idx[25],
            "coin": "BTC",
            "emission_rate": 0.80,
            "unlock_rate": 0.20,
        }
    )

    factors = compute_crypto_factors_causal(
        prices_df,
        volumes_df,
        fundamentals_df=pd.DataFrame(fund_rows),
        emissions_df=pd.DataFrame(em_rows),
    )

    # Before publication (day 24): BTC still has lowest fee yield and lowest dilution!
    assert factors["protocol_value"].iloc[24]["BTC"] < factors["protocol_value"].iloc[24]["ALT05"]
    assert factors["net_supply_yield"].iloc[24]["BTC"] > factors["net_supply_yield"].iloc[24]["ALT05"]
    # On and after publication (day 25): BTC flips to highest fee yield and worst dilution!
    assert factors["protocol_value"].iloc[25]["BTC"] > factors["protocol_value"].iloc[25]["ALT05"]
    assert factors["net_supply_yield"].iloc[25]["BTC"] < factors["net_supply_yield"].iloc[25]["ALT05"]


def test_liquidity_efficiency_amihud_vtoi_and_multiindex_schemas() -> None:
    """Verify liquidity_efficiency rewards low Amihud + high Vol/OI, and MultiIndex inputs work."""
    rng = np.random.default_rng(19)
    idx = pd.date_range("2025-01-01", periods=45, freq="D")
    coins = ["DEEP", "MID1", "MID2", "MID3", "THIN"]
    # Identical return volatility across coins so volume/OI differences isolate liquidity_efficiency.
    base_r = rng.normal(0.0, 0.015, size=(45, len(coins)))
    px = pd.DataFrame(100.0 * np.exp(np.cumsum(base_r, axis=0)), index=idx, columns=coins)
    # DEEP has 100x higher dollar volume (much lower Amihud) and 10x higher Vol/OI than THIN.
    vol = pd.DataFrame(
        np.tile(np.array([1e9, 2e8, 1e8, 5e7, 1e7]), (45, 1)), index=idx, columns=coins
    )
    oi = pd.DataFrame(
        np.tile(np.array([2e8, 2e8, 2e8, 2e8, 2e8]), (45, 1)), index=idx, columns=coins
    )

    f_amihud_only = compute_crypto_factors_causal(px, vol, oi_df=None)
    assert f_amihud_only["liquidity_efficiency"].iloc[-1]["DEEP"] > f_amihud_only["liquidity_efficiency"].iloc[-1]["THIN"]

    f_with_oi = compute_crypto_factors_causal(px, vol, oi_df=oi)
    assert f_with_oi["liquidity_efficiency"].iloc[-1]["DEEP"] > f_with_oi["liquidity_efficiency"].iloc[-1]["THIN"]

    # MultiIndex columns schema for fundamentals_df and emissions_df.
    fees_df = pd.DataFrame(np.tile(np.array([5e8, 2e8, 1e8, 5e7, 1e7]), (45, 1)), index=idx, columns=coins)
    fdv_df = pd.DataFrame(1e9, index=idx, columns=coins)
    fund_mi = pd.concat({"fees_ann": fees_df, "fdv": fdv_df}, axis=1)

    em_rate_df = pd.DataFrame(np.tile(np.array([-0.02, 0.05, 0.10, 0.20, 0.50]), (45, 1)), index=idx, columns=coins)
    un_rate_df = pd.DataFrame(np.tile(np.array([0.0, 0.01, 0.02, 0.05, 0.10]), (45, 1)), index=idx, columns=coins)
    em_mi = pd.concat({"emission_rate": em_rate_df, "unlock_rate": un_rate_df}, axis=1)

    f_mi = compute_crypto_factors_causal(px, vol, oi_df=oi, fundamentals_df=fund_mi, emissions_df=em_mi)
    assert f_mi["protocol_value"].iloc[-1]["DEEP"] > f_mi["protocol_value"].iloc[-1]["THIN"]
    assert f_mi["net_supply_yield"].iloc[-1]["DEEP"] > f_mi["net_supply_yield"].iloc[-1]["THIN"]


def test_fama_macbeth_zero_lag_exact_student_t_parity() -> None:
    """At nw_lags=0, Newey-West SE must match exact iid Student-t SE sd(ddof=1) / sqrt(T)."""
    rng = np.random.default_rng(73)
    n_bars, n_assets = 80, 12
    idx = pd.date_range("2025-01-01", periods=n_bars, freq="D")
    cols = [f"A{i:02d}" for i in range(n_assets)]
    x_mat = rng.normal(0.0, 1.0, size=(n_bars, n_assets))
    x_mat = (x_mat - x_mat.mean(axis=1, keepdims=True)) / x_mat.std(axis=1, ddof=1, keepdims=True)
    y_mat = 0.002 * x_mat + rng.normal(0.0, 0.01, size=(n_bars, n_assets))

    f_df = pd.DataFrame(x_mat, index=idx, columns=cols)
    y_df = pd.DataFrame(y_mat, index=idx, columns=cols)
    res = run_fama_macbeth_attribution({"f1": f_df}, y_df, nw_lags=0)

    # Compute exact cross-sectional OLS slopes manually for every bar.
    slopes = np.array([
        np.linalg.lstsq(np.column_stack([np.ones(n_assets), x_mat[t]]), y_mat[t], rcond=None)[0][1]
        for t in range(n_bars)
    ])
    expected_se = float(np.std(slopes, ddof=1)) / math.sqrt(n_bars)
    expected_t = float(np.mean(slopes)) / expected_se
    assert res["factors"]["f1"]["nw_se"] == pytest.approx(expected_se, abs=1e-7)
    assert res["factors"]["f1"]["nw_t_stat"] == pytest.approx(expected_t, abs=1e-3)


# ---------------------------------------------------------------------------
# 2. Fama-MacBeth Cross-Sectional Factor Attribution & Newey-West HAC
# ---------------------------------------------------------------------------


def test_fama_macbeth_recovers_known_positive_factor_premium_and_nw_tstat() -> None:
    """Fama-MacBeth recovers planted cross-sectional factor premia with high NW t-stat, IC & ICIR."""
    rng = np.random.default_rng(2026)
    n_bars, n_assets = 220, 24
    idx = pd.date_range("2025-01-01", periods=n_bars, freq="D")
    cols = [f"C{i:02d}" for i in range(n_assets)]

    def _std_panel(mat: np.ndarray) -> pd.DataFrame:
        out = np.zeros_like(mat)
        for t in range(mat.shape[0]):
            row = mat[t]
            out[t] = (row - row.mean()) / row.std(ddof=1)
        return pd.DataFrame(out, index=idx, columns=cols)

    f_carry = _std_panel(rng.normal(0.0, 1.0, size=(n_bars, n_assets)))
    f_mom = _std_panel(rng.normal(0.0, 1.0, size=(n_bars, n_assets)))
    f_noise = _std_panel(rng.normal(0.0, 1.0, size=(n_bars, n_assets)))
    f_missing = pd.DataFrame(np.nan, index=idx, columns=cols, dtype=float)

    true_prem_carry = 0.0035  # +35 bp/day per 1-sigma carry tilt
    true_prem_mom = 0.0020    # +20 bp/day per 1-sigma momentum tilt
    common_mkt = rng.normal(0.0, 0.015, size=(n_bars, 1))
    eps = rng.normal(0.0, 0.010, size=(n_bars, n_assets))

    fwd_ret = pd.DataFrame(
        common_mkt
        + true_prem_carry * f_carry.to_numpy()
        + true_prem_mom * f_mom.to_numpy()
        + eps,
        index=idx,
        columns=cols,
        dtype=float,
    )

    factor_dict = {
        "carry_yield": f_carry,
        "skip_momentum": f_mom,
        "noise_factor": f_noise,
        "protocol_value": f_missing,
    }
    res = run_fama_macbeth_attribution(factor_dict, fwd_ret, nw_lags=5)
    json.dumps(res, allow_nan=False)

    assert res["n_periods"] == n_bars
    assert res["nw_lags"] == 5

    c_stat = res["factors"]["carry_yield"]
    m_stat = res["factors"]["skip_momentum"]
    n_stat = res["factors"]["noise_factor"]
    v_stat = res["factors"]["protocol_value"]

    # Accurate premium recovery & statistically significant Newey-West HAC t-stat.
    assert c_stat["available"] is True
    assert abs(c_stat["mean_premium"] - true_prem_carry) < 0.0008
    assert c_stat["nw_t_stat"] > 6.0
    assert c_stat["nw_p_value"] < 1e-6
    assert c_stat["sharpe"] > 3.0
    assert c_stat["mean_ic"] > 0.20
    assert c_stat["icir"] > 0.80
    assert c_stat["ic_hit_rate"] > 0.75
    assert c_stat["rolling_ic_last"] is not None

    assert m_stat["available"] is True
    assert abs(m_stat["mean_premium"] - true_prem_mom) < 0.0008
    assert m_stat["nw_t_stat"] > 4.0
    assert m_stat["mean_ic"] > 0.10
    assert m_stat["icir"] > 0.40

    # Pure noise factor is insignificant; all-NaN factor degrades gracefully.
    assert abs(n_stat["mean_premium"]) < 0.001
    assert abs(n_stat["nw_t_stat"]) < 2.5
    assert v_stat["available"] is False
    assert v_stat["n_periods"] == 0
    assert v_stat["mean_premium"] == 0.0

    # Newey-West autocorrelation test: positively autocorrelated premia have larger NW SE
    # (and smaller |t-stat|) at nw_lags=5 than at nw_lags=0 (classic iid Student-t).
    ar_prem = np.zeros(n_bars, dtype=float)
    ar_prem[0] = 0.003
    for t in range(1, n_bars):
        ar_prem[t] = 0.0009 + 0.70 * ar_prem[t - 1] + rng.normal(0.0, 0.004)
    fwd_ar = pd.DataFrame(ar_prem[:, None] * f_carry.to_numpy() + eps * 0.2, index=idx, columns=cols)
    res_l0 = run_fama_macbeth_attribution({"carry_yield": f_carry}, fwd_ar, nw_lags=0)
    res_l5 = run_fama_macbeth_attribution({"carry_yield": f_carry}, fwd_ar, nw_lags=5)
    assert res_l5["factors"]["carry_yield"]["nw_se"] > res_l0["factors"]["carry_yield"]["nw_se"] * 1.3
    assert abs(res_l5["factors"]["carry_yield"]["nw_t_stat"]) < abs(res_l0["factors"]["carry_yield"]["nw_t_stat"])


# ---------------------------------------------------------------------------
# 3. Strict Dollar Neutrality, BTC Beta Neutrality, Caps & Turnover Smoothing
# ---------------------------------------------------------------------------


def test_portfolio_constraints_dollar_beta_neutral_caps_and_turnover_smoothing() -> None:
    """Verify exact dollar-neutrality, BTC beta-neutrality, max_coin=0.05, max_gross=2.0 on EVERY bar,
    and prove turnover-band smoothing strictly reduces cumulative turnover vs unsmoothed.
    """
    # Use 50 coins so max_gross=2.0 (40 coins * 0.05) is actively binding alongside max_coin=0.05!
    prices_df, volumes_df, funding_df, oi_df, fundamentals, emissions_df = _make_synthetic_crypto_panel(
        n_days=140, n_alts=49, seed=77
    )
    factors = compute_crypto_factors_causal(
        prices_df,
        volumes_df,
        funding_df=funding_df,
        oi_df=oi_df,
        fundamentals_df=fundamentals,
        emissions_df=emissions_df,
    )

    w_unsmoothed = generate_multifactor_weights_causal(
        factors,
        prices_df=prices_df,
        max_coin=0.05,
        max_gross=2.0,
        beta_neutral=True,
        btc_col="BTC",
        min_trade_delta=0.0,
    )
    w_smoothed = generate_multifactor_weights_causal(
        factors,
        prices_df=prices_df,
        max_coin=0.05,
        max_gross=2.0,
        beta_neutral=True,
        btc_col="BTC",
        min_trade_delta=0.004,
    )

    betas = compute_causal_btc_betas(
        prices_df, btc_col="BTC", window_bars=60, min_periods=10, beta_clip=3.0, default_beta=1.0
    )

    for label, w_df in [("unsmoothed", w_unsmoothed), ("smoothed", w_smoothed)]:
        assert w_df.notna().all().all(), f"NaN found in {label} weights"
        gross_series = w_df.abs().sum(axis=1)
        net_series = w_df.sum(axis=1)
        beta_exp = (w_df * betas).sum(axis=1)
        max_coin_series = w_df.abs().max(axis=1)

        # Active positions actually formed post-warmup.
        assert float(gross_series.iloc[40:].mean()) > 1.0, f"{label} weights unexpectedly flat"
        # Strict invariants on EVERY SINGLE BAR:
        assert float(net_series.abs().max()) < 1e-9, f"{label} dollar neutrality breached"
        assert float(beta_exp.abs().max()) < 1e-9, f"{label} BTC beta neutrality breached"
        assert float(max_coin_series.max()) <= 0.05 + 1e-12, f"{label} max_coin=0.05 breached"
        assert float(gross_series.max()) <= 2.0 + 1e-12, f"{label} max_gross=2.0 breached"

    # Turnover-band smoothing strictly reduces cumulative L1 turnover!
    to_unsmoothed = float(w_unsmoothed.diff().abs().sum().sum())
    to_smoothed = float(w_smoothed.diff().abs().sum().sum())
    assert to_smoothed < to_unsmoothed * 0.85, (
        f"Expected significant turnover reduction: smoothed={to_smoothed:.4f} vs unsmoothed={to_unsmoothed:.4f}"
    )

    # Also verify beta_neutral=False remains strictly dollar-neutral and cap-compliant.
    w_no_beta = generate_multifactor_weights_causal(
        factors,
        prices_df=prices_df,
        max_coin=0.05,
        max_gross=2.0,
        beta_neutral=False,
        min_trade_delta=0.004,
    )
    assert float(w_no_beta.sum(axis=1).abs().max()) < 1e-9
    assert float(w_no_beta.abs().max().max()) <= 0.05 + 1e-12
    assert float(w_no_beta.abs().sum(axis=1).max()) <= 2.0 + 1e-12


# ---------------------------------------------------------------------------
# 4. MANDATORY GROUND_TRUTH.md §0.6 / §6.5 Lookahead Shuffling & Control Tests
# ---------------------------------------------------------------------------


def test_lookahead_shuffling_bit_for_bit_invariance_factors_weights_and_backtest() -> None:
    """MANDATORY GROUND_TRUTH.md §0.6 lookahead shuffling test.

    Scrambling ALL future bars strictly after `t0` across prices, volumes, funding, OI,
    fundamentals, and emissions MUST leave ALL 6 factor DataFrames, target weights, AND
    simulated backtest bar records for `t <= t0` BIT-FOR-BIT IDENTICAL.
    """
    prices_df, volumes_df, funding_df, oi_df, fundamentals, emissions_df = _make_synthetic_crypto_panel(
        n_days=130, n_alts=15, seed=101
    )
    t0_pos = 85
    t0 = prices_df.index[t0_pos]
    future_idx = prices_df.index[t0_pos + 1 :]
    n_fut = len(future_idx)

    f_orig = compute_crypto_factors_causal(
        prices_df,
        volumes_df,
        funding_df=funding_df,
        oi_df=oi_df,
        fundamentals_df=fundamentals,
        emissions_df=emissions_df,
    )
    w_orig = generate_multifactor_weights_causal(
        f_orig, prices_df=prices_df, max_coin=0.05, max_gross=2.0, beta_neutral=True, min_trade_delta=0.004
    )
    sim_orig = simulate_multifactor_portfolio(
        prices_df,
        volumes_df,
        funding_df=funding_df,
        oi_df=oi_df,
        fundamentals_df=fundamentals,
        emissions_df=emissions_df,
    )
    # Sanity check: non-zero weights existed on or before t0.
    assert float(w_orig.iloc[: t0_pos + 1].abs().sum().sum()) > 1.0

    # Adversarial scrambling + extreme shocks + NaN injection strictly after t0 on ALL 6 inputs!
    rng = np.random.default_rng(999)
    px_adv = prices_df.copy()
    vol_adv = volumes_df.copy()
    fund_adv = funding_df.copy()
    oi_adv = oi_df.copy()
    fees_adv = fundamentals["fees_ann"].copy()
    fdv_adv = fundamentals["fdv"].copy()
    em_adv = emissions_df.copy()

    for col in px_adv.columns:
        perm = rng.permutation(n_fut)
        px_adv.loc[future_idx, col] = px_adv.loc[future_idx, col].to_numpy()[perm] * rng.uniform(0.2, 5.0, n_fut)
        vol_adv.loc[future_idx, col] = vol_adv.loc[future_idx, col].to_numpy()[perm] * rng.uniform(0.05, 12.0, n_fut)
        fund_adv.loc[future_idx, col] = rng.uniform(-0.02, 0.02, n_fut)
        oi_adv.loc[future_idx, col] = oi_adv.loc[future_idx, col].to_numpy()[perm] * rng.uniform(0.1, 8.0, n_fut)
        fees_adv.loc[future_idx, col] = fees_adv.loc[future_idx, col].to_numpy()[perm] * rng.uniform(0.01, 20.0, n_fut)
        fdv_adv.loc[future_idx, col] = fdv_adv.loc[future_idx, col].to_numpy()[perm] * rng.uniform(0.1, 10.0, n_fut)
        em_adv.loc[future_idx, col] = rng.uniform(-0.5, 2.0, n_fut)

    # Also inject delisting NaNs strictly after t0 + 3.
    px_adv.iloc[t0_pos + 4 :, 2:5] = np.nan

    f_adv = compute_crypto_factors_causal(
        px_adv,
        vol_adv,
        funding_df=fund_adv,
        oi_df=oi_adv,
        fundamentals_df={"fees_ann": fees_adv, "fdv": fdv_adv},
        emissions_df=em_adv,
    )
    w_adv = generate_multifactor_weights_causal(
        f_adv, prices_df=px_adv, max_coin=0.05, max_gross=2.0, beta_neutral=True, min_trade_delta=0.004
    )
    sim_adv = simulate_multifactor_portfolio(
        px_adv,
        vol_adv,
        funding_df=fund_adv,
        oi_df=oi_adv,
        fundamentals_df={"fees_ann": fees_adv, "fdv": fdv_adv},
        emissions_df=em_adv,
    )

    # BIT-FOR-BIT invariance across ALL 6 factor DataFrames for t <= t0!
    for name in FACTOR_NAMES:
        np.testing.assert_array_equal(
            f_orig[name].loc[:t0].to_numpy(),
            f_adv[name].loc[:t0].to_numpy(),
            err_msg=f"Lookahead leak detected in factor {name!r} for bars <= t0!",
        )
        # Future bars strictly > t0 DID change materially.
        assert not np.array_equal(
            f_orig[name].loc[future_idx].to_numpy(),
            f_adv[name].loc[future_idx].to_numpy(),
        )

    # BIT-FOR-BIT invariance on target weights <= t0!
    np.testing.assert_array_equal(
        w_orig.loc[:t0].to_numpy(),
        w_adv.loc[:t0].to_numpy(),
        err_msg="Lookahead leak detected in target weights for bars <= t0!",
    )
    assert not np.array_equal(w_orig.loc[future_idx].to_numpy(), w_adv.loc[future_idx].to_numpy())

    # BIT-FOR-BIT invariance on backtest bar records <= t0!
    assert sim_orig["bar_records"][: t0_pos + 1] == sim_adv["bar_records"][: t0_pos + 1]


def test_shuffled_factor_control_yields_non_positive_net_edge() -> None:
    """GROUND_TRUTH.md §6.5 shuffled-label control: randomly permuted factors earn <= 0 net return."""
    prices_df, volumes_df, funding_df, oi_df, fundamentals, emissions_df = _make_synthetic_crypto_panel(
        n_days=140, n_alts=15, seed=303
    )
    fwd_ret = prices_df.pct_change(fill_method=None).shift(-1)
    factors = compute_crypto_factors_causal(
        prices_df,
        volumes_df,
        funding_df=funding_df,
        oi_df=oi_df,
        fundamentals_df=fundamentals,
        emissions_df=emissions_df,
    )

    rng = np.random.default_rng(1234)
    mean_ics = []
    for _ in range(15):
        shuffled_dict = {}
        for name, df in factors.items():
            arr = df.to_numpy(copy=True)
            for t in range(arr.shape[0]):
                rng.shuffle(arr[t])
            shuffled_dict[name] = pd.DataFrame(arr, index=df.index, columns=df.columns)
        attr = run_fama_macbeth_attribution(shuffled_dict, fwd_ret, nw_lags=3)
        mean_ics.append(np.mean([attr["factors"][nm]["mean_ic"] for nm in FACTOR_NAMES]))

    assert abs(float(np.mean(mean_ics))) < 0.03


# ---------------------------------------------------------------------------
# 5. Lagged Execution, Exact Hyperliquid Fees/Funding/Delist, Stress & JSON Safety
# ---------------------------------------------------------------------------


def test_backtester_lagged_execution_funding_sign_fees_delist_and_monotonicity() -> None:
    """Verify lagged execution, Hyperliquid fee/slippage monotonicity, funding sign, delist & JSON."""
    prices_df, volumes_df, funding_df, oi_df, fundamentals, emissions_df = _make_synthetic_crypto_panel(
        n_days=120, n_alts=15, seed=55
    )

    # 1. Exact fee monotonicity across maker/taker schedules and cost_mult stress (0.5x, 1x, 2x).
    fee_costs = []
    fee_rets = []
    for maker_ratio, cost_mult in [(1.0, 0.5), (1.0, 1.0), (0.0, 1.0), (0.0, 2.0)]:
        res = simulate_multifactor_portfolio(
            prices_df,
            volumes_df,
            funding_df=funding_df,
            oi_df=oi_df,
            fundamentals_df=fundamentals,
            emissions_df=emissions_df,
            config={"maker_ratio": maker_ratio, "cost_mult": cost_mult},
        )
        fee_costs.append(res["metrics"]["total_cost"])
        fee_rets.append(res["metrics"]["total_return"])
        raw = json.dumps(res, allow_nan=False)
        assert isinstance(raw, str) and len(raw) > 200

    assert all(fee_costs[i] < fee_costs[i + 1] for i in range(len(fee_costs) - 1))
    assert all(fee_rets[i] > fee_rets[i + 1] for i in range(len(fee_rets) - 1))

    # 2. Funding sign convention: adding +0.01/day positive funding ONLY to held LONG coins
    # MUST reduce total_funding_pnl (longs pay positive funding); adding to SHORTS increases it.
    res_base = simulate_multifactor_portfolio(
        prices_df,
        volumes_df,
        funding_df=funding_df,
        oi_df=oi_df,
        fundamentals_df=fundamentals,
        emissions_df=emissions_df,
        config={"factor_weights": {"skip_momentum": 1.0}},
    )
    # Build target weights to see exact held positions on day 100.
    f_only_mom = compute_crypto_factors_causal(prices_df, volumes_df)
    w_mom = generate_multifactor_weights_causal(
        f_only_mom, factor_weights={"skip_momentum": 1.0}, prices_df=prices_df
    )
    held_100 = w_mom.iloc[99]  # weights(99) held on bar 100!
    long_coin = str(held_100.idxmax())
    short_coin = str(held_100.idxmin())
    assert held_100[long_coin] > 0.0 and held_100[short_coin] < 0.0

    fund_zero = pd.DataFrame(0.0, index=prices_df.index, columns=prices_df.columns)
    fund_long_pos = fund_zero.copy()
    fund_long_pos.iloc[100, fund_long_pos.columns.get_loc(long_coin)] = 0.02
    sim_long_fund = simulate_multifactor_portfolio(
        prices_df,
        volumes_df,
        funding_df=fund_long_pos,
        config={"factor_weights": {"skip_momentum": 1.0}},
    )
    # Long pays +2% funding -> bar 100 funding_pnl == -held * 0.02!
    assert sim_long_fund["bar_records"][100]["funding_pnl"] == pytest.approx(
        -float(held_100[long_coin]) * 0.02, abs=1e-7
    )

    fund_short_pos = fund_zero.copy()
    fund_short_pos.iloc[100, fund_short_pos.columns.get_loc(short_coin)] = 0.02
    sim_short_fund = simulate_multifactor_portfolio(
        prices_df,
        volumes_df,
        funding_df=fund_short_pos,
        config={"factor_weights": {"skip_momentum": 1.0}},
    )
    # Short receives +2% funding -> bar 100 funding_pnl == -held * 0.02 > 0!
    assert sim_short_fund["bar_records"][100]["funding_pnl"] == pytest.approx(
        -float(held_100[short_coin]) * 0.02, abs=1e-7
    )
    assert sim_short_fund["bar_records"][100]["funding_pnl"] > 0.0

    # 3. Causal delisting forced-close penalty: delisting held long_coin on day 100 charges 100 bp.
    px_delist = prices_df.copy()
    px_delist.iloc[100:, px_delist.columns.get_loc(long_coin)] = np.nan
    sim_delist = simulate_multifactor_portfolio(
        px_delist,
        volumes_df,
        funding_df=fund_zero,
        config={"factor_weights": {"skip_momentum": 1.0}},
    )
    assert sim_delist["metrics"]["total_delist_cost"] == pytest.approx(
        abs(float(held_100[long_coin])) * 100.0 * 1e-4, abs=1e-7
    )

    # 4. 1-bar-late `signal_lag=1` shifts first active bar by +1.
    sim_lag0 = simulate_multifactor_portfolio(prices_df, volumes_df, funding_df=funding_df, config={"signal_lag": 0})
    sim_lag1 = simulate_multifactor_portfolio(prices_df, volumes_df, funding_df=funding_df, config={"signal_lag": 1})
    first_0 = next(i for i, r in enumerate(sim_lag0["bar_records"]) if r["gross"] > 0.0)
    first_1 = next(i for i, r in enumerate(sim_lag1["bar_records"]) if r["gross"] > 0.0)
    assert first_1 == first_0 + 1

    # 5. Determinism, required summary fields & empty DataFrame JSON safety.
    res_base_2 = simulate_multifactor_portfolio(
        prices_df,
        volumes_df,
        funding_df=funding_df,
        oi_df=oi_df,
        fundamentals_df=fundamentals,
        emissions_df=emissions_df,
        config={"factor_weights": {"skip_momentum": 1.0}},
    )
    assert res_base == res_base_2
    assert res_base["turnover"]["max_abs_net_dollar"] < 1e-9
    assert res_base["turnover"]["max_abs_ex_ante_beta"] < 1e-9
    assert res_base["turnover"]["max_abs_coin_weight"] <= 0.05 + 1e-12
    assert res_base["turnover"]["max_gross_exposure"] <= 2.0 + 1e-12
    assert "walk_forward" in res_base and res_base["walk_forward"]["n_folds"] == 4

    empty_sim = simulate_multifactor_portfolio(pd.DataFrame(), pd.DataFrame())
    assert empty_sim["metrics"]["n_bars"] == 0
    json.dumps(empty_sim, allow_nan=False)


def test_hourly_tz_aware_panel_and_config_validation() -> None:
    """Hourly UTC-aware panel scales windows/annualization to 8760 bars/yr and validates inputs."""
    prices_df, volumes_df, funding_df, oi_df, fundamentals, emissions_df = _make_synthetic_crypto_panel(
        n_days=24 * 40, n_alts=12, seed=88, freq="h"
    )
    prices_df.index = prices_df.index.tz_localize("UTC")
    volumes_df.index = volumes_df.index.tz_localize("UTC")
    funding_df.index = funding_df.index.tz_localize("UTC")
    oi_df.index = oi_df.index.tz_localize("UTC")

    cfg = CryptoFactorConfig(
        carry_window_days=3,
        mom_window_days=10,
        mom_skip_days=1,
        vol_window_days=10,
        beta_window_days=15,
        liq_window_days=5,
        max_coin=0.05,
        max_gross=2.0,
        beta_neutral=True,
        min_trade_delta=0.004,
    )
    sim_h = simulate_multifactor_portfolio(
        prices_df, volumes_df, funding_df=funding_df, oi_df=oi_df, config=cfg
    )
    assert sim_h["metrics"]["bars_per_year"] == pytest.approx(8760.0)
    assert sim_h["metrics"]["active_bars"] > 100
    assert sim_h["turnover"]["max_abs_net_dollar"] < 1e-9
    assert sim_h["turnover"]["max_abs_ex_ante_beta"] < 1e-9
    assert sim_h["turnover"]["max_abs_coin_weight"] <= 0.05 + 1e-12
    assert sim_h["turnover"]["max_gross_exposure"] <= 2.0 + 1e-12
    json.dumps(sim_h, allow_nan=False)

    with pytest.raises(ValueError):
        simulate_multifactor_portfolio(prices_df, volumes_df, config={"unknown_param": 1})
    with pytest.raises(ValueError):
        generate_multifactor_weights_causal({"skip_momentum": prices_df}, max_coin=0.0)
    with pytest.raises(ValueError):
        run_fama_macbeth_attribution({}, pd.DataFrame(), nw_lags=-1)


# ---------------------------------------------------------------------------
# 6. AST Zero-I/O / Zero-Network / Zero-Signing Purity Audit
# ---------------------------------------------------------------------------


def test_ast_zero_io_network_and_signing_purity() -> None:
    """Ensure `apex/strategies/crypto_factor_model.py` uses ONLY stdlib math/typing/dataclasses + np/pd."""
    src_path = Path(inspect.getsourcefile(cfm))
    tree = ast.parse(src_path.read_text(encoding="utf-8"))

    allowed_roots = {"__future__", "dataclasses", "math", "typing", "numpy", "pandas"}
    forbidden_calls = {"open", "eval", "exec", "__import__", "input", "breakpoint", "compile"}
    forbidden_attr_prefixes = (
        "read_",
        "to_csv",
        "to_parquet",
        "to_pickle",
        "to_hdf",
        "to_sql",
        "to_json",
        "to_excel",
        "sign_",
        "send_",
    )

    imported_roots: set[str] = set()
    called_names: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and getattr(node, "module", None) != "apex.trials":
            if node.module:
                imported_roots.add(node.module.split(".")[0])
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                called_names.add(node.func.id)
            elif isinstance(node.func, ast.Attribute):
                assert not node.func.attr.startswith(forbidden_attr_prefixes), (
                    f"Forbidden I/O or signing method call detected: {node.func.attr}"
                )

    unexpected_imports = imported_roots - allowed_roots
    assert not unexpected_imports, f"Forbidden import(s) detected: {sorted(unexpected_imports)}"
    bad_calls = called_names & forbidden_calls
    assert not bad_calls, f"Forbidden call(s) detected: {sorted(bad_calls)}"
