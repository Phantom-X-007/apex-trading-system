"""Cluster 268: the rejection at a thin, one-sided price zone, as the "three profiles, one level" video teaches (docs/HL_EDGE.md section 99,
registered before running).

python -m apex.lvn_reject run                  development, 2024-01-02 to 2025-12-31, with its control
python -m apex.lvn_reject run --open-holdout   the 2026 minutes, once, if it passed

The teaching: volume says where it traded, delta who was aggressive, time (TPO) where the market spent its time. Line them up: a price zone
with little volume (a low-volume node), little time (single prints) and a one-sided burst of aggression (a delta outlier) was crossed fast
by one side. When price comes back, the other side "pushes in and gets absorbed", and the first side keeps control. Cluster 210 tested
absorption at the point of control and found no direction in it; this is a different level (the thin zone, not the busiest price) and a
different read (the zone's own history, not delta at the touch).

The rule, each coin, data/m1 (Binance perps, 1-minute bars with taker buying), zones rebuilt at each UTC day's start from the last three days:
- Profile by close in 60 bins over the three days' range: dollars per bin; time per bin as the number of 30-minute periods whose range
  covers the bin's middle.
- A zone: a run of adjacent bins each under a fifth of the average bin's dollars and covered by at most two periods, between two busier
  bins (not at the range's edge). Its aggression: taker buying less selling over all taker dollars in the minutes that closed inside it;
  a zone counts when that ratio is at least 0.3 in size (about the most one-sided tenth of 5-minute windows on development, as in 210).
  Positive: buyers crossed it, so it is support; negative: resistance.
- Trade: the first time in the day that price comes back into a support zone from above (a minute's low below the zone's top after a
  close above it), a resting buy at the zone's top fills; stop the zone's width plus 2 bp below the entry, at least 10 bp away; target
  2R; out at 24 hours. Mirror for resistance. One position a coin at a time.
- Costs: 1.5 bp maker on the entry and on the target, 6.5 bp on a stop or time exit. 0.5 % of capital at risk.
Gates as cluster 210's and 267's: Sharpe above 0.75, positive a minute late (taker at the next open) and at double cost, at least 100 trades,
above the mean plus 2 sd of 20 coin-flip-side controls at the same moments. A pass opens 2026-01-01 to 2026-09-30 once.
"""
from __future__ import annotations

import argparse
from pathlib import Path
from typing import Dict, Optional

import numpy as np
import pandas as pd
from numba import njit

NAME = "lvn_reject"
COINS = ("BTC", "ETH", "SOL", "BNB", "XRP", "DOGE", "ADA", "AVAX", "LINK", "SUI")
M1 = Path("data/m1")
OPENED = Path("reports/lvn_reject_holdouts_opened.txt")
DEV = ("2024-01-02", "2025-12-31")
HOLD = ("2026-01-01", "2026-09-30")
DAYS_BACK, BINS, PERIOD = 3, 60, 30
THIN, SINGLE, DELTA = 0.20, 2, 0.30
STOP_BUFFER, MIN_STOP, TARGET_R, MAX_HOLD = 2e-4, 10e-4, 2.0, 24 * 60
RISK = 0.005
MAKER, TAKER = 1.5e-4, 6.5e-4
CONTROL_SEEDS = 20
MAX_ZONES = 16


