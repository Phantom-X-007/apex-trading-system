"""Causal technical indicators.

Every function returns a Series aligned to the input index where value[t] depends only on
data at or before t. Recursive indicators use numba loops. Smoothing follows the MetaTrader
conventions the original EAs were tuned on (Wilder RSI/ATR/ADX, LWMA-based Hull).
"""
from __future__ import annotations

import numpy as np
import pandas as pd
from numba import njit


# --------------------------------------------------------------------------- basics
def sma(s: pd.Series, n: int) -> pd.Series:
    return s.rolling(n, min_periods=n).mean()


def ema(s: pd.Series, n: int) -> pd.Series:
    return s.ewm(span=n, adjust=False, min_periods=n).mean()


def wma(s: pd.Series, n: int) -> pd.Series:
    """Linear-weighted MA (MT5 MODE_LWMA); newest bar has weight n."""
    x = s.to_numpy(dtype=float)
    w = np.arange(1, n + 1, dtype=float)
    out = np.full(x.shape[0], np.nan)
    if x.shape[0] >= n:
        out[n - 1:] = np.convolve(x, w[::-1], mode="valid") / w.sum()
    return pd.Series(out, index=s.index)


@njit(cache=True)
def _wilder(x: np.ndarray, n: int) -> np.ndarray:
    out = np.full(x.shape[0], np.nan)
    acc = 0.0
    cnt = 0
    for i in range(x.shape[0]):
        v = x[i]
        if np.isnan(v):
            continue
        if cnt < n:
            acc += v
            cnt += 1
            if cnt == n:
                out[i] = acc / n
        else:
            prev = out[i - 1] if not np.isnan(out[i - 1]) else acc / n
            out[i] = prev + (v - prev) / n
    return out


def wilder(s: pd.Series, n: int) -> pd.Series:
    return pd.Series(_wilder(s.to_numpy(dtype=float), n), index=s.index)


def true_range(df: pd.DataFrame) -> pd.Series:
    pc = df["close"].shift(1)
    tr = pd.concat([df["high"] - df["low"], (df["high"] - pc).abs(), (df["low"] - pc).abs()], axis=1).max(axis=1)
    tr.iloc[0] = df["high"].iloc[0] - df["low"].iloc[0]
    return tr


def atr(df: pd.DataFrame, n: int = 14) -> pd.Series:
    """MT5 iATR uses a simple moving average of true range."""
    return sma(true_range(df), n)


def atr_wilder(df: pd.DataFrame, n: int = 14) -> pd.Series:
    return wilder(true_range(df), n)


def rsi(close: pd.Series, n: int = 14) -> pd.Series:
    d = close.diff()
    up = wilder(d.clip(lower=0).fillna(0.0), n)
    dn = wilder((-d).clip(lower=0).fillna(0.0), n)
    rs = up / dn.replace(0, np.nan)
    out = 100 - 100 / (1 + rs)
    return out.where(dn != 0, 100.0).where(up.notna())


def macd(close: pd.Series, fast=12, slow=26, signal=9):
    line = ema(close, fast) - ema(close, slow)
    sig = ema(line, signal)
    return line, sig, line - sig


def adx(df: pd.DataFrame, n: int = 14):
    """Returns (adx, +DI, -DI) with Wilder smoothing."""
    up = df["high"].diff()
    dn = -df["low"].diff()
    plus_dm = pd.Series(np.where((up > dn) & (up > 0), up, 0.0), index=df.index)
    minus_dm = pd.Series(np.where((dn > up) & (dn > 0), dn, 0.0), index=df.index)
    tr = wilder(true_range(df), n)
    pdi = 100 * wilder(plus_dm, n) / tr
    mdi = 100 * wilder(minus_dm, n) / tr
    dx = 100 * (pdi - mdi).abs() / (pdi + mdi).replace(0, np.nan)
    return wilder(dx.fillna(0.0), n), pdi, mdi


# --------------------------------------------------------------------------- trend
def hma(close: pd.Series, n: int = 55, divisor: float = 2.0) -> pd.Series:
    """Hull MA: WMA(2*WMA(n/div) - WMA(n), sqrt(n)). The MQL `HullMA(55, 2.0)` handle."""
    half = max(int(round(n / divisor)), 1)
    raw = 2 * wma(close, half) - wma(close, n)
    return wma(raw, max(int(round(np.sqrt(n))), 1))


def hull_trend(close: pd.Series, n: int = 55, divisor: float = 2.0) -> pd.Series:
    """+1 when the Hull line is rising (MQL colour buffer 1), -1 when falling, carry on flat."""
    h = hma(close, n, divisor)
    d = np.sign(h.diff())
    return d.replace(0, np.nan).ffill().fillna(0).astype(int)


@njit(cache=True)
def _donchian_trend(high, low, close, n):
    out = np.zeros(close.shape[0], dtype=np.int64)
    state = 0
    for i in range(close.shape[0]):
        if i >= n:
            hh = high[i - n:i].max()
            ll = low[i - n:i].min()
            if close[i] > hh:
                state = 1
            elif close[i] < ll:
                state = -1
        out[i] = state
    return out


