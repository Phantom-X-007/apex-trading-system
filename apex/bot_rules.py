"""Cluster 237 (estate ledger task 10): every remaining direction-carrying entry rule from the owner's other bots, rebuilt and tested.

Task 10 asks that any rule from tasks 2 to 5 whose entry carries a direction get the lab treatment (slower clock, a real stop, breadth). Rules
already ported (apex/tv_gold.py, apex/estate_screen.py, apex/throne_lab.py, apex/bayes_v2.py) are not repeated. Sources are the owner's code, read
only; anything inside INTAFACED was not opened.

Registered before any result (2026-11-08). Six new rules, each fn(d) -> side series (+1 long, -1 short, 0 none), known at the bar's close, no
lookahead (tests/test_bot_rules.py checks a truncated frame gives identical earlier values):

  crypto-bot-NEW (HQ/03_TRADING/Bots/crypto-bot/crypto-bot-NEW/crypto-bot/strategy_). Both engines take their direction from the LSTM score only;
  the LSTM is dropped (clusters 212, 213: no usable edge), so each is the rule's own non-model layers.
    bot_breakout   strategy_engines/breakout_engine.py:94 with structure_engine.py and volatility_filter.py:269, defaults from config.py:656.
                   DEFECT as written: structure_engine splits S/R levels at the last close (library/sr_fibo.py:256), so "close > nearest
                   resistance + 0.2 %" (structure_engine.py:537) can never be true and the engine can never trade. Fixed: the break is judged
                   against the previous bar's levels (close above the nearest resistance that stood above the previous close, + 0.2 %).
                   Direction is the break's. Then the engine's own gates: range expansion (bar range >= 1.3x the last 10), not compressed or
                   low-volatility, not overextended (> 2.5 % from EMA20), structure quality >= 0.4, body/range >= 0.4, expansion quality >= 0.3.
    bot_context    the continuation pipeline's context layers (contextual_score.py:295 with bias_filter.py:293, volatility_filter.py:269 and
                   the structure engine, fixed break as above), with the model score set to 0: the side whose summed context adjustment
                   clears the hold band (0.05) and beats the other side. A new signal when that state changes.
  ai-trading-robot (HQ/03_TRADING/Bots/ai-trading-robot/apps/trading-engine). estate_screen's robot_* took "all conditions"; the source votes:
    robot_momentum_vote   trading/signals/signal_generator.py:498. Long on >= 3 of 5 (SMA-RSI 30..70 rising, MACD hist > 0 rising, close > 1.01
                          SMA20, volume > 1.2x its 20-bar mean, momentum consensus buy with confidence > 0.6); short on >= 2 of 3 (RSI > 70
                          falling, hist < 0 falling, close < 0.99 SMA20)
    robot_reversion_vote  signal_generator.py:672. Long on >= 3 of 4 (RSI < 35, close <= lower BB, stoch K < 25, close 3 % under SMA20); short
                          on both of (RSI > 65, close >= upper BB)
    robot_breakout_vote   signal_generator.py:819. Long only, >= 2 of 4 (Donchian break, which can never fire as written since the channel
                          includes the bar; close > upper BB on 1.5x volume; close > 1.005x the 90th percentile of 20 highs; ATR > 1.3x its
                          10-bar mean)
    momentum_consensus    research/indicators/momentum_indicators.py:607 aggregate_momentum_signal over its enhanced RSI (volatility-adaptive
                          bands, divergence upgrade), MACD (trend, crossover) and Stochastic (crossover): long when the weighted vote > 0.3
                          with confidence > 0.6, short mirrored (the generator only uses the buy side; the mirror is ours)
  Each rule fires on a new signal (a standing condition does not re-fire every bar), as estate_screen's ports do.

Not ported, with reasons, in INVENTORY below.

Two chassis, all on the lab data (Binance perp 1-hour bars, 9 bp a round trip):
  lab     strat_lab exactly: clock 1h/4h x exit bracket/trail/hold x filter none/trend/calm = 18 variants; one position per coin, 1/N
  trend   hold the last signal's side until an opposite one (filter none/trend/calm applied to the signals), each coin sized to 40 % annual
          volatility (bayes_v2.vol_weight, capped 2x) and re-sized only on a side change or > 25 % drift (bayes_v2.sticky); costs and
          perp funding via bayes_v2.continuous_daily with bayes_v2.funding(coin); clock 1h/4h = 6 variants. A long-only rule here is long
          from its first signal on (stated, not fixed)
  select  per rule, the best build Sharpe of its 24 variants (data/lab/build, 2024-25)
  held    data/lab/test (2020-23) and data/lab/y2026 (2026-01..10, warmed on build's last three months via strat_lab.load_scored), once
  control lab: 100 random-entry baskets at the rule's own rate through the same exit and filter (strat_lab._control);
          trend: 100 baskets with each coin's position series shifted round by a random 30+ days (bayes_v2._book)
  pass    test Sharpe >= 0.75 and 2026 Sharpe >= 0.5, each above its control's 95th percentile. One trial cluster (six rules).

python -m apex.bot_rules [--workers 10]
"""
from __future__ import annotations

