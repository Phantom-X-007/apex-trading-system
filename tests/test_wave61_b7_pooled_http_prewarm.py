"""Wave 61 B7 (docs/pending/W61_HOTPATH_LATENCY_PROPOSALS.md P2): pooled_http prewarm, keep-warm and peer-closed idle socket detection.

1. prewarm(hosts, per_host) parks verified connections (same gates, SSRF pinning, TLS verification, deadline) with no request byte, so
   the first order reuses a warm socket instead of paying TCP + TLS on the order path.
2. start_keep_warm({host: probe URL or None}) refreshes parked connections before idle_ttl_s with only the caller's GET / HEAD of a
   time / ping / status endpoint (or by re-connecting, writing nothing); never a write, never an order endpoint; stops cleanly.
3. A parked socket the peer closed is detected before reuse and never written to; TLS 1.3 session tickets that arrive after the
   handshake do not make a fresh (prewarmed) connection look dead.
Real TLS 1.3 over loopback (throwaway CA + leaf for api.hyperliquid.xyz, pinned public address redirected to 127.0.0.1) plus a
deterministic fake network with a fake clock.
"""
from __future__ import annotations

import math
import socket
import ssl
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

import pytest

from apex.live import pooled_http as P
from tests.test_wave61_b2_pooled_http_deadline_and_signer_vectors import _certs

PUBLIC_IP = "93.184.216.34"
HL_HOST = "api.hyperliquid.xyz"
ORDER_URL = f"https://{HL_HOST}/exchange"
PROBE_URL = f"https://{HL_HOST}/time"
KW_THREAD = "apex-pooled-keepwarm"


def _kw_threads() -> List[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == KW_THREAD and t.is_alive()]


# ================================================================================================ real TLS loopback venue
class LoopVenue:
    """HTTP/1.1 keep-alive TLS venue: 200 "ok" to every request. idle_close_s: the server closes a connection that stays idle that
    long (a server keep-alive timeout), before or between requests. requests holds (connection number, request line)."""

    def __init__(self, ctx: ssl.SSLContext, idle_close_s: Optional[float]) -> None:
        self.ctx, self.idle_close_s = ctx, idle_close_s
        self.stop = threading.Event()
        self.accepts = 0
        self.requests: List[Tuple[int, bytes]] = []
        self._socks: List[Any] = []
        self._threads: List[threading.Thread] = []
        self.lsock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.lsock.bind(("127.0.0.1", 0))
        self.lsock.listen(16)
        self.port = self.lsock.getsockname()[1]
        self._spawn(self._accept)

    def _spawn(self, fn: Any, *args: Any) -> None:
        t = threading.Thread(target=fn, args=args, daemon=True)
        self._threads.append(t)
        t.start()

    def _accept(self) -> None:
        while not self.stop.is_set():
            try:
                s, _ = self.lsock.accept()
            except OSError:
                return
            self.accepts += 1
            self._socks.append(s)
            self._spawn(self._serve, s, self.accepts)

    def _serve(self, raw: socket.socket, n_conn: int) -> None:
        try:
            raw.settimeout(10)
            tls = self.ctx.wrap_socket(raw, server_side=True)
            self._socks.append(tls)
            buf = b""
            while not self.stop.is_set():
                tls.settimeout(self.idle_close_s or 10)
                try:
                    while b"\r\n\r\n" not in buf:
                        chunk = tls.recv(65536)
                        if not chunk:
                            return
                        buf += chunk
                except socket.timeout:
                    tls.close()                                # keep-alive timeout: the server drops the idle connection
                    return
                head, buf = buf.split(b"\r\n\r\n", 1)
                n = 0
                for line in head.split(b"\r\n")[1:]:
                    k, _, v = line.partition(b":")
                    if k.strip().lower() == b"content-length":
                        n = int(v.strip())
                while len(buf) < n:
                    chunk = tls.recv(65536)
                    if not chunk:
                        return
                    buf += chunk
                buf = buf[n:]
                self.requests.append((n_conn, head.split(b"\r\n", 1)[0]))
                tls.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
        except (OSError, ValueError):
            return

    def lines(self) -> List[bytes]:
        return [r for _n, r in self.requests]

    def close(self) -> None:
        self.stop.set()
        try:
            self.lsock.close()
        except OSError:
            pass
        for s in list(self._socks):
            try:
                s.close()
            except OSError:
                pass
        for t in self._threads:
            t.join(5)