@njit(cache=True)
def zones_for_day(a, b, h, l, c, vol, tbq):
    """Zones from minutes a..b-1: rows of (bottom, top, direction)."""
    out = np.zeros((MAX_ZONES, 3))
    n_out = 0
    lo, hi = np.inf, -np.inf
    for j in range(a, b):
        lo = min(lo, c[j])
        hi = max(hi, c[j])
    if not hi > lo:
        return out[:0]
    w = (hi - lo) / BINS
    dollars = np.zeros(BINS)
    buy = np.zeros(BINS)
    for j in range(a, b):
        k = min(max(int((c[j] - lo) / w), 0), BINS - 1)
        dollars[k] += vol[j]
        buy[k] += tbq[j]
    tpo = np.zeros(BINS)
    for p in range(a, b, PERIOD):
        q = min(p + PERIOD, b)
        plo, phi = np.inf, -np.inf
        for j in range(p, q):
            plo = min(plo, l[j])
            phi = max(phi, h[j])
        for k in range(BINS):
            mid = lo + (k + 0.5) * w
            if plo <= mid <= phi:
                tpo[k] += 1
    if (dollars > 0).sum() < 10:
        return out[:0]
    avg = dollars.mean()
    thin = (dollars < THIN * avg) & (tpo <= SINGLE)
    k = 1
    while k < BINS - 1 and n_out < MAX_ZONES:
        if not thin[k]:
            k += 1
            continue
        s = k
        while k < BINS - 1 and thin[k]:
            k += 1
        e = k - 1                                         # bins s..e thin, k is the first busier bin above
        if s > 0 and not thin[s - 1] and not thin[k]:
            d, q = 0.0, 0.0
            for m in range(s, e + 1):
                d += 2.0 * buy[m] - dollars[m]
                q += dollars[m]
            if q > 0 and abs(d / q) >= DELTA:
                out[n_out, 0] = lo + s * w
                out[n_out, 1] = lo + (e + 1) * w
                out[n_out, 2] = 1.0 if d > 0 else -1.0
                n_out += 1
    return out[:n_out]


@njit(cache=True)
def simulate(o, h, l, c, vol, tbq, day_start, day_end, flip, late, maker, taker):
    """flip[d] is the side multiplier for trades triggered on day d (1 the rule, -1 the other side: the control)."""
    nd = len(day_start)
    n = len(c)
    ent = np.empty(nd * 4, dtype=np.int64)
    sides = np.empty(nd * 4, dtype=np.int64)
    ret = np.empty(nd * 4)
    rr = np.empty(nd * 4)
    k = 0
    busy_until = -1
    for d in range(DAYS_BACK, nd):
        z = zones_for_day(day_start[d - DAYS_BACK], day_start[d], h, l, c, vol, tbq)
        if len(z) == 0:
            continue
        used = np.zeros(len(z), dtype=np.bool_)
        for t in range(max(day_start[d], busy_until + 1) + 1, day_end[d]):
            if t <= busy_until:
                continue
            hit = -1
            for i in range(len(z)):
                if used[i]:
                    continue
                bot, top, direc = z[i, 0], z[i, 1], z[i, 2]
                if direc > 0 and c[t - 1] > top and l[t] < top:
                    hit = i
                    break
                if direc < 0 and c[t - 1] < bot and h[t] > bot:
                    hit = i
                    break
            if hit < 0:
                continue
            used[hit] = True
            bot, top, direc = z[hit, 0], z[hit, 1], z[hit, 2]
            side = int(direc) * flip[d]
            if late:
                e = t + 1
                if e >= n:
                    break
                px, cin = o[e], taker
                first = e
            else:
                px, cin = (top if direc > 0 else bot), maker
                first = t
            dist = max((top - bot) / px + STOP_BUFFER, MIN_STOP)     # the zone's width beyond the entry, both for the rule and the control
            stop = px * (1 - side * dist)
            target = px * (1 + side * TARGET_R * dist)
            last = min(first + MAX_HOLD, n) - 1
            out, cout, x = c[last], taker, last
            for j in range(first, last + 1):
                if (side > 0 and l[j] <= stop) or (side < 0 and h[j] >= stop):
                    out, cout, x = stop, taker, j
                    break
                if j > t and ((side > 0 and h[j] > target) or (side < 0 and l[j] < target)):
                    out, cout, x = target, maker, j
                    break
            notional = min(RISK / dist, 1.0)
            move = side * (out / px - 1)
            if k < len(ent):
                ent[k] = t
                sides[k] = side
                ret[k] = notional * (move - cin - cout)
                rr[k] = move / dist
                k += 1
            busy_until = x
    return ent[:k], sides[:k], ret[:k], rr[:k]


def coin_frame(coin: str, m1: Path = M1) -> dict:
    d = pd.read_parquet(Path(m1) / f"{coin}.parquet").sort_index()
    idx = d.index
    arr = {k: d[k].to_numpy(np.float64) for k in ("open", "high", "low", "close", "qvol", "tbq")}
    days = pd.DatetimeIndex(idx.normalize().unique())
    starts = np.searchsorted(idx.asi8, days.asi8).astype(np.int64)
    ends = np.append(starts[1:], len(idx)).astype(np.int64)
    return {"idx": idx, **arr, "days": days, "start": starts, "end": ends}


