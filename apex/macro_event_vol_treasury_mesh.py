"""Wave 30-B Unified Cross-Asset Macro x Prediction x Weather x Options-Hedger x Treasury-Box Mesh.

Pure Lane A offline / paper-shadow intelligence mesh cross-correlating:
  1. Prediction & Weather Implied Event-Risk Engine (`prediction_arb_engine` + `weather_markets`)
  2. Event-Aware Options Hedging & Wing-Hedged VRP Timing (`options_hedger_engine` + `vol_premium_catbond`)
  3. Macro & MT5 Demo Session / Triple-Swap Conditioning (`macro_cross_asset_alpha` +
     `mt5_macro_fx_commodities_engine`, strictly preserving MT5 DEMO-ONLY / LIVE MT5 HARD-BLOCKED)
  4. Treasury <-> R1 Box Spread Yield Arbitrage & Stress Gate (`treasury_yield_engine` + `rates.usd_rate_map`)

Hard Constitutional & Security Invariants
-----------------------------------------
- `PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`, `MT5_DEMO_ONLY = True`,
  `LIVE_MT5_FORBIDDEN = True`. ZERO `apex.live` imports, ZERO network I/O, ZERO wall-clock
  reads (explicit UTC `now_ms`), ZERO order submission, ZERO key/signing access.
- Exact `decimal.Decimal` arithmetic (50-digit context); raw Python `float`, `bool`, `NaN`,
  `sNaN`, `Inf`, `-Inf`, stale quotes, future timestamps, American options, and missing
  critical telemetry fail closed defensively.
- Risk reductions (`REDUCE_ONLY`, `HALT`, `FLATTEN`) are NEVER blocked.
- Strict viewer-safe JSON output (`schema = "apex.macro_event_vol_treasury_mesh.v1"`):
  forbidden secret/PII/customer keys are refused without echoing, `0x` EVM addresses are masked,
  and canonical SHA-256 tamper-evident sealing is verified via `hmac.compare_digest`.
- Mandatory causal lookahead-shuffling proof (`prove_causality_prefix_sha256`).
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import random
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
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

from apex.mt5_demo_desks import DEMO_SERVER as MT5_DEMO_SERVER_RE
from apex.onchain_flow_engine import find_forbidden_keys, viewer_safe_violations
from apex.options_hedger_engine import (
    DEFCON_1_EMERGENCY,
    DEFCON_2_SEVERE,
    DEFCON_3_ELEVATED,
    DEFCON_5_CALM,
    HedgeInstrument,
    HedgeMandate,
    OptionPositionLeg,
    OptionsTelemetryError,
    PerpDeltaLeg,
    ThreePlaneIsolationError,
    aggregate_options_book,
    apply_event_risk_overlay_to_hedge_plan,
    screen_event_conditioned_option_trade,
)
from apex.prediction_arb_engine import (
    BinaryOutcomeQuote,
    EventPerpHedge,
    PredictionArbConfig,
    compute_prediction_event_entropy,
)
from apex.rates.usd_rate_map import (
    BOX_STRESS_CRISIS_BP,
    BOX_STRESS_ELEVATED_BP,
    BOX_STRESS_THRESHOLD_BP,
    BoxSpreadQuote,
    OptionLegQuote as RateOptionLegQuote,
    RateDeskValidationError,
    RateQuote,
    build_usd_rate_map,
)
from apex.strategies.macro_cross_asset_alpha import condition_macro_risk_scale_with_mesh
from apex.strategies.mt5_macro_fx_commodities_engine import (
    TRIPLE_SWAP_WEEKDAY,
    assert_mt5_demo_governance,
    condition_mt5_demo_sessions_and_triple_swap,
)
from apex.treasury_yield_engine import (
    CALM as TREASURY_CALM,
    T0 as TREASURY_T0,
    TreasuryYieldConfig,
    YieldVenue,
    evaluate_treasury_vs_box_spread,
)
from apex.vol_premium_catbond import (
    BOX_STRESS_THRESHOLD_BP as CATBOND_BOX_STRESS_BP,
    DEFAULT_WING_DELTA as CATBOND_WING_DELTA,
    HALF_VOL_TARGET_SCALE as CATBOND_HALF_VOL_SCALE,
)
from apex.weather_markets import (
    EnsembleModelForecast,
    WeatherBucketQuote,
    WeatherMarketSpec,
    WeatherMarketValidationError,
    WeatherPricerConfig,
    compute_ensemble_bucket_probabilities,
)

# ---------------------------------------------------------------------------
# Module-level constitutional safety & schema constants
# ---------------------------------------------------------------------------

PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
MT5_DEMO_ONLY: bool = True
LIVE_MT5_FORBIDDEN: bool = True
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
SCHEMA: str = "apex.macro_event_vol_treasury_mesh.v1"

_D = Decimal
_ZERO = _D("0")
_ONE = _D("1")
_TWO = _D("2")
_HALF = _D("0.5")
_HUNDRED = _D("100")
_DAY_MS = 86_400_000
_MAX_EPOCH_MS = 253_402_300_799_999
_MAX_ABS = _D("1e18")
_Q4 = _D("0.0001")
_Q6 = _D("0.000001")

_CTX = Context(
    prec=50,
    rounding=ROUND_HALF_EVEN,
    Emax=999_999,
    Emin=-999_999,
    traps=[InvalidOperation, DivisionByZero, Overflow],
)

_VALID_ACTION_MODES = frozenset({"NORMAL", "REDUCE_ONLY", "HALT", "FLATTEN"})
_RISK_REDUCTION_INTENTS = frozenset({
    "REDUCE_ONLY",
    "HALT",
    "FLATTEN",
    "CLOSE_SHORT_VOL",
    "LOCK_OTM_TAIL_HEDGE",
})
_RISK_ADDITION_INTENTS = frozenset({
    "OPEN_SHORT_VOL_VRP",
    "OPEN_MACRO_RISK",
    "OPEN_MT5_S1_S2",
    "OPEN_MT5_TRIPLE_SWAP",
    "BORROW_R1_BOX",
})

_ADDRESS_RE = re.compile(
    r"(?<![0-9A-Za-z])0[xX]([0-9a-fA-F]{4})[0-9a-fA-F]{32}([0-9a-fA-F]{4})(?![0-9A-Za-z])"
)
_LONG_HEX_RE = re.compile(r"0[xX][0-9a-fA-F]{41,}")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_SAFE_LABEL_RE = re.compile(r"^[^\x00-\x1f\x7f]{0,160}$")

SAMPLE_NOW_MS: int = 1_795_946_400_000  # 2026-11-29T10:00:00Z


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class MeshValidationError(ValueError):
    """Fail-closed validation error carrying a deterministic rejection code."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"[{code}] {message}")


class MeshLiveMt5BlockedError(PermissionError):
    """Raised unconditionally whenever live/real MT5 execution or credentials are attempted."""


class MeshPrivacyIsolationError(ValueError):
    """Raised whenever forbidden secret, signing, or customer PII keys enter the mesh."""


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class WeatherTailObservation:
    """Normalized extreme-weather tail probability observation for mesh replay."""

    station_id: str
    metric: str
    extreme_tail_prob: Decimal | int | str
    ensemble_entropy: Decimal | int | str
    forecast_ts_ms: int
    settlement_ts_ms: int
    label: str = ""


@dataclass(frozen=True)
class VolRegimeContext:
    """Causal implied/realized volatility & trend state for options/VRP timing."""

    prior_iv_pct: Decimal | int | str
    current_iv_pct: Decimal | int | str
    realized_vol_pct: Decimal | int | str
    btc_above_ma200: bool = True
    ma200_rising: bool = True
    ts_ms: int = 0


@dataclass(frozen=True)
class MeshConfig:
    """Immutable configuration governing the Wave 30-B cross-asset intelligence mesh."""

    max_telemetry_age_ms: int = 300_000
    max_weather_age_ms: int = 12 * 3_600_000
    pre_event_entropy_threshold: Decimal = _D("0.65")
    weather_tail_prob_threshold: Decimal = _D("0.30")
    prediction_entropy_weight: Decimal = _D("0.70")
    weather_tail_weight: Decimal = _D("0.30")
    event_horizon_ms: int = 7 * _DAY_MS
    central_bank_entropy_threshold: Decimal = _D("0.75")
    vol_collapse_min_drop_frac: Decimal = _D("0.15")
    vrp_min_spread_vol_pts: Decimal = _D("4.0")
    box_stress_elevated_bp: Decimal = BOX_STRESS_ELEVATED_BP
    box_stress_threshold_bp: Decimal = BOX_STRESS_THRESHOLD_BP
    box_stress_crisis_bp: Decimal = BOX_STRESS_CRISIS_BP
    calm_carry_min_diff_bp: Decimal = _D("50")
    prediction_cfg: PredictionArbConfig = PredictionArbConfig()
    weather_cfg: WeatherPricerConfig = WeatherPricerConfig()
    treasury_cfg: TreasuryYieldConfig = TreasuryYieldConfig()
    options_mandate: HedgeMandate = HedgeMandate()
    options_max_age_ms: int = 300_000
    rate_map_max_age_ms: int = 3_600_000


# ---------------------------------------------------------------------------
# Strict exact-Decimal, timestamp, privacy & canonical JSON helpers
# ---------------------------------------------------------------------------


def _require_decimal(
    value: Any,
    name: str,
    *,
    allow_negative: bool = False,
    allow_zero: bool = True,
    low: Decimal | None = None,
    high: Decimal | None = None,
) -> Decimal:
    """Parse strict Decimal/int/str; fail closed on bool, float, NaN, sNaN, Inf, or bounds."""
    if isinstance(value, bool) or isinstance(value, float) or not isinstance(value, (Decimal, int, str)):
        raise MeshValidationError(
            "INVALID_DECIMAL_TYPE",
            f"{name} must be exact Decimal, int, or decimal string (got {type(value).__name__})",
        )
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            raise MeshValidationError("EMPTY_DECIMAL", f"{name} cannot be empty")
    else:
        raw = value
    try:
        num = raw if isinstance(raw, Decimal) else _D(raw)
    except (InvalidOperation, ValueError):
        raise MeshValidationError("INVALID_DECIMAL", f"{name} cannot be parsed as Decimal") from None
    if not num.is_finite() or abs(num) > _MAX_ABS:
        raise MeshValidationError("NON_FINITE_DECIMAL", f"{name} must be finite within bounds")
    if not allow_negative and num < _ZERO:
        raise MeshValidationError("NEGATIVE_DECIMAL", f"{name} must be non-negative")
    if not allow_zero and num == _ZERO:
        raise MeshValidationError("ZERO_DECIMAL", f"{name} must be non-zero")
    if low is not None and num < low:
        raise MeshValidationError("DECIMAL_BELOW_MIN", f"{name} below lower bound {low}")
    if high is not None and num > high:
        raise MeshValidationError("DECIMAL_ABOVE_MAX", f"{name} above upper bound {high}")
    return _ZERO if num == _ZERO else num