import argparse
import json
import math
from concurrent.futures import ProcessPoolExecutor
from itertools import product
from pathlib import Path
from typing import Callable, Dict, List

import numpy as np
import pandas as pd

from . import bayes_v2 as bv
from . import strat_lab as sl

PERIODS = {"build": sl.BUILD, "test": sl.TEST, "y2026": Path("data/lab/y2026")}
CLOCKS = ("1h", "4h")
CONTROL_DRAWS = 100
PASS_TEST, PASS_2026 = 0.75, 0.5
SEED = 237_000

INVENTORY = [
    {"rule": "bot_breakout", "source": "crypto-bot-NEW strategy_/strategy_engines/breakout_engine.py:94 (+structure_engine.py:537, volatility_filter.py:269, config.py:656)",
     "status": "ported, LSTM gate dropped, unreachable structure break fixed"},
    {"rule": "bot_context", "source": "crypto-bot-NEW strategy_/contextual_score.py:295 (+bias_filter.py:293, volatility_filter.py:269); engine strategy_engines/continuation_engine.py",
     "status": "ported, LSTM score set to 0 (context layers alone)"},
    {"rule": "robot_momentum_vote", "source": "ai-trading-robot trading/signals/signal_generator.py:498", "status": "ported as written (vote)"},
    {"rule": "robot_reversion_vote", "source": "ai-trading-robot trading/signals/signal_generator.py:672", "status": "ported as written (vote)"},
    {"rule": "robot_breakout_vote", "source": "ai-trading-robot trading/signals/signal_generator.py:819", "status": "ported as written (vote, long only)"},
    {"rule": "momentum_consensus", "source": "ai-trading-robot research/indicators/momentum_indicators.py:607 (+83, 251, 437)", "status": "ported, short side mirrored"},
    {"rule": "continuation add-ons", "source": "crypto-bot-NEW strategy_/continuation_addon_engine.py:38", "status": "not ported: adds to an open position, gated on LSTM score; no entry direction of its own"},
    {"rule": "thesis decay", "source": "crypto-bot-NEW strategy_/thesis_decay_engine.py:174", "status": "not ported: exit layer on LSTM score slope; no entry"},
    {"rule": "crypto-bot-binance zone logic", "source": "crypto-bot-binance strategy_/live_trading.py:2838 process_signal, :648 analyze_technical_zone",
     "status": "not ported: direction is the LSTM decision only; without it the zone gate is the S/R-Fibonacci bounce from the same library/sr_fibo.py, tested as Throne sr_fibo (clusters 30, 221, 228)"},
    {"rule": "crypto-bot-NEW1, -PYDANIC, -befor edit, crypto-trading-bot", "source": "HQ/03_TRADING/Bots/crypto-bot/*, trade_bot/crypto-trading-bot",
     "status": "not separate: same lineage; NEW1 has no breakout engine and only comment changes in contextual_score; PYDANIC has no structure/bias/volatility layers (LSTM only)"},
    {"rule": "ai-trading-robot signal_validator / order_generator", "source": "trading/signals/signal_validator.py:141, trading/orders/order_generator.py:476",
     "status": "not ported: validation, Kelly sizing and order plumbing; no direction"},
    {"rule": "ai-trading-robot swing / scalping", "source": "signal_generator.py:915, :927", "status": "not ported: empty"},
    {"rule": "Throne hft_wrapper, lstm_sub_strategies; sovereign_signal_aggregator", "source": "inside INTAFACED (no copy elsewhere found)",
     "status": "not opened (read-only rule). Ledger's earlier reading: hft needs tick VPIN and book depth (not OHLCV); the LSTM subs need LSTM output; the aggregator's top source is broker stale-quote arbitrage and the rest are signals already tested"},
]


# ------------------------------------------------------------------------------------------------------------------- shared pieces
def _ema(x, n):
    return x.ewm(span=n, adjust=False).mean()


def _sma_rsi(c: pd.Series, n: int = 14) -> pd.Series:
    """ai-trading-robot's RSI: simple rolling means of gains and losses, NaN filled with 50."""
    dlt = c.diff()
    gain = dlt.where(dlt > 0, 0).rolling(n).mean()
    loss = (-dlt.where(dlt < 0, 0)).rolling(n).mean()
    return (100 - 100 / (1 + gain / loss)).fillna(50)


