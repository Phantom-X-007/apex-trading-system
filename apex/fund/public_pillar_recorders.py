"""APEX Wave 50-5 (Pure Lane A): Zero-Key Public Pillar Recorders (P04, P07, P10, P11, P15).

Read-only, zero-credential public market & alt-data recorders with deterministic offline fallback
for the five operational pillar upgrades:

  - **P04 (Deribit Options & Skew Surface):** Public `get_book_summary_by_currency` and
    `get_volatility_index_data` (BTC & ETH) -> ATM term structure, 25d skew proxy, DVOL index,
    and cheapest liquid OTM put wing.
  - **P07 (Hyperliquid L2 Depth Snapshot):** Public `POST /info` (`type="l2Book"`) for core liquid
    perps -> top-of-book spread, 50bp/1% notional depth, top-5 imbalance, and depth skew.
  - **P10 (DeFiLlama / Pendle PT-YT / HLP / Aave Net-Yield):** Public DeFiLlama yield pools,
    Pendle active PT/YT markets (Ethereum & Arbitrum), and Hyperliquid HLP vault APR -> measured
    yields net of explicit protocol risk haircuts.
  - **P11 (Weather & Prediction Resolution Journal):** Public Open-Meteo ensemble forecasts,
    Polymarket Gamma markets, and Kalshi binary markets -> tracks markets through official
    resolution and computes exact ``Decimal`` Brier score, Brier Skill Score, and 5-bin ECE.
  - **P15 (HL Peg + Upbit Kimchi Episode Archive):** Public DeFiLlama stablecoin pegs,
    Hyperliquid `metaAndAssetCtxs`, Upbit KRW-BTC/KRW-USDT tickers, and Coinbase/Binance BTC-USD
    reference -> continuous episode archive & 3-rung depeg ladder scorer. Explicit compliance
    boundary: onshore KRW kimchi rail is strictly advisory (owner & legal counsel decision).

Constitutional & Zero-Trust Invariants:
  - ``PAPER_SHADOW_ONLY = True``, ``LIVE_ORDER_CAPABLE = False``, ``READ_ONLY_PUBLIC_DATA = True``.
  - ``allow_network: bool = False`` by default: offline CI NEVER makes network calls.
  - Zero ``apex.live`` imports, zero API keys/secrets/signing libraries, zero redirects.
  - Strict HTTPS-only exact host allowlist + DNS public-IP SSRF validation + bounded timeouts
    ``[1.0s, 30.0s]`` + hard response byte cap (25 MiB) + strict JSON decoding rejecting NaN/Inf.
  - Exact ``decimal.Decimal`` wire strings (zero raw floats), viewer-safe (no URLs, no raw ``0x``
    addresses, no secrets, no host paths), canonical SHA-256 dual-sealed
    (``snapshot_sha256 == content_sha256``).
"""
from __future__ import annotations

import gzip
import hashlib
import hmac
import http.client
import ipaddress
import json
import re
import socket
import time
import urllib.error
import urllib.request
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from decimal import (
    ROUND_HALF_EVEN,
    Context,
    Decimal,
    DivisionByZero,
    InvalidOperation,
    Overflow,
    localcontext,
)
from typing import Any
from urllib.parse import urlencode, urlsplit

# ---------------------------------------------------------------------------
# Constitutional safety flags & schema constants
# ---------------------------------------------------------------------------
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
READ_ONLY_PUBLIC_DATA: bool = True
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
PROMOTION_CLAIM: str = "NONE"
WAVE: str = "50-5"

DEFAULT_NOW_MS: int = 1_796_169_600_000  # 2026-12-02T00:00:00Z
MIN_TIMEOUT_S: Decimal = Decimal("1.0")
MAX_TIMEOUT_S: Decimal = Decimal("30.0")
DEFAULT_TIMEOUT_S: Decimal = Decimal("8.0")
MAX_RESPONSE_BYTES: int = 25 * 1024 * 1024
MAX_URL_LENGTH: int = 2048
_USER_AGENT: str = "APEX-Wave50-PublicRecorders/1.0 (read-only)"

ORIGIN_LIVE_PUBLIC: str = "LIVE_PUBLIC_API"
ORIGIN_PARTIAL_LIVE: str = "PARTIAL_LIVE_PUBLIC_API"
ORIGIN_OFFLINE_FALLBACK: str = "OFFLINE_DETERMINISTIC_FALLBACK"
ORIGIN_OFFLINE_AFTER_ERROR: str = "OFFLINE_FALLBACK_AFTER_NETWORK_ERROR"

# Exact Decimal context (fail closed on NaN/Inf/div-by-zero)
_DEC_CTX = Context(
    prec=38,
    rounding=ROUND_HALF_EVEN,
    Emax=999_999,
    Emin=-999_999,
    traps=[InvalidOperation, DivisionByZero, Overflow],
)
_ZERO = Decimal("0")
_ONE = Decimal("1")
_HUNDRED = Decimal("100")
_BPS = Decimal("10000")
_DAY_MS = Decimal("86400000")
_Q2 = Decimal("0.01")
_Q4 = Decimal("0.0001")
_Q6 = Decimal("0.000001")
_Q8 = Decimal("0.00000001")

# ---------------------------------------------------------------------------
# Public read-only HTTPS endpoint catalog (zero credentials)
# ---------------------------------------------------------------------------
DERIBIT_BOOK_SUMMARY_URL: str = "https://www.deribit.com/api/v2/public/get_book_summary_by_currency"
DERIBIT_VOL_INDEX_URL: str = "https://www.deribit.com/api/v2/public/get_volatility_index_data"
HL_INFO_URL: str = "https://api.hyperliquid.xyz/info"
DEFILLAMA_YIELDS_URL: str = "https://yields.llama.fi/pools"
DEFILLAMA_STABLECOINS_URL: str = "https://stablecoins.llama.fi/stablecoins"
PENDLE_ACTIVE_ETH_URL: str = "https://api-v2.pendle.finance/core/v1/1/markets/active"
PENDLE_ACTIVE_ARB_URL: str = "https://api-v2.pendle.finance/core/v1/42161/markets/active"
OPEN_METEO_ENSEMBLE_URL: str = "https://ensemble-api.open-meteo.com/v1/ensemble"
POLYMARKET_GAMMA_MARKETS_URL: str = "https://gamma-api.polymarket.com/markets"
KALSHI_MARKETS_URL: str = "https://api.elections.kalshi.com/trade-api/v2/markets"
UPBIT_TICKER_URL: str = "https://api.upbit.com/v1/ticker"
COINBASE_BTC_USD_URL: str = "https://api.coinbase.com/v2/prices/BTC-USD/spot"
BINANCE_SPOT_TICKER_URL: str = "https://api.binance.com/api/v3/ticker/price"

# Public HLP vault address used ONLY in read-only HL POST body (never emitted raw in snapshots)
_HLP_VAULT_ADDRESS: str = "0xdfc24b077bc1425ad1dea75bcb6f8158e10df303"
HLP_VAULT_REF_SHA256: str = hashlib.sha256(_HLP_VAULT_ADDRESS.encode("ascii")).hexdigest()

PUBLIC_RECORDER_HOST_ALLOWLIST: frozenset[str] = frozenset({
    "www.deribit.com",
    "api.hyperliquid.xyz",
    "yields.llama.fi",
    "stablecoins.llama.fi",
    "api-v2.pendle.finance",
    "ensemble-api.open-meteo.com",
    "gamma-api.polymarket.com",
    "api.elections.kalshi.com",
    "api.upbit.com",
    "api.coinbase.com",
    "api.binance.com",
})

ALLOWED_HL_POST_TYPES: frozenset[str] = frozenset({"l2Book", "metaAndAssetCtxs", "vaultDetails"})

_DERIBIT_OPT_RE = re.compile(
    r"^(?P<cur>[A-Z0-9_]{2,14})-(?P<day>[0-9]{1,2})(?P<mon>[A-Z]{3})(?P<yy>[0-9]{2})"
    r"-(?P<strike>[0-9]{1,12}(?:d[0-9]{1,12})?)-(?P<cp>[CP])$"
)
_MONTHS: Mapping[str, int] = {
    m: idx
    for idx, m in enumerate(
        ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"),
        start=1,
    )
}
_SAFE_IDENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/\- ]{0,79}$")

# Viewer-safety patterns (fail-closed)
_URL_RE = re.compile(r"""(?:https?|wss?|ftp)://[^\s<>"'`\\)\]}]+""", re.IGNORECASE)
_HEX64_RE = re.compile(r"\b0x[0-9a-fA-F]{64}\b")
_EVM_ADDR_RE = re.compile(r"\b0x[0-9a-fA-F]{40}\b")
_PEM_RE = re.compile(r"-----BEGIN\s+[A-Z0-9 ]*PRIVATE KEY-----")
_BEARER_RE = re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{12,}", re.IGNORECASE)
_API_TOKEN_RE = re.compile(
    r"(?:\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,}\b|\bgh[pousr]_[A-Za-z0-9]{16,}\b|\bAKIA[0-9A-Z]{16}\b)"
)
_WIN_PATH_RE = re.compile(r"""(?<![A-Za-z0-9_])[A-Za-z]:(?:\\\\|\\|/)[^\s"'<>|]+""")
_UNC_PATH_RE = re.compile(r"""(?<![A-Za-z0-9_])\\\\[A-Za-z0-9._-]+\\[^\s"'<>|]+""")
_UNIX_PATH_RE = re.compile(r"""(?<![A-Za-z0-9_/])/(?:Users|home|root|var|tmp|etc|opt|srv|mnt)/[^\s"'<>|]+""")

# Protocol risk haircuts (bps, fixed research schedule)
PROTOCOL_HAIRCUT_BPS: Mapping[str, Decimal] = {
    "aave-v3": Decimal("50"),
    "sky-lending": Decimal("100"),
    "morpho": Decimal("125"),
    "pendle": Decimal("200"),
    "ethena-usde": Decimal("250"),
    "hyperliquid_hlp_vault": Decimal("350"),
}

_MIN_POOL_TVL_USD: Decimal = Decimal("5000000")
_PENDLE_STABLE_ASSETS: frozenset[str] = frozenset({
    "USDC", "USDT", "DAI", "USDE", "SUSDE", "USDS", "SUSDS", "SDAI", "WETH", "STETH", "WSTETH", "WEETH",
})
_TRACKED_STABLECOINS: Mapping[str, str] = {
    "USDC": "2",
    "USDT": "1",
    "USDe": "146",
    "USDS": "209",
    "DAI": "5",
    "FDUSD": "119",
}
_DEFAULT_L2_COINS: tuple[str, ...] = ("BTC", "ETH", "SOL", "HYPE")

# Depeg ladder rungs (bps abs deviation from $1.0000)
DEPEG_RUNG_WATCH_BP: Decimal = Decimal("25")
DEPEG_RUNG_TRANCHE_1_BP: Decimal = Decimal("75")
DEPEG_RUNG_TRANCHE_2_BP: Decimal = Decimal("150")
DEPEG_RUNG_CRISIS_VETO_BP: Decimal = Decimal("500")
KIMCHI_ADVISORY_ALERT_BP: Decimal = Decimal("200")

P15_COMPLIANCE_BOUNDARY: str = "ADVISORY_ONLY_OWNER_AND_COUNSEL_DECISION"
P15_COMPLIANCE_NOTE: str = (
    "Onshore KRW kimchi rail is strictly advisory and requires an explicit owner and qualified "
    "legal/FX counsel decision (Korean KYC/AML and FX remittance controls apply); zero automated execution."
)

# Transport signature: (url, method, params, json_body, timeout_s) -> parsed JSON object or raw bytes/str
PublicTransportFn = Callable[
    [str, str, Mapping[str, Any] | None, Mapping[str, Any] | None, float],
    Any,
]


