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

Request lifecycle and the no-blind-resend rule (GROUND_TRUTH 0: lookup first, never resend blind)
  ACQUIRE  newest idle connection for (host, 443) younger than idle_ttl_s whose socket is still quiet (a readable idle socket means
           the server closed it or sent junk: it is discarded BEFORE anything is written), else a new pinned connection. Connect /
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

Failure modes
  DNS failure / empty / private answer -> pre-wire refusal (pre_wire True), safe for any method. Stale keep-alive socket -> detected
  idle and replaced before writing. Server drop after the write -> GET retried on a fresh connection, a write raises
  ConnectionDroppedUncertain. Oversized reply -> ResponseTooLarge (post-wire, outcome unknown for writes). Thread safety: the pool is
  guarded by one lock; a connection is used by one thread at a time.
"""
from __future__ import annotations

import http.client
import ipaddress
import re
import select
import socket
import ssl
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
DEFAULT_MAX_IDLE_PER_HOST = 4
DEFAULT_MAX_IDLE_TOTAL = 32
DEFAULT_MAX_RESPONSE_BYTES = 16 * 1024 * 1024
DEFAULT_GET_RETRIES = 1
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


class PinnedKeepAliveHTTPSConnection(http.client.HTTPSConnection):
    """TLS to `host` (certificate + host name verified, SNI = host) over a TCP socket to a pre-checked public address, TCP_NODELAY=1,
    connect timeout for the handshake and read timeout afterwards. HTTP/1.1 keep-alive is http.client's default."""

    def __init__(self, host: str, pinned_ip: str, *, connect_timeout_s: float, read_timeout_s: float, context: ssl.SSLContext) -> None:
        super().__init__(host, HTTPS_PORT, timeout=connect_timeout_s, context=context)
        self.apex_pinned_ip = pinned_ip
        self._apex_ctx = context
        self._apex_read_timeout = read_timeout_s

    def connect(self) -> None:
        sock = socket.create_connection((self.apex_pinned_ip, HTTPS_PORT), self.timeout)
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            tls = self._apex_ctx.wrap_socket(sock, server_hostname=self.host)
        except BaseException:                      # a failed handshake must not leak the TCP socket
            sock.close()
            raise
        tls.settimeout(self._apex_read_timeout)
        self.sock = tls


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
    """An idle keep-alive connection is usable only while its socket is quiet: readable means EOF (server closed) or unsolicited bytes."""
    sock = getattr(conn, "sock", None)
    if sock is None:
        return False
    try:
        pending = getattr(sock, "pending", None)
        if callable(pending) and pending():
            return False
        readable, _, _ = select.select([sock], [], [], 0)
    except (OSError, ValueError):
        return False
    return not readable


@dataclass
class _Idle:
    conn: Any
    ip: str
    last_used: float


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
                 secrets: Iterable[str] = ()) -> None:
        if allow_network is not True and allow_network is not False:
            raise ValueError("allow_network must be True or False")
        for name, v, lo, hi in (("max_idle_per_host", max_idle_per_host, 0, 64), ("max_idle_total", max_idle_total, 0, 1024),
                                ("max_response_bytes", max_response_bytes, 1024, 64 * 1024 * 1024), ("get_retries", get_retries, 0, 3)):
            if type(v) is not int or not lo <= v <= hi:
                raise ValueError(f"{name} must be an int in [{lo}, {hi}]")
        for name, f, lo, hi in (("idle_ttl_s", idle_ttl_s, 0.0, 300.0), ("connect_timeout_s", connect_timeout_s, 0.1, 60.0),
                                ("read_timeout_s", read_timeout_s, 0.1, 120.0)):
            if isinstance(f, bool) or not isinstance(f, (int, float)) or not lo <= float(f) <= hi:
                raise ValueError(f"{name} must be a number in [{lo}, {hi}]")
        self.allow_network: bool = allow_network
        self.extra_hosts = owner_hosts(list(extra_hosts))
        self.max_idle_per_host, self.max_idle_total = max_idle_per_host, max_idle_total
        self.idle_ttl_s, self.connect_timeout_s, self.read_timeout_s = float(idle_ttl_s), float(connect_timeout_s), float(read_timeout_s)
        self.max_response_bytes, self.get_retries = max_response_bytes, get_retries
        self._ctx = make_tls_context(min_tls)
        self.min_tls = min_tls
        self._resolve = resolver or default_resolver
        self._factory = connection_factory or _default_factory
        self._clock = clock or time.monotonic
        self._alive = liveness_probe or idle_connection_alive
        self._secrets = tuple(s for s in secrets if isinstance(s, str) and len(s) >= 4)
        self._lock = threading.Lock()
        self._idle: Dict[Tuple[str, int], Deque[_Idle]] = {}
        self._closed = False
        self._n: Dict[str, int] = {k: 0 for k in ("requests", "pool_hits", "pool_misses", "connects", "connect_failures",
                                                  "evicted_ttl", "evicted_dead", "evicted_overflow", "closed_by_server",
                                                  "get_retries", "uncertain_drops", "errors")}
        self._lat: Dict[str, Deque[float]] = {"hit": deque(maxlen=LATENCY_WINDOW), "miss": deque(maxlen=LATENCY_WINDOW)}

    # ------------------------------------------------------------------ lifecycle
    def __enter__(self) -> "PooledMainnetHttpClient":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def close(self) -> None:
        with self._lock:
            self._closed = True
            pools, self._idle = self._idle, {}
        for q in pools.values():
            for e in q:
                _close_quietly(e.conn)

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
        overflow: List[Any] = []
        with self._lock:
            if self._closed or self.max_idle_per_host == 0 or self.max_idle_total == 0:
                overflow.append(conn)
            else:
                q = self._idle.setdefault(key, deque())
                q.append(_Idle(conn, ip, self._clock()))
                while len(q) > self.max_idle_per_host:
                    overflow.append(q.popleft().conn)
                    self._n["evicted_overflow"] += 1
                while sum(len(x) for x in self._idle.values()) > self.max_idle_total:
                    oldest_key = min((k for k, x in self._idle.items() if x), key=lambda k: self._idle[k][0].last_used)
                    overflow.append(self._idle[oldest_key].popleft().conn)
                    self._n["evicted_overflow"] += 1
        for c in overflow:
            _close_quietly(c)

    def _resolve_checked(self, host: str) -> List[str]:
        try:
            addrs = list(self._resolve(host, HTTPS_PORT))
        except OSError as e:
            raise PooledUrlRefused("DNS_FAILED", type(e).__name__) from None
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
        return [a for a in addrs if ":" not in a] + [a for a in addrs if ":" in a]

    def _new_connection(self, host: str) -> Tuple[Any, str]:
        last = "none"
        for ip in self._resolve_checked(host):
            conn = self._factory(host, ip, self.connect_timeout_s, self.read_timeout_s, self._ctx)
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
                else:
                    conn, ip = self._new_connection(host)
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
                if idempotent and broken and attempts <= self.get_retries:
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

    def _exchange(self, conn: Any, method: str, target: str, headers: Dict[str, str], data: Optional[bytes]) -> Tuple[int, bytes, bool]:
        send_headers = dict(headers)
        send_headers.setdefault("Accept-Encoding", "identity")
        conn.request(method, target, body=data, headers=send_headers)
        resp = conn.getresponse()
        raw = resp.read(self.max_response_bytes + 1)
        if len(raw) > self.max_response_bytes:
            raise ResponseTooLarge("REPLY_TOO_LARGE", pre_wire=False)
        keep = not bool(getattr(resp, "will_close", True)) and bool(resp.isclosed())
        return int(resp.status), bytes(raw), keep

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
