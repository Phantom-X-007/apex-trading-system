"""ma50_trend (cluster 264, HL_EDGE section 93): long-or-cash 50-day moving-average timing on the estate lab's 20 crypto perps, forward only.

The rule. For each coin in estate_shadow.LAB_COINS, a fixed slot of 1/20 of capital: long while the coin's UTC daily close (the close of its
23:00 1-hour bar on Hyperliquid) is above the simple average of its last 50 daily closes, that day included, else cash. Decided at the daily
close and held for the whole next UTC day, from close to close. A switch in or out costs 4.5 bp of the slot (9 bp a round trip, as the lab rules). While long the slot pays
Hyperliquid's hourly funding (a settlement at time T is charged on what was held just before T, so day D's position pays the settlements in
(D, D+1]); cash earns nothing. A coin with fewer than 50 daily closes, or with no bar for the day, is cash. The record starts flat at START.

Control A: the same slots always held from START, net of the same entry cost and funding. Control B: 100 timings with each coin's in/out
sequence shifted round in time by 30+ days (as bayes_band's controls), scored over the same stored days. Verdict at 26 weeks: CANDIDATE only
if the daily Sharpe net of costs and funding is >= 0.75, above control A's and above control B's 95th percentile; otherwise FAILED. CANDIDATE
changes nothing by itself: no stack takes it without the owner's separate decision, recorded in apex/registry.py.

Daily rows go to state/fund/estate/ma50_trend_daily.parquet (and control A's to ma50_trend_hold_daily.parquet) through estate_shadow.keep:
appended once final, never rewritten. Called from estate_shadow.run.
"""
from __future__ import annotations

from pathlib import Path
from typing import Dict, Optional

import numpy as np
import pandas as pd

NAME = "ma50_trend"
CLUSTER = 264
START = pd.Timestamp("2026-11-19")     # registered 2026-11-18, before any forward bar
MA_DAYS = 50
COST_BP = 4.5                          # per switch per coin, in or out: 9 bp a round trip, as the lab rules
WEEKS = 26
SHARPE_BAR = 0.75
DRAWS = 100
MIN_SHIFT = 30                         # days
SEED = 264_000
DAY = pd.Timedelta(days=1)
HOUR = pd.Timedelta(hours=1)


def daily_closes(raw: pd.DataFrame) -> pd.Series:
    """The close of each complete UTC day: the last 1-hour close in the day, for days whose 23:00 bar is in the data."""
    if raw is None or not len(raw):
        return pd.Series(dtype=float)
    c = raw["close"].astype(float).sort_index()
    c = c[~c.index.duplicated(keep="last")]
    last_day_done = (c.index[-1] + HOUR).floor("D")            # days before it have closed
    d = c.groupby(c.index.floor("D")).last()
    return d[d.index < last_day_done]


def signal(closes: pd.Series, n: int = MA_DAYS) -> pd.Series:
    """1 if the day's close is above the n-day simple average of closes up to and including that day, else 0; NaN while fewer than n exist.
    Day t's value uses closes up to t only."""
    ma = closes.rolling(n, min_periods=n).mean()
    s = (closes > ma).astype(float)
    return s.where(ma.notna())


def day_funding(rate: Optional[pd.Series], days: pd.DatetimeIndex) -> pd.Series:
    """Funding a long of 1 pays for being held through each day: the settlements in (D, D+1]."""
    if rate is None or not len(rate):
        return pd.Series(0.0, index=days)
    r = rate.sort_index()
    r.index = pd.DatetimeIndex(r.index)
    owner = (r.index - pd.Timedelta(milliseconds=1)).floor("D")    # the day whose position a settlement charges
    return r.groupby(owner).sum().reindex(days, fill_value=0.0)


def coin_daily(closes: pd.Series, sig: pd.Series, fund: pd.Series, start: pd.Timestamp, cost_bp: float = COST_BP) -> pd.DataFrame:
    """One coin's per-unit book from start: columns pos (held through the day), ret, turn, net. Position on day t is sig at the coin's
    previous close; the book is flat before start."""
    ret = closes.pct_change()
    pos = sig.shift(1).fillna(0.0)
    df = pd.DataFrame({"pos": pos, "ret": ret}).loc[lambda x: x.index >= start]
    if not len(df):
        return pd.DataFrame(columns=["pos", "ret", "turn", "fund", "net"], dtype=float)
    df["ret"] = df["ret"].fillna(0.0)
    df["turn"] = df["pos"].diff().abs().fillna(df["pos"].abs())    # entering on the first day counts as a switch
    df["fund"] = fund.reindex(df.index, fill_value=0.0)
    df["net"] = df["pos"] * df["ret"] - df["pos"] * df["fund"] - df["turn"] * cost_bp * 1e-4
    return df


