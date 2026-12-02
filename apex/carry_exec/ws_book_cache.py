"""Live order books for the pair executor over WebSocket: Binance spot depth20 / bookTicker and Hyperliquid l2Book, read with zero
round trips between a clip's lead and its hedge (the naked-leg window, docs/design/bn_hl_pair_executor.md section 4).

Contract, fail closed. A cached book is served only while
  - its venue's feed is connected (a disconnect drops every book of that venue at once);
  - it is no older than max_book_age_ms (3000) on the LOCAL MONOTONIC receipt clock, the executor's own mono_ms; never the venue's clock
    or the wall clock (GROUND_TRUTH 0: never mix exchange, receipt and PC clocks);
  - every update it came from arrived in order: Binance lastUpdateId / u strictly increasing, Hyperliquid time never decreasing, receipt
    time never decreasing. An out-of-order or duplicate update is dropped and counted, never merged.
Anything else is a miss and the executor reads that venue over REST instead (executor.PairExecutor._refresh_after). Prices and sizes are
exact Decimals parsed from the venues' strings (carry_forward_book.D refuses NaN, Inf, bools and junk) and checked by engine.make_book
(positive, sorted, not crossed).

Threads: one daemon thread per feed writes, the executor's thread reads; one lock guards the map and Books are frozen dataclasses, so a
reader always holds an immutable snapshot. Feeds read public market data only: no key, no signature, no order. Their URLs pass the
gate (testnet always, production hosts only through an open production gate).
"""
from __future__ import annotations

import json
import re
import threading
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from apex.fund import carry_forward_book as cfb

from . import engine as E
from . import gate

DEPTH, BBO = "depth", "bbo"
MAX_BOOK_AGE_MS = 3000
BN_DEPTH_STREAM = "depth20@100ms"
BN_BBO_STREAM = "bookTicker"
MAX_BN_STREAMS = 1024                 # Binance: streams per connection
HL_PING_EVERY_S = 30                  # Hyperliquid closes a connection that has been silent for 60 s
_BN_SYMBOL = re.compile(r"^[A-Z0-9]{2,20}$")
_HL_COIN = re.compile(r"^[A-Za-z0-9]{1,20}$")


@dataclass(frozen=True)
class Entry:
    book: E.Book
    kind: str
    seq: Optional[int] = None         # Binance update id
    exch_ms: Optional[int] = None     # Hyperliquid time (venue clock: compared only with the same venue's earlier times)


