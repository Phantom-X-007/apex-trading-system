"""Cluster `shock_cross_section`: after an hour in which BTC falls 2.5 % or more, long the alts that fell least and short the ones that fell
most, for 12 hours. Registration: docs/pending/triage_shock_cross_section.md, written 2026-11-21 from the idea triage (docs/IDEA_TRIAGE.md,
family `shock_cross_section`, source idea `shock_resilience`) before any shock hour was counted or any return after one was read.

python -m apex.shock_cross count                  shock hours by period and the median universe size; reads BTC's bars and the coins'
                                                  presence only, no return; writes reports/shock_cross_count.txt
python -m apex.shock_cross run                    the build check, the count, then development 2020-01-01..2023-12-31 (data/lab/test);
                                                  reports/shock_cross.json
python -m apex.shock_cross run --open-holdout     2024-01-01..the end of data/lab/y2026 (data/lab/build and y2026), once, only after
                                                  development passed; recorded first in reports/shock_cross_holdout_opened.txt, kept in
                                                  reports/shock_cross_holdout.json

Why. A coin that held in a BTC shock hour had less leverage to be liquidated; a coin that broke had more, and its liquidations may not be
finished. C244 (cascade_fade) found that fading cascades fails and that cascades continue, so the sign here is continuation and is fixed: the
opposite (buy the breakers) is not tried. C243 (lead_lag) was a timing trade on BTC's lead, not a cross-section; C82 (capitulation) bought
BTC and ETH after falls. Nobody named is forced to trade after the hour: the mechanism is a story, and the controls are there to say so.

The rule (every number a constant below). Bars are open-labelled 1-hour bars: the bar labelled t closes at t + 1 h. The build check below
refuses to run unless data/lab's bars are that.
  shock     bar h with ln(BTC close h / BTC close h-1) <= ln(1 - 0.025), BTC from data/hourly/hours/BTCUSDT.parquet; known at h's close. A
            return across a missing hour is no return. A shock h' with h' - h <= 24 h of the last EVENT h is not a new event.
  universe  the period's data/lab coins other than BTC with a bar at every hour h-1 .. h+14 (h-1 for the rank's return; h+14 so the late
            check trades the same coins), a first bar at or before h - 30 days, and a 30-day volatility (below). At least 8, else skipped
            and counted.
  rank      each coin's ln(close h / close h-1). Thirds: k = n // 3 long, the k highest (fell least), and k short, the k lowest; ties by
            column order.
  weights   within each leg inverse 30-day volatility (the std of the coin's hourly log returns over the 720 hours ending with bar h, at least
            480 of them), each leg summing to 0.5 of capital: dollar-neutral at 1x gross. Beta to BTC is reported, not hedged.
  trade     entry at the close of bar h+1, exit at the close of bar h+13 (12 hours). Late: the close of h+2 to the close of h+14.
  costs     each side, on every leg: hl_edge.PERP_TAKER_BP 4.5 bp plus 2 bp (SLIP_LARGE_BP) for a coin among the ten largest Binance perps by
            30-day mean quote volume (hl_edge.universe on data/universe) on the last complete day before the entry, else 6 bp (SLIP_SMALL_BP);
            a coin with no volume record pays the 6 bp. Double cost: twice that.
  funding   charged as paid, per bar held: the coin's Binance settlements from data/funding_raw inside the span that file covers (a long pays
            a positive rate, a short receives it; a settlement at the entry instant is not paid, one at the exit is); outside it, the day's sum
            in data/universe pro-rated by hours held. Amendment 2026-11-21 (after the PC count's funding refusal, before any return): bars both
            leave empty take bayes_v2.funding's settlements (data/funding_early, the archive cluster 231 fetched for 2020-23), whose units are
            checked against the other two where they overlap; the run refuses if they disagree. A leg with none is charged nothing and
            counted; more than 2 % such legs and the run refuses.
  event net sum over coins of w x (close exit / close entry - 1), less costs, plus funding.
Controls: (1) random legs: the same events and leg sizes, coins assigned to the legs at random from the event's universe, weights as the rule;
(2) no shock: the rule at hours where |BTC's hourly return| < 1 %, one hour per event drawn from the event's calendar month (not within 24 h
after any shock hour, and with a full universe). Each RANDOM_DRAWS draws, every draw fixed by (SEED, control, draw, event hour) alone.
Bar on development: >= 30 events; mean net > 0 with t >= 2 over events; mean above control 1's mean + 2 sd and above control 2's mean; late
mean > 0; double-cost mean > 0; the event book's maximum drawdown (1x gross per event, compounded in event order) under 10 % and the block-
bootstrap 95th-percentile drawdown of its daily record at 10 % annual volatility under 25 %. The holdout is judged on all but the count.
Research only: no order, no live file.
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from . import trials
from .backtest.metrics import deflated_sharpe, probabilistic_sharpe, sharpe
from .hl_edge import FIRM_VAR_SR, PERP_TAKER_BP, SLIP_LARGE_BP, SLIP_SMALL_BP, universe as hl_universe
from .portfolio import PORTFOLIO_GATES, block_bootstrap_mdd

NAME = "shock_cross"
REGISTRATION = "docs/pending/triage_shock_cross_section.md"
BTC_LAB = "BTC"
BTC_SYM = "BTCUSDT"
SHOCK = math.log(1 - 0.025)
CALM = 0.01                                  # control 2: |hourly BTC return| below 1 %
COOLDOWN = pd.Timedelta(hours=24)
MIN_COINS = 8
HISTORY = pd.Timedelta(days=30)
VOL_H, VOL_MIN = 720, 480
ENTRY_AFTER, HOLD_H, LATE_H = 1, 12, 1       # entry at the close of h+1, exit 12 bars later; late one bar more
NEED_AFTER = ENTRY_AFTER + HOLD_H + LATE_H   # bars h+1 .. h+14 must exist
MIN_EVENTS = 30
RANDOM_DRAWS = 200
SEED = 20261125
BOOK_MDD = 0.10
MDD_GATE = PORTFOLIO_GATES["mc_mdd_p95"]     # 0.25
TARGET_VOL = 0.10
FUNDING_GAP_MAX = 0.02
# Amendment 2026-11-21, after the PC count and the funding refusal, before any return was read: bayes_v2.funding (data/funding_early,
# Binance's archive fetched for cluster 231's 2020-23 replay, and data/funding) fills bars the registered sources leave empty. Its units are
# checked against data/universe's day sums and data/funding_raw where they overlap, with these limits fixed before the check was run.
UNITS_TOL = 1e-6                             # a coin-day's sum may differ by at most this (0.0001 % of notional) ...
UNITS_SHARE = 0.95                           # ... on at least this share of the overlapping coin-days
UNITS_RATIO = (0.99, 1.01)                   # and the summed rates must agree within 1 % (a percent unit would be 100x, a flipped sign -1)
UNITS_MIN_DAYS = 60                          # fewer overlapping coin-days than this and the units are not verified: refused
LABEL_TOL = 1e-9
LABEL_COVER = 0.9                            # the build check needs 90 % of the month's hours in both files
DEV_START, DEV_END = "2020-01-01", "2023-12-31"
HOLD_START = "2024-01-01"
TEST, BUILD, Y2026 = Path("data/lab/test"), Path("data/lab/build"), Path("data/lab/y2026")
ROOTS = {"development": (TEST,), "holdout": (BUILD, Y2026)}
BTC_HOURS = Path("data/hourly/hours/BTCUSDT.parquet")
FUNDING_RAW = Path("data/funding_raw")
ARCHIVE = Path("data/shock_cross/archive")
REPORTS = Path("reports")
OPENED = REPORTS / "shock_cross_holdout_opened.txt"
H = pd.Timedelta(hours=1)


# ------------------------------------------------------------------------------------------------ funding, shared with apex/futures_delist.py
def hourly_funding(raw: Optional[pd.Series], daily: Optional[pd.Series], index: pd.DatetimeIndex) -> pd.Series:
    """What one unit of long notional pays for holding through each hour bar of `index` (open labels; a short receives the same).
    Inside the span the settlement-level record covers (its first to its last settlement): the settlements that fall in the bar, i.e. at
    a time in (label, label + 1 h] (times floored to the minute, as the archive stamps them a few ms late), zero in bars with none. So a
    position held over bars e+1..x pays the settlements after its entry and up to its exit (GROUND_TRUTH s2). Outside that span: the UTC
    day's sum (data/universe) / 24. NaN where neither exists."""
    index = pd.DatetimeIndex(index)
    out = pd.Series(np.nan, index=index)
    if daily is not None and len(daily):
        d = pd.Series(np.asarray(daily, float), index=pd.DatetimeIndex(daily.index).normalize())
        d = d[~d.index.duplicated(keep="last")]
        out = pd.Series(d.reindex(index.normalize()).to_numpy() / 24.0, index=index)
    if raw is not None and len(raw):
        t = pd.DatetimeIndex(raw.index).floor("min")
        label = t.ceil("h") - H
        per = pd.Series(np.asarray(raw, float), index=label).groupby(level=0).sum()
        inside = (index >= per.index.min()) & (index <= per.index.max())
        if inside.any():
            out.iloc[np.flatnonzero(inside)] = per.reindex(index[inside]).fillna(0.0).to_numpy()
    return out


