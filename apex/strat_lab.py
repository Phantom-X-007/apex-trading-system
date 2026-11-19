"""Cluster 225: the strategy lab. Every entry rule found in the owner's projects, rebuilt with smarter clocks, exits and filters, judged on dates none has seen.

The owner asked for every strategy to be tweaked and made better. Tweaking on one set of dates finds the luckiest version, so the lab works in two
stages that cannot see each other:
  build   31 coins, Binance perp 1-hour bars 2024-01..2025-12 (data/lab/build). All 252 variants are run and ranked here.
  test    14 coins with long histories, 2020-01..2023-12 (data/lab/test). Never used by any of these variants. The best variant of each family is run
          here once, beside a random-entry control through the same exits and filters.

Registered before any result (2026-11-08):
  entries  14 families: superatr, css_fixed, v2, scalp_slayer (apex/tv_gold.py) and bayesian_trend, linreg_channel, ufatf, refined_gold, super_volume,
           robot_momentum, robot_reversion, robot_breakout, utqf, scalper_dd (apex/estate_screen.py), each with its source's own default settings
  clock    1 hour, or 4 hours (bars resampled)
  exits    bracket: stop 2 ATR, target 4 ATR from the entry; trail: stop 2 ATR, then 3 ATR below the best price since entry, no target;
           hold: out after 24 bars (1h) or 6 bars (4h), no stop. Every exit also closes on an opposite signal, which reverses at the next open
  filter   none; trend (longs only above the 200-bar EMA, shorts only below); calm (ATR over price under its 30-day median)
  book     each coin's position 1/N of capital, 9 bp a round trip, daily returns booked on entry
  select   the best build Sharpe in each family
  pass     on the test set: Sharpe >= 0.75 net, and above the 95th percentile of 100 random-entry baskets through the same exit and filter
  luck     the deflated Sharpe of the overall best build result, over all 252 variants and the spread of their Sharpes, is reported beside it
One trial cluster for the lab; a family that passes runs forward in the estate shadow before anything else.

python -m apex.strat_lab
"""
from __future__ import annotations

import glob
import json
import math
from concurrent.futures import ProcessPoolExecutor
from itertools import product
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from . import estate_screen as es
from . import tv_gold as g

BUILD, TEST = Path("data/lab/build"), Path("data/lab/test")
COST_BP = 9.0
CLOCKS = {"1h": None, "4h": "4h"}
HOLD = {"1h": 24, "4h": 6}
EXITS = ("bracket", "trail", "hold")
FILTERS = ("none", "trend", "calm")
CONTROL_DRAWS = 100


def linreg_fast(d, window=150, dev=3.0):
    """linreg_channel with the regression done by rolling sums, the same line as Pine's loop (newest bar at x = 1)."""
    c = d["close"]
    n = window
    x = np.arange(1, n + 1, dtype=float)
    sx, sxx = x.sum(), (x * x).sum()
    y = c.to_numpy(float)
    sy = pd.Series(y).rolling(n).sum().to_numpy()
    # sum over the window of (position from newest, 1..n) * y = (n+1)*sy - sum(k * y_k) with k counting from oldest
    k = np.arange(len(y), dtype=float)
    syk = pd.Series(k * y).rolling(n).sum().to_numpy()
    sxy = (n + 1) * sy - (syk - (k - n) * sy)                 # rebase k to 1..n inside each window
    slope = (n * sxy - sx * sy) / (n * sxx - sx * sx)
    icpt = (sy - slope * sx) / n
    mid = pd.Series(icpt + slope, index=d.index)
    band = (d["high"] - d["low"]).ewm(alpha=1 / n, adjust=False).mean() * dev
    piv_lo = d["low"].shift(3) == d["low"].rolling(7).min()
    piv_hi = d["high"].shift(3) == d["high"].rolling(7).max()
    side = pd.Series(0, index=d.index)
    side[piv_lo & (c < mid - band)] = 1
    side[piv_hi & (c > mid + band)] = -1
    return side


