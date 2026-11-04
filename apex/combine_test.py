"""Trial cluster 32: does combining the estate's systems create an edge that none has alone?

Pre-registered 2026-11-04, after cluster 30 but before any combination was computed. Input is the cluster 30 trade list
(the six Throne strategies that trade at defaults, plus breakout_rr125). No parameter is searched. 2026 is not read.

Window  2024-10-01 .. 2025-12-31, the span where every input exists. Costs 13 bp round trip.
Filters, each applied to (a) all strategies pooled and (b) momentum alone, the only near-miss in cluster 30:
  consensus2  another Throne strategy entered the same coin and direction in the last 4 bars (1 h), none the other way
  consensus3  two others
  trend       direction matches APEX ts_trend (20/60/120 d) as of the last closed hour
  ml_deep     direction matches the sign of the online CNN's 60-minute prediction (cluster 28)
  ml_search   direction matches the sign of the walk-forward model's 60-minute prediction (cluster 25)
  all3        consensus2 + trend + ml_deep
Exits, (a) and (b): partial_exit is Throne's documented plan, which its own backtester does not model: 40 % at 1.5 R, stop to
  breakeven, 30 % at 2.5 R, remaining 30 % trailed by 1.5 ATR(14). Stop before target within a bar.
That is 14 variants, so the bar is raised for 14 tries.

Predictions are read as of at least one minute before the entry bar opens, so a prediction stamped at the entry minute,
which could use that minute's close, is never seen.

PASS needs ALL of: >= 100 trades, mean net R > 0 with t >= 2.7 (one-sided Bonferroni for 14), daily Sharpe >= 0.5, positive in
2024 Q4 and in 2025, and for filters a mean above the 95th percentile of random subsets of the same size.
Filtering keeps Throne's original trade sequence: a slot freed by a filtered trade is not reused.

Run:  python -m apex.combine_test
"""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Dict, List

import numpy as np
import pandas as pd

from .throne_test import COST_BP, ROOT, load_bars

WINDOW_START, WINDOW_END = pd.Timestamp("2024-10-01"), pd.Timestamp("2026-01-01")
PRED_COINS = ["BTC", "ETH", "SOL", "XRP", "DOGE", "BNB", "AVAX", "LINK", "SUI", "ADA"]   # coin index order of data/m1 predictions
MIN_T = 2.7
RISK = 0.001


def load_trades() -> pd.DataFrame:
    d = ROOT / "reports" / "throne"
    t = pd.concat([pd.read_parquet(d / "trades_dev.parquet"), pd.read_parquet(d / "trades_variants.parquet")], ignore_index=True)
    t["t_in"], t["t_out"] = pd.to_datetime(t["t_in"]), pd.to_datetime(t["t_out"])
    return t.sort_values("t_in").reset_index(drop=True)


def consensus(t: pd.DataFrame, k: int, window: pd.Timedelta = pd.Timedelta(hours=1)) -> pd.Series:
    """True where at least k other strategies agree in the window and none disagrees. Looks back only."""
    out = pd.Series(False, index=t.index)
    for _, g in t.groupby("coin"):
        g = g.sort_values("t_in")
        times, dirs, strat, idx = g["t_in"].to_numpy(), g["dir"].to_numpy(), g["strategy"].to_numpy(), g.index.to_numpy()
        lo = 0
        for i in range(len(g)):
            while times[lo] < times[i] - window.to_timedelta64():
                lo += 1
            j = np.arange(lo, i + 1)
            j = j[(j != i) & (strat[j] != strat[i])]
            same = set(strat[j][dirs[j] == dirs[i]])
            opposed = bool((dirs[j] != dirs[i]).any())
            out.loc[idx[i]] = len(same) >= k and not opposed
    return out


