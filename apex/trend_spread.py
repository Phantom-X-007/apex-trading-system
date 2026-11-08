"""Clusters 247 and 248: bayes_band's trend chassis on two market-neutral prices, the alt basket against BTC and each coin's BTC residual.

Proposed in reports/next_clusters_238.md (items 2 and 3, numbered 246/247 there; registered here as 247/248). Both reuse bayes_band's chassis
from apex/bayes_v2.py with NO parameter changes: band_vt on 4h bars, posterior lengths 30/60/120 blended at equal weight (each length a slot),
enter long > 0.6 / short < 0.4, exit at 0.5, 40 % annual vol target from the last 30 days capped at 2x, sticky re-size at 25 % drift, a
decision at a bar's close fills at the next open, open-to-open returns, 4.5 bp a side on every unit of turnover of every leg, Binance perp
funding charged on every leg (data/funding_early, data/funding via bayes_v2.funding).

Registered before any result (2026-11-09):
  247 alt_btc_trend
    index    the log ratio of an equal-weight alt basket to BTC. Basket = every lab coin in the period except BTC (ETH included), each from its
             listing: on the BTC 4h grid, the index's log return at bar t is the mean 4h log close-to-close return of the alts that have bars at
             t-1 and t, minus BTC's; the index is its cumulative sum, exponentiated.
    signal   bayes_v2.posterior / band_position / vol_weight / sticky on that index, unchanged. A synthetic price has no range or volume, so the
             bar given to the posterior has high = low = close = index and volume 1 (the VWMA becomes a simple mean, as bayes_fresh2 fills
             missing volume with 1). The vol target is on the index's own returns.
    book     weight h > 0: long h of the basket (h / n split over the n alts with a bar at the decision close) and short h of BTC; h < 0 the
             reverse. Dollar-neutral. Each leg is booked through bayes_v2.continuous_daily on its own 4h bars, so each leg pays its turnover
             and its funding. Book = mean of the three length slots.
  248 idio_trend
    beta     per coin (lab coins ex BTC), rolling 60-day (360 bars) OLS beta of its 4h close-to-close return on BTC's, full window required.
             The residual return at bar t uses the beta through bar t-1 (past-only); the residual price is the cumulative product of
             (1 + residual return), starting at the first bar with a beta (no bars before that, as a coin before its listing).
    signal   as 247, on the residual price (high = low = close, volume 1), vol target on the residual returns.
    book     coin leg w, BTC hedge -w * beta, where the hedge beta is the beta through the decision bar, refreshed only when w is re-sized (the
             sticky rule decides trades, so the hedge does not trade between re-sizes). Each (coin, length) slot is its own pair of legs, no
             netting of BTC hedges across slots (conservative, as bayes_band books every slot separately). 1/N: mean over coins x lengths.
  periods  judged on data/lab/test (2020-23, 14 coins) and data/lab/y2026 (2026-01..10, warmed on build's Oct-Dec 2025 by strat_lab.load_scored,
           scored from 2026-01-01). data/lab/build (2024-25) is reported and nothing is selected on it (there is nothing to select). Read only,
           not part of the pass: each rule on data/lab/fresh2020 (232's 20 perps, BTC from data/lab/test), the third check 238 proposed.
  control  100 draws: every slot's weight series shifted round in time by a random 30+ days (180+ bars, as bayes_fresh2.roll); for 248 the
           hedge is rebuilt from the shifted weight with the true beta at the shifted bars. Seeds 247_000+k and 248_000+k.
  pass     each cluster separately: Sharpe >= 0.75 on test and >= 0.5 on 2026, above its control's 95th percentile on both, AND correlation of
           daily returns with bayes_band's (bayes_v2 band_vt book on the same period's coins, every slot) below 0.5 on test.
  rule     if a rule fails, no opposite, parameter or basket change is tried. Two trials.

python -m apex.trend_spread
"""
from __future__ import annotations

import json
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Dict, List, Tuple

import numpy as np
import pandas as pd

from . import bayes_v2 as bv
from . import strat_lab as sl

LENGTHS = (30, 60, 120)
PERIODS = {"build": Path("data/lab/build"), "test": Path("data/lab/test"), "y2026": Path("data/lab/y2026"), "fresh": Path("data/lab/fresh2020")}
JUDGED = ("test", "y2026")
BETA_BARS = 360                 # 60 days of 4h bars
MIN_SHIFT = 180                 # 30 days of 4h bars
CONTROL_DRAWS = 100
SEED = {"alt_btc_trend": 247_000, "idio_trend": 248_000}
CLUSTER = {"alt_btc_trend": 247, "idio_trend": 248}
WORKERS = 12
BARS_PER_DAY = 6.0


