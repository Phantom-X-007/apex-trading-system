"""Every best bid and offer change (and every trade) for six perps on Hyperliquid and on Binance USD-M futures, each stamped with the time this machine received it.

python -m apex.fullrate --loop                 records until state/fullrate/STOP appears
python -m apex.fullrate --minutes 10           records for a while
python -m apex.fullrate_study                  reads what was recorded

Why (docs/ARCHITECTURE_REVIEW.md, "Beyond today's strategies", point 3): whether price arbitrage between venues pays cannot be answered
from data/hl/tape, which keeps one quote a second. This is the measurement's raw material. It is a separate process from apex.hl_recorder
and writes nowhere that recorder writes.

Public market data only. It has no keys, signs nothing and cannot place orders.

Files: data/fullrate/<venue>/<YYYY-MM-DD>/<kind>-<HH>.csv.gz, venue hl or binance, kind bbo, trades or conn, hour by the local receive
time in UTC. One gzip member per flush, as in apex.hl_recorder, so a crash loses only the unflushed rows.

Clocks. recv_ms is this machine's wall clock, mono_us is a steady clock (time.perf_counter) moved once, at process start, onto the wall
clock's scale. The steady clock is the only one both venues share, and the only one a clock correction cannot move, so the study orders
and times everything by it. exch_ms is the exchange's own stamp: Hyperliquid's block time, Binance's transaction time (event_ms is
Binance's event time). The two exchanges' stamps are kept for reference and are never compared with each other.
The stamp is taken when Python reads the message, not when the packet reached the network card: a burst on one feed delays the stamps on
the other by the time it takes to handle it.

A conn row marks every point where a venue's feed stopped being continuous (connect, disconnect, pause, resume, lost). Hyperliquid sends
a bbo only when it changes, so silence can mean "unchanged" or "not listening"; the study needs these rows to tell the two apart.

Bounded by design: memory (a flush every few seconds or every 20,000 rows, and a buffer that is dropped, with a conn row, if the disk
cannot keep up), disk (a daily cap spread over the day's hours, 21 days kept, and a free-space floor above the main recorder's 20 GB warning line (its hard floor is 3 GB since W62 A1) so
this one always yields first), restarts (reconnects back off to a minute; a STOP file ends it cleanly and keeps it ended).

Stream names and fields were checked against the official pages on 2026-11-17:
  Hyperliquid  hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/websocket/subscriptions (bbo -> WsBbo, trades -> WsTrade[])
               and .../websocket/timeouts-and-heartbeats
  Binance      developers.binance.com/docs/derivatives/usds-margined-futures/websocket-market-streams (Individual Symbol Book Ticker),
               .../websocket-market-streams/Connect and .../Important-WebSocket-Change-Notice
Binance split its futures streams by path in 2026: <symbol>@bookTicker is served under /public and <symbol>@aggTrade under /market, and
a connection on the old unrouted URL receives only the /public streams. Hence two Binance sockets.
NOT confirmed: the Aggregate Trade Streams page could not be fetched (it redirected to the docs' front page). The aggTrade fields used
here (E, T, s, a, p, q, m) are the long-standing ones; a missing field is counted as a bad message, never written as a wrong row.
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import gzip
import io
import json
import os
import re
import shutil
import sys
import time
import traceback
from dataclasses import dataclass, field, fields
from datetime import date, timedelta
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Tuple

from .compact import _try_lock
from .singleton import Held

HL_WS = "wss://api.hyperliquid.xyz/ws"
BINANCE_WS = "wss://fstream.binance.com"
ROOT = Path("data/fullrate")
STATE = Path("state/fullrate")
LOG = Path("logs/fullrate.log")
LOG_MAX_BYTES = 5_000_000
VENUES = ("hl", "binance")
KINDS = ("bbo", "trades")
MARKETS = {"BTC": "btcusdt", "ETH": "ethusdt", "SOL": "solusdt", "HYPE": "hypeusdt", "XRP": "xrpusdt", "DOGE": "dogeusdt"}     # Hyperliquid coin -> Binance stream symbol
FIELDS = {"bbo": ["recv_ms", "mono_us", "exch_ms", "event_ms", "coin", "bid", "bid_sz", "ask", "ask_sz", "seq"],
          "trades": ["recv_ms", "mono_us", "exch_ms", "event_ms", "coin", "side", "px", "sz", "tid"],
          "ctx": ["recv_ms", "mono_us", "exch_ms", "event_ms", "coin", "mark", "oracle", "mid", "funding", "premium"],
          "conn": ["recv_ms", "mono_us", "kinds", "event", "detail"]}
QUIET_S = 30.0               # both feeds tick many times a second on these markets, so half a minute of silence is a dead socket
MAX_BACKOFF_S = 60.0
STABLE_S = 60.0              # a connection must live this long before the backoff starts again from one second
MAX_BAD_NOTES = 20           # enough to diagnose, and a feed that changes format cannot fill the log
HOUR_MS = 3_600_000
DAY_RE = re.compile(r"\d{4}-\d{2}-\d{2}$")
Row = Tuple[str, list]


@dataclass(frozen=True)
class Config:
    """state/fullrate/config.json may set any of these; the command line overrides the file."""
    markets: Dict[str, str] = field(default_factory=lambda: dict(MARKETS))
    trades: bool = True
    daily_cap_gb: float = 1.5        # an estimate until a first day is on disk: the status file shows what a day really takes
    retention_days: int = 21
    min_free_gb: float = 25.0        # the main recorder warns under 20 GB (hl_recorder.WARN_FREE_GB) and stops at 3 (MIN_FREE_GB); this one gives way first
    flush_s: float = 5.0
    flush_rows: int = 20_000


def load_config(path: Optional[Path] = None, **over) -> Config:
    """A key this does not know is an error, not ignored: a mistyped cap must not leave the default in force unnoticed."""
    path = Path(path or STATE / "config.json")
    raw = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    raw.update({k: v for k, v in over.items() if v is not None})
    unknown = set(raw) - {f.name for f in fields(Config)}
    if unknown:
        raise ValueError(f"unknown full-rate setting {sorted(unknown)} in {path}")
    cfg = Config(**raw)
    if cfg.daily_cap_gb <= 0 or cfg.retention_days < 1 or cfg.flush_s <= 0 or cfg.flush_rows < 1 or not cfg.markets:
        raise ValueError(f"full-rate settings out of range: {cfg}")
    return cfg


def note(text: str, log: Optional[Path] = None) -> None:
    """The scheduled task runs under pythonw, where print goes nowhere. A failure here must not stop the recording."""
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime())}Z {text}"
    print(line, flush=True)
    path = Path(log or LOG)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > LOG_MAX_BYTES:
            path.replace(path.with_suffix(".log.1"))
        with open(path, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError as e:
        print(f"could not write {path}: {type(e).__name__}: {str(e)[:120]}", flush=True)


def skip_indexing(path: Path) -> bool:
    """Tell Windows Search to leave these files alone; new files inherit it from the folder. The same call as hl_recorder.skip_indexing,
    repeated here because importing that module loads pandas, and this process is meant to stay small beside the trading loops."""
    if sys.platform != "win32":
        return False
    import ctypes
    NOT_CONTENT_INDEXED = 0x2000
    k = ctypes.windll.kernel32
    k.GetFileAttributesW.restype = ctypes.c_uint32
    now = k.GetFileAttributesW(str(path))
    if now == 0xFFFFFFFF:
        return False
    return bool(k.SetFileAttributesW(str(path), now | NOT_CONTENT_INDEXED))


class Clock:
    """Two stamps per message. The steady one is anchored to the wall clock once, when the process starts, and never again: a later
    correction of the PC's clock (Windows steps it after a sleep) moves recv_ms and leaves mono_us alone.
    A restart anchors afresh, so two runs line up only as well as the wall clock was right at each start."""

    def __init__(self, wall_ns: Callable[[], int] = time.time_ns, steady_ns: Callable[[], int] = time.perf_counter_ns):
        self._wall, self._steady = wall_ns, steady_ns
        self._anchor_us = wall_ns() // 1000 - steady_ns() // 1000

    def now(self) -> Tuple[int, int]:
        """(recv_ms, mono_us)."""
        return self._wall() // 1_000_000, self._steady() // 1000 + self._anchor_us


def parse_hl(msg: dict, recv_ms: int, mono_us: int) -> List[Row]:
    """WsBbo is {coin, time, bbo: [bid | null, ask | null]} with levels {px, sz, n}; WsTrade is {coin, side, px, sz, hash, time, tid, users}.
    Prices stay as the exchange's text. The wallets on a trade are left out: data/hl/tape/trades already keeps them.
    Each new connection replays recent trades (as the main recorder found), so a reader of trades must drop repeats of (coin, tid)."""
    ch, d = msg.get("channel"), msg.get("data")
    if ch == "bbo":
        bid, ask = d["bbo"]
        return [("bbo", [recv_ms, mono_us, d["time"], "", d["coin"], bid["px"] if bid else "", bid["sz"] if bid else "", ask["px"] if ask else "", ask["sz"] if ask else "", ""])]
    if ch == "trades":
        return [("trades", [recv_ms, mono_us, x["time"], "", x["coin"], x["side"], x["px"], x["sz"], x["tid"]]) for x in d]
    if ch == "activeAssetCtx":                                  # {coin, ctx: {markPx, oraclePx, midPx, funding, premium, ...}}; no exchange time
        c = d["ctx"]
        return [("ctx", [recv_ms, mono_us, "", "", d["coin"], c.get("markPx", ""), c.get("oraclePx", ""), c.get("midPx", ""), c.get("funding", ""),
                         c.get("premium", "")])]
    return []                                                  # subscriptionResponse, pong


def parse_binance(msg: dict, recv_ms: int, mono_us: int, names: Dict[str, str]) -> List[Row]:
    """A combined stream wraps each event as {"stream": ..., "data": payload}. bookTicker is {e, u, E, T, s, b, B, a, A}: update id, event
    time, transaction time, symbol, best bid and its quantity, best ask and its quantity. A symbol that was not asked for is an error.
    aggTrade's m is "the buyer is the maker", so the seller took: written as A, the way Hyperliquid writes its side."""
    d = msg.get("data", msg)
    e = d.get("e")
    if e == "bookTicker":
        return [("bbo", [recv_ms, mono_us, d["T"], d["E"], names[d["s"]], d["b"], d["B"], d["a"], d["A"], d["u"]])]
    if e == "aggTrade":
        return [("trades", [recv_ms, mono_us, d["T"], d["E"], names[d["s"]], "A" if d["m"] else "B", d["p"], d["q"], d["a"]])]
    return []                                                  # the answer to a SUBSCRIBE request, or a stream this does not record


