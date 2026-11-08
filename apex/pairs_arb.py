"""Cluster 245: crypto pairs statistical arbitrage (cointegrated pairs, spread mean reversion).

Question: do pairs of large crypto perps that were cointegrated on 2024-25 keep mean-reverting spreads that pay after cost and funding on
2020-23 and 2026, years the pair choice never saw?

How this differs from what the estate already holds (not a re-run):
  twin_gap (cluster 70, HL_EDGE)    one asset listed twice (SKHX/SKHY, KR200/EWY, one name on two dexes) on Hyperliquid builder markets, whose
                                    prices must meet by construction. Here: two different coins with no tie between them, only a statistical one.
  lever_gap (cluster 71)            a leveraged ETF against a fixed multiple of its index (SOXL vs 3x SMH). The hedge ratio is known in advance.
                                    Here: the hedge ratio is estimated by rolling OLS and can drift.
  venue_gap, tradfi_gap, tradfi_fund the same instrument on two venues (price or funding gap). Here: different instruments, one venue.
  docs/ESTATE_LEDGER.md holds no cointegration or cross-coin spread test.

REGISTERED 2026-11-09, before any result was computed:
  universe  coins in data/lab/build that also exist in data/lab/test and data/lab/y2026: ADA BCH BNB BTC DOGE ETH LINK LTC TRX XLM XRP (11, 55 pairs)
  bars      Binance perp 1-hour bars resampled to 4 hours (strat_lab.clock); each pair on the bars both coins have
  pick      on build (2024-25) only: every pair's correlation of 4h log closes and its Engle-Granger cointegration p-value
            (statsmodels coint, log a on log b). Keep p < 0.05, take the 10 with the highest correlation (fewer if fewer pass)
  hedge     rolling OLS of log a on log b (with intercept) over the lookback, bars up to and including the decision bar only
  z         the decision bar's OLS residual over the residual standard deviation in the same window (the window's residual mean is 0)
  enter     z crosses up through +E (short a, long b) or down through -E (long a, short b), only while |z| <= 4
  exit      z reaches 0, or 60 bars (10 days) held, or |z| > 4 (stop). A new entry needs a fresh cross
  fill      decided on a bar's close, filled at the next bar's open (bayes_v2.continuous_daily); 4.5 bp per side per leg; funding on both legs
            (bayes_v2.funding, Binance per settlement)
  book      dollar-neutral: equal dollars long and short (the hedge ratio sets the signal, not the leg sizes). Equal risk per pair: each leg is
            0.20 / (annualised vol of the pair's dollar-neutral return over the lookback, known at entry), capped at 1, fixed for the trade.
            Book = mean of the pairs' daily returns
  grid      entry E {1.5, 2} x lookback {30, 60} days (hedge and z share it) = 4 variants, chosen by build Sharpe on the build pairs
  held      data/lab/test (2020-23) and data/lab/y2026 (2026-01..10, strat_lab.load_scored: build's last three months as warm-up, scored from
            2026-01-01), with the pairs fixed from build
  control   100 draws of 10 random distinct pairs from the 55, the same chosen rule, per held period; its 95th percentile
  pass      Sharpe >= 0.75 on test and >= 0.5 on 2026, each above its control's 95th percentile. One trial cluster (4 variants)
  secondary (not for pass) pairs re-picked each calendar quarter on a past-only basis: the same pick rule on the previous 365 days of 4h bars
            (at least 180 days needed; 2026 may look back into build), trading only the current quarter's pairs; dropped pairs are closed
Known gaps, stated before results: Binance funding files end 2026-09-30, so October 2026 carries no funding; XLM has no funding file after 2023,
so its legs in build and 2026 are uncharged; DOGE funding starts 2020-07 (its price history in test starts the same day).

python -m apex.pairs_arb
"""
from __future__ import annotations

import json
import math
from concurrent.futures import ProcessPoolExecutor
from itertools import combinations, product
from pathlib import Path

