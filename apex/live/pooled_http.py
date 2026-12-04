"""Persistent TLS keep-alive HTTPS connection pool for the mainnet transports (Wave 60 PR-B1, Lane B, standalone, never wired).

What it is. PooledMainnetHttpClient keeps one small pool of verified HTTPS connections per (host, 443) so a signed order does not pay a
new TCP + TLS handshake (measured 2026-11-17: 222 ms a read on a new connection from this PC, mainnet.py). It plugs into every
existing transport through an adapter with that transport's exact callable shape:
  client.as_hl_post()        (url, headers, body: str) -> (status, text)          HLUniversalTransport(http_post=)
  client.as_cex_request()    (method, url, headers, body: str|None) -> (status, text)
                                                                                  CexSignedTransport(http_request=)
  client.as_deribit_request()  (HttpRequest) -> (status, bytes)                   DeribitV2SignedTransport / PolymarketClobTransport /
                                                                                  KalshiRestTransport (http=) (_GatedTransport family)
  client.as_relay_poster()   (url, body: bytes, headers) -> (status, bytes)       onchain_relay_transports (poster=)

No live entry point imports this module (tests/test_live_reachability.py), so LIVE_ORDER_CAPABLE is False. The client holds no key.

Gates (all checked on every request, before any DNS lookup or socket)
  P1 allow_network must be True (default False: every request raises PooledNetworkBlocked after its URL checks, nothing resolved).
  P2 Mainnet only (STRICT_MAINNET_ONLY, cannot be turned off): mainnet_http_and_probe.check_mainnet_url refuses any testnet / sandbox
     / staging / demo marker or host label, http://, a port other than 443, userinfo, fragments, IP literals (canonical or not),
     local names, and any host not on MAINNET_HOST_ALLOWLIST or the owner's validated extra_hosts.
  P3 SSRF / DNS rebinding: EVERY getaddrinfo answer must be a public address (no private / loopback / link-local / multicast /
     reserved / unspecified / site-local / zone-scoped; IPv4-mapped IPv6 unwrapped) before any connect. The TCP socket goes to the
     checked address (pinned) and TLS verifies the certificate against the host name (server_hostname = SNI). A pooled connection is
     only ever reused for the host and pinned address it was opened to.
  P4 No proxy (http.client never reads proxy variables), no redirect (a 3xx comes back as its status; Location is never followed),
     TLS 1.3 minimum by default (min_tls="1.2" is the only other choice), certificate + host name verified, TCP_NODELAY=1, bounded
     connect and read timeouts, bounded reply size.
  P5 Whole-request deadline (Wave 61 B2): every request() call, GET retries included, finishes or raises within request_deadline_s
     (default 20 s, bound [0.5, 300]) of its start: DNS + connect + TLS + send + status line + headers + full body. A venue that
     stalls or trickles its reply one byte at a time can no longer hold a caller (and any transport lock it holds, with a HALT
     queued behind it) past the deadline. Every socket operation of PinnedKeepAliveHTTPSConnection runs with timeout
     min(per-step timeout, time left), re-armed before every recv / send, so no single blocking call outlives the deadline.
  P6 Bounded DNS: getaddrinfo cannot be given a timeout, so a cache miss resolves on a short-lived daemon worker thread and the caller
     waits at most min(dns_timeout_s, time left); a stuck lookup is abandoned (DNS_FAILED, pre-wire), concurrent misses for one host
     share one lookup, and at most DNS_MAX_INFLIGHT lookups may be outstanding at once (DNS_BUSY beyond that). Validated (all-public, P3) answers are cached per host for dns_cache_ttl_s (default 30 s,
     0 disables), so the hot path spawns no thread; a host whose every address failed to connect is dropped from the cache.
  P7 Prewarm (Wave 61 B7): prewarm(hosts, per_host) opens and parks verified connections before the first order through the same
     path as a request's own connect (P1-P6: gates, URL checks, public pinned address, TLS verification, deadline). No request byte
     is written. idle_ttl_s is bound to [IDLE_TTL_MIN_S, IDLE_TTL_MAX_S].
  P8 Keep-warm (Wave 61 B7, off by default): start_keep_warm({host: probe URL or None}) refreshes each host's parked connections
     before idle_ttl_s with ONLY the caller's GET / HEAD of a time / ping / status endpoint (no query, header or body: never a write,
     never an order endpoint), or, with None, by re-connecting without writing anything. Bounded rate (interval >= 1 s, a few
     probes / connects per host per tick, each bounded by KEEP_WARM_DEADLINE_S), one daemon thread or caller-driven ticks,
     stop_keep_warm() / close() stop it. The request path never starts a thread for it nor waits on it.

Request lifecycle and the no-blind-resend rule (GROUND_TRUTH 0: lookup first, never resend blind)
  ACQUIRE  newest idle connection for (host, 443) younger than idle_ttl_s whose socket is still quiet (a readable idle socket means
           the server closed it or sent junk: it is discarded BEFORE anything is written; TLS 1.3 session tickets that arrived after
           the handshake are consumed without writing and do not count), else a new pinned connection. Connect /
           handshake failures move on to the next checked address: nothing has been written yet.
  SEND     request + response read. GET / HEAD only: a connection-broken error (reset, remote disconnect, bad status line, broken
           pipe) is retried on a FRESH connection up to get_retries times. Every other method (POST / PUT / DELETE / PATCH): once
           request() has started the bytes may be at the venue, so any failure raises ConnectionDroppedUncertain and is NEVER
           retried here; the caller runs its lookup-first reconciliation. Every adapter maps that to the transport's own
           "outcome unknown" path (VenueUnknownError / TransportError / SEND_UNCONFIRMED).
  RELEASE  a fully read response on a connection the server keeps alive goes back to the idle pool (bounded per host and in total;
           the oldest idle connection is closed on overflow); anything else is closed.

Invariants
  H1 No byte leaves the process unless P1-P3 passed for that exact request.
  H2 A non-idempotent request is written at most once per call (no retry after request() started).
  H3 No exception message, repr or stats() ever holds a header value, body, query string, URL path or credential (scrub()).
  H4 close() closes every idle connection; a connection checked out at close time is closed when it comes back; a closed client
     refuses every request.
  H5 request() returns or raises within request_deadline_s (plus scheduling jitter) whatever DNS or the venue does (P5, P6).
  H6 Keep-warm writes nothing but its validated GET / HEAD probe, only on a connection it has taken out of the pool and checked quiet;
     close() and stop_keep_warm() leave no keep-warm thread behind (bounded join).

Failure modes
  DNS failure / empty / private answer / DNS timeout / DNS_BUSY -> pre-wire refusal (pre_wire True), safe for any method. Deadline
  reached in TCP connect or the TLS handshake -> ConnectFailed (pre-wire). Deadline reached after request() started -> a socket
  timeout inside the exchange: a GET / HEAD raises ReadFailed (never retried once the time is spent), a write raises
  ConnectionDroppedUncertain (lookup first, never resend blind). Stale keep-alive socket -> detected
  idle and replaced before writing. Server drop after the write -> GET retried on a fresh connection, a write raises
  ConnectionDroppedUncertain. Oversized reply -> ResponseTooLarge (post-wire, outcome unknown for writes). Thread safety: the pool is
  guarded by one lock; a connection is used by one thread at a time.
"""
from __future__ import annotations

import functools
import http.client
import io
import ipaddress
import re
import select
import socket
import ssl
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Callable, Deque, Dict, Iterable, List, Mapping, Optional, Tuple, Union

from .mainnet_http_and_probe import (MAINNET_HOST_ALLOWLIST, MainnetHttpError, TestnetRejectedError, check_mainnet_url, owner_hosts,
                                     scrub_text)
from .onchain_relay_transports import TransportBlocked as RelayTransportBlocked

