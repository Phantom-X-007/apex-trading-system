"""Read-only public market-data adapters that feed the paper-only intel engines live data.

Why this exists: `vol_surface_engine`, `onchain_flow_engine` and `tca_microstructure` only ran on
`--offline-sample`, and `oev_oracle_engine` only read Hyperliquid. This module reads public,
unauthenticated endpoints (Deribit, DefiLlama, Hyperliquid info, Coinbase, Kraken, Pyth Hermes),
parses them strictly into each engine's own input dataclasses and calls the engine's pure
`build_*` function. It never holds a key, reads no environment variable, sends no auth header,
cookie or signature, and places no order. Every network call goes through an injectable
`transport(url, method="GET", payload=None, timeout_s=8.0) -> Any`, so every test is offline.
An unreachable or blocked endpoint (an ISP reset, a 401, a 5xx) is isolated into `errors[]`
and never retried around: there is no proxy, mirror or alternate host.

Clock domain. Each adapter reads `now_ms` from its injected clock after fetching. The original
four adapters use receipt timestamps. The institutional adapters also check public snapshot
event times when present. Untimestamped responses use receipt time for availability, and
historical funding and trade prints need both a valid event time and a completed receipt.
Only scripts/run_live_intel_feeds.py supplies a wall clock.

Parsing (exact Decimal; JSON floats decode as Decimal, NaN/Infinity and duplicate keys reject the
whole reply; bool, float, non-finite or out-of-range numbers reject the record):

* Deribit `get_book_summary_by_currency?kind=option` row -> `vol_surface_engine.OptionQuote`.
  `BTC-28NOV26-100000-C` = underlying, expiry 08:00 UTC on 28 Nov 2026, strike, call ('d' is a
  decimal point in strikes, e.g. `2500d5`). IVs are percent: `iv = pct / 100`; a 0 bid/ask IV
  means no quote (None). `open_interest` is in contracts; BTC and ETH options are 1 coin each.
  `mark_price` is in coin: `mark_px_usd = mark_price * index_price` (`get_index_price`).
* DefiLlama `stablecoins?includePrices=true` -> `StablecoinSnapshot`: `price_usd = price`,
  `total_supply_usd = circulating.peggedUSD`, `net_mint_24h_usd = circulating.peggedUSD -
  circulatingPrevDay.peggedUSD`. A duplicated symbol keeps the largest circulating supply.
  DefiLlama `protocols` -> `ProtocolTvlSnapshot`: `tvl`, `change_1d`, `change_7d` (percent).
* Hyperliquid `l2Book` -> `tca_microstructure.L2Book`. Every level price and size must be a
  positive Decimal, bids strictly descending, asks strictly ascending, best bid < best ask.
* Quotes -> `oev_oracle_engine.OracleQuote`: Hyperliquid `metaAndAssetCtxs` oraclePx/markPx
  (`hyperliquid_oracle`/`hyperliquid_mark`; HIP-3 DEXes `hip3_oracle`/`hip3_mark` when open
  interest > 0); Coinbase and Kraken `mid = (bid + ask) / 2` with bid < ask (`cex_coinbase`,
  `cex_kraken`); Pyth `price = price_int * 10^expo` and `confidence_bp = conf / price * 10000`
  rounded up to 0.0001 bp (never understate uncertainty).

Not measured by any public source used here, so passed as neutral zeros and listed in each
result's `unmeasured` (the engine's pool-skew and utilization flags cannot fire on live data):
stablecoin `dex_pool_share_pct`, protocol `utilization_pct`. Venue reserves, smart-money cohorts,
realized vol, option fills and lending positions are passed as honest empty inputs.

Circuit breaker, per source: CLOSED counts consecutive failures; `max_failures` (3) trips OPEN for
`cooldown_ms` (120 s) and every call is refused with `circuit_open`. After the cooldown one
HALF_OPEN trial is allowed: success closes the circuit, failure reopens it for a new cooldown.
A transport error, HTTP error or malformed reply is a failure; a single bad record is not.
"""
from __future__ import annotations

import json
import os
import re
import tempfile
import urllib.error
import urllib.request
import zlib
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from decimal import ROUND_CEILING, Context, Decimal, InvalidOperation, localcontext
from hashlib import sha256
from pathlib import Path
from urllib.parse import unquote, urlsplit

from apex import funding_basis_engine as funding
from apex import liq_squeeze_radar as squeeze
from apex import mm_quoting_engine as mm
from apex import oev_oracle_engine as oev
from apex import onchain_flow_engine as onchain
from apex import tca_microstructure as tca
from apex import vol_surface_engine as vol
from apex import venue_sla_engine as sla
from apex.execution import sor_planner as sor

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
SCHEMA = "apex.live_public_feeds.v1"
ERROR_SCHEMA = "apex.live_public_feeds.error.v1"

USER_AGENT = "apex-public-feeds/1"  # generic: names no person, account or machine
MAX_RESPONSE_BYTES = 32 * 1024 * 1024
MAX_ERRORS = 200
MAX_RECORDS = 100_000
MAX_BOOK_LEVELS = 200
DEFAULT_TIMEOUT_S = 8.0

SOURCE_HOSTS = {
    "deribit_options": "www.deribit.com",
    "defillama_stablecoins": "stablecoins.llama.fi",
    "defillama_tvl": "api.llama.fi",
    "hyperliquid_l2": "api.hyperliquid.xyz",
    "hyperliquid_meta": "api.hyperliquid.xyz",
    "pyth_hermes": "hermes.pyth.network",
    "coinbase_spot": "api.exchange.coinbase.com",
    "kraken_spot": "api.kraken.com",
    "coinbase_l2": "api.exchange.coinbase.com",
    "kraken_l2": "api.kraken.com",
    "hyperliquid_funding": "api.hyperliquid.xyz",
    "hyperliquid_trades": "api.hyperliquid.xyz",
    "defillama_quote": "coins.llama.fi",
}
SOURCES = tuple(SOURCE_HOSTS)
PUBLIC_HOSTS = frozenset(SOURCE_HOSTS.values())

STATE_FILES = {
    "vol": "vol_surface.json", "onchain": "onchain_flow.json", "tca": "tca_report.json", "oev": "oev_oracle.json",
    "funding_basis": "funding_basis.json", "liq_squeeze": "liq_squeeze_radar.json", "mm_quoting": "mm_quoting.json",
    "sor": "sor_plan.json", "venue_sla": "venue_sla.json",
}
FEEDS = tuple(STATE_FILES)
ENGINE_SCHEMAS = {
    "vol": vol.SCHEMA, "onchain": onchain.SCHEMA, "tca": tca.SCHEMA, "oev": oev.SCHEMA,
    "funding_basis": funding.SCHEMA, "liq_squeeze": squeeze.SCHEMA, "mm_quoting": mm.SCHEMA,
    "sor": sor.SCHEMA, "venue_sla": sla.SCHEMA,
}
ENGINE_VERIFIERS = {
    "oev": oev.verify_snapshot, "funding_basis": funding.verify_funding_basis_snapshot,
    "liq_squeeze": squeeze.verify_liq_squeeze_snapshot, "mm_quoting": mm.verify_mm_quoting_snapshot,
    "sor": sor.verify_sor_plan, "venue_sla": sla.verify_venue_sla_snapshot,
}
STATUS_FILE = "live_public_feeds_status.json"
BREAKER_FILE = "live_public_feeds_breaker.json"

DERIBIT_API = "https://www.deribit.com/api/v2/public/"
DERIBIT_CURRENCIES = ("BTC", "ETH")
DERIBIT_EXPIRY_HOUR_UTC = 8
DEFILLAMA_STABLECOINS_URL = "https://stablecoins.llama.fi/stablecoins?includePrices=true"
DEFILLAMA_PROTOCOLS_URL = "https://api.llama.fi/protocols"
DEFAULT_STABLECOINS = ("USDC", "USDT", "USDT0", "USDe", "DAI", "FDUSD")
DEFAULT_REQUIRED_STABLECOINS = ("USDC", "USDT")
# DefiLlama slugs for the protocols the OEV and lending desks watch (morpho, hyperlend, felix, aave, HLP).
DEFAULT_PROTOCOLS = ("aave-v3", "morpho-blue", "hyperlend-pooled", "felix-cdp", "felix-vaults", "hyperliquid-hlp")
HL_INFO_URL = "https://api.hyperliquid.xyz/info"
HL_PUBLIC_INFO_FIELDS = {
    "metaAndAssetCtxs": {"type", "dex"}, "l2Book": {"type", "coin"},
    "fundingHistory": {"type", "coin", "startTime"}, "recentTrades": {"type", "coin"},
}
_PUBLIC_GET_PATHS = {
    "www.deribit.com": r"/api/v2/public/(get_book_summary_by_currency|get_index_price)",
    "stablecoins.llama.fi": r"/stablecoins",
    "api.llama.fi": r"/protocols",
    "coins.llama.fi": r"/prices/current/coingecko:bitcoin",
    "hermes.pyth.network": r"/v2/updates/price/latest",
    "api.exchange.coinbase.com": r"/products/[A-Z0-9]+-USD(/ticker|/book)?",
    "api.kraken.com": r"/0/public/(Ticker|Depth|AssetPairs)",
}
DEFAULT_L2_COINS = ("BTC", "ETH", "SOL", "HYPE")
DEFAULT_HIP3_L2_COINS = ("xyz:XYZ100", "xyz:SP500")
DEFAULT_ORACLE_ASSETS = ("BTC", "ETH", "SOL", "HYPE")
DEFAULT_HIP3_DEXES = ("xyz",)
COINBASE_PRODUCTS = {"BTC": "BTC-USD", "ETH": "ETH-USD", "SOL": "SOL-USD", "HYPE": "HYPE-USD"}
KRAKEN_PAIRS = {"BTC": "XBTUSD", "ETH": "ETHUSD", "SOL": "SOLUSD", "HYPE": "HYPEUSD"}
KRAKEN_RESULT_KEYS = {
    "XXBTZUSD": "BTC", "XBTUSD": "BTC", "XETHZUSD": "ETH", "ETHUSD": "ETH", "SOLUSD": "SOL", "HYPEUSD": "HYPE",
}
# Public Pyth price-feed ids (Crypto.<ASSET>/USD); identifiers of public feeds, not secrets.
PYTH_FEED_IDS = {
    "BTC": "e62df6c8b4a85fe1a67db44dc12de5db330f7ac66b72dc658afedf0f4a415b43",
    "ETH": "ff61491a931112ddf1bd8147cd1b641375f79f5825126d665480874634fd0ace",
    "SOL": "ef0d8b6fda2ceba41da15d4095d1da392a0d2f8ed0c6c7bc0f4cfac8c280b56d",
    "HYPE": "4279e31cc369bbcc2faf022b382b080e32a8e689ff20fbc530d2a603eb6cd98b",
}
PROVIDER_OF_SOURCE = {
    "hyperliquid_oracle": "hyperliquid", "hyperliquid_mark": "hyperliquid", "hip3_oracle": "hyperliquid_hip3",
    "hip3_mark": "hyperliquid_hip3", "cex_coinbase": "coinbase", "cex_kraken": "kraken", "pyth_hermes": "pyth",
}

