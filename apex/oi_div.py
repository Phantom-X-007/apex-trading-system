"""Cluster 242: open-interest / price divergence across crypto perps, a cross-sectional daily-hold book.

REGISTERED 2026-11-09, written before any metrics file for this cluster was downloaded or any result seen.

Relatives already failed, read first (docs/MASTER_PLAN.md 1d, docs/HL_EDGE.md clusters 47 and section 18): oi_crowd (weekly, net new
contracts over 7 days, -0.72), oi_growth_fade (-0.01 dev), hl_oi_fade (-0.60), ls_contra, top_follow, taker_mom, flush_follow. None of them
crosses the sign of the OI change with the sign of the price change over one day, z-scored per coin, which is what this tests. It is
counted as a new trial cluster with that history in mind: the prior is weak.

Data   Binance USDT-M daily `metrics` archive (data.binance.vision, 5-minute rows: sum_open_interest, its USD value, top-trader and
       all-account long/short ratios, taker ratio), fetched over verified TLS into data/lab/oi/<COIN>.parquet (gitignored). Coins: every
       coin in data/lab/build, test and y2026 that has the file (kPEPE is 1000PEPEUSDT).
Clock  Decisions at the 4-hour closes (00, 04, ..., 20 UTC). At close T the metrics row used is the last one stamped at or before T - 5 min
       (and no older than T - 30 min, else no signal). Price for the signal is that row's USD value over contracts (the mark price), so the
       signal needs no price history from the lab bars and has no warm-up seam between periods.
Signal dOI = log change in contracts over the 24 h to T, dP = log change in that price over the same 24 h. Each is z-scored per coin on the
       trailing 90 days of 4-hour samples (540 samples, all required), current sample included, nothing after T.
Grid   8 variants = signal x form x direction:
         div   (rising OI with falling price: shorts piling in, registered expectation: squeeze, so long the top)
               sum: zOI - zP        and: min(zOI, -zP)
         conf  (rising OI with rising price: new longs, registered expectation: continuation, so long the top)
               sum: zOI + zP        and: min(zOI, zP)
         direction +1 long the top quintile and short the bottom; -1 the reverse.
       The one variant with the best build Sharpe (2024-01..2025-12, data/lab/build) is the cluster's pick; its direction is chosen there only.
Book   At each 4-hour close, coins with a score and a bar (at least 5 of them, else that tranche is flat) are ranked; long the top
       k = max(1, round(n/5)), short the bottom k, +0.5/k and -0.5/k, times direction. Each tranche is held 1 day: the book is the mean of
       the last 6 tranches, so one sixth of capital turns at every close. Fill at the next open (the hourly bar that opens at T).
       Cost 4.5 bp a side on every change in weight; Binance funding charged from apex.bayes_v2.funding (coins with no file pay none, listed).
Judge  test 2020-23 (data/lab/test; only where metrics and 90 days of history exist, the span actually scored is reported) and 2026
       (data/lab/y2026, 2026-01..2026-10). Run once each, unchanged.
Control 200 random cross-sectional rankings per period on the same coins, dates and quintile rule, with the same turnover: each coin's random
       score is redrawn at a close with probability p, else kept, p set so the control's turnover matches the pick's on that period.
Pass   Sharpe (daily, 365) >= 0.75 on test and >= 0.5 on 2026, and above the control's 95th percentile on both.
Two engine faults found in the first run and fixed before this record (they changed no rule, and the pick is the same): z-scores were
computed only inside each period, giving build and 2026 a 90-day cold start, and NaN funding rates turned 2026's P&L into NaN (Sharpe 0).
First run: build pick div/and/-1 1.97 from 2024-05-18, test 0.595, 2026 0.00 (NaN). Final: see reports/oi_div_242.md.
One trial cluster of 8 variants. Nothing is re-picked after the held-out runs; if it fails, the opposite is not tried.

python -m apex.oi_div fetch      # download metrics (network)
python -m apex.oi_div            # run the cluster, writes reports/oi_div_242.json and .md
"""
from __future__ import annotations

import io
import json
import math
import re
import sys
import urllib.parse
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Dict, Tuple

import numpy as np
import pandas as pd

from . import strat_lab as sl
from .bayes_v2 import funding