@pytest.fixture
def venue(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """venue(idle_close_s=None, **client_kw) -> (LoopVenue, PooledMainnetHttpClient over real PinnedKeepAliveHTTPSConnection + TLS)."""
    cert, key, ca_pem = _certs(tmp_path)
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    server_ctx.load_cert_chain(cert, key)
    client_ctx = P.make_tls_context()
    client_ctx.load_verify_locations(cadata=ca_pem.decode())
    real_create = socket.create_connection
    made: List[Tuple[LoopVenue, P.PooledMainnetHttpClient]] = []
    ports: Dict[str, int] = {}

    def create_connection(addr: Tuple[str, int], timeout: Any = None, *a: Any, **k: Any) -> socket.socket:
        assert addr == (PUBLIC_IP, 443)                        # only the checked, pinned address is ever dialled
        return real_create(("127.0.0.1", ports["port"]), timeout)

    monkeypatch.setattr(P.socket, "create_connection", create_connection)

    def factory(host: str, ip: str, ct: float, rt: float, ctx: ssl.SSLContext) -> Any:
        assert ctx.minimum_version == ssl.TLSVersion.TLSv1_3 and ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname
        return P.PinnedKeepAliveHTTPSConnection(host, ip, connect_timeout_s=ct, read_timeout_s=rt, context=client_ctx)

    def make(idle_close_s: Optional[float] = None, **kw: Any) -> Tuple[LoopVenue, P.PooledMainnetHttpClient]:
        v = LoopVenue(server_ctx, idle_close_s)
        ports["port"] = v.port
        kw.setdefault("request_deadline_s", 3.0)
        c = P.PooledMainnetHttpClient(allow_network=True, resolver=lambda h, p: [PUBLIC_IP], connection_factory=factory, **kw)
        made.append((v, c))
        return v, c

    yield make
    for v, c in made:
        c.close()
        v.close()
    assert _kw_threads() == []


# ================================================================================================ deterministic fake network
class FConn:
    def __init__(self, net: "FNet", n: int) -> None:
        self.net, self.n, self.sock, self.closed, self.peer_closed = net, n, object(), False, False
        self.deadline: Optional[float] = None

    def apex_set_deadline(self, at: Optional[float]) -> None:
        self.deadline = at

    def connect(self) -> None:
        if self.net.connect_error is not None:
            raise self.net.connect_error

    def request(self, method: str, target: str, body: Any = None, headers: Any = None) -> None:
        assert not self.peer_closed and not self.closed, "a write reached a dead connection"
        self.net.wire.append((self.n, method, target))

    def getresponse(self) -> Any:
        status, raw, will_close = self.net.respond()

        class R:
            _done = False

            def __init__(self) -> None:
                self.status, self.will_close = status, will_close

            def read(self, n: int) -> bytes:
                R._done = True
                return raw[:n]

            def isclosed(self) -> bool:
                return R._done
        return R()

    def close(self) -> None:
        self.closed = True


class FNet:
    def __init__(self) -> None:
        self.wire: List[Tuple[int, str, str]] = []
        self.conns: List[FConn] = []
        self.connect_error: Optional[BaseException] = None
        self.now = 1000.0
        self.respond: Any = lambda: (200, b"ok", False)       # keep-alive

    def factory(self, host: str, ip: str, ct: float, rt: float, ctx: ssl.SSLContext) -> FConn:
        assert ip == PUBLIC_IP and host == HL_HOST
        c = FConn(self, len(self.conns))
        self.conns.append(c)
        return c

    def client(self, **kw: Any) -> P.PooledMainnetHttpClient:
        kw.setdefault("allow_network", True)
        return P.PooledMainnetHttpClient(connection_factory=self.factory, clock=lambda: self.now, resolver=lambda h, p: [PUBLIC_IP],
                                         liveness_probe=lambda c: not (c.closed or c.peer_closed), **kw)


# ================================================================================================ 1. prewarm
def test_prewarm_first_request_reuses_warm_tls_connection(venue: Any) -> None:
    v, c = venue()
    out = c.prewarm([HL_HOST])
    assert out == {HL_HOST: {"opened": 1, "idle": 1, "error": None}}
    time.sleep(0.15)                                           # the TLS 1.3 session tickets are now waiting unread on the socket
    assert v.accepts == 1 and v.requests == []                 # verified handshake, no request byte written
    assert c.request("POST", ORDER_URL, {"Content-Type": "application/json"}, '{"action":{}}') == (200, b"ok")
    st = c.stats()
    assert v.accepts == 1 and st["pool_hits"] == 1 and st["pool_misses"] == 0 and st["connects"] == 1
    assert st["prewarm_connects"] == 1 and st["evicted_dead"] == 0 and st["uncertain_drops"] == 0
    assert v.requests == [(1, b"POST /exchange HTTP/1.1")]


def test_prewarm_per_host_counts_fresh_parked_connections(venue: Any) -> None:
    v, c = venue()
    assert c.prewarm(HL_HOST, per_host=2)[HL_HOST] == {"opened": 2, "idle": 2, "error": None}
    assert c.prewarm(HL_HOST, per_host=2)[HL_HOST] == {"opened": 0, "idle": 2, "error": None}
    assert c.prewarm(HL_HOST, per_host=3)[HL_HOST]["opened"] == 1 and v.accepts == 3 and v.requests == []


def test_warm_request_path_spawns_no_thread(venue: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    v, c = venue()
    c.prewarm(HL_HOST)

    def no_thread(*a: Any, **k: Any) -> Any:
        raise AssertionError("a thread was started on the warm request path")

    monkeypatch.setattr(P.threading, "Thread", no_thread)      # DNS cached by prewarm, connection parked: nothing to spawn
    assert c.request("GET", f"https://{HL_HOST}/info") == (200, b"ok")
    assert c.request("POST", ORDER_URL, {}, "{}") == (200, b"ok") and v.accepts == 1


def test_prewarm_refusals_open_nothing() -> None:
    net = FNet()
    with pytest.raises(P.PooledNetworkBlocked) as ei:
        net.client(allow_network=False).prewarm(HL_HOST)
    assert ei.value.code == "NETWORK_DISABLED"
    c = net.client()
    for bad, code in (("api.hyperliquid-testnet.xyz", "TESTNET_REFUSED"), ("127.0.0.1", "SSRF_IP_LITERAL_REFUSED"),
                      ("evil.example.com", "HOST_NOT_ON_MAINNET_ALLOWLIST"), (f"{HL_HOST}/exchange", "URL_HOST_INVALID"),
                      (f"user@{HL_HOST}", "URL_HOST_INVALID"), (f"{HL_HOST}:8443", "URL_HOST_INVALID"), ("localhost", None)):
        with pytest.raises(P.PooledUrlRefused) as ei:
            c.prewarm([HL_HOST, bad])                          # all hosts checked before any connect
        assert code is None or ei.value.code == code, (bad, ei.value.code)
    for kw in ({"per_host": 0}, {"per_host": 5}, {"per_host": True}, {"per_host": 1.0}):
        with pytest.raises(ValueError):
            c.prewarm(HL_HOST, **kw)
    with pytest.raises(ValueError):
        net.client(idle_ttl_s=0.0).prewarm(HL_HOST)
    with pytest.raises(ValueError):
        net.client(max_idle_per_host=0).prewarm(HL_HOST)
    with pytest.raises(ValueError):
        c.prewarm([])
    c.close()
    with pytest.raises(P.PooledNetworkBlocked):
        c.prewarm(HL_HOST)
    assert net.conns == [] and net.wire == []


def test_prewarm_connect_failure_is_reported_not_raised() -> None:
    net = FNet()
    net.connect_error = ConnectionRefusedError()
    c = net.client()
    assert c.prewarm(HL_HOST)[HL_HOST] == {"opened": 0, "idle": 0, "error": "CONNECT_FAILED"}
    assert c.stats()["prewarm_failures"] == 1 and net.wire == [] and all(x.closed for x in net.conns)


def test_idle_ttl_is_bounded() -> None:
    for bad in (-1.0, 300.5, float("nan"), float("inf"), True, "20"):
        with pytest.raises(ValueError):
            P.PooledMainnetHttpClient(idle_ttl_s=bad)
    assert P.PooledMainnetHttpClient(idle_ttl_s=P.IDLE_TTL_MAX_S).idle_ttl_s == 300.0
    assert P.DEFAULT_IDLE_TTL_S == 20.0 and not math.isnan(P.IDLE_TTL_MIN_S)


# ================================================================================================ 2. keep-warm
def test_keep_warm_refreshes_before_ttl_with_only_the_probe_get() -> None:
    net = FNet()
    c = net.client(idle_ttl_s=20.0)
    c.start_keep_warm({HL_HOST: PROBE_URL}, interval_s=10.0, per_host=1, background=False)
    assert c.keep_warm_running and _kw_threads() == []        # caller-driven: no thread at all
    assert c.keep_warm_tick()[HL_HOST] == {"probed": 0, "opened": 1, "idle": 1, "error": None}
    for _ in range(4):                                         # 24 s of ticks: the connection never reaches the 20 s TTL
        net.now += 6.0
        assert c.keep_warm_tick()[HL_HOST]["probed"] == 1
    net.now += 6.0
    assert c.request("POST", ORDER_URL, {}, "{}") == (200, b"ok")
    st = c.stats()
    assert len(net.conns) == 1 and st["pool_hits"] == 1 and st["evicted_ttl"] == 0 and st["keep_warm_probes"] == 4
    assert net.wire == [(0, "GET", "/time")] * 4 + [(0, "POST", "/exchange")]
    c.stop_keep_warm()
    assert not c.keep_warm_running


def test_without_keep_warm_the_first_order_after_ttl_pays_a_cold_connect() -> None:
    net = FNet()
    c = net.client(idle_ttl_s=20.0)
    c.prewarm(HL_HOST)
    net.now += 24.0
    assert c.request("POST", ORDER_URL, {}, "{}") == (200, b"ok")
    assert len(net.conns) == 2 and c.stats()["evicted_ttl"] == 1 and c.stats()["pool_misses"] == 1


def test_keep_warm_skips_recently_used_connections() -> None:
    net = FNet()
    c = net.client(idle_ttl_s=20.0)
    c.start_keep_warm({HL_HOST: PROBE_URL}, interval_s=10.0, per_host=1, background=False)
    c.keep_warm_tick()
    net.now += 6.0
    c.request("GET", f"https://{HL_HOST}/info")              # an order-path read just proved it alive
    net.now += 2.0
    assert c.keep_warm_tick()[HL_HOST]["probed"] == 0 and [w[2] for w in net.wire] == ["/info"]


def test_keep_warm_without_probe_reconnects_and_writes_nothing() -> None:
    net = FNet()
    c = net.client(idle_ttl_s=20.0)
    c.start_keep_warm({HL_HOST: None}, interval_s=10.0, per_host=1, background=False)
    for _ in range(4):
        c.keep_warm_tick()
        net.now += 10.0
    assert net.wire == [] and c.stats()["keep_warm_probes"] == 0 and c.stats()["keep_warm_connects"] >= 2
    assert c.request("POST", ORDER_URL, {}, "{}") == (200, b"ok")
    assert c.stats()["pool_hits"] == 1 and net.wire == [(len(net.conns) - 1, "POST", "/exchange")]


def test_keep_warm_drops_a_peer_closed_parked_connection_and_replaces_it() -> None:
    net = FNet()
    c = net.client(idle_ttl_s=20.0)
    c.start_keep_warm({HL_HOST: PROBE_URL}, interval_s=10.0, per_host=1, background=False)
    c.keep_warm_tick()
    net.conns[0].peer_closed = True                            # the venue dropped it while parked
    net.now += 6.0
    assert c.keep_warm_tick()[HL_HOST] == {"probed": 0, "opened": 1, "idle": 1, "error": None}
    assert net.conns[0].closed and c.stats()["evicted_dead"] == 1 and net.wire == []   # never written to
    assert c.request("POST", ORDER_URL, {}, "{}") == (200, b"ok") and net.wire == [(1, "POST", "/exchange")]


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "PATCH", "post", "OPTIONS", None, 1])
def test_keep_warm_never_runs_with_a_write_method(method: Any) -> None:
    net = FNet()
    c = net.client()
    with pytest.raises(P.PooledUrlRefused) as ei:
        c.start_keep_warm({HL_HOST: PROBE_URL}, probe_method=method, background=False)
    assert ei.value.code == "KEEP_WARM_METHOD_REFUSED" and not c.keep_warm_running and c.keep_warm_tick() == {}
    assert net.conns == [] and net.wire == []


