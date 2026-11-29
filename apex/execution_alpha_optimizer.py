"""Offline funded-account execution alpha and maker-vs-taker fee-drag optimizer.

Pure Lane A research and pre-trade analytics module (``PAPER_SHADOW_ONLY = True``,
``LIVE_ORDER_CAPABLE = False``). Nothing in this module signs, places, cancels,
or routes live or testnet orders, touches live OMS state, or performs network I/O.

Units and microstructure model
------------------------------
All calculations run inside an isolated 60-digit ``decimal.Context`` with exact
``Decimal`` inputs (``bool`` and binary ``float`` are rejected fail-closed).
Timestamps are UTC epoch milliseconds evaluated against an explicit ``now_ms``.
Per-tactic expected costs in basis points are quantized to ``1e-6`` bps so every
order's USD cost ``notional_usd * cost_bps / 10_000`` is an exact finite decimal
shift, guaranteeing exact USD conservation across orders, breakdowns, and
annualized projections with zero rounding drift.

Let ``N`` be ``notional_usd > 0``, ``D10`` be ``l2_depth_10bps_usd > 0``,
``rho = N / D10``, ``h = spread_bps / 2``, ``sigma = volatility_1m_bps``,
``lambda_d = alpha_decay_bps_per_min``, ``d = +1`` for ``BUY`` or ``-1`` for
``SELL``, and ``I`` be ``book_imbalance`` in ``[-1, 1]`` defined as
``(bid_depth - ask_depth) / (bid_depth + ask_depth)``.
Directional order-book pressures relative to our side are:

* ``u_run = max(0, d * I)``: same-side book stacking (price running away from a
  resting passive quote, lowering fill probability and raising chase drift).
* ``u_tox = max(0, -d * I)``: opposing-side book stacking (flow hitting our
  resting passive quote, increasing adverse selection conditional on fill).

Book-walk impact for depth utilization ``rho``:

    impact_bps(rho) = impact_ref_bps * (0.5 * rho + 0.5 * rho^2)

Hard safety invariants:

1. ``EMERGENCY_FLATTEN`` and ``STOP_LOSS`` ALWAYS select
   ``IOC_IMMEDIATE_ESCALATE`` (``clip_count = 1``, ``chase_timeout_s = 0``).
   Risk-critical exits never wait passively for a maker fill.
2. ``DEADBAND_SUPPRESS`` is strictly forbidden for ``REDUCE_RISK``,
   ``EMERGENCY_FLATTEN``, and ``STOP_LOSS``. Risk reductions are never
   suppressed, even below ``min_order_usd`` or with negative expected edge.

For ``ROUTINE_REBALANCE``, ``ALPHA_ENTRY``, and ``REDUCE_RISK`` the optimizer
compares four tactics:

1. ``IOC_SWEEP``:
       taker_fee_bps + h + impact_bps(rho)
2. ``POST_ONLY_MAKER_CHASE`` (evaluated across deterministic chase timeouts up
   to ``min(max_chase_window_s, urgency_chase_cap_s, max_maker_chase_window_s)``):
       p_fill * (maker_fee_bps - half_spread_capture_bps + adverse_fill_bps)
       + (1 - p_fill) * (taker_fee_bps + h + impact_bps(rho) + chase_drift_bps)
3. ``SPLIT_TWAP_IOC`` (``K >= 2`` equal child IOC clips to stay under L2 depth):
       taker_fee_bps + h + impact_bps(rho / K) + perm_impact_bps(K)
       + twap_timing_bps(K)
4. ``DEADBAND_SUPPRESS`` (non-risk-reducing urgencies only):
       selected when ``notional_usd < min_order_usd`` or
       ``expected_edge_bps <= 0`` or
       ``expected_edge_bps < max(0, 2 * best_active_cost_bps)``.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import tempfile
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, fields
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
from pathlib import Path


PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
THREE_PLANE_ISOLATED = True
EXECUTION_MODE = "PAPER_SHADOW_ONLY"
SCHEMA = "apex.exec_alpha_optimizer.v1"

URGENCY_ROUTINE_REBALANCE = "ROUTINE_REBALANCE"
URGENCY_ALPHA_ENTRY = "ALPHA_ENTRY"
URGENCY_REDUCE_RISK = "REDUCE_RISK"
URGENCY_EMERGENCY_FLATTEN = "EMERGENCY_FLATTEN"
URGENCY_STOP_LOSS = "STOP_LOSS"

URGENCY_LEVELS: tuple[str, ...] = (
    URGENCY_ROUTINE_REBALANCE,
    URGENCY_ALPHA_ENTRY,
    URGENCY_REDUCE_RISK,
    URGENCY_EMERGENCY_FLATTEN,
    URGENCY_STOP_LOSS,
)
IMMEDIATE_ESCALATE_URGENCIES: frozenset[str] = frozenset({
    URGENCY_EMERGENCY_FLATTEN,
    URGENCY_STOP_LOSS,
})
RISK_REDUCING_URGENCIES: frozenset[str] = frozenset({
    URGENCY_REDUCE_RISK,
    URGENCY_EMERGENCY_FLATTEN,
    URGENCY_STOP_LOSS,
})

STYLE_IOC_IMMEDIATE_ESCALATE = "IOC_IMMEDIATE_ESCALATE"
STYLE_IOC_SWEEP = "IOC_SWEEP"
STYLE_POST_ONLY_MAKER_CHASE = "POST_ONLY_MAKER_CHASE"
STYLE_SPLIT_TWAP_IOC = "SPLIT_TWAP_IOC"
STYLE_DEADBAND_SUPPRESS = "DEADBAND_SUPPRESS"

EXECUTION_STYLES: tuple[str, ...] = (
    STYLE_IOC_IMMEDIATE_ESCALATE,
    STYLE_IOC_SWEEP,
    STYLE_POST_ONLY_MAKER_CHASE,
    STYLE_SPLIT_TWAP_IOC,
    STYLE_DEADBAND_SUPPRESS,
)

SIDE_BUY = "BUY"
SIDE_SELL = "SELL"

_D = Decimal
_ZERO = _D("0")
_ONE = _D("1")
_TWO = _D("2")
_HALF = _D("0.5")
_HUNDRED = _D("100")
_SIXTY = _D("60")
_BPS = _D("10000")
_BPS_QUANTUM = _D("0.000001")
_PROB_QUANTUM = _D("0.000001")
_RATIO_QUANTUM = _D("0.000001")

DEFAULT_MAKER_FEE_BPS = _D("1.5")
DEFAULT_TAKER_FEE_BPS = _D("4.5")
DEFAULT_MIN_ORDER_USD = _D("10")
DEFAULT_MAX_TELEMETRY_AGE_MS = 60_000
DEFAULT_PASSES_PER_DAY = 24
DEFAULT_DAYS_PER_YEAR = 365
DEFAULT_OFFLINE_SAMPLE_NOW_MS = 1_795_737_600_000

_MAX_EPOCH_MS = 2**63 - 1
_MAX_DECIMAL_DIGITS = 40
_MAX_DECIMAL_EXP = 18

_CTX = Context(
    prec=60,
    rounding=ROUND_HALF_EVEN,
    Emax=999_999,
    Emin=-999_999,
    traps=[InvalidOperation, DivisionByZero, Overflow],
)

_CHASE_WINDOW_GRID_S: tuple[Decimal, ...] = (
    _D("5"),
    _D("10"),
    _D("15"),
    _D("20"),
    _D("30"),
    _D("45"),
    _D("60"),
    _D("90"),
    _D("120"),
)

_ADDRESS_RE = re.compile(r"0x[a-fA-F0-9]{40}")
_MASKED_ADDRESS = "<masked-address>"
_KEY_NORMALIZE_RE = re.compile(r"[^a-z0-9]")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")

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
    "private", "privatekey", "refreshtoken", "secret", "secretkey",
    "seed", "seedphrase", "signingkey", "token", "walletkey",
    "walletprivatekey", "email", "emailaddress", "phone", "phonenumber",
    "fullname", "firstname", "lastname", "dob", "dateofbirth", "ssn",
    "taxid", "passport", "passportnumber", "nationalid", "homeaddress",
    "ipaddress", "kyc", "kycdata",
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
    "equity_usd",
    "passes_per_day",
    "days_per_year",
    "summary",
    "style_counts",
    "by_style",
    "by_urgency",
    "by_symbol",
    "decisions",
    "snapshot_sha256",
})


class ExecutionAlphaValidationError(ValueError):
    """Fail-closed validation error for stale, non-finite, or malformed inputs."""


class ThreePlaneIsolationError(ValueError):
    """Raised when a payload contains secret material or customer-plane fields."""


# ---------------------------------------------------------------------------
# Input & configuration dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class OrderExecutionContext:
    """Single-order microstructure and urgency context for execution selection."""

    symbol: str
    side: str
    notional_usd: Decimal
    urgency: str
    spread_bps: Decimal
    l2_depth_10bps_usd: Decimal
    volatility_1m_bps: Decimal
    book_imbalance: Decimal
    alpha_decay_bps_per_min: Decimal
    max_chase_window_s: Decimal
    timestamp_ms: int
    maker_fee_bps: Decimal = DEFAULT_MAKER_FEE_BPS
    taker_fee_bps: Decimal = DEFAULT_TAKER_FEE_BPS
    expected_edge_bps: Decimal | None = None
    order_id: str | None = None


@dataclass(frozen=True)
class OptimizerConfig:
    """Exact Decimal parameters governing execution cost and tactic selection."""

    min_order_usd: Decimal = DEFAULT_MIN_ORDER_USD
    max_telemetry_age_ms: int = DEFAULT_MAX_TELEMETRY_AGE_MS
    max_clip_count: int = 12
    reduce_risk_max_clip_count: int = 4
    min_clip_notional_usd: Decimal = DEFAULT_MIN_ORDER_USD
    split_interval_s: Decimal = _D("5")
    split_permanent_impact_share: Decimal = _D("0.30")
    impact_reference_bps: Decimal = _D("10")
    chase_half_life_s: Decimal = _D("12")
    chase_round_trip_overhead_s: Decimal = _D("1")
    max_chase_fill_prob: Decimal = _D("0.95")
    imbalance_fill_penalty: Decimal = _D("0.75")
    depth_fill_penalty: Decimal = _D("0.50")
    calm_vol_threshold_bps: Decimal = _D("15")
    vol_fill_decay_scale_bps: Decimal = _D("100")
    half_spread_capture_fraction: Decimal = _D("0.80")
    adverse_selection_vol_coeff: Decimal = _D("0.15")
    adverse_selection_toxic_mult: Decimal = _D("2.0")
    adverse_selection_toxic_spread_coeff: Decimal = _D("1.5")
    fill_wait_decay_fraction: Decimal = _D("0.50")
    chase_drift_vol_base_coeff: Decimal = _D("0.30")
    chase_drift_vol_imb_coeff: Decimal = _D("1.25")
    chase_drift_imb_spread_coeff: Decimal = _D("4.0")
    twap_timing_vol_base_coeff: Decimal = _D("0.15")
    twap_timing_vol_imb_coeff: Decimal = _D("0.50")
    min_maker_chase_window_s: Decimal = _D("5")
    max_maker_chase_window_s: Decimal = _D("120")
    routine_rebalance_chase_cap_s: Decimal = _D("60")
    alpha_entry_chase_cap_s: Decimal = _D("30")
    reduce_risk_chase_cap_s: Decimal = _D("15")
    min_non_ioc_advantage_bps: Decimal = _D("0.10")
    passes_per_day: int = DEFAULT_PASSES_PER_DAY
    days_per_year: int = DEFAULT_DAYS_PER_YEAR


# ---------------------------------------------------------------------------
# Output dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TacticEvaluation:
    """Cost and feasibility assessment for one candidate execution tactic."""

    style: str
    feasible: bool
    expected_cost_bps: Decimal | None
    clip_count: int
    chase_timeout_s: Decimal
    fill_probability: Decimal | None = None
    reason: str = ""


@dataclass(frozen=True)
class ExecutionStyleDecision:
    """Optimal execution style and exact cost/savings breakdown for one order."""

    symbol: str
    side: str
    urgency: str
    notional_usd: Decimal
    selected_style: str
    expected_cost_bps: Decimal
    baseline_ioc_cost_bps: Decimal
    savings_bps: Decimal
    expected_cost_usd: Decimal
    baseline_ioc_cost_usd: Decimal
    savings_usd: Decimal
    recommended_clip_count: int
    recommended_chase_timeout_s: Decimal
    fill_probability: Decimal
    half_spread_bps: Decimal
    impact_bps: Decimal
    half_spread_capture_bps: Decimal
    adverse_fill_bps: Decimal
    chase_drift_bps: Decimal
    round_trip_cost_bps: Decimal
    tactic_evaluations: Mapping[str, TacticEvaluation]
    safety_override: bool
    suppression_reason: str | None
    decision_reason: str
    timestamp_ms: int
    now_ms: int
    order_id: str | None = None


@dataclass(frozen=True)
class ExecutionSavingsForecast:
    """Batch-level and annualized execution cost and fee-savings forecast."""

    now_ms: int
    equity_usd: Decimal
    passes_per_day: int
    days_per_year: int
    order_count: int
    total_notional_usd: Decimal
    executed_notional_usd: Decimal
    suppressed_notional_usd: Decimal
    baseline_ioc_cost_usd: Decimal
    optimized_cost_usd: Decimal
    net_savings_usd_per_pass: Decimal
    baseline_ioc_cost_bps: Decimal
    optimized_cost_bps: Decimal
    net_savings_bps_per_pass_on_notional: Decimal
    turnover_x_per_pass: Decimal
    daily_turnover_x: Decimal
    annual_turnover_x: Decimal
    projected_daily_savings_usd: Decimal
    projected_annual_baseline_cost_usd: Decimal
    projected_annual_optimized_cost_usd: Decimal
    projected_annual_savings_usd: Decimal
    projected_annual_savings_bps: Decimal
    projected_annual_savings_pct: Decimal
    maker_selected_order_share_pct: Decimal
    maker_selected_notional_share_pct: Decimal
    safety_override_count: int
    suppressed_order_count: int
    usd_conservation_ok: bool
    style_counts: Mapping[str, int]
    by_style: Mapping[str, Mapping[str, Decimal | int]]
    by_urgency: Mapping[str, Mapping[str, Decimal | int]]
    by_symbol: Mapping[str, Mapping[str, Decimal | int]]
    decisions: tuple[ExecutionStyleDecision, ...]


_INSPECTABLE_RECORDS = (
    OrderExecutionContext,
    OptimizerConfig,
    TacticEvaluation,
    ExecutionStyleDecision,
    ExecutionSavingsForecast,
)
_CTX_FIELD_NAMES = frozenset(f.name for f in fields(OrderExecutionContext))


# ---------------------------------------------------------------------------
# Security, redaction & validation helpers
# ---------------------------------------------------------------------------


def mask_addresses(text: str) -> str:
    """Replace every 40-hex ``0x`` address with a deterministic redaction token."""
    return _ADDRESS_RE.sub(_MASKED_ADDRESS, text)


def _contains_secret_literal(text: str) -> bool:
    return any(pattern.search(text) for pattern in _SECRET_VALUE_PATTERNS)


def _is_forbidden_key(key: str) -> bool:
    normalized = _KEY_NORMALIZE_RE.sub("", key.casefold())
    if normalized in _FORBIDDEN_EXACT_KEYS:
        return True
    return any(part in normalized for part in _FORBIDDEN_KEY_PARTS)


def _check_isolation(*values: object) -> None:
    """Recursively reject forbidden keys, embedded secret literals, and opaque objects."""
    pending: list[object] = list(values)
    seen: set[int] = set()
    while pending:
        value = pending.pop()
        kind = type(value)
        if value is None or kind in (int, bool, Decimal, float):
            continue
        if kind is str:
            if _contains_secret_literal(value):
                raise ThreePlaneIsolationError("Refused embedded secret literal in payload")
            continue
        obj_id = id(value)
        if obj_id in seen:
            continue
        seen.add(obj_id)
        if isinstance(value, Mapping):
            for key, item in value.items():
                if type(key) is not str:
                    raise ThreePlaneIsolationError("Three-Plane Isolation requires string keys")
                if _is_forbidden_key(key) or _contains_secret_literal(key):
                    raise ThreePlaneIsolationError("Three-Plane Isolation refused a forbidden key")
                pending.append(item)
        elif isinstance(value, (list, tuple)):
            pending.extend(value)
        elif kind in _INSPECTABLE_RECORDS:
            pending.extend(getattr(value, f.name) for f in fields(kind))
        else:
            raise ThreePlaneIsolationError(
                f"Three-Plane Isolation requires inspectable records, got {kind.__name__}"
            )


def _exact_int(value: object, name: str, *, minimum: int = 0, maximum: int = _MAX_EPOCH_MS) -> int:
    if type(value) is not int:
        raise ExecutionAlphaValidationError(f"{name} must be an exact non-bool int")
    if value < minimum or value > maximum:
        raise ExecutionAlphaValidationError(f"{name} must be in [{minimum}, {maximum}]")
    return value


def _decimal(
    value: object,
    name: str,
    *,
    positive: bool = False,
    nonnegative: bool = False,
    minimum: Decimal | None = None,
    maximum: Decimal | None = None,
) -> Decimal:
    if type(value) is bool or type(value) not in (Decimal, int, str):
        raise ExecutionAlphaValidationError(f"{name} must be a finite exact Decimal, int, or decimal str")
    if type(value) is str:
        if not value or value != value.strip():
            raise ExecutionAlphaValidationError(f"{name} must not be empty or padded with whitespace")
    try:
        number = value if isinstance(value, Decimal) else _D(value)
    except (InvalidOperation, ValueError, TypeError):
        raise ExecutionAlphaValidationError(f"{name} is not a valid finite decimal") from None
    if not number.is_finite():
        raise ExecutionAlphaValidationError(f"{name} must be finite (NaN/Inf rejected)")
    if number.is_zero():
        number = _ZERO
    else:
        tup = number.as_tuple()
        if len(tup.digits) > _MAX_DECIMAL_DIGITS or abs(number.adjusted()) > _MAX_DECIMAL_EXP:
            raise ExecutionAlphaValidationError(f"{name} exceeds supported decimal precision or magnitude")
    if positive and number <= _ZERO:
        raise ExecutionAlphaValidationError(f"{name} must be strictly positive")
    if nonnegative and number < _ZERO:
        raise ExecutionAlphaValidationError(f"{name} must be nonnegative")
    if minimum is not None and number < minimum:
        raise ExecutionAlphaValidationError(f"{name} must be >= {minimum}")
    if maximum is not None and number > maximum:
        raise ExecutionAlphaValidationError(f"{name} must be <= {maximum}")
    return number


def _clean_text(value: object, name: str, *, allow_none: bool = False, max_len: int = 128) -> str | None:
    if value is None:
        if allow_none:
            return None
        raise ExecutionAlphaValidationError(f"{name} is required")
    if type(value) is not str:
        raise ExecutionAlphaValidationError(f"{name} must be a string")
    stripped = value.strip()
    if not stripped or len(stripped) > max_len:
        raise ExecutionAlphaValidationError(f"{name} must be a non-empty string of length <= {max_len}")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in stripped):
        raise ExecutionAlphaValidationError(f"{name} must not contain control characters")
    if _contains_secret_literal(stripped):
        raise ThreePlaneIsolationError(f"{name} contains a forbidden secret literal")
    return mask_addresses(stripped)


def _sum_exact(values: Iterable[Decimal]) -> Decimal:
    """Exact decimal sum without intermediate rounding across mixed exponents."""
    items = [v for v in values if v]
    if not items:
        return _ZERO
    low_exp = min(v.as_tuple().exponent for v in items)
    high_adj = max(v.adjusted() for v in items)
    with localcontext(_CTX) as ctx:
        ctx.prec = max(ctx.prec, high_adj - low_exp + 4 + len(str(len(items))))
        total = _ZERO
        for item in items:
            total += item
        return _ZERO if total.is_zero() else total


def _validate_config(cfg: OptimizerConfig | None) -> OptimizerConfig:
    if cfg is None:
        return OptimizerConfig()
    if type(cfg) is not OptimizerConfig:
        raise ExecutionAlphaValidationError("cfg must be an OptimizerConfig instance")
    _check_isolation(cfg)
    min_order = _decimal(cfg.min_order_usd, "min_order_usd", positive=True, maximum=_D("1000000000"))
    max_age = _exact_int(cfg.max_telemetry_age_ms, "max_telemetry_age_ms", minimum=0)
    max_clips = _exact_int(cfg.max_clip_count, "max_clip_count", minimum=2, maximum=100)
    rr_clips = _exact_int(cfg.reduce_risk_max_clip_count, "reduce_risk_max_clip_count", minimum=1, maximum=max_clips)
    min_clip_usd = _decimal(cfg.min_clip_notional_usd, "min_clip_notional_usd", positive=True, maximum=_D("1000000000"))
    split_interval = _decimal(cfg.split_interval_s, "split_interval_s", positive=True, maximum=_D("3600"))
    perm_share = _decimal(cfg.split_permanent_impact_share, "split_permanent_impact_share", minimum=_ZERO, maximum=_ONE)
    impact_ref = _decimal(cfg.impact_reference_bps, "impact_reference_bps", positive=True, maximum=_D("10000"))
    half_life = _decimal(cfg.chase_half_life_s, "chase_half_life_s", positive=True, maximum=_D("3600"))
    rt_overhead = _decimal(cfg.chase_round_trip_overhead_s, "chase_round_trip_overhead_s", minimum=_ZERO, maximum=_D("60"))
    max_p_fill = _decimal(cfg.max_chase_fill_prob, "max_chase_fill_prob", positive=True, maximum=_ONE)
    imb_pen = _decimal(cfg.imbalance_fill_penalty, "imbalance_fill_penalty", minimum=_ZERO, maximum=_ONE)
    depth_pen = _decimal(cfg.depth_fill_penalty, "depth_fill_penalty", minimum=_ZERO, maximum=_D("100"))
    calm_vol = _decimal(cfg.calm_vol_threshold_bps, "calm_vol_threshold_bps", minimum=_ZERO, maximum=_D("10000"))
    vol_decay = _decimal(cfg.vol_fill_decay_scale_bps, "vol_fill_decay_scale_bps", positive=True, maximum=_D("100000"))
    hs_cap = _decimal(cfg.half_spread_capture_fraction, "half_spread_capture_fraction", minimum=_ZERO, maximum=_ONE)
    adv_vol = _decimal(cfg.adverse_selection_vol_coeff, "adverse_selection_vol_coeff", minimum=_ZERO, maximum=_D("100"))
    adv_tox_m = _decimal(cfg.adverse_selection_toxic_mult, "adverse_selection_toxic_mult", minimum=_ZERO, maximum=_D("100"))
    adv_tox_s = _decimal(
        cfg.adverse_selection_toxic_spread_coeff, "adverse_selection_toxic_spread_coeff", minimum=_ZERO, maximum=_D("100")
    )
    fill_decay = _decimal(cfg.fill_wait_decay_fraction, "fill_wait_decay_fraction", minimum=_ZERO, maximum=_ONE)
    drift_base = _decimal(cfg.chase_drift_vol_base_coeff, "chase_drift_vol_base_coeff", minimum=_ZERO, maximum=_D("100"))
    drift_imb = _decimal(cfg.chase_drift_vol_imb_coeff, "chase_drift_vol_imb_coeff", minimum=_ZERO, maximum=_D("100"))
    drift_sp = _decimal(cfg.chase_drift_imb_spread_coeff, "chase_drift_imb_spread_coeff", minimum=_ZERO, maximum=_D("100"))
    twap_base = _decimal(cfg.twap_timing_vol_base_coeff, "twap_timing_vol_base_coeff", minimum=_ZERO, maximum=_D("100"))
    twap_imb = _decimal(cfg.twap_timing_vol_imb_coeff, "twap_timing_vol_imb_coeff", minimum=_ZERO, maximum=_D("100"))
    min_chase = _decimal(cfg.min_maker_chase_window_s, "min_maker_chase_window_s", positive=True, maximum=_D("3600"))
    max_chase = _decimal(cfg.max_maker_chase_window_s, "max_maker_chase_window_s", minimum=min_chase, maximum=_D("3600"))
    routine_cap = _decimal(cfg.routine_rebalance_chase_cap_s, "routine_rebalance_chase_cap_s", positive=True, maximum=_D("3600"))
    alpha_cap = _decimal(cfg.alpha_entry_chase_cap_s, "alpha_entry_chase_cap_s", positive=True, maximum=_D("3600"))
    rr_cap = _decimal(cfg.reduce_risk_chase_cap_s, "reduce_risk_chase_cap_s", positive=True, maximum=_D("3600"))
    min_adv = _decimal(cfg.min_non_ioc_advantage_bps, "min_non_ioc_advantage_bps", minimum=_ZERO, maximum=_D("1000"))
    passes = _exact_int(cfg.passes_per_day, "passes_per_day", minimum=1, maximum=86_400)
    days = _exact_int(cfg.days_per_year, "days_per_year", minimum=1, maximum=366)
    return OptimizerConfig(
        min_order_usd=min_order,
        max_telemetry_age_ms=max_age,
        max_clip_count=max_clips,
        reduce_risk_max_clip_count=rr_clips,
        min_clip_notional_usd=min_clip_usd,
        split_interval_s=split_interval,
        split_permanent_impact_share=perm_share,
        impact_reference_bps=impact_ref,
        chase_half_life_s=half_life,
        chase_round_trip_overhead_s=rt_overhead,
        max_chase_fill_prob=max_p_fill,
        imbalance_fill_penalty=imb_pen,
        depth_fill_penalty=depth_pen,
        calm_vol_threshold_bps=calm_vol,
        vol_fill_decay_scale_bps=vol_decay,
        half_spread_capture_fraction=hs_cap,
        adverse_selection_vol_coeff=adv_vol,
        adverse_selection_toxic_mult=adv_tox_m,
        adverse_selection_toxic_spread_coeff=adv_tox_s,
        fill_wait_decay_fraction=fill_decay,
        chase_drift_vol_base_coeff=drift_base,
        chase_drift_vol_imb_coeff=drift_imb,
        chase_drift_imb_spread_coeff=drift_sp,
        twap_timing_vol_base_coeff=twap_base,
        twap_timing_vol_imb_coeff=twap_imb,
        min_maker_chase_window_s=min_chase,
        max_maker_chase_window_s=max_chase,
        routine_rebalance_chase_cap_s=routine_cap,
        alpha_entry_chase_cap_s=alpha_cap,
        reduce_risk_chase_cap_s=rr_cap,
        min_non_ioc_advantage_bps=min_adv,
        passes_per_day=passes,
        days_per_year=days,
    )


def _coerce_context(
    raw: OrderExecutionContext | Mapping[str, object],
    *,
    now_ms: int,
    cfg: OptimizerConfig,
) -> OrderExecutionContext:
    _check_isolation(raw)
    if type(raw) is OrderExecutionContext:
        ctx = raw
    elif isinstance(raw, Mapping):
        unknown = set(raw.keys()) - _CTX_FIELD_NAMES
        if unknown:
            raise ExecutionAlphaValidationError(f"unknown OrderExecutionContext fields: {sorted(unknown)}")
        try:
            ctx = OrderExecutionContext(**raw)
        except TypeError as exc:
            raise ExecutionAlphaValidationError(f"invalid OrderExecutionContext mapping: {exc}") from None
    else:
        raise ExecutionAlphaValidationError("order context must be an OrderExecutionContext or mapping")

    symbol = _clean_text(ctx.symbol, "symbol", allow_none=False, max_len=64)
    assert symbol is not None

    if type(ctx.side) is not str or ctx.side not in ("BUY", "SELL", "buy", "sell"):
        raise ExecutionAlphaValidationError("side must be 'BUY' or 'SELL'")
    side = ctx.side.upper()

    if type(ctx.urgency) is not str or ctx.urgency not in URGENCY_LEVELS:
        raise ExecutionAlphaValidationError(f"urgency must be one of {URGENCY_LEVELS}")

    ts_ms = _exact_int(ctx.timestamp_ms, "timestamp_ms", minimum=0)
    if ts_ms > now_ms:
        raise ExecutionAlphaValidationError("future telemetry timestamp rejected (timestamp_ms > now_ms)")
    if now_ms - ts_ms > cfg.max_telemetry_age_ms:
        raise ExecutionAlphaValidationError(
            f"stale telemetry rejected (age {now_ms - ts_ms}ms > max {cfg.max_telemetry_age_ms}ms)"
        )

    notional_usd = _decimal(ctx.notional_usd, "notional_usd", positive=True, maximum=_D("1000000000000"))
    spread_bps = _decimal(ctx.spread_bps, "spread_bps", nonnegative=True, maximum=_D("10000"))
    l2_depth = _decimal(ctx.l2_depth_10bps_usd, "l2_depth_10bps_usd", positive=True, maximum=_D("100000000000000"))
    vol_1m = _decimal(ctx.volatility_1m_bps, "volatility_1m_bps", nonnegative=True, maximum=_D("10000"))
    imbalance = _decimal(ctx.book_imbalance, "book_imbalance", minimum=-_ONE, maximum=_ONE)
    maker_fee = _decimal(ctx.maker_fee_bps, "maker_fee_bps", minimum=_D("-100"), maximum=_D("1000"))
    taker_fee = _decimal(ctx.taker_fee_bps, "taker_fee_bps", minimum=_ZERO, maximum=_D("1000"))
    alpha_decay = _decimal(ctx.alpha_decay_bps_per_min, "alpha_decay_bps_per_min", nonnegative=True, maximum=_D("10000"))
    chase_window = _decimal(ctx.max_chase_window_s, "max_chase_window_s", nonnegative=True, maximum=_D("3600"))
    expected_edge = (
        None
        if ctx.expected_edge_bps is None
        else _decimal(ctx.expected_edge_bps, "expected_edge_bps", minimum=_D("-10000"), maximum=_D("100000"))
    )
    order_id = _clean_text(ctx.order_id, "order_id", allow_none=True, max_len=128)

    return OrderExecutionContext(
        symbol=symbol,
        side=side,
        notional_usd=notional_usd,
        urgency=ctx.urgency,
        spread_bps=spread_bps,
        l2_depth_10bps_usd=l2_depth,
        volatility_1m_bps=vol_1m,
        book_imbalance=imbalance,
        alpha_decay_bps_per_min=alpha_decay,
        max_chase_window_s=chase_window,
        timestamp_ms=ts_ms,
        maker_fee_bps=maker_fee,
        taker_fee_bps=taker_fee,
        expected_edge_bps=expected_edge,
        order_id=order_id,
    )


# ---------------------------------------------------------------------------
# Core microstructure pricing kernels (all run inside _CTX)
# ---------------------------------------------------------------------------


def _q_bps(value: Decimal) -> Decimal:
    out = value.quantize(_BPS_QUANTUM, rounding=ROUND_HALF_EVEN)
    return _ZERO if out.is_zero() else out


def _q_prob(value: Decimal) -> Decimal:
    out = value.quantize(_PROB_QUANTUM, rounding=ROUND_HALF_EVEN)
    return _ZERO if out.is_zero() else out


def _impact_bps(depth_ratio: Decimal, cfg: OptimizerConfig) -> Decimal:
    return cfg.impact_reference_bps * (_HALF * depth_ratio + _HALF * depth_ratio * depth_ratio)


def _urgency_chase_cap_s(urgency: str, cfg: OptimizerConfig) -> Decimal:
    if urgency == URGENCY_REDUCE_RISK:
        return cfg.reduce_risk_chase_cap_s
    if urgency == URGENCY_ALPHA_ENTRY:
        return cfg.alpha_entry_chase_cap_s
    return cfg.routine_rebalance_chase_cap_s


def _eval_maker_chase_for_window(
    ctx: OrderExecutionContext,
    window_s: Decimal,
    *,
    half_spread: Decimal,
    depth_ratio: Decimal,
    ioc_cost_raw: Decimal,
    u_run: Decimal,
    u_tox: Decimal,
    cfg: OptimizerConfig,
) -> tuple[Decimal, Decimal, Decimal, Decimal, Decimal]:
    """Return (cost_bps, p_fill, half_spread_capture, adverse_fill, chase_drift)."""
    time_factor = window_s / (window_s + cfg.chase_half_life_s)
    imb_factor = _ONE - cfg.imbalance_fill_penalty * u_run
    depth_factor = _ONE / (_ONE + cfg.depth_fill_penalty * depth_ratio)
    excess_vol = max(_ZERO, ctx.volatility_1m_bps - cfg.calm_vol_threshold_bps)
    vol_factor = _ONE / (_ONE + excess_vol / cfg.vol_fill_decay_scale_bps)
    p_raw = time_factor * imb_factor * depth_factor * vol_factor
    p_fill = min(cfg.max_chase_fill_prob, max(_ZERO, p_raw))

    spread_floor = max(half_spread, _ONE)
    half_spread_capture = cfg.half_spread_capture_fraction * half_spread

    sqrt_fill_min = (window_s / _SIXTY).sqrt()
    selection_cost = (
        cfg.adverse_selection_vol_coeff
        * ctx.volatility_1m_bps
        * sqrt_fill_min
        * (_ONE + cfg.adverse_selection_toxic_mult * u_tox)
        + cfg.adverse_selection_toxic_spread_coeff * u_tox * u_tox * spread_floor
    )
    fill_wait_decay = ctx.alpha_decay_bps_per_min * (cfg.fill_wait_decay_fraction * window_s / _SIXTY)
    adverse_fill = selection_cost + fill_wait_decay

    miss_window_s = window_s + cfg.chase_round_trip_overhead_s
    sqrt_miss_min = (miss_window_s / _SIXTY).sqrt()
    chase_drift = (
        ctx.alpha_decay_bps_per_min * (miss_window_s / _SIXTY)
        + ctx.volatility_1m_bps
        * sqrt_miss_min
        * (cfg.chase_drift_vol_base_coeff + cfg.chase_drift_vol_imb_coeff * u_run)
        + cfg.chase_drift_imb_spread_coeff * u_run * spread_floor
    )

    fill_leg = ctx.maker_fee_bps - half_spread_capture + adverse_fill
    miss_leg = ioc_cost_raw + chase_drift
    expected_cost = p_fill * fill_leg + (_ONE - p_fill) * miss_leg
    return expected_cost, p_fill, half_spread_capture, adverse_fill, chase_drift


def _eval_split_twap_for_clips(
    ctx: OrderExecutionContext,
    clips: int,
    *,
    half_spread: Decimal,
    depth_ratio: Decimal,
    u_run: Decimal,
    cfg: OptimizerConfig,
) -> Decimal:
    k = _D(clips)
    clip_impact = _impact_bps(depth_ratio / k, cfg)
    avg_prior_fraction = (k - _ONE) / (_TWO * k)
    perm_impact = cfg.split_permanent_impact_share * avg_prior_fraction * cfg.impact_reference_bps * _HALF * depth_ratio
    avg_delay_s = (k - _ONE) * cfg.split_interval_s / _TWO
    avg_delay_min = avg_delay_s / _SIXTY
    timing_cost = (
        ctx.alpha_decay_bps_per_min * avg_delay_min
        + ctx.volatility_1m_bps
        * avg_delay_min.sqrt()
        * (cfg.twap_timing_vol_base_coeff + cfg.twap_timing_vol_imb_coeff * u_run)
    )
    return ctx.taker_fee_bps + half_spread + clip_impact + perm_impact + timing_cost


# ---------------------------------------------------------------------------
# Public API 1: Single-order execution style optimizer
# ---------------------------------------------------------------------------


def select_execution_style(
    order: OrderExecutionContext | Mapping[str, object],
    *,
    now_ms: int,
    cfg: OptimizerConfig | None = None,
) -> ExecutionStyleDecision:
    """Select the lowest-cost safe execution tactic for a single order.

    Hard invariants:
    * ``EMERGENCY_FLATTEN`` and ``STOP_LOSS`` ALWAYS select
      ``IOC_IMMEDIATE_ESCALATE`` with ``recommended_clip_count == 1`` and
      ``recommended_chase_timeout_s == 0``.
    * ``DEADBAND_SUPPRESS`` NEVER suppresses ``REDUCE_RISK``,
      ``EMERGENCY_FLATTEN``, or ``STOP_LOSS``.
    """
    valid_now = _exact_int(now_ms, "now_ms", minimum=0)
    config = _validate_config(cfg)
    ctx = _coerce_context(order, now_ms=valid_now, cfg=config)

    try:
        with localcontext(_CTX):
            half_spread = ctx.spread_bps / _TWO
            depth_ratio = ctx.notional_usd / ctx.l2_depth_10bps_usd
            impact_raw = _impact_bps(depth_ratio, config)
            ioc_cost_raw = ctx.taker_fee_bps + half_spread + impact_raw

            baseline_ioc_bps = _q_bps(ioc_cost_raw)
            half_spread_q = _q_bps(half_spread)
            impact_q = _q_bps(impact_raw)

            side_sign = _ONE if ctx.side == SIDE_BUY else -_ONE
            dir_imb = side_sign * ctx.book_imbalance
            u_run = max(_ZERO, dir_imb)
            u_tox = max(_ZERO, -dir_imb)

            # HARD SAFETY INVARIANT: Emergency flatten & stop loss NEVER wait passively.
            if ctx.urgency in IMMEDIATE_ESCALATE_URGENCIES:
                evals = {
                    STYLE_IOC_IMMEDIATE_ESCALATE: TacticEvaluation(
                        style=STYLE_IOC_IMMEDIATE_ESCALATE,
                        feasible=True,
                        expected_cost_bps=baseline_ioc_bps,
                        clip_count=1,
                        chase_timeout_s=_ZERO,
                        fill_probability=_ONE,
                        reason="mandatory_immediate_risk_exit",
                    ),
                    STYLE_IOC_SWEEP: TacticEvaluation(
                        style=STYLE_IOC_SWEEP,
                        feasible=True,
                        expected_cost_bps=baseline_ioc_bps,
                        clip_count=1,
                        chase_timeout_s=_ZERO,
                        fill_probability=_ONE,
                        reason="superseded_by_immediate_escalate",
                    ),
                    STYLE_POST_ONLY_MAKER_CHASE: TacticEvaluation(
                        style=STYLE_POST_ONLY_MAKER_CHASE,
                        feasible=False,
                        expected_cost_bps=None,
                        clip_count=0,
                        chase_timeout_s=_ZERO,
                        fill_probability=None,
                        reason="disallowed_by_safety_invariant",
                    ),
                    STYLE_SPLIT_TWAP_IOC: TacticEvaluation(
                        style=STYLE_SPLIT_TWAP_IOC,
                        feasible=False,
                        expected_cost_bps=None,
                        clip_count=0,
                        chase_timeout_s=_ZERO,
                        fill_probability=None,
                        reason="disallowed_by_safety_invariant",
                    ),
                    STYLE_DEADBAND_SUPPRESS: TacticEvaluation(
                        style=STYLE_DEADBAND_SUPPRESS,
                        feasible=False,
                        expected_cost_bps=None,
                        clip_count=0,
                        chase_timeout_s=_ZERO,
                        fill_probability=None,
                        reason="disallowed_by_safety_invariant",
                    ),
                }
                baseline_usd = (ctx.notional_usd * baseline_ioc_bps).scaleb(-4)
                return ExecutionStyleDecision(
                    symbol=ctx.symbol,
                    side=ctx.side,
                    urgency=ctx.urgency,
                    notional_usd=ctx.notional_usd,
                    selected_style=STYLE_IOC_IMMEDIATE_ESCALATE,
                    expected_cost_bps=baseline_ioc_bps,
                    baseline_ioc_cost_bps=baseline_ioc_bps,
                    savings_bps=_ZERO,
                    expected_cost_usd=baseline_usd,
                    baseline_ioc_cost_usd=baseline_usd,
                    savings_usd=_ZERO,
                    recommended_clip_count=1,
                    recommended_chase_timeout_s=_ZERO,
                    fill_probability=_ONE,
                    half_spread_bps=half_spread_q,
                    impact_bps=impact_q,
                    half_spread_capture_bps=_ZERO,
                    adverse_fill_bps=_ZERO,
                    chase_drift_bps=_ZERO,
                    round_trip_cost_bps=max(_ZERO, _TWO * baseline_ioc_bps),
                    tactic_evaluations=evals,
                    safety_override=True,
                    suppression_reason=None,
                    decision_reason=f"{ctx.urgency}_forces_IOC_IMMEDIATE_ESCALATE",
                    timestamp_ms=ctx.timestamp_ms,
                    now_ms=valid_now,
                    order_id=ctx.order_id,
                )

            # Tactic 1: IOC_SWEEP
            ioc_eval = TacticEvaluation(
                style=STYLE_IOC_SWEEP,
                feasible=True,
                expected_cost_bps=baseline_ioc_bps,
                clip_count=1,
                chase_timeout_s=_ZERO,
                fill_probability=_ONE,
                reason="single_clip_immediate_sweep",
            )

            # Tactic 2: POST_ONLY_MAKER_CHASE
            urgency_cap_s = _urgency_chase_cap_s(ctx.urgency, config)
            effective_chase_cap_s = min(ctx.max_chase_window_s, urgency_cap_s, config.max_maker_chase_window_s)
            maker_best: tuple[Decimal, Decimal, Decimal, Decimal, Decimal, Decimal] | None = None
            if ctx.urgency == URGENCY_REDUCE_RISK and ctx.notional_usd < config.min_order_usd:
                maker_eval = TacticEvaluation(
                    style=STYLE_POST_ONLY_MAKER_CHASE,
                    feasible=False,
                    expected_cost_bps=None,
                    clip_count=0,
                    chase_timeout_s=_ZERO,
                    fill_probability=None,
                    reason="sub_min_reduce_only_uses_ioc",
                )
            elif effective_chase_cap_s < config.min_maker_chase_window_s:
                maker_eval = TacticEvaluation(
                    style=STYLE_POST_ONLY_MAKER_CHASE,
                    feasible=False,
                    expected_cost_bps=None,
                    clip_count=0,
                    chase_timeout_s=_ZERO,
                    fill_probability=None,
                    reason="chase_window_below_minimum",
                )
            else:
                windows = sorted(
                    {w for w in _CHASE_WINDOW_GRID_S if config.min_maker_chase_window_s <= w <= effective_chase_cap_s}
                    | {effective_chase_cap_s}
                )
                for w in windows:
                    cost_raw, p_fill, hs_cap, adv_fill, drift = _eval_maker_chase_for_window(
                        ctx,
                        w,
                        half_spread=half_spread,
                        depth_ratio=depth_ratio,
                        ioc_cost_raw=ioc_cost_raw,
                        u_run=u_run,
                        u_tox=u_tox,
                        cfg=config,
                    )
                    cost_q = _q_bps(cost_raw)
                    if maker_best is None or cost_q < maker_best[0] or (cost_q == maker_best[0] and w < maker_best[1]):
                        maker_best = (cost_q, w, p_fill, hs_cap, adv_fill, drift)
                assert maker_best is not None
                maker_eval = TacticEvaluation(
                    style=STYLE_POST_ONLY_MAKER_CHASE,
                    feasible=True,
                    expected_cost_bps=maker_best[0],
                    clip_count=1,
                    chase_timeout_s=maker_best[1],
                    fill_probability=_q_prob(maker_best[2]),
                    reason="optimal_post_only_maker_chase",
                )

            # Tactic 3: SPLIT_TWAP_IOC (SWEEP_SPLIT)
            clip_cap = config.reduce_risk_max_clip_count if ctx.urgency == URGENCY_REDUCE_RISK else config.max_clip_count
            max_by_notional = int((ctx.notional_usd / config.min_clip_notional_usd).to_integral_value(rounding=ROUND_DOWN))
            max_clips = min(clip_cap, max_by_notional)
            split_best: tuple[Decimal, int] | None = None
            if max_clips < 2:
                split_eval = TacticEvaluation(
                    style=STYLE_SPLIT_TWAP_IOC,
                    feasible=False,
                    expected_cost_bps=None,
                    clip_count=0,
                    chase_timeout_s=_ZERO,
                    fill_probability=None,
                    reason="notional_too_small_to_split",
                )
            else:
                for clips in range(2, max_clips + 1):
                    cost_raw = _eval_split_twap_for_clips(
                        ctx,
                        clips,
                        half_spread=half_spread,
                        depth_ratio=depth_ratio,
                        u_run=u_run,
                        cfg=config,
                    )
                    cost_q = _q_bps(cost_raw)
                    if split_best is None or cost_q < split_best[0]:
                        split_best = (cost_q, clips)
                assert split_best is not None
                split_eval = TacticEvaluation(
                    style=STYLE_SPLIT_TWAP_IOC,
                    feasible=True,
                    expected_cost_bps=split_best[0],
                    clip_count=split_best[1],
                    chase_timeout_s=_ZERO,
                    fill_probability=_ONE,
                    reason="optimal_split_twap_ioc",
                )

            # Pick best active tactic (non-IOC must beat IOC by min_non_ioc_advantage_bps).
            selected_style = STYLE_IOC_SWEEP
            selected_cost_bps = baseline_ioc_bps
            selected_clips = 1
            selected_timeout_s = _ZERO
            selected_p_fill = _ONE
            selected_hs_cap = _ZERO
            selected_adv = _ZERO
            selected_drift = _ZERO
            decision_reason = "ioc_sweep_lowest_expected_cost"

            challengers: list[tuple[Decimal, int, str]] = []
            ioc_threshold = baseline_ioc_bps - config.min_non_ioc_advantage_bps
            if maker_eval.feasible and maker_eval.expected_cost_bps is not None and maker_eval.expected_cost_bps <= ioc_threshold:
                challengers.append((maker_eval.expected_cost_bps, 0, STYLE_POST_ONLY_MAKER_CHASE))
            if split_eval.feasible and split_eval.expected_cost_bps is not None and split_eval.expected_cost_bps <= ioc_threshold:
                challengers.append((split_eval.expected_cost_bps, 1, STYLE_SPLIT_TWAP_IOC))

            if challengers:
                challengers.sort(key=lambda item: (item[0], item[1]))
                winner_style = challengers[0][2]
                if winner_style == STYLE_POST_ONLY_MAKER_CHASE:
                    assert maker_best is not None
                    selected_style = STYLE_POST_ONLY_MAKER_CHASE
                    selected_cost_bps = maker_best[0]
                    selected_clips = 1
                    selected_timeout_s = maker_best[1]
                    selected_p_fill = _q_prob(maker_best[2])
                    selected_hs_cap = _q_bps(maker_best[3])
                    selected_adv = _q_bps(maker_best[4])
                    selected_drift = _q_bps(maker_best[5])
                    decision_reason = "maker_chase_beats_ioc_and_split"
                else:
                    assert split_best is not None
                    selected_style = STYLE_SPLIT_TWAP_IOC
                    selected_cost_bps = split_best[0]
                    selected_clips = split_best[1]
                    selected_timeout_s = _ZERO
                    selected_p_fill = _ONE
                    decision_reason = "split_twap_reduces_l2_depth_impact"

            round_trip_cost_bps = max(_ZERO, _TWO * selected_cost_bps)

            # Tactic 4: DEADBAND_SUPPRESS (strictly forbidden for risk reductions).
            suppression_reason: str | None = None
            if ctx.urgency in RISK_REDUCING_URGENCIES:
                deadband_eval = TacticEvaluation(
                    style=STYLE_DEADBAND_SUPPRESS,
                    feasible=False,
                    expected_cost_bps=None,
                    clip_count=0,
                    chase_timeout_s=_ZERO,
                    fill_probability=None,
                    reason="disallowed_for_risk_reduction",
                )
            else:
                if ctx.notional_usd < config.min_order_usd:
                    suppression_reason = "BELOW_MIN_ORDER_USD"
                elif ctx.expected_edge_bps is not None and (
                    ctx.expected_edge_bps <= _ZERO or ctx.expected_edge_bps < round_trip_cost_bps
                ):
                    suppression_reason = "EDGE_BELOW_ROUND_TRIP_COST"

                if suppression_reason is not None:
                    deadband_eval = TacticEvaluation(
                        style=STYLE_DEADBAND_SUPPRESS,
                        feasible=True,
                        expected_cost_bps=_ZERO,
                        clip_count=0,
                        chase_timeout_s=_ZERO,
                        fill_probability=_ZERO,
                        reason=suppression_reason,
                    )
                    selected_style = STYLE_DEADBAND_SUPPRESS
                    selected_cost_bps = _ZERO
                    selected_clips = 0
                    selected_timeout_s = _ZERO
                    selected_p_fill = _ZERO
                    selected_hs_cap = _ZERO
                    selected_adv = _ZERO
                    selected_drift = _ZERO
                    decision_reason = f"suppressed_{suppression_reason.lower()}"
                else:
                    deadband_eval = TacticEvaluation(
                        style=STYLE_DEADBAND_SUPPRESS,
                        feasible=False,
                        expected_cost_bps=None,
                        clip_count=0,
                        chase_timeout_s=_ZERO,
                        fill_probability=None,
                        reason="order_clears_min_notional_and_edge_hurdle",
                    )

            evals = {
                STYLE_IOC_SWEEP: ioc_eval,
                STYLE_POST_ONLY_MAKER_CHASE: maker_eval,
                STYLE_SPLIT_TWAP_IOC: split_eval,
                STYLE_DEADBAND_SUPPRESS: deadband_eval,
            }

            savings_bps = baseline_ioc_bps - selected_cost_bps
            baseline_usd = (ctx.notional_usd * baseline_ioc_bps).scaleb(-4)
            expected_usd = (ctx.notional_usd * selected_cost_bps).scaleb(-4)
            savings_usd = (ctx.notional_usd * savings_bps).scaleb(-4)
            if baseline_usd - expected_usd != savings_usd:
                raise ExecutionAlphaValidationError("internal USD conservation invariant violated")

            return ExecutionStyleDecision(
                symbol=ctx.symbol,
                side=ctx.side,
                urgency=ctx.urgency,
                notional_usd=ctx.notional_usd,
                selected_style=selected_style,
                expected_cost_bps=selected_cost_bps,
                baseline_ioc_cost_bps=baseline_ioc_bps,
                savings_bps=savings_bps,
                expected_cost_usd=expected_usd,
                baseline_ioc_cost_usd=baseline_usd,
                savings_usd=savings_usd,
                recommended_clip_count=selected_clips,
                recommended_chase_timeout_s=selected_timeout_s,
                fill_probability=selected_p_fill,
                half_spread_bps=half_spread_q,
                impact_bps=impact_q,
                half_spread_capture_bps=selected_hs_cap,
                adverse_fill_bps=selected_adv,
                chase_drift_bps=selected_drift,
                round_trip_cost_bps=round_trip_cost_bps,
                tactic_evaluations=evals,
                safety_override=False,
                suppression_reason=suppression_reason,
                decision_reason=decision_reason,
                timestamp_ms=ctx.timestamp_ms,
                now_ms=valid_now,
                order_id=ctx.order_id,
            )
    except DecimalException as exc:
        raise ExecutionAlphaValidationError(f"decimal arithmetic failed: {exc}") from None


# ---------------------------------------------------------------------------
# Public API 2: Portfolio turnover & annualized fee-savings forecaster
# ---------------------------------------------------------------------------


def _aggregate_bucket(rows: Sequence[ExecutionStyleDecision]) -> dict[str, Decimal | int]:
    return {
        "order_count": len(rows),
        "notional_usd": _sum_exact(r.notional_usd for r in rows),
        "baseline_ioc_cost_usd": _sum_exact(r.baseline_ioc_cost_usd for r in rows),
        "optimized_cost_usd": _sum_exact(r.expected_cost_usd for r in rows),
        "savings_usd": _sum_exact(r.savings_usd for r in rows),
    }


def forecast_execution_savings(
    orders: Sequence[OrderExecutionContext | Mapping[str, object]],
    *,
    equity_usd: Decimal | int | str,
    now_ms: int,
    passes_per_day: int | None = None,
    days_per_year: int | None = None,
    cfg: OptimizerConfig | None = None,
) -> ExecutionSavingsForecast:
    """Forecast per-pass and annualized execution cost savings with exact USD conservation."""
    valid_now = _exact_int(now_ms, "now_ms", minimum=0)
    config = _validate_config(cfg)
    equity = _decimal(equity_usd, "equity_usd", positive=True, maximum=_D("1000000000000"))
    ppd = config.passes_per_day if passes_per_day is None else _exact_int(passes_per_day, "passes_per_day", minimum=1, maximum=86_400)
    dpy = config.days_per_year if days_per_year is None else _exact_int(days_per_year, "days_per_year", minimum=1, maximum=366)

    if isinstance(orders, (str, bytes, Mapping)) or not isinstance(orders, Iterable):
        raise ExecutionAlphaValidationError("orders must be a sequence of OrderExecutionContext or mappings")
    order_list = list(orders)
    _check_isolation(order_list)

    decisions = tuple(select_execution_style(order, now_ms=valid_now, cfg=config) for order in order_list)

    with localcontext(_CTX):
        total_notional = _sum_exact(d.notional_usd for d in decisions)
        executed_notional = _sum_exact(d.notional_usd for d in decisions if d.selected_style != STYLE_DEADBAND_SUPPRESS)
        suppressed_notional = _sum_exact(d.notional_usd for d in decisions if d.selected_style == STYLE_DEADBAND_SUPPRESS)

        baseline_usd = _sum_exact(d.baseline_ioc_cost_usd for d in decisions)
        optimized_usd = _sum_exact(d.expected_cost_usd for d in decisions)
        savings_usd = _sum_exact(d.savings_usd for d in decisions)

        if total_notional > _ZERO:
            baseline_bps = _q_bps(baseline_usd * _BPS / total_notional)
            optimized_bps = _q_bps(optimized_usd * _BPS / total_notional)
        else:
            baseline_bps = _ZERO
            optimized_bps = _ZERO
        savings_bps_on_notional = baseline_bps - optimized_bps

        passes_per_year = _D(ppd * dpy)
        turnover_pass = (total_notional / equity).quantize(_RATIO_QUANTUM, rounding=ROUND_HALF_EVEN)
        daily_turnover = (total_notional * _D(ppd) / equity).quantize(_RATIO_QUANTUM, rounding=ROUND_HALF_EVEN)
        annual_turnover = (total_notional * passes_per_year / equity).quantize(_RATIO_QUANTUM, rounding=ROUND_HALF_EVEN)

        proj_daily_savings_usd = savings_usd * _D(ppd)
        proj_annual_baseline_usd = baseline_usd * passes_per_year
        proj_annual_optimized_usd = optimized_usd * passes_per_year
        proj_annual_savings_usd = savings_usd * passes_per_year
        proj_annual_savings_bps = _q_bps(proj_annual_savings_usd * _BPS / equity)
        proj_annual_savings_pct = _q_bps(proj_annual_savings_usd * _HUNDRED / equity)

        by_style_rows: dict[str, list[ExecutionStyleDecision]] = {s: [] for s in EXECUTION_STYLES}
        by_urgency_rows: dict[str, list[ExecutionStyleDecision]] = {u: [] for u in URGENCY_LEVELS}
        by_symbol_rows: dict[str, list[ExecutionStyleDecision]] = {}
        for d in decisions:
            by_style_rows[d.selected_style].append(d)
            by_urgency_rows[d.urgency].append(d)
            by_symbol_rows.setdefault(d.symbol, []).append(d)

        by_style = {style: _aggregate_bucket(by_style_rows[style]) for style in EXECUTION_STYLES}
        by_urgency = {urg: _aggregate_bucket(by_urgency_rows[urg]) for urg in URGENCY_LEVELS}
        by_symbol = {sym: _aggregate_bucket(by_symbol_rows[sym]) for sym in sorted(by_symbol_rows)}
        style_counts = {style: len(by_style_rows[style]) for style in EXECUTION_STYLES}

        maker_rows = by_style_rows[STYLE_POST_ONLY_MAKER_CHASE]
        maker_order_share = (
            _q_bps(_D(len(maker_rows)) * _HUNDRED / _D(len(decisions))) if decisions else _ZERO
        )
        maker_notional_share = (
            _q_bps(by_style[STYLE_POST_ONLY_MAKER_CHASE]["notional_usd"] * _HUNDRED / total_notional)
            if total_notional > _ZERO
            else _ZERO
        )
        safety_override_count = sum(1 for d in decisions if d.safety_override)
        suppressed_count = len(by_style_rows[STYLE_DEADBAND_SUPPRESS])

        conservation_ok = (
            total_notional == executed_notional + suppressed_notional
            and baseline_usd - optimized_usd == savings_usd
            and proj_annual_baseline_usd - proj_annual_optimized_usd == proj_annual_savings_usd
            and _sum_exact(b["savings_usd"] for b in by_style.values()) == savings_usd
            and _sum_exact(b["baseline_ioc_cost_usd"] for b in by_style.values()) == baseline_usd
            and _sum_exact(b["optimized_cost_usd"] for b in by_style.values()) == optimized_usd
            and _sum_exact(b["savings_usd"] for b in by_urgency.values()) == savings_usd
            and _sum_exact(b["savings_usd"] for b in by_symbol.values()) == savings_usd
        )
        if not conservation_ok:
            raise ExecutionAlphaValidationError("portfolio USD conservation invariant failed")

        return ExecutionSavingsForecast(
            now_ms=valid_now,
            equity_usd=equity,
            passes_per_day=ppd,
            days_per_year=dpy,
            order_count=len(decisions),
            total_notional_usd=total_notional,
            executed_notional_usd=executed_notional,
            suppressed_notional_usd=suppressed_notional,
            baseline_ioc_cost_usd=baseline_usd,
            optimized_cost_usd=optimized_usd,
            net_savings_usd_per_pass=savings_usd,
            baseline_ioc_cost_bps=baseline_bps,
            optimized_cost_bps=optimized_bps,
            net_savings_bps_per_pass_on_notional=savings_bps_on_notional,
            turnover_x_per_pass=turnover_pass,
            daily_turnover_x=daily_turnover,
            annual_turnover_x=annual_turnover,
            projected_daily_savings_usd=proj_daily_savings_usd,
            projected_annual_baseline_cost_usd=proj_annual_baseline_usd,
            projected_annual_optimized_cost_usd=proj_annual_optimized_usd,
            projected_annual_savings_usd=proj_annual_savings_usd,
            projected_annual_savings_bps=proj_annual_savings_bps,
            projected_annual_savings_pct=proj_annual_savings_pct,
            maker_selected_order_share_pct=maker_order_share,
            maker_selected_notional_share_pct=maker_notional_share,
            safety_override_count=safety_override_count,
            suppressed_order_count=suppressed_count,
            usd_conservation_ok=conservation_ok,
            style_counts=style_counts,
            by_style=by_style,
            by_urgency=by_urgency,
            by_symbol=by_symbol,
            decisions=decisions,
        )


def build_sample_stack_core_batch(
    *,
    equity_usd: Decimal | int | str = _D("30000"),
    now_ms: int = DEFAULT_OFFLINE_SAMPLE_NOW_MS,
) -> tuple[OrderExecutionContext, ...]:
    """Build a deterministic 42-order hourly ``stack_core`` rebalance batch (~2.28x/day).

    Order notionals scale linearly with ``equity_usd`` against fixed L2 market
    depths so scaling from ``$30k`` to ``$250k`` realistically reveals where
    orders transition from ``POST_ONLY_MAKER_CHASE`` to ``SPLIT_TWAP_IOC``.
    """
    valid_now = _exact_int(now_ms, "now_ms", minimum=0)
    equity = _decimal(equity_usd, "equity_usd", positive=True, maximum=_D("1000000000"))

    # 42-order sleeve weights summing to 0.095x equity per hourly pass (= 2.28x/day).
    # Tuple fields: (symbol, side, weight_of_equity, urgency, spread_bps, l2_depth_10bps_usd,
    #                vol_1m_bps, book_imbalance, alpha_decay_bps_per_min, max_chase_s, expected_edge_bps)
    specs: tuple[tuple[str, str, str, str, str, str, str, str, str, str, str | None], ...] = (
        # 26 routine rebalances across Hyperliquid majors & alts (core maker-chase savings engine)
        ("BTC", "BUY", "0.0055", URGENCY_ROUTINE_REBALANCE, "1.0", "450000", "5.5", "0.00", "0.5", "45", "18"),
        ("ETH", "SELL", "0.0050", URGENCY_ROUTINE_REBALANCE, "1.2", "350000", "6.0", "-0.05", "0.5", "45", "16"),
        ("SOL", "BUY", "0.0045", URGENCY_ROUTINE_REBALANCE, "1.8", "220000", "7.0", "-0.10", "0.5", "45", "20"),
        ("HYPE", "BUY", "0.0045", URGENCY_ROUTINE_REBALANCE, "2.4", "180000", "7.5", "0.05", "0.5", "45", "22"),
        ("ARB", "SELL", "0.0030", URGENCY_ROUTINE_REBALANCE, "2.6", "90000", "6.5", "0.00", "0.5", "45", "19"),
        ("SUI", "BUY", "0.0030", URGENCY_ROUTINE_REBALANCE, "2.2", "110000", "7.0", "-0.05", "0.5", "45", "18"),
        ("AVAX", "SELL", "0.0028", URGENCY_ROUTINE_REBALANCE, "2.2", "120000", "6.5", "0.05", "0.5", "45", "17"),
        ("DOGE", "BUY", "0.0028", URGENCY_ROUTINE_REBALANCE, "1.8", "160000", "7.0", "0.00", "0.5", "45", "18"),
        ("LINK", "SELL", "0.0025", URGENCY_ROUTINE_REBALANCE, "2.0", "130000", "6.0", "0.05", "0.5", "45", "16"),
        ("OP", "BUY", "0.0025", URGENCY_ROUTINE_REBALANCE, "2.8", "85000", "7.0", "-0.05", "0.5", "45", "20"),
        ("AAVE", "SELL", "0.0025", URGENCY_ROUTINE_REBALANCE, "2.4", "95000", "6.5", "0.00", "0.5", "45", "19"),
        ("UNI", "BUY", "0.0022", URGENCY_ROUTINE_REBALANCE, "2.4", "105000", "6.0", "-0.05", "0.5", "45", "17"),
        ("APT", "SELL", "0.0022", URGENCY_ROUTINE_REBALANCE, "2.6", "80000", "7.0", "0.05", "0.5", "45", "18"),
        ("NEAR", "BUY", "0.0022", URGENCY_ROUTINE_REBALANCE, "2.4", "95000", "6.5", "0.00", "0.5", "45", "17"),
        ("INJ", "SELL", "0.0020", URGENCY_ROUTINE_REBALANCE, "3.0", "75000", "7.5", "0.05", "0.5", "45", "20"),
        ("TIA", "BUY", "0.0020", URGENCY_ROUTINE_REBALANCE, "2.8", "70000", "7.5", "-0.05", "0.5", "45", "19"),
        ("SEI", "SELL", "0.0020", URGENCY_ROUTINE_REBALANCE, "3.0", "65000", "7.0", "0.05", "0.5", "45", "20"),
        ("WIF", "BUY", "0.0020", URGENCY_ROUTINE_REBALANCE, "2.8", "75000", "8.0", "0.00", "0.5", "45", "21"),
        ("PEPE", "SELL", "0.0020", URGENCY_ROUTINE_REBALANCE, "2.0", "140000", "7.5", "0.05", "0.5", "45", "18"),
        ("XRP", "BUY", "0.0025", URGENCY_ROUTINE_REBALANCE, "1.6", "260000", "6.0", "0.00", "0.5", "45", "15"),
        ("ADA", "SELL", "0.0022", URGENCY_ROUTINE_REBALANCE, "1.8", "190000", "6.0", "0.05", "0.5", "45", "16"),
        ("LTC", "BUY", "0.0020", URGENCY_ROUTINE_REBALANCE, "1.8", "150000", "5.5", "-0.05", "0.5", "45", "15"),
        ("BCH", "SELL", "0.0020", URGENCY_ROUTINE_REBALANCE, "2.2", "125000", "6.0", "0.05", "0.5", "45", "16"),
        ("ATOM", "BUY", "0.0018", URGENCY_ROUTINE_REBALANCE, "2.4", "85000", "6.5", "0.00", "0.5", "45", "17"),
        ("FIL", "SELL", "0.0018", URGENCY_ROUTINE_REBALANCE, "2.6", "80000", "6.5", "0.05", "0.5", "45", "18"),
        ("RENDER", "BUY", "0.0018", URGENCY_ROUTINE_REBALANCE, "3.0", "60000", "7.5", "-0.05", "0.5", "45", "20"),
        # 6 alpha entries (mix of fast decay/imbalance -> IOC, calm -> maker, thin-book -> split at $250k scale)
        ("BTC", "BUY", "0.0035", URGENCY_ALPHA_ENTRY, "1.2", "450000", "9.0", "0.75", "18.0", "30", "35"),
        ("SOL", "SELL", "0.0030", URGENCY_ALPHA_ENTRY, "2.0", "220000", "10.0", "-0.80", "20.0", "30", "38"),
        ("ETH", "BUY", "0.0030", URGENCY_ALPHA_ENTRY, "1.8", "350000", "8.5", "0.75", "14.0", "30", "25"),
        ("PENDLE", "BUY", "0.0025", URGENCY_ALPHA_ENTRY, "4.0", "400", "8.0", "0.60", "2.0", "30", "60"),
        ("ENA", "SELL", "0.0025", URGENCY_ALPHA_ENTRY, "4.0", "400", "8.5", "-0.60", "2.0", "30", "60"),
        ("JUP", "BUY", "0.0020", URGENCY_ALPHA_ENTRY, "2.4", "65000", "6.5", "0.00", "0.8", "30", "22"),
        # 4 risk reductions (calm bounded maker or IOC, never suppressed)
        ("HYPE", "SELL", "0.0020", URGENCY_REDUCE_RISK, "2.4", "180000", "6.5", "0.05", "0.5", "15", None),
        ("AVAX", "BUY", "0.0018", URGENCY_REDUCE_RISK, "2.2", "120000", "6.0", "-0.05", "0.5", "15", None),
        ("SUI", "SELL", "0.0015", URGENCY_REDUCE_RISK, "2.2", "110000", "11.0", "-0.80", "5.0", "15", None),
        ("ARB", "BUY", "0.0010", URGENCY_REDUCE_RISK, "2.6", "90000", "6.5", "0.00", "0.5", "15", None),
        # 2 hard safety-override exits (ALWAYS IOC_IMMEDIATE_ESCALATE)
        ("DOGE", "SELL", "0.0012", URGENCY_STOP_LOSS, "2.0", "160000", "18.0", "0.10", "0.5", "30", None),
        ("WIF", "BUY", "0.0010", URGENCY_EMERGENCY_FLATTEN, "3.0", "75000", "22.0", "-0.10", "0.5", "30", None),
        # 4 small/low-edge routine dust rebalances (candidates for DEADBAND_SUPPRESS)
        ("OP", "SELL", "0.0002", URGENCY_ROUTINE_REBALANCE, "2.8", "85000", "6.0", "0.00", "0.5", "45", "1.0"),
        ("TIA", "BUY", "0.0002", URGENCY_ROUTINE_REBALANCE, "2.8", "70000", "6.5", "0.00", "0.5", "45", "1.2"),
        ("SEI", "SELL", "0.0002", URGENCY_ROUTINE_REBALANCE, "3.0", "65000", "6.5", "0.00", "0.5", "45", "1.5"),
        ("ATOM", "BUY", "0.0001", URGENCY_ROUTINE_REBALANCE, "2.4", "85000", "6.0", "0.00", "0.5", "45", "0.8"),
    )
    assert len(specs) == 42

    with localcontext(_CTX):
        batch: list[OrderExecutionContext] = []
        for idx, (sym, side, weight, urg, spread, depth, vol, imb, decay, chase_s, edge) in enumerate(specs, start=1):
            notional = (equity * _D(weight)).quantize(_D("0.01"), rounding=ROUND_HALF_EVEN)
            batch.append(
                OrderExecutionContext(
                    symbol=sym,
                    side=side,
                    notional_usd=notional,
                    urgency=urg,
                    spread_bps=_D(spread),
                    l2_depth_10bps_usd=_D(depth),
                    volatility_1m_bps=_D(vol),
                    book_imbalance=_D(imb),
                    alpha_decay_bps_per_min=_D(decay),
                    max_chase_window_s=_D(chase_s),
                    timestamp_ms=valid_now - 1_000,
                    maker_fee_bps=DEFAULT_MAKER_FEE_BPS,
                    taker_fee_bps=DEFAULT_TAKER_FEE_BPS,
                    expected_edge_bps=None if edge is None else _D(edge),
                    order_id=f"stack-core-hr-{idx:02d}",
                )
            )
        return tuple(batch)


# ---------------------------------------------------------------------------
# Public API 3: Tamper-evident snapshot, verification, causality & CLI
# ---------------------------------------------------------------------------


def _format_decimal(value: Decimal) -> str:
    if not value.is_finite():
        raise ExecutionAlphaValidationError("cannot serialize non-finite decimal")
    if value.is_zero():
        return "0"
    tup = value.as_tuple()
    digits = tup.digits
    end = len(digits)
    while end > 0 and digits[end - 1] == 0:
        end -= 1
    canonical = _D((tup.sign, digits[:end], tup.exponent + len(digits) - end))
    if -50 <= canonical.adjusted() <= 50:
        return format(canonical, "f")
    return str(canonical)


def _json_ready(value: object) -> object:
    if isinstance(value, Decimal):
        return _format_decimal(value)
    if type(value) is str:
        if _contains_secret_literal(value):
            raise ThreePlaneIsolationError("Refused embedded secret literal during serialization")
        return mask_addresses(value)
    if value is None or type(value) in (bool, int):
        return value
    if isinstance(value, TacticEvaluation):
        return {
            "style": value.style,
            "feasible": value.feasible,
            "expected_cost_bps": None if value.expected_cost_bps is None else _format_decimal(value.expected_cost_bps),
            "clip_count": value.clip_count,
            "chase_timeout_s": _format_decimal(value.chase_timeout_s),
            "fill_probability": None if value.fill_probability is None else _format_decimal(value.fill_probability),
            "reason": mask_addresses(value.reason),
        }
    if isinstance(value, ExecutionStyleDecision):
        return {
            "order_id": None if value.order_id is None else mask_addresses(value.order_id),
            "symbol": mask_addresses(value.symbol),
            "side": value.side,
            "urgency": value.urgency,
            "notional_usd": _format_decimal(value.notional_usd),
            "selected_style": value.selected_style,
            "expected_cost_bps": _format_decimal(value.expected_cost_bps),
            "baseline_ioc_cost_bps": _format_decimal(value.baseline_ioc_cost_bps),
            "savings_bps": _format_decimal(value.savings_bps),
            "expected_cost_usd": _format_decimal(value.expected_cost_usd),
            "baseline_ioc_cost_usd": _format_decimal(value.baseline_ioc_cost_usd),
            "savings_usd": _format_decimal(value.savings_usd),
            "recommended_clip_count": value.recommended_clip_count,
            "recommended_chase_timeout_s": _format_decimal(value.recommended_chase_timeout_s),
            "fill_probability": _format_decimal(value.fill_probability),
            "half_spread_bps": _format_decimal(value.half_spread_bps),
            "impact_bps": _format_decimal(value.impact_bps),
            "half_spread_capture_bps": _format_decimal(value.half_spread_capture_bps),
            "adverse_fill_bps": _format_decimal(value.adverse_fill_bps),
            "chase_drift_bps": _format_decimal(value.chase_drift_bps),
            "round_trip_cost_bps": _format_decimal(value.round_trip_cost_bps),
            "tactic_evaluations": {k: _json_ready(v) for k, v in sorted(value.tactic_evaluations.items())},
            "safety_override": value.safety_override,
            "suppression_reason": value.suppression_reason,
            "decision_reason": mask_addresses(value.decision_reason),
            "timestamp_ms": value.timestamp_ms,
            "now_ms": value.now_ms,
        }
    if isinstance(value, Mapping):
        out: dict[str, object] = {}
        for k, v in value.items():
            if type(k) is not str:
                raise ThreePlaneIsolationError("JSON mappings require string keys")
            masked_key = _json_ready(k)
            assert isinstance(masked_key, str)
            if masked_key in out:
                raise ExecutionAlphaValidationError("duplicate key after address masking")
            out[masked_key] = _json_ready(v)
        return out
    if isinstance(value, (list, tuple)):
        return [_json_ready(item) for item in value]
    raise ExecutionAlphaValidationError(f"unsupported value type for canonical JSON: {type(value).__name__}")


def _canonical_json(payload: Mapping[str, object]) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def _sha256_payload(payload: Mapping[str, object]) -> str:
    return hashlib.sha256(_canonical_json(payload).encode("ascii")).hexdigest()


def build_exec_alpha_snapshot(
    orders: Sequence[OrderExecutionContext | Mapping[str, object]],
    *,
    equity_usd: Decimal | int | str,
    now_ms: int,
    passes_per_day: int | None = None,
    days_per_year: int | None = None,
    cfg: OptimizerConfig | None = None,
    metadata: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """Build a canonical, redacted, SHA-256 tamper-evident execution-alpha snapshot."""
    if metadata is not None:
        if not isinstance(metadata, Mapping):
            raise ExecutionAlphaValidationError("metadata must be a mapping when provided")
        _check_isolation(metadata)

    forecast = forecast_execution_savings(
        orders,
        equity_usd=equity_usd,
        now_ms=now_ms,
        passes_per_day=passes_per_day,
        days_per_year=days_per_year,
        cfg=cfg,
    )

    body: dict[str, object] = {
        **_SNAPSHOT_FLAGS,
        "now_ms": forecast.now_ms,
        "equity_usd": forecast.equity_usd,
        "passes_per_day": forecast.passes_per_day,
        "days_per_year": forecast.days_per_year,
        "summary": {
            "order_count": forecast.order_count,
            "total_notional_usd": forecast.total_notional_usd,
            "executed_notional_usd": forecast.executed_notional_usd,
            "suppressed_notional_usd": forecast.suppressed_notional_usd,
            "baseline_ioc_cost_usd": forecast.baseline_ioc_cost_usd,
            "optimized_cost_usd": forecast.optimized_cost_usd,
            "net_savings_usd_per_pass": forecast.net_savings_usd_per_pass,
            "baseline_ioc_cost_bps": forecast.baseline_ioc_cost_bps,
            "optimized_cost_bps": forecast.optimized_cost_bps,
            "net_savings_bps_per_pass_on_notional": forecast.net_savings_bps_per_pass_on_notional,
            "turnover_x_per_pass": forecast.turnover_x_per_pass,
            "daily_turnover_x": forecast.daily_turnover_x,
            "annual_turnover_x": forecast.annual_turnover_x,
            "projected_daily_savings_usd": forecast.projected_daily_savings_usd,
            "projected_annual_baseline_cost_usd": forecast.projected_annual_baseline_cost_usd,
            "projected_annual_optimized_cost_usd": forecast.projected_annual_optimized_cost_usd,
            "projected_annual_savings_usd": forecast.projected_annual_savings_usd,
            "projected_annual_savings_bps": forecast.projected_annual_savings_bps,
            "projected_annual_savings_pct": forecast.projected_annual_savings_pct,
            "maker_selected_order_share_pct": forecast.maker_selected_order_share_pct,
            "maker_selected_notional_share_pct": forecast.maker_selected_notional_share_pct,
            "safety_override_count": forecast.safety_override_count,
            "suppressed_order_count": forecast.suppressed_order_count,
            "usd_conservation_ok": forecast.usd_conservation_ok,
        },
        "style_counts": dict(forecast.style_counts),
        "by_style": {k: dict(v) for k, v in forecast.by_style.items()},
        "by_urgency": {k: dict(v) for k, v in forecast.by_urgency.items()},
        "by_symbol": {k: dict(v) for k, v in forecast.by_symbol.items()},
        "decisions": list(forecast.decisions),
    }
    if metadata is not None:
        body["metadata"] = metadata

    ready = _json_ready(body)
    assert isinstance(ready, dict)
    digest = _sha256_payload(ready)
    return {**ready, "snapshot_sha256": digest}


def _has_disallowed_snapshot_content(value: object) -> bool:
    """Detect floats, unmasked 0x addresses, secret literals, or forbidden keys."""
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
        obj_id = id(item)
        if obj_id in seen:
            continue
        seen.add(obj_id)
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


def verify_exec_alpha_snapshot(snapshot: object) -> bool:
    """Verify schema, paper-only flags, redaction, USD conservation, and SHA-256."""
    if not isinstance(snapshot, Mapping):
        return False
    if not _SNAPSHOT_REQUIRED_KEYS <= set(snapshot.keys()):
        return False
    for flag_key, expected in _SNAPSHOT_FLAGS.items():
        actual = snapshot.get(flag_key)
        if type(actual) is not type(expected) or actual != expected:
            return False

    stamp = snapshot.get("snapshot_sha256")
    if type(stamp) is not str or not _SHA256_RE.fullmatch(stamp):
        return False

    try:
        _exact_int(snapshot["now_ms"], "now_ms", minimum=0)
        _exact_int(snapshot["passes_per_day"], "passes_per_day", minimum=1, maximum=86_400)
        _exact_int(snapshot["days_per_year"], "days_per_year", minimum=1, maximum=366)
        _decimal(snapshot["equity_usd"], "equity_usd", positive=True)

        summary = snapshot["summary"]
        decisions = snapshot["decisions"]
        if (
            not isinstance(summary, Mapping)
            or not isinstance(decisions, list)
            or not isinstance(snapshot["style_counts"], Mapping)
            or not isinstance(snapshot["by_style"], Mapping)
            or not isinstance(snapshot["by_urgency"], Mapping)
            or not isinstance(snapshot["by_symbol"], Mapping)
        ):
            return False
        if summary.get("usd_conservation_ok") is not True:
            return False
        if type(summary.get("order_count")) is not int or summary["order_count"] != len(decisions):
            return False

        body = {k: v for k, v in snapshot.items() if k != "snapshot_sha256"}
        if _has_disallowed_snapshot_content(body):
            return False

        # Independently verify USD conservation directly from serialized decimal strings.
        with localcontext(_CTX):
            base_usd = _decimal(summary.get("baseline_ioc_cost_usd"), "baseline_ioc_cost_usd")
            opt_usd = _decimal(summary.get("optimized_cost_usd"), "optimized_cost_usd")
            sav_usd = _decimal(summary.get("net_savings_usd_per_pass"), "net_savings_usd_per_pass")
            if base_usd - opt_usd != sav_usd:
                return False
            ann_base = _decimal(summary.get("projected_annual_baseline_cost_usd"), "projected_annual_baseline_cost_usd")
            ann_opt = _decimal(summary.get("projected_annual_optimized_cost_usd"), "projected_annual_optimized_cost_usd")
            ann_sav = _decimal(summary.get("projected_annual_savings_usd"), "projected_annual_savings_usd")
            if ann_base - ann_opt != ann_sav:
                return False
            dec_base = _sum_exact(_decimal(d.get("baseline_ioc_cost_usd"), "d.baseline") for d in decisions)
            dec_opt = _sum_exact(_decimal(d.get("expected_cost_usd"), "d.expected") for d in decisions)
            dec_sav = _sum_exact(_decimal(d.get("savings_usd"), "d.savings") for d in decisions)
            if dec_base != base_usd or dec_opt != opt_usd or dec_sav != sav_usd:
                return False

        expected_digest = _sha256_payload(body)
        return hmac.compare_digest(stamp, expected_digest)
    except (ExecutionAlphaValidationError, ThreePlaneIsolationError, KeyError, TypeError, ValueError, RecursionError, AttributeError):
        return False


def exec_alpha_digest_series(
    frames: Sequence[Mapping[str, object]],
    *,
    cfg: OptimizerConfig | None = None,
) -> list[int]:
    """Return one deterministic integer SHA-256 digest per frame for ``prove_causality``.

    Frames are evaluated strictly causally in sequence with a nondecreasing
    ``now_ms`` watermark. Invalid, stale, future-dated, or non-monotonic frames
    emit a deterministic fail-closed sentinel digest without altering any prior
    frame digest. Three-plane isolation violations always raise immediately.
    """
    config = _validate_config(cfg)
    _check_isolation(frames)
    invalid_digest = int(_sha256_payload({"schema": SCHEMA, "status": "INVALID_REPLAY_FRAME"}), 16)
    digests: list[int] = []
    watermark = -1
    for raw in frames:
        if not isinstance(raw, Mapping):
            digests.append(invalid_digest)
            continue
        asof = raw.get("now_ms")
        if type(asof) is not int or asof < max(0, watermark) or asof > _MAX_EPOCH_MS:
            digests.append(invalid_digest)
            continue
        try:
            snapshot = build_exec_alpha_snapshot(
                raw["orders"],
                equity_usd=raw["equity_usd"],
                now_ms=asof,
                passes_per_day=raw.get("passes_per_day"),
                days_per_year=raw.get("days_per_year"),
                cfg=config,
                metadata=raw.get("metadata"),
            )
            watermark = asof
            digests.append(int(str(snapshot["snapshot_sha256"]), 16))
        except ThreePlaneIsolationError:
            raise
        except (ExecutionAlphaValidationError, KeyError, TypeError, ValueError, DecimalException):
            digests.append(invalid_digest)
    return digests


def _write_atomic(path: Path, payload: bytes) -> None:
    """Atomically write bytes via temp file + flush + fsync + os.replace."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as stream:
            tmp_path = Path(stream.name)
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_path, target)
        tmp_path = None
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m apex.execution_alpha_optimizer",
        description="Generate an offline tamper-evident execution-alpha optimizer snapshot.",
    )
    parser.add_argument(
        "--offline-sample",
        action="store_true",
        required=True,
        help="Run the deterministic 42-order stack_core offline sample pass.",
    )
    parser.add_argument(
        "--out",
        type=Path,
        required=True,
        help="Destination path for atomic JSON snapshot write.",
    )
    parser.add_argument(
        "--equity-usd",
        default="30000",
        help="Reference funded-account equity in USD (exact decimal string, default 30000).",
    )
    parser.add_argument(
        "--now-ms",
        type=int,
        default=DEFAULT_OFFLINE_SAMPLE_NOW_MS,
        help="Explicit UTC epoch millisecond watermark for offline evaluation.",
    )
    args = parser.parse_args(argv)

    equity = _decimal(args.equity_usd, "equity_usd", positive=True, maximum=_D("1000000000"))
    now_ms = _exact_int(args.now_ms, "now_ms", minimum=0)
    orders = build_sample_stack_core_batch(equity_usd=equity, now_ms=now_ms)
    snapshot = build_exec_alpha_snapshot(
        orders,
        equity_usd=equity,
        now_ms=now_ms,
        metadata={"sample_profile": "stack_core_42_order_hourly_pass"},
    )
    if not verify_exec_alpha_snapshot(snapshot):
        raise RuntimeError("self-verification of execution alpha snapshot failed")
    encoded = (json.dumps(snapshot, sort_keys=True, indent=2, ensure_ascii=True, allow_nan=False) + "\n").encode("ascii")
    _write_atomic(args.out, encoded)
    return 0


