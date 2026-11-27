"""Offline Multi-Chain Zero-Capital Gas-Float, Infra-Budget & 14-Day Meta-Allocator (Wave 15-D).

Pure **Lane A** research, allocation, and safety-orchestration engine
(``PAPER_SHADOW_ONLY = True``, ``LIVE_ORDER_CAPABLE = False``,
``COLLATERAL_BUDGET_USD = Decimal("0")``).

This module NEVER imports ``apex.live``, NEVER touches private keys, signing
libraries, wallets, or network sockets, and NEVER reads wall-clock time
(explicit ``now_ms: int`` required everywhere). All financial, gas-float,
infra-burn, ratio, and conservation math uses exact 60-digit ``decimal.Decimal``
inside an isolated context trapping ``InvalidOperation``, ``DivisionByZero``,
and ``Overflow``.

Engine Capabilities & Mathematical Specification
------------------------------------------------
1. **Multi-Chain Zero-Capital Gas-Float & Infra-Budget Optimizer
   (``allocate_zero_cap_fleet``):**
   Allocates finite launch/monthly budgets (e.g., ``$200`` Monday solo tier,
   ``$500`` Week-2 multi-chain tier, ``$1,000`` full fleet tier) across APEX's
   7 zero-collateral extraction systems:
     - **HyperEVM** (``HYPE`` gas: Arb + WOOFi + Morpho + HyperLend + Felix)
     - **Avalanche** (``AVAX`` gas: PGA Arb + Aave V3)
     - **X Layer** (``OKB`` gas: Morpho 0-bp + Aave V3 + UniV3)
     - **Flare** (``FLR`` gas: FTSOv2 Morpho + SparkDEX / Enosys)
     - **Plasma** (``XPL``/zero-gas passive ``$425M`` Aave V3 crash watchdog)
     - **Sui** (``SUI`` gas: Zero-Contract PTBs — DeepBook V3 + Current /
       Suilend / NAVI / Bucket V2 + instant-unstake LSTs)
     - **Quiet-Day Suite** (``ETH/ARB`` gas: Curve LlamaLend + Avantis Base +
       Euler FeeFlow + Pendle + Compound V3 absorption)
   - Enforces **Zero Collateral** (``collateral_required_usd == 0`` for every
     selected system when ``zero_collateral_only=True``).
   - Enforces **Crash-Day Gas-Surge Reserve**: every funded liquidation chain
     holds ``allocated_gas_usd >= crash_surge_multiplier * normal_daily_gas_usd``
     with ``crash_surge_multiplier >= Decimal("3")`` (fail closed if ``< 3``),
     ensuring a ``-20%`` crash cascade never starves of gas mid-liquidation.
   - Solves exact 0/1 branch-and-bound budget knapsack (up to 24 venues, with
     deterministic efficiency-greedy fallback beyond 24) maximizing total
     risk-adjusted daily EV (``expected_daily_net_usd + expected_tail_daily_usd``).
   - Guarantees **bit-for-bit USD conservation**:
     ``allocated_infra_usd + allocated_gas_usd + unallocated_reserve_usd == total_budget_usd``.

2. **14-Day Empirical Keep / Pause / Rotate Discipline
   (``evaluate_14d_venue_discipline``):**
   Evaluates realized 14-day net profit against 14-day amortized monthly infra
   burn (``infra_cost_14d = monthly_infra_usd * eval_days / month_days``) using
   exact rational cross-multiplication (zero boundary rounding error):
   - ``KEEP_AND_SCALE``: active venue with
     ``realized_14d_net_usd >= 2.0 * infra_cost_14d``,
     ``rpc_reliability_pct >= 99.0``, and ``revert_gas_ratio <= max_revert_gas_ratio``.
   - ``WATCH_PASSIVE``: crash-convexity watchdog (e.g., Plasma) whose monthly
     quiet-day burn is ``<= $90/mo``, annualized tail EV justifies burn
     (``expected_annual_tail_ev_usd >= watchdog_min_tail_ev_multiple * monthly_infra_usd * 12``),
     RPC reliability ``>= 99%``, and revert-gas ratio ``<= cap`` — exempt from
     the active-arb ``1.5x`` quiet-day kill floor.
   - ``HOLD_AND_TUNE``: active venue clearing the ``1.5x`` survival floor and
     revert-gas cap, but either in the ``[1.5x, 2.0x)`` hysteresis band or
     awaiting RPC reliability recovery to ``>= 99%`` before scaling.
   - ``PAUSE_AND_ROTATE``: active venue with
     ``realized_14d_net_usd < 1.5 * infra_cost_14d`` OR
     ``revert_gas_ratio > max_revert_gas_ratio`` (or non-compliant watchdog).
     Automatically pools freed monthly VPS/RPC infra budget and reallocates it
     to the highest-ranked affordable queued venue(s), preserving exact USD
     conservation:
     ``total_reallocated_monthly_infra_usd + unassigned_freed_monthly_infra_usd == total_freed_monthly_infra_usd``.

3. **Global Cross-Chain Revert-Gas Circuit Breaker
   (``check_global_revert_breaker``):**
   Enforces BOTH:
   - Per-chain rolling 1h revert-gas cap (default ``$5.00/h``, optional
     per-chain overrides) AND hard-safety fault halt (``TIMEOUT_STUCK``,
     ``AMBIGUOUS_SEND``, ``NONCE_COLLISION``).
   - Portfolio-wide rolling 24h revert-gas cap (default ``$25.00/day`` across
     all chains combined).
   Immediately isolates and halts degraded chains (``PARTIAL_CHAIN_HALT``)
   while allowing healthy uncorrelated chains to keep printing, and trips a
   full portfolio halt (``HALT_PORTFOLIO_24H_CAP``) if combined 24h revert gas
   reaches the portfolio ceiling.

4. **Deterministic Meta-Orchestrator, Tamper-Evident Sealing, Causality Proof & CLI:**
   - ``run_meta_orchestrator(...)`` produces a canonical, host-path-free,
     address-masked report sealed with ``report_sha256`` verified in constant
     time by ``verify_meta_report(...)``.
   - ``meta_orchestrator_causal_series(...)`` + ``prove_causality(...)`` prove
     ``prefix_sha256`` invariance across all 5 counterfactual suffix mutations
     (``truncate``, ``shuffle``, ``reverse``, ``negate``, ``perturb``).
   - Atomic CLI:
     ``python -m apex.zero_cap_meta_orchestrator --offline-sample --out state/zero_cap_meta_orchestrator.json``
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import random
import re
from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, fields, is_dataclass
from decimal import (
    ROUND_HALF_EVEN,
    Context,
    Decimal,
    DivisionByZero,
    InvalidOperation,
    Overflow,
    localcontext,
)
from numbers import Integral
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

# ---------------------------------------------------------------------------
# Module-level Lane A boundary & schema constants
# ---------------------------------------------------------------------------

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
EXECUTION_MODE = "PAPER_SHADOW_ONLY"
THREE_PLANE_ISOLATED = True
COLLATERAL_BUDGET_USD = Decimal("0")
SCHEMA = "apex.zero_cap_meta_orchestrator.v1"

SAMPLE_NOW_MS = 1_795_737_600_000  # 2026-11-27T00:00:00Z
_MAX_EPOCH_MS = 253_402_300_799_999

_D = Decimal
_ZERO = _D("0")
_ONE = _D("1")
_HUNDRED = _D("100")
_DAYS_PER_YEAR = _D("365")
_JSON_QUANTUM = _D("1e-18")
_MAX_VENUES = 512
_MAX_EVENTS = 100_000
_MAX_EXACT_KNAPSACK = 24
_MAX_BNB_NODES = 200_000

_CTX = Context(
    prec=60,
    rounding=ROUND_HALF_EVEN,
    Emax=999_999,
    Emin=-999_999,
    traps=[InvalidOperation, DivisionByZero, Overflow],
)
_JSON_CTX = Context(
    prec=80,
    rounding=ROUND_HALF_EVEN,
    Emax=999_999,
    Emin=-999_999,
    traps=[InvalidOperation, DivisionByZero, Overflow],
)

# ---------------------------------------------------------------------------
# Controlled policy thresholds & vocabularies
# ---------------------------------------------------------------------------

MIN_CRASH_SURGE_MULTIPLIER = _D("3")
DEFAULT_KEEP_SCALE_MULTIPLE = _D("2.0")
DEFAULT_PAUSE_ROTATE_MULTIPLE = _D("1.5")
DEFAULT_MIN_RPC_RELIABILITY_PCT = _D("99.0")
DEFAULT_MAX_WATCHDOG_MONTHLY_INFRA_USD = _D("90.00")
DEFAULT_WATCHDOG_MIN_TAIL_EV_MULTIPLE = _D("2.0")
DEFAULT_MAX_REVERT_GAS_RATIO = _D("0.35")
DEFAULT_EVAL_WINDOW_DAYS = 14
DEFAULT_MONTH_DAYS = 30

DEFAULT_CHAIN_1H_REVERT_CAP_USD = _D("5.00")
DEFAULT_PORTFOLIO_24H_REVERT_CAP_USD = _D("25.00")
DEFAULT_WARN_UTILIZATION_RATIO = _D("0.75")
DEFAULT_CHAIN_WINDOW_S = 3_600
DEFAULT_PORTFOLIO_WINDOW_S = 86_400

# 14-day discipline decisions
DECISION_KEEP_AND_SCALE = "KEEP_AND_SCALE"
DECISION_WATCH_PASSIVE = "WATCH_PASSIVE"
DECISION_HOLD_AND_TUNE = "HOLD_AND_TUNE"
DECISION_PAUSE_AND_ROTATE = "PAUSE_AND_ROTATE"
VALID_DISCIPLINE_DECISIONS: tuple[str, ...] = (
    DECISION_KEEP_AND_SCALE,
    DECISION_WATCH_PASSIVE,
    DECISION_HOLD_AND_TUNE,
    DECISION_PAUSE_AND_ROTATE,
)

# Revert-gas event statuses
STATUS_REVERTED_COMPETED = "REVERTED_COMPETED"
STATUS_LANDED_PROFIT = "LANDED_PROFIT"
STATUS_TIMEOUT_STUCK = "TIMEOUT_STUCK"
STATUS_AMBIGUOUS_SEND = "AMBIGUOUS_SEND"
STATUS_NONCE_COLLISION = "NONCE_COLLISION"

VALID_EVENT_STATUSES: frozenset[str] = frozenset({
    STATUS_REVERTED_COMPETED,
    STATUS_LANDED_PROFIT,
    STATUS_TIMEOUT_STUCK,
    STATUS_AMBIGUOUS_SEND,
    STATUS_NONCE_COLLISION,
})
HARD_FAULT_STATUSES: frozenset[str] = frozenset({
    STATUS_TIMEOUT_STUCK,
    STATUS_AMBIGUOUS_SEND,
    STATUS_NONCE_COLLISION,
})

# Circuit breaker states
BREAKER_RUNNING = "RUNNING"
BREAKER_WARN = "WARN_NEAR_CAP"
BREAKER_HALT_CHAIN_1H = "HALT_CHAIN_1H_CAP"
BREAKER_HALT_HARD_SAFETY = "HALT_HARD_SAFETY"
BREAKER_HALT_PORTFOLIO_24H = "HALT_PORTFOLIO_24H_CAP"

GLOBAL_STATE_RUNNING = "RUNNING"
GLOBAL_STATE_PARTIAL_HALT = "PARTIAL_CHAIN_HALT"
GLOBAL_STATE_HALT_PORTFOLIO = "HALT_PORTFOLIO_24H_CAP"

# Budget tier identifiers
TIER_MONDAY_SOLO = "monday_solo"
TIER_WEEK2_MULTICHAIN = "week2_multichain"
TIER_FULL_FLEET = "full_fleet"

BUDGET_TIER_PRESETS: Mapping[str, Mapping[str, Any]] = {
    TIER_MONDAY_SOLO: {
        "total_budget_usd": _D("200.00"),
        "max_launch_wave": 1,
        "mandatory_venue_ids": ("hyperevm",),
        "description": "Monday solo launch tier ($200): HyperEVM baseline + 3x crash gas reserve.",
    },
    TIER_WEEK2_MULTICHAIN: {
        "total_budget_usd": _D("500.00"),
        "max_launch_wave": 2,
        "mandatory_venue_ids": ("hyperevm",),
        "description": "Week-2 multi-chain tier ($500): HyperEVM + highest-EV Wave-2 expansion chains.",
    },
    TIER_FULL_FLEET: {
        "total_budget_usd": _D("1000.00"),
        "max_launch_wave": 3,
        "mandatory_venue_ids": ("hyperevm",),
        "description": "Full fleet tier ($1,000): all 7 zero-capital chains/suites + 3x crash gas reserves.",
    },
}

# ---------------------------------------------------------------------------
# Security redaction & three-plane isolation
# ---------------------------------------------------------------------------

_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9_.:/-]{1,96}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_DECIMAL_TEXT_RE = re.compile(r"^[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?$")
_HEX64_RE = re.compile(r"(?<![0-9a-fA-F])0x[0-9a-fA-F]{64}(?![0-9a-fA-F])")
_ADDRESS_RE = re.compile(r"(?<![0-9a-fA-F])0x[0-9a-fA-F]{40}(?![0-9a-fA-F])")
_URL_RE = re.compile(r"(?:https?|wss?)://[^\s'\"`<>()\[\]{}]+", re.IGNORECASE)
_BEARER_RE = re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE)
_API_TOKEN_RE = re.compile(
    r"\b(?:sk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9]{16,}|AKIA[0-9A-Z]{16})\b"
)
_WIN_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/][^\s'\"`<>|]+")
_UNC_PATH_RE = re.compile(r"\\\\[A-Za-z0-9._-]+\\[^\s'\"`<>|]+")
_POSIX_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_.:/-])/(?:Users|home|root|var|etc|opt|srv|tmp|mnt|Volumes|private)/[^\s'\"`<>|]+"
)
_TILDE_PATH_RE = re.compile(r"(?<![A-Za-z0-9_.:/-])~/[^\s'\"`<>|]+")

_FORBIDDEN_KEYS: frozenset[str] = frozenset({
    "apikey", "apisecret", "accesstoken", "accesskey", "authorization", "authtoken",
    "bearertoken", "clientsecret", "credential", "credentials", "deployerkey",
    "hlmainnetagentkey", "hltestnetkey", "apextoken", "mnemonic", "operatorkey",
    "passphrase", "password", "privatekey", "refreshtoken", "secret", "secretkey",
    "seedphrase", "signingkey", "solverkey", "token", "walletkey", "walletprivatekey",
    "customerid", "customer", "customers", "customeremail", "customerwallet",
    "customerorders", "userorders", "clientorders", "email", "emailaddress",
    "phone", "phonenumber", "fullname", "firstname", "lastname", "ssn", "taxid",
    "passport", "nationalid", "homeaddress", "ipaddress", "kyc", "kycdata", "pii",
})
_FORBIDDEN_PREFIXES: tuple[str, ...] = ("customer",)


class MetaOrchestratorError(ValueError):
    """Raised when meta-orchestrator inputs violate domain or safety invariants."""


class ThreePlaneIsolationError(MetaOrchestratorError):
    """Raised when input carries forbidden customer/PII, secret, or signing fields."""


class StaleTelemetryError(MetaOrchestratorError):
    """Raised when telemetry is stale or dated after now_ms."""


__all__ = [
    "PAPER_SHADOW_ONLY",
    "LIVE_ORDER_CAPABLE",
    "EXECUTION_MODE",
    "THREE_PLANE_ISOLATED",
    "COLLATERAL_BUDGET_USD",
    "SCHEMA",
    "SAMPLE_NOW_MS",
    "MIN_CRASH_SURGE_MULTIPLIER",
    "DEFAULT_KEEP_SCALE_MULTIPLE",
    "DEFAULT_PAUSE_ROTATE_MULTIPLE",
    "DEFAULT_MIN_RPC_RELIABILITY_PCT",
    "DEFAULT_MAX_WATCHDOG_MONTHLY_INFRA_USD",
    "DEFAULT_WATCHDOG_MIN_TAIL_EV_MULTIPLE",
    "DEFAULT_MAX_REVERT_GAS_RATIO",
    "DEFAULT_EVAL_WINDOW_DAYS",
    "DEFAULT_MONTH_DAYS",
    "DEFAULT_CHAIN_1H_REVERT_CAP_USD",
    "DEFAULT_PORTFOLIO_24H_REVERT_CAP_USD",
    "DEFAULT_WARN_UTILIZATION_RATIO",
    "DEFAULT_CHAIN_WINDOW_S",
    "DEFAULT_PORTFOLIO_WINDOW_S",
    "DECISION_KEEP_AND_SCALE",
    "DECISION_WATCH_PASSIVE",
    "DECISION_HOLD_AND_TUNE",
    "DECISION_PAUSE_AND_ROTATE",
    "VALID_DISCIPLINE_DECISIONS",
    "STATUS_REVERTED_COMPETED",
    "STATUS_LANDED_PROFIT",
    "STATUS_TIMEOUT_STUCK",
    "STATUS_AMBIGUOUS_SEND",
    "STATUS_NONCE_COLLISION",
    "VALID_EVENT_STATUSES",
    "HARD_FAULT_STATUSES",
    "BREAKER_RUNNING",
    "BREAKER_WARN",
    "BREAKER_HALT_CHAIN_1H",
    "BREAKER_HALT_HARD_SAFETY",
    "BREAKER_HALT_PORTFOLIO_24H",
    "GLOBAL_STATE_RUNNING",
    "GLOBAL_STATE_PARTIAL_HALT",
    "GLOBAL_STATE_HALT_PORTFOLIO",
    "TIER_MONDAY_SOLO",
    "TIER_WEEK2_MULTICHAIN",
    "TIER_FULL_FLEET",
    "BUDGET_TIER_PRESETS",
    "MetaOrchestratorError",
    "ThreePlaneIsolationError",
    "StaleTelemetryError",
    "VenueBudgetSpec",
    "VenueAllocation",
    "FleetAllocationReport",
    "Venue14dPerformance",
    "Discipline14dConfig",
    "VenueDisciplineDecision",
    "BudgetRotationPlan",
    "Discipline14dReport",
    "RevertGasEvent",
    "GlobalRevertBreakerConfig",
    "ChainRevertState",
    "GlobalRevertBreakerReport",
    "DEFAULT_ZERO_CAP_FLEET",
    "DEFAULT_QUEUED_VENUES",
    "scrub_text",
    "allocate_zero_cap_fleet",
    "evaluate_14d_venue_discipline",
    "check_global_revert_breaker",
    "run_meta_orchestrator",
    "verify_meta_report",
    "build_offline_sample_inputs",
    "build_offline_sample_frames",
    "meta_orchestrator_causal_series",
    "prove_causality",
    "main",
]

# ---------------------------------------------------------------------------
# Scrubbing, validation & canonical serialization helpers
# ---------------------------------------------------------------------------


def scrub_text(value: str) -> str:
    """Mask 0x addresses/64-hex hashes, URLs, credentials, and host filesystem paths."""
    if not isinstance(value, str):
        raise MetaOrchestratorError("scrub_text expects a string")
    cleaned = _HEX64_RE.sub(
        lambda m: "[redacted64]-" + hashlib.sha256(m[0].lower().encode("ascii")).hexdigest()[:16],
        value,
    )
    cleaned = _ADDRESS_RE.sub(
        lambda m: "[redacted]-" + hashlib.sha256(m[0].lower().encode("ascii")).hexdigest()[:16],
        cleaned,
    )
    cleaned = _URL_RE.sub("[redacted-url]", cleaned)
    cleaned = _BEARER_RE.sub("Bearer [REDACTED]", cleaned)
    cleaned = _API_TOKEN_RE.sub("[redacted-token]", cleaned)
    cleaned = _WIN_PATH_RE.sub("[redacted-path]", cleaned)
    cleaned = _UNC_PATH_RE.sub("[redacted-path]", cleaned)
    cleaned = _POSIX_PATH_RE.sub("[redacted-path]", cleaned)
    cleaned = _TILDE_PATH_RE.sub("[redacted-path]", cleaned)
    return cleaned


def _refuse_forbidden_keys(value: object, *, _depth: int = 0) -> None:
    if _depth > 64:
        raise ThreePlaneIsolationError("payload nesting depth exceeded")
    if is_dataclass(value) and not isinstance(value, type):
        for f in fields(value):
            _refuse_forbidden_keys(getattr(value, f.name), _depth=_depth + 1)
        return
    if isinstance(value, Mapping):
        for key, item in value.items():
            if not isinstance(key, str):
                raise ThreePlaneIsolationError("non-string mapping key rejected")
            norm = re.sub(r"[^a-z0-9]", "", key.lower())
            if norm in _FORBIDDEN_KEYS or norm.startswith(_FORBIDDEN_PREFIXES):
                raise ThreePlaneIsolationError(
                    "Three-Plane Isolation: forbidden secret, signing, or customer/PII field rejected"
                )
            _refuse_forbidden_keys(item, _depth=_depth + 1)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _refuse_forbidden_keys(item, _depth=_depth + 1)


def _strict_decimal(value: object, name: str) -> Decimal:
    """Parse exact finite Decimal; fail closed on float, bool, None, NaN, sNaN, Inf."""
    if type(value) not in (Decimal, int, str):
        raise MetaOrchestratorError(
            f"{name} must be Decimal, int, or decimal string (float/bool/None refused)"
        )
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped or len(stripped) > 80 or not _DECIMAL_TEXT_RE.fullmatch(stripped):
            raise MetaOrchestratorError(f"{name} must be a finite decimal literal")
        value = stripped
    try:
        parsed = _D(value)
    except (InvalidOperation, ValueError):
        raise MetaOrchestratorError(f"{name} must be a finite decimal") from None
    if not parsed.is_finite():
        raise MetaOrchestratorError(f"{name} must be finite (NaN/Inf refused)")
    if parsed and (parsed.adjusted() > 24 or parsed.adjusted() < -30):
        raise MetaOrchestratorError(f"{name} is outside supported decimal scale")
    if len(parsed.as_tuple().digits) > 60:
        raise MetaOrchestratorError(f"{name} exceeds 60-digit Decimal precision bound")
    return _ZERO if parsed == _ZERO else +parsed


def _nonneg_decimal(value: object, name: str) -> Decimal:
    parsed = _strict_decimal(value, name)
    if parsed < _ZERO:
        raise MetaOrchestratorError(f"{name} must be non-negative")
    return parsed


def _positive_decimal(value: object, name: str) -> Decimal:
    parsed = _strict_decimal(value, name)
    if parsed <= _ZERO:
        raise MetaOrchestratorError(f"{name} must be strictly positive")
    return parsed


def _bounded_decimal(
    value: object,
    name: str,
    low: Decimal,
    high: Decimal,
    *,
    low_open: bool = False,
    high_open: bool = False,
) -> Decimal:
    parsed = _strict_decimal(value, name)
    if parsed < low or parsed > high:
        raise MetaOrchestratorError(f"{name} must lie in [{low}, {high}]")
    if low_open and parsed == low:
        raise MetaOrchestratorError(f"{name} must be strictly greater than {low}")
    if high_open and parsed == high:
        raise MetaOrchestratorError(f"{name} must be strictly less than {high}")
    return parsed


def _strict_bool(value: object, name: str) -> bool:
    if type(value) is not bool:
        raise MetaOrchestratorError(f"{name} must be a strict boolean")
    return value


def _strict_int(value: object, name: str, minimum: int = 0, maximum: int = _MAX_EPOCH_MS) -> int:
    if type(value) is not int or not (minimum <= value <= maximum):
        raise MetaOrchestratorError(f"{name} must be an integer in [{minimum}, {maximum}]")
    return value


def _clean_identifier(value: object, name: str) -> str:
    if not isinstance(value, str):
        raise MetaOrchestratorError(f"{name} must be a string")
    cleaned = value.strip()
    if not _IDENTIFIER_RE.fullmatch(cleaned):
        raise MetaOrchestratorError(f"{name} must be an opaque identifier (1-96 safe chars)")
    return scrub_text(cleaned)


def _clean_text(value: object, name: str, *, allow_empty: bool = False, max_len: int = 240) -> str:
    if not isinstance(value, str):
        raise MetaOrchestratorError(f"{name} must be a string")
    cleaned = value.strip()
    if not allow_empty and not cleaned:
        raise MetaOrchestratorError(f"{name} must be non-empty")
    if len(cleaned) > max_len or any(not ch.isprintable() for ch in cleaned):
        raise MetaOrchestratorError(f"{name} contains unprintable chars or exceeds length {max_len}")
    return scrub_text(cleaned)


def _format_decimal(value: Decimal) -> str:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise MetaOrchestratorError("cannot serialize non-finite Decimal")
    if value == _ZERO:
        return "0"
    with localcontext(_JSON_CTX):
        sign, digits, exp = value.as_tuple()
        if exp < -18:
            value = value.quantize(_JSON_QUANTUM, rounding=ROUND_HALF_EVEN)
            if value == _ZERO:
                return "0"
        text = format(value.normalize(), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text in {"", "-0"} else text


def _json_safe(obj: object) -> Any:
    if obj is None or isinstance(obj, (bool, int)):
        return obj
    if isinstance(obj, Decimal):
        return _format_decimal(obj)
    if isinstance(obj, str):
        return scrub_text(obj)
    if is_dataclass(obj) and not isinstance(obj, type):
        return {f.name: _json_safe(getattr(obj, f.name)) for f in fields(obj)}
    if isinstance(obj, Mapping):
        return {str(k): _json_safe(v) for k, v in sorted(obj.items(), key=lambda kv: str(kv[0]))}
    if isinstance(obj, (list, tuple)):
        return [_json_safe(item) for item in obj]
    raise MetaOrchestratorError(f"unsupported canonical JSON type: {type(obj).__name__}")


def _canonical_bytes(payload: object) -> bytes:
    safe = _json_safe(payload)
    return json.dumps(safe, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def _sha256_canonical(payload: object) -> str:
    return hashlib.sha256(_canonical_bytes(payload)).hexdigest()


# ---------------------------------------------------------------------------
# Public immutable data models
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class VenueBudgetSpec:
    """Zero-capital venue specification for gas-float & infra-budget allocation."""

    venue_id: str
    chain: str
    chain_family: str
    gas_token: str
    gas_token_price_usd: Decimal
    protocols: tuple[str, ...]
    monthly_infra_usd: Decimal
    normal_daily_gas_usd: Decimal
    expected_daily_net_usd: Decimal
    crash_day_ev_usd: Decimal = _ZERO
    annual_crash_days: Decimal = _D("6")
    min_gas_float_usd: Decimal = _ZERO
    collateral_required_usd: Decimal = _ZERO
    is_liquidation_chain: bool = True
    is_crash_watchdog: bool = False
    is_zero_gas_chain: bool = False
    launch_wave: int = 1
    priority_rank: int = 100
    chain_id: int | None = None
    notes: str = ""

    def __post_init__(self) -> None:
        venue_id = _clean_identifier(self.venue_id, "venue_id")
        chain = _clean_identifier(self.chain, "chain").lower()
        chain_family = self.chain_family
        if not isinstance(chain_family, str) or chain_family not in {"EVM", "NON_EVM"}:
            raise MetaOrchestratorError("chain_family must be 'EVM' or 'NON_EVM'")
        gas_token = _clean_identifier(self.gas_token, "gas_token")
        gas_px = _positive_decimal(self.gas_token_price_usd, "gas_token_price_usd")

        if not isinstance(self.protocols, (list, tuple)) or not self.protocols:
            raise MetaOrchestratorError("protocols must be a non-empty sequence of strings")
        protocols = tuple(_clean_text(p, "protocol", max_len=96) for p in self.protocols)

        monthly_infra = _nonneg_decimal(self.monthly_infra_usd, "monthly_infra_usd")
        normal_daily_gas = _nonneg_decimal(self.normal_daily_gas_usd, "normal_daily_gas_usd")
        expected_daily_net = _strict_decimal(self.expected_daily_net_usd, "expected_daily_net_usd")
        crash_ev = _nonneg_decimal(self.crash_day_ev_usd, "crash_day_ev_usd")
        crash_days = _bounded_decimal(self.annual_crash_days, "annual_crash_days", _ZERO, _DAYS_PER_YEAR)
        min_gas = _nonneg_decimal(self.min_gas_float_usd, "min_gas_float_usd")
        collateral = _nonneg_decimal(self.collateral_required_usd, "collateral_required_usd")
        is_liq = _strict_bool(self.is_liquidation_chain, "is_liquidation_chain")
        is_wd = _strict_bool(self.is_crash_watchdog, "is_crash_watchdog")
        is_zg = _strict_bool(self.is_zero_gas_chain, "is_zero_gas_chain")
        wave = _strict_int(self.launch_wave, "launch_wave", 1, 10)
        rank = _strict_int(self.priority_rank, "priority_rank", 1, 10_000)
        cid = None if self.chain_id is None else _strict_int(self.chain_id, "chain_id", 1, 10**12)
        notes = _clean_text(self.notes, "notes", allow_empty=True, max_len=240)

        if is_liq and not is_zg and normal_daily_gas <= _ZERO:
            raise MetaOrchestratorError(
                f"liquidation chain {venue_id!r} must declare positive normal_daily_gas_usd unless is_zero_gas_chain=True"
            )

        object.__setattr__(self, "venue_id", venue_id)
        object.__setattr__(self, "chain", chain)
        object.__setattr__(self, "chain_family", chain_family)
        object.__setattr__(self, "gas_token", gas_token)
        object.__setattr__(self, "gas_token_price_usd", gas_px)
        object.__setattr__(self, "protocols", protocols)
        object.__setattr__(self, "monthly_infra_usd", monthly_infra)
        object.__setattr__(self, "normal_daily_gas_usd", normal_daily_gas)
        object.__setattr__(self, "expected_daily_net_usd", expected_daily_net)
        object.__setattr__(self, "crash_day_ev_usd", crash_ev)
        object.__setattr__(self, "annual_crash_days", crash_days)
        object.__setattr__(self, "min_gas_float_usd", min_gas)
        object.__setattr__(self, "collateral_required_usd", collateral)
        object.__setattr__(self, "is_liquidation_chain", is_liq)
        object.__setattr__(self, "is_crash_watchdog", is_wd)
        object.__setattr__(self, "is_zero_gas_chain", is_zg)
        object.__setattr__(self, "launch_wave", wave)
        object.__setattr__(self, "priority_rank", rank)
        object.__setattr__(self, "chain_id", cid)
        object.__setattr__(self, "notes", notes)


@dataclass(frozen=True, slots=True)
class VenueAllocation:
    """Allocated monthly infra and crash-day-protected gas float for one venue."""

    venue_id: str
    chain: str
    chain_family: str
    gas_token: str
    protocols: tuple[str, ...]
    launch_wave: int
    is_liquidation_chain: bool
    is_crash_watchdog: bool
    collateral_allocated_usd: Decimal
    allocated_infra_usd: Decimal
    normal_daily_gas_usd: Decimal
    required_crash_surge_gas_usd: Decimal
    allocated_gas_usd: Decimal
    crash_surge_reserve_usd: Decimal
    gas_surge_multiple: Decimal | None
    gas_tokens_allocated: Decimal
    total_allocated_usd: Decimal
    expected_daily_net_usd: Decimal
    expected_tail_daily_ev_usd: Decimal
    risk_adjusted_daily_ev_usd: Decimal
    crash_day_reserve_ok: bool


@dataclass(frozen=True, slots=True)
class FleetAllocationReport:
    """Budget-conserving multi-chain zero-capital fleet allocation result."""

    total_budget_usd: Decimal
    collateral_budget_usd: Decimal
    crash_surge_multiplier: Decimal
    min_reserve_ratio: Decimal
    zero_collateral_only: bool
    solver_mode: str
    tier_label: str
    funded_venues: tuple[VenueAllocation, ...]
    unfunded_venues: tuple[tuple[str, str], ...]
    allocated_infra_usd: Decimal
    allocated_gas_usd: Decimal
    unallocated_reserve_usd: Decimal
    total_allocated_usd: Decimal
    total_expected_daily_net_usd: Decimal
    total_expected_tail_daily_ev_usd: Decimal
    total_risk_adjusted_daily_ev_usd: Decimal
    all_crash_reserves_ok: bool
    conservation_ok: bool


@dataclass(frozen=True, slots=True)
class Venue14dPerformance:
    """Realized 14-day empirical execution & infra-burn metrics for one venue."""

    venue_id: str
    chain: str
    monthly_infra_usd: Decimal
    realized_14d_net_usd: Decimal
    rpc_reliability_pct: Decimal
    revert_gas_ratio: Decimal
    realized_14d_revert_gas_usd: Decimal = _ZERO
    is_crash_watchdog: bool = False
    expected_annual_tail_ev_usd: Decimal = _ZERO
    timestamp_ms: int = SAMPLE_NOW_MS

    def __post_init__(self) -> None:
        venue_id = _clean_identifier(self.venue_id, "venue_id")
        chain = _clean_identifier(self.chain, "chain").lower()
        monthly_infra = _nonneg_decimal(self.monthly_infra_usd, "monthly_infra_usd")
        realized_net = _strict_decimal(self.realized_14d_net_usd, "realized_14d_net_usd")
        rpc_rel = _bounded_decimal(self.rpc_reliability_pct, "rpc_reliability_pct", _ZERO, _HUNDRED)
        rev_ratio = _bounded_decimal(self.revert_gas_ratio, "revert_gas_ratio", _ZERO, _ONE)
        rev_usd = _nonneg_decimal(self.realized_14d_revert_gas_usd, "realized_14d_revert_gas_usd")
        is_wd = _strict_bool(self.is_crash_watchdog, "is_crash_watchdog")
        tail_ev = _nonneg_decimal(self.expected_annual_tail_ev_usd, "expected_annual_tail_ev_usd")
        ts = _strict_int(self.timestamp_ms, "timestamp_ms", 0, _MAX_EPOCH_MS)

        object.__setattr__(self, "venue_id", venue_id)
        object.__setattr__(self, "chain", chain)
        object.__setattr__(self, "monthly_infra_usd", monthly_infra)
        object.__setattr__(self, "realized_14d_net_usd", realized_net)
        object.__setattr__(self, "rpc_reliability_pct", rpc_rel)
        object.__setattr__(self, "revert_gas_ratio", rev_ratio)
        object.__setattr__(self, "realized_14d_revert_gas_usd", rev_usd)
        object.__setattr__(self, "is_crash_watchdog", is_wd)
        object.__setattr__(self, "expected_annual_tail_ev_usd", tail_ev)
        object.__setattr__(self, "timestamp_ms", ts)


@dataclass(frozen=True, slots=True)
class Discipline14dConfig:
    """Thresholds for the 14-day empirical keep / pause / rotate discipline."""

    keep_scale_multiple: Decimal = DEFAULT_KEEP_SCALE_MULTIPLE
    pause_rotate_multiple: Decimal = DEFAULT_PAUSE_ROTATE_MULTIPLE
    min_rpc_reliability_pct: Decimal = DEFAULT_MIN_RPC_RELIABILITY_PCT
    max_revert_gas_ratio: Decimal = DEFAULT_MAX_REVERT_GAS_RATIO
    max_watchdog_monthly_infra_usd: Decimal = DEFAULT_MAX_WATCHDOG_MONTHLY_INFRA_USD
    watchdog_min_tail_ev_multiple: Decimal = DEFAULT_WATCHDOG_MIN_TAIL_EV_MULTIPLE
    eval_window_days: int = DEFAULT_EVAL_WINDOW_DAYS
    month_days: int = DEFAULT_MONTH_DAYS
    max_telemetry_age_ms: int | None = None

    def __post_init__(self) -> None:
        keep_m = _positive_decimal(self.keep_scale_multiple, "keep_scale_multiple")
        pause_m = _positive_decimal(self.pause_rotate_multiple, "pause_rotate_multiple")
        if pause_m > keep_m:
            raise MetaOrchestratorError("pause_rotate_multiple cannot exceed keep_scale_multiple")
        rpc_min = _bounded_decimal(self.min_rpc_reliability_pct, "min_rpc_reliability_pct", _ZERO, _HUNDRED)
        rev_max = _bounded_decimal(self.max_revert_gas_ratio, "max_revert_gas_ratio", _ZERO, _ONE)
        wd_cap = _nonneg_decimal(self.max_watchdog_monthly_infra_usd, "max_watchdog_monthly_infra_usd")
        wd_mult = _positive_decimal(self.watchdog_min_tail_ev_multiple, "watchdog_min_tail_ev_multiple")
        ev_days = _strict_int(self.eval_window_days, "eval_window_days", 1, 365)
        mo_days = _strict_int(self.month_days, "month_days", 1, 365)
        age = (
            None
            if self.max_telemetry_age_ms is None
            else _strict_int(self.max_telemetry_age_ms, "max_telemetry_age_ms", 1, 365 * 86_400_000)
        )

        object.__setattr__(self, "keep_scale_multiple", keep_m)
        object.__setattr__(self, "pause_rotate_multiple", pause_m)
        object.__setattr__(self, "min_rpc_reliability_pct", rpc_min)
        object.__setattr__(self, "max_revert_gas_ratio", rev_max)
        object.__setattr__(self, "max_watchdog_monthly_infra_usd", wd_cap)
        object.__setattr__(self, "watchdog_min_tail_ev_multiple", wd_mult)
        object.__setattr__(self, "eval_window_days", ev_days)
        object.__setattr__(self, "month_days", mo_days)
        object.__setattr__(self, "max_telemetry_age_ms", age)


@dataclass(frozen=True, slots=True)
class VenueDisciplineDecision:
    """Empirical 14-day decision for one live venue."""

    venue_id: str
    chain: str
    decision: str
    reasons: tuple[str, ...]
    monthly_infra_usd: Decimal
    infra_cost_14d_usd: Decimal
    realized_14d_net_usd: Decimal
    net_to_14d_infra_ratio: Decimal | None
    rpc_reliability_pct: Decimal
    revert_gas_ratio: Decimal
    is_crash_watchdog: bool
    expected_annual_tail_ev_usd: Decimal
    annual_infra_burn_usd: Decimal
    tail_ev_to_annual_infra_ratio: Decimal | None
    freed_monthly_infra_usd: Decimal


@dataclass(frozen=True, slots=True)
class BudgetRotationPlan:
    """Automatic VPS/RPC budget reallocation from paused venue(s) to a queued venue."""

    to_venue_id: str
    to_chain: str
    reallocated_monthly_infra_usd: Decimal
    source_venue_ids: tuple[str, ...]
    expected_daily_net_usd: Decimal
    queued_efficiency_score: Decimal


@dataclass(frozen=True, slots=True)
class Discipline14dReport:
    """Full 14-day empirical keep/pause/rotate audit with exact budget-rotation conservation."""

    evaluated_at_ms: int
    decisions: tuple[VenueDisciplineDecision, ...]
    keep_and_scale_ids: tuple[str, ...]
    watch_passive_ids: tuple[str, ...]
    hold_and_tune_ids: tuple[str, ...]
    pause_and_rotate_ids: tuple[str, ...]
    rotations: tuple[BudgetRotationPlan, ...]
    unallocated_queued_ids: tuple[str, ...]
    total_freed_monthly_infra_usd: Decimal
    total_reallocated_monthly_infra_usd: Decimal
    unassigned_freed_monthly_infra_usd: Decimal
    rotation_conservation_ok: bool


@dataclass(frozen=True, slots=True)
class RevertGasEvent:
    """Single cross-chain transaction revert/safety telemetry event."""

    event_id: str
    chain: str
    venue_id: str
    status: str
    revert_gas_usd: Decimal
    timestamp_ms: int
    tx_hash_redacted: str = ""

    def __post_init__(self) -> None:
        eid = _clean_identifier(self.event_id, "event_id")
        chain = _clean_identifier(self.chain, "chain").lower()
        vid = _clean_identifier(self.venue_id, "venue_id")
        status = self.status
        if not isinstance(status, str) or status not in VALID_EVENT_STATUSES:
            raise MetaOrchestratorError(f"unsupported event status: {status!r}")
        rev_usd = _nonneg_decimal(self.revert_gas_usd, "revert_gas_usd")
        if status == STATUS_LANDED_PROFIT and rev_usd != _ZERO:
            raise MetaOrchestratorError("LANDED_PROFIT event cannot report positive revert_gas_usd")
        ts = _strict_int(self.timestamp_ms, "timestamp_ms", 0, _MAX_EPOCH_MS)
        txh = _clean_text(self.tx_hash_redacted, "tx_hash_redacted", allow_empty=True, max_len=128)

        object.__setattr__(self, "event_id", eid)
        object.__setattr__(self, "chain", chain)
        object.__setattr__(self, "venue_id", vid)
        object.__setattr__(self, "status", status)
        object.__setattr__(self, "revert_gas_usd", rev_usd)
        object.__setattr__(self, "timestamp_ms", ts)
        object.__setattr__(self, "tx_hash_redacted", txh)


@dataclass(frozen=True, slots=True)
class GlobalRevertBreakerConfig:
    """Configuration for per-chain 1h and portfolio-wide 24h revert-gas circuit breakers."""

    chain_window_s: int = DEFAULT_CHAIN_WINDOW_S
    portfolio_window_s: int = DEFAULT_PORTFOLIO_WINDOW_S
    max_chain_1h_revert_gas_usd: Decimal = DEFAULT_CHAIN_1H_REVERT_CAP_USD
    max_portfolio_24h_revert_gas_usd: Decimal = DEFAULT_PORTFOLIO_24H_REVERT_CAP_USD
    warn_utilization_ratio: Decimal = DEFAULT_WARN_UTILIZATION_RATIO
    chain_1h_caps_usd: Mapping[str, Decimal] | None = None
    max_telemetry_age_ms: int = 300_000

    def __post_init__(self) -> None:
        cw = _strict_int(self.chain_window_s, "chain_window_s", 60, 86_400)
        pw = _strict_int(self.portfolio_window_s, "portfolio_window_s", 60, 7 * 86_400)
        if pw < cw:
            raise MetaOrchestratorError("portfolio_window_s must be >= chain_window_s")
        c_cap = _positive_decimal(self.max_chain_1h_revert_gas_usd, "max_chain_1h_revert_gas_usd")
        p_cap = _positive_decimal(self.max_portfolio_24h_revert_gas_usd, "max_portfolio_24h_revert_gas_usd")
        warn_r = _bounded_decimal(
            self.warn_utilization_ratio, "warn_utilization_ratio", _ZERO, _ONE, low_open=True, high_open=True
        )
        age = _strict_int(self.max_telemetry_age_ms, "max_telemetry_age_ms", 1, 86_400_000)

        overrides: dict[str, Decimal] = {}
        if self.chain_1h_caps_usd is not None:
            if not isinstance(self.chain_1h_caps_usd, Mapping):
                raise MetaOrchestratorError("chain_1h_caps_usd must be a mapping")
            _refuse_forbidden_keys(self.chain_1h_caps_usd)
            for k, v in self.chain_1h_caps_usd.items():
                overrides[_clean_identifier(k, "chain").lower()] = _positive_decimal(v, f"chain_1h_caps_usd[{k}]")

        object.__setattr__(self, "chain_window_s", cw)
        object.__setattr__(self, "portfolio_window_s", pw)
        object.__setattr__(self, "max_chain_1h_revert_gas_usd", c_cap)
        object.__setattr__(self, "max_portfolio_24h_revert_gas_usd", p_cap)
        object.__setattr__(self, "warn_utilization_ratio", warn_r)
        object.__setattr__(self, "chain_1h_caps_usd", overrides)
        object.__setattr__(self, "max_telemetry_age_ms", age)


@dataclass(frozen=True, slots=True)
class ChainRevertState:
    """Isolated per-chain circuit breaker verdict."""

    chain: str
    state: str
    can_broadcast: bool
    triggers: tuple[str, ...]
    warnings: tuple[str, ...]
    chain_1h_cap_usd: Decimal
    rolling_1h_revert_gas_usd: Decimal
    rolling_1h_utilization: Decimal
    rolling_24h_revert_gas_usd: Decimal
    window_1h_revert_count: int
    window_24h_revert_count: int
    hard_fault_count_1h: int


@dataclass(frozen=True, slots=True)
class GlobalRevertBreakerReport:
    """Portfolio-wide and per-chain isolated revert-gas circuit breaker evaluation."""

    evaluated_at_ms: int
    global_state: str
    global_halt_active: bool
    portfolio_24h_cap_usd: Decimal
    portfolio_rolling_1h_revert_gas_usd: Decimal
    portfolio_rolling_24h_revert_gas_usd: Decimal
    portfolio_24h_utilization: Decimal
    halted_chains: tuple[str, ...]
    active_chains: tuple[str, ...]
    chain_states: tuple[ChainRevertState, ...]
    warnings: tuple[str, ...]
    conservation_ok: bool


# ---------------------------------------------------------------------------
# Canonical 7-system Zero-Capital Fleet & Queued Expansion Catalog
# ---------------------------------------------------------------------------

DEFAULT_ZERO_CAP_FLEET: tuple[VenueBudgetSpec, ...] = (
    VenueBudgetSpec(
        venue_id="hyperevm",
        chain="hyperevm",
        chain_family="EVM",
        gas_token="HYPE",
        gas_token_price_usd=_D("25.00"),
        protocols=("DEX_Arb", "WOOFi", "Morpho", "HyperLend", "Felix"),
        monthly_infra_usd=_D("70.00"),
        normal_daily_gas_usd=_D("30.00"),
        expected_daily_net_usd=_D("130.00"),
        crash_day_ev_usd=_D("8000.00"),
        annual_crash_days=_D("6"),
        collateral_required_usd=_ZERO,
        is_liquidation_chain=True,
        is_crash_watchdog=False,
        is_zero_gas_chain=False,
        launch_wave=1,
        priority_rank=1,
        chain_id=999,
        notes="Monday solo baseline: sealed v2 Arb+WOOFi+Morpho+HyperLend+Felix on Tokyo VPS.",
    ),
    VenueBudgetSpec(
        venue_id="sui_ptb",
        chain="sui",
        chain_family="NON_EVM",
        gas_token="SUI",
        gas_token_price_usd=_D("3.20"),
        protocols=(
            "DeepBook_V3_0bp",
            "Current",
            "Suilend",
            "NAVI",
            "Bucket_V2",
            "Instant_Unstake_LSTs",
        ),
        monthly_infra_usd=_D("85.00"),
        normal_daily_gas_usd=_D("15.00"),
        expected_daily_net_usd=_D("155.00"),
        crash_day_ev_usd=_D("6000.00"),
        annual_crash_days=_D("6"),
        collateral_required_usd=_ZERO,
        is_liquidation_chain=True,
        is_crash_watchdog=False,
        is_zero_gas_chain=False,
        launch_wave=2,
        priority_rank=2,
        chain_id=None,
        notes="Zero-contract Sui PTBs: 0% DeepBook V3 flash + lending liqs + sSUI/haSUI/stSUI instant-unstake arb.",
    ),
    VenueBudgetSpec(
        venue_id="avalanche",
        chain="avalanche",
        chain_family="EVM",
        gas_token="AVAX",
        gas_token_price_usd=_D("35.00"),
        protocols=("PGA_Arb", "Aave_V3", "Pharaoh", "LFJ", "UniV3"),
        monthly_infra_usd=_D("130.00"),
        normal_daily_gas_usd=_D("20.00"),
        expected_daily_net_usd=_D("110.00"),
        crash_day_ev_usd=_D("3200.00"),
        annual_crash_days=_D("6"),
        collateral_required_usd=_ZERO,
        is_liquidation_chain=True,
        is_crash_watchdog=False,
        is_zero_gas_chain=False,
        launch_wave=2,
        priority_rank=3,
        chain_id=43114,
        notes="Pure public 1.05s PGA Arb + $115.5M Aave V3 (no PBS, no Chainlink SVR).",
    ),
    VenueBudgetSpec(
        venue_id="xlayer",
        chain="xlayer",
        chain_family="EVM",
        gas_token="OKB",
        gas_token_price_usd=_D("54.00"),
        protocols=("Morpho_0bp", "Aave_V3", "UniV3"),
        monthly_infra_usd=_D("105.00"),
        normal_daily_gas_usd=_D("8.00"),
        expected_daily_net_usd=_D("82.00"),
        crash_day_ev_usd=_D("1800.00"),
        annual_crash_days=_D("6"),
        collateral_required_usd=_ZERO,
        is_liquidation_chain=True,
        is_crash_watchdog=False,
        is_zero_gas_chain=False,
        launch_wave=2,
        priority_rank=4,
        chain_id=196,
        notes="All 5 sealed Paths A-E: 0-bp Morpho Blue + $74.3M Aave V3 + UniV3.",
    ),
    VenueBudgetSpec(
        venue_id="flare",
        chain="flare",
        chain_family="EVM",
        gas_token="FLR",
        gas_token_price_usd=_D("0.032"),
        protocols=("FTSOv2_Morpho", "SparkDEX", "Enosys"),
        monthly_infra_usd=_D("65.00"),
        normal_daily_gas_usd=_D("6.00"),
        expected_daily_net_usd=_D("38.00"),
        crash_day_ev_usd=_D("850.00"),
        annual_crash_days=_D("6"),
        collateral_required_usd=_ZERO,
        is_liquidation_chain=True,
        is_crash_watchdog=False,
        is_zero_gas_chain=False,
        launch_wave=2,
        priority_rank=5,
        chain_id=14,
        notes="Enshrined FTSOv2 (0% OEV leakage) Morpho Blue + SparkDEX Algebra / Enosys V3.",
    ),
    VenueBudgetSpec(
        venue_id="plasma",
        chain="plasma",
        chain_family="EVM",
        gas_token="XPL",
        gas_token_price_usd=_D("0.50"),
        protocols=("Aave_V3_425M_Crash_Watchdog",),
        monthly_infra_usd=_D("60.00"),
        normal_daily_gas_usd=_D("2.00"),
        expected_daily_net_usd=_D("2.00"),
        crash_day_ev_usd=_D("5500.00"),
        annual_crash_days=_D("6"),
        collateral_required_usd=_ZERO,
        is_liquidation_chain=True,
        is_crash_watchdog=True,
        is_zero_gas_chain=True,
        launch_wave=3,
        priority_rank=6,
        chain_id=9745,
        notes="Passive $425M Aave V3 crash-convexity watchdog only (no DEX arb waste; <= $90/mo burn).",
    ),
    VenueBudgetSpec(
        venue_id="quiet_day_suite",
        chain="quiet_day_l2",
        chain_family="EVM",
        gas_token="ETH/ARB",
        gas_token_price_usd=_D("3200.00"),
        protocols=(
            "Curve_LlamaLend",
            "Avantis_Base",
            "Euler_FeeFlow",
            "Pendle_V2",
            "Compound_V3_Absorption",
        ),
        monthly_infra_usd=_D("115.00"),
        normal_daily_gas_usd=_D("18.00"),
        expected_daily_net_usd=_D("145.00"),
        crash_day_ev_usd=_D("1200.00"),
        annual_crash_days=_D("6"),
        collateral_required_usd=_ZERO,
        is_liquidation_chain=True,
        is_crash_watchdog=False,
        is_zero_gas_chain=False,
        launch_wave=3,
        priority_rank=7,
        chain_id=42161,
        notes="Steady quiet-day extractors: Curve LlamaLend + Avantis Base + Euler FeeFlow + Pendle + Compound V3 absorption.",
    ),
)

DEFAULT_QUEUED_VENUES: tuple[VenueBudgetSpec, ...] = (
    VenueBudgetSpec(
        venue_id="monad_pendle",
        chain="monad",
        chain_family="EVM",
        gas_token="MON",
        gas_token_price_usd=_D("1.20"),
        protocols=("Pendle_V2_Parity", "Monad_Lending"),
        monthly_infra_usd=_D("60.00"),
        normal_daily_gas_usd=_D("5.00"),
        expected_daily_net_usd=_D("58.00"),
        crash_day_ev_usd=_D("1400.00"),
        annual_crash_days=_D("6"),
        collateral_required_usd=_ZERO,
        is_liquidation_chain=True,
        is_crash_watchdog=False,
        is_zero_gas_chain=False,
        launch_wave=3,
        priority_rank=8,
        chain_id=143,
        notes="Queued Wave-3 venue: Monad Pendle V2 PT/YT/SY parity arb.",
    ),
    VenueBudgetSpec(
        venue_id="polygon_pos",
        chain="polygon",
        chain_family="EVM",
        gas_token="POL",
        gas_token_price_usd=_D("0.45"),
        protocols=("Non_Polymarket_AMM", "Aave_V3"),
        monthly_infra_usd=_D("150.00"),
        normal_daily_gas_usd=_D("8.00"),
        expected_daily_net_usd=_D("65.00"),
        crash_day_ev_usd=_D("1100.00"),
        annual_crash_days=_D("6"),
        collateral_required_usd=_ZERO,
        is_liquidation_chain=True,
        is_crash_watchdog=False,
        is_zero_gas_chain=False,
        launch_wave=3,
        priority_rank=9,
        chain_id=137,
        notes="Queued Wave-3 venue: Polygon PoS non-Polymarket AMM + $49.9M Aave V3.",
    ),
)

# ---------------------------------------------------------------------------
# Record coercion helpers
# ---------------------------------------------------------------------------

_VENUE_FIELDS: frozenset[str] = frozenset(f.name for f in fields(VenueBudgetSpec))
_PERF_FIELDS: frozenset[str] = frozenset(f.name for f in fields(Venue14dPerformance))
_DISC_CFG_FIELDS: frozenset[str] = frozenset(f.name for f in fields(Discipline14dConfig))
_EVENT_FIELDS: frozenset[str] = frozenset(f.name for f in fields(RevertGasEvent))
_BREAKER_CFG_FIELDS: frozenset[str] = frozenset(f.name for f in fields(GlobalRevertBreakerConfig))


def _coerce_dataclass(item: object, cls: type, allowed_fields: frozenset[str]) -> Any:
    if isinstance(item, cls):
        return item
    if not isinstance(item, Mapping):
        raise MetaOrchestratorError(f"expected {cls.__name__} or mapping")
    _refuse_forbidden_keys(item)
    unknown = set(item.keys()) - allowed_fields
    if unknown:
        raise MetaOrchestratorError(f"unknown {cls.__name__} fields: {sorted(unknown)}")
    try:
        return cls(**dict(item))
    except TypeError as exc:
        raise MetaOrchestratorError(f"missing or invalid {cls.__name__} fields: {exc}") from None


def _coerce_venues(raw_venues: Sequence[VenueBudgetSpec | Mapping[str, Any]]) -> list[VenueBudgetSpec]:
    if not isinstance(raw_venues, (list, tuple)):
        raise MetaOrchestratorError("venues must be a list or tuple")
    if len(raw_venues) > _MAX_VENUES:
        raise MetaOrchestratorError(f"venues exceeds maximum supported count ({_MAX_VENUES})")
    out: list[VenueBudgetSpec] = []
    seen: set[str] = set()
    for item in raw_venues:
        v = _coerce_dataclass(item, VenueBudgetSpec, _VENUE_FIELDS)
        if v.venue_id in seen:
            raise MetaOrchestratorError(f"duplicate venue_id detected: {v.venue_id}")
        seen.add(v.venue_id)
        out.append(v)
    return out


# ---------------------------------------------------------------------------
# Capability 1: Multi-Chain Zero-Capital Gas-Float & Infra-Budget Optimizer
# ---------------------------------------------------------------------------


def _required_gas_float_usd(venue: VenueBudgetSpec, crash_surge_multiplier: Decimal) -> Decimal:
    """Required gas float honoring >= 3x crash-day surge reserve on liquidation chains."""
    if venue.is_liquidation_chain:
        surge_req = venue.normal_daily_gas_usd * crash_surge_multiplier
        return max(venue.min_gas_float_usd, surge_req)
    return max(venue.min_gas_float_usd, venue.normal_daily_gas_usd)


def _venue_tail_daily_ev(venue: VenueBudgetSpec) -> Decimal:
    return (venue.crash_day_ev_usd * venue.annual_crash_days) / _DAYS_PER_YEAR


def _venue_risk_adjusted_ev(venue: VenueBudgetSpec) -> Decimal:
    return venue.expected_daily_net_usd + _venue_tail_daily_ev(venue)


def _solve_exact_knapsack(
    candidates: list[tuple[VenueBudgetSpec, Decimal, Decimal]],
    budget_limit: Decimal,
) -> tuple[list[int], str]:
    """Exact 0/1 knapsack maximizing risk-adjusted daily EV within exact Decimal budget.

    Each element of ``candidates`` is ``(spec, cost_usd, value_ev_usd)``.
    Deterministic tie-breaking: higher value_ev -> higher daily net EV -> lower cost ->
    lexicographically smaller venue_id tuple.
    """
    n = len(candidates)
    if n == 0 or budget_limit <= _ZERO:
        return [], "EXACT_BRANCH_AND_BOUND"

    # Sort descending by value-per-dollar for tight branch-and-bound upper bounds
    order = sorted(
        range(n),
        key=lambda i: (
            -(candidates[i][2] / candidates[i][1]) if candidates[i][1] > _ZERO else _D("-1e30"),
            -candidates[i][2],
            candidates[i][0].priority_rank,
            candidates[i][0].venue_id,
        ),
    )

    if n > _MAX_EXACT_KNAPSACK:
        chosen: list[int] = []
        spent = _ZERO
        for orig_idx in order:
            _spec, cost, val = candidates[orig_idx]
            if val > _ZERO and spent + cost <= budget_limit:
                chosen.append(orig_idx)
                spent += cost
        return sorted(chosen), "GREEDY_EFFICIENCY"

    ordered = [candidates[i] for i in order]
    # Precompute positive-value suffix sums for fast optimistic bound
    pos_suffix_val: list[Decimal] = [_ZERO] * (n + 1)
    for i in range(n - 1, -1, -1):
        pos_suffix_val[i] = pos_suffix_val[i + 1] + max(_ZERO, ordered[i][2])

    best_key: tuple[Decimal, Decimal, Decimal, tuple[str, ...]] | None = None
    best_indices: list[int] = []
    nodes = 0
    truncated = False

    def _fractional_upper_bound(idx: int, rem_budget: Decimal, cur_val: Decimal) -> Decimal:
        if rem_budget <= _ZERO or idx >= n:
            return cur_val
        ub = cur_val
        rem = rem_budget
        for j in range(idx, n):
            _sp, c, v = ordered[j]
            if v <= _ZERO:
                continue
            if c <= _ZERO:
                ub += v
            elif c <= rem:
                ub += v
                rem -= c
            else:
                ub += v * (rem / c)
                break
        return ub

    current_pick: list[int] = []

    def _dfs(idx: int, spent: Decimal, cur_val: Decimal, cur_base_net: Decimal) -> None:
        nonlocal best_key, best_indices, nodes, truncated
        nodes += 1
        if nodes > _MAX_BNB_NODES:
            truncated = True
            return

        if idx == n:
            ids_tuple = tuple(sorted(candidates[order[k]][0].venue_id for k in current_pick))
            cand_key = (cur_val, cur_base_net, -spent, ids_tuple)
            if best_key is None:
                best_key = cand_key
                best_indices = [order[k] for k in current_pick]
            else:
                # Prefer higher cur_val, higher cur_base_net, lower spent, smaller venue_id tuple
                if (
                    cand_key[0] > best_key[0]
                    or (cand_key[0] == best_key[0] and cand_key[1] > best_key[1])
                    or (
                        cand_key[0] == best_key[0]
                        and cand_key[1] == best_key[1]
                        and cand_key[2] > best_key[2]
                    )
                    or (
                        cand_key[0] == best_key[0]
                        and cand_key[1] == best_key[1]
                        and cand_key[2] == best_key[2]
                        and ids_tuple < best_key[3]
                    )
                ):
                    best_key = cand_key
                    best_indices = [order[k] for k in current_pick]
            return

        rem = budget_limit - spent
        if best_key is not None:
            if cur_val + pos_suffix_val[idx] < best_key[0]:
                return
            if _fractional_upper_bound(idx, rem, cur_val) < best_key[0]:
                return

        spec, cost, val = ordered[idx]
        # Branch 1: include (only if value > 0 and fits budget)
        if val > _ZERO and spent + cost <= budget_limit:
            current_pick.append(idx)
            _dfs(idx + 1, spent + cost, cur_val + val, cur_base_net + spec.expected_daily_net_usd)
            current_pick.pop()
            if truncated:
                return

        # Branch 2: exclude
        _dfs(idx + 1, spent, cur_val, cur_base_net)

    _dfs(0, _ZERO, _ZERO, _ZERO)
    mode = "EXACT_BRANCH_AND_BOUND" if not truncated else "BOUNDED_BRANCH_AND_BOUND"
    return sorted(best_indices), mode


def allocate_zero_cap_fleet(
    total_budget_usd: Decimal | int | str,
    venues: Sequence[VenueBudgetSpec | Mapping[str, Any]] | None = None,
    *,
    crash_surge_multiplier: Decimal | int | str = MIN_CRASH_SURGE_MULTIPLIER,
    min_reserve_ratio: Decimal | int | str = _ZERO,
    zero_collateral_only: bool = True,
    max_launch_wave: int | None = None,
    mandatory_venue_ids: Sequence[str] = (),
    paused_venue_ids: Sequence[str] = (),
    halted_chains: Sequence[str] = (),
    tier_label: str = "custom",
) -> FleetAllocationReport:
    """Allocate a finite USD launch/monthly budget across zero-capital venues.

    Enforces:
    - Exact 60-digit Decimal arithmetic and exact USD conservation:
      ``allocated_infra_usd + allocated_gas_usd + unallocated_reserve_usd == total_budget_usd``.
    - Crash-Day Gas-Surge Reserve: every liquidation chain receives
      ``>= crash_surge_multiplier * normal_daily_gas_usd`` with
      ``crash_surge_multiplier >= Decimal("3")``.
    - Zero-collateral discipline (``COLLATERAL_BUDGET_USD == 0``).
    - Exclusion of paused venues (14d discipline) and halted chains (revert breaker).
    """
    with localcontext(_CTX):
        budget = _nonneg_decimal(total_budget_usd, "total_budget_usd")
        surge_mult = _strict_decimal(crash_surge_multiplier, "crash_surge_multiplier")
        if surge_mult < MIN_CRASH_SURGE_MULTIPLIER:
            raise MetaOrchestratorError(
                f"crash_surge_multiplier must be >= {MIN_CRASH_SURGE_MULTIPLIER} to protect against crash-day gas exhaustion"
            )
        reserve_ratio = _bounded_decimal(min_reserve_ratio, "min_reserve_ratio", _ZERO, _ONE, high_open=True)
        zero_collat = _strict_bool(zero_collateral_only, "zero_collateral_only")
        wave_cap = None if max_launch_wave is None else _strict_int(max_launch_wave, "max_launch_wave", 1, 10)
        label = _clean_identifier(tier_label, "tier_label")

        catalog = list(DEFAULT_ZERO_CAP_FLEET) if venues is None else _coerce_venues(venues)

        if not isinstance(mandatory_venue_ids, (list, tuple, set, frozenset)):
            raise MetaOrchestratorError("mandatory_venue_ids must be a sequence")
        if not isinstance(paused_venue_ids, (list, tuple, set, frozenset)):
            raise MetaOrchestratorError("paused_venue_ids must be a sequence")
        if not isinstance(halted_chains, (list, tuple, set, frozenset)):
            raise MetaOrchestratorError("halted_chains must be a sequence")

        mandatory_set = {_clean_identifier(x, "mandatory_venue_id") for x in mandatory_venue_ids}
        paused_set = {_clean_identifier(x, "paused_venue_id") for x in paused_venue_ids}
        halted_chain_set = {_clean_identifier(x, "halted_chain").lower() for x in halted_chains}

        catalog_ids = {v.venue_id for v in catalog}
        missing_mandatory = sorted(mandatory_set - catalog_ids)
        if missing_mandatory:
            raise MetaOrchestratorError(f"mandatory_venue_ids not found in catalog: {missing_mandatory}")

        spendable_budget = budget * (_ONE - reserve_ratio)

        unfunded: list[tuple[str, str]] = []
        mandatory_specs: list[VenueBudgetSpec] = []
        optional_candidates: list[tuple[VenueBudgetSpec, Decimal, Decimal]] = []

        for v in catalog:
            if zero_collat and v.collateral_required_usd > _ZERO:
                if v.venue_id in mandatory_set:
                    raise MetaOrchestratorError(
                        f"mandatory venue {v.venue_id!r} violates zero_collateral_only mandate"
                    )
                unfunded.append((v.venue_id, "NON_ZERO_COLLATERAL_REJECTED"))
                continue
            if v.chain in halted_chain_set:
                unfunded.append((v.venue_id, "CHAIN_HALTED_BY_REVERT_BREAKER"))
                continue
            if v.venue_id in paused_set:
                unfunded.append((v.venue_id, "PAUSED_BY_14D_DISCIPLINE"))
                continue
            if wave_cap is not None and v.launch_wave > wave_cap:
                if v.venue_id in mandatory_set:
                    raise MetaOrchestratorError(
                        f"mandatory venue {v.venue_id!r} exceeds max_launch_wave={wave_cap}"
                    )
                unfunded.append((v.venue_id, f"DEFERRED_BEYOND_WAVE_{wave_cap}"))
                continue

            req_gas = _required_gas_float_usd(v, surge_mult)
            total_cost = v.monthly_infra_usd + req_gas
            risk_adj_ev = _venue_risk_adjusted_ev(v)

            if v.venue_id in mandatory_set:
                mandatory_specs.append(v)
            elif risk_adj_ev <= _ZERO:
                unfunded.append((v.venue_id, "NON_POSITIVE_RISK_ADJUSTED_EV"))
            else:
                optional_candidates.append((v, total_cost, risk_adj_ev))

        mandatory_cost = _ZERO
        for mv in mandatory_specs:
            mandatory_cost += mv.monthly_infra_usd + _required_gas_float_usd(mv, surge_mult)

        if mandatory_cost > spendable_budget:
            raise MetaOrchestratorError(
                f"mandatory venues require ${mandatory_cost} which exceeds spendable budget ${spendable_budget}"
            )

        remaining_spendable = spendable_budget - mandatory_cost
        chosen_opt_indices, solver_mode = _solve_exact_knapsack(optional_candidates, remaining_spendable)
        chosen_opt_set = set(chosen_opt_indices)

        selected_specs: list[VenueBudgetSpec] = list(mandatory_specs)
        for idx, (v, _cost, _ev) in enumerate(optional_candidates):
            if idx in chosen_opt_set:
                selected_specs.append(v)
            else:
                unfunded.append((v.venue_id, "BUDGET_CONSTRAINED"))

        selected_specs.sort(key=lambda s: (s.launch_wave, s.priority_rank, s.venue_id))
        unfunded.sort(key=lambda pair: pair[0])

        allocations: list[VenueAllocation] = []
        total_infra = _ZERO
        total_gas = _ZERO
        total_daily_net = _ZERO
        total_tail_ev = _ZERO
        total_risk_adj = _ZERO
        all_crash_ok = True

        for v in selected_specs:
            req_gas = _required_gas_float_usd(v, surge_mult)
            alloc_infra = v.monthly_infra_usd
            alloc_gas = req_gas
            surge_reserve = max(_ZERO, alloc_gas - v.normal_daily_gas_usd)
            if v.normal_daily_gas_usd > _ZERO:
                surge_multiple: Decimal | None = alloc_gas / v.normal_daily_gas_usd
            else:
                surge_multiple = None

            if v.is_liquidation_chain:
                crash_ok = (
                    (alloc_gas >= v.normal_daily_gas_usd * surge_mult)
                    and (surge_multiple is None or surge_multiple >= MIN_CRASH_SURGE_MULTIPLIER)
                )
            else:
                crash_ok = alloc_gas >= v.normal_daily_gas_usd

            if not crash_ok:
                all_crash_ok = False

            gas_tokens = alloc_gas / v.gas_token_price_usd
            venue_total = alloc_infra + alloc_gas
            tail_daily = _venue_tail_daily_ev(v)
            risk_adj = v.expected_daily_net_usd + tail_daily

            total_infra += alloc_infra
            total_gas += alloc_gas
            total_daily_net += v.expected_daily_net_usd
            total_tail_ev += tail_daily
            total_risk_adj += risk_adj

            allocations.append(
                VenueAllocation(
                    venue_id=v.venue_id,
                    chain=v.chain,
                    chain_family=v.chain_family,
                    gas_token=v.gas_token,
                    protocols=v.protocols,
                    launch_wave=v.launch_wave,
                    is_liquidation_chain=v.is_liquidation_chain,
                    is_crash_watchdog=v.is_crash_watchdog,
                    collateral_allocated_usd=COLLATERAL_BUDGET_USD,
                    allocated_infra_usd=alloc_infra,
                    normal_daily_gas_usd=v.normal_daily_gas_usd,
                    required_crash_surge_gas_usd=req_gas,
                    allocated_gas_usd=alloc_gas,
                    crash_surge_reserve_usd=surge_reserve,
                    gas_surge_multiple=surge_multiple,
                    gas_tokens_allocated=gas_tokens,
                    total_allocated_usd=venue_total,
                    expected_daily_net_usd=v.expected_daily_net_usd,
                    expected_tail_daily_ev_usd=tail_daily,
                    risk_adjusted_daily_ev_usd=risk_adj,
                    crash_day_reserve_ok=crash_ok,
                )
            )

        total_allocated = total_infra + total_gas
        unallocated_reserve = budget - total_allocated
        conservation_ok = (
            total_infra >= _ZERO
            and total_gas >= _ZERO
            and unallocated_reserve >= _ZERO
            and (total_infra + total_gas + unallocated_reserve == budget)
            and all(a.collateral_allocated_usd == COLLATERAL_BUDGET_USD for a in allocations)
        )
        if not conservation_ok:
            raise MetaOrchestratorError("internal USD budget conservation invariant violated")

        return FleetAllocationReport(
            total_budget_usd=budget,
            collateral_budget_usd=COLLATERAL_BUDGET_USD,
            crash_surge_multiplier=surge_mult,
            min_reserve_ratio=reserve_ratio,
            zero_collateral_only=zero_collat,
            solver_mode=solver_mode,
            tier_label=label,
            funded_venues=tuple(allocations),
            unfunded_venues=tuple(unfunded),
            allocated_infra_usd=total_infra,
            allocated_gas_usd=total_gas,
            unallocated_reserve_usd=unallocated_reserve,
            total_allocated_usd=total_allocated,
            total_expected_daily_net_usd=total_daily_net,
            total_expected_tail_daily_ev_usd=total_tail_ev,
            total_risk_adjusted_daily_ev_usd=total_risk_adj,
            all_crash_reserves_ok=all_crash_ok,
            conservation_ok=conservation_ok,
        )


# ---------------------------------------------------------------------------
# Capability 2: 14-Day Empirical Keep / Pause / Rotate Discipline
# ---------------------------------------------------------------------------


def evaluate_14d_venue_discipline(
    performances: Sequence[Venue14dPerformance | Mapping[str, Any]],
    *,
    queued_venues: Sequence[VenueBudgetSpec | Mapping[str, Any]] = (),
    now_ms: int = SAMPLE_NOW_MS,
    config: Discipline14dConfig | Mapping[str, Any] | None = None,
) -> Discipline14dReport:
    """Evaluate realized 14-day net PnL vs infra burn and rotate freed VPS/RPC budget.

    Exact rules:
    - Active venues:
      * ``PAUSE_AND_ROTATE`` if ``realized_14d_net < 1.5x infra_14d`` OR
        ``revert_gas_ratio > max_revert_gas_ratio``.
      * ``KEEP_AND_SCALE`` if ``realized_14d_net >= 2.0x infra_14d`` AND
        ``rpc_reliability_pct >= 99.0`` AND ``revert_gas_ratio <= max_revert_gas_ratio``.
      * ``HOLD_AND_TUNE`` otherwise (clears ``1.5x`` and revert cap, awaits ``>= 2.0x``
        or ``>= 99%`` RPC reliability before scaling).
    - Crash-convexity watchdogs (e.g., Plasma):
      * ``WATCH_PASSIVE`` if ``monthly_infra_usd <= $90/mo``,
        ``expected_annual_tail_ev_usd >= watchdog_min_tail_ev_multiple * monthly_infra_usd * 12``,
        ``rpc_reliability_pct >= 99.0``, and ``revert_gas_ratio <= max_revert_gas_ratio``.
      * ``PAUSE_AND_ROTATE`` if burn exceeds ``$90/mo``, tail EV no longer justifies burn,
        RPC reliability drops below ``99%``, or revert-gas ratio exceeds cap.
    - Freed VPS/RPC monthly infra budget from all ``PAUSE_AND_ROTATE`` venues is
      automatically reallocated to the highest-ranked affordable zero-collateral
      queued venue(s) with exact USD conservation.
    """
    with localcontext(_CTX):
        eval_now = _strict_int(now_ms, "now_ms", 0, _MAX_EPOCH_MS)
        cfg = (
            Discipline14dConfig()
            if config is None
            else _coerce_dataclass(config, Discipline14dConfig, _DISC_CFG_FIELDS)
        )

        if not isinstance(performances, (list, tuple)):
            raise MetaOrchestratorError("performances must be a list or tuple")
        if len(performances) > _MAX_VENUES:
            raise MetaOrchestratorError(f"performances exceeds maximum supported count ({_MAX_VENUES})")

        parsed_perf: list[Venue14dPerformance] = []
        seen_ids: set[str] = set()
        for item in performances:
            rec = _coerce_dataclass(item, Venue14dPerformance, _PERF_FIELDS)
            if rec.venue_id in seen_ids:
                raise MetaOrchestratorError(f"duplicate performance venue_id: {rec.venue_id}")
            if rec.timestamp_ms > eval_now:
                raise StaleTelemetryError(f"venue {rec.venue_id!r} performance is dated after now_ms")
            if cfg.max_telemetry_age_ms is not None and (eval_now - rec.timestamp_ms) > cfg.max_telemetry_age_ms:
                raise StaleTelemetryError(f"venue {rec.venue_id!r} performance telemetry is stale")
            seen_ids.add(rec.venue_id)
            parsed_perf.append(rec)

        parsed_queue = _coerce_venues(queued_venues)
        # Reject queued venues that duplicate already-evaluated active venues
        active_set = {p.venue_id for p in parsed_perf}

        eval_days_d = _D(cfg.eval_window_days)
        month_days_d = _D(cfg.month_days)
        twelve = _D("12")

        decisions: list[VenueDisciplineDecision] = []
        keep_ids: list[str] = []
        watch_ids: list[str] = []
        hold_ids: list[str] = []
        pause_ids: list[str] = []
        paused_sources: list[VenueDisciplineDecision] = []

        for p in sorted(parsed_perf, key=lambda r: r.venue_id):
            infra_14d = (p.monthly_infra_usd * eval_days_d) / month_days_d
            annual_infra = p.monthly_infra_usd * twelve
            if infra_14d > _ZERO:
                net_ratio: Decimal | None = p.realized_14d_net_usd / infra_14d
            else:
                net_ratio = None
            if annual_infra > _ZERO:
                tail_ratio: Decimal | None = p.expected_annual_tail_ev_usd / annual_infra
            else:
                tail_ratio = None

            # Exact rational cross-multiplied threshold comparisons (zero repeating-decimal drift)
            lhs_scaled = p.realized_14d_net_usd * month_days_d
            keep_rhs = cfg.keep_scale_multiple * p.monthly_infra_usd * eval_days_d
            pause_rhs = cfg.pause_rotate_multiple * p.monthly_infra_usd * eval_days_d

            meets_keep_multiple = (lhs_scaled >= keep_rhs) if p.monthly_infra_usd > _ZERO else (p.realized_14d_net_usd > _ZERO)
            below_pause_multiple = (lhs_scaled < pause_rhs) if p.monthly_infra_usd > _ZERO else (p.realized_14d_net_usd < _ZERO)
            rpc_ok = p.rpc_reliability_pct >= cfg.min_rpc_reliability_pct
            revert_ok = p.revert_gas_ratio <= cfg.max_revert_gas_ratio

            reasons: list[str] = []
            if p.is_crash_watchdog:
                burn_ok = p.monthly_infra_usd <= cfg.max_watchdog_monthly_infra_usd
                tail_ok = (
                    p.expected_annual_tail_ev_usd >= cfg.watchdog_min_tail_ev_multiple * annual_infra
                    if annual_infra > _ZERO
                    else p.expected_annual_tail_ev_usd > _ZERO
                )
                if burn_ok and tail_ok and rpc_ok and revert_ok:
                    decision = DECISION_WATCH_PASSIVE
                    reasons.append("CRASH_CONVEXITY_WATCHDOG_EXEMPT")
                    reasons.append("QUIET_BURN_WITHIN_WATCHDOG_CAP")
                    reasons.append("TAIL_EV_JUSTIFIES_PASSIVE_KEEP")
                else:
                    decision = DECISION_PAUSE_AND_ROTATE
                    if not burn_ok:
                        reasons.append("WATCHDOG_INFRA_EXCEEDS_CAP")
                    if not tail_ok:
                        reasons.append("WATCHDOG_TAIL_EV_INSUFFICIENT")
                    if not rpc_ok:
                        reasons.append("RPC_RELIABILITY_BELOW_THRESHOLD")
                    if not revert_ok:
                        reasons.append("REVERT_GAS_RATIO_EXCEEDS_CAP")
            else:
                if not revert_ok or below_pause_multiple:
                    decision = DECISION_PAUSE_AND_ROTATE
                    if below_pause_multiple:
                        reasons.append("REALIZED_14D_NET_BELOW_PAUSE_FLOOR")
                    if not revert_ok:
                        reasons.append("REVERT_GAS_RATIO_EXCEEDS_CAP")
                    if not rpc_ok:
                        reasons.append("RPC_RELIABILITY_BELOW_THRESHOLD")
                elif meets_keep_multiple and rpc_ok:
                    decision = DECISION_KEEP_AND_SCALE
                    reasons.append("REALIZED_14D_NET_CLEARS_SCALE_THRESHOLD")
                    reasons.append("RPC_RELIABILITY_HEALTHY")
                else:
                    decision = DECISION_HOLD_AND_TUNE
                    if not meets_keep_multiple:
                        reasons.append("HYSTERESIS_BAND_BETWEEN_PAUSE_AND_SCALE")
                    if not rpc_ok:
                        reasons.append("RPC_RELIABILITY_DEGRADED_HOLD_SCALING")

            freed_infra = p.monthly_infra_usd if decision == DECISION_PAUSE_AND_ROTATE else _ZERO

            dec_obj = VenueDisciplineDecision(
                venue_id=p.venue_id,
                chain=p.chain,
                decision=decision,
                reasons=tuple(reasons),
                monthly_infra_usd=p.monthly_infra_usd,
                infra_cost_14d_usd=infra_14d,
                realized_14d_net_usd=p.realized_14d_net_usd,
                net_to_14d_infra_ratio=net_ratio,
                rpc_reliability_pct=p.rpc_reliability_pct,
                revert_gas_ratio=p.revert_gas_ratio,
                is_crash_watchdog=p.is_crash_watchdog,
                expected_annual_tail_ev_usd=p.expected_annual_tail_ev_usd,
                annual_infra_burn_usd=annual_infra,
                tail_ev_to_annual_infra_ratio=tail_ratio,
                freed_monthly_infra_usd=freed_infra,
            )
            decisions.append(dec_obj)

            if decision == DECISION_KEEP_AND_SCALE:
                keep_ids.append(p.venue_id)
            elif decision == DECISION_WATCH_PASSIVE:
                watch_ids.append(p.venue_id)
            elif decision == DECISION_HOLD_AND_TUNE:
                hold_ids.append(p.venue_id)
            else:
                pause_ids.append(p.venue_id)
                paused_sources.append(dec_obj)

        total_freed = sum((d.freed_monthly_infra_usd for d in paused_sources), _ZERO)

        # Rank eligible zero-collateral queued venues not already active
        eligible_queue = [
            q for q in parsed_queue
            if q.venue_id not in active_set and q.collateral_required_usd == _ZERO
        ]

        def _queue_eff(v: VenueBudgetSpec) -> Decimal:
            ev = _venue_risk_adjusted_ev(v)
            if v.monthly_infra_usd > _ZERO:
                return ev / v.monthly_infra_usd
            return ev

        eligible_queue.sort(
            key=lambda q: (q.priority_rank, -_queue_eff(q), q.monthly_infra_usd, q.venue_id)
        )

        # Allocate freed VPS/RPC budget strictly preserving exact USD conservation
        remaining_freed = total_freed
        # Track per-source remaining freed dollars for clear provenance
        source_balances: list[list[Any]] = [
            [d.venue_id, d.freed_monthly_infra_usd] for d in paused_sources if d.freed_monthly_infra_usd > _ZERO
        ]

        rotations: list[BudgetRotationPlan] = []
        unallocated_queue: list[str] = []

        for q in eligible_queue:
            need = q.monthly_infra_usd
            if need <= _ZERO or need > remaining_freed:
                unallocated_queue.append(q.venue_id)
                continue

            # Draw exact dollars from paused source buckets
            drawn = _ZERO
            used_sources: list[str] = []
            for bucket in source_balances:
                if drawn == need:
                    break
                avail: Decimal = bucket[1]
                if avail <= _ZERO:
                    continue
                take = min(avail, need - drawn)
                bucket[1] = avail - take
                drawn += take
                used_sources.append(bucket[0])

            remaining_freed -= drawn
            rotations.append(
                BudgetRotationPlan(
                    to_venue_id=q.venue_id,
                    to_chain=q.chain,
                    reallocated_monthly_infra_usd=drawn,
                    source_venue_ids=tuple(used_sources),
                    expected_daily_net_usd=q.expected_daily_net_usd,
                    queued_efficiency_score=_queue_eff(q),
                )
            )

        total_reallocated = sum((r.reallocated_monthly_infra_usd for r in rotations), _ZERO)
        unassigned_freed = total_freed - total_reallocated
        conservation_ok = (
            total_freed >= _ZERO
            and total_reallocated >= _ZERO
            and unassigned_freed >= _ZERO
            and (total_reallocated + unassigned_freed == total_freed)
        )
        if not conservation_ok:
            raise MetaOrchestratorError("internal 14d budget-rotation conservation invariant violated")

        return Discipline14dReport(
            evaluated_at_ms=eval_now,
            decisions=tuple(decisions),
            keep_and_scale_ids=tuple(keep_ids),
            watch_passive_ids=tuple(watch_ids),
            hold_and_tune_ids=tuple(hold_ids),
            pause_and_rotate_ids=tuple(pause_ids),
            rotations=tuple(rotations),
            unallocated_queued_ids=tuple(unallocated_queue),
            total_freed_monthly_infra_usd=total_freed,
            total_reallocated_monthly_infra_usd=total_reallocated,
            unassigned_freed_monthly_infra_usd=unassigned_freed,
            rotation_conservation_ok=conservation_ok,
        )


# ---------------------------------------------------------------------------
# Capability 3: Global Cross-Chain Revert-Gas Circuit Breaker
# ---------------------------------------------------------------------------


def check_global_revert_breaker(
    events: Sequence[RevertGasEvent | Mapping[str, Any]],
    *,
    now_ms: int,
    chains: Sequence[str] | None = None,
    chain_heartbeats_ms: Mapping[str, int] | None = None,
    config: GlobalRevertBreakerConfig | Mapping[str, Any] | None = None,
) -> GlobalRevertBreakerReport:
    """Enforce per-chain rolling 1h AND portfolio-wide rolling 24h revert-gas caps.

    Isolates degraded chains (halting only breached/faulted chains so healthy
    uncorrelated chains keep printing) while tripping a full portfolio halt if
    combined 24h revert gas reaches the portfolio ceiling.
    """
    with localcontext(_CTX):
        eval_now = _strict_int(now_ms, "now_ms", 0, _MAX_EPOCH_MS)
        cfg = (
            GlobalRevertBreakerConfig()
            if config is None
            else _coerce_dataclass(config, GlobalRevertBreakerConfig, _BREAKER_CFG_FIELDS)
        )

        if not isinstance(events, (list, tuple)):
            raise MetaOrchestratorError("events must be a list or tuple")
        if len(events) > _MAX_EVENTS:
            raise MetaOrchestratorError(f"events exceeds maximum supported count ({_MAX_EVENTS})")

        parsed_events: list[RevertGasEvent] = []
        seen_eids: set[str] = set()
        for item in events:
            ev = _coerce_dataclass(item, RevertGasEvent, _EVENT_FIELDS)
            if ev.event_id in seen_eids:
                raise MetaOrchestratorError(f"duplicate revert event_id: {ev.event_id}")
            if ev.timestamp_ms > eval_now:
                raise StaleTelemetryError(f"revert event {ev.event_id!r} is dated after now_ms")
            seen_eids.add(ev.event_id)
            parsed_events.append(ev)

        tracked_chains: set[str] = set()
        if chains is not None:
            if not isinstance(chains, (list, tuple, set, frozenset)):
                raise MetaOrchestratorError("chains must be a sequence")
            for c in chains:
                tracked_chains.add(_clean_identifier(c, "chain").lower())

        if chain_heartbeats_ms is not None:
            if not isinstance(chain_heartbeats_ms, Mapping):
                raise MetaOrchestratorError("chain_heartbeats_ms must be a mapping")
            _refuse_forbidden_keys(chain_heartbeats_ms)
            for k, ts in chain_heartbeats_ms.items():
                cname = _clean_identifier(k, "chain").lower()
                hb_ts = _strict_int(ts, f"chain_heartbeats_ms[{k}]", 0, _MAX_EPOCH_MS)
                if hb_ts > eval_now:
                    raise StaleTelemetryError(f"heartbeat for chain {cname!r} is dated after now_ms")
                if eval_now - hb_ts > cfg.max_telemetry_age_ms:
                    raise StaleTelemetryError(f"heartbeat telemetry for chain {cname!r} is stale")
                tracked_chains.add(cname)

        for ev in parsed_events:
            tracked_chains.add(ev.chain)

        start_1h_ms = eval_now - cfg.chain_window_s * 1_000
        start_24h_ms = eval_now - cfg.portfolio_window_s * 1_000

        by_chain_1h: dict[str, Decimal] = {c: _ZERO for c in tracked_chains}
        by_chain_24h: dict[str, Decimal] = {c: _ZERO for c in tracked_chains}
        count_1h: dict[str, int] = {c: 0 for c in tracked_chains}
        count_24h: dict[str, int] = {c: 0 for c in tracked_chains}
        hard_faults_1h: dict[str, list[str]] = {c: [] for c in tracked_chains}

        for ev in parsed_events:
            in_24h = start_24h_ms <= ev.timestamp_ms <= eval_now
            in_1h = start_1h_ms <= ev.timestamp_ms <= eval_now
            if ev.status != STATUS_LANDED_PROFIT:
                if in_24h:
                    by_chain_24h[ev.chain] += ev.revert_gas_usd
                    count_24h[ev.chain] += 1
                if in_1h:
                    by_chain_1h[ev.chain] += ev.revert_gas_usd
                    count_1h[ev.chain] += 1
                    if ev.status in HARD_FAULT_STATUSES:
                        hard_faults_1h[ev.chain].append(ev.status)

        portfolio_1h = sum(by_chain_1h.values(), _ZERO)
        portfolio_24h = sum(by_chain_24h.values(), _ZERO)
        portfolio_util = portfolio_24h / cfg.max_portfolio_24h_revert_gas_usd
        global_halt_active = portfolio_24h >= cfg.max_portfolio_24h_revert_gas_usd

        global_warnings: list[str] = []
        if not global_halt_active and portfolio_util >= cfg.warn_utilization_ratio:
            global_warnings.append("PORTFOLIO_24H_REVERT_GAS_NEAR_CAP")

        chain_states: list[ChainRevertState] = []
        halted_chains: list[str] = []
        active_chains: list[str] = []
        overrides = cfg.chain_1h_caps_usd or {}

        for c in sorted(tracked_chains):
            cap_1h = overrides.get(c, cfg.max_chain_1h_revert_gas_usd)
            spent_1h = by_chain_1h[c]
            spent_24h = by_chain_24h[c]
            util_1h = spent_1h / cap_1h
            faults = hard_faults_1h[c]

            triggers: list[str] = []
            warnings: list[str] = []

            if faults:
                for st in sorted(set(faults)):
                    triggers.append(f"HARD_FAULT_{st}")
            if spent_1h >= cap_1h:
                triggers.append("CHAIN_1H_REVERT_GAS_CAP_REACHED")
            if global_halt_active:
                triggers.append("PORTFOLIO_24H_REVERT_GAS_CAP_REACHED")

            if global_halt_active:
                state = BREAKER_HALT_PORTFOLIO_24H
                can_broadcast = False
            elif faults:
                state = BREAKER_HALT_HARD_SAFETY
                can_broadcast = False
            elif spent_1h >= cap_1h:
                state = BREAKER_HALT_CHAIN_1H
                can_broadcast = False
            elif util_1h >= cfg.warn_utilization_ratio:
                state = BREAKER_WARN
                can_broadcast = True
                warnings.append("CHAIN_1H_REVERT_GAS_NEAR_CAP")
            else:
                state = BREAKER_RUNNING
                can_broadcast = True

            if can_broadcast:
                active_chains.append(c)
            else:
                halted_chains.append(c)

            chain_states.append(
                ChainRevertState(
                    chain=c,
                    state=state,
                    can_broadcast=can_broadcast,
                    triggers=tuple(triggers),
                    warnings=tuple(warnings),
                    chain_1h_cap_usd=cap_1h,
                    rolling_1h_revert_gas_usd=spent_1h,
                    rolling_1h_utilization=util_1h,
                    rolling_24h_revert_gas_usd=spent_24h,
                    window_1h_revert_count=count_1h[c],
                    window_24h_revert_count=count_24h[c],
                    hard_fault_count_1h=len(faults),
                )
            )

        if global_halt_active:
            global_state = GLOBAL_STATE_HALT_PORTFOLIO
        elif halted_chains:
            global_state = GLOBAL_STATE_PARTIAL_HALT
        else:
            global_state = GLOBAL_STATE_RUNNING

        sum_1h = sum((cs.rolling_1h_revert_gas_usd for cs in chain_states), _ZERO)
        sum_24h = sum((cs.rolling_24h_revert_gas_usd for cs in chain_states), _ZERO)
        conservation_ok = (sum_1h == portfolio_1h) and (sum_24h == portfolio_24h)
        if not conservation_ok:
            raise MetaOrchestratorError("internal revert-gas conservation invariant violated")

        return GlobalRevertBreakerReport(
            evaluated_at_ms=eval_now,
            global_state=global_state,
            global_halt_active=global_halt_active,
            portfolio_24h_cap_usd=cfg.max_portfolio_24h_revert_gas_usd,
            portfolio_rolling_1h_revert_gas_usd=portfolio_1h,
            portfolio_rolling_24h_revert_gas_usd=portfolio_24h,
            portfolio_24h_utilization=portfolio_util,
            halted_chains=tuple(halted_chains),
            active_chains=tuple(active_chains),
            chain_states=tuple(chain_states),
            warnings=tuple(global_warnings),
            conservation_ok=conservation_ok,
        )


# ---------------------------------------------------------------------------
# Capability 4: Unified Deterministic Meta-Orchestrator & Tamper Sealing
# ---------------------------------------------------------------------------


def run_meta_orchestrator(
    *,
    total_budget_usd: Decimal | int | str | None = None,
    now_ms: int = SAMPLE_NOW_MS,
    budget_tier: str | None = None,
    venues: Sequence[VenueBudgetSpec | Mapping[str, Any]] | None = None,
    performance_14d: Sequence[Venue14dPerformance | Mapping[str, Any]] = (),
    queued_venues: Sequence[VenueBudgetSpec | Mapping[str, Any]] = (),
    revert_events: Sequence[RevertGasEvent | Mapping[str, Any]] = (),
    chain_heartbeats_ms: Mapping[str, int] | None = None,
    crash_surge_multiplier: Decimal | int | str = MIN_CRASH_SURGE_MULTIPLIER,
    min_reserve_ratio: Decimal | int | str = _ZERO,
    zero_collateral_only: bool = True,
    max_launch_wave: int | None = None,
    mandatory_venue_ids: Sequence[str] = (),
    discipline_config: Discipline14dConfig | Mapping[str, Any] | None = None,
    breaker_config: GlobalRevertBreakerConfig | Mapping[str, Any] | None = None,
    historical_frames: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run the full deterministic zero-capital meta-allocator and emit a sealed report.

    Execution order:
    1. Resolve tier presets (if ``budget_tier`` is given) and validate all inputs.
    2. Evaluate ``check_global_revert_breaker`` across all tracked chains.
    3. Evaluate ``evaluate_14d_venue_discipline`` and compute VPS/RPC rotations.
    4. Merge rotated queued venues into the candidate pool, exclude paused venues
       and halted chains, and run ``allocate_zero_cap_fleet`` with exact USD
       conservation and ``>= 3x`` crash-day gas reserves.
    5. Seal canonical JSON payload with ``report_sha256``.
    """
    with localcontext(_CTX):
        eval_now = _strict_int(now_ms, "now_ms", 0, _MAX_EPOCH_MS)

        tier_label = "custom"
        resolved_budget = total_budget_usd
        resolved_wave = max_launch_wave
        resolved_mandatory: tuple[str, ...] = tuple(mandatory_venue_ids)

        if budget_tier is not None:
            if not isinstance(budget_tier, str) or budget_tier not in BUDGET_TIER_PRESETS:
                raise MetaOrchestratorError(
                    f"budget_tier must be one of {sorted(BUDGET_TIER_PRESETS)}"
                )
            preset = BUDGET_TIER_PRESETS[budget_tier]
            tier_label = budget_tier
            if resolved_budget is None:
                resolved_budget = preset["total_budget_usd"]
            if resolved_wave is None:
                resolved_wave = preset["max_launch_wave"]
            if not resolved_mandatory:
                resolved_mandatory = tuple(preset["mandatory_venue_ids"])

        if resolved_budget is None:
            raise MetaOrchestratorError("provide total_budget_usd or a valid budget_tier")

        base_catalog = list(DEFAULT_ZERO_CAP_FLEET) if venues is None else _coerce_venues(venues)
        parsed_queue = _coerce_venues(queued_venues)

        # Track all chains across base catalog + queued venues + performance + events
        all_chains = sorted({v.chain for v in base_catalog} | {q.chain for q in parsed_queue})

        breaker_report = check_global_revert_breaker(
            revert_events,
            now_ms=eval_now,
            chains=all_chains,
            chain_heartbeats_ms=chain_heartbeats_ms,
            config=breaker_config,
        )

        discipline_report = evaluate_14d_venue_discipline(
            performance_14d,
            queued_venues=parsed_queue,
            now_ms=eval_now,
            config=discipline_config,
        )

        # Promote queued venues that received rotated VPS/RPC budget
        promoted_ids = {r.to_venue_id for r in discipline_report.rotations}
        existing_ids = {v.venue_id for v in base_catalog}
        effective_catalog = list(base_catalog)
        for q in parsed_queue:
            if q.venue_id in promoted_ids and q.venue_id not in existing_ids:
                effective_catalog.append(q)
                existing_ids.add(q.venue_id)

        # Mandatory venues that are paused or on halted chains are automatically dropped from mandatory pin
        paused_set = set(discipline_report.pause_and_rotate_ids)
        halted_chain_set = set(breaker_report.halted_chains)
        id_to_chain = {v.venue_id: v.chain for v in effective_catalog}
        effective_mandatory = tuple(
            vid for vid in resolved_mandatory
            if vid in existing_ids
            and vid not in paused_set
            and id_to_chain.get(vid, "") not in halted_chain_set
        )

        allocation_report = allocate_zero_cap_fleet(
            resolved_budget,
            effective_catalog,
            crash_surge_multiplier=crash_surge_multiplier,
            min_reserve_ratio=min_reserve_ratio,
            zero_collateral_only=zero_collateral_only,
            max_launch_wave=resolved_wave,
            mandatory_venue_ids=effective_mandatory,
            paused_venue_ids=discipline_report.pause_and_rotate_ids,
            halted_chains=breaker_report.halted_chains,
            tier_label=tier_label,
        )

        causality_block: dict[str, Any] | None = None
        if historical_frames is not None:
            causality_block = prove_causality(historical_frames)

        all_conservation_ok = (
            allocation_report.conservation_ok
            and discipline_report.rotation_conservation_ok
            and breaker_report.conservation_ok
        )

        body: dict[str, Any] = {
            "schema": SCHEMA,
            "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE,
            "execution_mode": EXECUTION_MODE,
            "three_plane_isolated": THREE_PLANE_ISOLATED,
            "collateral_budget_usd": COLLATERAL_BUDGET_USD,
            "evaluated_at_ms": eval_now,
            "allocation": allocation_report,
            "discipline_14d": discipline_report,
            "revert_breaker": breaker_report,
            "causality_proof": causality_block,
            "summary": {
                "tier_label": allocation_report.tier_label,
                "total_budget_usd": allocation_report.total_budget_usd,
                "allocated_infra_usd": allocation_report.allocated_infra_usd,
                "allocated_gas_usd": allocation_report.allocated_gas_usd,
                "unallocated_reserve_usd": allocation_report.unallocated_reserve_usd,
                "funded_venue_count": len(allocation_report.funded_venues),
                "funded_venue_ids": [a.venue_id for a in allocation_report.funded_venues],
                "all_crash_reserves_ok": allocation_report.all_crash_reserves_ok,
                "keep_and_scale_count": len(discipline_report.keep_and_scale_ids),
                "watch_passive_count": len(discipline_report.watch_passive_ids),
                "hold_and_tune_count": len(discipline_report.hold_and_tune_ids),
                "pause_and_rotate_count": len(discipline_report.pause_and_rotate_ids),
                "rotations_executed": len(discipline_report.rotations),
                "global_breaker_state": breaker_report.global_state,
                "global_halt_active": breaker_report.global_halt_active,
                "halted_chain_count": len(breaker_report.halted_chains),
                "active_chain_count": len(breaker_report.active_chains),
                "conservation_ok": all_conservation_ok,
            },
        }

        safe_body = _json_safe(body)
        safe_body["report_sha256"] = _sha256_canonical(safe_body)
        return safe_body