@pytest.mark.parametrize("probe", [ORDER_URL, f"https://{HL_HOST}/info", f"https://{HL_HOST}/api/v3/order",
                                   f"https://{HL_HOST}/time?symbol=BTC", f"https://{HL_HOST}/time?signature=ab",
                                   f"https://{HL_HOST}/order%2Ftime", "https://api.binance.com/api/v3/time",
                                   "https://api.hyperliquid-testnet.xyz/time", f"http://{HL_HOST}/time", ("POST", PROBE_URL),
                                   b"https://api.hyperliquid.xyz/time"])
def test_keep_warm_refuses_any_probe_but_a_plain_ping(probe: Any) -> None:
    net = FNet()
    c = net.client()
    with pytest.raises(P.PooledUrlRefused):
        c.start_keep_warm({HL_HOST: probe}, background=False)
    assert not c.keep_warm_running and net.conns == [] and net.wire == []


def test_keep_warm_probe_guard_refuses_a_write_even_if_called_directly() -> None:
    net = FNet()
    c = net.client()
    c.prewarm(HL_HOST)
    e = c._take_unseen((HL_HOST, 443), [], 0.0)
    with pytest.raises(P.PooledUrlRefused):
        c._kw_probe((HL_HOST, 443), e, "POST", "/time", 1.0)
    assert net.wire == [] and net.conns[0].closed


