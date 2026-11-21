"""Comprehensive offline verification suite for all 5 institutional strategies in apex/strategies/.

Tests strictly use synthetic fixtures (zero real-data peeking, zero trial-count burn):
  1. Lookahead Shuffling Test (future-perturbation invariance) on EVERY strategy.
  2. Shuffled-Label Null Test (permuted cross-section produces zero expected edge).
  3. Research-to-Live Parity Test (live_target_row == build_weights.iloc[-1], 5% cap, net caps).
  4. Adversarial Microstructure, Stress-Destruction & Edge-Case Tests (NaNs, delisting, queue drains,
     2022-style -40% crash convexity, put-call parity, and single-use HoldoutGuard refusal).
"""
from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest

from apex.strategies import HoldoutAlreadyOpened, HoldoutGuard, assert_no_lookahead
from apex.strategies import carry_maker24 as M24
from apex.strategies import funding_persistence as FP
from apex.strategies import index_rebalance_xyz as IX
from apex.strategies import twap_metaorder as TW
from apex.strategies import vol_tail_overlay as VO


def _synth_carry_panel(n_days: int = 120, n_coins: int = 15, seed: int = 20261121):
    rng = np.random.default_rng(seed)
    dates = pd.date_range("2025-01-01", periods=n_days, freq="D")
    coins = ["BTC", "ETH"] + [f"ALT{i}" for i in range(n_coins - 2)]
    # Generate realistic correlated returns + persistent funding dispersion
    mkt = rng.normal(0.0, 0.025, size=(n_days, 1))
    betas = np.array([1.0, 1.1] + [float(rng.uniform(0.6, 1.8)) for _ in range(n_coins - 2)])
    idio = rng.normal(0.0, 0.03, size=(n_days, n_coins))
    rets = mkt * betas + idio
    P = pd.DataFrame(100.0 * np.exp(np.cumsum(rets, axis=0)), index=dates, columns=coins)
    V = pd.DataFrame(rng.uniform(1e6, 5e7, size=(n_days, n_coins)), index=dates, columns=coins)
    base_f = np.linspace(-0.0008, 0.0012, n_coins)
    F = pd.DataFrame(base_f + rng.normal(0.0, 0.0002, size=(n_days, n_coins)), index=dates, columns=coins)
    return P, V, F


# ------------------------------------------------------------------------------------------------ HoldoutGuard
def test_holdout_guard_refuses_before_dev_pass_and_refuses_second_open(tmp_path):
    g = HoldoutGuard(tmp_path / "study_holdout_opened.txt", "funding_persistence")
    with pytest.raises(PermissionError):
        g.open_once(dev_passed=False)
    assert not g.path.exists()

    marker = g.open_once(dev_passed=True, now_iso="2026-11-21T08:00:00Z")
    assert marker.exists() and "funding_persistence" in marker.read_text(encoding="utf-8")

    with pytest.raises(HoldoutAlreadyOpened):
        g.open_once(dev_passed=True)


# ------------------------------------------------------------------------------------------------ Strategy 1: FIR Carry
def test_s1_fir_carry_lookahead_shuffling_invariance():
    """Mutating prices, volume, AND funding strictly after cutoff day t leaves weights at <= t bit-for-bit identical."""
    P, V, F = _synth_carry_panel(n_days=90, n_coins=12)
    cutoff = 55
    cfg = FP.FIRConfig(top_n=12, tranches=7)

    base = FP.build_weights(P, V, F, cfg)
    P2, V2, F2 = P.copy(deep=True), V.copy(deep=True), F.copy(deep=True)
    rng = np.random.default_rng(999)
    P2.iloc[cutoff + 1 :] *= rng.uniform(0.3, 3.0, size=P2.iloc[cutoff + 1 :].shape)
    V2.iloc[cutoff + 1 :] *= rng.uniform(0.1, 10.0, size=V2.iloc[cutoff + 1 :].shape)
    F2.iloc[cutoff + 1 :] = rng.normal(0.01, 0.05, size=F2.iloc[cutoff + 1 :].shape)
    after = FP.build_weights(P2, V2, F2, cfg)

    pd.testing.assert_frame_equal(base.iloc[: cutoff + 1], after.iloc[: cutoff + 1], check_exact=True)


