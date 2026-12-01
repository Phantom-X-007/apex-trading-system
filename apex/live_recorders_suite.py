"""Wave 25-B — Unified Server-Side Public Data Recorders Suite (Track A/C/D/E, Pure Lane A).

Read-only, zero-credential public market/alt-data recorders designed to run unattended on
the Tokyo & EU VPS via cron or systemd timer (`scripts/run_master_recorders.py`):

  1. **R1 Hourly USD Rate Map Recorder (`record_usd_rate_map`):**
     Normalizes public responses from Deribit linear European USDC BTC/ETH option tickers
     (`public/get_book_summary_by_currency` -> exact 4-leg European box implied USD rate),
     DeFiLlama yields (Aave V3 / Morpho / Kamino USDC supply & borrow pools + Ethena sUSDe),
     Hyperliquid public hourly funding (`metaAndAssetCtxs`), Binance USD-M public funding &
     quarterly basis (`fapi/v1/premiumIndex`, `fapi/v1/fundingInfo`), and optional public
     TradFi benchmarks (SOFR / 3M T-bill) into an exact verified `apex.usd_rate_map.v1`
     snapshot (`state/paper/usd_rate_map.json` + append-only `data/recorders/usd_rate_map.jsonl`).

  2. **I2 Weather Markets & Ensemble Forecast Recorder (`record_weather_markets`):**
     Normalizes public Polymarket & Kalshi daily temperature bucket quotes + public NOAA /
     Open-Meteo GFS & ECMWF ensemble member runs — strictly enforcing the point-in-time
     contract (`forecast_run_utc < decision_ts_ms < settlement_ts_ms` and
     `forecast_available_ts_ms <= decision_ts_ms`) — into an exact verified
     `apex.weather_markets.i2.v1` snapshot (`state/paper/weather_markets.json` +
     append-only `data/recorders/weather_markets.jsonl`).

  3. **G2 On-Chain Thermal & H9–H13 Flow Calendar Recorder (`record_ground_truth_and_flows`):**
     Normalizes public DeFiLlama protocol fees/revenue (G2 "cold roof of DeFi"),
     Tether/Circle stablecoin treasury supply deltas (G2 mints with exact Decimal decay),
     and public exchange/unlock/rebalance/expiry/Korea-premium calendar events (H9–H13)
     into a verified `apex.ground_truth_flows.v1` snapshot wrapping the verified
     `apex.ground_truth.thermal_and_onchain.v1` payload (`state/paper/ground_truth_flows.json`
     + append-only `data/recorders/ground_truth_flows.jsonl`).

Zero-Trust Recorder Invariants:
  - `PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`, `READ_ONLY_PUBLIC_DATA = True`.
  - Zero `apex.live.*`, `ccxt`, `web3`, or `eth_account` imports; zero API keys, secrets,
    cookies, auth headers, or environment-variable credential reads.
  - Injectable `transport(url, params, timeout_s)` for 100% deterministic offline testing.
  - Strict `redact_url()` + public-HTTPS-only host allowlist rejecting non-HTTPS schemes,
    private/loopback/link-local/metadata IPs (SSRF), raw IP literals, custom ports,
    redirects, path traversal, and credential-bearing URLs/parameters fail-closed.
  - Strict clock separation (`source_clock_ms` vs `receipt_ts_ms` vs `recorded_at_ms`):
    upstream/exchange clocks are NEVER mixed with or fabricated from PC receipt clocks.
  - Atomic JSON snapshots (temp file + fsync + `os.replace`) + append-only JSONL with
    canonical SHA-256 record manifests (`data_contract_sha256`).
  - Fail-closed on corrupt, NaN/Inf, future-timestamped, or partial responses: records an
    explicit `DEGRADED` status without ever clobbering the last-known-valid snapshot file.
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import math
import os
import re
import socket
import tempfile
import time
import urllib.error
import urllib.request
import zlib
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import datetime, timedelta, timezone
from decimal import (
    ROUND_HALF_EVEN,
    Context,
    Decimal,
    DivisionByZero,
    InvalidOperation,
    Overflow,
    localcontext,
)
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

from apex import weather_markets
from apex.ground_truth import thermal_and_onchain
from apex.rates import usd_rate_map

# --------------------------------------------------------------------------- lane & safety constants
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
READ_ONLY_PUBLIC_DATA: bool = True
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"

SCHEMA: str = "apex.live_recorders_suite.v1"
RECORD_MANIFEST_SCHEMA: str = "apex.recorder_jsonl_record.v1"
GROUND_TRUTH_FLOWS_SCHEMA: str = "apex.ground_truth_flows.v1"

USER_AGENT: str = "apex-public-recorders/1"
DEFAULT_TIMEOUT_S: float = 8.0
MAX_TIMEOUT_S: float = 120.0
MAX_RESPONSE_BYTES: int = 32 * 1024 * 1024
MAX_URL_LENGTH: int = 2048
MAX_JSON_DEPTH: int = 48
MAX_RECORDS: int = 100_000
MAX_ERRORS: int = 200
_MAX_EPOCH_MS: int = 253_402_300_799_999  # 9999-12-31T23:59:59.999Z
_MS_PER_DAY: int = 86_400_000
_MS_PER_HOUR: int = 3_600_000
_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=timezone.utc)

_CTX = Context(
    prec=50,
    rounding=ROUND_HALF_EVEN,
    Emax=999_999,
    Emin=-999_999,
    traps=[InvalidOperation, DivisionByZero, Overflow],
)
_ZERO = Decimal("0")
_ONE = Decimal("1")
_HUNDRED = Decimal("100")
_MAX_ABS = Decimal("1e18")
_Q4 = Decimal("0.0001")
_Q6 = Decimal("0.000001")

# Recorder registry & default file layout
RECORDER_IDS: tuple[str, ...] = ("r1", "i2", "g2")
RECORDER_CANONICAL_NAMES: Mapping[str, str] = {
    "r1": "r1_usd_rate_map",
    "i2": "i2_weather_markets",
    "g2": "g2_ground_truth_flows",
}
RECORDER_ALIASES: Mapping[str, str] = {
    "r1": "r1",
    "r1_usd_rate_map": "r1",
    "usd_rate_map": "r1",
    "rates": "r1",
    "i2": "i2",
    "i2_weather_markets": "i2",
    "weather_markets": "i2",
    "weather": "i2",
    "g2": "g2",
    "g2_ground_truth_flows": "g2",
    "ground_truth_flows": "g2",
    "ground_truth": "g2",
    "flows": "g2",
}
RECORDER_SNAPSHOT_FILES: Mapping[str, str] = {
    "r1": "usd_rate_map.json",
    "i2": "weather_markets.json",
    "g2": "ground_truth_flows.json",
}
RECORDER_JSONL_FILES: Mapping[str, str] = {
    "r1": "usd_rate_map.jsonl",
    "i2": "weather_markets.jsonl",
    "g2": "ground_truth_flows.jsonl",
}
SUITE_STATUS_FILE: str = "recorders_suite_status.json"

# Public read-only HTTPS endpoint URLs (zero credentials)
DERIBIT_BOOK_SUMMARY_URL: str = "https://www.deribit.com/api/v2/public/get_book_summary_by_currency"
DEFILLAMA_YIELDS_URL: str = "https://yields.llama.fi/pools"
HL_INFO_URL: str = "https://api.hyperliquid.xyz/info"
BINANCE_PREMIUM_INDEX_URL: str = "https://fapi.binance.com/fapi/v1/premiumIndex"
BINANCE_FUNDING_INFO_URL: str = "https://fapi.binance.com/fapi/v1/fundingInfo"
BYBIT_LINEAR_TICKERS_URL: str = "https://api.bybit.com/v5/market/tickers"
NYFED_SOFR_URL: str = "https://markets.newyorkfed.org/api/rates/secured/sofr/last/1.json"
TREASURY_RATES_URL: str = (
    "https://api.fiscaldata.treasury.gov/services/api/fiscal_service/v2/accounting/od/avg_interest_rates"
)
TREASURY_RATES_PARAMS: Mapping[str, str] = {"sort": "-record_date", "page[size]": "20"}
MIN_BOX_DTE_DAYS: Decimal = Decimal("14")
MAX_TBILL_SOURCE_AGE_DAYS: int = 90
_MAX_TBILL_SOURCE_AGE_MS: int = MAX_TBILL_SOURCE_AGE_DAYS * _MS_PER_DAY

POLYMARKET_GAMMA_MARKETS_URL: str = "https://gamma-api.polymarket.com/markets"
POLYMARKET_GAMMA_EVENTS_URL: str = "https://gamma-api.polymarket.com/events"
KALSHI_MARKETS_URL: str = "https://api.elections.kalshi.com/trade-api/v2/markets"
OPEN_METEO_ENSEMBLE_URL: str = "https://ensemble-api.open-meteo.com/v1/ensemble"
NOAA_GRIDPOINTS_URL: str = "https://api.weather.gov/gridpoints"

DEFILLAMA_FEES_OVERVIEW_URL: str = "https://api.llama.fi/overview/fees"
DEFILLAMA_PROTOCOLS_URL: str = "https://api.llama.fi/protocols"
DEFILLAMA_STABLECOINS_URL: str = "https://stablecoins.llama.fi/stablecoins"
DEFILLAMA_EMISSIONS_URL: str = "https://api.llama.fi/emissions"
UPBIT_TICKER_URL: str = "https://api.upbit.com/v1/ticker"
BINANCE_SPOT_TICKER_URL: str = "https://api.binance.com/api/v3/ticker/price"

PUBLIC_HOST_ALLOWLIST: frozenset[str] = frozenset({
    # R1 Rate Map
    "www.deribit.com",
    "yields.llama.fi",
    "api.hyperliquid.xyz",
    "fapi.binance.com",
    "dapi.binance.com",
    "api.bybit.com",
    "www.okx.com",
    "markets.newyorkfed.org",
    "api.fiscaldata.treasury.gov",
    # I2 Weather Markets & Ensemble Forecasts
    "gamma-api.polymarket.com",
    "clob.polymarket.com",
    "api.elections.kalshi.com",
    "ensemble-api.open-meteo.com",
    "api.weather.gov",
    # G2 On-Chain Thermal & H9-H13 Flow Calendar
    "api.llama.fi",
    "stablecoins.llama.fi",
    "coins.llama.fi",
    "api.upbit.com",
    "api.binance.com",
})

PUBLIC_POST_URLS: frozenset[str] = frozenset({HL_INFO_URL})
HL_ALLOWED_INFO_TYPES: frozenset[str] = frozenset({"metaAndAssetCtxs", "predictedFundings"})

DEFAULT_HL_PERP_COINS: tuple[str, ...] = ("BTC", "ETH", "SOL", "HYPE")
DEFAULT_BINANCE_PERP_SYMBOLS: tuple[str, ...] = ("BTCUSDT", "ETHUSDT", "SOLUSDT")
DEFAULT_DEFI_LENDING_PROJECTS: Mapping[str, str] = {
    "aave-v3": "aave_v3",
    "morpho-blue": "morpho",
    "morpho": "morpho",
    "kamino-lend": "kamino",
    "kamino": "kamino",
}
DEFAULT_SUSDE_PROJECTS: frozenset[str] = frozenset({"ethena-usde", "ethena"})

DEFAULT_WEATHER_STATIONS: tuple[dict[str, Any], ...] = (
    {
        "station_id": "KNYC",
        "city": "New York",
        "polymarket_slug_city": "nyc",
        "latitude": "40.7829",
        "longitude": "-73.9654",
        "kalshi_series": "KXHIGHNY",
        "metric": "TMAX_F",
    },
    {
        "station_id": "KORD",
        "city": "Chicago",
        "polymarket_slug_city": "chicago",
        "latitude": "41.9742",
        "longitude": "-87.9073",
        "kalshi_series": "KXHIGHCHI",
        "metric": "TMAX_F",
    },
)

DEFAULT_USDKRW_FALLBACK = Decimal("1380")
SAMPLE_RECEIPT_TS_MS: int = weather_markets.SAMPLE_DECISION_TS_MS  # 2026-11-29T10:00:00Z

# --------------------------------------------------------------------------- regex patterns
_DERIBIT_LINEAR_OPT_RE = re.compile(
    r"^(?P<base>BTC|ETH)_USDC-(?P<day>[0-9]{1,2})(?P<mon>[A-Z]{3})(?P<yy>[0-9]{2})"
    r"-(?P<strike>[0-9]{1,12}(?:d[0-9]{1,12})?)-(?P<cp>[CP])$"
)
_DERIBIT_LINEAR_ANY_USDC_RE = re.compile(
    r"^(?P<base>[A-Z0-9]{2,10})_USDC-(?P<day>[0-9]{1,2})(?P<mon>[A-Z]{3})(?P<yy>[0-9]{2})"
    r"-(?P<strike>[0-9]{1,12}(?:d[0-9]{1,12})?)-(?P<cp>[CP])$"
)
_DERIBIT_ANY_OPT_RE = re.compile(
    r"^(?P<cur>[A-Z0-9_]{2,14})-(?P<day>[0-9]{1,2})(?P<mon>[A-Z]{3})(?P<yy>[0-9]{2})"
    r"-(?P<strike>[0-9]{1,12}(?:d[0-9]{1,12})?)-(?P<cp>[CP])$"
)
_MONTHS: Mapping[str, int] = {
    m: i
    for i, m in enumerate(
        ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"),
        start=1,
    )
}
_FULL_MONTHS: Mapping[str, int] = {
    m: i
    for i, m in enumerate(
        (
            "january",
            "february",
            "march",
            "april",
            "may",
            "june",
            "july",
            "august",
            "september",
            "october",
            "november",
            "december",
        ),
        start=1,
    )
}
_FULL_MONTH_NAMES: tuple[str, ...] = (
    "january",
    "february",
    "march",
    "april",
    "may",
    "june",
    "july",
    "august",
    "september",
    "october",
    "november",
    "december",
)
_KALSHI_WEATHER_EVENT_RE = re.compile(
    r"^(?P<series>KX(?:HIGH|LOW)[A-Z0-9]+)-(?P<yy>[0-9]{2})(?P<mon>[A-Z]{3})(?P<day>[0-9]{2})$"
)
_KALSHI_SERIES_STATION_MAP: Mapping[str, tuple[str, str]] = {
    "KXHIGHNY": ("KNYC", "TMAX_F"),
    "KXHIGHCHI": ("KORD", "TMAX_F"),
    "KXHIGHMIA": ("KMIA", "TMAX_F"),
    "KXHIGHAUS": ("KAUS", "TMAX_F"),
    "KXHIGHDEN": ("KDEN", "TMAX_F"),
    "KXHIGHLAX": ("KLAX", "TMAX_F"),
    "KXHIGHPHIL": ("KPHL", "TMAX_F"),
}
_PM_TEMP_EVENT_SLUG_RE = re.compile(
    r"^highest-temperature-in-(?P<city>[a-z0-9-]+)-on-(?P<mon>[a-z]+)-(?P<day>[0-9]{1,2})(?:-(?P<yr>[0-9]{4}))?$"
)
_PM_TEMP_EVENT_TITLE_RE = re.compile(
    r"^highest\s+temperature\s+in\s+(?P<city>.+?)\s+on\s+(?P<mon>[A-Za-z]+)\s+(?P<day>[0-9]{1,2})\??$",
    re.IGNORECASE,
)
_PM_CITY_STATION_MAP: Mapping[str, tuple[str, str]] = {
    "nyc": ("KNYC", "TMAX_F"),
    "new-york": ("KNYC", "TMAX_F"),
    "new york": ("KNYC", "TMAX_F"),
    "new-york-city": ("KNYC", "TMAX_F"),
    "chicago": ("KORD", "TMAX_F"),
    "miami": ("KMIA", "TMAX_F"),
    "austin": ("KAUS", "TMAX_F"),
    "denver": ("KDEN", "TMAX_F"),
    "los-angeles": ("KLAX", "TMAX_F"),
}
_ISO_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|\+00:00)$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SAFE_CODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,63}$")
_SAFE_IDENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,63}$")

_SENSITIVE_KEY_RE = re.compile(
    r"(?:^|[_-])(?:api[_-]?key|apikey|token|access[_-]?token|auth|authorization|"
    r"secret|client[_-]?secret|password|passwd|pwd|private[_-]?key|signing[_-]?key|"
    r"wallet[_-]?key|passphrase|mnemonic|seed|signature|sig|bearer|cookie|session|"
    r"x[_-]?api[_-]?key|key)$",
    re.IGNORECASE,
)
_SECRET_VALUE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b0[xX][0-9a-fA-F]{64}\b"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{12,}", re.IGNORECASE),
    re.compile(r"-----BEGIN\s+[A-Z0-9 ]*PRIVATE\s+KEY-----"),
    re.compile(r"\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
)
_WALLET_ADDRESS_RE = re.compile(r"\b0[xX][0-9a-fA-F]{40}\b")
_PRIVATE_HOST_SUFFIXES: tuple[str, ...] = (
    ".local",
    ".localhost",
    ".internal",
    ".home.arpa",
    ".arpa",
    ".lan",
    ".localdomain",
)
_OPEN_METEO_MEMBER_KEY_RE = re.compile(
    r"^temperature_2m_(?:max|min)(?:_(?P<model>[a-z0-9_]+))?_member(?P<idx>\d{1,3})$"
)
_OPEN_METEO_LIVE_MEMBER_KEY_RE = re.compile(
    r"^temperature_2m_(?:max|min)_member(?P<idx>\d{1,3})(?:_(?P<model>[a-z0-9_]+))?$"
)
_OPEN_METEO_CONTROL_KEY_RE = re.compile(
    r"^temperature_2m_(?:max|min)_(?P<model>[a-z0-9_]+)$"
)
_LIVE_GAMMA_MAX_METADATA_AGE_MS: int = 3_600_000  # 1h Gamma indexer freshness cap
_LIVE_KALSHI_MAX_METADATA_AGE_MS: int = 48 * _MS_PER_HOUR  # Kalshi updated_time is metadata mtime

TransportFn = Callable[[str, Mapping[str, Any] | None, float], Any]
ClockFn = Callable[[], int]


# --------------------------------------------------------------------------- exceptions
class RecorderError(Exception):
    """Fail-closed recorder error carrying a machine-readable reason code."""

    def __init__(self, code: str, message: str) -> None:
        safe_code = code if isinstance(code, str) and _SAFE_CODE_RE.fullmatch(code) else "RECORDER_ERROR"
        self.code = safe_code
        self.message = str(message)[:240]
        super().__init__(f"[{self.code}] {self.message}")


class RecorderSecurityError(RecorderError):
    """Fail-closed security error (SSRF, non-HTTPS, private IP, credentials, unallowlisted host)."""


class RecorderDataError(RecorderError):
    """Fail-closed data-integrity error (corrupt JSON, NaN/Inf, clock violation, partial payload)."""


# --------------------------------------------------------------------------- clock & numeric helpers
def wall_clock_ms() -> int:
    """UTC epoch milliseconds from system wall clock (for live operator runs only)."""
    return time.time_ns() // 1_000_000


def _validate_clock_ms(value: Any, name: str = "ts_ms") -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0 or value > _MAX_EPOCH_MS:
        raise RecorderDataError("INVALID_CLOCK_MS", f"{name} must be a positive UTC epoch ms integer")
    return value


def _validate_timeout(timeout_s: Any) -> float:
    if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)):
        raise RecorderError("INVALID_TIMEOUT", "timeout_s must be a finite number in (0, 120]")
    val = float(timeout_s)
    if not math.isfinite(val) or val <= 0.0 or val > MAX_TIMEOUT_S:
        raise RecorderError("INVALID_TIMEOUT", "timeout_s must be in (0, 120]")
    return val


def _dec(
    value: Any,
    *,
    field: str,
    allow_zero: bool = True,
    allow_negative: bool = False,
    max_abs: Decimal = _MAX_ABS,
) -> Decimal:
    """Strict exact Decimal parser (rejects bool, float, NaN, Inf, sNaN, and extreme magnitudes)."""
    if isinstance(value, bool):
        raise RecorderDataError("BOOL_NOT_NUMBER", f"{field} cannot be bool")
    if isinstance(value, float):
        raise RecorderDataError("FLOAT_FORBIDDEN", f"{field} must be Decimal/int/str, not raw float")
    if isinstance(value, Decimal):
        num = value
    elif isinstance(value, int):
        num = Decimal(value)
    elif isinstance(value, str):
        stripped = value.strip()
        if not stripped or len(stripped) > 64:
            raise RecorderDataError("MALFORMED_NUMBER", f"{field} is empty or oversized")
        try:
            num = Decimal(stripped)
        except (InvalidOperation, ValueError):
            raise RecorderDataError("MALFORMED_NUMBER", f"{field} is not a valid Decimal") from None
    else:
        raise RecorderDataError("MISSING_OR_BAD_NUMBER", f"{field} has unsupported type {type(value).__name__}")
    if not num.is_finite():
        raise RecorderDataError("NON_FINITE_NUMBER", f"{field} must be finite (no NaN/Inf)")
    if abs(num) > max_abs:
        raise RecorderDataError("NUMBER_OUT_OF_RANGE", f"{field} exceeds safety magnitude cap")
    if not allow_negative and num < _ZERO:
        raise RecorderDataError("NEGATIVE_NUMBER", f"{field} must be non-negative")
    if not allow_zero and num == _ZERO:
        raise RecorderDataError("NON_POSITIVE_NUMBER", f"{field} must be non-zero")
    return _ZERO if num == _ZERO else num


def _dec_str(value: Decimal) -> str:
    with localcontext(_CTX):
        if value == _ZERO:
            return "0"
        norm = value.normalize()
        rendered = format(norm, "f")
        if "." in rendered:
            rendered = rendered.rstrip("0").rstrip(".")
        return "0" if rendered in ("", "-0") else rendered


def _canonicalize(obj: Any) -> Any:
    if isinstance(obj, Decimal):
        if not obj.is_finite():
            raise RecorderDataError("NON_FINITE_NUMBER", "non-finite Decimal during canonicalization")
        return _dec_str(obj)
    if obj is None or isinstance(obj, (bool, int, str)):
        return obj
    if isinstance(obj, float):
        raise RecorderDataError("FLOAT_FORBIDDEN", "raw float encountered during canonicalization")
    if isinstance(obj, Mapping):
        return {str(k): _canonicalize(obj[k]) for k in sorted(obj.keys(), key=str)}
    if isinstance(obj, (list, tuple)):
        return [_canonicalize(item) for item in obj]
    raise RecorderDataError("UNSUPPORTED_CANONICAL_TYPE", f"unsupported type {type(obj).__name__}")


def canonical_json_str(obj: Any) -> str:
    """Serialize obj into canonical deterministic ASCII JSON with exact Decimal strings."""
    return json.dumps(_canonicalize(obj), sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def sha256_canonical(obj: Any) -> str:
    """Compute canonical SHA-256 hex digest over obj."""
    return hashlib.sha256(canonical_json_str(obj).encode("utf-8")).hexdigest()


def _parse_ts_ms(value: Any, *, field: str, unit: str = "auto") -> int | None:
    """Parse UTC timestamp (ms int, sec int, or UTC ISO-8601 string) to epoch ms; None if omitted."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise RecorderDataError("INVALID_TIMESTAMP", f"{field} cannot be bool")
    if isinstance(value, Decimal):
        if not value.is_finite() or value != value.to_integral_value():
            raise RecorderDataError("INVALID_TIMESTAMP", f"{field} timestamp must be integer")
        value = int(value)
    if isinstance(value, int):
        if value <= 0:
            raise RecorderDataError("INVALID_TIMESTAMP", f"{field} must be positive")
        if unit == "us" or (unit == "auto" and value > _MAX_EPOCH_MS):
            ms = value // 1000
        elif unit == "s" or (unit == "auto" and value < 10_000_000_000):
            ms = value * 1000
        else:
            ms = value
        if ms <= 0 or ms > _MAX_EPOCH_MS:
            raise RecorderDataError("INVALID_TIMESTAMP", f"{field} out of valid epoch ms bounds")
        return ms
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.isdigit():
            return _parse_ts_ms(int(text), field=field, unit=unit)
        if _ISO_UTC_RE.match(text):
            return weather_markets.parse_utc_iso_to_ms(text, field)
        if _DATE_RE.match(text):
            return weather_markets.parse_utc_iso_to_ms(f"{text}T00:00:00Z", field)
        raise RecorderDataError("INVALID_TIMESTAMP", f"{field} must be UTC ISO-8601 or epoch int")
    raise RecorderDataError("INVALID_TIMESTAMP", f"{field} has unsupported timestamp type")


def _validate_source_clock(
    source_clock_ms: int | None,
    receipt_ts_ms: int,
    *,
    source: str,
    max_age_ms: int | None = None,
) -> int | None:
    """Validate upstream source clock without ever mixing it with PC receipt_ts_ms."""
    if source_clock_ms is None:
        return None
    src = _validate_clock_ms(source_clock_ms, f"{source}.source_clock_ms")
    if src > receipt_ts_ms:
        raise RecorderDataError(
            "FUTURE_SOURCE_CLOCK",
            f"{source} source_clock_ms={src} is ahead of receipt_ts_ms={receipt_ts_ms}",
        )
    if max_age_ms is not None and receipt_ts_ms - src > max_age_ms:
        raise RecorderDataError(
            "STALE_SOURCE_CLOCK",
            f"{source} age {receipt_ts_ms - src}ms exceeds max_age_ms={max_age_ms}ms",
        )
    return src


def _safe_ident(value: Any, fallback: str = "unknown") -> str:
    if isinstance(value, str):
        cleaned = re.sub(r"[^A-Za-z0-9_.:/-]+", "_", value.strip()).strip("_")
        if cleaned and _SAFE_IDENT_RE.fullmatch(cleaned[:64]):
            return cleaned[:64]
    return fallback


# --------------------------------------------------------------------------- zero-trust URL hygiene & SSRF
def contains_secret_like(text: str) -> bool:
    """Return True if text appears to contain a private key, Bearer token, or API secret."""
    if not isinstance(text, str):
        return False
    return any(pat.search(text) for pat in _SECRET_VALUE_PATTERNS)


def redact_url(url: Any) -> str:
    """Redact credentials, sensitive query values, fragments, and secret tokens from any URL."""
    if not isinstance(url, str) or not url.strip():
        return "[INVALID_URL_REDACTED]"
    raw = url.strip()
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        return "[INVALID_URL_REDACTED]"
    try:
        parts = urlsplit(raw)
    except ValueError:
        return "[INVALID_URL_REDACTED]"
    scheme = parts.scheme.lower()
    netloc = parts.netloc
    if "@" in netloc:
        host_part = netloc.rsplit("@", 1)[1]
        netloc = f"REDACTED@{host_part}"
    # Redact opaque secret-looking path segments
    path_segments = []
    for seg in parts.path.split("/"):
        if contains_secret_like(seg) or _WALLET_ADDRESS_RE.search(seg):
            path_segments.append("REDACTED")
        else:
            path_segments.append(seg)
    clean_path = "/".join(path_segments)
    # Redact sensitive query parameters
    redacted_pairs: list[tuple[str, str]] = []
    if parts.query:
        for k, v in parse_qsl(parts.query, keep_blank_values=True):
            if _SENSITIVE_KEY_RE.search(k) or contains_secret_like(v) or _WALLET_ADDRESS_RE.search(v):
                redacted_pairs.append((k, "REDACTED"))
            else:
                redacted_pairs.append((k, v))
    clean_query = urlencode(redacted_pairs, doseq=True) if redacted_pairs else ""
    rebuilt = urlunsplit((scheme, netloc, clean_path, clean_query, ""))
    for pat in _SECRET_VALUE_PATTERNS:
        rebuilt = pat.sub("REDACTED", rebuilt)
    return rebuilt[:512]


