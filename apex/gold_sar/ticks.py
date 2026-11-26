"""Tick loaders for gold_sar. Every loader returns `Ticks`: t (int64 exchange ms, UTC), bid, ask, n1s (quote updates in the 1 s up to and including the
tick), plus the tick size. Pure functions of the files; no network here (scripts/gold_sar_fetch.py downloads).

Sources (docs/research/gold_sar/DATA_CONTRACT.md):
  - Binance aggTrades (data/gold_sar/trades/<market>_<SYM>/<YYYY-MM>.parquet): no book in the archive, so the quote is rebuilt from the trade-sign bounce
    (`bounce_quotes`): a trade whose buyer was the maker hit the bid, so bid = its price and ask = price + s; otherwise ask = price and bid = price - s.
    s is the median, over the last completed block of 50 consecutive opposite-sign trade pairs less than 1 s apart, of their price difference, floored at one
    tick. It only uses trades already printed (causal). One aggTrade is one update for n1s.
  - MT5 ticks (data/gold_sar/mt5/<server>_<SYM>/<YYYY-MM>.parquet): real bid/ask, already converted to UTC by the fetcher.
  - Hyperliquid bbo: data/fullrate/hl/<day>/bbo-<HH>.csv.gz (every change; exchange `exch_ms` used as the clock, rows deduplicated) and
    data/hl/tape/bbo/<day>/<HH>.csv.gz (one a second on change; exchange `time`).

`compact` keeps a tick when the quote changes, the tick after a change, the first tick of each minute and a tick 200 ms after the last kept one; n1s is
computed on the full stream first. It leaves trades unchanged only with the modify throttle off (tests/test_gold_sar.py), so the study does NOT compact:
every update is kept (an independent review showed throttled retries can differ).
"""
from __future__ import annotations

import glob
import gzip
import io
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, List, Optional, Tuple

import numpy as np
import pandas as pd

from .fills import njit

MAIN_CHECKOUT_DATA = Path(r"C:\Users\User\apex-trading-system\data")


@dataclass
class Ticks:
    t: np.ndarray
    bid: np.ndarray
    ask: np.ndarray
    n1s: np.ndarray
    tick: float
    source: str = ""

    def __len__(self) -> int:
        return len(self.t)

    def window(self, start_ms: int, end_ms: int) -> "Ticks":
        a, b = np.searchsorted(self.t, [start_ms, end_ms], side="left")
        return Ticks(self.t[a:b], self.bid[a:b], self.ask[a:b], self.n1s[a:b], self.tick, self.source)

    def save(self, folder: Path) -> None:
        """One .npy per array (memory-mapped by the study's worker processes) plus meta.json, written last so the folder is whole or absent."""
        import json
        folder.mkdir(parents=True, exist_ok=True)
        meta = folder / "meta.json"
        if meta.exists():
            meta.unlink()
        for k in ("t", "bid", "ask", "n1s"):
            tmp = folder / f"{k}.tmp.npy"
            np.save(tmp, getattr(self, k))
            os.replace(tmp, folder / f"{k}.npy")
        meta.write_text(json.dumps({"tick": self.tick, "source": self.source, "n": len(self.t),
                                    "first_ms": int(self.t[0]) if len(self.t) else None, "last_ms": int(self.t[-1]) if len(self.t) else None}))

    @staticmethod
    def load(folder: Path, mmap: bool = True) -> "Ticks":
        import json
        meta = json.loads((folder / "meta.json").read_text())
        mode = "r" if mmap else None
        arr = {k: np.load(folder / f"{k}.npy", mmap_mode=mode, allow_pickle=False) for k in ("t", "bid", "ask", "n1s")}
        return Ticks(arr["t"], arr["bid"], arr["ask"], arr["n1s"], float(meta["tick"]), meta["source"])


def updates_in_last_second(t: np.ndarray) -> np.ndarray:
    """For each update, how many updates fall in (t - 1000 ms, t], itself included."""
    t = np.asarray(t, dtype=np.int64)
    lo = np.searchsorted(t, t - 1000, side="right")
    return (np.arange(len(t)) - lo + 1).astype(np.float64)


def infer_tick(px: np.ndarray) -> float:
    """The price grid of a series: the smallest positive gap between distinct prices, rounded to 10 significant decimals."""
    u = np.unique(np.round(np.asarray(px, dtype=float), 10))
    if len(u) < 2:
        return 0.01
    d = np.diff(u)
    d = d[d > 1e-12]
    q = float(np.round(d.min(), 10))
    return q


