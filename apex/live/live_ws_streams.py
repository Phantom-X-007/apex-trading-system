"""Mainnet WebSocket multiplexer: top-of-book quotes, private order/fill updates and margin reads from HyperLiquid, Binance (USD-M and
spot), Bybit V5, OKX V5, Deribit V2, Polymarket CLOB and Coinbase Advanced, kept in one thread-safe in-memory cache that the dispatcher
and the fleet runtime read without a network call.

Not wired anywhere. No live entry point imports this module (tests/test_live_reachability.py); it sends no order and holds no order
authority, so LIVE_ORDER_CAPABLE is False and that is literally true. Wiring a runner into a live process is the owner's Lane B step.

STRICT_MAINNET_ONLY. validate_mainnet_wss_url takes wss:// on an allowlisted production host only (MAINNET_WSS_HOSTS), on port 443 or
the venue's documented alternative (8443 OKX, 9443 Binance spot), with no userinfo, no fragment, no IP literal and no testnet, demo,
sandbox, paper, devnet or simulated marker anywhere in it. There is no testnet switch.

Clocks (GROUND_TRUTH 0.2, never mixed)
  ts_ms      this PC's receipt time of the frame (the runner stamps it, tests pass it). Every freshness decision uses it, against a
             now_ms read from the same clock.
  exch_ts_ms the venue's own stamp. Kept for audit and compared only with another exch_ts_ms of the same venue and symbol (a frame
             older than the one already held is dropped as out of order); never compared with ts_ms or now_ms.

Fail closed. get_fresh_quote returns None for a quote that is missing, older than max_age_ms, stamped in the future (this PC's clock
stepped back), crossed or locked (bid >= ask), ambiguous (one symbol on two markets and no market named), or sitting on a stream whose
sequence has a gap that no snapshot has repaired yet. A venue quote that fails validation (NaN, Inf, zero, negative, crossed) removes
the quote held for that market, so the last good price is never served past the venue's own bad one. get_fresh_margin returns None for a
read that is stale, in the future, or incomplete (a venue frame that carries balances without the margin in use, or a non-USD account).

Sequence state, per (venue, stream key)
  FIRST   the first number seen sets the baseline (also after reset_sequences, which the runner calls on every connect).
  OK      contiguous streams: seq == last + 1 (or prev_seq == last when the venue sends its own prev); monotonic streams: seq > last.
  STALE   seq <= last: a duplicate or a reordered frame. Its quotes are dropped; the baseline does not move.
  GAP     anything else on a contiguous stream: frames were missed. The stream is marked gapped (its quotes are refused), the gap is
          counted and returned so the runner resyncs (reconnect -> the venue's own snapshot). A later SNAPSHOT frame on that stream
          clears it; a delta never does.

Order lifecycle (get_order_status): keyed by cloid (or by the venue order id when the venue has no client id, as Polymarket), the
venue order id aliased to it. A final state (filled, canceled, rejected, expired) is sticky: a late "open" never revives it. Filled size
is max(the venue's own cumulative figure, the sum of distinct fills), each fill counted once by its fill id. The answer has the shape the
transports' lookups return ({"status", "filled_qty"}), stamped with its source "ws".

Failure modes: disconnect -> marked disconnected at once, reconnect with exponential backoff and jitter, sequences reset; silence for two
ping intervals -> the socket is treated as dead and reopened; an unreadable frame -> counted and skipped, the connection kept; a crash ->
nothing persisted here (the cache is rebuilt from the venues' snapshots on the next connect, the rails' journals stay authoritative).
"""
from __future__ import annotations

import asyncio
import base64
import calendar
import hashlib
import hmac
import json
import random
import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field, replace
from decimal import Decimal, localcontext
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union
from urllib.parse import urlsplit

from .hl_universal_transport import EXACT, DisarmedHttpBlocked, MalformedVenueResponse, VenueMarginSnapshot, parse_venue_json, to_dec, wire

LIVE_ORDER_CAPABLE = False            # market data and order/fill/margin READS only; no live entry point imports this module
EXECUTION_MODE = "READ_ONLY_STREAMS"
STRICT_MAINNET_ONLY = True
TESTNET_ALLOWED = False
NETWORK_MAINNET = "MAINNET"           # top_profit_live_dispatcher.NETWORK_MAINNET

HYPERLIQUID, BINANCE, BYBIT, OKX, DERIBIT, POLYMARKET, COINBASE = (
    "hyperliquid", "binance", "bybit", "okx", "deribit", "polymarket", "coinbase_adv")
LIVE_WS_VENUES = (HYPERLIQUID, BINANCE, BYBIT, OKX, DERIBIT, POLYMARKET, COINBASE)
PERP, SPOT, FUTURE, OPTION, BINARY = "perp", "spot", "future", "option", "binary"
MARKETS = frozenset({PERP, SPOT, FUTURE, OPTION, BINARY})

MAINNET_WSS_HOSTS = frozenset({
    "api.hyperliquid.xyz",                     # wss://api.hyperliquid.xyz/ws
    "fstream.binance.com",                     # USD-M market and user streams
    "stream.binance.com",                      # spot market and user streams
    "stream.bybit.com",                        # /v5/public/{linear,spot}, /v5/private
    "ws.okx.com",                              # :8443/ws/v5/{public,private}
    "advanced-trade-ws.coinbase.com",
    "www.deribit.com",                         # /ws/api/v2
    "ws-subscriptions-clob.polymarket.com",    # /ws/market, /ws/user
})
WSS_PORTS = frozenset({443, 8443, 9443})
VENUE_HOSTS: Dict[str, frozenset] = {
    HYPERLIQUID: frozenset({"api.hyperliquid.xyz"}), BINANCE: frozenset({"fstream.binance.com", "stream.binance.com"}),
    BYBIT: frozenset({"stream.bybit.com"}), OKX: frozenset({"ws.okx.com"}), DERIBIT: frozenset({"www.deribit.com"}),
    POLYMARKET: frozenset({"ws-subscriptions-clob.polymarket.com"}), COINBASE: frozenset({"advanced-trade-ws.coinbase.com"}),
}
DEFAULT_QUOTE_MAX_AGE_MS = 3_000
DEFAULT_MARGIN_MAX_AGE_MS = 10_000
MAX_FUTURE_SKEW_MS = 250              # ts_ms and now_ms are the same clock: anything further ahead means the clock stepped back
STALE_CONNECTION_MS = 30_000
MAX_ORDERS_TRACKED = 10_000
MAX_FILL_IDS_PER_ORDER = 512
MAX_FRAME_CHARS = 2_000_000
USD_LIKE = frozenset({"USD", "USDC", "USDT"})

# Not read from the venues' own pages for this PR (carried from APEX's REST transports, the venues' changelogs as remembered, and
# public client libraries): confirm each against a mainnet read-only session before a runner is wired.
UNVERIFIED_VENUE_SPECS = (
    "hyperliquid: webData2.clearinghouseState.marginSummary {accountValue,totalMarginUsed} as the margin push; l2Book carries no seq",
    "binance: bookTicker 'u' increases but is not contiguous (monotonic check only); ACCOUNT_UPDATE carries balances, not margin in use",
    "bybit: orderbook.1 delta 'u' is contiguous per topic and 'u'=1 or type=snapshot restarts it; wallet totalInitialMargin is USD",
    "okx: bbo-tbt pushes a full best bid/offer with an increasing seqId (prevSeqId when present); SWAP sizes are contracts",
    "deribit: user.portfolio.{currency} equity/initial_margin are in that currency (only usdc/usdt are USD-like here)",
    "polymarket: price_change carries price_changes[{asset_id,price,size,side}] (older pushes: asset_id + changes[]); no client id",
    "coinbase: sequence_num is contiguous per connection across channels; user channel orders carry client_order_id",
)

_SYMBOL = re.compile(r"[A-Za-z0-9@:_./-]{1,100}")
_CLOID = re.compile(r"[A-Za-z0-9:_.-]{1,80}")         # Polymarket order ids are 0x + 64 hex
_TEST_MARKER = re.compile(r"(?i)(testnet|test\.|-test|sandbox|demo|paper|devnet|simulated|wspap)")
_URL_SAFE = re.compile(r"[A-Za-z0-9/_.~:=&%,@+-]*")
_ISO = re.compile(r"(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.(\d{1,9}))?Z")

ORDER_STATUSES = frozenset({"open", "partially_filled", "filled", "canceled", "rejected", "expired", "triggered", "unknown"})
FINAL_STATUSES = frozenset({"filled", "canceled", "rejected", "expired"})


class WsUrlRefused(ValueError):
    """A WebSocket URL that is not wss:// on an allowlisted mainnet host (the message never repeats a query string)."""


class MalformedFrame(MalformedVenueResponse):
    """A frame that is not the venue's documented shape: counted and skipped, never read as a quote, a fill or a balance."""


class WsNetworkDisabled(DisarmedHttpBlocked):
    """allow_network is not True: the runner opens no connection."""


# ------------------------------------------------------------------------------------------------ URL allowlist
def validate_mainnet_wss_url(url: Any, *, venue: Optional[str] = None) -> str:
    """url when it is wss:// on a mainnet production host (of `venue`, when named); WsUrlRefused otherwise. Nothing is resolved or
    opened: the check is on the text, so a private IP, a userinfo trick or a look-alike host never reaches a resolver."""
    if not isinstance(url, str) or not url or len(url) > 2_048 or any(c.isspace() or ord(c) < 0x20 or c == "\\" for c in url):
        raise WsUrlRefused("URL must be a non-empty printable string without spaces or backslashes")
    try:
        u = urlsplit(url)
        port = u.port
    except ValueError:
        raise WsUrlRefused("URL does not parse") from None
    host = (u.hostname or "").rstrip(".")
    if u.scheme != "wss":
        raise WsUrlRefused(f"scheme {u.scheme[:10]!r} refused: wss:// only")
    if u.username is not None or u.password is not None or "@" in u.netloc:
        raise WsUrlRefused("userinfo in the URL is refused")
    if u.fragment:
        raise WsUrlRefused("a fragment is refused")
    if _TEST_MARKER.search(url):
        raise WsUrlRefused("testnet / demo / sandbox / paper endpoints are refused: STRICT_MAINNET_ONLY")
    if host not in MAINNET_WSS_HOSTS:
        raise WsUrlRefused(f"host {host[:60]!r} is not an allowlisted mainnet WebSocket host")
    if venue is not None and host not in VENUE_HOSTS.get(venue, frozenset()):
        raise WsUrlRefused(f"host {host[:60]!r} is not {str(venue)[:20]}'s")
    if port is not None and port not in WSS_PORTS:
        raise WsUrlRefused(f"port {port} refused (443, 8443, 9443)")
    if not _URL_SAFE.fullmatch(u.path) or not _URL_SAFE.fullmatch(u.query):
        raise WsUrlRefused("path or query carries characters outside the URL-safe set")
    return url


def url_host(url: str) -> str:
    """The host alone: what a log line or a health read may show of a URL (a Binance user-stream path carries its listen key)."""
    return (urlsplit(url).hostname or "?") if isinstance(url, str) else "?"


# ------------------------------------------------------------------------------------------------ exact values
def _dec(x: Any, name: str) -> Decimal:
    try:
        return to_dec(x, name)
    except ValueError as e:
        raise MalformedFrame(str(e)) from None


def _pos(x: Any, name: str) -> Decimal:
    d = _dec(x, name)
    if d <= 0:
        raise MalformedFrame(f"{name}: not above zero")
    return d


def _nonneg(x: Any, name: str) -> Decimal:
    d = _dec(x, name)
    if d < 0:
        raise MalformedFrame(f"{name}: below zero")
    return d