def book(frames: Dict[str, dict], dates, late: bool = False, cost_mult: float = 1.0, flips=None):
    days = pd.date_range(*dates, freq="D")
    daily = pd.Series(0.0, index=days)
    rows = []
    for coin, f in frames.items():
        flip = np.ones(len(f["days"]), np.int64) if flips is None else flips[coin]
        ent, side, ret, rr = simulate(f["open"], f["high"], f["low"], f["close"], f["qvol"], f["tbq"], f["start"], f["end"], flip, late,
                                      MAKER * cost_mult, TAKER * cost_mult)
        when = f["idx"][ent].normalize()
        keep = (when >= days[0]) & (when <= days[-1])
        daily = daily.add(pd.Series(ret[keep], index=when[keep]).groupby(level=0).sum(), fill_value=0.0)
        rows.append(pd.DataFrame({"coin": coin, "day": when[keep], "side": side[keep], "ret": ret[keep], "R": rr[keep]}))
    t = pd.concat(rows, ignore_index=True) if rows else pd.DataFrame(columns=["coin", "day", "side", "ret", "R"])
    return daily.reindex(days, fill_value=0.0), t


def sharpe(d: pd.Series) -> float:
    return float(d.mean() / d.std() * np.sqrt(365)) if d.std() > 0 else 0.0


def judge(frames: Dict[str, dict], dates, seeds: int = CONTROL_SEEDS) -> dict:
    base, trades = book(frames, dates)
    late = sharpe(book(frames, dates, late=True)[0])
    dbl = sharpe(book(frames, dates, cost_mult=2.0)[0])
    free = sharpe(book(frames, dates, cost_mult=0.0)[0])
    ctrl = []
    for s in range(seeds):
        g = np.random.default_rng(268_000 + s)
        ctrl.append(sharpe(book(frames, dates, flips={k: g.choice(np.array([-1, 1], np.int64), len(f["days"])) for k, f in frames.items()})[0]))
    ctrl = np.array(ctrl)
    sr = sharpe(base)
    bar = float(ctrl.mean() + 2 * ctrl.std())
    ok = bool(sr > 0.75 and late > 0 and dbl > 0 and sr > bar and len(trades) >= 100)
    return {"reading": NAME, "dates": list(dates), "trades": int(len(trades)), "sharpe": sr, "a_year": float(base.mean() * 365),
            "by_year": {int(y): round(sharpe(g), 2) for y, g in base.groupby(base.index.year)},
            "mean_R": float(trades.R.mean()) if len(trades) else float("nan"), "win_rate": float((trades.R > 0).mean()) if len(trades) else float("nan"),
            "late": late, "double": dbl, "before_cost": free, "control_mean": float(ctrl.mean()), "control_sd": float(ctrl.std()), "bar": bar,
            "by_coin": {c: round(sharpe(g.groupby("day").ret.sum().reindex(base.index, fill_value=0.0)), 2) for c, g in trades.groupby("coin")},
            "passes": ok}


def run(open_holdout: bool = False, coins=COINS) -> dict:
    from .move_fade import show
    frames = {c: coin_frame(c) for c in coins if (M1 / f"{c}.parquet").exists()}
    out = {"dev": judge(frames, DEV)}
    show(out["dev"])
    if open_holdout:
        if not out["dev"]["passes"]:
            raise SystemExit(f"{NAME} did not pass development, so the 2026 minutes stay locked")
        OPENED.parent.mkdir(parents=True, exist_ok=True)
        if OPENED.exists() and NAME in OPENED.read_text(encoding="utf-8").split():
            print("note: opened before, so this repeats the same numbers and is not new evidence")
        with open(OPENED, "a", encoding="utf-8") as f:
            f.write(NAME + "\n")
        out["holdout"] = judge(frames, HOLD)
        show(out["holdout"])
    return out


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("what", choices=["run"])
    ap.add_argument("--open-holdout", action="store_true")
    a = ap.parse_args()
    run(a.open_holdout)
