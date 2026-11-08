"""Cluster 229: trade each strategy only when conditions suit it. The owner's idea after cluster 227 showed the lab's edges come and go.

Two ways of knowing "conditions are good", both usable live because each decides today from yesterday and before:
  own_form      a strategy trades on day t only if its own paper record over days t-90..t-1 made money. It is always tracked on paper, so the
                record exists while it is switched off. Bets that an edge which is working keeps working for a while.
  market_state  the market's state on day t, from BTC daily closes up to t-1: trend (close above its 200-day EMA, or not) x volatility (30-day
                realised vol above the median of its last 365 days, or not), four states. On the build years each strategy is allowed only in the
                states where it made money there, over at least 60 days. Bets that an edge belongs to a kind of market.
Registered before any gated result (2026-11-08):
  candidates  the best variant of every family chosen on build by the lab (225, 14), Throne in the lab (228, 7) and the Bayesian rebuild
              (230, 1), as chosen; nothing re-selected here
  periods     the gate maps are learned on build (2024-25) only; judged on test (2020-23) and 2026-01..10. Disclosed: 2026 has been seen for the
              lab's five survivors (227), so for those this is not a clean holdout; for Throne's and the rebuild's it is
  control     each gate against 200 random gates switched on with the same daily probability: a good gate must pick better days than chance
  pass        a candidate with a gate: Sharpe >= 0.75 on test and >= 0.5 on 2026, above the random-gate 95th percentile in both, and above the
              same candidate ungated in both
  book        the headline: one equal-weight book of every candidate, each behind its gate (off means cash), against the same book ungated,
              under the same pass rule
One trial cluster (22 candidates x 2 gates and the two books).

python -m apex.regime_gate
"""
from __future__ import annotations

import json
from collections import namedtuple
from pathlib import Path
from typing import Dict

import numpy as np
import pandas as pd

from . import bayes_v2 as bv
from . import strat_lab as sl
from . import throne_lab as tl

LOOKBACK, MIN_STATE_DAYS = 90, 60
DRAWS = 200
PERIODS = ("build", "test", "y2026")
BTC_SOURCES = ("data/h1_btc_early/BTCUSDT.parquet", "data/lab/build/BTC.parquet", "data/lab/y2026/BTC.parquet")
V = namedtuple("V", "family clock exit filter")


def btc_daily() -> pd.Series:
    parts = [pd.read_parquet(p, columns=["close"])["close"] for p in BTC_SOURCES]
    c = pd.concat(parts).sort_index()
    c = c[~c.index.duplicated(keep="last")]
    return c.resample("1D").last().dropna()


def market_state(close: pd.Series) -> pd.Series:
    """State known at the start of each day, from closes up to the day before: 'up_hi', 'up_lo', 'dn_hi', 'dn_lo', or None while warming up."""
    ema = close.ewm(span=200, adjust=False, min_periods=200).mean()
    vol = close.pct_change().rolling(30).std()
    med = vol.rolling(365, min_periods=180).median()
    st = pd.Series(None, index=close.index, dtype=object)
    ok = ema.notna() & med.notna()
    trend = np.where(close > ema, "up", "dn")
    hi = np.where(vol > med, "hi", "lo")
    st[ok] = pd.Series(trend, index=close.index)[ok] + "_" + pd.Series(hi, index=close.index)[ok]
    return st.shift(1)


def own_form_gate(r: pd.Series) -> pd.Series:
    trail = r.rolling(LOOKBACK, min_periods=LOOKBACK).sum().shift(1)
    return (trail > 0).astype(float)


def state_map(r_build: pd.Series, states: pd.Series) -> Dict[str, bool]:
    s = states.reindex(r_build.index)
    out = {}
    for k in ("up_hi", "up_lo", "dn_hi", "dn_lo"):
        x = r_build[s == k]
        out[k] = bool(len(x) >= MIN_STATE_DAYS and x.mean() > 0)
    return out


def state_gate(r: pd.Series, states: pd.Series, allowed: Dict[str, bool]) -> pd.Series:
    s = states.reindex(r.index)
    return s.map(lambda k: 1.0 if isinstance(k, str) and allowed.get(k) else 0.0).astype(float)


def random_p95(r: pd.Series, on_frac: float, seed: int) -> float:
    rng = np.random.default_rng(seed)
    x = r.to_numpy()
    sh = [sl.sharpe(pd.Series(x * (rng.random(len(x)) < on_frac))) for _ in range(DRAWS)]
    return float(np.percentile(sh, 95))


def candidates() -> Dict[str, tuple]:
    """name -> (kind, args): what to run for that candidate's ungated daily net return on a period."""
    out = {}
    for b in json.loads(Path("reports/strat_lab_225.json").read_text(encoding="utf-8"))["best_per_family"]:
        out[f"lab:{b['family']}"] = ("lab", (b["family"], b["clock"], b["exit"], b["filter"]))
    for b in json.loads(Path("reports/throne_lab_228.json").read_text(encoding="utf-8"))["best_per_family"]:
        out[f"throne:{b['family']}"] = ("throne", (b["family"], b["clock"], b["exit"], b["filter"]))
    bb = json.loads(Path("reports/bayes_v2_230.json").read_text(encoding="utf-8"))["best"]
    out[f"bayes_v2:{bb['mode']}_{bb['length']}_{bb['clock']}"] = ("bayes", (bb["mode"], int(bb["length"]), bb["clock"]))
    return out