def _opt_nonneg(x: Any, name: str) -> Optional[Decimal]:
    return None if x is None or x == "" else _nonneg(x, name)


def _ms(x: Any, name: str = "time") -> int:
    """A venue's ms stamp (int, digit string or an integral Decimal) as an int; MalformedFrame otherwise."""
    if type(x) is int and 0 < x < 10 ** 14:
        return x
    if isinstance(x, str) and x.isdigit() and 0 < len(x) <= 14:
        return int(x)
    if isinstance(x, Decimal) and x.is_finite() and x == x.to_integral_value() and 0 < x < 10 ** 14:
        return int(x)
    raise MalformedFrame(f"{name}: not a time in ms")


def _opt_ms(x: Any) -> Optional[int]:
    try:
        return None if x is None or x == "" else _ms(x)
    except MalformedFrame:
        return None


def iso_to_ms(s: Any) -> Optional[int]:
    """'2026-12-04T10:00:00.123456789Z' -> ms since the epoch, integer arithmetic only. None when it is not that shape."""
    m = _ISO.fullmatch(s) if isinstance(s, str) else None
    if m is None:
        return None
    y, mo, d, hh, mi, ss = (int(g) for g in m.groups()[:6])
    frac = (m.group(7) or "0").ljust(3, "0")[:3]
    try:
        return calendar.timegm((y, mo, d, hh, mi, ss, 0, 0, 0)) * 1000 + int(frac)
    except (ValueError, OverflowError):
        return None


def _sym(x: Any, name: str = "symbol") -> str:
    if not isinstance(x, str) or not _SYMBOL.fullmatch(x):
        raise MalformedFrame(f"{name}: not a market id")
    return x


def _cloid(x: Any) -> Optional[str]:
    return x if isinstance(x, str) and _CLOID.fullmatch(x) else None


def _oid(x: Any) -> Optional[str]:
    if type(x) is int and x >= 0:
        return str(x)
    if isinstance(x, Decimal) and x.is_finite() and x == x.to_integral_value() and x >= 0:
        return str(int(x))
    return x if isinstance(x, str) and _CLOID.fullmatch(x) else None


# ------------------------------------------------------------------------------------------------ events
@dataclass(frozen=True)
class LiveQuoteSnapshot:
    """One market's best bid and offer. Exact Decimal prices and sizes (sizes in the venue's own unit: contracts for an OKX SWAP),
    bid < ask strictly, ts_ms this PC's receipt time, exch_ts_ms the venue's own stamp, seq the venue's update number when it has one."""
    venue: str
    symbol: str
    bid: Decimal
    ask: Decimal
    bid_sz: Decimal
    ask_sz: Decimal
    ts_ms: int
    seq: Optional[int] = None
    market: str = PERP
    exch_ts_ms: Optional[int] = None
    stream_key: str = ""
    snapshot: bool = True

    def __post_init__(self) -> None:
        if self.venue not in LIVE_WS_VENUES:
            raise MalformedFrame(f"unknown venue {str(self.venue)[:20]!r}")
        if self.market not in MARKETS:
            raise MalformedFrame(f"unknown market {str(self.market)[:12]!r}")
        _sym(self.symbol)
        for name in ("bid", "ask", "bid_sz", "ask_sz"):
            v = getattr(self, name)
            if not isinstance(v, Decimal) or not v.is_finite() or v <= 0:
                raise MalformedFrame(f"{self.symbol} {name}: must be a finite Decimal above zero")
        if self.bid >= self.ask:
            raise MalformedFrame(f"{self.symbol}: crossed or locked book (bid {wire(self.bid)} >= ask {wire(self.ask)})")
        if type(self.ts_ms) is not int or self.ts_ms <= 0:
            raise MalformedFrame("ts_ms must be a positive int")
        if self.seq is not None and (type(self.seq) is not int or self.seq < 0):
            raise MalformedFrame("seq must be a non-negative int or None")
        if self.exch_ts_ms is not None and (type(self.exch_ts_ms) is not int or self.exch_ts_ms <= 0):
            raise MalformedFrame("exch_ts_ms must be a positive int or None")
        if not isinstance(self.stream_key, str) or not isinstance(self.snapshot, bool):
            raise MalformedFrame("stream_key must be a str and snapshot a bool")
        if not self.stream_key:
            object.__setattr__(self, "stream_key", f"bbo:{self.market}:{self.symbol}")

    @property
    def mid(self) -> Decimal:
        with localcontext(EXACT):
            return (self.bid + self.ask) / 2

    def as_dispatcher_quote(self) -> Dict[str, Any]:
        """The mapping TopProfitLiveDispatcher._quote reads: bid, ask, recv_ms on this PC's clock, network MAINNET."""
        return {"bid": wire(self.bid), "ask": wire(self.ask), "recv_ms": self.ts_ms, "network": NETWORK_MAINNET,
                "venue": self.venue, "market": self.market}


@dataclass(frozen=True)
class LiveOrderEvent:
    """An order update (event 'order': status and the venue's cumulative fill) or a single fill (event 'fill': fill_qty at fill_price,
    fill_id the venue's trade id). Exact Decimal; ts_ms receipt time on this PC."""
    venue: str
    symbol: str
    order_status: str
    ts_ms: int
    cloid: Optional[str] = None
    venue_order_id: Optional[str] = None
    event: str = "order"
    side: Optional[str] = None
    fill_qty: Decimal = Decimal(0)
    fill_price: Optional[Decimal] = None
    cum_filled_qty: Optional[Decimal] = None
    fill_id: Optional[str] = None
    exch_ts_ms: Optional[int] = None

    def __post_init__(self) -> None:
        if self.venue not in LIVE_WS_VENUES:
            raise MalformedFrame(f"unknown venue {str(self.venue)[:20]!r}")
        _sym(self.symbol)
        if self.order_status not in ORDER_STATUSES:
            raise MalformedFrame(f"order_status {str(self.order_status)[:20]!r} is not a normalised status")
        if self.event not in ("order", "fill"):
            raise MalformedFrame("event must be 'order' or 'fill'")
        if self.cloid is None and self.venue_order_id is None:
            raise MalformedFrame("an order event needs a cloid or a venue order id")
        if self.side not in (None, "buy", "sell"):
            raise MalformedFrame("side must be 'buy', 'sell' or None")
        for name in ("fill_qty", "cum_filled_qty", "fill_price"):
            v = getattr(self, name)
            if v is not None and (not isinstance(v, Decimal) or not v.is_finite() or v < 0):
                raise MalformedFrame(f"{name}: must be a finite non-negative Decimal")
        if self.event == "fill" and (self.fill_qty <= 0 or self.fill_price is None or self.fill_price <= 0):
            raise MalformedFrame("a fill needs a size and a price above zero")
        if type(self.ts_ms) is not int or self.ts_ms <= 0:
            raise MalformedFrame("ts_ms must be a positive int")


@dataclass(frozen=True)
class LiveMarginEvent:
    """An account read: equity, margin in use and margin available, exact Decimal in `currency`. margin_used None means the venue's push
    carried balances only (complete False): such a read is kept for health but never served as a margin snapshot."""
    venue: str
    equity: Decimal
    margin_used: Optional[Decimal]
    available_margin: Optional[Decimal]
    ts_ms: int
    currency: str = "USD"
    exch_ts_ms: Optional[int] = None
    account: str = ""

    def __post_init__(self) -> None:
        if self.venue not in LIVE_WS_VENUES:
            raise MalformedFrame(f"unknown venue {str(self.venue)[:20]!r}")
        for name in ("equity", "margin_used", "available_margin"):
            v = getattr(self, name)
            if v is not None and (not isinstance(v, Decimal) or not v.is_finite()):
                raise MalformedFrame(f"{name}: must be a finite Decimal")
        if self.equity < 0 or (self.margin_used is not None and self.margin_used < 0):
            raise MalformedFrame("equity and margin in use cannot be negative")
        if type(self.ts_ms) is not int or self.ts_ms <= 0:
            raise MalformedFrame("ts_ms must be a positive int")
        if not isinstance(self.currency, str) or not re.fullmatch(r"[A-Z0-9]{1,12}", self.currency):
            raise MalformedFrame("currency must be an upper-case code")

    @property
    def complete(self) -> bool:
        return self.margin_used is not None and self.currency in USD_LIKE and self.equity > 0


@dataclass(frozen=True)
class SeqCheck:
    """One sequence number to check before a frame's quotes are applied. contiguous: seq must be last + 1 (or prev_seq == last);
    otherwise it must only increase. reset: a snapshot restarts the count (no gap is possible)."""
    stream_key: str
    seq: int
    prev_seq: Optional[int] = None
    contiguous: bool = True
    reset: bool = False


@dataclass(frozen=True)
class ParsedFrame:
    quotes: Tuple[LiveQuoteSnapshot, ...] = ()
    invalid_quotes: Tuple[Tuple[str, str, str], ...] = ()          # (market, symbol, reason): drop what is held for it
    orders: Tuple[LiveOrderEvent, ...] = ()
    margins: Tuple[LiveMarginEvent, ...] = ()
    mids: Tuple[Tuple[str, Decimal], ...] = ()
    seq_checks: Tuple[SeqCheck, ...] = ()
    replies: Tuple[str, ...] = ()                                  # text to send back at once (pong, heartbeat answers)
    control: str = ""                                              # subscribed | pong | auth_ok | error:<code> | heartbeat | ignored
    recv_ms: int = 0                                               # this PC's receipt time (VenueFrameParser.parse stamps it)


# ------------------------------------------------------------------------------------------------ the cache
@dataclass
class _OrderRecord:
    venue: str
    symbol: str
    status: str
    cloid: Optional[str]
    venue_order_id: Optional[str]
    side: Optional[str]
    ts_ms: int
    venue_cum: Decimal = Decimal(0)
    fill_sum: Decimal = Decimal(0)
    fill_notional: Decimal = Decimal(0)
    fill_ids: "OrderedDict[str, None]" = field(default_factory=OrderedDict)

    def filled(self) -> Decimal:
        return max(self.venue_cum, self.fill_sum)


@dataclass
class _VenueHealth:
    connected: bool = False
    connects: int = 0
    reconnects: int = 0
    messages: int = 0
    rejected_frames: int = 0
    invalid_quotes: int = 0
    out_of_order: int = 0
    gaps: int = 0
    resyncs: int = 0
    errors: int = 0
    last_msg_ms: int = 0
    last_connect_ms: int = 0


