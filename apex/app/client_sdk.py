"""Official Read-Only APEX Terminal Client SDK & Commercial White-Label Tenant Packaging Generator.

Why
---
Institutional clients, family offices, LPs, and automation scripts need a zero-dependency,
strictly read-only Python SDK to inspect APEX Terminal telemetry, L2 order-book depth,
market candles, forward ledger snapshots, and print-ready LP tear sheets — alongside a
deterministic white-label tenant bundle generator for ``state/app/brand.json``.

Security & safety guarantees (pure stdlib, strictly read-only, zero secret leakage)
-----------------------------------------------------------------------------------
1. Strictly read-only HTTP surface:
   ``ApexTerminalClient`` issues ONLY ``GET`` requests. It implements zero ``POST``,
   ``PUT``, ``PATCH``, or ``DELETE`` methods and has no order-placement, arming,
   kill-switch, or control endpoints.
2. Transport security for bearer tokens:
   ``ApexClientConfig`` strictly validates ``base_url`` and permits ONLY loopback
   ``http://127.0.0.1:...``, ``http://localhost:...``, or encrypted ``https://...``.
   Plaintext remote ``http://`` URLs (public domains, LAN IPs, Tailscale IPs, or
   lookalike hostnames like ``localhost.evil.com``) are refused before any socket
   is opened. Embedded URL credentials and query-string tokens are also refused.
3. Zero token leakage:
   Bearer tokens are sent exclusively via the ``X-APEX-Token`` header on authenticated
   routes, never appear in ``repr(config)`` or ``repr(client)``, and are scrubbed to
   ``[REDACTED]`` in every ``ApexClientError`` message and endpoint string.
4. Deterministic retry & strict schema validation:
   Transient ``502`` / ``503`` / ``504`` responses are retried deterministically using
   exponential backoff (injectable ``sleep`` and ``opener`` for 100% offline testing).
   Every JSON and HTML payload is schema-validated before being returned.
5. Injection-proof white-label tenant packaging:
   ``generate_tenant_bundle`` validates themes and hex-only CSS custom properties via
   ``apex.app.licensing``, validates commercial tiers against ``apex.app.licensing.TIERS``,
   rejects XSS/HTML/URLs/``0x`` wallet addresses in brand strings, and emits a JSON-safe
   bundle ready to drop into ``state/app/brand.json``.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import gzip
import ipaddress
import json
import math
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from . import brand as BR
from . import licensing as LIC

SDK_VERSION = "1.0.0"
RETRYABLE_STATUS_CODES = frozenset({502, 503, 504})
ALLOWED_INTERVALS: Tuple[str, ...] = ("15m", "1h", "4h", "1d")
MAX_RESPONSE_BYTES = 10 * 1024 * 1024  # 10 MiB hard ceiling on any response body

_COIN_RE = re.compile(r"^[A-Za-z0-9]{1,20}(?::[A-Za-z0-9]{1,20})?$")
_HOSTNAME_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*$"
)
_HEX6_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
_HEX3_RE = re.compile(r"^#[0-9a-fA-F]{3}$")

# Token scrubbing patterns (defense-in-depth beyond literal token replacement)
_HEADER_TOKEN_RE = re.compile(r"(?i)(x-apex-token\s*[:=]\s*)([^\s,;\"'<>]+)")
_QUERY_TOKEN_RE = re.compile(r"([?&]t=)([^&\s\"'<>]+)")

# Brand string hardening patterns (reject XSS, URLs, CSS functions, and 0x addresses)
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_FORBIDDEN_BRAND_CHAR_RE = re.compile(r"[<>`{}\\]")
_XSS_EVENT_RE = re.compile(r"(?i)\bon[a-z]{2,}\s*=")
_CSS_FUNC_RE = re.compile(r"(?i)(?:expression|url|import)\s*\(")
_WWW_URL_RE = re.compile(r"(?i)\bwww\.[a-z0-9-]+\.[a-z]{2,}")
_HEX_ADDR_OR_KEY_RE = re.compile(r"0[xX][0-9a-fA-F]{32,}")

_TIER_EDITIONS: Dict[str, str] = {
    "proprietary_desk": "Proprietary & Intafaced MM Desk",
    "hedge_fund": "Hedge Fund & Family Office Suite",
    "family_office": "Hedge Fund & Family Office Suite",
    "individual_pro": "Pro Individual Terminal",
    "lp_viewer": "LP View-Only Portal",
}


# --------------------------------------------------------------------------- Token redaction & URL validation
def _scrub_token_patterns(text: str) -> str:
    """Redact header/query token patterns even when the literal token is unknown."""
    out = _HEADER_TOKEN_RE.sub(r"\1[REDACTED]", text)
    out = _QUERY_TOKEN_RE.sub(r"\1[REDACTED]", out)
    return out


def redact_token(text: Any, token: Optional[str] = None) -> str:
    """Return stringified ``text`` with any literal or encoded ``token`` scrubbed to ``[REDACTED]``."""
    out = "" if text is None else str(text)
    if token:
        variants = {
            token,
            urllib.parse.quote(token, safe=""),
            urllib.parse.quote_plus(token),
        }
        for variant in sorted(variants, key=len, reverse=True):
            if variant:
                out = out.replace(variant, "[REDACTED]")
    return _scrub_token_patterns(out)


def validate_base_url(base_url: str) -> str:
    """Strictly validate and normalize an APEX Terminal base URL.

    Allowed schemes & hosts
    -----------------------
    - ``http://127.0.0.1[:port]``
    - ``http://localhost[:port]``
    - ``https://<valid-host-or-ip>[:port]``

    Refuses plaintext remote ``http://`` URLs, embedded credentials, query strings,
    fragments, control characters, unspecified/multicast IPs, and unsupported schemes.
    """
    if not isinstance(base_url, str):
        raise ValueError("base_url must be a string")
    raw = base_url.strip()
    if not raw:
        raise ValueError("base_url must not be empty")
    if _CONTROL_CHAR_RE.search(raw) or any(ch.isspace() for ch in raw):
        raise ValueError("base_url must not contain whitespace or control characters")

    parsed = urllib.parse.urlsplit(raw)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"unsupported URL scheme {scheme!r}; only loopback http:// or https:// is allowed")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("base_url must not contain embedded username or password credentials")
    if parsed.query or parsed.fragment:
        raise ValueError("base_url must not contain query parameters or fragments (pass tokens via config.token)")

    host = (parsed.hostname or "").lower()
    if not host:
        raise ValueError("base_url must specify a host")

    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("base_url contains an invalid port") from exc
    if port is not None and not (1 <= port <= 65535):
        raise ValueError(f"base_url port out of range: {port}")

    ip_obj: Optional[ipaddress.IPv4Address | ipaddress.IPv6Address] = None
    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        ip_obj = None

    if scheme == "http":
        is_allowed_loopback = (host == "localhost") or (
            ip_obj is not None and ip_obj == ipaddress.IPv4Address("127.0.0.1")
        )
        if not is_allowed_loopback:
            raise ValueError(
                "unencrypted remote http:// base_url is forbidden; use https:// for remote hosts "
                "or http://127.0.0.1 / http://localhost for local loopback"
            )
    else:
        if ip_obj is not None:
            if ip_obj.is_unspecified or ip_obj.is_multicast:
                raise ValueError(f"disallowed IP address for https:// base_url: {host!r}")
        elif not _HOSTNAME_RE.fullmatch(host):
            raise ValueError(f"invalid hostname in base_url: {host!r}")

    path = parsed.path.rstrip("/")
    if path and (".." in path.split("/") or "//" in path):
        raise ValueError("base_url path must not contain traversal segments")

    netloc_host = f"[{host}]" if isinstance(ip_obj, ipaddress.IPv6Address) else host
    netloc = f"{netloc_host}:{port}" if port is not None else netloc_host
    return f"{scheme}://{netloc}{path}"


# --------------------------------------------------------------------------- Exceptions & config dataclasses
@dataclass
class ApexClientError(Exception):
    """Structured client error with guaranteed token redaction."""

    message: str
    status_code: Optional[int] = None
    endpoint: Optional[str] = None
    attempts: int = 1
    retryable: bool = False

    def __post_init__(self) -> None:
        self.message = _scrub_token_patterns(str(self.message))
        if self.endpoint is not None:
            self.endpoint = _scrub_token_patterns(str(self.endpoint))
        super().__init__(self.message)

    def __str__(self) -> str:
        parts = [self.message]
        if self.status_code is not None:
            parts.append(f"status={self.status_code}")
        if self.endpoint:
            parts.append(f"endpoint={self.endpoint}")
        if self.attempts > 1:
            parts.append(f"attempts={self.attempts}")
        return " | ".join(parts)


@dataclass(frozen=True)
class ApexClientConfig:
    """Validated configuration for ``ApexTerminalClient``.

    Security invariants
    -------------------
    - ``base_url`` allows ONLY ``http://127.0.0.1:...``, ``http://localhost:...``, or ``https://...``.
    - ``token`` is excluded from ``__repr__`` / ``__str__`` and rejected if it contains CR/LF.
    """

    base_url: str
    token: str = field(default="", repr=False)
    timeout_s: float = 10.0
    max_retries: int = 2
    backoff_s: float = 0.25
    user_agent: str = f"APEX-Terminal-SDK/{SDK_VERSION}"

    def __post_init__(self) -> None:
        normalized_url = validate_base_url(self.base_url)
        object.__setattr__(self, "base_url", normalized_url)

        if not isinstance(self.token, str):
            raise ValueError("token must be a string")
        if _CONTROL_CHAR_RE.search(self.token):
            raise ValueError("token must not contain control characters or newlines")
        object.__setattr__(self, "token", self.token.strip())

        if isinstance(self.timeout_s, bool) or not isinstance(self.timeout_s, (int, float)):
            raise ValueError("timeout_s must be a finite positive number")
        timeout_f = float(self.timeout_s)
        if not math.isfinite(timeout_f) or timeout_f <= 0.0 or timeout_f > 120.0:
            raise ValueError("timeout_s must be between 0 (exclusive) and 120 seconds")
        object.__setattr__(self, "timeout_s", timeout_f)

        if isinstance(self.max_retries, bool) or not isinstance(self.max_retries, int):
            raise ValueError("max_retries must be an integer")
        if self.max_retries < 0 or self.max_retries > 5:
            raise ValueError("max_retries must be between 0 and 5")

        if isinstance(self.backoff_s, bool) or not isinstance(self.backoff_s, (int, float)):
            raise ValueError("backoff_s must be a finite non-negative number")
        backoff_f = float(self.backoff_s)
        if not math.isfinite(backoff_f) or backoff_f < 0.0 or backoff_f > 30.0:
            raise ValueError("backoff_s must be between 0 and 30 seconds")
        object.__setattr__(self, "backoff_s", backoff_f)

        if not isinstance(self.user_agent, str) or not self.user_agent.strip() or _CONTROL_CHAR_RE.search(self.user_agent):
            raise ValueError("user_agent must be a non-empty single-line string")
        object.__setattr__(self, "user_agent", self.user_agent.strip()[:120])

    def __repr__(self) -> str:
        tok_label = "[REDACTED]" if self.token else ""
        return (
            f"ApexClientConfig(base_url={self.base_url!r}, token={tok_label!r}, "
            f"timeout_s={self.timeout_s!r}, max_retries={self.max_retries!r}, "
            f"backoff_s={self.backoff_s!r})"
        )

    def __str__(self) -> str:
        return self.__repr__()


# --------------------------------------------------------------------------- No-redirect HTTPS handler & client
class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse HTTP redirects so bearer tokens can never be bounced to untrusted or plaintext hosts."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            "HTTP redirects are disabled by ApexTerminalClient",
            headers,
            fp,
        )


def _is_finite_number(val: Any) -> bool:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return False
    return math.isfinite(float(val))


def _validate_coin(coin: str) -> str:
    if not isinstance(coin, str):
        raise ValueError("coin must be a string")
    cleaned = coin.strip()
    if cleaned.endswith(" spot"):
        cleaned = cleaned[:-5].strip()
    if not _COIN_RE.fullmatch(cleaned):
        raise ValueError(f"invalid coin identifier: {coin!r}")
    return cleaned


def _validate_interval(interval: str) -> str:
    if not isinstance(interval, str):
        raise ValueError("interval must be a string")
    cleaned = interval.strip()
    if cleaned not in ALLOWED_INTERVALS:
        raise ValueError(f"unsupported interval {interval!r}; expected one of {', '.join(ALLOWED_INTERVALS)}")
    return cleaned


class ApexTerminalClient:
    """Strictly read-only HTTP GET client for APEX Control Center / Terminal.

    Zero ``POST`` / order / control methods exist on this class.
    """

    READ_ONLY: bool = True
    ALLOWED_METHODS: Tuple[str, ...] = ("GET",)

    def __init__(
        self,
        config: ApexClientConfig,
        *,
        opener: Optional[Any] = None,
        sleep: Callable[[float], None] = time.sleep,
        ssl_context: Optional[ssl.SSLContext] = None,
    ) -> None:
        if not isinstance(config, ApexClientConfig):
            raise TypeError("config must be an ApexClientConfig instance")
        self._config = config
        self._opener = opener
        self._sleep = sleep
        if opener is None:
            ctx = ssl_context or ssl.create_default_context()
            self._default_opener: Optional[urllib.request.OpenerDirector] = urllib.request.build_opener(
                _NoRedirectHandler(),
                urllib.request.HTTPSHandler(context=ctx),
            )
        else:
            self._default_opener = None

    @property
    def config(self) -> ApexClientConfig:
        return self._config

    @property
    def base_url(self) -> str:
        return self._config.base_url

    def __repr__(self) -> str:
        tok_label = "[REDACTED]" if self._config.token else ""
        return (
            f"ApexTerminalClient(base_url={self._config.base_url!r}, "
            f"token={tok_label!r}, read_only={self.READ_ONLY!r})"
        )

    def __str__(self) -> str:
        return self.__repr__()

    # ------------------------------------------------------------------ Internal GET transport
    def _error(
        self,
        message: str,
        *,
        status_code: Optional[int] = None,
        endpoint: Optional[str] = None,
        attempts: int = 1,
        retryable: bool = False,
    ) -> ApexClientError:
        tok = self._config.token
        return ApexClientError(
            message=redact_token(message, tok),
            status_code=status_code,
            endpoint=redact_token(endpoint, tok) if endpoint is not None else None,
            attempts=attempts,
            retryable=retryable,
        )

    def _invoke_opener(self, req: urllib.request.Request) -> Any:
        if self._opener is not None:
            open_fn = getattr(self._opener, "open", None)
            if callable(open_fn):
                return open_fn(req, timeout=self._config.timeout_s)
            if callable(self._opener):
                return self._opener(req, timeout=self._config.timeout_s)
            raise TypeError("opener must be callable or expose an .open(request, timeout=...) method")
        assert self._default_opener is not None
        return self._default_opener.open(req, timeout=self._config.timeout_s)

    def _read_bounded(self, stream: Any, endpoint: str, attempts: int) -> bytes:
        try:
            raw = stream.read(MAX_RESPONSE_BYTES + 1)
        except TypeError:
            raw = stream.read()
        if isinstance(raw, str):
            raw = raw.encode("utf-8")
        if not isinstance(raw, (bytes, bytearray)):
            raise self._error("unexpected non-bytes response payload", endpoint=endpoint, attempts=attempts)
        if len(raw) > MAX_RESPONSE_BYTES:
            raise self._error(
                f"response exceeded maximum allowed size ({MAX_RESPONSE_BYTES} bytes)",
                endpoint=endpoint,
                attempts=attempts,
            )
        return bytes(raw)

    @staticmethod
    def _extract_headers(headers_obj: Any) -> Dict[str, str]:
        if headers_obj is None:
            return {}
        if hasattr(headers_obj, "items"):
            return {str(k).lower(): str(v) for k, v in headers_obj.items()}
        return {}

    def _get_bytes(
        self,
        path: str,
        *,
        query: Optional[Mapping[str, str]] = None,
        require_auth: bool = True,
        accept: str = "application/json",
    ) -> Tuple[int, Dict[str, str], bytes]:
        if not path.startswith("/"):
            raise ValueError("endpoint path must start with '/'")
        if require_auth and not self._config.token:
            raise self._error(
                "authentication token is required for this endpoint",
                status_code=401,
                endpoint=path,
                attempts=0,
            )

        endpoint = path
        if query:
            qs = urllib.parse.urlencode(list(query.items()))
            endpoint = f"{path}?{qs}"
        url = f"{self._config.base_url}{endpoint}"

        headers: Dict[str, str] = {
            "Accept": accept,
            "Accept-Encoding": "identity",
            "User-Agent": self._config.user_agent,
        }
        if require_auth:
            headers["X-APEX-Token"] = self._config.token

        max_attempts = 1 + self._config.max_retries
        for attempt in range(1, max_attempts + 1):
            req = urllib.request.Request(url, data=None, headers=headers, method="GET")
            try:
                resp = self._invoke_opener(req)
                try:
                    status = int(getattr(resp, "status", None) or resp.getcode())
                    resp_headers = self._extract_headers(getattr(resp, "headers", None))
                    body = self._read_bounded(resp, path, attempt)
                finally:
                    close_fn = getattr(resp, "close", None)
                    if callable(close_fn):
                        close_fn()
            except urllib.error.HTTPError as exc:
                status = int(getattr(exc, "code", 0) or 0)
                detail = ""
                try:
                    raw_err = exc.read(4096)
                    if isinstance(raw_err, bytes):
                        detail = raw_err.decode("utf-8", errors="replace").strip()
                    elif isinstance(raw_err, str):
                        detail = raw_err.strip()
                except Exception:
                    detail = ""
                finally:
                    try:
                        exc.close()
                    except Exception:
                        pass

                reason = str(getattr(exc, "reason", "") or detail or "HTTP error")
                if status in RETRYABLE_STATUS_CODES and attempt < max_attempts:
                    delay = self._config.backoff_s * (2 ** (attempt - 1))
                    self._sleep(delay)
                    continue
                msg = f"HTTP {status} error: {reason}"
                if detail and detail != reason:
                    msg = f"{msg} ({detail[:240]})"
                raise self._error(
                    msg,
                    status_code=status,
                    endpoint=path,
                    attempts=attempt,
                    retryable=status in RETRYABLE_STATUS_CODES,
                ) from None
            except urllib.error.URLError as exc:
                raise self._error(
                    f"connection error: {exc.reason}",
                    status_code=None,
                    endpoint=path,
                    attempts=attempt,
                    retryable=False,
                ) from None
            except ApexClientError:
                raise
            except (TimeoutError, OSError) as exc:
                raise self._error(
                    f"transport error ({type(exc).__name__}): {exc}",
                    status_code=None,
                    endpoint=path,
                    attempts=attempt,
                    retryable=False,
                ) from None

            if status in RETRYABLE_STATUS_CODES:
                if attempt < max_attempts:
                    delay = self._config.backoff_s * (2 ** (attempt - 1))
                    self._sleep(delay)
                    continue
                snippet = body[:240].decode("utf-8", errors="replace").strip()
                msg = f"HTTP {status} transient error after {attempt} attempts"
                if snippet:
                    msg = f"{msg}: {snippet}"
                raise self._error(
                    msg,
                    status_code=status,
                    endpoint=path,
                    attempts=attempt,
                    retryable=True,
                )

            if status != 200:
                snippet = body[:240].decode("utf-8", errors="replace").strip()
                msg = f"HTTP {status} error"
                if snippet:
                    msg = f"{msg}: {snippet}"
                raise self._error(
                    msg,
                    status_code=status,
                    endpoint=path,
                    attempts=attempt,
                    retryable=False,
                )

            if resp_headers.get("content-encoding", "").lower() == "gzip":
                try:
                    body = gzip.decompress(body)
                except OSError as exc:
                    raise self._error(
                        f"failed to decode gzip response: {exc}",
                        status_code=status,
                        endpoint=path,
                        attempts=attempt,
                    ) from None
                if len(body) > MAX_RESPONSE_BYTES:
                    raise self._error(
                        f"decompressed response exceeded maximum allowed size ({MAX_RESPONSE_BYTES} bytes)",
                        status_code=status,
                        endpoint=path,
                        attempts=attempt,
                    )

            return status, resp_headers, body

        raise self._error("request failed after exhausting retries", endpoint=path, attempts=max_attempts, retryable=True)

    def _get_json(
        self,
        path: str,
        *,
        query: Optional[Mapping[str, str]] = None,
        require_auth: bool = True,
    ) -> Dict[str, Any]:
        status, headers, body = self._get_bytes(
            path,
            query=query,
            require_auth=require_auth,
            accept="application/json",
        )
        ctype = headers.get("content-type", "")
        if ctype and "json" not in ctype.lower():
            raise self._error(
                f"expected JSON response content-type, got {ctype!r}",
                status_code=status,
                endpoint=path,
            )
        try:
            decoded = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise self._error(
                f"invalid JSON payload: {exc}",
                status_code=status,
                endpoint=path,
            ) from None
        if not isinstance(decoded, dict):
            raise self._error(
                f"expected JSON object from {path}, got {type(decoded).__name__}",
                status_code=status,
                endpoint=path,
            )
        return decoded

    # ------------------------------------------------------------------ Public read-only API methods
    def ping(self) -> Dict[str, Any]:
        """Read ``GET /api/ping`` health metadata (public route; bearer token is not transmitted)."""
        data = self._get_json("/api/ping", require_auth=False)
        app_name = data.get("app")
        version = data.get("version")
        if app_name != "apex-control-center" or not isinstance(version, str) or not version.strip():
            raise self._error(
                "invalid /api/ping schema: expected app='apex-control-center' and non-empty string version",
                status_code=200,
                endpoint="/api/ping",
            )
        return data

    def get_page(self) -> Dict[str, Any]:
        """Read ``GET /api/apex2`` unified terminal telemetry snapshot."""
        data = self._get_json("/api/apex2", require_auth=True)
        if not isinstance(data.get("at"), str) or not data["at"].strip():
            raise self._error(
                "invalid /api/apex2 schema: missing string timestamp 'at'",
                status_code=200,
                endpoint="/api/apex2",
            )
        if not isinstance(data.get("venues"), list):
            raise self._error(
                "invalid /api/apex2 schema: missing list field 'venues'",
                status_code=200,
                endpoint="/api/apex2",
            )
        if "trials" in data and (isinstance(data["trials"], bool) or not isinstance(data["trials"], int)):
            raise self._error(
                "invalid /api/apex2 schema: 'trials' must be an integer",
                status_code=200,
                endpoint="/api/apex2",
            )
        return data

    def get_depth(self, coin: str) -> Dict[str, Any]:
        """Read ``GET /api/depth?coin=<coin>`` public L2 order-book depth & microstructure analytics."""
        clean_coin = _validate_coin(coin)
        data = self._get_json("/api/depth", query={"coin": clean_coin}, require_auth=True)
        ok = data.get("ok")
        if not isinstance(ok, bool) or not isinstance(data.get("coin"), str):
            raise self._error(
                "invalid /api/depth schema: expected boolean 'ok' and string 'coin'",
                status_code=200,
                endpoint="/api/depth",
            )
        if ok:
            for side in ("bids", "asks"):
                levels = data.get(side)
                if not isinstance(levels, list):
                    raise self._error(
                        f"invalid /api/depth schema: expected list for {side!r}",
                        status_code=200,
                        endpoint="/api/depth",
                    )
                for lvl in levels:
                    if (
                        not isinstance(lvl, list)
                        or len(lvl) < 2
                        or not _is_finite_number(lvl[0])
                        or not _is_finite_number(lvl[1])
                    ):
                        raise self._error(
                            f"invalid /api/depth schema: malformed price level in {side!r}",
                            status_code=200,
                            endpoint="/api/depth",
                        )
        else:
            if not isinstance(data.get("error"), str):
                raise self._error(
                    "invalid /api/depth schema: ok=False payload must include string 'error'",
                    status_code=200,
                    endpoint="/api/depth",
                )
        return data

    def get_candles(self, coin: str, interval: str = "1h") -> Dict[str, Any]:
        """Read ``GET /api/candles?coin=<coin>&interval=<interval>`` OHLCV market candles."""
        clean_coin = _validate_coin(coin)
        clean_interval = _validate_interval(interval)
        data = self._get_json(
            "/api/candles",
            query={"coin": clean_coin, "interval": clean_interval},
            require_auth=True,
        )
        ok = data.get("ok")
        if (
            not isinstance(ok, bool)
            or not isinstance(data.get("coin"), str)
            or not isinstance(data.get("interval"), str)
        ):
            raise self._error(
                "invalid /api/candles schema: expected boolean 'ok', string 'coin', and string 'interval'",
                status_code=200,
                endpoint="/api/candles",
            )
        if ok:
            bars = data.get("candles")
            if not isinstance(bars, list):
                raise self._error(
                    "invalid /api/candles schema: expected list 'candles'",
                    status_code=200,
                    endpoint="/api/candles",
                )
            for bar in bars:
                if (
                    not isinstance(bar, list)
                    or len(bar) != 6
                    or isinstance(bar[0], bool)
                    or not isinstance(bar[0], int)
                    or not all(_is_finite_number(x) for x in bar[1:])
                ):
                    raise self._error(
                        "invalid /api/candles schema: each candle must be [t_ms:int, o, h, l, c, v]",
                        status_code=200,
                        endpoint="/api/candles",
                    )
        else:
            if not isinstance(data.get("error"), str):
                raise self._error(
                    "invalid /api/candles schema: ok=False payload must include string 'error'",
                    status_code=200,
                    endpoint="/api/candles",
                )
        return data

    def get_tearsheet_html(self) -> str:
        """Read ``GET /tearsheet.html`` self-contained, address-scrubbed LP executive tear sheet."""
        status, headers, body = self._get_bytes(
            "/tearsheet.html",
            require_auth=True,
            accept="text/html; charset=utf-8",
        )
        ctype = headers.get("content-type", "")
        if ctype and "text/html" not in ctype.lower():
            raise self._error(
                f"expected text/html response from /tearsheet.html, got {ctype!r}",
                status_code=status,
                endpoint="/tearsheet.html",
            )
        try:
            doc = body.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise self._error(
                f"invalid UTF-8 HTML payload from /tearsheet.html: {exc}",
                status_code=status,
                endpoint="/tearsheet.html",
            ) from None
        head = doc.lstrip()[:256].lower()
        if not doc.strip() or ("<!doctype html" not in head and "<html" not in head):
            raise self._error(
                "invalid /tearsheet.html payload: expected HTML document",
                status_code=status,
                endpoint="/tearsheet.html",
            )
        return doc

    def get_ledger_snapshot(self) -> Dict[str, Any]:
        """Read forward cryptographic ledger snapshot from ``GET /api/apex2``.

        Works for both owner tokens and view-only LP tokens: when connected with a
        viewer token, ``server.for_viewer()`` omits the owner-only treasury ``ledger``
        while preserving ``investor_tearsheet`` cryptographic chain metadata.
        """
        page = self.get_page()
        ts = page.get("investor_tearsheet")
        if not isinstance(ts, dict):
            raise self._error(
                "invalid /api/apex2 schema: missing object 'investor_tearsheet'",
                status_code=200,
                endpoint="/api/apex2",
            )
        ledger_present = ts.get("ledger_present")
        ledger_lines = ts.get("ledger_lines")
        if not isinstance(ledger_present, bool):
            raise self._error(
                "invalid ledger snapshot schema: 'ledger_present' must be boolean",
                status_code=200,
                endpoint="/api/apex2",
            )
        if isinstance(ledger_lines, bool) or not isinstance(ledger_lines, int) or ledger_lines < 0:
            raise self._error(
                "invalid ledger snapshot schema: 'ledger_lines' must be a non-negative integer",
                status_code=200,
                endpoint="/api/apex2",
            )
        raw_books = ts.get("ledger_books", [])
        if not isinstance(raw_books, list) or not all(isinstance(b, str) for b in raw_books):
            raise self._error(
                "invalid ledger snapshot schema: 'ledger_books' must be a list of strings",
                status_code=200,
                endpoint="/api/apex2",
            )

        treasury = page.get("ledger") if isinstance(page.get("ledger"), dict) else None
        return {
            "at": ts.get("at") or page.get("at"),
            "ledger_present": ledger_present,
            "ledger_lines": ledger_lines,
            "ledger_books": list(raw_books),
            "ledger_first_t": ts.get("ledger_first_t"),
            "ledger_last_t": ts.get("ledger_last_t"),
            "ledger_head_prefix": ts.get("ledger_head_prefix"),
            "fills_chaining_on": bool(ts.get("fills_chaining_on", False)),
            "anchors": ts.get("anchors"),
            "custody": ts.get("custody"),
            "treasury_ledger_visible": treasury is not None,
            "treasury_ledger": treasury,
        }


# --------------------------------------------------------------------------- Commercial white-label tenant generator
def _validate_brand_string(field_name: str, value: Any, *, max_len: int) -> str:
    """Strictly validate a white-label brand string, rejecting XSS, URLs, and 0x addresses."""
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string")
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_name} must not be empty")
    if len(cleaned) > max_len:
        raise ValueError(f"{field_name} exceeds maximum length of {max_len} characters")
    if _CONTROL_CHAR_RE.search(cleaned):
        raise ValueError(f"{field_name} must not contain control characters or newlines")
    if _FORBIDDEN_BRAND_CHAR_RE.search(cleaned):
        raise ValueError(f"{field_name} contains disallowed HTML/script characters")
    if _XSS_EVENT_RE.search(cleaned):
        raise ValueError(f"{field_name} contains disallowed inline event handler pattern")
    if _CSS_FUNC_RE.search(cleaned):
        raise ValueError(f"{field_name} contains disallowed CSS function pattern")
    if _HEX_ADDR_OR_KEY_RE.search(cleaned):
        raise ValueError(f"{field_name} must not contain 0x wallet addresses or hex keys")
    if _WWW_URL_RE.search(cleaned) or LIC.scrub_sensitive_text(cleaned) != cleaned:
        raise ValueError(f"{field_name} must not contain external URLs, executable schemes, or 0x addresses")
    return cleaned


def _expand_hex6(hex_color: str) -> str:
    """Convert validated #RGB or #RRGGBB hex string to lowercase #rrggbb for brand.py compatibility."""
    s = hex_color.strip().lower()
    if _HEX6_RE.fullmatch(s):
        return s
    if _HEX3_RE.fullmatch(s):
        return "#" + "".join(ch * 2 for ch in s[1:])
    raise ValueError(f"invalid hex color: {hex_color!r}")


