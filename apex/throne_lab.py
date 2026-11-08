"""Cluster 228: Throne's seven technical strategies rebuilt in the strategy lab, judged on three separate periods.

Cluster 30 ran Throne's strategies exactly as Throne runs them: 15-minute bars, their own fixed stop and target, 13 bp. All seven lost. The lab
(cluster 225) showed the owner's TradingView rules failed for the same two reasons, a clock too fast for the costs and no real exits, and that rebuilt
on 4-hour bars with ATR exits five of them passed 2020-23. Cluster 227 then showed those five failed 2026. So this cluster asks the same question of
Throne's entries, and demands all three periods before anything counts.

Registered before any result (2026-11-08):
  entries  the seven strategies in apex/throne/strategies with their default parameters, except breakout, which uses breakout_rr125 (cluster 30's
           declared variant; the default cannot trade). Each sees the last 200 bars of its own clock, with Throne's RegimeDetector result injected
           as its scheduler does, and its simulated clock set to the bar. A signal on a bar's close is that bar's side (+1 long, -1 short).
  grid     exactly the lab's: clock 1h or 4h, exits bracket / trail / hold, filters none / trend / calm, 9 bp, one position per coin, 1/N book.
           7 x 2 x 3 x 3 = 126 variants.
  periods  build: data/lab/build (31 coins, 2024-25), where all 126 run and the best of each strategy is chosen.
           test:  data/lab/test (14 coins, 2020-23), and y2026: data/lab/y2026 (20 coins, 2026-01..10). Neither has been seen by a Throne
           strategy on these clocks; 2026 was spent by cluster 227 on other rules, not these. 2026 is warmed up on build's last three months
           (strat_lab.WARM) and scored from 2026-01-01, as 227 was; a first launch without the warm-up was stopped before any result.
  pass     on BOTH test and 2026: Sharpe above the 95th percentile of 100 random-entry baskets through the same exit and filter, with
           Sharpe >= 0.75 on test and >= 0.5 on 2026 (ten months).
One trial cluster. Signals are cached in data/lab/throne_sides so the grid and the controls reuse one pass of each strategy.

python -m apex.throne_lab [--workers 24]
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from concurrent.futures import ProcessPoolExecutor
from itertools import product
from pathlib import Path
from typing import Dict

import numpy as np
import pandas as pd

from . import strat_lab as sl

NAMES = ["liquidity_sweep", "trend_continuation", "breakout_rr125", "momentum", "mean_reversion", "scalping", "sr_fibo"]
PERIODS = {"build": sl.BUILD, "test": sl.TEST, "y2026": Path("data/lab/y2026")}
CACHE = Path("data/lab/throne_sides")
WINDOW = 200
CONTROL_DRAWS = 100
PASS_TEST, PASS_2026 = 0.75, 0.5


def throne_sides(name: str, d: pd.DataFrame, tf: str, pair: str) -> pd.Series:
    """Run one Throne strategy bar by bar over d, seeing only the past, and return the side it signalled at each close."""
    logging.disable(logging.CRITICAL)
    from . import throne_test as tt
    from .throne.regime_detector import RegimeDetector
    from .throne.types import Direction, MarketData, MarketType
    s, rd = tt.build(name), RegimeDetector()
    sys.modules[type(s).__module__].datetime = tt.SimClock
    bar = d.index[1] - d.index[0]
    o, h, l, c, v = (d[k].astype(float).tolist() for k in ("open", "high", "low", "close", "volume"))
    ts = [t.to_pydatetime() for t in d.index]
    out = np.zeros(len(d), dtype=int)
    for i in range(WINDOW, len(d)):
        tt.SimClock.current = (d.index[i] + bar).to_pydatetime()
        a = i + 1 - WINDOW
        md = MarketData(pair=pair, timeframe=tf, market=MarketType.CRYPTO, opens=o[a:i + 1], highs=h[a:i + 1], lows=l[a:i + 1],
                        closes=c[a:i + 1], volumes=v[a:i + 1], timestamps=ts[a:i + 1])
        try:
            r = rd.detect(md)
            md.extra["regime"] = r[0] if isinstance(r, tuple) else r
        except Exception:
            pass
        try:
            sig = s.generate_signal(md)
        except Exception:
            sig = None
        if sig is not None:
            out[i] = 1 if sig.direction == Direction.LONG else -1
    return pd.Series(out, index=d.index)


def _cache_path(period: str, tf: str, name: str) -> Path:
    return CACHE / period / tf / f"{name}.parquet"


def _sides_job(job):
    period, tf, name = job
    p = _cache_path(period, tf, name)
    if p.exists():
        return job
    cols = {}
    for coin, raw in sl.load_scored(PERIODS[period])[0].items():
        d = sl.clock(raw, tf)
        cols[coin] = throne_sides(name, d, tf, f"{coin}/USDT")
    p.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(cols).to_parquet(p)
    return job


def _trades(name, tf, ex, flt, period, rng=None):
    sides = pd.read_parquet(_cache_path(period, tf, name))
    trades = {}
    data, start = sl.load_scored(PERIODS[period])
    for coin, raw in data.items():
        d = sl.clock(raw, tf)
        real = sides[coin].reindex(d.index).fillna(0).astype(int)
        if rng is not None:                                   # random entries at the strategy's own signal rate
            rate = float((real != 0).mean())
            real = pd.Series(np.where(rng.random(len(d)) < rate, rng.choice([-1, 1], size=len(d)), 0), index=d.index)
        t = sl.simulate(d, sl.filtered(real, d, flt), ex, sl.HOLD[tf])
        trades[coin] = t[t["time"] >= start] if start is not None else t
    return trades


def _span(period):
    data, start = sl.load_scored(PERIODS[period])
    idx = pd.concat(data.values()).index
    return (start if start is not None else idx.min()), idx.max()


def _variant(job):
    name, tf, ex, flt, period = job
    trades = _trades(name, tf, ex, flt, period)
    b = sl.basket(trades, *_span(period))
    eq = (1 + b).cumprod()
    return {"family": name, "clock": tf, "exit": ex, "filter": flt, "period": period, "trades": int(sum(len(t) for t in trades.values())),
            "sharpe": round(sl.sharpe(b), 3), "annual_pct": round(float(b.mean()) * 365 * 100, 2),
            "max_dd_pct": round(float((eq / eq.cummax() - 1).min()) * 100, 2)}


def _control(job):
    name, tf, ex, flt, period, seed = job
    return sl.sharpe(sl.basket(_trades(name, tf, ex, flt, period, np.random.default_rng(seed)), *_span(period)))


def daily(name, tf, ex, flt, period) -> pd.Series:
    """The variant's daily net basket return, for the regime gate (cluster 229)."""
    return sl.basket(_trades(name, tf, ex, flt, period), *_span(period))