class LiveVenueStateCache:
    """The one in-memory store every runner writes and every reader asks. All reads and writes hold one lock; a read is a dict lookup
    and a few comparisons, no I/O. Nothing here is persisted or holds a credential."""

    def __init__(self, *, max_future_skew_ms: int = MAX_FUTURE_SKEW_MS, stale_connection_ms: int = STALE_CONNECTION_MS,
                 max_orders: int = MAX_ORDERS_TRACKED):
        for name, v, lo, hi in (("max_future_skew_ms", max_future_skew_ms, 0, 5_000),
                                ("stale_connection_ms", stale_connection_ms, 1_000, 600_000), ("max_orders", max_orders, 10, 1_000_000)):
            if type(v) is not int or not lo <= v <= hi:
                raise ValueError(f"{name} must be an int from {lo} to {hi}")
        self.max_future_skew_ms, self.stale_connection_ms, self.max_orders = max_future_skew_ms, stale_connection_ms, max_orders
        self._lock = threading.RLock()
        self._quotes: Dict[Tuple[str, str, str], LiveQuoteSnapshot] = {}       # (venue, market, symbol)
        self._by_symbol: Dict[Tuple[str, str], set] = {}                        # (venue, symbol) -> markets held
        self._mids: Dict[Tuple[str, str], Tuple[Decimal, int]] = {}
        self._margins: Dict[str, LiveMarginEvent] = {}
        self._orders: "OrderedDict[Tuple[str, str], _OrderRecord]" = OrderedDict()
        self._oid_alias: Dict[Tuple[str, str], Tuple[str, str]] = {}
        self._seq: Dict[Tuple[str, str], int] = {}
        self._gapped: Dict[Tuple[str, str], int] = {}                           # (venue, stream) -> gap count while unrepaired
        self._health: Dict[str, _VenueHealth] = {v: _VenueHealth() for v in LIVE_WS_VENUES}

    # ------------------------------------------------------------------ connection bookkeeping (the runner calls these)
    def _h(self, venue: str) -> _VenueHealth:
        if venue not in self._health:
            raise ValueError(f"unknown venue {str(venue)[:20]!r}")
        return self._health[venue]

    def mark_connected(self, venue: str, connected: bool, now_ms: int) -> None:
        with self._lock:
            h = self._h(venue)
            if connected:
                h.connects += 1
                h.reconnects += 1 if h.connects > 1 else 0
                h.last_connect_ms = now_ms
            h.connected = bool(connected)

    def note_message(self, venue: str, now_ms: int) -> None:
        with self._lock:
            h = self._h(venue)
            h.messages += 1
            h.last_msg_ms = max(h.last_msg_ms, now_ms)

    def note_rejected_frame(self, venue: str) -> None:
        with self._lock:
            self._h(venue).rejected_frames += 1

    def note_error(self, venue: str) -> None:
        with self._lock:
            self._h(venue).errors += 1

    def note_resync(self, venue: str) -> None:
        with self._lock:
            self._h(venue).resyncs += 1

    def reset_sequences(self, venue: str) -> None:
        """A new connection: every stream of the venue starts a fresh baseline. Gapped streams stay gapped until their snapshot."""
        with self._lock:
            self._h(venue)
            for k in [k for k in self._seq if k[0] == venue]:
                del self._seq[k]

    # ------------------------------------------------------------------ sequences
    def _seq_verdict(self, venue: str, chk: SeqCheck) -> str:
        key = (venue, chk.stream_key)
        last = self._seq.get(key)
        if chk.reset or last is None:
            self._seq[key] = chk.seq
            return "first"
        if chk.prev_seq is not None and chk.prev_seq == last:
            self._seq[key] = chk.seq
            return "ok"
        if chk.seq <= last:
            return "stale"
        self._seq[key] = chk.seq
        if chk.prev_seq is None and (not chk.contiguous or chk.seq == last + 1):
            return "ok"
        self._gapped[key] = self._gapped.get(key, 0) + 1
        self._h(venue).gaps += 1
        return "gap"

    def detect_sequence_gap(self, venue: str, stream_key: str, seq: int, *, prev_seq: Optional[int] = None,
                            contiguous: bool = True) -> bool:
        """True when frames were missed on (venue, stream_key): the stream is marked gapped (its quotes are refused until a snapshot)
        and the caller resyncs. A duplicate or reordered number is not a gap (False) and leaves the baseline where it was."""
        if type(seq) is not int or seq < 0 or (prev_seq is not None and type(prev_seq) is not int):
            raise ValueError("seq and prev_seq must be ints")
        with self._lock:
            self._h(venue)
            return self._seq_verdict(venue, SeqCheck(stream_key, seq, prev_seq, contiguous)) == "gap"

    def gapped_streams(self, venue: str) -> Tuple[str, ...]:
        with self._lock:
            return tuple(sorted(s for (v, s) in self._gapped if v == venue))

    # ------------------------------------------------------------------ writes
    def apply_frame(self, venue: str, frame: ParsedFrame) -> Tuple[str, ...]:
        """Applies one parsed frame atomically. Returns the stream keys that just went into a gap (the runner resyncs them)."""
        gaps: List[str] = []
        with self._lock:
            h = self._h(venue)
            stale_streams = set()
            for chk in frame.seq_checks:
                verdict = self._seq_verdict(venue, chk)
                if verdict == "gap":
                    gaps.append(chk.stream_key)
                elif verdict == "stale":
                    stale_streams.add(chk.stream_key)
                    h.out_of_order += 1
            for market, symbol, _reason in frame.invalid_quotes:
                h.invalid_quotes += 1
                self._drop_quote(venue, market, symbol)
            for q in frame.quotes:
                if q.venue == venue and q.stream_key not in stale_streams:
                    self._apply_quote(q)
            for sym, mid in frame.mids:
                if frame.recv_ms > 0:
                    self._mids[(venue, sym)] = (mid, frame.recv_ms)
            for e in frame.orders:
                if e.venue == venue:
                    self._apply_order(e)
            for m in frame.margins:
                if m.venue == venue:
                    self._apply_margin(m)
        return tuple(gaps)

    def apply_quote(self, q: LiveQuoteSnapshot) -> bool:
        with self._lock:
            return self._apply_quote(q)

    def _drop_quote(self, venue: str, market: str, symbol: str) -> None:
        if self._quotes.pop((venue, market, symbol), None) is not None:
            ms = self._by_symbol.get((venue, symbol))
            if ms is not None:
                ms.discard(market)
                if not ms:
                    del self._by_symbol[(venue, symbol)]

    def _apply_quote(self, q: LiveQuoteSnapshot) -> bool:
        key = (q.venue, q.market, q.symbol)
        gkey = (q.venue, q.stream_key)
        if gkey in self._gapped:
            if not q.snapshot:
                return False                                # a delta never repairs a gap
            del self._gapped[gkey]
        old = self._quotes.get(key)
        if old is not None and q.exch_ts_ms is not None and old.exch_ts_ms is not None and q.exch_ts_ms < old.exch_ts_ms:
            self._h(q.venue).out_of_order += 1
            return False
        self._quotes[key] = q
        self._by_symbol.setdefault((q.venue, q.symbol), set()).add(q.market)
        return True

    def apply_margin(self, m: LiveMarginEvent) -> None:
        with self._lock:
            self._apply_margin(m)

    def _apply_margin(self, m: LiveMarginEvent) -> None:
        old = self._margins.get(m.venue)
        if old is not None and m.exch_ts_ms is not None and old.exch_ts_ms is not None and m.exch_ts_ms < old.exch_ts_ms:
            self._h(m.venue).out_of_order += 1
            return
        if old is not None and old.complete and not m.complete and m.ts_ms - old.ts_ms < DEFAULT_MARGIN_MAX_AGE_MS:
            # a balances-only push does not displace a complete read; it ages out on its own
            return
        self._margins[m.venue] = m

    def apply_order_event(self, e: LiveOrderEvent) -> None:
        with self._lock:
            self._apply_order(e)

    def _order_key(self, e: LiveOrderEvent) -> Tuple[str, str]:
        if e.cloid is not None:
            key = (e.venue, e.cloid)
            if e.venue_order_id is not None:
                alias = self._oid_alias.get((e.venue, e.venue_order_id))
                if (alias is not None and alias != key and alias in self._orders and alias[1].startswith("oid:")
                        and key not in self._orders):
                    rec = self._orders.pop(alias)                   # an id-only record learns its cloid
                    rec.cloid = e.cloid
                    self._orders[key] = rec
                self._oid_alias[(e.venue, e.venue_order_id)] = key
            return key
        alias = self._oid_alias.get((e.venue, e.venue_order_id or ""))
        if alias is not None:
            return alias
        key = (e.venue, f"oid:{e.venue_order_id}")
        self._oid_alias[(e.venue, e.venue_order_id or "")] = key
        return key

    def _apply_order(self, e: LiveOrderEvent) -> None:
        key = self._order_key(e)
        rec = self._orders.get(key)
        if rec is None:
            rec = _OrderRecord(e.venue, e.symbol, "open" if e.event == "fill" else e.order_status, e.cloid, e.venue_order_id, e.side,
                               e.ts_ms)
            self._orders[key] = rec
            self._evict()
        else:
            self._orders.move_to_end(key)
        rec.ts_ms = max(rec.ts_ms, e.ts_ms)
        rec.venue_order_id = rec.venue_order_id or e.venue_order_id
        rec.side = rec.side or e.side
        with localcontext(EXACT):
            if e.cum_filled_qty is not None:
                rec.venue_cum = max(rec.venue_cum, e.cum_filled_qty)
            if e.event == "fill" and e.fill_price is not None:
                fid = e.fill_id or f"{e.exch_ts_ms}:{wire(e.fill_qty)}@{wire(e.fill_price)}"
                if fid not in rec.fill_ids:
                    rec.fill_ids[fid] = None
                    if len(rec.fill_ids) > MAX_FILL_IDS_PER_ORDER:
                        rec.fill_ids.popitem(last=False)
                    rec.fill_sum += e.fill_qty
                    rec.fill_notional += e.fill_qty * e.fill_price
        if e.event == "order" and rec.status not in FINAL_STATUSES:
            rec.status = e.order_status                     # the first final state wins: nothing rewrites it afterwards

    def _evict(self) -> None:
        while len(self._orders) > self.max_orders:
            victim = next((k for k, r in self._orders.items() if r.status in FINAL_STATUSES), None)
            if victim is None:
                victim = next(iter(self._orders))
            rec = self._orders.pop(victim)
            if rec.venue_order_id is not None:
                self._oid_alias.pop((rec.venue, rec.venue_order_id), None)

    # ------------------------------------------------------------------ reads (fail closed)
    def get_fresh_quote(self, venue: str, symbol: str, now_ms: int, max_age_ms: int = DEFAULT_QUOTE_MAX_AGE_MS, *,
                        market: Optional[str] = None) -> Optional[LiveQuoteSnapshot]:
        """The quote when it is fresh and sound; None when missing, stale, from the future, crossed, ambiguous or on a gapped stream."""
        if type(now_ms) is not int or type(max_age_ms) is not int or max_age_ms < 0:
            return None
        with self._lock:
            if market is None:
                ms = self._by_symbol.get((venue, symbol))
                if not ms or len(ms) != 1:
                    return None
                market = next(iter(ms))
            q = self._quotes.get((venue, market, symbol))
            if q is None or (venue, q.stream_key) in self._gapped:
                return None
        if q.ts_ms > now_ms + self.max_future_skew_ms or now_ms - q.ts_ms > max_age_ms or not q.bid < q.ask:
            return None
        return q

    def get_fresh_mid(self, venue: str, symbol: str, now_ms: int, max_age_ms: int = DEFAULT_QUOTE_MAX_AGE_MS) -> Optional[Decimal]:
        with self._lock:
            row = self._mids.get((venue, symbol))
        if row is None or row[1] <= 0 or row[1] > now_ms + self.max_future_skew_ms or now_ms - row[1] > max_age_ms:
            return None
        return row[0]

    def dispatcher_quotes(self, now_ms: int, keys: Mapping[str, Tuple[str, str, Optional[str]]],
                          max_age_ms: int = DEFAULT_QUOTE_MAX_AGE_MS) -> Dict[str, Dict[str, Any]]:
        """{dispatcher key: quote mapping} for each key -> (venue, symbol, market) whose quote is fresh; a missing key is left out, so
        the dispatcher refuses that leg with MISSING_QUOTE (fail closed)."""
        out: Dict[str, Dict[str, Any]] = {}
        for k, (venue, symbol, market) in keys.items():
            q = self.get_fresh_quote(venue, symbol, now_ms, max_age_ms, market=market)
            if q is not None:
                out[k] = q.as_dispatcher_quote()
        return out

    def get_fresh_margin(self, venue: str, now_ms: int, max_age_ms: int = DEFAULT_MARGIN_MAX_AGE_MS) -> Optional[VenueMarginSnapshot]:
        """The venue's last complete USD margin read as a VenueMarginSnapshot (recv_ms = this PC's receipt time), or None."""
        if type(now_ms) is not int or type(max_age_ms) is not int or max_age_ms < 0:
            return None
        with self._lock:
            m = self._margins.get(venue)
        if m is None or not m.complete or m.ts_ms > now_ms + self.max_future_skew_ms or now_ms - m.ts_ms > max_age_ms:
            return None
        detail: Tuple[Tuple[str, str], ...] = (("source", "ws"), ("currency", m.currency))
        if m.available_margin is not None:
            detail += (("available_margin", wire(m.available_margin)),)
        return VenueMarginSnapshot(venue, m.equity, m.margin_used if m.margin_used is not None else Decimal(0), m.ts_ms, detail)

    def get_order_status(self, venue: str, cloid: str) -> Optional[Dict[str, Any]]:
        """{"status", "filled_qty", "avg_fill_price", "venue_order_id", "ts_ms", "source": "ws"} for an order seen on the private
        stream under cloid (or "oid:<venue id>"), None when none was seen. A stream read is never proof of absence: on None the rail
        still asks the venue's REST lookup."""
        if not isinstance(cloid, str):
            return None
        with self._lock:
            rec = self._orders.get((venue, cloid))
            if rec is None and not cloid.startswith("oid:"):
                alias = self._oid_alias.get((venue, cloid))
                rec = self._orders.get(alias) if alias else None
            if rec is None:
                return None
            filled = rec.filled()
            status = rec.status
            avg = None
            if rec.fill_sum > 0:
                with localcontext(EXACT):
                    avg = rec.fill_notional / rec.fill_sum
            vid, ts = rec.venue_order_id, rec.ts_ms
        if status == "open" and filled > 0:
            status = "partially_filled"
        return {"status": status, "filled_qty": wire(filled), "avg_fill_price": None if avg is None else wire(avg),
                "venue_order_id": vid, "ts_ms": ts, "source": "ws"}

    def health_snapshot(self, now_ms: int) -> Dict[str, Any]:
        """Per-venue counters: connected, stale, gaps, reconnects, messages... Counts and ages only: no URL, key, account id or
        order id is ever in it."""
        out: Dict[str, Any] = {}
        with self._lock:
            for v, h in self._health.items():
                quotes = [q for (qv, _m, _s), q in self._quotes.items() if qv == v]
                fresh = sum(1 for q in quotes if (v, q.stream_key) not in self._gapped and 0 <= now_ms - q.ts_ms <= DEFAULT_QUOTE_MAX_AGE_MS)
                age = now_ms - h.last_msg_ms if h.last_msg_ms else None
                m = self._margins.get(v)
                out[v] = {"connected": h.connected, "stale": (not h.connected) or age is None or age > self.stale_connection_ms,
                          "last_msg_age_ms": age, "messages": h.messages, "connects": h.connects, "reconnects": h.reconnects,
                          "rejected_frames": h.rejected_frames, "invalid_quotes": h.invalid_quotes, "out_of_order": h.out_of_order,
                          "gaps": h.gaps, "gapped_streams": sum(1 for (gv, _s) in self._gapped if gv == v), "resyncs": h.resyncs,
                          "errors": h.errors, "quotes": len(quotes), "fresh_quotes": fresh,
                          "orders_tracked": sum(1 for (ov, _c) in self._orders if ov == v),
                          "margin_fresh": m is not None and m.complete and 0 <= now_ms - m.ts_ms <= DEFAULT_MARGIN_MAX_AGE_MS}
        return {"venues": out, "strict_mainnet_only": STRICT_MAINNET_ONLY, "live_order_capable": LIVE_ORDER_CAPABLE, "now_ms": now_ms}