# ---------- pieces (tested in tests/test_trend_spread.py) ----------

def load_period(period: str) -> Tuple[Dict[str, pd.DataFrame], pd.Timestamp | None]:
    """1h bars by coin as strat_lab.load_scored gives them; fresh2020 has no BTC, so it borrows data/lab/test's."""
    data, start = sl.load_scored(PERIODS[period])
    if "BTC" not in data:
        btc = pd.read_parquet(PERIODS["test"] / "BTC.parquet")
        lo, hi = min(d.index.min() for d in data.values()), max(d.index.max() for d in data.values())
        data["BTC"] = btc[(btc.index >= lo) & (btc.index <= hi)]
    return data, start


def synth_bars(price: pd.Series) -> pd.DataFrame:
    """A synthetic price as bars for the posterior: no range, constant volume."""
    p = price.astype(float)
    return pd.DataFrame({"open": p.shift(1).fillna(p.iloc[0]), "high": p, "low": p, "close": p, "volume": 1.0}, index=p.index)


def chassis_weight(price: pd.Series, length: int) -> pd.Series:
    """bayes_band's wanted weight at each close (band_vt, unchanged) on a synthetic price."""
    d = synth_bars(price)
    post = bv.posterior(d, **bv._params(length))
    w = bv.band_position(post) * bv.vol_weight(d, BARS_PER_DAY)
    return bv.sticky(w)


def alt_index(bars4: Dict[str, pd.DataFrame]) -> Tuple[pd.Series, pd.DataFrame]:
    """(index price on BTC's 4h grid, availability of each alt at each close). Chain-linked equal-weight log returns of alts minus BTC's."""
    btc = bars4["BTC"]["close"]
    grid = btc.index
    lc = pd.DataFrame({c: np.log(d["close"]).reindex(grid) for c, d in bars4.items() if c != "BTC"})
    lr = lc.diff()                                          # NaN unless the alt has bars at t-1 and t
    basket = lr.mean(axis=1, skipna=True).fillna(0.0)
    spread = basket - np.log(btc).diff().fillna(0.0)
    spread.iloc[0] = 0.0
    return np.exp(spread.cumsum()), lc.notna()


def rolling_beta(rc: pd.Series, rb: pd.Series, n: int = BETA_BARS) -> pd.Series:
    """OLS beta of rc on rb over the last n bars, through bar t (inclusive)."""
    cov = rc.rolling(n, min_periods=n).cov(rb)
    var = rb.rolling(n, min_periods=n).var()
    return cov / var


def residual(coin4: pd.DataFrame, btc4: pd.DataFrame) -> Tuple[pd.Series, pd.Series]:
    """(residual price, beta through each bar) on the coin's 4h grid, starting at the first bar whose residual return has a past-only beta."""
    c = coin4["close"]
    b = btc4["close"].reindex(c.index)
    rc, rb = c.pct_change(), b.pct_change()
    beta_now = rolling_beta(rc, rb)
    e = rc - beta_now.shift(1) * rb                        # beta through t-1 for bar t's return
    ok = e.notna()
    if not ok.any():
        return pd.Series(dtype=float), pd.Series(dtype=float)
    first = ok.idxmax()
    e = e[e.index >= first].fillna(0.0)
    return (1 + e).cumprod(), beta_now.reindex(e.index)


def hedge_beta(w: pd.Series, beta_now: pd.Series) -> pd.Series:
    """The beta in force for the hedge: taken at each re-size of w, held until the next."""
    change = w.ne(w.shift(1))
    return beta_now.where(change).ffill().fillna(0.0)


def roll(w: pd.Series, rng: np.random.Generator, min_bars: int = MIN_SHIFT) -> pd.Series:
    if len(w) <= 2 * min_bars:
        return w
    k = int(rng.integers(min_bars, len(w) - min_bars))
    return pd.Series(np.roll(w.to_numpy(), k), index=w.index)


# ---------- the two books ----------

_CACHE: dict = {}


def _prep(rule: str, period: str):
    key = (rule, period)
    if key in _CACHE:
        return _CACHE[key]
    data, start = load_period(period)
    bars4 = {c: bv.resample(d, "4h") for c, d in data.items()}
    rates = {c: bv.funding(c) for c in bars4}
    idx = pd.concat(list(data.values())).index
    first = start if start is not None else idx.min()
    days = pd.date_range(first.floor("D"), idx.max().floor("D"), freq="D")
    if rule == "alt_btc_trend":
        price, avail = alt_index(bars4)
        slots = [chassis_weight(price, n) for n in LENGTHS]
        prep = {"kind": rule, "slots": slots, "avail": avail, "bars4": bars4, "rates": rates, "days": days}
    else:
        slots = []
        for c, d in bars4.items():
            if c == "BTC":
                continue
            price, beta_now = residual(d, bars4["BTC"])
            if len(price) < 2 * MIN_SHIFT + 2:
                continue
            for n in LENGTHS:
                slots.append((c, chassis_weight(price, n), beta_now))
        prep = {"kind": rule, "slots": slots, "bars4": bars4, "rates": rates, "days": days,
                "n_slots": (len([c for c in bars4 if c != "BTC"])) * len(LENGTHS)}
    _CACHE[key] = prep
    return prep


