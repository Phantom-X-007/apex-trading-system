"""Cluster 249 `vol_managed_band`: scale the bayes_band book by its own recent variance. An overlay on a fixed rule; one trial.

Registered 2026-11-09, before any result of this module was computed (reports/next_clusters_238.md item 5).

Hypothesis  trend books crash after volatility spikes (momentum-crash literature). Scaling the whole bayes_band book by its 20-day
            realised variance against that variance's 1-year median should cut the long drawdowns cluster 236 found (497 days on 2020-23)
            and lift Sharpe. Lookalike risk: regime gating (229) failed; this is continuous sizing, not on/off.

Book        bayes_band exactly as live and as clusters 231/232/236 score it, unchanged: bayes_v2 band_vt on 4h bars, posterior lengths
            30/60/120 blended at equal weight, 40 % vol target from 30 days capped 2x, sticky drift 0.25, enter 0.6/0.4, exit 0.5, a decision at
            a 4h close fills at the next open, 4.5 bp a side, Binance funding. Built with bayes_band_audit.weights / components / net (the
            "base" config), the mean over every (coin, length) slot. Must reproduce 236's Sharpes (test 1.067, y2026 1.015, fresh 1.195)
            before anything else is read. r_t = the book's daily net return; g_t = its mean gross exposure that day (components "expo").

Scaler      v_t   = variance (pandas .var, ddof 1) of r over the 20 days ending t (needs all 20).
            m_t   = median of v over the 365 days ending t (needs at least 60 values of v).
            s_t   = clip(m_{t-1} / v_{t-1}, 0.5, 1.5): the scale for day t uses data through day t-1 only. Where m_{t-1} or v_{t-1} is
                    missing, or v_{t-1} is 0, s_t = 1 (unscaled).
Scaled      R_t = s_t * r_t - |s_t - s_{t-1}| * g_t * 4.5e-4   (s before the first day = 1). Scaling the whole book scales its own
            turnover cost and funding by s_t; the second term charges the extra turnover of re-sizing every position at the day's start.
            Because |s_t w - s_{t-1} w'| <= s_t |w - w'| + |s_t - s_{t-1}| |w'|, this charge is an upper bound on the true extra cost.
Periods     test   data/lab/test, 2020-01..2023-12, 14 coins. No earlier book exists, so the scaler is 1 until it has 20 + 60 days.
            fresh  data/lab/fresh2020, 20 perps 2020-23 (as cluster 232), same warm-up limit.
            y2026  data/lab/y2026, bars warmed via strat_lab.load_scored (build's last three months), scored from 2026-01-01. The scaler's
                   history is the build book (data/lab/build, 2024-01..2025-12, same rule) followed by the 2026 book, so 2026 starts with a
                   full year of variance history; build days are history only, never scored.
Pass        ALL of:
            1. Sharpe(R) > Sharpe(r) on test, fresh and y2026 (daily, 365).
            2. On test, max drawdown of R smaller in depth than r's, AND longest drawdown (days under the running peak, as
               bayes_band_audit.longest_drawdown_days) shorter than r's.
            3. On test, block bootstrap of the paired days (circular, 30-day blocks, 1000 draws, seed 249): p = share of draws with
               Sharpe(R) - Sharpe(r) <= 0; need p < 0.1.
Reported, not in the pass: the same for fresh and y2026; per-year returns; mean / min / max scale; extra-turnover cost a year; a control of
            100 draws (seed 249_000 + k) in which the scale series is circularly shifted by a random 30 .. n-30 days (same scale
            distribution, wrong dates), its Sharpe 95th percentile per period.
If it fails, no other window, cap or target is tried.

python -m apex.vol_band   -> reports/vol_band_249.json, reports/vol_band_249.md
"""
from __future__ import annotations

import json
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Dict

import numpy as np
import pandas as pd

from . import bayes_band_audit as ba
from . import bayes_v2 as bv
from . import strat_lab as sl

VAR_DAYS, MED_DAYS, MED_MIN = 20, 365, 60
LO, HI = 0.5, 1.5
SIDE_COST = 4.5e-4
BLOCK, DRAWS, SEED = 30, 1000, 249
CONTROL_DRAWS = 100
PERIODS = ("build", "test", "fresh", "y2026")
REPRO = {"test": 1.067, "y2026": 1.015, "fresh": 1.195}
WORKERS = 12


# ---------- the overlay (tested in tests/test_vol_band.py) ----------