def _require_int(value: Any, name: str, *, min_val: int = 0, max_val: int = _MAX_EPOCH_MS) -> int:
    if type(value) is not int:
        raise MeshValidationError("INVALID_INT", f"{name} must be exact int")
    if value < min_val or value > max_val:
        raise MeshValidationError("INT_OUT_OF_RANGE", f"{name} outside [{min_val}, {max_val}]")
    return value


def _require_bool(value: Any, name: str) -> bool:
    if type(value) is not bool:
        raise MeshValidationError("INVALID_BOOL", f"{name} must be bool")
    return value


def _sanitize_label(value: Any, name: str, *, optional: bool = False) -> str:
    if not isinstance(value, str):
        raise MeshValidationError("INVALID_TEXT", f"{name} must be str")
    text = value.strip()
    if not text and not optional:
        raise MeshValidationError("EMPTY_TEXT", f"{name} must be non-empty")
    if not _SAFE_LABEL_RE.match(text):
        raise MeshValidationError("UNSAFE_TEXT", f"{name} contains control characters or exceeds length")
    if _LONG_HEX_RE.search(text):
        raise MeshPrivacyIsolationError(f"{name} contains forbidden long hex material")
    masked = _ADDRESS_RE.sub(lambda m: f"0x{m.group(1)}...{m.group(2)}", text)
    if viewer_safe_violations(masked):
        raise MeshPrivacyIsolationError(f"{name} violates viewer-safe privacy rules")
    return masked


def _assert_no_forbidden_keys(obj: Any) -> None:
    """Recursively reject secret, signing, or customer PII keys without echoing values."""
    if isinstance(obj, Mapping):
        if find_forbidden_keys(obj):
            raise MeshPrivacyIsolationError("forbidden secret, signing, or customer field in mesh payload")
        for v in obj.values():
            _assert_no_forbidden_keys(v)
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            _assert_no_forbidden_keys(item)


def _validate_cfg(cfg: MeshConfig | None) -> MeshConfig:
    c = MeshConfig() if cfg is None else cfg
    if not isinstance(c, MeshConfig):
        raise MeshValidationError("INVALID_CONFIG", "cfg must be MeshConfig")
    _require_int(c.max_telemetry_age_ms, "max_telemetry_age_ms", min_val=1)
    _require_int(c.max_weather_age_ms, "max_weather_age_ms", min_val=1)
    _require_int(c.event_horizon_ms, "event_horizon_ms", min_val=1)
    _require_int(c.options_max_age_ms, "options_max_age_ms", min_val=1)
    _require_int(c.rate_map_max_age_ms, "rate_map_max_age_ms", min_val=1)

    p_th = _require_decimal(c.pre_event_entropy_threshold, "pre_event_entropy_threshold", low=_ZERO, high=_ONE)
    w_th = _require_decimal(c.weather_tail_prob_threshold, "weather_tail_prob_threshold", low=_ZERO, high=_ONE)
    w_p = _require_decimal(c.prediction_entropy_weight, "prediction_entropy_weight", low=_ZERO, high=_ONE)
    w_w = _require_decimal(c.weather_tail_weight, "weather_tail_weight", low=_ZERO, high=_ONE)
    if w_p + w_w != _ONE:
        raise MeshValidationError("INVALID_WEIGHTS", "prediction_entropy_weight + weather_tail_weight must equal 1")
    cb_th = _require_decimal(c.central_bank_entropy_threshold, "central_bank_entropy_threshold", low=_ZERO, high=_ONE)
    vc_drop = _require_decimal(c.vol_collapse_min_drop_frac, "vol_collapse_min_drop_frac", low=_ZERO, high=_ONE)
    vrp_min = _require_decimal(c.vrp_min_spread_vol_pts, "vrp_min_spread_vol_pts", low=_ZERO, high=_HUNDRED)
    b_elev = _require_decimal(c.box_stress_elevated_bp, "box_stress_elevated_bp", allow_zero=False)
    b_st = _require_decimal(c.box_stress_threshold_bp, "box_stress_threshold_bp", allow_zero=False)
    b_cr = _require_decimal(c.box_stress_crisis_bp, "box_stress_crisis_bp", allow_zero=False)
    if not (b_elev < b_st < b_cr):
        raise MeshValidationError("INVALID_BOX_THRESHOLDS", "require box_stress_elevated_bp < threshold < crisis")
    calm_min = _require_decimal(c.calm_carry_min_diff_bp, "calm_carry_min_diff_bp", allow_zero=True)
    return replace(
        c,
        pre_event_entropy_threshold=p_th,
        weather_tail_prob_threshold=w_th,
        prediction_entropy_weight=w_p,
        weather_tail_weight=w_w,
        central_bank_entropy_threshold=cb_th,
        vol_collapse_min_drop_frac=vc_drop,
        vrp_min_spread_vol_pts=vrp_min,
        box_stress_elevated_bp=b_elev,
        box_stress_threshold_bp=b_st,
        box_stress_crisis_bp=b_cr,
        calm_carry_min_diff_bp=calm_min,
    )


def _dec_str(val: Decimal) -> str:
    with localcontext(_CTX):
        if val == _ZERO:
            return "0"
        text = format(val.normalize(), "f")
        if "." in text:
            text = text.rstrip("0").rstrip(".")
        return "0" if text in ("", "-0") else text


def _q4(val: Decimal) -> Decimal:
    return val.quantize(_Q4, rounding=ROUND_HALF_EVEN)


def _q6(val: Decimal) -> Decimal:
    return val.quantize(_Q6, rounding=ROUND_HALF_EVEN)


def _mask_string(text: str) -> str:
    return _ADDRESS_RE.sub(lambda m: f"0x{m.group(1)}...{m.group(2)}", text)


def _canonicalize_viewer_safe(obj: Any) -> Any:
    if obj is None or isinstance(obj, bool) or isinstance(obj, int):
        return obj
    if isinstance(obj, Decimal):
        if not obj.is_finite():
            raise MeshValidationError("NON_FINITE_OUTPUT", "non-finite Decimal during canonicalization")
        return _dec_str(obj)
    if isinstance(obj, float):
        raise MeshValidationError("FLOAT_OUTPUT_FORBIDDEN", "raw float forbidden in exact-Decimal mesh snapshot")
    if isinstance(obj, str):
        if _LONG_HEX_RE.search(obj):
            raise MeshPrivacyIsolationError("long hex secret material encountered during serialization")
        return _mask_string(obj)
    if isinstance(obj, Mapping):
        if find_forbidden_keys(obj):
            raise MeshPrivacyIsolationError("forbidden key encountered during serialization")
        return {str(k): _canonicalize_viewer_safe(obj[k]) for k in sorted(obj.keys(), key=str)}
    if isinstance(obj, (list, tuple)):
        return [_canonicalize_viewer_safe(x) for x in obj]
    raise MeshValidationError("UNSUPPORTED_TYPE", f"unsupported type in canonical payload: {type(obj).__name__}")


def _canonical_json(payload: Mapping[str, Any]) -> str:
    body = {k: v for k, v in payload.items() if k != "snapshot_sha256"}
    return json.dumps(
        _canonicalize_viewer_safe(body),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    )


def _sha256_canonical(payload: Mapping[str, Any]) -> str:
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def _enforce_mt5_demo_hard_block(*, account_mode: str | int, server: str, live: bool) -> dict[str, Any]:
    """Double-checked MT5 DEMO-ONLY / LIVE MT5 HARD-BLOCKED enforcement across both MT5 guards."""
    try:
        gov = assert_mt5_demo_governance(account_mode=account_mode, server=server, live=live)
    except PermissionError as exc:
        raise MeshLiveMt5BlockedError(str(exc)) from None
    if not isinstance(server, str) or MT5_DEMO_SERVER_RE.fullmatch(server) is None:
        raise MeshLiveMt5BlockedError(
            f"LIVE MT5 HARD-BLOCKED: server={server!r} does not match verified IC Markets demo pattern."
        )
    return gov


# ---------------------------------------------------------------------------
# Pillar 1: Prediction & Weather Implied Event-Risk Engine
# ---------------------------------------------------------------------------


def _normalized_discrete_entropy(probs: Sequence[Decimal]) -> Decimal:
    """Exact normalized Shannon entropy H(p) / ln(K) in [0, 1] using Decimal.ln()."""
    k = len(probs)
    if k < 2:
        return _ZERO
    with localcontext(_CTX):
        ln_k = _D(k).ln()
        if ln_k <= _ZERO:
            return _ZERO
        total = _ZERO
        for p in probs:
            if p > _ZERO:
                total -= p * p.ln()
        norm = total / ln_k
        if norm < _ZERO:
            return _ZERO
        if norm > _ONE:
            return _ONE
        return norm


def _coerce_weather_observation(
    raw: WeatherTailObservation | Mapping[str, Any],
    *,
    now_ms: int,
    max_weather_age_ms: int,
) -> dict[str, Any]:
    if isinstance(raw, Mapping):
        _assert_no_forbidden_keys(raw)
        try:
            obs = WeatherTailObservation(**raw)
        except TypeError as exc:
            raise MeshValidationError("INVALID_WEATHER_OBS", f"invalid WeatherTailObservation: {exc}") from None
    elif isinstance(raw, WeatherTailObservation):
        obs = raw
    else:
        raise MeshValidationError("INVALID_WEATHER_OBS", "weather observation must be dataclass or mapping")

    station = _sanitize_label(obs.station_id, "weather.station_id").upper()
    metric = _sanitize_label(obs.metric, "weather.metric").upper()
    label = _sanitize_label(obs.label, "weather.label", optional=True)
    tail_p = _require_decimal(obs.extreme_tail_prob, "weather.extreme_tail_prob", low=_ZERO, high=_ONE)
    ent = _require_decimal(obs.ensemble_entropy, "weather.ensemble_entropy", low=_ZERO, high=_ONE)
    fts = _require_int(obs.forecast_ts_ms, "weather.forecast_ts_ms", min_val=1)
    sts = _require_int(obs.settlement_ts_ms, "weather.settlement_ts_ms", min_val=1)
    if fts >= now_ms:
        raise MeshValidationError("FUTURE_WEATHER_FORECAST", f"weather forecast_ts_ms={fts} >= now_ms={now_ms}")
    if now_ms - fts > max_weather_age_ms:
        raise MeshValidationError(
            "STALE_WEATHER_FORECAST",
            f"weather forecast age {now_ms - fts}ms > max_weather_age_ms={max_weather_age_ms}ms",
        )
    if sts <= now_ms:
        raise MeshValidationError("EXPIRED_WEATHER_EVENT", f"weather settlement_ts_ms={sts} <= now_ms={now_ms}")
    return {
        "source": "weather_observation",
        "station_id": station,
        "metric": metric,
        "label": label,
        "extreme_tail_prob": _q6(tail_p),
        "ensemble_entropy": _q6(ent),
        "forecast_ts_ms": fts,
        "settlement_ts_ms": sts,
    }


