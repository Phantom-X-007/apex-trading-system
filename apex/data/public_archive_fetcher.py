"""APEX Data-Lake Public Historical Archive Fetcher (Pure Lane A, Read-Only Public Data).

Fetches reachable zero-key public historical datasets into local `data/` with strict zero-trust
controls and clean deterministic offline fallback (`AWAITING_EXTERNAL_VENUE_DATA`):
  - **Bybit**: public funding history & kline archives (`api.bybit.com`) -> `cross_venue`, `funding_exits`, H5–H7, R1.
  - **OKX**: public funding history & candle archives (`www.okx.com`) -> `cross_venue`, H5–H7, R1
    (gracefully records `AWAITING_EXTERNAL_VENUE_DATA` when OKX is blocked on this PC; a block is reported, never routed around).
  - **Deribit**: public instruments, options book summary & historical volatility (`www.deribit.com`)
    -> `vol_premium_deribit` (14C #4) and R1/R2 linear USDC box spread.
  - **NOAA**: public station weather observations (`api.weather.gov`) -> I2 Weather Markets desk.
  - **STAC (Planetary Computer)**: Landsat/ECOSTRESS/Sentinel-2 STAC search (`planetarycomputer.microsoft.com`)
    -> G1 AI Data-Center Thermal tracker.

Hard invariants:
  - `PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`, `READ_ONLY_PUBLIC_DATA = True`.
  - Zero `apex.live` imports, zero API keys/secrets/credentials, zero signing imports.
  - Strict HTTPS-only host allowlist, zero redirects (prevents SSRF open-redirect bypass),
    strict timeout bounds `[1.0s, 30.0s]`, hard response byte limit (`25 MiB`), strict path
    traversal confinement inside `data_dir`, atomic writes (`mkstemp` + `fsync` + `os.replace`).
  - Exact `decimal.Decimal` wire serialization (zero raw floats in saved archive JSON or manifest),
    fail-closed on `NaN`/`Inf`/malformed payloads, canonical `content_sha256` & `snapshot_sha256`
    manifest sealing.

NOTE: Never commit downloaded binary/market archive files into git!
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import ipaddress
import json
import os
import tempfile
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit

PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
READ_ONLY_PUBLIC_DATA: bool = True
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
SCHEMA: str = "apex.data.public_archive_fetcher.v1"

STATUS_FETCHED: str = "FETCHED"
STATUS_AWAITING_EXTERNAL_VENUE_DATA: str = "AWAITING_EXTERNAL_VENUE_DATA"

MIN_TIMEOUT_S: Decimal = Decimal("1.0")
MAX_TIMEOUT_S: Decimal = Decimal("30.0")
DEFAULT_TIMEOUT_S: Decimal = Decimal("8.0")
MAX_RESPONSE_BYTES: int = 25 * 1024 * 1024  # 25 MiB hard cap

PUBLIC_ARCHIVE_HOST_ALLOWLIST: frozenset[str] = frozenset({
    "api.bybit.com",
    "public.bybit.com",
    "www.okx.com",
    "static.okx.com",
    "www.deribit.com",
    "history.deribit.com",
    "api.weather.gov",
    "www.ncei.noaa.gov",
    "nomads.ncep.noaa.gov",
    "planetarycomputer.microsoft.com",
})

BYBIT_FUNDING_URL: str = "https://api.bybit.com/v5/market/funding/history"
BYBIT_KLINE_URL: str = "https://api.bybit.com/v5/market/kline"
OKX_FUNDING_URL: str = "https://www.okx.com/api/v5/public/funding-rate-history"
OKX_KLINE_URL: str = "https://www.okx.com/api/v5/market/history-candles"
DERIBIT_INSTRUMENTS_URL: str = "https://www.deribit.com/api/v2/public/get_instruments"
DERIBIT_BOOK_SUMMARY_URL: str = "https://www.deribit.com/api/v2/public/get_book_summary_by_currency"
DERIBIT_HIST_VOL_URL: str = "https://www.deribit.com/api/v2/public/get_historical_volatility"
NOAA_STATION_OBS_BASE_URL: str = "https://api.weather.gov/stations"
STAC_SEARCH_URL: str = "https://planetarycomputer.microsoft.com/api/stac/v1/search"

STAC_POST_URLS: frozenset[str] = frozenset({STAC_SEARCH_URL})

_Q8 = Decimal("0.00000001")
_USER_AGENT: str = "APEX-PublicArchiveFetcher/1.0 (read-only research)"


class ArchiveFetchError(ValueError):
    """Fail-closed validation or security error in public archive fetcher."""


TransportFn = Callable[[str, str, Mapping[str, Any] | None, float], bytes]


# ---------------------------------------------------------------------------
# Strict URL allowlist, timeout, path & JSON safety helpers
# ---------------------------------------------------------------------------


def validate_public_archive_url(url: str, *, method: str = "GET") -> str:
    """Validate URL strictly against HTTPS-only, no-credentials, no-IP-literal, exact host allowlist."""
    if not isinstance(url, str) or not url.strip():
        raise ArchiveFetchError("URL must be a non-empty string")
    clean = url.strip()
    if any(ch.isspace() for ch in clean):
        raise ArchiveFetchError("URL must not contain whitespace")
    parts = urlsplit(clean)
    if parts.scheme.lower() != "https":
        raise ArchiveFetchError(f"Only HTTPS URLs are permitted (got scheme={parts.scheme!r})")
    if parts.username is not None or parts.password is not None:
        raise ArchiveFetchError("Credentials embedded in URL are forbidden")
    if parts.port is not None and parts.port != 443:
        raise ArchiveFetchError(f"Non-443 port rejected: {parts.port}")
    host = (parts.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise ArchiveFetchError("URL missing hostname")
    try:
        ipaddress.ip_address(host)
        raise ArchiveFetchError(f"Raw IP literal rejected: {host}")
    except ValueError:
        pass
    if host not in PUBLIC_ARCHIVE_HOST_ALLOWLIST:
        raise ArchiveFetchError(f"Host {host!r} is NOT in PUBLIC_ARCHIVE_HOST_ALLOWLIST")
    m = method.strip().upper()
    if m not in {"GET", "POST"}:
        raise ArchiveFetchError(f"Unsupported HTTP method: {method!r}")
    if m == "POST" and clean.split("?", 1)[0] not in STAC_POST_URLS:
        raise ArchiveFetchError(f"POST only allowed for reviewed STAC search endpoints (got {clean!r})")
    return clean


def validate_timeout_s(timeout_s: Decimal | int | str | float) -> float:
    """Enforce strict timeout bounds [1.0s, 30.0s], rejecting bool/NaN/Inf/out-of-range."""
    if isinstance(timeout_s, bool):
        raise ArchiveFetchError("timeout_s cannot be bool")
    try:
        d = Decimal(str(timeout_s))
    except (InvalidOperation, ValueError) as exc:
        raise ArchiveFetchError(f"invalid timeout_s: {timeout_s!r}") from exc
    if not d.is_finite():
        raise ArchiveFetchError("timeout_s must be finite")
    if d < MIN_TIMEOUT_S or d > MAX_TIMEOUT_S:
        raise ArchiveFetchError(f"timeout_s={d} outside allowed bounds [{MIN_TIMEOUT_S}, {MAX_TIMEOUT_S}]")
    return float(d)


def _safe_archive_path(data_dir: Path, *rel_parts: str) -> Path:
    """Confine archive target path strictly within `data_dir` (blocks path traversal)."""
    base = data_dir.resolve()
    candidate = base
    for part in rel_parts:
        clean = str(part).strip()
        if not clean or "/" in clean or "\\" in clean or clean in {".", ".."} or ".." in clean:
            raise ArchiveFetchError(f"invalid archive path segment: {part!r}")
        candidate = candidate / clean
    resolved = candidate.resolve()
    try:
        resolved.relative_to(base)
    except ValueError as exc:
        raise ArchiveFetchError(f"archive path escapes data_dir: {resolved}") from exc
    return resolved


def _dec_str_any(value: Any, field: str) -> str:
    if isinstance(value, bool) or value is None:
        raise ArchiveFetchError(f"{field} cannot be bool/None")
    try:
        d = Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as exc:
        raise ArchiveFetchError(f"{field} is not a valid finite decimal: {value!r}") from exc
    if not d.is_finite():
        raise ArchiveFetchError(f"{field} must be finite (got {value!r})")
    norm = d.quantize(_Q8, rounding=ROUND_HALF_EVEN)
    if norm == Decimal("0"):
        return "0"
    rendered = format(norm.normalize(), "f")
    if "." in rendered:
        rendered = rendered.rstrip("0").rstrip(".")
    return rendered


def _decode_json_strict(raw: bytes | str) -> Any:
    text = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else raw

    def _reject_const(token: str) -> Any:
        raise ArchiveFetchError(f"non-finite JSON constant rejected: {token}")

    try:
        return json.loads(text, parse_float=Decimal, parse_constant=_reject_const)
    except json.JSONDecodeError as exc:
        raise ArchiveFetchError(f"malformed JSON payload: {exc.msg}") from exc


def _to_wire_no_float(obj: Any) -> Any:
    if isinstance(obj, Decimal):
        if not obj.is_finite():
            raise ArchiveFetchError("non-finite Decimal in archive output")
        return _dec_str_any(obj, "decimal")
    if isinstance(obj, bool) or obj is None or isinstance(obj, (int, str)):
        return obj
    if isinstance(obj, float):
        raise ArchiveFetchError("raw float forbidden in canonical archive output")
    if isinstance(obj, Mapping):
        return {str(k): _to_wire_no_float(v) for k, v in sorted(obj.items(), key=lambda kv: str(kv[0]))}
    if isinstance(obj, (list, tuple)):
        return [_to_wire_no_float(x) for x in obj]
    raise ArchiveFetchError(f"unsupported wire type: {type(obj).__name__}")


def _has_raw_float(obj: Any) -> bool:
    if isinstance(obj, float):
        return True
    if isinstance(obj, Mapping):
        return any(_has_raw_float(v) for v in obj.values())
    if isinstance(obj, (list, tuple)):
        return any(_has_raw_float(v) for v in obj)
    return False


def _sha256_canonical(obj: Mapping[str, Any]) -> str:
    body = {k: v for k, v in obj.items() if k not in {"snapshot_sha256", "content_sha256"}}
    raw = json.dumps(_to_wire_no_float(body), sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _write_atomic_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(_to_wire_no_float(payload), indent=2, sort_keys=True, ensure_ascii=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


# ---------------------------------------------------------------------------
# Zero-redirect allowlisted HTTPS transport
# ---------------------------------------------------------------------------


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        raise urllib.error.HTTPError(req.full_url, code, f"Redirects disabled for SSRF safety -> {newurl}", headers, fp)


def default_public_transport(
    url: str,
    method: str = "GET",
    payload: Mapping[str, Any] | None = None,
    timeout_s: float = float(DEFAULT_TIMEOUT_S),
) -> bytes:
    """Strictly allowlisted HTTPS transport with disabled redirects, timeout bounds, and 25 MiB byte cap."""
    clean_url = validate_public_archive_url(url, method=method)
    t_out = validate_timeout_s(timeout_s)
    m = method.strip().upper()

    data_bytes: bytes | None = None
    headers = {"User-Agent": _USER_AGENT, "Accept": "application/json"}
    target_url = clean_url
    if m == "GET" and payload:
        qs = urlencode({str(k): str(v) for k, v in sorted(payload.items())})
        target_url = f"{clean_url}{'&' if '?' in clean_url else '?'}{qs}"
        validate_public_archive_url(target_url, method="GET")
    elif m == "POST":
        body_obj = _to_wire_no_float(payload or {})
        data_bytes = json.dumps(body_obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(target_url, data=data_bytes, headers=headers, method=m)
    opener = urllib.request.build_opener(_NoRedirectHandler())
    with opener.open(req, timeout=t_out) as resp:
        raw = resp.read(MAX_RESPONSE_BYTES + 1)
        if len(raw) > MAX_RESPONSE_BYTES:
            raise ArchiveFetchError(f"response exceeded MAX_RESPONSE_BYTES ({MAX_RESPONSE_BYTES})")
        return raw


# ---------------------------------------------------------------------------
# Pure response parsers (normalizing to exact Decimal strings)
# ---------------------------------------------------------------------------


def parse_bybit_funding(raw: bytes | str) -> list[dict[str, Any]]:
    doc = _decode_json_strict(raw)
    if not isinstance(doc, Mapping) or str(doc.get("retCode", "")) != "0":
        raise ArchiveFetchError("Bybit funding response retCode != 0")
    rows = (doc.get("result") or {}).get("list")
    if not isinstance(rows, list):
        raise ArchiveFetchError("Bybit funding response missing result.list")
    out: list[dict[str, Any]] = []
    for i, r in enumerate(rows):
        out.append({
            "symbol": str(r["symbol"]).upper(),
            "funding_rate": _dec_str_any(r["fundingRate"], f"bybit_funding[{i}].fundingRate"),
            "funding_ts_ms": int(str(r["fundingRateTimestamp"])),
        })
    out.sort(key=lambda x: (x["symbol"], x["funding_ts_ms"]))
    return out


def parse_bybit_klines(raw: bytes | str, *, symbol: str) -> list[dict[str, Any]]:
    doc = _decode_json_strict(raw)
    if not isinstance(doc, Mapping) or str(doc.get("retCode", "")) != "0":
        raise ArchiveFetchError("Bybit kline response retCode != 0")
    rows = (doc.get("result") or {}).get("list")
    if not isinstance(rows, list):
        raise ArchiveFetchError("Bybit kline response missing result.list")
    out: list[dict[str, Any]] = []
    for i, r in enumerate(rows):
        if not isinstance(r, list) or len(r) < 6:
            raise ArchiveFetchError(f"Bybit kline[{i}] malformed row")
        out.append({
            "symbol": symbol.upper(),
            "start_ts_ms": int(str(r[0])),
            "open": _dec_str_any(r[1], f"kline[{i}].open"),
            "high": _dec_str_any(r[2], f"kline[{i}].high"),
            "low": _dec_str_any(r[3], f"kline[{i}].low"),
            "close": _dec_str_any(r[4], f"kline[{i}].close"),
            "volume": _dec_str_any(r[5], f"kline[{i}].volume"),
        })
    out.sort(key=lambda x: x["start_ts_ms"])
    return out


def parse_okx_funding(raw: bytes | str) -> list[dict[str, Any]]:
    doc = _decode_json_strict(raw)
    if not isinstance(doc, Mapping) or str(doc.get("code", "")) != "0":
        raise ArchiveFetchError("OKX funding response code != 0")
    rows = doc.get("data")
    if not isinstance(rows, list):
        raise ArchiveFetchError("OKX funding response missing data")
    out: list[dict[str, Any]] = []
    for i, r in enumerate(rows):
        out.append({
            "inst_id": str(r["instId"]).upper(),
            "funding_rate": _dec_str_any(r["fundingRate"], f"okx_funding[{i}].fundingRate"),
            "realized_rate": _dec_str_any(r.get("realizedRate", r["fundingRate"]), f"okx_funding[{i}].realizedRate"),
            "funding_ts_ms": int(str(r["fundingTime"])),
        })
    out.sort(key=lambda x: (x["inst_id"], x["funding_ts_ms"]))
    return out


def parse_okx_klines(raw: bytes | str, *, inst_id: str) -> list[dict[str, Any]]:
    doc = _decode_json_strict(raw)
    if not isinstance(doc, Mapping) or str(doc.get("code", "")) != "0":
        raise ArchiveFetchError("OKX candles response code != 0")
    rows = doc.get("data")
    if not isinstance(rows, list):
        raise ArchiveFetchError("OKX candles response missing data")
    out: list[dict[str, Any]] = []
    for i, r in enumerate(rows):
        if not isinstance(r, list) or len(r) < 6:
            raise ArchiveFetchError(f"OKX candle[{i}] malformed row")
        out.append({
            "inst_id": inst_id.upper(),
            "start_ts_ms": int(str(r[0])),
            "open": _dec_str_any(r[1], f"okx_candle[{i}].open"),
            "high": _dec_str_any(r[2], f"okx_candle[{i}].high"),
            "low": _dec_str_any(r[3], f"okx_candle[{i}].low"),
            "close": _dec_str_any(r[4], f"okx_candle[{i}].close"),
            "volume": _dec_str_any(r[5], f"okx_candle[{i}].volume"),
        })
    out.sort(key=lambda x: x["start_ts_ms"])
    return out


def parse_deribit_result(raw: bytes | str, *, dataset: str) -> list[dict[str, Any]]:
    doc = _decode_json_strict(raw)
    if not isinstance(doc, Mapping) or "result" not in doc:
        raise ArchiveFetchError(f"Deribit {dataset} response missing result")
    res = doc["result"]
    if not isinstance(res, list):
        raise ArchiveFetchError(f"Deribit {dataset} result must be a list")
    out: list[dict[str, Any]] = []
    if dataset == "deribit_historical_vol":
        for i, pair in enumerate(res):
            if not isinstance(pair, list) or len(pair) < 2:
                raise ArchiveFetchError(f"Deribit hist_vol[{i}] malformed row")
            out.append({
                "ts_ms": int(pair[0]),
                "annualized_vol_pct": _dec_str_any(pair[1], f"hist_vol[{i}]"),
            })
        out.sort(key=lambda x: x["ts_ms"])
    elif dataset == "deribit_instruments":
        for i, item in enumerate(res):
            if not isinstance(item, Mapping):
                raise ArchiveFetchError(f"Deribit instrument[{i}] malformed")
            out.append({
                "instrument_name": str(item["instrument_name"]),
                "kind": str(item.get("kind", "")),
                "settlement_currency": str(item.get("settlement_currency", item.get("quote_currency", ""))),
                "expiration_ts_ms": int(item.get("expiration_timestamp", 0)),
                "strike": _dec_str_any(item["strike"], f"inst[{i}].strike") if item.get("strike") is not None else None,
                "option_type": str(item["option_type"]) if item.get("option_type") is not None else None,
                "is_active": bool(item.get("is_active", True)),
            })
        out.sort(key=lambda x: x["instrument_name"])
    else:  # deribit_book_summary
        for i, item in enumerate(res):
            if not isinstance(item, Mapping):
                raise ArchiveFetchError(f"Deribit book_summary[{i}] malformed")
            out.append({
                "instrument_name": str(item["instrument_name"]),
                "bid_price": _dec_str_any(item["bid_price"], f"bs[{i}].bid") if item.get("bid_price") is not None else None,
                "ask_price": _dec_str_any(item["ask_price"], f"bs[{i}].ask") if item.get("ask_price") is not None else None,
                "mark_iv": _dec_str_any(item["mark_iv"], f"bs[{i}].mark_iv") if item.get("mark_iv") is not None else None,
                "open_interest": _dec_str_any(item.get("open_interest", "0"), f"bs[{i}].oi"),
                "underlying_price": _dec_str_any(item["underlying_price"], f"bs[{i}].u") if item.get("underlying_price") is not None else None,
            })
        out.sort(key=lambda x: x["instrument_name"])
    return out


def parse_noaa_observations(raw: bytes | str) -> list[dict[str, Any]]:
    doc = _decode_json_strict(raw)
    if not isinstance(doc, Mapping) or not isinstance(doc.get("features"), list):
        raise ArchiveFetchError("NOAA observations response missing features list")
    out: list[dict[str, Any]] = []
    for i, feat in enumerate(doc["features"]):
        props = feat.get("properties") if isinstance(feat, Mapping) else None
        if not isinstance(props, Mapping):
            continue
        temp_obj = props.get("temperature") if isinstance(props.get("temperature"), Mapping) else {}
        t_val = temp_obj.get("value")
        out.append({
            "timestamp_iso": str(props.get("timestamp", "")),
            "temperature_c": _dec_str_any(t_val, f"noaa[{i}].temp_c") if t_val is not None else None,
            "station_id": str(props.get("station", "")).split("/")[-1],
        })
    out.sort(key=lambda x: x["timestamp_iso"])
    return out


def parse_stac_search(raw: bytes | str) -> list[dict[str, Any]]:
    doc = _decode_json_strict(raw)
    if not isinstance(doc, Mapping) or doc.get("type") != "FeatureCollection" or not isinstance(doc.get("features"), list):
        raise ArchiveFetchError("STAC search response must be a FeatureCollection")
    out: list[dict[str, Any]] = []
    for i, feat in enumerate(doc["features"]):
        props = feat.get("properties") if isinstance(feat, Mapping) else None
        if not isinstance(props, Mapping):
            continue
        cc = props.get("eo:cloud_cover")
        out.append({
            "scene_id": str(feat.get("id", f"scene_{i}")),
            "platform": str(props.get("platform", "")).lower(),
            "datetime_iso": str(props.get("datetime", "")),
            "cloud_cover_pct": _dec_str_any(cc, f"stac[{i}].cloud_cover") if cc is not None else None,
        })
    out.sort(key=lambda x: (x["datetime_iso"], x["scene_id"]))
    return out


# ---------------------------------------------------------------------------
# Dataset specifications & batch orchestrator
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ArchiveFetchSpec:
    """One public historical dataset target to archive under `data/`."""

    dataset_id: str
    source: str
    url: str
    method: str
    params: Mapping[str, Any]
    rel_dir: str
    filename: str
    unblock_note: str


def default_archive_specs(
    *,
    bybit_symbol: str = "BTCUSDT",
    okx_inst_id: str = "BTC-USDT-SWAP",
    deribit_currency: str = "BTC",
    noaa_station: str = "KJFK",
) -> tuple[ArchiveFetchSpec, ...]:
    """Canonical set of zero-key public historical archive targets across Bybit, OKX, Deribit, NOAA & STAC."""
    station_clean = noaa_station.strip().upper()
    if not station_clean.isalnum() or len(station_clean) > 12:
        raise ArchiveFetchError(f"invalid NOAA station code: {noaa_station!r}")
    return (
        ArchiveFetchSpec(
            dataset_id="bybit_funding",
            source="bybit",
            url=BYBIT_FUNDING_URL,
            method="GET",
            params={"category": "linear", "symbol": bybit_symbol.upper(), "limit": 200},
            rel_dir="venues/bybit",
            filename=f"{bybit_symbol.upper()}_funding.json",
            unblock_note="Reachable public Bybit v5 API; if blocked here, counsel's eligibility answer first (never a server or mirror to get past it).",
        ),
        ArchiveFetchSpec(
            dataset_id="bybit_klines",
            source="bybit",
            url=BYBIT_KLINE_URL,
            method="GET",
            params={"category": "linear", "symbol": bybit_symbol.upper(), "interval": "60", "limit": 200},
            rel_dir="venues/bybit",
            filename=f"{bybit_symbol.upper()}_kline_1h.json",
            unblock_note="Reachable public Bybit v5 API; if blocked here, counsel's eligibility answer first (never a server or mirror to get past it).",
        ),
        ArchiveFetchSpec(
            dataset_id="okx_funding",
            source="okx",
            url=OKX_FUNDING_URL,
            method="GET",
            params={"instId": okx_inst_id.upper(), "limit": 100},
            rel_dir="venues/okx",
            filename=f"{okx_inst_id.upper()}_funding.json",
            unblock_note="OKX may be blocked on this PC; counsel's eligibility answer first (never a server or mirror to get past it).",
        ),
        ArchiveFetchSpec(
            dataset_id="okx_klines",
            source="okx",
            url=OKX_KLINE_URL,
            method="GET",
            params={"instId": okx_inst_id.upper(), "bar": "1H", "limit": 100},
            rel_dir="venues/okx",
            filename=f"{okx_inst_id.upper()}_kline_1h.json",
            unblock_note="OKX may be blocked on this PC; counsel's eligibility answer first (never a server or mirror to get past it).",
        ),
        ArchiveFetchSpec(
            dataset_id="deribit_instruments",
            source="deribit",
            url=DERIBIT_INSTRUMENTS_URL,
            method="GET",
            params={"currency": deribit_currency.upper(), "kind": "option", "expired": "false"},
            rel_dir="venues/deribit",
            filename=f"{deribit_currency.upper()}_options_instruments.json",
            unblock_note="Deribit public API for real options chain & linear USDC box pricing.",
        ),
        ArchiveFetchSpec(
            dataset_id="deribit_book_summary",
            source="deribit",
            url=DERIBIT_BOOK_SUMMARY_URL,
            method="GET",
            params={"currency": deribit_currency.upper(), "kind": "option"},
            rel_dir="venues/deribit",
            filename=f"{deribit_currency.upper()}_options_book_summary.json",
            unblock_note="Deribit public API for bid/ask & mark IV (no mid fills).",
        ),
        ArchiveFetchSpec(
            dataset_id="deribit_historical_vol",
            source="deribit",
            url=DERIBIT_HIST_VOL_URL,
            method="GET",
            params={"currency": deribit_currency.upper()},
            rel_dir="venues/deribit",
            filename=f"{deribit_currency.upper()}_historical_vol.json",
            unblock_note="Deribit public historical volatility endpoint.",
        ),
        ArchiveFetchSpec(
            dataset_id="noaa_observations",
            source="noaa",
            url=f"{NOAA_STATION_OBS_BASE_URL}/{station_clean}/observations",
            method="GET",
            params={"limit": 48},
            rel_dir="venues/noaa",
            filename=f"{station_clean}_observations.json",
            unblock_note="Public NOAA weather.gov API for I2 weather ensemble calibration.",
        ),
        ArchiveFetchSpec(
            dataset_id="stac_landsat_search",
            source="stac",
            url=STAC_SEARCH_URL,
            method="POST",
            params={
                "collections": ["landsat-c2-l2"],
                "bbox": ["-99.78", "32.48", "-99.70", "32.54"],
                "limit": 5,
            },
            rel_dir="venues/stac",
            filename="g1_abilene_landsat_search.json",
            unblock_note="Microsoft Planetary Computer zero-key public STAC search for G1 thermal.",
        ),
    )


def _parse_for_spec(spec: ArchiveFetchSpec, raw: bytes) -> list[dict[str, Any]]:
    if spec.dataset_id == "bybit_funding":
        return parse_bybit_funding(raw)
    if spec.dataset_id == "bybit_klines":
        return parse_bybit_klines(raw, symbol=str(spec.params.get("symbol", "BTCUSDT")))
    if spec.dataset_id == "okx_funding":
        return parse_okx_funding(raw)
    if spec.dataset_id == "okx_klines":
        return parse_okx_klines(raw, inst_id=str(spec.params.get("instId", "BTC-USDT-SWAP")))
    if spec.dataset_id in {"deribit_instruments", "deribit_book_summary", "deribit_historical_vol"}:
        return parse_deribit_result(raw, dataset=spec.dataset_id)
    if spec.dataset_id == "noaa_observations":
        return parse_noaa_observations(raw)
    if spec.dataset_id == "stac_landsat_search":
        return parse_stac_search(raw)
    raise ArchiveFetchError(f"unknown dataset_id: {spec.dataset_id!r}")


def _classify_fetch_error(exc: Exception) -> str:
    if isinstance(exc, ArchiveFetchError):
        return "VALIDATION_OR_ALLOWLIST_REJECTED"
    if isinstance(exc, urllib.error.HTTPError):
        return f"HTTP_{exc.code}"
    if isinstance(exc, TimeoutError):
        return "TIMEOUT"
    if isinstance(exc, (urllib.error.URLError, OSError)):
        return "NETWORK_UNREACHABLE"
    return type(exc).__name__.upper()


def fetch_public_archives(
    *,
    data_dir: Path | str = Path("data"),
    as_of_ms: int,
    specs: Sequence[ArchiveFetchSpec] | None = None,
    transport: TransportFn = default_public_transport,
    timeout_s: Decimal | int | str | float = DEFAULT_TIMEOUT_S,
    offline_only: bool = False,
    write_files: bool = True,
) -> dict[str, Any]:
    """Fetch public historical archives into `data_dir` with atomic writes & clean offline fallback."""
    if type(as_of_ms) is not int or as_of_ms <= 0:
        raise ArchiveFetchError("as_of_ms must be a positive int")
    t_out = validate_timeout_s(timeout_s)
    if not offline_only and not callable(transport):
        raise ArchiveFetchError("transport must be callable")
    base_dir = Path(data_dir)
    target_specs = tuple(default_archive_specs() if specs is None else specs)

    results: dict[str, dict[str, Any]] = {}
    fetched_count = 0
    awaiting_count = 0

    for spec in target_specs:
        # Always enforce URL allowlist BEFORE any network call or offline fallback!
        validate_public_archive_url(spec.url, method=spec.method)
        rel_parts = [p for p in spec.rel_dir.split("/") if p] + [spec.filename]
        out_path = _safe_archive_path(base_dir, *rel_parts)
        rel_posix = "/".join(rel_parts)

        if offline_only:
            awaiting_count += 1
            results[spec.dataset_id] = {
                "dataset_id": spec.dataset_id,
                "source": spec.source,
                "status": STATUS_AWAITING_EXTERNAL_VENUE_DATA,
                "reason_code": "OFFLINE_FALLBACK_MODE",
                "record_count": 0,
                "relative_file": rel_posix,
                "file_sha256": None,
                "unblock_note": spec.unblock_note,
            }
            continue

        try:
            raw = transport(spec.url, spec.method, spec.params, t_out)
            if not isinstance(raw, (bytes, bytearray)):
                raise ArchiveFetchError("transport must return bytes")
            if len(raw) > MAX_RESPONSE_BYTES:
                raise ArchiveFetchError("transport payload exceeded MAX_RESPONSE_BYTES")
            records = _parse_for_spec(spec, bytes(raw))
            archive_doc: dict[str, Any] = {
                "schema": f"{SCHEMA}.dataset",
                "paper_shadow_only": PAPER_SHADOW_ONLY,
                "live_order_capable": LIVE_ORDER_CAPABLE,
                "read_only_public_data": READ_ONLY_PUBLIC_DATA,
                "dataset_id": spec.dataset_id,
                "source": spec.source,
                "as_of_ms": as_of_ms,
                "record_count": len(records),
                "records": records,
            }
            file_hash = _sha256_canonical(archive_doc)
            archive_doc["content_sha256"] = file_hash
            archive_doc["snapshot_sha256"] = file_hash
            if write_files:
                _write_atomic_json(out_path, archive_doc)
            fetched_count += 1
            results[spec.dataset_id] = {
                "dataset_id": spec.dataset_id,
                "source": spec.source,
                "status": STATUS_FETCHED,
                "reason_code": "OK",
                "record_count": len(records),
                "relative_file": rel_posix,
                "file_sha256": file_hash,
                "unblock_note": None,
            }
        except Exception as exc:
            awaiting_count += 1
            results[spec.dataset_id] = {
                "dataset_id": spec.dataset_id,
                "source": spec.source,
                "status": STATUS_AWAITING_EXTERNAL_VENUE_DATA,
                "reason_code": _classify_fetch_error(exc),
                "record_count": 0,
                "relative_file": rel_posix,
                "file_sha256": None,
                "unblock_note": spec.unblock_note,
            }

    overall_status = (
        STATUS_FETCHED
        if fetched_count == len(target_specs) and len(target_specs) > 0
        else ("PARTIAL_ARCHIVE" if fetched_count > 0 else STATUS_AWAITING_EXTERNAL_VENUE_DATA)
    )
    manifest: dict[str, Any] = {
        "schema": SCHEMA,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "read_only_public_data": READ_ONLY_PUBLIC_DATA,
        "execution_mode": EXECUTION_MODE,
        "as_of_ms": as_of_ms,
        "offline_only": bool(offline_only),
        "overall_status": overall_status,
        "datasets_total": len(target_specs),
        "datasets_fetched": fetched_count,
        "datasets_awaiting_external": awaiting_count,
        "datasets": results,
    }
    digest = _sha256_canonical(manifest)
    manifest["snapshot_sha256"] = digest
    manifest["content_sha256"] = digest

    if write_files:
        manifest_path = _safe_archive_path(base_dir, "venues", "public_archive_manifest.json")
        _write_atomic_json(manifest_path, manifest)
    return manifest


def verify_archive_manifest(manifest: Any) -> bool:
    """Verify public archive manifest schema, shadow flags, zero raw floats, and SHA-256 digests."""
    if not isinstance(manifest, Mapping):
        return False
    if manifest.get("schema") != SCHEMA:
        return False
    if (
        manifest.get("paper_shadow_only") is not True
        or manifest.get("live_order_capable") is not False
        or manifest.get("read_only_public_data") is not True
        or manifest.get("execution_mode") != EXECUTION_MODE
    ):
        return False
    if _has_raw_float(manifest):
        return False
    snap = manifest.get("snapshot_sha256")
    cont = manifest.get("content_sha256")
    if not isinstance(snap, str) or len(snap) != 64 or not isinstance(cont, str) or len(cont) != 64:
        return False
    try:
        expected = _sha256_canonical(manifest)
    except ArchiveFetchError:
        return False
    return hmac.compare_digest(snap, expected) and hmac.compare_digest(cont, expected)


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="APEX Public Historical Archive Fetcher (read-only, Lane A)")
    ap.add_argument("--data-dir", type=Path, default=Path("data"))
    ap.add_argument("--as-of-ms", type=int, default=1_796_169_600_000)
    ap.add_argument("--timeout-s", type=str, default=str(DEFAULT_TIMEOUT_S))
    ap.add_argument("--offline-only", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    manifest = fetch_public_archives(
        data_dir=args.data_dir,
        as_of_ms=args.as_of_ms,
        timeout_s=Decimal(args.timeout_s),
        offline_only=args.offline_only,
        write_files=not args.dry_run,
    )
    print(json.dumps(manifest, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