OI_DIR = Path("data/lab/oi")
PERIODS = {"build": sl.BUILD, "test": sl.TEST, "y2026": Path("data/lab/y2026")}
SYMBOL = {"kPEPE": "1000PEPEUSDT"}
SIDE_COST = 4.5e-4
STEP = pd.Timedelta(hours=4)
LAG, STALE = pd.Timedelta(minutes=5), pd.Timedelta(minutes=30)
Z_N = 540                    # 90 days of 4-hour samples
HOLD_SLOTS = 6               # 1 day of 4-hour tranches
MIN_COINS = 5
CONTROL_DRAWS = 200
VARIANTS = [(s, f, d) for s in ("div", "conf") for f in ("sum", "and") for d in (1, -1)]
COLS = {"sum_open_interest": "oi", "sum_open_interest_value": "oi_usd", "count_toptrader_long_short_ratio": "ls_top_acc",
        "sum_toptrader_long_short_ratio": "ls_top_pos", "count_long_short_ratio": "ls_all", "sum_taker_long_short_vol_ratio": "taker"}


# ---------------------------------------------------------------- fetch (network)

def _get(url: str, tries: int = 4) -> bytes:
    last = None
    for _ in range(tries):
        try:
            with urllib.request.urlopen(url, timeout=60) as r:          # default context: certificates verified
                return r.read()
        except Exception as e:                                         # noqa: BLE001 - retried, then raised
            last = e
    raise last


def _keys(symbol: str) -> list:
    base = "https://s3-ap-northeast-1.amazonaws.com/data.binance.vision"
    prefix = f"data/futures/um/daily/metrics/{symbol}/"
    keys, marker = [], ""
    while True:
        t = _get(f"{base}?prefix={urllib.parse.quote(prefix)}&delimiter=/&marker={urllib.parse.quote(marker)}").decode()
        ks = re.findall(r"<Key>([^<]+)</Key>", t)
        keys += [k for k in ks if k.endswith(".zip")]
        if "<IsTruncated>true</IsTruncated>" not in t or not ks:
            return keys
        marker = ks[-1]


def parse_day(raw: bytes) -> pd.DataFrame:
    z = zipfile.ZipFile(io.BytesIO(raw))
    txt = z.read(z.namelist()[0]).decode()
    has_header = txt.startswith("create_time")
    d = pd.read_csv(io.StringIO(txt), header=0 if has_header else None,
                    names=None if has_header else ["create_time", "symbol", *COLS])
    d["create_time"] = pd.to_datetime(d["create_time"])
    return d.set_index("create_time")[list(COLS)].rename(columns=COLS).astype(float)


def fetch(coins, end: str = "2026-10-31", workers: int = 32) -> dict:
    OI_DIR.mkdir(parents=True, exist_ok=True)
    out = {}
    for c in coins:
        p = OI_DIR / f"{c}.parquet"
        if p.exists():
            out[c] = "cached"
            continue
        sym = SYMBOL.get(c, f"{c}USDT")
        keys = [k for k in _keys(sym) if k[-14:-4] <= end]
        if not keys:
            out[c] = "no file"
            print(c, "no metrics", flush=True)
            continue
        with ThreadPoolExecutor(workers) as pool:
            parts = list(pool.map(lambda k: parse_day(_get("https://data.binance.vision/" + k)), keys))
        d = pd.concat(parts).sort_index()
        d = d[~d.index.duplicated(keep="last")]
        d.to_parquet(p)
        out[c] = f"{d.index.min()} .. {d.index.max()} ({len(keys)} days)"
        print(c, out[c], flush=True)
    return out


def all_coins() -> list:
    return sorted({Path(f).stem for r in PERIODS.values() for f in Path(r).glob("*.parquet")})


# ---------------------------------------------------------------- signal (no network)

def decision_times(start, end) -> pd.DatetimeIndex:
    return pd.date_range(pd.Timestamp(start).floor("4h"), pd.Timestamp(end), freq=STEP)


