"""Strict mainnet-only HTTPS client and read-only live venue spec probe (Wave 53-1, Lane B, standalone).

Owner directive 2026-12-02: nothing is testnet apart from PAPER; everything else is real live money. This module therefore knows the
production mainnet hosts only. It places no order, holds no key, signs nothing and reads public venue metadata only. No live entry
point imports it (tests/test_live_reachability.py), so LIVE_ORDER_CAPABLE stays False.

  StrictMainnetHttpClient  stdlib HTTPS (http.client + ssl + socket + ipaddress). No byte leaves the process unless the constructor
                           got allow_network=True (default False: every request raises MainnetNetworkBlocked after its URL checks).
  MainnetSpecProbe         public GET / POST /info reads of the venue rules for the 7 venue groups (Hyperliquid, Binance, Bybit, OKX,
                           Deribit, Polymarket + Kalshi, on-chain private relays) through an injectable HTTP callable (default: a
                           StrictMainnetHttpClient with allow_network=False). Returns a Decimal-clean, hash-stamped MainnetProbeReport.

INVARIANTS
  M1  Mainnet only: a URL is refused before anything else when any part of it contains a testnet marker (TESTNET_MARKERS, any letter
      case), its host is a known testnet / demo host (KNOWN_TESTNET_HOSTS) or a host label is a testnet word ("test", "demo", ...):
      TestnetRejectedError. TESTNET_ALLOWED is False and nothing in this module can turn it on.
  M2  SSRF: https only, port 443 only, no userinfo, no fragment, no IP literal (canonical or not), no local host name, and the host
      must be on MAINNET_HOST_ALLOWLIST or be an owner-added host that passed validate_owner_mainnet_host().
  M3  Every DNS answer must be a public address (no loopback / private / link-local / reserved / multicast / unspecified / site-local,
      zone-scoped IPv6, IPv4-mapped IPv6 unwrapped) before any connect. The TCP socket goes to the checked address and TLS is verified against the host
      name (server_hostname = SNI): no DNS rebinding between check and connect. IPv4 answers are tried first and the next answer only
      while nothing has been written.
  M4  No proxy (trust_env is False: no environment proxy variable is ever read), no redirect (a 3xx comes back as its status from
      request(); get_json / post_json raise REDIRECT_REFUSED), bounded reply size, strict connect and read timeout.
  M5  JSON numbers become bounded Decimals (no float ever exists): a number token over MAX_NUMBER_CHARS, an exponent beyond
      +-MAX_ABS_EXPONENT, NaN / Infinity and repeated keys are refused (so "1e999999999" can never expand); text and bytes are both
      size-bounded. Outgoing JSON refuses floats and out-of-range Decimals. Header names are unique in any letter case and header
      values are printable ASCII.
  M6  Errors carry a reason code and a scrubbed detail only (host, status, exception type name): never a path (RPC providers put API
      keys in it), query string, header value, body or credential.
  M7  EVM chain ids are judged by allowlist (MAINNET_EVM_CHAIN_IDS), never by a testnet denylist.

FAILURE MODES
  DNS failure or empty answer -> DNS_FAILED / DNS_EMPTY; private answer -> SSRF_DNS_PRIVATE_ADDRESS (nothing connected).
  TCP / TLS failure on every address -> CONNECT_FAILED (nothing written). Failure after connect -> REQUEST_FAILED_AFTER_CONNECT (no
  retry: a request is never repeated by this client). Oversized reply -> REPLY_TOO_LARGE. A probe never raises: each venue group
  reports ok False with its error codes.

VENUE NOTES (read 2026-12-02 from the venues' public API references; CONFIRM against the live answer before arming)
  Hyperliquid  POST /info {"type": "meta"} and {"type": "perpDexs"}; a HIP-3 dex's meta with {"type": "meta", "dex": d}. No public
               time endpoint, so clock skew is not measured there.
  Binance      GET /fapi/v1/exchangeInfo, /api/v3/exchangeInfo?symbols=[..], /fapi/v1/time (serverTime, ms).
  Bybit V5     GET /v5/market/instruments-info?category=linear|spot&symbol=.., /v5/market/time (result.timeNano).
  OKX V5       GET /api/v5/public/instruments?instType=SWAP|SPOT&instId=.., /api/v5/public/time (data[0].ts, ms).
  Deribit V2   GET /api/v2/public/get_instruments?currency=..&kind=option&expired=false, /api/v2/public/get_time; every answer
               carries "testnet": an answer saying true is refused.
  Polymarket   GET /tick-size, /neg-risk, /fee-rate (?token_id=..; owner-chosen token ids, none by default).
  Kalshi       GET /trade-api/v2/markets?limit=..&status=open on the production host (never demo-api.kalshi.co).
  Relays       Jito block engines: JSON-RPC getTipAccounts (read-only). Flashbots relay: liveness only (any HTTP answer below 500
               over pinned TLS); no bundle is ever built or sent here. Owner-added EVM RPC hosts: eth_chainId must not be a testnet id.
"""
from __future__ import annotations

import hashlib
import http.client
import ipaddress
import json
import re
import socket
import ssl
import time
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import SplitResult, urlencode, urlsplit

from apex.live.deribit_mt5_pred_transports import DERIBIT_OPTION_SPECS, POLY_TICK_SIZES, deribit_spec_from_instrument
from apex.live.hl_universal_transport import hl_markets_from_meta

LIVE_ORDER_CAPABLE = False
STRICT_MAINNET_ONLY = True
TESTNET_ALLOWED = False
MODULE_ID = "apex.live.mainnet_http_and_probe"

DEFAULT_TIMEOUT_S = 10
MAX_TIMEOUT_S = 60
MAX_RESPONSE_BYTES = 16 * 1024 * 1024        # Binance's full USD-M exchangeInfo is the largest read here
MAX_URL_CHARS = 4096

# ------------------------------------------------------------------------------------------------ the mainnet allowlist (M1, M2)
MAINNET_HOSTS: Dict[str, str] = {
    "api.hyperliquid.xyz": "hyperliquid",
    "fapi.binance.com": "binance",
    "api.binance.com": "binance",
    "api.bybit.com": "bybit",
    "www.okx.com": "okx",
    "www.deribit.com": "deribit",
    "clob.polymarket.com": "polymarket",
    "polymarket.com": "polymarket",               # ONLY GET /api/geoblock (MAINNET_HOST_PATHS): the W62 B2 eligibility check
    "api.elections.kalshi.com": "kalshi",
    "relay.flashbots.net": "flashbots",
    "frankfurt.mainnet.block-engine.jito.wtf": "jito",
    "amsterdam.mainnet.block-engine.jito.wtf": "jito",
    "ny.mainnet.block-engine.jito.wtf": "jito",
}
MAINNET_HOST_ALLOWLIST = frozenset(MAINNET_HOSTS)
# Hosts allowed for exact paths only (no query string): any other path on them is HOST_PATH_NOT_ALLOWLISTED.
MAINNET_HOST_PATHS: Dict[str, frozenset] = {
    "polymarket.com": frozenset({"/api/geoblock"}),   # docs.polymarket.com/developers/CLOB/geoblock, checked 2026-12-04
}
TESTNET_MARKERS: Tuple[str, ...] = ("testnet", "sandbox", "demo-api", "demo.", "staging", "goerli", "sepolia", "devnet", "fuji",
                                    "mumbai", "amoy", "holesky", "hoodi")