CLOSED, OPEN, HALF_OPEN = "CLOSED", "OPEN", "HALF_OPEN"

_CTX = Context(prec=50)
# Engine-facing volatility inputs: well inside the 32-significant-digit exact-decimal bound.
_VOL_CTX = Context(prec=16)
_ZERO = Decimal(0)
_HUNDRED = Decimal(100)
_BP = Decimal(10_000)
_CONF_QUANTUM = Decimal("0.0001")
_MAX_MS = 2**63 - 1
_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}")
_CHAIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9 _.:/-]{0,63}")
_REASON = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}")
_PYTH_ID = re.compile(r"(?:0x)?([0-9a-fA-F]{64})")
_PYTH_INT = re.compile(r"-?[0-9]{1,40}")
_DERIBIT_INSTRUMENT = re.compile(
    r"(?P<cur>[A-Z]{2,10})-(?P<day>[0-9]{1,2})(?P<mon>[A-Z]{3})(?P<yy>[0-9]{2})"
    r"-(?P<strike>[0-9]{1,12}(?:d[0-9]{1,12})?)-(?P<cp>[CP])"
)
_MONTHS = {m: i for i, m in enumerate(("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV",
                                       "DEC"), start=1)}
_SECRET_WORDS = re.compile(
    r"api[_-]?key|apikey|secret|token|passw|signature|private|mnemonic|auth|bearer|session|cookie|cloid|nonce",
    re.IGNORECASE,
)
_HEX_SECRET = re.compile(r"0[xX][0-9a-fA-F]{64}")
_WALLET_ADDRESS = re.compile(r"0x[0-9a-f]{40}", re.IGNORECASE)
_SECRET_TEXT = (_HEX_SECRET, re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
                re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{16,}"))


class FeedError(Exception):
    """Fail-closed signal carrying a short machine-readable reason code (never upstream text)."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason if isinstance(reason, str) and _REASON.fullmatch(reason) else "feed_error"


# --- strict value parsing --------------------------------------------------------------------------


def _dec(value, *, positive: bool = False, nonnegative: bool = False) -> Decimal:
    """Exact finite Decimal from Decimal/int/str. bool, float, NaN, Inf and absurd magnitudes fail closed."""
    if isinstance(value, bool):
        raise FeedError("bool_not_number")
    if isinstance(value, float):
        raise FeedError("inexact_float")
    if isinstance(value, Decimal):
        number = value
    elif isinstance(value, int):
        number = Decimal(value)
    elif isinstance(value, str):
        if len(value) > 64:
            raise FeedError("malformed_number")
        try:
            number = Decimal(value.strip())
        except (InvalidOperation, ValueError):
            raise FeedError("malformed_number") from None
    else:
        raise FeedError("malformed_number" if value is not None else "missing_number")
    if not number.is_finite():
        raise FeedError("non_finite_number")
    if number and not -30 <= number.adjusted() <= 30:
        raise FeedError("number_out_of_range")
    if positive and number <= 0:
        raise FeedError("non_positive_number")
    if nonnegative and number < 0:
        raise FeedError("negative_number")
    return number if number else _ZERO


def _label(value) -> str | None:
    """A short ASCII label (asset, coin, slug); anything else (markup, long hex, spaces) is None."""
    if isinstance(value, str) and _LABEL.fullmatch(value) and not _WALLET_ADDRESS.search(value):
        return value
    return None


def _clock_ms(value, name: str = "now_ms") -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= _MAX_MS:
        raise ValueError(f"{name} must be a non-negative integer of UTC epoch milliseconds")
    return value


def _timeout(value) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value <= 120:
        raise ValueError("timeout_s must be a number in (0, 120]")
    return float(value)


def _labels(values, name: str) -> tuple[str, ...]:
    if isinstance(values, (str, bytes)) or not isinstance(values, Iterable):
        raise ValueError(f"{name} must be a sequence of labels")
    out = tuple(values)
    if any(_label(item) is None for item in out):
        raise ValueError(f"{name} must contain only short ASCII labels")
    return out


def _reject_constant(_name):
    raise FeedError("non_finite_json")


def _unique_object(pairs):
    doc = {}
    for key, value in pairs:
        if key in doc:
            raise FeedError("duplicate_json_key")
        doc[key] = value
    return doc


def decode_json(body):
    """Strict JSON: floats become Decimal; NaN/Infinity, duplicate keys and oversize bodies fail closed."""
    if isinstance(body, (bytes, bytearray)):
        if len(body) > MAX_RESPONSE_BYTES:
            raise FeedError("response_too_large")
        try:
            body = bytes(body).decode("utf-8")
        except UnicodeDecodeError:
            raise FeedError("malformed_json") from None
    if not isinstance(body, str):
        raise FeedError("malformed_json")
    if len(body) > MAX_RESPONSE_BYTES:
        raise FeedError("response_too_large")
    try:
        return json.loads(body, parse_float=Decimal, parse_constant=_reject_constant, object_pairs_hook=_unique_object)
    except (ValueError, RecursionError):
        raise FeedError("malformed_json") from None


# --- request guard and default transport -------------------------------------------------------------


def _payload_keys(value) -> Iterable[str]:
    if isinstance(value, Mapping):
        for key, item in value.items():
            yield str(key)
            yield from _payload_keys(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _payload_keys(item)


def check_public_request(url, method: str = "GET", payload=None, *, host: str | None = None) -> None:
    """Refuse anything that is not a plain public read: https to an allowlisted host, no credentials,
    no secret-like query or payload key, no 0x 64-hex value, no fragment, no custom port."""
    if method not in ("GET", "POST"):
        raise FeedError("refused_method")
    if not isinstance(url, str) or not 0 < len(url) <= 2048 or any(ch.isspace() or ord(ch) < 32 for ch in url):
        raise FeedError("refused_url")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise FeedError("refused_url") from None
    hostname = (parts.hostname or "").lower()
    if (parts.scheme != "https" or parts.username is not None or parts.password is not None or port is not None
            or parts.fragment or hostname not in PUBLIC_HOSTS or (host is not None and hostname != host)):
        raise FeedError("refused_url")
    target = unquote(f"{parts.path}?{parts.query}")
    if _SECRET_WORDS.search(target) or _WALLET_ADDRESS.search(target):
        raise FeedError("refused_secret_like_request")
    if payload is not None:
        if method != "POST" or not isinstance(payload, Mapping):
            raise FeedError("refused_payload")
        try:
            text = json.dumps(payload, sort_keys=True, allow_nan=False)
        except (TypeError, ValueError):
            raise FeedError("refused_payload") from None
        if (len(text) > 1024 or _WALLET_ADDRESS.search(text)
                or any(_SECRET_WORDS.search(k) for k in _payload_keys(payload))):
            raise FeedError("refused_secret_like_request")
    if method == "POST":
        kind = payload.get("type") if payload is not None else None
        if (url != HL_INFO_URL or not isinstance(kind, str) or kind not in HL_PUBLIC_INFO_FIELDS
                or set(payload) - HL_PUBLIC_INFO_FIELDS[kind]
                or any(type(value) not in (str, int) for value in payload.values())):
            raise FeedError("refused_public_route")
    else:
        allowed_path = _PUBLIC_GET_PATHS.get(hostname)
        if allowed_path is None or not re.fullmatch(allowed_path, parts.path):
            raise FeedError("refused_public_route")
        if hostname == SOURCE_HOSTS["coinbase_l2"] and parts.path.endswith("/book") and parts.query != "level=2":
            raise FeedError("refused_public_route")


class _RefuseRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect could leave the allowlisted host; refuse it instead of following."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise FeedError("refused_redirect")


def _build_opener():
    # ProxyHandler({}) ignores *_PROXY environment variables: no env reads, no proxy credentials.
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _RefuseRedirect())


def _read_body(response) -> bytes:
    body = response.read(MAX_RESPONSE_BYTES + 1)
    if len(body) > MAX_RESPONSE_BYTES:
        raise FeedError("response_too_large")
    encoding = ""
    headers = getattr(response, "headers", None)
    if headers is not None:
        encoding = (headers.get("Content-Encoding") or "").strip().lower()
    if encoding == "gzip":
        inflater = zlib.decompressobj(16 + zlib.MAX_WBITS)
        try:
            out = inflater.decompress(body, MAX_RESPONSE_BYTES + 1)
        except zlib.error:
            raise FeedError("malformed_gzip") from None
        if len(out) > MAX_RESPONSE_BYTES or inflater.unconsumed_tail:
            raise FeedError("response_too_large")
        return out
    if encoding not in ("", "identity"):
        raise FeedError("unsupported_encoding")
    return body


def urllib_transport(url, method: str = "GET", payload=None, timeout_s: float = DEFAULT_TIMEOUT_S):
    """The only network code: one unauthenticated public GET/POST, strict JSON reply.

    Headers are Accept, Accept-Encoding, User-Agent and (for POST) Content-Type only: no
    Authorization, cookie, API key or signature. Redirects and env proxies are refused.
    """
    timeout = _timeout(timeout_s)
    check_public_request(url, method, payload)
    headers = {"Accept": "application/json", "Accept-Encoding": "gzip", "User-Agent": USER_AGENT}
    data = None
    if payload is not None:
        data = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        response = _build_opener().open(request, timeout=timeout)
    except urllib.error.HTTPError as exc:
        exc.close()  # the status code is all we keep; never the body
        raise
    with response:
        body = _read_body(response)
    return decode_json(body)


def failure_reason(exc: BaseException) -> str:
    """Short reason code for a failed call; never the upstream message, URL or body."""
    if isinstance(exc, FeedError):
        return exc.reason
    if isinstance(exc, urllib.error.HTTPError):
        code = exc.code
        return f"http_{code}" if isinstance(code, int) and 100 <= code <= 599 else "http_error"
    if isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, BaseException):
        exc = exc.reason
    if isinstance(exc, TimeoutError):
        return "timeout"
    if isinstance(exc, ConnectionResetError):
        return "connection_reset"
    if isinstance(exc, ConnectionRefusedError):
        return "connection_refused"
    if isinstance(exc, ConnectionError):
        return "connection_error"
    if type(exc).__name__.startswith("SSL"):
        return "tls_error"
    if type(exc).__name__ == "gaierror":
        return "dns_failure"
    if isinstance(exc, urllib.error.URLError):
        return "network_error"
    if isinstance(exc, OSError):
        return "os_error"
    name = type(exc).__name__
    return name if _REASON.fullmatch(name) else "unexpected_error"


# --- per-source circuit breaker ----------------------------------------------------------------------


class FeedCircuitBreaker:
    """Consecutive-failure circuit per source. Every method takes an explicit `now_ms`."""

    def __init__(self, *, max_failures: int = 3, cooldown_ms: int = 120_000, sources: Sequence[str] = SOURCES):
        if isinstance(max_failures, bool) or not isinstance(max_failures, int) or not 1 <= max_failures <= 1000:
            raise ValueError("max_failures must be an integer in [1, 1000]")
        if isinstance(cooldown_ms, bool) or not isinstance(cooldown_ms, int) or not 0 <= cooldown_ms <= 86_400_000:
            raise ValueError("cooldown_ms must be an integer in [0, 86400000]")
        names = tuple(sources)
        if not names or any(not isinstance(s, str) or not _REASON.fullmatch(s) for s in names):
            raise ValueError("sources must be short labels")
        self.max_failures = max_failures
        self.cooldown_ms = cooldown_ms
        self._rows = {name: {"state": CLOSED, "failures": 0, "opened_ms": None, "last_reason": None} for name in names}
        self._trials: set[str] = set()

    def _row(self, source: str) -> dict:
        if source not in self._rows:
            raise ValueError(f"unknown source {source!r}" if isinstance(source, str) and len(source) < 64
                             else "unknown source")
        return self._rows[source]

    def state(self, source: str, now_ms: int) -> str:
        """Effective state without side effects: an OPEN circuit past its cooldown reads HALF_OPEN."""
        now = _clock_ms(now_ms)
        row = self._row(source)
        if row["state"] == OPEN and now >= row["opened_ms"] and now - row["opened_ms"] >= self.cooldown_ms:
            return HALF_OPEN
        return row["state"]

    def allow(self, source: str, now_ms: int) -> bool:
        """True when a call may go out. OPEN refuses until the cooldown ends, then allows one trial."""
        now = _clock_ms(now_ms)
        row = self._row(source)
        if row["state"] == CLOSED:
            return True
        if row["state"] == OPEN:
            if row["opened_ms"] > now:  # clock stepped back: restart the cooldown, never block forever
                row["opened_ms"] = now
            if now - row["opened_ms"] < self.cooldown_ms:
                return False
            row["state"] = HALF_OPEN
        if source in self._trials:  # HALF_OPEN: exactly one trial in flight
            return False
        self._trials.add(source)
        return True

    def record_success(self, source: str, now_ms: int) -> None:
        _clock_ms(now_ms)
        row = self._row(source)
        row.update(state=CLOSED, failures=0, opened_ms=None, last_reason=None)
        self._trials.discard(source)

    def record_failure(self, source: str, now_ms: int, reason: str = "failure") -> None:
        now = _clock_ms(now_ms)
        row = self._row(source)
        row["failures"] = min(row["failures"] + 1, 1_000_000)
        row["last_reason"] = reason if isinstance(reason, str) and _REASON.fullmatch(reason) else "failure"
        if row["state"] == HALF_OPEN or row["failures"] >= self.max_failures:
            row["state"], row["opened_ms"] = OPEN, now
        self._trials.discard(source)

    def snapshot(self, now_ms: int) -> dict:
        """JSON-ready view: effective state, failure count, when an OPEN circuit may retry."""
        now = _clock_ms(now_ms)
        out = {}
        for source in sorted(self._rows):
            row = self._rows[source]
            retry = row["opened_ms"] + self.cooldown_ms if row["state"] == OPEN else None
            out[source] = {"state": self.state(source, now), "consecutive_failures": row["failures"],
                           "opened_ms": row["opened_ms"], "retry_at_ms": retry, "last_reason": row["last_reason"]}
        return out

    def to_dict(self) -> dict:
        """Persisted form. A trial still in flight is saved as OPEN with its original open time."""
        rows = {}
        for source in sorted(self._rows):
            row = dict(self._rows[source])
            if row["state"] == HALF_OPEN:
                row["state"] = OPEN
            rows[source] = row
        return {"schema": f"{SCHEMA}.breaker", "max_failures": self.max_failures, "cooldown_ms": self.cooldown_ms,
                "sources": rows}

    @classmethod
    def from_dict(cls, data, *, max_failures: int = 3, cooldown_ms: int = 120_000,
                  sources: Sequence[str] = SOURCES) -> tuple["FeedCircuitBreaker", list[str]]:
        """Restore persisted rows. A malformed row starts CLOSED and is named in the returned notes."""
        breaker = cls(max_failures=max_failures, cooldown_ms=cooldown_ms, sources=sources)
        notes = []
        rows = data.get("sources") if isinstance(data, Mapping) else None
        if not isinstance(rows, Mapping):
            return breaker, ["breaker_state_reset"] if data is not None else []
        for source in breaker._rows:
            row = rows.get(source)
            if row is None:
                continue
            try:
                state, failures, opened = row["state"], row["failures"], row["opened_ms"]
                if state not in (CLOSED, OPEN) or isinstance(failures, bool) or not isinstance(failures, int):
                    raise ValueError
                if failures < 0 or (state == OPEN) != (opened is not None):
                    raise ValueError
                if opened is not None:
                    _clock_ms(opened)
                reason = row.get("last_reason")
                reason = reason if isinstance(reason, str) and _REASON.fullmatch(reason) else None
            except (KeyError, TypeError, ValueError):
                notes.append(f"breaker_row_reset:{source}")
                continue
            breaker._rows[source].update(state=state, failures=min(failures, 1_000_000), opened_ms=opened,
                                         last_reason=reason)
        return breaker, notes


# --- shared fetch plumbing ------------------------------------------------------------------------------


@dataclass(frozen=True)
class FeedResult:
    """One adapter run: the engine snapshot (or None), whether it is safe to publish, and why not."""

    feed: str
    engine_schema: str
    now_ms: int
    valid: bool
    snapshot: dict | None
    errors: tuple
    sources: Mapping
    unmeasured: tuple = ()
    extra: Mapping = field(default_factory=dict)

    def status(self) -> dict:
        sha = next((self.snapshot[key] for key in ("snapshot_sha256", "content_sha256", "plan_sha256")
                    if key in self.snapshot), None) if isinstance(self.snapshot, Mapping) else None
        return {"feed": self.feed, "engine_schema": self.engine_schema, "now_ms": self.now_ms, "valid": self.valid,
                "snapshot_sha256": sha if isinstance(sha, str) else None, "error_count": len(self.errors),
                "errors": [dict(row) for row in self.errors], "sources": {k: dict(v) for k, v in self.sources.items()},
                "unmeasured": list(self.unmeasured), **{k: v for k, v in self.extra.items()}}


@dataclass
class _Run:
    transport: Callable
    clock: Callable[[], int]
    breaker: FeedCircuitBreaker | None
    timeout_s: float
    errors: list = field(default_factory=list)
    counts: dict = field(default_factory=dict)

    def receipt_ms(self) -> int:
        return _clock_ms(self.clock(), "clock()")

    def reject(self, source: str, reason: str, ref: str | None = None) -> None:
        if len(self.errors) >= MAX_ERRORS:
            if not self.errors or self.errors[-1].get("reason") != "errors_truncated":
                self.errors.append({"source": "live_public_feeds", "reason": "errors_truncated"})
            return
        row = {"source": source, "reason": reason if _REASON.fullmatch(reason or "") else "feed_error"}
        safe = _label(ref)
        if safe is not None:
            row["ref"] = safe
        self.errors.append(row)

    def count(self, source: str, outcome: str) -> None:
        row = self.counts.setdefault(source, {"attempted": 0, "ok": 0, "failed": 0, "skipped": 0, "refused": 0})
        row[outcome] += 1

    def ok(self, source: str) -> bool:
        return self.counts.get(source, {}).get("ok", 0) > 0


def _fetch(run: _Run, source: str, url: str, parse: Callable, *, method: str = "GET", payload=None,
           ref: str | None = None, observe: Callable | None = None):
    """Guard, breaker, transport, strict decode and parse for one call; every failure lands in errors[]."""
    try:
        check_public_request(url, method, payload, host=SOURCE_HOSTS[source])
    except FeedError as exc:
        run.reject(source, exc.reason, ref)
        run.count(source, "refused")
        return None
    if run.breaker is not None and not run.breaker.allow(source, run.receipt_ms()):
        run.reject(source, "circuit_open", ref)
        run.count(source, "skipped")
        return None
    run.count(source, "attempted")
    started = run.receipt_ms() if observe is not None else None
    try:
        reply = run.transport(url, method=method, payload=payload, timeout_s=run.timeout_s)
    except Exception as exc:  # isolate every transport failure (ISP reset, 401, 5xx, timeout) into errors[]
        reply, failure = None, failure_reason(exc)
    else:
        failure = None
    received = run.receipt_ms()  # receipt clock; a broken injected clock raises loudly instead of being swallowed
    if failure is None:
        try:
            doc = decode_json(reply) if isinstance(reply, (bytes, bytearray, str)) else reply
            value = parse(doc, received)
        except Exception as exc:  # a malformed reply is a source failure, never a crash
            failure = failure_reason(exc)
    if observe is not None:
        observe(started, received, failure)
    if failure is not None:
        if run.breaker is not None:
            run.breaker.record_failure(source, run.receipt_ms(), failure)
        run.reject(source, failure, ref)
        run.count(source, "failed")
        return None
    if run.breaker is not None:
        run.breaker.record_success(source, run.receipt_ms())
    run.count(source, "ok")
    return value


def _run(transport, clock, breaker, timeout_s) -> _Run:
    if not callable(transport) or not callable(clock):
        raise ValueError("transport and clock must be callables (no wall-clock default in core)")
    if breaker is not None and not isinstance(breaker, FeedCircuitBreaker):
        raise ValueError("breaker must be a FeedCircuitBreaker or None")
    return _Run(transport, clock, breaker, _timeout(timeout_s))


def _records(doc, key: str | None = None) -> list:
    rows = doc.get(key) if key is not None and isinstance(doc, Mapping) else doc
    if not isinstance(rows, list):
        raise FeedError("unexpected_payload_shape")
    if len(rows) > MAX_RECORDS:
        raise FeedError("too_many_records")
    return rows


def _engine(run: _Run, build: Callable):
    try:
        return build()
    except (ValueError, TypeError, ArithmeticError) as exc:
        run.reject("engine", "engine_error", type(exc).__name__)
        return None


def _result(feed, run, now_ms, snapshot, valid, unmeasured=(), extra=None) -> FeedResult:
    return FeedResult(feed=feed, engine_schema=ENGINE_SCHEMAS[feed], now_ms=now_ms, valid=bool(valid and snapshot),
                      snapshot=snapshot, errors=tuple(run.errors), sources=dict(sorted(run.counts.items())),
                      unmeasured=tuple(unmeasured), extra=extra or {})


# --- adapter 1: Deribit public options chain -> vol_surface_engine ------------------------------------------


def deribit_book_url(currency: str) -> str:
    return f"{DERIBIT_API}get_book_summary_by_currency?currency={currency}&kind=option"


def deribit_index_url(currency: str) -> str:
    return f"{DERIBIT_API}get_index_price?index_name={currency.lower()}_usd"


def parse_deribit_instrument(name) -> tuple[str, int, Decimal, str]:
    """`BTC-28NOV26-100000-C` -> ("BTC", expiry ms at 08:00 UTC, Decimal strike, "call")."""
    match = _DERIBIT_INSTRUMENT.fullmatch(name) if isinstance(name, str) else None
    if match is None or match["mon"] not in _MONTHS:
        raise FeedError("malformed_instrument")
    try:
        expiry = datetime(2000 + int(match["yy"]), _MONTHS[match["mon"]], int(match["day"]), DERIBIT_EXPIRY_HOUR_UTC,
                          tzinfo=timezone.utc)
    except ValueError:
        raise FeedError("malformed_instrument") from None
    strike = _dec(match["strike"].replace("d", "."), positive=True)
    return match["cur"], int(expiry.timestamp()) * 1000, strike, "call" if match["cp"] == "C" else "put"


def _deribit_result(doc):
    if not isinstance(doc, Mapping) or doc.get("error") is not None or "result" not in doc:
        raise FeedError("venue_error")
    return doc["result"]


def parse_deribit_index(doc, _received_ms: int = 0) -> Decimal:
    result = _deribit_result(doc)
    if not isinstance(result, Mapping):
        raise FeedError("unexpected_payload_shape")
    return _dec(result.get("index_price"), positive=True)


def _iv_or_none(value) -> Decimal | None:
    if value is None:
        return None
    iv = _dec(value, nonnegative=True)
    return iv / _HUNDRED if iv else None  # Deribit reports 0 when a side has no quote


def parse_deribit_book(doc, currency: str, spot: Decimal, received_ms: int) -> tuple[list, list]:
    """Book summary rows -> (OptionQuote list, (reason, ref) rejections). One bad row never sinks the chain."""
    quotes, rejected = [], []
    for row in _records(_deribit_result(doc)):
        ref = _label(row.get("instrument_name")) if isinstance(row, Mapping) else None
        try:
            if not isinstance(row, Mapping):
                raise FeedError("malformed_record")
            underlying, expiry_ms, strike, opt_type = parse_deribit_instrument(row.get("instrument_name"))
            if underlying != currency:
                raise FeedError("currency_mismatch")
            with localcontext(_CTX):
                mark_iv = _dec(row.get("mark_iv"), positive=True) / _HUNDRED
                mark_price = row.get("mark_price")
                mark_usd = None if mark_price is None else _dec(mark_price, nonnegative=True) * spot
                quotes.append(vol.OptionQuote(
                    underlying=underlying, venue="deribit", expiry_ms=expiry_ms, strike=strike, opt_type=opt_type,
                    bid_iv=_iv_or_none(row.get("bid_iv")), ask_iv=_iv_or_none(row.get("ask_iv")), mark_iv=mark_iv,
                    open_interest_contracts=_dec(row.get("open_interest"), nonnegative=True),
                    contract_size=Decimal(1), mark_px_usd=mark_usd, ts_ms=received_ms,
                ))
        except FeedError as exc:
            rejected.append((exc.reason, ref))
    return quotes, rejected


def fetch_deribit_vol_surface(*, transport: Callable, clock: Callable[[], int],
                              breaker: FeedCircuitBreaker | None = None,
                              currencies: Sequence[str] = DERIBIT_CURRENCIES, timeout_s: float = DEFAULT_TIMEOUT_S,
                              cfg: vol.VolSurfaceConfig | None = None) -> FeedResult:
    """Deribit public option chains (index first, then the chain) -> `build_vol_surface_snapshot`.

    Realized vol and portfolio equity are not public inputs here, so VRP and tail hedges stay None.
    Valid when at least one underlying has a priced expiry.
    """
    run = _run(transport, clock, breaker, timeout_s)
    spots, quotes = {}, []
    for currency in _labels(currencies, "currencies"):
        spot = _fetch(run, "deribit_options", deribit_index_url(currency), parse_deribit_index, ref=currency)
        if spot is None:
            continue
        parsed = _fetch(run, "deribit_options", deribit_book_url(currency),
                        lambda doc, received, c=currency, s=spot: parse_deribit_book(doc, c, s, received), ref=currency)
        if parsed is None:
            continue
        chain, rejected = parsed
        for reason, ref in rejected:
            run.reject("deribit_options", reason, ref)
        if chain:
            spots[currency] = spot
            quotes.extend(chain)
    now_ms = run.receipt_ms()
    snapshot = _engine(run, lambda: vol.build_vol_surface_snapshot(spots, quotes, now_ms, None, None, cfg))
    valid = snapshot is not None and any(row["expiries"] for row in snapshot["assets"].values())
    return _result("vol", run, now_ms, snapshot, valid, ("realized_vol_by_asset", "portfolio_equity_usd"))


# --- adapter 2: DefiLlama stablecoins and protocol TVL -> onchain_flow_engine --------------------------------


def _pegged_usd(value) -> Decimal:
    if not isinstance(value, Mapping):
        raise FeedError("missing_circulating")
    return _dec(value.get("peggedUSD"), nonnegative=True)


def parse_defillama_stablecoins(doc, wanted: Sequence[str], received_ms: int) -> tuple[list, list]:
    """peggedAssets -> (StablecoinSnapshot list, (reason, ref) rejections incl. symbols not listed).

    Same-symbol USD-pegged rows are ranked by circulating supply first; only the largest is read.
    If that one is malformed the symbol is rejected (fail closed), never replaced by a smaller
    look-alike, and an exact tie is ambiguous.
    """
    wanted = tuple(wanted)
    candidates, rejected, records = {}, [], []
    for row in _records(doc, "peggedAssets"):
        if not isinstance(row, Mapping) or row.get("symbol") not in wanted or row.get("pegType") != "peggedUSD":
            continue
        try:
            candidates.setdefault(row["symbol"], []).append((_pegged_usd(row.get("circulating")), row))
        except FeedError as exc:
            rejected.append((exc.reason, row["symbol"]))
    for symbol in sorted(candidates):
        ranked = sorted(candidates[symbol], key=lambda item: item[0], reverse=True)
        if len(ranked) > 1 and ranked[0][0] == ranked[1][0]:
            rejected.append(("ambiguous_symbol", symbol))
            continue
        supply, row = ranked[0]
        try:
            price = _dec(row.get("price"), positive=True)
            previous = _pegged_usd(row.get("circulatingPrevDay"))
        except FeedError as exc:
            rejected.append((exc.reason, symbol))
            continue
        with localcontext(_CTX):
            records.append(onchain.StablecoinSnapshot(symbol=symbol, price_usd=price, total_supply_usd=supply,
                                                      net_mint_24h_usd=supply - previous, dex_pool_share_pct=_ZERO,
                                                      ts_ms=received_ms))
    found = set(candidates) | {ref for _, ref in rejected}
    rejected.extend(("symbol_not_listed", symbol) for symbol in wanted if symbol not in found)
    return records, rejected


def parse_defillama_protocols(doc, wanted: Sequence[str], received_ms: int) -> tuple[list, list]:
    """protocols -> (ProtocolTvlSnapshot list keyed by DefiLlama slug, (reason, ref) rejections)."""
    wanted = tuple(wanted)
    records, rejected, seen = [], [], set()
    for row in _records(doc):
        if not isinstance(row, Mapping) or row.get("slug") not in wanted:
            continue
        slug = row["slug"]
        if slug in seen:
            rejected.append(("duplicate_record", slug))
            records = [r for r in records if r.protocol != slug]
            continue
        seen.add(slug)
        try:
            chain = row.get("chain")
            if not isinstance(chain, str) or not _CHAIN.fullmatch(chain):
                raise FeedError("malformed_chain")
            records.append(onchain.ProtocolTvlSnapshot(
                protocol=slug, chain=chain.lower(), tvl_usd=_dec(row.get("tvl"), nonnegative=True),
                tvl_change_24h_pct=_dec(row.get("change_1d")), tvl_change_7d_pct=_dec(row.get("change_7d")),
                utilization_pct=_ZERO, ts_ms=received_ms,
            ))
        except FeedError as exc:
            rejected.append((exc.reason, slug))
    rejected.extend(("protocol_not_listed", slug) for slug in wanted if slug not in seen)
    return records, rejected


def fetch_defillama_onchain_flow(*, transport: Callable, clock: Callable[[], int],
                                 breaker: FeedCircuitBreaker | None = None,
                                 stablecoins: Sequence[str] = DEFAULT_STABLECOINS,
                                 required_stablecoins: Sequence[str] = DEFAULT_REQUIRED_STABLECOINS,
                                 protocols: Sequence[str] = DEFAULT_PROTOCOLS, timeout_s: float = DEFAULT_TIMEOUT_S,
                                 cfg: onchain.OnchainFlowConfig | None = None) -> FeedResult:
    """DefiLlama stablecoin pegs/supply and protocol TVL -> `build_onchain_flow_snapshot`.

    Reserves and cohorts are not public here and stay empty. Required stablecoins fail closed
    (CRIT, haircut 100 %) in the engine when the reply lacks them. Valid only when both DefiLlama
    sources answered and at least one stablecoin parsed: a missing section would read as "no alert".
    """
    run = _run(transport, clock, breaker, timeout_s)
    wanted, required = _labels(stablecoins, "stablecoins"), _labels(required_stablecoins, "required_stablecoins")
    slugs = _labels(protocols, "protocols")
    stable = _fetch(run, "defillama_stablecoins", DEFILLAMA_STABLECOINS_URL,
                    lambda doc, received: parse_defillama_stablecoins(doc, wanted, received))
    tvl = _fetch(run, "defillama_tvl", DEFILLAMA_PROTOCOLS_URL,
                 lambda doc, received: parse_defillama_protocols(doc, slugs, received))
    stable_rows, tvl_rows = [], []
    for source, parsed, rows in (("defillama_stablecoins", stable, stable_rows), ("defillama_tvl", tvl, tvl_rows)):
        if parsed is not None:
            rows.extend(parsed[0])
            for reason, ref in parsed[1]:
                run.reject(source, reason, ref)
    now_ms = run.receipt_ms()
    if cfg is None:
        cfg = onchain.OnchainFlowConfig(required_stablecoins=required if stable is not None else ())
    snapshot = _engine(run, lambda: onchain.build_onchain_flow_snapshot(stable_rows, [], [], tvl_rows, now_ms, cfg))
    valid = (snapshot is not None and run.ok("defillama_stablecoins") and run.ok("defillama_tvl")
             and any(row["telemetry"] == "ok" for row in snapshot["stablecoins"]))
    unmeasured = ("stablecoins.dex_pool_share_pct", "protocols.utilization_pct", "venue_reserves", "cohorts")
    return _result("onchain", run, now_ms, snapshot, valid, unmeasured)


# --- adapter 3: Hyperliquid public L2 books -> tca_microstructure pre-trade ladders ---------------------------


def _side(levels, *, descending: bool) -> list[tuple[Decimal, Decimal]]:
    if not isinstance(levels, list) or not levels:
        raise FeedError("empty_book_side")
    if len(levels) > MAX_BOOK_LEVELS:
        raise FeedError("too_many_levels")
    out = []
    for level in levels:
        if not isinstance(level, Mapping):
            raise FeedError("malformed_level")
        out.append((_dec(level.get("px"), positive=True), _dec(level.get("sz"), positive=True)))
    prices = [px for px, _ in out]
    ordered = all(a > b for a, b in zip(prices, prices[1:])) if descending else all(
        a < b for a, b in zip(prices, prices[1:]))
    if not ordered:
        raise FeedError("unsorted_levels")
    return out


def parse_hl_l2_book(doc, coin: str, received_ms: int) -> tca.L2Book:
    """`{"coin", "levels": [bids, asks]}` -> L2Book, strictly sorted, positive and uncrossed."""
    if doc is None:
        raise FeedError("coin_not_listed")
    if not isinstance(doc, Mapping) or not isinstance(doc.get("levels"), list) or len(doc["levels"]) != 2:
        raise FeedError("unexpected_payload_shape")
    if doc.get("coin") != coin:
        raise FeedError("coin_mismatch")
    bids = _side(doc["levels"][0], descending=True)
    asks = _side(doc["levels"][1], descending=False)
    if bids[0][0] >= asks[0][0]:
        raise FeedError("crossed_book")
    return tca.L2Book(venue="hyperliquid", symbol=coin, bids=bids, asks=asks, ts_ms=received_ms)


def parse_hl_contexts(doc, _received_ms: int = 0) -> list[tuple[str, Mapping]]:
    """`metaAndAssetCtxs` -> [(name, ctx)] for listed, non-delisted markets with a valid label."""
    return [(market["name"], ctx) for market, ctx in _hl_context_rows(doc)]


def _hl_context_rows(doc):
    if not isinstance(doc, list) or len(doc) != 2 or not isinstance(doc[0], Mapping):
        raise FeedError("unexpected_payload_shape")
    universe, contexts = _records(doc[0], "universe"), _records(doc[1])
    if len(universe) != len(contexts):
        raise FeedError("universe_context_mismatch")
    for market, ctx in zip(universe, contexts):
        if not isinstance(market, Mapping) or not isinstance(ctx, Mapping) or market.get("isDelisted") is True:
            continue
        name = _label(market.get("name"))
        if name is not None:
            yield market, ctx


def _hl_contexts_payload(dex: str | None) -> dict:
    return {"type": "metaAndAssetCtxs", **({"dex": dex} if dex else {})}


def fetch_hl_l2_tca(*, transport: Callable, clock: Callable[[], int], breaker: FeedCircuitBreaker | None = None,
                    coins: Sequence[str] = DEFAULT_L2_COINS, hip3_coins: Sequence[str] = DEFAULT_HIP3_L2_COINS,
                    timeout_s: float = DEFAULT_TIMEOUT_S, cfg: tca.TCAConfig | None = None) -> FeedResult:
    """Hyperliquid public `l2Book` per coin -> `build_tca_report(fills=[], books=...)` slippage ladders.

    HIP-3 coins are polled only when their DEX's `metaAndAssetCtxs` lists them (an unlisted coin
    makes the info endpoint answer 5xx, which would trip the breaker for every coin). Fees default
    to zero (supply `TCAConfig.venue_fee_bp`); there are no fills, so post-trade TCA stays empty.
    """
    run = _run(transport, clock, breaker, timeout_s)
    wanted = list(_labels(coins, "coins"))
    hip3 = _labels(hip3_coins, "hip3_coins")
    for dex in sorted({coin.split(":", 1)[0] for coin in hip3 if ":" in coin}):
        listed = _fetch(run, "hyperliquid_meta", HL_INFO_URL, lambda doc, _r: {name for name, _ in parse_hl_contexts(doc)},
                        method="POST", payload=_hl_contexts_payload(dex), ref=dex)
        for coin in (c for c in hip3 if c.startswith(f"{dex}:")):
            if listed is None:
                run.reject("hyperliquid_meta", "hip3_listing_unavailable", coin)
            elif coin in listed:
                wanted.append(coin)
            else:
                run.reject("hyperliquid_meta", "coin_not_listed", coin)
    for coin in (c for c in hip3 if ":" not in c):
        run.reject("hyperliquid_meta", "malformed_hip3_coin", coin)
    books = []
    for coin in dict.fromkeys(wanted):
        book = _fetch(run, "hyperliquid_l2", HL_INFO_URL,
                      lambda doc, received, c=coin: parse_hl_l2_book(doc, c, received),
                      method="POST", payload={"type": "l2Book", "coin": coin}, ref=coin)
        if book is not None:
            books.append(book)
    now_ms = run.receipt_ms()
    snapshot = _engine(run, lambda: tca.build_tca_report([], books, now_ms, cfg))
    valid = snapshot is not None and bool(snapshot.get("pre_trade_ladders"))
    return _result("tca", run, now_ms, snapshot, valid, ("fills", "venue_fee_bp"))


# --- adapter 4: multi-oracle public quorum -> oev_oracle_engine ---------------------------------------------


def coinbase_ticker_url(product: str) -> str:
    return f"https://api.exchange.coinbase.com/products/{product}/ticker"


def kraken_ticker_url(pairs: Sequence[str]) -> str:
    return "https://api.kraken.com/0/public/Ticker?pair=" + ",".join(pairs)


def pyth_latest_url(feed_ids: Sequence[str]) -> str:
    return ("https://hermes.pyth.network/v2/updates/price/latest?" + "&".join(f"ids[]={i}" for i in feed_ids)
            + "&parsed=true")


def _mid(bid, ask) -> Decimal:
    bid, ask = _dec(bid, positive=True), _dec(ask, positive=True)
    if bid >= ask:
        raise FeedError("crossed_quote")
    with localcontext(_CTX):
        return (bid + ask) / 2


def parse_coinbase_ticker(doc, _received_ms: int = 0) -> Decimal:
    if not isinstance(doc, Mapping) or "bid" not in doc or "ask" not in doc:
        raise FeedError("venue_error")
    return _mid(doc["bid"], doc["ask"])


def parse_kraken_ticker(doc, _received_ms: int = 0) -> dict[str, Decimal]:
    if not isinstance(doc, Mapping) or doc.get("error") not in ([], None) or not isinstance(doc.get("result"), Mapping):
        raise FeedError("venue_error")
    out = {}
    for key, row in doc["result"].items():
        asset = KRAKEN_RESULT_KEYS.get(key)
        if asset is None or not isinstance(row, Mapping):
            continue
        ask, bid = row.get("a"), row.get("b")
        if not isinstance(ask, list) or not isinstance(bid, list) or not ask or not bid:
            raise FeedError("unexpected_payload_shape")
        out[asset] = _mid(bid[0], ask[0])
    return out


def parse_pyth_latest(doc, _received_ms: int = 0) -> dict[str, tuple[Decimal, Decimal]]:
    """`parsed[]` -> {feed id (lowercase hex): (price, confidence_bp)}; a bad feed is skipped, not guessed."""
    out = {}
    for row in _records(doc, "parsed"):
        if not isinstance(row, Mapping) or not isinstance(row.get("price"), Mapping):
            continue
        match = _PYTH_ID.fullmatch(row.get("id")) if isinstance(row.get("id"), str) else None
        price, conf, expo = row["price"].get("price"), row["price"].get("conf"), row["price"].get("expo")
        if (match is None or not isinstance(price, str) or not _PYTH_INT.fullmatch(price) or not isinstance(conf, str)
                or not _PYTH_INT.fullmatch(conf) or isinstance(expo, bool) or not isinstance(expo, int)
                or not -30 <= expo <= 30):
            continue
        with localcontext(_CTX):
            value = Decimal(int(price)).scaleb(expo)
            spread = Decimal(int(conf)).scaleb(expo)
            if value <= 0 or spread < 0:
                continue
            out[match.group(1).lower()] = (value, (spread / value * _BP).quantize(_CONF_QUANTUM, rounding=ROUND_CEILING))
    return out


def _coverage(snapshot: Mapping | None) -> dict:
    """Independent providers among each asset's fresh, non-outlier quotes (HL oracle + mark count once)."""
    out = {}
    for row in (snapshot or {}).get("oracle_quorum", []):
        if row.get("status") != "QUORUM":
            continue
        providers = sorted({PROVIDER_OF_SOURCE.get(src["source"], src["source"]) for src in row["sources"]
                            if not src["outlier"]})
        out[row["asset"]] = {"independent_providers": len(providers), "providers": providers}
    return out