# ------------------------------------------------------------------------------------------------ parsing helpers
def _load(raw: Any) -> Any:
    if isinstance(raw, (bytes, bytearray)):
        if len(raw) > MAX_FRAME_CHARS:
            raise MalformedFrame("frame too large")
    elif not isinstance(raw, str) or len(raw) > MAX_FRAME_CHARS:
        raise MalformedFrame("frame is not text of a sane size")
    try:
        return parse_venue_json(raw)
    except MalformedVenueResponse as e:
        raise MalformedFrame(str(e)) from None


def _quote_or_invalid(venue: str, market: str, symbol: str, bid: Any, ask: Any, bid_sz: Any, ask_sz: Any, recv_ms: int, *,
                      seq: Optional[int] = None, exch_ts_ms: Optional[int] = None, stream_key: str = "", snapshot: bool = True
                      ) -> Tuple[Optional[LiveQuoteSnapshot], Optional[Tuple[str, str, str]]]:
    """A validated quote, or the (market, symbol, reason) to drop: NaN, Inf, zero, negative and crossed values never become quotes."""
    try:
        q = LiveQuoteSnapshot(venue, symbol, _dec(bid, "bid"), _dec(ask, "ask"), _dec(bid_sz, "bid_sz"), _dec(ask_sz, "ask_sz"), recv_ms,
                              seq, market, exch_ts_ms, stream_key, snapshot)
        return q, None
    except MalformedFrame as e:
        return None, (market, symbol, str(e)[:120])


class _Book:
    """A small price -> size book for one market side pair, for venues that push deltas (Bybit orderbook.1, Polymarket)."""
    __slots__ = ("bids", "asks")

    def __init__(self) -> None:
        self.bids: Dict[Decimal, Decimal] = {}
        self.asks: Dict[Decimal, Decimal] = {}

    def set_levels(self, side: Dict[Decimal, Decimal], levels: Iterable[Tuple[Any, Any]], *, replace_all: bool) -> None:
        if replace_all:
            side.clear()
        for px, sz in levels:
            p, s = _pos(px, "price"), _nonneg(sz, "size")
            if s == 0:
                side.pop(p, None)
            else:
                side[p] = s

    def best(self) -> Tuple[Optional[Tuple[Decimal, Decimal]], Optional[Tuple[Decimal, Decimal]]]:
        b = max(self.bids) if self.bids else None
        a = min(self.asks) if self.asks else None
        return ((b, self.bids[b]) if b is not None else None), ((a, self.asks[a]) if a is not None else None)


def _levels(rows: Any, name: str) -> List[Tuple[Any, Any]]:
    if not isinstance(rows, list):
        raise MalformedFrame(f"{name}: not a list")
    out = []
    for r in rows:
        if isinstance(r, list) and len(r) >= 2:
            out.append((r[0], r[1]))
        elif isinstance(r, Mapping) and "price" in r and "size" in r:
            out.append((r["price"], r["size"]))
        elif isinstance(r, Mapping) and "px" in r and "sz" in r:
            out.append((r["px"], r["sz"]))
        else:
            raise MalformedFrame(f"{name}: a level is not [price, size]")
    return out


def _side(x: Any) -> Optional[str]:
    if not isinstance(x, str):
        return None
    s = x.strip().lower()
    return {"b": "buy", "buy": "buy", "bid": "buy", "a": "sell", "sell": "sell", "ask": "sell"}.get(s)


def _map_status(table: Mapping[str, str], raw: Any) -> str:
    return table.get(raw, "unknown") if isinstance(raw, str) else "unknown"


class VenueFrameParser:
    """One venue's frames -> ParsedFrame. Deterministic: the same frames in the same order give the same output. Stateful only where
    the venue pushes deltas (a small book per market)."""
    VENUE = ""

    def __init__(self) -> None:
        self._books: Dict[Tuple[str, str], _Book] = {}

    def parse(self, raw: Any, recv_ms: int) -> ParsedFrame:
        if type(recv_ms) is not int or recv_ms <= 0:
            raise ValueError("recv_ms must be a positive int (this PC's receipt time)")
        return replace(self._parse(raw, recv_ms), recv_ms=recv_ms)

    def _parse(self, raw: Any, recv_ms: int) -> ParsedFrame:
        raise NotImplementedError

    def reset(self) -> None:
        """A new connection: books built from deltas are dropped until the venue's next snapshot."""
        self._books.clear()


def _hl_market(coin: str) -> str:
    return SPOT if coin.startswith("@") or "/" in coin else PERP


_HL_STATES = {"open": "open", "filled": "filled", "canceled": "canceled", "triggered": "triggered", "rejected": "rejected",
              "marginCanceled": "canceled", "vaultWithdrawalCanceled": "canceled", "openInterestCapCanceled": "canceled",
              "selfTradeCanceled": "canceled", "reduceOnlyCanceled": "canceled", "siblingFilledCanceled": "canceled",
              "delistedCanceled": "canceled", "liquidatedCanceled": "canceled", "scheduledCancel": "canceled",
              "tickRejected": "rejected", "minTradeNtlRejected": "rejected", "perpMarginRejected": "rejected",
              "reduceOnlyRejected": "rejected", "badAloPxRejected": "rejected", "iocCancelRejected": "rejected",
              "badTriggerPxRejected": "rejected", "marketOrderNoLiquidityRejected": "rejected"}


class HyperliquidParser(VenueFrameParser):
    VENUE = HYPERLIQUID

    def _parse(self, raw: Any, recv_ms: int) -> ParsedFrame:
        d = _load(raw)
        if not isinstance(d, Mapping):
            raise MalformedFrame("hyperliquid frame is not an object")
        ch, data = d.get("channel"), d.get("data")
        if ch == "pong":
            return ParsedFrame(control="pong")
        if ch in ("subscriptionResponse", "post"):
            return ParsedFrame(control="subscribed")
        if ch == "error":
            return ParsedFrame(control="error:hyperliquid")
        if ch == "l2Book":
            if not isinstance(data, Mapping) or not isinstance(data.get("levels"), list) or len(data["levels"]) != 2:
                raise MalformedFrame("l2Book has no [bids, asks]")
            coin = _sym(data.get("coin"), "coin")
            mk = _hl_market(coin)
            book = _Book()                                          # every l2Book push is a whole snapshot
            try:
                book.set_levels(book.bids, _levels(data["levels"][0], "bids"), replace_all=True)
                book.set_levels(book.asks, _levels(data["levels"][1], "asks"), replace_all=True)
            except MalformedFrame as e:
                return ParsedFrame(invalid_quotes=((mk, coin, str(e)[:120]),))
            b, a = book.best()
            if b is None or a is None:
                return ParsedFrame(invalid_quotes=((mk, coin, "one side of the book is empty"),))
            q, bad = _quote_or_invalid(HYPERLIQUID, mk, coin, b[0], a[0], b[1], a[1], recv_ms,
                                       exch_ts_ms=_opt_ms(data.get("time")), stream_key=f"l2Book:{coin}")
            return ParsedFrame(quotes=(q,) if q else (), invalid_quotes=(bad,) if bad else ())
        if ch == "allMids":
            mids = data.get("mids") if isinstance(data, Mapping) else None
            if not isinstance(mids, Mapping):
                raise MalformedFrame("allMids has no mids")
            out = []
            for coin, px in mids.items():
                if isinstance(coin, str) and _SYMBOL.fullmatch(coin):
                    try:
                        out.append((coin, _pos(px, "mid")))
                    except MalformedFrame:
                        continue
            return ParsedFrame(mids=tuple(sorted(out)))
        if ch == "orderUpdates":
            if not isinstance(data, list):
                raise MalformedFrame("orderUpdates is not a list")
            evs = []
            for u in data:
                o = u.get("order") if isinstance(u, Mapping) else None
                if not isinstance(o, Mapping):
                    raise MalformedFrame("orderUpdates row has no order")
                orig, rest = _opt_nonneg(o.get("origSz"), "origSz"), _opt_nonneg(o.get("sz"), "sz")
                cum = None
                if orig is not None and rest is not None:
                    with localcontext(EXACT):
                        cum = max(orig - rest, Decimal(0))
                evs.append(LiveOrderEvent(HYPERLIQUID, _sym(o.get("coin"), "coin"), _map_status(_HL_STATES, u.get("status")), recv_ms,
                                          cloid=_cloid(o.get("cloid")), venue_order_id=_oid(o.get("oid")), side=_side(o.get("side")),
                                          cum_filled_qty=cum, exch_ts_ms=_opt_ms(u.get("statusTimestamp"))))
            return ParsedFrame(orders=tuple(evs))
        if ch in ("userEvents", "userFills"):
            fills = data.get("fills") if isinstance(data, Mapping) else None
            if ch == "userEvents" and isinstance(data, Mapping) and "nonUserCancel" in data:
                rows = data["nonUserCancel"] if isinstance(data["nonUserCancel"], list) else []
                return ParsedFrame(orders=tuple(LiveOrderEvent(HYPERLIQUID, _sym(r.get("coin"), "coin"), "canceled", recv_ms,
                                                               venue_order_id=_oid(r.get("oid")))
                                                for r in rows if isinstance(r, Mapping) and _oid(r.get("oid"))))
            if fills is None:
                return ParsedFrame(control="ignored")
            if not isinstance(fills, list):
                raise MalformedFrame("fills is not a list")
            evs = []
            for f in fills:
                if not isinstance(f, Mapping):
                    raise MalformedFrame("a fill is not an object")
                evs.append(LiveOrderEvent(HYPERLIQUID, _sym(f.get("coin"), "coin"), "open", recv_ms, cloid=_cloid(f.get("cloid")),
                                          venue_order_id=_oid(f.get("oid")), event="fill", side=_side(f.get("side")),
                                          fill_qty=_pos(f.get("sz"), "sz"), fill_price=_pos(f.get("px"), "px"),
                                          fill_id=_oid(f.get("tid")) or _cloid(f.get("hash")), exch_ts_ms=_opt_ms(f.get("time"))))
            return ParsedFrame(orders=tuple(evs))
        if ch == "webData2":
            cs = data.get("clearinghouseState") if isinstance(data, Mapping) else None
            ms = cs.get("marginSummary") if isinstance(cs, Mapping) else None
            if not isinstance(ms, Mapping):
                raise MalformedFrame("webData2 has no clearinghouseState.marginSummary")
            eq, used = _nonneg(ms.get("accountValue"), "accountValue"), _nonneg(ms.get("totalMarginUsed"), "totalMarginUsed")
            with localcontext(EXACT):
                avail = max(eq - used, Decimal(0))
            return ParsedFrame(margins=(LiveMarginEvent(HYPERLIQUID, eq, used, avail, recv_ms, "USD", _opt_ms(cs.get("time"))),))
        return ParsedFrame(control="ignored")