KNOWN_TESTNET_HOSTS = frozenset({
    "test.deribit.com", "demo-api.kalshi.co", "api.hyperliquid-testnet.xyz", "testnet.binancefuture.com", "testnet.binance.vision",
    "api-testnet.bybit.com", "api-demo.bybit.com", "clob-staging.polymarket.com",
})
_TESTNET_LABELS = frozenset({"test", "testnet", "sandbox", "demo", "staging", "stage", "devnet", "uat", "qa"})
# EVM chains are judged by ALLOWLIST (review P2-1): Ethereum, Optimism, BNB Chain, Polygon PoS, Base, Arbitrum One, Avalanche C-Chain,
# HyperEVM. Anything else (31337 / 1337 dev chains, 0, retired 3 / 4 / 42, every testnet) is refused.
MAINNET_EVM_CHAIN_IDS = frozenset({1, 10, 56, 137, 8453, 42161, 43114, 999})
# Known testnets, kept only to give the refusal a precise code: Goerli, BSC testnet, HyperEVM testnet, Holesky, Fuji, Mumbai, Amoy,
# Base Sepolia, Arbitrum Sepolia, Hoodi, Sepolia, OP Sepolia.
TESTNET_CHAIN_IDS = frozenset({5, 97, 998, 17000, 43113, 80001, 80002, 84532, 421614, 560048, 11155111, 11155420})
MAX_NUMBER_CHARS = 64                         # a JSON number token longer than this is refused before Decimal sees it
MAX_ABS_EXPONENT = 40                         # |Decimal.adjusted()| bound for every number read or written here
PUBLIC_MEMPOOL_ALIASES = frozenset({"public_mempool", "public-mempool", "mempool", "public", "public_rpc"})
_LOCAL_SUFFIXES = (".localhost", ".local", ".internal", ".lan", ".home.arpa", ".intranet", ".corp")
_HOST_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+")
_NUMERIC_LABEL_RE = re.compile(r"0x[0-9a-f]*|[0-9]+")
_HEADER_NAME_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
_FORBIDDEN_HEADERS = frozenset({"host", "content-length", "transfer-encoding", "connection", "accept-encoding", "te", "upgrade"})
_SECRET_HEADER_RE = re.compile(r"(?i)(auth|token|secret|passphrase|passw|api-?key|apikey|signature|sign$|cookie|access-key|bearer"
                               r"|credential|session|x-mbx-apikey|ok-access|x-bapi|kalshi-access|poly)")
_SECRET_TEXT_RE = re.compile(
    r"(?i)(?:bearer|basic)\s+[A-Za-z0-9._~+/=-]{6,}|\b0x[0-9a-f]{64}\b|\bsk-[A-Za-z0-9_-]{16,}|-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"
    r"|\beyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}\.?[A-Za-z0-9_-]*"
    r"|(?:client_secret|signature|apikey|api_key|api-key|access_token|token|secret|passphrase|password|sign)=[^&\s]+")


class MainnetHttpError(RuntimeError):
    """A refusal or failure with a stable reason code. The message never holds a query string, header value, body or credential."""

    __test__ = False

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = scrub_text(detail)[:200]
        super().__init__(f"{code}: {self.detail}" if self.detail else code)


class MainnetNetworkBlocked(MainnetHttpError):
    """allow_network is False: nothing was resolved, connected or sent."""


class TestnetRejectedError(MainnetHttpError):
    """A testnet / demo / staging target: refused before any I/O (owner directive 2026-12-02)."""

    __test__ = False


class MainnetUrlRefused(MainnetHttpError):
    """The URL or a DNS answer failed the SSRF / allowlist checks: nothing was sent."""


class MainnetResponseError(MainnetHttpError):
    """The venue answered with something this module refuses (status, size, encoding, JSON)."""


# ------------------------------------------------------------------------------------------------ text and URL checks
def scrub_text(text: Any, secret_values: Iterable[str] = ()) -> str:
    """text with every known secret value and every secret-looking token replaced by "***", control characters removed."""
    out = text if isinstance(text, str) else type(text).__name__
    values = sorted({s for s in secret_values if isinstance(s, str) and len(s) >= 4}, key=len, reverse=True)
    for v in values:
        out = re.sub(re.escape(v), "***", out, flags=re.IGNORECASE)
    out = _SECRET_TEXT_RE.sub("***", out)
    return "".join(ch if 32 <= ord(ch) < 127 else "?" for ch in out)


def testnet_marker(text: Any) -> Optional[str]:
    """The first testnet marker found in text (any letter case), or None."""
    if not isinstance(text, str):
        return None
    low = text.lower()
    for m in TESTNET_MARKERS:
        if m in low:
            return m
    return None


def _testnet_host(host: str) -> bool:
    return host in KNOWN_TESTNET_HOSTS or any(label in _TESTNET_LABELS for label in host.split("."))


def is_testnet_url(url: Any) -> bool:
    """True when url carries a testnet marker or names a known testnet host / label (never raises)."""
    if not isinstance(url, str):
        return False
    if testnet_marker(url):
        return True
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return False
    return bool(host) and _testnet_host(host)


def _ip_is_public(ip: Any) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and getattr(ip, "scope_id", None) is not None:
        return False                                 # a zone-scoped address ("fe80::1%eth0") names a local interface
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return bool(ip.is_global) and not (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast
                                       or ip.is_unspecified or getattr(ip, "is_site_local", False))


def validate_owner_mainnet_host(host: Any) -> str:
    """An owner-added mainnet host name (an RPC provider, a private relay): lower-case DNS name, not an IP literal, not local, no
    testnet marker or label. Returns it; raises TestnetRejectedError / MainnetUrlRefused."""
    if not isinstance(host, str) or not host or len(host) > 253 or host != host.strip():
        raise MainnetUrlRefused("OWNER_HOST_INVALID")
    h = host.lower()
    if testnet_marker(h) or _testnet_host(h):
        raise TestnetRejectedError("TESTNET_HOST_REFUSED", h)
    if not _HOST_RE.fullmatch(h):
        raise MainnetUrlRefused("OWNER_HOST_INVALID", h)
    if _NUMERIC_LABEL_RE.fullmatch(h.rsplit(".", 1)[-1]):
        raise MainnetUrlRefused("OWNER_HOST_IP_LITERAL_REFUSED", h)
    if h == "localhost" or h.endswith(_LOCAL_SUFFIXES):
        raise MainnetUrlRefused("OWNER_HOST_LOCAL_REFUSED", h)
    return h


def owner_hosts(values: Any) -> frozenset:
    if values is None:
        return frozenset()
    if isinstance(values, (str, bytes)):
        raise MainnetUrlRefused("OWNER_HOSTS_NOT_A_SEQUENCE")
    return frozenset(validate_owner_mainnet_host(h) for h in values)


