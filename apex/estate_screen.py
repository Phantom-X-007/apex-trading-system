"""Cluster 218: one screen for every remaining entry rule in the estate. Does the entry say anything about what comes next?

An entry with no direction cannot be saved by its exits, so this asks only that, the same way for every rule, before any of them gets a full
rebuild with its own stops and targets (as SuperATR got in clusters 211 and 214).

Rules (docs/ESTATE_LEDGER.md has the source and defects of each). Pine sources from HQ/03_TRADING/Params_and_Algos, ai-trading-robot from
HQ/03_TRADING/Bots/ai-trading-robot/apps/trading-engine/trading/signals/signal_generator.py. Defaults as shipped; known unit errors kept, because
this screens the rules as written:
  bayesian_trend     ChartPrime: posterior from four MA trends crossing 0.5
  linreg_channel     3-bar pivot low below the lower regression band (long), pivot high above the upper (short)
  ufatf              MACD cross with QQE and RSI over 50 inside the bands (long); close above the upper band with RSI under 50 (short)
  refined_gold       the "Bayesian" score of Fast-trend-custom and Ai-gold-sense, with the volume filter and engulfing or momentum
  super_volume       direction flips of its one-sided SuperTrend
  robot_momentum     ai-trading-robot: RSI 30..70 and rising, MACD histogram positive and rising, close 1 % over SMA20, volume 1.2x (all four)
  robot_reversion    ai-trading-robot: RSI under 35, close at the lower band, Stochastic K under 25 (all three), and the mirror for shorts
  robot_breakout     ai-trading-robot: close over the 20-bar Donchian high after a high at or under it, volume 1.5x, and the mirror
Registered before any result (2026-11-08):
  data      1-hour bars: PAXG (Binance spot, data/PAXGUSDT_M5.csv) 2024-06..2025-02; BTC and ETH perps (data/m1) 2024-01..2025-12. No 2026
  measure   each entry's return from the next bar's open over 4 and 24 bars, signed by its side, non-overlapping per rule and market
  control   as many trades as the rule made, at random bars with random sides, 500 draws
  rebuild   a rule earns a full rebuild when, at 24 bars, its mean beats 2 x 10 bp and the control's 95th percentile on at least two of the three markets
One trial cluster for the screen. A rebuild is its own cluster.

python -m apex.estate_screen
"""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Callable, Dict

import numpy as np
import pandas as pd

from . import tv_gold as g

HOLDS = (4, 24)
DRAWS = 500
COST_BP = 10.0


def _ema(x, n):
    return x.ewm(span=n, adjust=False).mean()


def _vwma(x, v, n):
    return (x * v).rolling(n).sum() / v.rolling(n).sum()


def bayesian_trend(d, length=60, gap_len=20, gap=10):
    src = (d["high"] + d["low"] + d["close"]) / 3
    v = d["volume"]

    def sig(s):
        out = pd.Series(0.0, index=s.index)
        for k in range(gap, gap - 10, -1):
            out = out.where(~((s >= s.shift(k)) & (out == 0)), round(1 - (gap - k) * 0.1, 1))
        return _ema(out, 4)
    fast = length - gap_len

    def dema(s, n):
        e = _ema(s, n)
        return _ema(2 * e - _ema(e, n), n)
    slow = [_ema(src, length), src.rolling(length).mean(), dema(src, length), _vwma(src, v, length)]
    quick = [_ema(src, fast), src.rolling(fast).mean(), dema(_ema(src, fast), fast), _vwma(src, v, fast)]
    up = sum(sig(s) for s in slow) / 4
    lk = sum(sig(s) for s in quick) / 4
    post = (up * lk / (up * lk + (1 - up) * (1 - lk))).fillna(0)
    side = pd.Series(0, index=d.index)
    side[(post > 0.5) & (post.shift() <= 0.5)] = 1
    side[(post < 0.5) & (post.shift() >= 0.5)] = -1
    return side


def linreg_channel(d, window=150, dev=3.0):
    c = d["close"]
    x = np.arange(1, window + 1, dtype=float)
    w = c.rolling(window).apply(lambda y: np.polyfit(x, y[::-1], 1)[1] if np.isfinite(y).all() else np.nan, raw=True)  # intercept, newest first as Pine
    slope = c.rolling(window).apply(lambda y: np.polyfit(x, y[::-1], 1)[0] if np.isfinite(y).all() else np.nan, raw=True)
    mid = w + slope
    band = (d["high"] - d["low"]).ewm(alpha=1 / window, adjust=False).mean() * dev
    piv_lo = (d["low"].shift(3) == d["low"].rolling(7).min())          # a 3,3 pivot, known 3 bars after it
    piv_hi = (d["high"].shift(3) == d["high"].rolling(7).max())
    side = pd.Series(0, index=d.index)
    side[piv_lo & (c < mid - band)] = 1
    side[piv_hi & (c > mid + band)] = -1
    return side


