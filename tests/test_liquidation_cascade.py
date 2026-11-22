"""Offline unit & adversarial tests for the Liquidation Cascade & OI/Funding Reflexivity engine.

Covers:
  1. Regime classification accuracy across all 6 regimes on synthetic mechanical flush vs toxic crash.
  2. Hard toxicity veto blocking knife-catching when OI rises during a crash (and cancelling active rebounds).
  3. Spread normalization gate deferring rebound entry while cascade spreads are blown out.
  4. Strict per-coin (`max_coin=0.05`), gross (`max_gross=2.0`), and inverse-volatility sizing bounds.
  5. Realistic hourly funding settlement, dynamic cascade-widened slippage, 1-bar delay stress,
     causal delisting exit penalty, and exact 2x-cost monotonicity.
  6. Bit-for-bit lookahead perturbation invariance across state, signals, and backtest outputs.
  7. Shuffled-label null control (`label_shuffle` and `full_pipeline`) yielding near-zero/non-positive Sharpe.
  8. Static AST safety audit verifying zero I/O, zero network, zero wallet/key imports, and zero bfill.
"""
from __future__ import annotations

import ast
from pathlib import Path
from typing import Tuple

import numpy as np
import pandas as pd
import pytest

from apex.strategies import liquidation_cascade as LC


def _base_calm_panel(
    n_bars: int = 260,
    coins: Tuple[str, ...] = ("BTC", "ETH", "SOL", "DOGE", "AVAX"),
    seed: int = 2026,
    hourly_vol: float = 0.005,
) -> Tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """Generate a calm multi-coin synthetic hourly perp panel (base-unit OI, HL floor funding)."""
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2026-01-01 00:00:00", periods=n_bars, freq="1h")
    n_coins = len(coins)

    rets = rng.normal(0.0, hourly_vol, size=(n_bars, n_coins))
    close = pd.DataFrame(100.0 * np.exp(np.cumsum(rets, axis=0)), index=idx, columns=coins)

    # Stationary base-unit OI with small ~0.8% hourly noise
    oi_noise = rng.normal(0.0, 0.008, size=(n_bars, n_coins))
    oi_vals = np.empty((n_bars, n_coins), dtype=float)
    oi_vals[0] = 1000.0
    for t in range(1, n_bars):
        # Mean-reverting around 1000 so baseline stays calm
        oi_vals[t] = oi_vals[t - 1] * np.exp(oi_noise[t] - 0.15 * np.log(oi_vals[t - 1] / 1000.0))
    oi = pd.DataFrame(oi_vals, index=idx, columns=coins)

    # Calm funding near HL resting floor (1.25e-5 / h) with tiny noise
    funding = pd.DataFrame(
        LC.HL_FUNDING_FLOOR_1H + rng.normal(0.0, 2.0e-6, size=(n_bars, n_coins)),
        index=idx,
        columns=coins,
    )

    # Calm log-normal volume and 4 bp spreads
    volume = pd.DataFrame(
        1e6 * np.exp(rng.normal(0.0, 0.20, size=(n_bars, n_coins))),
        index=idx,
        columns=coins,
    )
    spread = pd.DataFrame(
        np.clip(4.0 + rng.normal(0.0, 0.4, size=(n_bars, n_coins)), 1.5, 8.0),
        index=idx,
        columns=coins,
    )
    return close, oi, funding, volume, spread


def _inject_crowding(
    close: pd.DataFrame,
    oi: pd.DataFrame,
    funding: pd.DataFrame,
    coin: str,
    start: int,
    end: int,
    *,
    side: int,
    oi_growth: float = 0.35,
    funding_target: float = 0.00035,
) -> None:
    """Inject a gradual leveraged crowding buildup (`side=+1` crowded long, `side=-1` crowded short)."""
    span = max(1, end - start)
    c_col = close.columns.get_loc(coin)
    o_col = oi.columns.get_loc(coin)
    f_col = funding.columns.get_loc(coin)
    oi_anchor = float(oi.iloc[start - 1, o_col])
    for k, t in enumerate(range(start, end)):
        frac = (k + 1) / float(span)
        oi.iloc[t, o_col] = oi_anchor * (1.0 + oi_growth * frac)
        funding.iloc[t, f_col] = side * funding_target * (0.4 + 0.6 * frac)
        # Mild price drift in the crowded direction (+0.15%/h, well below shock threshold)
        close.iloc[t:, c_col] *= 1.0 + side * 0.0015


