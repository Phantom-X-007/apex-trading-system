"""Binance perpetuals' hourly bars from the public archive, each UTC day reduced to a row of features: who traded, on which side and at what hour. Used by clusters 182 to 189. BTC and ETH keep their hourly closes too.

python -m apex.data.hourly
"""
from __future__ import annotations

import io
import urllib.error
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable, Iterable, List

import numpy as np
import pandas as pd

from .cross import _get, _put

ROOT = Path("data/hourly")
FEATURES = ROOT / "features"
HOURS = ROOT / "hours"
URL = "https://data.binance.vision/data/futures/um/monthly/klines/{s}/1h/{s}-1h-{m}.zip"
FIRST, LAST = "2022-01", "2026-09"
LONG_FIRST = "2020-01"
KEEP_HOURS = ("BTCUSDT", "ETHUSDT")
US_HOURS = range(13, 21)                    # 13:00 to 21:00 UTC, fixed through the year
NAMES = ["open_time", "open", "high", "low", "close", "volume", "close_time", "quote_volume", "count", "taker_buy_volume", "taker_buy_quote_volume", "ignore"]
THREADS = 8


def parse_zip(raw: bytes) -> pd.DataFrame:
    """Older monthly files have no header line, and the newest could carry microseconds."""
    z = zipfile.ZipFile(io.BytesIO(raw))
    text = z.read(z.namelist()[0])
    bare = text[:1].isdigit()
    d = pd.read_csv(io.BytesIO(text), header=None if bare else 0, names=NAMES if bare else None)
    t = pd.to_numeric(d["open_time"])
    t = t.where(t < 1e14, t / 1000)
    d.index = pd.to_datetime(t, unit="ms")
    d.index.name = None
    return d[["close", "quote_volume", "count", "taker_buy_quote_volume"]].astype(float)


def hourly_bars(symbol: str, first: str = FIRST, last: str = LAST, get: Callable = _get) -> pd.DataFrame:
    out: List[pd.DataFrame] = []
    for m in pd.period_range(first, last, freq="M"):
        try:
            out.append(parse_zip(get(URL.format(s=symbol, m=str(m)))))
        except urllib.error.HTTPError as e:
            if e.code != 404:               # a month before the listing or after the delisting
                raise
    if not out:
        return pd.DataFrame(columns=["close", "quote_volume", "count", "taker_buy_quote_volume"])
    d = pd.concat(out).sort_index()
    return d[~d.index.duplicated(keep="last")]


def daily_features(h: pd.DataFrame) -> pd.DataFrame:
    """A row per UTC day. An hour's return runs from the last close before it, so a day's first return starts at the previous day's last close.
    A bar is labelled by its open. A return whose previous bar is not the hour before is NaN (2026-11-20): across a missing hour the diff gave the
    whole move to the hour after the hole and counted it as one hour."""
    r = np.log(h["close"].where(h["close"] > 0)).diff()
    r = r.where(h.index.to_series().diff() == pd.Timedelta(hours=1))
    day = h.index.floor("D")
    us = pd.Series(h.index.hour.isin(US_HOURS), index=h.index)
    x = pd.DataFrame({
        "ret": r, "ret_us": r.where(us, 0.0), "up": (r > 0).astype(float), "down": (r < 0).astype(float), "n": r.notna().astype(float),
        "m2": r ** 2, "m3": r ** 3, "qvol": h["quote_volume"], "qvol_us": h["quote_volume"].where(us, 0.0),
        "trades": h["count"], "taker": h["taker_buy_quote_volume"]}, index=h.index)
    return x.groupby(day).sum(min_count=1)


def download(symbols: Iterable[str], get: Callable = _get, threads: int = THREADS) -> dict:
    """Skips a coin already done, so a stopped run carries on."""
    FEATURES.mkdir(parents=True, exist_ok=True)
    HOURS.mkdir(parents=True, exist_ok=True)

    def one(s: str) -> str:
        p = FEATURES / f"{s}.parquet"
        if p.exists():
            return "kept"
        h = hourly_bars(s, LONG_FIRST if s in KEEP_HOURS else FIRST, LAST, get)
        if h.empty:
            return "none"
        _put(daily_features(h), p)
        if s in KEEP_HOURS:
            _put(h[["close"]], HOURS / f"{s}.parquet")
        return "done"

    names = sorted(set(symbols))
    tally: dict = {}
    with ThreadPoolExecutor(threads) as ex:
        for i, x in enumerate(ex.map(one, names)):
            tally[x] = tally.get(x, 0) + 1
            if i % 50 == 0:
                print(i, "of", len(names), tally, flush=True)
    print("finished", tally, flush=True)
    return tally


def symbols() -> List[str]:
    """Every perp ever among the 100 most liquid on the list, every coin of this venue with a Binance perp, and BTC and ETH."""
    from ..broad import eligible, load_universe
    from ..hl_angles import HL_HOLD
    from ..hl_search3 import extended_panel
    P, Q, _ = load_universe()
    mask = eligible(P, Q, 100)[0]
    out = set(mask.columns[mask.any()]) | set(KEEP_HOURS)
    for c in extended_panel(HL_HOLD[1])["P"].columns:
        n = f"1000{c[1:]}USDT" if c.startswith("k") else f"{c}USDT"
        if n in P.columns:
            out.add(n)
    return sorted(out)


if __name__ == "__main__":
    download(symbols())