def binance_symbol(coin: str, columns: Sequence[str]) -> str:
    """A lab coin's Binance USD-M symbol: kPEPE is 1000PEPE (hl_edge.binance_funding); 1000/1M prefixes as data.notices.to_perp maps them."""
    from .data.notices import to_perp
    name = f"1000{coin[1:]}" if coin.startswith("k") and coin[1:].isupper() else coin
    return to_perp(name, columns) or f"{name}USDT"


# ------------------------------------------------------------------------------------------------ the signal (pure)
def full_hours(s: pd.Series | pd.DataFrame) -> pd.DatetimeIndex:
    return pd.date_range(s.index.min().floor("h"), s.index.max().floor("h"), freq="h")


def close_panel(lab: Dict[str, pd.DataFrame]) -> pd.DataFrame:
    """Closes of every lab coin but BTC on an unbroken hourly index, so a missing hour is a NaN and shift(1) is the hour before."""
    cols = {c: d["close"][~d.index.duplicated(keep="last")] for c, d in sorted(lab.items()) if c != BTC_LAB and len(d)}
    if not cols:
        return pd.DataFrame()
    C = pd.concat(cols, axis=1, sort=True)
    return C.reindex(full_hours(C)).astype(float)


def hour_returns(close: pd.Series | pd.DataFrame):
    """ln(close h / close h-1) on an unbroken index: across a missing hour there is no return (hourly.daily_features, 2026-11-20)."""
    return np.log(close / close.shift(1)).replace([np.inf, -np.inf], np.nan)


def btc_returns(btc: pd.Series) -> pd.Series:
    b = btc[~btc.index.duplicated(keep="last")].sort_index().astype(float)
    return hour_returns(b.reindex(full_hours(b)))


def shock_hours(rb: pd.Series) -> List[pd.Timestamp]:
    """Event hours: BTC's return at or below SHOCK, and more than COOLDOWN after the last event. Each depends on BTC through its own close."""
    out: List[pd.Timestamp] = []
    for h in rb.index[(rb <= SHOCK).to_numpy()]:
        if not out or h - out[-1] > COOLDOWN:
            out.append(h)
    return out


