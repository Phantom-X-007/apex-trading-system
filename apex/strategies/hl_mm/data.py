"""Loaders for the market-making study: Hyperliquid full-rate quotes, the 1-second tape, Binance aggTrades.

All I/O for `apex.strategies.hl_mm` lives here so the policy, the risk book and the simulator stay pure.
Public data only; nothing here holds a key or can send an order.

Sources and their clocks (GROUND_TRUTH section 0.2: clock domains are never mixed silently):
- `data/fullrate/hl/<day>/{bbo,trades,conn}-<HH>.csv.gz` (apex.fullrate): every best bid/offer change and every trade on the
  markets it follows. `exch_ms` is Hyperliquid's block time (venue clock A); `recv_ms`/`mono_us` are the PC's receipt clocks and are
  used here only to cut the record into connected segments (conn rows are stamped on the PC clock, so a segment edge is mapped onto
  the venue clock through the nearest quote's own exch-minus-recv offset).
- `data/hl/tape/<kind>/<day>/<HH>.csv.gz` (apex.hl_recorder): bbo thinned to at most one per second per coin, 20-level book every
  10 s, every trade; `time` is the venue clock (A). Replayed trades on reconnect are dropped by (coin, tid), as read_tape does.
- Binance USD-M `aggTrades` from data.binance.vision (venue clock B: Binance's transaction time `T`, ms). Cached as parquet.
  The two venue clocks are assumed aligned to UTC; the study reports its results with Binance shifted by +/-50 ms as a check.
"""
from __future__ import annotations

import io
import os
import time
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Tuple

import numpy as np
import pandas as pd

from apex.tape_io import hour_paths, read_path

VISION_AGG = "https://data.binance.vision/data/futures/um/daily/aggTrades/{s}/{s}-aggTrades-{d}.zip"
CACHE_SUB = "hl_mm/binance"
HOLE_ALL_MS = 3_000           # no quote on ANY recorded market for this long inside a "connected" span: a recorder hole, not a quiet book
Get = Callable[[str], bytes]


def data_root(root: Optional[str] = None) -> Path:
    """The data folder: an explicit path, else APEX_DATA_ROOT, else ./data. A worktree has no data/ of its own."""
    return Path(root or os.environ.get("APEX_DATA_ROOT") or "data")


def _http_get(url: str, timeout: float = 120.0) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "apex-research/1.0"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))      # never through a proxy (the site rule)
    with opener.open(req, timeout=timeout) as r:
        return r.read()


# ------------------------------------------------------------------------------------------------ Binance aggTrades
def parse_aggtrades_zip(raw: bytes) -> pd.DataFrame:
    """One day's aggTrades zip -> columns t (ms, Binance transaction time), px, qty, sell (True when the aggressor sold).

    data.binance.vision files carry a header row on recent days and none on old ones; both are accepted. Rows are sorted by
    (t, aggregate id) so equal-millisecond trades keep the venue's own order.
    """
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        names = [n for n in z.namelist() if n.endswith(".csv")]
        if len(names) != 1:
            raise ValueError(f"expected one csv in the archive, found {names}")
        body = z.read(names[0])
    first = body.split(b"\n", 1)[0]
    header = 0 if first[:1].isalpha() else None
    cols = ["agg_trade_id", "price", "quantity", "first_trade_id", "last_trade_id", "transact_time", "is_buyer_maker"]
    d = pd.read_csv(io.BytesIO(body), header=header, names=None if header == 0 else cols)
    d.columns = [str(c).strip() for c in d.columns]
    t = pd.to_numeric(d["transact_time"], errors="coerce").astype("float64")
    if np.nanmedian(t) > 1e14:                      # microseconds (Binance switched some archives in 2025): to ms
        t = t / 1000.0
    m = d["is_buyer_maker"]
    sell = m.astype(str).str.lower().isin(["true", "1"]) if m.dtype != bool else m
    out = pd.DataFrame({"t": t.round().astype("int64"), "px": pd.to_numeric(d["price"]).astype("float64"),
                        "qty": pd.to_numeric(d["quantity"]).astype("float64"), "sell": sell.astype(bool).to_numpy(),
                        "aid": pd.to_numeric(d["agg_trade_id"]).astype("int64")})
    out = out.sort_values(["t", "aid"], kind="mergesort").reset_index(drop=True)
    return out[["t", "px", "qty", "sell"]]