_BIN_STATES = {"NEW": "open", "PARTIALLY_FILLED": "partially_filled", "FILLED": "filled", "CANCELED": "canceled", "EXPIRED": "expired",
               "EXPIRED_IN_MATCH": "expired", "REJECTED": "rejected"}


class BinanceParser(VenueFrameParser):
    """USD-M (market PERP, fstream) or spot (market SPOT, stream.binance.com): one parser per connection, as the streams differ."""
    VENUE = BINANCE

    def __init__(self, market: str = PERP) -> None:
        super().__init__()
        if market not in (PERP, SPOT):
            raise ValueError("binance market must be perp or spot")
        self.market = market

    def _parse(self, raw: Any, recv_ms: int) -> ParsedFrame:
        d = _load(raw)
        if isinstance(d, Mapping) and "stream" in d and "data" in d:
            d = d["data"]                                           # combined-stream envelope
        if not isinstance(d, Mapping):
            raise MalformedFrame("binance frame is not an object")
        if "result" in d and "id" in d:
            return ParsedFrame(control="subscribed" if d.get("result") is None else "ignored")
        if "error" in d or ("code" in d and "msg" in d):
            err = d.get("error")
            code = err.get("code") if isinstance(err, Mapping) else d.get("code")
            return ParsedFrame(control=f"error:{str(code)[:12]}")
        ev = d.get("e")
        if ev == "bookTicker" or (ev is None and {"u", "s", "b", "B", "a", "A"} <= set(d)):
            sym = _sym(d.get("s"))
            u = d.get("u")
            seq = u if type(u) is int and u >= 0 else None
            q, bad = _quote_or_invalid(BINANCE, self.market, sym, d.get("b"), d.get("a"), d.get("B"), d.get("A"), recv_ms, seq=seq,
                                       exch_ts_ms=_opt_ms(d.get("T")) or _opt_ms(d.get("E")), stream_key=f"bookTicker:{self.market}:{sym}")
            chk = (SeqCheck(f"bookTicker:{self.market}:{sym}", seq, contiguous=False),) if seq is not None else ()
            return ParsedFrame(quotes=(q,) if q else (), invalid_quotes=(bad,) if bad else (), seq_checks=chk)
        if ev == "ORDER_TRADE_UPDATE" or ev == "executionReport":
            o = d.get("o") if ev == "ORDER_TRADE_UPDATE" else d
            if not isinstance(o, Mapping):
                raise MalformedFrame("order update has no order")
            status = _map_status(_BIN_STATES, o.get("X"))
            sym, cloid, oid = _sym(o.get("s")), _cloid(o.get("c")), _oid(o.get("i"))
            if ev == "executionReport" and o.get("X") == "CANCELED" and _cloid(o.get("C")):
                cloid = _cloid(o.get("C"))                          # spot: the canceled order's own id is in C
            ts = _opt_ms(o.get("T")) or _opt_ms(d.get("E"))
            evs = [LiveOrderEvent(BINANCE, sym, status, recv_ms, cloid=cloid, venue_order_id=oid, side=_side(o.get("S")),
                                  cum_filled_qty=_opt_nonneg(o.get("z"), "z"), exch_ts_ms=ts)]
            last = _opt_nonneg(o.get("l"), "l")
            if o.get("x") == "TRADE" and last is not None and last > 0:
                evs.append(LiveOrderEvent(BINANCE, sym, "open", recv_ms, cloid=cloid, venue_order_id=oid, event="fill",
                                          side=_side(o.get("S")), fill_qty=last, fill_price=_pos(o.get("L"), "L"),
                                          fill_id=_oid(o.get("t")), exch_ts_ms=ts))
            return ParsedFrame(orders=tuple(evs))
        if ev == "ACCOUNT_UPDATE":
            a = d.get("a")
            rows = a.get("B") if isinstance(a, Mapping) else None
            if not isinstance(rows, list):
                raise MalformedFrame("ACCOUNT_UPDATE has no balances")
            eq = Decimal(0)
            with localcontext(EXACT):
                for r in rows:
                    if isinstance(r, Mapping) and r.get("a") in USD_LIKE:
                        eq += _nonneg(r.get("wb"), "wb")
            # balances only: Binance does not push the margin in use here, so this read is never served as a margin snapshot
            return ParsedFrame(margins=(LiveMarginEvent(BINANCE, eq, None, None, recv_ms, "USD", _opt_ms(d.get("T")) or _opt_ms(d.get("E"))),))
        return ParsedFrame(control="ignored")


_BYBIT_STATES = {"New": "open", "Untriggered": "open", "Triggered": "triggered", "Active": "open", "PartiallyFilled": "partially_filled",
                 "Filled": "filled", "Cancelled": "canceled", "PartiallyFilledCanceled": "canceled", "Deactivated": "canceled",
                 "Rejected": "rejected"}


class BybitParser(VenueFrameParser):
    """Bybit V5: one parser per connection; `market` names what a public connection carries (linear -> PERP, spot -> SPOT)."""
    VENUE = BYBIT

    def __init__(self, market: str = PERP) -> None:
        super().__init__()
        if market not in (PERP, SPOT):
            raise ValueError("bybit market must be perp or spot")
        self.market = market

    def _parse(self, raw: Any, recv_ms: int) -> ParsedFrame:
        d = _load(raw)
        if not isinstance(d, Mapping):
            raise MalformedFrame("bybit frame is not an object")
        op = d.get("op")
        if op in ("pong", "ping") or d.get("ret_msg") == "pong":
            return ParsedFrame(control="pong")
        if op in ("subscribe", "auth"):
            if d.get("success") is True:
                return ParsedFrame(control="auth_ok" if op == "auth" else "subscribed")
            return ParsedFrame(control=f"error:{str(d.get('ret_msg', ''))[:40]}")
        topic = d.get("topic")
        if not isinstance(topic, str):
            return ParsedFrame(control="ignored")
        data = d.get("data")
        if topic.startswith("orderbook."):
            if not isinstance(data, Mapping):
                raise MalformedFrame("orderbook has no data")
            sym = _sym(data.get("s"))
            kind = d.get("type")
            u = data.get("u")
            if kind not in ("snapshot", "delta") or type(u) is not int:
                raise MalformedFrame("orderbook frame has no type or update id")
            snap = kind == "snapshot" or u == 1
            book = self._books.get((self.market, sym))
            if book is None:
                if not snap:
                    return ParsedFrame(control="ignored")          # a delta before any snapshot builds nothing
                book = self._books[(self.market, sym)] = _Book()
            book.set_levels(book.bids, _levels(data.get("b", []), "b"), replace_all=snap)
            book.set_levels(book.asks, _levels(data.get("a", []), "a"), replace_all=snap)
            skey = f"{topic}:{self.market}"
            chk = (SeqCheck(skey, u, contiguous=True, reset=snap),)
            b, a = book.best()
            if b is None or a is None:
                return ParsedFrame(invalid_quotes=((self.market, sym, "one side of the book is empty"),), seq_checks=chk)
            q, bad = _quote_or_invalid(BYBIT, self.market, sym, b[0], a[0], b[1], a[1], recv_ms, seq=u,
                                       exch_ts_ms=_opt_ms(d.get("cts")) or _opt_ms(d.get("ts")), stream_key=skey, snapshot=snap)
            return ParsedFrame(quotes=(q,) if q else (), invalid_quotes=(bad,) if bad else (), seq_checks=chk)
        if topic in ("order", "execution", "wallet") or topic.startswith(("order.", "execution.")):
            if not isinstance(data, list):
                raise MalformedFrame(f"bybit {topic} data is not a list")
            if topic == "wallet":
                ms = []
                for w in data:
                    if not isinstance(w, Mapping):
                        raise MalformedFrame("wallet row is not an object")
                    eq = _nonneg(w.get("totalMarginBalance") or w.get("totalEquity"), "totalMarginBalance")
                    used = _opt_nonneg(w.get("totalInitialMargin"), "totalInitialMargin")
                    avail = _opt_nonneg(w.get("totalAvailableBalance"), "totalAvailableBalance")
                    ms.append(LiveMarginEvent(BYBIT, eq, used, avail, recv_ms, "USD", _opt_ms(d.get("creationTime")),
                                              str(w.get("accountType", ""))[:16]))
                return ParsedFrame(margins=tuple(ms))
            evs = []
            for r in data:
                if not isinstance(r, Mapping):
                    raise MalformedFrame(f"bybit {topic} row is not an object")
                sym, cloid, oid = _sym(r.get("symbol")), _cloid(r.get("orderLinkId")), _oid(r.get("orderId"))
                if topic.startswith("execution"):
                    evs.append(LiveOrderEvent(BYBIT, sym, "open", recv_ms, cloid=cloid, venue_order_id=oid, event="fill",
                                              side=_side(r.get("side")), fill_qty=_pos(r.get("execQty"), "execQty"),
                                              fill_price=_pos(r.get("execPrice"), "execPrice"), fill_id=_oid(r.get("execId")),
                                              exch_ts_ms=_opt_ms(r.get("execTime"))))
                else:
                    evs.append(LiveOrderEvent(BYBIT, sym, _map_status(_BYBIT_STATES, r.get("orderStatus")), recv_ms, cloid=cloid,
                                              venue_order_id=oid, side=_side(r.get("side")),
                                              cum_filled_qty=_opt_nonneg(r.get("cumExecQty"), "cumExecQty"),
                                              exch_ts_ms=_opt_ms(r.get("updatedTime"))))
            return ParsedFrame(orders=tuple(evs))
        return ParsedFrame(control="ignored")