FAMILIES: Dict[str, Callable] = {
    "superatr": lambda d: g.superatr_signals(d),
    "css_fixed": lambda d: g.css_fixed_orders(d)["side"],
    "v2": lambda d: g.v2_orders(d)["side"],
    "scalp_slayer": lambda d: g.scalp_slayer_orders(d)["side"],
    "bayesian_trend": es.bayesian_trend, "linreg_channel": linreg_fast, "ufatf": es.ufatf, "refined_gold": es.refined_gold,
    "super_volume": es.super_volume, "robot_momentum": es.robot_momentum, "robot_reversion": es.robot_reversion,
    "robot_breakout": es.robot_breakout, "utqf": es.utqf, "scalper_dd": es.scalper_dd,
}


def load(root: Path) -> Dict[str, pd.DataFrame]:
    return {Path(f).stem: pd.read_parquet(f) for f in sorted(glob.glob(str(root / "*.parquet")))}


# A held-out period that starts after build gets build's last three months as warm-up, so slow indicators (the 200-bar EMA, long posteriors)
# are not cold; only trades and days from the period's own start are scored. As cluster 227 did.
WARM = {"y2026": (BUILD, pd.Timestamp("2025-10-01"), pd.Timestamp("2026-01-01"))}


def load_scored(root: Path):
    """(bars by coin, scoring start or None). With a warm-up, the bars include it and the start says where scoring begins."""
    data = load(root)
    w = WARM.get(Path(root).name)
    if w is None:
        return data, None
    src, a, start = w
    pre = load(src)
    return {c: pd.concat([pre[c][(pre[c].index >= a) & (pre[c].index < start)], d]) if c in pre else d for c, d in data.items()}, start