def is_ip_or_private_host(host: str) -> bool:
    """Return True if host is an IP literal (IPv4/IPv6/int/hex/octal) or private/local hostname."""
    if not isinstance(host, str) or not host:
        return True
    h = host.strip().lower().rstrip(".")
    if not h or h == "localhost" or any(h.endswith(sfx) for sfx in _PRIVATE_HOST_SUFFIXES):
        return True
    bare = h[1:-1] if h.startswith("[") and h.endswith("]") else h
    try:
        ipaddress.ip_address(bare)
        return True
    except ValueError:
        pass
    # Catch integer / hex / octal IPv4 encodings (e.g. 2130706433, 0x7f000001, 0177.0.0.1)
    if bare.isdigit() or bare.startswith("0x"):
        return True
    labels = bare.split(".")
    if labels and all(lbl.isdigit() or lbl.startswith("0x") for lbl in labels if lbl):
        return True
    if labels and (labels[-1].isdigit() or labels[-1].startswith("0x")):
        return True
    return False


def check_resolved_ip_public(ip_str: str) -> None:
    """Fail closed if a DNS-resolved IP address is private, loopback, link-local, or non-global."""
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        raise RecorderSecurityError("INVALID_RESOLVED_IP", "DNS returned invalid IP literal") from None
    if (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
        or not addr.is_global
    ):
        raise RecorderSecurityError(
            "PRIVATE_IP_SSRF_BLOCKED",
            f"Refused non-public resolved IP address ({addr.version})",
        )


def _iter_mapping_kv(obj: Any, depth: int = 0) -> Iterable[tuple[str, Any]]:
    if depth > 12:
        raise RecorderSecurityError("PARAMS_TOO_DEEP", "Request parameters exceed depth limit")
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            yield str(k), v
            yield from _iter_mapping_kv(v, depth + 1)
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            yield from _iter_mapping_kv(item, depth + 1)


def validate_public_url(
    url: str,
    params: Mapping[str, Any] | None = None,
    *,
    allowed_hosts: frozenset[str] = PUBLIC_HOST_ALLOWLIST,
) -> str:
    """Fail-closed URL & parameter allowlist guard: public HTTPS only, zero SSRF, zero credentials."""
    if not isinstance(url, str) or not 0 < len(url) <= MAX_URL_LENGTH:
        raise RecorderSecurityError("INVALID_URL", "URL must be a non-empty string within length limit")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in url) or "\\" in url:
        raise RecorderSecurityError("INVALID_URL_CHARS", "URL contains forbidden whitespace or control chars")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise RecorderSecurityError("MALFORMED_URL", "URL failed RFC 3986 parsing") from None

    if parts.scheme != "https":
        raise RecorderSecurityError(
            "NON_HTTPS_REJECTED",
            f"Only https:// public URLs are permitted (got scheme={parts.scheme!r})",
        )
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise RecorderSecurityError(
            "CREDENTIAL_BEARING_URL",
            f"Credential-bearing URL rejected: {redact_url(url)}",
        )
    if port is not None:
        raise RecorderSecurityError("CUSTOM_PORT_REJECTED", "Custom URL ports are forbidden")
    if parts.fragment:
        raise RecorderSecurityError("URL_FRAGMENT_REJECTED", "URL fragments are forbidden")

    hostname = (parts.hostname or "").lower()
    if not hostname or hostname.endswith(".") or is_ip_or_private_host(hostname):
        raise RecorderSecurityError(
            "PRIVATE_IP_OR_HOST_REJECTED",
            f"Raw IP or private/local host rejected: {redact_url(url)}",
        )
    if hostname not in allowed_hosts:
        raise RecorderSecurityError(
            "UNALLOWLISTED_HOST",
            f"Host {hostname!r} is not in PUBLIC_HOST_ALLOWLIST",
        )

    decoded_path = unquote(parts.path)
    if ".." in decoded_path or "\x00" in decoded_path or "\\" in decoded_path:
        raise RecorderSecurityError("PATH_TRAVERSAL_REJECTED", "URL path traversal rejected")
    if contains_secret_like(decoded_path) or _WALLET_ADDRESS_RE.search(decoded_path):
        raise RecorderSecurityError("CREDENTIAL_BEARING_URL", "Secret or wallet literal in URL path rejected")

    for k, v in parse_qsl(parts.query, keep_blank_values=True):
        if _SENSITIVE_KEY_RE.search(k) or contains_secret_like(v) or _WALLET_ADDRESS_RE.search(v):
            raise RecorderSecurityError(
                "CREDENTIAL_BEARING_URL",
                f"Credential-bearing query parameter rejected: {redact_url(url)}",
            )

    if params is not None:
        if not isinstance(params, Mapping):
            raise RecorderSecurityError("INVALID_PARAMS", "Request params must be a mapping or None")
        for k, v in _iter_mapping_kv(params):
            if _SENSITIVE_KEY_RE.search(k):
                raise RecorderSecurityError(
                    "CREDENTIAL_BEARING_PARAMS",
                    f"Credential-bearing request parameter key rejected for {redact_url(url)}",
                )
            if isinstance(v, str) and (contains_secret_like(v) or _WALLET_ADDRESS_RE.search(v)):
                raise RecorderSecurityError(
                    "CREDENTIAL_BEARING_PARAMS",
                    f"Secret-like request parameter value rejected for {redact_url(url)}",
                )
        if url in PUBLIC_POST_URLS:
            req_type = params.get("type")
            if not isinstance(req_type, str) or req_type not in HL_ALLOWED_INFO_TYPES:
                raise RecorderSecurityError(
                    "DISALLOWED_POST_PAYLOAD",
                    f"Only public read-only Hyperliquid info types {sorted(HL_ALLOWED_INFO_TYPES)} are permitted",
                )
            extra_keys = set(params.keys()) - {"type", "dex"}
            if extra_keys:
                raise RecorderSecurityError(
                    "DISALLOWED_POST_PAYLOAD",
                    "Unexpected fields in public Hyperliquid /info request rejected",
                )
    return url


# --------------------------------------------------------------------------- strict JSON decode & default transport
def _reject_json_constant(token: str) -> Any:
    raise RecorderDataError("NON_FINITE_JSON", f"Non-finite JSON constant rejected: {token!r}")


def _unique_json_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise RecorderDataError("DUPLICATE_JSON_KEY", f"Duplicate JSON key rejected: {k!r}")
        out[k] = v
    return out


def decode_json_strict(raw: bytes | bytearray | str) -> Any:
    """Strict JSON decoder: floats become exact Decimal; NaN/Inf, duplicate keys & oversize fail closed."""
    if isinstance(raw, (bytes, bytearray)):
        if len(raw) > MAX_RESPONSE_BYTES:
            raise RecorderDataError("RESPONSE_TOO_LARGE", "Upstream response exceeds MAX_RESPONSE_BYTES")
        try:
            text = bytes(raw).decode("utf-8")
        except UnicodeDecodeError:
            raise RecorderDataError("MALFORMED_UTF8", "Upstream response is not valid UTF-8") from None
    elif isinstance(raw, str):
        text = raw
    else:
        raise RecorderDataError("MALFORMED_JSON", f"Expected JSON str/bytes, got {type(raw).__name__}")
    if len(text) > MAX_RESPONSE_BYTES:
        raise RecorderDataError("RESPONSE_TOO_LARGE", "Upstream JSON string exceeds MAX_RESPONSE_BYTES")
    if not text.strip():
        raise RecorderDataError("EMPTY_RESPONSE", "Upstream response body is empty")
    try:
        return json.loads(
            text,
            parse_float=Decimal,
            parse_constant=_reject_json_constant,
            object_pairs_hook=_unique_json_pairs,
        )
    except RecorderDataError:
        raise
    except (ValueError, RecursionError):
        raise RecorderDataError("MALFORMED_JSON", "Upstream response failed strict JSON parsing") from None


def sanitize_upstream_payload(obj: Any, *, _depth: int = 0) -> Any:
    """Validate upstream JSON tree at ingestion boundary: reject NaN/Inf, convert finite floats to Decimal."""
    if _depth > MAX_JSON_DEPTH:
        raise RecorderDataError("JSON_DEPTH_EXCEEDED", "Upstream JSON nesting exceeds safety limit")
    if obj is None or isinstance(obj, (bool, int, str)):
        return obj
    if isinstance(obj, Decimal):
        if not obj.is_finite():
            raise RecorderDataError("NON_FINITE_NUMBER", "Non-finite Decimal in upstream payload")
        return obj
    if isinstance(obj, float):
        if not math.isfinite(obj):
            raise RecorderDataError("NON_FINITE_NUMBER", f"Non-finite float in upstream payload: {obj!r}")
        try:
            d = Decimal(str(obj))
        except (InvalidOperation, ValueError):
            raise RecorderDataError("MALFORMED_NUMBER", "Could not convert upstream float to Decimal") from None
        if not d.is_finite():
            raise RecorderDataError("NON_FINITE_NUMBER", "Converted float is non-finite")
        return d
    if isinstance(obj, Mapping):
        if len(obj) > MAX_RECORDS:
            raise RecorderDataError("TOO_MANY_RECORDS", "Upstream mapping exceeds MAX_RECORDS")
        return {str(k): sanitize_upstream_payload(v, _depth=_depth + 1) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        if len(obj) > MAX_RECORDS:
            raise RecorderDataError("TOO_MANY_RECORDS", "Upstream list exceeds MAX_RECORDS")
        return [sanitize_upstream_payload(item, _depth=_depth + 1) for item in obj]
    raise RecorderDataError("UNSUPPORTED_PAYLOAD_TYPE", f"Unsupported upstream value type {type(obj).__name__}")


class _RefuseRedirect(urllib.request.HTTPRedirectHandler):
    """Fail-closed redirect handler: redirects could pivot off the allowlist to private IPs."""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        raise RecorderSecurityError("REDIRECT_REFUSED", "HTTP redirects are refused by public recorder guard")


def _read_http_body_bounded(response: Any) -> bytes:
    raw = response.read(MAX_RESPONSE_BYTES + 1)
    if len(raw) > MAX_RESPONSE_BYTES:
        raise RecorderDataError("RESPONSE_TOO_LARGE", "Upstream HTTP response exceeds MAX_RESPONSE_BYTES")
    headers = getattr(response, "headers", None)
    encoding = ((headers.get("Content-Encoding") or "") if headers is not None else "").strip().lower()
    if encoding == "gzip":
        inflater = zlib.decompressobj(16 + zlib.MAX_WBITS)
        try:
            out = inflater.decompress(raw, MAX_RESPONSE_BYTES + 1)
        except zlib.error:
            raise RecorderDataError("MALFORMED_GZIP", "Corrupt gzip stream from upstream") from None
        if len(out) > MAX_RESPONSE_BYTES or inflater.unconsumed_tail:
            raise RecorderDataError("RESPONSE_TOO_LARGE", "Decompressed gzip exceeds MAX_RESPONSE_BYTES")
        return out
    if encoding not in ("", "identity"):
        raise RecorderDataError("UNSUPPORTED_ENCODING", f"Unsupported Content-Encoding {encoding!r}")
    return raw


def default_public_transport(
    url: str,
    params: Mapping[str, Any] | None = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
) -> Any:
    """Default read-only public HTTPS transport (zero credentials, zero proxies, zero redirects)."""
    timeout = _validate_timeout(timeout_s)
    validate_public_url(url, params=params)
    hostname = (urlsplit(url).hostname or "").lower()
    try:
        addr_infos = socket.getaddrinfo(hostname, 443, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise RecorderError("DNS_FAILURE", f"DNS lookup failed for {hostname}: {type(exc).__name__}") from None
    if not addr_infos:
        raise RecorderError("DNS_FAILURE", f"DNS returned no addresses for {hostname}")
    for info in addr_infos:
        ip_str = info[4][0]
        check_resolved_ip_public(ip_str)

    headers = {
        "Accept": "application/json",
        "Accept-Encoding": "gzip",
        "User-Agent": USER_AGENT,
    }
    if url in PUBLIC_POST_URLS:
        method = "POST"
        target_url = url
        body_bytes = json.dumps(dict(params or {}), sort_keys=True, separators=(",", ":")).encode("utf-8")
        headers["Content-Type"] = "application/json"
    else:
        method = "GET"
        body_bytes = None
        if params:
            parts = urlsplit(url)
            existing = parse_qsl(parts.query, keep_blank_values=True)
            merged = list(existing) + sorted((str(k), str(v)) for k, v in params.items())
            target_url = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(merged), ""))
            validate_public_url(target_url)
        else:
            target_url = url

    req = urllib.request.Request(target_url, data=body_bytes, headers=headers, method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _RefuseRedirect())
    try:
        resp = opener.open(req, timeout=timeout)
    except urllib.error.HTTPError as exc:
        status_code = exc.code
        exc.close()
        raise RecorderError(f"HTTP_{status_code}", f"Upstream returned HTTP {status_code}") from None
    except RecorderError:
        raise
    except TimeoutError:
        raise RecorderError("TIMEOUT", f"Request timed out for {redact_url(target_url)}") from None
    except (urllib.error.URLError, OSError) as exc:
        if isinstance(getattr(exc, "reason", None), TimeoutError):
            raise RecorderError("TIMEOUT", f"Request timed out for {redact_url(target_url)}") from None
        raise RecorderError("NETWORK_ERROR", f"Network failure: {type(exc).__name__}") from None
    with resp:
        raw = _read_http_body_bounded(resp)
    return decode_json_strict(raw)


def _fetch_public_json(
    transport: TransportFn,
    url: str,
    params: Mapping[str, Any] | None,
    timeout_s: float,
    clock: ClockFn,
    *,
    source: str,
) -> tuple[Any, int]:
    """Validate URL/params BEFORE invoking transport, then strictly decode & sanitize response."""
    if not callable(transport):
        raise RecorderError("INVALID_TRANSPORT", "transport must be callable(url, params, timeout_s)")
    timeout = _validate_timeout(timeout_s)
    validate_public_url(url, params=params)
    try:
        raw = transport(url, params, timeout)
    except RecorderError:
        raise
    except urllib.error.HTTPError as exc:
        status_code = exc.code
        exc.close()
        raise RecorderError(f"HTTP_{status_code}", f"{source} returned HTTP {status_code}") from None
    except TimeoutError:
        raise RecorderError("TIMEOUT", f"{source} request timed out") from None
    except Exception as exc:
        raise RecorderError(
            "TRANSPORT_ERROR",
            f"{source} transport failed ({type(exc).__name__}) for {redact_url(url)}",
        ) from None
    receipt_ts_ms = _validate_clock_ms(clock(), f"{source}.receipt_ts_ms")
    if isinstance(raw, (bytes, bytearray, str)):
        parsed = decode_json_strict(raw)
    elif isinstance(raw, (Mapping, list, tuple)):
        parsed = sanitize_upstream_payload(raw)
    else:
        raise RecorderDataError("UNEXPECTED_RESPONSE_TYPE", f"{source} returned {type(raw).__name__}")
    return parsed, receipt_ts_ms


# --------------------------------------------------------------------------- atomic I/O & record manifests
def write_json_atomic(path: Path | str, payload: Mapping[str, Any]) -> None:
    """Atomically write canonical JSON via temp file + fsync + os.replace; refuses secret-like output."""
    dest = Path(path)
    canonical = _canonicalize(payload)
    text = json.dumps(canonical, indent=2, sort_keys=True, ensure_ascii=True) + "\n"
    if contains_secret_like(text):
        raise RecorderSecurityError("SECRET_OUTPUT_REFUSED", "Refused to write secret-like JSON output")
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.", suffix=".tmp", dir=str(dest.parent))
        tmp_path = Path(tmp_name)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, dest)
        tmp_path = None
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def append_jsonl_record(path: Path | str, record: Mapping[str, Any]) -> None:
    """Append one canonical single-line JSON record with flush + fsync; refuses secret-like output."""
    dest = Path(path)
    line = canonical_json_str(record) + "\n"
    if contains_secret_like(line):
        raise RecorderSecurityError("SECRET_OUTPUT_REFUSED", "Refused to append secret-like JSONL record")
    dest.parent.mkdir(parents=True, exist_ok=True)
    with dest.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(line)
        fh.flush()
        os.fsync(fh.fileno())


def build_record_manifest(
    *,
    recorder: str,
    status: str,
    data_contract: str,
    recorded_at_ms: int,
    receipt_ts_ms: int,
    source_clock_ms: int | None,
    source_clocks_by_feed: Mapping[str, Mapping[str, Any]],
    snapshot: Mapping[str, Any] | None,
    errors: Sequence[Mapping[str, Any]],
    notes: Sequence[str] = (),
) -> dict[str, Any]:
    """Build append-only JSONL record manifest with canonical SHA-256 and separated clocks."""
    rec_ts = _validate_clock_ms(recorded_at_ms, "recorded_at_ms")
    rcpt_ts = _validate_clock_ms(receipt_ts_ms, "receipt_ts_ms")
    src_ts = _validate_clock_ms(source_clock_ms, "source_clock_ms") if source_clock_ms is not None else None
    skew_ms = (rcpt_ts - src_ts) if src_ts is not None else None
    canonical_snap = _canonicalize(snapshot) if snapshot is not None else None
    snap_sha = canonical_snap.get("snapshot_sha256") if isinstance(canonical_snap, Mapping) else None

    body: dict[str, Any] = {
        "record_schema": RECORD_MANIFEST_SCHEMA,
        "recorder": recorder,
        "status": status,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "read_only_public_data": READ_ONLY_PUBLIC_DATA,
        "execution_mode": EXECUTION_MODE,
        "data_contract": data_contract,
        "recorded_at_ms": rec_ts,
        "receipt_ts_ms": rcpt_ts,
        "source_clock_ms": src_ts,
        "clock_skew_ms": skew_ms,
        "source_clocks_by_feed": _canonicalize(dict(source_clocks_by_feed)),
        "snapshot_sha256": snap_sha if isinstance(snap_sha, str) else None,
        "payload": canonical_snap,
        "errors": [_canonicalize(dict(err)) for err in errors[:MAX_ERRORS]],
        "notes": list(notes),
    }
    body["data_contract_sha256"] = sha256_canonical(body)
    return body


def verify_record_manifest(record: Mapping[str, Any]) -> bool:
    """Verify tamper-evident `data_contract_sha256` on a JSONL record manifest in constant time."""
    if not isinstance(record, Mapping):
        return False
    stored = record.get("data_contract_sha256")
    if not isinstance(stored, str) or len(stored) != 64:
        return False
    body = {k: v for k, v in record.items() if k != "data_contract_sha256"}
    try:
        expected = sha256_canonical(body)
    except RecorderDataError:
        return False
    return hmac.compare_digest(stored, expected)


def _persist_recorder_outputs(
    *,
    status: str,
    snapshot: Mapping[str, Any] | None,
    manifest: Mapping[str, Any],
    snapshot_path: Path | None,
    jsonl_path: Path | None,
    dry_run: bool,
) -> tuple[str, bool]:
    """Persist atomic snapshot (OK only; never clobber on DEGRADED) + append-only JSONL manifest."""
    if dry_run:
        return "dry_run", False

    jsonl_written = False
    if status == "OK" and snapshot is not None:
        if snapshot_path is not None:
            write_json_atomic(snapshot_path, snapshot)
        if jsonl_path is not None:
            append_jsonl_record(jsonl_path, manifest)
            jsonl_written = True
        return "written", jsonl_written

    # Fail-closed DEGRADED path: NEVER overwrite or delete the last known valid snapshot file!
    if jsonl_path is not None:
        append_jsonl_record(jsonl_path, manifest)
        jsonl_written = True
    if snapshot_path is not None and snapshot_path.exists():
        return "preserved_last_valid", jsonl_written
    return "not_written_degraded", jsonl_written


def _make_error(source: str, code: str, message: str, *, url: str | None = None) -> dict[str, Any]:
    row: dict[str, Any] = {
        "source": _safe_ident(source, "unknown"),
        "code": code if _SAFE_CODE_RE.fullmatch(code) else "RECORDER_ERROR",
        "message": str(message)[:240],
    }
    if url is not None:
        row["url"] = redact_url(url)
    return row


def _clock_entry(
    source_clock_ms: int | None,
    receipt_ts_ms: int,
    *,
    clock_domain: str,
) -> dict[str, Any]:
    return {
        "source_clock_ms": source_clock_ms,
        "receipt_ts_ms": receipt_ts_ms,
        "clock_skew_ms": (receipt_ts_ms - source_clock_ms) if source_clock_ms is not None else None,
        "clock_domain": clock_domain,
    }


# --------------------------------------------------------------------------- R1: Hourly USD Rate Map Recorder
def _parse_deribit_expiry_ms(day_s: str, mon_s: str, yy_s: str) -> int:
    if mon_s not in _MONTHS:
        raise RecorderDataError("MALFORMED_DERIBIT_INSTRUMENT", f"Unknown month {mon_s!r}")
    try:
        dt = datetime(2000 + int(yy_s), _MONTHS[mon_s], int(day_s), 8, 0, tzinfo=timezone.utc)
    except ValueError:
        raise RecorderDataError("MALFORMED_DERIBIT_INSTRUMENT", "Invalid expiry calendar date") from None
    return int(dt.timestamp()) * 1000


def _tenor_label_from_dte(dte_days: Decimal) -> str:
    d = float(dte_days)
    if d <= 10:
        return "1w"
    if d <= 45:
        return "1m"
    if d <= 120:
        return "3m"
    if d <= 240:
        return "6m"
    if d <= 420:
        return "1y"
    return f"{int(dte_days)}d"