def evaluate_event_risk_pillar(
    *,
    now_ms: int,
    prediction_quotes: Sequence[BinaryOutcomeQuote | Mapping[str, Any]] = (),
    prediction_event_hedges: Sequence[EventPerpHedge | Mapping[str, Any]] = (),
    weather_markets_with_forecasts: Sequence[
        tuple[WeatherMarketSpec | Mapping[str, Any], Sequence[EnsembleModelForecast | Mapping[str, Any]]]
    ] = (),
    weather_observations: Sequence[WeatherTailObservation | Mapping[str, Any]] = (),
    cfg: MeshConfig | None = None,
) -> dict[str, Any]:
    """Pillar 1: causal event entropy & tail-shock extraction across prediction + weather books."""
    c = _validate_cfg(cfg)
    now = _require_int(now_ms, "now_ms", min_val=1)
    _assert_no_forbidden_keys(prediction_quotes)
    _assert_no_forbidden_keys(prediction_event_hedges)
    _assert_no_forbidden_keys(weather_observations)

    fail_closed_reasons: list[str] = []
    pred_result: dict[str, Any] | None = None
    pred_entropy = _ZERO
    pred_cb_entropy = _ZERO
    cb_shock_active = False
    pred_usable = 0
    pred_max_var = _ZERO
    pred_max_tail_usd = _ZERO
    active_categories: set[str] = set()

    if prediction_quotes or prediction_event_hedges:
        try:
            pred_result = compute_prediction_event_entropy(
                prediction_quotes,
                prediction_event_hedges,
                now_ms=now,
                cfg=c.prediction_cfg,
                event_horizon_ms=c.event_horizon_ms,
                central_bank_entropy_threshold=c.central_bank_entropy_threshold,
            )
            pred_usable = int(pred_result["usable_market_count"])
            pred_entropy = _q6(pred_result["weighted_event_entropy"])
            pred_cb_entropy = _q6(pred_result["central_bank_entropy"])
            cb_shock_active = bool(pred_result["central_bank_shock_active"])
            pred_max_var = _q6(pred_result["max_expected_event_variance_pct2"])
            pred_max_tail_usd = _q4(pred_result["max_conditional_tail_shock_usd"])
            active_categories.update(pred_result["active_categories"])
            if pred_result["has_telemetry_errors"]:
                fail_closed_reasons.append("PREDICTION_QUOTE_TELEMETRY_REJECTED")
            if prediction_quotes and pred_usable == 0:
                fail_closed_reasons.append("NO_USABLE_PREDICTION_MARKETS")
        except (ValueError, TypeError) as exc:
            fail_closed_reasons.append(f"PREDICTION_ENGINE_ERROR:{type(exc).__name__}")

    weather_rows: list[dict[str, Any]] = []
    for idx, pair in enumerate(weather_markets_with_forecasts):
        try:
            if not isinstance(pair, (tuple, list)) or len(pair) != 2:
                raise MeshValidationError("INVALID_WEATHER_PAIR", f"weather item {idx} must be (market, forecasts)")
            mkt, fcs = pair
            _assert_no_forbidden_keys(mkt)
            _assert_no_forbidden_keys(fcs)
            buckets = mkt["buckets"] if isinstance(mkt, Mapping) else mkt.buckets
            station_id = mkt["station_id"] if isinstance(mkt, Mapping) else mkt.station_id
            metric = mkt["metric"] if isinstance(mkt, Mapping) else mkt.metric
            target_date = mkt["target_date_utc"] if isinstance(mkt, Mapping) else mkt.target_date_utc
            settlement_ts = mkt["settlement_ts_ms"] if isinstance(mkt, Mapping) else mkt.settlement_ts_ms
            if type(settlement_ts) is not int or settlement_ts <= now:
                raise WeatherMarketValidationError("weather market already settled or invalid settlement_ts_ms")
            ens = compute_ensemble_bucket_probabilities(
                fcs,
                buckets,
                now,
                c.weather_cfg,
                expected_station=str(station_id).upper(),
                expected_metric=str(metric).upper(),
                expected_target_date=str(target_date),
            )
            b_probs: dict[str, Decimal] = ens["bucket_probabilities"]
            ordered_ids = list(b_probs.keys())
            probs_seq = [b_probs[bid] for bid in ordered_ids]
            w_ent = _normalized_discrete_entropy(probs_seq)
            # Outer unbounded buckets represent extreme cold/hot/heavy-precip tails.
            tail_probs: list[Decimal] = []
            for raw_b in buckets:
                lo = raw_b["lower_bound"] if isinstance(raw_b, Mapping) else raw_b.lower_bound
                hi = raw_b["upper_bound"] if isinstance(raw_b, Mapping) else raw_b.upper_bound
                bid = raw_b["bucket_id"] if isinstance(raw_b, Mapping) else raw_b.bucket_id
                if lo is None or hi is None:
                    tail_probs.append(b_probs[bid])
            if len(probs_seq) >= 3 and tail_probs:
                ext_tail = max(tail_probs)
            elif tail_probs:
                ext_tail = min(tail_probs)
            else:
                ext_tail = _ZERO
            weather_rows.append({
                "source": "weather_ensemble",
                "station_id": _sanitize_label(ens["station_id"], "station_id"),
                "metric": _sanitize_label(ens["metric"], "metric"),
                "target_date_utc": _sanitize_label(ens["target_date_utc"], "target_date_utc"),
                "total_members": int(ens["total_members"]),
                "extreme_tail_prob": _q6(ext_tail),
                "ensemble_entropy": _q6(w_ent),
                "settlement_ts_ms": settlement_ts,
            })
            active_categories.add("EXTREME_WEATHER")
        except MeshPrivacyIsolationError:
            raise
        except (WeatherMarketValidationError, MeshValidationError, KeyError, TypeError, ValueError):
            fail_closed_reasons.append(f"WEATHER_MARKET_REJECTED_{idx}")

    for idx, obs in enumerate(weather_observations):
        try:
            row = _coerce_weather_observation(obs, now_ms=now, max_weather_age_ms=c.max_weather_age_ms)
            weather_rows.append(row)
            active_categories.add("EXTREME_WEATHER")
        except MeshPrivacyIsolationError:
            raise
        except (MeshValidationError, TypeError, ValueError):
            fail_closed_reasons.append(f"WEATHER_OBSERVATION_REJECTED_{idx}")

    has_pred_data = pred_usable > 0
    has_weather_data = len(weather_rows) > 0
    if not has_pred_data and not has_weather_data:
        fail_closed_reasons.append("MISSING_EVENT_AND_WEATHER_TELEMETRY")

    weather_tail_prob = max((r["extreme_tail_prob"] for r in weather_rows), default=_ZERO)
    weather_entropy = max((r["ensemble_entropy"] for r in weather_rows), default=_ZERO)
    weather_risk_component = max(weather_tail_prob, weather_entropy)

    telemetry_valid = len(fail_closed_reasons) == 0
    with localcontext(_CTX):
        if not telemetry_valid:
            # Fail closed: assume maximum event entropy and fire pre-event tail alert.
            event_entropy_score = _ONE
            pre_event_tail_alert = True
        else:
            if has_pred_data and has_weather_data:
                weighted_mix = (
                    c.prediction_entropy_weight * pred_entropy
                    + c.weather_tail_weight * weather_risk_component
                )
                event_entropy_score = _q6(min(_ONE, max(pred_entropy, weather_tail_prob, weighted_mix)))
            elif has_pred_data:
                event_entropy_score = _q6(pred_entropy)
            else:
                event_entropy_score = _q6(weather_risk_component)

            pre_event_tail_alert = bool(
                event_entropy_score >= c.pre_event_entropy_threshold
                or weather_tail_prob >= c.weather_tail_prob_threshold
                or cb_shock_active
            )

    return {
        "telemetry_valid": telemetry_valid,
        "event_entropy_score": event_entropy_score,
        "pre_event_tail_alert": pre_event_tail_alert,
        "central_bank_shock_active": cb_shock_active or (not telemetry_valid),
        "prediction_weighted_entropy": pred_entropy,
        "prediction_central_bank_entropy": pred_cb_entropy,
        "prediction_markets_monitored": pred_usable,
        "max_expected_event_variance_pct2": pred_max_var,
        "max_conditional_tail_shock_usd": pred_max_tail_usd,
        "weather_markets_monitored": len(weather_rows),
        "weather_extreme_tail_prob": weather_tail_prob,
        "weather_ensemble_entropy": weather_entropy,
        "active_categories": sorted(active_categories),
        "weather_signals": weather_rows,
        "fail_closed_reasons": sorted(set(fail_closed_reasons)),
    }


# ---------------------------------------------------------------------------
# Pillar 2: Treasury <-> R1 Box Spread Yield Arbitrage & Stress Link
# ---------------------------------------------------------------------------