def _alt_slot_daily(h: pd.Series, p: dict) -> pd.Series:
    bars4, rates, avail, days = p["bars4"], p["rates"], p["avail"], p["days"]
    n = avail.sum(axis=1).replace(0, np.nan)
    tot = bv.continuous_daily(bars4["BTC"], -h.reindex(bars4["BTC"].index).fillna(0.0), rates["BTC"]).reindex(days, fill_value=0.0)
    for c in avail.columns:
        wa = (h * avail[c] / n).fillna(0.0)
        d = bars4[c]
        tot = tot + bv.continuous_daily(d, wa.reindex(d.index).fillna(0.0), rates[c]).reindex(days, fill_value=0.0)
    return tot


def _idio_slot_daily(coin: str, w: pd.Series, beta_now: pd.Series, p: dict) -> pd.Series:
    bars4, rates, days = p["bars4"], p["rates"], p["days"]
    d = bars4[coin].reindex(w.index)
    db = bars4["BTC"].reindex(w.index)
    hb = -w * hedge_beta(w, beta_now)
    return (bv.continuous_daily(d, w, rates[coin]).reindex(days, fill_value=0.0)
            + bv.continuous_daily(db, hb, rates["BTC"]).reindex(days, fill_value=0.0))


def book(rule: str, period: str, seed: int | None = None) -> pd.Series:
    p = _prep(rule, period)
    rng = np.random.default_rng(seed) if seed is not None else None
    tot = pd.Series(0.0, index=p["days"])
    if p["kind"] == "alt_btc_trend":
        for h in p["slots"]:
            tot = tot + _alt_slot_daily(roll(h, rng) if rng is not None else h, p)
        return tot / len(p["slots"])
    for coin, w, beta_now in p["slots"]:
        tot = tot + _idio_slot_daily(coin, roll(w, rng) if rng is not None else w, beta_now, p)
    return tot / p["n_slots"]


def band_book(period: str) -> pd.Series:
    """bayes_band itself on the period's coins, every (coin, length) slot, as clusters 231/236."""
    data, start = sl.load_scored(PERIODS[period])         # no borrowed BTC: the book cluster 232 scored on the fresh perps
    idx = pd.concat(list(data.values())).index
    first = start if start is not None else idx.min()
    days = pd.date_range(first.floor("D"), idx.max().floor("D"), freq="D")
    tot = pd.Series(0.0, index=days)
    for c, raw in data.items():
        rate = bv.funding(c)
        for n in LENGTHS:
            d, w = bv.positions(raw, "band_vt", n, "4h")
            tot = tot + bv.continuous_daily(d, w, rate).reindex(days, fill_value=0.0)
    return tot / (len(data) * len(LENGTHS))


def _stats(b: pd.Series) -> dict:
    eq = (1 + b).cumprod()
    yr = b.groupby(b.index.year).sum()
    return {"sharpe": round(sl.sharpe(b), 3), "annual_pct": round(float(b.mean()) * 365 * 100, 2),
            "max_dd_pct": round(float((eq / eq.cummax() - 1).min()) * 100, 2), "days": int(len(b)),
            "by_year_pct": {int(k): round(float(v) * 100, 2) for k, v in yr.items()}}


def _book_job(job):
    rule, period = job
    return rule, period, book(rule, period)


def _control_job(job):
    rule, period, seeds = job
    return rule, period, [sl.sharpe(book(rule, period, s)) for s in seeds]


def _band_job(period):
    return period, band_book(period)