def fetch_multi_oracle_oev(*, transport: Callable, clock: Callable[[], int],
                           breaker: FeedCircuitBreaker | None = None,
                           assets: Sequence[str] = DEFAULT_ORACLE_ASSETS,
                           hip3_dexes: Sequence[str] = DEFAULT_HIP3_DEXES, positions: Sequence = (),
                           timeout_s: float = DEFAULT_TIMEOUT_S, cfg: oev.OEVConfig | None = None) -> FeedResult:
    """Hyperliquid oracle/mark + Coinbase + Kraken + Pyth Hermes quotes -> `build_oev_snapshot`.

    Positions default to none (no public position feed is read), so cliffs and auctions stay empty.
    Valid when at least one asset reaches quorum. `extra.quorum_coverage` counts independent providers.
    """
    run = _run(transport, clock, breaker, timeout_s)
    wanted = _labels(assets, "assets")
    dexes = _labels(hip3_dexes, "hip3_dexes")
    quotes = []

    def add(asset, source, price, ts_ms, confidence=_ZERO):
        quotes.append(oev.OracleQuote(asset=asset, source=source, price=price, ts_ms=ts_ms, confidence_bp=confidence))

    def contexts(dex):
        return _fetch(run, "hyperliquid_meta", HL_INFO_URL, lambda doc, received: (received, parse_hl_contexts(doc)),
                      method="POST", payload=_hl_contexts_payload(dex), ref=dex or "core")

    def add_contexts(rows, received, oracle_source, mark_source, keep):
        for name, ctx in rows:
            if not keep(name, ctx):
                continue
            for key, source in (("oraclePx", oracle_source), ("markPx", mark_source)):
                if key not in ctx:
                    continue
                try:
                    add(name, source, _dec(ctx[key], positive=True), received)
                except FeedError as exc:
                    run.reject("hyperliquid_meta", exc.reason, name)

    core = contexts(None)
    if core is not None:
        received, rows = core
        listed = {name for name, _ in rows}
        add_contexts(rows, received, "hyperliquid_oracle", "hyperliquid_mark", lambda name, _ctx: name in wanted)
        for asset in wanted:
            if asset not in listed:
                run.reject("hyperliquid_meta", "asset_not_listed", asset)

    def live_hip3(name, ctx):
        try:
            return _dec(ctx.get("openInterest", "0"), nonnegative=True) > 0
        except FeedError as exc:
            run.reject("hyperliquid_meta", exc.reason, name)
            return False

    for dex in dexes:
        got = contexts(dex)
        if got is not None:
            add_contexts(got[1], got[0], "hip3_oracle", "hip3_mark", live_hip3)

    for asset in wanted:
        product = COINBASE_PRODUCTS.get(asset)
        if product is None:
            continue
        got = _fetch(run, "coinbase_spot", coinbase_ticker_url(product),
                     lambda doc, received: (received, parse_coinbase_ticker(doc)), ref=asset)
        if got is not None:
            add(asset, "cex_coinbase", got[1], got[0])

    pairs = [KRAKEN_PAIRS[a] for a in wanted if a in KRAKEN_PAIRS]
    if pairs:
        got = _fetch(run, "kraken_spot", kraken_ticker_url(pairs), lambda doc, received: (received, parse_kraken_ticker(doc)))
        if got is not None:
            received, mids = got
            for asset in wanted:
                if asset in mids:
                    add(asset, "cex_kraken", mids[asset], received)
                elif asset in KRAKEN_PAIRS:
                    run.reject("kraken_spot", "pair_missing", asset)

    ids = {PYTH_FEED_IDS[a]: a for a in wanted if a in PYTH_FEED_IDS}
    if ids:
        got = _fetch(run, "pyth_hermes", pyth_latest_url(list(ids)), lambda doc, received: (received, parse_pyth_latest(doc)))
        if got is not None:
            received, feeds = got
            for feed_id, asset in ids.items():
                if feed_id in feeds:
                    add(asset, "pyth_hermes", feeds[feed_id][0], received, feeds[feed_id][1])
                else:
                    run.reject("pyth_hermes", "feed_missing", asset)

    now_ms = run.receipt_ms()
    snapshot = _engine(run, lambda: oev.build_oev_snapshot(quotes, list(positions), now_ms, cfg, errors=list(run.errors)))
    valid = snapshot is not None and any(row["status"] == "QUORUM" for row in snapshot["oracle_quorum"])
    return _result("oev", run, now_ms, snapshot, valid, ("lending_positions",),
                   {"quorum_coverage": _coverage(snapshot)})