def normalize_deribit_linear_boxes(
    doc: Any,
    *,
    receipt_ts_ms: int,
    max_age_ms: int = usd_rate_map.DEFAULT_MAX_QUOTE_AGE_MS,
    min_dte_days: Decimal = MIN_BOX_DTE_DAYS,
    stats: dict[str, Any] | None = None,
) -> tuple[list[usd_rate_map.BoxSpreadQuote], int | None, list[dict[str, Any]]]:
    """Normalize Deribit public linear USDC BTC/ETH option ticker rows into European BoxSpreadQuotes."""
    if not isinstance(doc, Mapping) or doc.get("error") is not None or "result" not in doc:
        raise RecorderDataError("DERIBIT_BAD_ENVELOPE", "Deribit response missing valid result envelope")
    rows = doc["result"]
    if not isinstance(rows, list):
        raise RecorderDataError("DERIBIT_BAD_RESULT", "Deribit result must be a list of option summaries")
    min_dte = _dec(min_dte_days, field="deribit.min_dte_days", allow_zero=False)

    top_source_ts: int | None = None
    if doc.get("usOut") is not None:
        top_source_ts = _parse_ts_ms(doc["usOut"], field="deribit.usOut", unit="us")
    elif doc.get("timestamp") is not None:
        top_source_ts = _parse_ts_ms(doc["timestamp"], field="deribit.timestamp", unit="ms")
    top_source_ts = _validate_source_clock(top_source_ts, receipt_ts_ms, source="deribit", max_age_ms=max_age_ms)

    rejections: list[dict[str, Any]] = []
    non_linear_rejections: list[dict[str, Any]] = []
    skipped_non_target = 0
    skipped_unquoted = 0
    skipped_short_dte = 0
    # Group: (base_asset, expiry_ms) -> {strike: {"CALL": ..., "PUT": ...}}
    grouped: dict[tuple[str, int], dict[Decimal, dict[str, dict[str, Any]]]] = {}
    expiry_tags: dict[tuple[str, int], str] = {}
    index_by_key: dict[tuple[str, int], Decimal] = {}
    max_row_ts: int | None = top_source_ts

    for row in rows:
        if not isinstance(row, Mapping):
            rejections.append(_make_error("deribit_linear_options", "MALFORMED_ROW", "Non-mapping option row"))
            continue
        inst = row.get("instrument_name")
        if not isinstance(inst, str):
            rejections.append(_make_error("deribit_linear_options", "MISSING_INSTRUMENT", "Missing instrument_name"))
            continue

        # Explicit American-option guard (fail-closed)
        style_raw = row.get("exercise_style")
        if style_raw is not None and str(style_raw).strip().upper() != "EUROPEAN":
            rejections.append(
                _make_error(
                    "deribit_linear_options",
                    "AMERICAN_OPTION_REJECTED",
                    f"Non-European exercise_style={style_raw!r} rejected for {inst}",
                )
            )
            continue

        # Distinguish benign non-target linear USDC options (e.g. SOL_USDC, HYPE_USDC) from inverse/non-linear options
        quote_ccy = str(row.get("quote_currency") or "USDC").strip().upper()
        settle_ccy = str(row.get("settlement_currency") or quote_ccy).strip().upper()
        is_linear_flag = row.get("is_linear", True)
        m = _DERIBIT_LINEAR_OPT_RE.fullmatch(inst)
        if m is None:
            if (
                quote_ccy == "USDC"
                and settle_ccy == "USDC"
                and is_linear_flag is True
                and _DERIBIT_LINEAR_ANY_USDC_RE.fullmatch(inst) is not None
            ):
                skipped_non_target += 1
                continue
            non_linear_rejections.append(
                _make_error(
                    "deribit_linear_options",
                    "NON_LINEAR_OPTION_SKIPPED",
                    f"Skipped non-linear/non-USDC instrument {inst}",
                )
            )
            continue
        if quote_ccy != "USDC" or settle_ccy != "USDC" or is_linear_flag is not True:
            non_linear_rejections.append(
                _make_error(
                    "deribit_linear_options",
                    "NON_LINEAR_OPTION_SKIPPED",
                    f"Skipped non-linear/non-USDC instrument {inst}",
                )
            )
            continue

        # Far-OTM live option contracts frequently carry null bid_price or ask_price when empty on one side
        bid_raw = row.get("bid_price")
        ask_raw = row.get("ask_price")
        if bid_raw is None or ask_raw is None:
            skipped_unquoted += 1
            continue

        try:
            expiry_ms = _parse_deribit_expiry_ms(m["day"], m["mon"], m["yy"])
            strike = _dec(m["strike"].replace("d", "."), field=f"{inst}.strike", allow_zero=False)
            bid = _dec(bid_raw, field=f"{inst}.bid_price", allow_zero=True)
            ask = _dec(ask_raw, field=f"{inst}.ask_price", allow_zero=False)
            if bid > ask:
                raise RecorderDataError("CROSSED_QUOTE", f"{inst} bid > ask")
            row_ts_raw = row.get("creation_timestamp")
            row_ts = (
                _parse_ts_ms(row_ts_raw, field=f"{inst}.creation_timestamp", unit="ms")
                if row_ts_raw is not None
                else top_source_ts
            )
            row_ts = _validate_source_clock(row_ts, receipt_ts_ms, source=inst, max_age_ms=max_age_ms)
            if row_ts is None:
                raise RecorderDataError("MISSING_SOURCE_CLOCK", f"{inst} missing creation_timestamp")
            if max_row_ts is None or row_ts > max_row_ts:
                max_row_ts = row_ts

            idx_raw = row.get("underlying_price") or row.get("estimated_delivery_price") or row.get("index_price")
            idx_px = _dec(idx_raw, field=f"{inst}.underlying_price", allow_zero=False) if idx_raw is not None else None
            oi_raw = row.get("open_interest")
            oi = _dec(oi_raw, field=f"{inst}.open_interest", allow_zero=True) if oi_raw is not None else Decimal("10")
        except RecorderDataError as exc:
            if exc.code in {"NON_FINITE_NUMBER", "FUTURE_SOURCE_CLOCK"}:
                raise
            rejections.append(_make_error("deribit_linear_options", exc.code, exc.message))
            continue

        if expiry_ms <= row_ts:
            continue

        key = (m["base"], expiry_ms)
        expiry_tags[key] = f"{m['day']}{m['mon']}{m['yy']}"
        if idx_px is not None:
            index_by_key[key] = idx_px
        opt_type = "CALL" if m["cp"] == "C" else "PUT"
        grouped.setdefault(key, {}).setdefault(strike, {})[opt_type] = {
            "bid": bid,
            "ask": ask,
            "ts_ms": row_ts,
            "oi": oi,
            "instrument": inst,
        }

    boxes: list[usd_rate_map.BoxSpreadQuote] = []
    for key in sorted(grouped.keys()):
        base, expiry_ms = key
        strikes_map = grouped[key]
        complete_strikes = sorted(
            k for k, sides in strikes_map.items() if "CALL" in sides and "PUT" in sides
        )
        if len(complete_strikes) < 2:
            continue

        idx_px = index_by_key.get(key)
        # Prefer widest clean strike pair straddling the underlying index price to minimize 4-leg fee drag
        if idx_px is not None:
            below = [k for k in complete_strikes if k < idx_px]
            above = [k for k in complete_strikes if k > idx_px]
            if below and above:
                k1, k2 = below[0], above[-1]
            else:
                k1, k2 = complete_strikes[0], complete_strikes[-1]
        else:
            k1, k2 = complete_strikes[0], complete_strikes[-1]

        c1 = strikes_map[k1]["CALL"]
        p1 = strikes_map[k1]["PUT"]
        c2 = strikes_map[k2]["CALL"]
        p2 = strikes_map[k2]["PUT"]
        box_ts = min(c1["ts_ms"], p1["ts_ms"], c2["ts_ms"], p2["ts_ms"])

        with localcontext(_CTX):
            dte_days = (Decimal(expiry_ms - box_ts) / Decimal(_MS_PER_DAY)).quantize(_Q4, rounding=ROUND_HALF_EVEN)
            if dte_days <= _ZERO:
                continue
            if dte_days < min_dte:
                skipped_short_dte += 1
                continue
            min_oi = min(c1["oi"], p1["oi"], c2["oi"], p2["oi"])
            avail_usd = max(Decimal("50000"), min_oi * (k2 - k1))

        tenor = _tenor_label_from_dte(dte_days)
        tag = expiry_tags[key].lower()
        qid = _safe_ident(f"deribit_{base.lower()}_usdc_box_{tag}_{_dec_str(k1)}_{_dec_str(k2)}")
        boxes.append(
            usd_rate_map.BoxSpreadQuote(
                quote_id=qid,
                venue="deribit",
                underlying=f"{base}_USDC",
                tenor_label=tenor,
                dte_days=dte_days,
                k1=k1,
                k2=k2,
                call_k1=usd_rate_map.OptionLegQuote(
                    strike=k1,
                    option_type="CALL",
                    bid=c1["bid"],
                    ask=c1["ask"],
                    exercise_style="EUROPEAN",
                    ts_ms=c1["ts_ms"],
                ),
                put_k1=usd_rate_map.OptionLegQuote(
                    strike=k1,
                    option_type="PUT",
                    bid=p1["bid"],
                    ask=p1["ask"],
                    exercise_style="EUROPEAN",
                    ts_ms=p1["ts_ms"],
                ),
                call_k2=usd_rate_map.OptionLegQuote(
                    strike=k2,
                    option_type="CALL",
                    bid=c2["bid"],
                    ask=c2["ask"],
                    exercise_style="EUROPEAN",
                    ts_ms=c2["ts_ms"],
                ),
                put_k2=usd_rate_map.OptionLegQuote(
                    strike=k2,
                    option_type="PUT",
                    bid=p2["bid"],
                    ask=p2["ask"],
                    exercise_style="EUROPEAN",
                    ts_ms=p2["ts_ms"],
                ),
                exercise_style="EUROPEAN",
                settlement_type="CASH",
                settlement_currency="USDC",
                is_linear=True,
                is_offshore=True,
                contract_multiplier=_ONE,
                underlying_index_price=idx_px,
                available_notional_usd=avail_usd,
                ts_ms=box_ts,
            )
        )

    # Non-linear/inverse rejections are fatal errors when zero valid linear BTC/ETH boxes remain;
    # when valid BTC/ETH boxes exist, record them as benign warnings/skipped_counts instead of errors.
    if not boxes and non_linear_rejections:
        rejections.extend(non_linear_rejections)
    if stats is not None:
        stats["skipped_non_target_count"] = skipped_non_target
        stats["skipped_unquoted_count"] = skipped_unquoted
        stats["skipped_short_dte_count"] = skipped_short_dte
        stats["skipped_non_linear_count"] = len(non_linear_rejections)
        if boxes and non_linear_rejections:
            stats["warnings"] = list(non_linear_rejections[:20])

    return boxes, max_row_ts, rejections


def normalize_defillama_yields(
    doc: Any,
    *,
    receipt_ts_ms: int,
    max_age_ms: int = usd_rate_map.DEFAULT_MAX_QUOTE_AGE_MS,
) -> tuple[list[usd_rate_map.RateQuote], int | None, list[dict[str, Any]]]:
    """Normalize DeFiLlama /pools into Aave/Morpho/Kamino USDC & Ethena sUSDe RateQuotes."""
    if not isinstance(doc, Mapping) or not isinstance(doc.get("data"), list):
        raise RecorderDataError("DEFILLAMA_YIELDS_BAD_SHAPE", "DeFiLlama yields response must contain data[] list")
    top_ts = _parse_ts_ms(doc.get("timestamp"), field="defillama_yields.timestamp")
    top_ts = _validate_source_clock(top_ts, receipt_ts_ms, source="defillama_yields", max_age_ms=max_age_ms)

    best_lending: dict[str, tuple[Decimal, usd_rate_map.RateQuote]] = {}
    best_susde: tuple[Decimal, usd_rate_map.RateQuote] | None = None
    rejections: list[dict[str, Any]] = []
    max_src_ts: int | None = top_ts

    for row in doc["data"]:
        if not isinstance(row, Mapping):
            continue
        proj = str(row.get("project") or "").strip().lower()
        sym = str(row.get("symbol") or "").strip().upper()
        is_lending = proj in DEFAULT_DEFI_LENDING_PROJECTS and sym == "USDC"
        is_susde = proj in DEFAULT_SUSDE_PROJECTS and sym in {"SUSDE", "SUSDE-POOL", "USDE"}
        if not (is_lending or is_susde):
            continue

        try:
            tvl_raw = row.get("tvlUsd")
            if tvl_raw is None:
                continue
            tvl = _dec(tvl_raw, field=f"{proj}.tvlUsd", allow_zero=True, allow_negative=True)
            if tvl <= _ZERO:
                continue
            apy_raw = row.get("apyBase") if row.get("apyBase") is not None else row.get("apy")
            if apy_raw is None:
                continue
            lend_apr = _dec(apy_raw, field=f"{proj}.apy", allow_zero=True, allow_negative=False)
            borrow_raw = row.get("apyBaseBorrow") if row.get("apyBaseBorrow") is not None else row.get("apyBorrow")
            borrow_apr = (
                _dec(borrow_raw, field=f"{proj}.apyBaseBorrow", allow_zero=True, allow_negative=False)
                if borrow_raw is not None
                else None
            )
            util_pct: Decimal | None = None
            sup_raw = row.get("totalSupplyUsd")
            bor_raw = row.get("totalBorrowUsd")
            if sup_raw is not None and bor_raw is not None:
                sup = _dec(sup_raw, field=f"{proj}.totalSupplyUsd", allow_zero=False)
                bor = _dec(bor_raw, field=f"{proj}.totalBorrowUsd", allow_zero=True)
                with localcontext(_CTX):
                    util_pct = (bor / sup * _HUNDRED).quantize(_Q4, rounding=ROUND_HALF_EVEN)
                if util_pct > _HUNDRED:
                    raise RecorderDataError("INVALID_UTILIZATION", f"{proj} utilization > 100%")
            row_ts = _parse_ts_ms(row.get("timestamp"), field=f"{proj}.timestamp")
            row_ts = _validate_source_clock(row_ts, receipt_ts_ms, source=proj, max_age_ms=max_age_ms)
            if row_ts is not None and (max_src_ts is None or row_ts > max_src_ts):
                max_src_ts = row_ts
            # Effective quote ts for usd_rate_map validation uses source clock when present, else receipt
            quote_ts = row_ts if row_ts is not None else (top_ts if top_ts is not None else receipt_ts_ms)
        except RecorderDataError as exc:
            if exc.code in {"NON_FINITE_NUMBER", "FUTURE_SOURCE_CLOCK"}:
                raise
            rejections.append(_make_error("defillama_yields", exc.code, exc.message))
            continue

        if is_lending:
            venue = DEFAULT_DEFI_LENDING_PROJECTS[proj]
            quote = usd_rate_map.RateQuote(
                quote_id=f"{venue}_usdc",
                category="DEFI_LENDING",
                venue=venue,
                instrument="USDC",
                tenor_label="overnight",
                lend_apr_pct=lend_apr,
                borrow_apr_pct=borrow_apr,
                utilization_pct=util_pct,
                available_liquidity_usd=tvl,
                ts_ms=quote_ts,
            )
            prev = best_lending.get(venue)
            if prev is None or tvl > prev[0]:
                best_lending[venue] = (tvl, quote)
        elif is_susde:
            quote = usd_rate_map.RateQuote(
                quote_id="susde_yield",
                category="YIELD_STABLE",
                venue="ethena",
                instrument="sUSDe",
                tenor_label="overnight",
                lend_apr_pct=lend_apr,
                exec_cost_apr_pct=Decimal("0.75"),
                available_liquidity_usd=tvl,
                ts_ms=quote_ts,
            )
            if best_susde is None or tvl > best_susde[0]:
                best_susde = (tvl, quote)

    quotes = [pair[1] for _, pair in sorted(best_lending.items())]
    if best_susde is not None:
        quotes.append(best_susde[1])
    return quotes, max_src_ts, rejections


def normalize_hyperliquid_funding(
    doc: Any,
    *,
    receipt_ts_ms: int,
    coins: Sequence[str] = DEFAULT_HL_PERP_COINS,
    max_age_ms: int = usd_rate_map.DEFAULT_MAX_QUOTE_AGE_MS,
) -> tuple[list[usd_rate_map.RateQuote], int | None, list[dict[str, Any]]]:
    """Normalize Hyperliquid public metaAndAssetCtxs into hourly PERP_CARRY RateQuotes."""
    if not isinstance(doc, list) or len(doc) != 2:
        raise RecorderDataError("HL_BAD_SHAPE", "Hyperliquid metaAndAssetCtxs must be a 2-element list")
    meta, ctxs = doc[0], doc[1]
    if not isinstance(meta, Mapping) or not isinstance(meta.get("universe"), list) or not isinstance(ctxs, list):
        raise RecorderDataError("HL_BAD_SHAPE", "Hyperliquid metaAndAssetCtxs missing universe or assetCtxs")
    universe = meta["universe"]
    if len(universe) != len(ctxs):
        raise RecorderDataError("HL_LENGTH_MISMATCH", "Hyperliquid universe and assetCtxs lengths differ")

    want = {c.upper() for c in coins}
    quotes: list[usd_rate_map.RateQuote] = []
    rejections: list[dict[str, Any]] = []
    max_src_ts: int | None = None

    for asset, ctx in zip(universe, ctxs):
        if not isinstance(asset, Mapping) or not isinstance(ctx, Mapping):
            continue
        name = str(asset.get("name") or "").strip().upper()
        if name not in want:
            continue
        try:
            funding_1h = _dec(ctx.get("funding"), field=f"hl.{name}.funding", allow_zero=True, allow_negative=True)
            mark_px = _dec(ctx.get("markPx"), field=f"hl.{name}.markPx", allow_zero=False)
            oi_coins = _dec(ctx.get("openInterest"), field=f"hl.{name}.openInterest", allow_zero=True)
            with localcontext(_CTX):
                avail_usd = (oi_coins * mark_px).quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN)
            src_ts = _parse_ts_ms(ctx.get("time"), field=f"hl.{name}.time")
            src_ts = _validate_source_clock(src_ts, receipt_ts_ms, source=f"hl.{name}", max_age_ms=max_age_ms)
            if src_ts is not None and (max_src_ts is None or src_ts > max_src_ts):
                max_src_ts = src_ts
            quote_ts = src_ts if src_ts is not None else receipt_ts_ms
        except RecorderDataError as exc:
            if exc.code in {"NON_FINITE_NUMBER", "FUTURE_SOURCE_CLOCK"}:
                raise
            rejections.append(_make_error("hyperliquid_funding", exc.code, exc.message))
            continue

        quotes.append(
            usd_rate_map.RateQuote(
                quote_id=f"hl_{name.lower()}_funding",
                category="PERP_CARRY",
                venue="hyperliquid",
                instrument=f"{name}-PERP",
                tenor_label="1h",
                funding_rate_per_period=funding_1h,
                funding_interval_h=1,
                exec_cost_apr_pct=Decimal("0.60"),
                available_liquidity_usd=avail_usd,
                ts_ms=quote_ts,
            )
        )
    return quotes, max_src_ts, rejections


def normalize_binance_funding_and_basis(
    premium_doc: Any,
    funding_info_doc: Any | None,
    *,
    receipt_ts_ms: int,
    symbols: Sequence[str] = DEFAULT_BINANCE_PERP_SYMBOLS,
    max_age_ms: int = usd_rate_map.DEFAULT_MAX_QUOTE_AGE_MS,
) -> tuple[list[usd_rate_map.RateQuote], int | None, list[dict[str, Any]]]:
    """Normalize Binance USD-M /fapi/v1/premiumIndex (+ fundingInfo intervals) into PERP_CARRY RateQuotes."""
    if not isinstance(premium_doc, list):
        raise RecorderDataError("BINANCE_BAD_SHAPE", "Binance premiumIndex response must be a list")

    interval_map: dict[str, int] = {}
    if funding_info_doc is not None:
        if not isinstance(funding_info_doc, list):
            raise RecorderDataError("BINANCE_FUNDING_INFO_BAD_SHAPE", "Binance fundingInfo must be a list")
        for row in funding_info_doc:
            if not isinstance(row, Mapping):
                continue
            sym = str(row.get("symbol") or "").strip().upper()
            iv = row.get("fundingIntervalHours")
            if sym and isinstance(iv, int) and not isinstance(iv, bool) and iv in usd_rate_map.SUPPORTED_FUNDING_INTERVALS_H:
                interval_map[sym] = iv

    want = {s.upper() for s in symbols}
    quotes: list[usd_rate_map.RateQuote] = []
    rejections: list[dict[str, Any]] = []
    max_src_ts: int | None = None

    for row in premium_doc:
        if not isinstance(row, Mapping):
            continue
        sym = str(row.get("symbol") or "").strip().upper()
        is_dated = "_" in sym and row.get("deliveryDate") is not None
        if sym not in want and not is_dated:
            continue
        try:
            src_ts = _parse_ts_ms(row.get("time"), field=f"binance.{sym}.time", unit="ms")
            src_ts = _validate_source_clock(src_ts, receipt_ts_ms, source=f"binance.{sym}", max_age_ms=max_age_ms)
            if src_ts is None:
                raise RecorderDataError("MISSING_SOURCE_CLOCK", f"binance.{sym} missing exchange time")
            if max_src_ts is None or src_ts > max_src_ts:
                max_src_ts = src_ts

            if is_dated:
                spot_px = _dec(row.get("indexPrice"), field=f"binance.{sym}.indexPrice", allow_zero=False)
                fut_px = _dec(row.get("markPrice"), field=f"binance.{sym}.markPrice", allow_zero=False)
                deliv_ms = _parse_ts_ms(row.get("deliveryDate"), field=f"binance.{sym}.deliveryDate", unit="ms")
                if deliv_ms is None or deliv_ms <= src_ts:
                    continue
                with localcontext(_CTX):
                    dte_days = (Decimal(deliv_ms - src_ts) / Decimal(_MS_PER_DAY)).quantize(_Q4, rounding=ROUND_HALF_EVEN)
                if dte_days <= _ZERO:
                    continue
                quotes.append(
                    usd_rate_map.RateQuote(
                        quote_id=_safe_ident(f"binance_{sym.lower()}_basis"),
                        category="PERP_CARRY",
                        venue="binance",
                        instrument=sym,
                        tenor_label=_tenor_label_from_dte(dte_days),
                        spot_price=spot_px,
                        futures_price=fut_px,
                        futures_dte_days=dte_days,
                        exec_cost_apr_pct=Decimal("0.65"),
                        available_liquidity_usd=Decimal("10000000"),
                        ts_ms=src_ts,
                    )
                )
            else:
                rate = _dec(row.get("lastFundingRate"), field=f"binance.{sym}.lastFundingRate", allow_zero=True, allow_negative=True)
                interval_h = interval_map.get(sym, 8)
                quotes.append(
                    usd_rate_map.RateQuote(
                        quote_id=_safe_ident(f"binance_{sym.lower()}_funding"),
                        category="PERP_CARRY",
                        venue="binance",
                        instrument=f"{sym}-PERP",
                        tenor_label=f"{interval_h}h",
                        funding_rate_per_period=rate,
                        funding_interval_h=interval_h,
                        exec_cost_apr_pct=Decimal("0.75"),
                        available_liquidity_usd=Decimal("25000000"),
                        ts_ms=src_ts,
                    )
                )
        except RecorderDataError as exc:
            if exc.code in {"NON_FINITE_NUMBER", "FUTURE_SOURCE_CLOCK"}:
                raise
            rejections.append(_make_error("binance_funding", exc.code, exc.message))
            continue

    return quotes, max_src_ts, rejections


def normalize_bybit_funding_and_basis(
    doc: Any,
    *,
    receipt_ts_ms: int,
    symbols: Sequence[str] = DEFAULT_BINANCE_PERP_SYMBOLS,
    max_age_ms: int = usd_rate_map.DEFAULT_MAX_QUOTE_AGE_MS,
) -> tuple[list[usd_rate_map.RateQuote], int | None, list[dict[str, Any]]]:
    """Normalize Bybit v5 public linear tickers into PERP_CARRY & dated basis RateQuotes (backup CEX feed)."""
    if not isinstance(doc, Mapping) or str(doc.get("retCode")) != "0":
        raise RecorderDataError("BYBIT_BAD_SHAPE", "Bybit linear tickers response missing retCode=0")
    result = doc.get("result")
    rows = result.get("list") if isinstance(result, Mapping) else None
    if not isinstance(rows, list):
        raise RecorderDataError("BYBIT_BAD_SHAPE", "Bybit linear tickers missing result.list[]")

    src_ts = _parse_ts_ms(doc.get("time"), field="bybit.time", unit="ms")
    src_ts = _validate_source_clock(src_ts, receipt_ts_ms, source="bybit", max_age_ms=max_age_ms)
    quote_ts = src_ts if src_ts is not None else receipt_ts_ms

    want = {s.upper() for s in symbols}
    quotes: list[usd_rate_map.RateQuote] = []
    rejections: list[dict[str, Any]] = []

    for row in rows:
        if not isinstance(row, Mapping):
            continue
        sym = str(row.get("symbol") or "").strip().upper()
        deliv_raw = str(row.get("deliveryTime") or "").strip()
        is_dated = "-" in sym and deliv_raw.isdigit() and int(deliv_raw) > 0 and sym.startswith(("BTCUSDT-", "ETHUSDT-"))
        if sym not in want and not is_dated:
            continue
        try:
            oi_raw = row.get("openInterestValue")
            oi_usd = (
                _dec(oi_raw, field=f"bybit.{sym}.openInterestValue", allow_zero=True)
                if oi_raw not in (None, "")
                else Decimal("10000000")
            )
            if is_dated:
                spot_px = _dec(row.get("indexPrice"), field=f"bybit.{sym}.indexPrice", allow_zero=False)
                fut_px = _dec(row.get("markPrice"), field=f"bybit.{sym}.markPrice", allow_zero=False)
                deliv_ms = _parse_ts_ms(int(deliv_raw), field=f"bybit.{sym}.deliveryTime", unit="ms")
                if deliv_ms is None or deliv_ms <= quote_ts:
                    continue
                with localcontext(_CTX):
                    dte_days = (Decimal(deliv_ms - quote_ts) / Decimal(_MS_PER_DAY)).quantize(_Q4, rounding=ROUND_HALF_EVEN)
                if dte_days <= _ZERO:
                    continue
                quotes.append(
                    usd_rate_map.RateQuote(
                        quote_id=_safe_ident(f"bybit_{sym.lower()}_basis"),
                        category="PERP_CARRY",
                        venue="bybit",
                        instrument=sym,
                        tenor_label=_tenor_label_from_dte(dte_days),
                        spot_price=spot_px,
                        futures_price=fut_px,
                        futures_dte_days=dte_days,
                        exec_cost_apr_pct=Decimal("0.65"),
                        available_liquidity_usd=max(Decimal("100000"), oi_usd),
                        ts_ms=quote_ts,
                    )
                )
            else:
                fr_raw = row.get("fundingRate")
                if fr_raw in (None, ""):
                    continue
                rate = _dec(fr_raw, field=f"bybit.{sym}.fundingRate", allow_zero=True, allow_negative=True)
                iv_raw = str(row.get("fundingIntervalHour") or "8").strip()
                interval_h = int(iv_raw) if iv_raw.isdigit() and int(iv_raw) in usd_rate_map.SUPPORTED_FUNDING_INTERVALS_H else 8
                quotes.append(
                    usd_rate_map.RateQuote(
                        quote_id=_safe_ident(f"bybit_{sym.lower()}_funding"),
                        category="PERP_CARRY",
                        venue="bybit",
                        instrument=f"{sym}-PERP",
                        tenor_label=f"{interval_h}h",
                        funding_rate_per_period=rate,
                        funding_interval_h=interval_h,
                        exec_cost_apr_pct=Decimal("0.75"),
                        available_liquidity_usd=max(Decimal("100000"), oi_usd),
                        ts_ms=quote_ts,
                    )
                )
        except RecorderDataError as exc:
            if exc.code in {"NON_FINITE_NUMBER", "FUTURE_SOURCE_CLOCK"}:
                raise
            rejections.append(_make_error("bybit_funding", exc.code, exc.message))
            continue

    return quotes, src_ts, rejections


def _normalize_tradfi_sofr(doc: Any, *, receipt_ts_ms: int, max_age_ms: int) -> tuple[usd_rate_map.RateQuote | None, int | None]:
    if not isinstance(doc, Mapping) or not isinstance(doc.get("refRates"), list) or not doc["refRates"]:
        raise RecorderDataError("SOFR_BAD_SHAPE", "NY Fed SOFR payload missing refRates[]")
    row = doc["refRates"][0]
    if not isinstance(row, Mapping):
        raise RecorderDataError("SOFR_BAD_SHAPE", "NY Fed SOFR entry must be mapping")
    pct = _dec(row.get("percentRate"), field="sofr.percentRate", allow_zero=True, allow_negative=False)
    src_ts = _parse_ts_ms(row.get("effectiveDate"), field="sofr.effectiveDate")
    if src_ts is not None and src_ts > receipt_ts_ms:
        raise RecorderDataError("FUTURE_SOURCE_CLOCK", "SOFR effectiveDate is in the future")
    quote_ts = src_ts if (src_ts is not None and receipt_ts_ms - src_ts <= max_age_ms) else receipt_ts_ms
    return (
        usd_rate_map.RateQuote(
            quote_id="sofr_on",
            category="TRADFI_BENCHMARK",
            venue="ny_fed",
            instrument="SOFR",
            tenor_label="overnight",
            lend_apr_pct=pct,
            available_liquidity_usd=Decimal("50000000"),
            ts_ms=quote_ts,
        ),
        src_ts,
    )


def _normalize_tradfi_tbill(
    doc: Any,
    *,
    receipt_ts_ms: int,
    max_age_ms: int,
    max_source_age_ms: int = _MAX_TBILL_SOURCE_AGE_MS,
) -> tuple[usd_rate_map.RateQuote | None, int | None]:
    if not isinstance(doc, Mapping) or not isinstance(doc.get("data"), list) or not doc["data"]:
        raise RecorderDataError("TBILL_BAD_SHAPE", "Treasury payload missing data[]")
    bill_candidates: list[tuple[int, int, Mapping[str, Any], int | None]] = []
    saw_mapping = False
    for row in doc["data"]:
        if not isinstance(row, Mapping):
            continue
        saw_mapping = True
        desc = str(row.get("security_desc") or "").strip().lower()
        if "bill" not in desc:
            continue
        row_ts = _parse_ts_ms(row.get("record_date"), field="tbill.record_date")
        if row_ts is not None and row_ts > receipt_ts_ms:
            raise RecorderDataError("FUTURE_SOURCE_CLOCK", "Treasury record_date is in the future")
        is_exact = 1 if desc == "treasury bills" else 0
        bill_candidates.append((row_ts if row_ts is not None else -1, is_exact, row, row_ts))
    if not saw_mapping:
        raise RecorderDataError("TBILL_BAD_SHAPE", "Treasury data rows must be mappings")
    if not bill_candidates:
        raise RecorderDataError("TBILL_MISSING_ROW", "Treasury payload contains no Treasury Bills row")
    _, _, chosen, src_ts = max(bill_candidates, key=lambda item: (item[0], item[1]))
    pct = _dec(chosen.get("avg_interest_rate_amt"), field="tbill.avg_interest_rate_amt", allow_zero=True)
    if src_ts is None:
        raise RecorderDataError("TBILL_MISSING_RECORD_DATE", "Treasury Bills row missing record_date")
    age_ms = receipt_ts_ms - src_ts
    if age_ms > max_source_age_ms:
        age_days = age_ms // _MS_PER_DAY
        max_days = max_source_age_ms // _MS_PER_DAY
        raise RecorderDataError(
            "STALE_TBILL_RECORD_DATE",
            f"Treasury Bills record_date is {age_days} days old (exceeds {max_days}d freshness limit)",
        )
    quote_ts = src_ts if age_ms <= max_age_ms else receipt_ts_ms
    return (
        usd_rate_map.RateQuote(
            quote_id="tbill_3m",
            category="TRADFI_BENCHMARK",
            venue="us_treasury",
            instrument="TBILL_3M",
            tenor_label="3m",
            lend_apr_pct=pct,
            is_tbill_benchmark=True,
            available_liquidity_usd=Decimal("50000000"),
            ts_ms=quote_ts,
        ),
        src_ts,
    )


