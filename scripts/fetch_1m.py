"""Download Binance USD-M perp 1-minute klines (with taker-buy volume) from data.binance.vision.

Saves data/m1/<COIN>.parquet with columns open, high, low, close, qvol (quote volume), tbq (taker-buy quote
volume), n (trade count), float32, one row per minute. Zips are deleted after parsing (disk is tight).
Usage: python scripts/fetch_1m.py [COIN ...]
"""
import io
import sys
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "data" / "m1"
COINS = ["BTC", "ETH", "SOL", "XRP", "DOGE", "BNB", "AVAX", "LINK", "SUI", "ADA"]
MONTHS = [str(p) for p in pd.period_range("2024-01", "2026-09", freq="M")]
HOST = "https://data.binance.vision/data/futures/um/monthly/klines"


def month(sym: str, m: str):
    url = f"{HOST}/{sym}/1m/{sym}-1m-{m}.zip"
    for attempt in range(4):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "apex/1.0"}), timeout=120) as r:
                blob = r.read()
            break
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            time.sleep(5 * (attempt + 1))
        except OSError:
            time.sleep(5 * (attempt + 1))
    else:
        raise RuntimeError(f"failed {url}")
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        raw = pd.read_csv(io.BytesIO(z.read(z.namelist()[0])), header=None, usecols=[0, 1, 2, 3, 4, 7, 8, 10])
    raw = raw[pd.to_numeric(raw[0], errors="coerce").notna()].astype(float)
    t = raw.pop(0).astype("int64")
    raw.index = pd.to_datetime(t, unit="us" if t.iloc[0] > 1e14 else "ms")
    raw.columns = ["open", "high", "low", "close", "qvol", "n", "tbq"]
    return raw.astype(np.float32)


def main(coins):
    OUT.mkdir(parents=True, exist_ok=True)
    for c in coins:
        dst = OUT / f"{c}.parquet"
        if dst.exists():
            print(c, "exists", flush=True)
            continue
        parts = []
        for m in MONTHS:
            d = month(f"{c}USDT", m)
            if d is not None:
                parts.append(d)
        df = pd.concat(parts).sort_index()
        df = df[~df.index.duplicated()]
        df.to_parquet(dst)
        print(c, len(df), df.index[0], df.index[-1], f"{dst.stat().st_size / 1e6:.0f} MB", flush=True)


if __name__ == "__main__":
    main(sys.argv[1:] or COINS)