@dataclass(frozen=True)
class Feed:
    venue: str
    name: str
    url: str
    subs: Tuple[str, ...]            # sent after connecting; Binance takes its streams in the URL
    kinds: Tuple[str, ...]
    ping: Optional[float]            # seconds between protocol pings from this side, None for none
    parse: Callable[[dict, int, int], List[Row]]

    @property
    def key(self) -> str:
        return f"{self.venue}/{self.name}"


def feeds(markets: Dict[str, str], trades: bool = True) -> List[Feed]:
    """One Hyperliquid socket and one Binance socket per path. Binance pings from its side every 3 minutes and the websockets library
    answers; its page documents nothing about pings from the client, so none are sent. Hyperliquid gets the same 20-second protocol ping
    the main recorder has always used."""
    kinds = KINDS if trades else ("bbo",)
    names = {s.upper(): coin for coin, s in markets.items() if s}      # "" : a Hyperliquid market with no Binance twin (HL_EDGE 104, dex_twins)
    syms = [s for s in markets.values() if s]
    subs = tuple(json.dumps({"method": "subscribe", "subscription": {"type": k, "coin": c}}) for c in markets for k in kinds)
    # Builder markets also record every oracle update (HL_EDGE 103, oracle_lead): the deployer's oracle follows the real stock or
    # commodity, so it is the faster reference these markets have while Binance's live feed is blocked here.
    subs += tuple(json.dumps({"method": "subscribe", "subscription": {"type": "activeAssetCtx", "coin": c}}) for c in markets if ":" in c)

    def binance(msg: dict, recv_ms: int, mono_us: int) -> List[Row]:
        return parse_binance(msg, recv_ms, mono_us, names)

    out = [Feed("hl", "ws", HL_WS, subs, kinds + (("ctx",) if any(":" in c for c in markets) else ()), 20.0, parse_hl)]
    if syms:
        out.append(Feed("binance", "public", f"{BINANCE_WS}/public/stream?streams=" + "/".join(f"{s.lower()}@bookTicker" for s in syms), (), ("bbo",), None, binance))
    if trades and syms:
        out.append(Feed("binance", "market", f"{BINANCE_WS}/market/stream?streams=" + "/".join(f"{s.lower()}@aggTrade" for s in syms), (), ("trades",), None, binance))
    return out