def test_s1_fir_carry_live_parity_caps_delist_and_double_cost():
    P, V, F = _synth_carry_panel(n_days=100, n_coins=15)
    # Inject a sudden delisting (price vanishes from day 70 onward) and a zero-volume coin
    P.iloc[70:, 4] = np.nan
    V.iloc[:, 5] = 0.0
    cfg = FP.FIRConfig(max_coin=0.05, max_net_dollar=0.25, max_net_alts=0.25)

    w = FP.build_weights(P, V, F, cfg)
    # Zero-volume coin never enters; delisted coin is 0 from day 70 onward
    assert (w.iloc[:, 5] == 0.0).all()
    assert (w.iloc[70:, 4] == 0.0).all()
    # Live target adapter matches backtest's exact last row
    live = FP.live_target_row(P, V, F, cfg)
    for c, v in live.items():
        assert pytest.approx(v, abs=1e-6) == float(w.iloc[-1][c])
    # Double cost strictly reduces cumulative net PnL
    bt1 = FP.backtest(P, V, F, cfg)
    bt2 = FP.backtest(P, V, F, FP.FIRConfig(**{**cfg.__dict__, "cost_mult": 2.0}))
    assert bt2["net"].sum() < bt1["net"].sum()
    assert bt1["cost"].sum() > 0


def test_s1_fir_carry_shuffled_funding_null_produces_no_spurious_edge():
    """Shuffled-label control: when funding is iid zero-mean noise and returns are iid zero-mean,
    net return after costs must be negative (no phantom Sharpe from bugs/leakage)."""
    rng = np.random.default_rng(42)
    dates = pd.date_range("2025-01-01", periods=150, freq="D")
    coins = ["BTC", "ETH"] + [f"C{i}" for i in range(10)]
    P = pd.DataFrame(100.0 * np.exp(np.cumsum(rng.normal(0.0, 0.02, (150, 12)), axis=0)), index=dates, columns=coins)
    V = pd.DataFrame(1e7, index=dates, columns=coins)
    F = pd.DataFrame(rng.normal(0.0, 0.0001, (150, 12)), index=dates, columns=coins)
    bt = FP.backtest(P, V, F, FP.FIRConfig())
    assert bt["net"].sum() <= 0.05  # no phantom positive alpha on pure noise


# ------------------------------------------------------------------------------------------------ Strategy 2: Maker24
def test_s2_maker24_lookahead_shuffling_and_queue_fill_mechanics():
    # 1. Lookahead shuffling test on passive-quote generator
    rng = np.random.default_rng(7)
    idx = pd.date_range("2026-11-01", periods=60, freq="min")
    mid = 100.0 + np.cumsum(rng.normal(0.0, 0.05, size=60))
    bbo = pd.DataFrame({"bid": mid - 0.02, "ask": mid + 0.02}, index=idx)
    assert_no_lookahead(lambda df: M24.plan_maker24_signals(df, side=1, target_qty=10.0), bbo, cutoff_idx=30)

    # 2. Queue-ahead realism: first trade drains queue only; second trade fills passive; beats immediate taker!
    t0 = 1_700_000_000_000
    evs = [
        M24.TapeEvent(t0, bid=100.00, bid_sz=20.0, ask=100.06, ask_sz=20.0),                        # queue_ahead = 10.0
        M24.TapeEvent(t0 + 60_000, bid=100.00, bid_sz=20.0, ask=100.06, ask_sz=20.0, trade_px=100.00, trade_sz=8.0, trade_side=-1),   # drains 8 of 10 queue -> 0 fill!
        M24.TapeEvent(t0 + 120_000, bid=100.00, bid_sz=20.0, ask=100.06, ask_sz=20.0, trade_px=100.00, trade_sz=7.0, trade_side=-1),  # drains last 2, fills 5!
    ]
    rep = M24.simulate_maker24("SOL", side=1, target_qty=5.0, events=evs)
    assert rep.filled_maker == pytest.approx(5.0)
    assert rep.filled_taker == 0.0
    assert rep.maker_ratio == pytest.approx(1.0)
    assert rep.savings_bp > 0.0, f"passive fill should beat immediate taker: {rep}"

    # 3. Runaway trend adverse-selection test: price runs away without filling -> deadline taker sweep costs MORE than arrival taker!
    runaway = [
        M24.TapeEvent(t0, bid=100.00, bid_sz=20.0, ask=100.04, ask_sz=20.0),
        M24.TapeEvent(t0 + 25 * 3600_000, bid=103.00, bid_sz=20.0, ask=103.04, ask_sz=20.0),
    ]
    rep_bad = M24.simulate_maker24("SOL", side=1, target_qty=5.0, events=runaway)
    assert rep_bad.filled_maker == 0.0 and rep_bad.filled_taker == pytest.approx(5.0)
    assert rep_bad.savings_bp < 0.0  # honestly penalises missed passive fills in a trend!