def ufatf(d):
    c = d["close"]
    sd, m = c.rolling(20).std(ddof=0), c.rolling(20).mean()
    up_b, lo_b = m + 2 * sd, m - 2 * sd
    rsi = g._rsi(c, 14)
    qqe = _ema(rsi, 7)
    macd = _ema(c, 12) - _ema(c, 26)
    sl = macd.rolling(9).mean()
    long_ = (macd > sl) & (macd.shift() <= sl.shift()) & (qqe > rsi) & (rsi > 50) & (c > lo_b) & (c < up_b)
    short = (c > up_b) & (qqe < rsi) & (rsi < 50)
    return pd.Series(0, index=d.index).where(~long_, 1).where(~short, -1)


def refined_gold(d, n=14, thr=0.6):
    src = (d["high"] + d["low"] + d["close"]) / 3
    ef, es = _ema(src, n), _ema(src, n * 2)
    score = (((src > ef).astype(int) + (ef > es).astype(int)).rolling(n).mean()) / thr
    up, dn = score, 1 - score
    c, o = d["close"], d["open"]
    vol = d["volume"] > d["volume"].rolling(20).mean()
    mom = c - c.shift(n)
    bull = (o.shift() > c.shift()) & (c > o) & (c > o.shift())
    bear = (o.shift() < c.shift()) & (c < o) & (c < o.shift())
    long_ = (up > thr) & vol & (bull | (mom > 0))
    short = (dn > thr) & vol & (bear | (mom < 0))
    s = pd.Series(0, index=d.index).where(~long_, 1).where(~short, -1)
    return s.where(s != s.shift(), 0)                                    # a new signal, not every bar of a standing one


def super_volume(d, n=10, factor=3.0):
    st = d["close"].rolling(n).mean() + factor * g.atr(d, n)
    c = d["close"].to_numpy()
    s = st.to_numpy()
    dirn = np.ones(len(c))
    for i in range(1, len(c)):
        dirn[i] = -1 if (dirn[i - 1] == 1 and c[i] < s[i]) else (1 if (dirn[i - 1] == -1 and c[i] > s[i]) else dirn[i - 1])
    dirn = pd.Series(dirn, index=d.index)
    return (dirn.where(dirn != dirn.shift(), 0)).fillna(0).astype(int)


def _stoch_k(d, n=14, k=3):
    lo, hi = d["low"].rolling(n).min(), d["high"].rolling(n).max()
    return (100 * (d["close"] - lo) / (hi - lo)).rolling(k).mean()


def robot_momentum(d):
    c = d["close"]
    rsi = g._rsi(c, 14)
    macd = _ema(c, 12) - _ema(c, 26)
    hist = macd - _ema(macd, 9)
    sma = c.rolling(20).mean()
    vr = d["volume"] / d["volume"].rolling(20).mean()
    long_ = (rsi > 30) & (rsi < 70) & (rsi > rsi.shift()) & (hist > 0) & (hist > hist.shift()) & (c > sma * 1.01) & (vr > 1.2)
    short = (rsi > 30) & (rsi < 70) & (rsi < rsi.shift()) & (hist < 0) & (hist < hist.shift()) & (c < sma * 0.99) & (vr > 1.2)
    s = pd.Series(0, index=d.index).where(~long_, 1).where(~short, -1)
    return s.where(s != s.shift(), 0)


def robot_reversion(d):
    c = d["close"]
    rsi, k = g._rsi(c, 14), _stoch_k(d)
    sd, m = c.rolling(20).std(ddof=0), c.rolling(20).mean()
    long_ = (rsi < 35) & (c <= m - 2 * sd) & (k < 25)
    short = (rsi > 65) & (c >= m + 2 * sd) & (k > 75)
    s = pd.Series(0, index=d.index).where(~long_, 1).where(~short, -1)
    return s.where(s != s.shift(), 0)


def robot_breakout(d, n=20):
    c, h, l = d["close"], d["high"], d["low"]
    up, lo = h.rolling(n).max().shift(), l.rolling(n).min().shift()
    vr = d["volume"] / d["volume"].rolling(20).mean()
    long_ = (c > up) & (h.shift() <= up) & (vr > 1.5)
    short = (c < lo) & (l.shift() >= lo) & (vr > 1.5)
    return pd.Series(0, index=d.index).where(~long_, 1).where(~short, -1)


# The market each rule was written for, from its source (title, defaults, the chart the owner ran it on). The screen ran every rule on all three
# markets to see whether an entry carries direction at all; a rule's verdict reads its own market first, and only that market can earn it a rebuild.
DESIGN_MARKET = {"bayesian_trend": "any", "linreg_channel": "any", "ufatf": "gold", "refined_gold": "gold", "super_volume": "any",
                 "robot_momentum": "crypto", "robot_reversion": "crypto", "robot_breakout": "crypto", "utqf": "gold", "scalper_dd": "any"}
RULES: Dict[str, Callable] = {"bayesian_trend": bayesian_trend, "linreg_channel": linreg_channel, "ufatf": ufatf, "refined_gold": refined_gold,
                              "super_volume": super_volume, "robot_momentum": robot_momentum, "robot_reversion": robot_reversion, "robot_breakout": robot_breakout}


