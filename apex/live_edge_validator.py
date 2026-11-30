"""Offline Real-Money Sleeve Promotion, DSR/Trial-Count Shrinkage & Kelly-Capped Allocation Certifier.

Paper/shadow research only (`PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`).
Nothing in this module can sign, submit, cancel, or route live exchange orders; every
allocation output is a dry-run recommendation requiring explicit owner approval.

Mathematical specification (`SCHEMA = "apex.live_edge_validator.v1"`)
---------------------------------------------------------------------
All arithmetic runs inside an explicit 60-significant-digit `decimal.localcontext`
(`ROUND_HALF_EVEN`) with zero floating-point math, zero wall-clock reads (explicit
`now_ms: int`), zero network I/O, and zero imports from live-execution or Lane B modules.

1. Normal distribution (60-digit pure `Decimal`):
   - Density: ``phi(x) = exp(-x^2 / 2) / sqrt(2 * pi)`` (0 for ``|x| > 50``).
   - CDF ``Phi(x)``: all-positive Abramowitz-Stegun 26.2.11 Taylor series for ``|x| < 5``;
     240-term backward Laplace continued fraction (A-S 26.2.14) for ``5 <= |x| <= 50``;
     exact 0/1 beyond 50. Upper tail ``S(x) = 1 - Phi(x)`` is evaluated directly to
     eliminate catastrophic cancellation in extreme tails.
   - Quantile ``Phi^{-1}(p)`` & Inverse Survival Function ``ISF(q) = Phi^{-1}(1 - q)``:
     Abramowitz-Stegun 26.2.23 rational seed refined by safeguarded cubic Halley iteration
     on the strictly concave log-survival equation ``ln S(x) - ln q = 0``.

2. Bailey & López de Prado (2012, 2014) Expected Maximum Sharpe, PSR & DSR:
   - Crypto 24/7 daily bars (`PERIODS_PER_YEAR = 365`).
   - Annualized Sharpe ``SR_ann`` converts to per-period (daily) Sharpe
     ``SR_d = SR_ann / sqrt(365)``.
   - Firm trial registry default: ``DEFAULT_REGISTRY_TRIALS`` (read-only, follows
     `apex/trials.py:REGISTRY_TRIALS` via stdlib ``ast``; zero import of `apex.trials`). Cross-trial annualized
     Sharpe dispersion defaults to ``DEFAULT_TRIAL_SHARPE_STD_ANN = Decimal("0.91")``
     (matching `docs/GROUND_TRUTH.md` §5).
   - Expected Maximum Sharpe under ``M`` independent trials:
     ``SR_0_ann = sigma_SR_ann * ((1 - gamma) * ISF(1/M) + gamma * ISF(1/(M*e)))`` for
     ``M >= 2`` (``0`` when ``M == 1`` or ``sigma_SR_ann == 0``), and
     ``SR_0_d = SR_0_ann / sqrt(365)``.
   - Non-normal asymptotic Sharpe variance denominator (Fisher excess kurtosis ``kurt``,
     so raw Pearson kurtosis ``gamma_4 = kurt + 3`` and ``gamma_4 - 1 = kurt + 2``):
     ``V = 1 - skew * SR_d + ((kurt + 2) / 4) * SR_d^2``.
     If ``V <= 0`` (impossible higher moments), the gate fails closed (`REJECTED_FOR_LIVE`).
   - Probabilistic Sharpe Ratio:
     ``PSR = Phi(SR_d * sqrt(T - 1) / sqrt(V))``
   - Deflated Sharpe Ratio:
     ``DSR = Phi((SR_d - SR_0_d) * sqrt(T - 1) / sqrt(V))``
     where ``T = active_days >= 2``.

3. Sample-Horizon Shrinkage, Suspicious-Sharpe Audit & Execution-Gap Gates:
   - Hard rejections (`REJECTED_FOR_LIVE`, ``recommended_weight = 0``):
     * Stale telemetry (``now_ms - timestamp_ms > max_age_ms``) -> `STALE_TELEMETRY`
     * Insufficient active sample (``active_days < 2``) -> `INSUFFICIENT_ACTIVE_DAYS`
     * Non-positive Sharpe variance denominator -> `NON_POSITIVE_SHARPE_VARIANCE`
     * ``observed_sharpe <= 0`` -> `NON_POSITIVE_SHARPE`
     * ``DSR < min_dsr`` (default ``0.50``) -> `DSR_BELOW_THRESHOLD`
     * ``max_drawdown_pct > max_drawdown_limit`` (default ``0.10``) -> `MAX_DRAWDOWN_EXCEEDED`
     * Net expected return after excess slippage and funding drag ``<= 0`` -> `NET_EDGE_NON_POSITIVE`
   - Sample-horizon Bayesian shrinkage:
     * ``active_days < 28`` -> `PROBATION_SHORT_SAMPLE`, shrinkage factor
       ``active_days / 28``, hard pilot cap ``<= 0.05``.
   - Suspicious high-Sharpe audit gate ("high Sharpe is a bug until proven"):
     * ``observed_sharpe > 4.0 and active_days < 60`` -> `SUSPICIOUS_SHARPE_AUDIT_REQUIRED`
       (`audit_required = True`); held at ``0.00`` live allocation until audited
       (`PROBATION_SHORT_SAMPLE` if ``active_days < 28``, else `AUDIT_REQUIRED`).
   - Execution slippage gap:
     * ``realized_slippage_bps > 1.5 * model_slippage_bps`` -> `EXECUTION_GAP_WARN` and
       monotone multiplicative slippage haircut ``(1.5 * model) / realized`` (or
       ``1 / (1 + realized / 10)`` when ``model == 0``), plus annualized excess slippage
       return drag ``(realized - model) / 10000 * daily_turnover * 365``.

4. Fractional-Kelly Capped Live Capital Allocator & DEFCON Scaling:
   - Quarter-Kelly (``0.25x``) of ``net_expected_return_apr / annualized_vol^2``, shrunk by
     ``DSR * shrinkage_factor * slippage_haircut_factor``, capped per sleeve and across the
     portfolio (`max_total_weight <= 1.00`) with exact `Decimal` weight-sum conservation
     (``total_allocated_weight + cash_reserve_weight == 1``).
   - DEFCON budget scaling:
     * ``DEFCON_5_CALM``: 1.00x
     * ``DEFCON_4_GUARDED``: 0.75x
     * ``DEFCON_3_ELEVATED``: 0.50x
     * ``DEFCON_2_SEVERE``: 0.25x, strictly reduce-only (`w_i <= current_w_i`), zero new
       sleeve promotions.
     * ``DEFCON_1_EMERGENCY``: 0.00x full flatten, zero new sleeve promotions.
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import hmac
import json
import math
import os
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, fields
from decimal import (
    ROUND_DOWN,
    ROUND_HALF_EVEN,
    Context,
    Decimal,
    DivisionByZero,
    InvalidOperation,
    Overflow,
    localcontext,
)
from pathlib import Path
from tempfile import NamedTemporaryFile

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



# --------------------------------------------------------------------------- Lane A & schema constants

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
THREE_PLANE_ISOLATED = True
EXECUTION_MODE = "PAPER_SHADOW_ONLY"
SCHEMA = "apex.live_edge_validator.v1"

DEFAULT_REGISTRY_TRIALS: int = _registry_trials_from_source()  # follows apex/trials.py REGISTRY_TRIALS (read via ast, zero apex.trials import)
DEFAULT_TRIAL_SHARPE_STD_ANN: Decimal = Decimal("0.91")  # Matches docs/GROUND_TRUTH.md §5
PERIODS_PER_YEAR: int = 365
DEFAULT_MAX_AGE_MS: int = 86_400_000  # 24 hours in UTC ms
MAX_TIMESTAMP_MS: int = 253_402_300_799_999  # 9999-12-31T23:59:59.999Z

# Gate & allocation policy constants
PROBATION_MIN_ACTIVE_DAYS: int = 28
SUSPICIOUS_SHARPE_MIN_DAYS: int = 60
SUSPICIOUS_SHARPE_THRESHOLD: Decimal = Decimal("4.0")
SLIPPAGE_GAP_MULTIPLIER: Decimal = Decimal("1.5")
DEFAULT_MIN_DSR: Decimal = Decimal("0.50")
DEFAULT_MAX_DRAWDOWN_LIMIT: Decimal = Decimal("0.10")
DEFAULT_KELLY_FRACTION: Decimal = Decimal("0.25")
DEFAULT_MAX_SLEEVE_WEIGHT: Decimal = Decimal("0.25")
DEFAULT_MAX_PROBATION_WEIGHT: Decimal = Decimal("0.05")
HARD_MAX_PROBATION_WEIGHT: Decimal = Decimal("0.05")
DEFAULT_MAX_TOTAL_WEIGHT: Decimal = Decimal("1.00")

# Status codes
STATUS_CERTIFIED_LIVE = "CERTIFIED_LIVE"
STATUS_PROBATION_SHORT_SAMPLE = "PROBATION_SHORT_SAMPLE"
STATUS_AUDIT_REQUIRED = "AUDIT_REQUIRED"
STATUS_REJECTED_FOR_LIVE = "REJECTED_FOR_LIVE"

# Flag / warning codes
FLAG_PROBATION_SHORT_SAMPLE = "PROBATION_SHORT_SAMPLE"
FLAG_SUSPICIOUS_SHARPE_AUDIT_REQUIRED = "SUSPICIOUS_SHARPE_AUDIT_REQUIRED"
FLAG_EXECUTION_GAP_WARN = "EXECUTION_GAP_WARN"
FLAG_STALE_TELEMETRY = "STALE_TELEMETRY"
FLAG_INSUFFICIENT_ACTIVE_DAYS = "INSUFFICIENT_ACTIVE_DAYS"
FLAG_NON_POSITIVE_SHARPE = "NON_POSITIVE_SHARPE"
FLAG_DSR_BELOW_THRESHOLD = "DSR_BELOW_THRESHOLD"
FLAG_MAX_DRAWDOWN_EXCEEDED = "MAX_DRAWDOWN_EXCEEDED"
FLAG_NON_POSITIVE_SHARPE_VARIANCE = "NON_POSITIVE_SHARPE_VARIANCE"
FLAG_NET_EDGE_NON_POSITIVE = "NET_EDGE_NON_POSITIVE"
FLAG_DEFCON_REDUCE_ONLY = "DEFCON_REDUCE_ONLY"
FLAG_DEFCON_EMERGENCY_FLATTEN = "DEFCON_EMERGENCY_FLATTEN"
FLAG_BLOCKED_DEFCON_NO_NEW_PROMOTION = "BLOCKED_DEFCON_NO_NEW_PROMOTION"
FLAG_MISSING_SLEEVE_TELEMETRY = "MISSING_SLEEVE_TELEMETRY"
FLAG_INVALID_TELEMETRY = "INVALID_TELEMETRY"
FLAG_MANUAL_RISK_REVIEW_REQUIRED = "MANUAL_RISK_REVIEW_REQUIRED"

# DEFCON ladder
DEFCON_5_CALM = "DEFCON_5_CALM"
DEFCON_4_GUARDED = "DEFCON_4_GUARDED"
DEFCON_3_ELEVATED = "DEFCON_3_ELEVATED"
DEFCON_2_SEVERE = "DEFCON_2_SEVERE"
DEFCON_1_EMERGENCY = "DEFCON_1_EMERGENCY"

DEFCON_BUDGET_MULTIPLIERS: dict[str, Decimal] = {
    DEFCON_5_CALM: Decimal("1.00"),
    DEFCON_4_GUARDED: Decimal("0.75"),
    DEFCON_3_ELEVATED: Decimal("0.50"),
    DEFCON_2_SEVERE: Decimal("0.25"),
    DEFCON_1_EMERGENCY: Decimal("0.00"),
}

# --------------------------------------------------------------------------- Exact Decimal contexts & math constants

Numeric = Decimal | int | float | str

_D = Decimal
_ZERO = _D(0)
_ONE = _D(1)
_TWO = _D(2)
_FOUR = _D(4)
_HALF = _D("0.5")
_TEN = _D(10)
_BPS = _D(10_000)
_WEIGHT_QUANT = _D("0.000001")
_METRIC_QUANT = _D("1e-12")
_DENOM_FLOOR = _D("1e-12")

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
_JSON_QUANTUM = _D("1e-18")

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

# --------------------------------------------------------------------------- Security & three-plane isolation

_ADDRESS_40_RE = re.compile(r"(?<![0-9a-fA-F])0[xX]([0-9a-fA-F]{4})[0-9a-fA-F]{32}([0-9a-fA-F]{4})(?![0-9a-fA-F])")
_LONG_HEX_RE = re.compile(r"(?<![0-9a-fA-F])0[xX][0-9a-fA-F]{41,}(?![0-9a-fA-F])")
_RAW_ADDRESS_RE = re.compile(r"0[xX][0-9a-fA-F]{40}")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

_FORBIDDEN_KEYS = frozenset({
    "apikey", "apisecret", "accesstoken", "accesskey", "authorization", "authtoken",
    "bearertoken", "clientsecret", "credential", "credentials", "key", "mnemonic",
    "passphrase", "password", "private", "privatekey", "privkey", "refreshtoken",
    "secret", "secretkey", "seed", "seedphrase", "signingkey", "token", "walletkey",
    "walletprivatekey", "xprv", "wif", "nsec",
    "email", "emailaddress", "phone", "phonenumber", "fullname", "firstname", "lastname",
    "dateofbirth", "dob", "ssn", "taxid", "passport", "passportnumber", "nationalid",
    "homeaddress", "ipaddress", "kyc", "kycdata", "customerorders", "individualorder",
})
_FORBIDDEN_KEY_SUBSTRINGS = (
    "privatekey", "privkey", "signingkey", "secret", "apikey", "mnemonic", "passphrase",
    "password", "seedphrase", "walletkey", "credential", "authorization", "bearer",
    "customer", "clientorder", "individualorder", "personallyidentifiable", "passport",
    "socialsecurity", "mainnetarmed",
)


class LiveEdgeTelemetryError(ValueError):
    """Malformed, non-finite, future-dated, or out-of-range sleeve telemetry; fails closed."""


class ThreePlaneIsolationError(ValueError):
    """Forbidden secret, signing, key-material, or customer PII payload; refused outright."""


# --------------------------------------------------------------------------- Data models


@dataclass(frozen=True)
class SleeveTrackRecord:
    """Observed live/paper sleeve performance and execution telemetry available at `timestamp_ms`."""

    sleeve_id: str
    active_days: int
    total_days: int
    observed_sharpe: Numeric
    annualized_vol: Numeric
    skewness: Numeric
    excess_kurtosis: Numeric
    max_drawdown_pct: Numeric
    realized_slippage_bps: Numeric
    model_slippage_bps: Numeric
    funding_drag_apr_pct: Numeric
    daily_turnover: Numeric
    num_trials: int = DEFAULT_REGISTRY_TRIALS
    timestamp_ms: int | None = None


_TRACK_RECORD_FIELDS = frozenset(f.name for f in fields(SleeveTrackRecord))


@dataclass(frozen=True)
class SleeveEvaluation:
    """Deterministic statistical certification and shrinkage verdict for one sleeve."""

    sleeve_id: str
    status: str
    eligible_for_live: bool
    audit_required: bool
    is_stale: bool
    active_days: int
    total_days: int
    activity_ratio: Decimal
    num_trials: int
    observed_sharpe: Decimal
    observed_sharpe_daily: Decimal
    expected_max_sharpe_ann: Decimal
    expected_max_sharpe_daily: Decimal
    sharpe_variance_denom: Decimal
    psr: Decimal
    dsr: Decimal
    annualized_vol: Decimal
    skewness: Decimal
    excess_kurtosis: Decimal
    max_drawdown_pct: Decimal
    realized_slippage_bps: Decimal
    model_slippage_bps: Decimal
    slippage_ratio: Decimal | None
    excess_slippage_apr: Decimal
    funding_drag_apr_pct: Decimal
    daily_turnover: Decimal
    net_expected_return_apr: Decimal
    net_sharpe_estimate: Decimal
    shrinkage_factor: Decimal
    slippage_haircut_factor: Decimal
    full_kelly_weight: Decimal
    quarter_kelly_weight: Decimal
    dsr_shrunk_kelly_weight: Decimal
    max_allowed_weight: Decimal
    recommended_weight: Decimal
    flags: tuple[str, ...]
    rejection_reasons: tuple[str, ...]
    timestamp_ms: int
    telemetry_age_ms: int
    dry_run_only: bool = True
    requires_owner_approval: bool = True


@dataclass(frozen=True)
class AllocationResult:
    """Fractional-Kelly, cap-enforced, DEFCON-scaled dry-run live capital allocation."""

    now_ms: int
    defcon: str
    defcon_multiplier: Decimal
    new_promotions_allowed: bool
    reduce_only: bool
    kelly_fraction: Decimal
    max_sleeve_weight: Decimal
    max_probation_weight: Decimal
    max_total_weight: Decimal
    effective_max_total_weight: Decimal
    allow_probation: bool
    evaluations: tuple[SleeveEvaluation, ...]
    weights: dict[str, Decimal]
    weight_deltas: dict[str, Decimal]
    total_allocated_weight: Decimal
    cash_reserve_weight: Decimal
    certified_sleeves: tuple[str, ...]
    probation_sleeves: tuple[str, ...]
    audit_held_sleeves: tuple[str, ...]
    rejected_sleeves: tuple[str, ...]
    warnings: tuple[str, ...]
    dry_run_only: bool = True
    requires_owner_approval: bool = True


# --------------------------------------------------------------------------- Validation & sanitization helpers


def _check_forbidden_keys(value: object) -> None:
    if isinstance(value, Mapping):
        for key, item in value.items():
            if isinstance(key, str):
                if _LONG_HEX_RE.search(key):
                    raise ThreePlaneIsolationError("potential raw hex key material in field name")
                compact = re.sub(r"[^a-z0-9]", "", key.lower())
                if compact in _FORBIDDEN_KEYS or any(sub in compact for sub in _FORBIDDEN_KEY_SUBSTRINGS):
                    raise ThreePlaneIsolationError(
                        "forbidden secret, signing, or customer field in live edge validator payload"
                    )
            _check_forbidden_keys(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _check_forbidden_keys(item)


def mask_eth_addresses(text: str) -> str:
    """Mask any 40-hex EVM address (`0x1234...abcd`) and reject longer raw hex key material."""
    if not isinstance(text, str):
        raise LiveEdgeTelemetryError("identifier must be a string")
    if _LONG_HEX_RE.search(text):
        raise ThreePlaneIsolationError("potential raw hex key material rejected")
    return _ADDRESS_40_RE.sub(lambda m: f"0x{m.group(1).lower()}...{m.group(2).lower()}", text)


def _sanitize_sleeve_id(value: object) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 160:
        raise LiveEdgeTelemetryError("sleeve_id must be a nonempty printable string <= 160 chars")
    if any(not ch.isprintable() for ch in value):
        raise LiveEdgeTelemetryError("sleeve_id must contain only printable characters")
    masked = mask_eth_addresses(value.strip())
    compact = re.sub(r"[^a-z0-9]", "", masked.lower())
    if compact in _FORBIDDEN_KEYS or any(sub in compact for sub in _FORBIDDEN_KEY_SUBSTRINGS):
        raise ThreePlaneIsolationError("forbidden secret or customer identifier in sleeve_id")
    return masked


def _parse_decimal(
    value: object,
    name: str,
    *,
    low: Decimal | None = None,
    high: Decimal | None = None,
    strictly_positive: bool = False,
) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise LiveEdgeTelemetryError(f"{name} must be a finite real number, not bool or None")
    if isinstance(value, Decimal):
        num = value
    elif isinstance(value, int):
        num = _D(value)
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise LiveEdgeTelemetryError(f"{name} must be finite (no NaN/Inf)")
        num = _D(str(value))
    elif isinstance(value, str):
        raw = value.strip()
        if not raw:
            raise LiveEdgeTelemetryError(f"{name} must be a finite decimal string")
        try:
            num = _D(raw)
        except InvalidOperation:
            raise LiveEdgeTelemetryError(f"{name} must be a finite decimal string") from None
    else:
        raise LiveEdgeTelemetryError(f"{name} must be a Decimal, int, float, or decimal string")

    if not num.is_finite():
        raise LiveEdgeTelemetryError(f"{name} must be finite (no NaN/sNaN/Inf)")
    tup = num.as_tuple()
    if len(tup.digits) > 60 or not -70 <= tup.exponent <= 20 or num.adjusted() > 20:
        raise LiveEdgeTelemetryError(f"{name} exceeds supported exact decimal range")
    if strictly_positive and num <= _ZERO:
        raise LiveEdgeTelemetryError(f"{name} must be strictly positive")
    if low is not None and num < low:
        raise LiveEdgeTelemetryError(f"{name} must be >= {low}")
    if high is not None and num > high:
        raise LiveEdgeTelemetryError(f"{name} must be <= {high}")
    return _ZERO if num == _ZERO else num


def _parse_int(value: object, name: str, *, minimum: int = 0, maximum: int = MAX_TIMESTAMP_MS) -> int:
    if type(value) is not int:
        raise LiveEdgeTelemetryError(f"{name} must be an int (bools rejected)")
    if not minimum <= value <= maximum:
        raise LiveEdgeTelemetryError(f"{name} must be in [{minimum}, {maximum}]")
    return value


def _parse_defcon(defcon: object) -> str:
    if not isinstance(defcon, str) or defcon not in DEFCON_BUDGET_MULTIPLIERS:
        raise LiveEdgeTelemetryError(f"unknown DEFCON level: {defcon!r}")
    return defcon


def _parse_bool(value: object, name: str) -> bool:
    if type(value) is not bool:
        raise LiveEdgeTelemetryError(f"{name} must be a bool")
    return value


def _coerce_track_record(raw: object) -> SleeveTrackRecord:
    if isinstance(raw, Mapping):
        _check_forbidden_keys(raw)
        extra = set(raw.keys()) - _TRACK_RECORD_FIELDS
        if extra:
            raise LiveEdgeTelemetryError(f"unexpected SleeveTrackRecord fields: {sorted(extra)}")
        try:
            return SleeveTrackRecord(**raw)
        except TypeError as exc:
            raise LiveEdgeTelemetryError(f"missing required SleeveTrackRecord field: {exc}") from None
    if isinstance(raw, SleeveTrackRecord):
        return raw
    raise LiveEdgeTelemetryError("record must be a SleeveTrackRecord or field mapping")


# --------------------------------------------------------------------------- Pure-Decimal Normal Distribution


def _pdf(x: Decimal) -> Decimal:
    if x.copy_abs() > _CDF_CLAMP:
        return _ZERO
    return (-(x * x) / _TWO).exp() / _SQRT_2PI


def _upper_tail(a: Decimal) -> Decimal:
    """Compute S(a) = 1 - Phi(a) accurately for nonnegative a without cancellation."""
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
    """Return phi(a) / S(a) for a >= 0 directly without tail underflow."""
    if a >= _SERIES_LIMIT:
        denom = a
        for k in range(_CONTINUED_FRACTION_TERMS, 0, -1):
            denom = a + k / denom
        return denom
    return _pdf(a) / _upper_tail(a)


def _log_upper_tail(a: Decimal) -> Decimal:
    """Compute ln(S(a)) for a >= 0 accurately even when S(a) is tiny."""
    if a < _SERIES_LIMIT:
        return _upper_tail(a).ln()
    denom = a
    for k in range(_CONTINUED_FRACTION_TERMS, 0, -1):
        denom = a + k / denom
    return -(a * a) / _TWO - _SQRT_2PI.ln() - denom.ln()


def _normal_isf(q: Decimal) -> Decimal:
    """Solve S(x) = 1 - Phi(x) = q for q in (0, 0.5], returning x >= 0 at 60-digit precision."""
    if q == _HALF:
        return _ZERO
    if q <= _ZERO or q > _HALF:
        raise LiveEdgeTelemetryError("upper-tail probability q must lie in (0, 0.5]")

    log_q = q.ln()
    t = (-_TWO * log_q).sqrt()
    # Abramowitz-Stegun 26.2.23 seed: accurate to ~4.5e-4 across (0, 0.5].
    num = _AS_C0 + t * (_AS_C1 + t * _AS_C2)
    den = _ONE + t * (_AS_D1 + t * (_AS_D2 + t * _AS_D3))
    x = max(_ZERO, t - num / den)

    # Safeguarded bracket for monotonic g(x) = ln(S(x)) - ln(q) (strictly decreasing).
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
        r = _inv_mills_ratio(x)  # g'(x) = -r < 0; g''(x) = r * (x - r) < 0
        newton_step = g / r
        halley_denom = _ONE + ((x - r) / _TWO) * newton_step
        if halley_denom > _HALF:
            step = newton_step / halley_denom
        else:
            step = newton_step
        candidate = x + step
        if not lo <= candidate <= hi:
            candidate = (lo + hi) / _TWO
            step = candidate - x
        x = candidate
        if step.copy_abs() <= _HALLEY_TOL * max(_ONE, x):
            break
    return x


def normal_pdf(x: Numeric) -> Decimal:
    """Exact 60-digit standard normal probability density function."""
    xv = _parse_decimal(x, "x")
    with localcontext(_CTX):
        return +_pdf(xv)


def normal_cdf(x: Numeric) -> Decimal:
    """Exact 60-digit standard normal cumulative distribution function Phi(x)."""
    xv = _parse_decimal(x, "x")
    with localcontext(_CTX):
        return +_cdf(xv)


def normal_ppf(p: Numeric) -> Decimal:
    """Exact 60-digit standard normal quantile function Phi^{-1}(p) for p in (0, 1)."""
    pv = _parse_decimal(p, "p")
    if pv <= _ZERO or pv >= _ONE:
        raise LiveEdgeTelemetryError("p must lie strictly inside (0, 1)")
    with localcontext(_CTX):
        if pv == _HALF:
            return _ZERO
        if pv > _HALF:
            return +_normal_isf(_ONE - pv)
        return +(-_normal_isf(pv))


# --------------------------------------------------------------------------- Bailey & López de Prado DSR / PSR


def expected_max_sharpe(
    num_trials: int = DEFAULT_REGISTRY_TRIALS,
    *,
    trial_sharpe_std_ann: Numeric = DEFAULT_TRIAL_SHARPE_STD_ANN,
) -> Decimal:
    """Compute annualized Expected Maximum Sharpe SR_0 across `num_trials` independent trials."""
    m = _parse_int(num_trials, "num_trials", minimum=1, maximum=10**12)
    sigma = _parse_decimal(trial_sharpe_std_ann, "trial_sharpe_std_ann", low=_ZERO, high=_D(100))
    if m <= 1 or sigma == _ZERO:
        return _ZERO
    with localcontext(_CTX):
        m_dec = _D(m)
        z1 = _normal_isf(_ONE / m_dec)
        z2 = _normal_isf(_ONE / (m_dec * _E))
        return +(sigma * ((_ONE - _EULER_GAMMA) * z1 + _EULER_GAMMA * z2))


def expected_max_sharpe_daily(
    num_trials: int = DEFAULT_REGISTRY_TRIALS,
    *,
    trial_sharpe_std_ann: Numeric = DEFAULT_TRIAL_SHARPE_STD_ANN,
    periods_per_year: int = PERIODS_PER_YEAR,
) -> Decimal:
    """Compute per-period (daily) Expected Maximum Sharpe SR_0_d across `num_trials` trials."""
    ppy = _parse_int(periods_per_year, "periods_per_year", minimum=1, maximum=1_000_000)
    sr0_ann = expected_max_sharpe(num_trials, trial_sharpe_std_ann=trial_sharpe_std_ann)
    if sr0_ann == _ZERO:
        return _ZERO
    with localcontext(_CTX):
        return +(sr0_ann / _D(ppy).sqrt())


def compute_psr_dsr(
    *,
    observed_sharpe: Numeric,
    active_days: int,
    skewness: Numeric = _ZERO,
    excess_kurtosis: Numeric = _ZERO,
    num_trials: int = DEFAULT_REGISTRY_TRIALS,
    trial_sharpe_std_ann: Numeric = DEFAULT_TRIAL_SHARPE_STD_ANN,
    periods_per_year: int = PERIODS_PER_YEAR,
) -> dict[str, Decimal]:
    """Compute exact Decimal PSR, DSR, SR_0 (annualized & daily), and variance denominator."""
    sr_ann = _parse_decimal(observed_sharpe, "observed_sharpe", low=_D(-1000), high=_D(1000))
    t_days = _parse_int(active_days, "active_days", minimum=0, maximum=100_000)
    skew = _parse_decimal(skewness, "skewness", low=_D(-100), high=_D(100))
    ex_kurt = _parse_decimal(excess_kurtosis, "excess_kurtosis", low=_D(-2), high=_D(10_000))
    m = _parse_int(num_trials, "num_trials", minimum=1, maximum=10**12)
    sigma = _parse_decimal(trial_sharpe_std_ann, "trial_sharpe_std_ann", low=_ZERO, high=_D(100))
    ppy = _parse_int(periods_per_year, "periods_per_year", minimum=1, maximum=1_000_000)

    with localcontext(_CTX):
        sqrt_ppy = _D(ppy).sqrt()
        sr_daily = sr_ann / sqrt_ppy
        sr0_ann = expected_max_sharpe(m, trial_sharpe_std_ann=sigma)
        sr0_daily = sr0_ann / sqrt_ppy
        var_denom = _ONE - skew * sr_daily + ((ex_kurt + _TWO) / _FOUR) * (sr_daily * sr_daily)

        if t_days < 2 or var_denom <= _ZERO:
            return {
                "observed_sharpe_daily": +sr_daily,
                "expected_max_sharpe_ann": +sr0_ann,
                "expected_max_sharpe_daily": +sr0_daily,
                "sharpe_variance_denom": +var_denom,
                "psr": _ZERO,
                "dsr": _ZERO,
            }

        denom = max(var_denom, _DENOM_FLOOR).sqrt()
        scale = _D(t_days - 1).sqrt()
        psr_z = (sr_daily * scale) / denom
        dsr_z = ((sr_daily - sr0_daily) * scale) / denom
        return {
            "observed_sharpe_daily": +sr_daily,
            "expected_max_sharpe_ann": +sr0_ann,
            "expected_max_sharpe_daily": +sr0_daily,
            "sharpe_variance_denom": +var_denom,
            "psr": +_cdf(psr_z),
            "dsr": +_cdf(dsr_z),
        }


# --------------------------------------------------------------------------- Sleeve evidence evaluation


def _quant_weight_down(value: Decimal) -> Decimal:
    if value <= _ZERO:
        return _ZERO
    return value.quantize(_WEIGHT_QUANT, rounding=ROUND_DOWN)


def evaluate_sleeve_evidence(
    record: SleeveTrackRecord | Mapping,
    *,
    now_ms: int,
    max_age_ms: int = DEFAULT_MAX_AGE_MS,
    min_dsr: Numeric = DEFAULT_MIN_DSR,
    max_drawdown_limit: Numeric = DEFAULT_MAX_DRAWDOWN_LIMIT,
    kelly_fraction: Numeric = DEFAULT_KELLY_FRACTION,
    max_sleeve_weight: Numeric = DEFAULT_MAX_SLEEVE_WEIGHT,
    max_probation_weight: Numeric = DEFAULT_MAX_PROBATION_WEIGHT,
    trial_sharpe_std_ann: Numeric = DEFAULT_TRIAL_SHARPE_STD_ANN,
    periods_per_year: int = PERIODS_PER_YEAR,
) -> SleeveEvaluation:
    """Evaluate one sleeve's statistical evidence, shrinkage, audit flags, and capped Kelly weight."""
    now = _parse_int(now_ms, "now_ms", minimum=0)
    age_limit = _parse_int(max_age_ms, "max_age_ms", minimum=0)
    min_dsr_d = _parse_decimal(min_dsr, "min_dsr", low=_ZERO, high=_ONE)
    max_dd_d = _parse_decimal(max_drawdown_limit, "max_drawdown_limit", low=_ZERO, high=_ONE)
    kelly_f = _parse_decimal(kelly_fraction, "kelly_fraction", high=_ONE, strictly_positive=True)
    max_sleeve_w = _parse_decimal(max_sleeve_weight, "max_sleeve_weight", low=_ZERO, high=_ONE)
    max_prob_w = _parse_decimal(
        max_probation_weight,
        "max_probation_weight",
        low=_ZERO,
        high=HARD_MAX_PROBATION_WEIGHT,
    )
    sigma_trials = _parse_decimal(trial_sharpe_std_ann, "trial_sharpe_std_ann", low=_ZERO, high=_D(100))
    ppy = _parse_int(periods_per_year, "periods_per_year", minimum=1, maximum=1_000_000)

    rec = _coerce_track_record(record)
    sleeve_id = _sanitize_sleeve_id(rec.sleeve_id)
    active_days = _parse_int(rec.active_days, "active_days", minimum=0, maximum=100_000)
    total_days = _parse_int(rec.total_days, "total_days", minimum=0, maximum=100_000)
    if active_days > total_days:
        raise LiveEdgeTelemetryError("active_days cannot exceed total_days")

    obs_sr = _parse_decimal(rec.observed_sharpe, "observed_sharpe", low=_D(-1000), high=_D(1000))
    ann_vol = _parse_decimal(rec.annualized_vol, "annualized_vol", high=_D(100), strictly_positive=True)
    skew = _parse_decimal(rec.skewness, "skewness", low=_D(-100), high=_D(100))
    ex_kurt = _parse_decimal(rec.excess_kurtosis, "excess_kurtosis", low=_D(-2), high=_D(10_000))
    max_dd = _parse_decimal(rec.max_drawdown_pct, "max_drawdown_pct", low=_ZERO, high=_ONE)
    real_slip = _parse_decimal(rec.realized_slippage_bps, "realized_slippage_bps", low=_ZERO, high=_BPS)
    model_slip = _parse_decimal(rec.model_slippage_bps, "model_slippage_bps", low=_ZERO, high=_BPS)
    fund_drag = _parse_decimal(rec.funding_drag_apr_pct, "funding_drag_apr_pct", low=_D(-10), high=_D(10))
    turnover = _parse_decimal(rec.daily_turnover, "daily_turnover", low=_ZERO, high=_D(1000))
    num_trials = _parse_int(rec.num_trials, "num_trials", minimum=1, maximum=10**12)

    if rec.timestamp_ms is None:
        raise LiveEdgeTelemetryError("timestamp_ms is required")
    ts_ms = _parse_int(rec.timestamp_ms, "timestamp_ms", minimum=0)
    if ts_ms > now:
        raise LiveEdgeTelemetryError("telemetry timestamp_ms is in the future relative to now_ms")
    age_ms = now - ts_ms
    is_stale = age_ms > age_limit

    with localcontext(_CTX):
        activity_ratio = _ZERO if total_days == 0 else _D(active_days) / _D(total_days)
        stats = compute_psr_dsr(
            observed_sharpe=obs_sr,
            active_days=active_days,
            skewness=skew,
            excess_kurtosis=ex_kurt,
            num_trials=num_trials,
            trial_sharpe_std_ann=sigma_trials,
            periods_per_year=ppy,
        )
        sr_daily = stats["observed_sharpe_daily"]
        sr0_ann = stats["expected_max_sharpe_ann"]
        sr0_daily = stats["expected_max_sharpe_daily"]
        var_denom = stats["sharpe_variance_denom"]
        psr = _ZERO if is_stale else stats["psr"]
        dsr = _ZERO if is_stale else stats["dsr"]

        # Execution-gap slippage ratio, annualized drag, and multiplicative haircut.
        excess_slip_bps = max(_ZERO, real_slip - model_slip)
        excess_slip_apr = (excess_slip_bps / _BPS) * turnover * _D(ppy)
        slippage_ratio: Decimal | None = None
        if model_slip > _ZERO:
            slippage_ratio = real_slip / model_slip
        execution_gap = real_slip > (SLIPPAGE_GAP_MULTIPLIER * model_slip)
        if not execution_gap:
            slip_haircut = _ONE
        elif model_slip > _ZERO:
            slip_haircut = min(_ONE, (SLIPPAGE_GAP_MULTIPLIER * model_slip) / real_slip)
        else:
            slip_haircut = _ONE / (_ONE + real_slip / _TEN)

        # Conservative net expected annual return: subtract positive funding drag and excess slippage.
        gross_return_apr = obs_sr * ann_vol
        net_return_apr = gross_return_apr - excess_slip_apr - max(_ZERO, fund_drag)
        net_sr_est = net_return_apr / ann_vol

        # Sample-horizon Bayesian shrinkage.
        is_short_sample = active_days < PROBATION_MIN_ACTIVE_DAYS
        shrinkage = (
            _D(active_days) / _D(PROBATION_MIN_ACTIVE_DAYS)
            if is_short_sample
            else _ONE
        )

        # Suspicious high-Sharpe short-sample audit flag ("high Sharpe is a bug until proven").
        audit_required = (
            obs_sr > SUSPICIOUS_SHARPE_THRESHOLD
            and active_days < SUSPICIOUS_SHARPE_MIN_DAYS
        )

        flags: list[str] = []
        rejections: list[str] = []

        if is_stale:
            flags.append(FLAG_STALE_TELEMETRY)
            rejections.append(FLAG_STALE_TELEMETRY)
        if active_days < 2:
            flags.append(FLAG_INSUFFICIENT_ACTIVE_DAYS)
            rejections.append(FLAG_INSUFFICIENT_ACTIVE_DAYS)
        if var_denom <= _ZERO:
            flags.append(FLAG_NON_POSITIVE_SHARPE_VARIANCE)
            rejections.append(FLAG_NON_POSITIVE_SHARPE_VARIANCE)
        if obs_sr <= _ZERO:
            flags.append(FLAG_NON_POSITIVE_SHARPE)
            rejections.append(FLAG_NON_POSITIVE_SHARPE)
        if not is_stale and active_days >= 2 and var_denom > _ZERO and dsr < min_dsr_d:
            flags.append(FLAG_DSR_BELOW_THRESHOLD)
            rejections.append(FLAG_DSR_BELOW_THRESHOLD)
        if max_dd > max_dd_d:
            flags.append(FLAG_MAX_DRAWDOWN_EXCEEDED)
            rejections.append(FLAG_MAX_DRAWDOWN_EXCEEDED)
        if net_return_apr <= _ZERO and obs_sr > _ZERO:
            flags.append(FLAG_NET_EDGE_NON_POSITIVE)
            rejections.append(FLAG_NET_EDGE_NON_POSITIVE)

        if is_short_sample:
            flags.append(FLAG_PROBATION_SHORT_SAMPLE)
        if audit_required:
            flags.append(FLAG_SUSPICIOUS_SHARPE_AUDIT_REQUIRED)
        if execution_gap:
            flags.append(FLAG_EXECUTION_GAP_WARN)

        # Kelly weights (always exact Decimal, non-negative).
        if net_return_apr > _ZERO and not is_stale:
            full_kelly = net_return_apr / (ann_vol * ann_vol)
            quarter_kelly = kelly_f * full_kelly
            dsr_shrunk_kelly = quarter_kelly * dsr * shrinkage * slip_haircut
        else:
            full_kelly = _ZERO
            quarter_kelly = _ZERO
            dsr_shrunk_kelly = _ZERO

        # Promotion status & per-sleeve allocation cap (strictly fail-closed).
        if rejections:
            status = STATUS_REJECTED_FOR_LIVE
            eligible = False
            max_allowed = _ZERO
            rec_weight = _ZERO
        elif audit_required:
            status = STATUS_PROBATION_SHORT_SAMPLE if is_short_sample else STATUS_AUDIT_REQUIRED
            eligible = False
            max_allowed = _ZERO
            rec_weight = _ZERO
        elif is_short_sample:
            status = STATUS_PROBATION_SHORT_SAMPLE
            eligible = True
            max_allowed = min(max_sleeve_w, max_prob_w)
            rec_weight = _quant_weight_down(min(dsr_shrunk_kelly, max_allowed))
        else:
            status = STATUS_CERTIFIED_LIVE
            eligible = True
            max_allowed = max_sleeve_w
            rec_weight = _quant_weight_down(min(dsr_shrunk_kelly, max_allowed))

        return SleeveEvaluation(
            sleeve_id=sleeve_id,
            status=status,
            eligible_for_live=eligible,
            audit_required=audit_required,
            is_stale=is_stale,
            active_days=active_days,
            total_days=total_days,
            activity_ratio=+activity_ratio,
            num_trials=num_trials,
            observed_sharpe=+obs_sr,
            observed_sharpe_daily=+sr_daily,
            expected_max_sharpe_ann=+sr0_ann,
            expected_max_sharpe_daily=+sr0_daily,
            sharpe_variance_denom=+var_denom,
            psr=+psr,
            dsr=+dsr,
            annualized_vol=+ann_vol,
            skewness=+skew,
            excess_kurtosis=+ex_kurt,
            max_drawdown_pct=+max_dd,
            realized_slippage_bps=+real_slip,
            model_slippage_bps=+model_slip,
            slippage_ratio=+slippage_ratio if slippage_ratio is not None else None,
            excess_slippage_apr=+excess_slip_apr,
            funding_drag_apr_pct=+fund_drag,
            daily_turnover=+turnover,
            net_expected_return_apr=+net_return_apr,
            net_sharpe_estimate=+net_sr_est,
            shrinkage_factor=+shrinkage,
            slippage_haircut_factor=+slip_haircut,
            full_kelly_weight=+full_kelly,
            quarter_kelly_weight=+quarter_kelly,
            dsr_shrunk_kelly_weight=+dsr_shrunk_kelly,
            max_allowed_weight=+max_allowed,
            recommended_weight=rec_weight,
            flags=tuple(sorted(set(flags))),
            rejection_reasons=tuple(sorted(set(rejections))),
            timestamp_ms=ts_ms,
            telemetry_age_ms=age_ms,
        )