def _shift(sig: pd.Series, rng: np.random.Generator) -> pd.Series:
    """The coin's defined in/out sequence rolled round by MIN_SHIFT+ days; warm-up days stay undefined."""
    ok = sig.dropna()
    if len(ok) <= 2 * MIN_SHIFT:
        return sig
    k = int(rng.integers(MIN_SHIFT, len(ok) - MIN_SHIFT))
    return pd.Series(np.roll(ok.to_numpy(), k), index=ok.index).reindex(sig.index)


def sharpe(x: pd.Series) -> float:
    from .. import strat_lab as L
    return L.sharpe(x)


def verdict(sharpe_rule: float, sharpe_hold: float, control_p95: float, bar: float = SHARPE_BAR) -> str:
    return "CANDIDATE" if sharpe_rule >= bar and sharpe_rule > sharpe_hold and sharpe_rule > control_p95 else "FAILED"


def score(hrs: Dict[str, pd.DataFrame], now: pd.Timestamp, start: pd.Timestamp = START, weeks_needed: int = WEEKS,
          funding_root: Optional[Path] = None, funding_own: Optional[Path] = None, draws: int = DRAWS, store: Optional[Path] = None,
          hold: Optional[str] = None, slots: Optional[int] = None) -> dict:
    from . import estate_shadow as es
    funding_root = es.HL_FUNDING if funding_root is None else funding_root
    funding_own = es.HOURS_DIR if funding_own is None else funding_own
    n = slots or len(es.LAB_COINS)                                # fixed slots: a missing coin is cash, not leverage on the rest
    weeks = max(0.0, (now - start) / pd.Timedelta(weeks=1))
    r = {"cluster": CLUSTER, "start": str(start.date()), "weeks": round(weeks, 1), "coins": len(hrs), "verdict": "COLLECTING",
         "design": f"long/cash above the {MA_DAYS}-day average of daily closes, 1/{n} a coin, {COST_BP:g} bp a switch + Hyperliquid funding; forward only"}
    if now <= start or not hrs:
        return r
    days = pd.date_range(start.floor("D"), (now - DAY).floor("D"), freq="D")
    closes = {c: daily_closes(raw) for c, raw in hrs.items()}
    sigs = {c: signal(x) for c, x in closes.items()}
    fund_raw = {c: es._hl_funding(c, funding_root, funding_own) for c in hrs}
    fund = {c: day_funding(fund_raw[c], closes[c].index) for c in hrs}

    def book(use: Dict[str, pd.Series]) -> pd.Series:
        tot = pd.Series(0.0, index=days)
        for c in hrs:
            if not len(closes[c]):
                continue
            x = coin_daily(closes[c], use[c], fund[c], start)["net"]
            tot = tot.add(x.reindex(days, fill_value=0.0), fill_value=0.0)
        return tot / n

    fresh = book(sigs)
    hold_fresh = book({c: pd.Series(1.0, index=x.index) for c, x in closes.items()})
    final = min(es.final_from(now, [raw.index[-1] + HOUR for raw in hrs.values() if len(raw)]),
                es.final_from(now, [f.index[-1] for f in fund_raw.values() if len(f)]))
    kept = es.keep(NAME, fresh, final, store, r, hold)
    side = {}
    kept_hold = es.keep(f"{NAME}_hold", hold_fresh, final, store, side, hold)
    kept_hold = kept_hold.reindex(kept.index, fill_value=0.0)
    books = {c: coin_daily(closes[c], sigs[c], fund[c], start) for c in hrs if len(closes[c])}
    books = {c: b[b.index < final] if store is not None and isinstance(b.index, pd.DatetimeIndex) else b for c, b in books.items()}   # an empty book (no day since START yet) has a RangeIndex
    exits = sum(int(((b["pos"].diff() < 0)).sum()) for b in books.values())
    long_now = sorted(c for c, s in sigs.items() if len(s.dropna()) and s.dropna().iloc[-1] == 1.0)
    rng = np.random.default_rng(SEED)
    ctrl = [sharpe(book({c: _shift(s, rng) for c, s in sigs.items()}).reindex(kept.index, fill_value=0.0)) for _ in range(draws)]
    r.update(total_net=round(float(kept.sum()), 5), sharpe=round(sharpe(kept), 2), closed=exits, open=len(long_now), long_now=long_now,
             switches=int(sum(b["turn"].sum() for b in books.values())),
             hold_total_net=round(float(kept_hold.sum()), 5), hold_sharpe=round(sharpe(kept_hold), 2),
             control_p95=round(float(np.percentile(ctrl, 95)), 2) if ctrl else None, controls=len(ctrl),
             funding_through=str(min((f.index[-1] for f in fund_raw.values() if len(f)), default=None)),
             no_funding=sorted(c for c, f in fund_raw.items() if not len(f)))
    if weeks >= weeks_needed:
        r["verdict"] = verdict(r["sharpe"], r["hold_sharpe"], r["control_p95"] if r["control_p95"] is not None else float("inf"))
    return r