def markets() -> Dict[str, pd.DataFrame]:
    out = {}
    p = pd.read_csv("data/PAXGUSDT_M5.csv", parse_dates=["time"]).set_index("time").sort_index()
    p = p[(p.index >= "2024-06-01") & (p.index < "2025-03-01")]
    out["PAXG"] = p.resample("1h").agg({"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}).dropna()
    for coin in ("BTC", "ETH"):
        m = pd.read_parquet(f"data/m1/{coin}.parquet")
        m = m[(m.index >= "2024-01-01") & (m.index < "2026-01-01")].assign(volume=lambda x: x["qvol"] / x["close"])
        out[coin] = m.resample("1h").agg({"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}).dropna()
    return out


def forward(d: pd.DataFrame, side: pd.Series, hold: int) -> np.ndarray:
    o = d["open"].to_numpy()
    s = side.to_numpy()
    out, i = [], 0
    while i < len(s) - hold - 1:
        if s[i] != 0:
            out.append(s[i] * (o[i + 1 + hold] / o[i + 1] - 1) * 1e4)
            i += hold
        else:
            i += 1
    return np.asarray(out)


def screen(seed: int = 218) -> dict:
    rng = np.random.default_rng(seed)
    data = markets()
    out: Dict[str, dict] = {}
    for name, fn in RULES.items():
        row, wins = {}, 0
        for mk, d in data.items():
            side = fn(d).reindex(d.index).fillna(0).astype(int)
            rate = float((side != 0).mean())
            cell = {"entries": int((side != 0).sum())}
            for hold in HOLDS:
                r = forward(d, side, hold)
                o = d["open"].to_numpy()
                fwd = (o[1 + hold:] / o[1:-hold] - 1) * 1e4                     # every bar's forward return, for the control
                k = max(len(r), 1)
                ctrl = [float(np.mean(fwd[rng.integers(0, len(fwd), k)] * rng.choice([-1, 1], size=k))) for _ in range(DRAWS)]
                cell[f"h{hold}"] = {"n": int(len(r)), "mean_bp": round(float(r.mean()), 2) if len(r) else None,
                                    "t": round(float(r.mean() / r.std() * math.sqrt(len(r))), 2) if len(r) > 2 and r.std() > 0 else None,
                                    "control_p95": round(float(np.percentile(ctrl, 95)), 2)}
            h = cell["h24"]
            cell["clears"] = bool(h["mean_bp"] is not None and h["mean_bp"] > 2 * COST_BP and h["mean_bp"] > h["control_p95"])
            wins += cell["clears"]
            row[mk] = cell
        row["rebuild"] = wins >= 2
        out[name] = row
    return out


if __name__ == "__main__":
    r = screen()
    Path("reports").mkdir(exist_ok=True)
    Path("reports/estate_screen_218.json").write_text(json.dumps(r, indent=1), encoding="utf-8")
    for k, v in r.items():
        print(k.ljust(16), " | ".join(f"{m}: n {c['h24']['n']} mean {c['h24']['mean_bp']} t {c['h24']['t']} p95 {c['h24']['control_p95']}" for m, c in v.items() if m != "rebuild"), "REBUILD" if v["rebuild"] else "")


# ---------------------------------------------------------------------------------------------------------------- cluster 222: the last two complete Pine rules
def utqf(d, ema_len=20, sma_len=50, atr_thr=1.5):
    """UQTF: long when 'trending' (ATR in dollars over 1.5, as written) and above the EMA; short when 'ranging' and below the SMA."""
    c = d["close"]
    trending = g.atr(d, 14) > atr_thr
    long_ = trending & (c > _ema(c, ema_len))
    short = ~trending & (c < c.rolling(sma_len).mean())
    s = pd.Series(0, index=d.index).where(~long_, 1).where(~short, -1)
    return s.where(s != s.shift(), 0)


def scalper_dd(d, bb_len=20, bb_sd=2.0, ma_len=50, vol_mult=1.5, vwap_len=20):
    """Scalping with drawdown limits: a close outside the band against a VWAP and MA trend, on a volume spike (buy the dip in an uptrend)."""
    c = d["close"]
    tp = (d["high"] + d["low"] + c) / 3
    day = d.index.floor("D")
    vwap = (tp * d["volume"]).groupby(day).cumsum() / d["volume"].groupby(day).cumsum()
    m, sd = c.rolling(bb_len).mean(), c.rolling(bb_len).std(ddof=0)
    up = (vwap > vwap.rolling(vwap_len).mean()) & (c > c.rolling(ma_len).mean())
    dn = (vwap < vwap.rolling(vwap_len).mean()) & (c < c.rolling(ma_len).mean())
    spike = d["volume"] > d["volume"].rolling(bb_len).mean() * vol_mult
    long_ = (c < m - bb_sd * sd) & up & spike
    short = (c > m + bb_sd * sd) & dn & spike
    return pd.Series(0, index=d.index).where(~long_, 1).where(~short, -1)


RULES_222 = {"utqf": utqf, "scalper_dd": scalper_dd}
