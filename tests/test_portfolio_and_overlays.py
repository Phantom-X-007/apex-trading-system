"""Deterministic verification suite for Sprint 2:
- `apex/strategies/regime_overlays.py` (absorption_ratio_gate, matched_vol_scaler, apply_no_trade_band, event_long_blacklist)
- `apex/strategies/orthogonal_factors.py` (2-factor causal residuals, RMOM+ILV sleeve, lookahead invariance)
- `apex/strategies/portfolio_blender.py` (cross-sleeve risk-parity netting, NW HAC t, DSR, CSCV PBO, purged WF, stress destruction)
"""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from apex.strategies import assert_no_lookahead
from apex.strategies import funding_persistence as FP
from apex.strategies import orthogonal_factors as OF
from apex.strategies import portfolio_blender as PB
from apex.strategies import regime_overlays as RO


def _panel(n_days: int = 160, n_coins: int = 14, seed: int = 20261121):
    rng = np.random.default_rng(seed)
    dates = pd.date_range("2025-01-01", periods=n_days, freq="D")
    coins = ["BTC", "ETH"] + [f"ALT{i}" for i in range(n_coins - 2)]
    f_btc = rng.normal(0.0, 0.025, size=n_days)
    f_eth = 0.8 * f_btc + rng.normal(0.0, 0.015, size=n_days)
    rets = np.zeros((n_days, n_coins), dtype=float)
    rets[:, 0] = f_btc
    rets[:, 1] = f_eth
    for j in range(2, n_coins):
        b1 = rng.uniform(0.5, 1.5)
        b2 = rng.uniform(-0.3, 0.7)
        alpha = (j - n_coins / 2.0) * 0.0004
        rets[:, j] = b1 * f_btc + b2 * f_eth + alpha + rng.normal(0.0, 0.02, size=n_days)
    P = pd.DataFrame(100.0 * np.exp(np.cumsum(rets, axis=0)), index=dates, columns=coins)
    V = pd.DataFrame(rng.uniform(2e6, 5e7, size=(n_days, n_coins)), index=dates, columns=coins)
    F = pd.DataFrame(
        np.linspace(-0.0006, 0.0010, n_coins) + rng.normal(0.0, 0.0002, size=(n_days, n_coins)),
        index=dates, columns=coins,
    )
    return P, V, F


# ------------------------------------------------------------------------------------------------ Regime Overlays
def test_overlays_lookahead_invariance_and_core_contracts():
    P, _, _ = _panel(n_days=140, n_coins=10)
    rng = np.random.default_rng(5)
    raw_w = pd.DataFrame(rng.uniform(-0.05, 0.05, size=P.shape), index=P.index, columns=P.columns)

    # 1. Absorption ratio gate: strictly causal & never alters long legs
    assert_no_lookahead(
        lambda df: RO.absorption_ratio_gate(raw_w, df, ar_window=30, pct_window=90, pct_min_periods=20),
        P, cutoff_idx=100,
    )
    gated = RO.absorption_ratio_gate(raw_w, P, ar_window=30, pct_window=90, pct_min_periods=20)
    assert ((gated >= 0) | (raw_w < 0)).all().all()
    assert ((gated == raw_w) | (raw_w <= 0)).all().all()

    # 2. Matched vol scaler: strictly causal & mean near 1.0 (fixes C249 exposure drift)
    ret_s = pd.Series(rng.normal(0.0, 0.015, size=200), index=pd.date_range("2025-01-01", periods=200, freq="D"))
    assert_no_lookahead(
        lambda df: RO.matched_vol_scaler(df["r"], norm_window=90, norm_min_periods=20).to_frame(),
        pd.DataFrame({"r": ret_s}), cutoff_idx=140,
    )
    sc = RO.matched_vol_scaler(ret_s, norm_window=90, norm_min_periods=20)
    assert 0.80 <= float(sc.iloc[50:].mean()) <= 1.25

    # 3. No-trade band: cuts turnover strictly, always honors exact 0.0 exits & max_coin breaches
    banded = RO.apply_no_trade_band(raw_w, band=0.02, max_coin=0.05)
    assert banded.diff().abs().sum().sum() < raw_w.diff().abs().sum().sum()
    w_exit = raw_w.copy()
    w_exit.iloc[50, 0] = 0.0
    banded_exit = RO.apply_no_trade_band(w_exit, band=0.05)
    assert banded_exit.iloc[50, 0] == 0.0, "no-trade band must never trap an exact exit to 0"

    # 4. Event long blacklist: suspends ONLY long legs for 14 days, leaves shorts untouched
    flags = pd.DataFrame(False, index=P.index, columns=P.columns)
    flags.iloc[40, 2] = True
    w_const = pd.DataFrame(0.04, index=P.index, columns=P.columns)
    w_const.iloc[:, 3] = -0.04
    flags.iloc[40, 3] = True
    bl = RO.event_long_blacklist(w_const, flags, suspend_days=14)
    assert (bl.iloc[40:54, 2] == 0.0).all()
    assert bl.iloc[54, 2] == 0.04
    assert (bl.iloc[40:54, 3] == -0.04).all(), "blacklist must never zero short legs"