class PublicRecorderError(ValueError):
    """Fail-closed validation, SSRF, schema, or numeric error in public pillar recorders."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


# ---------------------------------------------------------------------------
# Exact Decimal, canonical JSON, viewer safety & dual-seal helpers
# ---------------------------------------------------------------------------
def _dec(value: Any, *, field: str = "value", allow_negative: bool = True, allow_zero: bool = True) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise PublicRecorderError("INVALID_DECIMAL", f"{field} cannot be bool/None")
    if isinstance(value, Decimal):
        d = value
    else:
        try:
            d = Decimal(str(value).strip())
        except (InvalidOperation, ValueError) as exc:
            raise PublicRecorderError("INVALID_DECIMAL", f"{field} not a valid decimal") from exc
    if not d.is_finite():
        raise PublicRecorderError("NON_FINITE_DECIMAL", f"{field} must be finite")
    if not allow_negative and d < _ZERO:
        raise PublicRecorderError("NEGATIVE_DECIMAL", f"{field} must be >= 0")
    if not allow_zero and d == _ZERO:
        raise PublicRecorderError("ZERO_DECIMAL", f"{field} must be non-zero")
    return d


def _q(value: Decimal, quantum: Decimal = _Q4) -> Decimal:
    if not value.is_finite():
        raise PublicRecorderError("NON_FINITE_DECIMAL", "Cannot quantize non-finite Decimal")
    return value.quantize(quantum, rounding=ROUND_HALF_EVEN)


def dec_str(value: Decimal, quantum: Decimal = _Q4) -> str:
    quantized = _q(value, quantum)
    text = format(quantized, "f")
    if text.lstrip("-").strip("0.") == "":
        zero_fmt = format(_ZERO.quantize(quantum), "f")
        return zero_fmt
    return text


def _normalize_now_ms(now_ms: int | None) -> int:
    if now_ms is None:
        return int(time.time() * 1000)
    if isinstance(now_ms, bool) or not isinstance(now_ms, int) or now_ms < 0:
        raise PublicRecorderError("INVALID_CLOCK", "now_ms must be a non-negative integer")
    return now_ms


def _iso_utc(ms: int) -> str:
    return datetime.fromtimestamp(ms // 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _to_wire_no_float(obj: Any) -> Any:
    if obj is None or isinstance(obj, (bool, str)):
        return obj
    if isinstance(obj, int):
        return obj
    if isinstance(obj, Decimal):
        return dec_str(obj, _Q6)
    if isinstance(obj, float):
        raise PublicRecorderError("RAW_FLOAT_FORBIDDEN", "Raw float forbidden in wire JSON")
    if isinstance(obj, Mapping):
        return {str(k): _to_wire_no_float(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_to_wire_no_float(x) for x in obj]
    raise PublicRecorderError("UNSUPPORTED_WIRE_TYPE", f"Unsupported type: {type(obj).__name__}")


def has_raw_float(obj: Any) -> bool:
    if isinstance(obj, float):
        return True
    if isinstance(obj, Mapping):
        return any(has_raw_float(v) for v in obj.values())
    if isinstance(obj, (list, tuple)):
        return any(has_raw_float(v) for v in obj)
    return False


def canonical_json(obj: Any) -> str:
    return json.dumps(
        _to_wire_no_float(obj),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    )


def compute_canonical_sha256(payload: Mapping[str, Any]) -> str:
    body = {k: v for k, v in payload.items() if k not in ("snapshot_sha256", "content_sha256")}
    return hashlib.sha256(canonical_json(body).encode("utf-8")).hexdigest()


def assert_viewer_safe(payload: Mapping[str, Any]) -> None:
    raw = canonical_json(payload)
    if _URL_RE.search(raw):
        raise PublicRecorderError("VIEWER_SAFETY_URL", "External URL detected in snapshot")
    if _HEX64_RE.search(raw) or _EVM_ADDR_RE.search(raw):
        raise PublicRecorderError("VIEWER_SAFETY_HEX", "Raw 0x address or hex64 literal detected in snapshot")
    if _PEM_RE.search(raw) or _API_TOKEN_RE.search(raw) or _BEARER_RE.search(raw):
        raise PublicRecorderError("VIEWER_SAFETY_SECRET", "Credential pattern detected in snapshot")
    if _WIN_PATH_RE.search(raw) or _UNC_PATH_RE.search(raw) or _UNIX_PATH_RE.search(raw):
        raise PublicRecorderError("VIEWER_SAFETY_PATH", "OS host path detected in snapshot")


def seal_recorder_payload(body: Mapping[str, Any]) -> dict[str, Any]:
    """Attach canonical dual SHA-256 seal (`snapshot_sha256 == content_sha256`) and assert viewer safety."""
    clean = json.loads(canonical_json(body))
    assert_viewer_safe(clean)
    digest = compute_canonical_sha256(clean)
    clean["content_sha256"] = digest
    clean["snapshot_sha256"] = digest
    return clean


def verify_recorder_payload(payload: Any, *, expected_schema: str | None = None) -> bool:
    """Fail-closed constant-time verification of a dual-sealed recorder snapshot."""
    try:
        if not isinstance(payload, Mapping):
            return False
        if expected_schema is not None and payload.get("schema") != expected_schema:
            return False
        if (
            payload.get("paper_shadow_only") is not True
            or payload.get("live_order_capable") is not False
            or payload.get("read_only_public_data") is not True
            or payload.get("execution_mode") != EXECUTION_MODE
        ):
            return False
        if has_raw_float(payload):
            return False
        snap = payload.get("snapshot_sha256")
        cont = payload.get("content_sha256")
        if not (isinstance(snap, str) and len(snap) == 64 and isinstance(cont, str) and len(cont) == 64):
            return False
        if not hmac.compare_digest(snap, cont):
            return False
        expected = compute_canonical_sha256(payload)
        if not hmac.compare_digest(snap, expected):
            return False
        assert_viewer_safe(payload)
        return True
    except Exception:  # noqa: BLE001
        return False


def _safe_ident(value: Any, fallback: str = "UNKNOWN") -> str:
    if not isinstance(value, str):
        return fallback
    s = value.strip()[:79]
    if not s or not _SAFE_IDENT_RE.fullmatch(s):
        return fallback
    if _URL_RE.search(s) or _EVM_ADDR_RE.search(s) or _HEX64_RE.search(s):
        return fallback
    return s


# ---------------------------------------------------------------------------
# Strict zero-key HTTPS transport (SSRF-hardened, no redirects, bounded)
# ---------------------------------------------------------------------------
class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        raise urllib.error.HTTPError(req.full_url, code, "Redirects refused for SSRF safety", headers, fp)


def validate_timeout_s(timeout_s: Decimal | int | float | str) -> float:
    if isinstance(timeout_s, bool):
        raise PublicRecorderError("INVALID_TIMEOUT", "timeout_s cannot be bool")
    d = _dec(timeout_s, field="timeout_s", allow_negative=False, allow_zero=False)
    if d < MIN_TIMEOUT_S or d > MAX_TIMEOUT_S:
        raise PublicRecorderError("TIMEOUT_OUT_OF_BOUNDS", f"timeout_s must be in [{MIN_TIMEOUT_S}, {MAX_TIMEOUT_S}]")
    return float(d)


def validate_public_url(
    url: str,
    *,
    method: str = "GET",
    json_body: Mapping[str, Any] | None = None,
) -> str:
    """Strictly validate public HTTPS endpoint against host allowlist, method policy, and SSRF rules."""
    if not isinstance(url, str) or not url.strip():
        raise PublicRecorderError("INVALID_URL", "URL must be a non-empty string")
    clean = url.strip()
    if len(clean) > MAX_URL_LENGTH or any(ch.isspace() for ch in clean):
        raise PublicRecorderError("INVALID_URL", "URL length or whitespace violation")
    parts = urlsplit(clean)
    if parts.scheme.lower() != "https":
        raise PublicRecorderError("NON_HTTPS_REFUSED", f"Only HTTPS allowed (got {parts.scheme!r})")
    if parts.username is not None or parts.password is not None:
        raise PublicRecorderError("URL_CREDENTIALS_REFUSED", "Credentials in URL forbidden")
    if parts.port is not None and parts.port != 443:
        raise PublicRecorderError("NON_443_PORT_REFUSED", f"Custom port refused: {parts.port}")
    host = (parts.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise PublicRecorderError("MISSING_HOST", "URL missing hostname")
    try:
        ipaddress.ip_address(host)
        raise PublicRecorderError("IP_LITERAL_REFUSED", "Raw IP literal refused")
    except ValueError:
        pass
    if host not in PUBLIC_RECORDER_HOST_ALLOWLIST:
        raise PublicRecorderError("HOST_NOT_ALLOWLISTED", f"Host {host!r} is not allowlisted")
    m = method.strip().upper()
    if m not in {"GET", "POST"}:
        raise PublicRecorderError("METHOD_REFUSED", f"Unsupported HTTP method {method!r}")
    if m == "POST":
        if clean.split("?", 1)[0] != HL_INFO_URL:
            raise PublicRecorderError("POST_ENDPOINT_REFUSED", "POST permitted only on HL read-only /info")
        if not isinstance(json_body, Mapping) or json_body.get("type") not in ALLOWED_HL_POST_TYPES:
            raise PublicRecorderError("HL_POST_TYPE_REFUSED", "Disallowed Hyperliquid /info POST type")
    return clean


def _check_resolved_ip_public(ip_text: str) -> None:
    try:
        ip = ipaddress.ip_address(ip_text)
    except ValueError as exc:
        raise PublicRecorderError("INVALID_RESOLVED_IP", "Unparseable DNS IP") from exc
    if not ip.is_global or ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved:
        raise PublicRecorderError("SSRF_PRIVATE_IP_BLOCKED", "Resolved IP is non-public")


def decode_json_strict(raw: bytes | str) -> Any:
    text = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw)

    def _reject_const(token: str) -> Any:
        raise PublicRecorderError("NON_FINITE_JSON", f"Non-finite JSON constant rejected: {token}")

    try:
        return json.loads(text, parse_float=Decimal, parse_constant=_reject_const)
    except json.JSONDecodeError as exc:
        raise PublicRecorderError("MALFORMED_JSON", f"Invalid JSON response: {exc.msg}") from exc


def default_zero_key_transport(
    url: str,
    method: str = "GET",
    params: Mapping[str, Any] | None = None,
    json_body: Mapping[str, Any] | None = None,
    timeout_s: float = float(DEFAULT_TIMEOUT_S),
) -> Any:
    """Zero-key SSRF-hardened HTTPS transport with no redirects and bounded reads."""
    clean_url = validate_public_url(url, method=method, json_body=json_body)
    tout = validate_timeout_s(timeout_s)
    parts = urlsplit(clean_url)
    host = (parts.hostname or "").lower()

    addresses = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    if not addresses:
        raise PublicRecorderError("DNS_EMPTY", "No DNS records returned")
    for addr in addresses:
        _check_resolved_ip_public(addr[4][0])

    final_url = clean_url
    if params:
        qs = urlencode(params, doseq=True)
        final_url = f"{clean_url}{'&' if '?' in clean_url else '?'}{qs}"
        validate_public_url(final_url, method=method, json_body=json_body)

    headers = {
        "Accept": "application/json",
        "Accept-Encoding": "gzip",
        "User-Agent": _USER_AGENT,
    }
    if host == "api-v2.pendle.finance":
        headers["Origin"] = "https://app.pendle.finance"

    data_bytes: bytes | None = None
    if method.upper() == "POST":
        data_bytes = json.dumps(dict(json_body or {}), separators=(",", ":"), ensure_ascii=True).encode("utf-8")
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(final_url, data=data_bytes, headers=headers, method=method.upper())
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())
    with opener.open(req, timeout=tout) as resp:
        raw = resp.read(MAX_RESPONSE_BYTES + 1)
        if len(raw) > MAX_RESPONSE_BYTES:
            raise PublicRecorderError("RESPONSE_TOO_LARGE", "Upstream response exceeded 25 MiB cap")
        enc = (resp.headers.get("Content-Encoding") or "").strip().lower()
        if enc == "gzip":
            raw = gzip.decompress(raw)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise PublicRecorderError("RESPONSE_TOO_LARGE", "Decompressed response exceeded cap")
        return decode_json_strict(raw)


def _call_public_api(
    *,
    url: str,
    method: str = "GET",
    params: Mapping[str, Any] | None = None,
    json_body: Mapping[str, Any] | None = None,
    timeout_s: float = float(DEFAULT_TIMEOUT_S),
    transport: PublicTransportFn | None = None,
) -> tuple[Any | None, str]:
    """Validate endpoint and invoke transport; returns `(parsed_obj, status_code)` fail-closed."""
    validate_public_url(url, method=method, json_body=json_body)
    tout = validate_timeout_s(timeout_s)
    fn = transport if transport is not None else default_zero_key_transport
    try:
        res = fn(url, method, params, json_body, tout)
        if isinstance(res, (bytes, bytearray, str)):
            res = decode_json_strict(res)
        return res, "OK"
    except urllib.error.HTTPError as exc:
        code = f"HTTP_{exc.code}"
        try:
            exc.close()
        except Exception:  # noqa: BLE001
            pass
        return None, code
    except TimeoutError:
        return None, "TIMEOUT"
    except PublicRecorderError as exc:
        return None, exc.code
    except (OSError, http.client.HTTPException):
        return None, "NETWORK_ERROR"
    except (ValueError, TypeError, ArithmeticError):
        return None, "INVALID_RESPONSE"


def _mean_dec(vals: Sequence[Decimal]) -> Decimal:
    return sum(vals, _ZERO) / Decimal(len(vals))


def _median_dec(vals: Sequence[Decimal]) -> Decimal:
    ordered = sorted(vals)
    n = len(ordered)
    mid = n // 2
    if n % 2 == 1:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / Decimal("2")


# ---------------------------------------------------------------------------
# P04: Zero-Key Deribit Option Chain & Volatility Index (DVOL) Surface Recorder
# ---------------------------------------------------------------------------
def _parse_deribit_expiry_ms(day: str, mon: str, yy: str) -> int:
    month_num = _MONTHS.get(mon.upper())
    if month_num is None:
        raise PublicRecorderError("BAD_EXPIRY", f"Unknown month {mon!r}")
    dt = datetime(2000 + int(yy), month_num, int(day), 8, 0, 0, tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


def parse_deribit_option_surface(
    book_summary_doc: Any,
    vol_index_doc: Any,
    *,
    currency: str,
    now_ms: int,
) -> dict[str, Any]:
    """Pure normalizer for Deribit `get_book_summary_by_currency` + `get_volatility_index_data`."""
    with localcontext(_DEC_CTX):
        if not isinstance(book_summary_doc, Mapping) or not isinstance(book_summary_doc.get("result"), list):
            raise PublicRecorderError("DERIBIT_BAD_SUMMARY", "Missing result list in book summary")
        rows = book_summary_doc["result"]
        if not rows:
            raise PublicRecorderError("DERIBIT_EMPTY_CHAIN", "Empty Deribit option chain")

        spot_samples: list[Decimal] = []
        expiry_quotes: dict[int, list[tuple[Decimal, dict[str, Any]]]] = defaultdict(list)
        wings: list[dict[str, Any]] = []
        valid_count = 0
        total_count = 0

        for raw in rows:
            if not isinstance(raw, Mapping):
                continue
            name = raw.get("instrument_name")
            if not isinstance(name, str):
                continue
            m = _DERIBIT_OPT_RE.fullmatch(name)
            if not m or m["cur"] not in {currency, f"{currency}_USDC"}:
                continue
            total_count += 1
            expiry_ms = _parse_deribit_expiry_ms(m["day"], m["mon"], m["yy"])
            if expiry_ms <= now_ms:
                continue
            strike = _dec(m["strike"].replace("d", "."), field="strike", allow_negative=False, allow_zero=False)
            upx_raw = raw.get("underlying_price") or raw.get("estimated_delivery_price")
            if upx_raw is not None:
                spot_samples.append(_dec(upx_raw, field="underlying_price", allow_negative=False, allow_zero=False))
            bid_raw = raw.get("bid_price")
            ask_raw = raw.get("ask_price")
            iv_raw = raw.get("mark_iv")
            if bid_raw is None or ask_raw is None or iv_raw is None:
                continue
            bid = _dec(bid_raw, field="bid_price", allow_negative=False, allow_zero=True)
            ask = _dec(ask_raw, field="ask_price", allow_negative=False, allow_zero=True)
            mark_iv = _dec(iv_raw, field="mark_iv", allow_negative=False, allow_zero=False)
            if bid <= _ZERO or ask <= _ZERO or bid > ask:
                continue
            valid_count += 1
            ref_spot = (
                _dec(upx_raw, field="underlying_price", allow_negative=False, allow_zero=False)
                if upx_raw is not None
                else strike
            )
            dist = strike / ref_spot - _ONE
            quote_ccy = "USDC" if m["cur"].endswith("_USDC") else currency
            qrow = {
                "instrument": name,
                "expiry_ts_ms": expiry_ms,
                "strike_usd": strike,
                "option_type": m["cp"],
                "mark_iv_pct": mark_iv,
                "bid": bid,
                "ask": ask,
                "quote_currency": quote_ccy,
            }
            expiry_quotes[expiry_ms].append((dist, qrow))
            if m["cp"] == "P" and Decimal("-0.15") <= dist <= Decimal("-0.05"):
                mid_q = (bid + ask) / Decimal("2")
                spread_bps = (ask - bid) / mid_q * _BPS
                if spread_bps <= Decimal("2000"):
                    prem_usd = ask * ref_spot if quote_ccy == currency else ask
                    days = max(Decimal("1"), Decimal(expiry_ms - now_ms) / _DAY_MS)
                    ann_drag_bps = prem_usd / ref_spot * _BPS * Decimal("365") / days
                    wings.append({
                        "instrument": name,
                        "expiry_ts_ms": expiry_ms,
                        "strike_usd": dec_str(strike, _Q2),
                        "mark_iv_pct": dec_str(mark_iv, _Q2),
                        "ask_premium_usd": dec_str(prem_usd, _Q2),
                        "spread_bps": dec_str(spread_bps, _Q2),
                        "annualized_wing_drag_bps": dec_str(ann_drag_bps, _Q2),
                        "_sort_key": (prem_usd, spread_bps, ann_drag_bps, name),
                    })

        if not expiry_quotes:
            raise PublicRecorderError("DERIBIT_NO_VALID_QUOTES", f"No valid two-sided {currency} options")

        spot = _median_dec(spot_samples) if spot_samples else expiry_quotes[min(expiry_quotes)][0][1]["strike_usd"]
        expiries: list[dict[str, Any]] = []
        for exp_ms, qlist in sorted(expiry_quotes.items()):
            nearest = min(abs(d) for d, _ in qlist)
            atm_ivs = [row["mark_iv_pct"] for d, row in qlist if abs(d) == nearest]
            atm_iv = _mean_dec(atm_ivs)
            puts = [row["mark_iv_pct"] for d, row in qlist if Decimal("-0.15") <= d <= Decimal("-0.05") and row["option_type"] == "P"]
            calls = [row["mark_iv_pct"] for d, row in qlist if Decimal("0.05") <= d <= Decimal("0.15") and row["option_type"] == "C"]
            skew = (_median_dec(puts) - _median_dec(calls)) if (puts and calls) else None
            expiries.append({
                "expiry_ts_ms": exp_ms,
                "days_to_expiry": dec_str(Decimal(exp_ms - now_ms) / _DAY_MS, _Q2),
                "atm_iv_pct": dec_str(atm_iv, _Q2),
                "skew_25d_proxy_iv_points": dec_str(skew, _Q2) if skew is not None else None,
                "_atm_dec": atm_iv,
                "_skew_dec": skew,
            })

        front = expiries[0]
        mid_e = expiries[len(expiries) // 2] if len(expiries) >= 3 else None
        back = expiries[-1] if len(expiries) >= 2 else None
        term_slope = (back["_atm_dec"] - front["_atm_dec"]) if back is not None else _ZERO
        skew_vals = [e["_skew_dec"] for e in expiries if e["_skew_dec"] is not None]
        median_skew = _median_dec(skew_vals) if skew_vals else _ZERO

        # Parse DVOL index close from get_volatility_index_data
        dvol_close: Decimal | None = None
        dvol_points = 0
        if isinstance(vol_index_doc, Mapping):
            res_v = vol_index_doc.get("result")
            data_rows = res_v.get("data") if isinstance(res_v, Mapping) else None
            if isinstance(data_rows, list) and data_rows:
                clean_closes: list[Decimal] = []
                for item in data_rows:
                    if isinstance(item, (list, tuple)) and len(item) >= 5:
                        clean_closes.append(_dec(item[4], field="dvol_close", allow_negative=False, allow_zero=False))
                if clean_closes:
                    dvol_close = clean_closes[-1]
                    dvol_points = len(clean_closes)
        if dvol_close is None:
            dvol_close = front["_atm_dec"]

        cheapest_wing = None
        if wings:
            best_w = min(wings, key=lambda w: w["_sort_key"])
            cheapest_wing = {k: v for k, v in best_w.items() if k != "_sort_key"}

        clean_expiries = [{k: v for k, v in e.items() if not k.startswith("_")} for e in expiries]
        return {
            "currency": currency,
            "reference_spot_usd": dec_str(spot, _Q2),
            "instrument_count": total_count,
            "valid_two_sided_count": valid_count,
            "dvol_index_pct": dec_str(dvol_close, _Q2),
            "dvol_bars_recorded": dvol_points,
            "atm_iv_front_pct": front["atm_iv_pct"],
            "atm_iv_mid_pct": mid_e["atm_iv_pct"] if mid_e else None,
            "atm_iv_back_pct": back["atm_iv_pct"] if back else None,
            "term_slope_iv_points": dec_str(term_slope, _Q2),
            "skew_25d_proxy_iv_points": dec_str(median_skew, _Q2),
            "expiries": clean_expiries,
            "cheapest_liquid_otm_put": cheapest_wing,
        }


def _offline_deribit_fixture(currency: str, now_ms: int) -> tuple[dict[str, Any], dict[str, Any]]:
    spot = Decimal("94500") if currency == "BTC" else Decimal("3420")
    exp_specs = (("25DEC26", Decimal("54.2"), Decimal("58.4"), Decimal("52.1")),
                 ("29JAN27", Decimal("56.8"), Decimal("61.5"), Decimal("54.6")),
                 ("26MAR27", Decimal("59.1"), Decimal("64.2"), Decimal("56.9")))
    rows: list[dict[str, Any]] = []
    for tag, atm_iv, put_iv, call_iv in exp_specs:
        k_atm = int(spot)
        k_put = int((spot * Decimal("0.90")).quantize(Decimal("1")))
        k_call = int((spot * Decimal("1.10")).quantize(Decimal("1")))
        rows.extend([
            {"instrument_name": f"{currency}-{tag}-{k_atm}-C", "underlying_price": str(spot),
             "bid_price": "0.0410", "ask_price": "0.0430", "mark_iv": str(atm_iv)},
            {"instrument_name": f"{currency}-{tag}-{k_atm}-P", "underlying_price": str(spot),
             "bid_price": "0.0405", "ask_price": "0.0425", "mark_iv": str(atm_iv)},
            {"instrument_name": f"{currency}-{tag}-{k_put}-P", "underlying_price": str(spot),
             "bid_price": "0.0145", "ask_price": "0.0155", "mark_iv": str(put_iv)},
            {"instrument_name": f"{currency}-{tag}-{k_call}-C", "underlying_price": str(spot),
             "bid_price": "0.0135", "ask_price": "0.0145", "mark_iv": str(call_iv)},
        ])
    dvol_base = Decimal("55.4") if currency == "BTC" else Decimal("66.8")
    vol_rows = [
        [now_ms - 3_600_000 * (3 - i), str(dvol_base - Decimal("0.3")), str(dvol_base + Decimal("0.5")),
         str(dvol_base - Decimal("0.6")), str(dvol_base + Decimal("0.1") * Decimal(i))]
        for i in range(4)
    ]
    return {"result": rows}, {"result": {"data": vol_rows}}


def record_p04_deribit_vol_surface(
    *,
    currencies: Sequence[str] = ("BTC", "ETH"),
    allow_network: bool = False,
    transport: PublicTransportFn | None = None,
    now_ms: int | None = None,
    timeout_s: float = float(DEFAULT_TIMEOUT_S),
) -> dict[str, Any]:
    """Record P04 Deribit options chain & DVOL surface (zero-key public API or deterministic fallback)."""
    now = _normalize_now_ms(now_ms)
    surfaces: dict[str, Any] = {}
    source_status: dict[str, str] = {}
    live_hits = 0
    errors: list[dict[str, str]] = []
    network_attempted = bool(allow_network or transport is not None)

    for ccy in currencies:
        cur = str(ccy).upper()
        summary_doc: Any = None
        vol_doc: Any = None
        if network_attempted:
            summary_doc, st_sum = _call_public_api(
                url=DERIBIT_BOOK_SUMMARY_URL,
                method="GET",
                params={"currency": cur, "kind": "option"},
                timeout_s=timeout_s,
                transport=transport,
            )
            source_status[f"deribit_{cur.lower()}_book_summary"] = st_sum
            if st_sum != "OK":
                errors.append({"source": f"deribit_{cur.lower()}_book_summary", "code": st_sum})
            vol_doc, st_vol = _call_public_api(
                url=DERIBIT_VOL_INDEX_URL,
                method="GET",
                params={
                    "currency": cur,
                    "resolution": "3600",
                    "start_timestamp": str(max(0, now - 86_400_000)),
                    "end_timestamp": str(now),
                },
                timeout_s=timeout_s,
                transport=transport,
            )
            source_status[f"deribit_{cur.lower()}_dvol"] = st_vol
            if st_vol != "OK":
                errors.append({"source": f"deribit_{cur.lower()}_dvol", "code": st_vol})

        if summary_doc is not None:
            try:
                surfaces[cur] = parse_deribit_option_surface(summary_doc, vol_doc, currency=cur, now_ms=now)
                surfaces[cur]["is_live_data"] = True
                surfaces[cur]["data_origin"] = ORIGIN_LIVE_PUBLIC
                live_hits += 1
                continue
            except PublicRecorderError as exc:
                errors.append({"source": f"deribit_{cur.lower()}_parse", "code": exc.code})

        fb_sum, fb_vol = _offline_deribit_fixture(cur, now)
        surfaces[cur] = parse_deribit_option_surface(fb_sum, fb_vol, currency=cur, now_ms=now)
        surfaces[cur]["is_live_data"] = False
        surfaces[cur]["data_origin"] = ORIGIN_OFFLINE_AFTER_ERROR if network_attempted else ORIGIN_OFFLINE_FALLBACK
        source_status.setdefault(f"deribit_{cur.lower()}_book_summary", "OFFLINE_FALLBACK")
        source_status.setdefault(f"deribit_{cur.lower()}_dvol", "OFFLINE_FALLBACK")

    is_live = live_hits == len(currencies) and len(currencies) > 0
    if is_live:
        origin = ORIGIN_LIVE_PUBLIC
    elif live_hits > 0:
        origin = ORIGIN_PARTIAL_LIVE
    else:
        origin = ORIGIN_OFFLINE_AFTER_ERROR if network_attempted else ORIGIN_OFFLINE_FALLBACK

    return seal_recorder_payload({
        "schema": "apex.public_recorders.p04_deribit_vol_surface.v1",
        "wave": WAVE,
        "pillar_id": "P04",
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "read_only_public_data": READ_ONLY_PUBLIC_DATA,
        "execution_mode": EXECUTION_MODE,
        "promotion_claim": PROMOTION_CLAIM,
        "recorded_at_ms": now,
        "recorded_utc": _iso_utc(now),
        "network_attempted": network_attempted,
        "is_live_data": is_live,
        "live_currencies_count": live_hits,
        "data_origin": origin,
        "source_status": source_status,
        "errors": errors,
        "surfaces": surfaces,
    })


# ---------------------------------------------------------------------------
# P07: Zero-Key Hyperliquid L2 Depth Snapshot Recorder
# ---------------------------------------------------------------------------
def parse_hl_l2_book(raw_book: Any, *, coin: str, receipt_ts_ms: int) -> dict[str, Any]:
    """Pure normalizer for Hyperliquid public `l2Book` response."""
    with localcontext(_DEC_CTX):
        if not isinstance(raw_book, Mapping):
            raise PublicRecorderError("HL_L2_BAD_DOC", "l2Book response must be a JSON object")
        levels = raw_book.get("levels")
        if not isinstance(levels, list) or len(levels) != 2:
            raise PublicRecorderError("HL_L2_BAD_LEVELS", "l2Book missing [bids, asks] levels")
        bids_raw, asks_raw = levels[0], levels[1]
        if not isinstance(bids_raw, list) or not isinstance(asks_raw, list) or not bids_raw or not asks_raw:
            raise PublicRecorderError("HL_L2_EMPTY", f"Empty L2 book for {coin}")

        def _parse_side(side_rows: list[Any]) -> list[tuple[Decimal, Decimal]]:
            out: list[tuple[Decimal, Decimal]] = []
            for row in side_rows[:20]:
                if not isinstance(row, Mapping):
                    raise PublicRecorderError("HL_L2_BAD_ROW", "Malformed L2 level row")
                px = _dec(row.get("px"), field="px", allow_negative=False, allow_zero=False)
                sz = _dec(row.get("sz"), field="sz", allow_negative=False, allow_zero=False)
                out.append((px, sz))
            return out

        bids = _parse_side(bids_raw)
        asks = _parse_side(asks_raw)
        best_bid = bids[0][0]
        best_ask = asks[0][0]
        if best_bid >= best_ask:
            raise PublicRecorderError("HL_L2_CROSSED", f"Crossed L2 book on {coin}")
        mid = (best_bid + best_ask) / Decimal("2")
        spread_bps = (best_ask - best_bid) / mid * _BPS

        bid_50 = sum((px * sz for px, sz in bids if (mid - px) / mid <= Decimal("0.005")), _ZERO)
        ask_50 = sum((px * sz for px, sz in asks if (px - mid) / mid <= Decimal("0.005")), _ZERO)
        bid_1pct = sum((px * sz for px, sz in bids if (mid - px) / mid <= Decimal("0.01")), _ZERO)
        ask_1pct = sum((px * sz for px, sz in asks if (px - mid) / mid <= Decimal("0.01")), _ZERO)
        bid_top5 = sum((px * sz for px, sz in bids[:5]), _ZERO)
        ask_top5 = sum((px * sz for px, sz in asks[:5]), _ZERO)

        top5_tot = bid_top5 + ask_top5
        top5_imb = ((bid_top5 - ask_top5) / top5_tot) if top5_tot > _ZERO else _ZERO
        tot_1pct = bid_1pct + ask_1pct
        skew_1pct = ((bid_1pct - ask_1pct) / tot_1pct) if tot_1pct > _ZERO else _ZERO

        src_time_raw = raw_book.get("time")
        source_clock_ms: int | None = None
        if isinstance(src_time_raw, int) and not isinstance(src_time_raw, bool) and src_time_raw > 0:
            source_clock_ms = src_time_raw

        return {
            "coin": _safe_ident(coin),
            "levels_bid": len(bids),
            "levels_ask": len(asks),
            "best_bid": dec_str(best_bid, _Q4),
            "best_ask": dec_str(best_ask, _Q4),
            "mid_px": dec_str(mid, _Q4),
            "spread_bps": dec_str(spread_bps, _Q4),
            "bid_depth_50bp_usd": dec_str(bid_50, _Q2),
            "ask_depth_50bp_usd": dec_str(ask_50, _Q2),
            "bid_depth_1pct_usd": dec_str(bid_1pct, _Q2),
            "ask_depth_1pct_usd": dec_str(ask_1pct, _Q2),
            "total_depth_1pct_usd": dec_str(tot_1pct, _Q2),
            "top5_imbalance": dec_str(top5_imb, _Q4),
            "depth_skew_1pct": dec_str(skew_1pct, _Q4),
            "source_clock_ms": source_clock_ms,
            "receipt_ts_ms": receipt_ts_ms,
        }


def _offline_hl_l2_fixture(coin: str, now_ms: int) -> dict[str, Any]:
    ref_mids = {
        "BTC": (Decimal("94500"), Decimal("1.8"), Decimal("1.5")),
        "ETH": (Decimal("3420"), Decimal("42.0"), Decimal("38.0")),
        "SOL": (Decimal("215"), Decimal("620.0"), Decimal("580.0")),
        "HYPE": (Decimal("26.5"), Decimal("4200.0"), Decimal("3900.0")),
    }
    mid, b_sz, a_sz = ref_mids.get(coin, (Decimal("100"), Decimal("100"), Decimal("100")))
    bids = []
    asks = []
    for k in range(1, 11):
        step = Decimal("0.0004") * Decimal(k)
        bids.append({"px": dec_str(mid * (_ONE - step), _Q4), "sz": dec_str(b_sz * Decimal(k), _Q4), "n": k + 2})
        asks.append({"px": dec_str(mid * (_ONE + step), _Q4), "sz": dec_str(a_sz * Decimal(k), _Q4), "n": k + 2})
    return {"coin": coin, "time": now_ms - 500, "levels": [bids, asks]}


def record_p07_hl_l2_depth(
    *,
    coins: Sequence[str] = _DEFAULT_L2_COINS,
    allow_network: bool = False,
    transport: PublicTransportFn | None = None,
    now_ms: int | None = None,
    timeout_s: float = float(DEFAULT_TIMEOUT_S),
) -> dict[str, Any]:
    """Record P07 Hyperliquid public L2 order-book depth snapshot with deterministic offline fallback."""
    now = _normalize_now_ms(now_ms)
    books: dict[str, Any] = {}
    source_status: dict[str, str] = {}
    errors: list[dict[str, str]] = []
    live_hits = 0
    network_attempted = bool(allow_network or transport is not None)

    for raw_coin in coins:
        coin = str(raw_coin).upper()
        doc: Any = None
        if network_attempted:
            doc, st = _call_public_api(
                url=HL_INFO_URL,
                method="POST",
                json_body={"type": "l2Book", "coin": coin},
                timeout_s=timeout_s,
                transport=transport,
            )
            source_status[f"hl_l2_{coin.lower()}"] = st
            if st != "OK":
                errors.append({"source": f"hl_l2_{coin.lower()}", "code": st})

        if doc is not None:
            try:
                parsed = parse_hl_l2_book(doc, coin=coin, receipt_ts_ms=now)
                parsed["is_live_data"] = True
                parsed["data_origin"] = ORIGIN_LIVE_PUBLIC
                books[coin] = parsed
                live_hits += 1
                continue
            except PublicRecorderError as exc:
                errors.append({"source": f"hl_l2_{coin.lower()}_parse", "code": exc.code})

        fb = _offline_hl_l2_fixture(coin, now)
        parsed = parse_hl_l2_book(fb, coin=coin, receipt_ts_ms=now)
        parsed["is_live_data"] = False
        parsed["data_origin"] = ORIGIN_OFFLINE_AFTER_ERROR if network_attempted else ORIGIN_OFFLINE_FALLBACK
        books[coin] = parsed
        source_status.setdefault(f"hl_l2_{coin.lower()}", "OFFLINE_FALLBACK")

    is_live = live_hits == len(coins) and len(coins) > 0
    if is_live:
        origin = ORIGIN_LIVE_PUBLIC
    elif live_hits > 0:
        origin = ORIGIN_PARTIAL_LIVE
    else:
        origin = ORIGIN_OFFLINE_AFTER_ERROR if network_attempted else ORIGIN_OFFLINE_FALLBACK

    with localcontext(_DEC_CTX):
        total_1pct = sum((_dec(b["total_depth_1pct_usd"]) for b in books.values()), _ZERO)
        avg_spread = (
            _mean_dec([_dec(b["spread_bps"]) for b in books.values()]) if books else _ZERO
        )

    return seal_recorder_payload({
        "schema": "apex.public_recorders.p07_hl_l2_depth.v1",
        "wave": WAVE,
        "pillar_id": "P07",
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "read_only_public_data": READ_ONLY_PUBLIC_DATA,
        "execution_mode": EXECUTION_MODE,
        "promotion_claim": PROMOTION_CLAIM,
        "recorded_at_ms": now,
        "recorded_utc": _iso_utc(now),
        "network_attempted": network_attempted,
        "is_live_data": is_live,
        "live_coins_count": live_hits,
        "data_origin": origin,
        "source_status": source_status,
        "errors": errors,
        "aggregate_depth_1pct_usd": dec_str(total_1pct, _Q2),
        "mean_spread_bps": dec_str(avg_spread, _Q4),
        "books": books,
    })


# ---------------------------------------------------------------------------
# P10: Zero-Key DeFiLlama / Pendle PT-YT / HLP / Aave Net-Yield Recorder
# ---------------------------------------------------------------------------
def _make_yield_row(
    *,
    provider: str,
    asset: str,
    chain: str,
    rate_kind: str,
    gross_apy_pct: Decimal,
    tvl_usd: Decimal,
    source: str,
    ref_tag: str,
) -> dict[str, Any]:
    with localcontext(_DEC_CTX):
        gross_bps = gross_apy_pct * _HUNDRED
        haircut = PROTOCOL_HAIRCUT_BPS.get(provider, Decimal("200"))
        if asset in {"USDE", "SUSDE"}:
            haircut = max(haircut, Decimal("250"))
        net_bps = gross_bps - haircut
        ref_sha = hashlib.sha256(f"{provider}|{chain}|{asset}|{rate_kind}|{ref_tag}".encode("utf-8")).hexdigest()
        return {
            "provider": provider,
            "asset": asset,
            "chain": _safe_ident(chain),
            "rate_kind": rate_kind,
            "source": source,
            "gross_apy_pct": dec_str(gross_apy_pct, _Q4),
            "gross_yield_bps": dec_str(gross_bps, _Q2),
            "risk_haircut_bps": dec_str(haircut, _Q2),
            "net_yield_bps": dec_str(net_bps, _Q2),
            "tvl_usd": dec_str(tvl_usd, _Q2),
            "reference_sha256": ref_sha,
            "_net_bps": net_bps,
        }


def parse_defi_yield_sources(
    llama_doc: Any,
    pendle_eth_doc: Any,
    pendle_arb_doc: Any,
    hlp_doc: Any,
) -> list[dict[str, Any]]:
    """Pure normalizer merging DeFiLlama, Pendle PT/YT, and HLP vault yields after risk haircuts."""
    rows: list[dict[str, Any]] = []
    with localcontext(_DEC_CTX):
        if isinstance(llama_doc, Mapping) and isinstance(llama_doc.get("data"), list):
            for item in llama_doc["data"]:
                if not isinstance(item, Mapping):
                    continue
                proj = str(item.get("project") or "").lower()
                sym = str(item.get("symbol") or "").upper()
                chain = str(item.get("chain") or "Ethereum")
                provider: str | None = None
                rate_kind: str | None = None
                if proj == "aave-v3" and sym in {"USDC", "USDT", "WETH", "ETH"}:
                    provider, rate_kind = "aave-v3", "lending_apy"
                elif (proj, sym) in {("ethena-usde", "SUSDE"), ("ethena", "SUSDE")}:
                    provider, rate_kind = "ethena-usde", "savings_apy"
                elif proj in {"sky-lending", "sdai"} and sym in {"SUSDS", "SDAI"}:
                    provider, rate_kind = "sky-lending", "savings_apy"
                elif proj in {"morpho-blue", "morpho-v1", "morpho-vaults"} and sym == "USDC":
                    provider, rate_kind = "morpho", "lending_apy"
                elif proj in {"pendle", "pendle-v2"} and sym in _PENDLE_STABLE_ASSETS:
                    meta = str(item.get("poolMeta") or "")
                    if meta.startswith("For buying PT-"):
                        provider, rate_kind = "pendle", "pt_fixed_apy"
                    elif meta.startswith("For buying YT-"):
                        provider, rate_kind = "pendle", "yt_variable_apy"
                if provider is None or rate_kind is None:
                    continue
                if item.get("tvlUsd") is None or item.get("apy") is None:
                    continue
                tvl = _dec(item["tvlUsd"], field="tvlUsd", allow_negative=False)
                if tvl < _MIN_POOL_TVL_USD:
                    continue
                apy = _dec(item["apy"], field="apy", allow_negative=True)
                rows.append(_make_yield_row(
                    provider=provider,
                    asset=sym,
                    chain=chain,
                    rate_kind=rate_kind,
                    gross_apy_pct=apy,
                    tvl_usd=tvl,
                    source="defillama",
                    ref_tag=str(item.get("pool") or sym),
                ))

        for chain_name, pdoc in (("Ethereum", pendle_eth_doc), ("Arbitrum", pendle_arb_doc)):
            if not isinstance(pdoc, Mapping) or not isinstance(pdoc.get("markets"), list):
                continue
            for mkt in pdoc["markets"]:
                if not isinstance(mkt, Mapping):
                    continue
                name = str(mkt.get("name") or "").upper()
                if name not in _PENDLE_STABLE_ASSETS:
                    continue
                details = mkt.get("details")
                if not isinstance(details, Mapping):
                    continue
                liq_raw = details.get("liquidity")
                imp_raw = details.get("impliedApy")
                if liq_raw is None or imp_raw is None:
                    continue
                liq = _dec(liq_raw, field="pendle_liquidity", allow_negative=False)
                if liq < _MIN_POOL_TVL_USD:
                    continue
                implied_pct = _dec(imp_raw, field="pendle_impliedApy", allow_negative=True) * _HUNDRED
                rows.append(_make_yield_row(
                    provider="pendle",
                    asset=name,
                    chain=chain_name,
                    rate_kind="pt_fixed_apy",
                    gross_apy_pct=implied_pct,
                    tvl_usd=liq,
                    source="pendle_api",
                    ref_tag=str(mkt.get("expiry") or name),
                ))

        if isinstance(hlp_doc, Mapping) and hlp_doc.get("apr") is not None and hlp_doc.get("isClosed") is not True:
            apr_pct = _dec(hlp_doc["apr"], field="hlp_apr", allow_negative=True) * _HUNDRED
            tvl_val: Decimal | None = None
            if hlp_doc.get("tvl") is not None:
                tvl_val = _dec(hlp_doc["tvl"], field="hlp_tvl", allow_negative=False, allow_zero=False)
            elif isinstance(hlp_doc.get("portfolio"), list):
                for entry in hlp_doc["portfolio"]:
                    if isinstance(entry, list) and len(entry) == 2 and entry[0] == "day" and isinstance(entry[1], Mapping):
                        hist = entry[1].get("accountValueHistory")
                        if isinstance(hist, list) and hist and isinstance(hist[-1], list) and len(hist[-1]) == 2:
                            tvl_val = _dec(hist[-1][1], field="hlp_accountValue", allow_negative=False, allow_zero=False)
                            break
            if tvl_val is not None:
                rows.append(_make_yield_row(
                    provider="hyperliquid_hlp_vault",
                    asset="USDC",
                    chain="Hyperliquid",
                    rate_kind="vault_apr",
                    gross_apy_pct=apr_pct,
                    tvl_usd=tvl_val,
                    source="hyperliquid",
                    ref_tag=HLP_VAULT_REF_SHA256[:16],
                ))

    rows.sort(key=lambda r: (-r["_net_bps"], r["provider"], r["chain"], r["asset"], r["reference_sha256"]))
    return [{k: v for k, v in r.items() if k != "_net_bps"} for r in rows]


def _offline_defi_yield_fixtures() -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]:
    llama = {
        "data": [
            {"project": "aave-v3", "chain": "Ethereum", "symbol": "USDC", "tvlUsd": "2150000000", "apy": "5.45", "pool": "aave-eth-usdc"},
            {"project": "aave-v3", "chain": "Arbitrum", "symbol": "USDT", "tvlUsd": "420000000", "apy": "5.10", "pool": "aave-arb-usdt"},
            {"project": "ethena-usde", "chain": "Ethereum", "symbol": "SUSDE", "tvlUsd": "3400000000", "apy": "11.20", "pool": "ethena-susde"},
            {"project": "sky-lending", "chain": "Ethereum", "symbol": "SUSDS", "tvlUsd": "1850000000", "apy": "6.50", "pool": "sky-susds"},
            {"project": "morpho-blue", "chain": "Ethereum", "symbol": "USDC", "tvlUsd": "610000000", "apy": "6.95", "pool": "morpho-eth-usdc"},
        ]
    }
    pendle_eth = {
        "markets": [
            {"name": "SUSDE", "expiry": "2027-03-25T00:00:00Z", "details": {"liquidity": "145000000", "impliedApy": "0.1185"}},
            {"name": "USDC", "expiry": "2027-06-24T00:00:00Z", "details": {"liquidity": "68000000", "impliedApy": "0.0740"}},
        ]
    }
    pendle_arb = {
        "markets": [
            {"name": "USDE", "expiry": "2027-03-25T00:00:00Z", "details": {"liquidity": "42000000", "impliedApy": "0.1060"}},
        ]
    }
    hlp = {"apr": "0.1420", "tvl": "385000000", "isClosed": False}
    return llama, pendle_eth, pendle_arb, hlp


def record_p10_defi_net_yields(
    *,
    allow_network: bool = False,
    transport: PublicTransportFn | None = None,
    now_ms: int | None = None,
    timeout_s: float = float(DEFAULT_TIMEOUT_S),
) -> dict[str, Any]:
    """Record P10 DeFiLlama / Pendle PT-YT / HLP / Aave net-yield table (public API or deterministic fallback)."""
    now = _normalize_now_ms(now_ms)
    source_status: dict[str, str] = {}
    errors: list[dict[str, str]] = []
    network_attempted = bool(allow_network or transport is not None)

    llama_doc: Any = None
    p_eth_doc: Any = None
    p_arb_doc: Any = None
    hlp_doc: Any = None
    live_sources = 0

    if network_attempted:
        llama_doc, st1 = _call_public_api(url=DEFILLAMA_YIELDS_URL, method="GET", timeout_s=timeout_s, transport=transport)
        source_status["defillama_yields"] = st1
        if st1 == "OK":
            live_sources += 1
        else:
            errors.append({"source": "defillama_yields", "code": st1})

        p_eth_doc, st2 = _call_public_api(url=PENDLE_ACTIVE_ETH_URL, method="GET", timeout_s=timeout_s, transport=transport)
        source_status["pendle_ethereum"] = st2
        if st2 == "OK":
            live_sources += 1
        else:
            errors.append({"source": "pendle_ethereum", "code": st2})

        p_arb_doc, st3 = _call_public_api(url=PENDLE_ACTIVE_ARB_URL, method="GET", timeout_s=timeout_s, transport=transport)
        source_status["pendle_arbitrum"] = st3
        if st3 == "OK":
            live_sources += 1
        else:
            errors.append({"source": "pendle_arbitrum", "code": st3})

        hlp_doc, st4 = _call_public_api(
            url=HL_INFO_URL,
            method="POST",
            json_body={"type": "vaultDetails", "vaultAddress": _HLP_VAULT_ADDRESS},
            timeout_s=timeout_s,
            transport=transport,
        )
        source_status["hyperliquid_hlp_vault"] = st4
        if st4 == "OK":
            live_sources += 1
        else:
            errors.append({"source": "hyperliquid_hlp_vault", "code": st4})

    rows: list[dict[str, Any]] = []
    if live_sources > 0:
        try:
            rows = parse_defi_yield_sources(llama_doc, p_eth_doc, p_arb_doc, hlp_doc)
        except PublicRecorderError as exc:
            errors.append({"source": "defi_yields_parse", "code": exc.code})
            rows = []

    if rows:
        is_live = live_sources == 4
        origin = ORIGIN_LIVE_PUBLIC if is_live else ORIGIN_PARTIAL_LIVE
    else:
        fb_l, fb_pe, fb_pa, fb_hlp = _offline_defi_yield_fixtures()
        rows = parse_defi_yield_sources(fb_l, fb_pe, fb_pa, fb_hlp)
        is_live = False
        origin = ORIGIN_OFFLINE_AFTER_ERROR if network_attempted else ORIGIN_OFFLINE_FALLBACK
        for k in ("defillama_yields", "pendle_ethereum", "pendle_arbitrum", "hyperliquid_hlp_vault"):
            source_status.setdefault(k, "OFFLINE_FALLBACK")

    top_net_bps = rows[0]["net_yield_bps"] if rows else "0.00"
    return seal_recorder_payload({
        "schema": "apex.public_recorders.p10_defi_net_yields.v1",
        "wave": WAVE,
        "pillar_id": "P10",
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "read_only_public_data": READ_ONLY_PUBLIC_DATA,
        "execution_mode": EXECUTION_MODE,
        "promotion_claim": PROMOTION_CLAIM,
        "recorded_at_ms": now,
        "recorded_utc": _iso_utc(now),
        "network_attempted": network_attempted,
        "is_live_data": is_live,
        "live_sources_count": live_sources,
        "data_origin": origin,
        "source_status": source_status,
        "errors": errors,
        "hlp_vault_ref_sha256": HLP_VAULT_REF_SHA256,
        "pool_count": len(rows),
        "top_net_yield_bps": top_net_bps,
        "ranked_net_yields": rows,
    })


# ---------------------------------------------------------------------------
# P11: Zero-Key Weather & Prediction Resolution Journal (exact Decimal Brier/ECE)
# ---------------------------------------------------------------------------
def compute_calibration_metrics_decimal(records: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Compute exact Decimal Brier score, Brier Skill Score, and 5-bin ECE over resolved binary contracts."""
    with localcontext(_DEC_CTX):
        resolved: list[tuple[Decimal, Decimal, Decimal]] = []
        for row in records:
            st = str(row.get("status") or "").upper()
            if st not in {"RESOLVED_YES", "RESOLVED_NO"}:
                continue
            outcome = _ONE if st == "RESOLVED_YES" else _ZERO
            p_model = _dec(row.get("forecast_prob"), field="forecast_prob", allow_negative=False)
            p_mkt = _dec(row.get("market_mid_prob"), field="market_mid_prob", allow_negative=False)
            if p_model > _ONE or p_mkt > _ONE:
                raise PublicRecorderError("PROB_OUT_OF_RANGE", "Probability must be in [0, 1]")
            resolved.append((p_model, p_mkt, outcome))

        n = len(resolved)
        if n == 0:
            return {
                "resolved_count": 0,
                "model_brier_score": None,
                "market_brier_score": None,
                "brier_skill_score": None,
                "expected_calibration_error": None,
                "calibration_bins": [],
            }

        n_dec = Decimal(n)
        model_brier = sum(((p - y) * (p - y) for p, _m, y in resolved), _ZERO) / n_dec
        market_brier = sum(((m - y) * (m - y) for _p, m, y in resolved), _ZERO) / n_dec
        bss = (_ONE - model_brier / market_brier) if market_brier > _ZERO else _ZERO

        # 5 fixed uniform bins: [0.0,0.2), [0.2,0.4), [0.4,0.6), [0.6,0.8), [0.8,1.0]
        edges = (Decimal("0.0"), Decimal("0.2"), Decimal("0.4"), Decimal("0.6"), Decimal("0.8"), Decimal("1.0"))
        bins_out: list[dict[str, Any]] = []
        ece = _ZERO
        for i in range(5):
            lo, hi = edges[i], edges[i + 1]
            if i < 4:
                in_bin = [(p, y) for p, _m, y in resolved if lo <= p < hi]
            else:
                in_bin = [(p, y) for p, _m, y in resolved if lo <= p <= hi]
            cnt = len(in_bin)
            if cnt > 0:
                mean_p = _mean_dec([p for p, _y in in_bin])
                hit_rate = _mean_dec([y for _p, y in in_bin])
                gap = abs(mean_p - hit_rate)
                ece += (Decimal(cnt) / n_dec) * gap
                bins_out.append({
                    "bin_index": i,
                    "bin_low": dec_str(lo, _Q2),
                    "bin_high": dec_str(hi, _Q2),
                    "count": cnt,
                    "mean_forecast_prob": dec_str(mean_p, _Q6),
                    "empirical_hit_rate": dec_str(hit_rate, _Q6),
                    "abs_calibration_gap": dec_str(gap, _Q6),
                })
            else:
                bins_out.append({
                    "bin_index": i,
                    "bin_low": dec_str(lo, _Q2),
                    "bin_high": dec_str(hi, _Q2),
                    "count": 0,
                    "mean_forecast_prob": None,
                    "empirical_hit_rate": None,
                    "abs_calibration_gap": None,
                })

        return {
            "resolved_count": n,
            "model_brier_score": dec_str(model_brier, _Q6),
            "market_brier_score": dec_str(market_brier, _Q6),
            "brier_skill_score": dec_str(bss, _Q6),
            "expected_calibration_error": dec_str(ece, _Q6),
            "calibration_bins": bins_out,
        }