# --------------------------------------------------------------------------- Fractional-Kelly Capped Allocator


def _parse_current_weights(current_weights: Mapping[str, Numeric] | None) -> dict[str, Decimal]:
    if current_weights is None:
        return {}
    if not isinstance(current_weights, Mapping):
        raise LiveEdgeTelemetryError("current_weights must be a mapping or None")
    _check_forbidden_keys(current_weights)
    out: dict[str, Decimal] = {}
    for raw_id, raw_w in current_weights.items():
        sid = _sanitize_sleeve_id(raw_id)
        if sid in out:
            raise LiveEdgeTelemetryError(f"duplicate sleeve_id in current_weights after masking: {sid}")
        out[sid] = _parse_decimal(raw_w, f"current_weights[{sid}]", low=_ZERO, high=_ONE)
    return out


def allocate_certified_sleeves(
    records: Iterable[SleeveTrackRecord | Mapping],
    *,
    now_ms: int,
    defcon: str = DEFCON_5_CALM,
    current_weights: Mapping[str, Numeric] | None = None,
    max_sleeve_weight: Numeric = DEFAULT_MAX_SLEEVE_WEIGHT,
    max_probation_weight: Numeric = DEFAULT_MAX_PROBATION_WEIGHT,
    max_total_weight: Numeric = DEFAULT_MAX_TOTAL_WEIGHT,
    kelly_fraction: Numeric = DEFAULT_KELLY_FRACTION,
    allow_probation: bool = True,
    min_dsr: Numeric = DEFAULT_MIN_DSR,
    max_drawdown_limit: Numeric = DEFAULT_MAX_DRAWDOWN_LIMIT,
    trial_sharpe_std_ann: Numeric = DEFAULT_TRIAL_SHARPE_STD_ANN,
    max_age_ms: int = DEFAULT_MAX_AGE_MS,
    periods_per_year: int = PERIODS_PER_YEAR,
) -> AllocationResult:
    """Allocate fractional-Kelly live capital across certified (and optional pilot) sleeves."""
    now = _parse_int(now_ms, "now_ms", minimum=0)
    defcon_level = _parse_defcon(defcon)
    allow_prob = _parse_bool(allow_probation, "allow_probation")
    max_sleeve_w = _parse_decimal(max_sleeve_weight, "max_sleeve_weight", low=_ZERO, high=_ONE)
    max_prob_w = _parse_decimal(
        max_probation_weight,
        "max_probation_weight",
        low=_ZERO,
        high=HARD_MAX_PROBATION_WEIGHT,
    )
    max_total_w = _parse_decimal(max_total_weight, "max_total_weight", low=_ZERO, high=_ONE)
    kelly_f = _parse_decimal(kelly_fraction, "kelly_fraction", high=_ONE, strictly_positive=True)
    curr_map = _parse_current_weights(current_weights)

    if isinstance(records, (str, bytes, Mapping)) or not isinstance(records, Iterable):
        raise LiveEdgeTelemetryError("records must be an iterable of SleeveTrackRecord items")

    evals_by_id: dict[str, SleeveEvaluation] = {}
    for raw in records:
        ev = evaluate_sleeve_evidence(
            raw,
            now_ms=now,
            max_age_ms=max_age_ms,
            min_dsr=min_dsr,
            max_drawdown_limit=max_drawdown_limit,
            kelly_fraction=kelly_f,
            max_sleeve_weight=max_sleeve_w,
            max_probation_weight=max_prob_w,
            trial_sharpe_std_ann=trial_sharpe_std_ann,
            periods_per_year=periods_per_year,
        )
        if ev.sleeve_id in evals_by_id:
            raise LiveEdgeTelemetryError(f"duplicate sleeve_id after masking: {ev.sleeve_id}")
        evals_by_id[ev.sleeve_id] = ev

    sorted_evals = tuple(evals_by_id[sid] for sid in sorted(evals_by_id))
    defcon_mult = DEFCON_BUDGET_MULTIPLIERS[defcon_level]
    reduce_only = defcon_level in (DEFCON_2_SEVERE, DEFCON_1_EMERGENCY)
    new_promotions_allowed = not reduce_only

    warnings: set[str] = set()
    for ev in sorted_evals:
        warnings.update(ev.flags)
    if defcon_level == DEFCON_2_SEVERE:
        warnings.add(FLAG_DEFCON_REDUCE_ONLY)
    elif defcon_level == DEFCON_1_EMERGENCY:
        warnings.add(FLAG_DEFCON_EMERGENCY_FLATTEN)

    # Detect existing live weights whose telemetry is absent (fail-closed flatten to 0).
    missing_current_ids = sorted(sid for sid, w in curr_map.items() if sid not in evals_by_id and w > _ZERO)
    if missing_current_ids:
        warnings.add(FLAG_MISSING_SLEEVE_TELEMETRY)

    with localcontext(_CTX):
        effective_max_total = _quant_weight_down(max_total_w * defcon_mult)

        prelim: dict[str, Decimal] = {}
        caps: dict[str, Decimal] = {}

        for ev in sorted_evals:
            sid = ev.sleeve_id
            curr_w = curr_map.get(sid, _ZERO)

            if defcon_level == DEFCON_1_EMERGENCY:
                prelim[sid] = _ZERO
                caps[sid] = _ZERO
                continue

            if not ev.eligible_for_live:
                prelim[sid] = _ZERO
                caps[sid] = _ZERO
                continue

            if ev.status == STATUS_PROBATION_SHORT_SAMPLE and not allow_prob:
                prelim[sid] = _ZERO
                caps[sid] = _ZERO
                continue

            if reduce_only and curr_w == _ZERO:
                warnings.add(FLAG_BLOCKED_DEFCON_NO_NEW_PROMOTION)
                prelim[sid] = _ZERO
                caps[sid] = _ZERO
                continue

            base_cap = min(max_sleeve_w, max_prob_w) if ev.status == STATUS_PROBATION_SHORT_SAMPLE else max_sleeve_w
            scaled_cap = base_cap * defcon_mult
            if reduce_only:
                scaled_cap = min(scaled_cap, curr_w)
            scaled_cap = _quant_weight_down(scaled_cap)

            scaled_target = ev.dsr_shrunk_kelly_weight * defcon_mult
            if reduce_only:
                scaled_target = min(scaled_target, curr_w)
            capped_target = min(scaled_target, scaled_cap)
            prelim[sid] = max(_ZERO, capped_target)
            caps[sid] = scaled_cap

        # Enforce total portfolio weight cap with exact Decimal conservation.
        raw_total = sum(prelim.values(), _ZERO)
        binding_total = raw_total > effective_max_total and effective_max_total > _ZERO
        if binding_total:
            scale = effective_max_total / raw_total
            scaled_map = {sid: prelim[sid] * scale for sid in prelim}
        elif effective_max_total == _ZERO:
            scaled_map = {sid: _ZERO for sid in prelim}
        else:
            scaled_map = dict(prelim)

        final_weights: dict[str, Decimal] = {}
        remainders: list[tuple[Decimal, str]] = []
        for sid in sorted(evals_by_id):
            val = min(scaled_map[sid], caps[sid])
            q = _quant_weight_down(val)
            final_weights[sid] = q
            remainders.append((val - q, sid))

        # Distribute quantization dust (<= N * 1e-6) only when portfolio cap binds,
        # without ever exceeding any sleeve cap or effective_max_total.
        if binding_total:
            allocated_now = sum(final_weights.values(), _ZERO)
            dust_ticks = int((effective_max_total - allocated_now) / _WEIGHT_QUANT)
            if dust_ticks > 0:
                remainders.sort(key=lambda item: (-item[0], item[1]))
                for _frac, sid in remainders:
                    if dust_ticks <= 0:
                        break
                    if final_weights[sid] + _WEIGHT_QUANT <= caps[sid]:
                        final_weights[sid] += _WEIGHT_QUANT
                        dust_ticks -= 1

        # Include any missing-telemetry currently held sleeves at exact 0 (fail-closed close).
        for sid in missing_current_ids:
            final_weights[sid] = _ZERO

        ordered_weights = {sid: final_weights[sid] for sid in sorted(final_weights)}
        total_allocated = sum(ordered_weights.values(), _ZERO).quantize(_WEIGHT_QUANT, rounding=ROUND_DOWN)
        cash_reserve = (_ONE - total_allocated).quantize(_WEIGHT_QUANT, rounding=ROUND_DOWN)

        # Delta weights relative to current holdings (exact Decimal).
        all_ids = sorted(set(ordered_weights) | set(curr_map))
        weight_deltas = {
            sid: ordered_weights.get(sid, _ZERO) - curr_map.get(sid, _ZERO)
            for sid in all_ids
        }

        certified = tuple(ev.sleeve_id for ev in sorted_evals if ev.status == STATUS_CERTIFIED_LIVE)
        probation = tuple(
            ev.sleeve_id for ev in sorted_evals
            if ev.status == STATUS_PROBATION_SHORT_SAMPLE and not ev.audit_required
        )
        audit_held = tuple(ev.sleeve_id for ev in sorted_evals if ev.audit_required)
        rejected = tuple(ev.sleeve_id for ev in sorted_evals if ev.status == STATUS_REJECTED_FOR_LIVE)

        return AllocationResult(
            now_ms=now,
            defcon=defcon_level,
            defcon_multiplier=defcon_mult,
            new_promotions_allowed=new_promotions_allowed,
            reduce_only=reduce_only,
            kelly_fraction=kelly_f,
            max_sleeve_weight=max_sleeve_w,
            max_probation_weight=max_prob_w,
            max_total_weight=max_total_w,
            effective_max_total_weight=effective_max_total,
            allow_probation=allow_prob,
            evaluations=sorted_evals,
            weights=ordered_weights,
            weight_deltas=weight_deltas,
            total_allocated_weight=total_allocated,
            cash_reserve_weight=cash_reserve,
            certified_sleeves=certified,
            probation_sleeves=probation,
            audit_held_sleeves=audit_held,
            rejected_sleeves=rejected,
            warnings=tuple(sorted(warnings)),
        )