class Panel:
    """The arrays one period needs, built once: closes, hourly returns, 30-day volatility, first bars, funding per bar, the slippage tier."""

    def __init__(self, lab: Dict[str, pd.DataFrame], V: Optional[pd.DataFrame] = None, F: Optional[pd.DataFrame] = None,
                 raw: Optional[Callable[[str], Optional[pd.Series]]] = None, early: Optional[Callable[[str], Optional[pd.Series]]] = None) -> None:
        self.C = close_panel(lab)
        self.idx = self.C.index
        self.coins = list(self.C.columns)
        self.R = hour_returns(self.C)
        self.vol = self.R.rolling(VOL_H, min_periods=VOL_MIN).std()
        self.c = self.C.to_numpy(float)
        self.r = self.R.to_numpy(float)
        self.v = self.vol.to_numpy(float)
        self.first = np.array([self.C[c].first_valid_index() for c in self.coins], dtype="datetime64[ns]")
        ucols = list(V.columns) if V is not None else (list(F.columns) if F is not None else [])
        self.sym = [binance_symbol(c, ucols) for c in self.coins]
        fr, fb = {}, {}
        for c, s in zip(self.coins, self.sym):
            daily = F[s] if F is not None and s in F else None
            reg = hourly_funding(raw(s) if raw is not None else None, daily, self.idx)          # the registered sources
            e = early(c) if early is not None else None
            back = hourly_funding(e, None, self.idx) if e is not None and len(e) else pd.Series(np.nan, index=self.idx)
            fr[c] = reg.fillna(back)                                                            # the amendment: only where those are empty
            fb[c] = reg.isna() & back.notna()
        n = len(self.coins)
        self.fr = pd.DataFrame(fr, index=self.idx).reindex(columns=self.coins).to_numpy(float) if len(self.idx) else np.zeros((0, n))
        self.from_fallback = pd.DataFrame(fb, index=self.idx).reindex(columns=self.coins).to_numpy(bool) if len(self.idx) else np.zeros((0, n), bool)
        if V is not None and len(V):
            large = hl_universe(V)[1]
            self.large = large.reindex(columns=self.sym).fillna(False)
            self.large.columns = self.coins
        else:
            self.large = None

    def row(self, h: pd.Timestamp) -> Optional[int]:
        if not len(self.idx) or h < self.idx[0] or h > self.idx[-1]:
            return None
        return int((h - self.idx[0]) / H)

    def members(self, i: int) -> np.ndarray:
        """Universe at bar i: bars i-1 .. i+NEED_AFTER, a first bar 30 days before, a volatility. Column positions, in column order."""
        if i is None or i < 1 or i + NEED_AFTER >= len(self.idx):
            return np.zeros(0, int)
        ok = np.isfinite(self.c[i - 1:i + NEED_AFTER + 1]).all(axis=0) & np.isfinite(self.r[i]) & np.isfinite(self.v[i]) & (self.v[i] > 0)
        ok &= self.first <= np.datetime64(self.idx[i] - HISTORY)
        return np.flatnonzero(ok)

    def slip_bp(self, i_entry: int, cols: np.ndarray) -> np.ndarray:
        """2 bp for the ten largest on the last complete day before the entry (the entry is the close of bar i_entry), else 6."""
        if self.large is None:
            return np.full(len(cols), SLIP_SMALL_BP)
        day = (self.idx[i_entry] + H).floor("D") - pd.Timedelta(days=1)
        if day not in self.large.index:
            return np.full(len(cols), SLIP_SMALL_BP)
        row = self.large.loc[day].to_numpy(bool)
        return np.where(row[cols], SLIP_LARGE_BP, SLIP_SMALL_BP)