def _offline_weather_journal_records(now_ms: int) -> list[dict[str, Any]]:
    # 10 deterministic resolved sample contracts + 2 open active contracts (clearly marked offline fallback)
    resolved_specs = (
        ("KNYC-TMAX-50F-20261110", "polymarket", "KNYC", "2026-11-10", "0.86", "0.78", "RESOLVED_YES"),
        ("KNYC-TMAX-55F-20261111", "kalshi", "KNYC", "2026-11-11", "0.18", "0.24", "RESOLVED_NO"),
        ("KORD-TMAX-45F-20261112", "polymarket", "KORD", "2026-11-12", "0.72", "0.65", "RESOLVED_YES"),
        ("KORD-TMAX-48F-20261113", "kalshi", "KORD", "2026-11-13", "0.31", "0.38", "RESOLVED_NO"),
        ("KNYC-TMAX-52F-20261114", "polymarket", "KNYC", "2026-11-14", "0.64", "0.58", "RESOLVED_YES"),
        ("KORD-TMAX-42F-20261115", "kalshi", "KORD", "2026-11-15", "0.91", "0.84", "RESOLVED_YES"),
        ("KNYC-TMAX-58F-20261116", "polymarket", "KNYC", "2026-11-16", "0.12", "0.19", "RESOLVED_NO"),
        ("KORD-TMAX-46F-20261117", "kalshi", "KORD", "2026-11-17", "0.55", "0.51", "RESOLVED_YES"),
        ("KNYC-TMAX-54F-20261118", "polymarket", "KNYC", "2026-11-18", "0.42", "0.48", "RESOLVED_NO"),
        ("KORD-TMAX-40F-20261119", "kalshi", "KORD", "2026-11-19", "0.79", "0.72", "RESOLVED_YES"),
    )
    out: list[dict[str, Any]] = []
    for idx, (mid, venue, station, dt_s, p_mod, p_mkt, status) in enumerate(resolved_specs):
        rec_ms = now_ms - (12 - idx) * 86_400_000
        out.append({
            "market_id": mid,
            "venue": venue,
            "station_id": station,
            "target_date_utc": dt_s,
            "forecast_prob": dec_str(_dec(p_mod), _Q4),
            "market_mid_prob": dec_str(_dec(p_mkt), _Q4),
            "status": status,
            "outcome": "1.0000" if status == "RESOLVED_YES" else "0.0000",
            "recorded_at_ms": rec_ms,
            "resolved_at_ms": rec_ms + 86_400_000,
            "is_live_record": False,
        })
    out.extend([
        {
            "market_id": "KNYC-TMAX-50F-20261203",
            "venue": "polymarket",
            "station_id": "KNYC",
            "target_date_utc": "2026-12-03",
            "forecast_prob": "0.6800",
            "market_mid_prob": "0.6100",
            "status": "OPEN",
            "outcome": None,
            "recorded_at_ms": now_ms,
            "resolved_at_ms": None,
            "is_live_record": False,
        },
        {
            "market_id": "KORD-TMAX-38F-20261203",
            "venue": "kalshi",
            "station_id": "KORD",
            "target_date_utc": "2026-12-03",
            "forecast_prob": "0.3400",
            "market_mid_prob": "0.4100",
            "status": "OPEN",
            "outcome": None,
            "recorded_at_ms": now_ms,
            "resolved_at_ms": None,
            "is_live_record": False,
        },
    ])
    return out


