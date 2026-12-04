"""Wave 61 B2 (Wave 60 review follow-ups to PR #505).

1. apex/live/pooled_http.py: a whole-request deadline (DNS + connect + TLS + send + full body read) and bounded, cached DNS. A venue
   that stalls the handshake, trickles its reply one byte at a time or stops draining a write, or a resolver that hangs, can no longer
   hold a caller (and any transport lock with a HALT queued behind it) past request_deadline_s. Real TLS over loopback: a throwaway CA
   and a leaf for api.hyperliquid.xyz; the pinned public address is redirected to 127.0.0.1 inside socket.create_connection.
2. apex/live/live_signers.py external vectors: Polymarket CTF + NegRisk order signatures against py_order_utils (and hardcoded vectors
   computed with it), a fixed Coinbase CDP Ed25519 JWT (EdDSA is deterministic), a fixed EIP-1559 raw tx cross-checked with eth_account.
"""
from __future__ import annotations

import base64
import datetime
import http.client
import json
import socket
import ssl
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from eth_account import Account

from apex.live import live_signers as L
from apex.live import pooled_http as P

PUBLIC_IP = "93.184.216.34"
HL_HOST = "api.hyperliquid.xyz"
HL_INFO = f"https://{HL_HOST}/info"
KEY_A = "0x" + "11" * 32                       # throwaway test key, never funded
ADDR_A = Account.from_key(KEY_A).address


# ================================================================================================ real TLS loopback venue
def _certs(tmp_path: Any) -> Tuple[str, str, bytes]:
    """(leaf cert path, leaf key path, CA PEM): a throwaway CA and a server leaf for api.hyperliquid.xyz (strict-X.509 clean)."""
    now = datetime.datetime.now(datetime.timezone.utc)
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "apex wave61 test ca")])
    ku = dict(content_commitment=False, key_encipherment=False, data_encipherment=False, key_agreement=False, encipher_only=False,
              decipher_only=False)
    ca = (x509.CertificateBuilder().subject_name(ca_name).issuer_name(ca_name).public_key(ca_key.public_key())
          .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(hours=1))
          .not_valid_after(now + datetime.timedelta(days=1))
          .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
          .add_extension(x509.KeyUsage(digital_signature=True, key_cert_sign=True, crl_sign=True, **ku), critical=True)
          .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False)
          .sign(ca_key, hashes.SHA256()))
    leaf_key = ec.generate_private_key(ec.SECP256R1())
    leaf = (x509.CertificateBuilder().subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, HL_HOST)])).issuer_name(ca_name)
            .public_key(leaf_key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(hours=1)).not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(HL_HOST)]), critical=False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.KeyUsage(digital_signature=True, key_cert_sign=False, crl_sign=False, **ku), critical=True)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(leaf_key.public_key()), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
            .sign(ca_key, hashes.SHA256()))
    cert_path, key_path = tmp_path / "leaf.pem", tmp_path / "leaf.key"
    cert_path.write_bytes(leaf.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(leaf_key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                serialization.NoEncryption()))
    return str(cert_path), str(key_path), ca.public_bytes(serialization.Encoding.PEM)