def scale_series(r: pd.Series) -> pd.Series:
    """s_t = clip(median_365(var20)_{t-1} / var20_{t-1}, 0.5, 1.5); 1 where not yet defined. Uses r through t-1 only."""
    v = r.rolling(VAR_DAYS, min_periods=VAR_DAYS).var()
    m = v.rolling(MED_DAYS, min_periods=MED_MIN).median()
    raw = (m / v.where(v > 0)).clip(LO, HI)
    return raw.shift(1).fillna(1.0)


def apply_scale(r: pd.Series, gross: pd.Series, s: pd.Series, side_cost: float = SIDE_COST) -> pd.Series:
    ds = s.diff().abs().fillna((s.iloc[:1] - 1.0).abs())
    return s * r - ds * gross.reindex(r.index).fillna(0.0) * side_cost


def block_bootstrap_p(a: pd.Series, b: pd.Series, block: int = BLOCK, draws: int = DRAWS, seed: int = SEED) -> dict:
    """Paired circular block bootstrap of Sharpe(a) - Sharpe(b). p = share of draws with the difference <= 0."""
    x, y = a.to_numpy(float), b.to_numpy(float)
    n = len(x)
    rng = np.random.default_rng(seed)
    k = int(np.ceil(n / block))
    diffs = np.empty(draws)
    for i in range(draws):
        starts = rng.integers(0, n, size=k)
        idx = ((starts[:, None] + np.arange(block)[None, :]) % n).ravel()[:n]
        xs, ys = x[idx], y[idx]
        diffs[i] = (xs.mean() / xs.std(ddof=1) - ys.mean() / ys.std(ddof=1)) * np.sqrt(365)
    return {"p": round(float((diffs <= 0).mean()), 4), "diff_p05": round(float(np.percentile(diffs, 5)), 3),
            "diff_median": round(float(np.median(diffs)), 3), "diff_p95": round(float(np.percentile(diffs, 95)), 3)}


def full_stats(r: pd.Series) -> dict:
    return {**ba.stats(r), "longest_dd_days": ba.longest_drawdown_days(r),
            "by_year_pct": {int(y): round(float(g.sum()) * 100, 1) for y, g in r.groupby(r.index.year)}}


# ---------- the base book ----------

def _coin_job(job):
    period, coin = job
    raw, start = ba._load_coin(period, coin)
    rate = bv.funding(coin)
    comps = []
    for n in ba.LENGTHS:
        d, w = ba.weights(raw, n, {})
        comps.append(ba.components(d, w, rate))
    return period, coin, start, raw.index.min(), raw.index.max(), comps


def base_books(workers: int = WORKERS) -> Dict[str, pd.DataFrame]:
    """Per period: daily DataFrame with r (net, 4.5 bp + funding) and g (gross exposure), as bayes_band_audit.books' base."""
    jobs = [(p, Path(f).stem) for p in PERIODS for f in sorted(ba.ROOTS[p].glob("*.parquet"))]
    per = {p: {"comps": [], "start": None, "lo": [], "hi": [], "coins": 0} for p in PERIODS}
    with ProcessPoolExecutor(workers) as pool:
        for period, coin, start, lo, hi, comps in pool.map(_coin_job, jobs):
            v = per[period]
            v["comps"] += comps
            v["start"], v["coins"] = start, v["coins"] + 1
            v["lo"].append(lo)
            v["hi"].append(hi)
    out = {}
    for p, v in per.items():
        first = v["start"] if v["start"] is not None else min(v["lo"])
        days = pd.date_range(first.floor("D"), max(v["hi"]).floor("D"), freq="D")
        n_slots = v["coins"] * len(ba.LENGTHS)
        book = sum(c.reindex(days, fill_value=0.0) for c in v["comps"]) / n_slots
        out[p] = pd.DataFrame({"r": ba.net(book), "g": book["expo"]})
    return out


def _scaled_for(p: str, books: Dict[str, pd.DataFrame]):
    """(r, g, s) on the scored days of period p; y2026's scaler history starts with the build book."""
    b = books[p]
    if p != "y2026":
        return b["r"], b["g"], scale_series(b["r"])
    hist = pd.concat([books["build"]["r"][books["build"].index < b.index[0]], b["r"]])
    return b["r"], b["g"], scale_series(hist).reindex(b.index)