def _inject_shock(
    close: pd.DataFrame,
    oi: pd.DataFrame,
    volume: pd.DataFrame,
    coin: str,
    t: int,
    *,
    price_ret: float,
    oi_ret: float,
    vol_mult: float = 8.0,
) -> None:
    """Inject a single-bar price + OI + volume shock keeping future paths continuous."""
    c_col = close.columns.get_loc(coin)
    o_col = oi.columns.get_loc(coin)
    v_col = volume.columns.get_loc(coin)
    close.iloc[t:, c_col] = close.iloc[t - 1, c_col] * (1.0 + price_ret) * (
        close.iloc[t:, c_col] / close.iloc[t, c_col]
    )
    oi.iloc[t:, o_col] = oi.iloc[t - 1, o_col] * (1.0 + oi_ret) * (
        oi.iloc[t:, o_col] / oi.iloc[t, o_col]
    )
    volume.iloc[t, v_col] = float(volume.iloc[t - 1, v_col]) * vol_mult


# -------------------------------------------------------------------------------------- 1. Regime classification
def test_regime_classification_synthetic_flush_vs_toxic_crash():
    coins = ("CALM", "LONG_FLUSH", "SHORT_SQZ", "TOXIC_CRASH", "TOXIC_BREAK")
    close, oi, funding, volume, _ = _base_calm_panel(n_bars=250, coins=coins, seed=101)

    # 1. LONG_FLUSH: crowded longs [180..200) -> mechanical liquidation flush at t=200 (price -6%, OI -20%, vol 8x)
    _inject_crowding(close, oi, funding, "LONG_FLUSH", 180, 200, side=1)
    _inject_shock(close, oi, volume, "LONG_FLUSH", 200, price_ret=-0.06, oi_ret=-0.20, vol_mult=8.0)

    # 2. SHORT_SQZ: crowded shorts [180..200) -> mechanical short squeeze at t=200 (price +6%, OI -20%, vol 8x)
    _inject_crowding(close, oi, funding, "SHORT_SQZ", 180, 200, side=-1)
    _inject_shock(close, oi, volume, "SHORT_SQZ", 200, price_ret=+0.06, oi_ret=-0.20, vol_mult=8.0)

    # 3. TOXIC_CRASH: crowded longs [180..200) -> informed crash at t=200 where OI RISES +15%
    _inject_crowding(close, oi, funding, "TOXIC_CRASH", 180, 200, side=1)
    _inject_shock(close, oi, volume, "TOXIC_CRASH", 200, price_ret=-0.06, oi_ret=+0.15, vol_mult=8.0)

    # 4. TOXIC_BREAK: crowded shorts [180..200) -> informed breakout at t=200 where OI RISES +15%
    _inject_crowding(close, oi, funding, "TOXIC_BREAK", 180, 200, side=-1)
    _inject_shock(close, oi, volume, "TOXIC_BREAK", 200, price_ret=+0.06, oi_ret=+0.15, vol_mult=8.0)

    sig = LC.cascade_signals(close, oi, funding, volume)

    # Every regime label must be one of the 6 canonical regimes
    observed_regimes = set(np.unique(sig.regimes.to_numpy()))
    assert observed_regimes.issubset(LC.VALID_REGIMES)

    # Calm coin stays NEUTRAL with zero weight around event window
    assert (sig.regimes["CALM"].iloc[185:210] == LC.REGIME_NEUTRAL).all()
    assert (sig.weights["CALM"].iloc[185:210] == 0.0).all()

    # Pre-flush crowding states detected accurately at t=198
    assert sig.regimes["LONG_FLUSH"].iloc[198] == LC.REGIME_CROWDED_LONG
    assert sig.weights["LONG_FLUSH"].iloc[198] < 0.0  # contrarian carry lean against crowded longs

    assert sig.regimes["SHORT_SQZ"].iloc[198] == LC.REGIME_CROWDED_SHORT
    assert sig.weights["SHORT_SQZ"].iloc[198] > 0.0   # contrarian carry lean against crowded shorts

    # Mechanical long liquidation flush -> LONG_FLUSH_REBOUND with positive weight
    assert sig.regimes["LONG_FLUSH"].iloc[200] == LC.REGIME_LONG_FLUSH_REBOUND
    assert sig.weights["LONG_FLUSH"].iloc[200] > 0.0
    assert not bool(sig.toxicity_veto["LONG_FLUSH"].iloc[200])
    # Decays over rebound_hold_bars (6) back to NEUTRAL at 206
    assert sig.weights["LONG_FLUSH"].iloc[201] > 0.0
    assert sig.weights["LONG_FLUSH"].iloc[201] < sig.weights["LONG_FLUSH"].iloc[200]
    assert sig.regimes["LONG_FLUSH"].iloc[206] == LC.REGIME_NEUTRAL

    # Mechanical short squeeze -> SHORT_SQUEEZE_FADE with negative weight
    assert sig.regimes["SHORT_SQZ"].iloc[200] == LC.REGIME_SHORT_SQUEEZE_FADE
    assert sig.weights["SHORT_SQZ"].iloc[200] < 0.0
    assert not bool(sig.toxicity_veto["SHORT_SQZ"].iloc[200])

    # Toxic informed crash -> TOXIC_CONTINUATION + veto + strictly 0.0 weight (NO knife-catching!)
    assert sig.regimes["TOXIC_CRASH"].iloc[200] == LC.REGIME_TOXIC_CONTINUATION
    assert bool(sig.toxicity_veto["TOXIC_CRASH"].iloc[200])
    assert sig.weights["TOXIC_CRASH"].iloc[200] == 0.0

    # Toxic informed breakout -> TOXIC_CONTINUATION + veto + strictly 0.0 weight (NO shorting breakout!)
    assert sig.regimes["TOXIC_BREAK"].iloc[200] == LC.REGIME_TOXIC_CONTINUATION
    assert bool(sig.toxicity_veto["TOXIC_BREAK"].iloc[200])
    assert sig.weights["TOXIC_BREAK"].iloc[200] == 0.0