def verify_meta_report(report: Mapping[str, Any]) -> bool:
    """Verify tamper-evident ``report_sha256`` and structural safety invariants in constant time."""
    if not isinstance(report, Mapping):
        return False
    digest = report.get("report_sha256")
    if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
        return False
    if report.get("schema") != SCHEMA:
        return False
    if report.get("paper_shadow_only") is not True:
        return False
    if report.get("live_order_capable") is not False:
        return False
    if report.get("collateral_budget_usd") != "0":
        return False
    summary = report.get("summary")
    if not isinstance(summary, Mapping) or summary.get("conservation_ok") is not True:
        return False
    unsigned = {k: v for k, v in report.items() if k != "report_sha256"}
    try:
        expected = _sha256_canonical(unsigned)
    except (MetaOrchestratorError, ValueError, TypeError):
        return False
    return hmac.compare_digest(digest, expected)


# ---------------------------------------------------------------------------
# Offline deterministic sample builders & causality proof
# ---------------------------------------------------------------------------


def build_offline_sample_inputs(now_ms: int = SAMPLE_NOW_MS) -> dict[str, Any]:
    """Build deterministic multi-chain zero-capital inputs covering all 7 systems."""
    now = _strict_int(now_ms, "now_ms", 0, _MAX_EPOCH_MS)
    perf_ts = max(0, now - 5_000)

    performance_14d: list[Venue14dPerformance] = [
        Venue14dPerformance(
            venue_id="hyperevm",
            chain="hyperevm",
            monthly_infra_usd=_D("70.00"),
            realized_14d_net_usd=_D("1480.00"),
            rpc_reliability_pct=_D("99.85"),
            revert_gas_ratio=_D("0.18"),
            realized_14d_revert_gas_usd=_D("22.50"),
            is_crash_watchdog=False,
            expected_annual_tail_ev_usd=_D("48000.00"),
            timestamp_ms=perf_ts,
        ),
        Venue14dPerformance(
            venue_id="sui_ptb",
            chain="sui",
            monthly_infra_usd=_D("85.00"),
            realized_14d_net_usd=_D("1620.00"),
            rpc_reliability_pct=_D("99.90"),
            revert_gas_ratio=_D("0.08"),
            realized_14d_revert_gas_usd=_D("6.40"),
            is_crash_watchdog=False,
            expected_annual_tail_ev_usd=_D("36000.00"),
            timestamp_ms=perf_ts,
        ),
        Venue14dPerformance(
            venue_id="avalanche",
            chain="avalanche",
            monthly_infra_usd=_D("130.00"),
            realized_14d_net_usd=_D("1140.00"),
            rpc_reliability_pct=_D("99.60"),
            revert_gas_ratio=_D("0.22"),
            realized_14d_revert_gas_usd=_D("31.00"),
            is_crash_watchdog=False,
            expected_annual_tail_ev_usd=_D("19200.00"),
            timestamp_ms=perf_ts,
        ),
        Venue14dPerformance(
            venue_id="xlayer",
            chain="xlayer",
            monthly_infra_usd=_D("105.00"),
            realized_14d_net_usd=_D("890.00"),
            rpc_reliability_pct=_D("99.55"),
            revert_gas_ratio=_D("0.14"),
            realized_14d_revert_gas_usd=_D("8.20"),
            is_crash_watchdog=False,
            expected_annual_tail_ev_usd=_D("10800.00"),
            timestamp_ms=perf_ts,
        ),
        Venue14dPerformance(
            venue_id="flare",
            chain="flare",
            monthly_infra_usd=_D("65.00"),
            realized_14d_net_usd=_D("32.00"),  # < 1.5x 14d infra ($45.50) -> PAUSE_AND_ROTATE
            rpc_reliability_pct=_D("99.40"),
            revert_gas_ratio=_D("0.19"),
            realized_14d_revert_gas_usd=_D("4.10"),
            is_crash_watchdog=False,
            expected_annual_tail_ev_usd=_D("5100.00"),
            timestamp_ms=perf_ts,
        ),
        Venue14dPerformance(
            venue_id="plasma",
            chain="plasma",
            monthly_infra_usd=_D("60.00"),
            realized_14d_net_usd=_D("14.00"),  # Quiet-day burn <= $90/mo + huge tail EV -> WATCH_PASSIVE
            rpc_reliability_pct=_D("99.80"),
            revert_gas_ratio=_D("0.01"),
            realized_14d_revert_gas_usd=_D("0.05"),
            is_crash_watchdog=True,
            expected_annual_tail_ev_usd=_D("33000.00"),
            timestamp_ms=perf_ts,
        ),
        Venue14dPerformance(
            venue_id="quiet_day_suite",
            chain="quiet_day_l2",
            monthly_infra_usd=_D("115.00"),
            realized_14d_net_usd=_D("1540.00"),
            rpc_reliability_pct=_D("99.75"),
            revert_gas_ratio=_D("0.11"),
            realized_14d_revert_gas_usd=_D("11.20"),
            is_crash_watchdog=False,
            expected_annual_tail_ev_usd=_D("7200.00"),
            timestamp_ms=perf_ts,
        ),
    ]

    revert_events: list[RevertGasEvent] = [
        RevertGasEvent(
            event_id="rev-hyperevm-01",
            chain="hyperevm",
            venue_id="hyperevm",
            status=STATUS_REVERTED_COMPETED,
            revert_gas_usd=_D("1.35"),
            timestamp_ms=max(0, now - 600_000),
            tx_hash_redacted="tx_hevm_01",
        ),
        RevertGasEvent(
            event_id="rev-avalanche-01",
            chain="avalanche",
            venue_id="avalanche",
            status=STATUS_REVERTED_COMPETED,
            revert_gas_usd=_D("1.80"),
            timestamp_ms=max(0, now - 420_000),
            tx_hash_redacted="tx_avax_01",
        ),
        RevertGasEvent(
            event_id="rev-sui-01",
            chain="sui",
            venue_id="sui_ptb",
            status=STATUS_REVERTED_COMPETED,
            revert_gas_usd=_D("0.35"),
            timestamp_ms=max(0, now - 300_000),
            tx_hash_redacted="tx_sui_01",
        ),
        RevertGasEvent(
            event_id="rev-xlayer-01",
            chain="xlayer",
            venue_id="xlayer",
            status=STATUS_REVERTED_COMPETED,
            revert_gas_usd=_D("0.45"),
            timestamp_ms=max(0, now - 7_200_000),
            tx_hash_redacted="tx_xl_01",
        ),
        RevertGasEvent(
            event_id="rev-quiet-01",
            chain="quiet_day_l2",
            venue_id="quiet_day_suite",
            status=STATUS_REVERTED_COMPETED,
            revert_gas_usd=_D("0.90"),
            timestamp_ms=max(0, now - 1_200_000),
            tx_hash_redacted="tx_qd_01",
        ),
    ]

    heartbeats = {v.chain: max(0, now - 2_000) for v in DEFAULT_ZERO_CAP_FLEET}
    for q in DEFAULT_QUEUED_VENUES:
        heartbeats[q.chain] = max(0, now - 2_000)

    return {
        "total_budget_usd": _D("1000.00"),
        "budget_tier": TIER_FULL_FLEET,
        "now_ms": now,
        "venues": DEFAULT_ZERO_CAP_FLEET,
        "queued_venues": DEFAULT_QUEUED_VENUES,
        "performance_14d": tuple(performance_14d),
        "revert_events": tuple(revert_events),
        "chain_heartbeats_ms": heartbeats,
    }