_OKX_STATES = {"live": "open", "partially_filled": "partially_filled", "filled": "filled", "canceled": "canceled",
               "mmp_canceled": "canceled"}


def okx_market(inst_id: str) -> str:
    if inst_id.endswith("-SWAP"):
        return PERP
    if inst_id.endswith(("-C", "-P")) and inst_id.count("-") >= 4:
        return OPTION
    if inst_id.count("-") == 2 and inst_id.rsplit("-", 1)[1].isdigit():
        return FUTURE
    return SPOT


class OkxParser(VenueFrameParser):
    VENUE = OKX

    def _parse(self, raw: Any, recv_ms: int) -> ParsedFrame:
        if raw in ("pong", b"pong"):
            return ParsedFrame(control="pong")
        d = _load(raw)
        if not isinstance(d, Mapping):
            raise MalformedFrame("okx frame is not an object")
        ev = d.get("event")
        if ev in ("subscribe", "unsubscribe", "channel-conn-count"):
            return ParsedFrame(control="subscribed")
        if ev == "login":
            return ParsedFrame(control="auth_ok" if str(d.get("code", "0")) == "0" else f"error:{str(d.get('code'))[:12]}")
        if ev == "error":
            return ParsedFrame(control=f"error:{str(d.get('code'))[:12]}")
        arg, data = d.get("arg"), d.get("data")
        ch = arg.get("channel") if isinstance(arg, Mapping) else None
        if ch is None:
            return ParsedFrame(control="ignored")
        if not isinstance(data, list):
            raise MalformedFrame(f"okx {str(ch)[:20]} data is not a list")
        if ch in ("bbo-tbt", "books5", "books1"):
            inst = _sym(arg.get("instId"), "instId")
            mk = okx_market(inst)
            quotes, bad_rows, chks = [], [], []
            for r in data:
                if not isinstance(r, Mapping):
                    raise MalformedFrame("okx book row is not an object")
                bids, asks = _levels(r.get("bids"), "bids"), _levels(r.get("asks"), "asks")
                seq = r.get("seqId")
                seq = seq if type(seq) is int and seq >= 0 else None
                skey = f"{ch}:{inst}"
                if seq is not None:                                 # each push is a whole BBO: order matters, a skipped push does not
                    chks.append(SeqCheck(skey, seq, contiguous=False))
                if not bids or not asks:
                    bad_rows.append((mk, inst, "one side of the book is empty"))
                    continue
                q, bad = _quote_or_invalid(OKX, mk, inst, bids[0][0], asks[0][0], bids[0][1], asks[0][1], recv_ms, seq=seq,
                                           exch_ts_ms=_opt_ms(r.get("ts")), stream_key=skey)
                quotes += [q] if q else []
                bad_rows += [bad] if bad else []
            return ParsedFrame(quotes=tuple(quotes), invalid_quotes=tuple(bad_rows), seq_checks=tuple(chks))
        if ch == "orders":
            evs = []
            for r in data:
                if not isinstance(r, Mapping):
                    raise MalformedFrame("okx order row is not an object")
                inst, cloid, oid = _sym(r.get("instId"), "instId"), _cloid(r.get("clOrdId")), _oid(r.get("ordId"))
                ts = _opt_ms(r.get("uTime"))
                evs.append(LiveOrderEvent(OKX, inst, _map_status(_OKX_STATES, r.get("state")), recv_ms, cloid=cloid, venue_order_id=oid,
                                          side=_side(r.get("side")), cum_filled_qty=_opt_nonneg(r.get("accFillSz"), "accFillSz"),
                                          exch_ts_ms=ts))
                fsz = _opt_nonneg(r.get("fillSz"), "fillSz")
                if fsz is not None and fsz > 0 and r.get("tradeId"):
                    evs.append(LiveOrderEvent(OKX, inst, "open", recv_ms, cloid=cloid, venue_order_id=oid, event="fill",
                                              side=_side(r.get("side")), fill_qty=fsz, fill_price=_pos(r.get("fillPx"), "fillPx"),
                                              fill_id=_oid(r.get("tradeId")), exch_ts_ms=_opt_ms(r.get("fillTime")) or ts))
            return ParsedFrame(orders=tuple(evs))
        if ch == "account":
            ms = []
            for r in data:
                if not isinstance(r, Mapping):
                    raise MalformedFrame("okx account row is not an object")
                adj, imr = r.get("adjEq"), r.get("imr")
                if adj in (None, "") or imr in (None, ""):
                    eq = _nonneg(r.get("totalEq"), "totalEq")
                    ms.append(LiveMarginEvent(OKX, eq, None, None, recv_ms, "USD", _opt_ms(r.get("uTime"))))
                    continue
                eq, used = _nonneg(adj, "adjEq"), _nonneg(imr, "imr")
                with localcontext(EXACT):
                    avail = max(eq - used, Decimal(0))
                ms.append(LiveMarginEvent(OKX, eq, used, avail, recv_ms, "USD", _opt_ms(r.get("uTime"))))
            return ParsedFrame(margins=tuple(ms))
        return ParsedFrame(control="ignored")


_DERIBIT_STATES = {"open": "open", "filled": "filled", "rejected": "rejected", "cancelled": "canceled", "untriggered": "open",
                   "triggered": "triggered", "archive": "canceled"}


def deribit_market(name: str) -> str:
    if name.endswith("-PERPETUAL"):
        return PERP
    if name.endswith(("-C", "-P")) and name.count("-") >= 3:
        return OPTION
    if "_" in name and "-" not in name:
        return SPOT
    return FUTURE


class DeribitParser(VenueFrameParser):
    VENUE = DERIBIT

    def _parse(self, raw: Any, recv_ms: int) -> ParsedFrame:
        d = _load(raw)
        if not isinstance(d, Mapping) or d.get("jsonrpc") != "2.0":
            raise MalformedFrame("deribit frame is not JSON-RPC 2.0")
        method = d.get("method")
        if method == "heartbeat":
            p = d.get("params")
            if isinstance(p, Mapping) and p.get("type") == "test_request":
                return ParsedFrame(replies=(json.dumps({"jsonrpc": "2.0", "id": 0, "method": "public/test", "params": {}},
                                                       separators=(",", ":")),), control="heartbeat")
            return ParsedFrame(control="heartbeat")
        if "error" in d:
            e = d.get("error")
            return ParsedFrame(control=f"error:{str(e.get('code') if isinstance(e, Mapping) else e)[:12]}")
        if method != "subscription":
            return ParsedFrame(control="subscribed" if "result" in d else "ignored")
        p = d.get("params")
        ch = p.get("channel") if isinstance(p, Mapping) else None
        data = p.get("data") if isinstance(p, Mapping) else None
        if not isinstance(ch, str):
            raise MalformedFrame("subscription has no channel")
        if ch.startswith(("ticker.", "quote.")):
            if not isinstance(data, Mapping):
                raise MalformedFrame("ticker has no data")
            name = _sym(data.get("instrument_name"), "instrument_name")
            mk = deribit_market(name)
            q, bad = _quote_or_invalid(DERIBIT, mk, name, data.get("best_bid_price"), data.get("best_ask_price"),
                                       data.get("best_bid_amount"), data.get("best_ask_amount"), recv_ms,
                                       exch_ts_ms=_opt_ms(data.get("timestamp")), stream_key=f"{ch.split('.')[0]}:{name}")
            return ParsedFrame(quotes=(q,) if q else (), invalid_quotes=(bad,) if bad else ())
        if ch.startswith("user.orders."):
            rows = data if isinstance(data, list) else [data]
            evs = []
            for r in rows:
                if not isinstance(r, Mapping):
                    raise MalformedFrame("user.orders row is not an object")
                evs.append(LiveOrderEvent(DERIBIT, _sym(r.get("instrument_name"), "instrument_name"),
                                          _map_status(_DERIBIT_STATES, r.get("order_state")), recv_ms, cloid=_cloid(r.get("label")),
                                          venue_order_id=_oid(r.get("order_id")), side=_side(r.get("direction")),
                                          cum_filled_qty=_opt_nonneg(r.get("filled_amount"), "filled_amount"),
                                          exch_ts_ms=_opt_ms(r.get("last_update_timestamp"))))
            return ParsedFrame(orders=tuple(evs))
        if ch.startswith("user.trades."):
            rows = data if isinstance(data, list) else [data]
            evs = []
            for r in rows:
                if not isinstance(r, Mapping):
                    raise MalformedFrame("user.trades row is not an object")
                evs.append(LiveOrderEvent(DERIBIT, _sym(r.get("instrument_name"), "instrument_name"), "open", recv_ms,
                                          cloid=_cloid(r.get("label")), venue_order_id=_oid(r.get("order_id")), event="fill",
                                          side=_side(r.get("direction")), fill_qty=_pos(r.get("amount"), "amount"),
                                          fill_price=_pos(r.get("price"), "price"), fill_id=_oid(r.get("trade_id")),
                                          exch_ts_ms=_opt_ms(r.get("timestamp"))))
            return ParsedFrame(orders=tuple(evs))
        if ch.startswith("user.portfolio."):
            if not isinstance(data, Mapping):
                raise MalformedFrame("portfolio has no data")
            cur = str(data.get("currency") or ch.rsplit(".", 1)[-1]).upper()[:12]
            eq = _nonneg(data.get("equity"), "equity")
            used = _opt_nonneg(data.get("initial_margin"), "initial_margin")
            avail = _opt_nonneg(data.get("available_funds"), "available_funds")
            return ParsedFrame(margins=(LiveMarginEvent(DERIBIT, eq, used, avail, recv_ms, cur if re.fullmatch(r"[A-Z0-9]{1,12}", cur)
                                                        else "UNKNOWN"),))
        return ParsedFrame(control="ignored")


