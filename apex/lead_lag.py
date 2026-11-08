"""Cluster 243: BTC -> altcoin lead-lag. Do alts under-react to a large BTC hourly move and catch up over the next 1 to 6 hours?

Prior work, read before registering: MASTER_PLAN's btc_lead (apex/edges.py, 2022-26) traded every BTC move above 1 sigma, held 1 hour, and lost
(net Sharpe -6.26, -1.64 even at a 2 bp maker fee). This cluster asks the narrower question that one left open: only large moves (2 or 3 sigma),
and holding long enough (up to 6 hours) for a slow catch-up to pay for the cost. ESTATE_LEDGER has no other lead/lag/beta trial on these terms.

Registered before any result (2026-11-09):
  trigger  at each 1-hour close t, BTC's last-hour return r_btc(t) (close to close) exceeds k x the sd of BTC's hourly returns over the 720 hours
           before t (t itself excluded), in either direction
  residual for each alt, beta = cov(alt, BTC) / var(BTC) over the 720 hours before t; expected catch-up g = beta x r_btc(t) - r_alt(t)
  position each alt with a beta and a return at t takes sign(g), weight 1/N (N = alts live at t) x vol scale, vol scale = 40 % annual over the
           alt's last 720 hourly returns (through t), capped at 2x, as bayes_v2's vol_weight. BTC itself is not traded
  hold     decided at close t, filled at open t+1, held H hours, closed at open t+1+H. A new trigger inside a hold replaces the book (its weights
           and a fresh H hours); the change is paid as turnover
  cost     4.5 bp per side on turnover (9 bp a round trip, the lab's cost) plus Binance perp funding on what is held at each settlement
           (bayes_v2.funding)
  grid     k in {2, 3} x H in {1, 3, 6} = 6 variants, all run on data/lab/build (2024-25); the one with the best build Sharpe is chosen there only
  held     the chosen variant once on data/lab/test (2020-23) and data/lab/y2026 (2026-01..10, warmed on build's last three months via
           strat_lab.load_scored, scored from 2026-01-01)
  control  200 draws; each places the same number of trigger hours as the real rule (in the scored window) at random hours, and takes the same
           residual trade there (sign of beta x r_btc - r_alt, same sizing, hold and costs)
  pass     Sharpe >= 0.75 on test and >= 0.5 on 2026, above the control's 95th percentile on both, and Sharpe > 0 on both at 9 bp per side
           (the cost-stress check, reported beside it). One trial cluster.
  report   reports/lead_lag_243.json and .md. All six variants' held numbers are written too, for information only; the verdict is the chosen one's.

python -m apex.lead_lag
"""
from __future__ import annotations

import json
import math
from concurrent.futures import ProcessPoolExecutor
from itertools import product
from pathlib import Path

import numpy as np
import pandas as pd

from . import strat_lab as sl
from .bayes_v2 import funding

PERIODS = {"build": sl.BUILD, "test": sl.TEST, "y2026": Path("data/lab/y2026")}
KS = (2.0, 3.0)
HOLDS = (1, 3, 6)
WIN = 720                       # 30 days of hours
TARGET_VOL, MAX_W = 0.40, 2.0
SIDE_BP = 4.5
STRESS_SIDE_BP = 9.0
CONTROL_DRAWS = 200
SEED = 243_000


def panel(data: dict) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Closes and opens on BTC's hourly index (alts reindexed; missing bars stay NaN)."""
    idx = data["BTC"].index
    close = pd.DataFrame({c: d["close"].reindex(idx) for c, d in data.items()})
    opn = pd.DataFrame({c: d["open"].reindex(idx) for c, d in data.items()})
    return close, opn


def features(close: pd.DataFrame):
    """Everything known at close t: returns through t, BTC sd and betas from the WIN hours before t, alt vol scale through t."""
    r = close.pct_change(fill_method=None)
    b = r["BTC"]
    alts = [c for c in close.columns if c != "BTC"]
    ra = r[alts]
    mp = WIN // 2
    sd_prev = b.rolling(WIN, min_periods=mp).std().shift(1)
    var_prev = b.rolling(WIN, min_periods=mp).var().shift(1)
    cov_prev = ra.rolling(WIN, min_periods=mp).cov(b).shift(1)
    beta = cov_prev.div(var_prev, axis=0)
    vol = ra.rolling(WIN, min_periods=mp).std() * math.sqrt(24 * 365)
    vscale = (TARGET_VOL / vol).clip(upper=MAX_W)
    gap = beta.mul(b, axis=0) - ra                      # expected catch-up: beta x BTC move minus what the alt did
    side = np.sign(gap)
    live = side.notna() & vscale.notna() & (side != 0)
    n = live.sum(axis=1).replace(0, np.nan)
    w = (side * vscale).where(live, 0.0).div(n, axis=0).fillna(0.0)
    return b, sd_prev, w