import numpy as np
import pandas as pd

from . import bayes_v2 as bv
from . import strat_lab as sl

PERIODS = {"build": sl.BUILD, "test": sl.TEST, "y2026": Path("data/lab/y2026")}
BARS_PER_DAY = 6
ENTRIES = (1.5, 2.0)
LOOKBACKS = (30, 60)
STOP_Z, MAX_HOLD = 4.0, 60
N_PAIRS, P_MAX = 10, 0.05
TARGET_VOL, MAX_W = 0.20, 1.0
CONTROL_DRAWS = 100
SEED = 245_000


def universe() -> list[str]:
    names = [set(p.stem for p in Path(r).glob("*.parquet")) for r in PERIODS.values()]
    return sorted(set.intersection(*names))


def bars4h(data: dict) -> dict:
    return {c: sl.clock(d, "4h") for c, d in data.items()}


def pick_pairs(closes: dict, n: int = N_PAIRS, p_max: float = P_MAX, min_bars: int = 0) -> list[dict]:
    """Rank every pair by the correlation of log closes; keep the cointegrated ones (Engle-Granger p < p_max). Uses only the closes given."""
    from statsmodels.tsa.stattools import coint
    rows = []
    for a, b in combinations(sorted(closes), 2):
        j = pd.concat([np.log(closes[a]), np.log(closes[b])], axis=1, join="inner").dropna()
        if len(j) < max(min_bars, 50):
            continue
        corr = float(j.iloc[:, 0].corr(j.iloc[:, 1]))
        p = float(coint(j.iloc[:, 0], j.iloc[:, 1])[1])
        rows.append({"a": a, "b": b, "corr": round(corr, 4), "coint_p": round(p, 4)})
    ok = sorted([r for r in rows if r["coint_p"] < p_max], key=lambda r: -r["corr"])
    return ok[:n]


def zscore(la: pd.Series, lb: pd.Series, lookback_days: int) -> pd.Series:
    """Residual of the rolling OLS of la on lb at each bar, over the window's residual sd. Only bars up to that bar are used."""
    n = lookback_days * BARS_PER_DAY
    ma, mb = la.rolling(n, min_periods=n).mean(), lb.rolling(n, min_periods=n).mean()
    va, vb = la.rolling(n, min_periods=n).var(ddof=0), lb.rolling(n, min_periods=n).var(ddof=0)
    cab = (la * lb).rolling(n, min_periods=n).mean() - ma * mb
    beta = cab / vb
    resid = la - (ma - beta * mb) - beta * lb
    sd = np.sqrt((va - cab ** 2 / vb).clip(lower=0))
    return (resid / sd).where(sd > 1e-12)


def states(z: np.ndarray, entry: float, allowed: np.ndarray | None = None) -> np.ndarray:
    """Spread position decided at each bar's close: +1 long a / short b, -1 the reverse, 0 flat."""
    pos = np.zeros(len(z))
    cur, held = 0, 0
    for i in range(1, len(z)):
        zi, zp = z[i], z[i - 1]
        ok = allowed is None or allowed[i]
        if cur != 0:
            held += 1
            if not ok or not np.isfinite(zi) or abs(zi) > STOP_Z or held >= MAX_HOLD or (cur == 1 and zi >= 0) or (cur == -1 and zi <= 0):
                cur, held = 0, 0
        elif ok and np.isfinite(zi) and np.isfinite(zp) and abs(zi) <= STOP_Z:
            if zp < entry <= zi:
                cur, held = -1, 0
            elif zp > -entry >= zi:
                cur, held = 1, 0
        pos[i] = cur
    return pos


