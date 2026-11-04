"""Pyramiding test: precise (short-horizon) entries in a medium-horizon direction, layering into winners,
closing every layer when the newest layer stops being in profit. The owner's idea, 2026-11-01.

PRE-REGISTERED 2026-11-01, written before any of it was run. One trial cluster (the 22nd); every
variant below counts in the DSR.

Data: Binance USD-M perps, the 30 coins in apex.edges.COINS, hourly OHLC 2022-01 .. 2026-09.
Unit of distance A = one daily sigma in price = hourly vol (30 d, causal) x sqrt(24) x close.

Direction (medium horizon): D = sign of the ts_trend score (vol-normalised 20/60/120-day returns),
  updated daily at 00 UTC. Only long when D = +1, only short when D = -1. D flips -> close everything.
Entry trigger (the "scalp entry", decided at an hourly close, filled at the next hour's open):
  break  close beyond the prior 24 hourly highs (long) / lows (short)
  pull   within the last 12 hours price dipped >= 0.5 A below its 24 h EMA, and this close is back above it
         (mirror for shorts)
Layering: while in a campaign, add one equal-risk layer each time the close is >= k*A beyond the newest
  layer's entry, k in {1, 2}; at most 4 layers.
Exit rule (the owner's "close all as soon as the last layer loses profit"):
  literal  at any hourly close where the newest layer is under water (also layer 1), close everything at
           the next open (checked on closes: every hourly bar trades below its own open, so a tick-level
           version would stop every layer in its first hour; amended before any run)
  buffer   layer 1 stop = entry - 1.0 A; once layer 2+ exists, stop = newest layer's entry - 0.5 A
  Stops are checked against each hour's high/low; a gap through the stop fills at that hour's open.
Controls (same entries and exits, no layering, L = 1): the layering effect is variant minus control.
Benchmark: the plain ts_trend sleeve (apex.edges) over the same span.

Sizing: each layer risks 1 daily sigma of RISK per coin (units = RISK / A). Costs 5 bp taker + 2 bp slip
  on every fill (in, add, out); funding paid/received hourly on held notional. Returns are additive in
  capital units; Sharpe is scale-free and is what is judged. Gate: book Sharpe and DSR vs ts_trend.
"""
from __future__ import annotations

import itertools
import math
from typing import Dict, List

import numpy as np
import pandas as pd

from .edges import COINS, SLIP_BP, TAKER_BP, hourly_vol

COST = (TAKER_BP + SLIP_BP) * 1e-4
RISK = 0.01
MAX_LAYERS = 4


def load_ohlc(archive: str = "data/archive"):
    from .edges import load_perp_panel
    P, V, F = load_perp_panel(archive)
    O, H, L = {}, {}, {}
    for c in P.columns:
        d = pd.read_parquet(f"{archive}/perp_{c}_1h.parquet")
        O[c], H[c], L[c] = d["open"], d["high"], d["low"]
    O, H, L = (pd.concat(x, axis=1).reindex(P.index)[P.columns] for x in (O, H, L))
    return O, H, L, P, V, F


def features(O, H, L, P):
    hv = hourly_vol(P)
    A = hv * math.sqrt(24) * P
    dvol = hv * math.sqrt(24)
    parts = [(np.log(P) - np.log(P.shift(24 * n))) / (dvol * math.sqrt(n)) for n in (20, 60, 120)]
    z = sum(p.clip(-3, 3) for p in parts) / 3
    mid = np.broadcast_to((P.index.hour == 0)[:, None], P.shape)
    D = np.sign(z).where(mid).ffill().fillna(0.0)
    ema = P.ewm(span=24, adjust=False).mean()
    brk_l = P > H.rolling(24).max().shift(1)
    brk_s = P < L.rolling(24).min().shift(1)
    dip = ((L - (ema - 0.5 * A)).rolling(12).min() <= 0)
    rip = (((ema + 0.5 * A) - H).rolling(12).min() <= 0)
    pull_l = dip & (P > ema) & (P.shift(1) <= ema.shift(1))
    pull_s = rip & (P < ema) & (P.shift(1) >= ema.shift(1))
    return {"A": A, "D": D, "break": (brk_l, brk_s), "pull": (pull_l, pull_s)}


def simulate_coin(o, h, l, c, f, D, A, trig_l, trig_s, k: float, max_layers: int, exit_rule: str):
    """Hour t: fills at o[t] (decided at close t-1), then the intrabar stop (buffer rule), then funding and the
    mark to c[t], then decisions at close t. Returns hourly P&L (capital units) and per-campaign records."""
    n = len(c)
    pnl = np.zeros(n)
    camps: List[dict] = []
    side, entries, units, stop, camp, pending = 0, [], [], np.nan, None, None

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
            if exit_rule == "buffer":
                stop = o[t] - side * A[t - 1] * (1.0 if len(entries) == 1 else 0.5)
            elif exit_rule in ("turtle", "trail"):
                stop = o[t] - side * 2.0 * A[t - 1]
        pending = None
        if side:
            q = sum(units)
            if exit_rule != "literal":
                gap = (side > 0 and o[t] <= stop) or (side < 0 and o[t] >= stop)
                hit = (side > 0 and l[t] <= stop) or (side < 0 and h[t] >= stop)
                if hit:
                    fill = o[t] if (gap and ref == c[t - 1]) else stop
                    book(side * q * (fill - ref) - q * fill * COST)
                    camps.append(camp); side, entries, units, camp = 0, [], [], None
                    continue
            book(side * q * (c[t] - ref) - side * q * ref * f[t])     # long pays positive funding
            if exit_rule == "trail" and A[t] > 0:
                ns = c[t] - side * 2.0 * A[t]
                stop = max(stop, ns) if side > 0 else min(stop, ns)
            if D[t] != side:
                pending = "close"
            elif exit_rule == "literal" and side * (c[t] - entries[-1]) < 0:
                pending = "close"
            elif len(entries) < max_layers and side * (c[t] - entries[-1]) >= k * A[t]:
                pending = "add"
        else:
            if D[t] > 0 and trig_l[t]:
                pending = "long"
            elif D[t] < 0 and trig_s[t]:
                pending = "short"
    if camp is not None:
        camps.append(camp)
    return pnl, camps