# --- shared public books and perpetual context --------------------------------------------------------

_BOOK_AGE_MS = 5_000
_CARRY_RADAR_BATCH_AGE_MS = 30_000
_HOUR_MS = 3_600_000
_MILLISECOND = timedelta(milliseconds=1)
_SOR_COINS = DEFAULT_L2_COINS[:3]
_COINBASE_ROOT = "https://api.exchange.coinbase.com/products"
_KRAKEN_ROOT = "https://api.kraken.com/0/public"
_LLAMA_BTC = "https://coins.llama.fi/prices/current/coingecko:bitcoin"
# Published base fee tiers in bp, independent of account tier, rebates and builder fees.
_HL_MAKER_BP, _HL_TAKER_BP = Decimal("1.5"), Decimal("4.5")
_CB_MAKER_BP, _CB_TAKER_BP = Decimal(40), Decimal(60)
_KRAKEN_TAKER_BP = Decimal(40)


@dataclass(frozen=True)
class _PerpContext:
    mark: Decimal
    oracle: Decimal
    open_interest: Decimal
    funding: Decimal
    volume: Decimal
    size_decimals: int
    max_leverage: Decimal
    received_ms: int

    def grid(self, book):
        # Native perps allow five significant figures, a size-dependent
        # decimal cap, and all integer prices. Use the coarser touch grid.
        size = Decimal(10) ** -self.size_decimals
        touch = book.asks[0][0]
        exponent = min(0, max(touch.adjusted() - 4, self.size_decimals - 6))
        return Decimal(10) ** exponent, size