def evaluate_treasury_box_pillar(
    *,
    now_ms: int,
    treasury_venues: Sequence[YieldVenue | Mapping[str, Any]] = (),
    box_quotes: Sequence[BoxSpreadQuote] = (),
    rate_quotes: Sequence[RateQuote] = (),
    box_mid_apr_pct: Decimal | int | str | None = None,
    box_lend_apr_pct: Decimal | int | str | None = None,
    box_borrow_apr_pct: Decimal | int | str | None = None,
    tbill_benchmark_apr_pct: Decimal | int | str | None = None,
    sofr_apr_pct: Decimal | int | str | None = None,
    depeg_haircuts_pct_by_asset: Mapping[str, Any] | None = None,
    defcon_level: str = TREASURY_CALM,
    cfg: MeshConfig | None = None,
) -> dict[str, Any]:
    """Pillar 2: exact Decimal T-bill/SOFR curve vs R1 European Box implied rate link."""
    c = _validate_cfg(cfg)
    now = _require_int(now_ms, "now_ms", min_val=1)
    _assert_no_forbidden_keys(treasury_venues)
    _assert_no_forbidden_keys(depeg_haircuts_pct_by_asset)

    fail_closed_reasons: list[str] = []
    resolved_box_mid = box_mid_apr_pct
    resolved_box_lend = box_lend_apr_pct
    resolved_box_borrow = box_borrow_apr_pct
    resolved_tbill = tbill_benchmark_apr_pct
    resolved_sofr = sofr_apr_pct
    rate_map_sha: str | None = None
    rate_map_stress_regime: str | None = None

    if box_quotes or rate_quotes:
        try:
            rmap = build_usd_rate_map(
                now_ms=now,
                box_quotes=box_quotes,
                rate_quotes=rate_quotes,
                max_age_ms=c.rate_map_max_age_ms,
            )
            rate_map_sha = rmap["snapshot_sha256"]
            rate_map_stress_regime = rmap["stress_gate"]["regime"]
            if rmap["rejected_inputs"]:
                fail_closed_reasons.extend(
                    f"RATE_MAP_REJECTED:{row['code']}" for row in rmap["rejected_inputs"]
                )
            # Extract conservative (worst-stress) box & benchmark T-bill/SOFR rates from R1 map
            boxes = rmap["box_spreads"]
            if boxes and resolved_box_mid is None:
                spx_boxes = [b for b in boxes if b["venue"].lower() != "deribit"]
                chosen_pool = spx_boxes if spx_boxes else boxes
                worst_box = max(chosen_pool, key=lambda b: _D(b["mid_apr_simple_pct"]))
                resolved_box_mid = _D(worst_box["mid_apr_simple_pct"])
                if resolved_box_lend is None:
                    resolved_box_lend = _D(worst_box["lend_apr_simple_pct"])
                if resolved_box_borrow is None:
                    resolved_box_borrow = _D(worst_box["borrow_apr_simple_pct"])
            for rq in rmap["rate_quotes"]:
                if rq["is_tbill_benchmark"] and resolved_tbill is None and rq["effective_lend_carry_apr_pct"] is not None:
                    resolved_tbill = _D(rq["effective_lend_carry_apr_pct"])
                if rq["instrument"].upper() == "SOFR" and resolved_sofr is None and rq["effective_lend_carry_apr_pct"] is not None:
                    resolved_sofr = _D(rq["effective_lend_carry_apr_pct"])
        except RateDeskValidationError as exc:
            fail_closed_reasons.append(f"RATE_DESK_ERROR:{exc.code}")
        except (TypeError, ValueError):
            fail_closed_reasons.append("RATE_DESK_UNEXPECTED_ERROR")

    treasury_eval = evaluate_treasury_vs_box_spread(
        treasury_venues,
        now,
        box_mid_apr_pct=resolved_box_mid,
        box_lend_apr_pct=resolved_box_lend,
        box_borrow_apr_pct=resolved_box_borrow,
        tbill_benchmark_apr_pct=resolved_tbill,
        sofr_apr_pct=resolved_sofr,
        depeg_haircuts_pct_by_asset=depeg_haircuts_pct_by_asset,
        defcon_level=defcon_level,
        cfg=c.treasury_cfg,
        elevated_threshold_bp=c.box_stress_elevated_bp,
        stress_threshold_bp=c.box_stress_threshold_bp,
        crisis_threshold_bp=c.box_stress_crisis_bp,
    )

    if not treasury_eval["telemetry_valid"]:
        fail_closed_reasons.append("TREASURY_OR_BOX_TELEMETRY_INVALID")
    if treasury_eval.get("stale_venues"):
        fail_closed_reasons.append("TREASURY_STALE_VENUE_QUOTE")
    if treasury_eval["rejections"]:
        fail_closed_reasons.extend(f"TREASURY_REJECTION:{r}" for r in treasury_eval["rejections"])

    telemetry_valid = len(fail_closed_reasons) == 0
    if not telemetry_valid:
        box_stress_regime = "UNKNOWN_FAIL_CLOSED"
        box_stress_triggered = True
        deleverage_mult = min(_D("0.50"), treasury_eval["deleverage_multiplier"])
        allow_new_borrowing = False
        lend_into_box_spike = False
        effective_defcon = DEFCON_2_SEVERE
    else:
        box_stress_regime = treasury_eval["box_stress_regime"]
        box_stress_triggered = bool(treasury_eval["box_stress_triggered"])
        deleverage_mult = treasury_eval["deleverage_multiplier"]
        allow_new_borrowing = bool(treasury_eval["allow_new_borrowing"])
        lend_into_box_spike = bool(treasury_eval["lend_into_box_spike"])
        effective_defcon = treasury_eval["effective_defcon"]

    return {
        "telemetry_valid": telemetry_valid,
        "weighted_treasury_apy_pct": treasury_eval["weighted_treasury_apy_pct"],
        "tbill_benchmark_apr_pct": treasury_eval["tbill_benchmark_apr_pct"],
        "sofr_apr_pct": treasury_eval["sofr_apr_pct"],
        "box_mid_apr_pct": treasury_eval["box_mid_apr_pct"],
        "box_lend_apr_pct": treasury_eval["box_lend_apr_pct"],
        "box_borrow_apr_pct": treasury_eval["box_borrow_apr_pct"],
        "box_over_tbill_bp": treasury_eval["box_over_tbill_bp"],
        "box_over_sofr_bp": treasury_eval["box_over_sofr_bp"],
        "net_treasury_vs_box_bp": treasury_eval["net_treasury_vs_box_bp"],
        "r1_box_stress_regime": box_stress_regime,
        "r1_box_stress_triggered": box_stress_triggered,
        "r1_deleverage_multiplier": deleverage_mult,
        "lend_into_box_spike": lend_into_box_spike,
        "allow_new_borrowing": allow_new_borrowing,
        "effective_defcon": effective_defcon,
        "recommended_idle_cash_action": treasury_eval["recommended_idle_cash_action"],
        "min_t0_reserve_pct": treasury_eval["min_t0_reserve_pct"],
        "max_t7_pct": treasury_eval["max_t7_pct"],
        "stressed_venues": list(treasury_eval["stressed_venues"]),
        "planned_transfer_count": int(treasury_eval["planned_transfer_count"]),
        "rate_map_snapshot_sha256": rate_map_sha,
        "rate_map_stress_regime": rate_map_stress_regime,
        "fail_closed_reasons": sorted(set(fail_closed_reasons)),
    }


# ---------------------------------------------------------------------------
# Pillar 3: Event-Aware Options Hedging & Wing-Hedged VRP Timing
# ---------------------------------------------------------------------------


def _evaluate_vol_context(
    vol_context: VolRegimeContext | Mapping[str, Any] | None,
    *,
    now_ms: int,
    cfg: MeshConfig,
) -> tuple[bool, dict[str, Any], list[str]]:
    if vol_context is None:
        return True, {
            "provided": False,
            "prior_iv_pct": None,
            "current_iv_pct": None,
            "realized_vol_pct": None,
            "iv_collapse_frac": _ZERO,
            "vrp_spread_vol_pts": _ZERO,
            "vol_collapse_detected": False,
            "btc_above_ma200": False,
            "ma200_rising": False,
        }, []

    try:
        if isinstance(vol_context, Mapping):
            _assert_no_forbidden_keys(vol_context)
            vc = VolRegimeContext(**vol_context)
        elif isinstance(vol_context, VolRegimeContext):
            vc = vol_context
        else:
            raise MeshValidationError("INVALID_VOL_CONTEXT", "vol_context must be VolRegimeContext or mapping")

        prior_iv = _require_decimal(vc.prior_iv_pct, "vol.prior_iv_pct", allow_zero=False, high=_D("500"))
        cur_iv = _require_decimal(vc.current_iv_pct, "vol.current_iv_pct", allow_zero=False, high=_D("500"))
        rv = _require_decimal(vc.realized_vol_pct, "vol.realized_vol_pct", allow_zero=True, high=_D("500"))
        above_ma = _require_bool(vc.btc_above_ma200, "vol.btc_above_ma200")
        rising_ma = _require_bool(vc.ma200_rising, "vol.ma200_rising")
        ts = _require_int(vc.ts_ms, "vol.ts_ms", min_val=1)
        if ts > now_ms:
            raise MeshValidationError("FUTURE_VOL_CONTEXT", f"vol.ts_ms={ts} > now_ms={now_ms}")
        if now_ms - ts > cfg.max_telemetry_age_ms:
            raise MeshValidationError("STALE_VOL_CONTEXT", "vol_context telemetry is stale")

        with localcontext(_CTX):
            collapse_frac = _q6((prior_iv - cur_iv) / prior_iv)
            vrp_spread = _q4(cur_iv - rv)
            vol_collapse = bool(
                collapse_frac >= cfg.vol_collapse_min_drop_frac
                and vrp_spread >= cfg.vrp_min_spread_vol_pts
            )
        return True, {
            "provided": True,
            "prior_iv_pct": _q4(prior_iv),
            "current_iv_pct": _q4(cur_iv),
            "realized_vol_pct": _q4(rv),
            "iv_collapse_frac": collapse_frac,
            "vrp_spread_vol_pts": vrp_spread,
            "vol_collapse_detected": vol_collapse,
            "btc_above_ma200": above_ma,
            "ma200_rising": rising_ma,
        }, []
    except MeshPrivacyIsolationError:
        raise
    except (MeshValidationError, TypeError, ValueError) as exc:
        code = exc.code if isinstance(exc, MeshValidationError) else "INVALID_VOL_CONTEXT"
        return False, {
            "provided": True,
            "prior_iv_pct": None,
            "current_iv_pct": None,
            "realized_vol_pct": None,
            "iv_collapse_frac": _ZERO,
            "vrp_spread_vol_pts": _ZERO,
            "vol_collapse_detected": False,
            "btc_above_ma200": False,
            "ma200_rising": False,
        }, [f"VOL_CONTEXT_FAIL_CLOSED:{code}"]