def _derive_short_name(product_name: str, firm_name: str) -> str:
    tokens = re.findall(r"[A-Za-z0-9]+", product_name) or re.findall(r"[A-Za-z0-9]+", firm_name)
    if not tokens:
        return "APEX"
    first = tokens[0].upper()
    return first[:16]


def _build_deployment_checklist(
    *,
    firm_name: str,
    theme_id: str,
    tier: str,
    edition: str,
) -> List[Dict[str, Any]]:
    return [
        {
            "step": 1,
            "id": "write_brand_json",
            "title": "Install validated white-label brand configuration",
            "target": "state/app/brand.json",
            "detail": (
                f"Write bundle['brand_json'] for {firm_name} ({edition}, theme={theme_id}) to "
                "state/app/brand.json; never store tokens, keys, or external URLs in brand.json."
            ),
        },
        {
            "step": 2,
            "id": "start_loopback_server",
            "title": "Start APEX Control Center bound strictly to loopback",
            "target": "127.0.0.1:8765 (PC) or 127.0.0.1:8766 (VPS compose --profile app)",
            "detail": (
                "Launch `python -m apex.app.server --port 8765` on PC or "
                "`docker compose -f deploy/compose.yml --profile app up -d app` on VPS with unique APEX_HOST_ID."
            ),
        },
        {
            "step": 3,
            "id": "configure_tailscale_https",
            "title": "Expose privately over Tailscale Serve HTTPS (never Funnel, zero public ports)",
            "target": "state/app/remote.json",
            "detail": (
                "Run `tailscale serve --bg http://127.0.0.1:8765` (or :8766 on VPS) and allowlist "
                "the tailnet FQDN in state/app/remote.json."
            ),
        },
        {
            "step": 4,
            "id": "provision_lp_viewers",
            "title": "Provision per-recipient read-only LP/team viewer links",
            "target": "state/app/viewers.json",
            "detail": (
                f"Create named viewer tokens via Control Center Phones page or apex.app.remote.add_viewer(); "
                f"tier={tier!r} enforces fail-closed can_control=False on every viewer/LP session."
            ),
        },
        {
            "step": 5,
            "id": "verify_readonly_sdk_and_tearsheet",
            "title": "Verify read-only SDK connectivity, CSP headers, and LP tear sheet",
            "target": "/api/ping, /api/apex2, /tearsheet.html",
            "detail": (
                "Run ApexTerminalClient over https://<host>.<tailnet>.ts.net with a viewer token, "
                "confirm /tearsheet.html renders zero external assets, and verify POST /api/control returns 403."
            ),
        },
    ]


