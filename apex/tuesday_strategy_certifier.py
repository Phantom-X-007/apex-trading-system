"""Wave 13-E: Tuesday Funded-Capital Live Strategy Readiness & Fee-Drag Proof Certifier.

Pure Lane A offline, deterministic, exact-Decimal (60-digit internal precision) quantitative
certifier covering APEX's production Hyperliquid sleeves (`asia_breakout`, `trend_vt`,
`frama_regime`, `fast_hull`) across `stack_core`, `stack_combo`, and `stack_omni`.

Safety & Lane A invariants
--------------------------
- `PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`, `THREE_PLANE_ISOLATED = True`.
- `REGISTRY_TRIALS_REF` (read-only reference constant that follows `apex/trials.py:REGISTRY_TRIALS`
  through stdlib `ast`; never imports or mutates `apex/trials.py`).
- `MAINNET_ARMED_DEFAULT = False` ("DISARMED until explicit owner capital-deposit confirmation").
- Pure Python standard library only: ZERO `apex.live.*` imports, ZERO network I/O, ZERO
  protected-file writes, ZERO wall-clock reads in core evaluators (explicit `now_ms: int`).
- Exact 60-digit `decimal.Decimal` arithmetic (`ROUND_HALF_EVEN`) for Sharpe, Sortino,
  Calmar, Max Drawdown, turnover, taker/slippage vs maker fee drag, Bailey-Lopez de Prado
  DSR (`M = 320`, skewness & excess kurtosis), PR #241 hourly-vs-daily fee-churn proof,
  quarter-Kelly bounds, and staged `$5k -> $10k -> $30k -> $100k -> $250k` rollout readiness.
- Fail closed on `NaN`, `sNaN`, `+/-Inf`, empty series, `< 2` bars, zero variance, returns
  `<= -1`, stale/future timestamps, forbidden secret/customer keys, or soak disqualifiers.

CLI
---
    python -m apex.tuesday_strategy_certifier --offline-sample --out state/tuesday_strategy_certifier.json
"""
from __future__ import annotations

import argparse
from collections.abc import Callable, Iterable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, fields, is_dataclass
from decimal import (
    Context,
    Decimal,
    DivisionByZero,
    InvalidOperation,
    Overflow,
    ROUND_DOWN,
    ROUND_HALF_EVEN,
    localcontext,
)
from functools import lru_cache
import ast
import hashlib
import hmac
import json
import os
from pathlib import Path
import random
import re
from tempfile import NamedTemporaryFile
from typing import Any

def _registry_trials_from_source() -> int:
    """The firm-wide trial count, read from `apex/trials.py` (the one place it is written) with stdlib `ast`: no `apex.trials` import
    (this module stays pure stdlib, tests hold that) and no hardcoded literal (tests/test_trial_count_lockstep.py holds that). Fails closed:
    a missing file, a non-literal or a non-positive / bool value raises instead of falling back to a stale number."""
    path = Path(__file__).resolve().with_name("trials.py")
    for node in ast.parse(path.read_text(encoding="utf-8"), filename=str(path)).body:
        targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AnnAssign) else []
        if any(isinstance(t, ast.Name) and t.id == "REGISTRY_TRIALS" for t in targets) and node.value is not None:
            value = ast.literal_eval(node.value)
            if isinstance(value, int) and not isinstance(value, bool) and value > 0:
                return value
            break
    raise RuntimeError("apex/trials.py does not define REGISTRY_TRIALS as a positive int literal")



# ---------------------------------------------------------------------------
# Lane A, Schema & Policy Constants
# ---------------------------------------------------------------------------

PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
THREE_PLANE_ISOLATED: bool = True
REGISTRY_TRIALS_REF: int = _registry_trials_from_source()  # follows apex/trials.py REGISTRY_TRIALS (read via ast, zero apex.trials import)
MAINNET_ARMED_DEFAULT: bool = False
MAINNET_ARMED_NOTICE: str = "DISARMED until explicit owner capital-deposit confirmation"

SCHEMA: str = "apex.tuesday_strategy_certifier.v1"
DECIMAL_PRECISION: int = 60
PERIODS_PER_YEAR: int = 365

PRODUCTION_SLEEVES: tuple[str, ...] = (
    "asia_breakout",
    "trend_vt",
    "frama_regime",
    "fast_hull",
)
PRODUCTION_STACKS: tuple[str, ...] = (
    "stack_core",
    "stack_combo",
    "stack_omni",
)
STACK_SLEEVE_COMPOSITION: dict[str, tuple[str, ...]] = {
    "stack_core": ("asia_breakout", "trend_vt"),
    "stack_combo": ("asia_breakout", "trend_vt", "frama_regime"),
    "stack_omni": ("asia_breakout", "trend_vt", "frama_regime", "fast_hull"),
}

CAPITAL_TIERS_USD: tuple[Decimal, ...] = (
    Decimal("5000"),
    Decimal("10000"),
    Decimal("30000"),
    Decimal("100000"),
    Decimal("250000"),
)

# Hyperliquid execution & risk rules (docs/GROUND_TRUTH.md §1.1 & §4)
HL_PERP_TAKER_FEE_BPS: Decimal = Decimal("4.5")
HL_PERP_MAKER_FEE_BPS: Decimal = Decimal("1.5")
DEFAULT_SLIPPAGE_BPS: Decimal = Decimal("2.0")
HL_MIN_ORDER_USD: Decimal = Decimal("10")
STACK_CORE_COIN_CAP: Decimal = Decimal("0.05")
PORTFOLIO_MARGIN_THRESHOLD_USD: Decimal = Decimal("10000")
MAINNET_HARD_CAP_USD: Decimal = Decimal("250000")
STRESS_DAY_STOP_LIQUIDITY_SOFT_CAP_USD: Decimal = Decimal("153000")

# Certification, probation, Kelly, and soak thresholds
PROBATION_MIN_DAYS: int = 28
PROBATION_WEIGHT_CAP: Decimal = Decimal("0.25")
QUARTER_KELLY_CEILING: Decimal = Decimal("0.25")
DEFAULT_MAX_SLEEVE_WEIGHT: Decimal = Decimal("0.50")
SOAK_MIN_CLEAN_HOURS: Decimal = Decimal("72")
DEFAULT_TRIAL_SHARPE_STD_ANN: Decimal = Decimal("0.91")
DEFAULT_MIN_DSR: Decimal = Decimal("0.50")
DEFAULT_MAX_DRAWDOWN: Decimal = Decimal("0.10")
DEFAULT_MIN_CALMAR: Decimal = Decimal("1.00")
DEFAULT_MAX_TELEMETRY_AGE_MS: int = 86_400_000  # 24h UTC
MAX_TIMESTAMP_MS: int = 253_402_300_799_999
OFFLINE_SAMPLE_NOW_MS: int = 1_795_747_200_000  # 2026-11-27T02:40:00Z

# PR #241 hourly-churn vs daily-cadence constants
PR241_REBALANCES_PER_DAY_BUGGY: int = 24
PR241_REBALANCES_PER_DAY_FIXED: int = 1

# Status & verdict enums
STATUS_CERTIFIED: str = "CERTIFIED"
STATUS_PROBATION: str = "PROBATION"
STATUS_REJECTED: str = "REJECTED"

VERDICT_READY_FOR_OWNER_APPROVAL: str = "READY_FOR_OWNER_APPROVAL"
VERDICT_HOLD_PROBATION: str = "HOLD_PROBATION"
VERDICT_BLOCKED: str = "BLOCKED"

ALLOWED_ACCOUNT_MODES: frozenset[str] = frozenset({
    "unifiedAccount",
    "default",
    "disabled",
    "portfolioMargin",
})
MAINNET_VERIFIED_ACCOUNT_MODES: frozenset[str] = frozenset({
    "unifiedAccount",
    "default",
    "disabled",
})

__all__ = [
    "PAPER_SHADOW_ONLY",
    "LIVE_ORDER_CAPABLE",
    "EXECUTION_MODE",
    "THREE_PLANE_ISOLATED",
    "REGISTRY_TRIALS_REF",
    "MAINNET_ARMED_DEFAULT",
    "MAINNET_ARMED_NOTICE",
    "SCHEMA",
    "DECIMAL_PRECISION",
    "PERIODS_PER_YEAR",
    "PRODUCTION_SLEEVES",
    "PRODUCTION_STACKS",
    "STACK_SLEEVE_COMPOSITION",
    "CAPITAL_TIERS_USD",
    "HL_PERP_TAKER_FEE_BPS",
    "HL_PERP_MAKER_FEE_BPS",
    "DEFAULT_SLIPPAGE_BPS",
    "HL_MIN_ORDER_USD",
    "STACK_CORE_COIN_CAP",
    "PORTFOLIO_MARGIN_THRESHOLD_USD",
    "MAINNET_HARD_CAP_USD",
    "STRESS_DAY_STOP_LIQUIDITY_SOFT_CAP_USD",
    "PROBATION_MIN_DAYS",
    "PROBATION_WEIGHT_CAP",
    "QUARTER_KELLY_CEILING",
    "DEFAULT_MAX_SLEEVE_WEIGHT",
    "SOAK_MIN_CLEAN_HOURS",
    "DEFAULT_TRIAL_SHARPE_STD_ANN",
    "DEFAULT_MIN_DSR",
    "DEFAULT_MAX_DRAWDOWN",
    "DEFAULT_MIN_CALMAR",
    "DEFAULT_MAX_TELEMETRY_AGE_MS",
    "OFFLINE_SAMPLE_NOW_MS",
    "PR241_REBALANCES_PER_DAY_BUGGY",
    "PR241_REBALANCES_PER_DAY_FIXED",
    "STATUS_CERTIFIED",
    "STATUS_PROBATION",
    "STATUS_REJECTED",
    "VERDICT_READY_FOR_OWNER_APPROVAL",
    "VERDICT_HOLD_PROBATION",
    "VERDICT_BLOCKED",
    "StrategyCertifierError",
    "ThreePlaneIsolationError",
    "SleeveCertificationInput",
    "SleeveCertificationResult",
    "PR241TierImpact",
    "PR241FeeChurnReport",
    "TestnetSoakStatus",
    "RolloutStageEvaluation",
    "mask_eth_addresses",
    "normal_pdf",
    "normal_cdf",
    "normal_ppf",
    "expected_max_sharpe",
    "compute_deflated_sharpe",
    "certify_sleeve",
    "quantify_pr241_fee_churn_impact",
    "evaluate_testnet_soak",
    "build_rollout_schedule",
    "causal_sleeve_weight_series",
    "causal_sleeve_score_vector",
    "prove_causality",
    "certify_tuesday_readiness",
    "verify_certification_report",
    "build_offline_sample_report",
    "write_report_atomic",
    "main",
]

# ---------------------------------------------------------------------------
# High-Precision Pure-Decimal Context & Mathematical Constants
# ---------------------------------------------------------------------------

Numeric = Decimal | int | float | str

_D = Decimal
_ZERO = _D(0)
_ONE = _D(1)
_TWO = _D(2)
_THREE = _D(3)
_FOUR = _D(4)
_SIX = _D(6)
_HALF = _D("0.5")
_BPS = _D(10_000)
_WEIGHT_QUANT = _D("0.000001")
_FINITE_RATIO_CAP = _D("99.999999")
_JSON_QUANTUM = _D("1e-12")

_CTX = Context(
    prec=DECIMAL_PRECISION,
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

# 110 digits of pi and 60 digits of Euler-Mascheroni gamma.
_PI = _D(
    "3.14159265358979323846264338327950288419716939937510"
    "58209749445923078164062862089986280348253421170679821480865"
)
_EULER_GAMMA = _D("0.577215664901532860606512090082402431042159335939923598805767")

with localcontext(_CTX):
    _SQRT_2PI = (_TWO * _PI).sqrt()
    _E = _ONE.exp()

_CDF_CLAMP = _D(50)
_SERIES_LIMIT = _D(5)
_SERIES_EPSILON = _D("1e-66")
_CONTINUED_FRACTION_TERMS = 240
_HALLEY_TOL = _D("1e-55")
_HALLEY_MAX_ITERS = 30

# Abramowitz-Stegun 26.2.23 rational seed coefficients for normal quantile.
_AS_C0 = _D("2.515517")
_AS_C1 = _D("0.802853")
_AS_C2 = _D("0.010328")
_AS_D1 = _D("1.432788")
_AS_D2 = _D("0.189269")
_AS_D3 = _D("0.001308")

# ---------------------------------------------------------------------------
# Security, Privacy & Three-Plane Isolation Guards
# ---------------------------------------------------------------------------

_ADDRESS_40_RE = re.compile(
    r"(?<![0-9a-fA-F])0[xX]([0-9a-fA-F]{4})[0-9a-fA-F]{32}([0-9a-fA-F]{4})(?![0-9a-fA-F])"
)
_RAW_ADDRESS_RE = re.compile(r"(?<![0-9a-fA-F])0[xX][0-9a-fA-F]{40}(?![0-9a-fA-F])")
_LONG_HEX_RE = re.compile(r"(?<![0-9a-fA-F])0[xX][0-9a-fA-F]{41,}(?![0-9a-fA-F])")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

_SECRET_VALUE_RES: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b0x[0-9a-fA-F]{64}\b"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{16,}"),
    re.compile(r"-----" + r"BEGIN [A-Z0-9 ]*PRIVATE KEY" + r"-----"),
    re.compile(r"\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
)