class Venue:
    """A loopback TLS venue with one behaviour:
    ok            HTTP/1.1 keep-alive, 200 "ok" to every request
    close         200 "ok" with Connection: close
    stall_tls     accepts TCP and never answers the ClientHello
    trickle_head  status line + one huge header, one byte every 50 ms (never finishes the head)
    trickle_body  full head, then a 100 000-byte body one byte every 50 ms
    no_read       completes TLS, then never reads (the client's send window closes)"""

    def __init__(self, ctx: ssl.SSLContext, mode: str) -> None:
        self.ctx, self.mode = ctx, mode
        self.stop = threading.Event()
        self.accepts = 0
        self.requests: List[bytes] = []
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
            self._spawn(self._serve, s)

    def _trickle(self, tls: Any, data: bytes) -> None:
        for i in range(len(data)):
            if self.stop.wait(0.05):
                return
            tls.sendall(data[i:i + 1])

    def _serve(self, raw: socket.socket) -> None:
        try:
            if self.mode == "stall_tls":
                self.stop.wait(30)
                return
            raw.settimeout(10)
            tls = self.ctx.wrap_socket(raw, server_side=True)
            self._socks.append(tls)
            if self.mode == "no_read":
                self.stop.wait(30)
                return
            buf = b""
            while not self.stop.is_set():
                while b"\r\n\r\n" not in buf:
                    chunk = tls.recv(65536)
                    if not chunk:
                        return
                    buf += chunk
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
                self.requests.append(head.split(b"\r\n", 1)[0])
                if self.mode == "ok":
                    tls.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
                elif self.mode == "close":
                    tls.sendall(b"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: 2\r\n\r\nok")
                    tls.close()
                    return
                elif self.mode == "trickle_head":
                    self._trickle(tls, b"HTTP/1.1 200 OK\r\nX-Pad: " + b"a" * 60000)
                    return
                elif self.mode == "trickle_body":
                    tls.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 100000\r\n\r\n")
                    self._trickle(tls, b"x" * 100000)
                    return
        except (OSError, ValueError):
            return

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
    """venue(mode, **client_kw) -> (Venue, PooledMainnetHttpClient over real PinnedKeepAliveHTTPSConnection + TLS to it)."""
    cert, key, ca_pem = _certs(tmp_path)
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.load_cert_chain(cert, key)
    client_ctx = P.make_tls_context()                          # the pool's own TLS 1.3 + verified context, trusting the test CA
    client_ctx.load_verify_locations(cadata=ca_pem.decode())
    real_create = socket.create_connection
    made: List[Tuple[Venue, P.PooledMainnetHttpClient]] = []
    ports: Dict[str, int] = {}

    def create_connection(addr: Tuple[str, int], timeout: Any = None, *a: Any, **k: Any) -> socket.socket:
        assert addr == (PUBLIC_IP, 443)                        # the pool only ever dials the checked, pinned address
        return real_create(("127.0.0.1", ports["port"]), timeout)

    monkeypatch.setattr(P.socket, "create_connection", create_connection)

    def factory(host: str, ip: str, ct: float, rt: float, ctx: ssl.SSLContext) -> Any:
        assert ctx.minimum_version == ssl.TLSVersion.TLSv1_3 and ctx.verify_mode == ssl.CERT_REQUIRED
        return P.PinnedKeepAliveHTTPSConnection(host, ip, connect_timeout_s=ct, read_timeout_s=rt, context=client_ctx)

    def make(mode: str, **kw: Any) -> Tuple[Venue, P.PooledMainnetHttpClient]:
        v = Venue(server_ctx, mode)
        ports["port"] = v.port
        kw.setdefault("request_deadline_s", 1.0)
        kw.setdefault("connect_timeout_s", 5.0)
        kw.setdefault("read_timeout_s", 5.0)
        c = P.PooledMainnetHttpClient(allow_network=True, resolver=lambda h, p: [PUBLIC_IP], connection_factory=factory, **kw)
        made.append((v, c))
        return v, c

    yield make
    for v, c in made:
        c.close()
        v.close()


def _timed(fn: Any) -> Tuple[Optional[BaseException], float]:
    t0 = time.monotonic()
    try:
        fn()
    except BaseException as e:                                 # returned for the assertions
        return e, time.monotonic() - t0
    return None, time.monotonic() - t0


# ================================================================================================ deadline over real TLS
def test_real_tls_keepalive_and_close_still_work(venue: Any) -> None:
    """The deadline-aware response class keeps keep-alive reuse and http.client's Connection: close hand-over intact."""
    v, c = venue("ok")
    assert c.request("GET", HL_INFO) == (200, b"ok")
    assert c.request("POST", HL_INFO, {"Content-Type": "application/json"}, '{"type":"meta"}') == (200, b"ok")
    st = c.stats()
    assert v.accepts == 1 and st["pool_hits"] == 1 and st["pool_misses"] == 1 and c.idle_count() == 1
    assert v.requests == [b"GET /info HTTP/1.1", b"POST /info HTTP/1.1"]
    v2, c2 = venue("close")
    assert c2.request("GET", HL_INFO) == (200, b"ok") and c2.request("GET", HL_INFO) == (200, b"ok")
    assert v2.accepts == 2 and c2.idle_count() == 0 and c2.stats()["closed_by_server"] == 2