def generate_tenant_bundle(
    firm_name: str,
    product_name: str,
    tagline: str,
    theme_id: str = "obsidian-acid",
    tier: str = "family_office",
    accent_hex: Optional[str] = None,
    css_overrides: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Generate a strictly validated, JSON-safe commercial white-label tenant bundle.

    Parameters
    ----------
    firm_name:
        Institutional firm or desk name (max 80 chars, no HTML/XSS/URLs/0x addresses).
    product_name:
        White-label terminal display name (max 60 chars, no HTML/XSS/URLs/0x addresses).
    tagline:
        Executive masthead subtitle (max 120 chars, no HTML/XSS/URLs/0x addresses).
    theme_id:
        Named preset from ``apex.app.licensing.THEME_PRESETS``.
    tier:
        Commercial tier from ``apex.app.licensing.TIERS``.
    accent_hex:
        Optional primary accent hex override (``#RGB`` or ``#RRGGBB``), applied to
        ``--accent`` and ``--acid`` after strict validation via ``licensing.validate_theme_vars``.
    css_overrides:
        Optional mapping of allowlisted CSS custom properties to hex color strings,
        strictly validated via ``apex.app.licensing.validate_theme_vars``.

    Returns
    -------
    dict
        Turnkey JSON-safe dictionary containing ``brand_json``, ``theme_css``,
        ``workspace_policy``, and ``deployment_checklist``.
    """
    clean_firm = _validate_brand_string("firm_name", firm_name, max_len=80)
    clean_product = _validate_brand_string("product_name", product_name, max_len=60)
    clean_tagline = _validate_brand_string("tagline", tagline, max_len=120)

    if not isinstance(tier, str) or not tier.strip():
        raise ValueError(f"invalid commercial tier: {tier!r}; expected one of {list(LIC.TIERS)}")
    norm_tier = tier.strip().lower()
    if norm_tier not in LIC.TIERS:
        raise ValueError(f"invalid commercial tier: {tier!r}; expected one of {list(LIC.TIERS)}")

    merged_overrides: Dict[str, str] = {}
    if accent_hex is not None:
        validated_accent = LIC.validate_theme_vars({"--accent": accent_hex, "--acid": accent_hex})
        merged_overrides.update(validated_accent)

    if css_overrides is not None:
        validated_css = LIC.validate_theme_vars(css_overrides)
        merged_overrides.update(validated_css)

    # Validates theme_id and merged hex-only CSS variables through apex.app.licensing.
    theme = LIC.get_theme_preset(theme_id, overrides=merged_overrides or None)
    theme_css = LIC.render_theme_css(theme["id"], overrides=merged_overrides or None)

    lic_cfg: Dict[str, Any] = {
        "tier": norm_tier,
        "active": True,
        "theme": theme["id"],
        "brand_name": clean_firm,
    }
    owner_policy = LIC.resolve_workspace(lic_cfg, "owner")
    viewer_policy = LIC.resolve_workspace(lic_cfg, "viewer")
    lp_policy = LIC.resolve_workspace(lic_cfg, "lp_viewer")

    # Defense-in-depth fail-closed assertions.
    if viewer_policy["can_control"] or lp_policy["can_control"]:
        raise RuntimeError("licensing invariant violated: viewer/LP policy must enforce can_control=False")

    edition_label = _TIER_EDITIONS[norm_tier]
    accent_6 = _expand_hex6(theme["css_vars"]["--accent"])
    accent_alt_6 = _expand_hex6(theme["css_vars"].get("--accent2") or BR.DEFAULT_BRAND["accent_alt"])
    short_name = _derive_short_name(clean_product, clean_firm)

    brand_json: Dict[str, Any] = {
        "product_name": clean_product,
        "short_name": short_name,
        "tagline": clean_tagline,
        "organization": clean_firm,
        "firm_name": clean_firm,
        "edition": edition_label,
        "tier": norm_tier,
        "theme": theme["id"],
        "accent": accent_6,
        "accent_alt": accent_alt_6,
        "css_vars": dict(theme["css_vars"]),
        "white_label_ready": bool(owner_policy["capabilities"]["can_white_label"]),
    }

    workspace_policy: Dict[str, Any] = {
        "tier": norm_tier,
        "edition": edition_label,
        "theme_id": theme["id"],
        "theme_label": theme["label"],
        "owner": owner_policy,
        "viewer": viewer_policy,
        "lp_viewer": lp_policy,
        "fail_closed_invariants": {
            "viewer_can_control": False,
            "lp_can_control": False,
            "sdk_read_only": True,
            "csp_zero_cdn": True,
            "hex_only_css_vars": True,
        },
    }

    deployment_checklist = _build_deployment_checklist(
        firm_name=clean_firm,
        theme_id=theme["id"],
        tier=norm_tier,
        edition=edition_label,
    )

    return {
        "brand_json": brand_json,
        "theme_css": theme_css,
        "workspace_policy": workspace_policy,
        "deployment_checklist": deployment_checklist,
    }


__all__ = [
    "ALLOWED_INTERVALS",
    "ApexClientConfig",
    "ApexClientError",
    "ApexTerminalClient",
    "MAX_RESPONSE_BYTES",
    "RETRYABLE_STATUS_CODES",
    "SDK_VERSION",
    "generate_tenant_bundle",
    "redact_token",
    "validate_base_url",
]