def build_offline_sample_frames(base_now_ms: int = SAMPLE_NOW_MS) -> list[dict[str, Any]]:
    """Build 8 strictly UTC-ordered frames for ``prefix_sha256`` causality verification."""
    base = _strict_int(base_now_ms, "base_now_ms", 0, _MAX_EPOCH_MS)
    step_ms = 60_000
    n_frames = 8
    start_ms = max(0, base - (n_frames - 1) * step_ms)

    budgets = (
        _D("200.00"),
        _D("500.00"),
        _D("500.00"),
        _D("1000.00"),
        _D("1000.00"),
        _D("1000.00"),
        _D("1000.00"),
        _D("1000.00"),
    )
    flare_14d_nets = (
        _D("95.00"),
        _D("82.00"),
        _D("60.00"),
        _D("32.00"),
        _D("28.00"),
        _D("45.00"),
        _D("110.00"),
        _D("125.00"),
    )
    avax_reverts = (
        _D("0.80"),
        _D("1.20"),
        _D("2.40"),
        _D("5.30"),  # trips Avalanche 1h $5 cap in isolation!
        _D("1.50"),
        _D("0.90"),
        _D("1.10"),
        _D("0.60"),
    )
    obs_efficiencies = (
        _D("1.02"),
        _D("0.98"),
        _D("1.05"),
        _D("0.94"),
        _D("1.08"),
        _D("1.01"),
        _D("0.97"),
        _D("1.04"),
    )

    frames: list[dict[str, Any]] = []
    for idx in range(n_frames):
        t_ms = start_ms + idx * step_ms
        perf_ts = max(0, t_ms - 2_000)
        frames.append({
            "frame_id": f"w15d-frame-{idx + 1:02d}",
            "now_ms": t_ms,
            "total_budget_usd": budgets[idx],
            "observed_efficiency": obs_efficiencies[idx],
            "performance_14d": [
                {
                    "venue_id": "hyperevm",
                    "chain": "hyperevm",
                    "monthly_infra_usd": _D("70.00"),
                    "realized_14d_net_usd": _D("1200.00") + _D(idx * 45),
                    "rpc_reliability_pct": _D("99.80"),
                    "revert_gas_ratio": _D("0.16"),
                    "timestamp_ms": perf_ts,
                },
                {
                    "venue_id": "flare",
                    "chain": "flare",
                    "monthly_infra_usd": _D("65.00"),
                    "realized_14d_net_usd": flare_14d_nets[idx],
                    "rpc_reliability_pct": _D("99.50"),
                    "revert_gas_ratio": _D("0.18"),
                    "timestamp_ms": perf_ts,
                },
                {
                    "venue_id": "plasma",
                    "chain": "plasma",
                    "monthly_infra_usd": _D("60.00"),
                    "realized_14d_net_usd": _D("12.00"),
                    "rpc_reliability_pct": _D("99.90"),
                    "revert_gas_ratio": _D("0.01"),
                    "is_crash_watchdog": True,
                    "expected_annual_tail_ev_usd": _D("33000.00"),
                    "timestamp_ms": perf_ts,
                },
            ],
            "revert_events": [
                {
                    "event_id": f"ev-avax-{idx + 1:02d}",
                    "chain": "avalanche",
                    "venue_id": "avalanche",
                    "status": STATUS_REVERTED_COMPETED,
                    "revert_gas_usd": avax_reverts[idx],
                    "timestamp_ms": max(0, t_ms - 1_500),
                },
                {
                    "event_id": f"ev-sui-{idx + 1:02d}",
                    "chain": "sui",
                    "venue_id": "sui_ptb",
                    "status": STATUS_REVERTED_COMPETED,
                    "revert_gas_usd": _D("0.25"),
                    "timestamp_ms": max(0, t_ms - 1_000),
                },
            ],
        })
    return frames