def binance_aggtrades(symbol: str, day: str, root: Optional[str] = None, get: Optional[Get] = None,
                      fetch: bool = True) -> Optional[pd.DataFrame]:
    """A day of Binance USD-M aggTrades, from the parquet cache or fetched once from data.binance.vision. None if not published."""
    cache = data_root(root) / CACHE_SUB / symbol / f"{symbol}-aggTrades-{day}.parquet"
    if cache.exists():
        return pd.read_parquet(cache)
    if not fetch:
        return None
    try:
        raw = (get or _http_get)(VISION_AGG.format(s=symbol, d=day))
    except urllib.error.HTTPError as e:              # only "not published" is a missing day; anything else is raised, never cached
        if e.code == 404:
            return None
        raise
    d = parse_aggtrades_zip(raw)
    cache.parent.mkdir(parents=True, exist_ok=True)
    tmp = cache.with_suffix(".tmp")
    d.to_parquet(tmp, index=False)
    os.replace(tmp, cache)                           # whole or nothing
    return d


def download(symbols: Iterable[str], days: Iterable[str], root: Optional[str] = None, get: Optional[Get] = None) -> Dict[str, str]:
    """Fill the cache for every (symbol, day); returns a status per key. Used by the study's `fetch` command."""
    status = {}
    for s in symbols:
        for d in days:
            t0 = time.time()
            out = binance_aggtrades(s, d, root=root, get=get)
            status[f"{s} {d}"] = "missing" if out is None else f"{len(out)} rows {time.time() - t0:.1f}s"
    return status


# ------------------------------------------------------------------------------------------------ Hyperliquid full-rate
@dataclass
class HLDay:
    """One market's day on the venue clock. bbo: t, bid, bid_sz, ask, ask_sz. trades: t, buy (aggressor bought), px, sz.
    segments: [(start_ms, end_ms)] spans with a live feed; nothing outside them may be quoted or filled."""
    coin: str
    day: str
    bbo: pd.DataFrame
    trades: pd.DataFrame
    segments: List[Tuple[int, int]]
    source: str


def _read_hours(folder: Path, kind: str) -> pd.DataFrame:
    files = sorted(folder.glob(f"{kind}-*.csv.gz"))
    if not files:
        return pd.DataFrame()
    return pd.concat([pd.read_csv(f) for f in files], ignore_index=True)


def fullrate_day(day: str, coins: Iterable[str], root: Optional[str] = None) -> Dict[str, HLDay]:
    """Every quote change and trade for `coins` on `day` from data/fullrate/hl, cut into connected segments."""
    folder = data_root(root) / "fullrate" / "hl" / day
    coins = list(coins)
    want = set(coins)
    bparts, tparts, all_t, offs = [], [], [], []
    for f in sorted(folder.glob("bbo-*.csv.gz")):
        x = pd.read_csv(f, usecols=["recv_ms", "mono_us", "exch_ms", "coin", "bid", "bid_sz", "ask", "ask_sz"])
        all_t.append(np.unique(x["exch_ms"].to_numpy(np.int64)))
        offs.append(x["exch_ms"].to_numpy(np.int64)[:: 50] - x["recv_ms"].to_numpy(np.int64)[:: 50])
        bparts.append(x[x["coin"].isin(want)])
    for f in sorted(folder.glob("trades-*.csv.gz")):
        x = pd.read_csv(f, usecols=["mono_us", "exch_ms", "coin", "side", "px", "sz", "tid"])
        tparts.append(x[x["coin"].isin(want)])
    out: Dict[str, HLDay] = {}
    if not bparts:
        return out
    b = pd.concat(bparts, ignore_index=True)
    t = pd.concat(tparts, ignore_index=True) if tparts else pd.DataFrame()
    c = _read_hours(folder, "conn")
    # PC-clock connection edges mapped onto the venue clock: offset = median(exch - recv) over the day's quotes
    off = float(np.median(np.concatenate(offs))) if offs else 0.0
    times = np.unique(np.concatenate(all_t))
    span = pd.DataFrame({"exch_ms": [int(times[0]), int(times[-1])]})
    edges = _cut_silence(_segments_from_conn(c, off, span), times, HOLE_ALL_MS)
    for coin in coins:
        bb = b[b["coin"] == coin]
        if bb.empty:
            continue
        bb = bb.sort_values(["exch_ms", "mono_us"], kind="mergesort")
        q = pd.DataFrame({"t": bb["exch_ms"].astype("int64").to_numpy(), "bid": bb["bid"].astype(float).to_numpy(),
                          "bid_sz": bb["bid_sz"].astype(float).to_numpy(), "ask": bb["ask"].astype(float).to_numpy(),
                          "ask_sz": bb["ask_sz"].astype(float).to_numpy()})
        q = q[(q["bid"] > 0) & (q["ask"] > q["bid"])].reset_index(drop=True)
        tt = t[t["coin"] == coin] if not t.empty else t
        if len(tt):
            tt = tt.drop_duplicates(subset=["tid"], keep="first").sort_values(["exch_ms", "mono_us"], kind="mergesort")
            tr = pd.DataFrame({"t": tt["exch_ms"].astype("int64").to_numpy(), "buy": (tt["side"] == "B").to_numpy(),
                               "px": tt["px"].astype(float).to_numpy(), "sz": tt["sz"].astype(float).to_numpy()})
        else:
            tr = pd.DataFrame(columns=["t", "buy", "px", "sz"])
        out[coin] = HLDay(coin, day, q, tr.reset_index(drop=True), edges, "fullrate")
    return out