@njit(cache=True)
def bounce_quotes(t, px, bm, tick, block, max_dt):
    n = px.shape[0]
    bid = np.empty(n)
    ask = np.empty(n)
    s = tick
    buf = np.empty(block)
    k = 0
    for j in range(n):
        if j > 0 and bm[j] != bm[j - 1] and (t[j] - t[j - 1]) < max_dt:
            buf[k] = abs(px[j] - px[j - 1])
            k += 1
            if k == block:
                m = np.median(buf)
                s = m if m > tick else tick
                k = 0
        if bm[j]:
            bid[j] = px[j]
            ask[j] = px[j] + s
        else:
            ask[j] = px[j]
            bid[j] = px[j] - s
    return bid, ask


@njit(cache=True)
def _keep_mask(t, bid, ask, min_gap_ms):
    n = t.shape[0]
    keep = np.zeros(n, dtype=np.bool_)
    if n == 0:
        return keep
    keep[0] = True
    lt = t[0]
    lm = t[0] // 60000
    prev_changed = True
    for j in range(1, n):
        m = t[j] // 60000
        changed = bid[j] != bid[j - 1] or ask[j] != ask[j - 1]
        # the tick right after a change is kept too: the engine places new orders "on the next tick" after a fill or stop-out
        if changed or prev_changed or m != lm or (t[j] - lt) >= min_gap_ms:
            keep[j] = True
            lt, lm = t[j], m
        prev_changed = changed
    # the last update of a run of equal quotes is what a later tick follows; keep the final tick too
    keep[n - 1] = True
    return keep


def compact(t: np.ndarray, bid: np.ndarray, ask: np.ndarray, n1s: np.ndarray, min_gap_ms: int = 200) -> Tuple[np.ndarray, ...]:
    keep = _keep_mask(np.asarray(t, np.int64), np.asarray(bid, float), np.asarray(ask, float), min_gap_ms)
    return t[keep], bid[keep], ask[keep], n1s[keep]


def quotes_from_trades(trades: pd.DataFrame, tick: Optional[float] = None, block: int = 50, max_dt_ms: int = 1000, min_gap_ms: int = 200,
                       source: str = "", compacted: bool = False) -> Ticks:
    """Binance aggTrades -> quote ticks via the trade-sign bounce (module docstring)."""
    tr = trades[trades["px"] > 0].sort_values("t_ms", kind="stable")
    t = tr["t_ms"].to_numpy(np.int64)
    px = tr["px"].to_numpy(float)
    bm = tr["bm"].to_numpy(bool)
    tk = tick or infer_tick(px)                              # the whole series: a venue can refine its price grid (Binance spot PAXG: $1 to $0.01)
    bid, ask = bounce_quotes(t, px, bm, tk, block, max_dt_ms)
    bid = np.round(bid / tk) * tk
    ask = np.round(ask / tk) * tk
    n1 = updates_in_last_second(t)
    if compacted:                                            # exact only with the modify throttle off (review finding 4): off by default
        t, bid, ask, n1 = compact(t, bid, ask, n1, min_gap_ms)
    return Ticks(t, bid, ask, n1, tk, source)


def quotes_from_bbo(t: np.ndarray, bid: np.ndarray, ask: np.ndarray, tick: Optional[float] = None, min_gap_ms: int = 200, source: str = "",
                    compacted: bool = False) -> Ticks:
    o = np.argsort(t, kind="stable")
    t, bid, ask = np.asarray(t, np.int64)[o], np.asarray(bid, float)[o], np.asarray(ask, float)[o]
    ok = (bid > 0) & (ask >= bid) & np.isfinite(bid) & np.isfinite(ask)
    t, bid, ask = t[ok], bid[ok], ask[ok]
    tk = tick or infer_tick(np.concatenate([bid[:500_000], ask[:500_000]]))
    n1 = updates_in_last_second(t)
    if compacted:                                            # exact only with the modify throttle off (review finding 4): off by default
        t, bid, ask, n1 = compact(t, bid, ask, n1, min_gap_ms)
    return Ticks(t, bid, ask, n1, tk, source)