def test_stalled_tls_handshake_bounded_by_deadline_pre_wire(venue: Any) -> None:
    v, c = venue("stall_tls", connect_timeout_s=5.0)           # old code: the handshake waited the full 5 s connect timeout
    err, dt = _timed(lambda: c.request("POST", "https://api.hyperliquid.xyz/exchange", {}, '{"action":{}}'))
    assert isinstance(err, P.ConnectFailed) and err.pre_wire is True and err.code == "CONNECT_FAILED"
    assert dt < 2.5 and v.requests == []


@pytest.mark.parametrize("mode", ["trickle_head", "trickle_body"])
def test_trickled_get_bounded_by_deadline_and_not_retried(venue: Any, mode: str) -> None:
    v, c = venue(mode, get_retries=3)                          # one byte per 50 ms never trips the 5 s read timeout
    err, dt = _timed(lambda: c.request("GET", HL_INFO))
    assert isinstance(err, P.ReadFailed) and err.pre_wire is False and dt < 2.5
    assert len(v.requests) == 1 and c.stats()["get_retries"] == 0 and c.stats()["deadline_exceeded"] >= 1
    assert c.idle_count() == 0


@pytest.mark.parametrize("mode", ["trickle_head", "trickle_body"])
def test_trickled_write_bounded_by_deadline_is_outcome_unknown(venue: Any, mode: str) -> None:
    v, c = venue(mode, request_deadline_s=0.8)
    secret = "sk-live-SUPERSECRETVALUE1234567890"
    err, dt = _timed(lambda: c.request("POST", "https://api.hyperliquid.xyz/exchange", {"X-Api-Key": secret}, '{"cloid":"0xab"}'))
    assert isinstance(err, P.ConnectionDroppedUncertain) and err.pre_wire is False and err.code == "CONNECTION_DROPPED_UNCERTAIN"
    assert dt < 2.5 and len(v.requests) == 1                   # written once, never resent: lookup first
    assert secret not in str(err) and "cloid" not in str(err) and c.stats()["uncertain_drops"] == 1


def test_undrained_write_bounded_by_deadline(venue: Any) -> None:
    """A venue that stops reading: SSLSocket.sendall would wait read_timeout per chunk; the pool re-arms min(read, left) per send."""
    v, c = venue("no_read", request_deadline_s=1.0)
    body = b"x" * (8 * 1024 * 1024)
    err, dt = _timed(lambda: c.request("POST", "https://api.hyperliquid.xyz/exchange", {}, body))
    assert isinstance(err, P.ConnectionDroppedUncertain) and err.pre_wire is False and dt < 2.5


# ================================================================================================ bounded + cached DNS
class _Conn:
    def __init__(self, net: "_Net", ip: str) -> None:
        self.net, self.ip, self.sock, self.closed = net, ip, object(), False
        self.deadline: Optional[float] = None

    def apex_set_deadline(self, at: Optional[float]) -> None:
        self.deadline = at

    def connect(self) -> None:
        if self.net.connect_error is not None:
            raise self.net.connect_error

    def request(self, method: str, target: str, body: Any = None, headers: Any = None) -> None:
        self.net.wire.append((self.ip, method))

    def getresponse(self) -> Any:
        r = self.net.respond()

        class R:
            status, will_close = r[0], r[2]
            _done = False

            def read(self, n: int) -> bytes:
                R._done = True
                return r[1][:n]

            def isclosed(self) -> bool:
                return R._done
        return R()

    def close(self) -> None:
        self.closed = True


class _Net:
    def __init__(self) -> None:
        self.wire: List[Tuple[str, str]] = []
        self.conns: List[_Conn] = []
        self.connect_error: Optional[BaseException] = None
        self.now = 1000.0
        self.respond: Any = lambda: (200, b"ok", True)        # Connection: close -> every request needs a new connection

    def factory(self, host: str, ip: str, ct: float, rt: float, ctx: ssl.SSLContext) -> _Conn:
        c = _Conn(self, ip)
        self.conns.append(c)
        return c

    def client(self, **kw: Any) -> P.PooledMainnetHttpClient:
        return P.PooledMainnetHttpClient(allow_network=True, connection_factory=self.factory, clock=lambda: self.now,
                                         liveness_probe=lambda c: not c.closed, **kw)