def hour_file(root: Path, venue: str, kind: str, hour: int) -> Path:
    t = time.gmtime(hour * 3600)
    return Path(root) / venue / time.strftime("%Y-%m-%d", t) / f"{kind}-{t.tm_hour:02d}.csv.gz"


class _Buf:
    def __init__(self) -> None:
        self.text = io.StringIO(newline="")
        self.w = csv.writer(self.text)
        self.n = 0


class Store:
    """Rows become CSV text as they arrive (one growing string per file, not a list of rows) and are appended as one gzip member per flush."""

    def __init__(self, root: Path = ROOT, clock: Optional[Clock] = None, max_rows: int = 20_000):
        self.root, self.clock, self.max_rows = Path(root), clock or Clock(), max_rows
        self.root.mkdir(parents=True, exist_ok=True)
        skip_indexing(self.root)
        self.buf: Dict[Tuple[str, str, int], _Buf] = {}
        self.pending = self.rows = self.lost = 0
        self.paused = ""                                       # why nothing but conn rows is being kept, or empty

    def add(self, venue: str, kind: str, row: list) -> bool:
        """True when it is time to flush on size. Past four times that, the writer has fallen behind and memory comes first."""
        if self.pending >= 4 * self.max_rows:
            self.drop("the buffer filled: the disk is not keeping up")
        key = (venue, kind, row[0] // HOUR_MS)
        b = self.buf.get(key)
        if b is None:
            b = self.buf[key] = _Buf()
        b.w.writerow(row)
        b.n += 1
        self.pending += 1
        self.rows += 1
        return self.pending >= self.max_rows

    def mark(self, venue: str, kinds: Iterable[str], event: str, detail: str = "") -> None:
        recv_ms, mono_us = self.clock.now()
        self.add(venue, "conn", [recv_ms, mono_us, " ".join(kinds), event, detail[:120]])

    def drop(self, why: str) -> None:
        """Rows are gone, so everything still unwritten goes with them and both venues get a conn row: the study then treats each venue
        as unknown from its last row on disk, which is before the hole, until its next quote. A hole it did not know about would look
        like a quote that stood still while the other venue moved, which is exactly the thing being measured."""
        self.lost += self.pending
        note(f"dropped {self.pending} unwritten rows: {why}")
        self.buf, self.pending = {}, 0
        for v in VENUES:
            self.mark(v, KINDS, "lost", why)

    def pause(self, why: str) -> None:
        was, self.paused = self.paused, why
        note(f"paused: {why}" if why else f"recording again after: {was}")
        for v in VENUES:
            self.mark(v, KINDS, "pause" if why else "resume", why or was)

    def take(self) -> Dict[Tuple[str, str, int], Tuple[str, int]]:
        out = {k: (b.text.getvalue(), b.n) for k, b in self.buf.items()}
        self.buf, self.pending = {}, 0
        return out

    def write(self, taken: Dict[Tuple[str, str, int], Tuple[str, int]]) -> Tuple[int, int]:
        """(bytes written, rows lost). Runs in a worker thread: compressing on the event loop would hold up the receive stamps of
        whatever arrived meanwhile by tens of milliseconds, the size of the delays under study. A file that cannot be written loses its rows;
        keeping them would leave memory unbounded on a disk that stays full."""
        size = lost = 0
        for (venue, kind, hour), (text, n) in taken.items():
            path = hour_file(self.root, venue, kind, hour)
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                head = "" if path.exists() else ",".join(FIELDS[kind]) + "\r\n"
                blob = gzip.compress((head + text).encode("utf-8"), 6)       # level 9, the default, costs three times the processor for a few percent
                with open(path, "ab") as f:                    # one write of one whole gzip member
                    f.write(blob)
            except OSError as e:
                note(f"could not write {path}: {type(e).__name__}: {str(e)[:120]}. Lost {n} rows")
                lost += n
                continue
            size += len(blob)
        return size, lost


def day_bytes(root: Path, day: str) -> int:
    return sum(p.stat().st_size for v in VENUES for p in (Path(root) / v / day).glob("*.csv.gz"))


def pause_reason(day_bytes_: int, cap_bytes: float, hour: int, free_gb: float, min_free_gb: float) -> str:
    """Why to stop keeping rows now, or empty. The daily cap is released an hour at a time (by 06:00 UTC a quarter of it), so a busy
    day loses the end of each hour instead of the whole of the American session: the study must see every hour of the day."""
    if free_gb < min_free_gb:
        return f"disk: {free_gb:.0f} GB free, below {min_free_gb:.0f}"
    if day_bytes_ >= cap_bytes * (hour + 1) / 24:
        return f"cap: {day_bytes_ / 1e9:.2f} GB today, {cap_bytes / 1e9:.2f} GB a day allowed, released by the hour"
    return ""


def prune(root: Path, keep_days: int, today: str) -> List[str]:
    """Removes <venue>/<day> folders older than keep_days. Only folders named as a date, only under this recorder's two venue folders."""
    cutoff = (date.fromisoformat(today) - timedelta(days=keep_days)).isoformat()
    gone = []
    for v in VENUES:
        for d in sorted((Path(root) / v).glob("*")):
            if d.is_dir() and DAY_RE.match(d.name) and d.name < cutoff:
                try:
                    shutil.rmtree(d)
                except OSError as e:                           # a file held open by a reader: the next hour tries again
                    note(f"could not remove {d}: {type(e).__name__}: {str(e)[:120]}")
                    continue
                gone.append(f"{v}/{d.name}")
    return gone


LAG_WARN_MS = 1_000                  # E15: flag rows whose receipt-minus-exchange lag exceeds 1 s
LAG_WINDOW = 256                     # bounded rolling sample window per feed for median lag reporting


@dataclass
class FeedStats:
    connected: bool = False
    rows: int = 0
    bad: int = 0
    reconnects: int = 0
    last_msg: float = 0.0            # wall seconds
    last_error: str = ""
    lag_over_1s: int = 0
    lag_ms_max: Optional[int] = None
    _lag_recent: List[int] = field(default_factory=list)


def record_lag(st: FeedStats, kind: str, row: list) -> None:
    """Track receipt minus exchange timestamp per feed (audit E15) so backlog lag is visible in status.json."""
    if kind == "conn" or len(row) < 3:
        return
    try:
        recv_ms, exch_ms = int(row[0]), int(row[2])
    except (TypeError, ValueError):
        return
    if exch_ms <= 0:
        return
    lag = recv_ms - exch_ms
    if lag > LAG_WARN_MS:
        st.lag_over_1s += 1
    if st.lag_ms_max is None or lag > st.lag_ms_max:
        st.lag_ms_max = lag
    st._lag_recent.append(lag)
    if len(st._lag_recent) > LAG_WINDOW:
        del st._lag_recent[:len(st._lag_recent) - LAG_WINDOW]


def _lag_p50(st: FeedStats) -> Optional[int]:
    if not st._lag_recent:
        return None
    s = sorted(st._lag_recent)
    return s[len(s) // 2]


async def run_feed(feed: Feed, store: Store, st: FeedStats, wake: asyncio.Event, connect=None, sleep=asyncio.sleep, quiet_s: float = QUIET_S) -> None:
    """One socket, for ever: the files get a gap and a conn row, never a crash. Ends only by being cancelled."""
    if connect is None:
        import websockets
        connect = websockets.connect
    backoff = 1.0
    while True:
        began = time.monotonic()
        try:
            async with connect(feed.url, ping_interval=feed.ping, max_size=2 ** 20, close_timeout=2) as ws:
                for s in feed.subs:
                    await ws.send(s)
                    await asyncio.sleep(0.02)
                st.connected = True
                store.mark(feed.venue, feed.kinds, "connect", feed.name)
                while True:
                    try:
                        async with asyncio.timeout(quiet_s):
                            raw = await ws.recv()
                    except TimeoutError:
                        raise ConnectionError(f"no data for {quiet_s:g} seconds") from None
                    recv_ms, mono_us = store.clock.now()       # before anything else: this stamp is the measurement
                    st.last_msg = recv_ms / 1000
                    if store.paused:
                        continue
                    try:
                        rows = feed.parse(json.loads(raw), recv_ms, mono_us)
                    except (KeyError, ValueError, TypeError, IndexError, AttributeError) as e:     # one odd message must not end the recording
                        st.bad += 1
                        if st.bad <= MAX_BAD_NOTES:
                            note(f"{feed.key}: skipped a message it could not read: {type(e).__name__}: {str(e)[:80]} in {str(raw)[:160]}")
                        continue
                    for kind, row in rows:
                        record_lag(st, kind, row)
                        if store.add(feed.venue, kind, row):
                            wake.set()
                    st.rows += len(rows)
        except Exception as e:                                 # sockets, TLS, DNS and the library raise many types; none of them may end the task
            st.last_error = f"{type(e).__name__}: {str(e)[:120]}"
            note(f"{feed.key}: reconnecting in {backoff:g} s after {st.last_error}")
        if st.connected:
            store.mark(feed.venue, feed.kinds, "disconnect", st.last_error)
        st.connected = False
        st.reconnects += 1
        if time.monotonic() - began >= STABLE_S:
            backoff = 1.0
        await sleep(backoff)
        backoff = min(backoff * 2, MAX_BACKOFF_S)


def _day(t: float) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(t))


class Session:
    """What happens on every flush, apart from the sockets: write, count the day's bytes, pause or resume, prune, look for STOP, report."""

    def __init__(self, cfg: Config, store: Store, state: Path = STATE, usage=shutil.disk_usage, now: Callable[[], float] = time.time):
        self.cfg, self.store, self.state, self.usage, self.now = cfg, store, Path(state), usage, now
        self.state.mkdir(parents=True, exist_ok=True)
        self.stats: Dict[str, FeedStats] = {}
        self.started = now()
        self.day = _day(self.started)
        self.bytes_today = day_bytes(store.root, self.day)     # a restart must not hand the day a second cap
        self.hour = -1
        self.stopping = ""
        self.status_error = ""

    async def flush(self) -> None:
        size, lost = await asyncio.to_thread(self.store.write, self.store.take())
        if lost:
            self.store.drop("a file could not be written")
        t = self.now()
        if _day(t) != self.day:
            self.day, self.bytes_today = _day(t), 0
        self.bytes_today += size
        free_gb = self.usage(self.store.root).free / 1e9
        why = pause_reason(self.bytes_today, self.cfg.daily_cap_gb * 1e9, time.gmtime(t).tm_hour, free_gb, self.cfg.min_free_gb)
        if why.split(":")[0] != self.store.paused.split(":")[0]:          # the kind of reason, not its numbers, which change on every flush
            self.store.pause(why)
        if int(t // 3600) != self.hour:
            self.hour = int(t // 3600)
            gone = await asyncio.to_thread(prune, self.store.root, self.cfg.retention_days, self.day)
            if gone:
                note(f"removed {len(gone)} day folders older than {self.cfg.retention_days} days: {', '.join(gone)}")
        if not self.stopping and (self.state / "STOP").exists():
            self.stopping = "STOP flag"
        self.write_status(t, free_gb)

    def status(self, t: float, free_gb: float) -> dict:
        state = f"stopped: {self.stopping}" if self.stopping else f"paused: {self.store.paused}" if self.store.paused else "recording"
        return {"updated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t)), "started": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.started)),
                "pid": os.getpid(), "state": state, "rows": self.store.rows, "lost_rows": self.store.lost,
                "today_bytes": self.bytes_today, "daily_cap_bytes": int(self.cfg.daily_cap_gb * 1e9), "free_gb": round(free_gb, 1),
                "retention_days": self.cfg.retention_days, "markets": self.cfg.markets,
                "feeds": {k: {"connected": s.connected, "rows": s.rows, "bad_messages": s.bad, "reconnects": s.reconnects,
                              "seconds_since_message": round(t - s.last_msg, 1) if s.last_msg else None, "last_error": s.last_error,
                              "lag_ms_p50": _lag_p50(s), "lag_ms_max": s.lag_ms_max, "lag_over_1s": s.lag_over_1s} for k, s in self.stats.items()}}

    def write_status(self, t: float, free_gb: float) -> None:
        """Whole file or nothing. A reader holding the old file open on Windows makes the swap fail; that is said once, and the recording goes on."""
        path = self.state / "status.json"
        tmp = path.with_suffix(".json.tmp")
        try:
            tmp.write_text(json.dumps(self.status(t, free_gb), indent=1), encoding="utf-8")
            os.replace(tmp, path)
            self.status_error = ""
        except OSError as e:
            text = f"{type(e).__name__}: {str(e)[:120]}"
            if text != self.status_error:
                note(f"could not write {path}: {text}")
            self.status_error = text


async def record(cfg: Config, minutes: Optional[float] = None, root: Path = ROOT, state: Path = STATE, connect=None, clock: Optional[Clock] = None) -> dict:
    store = Store(root, clock, cfg.flush_rows)
    ses = Session(cfg, store, state)
    wake = asyncio.Event()
    stop_at = time.time() + minutes * 60 if minutes else None
    tasks = []
    for f in feeds(cfg.markets, cfg.trades):
        ses.stats[f.key] = FeedStats()
        tasks.append(asyncio.create_task(run_feed(f, store, ses.stats[f.key], wake, connect)))
    try:
        while not ses.stopping:
            try:
                async with asyncio.timeout(cfg.flush_s):
                    await wake.wait()
            except TimeoutError:
                pass                                           # the usual case: flush on time, not on size
            wake.clear()
            await ses.flush()
            if stop_at is not None and time.time() >= stop_at and not ses.stopping:
                ses.stopping = "ran its minutes"
    finally:
        ses.stopping = ses.stopping or "interrupted"
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for st in ses.stats.values():
            st.connected = False
        await ses.flush()                                      # what the sockets left behind, and the last status
    return {"stopped": ses.stopping, "rows": store.rows, "lost_rows": store.lost, "reconnects": sum(s.reconnects for s in ses.stats.values()), "bad_messages": sum(s.bad for s in ses.stats.values())}


def hold(folder: Path = Path("state/locks")) -> Optional[Held]:
    """One copy at a time, by the same operating-system lock and the same file apex.singleton would use for a loop called fullrate
    (that module's list of names is not this lane's to edit; once "fullrate" is added there, `python -m apex.singleton held fullrate` sees this lock)."""
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "fullrate.lock"
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        _try_lock(fd)
    except OSError:
        os.close(fd)
        return None
    (folder / "fullrate.pid").write_text(f"{os.getpid()}\n", encoding="utf-8")
    return Held(fd, path)


def main(argv: Optional[List[str]] = None, state: Path = STATE, root: Path = ROOT, connect=None) -> int:
    a = argparse.ArgumentParser(description="Full-rate quotes on Hyperliquid and Binance futures. Public data only: no keys, no orders.")
    a.add_argument("--loop", action="store_true", help="record until state/fullrate/STOP appears")
    a.add_argument("--minutes", type=float, help="record for this long")
    a.add_argument("--no-trades", action="store_true", help="best bid and offer only")
    a.add_argument("--cap-gb", type=float, help="bytes a day, both venues together")
    a.add_argument("--retention-days", type=int)
    x = a.parse_args(argv)
    if not x.loop and not x.minutes:
        a.error("say --loop or --minutes N")
    if (Path(state) / "STOP").exists():                        # the scheduled task tries every 5 minutes: with the flag in place each try ends here
        note(f"not starting: {Path(state) / 'STOP'} exists. Delete it to record again")
        return 0
    lock = hold()
    if lock is None:
        print("another copy of the full-rate recorder is running (it holds state/locks/fullrate.lock); this one exits", flush=True)
        return 3
    try:
        cfg = load_config(Path(state) / "config.json", daily_cap_gb=x.cap_gb, retention_days=x.retention_days, trades=False if x.no_trades else None)
        note(f"started: {', '.join(cfg.markets)}; {cfg.daily_cap_gb:g} GB a day, {cfg.retention_days} days kept, pauses below {cfg.min_free_gb:g} GB free")
        note(f"finished {json.dumps(asyncio.run(record(cfg, x.minutes, root, state, connect)))}")
        return 0
    except BaseException as e:                                 # including Ctrl-C: the reason it ended is what the log is for
        note(f"stopped by {type(e).__name__}: {str(e)[:200]}\n{traceback.format_exc()[-1500:]}")
        if isinstance(e, Exception):
            return 1                                           # the task or the keepalive starts it again in minutes, not at once
        raise
    finally:
        lock.release()


if __name__ == "__main__":
    raise SystemExit(main())
