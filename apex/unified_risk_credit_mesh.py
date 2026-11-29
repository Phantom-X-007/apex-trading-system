"""Wave 30-A: Unified Risk x Counterparty-Credit x Margin-Tier x Factor-Hedge x Venue-SLA x Surveillance Mesh.

Pure Lane A offline / paper-shadow institutional defense intelligence mesh cross-correlating
APEX's 6 defense pillars into a single synchronized, fail-closed, exact-``Decimal`` decision:
  1. Portfolio Risk (`apex.fund.portfolio_risk_engine`): VaR, ES/CVaR, drawdown velocity, crisis stress loss.
  2. Counterparty Credit (`apex.counterparty_credit_engine`): exchange solvency, PoR reserve coverage,
     withdrawal latency/halts, contagion stress, and unconditional Drift hard-block (`DRIFT_HARD_BLOCKED`).
  3. Margin Tier (`apex.margin_tier_engine`): tier-cliff liquidation proximity, leverage haircut,
     OI utilization, cascade bad-debt/ADL stress, and collateral haircuts.
  4. Factor Hedge (`apex.factor_hedge_engine`): unintended BTC/ETH/alt/equity beta drift, variance share,
     and quarantine-aware dry-run `required_factor_hedge` routing.
  5. Venue SLA (`apex.venue_sla_engine`): API reject/error rates, p99 latency spikes, websocket drops,
     sequence gaps, rate-limit saturation, and failover/circuit-breaker states.
  6. Compliance Surveillance (`apex.compliance_surveillance`): wash-trade, spoofing/layering,
     marking-the-close, Three-Plane Isolation, O4 manipulation radar (`APEX_SELF_DEFENCE_NO_HOLD`),
     self-trade prevention, and Hard Line 1 enforcement (`PROHIBITS_PRICE_PUSHING = True`).

Hard Constitutional & Security Invariants
-----------------------------------------
- ``PAPER_SHADOW_ONLY = True``, ``LIVE_ORDER_CAPABLE = False``, ``THREE_PLANE_ISOLATED = True``,
  ``PROHIBITS_PRICE_PUSHING = True``. Zero ``apex.live`` imports, zero network I/O, zero wall-clock
  reads (callers pass explicit UTC ``now_ms``), zero order submission, zero key/signing access.
- Exact ``decimal.Decimal`` arithmetic (50-digit context); raw Python ``float``, ``bool`` in numeric
  fields, ``NaN``, ``sNaN``, ``Inf``, ``-Inf``, stale telemetry, future timestamps, and missing
  critical inputs fail closed defensively.
- Risk reductions (``reduce_only=True``, ``REDUCE_ONLY``, ``HALT``, ``FLATTEN``, ``CLOSE``,
  ``EMERGENCY_FLATTEN``, ``DELEVERAGE``) are NEVER blocked under any DEFCON level, venue quarantine,
  O4 alert, Drift hard-block, or fail-closed state.
- Drift (``drift``, ``drift_v2``, program ``dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH``) is
  unconditionally hard-blocked and quarantined (``drift_executable_allowed = False``) for new risk.
- Strict viewer-safe JSON output (``schema = "apex.unified_risk_credit_mesh.v1"``): forbidden
  secret/PII/customer keys are refused without echoing values, ``0x`` EVM addresses are masked,
  and canonical SHA-256 sealing is verified via ``hmac.compare_digest``.
- Mandatory causal lookahead-shuffling proof (``prove_risk_mesh_causality`` with ``prefix_sha256``).
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import hmac
import json
import random
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, fields, is_dataclass, replace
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
from typing import Any

from apex.compliance_surveillance import (
    APEX_SELF_DEFENCE_NO_HOLD,
    SCHEMA as COMPLIANCE_SCHEMA,
    evaluate_mesh_surveillance_overlay,
    verify_compliance_snapshot,
)
from apex.counterparty_credit_engine import (
    DEFAULT_MAX_AGE_MS as CREDIT_DEFAULT_MAX_AGE_MS,
    DRIFT_PROGRAM_ID,
    SCHEMA as COUNTERPARTY_CREDIT_SCHEMA,
    CounterpartyTelemetry,
    is_drift_venue,
    screen_counterparty_credit_for_mesh,
    verify_counterparty_credit_snapshot,
)
from apex.factor_hedge_engine import (
    SCHEMA as FACTOR_HEDGE_SCHEMA,
    extract_factor_hedge_mesh_signal,
    verify_factor_hedge_snapshot,
)
from apex.fund.portfolio_risk_engine import (
    SCHEMA as PORTFOLIO_RISK_SCHEMA,
    extract_portfolio_risk_mesh_signal,
    verify_snapshot_sha256 as verify_portfolio_risk_snapshot,
)
from apex.margin_tier_engine import (
    SCHEMA as MARGIN_TIER_SCHEMA,
    extract_margin_tier_mesh_signal,
    verify_margin_tier_snapshot,
)
from apex.venue_sla_engine import (
    CIRCUIT_OPEN as SLA_CIRCUIT_OPEN,
    DEGRADED as SLA_DEGRADED,
    PRIMARY as SLA_PRIMARY,
    REDUCE_ONLY as SLA_REDUCE_ONLY,
    SCHEMA as VENUE_SLA_SCHEMA,
    VenueProbeSample,
    VenueSLAConfig,
    compute_failover_plan,
    evaluate_venue_sla,
    extract_venue_sla_mesh_signal,
    verify_venue_sla_snapshot,
)

# ---------------------------------------------------------------------------
# Module-level constitutional safety & schema constants
# ---------------------------------------------------------------------------

PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
THREE_PLANE_ISOLATED: bool = True
PROHIBITS_PRICE_PUSHING: bool = True
SCHEMA: str = "apex.unified_risk_credit_mesh.v1"

DEFCON_5_NOMINAL: str = "DEFCON_5_NOMINAL"
DEFCON_4_GUARDED: str = "DEFCON_4_GUARDED"
DEFCON_3_ELEVATED: str = "DEFCON_3_ELEVATED"
DEFCON_2_SEVERE: str = "DEFCON_2_SEVERE"
DEFCON_1_LOCKDOWN: str = "DEFCON_1_LOCKDOWN"

DEFCON_LEVELS: tuple[str, ...] = (
    DEFCON_5_NOMINAL,
    DEFCON_4_GUARDED,
    DEFCON_3_ELEVATED,
    DEFCON_2_SEVERE,
    DEFCON_1_LOCKDOWN,
)
DEFCON_RANK: Mapping[str, int] = {
    DEFCON_5_NOMINAL: 5,
    DEFCON_4_GUARDED: 4,
    DEFCON_3_ELEVATED: 3,
    DEFCON_2_SEVERE: 2,
    DEFCON_1_LOCKDOWN: 1,
}
_RANK_TO_DEFCON: Mapping[int, str] = {rank: level for level, rank in DEFCON_RANK.items()}

_D = Decimal
_ZERO = _D("0")
_ONE = _D("1")
_HUNDRED = _D("100")
_Q4 = _D("0.0001")
_Q2 = _D("0.01")

DEFCON_BASE_CAP_MULTIPLIER: Mapping[str, Decimal] = {
    DEFCON_5_NOMINAL: _D("1.0000"),
    DEFCON_4_GUARDED: _D("0.7500"),
    DEFCON_3_ELEVATED: _D("0.5000"),
    DEFCON_2_SEVERE: _D("0.2500"),
    DEFCON_1_LOCKDOWN: _D("0.0000"),
}

RISK_REDUCTION_ACTIONS: frozenset[str] = frozenset({
    "REDUCE_ONLY",
    "HALT",
    "FLATTEN",
    "CLOSE",
    "EMERGENCY_FLATTEN",
    "DELEVERAGE",
})
RISK_ADDITION_ACTIONS: frozenset[str] = frozenset({
    "OPEN_RISK",
    "ADD_RISK",
    "REBALANCE",
    "DEPLOY_CAPITAL",
    "FACTOR_HEDGE",
})

SAMPLE_NOW_MS: int = 1_795_996_800_000  # 2026-11-30T00:00:00Z
_MAX_EPOCH_MS: int = 253_402_300_799_999
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)

_CTX = Context(
    prec=50,
    rounding=ROUND_HALF_EVEN,
    Emax=999_999,
    Emin=-999_999,
    traps=[InvalidOperation, DivisionByZero, Overflow],
)

_ADDRESS_RE = re.compile(r"0x[0-9a-fA-F]{40}")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_URL_RE = re.compile(r"(?:https?|wss?)://", re.IGNORECASE)
_PRIVATE_PATH_RE = re.compile(r"(?:^[A-Za-z]:\\|^/(?:Users|home|root|etc)/)", re.IGNORECASE)
_DRIFT_TOKEN_RE = re.compile(
    r"(?<![a-z0-9])drift(?:[_-]?(?:v[0-9]+|perp|protocol|dex|solana))?(?![a-z0-9])",
    re.IGNORECASE,
)

_FORBIDDEN_EXACT_KEYS: frozenset[str] = frozenset({
    "secret", "seed", "mnemonic", "passphrase", "password", "passwd", "pwd", "token",
    "cookie", "authorization", "auth", "credential", "credentials", "apikey", "apisecret",
    "privatekey", "privkey", "signingkey", "secretkey", "xprv", "wif", "nsec", "keystore",
    "email", "phone", "ssn", "pii", "ipaddress", "dob", "dateofbirth", "fullname",
    "firstname", "lastname", "customerid", "customeremail", "customerwallet", "customerorders",
    "raworders", "clientorders", "userid", "sessiontoken", "accesstoken", "refreshtoken",
})
_FORBIDDEN_KEY_SUBSTRINGS: tuple[str, ...] = (
    "privatekey", "privkey", "signingkey", "secretkey", "apisecret", "apikey", "mnemonic",
    "seedphrase", "recoveryphrase", "walletseed", "passphrase", "password", "accesstoken",
    "refreshtoken", "sessiontoken", "credential", "keystore", "xprv", "customeremail",
    "customerwallet", "customerorder", "customername", "customerphone", "personallyidentifiable",
)

_HARD_LINE_1_CODES: frozenset[str] = frozenset({
    "PRICE_PUSHING",
    "ORACLE_MANIPULATION",
    "WASH_VOLUME_ATTEMPT",
    "SPOOFING_ATTEMPT",
    "BUNDLED_LAUNCH_DECEPTION",
    "HARD_LINE_1_BREACH",
})

_SNAPSHOT_TOP_KEYS: frozenset[str] = frozenset({
    "schema",
    "paper_shadow_only",
    "live_order_capable",
    "execution_mode",
    "three_plane_isolated",
    "prohibits_price_pushing",
    "now_ms",
    "as_of_utc",
    "mesh_defcon",
    "global_gross_cap_multiplier",
    "effective_leverage_haircut",
    "quarantined_venues",
    "venue_quarantine_reasons",
    "reduce_only_venues",
    "o4_attacked_symbols",
    "drift_hard_blocked_venues",
    "drift_executable_allowed",
    "required_factor_hedge",
    "cross_pillar_triggers",
    "fail_closed_pillars",
    "risk_reduction_immunity",
    "pillars",
    "summary",
    "snapshot_sha256",
})


# ---------------------------------------------------------------------------
# Fail-closed exceptions
# ---------------------------------------------------------------------------


class RiskMeshValidationError(ValueError):
    """Fail-closed validation error carrying a deterministic machine-readable code."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"[{code}] {message}")


class RiskMeshPrivacyError(ValueError):
    """Raised immediately (without echoing values) when secret/PII/customer fields enter the mesh."""


class RiskMeshLiveBlockedError(PermissionError):
    """Raised when live execution is requested against this strictly PAPER_SHADOW_ONLY mesh."""


# ---------------------------------------------------------------------------
# Configuration & Typed Pillar Inputs
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RiskMeshConfig:
    """Exact-Decimal thresholds & freshness windows for all 6 defense pillars."""

    # Freshness windows (ms)
    max_portfolio_age_ms: int = 3_600_000
    max_credit_age_ms: int = CREDIT_DEFAULT_MAX_AGE_MS
    max_margin_age_ms: int = 60_000
    max_factor_age_ms: int = 3_600_000
    max_sla_age_ms: int = 15_000
    max_surveillance_age_ms: int = 3_600_000

    # Pillar 1: Portfolio Risk
    var99_guarded_pct: Decimal = _D("2.50")
    var99_elevated_pct: Decimal = _D("4.00")
    var99_severe_pct: Decimal = _D("6.00")
    var99_lockdown_pct: Decimal = _D("10.00")
    es99_guarded_pct: Decimal = _D("3.00")
    es99_elevated_pct: Decimal = _D("5.00")
    es99_severe_pct: Decimal = _D("8.00")
    es99_lockdown_pct: Decimal = _D("12.00")
    dd_vel_guarded_pct: Decimal = _D("1.50")
    dd_vel_elevated_pct: Decimal = _D("3.00")
    dd_vel_severe_pct: Decimal = _D("5.00")
    dd_vel_lockdown_pct: Decimal = _D("8.00")
    stress_guarded_pct: Decimal = _D("10.00")
    stress_elevated_pct: Decimal = _D("20.00")
    stress_severe_pct: Decimal = _D("35.00")
    stress_lockdown_pct: Decimal = _D("50.00")

    # Pillar 2: Counterparty Credit
    min_por_coverage_ratio: Decimal = _D("1.00")
    withdrawal_latency_warn_min: Decimal = _D("30")
    withdrawal_latency_quarantine_min: Decimal = _D("120")
    outflow_24h_elevated_pct: Decimal = _D("10")
    outflow_24h_critical_pct: Decimal = _D("25")

    # Pillar 3: Margin Tier
    cliff_distance_elevated_pct: Decimal = _D("25")
    cliff_distance_severe_pct: Decimal = _D("10")
    cliff_distance_lockdown_pct: Decimal = _D("3")
    margin_buffer_elevated_pct: Decimal = _D("30")
    margin_buffer_severe_pct: Decimal = _D("15")
    margin_buffer_lockdown_pct: Decimal = _D("5")

    # Pillar 4: Factor Hedge
    max_abs_beta_nominal: Decimal = _D("0.25")
    max_abs_beta_elevated: Decimal = _D("0.40")
    max_abs_beta_severe: Decimal = _D("0.65")
    max_abs_beta_lockdown: Decimal = _D("1.00")
    max_factor_var_share_pct: Decimal = _D("75")

    # Pillar 5: Venue SLA
    reject_rate_degraded_pct: Decimal = _D("2.0")
    reject_rate_reduce_pct: Decimal = _D("5.0")
    reject_rate_quarantine_pct: Decimal = _D("10.0")
    p99_latency_degraded_ms: Decimal = _D("1000")
    p99_latency_reduce_ms: Decimal = _D("2500")
    p99_latency_quarantine_ms: Decimal = _D("5000")
    ws_uptime_degraded_pct: Decimal = _D("98")
    ws_uptime_quarantine_pct: Decimal = _D("80")

    # Cross-pillar amplification
    cross_pillar_discount: Decimal = _D("0.80")
    compound_severe_escalation: bool = True
    credit_sla_trap_quarantine: bool = True


DEFAULT_CONFIG = RiskMeshConfig()


@dataclass(frozen=True)
class PortfolioRiskInput:
    """Normalized Pillar 1 telemetry input."""

    timestamp_ms: int
    var_95_pct: Decimal
    var_99_pct: Decimal
    es_99_pct: Decimal
    dd_velocity_pct_per_day: Decimal
    stress_loss_pct: Decimal
    survived_crises_count: int = 7
    crises_total: int = 7
    risk_grade: str = "A"
    liquidation_vulnerable_venues: tuple[str, ...] = ()
    total_equity_usd: Decimal = _D("1000000")


@dataclass(frozen=True)
class CounterpartyVenueCreditRow:
    """Normalized single-venue Pillar 2 credit input."""

    venue: str
    custody_type: str
    nav_exposure_usd: Decimal
    por_coverage_ratio: Decimal
    clean_reserve_pct: Decimal
    outflow_24h_pct: Decimal
    withdrawal_latency_min: Decimal
    withdrawals_halted: bool
    timestamp_ms: int
    credit_score: Decimal | None = None
    credit_rating: str | None = None
    outflow_7d_pct: Decimal = _ZERO
    insurance_to_oi_pct: Decimal = _D("5")
    audit_age_days: Decimal = _ZERO
    program_id: str | None = None