def record_p11_weather_resolution_journal(
    *,
    prior_journal: Sequence[Mapping[str, Any]] | None = None,
    allow_network: bool = False,
    transport: PublicTransportFn | None = None,
    now_ms: int | None = None,
    timeout_s: float = float(DEFAULT_TIMEOUT_S),
) -> dict[str, Any]:
    """Record P11 Open-Meteo / Polymarket / Kalshi weather resolution journal with exact Decimal Brier & ECE."""
    now = _normalize_now_ms(now_ms)
    source_status: dict[str, str] = {}
    errors: list[dict[str, str]] = []
    network_attempted = bool(allow_network or transport is not None)
    live_sources = 0
    live_records: list[dict[str, Any]] = []

    if network_attempted:
        om_doc, st_om = _call_public_api(
            url=OPEN_METEO_ENSEMBLE_URL,
            method="GET",
            params={
                "latitude": "40.7829",
                "longitude": "-73.9654",
                "daily": "temperature_2m_max",
                "temperature_unit": "fahrenheit",
                "models": "gfs_seamless",
                "forecast_days": "3",
            },
            timeout_s=timeout_s,
            transport=transport,
        )
        source_status["open_meteo_ensemble"] = st_om
        if st_om == "OK":
            live_sources += 1
        else:
            errors.append({"source": "open_meteo_ensemble", "code": st_om})

        pm_doc, st_pm = _call_public_api(
            url=POLYMARKET_GAMMA_MARKETS_URL,
            method="GET",
            params={"active": "true", "closed": "false", "limit": "15"},
            timeout_s=timeout_s,
            transport=transport,
        )
        source_status["polymarket_gamma"] = st_pm
        if st_pm == "OK":
            live_sources += 1
        else:
            errors.append({"source": "polymarket_gamma", "code": st_pm})

        kl_doc, st_kl = _call_public_api(
            url=KALSHI_MARKETS_URL,
            method="GET",
            params={"status": "open", "limit": "15"},
            timeout_s=timeout_s,
            transport=transport,
        )
        source_status["kalshi_markets"] = st_kl
        if st_kl == "OK":
            live_sources += 1
        else:
            errors.append({"source": "kalshi_markets", "code": st_kl})

        # Extract forecast probability from Open-Meteo ensemble members when available
        ensemble_prob = Decimal("0.5000")
        if isinstance(om_doc, Mapping) and isinstance(om_doc.get("daily"), Mapping):
            daily = om_doc["daily"]
            member_vals: list[Decimal] = []
            for k, v in daily.items():
                if str(k).startswith("temperature_2m_max") and isinstance(v, list) and v and v[0] is not None:
                    try:
                        member_vals.append(_dec(v[0], field="temp_f", allow_negative=True))
                    except PublicRecorderError:
                        continue
            if member_vals:
                median_t = _median_dec(member_vals)
                hits = sum(1 for x in member_vals if x >= median_t)
                ensemble_prob = Decimal(hits) / Decimal(len(member_vals))

        # Parse Polymarket rows
        if isinstance(pm_doc, list):
            for row in pm_doc[:10]:
                if not isinstance(row, Mapping):
                    continue
                mid = _safe_ident(str(row.get("id") or row.get("conditionId") or ""), fallback="")
                if not mid:
                    continue
                prices = row.get("outcomePrices")
                if isinstance(prices, str):
                    try:
                        prices = decode_json_strict(prices)
                    except PublicRecorderError:
                        prices = None
                mkt_p = Decimal("0.5000")
                if isinstance(prices, list) and prices:
                    try:
                        cand = _dec(prices[0], field="pm_price", allow_negative=False)
                        if _ZERO <= cand <= _ONE:
                            mkt_p = cand
                    except PublicRecorderError:
                        pass
                closed = row.get("closed") is True
                status = "OPEN"
                outcome: str | None = None
                if closed and mkt_p >= Decimal("0.99"):
                    status, outcome = "RESOLVED_YES", "1.0000"
                elif closed and mkt_p <= Decimal("0.01"):
                    status, outcome = "RESOLVED_NO", "0.0000"
                live_records.append({
                    "market_id": f"PM-{mid[:40]}",
                    "venue": "polymarket",
                    "station_id": "KNYC",
                    "target_date_utc": _iso_utc(now)[:10],
                    "forecast_prob": dec_str(ensemble_prob, _Q4),
                    "market_mid_prob": dec_str(mkt_p, _Q4),
                    "status": status,
                    "outcome": outcome,
                    "recorded_at_ms": now,
                    "resolved_at_ms": now if outcome is not None else None,
                    "is_live_record": True,
                })

        # Parse Kalshi rows
        if isinstance(kl_doc, Mapping) and isinstance(kl_doc.get("markets"), list):
            for row in kl_doc["markets"][:10]:
                if not isinstance(row, Mapping):
                    continue
                ticker = _safe_ident(str(row.get("ticker") or ""), fallback="")
                if not ticker:
                    continue
                yb = row.get("yes_bid")
                ya = row.get("yes_ask")
                mkt_p = Decimal("0.5000")
                if yb is not None and ya is not None:
                    try:
                        b = _dec(yb, field="yes_bid", allow_negative=False)
                        a = _dec(ya, field="yes_ask", allow_negative=False)
                        raw_mid = (b + a) / Decimal("2")
                        if raw_mid > _ONE:
                            raw_mid = raw_mid / _HUNDRED
                        if _ZERO <= raw_mid <= _ONE:
                            mkt_p = raw_mid
                    except PublicRecorderError:
                        pass
                res_str = str(row.get("result") or "").lower()
                if res_str == "yes":
                    status, outcome = "RESOLVED_YES", "1.0000"
                elif res_str == "no":
                    status, outcome = "RESOLVED_NO", "0.0000"
                else:
                    status, outcome = "OPEN", None
                live_records.append({
                    "market_id": f"KL-{ticker[:40]}",
                    "venue": "kalshi",
                    "station_id": "KORD",
                    "target_date_utc": _iso_utc(now)[:10],
                    "forecast_prob": dec_str(ensemble_prob, _Q4),
                    "market_mid_prob": dec_str(mkt_p, _Q4),
                    "status": status,
                    "outcome": outcome,
                    "recorded_at_ms": now,
                    "resolved_at_ms": now if outcome is not None else None,
                    "is_live_record": True,
                })

    # Merge prior persisted journal records idempotently (never overwrite already-resolved outcomes)
    merged_by_id: dict[str, dict[str, Any]] = {}
    if prior_journal:
        for row in prior_journal:
            if not isinstance(row, Mapping) or not row.get("market_id"):
                continue
            mid = _safe_ident(str(row["market_id"]), fallback="")
            if mid:
                merged_by_id[mid] = dict(row)

    incoming = live_records if live_records else _offline_weather_journal_records(now)
    for row in incoming:
        mid = str(row["market_id"])
        existing = merged_by_id.get(mid)
        if existing is not None and str(existing.get("status", "")).startswith("RESOLVED_"):
            continue
        merged_by_id[mid] = dict(row)

    journal = sorted(merged_by_id.values(), key=lambda r: (str(r.get("target_date_utc", "")), str(r.get("market_id", ""))))
    cal_all = compute_calibration_metrics_decimal(journal)
    live_only = [r for r in journal if r.get("is_live_record") is True]
    cal_live = compute_calibration_metrics_decimal(live_only)

    is_live = live_sources == 3 and bool(live_records)
    if is_live:
        origin = ORIGIN_LIVE_PUBLIC
    elif live_sources > 0 and live_records:
        origin = ORIGIN_PARTIAL_LIVE
    else:
        origin = ORIGIN_OFFLINE_AFTER_ERROR if network_attempted else ORIGIN_OFFLINE_FALLBACK
        for k in ("open_meteo_ensemble", "polymarket_gamma", "kalshi_markets"):
            source_status.setdefault(k, "OFFLINE_FALLBACK")

    open_count = sum(1 for r in journal if r.get("status") == "OPEN")
    return seal_recorder_payload({
        "schema": "apex.public_recorders.p11_weather_resolution_journal.v1",
        "wave": WAVE,
        "pillar_id": "P11",
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "read_only_public_data": READ_ONLY_PUBLIC_DATA,
        "execution_mode": EXECUTION_MODE,
        "promotion_claim": PROMOTION_CLAIM,
        "recorded_at_ms": now,
        "recorded_utc": _iso_utc(now),
        "network_attempted": network_attempted,
        "is_live_data": is_live,
        "live_sources_count": live_sources,
        "data_origin": origin,
        "source_status": source_status,
        "errors": errors,
        "total_markets": len(journal),
        "open_count": open_count,
        "resolved_count": cal_all["resolved_count"],
        "live_resolved_count": cal_live["resolved_count"],
        "calibration": cal_all,
        "live_only_calibration": cal_live,
        "journal": journal,
    })