ROOTS = {"build": sl.BUILD, "test": sl.TEST, "y2026": Path("data/lab/y2026")}


def daily_of(kind: str, args: tuple, period: str) -> pd.Series:
    if kind == "lab":
        return sl.variant_daily(*args, ROOTS[period])
    if kind == "throne":
        return tl.daily(*args, period)
    return bv.daily(*args, period)


def _one(item):
    name, (kind, args) = item
    return name, {p: daily_of(kind, args, p) for p in PERIODS}


def judge(r: Dict[str, pd.Series], gate: Dict[str, pd.Series], seed: int) -> dict:
    res = {}
    for p in ("test", "y2026"):
        g = gate[p].reindex(r[p].index).fillna(0.0)
        gated = r[p] * g
        on = float(g.mean())
        res[p] = {"ungated": round(sl.sharpe(r[p]), 3), "gated": round(sl.sharpe(gated), 3), "on_frac": round(on, 3),
                  "gated_annual_pct": round(float(gated.mean()) * 365 * 100, 2),
                  "random_p95": round(random_p95(r[p], on, seed), 3) if on > 0 else None}
    t, y = res["test"], res["y2026"]
    res["pass"] = bool(t["random_p95"] is not None and y["random_p95"] is not None
                       and t["gated"] >= 0.75 and y["gated"] >= 0.5 and t["gated"] > t["random_p95"] and y["gated"] > y["random_p95"]
                       and t["gated"] > t["ungated"] and y["gated"] > y["ungated"])
    return res


def run(workers: int = 12) -> dict:
    from concurrent.futures import ProcessPoolExecutor
    states = market_state(btc_daily())
    with ProcessPoolExecutor(workers) as pool:
        series = dict(pool.map(_one, list(candidates().items())))
    out = {"states_days": {p: states.reindex(series[next(iter(series))][p].index).value_counts(dropna=False).to_dict() for p in PERIODS},
           "candidates": {}, "book": {}}
    gates_all = {"own_form": {}, "market_state": {}}
    for k, (name, r) in enumerate(series.items()):
        allowed = state_map(r["build"], states)
        g1 = {p: own_form_gate(r[p]) for p in PERIODS}
        g2 = {p: state_gate(r[p], states, allowed) for p in PERIODS}
        gates_all["own_form"][name], gates_all["market_state"][name] = g1, g2
        out["candidates"][name] = {"allowed_states": allowed, "own_form": judge(r, g1, 229_000 + 2 * k), "market_state": judge(r, g2, 229_001 + 2 * k)}
    for gname, gates in gates_all.items():
        book = {}
        for p in PERIODS:
            idx = sorted(set().union(*[series[n][p].index for n in series]))
            ung = pd.concat([series[n][p].reindex(idx, fill_value=0.0) for n in series], axis=1).mean(axis=1)
            gat = pd.concat([(series[n][p] * gates[n][p].reindex(series[n][p].index).fillna(0.0)).reindex(idx, fill_value=0.0) for n in series], axis=1).mean(axis=1)
            book[p] = (ung, gat)
        res = {}
        for p in ("test", "y2026"):
            ung, gat = book[p]
            # the book's random control: every candidate behind its own random gate at its real gate's on-rate
            rng = np.random.default_rng(229_900 + len(gname))
            ctrl = []
            for _ in range(DRAWS):
                parts = []
                for n in series:
                    on = float(gates[n][p].mean())
                    parts.append((series[n][p] * (rng.random(len(series[n][p])) < on)).reindex(ung.index, fill_value=0.0))
                ctrl.append(sl.sharpe(pd.concat(parts, axis=1).mean(axis=1)))
            res[p] = {"ungated": round(sl.sharpe(ung), 3), "gated": round(sl.sharpe(gat), 3), "random_p95": round(float(np.percentile(ctrl, 95)), 3),
                      "ungated_annual_pct": round(float(ung.mean()) * 365 * 100, 2), "gated_annual_pct": round(float(gat.mean()) * 365 * 100, 2)}
        t, y = res["test"], res["y2026"]
        res["pass"] = bool(t["gated"] >= 0.75 and y["gated"] >= 0.5 and t["gated"] > t["random_p95"] and y["gated"] > y["random_p95"]
                           and t["gated"] > t["ungated"] and y["gated"] > y["ungated"])
        out["book"][gname] = res
    return out


if __name__ == "__main__":
    r = run()
    Path("reports/regime_gate_229.json").write_text(json.dumps(r, indent=1, default=str), encoding="utf-8")
    print("state days", r["states_days"])
    for n, c in r["candidates"].items():
        for g in ("own_form", "market_state"):
            t, y = c[g]["test"], c[g]["y2026"]
            print(f"{n:34s} {g:12s} test {t['ungated']:+.2f}->{t['gated']:+.2f} (p95 {t['random_p95']}) on {t['on_frac']:.2f} | "
                  f"2026 {y['ungated']:+.2f}->{y['gated']:+.2f} (p95 {y['random_p95']}) on {y['on_frac']:.2f} {'PASS' if c[g]['pass'] else ''}")
    for g, b in r["book"].items():
        print("BOOK", g, b)
