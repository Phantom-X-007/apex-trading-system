"""Cluster 267: trade like a dealer, fading the day's move at the expected range (docs/HL_EDGE.md section 99, registered before running).

python -m apex.move_fade run                  development, 2024-01-02 to 2025-12-31, the three readings and their controls
python -m apex.move_fade run --open-holdout   the 2026 minutes, once, for a reading that passed

The owner's video ("spend a day as a market maker"): stop picking a direction; take the day's expected move from implied volatility divided
by 16 (a year's volatility over the square root of the trading days), set levels a standard deviation and a half either side, and provide
liquidity there, because the market spends most days inside that range. Read here as: each UTC day, a resting sell at the open plus 1.5
expected daily standard deviations and a resting buy at the open less 1.5. The expected deviation is Binance's implied volatility index over
the square root of 365 (crypto trades every day) for BTC and ETH, the day before's reading; for the other coins, which have no implied
volatility here, the standard deviation of the last 30 daily log returns ("things like ATR", the video's alternative).

Readings (one cluster):
  move_fade         the rule as taught.
  move_fade_crowd   only when positioning leans the move's way: Binance's all-account long/short ratio, its log z-scored over the trailing 90
                    days at the last hour before the day, above +1 to sell the upper level and below -1 to buy the lower (the positioning
                    video's "crowded trade" and "forced seller"; data/metrics, lagged an hour).
  move_fade_lvn     only when the level sits at a low-volume node: within half an expected deviation of a bin in the lowest fifth of volume
                    among the bins of the last three days' volume profile (the volume-profile video's thin area, which price crosses fast and
                    rejects when it returns).
Each: the first level touched on a coin's day is filled, at the level, when a minute trades through it (high above the sell, low below the
buy); out at the open (a resting order, filled when a minute trades through it), at a stop 1.5 expected deviations further, or at the day's
last close. One trade a coin a day. Costs: 1.5 bp maker on the entry and on a target exit, 6.5 bp (4.5 taker and 2 slippage) on a stop or
the day's-end exit. 0.5 % of capital at risk at the stop, notional at most capital. Data: data/m1 (Binance perps, 1-minute bars).
Gates, each reading on its own, all coins together, daily return on capital: Sharpe above 0.75; positive when the entry is taken a minute
late across the spread (taker, at the next minute's open) and at double cost; at least 100 trades; above the mean plus 2 sd of 20 controls
taking the same days and moments with a coin-flip side. A pass opens 2026-01-01 to 2026-09-30 once.
"""
from __future__ import annotations

import argparse
import math
from pathlib import Path
from typing import Dict, Optional

import numpy as np
import pandas as pd
from numba import njit

NAME = "move_fade"
READINGS = ("move_fade", "move_fade_crowd", "move_fade_lvn")
COINS = ("BTC", "ETH", "SOL", "BNB", "XRP", "DOGE", "ADA", "AVAX", "LINK", "SUI")
M1 = Path("data/m1")
BVOL = Path("data/binance_bvol")
METRICS = Path("data/metrics")
OPENED = Path("reports/move_fade_holdouts_opened.txt")
DEV = ("2024-01-02", "2025-12-31")
HOLD = ("2026-01-01", "2026-09-30")
K_ENTRY, K_STOP = 1.5, 1.5           # entry 1.5 expected deviations from the open, stop a further 1.5
RV_DAYS = 30
RISK = 0.005
MAKER, TAKER = 1.5e-4, 6.5e-4
CROWD_Z = 1.0
LVN_DAYS, LVN_BINS, LVN_SHARE, LVN_NEAR = 3, 60, 0.20, 0.5
CONTROL_SEEDS = 20


# ------------------------------------------------------------------------------------------------ the levels
def expected_sd(coin: str, daily_close: pd.Series, bvol: Path = BVOL) -> pd.Series:
    """Each day's expected daily standard deviation as a fraction, known before the day opens."""
    p = Path(bvol) / f"{coin}.parquet"
    if p.exists():
        iv = pd.read_parquet(p)["iv"].astype(float)
        iv.index = pd.to_datetime(iv.index).normalize()
        return (iv / 100.0 / math.sqrt(365.0)).shift(1).reindex(daily_close.index)
    r = np.log(daily_close).diff()
    return r.rolling(RV_DAYS, min_periods=20).std().shift(1)


def crowd_z(coin: str, days: pd.DatetimeIndex, metrics: Path = METRICS) -> pd.Series:
    """The all-account long/short ratio's log, z-scored over the trailing 90 days, at the last hour before each day (lagged an hour)."""
    p = Path(metrics) / f"{coin}USDT_1h.parquet"
    if not p.exists():
        return pd.Series(np.nan, index=days)
    ls = np.log(pd.read_parquet(p)["ls_all"].astype(float).where(lambda x: x > 0))
    z = (ls - ls.rolling(90 * 24, min_periods=30 * 24).mean()) / ls.rolling(90 * 24, min_periods=30 * 24).std()
    z = z.shift(1)                                                    # the hour labelled t is known at its close; one more to be safe
    return z.reindex(days - pd.Timedelta(hours=1), method="ffill").set_axis(days)


