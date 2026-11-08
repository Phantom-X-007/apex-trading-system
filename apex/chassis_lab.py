"""Cluster 235: the trend-book chassis on every entry rule.

The lab (cluster 225) and Throne's lab (cluster 228) put each entry on fixed ATR exits with equal size per coin. Five lab rules passed 2020-23
and all failed 2026 (cluster 227); no Throne rule passed both. The one rule that held in every period, bayes_v2 band_vt (cluster 230), differs
from them less in its entry than in its chassis: it holds a view continuously and sizes each coin to a volatility target. The hypothesis here is
that the entries were not empty and the chassis was wrong for a market that changes. So every entry rule is put on band_vt's chassis.

Registered before any result (2026-11-08):
  entries  the 14 lab families (strat_lab.FAMILIES, source defaults) and the 7 Throne strategies (throne_lab.NAMES; breakout is breakout_rr125),
           21 in all. Throne signals come from the cached sides in data/lab/throne_sides/{period}/{tf}/{name}.parquet.
  clocks   4h for every entry. 1h for the Throne strategies only, because their 1h sides are already cached for all three periods (build,
           test, y2026); the lab families are not run on 1h (cluster 225 found 1h too fast for the costs and recomputing them is slow).
  position stop-and-reverse: the side of the last nonzero signal, held until an opposite signal; flat only before the first signal. No ATR
           stop, target or time exit. Two variants per entry and clock: filter none, or filter trend (strat_lab.filtered 'trend' applied to the
           signals first, so an entry against the 200-bar EMA is ignored and the previous view is held). Lab entries: 2 variants; Throne: 4.
  size     bayes_v2.vol_weight (40 % annual vol from the last 30 days, capped at 2x) times the side, then bayes_v2.sticky (re-size only on a side
           change or more than 25 % drift). 1/N across coins.
  costs    bayes_v2.continuous_daily: decided at a bar's close, filled at the next open, 4.5 bp per unit of turnover, plus Binance perp funding
           (bayes_v2.funding) on what is held at each settlement.
  select   the best build Sharpe (data/lab/build, 2024-25) of each entry's variants. Build only.
  judge    data/lab/test (2020-23) and data/lab/y2026 (2026-01..10, warmed up on build's last three months via strat_lab.load_scored, scored
           from 2026-01-01). Control: 100 baskets with each coin's weight series shifted round in time by a random 30+ days (as bayes_v2), which
           keeps turnover and holding lengths and breaks the timing.
  pass     Sharpe >= 0.75 on test and >= 0.5 on 2026, and above the control's 95th percentile on both.
  book     registered: an equal-weight book of every entry whose selected variant has build Sharpe > 0 (decided on build), its daily return
           the mean of those entries' daily returns, judged on test and 2026 with the same thresholds; its control is the mean of the members'
           k-th control draws.
  seen     these periods are not fresh for every entry. 2020-23 was the test set of clusters 225 (lab families) and 228 (Throne), under the lab's
           chassis. 2026 was spent by cluster 227 on bayesian_trend, scalp_slayer, super_volume, scalper_dd and robot_momentum, by cluster 228 on
           all seven Throne strategies, and bayesian_trend's 2026 was used again in clusters 229-232. A pass by those entries is weaker evidence
           than a pass by an entry whose period was unseen; the report flags this per entry.
One trial cluster: 21 entries, 56 build variants.

python -m apex.chassis_lab [--workers 16]
"""
from __future__ import annotations

import argparse
import json
import math
from concurrent.futures import ProcessPoolExecutor
from functools import lru_cache
from pathlib import Path
from typing import Dict, List, Tuple

import numpy as np
import pandas as pd

from . import bayes_v2 as bv
from . import strat_lab as sl
from . import throne_lab as tl

PERIODS = {"build": sl.BUILD, "test": sl.TEST, "y2026": Path("data/lab/y2026")}
FILTERS = ("none", "trend")
CONTROL_DRAWS = 100
SEED0 = 235_000
PASS_TEST, PASS_2026 = 0.75, 0.5
ENTRIES: Dict[str, str] = {**{f: "lab" for f in sl.FAMILIES}, **{n: "throne" for n in tl.NAMES}}
CLOCKS = {"lab": ("4h",), "throne": ("4h", "1h")}
SEEN_2026 = {"bayesian_trend", "scalp_slayer", "super_volume", "scalper_dd", "robot_momentum", *tl.NAMES}


