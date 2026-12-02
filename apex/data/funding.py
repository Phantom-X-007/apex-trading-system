"""Perpetual funding-rate history from external venues, cached to parquet.

  binance      data.binance.vision monthly archives (USD-M perps; 8h, some symbols 4h/1h)
  hyperliquid  api.hyperliquid.xyz/info fundingHistory (hourly, paginated by startTime)

Rates are per funding interval as published (a long pays `rate` × notional when positive).
Bybit and OKX public APIs did not answer from this machine (2026-10-31); add them here when reachable.
"""
from __future__ import annotations

import http.client
import io
import json
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import Iterable

import pandas as pd

from .. import ratelimit

UA ={"User-Agent": "apex-research/1.0"}


TRANSIENT_WAITS_S = (5.0, 15.0, 40.0)   # a 5xx, a timeout or a dropped connection: about a minute of reads, as hl_core_exec.mainnet_mids
TRANSIENT = (urllib.error.URLError, TimeoutError, ConnectionError, http.client.HTTPException)


SHORT_WAIT_S = 10.0           # retry=False: the longest it waits for the shared budget before going ahead


def _get(url: str, data: bytes | None = None, timeout: int = 30, retries: int = 6, priority: str = "research", retry: bool = True) -> bytes:
    """GET, or POST when data is given. A 429 backs off 5, 10, 20 ... s over `retries` reads. A 5xx, a timeout or a reset connection is
    read again after TRANSIENT_WAITS_S: one 502 used to raise at once and, in fund_tick, end the hour's tick. Other 4xx raise at once.
    retry=False (bulk refreshes that keep stored data, such as the estate shadow's): one read, any failure raises at once, and the wait for
    the shared budget is at most SHORT_WAIT_S. A Hyperliquid info request takes its weight from that budget (apex.ratelimit) before each read."""
    headers = dict(UA)
    if data is not None:
        headers["Content-Type"] = "application/json"
    body = None
    if data is not None and "hyperliquid" in url:
        try:
            body = json.loads(data)
        except ValueError:
            body = {}
    bucket = ratelimit.bucket_for(url)
    transient = 0
    retries = retries if retry else 1
    for k in range(retries):
        try:
            if body is not None:
                ratelimit.acquire(ratelimit.info_weight(body), priority, bucket, max_wait=ratelimit.MAX_WAIT_S if retry else SHORT_WAIT_S)
            with urllib.request.urlopen(urllib.request.Request(url, data=data, headers=headers), timeout=timeout) as r:
                raw = r.read()
            if body is not None and body.get("type") in ratelimit.PER_ITEMS:
                try:
                    ratelimit.charge_items(body, json.loads(raw), priority, bucket)
                except ValueError:
                    pass
            return raw
        except urllib.error.HTTPError as e:
            if k == retries - 1 or not (e.code == 429 or e.code >= 500):
                raise
            if e.code == 429:
                time.sleep(5 * 2 ** k)                 # rate-limited: back off 5, 10, 20 ... s
                continue
            if transient >= len(TRANSIENT_WAITS_S):
                raise
            time.sleep(TRANSIENT_WAITS_S[transient])
            transient += 1
        except TRANSIENT:
            if k == retries - 1 or transient >= len(TRANSIENT_WAITS_S):
                raise
            time.sleep(TRANSIENT_WAITS_S[transient])
            transient += 1


def binance_funding(symbol: str, months: Iterable[str], cache_dir: str = "data/funding") -> pd.Series:
    out = Path(cache_dir) / f"binance_{symbol}.parquet"
    if out.exists():
        return pd.read_parquet(out)["rate"]
    parts = []
    incomplete = False
    for m in months:
        url = f"https://data.binance.vision/data/futures/um/monthly/fundingRate/{symbol}/{symbol}-fundingRate-{m}.zip"
        try:
            z = zipfile.ZipFile(io.BytesIO(_get(url)))
        except urllib.error.HTTPError as e:
            if e.code == 404:
                continue                               # symbol not listed that month
            incomplete = True                          # transient HTTP error (e.g. 503/500/429): never cache partial
            continue
        except Exception:
            incomplete = True                          # transient network/IO/zip error: never cache partial
            continue
        df = pd.read_csv(z.open(z.namelist()[0]))
        tcol = "calc_time" if "calc_time" in df.columns else df.columns[0]
        rcol = "last_funding_rate" if "last_funding_rate" in df.columns else df.columns[-1]
        parts.append(pd.Series(df[rcol].astype(float).to_numpy(), index=pd.to_datetime(df[tcol], unit="ms")))
    if not parts:
        return pd.Series(dtype=float, name="rate")
    s = pd.concat(parts).sort_index()
    s = s[~s.index.duplicated()].rename("rate")
    if not incomplete:
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = out.with_suffix(".parquet.tmp")
        s.to_frame().to_parquet(tmp)
        tmp.replace(out)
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
