"""Cluster 244: fading liquidation cascades, and the mirror short-squeeze fade.

Hypothesis. An extreme 1-hour down-move on a volume spike while longs were crowded (positive funding) is forced selling: liquidations
overshoot, and part of the move comes back within a day. The mirror: an extreme up-move on a volume spike while shorts were crowded (negative
funding) is a short squeeze that partly reverts.

How it differs from Throne's mean_reversion (clusters 30, 221, 228, failed: 2020-23 -1.41, 2026 -0.69). That rule is indicator-driven: Bollinger
%B, Keltner, RSI extremes and divergence, low ADX, at about 2 sd from a mean, so it fires on routine stretches in ranging markets and was run
through the lab's ATR brackets and trails. This one is event-driven and extreme-only: it fires only on a single hour beyond 3 or 4 trailing
hourly sd with volume 3 to 5 times normal and a crowding condition from funding, i.e. on the forced-flow events the reversion story is about,
a handful of times a coin a year, with a fixed short hold.

Registered before any result (2026-11-09):
  data      Binance USD-M perp 1-hour bars, strat_lab.load_scored: build data/lab/build (31 coins, 2024-25), test data/lab/test (14 coins,
            2020-23), y2026 data/lab/y2026 (20 coins, 2026-01..2026-10, warmed on build's last three months; only events from 2026-01-01 scored).
            Funding: bayes_v2.funding (Binance archive and data/funding).
  event     bar i of a coin, r_i = close_i / close_{i-1} - 1, sd = std of r over the previous 720 hours (bars i-720..i-1, at least 360),
            med = median volume over the same previous 720 hours.
              fade     r_i < -z * sd and volume_i > m * med and the last funding settlement at or before bar i's close was > 0 (longs crowded)
              squeeze  r_i > +z * sd and volume_i > m * med and that settlement was < 0 (shorts crowded)
            The settlement must be at most 9 hours old; a coin or month with no funding print (e.g. CRV, JUP, STRK, STX, TAO, WLD, kPEPE in build,
            XLM/ZEC after 2023, all coins after 2026-09-30) has no events: the crowding condition is unknown, so the rule cannot fire.
  trade     fade buys, squeeze sells, at bar i+1's open. Stop at 2 x the event bar's range (high - low) from the entry, filled at the stop or the
            bar's open if it gaps through. Otherwise out at the close of the H-th bar held. One position per coin; events during a trade ignored.
  costs     4.5 bp a side plus 10 bp extra slippage on entry (cascades are illiquid): 19 bp a round trip. Funding: the position pays
            side x rate at each settlement after entry and up to exit.
  book      each coin 1/N of capital, a trade's net return booked on its entry day (strat_lab.basket's convention), Sharpe on daily returns
            over every day of the period (zeros included), x sqrt(365).
  grid      z in {3, 4}, m in {3, 5}, H in {6, 24}: 8 variants a side, 16 in all, run on build only.
  select    each side separately: its best build Sharpe. That one variant per side is run once on test and once on y2026.
  control   200 draws per judged variant and period: on each coin, the same number of entries as the real rule made there, at random hours
            (uniform over the hours the rule could have fired: sd and median defined, in the scored window, not overlapping each other), the
            same side, the same exit (H hours or 2 x the range of the bar before entry), the same costs and funding.
  pass      a side passes when, on test and y2026 both: Sharpe >= 0.75 (test), >= 0.5 (y2026), above its control's 95th percentile, and >= 30
            events in that period.
  record    every grid variant's held-out numbers are written to the report for information only; they choose nothing.
One trial cluster (two sides judged). FIRM_TRIALS and the ledger are left for the owner's pass.

python -m apex.cascade_fade      ->  reports/cascade_fade_244.json, reports/cascade_fade_244.md
"""
from __future__ import annotations

import json
import math
from itertools import product
from pathlib import Path
from typing import Dict, List, Tuple

import numpy as np
import pandas as pd

from . import bayes_v2 as bv
from . import strat_lab as sl

CLUSTER = 244
BUILD, TEST, Y2026 = Path("data/lab/build"), Path("data/lab/test"), Path("data/lab/y2026")
LOOKBACK, MIN_LOOK = 720, 360
SIDE_BP, ENTRY_SLIP_BP = 4.5, 10.0
ROUND_TRIP = (2 * SIDE_BP + ENTRY_SLIP_BP) * 1e-4
STOP_MULT = 2.0
MAX_FUND_AGE = pd.Timedelta(hours=9)
ZS, MS, HS = (3.0, 4.0), (3.0, 5.0), (6, 24)
SIDES = {"fade": 1, "squeeze": -1}
CONTROL_DRAWS = 200
BAR = pd.Timedelta(hours=1)
PASS = {"test": 0.75, "y2026": 0.5}
MIN_EVENTS = 30


