"""Cluster 278: the owner's video "EMA + VWAP cross" on 3-minute bars, with three ways out (docs/HL_EDGE.md section 106, registered
2026-11-19 before running).

python -m apex.vwap_ema                     development, 2024-01-02 to 2025-12-31; writes reports/vwap_ema.json
python -m apex.vwap_ema --open-holdout X    2026-01-01 to 2026-09-30, once, for a reading X that passed development

What the video teaches (Roboquant, "Daily Anchored VWAP Signal Strategy", shown at +381.9 %, 396 trades, 56.6 % won, Sharpe 1.66, 24.2 %
drawdown, profit factor 1.92, September 2023 to September 2026; the instrument and the EMA's length are not shown): add an EMA and the
VWAP anchored to the day; trade on the 3-minute chart in the direction the EMA sits from the VWAP; enter when a candle wicks through the
VWAP; exit when a candle breaks through the EMA.

Read here, fixed now. Binance perps, the ten coins of data/m1 (as move_fade), 1-minute bars summed to 3-minute bars by UTC clock. VWAP
anchored at 00:00 UTC (crypto has no session open): sum of typical price x base volume over sum of base volume since the day began, base
volume = quote volume / close. EMA of 3-minute closes, 9 bars (the common fast EMA; the video's line moves with price as a fast one does).
Long signal on a closed bar: EMA above VWAP, the bar's low at or under VWAP and its close above it (it wicked through and was rejected).
Short: the mirror. Not on the day's first bar. Entry at the next bar's open, taker. One position per coin; out by the end of the UTC day
at the last bar's close in every reading (the VWAP resets).
Readings (one cluster, three trials), the owner's second question "smart dynamic or fixed take-profit" asked of this rule:
  vwap_ema        as taught: out at the next bar's open after a bar closes through the EMA against the position.
  vwap_ema_fixed  fixed: stop at the signal bar's wick (its low for a long), take-profit at 2R from the entry; touched inside a bar, the
                  stop is taken first (the cautious order).
  vwap_ema_trail  dynamic: the same stop; once the trade is 1R up the stop trails 1R under the best close since entry.
Costs: 4.5 bp taker plus 2 bp slippage each side (6.5 bp); a take-profit fills as a resting order at 1.5 bp. Each trade's notional is a
tenth of capital (ten coins); daily return on capital.
Gates, each reading on its own (as move_fade): Sharpe above 0.75; positive with the entry a minute late (the next minute's open) and at
double cost; 100 trades at least; above the mean plus 2 sd of 20 controls taking the same entries with a coin-flip side and the same exit
rule. Reported, never gates: before cost, win rate, by coin and year, trades a day. A pass opens 2026 once; a pass is a paper book at most.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Dict, Optional

import numpy as np
import pandas as pd
from numba import njit

NAME = "vwap_ema"
READINGS = {"vwap_ema": 0, "vwap_ema_fixed": 1, "vwap_ema_trail": 2}
COINS = ("BTC", "ETH", "SOL", "BNB", "XRP", "DOGE", "ADA", "AVAX", "LINK", "SUI")
M1 = Path("data/m1")
REPORT = Path("reports/vwap_ema.json")
OPENED = Path("reports/vwap_ema_holdouts_opened.txt")
DEV = ("2024-01-02", "2025-12-31")
HOLD = ("2026-01-01", "2026-09-30")
BAR_MIN = 3
EMA_N = 9
TAKE_R, TRAIL_R = 2.0, 1.0
TAKER, MAKER = 6.5e-4, 1.5e-4
CONTROL_SEEDS = 20
SHARE = 1.0 / len(COINS)


def bars(m: pd.DataFrame) -> pd.DataFrame:
    """3-minute bars by the UTC clock, with the day's anchored VWAP, the EMA and each bar's second-minute open (the late entry)."""
    m = m.sort_index()
    g = m.index.floor(f"{BAR_MIN}min")
    b = pd.DataFrame({"open": m["open"].groupby(g).first(), "high": m["high"].groupby(g).max(), "low": m["low"].groupby(g).min(),
                      "close": m["close"].groupby(g).last()})
    rank = m.groupby(g).cumcount().to_numpy()
    second = pd.Series(m["open"].to_numpy()[rank == 1], index=g[rank == 1])
    b["late_open"] = second.reindex(b.index).fillna(b["close"])        # a bar with one minute: its close stands in
    tp = (m["high"] + m["low"] + m["close"]) / 3
    vol = (m["qvol"] / m["close"]).fillna(0.0)
    day = m.index.normalize()
    cum_pv = (tp * vol).groupby(day).cumsum()
    cum_v = vol.groupby(day).cumsum()
    vw = (cum_pv / cum_v.replace(0, np.nan)).groupby(g).last()
    b["vwap"] = vw.reindex(b.index)
    b["ema"] = b["close"].ewm(span=EMA_N, adjust=False).mean()
    b["day"] = b.index.normalize()
    return b


@njit(cache=True)
def simulate(o, h, l, c, late_open, vw, ema, first_of_day, last_of_day, mode, flip, late, taker, maker):
    """Per trade: entry bar, side, return on the trade's notional (after costs), R where defined (else the move)."""
    n = len(c)
    ent = np.empty(n, np.int64)
    sides = np.empty(n, np.int64)
    ret = np.empty(n)
    rr = np.empty(n)
    k = 0
    t = 0
    while t < n - 1:
        if first_of_day[t] or last_of_day[t] or np.isnan(vw[t]) or np.isnan(ema[t]):
            t += 1
            continue
        sig = 0
        if ema[t] > vw[t] and l[t] <= vw[t] and c[t] > vw[t]:
            sig = 1
        elif ema[t] < vw[t] and h[t] >= vw[t] and c[t] < vw[t]:
            sig = -1
        if sig == 0:
            t += 1
            continue
        side = sig * flip[t]
        e = t + 1
        px = late_open[e] if late else o[e]
        stop = l[t] if side > 0 else h[t]
        if side * (px - stop) <= 0:                  # the price already passed the stop: a fixed or trailing trade has no risk to set
            stop = px * (1 - side * 0.002)
        risk = abs(px - stop)
        target = px + side * TAKE_R * risk
        best = px
        out, cout, x = c[e], taker, e
        j = e
        while True:
            if mode >= 1:
                cur_stop = stop
                if mode == 2 and side * (best - px) >= TRAIL_R * risk:
                    cur_stop = best - side * TRAIL_R * risk
                    if side * (cur_stop - stop) < 0:
                        cur_stop = stop
                if (side > 0 and l[j] <= cur_stop) or (side < 0 and h[j] >= cur_stop):
                    out, cout, x = cur_stop, taker, j
                    if j == e and ((side > 0 and o[j] < cur_stop) or (side < 0 and o[j] > cur_stop)):
                        out = o[j]
                    break
                if mode == 1 and ((side > 0 and h[j] >= target) or (side < 0 and l[j] <= target)):
                    out, cout, x = target, maker, j
                    break
                if side * (c[j] - best) > 0:
                    best = c[j]
            else:
                if (side > 0 and c[j] < ema[j]) or (side < 0 and c[j] > ema[j]):
                    if j + 1 < n and not first_of_day[j + 1]:
                        out, cout, x = o[j + 1], taker, j + 1
                    else:
                        out, cout, x = c[j], taker, j
                    break
            if last_of_day[j] or j + 1 >= n:
                out, cout, x = c[j], taker, j
                break
            j += 1
        move = side * (out / px - 1)
        ent[k] = e
        sides[k] = side
        ret[k] = move - taker - cout
        rr[k] = move * px / risk if risk > 0 else move
        k += 1
        t = x + 1
    return ent[:k], sides[:k], ret[:k], rr[:k]