def trigger_hours(b: pd.Series, sd_prev: pd.Series, k: float) -> np.ndarray:
    return ((b.abs() > k * sd_prev) & sd_prev.notna()).to_numpy()


def book_weights(trig: np.ndarray, w: pd.DataFrame, hold: int) -> pd.DataFrame:
    """Weight decided at close t: the latest trigger's weights while within `hold` hours of it, else 0. Row t is held from open t+1."""
    W = np.zeros(w.shape)
    wv = w.to_numpy()
    last = -10 ** 9
    for t in range(len(trig)):
        if trig[t]:
            last = t
        if t - last < hold:
            W[t] = wv[last]
    return pd.DataFrame(W, index=w.index, columns=w.columns)


def daily_pnl(W: pd.DataFrame, opn: pd.DataFrame, side_bp: float, rates: dict | None) -> pd.Series:
    """Summed over alts, by day: held weight times open-to-open return, less turnover cost, less funding at each settlement."""
    held = W.shift(1).fillna(0.0)                       # in force during bar i: decided at close i-1, filled at open i
    o = opn[W.columns]
    ret = (o.shift(-1) / o - 1).fillna(0.0)             # open i to open i+1
    turn = held.diff().abs()
    turn.iloc[0] = held.iloc[0].abs()
    pnl = (held * ret).sum(axis=1) - turn.sum(axis=1) * side_bp * 1e-4
    out = pnl.groupby(pnl.index.floor("D")).sum()
    if rates:
        for c, rate in rates.items():
            if c not in held.columns or not len(rate):
                continue
            r = rate[(rate.index >= held.index[0]) & (rate.index <= held.index[-1])]
            at = held[c].reindex(r.index - pd.Timedelta(milliseconds=1), method="ffill").fillna(0.0).to_numpy()
            f = pd.Series(-at * r.to_numpy(), index=r.index)
            out = out.add(f.groupby(f.index.floor("D")).sum(), fill_value=0.0)
    return out


_CACHE: dict = {}


def _prep(period: str):
    if period not in _CACHE:
        data, start = sl.load_scored(PERIODS[period])
        close, opn = panel(data)
        b, sd_prev, w = features(close)
        rates = {c: funding(c) for c in w.columns}
        first = start if start is not None else close.index.min()
        _CACHE[period] = (opn, b, sd_prev, w, rates, pd.Timestamp(first))
    return _CACHE[period]


def _score(W, opn, rates, first, side_bp):
    d = daily_pnl(W, opn, side_bp, rates)
    days = pd.date_range(first.floor("D"), opn.index.max().floor("D"), freq="D")
    return d.reindex(days, fill_value=0.0)


def _stats(x: pd.Series) -> dict:
    eq = (1 + x).cumprod()
    return {"sharpe": round(sl.sharpe(x), 3), "annual_pct": round(float(x.mean()) * 365 * 100, 2),
            "max_dd_pct": round(float((eq / eq.cummax() - 1).min()) * 100, 2)}


def variant(job) -> dict:
    k, hold, period = job
    opn, b, sd_prev, w, rates, first = _prep(period)
    trig = trigger_hours(b, sd_prev, k)
    W = book_weights(trig, w, hold)
    scored = (b.index >= first)
    out = {"k": k, "hold": hold, "period": period, "triggers": int((trig & scored).sum()),
           **_stats(_score(W, opn, rates, first, SIDE_BP))}
    out["stress_9bp"] = _stats(_score(W, opn, rates, first, STRESS_SIDE_BP))
    out["gross"] = _stats(_score(W, opn, None, first, 0.0))
    return out


def control(job) -> float:
    k, hold, period, seed = job
    opn, b, sd_prev, w, rates, first = _prep(period)
    real = trigger_hours(b, sd_prev, k)
    ok = (b.index >= first) & sd_prev.notna().to_numpy()
    n = int((real & ok).sum())
    pool = np.flatnonzero(ok)
    rng = np.random.default_rng(seed)
    trig = np.zeros(len(b), dtype=bool)
    trig[rng.choice(pool, size=min(n, len(pool)), replace=False)] = True
    return sl.sharpe(_score(book_weights(trig, w, hold), opn, rates, first, SIDE_BP))


