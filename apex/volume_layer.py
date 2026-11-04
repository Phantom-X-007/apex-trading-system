"""Volume-confirmed layering: enter only at the moment everything confirms, layer while it keeps confirming,
close everything as soon as it changes. The owner's idea, 2026-11-01 (follow-up to apex.pyramid).

PRE-REGISTERED 2026-11-01, written before any of it was run. Trial cluster 23; every variant counts.
Same data, costs (7 bp per fill), funding, sizing (equal-risk layers, RISK / A) and direction D (daily
ts_trend sign) as apex.pyramid.

"Volume coming in" at hour t: hourly quote volume >= m x its trailing 30-day median hour (causal), m in {2, 3}.
"Right place" (long; shorts mirrored): D = +1, the close breaks the prior 24 hourly highs, and the hour
  closes up (close > open).
Entry: the first hour where right place AND volume coming in -> buy at the next open.
Layer: each later hour that again shows right place AND volume coming in, while the newest layer is in
  profit -> add one layer at the next open (max 4).
Exit ("as soon as it changes"):
  fast  close everything at the next open after the first hourly close where the newest layer is under
        water, OR the hour closes against the trade on volume >= its 30-day median.
  slow  close everything when an hourly close falls back through the 24 h EMA, or D flips.
Both also exit on a D flip. Control: same entries, no layers (max 1), fast and slow exits.
Grid: m {2, 3} x exit {fast, slow} with layers, + m {2, 3} x exit {fast, slow} controls = 8 trials.
"""
from __future__ import annotations

import itertools
import math
from typing import List

import numpy as np
import pandas as pd

from .pyramid import COST, RISK, features, load_ohlc, stats


def signals(O, H, L, P, V, m: float):
    feat = features(O, H, L, P)
    vmed = V.rolling(24 * 30, min_periods=24 * 10).median().shift(1)
    surge = V >= m * vmed
    ema = P.ewm(span=24, adjust=False).mean()
    brk_l, brk_s = feat["break"]
    go_l = (feat["D"] > 0) & brk_l & (P > O) & surge
    go_s = (feat["D"] < 0) & brk_s & (P < O) & surge
    against_l = (P < O) & (V >= vmed)              # an hour closing down on normal-or-better volume
    against_s = (P > O) & (V >= vmed)
    return feat, go_l, go_s, against_l, against_s, ema


def simulate_coin(o, c, f, D, A, go_l, go_s, ag_l, ag_s, ema, max_layers: int, exit_rule: str):
    n = len(c)
    pnl = np.zeros(n)
    camps: List[dict] = []
    side, entries, units, camp, pending = 0, [], [], None, None

    def book(x):
        pnl[t] += x
        camp["pnl"] += x

    for t in range(1, n):
        if np.isnan(c[t]) or np.isnan(o[t]) or np.isnan(c[t - 1]):
            pending = None
            continue
        ref = c[t - 1]
        if pending == "close" and side:
            q = sum(units)
            book(side * q * (o[t] - ref) - q * o[t] * COST)
            camps.append(camp); side, entries, units, camp = 0, [], [], None
        elif pending in ("long", "short", "add") and A[t - 1] > 0:
            if side == 0:
                side = 1 if pending == "long" else -1
                camp = {"t0": t, "layers": 0, "pnl": 0.0, "r1": RISK}
            q = sum(units)
            book(side * q * (o[t] - ref))
            u = RISK / A[t - 1]
            entries.append(o[t]); units.append(u)
            book(-u * o[t] * COST)
            camp["layers"] += 1
            ref = o[t]
        pending = None
        if side:
            q = sum(units)
            book(side * q * (c[t] - ref) - side * q * ref * f[t])
            if D[t] != side:
                pending = "close"
            elif exit_rule == "fast" and (side * (c[t] - entries[-1]) < 0 or (ag_l[t] if side > 0 else ag_s[t])):
                pending = "close"
            elif exit_rule == "slow" and side * (c[t] - ema[t]) < 0:
                pending = "close"
            elif len(entries) < max_layers and side * (c[t] - entries[-1]) > 0 and (go_l[t] if side > 0 else go_s[t]):
                pending = "add"
        else:
            if go_l[t]:
                pending = "long"
            elif go_s[t]:
                pending = "short"
    if camp is not None:
        camps.append(camp)
    return pnl, camps


def sweep(archive: str = "data/archive") -> pd.DataFrame:
    O, H, L, P, V, F = load_ohlc(archive)
    rows = []
    for m in (2.0, 3.0):
        feat, gl, gs, al, as_, ema = signals(O, H, L, P, V, m)
        for layers, x in itertools.product((4, 1), ("fast", "slow")):
            hourly, allc = {}, []
            for col in P.columns:
                a = lambda X: X[col].to_numpy(float)
                b = lambda X: X[col].fillna(False).to_numpy(bool)
                pnl, camps = simulate_coin(a(O), a(P), F[col].fillna(0.0).to_numpy(float), a(feat["D"]), a(feat["A"]),
                                           b(gl), b(gs), b(al), b(as_), a(ema), layers, x)
                hourly[col] = pd.Series(pnl, index=P.index)
                allc += camps
            daily = pd.DataFrame(hourly).sum(axis=1).resample("1D").sum()
            daily = daily[daily.ne(0).idxmax():]
            rows.append({"variant": f"vol{m:g}x_L{layers}_{x}", **stats(daily, pd.DataFrame(allc))})
            print(rows[-1], flush=True)
    return pd.DataFrame(rows).set_index("variant")


if __name__ == "__main__":
    print(sweep().to_string())