# ------------------------------------------------------------------------------------------------ the cache
class BookCache:
    """(venue, symbol, kind) -> the latest in-order book, while that venue's feed is up."""

    def __init__(self, max_age_ms: int = MAX_BOOK_AGE_MS):
        if not 0 < int(max_age_ms) <= MAX_BOOK_AGE_MS:
            raise ValueError(f"max_age_ms must be 1..{MAX_BOOK_AGE_MS}")
        self.max_age_ms = int(max_age_ms)
        self._lock = threading.Lock()
        self._e: Dict[Tuple[str, str, str], Entry] = {}
        self._up: Dict[str, bool] = {}
        self.counts: Dict[str, int] = {"put": 0, "out_of_order": 0, "down_drop": 0, "hit": 0, "miss_down": 0, "miss_absent": 0,
                                       "miss_stale": 0}

    def set_up(self, venue: str, up: bool) -> None:
        with self._lock:
            self._up[venue] = bool(up)
            if not up:
                for k in [k for k in self._e if k[0] == venue]:
                    del self._e[k]

    def is_up(self, venue: str) -> bool:
        with self._lock:
            return self._up.get(venue, False)

    def put(self, venue: str, symbol: str, kind: str, book: E.Book, seq: Optional[int] = None, exch_ms: Optional[int] = None) -> bool:
        """Store one update. False (dropped) when the feed is down or the update is not newer than what is held."""
        if kind not in (DEPTH, BBO):
            raise ValueError(f"unknown book kind {kind!r}")
        key = (venue, symbol, kind)
        with self._lock:
            if not self._up.get(venue, False):
                self.counts["down_drop"] += 1
                return False
            cur = self._e.get(key)
            if cur is not None and (book.recv_ms < cur.book.recv_ms
                                    or (seq is not None and cur.seq is not None and seq <= cur.seq)
                                    or (exch_ms is not None and cur.exch_ms is not None and exch_ms < cur.exch_ms)):
                self.counts["out_of_order"] += 1
                return False
            self._e[key] = Entry(book, kind, seq, exch_ms)
            self.counts["put"] += 1
            return True

    def lookup(self, venue: str, symbol: str, now_ms: int, max_age_ms: Optional[int] = None,
               need_depth: bool = True, min_ts_ms: Optional[int] = None) -> Tuple[Optional[E.Book], str]:
        """(book, "hit") or (None, why: down | absent | stale). need_depth=False also takes a bookTicker (top of book): enough to price a
        hedge or an unwind, which size from the imbalance, not from depth. Depth is preferred whenever it is fresh. When min_ts_ms is set,
        only books received at or after min_ts_ms (local monotonic clock) qualify; earlier pre-fill snapshots miss as stale."""
        lim = self.max_age_ms if max_age_ms is None else min(self.max_age_ms, int(max_age_ms))
        floor = None if min_ts_ms is None else int(min_ts_ms)
        with self._lock:
            if not self._up.get(venue, False):
                self.counts["miss_down"] += 1
                return None, "down"
            seen = False
            for kind in ((DEPTH,) if need_depth else (DEPTH, BBO)):
                e = self._e.get((venue, symbol, kind))
                if e is None:
                    continue
                seen = True
                if 0 <= now_ms - e.book.recv_ms <= lim and (floor is None or e.book.recv_ms >= floor):
                    self.counts["hit"] += 1
                    return e.book, "hit"
            why = "stale" if seen else "absent"
            self.counts["miss_" + why] += 1
            return None, why

    def get(self, venue: str, symbol: str, now_ms: int, max_age_ms: Optional[int] = None, need_depth: bool = True,
            min_ts_ms: Optional[int] = None) -> Optional[E.Book]:
        return self.lookup(venue, symbol, now_ms, max_age_ms, need_depth, min_ts_ms=min_ts_ms)[0]

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            return {"up": dict(sorted(self._up.items())), "books": len(self._e), **self.counts}


# ------------------------------------------------------------------------------------------------ parsers (pure)
def _int(x: Any, what: str) -> int:
    if isinstance(x, bool) or not isinstance(x, int) or x < 0:
        raise E.DataError(f"{what}: not a non-negative integer")
    return x


def parse_bn_depth(data: Any, recv_ms: int) -> Tuple[E.Book, int]:
    """A Binance partial book depth event {"lastUpdateId", "bids": [[px, qty]], "asks": [[px, qty]]}: (book, lastUpdateId)."""
    if not isinstance(data, Mapping) or not isinstance(data.get("bids"), list) or not isinstance(data.get("asks"), list):
        raise E.DataError("depth: unexpected shape")
    seq = _int(data.get("lastUpdateId"), "depth lastUpdateId")
    return E.make_book([(p, q) for p, q in data["bids"]], [(p, q) for p, q in data["asks"]], recv_ms), seq


def parse_bn_book_ticker(data: Any, recv_ms: int) -> Tuple[str, E.Book, int]:
    """A Binance bookTicker event {"u", "s", "b", "B", "a", "A"}: (symbol, one-level book, u)."""
    if not isinstance(data, Mapping) or not isinstance(data.get("s"), str):
        raise E.DataError("bookTicker: unexpected shape")
    seq = _int(data.get("u"), "bookTicker u")
    return data["s"], E.make_book([(data.get("b"), data.get("B"))], [(data.get("a"), data.get("A"))], recv_ms), seq