def record_usd_rate_map(
    *,
    transport: TransportFn = default_public_transport,
    clock: ClockFn = wall_clock_ms,
    out_dir: Path | str | None = Path("state/paper"),
    data_dir: Path | str | None = Path("data/recorders"),
    timeout_s: float = DEFAULT_TIMEOUT_S,
    max_age_ms: int = usd_rate_map.DEFAULT_MAX_QUOTE_AGE_MS,
    dry_run: bool = False,
    include_tradfi_benchmarks: bool = True,
    extra_box_quotes: Sequence[usd_rate_map.BoxSpreadQuote] = (),
    extra_rate_quotes: Sequence[usd_rate_map.RateQuote] = (),
) -> dict[str, Any]:
    """R1 Hourly USD Rate Map Recorder: Deribit linear boxes + DeFiLlama yields + HL/Binance funding."""
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    notes: list[str] = []
    skipped_counts: dict[str, int] = {}
    source_clocks: dict[str, dict[str, Any]] = {}
    box_quotes: list[usd_rate_map.BoxSpreadQuote] = list(extra_box_quotes)
    rate_quotes: list[usd_rate_map.RateQuote] = list(extra_rate_quotes)
    required_ok: dict[str, bool] = {
        "deribit_linear_options": False,
        "defillama_yields": False,
        "hyperliquid_funding": False,
        "binance_funding": False,
    }
    receipts: list[int] = []

    # 1. Deribit public linear USDC BTC/ETH options -> European box spreads
    try:
        doc, rcpt = _fetch_public_json(
            transport,
            DERIBIT_BOOK_SUMMARY_URL,
            {"currency": "USDC", "kind": "option"},
            timeout_s,
            clock,
            source="deribit_linear_options",
        )
        receipts.append(rcpt)
        deribit_stats: dict[str, Any] = {}
        boxes, src_ts, rej = normalize_deribit_linear_boxes(
            doc, receipt_ts_ms=rcpt, max_age_ms=max_age_ms, stats=deribit_stats
        )
        errors.extend(rej)
        if deribit_stats.get("skipped_non_target_count"):
            skipped_counts["deribit_non_target_linear_usdc"] = int(deribit_stats["skipped_non_target_count"])
            notes.append(f"deribit_non_target_linear_usdc_skipped:{deribit_stats['skipped_non_target_count']}")
        if deribit_stats.get("skipped_unquoted_count"):
            skipped_counts["deribit_unquoted_legs"] = int(deribit_stats["skipped_unquoted_count"])
            notes.append(f"deribit_unquoted_legs_skipped:{deribit_stats['skipped_unquoted_count']}")
        if deribit_stats.get("skipped_short_dte_count"):
            skipped_counts["deribit_short_dte_boxes"] = int(deribit_stats["skipped_short_dte_count"])
            notes.append(f"deribit_short_dte_boxes_skipped:{deribit_stats['skipped_short_dte_count']}")
        if deribit_stats.get("warnings"):
            skipped_counts["deribit_non_linear_skipped"] = int(deribit_stats.get("skipped_non_linear_count", 0))
            warnings.extend(deribit_stats["warnings"])
            notes.append(f"deribit_non_linear_skipped:{deribit_stats.get('skipped_non_linear_count', 0)}")
        source_clocks["deribit_linear_options"] = _clock_entry(
            src_ts, rcpt, clock_domain="source_event" if src_ts is not None else "receipt_only_untimestamped"
        )
        if not boxes:
            errors.append(
                _make_error(
                    "deribit_linear_options",
                    "PARTIAL_NO_VALID_BOX",
                    "Deribit response yielded zero valid 4-leg linear European USDC box spreads",
                    url=DERIBIT_BOOK_SUMMARY_URL,
                )
            )
        else:
            box_quotes.extend(boxes)
            required_ok["deribit_linear_options"] = True
    except RecorderError as exc:
        errors.append(_make_error("deribit_linear_options", exc.code, exc.message, url=DERIBIT_BOOK_SUMMARY_URL))

    # 2. DeFiLlama Yields (Aave V3, Morpho, Kamino USDC + Ethena sUSDe)
    try:
        doc, rcpt = _fetch_public_json(
            transport, DEFILLAMA_YIELDS_URL, None, timeout_s, clock, source="defillama_yields"
        )
        receipts.append(rcpt)
        defi_quotes, src_ts, rej = normalize_defillama_yields(doc, receipt_ts_ms=rcpt, max_age_ms=max_age_ms)
        errors.extend(rej)
        source_clocks["defillama_yields"] = _clock_entry(
            src_ts, rcpt, clock_domain="source_event" if src_ts is not None else "receipt_only_untimestamped"
        )
        if not defi_quotes:
            errors.append(
                _make_error(
                    "defillama_yields",
                    "PARTIAL_NO_DEFI_POOLS",
                    "DeFiLlama yields returned zero matching Aave/Morpho/Kamino/sUSDe pools",
                    url=DEFILLAMA_YIELDS_URL,
                )
            )
        else:
            rate_quotes.extend(defi_quotes)
            required_ok["defillama_yields"] = True
    except RecorderError as exc:
        errors.append(_make_error("defillama_yields", exc.code, exc.message, url=DEFILLAMA_YIELDS_URL))

    # 3. Hyperliquid public hourly funding
    try:
        doc, rcpt = _fetch_public_json(
            transport,
            HL_INFO_URL,
            {"type": "metaAndAssetCtxs"},
            timeout_s,
            clock,
            source="hyperliquid_funding",
        )
        receipts.append(rcpt)
        hl_quotes, src_ts, rej = normalize_hyperliquid_funding(doc, receipt_ts_ms=rcpt, max_age_ms=max_age_ms)
        errors.extend(rej)
        source_clocks["hyperliquid_funding"] = _clock_entry(
            src_ts, rcpt, clock_domain="source_event" if src_ts is not None else "receipt_only_untimestamped"
        )
        if not hl_quotes:
            errors.append(
                _make_error(
                    "hyperliquid_funding",
                    "PARTIAL_NO_HL_QUOTES",
                    "Hyperliquid metaAndAssetCtxs yielded zero target perp funding quotes",
                    url=HL_INFO_URL,
                )
            )
        else:
            rate_quotes.extend(hl_quotes)
            required_ok["hyperliquid_funding"] = True
    except RecorderError as exc:
        errors.append(_make_error("hyperliquid_funding", exc.code, exc.message, url=HL_INFO_URL))

    # 4. Binance public funding & quarterly basis (with Bybit v5 linear backup ONLY on network/HTTP reachability failure)
    try:
        prem_doc, rcpt = _fetch_public_json(
            transport, BINANCE_PREMIUM_INDEX_URL, None, timeout_s, clock, source="binance_funding"
        )
        receipts.append(rcpt)
        info_doc = None
        try:
            info_doc, _ = _fetch_public_json(
                transport, BINANCE_FUNDING_INFO_URL, None, timeout_s, clock, source="binance_funding_info"
            )
        except (RecorderSecurityError, RecorderDataError):
            raise
        except RecorderError:
            notes.append("binance_funding_info_fallback_default_8h")
        bn_quotes, src_ts, rej = normalize_binance_funding_and_basis(
            prem_doc, info_doc, receipt_ts_ms=rcpt, max_age_ms=max_age_ms
        )
        errors.extend(rej)
        source_clocks["binance_funding"] = _clock_entry(
            src_ts, rcpt, clock_domain="source_event" if src_ts is not None else "receipt_only_untimestamped"
        )
        if not bn_quotes:
            errors.append(
                _make_error(
                    "binance_funding",
                    "PARTIAL_NO_BINANCE_QUOTES",
                    "Binance premiumIndex yielded zero valid perp/basis quotes",
                    url=BINANCE_PREMIUM_INDEX_URL,
                )
            )
        else:
            rate_quotes.extend(bn_quotes)
            required_ok["binance_funding"] = True
    except (RecorderSecurityError, RecorderDataError) as exc:
        errors.append(_make_error("binance_funding", exc.code, exc.message, url=BINANCE_PREMIUM_INDEX_URL))
    except RecorderError as exc:
        bybit_ok = False
        try:
            bybit_doc, by_rcpt = _fetch_public_json(
                transport,
                BYBIT_LINEAR_TICKERS_URL,
                {"category": "linear"},
                timeout_s,
                clock,
                source="bybit_funding",
            )
            receipts.append(by_rcpt)
            by_quotes, by_src_ts, by_rej = normalize_bybit_funding_and_basis(
                bybit_doc, receipt_ts_ms=by_rcpt, max_age_ms=max_age_ms
            )
            errors.extend(by_rej)
            source_clocks["bybit_funding"] = _clock_entry(
                by_src_ts,
                by_rcpt,
                clock_domain="source_event" if by_src_ts is not None else "receipt_only_untimestamped",
            )
            if by_quotes:
                rate_quotes.extend(by_quotes)
                required_ok["binance_funding"] = True
                bybit_ok = True
                warnings.append(
                    _make_error("binance_funding", exc.code, exc.message, url=BINANCE_PREMIUM_INDEX_URL)
                )
                notes.append("binance_funding_unavailable_bybit_fallback")
        except (RecorderSecurityError, RecorderDataError) as by_exc:
            errors.append(_make_error("bybit_funding", by_exc.code, by_exc.message, url=BYBIT_LINEAR_TICKERS_URL))
        except RecorderError:
            pass
        if not bybit_ok:
            errors.append(_make_error("binance_funding", exc.code, exc.message, url=BINANCE_PREMIUM_INDEX_URL))

    # 5. Optional TradFi benchmarks (SOFR + 3M T-bill); corrupt payload degrades, unavailable notes gracefully
    tradfi_corrupt = False
    if include_tradfi_benchmarks:
        for src_name, url, req_params, norm_fn in (
            ("nyfed_sofr", NYFED_SOFR_URL, None, _normalize_tradfi_sofr),
            ("us_treasury_tbill", TREASURY_RATES_URL, TREASURY_RATES_PARAMS, _normalize_tradfi_tbill),
        ):
            try:
                doc, rcpt = _fetch_public_json(transport, url, req_params, timeout_s, clock, source=src_name)
                receipts.append(rcpt)
                q, src_ts = norm_fn(doc, receipt_ts_ms=rcpt, max_age_ms=max_age_ms)
                source_clocks[src_name] = _clock_entry(
                    src_ts, rcpt, clock_domain="source_event" if src_ts is not None else "receipt_only_untimestamped"
                )
                if q is not None:
                    rate_quotes.append(q)
            except (RecorderSecurityError, RecorderDataError) as exc:
                tradfi_corrupt = True
                errors.append(_make_error(src_name, exc.code, exc.message, url=url))
            except RecorderError:
                notes.append(f"{src_name}_unavailable")

    recorded_at_ms = _validate_clock_ms(clock(), "r1.recorded_at_ms")
    receipt_ts_ms = max(receipts) if receipts else recorded_at_ms
    observed_src_clocks = [
        entry["source_clock_ms"]
        for entry in source_clocks.values()
        if entry.get("source_clock_ms") is not None
    ]
    source_clock_ms = max(observed_src_clocks) if observed_src_clocks else None

    snapshot: dict[str, Any] | None = None
    all_required_ok = all(required_ok.values()) and not tradfi_corrupt
    if all_required_ok:
        try:
            built = usd_rate_map.build_usd_rate_map(
                now_ms=receipt_ts_ms,
                box_quotes=box_quotes,
                rate_quotes=rate_quotes,
                max_age_ms=max_age_ms,
            )
            if (
                usd_rate_map.verify_usd_rate_map_snapshot(built)
                and built["summary"]["valid_box_count"] >= 1
                and built["summary"]["valid_rate_count"] >= 1
            ):
                snapshot = built
            else:
                errors.append(
                    _make_error(
                        "usd_rate_map",
                        "SNAPSHOT_VERIFICATION_FAILED",
                        "Built usd_rate_map snapshot failed verification or had zero valid quotes",
                    )
                )
        except Exception as exc:
            errors.append(_make_error("usd_rate_map", "ENGINE_BUILD_ERROR", str(exc)))

    status = "OK" if snapshot is not None else "DEGRADED"
    manifest = build_record_manifest(
        recorder=RECORDER_CANONICAL_NAMES["r1"],
        status=status,
        data_contract=usd_rate_map.SCHEMA,
        recorded_at_ms=recorded_at_ms,
        receipt_ts_ms=receipt_ts_ms,
        source_clock_ms=source_clock_ms,
        source_clocks_by_feed=source_clocks,
        snapshot=snapshot,
        errors=errors,
        notes=notes,
    )
    snap_path = (Path(out_dir) / RECORDER_SNAPSHOT_FILES["r1"]) if out_dir is not None else None
    jsonl_path = (Path(data_dir) / RECORDER_JSONL_FILES["r1"]) if data_dir is not None else None
    action, jsonl_written = _persist_recorder_outputs(
        status=status,
        snapshot=snapshot,
        manifest=manifest,
        snapshot_path=snap_path,
        jsonl_path=jsonl_path,
        dry_run=dry_run,
    )
    return {
        "recorder_id": "r1",
        "recorder": RECORDER_CANONICAL_NAMES["r1"],
        "status": status,
        "valid": status == "OK",
        "action": action,
        "jsonl_appended": jsonl_written,
        "snapshot_path": snap_path.as_posix() if snap_path is not None else None,
        "jsonl_path": jsonl_path.as_posix() if jsonl_path is not None else None,
        "data_contract": usd_rate_map.SCHEMA,
        "data_contract_sha256": manifest["data_contract_sha256"],
        "snapshot_sha256": manifest["snapshot_sha256"],
        "recorded_at_ms": recorded_at_ms,
        "receipt_ts_ms": receipt_ts_ms,
        "source_clock_ms": source_clock_ms,
        "clock_skew_ms": manifest["clock_skew_ms"],
        "source_clocks_by_feed": source_clocks,
        "required_sources_ok": required_ok,
        "snapshot": snapshot,
        "manifest": manifest,
        "errors": errors,
        "warnings": warnings,
        "skipped_counts": skipped_counts,
        "notes": notes,
    }


# --------------------------------------------------------------------------- I2: Weather Markets & Ensemble Recorder
def _parse_bucket_row(
    row: Mapping[str, Any],
    *,
    venue: str,
    receipt_ts_ms: int,
    max_quote_age_ms: int,
) -> tuple[weather_markets.WeatherBucketQuote, int]:
    bid = _safe_ident(row.get("bucket_id") or row.get("ticker") or row.get("id"))
    lo_raw = row.get("lower_bound") if "lower_bound" in row else row.get("floor_strike")
    hi_raw = row.get("upper_bound") if "upper_bound" in row else row.get("cap_strike")
    lo = None if lo_raw is None else _dec(lo_raw, field=f"{bid}.lower_bound", allow_zero=True, allow_negative=True)
    hi = None if hi_raw is None else _dec(hi_raw, field=f"{bid}.upper_bound", allow_zero=True, allow_negative=True)

    yes_raw = row.get("yes_ask") if row.get("yes_ask") is not None else row.get("bestAsk")
    no_raw = row.get("no_ask") if row.get("no_ask") is not None else row.get("noBestAsk")
    yes_ask = _dec(yes_raw, field=f"{bid}.yes_ask", allow_zero=False)
    no_ask = _dec(no_raw, field=f"{bid}.no_ask", allow_zero=False)

    # Kalshi public markets frequently quote integer cents (1..99)
    price_unit = str(row.get("price_unit") or "").strip().lower()
    if price_unit == "cents" or (venue == "kalshi" and (yes_ask >= _ONE or no_ask >= _ONE)):
        with localcontext(_CTX):
            yes_ask = (yes_ask / _HUNDRED).quantize(_Q4, rounding=ROUND_HALF_EVEN)
            no_ask = (no_ask / _HUNDRED).quantize(_Q4, rounding=ROUND_HALF_EVEN)

    if yes_ask <= _ZERO or yes_ask >= _ONE or no_ask <= _ZERO or no_ask >= _ONE:
        raise RecorderDataError("INVALID_BUCKET_PRICE", f"{bid} yes_ask/no_ask must lie in (0, 1)")

    yes_liq = _dec(
        row.get("yes_liquidity_usd")
        if row.get("yes_liquidity_usd") is not None
        else (row.get("liquidity_dollars") if row.get("liquidity_dollars") is not None else row.get("liquidityNum", Decimal("0"))),
        field=f"{bid}.yes_liquidity_usd",
        allow_zero=True,
    )
    no_liq = _dec(
        row.get("no_liquidity_usd") if row.get("no_liquidity_usd") is not None else yes_liq,
        field=f"{bid}.no_liquidity_usd",
        allow_zero=True,
    )
    default_fee = Decimal("0.01") if venue == "polymarket" else Decimal("0.02")
    yes_fee = _dec(row.get("yes_fee", default_fee), field=f"{bid}.yes_fee", allow_zero=True)
    no_fee = _dec(row.get("no_fee", default_fee), field=f"{bid}.no_fee", allow_zero=True)

    qts_raw = (
        row.get("quote_ts_ms")
        if row.get("quote_ts_ms") is not None
        else (row.get("updatedAt") or row.get("last_updated_ts"))
    )
    qts = _parse_ts_ms(qts_raw, field=f"{bid}.quote_ts_ms")
    if qts is None:
        raise RecorderDataError("MISSING_QUOTE_CLOCK", f"{bid} missing source quote_ts_ms")
    qts = _validate_source_clock(qts, receipt_ts_ms, source=f"{venue}.{bid}", max_age_ms=max_quote_age_ms)
    assert qts is not None

    return (
        weather_markets.WeatherBucketQuote(
            bucket_id=bid,
            venue=venue,
            lower_bound=lo,
            upper_bound=hi,
            yes_ask=yes_ask,
            no_ask=no_ask,
            yes_liquidity_usd=yes_liq,
            no_liquidity_usd=no_liq,
            yes_fee=yes_fee,
            no_fee=no_fee,
            quote_ts_ms=qts,
        ),
        qts,
    )


_HALF = Decimal("0.5")
_CONSERVATIVE_EMPTY_ASK = Decimal("0.9999")
_PM_BUCKET_LE_RE = re.compile(
    r"^(?P<hi>-?\d+)\s*(?:°\s*[FC])?\s*or\s+(?:below|lower|less|under)$",
    re.IGNORECASE,
)
_PM_BUCKET_LT_RE = re.compile(
    r"^(?:below|under|less\s+than|<)\s*(?P<hi>-?\d+)\s*(?:°\s*[FC])?$",
    re.IGNORECASE,
)
_PM_BUCKET_GE_RE = re.compile(
    r"^(?P<lo>-?\d+)\s*(?:°\s*[FC])?\s*or\s+(?:higher|above|more|over)$",
    re.IGNORECASE,
)
_PM_BUCKET_GT_RE = re.compile(
    r"^(?:above|over|greater\s+than|>)\s*(?P<lo>-?\d+)\s*(?:°\s*[FC])?$",
    re.IGNORECASE,
)
_PM_BUCKET_RANGE_RE = re.compile(
    r"^(?P<lo>-?\d+)\s*(?:-|–|to)\s*(?P<hi>-?\d+)\s*(?:°\s*[FC])?$",
    re.IGNORECASE,
)
_PM_BUCKET_EXACT_RE = re.compile(
    r"^(?P<val>-?\d+)\s*°\s*[FC]$",
    re.IGNORECASE,
)


def _parse_polymarket_temp_bucket_bounds(label: str) -> tuple[Decimal | None, Decimal | None] | None:
    """Parse Polymarket daily temperature bucket label into half-degree continuous [lo, hi) bounds."""
    text = str(label or "").strip()
    if not text:
        return None
    m = _PM_BUCKET_LE_RE.fullmatch(text)
    if m is not None:
        return None, Decimal(m.group("hi")) + _HALF
    m = _PM_BUCKET_LT_RE.fullmatch(text)
    if m is not None:
        return None, Decimal(m.group("hi")) - _HALF
    m = _PM_BUCKET_GE_RE.fullmatch(text)
    if m is not None:
        return Decimal(m.group("lo")) - _HALF, None
    m = _PM_BUCKET_GT_RE.fullmatch(text)
    if m is not None:
        return Decimal(m.group("lo")) + _HALF, None
    m = _PM_BUCKET_RANGE_RE.fullmatch(text)
    if m is not None:
        lo_i = Decimal(m.group("lo"))
        hi_i = Decimal(m.group("hi"))
        if lo_i <= hi_i:
            return lo_i - _HALF, hi_i + _HALF
        return None
    m = _PM_BUCKET_EXACT_RE.fullmatch(text)
    if m is not None:
        v = Decimal(m.group("val"))
        return v - _HALF, v + _HALF
    return None


def _parse_polymarket_temp_event_meta(
    event: Mapping[str, Any],
    *,
    city_map: Mapping[str, tuple[str, str]],
) -> tuple[str, str, str] | None:
    """Extract (station_id, metric, target_date_utc) from a Polymarket daily temperature event, or None."""
    slug = str(event.get("slug") or "").strip().lower()
    title = str(event.get("title") or "").strip()
    city_raw = ""
    mon_raw = ""
    day_raw = ""
    yr_raw = ""

    ms = _PM_TEMP_EVENT_SLUG_RE.fullmatch(slug)
    if ms is not None:
        city_raw = ms.group("city").lower()
        mon_raw = ms.group("mon").lower()
        day_raw = ms.group("day")
        yr_raw = ms.group("yr") or ""
    else:
        mt = _PM_TEMP_EVENT_TITLE_RE.fullmatch(title)
        if mt is None:
            return None
        city_raw = mt.group("city").strip().lower()
        mon_raw = mt.group("mon").strip().lower()
        day_raw = mt.group("day")

    station_info = city_map.get(city_raw) or city_map.get(city_raw.replace(" ", "-"))
    if station_info is None:
        return None
    month_num = _FULL_MONTHS.get(mon_raw)
    if month_num is None:
        return None
    if not yr_raw:
        end_str = str(event.get("endDate") or "")
        if len(end_str) >= 4 and end_str[:4].isdigit():
            yr_raw = end_str[:4]
        else:
            return None
    try:
        dt = datetime(int(yr_raw), month_num, int(day_raw), tzinfo=timezone.utc)
    except ValueError:
        return None
    station_id, default_metric = station_info
    return station_id, default_metric, dt.strftime("%Y-%m-%d")


def _safe_live_open_unit_ask(value: Any, *, field: str) -> Decimal:
    """Parse a live venue ask price strictly; map empty-book 0 or 1 to conservative 0.9999 (zero fake edge)."""
    px = _dec(value, field=field, allow_zero=True, allow_negative=False)
    if px <= _ZERO or px >= _ONE:
        return _CONSERVATIVE_EMPTY_ASK
    return px


def _parse_live_polymarket_temp_event(
    event: Mapping[str, Any],
    *,
    station_id: str,
    metric: str,
    target_date: str,
    receipt_ts_ms: int,
    max_quote_age_ms: int,
) -> tuple[weather_markets.WeatherMarketSpec | None, int | None]:
    """Normalize a live Polymarket Gamma daily temperature event into a contiguous WeatherMarketSpec."""
    if event.get("closed") is True:
        return None, None
    child_markets = event.get("markets")
    if not isinstance(child_markets, list) or len(child_markets) < 2:
        return None, None

    settle_raw = event.get("endDate") or child_markets[0].get("endDate")
    settle_ts = _parse_ts_ms(settle_raw, field=f"pm.{station_id}.endDate")
    if settle_ts is None or settle_ts <= receipt_ts_ms:
        return None, None

    parsed_buckets: list[weather_markets.WeatherBucketQuote] = []
    max_src_ts: int | None = None
    for row in child_markets:
        if not isinstance(row, Mapping):
            continue
        if row.get("closed") is True:
            return None, None
        label = str(row.get("groupItemTitle") or row.get("question") or "").strip()
        bounds = _parse_polymarket_temp_bucket_bounds(label)
        if bounds is None:
            return None, None
        lo, hi = bounds

        out_yes: Decimal | None = None
        out_no: Decimal | None = None
        op_raw = row.get("outcomePrices")
        if op_raw is not None:
            op_list = decode_json_strict(op_raw) if isinstance(op_raw, str) else op_raw
            if isinstance(op_list, list) and len(op_list) >= 2:
                out_yes = _dec(op_list[0], field=f"pm.{station_id}.outcomePrices[0]", allow_zero=True)
                out_no = _dec(op_list[1], field=f"pm.{station_id}.outcomePrices[1]", allow_zero=True)

        best_ask_raw = row.get("bestAsk")
        best_bid_raw = row.get("bestBid")
        if best_ask_raw is not None:
            yes_ask = _safe_live_open_unit_ask(best_ask_raw, field=f"pm.{station_id}.bestAsk")
        elif out_yes is not None and _ZERO < out_yes < _ONE:
            yes_ask = out_yes
        else:
            yes_ask = _CONSERVATIVE_EMPTY_ASK

        if best_bid_raw is not None:
            best_bid = _dec(best_bid_raw, field=f"pm.{station_id}.bestBid", allow_zero=True)
            if _ZERO < best_bid < _ONE:
                with localcontext(_CTX):
                    no_ask = (_ONE - best_bid).quantize(_Q4, rounding=ROUND_HALF_EVEN)
                if no_ask <= _ZERO or no_ask >= _ONE:
                    no_ask = _CONSERVATIVE_EMPTY_ASK
            elif out_no is not None and _ZERO < out_no < _ONE:
                no_ask = out_no
            else:
                no_ask = _CONSERVATIVE_EMPTY_ASK
        elif out_no is not None and _ZERO < out_no < _ONE:
            no_ask = out_no
        else:
            no_ask = _CONSERVATIVE_EMPTY_ASK

        liq_raw = row.get("liquidityNum") if row.get("liquidityNum") is not None else row.get("liquidity", _ZERO)
        yes_liq = _dec(liq_raw, field=f"pm.{station_id}.liquidityNum", allow_zero=True)
        bid_id = _safe_ident(str(row.get("id") or label))

        upd_raw = row.get("updatedAt") or event.get("updatedAt")
        src_ts = _parse_ts_ms(upd_raw, field=f"pm.{bid_id}.updatedAt")
        if src_ts is not None:
            src_ts = _validate_source_clock(
                src_ts,
                receipt_ts_ms,
                source=f"polymarket.{bid_id}",
                max_age_ms=_LIVE_GAMMA_MAX_METADATA_AGE_MS,
            )
            if max_src_ts is None or src_ts > max_src_ts:
                max_src_ts = src_ts
        quote_ts = (
            src_ts
            if (src_ts is not None and receipt_ts_ms - src_ts <= max_quote_age_ms)
            else receipt_ts_ms
        )

        parsed_buckets.append(
            weather_markets.WeatherBucketQuote(
                bucket_id=bid_id,
                venue="polymarket",
                lower_bound=lo,
                upper_bound=hi,
                yes_ask=yes_ask,
                no_ask=no_ask,
                yes_liquidity_usd=yes_liq,
                no_liquidity_usd=yes_liq,
                yes_fee=Decimal("0.01"),
                no_fee=Decimal("0.01"),
                quote_ts_ms=quote_ts,
            )
        )

    if len(parsed_buckets) < 2:
        return None, max_src_ts
    try:
        ordered = weather_markets._validate_partition(parsed_buckets)
    except weather_markets.WeatherMarketValidationError:
        return None, max_src_ts

    mid = _safe_ident(f"pm_{station_id.lower()}_{metric.lower()}_{target_date.replace('-', '')}")
    return (
        weather_markets.WeatherMarketSpec(
            market_id=mid,
            station_id=station_id,
            metric=metric,
            venue="polymarket",
            target_date_utc=target_date,
            settlement_ts_ms=settle_ts,
            buckets=tuple(ordered),
        ),
        max_src_ts,
    )