def meta_orchestrator_causal_series(
    frames: Sequence[Mapping[str, Any]],
    *,
    crash_surge_multiplier: Decimal | int | str = MIN_CRASH_SURGE_MULTIPLIER,
) -> list[int]:
    """Evaluate meta-orchestrator frames strictly causally and emit chained 256-bit digests.

    At step ``t``, prior running efficiency calibration and cumulative allocation
    accounting depend strictly on frames ``[0..t-1]`` — never on ``t`` or any
    future index ``> t``. Malformed or negated counterfactual suffix frames fail
    closed to a deterministic sentinel digest without mutating prefix history.
    """
    surge_mult = _strict_decimal(crash_surge_multiplier, "crash_surge_multiplier")
    if surge_mult < MIN_CRASH_SURGE_MULTIPLIER:
        raise MetaOrchestratorError(f"crash_surge_multiplier must be >= {MIN_CRASH_SURGE_MULTIPLIER}")

    invalid_sentinel = int(_sha256_canonical({"schema": SCHEMA, "status": "INVALID_CAUSAL_FRAME"}), 16)
    digests: list[int] = []
    chain = "0" * 64
    past_effs: list[Decimal] = []
    cum_allocated_usd = _ZERO
    cum_halted_chains = 0

    for item in frames:
        try:
            if not isinstance(item, Mapping):
                raise MetaOrchestratorError("causal frame must be a mapping")
            _refuse_forbidden_keys(item)
            frame_id = _clean_identifier(item.get("frame_id", "frame"), "frame_id")
            frame_now = _strict_int(item["now_ms"], "now_ms", 0, _MAX_EPOCH_MS)
            budget = _nonneg_decimal(item["total_budget_usd"], "total_budget_usd")
            obs_eff_raw = item.get("observed_efficiency")
            obs_eff = None if obs_eff_raw is None else _positive_decimal(obs_eff_raw, "observed_efficiency")
            report = run_meta_orchestrator(
                total_budget_usd=budget,
                now_ms=frame_now,
                venues=item.get("venues", DEFAULT_ZERO_CAP_FLEET),
                queued_venues=item.get("queued_venues", DEFAULT_QUEUED_VENUES),
                performance_14d=item.get("performance_14d", ()),
                revert_events=item.get("revert_events", ()),
                crash_surge_multiplier=surge_mult,
            )
        except (MetaOrchestratorError, ValueError, KeyError, TypeError):
            digests.append(invalid_sentinel)
            continue

        with localcontext(_CTX):
            prior_eff_scale = (
                sum(past_effs, _ZERO) / _D(len(past_effs))
                if past_effs
                else _ONE
            )
            alloc_total = _D(report["summary"]["allocated_infra_usd"]) + _D(report["summary"]["allocated_gas_usd"])
            scaled_alloc = alloc_total * prior_eff_scale
            cum_allocated_usd += alloc_total
            cum_halted_chains += int(report["summary"]["halted_chain_count"])

        step_payload = {
            "schema": SCHEMA,
            "previous_digest": chain,
            "frame_id": frame_id,
            "now_ms": frame_now,
            "prior_obs_count": len(past_effs),
            "prior_eff_scale": prior_eff_scale,
            "report_sha256": report["report_sha256"],
            "alloc_total_usd": alloc_total,
            "scaled_alloc_usd": scaled_alloc,
            "cum_allocated_usd": cum_allocated_usd,
            "cum_halted_chains": cum_halted_chains,
        }
        chain = _sha256_canonical(step_payload)
        digests.append(int(chain, 16))

        # Strictly causal post-emission state update
        if obs_eff is not None:
            past_effs.append(obs_eff)

    return digests