def evaluate_options_vrp_pillar(
    *,
    now_ms: int,
    event_risk: Mapping[str, Any],
    treasury_box: Mapping[str, Any],
    option_legs: Sequence[OptionPositionLeg | Mapping[str, Any]] = (),
    perp_legs: Sequence[PerpDeltaLeg | Mapping[str, Any]] = (),
    hedge_instruments: Sequence[HedgeInstrument | Mapping[str, Any]] = (),
    vol_context: VolRegimeContext | Mapping[str, Any] | None = None,
    base_defcon: str = DEFCON_5_CALM,
    action_mode: str = "NORMAL",
    cfg: MeshConfig | None = None,
) -> dict[str, Any]:
    """Pillar 3: lock OTM tail hedges & pause short-vol VRP pre-event; re-enable post-collapse."""
    c = _validate_cfg(cfg)
    now = _require_int(now_ms, "now_ms", min_val=1)
    if action_mode not in _VALID_ACTION_MODES:
        raise MeshValidationError("INVALID_ACTION_MODE", f"unsupported action_mode={action_mode!r}")

    vol_ok, vol_info, fail_closed_reasons = _evaluate_vol_context(vol_context, now_ms=now, cfg=c)

    pre_event_alert = bool(event_risk["pre_event_tail_alert"])
    box_stress_regime = str(treasury_box["r1_box_stress_regime"])
    box_stress_triggered = bool(treasury_box["r1_box_stress_triggered"])
    upstream_ok = bool(event_risk["telemetry_valid"]) and bool(treasury_box["telemetry_valid"])
    eff_alert = pre_event_alert or (not vol_ok) or (not upstream_ok)
    eff_box_regime = box_stress_regime if (vol_ok and upstream_ok) else "UNKNOWN_FAIL_CLOSED"

    overlay_plan_summary: dict[str, Any] | None = None
    options_ok = True
    eff_defcon = base_defcon
    otm_tail_hedge_locked = eff_alert or box_stress_triggered or action_mode in ("HALT", "FLATTEN")
    tail_hedge_budget_usd = _ZERO
    hedge_order_count = 0
    unwind_flag_count = 0
    new_short_gamma_allowed = not (otm_tail_hedge_locked or action_mode in ("REDUCE_ONLY", "HALT", "FLATTEN"))

    if option_legs or perp_legs:
        try:
            book = aggregate_options_book(
                option_legs, perp_legs, now_ms=now, max_age_ms=c.options_max_age_ms,
            )
            overlay = apply_event_risk_overlay_to_hedge_plan(
                book,
                now_ms=now,
                instruments=hedge_instruments,
                mandate=c.options_mandate,
                defcon=base_defcon,
                event_entropy_score=event_risk["event_entropy_score"],
                pre_event_tail_alert=eff_alert,
                vol_collapse_detected=bool(vol_info["vol_collapse_detected"]),
                box_stress_regime=eff_box_regime,
                action_mode=action_mode,
            )
            plan = overlay["hedge_plan"]
            eff_defcon = overlay["effective_defcon"]
            otm_tail_hedge_locked = bool(overlay["otm_tail_hedge_lock"])
            tail_hedge_budget_usd = _q4(overlay["otm_tail_hedge_directive"]["reference_tail_hedge_budget_usd"])
            hedge_order_count = len(plan.orders)
            unwind_flag_count = len(plan.unwind_flags)
            new_short_gamma_allowed = bool(plan.new_short_gamma_allowed) and action_mode == "NORMAL"
            overlay_plan_summary = {
                "effective_defcon": eff_defcon,
                "band_multiplier": plan.band_multiplier,
                "option_leg_count": len(book.option_legs),
                "perp_leg_count": len(book.perp_legs),
                "dollar_delta_usd": _q4(book.totals.dollar_delta_usd),
                "dollar_gamma_1pct_usd": _q4(book.totals.dollar_gamma_1pct_usd),
                "dollar_vega_1vol_usd": _q4(book.totals.dollar_vega_1vol_usd),
                "hedge_order_count": hedge_order_count,
                "unwind_flag_count": unwind_flag_count,
                "new_short_gamma_allowed": new_short_gamma_allowed,
                "dry_run_only": True,
                "requires_owner_approval": True,
            }
        except ThreePlaneIsolationError:
            raise MeshPrivacyIsolationError("forbidden secret, signing, or customer field in options book") from None
        except (OptionsTelemetryError, ValueError):
            options_ok = False
            fail_closed_reasons.append("OPTIONS_BOOK_TELEMETRY_FAIL_CLOSED")
            eff_defcon = DEFCON_2_SEVERE
            otm_tail_hedge_locked = True
            new_short_gamma_allowed = False
    else:
        if eff_box_regime == "CRISIS" or action_mode == "FLATTEN":
            eff_defcon = DEFCON_1_EMERGENCY
        elif eff_alert or box_stress_triggered or eff_box_regime == "UNKNOWN_FAIL_CLOSED":
            eff_defcon = DEFCON_2_SEVERE
        elif event_risk["event_entropy_score"] >= _D("0.55") or eff_box_regime == "ELEVATED":
            eff_defcon = DEFCON_3_ELEVATED

    telemetry_valid = vol_ok and options_ok and upstream_ok
    box_bp = treasury_box["box_over_tbill_bp"]
    catbond_box_calm = box_bp is not None and box_bp < CATBOND_BOX_STRESS_BP
    calm_uptrend = bool(vol_info["btc_above_ma200"] and vol_info["ma200_rising"])

    if not telemetry_valid:
        short_vol_vrp_paused = True
        vrp_wing_hedged_reenabled = False
        vrp_status = "PAUSED_FAIL_CLOSED_TELEMETRY"
        otm_tail_hedge_locked = True
    elif action_mode in ("HALT", "FLATTEN", "REDUCE_ONLY"):
        short_vol_vrp_paused = True
        vrp_wing_hedged_reenabled = False
        vrp_status = f"PAUSED_ACTION_MODE_{action_mode}"
    elif pre_event_alert:
        short_vol_vrp_paused = True
        vrp_wing_hedged_reenabled = False
        vrp_status = "PAUSED_PRE_EVENT_TAIL_ALERT"
        otm_tail_hedge_locked = True
    elif box_stress_triggered or not catbond_box_calm:
        short_vol_vrp_paused = True
        vrp_wing_hedged_reenabled = False
        vrp_status = "PAUSED_R1_BOX_STRESS"
        otm_tail_hedge_locked = True
    elif bool(vol_info["vol_collapse_detected"]) and calm_uptrend and event_risk["event_entropy_score"] < _D("0.45"):
        short_vol_vrp_paused = False
        vrp_wing_hedged_reenabled = True
        vrp_status = "REENABLED_POST_EVENT_VOL_COLLAPSE_WING_HEDGED"
        otm_tail_hedge_locked = False
    elif calm_uptrend and event_risk["event_entropy_score"] < c.pre_event_entropy_threshold:
        short_vol_vrp_paused = False
        vrp_wing_hedged_reenabled = False
        vrp_status = "ACTIVE_CALM_WING_HEDGED"
    else:
        short_vol_vrp_paused = True
        vrp_wing_hedged_reenabled = False
        vrp_status = "PAUSED_TREND_OR_REGIME_GATE"

    # Verify closing an existing short-vol leg is NEVER blocked under current overlay
    close_screen = screen_event_conditioned_option_trade(
        existing_contracts=_D("-5"),
        trade_contracts=_D("5"),
        defcon=eff_defcon,
        pre_event_tail_alert=eff_alert,
        box_stress_regime=eff_box_regime,
        action_mode=action_mode,
    )

    return {
        "telemetry_valid": telemetry_valid,
        "effective_defcon": eff_defcon,
        "otm_tail_hedge_locked": otm_tail_hedge_locked,
        "otm_tail_hedge_target_wing_delta": CATBOND_WING_DELTA,
        "otm_tail_hedge_budget_usd": tail_hedge_budget_usd,
        "short_vol_vrp_paused": short_vol_vrp_paused,
        "vrp_wing_hedged_reenabled": vrp_wing_hedged_reenabled,
        "vrp_status": vrp_status,
        "vrp_catbond_vol_target_scale": CATBOND_HALF_VOL_SCALE,
        "vrp_catbond_box_threshold_bp": CATBOND_BOX_STRESS_BP,
        "new_short_gamma_allowed": new_short_gamma_allowed,
        "risk_reduction_verified_unblocked": bool(close_screen.allowed),
        "vol_regime": vol_info,
        "options_book_overlay": overlay_plan_summary,
        "fail_closed_reasons": sorted(set(fail_closed_reasons)),
    }


# ---------------------------------------------------------------------------
# Pillar 4: Macro x MT5 Demo Session & Triple-Swap Conditioning
# ---------------------------------------------------------------------------