def _sma_atr(d: pd.DataFrame, n: int = 14) -> pd.Series:
    c = d["close"]
    tr = pd.concat([d["high"] - d["low"], (d["high"] - c.shift()).abs(), (d["low"] - c.shift()).abs()], axis=1).max(axis=1)
    return tr.rolling(n).mean()


def _stoch(d: pd.DataFrame, k: int = 14, dp: int = 3):
    lo, hi = d["low"].rolling(k).min(), d["high"].rolling(k).max()
    kk = 100 * (d["close"] - lo) / (hi - lo)
    return kk.fillna(50), kk.rolling(dp).mean().fillna(50)


def _new(s: pd.Series) -> pd.Series:
    """A signal only on the bar its state changes into a side."""
    return s.where(s != s.shift(), 0).fillna(0).astype(int)


# ------------------------------------------------------------------------------------------------------------- crypto-bot structure
def _strict_pivots(x: np.ndarray, w: int) -> np.ndarray:
    """True at j when x[j] is strictly above every bar within w either side (sr_fibo.detect_pivot_points). Uses bars up to j + w."""
    n = len(x)
    out = np.zeros(n, dtype=bool)
    for j in range(w, n - w):
        nb = np.concatenate([x[j - w:j], x[j + 1:j + w + 1]])
        out[j] = x[j] > nb.max()
    return out


def structure(d: pd.DataFrame, lookback: int = 100, pw: int = 5, bins: int = 20, merge: float = 0.001) -> pd.DataFrame:
    """The crypto bot's StructureEngine per bar, on the last `lookback` bars up to and including bar i (as the bot calls it).
    Levels: strict pivot highs and lows, volume-profile nodes, prices touched >= 3 times; merged within 0.1 %; split at the bar's close."""
    h, l, c, v = (d[k].to_numpy(float) for k in ("high", "low", "close", "volume"))
    n = len(d)
    ph, pl = _strict_pivots(h, pw), _strict_pivots(-l, pw)
    sup = np.full(n, np.nan)
    res = np.full(n, np.nan)
    qual = np.zeros(n)
    for i in range(29, n):                                        # the engine needs 30 bars
        a = max(0, i - lookback + 1)
        lv: List[float] = []
        js = np.arange(a + pw, i - pw + 1)                        # pivots confirmed inside the window (j + pw <= i)
        hp, lp = (js[ph[js]] if len(js) else js), (js[pl[js]] if len(js) else js)
        lv.extend(h[hp].tolist())
        lv.extend(l[lp].tolist())
        wl, wh, wv = l[a:i + 1], h[a:i + 1], v[a:i + 1]
        if len(wl) >= bins:
            edges = np.linspace(wl.min(), wh.max(), bins + 1)
            lb = np.searchsorted(edges, wl, side="left")
            hb = np.searchsorted(edges, wh, side="right")
            ok = hb > lb
            per = np.where(ok, wv / np.maximum(hb - lb, 1), 0.0)
            s0, s1 = np.clip(lb, 0, bins), np.clip(hb, 0, bins)
            diff = np.zeros(bins + 1)
            m = ok & (s0 < s1)
            np.add.at(diff, s0[m], per[m])
            np.add.at(diff, s1[m], -per[m])
            prof = np.cumsum(diff[:bins])
            thr = prof.mean() + prof.std()
            mids = (edges[:-1] + edges[1:]) / 2
            lv.extend(mids[prof > thr].tolist())
        u, cnt = np.unique(np.round(np.concatenate([wh, wl]), 5), return_counts=True)
        lv.extend(u[cnt >= 3].tolist())
        if lv:
            srt = sorted(set(lv))
            merged = [srt[0]]
            for x in srt[1:]:
                if merged[-1] != 0 and abs(x - merged[-1]) / merged[-1] > merge:
                    merged.append(x)
                else:
                    merged[-1] = (merged[-1] + x) / 2
            arr = np.asarray(merged)
            below, above = arr[arr < c[i]], arr[arr > c[i]]
            if len(below):
                sup[i] = below.max()
            if len(above):
                res[i] = above.min()
        q = 0.2                                                    # a Fibonacci 61.8 % level exists whenever a swing does
        q += 0.25 * np.isfinite(sup[i]) + 0.25 * np.isfinite(res[i]) + 0.15 * bool(len(hp)) + 0.15 * bool(len(lp))
        qual[i] = min(q, 1.0)
    out = pd.DataFrame({"sup": sup, "res": res, "quality": qual}, index=d.index)
    # The fix: a break is a close beyond the level that stood on the previous bar (the bot's own check compares with levels split at
    # this bar's close, so it can never be true). Margin 0.2 % as configured.
    out["break_up"] = d["close"] > out["res"].shift() * 1.002
    out["break_dn"] = d["close"] < out["sup"].shift() * 0.998
    return out