# -------------------------------------------------------------------------------------- 2. Toxicity veto deep checks
def test_toxicity_veto_blocks_knife_catching_and_cancels_active_rebound():
    close, oi, funding, volume, _ = _base_calm_panel(n_bars=240, coins=("KNIFE", "SECOND_LEG"), seed=202)

    # KNIFE: multi-bar crash while OI keeps climbing every hour -> NEVER takes a positive weight
    _inject_crowding(close, oi, funding, "KNIFE", 175, 195, side=1)
    for t in (195, 196, 197, 198):
        _inject_shock(close, oi, volume, "KNIFE", t, price_ret=-0.04, oi_ret=+0.06, vol_mult=6.0)

    # SECOND_LEG: genuine flush at t=195, followed by toxic second-leg crash with rising OI at t=197
    _inject_crowding(close, oi, funding, "SECOND_LEG", 175, 195, side=1)
    _inject_shock(close, oi, volume, "SECOND_LEG", 195, price_ret=-0.06, oi_ret=-0.18, vol_mult=8.0)
    _inject_shock(close, oi, volume, "SECOND_LEG", 197, price_ret=-0.05, oi_ret=+0.10, vol_mult=7.0)

    sig = LC.cascade_signals(close, oi, funding, volume)

    # KNIFE must NEVER be long during the rising-OI crash window
    for t in (195, 196, 197, 198):
        assert sig.regimes["KNIFE"].iloc[t] == LC.REGIME_TOXIC_CONTINUATION
        assert bool(sig.toxicity_veto["KNIFE"].iloc[t])
        assert sig.weights["KNIFE"].iloc[t] == 0.0

    # SECOND_LEG enters rebound on t=195..196, then immediately kills rebound on t=197
    assert sig.regimes["SECOND_LEG"].iloc[195] == LC.REGIME_LONG_FLUSH_REBOUND
    assert sig.weights["SECOND_LEG"].iloc[195] > 0.0
    assert sig.weights["SECOND_LEG"].iloc[196] > 0.0
    assert sig.regimes["SECOND_LEG"].iloc[197] == LC.REGIME_TOXIC_CONTINUATION
    assert bool(sig.toxicity_veto["SECOND_LEG"].iloc[197])
    assert sig.weights["SECOND_LEG"].iloc[197] == 0.0
    # After the latch is cleared, t=198 does NOT revive the old rebound!
    assert sig.weights["SECOND_LEG"].iloc[198] == 0.0


