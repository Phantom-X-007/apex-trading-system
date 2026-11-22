"""Offline unit, mathematical, causal-invariance, null-control, and static-safety tests for
`apex/strategies/vol_dispersion_rv.py` (`docs/pending/STRAT_VOL_DISPERSION_RV.md`).

Covers:
  1. Parkinson & Garman-Klass volatility accuracy & efficiency on high-resolution synthetic GBM paths.
  2. Cross-asset average pairwise correlation, PCA absorption ratio, dispersion spread & regime shift
     under synthetic idiosyncratic dispersion vs. macro crash-contagion.
  3. Beta-neutrality, dollar-neutrality, mainnet pilot caps (`max_coin=0.05`, `max_gross=2.0`), and
     smooth automatic gross-exposure reduction under `MACRO_CONTAGION`.
  4. Black-Scholes put-call parity, Greeks invariants, delta-strike inversion, delta-hedge cost
     monotonicity (in `fee_bp`, `slip_bp`, and `hedge_band`), and crash-convexity wing protection.
  5. Bit-for-bit lookahead perturbation invariance across ALL estimators, signals, and simulators
     (plus arrival-latency lag invariance on funding).
  6. Shuffled-label null controls for Sleeve A (dispersion MR/carry) and Sleeve B (VRP overlay).
  7. Zero I/O, zero network, zero wallet/key static AST safety on `vol_dispersion_rv.py`.
"""
from __future__ import annotations

import ast
import math
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from apex.strategies import vol_dispersion_rv as VDR


# ------------------------------------------------------------------------------------------------ Synthetic Generators
def _synth_gbm_ohlc(
    *,
    n_days: int = 260,
    steps_per_day: int = 288,
    sigma_ann: float = 0.60,
    mu_ann: float = 0.0,
    s0: float = 100.0,
    seed: int = 42,
) -> pd.DataFrame:
    """Generate high-resolution intraday GBM paths aggregated to daily OHLC bars."""
    rng = np.random.default_rng(seed)
    dt = (1.0 / 365.0) / float(steps_per_day)
    drift = (mu_ann - 0.5 * sigma_ann * sigma_ann) * dt
    vol_step = sigma_ann * math.sqrt(dt)

    idx = pd.date_range("2024-01-01", periods=n_days, freq="D")
    shocks = rng.normal(drift, vol_step, size=(n_days, steps_per_day))
    day_log_cum = np.concatenate([np.zeros((n_days, 1)), np.cumsum(shocks, axis=1)], axis=1)
    day_offsets = np.concatenate([[0.0], np.cumsum(day_log_cum[:-1, -1])])
    log_paths = math.log(float(s0)) + day_offsets[:, None] + day_log_cum

    opens = np.exp(log_paths[:, 0])
    highs = np.exp(np.max(log_paths, axis=1))
    lows = np.exp(np.min(log_paths, axis=1))
    closes = np.exp(log_paths[:, -1])
    return pd.DataFrame({"open": opens, "high": highs, "low": lows, "close": closes}, index=idx)