def legs(r_h: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    """Positions (into r_h) of the long third (highest return) and the short third (lowest); ties by position."""
    k = len(r_h) // 3
    order = np.argsort(-r_h, kind="stable")              # highest first, ties keep column order
    low = np.argsort(r_h, kind="stable")                 # lowest first, ties keep column order
    return order[:k], low[:k]


def leg_weights(vol: np.ndarray, long_pos: np.ndarray, short_pos: np.ndarray) -> np.ndarray:
    """Inverse volatility within each leg, each leg 0.5 of capital."""
    w = np.zeros(len(vol))
    for pos, sign in ((long_pos, 1.0), (short_pos, -1.0)):
        if len(pos):
            iv = 1.0 / vol[pos]
            w[pos] = sign * 0.5 * iv / iv.sum()
    return w


def event_book(p: Panel, h: pd.Timestamp, rng: Optional[np.random.Generator] = None) -> Optional[dict]:
    """The rule's coins and weights at shock hour h, from data through h's close only (prices after h are not read; the presence of bars
    through h+14 is the registration's universe rule). With `rng`, control 1: the same leg sizes, coins assigned at random."""
    i = p.row(h)
    cols = p.members(i) if i is not None else np.zeros(0, int)
    if len(cols) < MIN_COINS:
        return None
    r_h = p.r[i, cols]
    if rng is None:
        lp, sp = legs(r_h)
    else:
        k = len(cols) // 3
        perm = rng.permutation(len(cols))
        lp, sp = perm[:k], perm[k:2 * k]
    return {"h": h, "i": i, "cols": cols, "w": leg_weights(p.v[i, cols], lp, sp)}


def event_result(p: Panel, ev: dict, delay: int = 0, cost_mult: float = 1.0) -> dict:
    """One event's net and its daily path: entry at the close of bar i+1+delay, exit HOLD_H bars later."""
    i, cols, w = ev["i"], ev["cols"], ev["w"]
    e = i + ENTRY_AFTER + delay
    x = e + HOLD_H
    c = p.c[:, cols]
    gross = float((w * (c[x] / c[e] - 1.0)).sum())
    cost_side = np.abs(w) * (PERP_TAKER_BP + p.slip_bp(e, cols)) * 1e-4 * cost_mult
    cost = float(2.0 * cost_side.sum())
    f = p.fr[e + 1:x + 1][:, cols]
    missing = int((~np.isfinite(f)).any(axis=0).sum())
    fund = -(np.nan_to_num(f, nan=0.0) * w).sum(axis=0)                       # per leg
    marks = ((c[e + 1:x + 1] - c[e:x]) / c[e]) @ w                            # earned during bars e+1..x
    days = p.idx[e + 1:x + 1].floor("D")
    path = pd.Series(marks + np.nan_to_num(f, nan=0.0) @ (-w), index=days).groupby(level=0).sum()
    half = cost / 2.0
    for t in (p.idx[e + 1].floor("D"), p.idx[x].floor("D")):
        path[t] = path.get(t, 0.0) - half
    return {"h": ev["h"], "gross": gross, "cost": cost, "funding": float(fund.sum()), "net": gross - cost + float(fund.sum()),
            "legs": int(len(cols)), "missing_funding_legs": missing, "path": path.sort_index()}


# ------------------------------------------------------------------------------------------------ the build check on data/lab's label
def label_check(lab_close: pd.Series, arch_close: pd.Series, month: str) -> dict:
    """Lab closes against Binance's archive 1-hour klines (open-labelled: open_time) for one month. They must agree close for close within
    LABEL_TOL on at least LABEL_COVER of the month's hours. The same comparison with the lab shifted an hour is reported, to say which label
    the files carry when the check fails."""
    lo = pd.Timestamp(month)
    hi = lo + pd.offsets.MonthBegin(1)
    hours = int((hi - lo) / H)
    lab = lab_close[(lab_close.index >= lo) & (lab_close.index < hi)]
    lab = lab[~lab.index.duplicated(keep="last")].astype(float)
    arch = arch_close[~arch_close.index.duplicated(keep="last")].astype(float)

    def compare(a: pd.Series) -> Tuple[int, float]:
        common = a.index.intersection(arch.index)
        if not len(common):
            return 0, float("inf")
        return int(len(common)), float(np.max(np.abs(a[common].to_numpy() / arch[common].to_numpy() - 1.0)))

    n, err = compare(lab)
    n_shift, err_shift = compare(pd.Series(lab.to_numpy(), index=lab.index - H))
    ok = n >= LABEL_COVER * hours and err <= LABEL_TOL
    return {"month": month, "hours_in_month": hours, "common_hours": n, "max_rel_diff": err,
            "max_rel_diff_if_close_labelled": err_shift, "common_hours_if_close_labelled": n_shift, "ok": bool(ok)}


def check_month(lab_close: pd.Series) -> Optional[str]:
    """The first calendar month the lab file covers whole (its first bar on the month's first hour or before)."""
    s = lab_close.dropna()
    if not len(s):
        return None
    m = s.index[0].to_period("M")
    if s.index[0] > m.to_timestamp():
        m = m + 1
    return str(m)


def build_check(data: dict) -> dict:
    """For each lab folder the period reads: BTC (else its first coin) in its first whole month, against the archive."""
    out = {"folders": {}, "ok": True}
    for root, lab in data["lab_by_root"].items():
        coin = BTC_LAB if BTC_LAB in lab else (sorted(lab)[0] if lab else None)
        if coin is None:
            out["folders"][root] = {"ok": False, "error": "no lab files"}
            out["ok"] = False
            continue
        month = check_month(lab[coin]["close"])
        sym = binance_symbol(coin, [])
        try:
            arch = data["archive"](sym, month)
            res = label_check(lab[coin]["close"], arch, month) if month else {"ok": False, "error": "no whole month"}
        except Exception as e:                                         # a network failure is a refusal, not a pass
            res = {"ok": False, "error": f"{type(e).__name__}: {str(e)[:160]}"}
        res["coin"], res["symbol"] = coin, sym
        out["folders"][root] = res
        out["ok"] = out["ok"] and bool(res.get("ok"))
    return out


# ------------------------------------------------------------------------------------------------ counting (no return is read)
def events_in(p: Panel, rb: pd.Series, a: str, b: str) -> Tuple[List[dict], int]:
    """The period's events with a full universe, and how many shock events were skipped for too few coins."""
    lo, hi = pd.Timestamp(a), pd.Timestamp(b) + pd.Timedelta(days=1) - H
    out, skipped = [], 0
    for h in shock_hours(rb):
        if h < lo or h > hi:
            continue
        ev = event_book(p, h)
        if ev is None:
            skipped += 1
        else:
            out.append(ev)
    return out, skipped


def count(p: Panel, rb: pd.Series, a: str, b: str) -> dict:
    evs, skipped = events_in(p, rb, a, b)
    by_year: Dict[str, int] = {}
    for e in evs:
        by_year[str(e["h"].year)] = by_year.get(str(e["h"].year), 0) + 1
    sizes = [len(e["cols"]) for e in evs]
    legs_n = sum(sizes)
    held = lambda e, x: x[e["i"] + ENTRY_AFTER + 1:e["i"] + ENTRY_AFTER + HOLD_H + 1][:, e["cols"]]
    gaps = sum(int((~np.isfinite(held(e, p.fr))).any(axis=0).sum()) for e in evs)
    back = sum(int(held(e, p.from_fallback).any(axis=0).sum()) for e in evs)
    return {"period": [a, b], "events": len(evs), "skipped_too_few_coins": skipped, "by_year": by_year,
            "median_universe": float(np.median(sizes)) if sizes else None, "legs": legs_n, "legs_without_funding": gaps,
            "funding_gap_share": round(gaps / legs_n, 4) if legs_n else 0.0, "legs_using_bayes_v2_funding": back}


def write_count(reports: Path, counts: Dict[str, dict], now: pd.Timestamp) -> Path:
    reports.mkdir(parents=True, exist_ok=True)
    path = reports / "shock_cross_count.txt"
    lines = [f"{NAME} count {now.isoformat(timespec='seconds')} (BTC bars and coin presence only; no return read)"]
    for k, c in counts.items():
        lines.append(f"{k} {c['period'][0]}..{c['period'][1]}: {c['events']} events, {c['skipped_too_few_coins']} shocks skipped for fewer than "
                     f"{MIN_COINS} coins, median universe {c['median_universe']}, legs without funding {c['legs_without_funding']} of {c['legs']}, "
                     f"legs using the bayes_v2.funding fallback {c['legs_using_bayes_v2_funding']}")
        lines.append("  by year: " + json.dumps(c["by_year"]))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


# ------------------------------------------------------------------------------------------------ the fallback's units (no return is read)
def day_sums(s: Optional[pd.Series]) -> pd.Series:
    """Settlements summed by UTC day, the 00:00 settlement in the day it opens (data/universe's rule, GROUND_TRUTH s2)."""
    if s is None or not len(s):
        return pd.Series(dtype=float)
    t = pd.DatetimeIndex(s.index).floor("min")
    return pd.Series(np.asarray(s, float), index=t).groupby(t.floor("D")).sum()


def units_check(pairs: Sequence[Tuple[str, Optional[pd.Series], Optional[pd.Series], Optional[pd.Series]]]) -> dict:
    """bayes_v2.funding against each registered source, coin-day by coin-day where both have the day. pairs: (coin, fallback settlements,
    funding_raw settlements, data/universe day sums). Passes when, against every source that overlaps, at least UNITS_SHARE of the
    coin-days agree within UNITS_TOL and the summed rates agree within UNITS_RATIO, over at least UNITS_MIN_DAYS coin-days in all."""
    out: dict = {"against": {}, "tolerance": {"per_day": UNITS_TOL, "share": UNITS_SHARE, "ratio": list(UNITS_RATIO), "min_days": UNITS_MIN_DAYS}}
    for name, k in (("funding_raw", 2), ("universe", 3)):
        e_all, o_all = [], []
        for row in pairs:
            e = day_sums(row[1])
            if not len(e) or row[k] is None or not len(row[k]):
                continue
            if k == 2:
                o = day_sums(row[2])
                o = o[(o.index > o.index.min()) & (o.index < o.index.max())]               # whole days inside the record only
            else:
                o = pd.Series(np.asarray(row[3], float), index=pd.DatetimeIndex(row[3].index).normalize())
            e = e[(e.index > e.index.min()) & (e.index < e.index.max())]
            both = e.index.intersection(o.index[np.isfinite(o.to_numpy())])
            e_all.append(e[both].to_numpy())
            o_all.append(o[both].to_numpy())
        ev = np.concatenate(e_all) if e_all else np.zeros(0)
        ov = np.concatenate(o_all) if o_all else np.zeros(0)
        res = {"coin_days": int(len(ev))}
        if len(ev):
            res["share_within_tol"] = round(float((np.abs(ev - ov) <= UNITS_TOL).mean()), 4)
            res["ratio_of_sums"] = round(float(ev.sum() / ov.sum()), 4) if abs(ov.sum()) > 1e-9 else None
            res["ok"] = bool(res["share_within_tol"] >= UNITS_SHARE and (res["ratio_of_sums"] is None or UNITS_RATIO[0] <= res["ratio_of_sums"] <= UNITS_RATIO[1]))
        out["against"][name] = res
    seen = [r for r in out["against"].values() if r["coin_days"]]
    out["coin_days"] = int(sum(r["coin_days"] for r in seen))
    out["ok"] = bool(out["coin_days"] >= UNITS_MIN_DAYS and all(r.get("ok") for r in seen))
    return out


def units_check_of(data: dict) -> dict:
    """The check over every lab coin of the period (BTC included, as the fallback's own file is checked, not the panel)."""
    early, raw, F = data.get("early"), data.get("raw"), data.get("F")
    if early is None:
        return {"ok": True, "coin_days": 0, "against": {}, "note": "no fallback source given"}
    cols = list(F.columns) if F is not None else []
    pairs = []
    for c in sorted(data["lab"]):
        sym = binance_symbol(c, cols)
        pairs.append((c, early(c), raw(sym) if raw is not None else None, F[sym] if F is not None and sym in F else None))
    return units_check(pairs)


# ------------------------------------------------------------------------------------------------ measuring
def _t(x: np.ndarray) -> float:
    return float(x.mean() / (x.std(ddof=1) / math.sqrt(len(x)))) if len(x) > 2 and x.std(ddof=1) > 0 else 0.0


def daily_record(results: List[dict], a: str, b: str) -> pd.Series:
    days = pd.date_range(pd.Timestamp(a), pd.Timestamp(b), freq="D")
    if not results:
        return pd.Series(0.0, index=days)
    s = pd.concat([r["path"] for r in results]).groupby(level=0).sum()
    return s.reindex(days.union(s.index), fill_value=0.0)


def vol_scale(r: pd.Series) -> float:
    sd = float(r.std(ddof=1))
    return TARGET_VOL / (sd * math.sqrt(365)) if sd > 0 else 1.0


def calm_pool(p: Panel, rb: pd.Series, a: str, b: str) -> Dict[pd.Period, List[pd.Timestamp]]:
    """Control 2's hours by calendar month: |BTC return| < CALM, not within 24 h after any shock hour, a full universe."""
    lo, hi = pd.Timestamp(a), pd.Timestamp(b) + pd.Timedelta(days=1) - H
    shocks = rb.index[(rb <= SHOCK).to_numpy()]
    after = pd.Series(False, index=rb.index)
    for s in shocks:
        after[(after.index > s) & (after.index <= s + COOLDOWN)] = True
    ok = (rb.abs() < CALM) & ~after & (rb.index >= lo) & (rb.index <= hi)
    out: Dict[pd.Period, List[pd.Timestamp]] = {}
    for h in rb.index[ok.to_numpy()]:
        i = p.row(h)
        if i is not None and len(p.members(i)) >= MIN_COINS:
            out.setdefault(h.to_period("M"), []).append(h)
    return out


def _key(h: pd.Timestamp) -> int:
    return int(h.value // 3_600_000_000_000)


def measure(p: Panel, rb: pd.Series, a: str, b: str, scale: Optional[float] = None, draws: int = RANDOM_DRAWS) -> dict:
    evs, skipped = events_in(p, rb, a, b)
    base = [event_result(p, e) for e in evs]
    late = [event_result(p, e, delay=LATE_H) for e in evs]
    double = [event_result(p, e, cost_mult=2.0) for e in evs]
    nets = np.array([r["net"] for r in base])
    daily = daily_record(base, a, b)
    scale = vol_scale(daily) if scale is None else scale
    s = daily * scale
    eq_d = (1 + s).cumprod()
    eq_e = np.cumprod(1 + nets) if len(nets) else np.ones(1)
    book_mdd = float((1 - eq_e / np.maximum.accumulate(eq_e)).max()) if len(nets) else 0.0
    rb_v = rb.reindex(p.idx)
    btc_moves = np.array([float(rb_v.iloc[e["i"] + ENTRY_AFTER + 1:e["i"] + ENTRY_AFTER + HOLD_H + 1].sum()) for e in evs])
    gross = np.array([r["gross"] for r in base])
    beta = float(np.cov(gross, btc_moves)[0, 1] / btc_moves.var(ddof=1)) if len(evs) > 2 and btc_moves.var(ddof=1) > 0 else None
    c1, c2 = [], []
    pool = calm_pool(p, rb, a, b) if evs else {}
    cache: Dict[pd.Timestamp, Optional[dict]] = {}
    for d in range(draws):
        x1 = [event_result(p, event_book(p, e["h"], np.random.default_rng([SEED, 1, d, _key(e["h"])])))["net"] for e in evs]
        c1.append(float(np.mean(x1)) if x1 else float("nan"))
        x2 = []
        for e in evs:
            hours = pool.get(e["h"].to_period("M"), [])
            if not hours:
                continue
            h2 = hours[int(np.random.default_rng([SEED, 2, d, _key(e["h"])]).integers(len(hours)))]
            if h2 not in cache:
                cache[h2] = event_book(p, h2)
            if cache[h2] is not None:
                x2.append(event_result(p, cache[h2])["net"])
        c2.append(float(np.mean(x2)) if x2 else float("nan"))
    c1a, c2a = np.array([x for x in c1 if np.isfinite(x)]), np.array([x for x in c2 if np.isfinite(x)])
    legs_n = sum(r["legs"] for r in base)
    miss = sum(r["missing_funding_legs"] for r in base)
    mean = lambda rs: round(float(np.mean([r["net"] for r in rs])), 6) if rs else None
    return {"period": [a, b], "events": len(evs), "skipped_too_few_coins": skipped,
            "median_universe": float(np.median([r["legs"] for r in base])) if base else None,
            "mean_net": mean(base), "t": round(_t(nets), 3), "hit": round(float((nets > 0).mean()), 3) if len(nets) else None,
            "mean_gross": round(float(gross.mean()), 6) if len(gross) else None,
            "mean_cost": round(float(np.mean([r["cost"] for r in base])), 6) if base else None,
            "mean_funding": round(float(np.mean([r["funding"] for r in base])), 6) if base else None,
            "late_mean_net": mean(late), "double_cost_mean_net": mean(double), "beta_to_btc": None if beta is None else round(beta, 3),
            "event_book_max_dd": round(book_mdd, 4), "scale_to_10pct_vol": round(scale, 6),
            "daily": {"days": int(len(daily)), "sharpe": round(sharpe(daily, 365), 3),
                      "max_dd_at_10pct_vol": round(float((1 - eq_d / eq_d.cummax()).max()), 4) if len(eq_d) else 0.0,
                      "mc95_dd_at_10pct_vol": round(float(block_bootstrap_mdd(s, block=20).get("mdd_p95", 1.0)), 4),
                      "psr": round(probabilistic_sharpe(daily), 3), "dsr": round(deflated_sharpe(daily, trials.REGISTRY_TRIALS, FIRM_VAR_SR), 3),
                      "trials": int(trials.REGISTRY_TRIALS)},
            "control_random_legs": {"draws": int(len(c1a)), "seed": SEED, "mean": round(float(c1a.mean()), 6) if len(c1a) else None,
                                    "sd": round(float(c1a.std(ddof=1)), 6) if len(c1a) > 1 else None},
            "control_no_shock": {"draws": int(len(c2a)), "seed": SEED, "mean": round(float(c2a.mean()), 6) if len(c2a) else None,
                                 "sd": round(float(c2a.std(ddof=1)), 6) if len(c2a) > 1 else None},
            "funding": {"legs": legs_n, "legs_without_funding": miss},
            "events_list": [{"h": str(r["h"]), "legs": r["legs"], "net": round(r["net"], 6)} for r in base]}


def passes(m: dict, development: bool) -> dict:
    c1, c2 = m["control_random_legs"], m["control_no_shock"]
    mu = m["mean_net"]
    cond = {"mean_net_above_0_t_at_least_2": mu is not None and mu > 0 and m["t"] >= 2.0,
            "above_random_legs_mean_plus_2sd": mu is not None and c1["mean"] is not None and c1["sd"] is not None and mu > c1["mean"] + 2 * c1["sd"],
            "above_no_shock_mean": mu is not None and c2["mean"] is not None and mu > c2["mean"],
            "late_above_0": m["late_mean_net"] is not None and m["late_mean_net"] > 0,
            "double_cost_above_0": m["double_cost_mean_net"] is not None and m["double_cost_mean_net"] > 0,
            f"event_book_max_dd_under_{BOOK_MDD}": m["event_book_max_dd"] < BOOK_MDD,
            f"mc95_dd_under_{MDD_GATE}": m["daily"]["mc95_dd_at_10pct_vol"] < MDD_GATE}
    if development:
        cond = {f"at_least_{MIN_EVENTS}_events": m["events"] >= MIN_EVENTS, **cond}
    return {"conditions": cond, "pass": bool(all(cond.values())), "dsr": m["daily"]["dsr"], "dsr_trials": m["daily"]["trials"],
            "firm_dsr_gate_met": bool(m["daily"]["dsr"] > PORTFOLIO_GATES["dsr"])}


# ------------------------------------------------------------------------------------------------ data
def _lab(root: Path) -> Dict[str, pd.DataFrame]:
    from .strat_lab import load
    return {c: d.sort_index() for c, d in load(root).items()}


def _raw_reader(root: Path = FUNDING_RAW, end: Optional[pd.Timestamp] = None) -> Callable[[str], Optional[pd.Series]]:
    def read(sym: str) -> Optional[pd.Series]:
        f = root / f"{sym}.parquet"
        if not f.exists():
            return None
        d = pd.read_parquet(f)
        s = pd.Series(d["rate"].to_numpy(float), index=pd.to_datetime(d["t"]))
        return s[s.index <= end] if end is not None else s
    return read


def archive_month(sym: str, month: str, get: Optional[Callable] = None, root: Path = ARCHIVE) -> pd.Series:
    """Binance's archive 1-hour closes for one month (listing_long's URL and parser), cached under data/shock_cross/archive."""
    from . import listing_long as ll
    path = root / f"{sym}-{month}.parquet"
    if path.exists():
        return pd.read_parquet(path)["close"]
    d = ll.parse_zip((get or ll._get)(ll.URLS["perp"].format(s=sym, m=month)))
    path.parent.mkdir(parents=True, exist_ok=True)
    d.to_parquet(path)
    return d["close"]


def load_period(which: str, get: Optional[Callable] = None) -> dict:
    """The period's lab folders, BTC's hourly closes, data/universe's volume and daily funding, the settlement record and the archive."""
    from .broad import load_universe
    roots = ROOTS[which]
    missing = [str(p) for p in (*roots, BTC_HOURS, Path("data/universe")) if not p.exists()]
    if missing:
        raise FileNotFoundError("missing: " + ", ".join(missing))
    by_root = {str(r): _lab(r) for r in roots}
    lab: Dict[str, pd.DataFrame] = {}
    for part in by_root.values():
        for c, d in part.items():
            lab[c] = pd.concat([lab[c], d]) if c in lab else d
    lab = {c: d[~d.index.duplicated(keep="last")].sort_index() for c, d in lab.items()}
    btc = pd.read_parquet(BTC_HOURS)["close"]
    _, Q, F = load_universe(start="2019-09-01")
    return {"lab": lab, "lab_by_root": by_root, "btc": btc, "V": Q, "F": F, "raw": _raw_reader(), "early": _early_reader(),
            "archive": lambda s, m: archive_month(s, m, get)}


def _early_reader() -> Callable[[str], Optional[pd.Series]]:
    """bayes_v2.funding by lab coin name (data/funding_early/<COIN>.parquet, data/funding/binance_<COIN>USDT*.parquet): per settlement, a
    long pays a positive rate, as data/funding_raw."""
    from .bayes_v2 import funding

    def read(coin: str) -> Optional[pd.Series]:
        s = funding(coin)
        return s if len(s) else None
    return read


def cut(data: dict, end: pd.Timestamp) -> dict:
    """Every input ends at `end` (an hour): nothing later is read."""
    d = dict(data)
    d["lab"] = {c: x[x.index <= end] for c, x in data["lab"].items()}
    d["btc"] = data["btc"][data["btc"].index <= end]
    day = end.floor("D") - pd.Timedelta(days=1)
    d["V"] = data["V"][data["V"].index <= day] if data.get("V") is not None else None
    d["F"] = data["F"][data["F"].index <= day] if data.get("F") is not None else None
    for k in ("raw", "early"):
        f = data.get(k)
        d[k] = (lambda f: lambda s: (lambda x: None if x is None else x[x.index <= end])(f(s)))(f) if f is not None else None
    return d


def period_end(data: dict) -> pd.Timestamp:
    ends = [x.index.max() for x in data["lab"].values() if len(x)]
    return max(ends) if ends else pd.Timestamp(HOLD_START)


def panel_of(data: dict) -> Tuple[Panel, pd.Series]:
    return Panel(data["lab"], data.get("V"), data.get("F"), data.get("raw"), data.get("early")), btc_returns(data["btc"])


# ------------------------------------------------------------------------------------------------ the run
def _opened_before(opened: Path) -> bool:
    return opened.exists() and NAME in opened.read_text(encoding="utf-8").split()


def _note_opened(opened: Path, now: pd.Timestamp) -> None:
    opened.parent.mkdir(parents=True, exist_ok=True)
    with open(opened, "a", encoding="utf-8") as f:
        f.write(f"{NAME} {now.isoformat(timespec='seconds')}\n")


def _write(res: dict, reports: Path) -> None:
    reports.mkdir(parents=True, exist_ok=True)
    p = reports / f"{NAME}.json"
    p.write_text(json.dumps(res, indent=1, default=str), encoding="utf-8")
    if "holdout" in res:
        (reports / f"{NAME}_holdout.json").write_text(json.dumps(res, indent=1, default=str), encoding="utf-8")
    print(f"written {p}", flush=True)


def dev_cut_hour() -> pd.Timestamp:
    """The last hour development reads: the close of h+14 for a shock in DEV_END's last hour."""
    return pd.Timestamp(DEV_END) + pd.Timedelta(days=1) - H + NEED_AFTER * H


def run(open_holdout: bool = False, load: Callable[[str], dict] = load_period, reports: Path = REPORTS, opened: Optional[Path] = None,
        now: Optional[pd.Timestamp] = None, draws: int = RANDOM_DRAWS) -> dict:
    now = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    opened = opened if opened is not None else OPENED
    res: dict = {"study": NAME, "ran": now.isoformat(timespec="seconds"), "registration": REGISTRATION,
                 "periods": {"development": [DEV_START, DEV_END], "holdout": [HOLD_START, "end of data/lab/y2026"]},
                 "rule": {"shock": "ln(1-0.025)", "cooldown_h": 24, "min_coins": MIN_COINS, "hold_h": HOLD_H, "draws": draws},
                 "trials_now": trials.REGISTRY_TRIALS, "holdout_status": "locked"}
    try:
        data = cut(load("development"), dev_cut_hour())
    except FileNotFoundError as e:
        res["status"] = f"refused: {e}"
        print(f"{NAME}: {res['status']}", flush=True)
        _write(res, reports)
        return res
    chk = build_check(data)
    res["build_check"] = {"development": chk}
    if not chk["ok"]:
        res["status"] = ("refused: data/lab's bars do not match Binance's open-labelled archive klines (GROUND_TRUTH s8); nothing was "
                         "counted or read. See build_check: if max_rel_diff_if_close_labelled is ~0 the files are close-labelled and the "
                         "registration's timing must be restated before any run")
        print(f"{NAME}: {res['status']} {json.dumps(chk, default=str)}", flush=True)
        _write(res, reports)
        return res
    uc = units_check_of(data)
    res["funding_units_check"] = {"development": uc}
    print(f"{NAME} funding units check (bayes_v2.funding against funding_raw and data/universe): {json.dumps(uc['against'])} -> "
          f"{'OK' if uc['ok'] else 'FAILS'}", flush=True)
    p, rb = panel_of(data)
    cnt = count(p, rb, DEV_START, DEV_END)
    res["count"] = {"development": cnt}
    write_count(reports, {"development": cnt}, now)
    print(f"{NAME} count, development: {cnt['events']} events, median universe {cnt['median_universe']}", flush=True)
    if cnt["legs_using_bayes_v2_funding"] and not uc["ok"]:
        res["status"] = (f"refused: {cnt['legs_using_bayes_v2_funding']} development legs would use bayes_v2.funding, whose units do not "
                         "match data/funding_raw and data/universe where they overlap (or the overlap is too short to say); no return was read")
        print(f"{NAME}: {res['status']}", flush=True)
        _write(res, reports)
        return res
    if cnt["events"] < MIN_EVENTS:
        res["status"] = f"too few: {cnt['events']} development events, under {MIN_EVENTS}; no trial result"
        print(f"{NAME}: {res['status']}", flush=True)
        _write(res, reports)
        return res
    if cnt["funding_gap_share"] > FUNDING_GAP_MAX:
        res["status"] = (f"refused: {cnt['legs_without_funding']} of {cnt['legs']} development legs have no funding record in data/funding_raw "
                         f"or data/universe (over {FUNDING_GAP_MAX:.0%}); the registration's funding source does not cover the period. Amend "
                         "it (for example data/universe fetched from 2020-01, or bayes_v2.funding) before any return is read")
        print(f"{NAME}: {res['status']}", flush=True)
        _write(res, reports)
        return res
    dev = measure(p, rb, DEV_START, DEV_END, draws=draws)
    dv = passes(dev, development=True)
    res["development"], res["development_bar"] = dev, dv
    res["status"] = "development run"
    print(f"{NAME} development {DEV_START}..{DEV_END}: {dev['events']} events, mean net {dev['mean_net']} t {dev['t']}, late {dev['late_mean_net']}, "
          f"double cost {dev['double_cost_mean_net']}, controls {dev['control_random_legs']['mean']} / {dev['control_no_shock']['mean']}", flush=True)
    print(f"{NAME} development {'PASSES' if dv['pass'] else 'FAILS'}: {json.dumps(dv['conditions'])}", flush=True)
    if open_holdout:
        if _opened_before(opened):
            res["holdout_status"] = f"refused: opened before ({opened})"
        elif not dv["pass"]:
            res["holdout_status"] = "refused: development did not pass, so the holdout stays locked and is not recorded as opened"
        else:
            try:
                hdata = load("holdout")
            except FileNotFoundError as e:
                hdata, res["holdout_status"] = None, f"refused: {e}; not recorded as opened"
            if hdata is not None:
                hchk = build_check(hdata)
                res["build_check"]["holdout"] = hchk
                huc = units_check_of(hdata)
                res["funding_units_check"]["holdout"] = huc
                hp, hrb = panel_of(hdata)
                hback = count(hp, hrb, HOLD_START, str(period_end(hdata).date()))["legs_using_bayes_v2_funding"]
                if not hchk["ok"]:
                    res["holdout_status"] = "refused: the holdout folders fail the label check; not recorded as opened"
                elif hback and not huc["ok"]:
                    res["holdout_status"] = "refused: holdout legs would use bayes_v2.funding and its units check fails; not recorded as opened"
                else:
                    _note_opened(opened, now)
                    end = period_end(hdata)
                    hold = measure(hp, hrb, HOLD_START, str(end.date()), scale=dev["scale_to_10pct_vol"], draws=draws)
                    hv = passes(hold, development=False)
                    res["holdout"], res["holdout_bar"], res["holdout_status"] = hold, hv, "opened"
                    print(f"{NAME} HOLDOUT {HOLD_START}..{end.date()} (opened once): {'SURVIVES' if hv['pass'] else 'FAILS'} "
                          f"{json.dumps(hv['conditions'])}. A pass earns a forward paper record at most; any live change needs the owner's go.",
                          flush=True)
        print(f"{NAME}: holdout {res['holdout_status']}", flush=True)
    _write(res, reports)
    return res


def run_count(load: Callable[[str], dict] = load_period, reports: Path = REPORTS, now: Optional[pd.Timestamp] = None) -> dict:
    """Both periods' counts from BTC's bars and the coins' presence; no return. The holdout's folders are read for presence only."""
    now = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    out = {}
    dev = cut(load("development"), dev_cut_hour())
    uc = units_check_of(dev)
    print(f"{NAME} funding units check: {json.dumps(uc['against'])} -> {'OK' if uc['ok'] else 'FAILS'}", flush=True)
    p, rb = panel_of(dev)
    out["development"] = count(p, rb, DEV_START, DEV_END)
    try:
        h = load("holdout")
        hp, hrb = panel_of(h)
        out["holdout"] = count(hp, hrb, HOLD_START, str(period_end(h).date()))
    except FileNotFoundError as e:
        print(f"{NAME}: holdout folders not counted ({e})", flush=True)
    path = write_count(reports, out, now)
    print(path.read_text(encoding="utf-8"), flush=True)
    return out


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("cmd", choices=["count", "run"])
    ap.add_argument("--open-holdout", nargs="?", const="open", default=None, choices=["open", NAME],
                    help="the research queue passes its reading name after it: 'shock_cross holdout shock_cross'")
    a = ap.parse_args(argv)
    if a.cmd == "count":
        run_count()
    else:
        run(open_holdout=bool(a.open_holdout))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