# --------------------------------------------------------------------------- Canonical JSON, Snapshot & Verifier


def _json_value(value: object) -> object:
    if isinstance(value, Decimal):
        with localcontext(_JSON_CTX):
            rounded = value.quantize(_JSON_QUANTUM)
        if not rounded:
            return "0"
        text = format(rounded, "f")
        return text.rstrip("0").rstrip(".") if "." in text else text
    if isinstance(value, Mapping):
        return {str(k): _json_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    return value


def _canonical_bytes(value: object) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=True,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("ascii")


def _sha256(value: object) -> str:
    return hashlib.sha256(_canonical_bytes(value)).hexdigest()


_SNAPSHOT_FIELDS = frozenset({
    "schema",
    "paper_shadow_only",
    "live_order_capable",
    "three_plane_isolated",
    "execution_mode",
    "now_ms",
    "defcon",
    "registry_trials_default",
    "summary",
    "sleeves",
    "allocation",
    "warnings",
    "content_sha256",
})


def _build_snapshot_and_result(
    records: Iterable[SleeveTrackRecord | Mapping],
    *,
    now_ms: int,
    defcon: str = DEFCON_5_CALM,
    current_weights: Mapping[str, Numeric] | None = None,
    max_sleeve_weight: Numeric = DEFAULT_MAX_SLEEVE_WEIGHT,
    max_probation_weight: Numeric = DEFAULT_MAX_PROBATION_WEIGHT,
    max_total_weight: Numeric = DEFAULT_MAX_TOTAL_WEIGHT,
    kelly_fraction: Numeric = DEFAULT_KELLY_FRACTION,
    allow_probation: bool = True,
    min_dsr: Numeric = DEFAULT_MIN_DSR,
    max_drawdown_limit: Numeric = DEFAULT_MAX_DRAWDOWN_LIMIT,
    trial_sharpe_std_ann: Numeric = DEFAULT_TRIAL_SHARPE_STD_ANN,
    max_age_ms: int = DEFAULT_MAX_AGE_MS,
    periods_per_year: int = PERIODS_PER_YEAR,
) -> tuple[dict, AllocationResult | None]:
    now = _parse_int(now_ms, "now_ms", minimum=0)
    defcon_level = _parse_defcon(defcon)

    try:
        result = allocate_certified_sleeves(
            records,
            now_ms=now,
            defcon=defcon_level,
            current_weights=current_weights,
            max_sleeve_weight=max_sleeve_weight,
            max_probation_weight=max_probation_weight,
            max_total_weight=max_total_weight,
            kelly_fraction=kelly_fraction,
            allow_probation=allow_probation,
            min_dsr=min_dsr,
            max_drawdown_limit=max_drawdown_limit,
            trial_sharpe_std_ann=trial_sharpe_std_ann,
            max_age_ms=max_age_ms,
            periods_per_year=periods_per_year,
        )
    except LiveEdgeTelemetryError:
        defcon_mult = DEFCON_BUDGET_MULTIPLIERS[defcon_level]
        warnings = sorted({FLAG_INVALID_TELEMETRY, FLAG_MANUAL_RISK_REVIEW_REQUIRED})
        allocation_dict = {
            "now_ms": now,
            "defcon": defcon_level,
            "defcon_multiplier": defcon_mult,
            "new_promotions_allowed": False,
            "reduce_only": True,
            "kelly_fraction": DEFAULT_KELLY_FRACTION,
            "max_sleeve_weight": DEFAULT_MAX_SLEEVE_WEIGHT,
            "max_probation_weight": DEFAULT_MAX_PROBATION_WEIGHT,
            "max_total_weight": DEFAULT_MAX_TOTAL_WEIGHT,
            "effective_max_total_weight": _ZERO,
            "allow_probation": False,
            "weights": {},
            "weight_deltas": {},
            "total_allocated_weight": _ZERO,
            "cash_reserve_weight": _ONE,
            "certified_sleeves": [],
            "probation_sleeves": [],
            "audit_held_sleeves": [],
            "rejected_sleeves": [],
            "dry_run_only": True,
            "requires_owner_approval": True,
        }
        summary = {
            "telemetry_valid": False,
            "total_sleeves": 0,
            "certified_live_count": 0,
            "probation_short_sample_count": 0,
            "audit_required_count": 0,
            "rejected_count": 0,
            "stale_count": 0,
            "total_allocated_weight": _ZERO,
            "cash_reserve_weight": _ONE,
            "new_promotions_allowed": False,
        }
        payload = _json_value({
            "schema": SCHEMA,
            "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE,
            "three_plane_isolated": THREE_PLANE_ISOLATED,
            "execution_mode": EXECUTION_MODE,
            "now_ms": now,
            "defcon": defcon_level,
            "registry_trials_default": DEFAULT_REGISTRY_TRIALS,
            "summary": summary,
            "sleeves": [],
            "allocation": allocation_dict,
            "warnings": warnings,
        })
        return {**payload, "content_sha256": _sha256(payload)}, None

    sleeves_list = [asdict(ev) for ev in result.evaluations]
    allocation_dict = {
        "now_ms": result.now_ms,
        "defcon": result.defcon,
        "defcon_multiplier": result.defcon_multiplier,
        "new_promotions_allowed": result.new_promotions_allowed,
        "reduce_only": result.reduce_only,
        "kelly_fraction": result.kelly_fraction,
        "max_sleeve_weight": result.max_sleeve_weight,
        "max_probation_weight": result.max_probation_weight,
        "max_total_weight": result.max_total_weight,
        "effective_max_total_weight": result.effective_max_total_weight,
        "allow_probation": result.allow_probation,
        "weights": result.weights,
        "weight_deltas": result.weight_deltas,
        "total_allocated_weight": result.total_allocated_weight,
        "cash_reserve_weight": result.cash_reserve_weight,
        "certified_sleeves": list(result.certified_sleeves),
        "probation_sleeves": list(result.probation_sleeves),
        "audit_held_sleeves": list(result.audit_held_sleeves),
        "rejected_sleeves": list(result.rejected_sleeves),
        "dry_run_only": result.dry_run_only,
        "requires_owner_approval": result.requires_owner_approval,
    }
    summary = {
        "telemetry_valid": True,
        "total_sleeves": len(result.evaluations),
        "certified_live_count": len(result.certified_sleeves),
        "probation_short_sample_count": len(result.probation_sleeves),
        "audit_required_count": len(result.audit_held_sleeves),
        "rejected_count": len(result.rejected_sleeves),
        "stale_count": sum(1 for ev in result.evaluations if ev.is_stale),
        "total_allocated_weight": result.total_allocated_weight,
        "cash_reserve_weight": result.cash_reserve_weight,
        "new_promotions_allowed": result.new_promotions_allowed,
    }
    payload = _json_value({
        "schema": SCHEMA,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "three_plane_isolated": THREE_PLANE_ISOLATED,
        "execution_mode": EXECUTION_MODE,
        "now_ms": now,
        "defcon": defcon_level,
        "registry_trials_default": DEFAULT_REGISTRY_TRIALS,
        "summary": summary,
        "sleeves": sleeves_list,
        "allocation": allocation_dict,
        "warnings": list(result.warnings),
    })
    return {**payload, "content_sha256": _sha256(payload)}, result


def build_live_edge_snapshot(
    records: Iterable[SleeveTrackRecord | Mapping],
    *,
    now_ms: int,
    defcon: str = DEFCON_5_CALM,
    current_weights: Mapping[str, Numeric] | None = None,
    max_sleeve_weight: Numeric = DEFAULT_MAX_SLEEVE_WEIGHT,
    max_probation_weight: Numeric = DEFAULT_MAX_PROBATION_WEIGHT,
    max_total_weight: Numeric = DEFAULT_MAX_TOTAL_WEIGHT,
    kelly_fraction: Numeric = DEFAULT_KELLY_FRACTION,
    allow_probation: bool = True,
    min_dsr: Numeric = DEFAULT_MIN_DSR,
    max_drawdown_limit: Numeric = DEFAULT_MAX_DRAWDOWN_LIMIT,
    trial_sharpe_std_ann: Numeric = DEFAULT_TRIAL_SHARPE_STD_ANN,
    max_age_ms: int = DEFAULT_MAX_AGE_MS,
    periods_per_year: int = PERIODS_PER_YEAR,
) -> dict:
    """Build a canonical, tamper-evident SHA-256 sealed paper-only validator snapshot.

    Malformed/non-finite/future-dated telemetry degrades fail-closed (`telemetry_valid=False`,
    zero allocations, `INVALID_TELEMETRY`). Forbidden secret/PII keys raise
    `ThreePlaneIsolationError` outright so they never reach any output.
    """
    return _build_snapshot_and_result(
        records,
        now_ms=now_ms,
        defcon=defcon,
        current_weights=current_weights,
        max_sleeve_weight=max_sleeve_weight,
        max_probation_weight=max_probation_weight,
        max_total_weight=max_total_weight,
        kelly_fraction=kelly_fraction,
        allow_probation=allow_probation,
        min_dsr=min_dsr,
        max_drawdown_limit=max_drawdown_limit,
        trial_sharpe_std_ann=trial_sharpe_std_ann,
        max_age_ms=max_age_ms,
        periods_per_year=periods_per_year,
    )[0]


def _check_canonical_snapshot_types(value: object) -> None:
    if type(value) is dict:
        for k, v in value.items():
            if type(k) is not str:
                raise ValueError("non-string JSON key")
            _check_canonical_snapshot_types(v)
    elif type(value) is list:
        for item in value:
            _check_canonical_snapshot_types(item)
    elif type(value) is str:
        if _RAW_ADDRESS_RE.search(value) or _LONG_HEX_RE.search(value):
            raise ValueError("unmasked hex address or key material in snapshot")
    elif value is not None and type(value) not in (bool, int):
        raise ValueError("noncanonical JSON type in snapshot")


def verify_live_edge_snapshot(snapshot: object) -> bool:
    """Verify schema, Lane A safety flags, address masking, and constant-time SHA-256 seal."""
    if not isinstance(snapshot, Mapping) or snapshot.keys() != _SNAPSHOT_FIELDS:
        return False
    if (
        snapshot["schema"] != SCHEMA
        or snapshot["paper_shadow_only"] is not True
        or snapshot["live_order_capable"] is not False
        or snapshot["three_plane_isolated"] is not True
        or snapshot["execution_mode"] != EXECUTION_MODE
        or type(snapshot["now_ms"]) is not int
        or not isinstance(snapshot["defcon"], str)
        or snapshot["defcon"] not in DEFCON_BUDGET_MULTIPLIERS
        or type(snapshot["registry_trials_default"]) is not int
        or snapshot["registry_trials_default"] != DEFAULT_REGISTRY_TRIALS
        or type(snapshot["summary"]) is not dict
        or type(snapshot["allocation"]) is not dict
        or type(snapshot["sleeves"]) is not list
        or type(snapshot["warnings"]) is not list
    ):
        return False

    alloc = snapshot["allocation"]
    if alloc.get("dry_run_only") is not True or alloc.get("requires_owner_approval") is not True:
        return False
    for sleeve in snapshot["sleeves"]:
        if (
            type(sleeve) is not dict
            or sleeve.get("dry_run_only") is not True
            or sleeve.get("requires_owner_approval") is not True
        ):
            return False

    claimed = snapshot["content_sha256"]
    if not isinstance(claimed, str) or _SHA256_RE.fullmatch(claimed) is None:
        return False

    payload = dict(snapshot)
    del payload["content_sha256"]
    try:
        _check_forbidden_keys(payload)
        _check_canonical_snapshot_types(payload)
        canonical = _canonical_bytes(payload)
    except (ValueError, TypeError, RecursionError):
        return False

    text = canonical.decode("ascii")
    if _RAW_ADDRESS_RE.search(text) or _LONG_HEX_RE.search(text):
        return False
    computed = hashlib.sha256(canonical).hexdigest()
    return hmac.compare_digest(claimed, computed)


# --------------------------------------------------------------------------- Causal Replay Proof


_FRAME_ALLOWED_KEYS = frozenset({"now_ms", "records", "defcon", "current_weights"})


def live_edge_digest_series(
    frames: Iterable[Mapping],
    *,
    defcon: str = DEFCON_5_CALM,
    max_sleeve_weight: Numeric = DEFAULT_MAX_SLEEVE_WEIGHT,
    max_probation_weight: Numeric = DEFAULT_MAX_PROBATION_WEIGHT,
    max_total_weight: Numeric = DEFAULT_MAX_TOTAL_WEIGHT,
    kelly_fraction: Numeric = DEFAULT_KELLY_FRACTION,
    allow_probation: bool = True,
    min_dsr: Numeric = DEFAULT_MIN_DSR,
    max_drawdown_limit: Numeric = DEFAULT_MAX_DRAWDOWN_LIMIT,
    trial_sharpe_std_ann: Numeric = DEFAULT_TRIAL_SHARPE_STD_ANN,
    max_age_ms: int = DEFAULT_MAX_AGE_MS,
    periods_per_year: int = PERIODS_PER_YEAR,
) -> list[int]:
    """Emit one chained 256-bit integer digest per arriving frame for `prove_causality`.

    Each frame is ``{"now_ms": int, "records": [...], "defcon"?: str, "current_weights"?: {...}}``.
    Every digest depends strictly on frames observed up to that point (prior chained digest
    plus causal prior allocated weights when `current_weights` is omitted). Malformed,
    non-advancing, or invalid frames emit a fixed sentinel digest without mutating chain state
    so future counterfactual perturbations in `prove_causality` cannot crash or alter prefixes.
    """
    default_defcon = _parse_defcon(defcon)
    unavailable = int(_sha256({"schema": SCHEMA, "warnings": ["INVALID_REPLAY_FRAME"]}), 16)

    digests: list[int] = []
    last_now = -1
    chain = "0" * 64
    prev_weights: dict[str, Decimal] = {}

    for frame in frames:
        _check_forbidden_keys(frame)
        try:
            if not isinstance(frame, Mapping) or not {"now_ms", "records"} <= frame.keys() <= _FRAME_ALLOWED_KEYS:
                raise LiveEdgeTelemetryError("invalid replay frame structure")
            now = _parse_int(frame["now_ms"], "now_ms", minimum=last_now + 1)
            frame_defcon = _parse_defcon(frame.get("defcon", default_defcon))
            frame_curr = frame.get("current_weights", prev_weights)
            snapshot, result = _build_snapshot_and_result(
                frame["records"],
                now_ms=now,
                defcon=frame_defcon,
                current_weights=frame_curr,
                max_sleeve_weight=max_sleeve_weight,
                max_probation_weight=max_probation_weight,
                max_total_weight=max_total_weight,
                kelly_fraction=kelly_fraction,
                allow_probation=allow_probation,
                min_dsr=min_dsr,
                max_drawdown_limit=max_drawdown_limit,
                trial_sharpe_std_ann=trial_sharpe_std_ann,
                max_age_ms=max_age_ms,
                periods_per_year=periods_per_year,
            )
            if result is None:
                raise LiveEdgeTelemetryError("invalid frame telemetry")
        except LiveEdgeTelemetryError:
            digests.append(unavailable)
            continue

        chain = _sha256({
            "content_sha256": snapshot["content_sha256"],
            "previous_digest": chain,
            "now_ms": now,
        })
        digests.append(int(chain, 16))
        last_now = now
        prev_weights = dict(result.weights)

    return digests


# --------------------------------------------------------------------------- Offline Sample & Atomic CLI


def build_offline_sample_snapshot(*, now_ms: int = 1_767_355_200_000) -> dict:
    """Build a deterministic offline sample reflecting Track 2 Forensics sleeve regimes."""
    now = _parse_int(now_ms, "now_ms", minimum=0)
    seen = now - 60_000
    records = [
        # Certified long-history live sleeve with clean execution.
        SleeveTrackRecord(
            sleeve_id="hl_core_carry",
            active_days=180,
            total_days=190,
            observed_sharpe=_D("3.60"),
            annualized_vol=_D("0.14"),
            skewness=_D("-0.15"),
            excess_kurtosis=_D("1.20"),
            max_drawdown_pct=_D("0.045"),
            realized_slippage_bps=_D("2.2"),
            model_slippage_bps=_D("2.0"),
            funding_drag_apr_pct=_D("0.00"),
            daily_turnover=_D("0.18"),
            num_trials=DEFAULT_REGISTRY_TRIALS,
            timestamp_ms=seen,
        ),
        # Certified sleeve experiencing realized slippage > 1.5x model -> EXECUTION_GAP_WARN haircut.
        SleeveTrackRecord(
            sleeve_id="trend_vt_exec",
            active_days=120,
            total_days=140,
            observed_sharpe=_D("3.40"),
            annualized_vol=_D("0.16"),
            skewness=_D("0.10"),
            excess_kurtosis=_D("0.80"),
            max_drawdown_pct=_D("0.068"),
            realized_slippage_bps=_D("6.0"),
            model_slippage_bps=_D("2.0"),
            funding_drag_apr_pct=_D("0.01"),
            daily_turnover=_D("0.35"),
            num_trials=DEFAULT_REGISTRY_TRIALS,
            timestamp_ms=seen,
        ),
        # Legitimate short-sample pilot sleeve (< 28 active days, Sharpe <= 4.0) -> shrunk & capped <= 0.05.
        SleeveTrackRecord(
            sleeve_id="basis_pilot_short",
            active_days=14,
            total_days=16,
            observed_sharpe=_D("3.50"),
            annualized_vol=_D("0.12"),
            skewness=_D("0.00"),
            excess_kurtosis=_D("0.50"),
            max_drawdown_pct=_D("0.025"),
            realized_slippage_bps=_D("2.5"),
            model_slippage_bps=_D("2.0"),
            funding_drag_apr_pct=_D("0.00"),
            daily_turnover=_D("0.12"),
            num_trials=DEFAULT_REGISTRY_TRIALS,
            timestamp_ms=seen,
        ),
        # Track 2 Forensics short-sample high-Sharpe sleeve -> SUSPICIOUS_SHARPE_AUDIT_REQUIRED (held at 0).
        SleeveTrackRecord(
            sleeve_id="short_burst_5x",
            active_days=11,
            total_days=14,
            observed_sharpe=_D("5.80"),
            annualized_vol=_D("0.18"),
            skewness=_D("0.40"),
            excess_kurtosis=_D("2.50"),
            max_drawdown_pct=_D("0.030"),
            realized_slippage_bps=_D("2.5"),
            model_slippage_bps=_D("2.0"),
            funding_drag_apr_pct=_D("0.00"),
            daily_turnover=_D("0.50"),
            num_trials=DEFAULT_REGISTRY_TRIALS,
            timestamp_ms=seen,
        ),
        # Negative-Sharpe Track 2 Forensics sleeves -> REJECTED_FOR_LIVE (weight 0).
        SleeveTrackRecord(
            sleeve_id="ml",
            active_days=95,
            total_days=110,
            observed_sharpe=_D("-0.65"),
            annualized_vol=_D("0.19"),
            skewness=_D("-0.50"),
            excess_kurtosis=_D("3.10"),
            max_drawdown_pct=_D("0.085"),
            realized_slippage_bps=_D("4.0"),
            model_slippage_bps=_D("3.0"),
            funding_drag_apr_pct=_D("0.015"),
            daily_turnover=_D("0.40"),
            num_trials=DEFAULT_REGISTRY_TRIALS,
            timestamp_ms=seen,
        ),
        SleeveTrackRecord(
            sleeve_id="macro",
            active_days=110,
            total_days=120,
            observed_sharpe=_D("-0.30"),
            annualized_vol=_D("0.11"),
            skewness=_D("-0.20"),
            excess_kurtosis=_D("1.40"),
            max_drawdown_pct=_D("0.060"),
            realized_slippage_bps=_D("2.0"),
            model_slippage_bps=_D("2.0"),
            funding_drag_apr_pct=_D("0.005"),
            daily_turnover=_D("0.10"),
            num_trials=DEFAULT_REGISTRY_TRIALS,
            timestamp_ms=seen,
        ),
        SleeveTrackRecord(
            sleeve_id="superatr_breadth",
            active_days=75,
            total_days=90,
            observed_sharpe=_D("-1.10"),
            annualized_vol=_D("0.22"),
            skewness=_D("-0.80"),
            excess_kurtosis=_D("4.00"),
            max_drawdown_pct=_D("0.135"),
            realized_slippage_bps=_D("5.5"),
            model_slippage_bps=_D("2.5"),
            funding_drag_apr_pct=_D("0.02"),
            daily_turnover=_D("0.60"),
            num_trials=DEFAULT_REGISTRY_TRIALS,
            timestamp_ms=seen,
        ),
    ]
    return build_live_edge_snapshot(records, now_ms=now)


def write_snapshot_atomic(path: Path | str, snapshot: Mapping) -> Path:
    """Atomically write a verified snapshot via temp file + fsync + os.replace."""
    if not verify_live_edge_snapshot(snapshot):
        raise ValueError("refusing to write unverified live edge validator snapshot")
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    content = _canonical_bytes(snapshot) + b"\n"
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
            handle.write(content)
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
        description="Write a deterministic offline Live Edge Validator sample snapshot."
    )
    parser.add_argument("--offline-sample", action="store_true", required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    snapshot = build_offline_sample_snapshot()
    write_snapshot_atomic(args.out, snapshot)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