def check_mainnet_url(url: Any, *, extra_hosts: Iterable[str] = ()) -> Tuple[SplitResult, str]:
    """(split URL, lower-case host) for a production mainnet HTTPS URL, or TestnetRejectedError / MainnetUrlRefused (M1, M2)."""
    if not isinstance(url, str) or not url or len(url) > MAX_URL_CHARS:
        raise MainnetUrlRefused("URL_INVALID")
    if any(ord(ch) <= 32 or ord(ch) >= 127 for ch in url):
        raise MainnetUrlRefused("URL_INVALID", "whitespace, control or non-ASCII character")
    marker = testnet_marker(url)
    if marker:
        raise TestnetRejectedError("TESTNET_URL_REFUSED", marker)
    if url.strip().lower() in PUBLIC_MEMPOOL_ALIASES:
        raise MainnetUrlRefused("PUBLIC_MEMPOOL_FORBIDDEN")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise MainnetUrlRefused("URL_INVALID", "unparseable or bad port") from None
    if parts.scheme.lower() != "https":
        raise MainnetUrlRefused("URL_NOT_HTTPS", parts.scheme or "(none)")
    if "@" in parts.netloc or parts.username is not None or parts.password is not None:
        raise MainnetUrlRefused("URL_USERINFO_REFUSED")
    if parts.fragment or "#" in url:
        raise MainnetUrlRefused("URL_FRAGMENT_REFUSED")
    if port not in (None, 443):
        raise MainnetUrlRefused("URL_PORT_REFUSED", str(port))
    host = (parts.hostname or "").lower()
    if not host or host.endswith("."):
        raise MainnetUrlRefused("URL_HOST_INVALID")
    if _testnet_host(host):
        raise TestnetRejectedError("TESTNET_HOST_REFUSED", host)
    try:
        ipaddress.ip_address(host)
        raise MainnetUrlRefused("SSRF_IP_LITERAL_REFUSED", host)
    except ValueError:
        pass
    if _NUMERIC_LABEL_RE.fullmatch(host.rsplit(".", 1)[-1]):
        raise MainnetUrlRefused("SSRF_NONCANONICAL_IP_LITERAL", host)
    if host == "localhost" or host.endswith(_LOCAL_SUFFIXES) or "." not in host:
        raise MainnetUrlRefused("SSRF_LOCAL_HOSTNAME_REFUSED", host)
    if host not in MAINNET_HOST_ALLOWLIST and host not in owner_hosts(extra_hosts):
        raise MainnetUrlRefused("HOST_NOT_ON_MAINNET_ALLOWLIST", host)
    paths = MAINNET_HOST_PATHS.get(host)
    if paths is not None and (parts.path not in paths or parts.query):
        raise MainnetUrlRefused("HOST_PATH_NOT_ALLOWLISTED", host)
    return parts, host


# ------------------------------------------------------------------------------------------------ strict JSON (M5)
def _refuse_constant(token: str) -> Any:
    raise MainnetResponseError("RESPONSE_NOT_FINITE", token)