def features(d: pd.DataFrame, rate: pd.Series) -> pd.DataFrame:
    """Per bar: return, trailing sd and median volume (previous 720 hours only), the last funding print at the bar's close and its age."""
    r = d["close"].pct_change()
    sd = r.rolling(LOOKBACK, min_periods=MIN_LOOK).std().shift(1)
    med = d["volume"].rolling(LOOKBACK, min_periods=MIN_LOOK).median().shift(1)
    out = pd.DataFrame({"r": r, "sd": sd, "med": med, "vol": d["volume"], "rng": d["high"] - d["low"]}, index=d.index)
    close_t = d.index + BAR
    if len(rate):
        rr = rate.sort_index()
        pos = np.searchsorted(rr.index.values, close_t.values, side="right") - 1
        ok = pos >= 0
        fr = np.full(len(d), np.nan)
        age = np.full(len(d), np.inf)
        fr[ok] = rr.values[pos[ok]]
        age[ok] = (close_t.values[ok] - rr.index.values[pos[ok]]) / np.timedelta64(1, "h")
        fresh = age <= MAX_FUND_AGE / pd.Timedelta(hours=1)
        out["fund"] = np.where(fresh, fr, np.nan)
    else:
        out["fund"] = np.nan
    return out


def events(f: pd.DataFrame, side: int, z: float, m: float) -> np.ndarray:
    """Boolean per bar: the registered event for this side (1 fade, -1 squeeze)."""
    spike = f["vol"] > m * f["med"]
    if side == 1:
        hit = (f["r"] < -z * f["sd"]) & (f["fund"] > 0)
    else:
        hit = (f["r"] > z * f["sd"]) & (f["fund"] < 0)
    return (hit & spike & f["sd"].notna() & f["med"].notna()).to_numpy()


def _fund_cum(rate: pd.Series) -> Tuple[np.ndarray, np.ndarray]:
    if not len(rate):
        return np.array([], dtype="datetime64[ns]"), np.array([0.0])
    rr = rate.sort_index()
    return rr.index.values, np.r_[0.0, np.cumsum(rr.values)]


def fund_paid(times: np.ndarray, cum: np.ndarray, t0, t1) -> float:
    """Sum of funding rates with settlement time in (t0, t1]."""
    if not len(times):
        return 0.0
    a = np.searchsorted(times, np.datetime64(t0), side="right")
    b = np.searchsorted(times, np.datetime64(t1), side="right")
    return float(cum[b] - cum[a])


def trade(d: pd.DataFrame, i_entry: int, side: int, rng_ev: float, hold: int, fund: Tuple[np.ndarray, np.ndarray]) -> Tuple[int, float, float]:
    """Enter at bar i_entry's open; stop STOP_MULT x rng_ev away; else out at the close of bar i_entry + hold - 1.
    Returns (exit bar index, gross, net)."""
    o, h, l, c = d["open"].values, d["high"].values, d["low"].values, d["close"].values
    px = o[i_entry]
    stop = px - side * STOP_MULT * rng_ev
    last = min(i_entry + hold - 1, len(d) - 1)
    ex, j_out = c[last], last
    for j in range(i_entry, last + 1):
        if side == 1 and l[j] <= stop:
            ex, j_out = min(o[j], stop), j
            break
        if side == -1 and h[j] >= stop:
            ex, j_out = max(o[j], stop), j
            break
    gross = side * (ex / px - 1)
    paid = fund_paid(fund[0], fund[1], d.index[i_entry], d.index[j_out] + BAR)
    return j_out, gross, gross - ROUND_TRIP - side * paid


def run_rule(d: pd.DataFrame, ev: np.ndarray, side: int, hold: int, fund, start=None) -> pd.DataFrame:
    """Walk the events in time; one position at a time. Only entries at or after start are kept."""
    rngs = (d["high"] - d["low"]).values
    rows, free_from = [], 0
    for i in np.flatnonzero(ev):
        e = i + 1
        if e >= len(d) or e < free_from:
            continue
        if start is not None and d.index[e] < start:
            continue
        j, g, n = trade(d, e, side, rngs[i], hold, fund)
        rows.append((d.index[e], side, g, n))
        free_from = j + 1
    return pd.DataFrame(rows, columns=["time", "side", "gross", "net"])