def hold_side(sig: pd.Series) -> pd.Series:
    """Stop-and-reverse: at each bar, the side of the last nonzero signal up to and including that bar (0 before the first)."""
    s = pd.Series(np.asarray(sig, dtype=float), index=sig.index)
    return s.where(s != 0).ffill().fillna(0.0)


def bars_per_day(tf: str) -> float:
    return pd.Timedelta("1D") / pd.Timedelta(tf)


def weights(d: pd.DataFrame, sig: pd.Series, flt: str, tf: str) -> pd.Series:
    """The weight decided at each bar's close: held side x vol target, made sticky."""
    side = sl.filtered(sig, d, flt) if flt != "none" else sig
    return bv.sticky(hold_side(side) * bv.vol_weight(d, bars_per_day(tf)))


@lru_cache(maxsize=None)
def _funding(coin: str) -> pd.Series:
    return bv.funding(coin)


@lru_cache(maxsize=8)
def _data(period: str):
    return sl.load_scored(PERIODS[period])


def signals(name: str, tf: str, period: str) -> Dict[str, Tuple[pd.DataFrame, pd.Series]]:
    """Per coin, the clocked bars and the entry's raw signal (+1/-1/0 at each close)."""
    data, _ = _data(period)
    out = {}
    if ENTRIES[name] == "throne":
        sides = pd.read_parquet(tl._cache_path(period, tf, name))
    for coin, raw in data.items():
        d = sl.clock(raw, tf)
        if ENTRIES[name] == "throne":
            s = sides[coin] if coin in sides else pd.Series(0, index=d.index)
        else:
            s = sl.FAMILIES[name](d)
        out[coin] = (d, s.reindex(d.index).fillna(0).astype(int))
    return out


def _span(period: str):
    data, start = _data(period)
    idx = pd.concat(data.values()).index
    first = start if start is not None else idx.min()
    return pd.date_range(first.floor("D"), idx.max().floor("D"), freq="D")


def shift_weights(w: pd.Series, rng, per_day: float) -> pd.Series:
    lo = int(30 * per_day)
    k = int(rng.integers(lo, max(lo + 1, len(w) - lo)))
    return pd.Series(np.roll(w.to_numpy(), k), index=w.index)


def book(name: str, tf: str, flt: str, period: str, draws: int = 0) -> Tuple[pd.Series, List[pd.Series]]:
    """(daily net 1/N book, list of `draws` circular-shift control books). Days before the scoring start are warm-up only."""
    days = _span(period)
    sigs = signals(name, tf, period)
    real = pd.Series(0.0, index=days)
    ctrl = [pd.Series(0.0, index=days) for _ in range(draws)]
    rngs = [np.random.default_rng(SEED0 + k) for k in range(draws)]
    for coin, (d, sig) in sigs.items():
        w = weights(d, sig, flt, tf)
        f = _funding(coin)
        real = real.add(bv.continuous_daily(d, w, f).reindex(days, fill_value=0.0), fill_value=0.0)
        for k in range(draws):
            ws = shift_weights(w, rngs[k], bars_per_day(tf))
            ctrl[k] = ctrl[k].add(bv.continuous_daily(d, ws, f).reindex(days, fill_value=0.0), fill_value=0.0)
    n = max(len(sigs), 1)
    return real / n, [c / n for c in ctrl]


def stats(b: pd.Series) -> dict:
    eq = (1 + b).cumprod()
    return {"sharpe": round(sl.sharpe(b), 3), "annual_pct": round(float(b.mean()) * 365 * 100, 2),
            "max_dd_pct": round(float((eq / eq.cummax() - 1).min()) * 100, 2)}


def _build_job(job):
    name, tf, flt = job
    b, _ = book(name, tf, flt, "build")
    return {"entry": name, "source": ENTRIES[name], "clock": tf, "filter": flt, **stats(b)}