def evaluate_macro_mt5_pillar(
    *,
    event_risk: Mapping[str, Any],
    treasury_box: Mapping[str, Any],
    macro_regime_df: Any = None,
    yield_diff_bp: Decimal | int | str | None = None,
    weekday_utc: int = TRIPLE_SWAP_WEEKDAY,
    mt5_account_mode: str | int = "DEMO",
    mt5_server: str = "ICMarketsSC-Demo01",
    action_mode: str = "NORMAL",
    current_mt5_exposure_scale: Decimal | int | str = _ONE,
    live: bool = False,
    cfg: MeshConfig | None = None,
) -> dict[str, Any]:
    """Pillar 4: condition macro & MT5 demo S1/S2/triple-swap sleeves (LIVE MT5 HARD-BLOCKED)."""
    _validate_cfg(cfg)
    gov = _enforce_mt5_demo_hard_block(account_mode=mt5_account_mode, server=mt5_server, live=live)
    if action_mode not in _VALID_ACTION_MODES:
        raise MeshValidationError("INVALID_ACTION_MODE", f"unsupported action_mode={action_mode!r}")

    fail_closed_reasons: list[str] = []
    upstream_ok = bool(event_risk["telemetry_valid"]) and bool(treasury_box["telemetry_valid"])

    try:
        if yield_diff_bp is not None:
            eff_yield_diff_bp = _require_decimal(yield_diff_bp, "yield_diff_bp", allow_negative=True)
        else:
            tbill = treasury_box["tbill_benchmark_apr_pct"]
            net_box_bp = treasury_box["net_treasury_vs_box_bp"]
            if tbill is not None:
                # Real USD carry baseline: positive T-bill rate (in bp) adjusted by net box pickup
                eff_yield_diff_bp = _q4(tbill * _HUNDRED + (net_box_bp if net_box_bp is not None else _ZERO))
            else:
                eff_yield_diff_bp = _ZERO
        cur_scale = _require_decimal(current_mt5_exposure_scale, "current_mt5_exposure_scale", allow_zero=True)
        wk = _require_int(weekday_utc, "weekday_utc", min_val=0, max_val=6)
    except MeshValidationError as exc:
        fail_closed_reasons.append(f"MACRO_MT5_INPUT_ERROR:{exc.code}")
        eff_yield_diff_bp = _ZERO
        cur_scale = _ONE
        wk = TRIPLE_SWAP_WEEKDAY

    telemetry_valid = upstream_ok and len(fail_closed_reasons) == 0
    eff_entropy = event_risk["event_entropy_score"] if telemetry_valid else _ONE
    eff_alert = bool(event_risk["pre_event_tail_alert"]) or (not telemetry_valid)
    eff_cb_shock = bool(event_risk["central_bank_shock_active"]) or (not telemetry_valid)
    eff_box_regime = str(treasury_box["r1_box_stress_regime"]) if telemetry_valid else "UNKNOWN_FAIL_CLOSED"
    eff_box_mult = treasury_box["r1_deleverage_multiplier"] if telemetry_valid else _D("0.50")

    mt5_cond = condition_mt5_demo_sessions_and_triple_swap(
        event_entropy_score=eff_entropy,
        central_bank_shock_active=eff_cb_shock,
        pre_event_tail_alert=eff_alert,
        yield_diff_bp=eff_yield_diff_bp,
        box_stress_regime=eff_box_regime,
        box_stress_mult=eff_box_mult,
        weekday_utc=wk,
        account_mode=mt5_account_mode,
        server=mt5_server,
        action_mode=action_mode,
        current_exposure_scale=cur_scale,
        live=False,
    )

    # Exact Decimal scalar macro conditioning multiplier aligned with macro_cross_asset_alpha
    with localcontext(_CTX):
        if action_mode in ("HALT", "FLATTEN"):
            macro_mult = _ZERO
            macro_tag = f"MESH_{action_mode}"
        elif eff_alert:
            macro_mult = _q4(_HALF * eff_box_mult)
            macro_tag = "MESH_PRE_EVENT_DERISK"
        elif eff_box_mult < _ONE:
            taper = max(_D("0.55"), _ONE - _D("0.35") * eff_entropy)
            macro_mult = _q4(taper * eff_box_mult)
            macro_tag = "MESH_BOX_STRESS_DERISK"
        else:
            taper = max(_D("0.65"), _ONE - _D("0.35") * eff_entropy)
            if eff_entropy < _D("0.45") and eff_yield_diff_bp >= _D("50"):
                carry_tilt = _ONE + min(_D("0.15"), eff_yield_diff_bp / _D("1000"))
                macro_tag = "MESH_CALM_HIGH_CARRY"
            elif eff_yield_diff_bp < _D("-100"):
                carry_tilt = max(_D("0.75"), _ONE + eff_yield_diff_bp / _D("1000"))
                macro_tag = "MESH_ADVERSE_CARRY_DAMPEN"
            else:
                carry_tilt = _ONE
                macro_tag = "MESH_NORMAL"
            macro_mult = _q4(min(_D("1.15"), taper * eff_box_mult * carry_tilt))

    macro_df_summary: dict[str, Any] | None = None
    if macro_regime_df is not None:
        try:
            conditioned_df = condition_macro_risk_scale_with_mesh(
                macro_regime_df,
                event_entropy_score=float(eff_entropy),
                pre_event_tail_alert=eff_alert,
                yield_diff_bp=float(eff_yield_diff_bp),
                box_stress_mult=float(eff_box_mult),
                action_mode=action_mode,
            )
            if len(conditioned_df) > 0:
                last_rs = _D(str(round(float(conditioned_df["conditioned_risk_scale"].iloc[-1]), 6)))
                mean_rs = _D(str(round(float(conditioned_df["conditioned_risk_scale"].mean()), 6)))
            else:
                last_rs = _ZERO
                mean_rs = _ZERO
            macro_df_summary = {
                "bars": int(len(conditioned_df)),
                "latest_conditioned_risk_scale": last_rs,
                "mean_conditioned_risk_scale": mean_rs,
                "latest_mesh_regime": (
                    str(conditioned_df["mesh_regime"].iloc[-1]) if len(conditioned_df) > 0 else macro_tag
                ),
                "reduce_only_exempt": True,
            }
        except (ValueError, KeyError, TypeError):
            fail_closed_reasons.append("MACRO_REGIME_DF_INVALID")
            telemetry_valid = False
            macro_mult = _ZERO
            macro_tag = "MESH_FAIL_CLOSED"

    return {
        "telemetry_valid": telemetry_valid,
        "mt5_demo_only": MT5_DEMO_ONLY,
        "live_mt5_forbidden": LIVE_MT5_FORBIDDEN,
        "mt5_demo_governance": gov,
        "yield_diff_bp": _q4(eff_yield_diff_bp),
        "macro_mesh_multiplier": macro_mult,
        "macro_mesh_regime": macro_tag,
        "macro_regime_df_summary": macro_df_summary,
        "mt5_demo_conditioning": {
            "s1_session_scale": _D(mt5_cond["s1_session_scale"]),
            "s2_session_scale": _D(mt5_cond["s2_session_scale"]),
            "cfd_triple_swap_scale": _D(mt5_cond["cfd_triple_swap_scale"]),
            "weekday_utc": int(mt5_cond["weekday_utc"]),
            "swap_nights": int(mt5_cond["swap_nights"]),
            "is_triple_swap_wednesday": bool(mt5_cond["is_triple_swap_wednesday"]),
            "allow_new_entries": bool(mt5_cond["allow_new_entries"]),
            "allow_risk_reduction": bool(mt5_cond["allow_risk_reduction"]),
            "reduce_only_exempt": bool(mt5_cond["reduce_only_exempt"]),
            "regime_tag": str(mt5_cond["regime_tag"]),
        },
        "reduce_only_exempt": True,
        "fail_closed_reasons": sorted(set(fail_closed_reasons)),
    }


# ---------------------------------------------------------------------------
# Risk-Reduction Exemption & Action Gate
# ---------------------------------------------------------------------------


def evaluate_mesh_action_gate(
    snapshot: Mapping[str, Any],
    *,
    intent: str,
    venue: str = "hyperliquid",
    mt5_account_mode: str | int = "DEMO",
    mt5_server: str = "ICMarketsSC-Demo01",
    live: bool = False,
) -> dict[str, Any]:
    """Gate a proposed desk action against the mesh snapshot.

    Invariants:
      1. LIVE MT5 / `live=True` is ALWAYS hard-blocked (`MeshLiveMt5BlockedError`).
      2. Risk reductions (`REDUCE_ONLY`, `HALT`, `FLATTEN`, `CLOSE_SHORT_VOL`,
         `LOCK_OTM_TAIL_HEDGE`) are NEVER blocked under any stress/alert/fail-closed state.
      3. New risk entries fail closed whenever telemetry is invalid or pillar guards pause them.
    """
    if live:
        raise MeshLiveMt5BlockedError("LIVE ORDER EXECUTION HARD-BLOCKED: Wave 30-B mesh is PAPER_SHADOW_ONLY.")
    v_norm = str(venue).strip().lower()
    if v_norm in ("mt5", "mt5_demo", "icmarkets", "icmarkets_mt5"):
        _enforce_mt5_demo_hard_block(account_mode=mt5_account_mode, server=mt5_server, live=False)

    act = str(intent).strip().upper()
    if act in _RISK_REDUCTION_INTENTS:
        return {
            "intent": act,
            "venue": v_norm,
            "allowed": True,
            "risk_reduction_exempt": True,
            "reason": "RISK_REDUCTION_NEVER_BLOCKED",
            "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE,
        }

    if act not in _RISK_ADDITION_INTENTS:
        return {
            "intent": act,
            "venue": v_norm,
            "allowed": False,
            "risk_reduction_exempt": False,
            "reason": "UNKNOWN_INTENT_FAIL_CLOSED",
            "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE,
        }

    summary = snapshot.get("summary") if isinstance(snapshot, Mapping) else None
    if not isinstance(summary, Mapping) or not summary.get("telemetry_valid", False):
        return {
            "intent": act,
            "venue": v_norm,
            "allowed": False,
            "risk_reduction_exempt": False,
            "reason": "BLOCKED_FAIL_CLOSED_TELEMETRY",
            "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE,
        }

    mode = str(snapshot.get("action_mode", "NORMAL"))
    if mode in ("REDUCE_ONLY", "HALT", "FLATTEN"):
        return {
            "intent": act,
            "venue": v_norm,
            "allowed": False,
            "risk_reduction_exempt": False,
            "reason": f"BLOCKED_BY_ACTION_MODE_{mode}",
            "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE,
        }

    opt = snapshot.get("options_vrp", {})
    tr = snapshot.get("treasury_box", {})
    mt5 = snapshot.get("macro_mt5", {}).get("mt5_demo_conditioning", {})

    if act == "OPEN_SHORT_VOL_VRP":
        allowed = not bool(opt.get("short_vol_vrp_paused", True))
        reason = "ALLOWED_WING_HEDGED_VRP" if allowed else f"BLOCKED_{opt.get('vrp_status', 'VRP_PAUSED')}"
    elif act == "BORROW_R1_BOX":
        allowed = bool(tr.get("allow_new_borrowing", False))
        reason = "ALLOWED_R1_BOX_BORROW" if allowed else f"BLOCKED_BOX_STRESS_{tr.get('r1_box_stress_regime', 'UNKNOWN')}"
    elif act == "OPEN_MT5_S1_S2":
        allowed = bool(mt5.get("allow_new_entries", False)) and _D(str(mt5.get("s1_session_scale", "0"))) > _ZERO
        reason = "ALLOWED_MT5_DEMO_SESSION" if allowed else f"BLOCKED_MT5_{mt5.get('regime_tag', 'FROZEN')}"
    elif act == "OPEN_MT5_TRIPLE_SWAP":
        allowed = bool(mt5.get("allow_new_entries", False)) and _D(str(mt5.get("cfd_triple_swap_scale", "0"))) > _ZERO
        reason = "ALLOWED_MT5_DEMO_TRIPLE_SWAP" if allowed else f"BLOCKED_MT5_TRIPLE_SWAP_{mt5.get('regime_tag', 'FROZEN')}"
    else:  # OPEN_MACRO_RISK
        allowed = _D(str(snapshot.get("macro_mt5", {}).get("macro_mesh_multiplier", "0"))) > _ZERO
        reason = "ALLOWED_MACRO_RISK" if allowed else "BLOCKED_MACRO_ZERO_SCALE"

    return {
        "intent": act,
        "venue": v_norm,
        "allowed": allowed,
        "risk_reduction_exempt": False,
        "reason": reason,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
    }


# ---------------------------------------------------------------------------
# Master Unified Mesh Snapshot Builder & Tamper-Evident Verification
# ---------------------------------------------------------------------------


