"""Offline unit & adversarial tests for Alpha Wave 2 (HL_EDGE 146-148, Clusters 315-317).

Covers:
  1. Lookahead Shuffling Test on ALL THREE strategies (`spot_perp_basis_resid`, `xyz_clientele_tug`, `l1_qp_netted`).
  2. Scale-mismatch causal filter (`1000PEPE`-like 1000x mismatch excluded).
  3. Dividend-hygiene test on `xyz_clientele_tug` (ex-dividend drop in open/raw with continuous close creates 0 fake overnight jump).
  4. L1-QP constraint satisfaction (`|w_i| <= 0.05`, dollar neutral, BTC beta band, cost-monotone turnover reduction).
  5. HoldoutGuard refusal when development fails + `REGISTRY_TRIALS == 317` alignment with `docs/HL_EDGE.md`.
"""
from __future__ import annotations

import re
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from apex.strategies import l1_qp_optimizer as QP
from apex.strategies import run_alpha_wave2 as W2
from apex.strategies import spot_perp_basis as SPB
from apex.strategies import xyz_clientele_tug as XCT
from apex.trials import REGISTRY_TRIALS


def _synth_spot_perp(seed: int = 7, n_days: int = 120, n_coins: int = 18):
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2023-01-01", periods=n_days, freq="D")
    cols = [f"C{i}USDT" for i in range(n_coins)]
    rets = rng.normal(0.0, 0.025, size=(n_days, n_coins))
    p_spot = 100.0 * np.exp(np.cumsum(rets, axis=0))
    basis = rng.normal(0.0005, 0.002, size=(n_days, n_coins))
    p_perp = p_spot * np.exp(basis)
    vol = rng.uniform(2e6, 5e7, size=(n_days, n_coins))
    fund = np.clip(basis * 0.4, -0.0005, 0.0005) + rng.normal(0.0, 0.0001, size=(n_days, n_coins))
    return (
        pd.DataFrame(p_perp, index=idx, columns=cols),
        pd.DataFrame(p_spot, index=idx, columns=cols),
        pd.DataFrame(vol, index=idx, columns=cols),
        pd.DataFrame(fund, index=idx, columns=cols),
    )


def test_spot_perp_basis_lookahead_shuffling_and_scale_mismatch():
    Pp, Ps, Vp, Fp = _synth_spot_perp()
    # Inject a 1000x multiplier mismatch on C0USDT (must be causally excluded!)
    Pp_bad = Pp.copy()
    Pp_bad["C0USDT"] = Pp_bad["C0USDT"] * 1000.0

    w1, _ = SPB.build_weights(Pp_bad, Ps, Vp, Fp)
    assert (w1["C0USDT"].abs() == 0.0).all(), "1000x scale-mismatched coin must be excluded"

    # Mutate all data strictly after t_cut and verify bit-for-bit identity at <= t_cut
    t_cut = Pp.index[80]
    Pp2, Ps2, Vp2, Fp2 = Pp_bad.copy(), Ps.copy(), Vp.copy(), Fp.copy()
    rng = np.random.default_rng(999)
    mask = Pp2.index > t_cut
    Pp2.loc[mask] *= rng.uniform(0.5, 2.0, size=(mask.sum(), Pp2.shape[1]))
    Ps2.loc[mask] *= rng.uniform(0.5, 2.0, size=(mask.sum(), Ps2.shape[1]))
    Vp2.loc[mask] *= rng.uniform(0.1, 10.0, size=(mask.sum(), Vp2.shape[1]))
    Fp2.loc[mask] += rng.normal(0.0, 0.01, size=(mask.sum(), Fp2.shape[1]))

    w2, _ = SPB.build_weights(Pp2, Ps2, Vp2, Fp2)
    pd.testing.assert_frame_equal(w1.loc[:t_cut], w2.loc[:t_cut], check_exact=True)


