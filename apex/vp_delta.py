"""Trial cluster 210: absorption at the volume profile's point of control, as order-flow traders teach it. Rules are in docs/HL_EDGE.md section 35, committed before any trade was simulated.

python -m apex.vp_delta run                                  development only
python -m apex.vp_delta run --open-holdout                   opens the locked 2026 minutes, once
"""
from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np
import pandas as pd
from numba import njit

NAME = "vp_absorption"
COINS = ("BTC", "ETH", "SOL", "BNB", "XRP", "DOGE", "ADA", "AVAX", "LINK", "SUI")
M1 = Path("data/m1")
OPENED = Path("reports/vp_delta_holdouts_opened.txt")
DEV = ("2024-01-02", "2025-12-31")
HOLD = ("2026-01-01", "2026-09-30")

PROFILE_MIN, BINS = 1440, 60      # the profile is the 24 hours before each hour, in 60 price bins
WINDOW = 5                        # minutes of delta read at the touch
DELTA_RATIO = 0.30                # taker buying less selling over all taker dollars; about the most one-sided tenth
STOP_BUFFER, MIN_STOP = 2e-4, 10e-4
TARGET_R, MAX_HOLD = 2.0, 240
RISK = 0.005                      # capital at risk a trade, notional capped at capital
COST_RT = 13e-4                   # taker 4.5 bp and 2 bp slippage a side, as the earlier minute tests
LOW_COST_RT = 3e-4                # a cheap venue, reported for information, never a gate
CONTROL_SEEDS = 20


@njit(cache=True)
def poc_by_hour(close, high, low, vol, minute_of_hour):
    """Each minute gets the point of control of the 1440 minutes before its hour began, so it reads nothing from its own hour."""
    n = len(close)
    out = np.full(n, np.nan)
    cur = np.nan
    for i in range(n):
        if minute_of_hour[i] == 0:
            cur = np.nan
            if i >= PROFILE_MIN:
                lo, hi = np.inf, -np.inf
                for j in range(i - PROFILE_MIN, i):
                    if low[j] < lo:
                        lo = low[j]
                    if high[j] > hi:
                        hi = high[j]
                if hi > lo:
                    acc = np.zeros(BINS)
                    w = (hi - lo) / BINS
                    for j in range(i - PROFILE_MIN, i):
                        k = int((close[j] - lo) / w)
                        k = min(max(k, 0), BINS - 1)
                        acc[k] += vol[j]
                    cur = lo + (np.argmax(acc) + 0.5) * w
        out[i] = cur
    return out


@njit(cache=True)
def delta_ratio(vol, taker_buy):
    n = len(vol)
    out = np.full(n, np.nan)
    for i in range(WINDOW - 1, n):
        d, q = 0.0, 0.0
        for j in range(i - WINDOW + 1, i + 1):
            d += 2.0 * taker_buy[j] - vol[j]
            q += vol[j]
        if q > 0:
            out[i] = d / q
    return out


@njit(cache=True)
def setups(o, h, l, c, poc, ratio, hour_id):
    """Side of a setup at the close of each minute: +1 sellers hit the level from above and failed, -1 buyers hit it from below and failed."""
    n = len(c)
    side = np.zeros(n, dtype=np.int8)
    for t in range(WINDOW, n):
        p = poc[t]
        if np.isnan(p) or np.isnan(ratio[t]) or hour_id[t - WINDOW] != hour_id[t]:
            continue
        if c[t - WINDOW] > p and l[t] <= p and c[t] > p and ratio[t] <= -DELTA_RATIO:
            side[t] = 1
        elif c[t - WINDOW] < p and h[t] >= p and c[t] < p and ratio[t] >= DELTA_RATIO:
            side[t] = -1
    return side


@njit(cache=True)
def simulate(o, h, l, c, sig, hour_id, lag, cost_rt):
    """One position at a time, at most one entry an hour. Entry at the open `lag` minutes after the next. Stop beyond the window's extreme, target 2R, out after 240 minutes. A minute touching both counts as the stop. Returns entry index, return on capital and R for each trade."""
    n = len(c)
    ent = np.empty(n, dtype=np.int64)
    ret = np.empty(n)
    rr = np.empty(n)
    k = 0
    t = WINDOW
    last_hour = -1
    while t < n - 1 - lag:
        s = sig[t]
        if s == 0 or hour_id[t] == last_hour:
            t += 1
            continue
        e = t + 1 + lag
        px = o[e]
        if s > 0:
            ext = l[t - WINDOW + 1]
            for j in range(t - WINDOW + 1, t + 1):
                ext = min(ext, l[j])
            stop = ext * (1 - STOP_BUFFER)
            dist = max((px - stop) / px, MIN_STOP)
            stop = px * (1 - dist)
        else:
            ext = h[t - WINDOW + 1]
            for j in range(t - WINDOW + 1, t + 1):
                ext = max(ext, h[j])
            stop = ext * (1 + STOP_BUFFER)
            dist = max((stop - px) / px, MIN_STOP)
            stop = px * (1 + dist)
        target = px * (1 + s * TARGET_R * dist)
        out = c[min(e + MAX_HOLD - 1, n - 1)]
        x = min(e + MAX_HOLD - 1, n - 1)
        for j in range(e, min(e + MAX_HOLD, n)):
            if (s > 0 and l[j] <= stop) or (s < 0 and h[j] >= stop):
                out, x = stop, j
                break
            if (s > 0 and h[j] >= target) or (s < 0 and l[j] <= target):
                out, x = target, j
                break
        notional = min(RISK / dist, 1.0)
        move = s * (out / px - 1)
        ent[k] = e
        ret[k] = notional * (move - cost_rt)
        rr[k] = move / dist
        k += 1
        last_hour = hour_id[t]
        t = x + 1
    return ent[:k], ret[:k], rr[:k]


