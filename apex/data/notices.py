"""Binance's public announcements as dated events: monitoring tags and spot delistings, each with the time it was released. Titles and dates only.

python -m apex.data.notices
"""
from __future__ import annotations

import html
import json
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Tuple

import pandas as pd

ROOT = Path("data/notices")
URL = "https://www.binance.com/bapi/composite/v1/public/cms/article/list/query?type=1&catalogId={c}&pageNo={p}&pageSize=50"
DETAIL = "https://www.binance.com/bapi/composite/v1/public/cms/article/detail/query?articleCode={code}"
_HEAD = re.compile(r"\b((?:1000+|1M)?[A-Z0-9]{2,20}USDT)\b")
_PROSE = re.compile(r"\b(will|update|adjust)\b", re.I)
_FIRST_TIER = re.compile(r"^0\s*(?:<|≤)\s*Position\b", re.I)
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
        rows += [{"title": a["title"], "release_ms": a["releaseDate"], "code": a.get("code", "")} for a in arts]
        if pd.Timestamp(arts[-1]["releaseDate"], unit="ms") < first:
            return rows
        p += 1
        time.sleep(pause)


def body_cells(body: str) -> List[str]:
    """An article's text pieces in order, from the JSON tree its body is stored as."""
    out: List[str] = []

    def walk(n) -> None:
        if isinstance(n, dict):
            if n.get("node") == "text" and "text" in n:
                t = html.unescape(str(n["text"])).replace("\xa0", " ").strip()
                if t:
                    out.append(t)
            for v in n.values():
                walk(v)
        elif isinstance(n, list):
            for v in n:
                walk(v)

    walk(json.loads(body))
    return out


def max_leverage(cell: str) -> Optional[int]:
    m = re.search(r"(\d+)\s*x\s*$", cell.strip(), re.I)
    return int(m.group(1)) if m else None


def parse_leverage(cells: Iterable[str]) -> Dict[str, Tuple[int, int]]:
    """Each contract's maximum leverage before and after. Tier tables list the old tiers then the new, and each table's first tier starts at a position of zero, so the
    cell before the first such tier is the old maximum and the one before the second is the new. A contract without both is left out, not guessed."""
    tops: Dict[str, List[int]] = {}
    current, previous = None, ""
    for cell in cells:
        head = _HEAD.search(cell) if "Perpetual" in cell and len(cell) < 90 and not _PROSE.search(cell) else None
        if head:
            current = head.group(1)
            tops.setdefault(current, [])
        elif current and _FIRST_TIER.match(cell):
            lev = max_leverage(previous)
            if lev is not None:
                tops[current].append(lev)
        previous = cell
    return {c: (t[0], t[1]) for c, t in tops.items() if len(t) >= 2}


def is_leverage_notice(title: str) -> bool:
    """A delisting notice's tier change only clears the way for closing the contract, so it is not this event."""
    return bool(re.search(r"leverage", title, re.I) and re.search(r"margin tier", title, re.I) and not re.search(r"delist", title, re.I))


def _detail(code: str) -> str:
    req = urllib.request.Request(DETAIL.format(code=code), headers={"User-Agent": "apex-research/1.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)["data"]["body"]


def cached_detail(code: str, get: Callable[[str], str] = _detail, root: Optional[Path] = None, pause: float = 4.0, sleep: Callable[[float], None] = time.sleep, tries: int = 4) -> str:
    """An article's body, from disk if read before, so a rerun resumes. On a 429 it waits as long as the server asks, or a minute. After `tries` it raises: the limit is the server's to set."""
    path = (root if root is not None else ROOT / "bodies") / f"{code}.json"
    if path.exists():
        return path.read_text(encoding="utf-8")
    for attempt in range(tries):
        try:
            body = get(code)
            break
        except urllib.error.HTTPError as e:
            if e.code != 429 or attempt == tries - 1:
                raise
            sleep(float(e.headers.get("Retry-After") or 60) if e.headers else 60.0)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    sleep(pause)
    return body


def leverage_events(rows: Iterable[dict], columns: Iterable[str], get: Callable[[str], str] = cached_detail, pause: float = 0.0) -> Tuple[pd.DataFrame, int, int]:
    """One row per contract per notice, with both maxima, for every notice that could be parsed. Also how many notices were read and how many gave nothing."""
    cols, out, read, empty = set(columns), [], 0, 0
    for r in rows:
        if not is_leverage_notice(r["title"]):
            continue
        read += 1
        parsed = parse_leverage(body_cells(get(r["code"])))
        empty += not parsed
        released = pd.Timestamp(r["release_ms"], unit="ms")
        out += [{"date": released.normalize(), "released": released, "coin": c, "before": b, "after": a, "title": r["title"]} for c, (b, a) in parsed.items() if c in cols]
        time.sleep(pause)
    frame = pd.DataFrame(out, columns=["date", "released", "coin", "before", "after", "title"])
    return frame.drop_duplicates(["coin", "released"]).sort_values(["released", "coin"]).reset_index(drop=True), read, empty


def main_leverage() -> None:
    """Reads articles from the saved list, sending no list request. Rerun after a 429: articles already read come from disk."""
    from ..broad import load_universe
    P = load_universe()[0]
    rows = json.loads((ROOT / "raw.json").read_text(encoding="utf-8"))
    lev, read, empty = leverage_events({r["code"]: r for r in rows}.values(), P.columns)
    lev.to_parquet(ROOT / "leverage.parquet")
    print(f"{read} leverage notices read, {empty} gave no table, {len(lev)} contract changes, {int((lev['after'] < lev['before']).sum())} cuts")


def main() -> None:
    from ..broad import load_universe
    P = load_universe()[0]
    rows = fetch(DELISTING) + fetch(NEWS)
    ROOT.mkdir(parents=True, exist_ok=True)
    (ROOT / "raw.json").write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
    e = events(rows, P.columns)
    e.to_parquet(ROOT / "notices.parquet")
    print(f"{len(rows)} notices, {len(e)} coin events\n{e.groupby('kind')['date'].agg(['count', 'min', 'max'])}")
    lev, read, empty = leverage_events({r["code"]: r for r in rows}.values(), P.columns)
    lev.to_parquet(ROOT / "leverage.parquet")
    print(f"{read} leverage notices read, {empty} gave no table, {len(lev)} contract changes, {int((lev['after'] < lev['before']).sum())} cuts")


if __name__ == "__main__":
    main_leverage() if "leverage" in sys.argv[1:] else main()