LIVE_ORDER_CAPABLE = False            # no live entry point imports this module; wiring it is the owner's Lane B promotion
STRICT_MAINNET_ONLY = True            # owner directive 2026-12-02; nothing in this module can turn it off
EXECUTION_MODE = "HTTP_POOL_UNWIRED"
MODULE_ID = "apex.live.pooled_http"

HTTPS_PORT = 443
DEFAULT_CONNECT_TIMEOUT_S = 5.0
DEFAULT_READ_TIMEOUT_S = 10.0
DEFAULT_IDLE_TTL_S = 20.0             # below the common 60 s server keep-alive: an idle socket is retired before the server drops it
IDLE_TTL_MIN_S, IDLE_TTL_MAX_S = 0.0, 300.0   # idle_ttl_s bound (0 = never reuse); a peer-closed socket is caught by the liveness check
PREWARM_MAX_HOSTS = 16                # P7: hosts per prewarm() / keep-warm plan
KEEP_WARM_MIN_INTERVAL_S = 1.0        # P8: fastest keep-warm tick (rate bound); the slowest is idle_ttl_s / 2
KEEP_WARM_DEADLINE_S = 5.0            # P8: one keep-warm probe or connect, whole (min with request_deadline_s)
KEEP_WARM_PROBE_MAX_BYTES = 64 * 1024  # P8: a time / ping answer is tiny; anything larger closes the connection
KEEP_WARM_METHODS = frozenset({"GET", "HEAD"})   # P8: never a write
KEEP_WARM_BACKOFF_S = 60.0           # P8: a 418 / 429 / 5xx probe answer suspends that host's probes at least this long ...
KEEP_WARM_BACKOFF_MAX_S = 900.0      # ... doubling per consecutive refusal up to this; the host then runs in no-write mode
KEEP_WARM_BACKOFF_STATUSES = frozenset({418, 429})   # plus any status >= 500
_KEEP_WARM_PING_SEGMENTS = frozenset({"time", "ping", "status", "health", "healthz", "heartbeat", "gettime", "servertime",
                                      "systemstatus"})
_HOST_RE = re.compile(r"[A-Za-z0-9.-]{1,253}")
DEFAULT_MAX_IDLE_PER_HOST = 4
DEFAULT_MAX_IDLE_TOTAL = 32
DEFAULT_MAX_RESPONSE_BYTES = 16 * 1024 * 1024
DEFAULT_GET_RETRIES = 1
DEFAULT_REQUEST_DEADLINE_S = 20.0     # P5: whole request (DNS + connect + TLS + send + full read, GET retries included)
DEFAULT_DNS_TIMEOUT_S = 3.0           # P6: longest a caller waits on one getaddrinfo (cache miss only)
DEFAULT_DNS_CACHE_TTL_S = 30.0        # P6: validated answers reused this long (0 = resolve every new connection)
DNS_MAX_INFLIGHT = 8                  # P6: outstanding (possibly stuck) lookup threads per client before new misses are refused
DNS_CACHE_MAX_HOSTS = 256
LATENCY_WINDOW = 512
IDEMPOTENT_METHODS = frozenset({"GET", "HEAD"})
METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "DELETE", "PATCH"})
_HEADER_NAME_RE = re.compile(r"[A-Za-z0-9!#$%&'*+.^_`|~-]{1,64}")
_FORBIDDEN_HEADERS = frozenset({"host", "content-length", "transfer-encoding", "connection", "te", "upgrade", "proxy-authorization",
                                "proxy-connection", "keep-alive"})
_SECRET_HEADER_RE = re.compile(r"(?i)(auth|token|secret|passphrase|passw|api-?key|apikey|signature|sign$|cookie|access-key|bearer"
                               r"|credential|session|x-mbx-apikey|ok-access|x-bapi|kalshi-access|poly|x-flashbots)")
_CONNECTION_BROKEN = (http.client.RemoteDisconnected, http.client.BadStatusLine, http.client.IncompleteRead, ConnectionResetError,
                      ConnectionAbortedError, BrokenPipeError, http.client.CannotSendRequest, http.client.ResponseNotReady)


# ------------------------------------------------------------------------------------------------ errors (codes, never secrets)
class PooledHttpError(RuntimeError):
    """A refusal or failure with a stable code. pre_wire True: no byte of this request left the process (safe to treat as not sent)."""

    pre_wire = True

    def __init__(self, code: str, detail: str = "", *, pre_wire: Optional[bool] = None) -> None:
        self.code = code
        self.detail = scrub(detail)[:160]
        if pre_wire is not None:
            self.pre_wire = pre_wire
        super().__init__(f"{code}: {self.detail}" if self.detail else code)


class PooledNetworkBlocked(PooledHttpError):
    """allow_network is False (or the client is closed): nothing was resolved, connected or sent."""


class PooledUrlRefused(PooledHttpError):
    """The URL, a header or a DNS answer failed the mainnet / SSRF checks: nothing was sent."""


class ConnectFailed(PooledHttpError):
    """TCP or TLS failed on every checked address: nothing was written."""


class ConnectionDroppedUncertain(PooledHttpError):
    """A write (POST / PUT / DELETE / PATCH) failed after request() started: the venue may hold it. Never retried here: the caller
    must look the order up first (lookup-first reconciliation) before anything is sent again."""

    pre_wire = False


class ResponseTooLarge(PooledHttpError):
    pre_wire = False


class ReadFailed(PooledHttpError):
    """A GET / HEAD that still failed after its retries (reads only: nothing was changed at the venue)."""

    pre_wire = False


def scrub(text: Any, secrets: Iterable[str] = ()) -> str:
    """text with every known secret value and every secret-looking token replaced by ***, control characters removed (H3)."""
    return scrub_text(text if isinstance(text, str) else str(text), secrets)


# ------------------------------------------------------------------------------------------------ connections
def ip_is_public(ip: Any) -> bool:
    """True only for a globally routable unicast address (P3)."""
    if isinstance(ip, ipaddress.IPv6Address) and getattr(ip, "scope_id", None):
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return bool(ip.is_global) and not (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast
                                       or ip.is_unspecified or getattr(ip, "is_site_local", False))


def default_resolver(host: str, port: int) -> List[str]:
    out: List[str] = []
    for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM):
        addr = str(info[4][0])
        if addr not in out:
            out.append(addr)
    return out


class RequestDeadline:
    """The absolute time.monotonic() deadline of the request a connection is serving (None: no deadline, per-step timeouts only).
    clamp(t) is the timeout for the next blocking socket step: min(t, time left); socket.timeout once the deadline has passed (P5)."""

    __slots__ = ("at",)

    def __init__(self) -> None:
        self.at: Optional[float] = None

    def clamp(self, timeout_s: float) -> float:
        if self.at is None:
            return timeout_s
        left = self.at - time.monotonic()
        if left <= 0:
            raise socket.timeout("REQUEST_DEADLINE_EXCEEDED")
        return min(timeout_s, left)


class _DeadlineSocketReader(io.RawIOBase):
    """Raw reader over the response's own socket file (which keeps the socket's io reference, so http.client's hand-over of a
    Connection: close socket to the response still works) that re-arms the socket timeout to the time left before EVERY recv: a reply
    trickled one byte per (read_timeout - epsilon) can no longer outlive the request deadline (P5)."""

    def __init__(self, raw: Any, sock: Any, deadline: RequestDeadline, read_timeout_s: float) -> None:
        super().__init__()
        self._raw, self._sock, self._deadline, self._read_timeout = raw, sock, deadline, read_timeout_s

    def readable(self) -> bool:
        return True

    def readinto(self, b: Any) -> Optional[int]:
        self._sock.settimeout(self._deadline.clamp(self._read_timeout))
        return self._raw.readinto(b)

    def close(self) -> None:
        if not self.closed:
            try:
                self._raw.close()
            finally:
                super().close()