def legs(da: pd.DataFrame, db: pd.DataFrame, entry: float, lookback: int, allowed: pd.Series | None = None):
    """(common 4h bars of a and b, weight series of a, weight series of b). Weights are decided at each close (fills next open)."""
    idx = da.index.intersection(db.index)
    a, b = da.loc[idx], db.loc[idx]
    z = zscore(np.log(a["close"]), np.log(b["close"]), lookback)
    pos = states(z.to_numpy(), entry, None if allowed is None else allowed.reindex(idx).fillna(False).to_numpy())
    n = lookback * BARS_PER_DAY
    spr = np.log(a["close"]).diff() - np.log(b["close"]).diff()
    vol = spr.rolling(n, min_periods=n).std() * math.sqrt(365 * BARS_PER_DAY)
    size = (TARGET_VOL / vol).clip(upper=MAX_W).fillna(0.0).to_numpy()
    w = np.zeros(len(idx))
    for i in range(len(idx)):
        if pos[i] != 0:
            w[i] = w[i - 1] if i and pos[i - 1] == pos[i] else pos[i] * size[i]      # size fixed at entry for the whole trade
    w = pd.Series(w, index=idx)
    return a, b, w, -w, pos


def pair_daily(da, db, ra, rb, entry, lookback, days, allowed=None) -> tuple[pd.Series, int]:
    a, b, wa, wb, pos = legs(da, db, entry, lookback, allowed)
    r = bv.continuous_daily(a, wa, ra).add(bv.continuous_daily(b, wb, rb), fill_value=0.0).reindex(days, fill_value=0.0)
    trades = int(((pos != 0) & (np.r_[0, pos[:-1]] != pos)).sum())
    return r, trades


def load_period(period: str):
    data, start = sl.load_scored(PERIODS[period])
    u = universe()
    d4 = bars4h({c: data[c] for c in u})
    idx = pd.concat(d4.values()).index
    first = start if start is not None else idx.min()
    days = pd.date_range(first.floor("D"), idx.max().floor("D"), freq="D")
    return d4, days


_RATES: dict = {}


def rate(c):
    if c not in _RATES:
        _RATES[c] = bv.funding(c)
    return _RATES[c]


def all_pairs_daily(job):
    """Every universe pair's daily net return on a period for one variant: (period, entry, lookback) -> {(a, b): (series, trades)}."""
    period, entry, lookback = job
    d4, days = load_period(period)
    return {(a, b): pair_daily(d4[a], d4[b], rate(a), rate(b), entry, lookback, days) for a, b in combinations(sorted(d4), 2)}


def stats(b: pd.Series) -> dict:
    eq = (1 + b).cumprod()
    return {"sharpe": round(sl.sharpe(b), 3), "annual_pct": round(float(b.mean()) * 365 * 100, 2),
            "max_dd_pct": round(float((eq / eq.cummax() - 1).min()) * 100, 2)}


def book(table: dict, pairs: list) -> pd.Series:
    return sum(table[p][0] for p in pairs) / len(pairs)


def repick_daily(period: str, entry: float, lookback: int) -> tuple[pd.Series, list]:
    """Secondary: pairs re-picked each quarter from the previous 365 days only; only that quarter's pairs may hold positions."""
    d4, days = load_period(period)
    past = d4
    if period == "y2026":                          # 2026 may look back into build for its pick window
        b4 = bars4h({c: sl.load(sl.BUILD)[c] for c in universe()})
        past = {c: pd.concat([b4[c][b4[c].index < d4[c].index[0]], d4[c]]) for c in d4}
    quarters = pd.date_range(days[0].to_period("Q").start_time, days[-1], freq="QS")
    active: dict = {}
    log = []
    for q0 in quarters:
        q1 = q0 + pd.offsets.QuarterBegin(startingMonth=1)
        win = {c: s["close"][(s.index >= q0 - pd.Timedelta(days=365)) & (s.index < q0)] for c, s in past.items()}
        win = {c: s for c, s in win.items() if len(s) >= 180 * BARS_PER_DAY}
        chosen = pick_pairs(win, min_bars=180 * BARS_PER_DAY) if len(win) >= 2 else []
        log.append({"quarter": str(q0.date()), "pairs": [f"{r['a']}/{r['b']}" for r in chosen]})
        for r in chosen:
            active.setdefault((r["a"], r["b"]), []).append((q0, q1))
    tot = pd.Series(0.0, index=days)
    for (a, b), spans in active.items():
        idx = d4[a].index.union(d4[b].index)
        allowed = pd.Series(False, index=idx)
        for q0, q1 in spans:
            allowed[(idx >= q0) & (idx < q1)] = True
        r, _ = pair_daily(d4[a], d4[b], rate(a), rate(b), entry, lookback, days, allowed)
        tot = tot.add(r, fill_value=0.0)
    return tot / N_PAIRS, log


