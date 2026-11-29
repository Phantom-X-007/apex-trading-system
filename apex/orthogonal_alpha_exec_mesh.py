"""Wave 30-C Pure Lane-A Intelligence Mesh: Orthogonal Alpha x Meta-Labeling x Regime-Detector x Execution-Alpha.

Fuses APEX's 5 core alpha-construction and execution-optimization engines into one
closed-loop, strictly causal, exact-`Decimal` alpha-to-execution intelligence mesh:

  1. Orthogonal Factor Decomposition (`apex.strategies.orthogonal_factors` + Gram-Schmidt):
     Causal 2-factor residual decomposition, analytical Ledoit-Wolf shrinkage covariance,
     and iterated Modified Gram-Schmidt orthogonalization eliminating sleeve collinearity.
  2. Regime Conditioning (`apex.regime_detector_engine`):
     Kritzman absorption ratio, Mahalanobis turbulence, EWMA vol expansion, Kaufman trend
     persistence, and C10 box-spread stress scaling mapped to regime multipliers & DEFCON.
  3. Meta-Labeling Probability Calibration (`apex.strategies.meta_labeling_filter`):
     Strictly purged & embargoed (`resolved_ts_ms + embargo_ms <= now_ms`) out-of-sample
     Platt/L2 probability calibration cutting low-conviction noise via smooth bet sizing.
  4. Alpha Combiner IC-Weighted Blend (`apex.alpha_combiner_engine`):
     Closed-family rejection, causal rolling Spearman IC weighting with per-family turnover
     penalties, and DEFCON-throttled risk-polytope portfolio allocation.
  5. Execution-Alpha Cost Gate (`apex.execution_alpha_optimizer`):
     Nets expected alpha bps against predicted ALO/maker-chase/TWAP/IOC implementation
     shortfall and alpha half-life decay — rejecting negative-net-of-cost trades before
     they bleed fees.

Hard Constitutional & Security Invariants
-----------------------------------------
- `PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`, `THREE_PLANE_ISOLATED = True`.
- ZERO `apex.live.*` imports, ZERO network I/O, ZERO wall-clock reads (explicit UTC `now_ms`),
  ZERO wallet/key/signing access, ZERO order submission.
- Exact `decimal.Decimal` arithmetic (60-digit isolated context); `NaN`, `sNaN`, `Inf`, `-Inf`,
  raw `float`/`bool` on exact fields, stale/future telemetry, and missing data fail closed.
- Risk reductions (`reduce_only`, `REDUCE_ONLY`, `HALT`, `FLATTEN`, `STOP_LOSS`,
  `EMERGENCY_FLATTEN`) are NEVER blocked — even under crisis, low meta-conviction,
  negative net alpha, or degraded upstream telemetry.
- Viewer-safe canonical JSON snapshot (`schema = "apex.orthogonal_alpha_exec_mesh.v1"`):
  zero floats, zero unmasked `0x` addresses, forbidden secret/PII/customer keys refused
  fail-closed without echoing, sealed with SHA-256 and verified via `hmac.compare_digest`.
- Mandatory causal lookahead-shuffling proof (`prove_alpha_exec_causality`) with built-in
  leaky negative control.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import random
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, fields
from decimal import (
    Context,
    Decimal,
    DecimalException,
    DivisionByZero,
    InvalidOperation,
    Overflow,
    ROUND_DOWN,
    ROUND_HALF_EVEN,
    localcontext,
)
from typing import Any

import pandas as pd

from apex.alpha_combiner_engine import (
    AlphaCombinerConfig,
    DEFCON_GROSS_MULTIPLIERS,
    SignalObservation,
    allocate_target_weights,
    combine_ic_weighted_alpha_with_family_gate,
    compute_causal_ic,
)
from apex.execution_alpha_optimizer import (
    DEFAULT_MAKER_FEE_BPS,
    DEFAULT_TAKER_FEE_BPS,
    ExecutionAlphaValidationError,
    OptimizerConfig,
    OrderExecutionContext,
    STYLE_IOC_IMMEDIATE_ESCALATE,
    ThreePlaneIsolationError,
    URGENCY_ALPHA_ENTRY,
    URGENCY_EMERGENCY_FLATTEN,
    URGENCY_REDUCE_RISK,
    URGENCY_ROUTINE_REBALANCE,
    evaluate_alpha_cost_gate,
)
from apex.regime_detector_engine import (
    REGIME_CORRELATION_CRISIS,
    REGIME_LIQUIDITY_CRUNCH,
    REGIME_MEAN_REVERTING,
    REGIME_TRENDING_CALM,
    REGIME_UNDETERMINED,
    REGIME_VOL_EXPANSION,
    RegimeDetectorConfig,
    RegimeInputError,
    build_regime_snapshot,
    compute_box_stress_multiplier,
    condition_alpha_for_regime,
    regime_to_defcon_level,
    synthetic_return_frames,
)
from apex.strategies.meta_labeling_filter import (
    apply_meta_sizing_to_cross_section,
    calibrate_meta_probabilities_oos,
)
from apex.strategies.orthogonal_factors import (
    extract_orthogonal_factor_signals,
)

# ---------------------------------------------------------------------------
# Module-level constitutional safety & schema constants
# ---------------------------------------------------------------------------

PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
THREE_PLANE_ISOLATED: bool = True
SCHEMA: str = "apex.orthogonal_alpha_exec_mesh.v1"

SAMPLE_NOW_MS: int = 1_795_996_800_000  # 2026-11-30T00:00:00Z (fixed deterministic fixture)

_D = Decimal
_ZERO = _D("0")
_ONE = _D("1")
_TWO = _D("2")
_HALF = _D("0.5")
_HUNDRED = _D("100")
_BPS = _D("10000")
_Q2 = _D("0.01")
_Q4 = _D("0.0001")
_Q6 = _D("0.000001")
_Q8 = _D("0.00000001")
_MAX_EPOCH_MS = 253_402_300_799_999  # 9999-12-31T23:59:59.999Z
_MAX_EXPONENT = 50
_MAX_STR_LEN = 128

_CTX = Context(
    prec=60,
    rounding=ROUND_HALF_EVEN,
    Emax=999_999,
    Emin=-999_999,
    traps=[InvalidOperation, DivisionByZero, Overflow],
)

VALID_ACTION_MODES: frozenset[str] = frozenset({"NORMAL", "REDUCE_ONLY", "HALT", "FLATTEN"})
VALID_SLEEVE_ARCHETYPES: frozenset[str] = frozenset({"balanced", "trend", "mean_reversion", "carry"})

_DEFCON_SEVERITY: dict[str, int] = {
    "DEFCON_5_CALM": 5,
    "DEFCON_4_GUARDED": 4,
    "DEFCON_3_ELEVATED": 3,
    "DEFCON_2_SEVERE": 2,
    "DEFCON_1_EMERGENCY": 1,
}

_IDENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,63}$")
_HASH64_RE = re.compile(r"^[0-9a-f]{64}$")
_ADDRESS_RE = re.compile(r"(?<![0-9A-Za-z])0[xX]([0-9a-fA-F]{4})[0-9a-fA-F]{32}([0-9a-fA-F]{4})(?![0-9A-Za-z])")
_LONG_HEX_RE = re.compile(r"0[xX][0-9a-fA-F]{41,}")
_KEY_NORMALIZE_RE = re.compile(r"[^a-z0-9]")

_SECRET_VALUE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b0x[0-9a-fA-F]{64}\b"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{16,}"),
    re.compile(r"-----" + r"BEGIN [A-Z0-9 ]*PRIVATE KEY" + r"-----"),
    re.compile(r"\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
)

_FORBIDDEN_EXACT_KEYS: frozenset[str] = frozenset({
    "apikey", "apisecret", "accesstoken", "accesskey", "authorization",
    "authtoken", "bearertoken", "clientsecret", "cookie", "credential",
    "credentials", "jwt", "key", "mnemonic", "passphrase", "password",
    "private", "privatekey", "privkey", "refreshtoken", "secret", "secretkey",
    "seed", "seedphrase", "signingkey", "signature", "token", "walletkey",
    "walletprivatekey", "email", "emailaddress", "phone", "phonenumber",
    "fullname", "firstname", "lastname", "dob", "dateofbirth", "ssn",
    "taxid", "passport", "passportnumber", "nationalid", "homeaddress",
    "ipaddress", "kyc", "kycdata", "cloid", "mainnetarmed",
})

_FORBIDDEN_KEY_PARTS: tuple[str, ...] = (
    "customer",
    "clientorder",
    "clientid",
    "clientaccount",
    "userorder",
    "userid",
    "privateflow",
    "privateorder",
    "privatebook",
    "privateexecution",
    "custody",
    "apikey",
    "apisecret",
    "privatekey",
    "privkey",
    "secret",
    "credential",
    "password",
    "passphrase",
    "mnemonic",
    "seedphrase",
    "accesstoken",
    "refreshtoken",
    "authtoken",
    "bearertoken",
    "signingkey",
    "walletkey",
    "mainnetarmed",
)

_SNAPSHOT_FLAGS: dict[str, object] = {
    "schema": SCHEMA,
    "paper_shadow_only": PAPER_SHADOW_ONLY,
    "live_order_capable": LIVE_ORDER_CAPABLE,
    "execution_mode": EXECUTION_MODE,
    "three_plane_isolated": THREE_PLANE_ISOLATED,
}

_SNAPSHOT_REQUIRED_KEYS: frozenset[str] = frozenset(_SNAPSHOT_FLAGS) | frozenset({
    "now_ms",
    "action_mode",
    "fail_closed",
    "fail_closed_reasons",
    "reduce_only_exempt",
    "config",
    "stage_1_orthogonal_factors",
    "stage_2_regime_conditioning",
    "stage_3_meta_labeling",
    "stage_4_alpha_combiner",
    "stage_5_execution_alpha_gate",
    "final_target_weights",
    "final_delta_weights",
    "summary",
    "rejections",
    "snapshot_sha256",
})


# ---------------------------------------------------------------------------
# Fail-closed exceptions
# ---------------------------------------------------------------------------


class MeshValidationError(ValueError):
    """Fail-closed validation error carrying a stable machine-readable code."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"[{code}] {message}")


class MeshIsolationError(ThreePlaneIsolationError):
    """Raised when forbidden secret, PII, or customer-plane data enters the mesh."""


# ---------------------------------------------------------------------------
# Input & configuration dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AssetExecutionProfile:
    """Single-asset L2 execution microstructure profile at explicit `timestamp_ms`."""

    asset: str
    spread_bps: Decimal
    l2_depth_10bps_usd: Decimal
    volatility_1m_bps: Decimal
    book_imbalance: Decimal
    alpha_decay_bps_per_min: Decimal
    max_chase_window_s: Decimal
    timestamp_ms: int
    maker_fee_bps: Decimal = DEFAULT_MAKER_FEE_BPS
    taker_fee_bps: Decimal = DEFAULT_TAKER_FEE_BPS
    alpha_half_life_s: Decimal | None = _D("1800")


@dataclass(frozen=True)
class MetaCalibrationRecord:
    """Strictly historical resolved meta-labeling outcome for causal OOS calibration."""

    entry_ts_ms: int
    resolved_ts_ms: int
    raw_probability: Decimal
    realized_label: int