def build_macro_event_vol_treasury_mesh_snapshot(
    *,
    now_ms: int,
    prediction_quotes: Sequence[BinaryOutcomeQuote | Mapping[str, Any]] = (),
    prediction_event_hedges: Sequence[EventPerpHedge | Mapping[str, Any]] = (),
    weather_markets_with_forecasts: Sequence[
        tuple[WeatherMarketSpec | Mapping[str, Any], Sequence[EnsembleModelForecast | Mapping[str, Any]]]
    ] = (),
    weather_observations: Sequence[WeatherTailObservation | Mapping[str, Any]] = (),
    treasury_venues: Sequence[YieldVenue | Mapping[str, Any]] = (),
    box_quotes: Sequence[BoxSpreadQuote] = (),
    rate_quotes: Sequence[RateQuote] = (),
    box_mid_apr_pct: Decimal | int | str | None = None,
    box_lend_apr_pct: Decimal | int | str | None = None,
    box_borrow_apr_pct: Decimal | int | str | None = None,
    tbill_benchmark_apr_pct: Decimal | int | str | None = None,
    sofr_apr_pct: Decimal | int | str | None = None,
    depeg_haircuts_pct_by_asset: Mapping[str, Any] | None = None,
    option_legs: Sequence[OptionPositionLeg | Mapping[str, Any]] = (),
    perp_legs: Sequence[PerpDeltaLeg | Mapping[str, Any]] = (),
    hedge_instruments: Sequence[HedgeInstrument | Mapping[str, Any]] = (),
    vol_context: VolRegimeContext | Mapping[str, Any] | None = None,
    macro_regime_df: Any = None,
    yield_diff_bp: Decimal | int | str | None = None,
    weekday_utc: int = TRIPLE_SWAP_WEEKDAY,
    base_defcon: str = DEFCON_5_CALM,
    mt5_account_mode: str | int = "DEMO",
    mt5_server: str = "ICMarketsSC-Demo01",
    action_mode: str = "NORMAL",
    current_mt5_exposure_scale: Decimal | int | str = _ONE,
    live: bool = False,
    cfg: MeshConfig | None = None,
) -> dict[str, Any]:
    """Build canonical, viewer-safe `apex.macro_event_vol_treasury_mesh.v1` snapshot."""
    # Unconditional live/MT5 demo boundary BEFORE touching telemetry
    _enforce_mt5_demo_hard_block(account_mode=mt5_account_mode, server=mt5_server, live=live)
    c = _validate_cfg(cfg)
    now = _require_int(now_ms, "now_ms", min_val=1)
    if action_mode not in _VALID_ACTION_MODES:
        raise MeshValidationError("INVALID_ACTION_MODE", f"unsupported action_mode={action_mode!r}")

    event_risk = evaluate_event_risk_pillar(
        now_ms=now,
        prediction_quotes=prediction_quotes,
        prediction_event_hedges=prediction_event_hedges,
        weather_markets_with_forecasts=weather_markets_with_forecasts,
        weather_observations=weather_observations,
        cfg=c,
    )
    treasury_box = evaluate_treasury_box_pillar(
        now_ms=now,
        treasury_venues=treasury_venues,
        box_quotes=box_quotes,
        rate_quotes=rate_quotes,
        box_mid_apr_pct=box_mid_apr_pct,
        box_lend_apr_pct=box_lend_apr_pct,
        box_borrow_apr_pct=box_borrow_apr_pct,
        tbill_benchmark_apr_pct=tbill_benchmark_apr_pct,
        sofr_apr_pct=sofr_apr_pct,
        depeg_haircuts_pct_by_asset=depeg_haircuts_pct_by_asset,
        defcon_level=base_defcon,
        cfg=c,
    )
    options_vrp = evaluate_options_vrp_pillar(
        now_ms=now,
        event_risk=event_risk,
        treasury_box=treasury_box,
        option_legs=option_legs,
        perp_legs=perp_legs,
        hedge_instruments=hedge_instruments,
        vol_context=vol_context,
        base_defcon=base_defcon,
        action_mode=action_mode,
        cfg=c,
    )
    macro_mt5 = evaluate_macro_mt5_pillar(
        event_risk=event_risk,
        treasury_box=treasury_box,
        macro_regime_df=macro_regime_df,
        yield_diff_bp=yield_diff_bp,
        weekday_utc=weekday_utc,
        mt5_account_mode=mt5_account_mode,
        mt5_server=mt5_server,
        action_mode=action_mode,
        current_mt5_exposure_scale=current_mt5_exposure_scale,
        live=False,
        cfg=c,
    )

    all_fail_closed = sorted(set(
        event_risk["fail_closed_reasons"]
        + treasury_box["fail_closed_reasons"]
        + options_vrp["fail_closed_reasons"]
        + macro_mt5["fail_closed_reasons"]
    ))
    telemetry_valid = (
        bool(event_risk["telemetry_valid"])
        and bool(treasury_box["telemetry_valid"])
        and bool(options_vrp["telemetry_valid"])
        and bool(macro_mt5["telemetry_valid"])
    )

    mt5_cond = macro_mt5["mt5_demo_conditioning"]
    summary = {
        "telemetry_valid": telemetry_valid,
        "mesh_status": "OK" if telemetry_valid else "FAIL_CLOSED_DEFENSIVE",
        "event_entropy_score": event_risk["event_entropy_score"],
        "pre_event_tail_alert": bool(event_risk["pre_event_tail_alert"]),
        "central_bank_shock_active": bool(event_risk["central_bank_shock_active"]),
        "weather_extreme_tail_prob": event_risk["weather_extreme_tail_prob"],
        "otm_tail_hedge_locked": bool(options_vrp["otm_tail_hedge_locked"]),
        "short_vol_vrp_paused": bool(options_vrp["short_vol_vrp_paused"]),
        "vrp_wing_hedged_reenabled": bool(options_vrp["vrp_wing_hedged_reenabled"]),
        "vrp_status": options_vrp["vrp_status"],
        "net_treasury_vs_box_bp": treasury_box["net_treasury_vs_box_bp"],
        "box_over_tbill_bp": treasury_box["box_over_tbill_bp"],
        "r1_box_stress_regime": treasury_box["r1_box_stress_regime"],
        "r1_box_stress_triggered": bool(treasury_box["r1_box_stress_triggered"]),
        "r1_deleverage_multiplier": treasury_box["r1_deleverage_multiplier"],
        "macro_mesh_multiplier": macro_mt5["macro_mesh_multiplier"],
        "mt5_s1_session_scale": mt5_cond["s1_session_scale"],
        "mt5_s2_session_scale": mt5_cond["s2_session_scale"],
        "mt5_cfd_triple_swap_scale": mt5_cond["cfd_triple_swap_scale"],
        "mt5_regime_tag": mt5_cond["regime_tag"],
        "reduce_only_exempt": True,
        "halt_flatten_never_blocked": True,
        "fail_closed_reasons": all_fail_closed,
    }

    raw_payload: dict[str, Any] = {
        "schema": SCHEMA,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "mt5_demo_only": MT5_DEMO_ONLY,
        "live_mt5_forbidden": LIVE_MT5_FORBIDDEN,
        "viewer_safe": True,
        "execution_mode": EXECUTION_MODE,
        "now_ms": now,
        "action_mode": action_mode,
        "summary": summary,
        "event_risk": event_risk,
        "treasury_box": treasury_box,
        "options_vrp": options_vrp,
        "macro_mt5": macro_mt5,
    }
    clean = _canonicalize_viewer_safe(raw_payload)
    clean["snapshot_sha256"] = _sha256_canonical(clean)
    return clean


def verify_macro_event_vol_treasury_mesh_snapshot(snapshot: Mapping[str, Any]) -> bool:
    """Verify schema, paper/demo safety flags, viewer safety, and SHA-256 integrity."""
    if not isinstance(snapshot, Mapping):
        return False
    if snapshot.get("schema") != SCHEMA:
        return False
    if (
        snapshot.get("paper_shadow_only") is not True
        or snapshot.get("live_order_capable") is not False
        or snapshot.get("mt5_demo_only") is not True
        or snapshot.get("live_mt5_forbidden") is not True
        or snapshot.get("viewer_safe") is not True
    ):
        return False
    stored = snapshot.get("snapshot_sha256")
    if not isinstance(stored, str) or _SHA256_RE.fullmatch(stored) is None:
        return False
    try:
        if find_forbidden_keys(snapshot) or viewer_safe_violations(snapshot):
            return False
        canonical = _canonical_json(snapshot)
        if _ADDRESS_RE.search(canonical) or _LONG_HEX_RE.search(canonical):
            return False
        expected = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        return hmac.compare_digest(stored, expected)
    except (MeshValidationError, MeshPrivacyIsolationError, TypeError, ValueError, RecursionError):
        return False


# ---------------------------------------------------------------------------
# Offline Sample Timeline & Mandatory prefix_sha256 Causal Invariance Proof
# ---------------------------------------------------------------------------


def build_offline_sample_mesh_timeline(base_now_ms: int = SAMPLE_NOW_MS) -> list[dict[str, Any]]:
    """Build deterministic 5-frame cross-asset timeline for causal prefix_sha256 proofs.

    Frame 0: Calm high-carry regime (low event entropy, normal box spread, MT5 scale-up)
    Frame 1: Pre-FOMC + extreme weather tail alert (high entropy -> tail hedge lock, VRP pause, MT5 de-risk)
    Frame 2: R1 box-spread stress >= 100 bp over T-bills (box-stress de-leveraging + lend into spike)
    Frame 3: Post-event vol collapse (low entropy, IV drop >= 15%, normal box -> VRP re-enabled)
    Frame 4: Calm carry normalization with slight elevation
    """
    now0 = _require_int(base_now_ms, "base_now_ms", min_val=1)
    step_ms = 60_000  # 1 minute causal steps

    specs = [
        # (yes_bid, yes_ask, wx_tail, wx_ent, box_mid, box_lend, tbill, prior_iv, cur_iv, rv, yd_bp)
        ("0.07", "0.09", "0.06", "0.18", "4.55", "4.48", "4.20", "52", "50", "42", "120"),
        ("0.47", "0.51", "0.42", "0.86", "4.60", "4.52", "4.20", "68", "72", "44", "40"),
        ("0.30", "0.34", "0.14", "0.40", "5.35", "5.25", "4.20", "72", "70", "48", "20"),
        ("0.04", "0.06", "0.05", "0.15", "4.45", "4.38", "4.20", "74", "54", "42", "90"),
        ("0.11", "0.13", "0.08", "0.22", "4.52", "4.44", "4.20", "54", "52", "43", "105"),
    ]
    frames: list[dict[str, Any]] = []
    for idx, (yb, ya, wxt, wxe, bmid, blend, tb, piv, civ, rv, yd) in enumerate(specs):
        ts = now0 + idx * step_ms
        no_b = _ONE - _D(ya) - _D("0.02")
        no_a = _ONE - _D(yb)
        q = BinaryOutcomeQuote(
            market_id=f"fomc-rate-{idx}",
            event_group="fomc-rate-decision",
            outcome_label="fed 25bp hike",
            venue="polymarket",
            yes_bid=_D(yb),
            yes_ask=_D(ya),
            no_bid=no_b,
            no_ask=no_a,
            depth_usd=_D("50000"),
            resolution_ts_ms=ts + 2 * _DAY_MS,
            ts_ms=ts - 1_000,
            resolution_source="federal-reserve-release",
        )
        wx = WeatherTailObservation(
            station_id="KNYC",
            metric="TMAX_F",
            extreme_tail_prob=_D(wxt),
            ensemble_entropy=_D(wxe),
            forecast_ts_ms=ts - 3_600_000,
            settlement_ts_ms=ts + _DAY_MS,
            label=f"knyc-tail-{idx}",
        )
        venues = (
            YieldVenue("cash_t0", "Custody cash", "USDC", TREASURY_T0, _D("600000.00"), _D("0.00"), _D("0"), _D("0"), _D("100"), 0, _D("0"), ts_ms=ts - 1_000),
            YieldVenue("tbill_24h", "Tokenized T-Bills", "USYC", "T24_DAY", _D("400000.00"), _D(tb), _D("0"), _D("20"), _D("60"), 86_400, _D("1"), ts_ms=ts - 1_000),
        )
        vc = VolRegimeContext(
            prior_iv_pct=_D(piv),
            current_iv_pct=_D(civ),
            realized_vol_pct=_D(rv),
            btc_above_ma200=True,
            ma200_rising=True,
            ts_ms=ts - 1_000,
        )
        frames.append({
            "now_ms": ts,
            "prediction_quotes": (q,),
            "weather_observations": (wx,),
            "treasury_venues": venues,
            "box_mid_apr_pct": _D(bmid),
            "box_lend_apr_pct": _D(blend),
            "tbill_benchmark_apr_pct": _D(tb),
            "sofr_apr_pct": _D("4.30"),
            "vol_context": vc,
            "yield_diff_bp": _D(yd),
            "weekday_utc": TRIPLE_SWAP_WEEKDAY,
        })
    return frames


