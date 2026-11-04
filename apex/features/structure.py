"""Causal market-structure features (SMC concepts from the Mxwll / TTrades Pine work).

Pivots are only *known* k bars after they print, and that is how they are exposed here.
A naive centred-window pivot leaks the future and is the most common way SMC
backtests lie.
"""
from __future__ import annotations

import numpy as np
import pandas as pd
from numba import njit


@njit(cache=True)
def _structure(high, low, close, open_, k, ob_lookback):
    n = close.shape[0]
    sh = np.full(n, np.nan)          # last confirmed swing high (known at t)
    sl = np.full(n, np.nan)
    trend = np.zeros(n, dtype=np.int64)
    bos = np.zeros(n, dtype=np.int64)      # +1 bullish BoS, -1 bearish BoS
    choch = np.zeros(n, dtype=np.int64)    # +1 bullish change-of-character, -1 bearish
    ob_bull_top = np.full(n, np.nan)
    ob_bull_bot = np.full(n, np.nan)
    ob_bear_top = np.full(n, np.nan)
    ob_bear_bot = np.full(n, np.nan)
    cur_sh = np.nan
    cur_sl = np.nan
    sh_used = True
    sl_used = True
    st = 0
    bt = np.nan
    bb = np.nan
    rt = np.nan
    rb = np.nan
    for t in range(n):
        c = t - k                         # candidate pivot bar now confirmable
        if c - k >= 0:
            is_h = True
            is_l = True
            for j in range(c - k, c + k + 1):
                if j == c:
                    continue
                if high[j] >= high[c]:
                    is_h = False
                if low[j] <= low[c]:
                    is_l = False
            if is_h:
                cur_sh = high[c]
                sh_used = False
            if is_l:
                cur_sl = low[c]
                sl_used = False
        # structure breaks on close
        if not sh_used and not np.isnan(cur_sh) and close[t] > cur_sh:
            if st == 1:
                bos[t] = 1
            else:
                choch[t] = 1
            st = 1
            sh_used = True
            # bullish order block: last bearish candle in the impulse leg
            for j in range(t - 1, max(t - ob_lookback, 0) - 1, -1):
                if close[j] < open_[j]:
                    bt = high[j]
                    bb = low[j]
                    break
        if not sl_used and not np.isnan(cur_sl) and close[t] < cur_sl:
            if st == -1:
                bos[t] = -1
            else:
                choch[t] = -1
            st = -1
            sl_used = True
            for j in range(t - 1, max(t - ob_lookback, 0) - 1, -1):
                if close[j] > open_[j]:
                    rt = high[j]
                    rb = low[j]
                    break
        # invalidate order blocks that are traded through
        if not np.isnan(bb) and close[t] < bb:
            bt = np.nan
            bb = np.nan
        if not np.isnan(rt) and close[t] > rt:
            rt = np.nan
            rb = np.nan
        sh[t] = cur_sh
        sl[t] = cur_sl
        trend[t] = st
        ob_bull_top[t] = bt
        ob_bull_bot[t] = bb
        ob_bear_top[t] = rt
        ob_bear_bot[t] = rb
    return sh, sl, trend, bos, choch, ob_bull_top, ob_bull_bot, ob_bear_top, ob_bear_bot


@njit(cache=True)
def _fvg(high, low, close):
    n = close.shape[0]
    bt = np.full(n, np.nan)
    bb = np.full(n, np.nan)
    rt = np.full(n, np.nan)
    rb = np.full(n, np.nan)
    ct = np.nan
    cb = np.nan
    dt = np.nan
    db = np.nan
    for t in range(n):
        if t >= 2:
            if low[t] > high[t - 2]:
                ct = low[t]
                cb = high[t - 2]
            if high[t] < low[t - 2]:
                dt = low[t - 2]
                db = high[t]
        if not np.isnan(cb) and low[t] <= cb and not (t >= 2 and low[t] > high[t - 2]):
            ct = np.nan
            cb = np.nan
        if not np.isnan(dt) and high[t] >= dt and not (t >= 2 and high[t] < low[t - 2]):
            dt = np.nan
            db = np.nan
        bt[t] = ct
        bb[t] = cb
        rt[t] = dt
        rb[t] = db
    return bt, bb, rt, rb


def market_structure(df: pd.DataFrame, pivot_k: int = 5, ob_lookback: int = 20) -> pd.DataFrame:
    a = [df[c].to_numpy(float) for c in ("high", "low", "close", "open")]
    sh, sl, tr, bos, ch, obt, obb, ort, orb = _structure(a[0], a[1], a[2], a[3], pivot_k, ob_lookback)
    fbt, fbb, frt, frb = _fvg(a[0], a[1], a[2])
    return pd.DataFrame(
        {
            "swing_high": sh, "swing_low": sl, "ms_trend": tr, "bos": bos, "choch": ch,
            "ob_bull_top": obt, "ob_bull_bot": obb, "ob_bear_top": ort, "ob_bear_bot": orb,
            "fvg_bull_top": fbt, "fvg_bull_bot": fbb, "fvg_bear_top": frt, "fvg_bear_bot": frb,
        },
        index=df.index,
    )


def prior_day_levels(df: pd.DataFrame) -> pd.DataFrame:
    """Previous UTC day's high/low/close and the TTrades-style daily bias, known at the open of today."""
    day = df.index.floor("D")
    daily = df.groupby(day).agg(high=("high", "max"), low=("low", "min"), close=("close", "max"))
    daily["close"] = df.groupby(day)["close"].last()
    prev = daily.shift(1)
    prev2 = daily.shift(2)
    bias = pd.Series(0, index=daily.index, dtype=int)
    # Close beyond the prior range = continuation; raid of the prior extreme that closes back inside = reversal.
    bias[prev["close"] > prev2["high"]] = 1
    bias[prev["close"] < prev2["low"]] = -1
    bias[(prev["high"] > prev2["high"]) & (prev["close"] < prev2["high"]) & (prev["close"] >= prev2["low"])] = -1
    bias[(prev["low"] < prev2["low"]) & (prev["close"] > prev2["low"]) & (prev["close"] <= prev2["high"])] = 1
    out = pd.DataFrame({"pdh": prev["high"], "pdl": prev["low"], "pdc": prev["close"], "daily_bias": bias})
    return out.reindex(day).set_axis(df.index)