def trend_z(coin: str) -> pd.Series:
    """ts_trend's score, stamped at the end of the hour it was computed from."""
    b = load_bars(coin, tf="1h")["close"]
    lp = np.log(b)
    hv = lp.diff().rolling(24 * 30, min_periods=24 * 10).std()
    dv = hv * math.sqrt(24)
    z = sum(((lp - lp.shift(24 * n)) / (dv * math.sqrt(n))).clip(-3, 3) for n in (20, 60, 120)) / 3
    z.index = z.index + pd.Timedelta(hours=1)
    return z.dropna()


def asof(t: pd.DataFrame, series: Dict[str, pd.Series], lag: pd.Timedelta = pd.Timedelta(0)) -> pd.Series:
    """The latest value stamped at or before t_in - lag, per coin. NaN if there is none."""
    out = pd.Series(np.nan, index=t.index, dtype=float)
    for coin, g in t.groupby("coin"):
        s = series.get(coin)
        if s is None or s.empty:
            continue
        s = s[~s.index.duplicated(keep="last")].sort_index()
        pos = s.index.searchsorted((g["t_in"] - lag).to_numpy(), side="right") - 1
        vals = np.where(pos >= 0, s.to_numpy()[np.clip(pos, 0, None)], np.nan)
        out.loc[g.index] = vals
    return out


def load_deep() -> Dict[str, pd.Series]:
    d = pd.read_parquet(ROOT / "data" / "m1" / "_deep_dev_preds.parquet", columns=["coin", "time", "p60"])
    return {PRED_COINS[int(c)]: g.set_index("time")["p60"] for c, g in d.groupby("coin")}


def load_search() -> Dict[str, pd.Series]:
    d = pd.read_parquet(ROOT / "data" / "m1" / "_dev_preds_60.parquet", columns=["pred", "coin"])
    return {PRED_COINS[int(c)]: g["pred"] for c, g in d.groupby("coin")}


def partial_exit_r(t: pd.DataFrame, cost_bp: float = COST_BP) -> pd.Series:
    """Net R of each trade under the documented plan. Later bars only; the stop is checked first in each bar."""
    out = pd.Series(np.nan, index=t.index, dtype=float)
    for coin, g in t.groupby("coin"):
        b = load_bars(coin)
        o, h, l, c = (b[k].to_numpy(float) for k in ("open", "high", "low", "close"))
        tr = np.maximum(h - l, np.maximum(np.abs(h - np.r_[c[0], c[:-1]]), np.abs(l - np.r_[c[0], c[:-1]])))
        atr = pd.Series(tr).rolling(14).mean().to_numpy()
        starts = b.index.searchsorted(g["t_in"].to_numpy())
        for ix, s, d, e, dist in zip(g.index, starts, g["dir"].to_numpy(), g["entry"].to_numpy(), g["sl_dist"].to_numpy()):
            stop, left, pnl, stage = e - d * dist, 1.0, 0.0, 0
            tp1, tp2, done = e + d * 1.5 * dist, e + d * 2.5 * dist, False
            for i in range(s, len(o)):
                hit_stop = l[i] <= stop if d > 0 else h[i] >= stop
                if hit_stop:
                    px = min(o[i], stop) if d > 0 else max(o[i], stop)
                    pnl += left * d * (px - e)
                    done = True
                    break
                best = h[i] if d > 0 else l[i]
                if stage == 0 and d * (best - tp1) >= 0:
                    pnl += 0.40 * d * (tp1 - e)
                    left, stage, stop = 0.60, 1, e
                if stage == 1 and d * (best - tp2) >= 0:
                    pnl += 0.30 * d * (tp2 - e)
                    left, stage = 0.30, 2
                if stage == 2 and np.isfinite(atr[i]):         # takes effect from the next bar
                    trail = best - d * 1.5 * atr[i]
                    stop = max(stop, trail) if d > 0 else min(stop, trail)
            if not done:
                pnl += left * d * (c[-1] - e)
            out.loc[ix] = (pnl - e * cost_bp * 1e-4) / dist
    return out