# ------------------------------------------------------------------------------------------------ Orthogonal Factors (Strategy 6)
def test_orthogonal_factors_causality_beta_stripping_and_caps():
    P, V, F = _panel(n_days=140, n_coins=12)
    cfg = OF.OrthogonalConfig(beta_window=40, beta_min_periods=15, top_n=12, use_absorption_gate=False)

    # Lookahead shuffling test: mutating prices/volume strictly after day 90 changes nothing <= day 90
    base = OF.build_orthogonal_weights(P, V, cfg)
    P2, V2 = P.copy(deep=True), V.copy(deep=True)
    P2.iloc[91:] *= 2.3
    V2.iloc[91:] *= 0.2
    after = OF.build_orthogonal_weights(P2, V2, cfg)
    pd.testing.assert_frame_equal(base.iloc[:91], after.iloc[:91], check_exact=True)

    # Exact cap invariants: max_coin <= 5%, factor coins BTC/ETH excluded, net caps hold
    assert (base.abs().max().max()) <= cfg.max_coin + 1e-9
    assert (base["BTC"] == 0.0).all() and (base["ETH"] == 0.0).all()
    assert (base.sum(axis=1).abs().max()) <= cfg.max_net_dollar + 1e-9

    bt = OF.backtest_orthogonal(P, V, F, cfg)
    assert bt["cost"].sum() > 0


# ------------------------------------------------------------------------------------------------ Portfolio Blender & Validation
def test_portfolio_blender_causality_and_netting_turnover_synergy():
    P, V, F = _panel(n_days=130, n_coins=12)
    w_fir = FP.build_weights(P, V, F, FP.FIRConfig(top_n=12))
    bt_fir = FP.backtest(P, V, F, FP.FIRConfig(top_n=12))

    w_orth = OF.build_orthogonal_weights(P, V, OF.OrthogonalConfig(beta_window=40, beta_min_periods=15, top_n=12, use_absorption_gate=False))
    bt_orth = OF.backtest_orthogonal(P, V, F, OF.OrthogonalConfig(beta_window=40, beta_min_periods=15, top_n=12, use_absorption_gate=False))

    sleeves_w = {"fir_carry": w_fir, "orth_factors": w_orth}
    sleeves_r = {"fir_carry": bt_fir["net"], "orth_factors": bt_orth["net"]}
    cfg = PB.BlendConfig(vol_window=30, vol_min_periods=15)

    # 1. Causality: mutating sleeve returns & weights after cutoff leaves netted book <= cutoff bit-for-bit identical
    w_net, alloc = PB.blend_sleeves(sleeves_w, sleeves_r, cfg)
    cutoff = 85
    sw2 = {k: df.copy(deep=True) for k, df in sleeves_w.items()}
    sr2 = {k: s.copy(deep=True) for k, s in sleeves_r.items()}
    for k in sw2:
        sw2[k].iloc[cutoff + 1 :] *= -1.0
        sr2[k].iloc[cutoff + 1 :] += 0.25
    w_net2, alloc2 = PB.blend_sleeves(sw2, sr2, cfg)
    pd.testing.assert_frame_equal(w_net.iloc[: cutoff + 1], w_net2.iloc[: cutoff + 1], check_exact=True)
    pd.testing.assert_frame_equal(alloc.iloc[: cutoff + 1], alloc2.iloc[: cutoff + 1], check_exact=True)

    # 2. Netting synergy: netted portfolio MUST have strictly lower turnover than sum of unnetted sleeves!
    bt_blend, synergy = PB.backtest_blended(P, V, F, sleeves_w, sleeves_r, cfg)
    assert synergy["turnover_reduction_pct"] > 0.0, f"expected netting to cut turnover: {synergy}"
    assert (w_net.abs().max().max()) <= cfg.max_coin + 1e-9
    assert (bt_blend["gross"].max()) <= cfg.max_gross + 1e-6


def test_statistical_validators_nw_hac_dsr_pbo_purged_wf_and_stress_destruction():
    rng = np.random.default_rng(2026)
    # 1. Newey-West HAC t-stat must be strictly smaller than naive iid t-stat under positive autocorrelation
    eps = rng.normal(0.002, 0.01, size=300)
    ac = pd.Series(eps).rolling(5, min_periods=1).mean().to_numpy()
    iid_t = float(ac.mean()) / (float(ac.std(ddof=1)) / np.sqrt(len(ac)))
    nw_t = PB.newey_west_tstat(ac, lags=7)
    assert nw_t < iid_t, f"NW t ({nw_t}) should be smaller than iid t ({iid_t}) under autocorrelation"

    # 2. DSR strictly drops as trial count grows from 1 -> 310
    r_pos = rng.normal(0.0012, 0.01, size=365)
    _, psr1, dsr1 = PB.psr_and_dsr(r_pos, n_trials=1)
    _, psr310, dsr310 = PB.psr_and_dsr(r_pos, n_trials=310)
    assert psr1 == psr310 and dsr310 < dsr1

    # 3. CSCV PBO: pure random noise variants have PBO ~0.4-0.6; genuine edge beats noise
    noise_df = pd.DataFrame(rng.normal(0.0, 0.01, size=(160, 8)), columns=[f"v{i}" for i in range(8)])
    pbo_noise = PB.cscv_pbo(noise_df, n_blocks=8)
    assert 0.2 <= pbo_noise <= 0.8
    edge_df = noise_df.copy()
    edge_df["v0"] += 0.005  # strong true edge
    assert PB.cscv_pbo(edge_df, n_blocks=8) < 0.15

    # 4. Purged & Embargoed Walk-Forward: strictly zero overlap + exact embargo gap
    splits = PB.purged_walk_forward_splits(200, train_bars=80, test_bars=30, embargo_bars=7)
    assert len(splits) >= 3
    for tr, te in splits:
        assert te.start - tr.stop == 7
        assert set(tr).isdisjoint(set(te))

    # 5. Stress destruction matrix runs all 4 adversarial regimes deterministically
    P, V, F = _panel(n_days=90, n_coins=10)
    w = FP.build_weights(P, V, F, FP.FIRConfig(top_n=10))
    stress = PB.stress_destroy(w, P, V, F)
    assert set(stress.keys()) == {"baseline", "double_cost", "one_bar_delay", "crash_2022_corr1"}
    assert stress["double_cost"]["ann_return"] < stress["baseline"]["ann_return"]