def snapshot(m: pd.DataFrame, times: pd.DatetimeIndex) -> pd.DataFrame:
    """Contracts and mark price at each close T, from the last row stamped <= T - 5 min and no older than T - 30 min."""
    m = m[(m["oi"] > 0) & (m["oi_usd"] > 0)].sort_index()
    left = pd.DataFrame({"key": times - LAG, "T": times})
    right = pd.DataFrame({"key": m.index, "oi": m["oi"].to_numpy(), "px": (m["oi_usd"] / m["oi"]).to_numpy()})
    j = pd.merge_asof(left, right, on="key", direction="backward", tolerance=STALE - LAG)
    return j.set_index("T")[["oi", "px"]]


def zscores(m: pd.DataFrame, times: pd.DatetimeIndex) -> Tuple[pd.Series, pd.Series]:
    s = snapshot(m, times)
    d_oi = np.log(s["oi"]) - np.log(s["oi"].shift(HOLD_SLOTS))
    d_px = np.log(s["px"]) - np.log(s["px"].shift(HOLD_SLOTS))

    def z(x):
        r = x.rolling(Z_N, min_periods=Z_N)
        return (x - r.mean()) / r.std()
    return z(d_oi), z(d_px)


def score(zo: pd.DataFrame, zp: pd.DataFrame, sig: str, form: str) -> pd.DataFrame:
    p = -zp if sig == "div" else zp
    return zo + p if form == "sum" else np.minimum(zo, p).where(zo.notna() & p.notna())


def tranches(S: np.ndarray) -> np.ndarray:
    """Rows = closes, cols = coins, NaN = no score. Long the top quintile +0.5/k, short the bottom -0.5/k; flat under MIN_COINS."""
    W = np.zeros_like(S, dtype=float)
    for i in range(S.shape[0]):
        ok = np.flatnonzero(np.isfinite(S[i]))
        n = len(ok)
        if n < MIN_COINS:
            continue
        k = max(1, int(round(n / 5)))
        order = ok[np.argsort(S[i, ok], kind="stable")]
        W[i, order[-k:]] = 0.5 / k
        W[i, order[:k]] = -0.5 / k
    return W


def book(T: np.ndarray) -> np.ndarray:
    """Mean of the last HOLD_SLOTS tranches (each held one day)."""
    c = np.cumsum(np.vstack([np.zeros((1, T.shape[1])), T]), axis=0)
    lo = np.maximum(np.arange(1, len(T) + 1) - HOLD_SLOTS, 0)
    return (c[1:] - c[lo]) / HOLD_SLOTS


class Period:
    """Hourly open-to-open returns, funding and validity on one period, aligned on a common hourly grid."""

    def __init__(self, bars: Dict[str, pd.DataFrame], metrics: Dict[str, pd.DataFrame], rates: Dict[str, pd.Series]):
        self.coins = sorted(c for c in bars if c in metrics)
        idx = pd.concat([bars[c] for c in self.coins]).index.unique().sort_values()
        self.H = pd.date_range(idx.min(), idx.max(), freq="1h")
        o = pd.concat({c: bars[c]["open"] for c in self.coins}, axis=1).reindex(self.H)
        self.R = (o.shift(-1) / o - 1).fillna(0.0).to_numpy()
        has_bar = o.notna()
        F = np.zeros_like(self.R)
        for j, c in enumerate(self.coins):
            r = rates.get(c)
            if r is not None and len(r):
                r = r[(r.index >= self.H[0]) & (r.index <= self.H[-1])]
                rows = self.H.get_indexer(r.index.floor("h"))
                ok = rows >= 0
                np.add.at(F[:, j], rows[ok], r.to_numpy()[ok])
        self.F = np.nan_to_num(F)
        self.times = decision_times(self.H[0], self.H[-1])
        zo, zp = {}, {}
        for c in self.coins:                                  # z on the coin's whole metrics history to T, so a period has no cold start
            full = decision_times(min(metrics[c].index.min(), self.H[0]), self.H[-1])
            a, b = zscores(metrics[c], full)
            zo[c], zp[c] = a.reindex(self.times), b.reindex(self.times)
        self.zo, self.zp = pd.DataFrame(zo).reindex(self.times), pd.DataFrame(zp).reindex(self.times)
        bar_at = has_bar.reindex(self.times).fillna(False).to_numpy()
        self.valid = bar_at
        self.rows = self.H.get_indexer(self.times)           # the bar that opens at each close: where its decision is first held
        self.no_funding = [c for c in self.coins if rates.get(c) is None or not len(rates.get(c))]

    def scores(self, sig, form) -> np.ndarray:
        S = score(self.zo, self.zp, sig, form).to_numpy(float)
        S[~self.valid] = np.nan
        return S

    def held(self, B: np.ndarray) -> np.ndarray:
        Hd = np.full(self.R.shape, np.nan)
        Hd[self.rows] = B
        return pd.DataFrame(Hd).ffill().fillna(0.0).to_numpy()

    def daily(self, held: np.ndarray) -> pd.Series:
        prev = np.vstack([np.zeros((1, held.shape[1])), held[:-1]])
        pnl = held * self.R - np.abs(held - prev) * SIDE_COST - prev * self.F
        return pd.Series(pnl.sum(axis=1), index=self.H).groupby(self.H.floor("D")).sum()

    def turnover(self, held: np.ndarray) -> float:
        prev = np.vstack([np.zeros((1, held.shape[1])), held[:-1]])
        days = (self.H[-1] - self.H[0]) / pd.Timedelta(days=365)
        return float(np.abs(held - prev).sum() / days)