@dataclass(frozen=True)
class AlphaExecMeshConfig:
    """Exact-Decimal configuration governing all 5 stages of the Wave 30-C mesh."""

    equity_usd: Decimal = _D("30000")
    alpha_score_to_expected_bps: Decimal = _D("25")
    max_asset_weight: Decimal = _D("0.05")
    max_gross_leverage: Decimal = _D("2.0")
    max_abs_net_weight: Decimal = _D("0.25")
    turnover_penalty_bp: Decimal = _D("10")
    min_rebalance_delta: Decimal = _D("0.0025")
    max_signal_age_ms: int = 3_600_000
    max_telemetry_age_ms: int = 60_000
    collinear_tol: Decimal = _D("1e-12")
    ledoit_wolf_shrinkage: bool = True
    include_derived_factor_sleeves: bool = False
    meta_min_events: int = 10
    meta_embargo_ms: int = 0
    meta_min_prob: Decimal = _D("0.52")
    meta_max_prob: Decimal = _D("0.80")
    meta_power: Decimal = _D("1.0")
    meta_sizing_method: str = "power"
    min_ic_floor: Decimal = _ZERO
    min_net_alpha_bps: Decimal = _ZERO
    exec_safety_buffer_bps: Decimal = _ZERO
    sleeve_archetype: str = "balanced"
    regime_fast_window: int = 12
    regime_slow_window: int = 24
    regime_min_window: int = 6
    regime_bar_interval_ms: int = 3_600_000
    regime_max_bar_age_ms: int = 3_600_000
    regime_cfg: RegimeDetectorConfig | None = None
    combiner_cfg: AlphaCombinerConfig | None = None
    optimizer_cfg: OptimizerConfig | None = None

    def __post_init__(self) -> None:
        pos_decs = ("equity_usd", "alpha_score_to_expected_bps", "collinear_tol", "meta_power")
        nonneg_decs = (
            "max_asset_weight",
            "max_gross_leverage",
            "max_abs_net_weight",
            "turnover_penalty_bp",
            "min_rebalance_delta",
            "meta_min_prob",
            "meta_max_prob",
            "min_net_alpha_bps",
            "exec_safety_buffer_bps",
        )
        for name in pos_decs:
            object.__setattr__(self, name, _strict_decimal(getattr(self, name), name, positive=True))
        for name in nonneg_decs:
            object.__setattr__(self, name, _strict_decimal(getattr(self, name), name, nonnegative=True))
        object.__setattr__(self, "min_ic_floor", _strict_decimal(self.min_ic_floor, "min_ic_floor"))

        if self.collinear_tol >= _ONE:
            raise MeshValidationError("INVALID_CONFIG", "collinear_tol must be < 1")
        if not (_ZERO <= self.meta_min_prob < self.meta_max_prob <= _ONE):
            raise MeshValidationError("INVALID_CONFIG", "require 0 <= meta_min_prob < meta_max_prob <= 1")
        if self.meta_sizing_method not in ("power", "smoothstep"):
            raise MeshValidationError("INVALID_CONFIG", "meta_sizing_method must be 'power' or 'smoothstep'")
        if self.sleeve_archetype not in VALID_SLEEVE_ARCHETYPES:
            raise MeshValidationError("INVALID_CONFIG", f"sleeve_archetype must be one of {sorted(VALID_SLEEVE_ARCHETYPES)}")
        for flag in ("ledoit_wolf_shrinkage", "include_derived_factor_sleeves"):
            if type(getattr(self, flag)) is not bool:
                raise MeshValidationError("INVALID_CONFIG", f"{flag} must be bool")

        _strict_int(self.max_signal_age_ms, "max_signal_age_ms", minimum=0)
        _strict_int(self.max_telemetry_age_ms, "max_telemetry_age_ms", minimum=0)
        _strict_int(self.meta_min_events, "meta_min_events", minimum=2)
        _strict_int(self.meta_embargo_ms, "meta_embargo_ms", minimum=0)
        _strict_int(self.regime_min_window, "regime_min_window", minimum=4)
        _strict_int(self.regime_fast_window, "regime_fast_window", minimum=self.regime_min_window)
        _strict_int(self.regime_slow_window, "regime_slow_window", minimum=self.regime_fast_window + 2)
        _strict_int(self.regime_bar_interval_ms, "regime_bar_interval_ms", minimum=1)
        _strict_int(self.regime_max_bar_age_ms, "regime_max_bar_age_ms", minimum=0)

        if self.regime_cfg is not None and not isinstance(self.regime_cfg, RegimeDetectorConfig):
            raise MeshValidationError("INVALID_CONFIG", "regime_cfg must be RegimeDetectorConfig or None")
        if self.combiner_cfg is not None and not isinstance(self.combiner_cfg, AlphaCombinerConfig):
            raise MeshValidationError("INVALID_CONFIG", "combiner_cfg must be AlphaCombinerConfig or None")
        if self.optimizer_cfg is not None and not isinstance(self.optimizer_cfg, OptimizerConfig):
            raise MeshValidationError("INVALID_CONFIG", "optimizer_cfg must be OptimizerConfig or None")

    def resolved_regime_cfg(self) -> RegimeDetectorConfig:
        if self.regime_cfg is not None:
            return self.regime_cfg
        return RegimeDetectorConfig(
            min_window=self.regime_min_window,
            fast_window=self.regime_fast_window,
            slow_window=self.regime_slow_window,
            bar_interval_ms=self.regime_bar_interval_ms,
            max_bar_age_ms=self.regime_max_bar_age_ms,
        )

    def resolved_combiner_cfg(self) -> AlphaCombinerConfig:
        if self.combiner_cfg is not None:
            return self.combiner_cfg
        return AlphaCombinerConfig(
            max_asset_weight=self.max_asset_weight,
            max_gross_leverage=self.max_gross_leverage,
            max_abs_net_weight=self.max_abs_net_weight,
            turnover_penalty_bp=self.turnover_penalty_bp,
            min_rebalance_delta=self.min_rebalance_delta,
            max_signal_age_ms=self.max_signal_age_ms,
            collinear_tol=self.collinear_tol,
        )

    def resolved_optimizer_cfg(self) -> OptimizerConfig:
        if self.optimizer_cfg is not None:
            return self.optimizer_cfg
        return OptimizerConfig(max_telemetry_age_ms=self.max_telemetry_age_ms)

    def to_json_dict(self) -> dict[str, object]:
        out: dict[str, object] = {}
        for f in fields(self):
            if f.name in ("regime_cfg", "combiner_cfg", "optimizer_cfg"):
                continue
            val = getattr(self, f.name)
            out[f.name] = _plain_decimal(val) if isinstance(val, Decimal) else val
        return out


_PROFILE_FIELDS = frozenset(f.name for f in fields(AssetExecutionProfile))
_META_REC_FIELDS = frozenset(f.name for f in fields(MetaCalibrationRecord))
_INSPECTABLE_RECORDS = (
    SignalObservation,
    AssetExecutionProfile,
    MetaCalibrationRecord,
    AlphaExecMeshConfig,
    AlphaCombinerConfig,
    RegimeDetectorConfig,
    OptimizerConfig,
    OrderExecutionContext,
)


# ---------------------------------------------------------------------------
# Security, redaction, exact Decimal & canonical JSON helpers
# ---------------------------------------------------------------------------


def mask_addresses(text: str) -> str:
    """Deterministically redact every 40-hex 0x EVM address to `0x1234...abcd`."""
    return _ADDRESS_RE.sub(lambda m: f"0x{m.group(1)}...{m.group(2)}", text)


def _contains_secret_literal(text: str) -> bool:
    return any(p.search(text) for p in _SECRET_VALUE_PATTERNS)


def _is_forbidden_key(key: str) -> bool:
    norm = _KEY_NORMALIZE_RE.sub("", key.casefold())
    if norm in _FORBIDDEN_EXACT_KEYS:
        return True
    return any(part in norm for part in _FORBIDDEN_KEY_PARTS)


def _check_three_plane_isolation(*values: object) -> None:
    """Recursively reject forbidden secret/PII/customer keys and embedded secret literals."""
    pending: list[object] = list(values)
    seen: set[int] = set()
    while pending:
        item = pending.pop()
        kind = type(item)
        if item is None or kind in (int, bool, Decimal, float):
            continue
        if kind is str:
            if _contains_secret_literal(item):
                raise MeshIsolationError("Refused embedded secret literal in mesh payload")
            continue
        oid = id(item)
        if oid in seen:
            continue
        seen.add(oid)
        if isinstance(item, Mapping):
            for k, v in item.items():
                if type(k) is not str:
                    raise MeshIsolationError("Three-plane isolation requires string keys")
                if _is_forbidden_key(k) or _contains_secret_literal(k):
                    raise MeshIsolationError("Three-plane isolation refused forbidden key")
                pending.append(v)
        elif isinstance(item, (list, tuple, set, frozenset)):
            pending.extend(item)
        elif isinstance(item, _INSPECTABLE_RECORDS):
            pending.extend(getattr(item, f.name) for f in fields(type(item)))


def _strict_int(value: object, field: str, *, minimum: int = 0, maximum: int = _MAX_EPOCH_MS) -> int:
    if type(value) is not int:
        raise MeshValidationError("INVALID_INT", f"{field} must be an exact non-bool int")
    if value < minimum or value > maximum:
        raise MeshValidationError("INT_OUT_OF_RANGE", f"{field} must be in [{minimum}, {maximum}]")
    return value


def _strict_decimal(
    value: object,
    field: str,
    *,
    positive: bool = False,
    nonnegative: bool = False,
    minimum: Decimal | None = None,
    maximum: Decimal | None = None,
) -> Decimal:
    if type(value) is bool or type(value) not in (Decimal, int, str):
        raise MeshValidationError("INVALID_DECIMAL_TYPE", f"{field} must be exact Decimal, int, or decimal str")
    if type(value) is str:
        stripped = value.strip()
        if not stripped or len(stripped) > _MAX_STR_LEN:
            raise MeshValidationError("INVALID_DECIMAL", f"{field} must be a non-empty bounded decimal string")
        raw: Any = stripped
    else:
        raw = value
    try:
        num = raw if isinstance(raw, Decimal) else _D(raw)
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise MeshValidationError("MALFORMED_DECIMAL", f"{field} is not a valid decimal") from exc
    if not num.is_finite():
        raise MeshValidationError("NON_FINITE_DECIMAL", f"{field} must be finite (NaN/Inf rejected)")
    if num and abs(num.adjusted()) > _MAX_EXPONENT:
        raise MeshValidationError("IMPLAUSIBLE_MAGNITUDE", f"{field} exceeds supported decimal magnitude")
    if positive and num <= _ZERO:
        raise MeshValidationError("NON_POSITIVE", f"{field} must be > 0")
    if nonnegative and num < _ZERO:
        raise MeshValidationError("NEGATIVE_VALUE", f"{field} must be >= 0")
    if minimum is not None and num < minimum:
        raise MeshValidationError("BELOW_MIN", f"{field} must be >= {minimum}")
    if maximum is not None and num > maximum:
        raise MeshValidationError("ABOVE_MAX", f"{field} must be <= {maximum}")
    return _ZERO if num.is_zero() else num


def _float_to_decimal_quant(val: float, quantum: Decimal) -> Decimal:
    """Convert internal pure-NumPy calibrated float metric cleanly to quantized exact Decimal."""
    num = _D(f"{val:.12f}")
    if not num.is_finite():
        raise MeshValidationError("NON_FINITE_DECIMAL", "internal numeric conversion produced non-finite value")
    return _q(num, quantum)


def _validate_ident(value: object, field: str) -> str:
    if type(value) is not str:
        raise MeshValidationError("INVALID_IDENTIFIER", f"{field} must be a string")
    cleaned = value.strip()
    if not cleaned or _LONG_HEX_RE.search(cleaned) or _contains_secret_literal(cleaned):
        raise MeshValidationError("INVALID_IDENTIFIER", f"{field} rejected by identifier guard")
    cleaned = mask_addresses(cleaned)
    if not _IDENT_RE.fullmatch(cleaned):
        raise MeshValidationError("INVALID_IDENTIFIER", f"{field} has invalid identifier format")
    return cleaned


def _q(value: Decimal, quantum: Decimal, rounding: str = ROUND_HALF_EVEN) -> Decimal:
    out = value.quantize(quantum, rounding=rounding)
    return _ZERO.quantize(quantum) if out.is_zero() else out


def _plain_decimal(value: Decimal) -> str:
    if not value.is_finite():
        raise MeshValidationError("NON_FINITE_DECIMAL", "cannot serialize non-finite Decimal")
    if value.is_zero():
        return "0"
    if -18 <= value.adjusted() <= 18:
        text = format(value, "f")
        return text.rstrip("0").rstrip(".") if "." in text else text
    return format(value, "E")


def _fmt_dec(value: Decimal | None, quantum: Decimal) -> str | None:
    if value is None:
        return None
    with localcontext(_CTX):
        return format(_q(value, quantum), "f")


def canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def _sha256_obj(value: object) -> str:
    return hashlib.sha256(canonical_json(value).encode("ascii")).hexdigest()


def _more_severe_defcon(left: str, right: str | None) -> str:
    if right is None:
        return left
    if right not in _DEFCON_SEVERITY:
        raise MeshValidationError("INVALID_DEFCON", f"unknown defcon_level: {right!r}")
    return left if _DEFCON_SEVERITY[left] <= _DEFCON_SEVERITY[right] else right


def _resolve_config(cfg: AlphaExecMeshConfig | Mapping[str, Any] | None) -> AlphaExecMeshConfig:
    if cfg is None:
        return AlphaExecMeshConfig()
    if isinstance(cfg, AlphaExecMeshConfig):
        return cfg
    if isinstance(cfg, Mapping):
        _check_three_plane_isolation(cfg)
        try:
            return AlphaExecMeshConfig(**cfg)
        except TypeError as exc:
            raise MeshValidationError("INVALID_CONFIG", f"invalid AlphaExecMeshConfig mapping: {exc}") from None
    raise MeshValidationError("INVALID_CONFIG", "cfg must be AlphaExecMeshConfig, mapping, or None")


def _sort_rejections(rows: Sequence[dict[str, object]]) -> list[dict[str, object]]:
    return sorted(rows, key=canonical_json)


# ---------------------------------------------------------------------------
# Internal stage helpers
# ---------------------------------------------------------------------------


