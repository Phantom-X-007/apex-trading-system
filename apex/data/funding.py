"""Perpetual funding-rate history from external venues, cached to parquet.

  binance      data.binance.vision monthly archives (USD-M perps; 8h, some symbols 4h/1h)
  hyperliquid  api.hyperliquid.xyz/info fundingHistory (hourly, paginated by startTime)

Rates are per funding interval as published (a long pays `rate` × notional when positive).
Bybit and OKX public APIs did not answer from this machine (2026-10-31); add them here when reachable.
"""
from __future__ import annotations

import io
import json
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import Iterable

import pandas as pd

UA = {"User-Agent": "apex-research/1.0"}


def _get(url: str, data: bytes | None = None, timeout: int = 30, retries: int = 6) -> bytes:
    headers = dict(UA)
    if data is not None:
        headers["Content-Type"] = "application/json"
    for k in range(retries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, data=data, headers=headers), timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code != 429 or k == retries - 1:
                raise
            time.sleep(5 * 2 ** k)                     # rate-limited: back off 5, 10, 20 ... s


def binance_funding(symbol: str, months: Iterable[str], cache_dir: str = "data/funding") -> pd.Series:
    out = Path(cache_dir) / f"binance_{symbol}.parquet"
    if out.exists():
        return pd.read_parquet(out)["rate"]
    parts = []
    for m in months:
        url = f"https://data.binance.vision/data/futures/um/monthly/fundingRate/{symbol}/{symbol}-fundingRate-{m}.zip"
        try:
            z = zipfile.ZipFile(io.BytesIO(_get(url)))
        except Exception:
            continue                                   # symbol not listed that month
        df = pd.read_csv(z.open(z.namelist()[0]))
        tcol = "calc_time" if "calc_time" in df.columns else df.columns[0]
        rcol = "last_funding_rate" if "last_funding_rate" in df.columns else df.columns[-1]
        parts.append(pd.Series(df[rcol].astype(float).to_numpy(), index=pd.to_datetime(df[tcol], unit="ms")))
    if not parts:
        return pd.Series(dtype=float, name="rate")
    s = pd.concat(parts).sort_index()
    s = s[~s.index.duplicated()].rename("rate")
    out.parent.mkdir(parents=True, exist_ok=True)
    s.to_frame().to_parquet(out)
    return s


def hyperliquid_funding(coin: str, start: str, end: str, cache_dir: str = "data/funding") -> pd.Series:
    out = Path(cache_dir) / f"hyperliquid_{coin}.parquet"
    if out.exists():
        return pd.read_parquet(out)["rate"]
    t = int(pd.Timestamp(start).timestamp() * 1000)
    t_end = int(pd.Timestamp(end).timestamp() * 1000)
    rows = []
    while t < t_end:
        body = json.dumps({"type": "fundingHistory", "coin": coin, "startTime": t, "endTime": t_end}).encode()
        batch = json.loads(_get("https://api.hyperliquid.xyz/info", body))
        if not batch:
            break
        rows += batch
        nt = batch[-1]["time"] + 1
        if nt <= t:
            break
        t = nt
        time.sleep(1.0)                                # stay well inside the public rate limit
    if not rows:
        return pd.Series(dtype=float, name="rate")
    s = pd.Series([float(r["fundingRate"]) for r in rows], index=pd.to_datetime([r["time"] for r in rows], unit="ms"))
    s = s[~s.index.duplicated()].sort_index().rename("rate")
    out.parent.mkdir(parents=True, exist_ok=True)
    s.to_frame().to_parquet(out)
    return s


def daily_funding(s: pd.Series) -> pd.Series:
    """Sum of funding paid per UTC day (a long pays this fraction of notional)."""
    return s.resample("1D").sum(min_count=1)