def _scored(daily: pd.Series, held: np.ndarray, H: pd.DatetimeIndex) -> pd.Series:
    live = np.flatnonzero(np.abs(held).sum(axis=1) > 0)
    if not len(live):
        return daily.iloc[:0]
    return daily[daily.index >= H[live[0]].floor("D")]


def stats(b: pd.Series) -> dict:
    eq = (1 + b).cumprod()
    return {"sharpe": round(sl.sharpe(b), 3), "annual_pct": round(float(b.mean()) * 365 * 100, 2),
            "max_dd_pct": round(float((eq / eq.cummax() - 1).min()) * 100, 2) if len(b) else 0.0,
            "first_day": str(b.index.min().date()) if len(b) else None, "last_day": str(b.index.max().date()) if len(b) else None,
            "days": int(len(b))}


def run_variant(P: Period, sig, form, direction) -> Tuple[dict, np.ndarray]:
    B = book(tranches(P.scores(sig, form))) * direction
    held = P.held(B)
    b = _scored(P.daily(held), held, P.H)
    return {**stats(b), "turnover_per_year": round(P.turnover(held), 1)}, held


def random_held(P: Period, mask: np.ndarray, p: float, rng) -> np.ndarray:
    n, c = mask.shape
    S = np.empty((n, c))
    cur = rng.random(c)
    for i in range(n):
        redraw = rng.random(c) < p
        cur = np.where(redraw, rng.random(c), cur)
        S[i] = cur
    S[~mask] = np.nan
    return P.held(book(tranches(S)))


def calibrate(P: Period, mask: np.ndarray, target: float, seed: int = 0) -> float:
    lo, hi = 0.005, 1.0
    for _ in range(14):
        mid = math.sqrt(lo * hi)
        if P.turnover(random_held(P, mask, mid, np.random.default_rng(seed))) < target:
            lo = mid
        else:
            hi = mid
    return math.sqrt(lo * hi)


def control(P: Period, sig, form, target_turnover: float, draws: int = CONTROL_DRAWS, seed: int = 242) -> dict:
    mask = np.isfinite(P.scores(sig, form))
    p = calibrate(P, mask, target_turnover)
    sh, to = [], []
    for k in range(draws):
        held = random_held(P, mask, p, np.random.default_rng(seed * 1000 + k))
        sh.append(sl.sharpe(_scored(P.daily(held), held, P.H)))
        to.append(P.turnover(held))
    return {"redraw_p": round(p, 4), "turnover_mean": round(float(np.mean(to)), 1), "mean": round(float(np.mean(sh)), 3),
            "p95": round(float(np.percentile(sh, 95)), 3), "draws": draws}


def load_period(name: str) -> Period:
    bars = sl.load(PERIODS[name])
    metrics = {c: pd.read_parquet(OI_DIR / f"{c}.parquet") for c in bars if (OI_DIR / f"{c}.parquet").exists()}
    return Period(bars, metrics, {c: funding(c) for c in bars})