def run(workers: int = WORKERS) -> dict:
    books = base_books(workers)
    out = {"cluster": 249, "name": "vol_managed_band",
           "rule": "s_t = clip(median_365(var20)_{t-1}/var20_{t-1}, 0.5, 1.5); R = s r - |ds| g 4.5bp",
           "reproduce": {p: round(sl.sharpe(books[p]["r"]), 3) for p in PERIODS}, "periods": {}}
    for p in ("test", "fresh", "y2026"):
        r, g, s = _scaled_for(p, books)
        R = apply_scale(r, g, s)
        ds = s.diff().abs().fillna((s.iloc[:1] - 1.0).abs())
        ctrl = []
        n = len(s)
        for k in range(CONTROL_DRAWS):
            rng = np.random.default_rng(SEED * 1000 + k)
            sh = int(rng.integers(30, n - 30))
            s_c = pd.Series(np.roll(s.to_numpy(), sh), index=s.index)
            ctrl.append(sl.sharpe(apply_scale(r, g, s_c)))
        out["periods"][p] = {
            "days": len(r), "unscaled": full_stats(r), "scaled": full_stats(R),
            "sharpe_diff": round(sl.sharpe(R) - sl.sharpe(r), 3),
            "scale": {"mean": round(float(s.mean()), 3), "min": round(float(s.min()), 3), "max": round(float(s.max()), 3),
                      "share_at_1_warmup": round(float((s == 1.0).mean()), 3),
                      "share_at_cap_hi": round(float((s >= HI).mean()), 3), "share_at_cap_lo": round(float((s <= LO).mean()), 3)},
            "extra_turnover_cost_pct_yr": round(float((ds * g * SIDE_COST).mean()) * 365 * 100, 3),
            "bootstrap": block_bootstrap_p(R, r),
            "control_shifted_scale_p95": round(float(np.percentile(ctrl, 95)), 3),
        }
    P = out["periods"]
    t = P["test"]
    checks = {
        "sharpe_up_test": t["scaled"]["sharpe"] > t["unscaled"]["sharpe"],
        "sharpe_up_fresh": P["fresh"]["scaled"]["sharpe"] > P["fresh"]["unscaled"]["sharpe"],
        "sharpe_up_y2026": P["y2026"]["scaled"]["sharpe"] > P["y2026"]["unscaled"]["sharpe"],
        "max_dd_smaller_test": t["scaled"]["max_dd_pct"] > t["unscaled"]["max_dd_pct"],
        "longest_dd_shorter_test": t["scaled"]["longest_dd_days"] < t["unscaled"]["longest_dd_days"],
        "bootstrap_p_below_0.1_test": t["bootstrap"]["p"] < 0.1,
    }
    out["checks"] = checks
    out["pass"] = bool(all(checks.values()))
    out["reproduced_236"] = all(abs(out["reproduce"][p] - v) < 0.005 for p, v in REPRO.items())
    return out


def _md(r: dict) -> str:
    L = ["# Cluster 249 `vol_managed_band`: bayes_band scaled by its own 20-day variance", "",
         f"Rule (registered in apex/vol_band.py before the run): {r['rule']}. Scale for day t uses returns through t-1.", "",
         f"Base reproduces cluster 236: {r['reproduce']} ({'yes' if r['reproduced_236'] else 'NO'}).", "",
         "| Period | Sharpe unscaled | Sharpe scaled | Annual % (u / s) | Max DD % (u / s) | Longest DD days (u / s) | Boot p | Shifted-scale p95 | Mean scale | Extra cost %/yr |",
         "|---|---|---|---|---|---|---|---|---|---|"]
    for p, v in r["periods"].items():
        u, s = v["unscaled"], v["scaled"]
        L.append(f"| {p} | {u['sharpe']} | {s['sharpe']} | {u['annual_pct']} / {s['annual_pct']} | {u['max_dd_pct']} / {s['max_dd_pct']} | "
                 f"{u['longest_dd_days']} / {s['longest_dd_days']} | {v['bootstrap']['p']} | {v['control_shifted_scale_p95']} | "
                 f"{v['scale']['mean']} | {v['extra_turnover_cost_pct_yr']} |")
    L += ["", "Checks: " + ", ".join(f"{k} {'yes' if ok else 'no'}" for k, ok in r["checks"].items()), "",
          f"**{'PASS' if r['pass'] else 'FAIL'}**", ""]
    for p, v in r["periods"].items():
        L.append(f"- {p} by year %, unscaled {v['unscaled']['by_year_pct']}, scaled {v['scaled']['by_year_pct']}")
    return "\n".join(L) + "\n"


if __name__ == "__main__":
    res = run()
    Path("reports").mkdir(exist_ok=True)
    Path("reports/vol_band_249.json").write_text(json.dumps(res, indent=1, default=str), encoding="utf-8")
    Path("reports/vol_band_249.md").write_text(_md(res), encoding="utf-8")
    print(_md(res))