@dataclass(frozen=True)
class CounterpartyCreditInput:
    """Normalized Pillar 2 telemetry input."""

    timestamp_ms: int
    total_fund_nav_usd: Decimal
    counterparties: tuple[CounterpartyVenueCreditRow | CounterpartyTelemetry | Mapping[str, Any], ...]
    contagion_solvency_grade: str | None = None


@dataclass(frozen=True)
class MarginTierInput:
    """Normalized Pillar 3 telemetry input."""

    timestamp_ms: int
    symbol: str
    venue: str
    position_notional_usd: Decimal
    max_single_position_usd: Decimal
    tier_cliff_distance_pct: Decimal
    margin_buffer_pct: Decimal
    leverage_utilization_pct: Decimal = _ZERO
    oi_utilization: Decimal = _ZERO
    worst_survival_grade: str = "SAFE"
    adl_triggered: bool = False
    zero_weight_collateral_count: int = 0
    collateral_depeg_watch_count: int = 0


@dataclass(frozen=True)
class FactorHedgeInput:
    """Normalized Pillar 4 telemetry input."""

    timestamp_ms: int
    gross_notional_usd: Decimal
    factor_exposures: Mapping[str, Decimal]
    factor_variance_share_pct: Decimal = _ZERO
    factor_bounds_met: bool = True
    hedge_trades: tuple[Mapping[str, Any], ...] = ()
    available_hedge_venues: tuple[str, ...] = ("hyperliquid", "binance")


@dataclass(frozen=True)
class VenueSLARow:
    """Normalized single-venue Pillar 5 SLA input."""

    venue: str
    timestamp_ms: int
    state: str = SLA_PRIMARY
    score: Decimal = _D("95")
    reject_rate_pct: Decimal = _ZERO
    rest_rtt_p99_ms: Decimal = _D("120")
    ws_rtt_p99_ms: Decimal = _D("80")
    order_ack_p99_ms: Decimal = _D("150")
    ws_uptime_pct: Decimal = _D("100")
    ws_connected: bool = True
    total_seq_gaps: int = 0
    rate_limit_used_pct: Decimal = _D("20")
    critical_faults: tuple[str, ...] = ()
    reduce_only_faults: tuple[str, ...] = ()
    degradation_faults: tuple[str, ...] = ()


@dataclass(frozen=True)
class VenueSLAInput:
    """Normalized Pillar 5 telemetry input."""

    timestamp_ms: int
    venues: tuple[VenueSLARow | Mapping[str, Any], ...]
    global_routing_halt: bool = False


@dataclass(frozen=True)
class SurveillanceInput:
    """Normalized Pillar 6 telemetry input."""

    timestamp_ms: int
    compliance_verdict: str = "CLEAR"
    wash_alerts: int = 0
    spoofing_alerts: int = 0
    marking_close_alerts: int = 0
    three_plane_breaches: int = 0
    rejections: int = 0
    o4_manipulation_alerts: tuple[Mapping[str, Any], ...] = ()
    self_trade_prevented_events: tuple[Mapping[str, Any], ...] = ()
    hard_line_1_flags: tuple[str, ...] = ()
    blocked_venues: tuple[str, ...] = ()


# ---------------------------------------------------------------------------
# Strict Decimal, Privacy, Drift & Canonical JSON Helpers
# ---------------------------------------------------------------------------


def _q4(value: Decimal) -> Decimal:
    with localcontext(_CTX):
        out = value.quantize(_Q4, rounding=ROUND_HALF_EVEN)
    return _ZERO if out == _ZERO else out


def _q2(value: Decimal) -> Decimal:
    with localcontext(_CTX):
        out = value.quantize(_Q2, rounding=ROUND_HALF_EVEN)
    return _ZERO if out == _ZERO else out


def _dec_str(value: Decimal) -> str:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise RiskMeshValidationError("NON_FINITE_DECIMAL", "expected finite Decimal")
    if value == _ZERO:
        return "0"
    rendered = format(value, "f")
    if "." in rendered:
        rendered = rendered.rstrip("0").rstrip(".")
    return "0" if rendered in ("", "-0") else rendered


def _fixed4_str(value: Decimal) -> str:
    with localcontext(_CTX):
        out = value.quantize(_Q4, rounding=ROUND_HALF_EVEN)
    return "0.0000" if out == _ZERO else format(out, "f")


