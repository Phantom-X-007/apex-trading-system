"""Public data for the cross-venue tests: python -m apex.data.cross spot|tradfi|tvl|stable|all

Binance spot daily candles, Binance listed TradFi perps' hourly candles from the archive, DefiLlama TVL by token and stablecoin supply.
Reads public endpoints only. Written to a temporary file then moved, so a stopped download never leaves half a file.
"""
from __future__ import annotations

import argparse
import io
import json
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Dict, List, Optional

import pandas as pd

SPOT = "https://api.binance.com/api/v3"
ARCHIVE = "https://data.binance.vision/data/futures/um/monthly/klines"
LLAMA = "https://api.llama.fi"
STABLE = "https://stablecoins.llama.fi/stablecoincharts/all"
START_MS = int(pd.Timestamp("2021-06-01", tz="UTC").timestamp() * 1000)
SPOT_DIR, TRADFI_DIR, TVL_DIR, STABLE_FILE = Path("data/binance_spot"), Path("data/binance_tradfi"), Path("data/llama/tvl"), Path("data/llama/stable.parquet")
# Binance symbol to the same market on xyz. Only these two names differ or need saying. Same underlying, by name, confirmed by the price check in hl_cross
TRADFI: Dict[str, str] = {"XAU": "GOLD", "XAG": "SILVER", "XPT": "PLATINUM", "CL": "CL", "BZ": "BRENTOIL", "NATGAS": "NATGAS", "COPPER": "COPPER", "SPY": "SP500", "QQQ": "XYZ100", "NVDA": "NVDA", "TSLA": "TSLA", "MSTR": "MSTR", "COIN": "COIN", "AAPL": "AAPL", "AMZN": "AMZN", "GOOGL": "GOOGL", "META": "META", "MSFT": "MSFT", "HOOD": "HOOD", "INTC": "INTC", "PLTR": "PLTR", "TSM": "TSM", "CRCL": "CRCL"}


def _get(url: str, tries: int = 4, timeout: float = 30.0) -> bytes:
    for i in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "apex-research"}), timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise
            if i == tries - 1:
                raise
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if i == tries - 1:
                raise
        time.sleep(2 ** i)
    raise RuntimeError(url)


def _put(d: pd.DataFrame, p: Path) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    d.to_parquet(tmp)
    tmp.replace(p)


def spot_candles(symbol: str, get=_get) -> pd.DataFrame:
    rows, start = [], START_MS
    while True:
        k = json.loads(get(f"{SPOT}/klines?symbol={urllib.parse.quote(symbol)}&interval=1d&limit=1000&startTime={start}"))
        rows += k
        if len(k) < 1000:
            break
        start = k[-1][0] + 86_400_000
    if not rows:
        return pd.DataFrame(columns=["close", "high", "qvol"], dtype=float)
    d = pd.DataFrame(rows).iloc[:, [0, 2, 4, 7]]
    d.columns = ["t", "high", "close", "qvol"]
    d.index = pd.to_datetime(d.pop("t"), unit="ms")
    return d.astype(float)


def spot_symbols(get=_get) -> List[str]:
    info = json.loads(get(f"{SPOT}/exchangeInfo"))
    return sorted(s["symbol"] for s in info["symbols"] if s["quoteAsset"] == "USDT")     # every status, so a halted or delisted pair is kept


def download_spot(root: Path = SPOT_DIR, workers: int = 6) -> None:
    syms = spot_symbols()
    print(len(syms), "spot USDT pairs", flush=True)

    def one(s: str) -> None:
        p = Path(root) / f"{s}.parquet"
        if not p.exists():
            _put(spot_candles(s), p)

    with ThreadPoolExecutor(workers) as ex:
        list(ex.map(one, syms))
    print("spot done", flush=True)


def archive_month(symbol: str, month: str, interval: str = "1h", get=_get) -> pd.DataFrame:
    url = f"{ARCHIVE}/{symbol}/{interval}/{symbol}-{interval}-{month}.zip"
    try:
        raw = get(url)
    except urllib.error.HTTPError:
        return pd.DataFrame()
    with zipfile.ZipFile(io.BytesIO(raw)) as z, z.open(z.namelist()[0]) as f:
        d = pd.read_csv(f, header=None, usecols=[0, 4, 7], dtype=str)
    d = d[pd.to_numeric(d[0], errors="coerce").notna()]              # newer files carry a header row
    out = pd.DataFrame({"close": d[4].astype(float).values, "qvol": d[7].astype(float).values}, index=pd.to_datetime(d[0].astype("int64").values, unit="ms"))
    return out


def download_tradfi(root: Path = TRADFI_DIR, months: Optional[List[str]] = None) -> None:
    months = months or [str(p) for p in pd.period_range("2025-12", pd.Timestamp.now().to_period("M") - 1, freq="M")]
    for b in TRADFI:
        s = f"{b}USDT"
        parts = [archive_month(s, m) for m in months]
        parts = [p for p in parts if len(p)]
        if parts:
            _put(pd.concat(parts).sort_index(), Path(root) / f"{s}.parquet")
        print(s, sum(map(len, parts)), "hours", flush=True)


def download_tvl(root: Path = TVL_DIR, workers: int = 4, min_tvl: float = 5e6) -> None:
    """One series per token symbol: the sum of its protocols. The symbol map is today's, so a token that changed hands or name may be wrong, and hl_cross says so."""
    protos = json.loads(_get(f"{LLAMA}/protocols", timeout=90))
    use = [p for p in protos if p.get("symbol") not in (None, "-", "") and (p.get("tvl") or 0) >= min_tvl and p.get("category") != "CEX"]
    print(len(use), "protocols with a token", flush=True)

    def one(p: dict):
        try:
            d = json.loads(_get(f"{LLAMA}/protocol/{urllib.parse.quote(p['slug'])}", timeout=60))
            s = pd.Series({pd.Timestamp(x["date"], unit="s").floor("D"): x["totalLiquidityUSD"] for x in d.get("tvl", [])}, dtype=float)
            return p["symbol"].upper(), s[~s.index.duplicated(keep="last")]
        except (urllib.error.URLError, TimeoutError, ValueError, KeyError) as e:
            print("skip", p.get("slug"), type(e).__name__, flush=True)
            return None

    got: Dict[str, List[pd.Series]] = {}
    with ThreadPoolExecutor(workers) as ex:
        for x in ex.map(one, use):
            if x and len(x[1]):
                got.setdefault(x[0], []).append(x[1])
    for sym, parts in got.items():
        _put(pd.concat(parts, axis=1).sum(axis=1, min_count=1).sort_index().to_frame("tvl"), Path(root) / f"{sym.replace('/', '_')}.parquet")
    print(len(got), "tokens", flush=True)


def download_stable(path: Path = STABLE_FILE) -> None:
    rows = json.loads(_get(STABLE, timeout=60))
    s = pd.Series({pd.Timestamp(int(x["date"]), unit="s").floor("D"): x["totalCirculatingUSD"]["peggedUSD"] for x in rows}, dtype=float)
    _put(s.to_frame("supply"), path)
    print("stablecoin supply", s.index[0].date(), s.index[-1].date(), flush=True)


if __name__ == "__main__":
    a = argparse.ArgumentParser(description=__doc__)
    a.add_argument("what", choices=["spot", "tradfi", "tvl", "stable", "all"])
    x = a.parse_args()
    for name, fn in (("spot", download_spot), ("tradfi", download_tradfi), ("tvl", download_tvl), ("stable", download_stable)):
        if x.what in (name, "all"):
            fn()