def volatility(d: pd.DataFrame) -> pd.DataFrame:
    """VolatilityFilter._analyze per bar, defaults (ATR 14 simple, EMA 20, range lookback 10)."""
    c = d["close"]
    atr = _sma_atr(d, 14)
    ema = _ema(c, 20)
    rng = (d["high"] - d["low"]) / c.clip(lower=0.01) * 100
    mean_r = rng.shift().rolling(10).mean()
    ratio = (rng / mean_r).where(mean_r > 0.001, 1.0)
    body = (c - d["open"]).abs()
    span = d["high"] - d["low"]
    bq = (body / span).where(span > 0, 0.0)
    pve = (c - ema) / c * 100
    over_up, over_dn = pve > 2.5, pve < -2.5
    low_vol = atr / c * 100 < 0.10
    explosive, expanding_r, compressed_r = ratio >= 2.5, ratio >= 1.3, ratio < 0.7
    exhausted = ~expanding_r & (ratio < 1.0) & (over_up | over_dn)
    expanding = explosive | expanding_r
    compressed = (~expanding & ~exhausted & compressed_r) | low_vol
    eq = (((ratio - 1.0) / 1.5 * 0.4).clip(upper=0.4).where(ratio > 1.0, 0.0) + bq * 0.4 + 0.2 * (~over_up & ~over_dn)).clip(0, 1)
    ok = atr.notna()
    return pd.DataFrame({"expanding": expanding & ok, "compressed": compressed & ok, "exhausted": exhausted & ok, "over_up": over_up,
                         "over_dn": over_dn, "low_vol": low_vol & ok, "bq": bq, "eq": eq, "ok": ok}, index=d.index)


def bot_breakout(d: pd.DataFrame, st: pd.DataFrame | None = None, vo: pd.DataFrame | None = None) -> pd.Series:
    st = structure(d) if st is None else st
    vo = volatility(d) if vo is None else vo
    gate = vo["ok"] & vo["expanding"] & ~vo["compressed"] & ~vo["exhausted"] & (st["quality"] >= 0.4) & (vo["bq"] >= 0.4) & (vo["eq"] >= 0.3)
    long_ = gate & st["break_up"] & ~vo["over_up"]
    short = gate & st["break_dn"] & ~vo["over_dn"]
    return pd.Series(0, index=d.index).where(~long_, 1).where(~short, -1).where(~(long_ & short), 0).astype(int)


def bot_context(d: pd.DataFrame, st: pd.DataFrame | None = None, vo: pd.DataFrame | None = None) -> pd.Series:
    st = structure(d) if st is None else st
    vo = volatility(d) if vo is None else vo
    c = d["close"]
    e20, e50 = _ema(c, 20), _ema(c, 50)
    dist = ((c - e50) / e50 * 100).abs()
    enough = pd.Series(np.arange(len(d)) >= 54, index=d.index)        # the bias filter needs 55 bars
    bull = enough & (c > e50) & (e20 > e50)
    bear = enough & (c < e50) & (e20 < e50)
    mult = pd.Series(np.where(dist >= 0.5, 1.0, np.where(dist >= 0.1, 0.6, 0.3)), index=d.index)
    q = st["quality"]
    near_sup = ((c - st["sup"]) / c).between(0, 0.005)
    near_res = ((st["res"] - c) / c).between(0, 0.005)
    bu, bd = st["break_up"].astype(float), st["break_dn"].astype(float)
    exp_ = vo["expanding"].astype(float)
    low = vo["low_vol"].astype(float)

    def side_adj(sign):
        aligned, counter = (bull, bear) if sign > 0 else (bear, bull)
        bias = (0.08 * mult * aligned - 0.12 * mult * counter).clip(-0.3, 0.3)
        if sign > 0:
            prox = 0.05 * q * near_sup - 0.08 * q * near_res
            brk = 0.10 * bu - 0.12 * bd
            over = vo["over_up"].astype(float)
        else:
            prox = 0.05 * q * near_res - 0.05 * q * near_sup
            brk = 0.10 * bd - 0.12 * bu
            over = vo["over_dn"].astype(float)
        vol = (0.08 * exp_ * (1 - over) - 0.10 * low - 0.15 * over).clip(-0.25, 0.25)
        return (bias + prox + brk + vol).clip(-0.3, 0.3)
    ab, as_ = side_adj(1), side_adj(-1)
    state = pd.Series(0, index=d.index).where(~((ab >= 0.05) & (ab > as_)), 1).where(~((as_ >= 0.05) & (as_ > ab)), -1)
    return _new(state)