# -------------------------------------------------------------------------------------- 3. Spread normalization gate
def test_spread_normalization_gate_defers_rebound_entry():
    close, oi, funding, volume, spread = _base_calm_panel(n_bars=230, coins=("SOL",), seed=303)
    _inject_crowding(close, oi, funding, "SOL", 175, 195, side=1)
    _inject_shock(close, oi, volume, "SOL", 195, price_ret=-0.06, oi_ret=-0.18, vol_mult=8.0)

    # Blow out top-of-book spread on bar 195 (60 bp = 15x normal), normalize at bar 196 (4 bp)
    spread.iloc[195, 0] = 60.0
    spread.iloc[196, 0] = 4.0

    sig = LC.cascade_signals(close, oi, funding, volume, spread_bp=spread)
    assert sig.regimes["SOL"].iloc[195] == LC.REGIME_LONG_FLUSH_REBOUND
    assert bool(sig.spread_veto["SOL"].iloc[195])
    assert sig.weights["SOL"].iloc[195] == 0.0  # refused to cross blown-out 60 bp spread

    # Once spread normalizes at bar 196 (inside rebound_hold_bars), rebound entry activates
    assert sig.regimes["SOL"].iloc[196] == LC.REGIME_LONG_FLUSH_REBOUND
    assert not bool(sig.spread_veto["SOL"].iloc[196])
    assert sig.weights["SOL"].iloc[196] > 0.0


# -------------------------------------------------------------------------------------- 4. Caps & inverse-vol sizing
def test_position_and_gross_caps_and_inverse_vol_scaling():
    # 90 coins -> uncapped gross exceeds 2.0x, must strictly rescale to <= 2.0x gross and <= 0.05 per coin!
    n_coins = 90
    coins = tuple(f"C{i:02d}" for i in range(n_coins))
    close, oi, funding, volume, _ = _base_calm_panel(n_bars=220, coins=coins, seed=404, hourly_vol=0.0025)

    # Make the second half of coins higher-volatility than the first half
    rng = np.random.default_rng(405)
    idx = close.index
    for j in range(60, n_coins):
        r_hi = rng.normal(0.0, 0.018, size=len(idx))
        close.iloc[:, j] = 100.0 * np.exp(np.cumsum(r_hi))

    # Simultaneous crowding + flush across ALL 90 coins at bar 195
    for coin in coins:
        _inject_crowding(close, oi, funding, coin, 175, 195, side=1)
        _inject_shock(close, oi, volume, coin, 195, price_ret=-0.08, oi_ret=-0.20, vol_mult=8.0)

    sig = LC.cascade_signals(close, oi, funding, volume, max_coin=0.05, max_gross=2.0)
    w = sig.weights

    assert float(w.abs().max().max()) <= 0.05 + 1e-12
    assert float(w.abs().sum(axis=1).max()) <= 2.0 + 1e-12
    # At bar 195, uncapped gross (>2.5x) must hit the 2.0x gross ceiling cleanly
    assert float(w.iloc[195].abs().sum()) == pytest.approx(2.0, abs=1e-9)

    # Tighter custom cap override (max_coin=0.02, max_gross=0.50) must also be strictly enforced
    sig_tight = LC.cascade_signals(close, oi, funding, volume, max_coin=0.02, max_gross=0.50)
    assert float(sig_tight.weights.abs().max().max()) <= 0.02 + 1e-12
    assert float(sig_tight.weights.abs().sum(axis=1).max()) <= 0.50 + 1e-12
    assert float(sig_tight.weights.iloc[195].abs().sum()) == pytest.approx(0.50, abs=1e-9)

    # Inverse-vol sizing check on a 2-coin panel (no gross cap saturation): low-vol coin > high-vol coin
    c2, o2, f2, v2, _ = _base_calm_panel(n_bars=220, coins=("LOW_VOL", "HIGH_VOL"), seed=406, hourly_vol=0.006)
    c2["HIGH_VOL"] = 100.0 * np.exp(np.cumsum(np.random.default_rng(407).normal(0.0, 0.025, size=len(c2))))
    for coin in ("LOW_VOL", "HIGH_VOL"):
        _inject_crowding(c2, o2, f2, coin, 175, 195, side=1)
        _inject_shock(c2, o2, v2, coin, 195, price_ret=-0.10, oi_ret=-0.20, vol_mult=8.0)
    sig2 = LC.cascade_signals(c2, o2, f2, v2)
    assert sig2.weights["LOW_VOL"].iloc[195] > sig2.weights["HIGH_VOL"].iloc[195] > 0.0
    assert sig2.weights["LOW_VOL"].iloc[195] <= 0.05 + 1e-12