def random_sides(sig: np.ndarray, rng: np.random.Generator) -> np.ndarray:
    """Same moments, a coin flip for the side. Its stop then sits beyond the window's other extreme."""
    out = np.zeros_like(sig)
    on = sig != 0
    out[on] = rng.choice(np.array([-1, 1], dtype=sig.dtype), on.sum())
    return out


def coin_arrays(coin: str, root: Path = M1) -> dict:
    d = pd.read_parquet(root / f"{coin}.parquet")
    idx = d.index
    a = {k: d[k].to_numpy(np.float64) for k in ("open", "high", "low", "close", "qvol", "tbq")}
    hour_id = (idx.asi8 // 3_600_000_000_000).astype(np.int64)
    poc = poc_by_hour(a["close"], a["high"], a["low"], a["qvol"], idx.minute.to_numpy(np.int64))
    ratio = delta_ratio(a["qvol"], a["tbq"])
    sig = setups(a["open"], a["high"], a["low"], a["close"], poc, ratio, hour_id)
    return {"idx": idx, "o": a["open"], "h": a["high"], "l": a["low"], "c": a["close"], "hour": hour_id, "sig": sig}


def book(frames: dict, dates, lag: int = 0, cost_rt: float = COST_RT, sides=None):
    """Daily return on capital of all coins together, by the entry's day, and the trades."""
    days = pd.date_range(*dates, freq="D")
    daily = pd.Series(0.0, index=days)
    rows = []
    for coin, f in frames.items():
        sig = f["sig"] if sides is None else sides[coin]
        ent, ret, rr = simulate(f["o"], f["h"], f["l"], f["c"], sig, f["hour"], lag, cost_rt)
        when = f["idx"][ent].normalize()
        keep = (when >= days[0]) & (when <= days[-1])
        daily = daily.add(pd.Series(ret[keep], index=when[keep]).groupby(level=0).sum(), fill_value=0.0)
        rows.append(pd.DataFrame({"coin": coin, "day": when[keep], "ret": ret[keep], "R": rr[keep], "side": sig[ent - 1 - lag][keep]}))
    return daily.reindex(days, fill_value=0.0), pd.concat(rows, ignore_index=True)


def sharpe(d: pd.Series) -> float:
    return float(d.mean() / d.std() * np.sqrt(365)) if d.std() > 0 else 0.0


def judge(frames: dict, dates) -> bool:
    base, trades = book(frames, dates)
    late = book(frames, dates, lag=1)[0]
    dbl = book(frames, dates, cost_rt=2 * COST_RT)[0]
    cheap, cheap_t = book(frames, dates, cost_rt=LOW_COST_RT)
    free = book(frames, dates, cost_rt=0.0)[0]
    ctrl = []
    for s in range(CONTROL_SEEDS):
        g = np.random.default_rng(210_000 + s)
        ctrl.append(sharpe(book(frames, dates, sides={k: random_sides(f["sig"], g) for k, f in frames.items()})[0]))
    ctrl = np.array(ctrl)
    sr = sharpe(base)
    bar = ctrl.mean() + 2 * ctrl.std()
    ok = sr > 0.75 and sharpe(late) > 0 and sharpe(dbl) > 0 and sr > bar and len(trades) >= 100
    yearly = {int(y): round(sharpe(g), 2) for y, g in base.groupby(base.index.year)}
    print(f"{NAME} {dates[0]} to {dates[1]}: {len(trades)} trades, {len(trades) / max(len(base), 1):.1f} a day, long share {(trades.side > 0).mean():.0%}")
    print(f"  Sharpe {sr:.2f}, a year {base.mean() * 365:+.1%}, by year {yearly}")
    print(f"  mean R {trades.R.mean():+.3f} before cost, win rate {(trades.R > 0).mean():.1%}, mean net a trade {trades.ret.mean() * 1e4:+.2f} bp of capital")
    print(f"  one minute late {sharpe(late):.2f}, double cost {sharpe(dbl):.2f}, before cost {sharpe(free):.2f}, at 3 bp {sharpe(cheap):.2f} (information only)")
    print(f"  random sides at the same moments: mean {ctrl.mean():.2f}, sd {ctrl.std():.2f}, best {ctrl.max():.2f}, bar {bar:.2f}")
    print(f"  by coin: { {c: round(sharpe(g.groupby('day').ret.sum().reindex(base.index, fill_value=0.0)), 2) for c, g in trades.groupby('coin')} }")
    print(f"  {'passes' if ok else 'fails'}")
    return ok


def run(open_holdout: bool = False) -> None:
    frames = {c: coin_arrays(c) for c in COINS}
    ok = judge(frames, DEV)
    if open_holdout:
        if not ok:
            raise SystemExit(f"{NAME} did not pass development, so the 2026 minutes stay locked")
        OPENED.parent.mkdir(parents=True, exist_ok=True)
        if OPENED.exists() and NAME in OPENED.read_text(encoding="utf-8").split():
            print("note: opened before, so this repeats the same numbers and is not new evidence")
        with open(OPENED, "a", encoding="utf-8") as f:
            f.write(NAME + "\n")
        judge(frames, HOLD)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("what", choices=["run"])
    ap.add_argument("--open-holdout", action="store_true")
    a = ap.parse_args()
    run(a.open_holdout)