def donchian_trend(df: pd.DataFrame, n: int = 20) -> pd.Series:
    """Donchian trend ribbon state (the MQL `Ribbon(20)` buffer 21):
    +1 after a close above the prior n-bar high, -1 after a close below the prior n-bar low."""
    return pd.Series(
        _donchian_trend(df["high"].to_numpy(float), df["low"].to_numpy(float), df["close"].to_numpy(float), n),
        index=df.index,
    )


def donchian_ribbon_score(df: pd.DataFrame, n: int = 20, lines: int = 10) -> pd.Series:
    """Average of Donchian trend states for lengths n, n-1 .. n-lines+1, in [-1, 1]."""
    acc = sum(donchian_trend(df, max(n - k, 2)) for k in range(lines))
    return acc / lines


@njit(cache=True)
def _supertrend(high, low, close, atr_arr, factor):
    n = close.shape[0]
    st = np.full(n, np.nan)
    direction = np.zeros(n, dtype=np.int64)
    upper = np.nan
    lower = np.nan
    d = 1
    for i in range(n):
        a = atr_arr[i]
        if np.isnan(a):
            continue
        mid = (high[i] + low[i]) / 2
        bu = mid + factor * a
        bl = mid - factor * a
        if np.isnan(upper):
            upper, lower = bu, bl
        else:
            upper = bu if (bu < upper or close[i - 1] > upper) else upper
            lower = bl if (bl > lower or close[i - 1] < lower) else lower
        if d == 1 and close[i] < lower:
            d = -1
        elif d == -1 and close[i] > upper:
            d = 1
        direction[i] = d
        st[i] = lower if d == 1 else upper
    return st, direction


def supertrend(df: pd.DataFrame, n: int = 14, factor: float = 2.5):
    a = atr_wilder(df, n).to_numpy(float)
    st, d = _supertrend(df["high"].to_numpy(float), df["low"].to_numpy(float), df["close"].to_numpy(float), a, factor)
    return pd.Series(st, index=df.index), pd.Series(d, index=df.index)


@njit(cache=True)
def _frama(high, low, close, n, min_a, max_a):
    out = np.full(close.shape[0], np.nan)
    dim = np.full(close.shape[0], np.nan)
    w = max(int(round(n / 2.0)), 1)
    prev = np.nan
    for i in range(close.shape[0]):
        if i < n - 1:
            continue
        hh1 = high[i - n + 1:i + 1].max()
        ll1 = low[i - n + 1:i + 1].min()
        hh2 = high[i - w + 1:i + 1].max()
        ll2 = low[i - w + 1:i + 1].min()
        d = 1.0
        if hh2 - ll2 > 0 and hh1 - ll1 > 0:
            d = np.log((hh1 - ll1) / (hh2 - ll2)) / np.log(2.0)
        alpha = np.exp(-4.6 * (d - 1.0))
        alpha = min(max(alpha, min_a), max_a)
        prev = close[i] if np.isnan(prev) else alpha * close[i] + (1 - alpha) * prev
        out[i] = prev
        dim[i] = d
    return out, dim


def frama(df: pd.DataFrame, n: int = 16, min_alpha: float = 0.01, max_alpha: float = 1.0):
    """Fractal adaptive MA (as FRAMA-V3). Returns (frama, fractal_dimension_proxy)."""
    f, d = _frama(df["high"].to_numpy(float), df["low"].to_numpy(float), df["close"].to_numpy(float), n, min_alpha, max_alpha)
    return pd.Series(f, index=df.index), pd.Series(d, index=df.index)


@njit(cache=True)
def _fisher(high, low, close, n):
    out = np.full(close.shape[0], np.nan)
    sm = 0.0
    for i in range(close.shape[0]):
        if i < n - 1:
            continue
        mn = low[i - n + 1:i + 1].min()
        mx = high[i - n + 1:i + 1].max()
        v = 0.0
        if mx - mn > 0:
            v = 0.33 * 2.0 * ((close[i] - mn) / (mx - mn) - 0.5)
        sm = 0.67 * sm + 0.33 * v
        sm = min(max(sm, -0.999), 0.999)
        out[i] = 0.5 * np.log((1 + sm) / (1 - sm))
    return out


def fisher(df: pd.DataFrame, n: int = 10) -> pd.Series:
    return pd.Series(_fisher(df["high"].to_numpy(float), df["low"].to_numpy(float), df["close"].to_numpy(float), n), index=df.index)


# --------------------------------------------------------------------------- regime stats
def efficiency_ratio(close: pd.Series, n: int = 20) -> pd.Series:
    """Kaufman ER: |net move| / path length, in [0, 1]. High = trending."""
    net = (close - close.shift(n)).abs()
    path = close.diff().abs().rolling(n, min_periods=n).sum()
    return net / path.replace(0, np.nan)


def pct_rank(s: pd.Series, n: int = 500) -> pd.Series:
    """Rolling percentile rank of the latest value within its trailing window, in [0, 1]."""
    return s.rolling(n, min_periods=max(n // 4, 20)).rank(pct=True)


def realized_vol(close: pd.Series, n: int = 48) -> pd.Series:
    return np.log(close).diff().rolling(n, min_periods=n).std()


def run_length(state: pd.Series) -> pd.Series:
    """Number of consecutive bars the state has held its current value (1 on a change)."""
    grp = (state != state.shift()).cumsum()
    return state.groupby(grp).cumcount() + 1
