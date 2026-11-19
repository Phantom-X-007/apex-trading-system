"""Daily open, high, low, close and volume for every Binance USD-M perp in data/perp_universe.txt (delisted included), for the formulaic
factor libraries (apex/factor_zoo.py), which need more than data/universe's close, quote volume and funding.

python -m apex.data.perp_ohlcv          downloads what is missing into data/universe_ohlcv/{SYMBOL}.parquet (from data.binance.vision)

Columns: open, high, low, close, volume (base units), qvol (quote volume, USD), trades. Same months and archive as apex/data/perp_universe.py.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Iterable, Optional

import pandas as pd

from .perp_universe import BASE, _zip_csv

CACHE = Path("data/universe_ohlcv")
SYMBOLS = Path("data/perp_universe.txt")


def parse_klines(k: pd.DataFrame) -> pd.DataFrame:
    """Binance's kline CSV (open time, open, high, low, close, volume, close time, quote volume, trades, ...) to a daily frame."""
    if not str(k.iloc[0, 0]).lstrip("-").isdigit():           # newer files carry a header row
        k = k.iloc[1:]
    t = pd.to_numeric(k[0])
    t = pd.to_datetime(t // 1000 if t.max() > 1e14 else t, unit="ms").dt.floor("D")   # microseconds since 2025
    d = pd.DataFrame({c: pd.to_numeric(k[i]).to_numpy() for c, i in (("open", 1), ("high", 2), ("low", 3), ("close", 4), ("volume", 5),
                                                                     ("qvol", 7), ("trades", 8))}, index=t.to_numpy())
    return d[~d.index.duplicated()].sort_index()


def fetch_symbol(sym: str, months: Iterable[str], cache: Path = CACHE) -> Optional[pd.DataFrame]:
    out = Path(cache) / f"{sym}.parquet"
    if out.exists():
        return pd.read_parquet(out)
    parts = [k for k in (_zip_csv(f"{BASE}/klines/{sym}/1d/{sym}-1d-{m}.zip") for m in months) if k is not None]
    out.parent.mkdir(parents=True, exist_ok=True)
    if not parts:
        pd.DataFrame(columns=["open", "high", "low", "close", "volume", "qvol", "trades"]).to_parquet(out)
        return None
    d = pd.concat([parse_klines(k) for k in parts])
    d = d[~d.index.duplicated()].sort_index()
    d.to_parquet(out)
    return d


def fetch_all(symbols: Iterable[str], start: str = "2022-01", end: Optional[str] = None, workers: int = 16) -> int:
    end = end or (pd.Timestamp.now(tz="UTC") - pd.offsets.MonthBegin(1)).strftime("%Y-%m")   # the archive publishes whole months
    months = [p.strftime("%Y-%m") for p in pd.period_range(start, end, freq="M")]
    with ThreadPoolExecutor(workers) as ex:
        return sum(1 for d in ex.map(lambda s: fetch_symbol(s, months), symbols) if d is not None)


def main() -> int:
    syms = [s.strip() for s in SYMBOLS.read_text(encoding="utf-8").split() if s.strip()]
    n = fetch_all(syms)
    print(f"{n} of {len(syms)} symbols with daily bars in {CACHE}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