class _DeadlineHTTPResponse(http.client.HTTPResponse):
    """http.client.HTTPResponse whose status line, headers and body are all read through _DeadlineSocketReader."""

    def __init__(self, sock: Any, debuglevel: int = 0, method: Optional[str] = None, url: Optional[str] = None, *,
                 apex_deadline: RequestDeadline, apex_read_timeout_s: float) -> None:
        super().__init__(sock, debuglevel, method, url)
        raw = self.fp.detach()                     # nothing buffered yet; keeps the socket file (and its io reference)
        self.fp = io.BufferedReader(_DeadlineSocketReader(raw, sock, apex_deadline, apex_read_timeout_s))


class PinnedKeepAliveHTTPSConnection(http.client.HTTPSConnection):
    """TLS to `host` (certificate + host name verified, SNI = host) over a TCP socket to a pre-checked public address, TCP_NODELAY=1,
    connect timeout for the handshake and read timeout afterwards. HTTP/1.1 keep-alive is http.client's default. Every blocking step
    (TCP connect, TLS handshake, each send, each recv) is also clamped to the time left before the armed request deadline (P5)."""

    def __init__(self, host: str, pinned_ip: str, *, connect_timeout_s: float, read_timeout_s: float, context: ssl.SSLContext) -> None:
        super().__init__(host, HTTPS_PORT, timeout=connect_timeout_s, context=context)
        self.apex_pinned_ip = pinned_ip
        self._apex_ctx = context
        self._apex_read_timeout = read_timeout_s
        self.apex_deadline = RequestDeadline()
        self.response_class = functools.partial(_DeadlineHTTPResponse, apex_deadline=self.apex_deadline,
                                                apex_read_timeout_s=read_timeout_s)

    def apex_set_deadline(self, at: Optional[float]) -> None:
        """Arm the absolute time.monotonic() deadline of the request about to use this connection (the pool calls this every time)."""
        self.apex_deadline.at = at

    def connect(self) -> None:
        sock = socket.create_connection((self.apex_pinned_ip, HTTPS_PORT), self.apex_deadline.clamp(self.timeout))
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            if self.apex_deadline.at is not None:  # the TLS handshake as a whole is bounded by min(connect timeout, time left)
                sock.settimeout(self.apex_deadline.clamp(self.timeout))
            tls = self._apex_ctx.wrap_socket(sock, server_hostname=self.host)
        except BaseException:                      # a failed handshake must not leak the TCP socket
            sock.close()
            raise
        tls.settimeout(self._apex_read_timeout)
        self.sock = tls

    def send(self, data: Any) -> None:
        """http.client's send, with the socket timeout re-armed to min(read timeout, time left) before every partial send (an
        SSLSocket.sendall would apply the timeout per chunk, so a peer that drains one byte at a time could outlive the deadline)."""
        if self.sock is None:
            if not self.auto_open:
                raise http.client.NotConnected()
            self.connect()
        if not isinstance(data, (bytes, bytearray, memoryview)):
            return super().send(data)              # file-like / iterable bodies (never produced by the pool) keep stdlib behaviour
        sock = self.sock
        sys.audit("http.client.send", self, data)
        view = memoryview(data).cast("B")
        while len(view):
            sock.settimeout(self.apex_deadline.clamp(self._apex_read_timeout))
            n = sock.send(view)
            view = view[n:]
        return None


ConnectionFactory = Callable[[str, str, float, float, ssl.SSLContext], Any]


def _default_factory(host: str, ip: str, connect_timeout_s: float, read_timeout_s: float, ctx: ssl.SSLContext) -> Any:
    return PinnedKeepAliveHTTPSConnection(host, ip, connect_timeout_s=connect_timeout_s, read_timeout_s=read_timeout_s, context=ctx)


def make_tls_context(min_tls: str = "1.3") -> ssl.SSLContext:
    if min_tls not in ("1.3", "1.2"):
        raise ValueError("min_tls must be '1.3' or '1.2'")
    ctx = ssl.create_default_context()            # CERT_REQUIRED + check_hostname
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3 if min_tls == "1.3" else ssl.TLSVersion.TLSv1_2
    ctx.check_hostname = True
    ctx.verify_mode = ssl.CERT_REQUIRED
    return ctx


def idle_connection_alive(conn: Any) -> bool:
    """An idle keep-alive connection is usable only while its socket is quiet: readable means EOF (server closed) or unsolicited bytes.

    One exception (Wave 61 B7, P7): a TLS 1.3 server sends its NewSessionTicket records just after the handshake, so a connection
    opened by prewarm() and never used yet is readable although nothing is wrong. A readable TLS socket is therefore read once without
    blocking: OpenSSL consumes TLS-only records itself and reports "want read" when no application byte follows (quiet: alive); EOF,
    close_notify, an alert or any application byte means dead. Nothing is ever written here."""
    sock = getattr(conn, "sock", None)
    if sock is None:
        return False
    for _ in range(4):                                         # bounded: a few rounds of post-handshake records at most
        try:
            pending = getattr(sock, "pending", None)
            if callable(pending) and pending():
                return False                                   # decrypted application bytes already buffered: unsolicited
            readable, _, _ = select.select([sock], [], [], 0)
        except (OSError, ValueError):
            return False
        if not readable:
            return True
        if not isinstance(sock, ssl.SSLSocket):
            return False                                       # plain socket: readable is EOF or junk
        try:
            prev = sock.gettimeout()
            sock.settimeout(0.0)
            try:
                data = sock.recv(1)
            finally:
                sock.settimeout(prev)
        except (ssl.SSLWantReadError, ssl.SSLWantWriteError, BlockingIOError):
            continue                                           # only TLS records (session tickets) were waiting: look again
        except (OSError, ValueError):
            return False                                       # close_notify, alert, reset, EOF in violation of protocol
        return False                                           # b"" (EOF) or an unsolicited application byte
    return False


@dataclass
class _Idle:
    conn: Any
    ip: str
    last_used: float


class _DnsLookup:
    """One outstanding getaddrinfo for a host, shared by every caller that misses the cache while it runs (P6)."""

    __slots__ = ("done", "addrs", "error")

    def __init__(self) -> None:
        self.done = threading.Event()
        self.addrs: Optional[List[Any]] = None
        self.error: Optional[BaseException] = None


def _arm_deadline(conn: Any, at: Optional[float]) -> None:
    arm = getattr(conn, "apex_set_deadline", None)
    if callable(arm):
        arm(at)