# ---------------------------------------------------------------------------
# P15: Continuous HL Peg + Upbit Kimchi Episode Archive & Depeg Ladder Scorer
# ---------------------------------------------------------------------------
def score_depeg_rung(peg_deviation_bps: Decimal) -> tuple[str, Decimal]:
    """Deterministic 3-rung depeg ladder + insolvency crisis veto (advisory/paper only)."""
    mag = abs(peg_deviation_bps)
    if mag >= DEPEG_RUNG_CRISIS_VETO_BP:
        return "DEPEG_VETO_HALT", _ZERO
    if mag >= DEPEG_RUNG_TRANCHE_2_BP:
        return "LADDER_TRANCHE_2", Decimal("0.50")
    if mag >= DEPEG_RUNG_TRANCHE_1_BP:
        return "LADDER_TRANCHE_1", Decimal("0.25")
    if mag >= DEPEG_RUNG_WATCH_BP:
        return "WATCH", _ZERO
    return "PEGGED_NORMAL", _ZERO


def _parse_peg_and_kimchi_live(
    stables_doc: Any,
    upbit_doc: Any,
    btc_usd_doc: Any,
    hl_meta_doc: Any,
    *,
    btc_ref_name: str,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None, Decimal | None]:
    with localcontext(_DEC_CTX):
        pegs: list[dict[str, Any]] = []
        usdt_price: Decimal | None = None
        if isinstance(stables_doc, Mapping) and isinstance(stables_doc.get("peggedAssets"), list):
            by_id = {v: k for k, v in _TRACKED_STABLECOINS.items()}
            seen: set[str] = set()
            for row in stables_doc["peggedAssets"]:
                if not isinstance(row, Mapping):
                    continue
                asset = by_id.get(str(row.get("id")))
                if asset is None or asset in seen or row.get("price") is None:
                    continue
                seen.add(asset)
                px = _dec(row["price"], field=f"{asset}_price", allow_negative=False, allow_zero=False)
                dev_bps = (px - _ONE) * _BPS
                rung, alloc = score_depeg_rung(dev_bps)
                if asset == "USDT":
                    usdt_price = px
                pegs.append({
                    "asset": asset,
                    "price_usd": dec_str(px, _Q6),
                    "peg_deviation_bps": dec_str(dev_bps, _Q2),
                    "depeg_episode": abs(dev_bps) >= DEPEG_RUNG_WATCH_BP,
                    "ladder_rung": rung,
                    "advisory_ladder_fraction": dec_str(alloc, _Q2),
                })
        pegs.sort(key=lambda r: r["asset"])

        hl_btc_oracle_diff_bps: Decimal | None = None
        if isinstance(hl_meta_doc, list) and len(hl_meta_doc) == 2:
            meta, ctxs = hl_meta_doc[0], hl_meta_doc[1]
            if isinstance(meta, Mapping) and isinstance(meta.get("universe"), list) and isinstance(ctxs, list):
                for u, ctx in zip(meta["universe"], ctxs):
                    if isinstance(u, Mapping) and u.get("name") == "BTC" and isinstance(ctx, Mapping):
                        if ctx.get("markPx") is not None and ctx.get("oraclePx") is not None:
                            mark = _dec(ctx["markPx"], field="hl_markPx", allow_negative=False, allow_zero=False)
                            oracle = _dec(ctx["oraclePx"], field="hl_oraclePx", allow_negative=False, allow_zero=False)
                            hl_btc_oracle_diff_bps = (mark / oracle - _ONE) * _BPS
                        break

        kimchi: dict[str, Any] | None = None
        if isinstance(upbit_doc, list) and usdt_price is not None:
            up_px: dict[str, Decimal] = {}
            for row in upbit_doc:
                if not isinstance(row, Mapping):
                    continue
                mkt = str(row.get("market") or "")
                if mkt in {"KRW-BTC", "KRW-USDT"} and row.get("trade_price") is not None:
                    up_px[mkt] = _dec(row["trade_price"], field=mkt, allow_negative=False, allow_zero=False)
            btc_usd: Decimal | None = None
            if btc_ref_name == "coinbase_btc_usd" and isinstance(btc_usd_doc, Mapping):
                amt = (btc_usd_doc.get("data") or {}).get("amount") if isinstance(btc_usd_doc.get("data"), Mapping) else None
                if amt is not None:
                    btc_usd = _dec(amt, field="coinbase_btc_usd", allow_negative=False, allow_zero=False)
            elif btc_ref_name == "binance_btc_usdt" and isinstance(btc_usd_doc, Mapping):
                if btc_usd_doc.get("price") is not None:
                    btc_usd = _dec(btc_usd_doc["price"], field="binance_btcusdt", allow_negative=False, allow_zero=False) * usdt_price

            if "KRW-BTC" in up_px and "KRW-USDT" in up_px and btc_usd is not None:
                implied_krw = up_px["KRW-USDT"] / usdt_price
                prem_bps = ((up_px["KRW-BTC"] * usdt_price) / (up_px["KRW-USDT"] * btc_usd) - _ONE) * _BPS
                kimchi = {
                    "reference": btc_ref_name,
                    "fx_method": "upbit_usdt_implied_krw_per_usd",
                    "upbit_btc_krw": dec_str(up_px["KRW-BTC"], _Q2),
                    "upbit_usdt_krw": dec_str(up_px["KRW-USDT"], _Q2),
                    "implied_krw_per_usd": dec_str(implied_krw, _Q2),
                    "reference_btc_usd": dec_str(btc_usd, _Q2),
                    "premium_bps": dec_str(prem_bps, _Q2),
                    "advisory_regime": "ELEVATED_ADVISORY_ONLY" if abs(prem_bps) >= KIMCHI_ADVISORY_ALERT_BP else "NORMAL_ADVISORY_ONLY",
                    "onshore_krw_rail_executable": False,
                }
        return pegs, kimchi, hl_btc_oracle_diff_bps