def mesh_digest_series(frames: Sequence[Mapping[str, Any]], cfg: MeshConfig | None = None) -> list[int]:
    """Evaluate a timeline frame-by-frame causally, returning 256-bit snapshot digests.

    Malformed, non-advancing, or negatively-perturbed suffix frames (such as those generated
    by `apex.replay_harness.prove_causality`) yield a deterministic fail-closed digest while
    leaving earlier prefix digests completely unaffected. Live-MT5 and privacy-isolation
    violations still raise immediately.
    """
    if not frames:
        raise MeshValidationError("EMPTY_TIMELINE", "frames must be non-empty")
    c = _validate_cfg(cfg)
    digests: list[int] = []
    prev_ts: int | None = None
    for frame in frames:
        if not isinstance(frame, Mapping):
            digests.append(int(_sha256_canonical({"schema": SCHEMA, "status": "INVALID_REPLAY_FRAME"}), 16))
            continue
        try:
            now = _require_int(frame.get("now_ms"), "now_ms", min_val=1)
            if prev_ts is not None and now < prev_ts:
                raise MeshValidationError("NON_MONOTONIC_TIMELINE", "frame now_ms decreased")
            snap = build_macro_event_vol_treasury_mesh_snapshot(
                now_ms=now,
                prediction_quotes=frame.get("prediction_quotes", ()),
                prediction_event_hedges=frame.get("prediction_event_hedges", ()),
                weather_markets_with_forecasts=frame.get("weather_markets_with_forecasts", ()),
                weather_observations=frame.get("weather_observations", ()),
                treasury_venues=frame.get("treasury_venues", ()),
                box_quotes=frame.get("box_quotes", ()),
                rate_quotes=frame.get("rate_quotes", ()),
                box_mid_apr_pct=frame.get("box_mid_apr_pct"),
                box_lend_apr_pct=frame.get("box_lend_apr_pct"),
                box_borrow_apr_pct=frame.get("box_borrow_apr_pct"),
                tbill_benchmark_apr_pct=frame.get("tbill_benchmark_apr_pct"),
                sofr_apr_pct=frame.get("sofr_apr_pct"),
                depeg_haircuts_pct_by_asset=frame.get("depeg_haircuts_pct_by_asset"),
                option_legs=frame.get("option_legs", ()),
                perp_legs=frame.get("perp_legs", ()),
                hedge_instruments=frame.get("hedge_instruments", ()),
                vol_context=frame.get("vol_context"),
                macro_regime_df=frame.get("macro_regime_df"),
                yield_diff_bp=frame.get("yield_diff_bp"),
                weekday_utc=frame.get("weekday_utc", TRIPLE_SWAP_WEEKDAY),
                base_defcon=frame.get("base_defcon", DEFCON_5_CALM),
                mt5_account_mode=frame.get("mt5_account_mode", "DEMO"),
                mt5_server=frame.get("mt5_server", "ICMarketsSC-Demo01"),
                action_mode=frame.get("action_mode", "NORMAL"),
                current_mt5_exposure_scale=frame.get("current_mt5_exposure_scale", _ONE),
                live=False,
                cfg=c,
            )
            prev_ts = now
            digests.append(int(snap["snapshot_sha256"], 16))
        except (MeshLiveMt5BlockedError, MeshPrivacyIsolationError):
            raise
        except MeshValidationError as exc:
            digests.append(
                int(_sha256_canonical({"schema": SCHEMA, "status": "INVALID_REPLAY_FRAME", "code": exc.code}), 16)
            )
    return digests


def _prefix_sha256(digests: Sequence[int]) -> str:
    h = hashlib.sha256()
    for val in digests:
        raw = f"{val:064x}".encode("ascii")
        h.update(len(raw).to_bytes(4, "big"))
        h.update(raw)
    return h.hexdigest()


def _retime_and_mutate_frame(
    frame: Mapping[str, Any],
    new_now_ms: int,
    rng: random.Random,
    *,
    mutate: bool,
    negate: bool,
) -> dict[str, Any]:
    out = dict(frame)
    out["now_ms"] = new_now_ms
    shift = _D("-0.05") if negate else (_D(str(rng.randint(1, 3))) / _D("100") if mutate else _ZERO)

    new_quotes = []
    for q in frame.get("prediction_quotes", ()):
        if isinstance(q, BinaryOutcomeQuote):
            yb = max(_D("0.02"), min(_D("0.92"), q.yes_bid + shift))
            ya = max(yb + _D("0.02"), min(_D("0.96"), q.yes_ask + shift))
            nb = max(_D("0.02"), min(_D("0.92"), _ONE - ya))
            na = max(nb + _D("0.02"), min(_D("0.96"), _ONE - yb))
            new_quotes.append(replace(
                q,
                yes_bid=yb,
                yes_ask=ya,
                no_bid=nb,
                no_ask=na,
                ts_ms=new_now_ms - 1_000,
                resolution_ts_ms=new_now_ms + 2 * _DAY_MS,
            ))
        else:
            new_quotes.append(q)
    out["prediction_quotes"] = tuple(new_quotes)

    new_wx = []
    for wx in frame.get("weather_observations", ()):
        if isinstance(wx, WeatherTailObservation):
            tp = max(_D("0.01"), min(_D("0.95"), _D(wx.extreme_tail_prob) + shift))
            en = max(_D("0.01"), min(_D("0.95"), _D(wx.ensemble_entropy) + shift))
            new_wx.append(replace(
                wx,
                extreme_tail_prob=tp,
                ensemble_entropy=en,
                forecast_ts_ms=new_now_ms - 3_600_000,
                settlement_ts_ms=new_now_ms + _DAY_MS,
            ))
        else:
            new_wx.append(wx)
    out["weather_observations"] = tuple(new_wx)

    new_venues = []
    for v in frame.get("treasury_venues", ()):
        if isinstance(v, YieldVenue):
            new_venues.append(replace(v, ts_ms=new_now_ms - 1_000))
        else:
            new_venues.append(v)
    out["treasury_venues"] = tuple(new_venues)

    vc = frame.get("vol_context")
    if isinstance(vc, VolRegimeContext):
        iv_bump = _D("-5") if negate else (_D(str(rng.randint(2, 6))) if mutate else _ZERO)
        out["vol_context"] = replace(
            vc,
            current_iv_pct=max(_D("10"), _D(vc.current_iv_pct) + iv_bump),
            ts_ms=new_now_ms - 1_000,
        )
    if frame.get("box_mid_apr_pct") is not None and (mutate or negate):
        bm_bump = _D("-0.20") if negate else _D("0.35")
        out["box_mid_apr_pct"] = _D(frame["box_mid_apr_pct"]) + bm_bump
    if frame.get("yield_diff_bp") is not None and (mutate or negate):
        out["yield_diff_bp"] = -_D(frame["yield_diff_bp"]) if negate else _D(frame["yield_diff_bp"]) + _D("40")
    return out


def prove_causality_prefix_sha256(
    frames: Sequence[Mapping[str, Any]] | None = None,
    *,
    cuts: Sequence[int] | None = None,
    seed: int = 0,
    cfg: MeshConfig | None = None,
    fn: Callable[[Sequence[Mapping[str, Any]]], Sequence[int]] | None = None,
) -> dict[str, Any]:
    """Prove bit-for-bit prefix_sha256 causal invariance across 5 future-suffix counterfactuals."""
    rows = list(build_offline_sample_mesh_timeline() if frames is None else frames)
    if len(rows) < 2:
        raise MeshValidationError("INSUFFICIENT_FRAMES", "prove_causality_prefix_sha256 requires >= 2 frames")
    seed_i = _require_int(seed, "seed", min_val=0)
    boundaries = (
        list(range(1, len(rows)))
        if cuts is None
        else sorted({_require_int(c_idx, "cut", min_val=1, max_val=len(rows) - 1) for c_idx in cuts})
    )
    if not boundaries:
        raise MeshValidationError("INVALID_CUTS", "at least one cut in [1, n-1] is required")

    signal_fn: Callable[[Sequence[Mapping[str, Any]]], Sequence[int]] = (
        fn if fn is not None else (lambda seq: mesh_digest_series(seq, cfg=cfg))
    )
    baseline = list(signal_fn(rows))
    if len(baseline) != len(rows):
        raise MeshValidationError("LENGTH_MISMATCH", "signal_fn output length must equal input length")

    rng = random.Random(seed_i)
    prefix_hashes: dict[int, str] = {}
    perturbation_names = ("truncate", "shuffle", "reverse", "negate", "perturb")

    for cut in boundaries:
        prefix = rows[:cut]
        suffix = rows[cut:]
        cut_ts = int(prefix[-1]["now_ms"])
        shuffled = suffix.copy()
        rng.shuffle(shuffled)

        def _build_suffix(seq: Sequence[Mapping[str, Any]], *, mutate: bool, negate: bool) -> list[dict[str, Any]]:
            return [
                _retime_and_mutate_frame(fr, cut_ts + k * 60_000, rng, mutate=mutate, negate=negate)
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
                offending = next(i for i, (a, b) in enumerate(zip(expected, observed)) if a != b)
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


def build_offline_sample_snapshot(now_ms: int = SAMPLE_NOW_MS) -> dict[str, Any]:
    """Emit a single deterministic offline sample `apex.macro_event_vol_treasury_mesh.v1` snapshot."""
    frame = build_offline_sample_mesh_timeline(now_ms)[0]
    return build_macro_event_vol_treasury_mesh_snapshot(**frame)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build offline Wave 30-B cross-asset intelligence mesh snapshot.")
    parser.add_argument("--offline-sample", action="store_true", required=True)
    args = parser.parse_args(argv)
    if args.offline_sample:
        print(json.dumps(build_offline_sample_snapshot(), sort_keys=True, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