def _perp_contexts(run):
    def parse(doc, received_ms):
        rows = {}
        seen = set()
        for market, ctx in _hl_context_rows(doc):
            coin = market["name"]
            if coin not in DEFAULT_L2_COINS:
                continue
            if coin in seen:
                raise FeedError("duplicate_market_context")
            seen.add(coin)
            try:
                places = _clock_ms(market.get("szDecimals"), "szDecimals")
                if places > 6:
                    raise FeedError("invalid_market_grid")
                rows[coin] = _PerpContext(
                    _dec(ctx.get("markPx"), positive=True), _dec(ctx.get("oraclePx"), positive=True),
                    _dec(ctx.get("openInterest"), nonnegative=True), _dec(ctx.get("funding")),
                    _dec(ctx.get("dayNtlVlm"), nonnegative=True), places,
                    _dec(market.get("maxLeverage"), positive=True), received_ms,
                )
            except (FeedError, ValueError) as exc:
                run.reject("hyperliquid_meta", failure_reason(exc), coin)
        if not rows:
            raise FeedError("no_perp_contexts")
        return rows

    return _fetch(run, "hyperliquid_meta", HL_INFO_URL, parse, method="POST",
                  payload=_hl_contexts_payload(None)) or {}


def _event_age(event, received_ms, max_age_ms=None):
    if type(event) is not int or event <= 0:
        raise FeedError("invalid_quote_time")
    if event > received_ms:
        raise FeedError("future_quote")
    age = received_ms - event
    if max_age_ms is not None and age > max_age_ms:
        raise FeedError("stale_quote")
    return age