def _offline_peg_kimchi_fixtures() -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any], list[Any]]:
    stables = {
        "peggedAssets": [
            {"id": "2", "symbol": "USDC", "price": "0.9999"},
            {"id": "1", "symbol": "USDT", "price": "1.0002"},
            {"id": "146", "symbol": "USDe", "price": "0.9968"},
            {"id": "209", "symbol": "USDS", "price": "1.0001"},
            {"id": "5", "symbol": "DAI", "price": "0.9998"},
            {"id": "119", "symbol": "FDUSD", "price": "0.9991"},
        ]
    }
    upbit = [
        {"market": "KRW-BTC", "trade_price": "133850000"},
        {"market": "KRW-USDT", "trade_price": "1398"},
    ]
    coinbase = {"data": {"base": "BTC", "currency": "USD", "amount": "94500.00"}}
    hl_meta = [{"universe": [{"name": "BTC"}]}, [{"markPx": "94512.0", "oraclePx": "94500.0"}]]
    return stables, upbit, coinbase, hl_meta


def record_p15_peg_kimchi_episodes(
    *,
    prior_archive: Sequence[Mapping[str, Any]] | None = None,
    allow_network: bool = False,
    transport: PublicTransportFn | None = None,
    now_ms: int | None = None,
    timeout_s: float = float(DEFAULT_TIMEOUT_S),
) -> dict[str, Any]:
    """Record P15 HL stable-peg & Upbit kimchi episode archive (zero-key public API or deterministic fallback)."""
    now = _normalize_now_ms(now_ms)
    source_status: dict[str, str] = {}
    errors: list[dict[str, str]] = []
    network_attempted = bool(allow_network or transport is not None)
    live_sources = 0

    stables_doc: Any = None
    upbit_doc: Any = None
    btc_doc: Any = None
    hl_doc: Any = None
    btc_ref = "coinbase_btc_usd"

    if network_attempted:
        stables_doc, st1 = _call_public_api(
            url=DEFILLAMA_STABLECOINS_URL, method="GET", params={"includePrices": "true"},
            timeout_s=timeout_s, transport=transport,
        )
        source_status["defillama_stablecoins"] = st1
        if st1 == "OK":
            live_sources += 1
        else:
            errors.append({"source": "defillama_stablecoins", "code": st1})

        upbit_doc, st2 = _call_public_api(
            url=UPBIT_TICKER_URL, method="GET", params={"markets": "KRW-BTC,KRW-USDT"},
            timeout_s=timeout_s, transport=transport,
        )
        source_status["upbit_ticker"] = st2
        if st2 == "OK":
            live_sources += 1
        else:
            errors.append({"source": "upbit_ticker", "code": st2})

        btc_doc, st3 = _call_public_api(url=COINBASE_BTC_USD_URL, method="GET", timeout_s=timeout_s, transport=transport)
        source_status["coinbase_btc_usd"] = st3
        if st3 == "OK":
            live_sources += 1
        else:
            btc_ref = "binance_btc_usdt"
            btc_doc, st3b = _call_public_api(
                url=BINANCE_SPOT_TICKER_URL, method="GET", params={"symbol": "BTCUSDT"},
                timeout_s=timeout_s, transport=transport,
            )
            source_status["binance_btc_usdt"] = st3b
            if st3b == "OK":
                live_sources += 1
            else:
                errors.append({"source": "btc_usd_reference", "code": st3b})

        hl_doc, st4 = _call_public_api(
            url=HL_INFO_URL, method="POST", json_body={"type": "metaAndAssetCtxs"},
            timeout_s=timeout_s, transport=transport,
        )
        source_status["hl_meta_asset_ctxs"] = st4
        if st4 == "OK":
            live_sources += 1
        else:
            errors.append({"source": "hl_meta_asset_ctxs", "code": st4})

    pegs: list[dict[str, Any]] = []
    kimchi: dict[str, Any] | None = None
    hl_basis_bps: Decimal | None = None
    if live_sources > 0:
        try:
            pegs, kimchi, hl_basis_bps = _parse_peg_and_kimchi_live(
                stables_doc, upbit_doc, btc_doc, hl_doc, btc_ref_name=btc_ref,
            )
        except PublicRecorderError as exc:
            errors.append({"source": "peg_kimchi_parse", "code": exc.code})
            pegs, kimchi, hl_basis_bps = [], None, None

    if pegs and kimchi is not None:
        is_live = live_sources >= 3
        origin = ORIGIN_LIVE_PUBLIC if live_sources == 4 else ORIGIN_PARTIAL_LIVE
    else:
        fb_s, fb_u, fb_c, fb_hl = _offline_peg_kimchi_fixtures()
        pegs, kimchi, hl_basis_bps = _parse_peg_and_kimchi_live(
            fb_s, fb_u, fb_c, fb_hl, btc_ref_name="coinbase_btc_usd",
        )
        is_live = False
        origin = ORIGIN_OFFLINE_AFTER_ERROR if network_attempted else ORIGIN_OFFLINE_FALLBACK
        for k in ("defillama_stablecoins", "upbit_ticker", "coinbase_btc_usd", "hl_meta_asset_ctxs"):
            source_status.setdefault(k, "OFFLINE_FALLBACK")

    with localcontext(_DEC_CTX):
        max_peg_dev = max((abs(_dec(p["peg_deviation_bps"])) for p in pegs), default=_ZERO)
        depeg_assets = [p["asset"] for p in pegs if p["depeg_episode"]]
        episode_entry = {
            "recorded_at_ms": now,
            "recorded_utc": _iso_utc(now),
            "is_live_data": is_live,
            "data_origin": origin,
            "max_abs_peg_deviation_bps": dec_str(max_peg_dev, _Q2),
            "depeg_assets": depeg_assets,
            "kimchi_premium_bps": kimchi["premium_bps"] if kimchi else None,
            "hl_btc_mark_oracle_bps": dec_str(hl_basis_bps, _Q2) if hl_basis_bps is not None else None,
        }

        archive_by_ts: dict[int, dict[str, Any]] = {}
        if prior_archive:
            for item in prior_archive:
                if isinstance(item, Mapping) and isinstance(item.get("recorded_at_ms"), int):
                    archive_by_ts[int(item["recorded_at_ms"])] = dict(item)
        archive_by_ts[now] = episode_entry
        episodes = [archive_by_ts[k] for k in sorted(archive_by_ts)[-500:]]

        kimchi_hist = [_dec(e["kimchi_premium_bps"]) for e in episodes if e.get("kimchi_premium_bps") is not None]
        peg_hist = [_dec(e["max_abs_peg_deviation_bps"]) for e in episodes if e.get("max_abs_peg_deviation_bps") is not None]

    return seal_recorder_payload({
        "schema": "apex.public_recorders.p15_peg_kimchi_episodes.v1",
        "wave": WAVE,
        "pillar_id": "P15",
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "read_only_public_data": READ_ONLY_PUBLIC_DATA,
        "execution_mode": EXECUTION_MODE,
        "promotion_claim": PROMOTION_CLAIM,
        "recorded_at_ms": now,
        "recorded_utc": _iso_utc(now),
        "network_attempted": network_attempted,
        "is_live_data": is_live,
        "live_sources_count": live_sources,
        "data_origin": origin,
        "source_status": source_status,
        "errors": errors,
        "compliance_boundary": P15_COMPLIANCE_BOUNDARY,
        "onshore_krw_rail_executable": False,
        "compliance_note": P15_COMPLIANCE_NOTE,
        "depeg_ladder_thresholds_bps": {
            "watch": dec_str(DEPEG_RUNG_WATCH_BP, _Q2),
            "tranche_1": dec_str(DEPEG_RUNG_TRANCHE_1_BP, _Q2),
            "tranche_2": dec_str(DEPEG_RUNG_TRANCHE_2_BP, _Q2),
            "crisis_veto": dec_str(DEPEG_RUNG_CRISIS_VETO_BP, _Q2),
        },
        "stablecoins": pegs,
        "depeg_assets": depeg_assets,
        "kimchi": kimchi,
        "hl_btc_mark_oracle_bps": dec_str(hl_basis_bps, _Q2) if hl_basis_bps is not None else None,
        "episode_archive_count": len(episodes),
        "archive_max_peg_dev_bps": dec_str(max(peg_hist, default=_ZERO), _Q2),
        "archive_median_kimchi_bps": dec_str(_median_dec(kimchi_hist), _Q2) if kimchi_hist else None,
        "episodes": episodes,
    })