SERVER_CLOCKS = {
    # measured, not assumed (registration addendum 1): 1-minute returns against Binance's exchange clock, week by week
    "MetaQuotes-Demo": "eet",       # EET/EEST with EU DST: correlation 0.82-0.99 every week; New York + 7 h fails in the weeks the two DST rules differ
    "ICMarketsSC-Demo": "ny7",      # IC Markets' published convention (17:00 New York = 00:00 server); not measured here (no IC Markets ticks read)
    "ICMarketsSC-MT5-4": "ny7",
}


def server_to_utc_ms(server_ms: np.ndarray, rule: str = "ny7") -> np.ndarray:
    """Broker server clock -> UTC ms.
    ny7: server = New York + 7 h (17:00 New York is midnight on the server): UTC+2 in US winter, UTC+3 in US summer (IC Markets' convention).
    eet: server = Eastern European time with EU DST (UTC+2 winter, UTC+3 from the last Sunday of March to the last Sunday of October); MetaQuotes-Demo.
    The two differ by an hour for about three weeks in March and one week around the end of October."""
    from zoneinfo import ZoneInfo
    if len(server_ms) == 0:
        return np.asarray(server_ms, dtype=np.int64)
    server_ms = np.asarray(server_ms, dtype=np.int64)
    if rule == "ny7":
        zone, shift = ZoneInfo("America/New_York"), 7 * 3_600_000
    elif rule == "eet":
        zone, shift = ZoneInfo("Europe/Athens"), 0
    else:
        raise ValueError(rule)
    from datetime import datetime, timedelta
    wall = server_ms - shift
    hour = wall // 3_600_000                                  # wall-clock hour number; the offset is constant within an hour
    uh, inv = np.unique(hour, return_inverse=True)
    epoch = datetime(1970, 1, 1)
    off_u = np.array([int((epoch + timedelta(hours=int(h))).replace(tzinfo=zone).utcoffset().total_seconds() * 1000) for h in uh], dtype=np.int64)
    return wall - off_u[inv]


# ----------------------------------------------------------------------------------------------------------- file readers
def month_files(folder: Path, start: pd.Timestamp, end: pd.Timestamp) -> List[Path]:
    out = []
    for f in sorted(folder.glob("*.parquet")):
        ym = pd.Timestamp(f.stem + "-01")
        if ym + pd.offsets.MonthBegin(1) > start and ym < end:
            out.append(f)
    return out