class PooledMainnetHttpClient:
    """Thread-safe keep-alive HTTPS pool for mainnet venue hosts (module docstring P1-P4, H1-H4). request(method, url, headers, body)
    -> (status, bytes); adapters give each transport its exact callable shape. Use as a context manager or call close()."""

    trust_env = False

    def __init__(self, *, allow_network: bool = False, extra_hosts: Iterable[str] = (), max_idle_per_host: int = DEFAULT_MAX_IDLE_PER_HOST,
                 max_idle_total: int = DEFAULT_MAX_IDLE_TOTAL, idle_ttl_s: float = DEFAULT_IDLE_TTL_S,
                 connect_timeout_s: float = DEFAULT_CONNECT_TIMEOUT_S, read_timeout_s: float = DEFAULT_READ_TIMEOUT_S,
                 max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES, get_retries: int = DEFAULT_GET_RETRIES, min_tls: str = "1.3",
                 resolver: Optional[Callable[[str, int], List[str]]] = None, connection_factory: Optional[ConnectionFactory] = None,
                 clock: Optional[Callable[[], float]] = None, liveness_probe: Optional[Callable[[Any], bool]] = None,
                 secrets: Iterable[str] = (), request_deadline_s: float = DEFAULT_REQUEST_DEADLINE_S,
                 dns_timeout_s: float = DEFAULT_DNS_TIMEOUT_S, dns_cache_ttl_s: float = DEFAULT_DNS_CACHE_TTL_S) -> None:
        if allow_network is not True and allow_network is not False:
            raise ValueError("allow_network must be True or False")
        for name, v, lo, hi in (("max_idle_per_host", max_idle_per_host, 0, 64), ("max_idle_total", max_idle_total, 0, 1024),
                                ("max_response_bytes", max_response_bytes, 1024, 64 * 1024 * 1024), ("get_retries", get_retries, 0, 3)):
            if type(v) is not int or not lo <= v <= hi:
                raise ValueError(f"{name} must be an int in [{lo}, {hi}]")
        for name, f, lo, hi in (("idle_ttl_s", idle_ttl_s, IDLE_TTL_MIN_S, IDLE_TTL_MAX_S), ("connect_timeout_s", connect_timeout_s, 0.1, 60.0),
                                ("read_timeout_s", read_timeout_s, 0.1, 120.0), ("request_deadline_s", request_deadline_s, 0.5, 300.0),
                                ("dns_timeout_s", dns_timeout_s, 0.1, 30.0), ("dns_cache_ttl_s", dns_cache_ttl_s, 0.0, 300.0)):
            if isinstance(f, bool) or not isinstance(f, (int, float)) or not lo <= float(f) <= hi:   # NaN fails the range check
                raise ValueError(f"{name} must be a number in [{lo}, {hi}]")
        self.allow_network: bool = allow_network
        self.extra_hosts = owner_hosts(list(extra_hosts))
        self.max_idle_per_host, self.max_idle_total = max_idle_per_host, max_idle_total
        self.idle_ttl_s, self.connect_timeout_s, self.read_timeout_s = float(idle_ttl_s), float(connect_timeout_s), float(read_timeout_s)
        self.max_response_bytes, self.get_retries = max_response_bytes, get_retries
        self.request_deadline_s, self.dns_timeout_s = float(request_deadline_s), float(dns_timeout_s)
        self.dns_cache_ttl_s = float(dns_cache_ttl_s)
        self._ctx = make_tls_context(min_tls)
        self.min_tls = min_tls
        self._resolve = resolver or default_resolver
        self._factory = connection_factory or _default_factory
        self._clock = clock or time.monotonic
        self._alive = liveness_probe or idle_connection_alive
        self._secrets = tuple(s for s in secrets if isinstance(s, str) and len(s) >= 4)
        self._lock = threading.Lock()
        self._idle: Dict[Tuple[str, int], Deque[_Idle]] = {}
        self._dns_cache: Dict[str, Tuple[float, Tuple[str, ...]]] = {}     # host -> (expires at, validated public addresses)
        self._dns_pending: Dict[str, _DnsLookup] = {}
        self._dns_inflight = 0
        self._closed = False
        self._n: Dict[str, int] = {k: 0 for k in ("requests", "pool_hits", "pool_misses", "connects", "connect_failures",
                                                  "evicted_ttl", "evicted_dead", "evicted_overflow", "closed_by_server",
                                                  "get_retries", "uncertain_drops", "errors", "dns_lookups", "dns_cache_hits",
                                                  "dns_timeouts", "deadline_exceeded", "prewarm_connects", "prewarm_failures",
                                                  "keep_warm_backoffs", "keep_warm_backoff_ticks",
                                                  "keep_warm_ticks", "keep_warm_probes", "keep_warm_connects", "keep_warm_failures")}
        self._lat: Dict[str, Deque[float]] = {"hit": deque(maxlen=LATENCY_WINDOW), "miss": deque(maxlen=LATENCY_WINDOW)}
        # P8 keep-warm: off until start_keep_warm(); the plan is ((host, probe target or None), ...)
        self._kw_plan: Optional[Tuple[Tuple[str, Optional[str]], ...]] = None
        self._kw_method, self._kw_interval_s, self._kw_per_host = "GET", 0.0, 1
        self._kw_stop: Optional[threading.Event] = None
        self._kw_thread: Optional[threading.Thread] = None
        self._kw_tick_lock = threading.Lock()                  # one tick at a time (background thread or keep_warm_tick())
        # A venue that answers a probe with 418 / 429 / 5xx is not probed again until its backoff ends (Binance bans an IP that keeps
        # going after 429s, and that ban would block HALT / FLATTEN sends from the same IP): host -> (suspended until, refusal streak)
        self._kw_backoff: Dict[str, Tuple[float, int]] = {}

    # ------------------------------------------------------------------ lifecycle
    def __enter__(self) -> "PooledMainnetHttpClient":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def close(self) -> None:
        with self._lock:
            self._closed = True
            pools, self._idle = self._idle, {}
            stop = self._kw_stop
        if stop is not None:
            stop.set()                                         # the keep-warm thread exits at its next check (H4)
        for q in pools.values():
            for e in q:
                _close_quietly(e.conn)
        self.stop_keep_warm()

    @property
    def closed(self) -> bool:
        return self._closed

    def __repr__(self) -> str:
        with self._lock:
            idle = sum(len(q) for q in self._idle.values())
        return (f"PooledMainnetHttpClient(allow_network={self.allow_network}, idle={idle}, hosts={len(self._idle)}, "
                f"min_tls={self.min_tls}, closed={self._closed})")

    __str__ = __repr__

    def __reduce_ex__(self, protocol: Any) -> Any:
        raise TypeError("a connection pool cannot be pickled or copied")

    # ------------------------------------------------------------------ stats
    def stats(self) -> Dict[str, Any]:
        """Counters plus pool hit / miss request latency (ms): count, mean, p50, p95, max over the last LATENCY_WINDOW requests."""
        with self._lock:
            out: Dict[str, Any] = dict(self._n)
            out["idle_connections"] = sum(len(q) for q in self._idle.values())
            out["idle_hosts"] = sorted(h for (h, _p), q in self._idle.items() if q)
            for kind, d in self._lat.items():
                vals = sorted(d)
                out[f"latency_{kind}_ms"] = _summary(vals)
        return out

    def idle_count(self, host: Optional[str] = None) -> int:
        with self._lock:
            if host is None:
                return sum(len(q) for q in self._idle.values())
            return len(self._idle.get((host, HTTPS_PORT), ()))

    # ------------------------------------------------------------------ checks
    def _check(self, method: Any, url: Any, headers: Optional[Mapping[str, str]], body: Any) -> Tuple[str, str, str, Dict[str, str], Optional[bytes]]:
        if not isinstance(method, str) or method.upper() not in METHODS:
            raise PooledUrlRefused("METHOD_REFUSED", str(method)[:10])
        method = method.upper()
        try:
            parts, host = check_mainnet_url(url, extra_hosts=self.extra_hosts)
        except TestnetRejectedError as e:
            raise PooledUrlRefused("TESTNET_REFUSED", e.code) from None
        except MainnetHttpError as e:
            raise PooledUrlRefused(e.code, e.detail) from None
        target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        hdrs: Dict[str, str] = {}
        seen = set()
        for k, v in dict(headers or {}).items():
            if not isinstance(k, str) or not _HEADER_NAME_RE.fullmatch(k):
                raise PooledUrlRefused("HEADER_NAME_INVALID")
            if k.lower() in _FORBIDDEN_HEADERS:
                raise PooledUrlRefused("HEADER_FORBIDDEN", k.lower())
            if k.lower() in seen:
                raise PooledUrlRefused("HEADER_DUPLICATE", k.lower())
            if not isinstance(v, str) or any(ord(c) < 32 or ord(c) > 126 for c in v) or len(v) > 8192:
                raise PooledUrlRefused("HEADER_VALUE_INVALID", k)
            seen.add(k.lower())
            hdrs[k] = v
        if body is None:
            data: Optional[bytes] = None
        elif isinstance(body, str):
            data = body.encode("utf-8")
        elif isinstance(body, (bytes, bytearray)):
            data = bytes(body)
        else:
            raise PooledUrlRefused("BODY_TYPE_INVALID", type(body).__name__)
        if data is not None and len(data) > self.max_response_bytes:
            raise PooledUrlRefused("BODY_TOO_LARGE")
        if method in IDEMPOTENT_METHODS and data:
            raise PooledUrlRefused("BODY_ON_READ_REFUSED")
        return method, host, target, hdrs, data

    def _secret_values(self, headers: Mapping[str, str]) -> Tuple[str, ...]:
        return self._secrets + tuple(v for k, v in headers.items() if _SECRET_HEADER_RE.search(k) and len(v) >= 4)

    # ------------------------------------------------------------------ pool
    def _take_idle(self, key: Tuple[str, int]) -> Optional[_Idle]:
        now = self._clock()
        stale: List[Any] = []
        got: Optional[_Idle] = None
        with self._lock:
            q = self._idle.get(key)
            while q:
                e = q.pop()                                    # newest first (LIFO): the warmest socket
                if now - e.last_used > self.idle_ttl_s:
                    self._n["evicted_ttl"] += 1
                    stale.append(e.conn)
                    continue
                got = e
                break
            # anything older than the TTL behind it is retired too
            if q:
                keep = deque(x for x in q if now - x.last_used <= self.idle_ttl_s)
                for x in q:
                    if now - x.last_used > self.idle_ttl_s:
                        self._n["evicted_ttl"] += 1
                        stale.append(x.conn)
                self._idle[key] = keep
        for c in stale:
            _close_quietly(c)
        if got is not None and not self._alive(got.conn):
            with self._lock:
                self._n["evicted_dead"] += 1
            _close_quietly(got.conn)
            return self._take_idle(key)
        return got

    def _put_idle(self, key: Tuple[str, int], conn: Any, ip: str) -> None:
        self._park(key, _Idle(conn, ip, self._clock()))

    def _park(self, key: Tuple[str, int], entry: _Idle) -> None:
        """Back into the idle pool at its last_used position (oldest left, newest right), then the per-host and total bounds."""
        overflow: List[Any] = []
        with self._lock:
            if self._closed or self.max_idle_per_host == 0 or self.max_idle_total == 0:
                overflow.append(entry.conn)
            else:
                q = self._idle.setdefault(key, deque())
                i = len(q)
                while i > 0 and q[i - 1].last_used > entry.last_used:
                    i -= 1
                q.insert(i, entry)
                while len(q) > self.max_idle_per_host:
                    overflow.append(q.popleft().conn)
                    self._n["evicted_overflow"] += 1
                while sum(len(x) for x in self._idle.values()) > self.max_idle_total:
                    oldest_key = min((k for k, x in self._idle.items() if x), key=lambda k: self._idle[k][0].last_used)
                    overflow.append(self._idle[oldest_key].popleft().conn)
                    self._n["evicted_overflow"] += 1
        for c in overflow:
            _close_quietly(c)

    def _take_unseen(self, key: Tuple[str, int], seen: List[_Idle], min_age_s: float) -> Optional[_Idle]:
        """The oldest idle entry for key idle for min_age_s or more and not yet in seen, taken OUT of the pool (so no request can use
        it while keep-warm checks it). Entries used more recently are never touched."""
        now = self._clock()
        with self._lock:
            for e in self._idle.get(key, ()):
                if now - e.last_used >= min_age_s and not any(e is s for s in seen):
                    self._idle[key].remove(e)
                    seen.append(e)
                    return e
        return None

    def _lookup(self, host: str, deadline_at: float) -> List[Any]:
        """Bounded getaddrinfo (P6): the resolver runs on a daemon worker; the caller waits at most min(dns_timeout_s, time left).
        Concurrent misses for one host share one lookup, so a stuck resolver costs one thread per host, at most DNS_MAX_INFLIGHT."""
        start = False
        with self._lock:
            job = self._dns_pending.get(host)
            if job is None:
                if self._dns_inflight >= DNS_MAX_INFLIGHT:
                    raise PooledUrlRefused("DNS_FAILED", "DNS_BUSY")
                job = self._dns_pending[host] = _DnsLookup()
                self._dns_inflight += 1
                self._n["dns_lookups"] += 1
                start = True
        if start:
            try:
                threading.Thread(target=self._dns_worker, args=(host, job), name="apex-pooled-dns", daemon=True).start()
            except BaseException:                              # no thread: undo the slot, refuse pre-wire
                self._dns_done(host, job)
                raise PooledUrlRefused("DNS_FAILED", "DNS_THREAD_UNAVAILABLE") from None
        left = deadline_at - time.monotonic()
        wait = min(self.dns_timeout_s, left)
        if wait <= 0 or not job.done.wait(wait):
            with self._lock:
                self._n["dns_timeouts"] += 1
                if left <= self.dns_timeout_s:                 # the request deadline, not dns_timeout_s, cut the wait
                    self._n["deadline_exceeded"] += 1
            raise PooledUrlRefused("DNS_FAILED", "DNS_TIMEOUT")
        if job.error is not None:
            raise PooledUrlRefused("DNS_FAILED", type(job.error).__name__) from None
        return list(job.addrs or ())

    def _dns_worker(self, host: str, job: _DnsLookup) -> None:
        try:
            job.addrs = list(self._resolve(host, HTTPS_PORT))
        except BaseException as e:                             # surfaced to the waiting callers as DNS_FAILED (pre-wire)
            job.error = e
        finally:
            self._dns_done(host, job)

    def _dns_done(self, host: str, job: _DnsLookup) -> None:
        with self._lock:
            if self._dns_pending.get(host) is job:
                del self._dns_pending[host]
            self._dns_inflight -= 1
        job.done.set()

    def _dns_forget(self, host: str) -> None:
        with self._lock:
            self._dns_cache.pop(host, None)

    def _resolve_checked(self, host: str, deadline_at: float) -> List[str]:
        if self.dns_cache_ttl_s > 0:
            now = self._clock()
            with self._lock:
                cached = self._dns_cache.get(host)
                if cached is not None and now < cached[0]:
                    self._n["dns_cache_hits"] += 1
                    return list(cached[1])
        addrs = self._lookup(host, deadline_at)
        if not addrs:
            raise PooledUrlRefused("DNS_EMPTY", host)
        for a in addrs:                                        # every answer, before any connect (no rebinding through a fallback)
            if not isinstance(a, str) or "%" in a:             # a zone-scoped IPv6 answer names a local interface
                raise PooledUrlRefused("SSRF_DNS_PRIVATE_ADDRESS", host)
            try:
                ip = ipaddress.ip_address(a)
            except ValueError:
                raise PooledUrlRefused("SSRF_DNS_UNPARSEABLE", host) from None
            if not ip_is_public(ip):
                raise PooledUrlRefused("SSRF_DNS_PRIVATE_ADDRESS", host)
        ordered = [a for a in addrs if ":" not in a] + [a for a in addrs if ":" in a]
        if self.dns_cache_ttl_s > 0:                           # only a fully validated (all-public) answer is cached
            now = self._clock()
            with self._lock:
                if host not in self._dns_cache and len(self._dns_cache) >= DNS_CACHE_MAX_HOSTS:
                    for h in [h for h, (exp, _a) in self._dns_cache.items() if exp <= now]:
                        del self._dns_cache[h]
                    if len(self._dns_cache) >= DNS_CACHE_MAX_HOSTS:
                        del self._dns_cache[min(self._dns_cache, key=lambda h: self._dns_cache[h][0])]
                self._dns_cache[host] = (now + self.dns_cache_ttl_s, tuple(ordered))
        return ordered

    def _new_connection(self, host: str, deadline_at: float) -> Tuple[Any, str]:
        last = "none"
        for ip in self._resolve_checked(host, deadline_at):
            if time.monotonic() >= deadline_at:               # P5: no new connect once the request's time is spent
                last = "DEADLINE_EXCEEDED"
                with self._lock:
                    self._n["deadline_exceeded"] += 1
                break
            conn = self._factory(host, ip, self.connect_timeout_s, self.read_timeout_s, self._ctx)
            _arm_deadline(conn, deadline_at)
            try:
                conn.connect()                                 # TCP + TLS only: no request byte written
            except OSError as e:                               # ssl.SSLError and timeouts are OSError
                _close_quietly(conn)
                last = type(e).__name__
                with self._lock:
                    self._n["connect_failures"] += 1
                continue
            with self._lock:
                self._n["connects"] += 1
            return conn, ip
        self._dns_forget(host)                                 # every address failed: resolve afresh next time
        raise ConnectFailed("CONNECT_FAILED", f"{host}: {last}")

    # ------------------------------------------------------------------ the request
    def request(self, method: str, url: str, headers: Optional[Mapping[str, str]] = None,
                body: Union[str, bytes, None] = None) -> Tuple[int, bytes]:
        """One HTTPS request -> (status, body bytes). Any status is returned as is (3xx included: never followed). Raises
        PooledHttpError subclasses; ConnectionDroppedUncertain for a write that may have reached the venue."""
        method, host, target, hdrs, data = self._check(method, url, headers, body)
        if self._closed:
            raise PooledNetworkBlocked("CLIENT_CLOSED")
        if self.allow_network is not True:
            raise PooledNetworkBlocked("NETWORK_DISABLED", "allow_network is False")
        secrets = self._secret_values(hdrs)
        key = (host, HTTPS_PORT)
        idempotent = method in IDEMPOTENT_METHODS
        deadline_at = time.monotonic() + self.request_deadline_s     # P5: one budget for the whole call, GET retries included
        with self._lock:
            self._n["requests"] += 1
        attempts = 0
        while True:
            attempts += 1
            t0 = time.perf_counter()
            entry = self._take_idle(key)
            hit = entry is not None
            try:
                if entry is not None:
                    conn, ip = entry.conn, entry.ip
                    _arm_deadline(conn, deadline_at)
                else:
                    conn, ip = self._new_connection(host, deadline_at)
            except PooledHttpError:
                with self._lock:
                    self._n["errors"] += 1
                raise
            with self._lock:
                self._n["pool_hits" if hit else "pool_misses"] += 1
            try:
                status, raw, keep = self._exchange(conn, method, target, hdrs, data)
            except ResponseTooLarge:
                _close_quietly(conn)
                with self._lock:
                    self._n["errors"] += 1
                raise
            except Exception as e:
                _close_quietly(conn)
                broken = isinstance(e, _CONNECTION_BROKEN)
                time_left = deadline_at - time.monotonic()
                if isinstance(e, TimeoutError) and time_left < 0.1:
                    with self._lock:
                        self._n["deadline_exceeded"] += 1
                if idempotent and broken and attempts <= self.get_retries and time_left > 0:
                    with self._lock:
                        self._n["get_retries"] += 1
                    if hit:
                        self._drop_host_idle(key)              # siblings of a dead pooled socket are suspect too
                    continue
                with self._lock:
                    self._n["errors"] += 1
                    if not idempotent:
                        self._n["uncertain_drops"] += 1
                if not idempotent:
                    raise ConnectionDroppedUncertain("CONNECTION_DROPPED_UNCERTAIN",
                                                     scrub(f"{method} {host}: {type(e).__name__}", secrets)) from None
                raise ReadFailed("READ_FAILED", scrub(f"{method} {host}: {type(e).__name__}", secrets)) from None
            dt = (time.perf_counter() - t0) * 1000.0
            with self._lock:
                self._lat["hit" if hit else "miss"].append(dt)
                if not keep:
                    self._n["closed_by_server"] += 1
            if keep and not self._closed:
                self._put_idle(key, conn, ip)
            else:
                _close_quietly(conn)
            return status, raw

    def _drop_host_idle(self, key: Tuple[str, int]) -> None:
        with self._lock:
            q = self._idle.pop(key, deque())
            self._n["evicted_dead"] += len(q)
        for e in q:
            _close_quietly(e.conn)

    def _exchange(self, conn: Any, method: str, target: str, headers: Dict[str, str], data: Optional[bytes],
                  max_bytes: Optional[int] = None) -> Tuple[int, bytes, bool]:
        limit = self.max_response_bytes if max_bytes is None else max_bytes
        send_headers = dict(headers)
        send_headers.setdefault("Accept-Encoding", "identity")
        conn.request(method, target, body=data, headers=send_headers)
        resp = conn.getresponse()
        raw = resp.read(limit + 1)
        if len(raw) > limit:
            raise ResponseTooLarge("REPLY_TOO_LARGE", pre_wire=False)
        keep = not bool(getattr(resp, "will_close", True)) and bool(resp.isclosed())
        return int(resp.status), bytes(raw), keep

    # ------------------------------------------------------------------ P7 prewarm / P8 keep-warm (Wave 61 B7)
    def _gate(self) -> None:
        if self._closed:
            raise PooledNetworkBlocked("CLIENT_CLOSED")
        if self.allow_network is not True:
            raise PooledNetworkBlocked("NETWORK_DISABLED", "allow_network is False")

    def _checked_host(self, host: Any) -> str:
        """A bare host name through the same mainnet / SSRF URL checks as a request (P2): the canonical lower-case host."""
        if not isinstance(host, str) or not _HOST_RE.fullmatch(host):
            raise PooledUrlRefused("URL_HOST_INVALID", "a bare host name is required")
        return self._check("GET", f"https://{host}/", None, None)[1]

    def _checked_hosts(self, hosts: Union[str, Iterable[str]]) -> List[str]:
        items = [hosts] if isinstance(hosts, str) else list(hosts)
        names: List[str] = []
        for h in items:
            c = self._checked_host(h)
            if c not in names:
                names.append(c)
        if not 1 <= len(names) <= PREWARM_MAX_HOSTS:
            raise ValueError(f"between 1 and {PREWARM_MAX_HOSTS} hosts")
        return names

    def _check_per_host(self, per_host: Any) -> int:
        if self.idle_ttl_s <= 0 or self.max_idle_per_host == 0 or self.max_idle_total == 0:
            raise ValueError("this pool parks no idle connection (idle_ttl_s 0 or max_idle 0): nothing to warm")
        if type(per_host) is not int or not 1 <= per_host <= self.max_idle_per_host:
            raise ValueError(f"per_host must be an int in [1, max_idle_per_host={self.max_idle_per_host}]")
        return per_host

    def prewarm(self, hosts: Union[str, Iterable[str]], per_host: int = 1) -> Dict[str, Dict[str, Any]]:
        """P7: open and park up to per_host verified connections per host ahead of the first order, so that order reuses a warm socket
        instead of paying TCP + TLS (2 network round trips) on the order path. Same path as a request's own connect: mainnet / SSRF
        URL checks, bounded cached DNS with every answer public, pinned address, TLS 1.3 with certificate + host name verified, bounded
        by request_deadline_s per connection. No request byte is written. A connection that is not quiet after the handshake is
        dropped. Idle connections already parked and younger than idle_ttl_s count toward per_host.
        -> {host: {"opened": n, "idle": parked now, "error": code or None}}; a connect failure on one host does not stop the others.
        Refuses (nothing opened) when the client is closed, allow_network is False, or any host fails the checks."""
        names = self._checked_hosts(hosts)
        per_host = self._check_per_host(per_host)
        self._gate()
        return {h: self._top_up(h, per_host, self.idle_ttl_s, self.request_deadline_s, "prewarm") for h in names}

    def _top_up(self, host: str, per_host: int, fresh_age_s: float, deadline_s: float, counter: str,
                stop: Optional[threading.Event] = None) -> Dict[str, Any]:
        key = (host, HTTPS_PORT)
        now = self._clock()
        with self._lock:
            fresh = sum(1 for e in self._idle.get(key, ()) if now - e.last_used <= fresh_age_s)
        opened, error = 0, None
        for _ in range(max(0, per_host - fresh)):
            if self._closed:
                error = "CLIENT_CLOSED"
                break
            if stop is not None and stop.is_set():
                error = "STOPPED"
                break
            try:
                conn, ip = self._new_connection(host, time.monotonic() + deadline_s)
            except PooledHttpError as e:
                error = e.code
                with self._lock:
                    self._n[f"{counter}_failures"] += 1
                break
            _arm_deadline(conn, None)                          # parked: the next request arms its own deadline
            if not self._alive(conn):
                _close_quietly(conn)
                error = "NOT_QUIET_AFTER_HANDSHAKE"
                with self._lock:
                    self._n[f"{counter}_failures"] += 1
                break
            with self._lock:
                self._n[f"{counter}_connects"] += 1
            self._put_idle(key, conn, ip)
            opened += 1
        return {"opened": opened, "idle": self.idle_count(host), "error": error}

    def _checked_probe(self, method: str, host: str, url: Any) -> str:
        """A keep-warm probe: a plain GET / HEAD of a time / ping / status endpoint on the same host. No query string (so no
        parameters and no signature), no header, no body; the last path segment must name a ping-like endpoint, which keeps every
        order / cancel / transfer / exchange path out by construction. -> the request target."""
        _m, h, target, _hd, _d = self._check(method, url, None, None)
        if h != host:
            raise PooledUrlRefused("KEEP_WARM_PROBE_REFUSED", "probe host differs from its key")
        if "?" in target:
            raise PooledUrlRefused("KEEP_WARM_PROBE_REFUSED", "query string")
        last = target.rstrip("/").rsplit("/", 1)[-1].lower().replace("-", "").replace("_", "")
        if last not in _KEEP_WARM_PING_SEGMENTS:
            raise PooledUrlRefused("KEEP_WARM_PROBE_REFUSED", "not a time / ping / status endpoint")
        return target

    def start_keep_warm(self, probes: Mapping[str, Optional[str]], *, interval_s: Optional[float] = None,
                        per_host: Optional[int] = None, probe_method: str = "GET", background: bool = True) -> None:
        """P8 (off by default): keep per_host warm connections per host so no order after a quiet spell pays a cold connect.
        probes maps host -> probe URL or None. Every interval_s (default idle_ttl_s / 2, bound [KEEP_WARM_MIN_INTERVAL_S,
        idle_ttl_s / 2]) each idle connection of the host that has been quiet for interval_s / 2 or more is taken out of the pool,
        checked quiet (else dropped), and then:
          probe URL  refreshed with exactly that one GET (or HEAD) of a time / ping / status endpoint (_checked_probe): never a write,
                     never an order endpoint, never a header, body or query string; a connection kept alive by the server goes back.
          None       put back untouched: no request byte is ever written to that host; freshness comes from re-connecting.
        Then the host is topped up to per_host connections that will still be inside idle_ttl_s at the next tick (prewarm's path).
        Rate bound: per tick per host at most max_idle_per_host probes and per_host connects, each bounded by KEEP_WARM_DEADLINE_S.
        background True runs the ticks on one daemon thread ("apex-pooled-keepwarm"); False only stores the plan and the caller
        drives keep_warm_tick() from its own scheduler (no thread at all). The request path never starts or waits on any of it.
        stop_keep_warm() and close() stop it."""
        if not isinstance(probe_method, str) or probe_method.upper() not in KEEP_WARM_METHODS:
            raise PooledUrlRefused("KEEP_WARM_METHOD_REFUSED", str(probe_method)[:10])
        method = probe_method.upper()
        if not isinstance(probes, Mapping) or not 1 <= len(probes) <= PREWARM_MAX_HOSTS:
            raise ValueError(f"probes must map 1 to {PREWARM_MAX_HOSTS} hosts to a probe URL or None")
        plan: List[Tuple[str, Optional[str]]] = []
        for host, url in probes.items():
            h = self._checked_host(host)
            if any(h == x for x, _t in plan):
                raise ValueError("duplicate host in probes")
            if url is not None and not isinstance(url, str):
                raise PooledUrlRefused("KEEP_WARM_PROBE_REFUSED", "a probe is one URL string or None")
            plan.append((h, None if url is None else self._checked_probe(method, h, url)))
        hi = self.idle_ttl_s / 2.0
        iv = hi if interval_s is None else interval_s
        if isinstance(iv, bool) or not isinstance(iv, (int, float)) or not KEEP_WARM_MIN_INTERVAL_S <= float(iv) <= hi:
            raise ValueError(f"interval_s must be a number in [{KEEP_WARM_MIN_INTERVAL_S}, idle_ttl_s / 2 = {hi}]")
        ph = self._check_per_host(min(2, self.max_idle_per_host) if per_host is None else per_host)
        if background is not True and background is not False:
            raise ValueError("background must be True or False")
        self._gate()
        thread: Optional[threading.Thread] = None
        with self._lock:
            if self._kw_plan is not None or (self._kw_thread is not None and self._kw_thread.is_alive()):
                raise ValueError("keep-warm is already running: stop_keep_warm() first")
            self._kw_plan, self._kw_method, self._kw_interval_s, self._kw_per_host = tuple(plan), method, float(iv), ph
            if background:
                stop = threading.Event()
                thread = threading.Thread(target=self._kw_loop, args=(stop,), name="apex-pooled-keepwarm", daemon=True)
                self._kw_stop, self._kw_thread = stop, thread
        if thread is not None:
            try:
                thread.start()
            except BaseException:
                self.stop_keep_warm()
                raise

    @property
    def keep_warm_running(self) -> bool:
        with self._lock:
            t = self._kw_thread
            return self._kw_plan is not None or (t is not None and t.is_alive())

    def stop_keep_warm(self, timeout_s: Optional[float] = None) -> bool:
        """Stop keep-warm (idempotent). Waits for the background thread up to timeout_s (default: one keep-warm step + 2 s). A
        connection the thread holds at that moment goes back to the pool (or is closed if the client is closed). -> thread gone."""
        with self._lock:
            stop, thread = self._kw_stop, self._kw_thread
            self._kw_plan, self._kw_stop, self._kw_thread = None, None, None
        if stop is not None:
            stop.set()
        if thread is None or thread is threading.current_thread():
            return True
        thread.join(min(self.request_deadline_s, KEEP_WARM_DEADLINE_S) + 2.0 if timeout_s is None else timeout_s)
        return not thread.is_alive()

    def keep_warm_tick(self) -> Dict[str, Dict[str, Any]]:
        """One keep-warm pass now, on the caller's thread (start_keep_warm(background=False) for a caller-driven schedule)."""
        with self._lock:
            stop = self._kw_stop
        return self._kw_tick(stop or threading.Event())

    def _kw_loop(self, stop: threading.Event) -> None:
        while not stop.is_set() and not self._closed:
            try:
                self._kw_tick(stop)
            except Exception:                                  # a tick never kills the thread; counted, retried next tick
                with self._lock:
                    self._n["keep_warm_failures"] += 1
            if stop.wait(self._kw_interval_s):
                return

    def _kw_tick(self, stop: threading.Event) -> Dict[str, Dict[str, Any]]:
        with self._kw_tick_lock:
            with self._lock:
                plan, method, iv, per_host = self._kw_plan, self._kw_method, self._kw_interval_s, self._kw_per_host
            if plan is None or self._closed or self.allow_network is not True:
                return {}
            with self._lock:
                self._n["keep_warm_ticks"] += 1
            out: Dict[str, Dict[str, Any]] = {}
            for host, target in plan:
                if stop.is_set() or self._closed:
                    break
                out[host] = self._kw_host(host, target, method, iv, per_host, stop)
            return out

    def _kw_host(self, host: str, target: Optional[str], method: str, iv: float, per_host: int,
                 stop: threading.Event) -> Dict[str, Any]:
        key = (host, HTTPS_PORT)
        step_s = min(self.request_deadline_s, KEEP_WARM_DEADLINE_S)
        if target is not None:
            with self._lock:
                until = self._kw_backoff.get(host, (0.0, 0))[0]
                if self._clock() < until:                      # backing off: no request to this host, reconnect-only mode
                    target = None
                    self._n["keep_warm_backoff_ticks"] += 1
        seen: List[_Idle] = []
        probed = 0
        for _ in range(self.max_idle_per_host):                # every parked connection looked at once per tick, at most
            if stop.is_set() or self._closed:
                break
            e = self._take_unseen(key, seen, iv / 2.0)         # one used within iv / 2 (its reply proved it alive) is left be
            if e is None:
                break
            if self._clock() - e.last_used > self.idle_ttl_s:
                with self._lock:
                    self._n["evicted_ttl"] += 1
                _close_quietly(e.conn)
                continue
            if not self._alive(e.conn):                        # peer closed it while parked: dropped, never written to
                with self._lock:
                    self._n["evicted_dead"] += 1
                _close_quietly(e.conn)
                continue
            if target is None:
                self._park(key, e)                             # no request allowed on this host: back untouched
                continue
            if self._kw_probe(key, e, method, target, step_s):
                probed += 1
        if stop.is_set() or self._closed:
            return {"probed": probed, "opened": 0, "idle": self.idle_count(host), "error": "STOPPED"}
        top = self._top_up(host, per_host, max(0.0, self.idle_ttl_s - 1.5 * iv), step_s, "keep_warm", stop)
        return {"probed": probed, **top}

    def _kw_probe(self, key: Tuple[str, int], e: _Idle, method: str, target: str, step_s: float) -> bool:
        if method not in KEEP_WARM_METHODS:                    # unreachable (start_keep_warm refuses it); never a write
            _close_quietly(e.conn)
            raise PooledUrlRefused("KEEP_WARM_METHOD_REFUSED", method[:10])
        _arm_deadline(e.conn, time.monotonic() + step_s)
        try:
            status, _raw, keep = self._exchange(e.conn, method, target, {}, None, max_bytes=KEEP_WARM_PROBE_MAX_BYTES)
        except Exception:
            _close_quietly(e.conn)
            with self._lock:
                self._n["keep_warm_failures"] += 1
            return False
        host = key[0]
        refused = status in KEEP_WARM_BACKOFF_STATUSES or status >= 500
        with self._lock:
            self._n["keep_warm_probes"] += 1
            if refused:                                        # rate limited / banned / down: stop probing, never just retry next tick
                streak = self._kw_backoff.get(host, (0.0, 0))[1] + 1
                wait = min(KEEP_WARM_BACKOFF_S * (2 ** (streak - 1)), KEEP_WARM_BACKOFF_MAX_S)
                self._kw_backoff[host] = (self._clock() + wait, streak)
                self._n["keep_warm_backoffs"] += 1
            else:
                self._kw_backoff.pop(host, None)
            if not keep:
                self._n["closed_by_server"] += 1
        if refused:
            _close_quietly(e.conn)
            return False
        if keep and not self._closed:
            self._put_idle(key, e.conn, e.ip)
        else:
            _close_quietly(e.conn)
        return True

    # ------------------------------------------------------------------ adapters (each transport's exact callable shape)
    def as_hl_post(self) -> Callable[[str, Mapping[str, str], str], Tuple[int, str]]:
        """HLUniversalTransport(http_post=): (url, headers, body text) -> (status, text). Any raise is the transport's VenueUnknownError."""
        def post(url: str, headers: Mapping[str, str], body: str) -> Tuple[int, str]:
            status, raw = self.request("POST", url, headers, body)
            return status, raw.decode("utf-8", "replace")
        return post

    def as_cex_request(self) -> Callable[[str, str, Mapping[str, str], Optional[str]], Tuple[int, str]]:
        """CexSignedTransport(http_request=) and hl_universal_transport.HttpRequest: (method, url, headers, body|None) -> (status, text)."""
        def call(method: str, url: str, headers: Mapping[str, str], body: Optional[str]) -> Tuple[int, str]:
            status, raw = self.request(method, url, headers, body)
            return status, raw.decode("utf-8", "replace")
        return call

    def as_deribit_request(self) -> Callable[[Any], Tuple[int, bytes]]:
        """deribit_mt5_pred_transports._GatedTransport(http=): (HttpRequest dataclass) -> (status, bytes). Serves Deribit, Polymarket
        and Kalshi. An empty body on a GET is sent as no body."""
        def call(req: Any) -> Tuple[int, bytes]:
            method = getattr(req, "method", None)
            body = getattr(req, "body", b"")
            return self.request(method, getattr(req, "url", None), getattr(req, "headers", {}), body if body else None)
        return call

    def as_relay_poster(self) -> Callable[[str, bytes, Mapping[str, str]], Tuple[int, bytes]]:
        """onchain_relay_transports poster=: (url, body bytes, headers) -> (status, bytes). Pre-wire refusals become the relay's own
        TransportBlocked codes in its _PRE_WIRE_CODES (SEND_FAILED: never sent); a post-wire failure stays an ordinary exception or
        REPLY_TOO_LARGE, which the relay records as SEND_UNCONFIRMED (never resent)."""
        def post(url: str, body: bytes, headers: Mapping[str, str]) -> Tuple[int, bytes]:
            try:
                return self.request("POST", url, headers, body)
            except ResponseTooLarge:
                raise RelayTransportBlocked("REPLY_TOO_LARGE") from None
            except PooledHttpError as e:
                if not e.pre_wire:
                    raise
                code = e.code if e.code in _RELAY_PRE_WIRE else ("CONNECT_FAILED" if isinstance(e, ConnectFailed) else "RELAY_URL_INVALID")
                raise RelayTransportBlocked(code, e.detail) from None
        return post