@njit(cache=True)
def lvn_near(day_start, close, vol, levels_up, levels_dn, sd, days_back, bins, share, near):
    """For each day: whether a low-volume bin of the last `days_back` days' profile (by close) lies within `near` sd of each level."""
    nd = len(day_start)
    up_ok = np.zeros(nd, dtype=np.bool_)
    dn_ok = np.zeros(nd, dtype=np.bool_)
    for d in range(days_back, nd):
        a, b = day_start[d - days_back], day_start[d]
        lo, hi = np.inf, -np.inf
        for j in range(a, b):
            lo = min(lo, close[j])
            hi = max(hi, close[j])
        if not hi > lo or np.isnan(sd[d]):
            continue
        w = (hi - lo) / bins
        acc = np.zeros(bins)
        for j in range(a, b):
            k = min(max(int((close[j] - lo) / w), 0), bins - 1)
            acc[k] += vol[j]
        nz = acc[acc > 0]
        if len(nz) < 5:
            continue
        cut = np.quantile(nz, share)
        for k in range(bins):
            if acc[k] > cut:
                continue
            mid = lo + (k + 0.5) * w
            if abs(mid / levels_up[d] - 1) <= near * sd[d]:
                up_ok[d] = True
            if abs(mid / levels_dn[d] - 1) <= near * sd[d]:
                dn_ok[d] = True
    return up_ok, dn_ok


# ------------------------------------------------------------------------------------------------ the trades
@njit(cache=True)
def simulate(o, h, l, c, day_start, day_end, day_open, sd, allow_up, allow_dn, flip, late, maker, taker):
    """One trade a coin a day. flip[d] = -1 takes the touched level's other side (the control), 1 the fade. Returns per trade: entry
    minute, side, return on capital, R."""
    nd = len(day_start)
    ent = np.empty(nd, dtype=np.int64)
    sides = np.empty(nd, dtype=np.int64)
    ret = np.empty(nd)
    rr = np.empty(nd)
    k = 0
    for d in range(nd):
        s0 = sd[d]
        if np.isnan(s0) or s0 <= 0:
            continue
        op = day_open[d]
        up, dn = op * (1 + K_ENTRY * s0), op * (1 - K_ENTRY * s0)
        a, b = day_start[d], day_end[d]
        touch, lvl = -1, 0
        for j in range(a, b):
            if allow_up[d] and h[j] > up:
                touch, lvl = j, 1
                break
            if allow_dn[d] and l[j] < dn:
                touch, lvl = j, -1
                break
        if touch < 0:
            continue
        side = -lvl * flip[d]                        # fade: sell the upper level, buy the lower
        if late:
            e = touch + 1
            if e >= b:
                continue
            px, cin = o[e], taker
            first = e
        else:
            px, cin = (up if lvl == 1 else dn), maker
            first = touch                             # the touching minute may already have run on to the stop
        dist = K_STOP * s0 if side == -lvl else K_ENTRY * s0   # a fade's stop is 1.5 sd further; the control's is back at the open
        stop = px * (1 - side * dist)
        target = op if side == -lvl else px * (1 + side * dist)
        out, cout, x = c[b - 1], taker, b - 1
        for j in range(first, b):
            if (side > 0 and l[j] <= stop) or (side < 0 and h[j] >= stop):
                out, cout, x = stop, taker, j
                break
            if j > touch and ((side > 0 and h[j] > target) or (side < 0 and l[j] < target)):
                out, cout, x = target, maker, j
                break
        notional = min(RISK / dist, 1.0)
        move = side * (out / px - 1)
        ent[k] = touch
        sides[k] = side
        ret[k] = notional * (move - cin - cout)
        rr[k] = move / dist
        k += 1
    return ent[:k], sides[:k], ret[:k], rr[:k]