def run(workers: int = 16) -> dict:
    with ProcessPoolExecutor(workers) as pool:
        grid = list(pool.map(variant, [(k, h, "build") for k, h in product(KS, HOLDS)]))
        df = pd.DataFrame(grid).sort_values("sharpe", ascending=False)
        best = df.iloc[0]
        k, h = float(best["k"]), int(best["hold"])
        out = {"cluster": 243, "variants": len(df), "build_grid": grid, "chosen": {"k": k, "hold": h, "build_sharpe": float(best["sharpe"])},
               "held": {}}
        for period in ("test", "y2026"):
            t = variant((k, h, period))
            ctrl = list(pool.map(control, [(k, h, period, SEED + (0 if period == "test" else 10_000) + i) for i in range(CONTROL_DRAWS)]))
            t["control_p95"] = round(float(np.percentile(ctrl, 95)), 3)
            t["control_median"] = round(float(np.median(ctrl)), 3)
            out["held"][period] = t
        out["info_all_variants_held"] = list(pool.map(variant, [(kk, hh, p) for kk, hh in product(KS, HOLDS) for p in ("test", "y2026")]))
    ht, hy = out["held"]["test"], out["held"]["y2026"]
    out["checks"] = {
        "test_sharpe_ge_0.75": ht["sharpe"] >= 0.75, "y2026_sharpe_ge_0.5": hy["sharpe"] >= 0.5,
        "test_above_control_p95": ht["sharpe"] > ht["control_p95"], "y2026_above_control_p95": hy["sharpe"] > hy["control_p95"],
        "survives_9bp_both": ht["stress_9bp"]["sharpe"] > 0 and hy["stress_9bp"]["sharpe"] > 0}
    out["pass"] = bool(all(out["checks"].values()))
    return out


def write_md(r: dict, path: Path) -> None:
    L = ["# Cluster 243: BTC -> altcoin lead-lag", "",
         "Registered in `apex/lead_lag.py` before results. One trial cluster, 6 variants (k in {2,3} x H in {1,3,6}), chosen on build 2024-25.", "",
         "## Build grid (4.5 bp/side + funding)", "", "| k | H | triggers | Sharpe | annual % | max DD % | gross Sharpe |", "|---|---|---|---|---|---|---|"]
    for g in sorted(r["build_grid"], key=lambda x: (x["k"], x["hold"])):
        L.append(f"| {g['k']:.0f} | {g['hold']} | {g['triggers']} | {g['sharpe']:+.2f} | {g['annual_pct']:+.2f} | {g['max_dd_pct']:.2f} | {g['gross']['sharpe']:+.2f} |")
    c = r["chosen"]
    L += ["", f"Chosen on build: k = {c['k']:.0f}, H = {c['hold']} (build Sharpe {c['build_sharpe']:+.2f}).", "",
          "## Held periods (chosen variant)", "",
          "| period | triggers | Sharpe | annual % | max DD % | control median | control p95 | Sharpe at 9 bp/side | gross Sharpe |", "|---|---|---|---|---|---|---|---|---|"]
    for p, h in r["held"].items():
        L.append(f"| {p} | {h['triggers']} | {h['sharpe']:+.2f} | {h['annual_pct']:+.2f} | {h['max_dd_pct']:.2f} | {h['control_median']:+.2f} | "
                 f"{h['control_p95']:+.2f} | {h['stress_9bp']['sharpe']:+.2f} | {h['gross']['sharpe']:+.2f} |")
    L += ["", "## Checks", ""] + [f"- {k}: {'yes' if v else 'NO'}" for k, v in r["checks"].items()]
    L += ["", f"**Verdict: {'PASS' if r['pass'] else 'FAIL'}**", "", "## All six variants on held periods (information only, not the verdict)", "",
          "| k | H | period | Sharpe | gross Sharpe | annual % |", "|---|---|---|---|---|---|"]
    for g in r["info_all_variants_held"]:
        L.append(f"| {g['k']:.0f} | {g['hold']} | {g['period']} | {g['sharpe']:+.2f} | {g['gross']['sharpe']:+.2f} | {g['annual_pct']:+.2f} |")
    path.write_text("\n".join(L) + "\n", encoding="utf-8")


if __name__ == "__main__":
    res = run()
    Path("reports").mkdir(exist_ok=True)
    Path("reports/lead_lag_243.json").write_text(json.dumps(res, indent=1, default=str), encoding="utf-8")
    write_md(res, Path("reports/lead_lag_243.md"))
    print(json.dumps({"chosen": res["chosen"], "held": res["held"], "checks": res["checks"], "pass": res["pass"]}, indent=1, default=str))