def run(workers: int = 24) -> dict:
    with ProcessPoolExecutor(workers) as pool:
        list(pool.map(_sides_job, [(p, tf, n) for p in PERIODS for tf in sl.CLOCKS for n in NAMES]))
        grid = list(pool.map(_variant, [(n, tf, ex, fl, "build") for n, tf, ex, fl in product(NAMES, sl.CLOCKS, sl.EXITS, sl.FILTERS)]))
        df = pd.DataFrame(grid)
        best = df.sort_values("sharpe", ascending=False).groupby("family").head(1).sort_values("sharpe", ascending=False)
        out = {"variants": len(df), "build_sharpe_sd": round(float(df["sharpe"].std()), 3), "grid": grid, "best_per_family": best.to_dict("records"), "held": {}}
        for r in best.itertuples():
            res = {}
            for period in ("test", "y2026"):
                t = _variant((r.family, r.clock, r.exit, r.filter, period))
                ctrl = list(pool.map(_control, [(r.family, r.clock, r.exit, r.filter, period, 228_000 + k) for k in range(CONTROL_DRAWS)]))
                res[period] = {**t, "control_p95": round(float(np.percentile(ctrl, 95)), 3)}
            ok_t = res["test"]["sharpe"] >= PASS_TEST and res["test"]["sharpe"] > res["test"]["control_p95"]
            ok_26 = res["y2026"]["sharpe"] >= PASS_2026 and res["y2026"]["sharpe"] > res["y2026"]["control_p95"]
            out["held"][r.family] = {**res, "pass_test": bool(ok_t), "pass_2026": bool(ok_26), "pass": bool(ok_t and ok_26)}
    return out


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=24)
    a = ap.parse_args()
    r = run(a.workers)
    Path("reports").mkdir(exist_ok=True)
    Path("reports/throne_lab_228.json").write_text(json.dumps(r, indent=1, default=str), encoding="utf-8")
    print("variants", r["variants"], "build Sharpe sd", r["build_sharpe_sd"])
    for b in r["best_per_family"]:
        h = r["held"][b["family"]]
        print(f"{b['family']:20s} build {b['sharpe']:+.2f} ({b['clock']} {b['exit']} {b['filter']}) | TEST {h['test']['sharpe']:+.2f} p95 {h['test']['control_p95']:+.2f} "
              f"| 2026 {h['y2026']['sharpe']:+.2f} p95 {h['y2026']['control_p95']:+.2f} ann {h['y2026']['annual_pct']} % {'PASS' if h['pass'] else ''}")
