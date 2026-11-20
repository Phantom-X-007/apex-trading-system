"""Binance USD-M futures positioning metrics (data.binance.vision daily `metrics` archives), cached hourly.

Each 5-minute row: open interest (contracts and USD), top-trader long/short ratios (accounts, positions),
all-account long/short ratio, taker buy/sell volume ratio. Cached per coin as hourly parquet:
  oi_usd       last open-interest value in the hour
  ls_top_acc   last top-trader account long/short ratio
  ls_top_pos   last top-trader position long/short ratio
  ls_all       last all-account long/short ratio
  taker_ratio  mean taker buy/sell volume ratio over the hour
Rows are labelled by the hour they fall in (snapshot times are within that hour), so the value labelled t is
known at bar t's close. Edges still lag it one bar to be safe.
"""
from __future__ import annotations

import io
import urllib.error
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pandas as pd

from apex.data.funding import _get

COLS = {"sum_open_interest_value": "oi_usd", "count_toptrader_long_short_ratio": "ls_top_acc",
        "sum_toptrader_long_short_ratio": "ls_top_pos", "count_long_short_ratio": "ls_all",
        "sum_taker_long_short_vol_ratio": "taker_ratio"}


def _day(symbol: str, day: str):
    url = f"https://data.binance.vision/data/futures/um/daily/metrics/{symbol}/{symbol}-metrics-{day}.zip"
    try:
        raw = _get(url)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None                                # not listed that day: the archive has no file
        raise                                          # any other failure is not an absent day (2026-11-20: it was cached as one for good)
    z = zipfile.ZipFile(io.BytesIO(raw))
    return pd.read_csv(z.open(z.namelist()[0]))


def binance_metrics(symbol: str, start: str, end: str, cache_dir: str = "data/metrics", workers: int = 12) -> pd.DataFrame:
    out = Path(cache_dir) / f"{symbol}_1h.parquet"
    if out.exists():
        return pd.read_parquet(out)
    days = [d.strftime("%Y-%m-%d") for d in pd.date_range(start, end, freq="D")]
    with ThreadPoolExecutor(workers) as ex:
        parts = [p for p in ex.map(lambda d: _day(symbol, d), days) if p is not None and len(p)]
    if not parts:
        return pd.DataFrame(columns=list(COLS.values()))
    df = pd.concat(parts, ignore_index=True)
    df.index = pd.to_datetime(df["create_time"])
    df = df[list(COLS)].rename(columns=COLS).apply(pd.to_numeric, errors="coerce").sort_index()
    df = df[~df.index.duplicated()]
    g = df.groupby(df.index.floor("h"))
    h = g.last()
    h["taker_ratio"] = g["taker_ratio"].mean()
    out.parent.mkdir(parents=True, exist_ok=True)
    h.to_parquet(out)
    return h