def _perturb_value(value: object, rng: random.Random, *, negate: bool) -> object:
    if isinstance(value, Mapping):
        return {k: _perturb_value(v, rng, negate=negate) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return type(value)(_perturb_value(x, rng, negate=negate) for x in value)
    if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
        if negate:
            return value.copy_negate() if isinstance(value, Decimal) else -value
        return value * rng.randint(2, 7) + rng.randint(1, 13)
    return value


def _encode_prefix(fn: Callable[[Sequence], Sequence], rows: list[Any], prefix_len: int) -> list[bytes]:
    out = fn(deepcopy(rows))
    if len(out) != len(rows):
        raise MetaOrchestratorError("causal series function must return one value per frame")
    encoded: list[bytes] = []
    for idx, val in enumerate(out[:prefix_len]):
        if isinstance(val, Decimal) and val.is_finite():
            encoded.append(b"d" + _format_decimal(val).encode("ascii"))
        elif isinstance(val, Integral) and not isinstance(val, bool):
            encoded.append(b"i" + str(int(val)).encode("ascii"))
        else:
            raise MetaOrchestratorError(f"invalid causal output at index {idx}: {type(val).__name__}")
    return encoded


def _prefix_sha256(encoded_prefix: list[bytes]) -> str:
    h = hashlib.sha256()
    for item in encoded_prefix:
        h.update(len(item).to_bytes(4, "big"))
        h.update(item)
    return h.hexdigest()


def prove_causality(
    frames: Sequence[Mapping[str, Any]] | None = None,
    *,
    cuts: Sequence[int] | None = None,
    seed: int = 0,
    fn: Callable[[Sequence], Sequence] | None = None,
) -> dict[str, Any]:
    """Prove ``prefix_sha256`` causal invariance across all 5 counterfactual suffix mutations.

    Holds prefix ``[0, cut)`` fixed and mutates suffix ``[cut, n)`` via:
    ``truncate``, ``shuffle``, ``reverse``, ``negate``, and ``perturb``.
    """
    rows = list(build_offline_sample_frames() if frames is None else frames)
    if len(rows) < 2:
        raise MetaOrchestratorError("prove_causality requires at least 2 historical frames")
    seed = _strict_int(seed, "seed", 0)
    boundaries = (
        list(range(1, len(rows)))
        if cuts is None
        else sorted({_strict_int(c, "cut", 1, len(rows) - 1) for c in cuts})
    )
    if not boundaries:
        raise MetaOrchestratorError("provide at least one cut strictly between 0 and len(frames)")

    signal_fn: Callable[[Sequence], Sequence] = meta_orchestrator_causal_series if fn is None else fn
    baseline = _encode_prefix(signal_fn, rows, len(rows))
    rng = random.Random(seed)
    prefix_hashes: dict[int, str] = {}
    perturbations = ("truncate", "shuffle", "reverse", "negate", "perturb")

    for cut in boundaries:
        prefix = rows[:cut]
        suffix = rows[cut:]
        shuffled = suffix.copy()
        rng.shuffle(shuffled)
        variants = {
            "truncate": [],
            "shuffle": shuffled,
            "reverse": suffix[::-1],
            "negate": [_perturb_value(r, rng, negate=True) for r in suffix],
            "perturb": [_perturb_value(r, rng, negate=False) for r in shuffled],
        }
        expected = baseline[:cut]
        prefix_hashes[cut] = _prefix_sha256(expected)
        for pname in perturbations:
            observed = _encode_prefix(signal_fn, prefix + variants[pname], cut)
            if observed != expected:
                offending = next(
                    i for i, (before, after) in enumerate(zip(expected, observed)) if before != after
                )
                return {
                    "passed": False,
                    "prefix_sha256": prefix_hashes,
                    "cut": cut,
                    "perturbation": pname,
                    "offending_index": offending,
                    "actual_sha256": _prefix_sha256(observed),
                    "cuts_checked": len(prefix_hashes),
                    "perturbations_checked": perturbations,
                }

    return {
        "passed": True,
        "prefix_sha256": prefix_hashes,
        "offending_index": None,
        "cuts_checked": len(prefix_hashes),
        "perturbations_checked": perturbations,
    }


# ---------------------------------------------------------------------------
# Atomic JSON writer & host-path-free CLI
# ---------------------------------------------------------------------------


def _write_json_atomic(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    content = _canonical_bytes(payload) + b"\n"
    temporary: Path | None = None
    try:
        with NamedTemporaryFile(
            mode="wb",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            temporary = Path(fh.name)
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def main(argv: Sequence[str] | None = None) -> int:
    """Atomic, host-path-free CLI for the Zero-Capital Meta-Orchestrator."""
    parser = argparse.ArgumentParser(
        prog="python -m apex.zero_cap_meta_orchestrator",
        description="Offline Multi-Chain Zero-Capital Gas-Float, Infra-Budget & 14-Day Meta-Allocator (Lane A).",
    )
    parser.add_argument(
        "--offline-sample",
        action="store_true",
        required=True,
        help="Run built-in deterministic 7-system zero-capital sample (zero network).",
    )
    parser.add_argument(
        "--out",
        type=Path,
        required=True,
        help="Destination JSON path written atomically (host paths omitted from output).",
    )
    parser.add_argument(
        "--budget",
        type=str,
        default=None,
        help="Optional explicit USD budget override (e.g., 200, 500, 1000).",
    )
    parser.add_argument(
        "--tier",
        choices=sorted(BUDGET_TIER_PRESETS),
        default=TIER_FULL_FLEET,
        help="Launch/monthly budget tier preset (monday_solo, week2_multichain, full_fleet).",
    )
    parser.add_argument(
        "--now-ms",
        type=int,
        default=SAMPLE_NOW_MS,
        help="Explicit UTC epoch millisecond clock (no wall-clock reads).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="full_json",
        help="Emit the full verified report JSON to stdout.",
    )
    args = parser.parse_args(argv)

    try:
        sample = build_offline_sample_inputs(now_ms=args.now_ms)
        frames = build_offline_sample_frames(base_now_ms=args.now_ms)
        report = run_meta_orchestrator(
            total_budget_usd=args.budget,
            budget_tier=args.tier,
            now_ms=args.now_ms,
            venues=sample["venues"],
            queued_venues=sample["queued_venues"],
            performance_14d=sample["performance_14d"],
            revert_events=sample["revert_events"],
            chain_heartbeats_ms=sample["chain_heartbeats_ms"],
            historical_frames=frames,
        )
    except (MetaOrchestratorError, ValueError, InvalidOperation) as exc:
        parser.error(str(exc))

    _write_json_atomic(args.out, report)

    if args.full_json:
        print(_canonical_bytes(report).decode("ascii"))
    else:
        print(
            _canonical_bytes({
                "out_file": args.out.name,
                "schema": report["schema"],
                "report_sha256": report["report_sha256"],
                "summary": report["summary"],
            }).decode("ascii")
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
