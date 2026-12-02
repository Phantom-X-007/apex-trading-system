"""Wave 43-A — G1 AI Data-Center Satellite Thermal Site Catalog & STAC Pipeline
+ G3 Public ERCOT/PJM/EIA Grid Interconnection Queue Recorder (Track D #4, Pure Lane A).

Pure offline / read-only public-data shadow recorder:
  - ``PAPER_SHADOW_ONLY = True``, ``LIVE_ORDER_CAPABLE = False``, ``READ_ONLY_PUBLIC_DATA = True``.
  - Zero ``apex.live`` imports, zero API keys/secrets/credentials, zero signing/wallet imports.
  - Exact ``decimal.Decimal`` arithmetic throughout; zero raw floats in canonical JSON wire output.
  - Strict point-in-time causality (``acquisition_ts_ms <= publication_ts_ms <= decision_ts_ms``
    for G1 STAC imagery and ``filing_ts_ms <= decision_ts_ms`` for G3 grid queue records) plus a
    lookahead-shuffling ``prefix_sha256`` proof with a deliberately leaky negative control.
  - Viewer-safe canonical SHA-256 sealing verified via ``_assert_viewer_safe`` (zero external URLs,
    zero ``0x`` addresses, zero OS host paths, zero credential patterns in sealed snapshots).
  - Direct composition with ``apex.ground_truth.thermal_and_onchain.score_g1_datacenter_thermal``.

CLI smoke test:
    python -m apex.ground_truth.g1_g3_public_recorders --dry-run --max-sites 3
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import hmac
import http.client
import io
import json
import random
import re
import socket
import urllib.error
import urllib.request
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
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
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit

from apex import live_recorders_suite as suite
from apex.compact import writer_lock
from apex.ground_truth import thermal_and_onchain as gto
from apex.prediction_weather_live_edge import _assert_viewer_safe

# ---------------------------------------------------------------------------
# Module-level lane & safety boundaries
# ---------------------------------------------------------------------------

PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
READ_ONLY_PUBLIC_DATA: bool = True
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"

SCHEMA: str = "apex.g1_g3_ground_truth_live.v1"
RECORDER_NAME: str = "g1_g3_ground_truth"
DEFAULT_SNAPSHOT_FILENAME: str = "g1_g3_ground_truth_live.json"
DEFAULT_JSONL_FILENAME: str = "g1_g3_ground_truth.jsonl"

_DEFAULT_OUT_DIR = Path("state")
_DEFAULT_DATA_DIR = Path("data/recorders")

# Zero-key public HTTPS endpoints (strictly read-only)
PLANETARY_COMPUTER_STAC_SEARCH_URL: str = (
    "https://planetarycomputer.microsoft.com/api/stac/v1/search"
)
ERCOT_GIS_PUBLIC_JSON_URL: str = "https://www.ercotqueue.com/data/projects.json"
ERCOT_GIS_PUBLIC_CSV_URL: str = "https://www.ercotqueue.com/data/projects.csv"
PJM_PUBLIC_QUEUE_URL: str = (
    "https://www.pjm.com/pub/planning/project-queues/interconnection-queues.csv"
)
EIA_PUBLIC_QUEUE_URL: str = (
    "https://www.eia.gov/electricity/data/eia860m/xls/interconnection_queue.json"
)

G1_G3_PUBLIC_HOST_ALLOWLIST: frozenset[str] = frozenset({
    "planetarycomputer.microsoft.com",
    "www.ercotqueue.com",
    "www.ercot.com",
    "www.pjm.com",
    "api.pjm.com",
    "www.eia.gov",
    "api.eia.gov",
})
G1_STAC_POST_URLS: frozenset[str] = frozenset({PLANETARY_COMPUTER_STAC_SEARCH_URL})
G1_STAC_COLLECTIONS: tuple[str, ...] = ("landsat-c2-l2",)
G1_MULTI_SENSOR_STAC_COLLECTIONS: tuple[str, ...] = (
    "landsat-c2-l2",
    "sentinel-2-l2a",
    "ecostress-l2-lste",
)
G1_STAC_PLATFORMS: Mapping[str, str] = {
    "landsat-8": "LANDSAT_8_TIRS",
    "landsat-9": "LANDSAT_9_TIRS",
    "ecostress": "ECOSTRESS",
    "iss-ecostress": "ECOSTRESS",
    "sentinel-2a": "SENTINEL_2",
    "sentinel-2b": "SENTINEL_2",
    "sentinel-2c": "SENTINEL_2",
}

DEFAULT_G3_QUEUE_FEEDS: tuple[dict[str, str], ...] = (
    {
        "source": "g3_ercot_gis",
        "iso": "ERCOT",
        "url": ERCOT_GIS_PUBLIC_JSON_URL,
        "format": "json",
    },
)

VALID_CATALOG_ISOS: frozenset[str] = frozenset({
    "ERCOT",
    "PJM",
    "MISO",
    "SPP",
    "WECC",
    "NYISO",
    "SERC",
})
ALL_QUEUE_ISOS: frozenset[str] = VALID_CATALOG_ISOS | frozenset({
    "CAISO",
    "ISONE",
    "OTHER",
})
VALID_COOLING_ARCHITECTURES: frozenset[str] = frozenset({
    "liquid_cdus",
    "evaporative",
    "air",
})
EXPECTED_CATALOG_TICKERS: frozenset[str] = frozenset({
    "MSFT",
    "META",
    "AMZN",
    "GOOGL",
    "ORCL",
    "NVDA",
    "IREN",
    "WULF",
    "APLD",
    "CORZ",
    "CIFR",
})

_D = Decimal
_ZERO = _D("0")
_ONE = _D("1")
_HUNDRED = _D("100")
_Q4 = _D("0.0001")
_Q6 = _D("0.000001")
_MS_PER_HOUR: int = 3_600_000
_MS_PER_DAY: int = 86_400_000
_MAX_EPOCH_MS: int = 253_402_300_799_999
_MAX_ABS = _D("1e15")
_DEFAULT_MAX_CLOUD_COVER_PCT = _D("25")
_DEFAULT_LOOKBACK_DAYS: int = 45
_DEFAULT_LIMIT_PER_SITE: int = 5
_LARGE_LOAD_MIN_MW = _D("50")
_DELAY_SHARE_FLAG_THRESHOLD = _D("0.15")
_MAX_CSV_ROWS: int = 100_000

_CTX = Context(
    prec=50,
    rounding=ROUND_HALF_EVEN,
    Emax=999_999,
    Emin=-999_999,
    traps=[InvalidOperation, DivisionByZero, Overflow],
)

_FLAGS: Mapping[str, Any] = {
    "paper_shadow_only": PAPER_SHADOW_ONLY,
    "live_order_capable": LIVE_ORDER_CAPABLE,
    "read_only_public_data": READ_ONLY_PUBLIC_DATA,
    "execution_mode": EXECUTION_MODE,
    "viewer_safe": True,
}

_IDENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_. +:/-]{0,127}$")
_SAFE_CODE_RE = re.compile(r"^[A-Z0-9_]{1,64}$")
_HEX64_RE = re.compile(r"^[a-f0-9]{64}$")
_ISO_UTC_RE = re.compile(
    r"^(?P<y>\d{4})-(?P<m>\d{2})-(?P<d>\d{2})[T ]"
    r"(?P<H>\d{2}):(?P<M>\d{2}):(?P<S>\d{2})"
    r"(?:\.(?P<frac>\d{1,9}))?"
    r"(?P<tz>Z|\+00:00)$"
)
_ISO_NAIVE_RE = re.compile(
    r"^(?P<y>\d{4})-(?P<m>\d{2})-(?P<d>\d{2})[T ]"
    r"(?P<H>\d{2}):(?P<M>\d{2}):(?P<S>\d{2})"
    r"(?:\.(?P<frac>\d{1,9}))?$"
)
_DATE_ONLY_RE = re.compile(r"^(?P<y>\d{4})-(?P<m>\d{2})-(?P<d>\d{2})$")
_US_DATE_RE = re.compile(r"^(?P<m>\d{1,2})/(?P<d>\d{1,2})/(?P<y>\d{4})$")
_UNSAFE_TEXT_RE = re.compile(
    r"(?:https?|wss?|ftp)://|0[xX][0-9a-fA-F]{40,}|"
    r"[A-Za-z]:[\\/]|\\\\[A-Za-z0-9._-]+\\|"
    r"/(?:Users|home|root|var|tmp|etc|opt|srv|mnt)/",
    re.IGNORECASE,
)

SAMPLE_DECISION_TS_MS: int = gto.SAMPLE_DECISION_TS_MS


# ---------------------------------------------------------------------------
# Strict Decimal, identifier & point-in-time helpers (fail-closed)
# ---------------------------------------------------------------------------


def _strict_decimal(
    value: Any,
    field: str,
    *,
    allow_negative: bool = True,
    allow_zero: bool = True,
    min_val: Decimal | None = None,
    max_val: Decimal | None = None,
) -> Decimal:
    if isinstance(value, bool) or isinstance(value, float) or value is None:
        raise gto.GroundTruthValidationError(
            f"{field} must be a finite Decimal/int/str (bool/None/float forbidden)"
        )
    if isinstance(value, Decimal):
        num = value
    elif isinstance(value, int):
        num = Decimal(value)
    elif isinstance(value, str):
        raw = value.strip()
        if not raw or len(raw) > 64:
            raise gto.GroundTruthValidationError(f"{field} must be a non-empty bounded numeric string")
        try:
            num = Decimal(raw)
        except (InvalidOperation, ValueError) as exc:
            raise gto.GroundTruthValidationError(f"{field} is not a valid Decimal") from exc
    else:
        raise gto.GroundTruthValidationError(
            f"{field} has unsupported numeric type {type(value).__name__}"
        )
    if not num.is_finite() or abs(num) > _MAX_ABS:
        raise gto.GroundTruthValidationError(f"{field} must be a finite Decimal within bounds")
    if not allow_negative and num < _ZERO:
        raise gto.GroundTruthValidationError(f"{field} must be non-negative")
    if not allow_zero and num == _ZERO:
        raise gto.GroundTruthValidationError(f"{field} must be non-zero")
    if min_val is not None and num < min_val:
        raise gto.GroundTruthValidationError(f"{field} below minimum {min_val}")
    if max_val is not None and num > max_val:
        raise gto.GroundTruthValidationError(f"{field} above maximum {max_val}")
    return _ZERO if num == _ZERO else num


def _strict_int(
    value: Any,
    field: str,
    *,
    min_val: int = 0,
    max_val: int = _MAX_EPOCH_MS,
) -> int:
    if type(value) is not int:
        raise gto.GroundTruthValidationError(
            f"{field} must be an exact int (got {type(value).__name__})"
        )
    if value < min_val or value > max_val:
        raise gto.GroundTruthValidationError(
            f"{field} out of bounds [{min_val}, {max_val}]: {value}"
        )
    return value


def _strict_identifier(value: Any, field: str) -> str:
    if not isinstance(value, str):
        raise gto.GroundTruthValidationError(f"{field} must be a string")
    text = value.strip()
    if (
        not text
        or not _IDENT_RE.fullmatch(text)
        or _UNSAFE_TEXT_RE.search(text)
        or suite.contains_secret_like(text)
    ):
        raise gto.GroundTruthValidationError(f"{field} failed viewer-safe identifier validation")
    return text


def _clean_short_label(value: Any, fallback: str = "") -> str:
    if not isinstance(value, str):
        return fallback
    text = value.strip()
    if not text or _UNSAFE_TEXT_RE.search(text) or suite.contains_secret_like(text):
        return fallback
    cleaned = re.sub(r"[^A-Za-z0-9_ .,+&()/-]+", " ", text).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    if not cleaned or _UNSAFE_TEXT_RE.search(cleaned):
        return fallback
    return cleaned[:96]


def _normalize_county(value: Any) -> str:
    label = _clean_short_label(value, fallback="")
    if not label:
        return ""
    low = label.lower()
    for suffix in (" county", " parish", " borough"):
        if low.endswith(suffix):
            low = low[: -len(suffix)].strip()
    low = re.sub(r"[^a-z0-9 ]+", " ", low)
    return re.sub(r"\s+", " ", low).strip()


def _parse_utc_iso_ms(
    value: Any,
    field: str,
    *,
    allow_date_only: bool = False,
    allow_naive_utc: bool = False,
) -> int:
    """Parse strict UTC ISO-8601 string or epoch ms int into exact UTC epoch milliseconds."""
    if isinstance(value, bool) or value is None or isinstance(value, float):
        raise gto.GroundTruthValidationError(f"{field} must be a UTC ISO string or int epoch ms")
    if isinstance(value, Decimal):
        if not value.is_finite() or value != value.to_integral_value():
            raise gto.GroundTruthValidationError(f"{field} numeric timestamp must be an exact integer")
        value = int(value)
    if isinstance(value, int):
        return _strict_int(value, field, min_val=1, max_val=_MAX_EPOCH_MS)
    if not isinstance(value, str):
        raise gto.GroundTruthValidationError(f"{field} has unsupported timestamp type")
    raw = value.strip()
    if not raw:
        raise gto.GroundTruthValidationError(f"{field} cannot be an empty timestamp string")
    if raw.isdigit():
        return _strict_int(int(raw), field, min_val=1, max_val=_MAX_EPOCH_MS)

    m = _ISO_UTC_RE.fullmatch(raw)
    if m is None and allow_naive_utc:
        m = _ISO_NAIVE_RE.fullmatch(raw)
    if m is not None:
        frac = (m.group("frac") or "")[:3].ljust(3, "0")
        try:
            dt = datetime(
                int(m.group("y")),
                int(m.group("m")),
                int(m.group("d")),
                int(m.group("H")),
                int(m.group("M")),
                int(m.group("S")),
                tzinfo=timezone.utc,
            )
        except ValueError as exc:
            raise gto.GroundTruthValidationError(f"{field} has invalid calendar timestamp") from exc
        ms = int(dt.timestamp()) * 1000 + int(frac)
        return _strict_int(ms, field, min_val=1, max_val=_MAX_EPOCH_MS)

    if allow_date_only:
        dm = _DATE_ONLY_RE.fullmatch(raw)
        if dm is not None:
            try:
                dt = datetime(
                    int(dm.group("y")),
                    int(dm.group("m")),
                    int(dm.group("d")),
                    0,
                    0,
                    0,
                    tzinfo=timezone.utc,
                )
            except ValueError as exc:
                raise gto.GroundTruthValidationError(f"{field} has invalid ISO date") from exc
            return _strict_int(int(dt.timestamp()) * 1000, field, min_val=1, max_val=_MAX_EPOCH_MS)
        um = _US_DATE_RE.fullmatch(raw)
        if um is not None:
            try:
                dt = datetime(
                    int(um.group("y")),
                    int(um.group("m")),
                    int(um.group("d")),
                    0,
                    0,
                    0,
                    tzinfo=timezone.utc,
                )
            except ValueError as exc:
                raise gto.GroundTruthValidationError(f"{field} has invalid calendar date") from exc
            return _strict_int(int(dt.timestamp()) * 1000, field, min_val=1, max_val=_MAX_EPOCH_MS)

    raise gto.GroundTruthValidationError(f"{field} must be a valid UTC ISO-8601 timestamp")


def _ms_to_iso_utc(ts_ms: int) -> str:
    sec, rem_ms = divmod(_strict_int(ts_ms, "ts_ms", min_val=1), 1000)
    dt = datetime.fromtimestamp(sec, tz=timezone.utc)
    if rem_ms:
        return dt.strftime("%Y-%m-%dT%H:%M:%S") + f".{rem_ms:03d}Z"
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _to_scoring_iso(iso_region: str) -> str:
    """Map full North American reliability regions into thermal_and_onchain._VALID_ISOS."""
    iso = iso_region.strip().upper()
    if iso in gto._VALID_ISOS:
        return iso
    return "OTHER"


def _q(val: Decimal, quant: Decimal = _Q4) -> Decimal:
    with localcontext(_CTX):
        return val.quantize(quant, rounding=ROUND_HALF_EVEN)


def _make_bbox(lat: str, lon: str, half_span: str = "0.0300") -> tuple[Decimal, Decimal, Decimal, Decimal]:
    la = _D(lat)
    lo = _D(lon)
    hs = _D(half_span)
    return (lo - hs, la - hs, lo + hs, la + hs)


# ---------------------------------------------------------------------------
# Deliverable 1: Curated 24-Site North American / Global Major AI Campus Catalog
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class G1SiteSpec:
    """Immutable catalog specification for a verifiable major AI compute campus."""

    site_id: str
    name: str
    city: str
    county: str
    state: str
    country: str
    operator: str
    issuer: str
    trade_symbol: str
    venue: str
    lat: Decimal
    lon: Decimal
    bbox: tuple[Decimal, Decimal, Decimal, Decimal]  # (min_lon, min_lat, max_lon, max_lat)
    planned_mw: Decimal
    energized_mw: Decimal
    claimed_status: str
    iso_region: str
    cooling_architecture: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "site_id": self.site_id,
            "name": self.name,
            "city": self.city,
            "county": self.county,
            "state": self.state,
            "country": self.country,
            "operator": self.operator,
            "issuer": self.issuer,
            "trade_symbol": self.trade_symbol,
            "venue": self.venue,
            "lat": self.lat,
            "lon": self.lon,
            "bbox": list(self.bbox),
            "planned_mw": self.planned_mw,
            "energized_mw": self.energized_mw,
            "claimed_status": self.claimed_status,
            "iso_region": self.iso_region,
            "scoring_iso_region": _to_scoring_iso(self.iso_region),
            "cooling_architecture": self.cooling_architecture,
        }

    def to_datacenter_site(
        self,
        decision_ts_ms: int,
        *,
        earnings_ts_ms: int | None = None,
        registry_ts_ms: int | None = None,
    ) -> gto.DataCenterSite:
        """Convert catalog entry to ``thermal_and_onchain.DataCenterSite`` at decision_ts_ms."""
        dec_ts = _strict_int(decision_ts_ms, "decision_ts_ms", min_val=1)
        reg_ts = (
            max(1, dec_ts - 30 * _MS_PER_DAY)
            if registry_ts_ms is None
            else _strict_int(registry_ts_ms, "registry_ts_ms", min_val=1)
        )
        earn_ts = (
            dec_ts + 30 * _MS_PER_DAY
            if earnings_ts_ms is None
            else _strict_int(earnings_ts_ms, "earnings_ts_ms", min_val=1)
        )
        return gto.DataCenterSite(
            site_id=self.site_id,
            issuer=self.issuer,
            trade_symbol=self.trade_symbol,
            venue=self.venue,
            claimed_mw=self.planned_mw,
            claimed_status=self.claimed_status,
            lat=self.lat,
            lon=self.lon,
            earnings_ts_ms=earn_ts,
            registry_ts_ms=reg_ts,
        )


def _site(
    *,
    site_id: str,
    name: str,
    city: str,
    county: str,
    state: str,
    operator: str,
    issuer: str,
    trade_symbol: str,
    venue: str,
    lat: str,
    lon: str,
    planned_mw: str,
    energized_mw: str,
    claimed_status: str,
    iso_region: str,
    cooling_architecture: str,
    bbox_half_span: str = "0.0300",
    country: str = "US",
) -> G1SiteSpec:
    return G1SiteSpec(
        site_id=site_id,
        name=name,
        city=city,
        county=county,
        state=state,
        country=country,
        operator=operator,
        issuer=issuer,
        trade_symbol=trade_symbol,
        venue=venue,
        lat=_D(lat),
        lon=_D(lon),
        bbox=_make_bbox(lat, lon, bbox_half_span),
        planned_mw=_D(planned_mw),
        energized_mw=_D(energized_mw),
        claimed_status=claimed_status,
        iso_region=iso_region,
        cooling_architecture=cooling_architecture,
    )


G1_AI_DATACENTER_SITES: tuple[G1SiteSpec, ...] = (
    _site(
        site_id="g1_abilene_tx_stargate",
        name="Abilene Stargate Crusoe AI Campus",
        city="Abilene",
        county="Taylor",
        state="TX",
        operator="Crusoe / Oracle Stargate",
        issuer="ORCL",
        trade_symbol="xyz:ORCL",
        venue="hl_xyz",
        lat="32.5150",
        lon="-99.7400",
        planned_mw="1200",
        energized_mw="200",
        claimed_status="RAMPING",
        iso_region="ERCOT",
        cooling_architecture="liquid_cdus",
        bbox_half_span="0.0400",
    ),
    _site(
        site_id="g1_memphis_tn_colossus",
        name="Memphis Colossus AI Supercluster",
        city="Memphis",
        county="Shelby",
        state="TN",
        operator="xAI / NVIDIA Partner",
        issuer="NVDA",
        trade_symbol="xyz:NVDA",
        venue="hl_xyz",
        lat="35.0600",
        lon="-90.1550",
        planned_mw="300",
        energized_mw="150",
        claimed_status="LIVE",
        iso_region="SERC",
        cooling_architecture="liquid_cdus",
    ),
    _site(
        site_id="g1_richland_parish_la_meta",
        name="Richland Parish Hyperion AI Campus",
        city="Rayville",
        county="Richland",
        state="LA",
        operator="Meta Platforms",
        issuer="META",
        trade_symbol="xyz:META",
        venue="hl_xyz",
        lat="32.4550",
        lon="-91.7450",
        planned_mw="2000",
        energized_mw="100",
        claimed_status="UNDER_CONSTRUCTION",
        iso_region="MISO",
        cooling_architecture="liquid_cdus",
        bbox_half_span="0.0450",
    ),
    _site(
        site_id="g1_prineville_or_meta",
        name="Prineville AI & Cloud Campus",
        city="Prineville",
        county="Crook",
        state="OR",
        operator="Meta Platforms",
        issuer="META",
        trade_symbol="xyz:META",
        venue="hl_xyz",
        lat="44.2835",
        lon="-120.8920",
        planned_mw="450",
        energized_mw="400",
        claimed_status="LIVE",
        iso_region="WECC",
        cooling_architecture="evaporative",
    ),
    _site(
        site_id="g1_mount_pleasant_wi_msft",
        name="Mount Pleasant Fairwater AI Campus",
        city="Mount Pleasant",
        county="Racine",
        state="WI",
        operator="Microsoft",
        issuer="MSFT",
        trade_symbol="xyz:MSFT",
        venue="hl_xyz",
        lat="42.7050",
        lon="-87.9150",
        planned_mw="900",
        energized_mw="300",
        claimed_status="RAMPING",
        iso_region="MISO",
        cooling_architecture="liquid_cdus",
        bbox_half_span="0.0400",
    ),
    _site(
        site_id="g1_new_carlisle_in_amzn",
        name="New Carlisle Project Rainier AI Campus",
        city="New Carlisle",
        county="St. Joseph",
        state="IN",
        operator="Amazon Web Services",
        issuer="AMZN",
        trade_symbol="xyz:AMZN",
        venue="hl_xyz",
        lat="41.6950",
        lon="-86.5050",
        planned_mw="2200",
        energized_mw="400",
        claimed_status="RAMPING",
        iso_region="PJM",
        cooling_architecture="liquid_cdus",
        bbox_half_span="0.0450",
    ),
    _site(
        site_id="g1_boardman_or_amzn",
        name="Boardman Morrow County Cloud Campus",
        city="Boardman",
        county="Morrow",
        state="OR",
        operator="Amazon Web Services",
        issuer="AMZN",
        trade_symbol="xyz:AMZN",
        venue="hl_xyz",
        lat="45.8400",
        lon="-119.6600",
        planned_mw="600",
        energized_mw="520",
        claimed_status="LIVE",
        iso_region="WECC",
        cooling_architecture="evaporative",
    ),
    _site(
        site_id="g1_council_bluffs_ia_googl",
        name="Council Bluffs AI Compute Campus",
        city="Council Bluffs",
        county="Pottawattamie",
        state="IA",
        operator="Google Cloud",
        issuer="GOOGL",
        trade_symbol="xyz:GOOGL",
        venue="hl_xyz",
        lat="41.2210",
        lon="-95.8640",
        planned_mw="550",
        energized_mw="480",
        claimed_status="LIVE",
        iso_region="MISO",
        cooling_architecture="liquid_cdus",
    ),
    _site(
        site_id="g1_the_dalles_or_googl",
        name="The Dalles Columbia Gorge Campus",
        city="The Dalles",
        county="Wasco",
        state="OR",
        operator="Google Cloud",
        issuer="GOOGL",
        trade_symbol="xyz:GOOGL",
        venue="hl_xyz",
        lat="45.6320",
        lon="-121.2010",
        planned_mw="450",
        energized_mw="420",
        claimed_status="LIVE",
        iso_region="WECC",
        cooling_architecture="evaporative",
    ),
    _site(
        site_id="g1_childress_tx_iren",
        name="Childress Horizon AI HPC Campus",
        city="Childress",
        county="Childress",
        state="TX",
        operator="IREN",
        issuer="IREN",
        trade_symbol="IREN",
        venue="mt5_demo",
        lat="34.4320",
        lon="-100.2040",
        planned_mw="750",
        energized_mw="350",
        claimed_status="RAMPING",
        iso_region="ERCOT",
        cooling_architecture="liquid_cdus",
    ),
    _site(
        site_id="g1_ellendale_nd_apld",
        name="Ellendale Polaris Forge AI Campus",
        city="Ellendale",
        county="Dickey",
        state="ND",
        operator="Applied Digital",
        issuer="APLD",
        trade_symbol="APLD",
        venue="mt5_demo",
        lat="46.0020",
        lon="-98.5260",
        planned_mw="400",
        energized_mw="100",
        claimed_status="RAMPING",
        iso_region="MISO",
        cooling_architecture="liquid_cdus",
    ),
    _site(
        site_id="g1_lake_mariner_ny_wulf",
        name="Lake Mariner Zero-Carbon HPC Campus",
        city="Barker",
        county="Niagara",
        state="NY",
        operator="TeraWulf",
        issuer="WULF",
        trade_symbol="WULF",
        venue="mt5_demo",
        lat="43.3570",
        lon="-78.6010",
        planned_mw="500",
        energized_mw="245",
        claimed_status="RAMPING",
        iso_region="NYISO",
        cooling_architecture="liquid_cdus",
    ),
    _site(
        site_id="g1_ashburn_va_amzn",
        name="Ashburn Data Center Alley Campus",
        city="Ashburn",
        county="Loudoun",
        state="VA",
        operator="Amazon Web Services",
        issuer="AMZN",
        trade_symbol="xyz:AMZN",
        venue="hl_xyz",
        lat="39.0160",
        lon="-77.4590",
        planned_mw="950",
        energized_mw="850",
        claimed_status="LIVE",
        iso_region="PJM",
        cooling_architecture="air",
        bbox_half_span="0.0400",
    ),
    _site(
        site_id="g1_columbus_oh_googl",
        name="Columbus New Albany AI Campus",
        city="Columbus",
        county="Franklin",
        state="OH",
        operator="Google Cloud",
        issuer="GOOGL",
        trade_symbol="xyz:GOOGL",
        venue="hl_xyz",
        lat="40.0810",
        lon="-82.7520",
        planned_mw="600",
        energized_mw="400",
        claimed_status="RAMPING",
        iso_region="PJM",
        cooling_architecture="liquid_cdus",
    ),
    _site(
        site_id="g1_mesa_az_meta",
        name="Mesa Maricopa AI Campus",
        city="Mesa",
        county="Maricopa",
        state="AZ",
        operator="Meta Platforms",
        issuer="META",
        trade_symbol="xyz:META",
        venue="hl_xyz",
        lat="33.3260",
        lon="-111.6110",
        planned_mw="400",
        energized_mw="250",
        claimed_status="RAMPING",
        iso_region="WECC",
        cooling_architecture="evaporative",
    ),
    _site(
        site_id="g1_denton_tx_corz",
        name="Denton Core Scientific HPC Campus",
        city="Denton",
        county="Denton",
        state="TX",
        operator="Core Scientific",
        issuer="CORZ",
        trade_symbol="CORZ",
        venue="mt5_demo",
        lat="33.2490",
        lon="-97.1720",
        planned_mw="400",
        energized_mw="295",
        claimed_status="RAMPING",
        iso_region="ERCOT",
        cooling_architecture="liquid_cdus",
    ),
    _site(
        site_id="g1_altoona_ia_meta",
        name="Altoona Polk County AI Campus",
        city="Altoona",
        county="Polk",
        state="IA",
        operator="Meta Platforms",
        issuer="META",
        trade_symbol="xyz:META",
        venue="hl_xyz",
        lat="41.6560",
        lon="-93.4580",
        planned_mw="500",
        energized_mw="460",
        claimed_status="LIVE",
        iso_region="MISO",
        cooling_architecture="evaporative",
    ),
    _site(
        site_id="g1_west_des_moines_ia_msft",
        name="West Des Moines Hyperscale Campus",
        city="West Des Moines",
        county="Dallas",
        state="IA",
        operator="Microsoft",
        issuer="MSFT",
        trade_symbol="xyz:MSFT",
        venue="hl_xyz",
        lat="41.5510",
        lon="-93.8160",
        planned_mw="650",
        energized_mw="550",
        claimed_status="LIVE",
        iso_region="MISO",
        cooling_architecture="evaporative",
    ),
    _site(
        site_id="g1_goodyear_az_msft",
        name="Goodyear West Valley Cloud Campus",
        city="Goodyear",
        county="Maricopa",
        state="AZ",
        operator="Microsoft",
        issuer="MSFT",
        trade_symbol="xyz:MSFT",
        venue="hl_xyz",
        lat="33.4120",
        lon="-112.3910",
        planned_mw="450",
        energized_mw="360",
        claimed_status="LIVE",
        iso_region="WECC",
        cooling_architecture="air",
    ),
    _site(
        site_id="g1_cheyenne_wy_msft",
        name="Cheyenne High-Plains Cloud Campus",
        city="Cheyenne",
        county="Laramie",
        state="WY",
        operator="Microsoft",
        issuer="MSFT",
        trade_symbol="xyz:MSFT",
        venue="hl_xyz",
        lat="41.1240",
        lon="-104.8890",
        planned_mw="400",
        energized_mw="320",
        claimed_status="LIVE",
        iso_region="WECC",
        cooling_architecture="air",
    ),
    _site(
        site_id="g1_pryor_ok_googl",
        name="Pryor MidAmerica Cloud Campus",
        city="Pryor",
        county="Mayes",
        state="OK",
        operator="Google Cloud",
        issuer="GOOGL",
        trade_symbol="xyz:GOOGL",
        venue="hl_xyz",
        lat="36.2410",
        lon="-95.3290",
        planned_mw="550",
        energized_mw="480",
        claimed_status="LIVE",
        iso_region="SPP",
        cooling_architecture="evaporative",
    ),
    _site(
        site_id="g1_quincy_wa_msft",
        name="Quincy Columbia Basin Hydro Campus",
        city="Quincy",
        county="Grant",
        state="WA",
        operator="Microsoft",
        issuer="MSFT",
        trade_symbol="xyz:MSFT",
        venue="hl_xyz",
        lat="47.2340",
        lon="-119.8520",
        planned_mw="500",
        energized_mw="475",
        claimed_status="LIVE",
        iso_region="WECC",
        cooling_architecture="evaporative",
    ),
    _site(
        site_id="g1_midlothian_tx_cifr",
        name="Midlothian Ellis County ERCOT AI HPC Campus",
        city="Midlothian",
        county="Ellis",
        state="TX",
        operator="Cipher Mining / ERCOT North AI HPC",
        issuer="CIFR",
        trade_symbol="CIFR",
        venue="mt5_demo",
        lat="32.4820",
        lon="-96.9940",
        planned_mw="450",
        energized_mw="220",
        claimed_status="RAMPING",
        iso_region="ERCOT",
        cooling_architecture="liquid_cdus",
    ),
    _site(
        site_id="g1_boydton_va_msft",
        name="Boydton Mecklenburg Cloud Campus",
        city="Boydton",
        county="Mecklenburg",
        state="VA",
        operator="Microsoft",
        issuer="MSFT",
        trade_symbol="xyz:MSFT",
        venue="hl_xyz",
        lat="36.6670",
        lon="-78.3870",
        planned_mw="700",
        energized_mw="600",
        claimed_status="LIVE",
        iso_region="PJM",
        cooling_architecture="evaporative",
    ),
)

_CATALOG_BY_ID: Mapping[str, G1SiteSpec] = {s.site_id: s for s in G1_AI_DATACENTER_SITES}


def get_site_by_id(site_id: str) -> G1SiteSpec | None:
    return _CATALOG_BY_ID.get(site_id)


def _coerce_site_spec(raw: G1SiteSpec | Mapping[str, Any]) -> G1SiteSpec:
    if isinstance(raw, G1SiteSpec):
        spec = raw
    elif isinstance(raw, Mapping):
        bbox_raw = raw.get("bbox")
        if not isinstance(bbox_raw, (list, tuple)) or len(bbox_raw) != 4:
            raise gto.GroundTruthValidationError("site.bbox must be a 4-element (min_lon, min_lat, max_lon, max_lat)")
        bbox = tuple(_strict_decimal(x, "site.bbox") for x in bbox_raw)
        spec = G1SiteSpec(
            site_id=_strict_identifier(raw.get("site_id"), "site.site_id"),
            name=_strict_identifier(raw.get("name"), "site.name"),
            city=_strict_identifier(raw.get("city"), "site.city"),
            county=_strict_identifier(raw.get("county"), "site.county"),
            state=_strict_identifier(raw.get("state"), "site.state").upper(),
            country=_strict_identifier(raw.get("country", "US"), "site.country").upper(),
            operator=_strict_identifier(raw.get("operator"), "site.operator"),
            issuer=_strict_identifier(raw.get("issuer"), "site.issuer").upper(),
            trade_symbol=_strict_identifier(raw.get("trade_symbol"), "site.trade_symbol"),
            venue=_strict_identifier(raw.get("venue"), "site.venue").lower(),
            lat=_strict_decimal(raw.get("lat"), "site.lat", min_val=_D("-90"), max_val=_D("90")),
            lon=_strict_decimal(raw.get("lon"), "site.lon", min_val=_D("-180"), max_val=_D("180")),
            bbox=(bbox[0], bbox[1], bbox[2], bbox[3]),
            planned_mw=_strict_decimal(raw.get("planned_mw"), "site.planned_mw", allow_negative=False, allow_zero=False),
            energized_mw=_strict_decimal(raw.get("energized_mw"), "site.energized_mw", allow_negative=False, allow_zero=True),
            claimed_status=_strict_identifier(raw.get("claimed_status"), "site.claimed_status").upper(),
            iso_region=_strict_identifier(raw.get("iso_region"), "site.iso_region").upper(),
            cooling_architecture=_strict_identifier(raw.get("cooling_architecture"), "site.cooling_architecture").lower(),
        )
    else:
        raise gto.GroundTruthValidationError("site must be G1SiteSpec or mapping")

    min_lon, min_lat, max_lon, max_lat = spec.bbox
    if not (
        _D("-180") <= min_lon < spec.lon < max_lon <= _D("180")
        and _D("-90") <= min_lat < spec.lat < max_lat <= _D("90")
    ):
        raise gto.GroundTruthValidationError(f"site[{spec.site_id}] invalid bbox around (lat, lon)")
    if spec.energized_mw > spec.planned_mw:
        raise gto.GroundTruthValidationError(f"site[{spec.site_id}] energized_mw exceeds planned_mw")
    if spec.claimed_status not in gto._EXPECTED_UTILIZATION_BY_STATUS:
        raise gto.GroundTruthValidationError(f"site[{spec.site_id}] unsupported claimed_status")
    if spec.iso_region not in ALL_QUEUE_ISOS:
        raise gto.GroundTruthValidationError(f"site[{spec.site_id}] unsupported iso_region")
    if spec.cooling_architecture not in VALID_COOLING_ARCHITECTURES:
        raise gto.GroundTruthValidationError(f"site[{spec.site_id}] unsupported cooling_architecture")
    if spec.venue not in gto._VALID_VENUES:
        raise gto.GroundTruthValidationError(f"site[{spec.site_id}] unsupported venue")
    return spec


def validate_catalog(sites: Sequence[G1SiteSpec | Mapping[str, Any]] = G1_AI_DATACENTER_SITES) -> dict[str, Any]:
    """Validate site catalog invariants and summarize planned/energized MW by ISO, issuer, cooling."""
    if not sites:
        raise gto.GroundTruthValidationError("catalog sites must be non-empty")
    seen_ids: set[str] = set()
    clean: list[G1SiteSpec] = []
    by_iso: dict[str, dict[str, Any]] = {}
    by_issuer: dict[str, dict[str, Any]] = {}
    by_cooling: dict[str, int] = defaultdict(int)
    total_planned = _ZERO
    total_energized = _ZERO

    for raw in sites:
        spec = _coerce_site_spec(raw)
        if spec.site_id in seen_ids:
            raise gto.GroundTruthValidationError(f"duplicate site_id in catalog: {spec.site_id}")
        seen_ids.add(spec.site_id)
        clean.append(spec)
        total_planned += spec.planned_mw
        total_energized += spec.energized_mw
        by_cooling[spec.cooling_architecture] += 1

        iso_row = by_iso.setdefault(
            spec.iso_region, {"site_count": 0, "planned_mw": _ZERO, "energized_mw": _ZERO}
        )
        iso_row["site_count"] += 1
        iso_row["planned_mw"] += spec.planned_mw
        iso_row["energized_mw"] += spec.energized_mw

        iss_row = by_issuer.setdefault(
            spec.issuer,
            {"site_count": 0, "planned_mw": _ZERO, "energized_mw": _ZERO, "site_ids": []},
        )
        iss_row["site_count"] += 1
        iss_row["planned_mw"] += spec.planned_mw
        iss_row["energized_mw"] += spec.energized_mw
        iss_row["site_ids"].append(spec.site_id)

    for iss_row in by_issuer.values():
        iss_row["site_ids"].sort()

    with localcontext(_CTX):
        energized_ratio = _q(total_energized / total_planned, _Q4) if total_planned > _ZERO else _ZERO

    return {
        "site_count": len(clean),
        "total_planned_mw": total_planned,
        "total_energized_mw": total_energized,
        "catalog_energized_ratio": energized_ratio,
        "iso_regions": sorted(by_iso),
        "issuers": sorted(by_issuer),
        "cooling_architectures": dict(sorted(by_cooling.items())),
        "by_iso": {k: by_iso[k] for k in sorted(by_iso)},
        "by_issuer": {k: by_issuer[k] for k in sorted(by_issuer)},
    }


# ---------------------------------------------------------------------------
# Zero-Trust Public Transport (strict HTTPS allowlist, SSRF guard, zero creds)
# ---------------------------------------------------------------------------


def _validate_g1_g3_endpoint(url: str, params: Mapping[str, Any] | None) -> str:
    return suite.validate_public_url(
        url,
        params=params,
        allowed_hosts=G1_G3_PUBLIC_HOST_ALLOWLIST,
    )


def _encode_outbound_json_value(obj: Any) -> Any:
    """Encode STAC POST request body (Decimal coordinates become JSON numbers for STAC API)."""
    if obj is None or isinstance(obj, (bool, int, str)):
        return obj
    if isinstance(obj, Decimal):
        if not obj.is_finite():
            raise suite.RecorderDataError("NON_FINITE_NUMBER", "Non-finite Decimal in outbound STAC body")
        return float(obj)
    if isinstance(obj, float):
        raise suite.RecorderDataError("FLOAT_FORBIDDEN", "Raw float forbidden in outbound STAC body")
    if isinstance(obj, Mapping):
        return {str(k): _encode_outbound_json_value(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_encode_outbound_json_value(item) for item in obj]
    raise suite.RecorderDataError("UNSUPPORTED_PARAM_TYPE", f"Unsupported STAC param {type(obj).__name__}")


def default_g1_g3_transport(
    url: str,
    params: Mapping[str, Any] | None = None,
    timeout_s: float = suite.DEFAULT_TIMEOUT_S,
) -> Any:
    """Read-only public HTTPS transport for Planetary Computer STAC + public ERCOT/PJM/EIA feeds.

    Zero API keys, zero proxies, zero redirects, DNS public-IP SSRF guard, bounded reads.
    """
    timeout = suite._validate_timeout(timeout_s)
    _validate_g1_g3_endpoint(url, params)
    parts = urlsplit(url)
    hostname = (parts.hostname or "").lower()

    try:
        addr_infos = socket.getaddrinfo(hostname, 443, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise suite.RecorderError("DNS_FAILURE", f"DNS lookup failed for {hostname}: {type(exc).__name__}") from None
    if not addr_infos:
        raise suite.RecorderError("DNS_FAILURE", f"DNS returned no addresses for {hostname}")
    for info in addr_infos:
        suite.check_resolved_ip_public(info[4][0])

    headers = {
        "Accept": "application/geo+json, application/json, text/csv;q=0.8",
        "Accept-Encoding": "gzip",
        "User-Agent": suite.USER_AGENT,
    }
    if url in G1_STAC_POST_URLS:
        method = "POST"
        target_url = url
        encoded = _encode_outbound_json_value(dict(params or {}))
        body_bytes = json.dumps(encoded, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    else:
        method = "GET"
        body_bytes = None
        if params:
            target_url = url + ("&" if parts.query else "?") + urlencode(
                sorted((str(k), str(v)) for k, v in params.items())
            )
            _validate_g1_g3_endpoint(target_url, None)
        else:
            target_url = url

    req = urllib.request.Request(target_url, data=body_bytes, headers=headers, method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), suite._RefuseRedirect())
    try:
        resp = opener.open(req, timeout=timeout)
    except urllib.error.HTTPError as exc:
        code = exc.code
        exc.close()
        raise suite.RecorderError(f"HTTP_{code}", f"Upstream returned HTTP {code}") from None
    except suite.RecorderError:
        raise
    except TimeoutError:
        raise suite.RecorderError("TIMEOUT", "Public G1/G3 request timed out") from None
    except (urllib.error.URLError, OSError) as exc:
        if isinstance(getattr(exc, "reason", None), TimeoutError):
            raise suite.RecorderError("TIMEOUT", "Public G1/G3 request timed out") from None
        raise suite.RecorderError("NETWORK_ERROR", f"Network failure: {type(exc).__name__}") from None

    with resp:
        raw = suite._read_http_body_bounded(resp)
        content_type = (resp.headers.get("Content-Type") or "").lower()

    is_csv = parts.path.lower().endswith(".csv") or content_type.startswith(("text/csv", "text/plain"))
    if is_csv:
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise suite.RecorderDataError("MALFORMED_UTF8", "Upstream CSV is not valid UTF-8") from None
        if not text.strip():
            raise suite.RecorderDataError("EMPTY_RESPONSE", "Upstream CSV body is empty")
        return text
    return suite.decode_json_strict(raw)


# ---------------------------------------------------------------------------
# Deliverable 2: Zero-Key Public STAC Landsat-8/9 C2 L2 Thermal Scene Adapter
# ---------------------------------------------------------------------------


def _build_stac_search_payload(
    site: G1SiteSpec,
    *,
    decision_ts_ms: int,
    max_cloud_cover_pct: Decimal,
    lookback_days: int,
    limit: int,
    collections: Sequence[str] = G1_STAC_COLLECTIONS,
) -> dict[str, Any]:
    start_ts_ms = max(1, decision_ts_ms - lookback_days * _MS_PER_DAY)
    cols = [str(c).strip() for c in collections if str(c).strip()]
    if not cols:
        raise gto.GroundTruthValidationError("STAC collections must be non-empty")
    return {
        "collections": cols,
        "bbox": [site.bbox[0], site.bbox[1], site.bbox[2], site.bbox[3]],
        "datetime": f"{_ms_to_iso_utc(start_ts_ms)}/{_ms_to_iso_utc(decision_ts_ms)}",
        "limit": limit,
        "query": {
            "eo:cloud_cover": {"lte": max_cloud_cover_pct},
            "platform": {"in": sorted(G1_STAC_PLATFORMS)},
        },
    }


def _extract_optional_decimal(
    props: Mapping[str, Any],
    keys: Sequence[str],
    field: str,
    *,
    allow_negative: bool = True,
    min_val: Decimal | None = None,
    max_val: Decimal | None = None,
) -> Decimal | None:
    for key in keys:
        if key in props and props[key] is not None:
            return _strict_decimal(
                props[key],
                field,
                allow_negative=allow_negative,
                min_val=min_val,
                max_val=max_val,
            )
    return None


def stac_scene_to_thermal_observation(
    scene: Mapping[str, Any],
    *,
    roof_delta_t_c: Decimal | int | str | None = None,
    heat_footprint_pct: Decimal | int | str | None = None,
    sentinel2_construction_score: Decimal | int | str | None = None,
    baseline_delta_t_c: Decimal | int | str = _ZERO,
) -> gto.SatelliteThermalObservation:
    """Convert a parsed STAC scene (with pixel thermal measurements) into ``SatelliteThermalObservation``."""
    site_id = _strict_identifier(scene.get("site_id"), "scene.site_id")
    sensor = _strict_identifier(scene.get("sensor"), "scene.sensor").upper()
    obs_ts = _strict_int(scene.get("acquisition_ts_ms"), "scene.acquisition_ts_ms", min_val=1)
    pub_ts = _strict_int(scene.get("publication_ts_ms"), "scene.publication_ts_ms", min_val=1)
    cloud_unit = _strict_decimal(
        scene.get("cloud_cover_unit"),
        "scene.cloud_cover_unit",
        allow_negative=False,
        min_val=_ZERO,
        max_val=_ONE,
    )
    dt_raw = roof_delta_t_c if roof_delta_t_c is not None else scene.get("roof_delta_t_c")
    hf_raw = heat_footprint_pct if heat_footprint_pct is not None else scene.get("heat_footprint_pct")
    s2_raw = (
        sentinel2_construction_score
        if sentinel2_construction_score is not None
        else scene.get("sentinel2_construction_score")
    )
    base_raw = (
        baseline_delta_t_c
        if baseline_delta_t_c != _ZERO or scene.get("baseline_delta_t_c") is None
        else scene.get("baseline_delta_t_c")
    )
    return gto.SatelliteThermalObservation(
        site_id=site_id,
        sensor=sensor,
        observation_ts_ms=obs_ts,
        publication_ts_ms=pub_ts,
        roof_delta_t_c=_strict_decimal(dt_raw, "roof_delta_t_c"),
        heat_footprint_pct=_strict_decimal(hf_raw, "heat_footprint_pct", allow_negative=False, min_val=_ZERO, max_val=_ONE),
        sentinel2_construction_score=_strict_decimal(
            s2_raw, "sentinel2_construction_score", allow_negative=False, min_val=_ZERO, max_val=_ONE
        ),
        cloud_cover_pct=cloud_unit,
        baseline_delta_t_c=_strict_decimal(base_raw, "baseline_delta_t_c"),
    )


def parse_stac_thermal_feature_collection(
    raw: Any,
    *,
    site: G1SiteSpec | Mapping[str, Any],
    decision_ts_ms: int,
    max_cloud_cover_pct: Decimal = _DEFAULT_MAX_CLOUD_COVER_PCT,
    max_age_ms: int = _DEFAULT_LOOKBACK_DAYS * _MS_PER_DAY,
) -> dict[str, Any]:
    """Parse and strictly validate a STAC Landsat-8/9 C2 L2 FeatureCollection for one site.

    Enforces strict point-in-time causality: any scene with ``acquisition_ts_ms > decision_ts_ms``
    or ``publication_ts_ms > decision_ts_ms`` or ``publication_ts_ms < acquisition_ts_ms`` fails
    closed immediately with ``PointInTimeViolationError``.
    """
    spec = _coerce_site_spec(site)
    dec_ts = _strict_int(decision_ts_ms, "decision_ts_ms", min_val=1)
    max_cloud = _strict_decimal(
        max_cloud_cover_pct, "max_cloud_cover_pct", allow_negative=False, min_val=_ZERO, max_val=_HUNDRED
    )
    age_cap = _strict_int(max_age_ms, "max_age_ms", min_val=1)

    if isinstance(raw, (bytes, bytearray, str)):
        doc = suite.decode_json_strict(raw)
    elif isinstance(raw, Mapping):
        doc = suite.sanitize_upstream_payload(raw)
    else:
        raise gto.GroundTruthValidationError("STAC response must be a JSON object or string")

    if not isinstance(doc, Mapping) or doc.get("type") != "FeatureCollection":
        raise gto.GroundTruthValidationError("STAC response must have type='FeatureCollection'")
    features = doc.get("features")
    if not isinstance(features, list):
        raise gto.GroundTruthValidationError("STAC FeatureCollection missing features list")

    scenes: list[dict[str, Any]] = []
    observations: list[gto.SatelliteThermalObservation] = []
    seen_scene_ids: set[str] = set()
    cloud_filtered_count = 0
    platform_filtered_count = 0
    stale_filtered_count = 0

    with localcontext(_CTX):
        for idx, feat in enumerate(features):
            if not isinstance(feat, Mapping):
                raise gto.GroundTruthValidationError(f"STAC feature[{idx}] must be an object")
            scene_id = _strict_identifier(feat.get("id"), f"stac.features[{idx}].id")
            if scene_id in seen_scene_ids:
                continue
            props = feat.get("properties")
            if not isinstance(props, Mapping):
                raise gto.GroundTruthValidationError(f"STAC feature[{scene_id}] missing properties")

            acq_ts = _parse_utc_iso_ms(props.get("datetime"), f"stac[{scene_id}].datetime")
            if acq_ts > dec_ts:
                raise gto.PointInTimeViolationError(
                    f"future STAC scene rejected for site[{spec.site_id}]: "
                    f"acquisition_ts_ms {acq_ts} > decision_ts_ms {dec_ts}"
                )

            created_raw = props.get("created")
            if created_raw is not None:
                pub_ts = _parse_utc_iso_ms(created_raw, f"stac[{scene_id}].created")
                if pub_ts < acq_ts:
                    raise gto.PointInTimeViolationError(
                        f"STAC scene[{scene_id}] publication_ts_ms {pub_ts} < acquisition_ts_ms {acq_ts}"
                    )
                if pub_ts > dec_ts:
                    raise gto.PointInTimeViolationError(
                        f"future STAC publication rejected for site[{spec.site_id}]: "
                        f"publication_ts_ms {pub_ts} > decision_ts_ms {dec_ts}"
                    )
            else:
                pub_ts = acq_ts

            platform_raw = props.get("platform")
            if not isinstance(platform_raw, str) or not platform_raw.strip():
                raise gto.GroundTruthValidationError(f"STAC feature[{scene_id}] missing platform")
            platform = platform_raw.strip().lower()
            sensor = G1_STAC_PLATFORMS.get(platform)
            if sensor is None:
                platform_filtered_count += 1
                continue

            cloud_pct = _strict_decimal(
                props.get("eo:cloud_cover"),
                f"stac[{scene_id}].eo:cloud_cover",
                allow_negative=False,
                min_val=_ZERO,
                max_val=_HUNDRED,
            )
            if cloud_pct > max_cloud:
                cloud_filtered_count += 1
                continue

            if dec_ts - acq_ts > age_cap:
                stale_filtered_count += 1
                continue

            sun_elev = _extract_optional_decimal(
                props,
                ("view:sun_elevation",),
                f"stac[{scene_id}].view:sun_elevation",
                allow_negative=True,
                min_val=_D("-90"),
                max_val=_D("90"),
            )
            sun_az = _extract_optional_decimal(
                props,
                ("view:sun_azimuth",),
                f"stac[{scene_id}].view:sun_azimuth",
                allow_negative=False,
                min_val=_ZERO,
                max_val=_D("360"),
            )
            off_nadir = _extract_optional_decimal(
                props,
                ("view:off_nadir",),
                f"stac[{scene_id}].view:off_nadir",
                allow_negative=False,
                min_val=_ZERO,
                max_val=_D("90"),
            )

            assets = feat.get("assets")
            lwir11_available = isinstance(assets, Mapping) and isinstance(assets.get("lwir11"), Mapping)
            wrs_path = _clean_short_label(str(props["landsat:wrs_path"])) if props.get("landsat:wrs_path") is not None else None
            wrs_row = _clean_short_label(str(props["landsat:wrs_row"])) if props.get("landsat:wrs_row") is not None else None
            correction = _clean_short_label(props.get("landsat:correction")) or None
            collection_category = _clean_short_label(props.get("landsat:collection_category")) or None

            cloud_unit = _q(cloud_pct / _HUNDRED, _Q6)

            # Optional pixel-extracted thermal metrics (never fabricated when absent!)
            roof_dt = _extract_optional_decimal(
                props,
                ("apex:roof_delta_t_c", "thermal:roof_delta_t_c", "roof_delta_t_c"),
                f"stac[{scene_id}].roof_delta_t_c",
                allow_negative=True,
                min_val=_D("-50"),
                max_val=_D("80"),
            )
            heat_fp = _extract_optional_decimal(
                props,
                ("apex:heat_footprint_pct", "thermal:heat_footprint_pct", "heat_footprint_pct"),
                f"stac[{scene_id}].heat_footprint_pct",
                allow_negative=False,
                min_val=_ZERO,
                max_val=_ONE,
            )
            s2_score = _extract_optional_decimal(
                props,
                (
                    "apex:sentinel2_construction_score",
                    "thermal:sentinel2_construction_score",
                    "sentinel2_construction_score",
                ),
                f"stac[{scene_id}].sentinel2_construction_score",
                allow_negative=False,
                min_val=_ZERO,
                max_val=_ONE,
            )
            base_dt = _extract_optional_decimal(
                props,
                ("apex:baseline_delta_t_c", "thermal:baseline_delta_t_c", "baseline_delta_t_c"),
                f"stac[{scene_id}].baseline_delta_t_c",
                allow_negative=True,
                min_val=_D("-50"),
                max_val=_D("80"),
            )

            has_pixel_thermal = roof_dt is not None and heat_fp is not None and s2_score is not None
            scene_row: dict[str, Any] = {
                "scene_id": scene_id,
                "site_id": spec.site_id,
                "issuer": spec.issuer,
                "platform": platform,
                "sensor": sensor,
                "acquisition_utc": _ms_to_iso_utc(acq_ts),
                "acquisition_ts_ms": acq_ts,
                "publication_utc": _ms_to_iso_utc(pub_ts),
                "publication_ts_ms": pub_ts,
                "cloud_cover_pct": _q(cloud_pct, _Q4),
                "cloud_cover_unit": cloud_unit,
                "sun_elevation_deg": _q(sun_elev, _Q4) if sun_elev is not None else None,
                "sun_azimuth_deg": _q(sun_az, _Q4) if sun_az is not None else None,
                "off_nadir_deg": _q(off_nadir, _Q4) if off_nadir is not None else None,
                "lwir11_available": lwir11_available,
                "wrs_path": wrs_path,
                "wrs_row": wrs_row,
                "correction": correction,
                "collection_category": collection_category,
                "thermal_measurement_mode": (
                    "measured_lwir11_pixels" if has_pixel_thermal else "metadata_only_raster_pending"
                ),
            }
            if has_pixel_thermal:
                scene_row["roof_delta_t_c"] = roof_dt
                scene_row["heat_footprint_pct"] = heat_fp
                scene_row["sentinel2_construction_score"] = s2_score
                scene_row["baseline_delta_t_c"] = base_dt if base_dt is not None else _ZERO
                observations.append(
                    stac_scene_to_thermal_observation(
                        scene_row,
                        roof_delta_t_c=roof_dt,
                        heat_footprint_pct=heat_fp,
                        sentinel2_construction_score=s2_score,
                        baseline_delta_t_c=base_dt if base_dt is not None else _ZERO,
                    )
                )

            seen_scene_ids.add(scene_id)
            scenes.append(scene_row)

    scenes.sort(key=lambda r: (r["acquisition_ts_ms"], r["publication_ts_ms"], r["scene_id"]))
    lwir11_ready = sum(1 for s in scenes if s["lwir11_available"])
    latest = scenes[-1] if scenes else None
    return {
        "site_id": spec.site_id,
        "issuer": spec.issuer,
        "iso_region": spec.iso_region,
        "scene_count": len(scenes),
        "lwir11_ready_scene_count": lwir11_ready,
        "cloud_filtered_count": cloud_filtered_count,
        "platform_filtered_count": platform_filtered_count,
        "stale_filtered_count": stale_filtered_count,
        "latest_scene_id": latest["scene_id"] if latest else None,
        "latest_acquisition_ts_ms": latest["acquisition_ts_ms"] if latest else None,
        "latest_acquisition_utc": latest["acquisition_utc"] if latest else None,
        "latest_cloud_cover_pct": latest["cloud_cover_pct"] if latest else None,
        "latest_lwir11_available": latest["lwir11_available"] if latest else False,
        "measured_observation_count": len(observations),
        "status": "SCENES_READY" if lwir11_ready > 0 else ("SCENES_NO_LWIR11" if scenes else "NO_CLEAR_SCENES"),
        "scenes": scenes,
        "thermal_observations": observations,
    }


def query_g1_stac_thermal_scenes(
    sites: Sequence[G1SiteSpec | Mapping[str, Any]] | None = None,
    *,
    decision_ts_ms: int,
    transport: suite.TransportFn = default_g1_g3_transport,
    timeout_s: float = suite.DEFAULT_TIMEOUT_S,
    max_cloud_cover_pct: Decimal = _DEFAULT_MAX_CLOUD_COVER_PCT,
    lookback_days: int = _DEFAULT_LOOKBACK_DAYS,
    limit_per_site: int = _DEFAULT_LIMIT_PER_SITE,
    collections: Sequence[str] = G1_STAC_COLLECTIONS,
) -> dict[str, Any]:
    """Query Microsoft Planetary Computer public STAC for Landsat-8/9, ECOSTRESS & Sentinel-2 scenes.

    Strict point-in-time causality and NaN/Inf/schema validation fail closed on direct invocation.
    """
    if not callable(transport):
        raise gto.GroundTruthValidationError("transport must be callable(url, params, timeout_s)")
    dec_ts = _strict_int(decision_ts_ms, "decision_ts_ms", min_val=1)
    timeout = suite._validate_timeout(timeout_s)
    max_cloud = _strict_decimal(
        max_cloud_cover_pct, "max_cloud_cover_pct", allow_negative=False, min_val=_ZERO, max_val=_HUNDRED
    )
    lb_days = _strict_int(lookback_days, "lookback_days", min_val=1, max_val=365)
    lim = _strict_int(limit_per_site, "limit_per_site", min_val=1, max_val=50)
    target_sites = [_coerce_site_spec(s) for s in (G1_AI_DATACENTER_SITES if sites is None else sites)]
    if not target_sites:
        raise gto.GroundTruthValidationError("sites must be non-empty")

    by_site: dict[str, dict[str, Any]] = {}
    all_observations: list[gto.SatelliteThermalObservation] = []
    total_scenes = 0
    total_lwir11 = 0
    latest_acq: int | None = None

    for spec in target_sites:
        payload = _build_stac_search_payload(
            spec,
            decision_ts_ms=dec_ts,
            max_cloud_cover_pct=max_cloud,
            lookback_days=lb_days,
            limit=lim,
            collections=collections,
        )
        _validate_g1_g3_endpoint(PLANETARY_COMPUTER_STAC_SEARCH_URL, payload)
        raw = transport(PLANETARY_COMPUTER_STAC_SEARCH_URL, payload, timeout)
        parsed = parse_stac_thermal_feature_collection(
            raw,
            site=spec,
            decision_ts_ms=dec_ts,
            max_cloud_cover_pct=max_cloud,
            max_age_ms=lb_days * _MS_PER_DAY,
        )
        obs = parsed.pop("thermal_observations")
        all_observations.extend(obs)
        by_site[spec.site_id] = parsed
        total_scenes += parsed["scene_count"]
        total_lwir11 += parsed["lwir11_ready_scene_count"]
        if parsed["latest_acquisition_ts_ms"] is not None:
            latest_acq = (
                parsed["latest_acquisition_ts_ms"]
                if latest_acq is None
                else max(latest_acq, parsed["latest_acquisition_ts_ms"])
            )

    return {
        "decision_ts_ms": dec_ts,
        "collections": list(G1_STAC_COLLECTIONS),
        "max_cloud_cover_pct": max_cloud,
        "lookback_days": lb_days,
        "site_count": len(target_sites),
        "sites_with_scenes": sum(1 for r in by_site.values() if r["scene_count"] > 0),
        "sites_with_lwir11": sum(1 for r in by_site.values() if r["lwir11_ready_scene_count"] > 0),
        "total_scenes": total_scenes,
        "lwir11_ready_scenes": total_lwir11,
        "measured_thermal_observations_count": len(all_observations),
        "latest_acquisition_ts_ms": latest_acq,
        "by_site": {k: by_site[k] for k in sorted(by_site)},
        "thermal_observations": all_observations,
    }


# ---------------------------------------------------------------------------
# Deliverable 3: G3 Public Grid Interconnection Queue Adapter (ERCOT/PJM/EIA)
# ---------------------------------------------------------------------------


def _ci_lookup(row: Mapping[str, Any], *names: str) -> Any:
    for name in names:
        if name in row and row[name] not in (None, ""):
            return row[name]
    lowered = {str(k).strip().lower(): v for k, v in row.items()}
    for name in names:
        key = name.strip().lower()
        if key in lowered and lowered[key] not in (None, ""):
            return lowered[key]
    return None


def _coerce_opt_bool(value: Any) -> bool | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("true", "yes", "y", "1"):
            return True
        if low in ("false", "no", "n", "0"):
            return False
    return None


def _normalize_iso_region(raw_iso: Any, *, state: str = "", default_iso: str = "ERCOT") -> str:
    if isinstance(raw_iso, str) and raw_iso.strip():
        cand = raw_iso.strip().upper().replace("-", "").replace(" ", "")
        aliases = {
            "ERCOT": "ERCOT",
            "PJM": "PJM",
            "MISO": "MISO",
            "SPP": "SPP",
            "WECC": "WECC",
            "NYISO": "NYISO",
            "SERC": "SERC",
            "TVA": "SERC",
            "CAISO": "CAISO",
            "ISONE": "ISONE",
            "ISO_NE": "ISONE",
            "OTHER": "OTHER",
        }
        if cand in aliases:
            return aliases[cand]
    if state:
        st = state.strip().upper()
        if st == "TX":
            return "ERCOT"
        if st in ("VA", "OH", "PA", "NJ", "MD", "DE", "WV", "DC"):
            return "PJM"
        if st == "NY":
            return "NYISO"
        if st in ("OR", "WA", "AZ", "WY", "NV", "UT", "ID", "CO"):
            return "WECC"
        if st in ("OK", "KS", "NE"):
            return "SPP"
        if st in ("LA", "IA", "WI", "ND", "MN", "MI", "IL"):
            return "MISO"
        if st in ("TN", "GA", "NC", "SC", "AL", "MS"):
            return "SERC"
    fallback = default_iso.strip().upper()
    return fallback if fallback in ALL_QUEUE_ISOS else "OTHER"


def _classify_g3_status_and_delays(
    row: Mapping[str, Any],
) -> tuple[str, bool, list[str]]:
    """Map raw ERCOT/PJM/EIA queue status & delay fields into canonical status + delay reasons."""
    status_raw = str(
        _ci_lookup(row, "queue_status", "status", "status_raw", "project_status", "stage") or ""
    ).strip()
    status_low = status_raw.lower()
    funnel = str(_ci_lookup(row, "funnel_stage") or "").strip().lower()
    notes_low = str(
        _ci_lookup(row, "delay_reason", "notes", "substation_notes", "upgrade_status", "poi_location") or ""
    ).lower()

    is_commissioned = _coerce_opt_bool(_ci_lookup(row, "is_commissioned", "energized")) is True
    has_ia = _coerce_opt_bool(_ci_lookup(row, "has_ia", "ia_executed")) is True
    fis_complete = _coerce_opt_bool(_ci_lookup(row, "fis_complete")) is True
    cod_delayed = _coerce_opt_bool(_ci_lookup(row, "cod_delayed", "delayed")) is True
    substation_delay = _coerce_opt_bool(_ci_lookup(row, "substation_delay")) is True
    transformer_delay = _coerce_opt_bool(_ci_lookup(row, "transformer_delay")) is True

    delay_reasons: list[str] = []
    if cod_delayed:
        delay_reasons.append("COD_SLIPPAGE")
    if substation_delay or "substation delay" in notes_low or "substation backlog" in notes_low:
        delay_reasons.append("SUBSTATION_UPGRADE_DELAY")
    if transformer_delay or "transformer delay" in notes_low or "transformer lead" in notes_low:
        delay_reasons.append("TRANSFORMER_LEAD_TIME")

    orig_cod = _ci_lookup(row, "original_cod", "original_in_service_date")
    rev_cod = _ci_lookup(row, "revised_cod", "revised_in_service_date", "projected_cod")
    if isinstance(orig_cod, str) and isinstance(rev_cod, str):
        try:
            orig_ms = _parse_utc_iso_ms(orig_cod, "original_cod", allow_date_only=True, allow_naive_utc=True)
            rev_ms = _parse_utc_iso_ms(rev_cod, "revised_cod", allow_date_only=True, allow_naive_utc=True)
            if rev_ms > orig_ms and "COD_SLIPPAGE" not in delay_reasons:
                delay_reasons.append("COD_SLIPPAGE")
        except gto.GroundTruthValidationError:
            pass

    if "suspend" in status_low or "delay" in status_low or "hold" in status_low:
        if "QUEUE_SUSPENDED_OR_DELAYED" not in delay_reasons:
            delay_reasons.append("QUEUE_SUSPENDED_OR_DELAYED")

    # Canonical status priority
    if (
        is_commissioned
        or funnel == "5_commissioned"
        or any(tok in status_low for tok in ("energized", "in service", "commissioned", "operational", "commercial"))
    ):
        q_status = "ENERGIZED"
    elif any(tok in status_low for tok in ("withdrawn", "cancelled", "canceled", "deactivated", "annulled")):
        q_status = "WITHDRAWN"
    elif delay_reasons:
        q_status = "DELAYED"
    elif (
        has_ia
        or funnel in ("2_ia_fis_pending", "3_ia_fis_complete", "4_construction")
        or ("ia" in status_low and "no ia" not in status_low)
        or any(tok in status_low for tok in ("isa executed", "under construction", "engineering and procurement", "construction"))
    ):
        q_status = "IA_EXECUTED"
    elif (
        fis_complete
        or ("fis" in status_low and "fis not started" not in status_low)
        or any(tok in status_low for tok in ("facilities study", "system impact", "phase 2", "phase 3"))
    ):
        q_status = "FACILITIES_STUDY"
    else:
        q_status = "QUEUED"

    has_delay_flag = bool(delay_reasons) and q_status != "ENERGIZED"
    return q_status, has_delay_flag, sorted(set(delay_reasons))


_CAUSAL_MILESTONE_KEYS: frozenset[str] = frozenset({
    "screening_started",
    "screening_complete",
    "fis_requested",
    "fis_approved",
    "ia_signed",
    "approved_energization",
    "approved_sync",
})
_PLANNED_SCHEDULE_MILESTONE_KEYS: frozenset[str] = frozenset({
    "construction_start",
    "construction_end",
    "projected_cod",
    "target_cod",
    "estimated_cod",
})


def _extract_g3_record_filing_ts_ms(
    row: Mapping[str, Any],
    *,
    report_ts_ms: int | None,
    decision_ts_ms: int,
    rec_id: str,
) -> int:
    """Validate all causal historical/filing timestamps <= decision_ts_ms and return effective filing_ts_ms."""
    explicit_filing_ts: int | None = None
    for key in ("filing_ts_ms", "filing_date", "queue_date", "updated_at", "as_of_date"):
        val = _ci_lookup(row, key)
        if val is not None:
            ts = _parse_utc_iso_ms(val, f"g3[{rec_id}].{key}", allow_date_only=True, allow_naive_utc=True)
            if ts > decision_ts_ms:
                raise gto.PointInTimeViolationError(
                    f"future G3 queue timestamp rejected for [{rec_id}].{key}: {ts} > decision_ts_ms {decision_ts_ms}"
                )
            if explicit_filing_ts is None:
                explicit_filing_ts = ts

    # Check actual historical milestones strictly <= decision_ts_ms
    # (exclude forward-looking planned schedule dates like construction_start / construction_end / projected_cod)
    latest_milestone_ts: int | None = None
    milestones = row.get("milestones")
    if isinstance(milestones, Mapping):
        for mkey, mval in milestones.items():
            if mval is None or mval == "":
                continue
            mk_low = str(mkey).strip().lower()
            if mk_low in _PLANNED_SCHEDULE_MILESTONE_KEYS:
                continue
            mts = _parse_utc_iso_ms(
                mval, f"g3[{rec_id}].milestones.{mkey}", allow_date_only=True, allow_naive_utc=True
            )
            if mts > decision_ts_ms:
                raise gto.PointInTimeViolationError(
                    f"future G3 milestone rejected for [{rec_id}].{mkey}: {mts} > decision_ts_ms {decision_ts_ms}"
                )
            if mk_low in _CAUSAL_MILESTONE_KEYS or latest_milestone_ts is None:
                latest_milestone_ts = mts if latest_milestone_ts is None else max(latest_milestone_ts, mts)

    actual_isd = _ci_lookup(row, "actual_in_service_date", "energization_date")
    if actual_isd is not None:
        ats = _parse_utc_iso_ms(
            actual_isd, f"g3[{rec_id}].actual_in_service_date", allow_date_only=True, allow_naive_utc=True
        )
        if ats > decision_ts_ms:
            raise gto.PointInTimeViolationError(
                f"future G3 energization date rejected for [{rec_id}]: {ats} > decision_ts_ms {decision_ts_ms}"
            )
        latest_milestone_ts = ats if latest_milestone_ts is None else max(latest_milestone_ts, ats)

    if explicit_filing_ts is not None:
        return explicit_filing_ts
    if report_ts_ms is not None:
        return report_ts_ms
    if latest_milestone_ts is not None:
        return latest_milestone_ts
    return decision_ts_ms


def _parse_g3_raw_rows(raw: Any, *, feed_format: str = "auto") -> tuple[list[Mapping[str, Any]], int | None]:
    """Decode JSON or CSV queue payload into list of row mappings + optional report_ts_ms."""
    fmt = feed_format.strip().lower()
    if fmt not in ("auto", "json", "csv"):
        raise gto.GroundTruthValidationError(f"unsupported G3 feed format: {feed_format!r}")

    parsed_obj: Any = None
    csv_text: str | None = None

    if isinstance(raw, (bytes, bytearray)):
        if len(raw) > suite.MAX_RESPONSE_BYTES:
            raise gto.GroundTruthValidationError("G3 payload exceeds MAX_RESPONSE_BYTES")
        try:
            text = bytes(raw).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise gto.GroundTruthValidationError("G3 payload is not valid UTF-8") from exc
    elif isinstance(raw, str):
        if len(raw) > suite.MAX_RESPONSE_BYTES:
            raise gto.GroundTruthValidationError("G3 payload exceeds MAX_RESPONSE_BYTES")
        text = raw
    else:
        text = None

    if text is not None:
        stripped = text.strip()
        if not stripped:
            raise gto.GroundTruthValidationError("G3 queue payload is empty")
        if fmt == "json" or (fmt == "auto" and stripped[0] in ("{", "[")):
            parsed_obj = suite.decode_json_strict(stripped)
        else:
            csv_text = stripped
    elif isinstance(raw, (Mapping, list, tuple)):
        if fmt == "csv":
            raise gto.GroundTruthValidationError("CSV feed_format expects str/bytes payload")
        parsed_obj = suite.sanitize_upstream_payload(raw)
    else:
        raise gto.GroundTruthValidationError(f"unsupported G3 payload type {type(raw).__name__}")

    if csv_text is not None:
        reader = csv.DictReader(io.StringIO(csv_text))
        if not reader.fieldnames or len(reader.fieldnames) < 2:
            raise gto.GroundTruthValidationError("G3 CSV payload missing valid header row")
        rows: list[Mapping[str, Any]] = []
        for idx, row in enumerate(reader):
            if idx >= _MAX_CSV_ROWS:
                raise gto.GroundTruthValidationError("G3 CSV exceeds max row limit")
            if None in row:
                raise gto.GroundTruthValidationError(f"G3 CSV row {idx + 1} has malformed extra columns")
            rows.append(row)
        if not rows:
            raise gto.GroundTruthValidationError("G3 CSV payload contains zero data rows")
        return rows, None

    report_ts_ms: int | None = None
    if isinstance(parsed_obj, Mapping):
        for rkey in ("generated_at", "report_ts_ms", "as_of_date", "published_at"):
            if parsed_obj.get(rkey) is not None:
                report_ts_ms = _parse_utc_iso_ms(
                    parsed_obj[rkey],
                    f"g3.{rkey}",
                    allow_date_only=True,
                    allow_naive_utc=True,
                )
                break
        rows_raw = None
        for lkey in ("projects", "records", "data", "items", "queue"):
            if lkey in parsed_obj:
                rows_raw = parsed_obj[lkey]
                break
        if not isinstance(rows_raw, list):
            raise gto.GroundTruthValidationError("G3 JSON object missing project list")
    elif isinstance(parsed_obj, list):
        rows_raw = parsed_obj
    else:
        raise gto.GroundTruthValidationError("G3 JSON payload must be an object or list")

    out_rows: list[Mapping[str, Any]] = []
    for idx, item in enumerate(rows_raw):
        if not isinstance(item, Mapping):
            raise gto.GroundTruthValidationError(f"G3 row[{idx}] must be a mapping")
        out_rows.append(item)
    if not out_rows:
        raise gto.GroundTruthValidationError("G3 queue payload contains zero project rows")
    return out_rows, report_ts_ms


def _is_large_load_or_dc_project(
    row: Mapping[str, Any],
    capacity_mw: Decimal,
    matched_sites: Sequence[G1SiteSpec],
) -> bool:
    if matched_sites:
        return True
    explicit = _coerce_opt_bool(_ci_lookup(row, "large_load", "is_large_load", "data_center"))
    if explicit is not None:
        return explicit
    text = " ".join(
        str(_ci_lookup(row, k) or "")
        for k in ("load_type", "category", "project_type", "fuel_display", "name", "developer")
    ).lower()
    if any(tok in text for tok in ("data center", "datacenter", "large load", "hyperscale", "ai ", "hpc", "compute")):
        return True
    return capacity_mw >= _LARGE_LOAD_MIN_MW


def _normalize_g3_rows(
    rows: Sequence[Mapping[str, Any]],
    *,
    catalog: Sequence[G1SiteSpec],
    default_iso: str,
    decision_ts_ms: int,
    report_ts_ms: int | None,
    id_prefix: str = "g3_row",
) -> list[dict[str, Any]]:
    site_by_id = {s.site_id: s for s in catalog}
    sites_by_iso_county: dict[tuple[str, str], list[G1SiteSpec]] = defaultdict(list)
    sites_by_county_state: dict[tuple[str, str], list[G1SiteSpec]] = defaultdict(list)
    sites_by_issuer: dict[str, list[G1SiteSpec]] = defaultdict(list)
    for spec in catalog:
        norm_c = _normalize_county(spec.county)
        sites_by_iso_county[(spec.iso_region, norm_c)].append(spec)
        sites_by_county_state[(norm_c, spec.state.upper())].append(spec)
        sites_by_issuer[spec.issuer.upper()].append(spec)

    parsed_records: list[dict[str, Any]] = []
    derate_skipped_count = 0
    for idx, row in enumerate(rows):
        rec_id_raw = _ci_lookup(
            row, "project_id", "inr", "queue_number", "Queue Number", "queue_id", "id", "request_id"
        )
        rec_id = (
            _clean_short_label(str(rec_id_raw), fallback=f"{id_prefix}_{idx}")
            if rec_id_raw is not None
            else f"{id_prefix}_{idx}"
        )

        mw_raw = _ci_lookup(
            row,
            "capacity_mw",
            "interconnection_mw",
            "mw",
            "MFO",
            "MW Capacity",
            "MW In Service",
            "summer_mw",
            "nameplate_mw",
        )
        if mw_raw is None:
            raise gto.GroundTruthValidationError(f"g3[{rec_id}] missing capacity_mw")
        # Strictly validate finite Decimal & causal filing timestamp BEFORE skipping repower de-rates.
        capacity_mw = _strict_decimal(mw_raw, f"g3[{rec_id}].capacity_mw", allow_negative=True, allow_zero=True)
        filing_ts_ms = _extract_g3_record_filing_ts_ms(
            row, report_ts_ms=report_ts_ms, decision_ts_ms=decision_ts_ms, rec_id=rec_id
        )
        if capacity_mw < _ZERO:
            derate_skipped_count += 1
            continue

        state_raw = str(_ci_lookup(row, "state", "State") or "").strip().upper()[:2]
        iso_region = _normalize_iso_region(
            _ci_lookup(row, "iso_region", "iso", "ISO", "region", "RTO"),
            state=state_raw,
            default_iso=default_iso,
        )
        county_norm = _normalize_county(_ci_lookup(row, "county", "County"))
        q_status, delay_flag, delay_reasons = _classify_g3_status_and_delays(row)

        matched: list[G1SiteSpec] = []
        explicit_site_id = _ci_lookup(row, "site_id")
        if isinstance(explicit_site_id, str) and explicit_site_id.strip() in site_by_id:
            matched = [site_by_id[explicit_site_id.strip()]]
        else:
            explicit_issuer = _ci_lookup(row, "issuer", "ticker")
            if isinstance(explicit_issuer, str) and explicit_issuer.strip().upper() in sites_by_issuer:
                iss_sites = sites_by_issuer[explicit_issuer.strip().upper()]
                iso_narrow = [s for s in iss_sites if s.iso_region == iso_region]
                matched = iso_narrow or iss_sites
            elif county_norm and (iso_region, county_norm) in sites_by_iso_county:
                matched = list(sites_by_iso_county[(iso_region, county_norm)])
            elif county_norm and state_raw and (county_norm, state_raw) in sites_by_county_state:
                matched = list(sites_by_county_state[(county_norm, state_raw)])

        permit_raw = _coerce_opt_bool(_ci_lookup(row, "permit_verified", "has_ia", "is_commissioned"))
        if permit_raw is None:
            air_permit = str(_ci_lookup(row, "air_permit") or "").strip().lower()
            permit_verified = q_status in ("ENERGIZED", "IA_EXECUTED") or air_permit in ("approved", "not required")
        else:
            permit_verified = permit_raw

        parsed_records.append({
            "project_id": rec_id,
            "iso_region": iso_region,
            "state": state_raw or None,
            "county": county_norm or None,
            "capacity_mw": capacity_mw,
            "queue_status": q_status,
            "transformer_substation_delay": delay_flag,
            "delay_reason_codes": delay_reasons,
            "permit_verified": bool(permit_verified),
            "is_large_load_or_dc": _is_large_load_or_dc_project(row, capacity_mw, matched),
            "filing_ts_ms": filing_ts_ms,
            "matched_site_ids": sorted({s.site_id for s in matched}),
            "matched_issuers": sorted({s.issuer for s in matched}),
        })
    if not parsed_records:
        raise gto.GroundTruthValidationError("G3 queue payload contains zero non-negative MW capacity rows")
    return parsed_records


def parse_g3_grid_queue_payload(
    raw: Any,
    *,
    default_iso: str = "ERCOT",
    decision_ts_ms: int,
    sites: Sequence[G1SiteSpec | Mapping[str, Any]] = G1_AI_DATACENTER_SITES,
    feed_format: str = "auto",
) -> dict[str, Any]:
    """Parse structured ERCOT GIS / PJM / EIA grid interconnection queue JSON or CSV payload.

    Enforces strict point-in-time causality (``filing_ts_ms <= decision_ts_ms``), exact Decimal
    MW arithmetic, and fail-closed rejection of NaN/Inf/negative MW/future timestamps.
    """
    dec_ts = _strict_int(decision_ts_ms, "decision_ts_ms", min_val=1)
    catalog = [_coerce_site_spec(s) for s in sites]
    rows, report_ts_ms = _parse_g3_raw_rows(raw, feed_format=feed_format)
    if report_ts_ms is not None and report_ts_ms > dec_ts:
        raise gto.PointInTimeViolationError(
            f"future G3 report timestamp rejected: report_ts_ms {report_ts_ms} > decision_ts_ms {dec_ts}"
        )
    parsed_records = _normalize_g3_rows(
        rows,
        catalog=catalog,
        default_iso=default_iso,
        decision_ts_ms=dec_ts,
        report_ts_ms=report_ts_ms,
    )
    return _aggregate_g3_records(
        parsed_records,
        catalog=catalog,
        decision_ts_ms=dec_ts,
        report_ts_ms=report_ts_ms,
    )


def _aggregate_g3_records(
    records: Sequence[Mapping[str, Any]],
    *,
    catalog: Sequence[G1SiteSpec],
    decision_ts_ms: int,
    report_ts_ms: int | None,
) -> dict[str, Any]:
    by_iso_acc: dict[str, dict[str, Any]] = {}
    site_matches: dict[str, list[Mapping[str, Any]]] = defaultdict(list)

    for rec in records:
        iso = rec["iso_region"]
        acc = by_iso_acc.setdefault(
            iso,
            {
                "iso_region": iso,
                "project_count": 0,
                "active_project_count": 0,
                "large_load_dc_project_count": 0,
                "total_active_mw": _ZERO,
                "large_load_dc_mw": _ZERO,
                "energized_mw": _ZERO,
                "ia_executed_mw": _ZERO,
                "facilities_study_mw": _ZERO,
                "queued_mw": _ZERO,
                "delayed_mw": _ZERO,
                "withdrawn_mw": _ZERO,
                "delayed_project_count": 0,
                "delay_reason_codes": set(),
            },
        )
        mw: Decimal = rec["capacity_mw"]
        st: str = rec["queue_status"]
        acc["project_count"] += 1
        if st == "WITHDRAWN":
            acc["withdrawn_mw"] += mw
        else:
            acc["active_project_count"] += 1
            acc["total_active_mw"] += mw
            if rec["is_large_load_or_dc"]:
                acc["large_load_dc_project_count"] += 1
                acc["large_load_dc_mw"] += mw
            if st == "ENERGIZED":
                acc["energized_mw"] += mw
            elif st == "IA_EXECUTED":
                acc["ia_executed_mw"] += mw
            elif st == "FACILITIES_STUDY":
                acc["facilities_study_mw"] += mw
            elif st == "DELAYED":
                acc["delayed_mw"] += mw
            else:
                acc["queued_mw"] += mw

        if rec["transformer_substation_delay"]:
            acc["delayed_project_count"] += 1
            acc["delay_reason_codes"].update(rec["delay_reason_codes"])

        for sid in rec["matched_site_ids"]:
            site_matches[sid].append(rec)

    by_iso: dict[str, dict[str, Any]] = {}
    total_energized = _ZERO
    total_non_energized_active = _ZERO
    total_large_load_mw = _ZERO
    total_delayed_mw = _ZERO
    total_active_mw = _ZERO

    with localcontext(_CTX):
        for iso in sorted(by_iso_acc):
            acc = by_iso_acc[iso]
            non_en_active = (
                acc["ia_executed_mw"]
                + acc["facilities_study_mw"]
                + acc["queued_mw"]
                + acc["delayed_mw"]
            )
            if non_en_active > _ZERO:
                ratio = _q(acc["energized_mw"] / non_en_active, _Q4)
            elif acc["energized_mw"] > _ZERO:
                ratio = _ONE
            else:
                ratio = _ZERO
            active_mw = acc["total_active_mw"]
            en_share = _q(acc["energized_mw"] / active_mw, _Q4) if active_mw > _ZERO else _ZERO
            del_share = _q(acc["delayed_mw"] / active_mw, _Q4) if active_mw > _ZERO else _ZERO
            explicit_sub_tx = bool(
                acc["delay_reason_codes"].intersection({"SUBSTATION_UPGRADE_DELAY", "TRANSFORMER_LEAD_TIME"})
            )
            iso_delay_flag = bool(
                explicit_sub_tx
                or (acc["delayed_project_count"] > 0 and del_share >= _DELAY_SHARE_FLAG_THRESHOLD)
            )
            by_iso[iso] = {
                "iso_region": iso,
                "project_count": acc["project_count"],
                "active_project_count": acc["active_project_count"],
                "large_load_dc_project_count": acc["large_load_dc_project_count"],
                "total_active_mw": _q(active_mw, _Q4),
                "large_load_dc_mw": _q(acc["large_load_dc_mw"], _Q4),
                "energized_mw": _q(acc["energized_mw"], _Q4),
                "ia_executed_mw": _q(acc["ia_executed_mw"], _Q4),
                "facilities_study_mw": _q(acc["facilities_study_mw"], _Q4),
                "queued_mw": _q(acc["queued_mw"], _Q4),
                "delayed_mw": _q(acc["delayed_mw"], _Q4),
                "withdrawn_mw": _q(acc["withdrawn_mw"], _Q4),
                "energized_vs_queued_ratio": ratio,
                "energized_share_of_active": en_share,
                "delayed_project_count": acc["delayed_project_count"],
                "delayed_mw_share": del_share,
                "transformer_substation_delay_flag": iso_delay_flag,
                "delay_reason_codes": sorted(acc["delay_reason_codes"]),
            }
            total_energized += acc["energized_mw"]
            total_non_energized_active += non_en_active
            total_large_load_mw += acc["large_load_dc_mw"]
            total_delayed_mw += acc["delayed_mw"]
            total_active_mw += active_mw

        # Derive per-site GridPermitSignal objects + issuer power-energization lead signals
        site_grid_signals: list[gto.GridPermitSignal] = []
        site_queue_summaries: dict[str, dict[str, Any]] = {}
        issuer_sites: dict[str, list[G1SiteSpec]] = defaultdict(list)
        for spec in catalog:
            issuer_sites[spec.issuer].append(spec)

        for spec in catalog:
            matched = site_matches.get(spec.site_id, [])
            if not matched:
                continue
            active = [r for r in matched if r["queue_status"] != "WITHDRAWN"]
            en_mw = sum((r["capacity_mw"] for r in active if r["queue_status"] == "ENERGIZED"), _ZERO)
            ia_mw = sum((r["capacity_mw"] for r in active if r["queue_status"] == "IA_EXECUTED"), _ZERO)
            fis_mw = sum((r["capacity_mw"] for r in active if r["queue_status"] == "FACILITIES_STUDY"), _ZERO)
            q_mw = sum((r["capacity_mw"] for r in active if r["queue_status"] == "QUEUED"), _ZERO)
            del_mw = sum((r["capacity_mw"] for r in active if r["queue_status"] == "DELAYED"), _ZERO)
            act_mw = en_mw + ia_mw + fis_mw + q_mw + del_mw
            delay_codes = sorted({c for r in active for c in r["delay_reason_codes"]})
            has_delay = any(r["transformer_substation_delay"] for r in active)
            latest_filing = max(r["filing_ts_ms"] for r in matched)
            permit_ok = any(r["permit_verified"] for r in active) if active else False

            if not active:
                derived_status = "WITHDRAWN"
            elif has_delay and (
                del_mw >= en_mw
                or any(c in delay_codes for c in ("SUBSTATION_UPGRADE_DELAY", "TRANSFORMER_LEAD_TIME"))
            ):
                derived_status = "DELAYED"
            elif en_mw > _ZERO and (en_mw >= spec.energized_mw or en_mw >= act_mw * _D("0.30")):
                derived_status = "ENERGIZED"
            elif ia_mw > _ZERO:
                derived_status = "IA_EXECUTED"
            elif fis_mw > _ZERO:
                derived_status = "FACILITIES_STUDY"
            else:
                derived_status = "QUEUED"

            site_queue_summaries[spec.site_id] = {
                "site_id": spec.site_id,
                "issuer": spec.issuer,
                "iso_region": spec.iso_region,
                "matched_project_count": len(matched),
                "active_project_count": len(active),
                "derived_queue_status": derived_status,
                "active_mw": _q(act_mw, _Q4),
                "energized_mw": _q(en_mw, _Q4),
                "delayed_mw": _q(del_mw, _Q4),
                "transformer_substation_delay_flag": has_delay,
                "delay_reason_codes": delay_codes,
                "permit_verified": permit_ok,
                "latest_filing_ts_ms": latest_filing,
            }
            # Include in GridPermitSignal list if within thermal_and_onchain max_grid_filing_age_ms
            if decision_ts_ms - latest_filing <= gto.G1ThermalConfig().max_grid_filing_age_ms:
                site_grid_signals.append(
                    gto.GridPermitSignal(
                        site_id=spec.site_id,
                        iso_region=_to_scoring_iso(spec.iso_region),
                        queue_status=derived_status,
                        interconnection_mw=_q(act_mw, _Q4),
                        permit_verified=permit_ok,
                        filing_ts_ms=latest_filing,
                    )
                )

        issuer_power_signals: dict[str, dict[str, Any]] = {}
        for issuer in sorted(issuer_sites):
            specs = issuer_sites[issuer]
            planned = sum((s.planned_mw for s in specs), _ZERO)
            cat_en = sum((s.energized_mw for s in specs), _ZERO)
            matched_summaries = [site_queue_summaries[s.site_id] for s in specs if s.site_id in site_queue_summaries]
            q_active_mw = sum((m["active_mw"] for m in matched_summaries), _ZERO)
            q_en_mw = sum((m["energized_mw"] for m in matched_summaries), _ZERO)
            q_del_mw = sum((m["delayed_mw"] for m in matched_summaries), _ZERO)
            q_non_en = max(_ZERO, q_active_mw - q_en_mw)
            if q_non_en > _ZERO:
                iss_ratio = _q(q_en_mw / q_non_en, _Q4)
            elif q_en_mw > _ZERO:
                iss_ratio = _ONE
            else:
                iss_ratio = _ZERO
            del_share = _q(q_del_mw / q_active_mw, _Q4) if q_active_mw > _ZERO else _ZERO
            iss_delay_flag = any(m["transformer_substation_delay_flag"] for m in matched_summaries)
            iss_delay_codes = sorted({c for m in matched_summaries for c in m["delay_reason_codes"]})

            if not matched_summaries:
                lead_signal = "NO_QUEUE_COVERAGE"
                lead_score = _ZERO
            elif iss_delay_flag and (del_share >= _D("0.20") or q_en_mw == _ZERO):
                lead_signal = "GRID_DELAY_HEADWIND"
                lead_score = -_q(min(_ONE, max(_D("0.35"), del_share)), _Q4)
            elif q_en_mw > _ZERO and iss_ratio >= _D("0.35") and not iss_delay_flag:
                lead_signal = "ENERGIZATION_LEAD_BULLISH"
                lead_score = _q(min(_ONE, iss_ratio), _Q4)
            else:
                lead_signal = "QUEUE_BUILDING_NEUTRAL"
                lead_score = _q(min(_D("0.30"), iss_ratio * _D("0.5")), _Q4)

            issuer_power_signals[issuer] = {
                "issuer": issuer,
                "site_count": len(specs),
                "matched_site_count": len(matched_summaries),
                "planned_mw": _q(planned, _Q4),
                "catalog_energized_mw": _q(cat_en, _Q4),
                "queue_active_mw": _q(q_active_mw, _Q4),
                "queue_energized_mw": _q(q_en_mw, _Q4),
                "queue_delayed_mw": _q(q_del_mw, _Q4),
                "energized_vs_queued_ratio": iss_ratio,
                "delayed_mw_share": del_share,
                "transformer_substation_delay_flag": iss_delay_flag,
                "delay_reason_codes": iss_delay_codes,
                "power_lead_signal": lead_signal,
                "lead_score": lead_score,
            }

        overall_ratio = (
            _q(total_energized / total_non_energized_active, _Q4)
            if total_non_energized_active > _ZERO
            else (_ONE if total_energized > _ZERO else _ZERO)
        )
        latest_filing_overall = max((r["filing_ts_ms"] for r in records), default=report_ts_ms)

    return {
        "decision_ts_ms": decision_ts_ms,
        "report_ts_ms": report_ts_ms,
        "latest_filing_ts_ms": latest_filing_overall,
        "total_projects": len(records),
        "total_active_mw": _q(total_active_mw, _Q4),
        "total_large_load_dc_mw": _q(total_large_load_mw, _Q4),
        "total_energized_mw": _q(total_energized, _Q4),
        "total_delayed_mw": _q(total_delayed_mw, _Q4),
        "overall_energized_vs_queued_ratio": overall_ratio,
        "iso_count": len(by_iso),
        "by_iso": by_iso,
        "matched_site_count": len(site_queue_summaries),
        "site_queue_summaries": {k: site_queue_summaries[k] for k in sorted(site_queue_summaries)},
        "issuer_power_signals": issuer_power_signals,
        "grid_permit_signals": site_grid_signals,
    }


def record_g3_grid_interconnection_queue(
    *,
    decision_ts_ms: int,
    sites: Sequence[G1SiteSpec | Mapping[str, Any]] | None = None,
    transport: suite.TransportFn = default_g1_g3_transport,
    feeds: Sequence[Mapping[str, Any]] | None = None,
    timeout_s: float = suite.DEFAULT_TIMEOUT_S,
    offline_only: bool = False,
) -> dict[str, Any]:
    """Fetch and/or parse structured ERCOT GIS / PJM / EIA grid interconnection queue feeds.

    Direct invocation fails closed on PointInTimeViolationError, NaN/Inf, unallowlisted URLs,
    or malformed payloads.
    """
    dec_ts = _strict_int(decision_ts_ms, "decision_ts_ms", min_val=1)
    timeout = suite._validate_timeout(timeout_s)
    catalog = [_coerce_site_spec(s) for s in (G1_AI_DATACENTER_SITES if sites is None else sites)]
    if not catalog:
        raise gto.GroundTruthValidationError("sites must be non-empty")

    feed_specs = list(DEFAULT_G3_QUEUE_FEEDS if feeds is None else feeds)
    if offline_only:
        feed_specs = [f for f in feed_specs if "payload" in f]
        if not feed_specs:
            return _aggregate_g3_records(
                [],
                catalog=catalog,
                decision_ts_ms=dec_ts,
                report_ts_ms=None,
            )

    if any("url" in f and "payload" not in f for f in feed_specs) and not callable(transport):
        raise gto.GroundTruthValidationError("transport must be callable(url, params, timeout_s)")

    combined_records: list[dict[str, Any]] = []
    latest_report_ts: int | None = None
    feed_statuses: dict[str, dict[str, Any]] = {}

    for idx, spec in enumerate(feed_specs):
        if not isinstance(spec, Mapping):
            raise gto.GroundTruthValidationError(f"G3 feed spec[{idx}] must be a mapping")
        source_name = _strict_identifier(spec.get("source", f"g3_feed_{idx}"), "feed.source")
        default_iso = str(spec.get("iso", "ERCOT")).strip().upper()
        feed_format = str(spec.get("format", "auto")).strip().lower()

        if "payload" in spec:
            raw = spec["payload"]
        else:
            url = spec.get("url")
            params = spec.get("params")
            if not isinstance(url, str):
                raise gto.GroundTruthValidationError(f"G3 feed[{source_name}] missing url or payload")
            _validate_g1_g3_endpoint(url, params)
            raw = transport(url, params, timeout)

        rows, rep_ts = _parse_g3_raw_rows(raw, feed_format=feed_format)
        if rep_ts is not None:
            if rep_ts > dec_ts:
                raise gto.PointInTimeViolationError(
                    f"future G3 report timestamp rejected for [{source_name}]: {rep_ts} > {dec_ts}"
                )
            latest_report_ts = rep_ts if latest_report_ts is None else max(latest_report_ts, rep_ts)

        normalized = _normalize_g3_rows(
            rows,
            catalog=catalog,
            default_iso=default_iso,
            decision_ts_ms=dec_ts,
            report_ts_ms=rep_ts,
            id_prefix=source_name,
        )
        combined_records.extend(normalized)
        feed_statuses[source_name] = {
            "status": "OK",
            "project_count": len(normalized),
            "report_ts_ms": rep_ts,
        }

    agg = _aggregate_g3_records(
        combined_records,
        catalog=catalog,
        decision_ts_ms=dec_ts,
        report_ts_ms=latest_report_ts,
    )
    agg["feeds"] = feed_statuses
    return agg


# ---------------------------------------------------------------------------
# Deliverable 4A: Causal prefix_sha256 Proof & Deliberate Leaky Negative Control
# ---------------------------------------------------------------------------

_PERTURBATION_NAMES: tuple[str, ...] = ("truncate", "shuffle", "reverse", "negate", "perturb")


def _prefix_sha256(encoded_items: Sequence[str]) -> str:
    h = hashlib.sha256()
    for item in encoded_items:
        b = item.encode("utf-8")
        h.update(len(b).to_bytes(4, "big"))
        h.update(b)
    return h.hexdigest()


def build_g1_g3_causal_timeline(base_ts_ms: int = SAMPLE_DECISION_TS_MS) -> list[dict[str, Any]]:
    """Build a deterministic 6-step timeline over real catalog sites with STAC + ERCOT/PJM payloads."""
    base_ts = _strict_int(base_ts_ms, "base_ts_ms", min_val=100 * _MS_PER_DAY)
    abilene = _CATALOG_BY_ID["g1_abilene_tx_stargate"]
    ashburn = _CATALOG_BY_ID["g1_ashburn_va_amzn"]
    sites = (abilene, ashburn)

    # Thermal delta-T trajectory across 6 decision timestamps (cold -> ramping -> hot)
    abilene_dts = [_D("-1.0"), _D("-0.5"), _D("2.5"), _D("6.0"), _D("8.5"), _D("9.0")]
    ashburn_dts = [_D("-0.8"), _D("1.0"), _D("4.5"), _D("7.5"), _D("8.2"), _D("8.8")]
    queue_states = [
        ("DELAYED", True, "DELAYED", True),
        ("DELAYED", True, "FACILITIES_STUDY", False),
        ("FACILITIES_STUDY", False, "IA_EXECUTED", False),
        ("IA_EXECUTED", False, "ENERGIZED", False),
        ("ENERGIZED", False, "ENERGIZED", False),
        ("ENERGIZED", False, "ENERGIZED", False),
    ]

    frames: list[dict[str, Any]] = []
    step_ms = 6 * _MS_PER_HOUR
    for idx in range(6):
        dec_ts = base_ts + idx * step_ms
        acq_ts = dec_ts - 3 * _MS_PER_HOUR
        pub_ts = dec_ts - _MS_PER_HOUR
        filing_ts = dec_ts - 2 * _MS_PER_HOUR
        ab_dt = abilene_dts[idx]
        as_dt = ashburn_dts[idx]
        ab_q, ab_del, as_q, as_del = queue_states[idx]

        stac_by_site = {
            abilene.site_id: {
                "type": "FeatureCollection",
                "features": [
                    {
                        "id": f"LC09_L2SP_029038_CAUSAL_{idx:02d}_AB",
                        "properties": {
                            "datetime": _ms_to_iso_utc(acq_ts),
                            "created": _ms_to_iso_utc(pub_ts),
                            "platform": "landsat-9",
                            "eo:cloud_cover": "4.5",
                            "view:sun_elevation": "38.2",
                            "apex:roof_delta_t_c": str(ab_dt),
                            "apex:heat_footprint_pct": "0.05" if ab_dt <= _ZERO else "0.82",
                            "apex:sentinel2_construction_score": "0.85",
                        },
                        "assets": {"lwir11": {"type": "image/tiff"}},
                    }
                ],
            },
            ashburn.site_id: {
                "type": "FeatureCollection",
                "features": [
                    {
                        "id": f"LC08_L2SP_015033_CAUSAL_{idx:02d}_AS",
                        "properties": {
                            "datetime": _ms_to_iso_utc(acq_ts),
                            "created": _ms_to_iso_utc(pub_ts),
                            "platform": "landsat-8",
                            "eo:cloud_cover": "6.0",
                            "view:sun_elevation": "41.1",
                            "apex:roof_delta_t_c": str(as_dt),
                            "apex:heat_footprint_pct": "0.00" if as_dt <= _ZERO else "0.88",
                            "apex:sentinel2_construction_score": "0.95",
                        },
                        "assets": {"lwir11": {"type": "image/tiff"}},
                    }
                ],
            },
        }
        g3_payload = {
            "generated_at": _ms_to_iso_utc(filing_ts),
            "projects": [
                {
                    "project_id": f"26INR010{idx}",
                    "iso_region": "ERCOT",
                    "county": "Taylor",
                    "state": "TX",
                    "site_id": abilene.site_id,
                    "capacity_mw": "600",
                    "queue_status": ab_q,
                    "cod_delayed": ab_del,
                    "substation_delay": ab_del,
                    "permit_verified": not ab_del,
                    "filing_ts_ms": filing_ts,
                },
                {
                    "project_id": f"AF2-40{idx}",
                    "iso_region": "PJM",
                    "county": "Loudoun",
                    "state": "VA",
                    "site_id": ashburn.site_id,
                    "capacity_mw": "850",
                    "queue_status": as_q,
                    "cod_delayed": as_del,
                    "substation_delay": as_del,
                    "permit_verified": not as_del,
                    "filing_ts_ms": filing_ts,
                },
            ],
        }
        frames.append({
            "decision_ts_ms": dec_ts,
            "sites": sites,
            "stac_by_site": stac_by_site,
            "g3_payload": g3_payload,
        })
    return frames


def _eval_single_g1_g3_frame(
    frame: Mapping[str, Any],
    *,
    g1_cfg: gto.G1ThermalConfig | None = None,
) -> str:
    dec_ts = _strict_int(frame["decision_ts_ms"], "frame.decision_ts_ms", min_val=1)
    sites = [_coerce_site_spec(s) for s in frame["sites"]]
    stac_map = frame["stac_by_site"]
    obs: list[gto.SatelliteThermalObservation] = []
    for spec in sites:
        parsed_stac = parse_stac_thermal_feature_collection(
            stac_map[spec.site_id],
            site=spec,
            decision_ts_ms=dec_ts,
        )
        obs.extend(parsed_stac["thermal_observations"])
    g3_res = parse_g3_grid_queue_payload(
        frame["g3_payload"],
        default_iso="ERCOT",
        decision_ts_ms=dec_ts,
        sites=sites,
    )
    dc_sites = [s.to_datacenter_site(dec_ts) for s in sites]
    scored = gto.score_g1_datacenter_thermal(
        dc_sites,
        obs,
        dec_ts,
        grid_signals=g3_res["grid_permit_signals"],
        cfg=g1_cfg,
    )
    digest_body = {
        "decision_ts_ms": dec_ts,
        "issuer_signals": scored["issuer_signals"],
        "issuer_power_signals": g3_res["issuer_power_signals"],
    }
    return suite.sha256_canonical(digest_body)


def causal_g1_g3_series(
    frames: Sequence[Mapping[str, Any]],
    *,
    g1_cfg: gto.G1ThermalConfig | None = None,
) -> list[str]:
    """Pure causal G1/G3 series evaluator: frame k depends strictly on data with ts <= t_k."""
    if not frames:
        raise gto.GroundTruthValidationError("frames must be non-empty")
    out: list[str] = []
    prev_ts: int | None = None
    for idx, frame in enumerate(frames):
        ts = _strict_int(frame["decision_ts_ms"], f"frames[{idx}].decision_ts_ms", min_val=1)
        if prev_ts is not None and ts < prev_ts:
            raise gto.GroundTruthValidationError(f"frames must be non-decreasing at index {idx}")
        prev_ts = ts
        out.append(_eval_single_g1_g3_frame(frame, g1_cfg=g1_cfg))
    return out


def leaky_g1_g3_series(
    frames: Sequence[Mapping[str, Any]],
    *,
    g1_cfg: gto.G1ThermalConfig | None = None,
) -> list[str]:
    """DELIBERATELY LEAKY negative control: peeks one step ahead into frame k+1's future data.

    ``prove_g1_g3_causality`` MUST detect and reject this leaky function; passing it would mean
    the causal proof is vacuous.
    """
    base = causal_g1_g3_series(frames, g1_cfg=g1_cfg)
    leaked: list[str] = []
    n = len(base)
    for idx in range(n):
        future_hash = base[min(idx + 1, n - 1)]
        leaked.append(suite.sha256_canonical({"causal": base[idx], "future_peek": future_hash}))
    return leaked


def _retime_and_mutate_g1_g3_frame(
    frame: Mapping[str, Any],
    new_decision_ts: int,
    rng: random.Random,
    *,
    mutate: bool,
    negate: bool,
) -> dict[str, Any]:
    old_ts = frame["decision_ts_ms"]
    delta = new_decision_ts - old_ts
    shift_dt = _D("-4.0") if negate else (_D(str(rng.randint(2, 6))) if mutate else _ZERO)

    new_stac: dict[str, Any] = {}
    for sid, fc in frame["stac_by_site"].items():
        new_feats = []
        for feat in fc["features"]:
            props = dict(feat["properties"])
            old_acq = _parse_utc_iso_ms(props["datetime"], "datetime")
            old_pub = _parse_utc_iso_ms(props["created"], "created")
            props["datetime"] = _ms_to_iso_utc(old_acq + delta)
            props["created"] = _ms_to_iso_utc(old_pub + delta)
            if "apex:roof_delta_t_c" in props:
                dt_val = _D(str(props["apex:roof_delta_t_c"]))
                new_dt = -dt_val if negate else (dt_val + shift_dt)
                props["apex:roof_delta_t_c"] = str(new_dt)
                props["apex:heat_footprint_pct"] = "0.00" if new_dt <= _ZERO else "0.90"
            new_feats.append({
                "id": feat["id"],
                "properties": props,
                "assets": dict(feat.get("assets", {})),
            })
        new_stac[sid] = {"type": "FeatureCollection", "features": new_feats}

    g3_old = frame["g3_payload"]
    old_gen = _parse_utc_iso_ms(g3_old["generated_at"], "generated_at", allow_naive_utc=True)
    new_projects = []
    for proj in g3_old["projects"]:
        p = dict(proj)
        p["filing_ts_ms"] = int(p["filing_ts_ms"]) + delta
        if negate:
            p["queue_status"] = "DELAYED" if p["queue_status"] == "ENERGIZED" else "ENERGIZED"
            p["cod_delayed"] = p["queue_status"] == "DELAYED"
            p["substation_delay"] = p["queue_status"] == "DELAYED"
        elif mutate:
            p["capacity_mw"] = str(_D(str(p["capacity_mw"])) + _D("250"))
            p["queue_status"] = "DELAYED"
            p["cod_delayed"] = True
            p["substation_delay"] = True
        new_projects.append(p)

    return {
        "decision_ts_ms": new_decision_ts,
        "sites": frame["sites"],
        "stac_by_site": new_stac,
        "g3_payload": {
            "generated_at": _ms_to_iso_utc(old_gen + delta),
            "projects": new_projects,
        },
    }


def _run_prefix_invariance(
    rows: Sequence[Mapping[str, Any]],
    *,
    boundaries: Sequence[int],
    seed: int,
    signal_fn: Callable[[Sequence[Mapping[str, Any]]], Sequence[str]],
) -> dict[str, Any]:
    baseline = list(signal_fn(rows))
    if len(baseline) != len(rows):
        raise gto.GroundTruthValidationError("signal_fn output length must match input frame count")
    rng = random.Random(seed)
    prefix_hashes: dict[str, str] = {}

    for cut in boundaries:
        prefix = list(rows[:cut])
        suffix = list(rows[cut:])
        cut_ts = prefix[-1]["decision_ts_ms"]
        shuffled = suffix.copy()
        rng.shuffle(shuffled)

        def _build_suffix(seq: Sequence[Mapping[str, Any]], *, mutate: bool, negate: bool) -> list[dict[str, Any]]:
            return [
                _retime_and_mutate_g1_g3_frame(fr, cut_ts + k * 6 * _MS_PER_HOUR, rng, mutate=mutate, negate=negate)
                for k, fr in enumerate(seq, start=1)
            ]

        variants = {
            "truncate": [],
            "shuffle": _build_suffix(shuffled, mutate=False, negate=False),
            "reverse": _build_suffix(suffix[::-1], mutate=False, negate=False),
            "negate": _build_suffix(suffix, mutate=True, negate=True),
            "perturb": _build_suffix(shuffled, mutate=True, negate=False),
        }
        expected = baseline[:cut]
        prefix_hashes[str(cut)] = _prefix_sha256(expected)
        for pname in _PERTURBATION_NAMES:
            observed = list(signal_fn(prefix + variants[pname]))[:cut]
            if observed != expected:
                offending = next(i for i, (a, b) in enumerate(zip(expected, observed)) if a != b)
                return {
                    "passed": False,
                    "prefix_sha256": prefix_hashes,
                    "cut": cut,
                    "perturbation": pname,
                    "offending_index": offending,
                    "actual_sha256": _prefix_sha256(observed),
                    "cuts_checked": len(prefix_hashes),
                    "perturbations_checked": list(_PERTURBATION_NAMES),
                }

    return {
        "passed": True,
        "prefix_sha256": prefix_hashes,
        "offending_index": None,
        "cuts_checked": len(prefix_hashes),
        "perturbations_checked": list(_PERTURBATION_NAMES),
    }


def prove_g1_g3_causality(
    timeline_frames: Sequence[Mapping[str, Any]] | None = None,
    *,
    cuts: Sequence[int] | None = None,
    seed: int = 0,
    g1_cfg: gto.G1ThermalConfig | None = None,
    fn: Callable[[Sequence[Mapping[str, Any]]], Sequence[str]] | None = None,
) -> dict[str, Any]:
    """Prove G1/G3 prefix_sha256 lookahead invariance across 5 suffix perturbations + leaky negative control."""
    rows = list(build_g1_g3_causal_timeline() if timeline_frames is None else timeline_frames)
    if len(rows) < 2:
        raise gto.GroundTruthValidationError("prove_g1_g3_causality requires at least 2 timeline frames")
    seed_i = _strict_int(seed, "seed", min_val=0)
    boundaries = (
        list(range(1, len(rows)))
        if cuts is None
        else sorted({_strict_int(c, "cut", min_val=1, max_val=len(rows) - 1) for c in cuts})
    )
    if not boundaries:
        raise gto.GroundTruthValidationError("at least one valid cut in [1, n-1] is required")

    target_fn = fn if fn is not None else (lambda seq: causal_g1_g3_series(seq, g1_cfg=g1_cfg))
    causal_res = _run_prefix_invariance(rows, boundaries=boundaries, seed=seed_i, signal_fn=target_fn)
    leaky_res = _run_prefix_invariance(
        rows,
        boundaries=boundaries,
        seed=seed_i,
        signal_fn=lambda seq: leaky_g1_g3_series(seq, g1_cfg=g1_cfg),
    )
    leaky_detected = not leaky_res["passed"]
    return {
        "passed": bool(causal_res["passed"] and leaky_detected),
        "causal_passed": causal_res["passed"],
        "prefix_sha256": causal_res["prefix_sha256"],
        "cuts_checked": causal_res["cuts_checked"],
        "perturbations_checked": causal_res["perturbations_checked"],
        "offending_index": causal_res["offending_index"],
        "cut": causal_res.get("cut"),
        "perturbation": causal_res.get("perturbation"),
        "leaky_negative_control": {
            "passed": leaky_res["passed"],
            "detected": leaky_detected,
            "cut": leaky_res.get("cut"),
            "perturbation": leaky_res.get("perturbation"),
            "offending_index": leaky_res.get("offending_index"),
        },
    }


# ---------------------------------------------------------------------------
# Deliverable 4B: Sealed Snapshot Builder, Verifier & Deduplicated JSONL Tape
# ---------------------------------------------------------------------------


def _seal_snapshot(body: Mapping[str, Any]) -> dict[str, Any]:
    merged = {**_FLAGS, **body}
    doc = json.loads(suite.canonical_json_str(merged))
    digest = suite.sha256_canonical(doc)
    doc["snapshot_sha256"] = digest
    doc["content_sha256"] = digest
    _assert_viewer_safe(doc)
    return doc


def _hash_matches(doc: Mapping[str, Any], field: str) -> bool:
    stored = doc.get(field)
    if not isinstance(stored, str) or _HEX64_RE.fullmatch(stored) is None:
        return False
    expected = suite.sha256_canonical({k: v for k, v in doc.items() if k not in {"snapshot_sha256", "content_sha256"}})
    return hmac.compare_digest(stored, expected)


def verify_g1_g3_snapshot(doc: Any) -> bool:
    """Verify schema, shadow flags, zero-float canonicalization, viewer safety, and SHA-256."""
    try:
        if not isinstance(doc, Mapping):
            return False
        if doc.get("schema") != SCHEMA:
            return False
        if (
            doc.get("paper_shadow_only") is not True
            or doc.get("live_order_capable") is not False
            or doc.get("read_only_public_data") is not True
            or doc.get("viewer_safe") is not True
            or doc.get("execution_mode") != EXECUTION_MODE
        ):
            return False
        # canonical_json_str fails closed on any raw float or non-finite value
        suite.canonical_json_str(doc)
        if not _hash_matches(doc, "snapshot_sha256"):
            return False
        if "content_sha256" in doc and not _hash_matches(doc, "content_sha256"):
            return False
        _assert_viewer_safe(doc)
        return True
    except (suite.RecorderError, ValueError, TypeError, RecursionError):
        return False


def verify_g1_g3_jsonl_record(record: Any) -> bool:
    """Verify a JSONL manifest line written to ``g1_g3_ground_truth.jsonl``."""
    try:
        if not isinstance(record, Mapping):
            return False
        if not suite.verify_record_manifest(record):
            return False
        payload = record.get("payload")
        if not verify_g1_g3_snapshot(payload):
            return False
        if record.get("data_contract") != SCHEMA:
            return False
        if record.get("snapshot_sha256") != payload["snapshot_sha256"]:
            return False
        _assert_viewer_safe(record)
        return True
    except (suite.RecorderError, ValueError, TypeError, RecursionError):
        return False


def _safe_local_path(directory: Path | str | None, filename: str) -> Path | None:
    if directory is None:
        return None
    path = Path(directory).absolute() / filename
    for part in (path, *path.parents):
        if (
            part.name.lower() in {".git", "mainnet", "testnet"}
            or part.is_symlink()
            or getattr(part, "is_junction", lambda: False)()
        ):
            raise suite.RecorderSecurityError("LOCAL_PATH_REFUSED", "Unsafe G1/G3 local path")
    return path


@contextmanager
def _publication_lock(path: Path | None, timeout_s: float, dry_run: bool):
    if path is None or dry_run:
        yield
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    _safe_local_path(path.parent, ".tape.lock")
    with writer_lock(path.parent, wait=timeout_s) as locked:
        if not locked:
            raise suite.RecorderDataError("PUBLICATION_LOCK_UNAVAILABLE", "Could not acquire G1/G3 tape lock")
        yield


def _read_existing_tape_keys(tape_path: Path | None) -> tuple[set[str], int | None]:
    """Read and verify existing JSONL tape lines, returning seen snapshot_sha256s and max recorded_at_ms."""
    if tape_path is None or not tape_path.is_file():
        return set(), None
    seen_hashes: set[str] = set()
    max_ts: int | None = None
    with tape_path.open("rb") as handle:
        while line := handle.readline(suite.MAX_RESPONSE_BYTES + 1):
            if len(line) > suite.MAX_RESPONSE_BYTES:
                raise suite.RecorderDataError("TAPE_LINE_TOO_LONG", "JSONL tape line exceeds limit")
            if not line.endswith(b"\n"):
                raise suite.RecorderDataError("TORN_TAPE_LINE", "Torn trailing line in G1/G3 JSONL tape")
            rec = suite.decode_json_strict(line)
            if not verify_g1_g3_jsonl_record(rec):
                raise suite.RecorderDataError("UNVERIFIED_TAPE", "Corrupt or tampered record in G1/G3 JSONL tape")
            snap_sha = rec.get("snapshot_sha256")
            if isinstance(snap_sha, str):
                seen_hashes.add(snap_sha)
            rec_ts = rec.get("recorded_at_ms")
            if type(rec_ts) is int:
                max_ts = rec_ts if max_ts is None else max(max_ts, rec_ts)
    return seen_hashes, max_ts


def _classify_exception_code(exc: Exception) -> str:
    if isinstance(exc, gto.PointInTimeViolationError):
        return "POINT_IN_TIME_VIOLATION"
    if isinstance(exc, gto.GroundTruthValidationError):
        msg = str(exc).lower()
        if "finite" in msg or "nan" in msg or "inf" in msg:
            return "NON_FINITE_NUMBER"
        return "VALIDATION_ERROR"
    if isinstance(exc, suite.RecorderError):
        return exc.code if _SAFE_CODE_RE.fullmatch(exc.code) else "RECORDER_ERROR"
    if isinstance(exc, urllib.error.HTTPError):
        code = f"HTTP_{exc.code}"
        exc.close()
        return code if _SAFE_CODE_RE.fullmatch(code) else "HTTP_ERROR"
    if isinstance(exc, TimeoutError):
        return "TIMEOUT"
    if isinstance(exc, OSError):
        return "NETWORK_ERROR"
    if isinstance(exc, (http.client.HTTPException, ArithmeticError, TypeError, ValueError)):
        return "INVALID_PUBLIC_RESPONSE"
    return "SOURCE_ERROR"


def record_g1_g3_ground_truth(
    *,
    transport: suite.TransportFn = default_g1_g3_transport,
    clock: suite.ClockFn = suite.wall_clock_ms,
    out_dir: Path | str | None = None,
    data_dir: Path | str | None = None,
    timeout_s: float = suite.DEFAULT_TIMEOUT_S,
    dry_run: bool = False,
    offline_only: bool = False,
    sites: Sequence[G1SiteSpec | Mapping[str, Any]] | None = None,
    max_sites: int | None = None,
    g3_feeds: Sequence[Mapping[str, Any]] | None = None,
    max_cloud_cover_pct: Decimal = _DEFAULT_MAX_CLOUD_COVER_PCT,
    lookback_days: int = _DEFAULT_LOOKBACK_DAYS,
    limit_per_site: int = _DEFAULT_LIMIT_PER_SITE,
    include_causality_proof: bool = True,
) -> dict[str, Any]:
    """Record G1 STAC thermal scenes + G3 public grid interconnection queue into a sealed snapshot.

    Returns a sealed ``apex.g1_g3_ground_truth_live.v1`` document passing ``verify_g1_g3_snapshot``
    and ``_assert_viewer_safe``. When ``dry_run=False`` and ``data_dir`` is set, appends a
    deduplicated JSONL record to ``<data_dir>/g1_g3_ground_truth.jsonl`` (and atomic snapshot JSON
    to ``<out_dir>/g1_g3_ground_truth_live.json`` if ``out_dir`` is set), never clobbering a
    prior valid snapshot on ``DEGRADED``.
    """
    if type(dry_run) is not bool:
        raise gto.GroundTruthValidationError("dry_run must be a strict bool")
    if type(offline_only) is not bool:
        raise gto.GroundTruthValidationError("offline_only must be a strict bool")
    if not callable(clock):
        raise gto.GroundTruthValidationError("clock must be callable() -> int")
    timeout = suite._validate_timeout(timeout_s)
    now_ms = suite._validate_clock_ms(clock(), "recorded_at_ms")
    max_cloud = _strict_decimal(
        max_cloud_cover_pct, "max_cloud_cover_pct", allow_negative=False, min_val=_ZERO, max_val=_HUNDRED
    )
    lb_days = _strict_int(lookback_days, "lookback_days", min_val=1, max_val=365)
    lim = _strict_int(limit_per_site, "limit_per_site", min_val=1, max_val=50)

    out_path = _safe_local_path(out_dir, DEFAULT_SNAPSHOT_FILENAME)
    tape_path = _safe_local_path(data_dir, DEFAULT_JSONL_FILENAME)

    target_sites = [_coerce_site_spec(s) for s in (G1_AI_DATACENTER_SITES if sites is None else sites)]
    if not target_sites:
        raise gto.GroundTruthValidationError("sites must be non-empty")
    if max_sites is not None:
        cap = _strict_int(max_sites, "max_sites", min_val=1, max_val=len(target_sites))
        target_sites = target_sites[:cap]

    catalog_summary = validate_catalog(target_sites)
    sources: dict[str, dict[str, Any]] = {}
    errors: list[dict[str, str]] = []

    stac_by_site: dict[str, dict[str, Any]] = {}
    all_thermal_obs: list[gto.SatelliteThermalObservation] = []
    stac_ok_count = 0
    g3_ok_count = 0

    if not offline_only:
        if not callable(transport):
            raise gto.GroundTruthValidationError("transport must be callable(url, params, timeout_s)")

        # 1. G1 STAC thermal scene queries (per-site fail-closed capture)
        for spec in target_sites:
            src_id = f"stac_{spec.site_id}"
            try:
                payload = _build_stac_search_payload(
                    spec,
                    decision_ts_ms=now_ms,
                    max_cloud_cover_pct=max_cloud,
                    lookback_days=lb_days,
                    limit=lim,
                )
                _validate_g1_g3_endpoint(PLANETARY_COMPUTER_STAC_SEARCH_URL, payload)
                raw = transport(PLANETARY_COMPUTER_STAC_SEARCH_URL, payload, timeout)
                receipt_ts = suite._validate_clock_ms(clock(), f"{src_id}.receipt_ts_ms")
                parsed = parse_stac_thermal_feature_collection(
                    raw,
                    site=spec,
                    decision_ts_ms=now_ms,
                    max_cloud_cover_pct=max_cloud,
                    max_age_ms=lb_days * _MS_PER_DAY,
                )
                obs = parsed.pop("thermal_observations")
                all_thermal_obs.extend(obs)
                stac_by_site[spec.site_id] = parsed
                src_clk = parsed["latest_acquisition_ts_ms"]
                sources[src_id] = {
                    "status": "OK",
                    **suite._clock_entry(
                        src_clk,
                        receipt_ts,
                        clock_domain="source_event" if src_clk is not None else "receipt_only_untimestamped",
                    ),
                }
                stac_ok_count += 1
            except Exception as exc:
                code = _classify_exception_code(exc)
                sources[src_id] = {"status": "UNAVAILABLE", "code": code}
                errors.append({"source": src_id, "code": code})

    # 2. G3 Grid Interconnection Queue capture (resilient per-feed, fail-closed on bad/future data)
    feed_specs = list(DEFAULT_G3_QUEUE_FEEDS if g3_feeds is None else g3_feeds)
    if offline_only:
        feed_specs = [f for f in feed_specs if isinstance(f, Mapping) and "payload" in f]

    valid_g3_feeds: list[dict[str, Any]] = []
    for idx, fspec in enumerate(feed_specs):
        if not isinstance(fspec, Mapping):
            src_id = f"g3_feed_{idx}"
            sources[src_id] = {"status": "UNAVAILABLE", "code": "INVALID_FEED_SPEC"}
            errors.append({"source": src_id, "code": "INVALID_FEED_SPEC"})
            continue
        src_id = _clean_short_label(str(fspec.get("source", f"g3_feed_{idx}")), fallback=f"g3_feed_{idx}")
        src_id = re.sub(r"[^A-Za-z0-9_.-]+", "_", src_id)[:64]
        try:
            if "payload" in fspec:
                raw_feed = fspec["payload"]
                receipt_ts = now_ms
            else:
                url = fspec.get("url")
                params = fspec.get("params")
                if not isinstance(url, str):
                    raise gto.GroundTruthValidationError("missing feed url")
                _validate_g1_g3_endpoint(url, params)
                raw_feed = transport(url, params, timeout)
                receipt_ts = suite._validate_clock_ms(clock(), f"{src_id}.receipt_ts_ms")

            # Validate this individual feed strictly before accepting it into combined aggregation
            probe = parse_g3_grid_queue_payload(
                raw_feed,
                default_iso=str(fspec.get("iso", "ERCOT")).strip().upper(),
                decision_ts_ms=now_ms,
                sites=target_sites,
                feed_format=str(fspec.get("format", "auto")).strip().lower(),
            )
            valid_g3_feeds.append({
                "source": src_id,
                "iso": str(fspec.get("iso", "ERCOT")).strip().upper(),
                "format": str(fspec.get("format", "auto")).strip().lower(),
                "payload": raw_feed,
            })
            src_clk = probe["latest_filing_ts_ms"]
            sources[src_id] = {
                "status": "OK",
                **suite._clock_entry(
                    src_clk,
                    receipt_ts,
                    clock_domain="source_event" if src_clk is not None else "receipt_only_untimestamped",
                ),
            }
            g3_ok_count += 1
        except Exception as exc:
            code = _classify_exception_code(exc)
            sources[src_id] = {"status": "UNAVAILABLE", "code": code}
            errors.append({"source": src_id, "code": code})

    if valid_g3_feeds:
        g3_result = record_g3_grid_interconnection_queue(
            decision_ts_ms=now_ms,
            sites=target_sites,
            feeds=valid_g3_feeds,
            timeout_s=timeout,
            offline_only=True,
        )
    else:
        g3_result = _aggregate_g3_records(
            [],
            catalog=target_sites,
            decision_ts_ms=now_ms,
            report_ts_ms=None,
        )
        g3_result["feeds"] = {}

    grid_permit_signals: list[gto.GridPermitSignal] = g3_result.pop("grid_permit_signals")

    # 3. Compose directly with apex.ground_truth.thermal_and_onchain.score_g1_datacenter_thermal
    dc_sites = [s.to_datacenter_site(now_ms) for s in target_sites]
    g1_g3_scoring = gto.score_g1_datacenter_thermal(
        dc_sites,
        all_thermal_obs,
        now_ms,
        grid_signals=grid_permit_signals,
    )

    # 4. Causal prefix_sha256 proof with deliberate leaky negative control
    causality_proof = prove_g1_g3_causality() if include_causality_proof else None

    # 5. Separated clocks & status classification
    clocks = {
        k: {ck: cv for ck, cv in row.items() if ck != "status"}
        for k, row in sources.items()
        if row.get("status") == "OK"
    }
    receipt_ts_ms = max((row["receipt_ts_ms"] for row in clocks.values()), default=now_ms)
    source_clock_ms = max(
        (row["source_clock_ms"] for row in clocks.values() if row.get("source_clock_ms") is not None),
        default=None,
    )
    clock_skew_ms = (receipt_ts_ms - source_clock_ms) if source_clock_ms is not None else None

    if offline_only:
        status = "OK" if g3_ok_count > 0 and not errors else ("PARTIAL" if errors and g3_ok_count > 0 else ("DEGRADED" if errors else "OFFLINE_CATALOG_ONLY"))
        data_origin = "offline_only"
    else:
        total_ok = stac_ok_count + g3_ok_count
        if total_ok == 0 and errors:
            status = "DEGRADED"
        elif errors:
            status = "PARTIAL"
        else:
            status = "OK"
        data_origin = "live_public"

    stac_summary = {
        "collections": list(G1_STAC_COLLECTIONS),
        "max_cloud_cover_pct": max_cloud,
        "lookback_days": lb_days,
        "sites_queried": len(target_sites) if not offline_only else 0,
        "sites_ok": stac_ok_count,
        "sites_with_scenes": sum(1 for r in stac_by_site.values() if r["scene_count"] > 0),
        "sites_with_lwir11": sum(1 for r in stac_by_site.values() if r["lwir11_ready_scene_count"] > 0),
        "total_scenes": sum(r["scene_count"] for r in stac_by_site.values()),
        "lwir11_ready_scenes": sum(r["lwir11_ready_scene_count"] for r in stac_by_site.values()),
        "thermal_observations_scored_count": len(all_thermal_obs),
        "by_site": {k: stac_by_site[k] for k in sorted(stac_by_site)},
    }

    g3_result["grid_permit_signals_count"] = len(grid_permit_signals)

    snapshot = _seal_snapshot({
        "schema": SCHEMA,
        "status": status,
        "data_origin": data_origin,
        "dry_run": dry_run,
        "offline_only": offline_only,
        "recorded_at_ms": now_ms,
        "receipt_ts_ms": receipt_ts_ms,
        "source_clock_ms": source_clock_ms,
        "clock_skew_ms": clock_skew_ms,
        "site_count": len(target_sites),
        "catalog_summary": catalog_summary,
        "sites": [s.to_dict() for s in target_sites],
        "g1_stac_thermal": stac_summary,
        "g3_grid_queue": g3_result,
        "g1_g3_scoring": g1_g3_scoring,
        "causality_proof": causality_proof,
        "sources": sources,
        "errors": errors,
    })

    # 6. Deduplicated append-only JSONL + atomic snapshot write (fail-closed on DEGRADED / corrupt tape)
    if not dry_run and status != "DEGRADED" and (tape_path is not None or out_path is not None):
        manifest = suite.build_record_manifest(
            recorder=RECORDER_NAME,
            status=status,
            data_contract=SCHEMA,
            recorded_at_ms=now_ms,
            receipt_ts_ms=receipt_ts_ms,
            source_clock_ms=source_clock_ms,
            source_clocks_by_feed=clocks,
            snapshot=snapshot,
            errors=errors,
        )
        _assert_viewer_safe(manifest)
        with _publication_lock(tape_path or out_path, timeout, False):
            seen_hashes, max_recorded_ts = _read_existing_tape_keys(tape_path)
            is_duplicate = (
                snapshot["snapshot_sha256"] in seen_hashes
                or (max_recorded_ts is not None and now_ms < max_recorded_ts)
            )
            if tape_path is not None and not is_duplicate:
                suite.append_jsonl_record(tape_path, manifest)
            if out_path is not None:
                suite.write_json_atomic(out_path, snapshot)

    return snapshot


# ---------------------------------------------------------------------------
# CLI entrypoint
# ---------------------------------------------------------------------------


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m apex.ground_truth.g1_g3_public_recorders",
        description="G1 AI Data-Center STAC Thermal & G3 Public Grid Queue Recorder (Lane A, zero-key).",
    )
    parser.add_argument("--dry-run", action="store_true", help="Do not write state JSON or JSONL tape.")
    parser.add_argument("--offline-only", action="store_true", help="Skip all network calls; catalog + causal proof only.")
    parser.add_argument("--max-sites", type=int, default=None, help="Optional cap on number of catalog sites to query.")
    parser.add_argument("--out-dir", type=Path, default=_DEFAULT_OUT_DIR, help="Output directory for sealed snapshot JSON.")
    parser.add_argument("--data-dir", type=Path, default=_DEFAULT_DATA_DIR, help="Directory for append-only JSONL tape.")
    parser.add_argument("--timeout-s", type=float, default=suite.DEFAULT_TIMEOUT_S, help="Network timeout seconds.")
    parser.add_argument("--max-cloud-cover-pct", type=str, default="25", help="Max Landsat STAC cloud cover %% [0..100].")
    parser.add_argument("--lookback-days", type=int, default=_DEFAULT_LOOKBACK_DAYS, help="STAC lookback window in days.")
    parser.add_argument("--json", action="store_true", dest="full_json", help="Print full sealed JSON snapshot.")
    args = parser.parse_args(argv)

    doc = record_g1_g3_ground_truth(
        out_dir=None if args.dry_run else args.out_dir,
        data_dir=None if args.dry_run else args.data_dir,
        timeout_s=args.timeout_s,
        dry_run=args.dry_run,
        offline_only=args.offline_only,
        max_sites=args.max_sites,
        max_cloud_cover_pct=_D(args.max_cloud_cover_pct),
        lookback_days=args.lookback_days,
    )
    verified = verify_g1_g3_snapshot(doc)
    if args.full_json:
        print(json.dumps(doc, sort_keys=True, indent=2))
    else:
        summary = {
            "schema": doc["schema"],
            "status": doc["status"],
            "verified": verified,
            "paper_shadow_only": doc["paper_shadow_only"],
            "live_order_capable": doc["live_order_capable"],
            "viewer_safe": doc["viewer_safe"],
            "site_count": doc["site_count"],
            "scoring_site_count": doc["g1_g3_scoring"]["site_count"],
            "stac_sites_ok": doc["g1_stac_thermal"]["sites_ok"],
            "stac_total_scenes": doc["g1_stac_thermal"]["total_scenes"],
            "stac_lwir11_ready_scenes": doc["g1_stac_thermal"]["lwir11_ready_scenes"],
            "g3_total_projects": doc["g3_grid_queue"]["total_projects"],
            "g3_isos": sorted(doc["g3_grid_queue"]["by_iso"]),
            "g3_matched_sites": doc["g3_grid_queue"]["matched_site_count"],
            "causality_proof_passed": bool(doc["causality_proof"] and doc["causality_proof"]["passed"]),
            "leaky_negative_control_detected": bool(
                doc["causality_proof"] and doc["causality_proof"]["leaky_negative_control"]["detected"]
            ),
            "error_count": len(doc["errors"]),
            "errors": doc["errors"],
            "snapshot_sha256": doc["snapshot_sha256"],
        }
        print(json.dumps(summary, sort_keys=True, indent=2))
    return 0 if (verified and doc["status"] != "DEGRADED") else 1


if __name__ == "__main__":
    raise SystemExit(main())