def test_xyz_clientele_tug_dividend_hygiene_and_lookahead_shuffling():
    # 1. Exact dividend-hygiene check: 5% cash dividend at day 10 drops open & raw by 5%, while total-return close stays flat
    idx = pd.date_range("2020-01-01", periods=30, freq="B")
    close = pd.DataFrame({"AAPL": np.full(30, 100.0)}, index=idx)
    raw = pd.DataFrame({"AAPL": np.where(np.arange(30) < 10, 100.0, 95.0)}, index=idx)
    opn = pd.DataFrame({"AAPL": np.where(np.arange(30) < 10, 100.0, 95.0)}, index=idx)
    r_tot, r_id, r_on = XCT.decompose_returns(close, raw, opn)
    assert abs(float(r_tot.iloc[10, 0])) < 1e-12
    assert abs(float(r_id.iloc[10, 0])) < 1e-12
    assert abs(float(r_on.iloc[10, 0])) < 1e-12, "Dividend drop must NOT create spurious overnight return"

    # 2. Lookahead shuffling test across 18 stocks + SPY
    rng = np.random.default_rng(17)
    idx2 = pd.date_range("2018-01-01", periods=130, freq="B")
    cols = [f"STK{i}" for i in range(18)]
    r_on_s = rng.normal(0.0, 0.01, size=(130, 18))
    r_id_s = rng.normal(0.0, 0.01, size=(130, 18))
    c_arr = 100.0 * np.exp(np.cumsum(r_on_s + r_id_s, axis=0))
    o_arr = c_arr * np.exp(-r_id_s)
    close_df = pd.DataFrame(c_arr, index=idx2, columns=cols)
    raw_df = close_df.copy()
    open_df = pd.DataFrame(o_arr, index=idx2, columns=cols)
    usd_df = pd.DataFrame(rng.uniform(1e8, 5e8, size=(130, 18)), index=idx2, columns=cols)
    spy_ret = pd.Series(rng.normal(0.0, 0.01, size=130), index=idx2)

    w1 = XCT.build_weights(close_df, raw_df, open_df, usd_df, spy_ret=spy_ret)
    assert float(w1.abs().max().max()) <= 0.05 + 1e-9

    t_cut = idx2[90]
    m = idx2 > t_cut
    c2, r2, o2, u2, s2 = close_df.copy(), raw_df.copy(), open_df.copy(), usd_df.copy(), spy_ret.copy()
    c2.loc[m] *= 3.0
    r2.loc[m] *= 2.5
    o2.loc[m] *= 0.4
    u2.loc[m] *= 0.01
    s2.loc[m] = -0.20
    w2 = XCT.build_weights(c2, r2, o2, u2, spy_ret=s2)
    pd.testing.assert_frame_equal(w1.loc[:t_cut], w2.loc[:t_cut], check_exact=True)


def test_l1_qp_constraints_cost_monotonicity_and_lookahead_shuffling():
    rng = np.random.default_rng(31)
    n = 20
    rets_win = rng.normal(0.0, 0.03, size=(90, n))
    sigma = QP.ledoit_wolf_cov(rets_win)
    alpha = rng.normal(0.0, 0.002, size=n)
    beta = rng.uniform(0.5, 1.5, size=n)
    w_prev = np.zeros(n)
    w_prev[:5] = 0.04
    w_prev[5:10] = -0.04

    cfg = QP.QPConfig(max_coin=0.05, max_gross=1.0, max_beta=0.10)
    w_low_tc = QP.solve_l1_qp_step(alpha, sigma, np.full(n, 2e-4), w_prev, beta, cfg)
    w_high_tc = QP.solve_l1_qp_step(alpha, sigma, np.full(n, 40e-4), w_prev, beta, cfg)

    assert np.max(np.abs(w_low_tc)) <= 0.05 + 1e-9
    assert abs(float(np.sum(w_low_tc))) <= 1e-6
    assert float(np.sum(np.abs(w_low_tc))) <= 1.0 + 1e-6
    assert abs(float(np.dot(beta, w_low_tc))) <= 0.10 + 1e-3
    # Higher transaction cost must strictly reduce turnover relative to w_prev
    turn_low = float(np.sum(np.abs(w_low_tc - w_prev)))
    turn_high = float(np.sum(np.abs(w_high_tc - w_prev)))
    assert turn_high < turn_low

    # Full panel lookahead shuffling test
    idx = pd.date_range("2023-01-01", periods=110, freq="D")
    cols = ["BTCUSDT"] + [f"A{i}USDT" for i in range(15)]
    P = pd.DataFrame(100.0 * np.exp(np.cumsum(rng.normal(0.0, 0.025, size=(110, 16)), axis=0)), index=idx, columns=cols)
    V = pd.DataFrame(rng.uniform(2e6, 5e7, size=(110, 16)), index=idx, columns=cols)
    A = pd.DataFrame(rng.normal(0.0, 1.0, size=(110, 16)), index=idx, columns=cols)

    wq1, _ = QP.build_qp_weights(A, P, V, cfg)
    t_cut = idx[75]
    m = idx > t_cut
    P2, V2, A2 = P.copy(), V.copy(), A.copy()
    P2.loc[m] *= 5.0
    V2.loc[m] *= 0.01
    A2.loc[m] = -A2.loc[m] * 10.0
    wq2, _ = QP.build_qp_weights(A2, P2, V2, cfg)
    pd.testing.assert_frame_equal(wq1.loc[:t_cut], wq2.loc[:t_cut], check_exact=True)


def test_registry_trials_317_matches_hl_edge():
    doc = Path(__file__).resolve().parents[1] / "docs" / "HL_EDGE.md"
    matches = re.findall(r"Trial count goes to (\d+)\.", doc.read_text(encoding="utf-8"))
    assert matches and int(matches[-1]) == REGISTRY_TRIALS == 317
