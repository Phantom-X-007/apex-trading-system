"""Binance's public announcements as dated events: monitoring tags and spot delistings, each with the time it was released. Titles and dates only.

python -m apex.data.notices
"""
from __future__ import annotations

import json
import re
import time
import urllib.request
from pathlib import Path
from typing import Callable, Iterable, List, Optional

import pandas as pd

ROOT = Path("data/notices")
URL = "https://www.binance.com/bapi/composite/v1/public/cms/article/list/query?type=1&catalogId={c}&pageNo={p}&pageSize=50"
DELISTING, NEWS = 161, 49
FIRST = pd.Timestamp("2022-01-01")
PREFIXES = ("", "1000", "1000000", "1M")
_SPLIT = re.compile(r",\s*(?:and\s+)?|\s*&\s*|\s+and\s+")
_COIN = re.compile(r"^[A-Z0-9]{2,15}$")


def _coins(segment: str) -> List[str]:
    out = []
    for part in _SPLIT.split(segment.strip()):
        named = re.search(r"\(([A-Z0-9]{2,15})\)", part)      # "Insolar (INS)"
        token = named.group(1) if named else part.strip()
        if _COIN.match(token):
            out.append(token)
    return out


def parse_tag(title: str) -> List[str]:
    """Coins gaining a monitoring tag. Coins losing one, later in the same title, are not included."""
    m = re.search(r"Extend (?:the )?Monitoring Tag to (?:Include )?(.+?)(?:,?\s+and Remove\b|,\s*Remove\b|\s+on \d{4}[-/]|\s*\(\d{4}|$)", title, re.I)
    return _coins(m.group(1)) if m else []


def parse_delist(title: str) -> List[str]:
    """Coins losing their spot market. Pair removals and the leveraged-token and stablecoin notices are not this event."""
    m = re.match(r"Binance Will Delist (.+?)\s+on \d{4}[-/]", title, re.I)
    return _coins(m.group(1)) if m else []


def to_perp(coin: str, columns: Iterable[str]) -> Optional[str]:
    cols = set(columns)
    return next((p + coin + "USDT" for p in PREFIXES if p + coin + "USDT" in cols), None)


def events(rows: Iterable[dict], columns: Iterable[str]) -> pd.DataFrame:
    """One row per coin per notice. `date` is the UTC day of release, so the notice is public by that day's close."""
    cols, out, seen = list(columns), [], set()
    for r in rows:
        for kind, parse in (("tag", parse_tag), ("delist", parse_delist)):
            for coin in parse(r["title"]):
                perp = to_perp(coin, cols)
                key = (kind, perp, r["release_ms"])
                if perp and key not in seen:
                    seen.add(key)
                    released = pd.Timestamp(r["release_ms"], unit="ms")
                    out.append({"date": released.normalize(), "released": released, "kind": kind, "coin": perp, "title": r["title"]})
    if not out:
        return pd.DataFrame(columns=["date", "released", "kind", "coin", "title"])
    return pd.DataFrame(out).sort_values(["released", "coin"]).reset_index(drop=True)


def _page(c: int, p: int) -> dict:
    req = urllib.request.Request(URL.format(c=c, p=p), headers={"User-Agent": "apex-research/1.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        catalogs = json.load(r)["data"]["catalogs"]
    return catalogs[0] if catalogs else {}      # past the last page the list is empty, which is the end and not a failure


def fetch(catalog: int, get: Callable[[int, int], dict] = _page, first: pd.Timestamp = FIRST, pause: float = 0.4) -> List[dict]:
    """Newest first, so paging stops at the first page wholly before `first`. A failed page raises: a silently short list would read as fewer events."""
    rows, p = [], 1
    while True:
        arts = get(catalog, p).get("articles") or []
        if not arts:
            return rows
        rows += [{"title": a["title"], "release_ms": a["releaseDate"]} for a in arts]
        if pd.Timestamp(arts[-1]["releaseDate"], unit="ms") < first:
            return rows
        p += 1
        time.sleep(pause)


def main() -> None:
    from ..broad import load_universe
    P = load_universe()[0]
    rows = fetch(DELISTING) + fetch(NEWS)
    ROOT.mkdir(parents=True, exist_ok=True)
    (ROOT / "raw.json").write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
    e = events(rows, P.columns)
    e.to_parquet(ROOT / "notices.parquet")
    print(f"{len(rows)} notices, {len(e)} coin events\n{e.groupby('kind')['date'].agg(['count', 'min', 'max'])}")


if __name__ == "__main__":
    main()
