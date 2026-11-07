"""What protocols earn, and stablecoins per chain: python -m apex.data.fees

From DefiLlama's public API. Daily fees, revenue and revenue paid to token holders, summed by token symbol through CoinGecko's coin list, and each chain's stablecoin supply by its gas token.
A protocol's history can be restated when its adapter changes, and hl_onchain says so. Written once per run, whole files only.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Dict, List, Optional

import pandas as pd

from .cross import _get, _put
from .unlocks import COINS, REFRESH_DAYS, stale

LLAMA = "https://api.llama.fi"
STABLE = "https://stablecoins.llama.fi"
OUT = Path("data/fees")
KINDS = {"fees": "dailyFees", "revenue": "dailyRevenue", "holders": "dailyHoldersRevenue"}
MIN_ALL_TIME = 1e6


def chart_series(rows: List[list]) -> pd.Series:
    """The API's [[seconds, usd], ...] as a daily series. A value that is not a number, which a few adapters give, is dropped."""
    s: Dict[pd.Timestamp, float] = {}
    for r in rows or []:
        try:
            s[pd.Timestamp(int(r[0]), unit="s").floor("D")] = float(r[1])
        except (TypeError, ValueError, IndexError):
            continue
    return pd.Series(s, dtype=float).sort_index()


def protocol_slugs(overview: dict, min_all_time: float = MIN_ALL_TIME) -> List[str]:
    return sorted({p["slug"] for p in overview.get("protocols", []) if p.get("slug") and (p.get("totalAllTime") or 0) >= min_all_time})


def sum_by_symbol(parts: List[tuple]) -> Dict[str, pd.Series]:
    """Each protocol version's (symbol, series). Versions of one token add up, day by day."""
    out: Dict[str, pd.Series] = {}
    for sym, s in parts:
        out[sym] = out[sym].add(s, fill_value=0.0) if sym in out else s
    return out


def stable_series(rows: List[dict]) -> pd.Series:
    s = {}
    for r in rows or []:
        total = (r.get("totalCirculatingUSD") or {}).get("peggedUSD")
        if total is not None:
            s[pd.Timestamp(int(r["date"]), unit="s").floor("D")] = float(total)
    return pd.Series(s, dtype=float).sort_index()


def download(root: Path = OUT, workers: int = 4) -> None:
    symbols = {c["id"]: c["symbol"].upper() for c in json.loads(_get(COINS, timeout=60))}
    for name, kind in KINDS.items():
        overview = json.loads(_get(f"{LLAMA}/overview/fees?excludeTotalDataChart=true&excludeTotalDataChartBreakdown=true&dataType={kind}", timeout=90))
        slugs = protocol_slugs(overview)

        def one(slug: str) -> Optional[tuple]:
            try:
                d = json.loads(_get(f"{LLAMA}/summary/fees/{urllib.parse.quote(slug)}?dataType={kind}", timeout=60))
            except (urllib.error.URLError, TimeoutError, ValueError):
                return None
            sym = symbols.get(str(d.get("gecko_id") or ""))
            s = chart_series(d.get("totalDataChart"))
            return (sym, s) if sym and len(s) else None

        with ThreadPoolExecutor(workers) as ex:
            parts = [x for x in ex.map(one, slugs) if x]
        kept = sum_by_symbol(parts)
        for sym, s in kept.items():
            _put(s.to_frame("usd"), Path(root) / name / f"{sym.replace('/', '_')}.parquet")
        print(name, len(slugs), "protocols,", len(parts), "with a token,", len(kept), "tokens", flush=True)
    chains = json.loads(_get(f"{LLAMA}/v2/chains", timeout=60))
    wanted = {c["name"]: str(c["tokenSymbol"]).upper() for c in chains if c.get("tokenSymbol") and (c.get("tvl") or 0) >= 1e7}

    def chain(item: tuple) -> Optional[tuple]:
        name, sym = item
        try:
            s = stable_series(json.loads(_get(f"{STABLE}/stablecoincharts/{urllib.parse.quote(name)}", timeout=60)))
        except (urllib.error.URLError, TimeoutError, ValueError):
            return None
        return (sym, s) if len(s) else None

    with ThreadPoolExecutor(workers) as ex:
        done = [x for x in ex.map(chain, wanted.items()) if x]
    for sym, s in done:
        _put(s.to_frame("usd"), Path(root) / "chains" / f"{sym.replace('/', '_')}.parquet")
    print("chains", len(done), flush=True)


if __name__ == "__main__":
    download()
