"""Paper-only Online Bayesian Changepoint Detection (BOCPD) + Adaptive Conformal Sizing Engine.

Pure, deterministic, strictly causal, zero-network institutional regime-shift and
distribution-free uncertainty sizing engine (Wave 31-A, Pure Lane A, schema
`apex.bocpd_conformal.v1`).

Guarantees & invariants:
- `PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`, `EXECUTION_MODE = "PAPER_SHADOW_ONLY"`.
- Zero `apex.live.*` imports, zero network/socket/HTTP calls, zero wallet/key references.
- Exact Adams & MacKay (2007) online Bayesian changepoint detection:
    1. `BOCPDDetector`: Conjugate Normal-Inverse-Gamma (NIG) -> exact Student-t predictive
       distribution for continuous return / volatility / spread / box-rate telemetry streams.
    2. `PoissonBOCPD`: Conjugate Gamma-Poisson -> exact Negative-Binomial predictive
       distribution for discrete event-intensity streams (O2 liquidation cascades, G2
       on-chain unlock/burst events, funding flips, whale exits).
    - Supports constant and logistic hazard functions, log-sum-exp numerical stability,
      and bounded run-length truncation (`max_run_length`) with exact tail-mass preservation
      so the run-length posterior sums strictly to `1.0`.
- Exact Gibbs & Candes (2021) Adaptive Conformal Inference (`AdaptiveConformalSizer`):
    - Online miscoverage update `alpha_{t+1} = alpha_t + gamma * (alpha - err_t)` with
      exact finite-sample empirical nonconformity quantiles, producing distribution-free
      prediction intervals `[L_t, U_t]`, `conformal_uncertainty_ratio`, and
      `recommended_size_multiplier` in `[Decimal("0.15"), Decimal("1.00")]`.
    - Risk reductions, `HALT`, and `FLATTEN` are NEVER blocked or scaled down.
- Multi-Stream Joint Early-Warning Fusion (`MultiStreamRegimeSentinel`):
    - Runs synchronized BOCPD + Conformal tracks across 5 APEX telemetry streams
      (`btc_return`, `funding_dispersion`, `box_rate_stress_r2`, `onchain_velocity_g2`,
      `liq_intensity_o2`) and emits a Joint Early-Warning Index plus per-sleeve sizing
      and stop-width guidance (`carry_sameday`, `weekend_fade`, `vol_premium`,
      `roc_reset`, `master_fund`).
- Viewer-safe canonical JSON snapshot (`build_bocpd_conformal_snapshot`) stamped with
  `snapshot_sha256` (constant-time `hmac.compare_digest` verification) ready for
  `apex/intel_aggregator.py` and Control Center `v21.12.0`.
- Causal lookahead-shuffling proof (`verify_bocpd_prefix_causality`) proving strict
  `prefix_sha256` invariance under arbitrary future suffix mutation/shuffling.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import math
import os
import random
import re
import tempfile
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Context, Decimal, InvalidOperation, ROUND_HALF_EVEN, localcontext
from pathlib import Path
from typing import Any

# --------------------------------------------------------------------------- lane & safety markers

PAPER_SHADOW_ONLY: bool = True
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
LIVE_ORDER_CAPABLE: bool = False
live_order_capable: bool = False
SCHEMA: str = "apex.bocpd_conformal.v1"

MAX_NOW_MS: int = 253_402_300_799_999  # 9999-12-31T23:59:59.999Z
SAMPLE_NOW_MS: int = 1_795_910_400_000  # 2026-11-29T00:00:00Z (fixed offline fixture clock)
DEFAULT_MAX_AGE_MS: int = 3_600_000  # 1 hour

_CALC_CONTEXT = Context(prec=50)
_ZERO = Decimal("0")
_ONE = Decimal("1")
_TWO = Decimal("2")
_Q4 = Decimal("0.0001")
_Q6 = Decimal("0.000001")
_Q8 = Decimal("0.00000001")
_Q12 = Decimal("0.000000000001")

_MAX_ABS_OBSERVATION = Decimal("1e12")
_MAX_POISSON_COUNT = 1_000_000_000
_MAX_STR_LEN = 64
_PROB_EPS = 1e-12
_HAZARD_MIN_F = 1e-9
_HAZARD_MAX_F = 1.0 - 1e-9

# --------------------------------------------------------------------------- regime states, streams & sleeves

STATE_STABLE = "STABLE"
STATE_TRANSITION_WATCH = "TRANSITION_WATCH"
STATE_CHANGEPOINT_TRIGGER = "CHANGEPOINT_TRIGGER"
STATE_POST_SHOCK_STABILIZING = "POST_SHOCK_STABILIZING"
STATE_UNDETERMINED = "UNDETERMINED"

REGIME_STATES: tuple[str, ...] = (
    STATE_STABLE,
    STATE_TRANSITION_WATCH,
    STATE_CHANGEPOINT_TRIGGER,
    STATE_POST_SHOCK_STABILIZING,
)

ALL_SNAPSHOT_STATES: tuple[str, ...] = (*REGIME_STATES, STATE_UNDETERMINED)

APEX_STREAMS: tuple[str, ...] = (
    "btc_return",
    "funding_dispersion",
    "box_rate_stress_r2",
    "onchain_velocity_g2",
    "liq_intensity_o2",
)
CONTINUOUS_STREAMS: tuple[str, ...] = (
    "btc_return",
    "funding_dispersion",
    "box_rate_stress_r2",
)
COUNT_STREAMS: tuple[str, ...] = (
    "onchain_velocity_g2",
    "liq_intensity_o2",
)

APEX_SLEEVES: tuple[str, ...] = (
    "carry_sameday",
    "weekend_fade",
    "vol_premium",
    "roc_reset",
    "master_fund",
)

MIN_SIZE_MULTIPLIER = Decimal("0.15")
MAX_SIZE_MULTIPLIER = Decimal("1.00")
MIN_STOP_WIDTH_MULTIPLIER = Decimal("1.00")
MAX_STOP_WIDTH_MULTIPLIER = Decimal("2.50")

STREAM_FUSION_WEIGHTS: dict[str, Decimal] = {
    "btc_return": Decimal("0.25"),
    "funding_dispersion": Decimal("0.20"),
    "box_rate_stress_r2": Decimal("0.20"),
    "onchain_velocity_g2": Decimal("0.15"),
    "liq_intensity_o2": Decimal("0.20"),
}

SLEEVE_STREAM_WEIGHTS: dict[str, dict[str, Decimal]] = {
    "carry_sameday": {
        "btc_return": Decimal("0.10"),
        "funding_dispersion": Decimal("0.35"),
        "box_rate_stress_r2": Decimal("0.25"),
        "onchain_velocity_g2": Decimal("0.10"),
        "liq_intensity_o2": Decimal("0.20"),
    },
    "weekend_fade": {
        "btc_return": Decimal("0.25"),
        "funding_dispersion": Decimal("0.15"),
        "box_rate_stress_r2": Decimal("0.10"),
        "onchain_velocity_g2": Decimal("0.15"),
        "liq_intensity_o2": Decimal("0.35"),
    },
    "vol_premium": {
        "btc_return": Decimal("0.35"),
        "funding_dispersion": Decimal("0.10"),
        "box_rate_stress_r2": Decimal("0.25"),
        "onchain_velocity_g2": Decimal("0.10"),
        "liq_intensity_o2": Decimal("0.20"),
    },
    "roc_reset": {
        "btc_return": Decimal("0.35"),
        "funding_dispersion": Decimal("0.10"),
        "box_rate_stress_r2": Decimal("0.20"),
        "onchain_velocity_g2": Decimal("0.20"),
        "liq_intensity_o2": Decimal("0.15"),
    },
    "master_fund": {
        "btc_return": Decimal("0.25"),
        "funding_dispersion": Decimal("0.20"),
        "box_rate_stress_r2": Decimal("0.20"),
        "onchain_velocity_g2": Decimal("0.15"),
        "liq_intensity_o2": Decimal("0.20"),
    },
}

_RISK_REDUCTION_ACTIONS = frozenset({
    "HALT",
    "FLATTEN",
    "EMERGENCY_CLOSE",
    "CLOSE",
    "REDUCE",
    "DELEVER",
    "CUT",
})

# Viewer-safety & secret-hygiene regexes (strictly aligned with apex/intel_aggregator.py)
_HASH64_RE = re.compile(r"^[0-9a-f]{64}$")
_HEX_ADDRESS_RE = re.compile(r"(?<![0-9A-Za-z])0[xX][0-9a-fA-F]{40}(?![0-9A-Za-z])")
_LONG_HEX_RE = re.compile(r"0[xX][0-9a-fA-F]{41,}")
_URL_RE = re.compile(
    r"(?i)[a-z][a-z0-9+.-]*://|\bwss?:|\bhttps?:|\bwww\.|"
    r"\b[a-z0-9-]+\.(?:com|io|net|org|xyz|dev|app|cloud|so|network|rpcpool)\b"
)
_SECRET_VAL_RE = re.compile(
    r"(?i)(?:sk-(?:proj-|ant-|live-|test-)?[a-z0-9_-]{12,}|gh[pousr]_[a-z0-9]{12,}|"
    r"AKIA[0-9A-Z]{16}|Bearer\s+[A-Za-z0-9._~+/=-]{12,}|BEGIN [A-Z0-9 ]*PRIVATE KEY)"
)
_FORBIDDEN_KEY_TOKENS = frozenset({
    "apikey", "apisecret", "secretkey", "privatekey", "privkey", "signingkey", "walletkey",
    "mevkey", "secret", "secrets", "password", "passphrase", "seed", "seedphrase", "mnemonic",
    "token", "credentials", "accesstoken", "refreshtoken", "bearertoken", "authorization",
    "sessiontoken", "customerfunds", "clientfunds", "mainnetarmed", "wallet", "address",
    "pubkey", "keypair", "endpoint", "hostname", "url", "cloid", "clientorder",
})


def _verify_static_tables() -> None:
    if tuple(STREAM_FUSION_WEIGHTS) != APEX_STREAMS or sum(STREAM_FUSION_WEIGHTS.values(), _ZERO) != _ONE:
        raise RuntimeError("STREAM_FUSION_WEIGHTS must form an exact simplex over APEX_STREAMS")
    if tuple(SLEEVE_STREAM_WEIGHTS) != APEX_SLEEVES:
        raise RuntimeError("SLEEVE_STREAM_WEIGHTS keys must match APEX_SLEEVES")
    for sleeve, table in SLEEVE_STREAM_WEIGHTS.items():
        if tuple(table) != APEX_STREAMS or sum(table.values(), _ZERO) != _ONE or min(table.values()) < _ZERO:
            raise RuntimeError(f"sleeve weight table for {sleeve} must form an exact simplex over APEX_STREAMS")


_verify_static_tables()


# --------------------------------------------------------------------------- errors & strict validation

class BOCPDInputError(ValueError):
    """Fail-closed validation rejection with a stable machine-readable reason."""

    def __init__(self, reason: str, field_name: str | None = None, detail: str | None = None):
        msg = reason if field_name is None else f"{field_name}: {reason}"
        if detail:
            msg = f"{msg} ({detail})"
        super().__init__(msg)
        self.reason = reason
        self.field = field_name
        self.detail = detail


class BOCPDNumericalError(ArithmeticError):
    """Fail-closed numerical stability rejection."""


def _unwrap_scalar(value: object) -> object:
    """Safely unwrap optional numpy-like scalar objects without importing numpy."""
    if isinstance(value, (bool, int, float, Decimal, str)) or value is None:
        return value
    item_fn = getattr(value, "item", None)
    if callable(item_fn) and getattr(value, "ndim", None) == 0:
        return item_fn()
    return value


def _parse_decimal(
    value: object,
    field_name: str,
    *,
    positive: bool = False,
    nonnegative: bool = False,
    max_abs: Decimal = _MAX_ABS_OBSERVATION,
) -> Decimal:
    raw = _unwrap_scalar(value)
    if isinstance(raw, bool) or raw is None:
        raise BOCPDInputError("invalid_number", field_name)
    if isinstance(raw, Decimal):
        num = raw
    elif isinstance(raw, int):
        num = Decimal(raw)
    elif isinstance(raw, float):
        if not math.isfinite(raw):
            raise BOCPDInputError("non_finite_number", field_name)
        num = Decimal(str(raw))
    elif isinstance(raw, str):
        stripped = raw.strip()
        if not stripped or len(stripped) > _MAX_STR_LEN:
            raise BOCPDInputError("invalid_number", field_name)
        try:
            num = Decimal(stripped)
        except (InvalidOperation, ValueError) as exc:
            raise BOCPDInputError("invalid_number", field_name) from exc
    else:
        raise BOCPDInputError("invalid_number", field_name)

    if not num.is_finite():
        raise BOCPDInputError("non_finite_number", field_name)
    if abs(num) > max_abs:
        raise BOCPDInputError("implausible_magnitude", field_name)
    if positive and num <= _ZERO:
        raise BOCPDInputError("must_be_positive", field_name)
    if nonnegative and num < _ZERO:
        raise BOCPDInputError("must_be_nonnegative", field_name)
    return num


def _parse_int(value: object, field_name: str, *, minimum: int = 0, maximum: int | None = None) -> int:
    raw = _unwrap_scalar(value)
    if isinstance(raw, bool) or raw is None:
        raise BOCPDInputError("invalid_integer", field_name)
    if isinstance(raw, int):
        n = raw
    elif isinstance(raw, Decimal):
        if not raw.is_finite() or raw != raw.to_integral_value():
            raise BOCPDInputError("non_integer_count", field_name)
        n = int(raw)
    elif isinstance(raw, float):
        if not math.isfinite(raw) or not raw.is_integer():
            raise BOCPDInputError("non_integer_count", field_name)
        n = int(raw)
    elif isinstance(raw, str):
        stripped = raw.strip()
        if not stripped or len(stripped) > _MAX_STR_LEN:
            raise BOCPDInputError("invalid_integer", field_name)
        try:
            dec = Decimal(stripped)
        except (InvalidOperation, ValueError) as exc:
            raise BOCPDInputError("invalid_integer", field_name) from exc
        if not dec.is_finite() or dec != dec.to_integral_value():
            raise BOCPDInputError("non_integer_count", field_name)
        n = int(dec)
    else:
        raise BOCPDInputError("invalid_integer", field_name)

    if n < minimum:
        raise BOCPDInputError("below_minimum", field_name, f"min={minimum}")
    if maximum is not None and n > maximum:
        raise BOCPDInputError("above_maximum", field_name, f"max={maximum}")
    return n


def _check_ts_ms(value: object, field_name: str) -> int:
    return _parse_int(value, field_name, minimum=0, maximum=MAX_NOW_MS)


def _q(val: Decimal, quantum: Decimal = _Q6) -> Decimal:
    with localcontext(_CALC_CONTEXT):
        out = val.quantize(quantum, rounding=ROUND_HALF_EVEN)
        return _ZERO.quantize(quantum) if out == _ZERO else out


def _fmt(val: Decimal, quantum: Decimal = _Q6) -> str:
    return format(_q(val, quantum), "f")


def _dec_from_float(val: float, field_name: str = "metric") -> Decimal:
    if not math.isfinite(val):
        raise BOCPDNumericalError(f"non-finite intermediate value for {field_name}")
    return Decimal(str(val))


def _clip_dec(val: Decimal, lo: Decimal, hi: Decimal) -> Decimal:
    if val < lo:
        return lo
    if val > hi:
        return hi
    return val


def _logsumexp(values: Sequence[float]) -> float:
    if not values:
        raise BOCPDNumericalError("empty logsumexp")
    m = max(values)
    if not math.isfinite(m):
        raise BOCPDNumericalError("non-finite logsumexp maximum")
    total = math.fsum(math.exp(v - m) for v in values)
    if total <= 0.0 or not math.isfinite(total):
        raise BOCPDNumericalError("non-finite logsumexp sum")
    return m + math.log(total)


def _logaddexp(a: float, b: float) -> float:
    if a == -math.inf:
        return b
    if b == -math.inf:
        return a
    if a >= b:
        return a + math.log1p(math.exp(b - a))
    return b + math.log1p(math.exp(a - b))


def _sigmoid(z: float) -> float:
    if z >= 0.0:
        ez = math.exp(-z)
        return 1.0 / (1.0 + ez)
    ez = math.exp(z)
    return ez / (1.0 + ez)


def _exact_decimal_simplex(probs: Sequence[float], quantum: Decimal = _Q12) -> tuple[Decimal, ...]:
    """Convert normalized float probabilities into exact Decimals summing strictly to Decimal('1')."""
    if not probs:
        raise BOCPDNumericalError("empty posterior")
    with localcontext(_CALC_CONTEXT):
        decs = [max(_ZERO, _dec_from_float(p, "posterior")).quantize(quantum, rounding=ROUND_HALF_EVEN) for p in probs]
        residual = _ONE - sum(decs, _ZERO)
        if residual != _ZERO:
            # Absorb rounding residual into the largest-mass bucket (never creating negative probabilities).
            idx = max(range(len(decs)), key=lambda i: decs[i])
            adjusted = decs[idx] + residual
            if adjusted < _ZERO:
                raise BOCPDNumericalError("posterior normalization residual exceeded largest bucket")
            decs[idx] = adjusted.quantize(quantum, rounding=ROUND_HALF_EVEN)
        return tuple(decs)


# --------------------------------------------------------------------------- canonical JSON & digest

def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def _digest(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- hazard function

@dataclass(frozen=True)
class HazardConfig:
    """Hazard function H(r) in (0, 1) for Adams & MacKay (2007) BOCPD."""

    kind: str = "constant"  # "constant" or "logistic"
    hazard_lambda: Decimal = Decimal("80")
    h_min: Decimal = Decimal("0.005")
    h_max: Decimal = Decimal("0.15")
    steepness: Decimal = Decimal("0.08")
    midpoint: Decimal = Decimal("40")

    def __post_init__(self) -> None:
        if not isinstance(self.kind, str) or self.kind not in ("constant", "logistic"):
            raise BOCPDInputError("invalid_hazard_kind", "kind")
        lam = _parse_decimal(self.hazard_lambda, "hazard_lambda", positive=True)
        if self.kind == "constant" and lam <= _ONE:
            raise BOCPDInputError("hazard_lambda_must_exceed_one", "hazard_lambda")
        h_min = _parse_decimal(self.h_min, "h_min", positive=True)
        h_max = _parse_decimal(self.h_max, "h_max", positive=True)
        if h_min >= _ONE or h_max >= _ONE or h_min > h_max:
            raise BOCPDInputError("invalid_logistic_hazard_bounds", "h_min/h_max")
        steep = _parse_decimal(self.steepness, "steepness")
        mid = _parse_decimal(self.midpoint, "midpoint", nonnegative=True)
        object.__setattr__(self, "hazard_lambda", lam)
        object.__setattr__(self, "h_min", h_min)
        object.__setattr__(self, "h_max", h_max)
        object.__setattr__(self, "steepness", steep)
        object.__setattr__(self, "midpoint", mid)

    def evaluate(self, run_length: int) -> float:
        r = _parse_int(run_length, "run_length", minimum=0)
        if self.kind == "constant":
            h = 1.0 / float(self.hazard_lambda)
        else:
            z = float(self.steepness) * (float(r) - float(self.midpoint))
            h = float(self.h_min) + (float(self.h_max) - float(self.h_min)) * _sigmoid(z)
        return min(max(h, _HAZARD_MIN_F), _HAZARD_MAX_F)


# --------------------------------------------------------------------------- shared BOCPD update record

@dataclass(frozen=True)
class BOCPDUpdate:
    """Single causal step output from `BOCPDDetector` or `PoissonBOCPD`."""

    t: int
    observation: Decimal
    run_length_map: int
    expected_run_length: Decimal
    changepoint_prob: Decimal
    short_run_mass_raw: Decimal
    tail_mass: Decimal
    posterior_sum: Decimal
    log_evidence: Decimal
    predictive_mean: Decimal
    predictive_std: Decimal
    predictive_z: Decimal
    regime_shock_score: Decimal
    regime_state: str
    bars_since_trigger: int | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "t": self.t,
            "observation": _fmt(self.observation, _Q8),
            "run_length_map": self.run_length_map,
            "expected_run_length": _fmt(self.expected_run_length, _Q4),
            "changepoint_prob": _fmt(self.changepoint_prob, _Q6),
            "short_run_mass_raw": _fmt(self.short_run_mass_raw, _Q6),
            "tail_mass": _fmt(self.tail_mass, _Q6),
            "posterior_sum": _fmt(self.posterior_sum, _Q12),
            "log_evidence": _fmt(self.log_evidence, _Q6),
            "predictive_mean": _fmt(self.predictive_mean, _Q8),
            "predictive_std": _fmt(self.predictive_std, _Q8),
            "predictive_z": _fmt(self.predictive_z, _Q4),
            "regime_shock_score": _fmt(self.regime_shock_score, _Q6),
            "regime_state": self.regime_state,
            "bars_since_trigger": self.bars_since_trigger,
        }


def _classify_bocpd_state(
    cp_prob: Decimal,
    shock_score: Decimal,
    *,
    watch_threshold: Decimal,
    trigger_threshold: Decimal,
    shock_watch_threshold: Decimal,
    shock_trigger_threshold: Decimal,
    stabilization_bars: int,
    last_trigger_step: int | None,
    current_step: int,
) -> tuple[str, int | None, int | None]:
    """Deterministic 4-state regime FSM for BOCPD."""
    if cp_prob >= trigger_threshold or shock_score >= shock_trigger_threshold:
        return STATE_CHANGEPOINT_TRIGGER, current_step, 0
    if last_trigger_step is not None:
        since = current_step - last_trigger_step
        if 0 < since <= stabilization_bars:
            return STATE_POST_SHOCK_STABILIZING, last_trigger_step, since
    else:
        since = None
    if cp_prob >= watch_threshold or shock_score >= shock_watch_threshold:
        return STATE_TRANSITION_WATCH, last_trigger_step, since
    return STATE_STABLE, last_trigger_step, since


def _compute_shock_score(
    cp_prob: float,
    expected_rl: float,
    prev_expected_rl: float | None,
    pred_z: float,
) -> Decimal:
    """Bounded [0, 1] shock score fusing short-run mass, run-length collapse, and predictive tail surprise."""
    if prev_expected_rl is None:
        collapse = 0.0
    else:
        denom = max(prev_expected_rl + 1.0, 1.0)
        collapse = min(max(1.0 - (expected_rl / denom), 0.0), 1.0)
    z_capped = min(pred_z, 30.0)
    surprise = 1.0 - math.exp(-(z_capped * z_capped) / 8.0)
    raw = 0.60 * cp_prob + 0.25 * collapse + 0.15 * surprise
    return _q(_clip_dec(_dec_from_float(raw, "regime_shock_score"), _ZERO, _ONE), _Q6)


# --------------------------------------------------------------------------- 1A. Normal-Inverse-Gamma BOCPD

@dataclass(frozen=True)
class BOCPDConfig:
    """Hyperparameters for conjugate Normal-Inverse-Gamma (Student-t predictive) BOCPD."""

    mu0: Decimal = Decimal("0")
    kappa0: Decimal = Decimal("0.25")
    alpha0: Decimal = Decimal("1.5")
    beta0: Decimal = Decimal("1.5")
    hazard: HazardConfig = field(default_factory=HazardConfig)
    max_run_length: int = 250
    short_run_window: int = 5
    watch_threshold: Decimal = Decimal("0.20")
    trigger_threshold: Decimal = Decimal("0.50")
    shock_watch_threshold: Decimal = Decimal("0.30")
    shock_trigger_threshold: Decimal = Decimal("0.60")
    stabilization_bars: int = 10

    def __post_init__(self) -> None:
        mu0 = _parse_decimal(self.mu0, "mu0")
        kappa0 = _parse_decimal(self.kappa0, "kappa0", positive=True)
        alpha0 = _parse_decimal(self.alpha0, "alpha0", positive=True)
        beta0 = _parse_decimal(self.beta0, "beta0", positive=True)
        if not isinstance(self.hazard, HazardConfig):
            raise BOCPDInputError("invalid_hazard_config", "hazard")
        max_rl = _parse_int(self.max_run_length, "max_run_length", minimum=2, maximum=10_000)
        short_k = _parse_int(self.short_run_window, "short_run_window", minimum=0, maximum=max_rl)
        watch = _parse_decimal(self.watch_threshold, "watch_threshold", positive=True)
        trigger = _parse_decimal(self.trigger_threshold, "trigger_threshold", positive=True)
        sw = _parse_decimal(self.shock_watch_threshold, "shock_watch_threshold", positive=True)
        st = _parse_decimal(self.shock_trigger_threshold, "shock_trigger_threshold", positive=True)
        if watch > trigger or trigger > _ONE:
            raise BOCPDInputError("invalid_cp_thresholds", "watch_threshold/trigger_threshold")
        if sw > st or st > _ONE:
            raise BOCPDInputError("invalid_shock_thresholds", "shock_watch_threshold/shock_trigger_threshold")
        stab = _parse_int(self.stabilization_bars, "stabilization_bars", minimum=0, maximum=1_000)

        object.__setattr__(self, "mu0", mu0)
        object.__setattr__(self, "kappa0", kappa0)
        object.__setattr__(self, "alpha0", alpha0)
        object.__setattr__(self, "beta0", beta0)
        object.__setattr__(self, "max_run_length", max_rl)
        object.__setattr__(self, "short_run_window", short_k)
        object.__setattr__(self, "watch_threshold", watch)
        object.__setattr__(self, "trigger_threshold", trigger)
        object.__setattr__(self, "shock_watch_threshold", sw)
        object.__setattr__(self, "shock_trigger_threshold", st)
        object.__setattr__(self, "stabilization_bars", stab)


def _student_t_logpdf(x: float, nu: float, mu: float, scale2: float) -> float:
    """Exact log-density of Student-t(df=nu, loc=mu, scale=sqrt(scale2))."""
    if nu <= 0.0 or scale2 <= 0.0 or not (math.isfinite(x) and math.isfinite(nu) and math.isfinite(mu) and math.isfinite(scale2)):
        raise BOCPDNumericalError("invalid Student-t parameters")
    diff = x - mu
    u = (diff * diff) / (nu * scale2)
    return (
        math.lgamma(0.5 * (nu + 1.0))
        - math.lgamma(0.5 * nu)
        - 0.5 * math.log(nu * math.pi)
        - 0.5 * math.log(scale2)
        - 0.5 * (nu + 1.0) * math.log1p(u)
    )


class BOCPDDetector:
    """Exact Adams & MacKay (2007) Online Bayesian Changepoint Detector (NIG -> Student-t).

    Maintains the exact run-length posterior `P(r_t | x_{1:t})` in log-space with
    bounded truncation at `max_run_length` using exact tail-mass preservation
    (`sum(posterior) == 1.0` at every single bar).
    """

    def __init__(
        self,
        config: BOCPDConfig | None = None,
        *,
        mu0: Decimal | float | int | str | None = None,
        kappa0: Decimal | float | int | str | None = None,
        alpha0: Decimal | float | int | str | None = None,
        beta0: Decimal | float | int | str | None = None,
        hazard: HazardConfig | None = None,
        hazard_lambda: Decimal | float | int | str | None = None,
        max_run_length: int | None = None,
        short_run_window: int | None = None,
        watch_threshold: Decimal | float | str | None = None,
        trigger_threshold: Decimal | float | str | None = None,
        shock_watch_threshold: Decimal | float | str | None = None,
        shock_trigger_threshold: Decimal | float | str | None = None,
        stabilization_bars: int | None = None,
    ) -> None:
        base = config if config is not None else BOCPDConfig()
        if not isinstance(base, BOCPDConfig):
            raise BOCPDInputError("invalid_config", "config")
        resolved_hazard = hazard if hazard is not None else base.hazard
        if hazard_lambda is not None:
            resolved_hazard = HazardConfig(kind="constant", hazard_lambda=_parse_decimal(hazard_lambda, "hazard_lambda", positive=True))
        self.config = BOCPDConfig(
            mu0=base.mu0 if mu0 is None else _parse_decimal(mu0, "mu0"),
            kappa0=base.kappa0 if kappa0 is None else _parse_decimal(kappa0, "kappa0", positive=True),
            alpha0=base.alpha0 if alpha0 is None else _parse_decimal(alpha0, "alpha0", positive=True),
            beta0=base.beta0 if beta0 is None else _parse_decimal(beta0, "beta0", positive=True),
            hazard=resolved_hazard,
            max_run_length=base.max_run_length if max_run_length is None else max_run_length,
            short_run_window=base.short_run_window if short_run_window is None else short_run_window,
            watch_threshold=base.watch_threshold if watch_threshold is None else _parse_decimal(watch_threshold, "watch_threshold", positive=True),
            trigger_threshold=base.trigger_threshold if trigger_threshold is None else _parse_decimal(trigger_threshold, "trigger_threshold", positive=True),
            shock_watch_threshold=base.shock_watch_threshold if shock_watch_threshold is None else _parse_decimal(shock_watch_threshold, "shock_watch_threshold", positive=True),
            shock_trigger_threshold=base.shock_trigger_threshold if shock_trigger_threshold is None else _parse_decimal(shock_trigger_threshold, "shock_trigger_threshold", positive=True),
            stabilization_bars=base.stabilization_bars if stabilization_bars is None else stabilization_bars,
        )
        self._mu0_f = float(self.config.mu0)
        self._kappa0_f = float(self.config.kappa0)
        self._alpha0_f = float(self.config.alpha0)
        self._beta0_f = float(self.config.beta0)
        self._hazards = [self.config.hazard.evaluate(r) for r in range(self.config.max_run_length + 1)]
        self._log_h = [math.log(h) for h in self._hazards]
        self._log_1mh = [math.log1p(-h) for h in self._hazards]
        self.reset()

    def reset(self) -> None:
        """Reset posterior to exact prior `P(r_0 = 0) = 1.0`."""
        self._step: int = 0
        self._log_r: list[float] = [0.0]
        self._probs: list[float] = [1.0]
        self._mu: list[float] = [self._mu0_f]
        self._kappa: list[float] = [self._kappa0_f]
        self._alpha: list[float] = [self._alpha0_f]
        self._beta: list[float] = [self._beta0_f]
        self._prev_expected_rl: float | None = None
        self._last_trigger_step: int | None = None

    def clone(self) -> BOCPDDetector:
        dup = BOCPDDetector(self.config)
        dup._step = self._step
        dup._log_r = list(self._log_r)
        dup._probs = list(self._probs)
        dup._mu = list(self._mu)
        dup._kappa = list(self._kappa)
        dup._alpha = list(self._alpha)
        dup._beta = list(self._beta)
        dup._prev_expected_rl = self._prev_expected_rl
        dup._last_trigger_step = self._last_trigger_step
        return dup

    @property
    def step_count(self) -> int:
        return self._step

    def posterior(self) -> tuple[float, ...]:
        """Current normalized run-length posterior `P(r_t = r | x_{1:t})` (index R is tail `r >= R`)."""
        return tuple(self._probs)

    def posterior_decimal(self) -> tuple[Decimal, ...]:
        """Exact `Decimal` run-length posterior guaranteed to sum strictly to `Decimal('1')`."""
        return _exact_decimal_simplex(self._probs, _Q12)

    def predict_next(self) -> tuple[Decimal, Decimal]:
        """Strictly causal 1-step-ahead predictive `(mean, std)` from the current mixture over `r`."""
        # Law of total expectation & law of total variance across active run-length branches.
        mean_f = math.fsum(p * m for p, m in zip(self._probs, self._mu))
        var_components: list[float] = []
        for p, mu_r, kap_r, alp_r, bet_r in zip(self._probs, self._mu, self._kappa, self._alpha, self._beta):
            nu_r = 2.0 * alp_r
            scale2_r = bet_r * (kap_r + 1.0) / (alp_r * kap_r)
            if nu_r > 2.0:
                branch_var = scale2_r * (nu_r / (nu_r - 2.0))
            else:
                # Finite robust dispersion proxy when prior df <= 2 (heavy-tailed Student-t).
                branch_var = scale2_r * ((nu_r + 1.0) / max(nu_r, 0.5))
            diff = mu_r - mean_f
            var_components.append(p * (branch_var + diff * diff))
        var_f = max(math.fsum(var_components), 1e-18)
        std_f = math.sqrt(var_f)
        return _q(_dec_from_float(mean_f, "predictive_mean"), _Q8), _q(_dec_from_float(std_f, "predictive_std"), _Q8)

    def update(self, x: Decimal | float | int | str) -> BOCPDUpdate:
        """Ingest one closed-bar observation `x` and advance the exact BOCPD recursion."""
        x_dec = _parse_decimal(x, "observation")
        x_f = float(x_dec)
        if not math.isfinite(x_f):
            raise BOCPDInputError("non_finite_number", "observation")

        # 1. Strictly causal 1-step-ahead predictive moments BEFORE seeing x_t.
        pred_mean_dec, pred_std_dec = self.predict_next()
        pred_z_f = abs(x_f - float(pred_mean_dec)) / max(float(pred_std_dec), 1e-9)

        n_prev = len(self._log_r)
        max_rl = self.config.max_run_length

        # 2. Evaluate Student-t log predictive densities for all active run lengths r = 0..n_prev-1.
        log_pred: list[float] = []
        for mu_r, kap_r, alp_r, bet_r in zip(self._mu, self._kappa, self._alpha, self._beta):
            nu_r = 2.0 * alp_r
            scale2_r = bet_r * (kap_r + 1.0) / (alp_r * kap_r)
            log_pred.append(_student_t_logpdf(x_f, nu_r, mu_r, scale2_r))

        # 3. Adams & MacKay (2007) log joint probabilities: changepoint (r' = 0) and growth (r' = r + 1).
        cp_terms = [self._log_r[r] + log_pred[r] + self._log_h[r] for r in range(n_prev)]
        log_cp = _logsumexp(cp_terms)
        growth_terms = [self._log_r[r] + log_pred[r] + self._log_1mh[r] for r in range(n_prev)]

        # 4. Exact conjugate NIG updates for each grown branch.
        upd_mu: list[float] = []
        upd_kap: list[float] = []
        upd_alp: list[float] = []
        upd_bet: list[float] = []
        for mu_r, kap_r, alp_r, bet_r in zip(self._mu, self._kappa, self._alpha, self._beta):
            kap_new = kap_r + 1.0
            diff = x_f - mu_r
            mu_new = mu_r + diff / kap_new
            alp_new = alp_r + 0.5
            bet_new = bet_r + 0.5 * (kap_r / kap_new) * diff * diff
            upd_mu.append(mu_new)
            upd_kap.append(kap_new)
            upd_alp.append(alp_new)
            upd_bet.append(bet_new)

        # 5. Bounded truncation at max_run_length with EXACT tail-mass preservation.
        if n_prev <= max_rl:
            new_log_joint = [log_cp, *growth_terms]
            new_mu = [self._mu0_f, *upd_mu]
            new_kap = [self._kappa0_f, *upd_kap]
            new_alp = [self._alpha0_f, *upd_alp]
            new_bet = [self._beta0_f, *upd_bet]
            tail_active = (len(new_log_joint) == max_rl + 1)
        else:
            # Saturated state: n_prev == max_rl + 1 (indices 0..max_rl).
            # Branches r = max_rl - 1 (growing to max_rl) and r = max_rl (staying in tail >= max_rl)
            # merge into bucket index max_rl with ZERO discarded probability mass.
            log_a = growth_terms[max_rl - 1]
            log_b = growth_terms[max_rl]
            log_tail = _logaddexp(log_a, log_b)
            w_a = math.exp(log_a - log_tail)
            w_b = 1.0 - w_a

            mu_a, mu_b = upd_mu[max_rl - 1], upd_mu[max_rl]
            kap_a, kap_b = upd_kap[max_rl - 1], upd_kap[max_rl]
            alp_a, alp_b = upd_alp[max_rl - 1], upd_alp[max_rl]
            bet_a, bet_b = upd_bet[max_rl - 1], upd_bet[max_rl]

            mu_t = w_a * mu_a + w_b * mu_b
            kap_t = w_a * kap_a + w_b * kap_b
            alp_t = w_a * alp_a + w_b * alp_b
            # Moment-consistent mixture variance term keeps tail dispersion positive and exact at boundary weights.
            mix_diff = mu_a - mu_b
            bet_t = w_a * bet_a + w_b * bet_b + 0.5 * (w_a * w_b) * min(kap_a, kap_b) * mix_diff * mix_diff

            new_log_joint = [log_cp, *growth_terms[: max_rl - 1], log_tail]
            new_mu = [self._mu0_f, *upd_mu[: max_rl - 1], mu_t]
            new_kap = [self._kappa0_f, *upd_kap[: max_rl - 1], kap_t]
            new_alp = [self._alpha0_f, *upd_alp[: max_rl - 1], alp_t]
            new_bet = [self._beta0_f, *upd_bet[: max_rl - 1], bet_t]
            tail_active = True

        # 6. Exact log-sum-exp evidence & normalization.
        log_evidence = _logsumexp(new_log_joint)
        new_log_r = [lp - log_evidence for lp in new_log_joint]
        raw_probs = [math.exp(lp) for lp in new_log_r]
        prob_sum = math.fsum(raw_probs)
        if prob_sum <= 0.0 or not math.isfinite(prob_sum):
            raise BOCPDNumericalError("posterior collapsed to non-finite mass")
        probs = [p / prob_sum for p in raw_probs]
        # Sync normalized log_r with exact probs (protecting log(0) with -inf).
        self._log_r = [math.log(p) if p > 0.0 else -math.inf for p in probs]
        self._probs = probs
        self._mu = new_mu
        self._kappa = new_kap
        self._alpha = new_alp
        self._beta = new_bet
        self._step += 1

        # 7. Posterior summary statistics & 4-state regime FSM.
        rl_map = max(range(len(probs)), key=lambda idx: probs[idx])
        expected_rl_f = math.fsum(idx * p for idx, p in enumerate(probs))
        short_k = min(self.config.short_run_window, len(probs) - 1)
        short_mass_raw_f = min(max(math.fsum(probs[: short_k + 1]), 0.0), 1.0)
        # During initial warmup (t <= short_run_window), r_t == t is the unbroken initial run,
        # so changepoint_prob excludes r_t == t; for all t > short_run_window this is identically P(r_t <= k).
        cp_cutoff = min(self.config.short_run_window, self._step - 1, len(probs) - 1)
        cp_prob_f = min(max(math.fsum(probs[: cp_cutoff + 1]), 0.0), 1.0)
        tail_mass_f = probs[-1] if tail_active else 0.0

        post_dec = _exact_decimal_simplex(probs, _Q12)
        post_sum_dec = sum(post_dec, _ZERO)

        cp_prob_dec = _q(_dec_from_float(cp_prob_f, "changepoint_prob"), _Q6)
        shock_dec = _compute_shock_score(cp_prob_f, expected_rl_f, self._prev_expected_rl, pred_z_f)
        state, new_last_trigger, bars_since = _classify_bocpd_state(
            cp_prob_dec,
            shock_dec,
            watch_threshold=self.config.watch_threshold,
            trigger_threshold=self.config.trigger_threshold,
            shock_watch_threshold=self.config.shock_watch_threshold,
            shock_trigger_threshold=self.config.shock_trigger_threshold,
            stabilization_bars=self.config.stabilization_bars,
            last_trigger_step=self._last_trigger_step,
            current_step=self._step,
        )
        self._last_trigger_step = new_last_trigger
        self._prev_expected_rl = expected_rl_f

        return BOCPDUpdate(
            t=self._step,
            observation=x_dec,
            run_length_map=rl_map,
            expected_run_length=_q(_dec_from_float(expected_rl_f, "expected_run_length"), _Q4),
            changepoint_prob=cp_prob_dec,
            short_run_mass_raw=_q(_dec_from_float(short_mass_raw_f, "short_run_mass_raw"), _Q6),
            tail_mass=_q(_dec_from_float(tail_mass_f, "tail_mass"), _Q6),
            posterior_sum=post_sum_dec,
            log_evidence=_q(_dec_from_float(log_evidence, "log_evidence"), _Q6),
            predictive_mean=pred_mean_dec,
            predictive_std=pred_std_dec,
            predictive_z=_q(_dec_from_float(pred_z_f, "predictive_z"), _Q4),
            regime_shock_score=shock_dec,
            regime_state=state,
            bars_since_trigger=bars_since,
        )

    def update_batch(self, xs: Sequence[Decimal | float | int | str]) -> list[BOCPDUpdate]:
        if isinstance(xs, (str, bytes)):
            raise BOCPDInputError("invalid_series", "xs")
        return [self.update(val) for val in xs]


# --------------------------------------------------------------------------- 1B. Gamma-Poisson BOCPD

@dataclass(frozen=True)
class PoissonBOCPDConfig:
    """Hyperparameters for conjugate Gamma-Poisson (Negative-Binomial predictive) BOCPD."""

    alpha0: Decimal = Decimal("1.0")  # Gamma shape a0 > 0
    beta0: Decimal = Decimal("1.0")   # Gamma rate b0 > 0 (prior mean rate = a0 / b0)
    hazard: HazardConfig = field(default_factory=lambda: HazardConfig(hazard_lambda=Decimal("60")))
    max_run_length: int = 250
    short_run_window: int = 5
    watch_threshold: Decimal = Decimal("0.20")
    trigger_threshold: Decimal = Decimal("0.50")
    shock_watch_threshold: Decimal = Decimal("0.30")
    shock_trigger_threshold: Decimal = Decimal("0.60")
    stabilization_bars: int = 10

    def __post_init__(self) -> None:
        alpha0 = _parse_decimal(self.alpha0, "alpha0", positive=True)
        beta0 = _parse_decimal(self.beta0, "beta0", positive=True)
        if not isinstance(self.hazard, HazardConfig):
            raise BOCPDInputError("invalid_hazard_config", "hazard")
        max_rl = _parse_int(self.max_run_length, "max_run_length", minimum=2, maximum=10_000)
        short_k = _parse_int(self.short_run_window, "short_run_window", minimum=0, maximum=max_rl)
        watch = _parse_decimal(self.watch_threshold, "watch_threshold", positive=True)
        trigger = _parse_decimal(self.trigger_threshold, "trigger_threshold", positive=True)
        sw = _parse_decimal(self.shock_watch_threshold, "shock_watch_threshold", positive=True)
        st = _parse_decimal(self.shock_trigger_threshold, "shock_trigger_threshold", positive=True)
        if watch > trigger or trigger > _ONE:
            raise BOCPDInputError("invalid_cp_thresholds", "watch_threshold/trigger_threshold")
        if sw > st or st > _ONE:
            raise BOCPDInputError("invalid_shock_thresholds", "shock_watch_threshold/shock_trigger_threshold")
        stab = _parse_int(self.stabilization_bars, "stabilization_bars", minimum=0, maximum=1_000)

        object.__setattr__(self, "alpha0", alpha0)
        object.__setattr__(self, "beta0", beta0)
        object.__setattr__(self, "max_run_length", max_rl)
        object.__setattr__(self, "short_run_window", short_k)
        object.__setattr__(self, "watch_threshold", watch)
        object.__setattr__(self, "trigger_threshold", trigger)
        object.__setattr__(self, "shock_watch_threshold", sw)
        object.__setattr__(self, "shock_trigger_threshold", st)
        object.__setattr__(self, "stabilization_bars", stab)


def _negbin_logpmf(k: int, a: float, b: float) -> float:
    """Exact log-PMF of Gamma(a, b)-Poisson posterior predictive Negative-Binomial(a, b/(b+1))."""
    if k < 0 or a <= 0.0 or b <= 0.0 or not (math.isfinite(a) and math.isfinite(b)):
        raise BOCPDNumericalError("invalid Negative-Binomial parameters")
    return (
        math.lgamma(a + k)
        - math.lgamma(a)
        - math.lgamma(k + 1.0)
        - a * math.log1p(1.0 / b)
        - k * math.log1p(b)
    )


class PoissonBOCPD:
    """Exact Adams & MacKay (2007) Online BOCPD for discrete count / event-intensity streams.

    Conjugate Gamma(alpha, beta) prior on Poisson rate -> exact Negative-Binomial predictive.
    Built for discrete event streams such as O2 liquidation cascades, funding flips,
    G2 on-chain unlock bursts, and whale exits.
    """

    def __init__(
        self,
        config: PoissonBOCPDConfig | None = None,
        *,
        alpha0: Decimal | float | int | str | None = None,
        beta0: Decimal | float | int | str | None = None,
        hazard: HazardConfig | None = None,
        hazard_lambda: Decimal | float | int | str | None = None,
        max_run_length: int | None = None,
        short_run_window: int | None = None,
        watch_threshold: Decimal | float | str | None = None,
        trigger_threshold: Decimal | float | str | None = None,
        shock_watch_threshold: Decimal | float | str | None = None,
        shock_trigger_threshold: Decimal | float | str | None = None,
        stabilization_bars: int | None = None,
    ) -> None:
        base = config if config is not None else PoissonBOCPDConfig()
        if not isinstance(base, PoissonBOCPDConfig):
            raise BOCPDInputError("invalid_config", "config")
        resolved_hazard = hazard if hazard is not None else base.hazard
        if hazard_lambda is not None:
            resolved_hazard = HazardConfig(kind="constant", hazard_lambda=_parse_decimal(hazard_lambda, "hazard_lambda", positive=True))
        self.config = PoissonBOCPDConfig(
            alpha0=base.alpha0 if alpha0 is None else _parse_decimal(alpha0, "alpha0", positive=True),
            beta0=base.beta0 if beta0 is None else _parse_decimal(beta0, "beta0", positive=True),
            hazard=resolved_hazard,
            max_run_length=base.max_run_length if max_run_length is None else max_run_length,
            short_run_window=base.short_run_window if short_run_window is None else short_run_window,
            watch_threshold=base.watch_threshold if watch_threshold is None else _parse_decimal(watch_threshold, "watch_threshold", positive=True),
            trigger_threshold=base.trigger_threshold if trigger_threshold is None else _parse_decimal(trigger_threshold, "trigger_threshold", positive=True),
            shock_watch_threshold=base.shock_watch_threshold if shock_watch_threshold is None else _parse_decimal(shock_watch_threshold, "shock_watch_threshold", positive=True),
            shock_trigger_threshold=base.shock_trigger_threshold if shock_trigger_threshold is None else _parse_decimal(shock_trigger_threshold, "shock_trigger_threshold", positive=True),
            stabilization_bars=base.stabilization_bars if stabilization_bars is None else stabilization_bars,
        )
        self._a0_f = float(self.config.alpha0)
        self._b0_f = float(self.config.beta0)
        self._hazards = [self.config.hazard.evaluate(r) for r in range(self.config.max_run_length + 1)]
        self._log_h = [math.log(h) for h in self._hazards]
        self._log_1mh = [math.log1p(-h) for h in self._hazards]
        self.reset()

    def reset(self) -> None:
        self._step: int = 0
        self._log_r: list[float] = [0.0]
        self._probs: list[float] = [1.0]
        self._alpha: list[float] = [self._a0_f]
        self._beta: list[float] = [self._b0_f]
        self._prev_expected_rl: float | None = None
        self._last_trigger_step: int | None = None

    def clone(self) -> PoissonBOCPD:
        dup = PoissonBOCPD(self.config)
        dup._step = self._step
        dup._log_r = list(self._log_r)
        dup._probs = list(self._probs)
        dup._alpha = list(self._alpha)
        dup._beta = list(self._beta)
        dup._prev_expected_rl = self._prev_expected_rl
        dup._last_trigger_step = self._last_trigger_step
        return dup

    @property
    def step_count(self) -> int:
        return self._step

    def posterior(self) -> tuple[float, ...]:
        return tuple(self._probs)

    def posterior_decimal(self) -> tuple[Decimal, ...]:
        return _exact_decimal_simplex(self._probs, _Q12)

    def predict_next(self) -> tuple[Decimal, Decimal]:
        """Strictly causal 1-step-ahead predictive `(mean, std)` of the Negative-Binomial mixture."""
        means = [a / b for a, b in zip(self._alpha, self._beta)]
        mean_f = math.fsum(p * m for p, m in zip(self._probs, means))
        var_terms = [
            p * ((a * (b + 1.0)) / (b * b) + (m - mean_f) ** 2)
            for p, a, b, m in zip(self._probs, self._alpha, self._beta, means)
        ]
        var_f = max(math.fsum(var_terms), 1e-18)
        std_f = math.sqrt(var_f)
        return _q(_dec_from_float(mean_f, "predictive_mean"), _Q8), _q(_dec_from_float(std_f, "predictive_std"), _Q8)

    def update(self, count: int | Decimal | float | str) -> BOCPDUpdate:
        """Ingest one non-negative integer event count and advance the Gamma-Poisson recursion."""
        k = _parse_int(count, "count", minimum=0, maximum=_MAX_POISSON_COUNT)
        k_dec = Decimal(k)

        pred_mean_dec, pred_std_dec = self.predict_next()
        pred_z_f = abs(float(k) - float(pred_mean_dec)) / max(float(pred_std_dec), 1e-9)

        n_prev = len(self._log_r)
        max_rl = self.config.max_run_length

        log_pred = [_negbin_logpmf(k, a_r, b_r) for a_r, b_r in zip(self._alpha, self._beta)]
        cp_terms = [self._log_r[r] + log_pred[r] + self._log_h[r] for r in range(n_prev)]
        log_cp = _logsumexp(cp_terms)
        growth_terms = [self._log_r[r] + log_pred[r] + self._log_1mh[r] for r in range(n_prev)]

        upd_a = [a_r + k for a_r in self._alpha]
        upd_b = [b_r + 1.0 for b_r in self._beta]

        if n_prev <= max_rl:
            new_log_joint = [log_cp, *growth_terms]
            new_a = [self._a0_f, *upd_a]
            new_b = [self._b0_f, *upd_b]
            tail_active = (len(new_log_joint) == max_rl + 1)
        else:
            log_a = growth_terms[max_rl - 1]
            log_b = growth_terms[max_rl]
            log_tail = _logaddexp(log_a, log_b)
            w_a = math.exp(log_a - log_tail)
            w_b = 1.0 - w_a
            a_t = w_a * upd_a[max_rl - 1] + w_b * upd_a[max_rl]
            b_t = w_a * upd_b[max_rl - 1] + w_b * upd_b[max_rl]
            new_log_joint = [log_cp, *growth_terms[: max_rl - 1], log_tail]
            new_a = [self._a0_f, *upd_a[: max_rl - 1], a_t]
            new_b = [self._b0_f, *upd_b[: max_rl - 1], b_t]
            tail_active = True

        log_evidence = _logsumexp(new_log_joint)
        new_log_r = [lp - log_evidence for lp in new_log_joint]
        raw_probs = [math.exp(lp) for lp in new_log_r]
        prob_sum = math.fsum(raw_probs)
        if prob_sum <= 0.0 or not math.isfinite(prob_sum):
            raise BOCPDNumericalError("Poisson posterior collapsed to non-finite mass")
        probs = [p / prob_sum for p in raw_probs]

        self._log_r = [math.log(p) if p > 0.0 else -math.inf for p in probs]
        self._probs = probs
        self._alpha = new_a
        self._beta = new_b
        self._step += 1

        rl_map = max(range(len(probs)), key=lambda idx: probs[idx])
        expected_rl_f = math.fsum(idx * p for idx, p in enumerate(probs))
        short_k = min(self.config.short_run_window, len(probs) - 1)
        short_mass_raw_f = min(max(math.fsum(probs[: short_k + 1]), 0.0), 1.0)
        cp_cutoff = min(self.config.short_run_window, self._step - 1, len(probs) - 1)
        cp_prob_f = min(max(math.fsum(probs[: cp_cutoff + 1]), 0.0), 1.0)
        tail_mass_f = probs[-1] if tail_active else 0.0

        post_dec = _exact_decimal_simplex(probs, _Q12)
        post_sum_dec = sum(post_dec, _ZERO)

        cp_prob_dec = _q(_dec_from_float(cp_prob_f, "changepoint_prob"), _Q6)
        shock_dec = _compute_shock_score(cp_prob_f, expected_rl_f, self._prev_expected_rl, pred_z_f)
        state, new_last_trigger, bars_since = _classify_bocpd_state(
            cp_prob_dec,
            shock_dec,
            watch_threshold=self.config.watch_threshold,
            trigger_threshold=self.config.trigger_threshold,
            shock_watch_threshold=self.config.shock_watch_threshold,
            shock_trigger_threshold=self.config.shock_trigger_threshold,
            stabilization_bars=self.config.stabilization_bars,
            last_trigger_step=self._last_trigger_step,
            current_step=self._step,
        )
        self._last_trigger_step = new_last_trigger
        self._prev_expected_rl = expected_rl_f

        return BOCPDUpdate(
            t=self._step,
            observation=k_dec,
            run_length_map=rl_map,
            expected_run_length=_q(_dec_from_float(expected_rl_f, "expected_run_length"), _Q4),
            changepoint_prob=cp_prob_dec,
            short_run_mass_raw=_q(_dec_from_float(short_mass_raw_f, "short_run_mass_raw"), _Q6),
            tail_mass=_q(_dec_from_float(tail_mass_f, "tail_mass"), _Q6),
            posterior_sum=post_sum_dec,
            log_evidence=_q(_dec_from_float(log_evidence, "log_evidence"), _Q6),
            predictive_mean=pred_mean_dec,
            predictive_std=pred_std_dec,
            predictive_z=_q(_dec_from_float(pred_z_f, "predictive_z"), _Q4),
            regime_shock_score=shock_dec,
            regime_state=state,
            bars_since_trigger=bars_since,
        )

    def update_batch(self, counts: Sequence[int | Decimal | float | str]) -> list[BOCPDUpdate]:
        if isinstance(counts, (str, bytes)):
            raise BOCPDInputError("invalid_series", "counts")
        return [self.update(c) for c in counts]


# --------------------------------------------------------------------------- 2. Gibbs & Candes Adaptive Conformal Inference

@dataclass(frozen=True)
class AdaptiveConformalConfig:
    """Configuration for Gibbs & Candes (2021) Adaptive Conformal Inference sizer."""

    alpha: Decimal = Decimal("0.10")
    gamma: Decimal = Decimal("0.05")
    window_size: int = 100
    min_size_multiplier: Decimal = MIN_SIZE_MULTIPLIER
    max_size_multiplier: Decimal = MAX_SIZE_MULTIPLIER
    initial_half_width: Decimal = Decimal("0.02")
    baseline_half_width: Decimal | None = None
    baseline_ewma_alpha: Decimal = Decimal("0.02")
    min_scale_floor: Decimal = Decimal("0.000001")

    def __post_init__(self) -> None:
        alpha = _parse_decimal(self.alpha, "alpha", positive=True)
        if alpha >= _ONE:
            raise BOCPDInputError("alpha_must_be_lt_one", "alpha")
        gamma = _parse_decimal(self.gamma, "gamma", positive=True)
        if gamma > _ONE:
            raise BOCPDInputError("gamma_must_be_le_one", "gamma")
        win = _parse_int(self.window_size, "window_size", minimum=5, maximum=10_000)
        min_m = _parse_decimal(self.min_size_multiplier, "min_size_multiplier", positive=True)
        max_m = _parse_decimal(self.max_size_multiplier, "max_size_multiplier", positive=True)
        if min_m < MIN_SIZE_MULTIPLIER or max_m > MAX_SIZE_MULTIPLIER or min_m > max_m:
            raise BOCPDInputError("invalid_size_multiplier_bounds", "min_size_multiplier/max_size_multiplier")
        init_hw = _parse_decimal(self.initial_half_width, "initial_half_width", positive=True)
        base_hw = None if self.baseline_half_width is None else _parse_decimal(self.baseline_half_width, "baseline_half_width", positive=True)
        ewma_a = _parse_decimal(self.baseline_ewma_alpha, "baseline_ewma_alpha", positive=True)
        if ewma_a > _ONE:
            raise BOCPDInputError("ewma_alpha_must_be_le_one", "baseline_ewma_alpha")
        floor = _parse_decimal(self.min_scale_floor, "min_scale_floor", positive=True)

        object.__setattr__(self, "alpha", alpha)
        object.__setattr__(self, "gamma", gamma)
        object.__setattr__(self, "window_size", win)
        object.__setattr__(self, "min_size_multiplier", min_m)
        object.__setattr__(self, "max_size_multiplier", max_m)
        object.__setattr__(self, "initial_half_width", init_hw)
        object.__setattr__(self, "baseline_half_width", base_hw)
        object.__setattr__(self, "baseline_ewma_alpha", ewma_a)
        object.__setattr__(self, "min_scale_floor", floor)


@dataclass(frozen=True)
class ConformalInterval:
    """Strictly causal pre-observation conformal prediction interval."""

    lower: Decimal
    upper: Decimal
    half_width: Decimal
    quantile: Decimal
    alpha_t: Decimal
    conformal_uncertainty_ratio: Decimal
    recommended_size_multiplier: Decimal


@dataclass(frozen=True)
class ConformalUpdate:
    """Single causal step output from `AdaptiveConformalSizer`."""

    t: int
    y_true: Decimal
    y_pred: Decimal
    scale: Decimal
    lower: Decimal
    upper: Decimal
    half_width: Decimal
    nonconformity_score: Decimal
    covered: bool
    err_t: int
    alpha_t: Decimal
    alpha_next: Decimal
    empirical_coverage: Decimal
    target_coverage: Decimal
    conformal_uncertainty_ratio: Decimal
    recommended_size_multiplier: Decimal
    risk_reduction_blocked: bool = False
    halt_flatten_always_allowed: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "t": self.t,
            "y_true": _fmt(self.y_true, _Q8),
            "y_pred": _fmt(self.y_pred, _Q8),
            "scale": _fmt(self.scale, _Q8),
            "lower": _fmt(self.lower, _Q8),
            "upper": _fmt(self.upper, _Q8),
            "half_width": _fmt(self.half_width, _Q8),
            "nonconformity_score": _fmt(self.nonconformity_score, _Q8),
            "covered": self.covered,
            "err_t": self.err_t,
            "alpha_t": _fmt(self.alpha_t, _Q6),
            "alpha_next": _fmt(self.alpha_next, _Q6),
            "empirical_coverage": _fmt(self.empirical_coverage, _Q6),
            "target_coverage": _fmt(self.target_coverage, _Q6),
            "conformal_uncertainty_ratio": _fmt(self.conformal_uncertainty_ratio, _Q4),
            "recommended_size_multiplier": _fmt(self.recommended_size_multiplier, _Q4),
            "risk_reduction_blocked": self.risk_reduction_blocked,
            "halt_flatten_always_allowed": self.halt_flatten_always_allowed,
        }


class AdaptiveConformalSizer:
    """Distribution-free Gibbs & Candes (2021) Adaptive Conformal Inference sizer.

    Exact online rule:
        `alpha_{t+1} = alpha_t + gamma * (alpha - err_t)`
    where `err_t = 0` if `L_t <= y_t <= U_t` else `1`, and `q_t` is the exact
    finite-sample conformal quantile from the strictly past rolling nonconformity
    scores `{s_{t-W}, ..., s_{t-1}}`.

    Sizing multiplier is strictly bounded in `[Decimal("0.15"), Decimal("1.00")]`
    and NEVER blocks or scales down risk reductions, `HALT`, or `FLATTEN`.
    """

    def __init__(
        self,
        config: AdaptiveConformalConfig | None = None,
        *,
        alpha: Decimal | float | str | None = None,
        gamma: Decimal | float | str | None = None,
        window_size: int | None = None,
        min_size_multiplier: Decimal | float | str | None = None,
        max_size_multiplier: Decimal | float | str | None = None,
        initial_half_width: Decimal | float | str | None = None,
        baseline_half_width: Decimal | float | str | None = None,
    ) -> None:
        base = config if config is not None else AdaptiveConformalConfig()
        if not isinstance(base, AdaptiveConformalConfig):
            raise BOCPDInputError("invalid_config", "config")
        self.config = AdaptiveConformalConfig(
            alpha=base.alpha if alpha is None else _parse_decimal(alpha, "alpha", positive=True),
            gamma=base.gamma if gamma is None else _parse_decimal(gamma, "gamma", positive=True),
            window_size=base.window_size if window_size is None else window_size,
            min_size_multiplier=base.min_size_multiplier if min_size_multiplier is None else _parse_decimal(min_size_multiplier, "min_size_multiplier", positive=True),
            max_size_multiplier=base.max_size_multiplier if max_size_multiplier is None else _parse_decimal(max_size_multiplier, "max_size_multiplier", positive=True),
            initial_half_width=base.initial_half_width if initial_half_width is None else _parse_decimal(initial_half_width, "initial_half_width", positive=True),
            baseline_half_width=base.baseline_half_width if baseline_half_width is None else _parse_decimal(baseline_half_width, "baseline_half_width", positive=True),
            baseline_ewma_alpha=base.baseline_ewma_alpha,
            min_scale_floor=base.min_scale_floor,
        )
        self.reset()

    def reset(self) -> None:
        self._step: int = 0
        self._covered_count: int = 0
        self._alpha_t: Decimal = self.config.alpha
        self._scores: deque[Decimal] = deque(maxlen=self.config.window_size)
        self._baseline_hw: Decimal | None = self.config.baseline_half_width
        self._warmup_hws: list[Decimal] = []
        self._last_scale: Decimal = _ONE
        self._last_ratio: Decimal = _ONE
        self._last_multiplier: Decimal = self.config.max_size_multiplier

    def clone(self) -> AdaptiveConformalSizer:
        dup = AdaptiveConformalSizer(self.config)
        dup._step = self._step
        dup._covered_count = self._covered_count
        dup._alpha_t = self._alpha_t
        dup._scores = deque(self._scores, maxlen=self.config.window_size)
        dup._baseline_hw = self._baseline_hw
        dup._warmup_hws = list(self._warmup_hws)
        dup._last_scale = self._last_scale
        dup._last_ratio = self._last_ratio
        dup._last_multiplier = self._last_multiplier
        return dup

    @property
    def alpha_t(self) -> Decimal:
        return self._alpha_t

    @property
    def empirical_coverage(self) -> Decimal:
        if self._step == 0:
            return _ONE - self.config.alpha
        with localcontext(_CALC_CONTEXT):
            return _q(Decimal(self._covered_count) / Decimal(self._step), _Q6)

    @property
    def recommended_size_multiplier(self) -> Decimal:
        return self._last_multiplier

    @property
    def conformal_uncertainty_ratio(self) -> Decimal:
        return self._last_ratio

    def _empirical_quantile(self, alpha_level: Decimal, scale: Decimal) -> Decimal:
        """Exact finite-sample conformal quantile from strictly past scores."""
        n = len(self._scores)
        with localcontext(_CALC_CONTEXT):
            if n == 0:
                # Warmup before the first nonconformity score is observed.
                return self.config.initial_half_width / scale

            ordered = sorted(self._scores)
            if alpha_level >= _ONE:
                return _ZERO
            if alpha_level <= _ZERO:
                # True ACI overshoot (alpha_t <= 0 after consecutive misses): inflate continuously
                # above the largest historical score (1.0x at alpha_t == 0, growing exponentially
                # for alpha_t < 0) so coverage recovers rapidly while keeping bounds strictly finite.
                deficit = -alpha_level
                exponent = min(10.0, 4.0 * float(deficit / self.config.gamma))
                inflate = _dec_from_float(math.exp(exponent), "conformal_inflation")
                anchor = max(ordered[-1], self.config.min_scale_floor)
                return anchor * inflate

            # Standard finite-sample conformal rank k = ceil((n + 1) * (1 - alpha_level)),
            # capped at n while alpha_level > 0 (avoids spurious small-sample blowup when n < 1/alpha).
            target_rank = Decimal(n + 1) * (_ONE - alpha_level)
            k = int(math.ceil(float(target_rank)))
            if k <= 0:
                return _ZERO
            if k >= n:
                return ordered[-1]
            return ordered[k - 1]

    def _uncertainty_and_multiplier(self, half_width: Decimal, alpha_level: Decimal) -> tuple[Decimal, Decimal]:
        with localcontext(_CALC_CONTEXT):
            base = self._baseline_hw if self._baseline_hw is not None else self.config.initial_half_width
            base_safe = max(base, self.config.min_scale_floor)
            width_ratio = half_width / base_safe
            # In a stationary series, a single routine miscoverage tick lowers alpha_t by
            # gamma * (1 - alpha). Coverage pressure only ramps up once alpha_t breaks below
            # that normal single-miss ACI sawtooth band (sustained / clustered misses).
            sawtooth_floor = self.config.alpha - self.config.gamma * (_ONE - self.config.alpha)
            excess_deficit = max(_ZERO, sawtooth_floor - alpha_level)
            step_scale = max(self.config.gamma * (_ONE - self.config.alpha), Decimal("0.01"))
            cov_pressure = _ONE + Decimal("2") * (excess_deficit / step_scale)
            ratio = max(width_ratio, cov_pressure)
            ratio_q = _q(max(ratio, self.config.min_scale_floor), _Q4)

            # Inverse-uncertainty sizing bounded strictly to [min_size_multiplier, max_size_multiplier].
            denom = max(ratio, _ONE)
            raw_mult = _ONE / denom
            mult = _q(_clip_dec(raw_mult, self.config.min_size_multiplier, self.config.max_size_multiplier), _Q4)
            return ratio_q, mult

    def predict_interval(
        self,
        y_pred: Decimal | float | int | str,
        *,
        scale: Decimal | float | int | str | None = None,
    ) -> ConformalInterval:
        """Pure, read-only causal prediction interval BEFORE seeing `y_true`."""
        yp = _parse_decimal(y_pred, "y_pred")
        sc = _ONE if scale is None else max(_parse_decimal(scale, "scale", positive=True), self.config.min_scale_floor)
        with localcontext(_CALC_CONTEXT):
            q_t = self._empirical_quantile(self._alpha_t, sc)
            hw = q_t * sc
            lower = yp - hw
            upper = yp + hw
            ratio, mult = self._uncertainty_and_multiplier(hw, self._alpha_t)
            return ConformalInterval(
                lower=_q(lower, _Q8),
                upper=_q(upper, _Q8),
                half_width=_q(hw, _Q8),
                quantile=_q(q_t, _Q8),
                alpha_t=_q(self._alpha_t, _Q6),
                conformal_uncertainty_ratio=ratio,
                recommended_size_multiplier=mult,
            )

    def update(
        self,
        y_true: Decimal | float | int | str,
        y_pred: Decimal | float | int | str,
        *,
        scale: Decimal | float | int | str | None = None,
    ) -> ConformalUpdate:
        """Causal predict -> score -> exact Gibbs & Candes `alpha_{t+1}` update."""
        yt = _parse_decimal(y_true, "y_true")
        yp = _parse_decimal(y_pred, "y_pred")
        sc = _ONE if scale is None else max(_parse_decimal(scale, "scale", positive=True), self.config.min_scale_floor)

        with localcontext(_CALC_CONTEXT):
            alpha_curr = self._alpha_t
            q_t = self._empirical_quantile(alpha_curr, sc)
            hw = q_t * sc
            lower = yp - hw
            upper = yp + hw

            score = abs(yt - yp) / sc
            covered = (lower <= yt <= upper)
            err_t = 0 if covered else 1

            # Exact Gibbs & Candes (2021) online conformal update.
            alpha_next = alpha_curr + self.config.gamma * (self.config.alpha - Decimal(err_t))
            # Natural ACI self-bounding guard [-gamma, 1 + gamma].
            alpha_next = _clip_dec(alpha_next, -self.config.gamma, _ONE + self.config.gamma)

            self._step += 1
            if covered:
                self._covered_count += 1
            self._alpha_t = alpha_next
            self._scores.append(score)
            self._last_scale = sc

            # Strictly causal slow baseline half-width update (unless fixed in config).
            if self.config.baseline_half_width is None:
                warmup_n = min(15, self.config.window_size)
                if self._step <= warmup_n:
                    self._warmup_hws.append(max(hw, self.config.min_scale_floor))
                    if self._step == warmup_n:
                        ordered_hw = sorted(self._warmup_hws)
                        self._baseline_hw = ordered_hw[len(ordered_hw) // 2]
                else:
                    assert self._baseline_hw is not None
                    # Anchor baseline slowly from capped calm half-widths so regime vol jumps remain visible.
                    anchor_hw = min(hw, self._baseline_hw * Decimal("1.5"))
                    lam = self.config.baseline_ewma_alpha
                    self._baseline_hw = (_ONE - lam) * self._baseline_hw + lam * max(anchor_hw, self.config.min_scale_floor)

            # Next-bar interval half-width at current scale drives post-update uncertainty & sizing.
            q_next = self._empirical_quantile(alpha_next, sc)
            hw_next = q_next * sc
            ratio, mult = self._uncertainty_and_multiplier(hw_next, alpha_next)
            self._last_ratio = ratio
            self._last_multiplier = mult

            emp_cov = _q(Decimal(self._covered_count) / Decimal(self._step), _Q6)
            return ConformalUpdate(
                t=self._step,
                y_true=yt,
                y_pred=yp,
                scale=sc,
                lower=_q(lower, _Q8),
                upper=_q(upper, _Q8),
                half_width=_q(hw, _Q8),
                nonconformity_score=_q(score, _Q8),
                covered=covered,
                err_t=err_t,
                alpha_t=_q(alpha_curr, _Q6),
                alpha_next=_q(alpha_next, _Q6),
                empirical_coverage=emp_cov,
                target_coverage=_q(_ONE - self.config.alpha, _Q6),
                conformal_uncertainty_ratio=ratio,
                recommended_size_multiplier=mult,
                risk_reduction_blocked=False,
                halt_flatten_always_allowed=True,
            )

    def apply_size_multiplier(
        self,
        target_notional: Decimal | float | int | str,
        current_notional: Decimal | float | int | str = Decimal("0"),
        *,
        multiplier: Decimal | float | int | str | None = None,
        action: str | None = None,
    ) -> dict[str, Any]:
        """Apply sizing multiplier ONLY to risk-increasing exposure.

        Hard invariant: Risk reductions, `HALT`, and `FLATTEN` are NEVER blocked or
        attenuated (`applied_multiplier = Decimal("1.0000")`, `blocked = False`).
        """
        target = _parse_decimal(target_notional, "target_notional")
        current = _parse_decimal(current_notional, "current_notional")
        mult = self._last_multiplier if multiplier is None else _clip_dec(
            _parse_decimal(multiplier, "multiplier", positive=True),
            self.config.min_size_multiplier,
            self.config.max_size_multiplier,
        )
        act_norm = "" if action is None else str(action).strip().upper()

        with localcontext(_CALC_CONTEXT):
            # Explicit HALT / FLATTEN / REDUCE actions ALWAYS pass through unmodified.
            if act_norm in _RISK_REDUCTION_ACTIONS:
                effective = _ZERO if act_norm in ("HALT", "FLATTEN") else target
                return {
                    "effective_target_notional": _q(effective, _Q4),
                    "applied_multiplier": _q(_ONE, _Q4),
                    "is_risk_reduction": True,
                    "blocked": False,
                    "action": act_norm,
                }

            # Same-sign move strictly toward zero (or flat to zero): pure risk reduction.
            if target == _ZERO or (
                current != _ZERO
                and ((current > _ZERO and _ZERO <= target <= current) or (current < _ZERO and current <= target <= _ZERO))
            ):
                return {
                    "effective_target_notional": _q(target, _Q4),
                    "applied_multiplier": _q(_ONE, _Q4),
                    "is_risk_reduction": True,
                    "blocked": False,
                    "action": "RISK_REDUCTION",
                }

            # Sign flip across zero: closing leg passes in full; only new opposing exposure is scaled.
            if current != _ZERO and ((current > _ZERO and target < _ZERO) or (current < _ZERO and target > _ZERO)):
                effective = target * mult
                return {
                    "effective_target_notional": _q(effective, _Q4),
                    "applied_multiplier": _q(mult, _Q4),
                    "is_risk_reduction": False,
                    "close_leg_unblocked": True,
                    "blocked": False,
                    "action": "FLIP_SCALED_NEW_LEG",
                }

            # Pure risk expansion (from zero or adding in same direction): scale only incremental risk.
            delta = target - current
            effective = current + delta * mult
            return {
                "effective_target_notional": _q(effective, _Q4),
                "applied_multiplier": _q(mult, _Q4),
                "is_risk_reduction": False,
                "blocked": False,
                "action": "RISK_EXPANSION_SCALED",
            }


# --------------------------------------------------------------------------- 3. Multi-Stream Joint Early-Warning Fusion

def _default_stream_track(stream_name: str) -> tuple[BOCPDDetector | PoissonBOCPD, AdaptiveConformalSizer]:
    """Domain-calibrated fixed causal priors for each of the 5 APEX telemetry streams."""
    if stream_name == "btc_return":
        # Hourly/daily BTC returns (~1.5% scale); NIG Student-t predictive.
        det = BOCPDDetector(
            BOCPDConfig(
                mu0=Decimal("0"),
                kappa0=Decimal("0.25"),
                alpha0=Decimal("1.5"),
                beta0=Decimal("0.0003375"),  # beta0 / alpha0 = (0.015)^2
                hazard=HazardConfig(kind="constant", hazard_lambda=Decimal("60")),
                max_run_length=250,
                short_run_window=5,
            )
        )
        conf = AdaptiveConformalSizer(
            AdaptiveConformalConfig(alpha=Decimal("0.10"), gamma=Decimal("0.05"), window_size=100, initial_half_width=Decimal("0.025"))
        )
        return det, conf

    if stream_name == "funding_dispersion":
        # Cross-sectional annualized funding dispersion (bp scale, ~10 bp baseline std).
        det = BOCPDDetector(
            BOCPDConfig(
                mu0=Decimal("10"),
                kappa0=Decimal("0.25"),
                alpha0=Decimal("1.5"),
                beta0=Decimal("150"),  # beta0 / alpha0 = 10^2
                hazard=HazardConfig(kind="constant", hazard_lambda=Decimal("60")),
                max_run_length=250,
                short_run_window=5,
            )
        )
        conf = AdaptiveConformalSizer(
            AdaptiveConformalConfig(alpha=Decimal("0.10"), gamma=Decimal("0.05"), window_size=100, initial_half_width=Decimal("15"))
        )
        return det, conf

    if stream_name == "box_rate_stress_r2":
        # R2 SPX/Deribit box-over-T-bill spread in bp (NY Fed baseline ~35 bp, stress >= 100 bp, crisis >= 130 bp).
        det = BOCPDDetector(
            BOCPDConfig(
                mu0=Decimal("35"),
                kappa0=Decimal("0.25"),
                alpha0=Decimal("1.5"),
                beta0=Decimal("600"),  # beta0 / alpha0 = 20^2
                hazard=HazardConfig(kind="constant", hazard_lambda=Decimal("80")),
                max_run_length=250,
                short_run_window=5,
            )
        )
        conf = AdaptiveConformalSizer(
            AdaptiveConformalConfig(alpha=Decimal("0.10"), gamma=Decimal("0.05"), window_size=100, initial_half_width=Decimal("25"))
        )
        return det, conf

    if stream_name == "onchain_velocity_g2":
        # G2 discrete on-chain burst event count per bar (unlock inflows, miner stress, mints, reserve drains).
        det = PoissonBOCPD(
            PoissonBOCPDConfig(
                alpha0=Decimal("1.5"),
                beta0=Decimal("1.0"),
                hazard=HazardConfig(kind="constant", hazard_lambda=Decimal("50")),
                max_run_length=250,
                short_run_window=5,
            )
        )
        conf = AdaptiveConformalSizer(
            AdaptiveConformalConfig(alpha=Decimal("0.10"), gamma=Decimal("0.05"), window_size=100, initial_half_width=Decimal("3"))
        )
        return det, conf

    if stream_name == "liq_intensity_o2":
        # O2 discrete liquidation cascade cluster trigger count per bar.
        det = PoissonBOCPD(
            PoissonBOCPDConfig(
                alpha0=Decimal("1.0"),
                beta0=Decimal("1.0"),
                hazard=HazardConfig(kind="constant", hazard_lambda=Decimal("50")),
                max_run_length=250,
                short_run_window=5,
            )
        )
        conf = AdaptiveConformalSizer(
            AdaptiveConformalConfig(alpha=Decimal("0.10"), gamma=Decimal("0.05"), window_size=100, initial_half_width=Decimal("2.5"))
        )
        return det, conf

    raise BOCPDInputError("unknown_stream", "stream_name", stream_name)


@dataclass(frozen=True)
class SleeveGuidance:
    """Per-sleeve causal sizing & stop-width advisory output."""

    sleeve: str
    regime_state: str
    sleeve_stress: Decimal
    recommended_size_multiplier: Decimal
    stop_width_multiplier: Decimal
    dominant_stream: str
    new_entries_allowed: bool
    risk_reductions_allowed: bool = True
    halt_flatten_blocked: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "sleeve": self.sleeve,
            "regime_state": self.regime_state,
            "sleeve_stress": _fmt(self.sleeve_stress, _Q6),
            "recommended_size_multiplier": _fmt(self.recommended_size_multiplier, _Q4),
            "stop_width_multiplier": _fmt(self.stop_width_multiplier, _Q4),
            "dominant_stream": self.dominant_stream,
            "new_entries_allowed": self.new_entries_allowed,
            "risk_reductions_allowed": self.risk_reductions_allowed,
            "halt_flatten_blocked": self.halt_flatten_blocked,
        }


@dataclass(frozen=True)
class MultiStreamStep:
    """Synchronized 5-stream BOCPD + Adaptive Conformal fusion step output."""

    t: int
    joint_early_warning_index: Decimal
    joint_regime_state: str
    severity: str
    recommended_size_multiplier: Decimal
    alert_streams: tuple[str, ...]
    trigger_streams: tuple[str, ...]
    stream_bocpd: dict[str, BOCPDUpdate]
    stream_conformal: dict[str, ConformalUpdate]
    stream_stress: dict[str, Decimal]
    sleeve_guidance: dict[str, SleeveGuidance]

    def to_dict(self) -> dict[str, Any]:
        return {
            "t": self.t,
            "joint_early_warning_index": _fmt(self.joint_early_warning_index, _Q6),
            "joint_regime_state": self.joint_regime_state,
            "severity": self.severity,
            "recommended_size_multiplier": _fmt(self.recommended_size_multiplier, _Q4),
            "alert_streams": list(self.alert_streams),
            "trigger_streams": list(self.trigger_streams),
            "streams": {
                name: {
                    "model": "gamma_poisson" if name in COUNT_STREAMS else "nig_student_t",
                    "fusion_weight": _fmt(STREAM_FUSION_WEIGHTS[name], _Q4),
                    "stream_stress": _fmt(self.stream_stress[name], _Q6),
                    "bocpd": self.stream_bocpd[name].to_dict(),
                    "conformal": self.stream_conformal[name].to_dict(),
                }
                for name in APEX_STREAMS
            },
            "sleeves": {sleeve: self.sleeve_guidance[sleeve].to_dict() for sleeve in APEX_SLEEVES},
        }


class MultiStreamRegimeSentinel:
    """Synchronized 5-stream BOCPD + Adaptive Conformal early-warning fusion engine."""

    def __init__(self, *, stabilization_bars: int = 10) -> None:
        self._stabilization_bars = _parse_int(stabilization_bars, "stabilization_bars", minimum=0, maximum=1_000)
        self.reset()

    def reset(self) -> None:
        self._step: int = 0
        self._last_joint_trigger: int | None = None
        self._detectors: dict[str, BOCPDDetector | PoissonBOCPD] = {}
        self._conformals: dict[str, AdaptiveConformalSizer] = {}
        for name in APEX_STREAMS:
            det, conf = _default_stream_track(name)
            self._detectors[name] = det
            self._conformals[name] = conf
        self._last_step: MultiStreamStep | None = None

    @property
    def step_count(self) -> int:
        return self._step

    @property
    def detectors(self) -> dict[str, BOCPDDetector | PoissonBOCPD]:
        return dict(self._detectors)

    @property
    def conformals(self) -> dict[str, AdaptiveConformalSizer]:
        return dict(self._conformals)

    def _validate_observations(self, observations: Mapping[str, object]) -> dict[str, Decimal | int]:
        if not isinstance(observations, Mapping):
            raise BOCPDInputError("invalid_observations_mapping", "observations")
        unknown = sorted(set(observations.keys()) - set(APEX_STREAMS))
        if unknown:
            raise BOCPDInputError("unknown_streams", "observations", ",".join(unknown))
        missing = [s for s in APEX_STREAMS if s not in observations]
        if missing:
            raise BOCPDInputError("missing_streams", "observations", ",".join(missing))
        parsed: dict[str, Decimal | int] = {}
        for name in APEX_STREAMS:
            val = observations[name]
            if name in COUNT_STREAMS:
                parsed[name] = _parse_int(val, name, minimum=0, maximum=_MAX_POISSON_COUNT)
            else:
                parsed[name] = _parse_decimal(val, name)
        return parsed

    def step(self, observations: Mapping[str, object]) -> MultiStreamStep:
        """Atomically validate and advance all 5 BOCPD + Conformal tracks by one bar."""
        # Validate ALL 5 streams first so a rejected input never partially mutates state.
        parsed = self._validate_observations(observations)

        bocpd_out: dict[str, BOCPDUpdate] = {}
        conf_out: dict[str, ConformalUpdate] = {}
        stream_stress: dict[str, Decimal] = {}

        with localcontext(_CALC_CONTEXT):
            for name in APEX_STREAMS:
                det = self._detectors[name]
                conf = self._conformals[name]
                obs = parsed[name]
                # Strictly causal 1-step-ahead prediction BEFORE updating detector with obs.
                pred_mean, pred_std = det.predict_next()
                b_upd = det.update(obs)
                c_upd = conf.update(y_true=Decimal(obs), y_pred=pred_mean, scale=pred_std)
                bocpd_out[name] = b_upd
                conf_out[name] = c_upd

                # Map conformal size haircut [0.15, 1.00] onto [0, 1] stress scale.
                conf_stress = (_ONE - c_upd.recommended_size_multiplier) / Decimal("0.85")
                s_val = _clip_dec(Decimal("0.65") * b_upd.regime_shock_score + Decimal("0.35") * conf_stress, _ZERO, _ONE)
                stream_stress[name] = _q(s_val, _Q6)

            self._step += 1

            weighted_mean = sum(
                (STREAM_FUSION_WEIGHTS[name] * stream_stress[name] for name in APEX_STREAMS),
                _ZERO,
            )
            peak_stress = max(stream_stress.values())
            alert_streams = tuple(
                name
                for name in APEX_STREAMS
                if bocpd_out[name].regime_state in (STATE_TRANSITION_WATCH, STATE_CHANGEPOINT_TRIGGER)
                or stream_stress[name] >= Decimal("0.35")
            )
            trigger_streams = tuple(
                name
                for name in APEX_STREAMS
                if bocpd_out[name].regime_state == STATE_CHANGEPOINT_TRIGGER
            )
            sync_count = max(0, len(alert_streams) - 1)
            coincidence_bonus = _clip_dec(
                (Decimal(sync_count) / Decimal("4")) * Decimal("0.25"),
                _ZERO,
                Decimal("0.25"),
            )
            joint_index = _q(
                _clip_dec(Decimal("0.55") * weighted_mean + Decimal("0.35") * peak_stress + coincidence_bonus, _ZERO, _ONE),
                _Q6,
            )

            any_stabilizing = any(bocpd_out[name].regime_state == STATE_POST_SHOCK_STABILIZING for name in APEX_STREAMS)
            if (
                joint_index >= Decimal("0.55")
                or len(trigger_streams) >= 2
                or (len(trigger_streams) >= 1 and peak_stress >= Decimal("0.80"))
            ):
                joint_state = STATE_CHANGEPOINT_TRIGGER
                self._last_joint_trigger = self._step
            elif (
                (self._last_joint_trigger is not None and 0 < self._step - self._last_joint_trigger <= self._stabilization_bars)
                or any_stabilizing
            ):
                joint_state = STATE_POST_SHOCK_STABILIZING
            elif joint_index >= Decimal("0.28") or len(alert_streams) >= 1:
                joint_state = STATE_TRANSITION_WATCH
            else:
                joint_state = STATE_STABLE

            severity = _severity_for_state(joint_state)

            # Per-sleeve causal sizing & stop-width guidance.
            sleeve_guidance: dict[str, SleeveGuidance] = {}
            for sleeve in APEX_SLEEVES:
                weights = SLEEVE_STREAM_WEIGHTS[sleeve]
                s_weighted = sum((weights[n] * stream_stress[n] for n in APEX_STREAMS), _ZERO)
                s_stress = _q(_clip_dec(Decimal("0.65") * s_weighted + Decimal("0.35") * joint_index, _ZERO, _ONE), _Q6)
                w_conf_mult = sum((weights[n] * conf_out[n].recommended_size_multiplier for n in APEX_STREAMS), _ZERO)
                shock_mult = _ONE - Decimal("0.85") * s_stress
                size_mult = _q(_clip_dec(min(w_conf_mult, shock_mult), MIN_SIZE_MULTIPLIER, MAX_SIZE_MULTIPLIER), _Q4)

                w_unc = sum((weights[n] * conf_out[n].conformal_uncertainty_ratio for n in APEX_STREAMS), _ZERO)
                stop_raw = _ONE + Decimal("0.75") * s_stress + Decimal("0.25") * max(_ZERO, w_unc - _ONE)
                stop_mult = _q(_clip_dec(stop_raw, MIN_STOP_WIDTH_MULTIPLIER, MAX_STOP_WIDTH_MULTIPLIER), _Q4)

                dom_stream = max(APEX_STREAMS, key=lambda n: (weights[n] * stream_stress[n], stream_stress[n]))
                if s_stress >= Decimal("0.55") or joint_state == STATE_CHANGEPOINT_TRIGGER:
                    sl_state = STATE_CHANGEPOINT_TRIGGER
                elif joint_state == STATE_POST_SHOCK_STABILIZING:
                    sl_state = STATE_POST_SHOCK_STABILIZING
                elif s_stress >= Decimal("0.28") or joint_state == STATE_TRANSITION_WATCH:
                    sl_state = STATE_TRANSITION_WATCH
                else:
                    sl_state = STATE_STABLE

                # Severe acute regime break pauses fresh risk additions; risk reductions ALWAYS stay allowed.
                new_entries_ok = not (sl_state == STATE_CHANGEPOINT_TRIGGER and s_stress >= Decimal("0.75"))
                sleeve_guidance[sleeve] = SleeveGuidance(
                    sleeve=sleeve,
                    regime_state=sl_state,
                    sleeve_stress=s_stress,
                    recommended_size_multiplier=size_mult,
                    stop_width_multiplier=stop_mult,
                    dominant_stream=dom_stream,
                    new_entries_allowed=new_entries_ok,
                    risk_reductions_allowed=True,
                    halt_flatten_blocked=False,
                )

            joint_mult = sleeve_guidance["master_fund"].recommended_size_multiplier

        result = MultiStreamStep(
            t=self._step,
            joint_early_warning_index=joint_index,
            joint_regime_state=joint_state,
            severity=severity,
            recommended_size_multiplier=joint_mult,
            alert_streams=alert_streams,
            trigger_streams=trigger_streams,
            stream_bocpd=bocpd_out,
            stream_conformal=conf_out,
            stream_stress=stream_stress,
            sleeve_guidance=sleeve_guidance,
        )
        self._last_step = result
        return result

    def run_streams(self, streams: Mapping[str, Sequence[object]]) -> list[MultiStreamStep]:
        """Run synchronized multi-stream observations bar-by-bar from oldest to newest."""
        if not isinstance(streams, Mapping) or not streams:
            raise BOCPDInputError("empty_streams", "streams")
        unknown = sorted(set(streams.keys()) - set(APEX_STREAMS))
        if unknown:
            raise BOCPDInputError("unknown_streams", "streams", ",".join(unknown))
        missing = [s for s in APEX_STREAMS if s not in streams]
        if missing:
            raise BOCPDInputError("missing_streams", "streams", ",".join(missing))

        lengths: dict[str, int] = {}
        series_lists: dict[str, list[object]] = {}
        for name in APEX_STREAMS:
            seq = streams[name]
            if isinstance(seq, (str, bytes)) or not isinstance(seq, Sequence):
                raise BOCPDInputError("invalid_stream_series", name)
            items = list(seq)
            if not items:
                raise BOCPDInputError("empty_stream_series", name)
            lengths[name] = len(items)
            series_lists[name] = items

        unique_lens = set(lengths.values())
        if len(unique_lens) != 1:
            raise BOCPDInputError("unequal_stream_lengths", "streams", str(sorted(lengths.items())))

        n_bars = next(iter(unique_lens))
        # Pre-validate all bars up front so an invalid tail element never partially mutates state on rejection.
        validated_bars: list[dict[str, Decimal | int]] = []
        for idx in range(n_bars):
            frame = {name: series_lists[name][idx] for name in APEX_STREAMS}
            validated_bars.append(self._validate_observations(frame))

        return [self.step(bar) for bar in validated_bars]


def _severity_for_state(state: str) -> str:
    if state == STATE_STABLE:
        return "OK"
    if state in (STATE_TRANSITION_WATCH, STATE_POST_SHOCK_STABILIZING):
        return "WARN"
    return "CRIT"


# --------------------------------------------------------------------------- 4. Offline synthetic fixtures

SYNTHETIC_SCENARIOS: tuple[str, ...] = (
    "CALM_STATIONARY",
    "SHOCK_TRANSITION",
    "POST_SHOCK_RECOVERY",
)


def _deterministic_normal(rng: random.Random) -> float:
    """Irwin-Hall N(0, 1) draw from pure integers (bit-identical across platforms)."""
    scale = float(1 << 24)
    return sum(rng.getrandbits(24) / scale for _ in range(12)) - 6.0


def _deterministic_poisson(rng: random.Random, rate: float) -> int:
    """Knuth exact Poisson(rate) sampler from deterministic uniform draws."""
    limit = math.exp(-rate)
    k = 0
    prod = 1.0
    while True:
        k += 1
        prod *= (rng.getrandbits(53) + 1.0) / float((1 << 53) + 1)
        if prod <= limit:
            return k - 1


def synthetic_multistream_fixture(
    scenario: str = "SHOCK_TRANSITION",
    *,
    n_bars: int = 120,
    shock_at: int | None = None,
    fixture_id: int = 31,
) -> dict[str, list[Decimal | int]]:
    """Deterministic offline 5-stream telemetry fixture (zero network, zero wall-clock)."""
    if scenario not in SYNTHETIC_SCENARIOS:
        raise BOCPDInputError("unknown_scenario", "scenario", scenario)
    n = _parse_int(n_bars, "n_bars", minimum=12, maximum=5_000)
    if shock_at is None:
        if scenario == "POST_SHOCK_RECOVERY":
            s_at = max(5, n - 18)
        else:
            s_at = max(5, n - 4)
    else:
        s_at = _parse_int(shock_at, "shock_at", minimum=5, maximum=n - 1)
    fid = _parse_int(fixture_id, "fixture_id", minimum=0, maximum=100_000)

    rng = random.Random(fid * 1009 + SYNTHETIC_SCENARIOS.index(scenario))
    btc_ret: list[Decimal] = []
    fund_disp: list[Decimal] = []
    box_r2: list[Decimal] = []
    g2_vel: list[int] = []
    o2_liq: list[int] = []

    for t in range(n):
        if scenario == "CALM_STATIONARY":
            in_shock = False
            post_calm = False
        elif scenario == "SHOCK_TRANSITION":
            in_shock = (t >= s_at)
            post_calm = False
        else:  # POST_SHOCK_RECOVERY
            in_shock = (s_at <= t < min(n, s_at + 6))
            post_calm = (t >= min(n, s_at + 6))

        if in_shock:
            r_val = -0.045 + 0.030 * _deterministic_normal(rng)
            f_val = 75.0 + 18.0 * _deterministic_normal(rng)
            b_val = 142.0 + 14.0 * _deterministic_normal(rng)
            g_cnt = _deterministic_poisson(rng, 7.5)
            o_cnt = _deterministic_poisson(rng, 8.0)
        elif post_calm:
            r_val = 0.0005 + 0.008 * _deterministic_normal(rng)
            f_val = 11.0 + 3.0 * _deterministic_normal(rng)
            b_val = 36.0 + 5.0 * _deterministic_normal(rng)
            g_cnt = _deterministic_poisson(rng, 1.3)
            o_cnt = _deterministic_poisson(rng, 0.9)
        else:
            r_val = 0.0005 + 0.008 * _deterministic_normal(rng)
            f_val = 10.0 + 3.0 * _deterministic_normal(rng)
            b_val = 34.0 + 5.0 * _deterministic_normal(rng)
            g_cnt = _deterministic_poisson(rng, 1.2)
            o_cnt = _deterministic_poisson(rng, 0.8)

        btc_ret.append(_q(_dec_from_float(r_val, "btc_return"), _Q6))
        fund_disp.append(_q(_dec_from_float(max(0.0, f_val), "funding_dispersion"), _Q4))
        box_r2.append(_q(_dec_from_float(max(0.0, b_val), "box_rate_stress_r2"), _Q4))
        g2_vel.append(g_cnt)
        o2_liq.append(o_cnt)

    return {
        "btc_return": btc_ret,
        "funding_dispersion": fund_disp,
        "box_rate_stress_r2": box_r2,
        "onchain_velocity_g2": g2_vel,
        "liq_intensity_o2": o2_liq,
    }


# --------------------------------------------------------------------------- 5. Viewer-safe Snapshot Builder & Verifier

_STATE_STREAM_CANDIDATES: tuple[str, ...] = (
    "bocpd_conformal_streams.json",
    "bocpd_streams.json",
    "telemetry_streams.json",
)


def _load_streams_from_state_dir(state_dir: Path | str) -> tuple[dict[str, Any] | None, int | None, list[dict[str, str]]]:
    """Read-only, symlink-safe local JSON loader from `state_dir` (never leaks paths in rejections)."""
    try:
        base = Path(state_dir).resolve(strict=True)
    except (OSError, ValueError):
        return None, None, [{"reason": "state_dir_unavailable", "field": "state_dir"}]
    if not base.is_dir():
        return None, None, [{"reason": "state_dir_not_directory", "field": "state_dir"}]

    for rel_name in _STATE_STREAM_CANDIDATES:
        candidate = base / rel_name
        if not candidate.exists():
            continue
        if candidate.is_symlink():
            return None, None, [{"reason": "symlink_rejected", "field": "state_dir"}]
        try:
            resolved = candidate.resolve(strict=True)
            resolved.relative_to(base)
        except (OSError, ValueError):
            return None, None, [{"reason": "path_escape_rejected", "field": "state_dir"}]
        try:
            raw = json.loads(resolved.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            return None, None, [{"reason": "state_file_corrupt", "field": "state_dir"}]
        if not isinstance(raw, Mapping):
            return None, None, [{"reason": "state_payload_not_object", "field": "state_dir"}]
        streams_obj = raw.get("streams", raw)
        ts_val = raw.get("last_bar_ts_ms")
        last_ts = None
        if ts_val is not None:
            try:
                last_ts = _check_ts_ms(ts_val, "last_bar_ts_ms")
            except BOCPDInputError as exc:
                return None, None, [{"reason": exc.reason, "field": "last_bar_ts_ms"}]
        if not isinstance(streams_obj, Mapping):
            return None, None, [{"reason": "state_streams_not_object", "field": "streams"}]
        return dict(streams_obj), last_ts, []

    return None, None, [{"reason": "state_dir_missing_streams", "field": "state_dir"}]


def _fail_closed_snapshot(
    now_ms: int,
    data_source: str,
    rejections: list[dict[str, str]],
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "schema": SCHEMA,
        "paper_shadow_only": True,
        "live_order_capable": False,
        "execution_mode": EXECUTION_MODE,
        "now_ms": now_ms,
        "data_source": data_source,
        "fail_closed": True,
        "severity": "CRIT",
        "joint_early_warning_index": _fmt(_ONE, _Q6),
        "joint_regime_state": STATE_UNDETERMINED,
        "recommended_size_multiplier": _fmt(MIN_SIZE_MULTIPLIER, _Q4),
        "risk_reduction_blocked": False,
        "halt_flatten_always_allowed": True,
        "bars_processed": 0,
        "alert_streams": [],
        "trigger_streams": [],
        "streams": {},
        "sleeves": {
            sleeve: SleeveGuidance(
                sleeve=sleeve,
                regime_state=STATE_UNDETERMINED,
                sleeve_stress=_ONE,
                recommended_size_multiplier=MIN_SIZE_MULTIPLIER,
                stop_width_multiplier=MAX_STOP_WIDTH_MULTIPLIER,
                dominant_stream="none",
                new_entries_allowed=False,
                risk_reductions_allowed=True,
                halt_flatten_blocked=False,
            ).to_dict()
            for sleeve in APEX_SLEEVES
        },
        "rejections": rejections,
    }
    return {**body, "snapshot_sha256": _digest(body)}


def build_bocpd_conformal_snapshot(
    streams: Mapping[str, Sequence[object]] | None = None,
    state_dir: Path | str | None = None,
    *,
    now_ms: int | None = None,
    last_bar_ts_ms: int | None = None,
    max_age_ms: int = DEFAULT_MAX_AGE_MS,
    scenario: str = "SHOCK_TRANSITION",
) -> dict[str, Any]:
    """Build a viewer-safe, secret-free canonical JSON snapshot for `intel_aggregator` / Control Center v21.12.0.

    - When `streams` is provided: validates and runs synchronized 5-stream BOCPD + Conformal fusion.
    - When `streams` is None and `state_dir` is provided: loads offline stream JSON from `state_dir`
      (read-only, symlink-safe) and fails closed if missing or corrupt.
    - When both `streams` and `state_dir` are None: runs the deterministic offline synthetic fixture
      (`data_source = "OFFLINE_SYNTHETIC_SAMPLE"`, zero network, fixed deterministic clock).
    - Fails closed (`fail_closed = True`, `recommended_size_multiplier = "0.1500"`, `severity = "CRIT"`)
      on empty, missing, stale, future-dated, `NaN`/`Inf`/`bool`, or malformed inputs.
    """
    try:
        resolved_now = SAMPLE_NOW_MS if now_ms is None else _check_ts_ms(now_ms, "now_ms")
        resolved_max_age = _parse_int(max_age_ms, "max_age_ms", minimum=0, maximum=365 * 86_400_000)
    except BOCPDInputError as exc:
        return _fail_closed_snapshot(SAMPLE_NOW_MS, "INVALID_CLOCK", [{"reason": exc.reason, "field": exc.field or "clock"}])

    resolved_last_ts = last_bar_ts_ms
    if streams is not None:
        data_source = "SUPPLIED_STREAMS"
        active_streams: Any = streams
    elif state_dir is not None:
        data_source = "STATE_DIR_OFFLINE"
        loaded, file_ts, load_rej = _load_streams_from_state_dir(state_dir)
        if load_rej or loaded is None:
            return _fail_closed_snapshot(resolved_now, data_source, load_rej)
        active_streams = loaded
        if resolved_last_ts is None:
            resolved_last_ts = file_ts
    else:
        data_source = "OFFLINE_SYNTHETIC_SAMPLE"
        try:
            active_streams = synthetic_multistream_fixture(scenario=scenario)
        except BOCPDInputError as exc:
            return _fail_closed_snapshot(resolved_now, data_source, [{"reason": exc.reason, "field": exc.field or "scenario"}])

    if resolved_last_ts is not None:
        try:
            ts_checked = _check_ts_ms(resolved_last_ts, "last_bar_ts_ms")
        except BOCPDInputError as exc:
            return _fail_closed_snapshot(resolved_now, data_source, [{"reason": exc.reason, "field": "last_bar_ts_ms"}])
        if ts_checked > resolved_now:
            return _fail_closed_snapshot(resolved_now, data_source, [{"reason": "future_bar_timestamp", "field": "last_bar_ts_ms"}])
        if resolved_now - ts_checked > resolved_max_age:
            return _fail_closed_snapshot(resolved_now, data_source, [{"reason": "stale_telemetry", "field": "last_bar_ts_ms"}])

    sentinel = MultiStreamRegimeSentinel()
    try:
        history = sentinel.run_streams(active_streams)
    except (BOCPDInputError, BOCPDNumericalError, ValueError, TypeError) as exc:
        reason = exc.reason if isinstance(exc, BOCPDInputError) else "evaluation_failed"
        fld = (exc.field or "streams") if isinstance(exc, BOCPDInputError) else "streams"
        return _fail_closed_snapshot(resolved_now, data_source, [{"reason": reason, "field": fld}])

    latest = history[-1]
    latest_dict = latest.to_dict()
    body: dict[str, Any] = {
        "schema": SCHEMA,
        "paper_shadow_only": True,
        "live_order_capable": False,
        "execution_mode": EXECUTION_MODE,
        "now_ms": resolved_now,
        "data_source": data_source,
        "fail_closed": False,
        "severity": latest.severity,
        "joint_early_warning_index": latest_dict["joint_early_warning_index"],
        "joint_regime_state": latest.joint_regime_state,
        "recommended_size_multiplier": latest_dict["recommended_size_multiplier"],
        "risk_reduction_blocked": False,
        "halt_flatten_always_allowed": True,
        "bars_processed": latest.t,
        "alert_streams": latest_dict["alert_streams"],
        "trigger_streams": latest_dict["trigger_streams"],
        "streams": latest_dict["streams"],
        "sleeves": latest_dict["sleeves"],
        "rejections": [],
    }
    return {**body, "snapshot_sha256": _digest(body)}


def is_viewer_safe_snapshot(doc: Mapping[str, Any]) -> bool:
    """Audit that a snapshot tree contains zero floats, forbidden keys, URLs, wallet addresses, or secrets."""
    if not isinstance(doc, Mapping):
        return False

    def _walk(node: Any, parent_key: str = "") -> bool:
        if isinstance(node, Mapping):
            for k, v in node.items():
                if type(k) is not str:
                    return False
                norm = re.sub(r"[^a-z0-9]", "", k.casefold())
                if norm in _FORBIDDEN_KEY_TOKENS:
                    return False
                if not _walk(v, k):
                    return False
            return True
        if isinstance(node, list):
            return all(_walk(item, parent_key) for item in node)
        if node is None or isinstance(node, (bool, int)):
            return True
        if isinstance(node, str):
            if parent_key in ("snapshot_sha256", "prefix_sha256", "baseline_prefix_sha256"):
                return bool(_HASH64_RE.fullmatch(node))
            if _HEX_ADDRESS_RE.search(node) or _LONG_HEX_RE.search(node):
                return False
            if _URL_RE.search(node) or _SECRET_VAL_RE.search(node):
                return False
            return True
        # Reject raw floats, arbitrary objects, bytes, etc.
        return False

    return _walk(doc)


def verify_bocpd_conformal_snapshot(doc: Mapping[str, Any]) -> bool:
    """Verify schema, paper-only markers, viewer safety, sizing bounds, and constant-time SHA-256."""
    if not isinstance(doc, Mapping):
        return False
    if doc.get("schema") != SCHEMA:
        return False
    if doc.get("paper_shadow_only") is not True or doc.get("live_order_capable") is not False:
        return False
    if doc.get("execution_mode") != EXECUTION_MODE:
        return False
    if doc.get("joint_regime_state") not in ALL_SNAPSHOT_STATES:
        return False
    if doc.get("risk_reduction_blocked") is not False or doc.get("halt_flatten_always_allowed") is not True:
        return False
    if not is_viewer_safe_snapshot(doc):
        return False

    claimed = doc.get("snapshot_sha256")
    if not isinstance(claimed, str) or not _HASH64_RE.fullmatch(claimed):
        return False
    try:
        mult = Decimal(str(doc.get("recommended_size_multiplier")))
        if not (MIN_SIZE_MULTIPLIER <= mult <= MAX_SIZE_MULTIPLIER):
            return False
        body = {k: v for k, v in doc.items() if k != "snapshot_sha256"}
        expected = _digest(body)
    except (InvalidOperation, TypeError, ValueError):
        return False
    return hmac.compare_digest(claimed, expected)


# --------------------------------------------------------------------------- 6. Causal Lookahead-Shuffling Proof

def _encode_single_stream_trace(
    series: Sequence[object],
    *,
    model: str,
    bocpd_cfg: BOCPDConfig | PoissonBOCPDConfig | None,
    conformal_cfg: AdaptiveConformalConfig | None,
) -> list[bytes]:
    if model == "poisson":
        det: BOCPDDetector | PoissonBOCPD = PoissonBOCPD(bocpd_cfg if isinstance(bocpd_cfg, PoissonBOCPDConfig) else None)
    elif model == "nig":
        det = BOCPDDetector(bocpd_cfg if isinstance(bocpd_cfg, BOCPDConfig) else None)
    else:
        raise BOCPDInputError("invalid_model", "model", model)
    conf = AdaptiveConformalSizer(conformal_cfg)
    encoded: list[bytes] = []
    for obs in series:
        pred_mean, pred_std = det.predict_next()
        b_upd = det.update(obs)  # type: ignore[arg-type]
        c_upd = conf.update(y_true=Decimal(str(obs)) if not isinstance(obs, Decimal) else obs, y_pred=pred_mean, scale=pred_std)
        payload = canonical_json({"bocpd": b_upd.to_dict(), "conformal": c_upd.to_dict()})
        encoded.append(payload.encode("utf-8"))
    return encoded


def _encode_multistream_trace(streams: Mapping[str, Sequence[object]]) -> list[bytes]:
    sentinel = MultiStreamRegimeSentinel()
    steps = sentinel.run_streams(streams)
    return [canonical_json(step.to_dict()).encode("utf-8") for step in steps]


def _prefix_sha256(encoded_prefix: Sequence[bytes]) -> str:
    h = hashlib.sha256()
    for item in encoded_prefix:
        h.update(len(item).to_bytes(4, "big"))
        h.update(item)
    return h.hexdigest()


def _mutate_single_suffix(suffix: list[object], *, model: str, rng: random.Random) -> dict[str, list[object]]:
    shuffled = list(suffix)
    rng.shuffle(shuffled)
    if model == "poisson":
        shocked = [int(_parse_int(v, "count", minimum=0)) * 7 + 19 for v in suffix]
        inverted = [max(0, 25 - int(_parse_int(v, "count", minimum=0))) for v in suffix]
    else:
        shocked = [_parse_decimal(v, "obs") * Decimal("15") + Decimal("3.5") for v in suffix]
        inverted = [-_parse_decimal(v, "obs") for v in suffix]
    return {
        "truncate": [],
        "shuffle": shuffled,
        "reverse": list(reversed(suffix)),
        "shock_spike": shocked,
        "invert": inverted,
    }


def verify_bocpd_prefix_causality(
    data: Mapping[str, Sequence[object]] | Sequence[object],
    *,
    cuts: Sequence[int] | None = None,
    seed: int = 0,
    model: str = "auto",
    bocpd_config: BOCPDConfig | PoissonBOCPDConfig | None = None,
    conformal_config: AdaptiveConformalConfig | None = None,
) -> dict[str, Any]:
    """Prove strict `prefix_sha256` invariance when future suffix bars are arbitrarily mutated/shuffled.

    Supports both:
    - Single stream (`Sequence` of observations) with `model in {"nig", "poisson", "auto"}`, and
    - Synchronized 5-stream dict (`Mapping` over `APEX_STREAMS`).
    """
    is_multi = isinstance(data, Mapping)
    if is_multi:
        sentinel_probe = MultiStreamRegimeSentinel()
        baseline_steps = sentinel_probe.run_streams(data)
        n_total = len(baseline_steps)
        baseline_encoded = [canonical_json(step.to_dict()).encode("utf-8") for step in baseline_steps]
        raw_streams = {name: list(data[name]) for name in APEX_STREAMS}
    else:
        if isinstance(data, (str, bytes)) or not isinstance(data, Sequence):
            raise BOCPDInputError("invalid_data", "data")
        items = list(data)
        n_total = len(items)
        if n_total < 2:
            raise BOCPDInputError("insufficient_length_for_causality_proof", "data")
        resolved_model = model
        if resolved_model == "auto":
            resolved_model = "poisson" if isinstance(bocpd_config, PoissonBOCPDConfig) else "nig"
        baseline_encoded = _encode_single_stream_trace(
            items,
            model=resolved_model,
            bocpd_cfg=bocpd_config,
            conformal_cfg=conformal_config,
        )

    if n_total < 2:
        raise BOCPDInputError("insufficient_length_for_causality_proof", "data")

    if cuts is None:
        default_cuts = sorted({max(1, n_total // 4), max(1, n_total // 2), max(1, (3 * n_total) // 4)})
        boundaries = [c for c in default_cuts if 1 <= c < n_total]
    else:
        boundaries = sorted({_parse_int(c, "cut", minimum=1, maximum=n_total - 1) for c in cuts})
    if not boundaries:
        raise BOCPDInputError("no_valid_cuts", "cuts")

    rng = random.Random(_parse_int(seed, "seed", minimum=0))
    hashes: dict[int, str] = {}
    perturbations = ("truncate", "shuffle", "reverse", "shock_spike", "invert")

    for cut in boundaries:
        expected_prefix = baseline_encoded[:cut]
        expected_hash = _prefix_sha256(expected_prefix)
        hashes[cut] = expected_hash

        if is_multi:
            mutated_by_kind: dict[str, dict[str, list[object]]] = {p: {} for p in perturbations}
            for name in APEX_STREAMS:
                stream_model = "poisson" if name in COUNT_STREAMS else "nig"
                pref = raw_streams[name][:cut]
                suff = raw_streams[name][cut:]
                variants = _mutate_single_suffix(suff, model=stream_model, rng=rng)
                for kind, tail in variants.items():
                    mutated_by_kind[kind][name] = pref + tail
            for kind in perturbations:
                observed_full = _encode_multistream_trace(mutated_by_kind[kind])
                observed_prefix = observed_full[:cut]
                observed_hash = _prefix_sha256(observed_prefix)
                if not hmac.compare_digest(observed_hash, expected_hash):
                    offending = next(i for i, (a, b) in enumerate(zip(expected_prefix, observed_prefix)) if a != b)
                    return {
                        "passed": False,
                        "prefix_sha256": hashes,
                        "baseline_prefix_sha256": expected_hash,
                        "actual_prefix_sha256": observed_hash,
                        "cuts_tested": boundaries,
                        "perturbations_tested": list(perturbations),
                        "offending_cut": cut,
                        "offending_perturbation": kind,
                        "offending_index": offending,
                    }
        else:
            pref = items[:cut]
            suff = items[cut:]
            variants = _mutate_single_suffix(suff, model=resolved_model, rng=rng)
            for kind in perturbations:
                observed_full = _encode_single_stream_trace(
                    pref + variants[kind],
                    model=resolved_model,
                    bocpd_cfg=bocpd_config,
                    conformal_cfg=conformal_config,
                )
                observed_prefix = observed_full[:cut]
                observed_hash = _prefix_sha256(observed_prefix)
                if not hmac.compare_digest(observed_hash, expected_hash):
                    offending = next(i for i, (a, b) in enumerate(zip(expected_prefix, observed_prefix)) if a != b)
                    return {
                        "passed": False,
                        "prefix_sha256": hashes,
                        "baseline_prefix_sha256": expected_hash,
                        "actual_prefix_sha256": observed_hash,
                        "cuts_tested": boundaries,
                        "perturbations_tested": list(perturbations),
                        "offending_cut": cut,
                        "offending_perturbation": kind,
                        "offending_index": offending,
                    }

    primary_cut = boundaries[-1]
    return {
        "passed": True,
        "prefix_sha256": hashes,
        "baseline_prefix_sha256": hashes[primary_cut],
        "cuts_tested": boundaries,
        "perturbations_tested": list(perturbations),
        "offending_cut": None,
        "offending_perturbation": None,
        "offending_index": None,
    }


def bocpd_digest_series(
    series: Sequence[object],
    *,
    model: str = "nig",
    bocpd_config: BOCPDConfig | PoissonBOCPDConfig | None = None,
    conformal_config: AdaptiveConformalConfig | None = None,
) -> list[int]:
    """Per-bar deterministic integer digest adapter compatible with `apex.replay_harness.prove_causality`."""
    encoded = _encode_single_stream_trace(
        series,
        model=model,
        bocpd_cfg=bocpd_config,
        conformal_cfg=conformal_config,
    )
    return [int(hashlib.sha256(item).hexdigest(), 16) for item in encoded]


# --------------------------------------------------------------------------- 7. Atomic offline CLI

def write_atomic(path: Path | str, body: str) -> None:
    """Atomic durable file write: temp in target dir + flush + fsync + os.replace."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=target.parent, prefix=f".{target.name}.", delete=False) as fh:
            tmp_path = Path(fh.name)
            fh.write(body.encode("utf-8"))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
        tmp_path = None
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Paper-only Online BOCPD + Adaptive Conformal Regime Engine (offline, zero network)."
    )
    parser.add_argument(
        "--offline-sample",
        action="store_true",
        help="Evaluate deterministic offline synthetic 5-stream fixture (zero network).",
    )
    parser.add_argument(
        "--scenario",
        default="SHOCK_TRANSITION",
        choices=list(SYNTHETIC_SCENARIOS),
        help="Synthetic scenario to run.",
    )
    parser.add_argument(
        "--out",
        type=Path,
        help="Optional output path to atomically write canonical JSON snapshot.",
    )
    args = parser.parse_args(argv)
    if not args.offline_sample:
        parser.error("only --offline-sample is supported; this engine never touches the network")
    snap = build_bocpd_conformal_snapshot(scenario=args.scenario)
    payload = canonical_json(snap)
    if args.out is not None:
        write_atomic(args.out, payload + "\n")
    print(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
