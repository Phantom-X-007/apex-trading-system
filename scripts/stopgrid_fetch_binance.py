"""Download Binance USD-M futures aggTrades day files for the stop-grid study (public archive only).

Research data fetch, read-only on markets: data.binance.vision daily zips, no keys, no API trading routes.
Each zip is checked against Binance's published .CHECKSUM (sha256), converted to a compact parquet
(ts_ms int64 exchange transact time, px float64, qty float64, buyer_maker bool) and the zip is removed.
Output: <dst>/<SYMBOL>/<YYYY-MM-DD>.parquet (dst defaults to the worktree's gitignored data/stopgrid/binance).
Polite: one file at a time with a pause between requests; an existing parquet is never fetched again.

    python scripts/stopgrid_fetch_binance.py --symbols BTCUSDT ETHUSDT --start 2026-11-05 --end 2026-11-24 \
        --extra 2026-02-05 2026-02-06 2026-08-19 2026-08-15 2026-01-10 2026-10-03
"""
from __future__ import annotations

import argparse
import hashlib
import io
import sys
import time
import urllib.request
import zipfile
from datetime import date, timedelta
from pathlib import Path
from typing import Callable, Iterable, List

import numpy as np
import pandas as pd

BASE = "https://data.binance.vision/data/futures/um/daily/aggTrades"
ROOT = Path(__file__).resolve().parents[1]
UA = {"User-Agent": "apex-research-stopgrid/1.0"}


def _get(url: str, timeout: float = 120.0) -> bytes:
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 (fixed https host)
        return r.read()


def day_range(start: str, end: str) -> List[str]:
    d0, d1 = date.fromisoformat(start), date.fromisoformat(end)
    out = []
    while d0 <= d1:
        out.append(d0.isoformat())
        d0 += timedelta(days=1)
    return out


def parse_aggtrades_csv(raw: bytes) -> pd.DataFrame:
    """aggTrades csv -> ts_ms, px, qty, buyer_maker. Handles files with and without a header row and
    microsecond timestamps (ts > 1e14 is divided by 1000)."""
    first = raw[:200].split(b"\n", 1)[0]
    has_header = not first[:1].isdigit()
    df = pd.read_csv(io.BytesIO(raw), header=0 if has_header else None)
    df.columns = ["agg_id", "price", "qty", "first_id", "last_id", "ts", "buyer_maker"][: len(df.columns)]
    ts = df["ts"].to_numpy(dtype=np.int64)
    if len(ts) and ts.max() > 10**14:
        ts = ts // 1000
    bm = df["buyer_maker"]
    if bm.dtype != bool:
        bm = bm.astype(str).str.lower().eq("true")
    out = pd.DataFrame({"ts_ms": ts, "px": df["price"].to_numpy(dtype=np.float64),
                        "qty": df["qty"].to_numpy(dtype=np.float64), "buyer_maker": bm.to_numpy(dtype=bool)})
    out = out.sort_values("ts_ms", kind="mergesort").reset_index(drop=True)
    return out


def fetch_day(symbol: str, day: str, dst: Path, get: Callable[[str], bytes] = _get) -> str:
    out = dst / symbol / f"{day}.parquet"
    if out.exists():
        return "cached"
    name = f"{symbol}-aggTrades-{day}.zip"
    url = f"{BASE}/{symbol}/{name}"
    raw = get(url)
    chk = get(url + ".CHECKSUM").decode().split()[0].strip().lower()
    got = hashlib.sha256(raw).hexdigest()
    if got != chk:
        raise ValueError(f"checksum mismatch {name}: {got} != {chk}")
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        inner = [n for n in z.namelist() if n.endswith(".csv")]
        if len(inner) != 1:
            raise ValueError(f"unexpected zip contents {z.namelist()}")
        df = parse_aggtrades_csv(z.read(inner[0]))
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".tmp")
    df.to_parquet(tmp, index=False)
    tmp.replace(out)
    return f"ok rows={len(df)} MB={len(raw) / 1e6:.1f}"


def main(argv: Iterable[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--symbols", nargs="+", default=["BTCUSDT", "ETHUSDT"])
    ap.add_argument("--start", default="2026-11-05")
    ap.add_argument("--end", default="2026-11-24")
    ap.add_argument("--extra", nargs="*", default=[])
    ap.add_argument("--dst", default=str(ROOT / "data" / "stopgrid" / "binance"))
    ap.add_argument("--pause", type=float, default=1.0)
    a = ap.parse_args(list(argv) if argv is not None else None)
    days = sorted(set(day_range(a.start, a.end)) | set(a.extra))
    dst = Path(a.dst)
    bad = 0
    for sym in a.symbols:
        for d in days:
            try:
                msg = fetch_day(sym, d, dst)
            except Exception as e:  # report and continue; a missing day is reported as coverage, not hidden
                msg = f"FAIL {type(e).__name__}: {e}"
                bad += 1
            print(f"{sym} {d} {msg}", flush=True)
            if not msg == "cached":
                time.sleep(a.pause)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