def run(workers: int = 12) -> dict:
    u = universe()
    b4 = bars4h({c: sl.load(sl.BUILD)[c] for c in u})
    pairs = pick_pairs({c: d["close"] for c, d in b4.items()})
    keys = [(r["a"], r["b"]) for r in pairs]
    out: dict = {"cluster": 245, "universe": u, "pairs_from_build": pairs, "grid": [], "held": {}}
    variants = list(product(ENTRIES, LOOKBACKS))
    with ProcessPoolExecutor(workers) as pool:
        tables = dict(zip([(p, e, l) for p in PERIODS for e, l in variants],
                          pool.map(all_pairs_daily, [(p, e, l) for p in PERIODS for e, l in variants])))
        for e, l in variants:
            t = tables[("build", e, l)]
            out["grid"].append({"entry": e, "lookback": l, "trades": sum(t[k][1] for k in keys), **stats(book(t, keys))})
        best = max(out["grid"], key=lambda g: g["sharpe"])
        out["best"] = best
        e, l = best["entry"], best["lookback"]
        all_keys = list(combinations(u, 2))
        rng = np.random.default_rng(SEED)
        draws = [[all_keys[i] for i in rng.choice(len(all_keys), N_PAIRS, replace=False)] for _ in range(CONTROL_DRAWS)]
        for period in ("test", "y2026"):
            t = tables[(period, e, l)]
            ctrl = [sl.sharpe(book(t, dr)) for dr in draws]
            small = [sl.sharpe(book(t, dr[:len(keys)])) for dr in draws]      # size-matched to the picked pairs, reading only
            per_pair = {f"{a}/{b}": {"trades": t[(a, b)][1], **stats(t[(a, b)][0])} for a, b in keys}
            out["held"][period] = {"trades": sum(t[k][1] for k in keys), **stats(book(t, keys)),
                                   "control_mean": round(float(np.mean(ctrl)), 3), "control_p95": round(float(np.percentile(ctrl, 95)), 3),
                                   "control_sizematched_p95": round(float(np.percentile(small, 95)), 3),
                                   "per_pair": per_pair,
                                   "all_variants": {f"E{ee}_L{ll}": stats(book(tables[(period, ee, ll)], keys)) for ee, ll in variants}}
        out["secondary_repick"] = {}
        for period, (s, log) in zip(("test", "y2026"), pool.map(_repick, [("test", e, l), ("y2026", e, l)])):
            out["secondary_repick"][period] = {**stats(s), "quarters": log}
    h = out["held"]
    out["pass"] = bool(h["test"]["sharpe"] >= 0.75 and h["test"]["sharpe"] > h["test"]["control_p95"]
                       and h["y2026"]["sharpe"] >= 0.5 and h["y2026"]["sharpe"] > h["y2026"]["control_p95"])
    return out


def _repick(job):
    return repick_daily(*job)