def coin_frame(coin: str, m1: Path = M1, bvol: Path = BVOL, metrics: Path = METRICS) -> dict:
    d = pd.read_parquet(Path(m1) / f"{coin}.parquet").sort_index()
    idx = d.index
    o, h, l, c, v = (d[k].to_numpy(np.float64) for k in ("open", "high", "low", "close", "qvol"))
    day = idx.normalize()
    days = pd.DatetimeIndex(day.unique())
    starts = np.searchsorted(idx.asi8, days.asi8).astype(np.int64)
    ends = np.append(starts[1:], len(idx)).astype(np.int64)
    daily_close = pd.Series(c[ends - 1], index=days)
    sd = expected_sd(coin, daily_close, bvol).to_numpy(np.float64)
    day_open = o[starts]
    up, dn = day_open * (1 + K_ENTRY * sd), day_open * (1 - K_ENTRY * sd)
    z = crowd_z(coin, days, metrics).to_numpy(np.float64)
    lvn_up, lvn_dn = lvn_near(starts, c, v, up, dn, sd, LVN_DAYS, LVN_BINS, LVN_SHARE, LVN_NEAR)
    allow = {"move_fade": (np.ones(len(days), np.bool_), np.ones(len(days), np.bool_)),
             "move_fade_crowd": (np.nan_to_num(z, nan=0.0) > CROWD_Z, np.nan_to_num(z, nan=0.0) < -CROWD_Z),
             "move_fade_lvn": (lvn_up, lvn_dn)}
    return {"idx": idx, "o": o, "h": h, "l": l, "c": c, "days": days, "start": starts, "end": ends, "open": day_open, "sd": sd, "allow": allow}


def book(frames: Dict[str, dict], reading: str, dates, late: bool = False, cost_mult: float = 1.0, flips=None):
    days = pd.date_range(*dates, freq="D")
    daily = pd.Series(0.0, index=days)
    rows = []
    for coin, f in frames.items():
        au, ad = f["allow"][reading]
        flip = np.ones(len(f["days"]), np.int64) if flips is None else flips[coin]
        ent, side, ret, rr = simulate(f["o"], f["h"], f["l"], f["c"], f["start"], f["end"], f["open"], f["sd"], au, ad, flip, late,
                                      MAKER * cost_mult, TAKER * cost_mult)
        when = f["idx"][ent].normalize()
        keep = (when >= days[0]) & (when <= days[-1])
        daily = daily.add(pd.Series(ret[keep], index=when[keep]).groupby(level=0).sum(), fill_value=0.0)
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
        g = np.random.default_rng(267_000 + s)
        flips = {k: g.choice(np.array([-1, 1], np.int64), len(f["days"])) for k, f in frames.items()}
        ctrl.append(sharpe(book(frames, reading, dates, flips=flips)[0]))
    ctrl = np.array(ctrl)
    sr = sharpe(base)
    bar = float(ctrl.mean() + 2 * ctrl.std())
    ok = bool(sr > 0.75 and late > 0 and dbl > 0 and sr > bar and len(trades) >= 100)
    return {"reading": reading, "dates": list(dates), "trades": int(len(trades)), "sharpe": sr, "a_year": float(base.mean() * 365),
            "by_year": {int(y): round(sharpe(g), 2) for y, g in base.groupby(base.index.year)},
            "mean_R": float(trades.R.mean()) if len(trades) else float("nan"), "win_rate": float((trades.R > 0).mean()) if len(trades) else float("nan"),
            "late": late, "double": dbl, "before_cost": free, "control_mean": float(ctrl.mean()), "control_sd": float(ctrl.std()), "bar": bar,
            "by_coin": {c: round(sharpe(g.groupby("day").ret.sum().reindex(base.index, fill_value=0.0)), 2) for c, g in trades.groupby("coin")},
            "passes": ok}


def show(r: dict) -> None:
    print(f"{r['reading']} {r['dates'][0]} to {r['dates'][1]}: {r['trades']} trades, Sharpe {r['sharpe']:.2f} ({r['a_year']:+.1%} a year), by year {r['by_year']}")
    print(f"  mean R {r['mean_R']:+.3f}, win rate {r['win_rate']:.1%}; a minute late {r['late']:.2f}, double cost {r['double']:.2f}, before cost {r['before_cost']:.2f}")
    print(f"  coin-flip sides: mean {r['control_mean']:.2f}, sd {r['control_sd']:.2f}, bar {r['bar']:.2f}; by coin {r['by_coin']}")
    print(f"  {'PASSES development' if r['passes'] else 'fails'}")


def run(open_holdout: Optional[str] = None, coins=COINS) -> dict:
    frames = {c: coin_frame(c) for c in coins if (M1 / f"{c}.parquet").exists()}
    out = {r: judge(frames, r, DEV) for r in READINGS}
    for r in out.values():
        show(r)
    if open_holdout:
        if not out.get(open_holdout, {}).get("passes"):
            raise SystemExit(f"{open_holdout} did not pass development, so the 2026 minutes stay locked")
        OPENED.parent.mkdir(parents=True, exist_ok=True)
        if OPENED.exists() and open_holdout in OPENED.read_text(encoding="utf-8").split():
            print("note: opened before, so this repeats the same numbers and is not new evidence")
        with open(OPENED, "a", encoding="utf-8") as f:
            f.write(open_holdout + "\n")
        h = judge(frames, open_holdout, HOLD)
        show(h)
        out["holdout"] = h
    return out


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("what", choices=["run"])
    ap.add_argument("--open-holdout")
    a = ap.parse_args()
    run(a.open_holdout)