def parse_bn_combined(frame: Any, recv_ms: int) -> Optional[Tuple[str, str, E.Book, int]]:
    """A combined-stream frame {"stream": "<symbol>@depth20@100ms" | "<symbol>@bookTicker", "data": {...}}: (SYMBOL, kind, book, seq);
    None for any other frame (subscription answers, unknown streams). Raises DataError on a malformed book."""
    if not isinstance(frame, Mapping) or not isinstance(frame.get("stream"), str):
        return None
    name, _, rest = frame["stream"].partition("@")
    symbol = name.upper()
    if not _BN_SYMBOL.fullmatch(symbol):
        return None
    if rest == BN_DEPTH_STREAM:
        book, seq = parse_bn_depth(frame.get("data"), recv_ms)
        return symbol, DEPTH, book, seq
    if rest == BN_BBO_STREAM:
        sym, book, seq = parse_bn_book_ticker(frame.get("data"), recv_ms)
        if sym.upper() != symbol:
            raise E.DataError(f"bookTicker for {sym} on the {symbol} stream")
        return symbol, BBO, book, seq
    return None


def parse_hl_l2(frame: Any, recv_ms: int) -> Optional[Tuple[str, E.Book, int]]:
    """A Hyperliquid {"channel": "l2Book", "data": {"coin", "time", "levels"}}: (coin, book, time); None for any other channel."""
    if not isinstance(frame, Mapping) or frame.get("channel") != "l2Book":
        return None
    data = frame.get("data")
    b = cfb.parse_hl_book(data)
    coin = data.get("coin") if isinstance(data, Mapping) else None
    if not isinstance(coin, str) or not coin:
        raise E.DataError("l2Book: no coin")
    return coin, E.make_book(b["bids"], b["asks"], recv_ms, b["t"]), int(b["t"])


OKX_SNAPSHOT_CHANNELS = ("books5", "bbo-tbt")      # full books on every push: nothing is merged


def _levels(rows: Any, what: str, size_mult: Any = 1) -> List[Tuple[Any, Any]]:
    """[[px, size, ...]] as the venues send them: decimal strings only (a raw float is refused, never rounded through binary)."""
    if not isinstance(rows, list) or not all(isinstance(r, list) and len(r) >= 2 and isinstance(r[0], str) and isinstance(r[1], str)
                                             for r in rows):
        raise E.DataError(f"{what}: unexpected levels")
    return [(r[0], E.D(r[1]) * size_mult) for r in rows]


def _ms(x: Any, what: str) -> int:
    if isinstance(x, str) and x.isascii() and x.isdigit():
        return int(x)
    return _int(x, what)


def parse_okx_books(frame: Any, recv_ms: int, ct_val: Any) -> Optional[Tuple[str, E.Book, int]]:
    """An OKX {"arg": {"channel": "books5" | "bbo-tbt", "instId"}, "data": [{"asks", "bids", "ts", "seqId"}]} push: (instId, book in BASE
    units, seqId). Levels are [px, contracts, _, n]; contracts x ct_val (ctVal, exact) is the base size. None for any other channel."""
    arg = frame.get("arg") if isinstance(frame, Mapping) else None
    if not isinstance(arg, Mapping) or arg.get("channel") not in OKX_SNAPSHOT_CHANNELS:
        return None
    data, inst, ct = frame.get("data"), arg.get("instId"), E.D(ct_val)
    if not isinstance(data, list) or len(data) != 1 or not isinstance(data[0], Mapping) or not isinstance(inst, str) or ct <= 0:
        raise E.DataError("okx books: unexpected shape")
    d = data[0]
    book = E.make_book(_levels(d.get("bids"), "okx bids", ct), _levels(d.get("asks"), "okx asks", ct), recv_ms, _ms(d.get("ts"), "okx ts"))
    return inst, book, _int(d.get("seqId"), "okx seqId")


def parse_bybit_orderbook(frame: Any, recv_ms: int) -> Optional[Tuple[str, E.Book, int]]:
    """A Bybit v5 {"topic": "orderbook.<depth>.<symbol>", "type": "snapshot", "ts", "data": {"s", "b", "a", "u"}} push: (symbol, book,
    u). Linear sizes are base units. A "delta" raises DataError: it is never merged into a cached book. None for any other topic."""
    topic = frame.get("topic") if isinstance(frame, Mapping) else None
    if not isinstance(topic, str) or not topic.startswith("orderbook."):
        return None
    d = frame.get("data")
    if frame.get("type") != "snapshot" or not isinstance(d, Mapping) or topic.rsplit(".", 1)[-1] != d.get("s"):
        raise E.DataError("bybit orderbook: only a snapshot for the topic's own symbol is stored")
    book = E.make_book(_levels(d.get("b"), "bybit bids"), _levels(d.get("a"), "bybit asks"), recv_ms, _ms(frame.get("ts"), "bybit ts"))
    return str(d["s"]), book, _int(d.get("u"), "bybit u")