def _hl_book(doc, coin, received_ms, max_age_ms):
    book = parse_hl_l2_book(doc, coin, received_ms)
    event = doc.get("time")
    _event_age(event, received_ms, max_age_ms)
    return replace(book, ts_ms=event)


def _fetch_hl_book(run, coin):
    return _fetch(run, "hyperliquid_l2", HL_INFO_URL,
                  lambda doc, ms: _hl_book(doc, coin, ms, _BOOK_AGE_MS),
                  method="POST", payload={"type": "l2Book", "coin": coin}, ref=coin)


def _kraken_result(doc):
    if not isinstance(doc, Mapping) or doc.get("error") != [] or not isinstance(doc.get("result"), Mapping):
        raise FeedError("venue_error")
    return doc["result"]


def _kraken_depth(doc, coin):
    matches = [value for pair, value in _kraken_result(doc).items() if KRAKEN_RESULT_KEYS.get(pair) == coin]
    if len(matches) != 1 or not isinstance(matches[0], Mapping):
        raise FeedError("pair_mismatch")
    return matches[0]


def _coinbase_event(doc):
    value = doc.get("time")
    if not isinstance(value, str) or len(value) > 40:
        raise FeedError("invalid_quote_time")
    try:
        dt = datetime.fromisoformat(value)
        if dt.utcoffset() is not None:
            delta = dt - datetime(1970, 1, 1, tzinfo=timezone.utc)
            return delta // _MILLISECOND
    except (ValueError, OverflowError):
        pass
    raise FeedError("invalid_quote_time")


def _cex_book(doc, venue, coin, received_ms, max_age_ms):
    if venue == "kraken":
        doc = _kraken_depth(doc, coin)
        # Kraken Depth timestamps describe individual levels, not the snapshot.
        event = received_ms
    elif isinstance(doc, Mapping) and not doc.get("auction_mode"):
        event = _coinbase_event(doc)
        _event_age(event, received_ms, max_age_ms)
    else:
        raise FeedError("venue_error")
    sides = []
    for name in ("bids", "asks"):
        levels = []
        for row in _records(doc, name)[:MAX_BOOK_LEVELS]:
            if not isinstance(row, list) or len(row) < 2:
                raise FeedError("malformed_level")
            levels.append({"px": row[0], "sz": row[1]})
        sides.append(_side(levels, descending=name == "bids"))
    bids, asks = sides
    _mid(bids[0][0], asks[0][0])
    return tca.L2Book(f"{venue}-spot", coin, bids, asks, event)


def _depth_url(venue, coin):
    if venue == "kraken":
        return f"{_KRAKEN_ROOT}/Depth?pair={KRAKEN_PAIRS[coin]}&count=20"
    return f"{_COINBASE_ROOT}/{COINBASE_PRODUCTS[coin]}/book?level=2"


def _fetch_spot_book(run, venue, coin):
    return _fetch(run, f"{venue}_l2", _depth_url(venue, coin),
                  lambda doc, ms: _cex_book(doc, venue, coin, ms, _BOOK_AGE_MS), ref=coin)


def _book_mid(book):
    return _mid(book.bids[0][0], book.asks[0][0])


def _near_depth(book):
    """Conservative two-sided 10 bp depth: the smaller executable side."""
    mid = _book_mid(book)
    return min(sum((px * qty for px, qty in side if abs(px - mid) * 1000 <= mid), _ZERO)
               for side in (book.bids, book.asks))


def _fresh_book(run, book, now_ms, max_age_ms=_BOOK_AGE_MS):
    source = book.venue.removesuffix("-spot").removesuffix("-perp") + "_l2"
    try:
        _event_age(book.ts_ms, now_ms, max_age_ms)
    except FeedError as exc:
        run.reject(source, exc.reason, book.symbol)
        return False
    return True


# --- institutional snapshots -------------------------------------------------------------------------


def fetch_funding_basis_snapshot(*, transport, clock, breaker=None, timeout_s=DEFAULT_TIMEOUT_S) -> FeedResult:
    run = _run(transport, clock, breaker, timeout_s)
    contexts = _perp_contexts(run)
    inputs = []
    for coin, ctx in contexts.items():
        book = _fetch_hl_book(run, coin)
        if book is not None:
            spots = [_fetch_spot_book(run, venue, coin) for venue in ("kraken", "coinbase")]
            inputs.append((coin, ctx, book, spots))
    now_ms = run.receipt_ms()
    quotes, coverage = [], {}
    with localcontext(_CTX):
        for coin, ctx, book, spots in inputs:
            if not _fresh_book(run, book, now_ms, _CARRY_RADAR_BATCH_AGE_MS):
                continue
            healthy = [spot for spot in spots
                       if spot is not None and _fresh_book(run, spot, now_ms, _CARRY_RADAR_BATCH_AGE_MS)]
            if not healthy:
                run.reject("funding_basis", "missing_spot_reference", coin)
                continue
            spot = max(healthy, key=_near_depth)
            fee = _KRAKEN_TAKER_BP if spot.venue == "kraken-spot" else _CB_TAKER_BP
            quotes.append(funding.VenueFundingQuote(
                "hyperliquid", coin, 1, ctx.funding, ctx.mark, ctx.oracle, _book_mid(spot),
                ctx.open_interest * ctx.mark, _near_depth(book), _HL_MAKER_BP, _HL_TAKER_BP, _ZERO, _ZERO,
                min(ctx.received_ms, book.ts_ms, spot.ts_ms), spot_l2_depth_10bps_usd=_near_depth(spot),
                spot_taker_fee_bps=fee,
            ))
            coverage[coin] = {"spot_venue": spot.venue, "perp_day_volume_usd": str(ctx.volume)}
    snapshot = _engine(run, lambda: funding.build_funding_basis_snapshot(quotes, now_ms=now_ms))
    valid = snapshot is not None and bool(snapshot["surfaces"])
    return _verified_result("funding_basis", run, now_ms, snapshot, valid,
                            ("borrow_apr_pct", "adl_quantile", "account_fee_tier"),
                            {"spot_reference": coverage})


def _recent_funding(doc, coin, received_ms):
    rates = {}
    for row in _records(doc):
        if not isinstance(row, Mapping) or row.get("coin") != coin:
            raise FeedError("coin_mismatch")
        event = row.get("time")
        _event_age(event, received_ms)
        rate = _dec(row.get("fundingRate"))
        if received_ms - event <= 2 * _HOUR_MS:
            if rates.setdefault(event, rate) != rate:
                raise FeedError("conflicting_funding_history")
    if not rates:
        raise FeedError("stale_funding_history")
    return rates[max(rates)]


