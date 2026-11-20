"""Every Binance USD-M USDT perp ever listed (incl. delisted), daily bars + daily funding, for a
survivorship-free test of the cross-sectional sleeves. Symbol list: data/perp_universe.txt (archive listing).

Cache: data/universe/{SYMBOL}.parquet with columns close, qvol (quote volume, USD), funding (sum per UTC day).
"""
from __future__ import annotations

import io
import urllib.error
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pandas as pd

from .funding import _get

BASE = "https://data.binance.vision/data/futures/um/monthly"


def _zip_csv(url: str):
    """None for a file the archive does not have (404: before the listing or after the delisting). Any other failure raises (data-layer review,
    2026-11-20): a timeout used to read as "not listed that month", and fetch_symbol then cached the short history under the symbol for good, a hole
    nothing could tell from a real one."""
    try:
        raw = _get(url, retries=4)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise
    z = zipfile.ZipFile(io.BytesIO(raw))
    return pd.read_csv(z.open(z.namelist()[0]), header=None)


def _month(sym: str, m: str):
    k = _zip_csv(f"{BASE}/klines/{sym}/1d/{sym}-1d-{m}.zip")
    f = _zip_csv(f"{BASE}/fundingRate/{sym}/{sym}-fundingRate-{m}.zip") if k is not None else None
    return k, f


def fetch_symbol(sym: str, months, cache_dir: str = "data/universe") -> pd.DataFrame | None:
    out = Path(cache_dir) / f"{sym}.parquet"
    if out.exists():
        return pd.read_parquet(out)
    ks, fs = [], []
    for m in months:
        k, f = _month(sym, m)
        if k is not None:
            if not str(k.iloc[0, 0]).lstrip("-").isdigit():  # header row present in newer files
                k = k.iloc[1:]
            ks.append(k)
        if f is not None:
            if not str(f.iloc[0, 0]).isdigit():
                f = f.iloc[1:]
            fs.append(f)
    if not ks:
        out.parent.mkdir(parents=True, exist_ok=True)
        pd.DataFrame(columns=["close", "qvol", "funding"]).to_parquet(out)
        return None
    k = pd.concat(ks)
    t = pd.to_numeric(k[0])
    t = pd.to_datetime(t // 1000 if t.max() > 1e14 else t, unit="ms").dt.floor("D")   # µs timestamps since 2025
    d = pd.DataFrame({"close": pd.to_numeric(k[4]).to_numpy(), "qvol": pd.to_numeric(k[7]).to_numpy()}, index=t.to_numpy())
    d = d[~d.index.duplicated()].sort_index()
    if fs:
        f = pd.concat(fs)
        ft = pd.to_datetime(pd.to_numeric(f[0]), unit="ms")
        fr = pd.Series(pd.to_numeric(f[2]).to_numpy(), index=ft.to_numpy())
        d["funding"] = fr.groupby(fr.index.floor("D")).sum().reindex(d.index)
    else:
        d["funding"] = float("nan")
    out.parent.mkdir(parents=True, exist_ok=True)
    d.to_parquet(out)
    return d


def fetch_all(symbols, start="2022-01", end="2026-09", workers: int = 24):
    months = [p.strftime("%Y-%m") for p in pd.period_range(start, end, freq="M")]
    with ThreadPoolExecutor(workers) as ex:
        return list(ex.map(lambda s: (s, fetch_symbol(s, months)), symbols))
