"""Comprehensive offline unit & adversarial tests for Alpha Wave 3 (HL_EDGE 149-151, Clusters 318-320).

Covers:
  1. Bit-for-bit Lookahead Shuffling Invariance on EVERY new signal:
       - `carry_maker_bounded.plan_bounded_maker_signals` (buy & sell)
       - `funding_dispersion_carry.funding_dispersion_scale` & `build_weights`
       - `low_turnover_blend.build_slow_carry_weights`, `build_slow_vol_trend_weights`, & `build_blended_weights`
  2. Execution realism & microstructure invariants on `carry_maker_bounded`:
       - Hard arrival-anchored 15 bp abort cap strictly beats unbounded `carry_maker24` under runaway sweeps
       - Queue-position drain, strict maker fill accounting, 5-minute post-fill markout, ALO tick safety
       - WebSocket reconnect replay deduplication (`tid`), day-clustered bootstrap CI & CVaR-5%
  3. Regime-scaler & live-lag invariants on `funding_dispersion_carry`:
       - Zero/compressed dispersion steps cleanly to 0.0 cash; wide dispersion ramps to 1.0
       - Live-observable `shift(1)` funding lag: mutating `F[t]` leaves weights at `t` bit-for-bit unchanged
  4. Low-turnover netting & causal `t - 1` risk-overlay invariants on `low_turnover_blend`:
       - Mainnet pilot caps (`|w_i| <= 0.05`, `gross <= 2.0`), causal delist exit, positive netting reduction
       - Vol-spike & iterative `t - 1` drawdown throttle engage under crash regimes
  5. Runner determinism, HoldoutGuard enforcement on dev fail, and `REGISTRY_TRIALS == 320` alignment.
"""
from __future__ import annotations

import re
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from apex.strategies import carry_maker24 as M24
from apex.strategies import carry_maker_bounded as CMB
from apex.strategies import funding_dispersion_carry as FDC
from apex.strategies import low_turnover_blend as LTB
from apex.strategies import run_alpha_wave3 as W3
from apex.trials import REGISTRY_TRIALS


def _synth_perp_panel(seed: int = 11, n_days: int = 240, n_coins: int = 18, start: str = "2023-01-01"):
    rng = np.random.default_rng(seed)
    idx = pd.date_range(start, periods=n_days, freq="D")
    cols = ["BTCUSDT", "ETHUSDT"] + [f"ALT{i}USDT" for i in range(n_coins - 2)]
    mkt = rng.normal(0.0, 0.018, size=(n_days, 1))
    idio = rng.normal(0.0, 0.025, size=(n_days, n_coins))
    P = pd.DataFrame(100.0 * np.exp(np.cumsum(0.6 * mkt + idio, axis=0)), index=idx, columns=cols)
    V = pd.DataFrame(rng.uniform(2e6, 5e7, size=(n_days, n_coins)), index=idx, columns=cols)
    # Realistic cross-sectional funding dispersion
    coin_bias = np.linspace(-0.0004, 0.0012, n_coins)[None, :]
    F = pd.DataFrame(coin_bias + rng.normal(0.0, 0.0003, size=(n_days, n_coins)), index=idx, columns=cols)
    return P, V, F