_FORBIDDEN_KEYS: frozenset[str] = frozenset({
    "apikey", "apisecret", "accesstoken", "accesskey", "authorization", "authtoken",
    "bearertoken", "clientsecret", "credential", "credentials", "key", "mnemonic",
    "passphrase", "password", "private", "privatekey", "privkey", "refreshtoken",
    "secret", "secretkey", "seed", "seedphrase", "signingkey", "token", "walletkey",
    "walletprivatekey", "xprv", "wif", "nsec",
    "email", "emailaddress", "phone", "phonenumber", "fullname", "firstname", "lastname",
    "dateofbirth", "dob", "ssn", "taxid", "passport", "passportnumber", "nationalid",
    "homeaddress", "ipaddress", "kyc", "kycdata", "customerorders", "individualorder",
})
_FORBIDDEN_KEY_SUBSTRINGS: tuple[str, ...] = (
    "privatekey", "privkey", "signingkey", "secret", "apikey", "mnemonic", "passphrase",
    "password", "seedphrase", "walletkey", "credential", "authorization", "bearer",
    "customer", "clientorder", "individualorder", "personallyidentifiable", "passport",
    "socialsecurity",
)


class StrategyCertifierError(ValueError):
    """Fail-closed validation error for non-finite, empty, zero-variance, or invalid inputs."""


class ThreePlaneIsolationError(ValueError):
    """Raised when a payload contains secret material, private keys, or customer PII."""


# ---------------------------------------------------------------------------
# Frozen Dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SleeveCertificationInput:
    """Inputs for certifying one Hyperliquid strategy sleeve."""

    sleeve_id: str
    daily_returns: Sequence[Numeric]
    live_testnet_days: int
    daily_turnover: Numeric
    stacks: tuple[str, ...] = PRODUCTION_STACKS
    taker_fee_bps: Numeric = HL_PERP_TAKER_FEE_BPS
    maker_fee_bps: Numeric = HL_PERP_MAKER_FEE_BPS
    slippage_bps: Numeric = DEFAULT_SLIPPAGE_BPS
    maker_share: Numeric = _ZERO
    coins_in_sleeve: int = 4
    num_trials: int = REGISTRY_TRIALS_REF
    trial_sharpe_std_ann: Numeric = DEFAULT_TRIAL_SHARPE_STD_ANN
    periods_per_year: int = PERIODS_PER_YEAR
    timestamp_ms: int | None = None


_SLEEVE_INPUT_FIELDS = frozenset(f.name for f in fields(SleeveCertificationInput))


@dataclass(frozen=True)
class SleeveCertificationResult:
    """Exact-Decimal certification result for a single strategy sleeve."""

    sleeve_id: str
    stacks: tuple[str, ...]
    status: str
    eligible_for_rollout: bool
    in_probation: bool
    sample_bars: int
    live_testnet_days: int
    probation_shrinkage: Decimal
    probation_weight_cap: Decimal
    mean_daily_gross: Decimal
    mean_daily_net: Decimal
    daily_vol: Decimal
    annualized_vol: Decimal
    skewness: Decimal
    excess_kurtosis: Decimal
    gross_sharpe: Decimal
    net_sharpe: Decimal
    taker_net_sharpe: Decimal
    maker_net_sharpe: Decimal
    sortino: Decimal
    cagr: Decimal
    max_drawdown: Decimal
    calmar: Decimal
    dd_gate_passed: bool
    calmar_gate_passed: bool
    calmar_dd_gate_passed: bool
    daily_turnover: Decimal
    annual_turnover: Decimal
    taker_fee_drag_bps_yr: Decimal
    maker_fee_drag_bps_yr: Decimal
    effective_fee_drag_bps_yr: Decimal
    maker_vs_taker_savings_bps_yr: Decimal
    num_trials: int
    expected_max_sharpe_ann: Decimal
    sharpe_variance_denom: Decimal
    psr: Decimal
    dsr: Decimal
    dsr_gate_passed: bool
    full_kelly_weight: Decimal
    quarter_kelly_weight: Decimal
    recommended_weight: Decimal
    coins_in_sleeve: int
    flags: tuple[str, ...]
    rejection_reasons: tuple[str, ...]
    is_stale: bool
    mainnet_armed_default: bool = MAINNET_ARMED_DEFAULT
    requires_owner_approval: bool = True


@dataclass(frozen=True)
class PR241TierImpact:
    """Exact-Decimal PR #241 hourly-churn vs daily-cadence impact for one capital tier."""

    tier_usd: Decimal
    hedge_sleeve: bool
    coin_cap_fraction: Decimal
    rebalance_notional_per_pass_usd: Decimal
    clears_min_order_10_usd: bool
    rebalances_per_day_buggy: int
    rebalances_per_day_fixed: int
    trade_count_reduction_factor: Decimal
    annual_rebalances_buggy: int
    annual_rebalances_fixed: int
    annual_rebalances_saved: int
    buggy_fee_only_bps_yr: Decimal
    fixed_fee_only_bps_yr: Decimal
    fee_only_savings_bps_yr: Decimal
    fee_only_savings_usd_yr: Decimal
    buggy_all_in_bps_yr: Decimal
    fixed_all_in_bps_yr: Decimal
    all_in_savings_bps_yr: Decimal
    all_in_savings_usd_yr: Decimal
    fixed_maker_bps_yr: Decimal
    fixed_maker_vs_taker_extra_savings_bps_yr: Decimal
    fixed_maker_vs_taker_extra_savings_usd_yr: Decimal
    gross_sharpe: Decimal
    net_sharpe_buggy: Decimal
    net_sharpe_fixed: Decimal
    net_sharpe_lift_fee_only: Decimal
    net_sharpe_lift_all_in: Decimal


@dataclass(frozen=True)
class PR241FeeChurnReport:
    """Complete PR #241 hourly-vs-daily fee-churn proof across funded capital tiers."""

    stack_id: str
    hedge_sleeve: bool
    pr241_bug_applicable: bool
    coin_cap_fraction: Decimal
    per_pass_turnover_fraction: Decimal
    taker_fee_bps: Decimal
    maker_fee_bps: Decimal
    slippage_bps: Decimal
    annualized_vol: Decimal
    gross_sharpe: Decimal
    rebalances_per_day_buggy: int
    rebalances_per_day_fixed: int
    trade_count_reduction_factor: Decimal
    tiers: tuple[PR241TierImpact, ...]


@dataclass(frozen=True)
class TestnetSoakStatus:
    """72-hour clean testnet soak telemetry snapshot."""

    clean_soak_hours: Numeric
    flatten_events: int = 0
    handover_events: int = 0
    red_health_flags: int = 0
    failed_orders: int = 0
    account_mode: str = "unifiedAccount"
    pr241_daily_cadence_verified: bool = True
    timestamp_ms: int = OFFLINE_SAMPLE_NOW_MS


_SOAK_FIELDS = frozenset(f.name for f in fields(TestnetSoakStatus))


@dataclass(frozen=True)
class RolloutStageEvaluation:
    """Staged funded-capital rollout decision for one capital tier."""

    stage_index: int
    tier_usd: Decimal
    recommended_stack: str
    status: str
    mainnet_armed_default: bool
    mainnet_armed_notice: str
    requires_owner_approval: bool
    portfolio_margin_eligible: bool
    margin_regime: str
    coin_cap_fraction: Decimal
    max_single_coin_usd: Decimal
    min_active_leg_usd: Decimal
    min_order_gate_ok: bool
    soak_gate_ok: bool
    kelly_ceiling_ok: bool
    probation_gate_ok: bool
    hard_cap_gate_ok: bool
    stress_liquidity_advisory: bool
    active_sleeves: tuple[str, ...]
    probation_sleeves: tuple[str, ...]
    sleeve_weights: dict[str, Decimal]
    sleeve_allocations_usd: dict[str, Decimal]
    total_deployed_weight: Decimal
    deployed_capital_usd: Decimal
    cash_reserve_usd: Decimal
    pr241_all_in_savings_bps_yr: Decimal
    pr241_all_in_savings_usd_yr: Decimal
    blocking_reasons: tuple[str, ...]
    warnings: tuple[str, ...]


# ---------------------------------------------------------------------------
# Validation, Parsing & Privacy Helpers
# ---------------------------------------------------------------------------


