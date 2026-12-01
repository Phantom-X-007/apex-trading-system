"""Ground-Truth Desk: AI Data-Center Thermal & Grid Tracker (G1/G3) + On-Chain Thermal Camera (G2).

Pure offline / paper-shadow research engine (Lane A):
``PAPER_SHADOW_ONLY = True``, ``LIVE_ORDER_CAPABLE = False``.
Zero ``apex.live`` imports, zero network I/O, zero key/signing imports, zero
wall-clock reads, exact ``decimal.Decimal`` arithmetic, fail-closed validation.

Core Invariants
---------------
1. **G1/G3 Strict Point-in-Time Causality:** Every satellite thermal/visual
   observation MUST satisfy
   ``observation_ts_ms <= publication_ts_ms <= decision_ts_ms < earnings_ts_ms``,
   and every G3 grid/permit filing MUST satisfy
   ``filing_ts_ms <= decision_ts_ms < earnings_ts_ms``. Post-earnings or
   future imagery fails closed immediately with ``PointInTimeViolationError``.
2. **G2 Real-Time On-Chain Thermal Camera (5 Streams):**
   (a) Team/VC unlock wallet inflows to CEXs (feeds M10),
   (b) Miner exchange outflows + hashrate stress,
   (c) Tether/Circle treasury mints with exact ``Decimal.exp()`` decay window,
   (d) DeFi protocol real fee/revenue collapse vs pumping price ("cold roof of DeFi", feeds M5),
   (e) Large CEX reserve withdrawals (supply drain vs bank-run counterparty risk).
   Every stream enforces ``event_ts_ms <= decision_ts_ms`` and bounded freshness.
3. **Couplings:**
   - Coupling #12 (``G2 x M5``): simultaneous team/VC unlock CEX inflows + DeFi
     cold-roof fee collapse flags high-conviction short confluence.
   - Coupling #15 (``G1 x S1``): pre-earnings thermal signals recommend overnight
     session entry on HL ``xyz:`` stock perps or MT5 demo CFDs.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import random
from collections.abc import Callable, Mapping, Sequence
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
from typing import Any

# ---------------------------------------------------------------------------
# Module-level lane & safety boundaries
# ---------------------------------------------------------------------------

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
EXECUTION_MODE = "PAPER_SHADOW_ONLY"
SCHEMA = "apex.ground_truth.thermal_and_onchain.v1"
WAVE33_DESK_FUSED = True  # Wave 33-G opt-in cross-fusion (apply_wave33_desk_fusion); legacy paths unchanged

_D = Decimal
_ZERO = _D("0")
_ONE = _D("1")
_TWO = _D("2")
_MS_PER_HOUR = _D("3600000")
_MS_PER_DAY = 86_400_000
_MAX_EPOCH_MS = 253_402_300_799_999

_CTX = Context(
    prec=50,
    rounding=ROUND_HALF_EVEN,
    Emax=999_999,
    Emin=-999_999,
    traps=[InvalidOperation, DivisionByZero, Overflow],
)

_EXPECTED_UTILIZATION_BY_STATUS: Mapping[str, Decimal] = {
    "LIVE": _D("1.00"),
    "RAMPING": _D("0.60"),
    "UNDER_CONSTRUCTION": _D("0.25"),
    "ANNOUNCED": _D("0.05"),
}

_GRID_SCORE_BY_STATUS: Mapping[str, Decimal] = {
    "ENERGIZED": _D("1.00"),
    "IA_EXECUTED": _D("0.65"),
    "FACILITIES_STUDY": _D("0.35"),
    "QUEUED": _D("0.15"),
    "DELAYED": _D("0.10"),
    "WITHDRAWN": _D("0.00"),
}

_VALID_SENSORS = frozenset({"LANDSAT_8_TIRS", "LANDSAT_9_TIRS", "ECOSTRESS", "SENTINEL_2", "VIIRS"})
_VALID_ISOS = frozenset({"PJM", "ERCOT", "MISO", "CAISO", "NYISO", "SPP", "ISONE", "OTHER"})
_VALID_VENUES = frozenset({"hl_xyz", "mt5_demo"})
_VALID_WALLET_ROLES = frozenset({"TEAM", "VC", "FOUNDATION", "TREASURY"})
_VALID_STABLE_ISSUERS = frozenset({"TETHER", "CIRCLE"})

SAMPLE_DECISION_TS_MS = 1_795_910_400_000  # 2026-11-29T00:00:00Z


class GroundTruthValidationError(ValueError):
    """Fail-closed validation error for Ground-Truth Desk inputs and numerics."""


class PointInTimeViolationError(GroundTruthValidationError):
    """Raised whenever post-earnings or future-timestamped data attempts to enter a decision."""


# ---------------------------------------------------------------------------
# Strict Decimal & clock validation helpers (fail-closed)
# ---------------------------------------------------------------------------


def _strict_decimal(value: Any, field: str) -> Decimal:
    if isinstance(value, bool) or isinstance(value, float) or not isinstance(value, (Decimal, int, str)):
        raise GroundTruthValidationError(
            f"{field} must be a finite Decimal/int/str (floats and bools are forbidden)"
        )
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            raise GroundTruthValidationError(f"{field} cannot be an empty string")
        raw = stripped
    else:
        raw = value
    try:
        num = Decimal(raw)
    except (InvalidOperation, ValueError) as exc:
        raise GroundTruthValidationError(f"{field} is not a valid Decimal: {value!r}") from exc
    if not num.is_finite() or (num != _ZERO and abs(num.adjusted()) > 999):
        raise GroundTruthValidationError(f"{field} must be a finite Decimal within safe range")
    return _ZERO if num == _ZERO else num


def _strict_positive(value: Any, field: str) -> Decimal:
    num = _strict_decimal(value, field)
    if num <= _ZERO:
        raise GroundTruthValidationError(f"{field} must be strictly positive")
    return num


def _strict_nonneg(value: Any, field: str) -> Decimal:
    num = _strict_decimal(value, field)
    if num < _ZERO:
        raise GroundTruthValidationError(f"{field} must be non-negative")
    return num


def _strict_unit(value: Any, field: str) -> Decimal:
    num = _strict_decimal(value, field)
    if num < _ZERO or num > _ONE:
        raise GroundTruthValidationError(f"{field} must lie in [0, 1]")
    return num


def _strict_int(
    value: Any,
    field: str,
    min_val: int = 0,
    max_val: int = _MAX_EPOCH_MS,
) -> int:
    if type(value) is not int:
        raise GroundTruthValidationError(f"{field} must be an exact int (got {type(value).__name__})")
    if value < min_val or value > max_val:
        raise GroundTruthValidationError(f"{field} out of bounds [{min_val}, {max_val}]: {value}")
    return value


def _strict_str(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise GroundTruthValidationError(f"{field} must be a non-empty string")
    return value.strip()


def _strict_bool(value: Any, field: str) -> bool:
    if type(value) is not bool:
        raise GroundTruthValidationError(f"{field} must be a bool")
    return value


def _clamp_unit(value: Decimal) -> Decimal:
    if value < _ZERO:
        return _ZERO
    if value > _ONE:
        return _ONE
    return value


def _validate_causal_fresh_ts(
    event_ts_ms: Any,
    decision_ts_ms: int,
    max_age_ms: int,
    field: str,
) -> int:
    ts = _strict_int(event_ts_ms, field)
    if ts > decision_ts_ms:
        raise PointInTimeViolationError(
            f"future timestamp rejected for {field}: {ts} > decision_ts_ms {decision_ts_ms}"
        )
    if decision_ts_ms - ts > max_age_ms:
        raise GroundTruthValidationError(
            f"stale timestamp rejected for {field}: age {decision_ts_ms - ts}ms > max {max_age_ms}ms"
        )
    return ts


# ---------------------------------------------------------------------------
# Deterministic canonical JSON & SHA-256 hashing
# ---------------------------------------------------------------------------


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
        return _dec_str(obj)
    if isinstance(obj, bool) or obj is None or isinstance(obj, (int, str)):
        return obj
    if isinstance(obj, float):
        raise GroundTruthValidationError("float encountered during canonicalization")
    if isinstance(obj, Mapping):
        return {str(k): _canonicalize(obj[k]) for k in sorted(obj.keys(), key=str)}
    if isinstance(obj, (list, tuple)):
        return [_canonicalize(item) for item in obj]
    raise GroundTruthValidationError(f"unsupported type in canonical payload: {type(obj).__name__}")


def _sha256_canonical(payload: Mapping[str, Any]) -> str:
    body = {k: v for k, v in payload.items() if k not in {"snapshot_sha256", "content_sha256"}}
    encoded = json.dumps(
        _canonicalize(body),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


# ---------------------------------------------------------------------------
# Data models — G1/G3 & G2
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DataCenterSite:
    site_id: str
    issuer: str
    trade_symbol: str
    venue: str
    claimed_mw: Decimal
    claimed_status: str
    lat: Decimal
    lon: Decimal
    earnings_ts_ms: int
    registry_ts_ms: int


@dataclass(frozen=True)
class SatelliteThermalObservation:
    site_id: str
    sensor: str
    observation_ts_ms: int
    publication_ts_ms: int
    roof_delta_t_c: Decimal
    heat_footprint_pct: Decimal
    sentinel2_construction_score: Decimal
    cloud_cover_pct: Decimal
    baseline_delta_t_c: Decimal = _ZERO


@dataclass(frozen=True)
class GridPermitSignal:
    site_id: str
    iso_region: str
    queue_status: str
    interconnection_mw: Decimal
    permit_verified: bool
    filing_ts_ms: int


@dataclass(frozen=True)
class G1ThermalConfig:
    full_load_delta_t_c: Decimal = _D("8.0")
    cold_roof_gap_threshold: Decimal = _D("0.35")
    ahead_gap_threshold: Decimal = _D("0.25")
    max_cloud_cover_pct: Decimal = _D("0.25")
    max_imagery_age_ms: int = 45 * _MS_PER_DAY
    max_grid_filing_age_ms: int = 365 * _MS_PER_DAY


@dataclass(frozen=True)
class UnlockCexInflowEvent:
    event_id: str
    token: str
    wallet_label: str
    wallet_role: str
    cex_destination: str
    inflow_usd: Decimal
    circulating_mcap_usd: Decimal
    daily_volume_usd: Decimal
    upcoming_unlock_pct_supply: Decimal
    hours_to_unlock: Decimal
    event_ts_ms: int


@dataclass(frozen=True)
class MinerStressSnapshot:
    asset: str
    miner_outflow_to_cex_usd: Decimal
    baseline_daily_outflow_usd: Decimal
    hashrate_7d_ehs: Decimal
    hashrate_30d_ehs: Decimal
    hashprice_usd_per_phs_day: Decimal
    breakeven_hashprice_usd: Decimal
    event_ts_ms: int


@dataclass(frozen=True)
class StablecoinMintEvent:
    event_id: str
    issuer: str
    stablecoin: str
    mint_usd: Decimal
    cex_inflow_share: Decimal
    event_ts_ms: int


@dataclass(frozen=True)
class ProtocolRevenueSnapshot:
    protocol: str
    token: str
    fees_7d_usd: Decimal
    fees_30d_weekly_avg_usd: Decimal
    revenue_7d_usd: Decimal
    revenue_30d_weekly_avg_usd: Decimal
    price_7d_return_pct: Decimal
    fdv_usd: Decimal
    tvl_usd: Decimal
    event_ts_ms: int


@dataclass(frozen=True)
class CexReserveWithdrawalEvent:
    event_id: str
    exchange: str
    asset: str
    withdrawal_usd: Decimal
    exchange_reserve_before_usd: Decimal
    withdrawal_window_hours: Decimal
    event_ts_ms: int


@dataclass(frozen=True)
class G2OnChainConfig:
    unlock_min_inflow_usd: Decimal = _D("500000")
    unlock_min_vol_ratio: Decimal = _D("0.05")
    unlock_near_hours: Decimal = _D("168")
    unlock_min_supply_pct: Decimal = _D("0.02")
    unlock_max_age_ms: int = 24 * 3_600_000
    miner_outflow_ratio_alert: Decimal = _D("1.75")
    miner_hashrate_drop_alert: Decimal = _D("0.05")
    miner_max_age_ms: int = 24 * 3_600_000
    mint_half_life_hours: Decimal = _D("24")
    mint_decay_cutoff_hours: Decimal = _D("120")
    mint_trigger_effective_usd: Decimal = _D("250000000")
    mint_max_age_ms: int = 14 * _MS_PER_DAY
    defi_pump_min_pct: Decimal = _D("0.15")
    defi_revenue_drop_max_pct: Decimal = _D("-0.25")
    defi_max_age_ms: int = 48 * 3_600_000
    cex_min_withdrawal_usd: Decimal = _D("50000000")
    cex_supply_drain_pct: Decimal = _D("0.02")
    cex_bank_run_drain_pct: Decimal = _D("0.10")
    cex_max_age_ms: int = 24 * 3_600_000


# ---------------------------------------------------------------------------
# Config validation
# ---------------------------------------------------------------------------


def _validate_g1_cfg(cfg: G1ThermalConfig | None) -> G1ThermalConfig:
    c = cfg or G1ThermalConfig()
    if not isinstance(c, G1ThermalConfig):
        raise GroundTruthValidationError("cfg must be a G1ThermalConfig")
    return G1ThermalConfig(
        full_load_delta_t_c=_strict_positive(c.full_load_delta_t_c, "full_load_delta_t_c"),
        cold_roof_gap_threshold=_strict_unit(c.cold_roof_gap_threshold, "cold_roof_gap_threshold"),
        ahead_gap_threshold=_strict_unit(c.ahead_gap_threshold, "ahead_gap_threshold"),
        max_cloud_cover_pct=_strict_unit(c.max_cloud_cover_pct, "max_cloud_cover_pct"),
        max_imagery_age_ms=_strict_int(c.max_imagery_age_ms, "max_imagery_age_ms", 1),
        max_grid_filing_age_ms=_strict_int(c.max_grid_filing_age_ms, "max_grid_filing_age_ms", 1),
    )


def _validate_g2_cfg(cfg: G2OnChainConfig | None) -> G2OnChainConfig:
    c = cfg or G2OnChainConfig()
    if not isinstance(c, G2OnChainConfig):
        raise GroundTruthValidationError("cfg must be a G2OnChainConfig")
    drain_pct = _strict_unit(c.cex_supply_drain_pct, "cex_supply_drain_pct")
    bank_run_pct = _strict_unit(c.cex_bank_run_drain_pct, "cex_bank_run_drain_pct")
    if drain_pct >= bank_run_pct:
        raise GroundTruthValidationError("cex_supply_drain_pct must be < cex_bank_run_drain_pct")
    return G2OnChainConfig(
        unlock_min_inflow_usd=_strict_positive(c.unlock_min_inflow_usd, "unlock_min_inflow_usd"),
        unlock_min_vol_ratio=_strict_positive(c.unlock_min_vol_ratio, "unlock_min_vol_ratio"),
        unlock_near_hours=_strict_positive(c.unlock_near_hours, "unlock_near_hours"),
        unlock_min_supply_pct=_strict_unit(c.unlock_min_supply_pct, "unlock_min_supply_pct"),
        unlock_max_age_ms=_strict_int(c.unlock_max_age_ms, "unlock_max_age_ms", 1),
        miner_outflow_ratio_alert=_strict_positive(c.miner_outflow_ratio_alert, "miner_outflow_ratio_alert"),
        miner_hashrate_drop_alert=_strict_unit(c.miner_hashrate_drop_alert, "miner_hashrate_drop_alert"),
        miner_max_age_ms=_strict_int(c.miner_max_age_ms, "miner_max_age_ms", 1),
        mint_half_life_hours=_strict_positive(c.mint_half_life_hours, "mint_half_life_hours"),
        mint_decay_cutoff_hours=_strict_positive(c.mint_decay_cutoff_hours, "mint_decay_cutoff_hours"),
        mint_trigger_effective_usd=_strict_positive(
            c.mint_trigger_effective_usd, "mint_trigger_effective_usd"
        ),
        mint_max_age_ms=_strict_int(c.mint_max_age_ms, "mint_max_age_ms", 1),
        defi_pump_min_pct=_strict_positive(c.defi_pump_min_pct, "defi_pump_min_pct"),
        defi_revenue_drop_max_pct=_strict_decimal(c.defi_revenue_drop_max_pct, "defi_revenue_drop_max_pct"),
        defi_max_age_ms=_strict_int(c.defi_max_age_ms, "defi_max_age_ms", 1),
        cex_min_withdrawal_usd=_strict_positive(c.cex_min_withdrawal_usd, "cex_min_withdrawal_usd"),
        cex_supply_drain_pct=drain_pct,
        cex_bank_run_drain_pct=bank_run_pct,
        cex_max_age_ms=_strict_int(c.cex_max_age_ms, "cex_max_age_ms", 1),
    )


# ---------------------------------------------------------------------------
# G1 / G3: AI Data-Center Thermal & Grid Tracker
# ---------------------------------------------------------------------------


def _coerce_site(raw: DataCenterSite | Mapping[str, Any], decision_ts_ms: int) -> DataCenterSite:
    if isinstance(raw, Mapping):
        try:
            site = DataCenterSite(**raw)
        except TypeError as exc:
            raise GroundTruthValidationError(f"invalid DataCenterSite fields: {exc}") from exc
    elif isinstance(raw, DataCenterSite):
        site = raw
    else:
        raise GroundTruthValidationError("site must be DataCenterSite or mapping")

    status = _strict_str(site.claimed_status, "site.claimed_status").upper()
    if status not in _EXPECTED_UTILIZATION_BY_STATUS:
        raise GroundTruthValidationError(f"unsupported claimed_status: {status!r}")
    venue = _strict_str(site.venue, "site.venue").lower()
    if venue not in _VALID_VENUES:
        raise GroundTruthValidationError(f"venue must be in {sorted(_VALID_VENUES)} (got {venue!r})")
    lat = _strict_decimal(site.lat, "site.lat")
    lon = _strict_decimal(site.lon, "site.lon")
    if lat < _D("-90") or lat > _D("90") or lon < _D("-180") or lon > _D("180"):
        raise GroundTruthValidationError(f"invalid coordinates lat={lat}, lon={lon}")
    earnings_ts = _strict_int(site.earnings_ts_ms, "site.earnings_ts_ms", 1)
    registry_ts = _strict_int(site.registry_ts_ms, "site.registry_ts_ms")
    if registry_ts > decision_ts_ms:
        raise PointInTimeViolationError(
            f"site[{site.site_id}] registry_ts_ms {registry_ts} > decision_ts_ms {decision_ts_ms}"
        )
    if decision_ts_ms >= earnings_ts:
        raise PointInTimeViolationError(
            f"site[{site.site_id}] decision_ts_ms {decision_ts_ms} must be strictly < earnings_ts_ms {earnings_ts}"
        )
    if registry_ts >= earnings_ts:
        raise PointInTimeViolationError(
            f"site[{site.site_id}] registry_ts_ms {registry_ts} must be strictly < earnings_ts_ms {earnings_ts}"
        )
    return DataCenterSite(
        site_id=_strict_str(site.site_id, "site.site_id"),
        issuer=_strict_str(site.issuer, "site.issuer").upper(),
        trade_symbol=_strict_str(site.trade_symbol, "site.trade_symbol"),
        venue=venue,
        claimed_mw=_strict_positive(site.claimed_mw, "site.claimed_mw"),
        claimed_status=status,
        lat=lat,
        lon=lon,
        earnings_ts_ms=earnings_ts,
        registry_ts_ms=registry_ts,
    )


def _coerce_observation(
    raw: SatelliteThermalObservation | Mapping[str, Any],
    site: DataCenterSite,
    decision_ts_ms: int,
    cfg: G1ThermalConfig,
) -> SatelliteThermalObservation:
    if isinstance(raw, Mapping):
        try:
            obs = SatelliteThermalObservation(**raw)
        except TypeError as exc:
            raise GroundTruthValidationError(f"invalid SatelliteThermalObservation fields: {exc}") from exc
    elif isinstance(raw, SatelliteThermalObservation):
        obs = raw
    else:
        raise GroundTruthValidationError("observation must be SatelliteThermalObservation or mapping")

    sensor = _strict_str(obs.sensor, "obs.sensor").upper()
    if sensor not in _VALID_SENSORS:
        raise GroundTruthValidationError(f"unsupported sensor: {sensor!r}")
    obs_ts = _strict_int(obs.observation_ts_ms, "obs.observation_ts_ms")
    pub_ts = _strict_int(obs.publication_ts_ms, "obs.publication_ts_ms")
    if pub_ts < obs_ts:
        raise PointInTimeViolationError(
            f"publication_ts_ms {pub_ts} cannot precede observation_ts_ms {obs_ts}"
        )
    # STRICT point-in-time causality: observation and publication MUST strictly precede earnings_ts_ms
    if obs_ts >= site.earnings_ts_ms:
        raise PointInTimeViolationError(
            f"post-earnings imagery rejected for site[{site.site_id}]: "
            f"observation_ts_ms {obs_ts} >= earnings_ts_ms {site.earnings_ts_ms}"
        )
    if pub_ts >= site.earnings_ts_ms:
        raise PointInTimeViolationError(
            f"post-earnings published imagery rejected for site[{site.site_id}]: "
            f"publication_ts_ms {pub_ts} >= earnings_ts_ms {site.earnings_ts_ms}"
        )
    if pub_ts > decision_ts_ms or obs_ts > decision_ts_ms:
        raise PointInTimeViolationError(
            f"future imagery rejected for site[{site.site_id}]: "
            f"obs={obs_ts}, pub={pub_ts}, decision={decision_ts_ms}"
        )
    if decision_ts_ms - obs_ts > cfg.max_imagery_age_ms:
        raise GroundTruthValidationError(
            f"stale imagery rejected for site[{site.site_id}]: "
            f"age {decision_ts_ms - obs_ts}ms > max {cfg.max_imagery_age_ms}ms"
        )
    return SatelliteThermalObservation(
        site_id=_strict_str(obs.site_id, "obs.site_id"),
        sensor=sensor,
        observation_ts_ms=obs_ts,
        publication_ts_ms=pub_ts,
        roof_delta_t_c=_strict_decimal(obs.roof_delta_t_c, "obs.roof_delta_t_c"),
        heat_footprint_pct=_strict_unit(obs.heat_footprint_pct, "obs.heat_footprint_pct"),
        sentinel2_construction_score=_strict_unit(
            obs.sentinel2_construction_score, "obs.sentinel2_construction_score"
        ),
        cloud_cover_pct=_strict_unit(obs.cloud_cover_pct, "obs.cloud_cover_pct"),
        baseline_delta_t_c=_strict_decimal(obs.baseline_delta_t_c, "obs.baseline_delta_t_c"),
    )


def _coerce_grid_signal(
    raw: GridPermitSignal | Mapping[str, Any],
    site: DataCenterSite,
    decision_ts_ms: int,
    cfg: G1ThermalConfig,
) -> GridPermitSignal:
    if isinstance(raw, Mapping):
        try:
            sig = GridPermitSignal(**raw)
        except TypeError as exc:
            raise GroundTruthValidationError(f"invalid GridPermitSignal fields: {exc}") from exc
    elif isinstance(raw, GridPermitSignal):
        sig = raw
    else:
        raise GroundTruthValidationError("grid signal must be GridPermitSignal or mapping")

    iso = _strict_str(sig.iso_region, "grid.iso_region").upper()
    if iso not in _VALID_ISOS:
        raise GroundTruthValidationError(f"unsupported iso_region: {iso!r}")
    q_status = _strict_str(sig.queue_status, "grid.queue_status").upper()
    if q_status not in _GRID_SCORE_BY_STATUS:
        raise GroundTruthValidationError(f"unsupported queue_status: {q_status!r}")
    filing_ts = _strict_int(sig.filing_ts_ms, "grid.filing_ts_ms")
    if filing_ts >= site.earnings_ts_ms:
        raise PointInTimeViolationError(
            f"post-earnings grid filing rejected for site[{site.site_id}]: "
            f"filing_ts_ms {filing_ts} >= earnings_ts_ms {site.earnings_ts_ms}"
        )
    if filing_ts > decision_ts_ms:
        raise PointInTimeViolationError(
            f"future grid filing rejected for site[{site.site_id}]: "
            f"filing_ts_ms {filing_ts} > decision_ts_ms {decision_ts_ms}"
        )
    if decision_ts_ms - filing_ts > cfg.max_grid_filing_age_ms:
        raise GroundTruthValidationError(
            f"stale grid filing rejected for site[{site.site_id}]"
        )
    return GridPermitSignal(
        site_id=_strict_str(sig.site_id, "grid.site_id"),
        iso_region=iso,
        queue_status=q_status,
        interconnection_mw=_strict_nonneg(sig.interconnection_mw, "grid.interconnection_mw"),
        permit_verified=_strict_bool(sig.permit_verified, "grid.permit_verified"),
        filing_ts_ms=filing_ts,
    )


def score_g1_datacenter_thermal(
    sites: Sequence[DataCenterSite | Mapping[str, Any]],
    observations: Sequence[SatelliteThermalObservation | Mapping[str, Any]],
    decision_ts_ms: int,
    *,
    grid_signals: Sequence[GridPermitSignal | Mapping[str, Any]] = (),
    cfg: G1ThermalConfig | None = None,
) -> dict[str, Any]:
    """Compute point-in-time claimed-vs-observed AI data-center thermal gaps per issuer."""
    decision_ts = _strict_int(decision_ts_ms, "decision_ts_ms")
    c = _validate_g1_cfg(cfg)

    site_map: dict[str, DataCenterSite] = {}
    for raw_site in sites:
        s = _coerce_site(raw_site, decision_ts)
        if s.site_id in site_map:
            raise GroundTruthValidationError(f"duplicate site_id: {s.site_id}")
        site_map[s.site_id] = s

    obs_by_site: dict[str, list[SatelliteThermalObservation]] = {sid: [] for sid in site_map}
    for raw_obs in observations:
        sid_raw = raw_obs["site_id"] if isinstance(raw_obs, Mapping) else getattr(raw_obs, "site_id", None)
        sid = _strict_str(sid_raw, "obs.site_id")
        if sid not in site_map:
            raise GroundTruthValidationError(f"observation references unknown site_id: {sid}")
        obs_by_site[sid].append(_coerce_observation(raw_obs, site_map[sid], decision_ts, c))

    grid_by_site: dict[str, list[GridPermitSignal]] = {sid: [] for sid in site_map}
    for raw_grid in grid_signals:
        sid_raw = raw_grid["site_id"] if isinstance(raw_grid, Mapping) else getattr(raw_grid, "site_id", None)
        sid = _strict_str(sid_raw, "grid.site_id")
        if sid not in site_map:
            raise GroundTruthValidationError(f"grid signal references unknown site_id: {sid}")
        grid_by_site[sid].append(_coerce_grid_signal(raw_grid, site_map[sid], decision_ts, c))

    with localcontext(_CTX):
        site_reports: list[dict[str, Any]] = []
        by_issuer: dict[str, list[dict[str, Any]]] = {}

        for sid in sorted(site_map):
            site = site_map[sid]
            expected_util = _EXPECTED_UTILIZATION_BY_STATUS[site.claimed_status]
            all_obs = obs_by_site[sid]
            clear_obs = [o for o in all_obs if o.cloud_cover_pct <= c.max_cloud_cover_pct]
            grids = sorted(grid_by_site[sid], key=lambda g: g.filing_ts_ms)
            latest_grid = grids[-1] if grids else None
            grid_score = _GRID_SCORE_BY_STATUS[latest_grid.queue_status] if latest_grid is not None else None

            if not clear_obs:
                entry = {
                    "site_id": site.site_id,
                    "issuer": site.issuer,
                    "trade_symbol": site.trade_symbol,
                    "venue": site.venue,
                    "claimed_mw": site.claimed_mw,
                    "claimed_status": site.claimed_status,
                    "expected_utilization": expected_util,
                    "observed_utilization": None,
                    "claimed_vs_observed_gap": None,
                    "gap_mw": None,
                    "latest_roof_delta_t_c": None,
                    "cold_live_roof": False,
                    "grid_queue_status": latest_grid.queue_status if latest_grid else None,
                    "clear_observation_count": 0,
                    "total_observation_count": len(all_obs),
                    "status": "CLOUD_OBSCURED_NO_SIGNAL" if all_obs else "NO_OBSERVATIONS",
                }
                site_reports.append(entry)
                by_issuer.setdefault(site.issuer, []).append(entry)
                continue

            clear_obs.sort(key=lambda o: (o.observation_ts_ms, o.publication_ts_ms))
            latest = clear_obs[-1]
            thermal_util = _clamp_unit(max(_ZERO, latest.roof_delta_t_c) / c.full_load_delta_t_c)
            thermal_score = _D("0.65") * thermal_util + _D("0.35") * latest.heat_footprint_pct
            cold_live_roof = bool(site.claimed_status == "LIVE" and latest.roof_delta_t_c <= _ZERO)

            if cold_live_roof:
                observed_util = _ZERO
            elif grid_score is not None:
                observed_util = (
                    _D("0.60") * thermal_score
                    + _D("0.20") * latest.sentinel2_construction_score
                    + _D("0.20") * grid_score
                )
            else:
                observed_util = (
                    _D("0.75") * thermal_score + _D("0.25") * latest.sentinel2_construction_score
                )

            gap = observed_util - expected_util
            gap_mw = site.claimed_mw * gap
            entry = {
                "site_id": site.site_id,
                "issuer": site.issuer,
                "trade_symbol": site.trade_symbol,
                "venue": site.venue,
                "claimed_mw": site.claimed_mw,
                "claimed_status": site.claimed_status,
                "expected_utilization": expected_util,
                "observed_utilization": observed_util,
                "claimed_vs_observed_gap": gap,
                "gap_mw": gap_mw,
                "latest_roof_delta_t_c": latest.roof_delta_t_c,
                "latest_heat_footprint_pct": latest.heat_footprint_pct,
                "latest_sentinel2_score": latest.sentinel2_construction_score,
                "latest_observation_ts_ms": latest.observation_ts_ms,
                "earnings_ts_ms": site.earnings_ts_ms,
                "lead_time_before_earnings_hours": _D(site.earnings_ts_ms - latest.observation_ts_ms) / _MS_PER_HOUR,
                "cold_live_roof": cold_live_roof,
                "grid_queue_status": latest_grid.queue_status if latest_grid else None,
                "grid_score": grid_score,
                "clear_observation_count": len(clear_obs),
                "total_observation_count": len(all_obs),
                "status": "SCORED",
            }
            site_reports.append(entry)
            by_issuer.setdefault(site.issuer, []).append(entry)

        issuer_signals: dict[str, dict[str, Any]] = {}
        for issuer in sorted(by_issuer):
            entries = by_issuer[issuer]
            scored = [e for e in entries if e["status"] == "SCORED"]
            trade_symbol = entries[0]["trade_symbol"]
            venue = entries[0]["venue"]
            if not scored:
                issuer_signals[issuer] = {
                    "issuer": issuer,
                    "trade_symbol": trade_symbol,
                    "venue": venue,
                    "signal": "CLOUD_OBSCURED_NO_SIGNAL",
                    "direction": "FLAT",
                    "claimed_vs_observed_gap": None,
                    "scored_mw": _ZERO,
                    "gap_mw": _ZERO,
                    "cold_live_site_ids": [],
                    "overnight_entry_recommended": False,
                    "coupling_15_g1_x_s1": False,
                }
                continue

            total_mw = sum((e["claimed_mw"] for e in scored), _ZERO)
            total_gap_mw = sum((e["gap_mw"] for e in scored), _ZERO)
            issuer_gap = total_gap_mw / total_mw
            cold_live_ids = [e["site_id"] for e in scored if e["cold_live_roof"]]
            grid_blocked = any(
                e["grid_queue_status"] in ("WITHDRAWN", "DELAYED") for e in scored
            )

            if cold_live_ids or issuer_gap <= -c.cold_roof_gap_threshold:
                sig_name = "COLD_ROOF_SHORT"
                direction = "SHORT"
                overnight = True
            elif issuer_gap >= c.ahead_gap_threshold and not cold_live_ids and not grid_blocked:
                sig_name = "AHEAD_OF_GUIDANCE_LONG"
                direction = "LONG"
                overnight = True
            else:
                sig_name = "NEUTRAL"
                direction = "FLAT"
                overnight = False

            issuer_signals[issuer] = {
                "issuer": issuer,
                "trade_symbol": trade_symbol,
                "venue": venue,
                "signal": sig_name,
                "direction": direction,
                "claimed_vs_observed_gap": issuer_gap,
                "scored_mw": total_mw,
                "gap_mw": total_gap_mw,
                "cold_live_site_ids": cold_live_ids,
                "grid_blocked_ahead_long": grid_blocked,
                "overnight_entry_recommended": overnight,
                "coupling_15_g1_x_s1": overnight,
            }

        return {
            "module": "G1_G3_AI_DATACENTER_THERMAL_AND_GRID",
            "decision_ts_ms": decision_ts,
            "strict_pit_enforced": True,
            "site_count": len(site_reports),
            "sites": site_reports,
            "issuer_signals": issuer_signals,
        }


# ---------------------------------------------------------------------------
# G2: On-Chain Thermal Camera — All 5 Real-Time Ground-Truth Streams
# ---------------------------------------------------------------------------


def score_g2_unlock_inflows(
    events: Sequence[UnlockCexInflowEvent | Mapping[str, Any]],
    decision_ts_ms: int,
    cfg: G2OnChainConfig | None = None,
) -> dict[str, Any]:
    """Stream (a): Team/VC unlock wallet inflows to CEXs -> feeds M10 unlock shorts."""
    decision_ts = _strict_int(decision_ts_ms, "decision_ts_ms")
    c = _validate_g2_cfg(cfg)

    with localcontext(_CTX):
        grouped: dict[str, list[UnlockCexInflowEvent]] = {}
        seen_ids: set[str] = set()
        for raw in events:
            if isinstance(raw, Mapping):
                try:
                    ev = UnlockCexInflowEvent(**raw)
                except TypeError as exc:
                    raise GroundTruthValidationError(f"invalid UnlockCexInflowEvent: {exc}") from exc
            elif isinstance(raw, UnlockCexInflowEvent):
                ev = raw
            else:
                raise GroundTruthValidationError("event must be UnlockCexInflowEvent or mapping")

            role = _strict_str(ev.wallet_role, "wallet_role").upper()
            if role not in _VALID_WALLET_ROLES:
                raise GroundTruthValidationError(f"invalid wallet_role: {role!r}")
            ev_id = _strict_str(ev.event_id, "event_id")
            if ev_id in seen_ids:
                raise GroundTruthValidationError(f"duplicate unlock event_id: {ev_id}")
            seen_ids.add(ev_id)
            ts = _validate_causal_fresh_ts(ev.event_ts_ms, decision_ts, c.unlock_max_age_ms, f"unlock[{ev_id}]")
            clean = UnlockCexInflowEvent(
                event_id=ev_id,
                token=_strict_str(ev.token, "token").upper(),
                wallet_label=_strict_str(ev.wallet_label, "wallet_label"),
                wallet_role=role,
                cex_destination=_strict_str(ev.cex_destination, "cex_destination").lower(),
                inflow_usd=_strict_positive(ev.inflow_usd, "inflow_usd"),
                circulating_mcap_usd=_strict_positive(ev.circulating_mcap_usd, "circulating_mcap_usd"),
                daily_volume_usd=_strict_positive(ev.daily_volume_usd, "daily_volume_usd"),
                upcoming_unlock_pct_supply=_strict_unit(
                    ev.upcoming_unlock_pct_supply, "upcoming_unlock_pct_supply"
                ),
                hours_to_unlock=_strict_nonneg(ev.hours_to_unlock, "hours_to_unlock"),
                event_ts_ms=ts,
            )
            grouped.setdefault(clean.token, []).append(clean)

        signals: dict[str, dict[str, Any]] = {}
        active_tokens: list[str] = []
        for token in sorted(grouped):
            evs = grouped[token]
            total_inflow = sum((e.inflow_usd for e in evs), _ZERO)
            daily_vol = max(e.daily_volume_usd for e in evs)
            mcap = max(e.circulating_mcap_usd for e in evs)
            max_unlock_pct = max(e.upcoming_unlock_pct_supply for e in evs)
            min_hours = min(e.hours_to_unlock for e in evs)
            vol_ratio = total_inflow / daily_vol
            mcap_pct = total_inflow / mcap

            triggered = bool(
                total_inflow >= c.unlock_min_inflow_usd
                and (
                    vol_ratio >= c.unlock_min_vol_ratio
                    or (max_unlock_pct >= c.unlock_min_supply_pct and min_hours <= c.unlock_near_hours)
                )
            )
            severity = _clamp_unit(vol_ratio / (_D("0.20"))) if triggered else _ZERO
            if triggered:
                active_tokens.append(token)
            signals[token] = {
                "token": token,
                "signal": "UNLOCK_CEX_INFLOW_SHORT" if triggered else "NEUTRAL",
                "direction": "SHORT" if triggered else "FLAT",
                "feeds_module": "M10_UNLOCK_SHORTS",
                "triggered": triggered,
                "total_inflow_usd": total_inflow,
                "inflow_to_daily_vol_ratio": vol_ratio,
                "inflow_to_mcap_pct": mcap_pct,
                "upcoming_unlock_pct_supply": max_unlock_pct,
                "min_hours_to_unlock": min_hours,
                "severity_score": severity,
                "event_count": len(evs),
            }

        return {
            "stream": "G2_A_TEAM_VC_UNLOCK_CEX_INFLOWS",
            "feeds_module": "M10_UNLOCK_SHORTS",
            "decision_ts_ms": decision_ts,
            "active_short_tokens": active_tokens,
            "signals": signals,
        }


def score_g2_miner_stress(
    snapshots: Sequence[MinerStressSnapshot | Mapping[str, Any]],
    decision_ts_ms: int,
    cfg: G2OnChainConfig | None = None,
) -> dict[str, Any]:
    """Stream (b): Miner exchange outflows + hashrate stress -> BTC & miner stock pressure."""
    decision_ts = _strict_int(decision_ts_ms, "decision_ts_ms")
    c = _validate_g2_cfg(cfg)

    with localcontext(_CTX):
        signals: dict[str, dict[str, Any]] = {}
        stressed_assets: list[str] = []
        for raw in snapshots:
            if isinstance(raw, Mapping):
                try:
                    snap = MinerStressSnapshot(**raw)
                except TypeError as exc:
                    raise GroundTruthValidationError(f"invalid MinerStressSnapshot: {exc}") from exc
            elif isinstance(raw, MinerStressSnapshot):
                snap = raw
            else:
                raise GroundTruthValidationError("snapshot must be MinerStressSnapshot or mapping")

            asset = _strict_str(snap.asset, "asset").upper()
            ts = _validate_causal_fresh_ts(snap.event_ts_ms, decision_ts, c.miner_max_age_ms, f"miner[{asset}]")
            outflow = _strict_nonneg(snap.miner_outflow_to_cex_usd, "miner_outflow_to_cex_usd")
            baseline = _strict_positive(snap.baseline_daily_outflow_usd, "baseline_daily_outflow_usd")
            hr_7d = _strict_positive(snap.hashrate_7d_ehs, "hashrate_7d_ehs")
            hr_30d = _strict_positive(snap.hashrate_30d_ehs, "hashrate_30d_ehs")
            hp = _strict_positive(snap.hashprice_usd_per_phs_day, "hashprice_usd_per_phs_day")
            be_hp = _strict_positive(snap.breakeven_hashprice_usd, "breakeven_hashprice_usd")

            outflow_ratio = outflow / baseline
            hashrate_drawdown_pct = (hr_30d - hr_7d) / hr_30d
            hashprice_margin_pct = (hp - be_hp) / be_hp

            triggered = bool(
                outflow_ratio >= c.miner_outflow_ratio_alert
                and (
                    hashrate_drawdown_pct >= c.miner_hashrate_drop_alert
                    or hashprice_margin_pct < _ZERO
                )
            )
            if triggered:
                stressed_assets.append(asset)
            signals[asset] = {
                "asset": asset,
                "signal": "MINER_CAPITULATION_PRESSURE_SHORT" if triggered else "NEUTRAL",
                "direction": "SHORT" if triggered else "FLAT",
                "triggered": triggered,
                "outflow_ratio": outflow_ratio,
                "hashrate_drawdown_pct": hashrate_drawdown_pct,
                "hashprice_margin_pct": hashprice_margin_pct,
                "miner_outflow_to_cex_usd": outflow,
                "event_ts_ms": ts,
            }

        return {
            "stream": "G2_B_MINER_OUTFLOW_AND_HASHRATE_STRESS",
            "decision_ts_ms": decision_ts,
            "stressed_assets": sorted(stressed_assets),
            "signals": signals,
        }


def score_g2_stablecoin_mints(
    events: Sequence[StablecoinMintEvent | Mapping[str, Any]],
    decision_ts_ms: int,
    cfg: G2OnChainConfig | None = None,
) -> dict[str, Any]:
    """Stream (c): Tether/Circle treasury mints with exact Decimal exponential decay."""
    decision_ts = _strict_int(decision_ts_ms, "decision_ts_ms")
    c = _validate_g2_cfg(cfg)

    with localcontext(_CTX):
        ln2 = _TWO.ln()
        event_rows: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        total_raw_mint_usd = _ZERO
        total_effective_mint_usd = _ZERO

        for raw in events:
            if isinstance(raw, Mapping):
                try:
                    ev = StablecoinMintEvent(**raw)
                except TypeError as exc:
                    raise GroundTruthValidationError(f"invalid StablecoinMintEvent: {exc}") from exc
            elif isinstance(raw, StablecoinMintEvent):
                ev = raw
            else:
                raise GroundTruthValidationError("event must be StablecoinMintEvent or mapping")

            issuer = _strict_str(ev.issuer, "issuer").upper()
            if issuer not in _VALID_STABLE_ISSUERS:
                raise GroundTruthValidationError(f"issuer must be TETHER or CIRCLE (got {issuer!r})")
            stablecoin = _strict_str(ev.stablecoin, "stablecoin").upper()
            ev_id = _strict_str(ev.event_id, "event_id")
            if ev_id in seen_ids:
                raise GroundTruthValidationError(f"duplicate mint event_id: {ev_id}")
            seen_ids.add(ev_id)
            ts = _validate_causal_fresh_ts(ev.event_ts_ms, decision_ts, c.mint_max_age_ms, f"mint[{ev_id}]")
            mint_usd = _strict_positive(ev.mint_usd, "mint_usd")
            cex_share = _strict_unit(ev.cex_inflow_share, "cex_inflow_share")

            age_hours = _D(decision_ts - ts) / _MS_PER_HOUR
            if age_hours > c.mint_decay_cutoff_hours:
                decay_weight = _ZERO
            else:
                exponent = -(ln2 * age_hours) / c.mint_half_life_hours
                decay_weight = exponent.exp()

            effective_usd = mint_usd * cex_share * decay_weight
            total_raw_mint_usd += mint_usd
            total_effective_mint_usd += effective_usd
            event_rows.append(
                {
                    "event_id": ev_id,
                    "issuer": issuer,
                    "stablecoin": stablecoin,
                    "mint_usd": mint_usd,
                    "cex_inflow_share": cex_share,
                    "age_hours": age_hours,
                    "decay_weight": decay_weight,
                    "effective_mint_usd": effective_usd,
                    "event_ts_ms": ts,
                }
            )

        triggered = bool(total_effective_mint_usd >= c.mint_trigger_effective_usd)
        return {
            "stream": "G2_C_STABLECOIN_TREASURY_MINTS",
            "decision_ts_ms": decision_ts,
            "half_life_hours": c.mint_half_life_hours,
            "decay_cutoff_hours": c.mint_decay_cutoff_hours,
            "signal": "STABLECOIN_MINT_RISK_ON_LONG" if triggered else "NEUTRAL",
            "direction": "LONG" if triggered else "FLAT",
            "target_assets": ["BTC", "ETH"] if triggered else [],
            "triggered": triggered,
            "total_raw_mint_usd": total_raw_mint_usd,
            "total_effective_mint_usd": total_effective_mint_usd,
            "events": event_rows,
        }


def score_g2_protocol_reality(
    snapshots: Sequence[ProtocolRevenueSnapshot | Mapping[str, Any]],
    decision_ts_ms: int,
    cfg: G2OnChainConfig | None = None,
) -> dict[str, Any]:
    """Stream (d): DeFi protocol fee/revenue collapse vs pumping price ('cold roof of DeFi' -> M5)."""
    decision_ts = _strict_int(decision_ts_ms, "decision_ts_ms")
    c = _validate_g2_cfg(cfg)

    with localcontext(_CTX):
        signals: dict[str, dict[str, Any]] = {}
        active_tokens: list[str] = []

        for raw in snapshots:
            if isinstance(raw, Mapping):
                try:
                    snap = ProtocolRevenueSnapshot(**raw)
                except TypeError as exc:
                    raise GroundTruthValidationError(f"invalid ProtocolRevenueSnapshot: {exc}") from exc
            elif isinstance(raw, ProtocolRevenueSnapshot):
                snap = raw
            else:
                raise GroundTruthValidationError("snapshot must be ProtocolRevenueSnapshot or mapping")

            protocol = _strict_str(snap.protocol, "protocol")
            token = _strict_str(snap.token, "token").upper()
            ts = _validate_causal_fresh_ts(snap.event_ts_ms, decision_ts, c.defi_max_age_ms, f"defi[{token}]")
            fees_7d = _strict_nonneg(snap.fees_7d_usd, "fees_7d_usd")
            fees_30d_wk = _strict_positive(snap.fees_30d_weekly_avg_usd, "fees_30d_weekly_avg_usd")
            rev_7d = _strict_nonneg(snap.revenue_7d_usd, "revenue_7d_usd")
            rev_30d_wk = _strict_positive(snap.revenue_30d_weekly_avg_usd, "revenue_30d_weekly_avg_usd")
            price_ret = _strict_decimal(snap.price_7d_return_pct, "price_7d_return_pct")
            fdv = _strict_positive(snap.fdv_usd, "fdv_usd")
            tvl = _strict_positive(snap.tvl_usd, "tvl_usd")

            fee_change_pct = (fees_7d - fees_30d_wk) / fees_30d_wk
            rev_change_pct = (rev_7d - rev_30d_wk) / rev_30d_wk
            worst_fundamental_change = min(fee_change_pct, rev_change_pct)
            divergence_score = price_ret - worst_fundamental_change
            fdv_to_tvl = fdv / tvl

            triggered = bool(
                price_ret >= c.defi_pump_min_pct
                and worst_fundamental_change <= c.defi_revenue_drop_max_pct
            )
            if triggered:
                active_tokens.append(token)
            signals[token] = {
                "protocol": protocol,
                "token": token,
                "signal": "DEFI_COLD_ROOF_SHORT" if triggered else "NEUTRAL",
                "direction": "SHORT" if triggered else "FLAT",
                "feeds_module": "M5_SHORT_THE_ROT",
                "triggered": triggered,
                "fee_change_pct": fee_change_pct,
                "revenue_change_pct": rev_change_pct,
                "price_7d_return_pct": price_ret,
                "divergence_score": divergence_score,
                "fdv_to_tvl": fdv_to_tvl,
                "event_ts_ms": ts,
            }

        return {
            "stream": "G2_D_DEFI_PROTOCOL_COLD_ROOF",
            "feeds_module": "M5_SHORT_THE_ROT",
            "decision_ts_ms": decision_ts,
            "active_short_tokens": sorted(active_tokens),
            "signals": signals,
        }


def score_g2_cex_reserve_withdrawals(
    events: Sequence[CexReserveWithdrawalEvent | Mapping[str, Any]],
    decision_ts_ms: int,
    cfg: G2OnChainConfig | None = None,
) -> dict[str, Any]:
    """Stream (e): Large CEX reserve withdrawals (bullish supply drain vs bank-run alert)."""
    decision_ts = _strict_int(decision_ts_ms, "decision_ts_ms")
    c = _validate_g2_cfg(cfg)

    with localcontext(_CTX):
        rows: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        bank_run_exchanges: list[str] = []
        bullish_assets: list[str] = []

        for raw in events:
            if isinstance(raw, Mapping):
                try:
                    ev = CexReserveWithdrawalEvent(**raw)
                except TypeError as exc:
                    raise GroundTruthValidationError(f"invalid CexReserveWithdrawalEvent: {exc}") from exc
            elif isinstance(raw, CexReserveWithdrawalEvent):
                ev = raw
            else:
                raise GroundTruthValidationError("event must be CexReserveWithdrawalEvent or mapping")

            ev_id = _strict_str(ev.event_id, "event_id")
            if ev_id in seen_ids:
                raise GroundTruthValidationError(f"duplicate cex withdrawal event_id: {ev_id}")
            seen_ids.add(ev_id)
            exchange = _strict_str(ev.exchange, "exchange").lower()
            asset = _strict_str(ev.asset, "asset").upper()
            ts = _validate_causal_fresh_ts(ev.event_ts_ms, decision_ts, c.cex_max_age_ms, f"cex[{ev_id}]")
            withdrawal_usd = _strict_positive(ev.withdrawal_usd, "withdrawal_usd")
            reserve_before = _strict_positive(ev.exchange_reserve_before_usd, "exchange_reserve_before_usd")
            if withdrawal_usd > reserve_before:
                raise GroundTruthValidationError("withdrawal_usd cannot exceed exchange_reserve_before_usd")
            window_h = _strict_positive(ev.withdrawal_window_hours, "withdrawal_window_hours")

            drain_pct = withdrawal_usd / reserve_before
            if withdrawal_usd >= c.cex_min_withdrawal_usd and drain_pct >= c.cex_bank_run_drain_pct:
                sig = "CEX_RESERVE_BANK_RUN_RISK"
                direction = "DEFENSIVE_REDUCE_CEX_EXPOSURE"
                counterparty_alert = True
                bank_run_exchanges.append(exchange)
            elif withdrawal_usd >= c.cex_min_withdrawal_usd and drain_pct >= c.cex_supply_drain_pct:
                sig = "CEX_SUPPLY_DRAIN_BULLISH"
                direction = "LONG"
                counterparty_alert = False
                bullish_assets.append(asset)
            else:
                sig = "NEUTRAL"
                direction = "FLAT"
                counterparty_alert = False

            rows.append(
                {
                    "event_id": ev_id,
                    "exchange": exchange,
                    "asset": asset,
                    "signal": sig,
                    "direction": direction,
                    "counterparty_alert": counterparty_alert,
                    "withdrawal_usd": withdrawal_usd,
                    "exchange_reserve_before_usd": reserve_before,
                    "reserve_drain_pct": drain_pct,
                    "withdrawal_window_hours": window_h,
                    "event_ts_ms": ts,
                }
            )

        return {
            "stream": "G2_E_CEX_RESERVE_WITHDRAWALS",
            "decision_ts_ms": decision_ts,
            "bank_run_alert_exchanges": sorted(set(bank_run_exchanges)),
            "bullish_supply_drain_assets": sorted(set(bullish_assets)),
            "events": rows,
        }


# ---------------------------------------------------------------------------
# Unified Ground-Truth Snapshot Evaluator & Verification
# ---------------------------------------------------------------------------


def evaluate_ground_truth_snapshot(
    decision_ts_ms: int,
    *,
    sites: Sequence[DataCenterSite | Mapping[str, Any]] = (),
    thermal_observations: Sequence[SatelliteThermalObservation | Mapping[str, Any]] = (),
    grid_signals: Sequence[GridPermitSignal | Mapping[str, Any]] = (),
    unlock_inflows: Sequence[UnlockCexInflowEvent | Mapping[str, Any]] = (),
    miner_snapshots: Sequence[MinerStressSnapshot | Mapping[str, Any]] = (),
    stablecoin_mints: Sequence[StablecoinMintEvent | Mapping[str, Any]] = (),
    protocol_revenues: Sequence[ProtocolRevenueSnapshot | Mapping[str, Any]] = (),
    cex_withdrawals: Sequence[CexReserveWithdrawalEvent | Mapping[str, Any]] = (),
    g1_cfg: G1ThermalConfig | None = None,
    g2_cfg: G2OnChainConfig | None = None,
) -> dict[str, Any]:
    """Evaluate G1/G3 thermal+grid and all 5 G2 on-chain streams with snapshot_sha256."""
    decision_ts = _strict_int(decision_ts_ms, "decision_ts_ms")

    g1 = score_g1_datacenter_thermal(
        sites,
        thermal_observations,
        decision_ts,
        grid_signals=grid_signals,
        cfg=g1_cfg,
    )
    g2_a = score_g2_unlock_inflows(unlock_inflows, decision_ts, g2_cfg)
    g2_b = score_g2_miner_stress(miner_snapshots, decision_ts, g2_cfg)
    g2_c = score_g2_stablecoin_mints(stablecoin_mints, decision_ts, g2_cfg)
    g2_d = score_g2_protocol_reality(protocol_revenues, decision_ts, g2_cfg)
    g2_e = score_g2_cex_reserve_withdrawals(cex_withdrawals, decision_ts, g2_cfg)

    # Coupling #12 (G2 x M5): DeFi cold roof + team/VC unlock CEX inflows on same token
    g2_x_m5_confluence = sorted(
        set(g2_a["active_short_tokens"]).intersection(g2_d["active_short_tokens"])
    )

    report: dict[str, Any] = {
        "schema": SCHEMA,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "decision_ts_ms": decision_ts,
        "g1_g3_datacenter_thermal": g1,
        "g2_onchain_thermal": {
            "unlock_cex_inflows": g2_a,
            "miner_stress": g2_b,
            "stablecoin_mints": g2_c,
            "protocol_reality": g2_d,
            "cex_reserve_withdrawals": g2_e,
        },
        "coupling_12_g2_x_m5_high_conviction_shorts": g2_x_m5_confluence,
    }
    digest = _sha256_canonical(report)
    report["snapshot_sha256"] = digest
    report["content_sha256"] = digest
    return report


def verify_ground_truth_snapshot(report: Mapping[str, Any]) -> bool:
    """Verify snapshot_sha256 (and content_sha256 when present) in constant time."""
    expected = report.get("snapshot_sha256")
    if not isinstance(expected, str) or len(expected) != 64:
        return False
    content = report.get("content_sha256")
    if content is not None and (not isinstance(content, str) or len(content) != 64):
        return False
    try:
        actual = _sha256_canonical(report)
    except GroundTruthValidationError:
        return False
    if not hmac.compare_digest(expected, actual):
        return False
    if content is not None and not hmac.compare_digest(content, actual):
        return False
    return True


# ---------------------------------------------------------------------------
# Wave 33-G desk fusion: Alpha-Genesis G2 x M5/M10 confluence, H16 public-feed
# latency edge vs slow prediction markets, Coupling #15 G1 x S1 overnight alignment
# ---------------------------------------------------------------------------

WAVE33_FUSION_SCHEMA = "apex.ground_truth.wave33g_fusion.v1"
W33_REPORT_MAX_AGE_MS = 3_600_000
W33_H16_VENUES = frozenset({"polymarket", "kalshi"})
W33_H16_MAX_REACTION_MS = 60_000
W33_H16_MIN_EDGE_PROB = _D("0.02")
W33_HIGH_CONVICTION_MIN_SCORE = _D("0.50")
_W33_BPS = _D("10000")
_W33_RISK_REDUCTION_ACTIONS = frozenset({
    "HALT", "FLATTEN", "REDUCE", "REDUCE_ONLY", "CLOSE", "EMERGENCY_CLOSE", "DELEVER", "CUT",
})


def _w33_risk_reduction(action: Any, reduce_only: Any) -> str | None:
    if type(reduce_only) is not bool:
        raise GroundTruthValidationError("reduce_only must be a strict bool")
    if action is not None and not isinstance(action, str):
        raise GroundTruthValidationError("action must be a str or None")
    act = (action or "").strip().upper()
    if act in _W33_RISK_REDUCTION_ACTIONS:
        return act
    return "REDUCE_ONLY" if reduce_only else None


def assert_wave33_mt5_demo_only(account_mode: Any) -> None:
    """MT5 CFDs are demo-only: anything but an explicit DEMO account fails closed."""
    if not isinstance(account_mode, str) or account_mode.strip().upper() != "DEMO":
        raise GroundTruthValidationError(f"MT5_LIVE_BLOCKED: mt5 account_mode={account_mode!r}; DEMO only")


def _w33_verified_report(report: Mapping[str, Any], decision_ts: int, max_age_ms: int) -> Mapping[str, Any]:
    if not isinstance(report, Mapping) or not verify_ground_truth_snapshot(report):
        raise GroundTruthValidationError("ground-truth snapshot_sha256 verification failed")
    _validate_causal_fresh_ts(report.get("decision_ts_ms"), decision_ts, max_age_ms, "report.decision_ts_ms")
    return report


def w33_g2_m5_m10_confluence(report: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """Alpha-Genesis G2 x M5/M10 confluence score per token from a verified snapshot.

    ``m10 = unlock severity`` (team/VC CEX inflows) and ``m5 = clamp(divergence, 0, 1)``
    (DeFi cold roof), each only when its stream triggered; ``score = (m10 + m5) / 2``.
    Both streams on one token is the Coupling #12 high-conviction short.
    """
    g2 = report["g2_onchain_thermal"]
    unlocks = g2["unlock_cex_inflows"]["signals"]
    defi = g2["protocol_reality"]["signals"]
    out: dict[str, dict[str, Any]] = {}
    for token in sorted(set(unlocks) | set(defi)):
        u, d = unlocks.get(token), defi.get(token)
        m10_on = bool(u) and _strict_bool(u["triggered"], f"{token}.unlock.triggered")
        m5_on = bool(d) and _strict_bool(d["triggered"], f"{token}.defi.triggered")
        with localcontext(_CTX):
            m10 = _strict_unit(u["severity_score"], f"{token}.severity_score") if m10_on else _ZERO
            m5 = _clamp_unit(_strict_decimal(d["divergence_score"], f"{token}.divergence_score")) if m5_on else _ZERO
            score = (m10 + m5) / _TWO
        both = m10_on and m5_on
        out[token] = {
            "token": token,
            "m10_unlock_component": m10,
            "m5_cold_roof_component": m5,
            "confluence_score": score,
            "tier": "HIGH_CONVICTION" if both and score >= W33_HIGH_CONVICTION_MIN_SCORE
            else ("SINGLE_STREAM" if (m10_on or m5_on) else "NONE"),
            "coupling_12": both,
            "direction": "SHORT" if (m10_on or m5_on) else "FLAT",
        }
    return out


def w33_h16_public_feed_edge(
    *,
    decision_ts_ms: int,
    venue: str,
    market_id: str,
    source_is_public: bool,
    feed_receipt_ts_ms: int,
    pm_book_receipt_ts_ms: int,
    pm_last_change_receipt_ts_ms: int,
    fair_prob: Decimal | int | str,
    pm_best_bid: Decimal | int | str,
    pm_best_ask: Decimal | int | str,
    pm_fee_bps: Decimal | int | str = 0,
    min_edge_prob: Decimal | int | str = W33_H16_MIN_EDGE_PROB,
    max_reaction_ms: int = W33_H16_MAX_REACTION_MS,
) -> dict[str, Any]:
    """H16: trade a prediction market that has not repriced since a PUBLIC datum arrived.

    All four timestamps are on our receipt clock (never mixed with venue clocks). The book
    is stale when its last change precedes our receipt of the datum; the latency advantage
    is how long it has stayed stale. Edges are net of the venue fee on the price paid;
    a non-public source is refused outright (no leaked information, ever).
    """
    decision = _strict_int(decision_ts_ms, "decision_ts_ms", min_val=1)
    ven = _strict_str(venue, "venue").lower()
    if ven not in W33_H16_VENUES:
        raise GroundTruthValidationError(f"H16 venue must be one of {sorted(W33_H16_VENUES)}")
    market = _strict_str(market_id, "market_id")
    if not _strict_bool(source_is_public, "source_is_public"):
        raise GroundTruthValidationError("H16_NON_PUBLIC_SOURCE_REFUSED: only public sources may feed H16")
    reaction = _strict_int(max_reaction_ms, "max_reaction_ms", min_val=1)
    feed = _validate_causal_fresh_ts(feed_receipt_ts_ms, decision, reaction, "feed_receipt_ts_ms")
    book = _validate_causal_fresh_ts(pm_book_receipt_ts_ms, decision, reaction, "pm_book_receipt_ts_ms")
    changed = _strict_int(pm_last_change_receipt_ts_ms, "pm_last_change_receipt_ts_ms")
    if changed > book:
        raise PointInTimeViolationError("pm_last_change_receipt_ts_ms is after the book receipt")
    if book < feed:
        raise GroundTruthValidationError("the book must be read after the public datum arrived")
    fair = _strict_unit(fair_prob, "fair_prob")
    bid = _strict_unit(pm_best_bid, "pm_best_bid")
    ask = _strict_unit(pm_best_ask, "pm_best_ask")
    if bid > ask:
        raise GroundTruthValidationError("crossed prediction-market book (bid > ask)")
    fee = _strict_nonneg(pm_fee_bps, "pm_fee_bps") / _W33_BPS
    min_edge = _strict_unit(min_edge_prob, "min_edge_prob")
    stale = changed <= feed
    with localcontext(_CTX):
        yes_edge = fair - ask - ask * fee
        no_edge = bid - fair - (_ONE - bid) * fee
    if stale and yes_edge >= min_edge and yes_edge >= no_edge:
        side = "BUY_YES"
    elif stale and no_edge >= min_edge:
        side = "BUY_NO"
    else:
        side = "NO_EDGE"
    return {
        "module": "H16_SLOW_PREDICTION_MARKET",
        "venue": ven,
        "market_id": market,
        "source_is_public": True,
        "clock": "RECEIPT",
        "book_stale_vs_public_feed": stale,
        "latency_advantage_ms": book - feed if stale else 0,
        "yes_edge_prob": yes_edge,
        "no_edge_prob": no_edge,
        "side": side,
    }


def _w33_us_cash_open(ts_ms: int) -> bool:
    from apex.venue_calendar import us_equity_open  # lazy: keeps the desk import light

    at = datetime.fromtimestamp(ts_ms // 1000, tz=timezone.utc).replace(microsecond=(ts_ms % 1000) * 1000)
    try:
        return us_equity_open(at)
    except ValueError as exc:
        raise GroundTruthValidationError(f"NO_NYSE_CALENDAR: {exc}") from exc


def w33_g1_s1_overnight_alignment(
    report: Mapping[str, Any], decision_ts_ms: int, *, mt5_account_mode: str | None = None,
) -> dict[str, dict[str, Any]]:
    """Coupling #15 (G1 x S1): enter G1 thermal signals only in the S1 overnight window.

    The S1 window is everything outside the NYSE core session (16:00-09:30 ET, weekends and
    holidays). MT5 demo CFD signals additionally require an explicit DEMO account.
    """
    decision = _strict_int(decision_ts_ms, "decision_ts_ms", min_val=1)
    window_open = not _w33_us_cash_open(decision)
    out: dict[str, dict[str, Any]] = {}
    for issuer, sig in sorted(report["g1_g3_datacenter_thermal"]["issuer_signals"].items()):
        recommended = _strict_bool(sig["overnight_entry_recommended"], f"{issuer}.overnight_entry_recommended")
        venue = _strict_str(sig["venue"], f"{issuer}.venue")
        if recommended and venue == "mt5_demo":
            assert_wave33_mt5_demo_only(mt5_account_mode)
        if not recommended:
            act = "NO_G1_SIGNAL"
        elif window_open:
            act = "ENTER_OVERNIGHT_S1_ALIGNED"
        else:
            act = "WAIT_FOR_S1_OVERNIGHT_WINDOW"
        out[issuer] = {
            "issuer": issuer,
            "trade_symbol": sig["trade_symbol"],
            "venue": venue,
            "g1_signal": sig["signal"],
            "direction": sig["direction"],
            "s1_overnight_window_open": window_open,
            "entry_now": act == "ENTER_OVERNIGHT_S1_ALIGNED",
            "action": act,
        }
    return out


def apply_wave33_desk_fusion(
    decision_ts_ms: int,
    *,
    report: Mapping[str, Any],
    h16_quotes: Sequence[Mapping[str, Any]] = (),
    mt5_account_mode: str | None = None,
    r2_desk_multiplier: Decimal | int | str = 1,
    report_max_age_ms: int = W33_REPORT_MAX_AGE_MS,
    action: str | None = None,
    reduce_only: bool = False,
) -> dict[str, Any]:
    """Wave 33-G Ground-Truth Desk fusion over a verified ``evaluate_ground_truth_snapshot`` report.

    Emits the Alpha-Genesis G2 x M5/M10 confluence per token, H16 public-feed edges for each
    prediction-market quote (keyword arguments of ``w33_h16_public_feed_edge`` without the
    decision time), and the Coupling #15 G1 x S1 overnight entry plan. The report must verify
    and be fresh at the decision; the R2 box-stress desk multiplier caps the size. Risk
    reductions (``reduce_only`` / ``HALT`` / ``FLATTEN`` ...) return first, unblocked.
    """
    reduction = _w33_risk_reduction(action, reduce_only)
    base = {
        "schema": WAVE33_FUSION_SCHEMA,
        "wave": "33-G",
        "desk": "ground_truth",
        "wave33_desk_fused": WAVE33_DESK_FUSED,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
    }
    if reduction is not None:
        out = {**base, "action": reduction, "risk_reduction_immune": True, "blocked": False,
               "size_multiplier": _ONE, "reason": "RISK_REDUCTION_NEVER_BLOCKED"}
        out["fusion_sha256"] = _sha256_canonical(out)
        return out

    decision = _strict_int(decision_ts_ms, "decision_ts_ms", min_val=1)
    max_age = _strict_int(report_max_age_ms, "report_max_age_ms")
    rep = _w33_verified_report(report, decision, max_age)
    r2_mult = _strict_unit(r2_desk_multiplier, "r2_desk_multiplier")
    if isinstance(h16_quotes, (str, bytes)) or not isinstance(h16_quotes, Sequence):
        raise GroundTruthValidationError("h16_quotes must be a sequence of mappings")
    h16 = []
    for idx, quote in enumerate(h16_quotes):
        if not isinstance(quote, Mapping) or "decision_ts_ms" in quote:
            raise GroundTruthValidationError(f"h16_quotes[{idx}] must be a mapping without decision_ts_ms")
        try:
            h16.append(w33_h16_public_feed_edge(decision_ts_ms=decision, **quote))
        except TypeError as exc:
            raise GroundTruthValidationError(f"invalid h16_quotes[{idx}]: {exc}") from exc
    confluence = w33_g2_m5_m10_confluence(rep)
    alignment = w33_g1_s1_overnight_alignment(rep, decision, mt5_account_mode=mt5_account_mode)
    out = {
        **base,
        "action": "FUSED_SHADOW_SIGNALS",
        "risk_reduction_immune": False,
        "blocked": r2_mult == _ZERO,
        "decision_ts_ms": decision,
        "source_snapshot_sha256": rep["snapshot_sha256"],
        "g2_m5_m10_confluence": confluence,
        "high_conviction_shorts": sorted(t for t, row in confluence.items() if row["tier"] == "HIGH_CONVICTION"),
        "h16_public_feed_edges": h16,
        "coupling_15_g1_x_s1": alignment,
        "r2_desk_multiplier": r2_mult,
        "size_multiplier": r2_mult,
    }
    out["fusion_sha256"] = _sha256_canonical(out)
    return out


# ---------------------------------------------------------------------------
# Causal Replay Series & prefix_sha256 Invariance Proof
# ---------------------------------------------------------------------------


def causal_ground_truth_series(
    frames: Sequence[Mapping[str, Any]],
    *,
    g1_cfg: G1ThermalConfig | None = None,
    g2_cfg: G2OnChainConfig | None = None,
) -> list[str]:
    """Run causal step-by-step evaluation returning deterministic snapshot_sha256 per frame."""
    if not frames:
        raise GroundTruthValidationError("frames must be non-empty")
    out: list[str] = []
    prev_ts: int | None = None
    for idx, fr in enumerate(frames):
        ts = _strict_int(fr["decision_ts_ms"], f"frames[{idx}].decision_ts_ms")
        if prev_ts is not None and ts < prev_ts:
            raise GroundTruthValidationError(f"frames must be non-decreasing in decision_ts_ms at index {idx}")
        prev_ts = ts
        snap = evaluate_ground_truth_snapshot(
            ts,
            sites=fr.get("sites", ()),
            thermal_observations=fr.get("thermal_observations", ()),
            grid_signals=fr.get("grid_signals", ()),
            unlock_inflows=fr.get("unlock_inflows", ()),
            miner_snapshots=fr.get("miner_snapshots", ()),
            stablecoin_mints=fr.get("stablecoin_mints", ()),
            protocol_revenues=fr.get("protocol_revenues", ()),
            cex_withdrawals=fr.get("cex_withdrawals", ()),
            g1_cfg=g1_cfg,
            g2_cfg=g2_cfg,
        )
        out.append(snap["snapshot_sha256"])
    return out


def build_offline_sample_timeline(base_ts_ms: int = SAMPLE_DECISION_TS_MS) -> list[dict[str, Any]]:
    """Deterministic 6-frame offline timeline for G1/G2 causal prefix_sha256 proofs."""
    frames: list[dict[str, Any]] = []
    step_ms = 3_600_000  # 1h steps
    earnings_ts = base_ts_ms + 14 * _MS_PER_DAY
    deltas = [_D("-1.5"), _D("-0.5"), _D("2.0"), _D("5.5"), _D("8.5"), _D("9.2")]

    for i, roof_dt in enumerate(deltas):
        now = base_ts_ms + i * step_ms
        site = DataCenterSite(
            site_id="cluster_04_nj",
            issuer="AICLD",
            trade_symbol="xyz:NVDA",
            venue="hl_xyz",
            claimed_mw=_D("50"),
            claimed_status="LIVE" if i < 3 else "RAMPING",
            lat=_D("39.4864"),
            lon=_D("-75.0257"),
            earnings_ts_ms=earnings_ts,
            registry_ts_ms=base_ts_ms - 10 * _MS_PER_DAY,
        )
        obs = SatelliteThermalObservation(
            site_id="cluster_04_nj",
            sensor="LANDSAT_9_TIRS",
            observation_ts_ms=now - 6 * 3_600_000,
            publication_ts_ms=now - 2 * 3_600_000,
            roof_delta_t_c=roof_dt,
            heat_footprint_pct=_D("0.00") if roof_dt <= _ZERO else _D("0.75"),
            sentinel2_construction_score=_D("0.85"),
            cloud_cover_pct=_D("0.08"),
        )
        grid = GridPermitSignal(
            site_id="cluster_04_nj",
            iso_region="PJM",
            queue_status="DELAYED" if i < 3 else "ENERGIZED",
            interconnection_mw=_D("50"),
            permit_verified=True,
            filing_ts_ms=base_ts_ms - 5 * _MS_PER_DAY,
        )
        unlock = UnlockCexInflowEvent(
            event_id=f"u_{i}",
            token="ROTX",
            wallet_label="vc_wallet_1",
            wallet_role="VC",
            cex_destination="binance",
            inflow_usd=_D("1800000"),
            circulating_mcap_usd=_D("90000000"),
            daily_volume_usd=_D("15000000"),
            upcoming_unlock_pct_supply=_D("0.04"),
            hours_to_unlock=_D("48"),
            event_ts_ms=now - 1_800_000,
        )
        miner = MinerStressSnapshot(
            asset="BTC",
            miner_outflow_to_cex_usd=_D("95000000"),
            baseline_daily_outflow_usd=_D("40000000"),
            hashrate_7d_ehs=_D("640"),
            hashrate_30d_ehs=_D("700"),
            hashprice_usd_per_phs_day=_D("42"),
            breakeven_hashprice_usd=_D("46"),
            event_ts_ms=now - 1_800_000,
        )
        mint = StablecoinMintEvent(
            event_id=f"m_{i}",
            issuer="TETHER",
            stablecoin="USDT",
            mint_usd=_D("1000000000"),
            cex_inflow_share=_D("0.70"),
            event_ts_ms=now - 4 * 3_600_000,
        )
        proto = ProtocolRevenueSnapshot(
            protocol="RotSwap",
            token="ROTX",
            fees_7d_usd=_D("300000"),
            fees_30d_weekly_avg_usd=_D("900000"),
            revenue_7d_usd=_D("100000"),
            revenue_30d_weekly_avg_usd=_D("400000"),
            price_7d_return_pct=_D("0.32"),
            fdv_usd=_D("450000000"),
            tvl_usd=_D("25000000"),
            event_ts_ms=now - 3_600_000,
        )
        cex = CexReserveWithdrawalEvent(
            event_id=f"c_{i}",
            exchange="binance",
            asset="BTC",
            withdrawal_usd=_D("120000000"),
            exchange_reserve_before_usd=_D("3000000000"),
            withdrawal_window_hours=_D("6"),
            event_ts_ms=now - 1_800_000,
        )
        frames.append(
            {
                "decision_ts_ms": now,
                "sites": [site],
                "thermal_observations": [obs],
                "grid_signals": [grid],
                "unlock_inflows": [unlock],
                "miner_snapshots": [miner],
                "stablecoin_mints": [mint],
                "protocol_revenues": [proto],
                "cex_withdrawals": [cex],
            }
        )
    return frames


def _prefix_sha256(encoded_items: Sequence[str]) -> str:
    h = hashlib.sha256()
    for item in encoded_items:
        b = item.encode("utf-8")
        h.update(len(b).to_bytes(4, "big"))
        h.update(b)
    return h.hexdigest()


def _retime_and_mutate_frame(
    frame: Mapping[str, Any],
    new_decision_ts: int,
    rng: random.Random,
    *,
    mutate: bool,
    negate: bool,
) -> dict[str, Any]:
    delta = new_decision_ts - frame["decision_ts_ms"]
    shift_dt = _D("-3.0") if negate else (_D(str(rng.randint(1, 5))) if mutate else _ZERO)
    new_sites = [
        DataCenterSite(
            site_id=s.site_id,
            issuer=s.issuer,
            trade_symbol=s.trade_symbol,
            venue=s.venue,
            claimed_mw=s.claimed_mw * (_D("2") if mutate else _ONE),
            claimed_status=s.claimed_status,
            lat=s.lat,
            lon=s.lon,
            earnings_ts_ms=max(s.earnings_ts_ms + max(0, delta), new_decision_ts + 7 * _MS_PER_DAY),
            registry_ts_ms=min(s.registry_ts_ms, new_decision_ts - _MS_PER_DAY),
        )
        for s in frame.get("sites", ())
    ]
    new_obs = [
        SatelliteThermalObservation(
            site_id=o.site_id,
            sensor=o.sensor,
            observation_ts_ms=o.observation_ts_ms + delta,
            publication_ts_ms=o.publication_ts_ms + delta,
            roof_delta_t_c=(-o.roof_delta_t_c if negate else o.roof_delta_t_c + shift_dt),
            heat_footprint_pct=o.heat_footprint_pct,
            sentinel2_construction_score=o.sentinel2_construction_score,
            cloud_cover_pct=o.cloud_cover_pct,
            baseline_delta_t_c=o.baseline_delta_t_c,
        )
        for o in frame.get("thermal_observations", ())
    ]
    new_grid = [
        GridPermitSignal(
            site_id=g.site_id,
            iso_region=g.iso_region,
            queue_status=g.queue_status,
            interconnection_mw=g.interconnection_mw,
            permit_verified=g.permit_verified,
            filing_ts_ms=min(g.filing_ts_ms, new_decision_ts - _MS_PER_DAY),
        )
        for g in frame.get("grid_signals", ())
    ]
    new_unlocks = [
        UnlockCexInflowEvent(
            event_id=u.event_id,
            token=u.token,
            wallet_label=u.wallet_label,
            wallet_role=u.wallet_role,
            cex_destination=u.cex_destination,
            inflow_usd=u.inflow_usd * (_D("1.5") if mutate else _ONE),
            circulating_mcap_usd=u.circulating_mcap_usd,
            daily_volume_usd=u.daily_volume_usd,
            upcoming_unlock_pct_supply=u.upcoming_unlock_pct_supply,
            hours_to_unlock=u.hours_to_unlock,
            event_ts_ms=u.event_ts_ms + delta,
        )
        for u in frame.get("unlock_inflows", ())
    ]
    new_miners = [
        MinerStressSnapshot(
            asset=m.asset,
            miner_outflow_to_cex_usd=m.miner_outflow_to_cex_usd * (_D("1.2") if mutate else _ONE),
            baseline_daily_outflow_usd=m.baseline_daily_outflow_usd,
            hashrate_7d_ehs=m.hashrate_7d_ehs,
            hashrate_30d_ehs=m.hashrate_30d_ehs,
            hashprice_usd_per_phs_day=m.hashprice_usd_per_phs_day,
            breakeven_hashprice_usd=m.breakeven_hashprice_usd,
            event_ts_ms=m.event_ts_ms + delta,
        )
        for m in frame.get("miner_snapshots", ())
    ]
    new_mints = [
        StablecoinMintEvent(
            event_id=m.event_id,
            issuer=m.issuer,
            stablecoin=m.stablecoin,
            mint_usd=m.mint_usd * (_D("0.5") if negate else (_D("1.4") if mutate else _ONE)),
            cex_inflow_share=m.cex_inflow_share,
            event_ts_ms=m.event_ts_ms + delta,
        )
        for m in frame.get("stablecoin_mints", ())
    ]
    new_protos = [
        ProtocolRevenueSnapshot(
            protocol=p.protocol,
            token=p.token,
            fees_7d_usd=p.fees_7d_usd,
            fees_30d_weekly_avg_usd=p.fees_30d_weekly_avg_usd,
            revenue_7d_usd=p.revenue_7d_usd,
            revenue_30d_weekly_avg_usd=p.revenue_30d_weekly_avg_usd,
            price_7d_return_pct=(-p.price_7d_return_pct if negate else p.price_7d_return_pct),
            fdv_usd=p.fdv_usd,
            tvl_usd=p.tvl_usd,
            event_ts_ms=p.event_ts_ms + delta,
        )
        for p in frame.get("protocol_revenues", ())
    ]
    new_cex = [
        CexReserveWithdrawalEvent(
            event_id=c_ev.event_id,
            exchange=c_ev.exchange,
            asset=c_ev.asset,
            withdrawal_usd=c_ev.withdrawal_usd,
            exchange_reserve_before_usd=c_ev.exchange_reserve_before_usd,
            withdrawal_window_hours=c_ev.withdrawal_window_hours,
            event_ts_ms=c_ev.event_ts_ms + delta,
        )
        for c_ev in frame.get("cex_withdrawals", ())
    ]
    return {
        "decision_ts_ms": new_decision_ts,
        "sites": new_sites,
        "thermal_observations": new_obs,
        "grid_signals": new_grid,
        "unlock_inflows": new_unlocks,
        "miner_snapshots": new_miners,
        "stablecoin_mints": new_mints,
        "protocol_revenues": new_protos,
        "cex_withdrawals": new_cex,
    }


def prove_causality(
    timeline_frames: Sequence[Mapping[str, Any]] | None = None,
    *,
    cuts: Sequence[int] | None = None,
    seed: int = 0,
    g1_cfg: G1ThermalConfig | None = None,
    g2_cfg: G2OnChainConfig | None = None,
    fn: Callable[[Sequence[Mapping[str, Any]]], Sequence[str]] | None = None,
) -> dict[str, Any]:
    """Prove bit-for-bit prefix_sha256 causal invariance across 5 suffix perturbations."""
    rows = list(build_offline_sample_timeline() if timeline_frames is None else timeline_frames)
    if len(rows) < 2:
        raise GroundTruthValidationError("prove_causality requires at least 2 timeline frames")
    seed_i = _strict_int(seed, "seed", 0)
    boundaries = (
        list(range(1, len(rows)))
        if cuts is None
        else sorted({_strict_int(c, "cut", 1, len(rows) - 1) for c in cuts})
    )
    if not boundaries:
        raise GroundTruthValidationError("at least one valid cut in [1, n-1] is required")

    signal_fn: Callable[[Sequence[Mapping[str, Any]]], Sequence[str]] = (
        fn if fn is not None else (lambda seq: causal_ground_truth_series(seq, g1_cfg=g1_cfg, g2_cfg=g2_cfg))
    )
    baseline = list(signal_fn(rows))
    if len(baseline) != len(rows):
        raise GroundTruthValidationError("signal_fn output length must match input frame count")
    rng = random.Random(seed_i)
    prefix_hashes: dict[int, str] = {}
    perturbation_names = ("truncate", "shuffle", "reverse", "negate", "perturb")

    for cut in boundaries:
        prefix = rows[:cut]
        suffix = rows[cut:]
        cut_ts = prefix[-1]["decision_ts_ms"]
        shuffled = suffix.copy()
        rng.shuffle(shuffled)

        def _build_suffix(seq: Sequence[Mapping[str, Any]], *, mutate: bool, negate: bool) -> list[dict[str, Any]]:
            return [
                _retime_and_mutate_frame(fr, cut_ts + k * 3_600_000, rng, mutate=mutate, negate=negate)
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
        prefix_hashes[cut] = _prefix_sha256(expected)
        for pname in perturbation_names:
            observed = list(signal_fn(prefix + variants[pname]))[:cut]
            if observed != expected:
                offending = next(
                    i for i, (a, b) in enumerate(zip(expected, observed)) if a != b
                )
                return {
                    "passed": False,
                    "prefix_sha256": prefix_hashes,
                    "cut": cut,
                    "perturbation": pname,
                    "offending_index": offending,
                    "actual_sha256": _prefix_sha256(observed),
                    "cuts_checked": len(prefix_hashes),
                    "perturbations_checked": perturbation_names,
                }

    return {
        "passed": True,
        "prefix_sha256": prefix_hashes,
        "offending_index": None,
        "cuts_checked": len(prefix_hashes),
        "perturbations_checked": perturbation_names,
    }