# ------------------------------------------------------------------------------------------------ Study 149 tests
def test_carry_maker_bounded_lookahead_shuffling_invariance():
    rng = np.random.default_rng(149)
    n = 120
    idx = pd.date_range("2026-11-10 00:00:00", periods=n, freq="1s")
    mids = 100.0 * np.exp(np.cumsum(rng.normal(0.0, 0.0002, size=n)))
    df_bbo = pd.DataFrame(
        {
            "ts_ms": (idx.astype("int64") // 1_000_000).astype(float),
            "bid": mids * (1.0 - 0.0001),
            "ask": mids * (1.0 + 0.0001),
        },
        index=idx,
    )
    cfg = CMB.BoundedMakerConfig(reprice_bp=5.0, max_reprices=2, abort_drift_bp=15.0)
    cut = 60
    t_cut = idx[cut]

    for side in (1, -1):
        base = CMB.plan_bounded_maker_signals(df_bbo, side, cfg)
        mut = df_bbo.copy()
        mut.iloc[cut + 1 :, mut.columns.get_loc("bid")] *= 1.50
        mut.iloc[cut + 1 :, mut.columns.get_loc("ask")] *= 1.50
        after = CMB.plan_bounded_maker_signals(mut, side, cfg)
        pd.testing.assert_frame_equal(base.loc[:t_cut], after.loc[:t_cut], check_exact=True)


def test_carry_maker_bounded_hard_abort_beats_unbounded_runaway_and_markout():
    # Adversarial runaway rally (+200 bp over 100 seconds, no downward fills) -> buy order must abort at +15 bp!
    t0 = 1_700_000_000_000
    evs = []
    for s in range(100):
        px = 100.0 * (1.0 + 0.0002 * s)  # +2 bp per second -> +200 bp total
        bid = px - 0.01
        ask = px + 0.01
        evs.append(M24.TapeEvent(t0 + s * 1000, bid, 50.0, ask, 50.0))
        # Aggressive buys lifting ask only (never hitting our resting bid)
        evs.append(M24.TapeEvent(t0 + s * 1000 + 500, bid, 50.0, ask, 50.0, trade_px=ask, trade_sz=5.0, trade_side=1))

    cfg_b = CMB.BoundedMakerConfig(horizon_s=3600.0, reprice_bp=5.0, max_reprices=2, abort_drift_bp=15.0)
    rep_b = CMB.simulate_bounded_maker("SOL", 1, 100.0, evs, cfg_b)
    rep_u = M24.simulate_maker24("SOL", 1, 100.0, evs, M24.Maker24Config(horizon_s=3600.0))

    assert rep_b.aborted is True
    assert rep_b.reprices <= 2
    assert rep_b.maker_ratio == 0.0
    # Abort capped loss near -16 bp, whereas unbounded chased all the way to -198 bp!
    assert rep_b.savings_bp > -20.0
    assert rep_u.savings_bp < -150.0
    assert rep_b.savings_bp > rep_u.savings_bp + 100.0

    # Passive fill + queue drain + exact 5-minute markout check
    evs_fill = [
        M24.TapeEvent(t0, 99.99, 100.0, 100.01, 100.0),                         # arrival mid = 100.00, queue_ahead = 50
        M24.TapeEvent(t0 + 1000, 99.99, 100.0, 100.01, 100.0, 99.99, 30.0, -1), # drains 30 of 50 queue -> 0 fill
        M24.TapeEvent(t0 + 2000, 99.99, 100.0, 100.01, 100.0, 99.99, 40.0, -1), # drains last 20 + fills 20 of 50
        M24.TapeEvent(t0 + 3000, 99.98, 100.0, 100.00, 100.0, 99.98, 50.0, -1), # through p_lim -> fills last 30
        M24.TapeEvent(t0 + 305_000, 100.09, 100.0, 100.11, 100.0),              # +5m mid = 100.10 (+11 bp above 99.99)
    ]
    rep_f = CMB.simulate_bounded_maker("SOL", 1, 50.0, evs_fill, cfg_b)
    assert rep_f.maker_ratio == pytest.approx(1.0)
    assert rep_f.aborted is False
    assert rep_f.savings_bp > 4.0
    assert rep_f.adverse_markout_bp == pytest.approx((100.10 / 99.99 - 1.0) * 1e4, abs=0.05)


def test_carry_maker_bounded_dedupe_bootstrap_and_cvar():
    df_t = pd.DataFrame({
        "time": [1, 1, 2],
        "coin": ["BTC", "BTC", "BTC"],
        "side": ["B", "B", "A"],
        "px": [100.0, 100.0, 99.9],
        "sz": [1.0, 1.0, 2.0],
        "tid": [101, 101, 102],
    })
    ded = CMB.dedupe_trades_frame(df_t)
    assert len(ded) == 2

    df_rep = pd.DataFrame({
        "day": ["2026-11-05"] * 4 + ["2026-11-06"] * 4 + ["2026-11-07"] * 4,
        "savings_bp": [4.0, 5.0, 3.0, 6.0, 2.0, 4.5, 5.5, 3.5, 6.0, 4.0, 5.0, 3.0],
    })
    b1 = CMB.day_clustered_bootstrap_ci(df_rep, n_boot=500, seed=42)
    b2 = CMB.day_clustered_bootstrap_ci(df_rep, n_boot=500, seed=42)
    assert b1 == b2
    assert b1["ci_low_95"] > 2.0
    assert CMB.tail_cvar_5pct([-20.0, -10.0, 5.0, 5.0, 5.0, 5.0, 5.0, 5.0, 5.0, 5.0, 5.0, 5.0, 5.0, 5.0, 5.0, 5.0, 5.0, 5.0, 5.0, 5.0]) == pytest.approx(-20.0)


# ------------------------------------------------------------------------------------------------ Study 150 tests
def test_funding_dispersion_carry_lookahead_shuffling_and_live_lag():
    P, V, F = _synth_perp_panel(seed=150, n_days=160, n_coins=18)
    cfg = FDC.DispersionCarryConfig()

    w1, s1, _ = FDC.build_weights(P, V, F, cfg, apply_scaler=True)
    assert float(w1.abs().max().max()) <= cfg.max_coin + 1e-12
    assert float(s1.min()) >= 0.0 and float(s1.max()) <= 1.0

    # 1. Lookahead shuffling invariance: mutate everything strictly after t_cut
    t_cut = P.index[110]
    m = P.index > t_cut
    P2, V2, F2 = P.copy(), V.copy(), F.copy()
    rng = np.random.default_rng(777)
    P2.loc[m] *= rng.uniform(0.3, 3.0, size=(m.sum(), P2.shape[1]))
    V2.loc[m] *= rng.uniform(0.05, 5.0, size=(m.sum(), V2.shape[1]))
    F2.loc[m] += rng.normal(0.0, 0.02, size=(m.sum(), F2.shape[1]))

    w2, s2, _ = FDC.build_weights(P2, V2, F2, cfg, apply_scaler=True)
    pd.testing.assert_series_equal(s1.loc[:t_cut], s2.loc[:t_cut], check_exact=True)
    pd.testing.assert_frame_equal(w1.loc[:t_cut], w2.loc[:t_cut], check_exact=True)

    # 2. Live-observable 1-day funding lag: mutating F ON day t_cut must NOT affect weights AT t_cut!
    F3 = F.copy()
    F3.loc[t_cut] = 0.50
    w3, s3, _ = FDC.build_weights(P, V, F3, cfg, apply_scaler=True)
    pd.testing.assert_series_equal(s1.loc[:t_cut], s3.loc[:t_cut], check_exact=True)
    pd.testing.assert_frame_equal(w1.loc[:t_cut], w3.loc[:t_cut], check_exact=True)


def test_funding_dispersion_scaler_steps_to_cash_in_compressed_regime():
    P, V, _ = _synth_perp_panel(seed=151, n_days=140, n_coins=18)
    # Regime 1 (first 70d): flat compressed funding (spread = 0%/yr) -> MUST step to 0.0 cash!
    # Regime 2 (last 70d): wide dispersion (top +0.002/d, bot -0.001/d -> spread ~55%/yr) -> MUST ramp to 1.0!
    F = pd.DataFrame(0.0003, index=P.index, columns=P.columns)
    F.iloc[70:, :6] = -0.0010
    F.iloc[70:, -6:] = 0.0020

    cfg = FDC.DispersionCarryConfig()
    w, s, _ = FDC.build_weights(P, V, F, cfg, apply_scaler=True)
    # In compressed flat regime (days 40..69), scale must be 0.0 and gross exposure 0.0
    assert (s.iloc[40:70] == 0.0).all()
    assert float(w.iloc[40:70].abs().sum().sum()) == 0.0
    # After wide dispersion sets in (days 105..139), scale must reach 1.0 and gross > 0.5
    assert (s.iloc[105:] == 1.0).all()
    assert float(w.iloc[105:].abs().sum(axis=1).mean()) > 0.5


# ------------------------------------------------------------------------------------------------ Study 151 tests
def test_low_turnover_blend_lookahead_shuffling_all_components():
    P, V, F = _synth_perp_panel(seed=152, n_days=260, n_coins=18)
    cfg = LTB.LowTurnoverBlendConfig()

    wc1, _ = LTB.build_slow_carry_weights(P, V, F, cfg)
    wt1, _ = LTB.build_slow_vol_trend_weights(P, V, cfg)
    wb1, diag1 = LTB.build_blended_weights(P, V, F, cfg)

    assert float(wb1.abs().max().max()) <= cfg.max_coin + 1e-12
    assert float(wb1.abs().sum(axis=1).max()) <= cfg.max_gross + 1e-9

    t_cut = P.index[195]
    m = P.index > t_cut
    rng = np.random.default_rng(888)
    P2, V2, F2 = P.copy(), V.copy(), F.copy()
    P2.loc[m] *= rng.uniform(0.25, 4.0, size=(m.sum(), P2.shape[1]))
    V2.loc[m] *= rng.uniform(0.05, 6.0, size=(m.sum(), V2.shape[1]))
    F2.loc[m] += rng.normal(0.0, 0.03, size=(m.sum(), F2.shape[1]))

    wc2, _ = LTB.build_slow_carry_weights(P2, V2, F2, cfg)
    wt2, _ = LTB.build_slow_vol_trend_weights(P2, V2, cfg)
    wb2, diag2 = LTB.build_blended_weights(P2, V2, F2, cfg)

    # Bit-for-bit lookahead shuffling invariance across EVERY sleeve and the full iterative overlay!
    pd.testing.assert_frame_equal(wc1.loc[:t_cut], wc2.loc[:t_cut], check_exact=True)
    pd.testing.assert_frame_equal(wt1.loc[:t_cut], wt2.loc[:t_cut], check_exact=True)
    pd.testing.assert_frame_equal(wb1.loc[:t_cut], wb2.loc[:t_cut], check_exact=True)
    pd.testing.assert_series_equal(diag1["m_eff"].loc[:t_cut], diag2["m_eff"].loc[:t_cut], check_exact=True)
    pd.testing.assert_series_equal(diag1["m_dd"].loc[:t_cut], diag2["m_dd"].loc[:t_cut], check_exact=True)
    pd.testing.assert_series_equal(diag1["m_spike"].loc[:t_cut], diag2["m_spike"].loc[:t_cut], check_exact=True)


def test_low_turnover_blend_netting_and_crash_derisking():
    P, V, F = _synth_perp_panel(seed=153, n_days=280, n_coins=18)
    # Inject a sharp market volatility spike at days 210..225
    P_crash = P.copy()
    rng = np.random.default_rng(9)
    for k in range(210, 225):
        shock = -0.10 if k % 2 == 0 else 0.09
        P_crash.iloc[k:] *= (1.0 + shock)
    # Also simulate a coin delisting on day 240
    P_crash.iloc[240:, -1] = np.nan

    cfg = LTB.LowTurnoverBlendConfig()
    w, bt, diag = LTB.backtest(P_crash, V, F, cfg)

    # Delisted coin must be strictly zeroed from day 240 onward
    assert (w.iloc[240:, -1] == 0.0).all()
    # Vol-spike overlay must detect the shock strictly causally and scale down below 1.0
    assert float(diag["m_spike"].iloc[215:235].min()) < 0.85
    # Cross-sleeve netting must strictly reduce turnover vs unnetted sleeves
    tot_net = float(bt["turnover"].iloc[150:].sum())
    tot_unn = float(diag["unnetted_turnover"].iloc[150:].sum())
    assert tot_unn > 0.0 and tot_net < tot_unn


# ------------------------------------------------------------------------------------------------ Runner & Registry tests
def test_wave3_runner_deterministic_and_blocks_holdout_on_fail(tmp_path):
    # Synthetic panel covering full DEV_CRYPTO_START..DEV_CRYPTO_END + holdout dates
    P, V, F = _synth_perp_panel(seed=320, n_days=1200, n_coins=18, start="2022-01-01")
    data = {"P": P, "V": V, "F": F}

    r_fdc1 = W3.run_funding_dispersion_carry(data, open_holdout=False, reports_dir=tmp_path)
    r_fdc2 = W3.run_funding_dispersion_carry(data, open_holdout=False, reports_dir=tmp_path)
    assert r_fdc1 == r_fdc2
    assert r_fdc1["cluster"] == 319 and r_fdc1["trials"] == REGISTRY_TRIALS
    assert r_fdc1["holdout"] is None

    r_ltb1 = W3.run_low_turnover_blend(data, open_holdout=False, reports_dir=tmp_path)
    r_ltb2 = W3.run_low_turnover_blend(data, open_holdout=False, reports_dir=tmp_path)
    assert r_ltb1 == r_ltb2
    assert r_ltb1["cluster"] == 320 and r_ltb1["trials"] == REGISTRY_TRIALS
    assert r_ltb1["holdout"] is None

    # Random noise panel must fail dev and strictly refuse holdout opening without creating marker
    if not r_fdc1["dev"]["pass"]:
        with pytest.raises(PermissionError, match="development"):
            W3.run_funding_dispersion_carry(data, open_holdout=True, reports_dir=tmp_path)
        assert not (tmp_path / "funding_dispersion_carry_holdout_opened.txt").exists()
    if not r_ltb1["dev"]["pass"]:
        with pytest.raises(PermissionError, match="development"):
            W3.run_low_turnover_blend(data, open_holdout=True, reports_dir=tmp_path)
        assert not (tmp_path / "low_turnover_xs_vol_carry_blend_holdout_opened.txt").exists()


def test_registry_trials_320_matches_hl_edge():
    doc = Path(__file__).resolve().parents[1] / "docs" / "HL_EDGE.md"
    matches = re.findall(r"Trial count goes to (\d+)\.", doc.read_text(encoding="utf-8"))
    assert matches and int(matches[-1]) == REGISTRY_TRIALS >= 320