# -------------------------------------------------------------------------------------------------------------- ai-trading-robot
def _local_ext(x: np.ndarray, w: int = 3) -> tuple:
    """Strict local highs and lows over w bars each side (momentum_indicators._find_local_extremes). Uses bars up to j + w."""
    hi, lo = np.zeros(len(x), bool), np.zeros(len(x), bool)
    for j in range(w, len(x) - w):
        nb = np.concatenate([x[j - w:j], x[j + 1:j + w + 1]])
        hi[j], lo[j] = x[j] > nb.max(), x[j] < nb.min()
    return hi, lo


def consensus(d: pd.DataFrame, vol_window: int = 100) -> pd.DataFrame:
    """aggregate_momentum_signal per bar: weighted vote (RSI 0.40, MACD 0.35, Stochastic 0.25) and its confidence.
    The RSI's volatility-adaptive bands read the std of returns over the frame it is given; here the last `vol_window` bars."""
    c = d["close"]
    n = len(d)
    rsi = _sma_rsi(c, 14)
    vol = c.pct_change().rolling(vol_window, min_periods=20).std() * 100
    os_ = pd.Series(np.where(vol > 3, 25, np.where(vol < 1, 35, 30)), index=d.index)
    ob = 100 - os_
    # RSI divergence inside the last 20 bars: extremes at window positions 3..16, i.e. bars i-16..i-3
    cx, rx = c.to_numpy(float), rsi.to_numpy(float)
    chi, clo = _local_ext(cx)
    rhi, rlo = _local_ext(rx)
    div = np.zeros(n, bool)
    for i in range(19, n):
        sl_ = slice(i - 16, i - 2)
        base = i - 16
        a, b = np.flatnonzero(chi[sl_]) + base, np.flatnonzero(rhi[sl_]) + base
        if len(a) >= 2 and len(b) >= 2 and cx[a[-1]] > cx[a[-2]] and rx[b[-1]] < rx[b[-2]]:
            div[i] = True
            continue
        a, b = np.flatnonzero(clo[sl_]) + base, np.flatnonzero(rlo[sl_]) + base
        if len(a) >= 2 and len(b) >= 2 and cx[a[-1]] < cx[a[-2]] and rx[b[-1]] > rx[b[-2]]:
            div[i] = True
    # RSI vote: +2 strong buy, +1 buy, -1 sell, -2 strong sell
    r = rsi
    rs = pd.Series(np.select([r <= 20, r <= os_, r >= 80, r >= ob], [2, 1, -2, -1], 0), index=d.index)
    rc = pd.Series(np.select([r <= 20, r <= os_, r >= 80, r >= ob], [0.9, 0.8, 0.9, 0.8], 0.5), index=d.index)
    divs = pd.Series(div, index=d.index)
    rs = rs.where(~(divs & (rs.abs() == 1)), rs * 2)
    rc = (rc + 0.2 * divs).clip(upper=1.0)
    # MACD vote
    macd = (_ema(c, 12) - _ema(c, 26)).fillna(0)
    sig = _ema(macd, 9).fillna(0)
    hist = macd - sig
    above = macd > sig
    up = macd > macd.shift(4)
    long_enough = pd.Series(np.arange(n) >= 9, index=d.index)
    strong_bull, strong_bear = long_enough & above & up, long_enough & ~above & ~up
    base = np.sign(hist)
    ms = pd.Series(np.where(strong_bull, np.where(base > 0, 2, 0), np.where(strong_bear, np.where(base < 0, -2, 0), base)), index=d.index)
    mc = pd.Series(np.where((strong_bull & (base > 0)) | (strong_bear & (base < 0)), 0.8, 0.6), index=d.index)
    xup = above & ~above.shift(fill_value=False)
    xdn = ~above & above.shift(fill_value=False)
    mc = mc + 0.2 * ((xup & (ms > 0)) | (xdn & (ms < 0)))
    mom = np.tanh(hist.diff().rolling(4).mean() * 1000)
    mc = (mc + 0.1 * (mom.abs() > 0.5)).clip(upper=1.0)
    # Stochastic vote
    k, dd = _stoch(d)
    ss = pd.Series(np.select([(k < 20) & (dd < 20), k < 20, (k > 80) & (dd > 80), k > 80], [2, 1, -2, -1], 0), index=d.index)
    sc = pd.Series(np.select([(k < 20) & (dd < 20), k < 20, (k > 80) & (dd > 80), k > 80], [0.8, 0.7, 0.8, 0.7], 0.5), index=d.index)
    kab = k > dd
    kup = kab & ~kab.shift(fill_value=False)
    kdn = ~kab & kab.shift(fill_value=False)
    sc = sc + 0.2 * ((kup & (ss > 0)) | (kdn & (ss < 0)))
    ss = ss.where(~(kup & (ss == 0)), 1).where(~(kdn & (ss == 0)), -1)
    kmom = np.tanh(k.diff().rolling(2).mean() / 10)
    sc = (sc + 0.1 * (kmom.abs() > 0.3)).clip(upper=1.0)
    net = 0.40 * rs + 0.35 * ms + 0.25 * ss
    conf = 0.40 * rc + 0.35 * mc + 0.25 * sc
    return pd.DataFrame({"net": net, "conf": conf}, index=d.index)


