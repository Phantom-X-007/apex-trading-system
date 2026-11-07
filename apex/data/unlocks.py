"""Token unlock schedules: python -m apex.data.unlocks

From DefiLlama's public emissions dataset, one daily series of tokens unlocked per coin, by symbol through CoinGecko's public coin list.
These are the schedules as published today. A schedule changed later is shown as the later version, and hl_size says so.
"""
from __future__ import annotations

import json
import time
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Dict, Optional, Tuple

import pandas as pd

from .cross import _get, _put

BASE = "https://defillama-datasets.llama.fi/emissions"
COINS = "https://api.coingecko.com/api/v3/coins/list"
OUT = Path("data/unlocks")
REFRESH_DAYS = 7


def unlocked_series(doc: dict) -> pd.Series:
    """Tokens unlocked by day, summed across the allocations in the documented schedule. Burns are left out, as a token's supply is what matters to a seller."""
    data = (doc.get("documentedData") or {}).get("data") or (doc.get("data") or [])
    treasury = set((doc.get("categories") or {}).get("noncirculating") or [])     # held back by the project: it does not reach a seller when it "unlocks"
    parts = []
    for part in data:
        rows = part.get("data") or []
        if rows and part.get("label") not in treasury:
            s = pd.Series({pd.Timestamp(int(r["timestamp"]), unit="s").floor("D"): float(r.get("unlocked") or 0.0) for r in rows})
            parts.append(s[~s.index.duplicated(keep="last")].sort_index())
    if not parts:
        return pd.Series(dtype=float)
    idx = parts[0].index
    for s in parts[1:]:
        idx = idx.union(s.index)
    return sum(s.reindex(idx).ffill().fillna(0.0) for s in parts)


def insider_series(doc: dict) -> pd.Series:
    """Only what goes to the team, advisors and private investors, the holders with a cost near zero and a reason to sell. Empty if the schedule does not say which those are."""
    cats = doc.get("categories") or {}
    labels = set(cats.get("insiders") or []) | set(cats.get("privateSale") or [])
    data = [p for p in ((doc.get("documentedData") or {}).get("data") or []) if p.get("label") in labels]
    return unlocked_series({"documentedData": {"data": data}}) if data else pd.Series(dtype=float)


def gecko_id(doc: dict) -> Optional[str]:
    m = doc.get("metadata") or {}
    t = str(m.get("token") or "")
    if t.startswith("coingecko:"):
        return t.split(":", 1)[1]
    g = doc.get("gecko_id") or m.get("gecko_id")
    return str(g) if g else None


def symbol_of(doc: dict, name: str, symbols: Dict[str, str]) -> Optional[str]:
    """By the schedule's own CoinGecko id, or by its name, which is usually the same id."""
    return symbols.get(gecko_id(doc) or "") or symbols.get(name)


def download(root: Path = OUT, workers: int = 4) -> None:
    names = json.loads(_get(f"{BASE}ProtocolsList", timeout=60))
    symbols: Dict[str, str] = {c["id"]: c["symbol"].upper() for c in json.loads(_get(COINS, timeout=60))}
    print(len(names), "schedules,", len(symbols), "coins", flush=True)
    kept, skipped = {}, []

    def one(name: str) -> None:
        try:
            doc = json.loads(_get(f"{BASE}/{name}", timeout=90))
        except (urllib.error.URLError, TimeoutError, ValueError) as e:
            skipped.append(f"{name}:{type(e).__name__}")
            return
        time.sleep(0.2)
        s, sym = unlocked_series(doc), symbol_of(doc, name, symbols)
        if not sym or s.empty:
            skipped.append(name)
            return
        if sym in kept and kept[sym] >= float(s.iloc[-1]):   # two schedules for one symbol: the larger one is the token's
            return
        kept[sym] = float(s.iloc[-1])
        _put(s.to_frame("unlocked"), Path(root) / f"{sym.replace('/', '_')}.parquet")
        inside = insider_series(doc)
        if not inside.empty:
            _put(inside.to_frame("unlocked"), Path(root) / "insiders" / f"{sym.replace('/', '_')}.parquet")

    with ThreadPoolExecutor(workers) as ex:
        list(ex.map(one, names))
    print(len(kept), "tokens kept,", len(skipped), "without a schedule or a symbol, e.g.", skipped[:12], flush=True)


def stale(root: Path = OUT, days: float = REFRESH_DAYS, now: Optional[pd.Timestamp] = None) -> bool:
    fs = list(Path(root).glob("*.parquet"))
    now = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    return not fs or (now - pd.Timestamp(max(f.stat().st_mtime for f in fs), unit="s")) > pd.Timedelta(days=days)


if __name__ == "__main__":
    download()