def _strict_decimal(
    value: Any,
    name: str,
    *,
    minimum: Decimal | None = None,
    maximum: Decimal | None = None,
) -> Decimal:
    """Strict exact Decimal parser: rejects bool, float, None, NaN, sNaN, Inf, and extreme scales."""
    if isinstance(value, bool) or isinstance(value, float) or value is None:
        raise RiskMeshValidationError(
            "INVALID_DECIMAL_TYPE",
            f"{name} must be exact Decimal, int, or decimal string (got {type(value).__name__})",
        )
    if isinstance(value, Decimal):
        num = value
    elif type(value) is int:
        num = Decimal(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text or len(text) > 96:
            raise RiskMeshValidationError("INVALID_DECIMAL_STRING", f"{name} has invalid decimal text")
        try:
            num = Decimal(text)
        except (InvalidOperation, ValueError) as exc:
            raise RiskMeshValidationError("INVALID_DECIMAL_STRING", f"{name} is not a valid Decimal") from exc
    else:
        raise RiskMeshValidationError(
            "INVALID_DECIMAL_TYPE",
            f"{name} has unsupported numeric type {type(value).__name__}",
        )
    if not num.is_finite():
        raise RiskMeshValidationError("NON_FINITE_DECIMAL", f"{name} must be finite")
    if num != _ZERO and abs(num.adjusted()) > 100:
        raise RiskMeshValidationError("DECIMAL_SCALE_EXCEEDED", f"{name} exceeds safe decimal scale")
    if minimum is not None and num < minimum:
        raise RiskMeshValidationError("DECIMAL_BELOW_MIN", f"{name} must be >= {minimum}")
    if maximum is not None and num > maximum:
        raise RiskMeshValidationError("DECIMAL_ABOVE_MAX", f"{name} must be <= {maximum}")
    return _ZERO if num == _ZERO else num


def _strict_int(
    value: Any,
    name: str,
    *,
    min_val: int = 0,
    max_val: int = _MAX_EPOCH_MS,
) -> int:
    if type(value) is not int or not (min_val <= value <= max_val):
        raise RiskMeshValidationError("INVALID_INTEGER", f"{name} must be int in [{min_val}, {max_val}]")
    return value


def _strict_bool(value: Any, name: str) -> bool:
    if type(value) is not bool:
        raise RiskMeshValidationError("INVALID_BOOL", f"{name} must be bool")
    return value


def _norm_key(key: str) -> str:
    return re.sub(r"[^a-z0-9]", "", key.lower())


def _is_forbidden_key(key: object) -> bool:
    if not isinstance(key, str):
        return True
    compact = _norm_key(key)
    if compact in _FORBIDDEN_EXACT_KEYS:
        return True
    return any(sub in compact for sub in _FORBIDDEN_KEY_SUBSTRINGS)


def _mask_addresses(text: str) -> str:
    return _ADDRESS_RE.sub(lambda m: m.group(0)[:6].lower() + "..." + m.group(0)[-4:].lower(), text)


def _assert_viewer_safe_input(obj: Any) -> None:
    """Recursively refuse forbidden secret/PII/customer keys and private URLs/paths without echoing."""
    stack: list[Any] = [obj]
    visited: set[int] = set()
    nodes = 0
    while stack:
        current = stack.pop()
        nodes += 1
        if nodes > 50_000:
            raise RiskMeshPrivacyError("input payload exceeds safe inspection bound")
        if current is None or isinstance(current, (bool, int, Decimal, float)):
            continue
        if isinstance(current, str):
            if _URL_RE.search(current):
                raise RiskMeshPrivacyError("external/private URL rejected in offline risk mesh input")
            if _PRIVATE_PATH_RE.search(current):
                raise RiskMeshPrivacyError("private filesystem path rejected in offline risk mesh input")
            continue
        obj_id = id(current)
        if obj_id in visited:
            continue
        visited.add(obj_id)
        if is_dataclass(current) and not isinstance(current, type):
            for f in fields(current):
                if _is_forbidden_key(f.name):
                    raise RiskMeshPrivacyError("forbidden secret/PII/customer field rejected")
                stack.append(getattr(current, f.name))
        elif isinstance(current, Mapping):
            for k, v in current.items():
                if _is_forbidden_key(k):
                    raise RiskMeshPrivacyError("forbidden secret/PII/customer key rejected")
                if isinstance(k, str) and (_URL_RE.search(k) or _PRIVATE_PATH_RE.search(k)):
                    raise RiskMeshPrivacyError("forbidden URL or private path key rejected")
                stack.append(v)
        elif isinstance(current, (list, tuple, set, frozenset)):
            stack.extend(current)


def is_drift_identifier(value: object) -> bool:
    """Return True if an identifier refers to Drift (venue, protocol, or program ID)."""
    if not isinstance(value, str):
        return False
    text = value.strip()
    if not text:
        return False
    if DRIFT_PROGRAM_ID in text:
        return True
    return is_drift_venue(text) or bool(_DRIFT_TOKEN_RE.search(text))


def _norm_venue(value: object, name: str = "venue") -> str:
    if not isinstance(value, str) or not value.strip() or not value.isprintable() or len(value.strip()) > 128:
        raise RiskMeshValidationError("INVALID_VENUE", f"{name} must be a non-empty printable string")
    raw = value.strip()
    if _URL_RE.search(raw) or _PRIVATE_PATH_RE.search(raw):
        raise RiskMeshPrivacyError("forbidden URL or path in venue identifier")
    if is_drift_identifier(raw):
        return "drift" if raw == DRIFT_PROGRAM_ID else _mask_addresses(raw).lower()
    cleaned = _mask_addresses(raw).lower()
    return "hyperliquid" if cleaned == "hl" else cleaned


def _norm_symbol(value: object, name: str = "symbol") -> str:
    if not isinstance(value, str) or not value.strip() or not value.isprintable() or len(value.strip()) > 128:
        raise RiskMeshValidationError("INVALID_SYMBOL", f"{name} must be a non-empty printable string")
    raw = value.strip()
    if _URL_RE.search(raw) or _PRIVATE_PATH_RE.search(raw):
        raise RiskMeshPrivacyError("forbidden URL or path in symbol identifier")
    return _mask_addresses(raw).upper()


def _worse_defcon(a: str, b: str) -> str:
    return a if DEFCON_RANK[a] <= DEFCON_RANK[b] else b


def _escalate_defcon(level: str, steps: int = 1) -> str:
    rank = max(1, DEFCON_RANK[level] - steps)
    return _RANK_TO_DEFCON[rank]


def _validate_freshness(ts_ms: Any, now_ms: int, max_age_ms: int, field: str) -> int:
    ts = _strict_int(ts_ms, field)
    if ts > now_ms:
        raise RiskMeshValidationError("FUTURE_TELEMETRY", f"{field} ({ts}) is after now_ms ({now_ms})")
    if now_ms - ts > max_age_ms:
        raise RiskMeshValidationError(
            "STALE_TELEMETRY",
            f"{field} age {now_ms - ts}ms exceeds max_age_ms {max_age_ms}ms",
        )
    return ts


def _validate_cfg(cfg: RiskMeshConfig | None) -> RiskMeshConfig:
    c = DEFAULT_CONFIG if cfg is None else cfg
    if not isinstance(c, RiskMeshConfig):
        raise RiskMeshValidationError("INVALID_CONFIG", "cfg must be RiskMeshConfig or None")
    for fname in (
        "max_portfolio_age_ms", "max_credit_age_ms", "max_margin_age_ms",
        "max_factor_age_ms", "max_sla_age_ms", "max_surveillance_age_ms",
    ):
        _strict_int(getattr(c, fname), fname, min_val=1)
    _strict_decimal(c.cross_pillar_discount, "cross_pillar_discount", minimum=_ZERO, maximum=_ONE)
    _strict_bool(c.compound_severe_escalation, "compound_severe_escalation")
    _strict_bool(c.credit_sla_trap_quarantine, "credit_sla_trap_quarantine")
    return c


def _fail_closed_pillar(pillar: str, code: str, detail: str, *, severe_lockdown: bool = False) -> dict[str, Any]:
    level = DEFCON_1_LOCKDOWN if severe_lockdown else DEFCON_2_SEVERE
    cap = _D("0.0000") if severe_lockdown else _D("0.2500")
    return {
        "pillar": pillar,
        "status": "FAIL_CLOSED",
        "fail_closed": True,
        "fail_closed_code": code,
        "pillar_defcon": level,
        "cap_multiplier": cap,
        "quarantined_venues": [],
        "venue_quarantine_reasons": {},
        "reduce_only_venues": [],
        "stressed_venues": [],
        "reasons": [f"FAIL_CLOSED:{code}"],
        "detail": _mask_addresses(detail)[:160],
    }


def _to_mapping(obj: Any) -> dict[str, Any]:
    if is_dataclass(obj) and not isinstance(obj, type):
        return {f.name: getattr(obj, f.name) for f in fields(obj)}
    if isinstance(obj, Mapping):
        return dict(obj)
    raise RiskMeshValidationError("INVALID_INPUT_TYPE", f"expected dataclass or mapping, got {type(obj).__name__}")


def _canonicalize(obj: Any) -> Any:
    if isinstance(obj, Decimal):
        return _dec_str(obj)
    if obj is None or isinstance(obj, (bool, int)):
        return obj
    if isinstance(obj, str):
        if _URL_RE.search(obj) or _PRIVATE_PATH_RE.search(obj):
            raise RiskMeshPrivacyError("forbidden URL or private path in output payload")
        return _mask_addresses(obj)
    if isinstance(obj, float):
        raise RiskMeshValidationError("FLOAT_LEAK", "raw float encountered during canonicalization")
    if isinstance(obj, Mapping):
        out: dict[str, Any] = {}
        for k in sorted(obj.keys(), key=str):
            if _is_forbidden_key(k):
                raise RiskMeshPrivacyError("forbidden secret/PII key in output payload")
            out[str(k)] = _canonicalize(obj[k])
        return out
    if isinstance(obj, (list, tuple)):
        return [_canonicalize(item) for item in obj]
    raise RiskMeshValidationError("UNSUPPORTED_TYPE", f"unsupported type {type(obj).__name__}")


def _canonical_json_bytes(payload: Mapping[str, Any]) -> bytes:
    body = {k: v for k, v in payload.items() if k != "snapshot_sha256"}
    return json.dumps(
        _canonicalize(body),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    ).encode("ascii")


def _sha256_canonical(payload: Mapping[str, Any]) -> str:
    return hashlib.sha256(_canonical_json_bytes(payload)).hexdigest()


# ---------------------------------------------------------------------------
# Pillar 1: Portfolio Risk (VaR, ES/CVaR, DD Velocity, Crisis Stress Loss)
# ---------------------------------------------------------------------------


def evaluate_portfolio_risk_pillar(
    portfolio_risk: PortfolioRiskInput | Mapping[str, Any] | None,
    *,
    now_ms: int,
    cfg: RiskMeshConfig = DEFAULT_CONFIG,
) -> dict[str, Any]:
    """Evaluate Pillar 1 (Portfolio Risk); fails closed on missing, stale, future, or NaN telemetry."""
    now = _strict_int(now_ms, "now_ms")
    c = _validate_cfg(cfg)
    if portfolio_risk is None:
        return _fail_closed_pillar("portfolio_risk", "MISSING_TELEMETRY", "portfolio_risk input missing")
    _assert_viewer_safe_input(portfolio_risk)

    try:
        if isinstance(portfolio_risk, Mapping) and portfolio_risk.get("schema") == PORTFOLIO_RISK_SCHEMA:
            if not verify_portfolio_risk_snapshot(portfolio_risk):
                raise RiskMeshValidationError("TAMPERED_SNAPSHOT", "portfolio_risk snapshot digest mismatch")
            raw = extract_portfolio_risk_mesh_signal(
                portfolio_risk,
                dd_velocity_pct_per_day=portfolio_risk.get("dd_velocity_pct_per_day", _ZERO),
            )
        else:
            raw = _to_mapping(portfolio_risk)

        ts_field = "timestamp_ms" if "timestamp_ms" in raw else "as_of_ms"
        if ts_field not in raw:
            raise RiskMeshValidationError("MISSING_TIMESTAMP", "portfolio_risk missing timestamp_ms")
        ts = _validate_freshness(raw[ts_field], now, c.max_portfolio_age_ms, ts_field)

        var95 = _strict_decimal(raw.get("var_95_pct", raw.get("var_99_pct")), "var_95_pct", minimum=_ZERO)
        var99 = _strict_decimal(raw.get("var_99_pct"), "var_99_pct", minimum=_ZERO)
        es99 = _strict_decimal(raw.get("es_99_pct", raw.get("cvar_99_pct")), "es_99_pct", minimum=_ZERO)
        if es99 < var99:
            raise RiskMeshValidationError("INVALID_ES_LT_VAR", "ES/CVaR cannot be below VaR at the same confidence")
        dd_vel = _strict_decimal(
            raw.get("dd_velocity_pct_per_day", raw.get("dd_velocity_pct_per_bar", _ZERO)),
            "dd_velocity_pct_per_day",
            minimum=_ZERO,
        )
        stress_loss = _strict_decimal(
            raw.get("stress_loss_pct", raw.get("worst_drawdown_pct", _ZERO)),
            "stress_loss_pct",
            minimum=_ZERO,
            maximum=_HUNDRED,
        )
        survived = _strict_int(raw.get("survived_crises_count", 7), "survived_crises_count", min_val=0)
        total_crises = _strict_int(raw.get("crises_total", max(1, survived)), "crises_total", min_val=1)
        if survived > total_crises:
            raise RiskMeshValidationError("INVALID_SURVIVAL_COUNT", "survived_crises_count exceeds crises_total")
        grade = str(raw.get("risk_grade", "A")).strip().upper()
        if grade not in {"A", "B", "C", "D", "F"}:
            raise RiskMeshValidationError("INVALID_RISK_GRADE", f"unknown risk_grade {grade!r}")
        vuln_raw = raw.get("liquidation_vulnerable_venues", ())
        if isinstance(vuln_raw, (str, bytes)) or not isinstance(vuln_raw, Sequence):
            raise RiskMeshValidationError("INVALID_VULN_VENUES", "liquidation_vulnerable_venues must be a sequence")
        vuln = sorted({_norm_venue(v) for v in vuln_raw})
        equity = _strict_decimal(raw.get("total_equity_usd", _D("1000000")), "total_equity_usd", minimum=_ZERO)
    except RiskMeshPrivacyError:
        raise
    except (RiskMeshValidationError, ValueError, TypeError, KeyError) as exc:
        code = exc.code if isinstance(exc, RiskMeshValidationError) else "INVALID_TELEMETRY"
        return _fail_closed_pillar("portfolio_risk", code, str(exc))

    with localcontext(_CTX):
        level = DEFCON_5_NOMINAL
        reasons: list[str] = []

        # VaR 99
        if var99 >= c.var99_lockdown_pct:
            level = _worse_defcon(level, DEFCON_1_LOCKDOWN)
            reasons.append("VAR99_LOCKDOWN_BREACH")
        elif var99 >= c.var99_severe_pct:
            level = _worse_defcon(level, DEFCON_2_SEVERE)
            reasons.append("VAR99_SEVERE_BREACH")
        elif var99 >= c.var99_elevated_pct:
            level = _worse_defcon(level, DEFCON_3_ELEVATED)
            reasons.append("VAR99_ELEVATED_BREACH")
        elif var99 >= c.var99_guarded_pct:
            level = _worse_defcon(level, DEFCON_4_GUARDED)
            reasons.append("VAR99_GUARDED_BREACH")

        # Expected Shortfall (CVaR 99)
        if es99 >= c.es99_lockdown_pct:
            level = _worse_defcon(level, DEFCON_1_LOCKDOWN)
            reasons.append("ES99_LOCKDOWN_BREACH")
        elif es99 >= c.es99_severe_pct:
            level = _worse_defcon(level, DEFCON_2_SEVERE)
            reasons.append("ES99_SEVERE_BREACH")
        elif es99 >= c.es99_elevated_pct:
            level = _worse_defcon(level, DEFCON_3_ELEVATED)
            reasons.append("ES99_ELEVATED_BREACH")
        elif es99 >= c.es99_guarded_pct:
            level = _worse_defcon(level, DEFCON_4_GUARDED)
            reasons.append("ES99_GUARDED_BREACH")

        # Drawdown velocity
        if dd_vel >= c.dd_vel_lockdown_pct:
            level = _worse_defcon(level, DEFCON_1_LOCKDOWN)
            reasons.append("DD_VELOCITY_LOCKDOWN")
        elif dd_vel >= c.dd_vel_severe_pct:
            level = _worse_defcon(level, DEFCON_2_SEVERE)
            reasons.append("DD_VELOCITY_SEVERE")
        elif dd_vel >= c.dd_vel_elevated_pct:
            level = _worse_defcon(level, DEFCON_3_ELEVATED)
            reasons.append("DD_VELOCITY_ELEVATED")
        elif dd_vel >= c.dd_vel_guarded_pct:
            level = _worse_defcon(level, DEFCON_4_GUARDED)
            reasons.append("DD_VELOCITY_GUARDED")

        # Stress loss & crisis survival
        if stress_loss >= c.stress_lockdown_pct or grade == "F" or (survived * 2 < total_crises):
            level = _worse_defcon(level, DEFCON_1_LOCKDOWN)
            reasons.append("CRISIS_STRESS_LOCKDOWN")
        elif stress_loss >= c.stress_severe_pct or grade == "D" or bool(vuln):
            level = _worse_defcon(level, DEFCON_2_SEVERE)
            reasons.append("CRISIS_STRESS_SEVERE")
        elif stress_loss >= c.stress_elevated_pct or grade == "C":
            level = _worse_defcon(level, DEFCON_3_ELEVATED)
            reasons.append("CRISIS_STRESS_ELEVATED")
        elif stress_loss >= c.stress_guarded_pct or grade == "B":
            level = _worse_defcon(level, DEFCON_4_GUARDED)
            reasons.append("CRISIS_STRESS_GUARDED")

        cap = DEFCON_BASE_CAP_MULTIPLIER[level]
        return {
            "pillar": "portfolio_risk",
            "status": "OK",
            "fail_closed": False,
            "fail_closed_code": None,
            "timestamp_ms": ts,
            "pillar_defcon": level,
            "cap_multiplier": cap,
            "var_95_pct": _q4(var95),
            "var_99_pct": _q4(var99),
            "es_99_pct": _q4(es99),
            "dd_velocity_pct_per_day": _q4(dd_vel),
            "stress_loss_pct": _q4(stress_loss),
            "risk_grade": grade,
            "survived_crises_count": survived,
            "crises_total": total_crises,
            "total_equity_usd": _q2(equity),
            "liquidation_vulnerable_venues": vuln,
            "quarantined_venues": [],
            "venue_quarantine_reasons": {},
            "reduce_only_venues": vuln if level in (DEFCON_2_SEVERE, DEFCON_1_LOCKDOWN) else [],
            "stressed_venues": vuln,
            "reasons": sorted(set(reasons)),
        }


# ---------------------------------------------------------------------------
# Pillar 2: Counterparty Credit (Solvency, PoR, Latency, Drift Hard-Block)
# ---------------------------------------------------------------------------


def evaluate_counterparty_credit_pillar(
    counterparty_credit: CounterpartyCreditInput | Sequence[CounterpartyTelemetry | Mapping[str, Any]] | Mapping[str, Any] | None,
    *,
    now_ms: int,
    cfg: RiskMeshConfig = DEFAULT_CONFIG,
) -> dict[str, Any]:
    """Evaluate Pillar 2 (Counterparty Credit); unconditionally hard-blocks Drift."""
    now = _strict_int(now_ms, "now_ms")
    c = _validate_cfg(cfg)
    if counterparty_credit is None:
        return _fail_closed_pillar("counterparty_credit", "MISSING_TELEMETRY", "counterparty_credit input missing")
    _assert_viewer_safe_input(counterparty_credit)

    try:
        solvency_grade: str | None = None
        rows_in: list[dict[str, Any]] = []
        nav = _D("1000000")

        if isinstance(counterparty_credit, Mapping) and counterparty_credit.get("schema") == COUNTERPARTY_CREDIT_SCHEMA:
            if not verify_counterparty_credit_snapshot(counterparty_credit):
                raise RiskMeshValidationError("TAMPERED_SNAPSHOT", "counterparty_credit snapshot digest mismatch")
            snap_ts = _strict_int(counterparty_credit["summary"]["now_ms"], "summary.now_ms")
            _validate_freshness(snap_ts, now, c.max_credit_age_ms, "summary.now_ms")
            nav = _strict_decimal(counterparty_credit["summary"]["total_fund_nav_usd"], "total_fund_nav_usd", minimum=_D("0.01"))
            solvency_grade = str(counterparty_credit["contagion_stress"]["solvency_grade"])
            for row in counterparty_credit["counterparties"]:
                rows_in.append(dict(row))
        elif isinstance(counterparty_credit, Mapping) and counterparty_credit.get("pillar") == "counterparty_credit":
            snap_ts = _strict_int(counterparty_credit.get("now_ms", now), "now_ms")
            _validate_freshness(snap_ts, now, c.max_credit_age_ms, "now_ms")
            nav = _strict_decimal(counterparty_credit["total_fund_nav_usd"], "total_fund_nav_usd", minimum=_D("0.01"))
            solvency_grade = str(counterparty_credit["contagion_stress"]["solvency_grade"])
            for row in counterparty_credit["counterparties"]:
                rows_in.append(dict(row))
        elif isinstance(counterparty_credit, (list, tuple)):
            if not counterparty_credit:
                raise RiskMeshValidationError("EMPTY_COUNTERPARTIES", "counterparties sequence is empty")
            if all(isinstance(x, CounterpartyTelemetry) for x in counterparty_credit):
                screened = screen_counterparty_credit_for_mesh(
                    counterparty_credit,
                    now_ms=now,
                    total_fund_nav_usd=max(
                        _D("1"),
                        sum((_strict_decimal(x.nav_exposure_usd, "nav_exposure_usd", minimum=_ZERO) for x in counterparty_credit), _ZERO),
                    ),
                    max_age_ms=c.max_credit_age_ms,
                    withdrawal_latency_quarantine_min=c.withdrawal_latency_quarantine_min,
                    enforce_drift_hard_block=True,
                )
                nav = screened["total_fund_nav_usd"]
                solvency_grade = str(screened["contagion_stress"]["solvency_grade"])
                rows_in = [dict(r) for r in screened["counterparties"]]
            else:
                rows_in = [_to_mapping(x) for x in counterparty_credit]
        else:
            raw = _to_mapping(counterparty_credit)
            if "timestamp_ms" in raw:
                _validate_freshness(raw["timestamp_ms"], now, c.max_credit_age_ms, "timestamp_ms")
            if "total_fund_nav_usd" in raw:
                nav = _strict_decimal(raw["total_fund_nav_usd"], "total_fund_nav_usd", minimum=_D("0.01"))
            solvency_grade = raw.get("contagion_solvency_grade")
            cps = raw.get("counterparties")
            if isinstance(cps, (str, bytes)) or not isinstance(cps, Sequence) or not cps:
                raise RiskMeshValidationError("EMPTY_COUNTERPARTIES", "counterparties must be non-empty sequence")
            rows_in = [_to_mapping(x) for x in cps]

        if not rows_in:
            raise RiskMeshValidationError("EMPTY_COUNTERPARTIES", "at least one counterparty row is required")

        level = DEFCON_5_NOMINAL
        reasons: list[str] = []
        quarantined: dict[str, list[str]] = {}
        reduce_only_venues: set[str] = set()
        stressed_venues: set[str] = set()
        drift_blocked: set[str] = set()
        venues_summary: list[dict[str, Any]] = []
        seen_venues: set[str] = set()
        total_exposure = _ZERO
        halted_exposure = _ZERO

        for idx, row in enumerate(rows_in):
            raw_venue = row.get("venue")
            raw_prog = row.get("program_id")
            venue = _norm_venue(raw_venue, f"counterparties[{idx}].venue")
            if venue in seen_venues:
                raise RiskMeshValidationError("DUPLICATE_VENUE", f"duplicate counterparty venue {venue!r}")
            seen_venues.add(venue)

            is_drift = is_drift_identifier(raw_venue) or (raw_prog is not None and is_drift_identifier(raw_prog))
            ts = _strict_int(row.get("timestamp_ms"), f"{venue}.timestamp_ms")
            if ts > now:
                raise RiskMeshValidationError("FUTURE_TELEMETRY", f"{venue}.timestamp_ms is in the future")
            stale = (now - ts) > c.max_credit_age_ms

            exposure = _strict_decimal(row.get("nav_exposure_usd", _ZERO), f"{venue}.nav_exposure_usd", minimum=_ZERO)
            por = _strict_decimal(row.get("por_coverage_ratio"), f"{venue}.por_coverage_ratio", minimum=_ZERO)
            clean_pct = _strict_decimal(row.get("clean_reserve_pct", _HUNDRED), f"{venue}.clean_reserve_pct", minimum=_ZERO, maximum=_HUNDRED)
            outflow24 = _strict_decimal(row.get("outflow_24h_pct", _ZERO), f"{venue}.outflow_24h_pct", minimum=_ZERO, maximum=_HUNDRED)
            latency_min = _strict_decimal(row.get("withdrawal_latency_min", _ZERO), f"{venue}.withdrawal_latency_min", minimum=_ZERO)
            halted = _strict_bool(row.get("withdrawals_halted", False), f"{venue}.withdrawals_halted")

            if row.get("credit_score") is not None:
                score = _strict_decimal(row["credit_score"], f"{venue}.credit_score", minimum=_ZERO, maximum=_HUNDRED)
            else:
                with localcontext(_CTX):
                    unclean = _HUNDRED - clean_pct
                    outflow7 = _strict_decimal(row.get("outflow_7d_pct", _ZERO), f"{venue}.outflow_7d_pct", minimum=_ZERO, maximum=_HUNDRED)
                    ins = _strict_decimal(row.get("insurance_to_oi_pct", _D("5")), f"{venue}.insurance_to_oi_pct", minimum=_ZERO)
                    audit_days = _strict_decimal(row.get("audit_age_days", _ZERO), f"{venue}.audit_age_days", minimum=_ZERO)
                    score = max(
                        _ZERO,
                        _HUNDRED - (
                            max(_ZERO, _D("1.10") - por) * _D("150")
                            + unclean * _D("0.60")
                            + outflow24 * _D("1.40")
                            + outflow7 * _D("0.35")
                            + latency_min * _D("0.08")
                            + max(_ZERO, _D("5") - ins) * _D("1.50")
                            + audit_days * _D("0.12")
                        ),
                    )

            v_q_reasons: list[str] = []
            if is_drift:
                drift_blocked.add(venue)
                v_q_reasons.append("DRIFT_HARD_BLOCKED")
                reasons.append("DRIFT_HARD_BLOCKED")
                score = _ZERO
                rating = "DEFAULT_WATCH"
                if exposure > _ZERO:
                    level = _worse_defcon(level, DEFCON_1_LOCKDOWN)
                    reasons.append("DRIFT_NONZERO_EXPOSURE_EVACUATE")
                else:
                    level = _worse_defcon(level, DEFCON_4_GUARDED)
            else:
                if stale:
                    v_q_reasons.append("STALE_CREDIT_TELEMETRY")
                    reasons.append("CREDIT_STALE_TELEMETRY")
                    score = _ZERO
                if halted:
                    v_q_reasons.append("WITHDRAWALS_HALTED")
                    reasons.append("CREDIT_WITHDRAWALS_HALTED")
                    score = _ZERO
                if por < c.min_por_coverage_ratio:
                    v_q_reasons.append("POR_UNDERCOVERED")
                    reasons.append("CREDIT_POR_UNDERCOVERED")
                    score = _ZERO
                if outflow24 >= c.outflow_24h_critical_pct:
                    v_q_reasons.append("OUTFLOW_24H_CRITICAL")
                    reasons.append("CREDIT_OUTFLOW_CRITICAL")
                    score = _ZERO
                if latency_min >= c.withdrawal_latency_quarantine_min:
                    v_q_reasons.append("WITHDRAWAL_LATENCY_CRITICAL")
                    reasons.append("CREDIT_WITHDRAWAL_LATENCY_CRITICAL")

                rating = str(row["credit_rating"]).strip().upper() if row.get("credit_rating") else (
                    "AAA" if score >= 95 else
                    "AA" if score >= 90 else
                    "A" if score >= 85 else
                    "BBB" if score >= 75 else
                    "BB" if score >= 60 else
                    "B" if score >= 50 else
                    "CCC" if score >= 35 else
                    "DEFAULT_WATCH"
                )
                if v_q_reasons or rating in {"CCC", "DEFAULT_WATCH"}:
                    if rating in {"CCC", "DEFAULT_WATCH"}:
                        v_q_reasons.append(f"CREDIT_RATING_{rating}")
                    if exposure > _ZERO:
                        level = _worse_defcon(level, DEFCON_1_LOCKDOWN if (halted or por < c.min_por_coverage_ratio) else DEFCON_2_SEVERE)
                    else:
                        level = _worse_defcon(level, DEFCON_3_ELEVATED)
                elif rating in {"BB", "B"} or outflow24 >= c.outflow_24h_elevated_pct or latency_min >= c.withdrawal_latency_warn_min:
                    stressed_venues.add(venue)
                    if rating == "B":
                        reduce_only_venues.add(venue)
                        level = _worse_defcon(level, DEFCON_3_ELEVATED)
                        reasons.append("CREDIT_RATING_B_DEGRADATION")
                    else:
                        level = _worse_defcon(level, DEFCON_4_GUARDED)
                        reasons.append("CREDIT_STRESS_WATCH")

            total_exposure += exposure
            if v_q_reasons:
                quarantined[venue] = sorted(set(v_q_reasons))
                stressed_venues.add(venue)
                if exposure > _ZERO:
                    halted_exposure += exposure

            venues_summary.append({
                "venue": venue,
                "timestamp_ms": ts,
                "nav_exposure_usd": _q2(exposure),
                "por_coverage_ratio": _q4(por),
                "clean_reserve_pct": _q2(clean_pct),
                "outflow_24h_pct": _q2(outflow24),
                "withdrawal_latency_min": _q2(latency_min),
                "withdrawals_halted": halted,
                "credit_score": _q2(score),
                "credit_rating": rating,
                "drift_hard_blocked": is_drift,
                "quarantined": bool(v_q_reasons),
            })

        if solvency_grade is not None:
            sg = str(solvency_grade).strip().upper()
            if sg == "CRITICAL_EXPOSURE":
                level = _worse_defcon(level, DEFCON_1_LOCKDOWN)
                reasons.append("CONTAGION_CRITICAL_EXPOSURE")
            elif sg == "CONCENTRATED":
                level = _worse_defcon(level, DEFCON_3_ELEVATED)
                reasons.append("CONTAGION_CONCENTRATED")
            elif sg not in {"FORTRESS", "RESILIENT"}:
                raise RiskMeshValidationError("INVALID_SOLVENCY_GRADE", f"unknown solvency_grade {sg!r}")

        cap = DEFCON_BASE_CAP_MULTIPLIER[level]
        return {
            "pillar": "counterparty_credit",
            "status": "OK",
            "fail_closed": False,
            "fail_closed_code": None,
            "pillar_defcon": level,
            "cap_multiplier": cap,
            "total_fund_nav_usd": _q2(nav),
            "total_exposure_usd": _q2(total_exposure),
            "quarantined_exposure_usd": _q2(halted_exposure),
            "contagion_solvency_grade": solvency_grade,
            "venues": sorted(venues_summary, key=lambda r: r["venue"]),
            "quarantined_venues": sorted(quarantined),
            "venue_quarantine_reasons": quarantined,
            "reduce_only_venues": sorted(reduce_only_venues - set(quarantined)),
            "stressed_venues": sorted(stressed_venues),
            "drift_hard_blocked_venues": sorted(drift_blocked),
            "drift_executable_allowed": False,
            "reasons": sorted(set(reasons)),
        }
    except RiskMeshPrivacyError:
        raise
    except (RiskMeshValidationError, ValueError, TypeError, KeyError) as exc:
        code = exc.code if isinstance(exc, RiskMeshValidationError) else "INVALID_TELEMETRY"
        return _fail_closed_pillar("counterparty_credit", code, str(exc))


# ---------------------------------------------------------------------------
# Pillar 3: Margin Tier (Tier-Cliff Proximity & Leverage Haircut)
# ---------------------------------------------------------------------------


def evaluate_margin_tier_pillar(
    margin_tier: MarginTierInput | Mapping[str, Any] | Sequence[MarginTierInput | Mapping[str, Any]] | None,
    *,
    now_ms: int,
    cfg: RiskMeshConfig = DEFAULT_CONFIG,
) -> dict[str, Any]:
    """Evaluate Pillar 3 (Margin Tier); fails closed on stale/future/NaN/missing telemetry."""
    now = _strict_int(now_ms, "now_ms")
    c = _validate_cfg(cfg)
    if margin_tier is None:
        return _fail_closed_pillar("margin_tier", "MISSING_TELEMETRY", "margin_tier input missing")
    _assert_viewer_safe_input(margin_tier)

    try:
        items_raw: list[Any]
        if isinstance(margin_tier, (list, tuple)):
            if not margin_tier:
                raise RiskMeshValidationError("EMPTY_MARGIN_TIER", "margin_tier sequence is empty")
            items_raw = list(margin_tier)
        else:
            items_raw = [margin_tier]

        level = DEFCON_5_NOMINAL
        reasons: list[str] = []
        leverage_haircut = _ONE
        reduce_only_venues: set[str] = set()
        quarantined: dict[str, list[str]] = {}
        records_out: list[dict[str, Any]] = []

        for idx, item in enumerate(items_raw):
            if isinstance(item, Mapping) and item.get("schema") == MARGIN_TIER_SCHEMA:
                if not verify_margin_tier_snapshot(item):
                    raise RiskMeshValidationError("TAMPERED_SNAPSHOT", "margin_tier snapshot digest mismatch")
                raw = extract_margin_tier_mesh_signal(item)
            else:
                raw = _to_mapping(item)

            ts = _validate_freshness(raw.get("timestamp_ms"), now, c.max_margin_age_ms, f"margin_tier[{idx}].timestamp_ms")
            symbol = _norm_symbol(raw.get("symbol", f"ASSET_{idx}"), f"margin_tier[{idx}].symbol")
            venue = _norm_venue(raw.get("venue", "hyperliquid"), f"margin_tier[{idx}].venue")
            pos_usd = _strict_decimal(raw.get("position_notional_usd", _ZERO), f"{symbol}.position_notional_usd", minimum=_ZERO)
            max_pos = _strict_decimal(raw.get("max_single_position_usd", _D("10000000")), f"{symbol}.max_single_position_usd", minimum=_D("0.01"))
            cliff_dist = _strict_decimal(raw.get("tier_cliff_distance_pct", _HUNDRED), f"{symbol}.tier_cliff_distance_pct", minimum=_ZERO, maximum=_HUNDRED)
            buf_raw = raw.get("margin_buffer_pct")
            buf_pct = _D("50") if buf_raw is None else _strict_decimal(buf_raw, f"{symbol}.margin_buffer_pct", minimum=_D("-100"), maximum=_D("1000"))
            lev_util = _strict_decimal(raw.get("leverage_utilization_pct", _ZERO), f"{symbol}.leverage_utilization_pct", minimum=_ZERO)
            oi_util = _strict_decimal(raw.get("oi_utilization", _ZERO), f"{symbol}.oi_utilization", minimum=_ZERO)
            grade = str(raw.get("worst_survival_grade", "SAFE")).strip().upper()
            if grade not in {"SAFE", "WATCH", "REDUCE_CAPS", "EMERGENCY_DELEVERAGE"}:
                raise RiskMeshValidationError("INVALID_SURVIVAL_GRADE", f"unknown worst_survival_grade {grade!r}")
            adl = _strict_bool(raw.get("adl_triggered", False), f"{symbol}.adl_triggered")
            zero_coll = _strict_int(raw.get("zero_weight_collateral_count", 0), f"{symbol}.zero_weight_collateral_count", min_val=0)
            depeg_watch = _strict_int(raw.get("collateral_depeg_watch_count", 0), f"{symbol}.collateral_depeg_watch_count", min_val=0)

            breached_max = pos_usd > max_pos
            item_haircut = _ONE

            if adl or grade == "EMERGENCY_DELEVERAGE":
                level = _worse_defcon(level, DEFCON_1_LOCKDOWN)
                reasons.append("MARGIN_ADL_EMERGENCY_DELEVERAGE")
                item_haircut = _ZERO
                quarantined.setdefault(venue, []).append("MARGIN_ADL_EMERGENCY_DELEVERAGE")
            elif grade == "REDUCE_CAPS":
                level = _worse_defcon(level, DEFCON_2_SEVERE)
                reasons.append("MARGIN_CASCADE_REDUCE_CAPS")
                item_haircut = min(item_haircut, _D("0.3500"))
                reduce_only_venues.add(venue)
            elif grade == "WATCH":
                level = _worse_defcon(level, DEFCON_4_GUARDED)
                reasons.append("MARGIN_CASCADE_WATCH")
                item_haircut = min(item_haircut, _D("0.8000"))

            if breached_max:
                level = _worse_defcon(level, DEFCON_1_LOCKDOWN)
                reasons.append("MARGIN_MAX_POSITION_BREACH")
                item_haircut = _ZERO
                reduce_only_venues.add(venue)

            if cliff_dist <= c.cliff_distance_lockdown_pct:
                level = _worse_defcon(level, DEFCON_1_LOCKDOWN)
                reasons.append("TIER_CLIFF_LOCKDOWN")
                item_haircut = _ZERO
                reduce_only_venues.add(venue)
            elif cliff_dist <= c.cliff_distance_severe_pct:
                level = _worse_defcon(level, DEFCON_2_SEVERE)
                reasons.append("TIER_CLIFF_SEVERE")
                item_haircut = min(item_haircut, _D("0.3500"))
            elif cliff_dist <= c.cliff_distance_elevated_pct:
                level = _worse_defcon(level, DEFCON_3_ELEVATED)
                reasons.append("TIER_CLIFF_ELEVATED")
                item_haircut = min(item_haircut, _D("0.6500"))

            if buf_pct <= c.margin_buffer_lockdown_pct:
                level = _worse_defcon(level, DEFCON_1_LOCKDOWN)
                reasons.append("LIQUIDATION_BUFFER_LOCKDOWN")
                item_haircut = _ZERO
                reduce_only_venues.add(venue)
            elif buf_pct <= c.margin_buffer_severe_pct:
                level = _worse_defcon(level, DEFCON_2_SEVERE)
                reasons.append("LIQUIDATION_BUFFER_SEVERE")
                item_haircut = min(item_haircut, _D("0.3000"))
            elif buf_pct <= c.margin_buffer_elevated_pct:
                level = _worse_defcon(level, DEFCON_3_ELEVATED)
                reasons.append("LIQUIDATION_BUFFER_ELEVATED")
                item_haircut = min(item_haircut, _D("0.6500"))

            if lev_util >= _HUNDRED:
                level = _worse_defcon(level, DEFCON_2_SEVERE)
                reasons.append("TIER_LEVERAGE_CAP_BREACH")
                item_haircut = min(item_haircut, _D("0.3000"))
            elif lev_util >= _D("85"):
                level = _worse_defcon(level, DEFCON_3_ELEVATED)
                reasons.append("TIER_LEVERAGE_HIGH_UTIL")
                item_haircut = min(item_haircut, _D("0.6000"))

            if oi_util > _ONE:
                level = _worse_defcon(level, DEFCON_3_ELEVATED)
                reasons.append("OI_CAP_EXCEEDED")
                item_haircut = min(item_haircut, _D("0.6000"))

            if zero_coll > 0:
                level = _worse_defcon(level, DEFCON_2_SEVERE)
                reasons.append("ZERO_WEIGHT_COLLATERAL")
                item_haircut = min(item_haircut, _D("0.2500"))
            elif depeg_watch > 0:
                level = _worse_defcon(level, DEFCON_3_ELEVATED)
                reasons.append("COLLATERAL_DEPEG_WATCH")
                item_haircut = min(item_haircut, _D("0.6500"))

            if is_drift_identifier(venue):
                quarantined.setdefault(venue, []).append("DRIFT_HARD_BLOCKED")
                reasons.append("DRIFT_HARD_BLOCKED")

            leverage_haircut = min(leverage_haircut, item_haircut)
            records_out.append({
                "symbol": symbol,
                "venue": venue,
                "timestamp_ms": ts,
                "position_notional_usd": _q2(pos_usd),
                "max_single_position_usd": _q2(max_pos),
                "tier_cliff_distance_pct": _q2(cliff_dist),
                "margin_buffer_pct": _q2(buf_pct),
                "leverage_utilization_pct": _q2(lev_util),
                "oi_utilization": _q4(oi_util),
                "worst_survival_grade": grade,
                "adl_triggered": adl,
                "zero_weight_collateral_count": zero_coll,
                "collateral_depeg_watch_count": depeg_watch,
                "item_leverage_haircut": _q4(item_haircut),
            })

        cap = min(DEFCON_BASE_CAP_MULTIPLIER[level], _q4(leverage_haircut))
        q_clean = {v: sorted(set(rs)) for v, rs in quarantined.items()}
        return {
            "pillar": "margin_tier",
            "status": "OK",
            "fail_closed": False,
            "fail_closed_code": None,
            "pillar_defcon": level,
            "cap_multiplier": _q4(cap),
            "leverage_haircut_multiplier": _q4(leverage_haircut),
            "records": sorted(records_out, key=lambda r: (r["venue"], r["symbol"])),
            "quarantined_venues": sorted(q_clean),
            "venue_quarantine_reasons": q_clean,
            "reduce_only_venues": sorted(reduce_only_venues - set(q_clean)),
            "stressed_venues": sorted(reduce_only_venues | set(q_clean)),
            "reasons": sorted(set(reasons)),
        }
    except RiskMeshPrivacyError:
        raise
    except (RiskMeshValidationError, ValueError, TypeError, KeyError) as exc:
        code = exc.code if isinstance(exc, RiskMeshValidationError) else "INVALID_TELEMETRY"
        return _fail_closed_pillar("margin_tier", code, str(exc))


# ---------------------------------------------------------------------------
# Pillar 4: Factor Hedge (Unintended BTC/ETH/Alt/Equity Beta Drift)
# ---------------------------------------------------------------------------


def evaluate_factor_hedge_pillar(
    factor_hedge: FactorHedgeInput | Mapping[str, Any] | None,
    *,
    now_ms: int,
    quarantined_venues: Iterable[str] = (),
    cfg: RiskMeshConfig = DEFAULT_CONFIG,
) -> dict[str, Any]:
    """Evaluate Pillar 4 (Factor Hedge) with quarantine-aware dry-run hedge routing."""
    now = _strict_int(now_ms, "now_ms")
    c = _validate_cfg(cfg)
    if factor_hedge is None:
        return _fail_closed_pillar("factor_hedge", "MISSING_TELEMETRY", "factor_hedge input missing")
    _assert_viewer_safe_input(factor_hedge)

    q_set = frozenset(_norm_venue(v) for v in quarantined_venues)

    try:
        if isinstance(factor_hedge, Mapping) and factor_hedge.get("schema") == FACTOR_HEDGE_SCHEMA:
            if not verify_factor_hedge_snapshot(factor_hedge):
                raise RiskMeshValidationError("TAMPERED_SNAPSHOT", "factor_hedge snapshot digest mismatch")
            raw = extract_factor_hedge_mesh_signal(factor_hedge, quarantined_venues=q_set)
        else:
            raw = _to_mapping(factor_hedge)

        ts_field = "timestamp_ms" if "timestamp_ms" in raw else "now_ms"
        if ts_field not in raw:
            raise RiskMeshValidationError("MISSING_TIMESTAMP", "factor_hedge missing timestamp_ms")
        ts = _validate_freshness(raw[ts_field], now, c.max_factor_age_ms, ts_field)

        gross = _strict_decimal(raw.get("gross_notional_usd", _ZERO), "gross_notional_usd", minimum=_ZERO)
        exposures_raw = raw.get("factor_exposures")
        if not isinstance(exposures_raw, Mapping) or not exposures_raw:
            raise RiskMeshValidationError("MISSING_FACTOR_EXPOSURES", "factor_exposures must be non-empty mapping")
        exposures: dict[str, Decimal] = {}
        for fname, fval in sorted(exposures_raw.items()):
            f_norm = _norm_symbol(fname, "factor_name")
            exposures[f_norm] = _strict_decimal(fval, f"factor_exposures[{f_norm}]")

        var_share = _strict_decimal(
            raw.get("factor_variance_share_pct", _ZERO),
            "factor_variance_share_pct",
            minimum=_ZERO,
            maximum=_HUNDRED,
        )
        raw_trades = raw.get("proposed_hedge_trades", raw.get("hedge_trades", ()))
        if isinstance(raw_trades, (str, bytes)) or not isinstance(raw_trades, Sequence):
            raise RiskMeshValidationError("INVALID_HEDGE_TRADES", "hedge_trades must be a sequence")

        avail_venues_raw = raw.get("available_hedge_venues", ("hyperliquid", "binance"))
        if isinstance(avail_venues_raw, (str, bytes)) or not isinstance(avail_venues_raw, Sequence):
            raise RiskMeshValidationError("INVALID_HEDGE_VENUES", "available_hedge_venues must be a sequence")

        excluded_venues: set[str] = set()
        eligible_venues: list[str] = []
        for v in avail_venues_raw:
            nv = _norm_venue(v, "available_hedge_venue")
            if nv in q_set or is_drift_identifier(v):
                excluded_venues.add(nv)
            elif nv not in eligible_venues:
                eligible_venues.append(nv)
        eligible_venues.sort()

        # Also screen pre-computed hedge_trades against quarantine & Drift
        kept_legs: list[dict[str, Any]] = []
        for idx, trade in enumerate(raw_trades):
            if not isinstance(trade, Mapping):
                raise RiskMeshValidationError("INVALID_HEDGE_TRADE", f"hedge_trades[{idx}] must be a mapping")
            t_venue_raw = trade.get("venue")
            t_venue = _norm_venue(t_venue_raw, f"hedge_trades[{idx}].venue")
            t_sym = _norm_symbol(trade.get("symbol"), f"hedge_trades[{idx}].symbol")
            t_notional = _strict_decimal(trade.get("notional_usd"), f"hedge_trades[{idx}].notional_usd")
            if t_venue in q_set or is_drift_identifier(t_venue_raw):
                excluded_venues.add(t_venue)
                continue
            kept_legs.append({
                "symbol": t_sym,
                "venue": t_venue,
                "notional_usd": _q2(t_notional),
                "dry_run_only": True,
                "requires_owner_approval": True,
            })

        with localcontext(_CTX):
            breached_factors: list[str] = []
            target_notional: dict[str, Decimal] = {}
            unhedged_residual: dict[str, Decimal] = {}
            max_abs_beta = _ZERO
            for fname, beta in sorted(exposures.items()):
                ab = abs(beta)
                if ab > max_abs_beta:
                    max_abs_beta = ab
                if ab > c.max_abs_beta_nominal:
                    breached_factors.append(fname)
                    excess = ab - c.max_abs_beta_nominal
                    signed_excess = excess if beta > _ZERO else -excess
                    hedge_usd = _q2(-signed_excess * gross)
                    target_notional[fname] = hedge_usd
                    if eligible_venues:
                        unhedged_residual[fname] = _q4(c.max_abs_beta_nominal if beta > _ZERO else -c.max_abs_beta_nominal)
                    else:
                        unhedged_residual[fname] = _q4(beta)
                else:
                    target_notional[fname] = _ZERO
                    unhedged_residual[fname] = _q4(beta)

            # Synthesize advisory dry-run hedge legs on eligible non-quarantined venues if none pre-supplied
            if breached_factors and not kept_legs and eligible_venues and gross > _ZERO:
                primary_venue = eligible_venues[0]
                for fname in breached_factors:
                    amt = target_notional[fname]
                    if amt != _ZERO:
                        kept_legs.append({
                            "symbol": f"HEDGE:{fname}",
                            "venue": primary_venue,
                            "notional_usd": amt,
                            "dry_run_only": True,
                            "requires_owner_approval": True,
                        })

            hedge_required = bool(breached_factors) or (var_share > c.max_factor_var_share_pct)
            gross_reduction_fallback = bool(breached_factors) and (not eligible_venues or (bool(excluded_venues) and not kept_legs))

            level = DEFCON_5_NOMINAL
            reasons: list[str] = []
            if max_abs_beta >= c.max_abs_beta_lockdown:
                level = _worse_defcon(level, DEFCON_1_LOCKDOWN)
                reasons.append("FACTOR_BETA_DRIFT_LOCKDOWN")
            elif max_abs_beta >= c.max_abs_beta_severe:
                level = _worse_defcon(level, DEFCON_2_SEVERE)
                reasons.append("FACTOR_BETA_DRIFT_SEVERE")
            elif max_abs_beta >= c.max_abs_beta_elevated:
                level = _worse_defcon(level, DEFCON_3_ELEVATED)
                reasons.append("FACTOR_BETA_DRIFT_ELEVATED")
            elif max_abs_beta > c.max_abs_beta_nominal:
                level = _worse_defcon(level, DEFCON_4_GUARDED)
                reasons.append("FACTOR_BETA_DRIFT_GUARDED")

            if var_share > c.max_factor_var_share_pct:
                level = _worse_defcon(level, DEFCON_3_ELEVATED)
                reasons.append("FACTOR_VARIANCE_SHARE_BREACH")
            if excluded_venues:
                reasons.append("HEDGE_VENUE_QUARANTINED")
            if gross_reduction_fallback:
                level = _worse_defcon(level, DEFCON_2_SEVERE)
                reasons.append("UNHEDGED_BETA_DRIFT_GROSS_REDUCTION_REQUIRED")

            cap = DEFCON_BASE_CAP_MULTIPLIER[level]
            required_hedge = {
                "hedge_required": hedge_required,
                "breached_factors": sorted(breached_factors),
                "factor_beta_drift": {k: _q4(v) for k, v in sorted(exposures.items())},
                "target_hedge_notional_usd": {k: _q2(v) for k, v in sorted(target_notional.items())},
                "proposed_legs": kept_legs,
                "eligible_hedge_venues": eligible_venues,
                "excluded_quarantined_venues": sorted(excluded_venues),
                "unhedged_residual_beta": {k: _q4(v) for k, v in sorted(unhedged_residual.items())},
                "gross_reduction_fallback_required": gross_reduction_fallback,
                "dry_run_only": True,
                "requires_owner_approval": True,
            }

            return {
                "pillar": "factor_hedge",
                "status": "OK",
                "fail_closed": False,
                "fail_closed_code": None,
                "timestamp_ms": ts,
                "pillar_defcon": level,
                "cap_multiplier": cap,
                "gross_notional_usd": _q2(gross),
                "max_abs_factor_beta": _q4(max_abs_beta),
                "factor_variance_share_pct": _q2(var_share),
                "required_factor_hedge": required_hedge,
                "quarantined_venues": [],
                "venue_quarantine_reasons": {},
                "reduce_only_venues": [],
                "stressed_venues": [],
                "reasons": sorted(set(reasons)),
            }
    except RiskMeshPrivacyError:
        raise
    except (RiskMeshValidationError, ValueError, TypeError, KeyError) as exc:
        code = exc.code if isinstance(exc, RiskMeshValidationError) else "INVALID_TELEMETRY"
        fail = _fail_closed_pillar("factor_hedge", code, str(exc))
        fail["required_factor_hedge"] = {
            "hedge_required": True,
            "breached_factors": [],
            "factor_beta_drift": {},
            "target_hedge_notional_usd": {},
            "proposed_legs": [],
            "eligible_hedge_venues": [],
            "excluded_quarantined_venues": sorted(q_set),
            "unhedged_residual_beta": {},
            "gross_reduction_fallback_required": True,
            "dry_run_only": True,
            "requires_owner_approval": True,
        }
        return fail


# ---------------------------------------------------------------------------
# Pillar 5: Venue SLA (API Errors, p99 Latency Spikes, WS Drops)
# ---------------------------------------------------------------------------


def evaluate_venue_sla_pillar(
    venue_sla: VenueSLAInput | Sequence[VenueProbeSample | Mapping[str, Any]] | Mapping[str, Any] | None,
    *,
    now_ms: int,
    cfg: RiskMeshConfig = DEFAULT_CONFIG,
) -> dict[str, Any]:
    """Evaluate Pillar 5 (Venue SLA); quarantines degraded/dropped/stale venues fail-closed."""
    now = _strict_int(now_ms, "now_ms")
    c = _validate_cfg(cfg)
    if venue_sla is None:
        return _fail_closed_pillar("venue_sla", "MISSING_TELEMETRY", "venue_sla input missing")
    _assert_viewer_safe_input(venue_sla)

    try:
        global_halt = False
        rows_in: list[dict[str, Any]] = []

        if isinstance(venue_sla, Mapping) and venue_sla.get("schema") == VENUE_SLA_SCHEMA:
            if not verify_venue_sla_snapshot(venue_sla):
                raise RiskMeshValidationError("TAMPERED_SNAPSHOT", "venue_sla snapshot digest mismatch")
            sig = extract_venue_sla_mesh_signal(venue_sla)
            _validate_freshness(sig["timestamp_ms"], now, c.max_sla_age_ms, "venue_sla.now_ms")
            global_halt = bool(sig["global_routing_halt"])
            rows_in = list(sig["venues"])
        elif isinstance(venue_sla, Mapping) and venue_sla.get("pillar") == "venue_sla":
            _validate_freshness(venue_sla.get("timestamp_ms"), now, c.max_sla_age_ms, "venue_sla.timestamp_ms")
            global_halt = bool(venue_sla.get("global_routing_halt", False))
            rows_in = [dict(r) for r in venue_sla.get("venues", ())]
        elif isinstance(venue_sla, (list, tuple)) and venue_sla and all(isinstance(x, VenueProbeSample) for x in venue_sla):
            sla_cfg = VenueSLAConfig(stale_after_ms=c.max_sla_age_ms)
            reports = evaluate_venue_sla(venue_sla, now_ms=now, config=sla_cfg)
            plan = compute_failover_plan(reports, now_ms=now, config=sla_cfg)
            global_halt = plan.global_routing_halt
            for v, rep in sorted(reports.items()):
                route = plan.venues[v]
                rows_in.append({
                    "venue": v,
                    "timestamp_ms": rep.latest_probe_ms if rep.latest_probe_ms is not None else 0,
                    "state": route.state,
                    "score": rep.score,
                    "reject_rate_pct": rep.reject_rate_pct if rep.reject_rate_pct is not None else _HUNDRED,
                    "rest_rtt_p99_ms": rep.rest_rtt_p99_ms if rep.rest_rtt_p99_ms is not None else _D("99999"),
                    "ws_rtt_p99_ms": rep.ws_rtt_p99_ms if rep.ws_rtt_p99_ms is not None else _D("99999"),
                    "order_ack_p99_ms": rep.order_ack_p99_ms if rep.order_ack_p99_ms is not None else _D("99999"),
                    "ws_uptime_pct": rep.ws_uptime_pct if rep.ws_uptime_pct is not None else _ZERO,
                    "ws_connected": "ws_disconnect_grace_expired" not in rep.critical_faults and "ws_disconnected" not in rep.reduce_only_faults,
                    "total_seq_gaps": rep.total_seq_gaps if rep.total_seq_gaps is not None else 0,
                    "rate_limit_used_pct": rep.rate_limit_used_pct if rep.rate_limit_used_pct is not None else _HUNDRED,
                    "critical_faults": list(rep.critical_faults),
                    "reduce_only_faults": list(rep.reduce_only_faults),
                    "degradation_faults": list(rep.degradation_faults),
                })
        else:
            raw = _to_mapping(venue_sla)
            if "timestamp_ms" in raw:
                _validate_freshness(raw["timestamp_ms"], now, c.max_sla_age_ms, "venue_sla.timestamp_ms")
            global_halt = _strict_bool(raw.get("global_routing_halt", False), "global_routing_halt")
            vs = raw.get("venues")
            if isinstance(vs, (str, bytes)) or not isinstance(vs, Sequence) or not vs:
                raise RiskMeshValidationError("EMPTY_SLA_VENUES", "venue_sla.venues must be a non-empty sequence")
            rows_in = [_to_mapping(x) for x in vs]

        if not rows_in:
            raise RiskMeshValidationError("EMPTY_SLA_VENUES", "at least one venue SLA record is required")

        level = DEFCON_5_NOMINAL
        reasons: list[str] = []
        quarantined: dict[str, list[str]] = {}
        reduce_only_venues: set[str] = set()
        degraded_venues: set[str] = set()
        drift_blocked: set[str] = set()
        venues_summary: list[dict[str, Any]] = []
        seen: set[str] = set()
        healthy_count = 0

        for idx, row in enumerate(rows_in):
            raw_v = row.get("venue")
            venue = _norm_venue(raw_v, f"venues[{idx}].venue")
            if venue in seen:
                raise RiskMeshValidationError("DUPLICATE_VENUE", f"duplicate SLA venue {venue!r}")
            seen.add(venue)

            ts_raw = row.get("timestamp_ms", row.get("latest_probe_ms"))
            stale = False
            if ts_raw is None:
                stale = True
                ts = 0
            else:
                ts = _strict_int(ts_raw, f"{venue}.timestamp_ms")
                if ts > now:
                    raise RiskMeshValidationError("FUTURE_TELEMETRY", f"{venue}.timestamp_ms is in the future")
                stale = (now - ts) > c.max_sla_age_ms

            state = str(row.get("state", SLA_PRIMARY)).strip().upper()
            if state not in {SLA_PRIMARY, SLA_DEGRADED, SLA_REDUCE_ONLY, SLA_CIRCUIT_OPEN}:
                raise RiskMeshValidationError("INVALID_SLA_STATE", f"unknown SLA state {state!r}")

            score = _strict_decimal(row.get("score", _D("100")), f"{venue}.score", minimum=_ZERO, maximum=_HUNDRED)
            reject_pct = _strict_decimal(
                _ZERO if row.get("reject_rate_pct") is None else row["reject_rate_pct"],
                f"{venue}.reject_rate_pct",
                minimum=_ZERO,
                maximum=_HUNDRED,
            )
            rest_p99 = _strict_decimal(
                _ZERO if row.get("rest_rtt_p99_ms") is None else row["rest_rtt_p99_ms"],
                f"{venue}.rest_rtt_p99_ms",
                minimum=_ZERO,
            )
            ws_p99 = _strict_decimal(
                _ZERO if row.get("ws_rtt_p99_ms") is None else row["ws_rtt_p99_ms"],
                f"{venue}.ws_rtt_p99_ms",
                minimum=_ZERO,
            )
            ack_p99 = _strict_decimal(
                _ZERO if row.get("order_ack_p99_ms") is None else row["order_ack_p99_ms"],
                f"{venue}.order_ack_p99_ms",
                minimum=_ZERO,
            )
            max_p99 = max(rest_p99, ws_p99, ack_p99)
            ws_uptime = _strict_decimal(
                _ZERO if row.get("ws_uptime_pct") is None else row["ws_uptime_pct"],
                f"{venue}.ws_uptime_pct",
                minimum=_ZERO,
                maximum=_HUNDRED,
            )
            ws_connected = _strict_bool(row.get("ws_connected", True), f"{venue}.ws_connected")
            seq_gaps = _strict_int(0 if row.get("total_seq_gaps") is None else row["total_seq_gaps"], f"{venue}.total_seq_gaps", min_val=0)
            rl_used = _strict_decimal(
                _ZERO if row.get("rate_limit_used_pct") is None else row["rate_limit_used_pct"],
                f"{venue}.rate_limit_used_pct",
                minimum=_ZERO,
                maximum=_HUNDRED,
            )
            crit_faults = tuple(str(f) for f in row.get("critical_faults", ()))

            v_q: list[str] = []
            if is_drift_identifier(raw_v):
                drift_blocked.add(venue)
                v_q.append("DRIFT_HARD_BLOCKED")
            if state == SLA_CIRCUIT_OPEN or crit_faults:
                v_q.append("SLA_CIRCUIT_OPEN")
            if stale:
                v_q.append("SLA_STALE_PROBE")
            if reject_pct >= c.reject_rate_quarantine_pct:
                v_q.append("SLA_API_ERROR_RATE_CRITICAL")
            if max_p99 >= c.p99_latency_quarantine_ms:
                v_q.append("SLA_P99_LATENCY_CRITICAL")
            if (not ws_connected) or ws_uptime < c.ws_uptime_quarantine_pct:
                v_q.append("SLA_WS_DROP_CRITICAL")

            if v_q:
                quarantined[venue] = sorted(set(v_q))
                reasons.extend(v_q)
            elif (
                state == SLA_REDUCE_ONLY
                or reject_pct >= c.reject_rate_reduce_pct
                or max_p99 >= c.p99_latency_reduce_ms
                or rl_used >= _D("90")
                or seq_gaps >= 5
            ):
                reduce_only_venues.add(venue)
                reasons.append("SLA_REDUCE_ONLY_DEGRADATION")
            elif (
                state == SLA_DEGRADED
                or reject_pct >= c.reject_rate_degraded_pct
                or max_p99 >= c.p99_latency_degraded_ms
                or ws_uptime < c.ws_uptime_degraded_pct
                or seq_gaps > 0
            ):
                degraded_venues.add(venue)
                healthy_count += 1
                reasons.append("SLA_DEGRADED_LATENCY_OR_FEED")
            else:
                healthy_count += 1

            venues_summary.append({
                "venue": venue,
                "timestamp_ms": ts,
                "state": SLA_CIRCUIT_OPEN if v_q else (SLA_REDUCE_ONLY if venue in reduce_only_venues else (SLA_DEGRADED if venue in degraded_venues else SLA_PRIMARY)),
                "score": _q2(score),
                "reject_rate_pct": _q2(reject_pct),
                "max_p99_latency_ms": _q2(max_p99),
                "ws_uptime_pct": _q2(ws_uptime),
                "ws_connected": ws_connected,
                "total_seq_gaps": seq_gaps,
                "rate_limit_used_pct": _q2(rl_used),
                "quarantined": bool(v_q),
            })

        total_venues = len(venues_summary)
        non_drift_total = sum(1 for r in venues_summary if r["venue"] not in drift_blocked)
        if global_halt or (non_drift_total > 0 and healthy_count == 0):
            global_halt = True
            level = DEFCON_1_LOCKDOWN
            reasons.append("SLA_GLOBAL_ROUTING_HALT")
        elif quarantined or (non_drift_total > 0 and len(quarantined) * 2 >= non_drift_total):
            level = _worse_defcon(level, DEFCON_2_SEVERE if len(quarantined) * 2 >= max(1, total_venues) else DEFCON_3_ELEVATED)
        elif reduce_only_venues:
            level = _worse_defcon(level, DEFCON_3_ELEVATED)
        elif degraded_venues:
            level = _worse_defcon(level, DEFCON_4_GUARDED)

        cap = DEFCON_BASE_CAP_MULTIPLIER[level]
        return {
            "pillar": "venue_sla",
            "status": "OK",
            "fail_closed": False,
            "fail_closed_code": None,
            "pillar_defcon": level,
            "cap_multiplier": cap,
            "global_routing_halt": global_halt,
            "healthy_venue_count": healthy_count,
            "total_venue_count": total_venues,
            "venues": sorted(venues_summary, key=lambda r: r["venue"]),
            "quarantined_venues": sorted(quarantined),
            "venue_quarantine_reasons": quarantined,
            "reduce_only_venues": sorted(reduce_only_venues - set(quarantined)),
            "degraded_venues": sorted(degraded_venues - set(quarantined) - reduce_only_venues),
            "stressed_venues": sorted(set(quarantined) | reduce_only_venues | degraded_venues),
            "drift_hard_blocked_venues": sorted(drift_blocked),
            "reasons": sorted(set(reasons)),
        }
    except RiskMeshPrivacyError:
        raise
    except (RiskMeshValidationError, ValueError, TypeError, KeyError) as exc:
        code = exc.code if isinstance(exc, RiskMeshValidationError) else "INVALID_TELEMETRY"
        return _fail_closed_pillar("venue_sla", code, str(exc))


# ---------------------------------------------------------------------------
# Pillar 6: Compliance Surveillance (Wash/Spoof/O4/STP/Hard Line 1)
# ---------------------------------------------------------------------------


def evaluate_surveillance_pillar(
    surveillance: SurveillanceInput | Mapping[str, Any] | None,
    *,
    now_ms: int,
    cfg: RiskMeshConfig = DEFAULT_CONFIG,
) -> dict[str, Any]:
    """Evaluate Pillar 6 (Compliance Surveillance); enforces Hard Line 1 & O4 self-defence."""
    now = _strict_int(now_ms, "now_ms")
    c = _validate_cfg(cfg)
    if surveillance is None:
        return _fail_closed_pillar("compliance_surveillance", "MISSING_TELEMETRY", "surveillance input missing")
    _assert_viewer_safe_input(surveillance)

    try:
        if isinstance(surveillance, Mapping) and surveillance.get("schema") == COMPLIANCE_SCHEMA:
            if not verify_compliance_snapshot(surveillance):
                raise RiskMeshValidationError("TAMPERED_SNAPSHOT", "compliance_surveillance snapshot digest mismatch")
            raw = evaluate_mesh_surveillance_overlay(surveillance)
        else:
            raw = _to_mapping(surveillance)

        ts_field = "timestamp_ms" if "timestamp_ms" in raw else "now_ms"
        if ts_field not in raw:
            raise RiskMeshValidationError("MISSING_TIMESTAMP", "surveillance missing timestamp_ms")
        ts = _validate_freshness(raw[ts_field], now, c.max_surveillance_age_ms, ts_field)

        verdict = str(raw.get("compliance_verdict", "CLEAR")).strip().upper()
        if verdict not in {"CLEAR", "REVIEW_REQUIRED", "ESCALATE_CRIT"}:
            raise RiskMeshValidationError("INVALID_VERDICT", f"unknown compliance_verdict {verdict!r}")

        wash_alerts = _strict_int(raw.get("wash_alerts", 0), "wash_alerts", min_val=0)
        spoofing_alerts = _strict_int(raw.get("spoofing_alerts", 0), "spoofing_alerts", min_val=0)
        marking_close_alerts = _strict_int(raw.get("marking_close_alerts", 0), "marking_close_alerts", min_val=0)
        three_plane_breaches = _strict_int(raw.get("three_plane_breaches", 0), "three_plane_breaches", min_val=0)
        rejections = _strict_int(raw.get("rejections", 0), "rejections", min_val=0)

        o4_raw = raw.get("o4_manipulation_alerts", raw.get("o4_alerts", ()))
        if isinstance(o4_raw, (str, bytes)) or not isinstance(o4_raw, Sequence):
            raise RiskMeshValidationError("INVALID_O4_ALERTS", "o4_manipulation_alerts must be a sequence")
        o4_venues: set[str] = set()
        o4_symbols: set[str] = set()
        for idx, item in enumerate(o4_raw):
            if not isinstance(item, Mapping):
                raise RiskMeshValidationError("INVALID_O4_ALERT", f"o4_manipulation_alerts[{idx}] must be a mapping")
            active = item.get("active", True)
            if type(active) is not bool:
                raise RiskMeshValidationError("INVALID_O4_ACTIVE", "O4 alert active must be bool")
            if not active:
                continue
            o4_venues.add(_norm_venue(item.get("venue", "hyperliquid"), f"o4[{idx}].venue"))
            o4_symbols.add(_norm_symbol(item.get("symbol", "UNKNOWN"), f"o4[{idx}].symbol"))

        for v in raw.get("o4_attacked_venues", ()):
            o4_venues.add(_norm_venue(v, "o4_attacked_venue"))
        for s in raw.get("o4_attacked_symbols", ()):
            o4_symbols.add(_norm_symbol(s, "o4_attacked_symbol"))

        stp_count = _strict_int(raw.get("self_trade_prevented_count", 0), "self_trade_prevented_count", min_val=0)
        stp_raw = raw.get("self_trade_prevented_events", ())
        if isinstance(stp_raw, (str, bytes)) or not isinstance(stp_raw, Sequence):
            raise RiskMeshValidationError("INVALID_STP_EVENTS", "self_trade_prevented_events must be a sequence")
        for idx, ev in enumerate(stp_raw):
            if not isinstance(ev, Mapping):
                raise RiskMeshValidationError("INVALID_STP_EVENT", f"self_trade_prevented_events[{idx}] must be a mapping")
            stp_count += _strict_int(ev.get("count", 1), f"stp[{idx}].count", min_val=1)

        hl1_raw = raw.get("hard_line_1_flags", ())
        if isinstance(hl1_raw, (str, bytes)) or not isinstance(hl1_raw, Sequence):
            raise RiskMeshValidationError("INVALID_HL1_FLAGS", "hard_line_1_flags must be a sequence")
        hl1_flags: list[str] = []
        for flag in hl1_raw:
            code = _norm_symbol(flag, "hard_line_1_flag")
            if code not in _HARD_LINE_1_CODES:
                raise RiskMeshValidationError("UNKNOWN_HL1_FLAG", f"unknown Hard Line 1 flag {code!r}")
            hl1_flags.append(code)

        blocked_raw = raw.get("blocked_venues", ())
        if isinstance(blocked_raw, (str, bytes)) or not isinstance(blocked_raw, Sequence):
            raise RiskMeshValidationError("INVALID_BLOCKED_VENUES", "blocked_venues must be a sequence")
        blocked_venues = {_norm_venue(v, "blocked_venue") for v in blocked_raw}
        for qv in raw.get("quarantined_venues", ()):
            blocked_venues.add(_norm_venue(qv, "quarantined_venue"))

        level = DEFCON_5_NOMINAL
        reasons: list[str] = []
        quarantined: dict[str, list[str]] = {}

        for bv in sorted(blocked_venues):
            quarantined.setdefault(bv, []).append("COMPLIANCE_BLOCKED_VENUE")
        for ov in sorted(o4_venues):
            quarantined.setdefault(ov, []).append("O4_SELF_DEFENCE_NO_HOLD")

        hl1_breach = bool(hl1_flags or wash_alerts > 0 or spoofing_alerts > 0 or marking_close_alerts > 0)
        if hl1_breach:
            level = DEFCON_1_LOCKDOWN
            reasons.append("HARD_LINE_1_LOCKDOWN")
            if wash_alerts > 0:
                reasons.append("WASH_TRADE_ALERT")
            if spoofing_alerts > 0:
                reasons.append("SPOOFING_LAYER_ALERT")
            if marking_close_alerts > 0:
                reasons.append("MARKING_THE_CLOSE_ALERT")
            reasons.extend(sorted(set(hl1_flags)))

        if three_plane_breaches > 0 or verdict == "ESCALATE_CRIT":
            level = DEFCON_1_LOCKDOWN
            reasons.append("THREE_PLANE_OR_CRIT_BREACH")

        if o4_venues or o4_symbols:
            level = _worse_defcon(level, DEFCON_2_SEVERE)
            reasons.append(APEX_SELF_DEFENCE_NO_HOLD)

        if verdict == "REVIEW_REQUIRED" or rejections > 0:
            level = _worse_defcon(level, DEFCON_3_ELEVATED)
            reasons.append("COMPLIANCE_REVIEW_REQUIRED")

        if stp_count >= 5:
            level = _worse_defcon(level, DEFCON_3_ELEVATED)
            reasons.append("SELF_TRADE_PREVENTION_ELEVATED")
        elif stp_count > 0:
            level = _worse_defcon(level, DEFCON_4_GUARDED)
            reasons.append("SELF_TRADE_PREVENTED")

        cap = DEFCON_BASE_CAP_MULTIPLIER[level]
        q_clean = {v: sorted(set(rs)) for v, rs in quarantined.items()}
        return {
            "pillar": "compliance_surveillance",
            "status": "OK",
            "fail_closed": False,
            "fail_closed_code": None,
            "timestamp_ms": ts,
            "pillar_defcon": level,
            "cap_multiplier": cap,
            "compliance_verdict": verdict,
            "hard_line_1_breach": hl1_breach,
            "hard_line_1_flags": sorted(set(hl1_flags)),
            "prohibits_price_pushing": PROHIBITS_PRICE_PUSHING,
            "wash_alerts": wash_alerts,
            "spoofing_alerts": spoofing_alerts,
            "marking_close_alerts": marking_close_alerts,
            "three_plane_breaches": three_plane_breaches,
            "rejections": rejections,
            "o4_manipulation_active": bool(o4_venues or o4_symbols),
            "o4_attacked_venues": sorted(o4_venues),
            "o4_attacked_symbols": sorted(o4_symbols),
            "self_trade_prevented_count": stp_count,
            "quarantined_venues": sorted(q_clean),
            "venue_quarantine_reasons": q_clean,
            "reduce_only_venues": [],
            "stressed_venues": sorted(q_clean),
            "reasons": sorted(set(reasons)),
        }
    except RiskMeshPrivacyError:
        raise
    except (RiskMeshValidationError, ValueError, TypeError, KeyError) as exc:
        code = exc.code if isinstance(exc, RiskMeshValidationError) else "INVALID_TELEMETRY"
        return _fail_closed_pillar("compliance_surveillance", code, str(exc))


# ---------------------------------------------------------------------------
# Joint 6-Pillar Mesh Snapshot & Verification
# ---------------------------------------------------------------------------


def build_unified_risk_credit_mesh_snapshot(
    *,
    now_ms: int,
    portfolio_risk: PortfolioRiskInput | Mapping[str, Any] | None,
    counterparty_credit: CounterpartyCreditInput | Sequence[CounterpartyTelemetry | Mapping[str, Any]] | Mapping[str, Any] | None,
    margin_tier: MarginTierInput | Mapping[str, Any] | Sequence[MarginTierInput | Mapping[str, Any]] | None,
    factor_hedge: FactorHedgeInput | Mapping[str, Any] | None,
    venue_sla: VenueSLAInput | Sequence[VenueProbeSample | Mapping[str, Any]] | Mapping[str, Any] | None,
    surveillance: SurveillanceInput | Mapping[str, Any] | None,
    cfg: RiskMeshConfig | None = None,
) -> dict[str, Any]:
    """Synchronize all 6 defense pillars into a single viewer-safe, tamper-evident mesh snapshot."""
    now = _strict_int(now_ms, "now_ms")
    c = _validate_cfg(cfg)

    p1 = evaluate_portfolio_risk_pillar(portfolio_risk, now_ms=now, cfg=c)
    p2 = evaluate_counterparty_credit_pillar(counterparty_credit, now_ms=now, cfg=c)
    p3 = evaluate_margin_tier_pillar(margin_tier, now_ms=now, cfg=c)
    p5 = evaluate_venue_sla_pillar(venue_sla, now_ms=now, cfg=c)
    p6 = evaluate_surveillance_pillar(surveillance, now_ms=now, cfg=c)

    # Merge preliminary venue quarantines before Factor Hedge routing
    venue_q_reasons: dict[str, set[str]] = {}
    for p in (p1, p2, p3, p5, p6):
        for v, rs in p.get("venue_quarantine_reasons", {}).items():
            venue_q_reasons.setdefault(v, set()).update(rs)
        for v in p.get("quarantined_venues", ()):
            venue_q_reasons.setdefault(v, set())

    cross_triggers: list[str] = []

    # Cross-pillar rule 1: Credit x SLA Liquidity Trap -> promote to full venue quarantine
    credit_stressed = set(p2.get("stressed_venues", ()))
    sla_stressed = set(p5.get("stressed_venues", ()))
    trap_venues = sorted(credit_stressed & sla_stressed)
    if c.credit_sla_trap_quarantine and trap_venues:
        cross_triggers.append("CREDIT_X_SLA_LIQUIDITY_TRAP")
        for tv in trap_venues:
            venue_q_reasons.setdefault(tv, set()).add("CREDIT_X_SLA_LIQUIDITY_TRAP")

    # Pillar 4 consumes the synchronized quarantine set so hedge legs NEVER touch quarantined/Drift venues
    p4 = evaluate_factor_hedge_pillar(
        factor_hedge,
        now_ms=now,
        quarantined_venues=sorted(venue_q_reasons),
        cfg=c,
    )

    all_pillars = {
        "portfolio_risk": p1,
        "counterparty_credit": p2,
        "margin_tier": p3,
        "factor_hedge": p4,
        "venue_sla": p5,
        "compliance_surveillance": p6,
    }

    fail_closed_pillars = sorted(name for name, res in all_pillars.items() if res["fail_closed"])
    drift_venues = sorted(
        set(p2.get("drift_hard_blocked_venues", ()))
        | set(p5.get("drift_hard_blocked_venues", ()))
        | {v for v, rs in venue_q_reasons.items() if "DRIFT_HARD_BLOCKED" in rs or is_drift_identifier(v)}
    )
    for dv in drift_venues:
        venue_q_reasons.setdefault(dv, set()).add("DRIFT_HARD_BLOCKED")

    reduce_only_venues = sorted(
        (
            set(p1.get("reduce_only_venues", ()))
            | set(p2.get("reduce_only_venues", ()))
            | set(p3.get("reduce_only_venues", ()))
            | set(p5.get("reduce_only_venues", ()))
            | set(p6.get("reduce_only_venues", ()))
        ) - set(venue_q_reasons)
    )
    o4_symbols = sorted(set(p6.get("o4_attacked_symbols", ())))

    # Compute joint mesh_defcon with compound cross-pillar escalation
    mesh_defcon = DEFCON_5_NOMINAL
    for res in all_pillars.values():
        mesh_defcon = _worse_defcon(mesh_defcon, res["pillar_defcon"])

    severe_or_worse = sum(1 for res in all_pillars.values() if DEFCON_RANK[res["pillar_defcon"]] <= DEFCON_RANK[DEFCON_2_SEVERE])
    elevated_or_worse = sum(1 for res in all_pillars.values() if DEFCON_RANK[res["pillar_defcon"]] <= DEFCON_RANK[DEFCON_3_ELEVATED])

    if len(fail_closed_pillars) >= 2:
        mesh_defcon = DEFCON_1_LOCKDOWN
        cross_triggers.append("MULTI_PILLAR_FAIL_CLOSED_LOCKDOWN")
    elif c.compound_severe_escalation and severe_or_worse >= 2:
        mesh_defcon = DEFCON_1_LOCKDOWN
        cross_triggers.append("MULTI_PILLAR_SEVERE_ESCALATION")
    elif elevated_or_worse >= 3:
        mesh_defcon = _worse_defcon(mesh_defcon, DEFCON_2_SEVERE)
        cross_triggers.append("MULTI_PILLAR_ELEVATED_CONFLUENCE")

    if trap_venues:
        mesh_defcon = _escalate_defcon(mesh_defcon, 1)

    if (
        DEFCON_RANK[p1["pillar_defcon"]] <= DEFCON_RANK[DEFCON_3_ELEVATED]
        and DEFCON_RANK[p3["pillar_defcon"]] <= DEFCON_RANK[DEFCON_3_ELEVATED]
    ):
        cross_triggers.append("RISK_X_MARGIN_CLIFF_AMPLIFICATION")
        mesh_defcon = _escalate_defcon(mesh_defcon, 1)

    req_hedge = p4["required_factor_hedge"]
    if req_hedge.get("gross_reduction_fallback_required"):
        cross_triggers.append("FACTOR_X_VENUE_QUARANTINE_UNHEDGED")
        mesh_defcon = _escalate_defcon(mesh_defcon, 1)

    with localcontext(_CTX):
        raw_cap = min(
            DEFCON_BASE_CAP_MULTIPLIER[mesh_defcon],
            *(res["cap_multiplier"] for res in all_pillars.values()),
        )
        if cross_triggers and raw_cap > _ZERO and mesh_defcon != DEFCON_1_LOCKDOWN:
            raw_cap = raw_cap * c.cross_pillar_discount
        if mesh_defcon == DEFCON_1_LOCKDOWN:
            raw_cap = _ZERO
        gross_cap = _q4(max(_ZERO, min(_ONE, raw_cap)))

        margin_haircut = p3.get("leverage_haircut_multiplier", p3["cap_multiplier"])
        eff_lev_haircut = _q4(min(margin_haircut, gross_cap))
        if "RISK_X_MARGIN_CLIFF_AMPLIFICATION" in cross_triggers and eff_lev_haircut > _ZERO:
            eff_lev_haircut = _q4(eff_lev_haircut * c.cross_pillar_discount)

    quarantined_clean = {v: sorted(rs) for v, rs in sorted(venue_q_reasons.items())}
    quarantined_list = sorted(quarantined_clean)
    as_of_utc = (_EPOCH + timedelta(milliseconds=now)).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"

    payload: dict[str, Any] = {
        "schema": SCHEMA,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
        "three_plane_isolated": THREE_PLANE_ISOLATED,
        "prohibits_price_pushing": PROHIBITS_PRICE_PUSHING,
        "now_ms": now,
        "as_of_utc": as_of_utc,
        "mesh_defcon": mesh_defcon,
        "global_gross_cap_multiplier": _fixed4_str(gross_cap),
        "effective_leverage_haircut": _fixed4_str(eff_lev_haircut),
        "quarantined_venues": quarantined_list,
        "venue_quarantine_reasons": quarantined_clean,
        "reduce_only_venues": reduce_only_venues,
        "o4_attacked_symbols": o4_symbols,
        "drift_hard_blocked_venues": drift_venues,
        "drift_executable_allowed": False,
        "required_factor_hedge": req_hedge,
        "cross_pillar_triggers": sorted(set(cross_triggers)),
        "fail_closed_pillars": fail_closed_pillars,
        "risk_reduction_immunity": {
            "reduce_only_allowed": True,
            "halt_allowed": True,
            "flatten_allowed": True,
        },
        "pillars": all_pillars,
        "summary": {
            "mesh_defcon": mesh_defcon,
            "global_gross_cap_multiplier": _fixed4_str(gross_cap),
            "effective_leverage_haircut": _fixed4_str(eff_lev_haircut),
            "quarantined_venue_count": len(quarantined_list),
            "reduce_only_venue_count": len(reduce_only_venues),
            "o4_attacked_symbol_count": len(o4_symbols),
            "drift_hard_blocked_count": len(drift_venues),
            "fail_closed_pillar_count": len(fail_closed_pillars),
            "cross_pillar_trigger_count": len(set(cross_triggers)),
            "hedge_required": bool(req_hedge["hedge_required"]),
            "new_risk_allowed": mesh_defcon != DEFCON_1_LOCKDOWN and gross_cap > _ZERO,
            "reduce_only_always_allowed": True,
        },
    }
    canonical_payload = _canonicalize(payload)
    canonical_payload["snapshot_sha256"] = _sha256_canonical(canonical_payload)
    return canonical_payload


def _check_verified_tree(obj: Any) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            if _is_forbidden_key(k):
                raise RiskMeshPrivacyError("forbidden key in snapshot")
            _check_verified_tree(v)
    elif isinstance(obj, list):
        for item in obj:
            _check_verified_tree(item)
    elif isinstance(obj, str):
        if _ADDRESS_RE.search(obj) or _URL_RE.search(obj) or _PRIVATE_PATH_RE.search(obj):
            raise RiskMeshPrivacyError("unmasked address, URL, or private path in snapshot")
    elif obj is not None and type(obj) not in (bool, int):
        raise RiskMeshValidationError("NON_CANONICAL_VALUE", "unexpected JSON value type in snapshot")


def verify_unified_risk_credit_mesh_snapshot(snapshot: Any) -> bool:
    """Verify schema, viewer-safety, Drift lock, dry-run flags, and canonical SHA-256 digest."""
    if not isinstance(snapshot, Mapping) or set(snapshot.keys()) != _SNAPSHOT_TOP_KEYS:
        return False
    if (
        snapshot.get("schema") != SCHEMA
        or snapshot.get("paper_shadow_only") is not True
        or snapshot.get("live_order_capable") is not False
        or snapshot.get("execution_mode") != EXECUTION_MODE
        or snapshot.get("three_plane_isolated") is not True
        or snapshot.get("prohibits_price_pushing") is not True
        or snapshot.get("drift_executable_allowed") is not False
    ):
        return False
    if snapshot.get("mesh_defcon") not in DEFCON_RANK:
        return False
    immunity = snapshot.get("risk_reduction_immunity")
    if not isinstance(immunity, Mapping) or not (
        immunity.get("reduce_only_allowed") is True
        and immunity.get("halt_allowed") is True
        and immunity.get("flatten_allowed") is True
    ):
        return False
    claimed = snapshot.get("snapshot_sha256")
    if not isinstance(claimed, str) or not _SHA256_RE.fullmatch(claimed):
        return False
    req_hedge = snapshot.get("required_factor_hedge")
    if not isinstance(req_hedge, Mapping) or req_hedge.get("dry_run_only") is not True or req_hedge.get("requires_owner_approval") is not True:
        return False
    legs = req_hedge.get("proposed_legs")
    if not isinstance(legs, list) or any(
        not isinstance(leg, Mapping)
        or leg.get("dry_run_only") is not True
        or leg.get("requires_owner_approval") is not True
        or is_drift_identifier(leg.get("venue", ""))
        for leg in legs
    ):
        return False
    try:
        _strict_int(snapshot["now_ms"], "now_ms")
        _strict_decimal(snapshot["global_gross_cap_multiplier"], "global_gross_cap_multiplier", minimum=_ZERO, maximum=_ONE)
        _check_verified_tree(dict(snapshot))
        expected = _sha256_canonical(snapshot)
    except (RiskMeshValidationError, RiskMeshPrivacyError, ValueError, TypeError, RecursionError):
        return False
    return hmac.compare_digest(claimed, expected)


# ---------------------------------------------------------------------------
# Synchronized Action Gate (Risk Reductions NEVER Blocked)
# ---------------------------------------------------------------------------


def evaluate_risk_mesh_action_gate(
    snapshot: Mapping[str, Any] | None,
    *,
    action: str = "OPEN_RISK",
    venue: str | None = None,
    symbol: str | None = None,
    notional_usd: Decimal | int | str | None = None,
    reduce_only: bool = False,
    is_hedge: bool = False,
    live: bool = False,
) -> dict[str, Any]:
    """Gate a proposed portfolio/execution action against the unified 6-pillar defense mesh.

    Non-negotiable invariants:
      1. ``live=True`` is ALWAYS hard-blocked (``RiskMeshLiveBlockedError``).
      2. ``reduce_only=True`` OR ``action in {"REDUCE_ONLY", "HALT", "FLATTEN", "CLOSE",
         "EMERGENCY_FLATTEN", "DELEVERAGE"}`` is ALWAYS ``allowed=True`` with full unthrottled
         capacity (``effective_cap_multiplier="1.0000"``), even under ``DEFCON_1_LOCKDOWN``,
         venue quarantine, Drift hard-block, O4 alerts, or invalid/missing snapshots!
      3. New risk openings fail closed on invalid/tampered snapshots, Drift venues/symbols,
         quarantined/reduce-only venues, O4-attacked symbols, or ``DEFCON_1_LOCKDOWN``.
    """
    if type(live) is not bool:
        raise RiskMeshValidationError("INVALID_LIVE_FLAG", "live must be a boolean")
    if live:
        raise RiskMeshLiveBlockedError(
            "LIVE ORDER EXECUTION HARD-BLOCKED: apex.unified_risk_credit_mesh is PAPER_SHADOW_ONLY."
        )
    if type(reduce_only) is not bool or type(is_hedge) is not bool:
        raise RiskMeshValidationError("INVALID_BOOL_FLAG", "reduce_only and is_hedge must be booleans")

    act = str(action).strip().upper() if isinstance(action, str) and action.strip() else "UNKNOWN"
    v_norm = _norm_venue(venue) if venue is not None else None
    s_norm = _norm_symbol(symbol) if symbol is not None else None
    req_notional = None if notional_usd is None else _strict_decimal(notional_usd, "notional_usd", minimum=_ZERO)

    # Invariant 2: Risk reductions & emergency halts/flattens are NEVER blocked
    if reduce_only or act in RISK_REDUCTION_ACTIONS:
        return {
            "action": act,
            "venue": v_norm,
            "symbol": s_norm,
            "allowed": True,
            "reduce_only": True,
            "risk_reduction_exempt": True,
            "mesh_defcon": snapshot.get("mesh_defcon", "UNKNOWN_FAIL_CLOSED") if isinstance(snapshot, Mapping) else "UNKNOWN_FAIL_CLOSED",
            "effective_cap_multiplier": "1.0000",
            "scaled_notional_usd": None if req_notional is None else _dec_str(_q2(req_notional)),
            "reason": "RISK_REDUCTION_NEVER_BLOCKED",
            "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE,
        }

    # Invariant 3: Fail closed on unverified/missing/tampered snapshot for non-reduction actions
    if not verify_unified_risk_credit_mesh_snapshot(snapshot):
        return {
            "action": act,
            "venue": v_norm,
            "symbol": s_norm,
            "allowed": False,
            "reduce_only": False,
            "risk_reduction_exempt": False,
            "mesh_defcon": DEFCON_1_LOCKDOWN,
            "effective_cap_multiplier": "0.0000",
            "scaled_notional_usd": None if req_notional is None else "0",
            "reason": "FAIL_CLOSED_INVALID_OR_TAMPERED_SNAPSHOT",
            "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE,
        }

    assert snapshot is not None
    mesh_defcon = str(snapshot["mesh_defcon"])
    cap_mult = _strict_decimal(snapshot["global_gross_cap_multiplier"], "global_gross_cap_multiplier", minimum=_ZERO, maximum=_ONE)
    quarantined = set(snapshot["quarantined_venues"])
    ro_venues = set(snapshot["reduce_only_venues"])
    o4_syms = set(snapshot["o4_attacked_symbols"])

    if act not in RISK_ADDITION_ACTIONS:
        return {
            "action": act,
            "venue": v_norm,
            "symbol": s_norm,
            "allowed": False,
            "reduce_only": False,
            "risk_reduction_exempt": False,
            "mesh_defcon": mesh_defcon,
            "effective_cap_multiplier": "0.0000",
            "scaled_notional_usd": None if req_notional is None else "0",
            "reason": "FAIL_CLOSED_UNKNOWN_ACTION",
            "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE,
        }

    # Unconditional Drift hard-block for new risk (including factor hedges!)
    if (venue is not None and is_drift_identifier(venue)) or (symbol is not None and is_drift_identifier(symbol)):
        return {
            "action": act,
            "venue": v_norm,
            "symbol": s_norm,
            "allowed": False,
            "reduce_only": False,
            "risk_reduction_exempt": False,
            "mesh_defcon": mesh_defcon,
            "effective_cap_multiplier": "0.0000",
            "scaled_notional_usd": None if req_notional is None else "0",
            "reason": "DRIFT_HARD_BLOCKED",
            "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE,
        }

    if v_norm is not None and v_norm in quarantined:
        return {
            "action": act,
            "venue": v_norm,
            "symbol": s_norm,
            "allowed": False,
            "reduce_only": False,
            "risk_reduction_exempt": False,
            "mesh_defcon": mesh_defcon,
            "effective_cap_multiplier": "0.0000",
            "scaled_notional_usd": None if req_notional is None else "0",
            "reason": "VENUE_QUARANTINED",
            "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE,
        }

    if s_norm is not None and s_norm in o4_syms:
        return {
            "action": act,
            "venue": v_norm,
            "symbol": s_norm,
            "allowed": False,
            "reduce_only": False,
            "risk_reduction_exempt": False,
            "mesh_defcon": mesh_defcon,
            "effective_cap_multiplier": "0.0000",
            "scaled_notional_usd": None if req_notional is None else "0",
            "reason": APEX_SELF_DEFENCE_NO_HOLD,
            "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE,
        }

    if v_norm is not None and v_norm in ro_venues:
        return {
            "action": act,
            "venue": v_norm,
            "symbol": s_norm,
            "allowed": False,
            "reduce_only": False,
            "risk_reduction_exempt": False,
            "mesh_defcon": mesh_defcon,
            "effective_cap_multiplier": "0.0000",
            "scaled_notional_usd": None if req_notional is None else "0",
            "reason": "VENUE_REDUCE_ONLY",
            "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE,
        }

    # Explicit variance-reducing factor hedges on clean venues remain permitted up to DEFCON_2_SEVERE
    if (is_hedge or act == "FACTOR_HEDGE") and mesh_defcon != DEFCON_1_LOCKDOWN:
        hedge_mult = max(cap_mult, _D("0.2500")) if snapshot["required_factor_hedge"]["hedge_required"] else cap_mult
        with localcontext(_CTX):
            scaled = None if req_notional is None else _dec_str(_q2(req_notional * hedge_mult))
        return {
            "action": act,
            "venue": v_norm,
            "symbol": s_norm,
            "allowed": hedge_mult > _ZERO,
            "reduce_only": False,
            "risk_reduction_exempt": False,
            "mesh_defcon": mesh_defcon,
            "effective_cap_multiplier": _fixed4_str(hedge_mult),
            "scaled_notional_usd": scaled,
            "reason": "ALLOWED_RISK_REDUCING_FACTOR_HEDGE" if hedge_mult > _ZERO else "DEFCON_1_LOCKDOWN",
            "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE,
        }

    if mesh_defcon == DEFCON_1_LOCKDOWN or cap_mult == _ZERO:
        return {
            "action": act,
            "venue": v_norm,
            "symbol": s_norm,
            "allowed": False,
            "reduce_only": False,
            "risk_reduction_exempt": False,
            "mesh_defcon": mesh_defcon,
            "effective_cap_multiplier": "0.0000",
            "scaled_notional_usd": None if req_notional is None else "0",
            "reason": "DEFCON_1_LOCKDOWN",
            "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE,
        }

    with localcontext(_CTX):
        scaled = None if req_notional is None else _dec_str(_q2(req_notional * cap_mult))
    return {
        "action": act,
        "venue": v_norm,
        "symbol": s_norm,
        "allowed": True,
        "reduce_only": False,
        "risk_reduction_exempt": False,
        "mesh_defcon": mesh_defcon,
        "effective_cap_multiplier": _fixed4_str(cap_mult),
        "scaled_notional_usd": scaled,
        "reason": f"ALLOWED_CAPPED_{mesh_defcon}",
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
    }


# ---------------------------------------------------------------------------
# Offline Sample Timeline, Digest Series & Mandatory Causality Proof
# ---------------------------------------------------------------------------


def build_offline_sample_risk_mesh_timeline(
    base_now_ms: int = SAMPLE_NOW_MS,
    steps: int = 6,
) -> list[dict[str, Any]]:
    """Deterministic multi-step offline timeline covering nominal -> guarded -> elevated -> severe."""
    base = _strict_int(base_now_ms, "base_now_ms", min_val=1)
    n = _strict_int(steps, "steps", min_val=2, max_val=64)
    timeline: list[dict[str, Any]] = []
    for k in range(n):
        now = base + k * 60_000
        var99 = _D("1.40") + _D(k) * _D("0.75")
        es99 = var99 + _D("0.80")
        dd_vel = _D("0.40") + _D(k) * _D("0.55")
        stress = _D("6.00") + _D(k) * _D("3.50")
        btc_beta = _D("0.10") + _D(k) * _D("0.08")
        ack_p99 = _D("140") + _D(k) * _D("260")
        cliff_dist = max(_D("6"), _D("45") - _D(k) * _D("7"))
        margin_buf = max(_D("12"), _D("55") - _D(k) * _D("8"))

        timeline.append({
            "now_ms": now,
            "portfolio_risk": PortfolioRiskInput(
                timestamp_ms=now - 1_000,
                var_95_pct=var99 - _D("0.40"),
                var_99_pct=var99,
                es_99_pct=es99,
                dd_velocity_pct_per_day=dd_vel,
                stress_loss_pct=stress,
                survived_crises_count=7 if k < 4 else 6,
                crises_total=7,
                risk_grade="A" if k < 2 else ("B" if k < 4 else "C"),
            ),
            "counterparty_credit": CounterpartyCreditInput(
                timestamp_ms=now - 2_000,
                total_fund_nav_usd=_D("1000000"),
                counterparties=(
                    CounterpartyVenueCreditRow(
                        venue="hyperliquid",
                        custody_type="SELF_CUSTODY_ONCHAIN",
                        nav_exposure_usd=_D("250000"),
                        por_coverage_ratio=_D("1.15"),
                        clean_reserve_pct=_D("100"),
                        outflow_24h_pct=_D("1.0") + _D(k) * _D("0.5"),
                        withdrawal_latency_min=_D("2"),
                        withdrawals_halted=False,
                        timestamp_ms=now - 2_000,
                    ),
                    CounterpartyVenueCreditRow(
                        venue="binance",
                        custody_type="CEX_CUSTODIAL",
                        nav_exposure_usd=_D("200000"),
                        por_coverage_ratio=_D("1.12"),
                        clean_reserve_pct=_D("96"),
                        outflow_24h_pct=_D("1.5") + _D(k) * _D("1.2"),
                        withdrawal_latency_min=_D("5") + _D(k) * _D("4"),
                        withdrawals_halted=False,
                        timestamp_ms=now - 2_000,
                    ),
                ),
                contagion_solvency_grade="RESILIENT",
            ),
            "margin_tier": MarginTierInput(
                timestamp_ms=now - 1_000,
                symbol="BTC",
                venue="hyperliquid",
                position_notional_usd=_D("150000") + _D(k) * _D("20000"),
                max_single_position_usd=_D("2000000"),
                tier_cliff_distance_pct=cliff_dist,
                margin_buffer_pct=margin_buf,
                leverage_utilization_pct=_D("35") + _D(k) * _D("8"),
                oi_utilization=_D("0.40") + _D(k) * _D("0.08"),
                worst_survival_grade="SAFE" if k < 3 else "WATCH",
            ),
            "factor_hedge": FactorHedgeInput(
                timestamp_ms=now - 1_000,
                gross_notional_usd=_D("450000"),
                factor_exposures={
                    "BTC_BETA": btc_beta,
                    "ETH_BETA": _D("0.08") + _D(k) * _D("0.03"),
                    "ALT_BETA": _D("-0.05"),
                    "EQUITY_BETA": _D("0.04"),
                },
                factor_variance_share_pct=_D("30") + _D(k) * _D("6"),
                available_hedge_venues=("hyperliquid", "binance"),
            ),
            "venue_sla": VenueSLAInput(
                timestamp_ms=now - 1_000,
                venues=(
                    VenueSLARow(
                        venue="hyperliquid",
                        timestamp_ms=now - 1_000,
                        state=SLA_PRIMARY,
                        score=_D("96") - _D(k) * _D("2"),
                        reject_rate_pct=_D("0.1") * _D(k),
                        rest_rtt_p99_ms=ack_p99,
                        ws_rtt_p99_ms=_D("90") + _D(k) * _D("40"),
                        order_ack_p99_ms=ack_p99,
                        ws_uptime_pct=_D("100"),
                        ws_connected=True,
                    ),
                    VenueSLARow(
                        venue="binance",
                        timestamp_ms=now - 1_000,
                        state=SLA_PRIMARY if k < 4 else SLA_DEGRADED,
                        score=_D("94") - _D(k) * _D("4"),
                        reject_rate_pct=_D("0.2") * _D(k),
                        rest_rtt_p99_ms=ack_p99 + _D("80"),
                        ws_rtt_p99_ms=_D("110") + _D(k) * _D("50"),
                        order_ack_p99_ms=ack_p99 + _D("120"),
                        ws_uptime_pct=_D("100") - _D(k) * _D("0.3"),
                        ws_connected=True,
                    ),
                ),
            ),
            "surveillance": SurveillanceInput(
                timestamp_ms=now - 1_000,
                compliance_verdict="CLEAR",
                wash_alerts=0,
                spoofing_alerts=0,
                marking_close_alerts=0,
                three_plane_breaches=0,
                rejections=0,
            ),
        })
    return timeline


def build_offline_sample_risk_mesh_snapshot(now_ms: int = SAMPLE_NOW_MS) -> dict[str, Any]:
    """Build a single deterministic offline sample `apex.unified_risk_credit_mesh.v1` snapshot."""
    frame = build_offline_sample_risk_mesh_timeline(now_ms, steps=2)[0]
    return build_unified_risk_credit_mesh_snapshot(**frame)


def risk_mesh_digest_series(
    frames: Sequence[Mapping[str, Any]],
    *,
    cfg: RiskMeshConfig | None = None,
) -> list[int]:
    """Return one causal 256-bit integer SHA-256 per frame (frame i depends strictly on [0, i])."""
    c = _validate_cfg(cfg)
    digests: list[int] = []
    prev_ts = -1
    for frame in frames:
        try:
            if not isinstance(frame, Mapping):
                raise RiskMeshValidationError("INVALID_FRAME", "frame must be a mapping")
            now = _strict_int(frame.get("now_ms"), "now_ms", min_val=prev_ts + 1)
            snap = build_unified_risk_credit_mesh_snapshot(
                now_ms=now,
                portfolio_risk=frame.get("portfolio_risk"),
                counterparty_credit=frame.get("counterparty_credit"),
                margin_tier=frame.get("margin_tier"),
                factor_hedge=frame.get("factor_hedge"),
                venue_sla=frame.get("venue_sla"),
                surveillance=frame.get("surveillance"),
                cfg=c,
            )
            prev_ts = now
            digests.append(int(snap["snapshot_sha256"], 16))
        except RiskMeshPrivacyError:
            raise
        except RiskMeshValidationError as exc:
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
    out = copy.deepcopy(dict(frame))
    out["now_ms"] = new_now_ms
    bump = _D("-0.50") if negate else (_D(str(rng.randint(1, 4))) if mutate else _ZERO)

    pr = out.get("portfolio_risk")
    if isinstance(pr, PortfolioRiskInput):
        new_var99 = max(_D("0.50"), pr.var_99_pct + bump)
        out["portfolio_risk"] = replace(
            pr,
            timestamp_ms=new_now_ms - 1_000,
            var_95_pct=max(_D("0.10"), new_var99 - _D("0.40")),
            var_99_pct=new_var99,
            es_99_pct=new_var99 + _D("0.80"),
            dd_velocity_pct_per_day=max(_ZERO, pr.dd_velocity_pct_per_day + abs(bump)),
            stress_loss_pct=min(_D("99"), max(_ZERO, pr.stress_loss_pct + abs(bump) * _D("2"))),
        )

    cc = out.get("counterparty_credit")
    if isinstance(cc, CounterpartyCreditInput):
        new_rows = []
        for row in cc.counterparties:
            if isinstance(row, CounterpartyVenueCreditRow):
                new_rows.append(replace(
                    row,
                    timestamp_ms=new_now_ms - 2_000,
                    outflow_24h_pct=min(_HUNDRED, max(_ZERO, row.outflow_24h_pct + abs(bump))),
                ))
            else:
                new_rows.append(row)
        if mutate and not negate:
            new_rows.append(CounterpartyVenueCreditRow(
                venue="drift_v2",
                custody_type="SELF_CUSTODY_ONCHAIN",
                nav_exposure_usd=_D("50000"),
                por_coverage_ratio=_D("1.20"),
                clean_reserve_pct=_D("100"),
                outflow_24h_pct=_ZERO,
                withdrawal_latency_min=_ZERO,
                withdrawals_halted=False,
                timestamp_ms=new_now_ms - 2_000,
                program_id=DRIFT_PROGRAM_ID,
            ))
        out["counterparty_credit"] = replace(cc, timestamp_ms=new_now_ms - 2_000, counterparties=tuple(new_rows))

    mt = out.get("margin_tier")
    if isinstance(mt, MarginTierInput):
        out["margin_tier"] = replace(
            mt,
            timestamp_ms=new_now_ms - 1_000,
            tier_cliff_distance_pct=min(_HUNDRED, max(_D("1"), mt.tier_cliff_distance_pct - abs(bump))),
            margin_buffer_pct=min(_HUNDRED, max(_D("2"), mt.margin_buffer_pct - abs(bump))),
        )

    fh = out.get("factor_hedge")
    if isinstance(fh, FactorHedgeInput):
        new_exp = {
            k: (-v if negate else (v + bump / _D("10") if mutate else v))
            for k, v in fh.factor_exposures.items()
        }
        out["factor_hedge"] = replace(fh, timestamp_ms=new_now_ms - 1_000, factor_exposures=new_exp)

    sla = out.get("venue_sla")
    if isinstance(sla, VenueSLAInput):
        new_vs = []
        for row in sla.venues:
            if isinstance(row, VenueSLARow):
                new_vs.append(replace(
                    row,
                    timestamp_ms=new_now_ms - 1_000,
                    order_ack_p99_ms=max(_D("50"), row.order_ack_p99_ms + abs(bump) * _D("150")),
                ))
            else:
                new_vs.append(row)
        out["venue_sla"] = replace(sla, timestamp_ms=new_now_ms - 1_000, venues=tuple(new_vs))

    surv = out.get("surveillance")
    if isinstance(surv, SurveillanceInput):
        out["surveillance"] = replace(surv, timestamp_ms=new_now_ms - 1_000)

    return out


def prove_risk_mesh_causality(
    frames: Sequence[Mapping[str, Any]] | None = None,
    *,
    cuts: Sequence[int] | None = None,
    seed: int = 0,
    cfg: RiskMeshConfig | None = None,
    fn: Callable[[Sequence[Mapping[str, Any]]], Sequence[int]] | None = None,
) -> dict[str, Any]:
    """Prove bit-for-bit prefix_sha256 causal invariance across 5 future-suffix counterfactuals."""
    rows = list(build_offline_sample_risk_mesh_timeline() if frames is None else frames)
    if len(rows) < 2:
        raise RiskMeshValidationError("INSUFFICIENT_FRAMES", "prove_risk_mesh_causality requires >= 2 frames")
    seed_i = _strict_int(seed, "seed", min_val=0)
    boundaries = (
        list(range(1, len(rows)))
        if cuts is None
        else sorted({_strict_int(idx, "cut", min_val=1, max_val=len(rows) - 1) for idx in cuts})
    )
    if not boundaries:
        raise RiskMeshValidationError("INVALID_CUTS", "at least one cut in [1, n-1] is required")

    signal_fn: Callable[[Sequence[Mapping[str, Any]]], Sequence[int]] = (
        fn if fn is not None else (lambda seq: risk_mesh_digest_series(seq, cfg=cfg))
    )
    baseline = list(signal_fn(rows))
    if len(baseline) != len(rows):
        raise RiskMeshValidationError("LENGTH_MISMATCH", "signal_fn output length must equal input length")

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
                _retime_and_mutate_frame(fr, cut_ts + idx * 60_000, rng, mutate=mutate, negate=negate)
                for idx, fr in enumerate(seq, start=1)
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
                    "causal_ok": False,
                    "prefix_sha256": prefix_hashes,
                    "cut": cut,
                    "perturbation": pname,
                    "offending_index": offending,
                    "actual_sha256": _prefix_sha256(observed),
                    "cuts_checked": len(prefix_hashes),
                    "perturbations_checked": perturbation_names,
                }

    # Explicit future-timestamp leak probe on frame 0: must fail closed rather than accept future data
    probe_frame = copy.deepcopy(dict(rows[0]))
    probe_now = int(probe_frame["now_ms"])
    if isinstance(probe_frame.get("portfolio_risk"), PortfolioRiskInput):
        probe_frame["portfolio_risk"] = replace(probe_frame["portfolio_risk"], timestamp_ms=probe_now + 1)
    else:
        probe_frame["portfolio_risk"] = {
            "timestamp_ms": probe_now + 1,
            "var_95_pct": _D("1"),
            "var_99_pct": _D("2"),
            "es_99_pct": _D("3"),
            "dd_velocity_pct_per_day": _ZERO,
            "stress_loss_pct": _D("5"),
        }
    probe_snap = build_unified_risk_credit_mesh_snapshot(
        now_ms=probe_now,
        portfolio_risk=probe_frame.get("portfolio_risk"),
        counterparty_credit=probe_frame.get("counterparty_credit"),
        margin_tier=probe_frame.get("margin_tier"),
        factor_hedge=probe_frame.get("factor_hedge"),
        venue_sla=probe_frame.get("venue_sla"),
        surveillance=probe_frame.get("surveillance"),
        cfg=cfg,
    )
    future_probe_failed_closed = (
        probe_snap["pillars"]["portfolio_risk"]["fail_closed"] is True
        and probe_snap["pillars"]["portfolio_risk"]["fail_closed_code"] == "FUTURE_TELEMETRY"
    )

    return {
        "passed": bool(future_probe_failed_closed),
        "causal_ok": bool(future_probe_failed_closed),
        "prefix_sha256": prefix_hashes,
        "offending_index": None,
        "cuts_checked": len(prefix_hashes),
        "perturbations_checked": perturbation_names,
        "future_timestamp_probe_failed_closed": future_probe_failed_closed,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build offline Wave 30-A unified risk-credit defense mesh snapshot.")
    parser.add_argument("--offline-sample", action="store_true", help="emit deterministic sample snapshot JSON")
    parser.add_argument("--prove-causality", action="store_true", help="run prefix_sha256 causality proof")
    args = parser.parse_args(argv)
    if args.prove_causality:
        print(json.dumps(prove_risk_mesh_causality(), sort_keys=True, indent=2))
        return 0
    if args.offline_sample:
        print(json.dumps(build_offline_sample_risk_mesh_snapshot(), sort_keys=True, indent=2))
        return 0
    parser.error("specify --offline-sample or --prove-causality")
    return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