def book(trades: Dict[str, pd.DataFrame], start, end, n_coins: int) -> pd.Series:
    days = pd.date_range(pd.Timestamp(start).floor("D"), pd.Timestamp(end).floor("D"), freq="D")
    tot = pd.Series(0.0, index=days)
    for t in trades.values():
        if len(t):
            r = t["net"].groupby(t["time"].dt.floor("D")).sum()
            tot = tot.add(r.reindex(days, fill_value=0.0), fill_value=0.0)
    return tot / max(n_coins, 1)


def prepare(root: Path):
    data, start = sl.load_scored(root)
    prep = {}
    for coin, d in data.items():
        rate = bv.funding(coin)
        prep[coin] = (d, features(d, rate), _fund_cum(rate))
    idx = pd.concat([d for d, _, _ in prep.values()]).index
    s = start if start is not None else idx.min()
    return prep, s, idx.max(), start


def variant(prep, side: int, z: float, m: float, hold: int, start, s, e) -> Tuple[dict, Dict[str, pd.DataFrame], pd.Series]:
    trades = {c: run_rule(d, events(f, side, z, m), side, hold, fund, start) for c, (d, f, fund) in prep.items()}
    b = book(trades, s, e, len(prep))
    allt = pd.concat([t for t in trades.values() if len(t)]) if any(len(t) for t in trades.values()) else pd.DataFrame(columns=["net", "gross", "time"])
    n = len(allt)
    net = allt["net"].astype(float) if n else pd.Series(dtype=float)
    stats = {"events": int(n), "sharpe": round(sl.sharpe(b), 3), "annual_pct": round(float(b.mean()) * 365 * 100, 2),
             "max_dd_pct": round(float(((1 + b).cumprod() / (1 + b).cumprod().cummax() - 1).min()) * 100, 2),
             "mean_net_bp": round(float(net.mean()) * 1e4, 1) if n else None,
             "mean_gross_bp": round(float(allt["gross"].astype(float).mean()) * 1e4, 1) if n else None,
             "t_net": round(float(net.mean() / net.std() * math.sqrt(n)), 2) if n > 2 and net.std() > 0 else None,
             "hit_rate": round(float((net > 0).mean()), 3) if n else None,
             "by_year": {str(y): int(k) for y, k in allt["time"].dt.year.value_counts().sort_index().items()} if n else {},
             "coins_with_events": int(sum(1 for t in trades.values() if len(t)))}
    return stats, trades, b


def control(prep, trades: Dict[str, pd.DataFrame], side: int, hold: int, start, s, e, seed: int) -> float:
    """One draw: per coin the same count of entries at random eligible hours, non-overlapping, same side/exit/costs/funding."""
    rng = np.random.default_rng(seed)
    fake = {}
    for c, (d, f, fund) in prep.items():
        k = len(trades.get(c, ()))
        if k == 0:
            fake[c] = pd.DataFrame(columns=["time", "side", "gross", "net"])
            continue
        ok = (f["sd"].notna() & f["med"].notna()).to_numpy()
        cand = np.flatnonzero(ok[:-1]) + 1                                  # entry bars whose previous bar is a valid "event" bar
        cand = cand[cand < len(d)]
        if start is not None:
            cand = cand[d.index[cand] >= start]
        rngs = (d["high"] - d["low"]).values
        rows, taken, tries = [], [], 0
        while len(rows) < k and tries < 50 * k + 100:
            tries += 1
            i = int(rng.choice(cand))
            if any(not (i + hold <= a or b <= i) for a, b in taken):
                continue
            j, g, n = trade(d, i, side, rngs[i - 1], hold, fund)
            taken.append((i, max(j + 1, i + 1)))
            rows.append((d.index[i], side, g, n))
        fake[c] = pd.DataFrame(rows, columns=["time", "side", "gross", "net"])
    return sl.sharpe(book(fake, s, e, len(prep)))


