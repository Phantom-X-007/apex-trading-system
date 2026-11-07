"""Binance perps' resting order book by day, from the public archive's bookDepth files, each sampled file reduced to one row. Used by clusters 205 and 206.

A file is about half a megabyte, so every fifth day is read, which also moves through the weekdays. Files are reduced as they arrive and not kept.

python -m apex.data.depth
"""
from __future__ import annotations

import io
import sys
import urllib.error
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional

import pandas as pd

from .cross import _get, _put

ROOT = Path("data/depth")
URL = "https://data.binance.vision/data/futures/um/daily/bookDepth/{s}/{s}-bookDepth-{d}.zip"
FIRST, LAST, STEP = "2023-01-01", "2026-09-30", 5
THREADS = 8
BOOK_TOP = 100
LEAD = 80      # days, a little over the 15 samples the signal needs


def sample_days(first: str = FIRST, last: str = LAST, step: int = STEP) -> pd.DatetimeIndex:
    return pd.date_range(first, last, freq=f"{step}D")


def reduce_file(raw: bytes) -> Optional[Dict[str, float]]:
    """Median resting dollars at each level through the day. Negative percentages are bids. A file missing a needed level gives nothing."""
    z = zipfile.ZipFile(io.BytesIO(raw))
    d = pd.read_csv(io.BytesIO(z.read(z.namelist()[0])), usecols=["percentage", "notional"])
    m = d.groupby("percentage")["notional"].median()
    need = (-5.0, -1.0, 1.0, 5.0)
    if not all(k in m.index for k in need):
        return None
    bid5, ask5 = float(m[-5.0]), float(m[5.0])
    if bid5 + ask5 <= 0:
        return None
    return {"depth1": float(m[-1.0] + m[1.0]), "depth5": bid5 + ask5, "skew5": (bid5 - ask5) / (bid5 + ask5)}


def coin_rows(coin: str, days: Iterable[pd.Timestamp], get: Callable[[str], bytes] = _get) -> tuple[pd.DataFrame, List[str]]:
    """Rows for the days the file exists. A 404 is a day the coin had no file. Any other failure is returned, so a short history is never read as a real one."""
    rows, failed = {}, []
    for day in days:
        d = day.strftime("%Y-%m-%d")
        try:
            r = reduce_file(get(URL.format(s=coin, d=d)))
        except urllib.error.HTTPError as e:
            if e.code != 404:
                failed.append(d)
            continue
        except (OSError, ValueError, zipfile.BadZipFile):
            failed.append(d)
            continue
        if r:
            rows[day] = r
    return pd.DataFrame.from_dict(rows, orient="index", columns=["depth1", "depth5", "skew5"]).sort_index(), failed


def update_coin(coin: str, days: pd.DatetimeIndex, root: Path = ROOT, get: Callable[[str], bytes] = _get) -> tuple[int, List[str]]:
    """Reads only what the coin's file lacks, so a rerun resumes. Days that gave a 404 are read again, which is a small cost for not recording them."""
    path = root / f"{coin}.parquet"
    old = pd.read_parquet(path) if path.exists() else pd.DataFrame(columns=["depth1", "depth5", "skew5"], dtype=float)
    new, failed = coin_rows(coin, [d for d in days if d not in old.index], get)
    if len(new):
        _put(pd.concat([old, new]).sort_index() if len(old) else new, path)
    return len(new), failed


def wanted_days(elig: pd.DataFrame, days: pd.DatetimeIndex, lead: int = LEAD) -> Dict[str, pd.DatetimeIndex]:
    """For each coin, the sampled days it is on the list or joins it within `lead` days, so its signal is ready when it arrives. Delisted coins are included.
    The list is picked on volume, and the look ahead only decides which files to read: the signal itself never uses a day before it is published."""
    near = elig[::-1].rolling(lead + 1, min_periods=1).max()[::-1].astype(bool).reindex(days)
    return {c: days[near[c].to_numpy()] for c in near.columns if near[c].any()}


def main() -> None:
    from ..broad import eligible, load_universe
    P, Q, _ = load_universe()
    plan = wanted_days(eligible(P, Q, BOOK_TOP)[0], sample_days())
    print(f"{len(plan)} coins, {sum(map(len, plan.values()))} files, about {sum(map(len, plan.values())) * 0.5 / 1024:.0f} GB read and not kept", flush=True)
    if "--plan" in sys.argv[1:]:
        return
    coins = sorted(plan)
    failed: Dict[str, List[str]] = {}
    got = 0
    with ThreadPoolExecutor(THREADS) as ex:
        for i, (coin, (n, bad)) in enumerate(zip(coins, ex.map(lambda c: update_coin(c, plan[c]), coins))):
            got += n
            if bad:
                failed[coin] = bad
            if i % 25 == 0:
                print(f"{i}/{len(coins)} coins, {got} rows", flush=True)
    print(f"done: {got} new rows, {sum(map(len, failed.values()))} failed reads on {len(failed)} coins. Rerun to retry them.", flush=True)
    if failed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