def _parse_open_meteo_daily_key(key: str) -> tuple[str, int] | None:
    """Parse Open-Meteo daily ensemble key across legacy (<model>_memberXX) and live (memberXX_<model> / control) formats."""
    k = str(key)
    if k == "time" or not k.startswith(("temperature_2m_max", "temperature_2m_min")):
        return None

    def _canon(tag: str) -> str:
        t = (tag or "gfs_seamless").lower()
        if "ecmwf" in t:
            return "ECMWF_ENS"
        if "gfs" in t or "gefs" in t or "noaa" in t:
            return "NOAA_GFS"
        return t.upper()

    m_live = _OPEN_METEO_LIVE_MEMBER_KEY_RE.fullmatch(k)
    if m_live is not None:
        return _canon(m_live.group("model") or "gfs_seamless"), int(m_live.group("idx"))

    m_legacy = _OPEN_METEO_MEMBER_KEY_RE.fullmatch(k)
    if m_legacy is not None:
        return _canon(m_legacy.group("model") or "gfs_seamless"), int(m_legacy.group("idx"))

    m_ctrl = _OPEN_METEO_CONTROL_KEY_RE.fullmatch(k)
    if m_ctrl is not None:
        raw_tag = m_ctrl.group("model").lower()
        if any(tok in raw_tag for tok in ("ecmwf", "gefs", "gfs", "noaa", "icon", "gem")):
            return _canon(raw_tag), 0

    return None


def normalize_weather_venue_markets(
    doc: Any,
    *,
    venue: str,
    receipt_ts_ms: int,
    max_quote_age_ms: int,
    stations: Sequence[Mapping[str, Any]] = DEFAULT_WEATHER_STATIONS,
    stats: dict[str, Any] | None = None,
) -> tuple[list[weather_markets.WeatherMarketSpec], int | None]:
    """Normalize Polymarket or Kalshi weather bucket quotes into WeatherMarketSpec objects."""
    if isinstance(doc, Mapping) and isinstance(doc.get("markets"), list):
        raw_markets = doc["markets"]
    elif isinstance(doc, list):
        raw_markets = doc
    else:
        raise RecorderDataError(f"{venue.upper()}_BAD_SHAPE", f"{venue} weather markets payload must be list or {{markets:[]}}")

    series_map: dict[str, tuple[str, str]] = dict(_KALSHI_SERIES_STATION_MAP)
    city_map: dict[str, tuple[str, str]] = dict(_PM_CITY_STATION_MAP)
    for st in stations:
        if not isinstance(st, Mapping):
            continue
        st_id = str(st.get("station_id") or "").strip().upper()
        met = str(st.get("metric") or "TMAX_F").strip().upper()
        if not st_id:
            continue
        kser = str(st.get("kalshi_series") or "").strip().upper()
        if kser:
            series_map[kser] = (st_id, met)
        for ckey in (st.get("polymarket_slug_city"), st.get("city")):
            if isinstance(ckey, str) and ckey.strip():
                c_norm = ckey.strip().lower()
                city_map[c_norm] = (st_id, met)
                city_map[c_norm.replace(" ", "-")] = (st_id, met)

    specs: list[weather_markets.WeatherMarketSpec] = []
    max_quote_ts: int | None = None
    skipped_non_weather = 0
    kalshi_groups: dict[str, dict[str, Any]] = {}

    for raw in raw_markets:
        if not isinstance(raw, Mapping):
            raise RecorderDataError("MALFORMED_MARKET", f"{venue} market entry must be mapping")

        # 1. Structured APEX / pre-grouped weather market format (strict fail-closed)
        has_structured_fields = (
            "buckets" in raw
            or "station_id" in raw
            or "target_date_utc" in raw
            or "settlement_ts_ms" in raw
        )
        if has_structured_fields:
            mid = _safe_ident(raw.get("market_id") or raw.get("event_ticker") or raw.get("id"))
            station = str(raw.get("station_id") or "").strip().upper()
            metric = str(raw.get("metric") or "TMAX_F").strip().upper()
            target_date = str(raw.get("target_date_utc") or "").strip()
            if not station or not _DATE_RE.match(target_date):
                raise RecorderDataError("MALFORMED_MARKET", f"{venue} market {mid} missing station_id or YYYY-MM-DD target_date_utc")
            settle_raw = raw.get("settlement_ts_ms") if raw.get("settlement_ts_ms") is not None else raw.get("close_time")
            settle_ts = _parse_ts_ms(settle_raw, field=f"{mid}.settlement_ts_ms")
            if settle_ts is None:
                raise RecorderDataError("MISSING_SETTLEMENT_TS", f"{venue} market {mid} missing settlement_ts_ms")
            raw_buckets = raw.get("buckets")
            if not isinstance(raw_buckets, list) or len(raw_buckets) < 2:
                raise RecorderDataError("PARTIAL_WEATHER_BUCKETS", f"{venue} market {mid} requires >= 2 buckets")

            parsed_buckets: list[weather_markets.WeatherBucketQuote] = []
            for b_row in raw_buckets:
                if not isinstance(b_row, Mapping):
                    raise RecorderDataError("MALFORMED_BUCKET", f"{venue} market {mid} bucket must be mapping")
                bq, qts = _parse_bucket_row(
                    b_row,
                    venue=venue,
                    receipt_ts_ms=receipt_ts_ms,
                    max_quote_age_ms=max_quote_age_ms,
                )
                parsed_buckets.append(bq)
                if max_quote_ts is None or qts > max_quote_ts:
                    max_quote_ts = qts

            specs.append(
                weather_markets.WeatherMarketSpec(
                    market_id=mid,
                    station_id=station,
                    metric=metric,
                    venue=venue,
                    target_date_utc=target_date,
                    settlement_ts_ms=settle_ts,
                    buckets=tuple(parsed_buckets),
                )
            )
            continue

        # 2. Live Polymarket Gamma Event object (event with nested child markets[])
        if venue == "polymarket" and isinstance(raw.get("markets"), list):
            meta = _parse_polymarket_temp_event_meta(raw, city_map=city_map)
            if meta is None:
                skipped_non_weather += 1
                continue
            st_id, met, tdate = meta
            spec, ev_ts = _parse_live_polymarket_temp_event(
                raw,
                station_id=st_id,
                metric=met,
                target_date=tdate,
                receipt_ts_ms=receipt_ts_ms,
                max_quote_age_ms=max_quote_age_ms,
            )
            if ev_ts is not None and (max_quote_ts is None or ev_ts > max_quote_ts):
                max_quote_ts = ev_ts
            if spec is not None:
                specs.append(spec)
            else:
                skipped_non_weather += 1
            continue

        # 3. Live Kalshi flat per-strike rows (group KXHIGH* / KXLOW* by event_ticker; filter non-weather cleanly)
        if venue == "kalshi":
            ev_ticker = str(raw.get("event_ticker") or "").strip().upper()
            mk_match = _KALSHI_WEATHER_EVENT_RE.fullmatch(ev_ticker)
            if mk_match is None or mk_match.group("series") not in series_map:
                skipped_non_weather += 1
                continue
            mon_num = _MONTHS.get(mk_match.group("mon"))
            if mon_num is None:
                raise RecorderDataError("MALFORMED_MARKET", f"kalshi weather event {ev_ticker} has invalid month")
            try:
                tdate = datetime(
                    2000 + int(mk_match.group("yy")), mon_num, int(mk_match.group("day")), tzinfo=timezone.utc
                ).strftime("%Y-%m-%d")
            except ValueError:
                raise RecorderDataError("MALFORMED_MARKET", f"kalshi weather event {ev_ticker} has invalid date") from None
            settle_ts = _parse_ts_ms(raw.get("close_time"), field=f"{ev_ticker}.close_time")
            if settle_ts is None:
                raise RecorderDataError("MISSING_SETTLEMENT_TS", f"kalshi market {ev_ticker} missing close_time")
            if settle_ts <= receipt_ts_ms:
                skipped_non_weather += 1
                continue

            strike_type = str(raw.get("strike_type") or "").strip().lower()
            fl_raw = raw.get("floor_strike")
            cp_raw = raw.get("cap_strike")
            if strike_type == "less" and cp_raw is not None:
                lo_b: Decimal | None = None
                hi_b: Decimal | None = _dec(cp_raw, field=f"{ev_ticker}.cap_strike", allow_zero=True, allow_negative=True) - _HALF
            elif strike_type == "greater" and fl_raw is not None:
                lo_b = _dec(fl_raw, field=f"{ev_ticker}.floor_strike", allow_zero=True, allow_negative=True) + _HALF
                hi_b = None
            elif strike_type == "between" and fl_raw is not None and cp_raw is not None:
                lo_b = _dec(fl_raw, field=f"{ev_ticker}.floor_strike", allow_zero=True, allow_negative=True) - _HALF
                hi_b = _dec(cp_raw, field=f"{ev_ticker}.cap_strike", allow_zero=True, allow_negative=True) + _HALF
            else:
                raise RecorderDataError("MALFORMED_BUCKET", f"kalshi weather strike {raw.get('ticker')} invalid bounds")

            yes_raw = raw.get("yes_ask_dollars") if raw.get("yes_ask_dollars") is not None else raw.get("yes_ask")
            no_raw = raw.get("no_ask_dollars") if raw.get("no_ask_dollars") is not None else raw.get("no_ask")
            if yes_raw is None or no_raw is None:
                raise RecorderDataError("MALFORMED_BUCKET", f"kalshi weather strike {raw.get('ticker')} missing ask quotes")
            if raw.get("yes_ask_dollars") is not None:
                yes_ask = _safe_live_open_unit_ask(yes_raw, field=f"{ev_ticker}.yes_ask_dollars")
                no_ask = _safe_live_open_unit_ask(no_raw, field=f"{ev_ticker}.no_ask_dollars")
            else:
                y_dec = _dec(yes_raw, field=f"{ev_ticker}.yes_ask", allow_zero=True)
                n_dec = _dec(no_raw, field=f"{ev_ticker}.no_ask", allow_zero=True)
                if y_dec >= _ONE or n_dec >= _ONE:
                    with localcontext(_CTX):
                        y_dec = (y_dec / _HUNDRED).quantize(_Q4, rounding=ROUND_HALF_EVEN)
                        n_dec = (n_dec / _HUNDRED).quantize(_Q4, rounding=ROUND_HALF_EVEN)
                yes_ask = _CONSERVATIVE_EMPTY_ASK if (y_dec <= _ZERO or y_dec >= _ONE) else y_dec
                no_ask = _CONSERVATIVE_EMPTY_ASK if (n_dec <= _ZERO or n_dec >= _ONE) else n_dec

            yes_sz_raw = raw.get("yes_ask_size_fp")
            no_sz_raw = raw.get("no_ask_size_fp")
            if yes_sz_raw is not None:
                with localcontext(_CTX):
                    yes_liq = (_dec(yes_sz_raw, field=f"{ev_ticker}.yes_ask_size_fp", allow_zero=True) * yes_ask).quantize(
                        Decimal("0.01"), rounding=ROUND_HALF_EVEN
                    )
            else:
                yes_liq = _dec(raw.get("liquidity_dollars", _ZERO), field=f"{ev_ticker}.liquidity_dollars", allow_zero=True)
            if no_sz_raw is not None:
                with localcontext(_CTX):
                    no_liq = (_dec(no_sz_raw, field=f"{ev_ticker}.no_ask_size_fp", allow_zero=True) * no_ask).quantize(
                        Decimal("0.01"), rounding=ROUND_HALF_EVEN
                    )
            else:
                no_liq = yes_liq

            upd_raw = raw.get("updated_time") or raw.get("last_updated_ts")
            src_ts = _parse_ts_ms(upd_raw, field=f"{ev_ticker}.updated_time")
            if src_ts is not None:
                src_ts = _validate_source_clock(
                    src_ts,
                    receipt_ts_ms,
                    source=f"kalshi.{ev_ticker}",
                    max_age_ms=_LIVE_KALSHI_MAX_METADATA_AGE_MS,
                )
                if max_quote_ts is None or src_ts > max_quote_ts:
                    max_quote_ts = src_ts
            quote_ts = (
                src_ts
                if (src_ts is not None and receipt_ts_ms - src_ts <= max_quote_age_ms)
                else receipt_ts_ms
            )

            st_id, met = series_map[mk_match.group("series")]
            grp = kalshi_groups.setdefault(
                ev_ticker,
                {
                    "market_id": _safe_ident(ev_ticker),
                    "station_id": st_id,
                    "metric": met,
                    "target_date_utc": tdate,
                    "settlement_ts_ms": settle_ts,
                    "buckets": [],
                },
            )
            grp["buckets"].append(
                weather_markets.WeatherBucketQuote(
                    bucket_id=_safe_ident(raw.get("ticker") or f"{ev_ticker}_{len(grp['buckets'])}"),
                    venue="kalshi",
                    lower_bound=lo_b,
                    upper_bound=hi_b,
                    yes_ask=yes_ask,
                    no_ask=no_ask,
                    yes_liquidity_usd=yes_liq,
                    no_liquidity_usd=no_liq,
                    yes_fee=Decimal("0.02"),
                    no_fee=Decimal("0.02"),
                    quote_ts_ms=quote_ts,
                )
            )
            continue

        # 4. Live Polymarket flat non-weather /markets entries (e.g. politics/sports rows returned by ?tag=weather)
        if venue == "polymarket":
            skipped_non_weather += 1
            continue

        mid = _safe_ident(raw.get("market_id") or raw.get("event_ticker") or raw.get("id"))
        raise RecorderDataError("MALFORMED_MARKET", f"{venue} market {mid} missing station_id or YYYY-MM-DD target_date_utc")

    for ev_ticker in sorted(kalshi_groups):
        grp = kalshi_groups[ev_ticker]
        if len(grp["buckets"]) < 2:
            continue
        try:
            ordered = weather_markets._validate_partition(grp["buckets"])
        except weather_markets.WeatherMarketValidationError:
            continue
        specs.append(
            weather_markets.WeatherMarketSpec(
                market_id=grp["market_id"],
                station_id=grp["station_id"],
                metric=grp["metric"],
                venue="kalshi",
                target_date_utc=grp["target_date_utc"],
                settlement_ts_ms=grp["settlement_ts_ms"],
                buckets=tuple(ordered),
            )
        )

    if stats is not None:
        stats["skipped_non_weather_count"] = stats.get("skipped_non_weather_count", 0) + skipped_non_weather

    return specs, max_quote_ts