# ------------------------------------------------------------------------------------------------ feeds
class _Feed:
    """One WebSocket connection in a daemon thread, reconnecting with backoff. Every exit from a connection marks the venue down."""
    venue = ""

    def __init__(self, url: str, cache: BookCache, mono_ms: Callable[[], int], connect: Optional[Callable] = None,
                 backoff_s: Sequence[float] = (1, 2, 5, 10, 30), recv_timeout_s: float = 5.0, log: Callable[[str], None] = lambda s: None):
        self.url, self.cache, self.mono_ms = url, cache, mono_ms
        self.connect = connect
        self.backoff_s = tuple(backoff_s)
        self.recv_timeout_s = float(recv_timeout_s)
        self.log = log
        self.up = False
        self.frames = self.rejected = self.reconnects = 0
        self.last_error = ""
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self.url!r}, up={self.up})"

    def _target(self) -> str:
        return self.url

    def _subscribe(self, ws) -> None:
        return None

    def _idle(self, ws) -> None:
        return None

    def _on_frame(self, frame: Any, recv_ms: int) -> None:
        raise NotImplementedError

    def _connect(self):
        if self.connect is not None:
            return self.connect(self._target())
        from websockets.sync.client import connect
        kw: Dict[str, Any] = {"open_timeout": 10, "close_timeout": 2, "max_size": 2 ** 22}
        if "proxy" in connect.__code__.co_varnames:
            kw["proxy"] = None                                   # never through a proxy (ARCHITECTURE section 9)
        return connect(self._target(), **kw)

    def run_once(self, max_frames: Optional[int] = None) -> None:
        """One connection: subscribe, then store books until it closes (or max_frames, for tests)."""
        ws = self._connect()
        try:
            self._subscribe(ws)
            self.cache.set_up(self.venue, True)
            self.up = True
            n = 0
            while not self._stop.is_set() and (max_frames is None or n < max_frames):
                try:
                    raw = ws.recv(timeout=self.recv_timeout_s)
                except TimeoutError:
                    self._idle(ws)
                    continue
                n += 1
                self.frames += 1
                recv = int(self.mono_ms())
                try:
                    frame = json.loads(raw)
                    self._on_frame(frame, recv)
                except (TypeError, ValueError, KeyError):            # DataError is a ValueError: a bad frame is dropped, never stored
                    self.rejected += 1
                self._idle(ws)
        finally:
            self.up = False
            self.cache.set_up(self.venue, False)
            try:
                ws.close()
            except Exception:                                     # a broken socket: nothing more to do
                pass

    def _loop(self) -> None:
        k = 0
        while not self._stop.is_set():
            try:
                self.run_once()
                k = 0
            except Exception as e:                                # resets are expected; the REST path covers the gap
                self.last_error = type(e).__name__
            self.reconnects += 1
            self._stop.wait(self.backoff_s[min(k, len(self.backoff_s) - 1)])
            k += 1

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name=f"book-feed-{self.venue}", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self.cache.set_up(self.venue, False)

    def status(self) -> Dict[str, Any]:
        return {"up": self.up, "frames": self.frames, "rejected": self.rejected, "reconnects": self.reconnects,
                "last_error": self.last_error}