def write_md(r: dict, path: Path) -> None:
    L = ["# Cluster 245: crypto pairs statistical arbitrage", "",
         f"Verdict: **{'PASS' if r['pass'] else 'FAIL'}**. One trial cluster, 4 variants. Registration: apex/pairs_arb.py docstring.", "",
         f"Universe ({len(r['universe'])}): {', '.join(r['universe'])}", "", "## Pairs picked on build 2024-25", "",
         "| pair | corr | EG p |", "|---|---|---|"]
    L += [f"| {p['a']}/{p['b']} | {p['corr']} | {p['coint_p']} |" for p in r["pairs_from_build"]]
    L += ["", "## Build grid", "", "| entry z | lookback d | trades | Sharpe | annual % | max DD % |", "|---|---|---|---|---|---|"]
    L += [f"| {g['entry']} | {g['lookback']} | {g['trades']} | {g['sharpe']} | {g['annual_pct']} | {g['max_dd_pct']} |" for g in r["grid"]]
    L += ["", f"Chosen: entry {r['best']['entry']}, lookback {r['best']['lookback']}.", "", "## Held periods (pairs fixed from build)", "",
          "| period | trades | Sharpe | annual % | max DD % | control mean | control p95 | bar |", "|---|---|---|---|---|---|---|---|"]
    for p, bar in (("test", 0.75), ("y2026", 0.5)):
        h = r["held"][p]
        L.append(f"| {p} | {h['trades']} | {h['sharpe']} | {h['annual_pct']} | {h['max_dd_pct']} | {h['control_mean']} | {h['control_p95']} | {bar} |")
    L += ["", f"Only {len(r['pairs_from_build'])} of 55 pairs were cointegrated at p < 0.05 on build, so the book holds that many. The registered "
          "control draws 10 pairs; a control drawing the same number as picked (reading only) has p95 "
          + ", ".join(f"{p} {r['held'][p]['control_sizematched_p95']}" for p in ("test", "y2026")) + "."]
    L += ["", "All four variants on the held periods (reading only): "]
    for p in ("test", "y2026"):
        L.append(f"- {p}: " + ", ".join(f"{k} {v['sharpe']}" for k, v in r["held"][p]["all_variants"].items()))
    L += ["", "## Per pair, held", "", "| pair | test trades | test Sharpe | test ann % | 2026 trades | 2026 Sharpe | 2026 ann % |", "|---|---|---|---|---|---|---|"]
    for k in r["held"]["test"]["per_pair"]:
        t, y = r["held"]["test"]["per_pair"][k], r["held"]["y2026"]["per_pair"][k]
        L.append(f"| {k} | {t['trades']} | {t['sharpe']} | {t['annual_pct']} | {y['trades']} | {y['sharpe']} | {y['annual_pct']} |")
    L += ["", "## Secondary (not for pass): quarterly past-only re-pick", ""]
    for p, s in r["secondary_repick"].items():
        n = sum(len(q["pairs"]) for q in s["quarters"])
        L.append(f"- {p}: Sharpe {s['sharpe']}, annual {s['annual_pct']} %, max DD {s['max_dd_pct']} % ({len(s['quarters'])} quarters, {n} pair-quarters)")
    L += ["", "## Known gaps", "", "- Binance funding files end 2026-09-30; October 2026 carries no funding.",
          "- XLM has no funding file after 2023; its legs in build and 2026 are uncharged.",
          "- Legs are dollar-neutral as registered, so the traded spread is log a - log b while the signal uses the OLS hedge ratio."]
    path.write_text("\n".join(L) + "\n", encoding="utf-8")


if __name__ == "__main__":
    res = run()
    Path("reports").mkdir(exist_ok=True)
    Path("reports/pairs_arb_245.json").write_text(json.dumps(res, indent=1, default=str), encoding="utf-8")
    write_md(res, Path("reports/pairs_arb_245.md"))
    print(json.dumps({k: res[k] for k in ("pairs_from_build", "grid", "best")}, default=str))
    for p, h in res["held"].items():
        print(p, {k: v for k, v in h.items() if k not in ("per_pair", "all_variants")})
    print("repick", {p: {k: v for k, v in s.items() if k != "quarters"} for p, s in res["secondary_repick"].items()})
    print("PASS" if res["pass"] else "FAIL")