# ---------------------------------------------------------------------------
# Wave 30-C opt-in Execution-Alpha Cost Gate hook (exact Decimal, zero float literals)
# ---------------------------------------------------------------------------

_VALID_MESH_ACTION_MODES: frozenset[str] = frozenset({"NORMAL", "REDUCE_ONLY", "HALT", "FLATTEN"})


def evaluate_alpha_cost_gate(
    order: OrderExecutionContext | Mapping[str, object],
    *,
    now_ms: int,
    expected_alpha_bps: Decimal | int | str,
    alpha_half_life_s: Decimal | int | str | None = None,
    min_net_alpha_bps: Decimal | int | str = _ZERO,
    safety_buffer_bps: Decimal | int | str = _ZERO,
    reduce_only: bool = False,
    action_mode: str = "NORMAL",
    cfg: OptimizerConfig | None = None,
) -> dict[str, object]:
    """Opt-in Wave 30-C cost gate: net expected alpha against predicted shortfall & half-life decay.

    Rejects negative-net-of-cost opening/rebalancing trades before they bleed fees.
    Hard safety invariant: ``reduce_only``, ``REDUCE_RISK``, ``STOP_LOSS``, ``EMERGENCY_FLATTEN``,
    and ``FLATTEN`` exits are NEVER rejected by the cost gate.
    """
    if type(reduce_only) is not bool:
        raise ExecutionAlphaValidationError("reduce_only must be an exact bool")
    if type(action_mode) is not str or action_mode not in _VALID_MESH_ACTION_MODES:
        raise ExecutionAlphaValidationError(f"action_mode must be one of {sorted(_VALID_MESH_ACTION_MODES)}")

    valid_now = _exact_int(now_ms, "now_ms", minimum=0)
    config = _validate_config(cfg)
    exp_alpha = _decimal(expected_alpha_bps, "expected_alpha_bps", minimum=_D("-10000"), maximum=_D("100000"))
    half_life = (
        None
        if alpha_half_life_s is None
        else _decimal(alpha_half_life_s, "alpha_half_life_s", positive=True, maximum=_D("8640000"))
    )
    min_net = _decimal(min_net_alpha_bps, "min_net_alpha_bps", nonnegative=True, maximum=_D("10000"))
    buffer_bps = _decimal(safety_buffer_bps, "safety_buffer_bps", nonnegative=True, maximum=_D("10000"))

    ctx = _coerce_context(order, now_ms=valid_now, cfg=config)
    # In FLATTEN mode, upgrade urgency to EMERGENCY_FLATTEN so exits always escalate to immediate IOC.
    eff_ctx = (
        OrderExecutionContext(
            symbol=ctx.symbol,
            side=ctx.side,
            notional_usd=ctx.notional_usd,
            urgency=URGENCY_EMERGENCY_FLATTEN,
            spread_bps=ctx.spread_bps,
            l2_depth_10bps_usd=ctx.l2_depth_10bps_usd,
            volatility_1m_bps=ctx.volatility_1m_bps,
            book_imbalance=ctx.book_imbalance,
            alpha_decay_bps_per_min=ctx.alpha_decay_bps_per_min,
            max_chase_window_s=ctx.max_chase_window_s,
            timestamp_ms=ctx.timestamp_ms,
            maker_fee_bps=ctx.maker_fee_bps,
            taker_fee_bps=ctx.taker_fee_bps,
            expected_edge_bps=ctx.expected_edge_bps,
            order_id=ctx.order_id,
        )
        if action_mode == "FLATTEN"
        else ctx
    )
    decision = select_execution_style(eff_ctx, now_ms=valid_now, cfg=config)

    with localcontext(_CTX):
        if decision.selected_style == STYLE_DEADBAND_SUPPRESS:
            # Report the best feasible active tactic cost honestly rather than 0 when deadband fired.
            active_costs = [
                ev.expected_cost_bps
                for st, ev in decision.tactic_evaluations.items()
                if st != STYLE_DEADBAND_SUPPRESS and ev.feasible and ev.expected_cost_bps is not None
            ]
            one_way_shortfall = min(active_costs) if active_costs else decision.baseline_ioc_cost_bps
            rt_shortfall = max(_ZERO, _TWO * one_way_shortfall)
            wait_s = _ZERO
        else:
            one_way_shortfall = decision.expected_cost_bps
            rt_shortfall = decision.round_trip_cost_bps
            if decision.selected_style == STYLE_POST_ONLY_MAKER_CHASE:
                wait_s = decision.recommended_chase_timeout_s
            elif decision.selected_style == STYLE_SPLIT_TWAP_IOC and decision.recommended_clip_count > 1:
                wait_s = (_D(decision.recommended_clip_count - 1) * config.split_interval_s) / _TWO
            else:
                wait_s = _ZERO

        if half_life is not None and wait_s > _ZERO and exp_alpha > _ZERO:
            ln_two = _TWO.ln()
            retention = (-(ln_two * wait_s) / half_life).exp()
            half_life_decay = _q_bps(exp_alpha * (_ONE - retention))
        else:
            half_life_decay = _ZERO

        effective_cost_bps = _q_bps(rt_shortfall + half_life_decay + buffer_bps)
        net_alpha_bps = _q_bps(exp_alpha - effective_cost_bps)
        is_risk_reduction = reduce_only or (eff_ctx.urgency in RISK_REDUCING_URGENCIES) or (action_mode == "FLATTEN")

        if is_risk_reduction:
            approved = True
            gate_status = "BYPASSED_RISK_REDUCTION"
            rejection_reason: str | None = None
            reduce_only_exempt = True
        elif action_mode in ("HALT", "REDUCE_ONLY"):
            approved = False
            gate_status = f"BLOCKED_{action_mode}"
            rejection_reason = f"NEW_RISK_BLOCKED_IN_{action_mode}"
            reduce_only_exempt = False
        elif decision.selected_style == STYLE_DEADBAND_SUPPRESS:
            approved = False
            gate_status = "REJECTED_EXECUTION_DEADBAND"
            rejection_reason = decision.suppression_reason or "DEADBAND_SUPPRESS"
            reduce_only_exempt = False
        elif net_alpha_bps <= min_net:
            approved = False
            gate_status = "REJECTED_NEGATIVE_NET_ALPHA"
            rejection_reason = "NET_ALPHA_BELOW_COST_HURDLE"
            reduce_only_exempt = False
        else:
            approved = True
            gate_status = "APPROVED_POSITIVE_NET_ALPHA"
            rejection_reason = None
            reduce_only_exempt = False

        fee_bleed_avoided_usd = (
            _ZERO if approved else (eff_ctx.notional_usd * one_way_shortfall).scaleb(-4)
        )
        expected_alpha_usd = (eff_ctx.notional_usd * exp_alpha).scaleb(-4)
        effective_cost_usd = (eff_ctx.notional_usd * effective_cost_bps).scaleb(-4)
        net_alpha_usd = (eff_ctx.notional_usd * net_alpha_bps).scaleb(-4)

        return {
            "symbol": decision.symbol,
            "side": decision.side,
            "urgency": decision.urgency,
            "notional_usd": decision.notional_usd,
            "approved": approved,
            "gate_status": gate_status,
            "rejection_reason": rejection_reason,
            "reduce_only_exempt": reduce_only_exempt,
            "safety_override": decision.safety_override,
            "selected_style": decision.selected_style,
            "recommended_clip_count": decision.recommended_clip_count,
            "recommended_chase_timeout_s": decision.recommended_chase_timeout_s,
            "fill_probability": decision.fill_probability,
            "expected_alpha_bps": _q_bps(exp_alpha),
            "predicted_shortfall_bps": _q_bps(one_way_shortfall),
            "round_trip_shortfall_bps": _q_bps(rt_shortfall),
            "half_life_decay_bps": half_life_decay,
            "safety_buffer_bps": _q_bps(buffer_bps),
            "effective_cost_bps": effective_cost_bps,
            "net_alpha_bps": net_alpha_bps,
            "savings_vs_ioc_bps": decision.savings_bps,
            "expected_alpha_usd": expected_alpha_usd,
            "effective_cost_usd": effective_cost_usd,
            "net_alpha_usd": net_alpha_usd,
            "fee_bleed_avoided_usd": fee_bleed_avoided_usd,
            "decision": decision,
        }


if __name__ == "__main__":
    raise SystemExit(main())