def test_keep_warm_argument_bounds_and_gates() -> None:
    net = FNet()
    c = net.client(idle_ttl_s=20.0)
    for kw in ({"interval_s": 0.5}, {"interval_s": 10.5}, {"interval_s": float("nan")}, {"interval_s": True},
               {"per_host": 0}, {"per_host": 5}, {"background": 1}):
        with pytest.raises(ValueError):
            c.start_keep_warm({HL_HOST: PROBE_URL}, **kw)
    with pytest.raises(ValueError):
        net.client(idle_ttl_s=1.5).start_keep_warm({HL_HOST: PROBE_URL})   # no interval fits [1 s, ttl / 2]
    with pytest.raises(ValueError):
        c.start_keep_warm({})
    with pytest.raises(P.PooledNetworkBlocked):
        net.client(allow_network=False).start_keep_warm({HL_HOST: PROBE_URL})
    c.start_keep_warm({HL_HOST: PROBE_URL}, background=False)
    with pytest.raises(ValueError):
        c.start_keep_warm({HL_HOST: PROBE_URL}, background=False)     # already running
    c.close()
    assert not c.keep_warm_running and c.keep_warm_tick() == {}
    with pytest.raises(P.PooledNetworkBlocked):
        c.start_keep_warm({HL_HOST: PROBE_URL}, background=False)
    assert net.wire == []


