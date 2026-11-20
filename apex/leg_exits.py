"""Cluster 277: should a leg be closed when it has run into profit? (docs/HL_EDGE.md section 105, registered 2026-11-19 before running)

python -m apex.leg_exits             development, 2022-06-01 to 2024-12-31; writes reports/leg_exits.json
python -m apex.leg_exits holdout     the locked 2025-01-01 to 2026-09-30, once, after development passes

The owner, 2026-11-19: positions run into good profit and are not closed. Measured the same day on the paper books (hourly marks from the
tape, descriptive only): of stack_max's 63 open legs, 53 had been 3 % or more in profit at some hour and 49 % of those were back at or
under zero, a median 10.9 points given back. No stack has a take-profit; each holds its targets until the signal changes. Whether one would
have helped is a question about the rule, not about two weeks of marks, so it is tested here on the long record.

Books: the three daily sleeves of apex.broad on the Binance perp universe (xs_carry, weekly; xs_mom, weekly; ts_trend, daily), the
closest long-record stand-ins for the stack's carry and trend sleeves, at broad's own costs (5 bp taker plus rank slippage), funding and
1 % risk units. A leg is one coin held on one side; its episode starts when the sleeve first holds it on that side, at that day's close.
Gain is side x (close / entry - 1), in units of the coin's 30-day daily volatility (sigma) at entry. Decided on a close, traded the next
day as the sleeves are. A closed leg stays flat until the sleeve's next rebalance that still holds it (carry, momentum: the next Monday;
trend: its sign changes), and its weight is not given to others.

Rules, fixed now (three trials):
- `tp4`: close at a gain of 4 sigma.
- `trail2`: once the gain has reached 2 sigma, close when it falls 2 sigma below its peak.
- `trail3`: once 3 sigma, close 1.5 sigma below the peak.
Control: the same number of exits in each sleeve at random days inside held episodes (20 draws), to separate "exit on profit" from "hold
less". Bar on development, per sleeve and on the three together (equal risk): the daily difference overlay minus base has a mean above zero
with t of 2 or more, the overlay beats the random-exit control mean by two of the controls' sd in Sharpe, and at double cost the
difference is still above zero. A rule that passes development is read on the holdout once. Nothing changes in any stack on this: a pass
is a registration for the stack's own exits and the owner's decision.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Dict, Optional, Tuple

import numpy as np
import pandas as pd

from . import broad as B

REPORT = Path("reports/leg_exits.json")
DEV, HOLD = ("2022-06-01", "2024-12-31"), ("2025-01-01", "2026-09-30")
RULES = {"tp4": (None, 4.0, None), "trail2": (2.0, None, 2.0), "trail3": (3.0, None, 1.5)}    # (arm, take, trail) in sigma
# Cluster 279 (section 106, registered 2026-11-19 before running), the owner: "check if a smart dynamic take-profit or a fixed one would have
# made the system more profitable; test everything to find the best". Five more exits, (arm, take, trail, half_at, keep) in sigma:
# arm -1 = trailing from entry; keep = out when the gain falls to that share of its peak; half_at = half the leg off there, the rest trails.
SUITE = {"tp2": (None, 2.0, None, None, None), "tp3": (None, 3.0, None, None, None), "chand3": (-1.0, None, 3.0, None, None),
         "half2": (2.0, None, 2.0, 2.0, None), "keep50": (2.0, None, None, None, 0.5)}
SUITE_T = 2.7                                   # eight exit rules across clusters 277 and 279: a stricter t than 2 for the joint search
SUITE_REPORT = Path("reports/exit_suite.json")
SEEDS = 20


try:
    from numba import njit
except ImportError:                                       # pragma: no cover - numba is on the PC and the server
    def njit(*a, **k):
        return (lambda f: f) if not (a and callable(a[0])) else a[0]


@njit(cache=True)
def _walk(Wv, Pv, Sv, mon, weekly, arm, take, trail, half_at, keep, cut, use_cut):
    T, N = Wv.shape
    out = Wv.copy()
    exits = 0
    for j in range(N):
        side, entry, s0, peak, flat, scale = 0.0, np.nan, np.nan, 0.0, False, 1.0
        for t in range(T):
            w = Wv[t, j]
            sg = 0.0 if w == 0 else (1.0 if w > 0 else -1.0)
            if sg == 0.0 or not np.isfinite(Pv[t, j]):
                side, flat, scale = 0.0, False, 1.0
                continue
            if sg != side:                                # a new episode
                side, entry, s0, peak, flat, scale = sg, Pv[t, j], Sv[t, j], 0.0, False, 1.0
            elif flat and weekly and mon[t]:              # the next rebalance that still holds it: back in at today's close
                flat, entry, s0, peak, scale = False, Pv[t, j], Sv[t, j], 0.0, 1.0
            if flat:
                out[t, j] = 0.0
                continue
            if scale != 1.0:
                out[t, j] = w * scale
            if not np.isfinite(s0) or s0 <= 0:
                continue
            g = side * (Pv[t, j] / entry - 1.0) / s0
            if g > peak:
                peak = g
            if use_cut:
                hit = cut[t, j]
            else:
                armed = arm < 0 or (arm > 0 and peak >= arm)
                hit = ((take > 0 and g >= take) or (armed and trail > 0 and g <= peak - trail)
                       or (armed and keep > 0 and g <= keep * peak))
                if not hit and half_at > 0 and scale == 1.0 and g >= half_at:
                    scale = 0.5                           # half off on this close; the rest runs on under the trail
                    out[t, j] = w * scale
            if hit:                                       # decided on this close: flat from the next day (held = W.shift(1))
                out[t, j] = 0.0
                flat = True
                exits += 1
    return out, exits


def overlay(W: pd.DataFrame, P: pd.DataFrame, sigma: pd.DataFrame, rule: Optional[Tuple], weekly: bool,
            rng: Optional[np.random.Generator] = None, n_random: Optional[int] = None) -> Tuple[pd.DataFrame, int]:
    """W with legs closed by the rule (or, with rng, about n_random exits at random held days). Returns (new W, exits)."""
    arm, take, trail, half_at, keep = (tuple(rule) + (None, None))[:5] if rule else (None,) * 5
    Wv = W.to_numpy(float)
    Pv = P.reindex_like(W).to_numpy(float)
    Sv = sigma.reindex_like(W).to_numpy(float)
    mon = np.asarray(W.index.dayofweek == 0)
    cut = np.zeros(Wv.shape, dtype=np.bool_)
    if rng is not None:
        held = np.argwhere(Wv != 0)
        if len(held) and n_random:
            pick = held[rng.choice(len(held), size=min(int(n_random), len(held)), replace=False)]
            cut[pick[:, 0], pick[:, 1]] = True
    out, exits = _walk(Wv, Pv, Sv, mon, bool(weekly), float(arm or 0.0), float(take or 0.0), float(trail or 0.0), float(half_at or 0.0),
                       float(keep or 0.0), cut, rng is not None)
    return pd.DataFrame(out, index=W.index, columns=W.columns), int(exits)


def t_mean(d: pd.Series) -> float:
    d = d.dropna()
    return float(d.mean() / d.std(ddof=1) * np.sqrt(len(d))) if len(d) > 2 and d.std(ddof=1) > 0 else 0.0


def sharpe(r: pd.Series) -> float:
    r = r.dropna()
    return float(r.mean() / r.std(ddof=1) * np.sqrt(365)) if len(r) > 2 and r.std(ddof=1) > 0 else 0.0


def _net(W, P, Q, F, cost_mult: float = 1.0) -> pd.Series:
    """broad.run's arithmetic: held weights earn the day's return, pay funding, and pay taker plus rank slippage on changes."""
    W = W.reindex_like(P).fillna(0.0).where(P.notna(), 0.0)
    R = P.pct_change(fill_method=None).fillna(0.0)
    held = W.shift(1).fillna(0.0)
    _, rank = B.eligible(P, Q, 10_000)
    slip = pd.DataFrame(np.select([rank <= 20, rank <= 50], [2.0, 5.0], 10.0), index=P.index, columns=P.columns)
    cost = (W.diff().abs() * (B.TAKER_BP + slip) * 1e-4 * cost_mult).sum(axis=1)
    return (held * R).sum(axis=1) - (held * F.fillna(0.0)).sum(axis=1) - cost.shift(1).fillna(0.0)


def evaluate(P, Q, F, dates, seed: int = 277, rules=None, t_bar: float = 2.0) -> dict:
    rules = RULES if rules is None else rules
    S = B.sleeves(P, Q, F)
    sigma = np.log(P).diff().rolling(30, min_periods=20).std().shift(1)
    a, b = dates
    rng = np.random.default_rng(seed)
    out = {"dates": list(dates), "sleeves": {}}
    for name, W in S.items():
        W = W.reindex_like(P).fillna(0.0).where(P.notna(), 0.0)
        weekly = name != "ts_trend"
        base = _net(W, P, Q, F)[a:b]
        base2 = _net(W, P, Q, F, 2.0)[a:b]
        res = {"base_sharpe": round(sharpe(base), 2)}
        for rule, spec in rules.items():
            Wo, n = overlay(W, P, sigma, spec, weekly)
            r, r2 = _net(Wo, P, Q, F)[a:b], _net(Wo, P, Q, F, 2.0)[a:b]
            ctrl = []
            for _ in range(SEEDS):
                Wr, _n = overlay(W, P, sigma, None, weekly, rng=rng, n_random=n)
                ctrl.append(sharpe(_net(Wr, P, Q, F)[a:b]))
            d, d2 = (r - base).dropna(), (r2 - base2).dropna()
            cm, cs = float(np.mean(ctrl)), float(np.std(ctrl, ddof=1)) if len(ctrl) > 1 else 0.0
            ok = d.mean() > 0 and t_mean(d) >= t_bar and sharpe(r) >= cm + 2 * cs and d2.mean() > 0
            res[rule] = {"exits": int(n), "sharpe": round(sharpe(r), 2), "diff_bp_day": round(float(d.mean() * 1e4), 3), "t": round(t_mean(d), 2),
                         "double_cost_diff_bp_day": round(float(d2.mean() * 1e4), 3), "random_exit_mean": round(cm, 2), "random_exit_sd": round(cs, 2),
                         "pass": bool(ok)}
        out["sleeves"][name] = res
    return out


def load():
    from .cross_venue import panel
    return panel("binance")


def run(phase: str = "dev", suite: bool = False) -> dict:
    P, Q, F = load()
    rules = SUITE if suite else RULES
    res = evaluate(P, Q, F, DEV if phase == "dev" else HOLD, seed=279 if suite else 277, rules=rules, t_bar=SUITE_T if suite else 2.0)
    res["phase"] = phase
    res["verdict"] = {rule: all(res["sleeves"][s][rule]["pass"] for s in res["sleeves"]) for rule in rules}
    rep = SUITE_REPORT if suite else REPORT
    rep.parent.mkdir(parents=True, exist_ok=True)
    rep.write_text(json.dumps(res, indent=1, default=str), encoding="utf-8")
    for s, r in res["sleeves"].items():
        print(s, json.dumps(r))
    print("verdict", res["verdict"])
    return res


if __name__ == "__main__":
    run("holdout" if "holdout" in sys.argv[1:] else "dev", suite="suite" in sys.argv[1:])