# -------------------------------------------------------------------------------------- 5. Backtest costs, funding, delay & delist
def test_backtest_costs_funding_cascade_slippage_delay_and_2x_monotonicity():
    close, oi, funding, volume, spread = _base_calm_panel(n_bars=240, coins=("BTC", "ETH"), seed=505)

    # Inject a clean mechanical flush at bar 195 followed by a +4% rebound at bar 196
    for coin in ("BTC", "ETH"):
        _inject_crowding(close, oi, funding, coin, 175, 195, side=1)
        _inject_shock(close, oi, volume, coin, 195, price_ret=-0.06, oi_ret=-0.20, vol_mult=8.0)
        c_col = close.columns.get_loc(coin)
        close.iloc[196:, c_col] *= 1.04  # immediate post-flush rebound on bar 196

    bt_1x = LC.backtest_liquidation_cascade(close, oi, funding, volume, spread_bp=spread, cost_mult=1.0, delay_bars=0)
    bt_2x = LC.backtest_liquidation_cascade(close, oi, funding, volume, spread_bp=spread, cost_mult=2.0, delay_bars=0)
    bt_d1 = LC.backtest_liquidation_cascade(close, oi, funding, volume, spread_bp=spread, cost_mult=1.0, delay_bars=1)

    # 1. Exact 2x-cost monotonicity: double cost => exactly 2x total cost and strictly lower net return
    c1 = float(bt_1x.ledger["cost"].sum())
    c2 = float(bt_2x.ledger["cost"].sum())
    assert c1 > 0.0
    assert c2 == pytest.approx(2.0 * c1, rel=1e-12, abs=1e-12)
    assert float(bt_2x.ledger["net"].sum()) < float(bt_1x.ledger["net"].sum())
    assert float(bt_2x.ledger["equity"].iloc[-1]) < float(bt_1x.ledger["equity"].iloc[-1])

    # 2. Cascade-widened slippage check: shock_mult spikes on bar 195 vs calm bars
    shock_mult = LC.compute_cascade_shock_multiplier(bt_1x.signals.state)
    assert float(shock_mult.iloc[195].mean()) > 2.0  # >3x total slippage multiplier during cascade
    assert float(shock_mult.iloc[160:170].mean().mean()) < 0.25

    # 3. 1-bar delay stress shifts held weights by exactly 1 bar and misses bar-196 immediate rebound
    pd.testing.assert_frame_equal(bt_d1.held.iloc[1:], bt_1x.held.iloc[:-1].set_axis(bt_d1.held.index[1:]))
    assert float(bt_1x.ledger["price_pnl"].iloc[196]) > 0.0
    assert float(bt_d1.ledger["price_pnl"].iloc[196]) < float(bt_1x.ledger["price_pnl"].iloc[196])

    # 4. Exact hourly funding settlement sign & entry-bar exclusion check
    # Set deterministic positive funding during bar 196 (when held > 0) -> longs MUST pay negative funding_pnl
    funding_pos = funding.copy()
    funding_pos.iloc[196, :] = 0.001  # +10 bp/h
    bt_fp = LC.backtest_liquidation_cascade(close, oi, funding_pos, volume, spread_bp=spread)
    expected_fp_196 = float((-bt_fp.held.iloc[196] * 0.001).sum())
    assert expected_fp_196 < 0.0
    assert float(bt_fp.ledger["funding_pnl"].iloc[196]) == pytest.approx(expected_fp_196, abs=1e-12)

    # 5. Causal delisting exit: coin disappears on bar 197 while held -> charges 100 bp delist penalty & zeroes w_exec
    close_delist = close.copy()
    close_delist.iloc[197:, 0] = np.nan
    bt_del = LC.backtest_liquidation_cascade(close_delist, oi, funding, volume, spread_bp=spread)
    expected_delist_cost = abs(float(bt_del.held.iloc[197, 0])) * (LC.DELIST_PENALTY_BP * 1e-4)
    assert expected_delist_cost > 0.0
    assert float(bt_del.ledger["delist_cost"].iloc[197]) == pytest.approx(expected_delist_cost, abs=1e-12)
    assert (bt_del.held.iloc[198:, 0] == 0.0).all()

    # 6. Volume-tiered slippage mode (`base_slip_bp=None`) runs cleanly with positive slippage cost
    bt_tiered = LC.backtest_liquidation_cascade(close, oi, funding, volume, base_slip_bp=None)
    assert float(bt_tiered.ledger["slippage_cost"].sum()) > 0.0