__all__ = [
    "ALLOWED_HL_POST_TYPES",
    "BINANCE_SPOT_TICKER_URL",
    "COINBASE_BTC_USD_URL",
    "DEFAULT_NOW_MS",
    "DEFAULT_TIMEOUT_S",
    "DEFILLAMA_STABLECOINS_URL",
    "DEFILLAMA_YIELDS_URL",
    "DEPEG_RUNG_CRISIS_VETO_BP",
    "DEPEG_RUNG_TRANCHE_1_BP",
    "DEPEG_RUNG_TRANCHE_2_BP",
    "DEPEG_RUNG_WATCH_BP",
    "DERIBIT_BOOK_SUMMARY_URL",
    "DERIBIT_VOL_INDEX_URL",
    "EXECUTION_MODE",
    "HL_INFO_URL",
    "HLP_VAULT_REF_SHA256",
    "KALSHI_MARKETS_URL",
    "KIMCHI_ADVISORY_ALERT_BP",
    "LIVE_ORDER_CAPABLE",
    "MAX_RESPONSE_BYTES",
    "MAX_TIMEOUT_S",
    "MIN_TIMEOUT_S",
    "OPEN_METEO_ENSEMBLE_URL",
    "ORIGIN_LIVE_PUBLIC",
    "ORIGIN_OFFLINE_AFTER_ERROR",
    "ORIGIN_OFFLINE_FALLBACK",
    "ORIGIN_PARTIAL_LIVE",
    "P15_COMPLIANCE_BOUNDARY",
    "P15_COMPLIANCE_NOTE",
    "PAPER_SHADOW_ONLY",
    "PENDLE_ACTIVE_ARB_URL",
    "PENDLE_ACTIVE_ETH_URL",
    "POLYMARKET_GAMMA_MARKETS_URL",
    "PROMOTION_CLAIM",
    "PROTOCOL_HAIRCUT_BPS",
    "PUBLIC_RECORDER_HOST_ALLOWLIST",
    "PublicRecorderError",
    "PublicTransportFn",
    "READ_ONLY_PUBLIC_DATA",
    "UPBIT_TICKER_URL",
    "WAVE",
    "assert_viewer_safe",
    "canonical_json",
    "compute_calibration_metrics_decimal",
    "compute_canonical_sha256",
    "dec_str",
    "decode_json_strict",
    "default_zero_key_transport",
    "has_raw_float",
    "parse_defi_yield_sources",
    "parse_deribit_option_surface",
    "parse_hl_l2_book",
    "record_p04_deribit_vol_surface",
    "record_p07_hl_l2_depth",
    "record_p10_defi_net_yields",
    "record_p11_weather_resolution_journal",
    "record_p15_peg_kimchi_episodes",
    "score_depeg_rung",
    "seal_recorder_payload",
    "validate_public_url",
    "validate_timeout_s",
    "verify_recorder_payload",
]