def momentum_consensus(d: pd.DataFrame) -> pd.Series:
    cs = consensus(d)
    state = pd.Series(0, index=d.index).where(~((cs["net"] > 0.3) & (cs["conf"] > 0.6)), 1).where(~((cs["net"] < -0.3) & (cs["conf"] > 0.6)), -1)
    return _new(state)


def robot_momentum_vote(d: pd.DataFrame) -> pd.Series:
    c = d["close"]
    rsi = _sma_rsi(c, 14)
    macd = _ema(c, 12) - _ema(c, 26)
    hist = (macd - _ema(macd, 9)).fillna(0)
    sma = c.rolling(20).mean()
    vr = d["volume"] / d["volume"].rolling(20).mean()
    cs = consensus(d)
    buy = ((rsi > 30) & (rsi < 70) & (rsi > rsi.shift())).astype(int) + ((hist > 0) & (hist > hist.shift())).astype(int) \
        + (c > sma * 1.01).astype(int) + (vr > 1.2).astype(int) + ((cs["net"] > 0.3) & (cs["conf"] > 0.6)).astype(int)
    sell = ((rsi > 70) & (rsi < rsi.shift())).astype(int) + ((hist < 0) & (hist < hist.shift())).astype(int) + (c < sma * 0.99).astype(int)
    ok = pd.Series(np.arange(len(d)) >= 25, index=d.index)
    long_, short = ok & (buy >= 3), ok & (sell >= 2)
    state = pd.Series(0, index=d.index).where(~long_, 1).where(~short, -1).where(~(long_ & short), 0)
    return _new(state)


def robot_reversion_vote(d: pd.DataFrame) -> pd.Series:
    c = d["close"]
    rsi = _sma_rsi(c, 14)
    m, sd = c.rolling(20).mean(), c.rolling(20).std()
    k, _ = _stoch(d)
    buy = (rsi < 35).astype(int) + (c <= m - 2 * sd).astype(int) + (k < 25).astype(int) + ((c - m) / m < -0.03).astype(int)
    sell = (rsi > 65).astype(int) + (c >= m + 2 * sd).astype(int)
    ok = pd.Series(np.arange(len(d)) >= 20, index=d.index)
    long_, short = ok & (buy >= 3), ok & (sell >= 2)
    state = pd.Series(0, index=d.index).where(~long_, 1).where(~short, -1).where(~(long_ & short), 0)
    return _new(state)


def robot_breakout_vote(d: pd.DataFrame) -> pd.Series:
    c, h = d["close"], d["high"]
    don = h.rolling(20).max()                                      # includes this bar, as the source: close > it never happens
    m, sd = c.rolling(20).mean(), c.rolling(20).std()
    vr = d["volume"] / d["volume"].rolling(20).mean()
    q90 = h.rolling(20).quantile(0.9)
    atr = _sma_atr(d, 14)
    votes = ((c > don) & (h.shift() <= don)).astype(int) + ((c > m + 2 * sd) & (vr > 1.5)).astype(int) \
        + (c > q90 * 1.005).astype(int) + (atr > atr.rolling(10).mean() * 1.3).astype(int)
    ok = pd.Series(np.arange(len(d)) >= 50, index=d.index)
    return _new(pd.Series(0, index=d.index).where(~(ok & (votes >= 2)), 1))


RULES: Dict[str, Callable] = {"bot_breakout": bot_breakout, "bot_context": bot_context, "robot_momentum_vote": robot_momentum_vote,
                              "robot_reversion_vote": robot_reversion_vote, "robot_breakout_vote": robot_breakout_vote,
                              "momentum_consensus": momentum_consensus}
LONG_ONLY = {"robot_breakout_vote"}


def all_sides(d: pd.DataFrame) -> Dict[str, np.ndarray]:
    """Every rule's side on one frame, sharing the crypto bot's structure and volatility passes."""
    st, vo = structure(d), volatility(d)
    out = {}
    for name, fn in RULES.items():
        s = fn(d, st, vo) if name in ("bot_breakout", "bot_context") else fn(d)
        out[name] = s.reindex(d.index).fillna(0).astype(np.int8).to_numpy()
    return out