# -------------------------------------------------------------------------------------- 6. Bit-for-bit lookahead invariance
def test_bit_for_bit_lookahead_perturbation_invariance():
    close, oi, funding, volume, spread = _base_calm_panel(
        n_bars=260, coins=("BTC", "ETH", "SOL", "ARB", "LINK"), seed=606
    )
    _inject_crowding(close, oi, funding, "BTC", 170, 190, side=1)
    _inject_shock(close, oi, volume, "BTC", 190, price_ret=-0.06, oi_ret=-0.18, vol_mult=8.0)
    _inject_crowding(close, oi, funding, "ETH", 175, 192, side=-1)
    _inject_shock(close, oi, volume, "ETH", 192, price_ret=+0.06, oi_ret=-0.18, vol_mult=8.0)

    t_cut_pos = 195
    t_cut = close.index[t_cut_pos]

    state_base = LC.compute_crowding_state(close, oi, funding, volume)
    sig_base = LC.cascade_signals(close, oi, funding, volume, spread_bp=spread)
    bt0_base = LC.backtest_liquidation_cascade(close, oi, funding, volume, spread_bp=spread, delay_bars=0)
    bt1_base = LC.backtest_liquidation_cascade(close, oi, funding, volume, spread_bp=spread, delay_bars=1)

    # Violently mutate EVERY input strictly after t_cut (random scales, huge jumps, NaN delistings)
    rng = np.random.default_rng(9999)
    mask = close.index > t_cut
    n_fut = int(mask.sum())
    n_c = close.shape[1]

    close_m = close.copy(deep=True)
    oi_m = oi.copy(deep=True)
    fund_m = funding.copy(deep=True)
    vol_m = volume.copy(deep=True)
    spr_m = spread.copy(deep=True)

    close_m.loc[mask] *= rng.uniform(0.1, 8.0, size=(n_fut, n_c))
    close_m.iloc[t_cut_pos + 10 :, -1] = np.nan  # future delisting
    oi_m.loc[mask] *= rng.uniform(0.05, 12.0, size=(n_fut, n_c))
    fund_m.loc[mask] += rng.normal(0.0, 0.02, size=(n_fut, n_c))
    vol_m.loc[mask] *= rng.uniform(0.01, 50.0, size=(n_fut, n_c))
    spr_m.loc[mask] *= rng.uniform(0.2, 20.0, size=(n_fut, n_c))

    state_mut = LC.compute_crowding_state(close_m, oi_m, fund_m, vol_m)
    sig_mut = LC.cascade_signals(close_m, oi_m, fund_m, vol_m, spread_bp=spr_m)
    bt0_mut = LC.backtest_liquidation_cascade(close_m, oi_m, fund_m, vol_m, spread_bp=spr_m, delay_bars=0)
    bt1_mut = LC.backtest_liquidation_cascade(close_m, oi_m, fund_m, vol_m, spread_bp=spr_m, delay_bars=1)

    # Bit-for-bit equality for EVERY feature in compute_crowding_state at <= t_cut
    for k, df_base in state_base.items():
        pd.testing.assert_frame_equal(df_base.loc[:t_cut], state_mut[k].loc[:t_cut], check_exact=True)

    # Bit-for-bit equality for EVERY signal frame at <= t_cut
    pd.testing.assert_frame_equal(sig_base.regimes.loc[:t_cut], sig_mut.regimes.loc[:t_cut], check_exact=True)
    pd.testing.assert_frame_equal(sig_base.weights.loc[:t_cut], sig_mut.weights.loc[:t_cut], check_exact=True)
    pd.testing.assert_frame_equal(sig_base.raw_signal.loc[:t_cut], sig_mut.raw_signal.loc[:t_cut], check_exact=True)
    pd.testing.assert_frame_equal(sig_base.toxicity_veto.loc[:t_cut], sig_mut.toxicity_veto.loc[:t_cut], check_exact=True)
    pd.testing.assert_frame_equal(sig_base.spread_veto.loc[:t_cut], sig_mut.spread_veto.loc[:t_cut], check_exact=True)

    # Bit-for-bit equality for full backtest ledger, weights, and held frames at <= t_cut (delay 0 & 1)
    pd.testing.assert_frame_equal(bt0_base.ledger.loc[:t_cut], bt0_mut.ledger.loc[:t_cut], check_exact=True)
    pd.testing.assert_frame_equal(bt0_base.held.loc[:t_cut], bt0_mut.held.loc[:t_cut], check_exact=True)
    pd.testing.assert_frame_equal(bt1_base.ledger.loc[:t_cut], bt1_mut.ledger.loc[:t_cut], check_exact=True)
    pd.testing.assert_frame_equal(bt1_base.held.loc[:t_cut], bt1_mut.held.loc[:t_cut], check_exact=True)