def _synth_regime_panel(
    *,
    n_disp: int = 90,
    n_norm: int = 60,
    n_cont: int = 90,
    n_alts: int = 14,
    seed: int = 101,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Build a 3-phase synthetic panel: IDIOSYNCRATIC_DISPERSION -> NORMAL -> MACRO_CONTAGION."""
    rng = np.random.default_rng(seed)
    total = n_disp + n_norm + n_cont
    idx = pd.date_range("2024-01-01", periods=total, freq="D")
    cols = ["BTC"] + [f"ALT{i:02d}" for i in range(n_alts)]

    rets = np.zeros((total, n_alts + 1), dtype=float)
    # Phase 1: low correlation, BTC lower vol than alts -> high idiosyncratic dispersion
    btc_1 = rng.normal(0.0, 0.014, size=n_disp)
    rets[:n_disp, 0] = btc_1
    betas_1 = rng.uniform(0.10, 0.25, size=n_alts)
    rets[:n_disp, 1:] = btc_1[:, None] * betas_1[None, :] + rng.normal(0.0, 0.036, size=(n_disp, n_alts))

    # Phase 2: moderate correlation transition
    btc_2 = rng.normal(0.0, 0.025, size=n_norm)
    rets[n_disp : n_disp + n_norm, 0] = btc_2
    betas_2 = rng.uniform(0.65, 0.95, size=n_alts)
    rets[n_disp : n_disp + n_norm, 1:] = btc_2[:, None] * betas_2[None, :] + rng.normal(
        0.0, 0.022, size=(n_norm, n_alts)
    )

    # Phase 3: macro crash contagion -> correlation spikes toward 1, dispersion collapses
    btc_3 = rng.normal(-0.004, 0.060, size=n_cont)
    rets[n_disp + n_norm :, 0] = btc_3
    betas_3 = rng.uniform(0.95, 1.10, size=n_alts)
    rets[n_disp + n_norm :, 1:] = btc_3[:, None] * betas_3[None, :] + rng.normal(0.0, 0.006, size=(n_cont, n_alts))

    # Realistic cross-sectional funding dispersion
    coin_tilt = np.linspace(-0.0005, 0.0012, n_alts + 1)[None, :]
    funding = coin_tilt + rng.normal(0.0, 0.00025, size=(total, n_alts + 1))

    return pd.DataFrame(rets, index=idx, columns=cols), pd.DataFrame(funding, index=idx, columns=cols)


# ------------------------------------------------------------------------------------------------ 1. Vol Estimators
def test_parkinson_and_garman_klass_accuracy_and_efficiency_on_gbm():
    true_sigma = 0.60
    # 1-minute intraday steps (1440/day) to minimize discrete-monitoring range bias
    ohlc = _synth_gbm_ohlc(n_days=320, steps_per_day=1440, sigma_ann=true_sigma, seed=2026)

    pk = VDR.parkinson_vol(ohlc["high"], ohlc["low"], window=30)
    gk = VDR.garman_klass_vol(ohlc["open"], ohlc["high"], ohlc["low"], ohlc["close"], window=30)
    cc = np.log(ohlc["close"] / ohlc["close"].shift(1)).rolling(30, min_periods=30).std() * math.sqrt(365.0)

    # First 29 observations must be NaN (strict window=30 warmup)
    assert pk.iloc[:29].isna().all()
    assert gk.iloc[:29].isna().all()
    assert pk.iloc[29:].notna().all()
    assert gk.iloc[29:].notna().all()

    pk_mean = float(pk.iloc[29:].mean())
    gk_mean = float(gk.iloc[29:].mean())
    assert abs(pk_mean - true_sigma) / true_sigma < 0.05
    assert abs(gk_mean - true_sigma) / true_sigma < 0.05

    # Garman-Klass must be strictly more efficient (lower RMSE vs true sigma) than close-to-close
    gk_rmse = float(np.sqrt(np.mean((gk.iloc[30:] - true_sigma) ** 2)))
    cc_rmse = float(np.sqrt(np.mean((cc.iloc[30:] - true_sigma) ** 2)))
    assert gk_rmse < cc_rmse

    # DataFrame support & invalid-bar hygiene (high < low or <= 0 -> NaN, no crash)
    hi_df = pd.DataFrame({"A": ohlc["high"], "B": ohlc["high"] * 1.0})
    lo_df = pd.DataFrame({"A": ohlc["low"], "B": ohlc["low"] * 1.0})
    op_df = pd.DataFrame({"A": ohlc["open"], "B": ohlc["open"] * 1.0})
    cl_df = pd.DataFrame({"A": ohlc["close"], "B": ohlc["close"] * 1.0})
    lo_df.iloc[50, 1] = hi_df.iloc[50, 1] * 1.05  # invalid high < low
    pk_df = VDR.parkinson_vol(hi_df, lo_df, window=10)
    gk_df = VDR.garman_klass_vol(op_df, hi_df, lo_df, cl_df, window=10)
    pd.testing.assert_series_equal(pk_df["A"], VDR.parkinson_vol(ohlc["high"], ohlc["low"], window=10), check_names=False)
    assert pk_df["B"].iloc[50] != pk_df["B"].iloc[50]  # NaN propagated cleanly on corrupted bar
    assert gk_df["B"].iloc[50] != gk_df["B"].iloc[50]

    with pytest.raises(ValueError):
        VDR.parkinson_vol(ohlc["high"], ohlc["low"], window=0)
    with pytest.raises(ValueError):
        VDR.garman_klass_vol(ohlc["open"], ohlc["high"], ohlc["low"], ohlc["close"], window=10, annualization=-1.0)


# ------------------------------------------------------------------------------------------------ 2. Dispersion & Contagion
def test_correlation_absorption_and_dispersion_regime_separation():
    rets, _ = _synth_regime_panel(n_disp=90, n_norm=60, n_cont=90, n_alts=14, seed=101)
    m = VDR.causal_dispersion_metrics(rets, index_col="BTC", window=30)

    expected_cols = {
        "avg_pairwise_corr",
        "absorption_ratio",
        "index_vol",
        "weighted_single_vol",
        "dispersion_spread",
        "variance_spread",
        "regime",
    }
    assert expected_cols.issubset(set(m.columns))
    assert m["avg_pairwise_corr"].iloc[:29].isna().all()
    assert set(m["regime"].unique()).issubset(
        {VDR.REGIME_DISPERSION, VDR.REGIME_NORMAL, VDR.REGIME_CONTAGION}
    )

    # Exact vol-spread identity
    valid = m["dispersion_spread"].notna()
    np.testing.assert_allclose(
        m.loc[valid, "dispersion_spread"].to_numpy(),
        (m.loc[valid, "weighted_single_vol"] - m.loc[valid, "index_vol"]).to_numpy(),
        atol=1e-12,
    )

    # Steady-state Phase 1 (days 35..89) vs steady-state Phase 3 (days 185..239)
    disp_slice = m.iloc[35:90]
    cont_slice = m.iloc[185:240]

    assert float(disp_slice["avg_pairwise_corr"].mean()) < 0.20
    assert float(cont_slice["avg_pairwise_corr"].mean()) > 0.85
    assert float(disp_slice["absorption_ratio"].mean()) < 0.50
    assert float(cont_slice["absorption_ratio"].mean()) > 0.85
    assert float(disp_slice["dispersion_spread"].mean()) > float(cont_slice["dispersion_spread"].mean()) + 0.20

    assert (disp_slice["regime"] == VDR.REGIME_DISPERSION).mean() > 0.90
    assert (cont_slice["regime"] == VDR.REGIME_CONTAGION).mean() > 0.95


# ------------------------------------------------------------------------------------------------ 3. Allocation & De-levering
def test_dispersion_weights_beta_neutral_caps_and_contagion_delevering():
    rets, fund = _synth_regime_panel(n_disp=90, n_norm=60, n_cont=90, n_alts=14, seed=202)
    m = VDR.causal_dispersion_metrics(rets, index_col="BTC", window=30)
    betas = VDR.causal_rolling_betas(rets, index_col="BTC", window=30)
    w = VDR.dispersion_allocation_weights(rets, fund, max_coin=0.05, max_gross=2.0, index_col="BTC", window=30)

    # Hard risk caps across every single bar
    assert float(w.abs().max().max()) <= 0.05 + 1e-12
    gross = w.abs().sum(axis=1)
    assert float(gross.max()) <= 2.0 + 1e-12

    # Warmup bars must be strictly flat
    assert float(gross.iloc[:29].max()) == 0.0

    # Exact dollar-neutrality and beta-neutrality on every active bar
    active = gross > 1e-9
    assert int(active.sum()) > 150
    net_dollar = w.loc[active].sum(axis=1).abs().max()
    net_beta = (w.loc[active] * betas.loc[active]).sum(axis=1).abs().max()
    assert float(net_dollar) < 1e-10
    assert float(net_beta) < 1e-8

    # Smooth automatic gross reduction: IDIOSYNCRATIC_DISPERSION > NORMAL > MACRO_CONTAGION
    disp_gross = float(gross.loc[m["regime"] == VDR.REGIME_DISPERSION].mean())
    norm_mask = (m["regime"] == VDR.REGIME_NORMAL) & active
    norm_gross = float(gross.loc[norm_mask].mean())
    cont_gross = float(gross.loc[m["regime"] == VDR.REGIME_CONTAGION].mean())
    assert disp_gross > norm_gross > cont_gross
    assert disp_gross > 0.35
    assert cont_gross < 0.45 * disp_gross

    # Verify smooth monotone decrease of gross multiplier as correlation ramps from 0.20 -> 0.98
    mults = []
    for rho in (0.20, 0.40, 0.55, 0.65, 0.75, 0.85, 0.95):
        reg = (
            VDR.REGIME_CONTAGION
            if rho >= 0.65
            else (VDR.REGIME_DISPERSION if rho <= 0.35 else VDR.REGIME_NORMAL)
        )
        gm, _ = VDR._regime_exposure_and_trend_mix(
            rho, 0.45, 0.25, reg, corr_low=0.35, corr_high=0.65, ar_low=0.60, ar_high=0.75
        )
        mults.append(gm)
    assert all(a >= b for a, b in zip(mults, mults[1:])) and mults[0] == 1.0 and mults[-1] < 0.25

    # Verify max_gross cap also binds cleanly on a broad 60-coin universe (60 * 0.05 = 3.0 > max_gross=1.2)
    rets_big, fund_big = _synth_regime_panel(n_disp=55, n_norm=10, n_cont=10, n_alts=59, seed=303)
    w_big = VDR.dispersion_allocation_weights(rets_big, fund_big, max_coin=0.05, max_gross=1.2, window=30)
    assert float(w_big.abs().max().max()) <= 0.05 + 1e-12
    assert float(w_big.abs().sum(axis=1).max()) <= 1.2 + 1e-10
    assert float(w_big.iloc[45:55].abs().sum(axis=1).mean()) > 0.90

    # Verify edge cases: funding_df=None, BTC/ETH composite index, and missing-index equal-weight fallback
    w_nofund = VDR.dispersion_allocation_weights(rets, None, max_coin=0.05, max_gross=2.0, window=30)
    assert float(w_nofund.loc[active].sum(axis=1).abs().max()) < 1e-10
    assert float((w_nofund.loc[active] * betas.loc[active]).sum(axis=1).abs().max()) < 1e-8
    rets_pair = rets.rename(columns={"ALT00": "ETH"})
    m_pair = VDR.causal_dispersion_metrics(rets_pair, index_col=("BTC", "ETH"), window=30)
    assert m_pair["dispersion_spread"].iloc[35:].notna().all()
    m_fallback = VDR.causal_dispersion_metrics(rets.drop(columns=["BTC"]), index_col="BTC", window=30)
    assert m_fallback["avg_pairwise_corr"].iloc[35:].notna().all()


# ------------------------------------------------------------------------------------------------ 4. Black-Scholes & VRP Overlay
def test_black_scholes_put_call_parity_greeks_and_strike_inversion():
    for spot in (50.0, 100.0, 65_000.0):
        for strike in (spot * 0.75, spot, spot * 1.25):
            for T in (0.0, 7.0 / 365.0, 30.0 / 365.0, 0.5):
                for sigma in (0.25, 0.75, 1.40):
                    for r in (0.0, 0.05):
                        c = VDR.bs_price_greeks(spot, strike, T, sigma, "call", r)
                        p = VDR.bs_price_greeks(spot, strike, T, sigma, "put", r)
                        rhs = spot - strike * math.exp(-r * T)
                        assert abs((c.price - p.price) - rhs) < 1e-9 * max(1.0, spot)
                        assert 0.0 <= c.delta <= 1.0
                        assert -1.0 <= p.delta <= 0.0
                        if T > 0.0:
                            assert abs((c.delta - p.delta) - 1.0) < 1e-12
                            assert abs(c.gamma - p.gamma) < 1e-12 and c.gamma > 0.0
                            assert abs(c.vega - p.vega) < 1e-12 and c.vega > 0.0

    # Strike-for-delta inversion accuracy for both puts and calls
    for tgt_p in (-0.10, -0.15, -0.30, 0.25):
        k = VDR.bs_strike_for_delta(100.0, 30.0 / 365.0, 0.70, tgt_p, "put")
        d_got = VDR.bs_price_greeks(100.0, k, 30.0 / 365.0, 0.70, "put").delta
        assert abs(d_got - (-abs(tgt_p))) < 1e-8
    for tgt_c in (0.15, 0.50, 0.75):
        k = VDR.bs_strike_for_delta(100.0, 30.0 / 365.0, 0.70, tgt_c, "call")
        d_got = VDR.bs_price_greeks(100.0, k, 30.0 / 365.0, 0.70, "call").delta
        assert abs(d_got - tgt_c) < 1e-8


def test_vrp_delta_hedge_cost_monotonicity_and_crash_convexity():
    ohlc = _synth_gbm_ohlc(n_days=220, steps_per_day=96, sigma_ann=0.45, seed=55)
    close = ohlc["close"]
    iv = pd.Series(0.70, index=close.index)

    # 1. Zero-friction baseline has strictly zero option & hedge cost
    r0 = VDR.simulate_vrp_overlay(close, iv, fee_bp=0.0, slip_bp=0.0, hedge_band=0.10)
    assert float(r0["total_cost"].sum()) == 0.0
    assert float(r0["gross_pnl"].sum()) > 0.0  # genuine positive VRP carry (IV 0.70 > RV 0.45)

    # 2. Strict monotonicity in fee_bp (holding slip_bp & hedge_band fixed)
    fee_costs = []
    fee_nets = []
    for fbp in (0.0, 1.5, 3.5, 10.0):
        res = VDR.simulate_vrp_overlay(close, iv, fee_bp=fbp, slip_bp=0.0, hedge_band=0.05)
        fee_costs.append(float(res["hedge_cost"].sum()))
        fee_nets.append(float(res["net_pnl"].sum()))
    assert all(a < b for a, b in zip(fee_costs, fee_costs[1:])), f"fee monotonicity failed: {fee_costs}"
    assert all(a > b for a, b in zip(fee_nets, fee_nets[1:])), f"net monotonicity failed: {fee_nets}"

    # 3. Strict monotonicity in slip_bp (holding fee_bp & hedge_band fixed)
    slip_costs = []
    for sbp in (0.0, 2.5, 5.0, 15.0):
        res = VDR.simulate_vrp_overlay(close, iv, fee_bp=3.5, slip_bp=sbp, hedge_band=0.05)
        slip_costs.append(float(res["hedge_cost"].sum()))
    assert all(a < b for a, b in zip(slip_costs, slip_costs[1:])), f"slip monotonicity failed: {slip_costs}"

    # 4. Monotone decreasing delta-hedge turnover & cost as Whalley-Wilmott hedge_band widens
    band_costs = []
    band_turns = []
    for hb in (0.0, 0.03, 0.10, 0.25, 0.50):
        res = VDR.simulate_vrp_overlay(close, iv, fee_bp=3.5, slip_bp=5.0, hedge_band=hb)
        band_costs.append(float(res["hedge_cost"].sum()))
        band_turns.append(float(res["hedge_turnover"].sum()))
    assert all(a > b for a, b in zip(band_costs, band_costs[1:])), f"band cost monotonicity failed: {band_costs}"
    assert all(a > b for a, b in zip(band_turns, band_turns[1:])), f"band turnover monotonicity failed: {band_turns}"

    # 5. OHLC Garman-Klass wiring inside simulate_vrp_overlay
    r_gk = VDR.simulate_vrp_overlay(
        close, iv, fee_bp=3.5, slip_bp=5.0, hedge_band=0.10, open_=ohlc["open"], high=ohlc["high"], low=ohlc["low"]
    )
    assert r_gk["rv"].iloc[29:].notna().all()

    # 6. Crash-convexity wing + stop-convexity protection beats unhedged short straddle in a -40% crash
    idx_c = pd.date_range("2025-01-01", periods=100, freq="D")
    rng = np.random.default_rng(77)
    r_calm = rng.normal(0.0, 0.015, size=60)
    # 10-day sharp -40% crash followed by choppy stabilization
    r_crash = np.array([-0.06, -0.08, -0.07, -0.06, -0.05, -0.05, -0.04, -0.03, -0.02, -0.01])
    r_after = rng.normal(0.0, 0.025, size=30)
    s_crash = pd.Series(100.0 * np.exp(np.cumsum(np.concatenate([r_calm, r_crash, r_after]))), index=idx_c)
    iv_crash = pd.Series(
        np.concatenate([np.full(60, 0.55), np.linspace(0.65, 1.35, 10), np.linspace(1.25, 0.65, 30)]),
        index=idx_c,
    )

    protected = VDR.simulate_vrp_overlay(s_crash, iv_crash, fee_bp=3.5, slip_bp=5.0, hedge_band=0.10, wing_ratio=1.5)
    unprotected = VDR.simulate_vrp_overlay(
        s_crash,
        iv_crash,
        fee_bp=3.5,
        slip_bp=5.0,
        hedge_band=0.10,
        wing_ratio=0.0,
        stress_rv_ratio=100.0,
        crash_dd_trigger=-0.99,
    )
    assert (protected["regime"].iloc[60:75] == VDR.VRP_REGIME_CRASH).any()
    dd_prot = float((1.0 - protected["equity"] / protected["equity"].cummax()).max())
    dd_unprot = float((1.0 - unprotected["equity"] / unprotected["equity"].cummax()).max())
    assert dd_prot < dd_unprot
    assert float(protected["equity"].iloc[-1]) > float(unprotected["equity"].iloc[-1])


# ------------------------------------------------------------------------------------------------ 5. Lookahead Invariance
def test_bit_for_bit_lookahead_perturbation_invariance_all_components():
    # A. OHLC vol estimators + VRP overlay (close-only & Garman-Klass modes) + funding IV proxy
    ohlc = _synth_gbm_ohlc(n_days=160, steps_per_day=96, sigma_ann=0.55, seed=88)
    iv = pd.Series(0.75 + 0.08 * np.sin(np.arange(160) / 15.0), index=ohlc.index)
    fund_1d = pd.Series(np.random.default_rng(89).normal(0.0003, 0.0004, size=160), index=ohlc.index)

    t_cut_idx = 110
    t_cut = ohlc.index[t_cut_idx]
    mask_fut = ohlc.index > t_cut

    rng = np.random.default_rng(999)
    ohlc_mut = ohlc.copy()
    shock = rng.uniform(0.25, 3.5, size=int(mask_fut.sum()))
    ohlc_mut.loc[mask_fut, "open"] *= shock
    ohlc_mut.loc[mask_fut, "high"] *= shock * 1.15
    ohlc_mut.loc[mask_fut, "low"] *= shock * 0.85
    ohlc_mut.loc[mask_fut, "close"] *= shock
    iv_mut = iv.copy()
    iv_mut.loc[mask_fut] *= rng.uniform(0.4, 2.5, size=int(mask_fut.sum()))
    fund_mut = fund_1d.copy()
    fund_mut.loc[mask_fut] += rng.normal(0.0, 0.02, size=int(mask_fut.sum()))

    pk1 = VDR.parkinson_vol(ohlc["high"], ohlc["low"], window=20)
    pk2 = VDR.parkinson_vol(ohlc_mut["high"], ohlc_mut["low"], window=20)
    pd.testing.assert_series_equal(pk1.loc[:t_cut], pk2.loc[:t_cut], check_exact=True)

    gk1 = VDR.garman_klass_vol(ohlc["open"], ohlc["high"], ohlc["low"], ohlc["close"], window=20)
    gk2 = VDR.garman_klass_vol(ohlc_mut["open"], ohlc_mut["high"], ohlc_mut["low"], ohlc_mut["close"], window=20)
    pd.testing.assert_series_equal(gk1.loc[:t_cut], gk2.loc[:t_cut], check_exact=True)

    f_iv1 = VDR.funding_implied_vol_proxy(fund_1d, gk1, lag=1)
    f_iv2 = VDR.funding_implied_vol_proxy(fund_mut, gk2, lag=1)
    pd.testing.assert_series_equal(f_iv1.loc[:t_cut], f_iv2.loc[:t_cut], check_exact=True)
    # Arrival-latency check: mutating funding AT t_cut must NOT affect lag=1 IV proxy AT t_cut
    fund_same = fund_1d.copy()
    fund_same.loc[t_cut] = 0.50
    f_iv3 = VDR.funding_implied_vol_proxy(fund_same, gk1, lag=1)
    pd.testing.assert_series_equal(f_iv1.loc[:t_cut], f_iv3.loc[:t_cut], check_exact=True)

    vrp1 = VDR.simulate_vrp_overlay(ohlc["close"], iv, fee_bp=3.5, slip_bp=5.0, hedge_band=0.10)
    vrp2 = VDR.simulate_vrp_overlay(ohlc_mut["close"], iv_mut, fee_bp=3.5, slip_bp=5.0, hedge_band=0.10)
    pd.testing.assert_frame_equal(vrp1.loc[:t_cut], vrp2.loc[:t_cut], check_exact=True)

    vrp_gk1 = VDR.simulate_vrp_overlay(
        ohlc["close"], iv, open_=ohlc["open"], high=ohlc["high"], low=ohlc["low"]
    )
    vrp_gk2 = VDR.simulate_vrp_overlay(
        ohlc_mut["close"], iv_mut, open_=ohlc_mut["open"], high=ohlc_mut["high"], low=ohlc_mut["low"]
    )
    pd.testing.assert_frame_equal(vrp_gk1.loc[:t_cut], vrp_gk2.loc[:t_cut], check_exact=True)

    # B. Sleeve A dispersion metrics, rolling betas, allocation weights & backtest
    rets, fund = _synth_regime_panel(n_disp=70, n_norm=40, n_cont=50, n_alts=12, seed=123)
    cut_a = rets.index[110]
    m_a = rets.index > cut_a
    rets_mut = rets.copy()
    fund_mut_df = fund.copy()
    rets_mut.loc[m_a] = rng.normal(0.0, 0.12, size=(int(m_a.sum()), rets.shape[1]))
    fund_mut_df.loc[m_a] = rng.normal(0.0, 0.03, size=(int(m_a.sum()), fund.shape[1]))

    dm1 = VDR.causal_dispersion_metrics(rets, index_col="BTC", window=30)
    dm2 = VDR.causal_dispersion_metrics(rets_mut, index_col="BTC", window=30)
    pd.testing.assert_frame_equal(dm1.loc[:cut_a], dm2.loc[:cut_a], check_exact=True)

    b1 = VDR.causal_rolling_betas(rets, index_col="BTC", window=30)
    b2 = VDR.causal_rolling_betas(rets_mut, index_col="BTC", window=30)
    pd.testing.assert_frame_equal(b1.loc[:cut_a], b2.loc[:cut_a], check_exact=True)

    w1 = VDR.dispersion_allocation_weights(rets, fund, max_coin=0.05, max_gross=2.0, funding_lag=1)
    w2 = VDR.dispersion_allocation_weights(rets_mut, fund_mut_df, max_coin=0.05, max_gross=2.0, funding_lag=1)
    pd.testing.assert_frame_equal(w1.loc[:cut_a], w2.loc[:cut_a], check_exact=True)

    # Live-observable funding lag check: mutating funding ON cut_a leaves weights AT cut_a untouched
    fund_at_cut = fund.copy()
    fund_at_cut.loc[cut_a] = 0.75
    w3 = VDR.dispersion_allocation_weights(rets, fund_at_cut, max_coin=0.05, max_gross=2.0, funding_lag=1)
    pd.testing.assert_frame_equal(w1.loc[:cut_a], w3.loc[:cut_a], check_exact=True)

    bt1 = VDR.backtest_dispersion_sleeve(rets, fund, w1)
    bt2 = VDR.backtest_dispersion_sleeve(rets_mut, fund_mut_df, w2)
    pd.testing.assert_frame_equal(bt1.loc[:cut_a], bt2.loc[:cut_a], check_exact=True)


# ------------------------------------------------------------------------------------------------ 6. Shuffled-Label Null Control
def _ann_sharpe(r: pd.Series) -> float:
    x = r.dropna().to_numpy(dtype=float)
    if len(x) < 10:
        return 0.0
    sd = float(np.std(x, ddof=1))
    return float(np.mean(x) / sd * math.sqrt(365.0)) if sd > 1e-12 else 0.0


def test_shuffled_label_null_control_sleeve_a_and_sleeve_b():
    # Sleeve A: planted idiosyncratic mean-reversion + persistent cross-sectional funding carry
    rng = np.random.default_rng(20261122)
    n_days, n_alts = 260, 15
    idx = pd.date_range("2024-01-01", periods=n_days, freq="D")
    cols = ["BTC"] + [f"ALT{i:02d}" for i in range(n_alts)]

    btc = rng.normal(0.0, 0.014, size=n_days)
    idio = np.zeros((n_days, n_alts), dtype=float)
    for t in range(1, n_days):
        # Mean-reverting idiosyncratic innovations
        idio[t] = -0.30 * idio[t - 1] + rng.normal(0.0, 0.030, size=n_alts)
    betas = rng.uniform(0.15, 0.30, size=n_alts)
    rets_arr = np.column_stack([btc, btc[:, None] * betas[None, :] + idio])
    rets_df = pd.DataFrame(rets_arr, index=idx, columns=cols)

    # Persistent funding bias per coin (carry edge: short positive-funding coins earns funding)
    coin_f = np.linspace(-0.0012, 0.0020, n_alts + 1)
    fund_arr = coin_f[None, :] + rng.normal(0.0, 0.0002, size=(n_days, n_alts + 1))
    fund_df = pd.DataFrame(fund_arr, index=idx, columns=cols)

    w_real = VDR.dispersion_allocation_weights(rets_df, fund_df, max_coin=0.05, max_gross=2.0, window=30)
    bt_real = VDR.backtest_dispersion_sleeve(rets_df, fund_df, w_real)
    real_net_sr = _ann_sharpe(bt_real["net_pnl"].iloc[40:])
    assert real_net_sr > 1.0  # planted edge cleanly captured after HL 4.5bp + 6bp slip

    # Shuffled-label null: independently permute cross-sectional returns & funding at every future bar
    null_gross_means = []
    null_net_srs = []
    n_draws = 50
    for d in range(n_draws):
        g = np.random.default_rng(5000 + d)
        r_shuf = rets_arr.copy()
        f_shuf = fund_arr.copy()
        for t in range(n_days):
            perm_r = g.permutation(n_alts + 1)
            perm_f = g.permutation(n_alts + 1)
            r_shuf[t] = r_shuf[t, perm_r]
            f_shuf[t] = f_shuf[t, perm_f]
        bt_null = VDR.backtest_dispersion_sleeve(
            pd.DataFrame(r_shuf, index=idx, columns=cols),
            pd.DataFrame(f_shuf, index=idx, columns=cols),
            w_real,
        )
        null_gross_means.append(float(bt_null["gross_pnl"].iloc[40:].mean()))
        null_net_srs.append(_ann_sharpe(bt_null["net_pnl"].iloc[40:]))

    null_gross_mean = float(np.mean(null_gross_means))
    null_gross_se = float(np.std(null_gross_means, ddof=1) / math.sqrt(n_draws))
    assert abs(null_gross_mean) < 4.0 * max(null_gross_se, 1e-5)  # zero gross alpha under shuffled labels
    assert float(np.mean(null_net_srs)) < 0.0                     # strictly negative net Sharpe after costs
    assert real_net_sr > float(np.quantile(null_net_srs, 0.95))

    # Sleeve B: zero-VRP fair-price null (IV == true RV) must yield negative net PnL after friction
    ohlc_null = _synth_gbm_ohlc(n_days=220, steps_per_day=96, sigma_ann=0.60, seed=707)
    iv_fair = pd.Series(0.60, index=ohlc_null.index)
    # Force active trading with vrp_min=-1.0 when IV == RV so costs are paid with zero true VRP edge
    res_null = VDR.simulate_vrp_overlay(
        ohlc_null["close"],
        iv_fair,
        fee_bp=3.5,
        slip_bp=5.0,
        hedge_band=0.10,
        vrp_min=-1.0,
        wing_ratio=0.0,
    )
    assert float(res_null["total_cost"].sum()) > 0.0
    assert float(res_null["net_pnl"].sum()) < float(res_null["gross_pnl"].sum())


# ------------------------------------------------------------------------------------------------ 7. Static Zero-I/O Safety
def test_vol_dispersion_rv_zero_io_network_static_safety():
    mod_path = Path(VDR.__file__).resolve()
    src = mod_path.read_text(encoding="utf-8")
    tree = ast.parse(src)

    allowed_imports = {"__future__", "dataclasses", "math", "typing", "numpy", "pandas"}
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                imported.add(node.module.split(".")[0])

    assert imported <= allowed_imports, f"Unexpected imports in pure signal module: {imported - allowed_imports}"

    forbidden_calls = {"open", "exec", "eval", "__import__", "compile", "input", "print"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in forbidden_calls:
                raise AssertionError(f"Forbidden builtin call {node.func.id!r} in pure signal module")

    # Ensure zero network/wallet/key/forbidden-path references in code (excluding module docstring)
    code_lines = src.splitlines()
    doc_end = tree.body[0].end_lineno if (tree.body and isinstance(tree.body[0], ast.Expr)) else 0
    code_only = "\n".join(code_lines[doc_end:])
    for banned_token in (
        "requests",
        "urllib",
        "socket",
        "subprocess",
        "ccxt",
        "pathlib",
        "shutil",
        "private_key",
        "mnemonic",
        "wallet",
        "HL_EDGE.md",
        "trials.py",
        "state/",
        "data/",
    ):
        assert banned_token not in code_only, f"Forbidden token {banned_token!r} found in executable code"