_RELAY_PRE_WIRE = frozenset({"DNS_FAILED", "DNS_EMPTY", "SSRF_DNS_PRIVATE_ADDRESS", "SSRF_DNS_UNPARSEABLE", "CONNECT_FAILED"})


def _close_quietly(conn: Any) -> None:
    try:
        conn.close()
    except Exception:
        pass


def _summary(vals: List[float]) -> Dict[str, Any]:
    if not vals:
        return {"count": 0, "mean": None, "p50": None, "p95": None, "max": None}
    n = len(vals)
    return {"count": n, "mean": round(sum(vals) / n, 3), "p50": round(vals[n // 2], 3),
            "p95": round(vals[min(n - 1, int(n * 0.95))], 3), "max": round(vals[-1], 3)}


__all__ = [
    "LIVE_ORDER_CAPABLE", "STRICT_MAINNET_ONLY", "MAINNET_HOST_ALLOWLIST", "PooledMainnetHttpClient", "PooledHttpError",
    "PooledNetworkBlocked", "PooledUrlRefused", "ConnectFailed", "ConnectionDroppedUncertain", "ResponseTooLarge", "ReadFailed",
    "PinnedKeepAliveHTTPSConnection", "make_tls_context", "idle_connection_alive", "ip_is_public", "scrub",
]