def fetch_liq_squeeze_snapshot(*, transport, clock, breaker=None, timeout_s=DEFAULT_TIMEOUT_S) -> FeedResult:
    run = _run(transport, clock, breaker, timeout_s)
    contexts = _perp_contexts(run)
    start_ms = max(0, run.receipt_ms() - 2 * _HOUR_MS)
    inputs = []
    for coin, ctx in contexts.items():
        previous = _fetch(run, "hyperliquid_funding", HL_INFO_URL, lambda doc, ms: _recent_funding(doc, coin, ms),
                          method="POST", payload={"type": "fundingHistory", "coin": coin, "startTime": start_ms},
                          ref=coin)
        book = _fetch_hl_book(run, coin)
        if book is not None:
            inputs.append((coin, ctx, previous, book))
    now_ms = run.receipt_ms()
    markets, walls = [], {}
    with localcontext(_CTX):
        for coin, ctx, previous, book in inputs:
            if not _fresh_book(run, book, now_ms, _CARRY_RADAR_BATCH_AGE_MS):
                continue
            markets.append(squeeze.PerpMarketState(
                coin, "hyperliquid", ctx.mark, ctx.open_interest * ctx.mark, ctx.volume or None, ctx.funding,
                previous, ts_ms=min(ctx.received_ms, book.ts_ms), max_leverage=ctx.max_leverage,
            ))
            # The radar schema has no L2 or oracle fields. Publish them in feed status.
            walls[coin] = {"oracle_price": str(ctx.oracle), "book_timestamp_ms": book.ts_ms}
            for name, side in (("bid_wall", book.bids), ("ask_wall", book.asks)):
                px, qty = max(side, key=lambda level: level[0] * level[1])
                walls[coin][name] = {"price": str(px), "size": str(qty), "notional_usd": str(px * qty)}
    snapshot = _engine(run, lambda: squeeze.build_liq_squeeze_snapshot(markets, now_ms))
    return _verified_result("liq_squeeze", run, now_ms, snapshot, snapshot is not None and bool(snapshot["markets"]),
                            ("long_share_pct", "gex_fusion", "oev_fusion"), {"public_books": walls})