def _cut_silence(spans: List[Tuple[int, int]], times: np.ndarray, gap_ms: int) -> List[Tuple[int, int]]:
    """Remove every stretch longer than `gap_ms` in which no market at all sent a quote: the recorder was not listening."""
    if len(times) < 2:
        return spans
    d = np.diff(times)
    holes = [(int(times[i]), int(times[i + 1])) for i in np.nonzero(d > gap_ms)[0]]
    out = []
    for a, b in spans:
        cur = a
        for h0, h1 in holes:
            if h1 <= cur or h0 >= b:
                continue
            if h0 > cur:
                out.append((cur, h0))
            cur = max(cur, h1)
        if b > cur:
            out.append((cur, b))
    return out


def _segments_from_conn(conn: pd.DataFrame, offset_ms: float, quotes: pd.DataFrame) -> List[Tuple[int, int]]:
    """Connected spans on the venue clock: connect -> next disconnect. With no conn rows, the span of the quotes."""
    lo, hi = int(quotes["exch_ms"].min()), int(quotes["exch_ms"].max())
    if conn is None or conn.empty:
        return [(lo, hi)]
    ev = conn.sort_values("recv_ms")
    spans, start = [], None
    for _, r in ev.iterrows():
        t = int(r["recv_ms"] + offset_ms)
        if r["event"] == "connect":
            start = t if start is None else start
        elif r["event"] in ("disconnect", "lost", "pause") and start is not None:
            spans.append((start, t))
            start = None
    if start is not None:
        spans.append((start, hi))
    # a day file may begin mid-connection (the connect row is on the previous day)
    if spans and lo < spans[0][0] and not (ev["event"].iloc[0] == "connect"):
        spans.insert(0, (lo, spans[0][0]))
    if not spans:
        spans = [(lo, hi)]
    spans = [(max(a, lo), min(b, hi)) for a, b in spans if min(b, hi) > max(a, lo)]
    return spans