# ---------------------------------------------------------------------------------------------------------------------- chassis
LAB_VARIANTS = [("lab", tf, ex, fl) for tf, ex, fl in product(CLOCKS, sl.EXITS, sl.FILTERS)]
TREND_VARIANTS = [("trend", tf, "hold_side", fl) for tf, fl in product(CLOCKS, sl.FILTERS)]
VARIANTS = LAB_VARIANTS + TREND_VARIANTS


def _frames(period: str, tf: str):
    data, start = sl.load_scored(PERIODS[period])
    return {coin: sl.clock(raw, tf) for coin, raw in data.items()}, start


def _sides_job(job):
    period, tf, coin = job
    frames, _ = _frames(period, tf)
    return period, tf, coin, all_sides(frames[coin])


def held_position(side: pd.Series) -> pd.Series:
    """The last signal's side, held until an opposite one."""
    return side.replace(0, np.nan).ffill().fillna(0.0)


def _book(rule, variant, period, sides, seeds):
    """Sharpe of the variant's basket (seed None) and of each control seed. sides: {coin: np.int8 array} on this period and clock."""
    chassis, tf, ex, flt = variant
    frames, start = _frames(period, tf)
    idx_max = max(d.index.max() for d in frames.values())
    first = start if start is not None else min(d.index.min() for d in frames.values())
    days = pd.date_range(pd.Timestamp(first).floor("D"), pd.Timestamp(idx_max).floor("D"), freq="D")
    out = []
    for seed in seeds:
        rng = np.random.default_rng(seed) if seed is not None else None
        if chassis == "lab":
            trades = {}
            for coin, d in frames.items():
                real = sl.filtered(pd.Series(sides[coin], index=d.index).astype(int), d, flt)
                side = real
                if rng is not None:
                    rate = float((real != 0).mean())
                    side = sl.filtered(pd.Series(np.where(rng.random(len(d)) < rate, rng.choice([-1, 1], size=len(d)), 0), index=d.index), d, flt)
                t = sl.simulate(d, side, ex, sl.HOLD[tf])
                trades[coin] = t[t["time"] >= first] if start is not None else t
            out.append(sl.sharpe(sl.basket(trades, first, idx_max)))
        else:
            tot = pd.Series(0.0, index=days)
            for coin, d in frames.items():
                s = sl.filtered(pd.Series(sides[coin], index=d.index).astype(int), d, flt)
                per_day = pd.Timedelta("1D") / (d.index[1] - d.index[0])
                w = bv.sticky(held_position(s) * bv.vol_weight(d, per_day))
                if rng is not None:
                    k = int(rng.integers(int(30 * per_day), max(int(30 * per_day) + 1, len(w) - int(30 * per_day))))
                    w = pd.Series(np.roll(w.to_numpy(), k), index=w.index)
                tot = tot.add(bv.continuous_daily(d, w, bv.funding(coin)).reindex(days, fill_value=0.0), fill_value=0.0)
            out.append(sl.sharpe(tot / len(frames)))
    return out


def _book_job(job):
    rule, variant, period, sides, seeds = job
    return rule, tuple(variant), period, seeds, _book(rule, variant, period, sides, seeds)


def _stats_job(job):
    """Annual return, drawdown and trade count of the chosen variant on one period, for the report."""
    rule, variant, period, sides = job
    chassis, tf, ex, flt = variant
    frames, start = _frames(period, tf)
    idx_max = max(d.index.max() for d in frames.values())
    first = start if start is not None else min(d.index.min() for d in frames.values())
    days = pd.date_range(pd.Timestamp(first).floor("D"), pd.Timestamp(idx_max).floor("D"), freq="D")
    n_sig, n_tr = 0, 0
    if chassis == "lab":
        trades = {}
        for coin, d in frames.items():
            side = sl.filtered(pd.Series(sides[coin], index=d.index).astype(int), d, flt)
            t = sl.simulate(d, side, ex, sl.HOLD[tf])
            trades[coin] = t[t["time"] >= first] if start is not None else t
            n_tr += len(trades[coin])
        b = sl.basket(trades, first, idx_max)
    else:
        tot = pd.Series(0.0, index=days)
        for coin, d in frames.items():
            s = sl.filtered(pd.Series(sides[coin], index=d.index).astype(int), d, flt)
            per_day = pd.Timedelta("1D") / (d.index[1] - d.index[0])
            hp = held_position(s)
            n_tr += int((hp.diff().fillna(0) != 0)[hp.index >= first].sum())
            w = bv.sticky(hp * bv.vol_weight(d, per_day))
            tot = tot.add(bv.continuous_daily(d, w, bv.funding(coin)).reindex(days, fill_value=0.0), fill_value=0.0)
        b = tot / len(frames)
    for coin, d in frames.items():
        n_sig += int((sides[coin][(d.index >= first)] != 0).sum())
    eq = (1 + b).cumprod()
    return rule, period, {"annual_pct": round(float(b.mean()) * 365 * 100, 2), "max_dd_pct": round(float((eq / eq.cummax() - 1).min()) * 100, 2),
                          "trades_or_flips": n_tr, "signals": n_sig}