def evaluate(r: pd.Series, t_out: pd.Series, name: str, pool: np.ndarray = None, seed: int = 32) -> dict:
    r = r.dropna()
    n = len(r)
    res = {"variant": name, "trades": n}
    if n < 2:
        return {**res, "pass": False, "failed": ["trades>=100"]}
    sd = r.std(ddof=1)
    tstat = float(r.mean() / sd * math.sqrt(n)) if sd > 0 else 0.0
    days = pd.date_range(WINDOW_START, WINDOW_END - pd.Timedelta(days=1))
    daily = (r * RISK).groupby(t_out.loc[r.index].dt.floor("D")).sum().reindex(days, fill_value=0.0)
    sharpe = float(daily.mean() / daily.std() * math.sqrt(365)) if daily.std() > 0 else 0.0
    q4, y25 = float(daily[:"2024-12-31"].sum()), float(daily["2025-01-01":].sum())
    checks = {"trades>=100": n >= 100, f"mean_r>0,t>={MIN_T}": r.mean() > 0 and tstat >= MIN_T, "sharpe>=0.5": sharpe >= 0.5, "q4_2024_up": q4 > 0, "2025_up": y25 > 0}
    res.update(win=round(float((r > 0).mean()), 3), mean_r=round(float(r.mean()), 4), t=round(tstat, 2), sharpe=round(sharpe, 2), q4_2024_r=round(q4 / RISK, 1), y2025_r=round(y25 / RISK, 1))
    if pool is not None and n <= len(pool):
        rng = np.random.default_rng(seed)
        draws = np.array([rng.choice(pool, n, replace=False).mean() for _ in range(1000)])
        res["random_p95"] = round(float(np.quantile(draws, 0.95)), 4)
        checks["beats_random_subset"] = bool(r.mean() > res["random_p95"])
    res["failed"] = [k for k, v in checks.items() if not v]
    res["pass"] = not res["failed"]
    return res


def main():
    t = load_trades()
    t = t[(t["t_in"] >= WINDOW_START) & (t["t_in"] < WINDOW_END)].reset_index(drop=True)
    print("trades in window", len(t), t["strategy"].nunique(), "strategies", flush=True)
    coins = sorted(t["coin"].unique())
    lag = pd.Timedelta(minutes=1)
    z = asof(t, {c: trend_z(c) for c in coins})
    deep = asof(t, load_deep(), lag)
    search = asof(t, load_search(), lag)
    c2 = consensus(t, 2 - 1)
    c3 = consensus(t, 3 - 1)
    print("inputs built; coverage trend %.3f deep %.3f search %.3f" % (z.notna().mean(), deep.notna().mean(), search.notna().mean()), flush=True)
    d = t["dir"].to_numpy()
    tr_ok, deep_ok, search_ok = pd.Series(np.sign(z) == d, index=t.index), pd.Series(np.sign(deep) == d, index=t.index), pd.Series(np.sign(search) == d, index=t.index)
    filters = {"consensus2": c2, "consensus3": c3, "trend": tr_ok, "ml_deep": deep_ok, "ml_search": search_ok, "all3": c2 & tr_ok & deep_ok}
    partial = partial_exit_r(t)
    sets = {"pooled": pd.Series(True, index=t.index), "momentum": t["strategy"] == "momentum"}
    rows: List[dict] = []
    for sname, sel in sets.items():
        rows.append({**evaluate(t.loc[sel, "r"], t["t_out"], f"{sname}|BASELINE"), "pass": None})
        for fname, f in filters.items():
            rows.append(evaluate(t.loc[sel & f, "r"], t["t_out"], f"{sname}|{fname}", pool=t.loc[sel, "r"].to_numpy()))
        rows.append(evaluate(partial[sel], t["t_out"], f"{sname}|partial_exit"))
    table = pd.DataFrame(rows)
    out = ROOT / "reports" / "throne"
    (out / "summary_combine.json").write_text(json.dumps(rows, indent=2, default=str), encoding="utf-8")
    pd.set_option("display.width", 240, "display.max_columns", 30, "display.max_colwidth", 70)
    print(table.to_string())
    print("PASSED:", [r["variant"] for r in rows if r.get("pass")])


if __name__ == "__main__":
    main()