class PolymarketParser(VenueFrameParser):
    """CLOB market channel (book snapshot, price_change deltas on the book it built) and user channel (order, trade)."""
    VENUE = POLYMARKET
    _ORDER_TYPES = {"PLACEMENT": "open", "UPDATE": "open", "CANCELLATION": "canceled"}

    def _parse(self, raw: Any, recv_ms: int) -> ParsedFrame:
        if raw in ("PONG", b"PONG", "pong"):
            return ParsedFrame(control="pong")
        d = _load(raw)
        rows = d if isinstance(d, list) else [d]
        out = ParsedFrame()
        for r in rows:
            if not isinstance(r, Mapping):
                raise MalformedFrame("polymarket event is not an object")
            p = self._one(r, recv_ms)
            out = replace(out, quotes=out.quotes + p.quotes, invalid_quotes=out.invalid_quotes + p.invalid_quotes,
                          orders=out.orders + p.orders, control=p.control or out.control)
        return out

    def _bbo(self, asset: str, recv_ms: int, ts: Optional[int], snapshot: bool) -> ParsedFrame:
        book = self._books.get((BINARY, asset))
        b, a = book.best() if book else (None, None)
        if b is None or a is None:
            return ParsedFrame(invalid_quotes=((BINARY, asset, "one side of the book is empty"),))
        q, bad = _quote_or_invalid(POLYMARKET, BINARY, asset, b[0], a[0], b[1], a[1], recv_ms, exch_ts_ms=ts, stream_key=f"book:{asset}",
                                   snapshot=snapshot)
        return ParsedFrame(quotes=(q,) if q else (), invalid_quotes=(bad,) if bad else ())

    def _one(self, r: Mapping[str, Any], recv_ms: int) -> ParsedFrame:
        et = r.get("event_type")
        ts = _opt_ms(r.get("timestamp"))
        if et == "book":
            asset = _sym(r.get("asset_id"), "asset_id")
            book = self._books[(BINARY, asset)] = _Book()
            book.set_levels(book.bids, _levels(r.get("bids", r.get("buys", [])), "bids"), replace_all=True)
            book.set_levels(book.asks, _levels(r.get("asks", r.get("sells", [])), "asks"), replace_all=True)
            return self._bbo(asset, recv_ms, ts, True)
        if et == "price_change":
            changes = r.get("price_changes")
            if not isinstance(changes, list):
                old = r.get("changes")
                if not isinstance(old, list):
                    raise MalformedFrame("price_change has no price_changes or changes")
                changes = [{**c, "asset_id": r.get("asset_id")} for c in old if isinstance(c, Mapping)]
            assets: List[str] = []
            for c in changes:
                if not isinstance(c, Mapping):
                    raise MalformedFrame("price change is not an object")
                asset = _sym(c.get("asset_id"), "asset_id")
                book = self._books.get((BINARY, asset))
                if book is None:
                    continue                                       # no snapshot yet: a delta builds nothing
                side = _side(c.get("side"))
                if side is None:
                    raise MalformedFrame("price change has no side")
                book.set_levels(book.bids if side == "buy" else book.asks, [(c.get("price"), c.get("size"))], replace_all=False)
                if asset not in assets:
                    assets.append(asset)
            out = ParsedFrame()
            for asset in assets:
                p = self._bbo(asset, recv_ms, ts, False)
                out = replace(out, quotes=out.quotes + p.quotes, invalid_quotes=out.invalid_quotes + p.invalid_quotes)
            return out
        if et == "order":
            oid = _oid(r.get("id"))
            if oid is None:
                raise MalformedFrame("order event has no id")
            orig, matched = _opt_nonneg(r.get("original_size"), "original_size"), _opt_nonneg(r.get("size_matched"), "size_matched")
            st = self._ORDER_TYPES.get(r.get("type"), "unknown") if isinstance(r.get("type"), str) else "unknown"
            if st == "open" and orig is not None and matched is not None and orig > 0 and matched >= orig:
                st = "filled"
            return ParsedFrame(orders=(LiveOrderEvent(POLYMARKET, _sym(r.get("asset_id"), "asset_id"), st, recv_ms, venue_order_id=oid,
                                                      side=_side(r.get("side")), cum_filled_qty=matched, exch_ts_ms=ts),))
        if et == "trade":
            if r.get("status") == "FAILED":
                return ParsedFrame(control="ignored")              # a failed match moved nothing
            oid = _oid(r.get("taker_order_id"))
            if oid is None:
                return ParsedFrame(control="ignored")
            return ParsedFrame(orders=(LiveOrderEvent(POLYMARKET, _sym(r.get("asset_id"), "asset_id"), "open", recv_ms, venue_order_id=oid,
                                                      event="fill", side=_side(r.get("side")), fill_qty=_pos(r.get("size"), "size"),
                                                      fill_price=_pos(r.get("price"), "price"), fill_id=_oid(r.get("id")),
                                                      exch_ts_ms=ts),))
        return ParsedFrame(control="ignored")


_CB_STATES = {"PENDING": "open", "OPEN": "open", "QUEUED": "open", "CANCEL_QUEUED": "open", "EDIT_QUEUED": "open", "FILLED": "filled",
              "CANCELLED": "canceled", "EXPIRED": "expired", "FAILED": "rejected"}


class CoinbaseParser(VenueFrameParser):
    """Coinbase Advanced Trade: ticker (best bid/ask), user (orders), heartbeats; sequence_num contiguous per connection."""
    VENUE = COINBASE

    def _parse(self, raw: Any, recv_ms: int) -> ParsedFrame:
        d = _load(raw)
        if not isinstance(d, Mapping):
            raise MalformedFrame("coinbase frame is not an object")
        if d.get("type") == "error":
            return ParsedFrame(control="error:coinbase")
        ch, events = d.get("channel"), d.get("events")
        seq = d.get("sequence_num")
        chk = (SeqCheck("connection", seq, contiguous=True),) if type(seq) is int and seq >= 0 else ()
        ts = iso_to_ms(d.get("timestamp"))
        if ch in ("subscriptions", "heartbeats"):
            return ParsedFrame(seq_checks=chk, control="subscribed" if ch == "subscriptions" else "heartbeat")
        if not isinstance(events, list):
            return ParsedFrame(seq_checks=chk, control="ignored")
        quotes, bad_rows, orders = [], [], []
        for ev in events:
            if not isinstance(ev, Mapping):
                raise MalformedFrame("coinbase event is not an object")
            if ch in ("ticker", "ticker_batch"):
                for t in ev.get("tickers") or []:
                    if not isinstance(t, Mapping):
                        raise MalformedFrame("ticker is not an object")
                    pid = _sym(t.get("product_id"), "product_id")
                    mk = PERP if "-PERP" in pid else SPOT
                    q, bad = _quote_or_invalid(COINBASE, mk, pid, t.get("best_bid"), t.get("best_ask"), t.get("best_bid_quantity"),
                                               t.get("best_ask_quantity"), recv_ms, seq=seq if type(seq) is int else None,
                                               exch_ts_ms=ts, stream_key="connection")
                    quotes += [q] if q else []
                    bad_rows += [bad] if bad else []
            elif ch == "user":
                for o in ev.get("orders") or []:
                    if not isinstance(o, Mapping):
                        raise MalformedFrame("user order is not an object")
                    orders.append(LiveOrderEvent(COINBASE, _sym(o.get("product_id"), "product_id"), _map_status(_CB_STATES, o.get("status")),
                                                 recv_ms, cloid=_cloid(o.get("client_order_id")), venue_order_id=_oid(o.get("order_id")),
                                                 side=_side(o.get("order_side")),
                                                 cum_filled_qty=_opt_nonneg(o.get("cumulative_quantity"), "cumulative_quantity"),
                                                 exch_ts_ms=ts))
        return ParsedFrame(quotes=tuple(quotes), invalid_quotes=tuple(bad_rows), orders=tuple(orders), seq_checks=chk)


def make_parser(venue: str, *, market: str = PERP) -> VenueFrameParser:
    """The parser for one connection of `venue` (Binance and Bybit public connections carry one market each)."""
    if venue == BINANCE:
        return BinanceParser(market)
    if venue == BYBIT:
        return BybitParser(market)
    table = {HYPERLIQUID: HyperliquidParser, OKX: OkxParser, DERIBIT: DeribitParser, POLYMARKET: PolymarketParser,
             COINBASE: CoinbaseParser}
    if venue not in table:
        raise ValueError(f"unknown venue {str(venue)[:20]!r}")
    return table[venue]()


# ------------------------------------------------------------------------------------------------ subscriptions (pure)
def _j(obj: Any) -> str:
    return json.dumps(obj, separators=(",", ":"), sort_keys=False)


_HL_USER = re.compile(r"0x[0-9a-fA-F]{40}")


def hyperliquid_subscriptions(coins: Sequence[str] = (), *, all_mids: bool = False, user: Optional[str] = None) -> List[str]:
    """l2Book per coin, allMids, and for a user address orderUpdates, userEvents and webData2 (margin)."""
    subs: List[Dict[str, Any]] = [{"type": "l2Book", "coin": _sym(c, "coin")} for c in coins]
    if all_mids:
        subs.append({"type": "allMids"})
    if user is not None:
        if not isinstance(user, str) or not _HL_USER.fullmatch(user):
            raise ValueError("user must be a 0x address")
        subs += [{"type": "orderUpdates", "user": user}, {"type": "userEvents", "user": user}, {"type": "webData2", "user": user}]
    return [_j({"method": "subscribe", "subscription": s}) for s in subs]


def binance_subscriptions(symbols: Sequence[str], *, request_id: int = 1) -> List[str]:
    """bookTicker per symbol. The private ORDER_TRADE_UPDATE / ACCOUNT_UPDATE stream is the listen-key URL itself (no message)."""
    params = [f"{_sym(s).lower()}@bookTicker" for s in symbols]
    return [_j({"method": "SUBSCRIBE", "params": params, "id": int(request_id)})] if params else []


def binance_user_stream_url(listen_key: str, *, market: str = PERP) -> str:
    """wss://fstream.binance.com/ws/<listenKey> (USD-M) or wss://stream.binance.com:9443/ws/<listenKey> (spot). The key is a bearer
    token for the account's stream: never log the URL (url_host)."""
    if not isinstance(listen_key, str) or not re.fullmatch(r"[A-Za-z0-9]{16,128}", listen_key):
        raise ValueError("listen key must be 16-128 letters and digits")
    host = "wss://fstream.binance.com/ws/" if market == PERP else "wss://stream.binance.com:9443/ws/"
    return validate_mainnet_wss_url(host + listen_key, venue=BINANCE)


def bybit_subscriptions(symbols: Sequence[str] = (), *, private: bool = False) -> List[str]:
    args = [f"orderbook.1.{_sym(s)}" for s in symbols]
    if private:
        args += ["order", "execution", "wallet"]
    return [_j({"op": "subscribe", "args": args})] if args else []


def bybit_ws_auth(api_key: str, api_secret: str, expires_ms: int) -> str:
    """Bybit V5 private auth: hex HMAC-SHA256 of 'GET/realtime' + expires (ms). The message carries the key, never the secret."""
    if type(expires_ms) is not int or expires_ms <= 0:
        raise ValueError("expires_ms must be a positive int")
    sig = hmac.new(api_secret.encode("utf-8"), f"GET/realtime{expires_ms}".encode("utf-8"), hashlib.sha256).hexdigest()
    return _j({"op": "auth", "args": [api_key, expires_ms, sig]})


def okx_subscriptions(inst_ids: Sequence[str] = (), *, private: bool = False, channel: str = "bbo-tbt") -> List[str]:
    if channel not in ("bbo-tbt", "books5"):
        raise ValueError("okx book channel must be bbo-tbt or books5")
    args: List[Dict[str, str]] = [{"channel": channel, "instId": _sym(i, "instId")} for i in inst_ids]
    if private:
        args += [{"channel": "orders", "instType": "ANY"}, {"channel": "account"}]
    return [_j({"op": "subscribe", "args": args})] if args else []


def okx_ws_login(api_key: str, api_secret: str, passphrase: str, ts_s: int) -> str:
    """OKX V5 login: base64 HMAC-SHA256 of ts + 'GET' + '/users/self/verify'. The passphrase is part of the venue's own login."""
    if type(ts_s) is not int or ts_s <= 0:
        raise ValueError("ts_s must be a positive int of seconds")
    sign = base64.b64encode(hmac.new(api_secret.encode("utf-8"), f"{ts_s}GET/users/self/verify".encode("utf-8"),
                                     hashlib.sha256).digest()).decode("ascii")
    return _j({"op": "login", "args": [{"apiKey": api_key, "passphrase": passphrase, "timestamp": str(ts_s), "sign": sign}]})