def _held_job(job):
    name, tf, flt, period = job
    b, ctrl = book(name, tf, flt, period, CONTROL_DRAWS)
    return job, b, ctrl


def verdict(res: dict) -> dict:
    t, y = res["test"], res["y2026"]
    ok_t = t["sharpe"] >= PASS_TEST and t["sharpe"] > t["control_p95"]
    ok_y = y["sharpe"] >= PASS_2026 and y["sharpe"] > y["control_p95"]
    return {"pass_test": bool(ok_t), "pass_2026": bool(ok_y), "pass": bool(ok_t and ok_y)}


def run(workers: int = 16) -> dict:
    jobs = [(n, tf, fl) for n, src in ENTRIES.items() for tf in CLOCKS[src] for fl in FILTERS]
    with ProcessPoolExecutor(workers) as pool:
        grid = list(pool.map(_build_job, jobs))
        df = pd.DataFrame(grid)
        best = df.sort_values("sharpe", ascending=False).groupby("entry").head(1).sort_values("sharpe", ascending=False)
        held_jobs = [(r.entry, r.clock, r.filter, p) for r in best.itertuples() for p in ("test", "y2026")]
        held = list(pool.map(_held_job, held_jobs))
    series = {(j[0], j[3]): (b, c) for j, b, c in held}
    out = {"variants": len(df), "build_sharpe_sd": round(float(df["sharpe"].std()), 3), "grid": grid,
           "best_per_entry": best.to_dict("records"), "held": {}}
    for r in best.itertuples():
        res = {}
        for p in ("test", "y2026"):
            b, c = series[(r.entry, p)]
            res[p] = {**stats(b), "control_p95": round(float(np.percentile([sl.sharpe(x) for x in c], 95)), 3)}
        out["held"][r.entry] = {**res, **verdict(res), "seen_2026_before": r.entry in SEEN_2026}
    members = [r.entry for r in best.itertuples() if r.sharpe > 0]
    bk = {"members": members}
    if members:
        for p in ("test", "y2026"):
            b = pd.concat([series[(m, p)][0] for m in members], axis=1).fillna(0.0).mean(axis=1)
            cs = [pd.concat([series[(m, p)][1][k] for m in members], axis=1).fillna(0.0).mean(axis=1) for k in range(CONTROL_DRAWS)]
            bk[p] = {**stats(b), "control_p95": round(float(np.percentile([sl.sharpe(x) for x in cs], 95)), 3)}
        bk.update(verdict(bk))
    out["book"] = bk
    return out


def table(r: dict) -> str:
    lines = [f"{'entry':20s} {'build variant':14s} {'build':>6s} | {'test':>6s} {'p95':>6s} | {'2026':>6s} {'p95':>6s} | verdict"]
    for b in r["best_per_entry"]:
        h = r["held"][b["entry"]]
        flag = "PASS" if h["pass"] else ("test-only" if h["pass_test"] else ("2026-only" if h["pass_2026"] else ""))
        lines.append(f"{b['entry']:20s} {b['clock'] + ' ' + b['filter']:14s} {b['sharpe']:+6.2f} | {h['test']['sharpe']:+6.2f} {h['test']['control_p95']:+6.2f} "
                     f"| {h['y2026']['sharpe']:+6.2f} {h['y2026']['control_p95']:+6.2f} | {flag}{' (2026 seen)' if h['seen_2026_before'] else ''}")
    bk = r["book"]
    if bk.get("members"):
        lines.append(f"BOOK of {len(bk['members'])} (build Sharpe > 0): test {bk['test']['sharpe']:+.2f} p95 {bk['test']['control_p95']:+.2f} | "
                     f"2026 {bk['y2026']['sharpe']:+.2f} p95 {bk['y2026']['control_p95']:+.2f} | {'PASS' if bk['pass'] else 'FAIL'}")
    return "\n".join(lines)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=16)
    a = ap.parse_args()
    res = run(a.workers)
    Path("reports").mkdir(exist_ok=True)
    Path("reports/chassis_lab_235.json").write_text(json.dumps(res, indent=1, default=str), encoding="utf-8")
    print("variants", res["variants"], "build Sharpe sd", res["build_sharpe_sd"])
    print(table(res))
