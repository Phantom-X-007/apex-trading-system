"""Weather Derivatives Ensemble Pricer (Track A #2 — I2, Polymarket & Kalshi).

Pure offline / paper-shadow research & pricing engine (Lane A):
``PAPER_SHADOW_ONLY = True``, ``LIVE_ORDER_CAPABLE = False``.
Zero ``apex.live`` imports, zero network I/O, zero key/signing imports, zero
wall-clock reads, exact ``decimal.Decimal`` arithmetic, fail-closed validation.

Core Invariants
---------------
1. **Strict Forecast & Quote Causality:** Every NOAA GFS/NBM or ECMWF ensemble
   forecast run carries an explicit UTC synoptic timestamp ``forecast_run_utc``
   satisfying ``forecast_run_ts_ms < decision_ts_ms < settlement_ts_ms`` and
   ``forecast_run_ts_ms <= forecast_available_ts_ms <= decision_ts_ms``, plus
   bounded staleness (``decision_ts_ms - forecast_run_ts_ms <= max_forecast_age_ms``).
   Future or stale forecasts/quotes fail closed immediately.
2. **Exact Probability Conservation:** Market buckets must form a contiguous,
   disjoint partition covering ``(-inf, +inf)``. Multi-model empirical ensemble
   probabilities sum to ``Decimal("1")`` **exactly**.
3. **Net Edge & Fractional Kelly Sizing:** Evaluates both ``BUY_YES``
   (``edge = p_ens - yes_ask - yes_fee``) and ``BUY_NO``
   (``edge = (1 - p_ens) - no_ask - no_fee``), computes exact binary Kelly
   ``f* = edge / (1 - ask - fee)``, scales by ``kelly_fraction``, and enforces
   liquidity, per-bucket, per-market, and per-day USD caps deterministically.
4. **Brier Score Calibration Tracker:** Tracks ensemble vs market-implied Brier
   score and Brier Skill Score (``BSS = 1 - brier_ens / brier_market``).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import random
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import (
    ROUND_CEILING,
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
SCHEMA = "apex.weather_markets.i2.v1"

_D = Decimal
_ZERO = _D("0")
_ONE = _D("1")
_PROB_QUANT = _D("1e-12")
_USD_QUANT = _D("0.01")
_MAX_EPOCH_MS = 253_402_300_799_999

_CTX = Context(
    prec=50,
    rounding=ROUND_HALF_EVEN,
    Emax=999_999,
    Emin=-999_999,
    traps=[InvalidOperation, DivisionByZero, Overflow],
)

_VALID_VENUES = frozenset({"polymarket", "kalshi"})
_VALID_METRICS = frozenset({"TMAX_F", "TMIN_F", "TMAX_C", "TMIN_C", "PRECIP_IN", "PRECIP_MM"})
_ISO_UTC_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|\+00:00)$"
)
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

SAMPLE_DECISION_TS_MS = 1_795_946_400_000  # 2026-11-29T10:00:00Z


class WeatherMarketValidationError(ValueError):
    """Fail-closed validation error for I2 weather forecasts, quotes, and sizing."""


# ---------------------------------------------------------------------------
# Strict Decimal, UTC ISO & clock validation helpers (fail-closed)
# ---------------------------------------------------------------------------


def _strict_decimal(value: Any, field: str) -> Decimal:
    if isinstance(value, bool) or isinstance(value, float) or not isinstance(value, (Decimal, int, str)):
        raise WeatherMarketValidationError(
            f"{field} must be a finite Decimal/int/str (floats and bools are forbidden)"
        )
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            raise WeatherMarketValidationError(f"{field} cannot be an empty string")
        raw = stripped
    else:
        raw = value
    try:
        num = Decimal(raw)
    except (InvalidOperation, ValueError) as exc:
        raise WeatherMarketValidationError(f"{field} is not a valid Decimal: {value!r}") from exc
    if not num.is_finite() or (num != _ZERO and abs(num.adjusted()) > 999):
        raise WeatherMarketValidationError(f"{field} must be a finite Decimal within safe range")
    return _ZERO if num == _ZERO else num


def _strict_positive(value: Any, field: str) -> Decimal:
    num = _strict_decimal(value, field)
    if num <= _ZERO:
        raise WeatherMarketValidationError(f"{field} must be strictly positive")
    return num


def _strict_nonneg(value: Any, field: str) -> Decimal:
    num = _strict_decimal(value, field)
    if num < _ZERO:
        raise WeatherMarketValidationError(f"{field} must be non-negative")
    return num


def _strict_open_unit(value: Any, field: str) -> Decimal:
    num = _strict_decimal(value, field)
    if num <= _ZERO or num >= _ONE:
        raise WeatherMarketValidationError(f"{field} must lie strictly inside (0, 1)")
    return num


def _strict_unit(value: Any, field: str) -> Decimal:
    num = _strict_decimal(value, field)
    if num < _ZERO or num > _ONE:
        raise WeatherMarketValidationError(f"{field} must lie in [0, 1]")
    return num


def _strict_int(
    value: Any,
    field: str,
    min_val: int = 0,
    max_val: int = _MAX_EPOCH_MS,
) -> int:
    if type(value) is not int:
        raise WeatherMarketValidationError(f"{field} must be an exact int (got {type(value).__name__})")
    if value < min_val or value > max_val:
        raise WeatherMarketValidationError(f"{field} out of bounds [{min_val}, {max_val}]: {value}")
    return value


def _strict_str(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise WeatherMarketValidationError(f"{field} must be a non-empty string")
    return value.strip()


_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=timezone.utc)


def parse_utc_iso_to_ms(iso_utc: str, field: str = "forecast_run_utc") -> int:
    """Strictly parse a UTC ISO-8601 timestamp string (ending in Z or +00:00) to epoch ms."""
    text = _strict_str(iso_utc, field)
    if not _ISO_UTC_RE.match(text):
        raise WeatherMarketValidationError(
            f"{field} must be an explicit UTC ISO-8601 timestamp (YYYY-MM-DDTHH:MM:SSZ): {text!r}"
        )
    normalized = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        dt = datetime.fromisoformat(normalized).astimezone(timezone.utc)
    except ValueError as exc:
        raise WeatherMarketValidationError(f"invalid UTC timestamp for {field}: {text!r}") from exc
    delta = dt - _EPOCH_UTC
    epoch_ms = (delta.days * 86_400 + delta.seconds) * 1000 + (delta.microseconds // 1000)
    if epoch_ms < 0 or epoch_ms > _MAX_EPOCH_MS:
        raise WeatherMarketValidationError(f"{field} timestamp out of bounds")
    return epoch_ms


def _ms_to_utc_iso(ts_ms: int) -> str:
    dt = _EPOCH_UTC + timedelta(milliseconds=ts_ms)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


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
        raise WeatherMarketValidationError("float encountered during canonicalization")
    if isinstance(obj, Mapping):
        return {str(k): _canonicalize(obj[k]) for k in sorted(obj.keys(), key=str)}
    if isinstance(obj, (list, tuple)):
        return [_canonicalize(item) for item in obj]
    raise WeatherMarketValidationError(f"unsupported type in canonical payload: {type(obj).__name__}")


def _sha256_canonical(payload: Mapping[str, Any]) -> str:
    body = {k: v for k, v in payload.items() if k != "snapshot_sha256"}
    encoded = json.dumps(
        _canonicalize(body),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EnsembleModelForecast:
    model_name: str
    station_id: str
    metric: str
    forecast_run_utc: str
    target_date_utc: str
    member_values: tuple[Decimal, ...]
    weight: Decimal = _ONE
    forecast_available_ts_ms: int | None = None


@dataclass(frozen=True)
class WeatherBucketQuote:
    bucket_id: str
    venue: str
    lower_bound: Decimal | None
    upper_bound: Decimal | None
    yes_ask: Decimal
    no_ask: Decimal
    yes_liquidity_usd: Decimal
    no_liquidity_usd: Decimal
    yes_fee: Decimal
    no_fee: Decimal
    quote_ts_ms: int


@dataclass(frozen=True)
class WeatherMarketSpec:
    market_id: str
    station_id: str
    metric: str
    venue: str
    target_date_utc: str
    settlement_ts_ms: int
    buckets: tuple[WeatherBucketQuote, ...]


@dataclass(frozen=True)
class WeatherPricerConfig:
    bankroll_usd: Decimal = _D("10000")
    kelly_fraction: Decimal = _D("0.25")
    min_edge: Decimal = _D("0.04")
    min_liquidity_usd: Decimal = _D("50")
    max_liquidity_take_pct: Decimal = _D("0.50")
    per_bucket_cap_usd: Decimal = _D("250")
    per_market_cap_usd: Decimal = _D("500")
    per_day_cap_usd: Decimal = _D("1500")
    min_members_per_model: int = 5
    max_forecast_age_ms: int = 12 * 3_600_000
    max_quote_age_ms: int = 60_000


@dataclass(frozen=True)
class ResolvedWeatherMarket:
    market_id: str
    station_id: str
    winning_bucket_id: str
    ensemble_probs: Mapping[str, Decimal]
    market_probs: Mapping[str, Decimal]
    resolved_ts_ms: int


# ---------------------------------------------------------------------------
# Config & input validation
# ---------------------------------------------------------------------------


def _validate_cfg(cfg: WeatherPricerConfig | None) -> WeatherPricerConfig:
    c = cfg or WeatherPricerConfig()
    if not isinstance(c, WeatherPricerConfig):
        raise WeatherMarketValidationError("cfg must be a WeatherPricerConfig")
    kf = _strict_positive(c.kelly_fraction, "kelly_fraction")
    if kf > _ONE:
        raise WeatherMarketValidationError("kelly_fraction must be in (0, 1]")
    liq_take = _strict_positive(c.max_liquidity_take_pct, "max_liquidity_take_pct")
    if liq_take > _ONE:
        raise WeatherMarketValidationError("max_liquidity_take_pct must be in (0, 1]")
    return WeatherPricerConfig(
        bankroll_usd=_strict_positive(c.bankroll_usd, "bankroll_usd"),
        kelly_fraction=kf,
        min_edge=_strict_unit(c.min_edge, "min_edge"),
        min_liquidity_usd=_strict_nonneg(c.min_liquidity_usd, "min_liquidity_usd"),
        max_liquidity_take_pct=liq_take,
        per_bucket_cap_usd=_strict_positive(c.per_bucket_cap_usd, "per_bucket_cap_usd"),
        per_market_cap_usd=_strict_positive(c.per_market_cap_usd, "per_market_cap_usd"),
        per_day_cap_usd=_strict_positive(c.per_day_cap_usd, "per_day_cap_usd"),
        min_members_per_model=_strict_int(c.min_members_per_model, "min_members_per_model", 1, 10_000),
        max_forecast_age_ms=_strict_int(c.max_forecast_age_ms, "max_forecast_age_ms", 1),
        max_quote_age_ms=_strict_int(c.max_quote_age_ms, "max_quote_age_ms", 1),
    )


def _coerce_bucket(
    raw: WeatherBucketQuote | Mapping[str, Any],
    decision_ts_ms: int,
    cfg: WeatherPricerConfig,
    expected_venue: str | None = None,
) -> WeatherBucketQuote:
    if isinstance(raw, Mapping):
        try:
            b = WeatherBucketQuote(**raw)
        except TypeError as exc:
            raise WeatherMarketValidationError(f"invalid WeatherBucketQuote: {exc}") from exc
    elif isinstance(raw, WeatherBucketQuote):
        b = raw
    else:
        raise WeatherMarketValidationError("bucket must be WeatherBucketQuote or mapping")

    bid = _strict_str(b.bucket_id, "bucket.bucket_id")
    venue = _strict_str(b.venue, f"bucket[{bid}].venue").lower()
    if venue not in _VALID_VENUES:
        raise WeatherMarketValidationError(f"unsupported venue: {venue!r}")
    if expected_venue is not None and venue != expected_venue:
        raise WeatherMarketValidationError(
            f"bucket[{bid}] venue {venue!r} does not match market venue {expected_venue!r}"
        )
    lo = None if b.lower_bound is None else _strict_decimal(b.lower_bound, f"bucket[{bid}].lower_bound")
    hi = None if b.upper_bound is None else _strict_decimal(b.upper_bound, f"bucket[{bid}].upper_bound")
    if lo is not None and hi is not None and lo >= hi:
        raise WeatherMarketValidationError(f"bucket[{bid}] requires lower_bound < upper_bound")

    qts = _strict_int(b.quote_ts_ms, f"bucket[{bid}].quote_ts_ms")
    if qts > decision_ts_ms:
        raise WeatherMarketValidationError(
            f"future quote timestamp rejected for bucket[{bid}]: {qts} > {decision_ts_ms}"
        )
    if decision_ts_ms - qts > cfg.max_quote_age_ms:
        raise WeatherMarketValidationError(
            f"stale quote rejected for bucket[{bid}]: age {decision_ts_ms - qts}ms > {cfg.max_quote_age_ms}ms"
        )

    yes_fee = _strict_nonneg(b.yes_fee, f"bucket[{bid}].yes_fee")
    no_fee = _strict_nonneg(b.no_fee, f"bucket[{bid}].no_fee")
    if yes_fee >= _ONE or no_fee >= _ONE:
        raise WeatherMarketValidationError(f"bucket[{bid}] fee must be < 1")

    return WeatherBucketQuote(
        bucket_id=bid,
        venue=venue,
        lower_bound=lo,
        upper_bound=hi,
        yes_ask=_strict_open_unit(b.yes_ask, f"bucket[{bid}].yes_ask"),
        no_ask=_strict_open_unit(b.no_ask, f"bucket[{bid}].no_ask"),
        yes_liquidity_usd=_strict_nonneg(b.yes_liquidity_usd, f"bucket[{bid}].yes_liquidity_usd"),
        no_liquidity_usd=_strict_nonneg(b.no_liquidity_usd, f"bucket[{bid}].no_liquidity_usd"),
        yes_fee=yes_fee,
        no_fee=no_fee,
        quote_ts_ms=qts,
    )


def _validate_partition(buckets: Sequence[WeatherBucketQuote]) -> list[WeatherBucketQuote]:
    if len(buckets) < 2:
        raise WeatherMarketValidationError("weather market requires at least 2 contiguous buckets")
    seen_ids: set[str] = set()
    for b in buckets:
        if b.bucket_id in seen_ids:
            raise WeatherMarketValidationError(f"duplicate bucket_id: {b.bucket_id}")
        seen_ids.add(b.bucket_id)

    # Sort with (-inf) lower_bound first, then by numeric lower_bound
    ordered = sorted(
        buckets,
        key=lambda b: (0 if b.lower_bound is None else 1, b.lower_bound if b.lower_bound is not None else _ZERO),
    )
    if ordered[0].lower_bound is not None:
        raise WeatherMarketValidationError("bucket partition must begin with lower_bound=None (-inf)")
    if ordered[-1].upper_bound is not None:
        raise WeatherMarketValidationError("bucket partition must end with upper_bound=None (+inf)")

    for i in range(len(ordered) - 1):
        cur = ordered[i]
        nxt = ordered[i + 1]
        if cur.upper_bound is None or nxt.lower_bound is None:
            raise WeatherMarketValidationError("unbounded bucket allowed only at partition extremes")
        if cur.upper_bound != nxt.lower_bound:
            raise WeatherMarketValidationError(
                f"non-contiguous or overlapping buckets between {cur.bucket_id} (upper={cur.upper_bound}) "
                f"and {nxt.bucket_id} (lower={nxt.lower_bound})"
            )
    return ordered


def _coerce_forecast(
    raw: EnsembleModelForecast | Mapping[str, Any],
    decision_ts_ms: int,
    cfg: WeatherPricerConfig,
    *,
    expected_station: str | None = None,
    expected_metric: str | None = None,
    expected_target_date: str | None = None,
) -> tuple[EnsembleModelForecast, int, int]:
    if isinstance(raw, Mapping):
        try:
            fc = EnsembleModelForecast(**raw)
        except TypeError as exc:
            raise WeatherMarketValidationError(f"invalid EnsembleModelForecast: {exc}") from exc
    elif isinstance(raw, EnsembleModelForecast):
        fc = raw
    else:
        raise WeatherMarketValidationError("forecast must be EnsembleModelForecast or mapping")

    model = _strict_str(fc.model_name, "forecast.model_name").upper()
    station = _strict_str(fc.station_id, "forecast.station_id").upper()
    metric = _strict_str(fc.metric, "forecast.metric").upper()
    if metric not in _VALID_METRICS:
        raise WeatherMarketValidationError(f"unsupported weather metric: {metric!r}")
    target_date = _strict_str(fc.target_date_utc, "forecast.target_date_utc")
    if not _DATE_RE.match(target_date):
        raise WeatherMarketValidationError(f"target_date_utc must be YYYY-MM-DD (got {target_date!r})")

    if expected_station is not None and station != expected_station:
        raise WeatherMarketValidationError(
            f"forecast station {station} does not match market station {expected_station}"
        )
    if expected_metric is not None and metric != expected_metric:
        raise WeatherMarketValidationError(
            f"forecast metric {metric} does not match market metric {expected_metric}"
        )
    if expected_target_date is not None and target_date != expected_target_date:
        raise WeatherMarketValidationError(
            f"forecast target_date_utc {target_date} does not match market {expected_target_date}"
        )

    run_ts_ms = parse_utc_iso_to_ms(fc.forecast_run_utc, f"forecast[{model}].forecast_run_utc")
    avail_ts_ms = (
        run_ts_ms
        if fc.forecast_available_ts_ms is None
        else _strict_int(fc.forecast_available_ts_ms, f"forecast[{model}].forecast_available_ts_ms")
    )
    if avail_ts_ms < run_ts_ms:
        raise WeatherMarketValidationError(
            f"forecast[{model}] available_ts_ms {avail_ts_ms} < forecast_run_ts_ms {run_ts_ms}"
        )
    # STRICT causality: forecast run strictly BEFORE decision_ts_ms, availability <= decision_ts_ms
    if run_ts_ms >= decision_ts_ms:
        raise WeatherMarketValidationError(
            f"future or simultaneous forecast_run_utc rejected for {model}: {run_ts_ms} >= {decision_ts_ms}"
        )
    if avail_ts_ms > decision_ts_ms:
        raise WeatherMarketValidationError(
            f"unreleased forecast rejected for {model}: available {avail_ts_ms} > decision {decision_ts_ms}"
        )
    if decision_ts_ms - run_ts_ms > cfg.max_forecast_age_ms:
        raise WeatherMarketValidationError(
            f"stale forecast rejected for {model}: age {decision_ts_ms - run_ts_ms}ms > max {cfg.max_forecast_age_ms}ms"
        )

    if not isinstance(fc.member_values, (tuple, list)) or len(fc.member_values) < cfg.min_members_per_model:
        raise WeatherMarketValidationError(
            f"forecast[{model}] requires at least {cfg.min_members_per_model} ensemble members"
        )
    members = tuple(
        _strict_decimal(v, f"forecast[{model}].member_values[{i}]")
        for i, v in enumerate(fc.member_values)
    )
    weight = _strict_positive(fc.weight, f"forecast[{model}].weight")

    clean = EnsembleModelForecast(
        model_name=model,
        station_id=station,
        metric=metric,
        forecast_run_utc=fc.forecast_run_utc.strip(),
        target_date_utc=target_date,
        member_values=members,
        weight=weight,
        forecast_available_ts_ms=avail_ts_ms,
    )
    return clean, run_ts_ms, avail_ts_ms


def _coerce_market(
    raw: WeatherMarketSpec | Mapping[str, Any],
    decision_ts_ms: int,
    cfg: WeatherPricerConfig,
) -> WeatherMarketSpec:
    if isinstance(raw, Mapping):
        try:
            mkt = WeatherMarketSpec(**raw)
        except TypeError as exc:
            raise WeatherMarketValidationError(f"invalid WeatherMarketSpec: {exc}") from exc
    elif isinstance(raw, WeatherMarketSpec):
        mkt = raw
    else:
        raise WeatherMarketValidationError("market must be WeatherMarketSpec or mapping")

    mid = _strict_str(mkt.market_id, "market.market_id")
    station = _strict_str(mkt.station_id, "market.station_id").upper()
    metric = _strict_str(mkt.metric, "market.metric").upper()
    if metric not in _VALID_METRICS:
        raise WeatherMarketValidationError(f"unsupported metric: {metric!r}")
    venue = _strict_str(mkt.venue, "market.venue").lower()
    if venue not in _VALID_VENUES:
        raise WeatherMarketValidationError(f"unsupported venue: {venue!r}")
    tdate = _strict_str(mkt.target_date_utc, "market.target_date_utc")
    if not _DATE_RE.match(tdate):
        raise WeatherMarketValidationError(f"market.target_date_utc must be YYYY-MM-DD (got {tdate!r})")
    settlement_ts = _strict_int(mkt.settlement_ts_ms, "market.settlement_ts_ms", 1)
    if decision_ts_ms >= settlement_ts:
        raise WeatherMarketValidationError(
            f"market[{mid}] already settled or settling: decision_ts_ms {decision_ts_ms} >= {settlement_ts}"
        )
    if not isinstance(mkt.buckets, (tuple, list)):
        raise WeatherMarketValidationError("market.buckets must be a sequence")
    coerced_buckets = [_coerce_bucket(b, decision_ts_ms, cfg, expected_venue=venue) for b in mkt.buckets]
    ordered = tuple(_validate_partition(coerced_buckets))
    return WeatherMarketSpec(
        market_id=mid,
        station_id=station,
        metric=metric,
        venue=venue,
        target_date_utc=tdate,
        settlement_ts_ms=settlement_ts,
        buckets=ordered,
    )


# ---------------------------------------------------------------------------
# Ensemble Empirical Bucket Probabilities (Exact Conservation sum == 1)
# ---------------------------------------------------------------------------


def _value_in_bucket(val: Decimal, bucket: WeatherBucketQuote) -> bool:
    if bucket.lower_bound is not None and val < bucket.lower_bound:
        return False
    if bucket.upper_bound is not None and val >= bucket.upper_bound:
        return False
    return True


def compute_ensemble_bucket_probabilities(
    forecasts: Sequence[EnsembleModelForecast | Mapping[str, Any]],
    buckets: Sequence[WeatherBucketQuote | Mapping[str, Any]],
    decision_ts_ms: int,
    cfg: WeatherPricerConfig | None = None,
    *,
    expected_station: str | None = None,
    expected_metric: str | None = None,
    expected_target_date: str | None = None,
) -> dict[str, Any]:
    """Compute exact Decimal empirical ensemble probabilities summing to Decimal('1')."""
    decision_ts = _strict_int(decision_ts_ms, "decision_ts_ms")
    c = _validate_cfg(cfg)
    if not forecasts:
        raise WeatherMarketValidationError("at least one ensemble model forecast is required")

    coerced_buckets = [_coerce_bucket(b, decision_ts, c) for b in buckets]
    ordered_buckets = _validate_partition(coerced_buckets)

    coerced_models: list[tuple[EnsembleModelForecast, int, int]] = []
    seen_models: set[str] = set()
    ref_station = expected_station
    ref_metric = expected_metric
    ref_date = expected_target_date

    for raw_fc in forecasts:
        fc, run_ts, avail_ts = _coerce_forecast(
            raw_fc,
            decision_ts,
            c,
            expected_station=ref_station,
            expected_metric=ref_metric,
            expected_target_date=ref_date,
        )
        if fc.model_name in seen_models:
            raise WeatherMarketValidationError(f"duplicate forecast model_name: {fc.model_name}")
        seen_models.add(fc.model_name)
        ref_station = fc.station_id
        ref_metric = fc.metric
        ref_date = fc.target_date_utc
        coerced_models.append((fc, run_ts, avail_ts))

    with localcontext(_CTX):
        total_weight = sum((fc.weight for fc, _, _ in coerced_models), _ZERO)
        raw_probs: dict[str, Decimal] = {b.bucket_id: _ZERO for b in ordered_buckets}
        model_summaries: list[dict[str, Any]] = []
        total_members = 0
        weighted_mean = _ZERO

        for fc, run_ts, avail_ts in coerced_models:
            w_norm = fc.weight / total_weight
            n_mem = len(fc.member_values)
            total_members += n_mem
            model_mean = sum(fc.member_values, _ZERO) / _D(n_mem)
            weighted_mean += w_norm * model_mean
            counts = {b.bucket_id: 0 for b in ordered_buckets}
            for mv in fc.member_values:
                matched = False
                for b in ordered_buckets:
                    if _value_in_bucket(mv, b):
                        counts[b.bucket_id] += 1
                        matched = True
                        break
                if not matched:
                    raise WeatherMarketValidationError(f"member value {mv} failed to land in partition")
            for b in ordered_buckets:
                raw_probs[b.bucket_id] += w_norm * (_D(counts[b.bucket_id]) / _D(n_mem))
            model_summaries.append(
                {
                    "model_name": fc.model_name,
                    "forecast_run_utc": fc.forecast_run_utc,
                    "forecast_run_ts_ms": run_ts,
                    "forecast_available_ts_ms": avail_ts,
                    "forecast_age_ms": decision_ts - run_ts,
                    "member_count": n_mem,
                    "normalized_weight": w_norm,
                    "model_mean": model_mean,
                }
            )

        # Quantize to 1e-12 and apply exact conservation residual to highest-mass bucket
        # so sum(bucket_probs) == Decimal("1") holds bit-for-bit even for prime N (e.g. 31/51).
        quantized: dict[str, Decimal] = {}
        for b in ordered_buckets:
            q = raw_probs[b.bucket_id].quantize(_PROB_QUANT, rounding=ROUND_HALF_EVEN)
            if q < _ZERO:
                q = _ZERO
            quantized[b.bucket_id] = q

        residual = _ONE - sum(quantized.values(), _ZERO)
        if residual != _ZERO:
            mode_bid = max(
                (b.bucket_id for b in ordered_buckets),
                key=lambda bid: (quantized[bid], bid),
            )
            adjusted = quantized[mode_bid] + residual
            if adjusted < _ZERO or adjusted > _ONE:
                raise WeatherMarketValidationError("probability conservation residual out of bounds")
            quantized[mode_bid] = adjusted

        prob_sum = sum(quantized.values(), _ZERO)
        if prob_sum != _ONE:
            raise WeatherMarketValidationError(f"probability conservation failed: sum={prob_sum}")

        return {
            "station_id": ref_station,
            "metric": ref_metric,
            "target_date_utc": ref_date,
            "decision_ts_ms": decision_ts,
            "total_members": total_members,
            "ensemble_mean": weighted_mean,
            "bucket_probabilities": quantized,
            "probability_sum": prob_sum,
            "models": model_summaries,
        }


# ---------------------------------------------------------------------------
# Single-Market Pricer & Fractional Kelly Allocator
# ---------------------------------------------------------------------------


def price_weather_market(
    market: WeatherMarketSpec | Mapping[str, Any],
    forecasts: Sequence[EnsembleModelForecast | Mapping[str, Any]],
    decision_ts_ms: int,
    *,
    daily_deployed_usd: Decimal = _ZERO,
    cfg: WeatherPricerConfig | None = None,
) -> dict[str, Any]:
    """Price Polymarket/Kalshi weather buckets vs NOAA/ECMWF ensemble and size via fractional Kelly."""
    decision_ts = _strict_int(decision_ts_ms, "decision_ts_ms")
    c = _validate_cfg(cfg)
    deployed = _strict_nonneg(daily_deployed_usd, "daily_deployed_usd")
    mkt = _coerce_market(market, decision_ts, c)

    ens = compute_ensemble_bucket_probabilities(
        forecasts,
        mkt.buckets,
        decision_ts,
        c,
        expected_station=mkt.station_id,
        expected_metric=mkt.metric,
        expected_target_date=mkt.target_date_utc,
    )
    probs: dict[str, Decimal] = ens["bucket_probabilities"]

    with localcontext(_CTX):
        candidates: list[dict[str, Any]] = []
        bucket_evaluations: list[dict[str, Any]] = []

        for b in mkt.buckets:
            p_yes = probs[b.bucket_id]
            p_no = _ONE - p_yes
            yes_edge = p_yes - b.yes_ask - b.yes_fee
            no_edge = p_no - b.no_ask - b.no_fee

            if yes_edge >= no_edge:
                best_side = "BUY_YES"
                p_win = p_yes
                ask = b.yes_ask
                fee = b.yes_fee
                edge = yes_edge
                liq = b.yes_liquidity_usd
            else:
                best_side = "BUY_NO"
                p_win = p_no
                ask = b.no_ask
                fee = b.no_fee
                edge = no_edge
                liq = b.no_liquidity_usd

            total_cost = ask + fee
            if edge >= c.min_edge and total_cost < _ONE and liq >= c.min_liquidity_usd:
                full_kelly = edge / (_ONE - total_cost)
                frac_kelly = c.kelly_fraction * full_kelly
                raw_size_usd = c.bankroll_usd * frac_kelly
                liq_capped_usd = min(raw_size_usd, liq * c.max_liquidity_take_pct, c.per_bucket_cap_usd)
                qualifies = True
                skip_reason = None
            else:
                full_kelly = _ZERO
                frac_kelly = _ZERO
                raw_size_usd = _ZERO
                liq_capped_usd = _ZERO
                qualifies = False
                if total_cost >= _ONE:
                    skip_reason = "COST_EXCEEDS_PAYOUT"
                elif edge < c.min_edge:
                    skip_reason = "EDGE_BELOW_MIN_THRESHOLD"
                else:
                    skip_reason = "LIQUIDITY_BELOW_MIN_THRESHOLD"

            ev_row = {
                "bucket_id": b.bucket_id,
                "lower_bound": b.lower_bound,
                "upper_bound": b.upper_bound,
                "p_ens": p_yes,
                "yes_ask": b.yes_ask,
                "no_ask": b.no_ask,
                "yes_fee": b.yes_fee,
                "no_fee": b.no_fee,
                "yes_edge": yes_edge,
                "no_edge": no_edge,
                "best_side": best_side,
                "best_p_win": p_win,
                "best_ask": ask,
                "best_fee": fee,
                "best_edge": edge,
                "best_liquidity_usd": liq,
                "full_kelly_fraction": full_kelly,
                "fractional_kelly": frac_kelly,
                "uncapped_kelly_usd": raw_size_usd,
                "qualifies": qualifies,
                "skip_reason": skip_reason,
            }
            bucket_evaluations.append(ev_row)
            if qualifies:
                candidates.append(
                    {
                        **ev_row,
                        "pre_market_cap_usd": liq_capped_usd,
                    }
                )

        # Deterministic greedy allocation by descending net edge, then bucket_id
        candidates.sort(key=lambda r: (-r["best_edge"], r["bucket_id"]))

        market_remaining = c.per_market_cap_usd
        day_remaining = max(_ZERO, c.per_day_cap_usd - deployed)
        actionable_trades: list[dict[str, Any]] = []
        total_market_stake_usd = _ZERO
        total_expected_profit_usd = _ZERO

        for cand in candidates:
            allowed = min(cand["pre_market_cap_usd"], market_remaining, day_remaining)
            stake_usd = allowed.quantize(_USD_QUANT, rounding=ROUND_HALF_EVEN)
            if stake_usd > allowed:
                stake_usd = allowed
            if stake_usd <= _ZERO:
                continue
            cost_per_share = cand["best_ask"] + cand["best_fee"]
            shares = stake_usd / cost_per_share
            expected_profit = shares * cand["best_edge"]
            market_remaining -= stake_usd
            day_remaining -= stake_usd
            total_market_stake_usd += stake_usd
            total_expected_profit_usd += expected_profit
            actionable_trades.append(
                {
                    "market_id": mkt.market_id,
                    "station_id": mkt.station_id,
                    "venue": mkt.venue,
                    "bucket_id": cand["bucket_id"],
                    "side": cand["best_side"],
                    "p_ens": cand["p_ens"],
                    "p_win": cand["best_p_win"],
                    "ask": cand["best_ask"],
                    "fee": cand["best_fee"],
                    "net_edge": cand["best_edge"],
                    "full_kelly_fraction": cand["full_kelly_fraction"],
                    "fractional_kelly": cand["fractional_kelly"],
                    "stake_usd": stake_usd,
                    "shares": shares,
                    "expected_profit_usd": expected_profit,
                }
            )

        report: dict[str, Any] = {
            "schema": SCHEMA,
            "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE,
            "market_id": mkt.market_id,
            "station_id": mkt.station_id,
            "metric": mkt.metric,
            "venue": mkt.venue,
            "target_date_utc": mkt.target_date_utc,
            "decision_ts_ms": decision_ts,
            "settlement_ts_ms": mkt.settlement_ts_ms,
            "ensemble": ens,
            "bucket_evaluations": bucket_evaluations,
            "actionable_trades": actionable_trades,
            "total_market_stake_usd": total_market_stake_usd,
            "total_expected_profit_usd": total_expected_profit_usd,
            "daily_deployed_before_usd": deployed,
            "daily_deployed_after_usd": deployed + total_market_stake_usd,
            "per_market_cap_usd": c.per_market_cap_usd,
            "per_day_cap_usd": c.per_day_cap_usd,
        }
        report["snapshot_sha256"] = _sha256_canonical(report)
        return report


def evaluate_daily_weather_slate(
    markets_with_forecasts: Sequence[
        tuple[WeatherMarketSpec | Mapping[str, Any], Sequence[EnsembleModelForecast | Mapping[str, Any]]]
    ],
    decision_ts_ms: int,
    *,
    cfg: WeatherPricerConfig | None = None,
) -> dict[str, Any]:
    """Evaluate a multi-market daily slate while enforcing the strict per-day USD cap."""
    decision_ts = _strict_int(decision_ts_ms, "decision_ts_ms")
    c = _validate_cfg(cfg)
    if not markets_with_forecasts:
        raise WeatherMarketValidationError("markets_with_forecasts must be non-empty")

    daily_deployed = _ZERO
    market_reports: list[dict[str, Any]] = []
    all_trades: list[dict[str, Any]] = []
    seen_market_ids: set[str] = set()

    for mkt, fcs in markets_with_forecasts:
        rep = price_weather_market(
            mkt,
            fcs,
            decision_ts,
            daily_deployed_usd=daily_deployed,
            cfg=c,
        )
        mid = rep["market_id"]
        if mid in seen_market_ids:
            raise WeatherMarketValidationError(f"duplicate market_id in daily slate: {mid}")
        seen_market_ids.add(mid)
        daily_deployed = rep["daily_deployed_after_usd"]
        market_reports.append(rep)
        all_trades.extend(rep["actionable_trades"])

    slate: dict[str, Any] = {
        "schema": SCHEMA,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "decision_ts_ms": decision_ts,
        "market_count": len(market_reports),
        "total_daily_stake_usd": daily_deployed,
        "per_day_cap_usd": c.per_day_cap_usd,
        "actionable_trade_count": len(all_trades),
        "actionable_trades": all_trades,
        "markets": market_reports,
    }
    slate["snapshot_sha256"] = _sha256_canonical(slate)
    return slate


# ---------------------------------------------------------------------------
# Brier Score & Calibration Skill Tracker
# ---------------------------------------------------------------------------


def _validate_prob_dist(probs: Mapping[str, Any], label: str) -> dict[str, Decimal]:
    if not isinstance(probs, Mapping) or len(probs) < 2:
        raise WeatherMarketValidationError(f"{label} must be a mapping with at least 2 buckets")
    out: dict[str, Decimal] = {}
    for k, v in probs.items():
        bid = _strict_str(k, f"{label}.bucket_id")
        out[bid] = _strict_unit(v, f"{label}[{bid}]")
    total = sum(out.values(), _ZERO)
    if abs(total - _ONE) > _D("1e-9"):
        raise WeatherMarketValidationError(f"{label} probabilities must sum to 1 (got {total})")
    return out


def compute_brier_score_report(
    records: Sequence[ResolvedWeatherMarket | Mapping[str, Any]],
) -> dict[str, Any]:
    """Compute exact Decimal ensemble & market Brier scores and Brier Skill Score (BSS)."""
    if not records:
        raise WeatherMarketValidationError("at least one resolved weather market is required")

    with localcontext(_CTX):
        ens_per_bucket_scores: list[Decimal] = []
        mkt_per_bucket_scores: list[Decimal] = []
        ens_multiclass_scores: list[Decimal] = []
        mkt_multiclass_scores: list[Decimal] = []
        per_market: list[dict[str, Any]] = []

        for idx, raw in enumerate(records):
            if isinstance(raw, Mapping):
                try:
                    rec = ResolvedWeatherMarket(**raw)
                except TypeError as exc:
                    raise WeatherMarketValidationError(f"invalid ResolvedWeatherMarket[{idx}]: {exc}") from exc
            elif isinstance(raw, ResolvedWeatherMarket):
                rec = raw
            else:
                raise WeatherMarketValidationError("record must be ResolvedWeatherMarket or mapping")

            mid = _strict_str(rec.market_id, f"record[{idx}].market_id")
            station = _strict_str(rec.station_id, f"record[{idx}].station_id").upper()
            win_bid = _strict_str(rec.winning_bucket_id, f"record[{idx}].winning_bucket_id")
            resolved_ts = _strict_int(rec.resolved_ts_ms, f"record[{idx}].resolved_ts_ms")
            p_ens = _validate_prob_dist(rec.ensemble_probs, f"record[{idx}].ensemble_probs")
            p_mkt = _validate_prob_dist(rec.market_probs, f"record[{idx}].market_probs")
            if set(p_ens.keys()) != set(p_mkt.keys()):
                raise WeatherMarketValidationError(f"record[{idx}] ensemble and market bucket keys mismatch")
            if win_bid not in p_ens:
                raise WeatherMarketValidationError(
                    f"record[{idx}] winning_bucket_id {win_bid!r} not in bucket probabilities"
                )

            k = _D(len(p_ens))
            ens_mc = _ZERO
            mkt_mc = _ZERO
            for bid in sorted(p_ens):
                y = _ONE if bid == win_bid else _ZERO
                e_diff = p_ens[bid] - y
                m_diff = p_mkt[bid] - y
                ens_mc += e_diff * e_diff
                mkt_mc += m_diff * m_diff

            ens_pb = ens_mc / k
            mkt_pb = mkt_mc / k
            ens_per_bucket_scores.append(ens_pb)
            mkt_per_bucket_scores.append(mkt_pb)
            ens_multiclass_scores.append(ens_mc)
            mkt_multiclass_scores.append(mkt_mc)
            per_market.append(
                {
                    "market_id": mid,
                    "station_id": station,
                    "winning_bucket_id": win_bid,
                    "resolved_ts_ms": resolved_ts,
                    "ensemble_brier_per_bucket": ens_pb,
                    "market_brier_per_bucket": mkt_pb,
                    "ensemble_brier_multiclass": ens_mc,
                    "market_brier_multiclass": mkt_mc,
                }
            )

        n = _D(len(records))
        mean_ens_pb = sum(ens_per_bucket_scores, _ZERO) / n
        mean_mkt_pb = sum(mkt_per_bucket_scores, _ZERO) / n
        mean_ens_mc = sum(ens_multiclass_scores, _ZERO) / n
        mean_mkt_mc = sum(mkt_multiclass_scores, _ZERO) / n
        if mean_mkt_pb > _ZERO:
            bss = _ONE - (mean_ens_pb / mean_mkt_pb)
        else:
            bss = _ZERO if mean_ens_pb == _ZERO else _D("-1")

        return {
            "market_count": len(records),
            "ensemble_brier_per_bucket": mean_ens_pb,
            "market_brier_per_bucket": mean_mkt_pb,
            "ensemble_brier_multiclass": mean_ens_mc,
            "market_brier_multiclass": mean_mkt_mc,
            "brier_skill_score": bss,
            "beats_market_calibration": bool(bss > _ZERO),
            "markets": per_market,
        }


class WeatherBrierTracker:
    """Append-only deterministic Brier score tracker for resolved weather markets."""

    def __init__(self) -> None:
        self._records: list[ResolvedWeatherMarket] = []

    def record(self, resolved: ResolvedWeatherMarket | Mapping[str, Any]) -> None:
        if isinstance(resolved, Mapping):
            rec = ResolvedWeatherMarket(**resolved)
        elif isinstance(resolved, ResolvedWeatherMarket):
            rec = resolved
        else:
            raise WeatherMarketValidationError("resolved must be ResolvedWeatherMarket or mapping")
        # Validate eagerly before appending
        compute_brier_score_report([rec])
        self._records.append(rec)

    @property
    def count(self) -> int:
        return len(self._records)

    def summary(self) -> dict[str, Any]:
        return compute_brier_score_report(self._records)


# ---------------------------------------------------------------------------
# Snapshot Verification & Causal prefix_sha256 Proof
# ---------------------------------------------------------------------------


def verify_weather_snapshot(report: Mapping[str, Any]) -> bool:
    """Verify snapshot_sha256 in constant time."""
    expected = report.get("snapshot_sha256")
    if not isinstance(expected, str) or len(expected) != 64:
        return False
    try:
        actual = _sha256_canonical(report)
    except WeatherMarketValidationError:
        return False
    return hmac.compare_digest(expected, actual)


def causal_weather_series(
    frames: Sequence[Mapping[str, Any]],
    *,
    cfg: WeatherPricerConfig | None = None,
) -> list[str]:
    """Run causal step-by-step weather pricing returning snapshot_sha256 per frame."""
    if not frames:
        raise WeatherMarketValidationError("frames must be non-empty")
    out: list[str] = []
    prev_ts: int | None = None
    for idx, fr in enumerate(frames):
        ts = _strict_int(fr["decision_ts_ms"], f"frames[{idx}].decision_ts_ms")
        if prev_ts is not None and ts < prev_ts:
            raise WeatherMarketValidationError(f"frames must be non-decreasing in decision_ts_ms at index {idx}")
        prev_ts = ts
        rep = price_weather_market(
            fr["market"],
            fr["forecasts"],
            ts,
            daily_deployed_usd=fr.get("daily_deployed_usd", _ZERO),
            cfg=cfg,
        )
        out.append(rep["snapshot_sha256"])
    return out


def build_offline_sample_timeline(base_ts_ms: int = SAMPLE_DECISION_TS_MS) -> list[dict[str, Any]]:
    """Deterministic 6-frame offline timeline for I2 weather causal prefix_sha256 proofs."""
    frames: list[dict[str, Any]] = []
    settlement_ts = base_ts_ms + 12 * 3_600_000
    gfs_shifts = [_D("0"), _D("0.5"), _D("1.0"), _D("1.5"), _D("-0.5"), _D("0.2")]

    for i, shift in enumerate(gfs_shifts):
        now = base_ts_ms + i * 30 * 60_000  # 30-minute decision steps
        run_ts = now - 4 * 3_600_000
        run_iso = _ms_to_utc_iso(run_ts)
        avail_ts = run_ts + 3 * 3_600_000
        gfs_members = tuple(_D(str(68 + (k % 8))) + shift for k in range(31))
        ecmwf_members = tuple(_D(str(69 + (k % 7))) + shift for k in range(51))

        buckets = (
            WeatherBucketQuote(
                bucket_id="lt_70",
                venue="polymarket",
                lower_bound=None,
                upper_bound=_D("70"),
                yes_ask=_D("0.18"),
                no_ask=_D("0.84"),
                yes_liquidity_usd=_D("800"),
                no_liquidity_usd=_D("800"),
                yes_fee=_D("0.01"),
                no_fee=_D("0.01"),
                quote_ts_ms=now - 5_000,
            ),
            WeatherBucketQuote(
                bucket_id="70_to_74",
                venue="polymarket",
                lower_bound=_D("70"),
                upper_bound=_D("74"),
                yes_ask=_D("0.38"),
                no_ask=_D("0.64"),
                yes_liquidity_usd=_D("1200"),
                no_liquidity_usd=_D("1200"),
                yes_fee=_D("0.01"),
                no_fee=_D("0.01"),
                quote_ts_ms=now - 5_000,
            ),
            WeatherBucketQuote(
                bucket_id="ge_74",
                venue="polymarket",
                lower_bound=_D("74"),
                upper_bound=None,
                yes_ask=_D("0.44"),
                no_ask=_D("0.58"),
                yes_liquidity_usd=_D("900"),
                no_liquidity_usd=_D("900"),
                yes_fee=_D("0.01"),
                no_fee=_D("0.01"),
                quote_ts_ms=now - 5_000,
            ),
        )
        market = WeatherMarketSpec(
            market_id=f"KNYC_TMAX_20261129_{i}",
            station_id="KNYC",
            metric="TMAX_F",
            venue="polymarket",
            target_date_utc="2026-11-29",
            settlement_ts_ms=settlement_ts,
            buckets=buckets,
        )
        forecasts = (
            EnsembleModelForecast(
                model_name="NOAA_GFS",
                station_id="KNYC",
                metric="TMAX_F",
                forecast_run_utc=run_iso,
                target_date_utc="2026-11-29",
                member_values=gfs_members,
                weight=_D("0.45"),
                forecast_available_ts_ms=avail_ts,
            ),
            EnsembleModelForecast(
                model_name="ECMWF_ENS",
                station_id="KNYC",
                metric="TMAX_F",
                forecast_run_utc=run_iso,
                target_date_utc="2026-11-29",
                member_values=ecmwf_members,
                weight=_D("0.55"),
                forecast_available_ts_ms=avail_ts,
            ),
        )
        frames.append(
            {
                "decision_ts_ms": now,
                "market": market,
                "forecasts": forecasts,
                "daily_deployed_usd": _ZERO,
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


def _retime_and_mutate_weather_frame(
    frame: Mapping[str, Any],
    new_ts: int,
    rng: random.Random,
    *,
    mutate: bool,
    negate: bool,
) -> dict[str, Any]:
    mkt: WeatherMarketSpec = frame["market"]
    delta = new_ts - frame["decision_ts_ms"]
    temp_shift = _D("-4.0") if negate else (_D(str(rng.randint(1, 3))) if mutate else _ZERO)
    new_buckets = tuple(
        WeatherBucketQuote(
            bucket_id=b.bucket_id,
            venue=b.venue,
            lower_bound=b.lower_bound,
            upper_bound=b.upper_bound,
            yes_ask=b.yes_ask,
            no_ask=b.no_ask,
            yes_liquidity_usd=b.yes_liquidity_usd,
            no_liquidity_usd=b.no_liquidity_usd,
            yes_fee=b.yes_fee,
            no_fee=b.no_fee,
            quote_ts_ms=new_ts - 5_000,
        )
        for b in mkt.buckets
    )
    new_mkt = WeatherMarketSpec(
        market_id=mkt.market_id,
        station_id=mkt.station_id,
        metric=mkt.metric,
        venue=mkt.venue,
        target_date_utc=mkt.target_date_utc,
        settlement_ts_ms=max(mkt.settlement_ts_ms + max(0, delta), new_ts + 4 * 3_600_000),
        buckets=new_buckets,
    )
    run_ts = new_ts - 4 * 3_600_000
    run_iso = _ms_to_utc_iso(run_ts)
    avail_ts = run_ts + 3 * 3_600_000
    new_fcs = tuple(
        EnsembleModelForecast(
            model_name=fc.model_name,
            station_id=fc.station_id,
            metric=fc.metric,
            forecast_run_utc=run_iso,
            target_date_utc=fc.target_date_utc,
            member_values=tuple(v + temp_shift for v in fc.member_values),
            weight=fc.weight,
            forecast_available_ts_ms=avail_ts,
        )
        for fc in frame["forecasts"]
    )
    return {
        "decision_ts_ms": new_ts,
        "market": new_mkt,
        "forecasts": new_fcs,
        "daily_deployed_usd": frame.get("daily_deployed_usd", _ZERO),
    }


def prove_causality(
    timeline_frames: Sequence[Mapping[str, Any]] | None = None,
    *,
    cuts: Sequence[int] | None = None,
    seed: int = 0,
    cfg: WeatherPricerConfig | None = None,
    fn: Callable[[Sequence[Mapping[str, Any]]], Sequence[str]] | None = None,
) -> dict[str, Any]:
    """Prove bit-for-bit prefix_sha256 causal invariance across 5 suffix perturbations."""
    rows = list(build_offline_sample_timeline() if timeline_frames is None else timeline_frames)
    if len(rows) < 2:
        raise WeatherMarketValidationError("prove_causality requires at least 2 timeline frames")
    seed_i = _strict_int(seed, "seed", 0)
    boundaries = (
        list(range(1, len(rows)))
        if cuts is None
        else sorted({_strict_int(c, "cut", 1, len(rows) - 1) for c in cuts})
    )
    if not boundaries:
        raise WeatherMarketValidationError("at least one valid cut in [1, n-1] is required")

    signal_fn: Callable[[Sequence[Mapping[str, Any]]], Sequence[str]] = (
        fn if fn is not None else (lambda seq: causal_weather_series(seq, cfg=cfg))
    )
    baseline = list(signal_fn(rows))
    if len(baseline) != len(rows):
        raise WeatherMarketValidationError("signal_fn output length must match input frame count")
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
                _retime_and_mutate_weather_frame(
                    fr, cut_ts + k * 30 * 60_000, rng, mutate=mutate, negate=negate
                )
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


# ---------------------------------------------------------------------------
# Wave 49-W2B additive extensions: Polymarket + Kalshi public API parsers,
# NOAA GFS / NOAA NBM / ECMWF temperature + precipitation ensemble adapters,
# venue fee & spread models, and optional pluggable public fetch orchestrator
# (zero network imports inside this module — pure dependency-injected transport)
# ---------------------------------------------------------------------------
PUBLIC_WEATHER_API_ENDPOINTS: Mapping[str, str] = {
    "polymarket_gamma_markets": "https://gamma-api.polymarket.com/markets",
    "polymarket_clob_book": "https://clob.polymarket.com/book",
    "kalshi_public_markets": "https://api.elections.kalshi.com/trade-api/v2/markets",
    "noaa_gfs_open_meteo": "https://ensemble-api.open-meteo.com/v1/ensemble?models=gfs_seamless",
    "noaa_nbm_open_meteo": "https://ensemble-api.open-meteo.com/v1/ensemble?models=ncep_nbm_conus",
    "ecmwf_ifs_open_meteo": "https://ensemble-api.open-meteo.com/v1/ensemble?models=ecmwf_ifs025",
}

SUPPORTED_ENSEMBLE_MODELS: frozenset[str] = frozenset({
    "NOAA_GFS",
    "NOAA_NBM",
    "ECMWF_ENS",
    "ECMWF_IFS",
})

KALSHI_TAKER_FEE_MULT: Decimal = _D("0.07")
KALSHI_MAKER_FEE_MULT: Decimal = _D("0.0175")
_CENT: Decimal = _D("0.01")
_HUNDRED: Decimal = _D("100")
_BPS: Decimal = _D("10000")


def compute_kalshi_fee_per_contract(price: Decimal, *, is_maker: bool = False) -> Decimal:
    """Exact Decimal Kalshi fee schedule per $1 binary contract:
    ``ceil(mult * P * (1 - P) * 100) / 100`` (taker mult 0.07, maker mult 0.0175)."""
    p = _strict_open_unit(price, "kalshi.price")
    if type(is_maker) is not bool:
        raise WeatherMarketValidationError("is_maker must be a strict bool")
    mult = KALSHI_MAKER_FEE_MULT if is_maker else KALSHI_TAKER_FEE_MULT
    with localcontext(_CTX):
        raw = mult * p * (_ONE - p)
        return raw.quantize(_CENT, rounding=ROUND_CEILING)


def compute_polymarket_spread_and_fee(
    yes_bid: Decimal,
    yes_ask: Decimal,
    *,
    taker_fee_bp: Decimal = _ZERO,
) -> dict[str, Decimal]:
    """Exact Decimal executable ask, bid-ask spread, and per-share fee for Polymarket CLOB."""
    bid = _strict_open_unit(yes_bid, "polymarket.yes_bid")
    ask = _strict_open_unit(yes_ask, "polymarket.yes_ask")
    if bid >= ask:
        raise WeatherMarketValidationError("polymarket requires yes_bid < yes_ask")
    fee_bp = _strict_nonneg(taker_fee_bp, "polymarket.taker_fee_bp")
    if fee_bp >= _BPS:
        raise WeatherMarketValidationError("polymarket taker_fee_bp must be < 10000")
    with localcontext(_CTX):
        spread = ask - bid
        mid = (ask + bid) / _D("2")
        fee_per_share = ask * (fee_bp / _BPS)
        no_ask = _ONE - bid
        no_fee = no_ask * (fee_bp / _BPS)
        return {
            "yes_bid": bid,
            "yes_ask": ask,
            "yes_mid": mid,
            "spread": spread,
            "half_spread": spread / _D("2"),
            "yes_fee": fee_per_share,
            "no_ask": no_ask,
            "no_fee": no_fee,
        }


def parse_polymarket_weather_payload(
    payload: Mapping[str, Any],
    *,
    decision_ts_ms: int,
    cfg: WeatherPricerConfig | None = None,
) -> WeatherMarketSpec:
    """Normalize a public Polymarket Gamma/CLOB weather market JSON dict into ``WeatherMarketSpec``."""
    if not isinstance(payload, Mapping):
        raise WeatherMarketValidationError("polymarket payload must be a mapping")
    c = _validate_cfg(cfg)
    raw_buckets = payload.get("buckets")
    if not isinstance(raw_buckets, (list, tuple)) or len(raw_buckets) < 2:
        raise WeatherMarketValidationError("polymarket payload requires >= 2 buckets")
    taker_fee_bp = _strict_nonneg(payload.get("taker_fee_bp", _ZERO), "polymarket.taker_fee_bp")
    parsed_buckets: list[WeatherBucketQuote] = []
    for item in raw_buckets:
        if not isinstance(item, Mapping):
            raise WeatherMarketValidationError("polymarket bucket entry must be a mapping")
        bid = _strict_open_unit(item["yes_bid"], "polymarket.yes_bid")
        ask = _strict_open_unit(item["yes_ask"], "polymarket.yes_ask")
        spread_info = compute_polymarket_spread_and_fee(bid, ask, taker_fee_bp=taker_fee_bp)
        no_ask = _strict_open_unit(item.get("no_ask", spread_info["no_ask"]), "polymarket.no_ask")
        parsed_buckets.append(
            WeatherBucketQuote(
                bucket_id=_strict_str(item["bucket_id"], "polymarket.bucket_id"),
                venue="polymarket",
                lower_bound=None if item.get("lower_bound") is None else _strict_decimal(item["lower_bound"], "lower_bound"),
                upper_bound=None if item.get("upper_bound") is None else _strict_decimal(item["upper_bound"], "upper_bound"),
                yes_ask=ask,
                no_ask=no_ask,
                yes_liquidity_usd=_strict_nonneg(item["yes_liquidity_usd"], "yes_liquidity_usd"),
                no_liquidity_usd=_strict_nonneg(item["no_liquidity_usd"], "no_liquidity_usd"),
                yes_fee=_strict_nonneg(item.get("yes_fee", spread_info["yes_fee"]), "yes_fee"),
                no_fee=_strict_nonneg(item.get("no_fee", spread_info["no_fee"]), "no_fee"),
                quote_ts_ms=_strict_int(item["quote_ts_ms"], "quote_ts_ms"),
            )
        )
    spec = WeatherMarketSpec(
        market_id=_strict_str(payload["market_id"], "market_id"),
        station_id=_strict_str(payload["station_id"], "station_id").upper(),
        metric=_strict_str(payload["metric"], "metric").upper(),
        venue="polymarket",
        target_date_utc=_strict_str(payload["target_date_utc"], "target_date_utc"),
        settlement_ts_ms=_strict_int(payload["settlement_ts_ms"], "settlement_ts_ms", 1),
        buckets=tuple(parsed_buckets),
    )
    return _coerce_market(spec, decision_ts_ms, c)


def parse_kalshi_weather_payload(
    payload: Mapping[str, Any],
    *,
    decision_ts_ms: int,
    cfg: WeatherPricerConfig | None = None,
) -> WeatherMarketSpec:
    """Normalize a public Kalshi v2 weather series payload (prices in cents 1..99) into ``WeatherMarketSpec``."""
    if not isinstance(payload, Mapping):
        raise WeatherMarketValidationError("kalshi payload must be a mapping")
    c = _validate_cfg(cfg)
    raw_markets = payload.get("markets")
    if not isinstance(raw_markets, (list, tuple)) or len(raw_markets) < 2:
        raise WeatherMarketValidationError("kalshi payload requires >= 2 bucket markets")
    is_maker = bool(payload.get("is_maker", False))
    parsed_buckets: list[WeatherBucketQuote] = []
    with localcontext(_CTX):
        for item in raw_markets:
            if not isinstance(item, Mapping):
                raise WeatherMarketValidationError("kalshi bucket entry must be a mapping")
            yes_ask_cents = _strict_int(item["yes_ask_cents"], "kalshi.yes_ask_cents", 1, 99)
            no_ask_cents = _strict_int(item["no_ask_cents"], "kalshi.no_ask_cents", 1, 99)
            yes_bid_cents = _strict_int(item.get("yes_bid_cents", max(1, yes_ask_cents - 1)), "kalshi.yes_bid_cents", 0, 99)
            if yes_bid_cents >= yes_ask_cents:
                raise WeatherMarketValidationError("kalshi requires yes_bid_cents < yes_ask_cents")
            yes_ask = _D(yes_ask_cents) / _HUNDRED
            no_ask = _D(no_ask_cents) / _HUNDRED
            yes_fee = compute_kalshi_fee_per_contract(yes_ask, is_maker=is_maker)
            no_fee = compute_kalshi_fee_per_contract(no_ask, is_maker=is_maker)
            parsed_buckets.append(
                WeatherBucketQuote(
                    bucket_id=_strict_str(item["ticker"], "kalshi.ticker"),
                    venue="kalshi",
                    lower_bound=None if item.get("lower_bound") is None else _strict_decimal(item["lower_bound"], "lower_bound"),
                    upper_bound=None if item.get("upper_bound") is None else _strict_decimal(item["upper_bound"], "upper_bound"),
                    yes_ask=yes_ask,
                    no_ask=no_ask,
                    yes_liquidity_usd=_strict_nonneg(item["yes_liquidity_usd"], "yes_liquidity_usd"),
                    no_liquidity_usd=_strict_nonneg(item["no_liquidity_usd"], "no_liquidity_usd"),
                    yes_fee=yes_fee,
                    no_fee=no_fee,
                    quote_ts_ms=_strict_int(item["quote_ts_ms"], "quote_ts_ms"),
                )
            )
    spec = WeatherMarketSpec(
        market_id=_strict_str(payload["event_ticker"], "event_ticker"),
        station_id=_strict_str(payload["station_id"], "station_id").upper(),
        metric=_strict_str(payload["metric"], "metric").upper(),
        venue="kalshi",
        target_date_utc=_strict_str(payload["target_date_utc"], "target_date_utc"),
        settlement_ts_ms=_strict_int(payload["settlement_ts_ms"], "settlement_ts_ms", 1),
        buckets=tuple(parsed_buckets),
    )
    return _coerce_market(spec, decision_ts_ms, c)


def parse_ensemble_forecast_payload(
    payload: Mapping[str, Any],
    *,
    decision_ts_ms: int,
    cfg: WeatherPricerConfig | None = None,
) -> EnsembleModelForecast:
    """Normalize a NOAA GFS / NOAA NBM / ECMWF open ensemble JSON dict into ``EnsembleModelForecast``."""
    if not isinstance(payload, Mapping):
        raise WeatherMarketValidationError("ensemble payload must be a mapping")
    c = _validate_cfg(cfg)
    model_name = _strict_str(payload["model_name"], "model_name").upper()
    if model_name not in SUPPORTED_ENSEMBLE_MODELS:
        raise WeatherMarketValidationError(f"unsupported ensemble model: {model_name!r}")
    raw_members = payload.get("member_values")
    if not isinstance(raw_members, (list, tuple)) or not raw_members:
        raise WeatherMarketValidationError("ensemble payload requires non-empty member_values")
    fc = EnsembleModelForecast(
        model_name=model_name,
        station_id=_strict_str(payload["station_id"], "station_id").upper(),
        metric=_strict_str(payload["metric"], "metric").upper(),
        forecast_run_utc=_strict_str(payload["forecast_run_utc"], "forecast_run_utc"),
        target_date_utc=_strict_str(payload["target_date_utc"], "target_date_utc"),
        member_values=tuple(_strict_decimal(v, f"member_values[{i}]") for i, v in enumerate(raw_members)),
        weight=_strict_positive(payload.get("weight", _ONE), "weight"),
        forecast_available_ts_ms=(
            None
            if payload.get("forecast_available_ts_ms") is None
            else _strict_int(payload["forecast_available_ts_ms"], "forecast_available_ts_ms")
        ),
    )
    clean, _, _ = _coerce_forecast(fc, decision_ts_ms, c)
    return clean


def build_multi_venue_weather_fixtures(
    decision_ts_ms: int = SAMPLE_DECISION_TS_MS,
) -> list[tuple[WeatherMarketSpec, tuple[EnsembleModelForecast, ...]]]:
    """Deterministic multi-venue (Polymarket + Kalshi) & multi-metric (temperature + precipitation)
    offline fixtures pairing NOAA GFS, NOAA NBM, and ECMWF open ensembles."""
    t = _strict_int(decision_ts_ms, "decision_ts_ms")
    run_ts = t - 4 * 3_600_000
    run_iso = _ms_to_utc_iso(run_ts)
    avail_ts = run_ts + 3 * 3_600_000
    settlement_ts = t + 12 * 3_600_000

    # 1. Polymarket KNYC Daily Max Temperature (F)
    poly_nyc = parse_polymarket_weather_payload(
        {
            "market_id": "POLY_KNYC_TMAX_20261129",
            "station_id": "KNYC",
            "metric": "TMAX_F",
            "target_date_utc": "2026-11-29",
            "settlement_ts_ms": settlement_ts,
            "taker_fee_bp": _D("20"),
            "buckets": [
                {"bucket_id": "lt_70", "lower_bound": None, "upper_bound": "70", "yes_bid": "0.14", "yes_ask": "0.16", "no_ask": "0.86", "yes_liquidity_usd": "900", "no_liquidity_usd": "900", "quote_ts_ms": t - 5_000},
                {"bucket_id": "70_to_74", "lower_bound": "70", "upper_bound": "74", "yes_bid": "0.35", "yes_ask": "0.37", "no_ask": "0.65", "yes_liquidity_usd": "1400", "no_liquidity_usd": "1400", "quote_ts_ms": t - 5_000},
                {"bucket_id": "ge_74", "lower_bound": "74", "upper_bound": None, "yes_bid": "0.45", "yes_ask": "0.47", "no_ask": "0.55", "yes_liquidity_usd": "1100", "no_liquidity_usd": "1100", "quote_ts_ms": t - 5_000},
            ],
        },
        decision_ts_ms=t,
    )
    nyc_fcs = (
        parse_ensemble_forecast_payload(
            {"model_name": "NOAA_GFS", "station_id": "KNYC", "metric": "TMAX_F", "forecast_run_utc": run_iso, "target_date_utc": "2026-11-29", "forecast_available_ts_ms": avail_ts, "weight": "0.35", "member_values": [str(71 + (k % 3)) for k in range(31)]},
            decision_ts_ms=t,
        ),
        parse_ensemble_forecast_payload(
            {"model_name": "NOAA_NBM", "station_id": "KNYC", "metric": "TMAX_F", "forecast_run_utc": run_iso, "target_date_utc": "2026-11-29", "forecast_available_ts_ms": avail_ts, "weight": "0.30", "member_values": [str(71 + (k % 3)) for k in range(31)]},
            decision_ts_ms=t,
        ),
        parse_ensemble_forecast_payload(
            {"model_name": "ECMWF_ENS", "station_id": "KNYC", "metric": "TMAX_F", "forecast_run_utc": run_iso, "target_date_utc": "2026-11-29", "forecast_available_ts_ms": avail_ts, "weight": "0.35", "member_values": [str(70 + (k % 4)) for k in range(51)]},
            decision_ts_ms=t,
        ),
    )

    # 2. Kalshi KORD Daily Max Temperature (F) with exact parabolic Kalshi fees
    kalshi_ord = parse_kalshi_weather_payload(
        {
            "event_ticker": "KXHIGHCHI-26NOV29",
            "station_id": "KORD",
            "metric": "TMAX_F",
            "target_date_utc": "2026-11-29",
            "settlement_ts_ms": settlement_ts,
            "markets": [
                {"ticker": "KXHIGHCHI-B55", "lower_bound": None, "upper_bound": "55", "yes_bid_cents": 20, "yes_ask_cents": 22, "no_ask_cents": 80, "yes_liquidity_usd": "800", "no_liquidity_usd": "800", "quote_ts_ms": t - 4_000},
                {"ticker": "KXHIGHCHI-55T60", "lower_bound": "55", "upper_bound": "60", "yes_bid_cents": 38, "yes_ask_cents": 40, "no_ask_cents": 62, "yes_liquidity_usd": "1000", "no_liquidity_usd": "1000", "quote_ts_ms": t - 4_000},
                {"ticker": "KXHIGHCHI-A60", "lower_bound": "60", "upper_bound": None, "yes_bid_cents": 36, "yes_ask_cents": 38, "no_ask_cents": 64, "yes_liquidity_usd": "900", "no_liquidity_usd": "900", "quote_ts_ms": t - 4_000},
            ],
        },
        decision_ts_ms=t,
    )
    ord_fcs = (
        parse_ensemble_forecast_payload(
            {"model_name": "NOAA_GFS", "station_id": "KORD", "metric": "TMAX_F", "forecast_run_utc": run_iso, "target_date_utc": "2026-11-29", "forecast_available_ts_ms": avail_ts, "weight": "0.40", "member_values": [str(56 + (k % 3)) for k in range(31)]},
            decision_ts_ms=t,
        ),
        parse_ensemble_forecast_payload(
            {"model_name": "NOAA_NBM", "station_id": "KORD", "metric": "TMAX_F", "forecast_run_utc": run_iso, "target_date_utc": "2026-11-29", "forecast_available_ts_ms": avail_ts, "weight": "0.30", "member_values": [str(57 + (k % 2)) for k in range(31)]},
            decision_ts_ms=t,
        ),
        parse_ensemble_forecast_payload(
            {"model_name": "ECMWF_ENS", "station_id": "KORD", "metric": "TMAX_F", "forecast_run_utc": run_iso, "target_date_utc": "2026-11-29", "forecast_available_ts_ms": avail_ts, "weight": "0.30", "member_values": [str(56 + (k % 4)) for k in range(51)]},
            decision_ts_ms=t,
        ),
    )

    # 3. Polymarket KSEA Daily Precipitation (inches)
    poly_sea_precip = parse_polymarket_weather_payload(
        {
            "market_id": "POLY_KSEA_PRECIP_20261129",
            "station_id": "KSEA",
            "metric": "PRECIP_IN",
            "target_date_utc": "2026-11-29",
            "settlement_ts_ms": settlement_ts,
            "taker_fee_bp": _D("15"),
            "buckets": [
                {"bucket_id": "dry_lt_0_10", "lower_bound": None, "upper_bound": "0.10", "yes_bid": "0.34", "yes_ask": "0.36", "no_ask": "0.66", "yes_liquidity_usd": "700", "no_liquidity_usd": "700", "quote_ts_ms": t - 3_000},
                {"bucket_id": "light_0_10_to_0_50", "lower_bound": "0.10", "upper_bound": "0.50", "yes_bid": "0.30", "yes_ask": "0.32", "no_ask": "0.70", "yes_liquidity_usd": "900", "no_liquidity_usd": "900", "quote_ts_ms": t - 3_000},
                {"bucket_id": "heavy_ge_0_50", "lower_bound": "0.50", "upper_bound": None, "yes_bid": "0.30", "yes_ask": "0.32", "no_ask": "0.70", "yes_liquidity_usd": "850", "no_liquidity_usd": "850", "quote_ts_ms": t - 3_000},
            ],
        },
        decision_ts_ms=t,
    )
    sea_fcs = (
        parse_ensemble_forecast_payload(
            {"model_name": "NOAA_GFS", "station_id": "KSEA", "metric": "PRECIP_IN", "forecast_run_utc": run_iso, "target_date_utc": "2026-11-29", "forecast_available_ts_ms": avail_ts, "weight": "0.35", "member_values": [str(_D("0.55") + _D(k % 5) * _D("0.08")) for k in range(31)]},
            decision_ts_ms=t,
        ),
        parse_ensemble_forecast_payload(
            {"model_name": "NOAA_NBM", "station_id": "KSEA", "metric": "PRECIP_IN", "forecast_run_utc": run_iso, "target_date_utc": "2026-11-29", "forecast_available_ts_ms": avail_ts, "weight": "0.30", "member_values": [str(_D("0.52") + _D(k % 4) * _D("0.07")) for k in range(31)]},
            decision_ts_ms=t,
        ),
        parse_ensemble_forecast_payload(
            {"model_name": "ECMWF_ENS", "station_id": "KSEA", "metric": "PRECIP_IN", "forecast_run_utc": run_iso, "target_date_utc": "2026-11-29", "forecast_available_ts_ms": avail_ts, "weight": "0.35", "member_values": [str(_D("0.58") + _D(k % 6) * _D("0.05")) for k in range(51)]},
            decision_ts_ms=t,
        ),
    )

    return [
        (poly_nyc, nyc_fcs),
        (kalshi_ord, ord_fcs),
        (poly_sea_precip, sea_fcs),
    ]


def fetch_and_price_public_weather_slate(
    *,
    decision_ts_ms: int = SAMPLE_DECISION_TS_MS,
    fetcher: Callable[[str], Mapping[str, Any]] | None = None,
    public_specs: Sequence[Mapping[str, Any]] | None = None,
    offline_fallback: bool = True,
    cfg: WeatherPricerConfig | None = None,
) -> dict[str, Any]:
    """Optional public-API weather fetcher + exact-Decimal ensemble slate pricer.

    Uses a dependency-injected read-only ``fetcher(url)`` (keeping this module 100%
    zero-network-import and deterministic by default). When ``fetcher is None`` and
    ``offline_fallback=True``, prices the multi-venue Polymarket + Kalshi temperature
    and precipitation fixtures against NOAA GFS + NOAA NBM + ECMWF ensembles.
    """
    t = _strict_int(decision_ts_ms, "decision_ts_ms")
    c = _validate_cfg(cfg)
    data_origin = "offline_deterministic_fixture"
    pairs: list[tuple[WeatherMarketSpec, tuple[EnsembleModelForecast, ...]]] = []

    if fetcher is not None:
        if not callable(fetcher):
            raise WeatherMarketValidationError("fetcher must be callable when provided")
        if not public_specs:
            raise WeatherMarketValidationError("public_specs required when using custom fetcher")
        data_origin = "public_api_injected_fetcher"
        for spec_req in public_specs:
            venue = _strict_str(spec_req["venue"], "public_spec.venue").lower()
            mkt_payload = fetcher(_strict_str(spec_req["market_url"], "public_spec.market_url"))
            if venue == "polymarket":
                mkt = parse_polymarket_weather_payload(mkt_payload, decision_ts_ms=t, cfg=c)
            elif venue == "kalshi":
                mkt = parse_kalshi_weather_payload(mkt_payload, decision_ts_ms=t, cfg=c)
            else:
                raise WeatherMarketValidationError(f"unsupported public venue: {venue!r}")
            fc_urls = spec_req.get("forecast_urls")
            if not isinstance(fc_urls, (list, tuple)) or not fc_urls:
                raise WeatherMarketValidationError("public_spec.forecast_urls must be a non-empty sequence")
            fcs = tuple(
                parse_ensemble_forecast_payload(fetcher(_strict_str(u, "forecast_url")), decision_ts_ms=t, cfg=c)
                for u in fc_urls
            )
            pairs.append((mkt, fcs))
    elif offline_fallback:
        pairs = build_multi_venue_weather_fixtures(t)
    else:
        raise WeatherMarketValidationError("no fetcher provided and offline_fallback is False")

    slate = evaluate_daily_weather_slate(pairs, t, cfg=c)
    contents = _canonicalize({
        "schema": "apex.weather_markets.public_slate.v1",
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
        "data_origin": data_origin,
        "decision_ts_ms": t,
        "venues_covered": sorted({m.venue for m, _ in pairs}),
        "metrics_covered": sorted({m.metric for m, _ in pairs}),
        "models_covered": sorted({fc.model_name for _, fcs in pairs for fc in fcs}),
        "endpoints": dict(PUBLIC_WEATHER_API_ENDPOINTS),
        "slate": slate,
    })
    content_sha = _sha256_canonical(contents)
    envelope = {**contents, "content_sha256": content_sha}
    return {**envelope, "snapshot_sha256": _sha256_canonical(envelope)}


def verify_public_weather_slate_snapshot(doc: Mapping[str, Any]) -> bool:
    """Verify both ``content_sha256`` and ``snapshot_sha256`` in constant time."""
    if not isinstance(doc, Mapping) or doc.get("schema") != "apex.weather_markets.public_slate.v1":
        return False
    if doc.get("paper_shadow_only") is not True or doc.get("live_order_capable") is not False:
        return False
    cont_sha = doc.get("content_sha256")
    snap_sha = doc.get("snapshot_sha256")
    if not (isinstance(cont_sha, str) and len(cont_sha) == 64 and isinstance(snap_sha, str) and len(snap_sha) == 64):
        return False
    try:
        envelope = {k: v for k, v in doc.items() if k != "snapshot_sha256"}
        contents = {k: v for k, v in envelope.items() if k != "content_sha256"}
        if _canonicalize(envelope) != envelope:
            return False
        return (
            hmac.compare_digest(_sha256_canonical(contents), cont_sha)
            and hmac.compare_digest(_sha256_canonical(envelope), snap_sha)
        )
    except WeatherMarketValidationError:
        return False