def run() -> dict:
    out: dict = {"cluster": CLUSTER, "costs": "4.5 bp a side + 10 bp entry slippage + funding", "grid": [], "chosen": {}, "held_out": {},
                 "held_out_all_variants_info_only": []}
    periods = {"build": prepare(BUILD), "test": prepare(TEST), "y2026": prepare(Y2026)}
    grid = list(product(SIDES.items(), ZS, MS, HS))
    pb, sb, eb, stb = periods["build"]
    for (name, side), z, m, h in grid:
        st, _, _ = variant(pb, side, z, m, h, stb, sb, eb)
        out["grid"].append({"side": name, "z": z, "m": m, "H": h, **st})
    g = pd.DataFrame(out["grid"])
    out["build_sharpe_sd"] = round(float(g["sharpe"].std()), 3)
    for name, side in SIDES.items():
        best = g[g["side"] == name].sort_values("sharpe", ascending=False).iloc[0]
        z, m, h = float(best["z"]), float(best["m"]), int(best["H"])
        out["chosen"][name] = {"z": z, "m": m, "H": h, "build_sharpe": float(best["sharpe"]), "build_events": int(best["events"])}
        res, passes = {}, []
        for per in ("test", "y2026"):
            p, s, e, start = periods[per]
            st, trades, _ = variant(p, side, z, m, h, start, s, e)
            ctrl = [control(p, trades, side, h, start, s, e, CLUSTER * 100000 + k + (0 if per == "test" else 50000) + (0 if side == 1 else 25000))
                    for k in range(CONTROL_DRAWS)]
            p95 = float(np.percentile(ctrl, 95))
            ok = bool(st["sharpe"] >= PASS[per] and st["sharpe"] > p95 and st["events"] >= MIN_EVENTS)
            res[per] = {**st, "control_p95": round(p95, 3), "control_median": round(float(np.median(ctrl)), 3), "pass": ok}
            passes.append(ok)
        res["pass"] = bool(all(passes))
        out["held_out"][name] = res
    for (name, side), z, m, h in grid:
        for per in ("test", "y2026"):
            p, s, e, start = periods[per]
            st, _, _ = variant(p, side, z, m, h, start, s, e)
            out["held_out_all_variants_info_only"].append({"side": name, "z": z, "m": m, "H": h, "period": per, **st})
    return out


def markdown(out: dict) -> str:
    L = [f"# Cluster {CLUSTER}: fading liquidation cascades (and the short-squeeze mirror)", "",
         "Registered in apex/cascade_fade.py before results. Costs: " + out["costs"] + ". Pass: Sharpe >= 0.75 test (2020-23), >= 0.5 y2026, "
         "above the 95th percentile of 200 random-hour controls, >= 30 events in each.", "", "## Build grid (2024-25, 31 coins)", "",
         "| side | z | m | H | events | Sharpe | net bp/event | t |", "|---|---|---|---|---|---|---|---|"]
    for r in out["grid"]:
        L.append(f"| {r['side']} | {r['z']:.0f} | {r['m']:.0f} | {r['H']} | {r['events']} | {r['sharpe']} | {r['mean_net_bp']} | {r['t_net']} |")
    L += ["", "## Held out, chosen variant per side", "",
          "| side | variant | period | events | Sharpe | control p95 | net bp/event | t | annual % | max DD % | pass |",
          "|---|---|---|---|---|---|---|---|---|---|---|"]
    for name, res in out["held_out"].items():
        c = out["chosen"][name]
        for per in ("test", "y2026"):
            r = res[per]
            L.append(f"| {name} | z{c['z']:.0f} m{c['m']:.0f} H{c['H']} | {per} | {r['events']} | {r['sharpe']} | {r['control_p95']} | "
                     f"{r['mean_net_bp']} | {r['t_net']} | {r['annual_pct']} | {r['max_dd_pct']} | {'PASS' if r['pass'] else 'fail'} |")
    L += ["", "**Verdict:** " + ", ".join(f"{k} {'PASSES' if v['pass'] else 'fails'}" for k, v in out["held_out"].items()) + ".", "",
          "## All variants held out (information only, chooses nothing)", "", "| side | z | m | H | period | events | Sharpe | net bp/event |",
          "|---|---|---|---|---|---|---|---|"]
    for r in out["held_out_all_variants_info_only"]:
        L.append(f"| {r['side']} | {r['z']:.0f} | {r['m']:.0f} | {r['H']} | {r['period']} | {r['events']} | {r['sharpe']} | {r['mean_net_bp']} |")
    return "\n".join(L) + "\n"


def main() -> None:
    out = run()
    Path("reports").mkdir(exist_ok=True)
    Path(f"reports/cascade_fade_{CLUSTER}.json").write_text(json.dumps(out, indent=1, default=str))
    Path(f"reports/cascade_fade_{CLUSTER}.md").write_text(markdown(out), encoding="utf-8")
    print(json.dumps({"chosen": out["chosen"], "held_out": out["held_out"]}, indent=1, default=str))


if __name__ == "__main__":
    main()