def _no_duplicate_keys(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise MainnetResponseError("RESPONSE_DUPLICATE_KEY", k[:40])
        out[k] = v
    return out


def _decimal_in_range(d: Decimal) -> bool:
    """Finite, and either zero or within +-MAX_ABS_EXPONENT orders of magnitude (format(d, "f") stays small)."""
    return d.is_finite() and (d.is_zero() or abs(d.adjusted()) <= MAX_ABS_EXPONENT)


def _bounded_float(token: str) -> Decimal:
    """parse_float for venue JSON: a bounded token, an exact Decimal, a bounded exponent. "1e999999999" (27 bytes that would
    expand to a gigabyte of digits) and anything Decimal cannot hold are refused (review P0-5)."""
    if len(token) > MAX_NUMBER_CHARS:
        raise MainnetResponseError("RESPONSE_NUMBER_OUT_OF_RANGE")
    try:
        d = Decimal(token)
    except (InvalidOperation, ValueError):
        raise MainnetResponseError("RESPONSE_NUMBER_OUT_OF_RANGE") from None
    if not _decimal_in_range(d):
        raise MainnetResponseError("RESPONSE_NUMBER_OUT_OF_RANGE")
    return d


def _bounded_int(token: str) -> int:
    if len(token) > MAX_NUMBER_CHARS:
        raise MainnetResponseError("RESPONSE_NUMBER_OUT_OF_RANGE")
    return int(token)


def parse_json_strict(raw: Any) -> Any:
    """A venue answer as JSON with every non-integer number a bounded Decimal; NaN / Infinity, repeated keys, number tokens over
    MAX_NUMBER_CHARS and exponents beyond MAX_ABS_EXPONENT refused; bytes and text are both bounded by MAX_RESPONSE_BYTES."""
    if isinstance(raw, (bytes, bytearray)):
        if len(raw) > MAX_RESPONSE_BYTES:
            raise MainnetResponseError("REPLY_TOO_LARGE")
        try:
            text = bytes(raw).decode("utf-8")
        except UnicodeDecodeError:
            raise MainnetResponseError("RESPONSE_NOT_UTF8") from None
    elif isinstance(raw, str):
        if len(raw) > MAX_RESPONSE_BYTES:
            raise MainnetResponseError("REPLY_TOO_LARGE")
        text = raw
    else:
        raise MainnetResponseError("RESPONSE_NOT_TEXT")
    try:
        return json.loads(text, parse_float=_bounded_float, parse_int=_bounded_int, parse_constant=_refuse_constant,
                          object_pairs_hook=_no_duplicate_keys)
    except MainnetHttpError:
        raise
    except (ValueError, RecursionError, InvalidOperation):
        raise MainnetResponseError("RESPONSE_NOT_JSON") from None


def _json_safe(obj: Any, depth: int = 0) -> Any:
    """obj with Decimal as text; floats and non-JSON types refused (outgoing payloads and report bodies)."""
    if depth > 32:
        raise MainnetHttpError("PAYLOAD_TOO_DEEP")
    if obj is None or isinstance(obj, (bool, str, int)):
        return obj
    if isinstance(obj, float):
        raise MainnetHttpError("FLOAT_REFUSED")
    if isinstance(obj, Decimal):
        if not obj.is_finite():
            raise MainnetHttpError("NON_FINITE_REFUSED")
        if not _decimal_in_range(obj):               # bounded BEFORE format(): "1E+999999999" never expands
            raise MainnetHttpError("NUMBER_OUT_OF_RANGE")
        return format(obj, "f")                      # plain digits, never "1E-8"
    if isinstance(obj, (list, tuple)):
        return [_json_safe(v, depth + 1) for v in obj]
    if isinstance(obj, Mapping):
        out: Dict[str, Any] = {}
        for k, v in obj.items():
            if not isinstance(k, str):
                raise MainnetHttpError("NON_STRING_KEY")
            out[k] = _json_safe(v, depth + 1)
        return out
    raise MainnetHttpError("NON_JSON_TYPE", type(obj).__name__)


def canonical_json(obj: Any) -> bytes:
    return json.dumps(_json_safe(obj), sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("ascii")


def _sha256(obj: Any) -> str:
    return hashlib.sha256(canonical_json(obj)).hexdigest()


# ------------------------------------------------------------------------------------------------ the strict HTTPS client
@dataclass(frozen=True)
class HttpResult:
    status: int
    body: bytes
    headers: Tuple[Tuple[str, str], ...]
    host: str
    pinned_ip: str

    def header(self, name: str) -> Optional[str]:
        low = name.lower()
        for k, v in self.headers:
            if k == low:
                return v
        return None

    def __repr__(self) -> str:
        return f"HttpResult(status={self.status}, host={self.host!r}, body_bytes={len(self.body)})"


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """TLS to `host` (certificate and host name verified, SNI = host) over a TCP socket to an address already checked public (M3)."""

    def __init__(self, host: str, pinned_ip: str, *, timeout: int, context: ssl.SSLContext) -> None:
        super().__init__(host, 443, timeout=timeout, context=context)
        self._apex_ip = pinned_ip
        self._apex_ctx = context

    def connect(self) -> None:
        sock = socket.create_connection((self._apex_ip, 443), self.timeout)
        try:
            self.sock = self._apex_ctx.wrap_socket(sock, server_hostname=self.host)
        except BaseException:                        # a failed TLS handshake must not leak the TCP socket
            sock.close()
            raise


def _default_resolver(host: str, port: int) -> List[str]:
    out: List[str] = []
    for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM):
        addr = info[4][0]
        if addr not in out:
            out.append(addr)
    return out


HttpCallable = Callable[[str, str, Mapping[str, str], Optional[bytes]], Tuple[int, Any]]


class StrictMainnetHttpClient:
    """The only network path of this module (M1..M6). Callable as http(method, url, headers, body) -> (status, bytes)."""

    trust_env = False             # no proxy variable is ever read; http.client opens the socket itself
    follow_redirects = False

    def __init__(self, *, allow_network: bool = False, timeout_s: int = DEFAULT_TIMEOUT_S, extra_mainnet_hosts: Iterable[str] = (),
                 max_response_bytes: int = MAX_RESPONSE_BYTES, resolver: Optional[Callable[[str, int], Sequence[str]]] = None,
                 connection_factory: Optional[Callable[..., Any]] = None, secret_values: Iterable[str] = ()) -> None:
        if allow_network is not True and allow_network is not False:
            raise MainnetHttpError("ALLOW_NETWORK_NOT_BOOL")
        if isinstance(timeout_s, bool) or not isinstance(timeout_s, int) or not 1 <= timeout_s <= MAX_TIMEOUT_S:
            raise MainnetHttpError("TIMEOUT_INVALID", f"integer seconds 1..{MAX_TIMEOUT_S}")
        if isinstance(max_response_bytes, bool) or not isinstance(max_response_bytes, int) \
                or not 1 <= max_response_bytes <= MAX_RESPONSE_BYTES:
            raise MainnetHttpError("MAX_RESPONSE_BYTES_INVALID")
        for name, fn in (("resolver", resolver), ("connection_factory", connection_factory)):
            if fn is not None and not callable(fn):
                raise MainnetHttpError(f"{name.upper()}_NOT_CALLABLE")
        if isinstance(secret_values, (str, bytes)):
            raise MainnetHttpError("SECRET_VALUES_NOT_A_SEQUENCE")
        self.allow_network: bool = allow_network
        self.timeout_s = timeout_s
        self.max_response_bytes = max_response_bytes
        self.extra_mainnet_hosts = owner_hosts(extra_mainnet_hosts)
        self._resolver = resolver or _default_resolver
        self._factory = connection_factory or _PinnedHTTPSConnection
        self._secrets: Tuple[str, ...] = tuple(s for s in secret_values if isinstance(s, str) and len(s) >= 4)

    def __repr__(self) -> str:
        return (f"StrictMainnetHttpClient(allow_network={self.allow_network}, timeout_s={self.timeout_s}, "
                f"extra_hosts={sorted(self.extra_mainnet_hosts)}, trust_env=False, follow_redirects=False)")

    __str__ = __repr__

    def __reduce_ex__(self, protocol: Any) -> Any:
        raise TypeError("the mainnet HTTP client may hold secret header values and cannot be pickled")

    # ---- helpers
    def _fail(self, cls: type, code: str, detail: str = "", extra: Iterable[str] = ()) -> MainnetHttpError:
        return cls(code, scrub_text(detail, self._secrets + tuple(extra)))

    def _headers(self, headers: Optional[Mapping[str, Any]]) -> Tuple[Dict[str, str], Tuple[str, ...]]:
        """Caller headers keyed by lower-case name (a name given twice in any letter case is refused), values printable ASCII."""
        out: Dict[str, str] = {}
        secrets: List[str] = []
        for k, v in dict(headers or {}).items():
            if not isinstance(k, str) or not _HEADER_NAME_RE.fullmatch(k):
                raise MainnetHttpError("HEADER_NAME_INVALID")
            if not isinstance(v, str) or any(ord(ch) < 32 or ord(ch) >= 127 for ch in v):
                raise MainnetHttpError("HEADER_VALUE_INVALID", k)
            low = k.lower()
            if low in _FORBIDDEN_HEADERS or low.startswith("proxy-"):
                raise MainnetHttpError("HEADER_FORBIDDEN", k)
            if low in out:
                raise MainnetHttpError("HEADER_DUPLICATE", k)
            if _SECRET_HEADER_RE.search(low):
                secrets.append(v)
            out[low] = v
        return out, tuple(secrets)

    def _resolve(self, host: str) -> List[str]:
        try:
            answers = list(self._resolver(host, 443))
        except OSError as exc:
            raise MainnetHttpError("DNS_FAILED", type(exc).__name__) from None
        if not answers:
            raise MainnetHttpError("DNS_EMPTY", host)
        seen: List[str] = []
        for addr in answers:                         # every answer is checked before any connect (M3)
            try:
                ip = ipaddress.ip_address(addr)
            except (ValueError, TypeError):
                raise MainnetUrlRefused("SSRF_DNS_UNPARSEABLE", host) from None
            if not _ip_is_public(ip):
                raise MainnetUrlRefused("SSRF_DNS_PRIVATE_ADDRESS", host)
            if str(ip) not in seen:
                seen.append(str(ip))
        return [a for a in seen if ":" not in a] + [a for a in seen if ":" in a]

    # ---- the request
    def request(self, method: str, url: str, *, headers: Optional[Mapping[str, Any]] = None, body: Any = None) -> HttpResult:
        if method not in ("GET", "POST", "DELETE"):
            raise MainnetHttpError("METHOD_REFUSED", str(method)[:8])
        parts, host = check_mainnet_url(url, extra_hosts=self.extra_mainnet_hosts)
        send_headers, header_secrets = self._headers(headers)
        if body is None:
            data: Optional[bytes] = None
        elif isinstance(body, str):
            data = body.encode("utf-8")
        elif isinstance(body, (bytes, bytearray)):
            data = bytes(body)
        else:
            raise MainnetHttpError("BODY_NOT_BYTES")
        if method == "GET" and data:
            raise MainnetHttpError("GET_BODY_REFUSED")
        if not self.allow_network:
            raise MainnetNetworkBlocked("MAINNET_NETWORK_BLOCKED", host)
        addrs = self._resolve(host)
        ctx = ssl.create_default_context()
        try:
            ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        except (AttributeError, ValueError):         # pragma: no cover - every supported Python has TLSVersion
            pass
        send_headers.setdefault("accept", "application/json")
        send_headers.setdefault("user-agent", "apex-mainnet-readonly/1")
        send_headers.update({"host": host, "accept-encoding": "identity", "connection": "close"})
        target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        where = host                                 # never the path: RPC providers put API keys in it (review P1-5)
        last_error = "none"
        for addr in addrs:
            conn = self._factory(host, addr, timeout=self.timeout_s, context=ctx)
            try:
                conn.connect()                       # TCP + TLS only: no request byte written yet
            except OSError as exc:                   # ssl.SSLError and socket.timeout are OSError too
                conn.close()
                last_error = type(exc).__name__
                continue
            try:
                conn.request(method, target, body=data, headers=send_headers)
                resp = conn.getresponse()
                status = int(resp.status)
                raw = resp.read(self.max_response_bytes + 1)
                got = tuple((str(k).lower(), str(v)) for k, v in resp.getheaders())
            except MainnetHttpError:
                raise
            except (OSError, http.client.HTTPException, ValueError) as exc:
                raise self._fail(MainnetResponseError, "REQUEST_FAILED_AFTER_CONNECT", f"{where} {type(exc).__name__}",
                                 header_secrets) from None
            finally:
                conn.close()
            if len(raw) > self.max_response_bytes:
                raise self._fail(MainnetResponseError, "REPLY_TOO_LARGE", where)
            return HttpResult(status, bytes(raw), got, host, addr)
        raise self._fail(MainnetHttpError, "CONNECT_FAILED", f"{where} {last_error}")

    def __call__(self, method: str, url: str, headers: Optional[Mapping[str, Any]] = None, body: Any = None) -> Tuple[int, bytes]:
        res = self.request(method, url, headers=headers, body=body)
        return res.status, res.body

    def _json(self, res: HttpResult) -> Any:
        if 300 <= res.status < 400:
            raise MainnetResponseError("REDIRECT_REFUSED", f"HTTP_{res.status}")
        if not 200 <= res.status < 300:
            raise MainnetResponseError(f"HTTP_{res.status}", res.host)
        enc = (res.header("content-encoding") or "identity").strip().lower()
        if enc not in ("", "identity"):
            raise MainnetResponseError("CONTENT_ENCODING_REFUSED", enc[:20])
        return parse_json_strict(res.body)

    def get_json(self, url: str, *, headers: Optional[Mapping[str, Any]] = None) -> Any:
        return self._json(self.request("GET", url, headers=headers))

    def post_json(self, url: str, payload: Any, *, headers: Optional[Mapping[str, Any]] = None) -> Any:
        hdrs = dict(headers or {})
        if not any(isinstance(k, str) and k.lower() == "content-type" for k in hdrs):
            hdrs["Content-Type"] = "application/json"
        return self._json(self.request("POST", url, headers=hdrs, body=canonical_json(payload)))


# ------------------------------------------------------------------------------------------------ the read-only spec probe
VENUE_GROUPS: Tuple[str, ...] = ("hyperliquid", "binance", "bybit", "okx", "deribit", "prediction_markets", "onchain_relays")
HL_INFO_URL = "https://api.hyperliquid.xyz/info"
BINANCE_FAPI_URL = "https://fapi.binance.com"
BINANCE_SPOT_URL = "https://api.binance.com"
BYBIT_URL = "https://api.bybit.com"
OKX_URL = "https://www.okx.com"
DERIBIT_API_URL = "https://www.deribit.com/api/v2"
POLYMARKET_CLOB_URL = "https://clob.polymarket.com"
KALSHI_API_URL = "https://api.elections.kalshi.com/trade-api/v2"
FLASHBOTS_RELAY_URL = "https://relay.flashbots.net"
JITO_BUNDLE_URLS: Tuple[str, ...] = tuple(f"https://{h}/api/v1/bundles" for h in (
    "frankfurt.mainnet.block-engine.jito.wtf", "amsterdam.mainnet.block-engine.jito.wtf", "ny.mainnet.block-engine.jito.wtf"))
DEFAULT_RELAY_PROBES: Tuple[str, ...] = (FLASHBOTS_RELAY_URL,) + JITO_BUNDLE_URLS
_SYMBOL_RE = re.compile(r"[A-Z0-9]{2,24}")
_OKX_INST_RE = re.compile(r"[A-Z0-9]{2,12}-[A-Z0-9]{2,12}(?:-SWAP)?")
_CURRENCY_RE = re.compile(r"[A-Z]{2,10}")
_TOKEN_ID_RE = re.compile(r"[0-9]{1,80}")
_KALSHI_TICKER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_B58_RE = re.compile(r"[1-9A-HJ-NP-Za-km-z]{32,44}")
_DEX_RE = re.compile(r"[a-z][a-z0-9]{0,9}")


@dataclass(frozen=True)
class VenueProbeResult:
    venue: str
    ok: bool
    specs: Mapping[str, Any]
    clock_skew_ms: Optional[int]
    errors: Tuple[str, ...]
    notes: Tuple[str, ...]
    sha256: str

    def to_dict(self) -> Dict[str, Any]:
        return {"venue": self.venue, "ok": self.ok, "specs": _json_safe(self.specs), "clock_skew_ms": self.clock_skew_ms,
                "errors": list(self.errors), "notes": list(self.notes), "sha256": self.sha256}


@dataclass(frozen=True)
class MainnetProbeReport:
    venues: Mapping[str, VenueProbeResult]
    ok: bool
    network_allowed: Optional[bool]
    sha256: str

    def to_dict(self) -> Dict[str, Any]:
        return {"module": MODULE_ID, "live_order_capable": LIVE_ORDER_CAPABLE, "strict_mainnet_only": STRICT_MAINNET_ONLY,
                "testnet_allowed": TESTNET_ALLOWED, "ok": self.ok, "network_allowed": self.network_allowed,
                "venues": {k: v.to_dict() for k, v in self.venues.items()}, "sha256": self.sha256}


def _venue_result(venue: str, specs: Mapping[str, Any], skew: Optional[int], errors: Sequence[str],
                  notes: Sequence[str]) -> VenueProbeResult:
    clean = _json_safe(dict(specs))
    errs, nts = tuple(errors), tuple(notes)
    body = {"venue": venue, "ok": not errs, "specs": clean, "clock_skew_ms": skew, "errors": list(errs), "notes": list(nts)}
    return VenueProbeResult(venue, not errs, clean, skew, errs, nts, _sha256(body))


def _code(prefix: str, exc: BaseException) -> str:
    code = getattr(exc, "code", None) or getattr(exc, "reason", None)
    if not isinstance(code, str) or not code:
        code = type(exc).__name__
    return scrub_text(f"{prefix}:{code}")[:160]


def _dec(value: Any, name: str, *, positive: bool = False, allow_empty: bool = False) -> Optional[Decimal]:
    """A venue number given as text, int or Decimal (never float / bool) as a finite Decimal."""
    if allow_empty and (value is None or value == ""):
        return None
    if isinstance(value, bool) or not isinstance(value, (str, int, Decimal)):
        raise MainnetResponseError("SPEC_NUMBER_INVALID", name)
    if isinstance(value, str) and len(value) > MAX_NUMBER_CHARS:
        raise MainnetResponseError("SPEC_NUMBER_OUT_OF_RANGE", name)
    try:
        d = Decimal(value.strip()) if isinstance(value, str) else Decimal(value)
    except (InvalidOperation, ValueError):
        raise MainnetResponseError("SPEC_NUMBER_INVALID", name) from None
    if not _decimal_in_range(d) or (positive and d <= 0) or d < 0:
        raise MainnetResponseError("SPEC_NUMBER_OUT_OF_RANGE", name)
    return d


def _ms(value: Any, name: str) -> int:
    """A venue clock in integer milliseconds (int, or a string of digits)."""
    if isinstance(value, bool):
        raise MainnetResponseError("CLOCK_INVALID", name)
    if isinstance(value, int) and value > 0:
        return value
    if isinstance(value, str) and value.isascii() and value.isdigit() and 0 < len(value) <= 24:     # no "٣" digits
        return int(value)
    raise MainnetResponseError("CLOCK_INVALID", name)


def _tuple_of(values: Any, pattern: re.Pattern, name: str) -> Tuple[str, ...]:
    if isinstance(values, (str, bytes)) or not isinstance(values, (list, tuple)):
        raise MainnetHttpError("PROBE_CONFIG_INVALID", name)
    for v in values:
        if not isinstance(v, str) or not pattern.fullmatch(v):
            raise MainnetHttpError("PROBE_CONFIG_INVALID", name)
    return tuple(dict.fromkeys(values))


class MainnetSpecProbe:
    """Read-only public metadata probe of the 7 venue groups: ZERO orders, ZERO keys, ZERO testnet. Never raises from probe_*()."""

    def __init__(self, http: Optional[HttpCallable] = None, *, clock_ms: Optional[Callable[[], int]] = None,
                 binance_symbols: Sequence[str] = ("BTCUSDT", "ETHUSDT"), bybit_symbols: Sequence[str] = ("BTCUSDT", "ETHUSDT"),
                 okx_swap_inst_ids: Sequence[str] = ("BTC-USDT-SWAP", "ETH-USDT-SWAP"),
                 okx_spot_inst_ids: Sequence[str] = ("BTC-USDT", "ETH-USDT"), deribit_currencies: Sequence[str] = ("BTC", "ETH"),
                 polymarket_token_ids: Sequence[str] = (), kalshi_market_limit: int = 20,
                 relay_urls: Sequence[str] = DEFAULT_RELAY_PROBES, hip3_dex: str = "xyz",
                 extra_mainnet_hosts: Iterable[str] = ()) -> None:
        self._extra = owner_hosts(extra_mainnet_hosts)
        if http is None:
            http = StrictMainnetHttpClient(allow_network=False, extra_mainnet_hosts=self._extra)
        if not callable(http):
            raise MainnetHttpError("HTTP_NOT_CALLABLE")
        self._http = http
        self.network_allowed: Optional[bool] = getattr(http, "allow_network", None)
        self._clock = clock_ms or (lambda: time.time_ns() // 1_000_000)
        self.binance_symbols = _tuple_of(binance_symbols, _SYMBOL_RE, "binance_symbols")
        self.bybit_symbols = _tuple_of(bybit_symbols, _SYMBOL_RE, "bybit_symbols")
        self.okx_swap_inst_ids = _tuple_of(okx_swap_inst_ids, _OKX_INST_RE, "okx_swap_inst_ids")
        self.okx_spot_inst_ids = _tuple_of(okx_spot_inst_ids, _OKX_INST_RE, "okx_spot_inst_ids")
        self.deribit_currencies = _tuple_of(deribit_currencies, _CURRENCY_RE, "deribit_currencies")
        self.polymarket_token_ids = _tuple_of(polymarket_token_ids, _TOKEN_ID_RE, "polymarket_token_ids")
        if isinstance(kalshi_market_limit, bool) or not isinstance(kalshi_market_limit, int) or not 1 <= kalshi_market_limit <= 1000:
            raise MainnetHttpError("PROBE_CONFIG_INVALID", "kalshi_market_limit")
        self.kalshi_market_limit = kalshi_market_limit
        if not isinstance(hip3_dex, str) or not _DEX_RE.fullmatch(hip3_dex):
            raise MainnetHttpError("PROBE_CONFIG_INVALID", "hip3_dex")
        self.hip3_dex = hip3_dex
        if isinstance(relay_urls, (str, bytes)) or not isinstance(relay_urls, (list, tuple)) or not relay_urls:
            raise MainnetHttpError("PROBE_CONFIG_INVALID", "relay_urls")
        relays: List[Tuple[str, str]] = []
        for url in relay_urls:
            if isinstance(url, str) and url.strip().lower() in PUBLIC_MEMPOOL_ALIASES:
                raise MainnetUrlRefused("PUBLIC_MEMPOOL_FORBIDDEN")
            _parts, host = check_mainnet_url(url, extra_hosts=self._extra)
            if MAINNET_HOSTS.get(host) not in ("flashbots", "jito") and host not in self._extra:
                raise MainnetUrlRefused("RELAY_HOST_NOT_A_RELAY", host)
            relays.append((url, host))
        self.relay_urls = tuple(relays)

    # ---- one read
    def _call(self, method: str, url: str, payload: Any = None, *, accept_below_500: bool = False) -> Tuple[int, Any]:
        check_mainnet_url(url, extra_hosts=self._extra)                # M1/M2 even for an injected client
        body = canonical_json(payload) if payload is not None else None
        headers = {"Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        try:
            out = self._http(method, url, headers, body)
        except MainnetHttpError:
            raise
        except Exception as exc:                                       # its message may hold a URL: only the type is kept
            raise MainnetHttpError("HTTP_CLIENT_RAISED", type(exc).__name__) from None
        if not (isinstance(out, tuple) and len(out) == 2 and type(out[0]) is int):
            raise MainnetResponseError("HTTP_RESPONSE_MALFORMED")
        status, raw = out
        if 300 <= status < 400:
            raise MainnetResponseError("REDIRECT_REFUSED", f"HTTP_{status}")
        if accept_below_500 and 200 <= status < 500:
            try:
                return status, parse_json_strict(raw) if raw else None
            except MainnetHttpError:
                return status, None
        if not 200 <= status < 300:
            raise MainnetResponseError(f"HTTP_{status}")
        return status, parse_json_strict(raw)

    def _get(self, url: str) -> Any:
        return self._call("GET", url)[1]

    def _post(self, url: str, payload: Any) -> Any:
        return self._call("POST", url, payload)[1]

    def _timed_get(self, url: str) -> Tuple[Any, int]:
        """(answer, local midpoint ms). Skew = venue clock - local midpoint: two labelled clocks, never mixed into one."""
        before = int(self._clock())
        doc = self._get(url)
        after = int(self._clock())
        return doc, (before + after) // 2

    # ---- venue groups
    def probe_hyperliquid(self) -> VenueProbeResult:
        specs: Dict[str, Any] = {}
        errors: List[str] = []
        try:
            native = hl_markets_from_meta(self._post(HL_INFO_URL, {"type": "meta"}))
            specs["perp"] = {s: {"asset": m.asset, "sz_decimals": m.sz_decimals} for s, m in sorted(native.items())}
        except Exception as exc:
            errors.append(_code("HL_META", exc))
        try:
            dexes = self._post(HL_INFO_URL, {"type": "perpDexs"})
            if not isinstance(dexes, list):
                raise MainnetResponseError("PERP_DEXS_MALFORMED")
            idx = next((i for i, d in enumerate(dexes) if isinstance(d, Mapping) and d.get("name") == self.hip3_dex), None)
            if not idx:
                raise MainnetResponseError("HIP3_DEX_NOT_FOUND", self.hip3_dex)
            specs["hip3_dex_index"] = {self.hip3_dex: idx}
            builder = hl_markets_from_meta(self._post(HL_INFO_URL, {"type": "meta", "dex": self.hip3_dex}), dex=self.hip3_dex,
                                           dex_index=idx)
            specs["hip3_perp"] = {s: {"asset": m.asset, "sz_decimals": m.sz_decimals} for s, m in sorted(builder.items())}
        except Exception as exc:
            errors.append(_code("HL_PERP_DEXS", exc))
        return _venue_result("hyperliquid", specs, None, errors, ("HL_NO_PUBLIC_TIME_ENDPOINT_SKEW_NOT_MEASURED",))

    @staticmethod
    def _binance_row(row: Mapping[str, Any], spot: bool) -> Dict[str, Any]:
        filters = {f.get("filterType"): f for f in row.get("filters") or () if isinstance(f, Mapping)}
        price, lot = filters.get("PRICE_FILTER"), filters.get("LOT_SIZE")
        if not isinstance(price, Mapping) or not isinstance(lot, Mapping):
            raise MainnetResponseError("BINANCE_FILTERS_MISSING", str(row.get("symbol"))[:24])
        if spot:
            notional = (filters.get("NOTIONAL") or {}).get("minNotional", (filters.get("MIN_NOTIONAL") or {}).get("minNotional"))
        else:
            notional = (filters.get("MIN_NOTIONAL") or {}).get("notional")
        return {"status": str(row.get("status", ""))[:24], "tick_size": _dec(price.get("tickSize"), "tickSize", positive=True),
                "step_size": _dec(lot.get("stepSize"), "stepSize", positive=True), "min_qty": _dec(lot.get("minQty"), "minQty"),
                "min_notional": _dec(notional, "minNotional", allow_empty=True)}

    def probe_binance(self) -> VenueProbeResult:
        specs: Dict[str, Any] = {}
        errors: List[str] = []
        skew: Optional[int] = None
        for key, url, spot in (("usdm_perp", f"{BINANCE_FAPI_URL}/fapi/v1/exchangeInfo", False),
                               ("spot", f"{BINANCE_SPOT_URL}/api/v3/exchangeInfo?" + urlencode(
                                   {"symbols": json.dumps(list(self.binance_symbols), separators=(",", ":"))}), True)):
            try:
                doc = self._get(url)
                rows = {r.get("symbol"): r for r in (doc.get("symbols") if isinstance(doc, Mapping) else None) or ()
                        if isinstance(r, Mapping)}
                specs[key] = {}
                for sym in self.binance_symbols:
                    if sym not in rows:
                        errors.append(f"BINANCE_{key.upper()}_SYMBOL_MISSING:{sym}")
                        continue
                    specs[key][sym] = self._binance_row(rows[sym], spot)
            except Exception as exc:
                errors.append(_code(f"BINANCE_{key.upper()}", exc))
        try:
            doc, mid = self._timed_get(f"{BINANCE_FAPI_URL}/fapi/v1/time")
            skew = _ms(doc.get("serverTime") if isinstance(doc, Mapping) else None, "serverTime") - mid
        except Exception as exc:
            errors.append(_code("BINANCE_TIME", exc))
        return _venue_result("binance", specs, skew, errors, ())

    def probe_bybit(self) -> VenueProbeResult:
        specs: Dict[str, Any] = {"linear_perp": {}, "spot": {}}
        errors: List[str] = []
        skew: Optional[int] = None
        for category, key in (("linear", "linear_perp"), ("spot", "spot")):
            for sym in self.bybit_symbols:
                try:
                    doc = self._get(f"{BYBIT_URL}/v5/market/instruments-info?" + urlencode({"category": category, "symbol": sym}))
                    if not isinstance(doc, Mapping) or doc.get("retCode") != 0 or not isinstance(doc.get("result"), Mapping):
                        raise MainnetResponseError("BYBIT_RET_CODE", str(doc.get("retCode") if isinstance(doc, Mapping) else "?"))
                    row = next((r for r in doc["result"].get("list") or () if isinstance(r, Mapping) and r.get("symbol") == sym),
                               None)
                    if row is None:
                        raise MainnetResponseError("BYBIT_SYMBOL_MISSING", sym)
                    pf, lf = row.get("priceFilter") or {}, row.get("lotSizeFilter") or {}
                    step = lf.get("qtyStep") if category == "linear" else lf.get("basePrecision")
                    specs[key][sym] = {"status": str(row.get("status", ""))[:24],
                                       "tick_size": _dec(pf.get("tickSize"), "tickSize", positive=True),
                                       "qty_step": _dec(step, "qtyStep", positive=True),
                                       "min_qty": _dec(lf.get("minOrderQty"), "minOrderQty"),
                                       "min_notional": _dec(lf.get("minNotionalValue", lf.get("minOrderAmt")), "minNotional",
                                                            allow_empty=True)}
                except Exception as exc:
                    errors.append(_code(f"BYBIT_{key.upper()}:{sym}", exc))
        try:
            doc, mid = self._timed_get(f"{BYBIT_URL}/v5/market/time")
            res = doc.get("result") if isinstance(doc, Mapping) else None
            nano = res.get("timeNano") if isinstance(res, Mapping) else None
            server = _ms(nano, "timeNano") // 1_000_000 if nano is not None else _ms(doc.get("time"), "time")
            skew = server - mid
        except Exception as exc:
            errors.append(_code("BYBIT_TIME", exc))
        return _venue_result("bybit", specs, skew, errors, ())

    def probe_okx(self) -> VenueProbeResult:
        specs: Dict[str, Any] = {"swap": {}, "spot": {}}
        errors: List[str] = []
        skew: Optional[int] = None
        for inst_type, ids, key in (("SWAP", self.okx_swap_inst_ids, "swap"), ("SPOT", self.okx_spot_inst_ids, "spot")):
            for inst in ids:
                try:
                    doc = self._get(f"{OKX_URL}/api/v5/public/instruments?" + urlencode({"instType": inst_type, "instId": inst}))
                    if not isinstance(doc, Mapping) or doc.get("code") != "0" or not isinstance(doc.get("data"), list):
                        raise MainnetResponseError("OKX_CODE", str(doc.get("code") if isinstance(doc, Mapping) else "?")[:12])
                    row = next((r for r in doc["data"] if isinstance(r, Mapping) and r.get("instId") == inst), None)
                    if row is None:
                        raise MainnetResponseError("OKX_INSTRUMENT_MISSING", inst)
                    specs[key][inst] = {"state": str(row.get("state", ""))[:16],
                                        "tick_size": _dec(row.get("tickSz"), "tickSz", positive=True),
                                        "lot_size": _dec(row.get("lotSz"), "lotSz", positive=True),
                                        "min_size": _dec(row.get("minSz"), "minSz"),
                                        "ct_val": _dec(row.get("ctVal"), "ctVal", allow_empty=True),
                                        "ct_val_ccy": str(row.get("ctValCcy", ""))[:12]}
                except Exception as exc:
                    errors.append(_code(f"OKX_{key.upper()}:{inst}", exc))
        try:
            doc, mid = self._timed_get(f"{OKX_URL}/api/v5/public/time")
            data = doc.get("data") if isinstance(doc, Mapping) else None
            ts = data[0].get("ts") if isinstance(data, list) and data and isinstance(data[0], Mapping) else None
            skew = _ms(ts, "ts") - mid
        except Exception as exc:
            errors.append(_code("OKX_TIME", exc))
        return _venue_result("okx", specs, skew, errors, ())

    @staticmethod
    def _deribit_result(doc: Any) -> Any:
        if not isinstance(doc, Mapping) or "result" not in doc:
            raise MainnetResponseError("DERIBIT_RESPONSE_MALFORMED")
        if doc.get("testnet") is True:                                  # the venue itself says this is not mainnet
            raise TestnetRejectedError("DERIBIT_ANSWER_SAYS_TESTNET")
        return doc["result"]

    def probe_deribit(self) -> VenueProbeResult:
        specs: Dict[str, Any] = {}
        errors: List[str] = []
        skew: Optional[int] = None
        for cur in self.deribit_currencies:
            try:
                rows = self._deribit_result(self._get(f"{DERIBIT_API_URL}/public/get_instruments?" + urlencode(
                    {"currency": cur, "kind": "option", "expired": "false"})))
                if not isinstance(rows, list) or not rows:
                    raise MainnetResponseError("DERIBIT_NO_INSTRUMENTS", cur)
                seen = {}
                for rec in rows:
                    sp = deribit_spec_from_instrument(rec)
                    seen[(sp.currency, sp.contract_step, sp.min_amount, sp.tick_size, sp.tick_size_steps)] = sp
                if len(seen) != 1:
                    raise MainnetResponseError("DERIBIT_SPEC_NOT_UNIFORM", cur)
                sp = next(iter(seen.values()))
                if sp.currency != cur:
                    raise MainnetResponseError("DERIBIT_CURRENCY_MISMATCH", cur)
                table = DERIBIT_OPTION_SPECS.get(cur)
                specs[cur] = {"contract_step": sp.contract_step, "min_amount": sp.min_amount, "tick_size": sp.tick_size,
                              "tick_size_steps": [[a, t] for a, t in sp.tick_size_steps], "instruments": len(rows),
                              "matches_transport_table": table == sp}
                if table != sp:
                    errors.append(f"DERIBIT_TRANSPORT_TABLE_MISMATCH:{cur}")
            except Exception as exc:
                errors.append(_code(f"DERIBIT_{cur}", exc))
        try:
            doc, mid = self._timed_get(f"{DERIBIT_API_URL}/public/get_time")
            skew = _ms(self._deribit_result(doc), "get_time") - mid
        except Exception as exc:
            errors.append(_code("DERIBIT_TIME", exc))
        return _venue_result("deribit", specs, skew, errors, ())

    def probe_prediction_markets(self) -> VenueProbeResult:
        specs: Dict[str, Any] = {"polymarket": {}, "kalshi": {}}
        errors: List[str] = []
        notes: List[str] = ["COUNSEL_ELIGIBILITY_REQUIRED_BEFORE_ANY_ORDER"]
        if not self.polymarket_token_ids:
            errors.append("POLYMARKET_TOKEN_IDS_REQUIRED")
        for tid in self.polymarket_token_ids:
            try:
                q = urlencode({"token_id": tid})
                tick_doc = self._get(f"{POLYMARKET_CLOB_URL}/tick-size?{q}")
                neg_doc = self._get(f"{POLYMARKET_CLOB_URL}/neg-risk?{q}")
                fee_doc = self._get(f"{POLYMARKET_CLOB_URL}/fee-rate?{q}")
                tick = _dec(tick_doc.get("minimum_tick_size") if isinstance(tick_doc, Mapping) else None, "minimum_tick_size",
                            positive=True)
                neg = neg_doc.get("neg_risk") if isinstance(neg_doc, Mapping) else None
                fee = fee_doc.get("base_fee") if isinstance(fee_doc, Mapping) else None
                if not isinstance(neg, bool):
                    raise MainnetResponseError("POLYMARKET_NEG_RISK_MALFORMED")
                if isinstance(fee, bool) or not isinstance(fee, int) or fee < 0:
                    raise MainnetResponseError("POLYMARKET_FEE_RATE_MALFORMED")
                specs["polymarket"][tid] = {"tick_size": tick, "tick_supported_by_transport": tick in POLY_TICK_SIZES,
                                            "neg_risk": neg, "fee_rate_bps": fee}
                if tick not in POLY_TICK_SIZES:                       # the transport could not price this market: fail closed
                    errors.append(f"POLYMARKET_TICK_NOT_SUPPORTED_BY_TRANSPORT:{tid[:12]}")
            except Exception as exc:
                errors.append(_code(f"POLYMARKET:{tid[:12]}", exc))
        try:
            doc = self._get(f"{KALSHI_API_URL}/markets?" + urlencode({"limit": self.kalshi_market_limit, "status": "open"}))
            markets = doc.get("markets") if isinstance(doc, Mapping) else None
            if not isinstance(markets, list):
                raise MainnetResponseError("KALSHI_MARKETS_MALFORMED")
            tickers, ticks = [], set()
            for m in markets:
                if not isinstance(m, Mapping) or not isinstance(m.get("ticker"), str) or not _KALSHI_TICKER_RE.fullmatch(m["ticker"]):
                    raise MainnetResponseError("KALSHI_MARKET_MALFORMED")
                tickers.append(m["ticker"])
                tick = m.get("tick_size")
                if isinstance(tick, int) and not isinstance(tick, bool):
                    ticks.add(tick)
            specs["kalshi"] = {"open_markets_sampled": len(markets), "tick_sizes_cents": sorted(ticks), "sample_tickers": tickers[:5]}
        except Exception as exc:
            errors.append(_code("KALSHI_MARKETS", exc))
        return _venue_result("prediction_markets", specs, None, errors, notes)

    def probe_onchain_relays(self) -> VenueProbeResult:
        specs: Dict[str, Any] = {}
        errors: List[str] = []
        notes: List[str] = ["READ_ONLY_NO_BUNDLE_BUILT_OR_SENT", "PUBLIC_MEMPOOL_REFUSED"]
        for url, host in self.relay_urls:
            kind = MAINNET_HOSTS.get(host, "owner_rpc")
            try:
                if kind == "jito":
                    res = self._post(url, {"jsonrpc": "2.0", "id": 1, "method": "getTipAccounts", "params": []})
                    tips = res.get("result") if isinstance(res, Mapping) else None
                    if not isinstance(tips, list) or not tips or not all(isinstance(t, str) and _B58_RE.fullmatch(t) for t in tips):
                        raise MainnetResponseError("JITO_TIP_ACCOUNTS_MALFORMED")
                    specs[host] = {"kind": "jito_block_engine", "live": True, "tip_accounts": len(tips)}
                elif kind == "flashbots":
                    status, _doc = self._call("POST", url, {"jsonrpc": "2.0", "id": 1,
                                                            "method": "flashbots_getFeeRefundTotalsByRecipient",
                                                            "params": ["0x" + "0" * 40]}, accept_below_500=True)
                    specs[host] = {"kind": "flashbots_relay", "live": True, "http_status": status}
                    notes.append("FLASHBOTS_LIVENESS_ONLY_CONFIRM_METHOD_SUPPORT")
                else:
                    res = self._post(url, {"jsonrpc": "2.0", "id": 1, "method": "eth_chainId", "params": []})
                    raw = res.get("result") if isinstance(res, Mapping) else None
                    if not isinstance(raw, str) or not re.fullmatch(r"0x[0-9a-fA-F]{1,16}", raw):
                        raise MainnetResponseError("CHAIN_ID_MALFORMED")
                    chain_id = int(raw, 16)
                    if chain_id in TESTNET_CHAIN_IDS:
                        raise TestnetRejectedError("TESTNET_CHAIN_ID_REFUSED", str(chain_id))
                    if chain_id not in MAINNET_EVM_CHAIN_IDS:
                        raise TestnetRejectedError("CHAIN_ID_NOT_ON_MAINNET_ALLOWLIST", str(chain_id))
                    specs[host] = {"kind": "owner_rpc", "live": True, "chain_id": chain_id}
            except Exception as exc:
                errors.append(_code(f"RELAY:{host}", exc))
        return _venue_result("onchain_relays", specs, None, errors, notes)

    def probe_all(self) -> MainnetProbeReport:
        runners = {"hyperliquid": self.probe_hyperliquid, "binance": self.probe_binance, "bybit": self.probe_bybit,
                   "okx": self.probe_okx, "deribit": self.probe_deribit, "prediction_markets": self.probe_prediction_markets,
                   "onchain_relays": self.probe_onchain_relays}
        venues: Dict[str, VenueProbeResult] = {}
        for name in VENUE_GROUPS:
            try:
                venues[name] = runners[name]()
            except Exception as exc:                                   # pragma: no cover - every probe catches its own errors
                venues[name] = _venue_result(name, {}, None, [_code("PROBE_CRASHED", exc)], ())
        ok = all(v.ok for v in venues.values())
        digest = _sha256({"module": MODULE_ID, "ok": ok, "network_allowed": self.network_allowed,
                          "venues": {k: v.sha256 for k, v in venues.items()}})
        return MainnetProbeReport(venues, ok, self.network_allowed, digest)


__all__ = [
    "LIVE_ORDER_CAPABLE", "STRICT_MAINNET_ONLY", "TESTNET_ALLOWED", "MAINNET_HOSTS", "MAINNET_HOST_ALLOWLIST", "MAINNET_HOST_PATHS", "TESTNET_MARKERS",
    "KNOWN_TESTNET_HOSTS", "TESTNET_CHAIN_IDS", "MAINNET_EVM_CHAIN_IDS", "MainnetHttpError", "MainnetNetworkBlocked", "TestnetRejectedError",
    "MainnetUrlRefused", "MainnetResponseError", "scrub_text", "testnet_marker", "is_testnet_url", "validate_owner_mainnet_host",
    "check_mainnet_url", "parse_json_strict", "canonical_json", "HttpResult", "StrictMainnetHttpClient", "VENUE_GROUPS",
    "VenueProbeResult", "MainnetProbeReport", "MainnetSpecProbe",
]