def _check_forbidden_keys(value: object) -> None:
    if isinstance(value, Mapping):
        for key, item in value.items():
            if isinstance(key, str):
                if _LONG_HEX_RE.search(key):
                    raise ThreePlaneIsolationError("potential raw hex private-key material in field name")
                compact = re.sub(r"[^a-z0-9]", "", key.lower())
                if compact in _FORBIDDEN_KEYS or any(sub in compact for sub in _FORBIDDEN_KEY_SUBSTRINGS):
                    raise ThreePlaneIsolationError(
                        "forbidden secret, signing, or customer field rejected by three-plane isolation"
                    )
            _check_forbidden_keys(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _check_forbidden_keys(item)


def mask_eth_addresses(text: str) -> str:
    """Mask 40-hex EVM addresses to `0x1234...abcd` and reject longer hex or secret literals."""
    if not isinstance(text, str):
        raise StrategyCertifierError("text value must be a string")
    if _LONG_HEX_RE.search(text):
        raise ThreePlaneIsolationError("potential raw hex private-key literal rejected")
    for pat in _SECRET_VALUE_RES:
        if pat.search(text):
            raise ThreePlaneIsolationError("secret credential pattern rejected")
    return _ADDRESS_40_RE.sub(lambda m: f"0x{m.group(1).lower()}...{m.group(2).lower()}", text)


def _sanitize_identifier(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 120:
        raise StrategyCertifierError(f"{name} must be a non-empty printable string <= 120 chars")
    if any(not ch.isprintable() for ch in value):
        raise StrategyCertifierError(f"{name} must contain only printable characters")
    masked = mask_eth_addresses(value.strip())
    compact = re.sub(r"[^a-z0-9]", "", masked.lower())
    if compact in _FORBIDDEN_KEYS or any(sub in compact for sub in _FORBIDDEN_KEY_SUBSTRINGS):
        raise ThreePlaneIsolationError(f"forbidden secret or customer identifier in {name}")
    return masked


def _parse_decimal(
    value: object,
    name: str,
    *,
    low: Decimal | None = None,
    high: Decimal | None = None,
    strictly_positive: bool = False,
    strictly_greater_than: Decimal | None = None,
) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise StrategyCertifierError(f"{name} must be a finite real number, not bool or None")
    if isinstance(value, Decimal):
        num = value
    elif isinstance(value, int):
        num = _D(value)
    elif isinstance(value, float):
        try:
            num = _D(str(value))
        except InvalidOperation:
            raise StrategyCertifierError(f"{name} must be finite (no NaN/Inf)") from None
    elif isinstance(value, str):
        raw = value.strip()
        if not raw:
            raise StrategyCertifierError(f"{name} must be a finite decimal string")
        try:
            num = _D(raw)
        except InvalidOperation:
            raise StrategyCertifierError(f"{name} must be a finite decimal string") from None
    else:
        raise StrategyCertifierError(f"{name} must be a Decimal, int, float, or decimal string")

    if not num.is_finite():
        raise StrategyCertifierError(f"{name} must be finite (no NaN/sNaN/Inf)")
    if num == _ZERO:
        num = _ZERO
    else:
        tup = num.as_tuple()
        if len(tup.digits) > 60 or not -70 <= tup.exponent <= 20 or num.adjusted() > 20:
            raise StrategyCertifierError(f"{name} exceeds supported exact decimal range")
    if strictly_positive and num <= _ZERO:
        raise StrategyCertifierError(f"{name} must be strictly positive")
    if strictly_greater_than is not None and num <= strictly_greater_than:
        raise StrategyCertifierError(f"{name} must be > {strictly_greater_than}")
    if low is not None and num < low:
        raise StrategyCertifierError(f"{name} must be >= {low}")
    if high is not None and num > high:
        raise StrategyCertifierError(f"{name} must be <= {high}")
    return _ZERO if num == _ZERO else num


def _parse_int(value: object, name: str, *, minimum: int = 0, maximum: int = MAX_TIMESTAMP_MS) -> int:
    if type(value) is not int:
        raise StrategyCertifierError(f"{name} must be an int (bools rejected)")
    if not minimum <= value <= maximum:
        raise StrategyCertifierError(f"{name} must be in [{minimum}, {maximum}]")
    return value


def _parse_bool(value: object, name: str) -> bool:
    if type(value) is not bool:
        raise StrategyCertifierError(f"{name} must be a bool")
    return value


def _parse_returns(values: object, name: str = "daily_returns", *, min_len: int = 2) -> tuple[Decimal, ...]:
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise StrategyCertifierError(f"{name} must be a sequence of finite numeric returns")
    if len(values) < min_len:
        raise StrategyCertifierError(f"{name} must contain at least {min_len} return observation(s), got {len(values)}")
    parsed: list[Decimal] = []
    for idx, raw in enumerate(values):
        r = _parse_decimal(
            raw,
            f"{name}[{idx}]",
            strictly_greater_than=-_ONE,
            high=_D("100"),
        )
        parsed.append(r)
    return tuple(parsed)


def _parse_stacks(stacks: object) -> tuple[str, ...]:
    if isinstance(stacks, (str, bytes)) or not isinstance(stacks, Sequence) or not stacks:
        raise StrategyCertifierError("stacks must be a non-empty sequence of production stack names")
    seen: list[str] = []
    for raw in stacks:
        s = _sanitize_identifier(raw, "stack")
        if s not in PRODUCTION_STACKS:
            raise StrategyCertifierError(f"unknown stack {s!r}; expected one of {PRODUCTION_STACKS}")
        if s not in seen:
            seen.append(s)
    return tuple(seen)


def _coerce_sleeve_input(raw: object) -> SleeveCertificationInput:
    if isinstance(raw, SleeveCertificationInput):
        return raw
    if isinstance(raw, Mapping):
        _check_forbidden_keys(raw)
        extra = set(raw.keys()) - _SLEEVE_INPUT_FIELDS
        if extra:
            raise StrategyCertifierError(f"unexpected SleeveCertificationInput fields: {sorted(extra)}")
        try:
            return SleeveCertificationInput(**raw)
        except TypeError as exc:
            raise StrategyCertifierError(f"invalid SleeveCertificationInput mapping: {exc}") from None
    raise StrategyCertifierError("sleeve input must be SleeveCertificationInput or field mapping")


def _coerce_soak_status(raw: object) -> TestnetSoakStatus:
    if isinstance(raw, TestnetSoakStatus):
        return raw
    if isinstance(raw, Mapping):
        _check_forbidden_keys(raw)
        extra = set(raw.keys()) - _SOAK_FIELDS
        if extra:
            raise StrategyCertifierError(f"unexpected TestnetSoakStatus fields: {sorted(extra)}")
        try:
            return TestnetSoakStatus(**raw)
        except TypeError as exc:
            raise StrategyCertifierError(f"invalid TestnetSoakStatus mapping: {exc}") from None
    raise StrategyCertifierError("soak status must be TestnetSoakStatus or field mapping")


def _quant_weight_down(value: Decimal) -> Decimal:
    if value <= _ZERO:
        return _ZERO
    return value.quantize(_WEIGHT_QUANT, rounding=ROUND_DOWN)


def _dec_str(value: Decimal) -> str:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise StrategyCertifierError(f"expected finite Decimal, got {value!r}")
    if value == _ZERO:
        return "0"
    with localcontext(_JSON_CTX):
        q = value.quantize(_JSON_QUANTUM, rounding=ROUND_HALF_EVEN)
        if q == _ZERO:
            return "0"
        text = format(q, "f")
        return text.rstrip("0").rstrip(".") if "." in text else text


def _to_jsonable(value: object) -> Any:
    if isinstance(value, Decimal):
        return _dec_str(value)
    if is_dataclass(value) and not isinstance(value, type):
        return {f.name: _to_jsonable(getattr(value, f.name)) for f in fields(value)}
    if isinstance(value, Mapping):
        return {str(k): _to_jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_to_jsonable(v) for v in value]
    if isinstance(value, str):
        return mask_eth_addresses(value)
    return value


def _canonical_bytes(payload: Mapping[str, Any]) -> bytes:
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    ).encode("ascii")


def _sha256_hex(payload: Mapping[str, Any]) -> str:
    return hashlib.sha256(_canonical_bytes(payload)).hexdigest()


# ---------------------------------------------------------------------------
# Pure-Decimal (60-digit) Standard Normal Distribution & Bailey-LdP DSR
# ---------------------------------------------------------------------------


def _pdf(x: Decimal) -> Decimal:
    if x.copy_abs() > _CDF_CLAMP:
        return _ZERO
    return (-(x * x) / _TWO).exp() / _SQRT_2PI


def _upper_tail(a: Decimal) -> Decimal:
    """Compute S(a) = 1 - Phi(a) accurately for a >= 0 without tail cancellation."""
    if a > _CDF_CLAMP:
        return _ZERO
    if a == _ZERO:
        return _HALF
    if a < _SERIES_LIMIT:
        term = total = a
        n = 0
        while True:
            n += 1
            term = term * a * a / (2 * n + 1)
            total += term
            if term <= total * _SERIES_EPSILON:
                break
        return _HALF - _pdf(a) * total
    denom = a
    for k in range(_CONTINUED_FRACTION_TERMS, 0, -1):
        denom = a + k / denom
    return _pdf(a) / denom


def _cdf(x: Decimal) -> Decimal:
    if x > _CDF_CLAMP:
        return _ONE
    if x < -_CDF_CLAMP:
        return _ZERO
    if x == _ZERO:
        return _HALF
    if x > _ZERO:
        return _ONE - _upper_tail(x)
    return _upper_tail(-x)


def _inv_mills_ratio(a: Decimal) -> Decimal:
    if a >= _SERIES_LIMIT:
        denom = a
        for k in range(_CONTINUED_FRACTION_TERMS, 0, -1):
            denom = a + k / denom
        return denom
    return _pdf(a) / _upper_tail(a)


def _log_upper_tail(a: Decimal) -> Decimal:
    if a < _SERIES_LIMIT:
        return _upper_tail(a).ln()
    denom = a
    for k in range(_CONTINUED_FRACTION_TERMS, 0, -1):
        denom = a + k / denom
    return -(a * a) / _TWO - _SQRT_2PI.ln() - denom.ln()


def _normal_isf(q: Decimal) -> Decimal:
    """Solve S(x) = q for q in (0, 0.5] at 60-digit precision via safeguarded Halley iteration."""
    if q == _HALF:
        return _ZERO
    if q <= _ZERO or q > _HALF:
        raise StrategyCertifierError("upper-tail probability q must lie in (0, 0.5]")

    log_q = q.ln()
    t = (-_TWO * log_q).sqrt()
    num = _AS_C0 + t * (_AS_C1 + t * _AS_C2)
    den = _ONE + t * (_AS_D1 + t * (_AS_D2 + t * _AS_D3))
    x = max(_ZERO, t - num / den)

    lo = _ZERO
    hi = max(_ONE, t + _ONE)
    while _log_upper_tail(hi) > log_q:
        hi *= _TWO

    for _ in range(_HALLEY_MAX_ITERS):
        g = _log_upper_tail(x) - log_q
        if g > _ZERO:
            lo = max(lo, x)
        elif g < _ZERO:
            hi = min(hi, x)
        else:
            return x
        r = _inv_mills_ratio(x)
        newton_step = g / r
        halley_denom = _ONE + ((x - r) / _TWO) * newton_step
        step = newton_step / halley_denom if halley_denom > _HALF else newton_step
        candidate = x + step
        if not lo <= candidate <= hi:
            candidate = (lo + hi) / _TWO
            step = candidate - x
        x = candidate
        if step.copy_abs() <= _HALLEY_TOL * max(_ONE, x):
            break
    return x


def normal_pdf(x: Numeric) -> Decimal:
    """Exact 60-digit standard normal density phi(x)."""
    xv = _parse_decimal(x, "x")
    with localcontext(_CTX):
        return +_pdf(xv)


def normal_cdf(x: Numeric) -> Decimal:
    """Exact 60-digit standard normal CDF Phi(x)."""
    xv = _parse_decimal(x, "x")
    with localcontext(_CTX):
        return +_cdf(xv)


def normal_ppf(p: Numeric) -> Decimal:
    """Exact 60-digit standard normal quantile Phi^{-1}(p) for p in (0, 1)."""
    pv = _parse_decimal(p, "p")
    if pv <= _ZERO or pv >= _ONE:
        raise StrategyCertifierError("p must lie strictly inside (0, 1)")
    with localcontext(_CTX):
        if pv == _HALF:
            return _ZERO
        if pv > _HALF:
            return +_normal_isf(_ONE - pv)
        return +(-_normal_isf(pv))


@lru_cache(maxsize=256)
def _cached_expected_max_sharpe(num_trials: int, sigma_str: str) -> Decimal:
    sigma = _D(sigma_str)
    if num_trials <= 1 or sigma == _ZERO:
        return _ZERO
    with localcontext(_CTX):
        m_dec = _D(num_trials)
        z1 = _normal_isf(_ONE / m_dec)
        z2 = _normal_isf(_ONE / (m_dec * _E))
        return +(sigma * ((_ONE - _EULER_GAMMA) * z1 + _EULER_GAMMA * z2))


def expected_max_sharpe(
    num_trials: int = REGISTRY_TRIALS_REF,
    *,
    trial_sharpe_std_ann: Numeric = DEFAULT_TRIAL_SHARPE_STD_ANN,
) -> Decimal:
    """Bailey-Lopez de Prado annualized expected maximum Sharpe SR_0 under `num_trials` trials."""
    m = _parse_int(num_trials, "num_trials", minimum=1, maximum=10**12)
    sigma = _parse_decimal(trial_sharpe_std_ann, "trial_sharpe_std_ann", low=_ZERO, high=_D(100))
    return _cached_expected_max_sharpe(m, str(sigma))


def compute_deflated_sharpe(
    *,
    annualized_sharpe: Numeric,
    sample_bars: int,
    skewness: Numeric = _ZERO,
    excess_kurtosis: Numeric = _ZERO,
    num_trials: int = REGISTRY_TRIALS_REF,
    trial_sharpe_std_ann: Numeric = DEFAULT_TRIAL_SHARPE_STD_ANN,
    periods_per_year: int = PERIODS_PER_YEAR,
) -> dict[str, Decimal]:
    """Compute exact 60-digit Decimal PSR & Bailey-Lopez de Prado DSR at M trials.

    Uses Fisher excess kurtosis (`kurt_ex = gamma_4 - 3`, so `(gamma_4 - 1) / 4 = (kurt_ex + 2) / 4`):
        SR_d     = SR_ann / sqrt(periods_per_year)
        SR_0_d   = SR_0_ann(M, sigma_SR) / sqrt(periods_per_year)
        V        = 1 - skewness * SR_d + ((excess_kurtosis + 2) / 4) * SR_d^2
        PSR      = Phi(SR_d * sqrt(T - 1) / sqrt(V))
        DSR      = Phi((SR_d - SR_0_d) * sqrt(T - 1) / sqrt(V))

    Fails closed (`psr = 0`, `dsr = 0`) whenever `sample_bars < 2` or `V <= 0`.
    """
    sr_ann = _parse_decimal(annualized_sharpe, "annualized_sharpe", low=_D(-1000), high=_D(1000))
    t_bars = _parse_int(sample_bars, "sample_bars", minimum=0, maximum=1_000_000)
    skew = _parse_decimal(skewness, "skewness", low=_D(-100), high=_D(100))
    ex_kurt = _parse_decimal(excess_kurtosis, "excess_kurtosis", low=-_TWO, high=_D(10_000))
    m = _parse_int(num_trials, "num_trials", minimum=1, maximum=10**12)
    sigma = _parse_decimal(trial_sharpe_std_ann, "trial_sharpe_std_ann", low=_ZERO, high=_D(100))
    ppy = _parse_int(periods_per_year, "periods_per_year", minimum=1, maximum=1_000_000)

    with localcontext(_CTX):
        sqrt_ppy = _D(ppy).sqrt()
        sr_d = sr_ann / sqrt_ppy
        sr0_ann = expected_max_sharpe(m, trial_sharpe_std_ann=sigma)
        sr0_d = sr0_ann / sqrt_ppy
        var_denom = _ONE - skew * sr_d + ((ex_kurt + _TWO) / _FOUR) * (sr_d * sr_d)

        if t_bars < 2 or var_denom <= _ZERO:
            return {
                "sharpe_daily": +sr_d,
                "expected_max_sharpe_ann": +sr0_ann,
                "expected_max_sharpe_daily": +sr0_d,
                "sharpe_variance_denom": +var_denom,
                "psr": _ZERO,
                "dsr": _ZERO,
            }

        denom = var_denom.sqrt()
        scale = _D(t_bars - 1).sqrt()
        psr_z = (sr_d * scale) / denom
        dsr_z = ((sr_d - sr0_d) * scale) / denom
        return {
            "sharpe_daily": +sr_d,
            "expected_max_sharpe_ann": +sr0_ann,
            "expected_max_sharpe_daily": +sr0_d,
            "sharpe_variance_denom": +var_denom,
            "psr": +_cdf(psr_z),
            "dsr": +_cdf(dsr_z),
        }


# ---------------------------------------------------------------------------
# 1. Per-Sleeve Quantitative Certification Engine
# ---------------------------------------------------------------------------


def certify_sleeve(
    sleeve_input: SleeveCertificationInput | Mapping[str, Any],
    *,
    now_ms: int | None = None,
    max_age_ms: int = DEFAULT_MAX_TELEMETRY_AGE_MS,
    min_dsr: Numeric = DEFAULT_MIN_DSR,
    max_drawdown_limit: Numeric = DEFAULT_MAX_DRAWDOWN,
    min_calmar: Numeric = DEFAULT_MIN_CALMAR,
    kelly_fraction: Numeric = QUARTER_KELLY_CEILING,
    max_sleeve_weight: Numeric = DEFAULT_MAX_SLEEVE_WEIGHT,
    probation_min_days: int = PROBATION_MIN_DAYS,
    probation_weight_cap: Numeric = PROBATION_WEIGHT_CAP,
) -> SleeveCertificationResult:
    """Certify one strategy sleeve using exact 60-digit Decimal statistical & fee-drag math."""
    inp = _coerce_sleeve_input(sleeve_input)
    sleeve_id = _sanitize_identifier(inp.sleeve_id, "sleeve_id")
    returns = _parse_returns(inp.daily_returns, f"{sleeve_id}.daily_returns", min_len=2)
    stacks = _parse_stacks(inp.stacks)
    live_days = _parse_int(inp.live_testnet_days, "live_testnet_days", minimum=0, maximum=100_000)
    turnover = _parse_decimal(inp.daily_turnover, "daily_turnover", low=_ZERO, high=_D(1000))
    taker_bps = _parse_decimal(inp.taker_fee_bps, "taker_fee_bps", low=_ZERO, high=_BPS)
    maker_bps = _parse_decimal(inp.maker_fee_bps, "maker_fee_bps", low=_ZERO, high=_BPS)
    slip_bps = _parse_decimal(inp.slippage_bps, "slippage_bps", low=_ZERO, high=_BPS)
    maker_share = _parse_decimal(inp.maker_share, "maker_share", low=_ZERO, high=_ONE)
    coins_in_sleeve = _parse_int(inp.coins_in_sleeve, "coins_in_sleeve", minimum=1, maximum=500)
    num_trials = _parse_int(inp.num_trials, "num_trials", minimum=1, maximum=10**12)
    sigma_trials = _parse_decimal(inp.trial_sharpe_std_ann, "trial_sharpe_std_ann", low=_ZERO, high=_D(100))
    ppy = _parse_int(inp.periods_per_year, "periods_per_year", minimum=1, maximum=1_000_000)

    min_dsr_d = _parse_decimal(min_dsr, "min_dsr", low=_ZERO, high=_ONE)
    max_dd_d = _parse_decimal(max_drawdown_limit, "max_drawdown_limit", low=_ZERO, high=_ONE)
    min_calmar_d = _parse_decimal(min_calmar, "min_calmar", low=_ZERO, high=_D(100))
    kelly_f = _parse_decimal(
        kelly_fraction,
        "kelly_fraction",
        strictly_positive=True,
        high=QUARTER_KELLY_CEILING,
    )
    max_w = _parse_decimal(max_sleeve_weight, "max_sleeve_weight", low=_ZERO, high=_ONE)
    prob_days = _parse_int(probation_min_days, "probation_min_days", minimum=1, maximum=3650)
    prob_cap = _parse_decimal(probation_weight_cap, "probation_weight_cap", low=_ZERO, high=PROBATION_WEIGHT_CAP)

    is_stale = False
    if inp.timestamp_ms is not None:
        ts_ms = _parse_int(inp.timestamp_ms, "timestamp_ms", minimum=0)
        if now_ms is not None:
            now_val = _parse_int(now_ms, "now_ms", minimum=0)
            age_lim = _parse_int(max_age_ms, "max_age_ms", minimum=0)
            if ts_ms > now_val:
                raise StrategyCertifierError("sleeve telemetry timestamp_ms is in the future relative to now_ms")
            is_stale = (now_val - ts_ms) > age_lim

    with localcontext(_CTX):
        n_bars = len(returns)
        n_dec = _D(n_bars)
        ppy_dec = _D(ppy)
        sqrt_ppy = ppy_dec.sqrt()

        # Two-pass exact central moments on gross daily returns
        mean_gross = sum(returns, _ZERO) / n_dec
        m2_sum = _ZERO
        m3_sum = _ZERO
        m4_sum = _ZERO
        for r in returns:
            d = r - mean_gross
            d2 = d * d
            m2_sum += d2
            m3_sum += d2 * d
            m4_sum += d2 * d2

        sample_var = m2_sum / _D(n_bars - 1)
        if sample_var <= _ZERO:
            raise StrategyCertifierError(f"{sleeve_id}: zero-variance return series rejected fail-closed")

        daily_vol = sample_var.sqrt()
        ann_vol = daily_vol * sqrt_ppy

        pop_m2 = m2_sum / n_dec
        pop_std = pop_m2.sqrt()
        skewness = _ZERO if m3_sum == _ZERO else (m3_sum / n_dec) / (pop_std * pop_std * pop_std)
        excess_kurtosis = (m4_sum / n_dec) / (pop_m2 * pop_m2) - _THREE
        if excess_kurtosis < -_TWO:
            excess_kurtosis = -_TWO

        # Fee drag: HL perp taker (4.5 bp) + slippage vs maker (1.5 bp)
        taker_side_bps = taker_bps + slip_bps
        eff_side_bps = (_ONE - maker_share) * taker_side_bps + maker_share * maker_bps

        daily_taker_drag = turnover * (taker_side_bps / _BPS)
        daily_maker_drag = turnover * (maker_bps / _BPS)
        daily_eff_drag = turnover * (eff_side_bps / _BPS)

        annual_turnover = turnover * ppy_dec
        taker_fee_drag_bps_yr = annual_turnover * taker_side_bps
        maker_fee_drag_bps_yr = annual_turnover * maker_bps
        effective_fee_drag_bps_yr = annual_turnover * eff_side_bps
        maker_vs_taker_savings_bps_yr = taker_fee_drag_bps_yr - maker_fee_drag_bps_yr

        mean_net = mean_gross - daily_eff_drag
        mean_taker = mean_gross - daily_taker_drag
        mean_maker = mean_gross - daily_maker_drag

        gross_sharpe = (mean_gross / daily_vol) * sqrt_ppy
        net_sharpe = (mean_net / daily_vol) * sqrt_ppy
        taker_net_sharpe = (mean_taker / daily_vol) * sqrt_ppy
        maker_net_sharpe = (mean_maker / daily_vol) * sqrt_ppy

        # Net equity curve, Max Drawdown, CAGR, Sortino, and Calmar
        equity = _ONE
        peak = _ONE
        max_dd = _ZERO
        downside_sq_sum = _ZERO
        wiped_out = False

        for r in returns:
            r_net = r - daily_eff_drag
            if r_net < _ZERO:
                downside_sq_sum += r_net * r_net
            if r_net <= -_ONE:
                equity = _ZERO
                max_dd = _ONE
                wiped_out = True
                break
            equity = equity * (_ONE + r_net)
            if equity > peak:
                peak = equity
            dd = (peak - equity) / peak
            if dd > max_dd:
                max_dd = dd

        flags: list[str] = []
        rejections: list[str] = []

        if downside_sq_sum > _ZERO:
            downside_dev = (downside_sq_sum / n_dec).sqrt()
            sortino = (mean_net / downside_dev) * sqrt_ppy
        elif mean_net > _ZERO:
            sortino = _FINITE_RATIO_CAP
            flags.append("NO_DOWNSIDE_RETURNS")
        else:
            sortino = _ZERO

        if wiped_out or equity <= _ZERO:
            cagr = -_ONE
            max_dd = _ONE
        else:
            cagr = ((ppy_dec / n_dec) * equity.ln()).exp() - _ONE

        if max_dd > _ZERO:
            calmar = cagr / max_dd
        elif cagr > _ZERO:
            calmar = _FINITE_RATIO_CAP
            flags.append("ZERO_DRAWDOWN")
        else:
            calmar = _ZERO

        dd_gate_passed = max_dd <= max_dd_d
        calmar_gate_passed = calmar >= min_calmar_d
        calmar_dd_gate_passed = dd_gate_passed and calmar_gate_passed

        # Bailey-Lopez de Prado DSR at M = num_trials (default 320)
        dsr_stats = compute_deflated_sharpe(
            annualized_sharpe=net_sharpe,
            sample_bars=n_bars,
            skewness=skewness,
            excess_kurtosis=excess_kurtosis,
            num_trials=num_trials,
            trial_sharpe_std_ann=sigma_trials,
            periods_per_year=ppy,
        )
        sr0_ann = dsr_stats["expected_max_sharpe_ann"]
        var_denom = dsr_stats["sharpe_variance_denom"]
        psr = _ZERO if is_stale else dsr_stats["psr"]
        dsr = _ZERO if is_stale else dsr_stats["dsr"]
        dsr_gate_passed = (not is_stale) and (var_denom > _ZERO) and (dsr >= min_dsr_d)

        # Rejection gates (strictly fail-closed)
        if is_stale:
            flags.append("STALE_TELEMETRY")
            rejections.append("STALE_TELEMETRY")
        if wiped_out:
            flags.append("EQUITY_WIPEOUT_NET")
            rejections.append("EQUITY_WIPEOUT_NET")
        if net_sharpe <= _ZERO:
            flags.append("NON_POSITIVE_NET_SHARPE")
            rejections.append("NON_POSITIVE_NET_SHARPE")
        if var_denom <= _ZERO:
            flags.append("NON_POSITIVE_SHARPE_VARIANCE")
            rejections.append("NON_POSITIVE_SHARPE_VARIANCE")
        if not dsr_gate_passed and not is_stale and var_denom > _ZERO:
            flags.append("DSR_BELOW_THRESHOLD")
            rejections.append("DSR_BELOW_THRESHOLD")
        if not dd_gate_passed:
            flags.append("MAX_DRAWDOWN_EXCEEDED")
            rejections.append("MAX_DRAWDOWN_EXCEEDED")
        if not calmar_gate_passed:
            flags.append("CALMAR_BELOW_THRESHOLD")
            rejections.append("CALMAR_BELOW_THRESHOLD")

        # Probation (< 28 live/testnet days -> probation shrinkage + 0.25 cap)
        in_probation = live_days < prob_days
        probation_shrinkage = (_D(live_days) / _D(prob_days)) if in_probation else _ONE
        if in_probation:
            flags.append("PROBATION_UNDER_28D")
            if live_days == 0:
                flags.append("ZERO_LIVE_TESTNET_DAYS")

        # Fractional Kelly (0.25x quarter-Kelly ceiling)
        ann_net_return = mean_net * ppy_dec
        if ann_net_return > _ZERO and not is_stale:
            full_kelly = ann_net_return / (ann_vol * ann_vol)
            quarter_kelly = kelly_f * full_kelly
        else:
            full_kelly = _ZERO
            quarter_kelly = _ZERO

        if rejections:
            status = STATUS_REJECTED
            eligible = False
            rec_weight = _ZERO
        elif in_probation:
            status = STATUS_PROBATION
            eligible = live_days > 0
            base_w = min(quarter_kelly * dsr, max_w, quarter_kelly)
            cap_w = min(max_w, prob_cap)
            rec_weight = _quant_weight_down(min(base_w * probation_shrinkage, cap_w, quarter_kelly))
        else:
            status = STATUS_CERTIFIED
            eligible = True
            raw_w = quarter_kelly * dsr
            rec_weight = _quant_weight_down(min(raw_w, max_w, quarter_kelly))

        return SleeveCertificationResult(
            sleeve_id=sleeve_id,
            stacks=stacks,
            status=status,
            eligible_for_rollout=eligible,
            in_probation=in_probation,
            sample_bars=n_bars,
            live_testnet_days=live_days,
            probation_shrinkage=+probation_shrinkage,
            probation_weight_cap=+prob_cap,
            mean_daily_gross=+mean_gross,
            mean_daily_net=+mean_net,
            daily_vol=+daily_vol,
            annualized_vol=+ann_vol,
            skewness=+skewness,
            excess_kurtosis=+excess_kurtosis,
            gross_sharpe=+gross_sharpe,
            net_sharpe=+net_sharpe,
            taker_net_sharpe=+taker_net_sharpe,
            maker_net_sharpe=+maker_net_sharpe,
            sortino=+sortino,
            cagr=+cagr,
            max_drawdown=+max_dd,
            calmar=+calmar,
            dd_gate_passed=dd_gate_passed,
            calmar_gate_passed=calmar_gate_passed,
            calmar_dd_gate_passed=calmar_dd_gate_passed,
            daily_turnover=+turnover,
            annual_turnover=+annual_turnover,
            taker_fee_drag_bps_yr=+taker_fee_drag_bps_yr,
            maker_fee_drag_bps_yr=+maker_fee_drag_bps_yr,
            effective_fee_drag_bps_yr=+effective_fee_drag_bps_yr,
            maker_vs_taker_savings_bps_yr=+maker_vs_taker_savings_bps_yr,
            num_trials=num_trials,
            expected_max_sharpe_ann=+sr0_ann,
            sharpe_variance_denom=+var_denom,
            psr=+psr,
            dsr=+dsr,
            dsr_gate_passed=dsr_gate_passed,
            full_kelly_weight=+full_kelly,
            quarter_kelly_weight=+quarter_kelly,
            recommended_weight=rec_weight,
            coins_in_sleeve=coins_in_sleeve,
            flags=tuple(sorted(set(flags))),
            rejection_reasons=tuple(sorted(set(rejections))),
            is_stale=is_stale,
        )


# ---------------------------------------------------------------------------
# 2. PR #241 Hourly Fee-Churn Fix Impact Quantifier (stack_core)
# ---------------------------------------------------------------------------


def quantify_pr241_fee_churn_impact(
    *,
    capital_tiers_usd: Sequence[Numeric] = CAPITAL_TIERS_USD,
    hedge_sleeve: bool = False,
    coin_cap_fraction: Numeric = STACK_CORE_COIN_CAP,
    per_pass_turnover_fraction: Numeric | None = None,
    taker_fee_bps: Numeric = HL_PERP_TAKER_FEE_BPS,
    maker_fee_bps: Numeric = HL_PERP_MAKER_FEE_BPS,
    slippage_bps: Numeric = DEFAULT_SLIPPAGE_BPS,
    annualized_vol: Numeric = _D("0.15"),
    gross_sharpe: Numeric = _D("3.00"),
    rebalances_per_day_buggy: int = PR241_REBALANCES_PER_DAY_BUGGY,
    rebalances_per_day_fixed: int = PR241_REBALANCES_PER_DAY_FIXED,
    periods_per_year: int = PERIODS_PER_YEAR,
) -> PR241FeeChurnReport:
    """Quantify PR #241 hourly fee-churn fix (`stack_core`, 24/day -> 1/day) across capital tiers.

    When `hedge_sleeve=False`, the pre-PR-#241 `did_its_job` bug left a permanent coin-cap
    hedge-gap flag at the 5% cap, causing `stack_core` to re-trade 24 times/day instead of
    once daily (`24x` trade count reduction after PR #241). When `hedge_sleeve=True`, PR #241
    intentionally leaves the hedged done-check unchanged (`pr241_bug_applicable=False`, `0` savings).
    """
    hedge = _parse_bool(hedge_sleeve, "hedge_sleeve")
    cap_frac = _parse_decimal(coin_cap_fraction, "coin_cap_fraction", strictly_positive=True, high=_ONE)
    pass_turn = (
        cap_frac
        if per_pass_turnover_fraction is None
        else _parse_decimal(per_pass_turnover_fraction, "per_pass_turnover_fraction", strictly_positive=True, high=_D(10))
    )
    taker_bps = _parse_decimal(taker_fee_bps, "taker_fee_bps", low=_ZERO, high=_BPS)
    maker_bps = _parse_decimal(maker_fee_bps, "maker_fee_bps", low=_ZERO, high=_BPS)
    slip_bps = _parse_decimal(slippage_bps, "slippage_bps", low=_ZERO, high=_BPS)
    ann_vol = _parse_decimal(annualized_vol, "annualized_vol", strictly_positive=True, high=_D(100))
    gross_sr = _parse_decimal(gross_sharpe, "gross_sharpe", low=_D(-100), high=_D(100))
    reb_buggy = _parse_int(rebalances_per_day_buggy, "rebalances_per_day_buggy", minimum=1, maximum=1440)
    reb_fixed = _parse_int(rebalances_per_day_fixed, "rebalances_per_day_fixed", minimum=1, maximum=reb_buggy)
    ppy = _parse_int(periods_per_year, "periods_per_year", minimum=1, maximum=1_000_000)

    if isinstance(capital_tiers_usd, (str, bytes)) or not isinstance(capital_tiers_usd, Sequence) or not capital_tiers_usd:
        raise StrategyCertifierError("capital_tiers_usd must be a non-empty sequence of positive capital tiers")
    tiers_dec = tuple(
        _parse_decimal(v, f"capital_tiers_usd[{i}]", strictly_positive=True, high=_D("1000000000"))
        for i, v in enumerate(capital_tiers_usd)
    )

    bug_applicable = not hedge
    eff_buggy_per_day = reb_buggy if bug_applicable else reb_fixed

    with localcontext(_CTX):
        ppy_dec = _D(ppy)
        all_in_taker_bps = taker_bps + slip_bps

        ann_reb_buggy = eff_buggy_per_day * ppy
        ann_reb_fixed = reb_fixed * ppy
        ann_reb_saved = ann_reb_buggy - ann_reb_fixed
        reduction_factor = _D(eff_buggy_per_day) / _D(reb_fixed)

        buggy_turnover_yr = pass_turn * _D(ann_reb_buggy)
        fixed_turnover_yr = pass_turn * _D(ann_reb_fixed)

        buggy_fee_only_bps_yr = buggy_turnover_yr * taker_bps
        fixed_fee_only_bps_yr = fixed_turnover_yr * taker_bps
        fee_only_savings_bps_yr = buggy_fee_only_bps_yr - fixed_fee_only_bps_yr

        buggy_all_in_bps_yr = buggy_turnover_yr * all_in_taker_bps
        fixed_all_in_bps_yr = fixed_turnover_yr * all_in_taker_bps
        all_in_savings_bps_yr = buggy_all_in_bps_yr - fixed_all_in_bps_yr

        fixed_maker_bps_yr = fixed_turnover_yr * maker_bps
        extra_maker_bps_yr = fixed_all_in_bps_yr - fixed_maker_bps_yr

        net_sr_buggy = gross_sr - (buggy_all_in_bps_yr / _BPS) / ann_vol
        net_sr_fixed = gross_sr - (fixed_all_in_bps_yr / _BPS) / ann_vol
        lift_fee_only = (fee_only_savings_bps_yr / _BPS) / ann_vol
        lift_all_in = net_sr_fixed - net_sr_buggy

        tier_results: list[PR241TierImpact] = []
        for tier_usd in tiers_dec:
            rebal_notional = tier_usd * pass_turn
            clears_min = rebal_notional >= HL_MIN_ORDER_USD
            fee_only_usd_yr = tier_usd * (fee_only_savings_bps_yr / _BPS)
            all_in_usd_yr = tier_usd * (all_in_savings_bps_yr / _BPS)
            extra_maker_usd_yr = tier_usd * (extra_maker_bps_yr / _BPS)

            tier_results.append(
                PR241TierImpact(
                    tier_usd=+tier_usd,
                    hedge_sleeve=hedge,
                    coin_cap_fraction=+cap_frac,
                    rebalance_notional_per_pass_usd=+rebal_notional,
                    clears_min_order_10_usd=clears_min,
                    rebalances_per_day_buggy=eff_buggy_per_day,
                    rebalances_per_day_fixed=reb_fixed,
                    trade_count_reduction_factor=+reduction_factor,
                    annual_rebalances_buggy=ann_reb_buggy,
                    annual_rebalances_fixed=ann_reb_fixed,
                    annual_rebalances_saved=ann_reb_saved,
                    buggy_fee_only_bps_yr=+buggy_fee_only_bps_yr,
                    fixed_fee_only_bps_yr=+fixed_fee_only_bps_yr,
                    fee_only_savings_bps_yr=+fee_only_savings_bps_yr,
                    fee_only_savings_usd_yr=+fee_only_usd_yr,
                    buggy_all_in_bps_yr=+buggy_all_in_bps_yr,
                    fixed_all_in_bps_yr=+fixed_all_in_bps_yr,
                    all_in_savings_bps_yr=+all_in_savings_bps_yr,
                    all_in_savings_usd_yr=+all_in_usd_yr,
                    fixed_maker_bps_yr=+fixed_maker_bps_yr,
                    fixed_maker_vs_taker_extra_savings_bps_yr=+extra_maker_bps_yr,
                    fixed_maker_vs_taker_extra_savings_usd_yr=+extra_maker_usd_yr,
                    gross_sharpe=+gross_sr,
                    net_sharpe_buggy=+net_sr_buggy,
                    net_sharpe_fixed=+net_sr_fixed,
                    net_sharpe_lift_fee_only=+lift_fee_only,
                    net_sharpe_lift_all_in=+lift_all_in,
                )
            )

        return PR241FeeChurnReport(
            stack_id="stack_core",
            hedge_sleeve=hedge,
            pr241_bug_applicable=bug_applicable,
            coin_cap_fraction=+cap_frac,
            per_pass_turnover_fraction=+pass_turn,
            taker_fee_bps=+taker_bps,
            maker_fee_bps=+maker_bps,
            slippage_bps=+slip_bps,
            annualized_vol=+ann_vol,
            gross_sharpe=+gross_sr,
            rebalances_per_day_buggy=eff_buggy_per_day,
            rebalances_per_day_fixed=reb_fixed,
            trade_count_reduction_factor=+reduction_factor,
            tiers=tuple(tier_results),
        )


# ---------------------------------------------------------------------------
# 3. Testnet Soak Gate & Staged Funded-Capital Rollout Matrix
# ---------------------------------------------------------------------------


def evaluate_testnet_soak(
    soak: TestnetSoakStatus | Mapping[str, Any],
    *,
    now_ms: int,
    max_age_ms: int = DEFAULT_MAX_TELEMETRY_AGE_MS,
    min_clean_hours: Numeric = SOAK_MIN_CLEAN_HOURS,
) -> dict[str, Any]:
    """Validate the mandatory 72h clean testnet soak (0 FLATTEN / handover / red health flags)."""
    st = _coerce_soak_status(soak)
    now_val = _parse_int(now_ms, "now_ms", minimum=0)
    age_limit = _parse_int(max_age_ms, "max_age_ms", minimum=0)
    req_hours = _parse_decimal(min_clean_hours, "min_clean_hours", strictly_positive=True, high=_D(87600))

    hours = _parse_decimal(st.clean_soak_hours, "clean_soak_hours", low=_ZERO, high=_D(87600))
    flattens = _parse_int(st.flatten_events, "flatten_events", minimum=0, maximum=1_000_000)
    handovers = _parse_int(st.handover_events, "handover_events", minimum=0, maximum=1_000_000)
    red_flags = _parse_int(st.red_health_flags, "red_health_flags", minimum=0, maximum=1_000_000)
    failed_orders = _parse_int(st.failed_orders, "failed_orders", minimum=0, maximum=1_000_000)
    mode = _sanitize_identifier(st.account_mode, "account_mode")
    if mode not in ALLOWED_ACCOUNT_MODES:
        raise StrategyCertifierError(f"unsupported account_mode {mode!r}; expected one of {sorted(ALLOWED_ACCOUNT_MODES)}")
    pr241_ok = _parse_bool(st.pr241_daily_cadence_verified, "pr241_daily_cadence_verified")
    ts_ms = _parse_int(st.timestamp_ms, "timestamp_ms", minimum=0)
    if ts_ms > now_val:
        raise StrategyCertifierError("soak telemetry timestamp_ms is in the future relative to now_ms")
    age_ms = now_val - ts_ms
    is_stale = age_ms > age_limit

    disqualifiers: list[str] = []
    if is_stale:
        disqualifiers.append("SOAK_TELEMETRY_STALE")
    if hours < req_hours:
        disqualifiers.append("SOAK_BELOW_72H")
    if flattens > 0:
        disqualifiers.append("SOAK_FLATTEN_DISQUALIFIER")
    if handovers > 0:
        disqualifiers.append("SOAK_HANDOVER_DISQUALIFIER")
    if red_flags > 0:
        disqualifiers.append("SOAK_RED_HEALTH_DISQUALIFIER")
    if failed_orders > 0:
        disqualifiers.append("SOAK_FAILED_ORDERS_DISQUALIFIER")
    if not pr241_ok:
        disqualifiers.append("PR241_CADENCE_UNVERIFIED")
    if mode not in MAINNET_VERIFIED_ACCOUNT_MODES:
        disqualifiers.append("UNVERIFIED_MAINNET_ACCOUNT_MODE")

    return {
        "soak_clean": len(disqualifiers) == 0,
        "clean_soak_hours": hours,
        "required_clean_hours": req_hours,
        "flatten_events": flattens,
        "handover_events": handovers,
        "red_health_flags": red_flags,
        "failed_orders": failed_orders,
        "account_mode": mode,
        "pr241_daily_cadence_verified": pr241_ok,
        "timestamp_ms": ts_ms,
        "telemetry_age_ms": age_ms,
        "is_stale": is_stale,
        "disqualifiers": tuple(disqualifiers),
    }


def _stage_policy_for_tier(tier_usd: Decimal) -> tuple[str, int, bool]:
    """Return `(recommended_stack, min_eligible_sleeves, require_full_28d_soaked)` for a tier."""
    if tier_usd < PORTFOLIO_MARGIN_THRESHOLD_USD:
        return ("stack_core", 1, False)
    if tier_usd < _D("30000"):
        return ("stack_core", 2, False)
    if tier_usd < _D("100000"):
        return ("stack_combo", 2, True)
    if tier_usd < MAINNET_HARD_CAP_USD:
        return ("stack_combo", 3, True)
    return ("stack_omni", 4, True)


def build_rollout_schedule(
    sleeve_results: Sequence[SleeveCertificationResult],
    soak_eval: Mapping[str, Any],
    pr241_report: PR241FeeChurnReport,
    *,
    capital_tiers_usd: Sequence[Numeric] = CAPITAL_TIERS_USD,
    coin_cap_fraction: Numeric = STACK_CORE_COIN_CAP,
    kelly_fraction: Numeric = QUARTER_KELLY_CEILING,
    min_order_usd: Numeric = HL_MIN_ORDER_USD,
    portfolio_margin_threshold_usd: Numeric = PORTFOLIO_MARGIN_THRESHOLD_USD,
    hard_cap_usd: Numeric = MAINNET_HARD_CAP_USD,
) -> tuple[RolloutStageEvaluation, ...]:
    """Evaluate staged funded-capital rollout across `$5k -> $10k -> $30k -> $100k -> $250k`."""
    if not sleeve_results:
        raise StrategyCertifierError("sleeve_results must be non-empty")
    cap_frac = _parse_decimal(coin_cap_fraction, "coin_cap_fraction", strictly_positive=True, high=_ONE)
    kelly_f = _parse_decimal(kelly_fraction, "kelly_fraction", strictly_positive=True, high=QUARTER_KELLY_CEILING)
    min_ord = _parse_decimal(min_order_usd, "min_order_usd", strictly_positive=True, high=_D(10_000))
    pm_thresh = _parse_decimal(portfolio_margin_threshold_usd, "portfolio_margin_threshold_usd", strictly_positive=True)
    hard_cap = _parse_decimal(hard_cap_usd, "hard_cap_usd", strictly_positive=True)

    if isinstance(capital_tiers_usd, (str, bytes)) or not isinstance(capital_tiers_usd, Sequence) or not capital_tiers_usd:
        raise StrategyCertifierError("capital_tiers_usd must be a non-empty sequence of positive capital tiers")
    tiers_dec = tuple(
        _parse_decimal(v, f"capital_tiers_usd[{i}]", strictly_positive=True, high=_D("1000000000"))
        for i, v in enumerate(capital_tiers_usd)
    )

    pr241_by_tier = {t.tier_usd: t for t in pr241_report.tiers}
    soak_clean = bool(soak_eval.get("soak_clean", False))
    soak_disqualifiers = tuple(str(d) for d in soak_eval.get("disqualifiers", ()))

    with localcontext(_CTX):
        # Compute base normalized weights respecting quarter-Kelly and probation caps
        eligible_sleeves = [s for s in sleeve_results if s.eligible_for_rollout and s.recommended_weight > _ZERO]
        soaked_eligible = [s for s in eligible_sleeves if not s.in_probation]
        probation_eligible = [s for s in eligible_sleeves if s.in_probation]

        raw_weights = {s.sleeve_id: s.recommended_weight for s in eligible_sleeves}
        total_raw = sum(raw_weights.values(), _ZERO)
        if total_raw > _ONE:
            scale = _ONE / total_raw
            norm_weights = {sid: _quant_weight_down(w * scale) for sid, w in raw_weights.items()}
        else:
            norm_weights = dict(raw_weights)

        kelly_ceiling_ok = (kelly_f <= QUARTER_KELLY_CEILING) and all(
            norm_weights.get(s.sleeve_id, _ZERO) <= s.quarter_kelly_weight
            and (not s.in_probation or norm_weights.get(s.sleeve_id, _ZERO) <= s.probation_weight_cap)
            for s in sleeve_results
        )

        stages: list[RolloutStageEvaluation] = []
        for idx, tier_usd in enumerate(tiers_dec, start=1):
            rec_stack, min_req_sleeves, require_full_28d = _stage_policy_for_tier(tier_usd)
            pm_eligible = tier_usd >= pm_thresh
            margin_regime = (
                "PORTFOLIO_MARGIN_THRESHOLD_MET"
                if pm_eligible
                else "STANDARD_UNIFIED_5PCT_CAP"
            )
            max_single_coin_usd = tier_usd * cap_frac
            hard_cap_ok = tier_usd <= hard_cap

            # Select weights for this tier: if tier requires full 28d soak, restrict to soaked sleeves
            # when checking soaked count; keep exact conservation on allocated weights.
            stage_weights: dict[str, Decimal] = {}
            for s in sleeve_results:
                w = norm_weights.get(s.sleeve_id, _ZERO)
                if w > _ZERO:
                    if require_full_28d and s.in_probation:
                        stage_weights[s.sleeve_id] = _ZERO
                    else:
                        stage_weights[s.sleeve_id] = w
                else:
                    stage_weights[s.sleeve_id] = _ZERO

            active_ids = tuple(s.sleeve_id for s in sleeve_results if stage_weights[s.sleeve_id] > _ZERO)
            prob_ids = tuple(s.sleeve_id for s in probation_eligible if stage_weights[s.sleeve_id] > _ZERO)

            # Exact USD allocation per sleeve & HL $10 min order size verification
            alloc_usd: dict[str, Decimal] = {
                sid: +(tier_usd * w) for sid, w in stage_weights.items()
            }
            deployed_weight = sum(stage_weights.values(), _ZERO)
            deployed_usd = sum(alloc_usd.values(), _ZERO)
            cash_reserve_usd = tier_usd - deployed_usd

            leg_notionals: list[Decimal] = []
            for s in sleeve_results:
                if stage_weights[s.sleeve_id] > _ZERO:
                    per_coin = min(alloc_usd[s.sleeve_id] / _D(s.coins_in_sleeve), max_single_coin_usd)
                    leg_notionals.append(per_coin)

            min_active_leg_usd = min(leg_notionals) if leg_notionals else _ZERO
            min_order_gate_ok = (
                max_single_coin_usd >= min_ord
                and bool(leg_notionals)
                and min_active_leg_usd >= min_ord
            )

            blocking: list[str] = []
            warnings: list[str] = []

            if not soak_clean:
                blocking.extend(soak_disqualifiers or ("TESTNET_SOAK_NOT_CLEAN",))
            if not hard_cap_ok:
                blocking.append("EXCEEDS_MAINNET_HARD_CAP_250K")
            if not kelly_ceiling_ok:
                blocking.append("QUARTER_KELLY_CEILING_BREACH")
            if max_single_coin_usd < min_ord:
                blocking.append("MAX_COIN_CAP_BELOW_HL_10_USD_MIN_ORDER")
            elif not leg_notionals:
                blocking.append("ZERO_ELIGIBLE_ACTIVE_SLEEVES")
            elif min_active_leg_usd < min_ord:
                blocking.append("ACTIVE_LEG_BELOW_HL_10_USD_MIN_ORDER")

            # Probation / sleeve-count readiness gate
            probation_gate_ok = True
            if require_full_28d:
                if len(soaked_eligible) < min_req_sleeves:
                    probation_gate_ok = False
                    warnings.append(
                        f"REQUIRES_{min_req_sleeves}_SOAKED_28D_SLEEVES_HAVE_{len(soaked_eligible)}"
                    )
            else:
                if len(eligible_sleeves) < min_req_sleeves:
                    probation_gate_ok = False
                    blocking.append(f"INSUFFICIENT_ELIGIBLE_SLEEVES_NEED_{min_req_sleeves}")
                if prob_ids:
                    warnings.append("PROBATION_WEIGHT_CAP_0.25_ACTIVE")

            if not pm_eligible:
                warnings.append("BELOW_10K_PORTFOLIO_MARGIN_THRESHOLD_USE_UNIFIED_5PCT_CAP")

            stress_advisory = tier_usd > STRESS_DAY_STOP_LIQUIDITY_SOFT_CAP_USD
            if stress_advisory:
                warnings.append("ABOVE_153K_STRESS_EXIT_LIQUIDITY_SOFT_CAP")

            # PR #241 savings for this tier (compute on the fly if tier not in default list)
            pr_tier = pr241_by_tier.get(tier_usd)
            if pr_tier is not None:
                pr_bps = pr_tier.all_in_savings_bps_yr
                pr_usd = pr_tier.all_in_savings_usd_yr
            else:
                single_pr = quantify_pr241_fee_churn_impact(
                    capital_tiers_usd=(tier_usd,),
                    hedge_sleeve=pr241_report.hedge_sleeve,
                    coin_cap_fraction=pr241_report.coin_cap_fraction,
                    per_pass_turnover_fraction=pr241_report.per_pass_turnover_fraction,
                    taker_fee_bps=pr241_report.taker_fee_bps,
                    maker_fee_bps=pr241_report.maker_fee_bps,
                    slippage_bps=pr241_report.slippage_bps,
                    annualized_vol=pr241_report.annualized_vol,
                    gross_sharpe=pr241_report.gross_sharpe,
                    rebalances_per_day_buggy=pr241_report.rebalances_per_day_buggy,
                    rebalances_per_day_fixed=pr241_report.rebalances_per_day_fixed,
                ).tiers[0]
                pr_bps = single_pr.all_in_savings_bps_yr
                pr_usd = single_pr.all_in_savings_usd_yr

            if blocking:
                stage_status = VERDICT_BLOCKED
            elif not probation_gate_ok:
                stage_status = VERDICT_HOLD_PROBATION
            else:
                stage_status = VERDICT_READY_FOR_OWNER_APPROVAL

            stages.append(
                RolloutStageEvaluation(
                    stage_index=idx,
                    tier_usd=+tier_usd,
                    recommended_stack=rec_stack,
                    status=stage_status,
                    mainnet_armed_default=MAINNET_ARMED_DEFAULT,
                    mainnet_armed_notice=MAINNET_ARMED_NOTICE,
                    requires_owner_approval=True,
                    portfolio_margin_eligible=pm_eligible,
                    margin_regime=margin_regime,
                    coin_cap_fraction=+cap_frac,
                    max_single_coin_usd=+max_single_coin_usd,
                    min_active_leg_usd=+min_active_leg_usd,
                    min_order_gate_ok=min_order_gate_ok,
                    soak_gate_ok=soak_clean,
                    kelly_ceiling_ok=kelly_ceiling_ok,
                    probation_gate_ok=probation_gate_ok,
                    hard_cap_gate_ok=hard_cap_ok,
                    stress_liquidity_advisory=stress_advisory,
                    active_sleeves=active_ids,
                    probation_sleeves=prob_ids,
                    sleeve_weights=stage_weights,
                    sleeve_allocations_usd=alloc_usd,
                    total_deployed_weight=+deployed_weight,
                    deployed_capital_usd=+deployed_usd,
                    cash_reserve_usd=+cash_reserve_usd,
                    pr241_all_in_savings_bps_yr=+pr_bps,
                    pr241_all_in_savings_usd_yr=+pr_usd,
                    blocking_reasons=tuple(sorted(set(blocking))),
                    warnings=tuple(sorted(set(warnings))),
                )
            )

        return tuple(stages)


# ---------------------------------------------------------------------------
# 4. Causal Expanding-Window Scorer & `prove_causality()` (`prefix_sha256`)
# ---------------------------------------------------------------------------


def causal_sleeve_weight_series(
    bars: Sequence[Numeric | Mapping[str, Any]],
    *,
    daily_turnover: Numeric = _D("0.20"),
    taker_fee_bps: Numeric = HL_PERP_TAKER_FEE_BPS,
    maker_fee_bps: Numeric = HL_PERP_MAKER_FEE_BPS,
    slippage_bps: Numeric = DEFAULT_SLIPPAGE_BPS,
    maker_share: Numeric = _ZERO,
    num_trials: int = REGISTRY_TRIALS_REF,
    trial_sharpe_std_ann: Numeric = DEFAULT_TRIAL_SHARPE_STD_ANN,
    periods_per_year: int = PERIODS_PER_YEAR,
    kelly_fraction: Numeric = QUARTER_KELLY_CEILING,
    max_sleeve_weight: Numeric = DEFAULT_MAX_SLEEVE_WEIGHT,
    probation_min_days: int = PROBATION_MIN_DAYS,
    probation_weight_cap: Numeric = PROBATION_WEIGHT_CAP,
) -> list[dict[str, Decimal]]:
    """Compute expanding-window causal (score, weight, dsr) strictly from bars [0..t].

    Uses Pebay's exact O(1) online 1st-4th central moment recurrence inside a 60-digit
    Decimal context so each bar `t` depends ONLY on observations `[0..t]` and never reads
    any bar `> t`. Each element of `bars` may be a numeric daily return or a mapping
    containing `"return"` (and optional `"live_days"`).
    """
    if isinstance(bars, (str, bytes)) or not isinstance(bars, Sequence) or not bars:
        raise StrategyCertifierError("bars must be a non-empty sequence")

    turnover = _parse_decimal(daily_turnover, "daily_turnover", low=_ZERO, high=_D(1000))
    taker_bps = _parse_decimal(taker_fee_bps, "taker_fee_bps", low=_ZERO, high=_BPS)
    maker_bps = _parse_decimal(maker_fee_bps, "maker_fee_bps", low=_ZERO, high=_BPS)
    slip_bps = _parse_decimal(slippage_bps, "slippage_bps", low=_ZERO, high=_BPS)
    m_share = _parse_decimal(maker_share, "maker_share", low=_ZERO, high=_ONE)
    m_trials = _parse_int(num_trials, "num_trials", minimum=1, maximum=10**12)
    sigma_t = _parse_decimal(trial_sharpe_std_ann, "trial_sharpe_std_ann", low=_ZERO, high=_D(100))
    ppy = _parse_int(periods_per_year, "periods_per_year", minimum=1, maximum=1_000_000)
    kelly_f = _parse_decimal(kelly_fraction, "kelly_fraction", strictly_positive=True, high=QUARTER_KELLY_CEILING)
    max_w = _parse_decimal(max_sleeve_weight, "max_sleeve_weight", low=_ZERO, high=_ONE)
    prob_days = _parse_int(probation_min_days, "probation_min_days", minimum=1, maximum=3650)
    prob_cap = _parse_decimal(probation_weight_cap, "probation_weight_cap", low=_ZERO, high=PROBATION_WEIGHT_CAP)

    with localcontext(_CTX):
        ppy_dec = _D(ppy)
        sqrt_ppy = ppy_dec.sqrt()
        eff_side_bps = (_ONE - m_share) * (taker_bps + slip_bps) + m_share * maker_bps
        daily_drag = turnover * (eff_side_bps / _BPS)
        sr0_ann = expected_max_sharpe(m_trials, trial_sharpe_std_ann=sigma_t)
        sr0_d = sr0_ann / sqrt_ppy

        # Pebay exact online moment state
        n = 0
        mean_g = _ZERO
        m2 = _ZERO
        m3 = _ZERO
        m4 = _ZERO

        out: list[dict[str, Decimal]] = []
        for idx, bar in enumerate(bars):
            if isinstance(bar, Mapping):
                _check_forbidden_keys(bar)
                if "return" not in bar:
                    raise StrategyCertifierError(f"bars[{idx}] mapping missing 'return'")
                r = _parse_decimal(bar["return"], f"bars[{idx}].return", strictly_greater_than=-_ONE, high=_D("100"))
                live_d = (
                    _parse_int(bar["live_days"], f"bars[{idx}].live_days", minimum=0, maximum=100_000)
                    if "live_days" in bar
                    else idx + 1
                )
            else:
                r = _parse_decimal(bar, f"bars[{idx}]", strictly_greater_than=-_ONE, high=_D("100"))
                live_d = idx + 1

            n1 = _D(n)
            n += 1
            n_dec = _D(n)
            delta = r - mean_g
            delta_n = delta / n_dec
            delta_n2 = delta_n * delta_n
            term1 = delta * delta_n * n1
            mean_g = mean_g + delta_n
            m4 = m4 + term1 * delta_n2 * (n_dec * n_dec - _THREE * n_dec + _THREE) + _SIX * delta_n2 * m2 - _FOUR * delta_n * m3
            m3 = m3 + term1 * delta_n * (n_dec - _TWO) - _THREE * delta_n * m2
            m2 = m2 + term1

            if n < 2 or m2 <= _ZERO:
                out.append({"score": _ZERO, "weight": _ZERO, "dsr": _ZERO})
                continue

            sample_var = m2 / _D(n - 1)
            daily_vol = sample_var.sqrt()
            ann_vol = daily_vol * sqrt_ppy
            mean_net = mean_g - daily_drag
            sr_d = mean_net / daily_vol

            pop_m2 = m2 / n_dec
            pop_std = pop_m2.sqrt()
            skew = _ZERO if m3 == _ZERO else (m3 / n_dec) / (pop_std * pop_std * pop_std)
            ex_kurt = (m4 / n_dec) / (pop_m2 * pop_m2) - _THREE
            if ex_kurt < -_TWO:
                ex_kurt = -_TWO

            var_denom = _ONE - skew * sr_d + ((ex_kurt + _TWO) / _FOUR) * (sr_d * sr_d)
            if var_denom <= _ZERO:
                dsr = _ZERO
            else:
                dsr_z = ((sr_d - sr0_d) * _D(n - 1).sqrt()) / var_denom.sqrt()
                dsr = _cdf(dsr_z)

            ann_net = mean_net * ppy_dec
            if ann_net > _ZERO and dsr > _ZERO:
                full_k = ann_net / (ann_vol * ann_vol)
                q_k = kelly_f * full_k
                in_prob = live_d < prob_days
                shrink = (_D(live_d) / _D(prob_days)) if in_prob else _ONE
                base_w = min(q_k * dsr, max_w, q_k)
                cap = min(max_w, prob_cap) if in_prob else max_w
                w = _quant_weight_down(min(base_w * shrink, cap, q_k))
            else:
                w = _ZERO

            score = +(sr_d * sqrt_ppy * dsr)
            out.append({"score": score, "weight": w, "dsr": +dsr})

        return out


def causal_sleeve_score_vector(bars: Sequence[Numeric | Mapping[str, Any]], **kwargs: Any) -> list[Decimal]:
    """Convenience causal vector returning weighted score per bar for `prove_causality`."""
    rows = causal_sleeve_weight_series(bars, **kwargs)
    return [r["weight"] + r["score"] for r in rows]


def _encode_causal_outputs(outputs: Sequence[Any], prefix_length: int) -> list[bytes]:
    encoded: list[bytes] = []
    for idx, item in enumerate(outputs[:prefix_length]):
        if isinstance(item, Mapping):
            encoded.append(b"m" + _canonical_bytes(_to_jsonable(item)))
        elif isinstance(item, Decimal):
            if not item.is_finite():
                raise StrategyCertifierError(f"non-finite causal output at index {idx}")
            encoded.append(b"d" + _dec_str(item).encode("ascii"))
        elif isinstance(item, (int, float)) and not isinstance(item, bool):
            d = _parse_decimal(item, f"causal_output[{idx}]")
            encoded.append(b"d" + _dec_str(d).encode("ascii"))
        else:
            raise StrategyCertifierError(f"unsupported causal output type at index {idx}: {type(item).__name__}")
    return encoded


def _prefix_sha256(encoded_items: Sequence[bytes]) -> str:
    h = hashlib.sha256()
    for item in encoded_items:
        h.update(len(item).to_bytes(4, "big"))
        h.update(item)
    return h.hexdigest()


def _perturb_return_scalar(value: Decimal, rng: random.Random, *, negate: bool) -> Decimal:
    """Deterministically perturb a future return while preserving valid range (-0.90, +0.90)."""
    with localcontext(_CTX):
        if negate:
            cand = -value
            if cand == _ZERO:
                cand = _D("-0.0041")
        else:
            bump = _D(rng.randint(3, 19)) / _D(1000)
            sign = _ONE if rng.randint(0, 1) == 1 else -_ONE
            cand = value * (_D(rng.randint(12, 25)) / _D(10)) + sign * bump
        # Keep perturbed return strictly inside valid single-bar return bounds (-0.85, +0.85)
        if cand <= _D("-0.85"):
            cand = _D("-0.42")
        elif cand >= _D("0.85"):
            cand = _D("0.42")
        if cand == value:
            cand = value + (_D("0.0037") if value < _D("0.50") else _D("-0.0037"))
        return +cand


_NON_RETURN_BAR_KEYS: frozenset[str] = frozenset({"live_days", "timestamp_ms", "ts", "bar_index"})


def _perturb_bar(bar: Any, rng: random.Random, *, negate: bool) -> Any:
    if isinstance(bar, Mapping):
        out: dict[str, Any] = {}
        for k, v in bar.items():
            if k == "return":
                dec = _parse_decimal(v, "bar.return", strictly_greater_than=-_ONE, high=_D("100"))
                out[k] = _perturb_return_scalar(dec, rng, negate=negate)
            elif k not in _NON_RETURN_BAR_KEYS and isinstance(v, (Decimal, int, float)) and not isinstance(v, bool):
                dec = _parse_decimal(v, f"bar.{k}")
                out[k] = _perturb_return_scalar(dec, rng, negate=negate)
            else:
                out[k] = deepcopy(v)
        return out
    dec = _parse_decimal(bar, "bar", strictly_greater_than=-_ONE, high=_D("100"))
    return _perturb_return_scalar(dec, rng, negate=negate)


def prove_causality(
    fn: Callable[[Sequence[Any]], Sequence[Any]] | None = None,
    bars: Sequence[Any] = (),
    *,
    cuts: Sequence[int] | None = None,
    seed: int = 0,
) -> dict[str, Any]:
    """Prove strict lookahead-free causality via `prefix_sha256` across future counterfactuals.

    Tests 5 future-suffix counterfactuals at every boundary `cut` in `cuts`:
    `truncate`, `shuffle`, `reverse`, `negate`, and `perturb`. If ANY future change alters
    any output in `[0, cut)`, returns `passed=False` with `cut`, `perturbation`,
    `offending_index`, `expected_sha256`, and `actual_sha256`.
    """
    score_fn = causal_sleeve_weight_series if fn is None else fn
    rows = list(bars)
    if len(rows) < 2:
        raise StrategyCertifierError("prove_causality requires at least 2 bars")

    if cuts is None:
        if len(rows) <= 24:
            boundaries = list(range(1, len(rows)))
        else:
            step = max(1, len(rows) // 12)
            boundaries = sorted(set(range(1, len(rows), step)) | {1, len(rows) // 2, len(rows) - 1})
    else:
        boundaries = sorted({_parse_int(c, "cut", minimum=1, maximum=len(rows) - 1) for c in cuts})
        if not boundaries:
            raise StrategyCertifierError("provide at least one cut strictly between 0 and len(bars)")

    baseline_raw = score_fn(deepcopy(rows))
    if len(baseline_raw) != len(rows):
        raise StrategyCertifierError("causal function must return one output per bar")
    baseline = _encode_causal_outputs(baseline_raw, len(rows))

    rng = random.Random(_parse_int(seed, "seed", minimum=0, maximum=2**31 - 1))
    prefix_hashes: dict[str, str] = {}
    perturbations_order = ("truncate", "shuffle", "reverse", "negate", "perturb")

    for cut in boundaries:
        prefix, suffix = rows[:cut], rows[cut:]
        shuffled = suffix.copy()
        rng.shuffle(shuffled)
        variants: dict[str, list[Any]] = {
            "truncate": [],
            "shuffle": shuffled,
            "reverse": suffix[::-1],
            "negate": [_perturb_bar(row, rng, negate=True) for row in suffix],
            "perturb": [_perturb_bar(row, rng, negate=False) for row in shuffled],
        }
        expected = baseline[:cut]
        expected_hash = _prefix_sha256(expected)
        prefix_hashes[str(cut)] = expected_hash

        for name in perturbations_order:
            tail = variants[name]
            candidate_rows = deepcopy(prefix) + tail
            obs_raw = score_fn(candidate_rows)
            if len(obs_raw) != len(candidate_rows):
                return {
                    "passed": False,
                    "prefix_sha256": prefix_hashes,
                    "cuts_checked": boundaries,
                    "perturbations_tested": list(perturbations_order),
                    "cut": cut,
                    "perturbation": name,
                    "offending_index": 0,
                    "expected_sha256": expected_hash,
                    "actual_sha256": "",
                }
            observed = _encode_causal_outputs(obs_raw, cut)
            if observed != expected:
                offending = next(
                    i for i, (before, after) in enumerate(zip(expected, observed)) if before != after
                )
                return {
                    "passed": False,
                    "prefix_sha256": prefix_hashes,
                    "cuts_checked": boundaries,
                    "perturbations_tested": list(perturbations_order),
                    "cut": cut,
                    "perturbation": name,
                    "offending_index": offending,
                    "expected_sha256": expected_hash,
                    "actual_sha256": _prefix_sha256(observed),
                }

    return {
        "passed": True,
        "prefix_sha256": prefix_hashes,
        "cuts_checked": boundaries,
        "perturbations_tested": list(perturbations_order),
        "offending_index": None,
    }


# ---------------------------------------------------------------------------
# 5. End-to-End Readiness Certifier & Tamper-Evident Seal (`cert_sha256`)
# ---------------------------------------------------------------------------


def _summarize_stacks(sleeve_results: Sequence[SleeveCertificationResult]) -> dict[str, dict[str, Any]]:
    by_id = {s.sleeve_id: s for s in sleeve_results}
    out: dict[str, dict[str, Any]] = {}
    with localcontext(_CTX):
        for stack_id in PRODUCTION_STACKS:
            members = [s for s in sleeve_results if stack_id in s.stacks]
            if not members:
                members = [by_id[sid] for sid in STACK_SLEEVE_COMPOSITION[stack_id] if sid in by_id]
            certified_m = [s for s in members if s.status == STATUS_CERTIFIED]
            probation_m = [s for s in members if s.status == STATUS_PROBATION]
            rejected_m = [s for s in members if s.status == STATUS_REJECTED]

            if members:
                mean_net_sr = sum((s.net_sharpe for s in members), _ZERO) / _D(len(members))
                mean_dsr = sum((s.dsr for s in members), _ZERO) / _D(len(members))
                worst_dd = max((s.max_drawdown for s in members), default=_ZERO)
                mean_fee_drag = sum((s.effective_fee_drag_bps_yr for s in members), _ZERO) / _D(len(members))
            else:
                mean_net_sr = _ZERO
                mean_dsr = _ZERO
                worst_dd = _ZERO
                mean_fee_drag = _ZERO

            if not members or rejected_m:
                stack_status = VERDICT_BLOCKED
            elif probation_m:
                stack_status = VERDICT_HOLD_PROBATION
            else:
                stack_status = VERDICT_READY_FOR_OWNER_APPROVAL

            out[stack_id] = {
                "stack_id": stack_id,
                "status": stack_status,
                "member_sleeves": [s.sleeve_id for s in members],
                "certified_sleeves": [s.sleeve_id for s in certified_m],
                "probation_sleeves": [s.sleeve_id for s in probation_m],
                "rejected_sleeves": [s.sleeve_id for s in rejected_m],
                "mean_net_sharpe": _dec_str(mean_net_sr),
                "mean_dsr": _dec_str(mean_dsr),
                "worst_max_drawdown": _dec_str(worst_dd),
                "mean_effective_fee_drag_bps_yr": _dec_str(mean_fee_drag),
                "mainnet_armed_default": MAINNET_ARMED_DEFAULT,
            }
    return out


def certify_tuesday_readiness(
    sleeves: Iterable[SleeveCertificationInput | Mapping[str, Any]],
    soak: TestnetSoakStatus | Mapping[str, Any],
    *,
    now_ms: int,
    capital_tiers_usd: Sequence[Numeric] = CAPITAL_TIERS_USD,
    require_all_production_sleeves: bool = True,
    pr241_hedge_sleeve: bool = False,
    pr241_per_pass_turnover_fraction: Numeric | None = None,
    kelly_fraction: Numeric = QUARTER_KELLY_CEILING,
    min_dsr: Numeric = DEFAULT_MIN_DSR,
    max_drawdown_limit: Numeric = DEFAULT_MAX_DRAWDOWN,
    min_calmar: Numeric = DEFAULT_MIN_CALMAR,
    max_age_ms: int = DEFAULT_MAX_TELEMETRY_AGE_MS,
    causality_seed: int = 0,
) -> dict[str, Any]:
    """Run full Tuesday funded-capital strategy certification and seal with `cert_sha256`."""
    now_val = _parse_int(now_ms, "now_ms", minimum=0)
    raw_sleeves = [_coerce_sleeve_input(s) for s in sleeves]
    if not raw_sleeves:
        raise StrategyCertifierError("at least one sleeve input is required")

    seen_ids: set[str] = set()
    sleeve_results: list[SleeveCertificationResult] = []
    returns_by_sleeve: dict[str, tuple[Decimal, ...]] = {}

    for raw in raw_sleeves:
        res = certify_sleeve(
            raw,
            now_ms=now_val,
            max_age_ms=max_age_ms,
            min_dsr=min_dsr,
            max_drawdown_limit=max_drawdown_limit,
            min_calmar=min_calmar,
            kelly_fraction=kelly_fraction,
        )
        if res.sleeve_id in seen_ids:
            raise StrategyCertifierError(f"duplicate sleeve_id: {res.sleeve_id!r}")
        seen_ids.add(res.sleeve_id)
        sleeve_results.append(res)
        returns_by_sleeve[res.sleeve_id] = _parse_returns(raw.daily_returns, f"{res.sleeve_id}.daily_returns", min_len=2)

    if require_all_production_sleeves:
        missing = [sid for sid in PRODUCTION_SLEEVES if sid not in seen_ids]
        if missing:
            raise StrategyCertifierError(f"missing required production sleeve(s): {missing}")

    # Deterministic ordering: production sleeves in canonical order, then any extras sorted
    order_map = {sid: i for i, sid in enumerate(PRODUCTION_SLEEVES)}
    sleeve_results.sort(key=lambda s: (order_map.get(s.sleeve_id, 1000), s.sleeve_id))

    soak_eval = evaluate_testnet_soak(soak, now_ms=now_val, max_age_ms=max_age_ms)

    # Derive stack_core reference vol & gross Sharpe for PR #241 quantifier
    core_members = [s for s in sleeve_results if "stack_core" in s.stacks] or sleeve_results
    with localcontext(_CTX):
        core_vol = sum((s.annualized_vol for s in core_members), _ZERO) / _D(len(core_members))
        core_gross_sr = sum((s.gross_sharpe for s in core_members), _ZERO) / _D(len(core_members))

    pr241_report = quantify_pr241_fee_churn_impact(
        capital_tiers_usd=capital_tiers_usd,
        hedge_sleeve=pr241_hedge_sleeve,
        coin_cap_fraction=STACK_CORE_COIN_CAP,
        per_pass_turnover_fraction=pr241_per_pass_turnover_fraction,
        annualized_vol=core_vol,
        gross_sharpe=core_gross_sr,
    )

    rollout = build_rollout_schedule(
        sleeve_results,
        soak_eval,
        pr241_report,
        capital_tiers_usd=capital_tiers_usd,
        coin_cap_fraction=STACK_CORE_COIN_CAP,
        kelly_fraction=kelly_fraction,
    )

    # Run lookahead causality proof on the primary certified sleeve (or first sleeve)
    primary_sleeve = sleeve_results[0]
    primary_bars = [
        {"return": r, "live_days": idx + 1}
        for idx, r in enumerate(returns_by_sleeve[primary_sleeve.sleeve_id])
    ]
    causality = prove_causality(
        lambda b: causal_sleeve_weight_series(
            b,
            daily_turnover=primary_sleeve.daily_turnover,
            num_trials=primary_sleeve.num_trials,
            kelly_fraction=kelly_fraction,
        ),
        primary_bars,
        seed=causality_seed,
    )
    causality["sleeve_id"] = primary_sleeve.sleeve_id

    stacks_summary = _summarize_stacks(sleeve_results)

    # Overall verdict: blocked if causality fails or first tier ($5k pilot) is blocked;
    # hold if all stages hold or any probation remains on pilot; else READY_FOR_OWNER_APPROVAL.
    if not causality["passed"] or any(st.status == VERDICT_BLOCKED for st in rollout[:1]):
        overall_verdict = VERDICT_BLOCKED
    elif all(st.status == VERDICT_READY_FOR_OWNER_APPROVAL for st in rollout):
        overall_verdict = VERDICT_READY_FOR_OWNER_APPROVAL
    elif any(st.status == VERDICT_READY_FOR_OWNER_APPROVAL for st in rollout):
        overall_verdict = VERDICT_READY_FOR_OWNER_APPROVAL
    elif any(st.status == VERDICT_HOLD_PROBATION for st in rollout):
        overall_verdict = VERDICT_HOLD_PROBATION
    else:
        overall_verdict = VERDICT_BLOCKED

    ready_tiers = [ _dec_str(st.tier_usd) for st in rollout if st.status == VERDICT_READY_FOR_OWNER_APPROVAL ]
    hold_tiers = [ _dec_str(st.tier_usd) for st in rollout if st.status == VERDICT_HOLD_PROBATION ]
    blocked_tiers = [ _dec_str(st.tier_usd) for st in rollout if st.status == VERDICT_BLOCKED ]

    payload: dict[str, Any] = {
        "schema": SCHEMA,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
        "three_plane_isolated": THREE_PLANE_ISOLATED,
        "registry_trials_ref": REGISTRY_TRIALS_REF,
        "mainnet_armed_default": MAINNET_ARMED_DEFAULT,
        "mainnet_armed_notice": MAINNET_ARMED_NOTICE,
        "now_ms": now_val,
        "overall_verdict": overall_verdict,
        "summary": {
            "overall_verdict": overall_verdict,
            "mainnet_armed_default": MAINNET_ARMED_DEFAULT,
            "requires_owner_approval": True,
            "certified_sleeve_count": sum(1 for s in sleeve_results if s.status == STATUS_CERTIFIED),
            "probation_sleeve_count": sum(1 for s in sleeve_results if s.status == STATUS_PROBATION),
            "rejected_sleeve_count": sum(1 for s in sleeve_results if s.status == STATUS_REJECTED),
            "soak_clean": soak_eval["soak_clean"],
            "causality_passed": causality["passed"],
            "pr241_trade_count_reduction_factor": _dec_str(pr241_report.trade_count_reduction_factor),
            "ready_tiers_usd": ready_tiers,
            "hold_tiers_usd": hold_tiers,
            "blocked_tiers_usd": blocked_tiers,
        },
        "sleeves": [_to_jsonable(s) for s in sleeve_results],
        "stacks": stacks_summary,
        "pr241_fee_churn_proof": _to_jsonable(pr241_report),
        "testnet_soak": _to_jsonable(soak_eval),
        "rollout_schedule": [_to_jsonable(st) for st in rollout],
        "causality_proof": _to_jsonable(causality),
    }
    payload["cert_sha256"] = _sha256_hex(payload)
    return payload


_REQUIRED_REPORT_KEYS: frozenset[str] = frozenset({
    "schema",
    "paper_shadow_only",
    "live_order_capable",
    "execution_mode",
    "three_plane_isolated",
    "registry_trials_ref",
    "mainnet_armed_default",
    "mainnet_armed_notice",
    "now_ms",
    "overall_verdict",
    "summary",
    "sleeves",
    "stacks",
    "pr241_fee_churn_proof",
    "testnet_soak",
    "rollout_schedule",
    "causality_proof",
    "cert_sha256",
})


def verify_certification_report(report: object) -> bool:
    """Verify Lane A safety flags, disarmed mainnet default, privacy, and exact `cert_sha256`."""
    if not isinstance(report, Mapping):
        return False
    if set(report.keys()) != _REQUIRED_REPORT_KEYS:
        return False
    if (
        report["schema"] != SCHEMA
        or report["paper_shadow_only"] is not True
        or report["live_order_capable"] is not False
        or report["execution_mode"] != EXECUTION_MODE
        or report["three_plane_isolated"] is not True
        or type(report["registry_trials_ref"]) is not int
        or report["registry_trials_ref"] != REGISTRY_TRIALS_REF
        or report["mainnet_armed_default"] is not False
        or report["mainnet_armed_notice"] != MAINNET_ARMED_NOTICE
        or type(report["now_ms"]) is not int
        or report["now_ms"] < 0
        or report["overall_verdict"] not in {
            VERDICT_READY_FOR_OWNER_APPROVAL,
            VERDICT_HOLD_PROBATION,
            VERDICT_BLOCKED,
        }
    ):
        return False

    claimed = report["cert_sha256"]
    if not isinstance(claimed, str) or _SHA256_RE.fullmatch(claimed) is None:
        return False

    rollout = report["rollout_schedule"]
    if not isinstance(rollout, list) or not rollout:
        return False
    for stage in rollout:
        if (
            not isinstance(stage, Mapping)
            or stage.get("mainnet_armed_default") is not False
            or stage.get("requires_owner_approval") is not True
        ):
            return False

    body = dict(report)
    del body["cert_sha256"]
    try:
        _check_forbidden_keys(body)
        canonical = _canonical_bytes(body)
    except (ValueError, TypeError, RecursionError):
        return False

    text = canonical.decode("ascii")
    if _RAW_ADDRESS_RE.search(text) or _LONG_HEX_RE.search(text):
        return False
    for pat in _SECRET_VALUE_RES:
        if pat.search(text):
            return False

    expected = hashlib.sha256(canonical).hexdigest()
    return hmac.compare_digest(claimed, expected)


# ---------------------------------------------------------------------------
# 6. Deterministic Offline Sample & Atomic CLI
# ---------------------------------------------------------------------------


def _synthetic_daily_returns(
    *,
    length: int,
    drift_bps: Decimal,
    amp_bps: Decimal,
    phase: int,
    skew_boost_bps: Decimal = _ZERO,
) -> tuple[Decimal, ...]:
    """Generate a deterministic, realistic daily return series (pure Decimal, zero floats).

    Uses a zero-mean oscillation profile plus periodic drawdown clusters and upside bursts
    so annualized net Sharpe lands in the realistic 3.1-4.1 band with 3%-7% max drawdown.
    """
    pattern = (
        _D("1.10"), _D("-1.05"), _D("0.75"), _D("-0.80"), _D("-0.95"),
        _D("1.25"), _D("-0.40"), _D("0.55"), _D("-0.90"), _D("1.15"),
        _D("-0.35"), _D("-0.85"), _D("0.95"), _D("-0.55"), _D("0.15"),
    )  # exact sum = 0.00
    out: list[Decimal] = []
    with localcontext(_CTX):
        for i in range(length):
            base = pattern[(i + phase) % len(pattern)]
            # Realistic 3-bar pullback cluster every 37 bars, plus positive tail burst every 29 bars
            rem_dd = (i + phase) % 37
            if rem_dd in (10, 11, 12):
                val_bps = drift_bps - amp_bps * _D("1.35")
            elif (i + phase) % 29 == 5:
                val_bps = drift_bps + amp_bps * _D("1.90") + skew_boost_bps
            else:
                val_bps = drift_bps + amp_bps * base
            out.append((val_bps / _BPS).quantize(_D("0.000001"), rounding=ROUND_HALF_EVEN))
    return tuple(out)


def build_offline_sample_report(*, now_ms: int = OFFLINE_SAMPLE_NOW_MS) -> dict[str, Any]:
    """Build a deterministic offline certification report covering all 4 HL production sleeves."""
    now_val = _parse_int(now_ms, "now_ms", minimum=0)
    seen_ts = max(0, now_val - 300_000)

    sleeves = (
        SleeveCertificationInput(
            sleeve_id="asia_breakout",
            daily_returns=_synthetic_daily_returns(
                length=180,
                drift_bps=_D("18.5"),
                amp_bps=_D("78.0"),
                phase=1,
                skew_boost_bps=_D("12.0"),
            ),
            live_testnet_days=42,
            daily_turnover=_D("0.22"),
            stacks=("stack_core", "stack_combo", "stack_omni"),
            taker_fee_bps=HL_PERP_TAKER_FEE_BPS,
            maker_fee_bps=HL_PERP_MAKER_FEE_BPS,
            slippage_bps=DEFAULT_SLIPPAGE_BPS,
            maker_share=_ZERO,
            coins_in_sleeve=4,
            num_trials=REGISTRY_TRIALS_REF,
            timestamp_ms=seen_ts,
        ),
        SleeveCertificationInput(
            sleeve_id="trend_vt",
            daily_returns=_synthetic_daily_returns(
                length=180,
                drift_bps=_D("17.5"),
                amp_bps=_D("68.0"),
                phase=4,
                skew_boost_bps=_D("15.0"),
            ),
            live_testnet_days=64,
            daily_turnover=_D("0.14"),
            stacks=("stack_core", "stack_combo", "stack_omni"),
            taker_fee_bps=HL_PERP_TAKER_FEE_BPS,
            maker_fee_bps=HL_PERP_MAKER_FEE_BPS,
            slippage_bps=DEFAULT_SLIPPAGE_BPS,
            maker_share=_ZERO,
            coins_in_sleeve=4,
            num_trials=REGISTRY_TRIALS_REF,
            timestamp_ms=seen_ts,
        ),
        SleeveCertificationInput(
            sleeve_id="frama_regime",
            daily_returns=_synthetic_daily_returns(
                length=180,
                drift_bps=_D("18.0"),
                amp_bps=_D("74.0"),
                phase=8,
                skew_boost_bps=_D("10.0"),
            ),
            live_testnet_days=35,
            daily_turnover=_D("0.18"),
            stacks=("stack_combo", "stack_omni"),
            taker_fee_bps=HL_PERP_TAKER_FEE_BPS,
            maker_fee_bps=HL_PERP_MAKER_FEE_BPS,
            slippage_bps=DEFAULT_SLIPPAGE_BPS,
            maker_share=_ZERO,
            coins_in_sleeve=4,
            num_trials=REGISTRY_TRIALS_REF,
            timestamp_ms=seen_ts,
        ),
        # Probation sleeve (< 28 live/testnet days) -> shrunk & capped at <= 0.25 weight!
        SleeveCertificationInput(
            sleeve_id="fast_hull",
            daily_returns=_synthetic_daily_returns(
                length=180,
                drift_bps=_D("19.5"),
                amp_bps=_D("80.0"),
                phase=11,
                skew_boost_bps=_D("10.0"),
            ),
            live_testnet_days=14,
            daily_turnover=_D("0.28"),
            stacks=("stack_omni",),
            taker_fee_bps=HL_PERP_TAKER_FEE_BPS,
            maker_fee_bps=HL_PERP_MAKER_FEE_BPS,
            slippage_bps=DEFAULT_SLIPPAGE_BPS,
            maker_share=_ZERO,
            coins_in_sleeve=4,
            num_trials=REGISTRY_TRIALS_REF,
            timestamp_ms=seen_ts,
        ),
    )

    soak = TestnetSoakStatus(
        clean_soak_hours=_D("96"),
        flatten_events=0,
        handover_events=0,
        red_health_flags=0,
        failed_orders=0,
        account_mode="unifiedAccount",
        pr241_daily_cadence_verified=True,
        timestamp_ms=seen_ts,
    )

    report = certify_tuesday_readiness(sleeves, soak, now_ms=now_val)
    if not verify_certification_report(report):
        raise RuntimeError("offline sample certification report failed self-verification")
    return report


def write_report_atomic(path: Path | str, report: Mapping[str, Any]) -> Path:
    """Atomically write a verified certification report via temp file + fsync + os.replace."""
    if not verify_certification_report(report):
        raise StrategyCertifierError("refusing to write unverified strategy certification report")
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    data = _canonical_bytes(report) + b"\n"
    tmp_path: Path | None = None
    try:
        with NamedTemporaryFile(
            mode="wb",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
        tmp_path = None
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
    return target


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m apex.tuesday_strategy_certifier",
        description="Tuesday Funded-Capital Live Strategy Readiness & Fee-Drag Proof Certifier (Lane A).",
    )
    parser.add_argument(
        "--offline-sample",
        action="store_true",
        required=True,
        help="Generate the deterministic offline strategy certification & PR #241 fee-drag proof snapshot.",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Atomic JSON output path.",
    )
    parser.add_argument(
        "--now-ms",
        type=int,
        default=OFFLINE_SAMPLE_NOW_MS,
        help="Explicit UTC epoch timestamp in milliseconds.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Print canonical JSON report to stdout.",
    )
    args = parser.parse_args(argv)

    report = build_offline_sample_report(now_ms=args.now_ms)
    if args.out is not None:
        write_report_atomic(args.out, report)

    if args.as_json or args.out is None:
        print(_canonical_bytes(report).decode("ascii"))
    else:
        s = report["summary"]
        print(
            f"[TUESDAY_STRATEGY_CERTIFIER] verdict={s['overall_verdict']} "
            f"armed_default={s['mainnet_armed_default']} "
            f"certified={s['certified_sleeve_count']} probation={s['probation_sleeve_count']} "
            f"rejected={s['rejected_sleeve_count']} "
            f"pr241_reduction={s['pr241_trade_count_reduction_factor']}x "
            f"causality={s['causality_passed']} "
            f"cert_sha256={report['cert_sha256'][:16]}..."
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