def _build_causal_return_dataframe(
    return_frames: Sequence[Mapping[str, Any]],
    now_ms: int,
    bar_interval_ms: int,
) -> tuple[pd.DataFrame | None, list[dict[str, object]]]:
    """Extract strictly causal (`close_ts_ms <= now_ms`) closed-bar DataFrame for Stage 1."""
    rejections: list[dict[str, object]] = []
    if isinstance(return_frames, (str, bytes, Mapping)) or not isinstance(return_frames, Sequence):
        return None, [{"stage": "stage_1_orthogonal_factors", "reason": "malformed_return_frames"}]

    accepted: list[tuple[int, dict[str, float]]] = []
    for idx, frame in enumerate(return_frames):
        if not isinstance(frame, Mapping):
            rejections.append({"stage": "stage_1_orthogonal_factors", "frame_index": idx, "reason": "malformed_frame"})
            continue
        has_close = "close_ts_ms" in frame
        has_open = "open_ts_ms" in frame
        if not has_close and not has_open:
            rejections.append({"stage": "stage_1_orthogonal_factors", "frame_index": idx, "reason": "missing_timestamp"})
            continue
        try:
            if has_close:
                close_ms = _strict_int(frame["close_ts_ms"], "close_ts_ms")
            else:
                close_ms = _strict_int(frame["open_ts_ms"], "open_ts_ms") + bar_interval_ms
        except MeshValidationError:
            rejections.append({"stage": "stage_1_orthogonal_factors", "frame_index": idx, "reason": "invalid_timestamp"})
            continue
        if close_ms > now_ms:
            rejections.append({"stage": "stage_1_orthogonal_factors", "frame_index": idx, "reason": "future_return_bar"})
            continue
        if accepted and close_ms <= accepted[-1][0]:
            rejections.append({"stage": "stage_1_orthogonal_factors", "frame_index": idx, "reason": "non_monotonic_return_bar"})
            continue
        raw_rets = frame.get("returns")
        if not isinstance(raw_rets, Mapping) or not raw_rets:
            rejections.append({"stage": "stage_1_orthogonal_factors", "frame_index": idx, "reason": "invalid_returns"})
            continue
        clean_row: dict[str, float] = {}
        bad_row = False
        for raw_a, raw_r in raw_rets.items():
            try:
                asset = _validate_ident(raw_a, "asset")
                val = _strict_decimal(raw_r, "return", minimum=_D("-0.999999"), maximum=_D("10"))
            except MeshValidationError:
                bad_row = True
                rejections.append({"stage": "stage_1_orthogonal_factors", "frame_index": idx, "reason": "invalid_return_value"})
                break
            clean_row[asset] = float(val)
        if not bad_row:
            accepted.append((close_ms, clean_row))

    if len(accepted) < 8:
        return None, rejections
    assets = sorted(accepted[-1][1].keys())
    if len(assets) < 2 or any(set(r.keys()) != set(assets) for _, r in accepted):
        rejections.append({"stage": "stage_1_orthogonal_factors", "reason": "inconsistent_factor_universe"})
        return None, rejections

    index = pd.Index([ts for ts, _ in accepted], name="close_ts_ms")
    data = {a: [r[a] for _, r in accepted] for a in assets}
    return pd.DataFrame(data, index=index, dtype=float), rejections


def _parse_meta_history(
    records: Sequence[MetaCalibrationRecord | Mapping[str, Any]],
    *,
    now_ms: int,
    embargo_ms: int,
) -> tuple[list[float], list[int], int, list[dict[str, object]]]:
    """Purge & embargo meta-labeling calibration history strictly at `now_ms`."""
    hist_probs: list[float] = []
    hist_labels: list[int] = []
    excluded = 0
    rejections: list[dict[str, object]] = []

    if isinstance(records, (str, bytes, Mapping)) or not isinstance(records, Sequence):
        raise MeshValidationError("INVALID_META_HISTORY", "meta_calibration_history must be a sequence")

    for idx, rec in enumerate(records):
        try:
            if isinstance(rec, MetaCalibrationRecord):
                entry_raw, resolved_raw, prob_raw, lbl_raw = (
                    rec.entry_ts_ms,
                    rec.resolved_ts_ms,
                    rec.raw_probability,
                    rec.realized_label,
                )
            elif isinstance(rec, Mapping):
                unknown = set(rec.keys()) - _META_REC_FIELDS
                missing = _META_REC_FIELDS - set(rec.keys())
                if unknown or missing:
                    raise MeshValidationError("MALFORMED_META_RECORD", "malformed meta calibration record")
                entry_raw = rec["entry_ts_ms"]
                resolved_raw = rec["resolved_ts_ms"]
                prob_raw = rec["raw_probability"]
                lbl_raw = rec["realized_label"]
            else:
                raise MeshValidationError("MALFORMED_META_RECORD", "meta calibration record must be dataclass or mapping")

            entry_ms = _strict_int(entry_raw, "entry_ts_ms")
            resolved_ms = _strict_int(resolved_raw, "resolved_ts_ms")
            if resolved_ms <= entry_ms:
                excluded += 1
                rejections.append({"stage": "stage_3_meta_labeling", "index": idx, "reason": "non_causal_meta_event"})
                continue
            if resolved_ms + embargo_ms > now_ms:
                excluded += 1
                rejections.append({"stage": "stage_3_meta_labeling", "index": idx, "reason": "meta_future_or_unembargoed_event"})
                continue
            prob = _strict_decimal(prob_raw, "raw_probability", minimum=_ZERO, maximum=_ONE)
            if type(lbl_raw) is not int or lbl_raw not in (0, 1):
                raise MeshValidationError("INVALID_META_LABEL", "realized_label must be 0 or 1")
            hist_probs.append(float(prob))
            hist_labels.append(lbl_raw)
        except MeshValidationError as exc:
            excluded += 1
            rejections.append({"stage": "stage_3_meta_labeling", "index": idx, "reason": exc.code.lower()})

    return hist_probs, hist_labels, excluded, rejections


def _parse_execution_profile(
    asset: str,
    raw: AssetExecutionProfile | Mapping[str, Any] | None,
    *,
    now_ms: int,
    max_age_ms: int,
) -> tuple[AssetExecutionProfile | None, str | None]:
    if raw is None:
        return None, "missing_execution_profile"
    try:
        if isinstance(raw, AssetExecutionProfile):
            prof = raw
        elif isinstance(raw, Mapping):
            unknown = set(raw.keys()) - _PROFILE_FIELDS
            if unknown:
                return None, "unknown_execution_profile_fields"
            try:
                prof = AssetExecutionProfile(**raw)
            except TypeError:
                return None, "malformed_execution_profile"
        else:
            return None, "malformed_execution_profile"

        clean_asset = _validate_ident(prof.asset, "asset")
        if clean_asset != asset:
            return None, "execution_profile_asset_mismatch"
        ts_ms = _strict_int(prof.timestamp_ms, "timestamp_ms")
        if ts_ms > now_ms:
            return None, "future_execution_telemetry"
        if now_ms - ts_ms > max_age_ms:
            return None, "stale_execution_telemetry"
        spread = _strict_decimal(prof.spread_bps, "spread_bps", nonnegative=True, maximum=_D("10000"))
        depth = _strict_decimal(prof.l2_depth_10bps_usd, "l2_depth_10bps_usd", positive=True, maximum=_D("1e14"))
        vol_1m = _strict_decimal(prof.volatility_1m_bps, "volatility_1m_bps", nonnegative=True, maximum=_D("10000"))
        imb = _strict_decimal(prof.book_imbalance, "book_imbalance", minimum=-_ONE, maximum=_ONE)
        decay = _strict_decimal(prof.alpha_decay_bps_per_min, "alpha_decay_bps_per_min", nonnegative=True, maximum=_D("10000"))
        chase = _strict_decimal(prof.max_chase_window_s, "max_chase_window_s", nonnegative=True, maximum=_D("3600"))
        m_fee = _strict_decimal(prof.maker_fee_bps, "maker_fee_bps", minimum=_D("-100"), maximum=_D("1000"))
        t_fee = _strict_decimal(prof.taker_fee_bps, "taker_fee_bps", nonnegative=True, maximum=_D("1000"))
        half_life = (
            None
            if prof.alpha_half_life_s is None
            else _strict_decimal(prof.alpha_half_life_s, "alpha_half_life_s", positive=True, maximum=_D("8640000"))
        )
        return (
            AssetExecutionProfile(
                asset=clean_asset,
                spread_bps=spread,
                l2_depth_10bps_usd=depth,
                volatility_1m_bps=vol_1m,
                book_imbalance=imb,
                alpha_decay_bps_per_min=decay,
                max_chase_window_s=chase,
                timestamp_ms=ts_ms,
                maker_fee_bps=m_fee,
                taker_fee_bps=t_fee,
                alpha_half_life_s=half_life,
            ),
            None,
        )
    except MeshValidationError as exc:
        return None, exc.code.lower()


def _sanitize_observations_for_combiner(
    observations: Iterable[SignalObservation | Mapping[str, Any]],
) -> tuple[list[SignalObservation | Mapping[str, Any]], list[dict[str, object]]]:
    """Pre-check observations for raw binary floats (which fail exact-Decimal discipline)."""
    if isinstance(observations, (str, bytes, Mapping)):
        raise MeshValidationError("INVALID_OBSERVATIONS", "signal_observations must be an iterable")
    clean: list[SignalObservation | Mapping[str, Any]] = []
    extra_rejections: list[dict[str, object]] = []
    for raw in observations:
        if isinstance(raw, SignalObservation):
            if isinstance(raw.raw_score, float) or isinstance(raw.confidence, float):
                extra_rejections.append({
                    "stage": "stage_1_orthogonal_factors",
                    "signal_name": mask_addresses(str(raw.signal_name)),
                    "asset": mask_addresses(str(raw.asset)),
                    "reason": "raw_float_rejected_exact_decimal_required",
                })
                continue
        elif isinstance(raw, Mapping):
            if isinstance(raw.get("raw_score"), float) or isinstance(raw.get("confidence"), float):
                extra_rejections.append({
                    "stage": "stage_1_orthogonal_factors",
                    "reason": "raw_float_rejected_exact_decimal_required",
                })
                continue
        clean.append(raw)
    return clean, extra_rejections


# ---------------------------------------------------------------------------
# Public API 1: Full 5-Stage Closed-Loop Causal Alpha-to-Execution Pipeline
# ---------------------------------------------------------------------------


