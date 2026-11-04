"""Positioning edges from Binance futures metrics (open interest, long/short ratios, taker flow).

PRE-REGISTERED 2026-10-31, written before the metrics data was downloaded or looked at. One rule each,
all counted as trials together with the apex.edges sweep (7 earlier + 5 here + 2 maker re-tests).
Metrics are lagged one bar (`M.shift(1)`) on top of their in-hour labelling, so nothing uses the bar being
traded. Same P&L engine and costs as apex.edges.run_edge (taker 5 + slippage 2 bp, funding charged).

  oi_crowd      Weekly XS: net new contracts over 7 days (log change in OI value minus log price change).
                Short the third with the most new contracts, long the third with the least.
  ls_contra     Daily XS: all-account long/short ratio, z-scored against the coin's own 30-day history.
                Short the most long-crowded third, long the most short-crowded third.
  top_follow    Daily XS: top-trader POSITION long/short ratio, z-scored the same way. Follow it: long the
                third where top traders lean longest, short the shortest.
  taker_mom     Daily XS: mean log taker buy/sell volume ratio over the last 24 h. Long the most aggressive
                buying third, short the most aggressive selling third.
  flush_follow  Hourly TS: open interest falls > 3 % in the hour AND the price moves > 3 hourly sigma (a
                liquidation flush). Trade WITH the move for 6 hours. Note: chosen after cascade_fade lost
                (cascades continued), so it is data-informed and counted as a trial.
"""
from __future__ import annotations

from pathlib import Path
from typing import Callable, Dict

import numpy as np
import pandas as pd

from .edges import COINS, _at, _norm, _xs_rank

FIELDS = ("oi_usd", "ls_top_acc", "ls_top_pos", "ls_all", "taker_ratio")


def load_metrics(index: pd.DatetimeIndex, cache_dir: str = "data/metrics") -> Dict[str, pd.DataFrame]:
    out = {k: {} for k in FIELDS}
    for c in COINS:
        p = Path(cache_dir) / f"{c}USDT_1h.parquet"
        if not p.exists():
            continue
        d = pd.read_parquet(p)
        for k in FIELDS:
            out[k][c] = d[k]
    return {k: pd.concat(v, axis=1).reindex(index).shift(1) if v else pd.DataFrame(index=index) for k, v in out.items()}


def _z(x: pd.DataFrame, n: int = 24 * 30) -> pd.DataFrame:
    return (x - x.rolling(n, min_periods=n // 3).mean()) / x.rolling(n, min_periods=n // 3).std()


def make_edges(M: Dict[str, pd.DataFrame]) -> Dict[str, Callable]:
    def daily(P):
        return _at(P.index, P.index.hour == 0)

    def weekly(P):
        return _at(P.index, (P.index.dayofweek == 0) & (P.index.hour == 0))

    def oi_crowd(P, V, F, hvol):
        oi = M["oi_usd"].reindex(columns=P.columns)
        new = np.log(oi / oi.shift(24 * 7)) - np.log(P.shift(1) / P.shift(1 + 24 * 7))
        return _xs_rank(-new, hvol).where(weekly(P), np.nan).ffill()

    def ls_contra(P, V, F, hvol):
        z = _z(np.log(M["ls_all"].reindex(columns=P.columns)))
        return _xs_rank(-z, hvol).where(daily(P), np.nan).ffill()

    def top_follow(P, V, F, hvol):
        z = _z(np.log(M["ls_top_pos"].reindex(columns=P.columns)))
        return _xs_rank(z, hvol).where(daily(P), np.nan).ffill()

    def taker_mom(P, V, F, hvol):
        t = np.log(M["taker_ratio"].reindex(columns=P.columns)).rolling(24, min_periods=18).mean()
        return _xs_rank(t, hvol).where(daily(P), np.nan).ffill()

    def flush_follow(P, V, F, hvol):
        oi = M["oi_usd"].reindex(columns=P.columns)
        doi = np.log(oi / oi.shift(1))                   # OI change in the hour before bar t (already lagged)
        r = np.log(P).diff()
        # the OI drop is in the metric lagged one bar, so the flush is the PREVIOUS bar's move
        trig = (doi < np.log(0.97)) & ((r.shift(1) / hvol.shift(1)).abs() > 3)
        sig = np.sign(r.shift(1)).where(trig)
        w = sig.ffill(limit=5).fillna(0.0)
        return _norm(w / hvol, hvol)

    return {"oi_crowd": oi_crowd, "ls_contra": ls_contra, "top_follow": top_follow, "taker_mom": taker_mom,
            "flush_follow": flush_follow}