def coin_frame(coin: str, m1: Path = M1) -> dict:
    b = bars(pd.read_parquet(Path(m1) / f"{coin}.parquet"))
    d = b["day"].to_numpy()
    first = np.r_[True, d[1:] != d[:-1]]
    last = np.r_[d[1:] != d[:-1], True]
    arr = {k: b[k].to_numpy(np.float64) for k in ("open", "high", "low", "close", "late_open", "vwap", "ema")}
    return {"idx": b.index, "first": first, "last": last, **arr}


def book(frames: Dict[str, dict], reading: str, dates, late: bool = False, cost_mult: float = 1.0, flips=None):
    days = pd.date_range(*dates, freq="D")
    daily = pd.Series(0.0, index=days)
    rows = []
    for coin, f in frames.items():
        flip = np.ones(len(f["close"]), np.int64) if flips is None else flips[coin]
        ent, side, ret, rr = simulate(f["open"], f["high"], f["low"], f["close"], f["late_open"], f["vwap"], f["ema"], f["first"], f["last"],
                                      READINGS[reading], flip, late, TAKER * cost_mult, MAKER * cost_mult)
        when = f["idx"][ent].normalize()
        keep = (when >= days[0]) & (when <= days[-1])
        r = ret[keep] * SHARE
        daily = daily.add(pd.Series(r, index=when[keep]).groupby(level=0).sum(), fill_value=0.0)
        rows.append(pd.DataFrame({"coin": coin, "day": when[keep], "side": side[keep], "ret": ret[keep], "R": rr[keep]}))
    t = pd.concat(rows, ignore_index=True) if rows else pd.DataFrame(columns=["coin", "day", "side", "ret", "R"])
    return daily.reindex(days, fill_value=0.0), t