def _public_trade_bars(doc, coin, received_ms):
    bars, prices, seen = {}, [], set()
    with localcontext(_CTX):
        for row in _records(doc):
            if not isinstance(row, Mapping) or row.get("coin") != coin:
                raise FeedError("coin_mismatch")
            event, direction, trade_id = row.get("time"), row.get("side"), row.get("tid")
            age = _event_age(event, received_ms)
            identity = (event, trade_id)
            if direction not in ("B", "A") or type(trade_id) is not int or identity in seen:
                raise FeedError("invalid_trade_print")
            seen.add(identity)
            # Only public print fields are projected. No participants or other identifiers
            # leave this parser. A full second must have elapsed before closing a bar.
            close = (event // 1000 + 1) * 1000
            if close > received_ms or age >= 60_000:
                continue
            px, qty = _dec(row.get("px"), positive=True), _dec(row.get("sz"), positive=True)
            prices.append(px)
            totals = bars.setdefault(close, [_ZERO, _ZERO])
            totals[direction == "A"] += px * qty
        if not bars:
            raise FeedError("missing_closed_public_trades")
        mean = sum(prices) / len(prices)
        variance = sum((price - mean) ** 2 for price in prices) / len(prices)
    # W35-E: the 50-digit working context gives a 50-digit irrational sqrt, but the MM engine only
    # accepts exact decimals of <= 32 digits; every live market used to fail as INVALID_BOOK.
    volatility = _VOL_CTX.sqrt(variance)
    return [mm.PublicTradeBar(coin, "hyperliquid", close, buy, sell, received_ms)
            for close, (buy, sell) in sorted(bars.items())], volatility


def fetch_mm_quoting_snapshot(*, transport, clock, breaker=None, timeout_s=DEFAULT_TIMEOUT_S) -> FeedResult:
    run = _run(transport, clock, breaker, timeout_s)
    inputs = []
    for coin, ctx in _perp_contexts(run).items():
        tape = _fetch(run, "hyperliquid_trades", HL_INFO_URL, lambda doc, ms: _public_trade_bars(doc, coin, ms),
                      method="POST", payload={"type": "recentTrades", "coin": coin}, ref=coin)
        book = _fetch_hl_book(run, coin)
        if book is not None:
            inputs.append((coin, ctx, tape, book))
    now_ms = run.receipt_ms()
    inventory = mm.InventoryState(_ZERO, _ZERO, Decimal(10_000), Decimal("0.8"))
    with localcontext(_CTX):
        frames = [{
            "book": mm.PublicBookState(
                coin, "hyperliquid", book.bids[0][0], book.asks[0][0],
                sum(px * size for px, size in book.bids), sum(px * size for px, size in book.asks),
                *ctx.grid(book), ctx.oracle, tape[1] if tape is not None else _ZERO,
                book.ts_ms, ctx.received_ms, oracle_available_ms=ctx.received_ms,
            ),
            "inventory": inventory, "trades": tape[0] if tape is not None else (),
        } for coin, ctx, tape, book in inputs]
    snapshot = _engine(run, lambda: mm.build_mm_quoting_snapshot(
        frames, now_ms=now_ms, quote_options={"maker_fee_bps": _HL_MAKER_BP},
        metadata={"inventory_mode": "flat_paper", "volatility_input": "public_print_price_stddev_60s"},
    ))
    # Missing tape leaves valid book/drift telemetry and the engine explicitly pulls quotes.
    valid = snapshot is not None and any(row["oracle_drift_bps"] is not None for row in snapshot["toxicity"])
    return _verified_result("mm_quoting", run, now_ms, snapshot, valid, ("own_fills", "own_markouts"))


@dataclass(frozen=True)
class _SpotGrid:
    tick: Decimal
    lot: Decimal
    min_notional: Decimal
    min_qty: Decimal
    maker_bp: Decimal
    taker_bp: Decimal


def _kraken_grids(doc, _received_ms):
    grids = {}
    for key, row in _kraken_result(doc).items():
        coin = KRAKEN_RESULT_KEYS.get(key)
        if coin not in _SOR_COINS or not isinstance(row, Mapping) or row.get("status") != "online":
            continue
        places = _clock_ms(row.get("lot_decimals"), "lot_decimals")
        if places > 18 or coin in grids or row.get("altname") != KRAKEN_PAIRS[coin]:
            raise FeedError("invalid_market_grid")
        with localcontext(_CTX):
            grids[coin] = _SpotGrid(
                _dec(row.get("tick_size"), positive=True),
                _dec(row.get("lot_multiplier"), positive=True) * Decimal(10) ** -places,
                _dec(row.get("costmin"), positive=True), _dec(row.get("ordermin"), positive=True),
                _dec(row["fees_maker"][0][1]) * _HUNDRED, _dec(row["fees"][0][1], nonnegative=True) * _HUNDRED,
            )
    if not grids:
        raise FeedError("no_spot_grids")
    return grids


def _coinbase_grid(doc, coin):
    if (not isinstance(doc, Mapping) or doc.get("id") != COINBASE_PRODUCTS[coin] or doc.get("status") != "online"
            or any(doc.get(key) for key in ("auction_mode", "cancel_only", "post_only", "limit_only",
                                           "trading_disabled"))):
        raise FeedError("market_not_open")
    return _SpotGrid(_dec(doc.get("quote_increment"), positive=True), _dec(doc.get("base_increment"), positive=True),
                     _dec(doc.get("min_market_funds"), positive=True), _ZERO, _CB_MAKER_BP, _CB_TAKER_BP)


def fetch_sor_plan_snapshot(*, transport, clock, breaker=None, timeout_s=DEFAULT_TIMEOUT_S) -> FeedResult:
    """Compare paper clips in base units, identifying each perp and spot leg by instrument type."""
    run = _run(transport, clock, breaker, timeout_s)
    contexts = _perp_contexts(run)
    pairs = ",".join(KRAKEN_PAIRS[coin] for coin in _SOR_COINS)
    kraken = _fetch(run, "kraken_l2", f"{_KRAKEN_ROOT}/AssetPairs?pair={pairs}", _kraken_grids) or {}
    coinbase = {}
    for coin in _SOR_COINS:
        grid = _fetch(run, "coinbase_l2", f"{_COINBASE_ROOT}/{COINBASE_PRODUCTS[coin]}",
                      lambda doc, _ms: _coinbase_grid(doc, coin), ref=coin)
        if grid is not None:
            coinbase[coin] = grid

    books = []
    with localcontext(_CTX):
        for coin in _SOR_COINS:
            if coin in contexts:
                perp = _fetch_hl_book(run, coin)
                if perp is not None:
                    tick, lot = contexts[coin].grid(perp)
                    books.append(sor.VenueQuoteBook(
                        "hyperliquid-perp", coin, perp.bids, perp.asks, perp.ts_ms, _HL_TAKER_BP, _HL_MAKER_BP,
                        lot, tick, Decimal(10), adv_usd=contexts[coin].volume,
                    ))
            for venue, grids in (("kraken", kraken), ("coinbase", coinbase)):
                if coin not in grids:
                    continue
                book = _fetch_spot_book(run, venue, coin)
                if book is not None:
                    grid = grids[coin]
                    minimum = max(grid.min_notional, grid.min_qty * book.asks[0][0])
                    books.append(sor.VenueQuoteBook(
                        book.venue, coin, book.bids, book.asks, book.ts_ms, grid.taker_bp, grid.maker_bp,
                        grid.lot, grid.tick, minimum,
                    ))
        now_ms = run.receipt_ms()
        books = [book for book in books if _fresh_book(run, book, now_ms)]
        orders = []
        for coin in _SOR_COINS:
            mids = sorted(_book_mid(book) for book in books if book.symbol == coin)
            if mids:
                mid = (mids[len(mids) // 2] + mids[(len(mids) - 1) // 2]) / 2
                qty = (Decimal(1000) / mid).quantize(Decimal("0.00000001"))
                orders.append(sor.ParentOrder(
                    f"paper-{coin}", coin, "buy", qty, max_slippage_bp=Decimal(100),
                    max_venue_share_pct=Decimal(100 if len(mids) == 1 else 70),
                ))
    snapshot = _engine(run, lambda: sor.build_sor_plan(orders, books, now_ms))
    venues = sorted({book.venue for book in books})
    valid = snapshot is not None and bool(venues and snapshot["plans"])
    return _verified_result("sor", run, now_ms, snapshot, valid, ("spot_adv_usd", "account_fee_tier"),
                            {"healthy_venues": venues, "scenario": "paper_spot_perp_liquidity_comparison"})


def _probe_quote_age(doc, venue, received_ms):
    if venue == "hyperliquid":
        event = _hl_book(doc, "BTC", received_ms, None).ts_ms
    elif venue in ("kraken", "coinbase"):
        book = _cex_book(doc, venue, "BTC", received_ms, None)
        event = book.ts_ms
        if venue == "kraken":
            depth = _kraken_depth(doc, "BTC")
            times = [depth[side][0][2] for side in ("bids", "asks")]
            if any(type(value) is not int for value in times):
                raise FeedError("invalid_quote_time")
            for value in times:
                _event_age(value * 1000, received_ms)
            event = min(times) * 1000
    else:
        row = doc["coins"]["coingecko:bitcoin"]
        _dec(row.get("price"), positive=True)
        seconds = row.get("timestamp")
        if type(seconds) is not int:
            raise FeedError("invalid_quote_time")
        event = seconds * 1000
    return _event_age(event, received_ms)


def fetch_venue_sla_snapshot(*, transport, clock, breaker=None, timeout_s=DEFAULT_TIMEOUT_S) -> FeedResult:
    run = _run(transport, clock, breaker, timeout_s)
    samples, probes, unobserved = [], {}, []
    for venue, source, url, payload in (
        ("hyperliquid", "hyperliquid_l2", HL_INFO_URL, {"type": "l2Book", "coin": "BTC"}),
        ("kraken", "kraken_l2", _depth_url("kraken", "BTC"), None),
        ("coinbase", "coinbase_l2", _depth_url("coinbase", "BTC"), None),
        ("defillama", "defillama_quote", _LLAMA_BTC, None),
    ):
        measured = []
        age = _fetch(run, source, url, lambda doc, ms: _probe_quote_age(doc, venue, ms),
                     method="POST" if payload else "GET", payload=payload, ref="BTC",
                     observe=lambda start, end, reason: measured.append((start, end, reason)))
        if not measured:
            unobserved.append(venue)
            probes[venue] = {"attempted": 0, "rest_rtt_ms": None, "quote_age_ms": None,
                             "success_rate_pct": None, "error_rate_pct": None, "reason": run.errors[-1]["reason"]}
            continue
        start, end, reason = measured[0]
        rtt = end - start if end >= start else None
        if rtt is None:
            run.reject(source, "receipt_clock_reversed", "BTC")
            reason, age = "receipt_clock_reversed", None
        if reason is not None:
            unobserved.append(venue)
        else:
            # REST-only observations cannot establish websocket or order-path health.
            samples.append(sla.VenueProbeSample(
                venue, end, rtt, 0, 0, age, 0, 0, 0, 0, 0, False,
            ))
        probes[venue] = {"attempted": 1, "rest_rtt_ms": rtt, "quote_age_ms": age,
                         "success_rate_pct": 100 if reason is None else 0,
                         "error_rate_pct": 0 if reason is None else 100, "reason": reason}
    now_ms = run.receipt_ms()
    # Expected venues with failed or skipped probes are represented without
    # latency or freshness samples. Their measured outcomes stay in feed status.
    prior = {venue: sla.PriorVenueState(sla.CIRCUIT_OPEN, now_ms) for venue in unobserved}
    snapshot = _engine(run, lambda: sla.build_venue_sla_snapshot(samples, now_ms=now_ms, prior_venue_states=prior))
    valid = snapshot is not None and any(probe["success_rate_pct"] == 100 for probe in probes.values())
    return _verified_result("venue_sla", run, now_ms, snapshot, valid,
                            ("websocket", "order_ack", "clock_skew", "sequence_gaps", "rate_limit_usage"),
                            {"rest_probes": probes})


ADAPTERS = {
    "vol": fetch_deribit_vol_surface,
    "onchain": fetch_defillama_onchain_flow,
    "tca": fetch_hl_l2_tca,
    "oev": fetch_multi_oracle_oev,
    "funding_basis": fetch_funding_basis_snapshot,
    "liq_squeeze": fetch_liq_squeeze_snapshot,
    "mm_quoting": fetch_mm_quoting_snapshot,
    "sor": fetch_sor_plan_snapshot,
    "venue_sla": fetch_venue_sla_snapshot,
}


# --- serialization, durable writes and the one-shot run -------------------------------------------------------


def _plain_json(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def snapshot_text(feed: str, snapshot: Mapping) -> str:
    """Each engine's own canonical wire format (the bytes its offline CLI would write)."""
    if feed == "vol":
        return vol.snapshot_json(dict(snapshot))
    if feed == "onchain":
        return onchain.canonical_json(snapshot)
    return _plain_json(snapshot)


def _snapshot_verified(feed, snapshot):
    if (not isinstance(snapshot, Mapping) or snapshot.get("schema") != ENGINE_SCHEMAS[feed]
            or snapshot.get("paper_shadow_only") is not PAPER_SHADOW_ONLY
            or snapshot.get("live_order_capable") is not LIVE_ORDER_CAPABLE):
        return False
    verify = ENGINE_VERIFIERS.get(feed)
    try:
        if verify is not None:
            return verify(snapshot)
        body = dict(snapshot)
        expected = body.pop("snapshot_sha256", None)
        return expected == sha256(snapshot_text(feed, body).encode("utf-8")).hexdigest()
    except (ValueError, TypeError, ArithmeticError, RecursionError):
        return False


def _verified_result(feed, run, now_ms, snapshot, valid, unmeasured=(), extra=None):
    if snapshot is not None and not _snapshot_verified(feed, snapshot):
        run.reject("engine", "snapshot_verification_failed")
        snapshot = None
    return _result(feed, run, now_ms, snapshot, valid, unmeasured, extra)


def secret_like(text: str) -> bool:
    """True when text carries a 0x 64-hex key, a PEM private key or a Bearer token."""
    return any(pattern.search(text) for pattern in _SECRET_TEXT)


def write_json_atomic(path: Path, text: str) -> None:
    """Temp file in the target folder + fsync + `os.replace`: readers see the old file or the new one."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False) as file:
            temporary = Path(file.name)
            file.write(text.encode("utf-8"))
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def error_envelope(result: FeedResult) -> dict:
    """Fail-closed placeholder for `--write-on-error` when no engine snapshot could be built.

    It carries its own schema, so every loader that expects the engine schema treats it as an error.
    """
    body = {"schema": ERROR_SCHEMA, "feed": result.feed, "engine_schema": result.engine_schema,
            "generated_ms": result.now_ms, "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE, "valid": False, "errors": [dict(r) for r in result.errors]}
    return {**body, "snapshot_sha256": sha256(_plain_json(body).encode("utf-8")).hexdigest()}


def load_breaker(path: Path, *, max_failures: int = 3, cooldown_ms: int = 120_000) -> tuple[FeedCircuitBreaker, list]:
    try:
        data = decode_json(Path(path).read_bytes())
    except FileNotFoundError:
        data = None
    except (OSError, FeedError):
        return FeedCircuitBreaker(max_failures=max_failures, cooldown_ms=cooldown_ms), ["breaker_state_reset"]
    return FeedCircuitBreaker.from_dict(data, max_failures=max_failures, cooldown_ms=cooldown_ms)


def _crashed(feed: str, now_ms: int, exc: Exception) -> FeedResult:
    name = type(exc).__name__
    return FeedResult(feed=feed, engine_schema=ENGINE_SCHEMAS[feed], now_ms=now_ms, valid=False, snapshot=None,
                      errors=({"source": feed, "reason": "adapter_crash", "ref": name if _label(name) else "error"},),
                      sources={})


def run_live_feeds(*, state_dir: Path, feeds: Sequence[str] = FEEDS, transport: Callable, clock: Callable[[], int],
                   timeout_s: float = DEFAULT_TIMEOUT_S, dry_run: bool = False, write_on_error: bool = False,
                   max_failures: int = 3, cooldown_ms: int = 120_000) -> dict:
    """Refresh each requested feed in isolation and publish only what is safe to publish.

    Write rules per feed: a valid snapshot is written atomically to `state_dir/<engine file>`. An
    invalid one never replaces the previous file (action `kept_previous` / `not_written`) unless
    `write_on_error`, which writes the engine's own fail-closed snapshot, or an `ERROR_SCHEMA`
    envelope when no snapshot could be built. Output that looks like a secret is never written.
    The breaker state and a status file are saved too; `dry_run` writes nothing at all.
    """
    state_dir = Path(state_dir)
    feeds = tuple(dict.fromkeys(feeds))
    if not feeds or any(feed not in ADAPTERS for feed in feeds):
        raise ValueError(f"feeds must be a non-empty subset of {FEEDS}")
    breaker, notes = load_breaker(state_dir / BREAKER_FILE, max_failures=max_failures, cooldown_ms=cooldown_ms)
    report = {}
    for feed in feeds:
        try:
            result = ADAPTERS[feed](transport=transport, clock=clock, breaker=breaker, timeout_s=timeout_s)
        except Exception as exc:  # one adapter's crash never stops the others
            result = _crashed(feed, _clock_ms(clock(), "clock()"), exc)
        path = state_dir / STATE_FILES[feed]
        body, refused = None, False
        if result.valid or (write_on_error and result.snapshot is not None):
            try:
                body = snapshot_text(feed, result.snapshot)
            except (ValueError, TypeError, ArithmeticError, RecursionError):
                verified = False
            else:
                refused = secret_like(body)
                verified = not refused and _snapshot_verified(feed, result.snapshot)
            if not verified:
                reason = "refused_secret_like_output" if refused else "snapshot_verification_failed"
                result = replace(result, valid=False, snapshot=None,
                                 errors=(*result.errors, {"source": "engine", "reason": reason}))
                body = None
        row = result.status()
        row["path"] = path.as_posix()
        if refused:
            action = "refused_secret_like_output"
        elif result.valid:
            action = "written"
        elif body is not None:
            action = "written_fail_closed"
        elif write_on_error:
            body, action = _plain_json(error_envelope(result)), "written_error_envelope"
        else:
            action = "kept_previous" if path.exists() else "not_written"
        if body is not None and dry_run:
            action = "dry_run"
        elif body is not None:
            try:
                write_json_atomic(path, body + "\n")
            except OSError as exc:
                action = "write_failed"
                row["errors"].append({"source": "state", "reason": "write_failed", "ref": type(exc).__name__})
        row["action"] = action
        report[feed] = row
    now_ms = _clock_ms(clock(), "clock()")
    status = {
        "schema": SCHEMA, "paper_shadow_only": PAPER_SHADOW_ONLY, "live_order_capable": LIVE_ORDER_CAPABLE,
        "generated_ms": now_ms, "dry_run": bool(dry_run), "write_on_error": bool(write_on_error),
        "succeeded": [feed for feed in feeds if report[feed]["valid"]],
        "failed": [feed for feed in feeds if not report[feed]["valid"]],
        "feeds": report, "breaker": breaker.snapshot(now_ms), "notes": notes,
    }
    if not dry_run:
        for name, payload in ((BREAKER_FILE, breaker.to_dict()), (STATUS_FILE, status)):
            try:
                write_json_atomic(state_dir / name, _plain_json(payload) + "\n")
            except OSError as exc:
                status["notes"].append(f"{name}_write_failed:{type(exc).__name__}")
    return status


def summary_line(status: Mapping) -> dict:
    """Concise console view of a run: per feed validity, write action, hash prefix and first errors."""
    feeds = {}
    for feed, row in status["feeds"].items():
        sha = row.get("snapshot_sha256")
        feeds[feed] = {"valid": row["valid"], "action": row["action"], "path": row["path"],
                       "sha12": sha[:12] if isinstance(sha, str) else None, "error_count": row["error_count"],
                       "errors": row["errors"][:5], "sources": row["sources"]}
        if "rest_probes" in row:
            feeds[feed]["rest_probes"] = row["rest_probes"]
        if "quorum_coverage" in row:  # core assets only on the console; HIP-3 markets stay in the status file
            feeds[feed]["quorum_coverage"] = {asset: cov["independent_providers"]
                                              for asset, cov in row["quorum_coverage"].items() if ":" not in asset}
    breaker = {source: row["state"] for source, row in status["breaker"].items() if row["state"] != CLOSED}
    return {"schema": status["schema"], "generated_ms": status["generated_ms"], "dry_run": status["dry_run"],
            "succeeded": status["succeeded"], "failed": status["failed"], "feeds": feeds, "breaker_not_closed": breaker,
            "paper_shadow_only": PAPER_SHADOW_ONLY, "live_order_capable": LIVE_ORDER_CAPABLE}