def run(workers: int = 10) -> dict:
    jobs = []
    for period in PERIODS:
        coins = sorted(sl.load(PERIODS[period]).keys())
        jobs += [(period, tf, coin) for tf in CLOCKS for coin in coins]
    sides: Dict = {}
    with ProcessPoolExecutor(workers) as pool:
        for period, tf, coin, s in pool.map(_sides_job, jobs, chunksize=1):
            for rule, arr in s.items():
                sides.setdefault((rule, period, tf), {})[coin] = arr
        # build grid: every rule x 24 variants
        grid_jobs = [(rule, v, "build", sides[(rule, "build", v[1])], [None]) for rule in RULES for v in VARIANTS]
        grid = [{"rule": r, "chassis": v[0], "clock": v[1], "exit": v[2], "filter": v[3], "sharpe": round(x[0], 3)}
                for r, v, _, _, x in pool.map(_book_job, grid_jobs)]
        df = pd.DataFrame(grid)
        best = df.sort_values("sharpe", ascending=False).groupby("rule").head(1).set_index("rule")
        out = {"cluster": 237, "variants": len(df), "build_sharpe_sd": round(float(df["sharpe"].std()), 3), "inventory": INVENTORY,
               "grid": grid, "chosen": {}, "held": {}}
        held_jobs = []
        chunks = [list(range(SEED + k, SEED + k + 10)) for k in range(0, CONTROL_DRAWS, 10)]
        for rule, row in best.iterrows():
            v = (row["chassis"], row["clock"], row["exit"], row["filter"])
            out["chosen"][rule] = {"variant": list(v), "build_sharpe": float(row["sharpe"])}
            for period in ("test", "y2026"):
                held_jobs.append((rule, v, period, sides[(rule, period, v[1])], [None]))
                held_jobs += [(rule, v, period, sides[(rule, period, v[1])], ch) for ch in chunks]
        res: Dict = {}
        for rule, v, period, seeds, x in pool.map(_book_job, held_jobs):
            cell = res.setdefault((rule, period), {"real": None, "ctrl": []})
            if seeds == [None]:
                cell["real"] = x[0]
            else:
                cell["ctrl"] += x
        stat_jobs = [(rule, tuple(out["chosen"][rule]["variant"]), p, sides[(rule, p, out["chosen"][rule]["variant"][1])])
                     for rule in out["chosen"] for p in ("build", "test", "y2026")]
        stats = {(r, p): s for r, p, s in pool.map(_stats_job, stat_jobs)}
    for rule in out["chosen"]:
        h = {}
        for period in ("test", "y2026"):
            cell = res[(rule, period)]
            h[period] = {"sharpe": round(cell["real"], 3), "control_p95": round(float(np.percentile(cell["ctrl"], 95)), 3),
                         "controls": len(cell["ctrl"]), **stats[(rule, period)]}
        h["build"] = {"sharpe": out["chosen"][rule]["build_sharpe"], **stats[(rule, "build")]}
        h["pass"] = bool(h["test"]["sharpe"] >= PASS_TEST and h["test"]["sharpe"] > h["test"]["control_p95"]
                         and h["y2026"]["sharpe"] >= PASS_2026 and h["y2026"]["sharpe"] > h["y2026"]["control_p95"])
        out["held"][rule] = h
    out["any_pass"] = any(h["pass"] for h in out["held"].values())
    return out


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=10)
    a = ap.parse_args()
    r = run(min(a.workers, 10))
    Path("reports").mkdir(exist_ok=True)
    Path("reports/bot_rules_237.json").write_text(json.dumps(r, indent=1, default=str), encoding="utf-8")
    print("variants", r["variants"], "build Sharpe sd", r["build_sharpe_sd"])
    for rule, c in r["chosen"].items():
        h = r["held"][rule]
        print(f"{rule:22s} {' '.join(c['variant']):26s} build {h['build']['sharpe']:+.2f} | test {h['test']['sharpe']:+.2f} (p95 {h['test']['control_p95']:+.2f}) "
              f"| 2026 {h['y2026']['sharpe']:+.2f} (p95 {h['y2026']['control_p95']:+.2f}) {'PASS' if h['pass'] else 'fail'}")