def test_keep_warm_background_thread_refreshes_over_real_tls_then_stops(venue: Any) -> None:
    v, c = venue(idle_ttl_s=2.0)
    c.start_keep_warm({HL_HOST: PROBE_URL}, interval_s=1.0, per_host=1)
    assert len(_kw_threads()) == 1
    time.sleep(3.3)                                            # past the 2 s idle TTL: only the keep-warm GETs kept it fresh
    assert c.request("POST", ORDER_URL, {"Content-Type": "application/json"}, '{"action":{}}') == (200, b"ok")
    st = c.stats()
    assert v.accepts == 1 and st["pool_hits"] == 1 and st["pool_misses"] == 0 and st["evicted_ttl"] == 0
    lines = v.lines()
    assert lines[-1] == b"POST /exchange HTTP/1.1" and len(lines) >= 3
    assert set(lines[:-1]) == {b"GET /time HTTP/1.1"} and st["keep_warm_probes"] == len(lines) - 1
    assert c.stop_keep_warm() is True and _kw_threads() == [] and not c.keep_warm_running
    n = len(v.requests)
    time.sleep(1.2)
    assert len(v.requests) == n                                # stopped: nothing more is sent


def test_close_stops_keep_warm_thread_and_closes_parked_sockets(venue: Any) -> None:
    v, c = venue(idle_ttl_s=4.0)
    c.start_keep_warm({HL_HOST: None}, interval_s=1.0, per_host=2)
    deadline = time.monotonic() + 3.0
    while c.idle_count(HL_HOST) < 2 and time.monotonic() < deadline:
        time.sleep(0.02)
    assert c.idle_count(HL_HOST) == 2 and v.requests == []    # None: connections only, no request byte
    c.close()
    assert _kw_threads() == [] and c.idle_count() == 0 and not c.keep_warm_running
    with pytest.raises(P.PooledNetworkBlocked):
        c.request("GET", PROBE_URL)


# ================================================================================================ 3. peer-closed idle sockets
def test_peer_closed_idle_socket_is_detected_and_not_used_for_a_write(venue: Any) -> None:
    v, c = venue(idle_close_s=0.2)
    assert c.request("GET", f"https://{HL_HOST}/info") == (200, b"ok") and c.idle_count(HL_HOST) == 1
    time.sleep(0.6)                                            # the venue's keep-alive timeout closes the parked socket
    assert c.request("POST", ORDER_URL, {}, '{"cloid":"0x01"}') == (200, b"ok")
    st = c.stats()
    assert v.accepts == 2 and st["evicted_dead"] == 1 and st["uncertain_drops"] == 0 and st["get_retries"] == 0
    assert v.requests == [(1, b"GET /info HTTP/1.1"), (2, b"POST /exchange HTTP/1.1")]   # the write went out once, fresh socket