def deribit_subscriptions(instruments: Sequence[str] = (), *, private_currencies: Sequence[str] = (), interval: str = "100ms",
                          request_id: int = 1) -> List[str]:
    if interval not in ("raw", "100ms", "agg2"):
        raise ValueError("interval must be raw, 100ms or agg2")
    out = [_j({"jsonrpc": "2.0", "id": int(request_id), "method": "public/set_heartbeat", "params": {"interval": 30}})]
    pub = [f"ticker.{_sym(i, 'instrument')}.{interval}" for i in instruments]
    if pub:
        out.append(_j({"jsonrpc": "2.0", "id": int(request_id) + 1, "method": "public/subscribe", "params": {"channels": pub}}))
    priv: List[str] = []
    for c in private_currencies:
        cur = _sym(c, "currency").lower()
        priv += [f"user.orders.any.{cur}.raw", f"user.trades.any.{cur}.raw", f"user.portfolio.{cur}"]
    if priv:
        out.append(_j({"jsonrpc": "2.0", "id": int(request_id) + 2, "method": "private/subscribe", "params": {"channels": priv}}))
    return out


def deribit_ws_auth(client_id: str, client_secret: str, *, request_id: int = 9) -> str:
    """public/auth client_credentials: Deribit's own login over the encrypted socket (the secret goes to the venue, never a log)."""
    return _j({"jsonrpc": "2.0", "id": int(request_id), "method": "public/auth",
               "params": {"grant_type": "client_credentials", "client_id": client_id, "client_secret": client_secret}})


def polymarket_subscriptions(asset_ids: Sequence[str]) -> List[str]:
    ids = [_sym(a, "asset_id") for a in asset_ids]
    return [_j({"assets_ids": ids, "type": "market"})] if ids else []


def polymarket_user_subscription(api_key: str, api_secret: str, passphrase: str, markets: Sequence[str] = ()) -> str:
    return _j({"auth": {"apiKey": api_key, "secret": api_secret, "passphrase": passphrase},
               "markets": [_sym(m, "market") for m in markets], "type": "user"})


def coinbase_subscriptions(product_ids: Sequence[str] = (), *, jwt: Optional[str] = None) -> List[str]:
    """ticker per product and heartbeats; with a JWT (the owner's signer, apex.live.cex_signed_transports) the user channel too."""
    pids = [_sym(p, "product_id") for p in product_ids]
    out = [_j({"type": "subscribe", "channel": "heartbeats"})]
    if pids:
        out.append(_j({"type": "subscribe", "product_ids": pids, "channel": "ticker"}))
    if jwt is not None:
        if not isinstance(jwt, str) or not re.fullmatch(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", jwt):
            raise ValueError("jwt is not a compact JWS")
        out.append(_j({"type": "subscribe", "product_ids": pids, "channel": "user", "jwt": jwt}))
    return out


def app_ping_message(venue: str) -> Optional[str]:
    """The venue's application-level keepalive (protocol pings are the websockets library's). None where the venue has none."""
    return {HYPERLIQUID: _j({"method": "ping"}), BYBIT: _j({"op": "ping"}), OKX: "ping", POLYMARKET: "PING",
            DERIBIT: _j({"jsonrpc": "2.0", "id": 0, "method": "public/test", "params": {}})}.get(venue)


APP_PING_INTERVAL_MS = {HYPERLIQUID: 30_000, BINANCE: 60_000, BYBIT: 20_000, OKX: 25_000, DERIBIT: 25_000, POLYMARKET: 10_000,
                        COINBASE: 20_000}


# ------------------------------------------------------------------------------------------------ the runner
def backoff_delay_ms(attempt: int, *, base_ms: int = 500, max_ms: int = 30_000, jitter: Optional[Callable[[int], int]] = None) -> int:
    """Exponential backoff with equal jitter: half of min(max, base * 2^attempt) plus a jitter in [0, that half]. Integer ms."""
    if type(attempt) is not int or attempt < 0:
        raise ValueError("attempt must be a non-negative int")
    cap = min(max_ms, base_ms * (2 ** min(attempt, 30)))
    half = cap // 2
    j = (jitter or (lambda hi: random.randint(0, hi)))(half)
    return half + max(0, min(int(j), half))


SubscriptionSource = Union[Sequence[str], Callable[[], Sequence[str]]]


class MainnetWsStreamRunner:
    """One venue connection: connect, (auth), subscribe, read frames into the cache, keep alive, reconnect with backoff, resync on a
    gap, stop on request. Opens nothing unless allow_network is True and run() is awaited; constructing it opens nothing.
    Subscriptions and auth messages may be a callable so a credential-bearing message is built at connect time and never stored."""

    def __init__(self, cache: LiveVenueStateCache, venue: str, url: str, *, subscriptions: SubscriptionSource = (),
                 auth_messages: Optional[Callable[[], Sequence[str]]] = None, parser: Optional[VenueFrameParser] = None,
                 market: str = PERP, allow_network: bool = False, connect: Optional[Callable[..., Any]] = None,
                 clock_ms: Optional[Callable[[], int]] = None, ping_interval_ms: Optional[int] = None,
                 backoff_base_ms: int = 500, backoff_max_ms: int = 30_000, jitter: Optional[Callable[[int], int]] = None,
                 on_resync: Optional[Callable[[str, Tuple[str, ...]], None]] = None, max_reconnects: Optional[int] = None):
        if not isinstance(cache, LiveVenueStateCache):
            raise ValueError("cache must be a LiveVenueStateCache")
        if venue not in LIVE_WS_VENUES:
            raise ValueError(f"unknown venue {str(venue)[:20]!r}")
        if allow_network is not True and allow_network is not False:
            raise ValueError("allow_network must be True or False")
        self.cache, self.venue = cache, venue
        self._url = validate_mainnet_wss_url(url, venue=venue)
        self.host = url_host(self._url)
        self.parser = parser or make_parser(venue, market=market)
        if self.parser.VENUE != venue:
            raise ValueError("parser is for another venue")
        self._subs, self._auth = subscriptions, auth_messages
        self.allow_network = allow_network
        self._connect = connect
        self.clock_ms: Callable[[], int] = clock_ms or (lambda: time.time_ns() // 1_000_000)
        self.ping_interval_ms = ping_interval_ms if ping_interval_ms is not None else APP_PING_INTERVAL_MS[venue]
        for name, v, lo, hi in (("ping_interval_ms", self.ping_interval_ms, 1, 300_000), ("backoff_base_ms", backoff_base_ms, 1, 60_000),
                                ("backoff_max_ms", backoff_max_ms, 1, 600_000)):
            if type(v) is not int or not lo <= v <= hi:
                raise ValueError(f"{name} must be an int from {lo} to {hi}")
        if max_reconnects is not None and (type(max_reconnects) is not int or max_reconnects < 0):
            raise ValueError("max_reconnects must be a non-negative int or None")
        self.backoff_base_ms, self.backoff_max_ms, self._jitter = backoff_base_ms, backoff_max_ms, jitter
        self.on_resync, self.max_reconnects = on_resync, max_reconnects
        self._stop = threading.Event()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._stop_evt: Optional[asyncio.Event] = None
        self._ws: Any = None
        self.attempts = 0
        self.sent: int = 0
        self._got_frames = False

    def __repr__(self) -> str:
        return f"MainnetWsStreamRunner(venue={self.venue!r}, host={self.host!r}, allow_network={self.allow_network})"

    __str__ = __repr__

    @property
    def stopped(self) -> bool:
        return self._stop.is_set()

    def stop(self) -> None:
        """Graceful stop from any thread: the read loop wakes, the socket is closed, run() returns."""
        self._stop.set()
        loop, evt = self._loop, self._stop_evt
        if loop is not None and evt is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(evt.set)
            except RuntimeError:
                pass

    def _messages(self, src: Optional[SubscriptionSource]) -> List[str]:
        if src is None:
            return []
        rows = src() if callable(src) else src
        out = list(rows)
        if not all(isinstance(m, str) for m in out):
            raise ValueError("subscription and auth messages must be text")
        return out

    async def _send(self, ws: Any, msg: str) -> None:
        await ws.send(msg)
        self.sent += 1

    def _connector(self) -> Callable[..., Any]:
        if self._connect is not None:
            return self._connect
        from websockets.asyncio.client import connect           # imported only when a live connection is really opened
        return connect

    async def run(self) -> None:
        """Connect and read until stop(). Raises WsNetworkDisabled at once when allow_network is not True (nothing opened)."""
        if self.allow_network is not True:
            raise WsNetworkDisabled("NETWORK_DISABLED: allow_network is False; no WebSocket is opened")
        self._loop = asyncio.get_running_loop()
        self._stop_evt = asyncio.Event()
        if self._stop.is_set():
            self._stop_evt.set()
        connect = self._connector()
        failures = 0
        while not self._stop.is_set():
            if self.max_reconnects is not None and self.attempts > self.max_reconnects:
                break
            self.attempts += 1
            self._got_frames = False
            healthy = False
            try:
                async with connect(self._url, ping_interval=20, ping_timeout=20, open_timeout=10, close_timeout=5,
                                   max_size=MAX_FRAME_CHARS) as ws:
                    self._ws = ws
                    self.parser.reset()
                    self.cache.reset_sequences(self.venue)
                    self.cache.mark_connected(self.venue, True, int(self.clock_ms()))
                    for m in self._messages(self._auth) + self._messages(self._subs):
                        await self._send(ws, m)
                    healthy = await self._read_loop(ws)
            except asyncio.CancelledError:
                self.cache.mark_connected(self.venue, False, int(self.clock_ms()))
                raise
            except Exception:                                   # any socket / protocol failure: reconnect (never carries a secret)
                self.cache.note_error(self.venue)
            finally:
                self._ws = None
                self.cache.mark_connected(self.venue, False, int(self.clock_ms()))
            if self._stop.is_set():
                break
            failures = 0 if (healthy or self._got_frames) else failures + 1
            delay = backoff_delay_ms(failures, base_ms=self.backoff_base_ms, max_ms=self.backoff_max_ms, jitter=self._jitter)
            await self._wait_stop(delay)

    async def _wait_stop(self, delay_ms: int) -> None:
        assert self._stop_evt is not None
        try:
            await asyncio.wait_for(self._stop_evt.wait(), timeout=delay_ms / 1000)
        except asyncio.TimeoutError:
            pass

    async def _read_loop(self, ws: Any) -> bool:
        """Reads until stop, silence for two ping intervals, a gap (resync by reconnecting: True) or a closed socket (raises)."""
        assert self._stop_evt is not None
        silent = 0
        ping = app_ping_message(self.venue)
        got_any = False
        while not self._stop.is_set():
            recv = asyncio.ensure_future(ws.recv())
            stop = asyncio.ensure_future(self._stop_evt.wait())
            done, _ = await asyncio.wait({recv, stop}, timeout=self.ping_interval_ms / 1000, return_when=asyncio.FIRST_COMPLETED)
            if recv not in done:
                recv.cancel()
            if stop not in done:
                stop.cancel()
            if stop in done or self._stop.is_set():
                await ws.close()
                return True
            if recv not in done:
                silent += 1
                if silent >= 2:
                    return got_any                              # dead socket: reopen
                if ping is not None:
                    await self._send(ws, ping)
                continue
            silent = 0
            raw = recv.result()                                 # a closed socket raises here: reconnect
            got_any = self._got_frames = True
            now = int(self.clock_ms())
            self.cache.note_message(self.venue, now)
            try:
                frame = self.parser.parse(raw, now)
            except (MalformedVenueResponse, ValueError):
                self.cache.note_rejected_frame(self.venue)
                continue
            for reply in frame.replies:
                await self._send(ws, reply)
            gaps = self.cache.apply_frame(self.venue, frame)
            if gaps:
                self.cache.note_resync(self.venue)
                if self.on_resync is not None:
                    try:
                        self.on_resync(self.venue, gaps)
                    except Exception:
                        self.cache.note_error(self.venue)
                await ws.close()                                # resync: a fresh connection brings the venue's snapshots
                return True
        await ws.close()
        return True