# ------------------------------------------------------------------------------------------------ Hyperliquid 1-second tape
def tape_day(day: str, coins: Iterable[str], root: Optional[str] = None) -> Dict[str, HLDay]:
    """The main recorder's thinned tape (bbo <= 1/s, every trade). Segments: spans with quotes no further apart than 30 s."""
    base = data_root(root) / "hl" / "tape"
    coins = list(coins)
    want = set(coins)
    parts = {}
    for kind in ("bbo", "trades"):
        files = hour_paths(base, kind, day)
        chunks = []
        for f in files:
            x = read_path(f)
            chunks.append(x[x["coin"].isin(want)])
        parts[kind] = pd.concat(chunks, ignore_index=True) if chunks else pd.DataFrame()
    out: Dict[str, HLDay] = {}
    b, t = parts["bbo"], parts["trades"]
    if b.empty:
        return out
    for coin in coins:
        bb = b[b["coin"] == coin].sort_values("time", kind="mergesort")
        if bb.empty:
            continue
        q = pd.DataFrame({"t": bb["time"].astype("int64").to_numpy(), "bid": bb["bid"].astype(float).to_numpy(),
                          "bid_sz": bb["bid_sz"].astype(float).to_numpy(), "ask": bb["ask"].astype(float).to_numpy(),
                          "ask_sz": bb["ask_sz"].astype(float).to_numpy()})
        q = q[(q["bid"] > 0) & (q["ask"] > q["bid"])].reset_index(drop=True)
        tt = t[t["coin"] == coin] if not t.empty else t
        if len(tt):
            tt = tt.drop_duplicates(subset=["tid"], keep="first").sort_values("time", kind="mergesort")
            tr = pd.DataFrame({"t": tt["time"].astype("int64").to_numpy(), "buy": (tt["side"] == "B").to_numpy(),
                               "px": tt["px"].astype(float).to_numpy(), "sz": tt["sz"].astype(float).to_numpy()})
        else:
            tr = pd.DataFrame(columns=["t", "buy", "px", "sz"])
        ts = q["t"].to_numpy()
        cut = np.where(np.diff(ts) > 30_000)[0]
        starts = np.r_[ts[0], ts[cut + 1]]
        ends = np.r_[ts[cut], ts[-1]]
        segs = [(int(a), int(b)) for a, b in zip(starts, ends) if b > a]
        out[coin] = HLDay(coin, day, q, tr.reset_index(drop=True), segs, "tape_1s")
    return out


def growth_mode(root: Optional[str] = None) -> Dict[str, bool]:
    """Builder markets' growth-mode flag from data/hl/xyz/universe.json (refreshed by the hourly tick). Missing key = not in growth mode."""
    import json
    p = data_root(root) / "hl" / "xyz" / "universe.json"
    if not p.exists():
        return {}
    u = json.loads(p.read_text(encoding="utf-8"))
    out = {}
    for dex, rows in u.items():
        for r in rows if isinstance(rows, list) else []:
            if isinstance(r, dict) and "name" in r:
                out[r["name"]] = r.get("growthMode") == "enabled"
    return out


# ------------------------------------------------------------------------------------------------ per-market cache
CACHE_HL = "hl_mm/hl"


def cache_day(source: str, day: str, coins: Iterable[str], root: Optional[str] = None) -> Dict[str, int]:
    """Read one day of `source` ("fullrate" or "tape_1s") once and store each coin's quotes, trades and segments as parquet/json, so
    each (market, day) task loads only its own rows. Whole-or-nothing per file."""
    import json
    loader = fullrate_day if source == "fullrate" else tape_day
    days = loader(day, coins, root=root)
    base = data_root(root) / CACHE_HL / source / day
    base.mkdir(parents=True, exist_ok=True)
    out = {}
    for coin, d in days.items():
        safe = coin.replace(":", "_")
        for name, frame in (("bbo", d.bbo), ("trades", d.trades)):
            p = base / f"{safe}.{name}.parquet"
            tmp = p.with_suffix(".tmp")
            frame.to_parquet(tmp, index=False)
            os.replace(tmp, p)
        p = base / f"{safe}.segments.json"
        p.with_suffix(".tmp").write_text(json.dumps(d.segments), encoding="utf-8")
        os.replace(p.with_suffix(".tmp"), p)
        out[coin] = len(d.bbo)
    return out


def load_cached(source: str, day: str, coin: str, root: Optional[str] = None) -> Optional[HLDay]:
    import json
    base = data_root(root) / CACHE_HL / source / day
    safe = coin.replace(":", "_")
    pb = base / f"{safe}.bbo.parquet"
    if not pb.exists():
        return None
    q = pd.read_parquet(pb)
    tr = pd.read_parquet(base / f"{safe}.trades.parquet")
    segs = [tuple(x) for x in json.loads((base / f"{safe}.segments.json").read_text(encoding="utf-8"))]
    if len(tr) == 0:
        tr = pd.DataFrame({"t": pd.Series([], dtype="int64"), "buy": pd.Series([], dtype=bool),
                           "px": pd.Series([], dtype=float), "sz": pd.Series([], dtype=float)})
    return HLDay(coin, day, q, tr, segs, source)