def clock(d: pd.DataFrame, tf: str) -> pd.DataFrame:
    if CLOCKS[tf] is None:
        return d
    return d.resample(CLOCKS[tf]).agg({"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}).dropna()


def filtered(side: pd.Series, d: pd.DataFrame, f: str) -> pd.Series:
    if f == "trend":
        e = d["close"].ewm(span=200, adjust=False).mean()
        return side.where(((side > 0) & (d["close"] > e)) | ((side < 0) & (d["close"] < e)), 0)
    if f == "calm":
        rel = g.atr(d, 14) / d["close"]
        per_day = max(1, int(round(pd.Timedelta(days=1) / (d.index[1] - d.index[0]))))
        calm = rel < rel.rolling(30 * per_day, min_periods=5 * per_day).median()
        return side.where(calm, 0)
    return side


def simulate(d: pd.DataFrame, side: pd.Series, exit_mode: str, hold: int, rate: Optional[pd.Series] = None) -> pd.DataFrame:
    """One position per coin. A signal on a close fills at the next open; an opposite one reverses. Stop before target inside a bar.
    Each trade row also carries exit, the end of the span it was held for funding (an exit at a bar's open: that open; at its close: the bar's end;
    a stop or target inside a bar: just before the bar's end, so the settlements inside that bar are charged and the one at its end is not), and
    fund, the Hyperliquid funding settled in (entry, exit] on the position (HL_EDGE 95; 0 without `rate`). attrs open_fund: the same for the
    position still open, through the last bar's end."""
    o, h, l, c = (d[k].to_numpy(float) for k in ("open", "high", "low", "close"))
    a = g.atr(d, 14).to_numpy()
    s = side.to_numpy()
    rows, pos, px, stop, tgt, best, i0 = [], 0, 0.0, 0.0, 0.0, 0.0, 0
    bar = (d.index[1:] - d.index[:-1]).min() if len(d) > 1 else pd.Timedelta(hours=1)
    at = {"open": pd.Timedelta(0), "close": bar, "inside": bar - pd.Timedelta(milliseconds=1)}
    paid = g.settler(rate)

    def close(i, ex, when="open"):
        end = d.index[i] + at[when]
        rows.append((d.index[i0], pos, pos * (ex / px - 1), end, -pos * paid(d.index[i0], end) if rate is not None else 0.0))

    for i in range(1, len(d)):
        want = s[i - 1]
        if want != 0 and want != pos and np.isfinite(a[i - 1]):
            if pos != 0:
                close(i, o[i])
            pos, px, i0, best = int(want), o[i], i, o[i]
            stop = px - pos * 2 * a[i - 1] if exit_mode in ("bracket", "trail") else None
            tgt = px + pos * 4 * a[i - 1] if exit_mode == "bracket" else None
            atr_in = a[i - 1]
        if pos == 0:
            continue
        if stop is not None and ((l[i] <= stop) if pos > 0 else (h[i] >= stop)):
            close(i, min(o[i], stop) if pos > 0 else max(o[i], stop), "inside")
            pos = 0
            continue
        if tgt is not None and ((h[i] >= tgt) if pos > 0 else (l[i] <= tgt)):
            close(i, max(o[i], tgt) if pos > 0 else min(o[i], tgt), "inside")
            pos = 0
            continue
        if exit_mode == "trail":
            best = max(best, h[i]) if pos > 0 else min(best, l[i])
            trail = best - pos * 3 * atr_in
            stop = max(stop, trail) if pos > 0 else min(stop, trail)
        if exit_mode == "hold" and i - i0 + 1 >= hold:
            close(i, c[i], "close")
            pos = 0
    out = pd.DataFrame(rows, columns=["time", "side", "gross", "exit", "fund"])
    out.attrs["pos"] = int(pos)                              # the position still open after the last bar: what a live runner holds now
    out.attrs["since"] = d.index[i0] if pos else None        # its entry bar: a trade is booked on its entry day, so that day is not final yet
    out.attrs["open_fund"] = (-pos * paid(d.index[i0], d.index[-1] + bar)) if (pos and rate is not None) else 0.0
    return out


def basket(trades: Dict[str, pd.DataFrame], start, end) -> pd.Series:
    days = pd.date_range(pd.Timestamp(start).floor("D"), pd.Timestamp(end).floor("D"), freq="D")
    tot = pd.Series(0.0, index=days)
    for t in trades.values():
        if len(t):
            f = t["fund"].fillna(0.0) if "fund" in t else 0.0          # funding booked with the trade, as its cost is (0 when not given rates)
            r = (t["gross"] + f - COST_BP * 1e-4).groupby(t["time"].dt.floor("D")).sum()
            tot = tot.add(r.reindex(days, fill_value=0.0), fill_value=0.0)
    return tot / max(len(trades), 1)


def sharpe(x: pd.Series) -> float:
    return float(x.mean() / x.std() * math.sqrt(365)) if len(x) > 2 and x.std() > 0 else 0.0


def _variant(job):
    fam, tf, ex, flt, root = job
    data = load(Path(root))
    trades, n = {}, 0
    for coin, raw in data.items():
        d = clock(raw, tf)
        side = filtered(FAMILIES[fam](d).reindex(d.index).fillna(0).astype(int), d, flt)
        trades[coin] = simulate(d, side, ex, HOLD[tf])
        n += len(trades[coin])
    idx = pd.concat(data.values()).index
    b = basket(trades, idx.min(), idx.max())
    return {"family": fam, "clock": tf, "exit": ex, "filter": flt, "trades": n, "sharpe": round(sharpe(b), 3),
            "annual_pct": round(float(b.mean()) * 365 * 100, 2), "max_dd_pct": round(float(((1 + b).cumprod() / (1 + b).cumprod().cummax() - 1).min()) * 100, 2)}


def _control(job):
    fam, tf, ex, flt, root, seed = job[:6]
    start = pd.Timestamp(job[6]) if len(job) > 6 and job[6] else None      # a forward verdict counts only trades from its own start
    fund_dirs = job[7] if len(job) > 7 and job[7] else None                # (feed, own): the forward controls pay funding as the record does
    data = load(Path(root))
    rng = np.random.default_rng(seed)
    trades = {}
    for coin, raw in data.items():
        d = clock(raw, tf)
        real = filtered(FAMILIES[fam](d).reindex(d.index).fillna(0).astype(int), d, flt)
        rate = float((real != 0).mean())
        fake = pd.Series(np.where(rng.random(len(d)) < rate, rng.choice([-1, 1], size=len(d)), 0), index=d.index)
        fr = None
        if fund_dirs:
            from .fund.estate_shadow import _hl_funding
            fr = _hl_funding(coin, Path(fund_dirs[0]), Path(fund_dirs[1]))
        t = simulate(d, filtered(fake, d, flt), ex, HOLD[tf], fr)
        trades[coin] = t[t["time"] >= start] if start is not None else t
    idx = pd.concat(data.values()).index
    return sharpe(basket(trades, start if start is not None else idx.min(), idx.max()))


def run(workers: int = 6, build: Path = BUILD, test: Path = TEST) -> dict:
    jobs = [(f, tf, ex, fl, str(build)) for f, tf, ex, fl in product(FAMILIES, CLOCKS, EXITS, FILTERS)]
    with ProcessPoolExecutor(workers) as pool:
        grid = list(pool.map(_variant, jobs))
    df = pd.DataFrame(grid)
    best = df.sort_values("sharpe", ascending=False).groupby("family").head(1).sort_values("sharpe", ascending=False)
    out = {"variants": len(df), "build_sharpe_sd": round(float(df["sharpe"].std()), 3), "grid": grid, "best_per_family": best.to_dict("records"), "test": {}}
    from .backtest.metrics import deflated_sharpe
    top = best.iloc[0]
    tb = _variant_series(top, build)
    out["luck"] = {"best": f"{top['family']} {top['clock']} {top['exit']} {top['filter']}", "dsr_over_grid": round(float(deflated_sharpe(tb, len(df), (df['sharpe'].std() ** 2) / 365)), 4)}
    with ProcessPoolExecutor(workers) as pool:
        tests = list(pool.map(_variant, [(r.family, r.clock, r.exit, r.filter, str(test)) for r in best.itertuples()]))
        for r, t in zip(best.itertuples(), tests):
            ctrl = list(pool.map(_control, [(r.family, r.clock, r.exit, r.filter, str(test), 225 * 1000 + k) for k in range(CONTROL_DRAWS)]))
            p95 = float(np.percentile(ctrl, 95))
            out["test"][r.family] = {**t, "control_p95": round(p95, 3), "pass": bool(t["sharpe"] >= 0.75 and t["sharpe"] > p95)}
    return out


def _variant_series(r, root: Path) -> pd.Series:
    data = load(root)
    trades = {}
    for coin, raw in data.items():
        d = clock(raw, r.clock)
        side = filtered(FAMILIES[r.family](d).reindex(d.index).fillna(0).astype(int), d, r.filter)
        trades[coin] = simulate(d, side, r.exit, HOLD[r.clock])
    idx = pd.concat(data.values()).index
    return basket(trades, idx.min(), idx.max())


def variant_daily(fam: str, tf: str, ex: str, flt: str, root: Path) -> pd.Series:
    """A lab variant's daily net basket return on one period, warmed up where strat_lab.WARM says, scored from the period's start."""
    data, start = load_scored(root)
    trades = {}
    for coin, raw in data.items():
        d = clock(raw, tf)
        side = filtered(FAMILIES[fam](d).reindex(d.index).fillna(0).astype(int), d, flt)
        t = simulate(d, side, ex, HOLD[tf])
        trades[coin] = t[t["time"] >= start] if start is not None else t
    idx = pd.concat(data.values()).index
    return basket(trades, start if start is not None else idx.min(), idx.max())


GOLD_BUILD, GOLD_TEST = Path("data/lab/gold_build"), Path("data/lab/gold_test")
# Cluster 226, registered with 225's rules: the same 252 variants on gold, the market eight of the families were written for. Build on PAXG 1-hour
# bars 2024-06..2025-02 (the gold development dates already used); test once on PAXG 2020-08..2023-12, which no variant has seen. 2025-03 onward stays
# with superatr_stop_1h's forward record. Gold is one market, so each test is one coin's record, and its verdicts are read with that in mind.


if __name__ == "__main__":
    import sys
    gold = "--gold" in sys.argv
    r = run(build=GOLD_BUILD, test=GOLD_TEST) if gold else run()
    if gold:
        Path("reports/strat_lab_226_gold.json").write_text(json.dumps(r, indent=1, default=str), encoding="utf-8")
    Path("reports").mkdir(exist_ok=True)
    if not gold:
        Path("reports/strat_lab_225.json").write_text(json.dumps(r, indent=1, default=str), encoding="utf-8")
    print("variants", r["variants"], "build Sharpe sd", r["build_sharpe_sd"], "luck", r["luck"])
    for b in r["best_per_family"]:
        t = r["test"].get(b["family"], {})
        print(f"{b['family']:16s} build {b['sharpe']:+.2f} ({b['clock']} {b['exit']} {b['filter']}) | TEST {t.get('sharpe', float('nan')):+.2f} p95 {t.get('control_p95', float('nan')):+.2f} "
              f"annual {t.get('annual_pct')} % dd {t.get('max_dd_pct')} % trades {t.get('trades')} {'PASS' if t.get('pass') else ''}")