# -------------------------------------------------------------------------------------- 7. Shuffled-label null control
def test_shuffled_label_null_control_near_zero_sharpe():
    # Build a synthetic dataset WITH genuine embedded liquidation-rebound alpha across 6 events
    coins = ("BTC", "ETH", "SOL", "AVAX")
    close, oi, funding, volume, _ = _base_calm_panel(n_bars=700, coins=coins, seed=707)

    event_bars = (210, 290, 370, 450, 530, 610)
    for idx_e, t_ev in enumerate(event_bars):
        side = 1 if idx_e % 2 == 0 else -1
        for coin in coins:
            _inject_crowding(close, oi, funding, coin, t_ev - 18, t_ev, side=side)
            _inject_shock(close, oi, volume, coin, t_ev, price_ret=-side * 0.06, oi_ret=-0.20, vol_mult=8.0)
            # True economic post-flush rebound over the next 2 bars
            c_col = close.columns.get_loc(coin)
            close.iloc[t_ev + 1 :, c_col] *= 1.0 + side * 0.03
            close.iloc[t_ev + 2 :, c_col] *= 1.0 + side * 0.015

    # Real strategy captures the planted rebound alpha cleanly
    real_bt = LC.backtest_liquidation_cascade(close, oi, funding, volume)
    assert float(real_bt.summary["sharpe_1h"]) > 2.0

    # 1. Shuffled-label null control with realistic friction: purely negative cost drag (<= 0.0)
    null_lbl_1 = LC.shuffled_return_null_control(close, oi, funding, volume, n_draws=30, seed=42, mode="label_shuffle")
    null_lbl_2 = LC.shuffled_return_null_control(close, oi, funding, volume, n_draws=30, seed=42, mode="label_shuffle")
    assert null_lbl_1 == null_lbl_2  # strictly deterministic
    assert null_lbl_1["mean_sharpe"] <= 0.0
    assert float(real_bt.summary["sharpe_1h"]) > null_lbl_1["mean_sharpe"] + 2.0

    # Zero-cost shuffled-label null control centers closely around 0.0 (near-zero Sharpe, no directional leakage)
    null_zero_cost = LC.shuffled_return_null_control(
        close, oi, funding, volume, n_draws=40, seed=99, mode="label_shuffle", cost_mult=0.0
    )
    assert abs(null_zero_cost["mean_sharpe"]) < 0.75

    # 2. Full-pipeline shuffled-return null control (rebuilds prices & runs full engine end-to-end)
    null_pipe_zero = LC.shuffled_return_null_control(
        close, oi, funding, volume, n_draws=30, seed=123, mode="full_pipeline", cost_mult=0.0
    )
    se_pipe = null_pipe_zero["std_sharpe"] / np.sqrt(null_pipe_zero["n_draws"])
    assert abs(null_pipe_zero["mean_sharpe"]) < max(1.0, 2.5 * se_pipe)
    null_pipe_cost = LC.shuffled_return_null_control(
        close, oi, funding, volume, n_draws=20, seed=123, mode="full_pipeline", cost_mult=1.0
    )
    assert null_pipe_cost["mean_sharpe"] <= 0.0