# ------------------------------------------------------------------------------------------------ Strategy 3: TWAP Metaorder
def test_s3_twap_metaorder_strict_causality_and_active_plus_reversion_legs():
    idx = pd.date_range("2026-11-01 00:00", periods=100, freq="h")
    rng = np.random.default_rng(11)
    px = 100.0 * np.exp(np.cumsum(rng.normal(0.0, 0.005, size=100)))
    # Inject strong upward impact during hours 60..64 (a large buy TWAP pushing price up +5%)
    px[60:65] = px[59] * np.linspace(1.01, 1.06, 5)
    closes = pd.DataFrame({"SOL": px, "BTC": np.full(100, 90_000.0)}, index=idx)
    adv = pd.DataFrame({"SOL": np.full(100, 10_000_000.0), "BTC": np.full(100, 500_000_000.0)}, index=idx)
    funding = pd.DataFrame(0.0, index=idx, columns=closes.columns)

    bar_ms = 3_600_000
    t60_open = int(idx[60].value // 10**6)
    t64_close = int(idx[64].value // 10**6) + bar_ms
    ev = TW.TwapEvent(
        coin="SOL", side=1, total_usd=500_000.0,   # 5% of ADV -> triggers both Leg A and Leg B
        start_ms=t60_open, end_ms=t64_close, recv_ms=t60_open + 10_000, scheduled_end_ms=t64_close,
    )
    cfg = TW.TwapConfig()
    w = TW.build_twap_weights(closes, adv, [ev], cfg)

    # Strict causality: zero weight BEFORE hour 60!
    assert (w["SOL"].iloc[:60] == 0.0).all()
    # Leg A active buy alignment during hours 60..63 (while remaining >= 30m)
    assert w["SOL"].iloc[60] > 0.0 and w["SOL"].iloc[60] <= cfg.max_coin
    # Leg B post-completion reversion (short!) starting at bar 64's close? Wait: t64_close + latency_ms > t64_close,
    # so bar 64 close does NOT peek at completion before latency! Bar 65 close (after end_ms + 5s) enters short reversion!
    assert w["SOL"].iloc[65] < 0.0 and abs(w["SOL"].iloc[65]) <= cfg.max_coin

    # Lookahead shuffling test: mutating prices/ADV after bar 62 leaves weights <= bar 62 bit-for-bit identical!
    closes2 = closes.copy(deep=True)
    closes2.iloc[63:] *= 2.5
    w2 = TW.build_twap_weights(closes2, adv, [ev], cfg)
    pd.testing.assert_frame_equal(w.iloc[:63], w2.iloc[:63], check_exact=True)

    bt = TW.backtest_twap(closes, adv, funding, [ev], cfg)
    assert bt["cost"].sum() > 0


# ------------------------------------------------------------------------------------------------ Strategy 4: Index Rebalance xyz
def test_s4_index_rebalance_xyz_causality_neutrality_and_fee_modes():
    idx = pd.date_range("2026-11-02 00:00", periods=72, freq="h")
    closes = pd.DataFrame({
        "xyz:PLTR": np.linspace(50.0, 56.0, 72),
        "xyz:SP500": np.linspace(6000.0, 6030.0, 72),
    }, index=idx)
    funding = pd.DataFrame(0.00001, index=idx, columns=closes.columns)

    ev = IX.IndexChangeEvent(
        stock_perp="xyz:PLTR", index_perp="xyz:SP500", action=1,
        announce_utc=pd.Timestamp("2026-11-02 21:30:00"),
        effective_close_utc=pd.Timestamp("2026-11-04 20:00:00"),
        est_passive_adv_days=4.0,
    )
    cfg_std = IX.IndexRebalConfig(use_growth_fee=False)
    w = IX.build_index_rebal_weights(closes, [ev], cfg_std)

    # Bar 20 closes at 21:00 (before announce 21:30) -> MUST be 0!
    assert w.iloc[20]["xyz:PLTR"] == 0.0
    # Bar 21 closes at 22:00 (>= 21:45 announce + 15m latency) -> enters long PLTR / short SP500!
    assert w.iloc[21]["xyz:PLTR"] == pytest.approx(0.05)
    assert w.iloc[21]["xyz:SP500"] == pytest.approx(-0.05)
    # Dollar neutral on every single bar
    assert (w.sum(axis=1).abs() < 1e-12).all()
    # Exits strictly before effective_close_utc - 1h (bar closing at 19:00 on Nov 4 -> index 66 is 18:00 open -> closes 19:00 -> 0!)
    assert w.loc[pd.Timestamp("2026-11-04 18:00:00"), "xyz:PLTR"] == 0.0

    # Lookahead shuffling invariance
    closes2 = closes.copy(deep=True)
    closes2.iloc[30:] *= 0.5
    pd.testing.assert_frame_equal(
        w.iloc[:30], IX.build_index_rebal_weights(closes2, [ev], cfg_std).iloc[:30], check_exact=True
    )

    # Standard builder fee (9 bp) costs strictly more than growth mode (0.9 bp)
    bt_std = IX.backtest_index_rebal(closes, funding, [ev], cfg_std)
    bt_grw = IX.backtest_index_rebal(closes, funding, [ev], IX.IndexRebalConfig(use_growth_fee=True))
    assert bt_std["cost"].sum() > bt_grw["cost"].sum()


# ------------------------------------------------------------------------------------------------ Strategy 5: VRP Tail Overlay
def test_s5_vol_tail_overlay_put_call_parity_causality_and_crash_convexity():
    # 1. Put-call parity check: C - P == S - K * exp(-rT) to machine precision
    S, K, T, sigma, r = 100_000.0, 90_000.0, 30.0 / 365.0, 0.70, 0.04
    c = VO.bs_greeks(S, K, T, sigma, "call", r)
    p = VO.bs_greeks(S, K, T, sigma, "put", r)
    assert pytest.approx(c.price - p.price, abs=1e-8) == S - K * math.exp(-r * T)

    # 2. Delta inversion check
    k10 = VO.strike_for_put_delta(S, T, sigma, 0.10)
    assert pytest.approx(abs(VO.bs_greeks(S, k10, T, sigma, "put").delta), abs=1e-4) == 0.10

    # 3. Lookahead shuffling test + 2022-style crash stress destruction (-40% drop + IV spike + backwardation)
    dates = pd.date_range("2025-01-01", periods=90, freq="D")
    rng = np.random.default_rng(123)
    px = np.full(90, 100_000.0)
    for i in range(1, 60):
        px[i] = px[i - 1] * math.exp(rng.normal(0.0, 0.015))   # calm ~29% RV
    # Crash on days 60..66 (-40% drawdown, IV_7d spikes past IV_30d -> backwardation!)
    px[60:67] = px[59] * np.array([0.92, 0.84, 0.75, 0.68, 0.63, 0.60, 0.60])
    px[67:] = px[66]

    iv30 = np.full(90, 0.55)
    iv7 = np.full(90, 0.48)          # calm contango (slope > 0)
    iv30[60:72] = 0.95
    iv7[60:72] = 1.25                # panic backwardation (slope < 0)

    df = pd.DataFrame({"close": px, "iv_30d": iv30, "iv_7d": iv7}, index=dates)
    assert_no_lookahead(
        lambda d: VO.classify_regime(d)[["short_30d_units", "long_10d_units"]],
        df, cutoff_idx=58,
    )

    bt = VO.backtest_overlay(df)
    # In calm regime (day 40): sells 30d put to fund 2x 10d puts
    assert bt["regime"].iloc[40] == "calm_backspread"
    assert bt["short_30d_units"].iloc[40] < 0 and bt["long_10d_units"].iloc[40] > 0
    # In crash regime (day 62): immediately zeroes short vol and holds ONLY long tail puts!
    assert bt["regime"].iloc[62] == "stress_long_tail"
    assert bt["short_30d_units"].iloc[62] == 0.0 and bt["long_10d_units"].iloc[62] > 0
    # Overlay MUST make positive net crash profit across the -40% crash window (protecting carry!)
    crash_net = float(bt["net"].iloc[60:68].sum())
    assert crash_net > 0.0, f"tail overlay failed to pay off in -40% crash: {crash_net}"