def normalize_ensemble_forecasts(
    doc: Any,
    *,
    station_id: str,
    metric: str,
    decision_ts_ms: int,
    max_forecast_age_ms: int,
    stats: dict[str, Any] | None = None,
) -> tuple[list[weather_markets.EnsembleModelForecast], int | None]:
    """Normalize Open-Meteo / NOAA GFS & ECMWF ensemble runs with strict forecast_run_utc < decision_ts_ms."""
    if not isinstance(doc, Mapping):
        raise RecorderDataError("ENSEMBLE_BAD_SHAPE", "Ensemble forecast payload must be a JSON object")

    forecasts: list[weather_markets.EnsembleModelForecast] = []
    max_run_ts: int | None = None

    def _validate_and_append(
        *,
        model_name: str,
        st_id: str,
        met: str,
        run_utc: str,
        target_date: str,
        members_raw: Sequence[Any],
        weight_raw: Any,
        avail_raw: Any,
    ) -> None:
        nonlocal max_run_ts
        if not isinstance(run_utc, str) or not run_utc.strip():
            raise RecorderDataError("MISSING_FORECAST_RUN_UTC", f"{model_name} missing forecast_run_utc")
        try:
            run_ts = weather_markets.parse_utc_iso_to_ms(run_utc, f"{model_name}.forecast_run_utc")
        except weather_markets.WeatherMarketValidationError as exc:
            raise RecorderDataError("INVALID_FORECAST_RUN_UTC", str(exc)) from None
        # STRICT point-in-time contract: forecast_run_utc < decision_ts_ms
        if run_ts >= decision_ts_ms:
            raise RecorderDataError(
                "POINT_IN_TIME_VIOLATION",
                f"{model_name} forecast_run_utc={run_utc} ({run_ts}) >= decision_ts_ms={decision_ts_ms}",
            )
        if decision_ts_ms - run_ts > max_forecast_age_ms:
            raise RecorderDataError(
                "STALE_FORECAST_RUN",
                f"{model_name} forecast age {decision_ts_ms - run_ts}ms > max {max_forecast_age_ms}ms",
            )
        avail_ts = _parse_ts_ms(avail_raw, field=f"{model_name}.forecast_available_ts_ms")
        if avail_ts is None:
            avail_ts = run_ts
        if avail_ts < run_ts or avail_ts > decision_ts_ms:
            raise RecorderDataError(
                "POINT_IN_TIME_VIOLATION",
                f"{model_name} forecast_available_ts_ms={avail_ts} violates [{run_ts}, {decision_ts_ms}]",
            )
        if not isinstance(members_raw, (list, tuple)) or len(members_raw) < 5:
            raise RecorderDataError("PARTIAL_ENSEMBLE_MEMBERS", f"{model_name} requires >= 5 ensemble members")
        members = tuple(
            _dec(v, field=f"{model_name}.member[{i}]", allow_zero=True, allow_negative=True)
            for i, v in enumerate(members_raw)
        )
        weight = _dec(weight_raw, field=f"{model_name}.weight", allow_zero=False)
        if max_run_ts is None or run_ts > max_run_ts:
            max_run_ts = run_ts
        forecasts.append(
            weather_markets.EnsembleModelForecast(
                model_name=model_name.strip().upper(),
                station_id=st_id.strip().upper(),
                metric=met.strip().upper(),
                forecast_run_utc=run_utc.strip(),
                target_date_utc=target_date.strip(),
                member_values=members,
                weight=weight,
                forecast_available_ts_ms=avail_ts,
            )
        )

    # Format A: Structured multi-model list
    if isinstance(doc.get("models"), list):
        for item in doc["models"]:
            if not isinstance(item, Mapping):
                raise RecorderDataError("ENSEMBLE_BAD_MODEL", "models[] entry must be mapping")
            _validate_and_append(
                model_name=str(item.get("model_name") or ""),
                st_id=str(item.get("station_id") or station_id),
                met=str(item.get("metric") or metric),
                run_utc=str(item.get("forecast_run_utc") or doc.get("forecast_run_utc") or ""),
                target_date=str(item.get("target_date_utc") or ""),
                members_raw=item.get("member_values") or (),
                weight_raw=item.get("weight", _ONE),
                avail_raw=item.get("forecast_available_ts_ms", doc.get("forecast_available_ts_ms")),
            )
        return forecasts, max_run_ts

    # Format B: Native Open-Meteo /v1/ensemble `daily` dict
    daily = doc.get("daily")
    if not isinstance(daily, Mapping) or not isinstance(daily.get("time"), list) or not daily["time"]:
        raise RecorderDataError("ENSEMBLE_BAD_SHAPE", "Open-Meteo response missing daily.time[] or models[]")

    has_explicit_run_key = any(k in doc for k in ("forecast_run_utc", "model_run_utc", "init_time_utc"))
    synoptic_inferred = False
    if has_explicit_run_key:
        run_utc = str(doc.get("forecast_run_utc") or doc.get("model_run_utc") or doc.get("init_time_utc") or "")
        avail_raw = doc.get("forecast_available_ts_ms")
    else:
        # Live Open-Meteo /v1/ensemble omits init_time_utc; pin to the latest completed 6h WMO synoptic cycle <= decision_ts - 4h
        synoptic_period_ms = 6 * _MS_PER_HOUR
        synoptic_ms = ((decision_ts_ms - 4 * _MS_PER_HOUR) // synoptic_period_ms) * synoptic_period_ms
        run_utc = (_EPOCH_UTC + timedelta(milliseconds=synoptic_ms)).strftime("%Y-%m-%dT%H:%M:%SZ")
        avail_raw = decision_ts_ms
        synoptic_inferred = True
    if stats is not None:
        stats["synoptic_inferred"] = synoptic_inferred

    dates = daily["time"]
    # Group member series by canonical model tag (supports both legacy <model>_memberXX and live memberXX_<model> + control)
    by_model: dict[str, dict[int, list[Any]]] = {}
    for k, series in daily.items():
        if k == "time" or not isinstance(series, list):
            continue
        parsed_key = _parse_open_meteo_daily_key(str(k))
        if parsed_key is None:
            continue
        canonical_model, member_idx = parsed_key
        by_model.setdefault(canonical_model, {})[member_idx] = series

    if not by_model:
        raise RecorderDataError("PARTIAL_ENSEMBLE_MEMBERS", "Open-Meteo daily payload contained zero member series")

    for date_idx, tdate in enumerate(dates):
        if not isinstance(tdate, str) or not _DATE_RE.match(tdate):
            continue
        for model_name in sorted(by_model):
            series_map = by_model[model_name]
            members = [
                series_map[idx][date_idx]
                for idx in sorted(series_map)
                if date_idx < len(series_map[idx]) and series_map[idx][date_idx] is not None
            ]
            if len(members) < 5:
                continue
            weight = Decimal("0.55") if model_name == "ECMWF_ENS" else Decimal("0.45")
            _validate_and_append(
                model_name=model_name,
                st_id=station_id,
                met=metric,
                run_utc=run_utc,
                target_date=tdate,
                members_raw=members,
                weight_raw=weight,
                avail_raw=avail_raw,
            )

    if not forecasts:
        raise RecorderDataError("PARTIAL_ENSEMBLE_MEMBERS", "Open-Meteo daily payload yielded zero complete ensemble dates")

    return forecasts, (None if synoptic_inferred else max_run_ts)


def _polymarket_daily_temp_slugs(
    stations: Sequence[Mapping[str, Any]],
    *,
    receipt_ts_ms: int,
) -> list[str]:
    """Generate candidate active Polymarket daily temperature event slugs for today & tomorrow UTC."""
    base_dt = _EPOCH_UTC + timedelta(milliseconds=receipt_ts_ms)
    dates = [base_dt, base_dt + timedelta(days=1)]
    slugs: list[str] = []
    seen: set[str] = set()
    for st in stations:
        if not isinstance(st, Mapping):
            continue
        city_slug = str(st.get("polymarket_slug_city") or st.get("city") or "").strip().lower().replace(" ", "-")
        if city_slug == "new-york":
            city_slug = "nyc"
        if not city_slug:
            continue
        for dt in dates:
            mon_name = _FULL_MONTH_NAMES[dt.month - 1]
            slug = f"highest-temperature-in-{city_slug}-on-{mon_name}-{dt.day}-{dt.year}"
            if slug not in seen:
                seen.add(slug)
                slugs.append(slug)
    return slugs


def record_weather_markets(
    *,
    transport: TransportFn = default_public_transport,
    clock: ClockFn = wall_clock_ms,
    out_dir: Path | str | None = Path("state/paper"),
    data_dir: Path | str | None = Path("data/recorders"),
    timeout_s: float = DEFAULT_TIMEOUT_S,
    cfg: weather_markets.WeatherPricerConfig | None = None,
    stations: Sequence[Mapping[str, Any]] = DEFAULT_WEATHER_STATIONS,
    venues: Sequence[str] = ("polymarket", "kalshi"),
    dry_run: bool = False,
) -> dict[str, Any]:
    """I2 Weather Markets & Ensemble Forecast Recorder (Polymarket/Kalshi + NOAA/Open-Meteo GFS/ECMWF)."""
    pricer_cfg = cfg or weather_markets.WeatherPricerConfig()
    active_venues = tuple(dict.fromkeys(str(v).strip().lower() for v in venues))
    if not active_venues or any(v not in {"polymarket", "kalshi"} for v in active_venues):
        raise RecorderError("INVALID_VENUES", "venues must be a non-empty subset of ('polymarket', 'kalshi')")
    errors: list[dict[str, Any]] = []
    notes: list[str] = []
    skipped_counts: dict[str, int] = {}
    source_clocks: dict[str, dict[str, Any]] = {}
    receipts: list[int] = []
    markets: list[weather_markets.WeatherMarketSpec] = []
    seen_market_keys: set[tuple[str, str]] = set()
    forecasts_by_key: dict[tuple[str, str, str], list[weather_markets.EnsembleModelForecast]] = {}
    venue_ok: dict[str, bool] = {f"{v}_weather": False for v in active_venues}
    ensemble_failed = False

    # 1. Fetch Polymarket public weather markets (with live daily temperature events fallback when /markets returns only non-weather)
    if "polymarket" in active_venues:
        try:
            pm_doc, rcpt = _fetch_public_json(
                transport,
                POLYMARKET_GAMMA_MARKETS_URL,
                {"tag": "weather", "active": "true", "closed": "false"},
                timeout_s,
                clock,
                source="polymarket_weather",
            )
            receipts.append(rcpt)
            pm_stats: dict[str, Any] = {}
            pm_specs, pm_ts = normalize_weather_venue_markets(
                pm_doc,
                venue="polymarket",
                receipt_ts_ms=rcpt,
                max_quote_age_ms=pricer_cfg.max_quote_age_ms,
                stations=stations,
                stats=pm_stats,
            )
            pm_max_rcpt = rcpt
            if not pm_specs and pm_stats.get("skipped_non_weather_count", 0) > 0:
                for slug in _polymarket_daily_temp_slugs(stations, receipt_ts_ms=rcpt):
                    try:
                        ev_doc, ev_rcpt = _fetch_public_json(
                            transport,
                            POLYMARKET_GAMMA_EVENTS_URL,
                            {"slug": slug},
                            timeout_s,
                            clock,
                            source="polymarket_weather_events",
                        )
                        receipts.append(ev_rcpt)
                        if ev_rcpt > pm_max_rcpt:
                            pm_max_rcpt = ev_rcpt
                        ev_specs, ev_ts = normalize_weather_venue_markets(
                            ev_doc,
                            venue="polymarket",
                            receipt_ts_ms=ev_rcpt,
                            max_quote_age_ms=pricer_cfg.max_quote_age_ms,
                            stations=stations,
                            stats=pm_stats,
                        )
                        if ev_ts is not None and (pm_ts is None or ev_ts > pm_ts):
                            pm_ts = ev_ts
                        pm_specs.extend(ev_specs)
                    except (RecorderSecurityError, RecorderDataError):
                        raise
                    except RecorderError:
                        continue
                if pm_specs:
                    notes.append("polymarket_weather_via_daily_events_slug")

            if pm_stats.get("skipped_non_weather_count"):
                skipped_counts["polymarket_non_weather"] = int(pm_stats["skipped_non_weather_count"])
                notes.append(f"polymarket_non_weather_filtered:{pm_stats['skipped_non_weather_count']}")

            source_clocks["polymarket_weather"] = _clock_entry(
                pm_ts, pm_max_rcpt, clock_domain="source_event" if pm_ts is not None else "receipt_only_untimestamped"
            )
            dedup_pm: list[weather_markets.WeatherMarketSpec] = []
            for sp in pm_specs:
                mk = (sp.venue, sp.market_id)
                if mk not in seen_market_keys:
                    seen_market_keys.add(mk)
                    dedup_pm.append(sp)
            if not dedup_pm:
                errors.append(
                    _make_error(
                        "polymarket_weather",
                        "PARTIAL_NO_MARKETS",
                        "Polymarket weather endpoint returned zero active markets",
                        url=POLYMARKET_GAMMA_MARKETS_URL,
                    )
                )
            else:
                markets.extend(dedup_pm)
                venue_ok["polymarket_weather"] = True
        except RecorderError as exc:
            errors.append(_make_error("polymarket_weather", exc.code, exc.message, url=POLYMARKET_GAMMA_MARKETS_URL))

    # 2. Fetch Kalshi public daily temperature markets (per-station KXHIGH* series with non-weather filtering)
    if "kalshi" in active_venues:
        try:
            kalshi_series = list(
                dict.fromkeys(
                    str(st.get("kalshi_series") or "").strip().upper()
                    for st in stations
                    if isinstance(st, Mapping) and str(st.get("kalshi_series") or "").strip()
                )
            )
            kl_query_list: list[dict[str, str]] = (
                [{"status": "open", "series_ticker": ser} for ser in kalshi_series]
                if kalshi_series
                else [{"status": "open", "category": "weather"}]
            )
            kl_specs: list[weather_markets.WeatherMarketSpec] = []
            kl_ts: int | None = None
            kl_max_rcpt: int | None = None
            kl_stats: dict[str, Any] = {}
            for q_params in kl_query_list:
                kl_doc, rcpt = _fetch_public_json(
                    transport,
                    KALSHI_MARKETS_URL,
                    q_params,
                    timeout_s,
                    clock,
                    source="kalshi_weather",
                )
                receipts.append(rcpt)
                if kl_max_rcpt is None or rcpt > kl_max_rcpt:
                    kl_max_rcpt = rcpt
                part_specs, part_ts = normalize_weather_venue_markets(
                    kl_doc,
                    venue="kalshi",
                    receipt_ts_ms=rcpt,
                    max_quote_age_ms=pricer_cfg.max_quote_age_ms,
                    stations=stations,
                    stats=kl_stats,
                )
                if part_ts is not None and (kl_ts is None or part_ts > kl_ts):
                    kl_ts = part_ts
                kl_specs.extend(part_specs)

            if kl_stats.get("skipped_non_weather_count"):
                skipped_counts["kalshi_non_weather"] = int(kl_stats["skipped_non_weather_count"])
                notes.append(f"kalshi_non_weather_filtered:{kl_stats['skipped_non_weather_count']}")

            assert kl_max_rcpt is not None
            source_clocks["kalshi_weather"] = _clock_entry(
                kl_ts, kl_max_rcpt, clock_domain="source_event" if kl_ts is not None else "receipt_only_untimestamped"
            )
            dedup_kl: list[weather_markets.WeatherMarketSpec] = []
            for sp in kl_specs:
                mk = (sp.venue, sp.market_id)
                if mk not in seen_market_keys:
                    seen_market_keys.add(mk)
                    dedup_kl.append(sp)
            if not dedup_kl:
                errors.append(
                    _make_error(
                        "kalshi_weather",
                        "PARTIAL_NO_MARKETS",
                        "Kalshi weather endpoint returned zero open markets",
                        url=KALSHI_MARKETS_URL,
                    )
                )
            else:
                markets.extend(dedup_kl)
                venue_ok["kalshi_weather"] = True
        except RecorderError as exc:
            errors.append(_make_error("kalshi_weather", exc.code, exc.message, url=KALSHI_MARKETS_URL))

    # 3. Fetch Open-Meteo / NOAA GFS & ECMWF ensemble runs per configured station
    for st in stations:
        st_id = str(st["station_id"]).strip().upper()
        metric = str(st.get("metric") or "TMAX_F").strip().upper()
        src_name = f"open_meteo_ensemble_{st_id.lower()}"
        params = {
            "station_id": st_id,
            "latitude": str(st["latitude"]),
            "longitude": str(st["longitude"]),
            "daily": "temperature_2m_max",
            "temperature_unit": "fahrenheit" if metric.endswith("_F") else "celsius",
            "models": "gfs_seamless,ecmwf_ifs025",
        }
        try:
            ens_doc, rcpt = _fetch_public_json(
                transport, OPEN_METEO_ENSEMBLE_URL, params, timeout_s, clock, source=src_name
            )
            receipts.append(rcpt)
            ens_stats: dict[str, Any] = {}
            fcs, run_ts = normalize_ensemble_forecasts(
                ens_doc,
                station_id=st_id,
                metric=metric,
                decision_ts_ms=rcpt,
                max_forecast_age_ms=pricer_cfg.max_forecast_age_ms,
                stats=ens_stats,
            )
            if ens_stats.get("synoptic_inferred"):
                clk_domain = "synoptic_inferred_untimestamped"
                if "open_meteo_synoptic_cycle_inferred" not in notes:
                    notes.append("open_meteo_synoptic_cycle_inferred")
            else:
                clk_domain = "source_event" if run_ts is not None else "receipt_only_untimestamped"
            source_clocks[src_name] = _clock_entry(run_ts, rcpt, clock_domain=clk_domain)
            if not fcs:
                ensemble_failed = True
                errors.append(
                    _make_error(
                        src_name,
                        "PARTIAL_NO_ENSEMBLE",
                        f"Ensemble endpoint yielded zero valid runs for {st_id}",
                        url=OPEN_METEO_ENSEMBLE_URL,
                    )
                )
            else:
                for fc in fcs:
                    forecasts_by_key.setdefault((fc.station_id, fc.metric, fc.target_date_utc), []).append(fc)
        except RecorderError as exc:
            ensemble_failed = True
            errors.append(_make_error(src_name, exc.code, exc.message, url=OPEN_METEO_ENSEMBLE_URL))

    recorded_at_ms = _validate_clock_ms(clock(), "i2.recorded_at_ms")
    receipt_ts_ms = max(receipts) if receipts else recorded_at_ms
    observed_src_clocks = [
        entry["source_clock_ms"]
        for entry in source_clocks.values()
        if entry.get("source_clock_ms") is not None
    ]
    source_clock_ms = max(observed_src_clocks) if observed_src_clocks else None

    # Pair markets with matching point-in-time ensemble runs. W35-E: a listed market whose
    # station/metric/target date has no ensemble run (e.g. a city or a settling past date outside the
    # forecast horizon) is skipped into diagnostics instead of failing every matched market. The run still
    # fails closed when zero markets pair, and any corrupt ensemble payload (NaN/Inf/future run) has already
    # set ensemble_failed above.
    paired: list[tuple[weather_markets.WeatherMarketSpec, tuple[weather_markets.EnsembleModelForecast, ...]]] = []
    unmatched: list[weather_markets.WeatherMarketSpec] = []
    for mkt in markets:
        fcs = forecasts_by_key.get((mkt.station_id, mkt.metric, mkt.target_date_utc), [])
        if not fcs:
            unmatched.append(mkt)
            continue
        paired.append((mkt, tuple(fcs)))
    skipped_unmatched_markets, skipped_unmatched_cities = _weather_unmatched_diagnostics(unmatched, stations)
    missing_forecast_market = bool(unmatched) and not paired
    if missing_forecast_market:
        for mkt in unmatched:
            errors.append(
                _make_error(
                    "weather_pairing",
                    "MISSING_MATCHING_ENSEMBLE",
                    f"No ensemble forecast matched {mkt.market_id} ({mkt.station_id}/{mkt.metric}/{mkt.target_date_utc})",
                )
            )
    elif unmatched:
        skipped_counts["weather_unmatched_markets"] = len(unmatched)
        notes.append(f"weather_unmatched_markets_skipped:{len(unmatched)}")

    snapshot: dict[str, Any] | None = None
    all_ok = all(venue_ok.values()) and not ensemble_failed and not missing_forecast_market and bool(paired)
    if all_ok:
        try:
            slate = weather_markets.evaluate_daily_weather_slate(paired, receipt_ts_ms, cfg=pricer_cfg)
            canonical_slate = _canonicalize(slate)
            if weather_markets.verify_weather_snapshot(canonical_slate):
                snapshot = canonical_slate
            else:
                errors.append(
                    _make_error(
                        "weather_markets",
                        "SNAPSHOT_VERIFICATION_FAILED",
                        "Canonicalized weather_markets slate failed verify_weather_snapshot()",
                    )
                )
        except Exception as exc:
            errors.append(_make_error("weather_markets", "ENGINE_BUILD_ERROR", str(exc)))

    status = "OK" if snapshot is not None else "DEGRADED"
    manifest = build_record_manifest(
        recorder=RECORDER_CANONICAL_NAMES["i2"],
        status=status,
        data_contract=weather_markets.SCHEMA,
        recorded_at_ms=recorded_at_ms,
        receipt_ts_ms=receipt_ts_ms,
        source_clock_ms=source_clock_ms,
        source_clocks_by_feed=source_clocks,
        snapshot=snapshot,
        errors=errors,
        notes=notes,
    )
    snap_path = (Path(out_dir) / RECORDER_SNAPSHOT_FILES["i2"]) if out_dir is not None else None
    jsonl_path = (Path(data_dir) / RECORDER_JSONL_FILES["i2"]) if data_dir is not None else None
    action, jsonl_written = _persist_recorder_outputs(
        status=status,
        snapshot=snapshot,
        manifest=manifest,
        snapshot_path=snap_path,
        jsonl_path=jsonl_path,
        dry_run=dry_run,
    )
    return {
        "recorder_id": "i2",
        "recorder": RECORDER_CANONICAL_NAMES["i2"],
        "status": status,
        "valid": status == "OK",
        "action": action,
        "jsonl_appended": jsonl_written,
        "snapshot_path": snap_path.as_posix() if snap_path is not None else None,
        "jsonl_path": jsonl_path.as_posix() if jsonl_path is not None else None,
        "data_contract": weather_markets.SCHEMA,
        "data_contract_sha256": manifest["data_contract_sha256"],
        "snapshot_sha256": manifest["snapshot_sha256"],
        "recorded_at_ms": recorded_at_ms,
        "receipt_ts_ms": receipt_ts_ms,
        "source_clock_ms": source_clock_ms,
        "clock_skew_ms": manifest["clock_skew_ms"],
        "source_clocks_by_feed": source_clocks,
        "venue_sources_ok": venue_ok,
        "snapshot": snapshot,
        "manifest": manifest,
        "errors": errors,
        "skipped_counts": skipped_counts,
        "skipped_unmatched_markets": skipped_unmatched_markets,
        "skipped_unmatched_cities": skipped_unmatched_cities,
        "notes": notes,
    }


def _weather_unmatched_diagnostics(
    unmatched: Sequence[weather_markets.WeatherMarketSpec],
    stations: Sequence[Mapping[str, Any]],
) -> tuple[list[dict[str, str]], list[str]]:
    """Viewer-safe diagnostics for listed weather markets without a matching ensemble run."""
    city_by_station: dict[str, str] = {}
    for st in stations:
        if isinstance(st, Mapping) and st.get("station_id") is not None:
            city = str(st.get("city") or st.get("polymarket_slug_city") or st["station_id"]).strip()
            city_by_station.setdefault(str(st["station_id"]).strip().upper(), city[:64])
    rows: list[dict[str, str]] = []
    for mkt in unmatched:
        rows.append({
            "venue": str(mkt.venue)[:32],
            "market_id": str(mkt.market_id)[:128],
            "station_id": str(mkt.station_id)[:16],
            "city": city_by_station.get(str(mkt.station_id).upper(), str(mkt.station_id))[:64],
            "metric": str(mkt.metric)[:16],
            "target_date_utc": str(mkt.target_date_utc)[:10],
            "reason": "NO_MATCHING_ENSEMBLE_RUN",
        })
    rows.sort(key=lambda row: (row["venue"], row["market_id"]))
    cities = sorted({row["city"] for row in rows})
    return rows, cities


# --------------------------------------------------------------------------- G2 + H9-H13 Ground-Truth & Flow Recorder
def normalize_defillama_protocol_fees(
    fees_doc: Any,
    protocols_doc: Any | None,
    *,
    receipt_ts_ms: int,
    max_age_ms: int,
    stats: dict[str, Any] | None = None,
) -> tuple[list[thermal_and_onchain.ProtocolRevenueSnapshot], int | None]:
    """Normalize DeFiLlama /overview/fees (+ /protocols TVL/FDV) into G2 ProtocolRevenueSnapshots."""
    if not isinstance(fees_doc, Mapping) or not isinstance(fees_doc.get("protocols"), list):
        raise RecorderDataError("DEFILLAMA_FEES_BAD_SHAPE", "DeFiLlama fees payload must contain protocols[]")

    top_ts = _parse_ts_ms(fees_doc.get("timestamp"), field="defillama_fees.timestamp")
    top_ts = _validate_source_clock(top_ts, receipt_ts_ms, source="defillama_fees", max_age_ms=max_age_ms)

    proto_index: dict[str, Mapping[str, Any]] = {}
    if protocols_doc is not None:
        if not isinstance(protocols_doc, list):
            raise RecorderDataError("DEFILLAMA_PROTOCOLS_BAD_SHAPE", "DeFiLlama /protocols must be a list")
        for prow in protocols_doc:
            if isinstance(prow, Mapping):
                slug = str(prow.get("slug") or prow.get("name") or "").strip().lower()
                if slug:
                    proto_index[slug] = prow

    snaps: list[thermal_and_onchain.ProtocolRevenueSnapshot] = []
    max_src_ts: int | None = top_ts
    seen_tokens: set[str] = set()
    skipped_incomplete = 0

    for row in fees_doc["protocols"]:
        if not isinstance(row, Mapping):
            raise RecorderDataError("DEFILLAMA_FEES_MALFORMED_ROW", "Protocol fee entry must be mapping")
        name = str(row.get("name") or row.get("displayName") or "").strip()
        slug = str(row.get("slug") or name).strip().lower()
        pmeta = proto_index.get(slug, {})
        token = str(row.get("token") or row.get("symbol") or pmeta.get("symbol") or "").strip().upper()
        if not name or not token or token == "-" or token in seen_tokens:
            continue

        fees_7d_raw = row.get("total7d")
        if fees_7d_raw is None:
            skipped_incomplete += 1
            continue
        fees_7d = _dec(fees_7d_raw, field=f"{slug}.total7d", allow_zero=True, allow_negative=True)
        if fees_7d < _ZERO:
            skipped_incomplete += 1
            continue

        fees_30d_raw = row.get("total30d")
        fees_30d_wk_raw = row.get("fees_30d_weekly_avg_usd")
        if fees_30d_wk_raw is not None:
            fees_30d_wk = _dec(fees_30d_wk_raw, field=f"{slug}.fees_30d_weekly_avg_usd", allow_zero=True, allow_negative=True)
        else:
            if fees_30d_raw is None:
                skipped_incomplete += 1
                continue
            fees_30d = _dec(fees_30d_raw, field=f"{slug}.total30d", allow_zero=True, allow_negative=True)
            if fees_30d <= _ZERO:
                skipped_incomplete += 1
                continue
            with localcontext(_CTX):
                fees_30d_wk = (fees_30d * Decimal("7") / Decimal("30")).quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN)
        if fees_30d_wk <= _ZERO:
            skipped_incomplete += 1
            continue

        rev_7d_raw = row.get("revenue7d") if row.get("revenue7d") is not None else row.get("revenue_7d_usd")
        rev_7d = _dec(
            rev_7d_raw if rev_7d_raw is not None else fees_7d,
            field=f"{slug}.revenue7d",
            allow_zero=True,
            allow_negative=True,
        )
        if rev_7d < _ZERO:
            skipped_incomplete += 1
            continue

        rev_30d_wk_raw = row.get("revenue_30d_weekly_avg_usd")
        rev_30d_raw = row.get("revenue30d")
        if rev_30d_wk_raw is not None:
            rev_30d_wk = _dec(rev_30d_wk_raw, field=f"{slug}.revenue_30d_weekly_avg_usd", allow_zero=True, allow_negative=True)
        elif rev_30d_raw is not None:
            rev_30d = _dec(rev_30d_raw, field=f"{slug}.revenue30d", allow_zero=True, allow_negative=True)
            if rev_30d <= _ZERO:
                skipped_incomplete += 1
                continue
            with localcontext(_CTX):
                rev_30d_wk = (rev_30d * Decimal("7") / Decimal("30")).quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN)
        else:
            rev_30d_wk = fees_30d_wk
        if rev_30d_wk <= _ZERO:
            skipped_incomplete += 1
            continue

        price_ret_raw = row.get("price_7d_return_pct")
        if price_ret_raw is None and pmeta.get("change_7d") is not None:
            with localcontext(_CTX):
                price_ret = _dec(pmeta["change_7d"], field=f"{slug}.change_7d", allow_zero=True, allow_negative=True) / _HUNDRED
        else:
            price_ret = _dec(price_ret_raw if price_ret_raw is not None else _ZERO, field=f"{slug}.price_7d_return_pct", allow_zero=True, allow_negative=True)

        tvl_raw = row.get("tvl_usd") if row.get("tvl_usd") is not None else pmeta.get("tvl")
        if tvl_raw is None:
            skipped_incomplete += 1
            continue
        tvl = _dec(tvl_raw, field=f"{slug}.tvl_usd", allow_zero=True, allow_negative=True)
        if tvl <= _ZERO:
            skipped_incomplete += 1
            continue

        if row.get("fdv_usd") is not None:
            fdv_raw = row.get("fdv_usd")
        elif pmeta.get("fdv") is not None:
            fdv_raw = pmeta.get("fdv")
        else:
            fdv_raw = pmeta.get("mcap")
        if fdv_raw is None:
            skipped_incomplete += 1
            continue
        fdv = _dec(fdv_raw, field=f"{slug}.fdv_usd", allow_zero=True, allow_negative=True)
        if fdv <= _ZERO:
            skipped_incomplete += 1
            continue

        row_ts = _parse_ts_ms(row.get("event_ts_ms") or row.get("timestamp"), field=f"{slug}.timestamp")
        row_ts = _validate_source_clock(row_ts, receipt_ts_ms, source=f"defi.{slug}", max_age_ms=max_age_ms)
        if row_ts is not None and (max_src_ts is None or row_ts > max_src_ts):
            max_src_ts = row_ts
        ev_ts = row_ts if row_ts is not None else (top_ts if top_ts is not None else receipt_ts_ms)

        seen_tokens.add(token)
        snaps.append(
            thermal_and_onchain.ProtocolRevenueSnapshot(
                protocol=name,
                token=token,
                fees_7d_usd=fees_7d,
                fees_30d_weekly_avg_usd=fees_30d_wk,
                revenue_7d_usd=rev_7d,
                revenue_30d_weekly_avg_usd=rev_30d_wk,
                price_7d_return_pct=price_ret,
                fdv_usd=fdv,
                tvl_usd=tvl,
                event_ts_ms=ev_ts,
            )
        )
    if stats is not None:
        stats["skipped_incomplete_protocols"] = skipped_incomplete
    return snaps, max_src_ts


def normalize_stablecoin_treasury_deltas(
    doc: Any,
    *,
    receipt_ts_ms: int,
    max_age_ms: int,
) -> tuple[list[dict[str, Any]], list[thermal_and_onchain.StablecoinMintEvent], int | None]:
    """Normalize Tether (USDT) & Circle (USDC) supply deltas into G2 StablecoinMintEvents."""
    if not isinstance(doc, Mapping) or not isinstance(doc.get("peggedAssets"), list):
        raise RecorderDataError("STABLECOINS_BAD_SHAPE", "DeFiLlama stablecoins response must contain peggedAssets[]")

    top_ts = _parse_ts_ms(doc.get("timestamp"), field="stablecoins.timestamp")
    top_ts = _validate_source_clock(top_ts, receipt_ts_ms, source="defillama_stablecoins", max_age_ms=max_age_ms)

    issuer_map = {"USDT": "TETHER", "USDC": "CIRCLE"}
    best_by_sym: dict[str, tuple[Decimal, dict[str, Any], thermal_and_onchain.StablecoinMintEvent | None]] = {}
    max_src_ts: int | None = top_ts

    for row in doc["peggedAssets"]:
        if not isinstance(row, Mapping):
            continue
        sym = str(row.get("symbol") or "").strip().upper()
        if sym not in issuer_map:
            continue
        circ = row.get("circulating")
        prev = row.get("circulatingPrevDay")
        if not isinstance(circ, Mapping) or not isinstance(prev, Mapping):
            raise RecorderDataError("STABLECOINS_MISSING_CIRC", f"{sym} missing circulating/circulatingPrevDay")
        cur_usd = _dec(circ.get("peggedUSD"), field=f"{sym}.circulating.peggedUSD", allow_zero=False)
        prev_usd = _dec(prev.get("peggedUSD"), field=f"{sym}.circulatingPrevDay.peggedUSD", allow_zero=False)
        price_raw = row.get("price")
        price_usd = _dec(price_raw, field=f"{sym}.price", allow_zero=False) if price_raw is not None else _ONE
        cex_share = _dec(row.get("cex_inflow_share", Decimal("0.65")), field=f"{sym}.cex_inflow_share", allow_zero=True)
        if cex_share > _ONE:
            raise RecorderDataError("INVALID_CEX_SHARE", f"{sym}.cex_inflow_share > 1")

        row_ts = _parse_ts_ms(row.get("event_ts_ms") or row.get("timestamp"), field=f"{sym}.timestamp")
        row_ts = _validate_source_clock(row_ts, receipt_ts_ms, source=f"stablecoin.{sym}", max_age_ms=max_age_ms)
        if row_ts is not None and (max_src_ts is None or row_ts > max_src_ts):
            max_src_ts = row_ts
        ev_ts = row_ts if row_ts is not None else (top_ts if top_ts is not None else receipt_ts_ms)

        with localcontext(_CTX):
            delta_usd = (cur_usd - prev_usd).quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN)
        issuer = issuer_map[sym]
        delta_row = {
            "issuer": issuer,
            "stablecoin": sym,
            "supply_prev_day_usd": prev_usd,
            "supply_current_usd": cur_usd,
            "net_delta_24h_usd": delta_usd,
            "price_usd": price_usd,
            "cex_inflow_share": cex_share,
            "event_ts_ms": ev_ts,
        }
        mint_ev = (
            thermal_and_onchain.StablecoinMintEvent(
                event_id=f"{issuer.lower()}_{sym.lower()}_mint_{ev_ts}",
                issuer=issuer,
                stablecoin=sym,
                mint_usd=delta_usd,
                cex_inflow_share=cex_share,
                event_ts_ms=ev_ts,
            )
            if delta_usd > _ZERO
            else None
        )
        prev_best = best_by_sym.get(sym)
        if prev_best is None or cur_usd > prev_best[0]:
            best_by_sym[sym] = (cur_usd, delta_row, mint_ev)

    deltas = [best_by_sym[s][1] for s in sorted(best_by_sym)]
    mints = [best_by_sym[s][2] for s in sorted(best_by_sym) if best_by_sym[s][2] is not None]
    return deltas, mints, max_src_ts