# -------------------------------------------------------------------------------------- 8. Scale invariance & DSR/gates
def test_scale_invariance_and_dsr_deflation_monotonicity():
    close, oi, funding, volume, _ = _base_calm_panel(n_bars=260, coins=("BTC", "ETH"), seed=808)
    s1 = LC.compute_crowding_state(close, oi, funding, volume)
    s2 = LC.compute_crowding_state(close, oi * 500.0, funding, volume * 1e4)
    pd.testing.assert_frame_equal(s1["oi_buildup_z"], s2["oi_buildup_z"], check_exact=False, atol=1e-12, rtol=1e-12)
    pd.testing.assert_frame_equal(s1["oi_drop_z"], s2["oi_drop_z"], check_exact=False, atol=1e-12, rtol=1e-12)
    pd.testing.assert_frame_equal(s1["volume_spike_z"], s2["volume_spike_z"], check_exact=False, atol=1e-12, rtol=1e-12)

    # Plant a few rebounds so PSR > 0, then verify firm-wide trial count strictly deflates DSR below PSR
    for t_ev in (190, 220):
        for coin in ("BTC", "ETH"):
            _inject_crowding(close, oi, funding, coin, t_ev - 15, t_ev, side=1)
            _inject_shock(close, oi, volume, coin, t_ev, price_ret=-0.06, oi_ret=-0.20, vol_mult=8.0)
            c_col = close.columns.get_loc(coin)
            close.iloc[t_ev + 1 :, c_col] *= 1.04

    bt_defl = LC.backtest_liquidation_cascade(
        close, oi, funding, volume, n_trials=320, var_sr_trials=(0.91 ** 2) / 365.0
    )
    assert bt_defl.summary["psr"] > 0.0
    assert bt_defl.summary["dsr"] <= bt_defl.summary["psr"]
    assert 0.0 <= bt_defl.summary["mc_mdd_p95"] <= 1.0
    assert bt_defl.summary["passes_portfolio_gates"] is False  # < 100 trades -> must not pass gates


# -------------------------------------------------------------------------------------- 8. Static zero-I/O & zero-network safety
def test_zero_io_and_zero_network_static_safety():
    mod_path = Path(LC.__file__).resolve()
    source = mod_path.read_text(encoding="utf-8")
    tree = ast.parse(source)

    allowed_roots = {"__future__", "math", "dataclasses", "typing", "numpy", "pandas"}
    forbidden_roots = {
        "os",
        "sys",
        "pathlib",
        "io",
        "urllib",
        "http",
        "socket",
        "requests",
        "httpx",
        "aiohttp",
        "subprocess",
        "shutil",
        "tempfile",
        "glob",
        "pickle",
        "sqlite3",
        "ccxt",
        "web3",
        "eth_account",
        "dotenv",
    }
    forbidden_calls = {"open", "eval", "exec", "__import__", "compile", "input"}

    found_imports = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                found_imports.add(root)
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                root = node.module.split(".")[0]
                found_imports.add(root)
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in forbidden_calls:
                pytest.fail(f"Forbidden call found in liquidation_cascade.py: {node.func.id}")
            if isinstance(node.func, ast.Attribute) and node.func.attr in {"bfill", "backfill"}:
                pytest.fail(f"Non-causal method found in liquidation_cascade.py: {node.func.attr}")

    assert found_imports.isdisjoint(forbidden_roots), f"Forbidden imports detected: {found_imports & forbidden_roots}"
    assert found_imports.issubset(allowed_roots), f"Unexpected imports detected: {found_imports - allowed_roots}"


# -------------------------------------------------------------------------------------- 9. Series & empty edge cases
def test_single_series_inputs_and_empty_frames():
    close, oi, funding, volume, spread = _base_calm_panel(n_bars=120, coins=("BTC",), seed=909)
    sig = LC.cascade_signals(
        close["BTC"], oi["BTC"], funding["BTC"], volume["BTC"], spread_bp=spread["BTC"], lookback=48
    )
    assert list(sig.weights.columns) == ["BTC"]
    assert len(sig.weights) == 120

    empty = pd.DataFrame(dtype=float)
    bt_empty = LC.backtest_liquidation_cascade(empty, empty, empty, empty)
    assert bt_empty.ledger.empty
    assert bt_empty.summary["hours"] == 0
    assert bt_empty.summary["passes_portfolio_gates"] is False