class BinanceBookFeed(_Feed):
    """Binance spot: <symbol>@depth20@100ms (top 20, as the REST read) and <symbol>@bookTicker (real-time top of book) per symbol, on one
    combined-stream connection."""
    venue = E.BN

    def __init__(self, url: str, symbols: Sequence[str], cache: BookCache, mono_ms: Callable[[], int], bbo: bool = True, **kw):
        if not gate.bn_stream_allowed(url):
            raise gate.GateRefused(f"Binance stream URL not allowed in this build: {url!r}")
        syms = sorted({str(s) for s in symbols})
        bad = [s for s in syms if not _BN_SYMBOL.fullmatch(s)]
        if bad or not syms:
            raise ValueError(f"Binance symbols must match {_BN_SYMBOL.pattern}: {bad or 'none given'}")
        self.symbols = tuple(syms)
        self.streams = tuple(f"{s.lower()}@{BN_DEPTH_STREAM}" for s in syms) + (tuple(f"{s.lower()}@{BN_BBO_STREAM}" for s in syms) if bbo else ())
        if len(self.streams) > MAX_BN_STREAMS:
            raise ValueError(f"more than {MAX_BN_STREAMS} streams on one connection")
        super().__init__(url, cache, mono_ms, **kw)

    def _target(self) -> str:
        return self.url + "?streams=" + "/".join(self.streams)    # built from the gate-checked base and checked symbols only

    def _on_frame(self, frame: Any, recv_ms: int) -> None:
        got = parse_bn_combined(frame, recv_ms)
        if got is None:
            return
        symbol, kind, book, seq = got
        if symbol not in self.symbols or not self.cache.put(E.BN, symbol, kind, book, seq=seq):
            self.rejected += 1


class HlBookFeed(_Feed):
    """Hyperliquid: one l2Book subscription per coin, and a ping whenever the connection has been quiet for HL_PING_EVERY_S."""
    venue = E.HL

    def __init__(self, url: str, coins: Sequence[str], cache: BookCache, mono_ms: Callable[[], int], ping_every_s: float = HL_PING_EVERY_S,
                 **kw):
        if not gate.hl_ws_allowed(url):
            raise gate.GateRefused(f"Hyperliquid WS URL not allowed in this build: {url!r}")
        cs = sorted({str(c) for c in coins})
        bad = [c for c in cs if not _HL_COIN.fullmatch(c)]
        if bad or not cs:
            raise ValueError(f"Hyperliquid coins must match {_HL_COIN.pattern}: {bad or 'none given'}")
        self.coins = tuple(cs)
        self.ping_every_ms = int(float(ping_every_s) * 1000)
        self._last_sent_ms = 0
        super().__init__(url, cache, mono_ms, **kw)

    def _subscribe(self, ws) -> None:
        for c in self.coins:
            ws.send(json.dumps({"method": "subscribe", "subscription": {"type": "l2Book", "coin": c}}, separators=(",", ":")))
        self._last_sent_ms = int(self.mono_ms())

    def _idle(self, ws) -> None:
        now = int(self.mono_ms())
        if now - self._last_sent_ms >= self.ping_every_ms:
            ws.send(json.dumps({"method": "ping"}))
            self._last_sent_ms = now

    def _on_frame(self, frame: Any, recv_ms: int) -> None:
        got = parse_hl_l2(frame, recv_ms)
        if got is None:
            return
        coin, book, t = got
        if coin not in self.coins or not self.cache.put(E.HL, coin, DEPTH, book, exch_ms=t):
            self.rejected += 1


def feed_urls(env: str) -> Tuple[str, str]:
    return (gate.BN_PRODUCTION_STREAM, gate.HL_PRODUCTION_WS) if env == gate.PRODUCTION else (gate.BN_TESTNET_STREAM, gate.HL_TESTNET_WS)


def build_feeds(env: str, bn_symbols: Sequence[str], hl_coins: Sequence[str], cache: BookCache, mono_ms: Callable[[], int],
                connect: Optional[Callable] = None, log: Callable[[str], None] = lambda s: None) -> List[_Feed]:
    """The two feeds for one executor (not started). Gate-checked URLs for the env; connect is injectable for tests."""
    bn_url, hl_url = feed_urls(env)
    out: List[_Feed] = []
    if bn_symbols:
        out.append(BinanceBookFeed(bn_url, bn_symbols, cache, mono_ms, connect=connect, log=log))
    if hl_coins:
        out.append(HlBookFeed(hl_url, hl_coins, cache, mono_ms, connect=connect, log=log))
    return out