def normalize_flow_calendar_events(
    emissions_doc: Any,
    *,
    receipt_ts_ms: int,
    max_unlock_age_ms: int,
) -> tuple[dict[str, list[dict[str, Any]]], list[thermal_and_onchain.UnlockCexInflowEvent], int | None]:
    """Normalize public emissions/unlocks & H9–H12 exchange/rebalance/expiry calendar events."""
    h9_events: list[dict[str, Any]] = []
    h10_events: list[dict[str, Any]] = []
    h11_events: list[dict[str, Any]] = []
    h12_events: list[dict[str, Any]] = []
    unlock_inflows: list[thermal_and_onchain.UnlockCexInflowEvent] = []
    max_src_ts: int | None = None

    if isinstance(emissions_doc, Mapping):
        raw_unlocks = emissions_doc.get("emissions") or emissions_doc.get("h9_unlock_tge_events") or []
        raw_h10 = emissions_doc.get("h10_spot_delisting_events") or []
        raw_h11 = emissions_doc.get("h11_index_rebalance_events") or []
        raw_h12 = emissions_doc.get("h12_deribit_expiry_pins") or []
        raw_g2_unlocks = emissions_doc.get("g2_unlock_cex_inflows") or []
        top_ts = _parse_ts_ms(emissions_doc.get("timestamp"), field="emissions.timestamp")
        top_ts = _validate_source_clock(top_ts, receipt_ts_ms, source="defillama_emissions")
        max_src_ts = top_ts
    elif isinstance(emissions_doc, list):
        raw_unlocks = emissions_doc
        raw_h10, raw_h11, raw_h12, raw_g2_unlocks = [], [], [], []
    else:
        raise RecorderDataError("EMISSIONS_BAD_SHAPE", "Emissions/calendar payload must be list or mapping")

    if not isinstance(raw_unlocks, list):
        raise RecorderDataError("EMISSIONS_BAD_SHAPE", "emissions/h9_unlock_tge_events must be list")

    valid_h9_types = frozenset({"TGE_CLAIM", "AIRDROP_UNLOCK", "POINTS_END"})
    for idx, row in enumerate(raw_unlocks):
        if not isinstance(row, Mapping):
            raise RecorderDataError("MALFORMED_H9_EVENT", f"H9 event[{idx}] must be mapping")
        coin = str(row.get("coin") or row.get("symbol") or row.get("name") or "").strip().upper()
        if not coin:
            continue
        ev_id = _safe_ident(row.get("event_id") or f"h9_{coin.lower()}_{idx}")
        ev_type = str(row.get("event_type") or "AIRDROP_UNLOCK").strip().upper()
        if ev_type not in valid_h9_types:
            ev_type = "AIRDROP_UNLOCK"
        ann_ms = _parse_ts_ms(row.get("announced_at_ms") or row.get("announced_at"), field=f"{ev_id}.announced_at_ms")
        tge_ms = _parse_ts_ms(
            row.get("tge_timestamp_ms") or row.get("unlock_timestamp_ms") or row.get("nextEventTimestamp"),
            field=f"{ev_id}.tge_timestamp_ms",
        )
        if ann_ms is None or tge_ms is None:
            raise RecorderDataError("MISSING_H9_TIMESTAMPS", f"{ev_id} missing announced_at_ms or tge_timestamp_ms")
        ann_ms = _validate_source_clock(ann_ms, receipt_ts_ms, source=f"h9.{ev_id}")
        assert ann_ms is not None
        if tge_ms < ann_ms:
            raise RecorderDataError("INVALID_H9_ORDER", f"{ev_id} tge_timestamp_ms < announced_at_ms")
        if max_src_ts is None or ann_ms > max_src_ts:
            max_src_ts = ann_ms

        h9_events.append(
            {
                "event_id": ev_id,
                "coin": coin,
                "event_type": ev_type,
                "announced_at_ms": ann_ms,
                "tge_timestamp_ms": tge_ms,
                "entry_price": _dec(row.get("entry_price", _ONE), field=f"{ev_id}.entry_price", allow_zero=False),
                "unlock_supply_pct_float": _dec(
                    row.get("unlock_supply_pct_float", Decimal("0.05")),
                    field=f"{ev_id}.unlock_supply_pct_float",
                    allow_zero=True,
                ),
                "unlock_notional_usd": _dec(
                    row.get("unlock_notional_usd", row.get("nextEventValueUsd")),
                    field=f"{ev_id}.unlock_notional_usd",
                    allow_zero=False,
                ),
                "adv_24h_usd": _dec(row.get("adv_24h_usd", Decimal("10000000")), field=f"{ev_id}.adv_24h_usd", allow_zero=False),
                "orderbook_depth_usd": _dec(
                    row.get("orderbook_depth_usd", Decimal("250000")),
                    field=f"{ev_id}.orderbook_depth_usd",
                    allow_zero=True,
                ),
                "hl_funding_rate_hourly": _dec(
                    row.get("hl_funding_rate_hourly", _ZERO),
                    field=f"{ev_id}.hl_funding_rate_hourly",
                    allow_zero=True,
                    allow_negative=True,
                ),
                "premarket_premium_pct": _dec(
                    row.get("premarket_premium_pct", _ZERO),
                    field=f"{ev_id}.premarket_premium_pct",
                    allow_zero=True,
                    allow_negative=True,
                ),
            }
        )

    for idx, row in enumerate(raw_h10 if isinstance(raw_h10, list) else ()):
        if not isinstance(row, Mapping):
            raise RecorderDataError("MALFORMED_H10_EVENT", f"H10 event[{idx}] must be mapping")
        ev_id = _safe_ident(row.get("event_id") or f"h10_{idx}")
        ann_ms = _parse_ts_ms(row.get("announced_at_ms"), field=f"{ev_id}.announced_at_ms")
        eff_ms = _parse_ts_ms(row.get("effective_at_ms"), field=f"{ev_id}.effective_at_ms")
        ann_ms = _validate_source_clock(ann_ms, receipt_ts_ms, source=f"h10.{ev_id}")
        if ann_ms is None or eff_ms is None or eff_ms < ann_ms:
            raise RecorderDataError("INVALID_H10_TIMESTAMPS", f"{ev_id} invalid announced/effective timestamps")
        if max_src_ts is None or ann_ms > max_src_ts:
            max_src_ts = ann_ms
        h10_events.append(
            {
                "event_id": ev_id,
                "coin": str(row.get("coin") or "").strip().upper(),
                "cex_venue": str(row.get("cex_venue") or "").strip().lower(),
                "delisting_kind": str(row.get("delisting_kind") or "SPOT").strip().upper(),
                "announced_at_ms": ann_ms,
                "effective_at_ms": eff_ms,
                "affected_spot_volume_share": _dec(
                    row.get("affected_spot_volume_share", Decimal("0.20")),
                    field=f"{ev_id}.affected_spot_volume_share",
                    allow_zero=True,
                ),
                "hl_perp_open": bool(row.get("hl_perp_open", True)),
            }
        )

    for idx, row in enumerate(raw_h11 if isinstance(raw_h11, list) else ()):
        if not isinstance(row, Mapping):
            raise RecorderDataError("MALFORMED_H11_EVENT", f"H11 event[{idx}] must be mapping")
        ev_id = _safe_ident(row.get("event_id") or f"h11_{idx}")
        ann_ms = _parse_ts_ms(row.get("announced_at_ms"), field=f"{ev_id}.announced_at_ms")
        eff_ms = _parse_ts_ms(row.get("effective_at_ms"), field=f"{ev_id}.effective_at_ms")
        ann_ms = _validate_source_clock(ann_ms, receipt_ts_ms, source=f"h11.{ev_id}")
        if ann_ms is None or eff_ms is None or eff_ms < ann_ms:
            raise RecorderDataError("INVALID_H11_TIMESTAMPS", f"{ev_id} invalid announced/effective timestamps")
        if max_src_ts is None or ann_ms > max_src_ts:
            max_src_ts = ann_ms
        h11_events.append(
            {
                "event_id": ev_id,
                "coin": str(row.get("coin") or "").strip().upper(),
                "index_name": str(row.get("index_name") or "").strip().upper(),
                "asset_class": str(row.get("asset_class") or "EQUITY").strip().upper(),
                "announced_at_ms": ann_ms,
                "effective_at_ms": eff_ms,
                "delta_weight": _dec(
                    row.get("delta_weight", _ZERO), field=f"{ev_id}.delta_weight", allow_zero=True, allow_negative=True
                ),
                "passive_flow_usd": _dec(
                    row.get("passive_flow_usd", _ZERO), field=f"{ev_id}.passive_flow_usd", allow_zero=True, allow_negative=True
                ),
            }
        )

    for idx, row in enumerate(raw_h12 if isinstance(raw_h12, list) else ()):
        if not isinstance(row, Mapping):
            raise RecorderDataError("MALFORMED_H12_EVENT", f"H12 event[{idx}] must be mapping")
        exp_ms = _parse_ts_ms(row.get("expiry_ms"), field=f"h12[{idx}].expiry_ms")
        src_ts = _parse_ts_ms(row.get("source_clock_ms"), field=f"h12[{idx}].source_clock_ms")
        src_ts = _validate_source_clock(src_ts, receipt_ts_ms, source=f"h12[{idx}]")
        if exp_ms is None:
            raise RecorderDataError("INVALID_H12_EXPIRY", f"h12[{idx}] missing expiry_ms")
        if src_ts is not None and (max_src_ts is None or src_ts > max_src_ts):
            max_src_ts = src_ts
        strikes_clean = []
        for s_row in row.get("strikes") or ():
            if not isinstance(s_row, Mapping):
                raise RecorderDataError("MALFORMED_H12_STRIKE", "H12 strike entry must be mapping")
            strikes_clean.append(
                {
                    "strike_price": _dec(s_row.get("strike_price"), field="h12.strike_price", allow_zero=False),
                    "call_oi_contracts": _dec(s_row.get("call_oi_contracts", _ZERO), field="h12.call_oi_contracts", allow_zero=True),
                    "put_oi_contracts": _dec(s_row.get("put_oi_contracts", _ZERO), field="h12.put_oi_contracts", allow_zero=True),
                }
            )
        h12_events.append(
            {
                "underlying": str(row.get("underlying") or "BTC").strip().upper(),
                "expiry_ms": exp_ms,
                "source_clock_ms": src_ts,
                "strikes": strikes_clean,
            }
        )

    for idx, row in enumerate(raw_g2_unlocks if isinstance(raw_g2_unlocks, list) else ()):
        if not isinstance(row, Mapping):
            raise RecorderDataError("MALFORMED_UNLOCK_INFLOW", f"g2_unlock[{idx}] must be mapping")
        ev_id = _safe_ident(row.get("event_id") or f"u_{idx}")
        ev_ts = _parse_ts_ms(row.get("event_ts_ms"), field=f"{ev_id}.event_ts_ms")
        ev_ts = _validate_source_clock(ev_ts, receipt_ts_ms, source=f"g2_unlock.{ev_id}", max_age_ms=max_unlock_age_ms)
        if ev_ts is None:
            raise RecorderDataError("MISSING_UNLOCK_TS", f"{ev_id} missing event_ts_ms")
        if max_src_ts is None or ev_ts > max_src_ts:
            max_src_ts = ev_ts
        unlock_inflows.append(
            thermal_and_onchain.UnlockCexInflowEvent(
                event_id=ev_id,
                token=str(row.get("token") or "").strip().upper(),
                wallet_label=str(row.get("wallet_label") or "team_wallet").strip(),
                wallet_role=str(row.get("wallet_role") or "VC").strip().upper(),
                cex_destination=str(row.get("cex_destination") or "binance").strip().lower(),
                inflow_usd=_dec(row.get("inflow_usd"), field=f"{ev_id}.inflow_usd", allow_zero=False),
                circulating_mcap_usd=_dec(
                    row.get("circulating_mcap_usd"), field=f"{ev_id}.circulating_mcap_usd", allow_zero=False
                ),
                daily_volume_usd=_dec(row.get("daily_volume_usd"), field=f"{ev_id}.daily_volume_usd", allow_zero=False),
                upcoming_unlock_pct_supply=_dec(
                    row.get("upcoming_unlock_pct_supply"), field=f"{ev_id}.upcoming_unlock_pct_supply", allow_zero=True
                ),
                hours_to_unlock=_dec(row.get("hours_to_unlock"), field=f"{ev_id}.hours_to_unlock", allow_zero=True),
                event_ts_ms=ev_ts,
            )
        )

    calendar = {
        "h9_unlock_tge_events": h9_events,
        "h10_spot_delisting_events": h10_events,
        "h11_index_rebalance_events": h11_events,
        "h12_deribit_expiry_pins": h12_events,
    }
    return calendar, unlock_inflows, max_src_ts


def normalize_h13_korea_premium(
    upbit_doc: Any,
    binance_spot_doc: Any,
    *,
    receipt_ts_ms: int,
    usdkrw_rate: Decimal = DEFAULT_USDKRW_FALLBACK,
) -> tuple[list[dict[str, Any]], int | None]:
    """Normalize public Upbit KRW vs Binance USD spot prices into H13 Korea premium records."""
    if not isinstance(upbit_doc, list) or not isinstance(binance_spot_doc, list):
        raise RecorderDataError("H13_BAD_SHAPE", "Upbit and Binance spot ticker responses must be lists")

    fx = _dec(usdkrw_rate, field="usdkrw_rate", allow_zero=False)

    # Identify target Upbit KRW coins first so delisted legacy Binance pairs (e.g. BCCUSDT at 0.00000000) are ignored
    upbit_rows: list[tuple[str, str, Mapping[str, Any]]] = []
    target_coins: set[str] = set()
    for row in upbit_doc:
        if not isinstance(row, Mapping):
            raise RecorderDataError("UPBIT_MALFORMED_ROW", "Upbit ticker row must be mapping")
        mkt = str(row.get("market") or "").strip().upper()
        if not mkt.startswith("KRW-") or len(mkt) <= 4:
            continue
        coin = mkt[4:]
        target_coins.add(coin)
        upbit_rows.append((mkt, coin, row))

    global_usd: dict[str, Decimal] = {}
    for row in binance_spot_doc:
        if not isinstance(row, Mapping):
            continue
        sym = str(row.get("symbol") or "").strip().upper()
        if sym.endswith("USDT") and len(sym) > 4:
            coin = sym[:-4]
            if coin not in target_coins:
                continue
            px = _dec(row.get("price"), field=f"binance_spot.{sym}.price", allow_zero=False)
            global_usd[coin] = px

    out: list[dict[str, Any]] = []
    max_src_ts: int | None = None
    for mkt, coin, row in upbit_rows:
        if coin not in global_usd:
            continue
        krw_px = _dec(row.get("trade_price"), field=f"upbit.{mkt}.trade_price", allow_zero=False)
        row_fx_raw = row.get("usdkrw_rate")
        row_fx = _dec(row_fx_raw, field=f"upbit.{mkt}.usdkrw_rate", allow_zero=False) if row_fx_raw is not None else fx
        src_ts = _parse_ts_ms(row.get("timestamp"), field=f"upbit.{mkt}.timestamp", unit="ms")
        src_ts = _validate_source_clock(src_ts, receipt_ts_ms, source=f"upbit.{mkt}")
        if src_ts is not None and (max_src_ts is None or src_ts > max_src_ts):
            max_src_ts = src_ts

        usd_ref = global_usd[coin]
        with localcontext(_CTX):
            upbit_usd = (krw_px / row_fx).quantize(_Q4, rounding=ROUND_HALF_EVEN)
            prem_pct = (((upbit_usd - usd_ref) / usd_ref) * _HUNDRED).quantize(_Q4, rounding=ROUND_HALF_EVEN)

        out.append(
            {
                "coin": coin,
                "upbit_market": mkt,
                "upbit_krw_price": krw_px,
                "usdkrw_rate": row_fx,
                "upbit_implied_usd_price": upbit_usd,
                "global_usd_price": usd_ref,
                "kimchi_premium_pct": prem_pct,
                "source_clock_ms": src_ts,
            }
        )
    out.sort(key=lambda r: r["coin"])
    return out, max_src_ts


def verify_ground_truth_flows_snapshot(snapshot: Mapping[str, Any]) -> bool:
    """Verify both outer `apex.ground_truth_flows.v1` SHA-256 and inner G2 `thermal_and_onchain` SHA-256."""
    if not isinstance(snapshot, Mapping):
        return False
    stored = snapshot.get("snapshot_sha256")
    if not isinstance(stored, str) or len(stored) != 64:
        return False
    inner = snapshot.get("ground_truth_snapshot")
    if not isinstance(inner, Mapping) or not thermal_and_onchain.verify_ground_truth_snapshot(inner):
        return False
    body = {k: v for k, v in snapshot.items() if k != "snapshot_sha256"}
    try:
        expected = sha256_canonical(body)
    except RecorderDataError:
        return False
    return hmac.compare_digest(stored, expected)