def sharpe(d: pd.Series) -> float:
    return float(d.mean() / d.std() * np.sqrt(365)) if d.std() > 0 else 0.0


def judge(frames: Dict[str, dict], reading: str, dates, seeds: int = CONTROL_SEEDS) -> dict:
    base, trades = book(frames, reading, dates)
    late = sharpe(book(frames, reading, dates, late=True)[0])
    dbl = sharpe(book(frames, reading, dates, cost_mult=2.0)[0])
    free = sharpe(book(frames, reading, dates, cost_mult=0.0)[0])
    ctrl = []
    for s in range(seeds):
        g = np.random.default_rng(278_000 + s)
        flips = {k: g.choice(np.array([-1, 1], np.int64), len(f["close"])) for k, f in frames.items()}
        ctrl.append(sharpe(book(frames, reading, dates, flips=flips)[0]))
    ctrl = np.array(ctrl)
    sr = sharpe(base)
    bar = float(ctrl.mean() + 2 * ctrl.std())
    ok = bool(sr > 0.75 and late > 0 and dbl > 0 and sr > bar and len(trades) >= 100)
    nd = max(1, len(base))
    return {"reading": reading, "dates": list(dates), "trades": int(len(trades)), "trades_a_day": round(len(trades) / nd, 2), "sharpe": round(sr, 2),
            "a_year": round(float(base.mean() * 365), 4), "by_year": {int(y): round(sharpe(g), 2) for y, g in base.groupby(base.index.year)},
            "win_rate": round(float((trades.ret > 0).mean()), 3) if len(trades) else None,
            "mean_bp": round(float(trades.ret.mean() * 1e4), 2) if len(trades) else None,
            "late": round(late, 2), "double": round(dbl, 2), "before_cost": round(free, 2), "control_mean": round(float(ctrl.mean()), 2),
            "control_sd": round(float(ctrl.std()), 2), "bar": round(bar, 2),
            "by_coin": {c: round(sharpe(g.groupby("day").ret.sum().reindex(base.index, fill_value=0.0)), 2) for c, g in trades.groupby("coin")},
            "passes": ok}


def run(open_holdout: Optional[str] = None, coins=COINS) -> dict:
    frames = {c: coin_frame(c) for c in coins if (M1 / f"{c}.parquet").exists()}
    out = {r: judge(frames, r, DEV) for r in READINGS}
    for r in out.values():
        print(json.dumps(r))
    if open_holdout:
        if not out.get(open_holdout, {}).get("passes"):
            raise SystemExit(f"{open_holdout} did not pass development, so 2026 stays locked")
        OPENED.parent.mkdir(parents=True, exist_ok=True)
        if OPENED.exists() and open_holdout in OPENED.read_text(encoding="utf-8").split():
            print("note: opened before, so this repeats the same numbers and is not new evidence")
        with open(OPENED, "a", encoding="utf-8") as f:
            f.write(open_holdout + "\n")
        out["holdout"] = judge(frames, open_holdout, HOLD)
        print(json.dumps(out["holdout"]))
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text(json.dumps(out, indent=1, default=str), encoding="utf-8")
    return out


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--open-holdout", default=None)
    a = ap.parse_args()
    run(a.open_holdout)