def run(workers: int = WORKERS) -> dict:
    rules = list(CLUSTER)
    jobs = [(r, p) for r in rules for p in PERIODS]
    chunk = 10
    cjobs = [(r, p, [SEED[r] + k for k in range(i, min(i + chunk, CONTROL_DRAWS))])
             for r in rules for p in JUDGED for i in range(0, CONTROL_DRAWS, chunk)]
    with ProcessPoolExecutor(workers) as pool:
        books = {(r, p): b for r, p, b in pool.map(_book_job, jobs)}
        bands = dict(pool.map(_band_job, list(PERIODS)))
        ctrl: Dict[tuple, List[float]] = {}
        for r, p, xs in pool.map(_control_job, cjobs):
            ctrl.setdefault((r, p), []).extend(xs)
    out = {"registered": "apex/trend_spread.py docstring, 2026-11-09, before any result",
           "bayes_band": {p: _stats(b) for p, b in bands.items()}, "clusters": {}}
    for r in rules:
        res = {"cluster": CLUSTER[r], "periods": {}}
        for p in PERIODS:
            b = books[(r, p)]
            band = bands[p].reindex(b.index).fillna(0.0)
            row = {**_stats(b), "corr_bayes_band": round(float(b.corr(band)), 3)}
            if p in JUDGED:
                c = np.array(ctrl[(r, p)])
                row["control_p95"] = round(float(np.percentile(c, 95)), 3)
                row["control_median"] = round(float(np.median(c)), 3)
                row["control_draws"] = int(len(c))
            row["role"] = "judged" if p in JUDGED else ("reported, nothing selected" if p == "build" else "read only (third check)")
            res["periods"][p] = row
        t, y = res["periods"]["test"], res["periods"]["y2026"]
        res["checks"] = {"test_sharpe_ge_0.75": t["sharpe"] >= 0.75, "test_above_p95": t["sharpe"] > t["control_p95"],
                         "y2026_sharpe_ge_0.5": y["sharpe"] >= 0.5, "y2026_above_p95": y["sharpe"] > y["control_p95"],
                         "test_corr_lt_0.5": t["corr_bayes_band"] < 0.5}
        res["pass"] = bool(all(res["checks"].values()))
        out["clusters"][r] = res
    return out


def report_md(r: dict) -> str:
    L = ["# Clusters 247 `alt_btc_trend` and 248 `idio_trend`", "",
         "Registered in `apex/trend_spread.py` before any result (2026-11-09). bayes_band's chassis unchanged (band_vt 4h, lengths 30/60/120",
         "blended, 40 % vol target cap 2x, sticky 25 %, next-open fill, 4.5 bp a side per leg, funding on every leg). Pass: Sharpe >= 0.75 on",
         "2020-23 and >= 0.5 on 2026, above the 95th percentile of 100 circular-shift controls on both, and daily correlation with bayes_band",
         "below 0.5 on 2020-23. Build (2024-25) and the 20 fresh perps are reported only.", ""]
    for name, c in r["clusters"].items():
        L += [f"## {c['cluster']} `{name}`: **{'PASS' if c['pass'] else 'FAIL'}**", "",
              "| period | role | Sharpe | control p95 | annual | max DD | corr bayes_band | by year |", "|---|---|---|---|---|---|---|---|"]
        for p, s in c["periods"].items():
            yrs = ", ".join(f"{k} {v:+.1f} %" for k, v in s["by_year_pct"].items())
            L.append(f"| {p} | {s['role']} | {s['sharpe']:.2f} | {s.get('control_p95', '')} | {s['annual_pct']:+.1f} % | {s['max_dd_pct']:.1f} % | "
                     f"{s['corr_bayes_band']:.2f} | {yrs} |")
        L += ["", "Checks: " + ", ".join(f"{k} {'yes' if v else 'no'}" for k, v in c["checks"].items()), ""]
    L += ["## bayes_band on the same coins (reference)", "", "| period | Sharpe | annual | max DD |", "|---|---|---|---|"]
    for p, s in r["bayes_band"].items():
        L.append(f"| {p} | {s['sharpe']:.2f} | {s['annual_pct']:+.1f} % | {s['max_dd_pct']:.1f} % |")
    L += ["", "Design notes: the synthetic prices have no range or volume, so the posterior sees high = low = close and volume 1. Drift",
          "rebalancing inside the basket and between legs is not charged, as bayes_band charges none for its constant weights. BTC hedges are",
          "not netted across slots. If a rule fails, no opposite or other parameter is tried.", ""]
    return "\n".join(L)


if __name__ == "__main__":
    res = run(int(sys.argv[1]) if len(sys.argv) > 1 else WORKERS)
    Path("reports").mkdir(exist_ok=True)
    Path("reports/trend_spread_247_248.json").write_text(json.dumps(res, indent=1, default=str), encoding="utf-8")
    Path("reports/trend_spread_247_248.md").write_text(report_md(res), encoding="utf-8")
    for name, c in res["clusters"].items():
        print(name, "PASS" if c["pass"] else "FAIL", {p: (s["sharpe"], s.get("control_p95"), s["corr_bayes_band"]) for p, s in c["periods"].items()})
    print("bayes_band", {p: s["sharpe"] for p, s in res["bayes_band"].items()})