def load_binance_trades(folder: Path, start: pd.Timestamp, end: pd.Timestamp) -> pd.DataFrame:
    parts = [pd.read_parquet(f) for f in month_files(folder, start, end)]
    if not parts:
        return pd.DataFrame(columns=["t_ms", "px", "qty", "bm"])
    df = pd.concat(parts, ignore_index=True)
    a, b = int(start.value // 10 ** 6), int(end.value // 10 ** 6)
    return df[(df.t_ms >= a) & (df.t_ms < b)]


def load_mt5_ticks(folder: Path, start: pd.Timestamp, end: pd.Timestamp, tick: Optional[float] = None) -> Ticks:
    parts = [pd.read_parquet(f) for f in month_files(folder, start, end)]
    df = pd.concat(parts, ignore_index=True)
    a, b = int(start.value // 10 ** 6), int(end.value // 10 ** 6)
    df = df[(df.t_ms >= a) & (df.t_ms < b)]
    return quotes_from_bbo(df.t_ms.to_numpy(), df.bid.to_numpy(), df.ask.to_numpy(), tick, source=str(folder.name))


def _read_csv_gz(path: str, usecols: List[str]) -> pd.DataFrame:
    try:
        return pd.read_csv(path, usecols=usecols, compression="gzip")
    except (EOFError, OSError, gzip.BadGzipFile):
        # an appended gzip member torn by a crash loses only that flush (DATA_CONTRACTS rule 4): read what decompresses
        raw = b""
        with open(path, "rb") as f:
            data = f.read()
        try:
            raw = gzip.decompress(data)
        except Exception:
            d = __import__("zlib").decompressobj(16 + 15)
            raw = d.decompress(data)
        txt = raw.decode("utf-8", "replace")
        txt = txt[: txt.rfind("\n") + 1]
        return pd.read_csv(io.StringIO(txt), usecols=usecols)


def load_hl_bbo(coin: str, kind: str = "fullrate", root: Path = MAIN_CHECKOUT_DATA, start: Optional[str] = None, end: Optional[str] = None) -> Ticks:
    """HL bbo from the PC's recorders (read-only). kind = fullrate (every change, exch_ms) or tape (1 s on change, time)."""
    if kind == "fullrate":
        files = sorted(glob.glob(str(root / "fullrate" / "hl" / "*" / "bbo-*.csv.gz")))
        cols, tcol = ["exch_ms", "coin", "bid", "ask"], "exch_ms"
    else:
        files = sorted(glob.glob(str(root / "hl" / "tape" / "bbo" / "*" / "*.csv.gz")))
        cols, tcol = ["time", "coin", "bid", "ask"], "time"
    if start:
        files = [f for f in files if Path(f).parent.name >= start]
    if end:
        files = [f for f in files if Path(f).parent.name < end]
    parts = []
    for f in files:
        d = _read_csv_gz(f, cols)
        d = d[d["coin"] == coin]
        if len(d):
            parts.append(d)
    if not parts:
        raise FileNotFoundError(f"no {kind} bbo for {coin}")
    df = pd.concat(parts, ignore_index=True).dropna(subset=[tcol, "bid", "ask"])
    df = df.drop_duplicates(subset=[tcol, "bid", "ask"])
    return quotes_from_bbo(df[tcol].to_numpy(np.int64), df["bid"].to_numpy(float), df["ask"].to_numpy(float), source=f"hl_{kind}:{coin}")


def load_hl_bbo_many(coins: List[str], kind: str = "fullrate", root: Path = MAIN_CHECKOUT_DATA) -> dict:
    """Several coins in one pass over the recorder files (each file is read once)."""
    if kind == "fullrate":
        files = sorted(glob.glob(str(root / "fullrate" / "hl" / "*" / "bbo-*.csv.gz")))
        cols, tcol = ["exch_ms", "coin", "bid", "ask"], "exch_ms"
    else:
        files = sorted(glob.glob(str(root / "hl" / "tape" / "bbo" / "*" / "*.csv.gz")))
        cols, tcol = ["time", "coin", "bid", "ask"], "time"
    want = set(coins)
    parts = {c: [] for c in coins}
    for f in files:
        d = _read_csv_gz(f, cols)
        d = d[d["coin"].isin(want)]
        for c, g in d.groupby("coin"):
            parts[c].append(g)
    out = {}
    for c, ps in parts.items():
        if not ps:
            continue
        df = pd.concat(ps, ignore_index=True).dropna(subset=[tcol, "bid", "ask"]).drop_duplicates(subset=[tcol, "bid", "ask"])
        out[c] = quotes_from_bbo(df[tcol].to_numpy(np.int64), df["bid"].to_numpy(float), df["ask"].to_numpy(float), source=f"hl_{kind}:{c}")
    return out


def load_hl_trades(coin: str, root: Path = MAIN_CHECKOUT_DATA, start: Optional[str] = None, end: Optional[str] = None) -> pd.DataFrame:
    files = sorted(glob.glob(str(root / "hl" / "tape" / "trades" / "*" / "*.csv.gz")))
    if start:
        files = [f for f in files if Path(f).parent.name >= start]
    if end:
        files = [f for f in files if Path(f).parent.name < end]
    parts = []
    for f in files:
        d = _read_csv_gz(f, ["time", "coin", "side", "px", "sz", "tid"])
        d = d[d["coin"] == coin]
        if len(d):
            parts.append(d)
    df = pd.concat(parts, ignore_index=True).drop_duplicates(subset=["tid"]).sort_values("time", kind="stable")
    return df


def minute_sigma(tk: Ticks) -> float:
    """Median over days of the daily standard deviation of 1-minute mid changes (registration, scaling)."""
    if len(tk) < 100:
        return float("nan")
    mid = pd.Series(0.5 * (tk.bid + tk.ask), index=pd.to_datetime(tk.t, unit="ms"))
    m1 = mid.resample("1min").last().dropna()
    ch = m1.diff()
    gap = m1.index.to_series().diff() != pd.Timedelta("1min")          # no diff across a hole (DATA_CONTRACTS rule 3)
    ch[gap] = np.nan
    daily = ch.groupby(ch.index.floor("D")).std()
    counts = ch.groupby(ch.index.floor("D")).count()
    daily = daily[counts >= 120]
    return float(daily.median())