def run_variant(feat, O, H, L, P, F, entry: str, k: float, max_layers: int, exit_rule: str):
    tl, ts = feat[entry]
    hourly, allc = {}, []
    for col in P.columns:
        args = [x[col].to_numpy(float) for x in (O, H, L, P)]
        f = F[col].fillna(0.0).to_numpy(float)
        pnl, camps = simulate_coin(*args, f, feat["D"][col].to_numpy(float), feat["A"][col].to_numpy(float),
                                   tl[col].fillna(False).to_numpy(bool), ts[col].fillna(False).to_numpy(bool),
                                   k, max_layers, exit_rule)
        hourly[col] = pd.Series(pnl, index=P.index)
        for cp in camps:
            cp["coin"] = col
        allc += camps
    book = pd.DataFrame(hourly).sum(axis=1)
    daily = book.resample("1D").sum()
    daily = daily[daily.ne(0).idxmax():]
    return daily, pd.DataFrame(allc)


def stats(daily: pd.Series, camps: pd.DataFrame) -> Dict:
    from .backtest.metrics import probabilistic_sharpe
    sr = float(daily.mean() / daily.std() * math.sqrt(365)) if daily.std() > 0 else 0.0
    eq = (daily / daily.std() * (0.10 / math.sqrt(365))).cumsum()      # scaled to 10 % vol, additive
    dd = float((eq - eq.cummax()).min())
    h1, h2 = daily[:"2024-06-30"], daily["2024-07-01":]
    half = lambda d: round(float(d.mean() / d.std() * math.sqrt(365)), 2) if len(d) > 30 and d.std() > 0 else None
    out = {"sharpe": round(sr, 3), "sharpe_22_24H1": half(h1), "sharpe_24H2_26": half(h2),
           "maxdd_at_10vol": round(dd, 3), "psr": round(float(probabilistic_sharpe(daily)), 3)}
    if len(camps):
        days = (daily.index[-1] - daily.index[0]).days or 1
        r = camps["pnl"] / camps["r1"]
        out.update({"campaigns": int(len(camps)), "fills_per_day": round(float(camps["layers"].sum() * 2 / days), 1),
                    "avg_layers": round(float(camps["layers"].mean()), 2), "win_rate": round(float((r > 0).mean()), 3),
                    "avg_R": round(float(r.mean()), 3), "best_R": round(float(r.max()), 1)})
    return out


def sweep(archive: str = "data/archive") -> pd.DataFrame:
    O, H, L, P, V, F = load_ohlc(archive)
    feat = features(O, H, L, P)
    rows, dailies = [], {}
    grid = [(e, k, MAX_LAYERS, x) for e, k, x in itertools.product(("break", "pull"), (1.0, 2.0), ("literal", "buffer"))]
    grid += [(e, 0.0, 1, "buffer") for e in ("break", "pull")]          # controls: no layering
    for e, k, m, x in grid:
        name = f"{e}_k{k:g}_L{m}_{x}"
        d, cp = run_variant(feat, O, H, L, P, F, e, k, m, x)
        dailies[name] = d
        rows.append({"variant": name, **stats(d, cp)})
        print(rows[-1], flush=True)
    from .edges import run_edge
    base = run_edge("ts_trend", P, V, F, hourly_vol(P))["daily"]
    rows.append({"variant": "BENCH_ts_trend_plain", **stats(base, pd.DataFrame())})
    dailies["BENCH_ts_trend_plain"] = base
    return pd.DataFrame(rows).set_index("variant"), pd.DataFrame(dailies)


def sweep_wide(archive: str = "data/archive") -> pd.DataFrame:
    """Cluster 29, PRE-REGISTERED 2026-11-02 before running: same entries/layering as cluster 22, but the
    whole stack shares a wide stop. turtle: stop = newest layer's entry -/+ 2 A (moved only on adds).
    trail: same, and also trailed at every close to close -/+ 2 A (never loosened). D flip still closes all.
    Grid: entry {break, pull} x k {1, 2} x exit {turtle, trail}, 4 layers = 8 trials; controls L = 1.
    Pass = book Sharpe above the plain ts_trend benchmark (0.60) with both halves positive."""
    O, H, L, P, V, F = load_ohlc(archive)
    feat = features(O, H, L, P)
    rows = []
    grid = [(e, k, MAX_LAYERS, x) for e, k, x in itertools.product(("break", "pull"), (1.0, 2.0), ("turtle", "trail"))]
    grid += [(e, 0.0, 1, x) for e in ("break", "pull") for x in ("turtle", "trail")]
    for e, k, m, x in grid:
        d, cp = run_variant(feat, O, H, L, P, F, e, k, m, x)
        rows.append({"variant": f"{e}_k{k:g}_L{m}_{x}", **stats(d, cp)})
        print(rows[-1], flush=True)
    return pd.DataFrame(rows).set_index("variant")


if __name__ == "__main__":
    import sys
    if "wide" in sys.argv:
        t = sweep_wide(); print(t.to_string()); t.to_csv("reports/pyramid_wide.csv"); raise SystemExit
    tab, dailies = sweep()
    print(tab.to_string())