def test_peer_closed_prewarmed_socket_is_replaced_before_the_write(venue: Any) -> None:
    v, c = venue(idle_close_s=0.2)
    c.prewarm(HL_HOST)
    time.sleep(0.6)
    assert c.request("POST", ORDER_URL, {}, "{}") == (200, b"ok")
    assert v.accepts == 2 and c.stats()["evicted_dead"] == 1 and v.requests == [(2, b"POST /exchange HTTP/1.1")]


def test_liveness_check_plain_socket() -> None:
    a, b = socket.socketpair()
    try:
        class C:
            sock = a
        assert P.idle_connection_alive(C()) is True
        b.sendall(b"x")
        time.sleep(0.05)
        assert P.idle_connection_alive(C()) is False           # unsolicited bytes
    finally:
        a.close()
        b.close()
    a, b = socket.socketpair()
    try:
        class D:
            sock = a
        b.close()
        time.sleep(0.05)
        assert P.idle_connection_alive(D()) is False           # EOF
    finally:
        a.close()

    class E:
        sock = None
    assert P.idle_connection_alive(E()) is False


# ================================================================================================ review fixes (PR #527)
@pytest.mark.parametrize("status", [429, 418, 503])
def test_keep_warm_backs_off_after_a_rate_limit_or_server_error(status: int) -> None:
    """A probe answered 429 / 418 / 5xx is never followed by more probes until the backoff ends (an IP that keeps going after
    429s gets banned, and the ban would block HALT / FLATTEN from the same IP); meanwhile the host runs write-free."""
    net = FNet()
    c = net.client(idle_ttl_s=20.0)
    c.start_keep_warm({HL_HOST: PROBE_URL}, interval_s=5.0, per_host=1, background=False)
    c.keep_warm_tick()                                         # opens one warm connection
    net.now += 3.0
    net.respond = lambda: (status, b"slow down", False)
    assert c.keep_warm_tick()[HL_HOST]["probed"] == 0          # refused: not counted as a good probe
    probes_after_refusal = len(net.wire)
    assert probes_after_refusal == 1 and c.stats()["keep_warm_backoffs"] == 1
    assert all(x.closed for x in net.conns[:1])                # the refused connection is closed, not parked
    net.respond = lambda: (200, b"ok", False)
    for _ in range(10):                                        # 30 s of ticks inside the 60 s backoff: zero further probes
        net.now += 3.0
        c.keep_warm_tick()
    assert len(net.wire) == probes_after_refusal and c.stats()["keep_warm_backoff_ticks"] >= 10
    assert c.idle_count(HL_HOST) >= 1                          # still kept warm, by reconnecting only
    net.now += P.KEEP_WARM_BACKOFF_S                           # backoff over: probing resumes and resets the streak
    c.keep_warm_tick()
    net.now += 3.0
    assert c.keep_warm_tick()[HL_HOST]["probed"] == 1 and len(net.wire) == probes_after_refusal + 1


def test_keep_warm_backoff_doubles_per_consecutive_refusal_and_caps() -> None:
    net = FNet()
    c = net.client(idle_ttl_s=300.0)
    c.start_keep_warm({HL_HOST: PROBE_URL}, interval_s=5.0, per_host=1, background=False)
    c.keep_warm_tick()
    net.respond = lambda: (429, b"", False)
    waits = []
    for _ in range(6):
        net.now += 3.0
        before = len(net.wire)
        while len(net.wire) == before:                         # advance until the next probe is allowed
            c.keep_warm_tick()
            net.now += 1.0
        waits.append(c._kw_backoff[HL_HOST][0] - net.now)
    assert waits[0] < waits[1] < waits[2] and max(waits) <= P.KEEP_WARM_BACKOFF_MAX_S


def test_stop_keep_warm_interrupts_the_top_up() -> None:
    net = FNet()
    c = net.client(idle_ttl_s=20.0)
    stop = threading.Event()
    stop.set()
    assert c._top_up(HL_HOST, 3, 20.0, 5.0, "keep_warm", stop) == {"opened": 0, "idle": 0, "error": "STOPPED"}
    assert net.conns == []