def evaluate_alpha_exec_pipeline(
    *,
    now_ms: int,
    signal_observations: Iterable[SignalObservation | Mapping[str, Any]],
    return_frames: Sequence[Mapping[str, Any]],
    vol_by_asset: Mapping[str, object],
    execution_profiles: Mapping[str, AssetExecutionProfile | Mapping[str, Any]],
    current_weights: Mapping[str, object] | None = None,
    candidate_meta_probs: Mapping[str, object] | None = None,
    meta_calibration_history: Sequence[MetaCalibrationRecord | Mapping[str, Any]] = (),
    signal_history: Sequence[Mapping[str, Any]] | None = None,
    forward_return_history: Sequence[Mapping[str, Any]] | None = None,
    signal_weights: Mapping[str, object] | None = None,
    priority_order: Sequence[str] | None = None,
    closed_families: Iterable[str] = (),
    turnover_penalty_by_family: Mapping[str, object] | None = None,
    funding_dispersion_bp: object = None,
    spread_mult: object = None,
    box_stress_bp: object = None,
    explicit_defcon: str | None = None,
    action_mode: str = "NORMAL",
    reduce_only_assets: Iterable[str] = (),
    expected_alpha_bps_override: Mapping[str, object] | None = None,
    cfg: AlphaExecMeshConfig | Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Run all 5 closed-loop causal stages and return exact-Decimal structured mesh output.

    Guarantees:
    - Strictly causal at `now_ms` (zero future peek across signals, bars, IC, and meta-labels).
    - Exact `Decimal` arithmetic across all monetary, weight, cost, and alpha calculations.
    - Negative-net-of-cost opening/rebalancing trades are rejected before bleeding fees.
    - Risk reductions (`reduce_only`, `REDUCE_ONLY`, `HALT`, `FLATTEN`) are NEVER blocked.
    """
    valid_now = _strict_int(now_ms, "now_ms")
    if type(action_mode) is not str or action_mode not in VALID_ACTION_MODES:
        raise MeshValidationError("INVALID_ACTION_MODE", f"action_mode must be one of {sorted(VALID_ACTION_MODES)}")
    if explicit_defcon is not None and (type(explicit_defcon) is not str or explicit_defcon not in _DEFCON_SEVERITY):
        raise MeshValidationError("INVALID_DEFCON", f"unknown explicit_defcon: {explicit_defcon!r}")
    if not isinstance(vol_by_asset, Mapping):
        raise MeshValidationError("INVALID_VOL_MAP", "vol_by_asset must be a mapping")
    if not isinstance(execution_profiles, Mapping):
        raise MeshValidationError("INVALID_EXEC_PROFILES", "execution_profiles must be a mapping")
    if current_weights is not None and not isinstance(current_weights, Mapping):
        raise MeshValidationError("INVALID_CURRENT_WEIGHTS", "current_weights must be a mapping or None")
    if candidate_meta_probs is not None and not isinstance(candidate_meta_probs, Mapping):
        raise MeshValidationError("INVALID_META_PROBS", "candidate_meta_probs must be a mapping or None")
    if expected_alpha_bps_override is not None and not isinstance(expected_alpha_bps_override, Mapping):
        raise MeshValidationError("INVALID_ALPHA_OVERRIDE", "expected_alpha_bps_override must be a mapping or None")
    if isinstance(reduce_only_assets, (str, bytes, Mapping)):
        raise MeshValidationError("INVALID_REDUCE_ONLY", "reduce_only_assets must be an iterable of asset names")

    config = _resolve_config(cfg)
    raw_obs_list = list(signal_observations)
    ro_list = list(reduce_only_assets)
    closed_list = list(closed_families)

    # Zero-trust three-plane isolation audit across every input container.
    _check_three_plane_isolation(
        raw_obs_list,
        return_frames,
        vol_by_asset,
        execution_profiles,
        current_weights,
        candidate_meta_probs,
        meta_calibration_history,
        signal_history,
        forward_return_history,
        signal_weights,
        priority_order,
        closed_list,
        turnover_penalty_by_family,
        expected_alpha_bps_override,
        ro_list,
    )

    with localcontext(_CTX):
        rejections: list[dict[str, object]] = []
        fail_closed_reasons: list[str] = []

        # Normalize current weights and reduce-only asset set.
        clean_current_weights: dict[str, Decimal] = {}
        for raw_a, raw_w in (current_weights or {}).items():
            asset = _validate_ident(raw_a, "current_weights.asset")
            clean_current_weights[asset] = _q(_strict_decimal(raw_w, f"current_weights[{asset}]"), _Q6)
        ro_asset_set: set[str] = {_validate_ident(a, "reduce_only_assets") for a in ro_list}

        # Validate vol_by_asset (invalid / NaN / non-positive vols fail closed per asset, never blocking exits).
        clean_vols: dict[str, Decimal] = {}
        invalid_vol_assets: set[str] = set()
        for raw_a, raw_v in vol_by_asset.items():
            try:
                asset = _validate_ident(raw_a, "vol_by_asset.asset")
            except MeshValidationError as exc:
                rejections.append({"stage": "stage_4_alpha_combiner", "field": "vol_by_asset", "reason": exc.code.lower()})
                continue
            try:
                clean_vols[asset] = _strict_decimal(raw_v, f"vol_by_asset[{asset}]", positive=True)
            except MeshValidationError as exc:
                invalid_vol_assets.add(asset)
                rejections.append({
                    "stage": "stage_4_alpha_combiner",
                    "asset": asset,
                    "field": "vol_ann",
                    "reason": exc.code.lower(),
                })

        # ------------------------------------------------------------------
        # STAGE 1: Orthogonal Factor Decomposition (Ledoit-Wolf + Gram-Schmidt)
        # ------------------------------------------------------------------
        regime_cfg = config.resolved_regime_cfg()
        combiner_cfg = config.resolved_combiner_cfg()
        optimizer_cfg = config.resolved_optimizer_cfg()

        factor_df, factor_frame_rejs = _build_causal_return_dataframe(
            return_frames,
            now_ms=valid_now,
            bar_interval_ms=regime_cfg.bar_interval_ms,
        )
        rejections.extend(factor_frame_rejs)

        factor_diag: dict[str, object]
        derived_factor_obs: list[SignalObservation] = []
        if factor_df is not None:
            try:
                raw_fac = extract_orthogonal_factor_signals(
                    factor_df,
                    ledoit_wolf_shrinkage=config.ledoit_wolf_shrinkage,
                )
                rmom_dec = {a: _float_to_decimal_quant(v, _Q6) for a, v in raw_fac["rmom_scores"].items()}
                ilv_dec = {a: _float_to_decimal_quant(v, _Q6) for a, v in raw_fac["ilv_scores"].items()}
                factor_diag = {
                    "status": "OK",
                    "causal_bars_used": int(raw_fac["causal_bars_used"]),
                    "factor_cols_present": list(raw_fac["factor_cols_present"]),
                    "ledoit_wolf_enabled": bool(raw_fac["ledoit_wolf_enabled"]),
                    "ledoit_wolf_shrinkage_intensity": _float_to_decimal_quant(float(raw_fac["shrinkage_intensity"]), _Q6),
                    "condition_number_before": _float_to_decimal_quant(float(raw_fac["condition_number_before"]), _Q4),
                    "condition_number_after": _float_to_decimal_quant(float(raw_fac["condition_number_after"]), _Q4),
                    "effective_rank": _float_to_decimal_quant(float(raw_fac["effective_rank"]), _Q4),
                    "residual_momentum_scores": rmom_dec,
                    "idiosyncratic_low_vol_scores": ilv_dec,
                }
                if config.include_derived_factor_sleeves:
                    last_bar_ts = int(factor_df.index[-1])
                    if valid_now - last_bar_ts <= config.max_signal_age_ms:
                        for a, sc in sorted(rmom_dec.items()):
                            derived_factor_obs.append(SignalObservation("orth_residual_mom", a, sc, _ONE, last_bar_ts))
                        for a, sc in sorted(ilv_dec.items()):
                            derived_factor_obs.append(SignalObservation("orth_idio_low_vol", a, sc, _ONE, last_bar_ts))
            except (ValueError, TypeError) as exc:
                factor_diag = {
                    "status": "DEGRADED_FAIL_CLOSED",
                    "causal_bars_used": 0,
                    "factor_cols_present": [],
                    "ledoit_wolf_enabled": config.ledoit_wolf_shrinkage,
                    "ledoit_wolf_shrinkage_intensity": _ONE,
                    "condition_number_before": _ZERO,
                    "condition_number_after": _ZERO,
                    "effective_rank": _ZERO,
                    "residual_momentum_scores": {},
                    "idiosyncratic_low_vol_scores": {},
                }
                rejections.append({"stage": "stage_1_orthogonal_factors", "reason": "factor_decomposition_failed"})
        else:
            factor_diag = {
                "status": "DEGRADED_INSUFFICIENT_OR_BAD_FRAMES",
                "causal_bars_used": 0,
                "factor_cols_present": [],
                "ledoit_wolf_enabled": config.ledoit_wolf_shrinkage,
                "ledoit_wolf_shrinkage_intensity": _ONE,
                "condition_number_before": _ZERO,
                "condition_number_after": _ZERO,
                "effective_rank": _ZERO,
                "residual_momentum_scores": {},
                "idiosyncratic_low_vol_scores": {},
            }

        # Causal rolling IC attribution (computed strictly on closed-bar pairs realized_ts_ms <= now_ms).
        ic_raw: dict[str, Any] | None = None
        if signal_history is not None and forward_return_history is not None:
            ic_raw = compute_causal_ic(
                signal_history,
                forward_return_history,
                now_ms=valid_now,
                window=combiner_cfg.ic_window,
                min_assets=combiner_cfg.ic_min_assets,
            )
            rejections.extend({"stage": "stage_4_alpha_combiner", **r} for r in ic_raw["rejections"])

        sanitized_obs, float_obs_rejs = _sanitize_observations_for_combiner(raw_obs_list)
        rejections.extend(float_obs_rejs)
        all_obs = sanitized_obs + derived_factor_obs

        # Run closed-family rejection + causal IC weighting + Modified Gram-Schmidt orthogonalization.
        combined_stage = combine_ic_weighted_alpha_with_family_gate(
            all_obs,
            valid_now,
            closed_families=closed_list,
            ic_attribution=ic_raw,
            signal_weights=signal_weights,
            priority_order=priority_order,
            min_ic_floor=config.min_ic_floor,
            turnover_penalty_by_family=turnover_penalty_by_family,
            cfg=combiner_cfg,
        )
        rejections.extend({"stage": "stage_1_orthogonal_factors", **r} for r in combined_stage["rejections"])
        ortho_info = combined_stage["orthogonality"]
        orthogonal_composite_scores: dict[str, Decimal] = dict(combined_stage["combined_scores"])

        all_assets = sorted(set(orthogonal_composite_scores) | set(clean_current_weights) | set(invalid_vol_assets))
        for a in all_assets:
            orthogonal_composite_scores.setdefault(a, _ZERO.quantize(_Q8))

        stage_1_out = {
            **factor_diag,
            "priority_order": list(ortho_info["priority_order"]),
            "eliminated_collinear_signals": list(ortho_info["eliminated_signals"]),
            "rejected_closed_families": list(combined_stage["rejected_closed_families"]),
            "max_abs_corr_before": ortho_info["max_abs_corr_before"],
            "max_abs_corr_after": ortho_info["max_abs_corr_after"],
            "variance_retained": dict(ortho_info["variance_retained"]),
            "orthogonal_composite_scores": dict(orthogonal_composite_scores),
        }

        # ------------------------------------------------------------------
        # STAGE 2: Regime Conditioning (Regime Detector + C10 Box-Stress)
        # ------------------------------------------------------------------
        # Validate optional stress inputs safely so bad telemetry fails closed without blocking FLATTEN/exits.
        clean_funding: Decimal | None = None
        if funding_dispersion_bp is not None:
            try:
                clean_funding = _strict_decimal(funding_dispersion_bp, "funding_dispersion_bp", nonnegative=True)
            except MeshValidationError as exc:
                fail_closed_reasons.append("invalid_funding_dispersion_bp")
                rejections.append({"stage": "stage_2_regime_conditioning", "field": "funding_dispersion_bp", "reason": exc.code.lower()})

        clean_spread_mult: Decimal | None = None
        if spread_mult is not None:
            try:
                clean_spread_mult = _strict_decimal(spread_mult, "spread_mult", positive=True)
            except MeshValidationError as exc:
                fail_closed_reasons.append("invalid_spread_mult")
                rejections.append({"stage": "stage_2_regime_conditioning", "field": "spread_mult", "reason": exc.code.lower()})

        box_fail_closed = False
        clean_box_bp: Decimal | None = None
        if box_stress_bp is not None:
            try:
                clean_box_bp = _strict_decimal(box_stress_bp, "box_stress_bp", nonnegative=True)
            except MeshValidationError as exc:
                box_fail_closed = True
                fail_closed_reasons.append("invalid_box_stress_bp")
                rejections.append({"stage": "stage_2_regime_conditioning", "field": "box_stress_bp", "reason": exc.code.lower()})

        # Guard raw floats inside return_frames before passing to build_regime_snapshot.
        regime_snap = build_regime_snapshot(
            return_frames,
            valid_now,
            funding_dispersion_bp=clean_funding,
            spread_mult=clean_spread_mult,
            cfg=regime_cfg,
        )
        for r in regime_snap["rejections"]:
            rejections.append({"stage": "stage_2_regime_conditioning", **r})

        regime_fail_closed = bool(regime_snap["fail_closed"]) or box_fail_closed or bool(fail_closed_reasons)
        if regime_snap["fail_closed"]:
            fail_closed_reasons.append("regime_detector_fail_closed")

        eff_regime = REGIME_UNDETERMINED if regime_fail_closed else str(regime_snap["regime"])
        eff_conf = _ZERO if regime_fail_closed else _D(str(regime_snap["confidence_pct"]))
        eff_gross_cap_in = _ZERO if regime_fail_closed else _D(str(regime_snap["recommended_gross_cap_multiplier"]))

        regime_cond = condition_alpha_for_regime(
            orthogonal_composite_scores,
            regime=eff_regime,
            confidence_pct=eff_conf,
            recommended_gross_cap_multiplier=eff_gross_cap_in,
            box_stress_bp=None if box_fail_closed else clean_box_bp,
            sleeve_archetype=config.sleeve_archetype,
            action_mode=action_mode,
            current_weights=clean_current_weights,
        )
        box_info = (
            {
                "box_stress_bp": None,
                "box_stress_state": "FAIL_CLOSED",
                "box_stress_multiplier": _ZERO.quantize(_Q4),
            }
            if box_fail_closed
            else compute_box_stress_multiplier(clean_box_bp)
        )

        derived_defcon = regime_to_defcon_level(
            eff_regime,
            box_stress_bp=None if box_fail_closed else clean_box_bp,
            fail_closed=regime_fail_closed,
        )
        effective_defcon = _more_severe_defcon(derived_defcon, explicit_defcon)
        if action_mode == "FLATTEN":
            effective_defcon = "DEFCON_1_EMERGENCY"
        elif action_mode in ("HALT", "REDUCE_ONLY"):
            effective_defcon = _more_severe_defcon(effective_defcon, "DEFCON_2_SEVERE")

        regime_conditioned_scores: dict[str, Decimal] = dict(regime_cond["conditioned_scores"])
        stage_2_out = {
            "regime": eff_regime,
            "raw_detector_regime": str(regime_snap["regime"]),
            "regime_fail_closed": regime_fail_closed,
            "confidence_pct": _q(eff_conf, _Q2),
            "absorption_ratio": None if regime_snap["absorption_ratio"] is None else _D(str(regime_snap["absorption_ratio"])),
            "turbulence_index": None if regime_snap["turbulence_index"] is None else _D(str(regime_snap["turbulence_index"])),
            "vol_ratio": None if regime_snap["vol_ratio"] is None else _D(str(regime_snap["vol_ratio"])),
            "trend_strength": None if regime_snap["trend_strength"] is None else _D(str(regime_snap["trend_strength"])),
            "box_stress_bp": box_info["box_stress_bp"],
            "box_stress_state": box_info["box_stress_state"],
            "box_stress_multiplier": box_info["box_stress_multiplier"],
            "regime_alpha_multiplier": regime_cond["regime_alpha_multiplier"],
            "effective_gross_cap_multiplier": _ZERO.quantize(_Q4) if regime_fail_closed else regime_cond["effective_gross_cap_multiplier"],
            "effective_defcon": effective_defcon,
            "advisory_sleeve_weights": {k: _D(str(v)) for k, v in regime_snap["advisory_sleeve_weights"].items()},
            "triggers": list(regime_snap["triggers"]),
            "regime_conditioned_scores": dict(regime_conditioned_scores),
        }

        # ------------------------------------------------------------------
        # STAGE 3: Meta-Labeling Probability Calibration & Bet Sizing
        # ------------------------------------------------------------------
        hist_probs, hist_labels, n_excluded_meta, meta_hist_rejs = _parse_meta_history(
            meta_calibration_history,
            now_ms=valid_now,
            embargo_ms=config.meta_embargo_ms,
        )
        rejections.extend(meta_hist_rejs)

        valid_candidate_probs: dict[str, float] = {}
        invalid_meta_assets: set[str] = set()
        for asset in all_assets:
            if candidate_meta_probs is not None and asset in candidate_meta_probs:
                try:
                    p_dec = _strict_decimal(
                        candidate_meta_probs[asset],
                        f"candidate_meta_probs[{asset}]",
                        minimum=_ZERO,
                        maximum=_ONE,
                    )
                    valid_candidate_probs[asset] = float(p_dec)
                except MeshValidationError as exc:
                    invalid_meta_assets.add(asset)
                    valid_candidate_probs[asset] = 0.0
                    rejections.append({
                        "stage": "stage_3_meta_labeling",
                        "asset": asset,
                        "field": "candidate_meta_prob",
                        "reason": exc.code.lower(),
                    })
            else:
                # Deterministic causal default conviction mapped from orthogonal score magnitude into [0.50, 0.85].
                mag = min(_ONE, orthogonal_composite_scores.get(asset, _ZERO).copy_abs() / _D("3"))
                p_default = _HALF + _D("0.35") * mag
                valid_candidate_probs[asset] = float(p_default)

        meta_cal = calibrate_meta_probabilities_oos(
            hist_probs,
            hist_labels,
            candidate_probs_by_asset=valid_candidate_probs,
            min_events=config.meta_min_events,
            min_prob=float(config.meta_min_prob),
            max_prob=float(config.meta_max_prob),
            power=float(config.meta_power),
            sizing_method=config.meta_sizing_method,  # type: ignore[arg-type]
        )
        # Force any invalid candidate probability asset to calibrated prob 0.0 (fails closed for new risk).
        cal_probs_float: dict[str, float] = {
            a: (0.0 if a in invalid_meta_assets else float(meta_cal["calibrated_probs"].get(a, 0.0)))
            for a in all_assets
        }
        meta_sized = apply_meta_sizing_to_cross_section(
            {a: float(regime_conditioned_scores.get(a, _ZERO)) for a in all_assets},
            cal_probs_float,
            min_prob=float(config.meta_min_prob),
            max_prob=float(config.meta_max_prob),
            power=float(config.meta_power),
            sizing_method=config.meta_sizing_method,  # type: ignore[arg-type]
            current_weights_by_asset={a: float(clean_current_weights.get(a, _ZERO)) for a in all_assets},
            action_mode=action_mode,
            reduce_only_assets=sorted(ro_asset_set),
        )

        calibrated_probs_dec = {a: _float_to_decimal_quant(cal_probs_float[a], _Q6) for a in all_assets}
        meta_sizes_dec = {a: _float_to_decimal_quant(float(meta_sized["meta_sizes"].get(a, 0.0)), _Q6) for a in all_assets}
        meta_conditioned_scores: dict[str, Decimal] = {}
        for a in all_assets:
            reg_sc = regime_conditioned_scores.get(a, _ZERO)
            cur_w = clean_current_weights.get(a, _ZERO)
            if a in ro_asset_set and (cur_w == _ZERO or reg_sc * cur_w > _ZERO):
                meta_conditioned_scores[a] = _ZERO.quantize(_Q8)
            else:
                meta_conditioned_scores[a] = _q(reg_sc * meta_sizes_dec[a], _Q8)
        low_conv_filtered = sorted(
            a for a in all_assets
            if meta_sizes_dec[a] == _ZERO
            and a not in set(meta_sized["exempt_assets"])
            and orthogonal_composite_scores.get(a, _ZERO) != _ZERO
        )

        stage_3_out = {
            "n_purged_train_events": int(meta_cal["n_train_events"]),
            "n_excluded_events": int(n_excluded_meta),
            "calibration_method": str(meta_cal["calibration_method"]),
            "base_rate": _float_to_decimal_quant(float(meta_cal["base_rate"]), _Q6),
            "empirical_precision": _float_to_decimal_quant(float(meta_cal["empirical_precision"]), _Q6),
            "oos_brier_score": _float_to_decimal_quant(float(meta_cal["oos_brier_score"]), _Q6),
            "calibrated_probs": calibrated_probs_dec,
            "meta_sizes": meta_sizes_dec,
            "low_conviction_filtered_assets": low_conv_filtered,
            "exempt_risk_reduction_assets": sorted(str(a) for a in meta_sized["exempt_assets"]),
            "meta_conditioned_scores": dict(meta_conditioned_scores),
        }

        # ------------------------------------------------------------------
        # STAGE 4: Alpha Combiner IC-Weighted Blend & Portfolio Allocation
        # ------------------------------------------------------------------
        eff_gross_mult: Decimal = stage_2_out["effective_gross_cap_multiplier"]
        alloc_cfg = AlphaCombinerConfig(
            max_asset_weight=combiner_cfg.max_asset_weight,
            max_gross_leverage=_q(combiner_cfg.max_gross_leverage * eff_gross_mult, _Q6, rounding=ROUND_DOWN),
            max_abs_net_weight=combiner_cfg.max_abs_net_weight,
            turnover_penalty_bp=combiner_cfg.turnover_penalty_bp,
            min_rebalance_delta=combiner_cfg.min_rebalance_delta,
            max_signal_age_ms=combiner_cfg.max_signal_age_ms,
            winsor_z=combiner_cfg.winsor_z,
            collinear_tol=combiner_cfg.collinear_tol,
            unit_variance_after_ortho=combiner_cfg.unit_variance_after_ortho,
            ic_min_assets=combiner_cfg.ic_min_assets,
            ic_window=combiner_cfg.ic_window,
            use_causal_ic_weights=combiner_cfg.use_causal_ic_weights,
        )

        allocated = allocate_target_weights(
            meta_conditioned_scores,
            clean_vols,
            clean_current_weights,
            effective_defcon,
            cfg=alloc_cfg,
        )
        rejections.extend({"stage": "stage_4_alpha_combiner", **r} for r in allocated["rejections"])

        pre_gate_targets: dict[str, Decimal] = {}
        for asset in all_assets:
            cur_w = clean_current_weights.get(asset, _ZERO.quantize(_Q6))
            tgt_w = allocated["target_weights"].get(asset, _ZERO.quantize(_Q6))
            if action_mode == "FLATTEN":
                tgt_w = _ZERO.quantize(_Q6)
            elif action_mode in ("HALT", "REDUCE_ONLY") or asset in ro_asset_set:
                # Hard reduce-only projection: risk reductions pass through; risk additions / flips are clamped.
                if cur_w == _ZERO:
                    tgt_w = _ZERO.quantize(_Q6)
                elif tgt_w * cur_w < _ZERO:
                    tgt_w = _ZERO.quantize(_Q6)
                elif tgt_w.copy_abs() > cur_w.copy_abs():
                    tgt_w = cur_w
            pre_gate_targets[asset] = _q(tgt_w, _Q6)

        pre_gate_deltas = {
            a: _q(pre_gate_targets[a] - clean_current_weights.get(a, _ZERO), _Q6)
            for a in all_assets
        }

        stage_4_out = {
            "effective_defcon": effective_defcon,
            "rejected_closed_families": list(combined_stage["rejected_closed_families"]),
            "ic_gated_families": list(combined_stage["ic_gated_families"]),
            "effective_signal_weights": dict(ortho_info["effective_signal_weights"]),
            "ic_weights_used": dict(combined_stage["ic_weights_used"]),
            "ic_attribution": None if ic_raw is None else {
                "pairs_considered": ic_raw["pairs_considered"],
                "suggested_signal_weights": dict(ic_raw["suggested_signal_weights"]),
                "by_signal": {
                    s: {
                        "periods_evaluated": row["periods_evaluated"],
                        "mean_spearman_ic": row["mean_spearman_ic"],
                        "mean_pearson_ic": row["mean_pearson_ic"],
                        "hit_rate": row["hit_rate"],
                        "recommended_causal_weight": row["recommended_causal_weight"],
                    }
                    for s, row in sorted(ic_raw["by_signal"].items())
                },
            },
            "pre_gate_target_weights": dict(pre_gate_targets),
            "pre_gate_delta_weights": dict(pre_gate_deltas),
            "portfolio_metrics": dict(allocated["portfolio_metrics"]),
        }

        # ------------------------------------------------------------------
        # STAGE 5: Execution-Alpha Cost Gate (Net Expected Alpha vs Shortfall)
        # ------------------------------------------------------------------
        final_targets: dict[str, Decimal] = dict(pre_gate_targets)
        order_decisions: list[dict[str, object]] = []
        approved_count = 0
        rejected_cost_count = 0
        rejected_telemetry_count = 0
        risk_reduction_bypass_count = 0
        total_expected_alpha_usd = _ZERO
        total_effective_cost_usd = _ZERO
        total_net_alpha_usd = _ZERO
        total_fee_bleed_avoided_usd = _ZERO
        total_savings_vs_ioc_usd = _ZERO

        for asset in all_assets:
            cur_w = clean_current_weights.get(asset, _ZERO.quantize(_Q6))
            tgt_w = pre_gate_targets[asset]
            delta_w = pre_gate_deltas[asset]
            if delta_w == _ZERO:
                continue

            side = "BUY" if delta_w > _ZERO else "SELL"
            raw_notional = delta_w.copy_abs() * config.equity_usd
            notional_usd = _q(raw_notional, _Q2)
            if notional_usd <= _ZERO:
                notional_usd = _q(raw_notional, _Q6)

            is_reducing = (cur_w != _ZERO) and (tgt_w.copy_abs() < cur_w.copy_abs()) and (tgt_w * cur_w >= _ZERO)
            is_ro_exempt = is_reducing or (asset in ro_asset_set) or (action_mode == "FLATTEN")

            if action_mode == "FLATTEN":
                urgency = URGENCY_EMERGENCY_FLATTEN
            elif is_ro_exempt:
                urgency = URGENCY_REDUCE_RISK
            elif cur_w == _ZERO:
                urgency = URGENCY_ALPHA_ENTRY
            else:
                urgency = URGENCY_ROUTINE_REBALANCE

            # Determine expected gross alpha in bps (strict exact Decimal; bad override fails closed for new risk).
            exp_alpha_bps: Decimal | None = None
            alpha_override_bad = False
            if expected_alpha_bps_override is not None and asset in expected_alpha_bps_override:
                try:
                    exp_alpha_bps = _strict_decimal(
                        expected_alpha_bps_override[asset],
                        f"expected_alpha_bps_override[{asset}]",
                        minimum=_D("-10000"),
                        maximum=_D("100000"),
                    )
                except MeshValidationError as exc:
                    alpha_override_bad = True
                    rejections.append({
                        "stage": "stage_5_execution_alpha_gate",
                        "asset": asset,
                        "field": "expected_alpha_bps",
                        "reason": exc.code.lower(),
                    })
            else:
                exp_alpha_bps = _q(meta_conditioned_scores.get(asset, _ZERO).copy_abs() * config.alpha_score_to_expected_bps, _Q6)

            prof, prof_err = _parse_execution_profile(
                asset,
                execution_profiles.get(asset),
                now_ms=valid_now,
                max_age_ms=config.max_telemetry_age_ms,
            )

            if prof is None or alpha_override_bad:
                reason = prof_err if prof is None else "invalid_expected_alpha_override"
                if prof is None:
                    rejections.append({
                        "stage": "stage_5_execution_alpha_gate",
                        "asset": asset,
                        "field": "execution_profile",
                        "reason": reason,
                    })
                if is_ro_exempt:
                    # Hard safety invariant: broken L2 telemetry NEVER traps an exit / risk reduction.
                    approved_count += 1
                    risk_reduction_bypass_count += 1
                    order_decisions.append({
                        "asset": asset,
                        "side": side,
                        "urgency": URGENCY_EMERGENCY_FLATTEN if action_mode == "FLATTEN" else urgency,
                        "notional_usd": notional_usd,
                        "approved": True,
                        "gate_status": "BYPASSED_RISK_REDUCTION_TELEMETRY_FALLBACK",
                        "rejection_reason": None,
                        "reduce_only_exempt": True,
                        "safety_override": True,
                        "selected_style": STYLE_IOC_IMMEDIATE_ESCALATE,
                        "recommended_clip_count": 1,
                        "recommended_chase_timeout_s": _ZERO,
                        "fill_probability": _ONE,
                        "expected_alpha_bps": _ZERO.quantize(_Q6),
                        "predicted_shortfall_bps": _ZERO.quantize(_Q6),
                        "round_trip_shortfall_bps": _ZERO.quantize(_Q6),
                        "half_life_decay_bps": _ZERO.quantize(_Q6),
                        "effective_cost_bps": _ZERO.quantize(_Q6),
                        "net_alpha_bps": _ZERO.quantize(_Q6),
                        "savings_vs_ioc_bps": _ZERO.quantize(_Q6),
                        "fee_bleed_avoided_usd": _ZERO,
                    })
                else:
                    rejected_telemetry_count += 1
                    final_targets[asset] = cur_w
                    order_decisions.append({
                        "asset": asset,
                        "side": side,
                        "urgency": urgency,
                        "notional_usd": notional_usd,
                        "approved": False,
                        "gate_status": "REJECTED_EXEC_TELEMETRY_FAIL_CLOSED",
                        "rejection_reason": reason,
                        "reduce_only_exempt": False,
                        "safety_override": False,
                        "selected_style": "REJECTED_FAIL_CLOSED",
                        "recommended_clip_count": 0,
                        "recommended_chase_timeout_s": _ZERO,
                        "fill_probability": _ZERO,
                        "expected_alpha_bps": _ZERO.quantize(_Q6),
                        "predicted_shortfall_bps": _ZERO.quantize(_Q6),
                        "round_trip_shortfall_bps": _ZERO.quantize(_Q6),
                        "half_life_decay_bps": _ZERO.quantize(_Q6),
                        "effective_cost_bps": _ZERO.quantize(_Q6),
                        "net_alpha_bps": _ZERO.quantize(_Q6),
                        "savings_vs_ioc_bps": _ZERO.quantize(_Q6),
                        "fee_bleed_avoided_usd": _ZERO,
                    })
                continue

            assert exp_alpha_bps is not None
            order_ctx = OrderExecutionContext(
                symbol=asset,
                side=side,
                notional_usd=notional_usd,
                urgency=urgency,
                spread_bps=prof.spread_bps,
                l2_depth_10bps_usd=prof.l2_depth_10bps_usd,
                volatility_1m_bps=prof.volatility_1m_bps,
                book_imbalance=prof.book_imbalance,
                alpha_decay_bps_per_min=prof.alpha_decay_bps_per_min,
                max_chase_window_s=prof.max_chase_window_s,
                timestamp_ms=prof.timestamp_ms,
                maker_fee_bps=prof.maker_fee_bps,
                taker_fee_bps=prof.taker_fee_bps,
                expected_edge_bps=None if is_ro_exempt else exp_alpha_bps,
                order_id=f"w30c-{asset}-{valid_now}",
            )
            try:
                gate = evaluate_alpha_cost_gate(
                    order_ctx,
                    now_ms=valid_now,
                    expected_alpha_bps=exp_alpha_bps,
                    alpha_half_life_s=prof.alpha_half_life_s,
                    min_net_alpha_bps=config.min_net_alpha_bps,
                    safety_buffer_bps=config.exec_safety_buffer_bps,
                    reduce_only=is_ro_exempt,
                    action_mode=action_mode,
                    cfg=optimizer_cfg,
                )
            except ExecutionAlphaValidationError:
                if is_ro_exempt:
                    approved_count += 1
                    risk_reduction_bypass_count += 1
                    order_decisions.append({
                        "asset": asset,
                        "side": side,
                        "urgency": urgency,
                        "notional_usd": notional_usd,
                        "approved": True,
                        "gate_status": "BYPASSED_RISK_REDUCTION_EXEC_ERROR",
                        "rejection_reason": None,
                        "reduce_only_exempt": True,
                        "safety_override": True,
                        "selected_style": STYLE_IOC_IMMEDIATE_ESCALATE,
                        "recommended_clip_count": 1,
                        "recommended_chase_timeout_s": _ZERO,
                        "fill_probability": _ONE,
                        "expected_alpha_bps": _ZERO.quantize(_Q6),
                        "predicted_shortfall_bps": _ZERO.quantize(_Q6),
                        "round_trip_shortfall_bps": _ZERO.quantize(_Q6),
                        "half_life_decay_bps": _ZERO.quantize(_Q6),
                        "effective_cost_bps": _ZERO.quantize(_Q6),
                        "net_alpha_bps": _ZERO.quantize(_Q6),
                        "savings_vs_ioc_bps": _ZERO.quantize(_Q6),
                        "fee_bleed_avoided_usd": _ZERO,
                    })
                else:
                    rejected_telemetry_count += 1
                    final_targets[asset] = cur_w
                    rejections.append({
                        "stage": "stage_5_execution_alpha_gate",
                        "asset": asset,
                        "reason": "execution_gate_validation_error",
                    })
                continue

            if gate["approved"]:
                approved_count += 1
                if gate["reduce_only_exempt"]:
                    risk_reduction_bypass_count += 1
                total_expected_alpha_usd += gate["expected_alpha_usd"]  # type: ignore[operator]
                total_effective_cost_usd += gate["effective_cost_usd"]  # type: ignore[operator]
                total_net_alpha_usd += gate["net_alpha_usd"]  # type: ignore[operator]
                savings_usd = (notional_usd * gate["savings_vs_ioc_bps"]).scaleb(-4)  # type: ignore[operator]
                total_savings_vs_ioc_usd += savings_usd
            else:
                rejected_cost_count += 1
                final_targets[asset] = cur_w
                total_fee_bleed_avoided_usd += gate["fee_bleed_avoided_usd"]  # type: ignore[operator]
                rejections.append({
                    "stage": "stage_5_execution_alpha_gate",
                    "asset": asset,
                    "reason": str(gate["rejection_reason"] or gate["gate_status"]).lower(),
                })

            order_decisions.append({
                "asset": asset,
                "side": side,
                "urgency": str(gate["urgency"]),
                "notional_usd": notional_usd,
                "approved": bool(gate["approved"]),
                "gate_status": str(gate["gate_status"]),
                "rejection_reason": gate["rejection_reason"],
                "reduce_only_exempt": bool(gate["reduce_only_exempt"]),
                "safety_override": bool(gate["safety_override"]),
                "selected_style": str(gate["selected_style"]),
                "recommended_clip_count": int(gate["recommended_clip_count"]),
                "recommended_chase_timeout_s": gate["recommended_chase_timeout_s"],
                "fill_probability": gate["fill_probability"],
                "expected_alpha_bps": gate["expected_alpha_bps"],
                "predicted_shortfall_bps": gate["predicted_shortfall_bps"],
                "round_trip_shortfall_bps": gate["round_trip_shortfall_bps"],
                "half_life_decay_bps": gate["half_life_decay_bps"],
                "effective_cost_bps": gate["effective_cost_bps"],
                "net_alpha_bps": gate["net_alpha_bps"],
                "savings_vs_ioc_bps": gate["savings_vs_ioc_bps"],
                "fee_bleed_avoided_usd": gate["fee_bleed_avoided_usd"],
            })

        final_deltas = {
            a: _q(final_targets[a] - clean_current_weights.get(a, _ZERO), _Q6)
            for a in all_assets
        }
        final_gross = _q(sum((w.copy_abs() for w in final_targets.values()), _ZERO), _Q6)
        final_net = _q(sum(final_targets.values(), _ZERO), _Q6)
        final_two_way_to = _q(sum((d.copy_abs() for d in final_deltas.values()), _ZERO), _Q6)

        stage_5_out = {
            "order_decisions": order_decisions,
            "approved_order_count": approved_count,
            "rejected_cost_gate_count": rejected_cost_count,
            "rejected_telemetry_count": rejected_telemetry_count,
            "risk_reduction_bypass_count": risk_reduction_bypass_count,
            "total_expected_alpha_usd": _q(total_expected_alpha_usd, _Q6),
            "total_effective_cost_usd": _q(total_effective_cost_usd, _Q6),
            "total_net_alpha_usd": _q(total_net_alpha_usd, _Q6),
            "total_fee_bleed_avoided_usd": _q(total_fee_bleed_avoided_usd, _Q6),
            "total_savings_vs_ioc_usd": _q(total_savings_vs_ioc_usd, _Q6),
        }

        fail_closed_overall = bool(fail_closed_reasons)
        summary = {
            "asset_count": len(all_assets),
            "active_asset_count": sum(1 for w in final_targets.values() if w != _ZERO),
            "final_gross_leverage": final_gross,
            "final_net_exposure": final_net,
            "final_two_way_turnover": final_two_way_to,
            "effective_defcon": effective_defcon,
            "regime": eff_regime,
            "box_stress_state": box_info["box_stress_state"],
            "approved_order_count": approved_count,
            "rejected_cost_gate_count": rejected_cost_count,
            "rejected_telemetry_count": rejected_telemetry_count,
            "risk_reduction_bypass_count": risk_reduction_bypass_count,
            "low_conviction_filtered_count": len(low_conv_filtered),
            "eliminated_collinear_signal_count": len(ortho_info["eliminated_signals"]),
            "rejected_closed_family_count": len(combined_stage["rejected_closed_families"]),
            "total_net_alpha_usd": _q(total_net_alpha_usd, _Q6),
            "total_fee_bleed_avoided_usd": _q(total_fee_bleed_avoided_usd, _Q6),
            "total_savings_vs_ioc_usd": _q(total_savings_vs_ioc_usd, _Q6),
        }

        return {
            **_SNAPSHOT_FLAGS,
            "now_ms": valid_now,
            "action_mode": action_mode,
            "fail_closed": fail_closed_overall,
            "fail_closed_reasons": sorted(set(fail_closed_reasons)),
            "reduce_only_exempt": True,
            "config": config.to_json_dict(),
            "stage_1_orthogonal_factors": stage_1_out,
            "stage_2_regime_conditioning": stage_2_out,
            "stage_3_meta_labeling": stage_3_out,
            "stage_4_alpha_combiner": stage_4_out,
            "stage_5_execution_alpha_gate": stage_5_out,
            "final_target_weights": final_targets,
            "final_delta_weights": final_deltas,
            "summary": summary,
            "rejections": _sort_rejections(rejections),
        }


# ---------------------------------------------------------------------------
# Public API 2: Viewer-Safe Canonical Snapshot & Constant-Time Verification
# ---------------------------------------------------------------------------


def _json_ready(value: object) -> object:
    if isinstance(value, Decimal):
        return _plain_decimal(value)
    if type(value) is str:
        if _contains_secret_literal(value):
            raise MeshIsolationError("Refused embedded secret literal during serialization")
        return mask_addresses(value)
    if value is None or type(value) in (bool, int):
        return value
    if isinstance(value, Mapping):
        out: dict[str, object] = {}
        for k, v in sorted(value.items(), key=lambda pair: str(pair[0])):
            if type(k) is not str:
                raise MeshIsolationError("Snapshot mappings require string keys")
            if _is_forbidden_key(k) or _contains_secret_literal(k):
                raise MeshIsolationError("Refused forbidden key during serialization")
            mk = mask_addresses(k)
            if mk in out:
                raise MeshValidationError("DUPLICATE_KEY", "duplicate key after address masking")
            out[mk] = _json_ready(v)
        return out
    if isinstance(value, (list, tuple)):
        return [_json_ready(item) for item in value]
    raise MeshValidationError("UNSUPPORTED_TYPE", f"unsupported value type for canonical JSON: {type(value).__name__}")


def _has_disallowed_snapshot_content(value: object) -> bool:
    """Detect Python floats, unmasked 0x addresses, secret literals, or forbidden keys."""
    pending: list[object] = [value]
    seen: set[int] = set()
    while pending:
        item = pending.pop()
        kind = type(item)
        if kind is float:
            return True
        if item is None or kind in (bool, int):
            continue
        if kind is str:
            if _ADDRESS_RE.search(item) or _contains_secret_literal(item):
                return True
            continue
        oid = id(item)
        if oid in seen:
            continue
        seen.add(oid)
        if isinstance(item, Mapping):
            for k, v in item.items():
                if type(k) is not str:
                    return True
                if _is_forbidden_key(k) or _ADDRESS_RE.search(k) or _contains_secret_literal(k):
                    return True
                pending.append(v)
        elif isinstance(item, list):
            pending.extend(item)
        else:
            return True
    return False


def build_orthogonal_alpha_exec_mesh_snapshot(
    *,
    now_ms: int,
    signal_observations: Iterable[SignalObservation | Mapping[str, Any]],
    return_frames: Sequence[Mapping[str, Any]],
    vol_by_asset: Mapping[str, object],
    execution_profiles: Mapping[str, AssetExecutionProfile | Mapping[str, Any]],
    current_weights: Mapping[str, object] | None = None,
    candidate_meta_probs: Mapping[str, object] | None = None,
    meta_calibration_history: Sequence[MetaCalibrationRecord | Mapping[str, Any]] = (),
    signal_history: Sequence[Mapping[str, Any]] | None = None,
    forward_return_history: Sequence[Mapping[str, Any]] | None = None,
    signal_weights: Mapping[str, object] | None = None,
    priority_order: Sequence[str] | None = None,
    closed_families: Iterable[str] = (),
    turnover_penalty_by_family: Mapping[str, object] | None = None,
    funding_dispersion_bp: object = None,
    spread_mult: object = None,
    box_stress_bp: object = None,
    explicit_defcon: str | None = None,
    action_mode: str = "NORMAL",
    reduce_only_assets: Iterable[str] = (),
    expected_alpha_bps_override: Mapping[str, object] | None = None,
    cfg: AlphaExecMeshConfig | Mapping[str, Any] | None = None,
    metadata: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """Build viewer-safe, tamper-evident `apex.orthogonal_alpha_exec_mesh.v1` JSON snapshot."""
    if metadata is not None:
        if not isinstance(metadata, Mapping):
            raise MeshValidationError("INVALID_METADATA", "metadata must be a mapping or None")
        _check_three_plane_isolation(metadata)

    result = evaluate_alpha_exec_pipeline(
        now_ms=now_ms,
        signal_observations=signal_observations,
        return_frames=return_frames,
        vol_by_asset=vol_by_asset,
        execution_profiles=execution_profiles,
        current_weights=current_weights,
        candidate_meta_probs=candidate_meta_probs,
        meta_calibration_history=meta_calibration_history,
        signal_history=signal_history,
        forward_return_history=forward_return_history,
        signal_weights=signal_weights,
        priority_order=priority_order,
        closed_families=closed_families,
        turnover_penalty_by_family=turnover_penalty_by_family,
        funding_dispersion_bp=funding_dispersion_bp,
        spread_mult=spread_mult,
        box_stress_bp=box_stress_bp,
        explicit_defcon=explicit_defcon,
        action_mode=action_mode,
        reduce_only_assets=reduce_only_assets,
        expected_alpha_bps_override=expected_alpha_bps_override,
        cfg=cfg,
    )
    if metadata is not None:
        result["metadata"] = dict(metadata)

    ready = _json_ready(result)
    assert isinstance(ready, dict)
    digest = _sha256_obj(ready)
    return {**ready, "snapshot_sha256": digest}


def verify_orthogonal_alpha_exec_mesh_snapshot(doc: object) -> bool:
    """Verify schema, Lane-A flags, viewer safety, zero floats, and constant-time SHA-256."""
    if not isinstance(doc, Mapping):
        return False
    if not _SNAPSHOT_REQUIRED_KEYS <= set(doc.keys()):
        return False
    for flag_k, expected_v in _SNAPSHOT_FLAGS.items():
        actual_v = doc.get(flag_k)
        if type(actual_v) is not type(expected_v) or actual_v != expected_v:
            return False
    if doc.get("reduce_only_exempt") is not True:
        return False
    if doc.get("action_mode") not in VALID_ACTION_MODES:
        return False

    claimed = doc.get("snapshot_sha256")
    if type(claimed) is not str or not _HASH64_RE.fullmatch(claimed):
        return False

    try:
        _strict_int(doc["now_ms"], "now_ms")
        body = {k: v for k, v in doc.items() if k != "snapshot_sha256"}
        if _has_disallowed_snapshot_content(body):
            return False
        expected = _sha256_obj(body)
    except (MeshValidationError, MeshIsolationError, TypeError, ValueError, RecursionError):
        return False
    return hmac.compare_digest(claimed, expected)


# ---------------------------------------------------------------------------
# Public API 3: Strictly Causal Replay & `prefix_sha256` Proof + Negative Control
# ---------------------------------------------------------------------------


def _prefix_sha256(digests: Sequence[int]) -> str:
    h = hashlib.sha256()
    for val in digests:
        raw = str(int(val)).encode("ascii")
        h.update(len(raw).to_bytes(4, "big"))
        h.update(raw)
    return h.hexdigest()


def alpha_exec_mesh_digest_series(
    frames: Sequence[Mapping[str, Any]],
    *,
    cfg: AlphaExecMeshConfig | Mapping[str, Any] | None = None,
) -> list[int]:
    """Strictly causal per-frame integer SHA-256 digest series for `prove_causality`.

    Output index `i` depends strictly on frames `[0, i]` — never inspecting `[i+1, n)`.
    Accumulates closed-bar return frames, causal IC history, purged meta-calibration history,
    and carried portfolio weights forward one bar at a time.
    """
    config = _resolve_config(cfg)
    _check_three_plane_isolation(frames)
    digests: list[int] = []
    last_now: int | None = None
    carried_weights: dict[str, Decimal] = {}
    cum_return_frames: list[Mapping[str, Any]] = []
    cum_meta_history: list[MetaCalibrationRecord | Mapping[str, Any]] = []
    cum_sig_history: list[dict[str, Any]] = []
    cum_ret_history: list[dict[str, Any]] = []

    for idx, frame in enumerate(frames):
        if not isinstance(frame, Mapping):
            digests.append(int(_sha256_obj({"schema": SCHEMA, "reason": "malformed_frame", "idx": idx}), 16))
            continue
        try:
            now_ms = _strict_int(frame.get("now_ms"), "now_ms")
            if last_now is not None and now_ms <= last_now:
                digests.append(int(_sha256_obj({"schema": SCHEMA, "reason": "non_monotonic_clock", "idx": idx}), 16))
                continue

            if "seed_return_frames" in frame and not cum_return_frames:
                cum_return_frames.extend(frame["seed_return_frames"])
            if "return_frame" in frame and isinstance(frame["return_frame"], Mapping):
                cum_return_frames.append(frame["return_frame"])
            elif "return_frames" in frame and isinstance(frame["return_frames"], Sequence):
                # Allow self-contained frames while strictly slicing to <= now_ms inside pipeline.
                cum_return_frames = list(frame["return_frames"])

            if "meta_calibration_records" in frame and isinstance(frame["meta_calibration_records"], Sequence):
                cum_meta_history.extend(frame["meta_calibration_records"])

            if last_now is not None and "realized_returns" in frame and isinstance(frame["realized_returns"], Mapping):
                cum_ret_history.append({
                    "signal_ts_ms": last_now,
                    "realized_ts_ms": now_ms,
                    "returns": frame["realized_returns"],
                })

            curr_w = frame["current_weights"] if "current_weights" in frame else carried_weights
            snap = build_orthogonal_alpha_exec_mesh_snapshot(
                now_ms=now_ms,
                signal_observations=frame.get("signal_observations", ()),
                return_frames=tuple(cum_return_frames),
                vol_by_asset=frame.get("vol_by_asset", {}),
                execution_profiles=frame.get("execution_profiles", {}),
                current_weights=curr_w,
                candidate_meta_probs=frame.get("candidate_meta_probs"),
                meta_calibration_history=tuple(cum_meta_history),
                signal_history=tuple(cum_sig_history) if cum_ret_history else None,
                forward_return_history=tuple(cum_ret_history) if cum_ret_history else None,
                signal_weights=frame.get("signal_weights"),
                priority_order=frame.get("priority_order"),
                closed_families=frame.get("closed_families", ()),
                turnover_penalty_by_family=frame.get("turnover_penalty_by_family"),
                funding_dispersion_bp=frame.get("funding_dispersion_bp"),
                spread_mult=frame.get("spread_mult"),
                box_stress_bp=frame.get("box_stress_bp"),
                explicit_defcon=frame.get("explicit_defcon"),
                action_mode=frame.get("action_mode", "NORMAL"),
                reduce_only_assets=frame.get("reduce_only_assets", ()),
                expected_alpha_bps_override=frame.get("expected_alpha_bps_override"),
                cfg=config,
            )

            # Record current frame's signal observations for strictly future closed-bar IC pairing.
            by_sig: dict[str, dict[str, Decimal]] = {}
            for obs in frame.get("signal_observations", ()):
                if isinstance(obs, SignalObservation):
                    try:
                        sc = _strict_decimal(obs.raw_score, "raw_score")
                        by_sig.setdefault(obs.signal_name, {})[obs.asset] = sc
                    except MeshValidationError:
                        pass
            if by_sig:
                cum_sig_history.append({"ts_ms": now_ms, "signals": by_sig})

            last_now = now_ms
            carried_weights = {a: _D(str(w)) for a, w in snap["final_target_weights"].items()}  # type: ignore[union-attr]
            digests.append(int(str(snap["snapshot_sha256"]), 16))
        except MeshIsolationError:
            raise
        except (MeshValidationError, ExecutionAlphaValidationError, RegimeInputError, ValueError, TypeError, KeyError, DecimalException):
            digests.append(int(_sha256_obj({"schema": SCHEMA, "reason": "invalid_frame", "idx": idx}), 16))

    return digests


def _leaky_future_peek_digest_series(
    frames: Sequence[Mapping[str, Any]],
    *,
    cfg: AlphaExecMeshConfig | Mapping[str, Any] | None = None,
) -> list[int]:
    """Deliberately NON-causal negative control that leaks future frames' scores into earlier bars."""
    base = alpha_exec_mesh_digest_series(frames, cfg=cfg)
    if not frames:
        return base
    # Compute a global future-peeking summary across the entire sequence and mix it into every bar.
    global_scores: list[str] = []
    for fr in frames:
        for obs in fr.get("signal_observations", ()):
            if isinstance(obs, SignalObservation):
                global_scores.append(f"{obs.signal_name}:{obs.asset}:{obs.raw_score}")
        rf = fr.get("return_frame")
        if isinstance(rf, Mapping) and isinstance(rf.get("returns"), Mapping):
            for k, v in sorted(rf["returns"].items()):
                global_scores.append(f"ret:{k}:{v}")
    leak_tag = _sha256_obj({"leak": global_scores, "n": len(frames)})
    return [int(_sha256_obj({"base": d, "future_leak": leak_tag}), 16) for d in base]


def _retime_and_mutate_frame(
    frame: Mapping[str, Any],
    new_now_ms: int,
    rng: random.Random,
    *,
    mutate: bool,
    negate: bool,
) -> dict[str, Any]:
    out = dict(frame)
    old_now = int(frame["now_ms"])
    shift = new_now_ms - old_now
    out["now_ms"] = new_now_ms

    new_obs: list[SignalObservation] = []
    for obs in frame.get("signal_observations", ()):
        if isinstance(obs, SignalObservation):
            score = _D(str(obs.raw_score))
            if negate:
                score = -score
            elif mutate:
                score = score + _D(str(rng.randint(1, 5))) * _D("0.35")
            new_obs.append(
                SignalObservation(
                    signal_name=obs.signal_name,
                    asset=obs.asset,
                    raw_score=score,
                    confidence=obs.confidence,
                    ts_ms=max(0, min(new_now_ms, obs.ts_ms + shift)),
                )
            )
    out["signal_observations"] = tuple(new_obs)

    if isinstance(frame.get("return_frame"), Mapping):
        rf = dict(frame["return_frame"])
        rf["close_ts_ms"] = new_now_ms
        if isinstance(rf.get("returns"), Mapping):
            new_rets: dict[str, Decimal] = {}
            for a, r in rf["returns"].items():
                val = _D(str(r))
                if negate:
                    val = -val
                elif mutate:
                    val = val + _D("0.004") * _D(str(rng.choice((-1, 1))))
                new_rets[a] = _q(max(_D("-0.50"), min(_D("0.50"), val)), _Q6)
            rf["returns"] = new_rets
        out["return_frame"] = rf

    if isinstance(frame.get("execution_profiles"), Mapping):
        new_profs: dict[str, AssetExecutionProfile] = {}
        for a, prof in frame["execution_profiles"].items():
            if isinstance(prof, AssetExecutionProfile):
                spread = prof.spread_bps + (_D("1.0") if mutate else _ZERO)
                new_profs[a] = AssetExecutionProfile(
                    asset=prof.asset,
                    spread_bps=spread,
                    l2_depth_10bps_usd=prof.l2_depth_10bps_usd,
                    volatility_1m_bps=prof.volatility_1m_bps,
                    book_imbalance=-prof.book_imbalance if negate else prof.book_imbalance,
                    alpha_decay_bps_per_min=prof.alpha_decay_bps_per_min,
                    max_chase_window_s=prof.max_chase_window_s,
                    timestamp_ms=max(0, new_now_ms - 1_000),
                    maker_fee_bps=prof.maker_fee_bps,
                    taker_fee_bps=prof.taker_fee_bps,
                    alpha_half_life_s=prof.alpha_half_life_s,
                )
        out["execution_profiles"] = new_profs

    if isinstance(frame.get("meta_calibration_records"), Sequence):
        new_recs: list[MetaCalibrationRecord] = []
        for rec in frame["meta_calibration_records"]:
            if isinstance(rec, MetaCalibrationRecord):
                new_recs.append(
                    MetaCalibrationRecord(
                        entry_ts_ms=max(0, rec.entry_ts_ms + shift),
                        resolved_ts_ms=max(1, min(new_now_ms, rec.resolved_ts_ms + shift)),
                        raw_probability=rec.raw_probability,
                        realized_label=(1 - rec.realized_label) if negate else rec.realized_label,
                    )
                )
        out["meta_calibration_records"] = tuple(new_recs)

    if frame.get("box_stress_bp") is not None and (mutate or negate):
        bp = _D(str(frame["box_stress_bp"]))
        out["box_stress_bp"] = max(_ZERO, bp + (_D("60") if mutate else _D("30")))
    return out


def _run_prefix_counterfactuals(
    rows: list[Mapping[str, Any]],
    signal_fn: Callable[[Sequence[Mapping[str, Any]]], Sequence[int]],
    boundaries: list[int],
    seed_i: int,
    step_ms: int,
) -> dict[str, Any]:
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
                _retime_and_mutate_frame(fr, cut_ts + k * step_ms, rng, mutate=mutate, negate=negate)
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


def prove_alpha_exec_causality(
    frames: Sequence[Mapping[str, Any]] | None = None,
    *,
    cuts: Sequence[int] | None = None,
    seed: int = 0,
    cfg: AlphaExecMeshConfig | Mapping[str, Any] | None = None,
    fn: Callable[[Sequence[Mapping[str, Any]]], Sequence[int]] | None = None,
    include_negative_control: bool = True,
) -> dict[str, Any]:
    """Prove bit-for-bit `prefix_sha256` causal invariance with built-in leaky negative control."""
    config = _resolve_config(cfg)
    rows = list(build_offline_sample_mesh_timeline(cfg=config) if frames is None else frames)
    if len(rows) < 2:
        raise MeshValidationError("INSUFFICIENT_FRAMES", "prove_alpha_exec_causality requires >= 2 frames")
    seed_i = _strict_int(seed, "seed", minimum=0)
    boundaries = (
        list(range(1, len(rows)))
        if cuts is None
        else sorted({_strict_int(c_idx, "cut", minimum=1, maximum=len(rows) - 1) for c_idx in cuts})
    )
    if not boundaries:
        raise MeshValidationError("INVALID_CUTS", "at least one cut in [1, n-1] is required")
    if type(include_negative_control) is not bool:
        raise MeshValidationError("INVALID_BOOL", "include_negative_control must be bool")

    step_ms = config.resolved_regime_cfg().bar_interval_ms
    signal_fn: Callable[[Sequence[Mapping[str, Any]]], Sequence[int]] = (
        fn if fn is not None else (lambda seq: alpha_exec_mesh_digest_series(seq, cfg=config))
    )
    causal_res = _run_prefix_counterfactuals(rows, signal_fn, boundaries, seed_i, step_ms)

    neg_checked = False
    neg_caught = False
    neg_offending: int | None = None
    neg_perturbation: str | None = None
    if include_negative_control and fn is None:
        neg_checked = True
        leaky_res = _run_prefix_counterfactuals(
            rows,
            lambda seq: _leaky_future_peek_digest_series(seq, cfg=config),
            boundaries,
            seed_i,
            step_ms,
        )
        neg_caught = not bool(leaky_res["passed"])
        neg_offending = leaky_res.get("offending_index")
        neg_perturbation = leaky_res.get("perturbation")

    overall_passed = bool(causal_res["passed"]) and (neg_caught if neg_checked else True)
    return {
        **causal_res,
        "passed": overall_passed,
        "causal_passed": bool(causal_res["passed"]),
        "negative_control_checked": neg_checked,
        "negative_control_caught_leak": neg_caught,
        "negative_control_offending_index": neg_offending,
        "negative_control_perturbation": neg_perturbation,
    }


# ---------------------------------------------------------------------------
# Deterministic Offline Sample Fixtures & CLI
# ---------------------------------------------------------------------------


def build_offline_sample_mesh_inputs(
    *,
    now_ms: int = SAMPLE_NOW_MS,
    scenario: str = REGIME_TRENDING_CALM,
    box_stress_bp: Decimal = _D("25"),
    action_mode: str = "NORMAL",
    cfg: AlphaExecMeshConfig | None = None,
) -> dict[str, Any]:
    """Deterministic zero-network offline fixture exercising all 5 Wave 30-C stages."""
    valid_now = _strict_int(now_ms, "now_ms")
    config = cfg or AlphaExecMeshConfig()
    reg_cfg = config.resolved_regime_cfg()
    assets = ("BTC", "ETH", "SOL", "HYPE", "ARB", "DOGE")

    return_frames = synthetic_return_frames(
        scenario,
        assets=assets,
        n_bars=reg_cfg.slow_window + 1,
        end_close_ms=valid_now,
        bar_interval_ms=reg_cfg.bar_interval_ms,
        seed=11,
    )

    sig_ts = valid_now - 30_000
    # Include a collinear duplicate (`trend_momentum_dup` = 2 * funding_carry) and a closed family (`retired_meme_beta`).
    raw_matrix: dict[str, tuple[str, ...]] = {
        "funding_carry": ("2.2", "1.1", "-1.4", "1.9", "-0.9", "-2.1"),
        "vol_vrp": ("0.6", "1.5", "-0.8", "0.9", "-1.6", "-0.4"),
        "trend_momentum_dup": ("4.4", "2.2", "-2.8", "3.8", "-1.8", "-4.2"),
        "retired_meme_beta": ("-3.0", "-2.0", "2.5", "-1.0", "2.0", "1.5"),
    }
    observations = tuple(
        SignalObservation(sig, asset, _D(score), _D("0.92"), sig_ts)
        for sig, row in raw_matrix.items()
        for asset, score in zip(assets, row)
    )

    vol_by_asset = {
        "BTC": _D("0.48"),
        "ETH": _D("0.60"),
        "SOL": _D("0.82"),
        "HYPE": _D("0.90"),
        "ARB": _D("0.95"),
        "DOGE": _D("1.10"),
    }
    current_weights = {
        "BTC": _D("0.015000"),
        "ETH": _D("0.010000"),
        "SOL": _D("-0.010000"),
        "HYPE": _D("0.010000"),
        "ARB": _D("-0.008000"),
        "DOGE": _D("-0.012000"),
    }
    # Calibrated historical outcomes: high raw_prob wins, low raw_prob loses.
    meta_history = tuple(
        MetaCalibrationRecord(
            entry_ts_ms=valid_now - (20 - k) * 3_600_000,
            resolved_ts_ms=valid_now - (19 - k) * 3_600_000,
            raw_probability=_D("0.78") if k % 2 == 0 else _D("0.34"),
            realized_label=1 if k % 2 == 0 else 0,
        )
        for k in range(14)
    )
    candidate_meta_probs = {
        "BTC": _D("0.80"),
        "ETH": _D("0.74"),
        "SOL": _D("0.72"),
        "HYPE": _D("0.76"),
        "ARB": _D("0.40"),   # low conviction -> filtered by Stage 3
        "DOGE": _D("0.78"),
    }

    exec_ts = valid_now - 1_000
    execution_profiles = {
        "BTC": AssetExecutionProfile("BTC", _D("1.2"), _D("400000"), _D("5.0"), _D("0.00"), _D("0.4"), _D("45"), exec_ts),
        "ETH": AssetExecutionProfile("ETH", _D("1.6"), _D("300000"), _D("5.5"), _D("0.05"), _D("0.4"), _D("45"), exec_ts),
        "SOL": AssetExecutionProfile("SOL", _D("2.0"), _D("180000"), _D("6.5"), _D("-0.05"), _D("0.5"), _D("45"), exec_ts),
        "HYPE": AssetExecutionProfile("HYPE", _D("2.4"), _D("150000"), _D("7.0"), _D("0.00"), _D("0.5"), _D("45"), exec_ts),
        "ARB": AssetExecutionProfile("ARB", _D("2.8"), _D("80000"), _D("6.5"), _D("0.00"), _D("0.5"), _D("45"), exec_ts),
        # DOGE wide spread & thin book -> high predicted shortfall
        "DOGE": AssetExecutionProfile("DOGE", _D("14.0"), _D("3000"), _D("20.0"), _D("0.40"), _D("5.0"), _D("30"), exec_ts),
    }

    t0 = valid_now - 3 * reg_cfg.bar_interval_ms
    t1 = valid_now - 2 * reg_cfg.bar_interval_ms
    t2 = valid_now - 1 * reg_cfg.bar_interval_ms
    signal_history = (
        {
            "ts_ms": t0,
            "signals": {
                "funding_carry": {"BTC": _D("1.8"), "ETH": _D("0.9"), "SOL": _D("-1.1"), "HYPE": _D("1.5"), "DOGE": _D("-1.6")},
                "vol_vrp": {"BTC": _D("0.5"), "ETH": _D("1.2"), "SOL": _D("-0.7"), "HYPE": _D("0.8"), "DOGE": _D("-0.4")},
            },
        },
        {
            "ts_ms": t1,
            "signals": {
                "funding_carry": {"BTC": _D("1.5"), "ETH": _D("0.8"), "SOL": _D("-0.9"), "HYPE": _D("1.3"), "DOGE": _D("-1.4")},
                "vol_vrp": {"BTC": _D("0.7"), "ETH": _D("1.0"), "SOL": _D("-0.5"), "HYPE": _D("0.9"), "DOGE": _D("-0.6")},
            },
        },
    )
    forward_return_history = (
        {
            "signal_ts_ms": t0,
            "realized_ts_ms": t1,
            "returns": {"BTC": _D("0.014"), "ETH": _D("0.008"), "SOL": _D("-0.009"), "HYPE": _D("0.016"), "DOGE": _D("-0.013")},
        },
        {
            "signal_ts_ms": t1,
            "realized_ts_ms": t2,
            "returns": {"BTC": _D("0.011"), "ETH": _D("0.007"), "SOL": _D("-0.006"), "HYPE": _D("0.012"), "DOGE": _D("-0.010")},
        },
    )

    return {
        "now_ms": valid_now,
        "signal_observations": observations,
        "return_frames": return_frames,
        "vol_by_asset": vol_by_asset,
        "execution_profiles": execution_profiles,
        "current_weights": current_weights,
        "candidate_meta_probs": candidate_meta_probs,
        "meta_calibration_history": meta_history,
        "signal_history": signal_history,
        "forward_return_history": forward_return_history,
        "closed_families": ("retired_meme_beta",),
        "turnover_penalty_by_family": {"funding_carry": _D("5"), "vol_vrp": _D("12")},
        "funding_dispersion_bp": _D("12"),
        "spread_mult": _D("1.1"),
        "box_stress_bp": box_stress_bp,
        "action_mode": action_mode,
        "cfg": config,
    }


def build_offline_sample_mesh_timeline(
    *,
    start_now_ms: int = SAMPLE_NOW_MS,
    n_steps: int = 5,
    cfg: AlphaExecMeshConfig | None = None,
) -> list[dict[str, Any]]:
    """Build a multi-step strictly causal offline replay timeline for `prove_alpha_exec_causality`."""
    config = cfg or AlphaExecMeshConfig()
    reg_cfg = config.resolved_regime_cfg()
    step_ms = reg_cfg.bar_interval_ms
    steps = _strict_int(n_steps, "n_steps", minimum=2, maximum=24)
    assets = ("BTC", "ETH", "SOL", "HYPE", "ARB", "DOGE")

    total_bars = reg_cfg.slow_window + steps + 1
    end_ms = start_now_ms + (steps - 1) * step_ms
    all_ret_frames = synthetic_return_frames(
        REGIME_TRENDING_CALM,
        assets=assets,
        n_bars=total_bars,
        end_close_ms=end_ms,
        bar_interval_ms=step_ms,
        seed=17,
    )
    seed_count = reg_cfg.slow_window
    seed_frames = all_ret_frames[:seed_count]

    vol_by_asset = {
        "BTC": _D("0.48"),
        "ETH": _D("0.60"),
        "SOL": _D("0.82"),
        "HYPE": _D("0.90"),
        "ARB": _D("0.95"),
        "DOGE": _D("1.10"),
    }

    timeline: list[dict[str, Any]] = []
    for i in range(steps):
        frame_ret = all_ret_frames[seed_count + i]
        t_now = int(frame_ret["close_ts_ms"])
        drift = _D(str(i)) * _D("0.15")
        obs = (
            SignalObservation("funding_carry", "BTC", _D("2.0") + drift, _D("0.90"), t_now - 30_000),
            SignalObservation("funding_carry", "ETH", _D("1.1") - drift, _D("0.90"), t_now - 30_000),
            SignalObservation("funding_carry", "SOL", _D("-1.3") + drift, _D("0.90"), t_now - 30_000),
            SignalObservation("funding_carry", "HYPE", _D("1.7") + drift, _D("0.90"), t_now - 30_000),
            SignalObservation("funding_carry", "ARB", _D("-0.8"), _D("0.90"), t_now - 30_000),
            SignalObservation("funding_carry", "DOGE", _D("-2.1") - drift, _D("0.90"), t_now - 30_000),
            SignalObservation("vol_vrp", "BTC", _D("0.6"), _D("0.85"), t_now - 30_000),
            SignalObservation("vol_vrp", "ETH", _D("1.4") + drift, _D("0.85"), t_now - 30_000),
            SignalObservation("vol_vrp", "SOL", _D("-0.7"), _D("0.85"), t_now - 30_000),
            SignalObservation("vol_vrp", "HYPE", _D("0.9"), _D("0.85"), t_now - 30_000),
            SignalObservation("vol_vrp", "ARB", _D("-1.5"), _D("0.85"), t_now - 30_000),
            SignalObservation("vol_vrp", "DOGE", _D("-0.4"), _D("0.85"), t_now - 30_000),
        )
        profs = {
            a: AssetExecutionProfile(
                asset=a,
                spread_bps=_D("1.5") if a in ("BTC", "ETH") else _D("2.4"),
                l2_depth_10bps_usd=_D("250000") if a in ("BTC", "ETH") else _D("120000"),
                volatility_1m_bps=_D("6.0"),
                book_imbalance=_ZERO,
                alpha_decay_bps_per_min=_D("0.5"),
                max_chase_window_s=_D("45"),
                timestamp_ms=t_now - 1_000,
            )
            for a in assets
        }
        meta_recs: tuple[MetaCalibrationRecord, ...]
        if i == 0:
            meta_recs = tuple(
                MetaCalibrationRecord(
                    entry_ts_ms=t_now - (18 - k) * step_ms,
                    resolved_ts_ms=t_now - (17 - k) * step_ms,
                    raw_probability=_D("0.76") if k % 2 == 0 else _D("0.35"),
                    realized_label=1 if k % 2 == 0 else 0,
                )
                for k in range(12)
            )
        else:
            meta_recs = (
                MetaCalibrationRecord(
                    entry_ts_ms=t_now - 2 * step_ms,
                    resolved_ts_ms=t_now,
                    raw_probability=_D("0.74") if i % 2 == 0 else _D("0.38"),
                    realized_label=1 if i % 2 == 0 else 0,
                ),
            )

        row: dict[str, Any] = {
            "now_ms": t_now,
            "signal_observations": obs,
            "return_frame": frame_ret,
            "vol_by_asset": vol_by_asset,
            "execution_profiles": profs,
            "candidate_meta_probs": {
                "BTC": _D("0.78"),
                "ETH": _D("0.72"),
                "SOL": _D("0.70"),
                "HYPE": _D("0.75"),
                "ARB": _D("0.42"),
                "DOGE": _D("0.76"),
            },
            "meta_calibration_records": meta_recs,
            "realized_returns": frame_ret["returns"],
            "closed_families": ("retired_meme_beta",),
            "box_stress_bp": _D("20") + _D(str(i * 10)),
            "action_mode": "NORMAL",
        }
        if i == 0:
            row["seed_return_frames"] = seed_frames
        timeline.append(row)
    return timeline


def build_offline_sample_snapshot(
    *,
    now_ms: int = SAMPLE_NOW_MS,
    scenario: str = REGIME_TRENDING_CALM,
) -> dict[str, object]:
    """Build a single deterministic verified offline sample snapshot."""
    sample = build_offline_sample_mesh_inputs(now_ms=now_ms, scenario=scenario)
    return build_orthogonal_alpha_exec_mesh_snapshot(**sample)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Wave 30-C Pure Lane-A Orthogonal Alpha x Meta-Labeling x Regime x Execution-Alpha Mesh."
    )
    parser.add_argument("--offline-sample", action="store_true", required=True)
    args = parser.parse_args(argv)
    if args.offline_sample:
        snap = build_offline_sample_snapshot()
        if not verify_orthogonal_alpha_exec_mesh_snapshot(snap):
            raise RuntimeError("self-verification of Wave 30-C snapshot failed")
        print(json.dumps(snap, sort_keys=True, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