def _gai(addr: str = PUBLIC_IP) -> List[Tuple[Any, ...]]:
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (addr, 443))]


def test_stalled_getaddrinfo_is_bounded_pre_wire_and_shared(monkeypatch: pytest.MonkeyPatch) -> None:
    release = threading.Event()
    calls: List[str] = []

    def stuck(host: str, port: int, *a: Any, **k: Any) -> Any:
        calls.append(host)
        release.wait(30)
        return _gai()

    monkeypatch.setattr(P.socket, "getaddrinfo", stuck)
    net = _Net()
    c = net.client(dns_timeout_s=0.3)                          # default resolver -> socket.getaddrinfo
    try:
        err, dt = _timed(lambda: c.request("POST", "https://api.hyperliquid.xyz/exchange", {}, "{}"))
        assert isinstance(err, P.PooledUrlRefused) and err.code == "DNS_FAILED" and "DNS_TIMEOUT" in str(err)
        assert err.pre_wire is True and dt < 1.5 and net.conns == [] and net.wire == []
        err2, dt2 = _timed(lambda: c.request("GET", HL_INFO))   # joins the still-stuck lookup: no second resolver thread
        assert isinstance(err2, P.PooledUrlRefused) and dt2 < 1.5 and calls == [HL_HOST]
        c2 = net.client(dns_timeout_s=5.0, request_deadline_s=0.5)   # the request deadline also caps the DNS wait
        err3, dt3 = _timed(lambda: c2.request("GET", HL_INFO))
        assert isinstance(err3, P.PooledUrlRefused) and err3.code == "DNS_FAILED" and dt3 < 1.5
        st = c.stats()
        assert st["dns_timeouts"] == 2 and st["dns_lookups"] == 1 and c2.stats()["deadline_exceeded"] == 1
    finally:
        release.set()
    deadline = time.monotonic() + 5
    while c._dns_inflight and time.monotonic() < deadline:     # the abandoned worker finishes and frees its slot
        time.sleep(0.01)
    assert c._dns_inflight == 0 and c._dns_pending == {}
    assert c.request("GET", HL_INFO) == (200, b"ok")           # the lookup that eventually landed was never cached by a timeout


def test_dns_inflight_cap_refuses_pre_wire(monkeypatch: pytest.MonkeyPatch) -> None:
    release = threading.Event()
    monkeypatch.setattr(P.socket, "getaddrinfo", lambda *a, **k: (release.wait(30), _gai())[1])
    monkeypatch.setattr(P, "DNS_MAX_INFLIGHT", 1)
    net = _Net()
    c = net.client(dns_timeout_s=0.2)
    try:
        with pytest.raises(P.PooledUrlRefused, match="DNS_TIMEOUT"):
            c.request("GET", HL_INFO)
        with pytest.raises(P.PooledUrlRefused, match="DNS_BUSY") as ei:   # a second host while the first lookup is stuck
            c.request("GET", "https://api.bybit.com/v5/market/time")
        assert ei.value.pre_wire is True and net.wire == []
    finally:
        release.set()


