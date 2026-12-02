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
5. Edition 3 ``APEX TERMINAL`` licensee firewall (Waves 41-D / 42-A / 44-C):
   ``TerminalEditionClient`` checks every request path BEFORE a socket is opened and sends
   ``X-APEX-Edition: terminal`` on every request (alongside ``X-APEX-Token`` on authenticated routes).
   Owner routes (``/api/admin/*``, ``/api/controls``, ``/api/phone``, ``/api/logs``, ``/api/audit``,
   ``/api/services`` ...) and everything outside the 7-route ``LICENSED_TERMINAL_ENDPOINTS`` allowlist
   (``/api/ping``, ``/api/candles``, ``/api/depth``, ``/api/options``, ``/api/stream``, ``/api/apex2``,
   ``/api/overview``) raise ``PermissionError`` (default deny, escapes and traversal normalised first).
   Its licensed reads are live candles, L2 depth + server-side microstructure, 24 h movers, real-time
   SSE market ticks (``stream_market_ticks``), the options vol surface, the public market overview, and
   the public USD rate map; ``estimate_execution_algo`` is an offline 6-algo cost MODEL
   (TWAP/VWAP/IS/POV/ICEBERG/SOR) that sends nothing.
6. Injection-proof white-label tenant packaging:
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
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Tuple

from . import brand as BR
from . import licensing as LIC

SDK_VERSION = "1.2.0"
RETRYABLE_STATUS_CODES = frozenset({502, 503, 504})
ALLOWED_INTERVALS: Tuple[str, ...] = ("15m", "1h", "4h", "1d")
MAX_RESPONSE_BYTES = 10 * 1024 * 1024  # 10 MiB hard ceiling on any response body
MAX_SSE_LINE_BYTES = 2 * 1024 * 1024   # 2 MiB hard ceiling on any single SSE frame line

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

    def _invoke_opener(self, req: urllib.request.Request, *, timeout: Optional[float] = None) -> Any:
        eff_timeout = self._config.timeout_s if timeout is None else timeout
        if self._opener is not None:
            open_fn = getattr(self._opener, "open", None)
            if callable(open_fn):
                return open_fn(req, timeout=eff_timeout)
            if callable(self._opener):
                return self._opener(req, timeout=eff_timeout)
            raise TypeError("opener must be callable or expose an .open(request, timeout=...) method")
        assert self._default_opener is not None
        return self._default_opener.open(req, timeout=eff_timeout)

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

    def _default_headers(self, *, require_auth: bool, accept: str) -> Dict[str, str]:
        headers: Dict[str, str] = {
            "Accept": accept,
            "Accept-Encoding": "identity",
            "User-Agent": self._config.user_agent,
        }
        if require_auth:
            headers["X-APEX-Token"] = self._config.token
        return headers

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

        headers = self._default_headers(require_auth=require_auth, accept=accept)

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


# --------------------------------------------------------------------------- Edition 3 "APEX TERMINAL" licensee client
# Owner-only (or write) routes a licensed Terminal client must never reach. Matched on whole path segments after
# normalisation, so "/api/logs" also refuses "/api/logs/x" and "/API/%4Cogs" but not "/api/logsx".
OWNER_ONLY_PATH_PREFIXES: Tuple[str, ...] = (
    "/api/admin",
    "/api/controls",
    "/api/control",
    "/api/pods",
    "/api/phone",
    "/api/logs",
    "/api/log",
    "/api/audit",
    "/api/services",
    "/api/docs",
    "/api/doc",
    "/api/latency",
    "/api/account",
    "/api/testnet",
    "/api/mainnet",
    "/api/desk",
    "/api/runner",
    "/api/runners",
    "/api/portfolio",
    "/api/liquidity",
    "/api/builder",
)

# The only routes a Terminal licensee's client may call (aligned with Wave 42-A server LICENSED_ALLOWED_GET_PATHS).
# Anything else is refused before a socket is opened.
LICENSED_TERMINAL_ENDPOINTS: Tuple[str, ...] = (
    "/api/ping",       # public health
    "/api/candles",    # live OHLCV candles
    "/api/depth",      # L2 depth + server-side microstructure
    "/api/options",    # options vol surface
    "/api/stream",     # real-time SSE ticks & ?once=1 public market snapshot
    "/api/apex2",      # carries the public USD rate map: only that subtree is returned
    "/api/overview",   # public terminal overview (version, now, edition, usd_rate_map)
)

_MAX_PATH_DECODE_ROUNDS = 3
_SAFE_PATH_RE = re.compile(r"^/[a-z0-9_./-]*$")


class LicensedEndpointError(PermissionError):
    """Raised before any network I/O when a Terminal licensee's client is pointed at a route it may not use."""

    def __init__(self, path: str, reason: str) -> None:
        self.path = path
        self.reason = reason
        super().__init__(f"endpoint {path!r} refused for APEX TERMINAL licensee: {reason}")


def _normalise_request_path(path: Any) -> str:
    """Canonical lower-case path of a request target for firewall matching (query/fragment dropped, escapes decoded)."""
    if not isinstance(path, str) or not path:
        raise LicensedEndpointError(str(path)[:80], "endpoint path must be a non-empty string")
    raw = path.split("#", 1)[0].split("?", 1)[0]
    decoded = raw
    for _ in range(_MAX_PATH_DECODE_ROUNDS):
        nxt = urllib.parse.unquote(decoded)
        if nxt == decoded:
            break
        decoded = nxt
    if _CONTROL_CHAR_RE.search(decoded) or "\\" in decoded or ";" in decoded:
        raise LicensedEndpointError(raw[:80], "endpoint path contains control, backslash or parameter characters")
    segments = decoded.lower().split("/")
    if ".." in segments or "." in segments:
        raise LicensedEndpointError(raw[:80], "endpoint path must not contain traversal segments")
    canon = "/" + "/".join(s for s in segments if s)
    if not _SAFE_PATH_RE.fullmatch(canon):
        raise LicensedEndpointError(raw[:80], "endpoint path contains characters outside the licensed alphabet")
    return canon


def _path_matches(canon: str, prefix: str) -> bool:
    return canon == prefix or canon.startswith(prefix + "/")


def check_licensed_endpoint(path: Any) -> str:
    """Return the canonical path if a Terminal licensee may call it; raise ``PermissionError`` otherwise.

    Owner routes (``/api/admin/*``, ``/api/controls``, ``/api/phone``, ``/api/logs``, ``/api/audit``,
    ``/api/services`` ...) get an explicit owner-only refusal; every other route outside
    ``LICENSED_TERMINAL_ENDPOINTS`` is refused as unlicensed (default deny).
    """
    canon = _normalise_request_path(path)
    for prefix in OWNER_ONLY_PATH_PREFIXES:
        if _path_matches(canon, prefix):
            raise LicensedEndpointError(canon, "owner-only route: never available to licensee clients")
    if canon not in LICENSED_TERMINAL_ENDPOINTS:
        raise LicensedEndpointError(canon, "not in the APEX TERMINAL licensed endpoint allowlist")
    return canon


# --- Client-side execution-cost model (mirrors static/v2/edition_studio.js computeAlgoPlan; a MODEL, never a quote).
_ALGO_MODEL: Dict[str, Dict[str, Any]] = {
    "twap": {"code": "TWAP", "impact": 1.0, "maker": 0.55},
    "vwap": {"code": "VWAP", "impact": 0.92, "maker": 0.55},
    "is": {"code": "IS", "impact": 0.88, "maker": 0.35},
    "pov": {"code": "POV", "impact": 0.95, "maker": 0.45},
    "iceberg": {"code": "ICEBERG", "impact": 0.85, "maker": 0.8},
    "sor": {"code": "SOR", "impact": 0.78, "maker": 0.6},
}
ALGO_IDS: Tuple[str, ...] = tuple(_ALGO_MODEL)
_ASSET_MODEL: Dict[str, Dict[str, float]] = {
    "BTC": {"adv_usd": 20e9, "sigma_daily_bps": 250.0, "half_spread_bps": 0.5},
    "ETH": {"adv_usd": 10e9, "sigma_daily_bps": 330.0, "half_spread_bps": 0.7},
    "SOL": {"adv_usd": 3e9, "sigma_daily_bps": 450.0, "half_spread_bps": 1.2},
    "HYPE": {"adv_usd": 0.6e9, "sigma_daily_bps": 600.0, "half_spread_bps": 2.0},
}
_URGENCY_MODEL: Dict[str, Dict[str, float]] = {
    "passive": {"impact": 0.8, "maker_adj": 0.2, "kappa": 1.0},
    "balanced": {"impact": 1.0, "maker_adj": 0.0, "kappa": 2.0},
    "aggressive": {"impact": 1.35, "maker_adj": -0.25, "kappa": 3.5},
}
_SOR_VENUES: Tuple[Tuple[str, str, float, float], ...] = (
    ("hyperliquid", "Hyperliquid", 4.5, 1.5),
    ("bybit", "Bybit", 5.5, 2.0),
    ("okx", "OKX", 5.0, 2.0),
    ("binance", "Binance", 5.0, 2.0),
    ("coinbase", "Coinbase Intl", 4.0, 0.0),
)
_SOR_DEPTH: Dict[str, Dict[str, float]] = {
    "BTC": {"hyperliquid": 0.24, "bybit": 0.2, "okx": 0.16, "binance": 0.3, "coinbase": 0.1},
    "ETH": {"hyperliquid": 0.22, "bybit": 0.2, "okx": 0.17, "binance": 0.31, "coinbase": 0.1},
    "SOL": {"hyperliquid": 0.26, "bybit": 0.2, "okx": 0.15, "binance": 0.3, "coinbase": 0.09},
    "HYPE": {"hyperliquid": 0.62, "bybit": 0.14, "okx": 0.1, "binance": 0.14, "coinbase": 0.0},
}
_HL_BASE_TAKER_BP = 4.5
_HL_BASE_MAKER_BP = 1.5
_ALGO_ETA = 0.1
_ALGO_NOTIONAL_MIN_USD = 10_000.0
_ALGO_NOTIONAL_MAX_USD = 25_000_000.0
_ALGO_HORIZON_MAX_MIN = 7 * 1440.0
# (minutes, slices): the browser's 15m / 1h / 4h / 1d horizons; other horizons interpolate on log-minutes.
_HORIZON_SLICE_ANCHORS: Tuple[Tuple[float, int], ...] = ((15.0, 6), (60.0, 12), (240.0, 16), (1440.0, 24))
MODEL_PROVENANCE = "MODEL_ESTIMATE_NOT_A_QUOTE"


def _js_round(value: float, digits: int) -> float:
    """``Math.round(n * 10**d) / 10**d`` as the browser computes it (halves round toward +infinity)."""
    f = 10.0 ** digits
    return math.floor(value * f + 0.5) / f


def _slices_for_horizon(horizon_min: float) -> int:
    pts = _HORIZON_SLICE_ANCHORS
    if horizon_min <= pts[0][0]:
        return pts[0][1]
    if horizon_min >= pts[-1][0]:
        return pts[-1][1]
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        if x0 <= horizon_min <= x1:
            frac = (math.log(horizon_min) - math.log(x0)) / (math.log(x1) - math.log(x0))
            return int(math.floor(y0 + frac * (y1 - y0) + 0.5))
    return pts[-1][1]  # pragma: no cover - unreachable: the anchors cover the range


def _algo_schedule_weights(algo: str, kappa: float, n: int) -> List[float]:
    weights: List[float] = []
    for i in range(n):
        x = (i + 0.5) / n
        u = (2.0 * x - 1.0) ** 2
        if algo == "vwap":
            v = 0.62 + 1.25 * u
        elif algo == "is":
            v = math.exp(-kappa * x)
        elif algo == "pov":
            v = 0.7 + 0.9 * u + 0.12 * math.sin(6.0 * math.pi * x)
        elif algo == "iceberg":
            v = 1.0 if i % 2 == 0 else 0.82
        elif algo == "sor":
            v = 1.12 - 0.24 * x
        else:
            v = 1.0
        weights.append(v)
    total = 0.0
    for v in weights:
        total += v
    return [v / total for v in weights]


def _sor_split(asset: str) -> List[Dict[str, Any]]:
    depth = _SOR_DEPTH.get(asset, _SOR_DEPTH["BTC"])
    rows = [
        {"id": vid, "name": name, "weight": depth.get(vid, 0.0), "taker_bp": taker, "maker_bp": maker}
        for vid, name, taker, maker in _SOR_VENUES
    ]
    total = 0.0
    for r in rows:
        total += r["weight"]
    total = total or 1.0
    for r in rows:
        r["weight"] = r["weight"] / total
    return rows


def estimate_execution_algo(
    algo: str,
    notional_usd: float,
    urgency: str = "balanced",
    horizon_min: float = 60.0,
    asset: str = "BTC",
) -> Dict[str, Any]:
    """Deterministic client-side cost estimate for one parent order: TWAP, VWAP, IS, POV, ICEBERG or SOR.

    A pure MODEL (square-root temporary impact + linear permanent impact + maker/taker fee mix + half-spread),
    identical to the browser's execution-algo workbench for its 15m/1h/4h/1d horizons. It reads no network, no
    book and no account, sends no order, and every result is labelled ``MODEL_ESTIMATE_NOT_A_QUOTE``.

    Raises ``ValueError`` for an unknown algo/urgency/asset, a non-finite or out-of-range notional
    (10,000 - 25,000,000 USD) or horizon (0 - 7 days): it refuses rather than silently clamping.
    """
    if not isinstance(algo, str) or algo.strip().lower() not in _ALGO_MODEL:
        raise ValueError(f"unknown algo {algo!r}; expected one of {', '.join(c['code'] for c in _ALGO_MODEL.values())}")
    algo_id = algo.strip().lower()
    if not isinstance(urgency, str) or urgency.strip().lower() not in _URGENCY_MODEL:
        raise ValueError(f"unknown urgency {urgency!r}; expected one of {', '.join(_URGENCY_MODEL)}")
    urgency_id = urgency.strip().lower()
    if not isinstance(asset, str) or asset.strip().upper() not in _ASSET_MODEL:
        raise ValueError(f"unknown asset {asset!r}; the model covers {', '.join(_ASSET_MODEL)}")
    asset_id = asset.strip().upper()
    if not _is_finite_number(notional_usd) or not (_ALGO_NOTIONAL_MIN_USD <= float(notional_usd) <= _ALGO_NOTIONAL_MAX_USD):
        raise ValueError(
            f"notional_usd must be a finite number between {_ALGO_NOTIONAL_MIN_USD:,.0f} and {_ALGO_NOTIONAL_MAX_USD:,.0f}"
        )
    if not _is_finite_number(horizon_min) or not (0.0 < float(horizon_min) <= _ALGO_HORIZON_MAX_MIN):
        raise ValueError(f"horizon_min must be a finite number of minutes in (0, {_ALGO_HORIZON_MAX_MIN:.0f}]")

    q = float(notional_usd)
    h_min = float(horizon_min)
    a = _ALGO_MODEL[algo_id]
    m = _ASSET_MODEL[asset_id]
    u = _URGENCY_MODEL[urgency_id]
    days = h_min / 1440.0
    n_slices = _slices_for_horizon(h_min)

    part_raw = q / (m["adv_usd"] * days)
    part = min(1.0, part_raw)
    perm = 0.3 * m["sigma_daily_bps"] * (q / m["adv_usd"])
    temp = _ALGO_ETA * m["sigma_daily_bps"] * math.sqrt(part) * a["impact"] * u["impact"]
    impact = temp + perm
    maker_share = min(0.95, max(0.05, a["maker"] + u["maker_adj"]))
    split = _sor_split(asset_id)
    taker_bp, maker_bp = _HL_BASE_TAKER_BP, _HL_BASE_MAKER_BP
    if algo_id == "sor":
        taker_bp = sum(r["weight"] * r["taker_bp"] for r in split)
        maker_bp = sum(r["weight"] * r["maker_bp"] for r in split)
    fee = maker_share * maker_bp + (1.0 - maker_share) * taker_bp
    spread_cost = m["half_spread_bps"] * (1.0 - maker_share)
    total = impact + fee + spread_cost
    sweep_part = min(1.0, q / (m["adv_usd"] * (5.0 / 1440.0)))
    sweep_impact = _ALGO_ETA * m["sigma_daily_bps"] * math.sqrt(sweep_part) * _URGENCY_MODEL["aggressive"]["impact"] + perm
    sweep = sweep_impact + _HL_BASE_TAKER_BP + m["half_spread_bps"]
    savings = sweep - total
    timing = m["sigma_daily_bps"] * math.sqrt(days / 3.0) * (0.7 if algo_id == "is" else 1.0)

    weights = _algo_schedule_weights(algo_id, u["kappa"], n_slices)
    cum = 0.0
    slices: List[Dict[str, Any]] = []
    for i, w in enumerate(weights):
        cum += w
        slices.append(
            {
                "index": i + 1,
                "weight": _js_round(w, 6),
                "cumulative": _js_round(min(1.0, cum), 6),
                "notional_usd": _js_round(q * w, 2),
            }
        )

    return {
        "provenance": MODEL_PROVENANCE,
        "order_capable": False,
        "inputs": {
            "algo": a["code"],
            "notional_usd": q,
            "urgency": urgency_id,
            "horizon_min": h_min,
            "asset": asset_id,
        },
        "participation_pct": _js_round(part * 100.0, 4),
        "participation_capped": part_raw > 1.0,
        "maker_share_pct": _js_round(maker_share * 100.0, 2),
        "impact_bps": _js_round(impact, 4),
        "fee_bps": _js_round(fee, 4),
        "spread_cost_bps": _js_round(spread_cost, 4),
        "total_cost_bps": _js_round(total, 4),
        "total_cost_usd": _js_round(q * total / 1e4, 2),
        "sweep_cost_bps": _js_round(sweep, 4),
        "savings_bps": _js_round(savings, 4),
        "savings_usd": _js_round(q * savings / 1e4, 2),
        "timing_risk_bps": _js_round(timing, 4),
        "slices": slices,
        "sor_split": [{"id": r["id"], "name": r["name"], "weight_pct": _js_round(r["weight"] * 100.0, 2)} for r in split],
    }


def _validate_mover_rows(rows: Any, side: str, endpoint: str) -> List[Dict[str, Any]]:
    if not isinstance(rows, list):
        raise ApexClientError(f"invalid {endpoint} schema: movers24.{side} must be a list", status_code=200, endpoint=endpoint)
    out: List[Dict[str, Any]] = []
    for row in rows:
        if (
            not isinstance(row, dict)
            or not isinstance(row.get("coin"), str)
            or not all(_is_finite_number(row.get(k)) for k in ("ch", "px", "vol"))
        ):
            raise ApexClientError(
                f"invalid {endpoint} schema: malformed mover row in movers24.{side}", status_code=200, endpoint=endpoint
            )
        out.append({"coin": row["coin"], "ch": float(row["ch"]), "px": float(row["px"]), "vol": float(row["vol"])})
    return out


def _resolve_rate_map(page: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """The public USD rate map inside an ``/api/apex2`` page (same lookup order as the browser's pickSnap), or None."""
    def _obj(v: Any) -> Dict[str, Any]:
        return v if isinstance(v, dict) else {}

    iw = _obj(page.get("intel_workbench"))
    pools: List[Dict[str, Any]] = [
        page,
        iw,
        _obj(iw.get("intel_summary")),
        _obj(page.get("intel_summary")),
        _obj(page.get("overview")),
    ]
    for holder in (page.get("master_desks_board"), _obj(iw.get("intel_summary")).get("master_desks_board"), iw.get("master_desks_board")):
        if isinstance(holder, dict):
            pools.append(holder)
            break
    for pool in pools:
        rm = pool.get("usd_rate_map")
        if isinstance(rm, dict):
            return rm
    return None


_PUBLIC_RATE_MAP_KEYS: Tuple[str, ...] = (
    "status",
    "feed_backed",
    "cheapest_borrow_venue",
    "cheapest_borrow_instrument",
    "cheapest_borrow_apr_pct",
    "highest_yield_venue",
    "highest_yield_instrument",
    "highest_yield_apr_pct",
    "as_of_ms",
)
_PUBLIC_RATE_ROW_KEYS: Tuple[str, ...] = (
    "rank",
    "category",
    "venue",
    "instrument",
    "tenor",
    "mid_apr_pct",
    "borrow_apr_pct",
    "lend_carry_apr_pct",
    "available_liquidity_usd",
    "is_offshore",
)
_PUBLIC_CTX_KEYS: Tuple[str, ...] = ("prev", "mark", "vol", "fr", "oi")


def _reject_nonfinite_json(token: str) -> None:
    raise ValueError(f"non-finite JSON constant: {token}")


def _scrub_public_rate_map(rm: Any, endpoint: str) -> Dict[str, Any]:
    if not isinstance(rm, dict):
        raise ApexClientError(
            f"invalid {endpoint} schema: 'usd_rate_map' must be an object",
            status_code=200,
            endpoint=endpoint,
        )
    raw_rows = rm.get("rows", [])
    if not isinstance(raw_rows, list) or not all(isinstance(r, dict) for r in raw_rows):
        raise ApexClientError(
            f"invalid {endpoint} schema: usd_rate_map.rows must be a list of objects",
            status_code=200,
            endpoint=endpoint,
        )
    clean_rows = [{k: r[k] for k in _PUBLIC_RATE_ROW_KEYS if k in r} for r in raw_rows]
    out: Dict[str, Any] = {k: rm[k] for k in _PUBLIC_RATE_MAP_KEYS if k in rm}
    out["rows"] = clean_rows
    return out


def _scrub_stream_tick(raw: Any, endpoint: str = "/api/stream") -> Dict[str, Any]:
    """Scrub a decoded SSE tick frame down to strictly public mainnet market telemetry."""
    if not isinstance(raw, dict):
        raise ApexClientError(
            f"invalid {endpoint} SSE schema: expected JSON object",
            status_code=200,
            endpoint=endpoint,
        )
    if "top" in raw and raw["top"] is not None:
        if not isinstance(raw["top"], list):
            raise ApexClientError(
                f"invalid {endpoint} SSE schema: 'top' must be a list",
                status_code=200,
                endpoint=endpoint,
            )
        top = [c for c in raw["top"] if isinstance(c, str) and c]
    else:
        top = []
    allowed_coins = set(top) if top else None

    raw_mids = raw.get("mids")
    raw_mn_mids = raw_mids.get("mainnet") if isinstance(raw_mids, dict) else None
    mn_mids: Dict[str, float] = {}
    if isinstance(raw_mn_mids, dict):
        for coin, px in raw_mn_mids.items():
            if isinstance(coin, str) and _is_finite_number(px) and (allowed_coins is None or coin in allowed_coins):
                mn_mids[coin] = float(px)

    raw_mids_at = raw.get("mids_at")
    mn_mids_at_val = raw_mids_at.get("mainnet") if isinstance(raw_mids_at, dict) else None
    mn_mids_at = mn_mids_at_val if _is_finite_number(mn_mids_at_val) else None

    raw_ctx = raw.get("ctx")
    raw_mn_ctx = raw_ctx.get("mainnet") if isinstance(raw_ctx, dict) else None
    mn_ctx: Dict[str, Dict[str, Optional[float]]] = {}
    if isinstance(raw_mn_ctx, dict):
        for coin, row in raw_mn_ctx.items():
            if isinstance(coin, str) and isinstance(row, dict) and (allowed_coins is None or coin in allowed_coins):
                mn_ctx[coin] = {
                    k: (float(row[k]) if _is_finite_number(row.get(k)) else None)
                    for k in _PUBLIC_CTX_KEYS
                }

    raw_ctx_at = raw.get("ctx_at")
    mn_ctx_at_val = raw_ctx_at.get("mainnet") if isinstance(raw_ctx_at, dict) else None
    mn_ctx_at = mn_ctx_at_val if _is_finite_number(mn_ctx_at_val) else None

    raw_mv = raw.get("movers24")
    if raw_mv is None:
        clean_mv: Dict[str, Any] = {"up": [], "down": [], "of": 0}
    else:
        if not isinstance(raw_mv, dict):
            raise ApexClientError(
                f"invalid {endpoint} SSE schema: 'movers24' must be an object",
                status_code=200,
                endpoint=endpoint,
            )
        of_val = raw_mv.get("of", 0)
        if isinstance(of_val, bool) or not isinstance(of_val, int) or of_val < 0:
            raise ApexClientError(
                f"invalid {endpoint} SSE schema: movers24.of must be a non-negative integer",
                status_code=200,
                endpoint=endpoint,
            )
        up = _validate_mover_rows(raw_mv.get("up", []), "up", endpoint)
        down = _validate_mover_rows(raw_mv.get("down", []), "down", endpoint)
        clean_mv = {"up": up, "down": down, "of": of_val}

    raw_clock = raw.get("clock")
    funding_next = raw_clock.get("funding_next_ms") if isinstance(raw_clock, dict) else None
    funding_next_clean = funding_next if _is_finite_number(funding_next) else None

    out: Dict[str, Any] = {
        "mids": {"mainnet": mn_mids},
        "mids_at": {"mainnet": mn_mids_at},
        "ctx": {"mainnet": mn_ctx},
        "ctx_at": {"mainnet": mn_ctx_at},
        "movers24": clean_mv,
        "top": top,
        "clock": {"funding_next_ms": funding_next_clean},
        "edition": "terminal",
    }
    seq = raw.get("seq")
    if isinstance(seq, int) and not isinstance(seq, bool):
        out["seq"] = seq
    at = raw.get("at")
    if _is_finite_number(at):
        out["at"] = at
    return out


class TerminalEditionClient(ApexTerminalClient):
    """Read-only client for Edition 3 ``APEX TERMINAL`` licensees (commercial-safe endpoints only).

    Everything ``ApexTerminalClient`` guarantees still holds (GET only, loopback-or-HTTPS, no redirects, token
    redaction, bounded responses). On top of that every request path goes through an IP firewall BEFORE any socket
    is opened and every request carries ``X-APEX-Edition: terminal`` so the server enforces wire-level commercial
    projection even if an owner or viewer token is supplied. Owner routes (``/api/admin/*``, ``/api/controls``,
    ``/api/phone``, ``/api/logs``, ``/api/audit``, ``/api/services`` ...) and anything outside the 7-route
    ``LICENSED_TERMINAL_ENDPOINTS`` allowlist raise ``PermissionError``.

    Licensed surface: health ping, live candles, L2 depth with server-side microstructure, 24 h market movers,
    real-time SSE market ticks (``stream_market_ticks``), the options vol surface, the public market overview,
    the public USD rate map, and the offline ``estimate_execution_algo`` cost model. The LP tear sheet, ledger
    snapshot and full terminal page are LP/owner surfaces and are refused here.
    """

    EDITION: str = "terminal"
    EDITION_NAME: str = "APEX TERMINAL"
    _ALLOWED_ROUTES: Tuple[str, ...] = LICENSED_TERMINAL_ENDPOINTS

    # ------------------------------------------------------------------ firewall & headers
    @classmethod
    def licensed_endpoints(cls) -> Tuple[str, ...]:
        return LICENSED_TERMINAL_ENDPOINTS

    @staticmethod
    def check_endpoint(path: Any) -> str:
        """Canonical path if licensed, else ``PermissionError`` (see ``check_licensed_endpoint``)."""
        return check_licensed_endpoint(path)

    def _default_headers(self, *, require_auth: bool, accept: str) -> Dict[str, str]:
        headers = super()._default_headers(require_auth=require_auth, accept=accept)
        headers["X-APEX-Edition"] = self.EDITION
        return headers

    def _get_bytes(self, path: str, **kwargs: Any) -> Tuple[int, Dict[str, str], bytes]:  # type: ignore[override]
        check_licensed_endpoint(path)
        return super()._get_bytes(path, **kwargs)

    # LP / owner surfaces that the inherited base class exposes: closed for licensee clients.
    def get_page(self) -> Dict[str, Any]:
        raise LicensedEndpointError("/api/apex2", "the full terminal page is not a licensee surface; use the typed helpers")

    def get_tearsheet_html(self) -> str:
        raise LicensedEndpointError("/tearsheet.html", "the LP tear sheet is an LP/owner surface")

    def get_ledger_snapshot(self) -> Dict[str, Any]:
        raise LicensedEndpointError("/api/apex2", "the forward ledger snapshot is an LP/owner surface")

    # ------------------------------------------------------------------ licensed reads
    def get_depth(self, coin: str) -> Dict[str, Any]:
        """``/api/depth`` payload (schema-validated by the base class) plus a top-level ``microstructure`` block."""
        from . import orderbook_depth as OD

        data = super().get_depth(coin)
        return {**data, "microstructure": OD.depth_payload_microstructure(data)}

    def get_microstructure(self, coin: str) -> Dict[str, Any]:
        """Server-side L2 microstructure (microprice, skew bp, imbalance, +-25 bp USD depth, walls) for one coin."""
        return self.get_depth(coin)["microstructure"]

    def get_market_movers(self) -> Dict[str, Any]:
        """The public 24 h top movers from ``/api/stream?once=1``; nothing else in that snapshot is returned."""
        endpoint = "/api/stream"
        snap = self._get_json(endpoint, query={"once": "1"}, require_auth=True)
        mv = snap.get("movers24")
        if not isinstance(mv, dict):
            raise self._error("invalid /api/stream schema: missing object 'movers24'", status_code=200, endpoint=endpoint)
        of = mv.get("of")
        if isinstance(of, bool) or not isinstance(of, int) or of < 0:
            raise self._error("invalid /api/stream schema: movers24.of must be a non-negative integer", status_code=200, endpoint=endpoint)
        try:
            up = _validate_mover_rows(mv.get("up"), "up", endpoint)
            down = _validate_mover_rows(mv.get("down"), "down", endpoint)
        except ApexClientError as exc:
            raise self._error(exc.message, status_code=200, endpoint=endpoint) from None
        return {"up": up, "down": down, "of": of}

    def get_options_surface(self) -> Dict[str, Any]:
        """The options vol-surface payload from ``/api/options`` (a paper/shadow research surface, never order-capable)."""
        data = self._get_json("/api/options", require_auth=True)
        if data.get("live_order_capable") is True:
            raise self._error("refusing /api/options payload that claims live order capability", status_code=200, endpoint="/api/options")
        return data

    def get_usd_rate_map(self) -> Dict[str, Any]:
        """The public USD rate map (cheapest borrow, best yield, per-venue rows) out of ``/api/apex2``.

        ``available`` is False when the feed is not in the payload (offline feed); the rest of the page is discarded.
        """
        page = self._get_json("/api/apex2", require_auth=True)
        rm = _resolve_rate_map(page)
        if rm is None:
            return {"available": False, "status": "MISSING", "rows": []}
        rows = rm.get("rows", [])
        if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
            raise self._error("invalid usd_rate_map schema: 'rows' must be a list of objects", status_code=200, endpoint="/api/apex2")
        return {**rm, "available": True, "rows": rows}

    def get_market_overview(self) -> Dict[str, Any]:
        """Read ``GET /api/overview`` returning ONLY public ``version``, ``now``, ``edition``, and ``usd_rate_map``."""
        endpoint = "/api/overview"
        raw = self._get_json(endpoint, require_auth=True)
        version = raw.get("version")
        now = raw.get("now")
        if not isinstance(version, str) or not version.strip():
            raise self._error("invalid /api/overview schema: missing string 'version'", status_code=200, endpoint=endpoint)
        if not isinstance(now, str) or not now.strip():
            raise self._error("invalid /api/overview schema: missing string 'now'", status_code=200, endpoint=endpoint)
        raw_edition = raw.get("edition")
        if raw_edition is not None:
            if not isinstance(raw_edition, str) or raw_edition.strip().lower() != self.EDITION:
                raise self._error(
                    f"invalid /api/overview schema: expected edition={self.EDITION!r}",
                    status_code=200,
                    endpoint=endpoint,
                )
        clean_rm: Optional[Dict[str, Any]] = None
        if "usd_rate_map" in raw:
            if raw["usd_rate_map"] is not None:
                try:
                    clean_rm = _scrub_public_rate_map(raw["usd_rate_map"], endpoint)
                except ApexClientError as exc:
                    raise self._error(exc.message, status_code=200, endpoint=endpoint) from None
        else:
            nested_rm = _resolve_rate_map(raw)
            if nested_rm is not None:
                try:
                    clean_rm = _scrub_public_rate_map(nested_rm, endpoint)
                except ApexClientError as exc:
                    raise self._error(exc.message, status_code=200, endpoint=endpoint) from None
        return {
            "version": version.strip(),
            "now": now.strip(),
            "edition": self.EDITION,
            "usd_rate_map": clean_rm,
        }

    def stream_market_ticks(
        self,
        *,
        max_events: Optional[int] = None,
        timeout_s: float = 30.0,
    ) -> Iterator[Dict[str, Any]]:
        """Stream real-time Server-Sent Event market ticks from ``GET /api/stream``.

        Parses ``text/event-stream`` frames, skips keepalive comments (``: ...``) and ``retry:``
        directives, fails closed on malformed or non-finite JSON, and scrubs every event strictly to
        public mainnet market fields (``mids``, ``mids_at``, ``ctx``, ``ctx_at``, ``movers24``,
        ``top``, ``clock.funding_next_ms``).
        """
        endpoint = check_licensed_endpoint("/api/stream")
        if max_events is not None:
            if isinstance(max_events, bool) or not isinstance(max_events, int) or max_events < 0:
                raise ValueError("max_events must be None or a non-negative integer")
        if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)):
            raise ValueError("timeout_s must be a finite positive number")
        timeout_f = float(timeout_s)
        if not math.isfinite(timeout_f) or timeout_f <= 0.0:
            raise ValueError("timeout_s must be a finite positive number")
        if not self._config.token:
            raise self._error(
                "authentication token is required for this endpoint",
                status_code=401,
                endpoint=endpoint,
                attempts=0,
            )
        return self._iter_market_ticks(endpoint=endpoint, max_events=max_events, timeout_s=timeout_f)

    def _read_sse_lines(self, resp: Any, endpoint: str) -> Iterator[str]:
        """Yield decoded text lines from an SSE response stream with strict per-line size caps."""
        readline_fn = getattr(resp, "readline", None)
        if callable(readline_fn):
            while True:
                try:
                    raw = readline_fn(MAX_SSE_LINE_BYTES + 1)
                except TypeError:
                    raw = readline_fn()
                if not raw:
                    break
                if isinstance(raw, str):
                    raw_b = raw.encode("utf-8")
                elif isinstance(raw, (bytes, bytearray)):
                    raw_b = bytes(raw)
                else:
                    raise self._error("unexpected non-bytes SSE stream chunk", endpoint=endpoint)
                if len(raw_b) > MAX_SSE_LINE_BYTES:
                    raise self._error(
                        f"SSE line exceeded maximum allowed size ({MAX_SSE_LINE_BYTES} bytes)",
                        endpoint=endpoint,
                    )
                try:
                    yield raw_b.decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise self._error(f"invalid UTF-8 in SSE stream: {exc}", endpoint=endpoint) from None
            return

        buf = b""
        while True:
            try:
                chunk = resp.read(4096)
            except TypeError:
                chunk = resp.read()
            if not chunk:
                break
            if isinstance(chunk, str):
                chunk_b = chunk.encode("utf-8")
            elif isinstance(chunk, (bytes, bytearray)):
                chunk_b = bytes(chunk)
            else:
                raise self._error("unexpected non-bytes SSE stream chunk", endpoint=endpoint)
            buf += chunk_b
            while True:
                nl = buf.find(b"\n")
                if nl < 0:
                    if len(buf) > MAX_SSE_LINE_BYTES:
                        raise self._error(
                            f"SSE line exceeded maximum allowed size ({MAX_SSE_LINE_BYTES} bytes)",
                            endpoint=endpoint,
                        )
                    break
                line_b = buf[: nl + 1]
                buf = buf[nl + 1 :]
                if len(line_b) > MAX_SSE_LINE_BYTES:
                    raise self._error(
                        f"SSE line exceeded maximum allowed size ({MAX_SSE_LINE_BYTES} bytes)",
                        endpoint=endpoint,
                    )
                try:
                    yield line_b.decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise self._error(f"invalid UTF-8 in SSE stream: {exc}", endpoint=endpoint) from None
        if buf:
            if len(buf) > MAX_SSE_LINE_BYTES:
                raise self._error(
                    f"SSE line exceeded maximum allowed size ({MAX_SSE_LINE_BYTES} bytes)",
                    endpoint=endpoint,
                )
            try:
                yield buf.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise self._error(f"invalid UTF-8 in SSE stream: {exc}", endpoint=endpoint) from None

    def _decode_sse_tick(self, data_lines: List[str], event_name: Optional[str], endpoint: str) -> Optional[Dict[str, Any]]:
        if not data_lines:
            return None
        if event_name not in (None, "", "tick"):
            return None
        payload_text = "\n".join(data_lines)
        try:
            decoded = json.loads(payload_text, parse_constant=_reject_nonfinite_json)
        except (ValueError, json.JSONDecodeError) as exc:
            raise self._error(f"invalid SSE JSON payload: {exc}", status_code=200, endpoint=endpoint) from None
        try:
            return _scrub_stream_tick(decoded, endpoint=endpoint)
        except ApexClientError as exc:
            raise self._error(exc.message, status_code=200, endpoint=endpoint) from None

    def _iter_market_ticks(
        self,
        *,
        endpoint: str,
        max_events: Optional[int],
        timeout_s: float,
    ) -> Iterator[Dict[str, Any]]:
        if max_events == 0:
            return
        url = f"{self._config.base_url}{endpoint}"
        headers = self._default_headers(require_auth=True, accept="text/event-stream")
        headers["Cache-Control"] = "no-cache"
        req = urllib.request.Request(url, data=None, headers=headers, method="GET")
        try:
            resp = self._invoke_opener(req, timeout=timeout_s)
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
            msg = f"HTTP {status} error: {reason}"
            if detail and detail != reason:
                msg = f"{msg} ({detail[:240]})"
            raise self._error(msg, status_code=status, endpoint=endpoint, attempts=1, retryable=status in RETRYABLE_STATUS_CODES) from None
        except urllib.error.URLError as exc:
            raise self._error(f"connection error: {exc.reason}", status_code=None, endpoint=endpoint, attempts=1, retryable=False) from None
        except ApexClientError:
            raise
        except (TimeoutError, OSError) as exc:
            raise self._error(f"transport error ({type(exc).__name__}): {exc}", status_code=None, endpoint=endpoint, attempts=1, retryable=False) from None

        try:
            status = int(getattr(resp, "status", None) or resp.getcode())
            resp_headers = self._extract_headers(getattr(resp, "headers", None))
            if status != 200:
                snippet = ""
                try:
                    raw_err = resp.read(240)
                    if isinstance(raw_err, bytes):
                        snippet = raw_err.decode("utf-8", errors="replace").strip()
                    elif isinstance(raw_err, str):
                        snippet = raw_err.strip()
                except Exception:
                    snippet = ""
                msg = f"HTTP {status} error"
                if snippet:
                    msg = f"{msg}: {snippet}"
                raise self._error(msg, status_code=status, endpoint=endpoint, retryable=status in RETRYABLE_STATUS_CODES)

            ctype = resp_headers.get("content-type", "")
            if ctype and "text/event-stream" not in ctype.lower():
                raise self._error(
                    f"expected text/event-stream response content-type, got {ctype!r}",
                    status_code=status,
                    endpoint=endpoint,
                )

            emitted = 0
            event_name: Optional[str] = None
            data_lines: List[str] = []
            data_bytes = 0
            deadline = time.monotonic() + timeout_s

            try:
                for raw_line in self._read_sse_lines(resp, endpoint):
                    if time.monotonic() > deadline:
                        raise self._error(
                            f"SSE stream timed out after {timeout_s:.1f}s without a market tick",
                            status_code=None,
                            endpoint=endpoint,
                        )
                    line = raw_line.rstrip("\r\n")
                    if not line:
                        tick = self._decode_sse_tick(data_lines, event_name, endpoint)
                        event_name = None
                        data_lines = []
                        data_bytes = 0
                        if tick is not None:
                            yield tick
                            emitted += 1
                            deadline = time.monotonic() + timeout_s
                            if max_events is not None and emitted >= max_events:
                                return
                        continue
                    if line.startswith(":"):
                        continue
                    field_name, sep, value = line.partition(":")
                    if not sep:
                        field_name, value = line, ""
                    elif value.startswith(" "):
                        value = value[1:]
                    if field_name == "data":
                        data_bytes += len(value.encode("utf-8")) + 1
                        if data_bytes > MAX_RESPONSE_BYTES:
                            raise self._error(
                                f"SSE event exceeded maximum allowed size ({MAX_RESPONSE_BYTES} bytes)",
                                status_code=200,
                                endpoint=endpoint,
                            )
                        data_lines.append(value)
                    elif field_name == "event":
                        event_name = value.strip()
                    # id / retry / unknown SSE fields are safely ignored
                # Fail closed if stream ends mid-frame with unparsed data lines (e.g. malformed or truncated JSON).
                if data_lines:
                    tick = self._decode_sse_tick(data_lines, event_name, endpoint)
                    if tick is not None and (max_events is None or emitted < max_events):
                        yield tick
            except ApexClientError:
                raise
            except (TimeoutError, OSError) as exc:
                raise self._error(
                    f"SSE transport error ({type(exc).__name__}): {exc}",
                    status_code=None,
                    endpoint=endpoint,
                ) from None
        finally:
            close_fn = getattr(resp, "close", None)
            if callable(close_fn):
                close_fn()

    @staticmethod
    def estimate_execution_algo(
        algo: str,
        notional_usd: float,
        urgency: str = "balanced",
        horizon_min: float = 60.0,
        asset: str = "BTC",
    ) -> Dict[str, Any]:
        """Offline 6-algo cost model (TWAP/VWAP/IS/POV/ICEBERG/SOR); see module-level ``estimate_execution_algo``."""
        return estimate_execution_algo(algo, notional_usd, urgency, horizon_min, asset)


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


_HTTP_MUTATING_METHODS = frozenset({"post", "put", "patch", "delete", "options", "trace"})


def verify_openapi_contract(spec: Mapping[str, Any]) -> Dict[str, Any]:
    """Fail-closed verifier for the APEX TERMINAL OpenAPI 3.1 contract against the licensed read-only surface.

    Checks:
      1. ``openapi`` starts with ``"3.1."`` and ``info.version`` matches ``SDK_VERSION``.
      2. ``paths`` matches ``LICENSED_TERMINAL_ENDPOINTS`` exactly (no missing or unauthorized routes).
      3. Every path exposes strictly HTTP ``get`` only (zero mutating methods).
      4. ``/api/ping`` permits unauthenticated access (``security == []``); all other routes require ``ApexTokenAuth``.
      5. ``/api/stream`` declares ``text/event-stream`` and ``application/json`` 200 responses.
      6. ``components.securitySchemes.ApexTokenAuth`` uses header ``X-APEX-Token`` and
         ``components.parameters.ApexEditionHeader`` defines header ``X-APEX-Edition``.
    """
    violations: List[str] = []
    if not isinstance(spec, Mapping):
        return {
            "ok": False,
            "openapi_version": None,
            "sdk_version": SDK_VERSION,
            "endpoint_count": 0,
            "endpoints": [],
            "violations": ["SPEC_NOT_MAPPING"],
        }

    oa_ver = str(spec.get("openapi") or "")
    if not oa_ver.startswith("3.1."):
        violations.append(f"OPENAPI_VERSION_UNSUPPORTED:{oa_ver or 'missing'}")

    info = spec.get("info") if isinstance(spec.get("info"), Mapping) else {}
    spec_ver = str(info.get("version") or "")
    if spec_ver != SDK_VERSION:
        violations.append(f"SDK_VERSION_MISMATCH:{spec_ver or 'missing'}!={SDK_VERSION}")

    paths = spec.get("paths") if isinstance(spec.get("paths"), Mapping) else {}
    expected_paths = set(LICENSED_TERMINAL_ENDPOINTS)
    actual_paths = set(paths.keys())
    for missing in sorted(expected_paths - actual_paths):
        violations.append(f"MISSING_ENDPOINT:{missing}")
    for extra in sorted(actual_paths - expected_paths):
        violations.append(f"UNAUTHORIZED_ENDPOINT:{extra}")

    for ep in sorted(actual_paths & expected_paths):
        item = paths.get(ep)
        if not isinstance(item, Mapping):
            violations.append(f"INVALID_PATH_ITEM:{ep}")
            continue
        methods = {k.lower() for k in item.keys() if k.lower() in (_HTTP_MUTATING_METHODS | {"get", "head"})}
        if "get" not in methods:
            violations.append(f"MISSING_GET_OPERATION:{ep}")
        for bad_m in sorted(methods & _HTTP_MUTATING_METHODS):
            violations.append(f"MUTATING_METHOD_FORBIDDEN:{ep}:{bad_m}")
        op = item.get("get") if isinstance(item.get("get"), Mapping) else {}
        sec = op.get("security")
        if ep == "/api/ping":
            if sec != []:
                violations.append("PING_MUST_ALLOW_UNAUTHENTICATED")
        else:
            if not (isinstance(sec, list) and any(isinstance(s, Mapping) and "ApexTokenAuth" in s for s in sec)):
                violations.append(f"ENDPOINT_MISSING_TOKEN_AUTH:{ep}")
        if ep == "/api/stream":
            res200 = (op.get("responses") or {}).get("200") if isinstance(op.get("responses"), Mapping) else {}
            content = res200.get("content") if isinstance(res200, Mapping) and isinstance(res200.get("content"), Mapping) else {}
            if "text/event-stream" not in content:
                violations.append("STREAM_MISSING_SSE_CONTENT_TYPE")
            if "application/json" not in content:
                violations.append("STREAM_MISSING_JSON_SNAPSHOT_CONTENT_TYPE")

    comps = spec.get("components") if isinstance(spec.get("components"), Mapping) else {}
    schemes = comps.get("securitySchemes") if isinstance(comps.get("securitySchemes"), Mapping) else {}
    auth = schemes.get("ApexTokenAuth") if isinstance(schemes.get("ApexTokenAuth"), Mapping) else {}
    if auth.get("type") != "apiKey" or auth.get("in") != "header" or auth.get("name") != "X-APEX-Token":
        violations.append("INVALID_APEX_TOKEN_SECURITY_SCHEME")

    params = comps.get("parameters") if isinstance(comps.get("parameters"), Mapping) else {}
    ed_hdr = params.get("ApexEditionHeader") if isinstance(params.get("ApexEditionHeader"), Mapping) else {}
    if ed_hdr.get("in") != "header" or ed_hdr.get("name") != "X-APEX-Edition":
        violations.append("INVALID_APEX_EDITION_HEADER_PARAM")

    return {
        "ok": len(violations) == 0,
        "openapi_version": oa_ver or None,
        "spec_version": spec_ver or None,
        "sdk_version": SDK_VERSION,
        "endpoint_count": len(actual_paths & expected_paths),
        "endpoints": sorted(actual_paths & expected_paths),
        "violations": violations,
    }


__all__ = [
    "ALGO_IDS",
    "ALLOWED_INTERVALS",
    "ApexClientConfig",
    "ApexClientError",
    "ApexTerminalClient",
    "LICENSED_TERMINAL_ENDPOINTS",
    "LicensedEndpointError",
    "MAX_RESPONSE_BYTES",
    "MODEL_PROVENANCE",
    "OWNER_ONLY_PATH_PREFIXES",
    "RETRYABLE_STATUS_CODES",
    "SDK_VERSION",
    "TerminalEditionClient",
    "check_licensed_endpoint",
    "estimate_execution_algo",
    "generate_tenant_bundle",
    "redact_token",
    "validate_base_url",
    "verify_openapi_contract",
]
