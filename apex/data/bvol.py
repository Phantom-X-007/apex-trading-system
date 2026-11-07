"""Binance's option-implied volatility index, the last reading of each UTC day: python -m apex.data.bvol

From the public archive, as the live options API does not answer from this connection. Whole days only, written once.
"""
from __future__ import annotations

import io
import urllib.error
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Optional

import pandas as pd

from .cross import _get, _put

URL = "https://data.binance.vision/data/option/daily/BVOLIndex/{s}/{s}-BVOLIndex-{d}.zip"
OUT = Path("data/binance_bvol")
COINS = {"BTC": "BTCBVOLUSDT", "ETH": "ETHBVOLUSDT"}


def day_close(symbol: str, day: pd.Timestamp, get=_get) -> Optional[float]:
    try:
        raw = get(URL.format(s=symbol, d=day.date()))
    except urllib.error.HTTPError:
        return None
    with zipfile.ZipFile(io.BytesIO(raw)) as z, z.open(z.namelist()[0]) as f:
        d = pd.read_csv(f, usecols=["calc_time", "index_value"])
    return float(d.sort_values("calc_time")["index_value"].iloc[-1]) if len(d) else None


def download(start: str = "2023-06-01", end: str = "2026-10-31", root: Path = OUT, workers: int = 8) -> None:
    days = pd.date_range(start, end)
    for coin, sym in COINS.items():
        with ThreadPoolExecutor(workers) as ex:
            got = list(ex.map(lambda d: day_close(sym, d), days))
        s = pd.Series(got, index=days, dtype=float).dropna()
        _put(s.to_frame("iv"), Path(root) / f"{coin}.parquet")
        print(coin, s.index[0].date(), s.index[-1].date(), len(s), flush=True)


if __name__ == "__main__":
    download()