def test_dns_cache_hot_path_spawns_no_thread_and_honours_ttl(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: List[str] = []
    monkeypatch.setattr(P.socket, "getaddrinfo", lambda host, *a, **k: (calls.append(host), _gai())[1])
    threads: List[str] = []
    real_thread = threading.Thread

    class Counting(real_thread):  # type: ignore[misc, valid-type]
        def __init__(self, *a: Any, **k: Any) -> None:
            threads.append(str(k.get("name")))
            super().__init__(*a, **k)

    monkeypatch.setattr(P.threading, "Thread", Counting)
    net = _Net()
    c = net.client(dns_cache_ttl_s=30)
    for _ in range(3):
        assert c.request("GET", HL_INFO) == (200, b"ok")
    assert len(net.conns) == 3 and calls == [HL_HOST] and threads == ["apex-pooled-dns"]
    assert c.stats()["dns_cache_hits"] == 2 and c.stats()["dns_lookups"] == 1
    assert all(x.deadline is not None for x in net.conns)     # every connection was armed with its request's deadline
    net.now += 31                                              # TTL expired -> one fresh lookup
    c.request("GET", HL_INFO)
    assert calls == [HL_HOST, HL_HOST]
    net.respond = lambda: (200, b"ok", False)                  # keep-alive: a pooled hit needs no DNS at all
    c.request("GET", HL_INFO)
    c.request("GET", HL_INFO)
    assert calls == [HL_HOST, HL_HOST] and len(threads) == 2
    off = _Net().client(dns_cache_ttl_s=0)
    off.request("GET", HL_INFO)
    off.request("GET", HL_INFO)
    assert len(calls) == 4                                     # 0 disables the cache


def test_dns_cache_never_holds_a_refused_answer_and_drops_unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    answers = [["10.0.0.5"], ["10.0.0.5"], [PUBLIC_IP], [PUBLIC_IP]]
    calls: List[int] = []

    def resolver(host: str, port: int) -> List[str]:
        calls.append(1)
        return answers[len(calls) - 1]

    net = _Net()
    c = net.client(resolver=resolver)
    for _ in range(2):                                         # a private answer is refused and never cached
        with pytest.raises(P.PooledUrlRefused, match="SSRF_DNS_PRIVATE_ADDRESS"):
            c.request("GET", HL_INFO)
    assert len(calls) == 2 and net.conns == []
    net.connect_error = ConnectionRefusedError("down")
    with pytest.raises(P.ConnectFailed) as ei:                 # every cached address failed to connect: entry dropped
        c.request("POST", HL_INFO, {}, "{}")
    assert ei.value.pre_wire is True and net.wire == []
    net.connect_error = None
    assert c.request("GET", HL_INFO) == (200, b"ok") and len(calls) == 4


def test_get_retries_stop_at_the_deadline() -> None:
    net = _Net()
    n = {"k": 0}

    def respond() -> Any:
        n["k"] += 1
        time.sleep(0.3)
        raise http.client.RemoteDisconnected("closed")

    net.respond = respond
    c = net.client(resolver=lambda h, p: [PUBLIC_IP], get_retries=3, request_deadline_s=0.5)
    err, dt = _timed(lambda: c.request("GET", HL_INFO))
    assert isinstance(err, P.ReadFailed) and n["k"] == 2 and dt < 1.5   # old code: 4 attempts (1.2 s+)


@pytest.mark.parametrize("kw", [{"request_deadline_s": 0.1}, {"request_deadline_s": 301}, {"request_deadline_s": float("nan")},
                                {"request_deadline_s": True}, {"dns_timeout_s": 0.0}, {"dns_timeout_s": 31},
                                {"dns_cache_ttl_s": -1}, {"dns_cache_ttl_s": 301}, {"dns_cache_ttl_s": float("inf")}])
def test_deadline_and_dns_bounds(kw: Dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        P.PooledMainnetHttpClient(**kw)
    c = P.PooledMainnetHttpClient()
    assert (c.request_deadline_s, c.dns_timeout_s, c.dns_cache_ttl_s) == (20.0, 3.0, 30.0)


def test_request_deadline_clamp() -> None:
    d = P.RequestDeadline()
    assert d.clamp(7.0) == 7.0                                 # unarmed: per-step timeout only (direct use of the connection class)
    d.at = time.monotonic() + 0.5
    assert 0 < d.clamp(7.0) <= 0.5 and d.clamp(0.1) == 0.1
    d.at = time.monotonic() - 0.01
    with pytest.raises(socket.timeout, match="REQUEST_DEADLINE_EXCEEDED"):
        d.clamp(7.0)


# ================================================================================================ external signer vectors
POLY_TOKEN = "71321045679252212594626385532706912750332728571942532289631379312455583992563"
# computed with py_order_utils 0.3.2 (OrderBuilder + Signer, chain 137, salt 123456789) for KEY_A and the order below
POLY_VECTORS = {
    False: ("0x77c0fdd8baa0bad69586bd7aac7f87d25f6b10d1450081395f91cb67055fb8bf",
            "0xefdb7e373294e580f5e0f31ed7452b1c6ad1ac099788ad4ec8a1d27737054ccd6905eee1babf770b26f01f59f98e8daf52d2791190a64fa81177cf08b73d7a401c"),
    True: ("0x0e0e8cb7924798c2e1fb43d9852a7b6603c6e111a5dee498dd42b21288c4a4cb",
           "0xde70b96d303b7ad9ced9dc46dc11555bbde13e7096c89d98b611dd67cb5e47ad79d1f28dd6c02c720b75d61a502d7118383ba8c416d63df989459de2144826f51c"),
}


def _poly_order(**kw: Any) -> Dict[str, Any]:
    o = {"salt": 123456789, "maker": ADDR_A, "signer": ADDR_A, "taker": L.ZERO_ADDRESS, "tokenId": POLY_TOKEN, "makerAmount": "5000000",
         "takerAmount": "10000000", "expiration": "0", "nonce": "0", "feeRateBps": "0", "side": "BUY", "signatureType": 0}
    o.update(kw)
    return o


@pytest.mark.parametrize("neg_risk", [False, True])
def test_polymarket_fixed_vectors(neg_risk: bool) -> None:
    order_hash, sig = POLY_VECTORS[neg_risk]
    out = L.PolymarketEip712Signer(KEY_A)(_poly_order(), neg_risk)
    assert (out["signature"], out["order_hash"]) == (sig, order_hash)
    assert L.recover_polymarket_signer(_poly_order(), neg_risk, sig) == ADDR_A


@pytest.mark.parametrize("neg_risk", [False, True])
@pytest.mark.parametrize("variant", [
    {},
    {"side": "SELL", "makerAmount": "10000000", "takerAmount": "4900000", "feeRateBps": "100", "nonce": "7",
     "expiration": "1767225600", "salt": 987654321},
    {"signatureType": 2, "maker": "0x87870Bca3F3fD6335C3F4ce8392D69350B4fA4E2", "salt": 42},
    {"signatureType": 1, "maker": "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48", "taker": "0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2"},
])
def test_polymarket_matches_py_order_utils(neg_risk: bool, variant: Dict[str, Any]) -> None:
    builders = pytest.importorskip("py_order_utils.builders")
    from py_order_utils.model import BUY, SELL, OrderData
    from py_order_utils.signer import Signer
    o = _poly_order(**variant)
    exchange = L.POLY_NEG_RISK_CTF_EXCHANGE if neg_risk else L.POLY_CTF_EXCHANGE
    b = builders.OrderBuilder(exchange, 137, Signer(KEY_A), salt_generator=lambda: o["salt"])
    ref_order = b.build_order(OrderData(maker=o["maker"], taker=o["taker"], tokenId=o["tokenId"], makerAmount=o["makerAmount"],
                                        takerAmount=o["takerAmount"], side=BUY if o["side"] == "BUY" else SELL,
                                        feeRateBps=o["feeRateBps"], nonce=o["nonce"], signer=ADDR_A, expiration=o["expiration"],
                                        signatureType=o["signatureType"]))
    ref_sig = b.build_order_signature(ref_order)
    out = L.PolymarketEip712Signer(KEY_A)(o, neg_risk)
    assert out["signature"].lower() == ref_sig.lower()
    assert out["order_hash"].lower() == b._create_struct_hash(ref_order).lower()   # the CLOB order id is this EIP-712 digest


# Coinbase CDP Ed25519: seed = bytes(range(32)), portal-style base64(seed || public key); EdDSA (RFC 8032) is deterministic.
CDP_ED_SECRET = "AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8DoQe/884Qvh1w3RjnS8CZZ+TWMJulDV8d3IZkElUxuA=="
CDP_ED_NAME = "organizations/org-1/apiKeys/key-ed01"
CDP_ED_JWT = ("eyJhbGciOiJFZERTQSIsImtpZCI6Im9yZ2FuaXphdGlvbnMvb3JnLTEvYXBpS2V5cy9rZXktZWQwMSIsIm5vbmNlIjoiMDEyMzQ1Njc4OWFiY2RlZjAxMjM0"
              "NTY3ODlhYmNkZWYiLCJ0eXAiOiJKV1QifQ.eyJzdWIiOiJvcmdhbml6YXRpb25zL29yZy0xL2FwaUtleXMva2V5LWVkMDEiLCJpc3MiOiJjZHAiLCJuYmYiOjE3"
              "MzMwMDAwMDAsImV4cCI6MTczMzAwMDEyMCwidXJpIjoiUE9TVCBhcGkuY29pbmJhc2UuY29tL2FwaS92My9icm9rZXJhZ2Uvb3JkZXJzIn0.qOA9Kx2qP7JBVQ2U"
              "OGdZyq_W9J1acdAPE8cR_CmD58BK5CIs7TG2H1KJX8lIkTT6S8UFL-N9HXI-tpQHUM5sAg")


def test_coinbase_ed25519_jwt_fixed_vector() -> None:
    nonce = "0123456789abcdef0123456789abcdef"
    signer = L.CoinbaseCdpJwtSigner(CDP_ED_NAME, CDP_ED_SECRET, clock_s=lambda: 1_733_000_000.9, nonce_source=lambda: nonce)
    assert signer.alg == "EdDSA"
    tok = signer.rest_jwt("post", "/api/v3/brokerage/orders?ignored=1")
    assert tok == CDP_ED_JWT
    # independent: the JWS signing input built by hand and signed with the raw seed
    key = ed25519.Ed25519PrivateKey.from_private_bytes(bytes(range(32)))
    b64 = lambda d: base64.urlsafe_b64encode(d).rstrip(b"=").decode()          # noqa: E731
    header = {"alg": "EdDSA", "kid": CDP_ED_NAME, "nonce": nonce, "typ": "JWT"}
    claims = {"sub": CDP_ED_NAME, "iss": "cdp", "nbf": 1_733_000_000, "exp": 1_733_000_120,
              "uri": "POST api.coinbase.com/api/v3/brokerage/orders"}
    signing_input = b64(json.dumps(header, separators=(",", ":")).encode()) + "." + b64(json.dumps(claims, separators=(",", ":")).encode())
    assert tok == signing_input + "." + b64(key.sign(signing_input.encode()))
    jwt = pytest.importorskip("jwt")
    assert jwt.decode(tok, key.public_key(), algorithms=["EdDSA"], options={"verify_exp": False, "verify_nbf": False}) == claims


EVM_TX = {"to": "0x87870Bca3F3fD6335C3F4ce8392D69350B4fA4E2", "nonce": 0, "gas": 21000, "maxFeePerGas": 30 * 10 ** 9,
          "maxPriorityFeePerGas": 10 ** 9, "value": 10 ** 15, "data": "0x"}
EVM_RAW = ("0x02f8720180843b9aca008506fc23ac008252089487870bca3f3fd6335c3f4ce8392d69350b4fa4e287038d7ea4c6800080c080a06673af7226ce1e1caa"
           "2057c841aed1c8c0e61f53df056cf240eb738c57fc4348a00d56076a50a86a922001128bbcd2651ca838306d0daeba56fd5ce827d37ee2c6")
EVM_HASH = "0x41dc2760eeba4997307aa986becbaa591b7515f794e79020eb6b092db27470eb"


def test_evm_eip1559_fixed_vector_matches_eth_account() -> None:
    signer = L.EvmEip1559Signer(KEY_A, 1, allowed_calls={EVM_TX["to"]: [""]}, beneficiaries=[EVM_TX["to"]])   # W62 B3: fail closed
    out = signer.sign_transaction(dict(EVM_TX))
    assert (out.raw_tx, out.tx_hash, out.chain_id, out.nonce, out.sender) == (EVM_RAW, EVM_HASH, 1, 0, ADDR_A)
    ref = Account.sign_transaction({**EVM_TX, "type": 2, "chainId": 1, "data": b""}, KEY_A)   # RFC 6979: deterministic
    assert "0x" + bytes(ref.raw_transaction).hex() == EVM_RAW and "0x" + bytes(ref.hash).hex() == EVM_HASH
    assert Account.recover_transaction(EVM_RAW) == ADDR_A