def record_ground_truth_and_flows(
    *,
    transport: TransportFn = default_public_transport,
    clock: ClockFn = wall_clock_ms,
    out_dir: Path | str | None = Path("state/paper"),
    data_dir: Path | str | None = Path("data/recorders"),
    timeout_s: float = DEFAULT_TIMEOUT_S,
    g2_cfg: thermal_and_onchain.G2OnChainConfig | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """G2 On-Chain Thermal (DeFi fees/revenue + USDT/USDC mints) & H9–H13 Flow Calendar Recorder."""
    timeout_s = _validate_timeout(timeout_s)
    deadline = time.monotonic() + timeout_s
    cfg = g2_cfg or thermal_and_onchain.G2OnChainConfig()
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    notes: list[str] = []
    skipped_counts: dict[str, int] = {}
    source_clocks: dict[str, dict[str, Any]] = {}
    receipts: list[int] = []

    protocol_revenues: list[thermal_and_onchain.ProtocolRevenueSnapshot] = []
    stablecoin_deltas: list[dict[str, Any]] = []
    stablecoin_mints: list[thermal_and_onchain.StablecoinMintEvent] = []
    unlock_inflows: list[thermal_and_onchain.UnlockCexInflowEvent] = []
    calendar: dict[str, list[dict[str, Any]]] = {
        "h9_unlock_tge_events": [],
        "h10_spot_delisting_events": [],
        "h11_index_rebalance_events": [],
        "h12_deribit_expiry_pins": [],
        "h13_korea_premium_and_listings": [],
    }
    required_ok: dict[str, bool] = {
        "defillama_fees": False,
        "defillama_stablecoins": False,
        "defillama_emissions": False,
    }
    emissions_source_status: str = "UNAVAILABLE"
    emissions_unavailable = False

    # 1. DeFiLlama Protocol Fees & Revenue (G2 Stream d: "cold roof of DeFi")
    try:
        fees_doc, rcpt = _fetch_public_json(
            transport,
            DEFILLAMA_FEES_OVERVIEW_URL,
            {"excludeTotalDataChart": "true", "excludeTotalDataChartBreakdown": "true"},
            timeout_s,
            clock,
            source="defillama_fees",
        )
        receipts.append(rcpt)
        protocols_doc = None
        try:
            protocols_doc, _ = _fetch_public_json(
                transport, DEFILLAMA_PROTOCOLS_URL, None, timeout_s, clock, source="defillama_protocols"
            )
        except (RecorderSecurityError, RecorderDataError):
            raise
        except RecorderError:
            notes.append("defillama_protocols_optional_unavailable")

        fees_stats: dict[str, Any] = {}
        revs, src_ts = normalize_defillama_protocol_fees(
            fees_doc, protocols_doc, receipt_ts_ms=rcpt, max_age_ms=cfg.defi_max_age_ms, stats=fees_stats
        )
        if fees_stats.get("skipped_incomplete_protocols"):
            skipped_counts["defillama_incomplete_protocols"] = int(fees_stats["skipped_incomplete_protocols"])
            notes.append(f"defillama_incomplete_protocols_skipped:{fees_stats['skipped_incomplete_protocols']}")
        source_clocks["defillama_fees"] = _clock_entry(
            src_ts, rcpt, clock_domain="source_event" if src_ts is not None else "receipt_only_untimestamped"
        )
        if not revs:
            errors.append(
                _make_error(
                    "defillama_fees",
                    "PARTIAL_NO_PROTOCOL_FEES",
                    "DeFiLlama fees returned zero valid protocol revenue rows",
                    url=DEFILLAMA_FEES_OVERVIEW_URL,
                )
            )
        else:
            protocol_revenues.extend(revs)
            required_ok["defillama_fees"] = True
    except RecorderError as exc:
        errors.append(_make_error("defillama_fees", exc.code, exc.message, url=DEFILLAMA_FEES_OVERVIEW_URL))

    # 2. Tether / Circle Stablecoin Treasury Supply Deltas (G2 Stream c: Mints)
    try:
        sc_doc, rcpt = _fetch_public_json(
            transport,
            DEFILLAMA_STABLECOINS_URL,
            {"includePrices": "true"},
            timeout_s,
            clock,
            source="defillama_stablecoins",
        )
        receipts.append(rcpt)
        deltas, mints, src_ts = normalize_stablecoin_treasury_deltas(
            sc_doc, receipt_ts_ms=rcpt, max_age_ms=cfg.mint_max_age_ms
        )
        source_clocks["defillama_stablecoins"] = _clock_entry(
            src_ts, rcpt, clock_domain="source_event" if src_ts is not None else "receipt_only_untimestamped"
        )
        if not deltas:
            errors.append(
                _make_error(
                    "defillama_stablecoins",
                    "PARTIAL_NO_STABLECOINS",
                    "DeFiLlama stablecoins returned neither Tether (USDT) nor Circle (USDC)",
                    url=DEFILLAMA_STABLECOINS_URL,
                )
            )
        else:
            stablecoin_deltas.extend(deltas)
            stablecoin_mints.extend(mints)
            required_ok["defillama_stablecoins"] = True
    except RecorderError as exc:
        errors.append(_make_error("defillama_stablecoins", exc.code, exc.message, url=DEFILLAMA_STABLECOINS_URL))

    # 3. H13 Korea / Upbit KRW Premium (corrupt payload degrades; unavailable notes gracefully)
    h13_corrupt = False
    try:
        upbit_doc, up_rcpt = _fetch_public_json(
            transport,
            UPBIT_TICKER_URL,
            {"markets": "KRW-BTC,KRW-ETH"},
            timeout_s,
            clock,
            source="upbit_krw_ticker",
        )
        bn_spot_doc, bn_rcpt = _fetch_public_json(
            transport,
            BINANCE_SPOT_TICKER_URL,
            None,
            timeout_s,
            clock,
            source="binance_spot_ticker",
        )
        h13_rcpt = max(up_rcpt, bn_rcpt)
        receipts.append(h13_rcpt)
        h13_rows, h13_src_ts = normalize_h13_korea_premium(
            upbit_doc, bn_spot_doc, receipt_ts_ms=h13_rcpt
        )
        source_clocks["upbit_h13_korea_premium"] = _clock_entry(
            h13_src_ts, h13_rcpt, clock_domain="source_event" if h13_src_ts is not None else "receipt_only_untimestamped"
        )
        calendar["h13_korea_premium_and_listings"] = h13_rows
    except (RecorderSecurityError, RecorderDataError) as exc:
        h13_corrupt = True
        errors.append(_make_error("upbit_h13_korea_premium", exc.code, exc.message, url=UPBIT_TICKER_URL))
    except RecorderError:
        notes.append("upbit_h13_korea_premium_unavailable")

    # 4. Optional public unlock / exchange / rebalance / expiry calendar (H9–H12)
    try:
        # Put this optional request behind the core feeds and reserve time to seal their result.
        emissions_timeout = min(2.0, timeout_s, deadline - time.monotonic() - 0.25)
        if emissions_timeout <= 0:
            raise RecorderError("TIMEOUT", "No budget left for the optional calendar")
        em_doc, rcpt = _fetch_public_json(
            transport, DEFILLAMA_EMISSIONS_URL, None, emissions_timeout, clock, source="defillama_emissions"
        )
        receipts.append(rcpt)
        cal, inflows, src_ts = normalize_flow_calendar_events(
            em_doc, receipt_ts_ms=rcpt, max_unlock_age_ms=cfg.unlock_max_age_ms
        )
        source_clocks["defillama_emissions"] = _clock_entry(
            src_ts, rcpt, clock_domain="source_event" if src_ts is not None else "receipt_only_untimestamped"
        )
        total_events = sum(len(v) for v in cal.values()) + len(inflows)
        if total_events == 0:
            emissions_source_status = "EMPTY"
            errors.append(
                _make_error(
                    "defillama_emissions",
                    "PARTIAL_EMPTY_CALENDAR",
                    "Public emissions/calendar endpoint returned zero events",
                    url=DEFILLAMA_EMISSIONS_URL,
                )
            )
        else:
            for k, v in cal.items():
                calendar[k] = v
            unlock_inflows.extend(inflows)
            required_ok["defillama_emissions"] = True
            emissions_source_status = "OK"
    except RecorderError as exc:
        unavailable = exc.code in {"HTTP_402", "TIMEOUT"}
        if unavailable and not isinstance(exc, (RecorderSecurityError, RecorderDataError)):
            emissions_unavailable = True
            emissions_source_status = f"UNAVAILABLE_{exc.code}"
            warnings.append(_make_error("defillama_emissions", exc.code, exc.message, url=DEFILLAMA_EMISSIONS_URL))
            notes.append(f"defillama_emissions_unavailable_{exc.code.lower()}")
        else:
            emissions_source_status = f"ERROR_{exc.code}"
            errors.append(_make_error("defillama_emissions", exc.code, exc.message, url=DEFILLAMA_EMISSIONS_URL))

    recorded_at_ms = _validate_clock_ms(clock(), "g2.recorded_at_ms")
    receipt_ts_ms = max(receipts) if receipts else recorded_at_ms
    observed_src_clocks = [
        entry["source_clock_ms"]
        for entry in source_clocks.values()
        if entry.get("source_clock_ms") is not None
    ]
    source_clock_ms = max(observed_src_clocks) if observed_src_clocks else None

    snapshot: dict[str, Any] | None = None
    all_required_ok = (
        required_ok["defillama_fees"]
        and required_ok["defillama_stablecoins"]
        and (required_ok["defillama_emissions"] or emissions_unavailable)
        and not h13_corrupt
    )
    if all_required_ok:
        try:
            g2_raw = thermal_and_onchain.evaluate_ground_truth_snapshot(
                receipt_ts_ms,
                unlock_inflows=unlock_inflows,
                stablecoin_mints=stablecoin_mints,
                protocol_revenues=protocol_revenues,
                g2_cfg=cfg,
            )
            g2_canonical = _canonicalize(g2_raw)
            if not thermal_and_onchain.verify_ground_truth_snapshot(g2_canonical):
                raise RecorderDataError("G2_VERIFY_FAILED", "Inner thermal_and_onchain snapshot failed verification")

            outer: dict[str, Any] = {
                "schema": GROUND_TRUTH_FLOWS_SCHEMA,
                "paper_shadow_only": PAPER_SHADOW_ONLY,
                "live_order_capable": LIVE_ORDER_CAPABLE,
                "read_only_public_data": READ_ONLY_PUBLIC_DATA,
                "execution_mode": EXECUTION_MODE,
                "decision_ts_ms": receipt_ts_ms,
                "recorded_at_ms": recorded_at_ms,
                "receipt_ts_ms": receipt_ts_ms,
                "source_clock_ms": source_clock_ms,
                "clock_skew_ms": (receipt_ts_ms - source_clock_ms) if source_clock_ms is not None else None,
                "ground_truth_schema": thermal_and_onchain.SCHEMA,
                "ground_truth_snapshot": g2_canonical,
                "stablecoin_treasury_deltas": _canonicalize(stablecoin_deltas),
                "flow_calendar_h9_h13": _canonicalize(calendar),
                "summary": {
                    "protocol_count": len(protocol_revenues),
                    "cold_roof_short_tokens": list(g2_canonical["g2_onchain_thermal"]["protocol_reality"]["active_short_tokens"]),
                    "stablecoin_mint_signal": g2_canonical["g2_onchain_thermal"]["stablecoin_mints"]["signal"],
                    "coupling_12_g2_x_m5_shorts": list(g2_canonical["coupling_12_g2_x_m5_high_conviction_shorts"]),
                    "emissions_source_status": emissions_source_status,
                    "h9_event_count": len(calendar["h9_unlock_tge_events"]),
                    "h10_event_count": len(calendar["h10_spot_delisting_events"]),
                    "h11_event_count": len(calendar["h11_index_rebalance_events"]),
                    "h12_pin_count": len(calendar["h12_deribit_expiry_pins"]),
                    "h13_korea_premium_count": len(calendar["h13_korea_premium_and_listings"]),
                },
            }
            outer["snapshot_sha256"] = sha256_canonical(outer)
            if verify_ground_truth_flows_snapshot(outer):
                snapshot = outer
            else:
                errors.append(
                    _make_error(
                        "ground_truth_flows",
                        "SNAPSHOT_VERIFICATION_FAILED",
                        "Built ground_truth_flows snapshot failed verify_ground_truth_flows_snapshot()",
                    )
                )
        except Exception as exc:
            errors.append(_make_error("ground_truth_flows", "ENGINE_BUILD_ERROR", str(exc)))

    status = "OK" if snapshot is not None else "DEGRADED"
    manifest = build_record_manifest(
        recorder=RECORDER_CANONICAL_NAMES["g2"],
        status=status,
        data_contract=GROUND_TRUTH_FLOWS_SCHEMA,
        recorded_at_ms=recorded_at_ms,
        receipt_ts_ms=receipt_ts_ms,
        source_clock_ms=source_clock_ms,
        source_clocks_by_feed=source_clocks,
        snapshot=snapshot,
        errors=errors,
        notes=notes,
    )
    snap_path = (Path(out_dir) / RECORDER_SNAPSHOT_FILES["g2"]) if out_dir is not None else None
    jsonl_path = (Path(data_dir) / RECORDER_JSONL_FILES["g2"]) if data_dir is not None else None
    action, jsonl_written = _persist_recorder_outputs(
        status=status,
        snapshot=snapshot,
        manifest=manifest,
        snapshot_path=snap_path,
        jsonl_path=jsonl_path,
        dry_run=dry_run,
    )
    return {
        "recorder_id": "g2",
        "recorder": RECORDER_CANONICAL_NAMES["g2"],
        "status": status,
        "valid": status == "OK",
        "action": action,
        "jsonl_appended": jsonl_written,
        "snapshot_path": snap_path.as_posix() if snap_path is not None else None,
        "jsonl_path": jsonl_path.as_posix() if jsonl_path is not None else None,
        "data_contract": GROUND_TRUTH_FLOWS_SCHEMA,
        "data_contract_sha256": manifest["data_contract_sha256"],
        "snapshot_sha256": manifest["snapshot_sha256"],
        "recorded_at_ms": recorded_at_ms,
        "receipt_ts_ms": receipt_ts_ms,
        "source_clock_ms": source_clock_ms,
        "clock_skew_ms": manifest["clock_skew_ms"],
        "source_clocks_by_feed": source_clocks,
        "required_sources_ok": required_ok,
        "emissions_source_status": emissions_source_status,
        "snapshot": snapshot,
        "manifest": manifest,
        "errors": errors,
        "warnings": warnings,
        "skipped_counts": skipped_counts,
        "notes": notes,
    }


# --------------------------------------------------------------------------- deterministic offline sample transport
def build_sample_transport(base_ts_ms: int = SAMPLE_RECEIPT_TS_MS) -> TransportFn:
    """Build deterministic offline mock transport(url, params, timeout_s) for --sample and tests.

    All sample payloads carry genuine source timestamps strictly earlier than `base_ts_ms`
    so clock separation (`source_clock_ms < receipt_ts_ms`) and point-in-time causality
    (`forecast_run_utc < decision_ts_ms`) are verified end-to-end offline.
    """
    now_ms = _validate_clock_ms(base_ts_ms, "base_ts_ms")
    dt_now = _EPOCH_UTC + timedelta(milliseconds=now_ms)
    target_date_utc = dt_now.strftime("%Y-%m-%d")
    forecast_run_ms = now_ms - 4 * _MS_PER_HOUR
    forecast_avail_ms = forecast_run_ms + 3 * _MS_PER_HOUR
    forecast_run_utc = (_EPOCH_UTC + timedelta(milliseconds=forecast_run_ms)).strftime("%Y-%m-%dT%H:%M:%SZ")
    settlement_ts_ms = now_ms + 12 * _MS_PER_HOUR

    # Expiry ~90 days ahead at 08:00 UTC for Deribit linear European boxes
    exp_dt = (dt_now + timedelta(days=90)).replace(hour=8, minute=0, second=0, microsecond=0)
    mon_names = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")
    exp_tag = f"{exp_dt.day}{mon_names[exp_dt.month - 1]}{exp_dt.year % 100:02d}"
    deribit_src_ms = now_ms - 4_000
    binance_src_ms = now_ms - 3_000
    defi_src_ms = now_ms - 30_000
    quote_src_ms = now_ms - 5_000
    g2_src_ms = now_ms - 1_800_000

    # Friday expiry for H12 pin
    days_to_fri = (4 - dt_now.weekday()) % 7 or 7
    fri_exp_ms = int((dt_now + timedelta(days=days_to_fri)).replace(hour=8, minute=0, second=0, microsecond=0).timestamp()) * 1000

    deribit_payload = {
        "jsonrpc": "2.0",
        "usOut": deribit_src_ms * 1000,
        "result": [
            # BTC_USDC 3m linear European box (K1=70000, K2=110000, width=40000, implied ~5.0% mid APR)
            {
                "instrument_name": f"BTC_USDC-{exp_tag}-70000-C",
                "quote_currency": "USDC",
                "settlement_currency": "USDC",
                "exercise_style": "EUROPEAN",
                "is_linear": True,
                "bid_price": "23640",
                "ask_price": "23660",
                "underlying_price": "91500",
                "open_interest": "25",
                "creation_timestamp": deribit_src_ms,
            },
            {
                "instrument_name": f"BTC_USDC-{exp_tag}-70000-P",
                "quote_currency": "USDC",
                "settlement_currency": "USDC",
                "exercise_style": "EUROPEAN",
                "is_linear": True,
                "bid_price": "1880",
                "ask_price": "1900",
                "underlying_price": "91500",
                "open_interest": "25",
                "creation_timestamp": deribit_src_ms,
            },
            {
                "instrument_name": f"BTC_USDC-{exp_tag}-110000-C",
                "quote_currency": "USDC",
                "settlement_currency": "USDC",
                "exercise_style": "EUROPEAN",
                "is_linear": True,
                "bid_price": "2140",
                "ask_price": "2160",
                "underlying_price": "91500",
                "open_interest": "25",
                "creation_timestamp": deribit_src_ms,
            },
            {
                "instrument_name": f"BTC_USDC-{exp_tag}-110000-P",
                "quote_currency": "USDC",
                "settlement_currency": "USDC",
                "exercise_style": "EUROPEAN",
                "is_linear": True,
                "bid_price": "19893.30",
                "ask_price": "19913.30",
                "underlying_price": "91500",
                "open_interest": "25",
                "creation_timestamp": deribit_src_ms,
            },
            # ETH_USDC 3m linear European box (K1=2000, K2=4000, width=2000, implied ~5.1% mid APR)
            {
                "instrument_name": f"ETH_USDC-{exp_tag}-2000-C",
                "quote_currency": "USDC",
                "settlement_currency": "USDC",
                "exercise_style": "EUROPEAN",
                "is_linear": True,
                "bid_price": "1159",
                "ask_price": "1161",
                "underlying_price": "3100",
                "open_interest": "150",
                "creation_timestamp": deribit_src_ms,
            },
            {
                "instrument_name": f"ETH_USDC-{exp_tag}-2000-P",
                "quote_currency": "USDC",
                "settlement_currency": "USDC",
                "exercise_style": "EUROPEAN",
                "is_linear": True,
                "bid_price": "49",
                "ask_price": "51",
                "underlying_price": "3100",
                "open_interest": "150",
                "creation_timestamp": deribit_src_ms,
            },
            {
                "instrument_name": f"ETH_USDC-{exp_tag}-4000-C",
                "quote_currency": "USDC",
                "settlement_currency": "USDC",
                "exercise_style": "EUROPEAN",
                "is_linear": True,
                "bid_price": "84",
                "ask_price": "86",
                "underlying_price": "3100",
                "open_interest": "150",
                "creation_timestamp": deribit_src_ms,
            },
            {
                "instrument_name": f"ETH_USDC-{exp_tag}-4000-P",
                "quote_currency": "USDC",
                "settlement_currency": "USDC",
                "exercise_style": "EUROPEAN",
                "is_linear": True,
                "bid_price": "949.18",
                "ask_price": "951.18",
                "underlying_price": "3100",
                "open_interest": "150",
                "creation_timestamp": deribit_src_ms,
            },
        ],
    }

    defillama_yields_payload = {
        "status": "success",
        "timestamp": defi_src_ms,
        "data": [
            {
                "project": "aave-v3",
                "chain": "Ethereum",
                "symbol": "USDC",
                "tvlUsd": "1250000000",
                "apyBase": "5.40",
                "apyBaseBorrow": "6.80",
                "totalSupplyUsd": "1500000000",
                "totalBorrowUsd": "1237500000",
                "timestamp": defi_src_ms,
            },
            {
                "project": "morpho-blue",
                "chain": "Ethereum",
                "symbol": "USDC",
                "tvlUsd": "420000000",
                "apyBase": "6.15",
                "apyBaseBorrow": "7.10",
                "totalSupplyUsd": "500000000",
                "totalBorrowUsd": "430000000",
                "timestamp": defi_src_ms,
            },
            {
                "project": "kamino-lend",
                "chain": "Solana",
                "symbol": "USDC",
                "tvlUsd": "310000000",
                "apyBase": "6.40",
                "apyBaseBorrow": "7.90",
                "totalSupplyUsd": "370000000",
                "totalBorrowUsd": "310800000",
                "timestamp": defi_src_ms,
            },
            {
                "project": "ethena-usde",
                "chain": "Ethereum",
                "symbol": "sUSDe",
                "tvlUsd": "2100000000",
                "apyBase": "9.85",
                "timestamp": defi_src_ms,
            },
        ],
    }

    hl_meta_payload = [
        {"universe": [{"name": "BTC"}, {"name": "ETH"}, {"name": "SOL"}, {"name": "HYPE"}]},
        [
            {"funding": "0.000022", "markPx": "91500", "openInterest": "24000", "time": now_ms - 2_000},
            {"funding": "0.000018", "markPx": "3100", "openInterest": "180000", "time": now_ms - 2_000},
            {"funding": "0.000025", "markPx": "185", "openInterest": "1200000", "time": now_ms - 2_000},
            {"funding": "0.000030", "markPx": "28.5", "openInterest": "9500000", "time": now_ms - 2_000},
        ],
    ]

    binance_premium_payload = [
        {"symbol": "BTCUSDT", "markPrice": "91520", "indexPrice": "91500", "lastFundingRate": "0.000120", "time": binance_src_ms},
        {"symbol": "ETHUSDT", "markPrice": "3102", "indexPrice": "3100", "lastFundingRate": "0.000105", "time": binance_src_ms},
        {"symbol": "SOLUSDT", "markPrice": "185.2", "indexPrice": "185.0", "lastFundingRate": "0.000140", "time": binance_src_ms},
        {
            "symbol": "BTCUSDT_270227",
            "markPrice": "93650",
            "indexPrice": "91500",
            "deliveryDate": int(exp_dt.timestamp()) * 1000,
            "time": binance_src_ms,
        },
    ]
    binance_funding_info_payload = [
        {"symbol": "BTCUSDT", "fundingIntervalHours": 8},
        {"symbol": "ETHUSDT", "fundingIntervalHours": 8},
        {"symbol": "SOLUSDT", "fundingIntervalHours": 4},
    ]
    sofr_payload = {"refRates": [{"effectiveDate": target_date_utc, "percentRate": "4.30"}]}
    tbill_payload = {"data": [{"record_date": target_date_utc, "security_desc": "Treasury Bills", "avg_interest_rate_amt": "4.20"}]}

    polymarket_weather_payload = {
        "markets": [
            {
                "market_id": f"PM_KNYC_TMAX_{target_date_utc.replace('-', '')}",
                "station_id": "KNYC",
                "metric": "TMAX_F",
                "target_date_utc": target_date_utc,
                "settlement_ts_ms": settlement_ts_ms,
                "buckets": [
                    {
                        "bucket_id": "lt_70",
                        "lower_bound": None,
                        "upper_bound": "70",
                        "yes_ask": "0.18",
                        "no_ask": "0.84",
                        "yes_liquidity_usd": "850",
                        "no_liquidity_usd": "850",
                        "yes_fee": "0.01",
                        "no_fee": "0.01",
                        "quote_ts_ms": quote_src_ms,
                    },
                    {
                        "bucket_id": "70_to_74",
                        "lower_bound": "70",
                        "upper_bound": "74",
                        "yes_ask": "0.36",
                        "no_ask": "0.66",
                        "yes_liquidity_usd": "1250",
                        "no_liquidity_usd": "1250",
                        "yes_fee": "0.01",
                        "no_fee": "0.01",
                        "quote_ts_ms": quote_src_ms,
                    },
                    {
                        "bucket_id": "ge_74",
                        "lower_bound": "74",
                        "upper_bound": None,
                        "yes_ask": "0.46",
                        "no_ask": "0.56",
                        "yes_liquidity_usd": "950",
                        "no_liquidity_usd": "950",
                        "yes_fee": "0.01",
                        "no_fee": "0.01",
                        "quote_ts_ms": quote_src_ms,
                    },
                ],
            }
        ]
    }
    kalshi_weather_payload = {
        "markets": [
            {
                "event_ticker": f"KXHIGHCHI-{target_date_utc.replace('-', '')}",
                "station_id": "KORD",
                "metric": "TMAX_F",
                "target_date_utc": target_date_utc,
                "close_time": settlement_ts_ms,
                "buckets": [
                    {
                        "ticker": "lt_52",
                        "floor_strike": None,
                        "cap_strike": "52",
                        "yes_ask": "24",
                        "no_ask": "78",
                        "price_unit": "cents",
                        "liquidity_dollars": "700",
                        "yes_fee": "0.02",
                        "no_fee": "0.02",
                        "quote_ts_ms": quote_src_ms,
                    },
                    {
                        "ticker": "52_to_56",
                        "floor_strike": "52",
                        "cap_strike": "56",
                        "yes_ask": "42",
                        "no_ask": "60",
                        "price_unit": "cents",
                        "liquidity_dollars": "900",
                        "yes_fee": "0.02",
                        "no_fee": "0.02",
                        "quote_ts_ms": quote_src_ms,
                    },
                    {
                        "ticker": "ge_56",
                        "floor_strike": "56",
                        "cap_strike": None,
                        "yes_ask": "35",
                        "no_ask": "67",
                        "price_unit": "cents",
                        "liquidity_dollars": "650",
                        "yes_fee": "0.02",
                        "no_fee": "0.02",
                        "quote_ts_ms": quote_src_ms,
                    },
                ],
            }
        ]
    }

    def _ensemble_payload(st_id: str) -> dict[str, Any]:
        if st_id == "KNYC":
            gfs = [str(69 + (k % 7)) for k in range(31)]
            ecmwf = [str(70 + (k % 6)) for k in range(51)]
        else:
            gfs = [str(50 + (k % 8)) for k in range(31)]
            ecmwf = [str(51 + (k % 7)) for k in range(51)]
        return {
            "station_id": st_id,
            "forecast_run_utc": forecast_run_utc,
            "forecast_available_ts_ms": forecast_avail_ms,
            "models": [
                {
                    "model_name": "NOAA_GFS",
                    "station_id": st_id,
                    "metric": "TMAX_F",
                    "forecast_run_utc": forecast_run_utc,
                    "forecast_available_ts_ms": forecast_avail_ms,
                    "target_date_utc": target_date_utc,
                    "member_values": gfs,
                    "weight": "0.45",
                },
                {
                    "model_name": "ECMWF_ENS",
                    "station_id": st_id,
                    "metric": "TMAX_F",
                    "forecast_run_utc": forecast_run_utc,
                    "forecast_available_ts_ms": forecast_avail_ms,
                    "target_date_utc": target_date_utc,
                    "member_values": ecmwf,
                    "weight": "0.55",
                },
            ],
        }

    defillama_fees_payload = {
        "timestamp": g2_src_ms,
        "protocols": [
            {
                "name": "RotSwap",
                "slug": "rotswap",
                "token": "ROTX",
                "total7d": "300000",
                "total30d": "3857142.86",
                "revenue7d": "100000",
                "revenue30d": "1714285.71",
                "price_7d_return_pct": "0.32",
                "fdv_usd": "450000000",
                "tvl_usd": "25000000",
                "event_ts_ms": g2_src_ms,
            },
            {
                "name": "Aave V3",
                "slug": "aave-v3",
                "token": "AAVE",
                "total7d": "14200000",
                "total30d": "58000000",
                "revenue7d": "2400000",
                "revenue30d": "9600000",
                "price_7d_return_pct": "0.06",
                "fdv_usd": "3100000000",
                "tvl_usd": "18500000000",
                "event_ts_ms": g2_src_ms,
            },
        ],
    }
    defillama_protocols_payload = [
        {"slug": "rotswap", "symbol": "ROTX", "tvl": "25000000", "fdv": "450000000", "change_7d": "32"},
        {"slug": "aave-v3", "symbol": "AAVE", "tvl": "18500000000", "fdv": "3100000000", "change_7d": "6"},
    ]
    defillama_stablecoins_payload = {
        "timestamp": g2_src_ms,
        "peggedAssets": [
            {
                "symbol": "USDT",
                "name": "Tether",
                "price": "1.0001",
                "circulating": {"peggedUSD": "134800000000"},
                "circulatingPrevDay": {"peggedUSD": "134000000000"},
                "cex_inflow_share": "0.70",
                "event_ts_ms": g2_src_ms,
            },
            {
                "symbol": "USDC",
                "name": "USD Coin",
                "price": "1.0000",
                "circulating": {"peggedUSD": "42200000000"},
                "circulatingPrevDay": {"peggedUSD": "42000000000"},
                "cex_inflow_share": "0.55",
                "event_ts_ms": g2_src_ms,
            },
        ],
    }
    defillama_emissions_payload = {
        "timestamp": g2_src_ms,
        "emissions": [
            {
                "event_id": "h9_rotx_unlock_01",
                "coin": "ROTX",
                "event_type": "AIRDROP_UNLOCK",
                "announced_at_ms": now_ms - 48 * _MS_PER_HOUR,
                "tge_timestamp_ms": now_ms + 24 * _MS_PER_HOUR,
                "entry_price": "4.50",
                "unlock_supply_pct_float": "0.12",
                "unlock_notional_usd": "18000000",
                "adv_24h_usd": "35000000",
                "orderbook_depth_usd": "450000",
                "hl_funding_rate_hourly": "0.000015",
                "premarket_premium_pct": "0.04",
            }
        ],
        "h10_spot_delisting_events": [
            {
                "event_id": "h10_oldx_spot_delist",
                "coin": "OLDX",
                "cex_venue": "binance",
                "delisting_kind": "SPOT",
                "announced_at_ms": now_ms - 6 * _MS_PER_HOUR,
                "effective_at_ms": now_ms + 72 * _MS_PER_HOUR,
                "affected_spot_volume_share": "0.42",
                "hl_perp_open": True,
            }
        ],
        "h11_index_rebalance_events": [
            {
                "event_id": "h11_sp500_add_01",
                "coin": "XYZ:PLTR",
                "index_name": "SP500",
                "asset_class": "EQUITY",
                "announced_at_ms": now_ms - 24 * _MS_PER_HOUR,
                "effective_at_ms": now_ms + 96 * _MS_PER_HOUR,
                "delta_weight": "0.0025",
                "passive_flow_usd": "420000000",
            }
        ],
        "h12_deribit_expiry_pins": [
            {
                "underlying": "BTC",
                "expiry_ms": fri_exp_ms,
                "source_clock_ms": deribit_src_ms,
                "strikes": [
                    {"strike_price": "90000", "call_oi_contracts": "4200", "put_oi_contracts": "3900"},
                    {"strike_price": "92000", "call_oi_contracts": "6800", "put_oi_contracts": "6500"},
                    {"strike_price": "95000", "call_oi_contracts": "5100", "put_oi_contracts": "2400"},
                ],
            }
        ],
        "g2_unlock_cex_inflows": [
            {
                "event_id": "u_rotx_vc_01",
                "token": "ROTX",
                "wallet_label": "vc_wallet_1",
                "wallet_role": "VC",
                "cex_destination": "binance",
                "inflow_usd": "1800000",
                "circulating_mcap_usd": "90000000",
                "daily_volume_usd": "15000000",
                "upcoming_unlock_pct_supply": "0.04",
                "hours_to_unlock": "24",
                "event_ts_ms": g2_src_ms,
            }
        ],
    }
    upbit_payload = [
        {"market": "KRW-BTC", "trade_price": "129360000", "usdkrw_rate": "1380", "timestamp": binance_src_ms},
        {"market": "KRW-ETH", "trade_price": "4380000", "usdkrw_rate": "1380", "timestamp": binance_src_ms},
    ]
    binance_spot_payload = [
        {"symbol": "BTCUSDT", "price": "91500"},
        {"symbol": "ETHUSDT", "price": "3100"},
    ]

    routes: dict[str, Any] = {
        DERIBIT_BOOK_SUMMARY_URL: deribit_payload,
        DEFILLAMA_YIELDS_URL: defillama_yields_payload,
        HL_INFO_URL: hl_meta_payload,
        BINANCE_PREMIUM_INDEX_URL: binance_premium_payload,
        BINANCE_FUNDING_INFO_URL: binance_funding_info_payload,
        NYFED_SOFR_URL: sofr_payload,
        TREASURY_RATES_URL: tbill_payload,
        POLYMARKET_GAMMA_MARKETS_URL: polymarket_weather_payload,
        KALSHI_MARKETS_URL: kalshi_weather_payload,
        DEFILLAMA_FEES_OVERVIEW_URL: defillama_fees_payload,
        DEFILLAMA_PROTOCOLS_URL: defillama_protocols_payload,
        DEFILLAMA_STABLECOINS_URL: defillama_stablecoins_payload,
        DEFILLAMA_EMISSIONS_URL: defillama_emissions_payload,
        UPBIT_TICKER_URL: upbit_payload,
        BINANCE_SPOT_TICKER_URL: binance_spot_payload,
    }

    def _sample_transport(url: str, params: Mapping[str, Any] | None = None, timeout_s: float = DEFAULT_TIMEOUT_S) -> Any:
        validate_public_url(url, params=params)
        _validate_timeout(timeout_s)
        if url == OPEN_METEO_ENSEMBLE_URL:
            st_id = str((params or {}).get("station_id") or "KNYC").strip().upper()
            return _ensemble_payload(st_id)
        if url in routes:
            return routes[url]
        raise RecorderError("SAMPLE_ROUTE_MISSING", f"No sample payload registered for {redact_url(url)}")

    return _sample_transport


# --------------------------------------------------------------------------- unified suite orchestrator
def parse_recorder_selection(raw: str | Sequence[str]) -> tuple[str, ...]:
    """Normalize a comma-separated string or sequence into canonical ordered recorder IDs."""
    if isinstance(raw, str):
        tokens = [t.strip().lower() for t in raw.split(",") if t.strip()]
    else:
        tokens = [str(t).strip().lower() for t in raw if str(t).strip()]
    if not tokens:
        raise ValueError("recorders selection must be non-empty")
    if tokens == ["all"]:
        return RECORDER_IDS
    resolved: list[str] = []
    for tok in tokens:
        if tok == "all":
            for rid in RECORDER_IDS:
                if rid not in resolved:
                    resolved.append(rid)
            continue
        rid = RECORDER_ALIASES.get(tok)
        if rid is None:
            raise ValueError(f"Unknown recorder {tok!r}; choose from {','.join(RECORDER_IDS)} or 'all'")
        if rid not in resolved:
            resolved.append(rid)
    return tuple(resolved)


def run_master_recorders(
    *,
    recorders: Sequence[str] = RECORDER_IDS,
    transport: TransportFn | None = None,
    clock: ClockFn | None = None,
    out_dir: Path | str = Path("state/paper"),
    data_dir: Path | str = Path("data/recorders"),
    timeout_s: float = DEFAULT_TIMEOUT_S,
    sample: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Run all selected public data recorders in isolation and emit a signed suite status report."""
    selected = parse_recorder_selection(recorders)
    _validate_timeout(timeout_s)
    out_path = Path(out_dir)
    data_path = Path(data_dir)

    if sample:
        active_transport = transport if transport is not None else build_sample_transport(SAMPLE_RECEIPT_TS_MS)
        active_clock: ClockFn = clock if clock is not None else (lambda: SAMPLE_RECEIPT_TS_MS)
    else:
        active_transport = transport if transport is not None else default_public_transport
        active_clock = clock if clock is not None else wall_clock_ms

    dispatch: Mapping[str, Callable[..., dict[str, Any]]] = {
        "r1": record_usd_rate_map,
        "i2": record_weather_markets,
        "g2": record_ground_truth_and_flows,
    }

    outcomes: dict[str, dict[str, Any]] = {}
    succeeded: list[str] = []
    degraded: list[str] = []

    for rid in selected:
        fn = dispatch[rid]
        try:
            res = fn(
                transport=active_transport,
                clock=active_clock,
                out_dir=out_path,
                data_dir=data_path,
                timeout_s=timeout_s,
                dry_run=dry_run,
            )
        except Exception as exc:
            now_ms = _validate_clock_ms(active_clock(), "suite.error_clock_ms")
            res = {
                "recorder_id": rid,
                "recorder": RECORDER_CANONICAL_NAMES[rid],
                "status": "DEGRADED",
                "valid": False,
                "action": "recorder_exception",
                "jsonl_appended": False,
                "snapshot_path": (out_path / RECORDER_SNAPSHOT_FILES[rid]).as_posix(),
                "jsonl_path": (data_path / RECORDER_JSONL_FILES[rid]).as_posix(),
                "data_contract": None,
                "data_contract_sha256": None,
                "snapshot_sha256": None,
                "recorded_at_ms": now_ms,
                "receipt_ts_ms": now_ms,
                "source_clock_ms": None,
                "clock_skew_ms": None,
                "source_clocks_by_feed": {},
                "snapshot": None,
                "manifest": None,
                "errors": [_make_error(rid, "RECORDER_EXCEPTION", f"{type(exc).__name__}: {exc}")],
                "notes": [],
            }
        outcomes[rid] = res
        if res["valid"]:
            succeeded.append(rid)
        else:
            degraded.append(rid)

    recorded_at_ms = _validate_clock_ms(active_clock(), "suite.recorded_at_ms")
    compact_recorders: dict[str, dict[str, Any]] = {}
    for rid, res in outcomes.items():
        compact_recorders[rid] = {
            "recorder": res["recorder"],
            "status": res["status"],
            "valid": res["valid"],
            "action": res["action"],
            "jsonl_appended": res["jsonl_appended"],
            "snapshot_path": res["snapshot_path"],
            "jsonl_path": res["jsonl_path"],
            "data_contract": res["data_contract"],
            "data_contract_sha256": res["data_contract_sha256"],
            "snapshot_sha256": res["snapshot_sha256"],
            "recorded_at_ms": res["recorded_at_ms"],
            "receipt_ts_ms": res["receipt_ts_ms"],
            "source_clock_ms": res["source_clock_ms"],
            "clock_skew_ms": res["clock_skew_ms"],
            "error_count": len(res["errors"]),
            "errors": res["errors"][:10],
            "notes": res["notes"],
        }

    suite_report: dict[str, Any] = {
        "schema": SCHEMA,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "read_only_public_data": READ_ONLY_PUBLIC_DATA,
        "execution_mode": EXECUTION_MODE,
        "recorded_at_ms": recorded_at_ms,
        "sample_mode": bool(sample),
        "dry_run": bool(dry_run),
        "out_dir": out_path.as_posix(),
        "data_dir": data_path.as_posix(),
        "requested": list(selected),
        "succeeded": succeeded,
        "degraded": degraded,
        "all_ok": len(degraded) == 0,
        "recorders": compact_recorders,
    }
    suite_report["suite_sha256"] = sha256_canonical(suite_report)

    if not dry_run:
        write_json_atomic(out_path / SUITE_STATUS_FILE, suite_report)

    return suite_report