def run() -> dict:
    out = {"cluster": 242, "variants": len(VARIANTS), "grid": [], "held_out": {}}
    periods = {k: load_period(k) for k in PERIODS}
    for k, P in periods.items():
        out.setdefault("universe", {})[k] = {"coins": P.coins, "no_metrics": sorted(set(sl.load(PERIODS[k])) - set(P.coins)),
                                             "no_funding": P.no_funding}
    for sig, form, d in VARIANTS:
        r, _ = run_variant(periods["build"], sig, form, d)
        out["grid"].append({"signal": sig, "form": form, "direction": d, **r})
        print("build", sig, form, d, r, flush=True)
    best = max(out["grid"], key=lambda g: g["sharpe"])
    out["pick"] = {k: best[k] for k in ("signal", "form", "direction")}
    sh = [g["sharpe"] for g in out["grid"]]
    out["build_sharpe_sd"] = round(float(np.std(sh, ddof=1)), 3)
    for k in ("test", "y2026"):
        P = periods[k]
        r, _ = run_variant(P, best["signal"], best["form"], best["direction"])
        c = control(P, best["signal"], best["form"], r["turnover_per_year"])
        out["held_out"][k] = {**r, "control": c}
        print(k, r, c, flush=True)
    t, y = out["held_out"]["test"], out["held_out"]["y2026"]
    out["pass"] = bool(t["sharpe"] >= 0.75 and y["sharpe"] >= 0.5 and t["sharpe"] > t["control"]["p95"] and y["sharpe"] > y["control"]["p95"])
    return out


def write_md(r: dict, path: Path) -> None:
    pk = r["pick"]
    L = [f"# Cluster 242: open-interest / price divergence ({'PASS' if r['pass'] else 'FAIL'})", "",
         "Registered in `apex/oi_div.py` before any result. 8 variants on build 2024-25; the pick run once on test and 2026.", "",
         "## Build grid (2024-01..2025-12)", "", "| signal | form | direction | Sharpe | annual % | max DD % | turnover/yr |", "|---|---|---|---|---|---|---|"]
    for g in r["grid"]:
        L.append(f"| {g['signal']} | {g['form']} | {g['direction']:+d} | {g['sharpe']:.2f} | {g['annual_pct']} | {g['max_dd_pct']} | {g['turnover_per_year']} |")
    L += ["", f"Pick: **{pk['signal']} {pk['form']} direction {pk['direction']:+d}**; build Sharpe sd across the grid {r['build_sharpe_sd']}.", "",
          "## Held out", "", "| period | span scored | Sharpe | annual % | max DD % | turnover/yr | control mean | control p95 | bar |", "|---|---|---|---|---|---|---|---|---|"]
    bar = {"test": 0.75, "y2026": 0.5}
    for k, h in r["held_out"].items():
        L.append(f"| {k} | {h['first_day']} .. {h['last_day']} ({h['days']} d) | {h['sharpe']:.2f} | {h['annual_pct']} | {h['max_dd_pct']} | "
                 f"{h['turnover_per_year']} | {h['control']['mean']:.2f} | {h['control']['p95']:.2f} | {bar[k]} |")
    L += ["", "## Universe", ""]
    for k, u in r["universe"].items():
        L.append(f"- {k}: {len(u['coins'])} coins with metrics; without metrics: {', '.join(u['no_metrics']) or 'none'}; "
                 f"no funding file: {', '.join(u['no_funding']) or 'none'}")
    if r.get("metrics_span"):
        L += ["", "## Metrics span (first and last 5-minute row per coin)", ""] + [f"- {c}: {s}" for c, s in r["metrics_span"].items()]
    path.write_text("\n".join(L) + "\n", encoding="utf-8")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "fetch":
        print(json.dumps(fetch(all_coins()), indent=1))
        sys.exit(0)
    res = run()
    res["metrics_span"] = {c: f"{d.index.min()} .. {d.index.max()}" for c in all_coins()
                           if (OI_DIR / f"{c}.parquet").exists() for d in [pd.read_parquet(OI_DIR / f"{c}.parquet", columns=["oi"])]}
    Path("reports").mkdir(exist_ok=True)
    Path("reports/oi_div_242.json").write_text(json.dumps(res, indent=1, default=str), encoding="utf-8")
    write_md(res, Path("reports/oi_div_242.md"))
    print("PICK", res["pick"], "PASS" if res["pass"] else "FAIL")
