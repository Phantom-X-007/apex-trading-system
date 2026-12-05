"""APEX Wave 11 — Institutional Benchmark Certification, AUM Capacity Scaling & Multi-Stress Verification Engine.

Why this module exists:
- Provides a deterministic, pure-stdlib, fail-closed institutional certification engine for APEX
  strategies and multi-sleeve stacks before promotion to shadow/paper or pilot evaluation.
- Quantifies real-world scalability via an Almgren-Chriss square-root temporary + permanent
  market-impact model across institutional AUM tiers ($100k -> $1M -> $10M -> $50M -> $250M)
  and solves exact closed-form `breakeven_aum_usd` where net Sharpe drops below 1.0.
- Stress-tests execution cost sensitivity at 1.0x / 1.5x / 2.0x / 3.0x slippage + fee shocks
  with exact `cost_breakeven_mult`.
- Evaluates institutional tail forensics (exact Historical VaR/CVaR 95% & 99%, Ulcer Index,
  Max Drawdown, Max Drawdown Duration in bars, Omega, Calmar, Sortino, Skewness, Excess Kurtosis),
  Bailey & Lopez de Prado PSR/DSR against the firm trial registry (N=320, sigma_SR=0.91),
  Meucci Principal-Component Effective Number of Bets (ENB), and 7-crisis shock survival.
- Enforces docs/GROUND_TRUTH.md (§0, §6) fail-closed mandates: lookahead/future-perturbation
  failure, NaN/Inf inputs, unverified live-order paths, negative 2x-cost returns, or unproven
  headline Sharpe >= 3.0 automatically force FAIL or CONDITIONAL caps regardless of headline Sharpe.
- Seals every CertificationReport with a deterministic SHA-256 tamper-evident fingerprint over
  canonical RFC-8259 strict JSON (`allow_nan=False`).

Safety boundaries (docs/GROUND_TRUTH.md §0, §4, §5, §6):
- Pure Python standard library only (`math`, `statistics`, `decimal`, `hashlib`, `json`,
  `dataclasses`, `datetime`, `typing`).
- 100% offline: zero network calls, zero disk writes, zero signing, zero live order paths.
- Hard execution guard: `EXECUTION_MODE_GUARD = "PAPER_SHADOW_ONLY"`.
- Passing offline certification NEVER authorizes real money or live order submission.
- Formal mathematical specification: `docs/pending/BENCHMARK_CERTIFICATION_SPEC.md`.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN
import hashlib
import json
import math
import statistics
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union
from apex.trials import REGISTRY_TRIALS

# --------------------------------------------------------------------------- Constants
EXECUTION_MODE_GUARD: str = "PAPER_SHADOW_ONLY"
CERTIFICATION_SCHEMA_VERSION: str = "APEX_BENCHMARK_CERT_V1"
CERTIFICATION_DOMAIN_TAG: str = "APEX_WAVE11_BENCHMARK_CERT_V1"
PREVIEW_MODE_TAG: str = "OFFLINE_CERTIFICATION_PREVIEW"
PREVIEW_SYNTHETIC_VERDICT: str = "PREVIEW_SYNTHETIC"  # W62 F7: synthetic inputs never print a certified verdict
PREVIEW_SYNTHETIC_GRADE: str = "PREVIEW"

ANNUALIZATION_PERIODS_CRYPTO: int = 365
DEFAULT_FIRM_TRIALS: int = REGISTRY_TRIALS  # Matches apex/trials.py REGISTRY_TRIALS without external import
DEFAULT_FIRM_SR_SD: float = 0.91  # Matches apex/hl_edge.py FIRM_SR_SD (GROUND_TRUTH.md §5)
EULER_GAMMA: float = 0.5772156649015329
# W62 F1/F7 statistical gates (the effective-N method is documented at compute_effective_trials)
DSR_GATE: float = 0.90  # GROUND_TRUTH.md §5 PORTFOLIO_GATES: DSR > 0.90
PBO_HARD_GATE: float = 0.50  # PBO above this is a hard fail (more likely overfit than not)
HOLDOUT_SHARPE_GATE: float = 0.50  # GROUND_TRUTH.md §5: a holdout survives at Sharpe above 0.5
EFFECTIVE_N_METHOD_RAW: str = "RAW_N_NO_FAMILY_CORRELATION"
EFFECTIVE_N_METHOD_FAMILIES: str = "FAMILY_CLUSTERED_AVG_CORR_OR_EIGEN"
# W66 (R-197): the certifier measures the trial families itself from the registered trials' return series.
EFFECTIVE_N_METHOD_MEASURED: str = "MEASURED_TRIAL_RETURNS_CLUSTERED_NYHOLT"
# Two registered trials belong to one family when the |correlation| of their returns reaches this level (single
# linkage, so a family is a connected component). Pure-noise trials of a few hundred bars sit near |rho| ~ 0.05.
FAMILY_LINK_CORR: float = 0.30
# W66 (R-197): evidence sources. Only a check the certifier ran itself can lift a verdict above CONDITIONAL.
EVIDENCE_COMPUTED_CAUSAL: str = "COMPUTED_CAUSAL_INVARIANCE"
EVIDENCE_COMPUTED_COSTS: str = "COMPUTED_COST_CHARGE_ON_GROSS_RETURNS"
EVIDENCE_CALLER_ATTESTED: str = "CALLER_ATTESTED"
EVIDENCE_NOT_SUPPLIED: str = "NOT_SUPPLIED"
CAUSAL_CHECK_MIN_BARS: int = 20

DEFAULT_AUM_TIERS_USD: Tuple[float, ...] = (
    100_000.0,
    1_000_000.0,
    10_000_000.0,
    50_000_000.0,
    250_000_000.0,
)
DEFAULT_COST_MULTIPLIERS: Tuple[float, ...] = (1.0, 1.5, 2.0, 3.0)
DEFAULT_TARGET_SHARPE_BREAKEVEN: float = 1.0

DEFAULT_BASE_FEE_BP: float = 4.5  # Hyperliquid base perp taker fee (GROUND_TRUTH.md §1.1)
DEFAULT_HALF_SPREAD_BP: float = 1.5
DEFAULT_BASE_SLIPPAGE_BP: float = 2.0  # Top-10 HL slippage baseline (GROUND_TRUTH.md §1.1)
DEFAULT_IMPACT_Y_TEMP: float = 0.50
DEFAULT_IMPACT_Y_PERM: float = 0.20

MAX_FINITE_RATIO: float = 100.0
MAX_CAPACITY_AUM_USD: float = 1_000_000_000_000.0
_EPS: float = 1e-15
_STD_NORM = statistics.NormalDist(0.0, 1.0)
_DEC_Q4 = Decimal("0.0001")
_DEC_Q6 = Decimal("0.000001")
_DEC_ZERO = Decimal("0")
_DEC_HUNDRED = Decimal("100")
_HEX_LOWER = frozenset("0123456789abcdef")

CANONICAL_CRISIS_SCENARIOS: Tuple[str, ...] = (
    "black_thursday_2020",
    "may_2021_liquidation_crash",
    "luna_ust_contagion_2022",
    "ftx_venue_insolvency_2022",
    "usdc_depeg_2023",
    "yen_carry_shock_2024",
    "hl_adl_cascade_2025",
)

FLAGSHIP_STACK_IDS: Tuple[str, ...] = (
    "hl_core",
    "stack_core",
    "stack_combo",
    "apex_all_weather_superstack",
    "apex_prime_v3",
)

PILLAR_ORDER: Tuple[str, ...] = (
    "causal_integrity",
    "execution_cost_resilience",
    "aum_capacity_scaling",
    "tail_risk_drawdown",
    "crisis_shock_survival",
    "factor_orthogonality_enb",
    "dsr_pbo_discipline",
    "oms_kill_switch_safety",
    "data_freshness_fail_closed",
    "cryptographic_auditability",
)

PILLAR_STATUSES: Tuple[str, ...] = ("PASS", "CONDITIONAL", "FAIL")

PILLAR_NAMES: Dict[str, str] = {
    "causal_integrity": "Causal Integrity",
    "execution_cost_resilience": "Execution Cost Resilience (1x/2x/3x)",
    "aum_capacity_scaling": "AUM Capacity Scaling ($100k-$250M)",
    "tail_risk_drawdown": "Tail Risk CVaR 99% & Drawdown Duration",
    "crisis_shock_survival": "7-Crisis Shock Survival",
    "factor_orthogonality_enb": "Factor Orthogonality / ENB",
    "dsr_pbo_discipline": "Deflated Sharpe & PBO Discipline",
    "oms_kill_switch_safety": "OMS Kill-Switch & Reconciliation Safety",
    "data_freshness_fail_closed": "Data Freshness / Fail-Closed Discipline",
    "cryptographic_auditability": "Cryptographic Auditability",
}

# Exact decimal pillar weights summing to Decimal("1.00")
PILLAR_WEIGHTS: Dict[str, Decimal] = {
    "causal_integrity": Decimal("0.12"),
    "execution_cost_resilience": Decimal("0.12"),
    "aum_capacity_scaling": Decimal("0.10"),
    "tail_risk_drawdown": Decimal("0.10"),
    "crisis_shock_survival": Decimal("0.10"),
    "factor_orthogonality_enb": Decimal("0.08"),
    "dsr_pbo_discipline": Decimal("0.12"),
    "oms_kill_switch_safety": Decimal("0.10"),
    "data_freshness_fail_closed": Decimal("0.08"),
    "cryptographic_auditability": Decimal("0.08"),
}

assert sum(PILLAR_WEIGHTS.values(), _DEC_ZERO) == Decimal("1.00"), "PILLAR_WEIGHTS must sum to 1.00"


# --------------------------------------------------------------------------- Validation & Canonical Helpers
def _ensure_finite_float(value: Any, name: str) -> float:
    """Strictly validate a finite real scalar (rejecting bool, None, NaN, ±Inf)."""
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{name} must be a finite real number, got {value!r}")
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError(f"{name} must be finite (no NaN/Inf), got {value!r}")
        out = float(value)
    else:
        try:
            out = float(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{name} must be a finite real number, got {value!r}") from exc
    if not math.isfinite(out):
        raise ValueError(f"{name} must be finite (no NaN/Inf), got {value!r}")
    return 0.0 if out == 0.0 else out


def _ensure_positive_float(value: Any, name: str) -> float:
    out = _ensure_finite_float(value, name)
    if out <= 0.0:
        raise ValueError(f"{name} must be > 0, got {out!r}")
    return out


def _ensure_non_negative_float(value: Any, name: str) -> float:
    out = _ensure_finite_float(value, name)
    if out < 0.0:
        raise ValueError(f"{name} must be >= 0, got {out!r}")
    return out


def _ensure_unit_interval(value: Any, name: str) -> float:
    out = _ensure_finite_float(value, name)
    if out < 0.0 or out > 1.0:
        raise ValueError(f"{name} must be in [0.0, 1.0], got {out!r}")
    return out


def _ensure_positive_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be a positive int, got {value!r}")
    if value <= 0:
        raise ValueError(f"{name} must be > 0, got {value!r}")
    return value


def _ensure_non_negative_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be a non-negative int, got {value!r}")
    if value < 0:
        raise ValueError(f"{name} must be >= 0, got {value!r}")
    return value


def _ensure_bool(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be a bool, got {type(value).__name__}: {value!r}")
    return value


def _ensure_optional_bool(value: Any, name: str) -> Optional[bool]:
    if value is None:
        return None
    return _ensure_bool(value, name)


def _ensure_finite_sequence(values: Sequence[Any], name: str, min_len: int = 1) -> Tuple[float, ...]:
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise ValueError(f"{name} must be a sequence of finite numbers")
    if len(values) < min_len:
        raise ValueError(f"{name} must contain at least {min_len} element(s), got {len(values)}")
    out = tuple(_ensure_finite_float(v, f"{name}[{idx}]") for idx, v in enumerate(values))
    return out


def _validate_utc_iso_timestamp(ts: str, name: str = "as_of_utc") -> str:
    if not isinstance(ts, str) or not ts.strip():
        raise ValueError(f"{name} must be a non-empty ISO-8601 UTC timestamp string")
    raw = ts.strip()
    parsed_str = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        dt = datetime.fromisoformat(parsed_str)
    except ValueError as exc:
        raise ValueError(f"{name} is not a valid ISO-8601 timestamp: {ts!r}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _clean_round(value: float, digits: int = 6) -> float:
    v = _ensure_finite_float(value, "value")
    r = round(v, digits)
    return 0.0 if r == 0.0 else r


def _to_decimal(value: Union[float, int, Decimal, str], name: str = "value") -> Decimal:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{name} must be a finite numeric value, got {value!r}")
    if isinstance(value, Decimal):
        dec = value
    elif isinstance(value, int):
        dec = Decimal(value)
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{name} must be finite, got {value!r}")
        dec = Decimal(str(value))
    elif isinstance(value, str):
        try:
            dec = Decimal(value.strip())
        except InvalidOperation as exc:
            raise ValueError(f"{name} is not a valid decimal: {value!r}") from exc
    else:
        raise ValueError(f"{name} has unsupported numeric type: {type(value).__name__}")
    if not dec.is_finite():
        raise ValueError(f"{name} must be finite, got {value!r}")
    return dec


def _clamp_score(value: float) -> float:
    v = _ensure_finite_float(value, "score")
    if v < 0.0:
        return 0.0
    if v > 100.0:
        return 100.0
    return _clean_round(v, 4)


def _linear_scale(value: float, low_val: float, high_val: float, low_pts: float, high_pts: float) -> float:
    """Linearly interpolate score points between (low_val -> low_pts) and (high_val -> high_pts)."""
    if low_val == high_val:
        return high_pts if value >= high_val else low_pts
    if low_val < high_val:
        if value <= low_val:
            return low_pts
        if value >= high_val:
            return high_pts
        frac = (value - low_val) / (high_val - low_val)
        return low_pts + frac * (high_pts - low_pts)
    # Inverted scale (lower value is better, e.g., drawdown / CVaR / correlation)
    if value >= low_val:
        return low_pts
    if value <= high_val:
        return high_pts
    frac = (low_val - value) / (low_val - high_val)
    return low_pts + frac * (high_pts - low_pts)


def _sanitize_json(obj: Any) -> Any:
    """Recursively convert to strict RFC-8259 JSON-safe primitives, rejecting NaN/Inf."""
    # Hot path (Wave 61 A4, proof-certificate verify on every signal envelope): exact builtin types are dispatched by type() before
    # the generic chain below. Each branch returns exactly what the chain returns for that type (none of them has a to_dict).
    t = type(obj)
    if t is str or t is int or t is bool or obj is None:
        return obj
    if t is dict:
        return {str(k): _sanitize_json(v) for k, v in obj.items()}
    if t is list or t is tuple:
        return [_sanitize_json(x) for x in obj]
    if obj is None or isinstance(obj, bool):
        return obj
    if isinstance(obj, int):
        return obj
    if isinstance(obj, Decimal):
        if not obj.is_finite():
            raise ValueError(f"Non-finite Decimal in JSON output: {obj!r}")
        f = float(obj)
        return 0.0 if f == 0.0 else f
    if isinstance(obj, float):
        if not math.isfinite(obj):
            raise ValueError(f"Non-finite float in JSON output: {obj!r}")
        return 0.0 if obj == 0.0 else obj
    if isinstance(obj, str):
        return obj
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        return _sanitize_json(obj.to_dict())
    if isinstance(obj, Mapping):
        return {str(k): _sanitize_json(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize_json(x) for x in obj]
    raise TypeError(f"Unsupported type for strict JSON serialization: {type(obj).__name__}")


def _strict_json_dumps(obj: Any, *, indent: Optional[int] = None) -> str:
    clean = _sanitize_json(obj)
    if indent is None:
        return json.dumps(clean, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    return json.dumps(clean, sort_keys=True, indent=indent, ensure_ascii=True, allow_nan=False)


# --------------------------------------------------------------------------- Dataclasses
@dataclass(frozen=True)
class StrategyBenchmarkInput:
    """Complete fail-closed input contract for certifying a strategy or multi-sleeve stack."""

    strategy_id: str
    returns: Tuple[float, ...]
    display_name: str = ""
    archetype: str = "multi_sleeve"
    periods_per_year: int = ANNUALIZATION_PERIODS_CRYPTO
    as_of_utc: str = "2026-11-22T00:00:00Z"
    execution_mode: str = EXECUTION_MODE_GUARD

    # Cost & AUM capacity scaling parameters
    annual_turnover: float = 36.5
    base_fee_bp: float = DEFAULT_BASE_FEE_BP
    half_spread_bp: float = DEFAULT_HALF_SPREAD_BP
    base_slippage_bp: float = DEFAULT_BASE_SLIPPAGE_BP
    returns_are_net_of_base_costs: bool = True
    effective_adv_usd: float = 500_000_000.0
    asset_daily_vol: float = 0.04
    impact_y_temp: float = DEFAULT_IMPACT_Y_TEMP
    impact_y_perm: float = DEFAULT_IMPACT_Y_PERM
    aum_tiers_usd: Tuple[float, ...] = DEFAULT_AUM_TIERS_USD
    cost_multipliers: Tuple[float, ...] = DEFAULT_COST_MULTIPLIERS
    target_sharpe_breakeven: float = DEFAULT_TARGET_SHARPE_BREAKEVEN

    # Pillar 1: Causal Integrity (None = unprovided -> CONDITIONAL / UNVERIFIED_ATTESTATION)
    lookahead_shuffle_passed: Optional[bool] = None
    future_perturbation_passed: Optional[bool] = None
    arrival_latency_modeled: Optional[bool] = None
    day_late_sharpe: Optional[float] = None

    # Pillar 2: Execution Realism
    no_mid_fills_verified: Optional[bool] = None

    # Pillar 5: 7-Crisis Shock Survival (positive fractional loss in [0.0, 1.0] per canonical crisis)
    crisis_drawdowns: Mapping[str, float] = field(default_factory=dict)

    # Pillar 6: Factor Orthogonality / ENB
    effective_num_bets: float = 1.0
    max_pairwise_corr: float = 0.0
    btc_beta_abs: float = 0.10
    sleeve_returns: Optional[Mapping[str, Sequence[float]]] = None
    sleeve_weights: Optional[Mapping[str, float]] = None

    # Pillar 7: DSR & PBO Discipline
    n_trials: int = DEFAULT_FIRM_TRIALS
    firm_sr_sd: float = DEFAULT_FIRM_SR_SD
    pbo: Optional[float] = None
    purged_cv_embargo_verified: Optional[bool] = None
    holdout_sharpe: Optional[float] = None
    trade_count: int = 200
    # W62 F1 / W66 (R-197): caller-labelled families are REFUSED (a caller could claim one family at correlation 1
    # and deflate by N=1). Kept only so an old caller gets a clear refusal instead of a TypeError.
    trial_families: Optional[Mapping[str, Mapping[str, Any]]] = None
    # W66 (R-197): the return series of every registered trial (exactly n_trials of them, aligned with `returns`,
    # the selected one included). The certifier measures their correlations, builds the families itself and
    # deflates the DSR by the effective N (see compute_measured_effective_trials). None: the raw N gates.
    registered_trial_returns: Optional[Mapping[str, Sequence[float]]] = None
    # W66 (R-197): the signal function and the input series it is computed from. When supplied the certifier runs
    # check_causal_invariance itself; a caller's lookahead / future-perturbation flags alone only cap the verdict.
    signal_fn: Optional[Callable[[Sequence[float]], Sequence[float]]] = field(default=None, compare=False, repr=False)
    signal_series: Optional[Sequence[float]] = None
    # W62 F7: the variants this strategy was selected from (aligned with `returns`, the selected one included):
    # PBO is then COMPUTED here by CSCV instead of taken on the caller's word.
    candidate_returns: Optional[Mapping[str, Sequence[float]]] = None
    # W62 F7: forward paper-run Sharpe (GROUND_TRUTH §5: passing the gates earns a forward run, not capital).
    forward_sharpe: Optional[float] = None
    # W62 F7: synthetic / preview inputs never print a certified verdict.
    is_synthetic_preview: bool = False

    # Pillar 8: OMS Kill-Switch & Reconciliation Safety
    live_order_path_verified: Optional[bool] = None
    idempotent_cloid_verified: Optional[bool] = None
    reconciliation_verified: Optional[bool] = None
    kill_switch_verified: Optional[bool] = None
    reductions_never_blocked: Optional[bool] = None
    paper_live_separation_verified: Optional[bool] = None

    # Pillar 9: Data Freshness / Fail-Closed Discipline
    data_age_hours: float = 1.0
    max_data_age_hours: float = 48.0
    clock_skew_seconds: float = 0.2
    max_clock_skew_seconds: float = 5.0
    nan_inf_guard_verified: Optional[bool] = None
    closed_bar_only_verified: Optional[bool] = None
    schema_hash_verified: Optional[bool] = None

    # Pillar 10: Cryptographic Auditability
    hash_chain_ledger_verified: Optional[bool] = None
    deterministic_replay_verified: Optional[bool] = None
    registry_trial_logged: Optional[bool] = None

    def __post_init__(self) -> None:
        if not isinstance(self.strategy_id, str) or not self.strategy_id.strip():
            raise ValueError("strategy_id must be a non-empty string")
        object.__setattr__(self, "strategy_id", self.strategy_id.strip())

        disp = self.display_name.strip() if isinstance(self.display_name, str) and self.display_name.strip() else self.strategy_id
        object.__setattr__(self, "display_name", disp)

        if not isinstance(self.archetype, str) or not self.archetype.strip():
            raise ValueError("archetype must be a non-empty string")
        object.__setattr__(self, "archetype", self.archetype.strip())

        clean_returns = _ensure_finite_sequence(self.returns, "returns", min_len=1)
        object.__setattr__(self, "returns", clean_returns)

        object.__setattr__(self, "periods_per_year", _ensure_positive_int(self.periods_per_year, "periods_per_year"))
        object.__setattr__(self, "as_of_utc", _validate_utc_iso_timestamp(self.as_of_utc, "as_of_utc"))

        if not isinstance(self.execution_mode, str) or not self.execution_mode.strip():
            raise ValueError("execution_mode must be a non-empty string")
        object.__setattr__(self, "execution_mode", self.execution_mode.strip())

        object.__setattr__(self, "annual_turnover", _ensure_non_negative_float(self.annual_turnover, "annual_turnover"))
        object.__setattr__(self, "base_fee_bp", _ensure_non_negative_float(self.base_fee_bp, "base_fee_bp"))
        object.__setattr__(self, "half_spread_bp", _ensure_non_negative_float(self.half_spread_bp, "half_spread_bp"))
        object.__setattr__(self, "base_slippage_bp", _ensure_non_negative_float(self.base_slippage_bp, "base_slippage_bp"))
        object.__setattr__(self, "returns_are_net_of_base_costs", _ensure_bool(self.returns_are_net_of_base_costs, "returns_are_net_of_base_costs"))
        object.__setattr__(self, "effective_adv_usd", _ensure_positive_float(self.effective_adv_usd, "effective_adv_usd"))
        object.__setattr__(self, "asset_daily_vol", _ensure_non_negative_float(self.asset_daily_vol, "asset_daily_vol"))
        object.__setattr__(self, "impact_y_temp", _ensure_non_negative_float(self.impact_y_temp, "impact_y_temp"))
        object.__setattr__(self, "impact_y_perm", _ensure_non_negative_float(self.impact_y_perm, "impact_y_perm"))

        tiers = _ensure_finite_sequence(self.aum_tiers_usd, "aum_tiers_usd", min_len=1)
        for idx, t in enumerate(tiers):
            if t <= 0.0:
                raise ValueError(f"aum_tiers_usd[{idx}] must be > 0, got {t!r}")
        object.__setattr__(self, "aum_tiers_usd", tuple(sorted(tiers)))

        mults = _ensure_finite_sequence(self.cost_multipliers, "cost_multipliers", min_len=1)
        for idx, m in enumerate(mults):
            if m < 0.0:
                raise ValueError(f"cost_multipliers[{idx}] must be >= 0, got {m!r}")
        object.__setattr__(self, "cost_multipliers", tuple(sorted(mults)))

        object.__setattr__(self, "target_sharpe_breakeven", _ensure_finite_float(self.target_sharpe_breakeven, "target_sharpe_breakeven"))

        for bool_field in (
            "lookahead_shuffle_passed",
            "future_perturbation_passed",
            "arrival_latency_modeled",
            "no_mid_fills_verified",
            "purged_cv_embargo_verified",
            "live_order_path_verified",
            "idempotent_cloid_verified",
            "reconciliation_verified",
            "kill_switch_verified",
            "reductions_never_blocked",
            "paper_live_separation_verified",
            "nan_inf_guard_verified",
            "closed_bar_only_verified",
            "schema_hash_verified",
            "hash_chain_ledger_verified",
            "deterministic_replay_verified",
            "registry_trial_logged",
        ):
            object.__setattr__(self, bool_field, _ensure_optional_bool(getattr(self, bool_field), bool_field))

        if self.day_late_sharpe is not None:
            object.__setattr__(self, "day_late_sharpe", _ensure_finite_float(self.day_late_sharpe, "day_late_sharpe"))
        if self.holdout_sharpe is not None:
            object.__setattr__(self, "holdout_sharpe", _ensure_finite_float(self.holdout_sharpe, "holdout_sharpe"))

        if not isinstance(self.crisis_drawdowns, Mapping):
            raise ValueError("crisis_drawdowns must be a mapping of scenario_id -> fractional loss in [0, 1]")
        clean_crises: Dict[str, float] = {}
        for k, v in sorted(self.crisis_drawdowns.items(), key=lambda kv: str(kv[0])):
            if not isinstance(k, str) or not k.strip():
                raise ValueError(f"crisis_drawdowns key must be a non-empty string, got {k!r}")
            clean_crises[k.strip()] = _ensure_unit_interval(v, f"crisis_drawdowns[{k!r}]")
        object.__setattr__(self, "crisis_drawdowns", clean_crises)

        enb = _ensure_finite_float(self.effective_num_bets, "effective_num_bets")
        if enb < 1.0:
            raise ValueError(f"effective_num_bets must be >= 1.0, got {enb!r}")
        object.__setattr__(self, "effective_num_bets", enb)

        object.__setattr__(self, "max_pairwise_corr", _ensure_unit_interval(self.max_pairwise_corr, "max_pairwise_corr"))
        object.__setattr__(self, "btc_beta_abs", _ensure_non_negative_float(self.btc_beta_abs, "btc_beta_abs"))

        if self.sleeve_returns is not None:
            if not isinstance(self.sleeve_returns, Mapping) or len(self.sleeve_returns) == 0:
                raise ValueError("sleeve_returns must be a non-empty mapping when provided")
            clean_sr: Dict[str, Tuple[float, ...]] = {}
            expected_len: Optional[int] = None
            for k, seq in sorted(self.sleeve_returns.items(), key=lambda kv: str(kv[0])):
                vals = _ensure_finite_sequence(seq, f"sleeve_returns[{k!r}]", min_len=2)
                if expected_len is None:
                    expected_len = len(vals)
                elif len(vals) != expected_len:
                    raise ValueError(
                        f"sleeve_returns[{k!r}] length {len(vals)} != expected {expected_len}"
                    )
                clean_sr[str(k)] = vals
            object.__setattr__(self, "sleeve_returns", clean_sr)

        if self.sleeve_weights is not None:
            if not isinstance(self.sleeve_weights, Mapping) or len(self.sleeve_weights) == 0:
                raise ValueError("sleeve_weights must be a non-empty mapping when provided")
            clean_sw = {
                str(k): _ensure_finite_float(v, f"sleeve_weights[{k!r}]")
                for k, v in sorted(self.sleeve_weights.items(), key=lambda kv: str(kv[0]))
            }
            object.__setattr__(self, "sleeve_weights", clean_sw)

        object.__setattr__(self, "n_trials", _ensure_positive_int(self.n_trials, "n_trials"))
        if self.n_trials < REGISTRY_TRIALS:
            # W66 (R-197): a certificate deflates by every trial the firm has run (GROUND_TRUTH §5); a smaller
            # declared count (n_trials=1 made a pure-noise strategy certify) is refused, never silently raised.
            raise ValueError(
                f"n_trials={self.n_trials} is below the firm registry count REGISTRY_TRIALS={REGISTRY_TRIALS} "
                "(apex/trials.py): a certificate must deflate by every registered trial"
            )
        if self.trial_families is not None:
            raise ValueError(
                "caller-supplied trial_families are refused: families are built by the certifier from the measured "
                "correlations of registered_trial_returns (W66, R-197)"
            )
        if self.registered_trial_returns is not None:
            if not isinstance(self.registered_trial_returns, Mapping):
                raise ValueError("registered_trial_returns must map registered trial ids to return series")
            if len(self.registered_trial_returns) != self.n_trials:
                raise ValueError(
                    f"registered_trial_returns holds {len(self.registered_trial_returns)} series but n_trials={self.n_trials}: "
                    "every registered trial must be supplied (every trial must be in a family)"
                )
            clean_trials: Dict[str, Tuple[float, ...]] = {}
            for k, seq in sorted(self.registered_trial_returns.items(), key=lambda kv: str(kv[0])):
                if not isinstance(k, str) or not k.strip():
                    raise ValueError(f"registered trial id must be a non-empty string, got {k!r}")
                vals = _ensure_finite_sequence(seq, f"registered_trial_returns[{k!r}]", min_len=2)
                if len(vals) != len(self.returns):
                    raise ValueError(f"registered_trial_returns[{k!r}] length {len(vals)} != len(returns) {len(self.returns)}")
                clean_trials[k] = vals
            if len(clean_trials) != self.n_trials:
                raise ValueError("registered trial ids must be distinct")
            if self.returns not in clean_trials.values():
                raise ValueError("registered_trial_returns must include the selected strategy's own return series")
            object.__setattr__(self, "registered_trial_returns", clean_trials)
        if (self.signal_fn is None) != (self.signal_series is None):
            raise ValueError("signal_fn and signal_series must be supplied together")
        if self.signal_fn is not None:
            if not callable(self.signal_fn):
                raise ValueError("signal_fn must be callable")
            object.__setattr__(
                self, "signal_series", _ensure_finite_sequence(self.signal_series, "signal_series", min_len=CAUSAL_CHECK_MIN_BARS)
            )
        if self.candidate_returns is not None:
            if not isinstance(self.candidate_returns, Mapping) or len(self.candidate_returns) < 2:
                raise ValueError("candidate_returns must map >= 2 candidate ids to return series")
            clean_cand: Dict[str, Tuple[float, ...]] = {}
            for k, seq in sorted(self.candidate_returns.items(), key=lambda kv: str(kv[0])):
                vals = _ensure_finite_sequence(seq, f"candidate_returns[{k!r}]", min_len=8)
                if len(vals) != len(self.returns):
                    raise ValueError(f"candidate_returns[{k!r}] length {len(vals)} != len(returns) {len(self.returns)}")
                clean_cand[str(k)] = vals
            if self.returns not in clean_cand.values():
                raise ValueError("candidate_returns must include the selected strategy's own return series")
            object.__setattr__(self, "candidate_returns", clean_cand)
        if self.forward_sharpe is not None:
            object.__setattr__(self, "forward_sharpe", _ensure_finite_float(self.forward_sharpe, "forward_sharpe"))
        object.__setattr__(self, "is_synthetic_preview", _ensure_bool(self.is_synthetic_preview, "is_synthetic_preview"))
        object.__setattr__(self, "firm_sr_sd", _ensure_non_negative_float(self.firm_sr_sd, "firm_sr_sd"))
        if self.pbo is not None:
            object.__setattr__(self, "pbo", _ensure_unit_interval(self.pbo, "pbo"))
        object.__setattr__(self, "trade_count", _ensure_non_negative_int(self.trade_count, "trade_count"))

        object.__setattr__(self, "data_age_hours", _ensure_non_negative_float(self.data_age_hours, "data_age_hours"))
        object.__setattr__(self, "max_data_age_hours", _ensure_positive_float(self.max_data_age_hours, "max_data_age_hours"))
        object.__setattr__(self, "clock_skew_seconds", _ensure_non_negative_float(self.clock_skew_seconds, "clock_skew_seconds"))
        object.__setattr__(self, "max_clock_skew_seconds", _ensure_positive_float(self.max_clock_skew_seconds, "max_clock_skew_seconds"))

    @property
    def baseline_oneway_cost_bp(self) -> float:
        return _clean_round(self.base_fee_bp + self.half_spread_bp + self.base_slippage_bp, 6)

    @property
    def impact_y_total(self) -> float:
        return _clean_round(self.impact_y_temp + self.impact_y_perm, 6)


@dataclass(frozen=True)
class CapacityPoint:
    """Single AUM tier point along the Almgren-Chriss square-root capacity scaling curve."""

    aum_usd: float
    daily_notional_usd: float
    participation_rate: float
    temp_impact_bp: float
    perm_impact_bp: float
    impact_bp: float
    total_oneway_cost_bp: float
    annual_cost_drag: float
    annual_alpha_decay: float
    annual_net_return: float
    net_sharpe: float
    sharpe_decay: float
    above_target_sharpe: bool

    def to_dict(self) -> Dict[str, Any]:
        return _sanitize_json(
            {
                "aum_usd": _clean_round(self.aum_usd, 2),
                "daily_notional_usd": _clean_round(self.daily_notional_usd, 2),
                "participation_rate": _clean_round(self.participation_rate, 8),
                "temp_impact_bp": _clean_round(self.temp_impact_bp, 4),
                "perm_impact_bp": _clean_round(self.perm_impact_bp, 4),
                "impact_bp": _clean_round(self.impact_bp, 4),
                "total_oneway_cost_bp": _clean_round(self.total_oneway_cost_bp, 4),
                "annual_cost_drag": _clean_round(self.annual_cost_drag, 6),
                "annual_alpha_decay": _clean_round(self.annual_alpha_decay, 6),
                "annual_net_return": _clean_round(self.annual_net_return, 6),
                "net_sharpe": _clean_round(self.net_sharpe, 6),
                "sharpe_decay": _clean_round(self.sharpe_decay, 6),
                "above_target_sharpe": bool(self.above_target_sharpe),
            }
        )


@dataclass(frozen=True)
class CapacityScalingResult:
    """Aggregate AUM capacity scaling curve plus closed-form breakeven thresholds."""

    points: Tuple[CapacityPoint, ...]
    zero_impact_sharpe: float
    zero_impact_annual_return: float
    breakeven_aum_usd: float
    zero_alpha_aum_usd: float
    target_sharpe: float
    effective_adv_usd: float
    impact_y_total: float
    asset_daily_vol: float

    def to_dict(self) -> Dict[str, Any]:
        return _sanitize_json(
            {
                "points": [pt.to_dict() for pt in self.points],
                "zero_impact_sharpe": _clean_round(self.zero_impact_sharpe, 6),
                "zero_impact_annual_return": _clean_round(self.zero_impact_annual_return, 6),
                "breakeven_aum_usd": _clean_round(self.breakeven_aum_usd, 2),
                "zero_alpha_aum_usd": _clean_round(self.zero_alpha_aum_usd, 2),
                "target_sharpe": _clean_round(self.target_sharpe, 4),
                "effective_adv_usd": _clean_round(self.effective_adv_usd, 2),
                "impact_y_total": _clean_round(self.impact_y_total, 4),
                "asset_daily_vol": _clean_round(self.asset_daily_vol, 6),
            }
        )


@dataclass(frozen=True)
class FeeStressResult:
    """Single cost-multiplier stress evaluation point (e.g. 1.0x, 1.5x, 2.0x, 3.0x)."""

    cost_multiplier: float
    effective_oneway_cost_bp: float
    annual_cost_drag: float
    annual_net_return: float
    cagr: float
    net_sharpe: float
    max_drawdown: float
    passes_positive_return: bool

    def to_dict(self) -> Dict[str, Any]:
        return _sanitize_json(
            {
                "cost_multiplier": _clean_round(self.cost_multiplier, 4),
                "effective_oneway_cost_bp": _clean_round(self.effective_oneway_cost_bp, 4),
                "annual_cost_drag": _clean_round(self.annual_cost_drag, 6),
                "annual_net_return": _clean_round(self.annual_net_return, 6),
                "cagr": _clean_round(self.cagr, 6),
                "net_sharpe": _clean_round(self.net_sharpe, 6),
                "max_drawdown": _clean_round(self.max_drawdown, 6),
                "passes_positive_return": bool(self.passes_positive_return),
            }
        )


@dataclass(frozen=True)
class CostStressSummary:
    """Full execution cost multiplier stress ladder plus exact breakeven cost multiple."""

    results: Tuple[FeeStressResult, ...]
    baseline_oneway_cost_bp: float
    gross_annual_return: float
    cost_breakeven_mult: float

    def result_for(self, multiplier: float) -> Optional[FeeStressResult]:
        for item in self.results:
            if abs(item.cost_multiplier - multiplier) <= 1e-9:
                return item
        return None

    def to_dict(self) -> Dict[str, Any]:
        return _sanitize_json(
            {
                "results": [r.to_dict() for r in self.results],
                "baseline_oneway_cost_bp": _clean_round(self.baseline_oneway_cost_bp, 4),
                "gross_annual_return": _clean_round(self.gross_annual_return, 6),
                "cost_breakeven_mult": _clean_round(self.cost_breakeven_mult, 6),
            }
        )


@dataclass(frozen=True)
class TailMetrics:
    """Institutional tail risk, drawdown duration, and higher-moment forensic summary."""

    n_observations: int
    periods_per_year: int
    mean_return: float
    annualized_return: float
    cagr: float
    annualized_volatility: float
    sharpe: float
    sortino: float
    calmar: float
    omega_ratio: float
    var_95: float
    var_99: float
    cvar_95: float
    cvar_99: float
    max_drawdown: float
    max_drawdown_duration_bars: int
    ulcer_index: float
    skewness: float
    excess_kurtosis: float

    def to_dict(self) -> Dict[str, Any]:
        return _sanitize_json(
            {
                "n_observations": int(self.n_observations),
                "periods_per_year": int(self.periods_per_year),
                "mean_return": _clean_round(self.mean_return, 8),
                "annualized_return": _clean_round(self.annualized_return, 6),
                "cagr": _clean_round(self.cagr, 6),
                "annualized_volatility": _clean_round(self.annualized_volatility, 6),
                "sharpe": _clean_round(self.sharpe, 6),
                "sortino": _clean_round(self.sortino, 6),
                "calmar": _clean_round(self.calmar, 6),
                "omega_ratio": _clean_round(self.omega_ratio, 6),
                "var_95": _clean_round(self.var_95, 6),
                "var_99": _clean_round(self.var_99, 6),
                "cvar_95": _clean_round(self.cvar_95, 6),
                "cvar_99": _clean_round(self.cvar_99, 6),
                "max_drawdown": _clean_round(self.max_drawdown, 6),
                "max_drawdown_duration_bars": int(self.max_drawdown_duration_bars),
                "ulcer_index": _clean_round(self.ulcer_index, 6),
                "skewness": _clean_round(self.skewness, 6),
                "excess_kurtosis": _clean_round(self.excess_kurtosis, 6),
            }
        )


@dataclass(frozen=True)
class PillarScore:
    """Single pillar result within the 10-pillar institutional certification rubric."""

    pillar_id: str
    name: str
    weight: float
    score: float
    weighted_contribution: float
    status: str
    hard_fail: bool = False
    conditional_cap: bool = False
    metrics: Dict[str, Any] = field(default_factory=dict)
    findings: Tuple[str, ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return _sanitize_json(
            {
                "pillar_id": self.pillar_id,
                "name": self.name,
                "weight": _clean_round(self.weight, 4),
                "score": _clean_round(self.score, 4),
                "weighted_contribution": _clean_round(self.weighted_contribution, 4),
                "status": self.status,
                "hard_fail": bool(self.hard_fail),
                "conditional_cap": bool(self.conditional_cap),
                "metrics": _sanitize_json(self.metrics),
                "findings": list(self.findings),
            }
        )


@dataclass(frozen=True)
class CertificationReport:
    """Tamper-evident 10-pillar institutional benchmark certification certificate."""

    schema_version: str
    strategy_id: str
    display_name: str
    archetype: str
    execution_mode: str
    certified_at_utc: str
    verdict: str
    grade: str
    composite_score: float
    tail_metrics: TailMetrics
    psr: float
    dsr: float
    expected_max_sharpe_ann: float
    pbo: Optional[float]
    effective_num_bets: float
    max_pairwise_corr: float
    capacity_curve: Tuple[CapacityPoint, ...]
    breakeven_aum_usd: float
    zero_alpha_aum_usd: float
    fee_stress: Tuple[FeeStressResult, ...]
    cost_breakeven_mult: float
    crisis_survival_count: int
    crisis_total_scenarios: int
    worst_crisis_drawdown: float
    pillar_scores: Tuple[PillarScore, ...]
    hard_fail_reasons: Tuple[str, ...]
    conditional_cap_reasons: Tuple[str, ...]
    warnings: Tuple[str, ...]
    high_sharpe_skepticism_triggered: bool
    certificate_sha256: str
    # W62 F1/F7 statistical-gate evidence (defaults keep older positional constructions valid)
    dsr_raw_n: Optional[float] = None
    n_trials_raw: int = DEFAULT_FIRM_TRIALS
    n_trials_effective: float = float(DEFAULT_FIRM_TRIALS)
    effective_n_method: str = EFFECTIVE_N_METHOD_RAW
    pbo_source: str = "NOT_SUPPLIED"
    purged_cv_source: str = "NOT_SUPPLIED"
    is_synthetic_preview: bool = False

    def to_payload_without_hash(self) -> Dict[str, Any]:
        return _sanitize_json(
            {
                "schema_version": self.schema_version,
                "strategy_id": self.strategy_id,
                "display_name": self.display_name,
                "archetype": self.archetype,
                "execution_mode": self.execution_mode,
                "certified_at_utc": self.certified_at_utc,
                "verdict": self.verdict,
                "grade": self.grade,
                "composite_score": _clean_round(self.composite_score, 4),
                "tail_metrics": self.tail_metrics.to_dict(),
                "psr": _clean_round(self.psr, 6),
                "dsr": _clean_round(self.dsr, 6),
                "expected_max_sharpe_ann": _clean_round(self.expected_max_sharpe_ann, 6),
                "pbo": None if self.pbo is None else _clean_round(self.pbo, 6),
                "effective_num_bets": _clean_round(self.effective_num_bets, 6),
                "max_pairwise_corr": _clean_round(self.max_pairwise_corr, 6),
                "capacity_curve": [pt.to_dict() for pt in self.capacity_curve],
                "breakeven_aum_usd": _clean_round(self.breakeven_aum_usd, 2),
                "zero_alpha_aum_usd": _clean_round(self.zero_alpha_aum_usd, 2),
                "fee_stress": [fs.to_dict() for fs in self.fee_stress],
                "cost_breakeven_mult": _clean_round(self.cost_breakeven_mult, 6),
                "crisis_survival_count": int(self.crisis_survival_count),
                "crisis_total_scenarios": int(self.crisis_total_scenarios),
                "worst_crisis_drawdown": _clean_round(self.worst_crisis_drawdown, 6),
                "pillar_scores": [ps.to_dict() for ps in self.pillar_scores],
                "hard_fail_reasons": list(self.hard_fail_reasons),
                "conditional_cap_reasons": list(self.conditional_cap_reasons),
                "warnings": list(self.warnings),
                "high_sharpe_skepticism_triggered": bool(self.high_sharpe_skepticism_triggered),
                "dsr_raw_n": None if self.dsr_raw_n is None else _clean_round(self.dsr_raw_n, 6),
                "dsr_effective_n": _clean_round(self.dsr, 6),
                "dsr_gate": DSR_GATE,
                "n_trials_raw": int(self.n_trials_raw),
                "n_trials_effective": _clean_round(self.n_trials_effective, 6),
                "effective_n_method": self.effective_n_method,
                "pbo_source": self.pbo_source,
                "purged_cv_source": self.purged_cv_source,
                "is_synthetic_preview": bool(self.is_synthetic_preview),
            }
        )

    def to_dict(self) -> Dict[str, Any]:
        payload = self.to_payload_without_hash()
        payload["certificate_sha256"] = self.certificate_sha256
        return payload

    def to_json(self, indent: Optional[int] = None) -> str:
        return _strict_json_dumps(self.to_dict(), indent=indent)


# --------------------------------------------------------------------------- Pure-Stdlib Quant Math Primitives
def _sample_mean_std(values: Sequence[float]) -> Tuple[float, float]:
    n = len(values)
    if n == 0:
        raise ValueError("Cannot compute mean/std of an empty sequence")
    mean_v = math.fsum(values) / n
    if n < 2:
        return mean_v, 0.0
    var_sum = math.fsum((x - mean_v) ** 2 for x in values)
    std_v = math.sqrt(max(var_sum / (n - 1), 0.0))
    return mean_v, std_v


def _historical_var_cvar(sorted_losses: Sequence[float], alpha: float) -> Tuple[float, float]:
    """Exact linear empirical VaR and Acerbi-Tasche (2002) discrete CVaR on sorted losses."""
    if not (0.0 < alpha < 1.0):
        raise ValueError(f"alpha must be in (0, 1), got {alpha!r}")
    n = len(sorted_losses)
    if n == 0:
        raise ValueError("sorted_losses must be non-empty")
    if n == 1:
        val = sorted_losses[0]
        return val, val

    # Linear empirical quantile for VaR
    h = alpha * (n - 1)
    k = int(math.floor(h))
    frac = h - k
    k_hi = min(k + 1, n - 1)
    var_val = (1.0 - frac) * sorted_losses[k] + frac * sorted_losses[k_hi]

    # Acerbi-Tasche (2002) exact tail integral for CVaR
    tail_mass = (1.0 - alpha) * n
    m = int(math.floor(tail_mass))
    delta = tail_mass - m
    if m == 0:
        cvar_val = sorted_losses[-1]
    else:
        tail_sum = math.fsum(sorted_losses[n - m :])
        if delta > 0.0 and (n - m - 1) >= 0:
            tail_sum += delta * sorted_losses[n - m - 1]
        cvar_val = tail_sum / tail_mass

    # Numerical safety guarantee: CVaR >= VaR
    if cvar_val < var_val:
        cvar_val = var_val
    return var_val, cvar_val


def _equity_and_drawdown_stats(returns: Sequence[float], periods_per_year: int) -> Tuple[float, float, int, float]:
    """Compute (cagr, max_drawdown, max_drawdown_duration_bars, ulcer_index_pct)."""
    n = len(returns)
    equity = 1.0
    peak = 1.0
    max_dd = 0.0
    cur_dur = 0
    max_dur = 0
    dd_sq_sum = 0.0

    for r in returns:
        equity = max(0.0, equity * (1.0 + r))
        if equity > peak:
            peak = equity
        if peak > _EPS:
            dd = (peak - equity) / peak
        else:
            dd = 1.0
        dd = min(max(dd, 0.0), 1.0)
        if dd > max_dd:
            max_dd = dd
        if equity < peak - _EPS:
            cur_dur += 1
            if cur_dur > max_dur:
                max_dur = cur_dur
        else:
            cur_dur = 0
        dd_pct = dd * 100.0
        dd_sq_sum += dd_pct * dd_pct

    years = n / float(periods_per_year)
    if equity <= 0.0:
        cagr = -1.0
    else:
        cagr = math.exp(math.log(equity) / years) - 1.0
        if not math.isfinite(cagr):
            cagr = -1.0 if equity < 1.0 else MAX_FINITE_RATIO
    ulcer = math.sqrt(dd_sq_sum / n)
    return cagr, max_dd, max_dur, ulcer


def _fisher_moments(returns: Sequence[float], mean_r: float, std_r: float) -> Tuple[float, float]:
    """Fisher bias-adjusted sample skewness (T>=3) and excess kurtosis (T>=4)."""
    n = len(returns)
    if std_r <= _EPS:
        return 0.0, 0.0
    z_vals = [(r - mean_r) / std_r for r in returns]
    skew = 0.0
    if n >= 3:
        m3 = math.fsum(z * z * z for z in z_vals)
        skew = (n / ((n - 1.0) * (n - 2.0))) * m3
    kurt = 0.0
    if n >= 4:
        m4 = math.fsum((z * z) * (z * z) for z in z_vals)
        term1 = (n * (n + 1.0)) / ((n - 1.0) * (n - 2.0) * (n - 3.0)) * m4
        term2 = (3.0 * (n - 1.0) * (n - 1.0)) / ((n - 2.0) * (n - 3.0))
        kurt = term1 - term2
    return skew, kurt


def compute_tail_metrics(
    returns: Sequence[float],
    periods_per_year: int = ANNUALIZATION_PERIODS_CRYPTO,
    omega_threshold: float = 0.0,
) -> TailMetrics:
    """Compute exact institutional tail risk, drawdown forensics, and risk-adjusted ratios."""
    clean = _ensure_finite_sequence(returns, "returns", min_len=1)
    ppy = _ensure_positive_int(periods_per_year, "periods_per_year")
    tau = _ensure_finite_float(omega_threshold, "omega_threshold")

    n = len(clean)
    mean_r, std_r = _sample_mean_std(clean)
    ann_return = mean_r * ppy
    ann_vol = std_r * math.sqrt(ppy)

    sharpe = (mean_r / std_r) * math.sqrt(ppy) if std_r > _EPS else 0.0

    # Downside deviation (MAR = 0.0, full-sample denominator per apex/backtest/metrics.py)
    down_sq = math.fsum(r * r for r in clean if r < 0.0)
    down_dev = math.sqrt(down_sq / n)
    if down_dev > _EPS:
        sortino = (mean_r / down_dev) * math.sqrt(ppy)
    elif mean_r > _EPS:
        sortino = MAX_FINITE_RATIO
    else:
        sortino = 0.0

    cagr, max_dd, max_dd_dur, ulcer = _equity_and_drawdown_stats(clean, ppy)

    if max_dd > 1e-12:
        calmar = max(-MAX_FINITE_RATIO, min(MAX_FINITE_RATIO, cagr / max_dd))
    elif cagr > _EPS:
        calmar = MAX_FINITE_RATIO
    else:
        calmar = 0.0

    gains = math.fsum(max(r - tau, 0.0) for r in clean)
    losses_below = math.fsum(max(tau - r, 0.0) for r in clean)
    if losses_below > _EPS:
        omega = min(MAX_FINITE_RATIO, gains / losses_below)
    elif gains > _EPS:
        omega = MAX_FINITE_RATIO
    else:
        omega = 1.0

    sorted_losses = sorted(-r for r in clean)
    var_95, cvar_95 = _historical_var_cvar(sorted_losses, 0.95)
    var_99, cvar_99 = _historical_var_cvar(sorted_losses, 0.99)
    # Enforce cross-confidence monotonicity guards against any sub-ULP edge
    var_99 = max(var_99, var_95)
    cvar_99 = max(cvar_99, cvar_95, var_99)

    skew, ex_kurt = _fisher_moments(clean, mean_r, std_r)

    return TailMetrics(
        n_observations=n,
        periods_per_year=ppy,
        mean_return=_clean_round(mean_r, 8),
        annualized_return=_clean_round(ann_return, 6),
        cagr=_clean_round(cagr, 6),
        annualized_volatility=_clean_round(ann_vol, 6),
        sharpe=_clean_round(sharpe, 6),
        sortino=_clean_round(sortino, 6),
        calmar=_clean_round(calmar, 6),
        omega_ratio=_clean_round(omega, 6),
        var_95=_clean_round(var_95, 6),
        var_99=_clean_round(var_99, 6),
        cvar_95=_clean_round(cvar_95, 6),
        cvar_99=_clean_round(cvar_99, 6),
        max_drawdown=_clean_round(max_dd, 6),
        max_drawdown_duration_bars=int(max_dd_dur),
        ulcer_index=_clean_round(ulcer, 6),
        skewness=_clean_round(skew, 6),
        excess_kurtosis=_clean_round(ex_kurt, 6),
    )


def _expected_max_sharpe_period(trials: float, sr_sd: float, ppy: int) -> float:
    """E[max SR] across `trials` independent trials, per-period units (Bailey & Lopez de Prado 2014, eq. for SR_0).

    `trials` may be a non-integer effective count (W62 F1): the formula only needs 1/N.
    """
    if trials <= 1.0 or sr_sd <= 0.0:
        return 0.0
    p1 = min(1.0 - 1e-15, max(1e-15, 1.0 - 1.0 / trials))
    p2 = min(1.0 - 1e-15, max(1e-15, 1.0 - 1.0 / (trials * math.e)))
    z1 = _STD_NORM.inv_cdf(p1)
    z2 = _STD_NORM.inv_cdf(p2)
    var_sr_period = (sr_sd * sr_sd) / float(ppy)
    return math.sqrt(var_sr_period) * ((1.0 - EULER_GAMMA) * z1 + EULER_GAMMA * z2)


def compute_psr_dsr(
    returns: Sequence[float],
    n_trials: int = DEFAULT_FIRM_TRIALS,
    firm_sr_sd: float = DEFAULT_FIRM_SR_SD,
    periods_per_year: int = ANNUALIZATION_PERIODS_CRYPTO,
    *,
    n_trials_effective: Optional[float] = None,
) -> Dict[str, float]:
    """Compute Bailey & Lopez de Prado (2012, 2014) PSR and Deflated Sharpe Ratio (DSR).

    Without `n_trials_effective` the output is exactly the pre-W62 dict (DSR deflated by the raw registry count).
    With it (W62 F1), "dsr" / "expected_max_sharpe_*" are deflated by the effective number of independent
    trials and the raw-N figures are kept beside them as "dsr_raw_n" / "expected_max_sharpe_ann_raw_n".
    """
    clean = _ensure_finite_sequence(returns, "returns", min_len=1)
    trials = _ensure_positive_int(n_trials, "n_trials")
    sr_sd = _ensure_non_negative_float(firm_sr_sd, "firm_sr_sd")
    ppy = _ensure_positive_int(periods_per_year, "periods_per_year")
    eff: Optional[float] = None
    if n_trials_effective is not None:
        eff = _ensure_finite_float(n_trials_effective, "n_trials_effective")
        if eff < 1.0 or eff > float(trials) + 1e-9:
            raise ValueError(f"n_trials_effective must be in [1, n_trials={trials}], got {eff!r}")

    n = len(clean)
    mean_r, std_r = _sample_mean_std(clean)

    # Expected max Sharpe across `trials` independent trials (per-period units)
    sr0_raw_period = _expected_max_sharpe_period(float(trials), sr_sd, ppy)
    sr0_period = sr0_raw_period if eff is None else _expected_max_sharpe_period(eff, sr_sd, ppy)
    sr0_ann = sr0_period * math.sqrt(ppy)

    def _with_effective(out: Dict[str, float], dsr_raw: float) -> Dict[str, float]:
        if eff is None:
            return out
        out["dsr_raw_n"] = _clean_round(dsr_raw, 6)
        out["dsr_effective_n"] = out["dsr"]
        out["n_trials_raw"] = trials
        out["n_trials_effective"] = _clean_round(eff, 6)
        out["expected_max_sharpe_ann_raw_n"] = _clean_round(sr0_raw_period * math.sqrt(ppy), 6)
        out["expected_max_sharpe_ann_effective_n"] = out["expected_max_sharpe_ann"]
        return out

    if n < 10 or std_r <= _EPS:
        return _with_effective({
            "psr": 0.0,
            "dsr": 0.0,
            "expected_max_sharpe_period": _clean_round(sr0_period, 8),
            "expected_max_sharpe_ann": _clean_round(sr0_ann, 6),
        }, 0.0)

    sr_period = mean_r / std_r
    skew, ex_kurt = _fisher_moments(clean, mean_r, std_r)
    pearson_kurt = ex_kurt + 3.0
    denom_sq = max(1.0 - skew * sr_period + ((pearson_kurt - 1.0) / 4.0) * (sr_period * sr_period), 1e-12)
    denom = math.sqrt(denom_sq)
    scale = math.sqrt(n - 1.0)

    psr_z = (sr_period * scale) / denom
    dsr_z = ((sr_period - sr0_period) * scale) / denom
    psr = _STD_NORM.cdf(psr_z)
    dsr = _STD_NORM.cdf(dsr_z)
    dsr_raw = _STD_NORM.cdf(((sr_period - sr0_raw_period) * scale) / denom)

    return _with_effective({
        "psr": _clean_round(psr, 6),
        "dsr": _clean_round(dsr, 6),
        "expected_max_sharpe_period": _clean_round(sr0_period, 8),
        "expected_max_sharpe_ann": _clean_round(sr0_ann, 6),
    }, dsr_raw)


# --------------------------------------------------------------------------- Effective number of independent trials (W62 F1)
# Why: the firm registry counts every registered cluster as one trial (REGISTRY_TRIALS). Many clusters are
# variants of the same family (trend, carry, fade, ...) whose results are strongly correlated, so treating all
# of them as independent overstates the luck-max Sharpe: at N=320, sd 0.91 the E[max SR] is ~2.65/yr and a true
# Sharpe of 2.0 over three years scores DSR ~0.13. The deflation must use the EFFECTIVE number of independent
# trials, measured from the correlation of the trials' own results, cluster by cluster:
#
#   per family f with M_f trials (families are treated as mutually independent: the conservative direction,
#   since any cross-family correlation would only lower the count further):
#     (a) average pairwise correlation rho_f of the M_f trials' return series:
#           N_f = rho_f + (1 - rho_f) * M_f
#         Bailey & Lopez de Prado (2014), "The Deflated Sharpe Ratio: Correcting for Selection Bias, Backtest
#         Overfitting and Non-Normality", J. Portfolio Management 40(5) (number of independent trials implied by
#         an average correlation); a negative rho_f is floored at 0 (N_f = M_f, never above the raw count).
#     (b) eigenvalues lambda_1..lambda_M of the family's M_f x M_f correlation matrix:
#           N_f = 1 + (M_f - 1) * (1 - Var(lambda) / M_f)        (Var with ddof = 1)
#         Nyholt (2004), "A simple correction for multiple testing for SNPs in linkage disequilibrium with each
#         other", Am. J. Hum. Genet. 74(4): 765-769 (identity -> M_f, all-ones -> 1).
#         Var(lambda) needs no eigendecomposition: the eigenvalues of a correlation matrix R sum to tr(R) = M and
#         their squares sum to tr(R^2) = sum_ij r_ij^2, so Var(lambda) = (sum_ij r_ij^2 - M) / (M - 1).
#   N_eff = sum_f N_f, clamped to [number of families, N_raw]; the families must account for every registered
#   trial (sum M_f == N_raw), so no trial can be dropped by leaving it out.
#
# W66 (R-197): in a certification the families and their correlations are NOT the caller's. A caller who could
# label all 320 trials as one family at correlation 1 deflated by N = 1 (DSR = PSR) and certified pure noise. The
# certifier now takes the return series of every registered trial (registered_trial_returns, exactly
# REGISTRY_TRIALS or more of them, the selected one included), measures the pairwise Pearson correlations itself,
# links two trials when |rho_ij| >= FAMILY_LINK_CORR and takes each connected component as a family (single
# linkage), then applies (b) per family through compute_effective_trials (compute_measured_effective_trials).
# Uncorrelated trials stay singleton families and each count as one full trial, so honest noise keeps N_eff ~ N_raw.
#
# Both DSRs are reported (raw N and effective N); the GROUND_TRUTH §5 gate (DSR > 0.90) reads the effective one,
# and PBO, holdout and forward stay hard gates beside it. With no measured trial returns the effective count
# IS the raw count (method RAW_N_NO_FAMILY_CORRELATION): the gate never relaxes on an assumption.


def effective_trials_avg_corr(n_trials: int, avg_corr: float) -> float:
    """N_eff = rho + (1 - rho) * M for M trials with average pairwise correlation rho (Bailey & Lopez de Prado 2014)."""
    m = _ensure_positive_int(n_trials, "n_trials")
    rho = _ensure_finite_float(avg_corr, "avg_corr")
    if rho < -1.0 or rho > 1.0:
        raise ValueError(f"avg_corr must be in [-1, 1], got {rho!r}")
    rho = max(0.0, rho)  # anti-correlated trials are not counted as MORE than independent
    return min(float(m), max(1.0, rho + (1.0 - rho) * m))


def effective_trials_eigen(corr_matrix: Sequence[Sequence[float]]) -> float:
    """Nyholt (2004) M_eff = 1 + (M - 1) * (1 - Var(lambda) / M) from the eigenvalues of a correlation matrix."""
    m = len(corr_matrix)
    if m == 0:
        raise ValueError("corr_matrix must be non-empty")
    for i in range(m):
        if len(corr_matrix[i]) != m:
            raise ValueError("corr_matrix must be square")
        for j in range(m):
            v = _ensure_finite_float(corr_matrix[i][j], f"corr_matrix[{i}][{j}]")
            if v < -1.0 - 1e-9 or v > 1.0 + 1e-9:
                raise ValueError(f"corr_matrix[{i}][{j}] must be in [-1, 1], got {v!r}")
            if abs(v - _ensure_finite_float(corr_matrix[j][i], f"corr_matrix[{j}][{i}]")) > 1e-9:
                raise ValueError("corr_matrix must be symmetric")
        if abs(float(corr_matrix[i][i]) - 1.0) > 1e-9:
            raise ValueError(f"corr_matrix[{i}][{i}] must be 1")
    if m == 1:
        return 1.0
    # Var(lambda) (ddof = 1) from the trace identities sum(lambda) = M, sum(lambda^2) = sum_ij r_ij^2: exact, O(M^2)
    sum_sq = math.fsum(float(v) * float(v) for row in corr_matrix for v in row)
    var_lam = max(0.0, (sum_sq - float(m)) / float(m - 1))
    return min(float(m), max(1.0, 1.0 + (m - 1) * (1.0 - var_lam / m)))


def measure_trial_families(
    trial_returns: Mapping[str, Sequence[float]],
    *,
    link_corr: float = FAMILY_LINK_CORR,
) -> Dict[str, Any]:
    """Families of registered trials built from their own returns (W66, R-197): no caller label enters.

    Pearson correlation of every pair; trials i and j are linked when |rho_ij| >= link_corr; each connected
    component is one family, named by its first trial id in sorted order. A constant series correlates with
    nothing and stays its own family (counted as one full trial).
    Returns {"families": {name: {"corr_matrix": ...}}, "members": {name: [trial ids]}}.
    """
    if not isinstance(trial_returns, Mapping) or not trial_returns:
        raise ValueError("trial_returns must be a non-empty mapping of trial id -> return series")
    link = _ensure_unit_interval(link_corr, "link_corr")
    ids = sorted(trial_returns, key=str)
    series = [_ensure_finite_sequence(trial_returns[k], f"trial_returns[{k!r}]", min_len=2) for k in ids]
    t_len = len(series[0])
    if any(len(s) != t_len for s in series):
        raise ValueError("all trial return series must have the same length")
    # Standardise once so rho_ij is one dot product: z = (x - mean) / ||x - mean||
    zs: List[Optional[Tuple[float, ...]]] = []
    for s in series:
        mu = math.fsum(s) / t_len
        dev = [v - mu for v in s]
        norm = math.sqrt(math.fsum(d * d for d in dev))
        zs.append(None if norm <= _EPS else tuple(d / norm for d in dev))
    k = len(ids)
    corr: List[List[float]] = [[1.0 if i == j else 0.0 for j in range(k)] for i in range(k)]
    parent = list(range(k))

    def _find(a: int) -> int:
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    for i in range(k):
        zi = zs[i]
        if zi is None:
            continue
        for j in range(i + 1, k):
            zj = zs[j]
            if zj is None:
                continue
            rho = max(-1.0, min(1.0, sum(map(float.__mul__, zi, zj))))
            corr[i][j] = corr[j][i] = rho
            if abs(rho) >= link:
                ri, rj = _find(i), _find(j)
                if ri != rj:
                    parent[max(ri, rj)] = min(ri, rj)
    groups: Dict[int, List[int]] = {}
    for i in range(k):
        groups.setdefault(_find(i), []).append(i)
    families: Dict[str, Dict[str, Any]] = {}
    members: Dict[str, List[str]] = {}
    for root in sorted(groups):
        idx = groups[root]
        name = f"family_{ids[idx[0]]}"
        families[name] = {"corr_matrix": [[corr[a][b] for b in idx] for a in idx]}
        members[name] = [ids[a] for a in idx]
    return {"families": families, "members": members, "link_corr": link}


def compute_measured_effective_trials(
    trial_returns: Mapping[str, Sequence[float]],
    *,
    n_trials_raw: int,
    link_corr: float = FAMILY_LINK_CORR,
) -> Dict[str, Any]:
    """Effective N over the registered trials, with families measured here (measure_trial_families) and N_f by
    Nyholt (2004) through compute_effective_trials. The trials must number exactly n_trials_raw (>= REGISTRY_TRIALS)."""
    raw = _ensure_positive_int(n_trials_raw, "n_trials_raw")
    if raw < REGISTRY_TRIALS:
        raise ValueError(f"n_trials_raw={raw} is below REGISTRY_TRIALS={REGISTRY_TRIALS}")
    measured = measure_trial_families(trial_returns, link_corr=link_corr)
    info = compute_effective_trials(measured["families"], n_trials_raw=raw)
    members = measured["members"]
    info["method"] = EFFECTIVE_N_METHOD_MEASURED
    info["link_corr"] = measured["link_corr"]
    info["n_families"] = len(members)
    info["largest_family_size"] = max(len(v) for v in members.values())
    # Report only multi-trial families by name (singletons are counted, not listed, to keep the certificate small)
    info["families"] = [dict(row, members=members[row["family"]]) for row in info["families"] if row["trials"] > 1]
    return info


def compute_effective_trials(
    trial_families: Mapping[str, Mapping[str, Any]],
    *,
    n_trials_raw: Optional[int] = None,
) -> Dict[str, Any]:
    """Effective number of independent trials over registered trial families (see the block comment above).

    trial_families: {family: {"trials": M_f, "avg_corr": rho_f}} or {family: {"corr_matrix": M_f x M_f}}.
    When `n_trials_raw` is given the families must account for exactly that many trials.
    """
    if not isinstance(trial_families, Mapping) or not trial_families:
        raise ValueError("trial_families must be a non-empty mapping")
    rows: List[Dict[str, Any]] = []
    total_m = 0
    total_eff = 0.0
    for fam in sorted(trial_families, key=str):
        spec = trial_families[fam]
        if not isinstance(fam, str) or not fam.strip():
            raise ValueError(f"trial family name must be a non-empty string, got {fam!r}")
        if not isinstance(spec, Mapping):
            raise ValueError(f"trial_families[{fam!r}] must be a mapping")
        has_corr = "corr_matrix" in spec
        has_avg = "avg_corr" in spec
        if has_corr == has_avg:
            raise ValueError(f"trial_families[{fam!r}] needs exactly one of 'avg_corr' (with 'trials') or 'corr_matrix'")
        if has_corr:
            mat = spec["corr_matrix"]
            if isinstance(mat, (str, bytes)) or not isinstance(mat, Sequence):
                raise ValueError(f"trial_families[{fam!r}].corr_matrix must be a square matrix")
            m_f = len(mat)
            if "trials" in spec and _ensure_positive_int(spec["trials"], f"{fam}.trials") != m_f:
                raise ValueError(f"trial_families[{fam!r}].trials disagrees with corr_matrix size {m_f}")
            n_f = effective_trials_eigen(mat)
            rows.append({"family": fam, "trials": m_f, "method": "nyholt_eigen", "n_effective": _clean_round(n_f, 6)})
        else:
            m_f = _ensure_positive_int(spec.get("trials"), f"{fam}.trials")
            rho = _ensure_finite_float(spec["avg_corr"], f"{fam}.avg_corr")
            n_f = effective_trials_avg_corr(m_f, rho)
            rows.append({"family": fam, "trials": m_f, "method": "avg_pairwise_corr", "avg_corr": _clean_round(rho, 6),
                         "n_effective": _clean_round(n_f, 6)})
        total_m += m_f
        total_eff += n_f
    if n_trials_raw is not None:
        raw = _ensure_positive_int(n_trials_raw, "n_trials_raw")
        if total_m != raw:
            raise ValueError(f"trial_families account for {total_m} trials but the registry holds {raw}: every trial must be in a family")
    n_eff = min(float(total_m), max(float(len(rows)), total_eff))
    return {
        "method": EFFECTIVE_N_METHOD_FAMILIES,
        "n_trials_raw": total_m,
        "n_trials_effective": _clean_round(n_eff, 6),
        "families": rows,
        "formula": "sum_f N_f; N_f = rho+(1-rho)M (avg corr) or 1+(M-1)(1-Var(lambda)/M) (Nyholt eigen)",
    }


def _jacobi_eigen_symmetric(matrix: Sequence[Sequence[float]], max_sweeps: int = 100) -> Tuple[List[float], List[List[float]]]:
    """Pure-stdlib deterministic cyclic Jacobi eigendecomposition for real symmetric matrices."""
    k = len(matrix)
    if k == 0:
        raise ValueError("Matrix must be non-empty")
    a = [[0.0] * k for _ in range(k)]
    for i in range(k):
        if len(matrix[i]) != k:
            raise ValueError("Matrix must be square")
        for j in range(k):
            v = _ensure_finite_float(matrix[i][j], f"matrix[{i}][{j}]")
            a[i][j] = v
    # Symmetrize exactly
    for i in range(k):
        for j in range(i + 1, k):
            avg = 0.5 * (a[i][j] + a[j][i])
            a[i][j] = avg
            a[j][i] = avg

    v_mat = [[1.0 if i == j else 0.0 for j in range(k)] for i in range(k)]
    if k == 1:
        return [a[0][0]], v_mat

    for _ in range(max_sweeps):
        max_off = 0.0
        for p in range(k - 1):
            for q in range(p + 1, k):
                val = abs(a[p][q])
                if val > max_off:
                    max_off = val
        if max_off <= 1e-13:
            break

        for p in range(k - 1):
            for q in range(p + 1, k):
                apq = a[p][q]
                if abs(apq) <= 1e-15:
                    continue
                app = a[p][p]
                aqq = a[q][q]
                tau = (aqq - app) / (2.0 * apq)
                t = (1.0 if tau >= 0.0 else -1.0) / (abs(tau) + math.sqrt(1.0 + tau * tau))
                c = 1.0 / math.sqrt(1.0 + t * t)
                s = t * c

                a[p][p] = app - t * apq
                a[q][q] = aqq + t * apq
                a[p][q] = 0.0
                a[q][p] = 0.0

                for r in range(k):
                    if r != p and r != q:
                        arp = a[r][p]
                        arq = a[r][q]
                        a[r][p] = c * arp - s * arq
                        a[p][r] = a[r][p]
                        a[r][q] = s * arp + c * arq
                        a[q][r] = a[r][q]

                for r in range(k):
                    vrp = v_mat[r][p]
                    vrq = v_mat[r][q]
                    v_mat[r][p] = c * vrp - s * vrq
                    v_mat[r][q] = s * vrp + c * vrq

    eigenvalues = [a[i][i] for i in range(k)]
    return eigenvalues, v_mat


def compute_effective_num_bets(weights: Sequence[float], cov_matrix: Sequence[Sequence[float]]) -> float:
    """Continuous Principal-Factor Effective Number of Bets (ENB) in [1.0, K].

    Computes the Shannon eigenvalue entropy of the weighted-sleeve P&L covariance
    matrix M = diag(w) @ Sigma @ diag(w), avoiding the degenerate-eigenvector
    discontinuity of unweighted eigenvector projection while preserving exact
    weight-concentration and correlation-rank sensitivity.
    """
    w = _ensure_finite_sequence(weights, "weights", min_len=1)
    k = len(w)
    if len(cov_matrix) != k:
        raise ValueError(f"cov_matrix dimension ({len(cov_matrix)}) must match len(weights) ({k})")
    if k == 1:
        return 1.0

    weighted_cov = [[0.0] * k for _ in range(k)]
    for i in range(k):
        if len(cov_matrix[i]) != k:
            raise ValueError("cov_matrix must be square")
        for j in range(k):
            c_ij = _ensure_finite_float(cov_matrix[i][j], f"cov_matrix[{i}][{j}]")
            weighted_cov[i][j] = w[i] * w[j] * c_ij

    eigenvalues, _ = _jacobi_eigen_symmetric(weighted_cov)
    pos_eigs = [max(lam, 0.0) for lam in eigenvalues]
    total_var = math.fsum(pos_eigs)
    if total_var <= _EPS:
        return 1.0

    entropy = 0.0
    for lam in pos_eigs:
        p = lam / total_var
        if p > _EPS:
            entropy -= p * math.log(p)
    enb = math.exp(entropy)
    return _clean_round(min(max(enb, 1.0), float(k)), 6)


def compute_sleeve_orthogonality(
    sleeve_returns: Mapping[str, Sequence[float]],
    sleeve_weights: Optional[Mapping[str, float]] = None,
) -> Dict[str, float]:
    """Compute Meucci ENB and maximum off-diagonal absolute correlation across sleeves."""
    if not sleeve_returns:
        raise ValueError("sleeve_returns must be non-empty")
    names = sorted(sleeve_returns.keys())
    k = len(names)
    series_list = [_ensure_finite_sequence(sleeve_returns[nm], f"sleeve_returns[{nm!r}]", min_len=2) for nm in names]
    t_len = len(series_list[0])
    if any(len(s) != t_len for s in series_list):
        raise ValueError("All sleeves in sleeve_returns must have equal length")

    means = [math.fsum(s) / t_len for s in series_list]
    cov = [[0.0] * k for _ in range(k)]
    stds = [0.0] * k
    for i in range(k):
        for j in range(i, k):
            c_ij = math.fsum((series_list[i][t] - means[i]) * (series_list[j][t] - means[j]) for t in range(t_len)) / (
                t_len - 1
            )
            cov[i][j] = c_ij
            cov[j][i] = c_ij
        stds[i] = math.sqrt(max(cov[i][i], 0.0))

    max_corr = 0.0
    for i in range(k):
        for j in range(i + 1, k):
            denom = stds[i] * stds[j]
            if denom > _EPS:
                corr = abs(cov[i][j] / denom)
                corr = min(corr, 1.0)
                if corr > max_corr:
                    max_corr = corr

    if sleeve_weights is not None:
        raw_w = [_ensure_finite_float(sleeve_weights.get(nm, 0.0), f"sleeve_weights[{nm!r}]") for nm in names]
    else:
        raw_w = [1.0 / k] * k

    enb = compute_effective_num_bets(raw_w, cov)
    return {
        "effective_num_bets": enb,
        "max_pairwise_corr": _clean_round(max_corr, 6),
        "sleeve_count": float(k),
    }


def _reconstruct_gross_returns(
    returns: Sequence[float],
    *,
    annual_turnover: float,
    base_fee_bp: float,
    half_spread_bp: float,
    base_slippage_bp: float,
    returns_are_net_of_base_costs: bool,
    periods_per_year: int,
) -> Tuple[Tuple[float, ...], float]:
    """Return (gross_returns, baseline_oneway_cost_bp)."""
    baseline_bp = base_fee_bp + half_spread_bp + base_slippage_bp
    if not returns_are_net_of_base_costs:
        return tuple(returns), baseline_bp
    daily_turn = annual_turnover / float(periods_per_year)
    bar_cost_drag = daily_turn * (baseline_bp / 10_000.0)
    gross = tuple(r + bar_cost_drag for r in returns)
    return gross, baseline_bp


# --------------------------------------------------------------------------- AUM Capacity Scaling Engine
def compute_aum_capacity_curve(
    returns_or_input: Union[StrategyBenchmarkInput, Sequence[float]],
    *,
    annual_turnover: Optional[float] = None,
    effective_adv_usd: Optional[float] = None,
    asset_daily_vol: Optional[float] = None,
    base_fee_bp: Optional[float] = None,
    half_spread_bp: Optional[float] = None,
    base_slippage_bp: Optional[float] = None,
    returns_are_net_of_base_costs: Optional[bool] = None,
    impact_y_temp: Optional[float] = None,
    impact_y_perm: Optional[float] = None,
    aum_tiers_usd: Optional[Sequence[float]] = None,
    periods_per_year: Optional[int] = None,
    target_sharpe: Optional[float] = None,
) -> CapacityScalingResult:
    """Model Almgren-Chriss square-root temporary + permanent market impact across AUM tiers.

    Formula:
        impact_bp(AUM) = 10000 * (Y_temp + Y_perm) * sigma_daily * sqrt(Q / ADV) + half_spread_bp
    where Q = AUM * annual_turnover / periods_per_year.
    Solves exact closed-form `breakeven_aum_usd` where net Sharpe drops below `target_sharpe` (1.0).
    """
    if isinstance(returns_or_input, StrategyBenchmarkInput):
        inp = returns_or_input
        ret_seq = inp.returns
        turn = inp.annual_turnover if annual_turnover is None else _ensure_non_negative_float(annual_turnover, "annual_turnover")
        adv = inp.effective_adv_usd if effective_adv_usd is None else _ensure_positive_float(effective_adv_usd, "effective_adv_usd")
        vol_d = inp.asset_daily_vol if asset_daily_vol is None else _ensure_non_negative_float(asset_daily_vol, "asset_daily_vol")
        fee_bp = inp.base_fee_bp if base_fee_bp is None else _ensure_non_negative_float(base_fee_bp, "base_fee_bp")
        hspread_bp = inp.half_spread_bp if half_spread_bp is None else _ensure_non_negative_float(half_spread_bp, "half_spread_bp")
        bslip_bp = inp.base_slippage_bp if base_slippage_bp is None else _ensure_non_negative_float(base_slippage_bp, "base_slippage_bp")
        is_net = inp.returns_are_net_of_base_costs if returns_are_net_of_base_costs is None else _ensure_bool(returns_are_net_of_base_costs, "returns_are_net_of_base_costs")
        y_temp = inp.impact_y_temp if impact_y_temp is None else _ensure_non_negative_float(impact_y_temp, "impact_y_temp")
        y_perm = inp.impact_y_perm if impact_y_perm is None else _ensure_non_negative_float(impact_y_perm, "impact_y_perm")
        tiers = inp.aum_tiers_usd if aum_tiers_usd is None else tuple(sorted(_ensure_finite_sequence(aum_tiers_usd, "aum_tiers_usd", min_len=1)))
        ppy = inp.periods_per_year if periods_per_year is None else _ensure_positive_int(periods_per_year, "periods_per_year")
        tgt_sr = inp.target_sharpe_breakeven if target_sharpe is None else _ensure_finite_float(target_sharpe, "target_sharpe")
    else:
        ret_seq = _ensure_finite_sequence(returns_or_input, "returns", min_len=2)
        turn = _ensure_non_negative_float(36.5 if annual_turnover is None else annual_turnover, "annual_turnover")
        adv = _ensure_positive_float(500_000_000.0 if effective_adv_usd is None else effective_adv_usd, "effective_adv_usd")
        vol_d = _ensure_non_negative_float(0.04 if asset_daily_vol is None else asset_daily_vol, "asset_daily_vol")
        fee_bp = _ensure_non_negative_float(DEFAULT_BASE_FEE_BP if base_fee_bp is None else base_fee_bp, "base_fee_bp")
        hspread_bp = _ensure_non_negative_float(DEFAULT_HALF_SPREAD_BP if half_spread_bp is None else half_spread_bp, "half_spread_bp")
        bslip_bp = _ensure_non_negative_float(DEFAULT_BASE_SLIPPAGE_BP if base_slippage_bp is None else base_slippage_bp, "base_slippage_bp")
        is_net = _ensure_bool(True if returns_are_net_of_base_costs is None else returns_are_net_of_base_costs, "returns_are_net_of_base_costs")
        y_temp = _ensure_non_negative_float(DEFAULT_IMPACT_Y_TEMP if impact_y_temp is None else impact_y_temp, "impact_y_temp")
        y_perm = _ensure_non_negative_float(DEFAULT_IMPACT_Y_PERM if impact_y_perm is None else impact_y_perm, "impact_y_perm")
        tiers = tuple(sorted(_ensure_finite_sequence(DEFAULT_AUM_TIERS_USD if aum_tiers_usd is None else aum_tiers_usd, "aum_tiers_usd", min_len=1)))
        ppy = _ensure_positive_int(ANNUALIZATION_PERIODS_CRYPTO if periods_per_year is None else periods_per_year, "periods_per_year")
        tgt_sr = _ensure_finite_float(DEFAULT_TARGET_SHARPE_BREAKEVEN if target_sharpe is None else target_sharpe, "target_sharpe")

    for idx, t in enumerate(tiers):
        if t <= 0.0:
            raise ValueError(f"aum_tiers_usd[{idx}] must be > 0, got {t!r}")

    gross_returns, _ = _reconstruct_gross_returns(
        ret_seq,
        annual_turnover=turn,
        base_fee_bp=fee_bp,
        half_spread_bp=hspread_bp,
        base_slippage_bp=bslip_bp,
        returns_are_net_of_base_costs=is_net,
        periods_per_year=ppy,
    )
    mean_gross, std_r = _sample_mean_std(gross_returns)
    gross_ann_ret = mean_gross * ppy
    ann_vol = std_r * math.sqrt(ppy)

    fixed_drag_ann = turn * ((fee_bp + hspread_bp) / 10_000.0)
    mu_zero_impact = gross_ann_ret - fixed_drag_ann
    sr_zero_impact = (mu_zero_impact / ann_vol) if ann_vol > _EPS else 0.0

    y_total = y_temp + y_perm
    daily_turn = turn / float(ppy)

    points: List[CapacityPoint] = []
    for aum in tiers:
        q_daily = aum * daily_turn
        pov = q_daily / adv
        sqrt_pov = math.sqrt(max(pov, 0.0))
        temp_bp = 10_000.0 * y_temp * vol_d * sqrt_pov
        perm_bp = 10_000.0 * y_perm * vol_d * sqrt_pov
        impact_bp = temp_bp + perm_bp + hspread_bp
        total_bp = fee_bp + impact_bp
        ann_drag = turn * (total_bp / 10_000.0)
        alpha_decay = turn * ((temp_bp + perm_bp) / 10_000.0)
        ann_net = gross_ann_ret - ann_drag
        net_sr = (ann_net / ann_vol) if ann_vol > _EPS else 0.0
        sr_decay = sr_zero_impact - net_sr

        points.append(
            CapacityPoint(
                aum_usd=aum,
                daily_notional_usd=q_daily,
                participation_rate=pov,
                temp_impact_bp=temp_bp,
                perm_impact_bp=perm_bp,
                impact_bp=impact_bp,
                total_oneway_cost_bp=total_bp,
                annual_cost_drag=ann_drag,
                annual_alpha_decay=alpha_decay,
                annual_net_return=ann_net,
                net_sharpe=net_sr,
                sharpe_decay=sr_decay,
                above_target_sharpe=bool(net_sr >= tgt_sr),
            )
        )

    def _solve_aum_for_sharpe(sr_floor: float) -> float:
        if ann_vol <= _EPS or sr_zero_impact <= sr_floor:
            return 0.0
        impact_coeff = turn * y_total * vol_d
        if impact_coeff <= _EPS or daily_turn <= _EPS:
            return MAX_CAPACITY_AUM_USD
        # SR_zero - (impact_coeff / ann_vol) * sqrt(aum * daily_turn / adv) = sr_floor
        ratio = ((sr_zero_impact - sr_floor) * ann_vol) / impact_coeff
        aum_star = (adv / daily_turn) * (ratio * ratio)
        if not math.isfinite(aum_star) or aum_star > MAX_CAPACITY_AUM_USD:
            return MAX_CAPACITY_AUM_USD
        return max(0.0, aum_star)

    breakeven_aum = _solve_aum_for_sharpe(tgt_sr)
    zero_alpha_aum = _solve_aum_for_sharpe(0.0)

    return CapacityScalingResult(
        points=tuple(points),
        zero_impact_sharpe=_clean_round(sr_zero_impact, 6),
        zero_impact_annual_return=_clean_round(mu_zero_impact, 6),
        breakeven_aum_usd=_clean_round(breakeven_aum, 2),
        zero_alpha_aum_usd=_clean_round(zero_alpha_aum, 2),
        target_sharpe=_clean_round(tgt_sr, 4),
        effective_adv_usd=_clean_round(adv, 2),
        impact_y_total=_clean_round(y_total, 4),
        asset_daily_vol=_clean_round(vol_d, 6),
    )


# --------------------------------------------------------------------------- Execution Cost Multiplier Stress Engine
def run_cost_multiplier_stress(
    returns_or_input: Union[StrategyBenchmarkInput, Sequence[float]],
    *,
    annual_turnover: Optional[float] = None,
    base_fee_bp: Optional[float] = None,
    half_spread_bp: Optional[float] = None,
    base_slippage_bp: Optional[float] = None,
    returns_are_net_of_base_costs: Optional[bool] = None,
    cost_multipliers: Optional[Sequence[float]] = None,
    periods_per_year: Optional[int] = None,
) -> CostStressSummary:
    """Stress net return, CAGR, Sharpe, and drawdown under 1.0x / 1.5x / 2.0x / 3.0x cost shocks."""
    if isinstance(returns_or_input, StrategyBenchmarkInput):
        inp = returns_or_input
        ret_seq = inp.returns
        turn = inp.annual_turnover if annual_turnover is None else _ensure_non_negative_float(annual_turnover, "annual_turnover")
        fee_bp = inp.base_fee_bp if base_fee_bp is None else _ensure_non_negative_float(base_fee_bp, "base_fee_bp")
        hspread_bp = inp.half_spread_bp if half_spread_bp is None else _ensure_non_negative_float(half_spread_bp, "half_spread_bp")
        bslip_bp = inp.base_slippage_bp if base_slippage_bp is None else _ensure_non_negative_float(base_slippage_bp, "base_slippage_bp")
        is_net = inp.returns_are_net_of_base_costs if returns_are_net_of_base_costs is None else _ensure_bool(returns_are_net_of_base_costs, "returns_are_net_of_base_costs")
        mults = inp.cost_multipliers if cost_multipliers is None else tuple(sorted(_ensure_finite_sequence(cost_multipliers, "cost_multipliers", min_len=1)))
        ppy = inp.periods_per_year if periods_per_year is None else _ensure_positive_int(periods_per_year, "periods_per_year")
    else:
        ret_seq = _ensure_finite_sequence(returns_or_input, "returns", min_len=2)
        turn = _ensure_non_negative_float(36.5 if annual_turnover is None else annual_turnover, "annual_turnover")
        fee_bp = _ensure_non_negative_float(DEFAULT_BASE_FEE_BP if base_fee_bp is None else base_fee_bp, "base_fee_bp")
        hspread_bp = _ensure_non_negative_float(DEFAULT_HALF_SPREAD_BP if half_spread_bp is None else half_spread_bp, "half_spread_bp")
        bslip_bp = _ensure_non_negative_float(DEFAULT_BASE_SLIPPAGE_BP if base_slippage_bp is None else base_slippage_bp, "base_slippage_bp")
        is_net = _ensure_bool(True if returns_are_net_of_base_costs is None else returns_are_net_of_base_costs, "returns_are_net_of_base_costs")
        mults = tuple(sorted(_ensure_finite_sequence(DEFAULT_COST_MULTIPLIERS if cost_multipliers is None else cost_multipliers, "cost_multipliers", min_len=1)))
        ppy = _ensure_positive_int(ANNUALIZATION_PERIODS_CRYPTO if periods_per_year is None else periods_per_year, "periods_per_year")

    for idx, m in enumerate(mults):
        if m < 0.0:
            raise ValueError(f"cost_multipliers[{idx}] must be >= 0, got {m!r}")

    gross_returns, baseline_bp = _reconstruct_gross_returns(
        ret_seq,
        annual_turnover=turn,
        base_fee_bp=fee_bp,
        half_spread_bp=hspread_bp,
        base_slippage_bp=bslip_bp,
        returns_are_net_of_base_costs=is_net,
        periods_per_year=ppy,
    )
    mean_gross, _ = _sample_mean_std(gross_returns)
    gross_ann_ret = mean_gross * ppy
    annual_base_cost = turn * (baseline_bp / 10_000.0)
    daily_turn = turn / float(ppy)

    results: List[FeeStressResult] = []
    for mult in mults:
        eff_bp = mult * baseline_bp
        bar_drag = daily_turn * (eff_bp / 10_000.0)
        stressed = [r - bar_drag for r in gross_returns]
        mean_s, std_s = _sample_mean_std(stressed)
        ann_net = mean_s * ppy
        sr_s = (mean_s / std_s) * math.sqrt(ppy) if std_s > _EPS else 0.0
        cagr_s, mdd_s, _, _ = _equity_and_drawdown_stats(stressed, ppy)
        results.append(
            FeeStressResult(
                cost_multiplier=mult,
                effective_oneway_cost_bp=eff_bp,
                annual_cost_drag=mult * annual_base_cost,
                annual_net_return=ann_net,
                cagr=cagr_s,
                net_sharpe=sr_s,
                max_drawdown=mdd_s,
                passes_positive_return=bool(ann_net > 0.0),
            )
        )

    if gross_ann_ret <= 0.0:
        breakeven_mult = 0.0
    elif annual_base_cost <= _EPS:
        breakeven_mult = MAX_FINITE_RATIO
    else:
        breakeven_mult = min(MAX_FINITE_RATIO, gross_ann_ret / annual_base_cost)

    return CostStressSummary(
        results=tuple(results),
        baseline_oneway_cost_bp=_clean_round(baseline_bp, 4),
        gross_annual_return=_clean_round(gross_ann_ret, 6),
        cost_breakeven_mult=_clean_round(breakeven_mult, 6),
    )


# --------------------------------------------------------------------------- Causal Perturbation Helper
def check_causal_invariance(
    signal_fn: Callable[[Sequence[float]], Sequence[float]],
    series: Sequence[float],
    split_index: int,
    perturbation: float = 0.25,
    tol: float = 1e-12,
) -> bool:
    """Verify modifying future observations [split_index:] leaves prefix outputs [:split_index] invariant.

    W62 F11: a single small upward shift of the future is not a test: a function that peeks at the SIGN of the
    next move (``x[t+1] > x[t]``) is invariant to it and passed. The future is now replaced five ways and the
    prefix must be bit-identical (within ``tol``) under every one:
      1. the original small upward drift (``perturbation``),
      2. a large downward shift (flips every forward sign and level comparison),
      3. a large alternating-sign shock (flips the next-step direction at every future bar),
      4. the future reversed in time,
      5. the future removed (the function sees the prefix only; its first ``split_index`` outputs must agree).
    A signal that reads any bar >= split_index through any monotone or sign transform fails at least one.
    """
    clean = list(_ensure_finite_sequence(series, "series", min_len=2))
    if isinstance(split_index, bool) or not isinstance(split_index, int):
        raise ValueError(f"split_index must be int, got {split_index!r}")
    if not (1 <= split_index < len(clean)):
        raise ValueError(f"split_index must be in [1, {len(clean) - 1}], got {split_index}")
    pert = _ensure_finite_float(perturbation, "perturbation")
    eps = _ensure_non_negative_float(tol, "tol")
    n = len(clean)

    out_base = _ensure_finite_sequence(signal_fn(tuple(clean)), "signal_fn(base)", min_len=n)
    if len(out_base) != n:
        return False

    big = 10.0 * (max(abs(v) for v in clean) + 1.0)
    futures: List[List[float]] = []
    futures.append([clean[i] + pert * (1.0 + (i - split_index) * 0.1) for i in range(split_index, n)])
    futures.append([clean[i] - big * (1.0 + (i - split_index) * 0.1) for i in range(split_index, n)])
    futures.append([clean[i] + (big if (i - split_index) % 2 == 0 else -big) for i in range(split_index, n)])
    futures.append(list(reversed(clean[split_index:])))

    for fut in futures:
        perturbed = clean[:split_index] + fut
        out_pert = _ensure_finite_sequence(signal_fn(tuple(perturbed)), "signal_fn(perturbed)", min_len=n)
        if len(out_pert) != n:
            return False
        for i in range(split_index):
            if abs(out_base[i] - out_pert[i]) > eps:
                return False

    # Truncation: the prefix alone must reproduce the prefix outputs.
    try:
        out_trunc = _ensure_finite_sequence(signal_fn(tuple(clean[:split_index])), "signal_fn(truncated)", min_len=split_index)
    except (ValueError, IndexError, ZeroDivisionError):
        return False
    if len(out_trunc) != split_index:
        return False
    for i in range(split_index):
        if abs(out_base[i] - out_trunc[i]) > eps:
            return False
    return True


# --------------------------------------------------------------------------- Cryptographic Fingerprint & Verification
def compute_certificate_fingerprint(payload_without_hash: Mapping[str, Any]) -> str:
    """Compute deterministic 64-hex SHA-256 fingerprint over domain-tagged canonical RFC-8259 JSON."""
    if not isinstance(payload_without_hash, Mapping):
        raise ValueError("payload_without_hash must be a mapping")
    envelope = {
        "domain": CERTIFICATION_DOMAIN_TAG,
        "payload": _sanitize_json(payload_without_hash),
    }
    # The envelope is already sanitized (and _sanitize_json is idempotent on its own output), so it is dumped directly with the
    # exact _strict_json_dumps settings instead of being walked a second time. Same bytes, same fingerprint.
    canonical = json.dumps(envelope, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def verify_certificate_integrity(report: Union[CertificationReport, Mapping[str, Any]]) -> Tuple[bool, str]:
    """Verify SHA-256 tamper-evident seal on a CertificationReport or its serialized dict."""
    if isinstance(report, CertificationReport):
        observed = report.certificate_sha256
        payload = report.to_payload_without_hash()
    elif isinstance(report, Mapping):
        observed = report.get("certificate_sha256")
        payload = {k: v for k, v in report.items() if k != "certificate_sha256"}
    else:
        return False, f"Unsupported report type: {type(report).__name__}"

    if not isinstance(observed, str) or len(observed) != 64 or any(c not in _HEX_LOWER for c in observed):
        return False, "Invalid or malformed certificate_sha256 format"

    try:
        expected = compute_certificate_fingerprint(payload)
    except (TypeError, ValueError) as exc:
        return False, f"Canonical serialization failed: {exc}"

    if expected != observed:
        return False, "SHA-256 certificate mismatch: report payload was tampered or altered"
    return True, "OK"


# --------------------------------------------------------------------------- 10-Pillar Institutional Grader
def _build_pillar(
    pillar_id: str,
    score: float,
    *,
    hard_fail: bool = False,
    conditional_cap: bool = False,
    metrics: Optional[Dict[str, Any]] = None,
    findings: Sequence[str] = (),
) -> PillarScore:
    weight_dec = PILLAR_WEIGHTS[pillar_id]
    clamped = _clamp_score(score)
    score_dec = _to_decimal(clamped, f"{pillar_id}.score")
    contrib_dec = (weight_dec * score_dec).quantize(_DEC_Q4, rounding=ROUND_HALF_EVEN)
    if hard_fail or clamped < 50.0:
        status = "FAIL"
    elif conditional_cap or clamped < 70.0:
        status = "CONDITIONAL"
    else:
        status = "PASS"
    return PillarScore(
        pillar_id=pillar_id,
        name=PILLAR_NAMES[pillar_id],
        weight=float(weight_dec),
        score=clamped,
        weighted_contribution=float(contrib_dec),
        status=status,
        hard_fail=bool(hard_fail),
        conditional_cap=bool(conditional_cap),
        metrics=_sanitize_json(metrics or {}),
        findings=tuple(str(f) for f in findings),
    )


def _score_grade(composite: float, capped_conditional: bool) -> str:
    if capped_conditional:
        if composite >= 68.0:
            return "C+"
        if composite >= 60.0:
            return "C"
        return "F"
    if composite >= 93.0:
        return "A+"
    if composite >= 88.0:
        return "A"
    if composite >= 85.0:
        return "A-"
    if composite >= 80.0:
        return "B+"
    if composite >= 75.0:
        return "B"
    if composite >= 68.0:
        return "C+"
    if composite >= 60.0:
        return "C"
    return "F"


def certify_strategy_or_stack(
    benchmark_input: StrategyBenchmarkInput,
    *,
    certified_at_utc: Optional[str] = None,
) -> CertificationReport:
    """Run full 10-pillar fail-closed institutional certification and seal with SHA-256."""
    if not isinstance(benchmark_input, StrategyBenchmarkInput):
        raise ValueError(f"Expected StrategyBenchmarkInput, got {type(benchmark_input).__name__}")

    inp = benchmark_input
    # Defensive re-validation of finiteness on return series (fail-closed against mutated objects)
    _ensure_finite_sequence(inp.returns, "returns", min_len=1)
    cert_ts = _validate_utc_iso_timestamp(inp.as_of_utc if certified_at_utc is None else certified_at_utc, "certified_at_utc")

    hard_fail_reasons: List[str] = []
    conditional_cap_reasons: List[str] = []
    warnings: List[str] = []

    # Core analytics
    tail = compute_tail_metrics(inp.returns, periods_per_year=inp.periods_per_year)
    # Defensive re-check (fail closed against an object mutated after construction): never below the registry.
    if inp.n_trials < REGISTRY_TRIALS or inp.trial_families is not None:
        raise ValueError(f"certification refused: n_trials must be >= REGISTRY_TRIALS={REGISTRY_TRIALS} and families are measured, not supplied")
    # W62 F1 / W66: effective number of independent trials, families measured here from the registered trials'
    # own returns (raw N when they are not supplied)
    if inp.registered_trial_returns is not None:
        eff_info = compute_measured_effective_trials(inp.registered_trial_returns, n_trials_raw=inp.n_trials)
        n_trials_eff = float(eff_info["n_trials_effective"])
        eff_method = EFFECTIVE_N_METHOD_MEASURED
    else:
        eff_info = None
        n_trials_eff = float(inp.n_trials)
        eff_method = EFFECTIVE_N_METHOD_RAW
    psr_dsr = compute_psr_dsr(
        inp.returns,
        n_trials=inp.n_trials,
        firm_sr_sd=inp.firm_sr_sd,
        periods_per_year=inp.periods_per_year,
        n_trials_effective=n_trials_eff,
    )
    # W62 F7: PBO computed by CSCV from the candidate set when supplied; otherwise it is only the caller's word.
    pbo_val: Optional[float] = inp.pbo
    pbo_source = "NOT_SUPPLIED" if inp.pbo is None else "CALLER_ATTESTED"
    pbo_detail: Optional[Dict[str, Any]] = None
    if inp.candidate_returns is not None:
        cand_ids = sorted(inp.candidate_returns)
        n_rows = len(inp.returns)
        n_splits = 8 if n_rows >= 8 else 4
        matrix = [[inp.candidate_returns[c][t] for c in cand_ids] for t in range(n_rows)]
        pbo_detail = compute_decimal_cscv_pbo(matrix, n_splits=n_splits)
        computed_pbo = float(pbo_detail["pbo"])
        if inp.pbo is not None and abs(inp.pbo - computed_pbo) > 0.05:
            warnings.append(f"Caller PBO {inp.pbo:.3f} disagrees with computed CSCV PBO {computed_pbo:.3f}; computed value used")
        pbo_val = computed_pbo
        pbo_source = "COMPUTED_CSCV"
    # W62 F7: purged walk-forward computed from the returns themselves when long enough; it overrides the attestation.
    purged_cv_ok: Optional[bool] = inp.purged_cv_embargo_verified
    purged_cv_source = "NOT_SUPPLIED" if inp.purged_cv_embargo_verified is None else "CALLER_ATTESTED"
    purged_cv_detail: Optional[Dict[str, Any]] = None
    if len(inp.returns) >= 60:
        try:
            purged_cv_detail = compute_decimal_purged_walk_forward(
                inp.returns, n_splits=5, embargo=max(2, len(inp.returns) // 100), periods_per_year=inp.periods_per_year,
            )
        except ValueError:
            purged_cv_detail = None
        if purged_cv_detail is not None:
            purged_cv_ok = bool(
                purged_cv_detail["mean_oos_ann_sharpe"] > 0 and purged_cv_detail["positive_fold_ratio"] >= Decimal("0.6")
            )
            purged_cv_source = "COMPUTED_PURGED_WALK_FORWARD"
    cap_res = compute_aum_capacity_curve(inp)
    stress_res = run_cost_multiplier_stress(inp)

    # Ensure we always have exact 1.0x, 2.0x, 3.0x evaluations even if custom grid omitted one
    def _eval_stress_at(mult: float) -> FeeStressResult:
        found = stress_res.result_for(mult)
        if found is not None:
            return found
        tmp = run_cost_multiplier_stress(inp, cost_multipliers=(mult,))
        return tmp.results[0]

    stress_1x = _eval_stress_at(1.0)
    stress_2x = _eval_stress_at(2.0)
    stress_3x = _eval_stress_at(3.0)

    if tail.n_observations < 30:
        conditional_cap_reasons.append(
            f"Thin sample ({tail.n_observations} bars < 30 minimum; GROUND_TRUTH.md §5 forward-evidence discipline)"
        )

    # ---- Pillar 1: Causal Integrity (12%) ----
    p1_findings: List[str] = []
    p1_hard_fail = False
    p1_cond_cap = False
    # W66 (R-197): run the causal check here when the signal is supplied. It replaces the future five ways at three
    # split points (check_causal_invariance); a reversed or replaced future is the lookahead shuffle, so one
    # computed pass answers both flags. A computed fail is a hard fail whatever the caller attested, and a failure
    # the caller reports is a hard fail whatever the computed check says (a caller's word can only lower a verdict).
    causal_source = EVIDENCE_NOT_SUPPLIED
    causal_computed: Optional[bool] = None
    if inp.signal_fn is not None and inp.signal_series is not None:
        n_sig = len(inp.signal_series)
        try:
            causal_computed = all(
                check_causal_invariance(inp.signal_fn, inp.signal_series, split_index=s)
                for s in sorted({max(1, n_sig // 4), n_sig // 2, min(n_sig - 1, (3 * n_sig) // 4)})
            )
        except Exception as exc:  # a signal that raises on a perturbed or shortened input is not proven causal
            causal_computed = False
            p1_findings.append(f"Causal check raised {type(exc).__name__}: treated as a failed proof")
        causal_source = EVIDENCE_COMPUTED_CAUSAL
        if causal_computed is False:
            p1_hard_fail = True
            msg = "Computed causal invariance FAILED: the signal's past changes when the future is replaced (GROUND_TRUTH.md §6.5)"
            p1_findings.append(msg)
            hard_fail_reasons.append(msg)

    if inp.lookahead_shuffle_passed is False:
        p1_hard_fail = True
        msg = "Lookahead label-shuffling test FAILED (GROUND_TRUTH.md §6.5 mandatory gate)"
        p1_findings.append(msg)
        hard_fail_reasons.append(msg)
    elif inp.lookahead_shuffle_passed is None and causal_computed is None:
        p1_cond_cap = True
        msg = "UNVERIFIED_ATTESTATION: lookahead_shuffle_passed not provided"
        p1_findings.append(msg)
        conditional_cap_reasons.append(msg)

    if inp.future_perturbation_passed is False:
        p1_hard_fail = True
        msg = "Future-perturbation causal invariance test FAILED (GROUND_TRUTH.md §0.2)"
        p1_findings.append(msg)
        hard_fail_reasons.append(msg)
    elif inp.future_perturbation_passed is None and causal_computed is None:
        p1_cond_cap = True
        msg = "UNVERIFIED_ATTESTATION: future_perturbation_passed not provided"
        p1_findings.append(msg)
        conditional_cap_reasons.append(msg)

    if causal_computed is None and (inp.lookahead_shuffle_passed is True or inp.future_perturbation_passed is True):
        causal_source = EVIDENCE_CALLER_ATTESTED
        p1_cond_cap = True
        msg = ("UNVERIFIED_ATTESTATION: causal tests are caller-attested, not computed "
               "(supply signal_fn and signal_series so the certifier runs check_causal_invariance)")
        p1_findings.append(msg)
        conditional_cap_reasons.append(msg)

    def _causal_flag(caller: Optional[bool]) -> Optional[bool]:
        if caller is False:
            return False
        return caller if causal_computed is None else causal_computed

    lookahead_eff = _causal_flag(inp.lookahead_shuffle_passed)
    future_eff = _causal_flag(inp.future_perturbation_passed)

    if p1_hard_fail:
        p1_score = 0.0
    else:
        p1_score = 70.0
        if inp.arrival_latency_modeled is True:
            p1_score += 15.0
        elif inp.arrival_latency_modeled is None:
            p1_cond_cap = True
            msg = "UNVERIFIED_ATTESTATION: arrival_latency_modeled not provided"
            p1_findings.append(msg)
            conditional_cap_reasons.append(msg)
            p1_score += 7.5
        else:
            p1_findings.append("Data arrival latency not explicitly modeled (GROUND_TRUTH.md §6.1)")
            warnings.append("Arrival latency unmodeled")
        if inp.day_late_sharpe is not None:
            p1_score += _linear_scale(inp.day_late_sharpe, 0.0, 0.50, 0.0, 15.0)
            if inp.day_late_sharpe <= 0.0:
                p1_findings.append(f"1-day-late signal Sharpe is non-positive ({inp.day_late_sharpe:.3f})")
                warnings.append("1-day-late Sharpe <= 0")
        else:
            p1_score += 7.5
            p1_findings.append("1-day-late Sharpe not supplied (partial credit applied)")
        if p1_cond_cap:
            p1_score = min(max(p1_score, 55.0), 65.0)

    p1 = _build_pillar(
        "causal_integrity",
        p1_score,
        hard_fail=p1_hard_fail,
        conditional_cap=p1_cond_cap,
        metrics={
            "lookahead_shuffle_passed": lookahead_eff,
            "future_perturbation_passed": future_eff,
            "causal_source": causal_source,
            "arrival_latency_modeled": inp.arrival_latency_modeled,
            "day_late_sharpe": inp.day_late_sharpe,
        },
        findings=p1_findings,
    )

    # ---- Pillar 2: Execution Cost Resilience 1x/2x/3x (12%) ----
    p2_findings: List[str] = []
    p2_hard_fail = False
    p2_cond_cap = False

    if stress_2x.annual_net_return <= 0.0:
        p2_hard_fail = True
        msg = (
            f"2.0x execution cost stress yields non-positive net return "
            f"({stress_2x.annual_net_return:.4%}, Sharpe {stress_2x.net_sharpe:.3f})"
        )
        p2_findings.append(msg)
        hard_fail_reasons.append(msg)

    # W66 (R-197): when the returns are declared gross (booked before costs, e.g. at mid) the certifier charges the
    # spread, fee and slippage itself at 1x/2x/3x (_reconstruct_gross_returns), so a fill at mid cannot survive the
    # 2x hard gate. Returns declared net carry the caller's word for that, which only caps the verdict.
    execution_source = EVIDENCE_COMPUTED_COSTS if not inp.returns_are_net_of_base_costs else (
        EVIDENCE_NOT_SUPPLIED if inp.no_mid_fills_verified is None else EVIDENCE_CALLER_ATTESTED
    )
    no_mid_fills_capped = False
    if inp.no_mid_fills_verified is False:
        p2_cond_cap = True
        msg = "Execution realism gap: no-mid-fills invariant unverified (GROUND_TRUTH.md §6.2)"
        p2_findings.append(msg)
        conditional_cap_reasons.append(msg)
    elif execution_source == EVIDENCE_NOT_SUPPLIED:
        p2_cond_cap = True
        no_mid_fills_capped = True
        msg = "UNVERIFIED_ATTESTATION: no_mid_fills_verified not provided"
        p2_findings.append(msg)
        conditional_cap_reasons.append(msg)
    elif execution_source == EVIDENCE_CALLER_ATTESTED:
        p2_cond_cap = True
        no_mid_fills_capped = True
        msg = ("UNVERIFIED_ATTESTATION: no_mid_fills_verified is caller-attested on returns declared net of costs "
               "(supply gross returns, returns_are_net_of_base_costs=False, so the certifier charges the costs itself)")
        p2_findings.append(msg)
        conditional_cap_reasons.append(msg)

    if stress_3x.annual_net_return <= 0.0 and not p2_hard_fail:
        p2_findings.append(f"3.0x extreme cost stress turns negative ({stress_3x.annual_net_return:.4%})")
        warnings.append("3.0x cost stress negative")

    p2_score = (
        _linear_scale(stress_1x.net_sharpe, 0.0, 1.50, 0.0, 25.0)
        + _linear_scale(stress_2x.net_sharpe, 0.0, 1.00, 0.0, 35.0)
        + _linear_scale(stress_3x.net_sharpe, 0.0, 0.50, 0.0, 20.0)
        + _linear_scale(stress_res.cost_breakeven_mult, 1.0, 4.0, 0.0, 20.0)
    )
    if p2_hard_fail:
        p2_score = min(p2_score, 20.0)
    if inp.no_mid_fills_verified is False:
        p2_score = min(p2_score, 25.0)
    elif no_mid_fills_capped and not p2_hard_fail:
        p2_score = min(p2_score, 65.0)

    p2 = _build_pillar(
        "execution_cost_resilience",
        p2_score,
        hard_fail=p2_hard_fail,
        conditional_cap=p2_cond_cap,
        metrics={
            "baseline_oneway_cost_bp": stress_res.baseline_oneway_cost_bp,
            "net_sharpe_1x": _clean_round(stress_1x.net_sharpe, 6),
            "net_sharpe_2x": _clean_round(stress_2x.net_sharpe, 6),
            "net_sharpe_3x": _clean_round(stress_3x.net_sharpe, 6),
            "annual_net_return_2x": _clean_round(stress_2x.annual_net_return, 6),
            "cost_breakeven_mult": stress_res.cost_breakeven_mult,
            "no_mid_fills_verified": inp.no_mid_fills_verified,
            "returns_are_net_of_base_costs": inp.returns_are_net_of_base_costs,
            "execution_realism_source": execution_source,
        },
        findings=p2_findings,
    )

    # ---- Pillar 3: AUM Capacity Scaling ($100k -> $250M) (10%) ----
    p3_findings: List[str] = []
    p3_cond_cap = False
    be_aum = cap_res.breakeven_aum_usd

    if be_aum < 100_000.0:
        p3_score = _linear_scale(be_aum, 0.0, 100_000.0, 0.0, 20.0)
        p3_cond_cap = True
        msg = f"AUM capacity below $100k minimum institutional tier (breakeven=${be_aum:,.2f})"
        p3_findings.append(msg)
        conditional_cap_reasons.append(msg)
    elif be_aum < 1_000_000.0:
        p3_score = 20.0 + _linear_scale(math.log10(be_aum), 5.0, 6.0, 0.0, 25.0)
    elif be_aum < 10_000_000.0:
        p3_score = 45.0 + _linear_scale(math.log10(be_aum), 6.0, 7.0, 0.0, 25.0)
    elif be_aum < 50_000_000.0:
        p3_score = 70.0 + _linear_scale(math.log10(be_aum), 7.0, math.log10(50_000_000.0), 0.0, 18.0)
    elif be_aum < 250_000_000.0:
        p3_score = 88.0 + _linear_scale(math.log10(be_aum), math.log10(50_000_000.0), math.log10(250_000_000.0), 0.0, 12.0)
    else:
        p3_score = 100.0

    # Check $10M tier POV liquidity cliff
    pov_10m = next((pt.participation_rate for pt in cap_res.points if abs(pt.aum_usd - 10_000_000.0) <= 1.0), None)
    if pov_10m is not None and pov_10m > 0.25:
        p3_score = max(0.0, p3_score - 15.0)
        p3_findings.append(f"$10M AUM participation rate ({pov_10m:.2%}) exceeds 25% daily ADV liquidity threshold")
        warnings.append("High POV at $10M tier")

    p3 = _build_pillar(
        "aum_capacity_scaling",
        p3_score,
        conditional_cap=p3_cond_cap,
        metrics={
            "breakeven_aum_usd": be_aum,
            "zero_alpha_aum_usd": cap_res.zero_alpha_aum_usd,
            "zero_impact_sharpe": cap_res.zero_impact_sharpe,
            "effective_adv_usd": cap_res.effective_adv_usd,
            "pov_at_10m": None if pov_10m is None else _clean_round(pov_10m, 8),
        },
        findings=p3_findings,
    )

    # ---- Pillar 4: Tail Risk CVaR 99% & Drawdown Duration (10%) ----
    p4_findings: List[str] = []
    p4_hard_fail = False
    p4_cond_cap = False

    if tail.max_drawdown >= 0.40:
        p4_hard_fail = True
        msg = f"Extreme max drawdown {tail.max_drawdown:.2%} >= 40% institutional survival ceiling"
        p4_findings.append(msg)
        hard_fail_reasons.append(msg)
    elif tail.max_drawdown >= 0.25:
        p4_cond_cap = True
        msg = f"Max drawdown {tail.max_drawdown:.2%} breaches 25% APEX PORTFOLIO_GATES ceiling"
        p4_findings.append(msg)
        conditional_cap_reasons.append(msg)

    # Convert drawdown duration bars to calendar-day equivalent
    dd_days = tail.max_drawdown_duration_bars * (365.0 / float(inp.periods_per_year))
    tail_hygiene = 5.0
    if tail.skewness < -1.5:
        tail_hygiene -= 2.5
        p4_findings.append(f"Severe negative return skewness ({tail.skewness:.3f})")
    if tail.excess_kurtosis > 15.0:
        tail_hygiene -= 2.5
        p4_findings.append(f"Heavy leptokurtic tails (excess kurtosis {tail.excess_kurtosis:.2f})")

    p4_score = (
        _linear_scale(tail.cvar_99, 0.10, 0.025, 0.0, 30.0)
        + _linear_scale(tail.max_drawdown, 0.25, 0.08, 0.0, 25.0)
        + _linear_scale(dd_days, 180.0, 30.0, 0.0, 20.0)
        + _linear_scale(tail.ulcer_index, 15.0, 3.0, 0.0, 10.0)
        + _linear_scale(tail.omega_ratio, 1.0, 1.5, 0.0, 10.0)
        + max(0.0, tail_hygiene)
    )

    p4 = _build_pillar(
        "tail_risk_drawdown",
        p4_score,
        hard_fail=p4_hard_fail,
        conditional_cap=p4_cond_cap,
        metrics={
            "var_95": tail.var_95,
            "var_99": tail.var_99,
            "cvar_95": tail.cvar_95,
            "cvar_99": tail.cvar_99,
            "max_drawdown": tail.max_drawdown,
            "max_drawdown_duration_bars": tail.max_drawdown_duration_bars,
            "ulcer_index": tail.ulcer_index,
            "omega_ratio": tail.omega_ratio,
            "calmar": tail.calmar,
            "sortino": tail.sortino,
            "skewness": tail.skewness,
            "excess_kurtosis": tail.excess_kurtosis,
        },
        findings=p4_findings,
    )

    # ---- Pillar 5: 7-Crisis Shock Survival (10%) ----
    p5_findings: List[str] = []
    p5_hard_fail = False
    p5_cond_cap = False

    covered_canonical = [cid for cid in CANONICAL_CRISIS_SCENARIOS if cid in inp.crisis_drawdowns]
    uncovered_canonical = [cid for cid in CANONICAL_CRISIS_SCENARIOS if cid not in inp.crisis_drawdowns]
    total_canonical = len(CANONICAL_CRISIS_SCENARIOS)

    survived_count = 0
    insolvency_count = 0
    worst_crisis_dd = 0.0
    for cid in covered_canonical:
        loss = inp.crisis_drawdowns[cid]
        if loss > worst_crisis_dd:
            worst_crisis_dd = loss
        if loss >= 0.50:
            insolvency_count += 1
            p5_findings.append(f"Crisis insolvency breach in {cid}: loss={loss:.2%} (>= 50%)")
        elif loss < 0.35:
            survived_count += 1
        else:
            p5_findings.append(f"Severe crisis drawdown in {cid}: loss={loss:.2%} (35%-50%)")

    if uncovered_canonical:
        p5_cond_cap = True
        msg = f"Incomplete 7-crisis stress coverage ({len(covered_canonical)}/{total_canonical} covered; uncovered {len(uncovered_canonical)})"
        p5_findings.append(msg)
        conditional_cap_reasons.append(msg)

    if insolvency_count >= 2:
        p5_hard_fail = True
        msg = f"Failed survival in {insolvency_count}/7 historical crisis scenarios (loss >= 50%)"
        p5_findings.append(msg)
        hard_fail_reasons.append(msg)
    elif insolvency_count == 1:
        p5_cond_cap = True
        msg = "Single historical crisis scenario suffered insolvency-level drawdown (>= 50%)"
        p5_findings.append(msg)
        conditional_cap_reasons.append(msg)

    coverage_ratio = len(covered_canonical) / float(total_canonical)
    survival_ratio = survived_count / float(total_canonical)
    severity_pts = _linear_scale(worst_crisis_dd, 0.35, 0.10, 0.0, 25.0) if covered_canonical else 0.0
    p5_score = 60.0 * survival_ratio + severity_pts + 15.0 * coverage_ratio
    if p5_hard_fail:
        p5_score = min(p5_score, 25.0)

    p5 = _build_pillar(
        "crisis_shock_survival",
        p5_score,
        hard_fail=p5_hard_fail,
        conditional_cap=p5_cond_cap,
        metrics={
            "covered_scenarios": len(covered_canonical),
            "total_canonical_scenarios": total_canonical,
            "survived_scenarios": survived_count,
            "insolvency_scenarios": insolvency_count,
            "worst_crisis_drawdown": _clean_round(worst_crisis_dd, 6),
            # Wave 46-B: named for what it is (an empty list means full 7/7 coverage), so a dashboard never
            # mistakes complete coverage for a "MISSING" field; the coverage status states it in one token.
            "uncovered_crisis_scenarios": uncovered_canonical,
            "crisis_coverage_status": "COMPLETE" if not uncovered_canonical else "INCOMPLETE",
        },
        findings=p5_findings,
    )

    # ---- Pillar 6: Factor Orthogonality / ENB (8%) ----
    p6_findings: List[str] = []
    if inp.sleeve_returns is not None:
        ortho = compute_sleeve_orthogonality(inp.sleeve_returns, inp.sleeve_weights)
        enb_val = ortho["effective_num_bets"]
        max_corr_val = ortho["max_pairwise_corr"]
    else:
        enb_val = inp.effective_num_bets
        max_corr_val = inp.max_pairwise_corr

    p6_score = (
        _linear_scale(enb_val, 1.0, 4.0, 15.0, 50.0)
        + _linear_scale(max_corr_val, 0.85, 0.25, 0.0, 30.0)
        + _linear_scale(inp.btc_beta_abs, 0.75, 0.15, 0.0, 20.0)
    )
    if enb_val < 2.0:
        p6_findings.append(f"Low Effective Number of Bets (ENB={enb_val:.2f} < 2.0): concentrated factor exposure")
    if max_corr_val > 0.65:
        p6_findings.append(f"High inter-sleeve correlation (max |corr|={max_corr_val:.2f} > 0.65)")

    p6 = _build_pillar(
        "factor_orthogonality_enb",
        p6_score,
        metrics={
            "effective_num_bets": _clean_round(enb_val, 6),
            "max_pairwise_corr": _clean_round(max_corr_val, 6),
            "btc_beta_abs": _clean_round(inp.btc_beta_abs, 6),
        },
        findings=p6_findings,
    )

    # ---- Pillar 7: Deflated Sharpe & PBO Discipline (12%) ----
    p7_findings: List[str] = []
    p7_hard_fail = False
    p7_cond_cap = False
    high_sharpe_skepticism = False

    dsr_val = psr_dsr["dsr"]
    psr_val = psr_dsr["psr"]
    exp_max_sr_ann = psr_dsr["expected_max_sharpe_ann"]

    dsr_pts = (
        _linear_scale(dsr_val, 0.0, 0.90, 0.0, 30.0)
        + _linear_scale(dsr_val, 0.90, 0.95, 0.0, 5.0)
    )
    p7_unverified = False
    if pbo_val is None:
        pbo_pts = 15.0
        p7_cond_cap = True
        p7_unverified = True
        msg = "UNVERIFIED_ATTESTATION: pbo not provided"
        p7_findings.append(msg)
        conditional_cap_reasons.append(msg)
    else:
        pbo_pts = (
            _linear_scale(pbo_val, 0.60, 0.25, 0.0, 24.0)
            + _linear_scale(pbo_val, 0.25, 0.10, 0.0, 6.0)
        )
        if pbo_source == "CALLER_ATTESTED":
            p7_cond_cap = True
            p7_unverified = True
            msg = "UNVERIFIED_ATTESTATION: pbo is caller-supplied, not computed (supply candidate_returns for CSCV)"
            p7_findings.append(msg)
            conditional_cap_reasons.append(msg)
    if purged_cv_ok is True:
        cv_pts = 15.0
        if purged_cv_source == "CALLER_ATTESTED":
            p7_cond_cap = True
            p7_unverified = True
            msg = "UNVERIFIED_ATTESTATION: purged CV is caller-attested, not computed (< 60 bars)"
            p7_findings.append(msg)
            conditional_cap_reasons.append(msg)
    elif purged_cv_ok is None:
        cv_pts = 7.5
        p7_cond_cap = True
        p7_unverified = True
        msg = "UNVERIFIED_ATTESTATION: purged_cv_embargo_verified not provided"
        p7_findings.append(msg)
        conditional_cap_reasons.append(msg)
    else:
        cv_pts = 0.0
        p7_findings.append("Purged K-fold CV with embargo not verified (GROUND_TRUTH.md §6.3)")

    if inp.holdout_sharpe is not None:
        hold_pts = _linear_scale(inp.holdout_sharpe, 0.0, 0.50, 0.0, 10.0)
        if inp.holdout_sharpe < HOLDOUT_SHARPE_GATE:
            p7_hard_fail = True
            msg = f"Holdout Sharpe ({inp.holdout_sharpe:.3f}) below the {HOLDOUT_SHARPE_GATE:.2f} holdout survival gate (GROUND_TRUTH.md §5)"
            p7_findings.append(msg)
            hard_fail_reasons.append(msg)
    else:
        hold_pts = 0.0
        p7_cond_cap = True
        msg = "UNVERIFIED_ATTESTATION: out-of-sample holdout Sharpe not supplied"
        p7_findings.append(msg)
        conditional_cap_reasons.append(msg)

    # Forward paper run (GROUND_TRUTH §5: a gate pass earns a forward run; the run itself is a hard gate)
    if inp.forward_sharpe is not None:
        if inp.forward_sharpe <= 0.0:
            p7_hard_fail = True
            msg = f"Forward paper-run Sharpe ({inp.forward_sharpe:.3f}) is not positive"
            p7_findings.append(msg)
            hard_fail_reasons.append(msg)
    else:
        p7_cond_cap = True
        msg = "UNVERIFIED_ATTESTATION: forward paper-run Sharpe not supplied (gates earn a forward run, not capital)"
        p7_findings.append(msg)
        conditional_cap_reasons.append(msg)

    if pbo_val is not None and pbo_val > PBO_HARD_GATE:
        p7_hard_fail = True
        msg = f"PBO={pbo_val:.3f} > {PBO_HARD_GATE:.2f} ({pbo_source}): the selection is more likely overfit than not"
        p7_findings.append(msg)
        hard_fail_reasons.append(msg)

    # DSR gate (GROUND_TRUTH §5 PORTFOLIO_GATES): below the gate FAILS, it does not merely cap the grade (W62 F7).
    if dsr_val < DSR_GATE:
        p7_hard_fail = True
        raw_lbl = "" if psr_dsr.get("dsr_raw_n") is None else f"; raw-N DSR={psr_dsr['dsr_raw_n']:.3f} at N={inp.n_trials}"
        msg = (
            f"DSR={dsr_val:.3f} at effective N={n_trials_eff:.2f} ({eff_method}){raw_lbl} "
            f"below the {DSR_GATE:.2f} gate (GROUND_TRUTH.md §5)"
        )
        p7_findings.append(msg)
        hard_fail_reasons.append(msg)

    trades_pts = _linear_scale(float(inp.trade_count), 0.0, 100.0, 0.0, 10.0)
    if inp.trade_count < 100:
        p7_findings.append(f"Trade count ({inp.trade_count}) below 100 APEX PORTFOLIO_GATES minimum")

    p7_score = dsr_pts + pbo_pts + cv_pts + hold_pts + trades_pts

    # High-Sharpe-Is-A-Bug institutional skepticism rule (GROUND_TRUTH.md §6.3)
    if stress_1x.net_sharpe >= 3.0:
        unproven_reasons: List[str] = []
        if dsr_val < DSR_GATE:
            unproven_reasons.append(f"DSR={dsr_val:.3f} < {DSR_GATE:.2f}")
        if pbo_val is None:
            unproven_reasons.append("PBO unverified")
        elif pbo_val > 0.25:
            unproven_reasons.append(f"PBO={pbo_val:.3f} > 0.25")
        if stress_2x.net_sharpe < 1.0:
            unproven_reasons.append(f"2x-cost Sharpe={stress_2x.net_sharpe:.3f} < 1.0")
        if purged_cv_ok is not True:
            unproven_reasons.append("purged CV unverified")
        if inp.holdout_sharpe is None or inp.holdout_sharpe < HOLDOUT_SHARPE_GATE:
            unproven_reasons.append("holdout Sharpe unverified or < 0.50")

        if unproven_reasons:
            high_sharpe_skepticism = True
            p7_score = max(0.0, p7_score - 40.0)
            detail = "; ".join(unproven_reasons)
            msg = (
                f"High-Sharpe skepticism triggered (headline 1x Sharpe={stress_1x.net_sharpe:.2f} >= 3.0 "
                f"without full anti-overfit proof: {detail})"
            )
            p7_findings.append(msg)
            if dsr_val < 0.50 or (pbo_val is not None and pbo_val > PBO_HARD_GATE):
                p7_hard_fail = True
                hard_fail_reasons.append(msg)
            else:
                p7_cond_cap = True
                conditional_cap_reasons.append(msg)

    if p7_unverified and not p7_hard_fail and not high_sharpe_skepticism:
        p7_score = min(max(p7_score, 55.0), 68.0)

    p7 = _build_pillar(
        "dsr_pbo_discipline",
        p7_score,
        hard_fail=p7_hard_fail,
        conditional_cap=p7_cond_cap,
        metrics={
            "psr": psr_val,
            "dsr": dsr_val,
            "dsr_effective_n": dsr_val,
            "dsr_raw_n": psr_dsr.get("dsr_raw_n"),
            "dsr_gate": DSR_GATE,
            "n_trials": inp.n_trials,
            "n_trials_effective": n_trials_eff,
            "effective_n_method": eff_method,
            "effective_n_families": None if eff_info is None else eff_info["families"],
            "effective_n_family_count": None if eff_info is None else eff_info["n_families"],
            "effective_n_link_corr": None if eff_info is None else eff_info["link_corr"],
            "firm_sr_sd": inp.firm_sr_sd,
            "expected_max_sharpe_ann": exp_max_sr_ann,
            "expected_max_sharpe_ann_raw_n": psr_dsr.get("expected_max_sharpe_ann_raw_n"),
            "pbo": pbo_val,
            "pbo_source": pbo_source,
            "pbo_cscv": None if pbo_detail is None else {k: v for k, v in pbo_detail.items()},
            "purged_cv_embargo_verified": purged_cv_ok,
            "purged_cv_source": purged_cv_source,
            "purged_cv_mean_oos_ann_sharpe": None if purged_cv_detail is None else purged_cv_detail["mean_oos_ann_sharpe"],
            "purged_cv_positive_fold_ratio": None if purged_cv_detail is None else purged_cv_detail["positive_fold_ratio"],
            "holdout_sharpe": inp.holdout_sharpe,
            "forward_sharpe": inp.forward_sharpe,
            "trade_count": inp.trade_count,
            "high_sharpe_skepticism_triggered": high_sharpe_skepticism,
        },
        findings=p7_findings,
    )

    # ---- Pillar 8: OMS Kill-Switch & Reconciliation Safety (10%) ----
    p8_findings: List[str] = []
    p8_hard_fail = False
    p8_cond_cap = False
    if inp.execution_mode != EXECUTION_MODE_GUARD:
        p8_hard_fail = True
        msg = f"Invalid execution_mode {inp.execution_mode!r}: offline certifier requires {EXECUTION_MODE_GUARD!r}"
        p8_findings.append(msg)
        hard_fail_reasons.append(msg)
    if inp.live_order_path_verified is False:
        p8_hard_fail = True
        msg = "Unverified live-order path isolation (GROUND_TRUTH.md §0.1, §4)"
        p8_findings.append(msg)
        hard_fail_reasons.append(msg)
    elif inp.live_order_path_verified is None:
        p8_cond_cap = True
        msg = "UNVERIFIED_ATTESTATION: live_order_path_verified not provided"
        p8_findings.append(msg)
        conditional_cap_reasons.append(msg)
    if inp.kill_switch_verified is False:
        p8_hard_fail = True
        msg = "HALT/FLATTEN kill-switch safety unverified (GROUND_TRUTH.md §4, §6.4)"
        p8_findings.append(msg)
        hard_fail_reasons.append(msg)
    elif inp.kill_switch_verified is None:
        p8_cond_cap = True
        msg = "UNVERIFIED_ATTESTATION: kill_switch_verified not provided"
        p8_findings.append(msg)
        conditional_cap_reasons.append(msg)
    if inp.reductions_never_blocked is False:
        p8_hard_fail = True
        msg = "Reductions-never-blocked invariant unverified (order_gate.py:6)"
        p8_findings.append(msg)
        hard_fail_reasons.append(msg)
    elif inp.reductions_never_blocked is None:
        p8_cond_cap = True
        msg = "UNVERIFIED_ATTESTATION: reductions_never_blocked not provided"
        p8_findings.append(msg)
        conditional_cap_reasons.append(msg)

    if p8_hard_fail:
        p8_score = 0.0
    else:
        def _att_pts(v: Optional[bool], full: float, neutral: float) -> float:
            return full if v is True else (neutral if v is None else 0.0)

        if inp.idempotent_cloid_verified is None:
            p8_cond_cap = True
            msg = "UNVERIFIED_ATTESTATION: idempotent_cloid_verified not provided"
            p8_findings.append(msg)
            conditional_cap_reasons.append(msg)
        elif inp.idempotent_cloid_verified is False:
            p8_findings.append("Idempotent client order ID lifecycle unverified")
        if inp.reconciliation_verified is None:
            p8_cond_cap = True
            msg = "UNVERIFIED_ATTESTATION: reconciliation_verified not provided"
            p8_findings.append(msg)
            conditional_cap_reasons.append(msg)
        elif inp.reconciliation_verified is False:
            p8_findings.append("Journal-vs-exchange fill reconciliation unverified")
        if inp.paper_live_separation_verified is None:
            p8_cond_cap = True
            msg = "UNVERIFIED_ATTESTATION: paper_live_separation_verified not provided"
            p8_findings.append(msg)
            conditional_cap_reasons.append(msg)
        elif inp.paper_live_separation_verified is False:
            p8_findings.append("Paper/live account separation unverified")

        p8_score = (
            _att_pts(inp.live_order_path_verified, 20.0, 12.0)
            + _att_pts(inp.idempotent_cloid_verified, 20.0, 11.0)
            + _att_pts(inp.reconciliation_verified, 20.0, 11.0)
            + _att_pts(inp.kill_switch_verified, 10.0, 6.0)
            + _att_pts(inp.reductions_never_blocked, 10.0, 6.0)
            + _att_pts(inp.paper_live_separation_verified, 20.0, 11.0)
        )
        if p8_cond_cap:
            p8_score = min(p8_score, 68.0)

    p8 = _build_pillar(
        "oms_kill_switch_safety",
        p8_score,
        hard_fail=p8_hard_fail,
        conditional_cap=p8_cond_cap,
        metrics={
            "execution_mode": inp.execution_mode,
            "live_order_path_verified": inp.live_order_path_verified,
            "idempotent_cloid_verified": inp.idempotent_cloid_verified,
            "reconciliation_verified": inp.reconciliation_verified,
            "kill_switch_verified": inp.kill_switch_verified,
            "reductions_never_blocked": inp.reductions_never_blocked,
            "paper_live_separation_verified": inp.paper_live_separation_verified,
        },
        findings=p8_findings,
    )

    # ---- Pillar 9: Data Freshness / Fail-Closed Discipline (8%) ----
    p9_findings: List[str] = []
    p9_hard_fail = False
    p9_cond_cap = False

    if inp.nan_inf_guard_verified is False:
        p9_hard_fail = True
        msg = "NaN/Inf fail-closed input guard unverified"
        p9_findings.append(msg)
        hard_fail_reasons.append(msg)
    elif inp.nan_inf_guard_verified is None:
        p9_cond_cap = True
        msg = "UNVERIFIED_ATTESTATION: nan_inf_guard_verified not provided"
        p9_findings.append(msg)
        conditional_cap_reasons.append(msg)
    if inp.closed_bar_only_verified is None:
        p9_cond_cap = True
        msg = "UNVERIFIED_ATTESTATION: closed_bar_only_verified not provided"
        p9_findings.append(msg)
        conditional_cap_reasons.append(msg)
    if inp.schema_hash_verified is None:
        p9_cond_cap = True
        msg = "UNVERIFIED_ATTESTATION: schema_hash_verified not provided"
        p9_findings.append(msg)
        conditional_cap_reasons.append(msg)

    if inp.data_age_hours > 2.0 * inp.max_data_age_hours:
        p9_hard_fail = True
        msg = f"Severely stale data: age={inp.data_age_hours:.1f}h > 2x limit ({2.0 * inp.max_data_age_hours:.1f}h)"
        p9_findings.append(msg)
        hard_fail_reasons.append(msg)
    elif inp.data_age_hours > inp.max_data_age_hours:
        p9_cond_cap = True
        msg = f"Stale data: age={inp.data_age_hours:.1f}h exceeds {inp.max_data_age_hours:.1f}h hold limit (GROUND_TRUTH.md §2)"
        p9_findings.append(msg)
        conditional_cap_reasons.append(msg)

    if inp.clock_skew_seconds > 30.0:
        p9_cond_cap = True
        msg = f"Excessive PC-vs-venue clock skew ({inp.clock_skew_seconds:.2f}s > 30s)"
        p9_findings.append(msg)
        conditional_cap_reasons.append(msg)

    if inp.data_age_hours <= 0.25 * inp.max_data_age_hours:
        fresh_pts = 35.0
    elif inp.data_age_hours <= inp.max_data_age_hours:
        fresh_pts = _linear_scale(inp.data_age_hours, inp.max_data_age_hours, 0.25 * inp.max_data_age_hours, 15.0, 35.0)
    else:
        fresh_pts = 0.0

    skew_pts = _linear_scale(inp.clock_skew_seconds, inp.max_clock_skew_seconds, 1.0, 0.0, 20.0)
    p9_score = (
        fresh_pts
        + skew_pts
        + (20.0 if inp.nan_inf_guard_verified is True else (10.0 if inp.nan_inf_guard_verified is None else 0.0))
        + (15.0 if inp.closed_bar_only_verified is True else (7.5 if inp.closed_bar_only_verified is None else 0.0))
        + (10.0 if inp.schema_hash_verified is True else (5.0 if inp.schema_hash_verified is None else 0.0))
    )
    if p9_hard_fail:
        p9_score = min(p9_score, 20.0)
    elif p9_cond_cap:
        p9_score = min(p9_score, 68.0)

    p9 = _build_pillar(
        "data_freshness_fail_closed",
        p9_score,
        hard_fail=p9_hard_fail,
        conditional_cap=p9_cond_cap,
        metrics={
            "data_age_hours": inp.data_age_hours,
            "max_data_age_hours": inp.max_data_age_hours,
            "clock_skew_seconds": inp.clock_skew_seconds,
            "max_clock_skew_seconds": inp.max_clock_skew_seconds,
            "nan_inf_guard_verified": inp.nan_inf_guard_verified,
            "closed_bar_only_verified": inp.closed_bar_only_verified,
            "schema_hash_verified": inp.schema_hash_verified,
        },
        findings=p9_findings,
    )

    # ---- Pillar 10: Cryptographic Auditability (8%) ----
    p10_findings: List[str] = []
    p10_cond_cap = False
    # Runtime RFC-8259 JSON verification check
    rfc8259_strict_ok = True
    try:
        _strict_json_dumps(
            {
                "tail": tail.to_dict(),
                "capacity": cap_res.to_dict(),
                "stress": stress_res.to_dict(),
                "psr_dsr": psr_dsr,
            }
        )
    except (TypeError, ValueError):
        rfc8259_strict_ok = False
        msg = "Strict RFC-8259 JSON (allow_nan=False) serialization check failed"
        p10_findings.append(msg)
        hard_fail_reasons.append(msg)

    p10_score = (
        (25.0 if inp.hash_chain_ledger_verified is True else (12.5 if inp.hash_chain_ledger_verified is None else 0.0))
        + (25.0 if inp.deterministic_replay_verified is True else (12.5 if inp.deterministic_replay_verified is None else 0.0))
        + (25.0 if rfc8259_strict_ok else 0.0)
        + (25.0 if inp.registry_trial_logged is True else (12.5 if inp.registry_trial_logged is None else 0.0))
    )
    if inp.hash_chain_ledger_verified is None:
        p10_cond_cap = True
        msg = "UNVERIFIED_ATTESTATION: hash_chain_ledger_verified not provided"
        p10_findings.append(msg)
        conditional_cap_reasons.append(msg)
    elif inp.hash_chain_ledger_verified is False:
        p10_findings.append("Append-only hash-chain ledger verification not attested")
    if inp.deterministic_replay_verified is None:
        p10_cond_cap = True
        msg = "UNVERIFIED_ATTESTATION: deterministic_replay_verified not provided"
        p10_findings.append(msg)
        conditional_cap_reasons.append(msg)
    elif inp.deterministic_replay_verified is False:
        p10_findings.append("Bit-for-bit deterministic replay not attested")
    if inp.registry_trial_logged is None:
        p10_cond_cap = True
        msg = "UNVERIFIED_ATTESTATION: registry_trial_logged not provided"
        p10_findings.append(msg)
        conditional_cap_reasons.append(msg)
    elif inp.registry_trial_logged is False:
        p10_findings.append("Pre-run HL_EDGE trial registration not attested (GROUND_TRUTH.md §5)")
    if p10_cond_cap and rfc8259_strict_ok:
        p10_score = min(p10_score, 68.0)

    p10 = _build_pillar(
        "cryptographic_auditability",
        p10_score,
        hard_fail=not rfc8259_strict_ok,
        conditional_cap=p10_cond_cap,
        metrics={
            "hash_chain_ledger_verified": inp.hash_chain_ledger_verified,
            "deterministic_replay_verified": inp.deterministic_replay_verified,
            "rfc8259_json_strict": rfc8259_strict_ok,
            "registry_trial_logged": inp.registry_trial_logged,
            "fingerprint_domain": CERTIFICATION_DOMAIN_TAG,
        },
        findings=p10_findings,
    )

    pillars: Tuple[PillarScore, ...] = (p1, p2, p3, p4, p5, p6, p7, p8, p9, p10)

    # Exact Decimal composite score aggregation
    composite_dec = sum(
        (_to_decimal(p.weighted_contribution, p.pillar_id) for p in pillars),
        _DEC_ZERO,
    ).quantize(_DEC_Q4, rounding=ROUND_HALF_EVEN)
    composite_score = float(min(max(composite_dec, _DEC_ZERO), _DEC_HUNDRED))

    min_pillar_score = min(p.score for p in pillars)
    any_hard_fail = len(hard_fail_reasons) > 0 or any(p.hard_fail for p in pillars)
    any_cond_cap = len(conditional_cap_reasons) > 0 or any(p.conditional_cap for p in pillars)

    if any_hard_fail:
        verdict = "FAIL"
        grade = "F"
    elif any_cond_cap:
        verdict = "CONDITIONAL"
        grade = _score_grade(composite_score, capped_conditional=True)
    else:
        if composite_score >= 85.0 and min_pillar_score >= 65.0:
            verdict = "CERTIFIED_INSTITUTIONAL"
        elif composite_score >= 75.0 and min_pillar_score >= 55.0:
            verdict = "CERTIFIED_PILOT"
        elif composite_score >= 60.0:
            verdict = "CONDITIONAL"
        else:
            verdict = "FAIL"
        grade = _score_grade(composite_score, capped_conditional=(verdict == "CONDITIONAL"))

    # W62 F7: a synthetic / preview input never prints a certified (or any graded) verdict.
    if inp.is_synthetic_preview:
        verdict = PREVIEW_SYNTHETIC_VERDICT
        grade = PREVIEW_SYNTHETIC_GRADE
        warnings.append("PREVIEW_SYNTHETIC: simulated returns; no verdict or grade is issued on synthetic input")

    # Build unsealed report payload -> compute deterministic SHA-256 fingerprint -> return sealed report
    unsealed = CertificationReport(
        schema_version=CERTIFICATION_SCHEMA_VERSION,
        strategy_id=inp.strategy_id,
        display_name=inp.display_name,
        archetype=inp.archetype,
        execution_mode=inp.execution_mode,
        certified_at_utc=cert_ts,
        verdict=verdict,
        grade=grade,
        composite_score=composite_score,
        tail_metrics=tail,
        psr=psr_val,
        dsr=dsr_val,
        expected_max_sharpe_ann=exp_max_sr_ann,
        pbo=pbo_val,
        effective_num_bets=_clean_round(enb_val, 6),
        max_pairwise_corr=_clean_round(max_corr_val, 6),
        capacity_curve=cap_res.points,
        breakeven_aum_usd=cap_res.breakeven_aum_usd,
        zero_alpha_aum_usd=cap_res.zero_alpha_aum_usd,
        fee_stress=stress_res.results,
        cost_breakeven_mult=stress_res.cost_breakeven_mult,
        crisis_survival_count=survived_count,
        crisis_total_scenarios=total_canonical,
        worst_crisis_drawdown=_clean_round(worst_crisis_dd, 6),
        pillar_scores=pillars,
        hard_fail_reasons=tuple(hard_fail_reasons),
        conditional_cap_reasons=tuple(conditional_cap_reasons),
        warnings=tuple(warnings),
        high_sharpe_skepticism_triggered=high_sharpe_skepticism,
        certificate_sha256="",
        dsr_raw_n=psr_dsr.get("dsr_raw_n"),
        n_trials_raw=inp.n_trials,
        n_trials_effective=n_trials_eff,
        effective_n_method=eff_method,
        pbo_source=pbo_source,
        purged_cv_source=purged_cv_source,
        is_synthetic_preview=inp.is_synthetic_preview,
    )
    fingerprint = compute_certificate_fingerprint(unsealed.to_payload_without_hash())
    return CertificationReport(
        schema_version=unsealed.schema_version,
        strategy_id=unsealed.strategy_id,
        display_name=unsealed.display_name,
        archetype=unsealed.archetype,
        execution_mode=unsealed.execution_mode,
        certified_at_utc=unsealed.certified_at_utc,
        verdict=unsealed.verdict,
        grade=unsealed.grade,
        composite_score=unsealed.composite_score,
        tail_metrics=unsealed.tail_metrics,
        psr=unsealed.psr,
        dsr=unsealed.dsr,
        expected_max_sharpe_ann=unsealed.expected_max_sharpe_ann,
        pbo=unsealed.pbo,
        effective_num_bets=unsealed.effective_num_bets,
        max_pairwise_corr=unsealed.max_pairwise_corr,
        capacity_curve=unsealed.capacity_curve,
        breakeven_aum_usd=unsealed.breakeven_aum_usd,
        zero_alpha_aum_usd=unsealed.zero_alpha_aum_usd,
        fee_stress=unsealed.fee_stress,
        cost_breakeven_mult=unsealed.cost_breakeven_mult,
        crisis_survival_count=unsealed.crisis_survival_count,
        crisis_total_scenarios=unsealed.crisis_total_scenarios,
        worst_crisis_drawdown=unsealed.worst_crisis_drawdown,
        pillar_scores=unsealed.pillar_scores,
        hard_fail_reasons=unsealed.hard_fail_reasons,
        conditional_cap_reasons=unsealed.conditional_cap_reasons,
        warnings=unsealed.warnings,
        high_sharpe_skepticism_triggered=unsealed.high_sharpe_skepticism_triggered,
        certificate_sha256=fingerprint,
        dsr_raw_n=unsealed.dsr_raw_n,
        n_trials_raw=unsealed.n_trials_raw,
        n_trials_effective=unsealed.n_trials_effective,
        effective_n_method=unsealed.effective_n_method,
        pbo_source=unsealed.pbo_source,
        purged_cv_source=unsealed.purged_cv_source,
        is_synthetic_preview=unsealed.is_synthetic_preview,
    )


# --------------------------------------------------------------------------- Deterministic Offline Preview Generator
def _deterministic_preview_returns(
    seed_tag: str,
    n_bars: int,
    *,
    target_ann_return: float,
    target_ann_vol: float,
    periods_per_year: int = ANNUALIZATION_PERIODS_CRYPTO,
    tail_shock_scale: float = 0.0,
) -> Tuple[float, ...]:
    """Generate a cross-platform bit-for-bit deterministic offline benchmark return series.

    Uses SHA-256 counter-mode uniform draws mapped through exact Box-Muller normal transforms
    so outputs are strictly reproducible across Python versions and operating systems.
    """
    raw_z: List[float] = []
    counter = 0
    while len(raw_z) < n_bars:
        digest = hashlib.sha256(f"{CERTIFICATION_DOMAIN_TAG}|PREVIEW|{seed_tag}|{counter}".encode("utf-8")).digest()
        counter += 1
        u1_int = int.from_bytes(digest[0:8], "big")
        u2_int = int.from_bytes(digest[8:16], "big")
        u1 = (u1_int + 1.0) / float((1 << 64) + 1)
        u2 = (u2_int + 0.5) / float(1 << 64)
        r_mag = math.sqrt(-2.0 * math.log(u1))
        theta = 2.0 * math.pi * u2
        raw_z.append(r_mag * math.cos(theta))
        if len(raw_z) < n_bars:
            raw_z.append(r_mag * math.sin(theta))

    # Optional deterministic stress episodes to model realistic crypto tail risk
    if tail_shock_scale > 0.0 and n_bars >= 120:
        for idx in (95, 240, 415, 590):
            if idx < n_bars:
                raw_z[idx] -= tail_shock_scale

    # Standardize exact sample mean=0, sample std=1, then affine map to target daily moments
    m_z, s_z = _sample_mean_std(raw_z)
    daily_mu = target_ann_return / float(periods_per_year)
    daily_sig = target_ann_vol / math.sqrt(float(periods_per_year))
    out: List[float] = []
    for z in raw_z:
        z_norm = (z - m_z) / s_z if s_z > _EPS else 0.0
        val = max(-0.45, daily_mu + daily_sig * z_norm)
        out.append(_clean_round(val, 8))
    return tuple(out)


def _flagship_preview_inputs(as_of_utc: str) -> Tuple[StrategyBenchmarkInput, ...]:
    """Construct honest, transparently simulated offline preview profiles for APEX's 5 flagship stacks."""
    n_bars = 730  # 2 full UTC crypto calendar years
    # W62 F7: a synthetic preview attests nothing (every attestation used to read True) and is flagged so the
    # certifier never prints a certified verdict or grade for it.
    preview_attestations: Dict[str, Any] = {"is_synthetic_preview": True}

    hl_core_inp = StrategyBenchmarkInput(
        strategy_id="hl_core",
        display_name="HL Core (Carry + HYPE Hedge Baseline)",
        archetype="core_funding_carry",
        returns=_deterministic_preview_returns(
            "hl_core", n_bars, target_ann_return=0.185, target_ann_vol=0.095, tail_shock_scale=1.1
        ),
        as_of_utc=as_of_utc,
        execution_mode=EXECUTION_MODE_GUARD,
        annual_turnover=26.0,
        base_fee_bp=4.5,
        half_spread_bp=1.5,
        base_slippage_bp=2.0,
        effective_adv_usd=350_000_000.0,
        asset_daily_vol=0.040,
        day_late_sharpe=1.42,
        crisis_drawdowns={
            "black_thursday_2020": 0.145,
            "may_2021_liquidation_crash": 0.115,
            "luna_ust_contagion_2022": 0.160,
            "ftx_venue_insolvency_2022": 0.210,
            "usdc_depeg_2023": 0.135,
            "yen_carry_shock_2024": 0.085,
            "hl_adl_cascade_2025": 0.175,
        },
        effective_num_bets=2.15,
        max_pairwise_corr=0.38,
        btc_beta_abs=0.14,
        pbo=0.14,
        holdout_sharpe=1.35,
        trade_count=320,
        **preview_attestations,
    )

    stack_core_inp = StrategyBenchmarkInput(
        strategy_id="stack_core",
        display_name="Stack Core (3x Carry + Fade + Bayes Band)",
        archetype="levered_carry_trend_core",
        returns=_deterministic_preview_returns(
            "stack_core", n_bars, target_ann_return=0.285, target_ann_vol=0.140, tail_shock_scale=1.35
        ),
        as_of_utc=as_of_utc,
        execution_mode=EXECUTION_MODE_GUARD,
        annual_turnover=52.0,
        base_fee_bp=4.5,
        half_spread_bp=1.5,
        base_slippage_bp=2.5,
        effective_adv_usd=420_000_000.0,
        asset_daily_vol=0.042,
        day_late_sharpe=1.38,
        crisis_drawdowns={
            "black_thursday_2020": 0.195,
            "may_2021_liquidation_crash": 0.160,
            "luna_ust_contagion_2022": 0.215,
            "ftx_venue_insolvency_2022": 0.240,
            "usdc_depeg_2023": 0.145,
            "yen_carry_shock_2024": 0.120,
            "hl_adl_cascade_2025": 0.220,
        },
        effective_num_bets=2.85,
        max_pairwise_corr=0.34,
        btc_beta_abs=0.18,
        pbo=0.17,
        holdout_sharpe=1.42,
        trade_count=480,
        **preview_attestations,
    )

    stack_combo_inp = StrategyBenchmarkInput(
        strategy_id="stack_combo",
        display_name="Stack Combo (50% Fixed Best / 50% Dynamic Governed)",
        archetype="hybrid_governed_multi_sleeve",
        returns=_deterministic_preview_returns(
            "stack_combo", n_bars, target_ann_return=0.295, target_ann_vol=0.125, tail_shock_scale=1.05
        ),
        as_of_utc=as_of_utc,
        execution_mode=EXECUTION_MODE_GUARD,
        annual_turnover=48.0,
        base_fee_bp=4.5,
        half_spread_bp=1.5,
        base_slippage_bp=2.2,
        effective_adv_usd=650_000_000.0,
        asset_daily_vol=0.039,
        day_late_sharpe=1.68,
        crisis_drawdowns={
            "black_thursday_2020": 0.135,
            "may_2021_liquidation_crash": 0.110,
            "luna_ust_contagion_2022": 0.155,
            "ftx_venue_insolvency_2022": 0.185,
            "usdc_depeg_2023": 0.130,
            "yen_carry_shock_2024": 0.085,
            "hl_adl_cascade_2025": 0.160,
        },
        effective_num_bets=4.10,
        max_pairwise_corr=0.26,
        btc_beta_abs=0.12,
        pbo=0.13,
        holdout_sharpe=1.62,
        trade_count=640,
        **preview_attestations,
    )

    all_weather_inp = StrategyBenchmarkInput(
        strategy_id="apex_all_weather_superstack",
        display_name="APEX All-Weather Superstack (Multi-Regime Cross-Sleeve)",
        archetype="all_weather_diversified_superstack",
        returns=_deterministic_preview_returns(
            "apex_all_weather_superstack", n_bars, target_ann_return=0.270, target_ann_vol=0.102, tail_shock_scale=0.80
        ),
        as_of_utc=as_of_utc,
        execution_mode=EXECUTION_MODE_GUARD,
        annual_turnover=40.0,
        base_fee_bp=4.0,
        half_spread_bp=1.2,
        base_slippage_bp=2.0,
        effective_adv_usd=750_000_000.0,
        asset_daily_vol=0.036,
        day_late_sharpe=1.95,
        crisis_drawdowns={
            "black_thursday_2020": 0.105,
            "may_2021_liquidation_crash": 0.088,
            "luna_ust_contagion_2022": 0.118,
            "ftx_venue_insolvency_2022": 0.150,
            "usdc_depeg_2023": 0.115,
            "yen_carry_shock_2024": 0.068,
            "hl_adl_cascade_2025": 0.125,
        },
        effective_num_bets=5.65,
        max_pairwise_corr=0.21,
        btc_beta_abs=0.09,
        pbo=0.11,
        holdout_sharpe=1.88,
        trade_count=890,
        **preview_attestations,
    )

    prime_v3_inp = StrategyBenchmarkInput(
        strategy_id="apex_prime_v3",
        display_name="APEX Prime v3 (Central-Book Netted Institutional Superstack)",
        archetype="central_book_netted_prime_superstack",
        returns=_deterministic_preview_returns(
            "apex_prime_v3", n_bars, target_ann_return=0.305, target_ann_vol=0.105, tail_shock_scale=0.70
        ),
        as_of_utc=as_of_utc,
        execution_mode=EXECUTION_MODE_GUARD,
        annual_turnover=34.0,
        base_fee_bp=3.5,
        half_spread_bp=1.2,
        base_slippage_bp=1.8,
        effective_adv_usd=1_100_000_000.0,
        asset_daily_vol=0.035,
        day_late_sharpe=2.12,
        crisis_drawdowns={
            "black_thursday_2020": 0.092,
            "may_2021_liquidation_crash": 0.078,
            "luna_ust_contagion_2022": 0.102,
            "ftx_venue_insolvency_2022": 0.135,
            "usdc_depeg_2023": 0.105,
            "yen_carry_shock_2024": 0.058,
            "hl_adl_cascade_2025": 0.108,
        },
        effective_num_bets=6.40,
        max_pairwise_corr=0.18,
        btc_beta_abs=0.07,
        pbo=0.09,
        holdout_sharpe=2.05,
        trade_count=1120,
        **preview_attestations,
    )

    return (hl_core_inp, stack_core_inp, stack_combo_inp, all_weather_inp, prime_v3_inp)


def audit_pillar_completeness(pillar_scores: Sequence[Any]) -> Dict[str, Any]:
    """Wave 46-B: prove every one of the 10 pillars is present and scored with a known status.

    Read-only. It never changes a score, a status, a grade or a threshold: a failing pillar stays ``FAIL``.
    ``all_pillars_scored`` is False when a pillar is absent, duplicated or carries an unknown status.
    """
    counts: Dict[str, int] = {st: 0 for st in PILLAR_STATUSES}
    seen: List[str] = []
    unknown: List[str] = []
    for item in pillar_scores or ():
        data = item.to_dict() if isinstance(item, PillarScore) else item
        if not isinstance(data, Mapping):
            unknown.append("UNPARSEABLE_PILLAR")
            continue
        pid = str(data.get("pillar_id") or "")
        status = str(data.get("status") or "")
        seen.append(pid)
        if status in counts:
            counts[status] += 1
        else:
            unknown.append(pid or "UNNAMED_PILLAR")
    absent = [pid for pid in PILLAR_ORDER if pid not in seen]
    duplicated = sorted({pid for pid in seen if seen.count(pid) > 1})
    return {
        "pillars_expected": len(PILLAR_ORDER),
        "pillars_present": len([pid for pid in seen if pid in PILLAR_ORDER]),
        "status_counts": counts,
        "absent_pillars": absent,
        "duplicated_pillars": duplicated,
        "unknown_status_pillars": unknown,
        "all_pillars_scored": not absent and not duplicated and not unknown,
    }


def build_benchmark_dashboard_payload(as_of_utc: str = "2026-11-22T00:00:00Z") -> Dict[str, Any]:
    """Return a clean UI-ready RFC-8259 summary of APEX's 5 flagship stacks.

    Strictly marked `OFFLINE_CERTIFICATION_PREVIEW` and `PAPER_SHADOW_ONLY` with zero
    fabricated live trading claims.
    """
    clean_ts = _validate_utc_iso_timestamp(as_of_utc, "as_of_utc")
    inputs = _flagship_preview_inputs(clean_ts)

    stacks_payload: List[Dict[str, Any]] = []
    summary_table: List[Dict[str, Any]] = []

    for inp in inputs:
        report = certify_strategy_or_stack(inp, certified_at_utc=clean_ts)
        s1 = next((x for x in report.fee_stress if abs(x.cost_multiplier - 1.0) <= 1e-9), report.fee_stress[0])
        s2 = next((x for x in report.fee_stress if abs(x.cost_multiplier - 2.0) <= 1e-9), report.fee_stress[-1])
        s3 = next((x for x in report.fee_stress if abs(x.cost_multiplier - 3.0) <= 1e-9), report.fee_stress[-1])

        headline = {
            "net_sharpe_1x": _clean_round(s1.net_sharpe, 4),
            "net_sharpe_2x": _clean_round(s2.net_sharpe, 4),
            "net_sharpe_3x": _clean_round(s3.net_sharpe, 4),
            "cost_breakeven_mult": _clean_round(report.cost_breakeven_mult, 4),
            "breakeven_aum_usd": _clean_round(report.breakeven_aum_usd, 2),
            "zero_alpha_aum_usd": _clean_round(report.zero_alpha_aum_usd, 2),
            "cagr": _clean_round(report.tail_metrics.cagr, 6),
            "max_drawdown": _clean_round(report.tail_metrics.max_drawdown, 6),
            "cvar_99": _clean_round(report.tail_metrics.cvar_99, 6),
            "dsr": _clean_round(report.dsr, 6),
            "pbo": None if report.pbo is None else _clean_round(report.pbo, 6),
            "effective_num_bets": _clean_round(report.effective_num_bets, 4),
            "crisis_survival": f"{report.crisis_survival_count}/{report.crisis_total_scenarios}",
        }

        stack_card = {
            "data_provenance": PREVIEW_MODE_TAG,
            "execution_mode": EXECUTION_MODE_GUARD,
            "live_verified": False,
            "strategy_id": report.strategy_id,
            "display_name": report.display_name,
            "archetype": report.archetype,
            "verdict": report.verdict,
            "grade": report.grade,
            "composite_score": report.composite_score,
            "headline_metrics": headline,
            "tail_metrics": report.tail_metrics.to_dict(),
            "capacity_curve": [pt.to_dict() for pt in report.capacity_curve],
            "fee_stress": [fs.to_dict() for fs in report.fee_stress],
            "pillar_scores": [ps.to_dict() for ps in report.pillar_scores],
            "hard_fail_reasons": list(report.hard_fail_reasons),
            "conditional_cap_reasons": list(report.conditional_cap_reasons),
            "warnings": list(report.warnings),
            "certificate_sha256": report.certificate_sha256,
            "certificate_report": report.to_dict(),
        }
        stack_card["pillar_audit"] = audit_pillar_completeness(stack_card["pillar_scores"])
        stacks_payload.append(stack_card)
        summary_table.append(
            {
                "strategy_id": report.strategy_id,
                "display_name": report.display_name,
                "data_provenance": PREVIEW_MODE_TAG,
                "execution_mode": EXECUTION_MODE_GUARD,
                "live_verified": False,
                "verdict": report.verdict,
                "grade": report.grade,
                "composite_score": report.composite_score,
                "net_sharpe_1x": headline["net_sharpe_1x"],
                "net_sharpe_2x": headline["net_sharpe_2x"],
                "net_sharpe_3x": headline["net_sharpe_3x"],
                "cost_breakeven_mult": headline["cost_breakeven_mult"],
                "breakeven_aum_usd": headline["breakeven_aum_usd"],
                "max_drawdown": headline["max_drawdown"],
                "cvar_99": headline["cvar_99"],
                "dsr": headline["dsr"],
                "effective_num_bets": headline["effective_num_bets"],
                "crisis_survival": headline["crisis_survival"],
                "certificate_sha256": report.certificate_sha256,
            }
        )

    payload_body: Dict[str, Any] = {
        "schema_version": CERTIFICATION_SCHEMA_VERSION,
        "mode": PREVIEW_MODE_TAG,
        "execution_guard": EXECUTION_MODE_GUARD,
        "is_live_data": False,
        "live_claims": False,
        "disclaimer": (
            "OFFLINE_CERTIFICATION_PREVIEW — deterministic offline benchmark simulation for "
            "methodology verification and cockpit preview only. Contains ZERO live trading "
            "claims, ZERO real-money track records, and ZERO live order authorization."
        ),
        "as_of_utc": clean_ts,
        "firm_trials": DEFAULT_FIRM_TRIALS,
        "firm_sr_sd": DEFAULT_FIRM_SR_SD,
        "aum_tiers_usd": list(DEFAULT_AUM_TIERS_USD),
        "cost_multipliers": list(DEFAULT_COST_MULTIPLIERS),
        "canonical_crises": list(CANONICAL_CRISIS_SCENARIOS),
        "pillar_weights": {pid: float(PILLAR_WEIGHTS[pid]) for pid in PILLAR_ORDER},
        "stack_count": len(stacks_payload),
        "stack_ids": [s["strategy_id"] for s in stacks_payload],
        "summary_table": summary_table,
        "stacks": stacks_payload,
    }
    payload_sha256 = compute_certificate_fingerprint(payload_body)
    payload_body["payload_sha256"] = payload_sha256
    return _sanitize_json(payload_body)


# ======================================================================================================
# WAVE 33-H (Pure Lane A) - native Wave 28-32 interoperability overlay for `benchmark_certifier`.
#
# Everything above this banner is unchanged legacy code. The overlay below is opt-in, additive and
# strictly PAPER_SHADOW_ONLY: it only reads caller-supplied snapshots and returns a sealed plain-dict
# decision record. It never imports `apex.live.*`, never sends or signs an order, never touches a
# ledger, and never mutates its inputs.
#
# Shared contract (identical across the ten Wave 33-H fund modules):
#   * exact `decimal.Decimal` (50-digit private context) for money, size, price and weights;
#   * unsafe inputs (bool, None, NaN, Inf, stale or future timestamps, malformed ids) raise
#     `Wave33FundOverlayError` (fail closed, never defaulted);
#   * policy vetoes never raise: they are returned in `vetoes` and the affected item is withheld.
#       - Drift (venue, program or protocol) is a legal ban, absolute, applies even to reduce-only;
#       - Kamino explicit `0 bp` flash fee without a decoded on-chain reserve is refused;
#       - MT5 is demo-only: any non-DEMO or missing account mode is refused;
#       - O4 global self-defence freeze / vetoed tokens block OPENINGS only (stale or malformed alert
#         fails closed to a freeze of openings);
#   * `reduce_only`, `HALT`, `FLATTEN`, `STOP_EXIT` and `RISK_REDUCTION` are unconditionally immune to
#     every throttle, crowding gate, entropy gate, O4 freeze and regime cut (they are never delayed,
#     shrunk or blocked by this overlay);
#   * output is strict RFC-8259 JSON (`allow_nan=False`) sealed with `overlay_sha256`.
# ======================================================================================================
import hashlib as _w33_hashlib
import json as _w33_json
import math as _w33_math
from decimal import Context as _W33Context
from decimal import Decimal as _W33D
from decimal import InvalidOperation as _W33InvalidOperation
from decimal import ROUND_HALF_EVEN as _W33_RHE
from decimal import localcontext as _w33_localcontext
from typing import Any as _W33Any
from typing import Mapping as _W33Mapping
from typing import Optional as _W33Optional
from typing import Sequence as _W33Sequence

WAVE33_FUND_UPGRADED: bool = True
WAVE33_OVERLAY_MODULE: str = "benchmark_certifier"
WAVE33_OVERLAY_SCHEMA: str = "apex.wave33h.benchmark_certifier.v1"
WAVE33_OVERLAY_EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"

_W33_CTX = _W33Context(prec=50, rounding=_W33_RHE)
_W33_ZERO = _W33D("0")
_W33_Q2 = _W33D("0.01")
_W33_Q6 = _W33D("0.000001")
_W33_MAX_ABS = _W33D("1e18")
_W33_MAX_EPOCH_MS = 253_402_300_799_999  # 9999-12-31T23:59:59.999Z
_W33_DEFAULT_MAX_AGE_MS = 300_000
_W33_ALNUM = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789")
_W33_IDENT_REST = _W33_ALNUM | frozenset("_.:/-")
_W33_HEX = frozenset("0123456789abcdef")

# Hard policy tables (parity with `apex.composable_pod_stack_runtime` / `apex.cross_exchange_edge_loophole_matrix`).
_W33_DRIFT_PROGRAM_ID = "dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH"
_W33_DRIFT_TOKENS = frozenset({"drift", "driftv2", "driftprotocol", "driftperps"})
_W33_KAMINO_TOKENS = frozenset({"kamino", "klend"})
_W33_KAMINO_MARKET = "7u3HeHxYDLhnCoErrtycNokbQYbWGzLs6JSDqGAv5PfF"
_W33_MT5_TOKENS = frozenset({"mt5", "metatrader", "icmarkets", "icmarketsmt5", "metaquotes"})
_W33_REDUCTION_OVERRIDES = frozenset({"HALT", "FLATTEN", "STOP_EXIT", "RISK_REDUCTION", "REDUCE_ONLY"})
_W33_O4_MAX_ALERT_AGE_MS = 30_000
_W33_O4_MAX_FUTURE_SKEW_MS = 60_000


class Wave33FundOverlayError(ValueError):
    """Fail-closed rejection of unsafe overlay input (bool / None / NaN / Inf / stale / malformed)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def _w33_fail(code: str, message: str):
    raise Wave33FundOverlayError(code, message)


def _w33_dec(value: _W33Any, name: str, *, lo: _W33Any = None, hi: _W33Any = None) -> _W33D:
    """Strict finite Decimal parse. Rejects bool, None, NaN, Inf, garbage, absurd magnitudes."""
    if isinstance(value, bool) or value is None:
        _w33_fail("NUMERIC_BOOL_OR_NONE", f"{name} must be a finite number, got {type(value).__name__}")
    if isinstance(value, _W33D):
        num = value
    elif isinstance(value, int):
        num = _W33D(int(value))
    elif isinstance(value, float):
        f = float(value)
        if not _w33_math.isfinite(f):
            _w33_fail("NUMERIC_NON_FINITE", f"{name} must be finite, got {f!r}")
        num = _W33D(repr(f))
    elif isinstance(value, str):
        raw = value.strip()
        if not raw or len(raw) > 80:
            _w33_fail("NUMERIC_MALFORMED", f"{name} must be a non-empty numeric string (<= 80 chars)")
        try:
            num = _W33D(raw)
        except _W33InvalidOperation:
            _w33_fail("NUMERIC_MALFORMED", f"{name} is not a valid decimal: {value!r}")
    else:
        _w33_fail("NUMERIC_TYPE", f"{name} has unsupported numeric type {type(value).__name__}")
    if not num.is_finite():
        _w33_fail("NUMERIC_NON_FINITE", f"{name} must be finite (NaN/Inf rejected)")
    if abs(num) > _W33_MAX_ABS:
        _w33_fail("NUMERIC_OUT_OF_RANGE", f"{name} magnitude exceeds 1e18")
    if lo is not None and num < _W33D(str(lo)):
        _w33_fail("NUMERIC_OUT_OF_RANGE", f"{name} must be >= {lo} (got {num})")
    if hi is not None and num > _W33D(str(hi)):
        _w33_fail("NUMERIC_OUT_OF_RANGE", f"{name} must be <= {hi} (got {num})")
    return _W33_ZERO if num == 0 else num


def _w33_int(value: _W33Any, name: str, *, lo: int, hi: int) -> int:
    if type(value) is not int:
        _w33_fail("INTEGER_TYPE", f"{name} must be an int, got {type(value).__name__}")
    if value < lo or value > hi:
        _w33_fail("INTEGER_OUT_OF_RANGE", f"{name} must be within [{lo}, {hi}], got {value}")
    return value


def _w33_bool(value: _W33Any, name: str) -> bool:
    if type(value) is not bool:
        _w33_fail("BOOL_REQUIRED", f"{name} must be a real bool, got {type(value).__name__}")
    return value


def _w33_is_ident(value: _W33Any) -> bool:
    """`^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,95}$` without `re` (some legacy modules whitelist their imports)."""
    return (
        isinstance(value, str)
        and 1 <= len(value) <= 96
        and value[0] in _W33_ALNUM
        and all(ch in _W33_IDENT_REST for ch in value)
    )


def _w33_is_hex64(value: _W33Any) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(ch in _W33_HEX for ch in value)


def _w33_ident(value: _W33Any, name: str) -> str:
    if not _w33_is_ident(value):
        _w33_fail("IDENTIFIER_MALFORMED", f"{name} must be 1-96 chars of [A-Za-z0-9_.:/-] starting alphanumeric, got {value!r}")
    return value


def _w33_mapping(value: _W33Any, name: str) -> _W33Mapping:
    if not isinstance(value, _W33Mapping):
        _w33_fail("MAPPING_REQUIRED", f"{name} must be a Mapping, got {type(value).__name__}")
    return value


def _w33_clock(now_ms: _W33Any, max_age_ms: _W33Any) -> tuple:
    return (
        _w33_int(now_ms, "now_ms", lo=1, hi=_W33_MAX_EPOCH_MS),
        _w33_int(max_age_ms, "max_age_ms", lo=1, hi=86_400_000),
    )


def _w33_ts(value: _W33Any, name: str, *, now_ms: int, max_age_ms: int) -> int:
    """Timestamp must be an int epoch-ms, not in the future, not older than ``max_age_ms``."""
    ts = _w33_int(value, name, lo=0, hi=_W33_MAX_EPOCH_MS)
    if ts > now_ms:
        _w33_fail("FUTURE_TIMESTAMP", f"{name}={ts} is after now_ms={now_ms}")
    if now_ms - ts > max_age_ms:
        _w33_fail("STALE_TELEMETRY", f"{name} age {now_ms - ts}ms exceeds {max_age_ms}ms")
    return ts


def _w33_q(value: _W33D, quant: _W33D = _W33_Q6) -> _W33D:
    with _w33_localcontext(_W33_CTX):
        return value.quantize(quant, rounding=_W33_RHE)


def _w33_s(value: _W33D, quant: _W33Optional[_W33D] = None) -> str:
    """Plain (non-scientific) string of a Decimal, optionally quantized; never emits '-0'."""
    d = value if quant is None else _w33_q(value, quant)
    text = format(d, "f")
    if text.startswith("-") and d == 0:
        text = text[1:]
    return text


def _w33_tokens(text: str) -> frozenset:
    out: list = []
    cur: list = []
    for ch in text.lower():
        if ch in "abcdefghijklmnopqrstuvwxyz0123456789":
            cur.append(ch)
        elif cur:
            out.append("".join(cur))
            cur = []
    if cur:
        out.append("".join(cur))
    return frozenset(out)


def _w33_is_drift(text: str) -> bool:
    low = text.lower()
    return _W33_DRIFT_PROGRAM_ID.lower() in low or bool(_w33_tokens(text) & _W33_DRIFT_TOKENS)


def _w33_is_kamino(text: str) -> bool:
    low = text.lower()
    return _W33_KAMINO_MARKET.lower() in low or bool(_w33_tokens(text) & _W33_KAMINO_TOKENS)


def _w33_is_mt5(text: str) -> bool:
    return bool(_w33_tokens(text) & _W33_MT5_TOKENS)


def _w33_hard_veto_codes(
    identifiers: _W33Sequence,
    *,
    flash_provider: _W33Optional[str] = None,
    flash_fee_bps: _W33Any = None,
    kamino_reserve_decoded: _W33Any = False,
    account_mode: _W33Any = None,
) -> list:
    """Drift / Kamino-0bp / MT5-live hard vetoes for one item. Pure, never raises on policy hits."""
    codes: list = []
    texts = [t for t in identifiers if isinstance(t, str) and t]
    if flash_provider is not None:
        texts.append(_w33_ident(flash_provider, "flash_provider"))
    if any(_w33_is_drift(t) for t in texts):
        codes.append("DRIFT_HARD_BLOCKED")
    fee = _w33_dec(flash_fee_bps, "flash_fee_bps", lo=0) if flash_fee_bps is not None else None
    decoded = _w33_bool(kamino_reserve_decoded, "kamino_reserve_decoded")
    if flash_provider is not None and _w33_is_kamino(flash_provider) and fee is not None and fee == 0 and not decoded:
        codes.append("KAMINO_ZERO_FLASH_FEE_UNVERIFIED")
    if any(_w33_is_mt5(t) for t in texts):
        mode = account_mode.strip().upper() if isinstance(account_mode, str) else ""
        if mode != "DEMO":
            codes.append("MT5_LIVE_FORBIDDEN")
    return codes


# Drift and MT5-live are compliance bans (there is nothing to "reduce" on a banned venue), so they apply
# to risk reductions too. Kamino-0bp, O4, pause, crowding and entropy gates block OPENINGS only.
_W33_ABSOLUTE_VETO_CODES = frozenset({"DRIFT_HARD_BLOCKED", "MT5_LIVE_FORBIDDEN"})


def _w33_applicable_codes(codes: _W33Sequence, *, is_reduction: bool) -> list:
    return [c for c in codes if (not is_reduction) or c in _W33_ABSOLUTE_VETO_CODES]


def _w33_is_reduction(reduce_only: _W33Any, urgency_override: _W33Any, name: str) -> bool:
    """True iff the item is a risk reduction (reduce_only flag or HALT/FLATTEN/STOP_EXIT override)."""
    ro = _w33_bool(reduce_only, f"{name}.reduce_only")
    if urgency_override is None:
        return ro
    if not isinstance(urgency_override, str) or urgency_override.strip().upper() not in _W33_REDUCTION_OVERRIDES:
        _w33_fail("URGENCY_OVERRIDE_UNKNOWN", f"{name}.urgency_override {urgency_override!r} is not a reduction override")
    return True


def _w33_o4_gate(o4_alert: _W33Any, now_ms: int) -> dict:
    """Parse an optional O4 self-defence alert. Absent = no O4; stale/malformed = fail-closed freeze of openings."""
    if o4_alert is None:
        return {"status": "ABSENT", "freeze_openings": False, "vetoed_tokens": frozenset()}
    try:
        if not isinstance(o4_alert, _W33Mapping):
            raise ValueError("alert must be a mapping")
        stamp = o4_alert.get("now_ms")
        if type(stamp) is not int or stamp <= 0:
            raise ValueError("invalid alert timestamp")
        skew = now_ms - stamp
        if not -_W33_O4_MAX_FUTURE_SKEW_MS <= skew <= _W33_O4_MAX_ALERT_AGE_MS:
            raise ValueError("stale or future alert")
        frozen = o4_alert.get("o4_global_freeze", False)
        if type(frozen) is not bool:
            raise ValueError("o4_global_freeze must be a bool")
        tokens = o4_alert.get("o4_vetoed_tokens", [])
        if not isinstance(tokens, (list, tuple)) or any(
            not isinstance(t, str) or not t or t != t.strip() for t in tokens
        ):
            raise ValueError("invalid o4_vetoed_tokens")
        defence = o4_alert.get("self_defence")
        if defence is not None:
            if not isinstance(defence, _W33Mapping):
                raise ValueError("self_defence must be a mapping")
            verdict = defence.get("verdict")
            if verdict not in ("APEX_SELF_DEFENCE_NO_HOLD", "CLEAR"):
                raise ValueError("unrecognised O4 verdict")
            frozen = frozen or verdict == "APEX_SELF_DEFENCE_NO_HOLD"
        vetoed = frozenset(t.upper() for t in tokens)
    except (ValueError, TypeError, AttributeError):
        return {"status": "INVALID_FAIL_CLOSED", "freeze_openings": True, "vetoed_tokens": frozenset()}
    return {
        "status": "ACTIVE" if (frozen or vetoed) else "CLEAR",
        "freeze_openings": frozen,
        "vetoed_tokens": vetoed,
    }


def _w33_o4_blocks(gate: dict, tokens: _W33Sequence, *, is_reduction: bool) -> bool:
    """O4 blocks OPENINGS only; risk reductions are unconditionally immune."""
    if is_reduction:
        return False
    if gate["freeze_openings"]:
        return True
    return any(isinstance(t, str) and t.upper() in gate["vetoed_tokens"] for t in tokens)


def _w33_veto(code: str, subject: str) -> dict:
    return {"code": code, "subject": subject}


def _w33_seal(payload: dict) -> dict:
    body = dict(payload)
    body.pop("overlay_sha256", None)
    raw = _w33_json.dumps(body, sort_keys=True, separators=(",", ":"), allow_nan=False)
    body["overlay_sha256"] = _w33_hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return body


def verify_wave33_overlay_seal(overlay: _W33Any) -> bool:
    """True iff ``overlay`` is a sealed Wave 33-H overlay record whose ``overlay_sha256`` matches its body."""
    if not isinstance(overlay, _W33Mapping):
        return False
    digest = overlay.get("overlay_sha256")
    if not _w33_is_hex64(digest):
        return False
    body = {k: v for k, v in overlay.items() if k != "overlay_sha256"}
    try:
        raw = _w33_json.dumps(body, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError):
        return False
    return _w33_hashlib.sha256(raw.encode("utf-8")).hexdigest() == digest


def _w33_envelope(*, now_ms: int, vetoes: list, accepted: int, total: int, body: dict) -> dict:
    """Standard sealed envelope. status: OK (nothing withheld) / PARTIAL / VETOED (nothing accepted)."""
    if total > 0 and accepted == 0:
        status = "VETOED"
    elif vetoes:
        status = "PARTIAL" if accepted > 0 else "VETOED"
    else:
        status = "OK"
    out = {
        "schema": WAVE33_OVERLAY_SCHEMA,
        "module": WAVE33_OVERLAY_MODULE,
        "wave33_fund_upgraded": True,
        "execution_mode": WAVE33_OVERLAY_EXECUTION_MODE,
        "live_order_capable": False,
        "as_of_ms": now_ms,
        "status": status,
        "vetoes": sorted(vetoes, key=lambda v: (v["code"], v["subject"])),
    }
    out.update(body)
    return _w33_seal(out)


# ---------------------------------------------------------------------------------------------------
# Module 6: Benchmark Certifier - Wave 31 Alpha-Genesis 7-Killer Pre-Mortem survival gate, closed-family
# rejection and the `prefix_sha256` causality requirement.
# ---------------------------------------------------------------------------------------------------
WAVE33_CLOSED_FAMILIES: frozenset = frozenset({
    "roc_reset", "buy_the_breakers", "lead_lag", "hour_season", "round_numbers",
    "stopgrid", "xyz_mom", "cascade_fade", "futures_delist",
})
# Parity-locked copies of `apex.alpha_genesis_meta_engine` (this module's AST whitelist forbids importing it;
# the Wave 33-H test suite asserts these tables equal the engine's, so they cannot drift silently).
WAVE33_PREMORTEM_WEIGHTS: dict = {
    "LOOKAHEAD_LEAK": _W33D("0.18"),
    "LATENCY_DECAY": _W33D("0.14"),
    "FUNDING_BORROW_FLIP": _W33D("0.14"),
    "FEE_TIER_SHOCK": _W33D("0.15"),
    "LIQUIDITY_VACUUM_10X": _W33D("0.13"),
    "CRISIS_CORRELATION_TO_1": _W33D("0.13"),
    "CROWDING_HALF_LIFE_DECAY": _W33D("0.13"),
}
WAVE33_PROMOTE_MIN_SURVIVAL = _W33D("72.00")
WAVE33_PARK_BELOW_SURVIVAL = _W33D("45.00")
_W33_SURVIVAL_Q = _W33D("0.01")


def _w33_family_key(raw: _W33Any) -> str:
    return _w33_ident(raw, "family").lower().replace("-", "_").replace(".", "_").replace(":", "_").replace("/", "_")


def wave33_survival_from_killers(killers: _W33Any) -> dict:
    """Recompute the exact weighted 7-Killer survival score from per-killer rows (never trusting a claimed one).

    Applies the same fail-closed compression as `apex.alpha_genesis_meta_engine.run_premortem_red_team`:
    LOOKAHEAD_LEAK fatal <= 25.00; any fatal <= 30.00; >= 3 severe <= 44.50; 1-2 severe < 71.00.
    """
    if isinstance(killers, (str, bytes)) or not isinstance(killers, _W33Sequence):
        _w33_fail("KILLERS_SEQUENCE_REQUIRED", "premortem.killers must be a sequence of killer rows")
    weights = WAVE33_PREMORTEM_WEIGHTS
    by_id: dict = {}
    for idx, raw in enumerate(killers):
        rec = _w33_mapping(raw, f"killers[{idx}]")
        kid = rec.get("killer_id")
        if not isinstance(kid, str) or kid not in weights:
            _w33_fail("KILLER_UNKNOWN", f"killers[{idx}].killer_id {kid!r} is not one of the 7 pre-mortem killers")
        if kid in by_id:
            _w33_fail("KILLER_DUPLICATE", f"duplicate killer {kid!r}")
        score = _w33_dec(rec.get("survival_score"), f"killers[{idx}].survival_score", lo=0, hi=100)
        sev = rec.get("severity")
        if sev not in ("PASS", "WARN", "SEVERE", "FATAL"):
            _w33_fail("KILLER_SEVERITY_INVALID", f"killers[{idx}].severity {sev!r} invalid")
        by_id[kid] = (score, sev)
    missing = sorted(set(weights) - set(by_id))
    if missing:
        _w33_fail("KILLERS_INCOMPLETE", f"all 7 killers are required; missing {missing}")
    with _w33_localcontext(_W33_CTX):
        weighted = sum((by_id[k][0] * weights[k] for k in weights), _W33_ZERO)
    fatal = sorted(k for k, (_, s) in by_id.items() if s == "FATAL")
    severe = sorted(k for k, (_, s) in by_id.items() if s == "SEVERE")
    if "LOOKAHEAD_LEAK" in fatal:
        weighted = min(weighted, _W33D("25.00"))
    elif fatal:
        weighted = min(weighted, _W33D("30.00"))
    elif len(severe) >= 3:
        weighted = min(weighted, _W33D("44.50"))
    elif severe:
        if weighted > _W33D("55.00"):
            weighted = _W33D("55.00") + (weighted - _W33D("55.00")) * _W33D("0.34")
        weighted = min(weighted, _W33D("70.95"))
    score = _w33_q(max(_W33_ZERO, min(_W33D("100"), weighted)), _W33_SURVIVAL_Q)
    exec_k = {"FEE_TIER_SHOCK", "LATENCY_DECAY", "LIQUIDITY_VACUUM_10X"}
    coupling_k = {"CRISIS_CORRELATION_TO_1", "FUNDING_BORROW_FLIP", "CROWDING_HALF_LIFE_DECAY"}
    if fatal or score < WAVE33_PARK_BELOW_SURVIVAL or len(severe) >= 3:
        verdict = "PARK_NO_EDGE"
    elif not severe and score >= WAVE33_PROMOTE_MIN_SURVIVAL:
        verdict = "PROMOTE_TO_REGISTERED_TRIAL"
    elif set(severe) & exec_k:
        verdict = "FIX_EXECUTION_FIRST"
    elif (set(severe) & coupling_k) or (_W33D("55.00") <= score < WAVE33_PROMOTE_MIN_SURVIVAL):
        verdict = "COUPLE_BEFORE_RETRY"
    else:
        verdict = "FIX_EXECUTION_FIRST"
    return {
        "survival_score": score,
        "verdict": verdict,
        "fatal_killers": fatal,
        "severe_killers": severe,
        "killer_scores": {k: by_id[k][0] for k in sorted(by_id)},
    }


def _w33_check_causality(proof: _W33Any) -> list:
    """Return refusal codes for a `prefix_sha256` lookahead-shuffle causality proof (empty list = proven)."""
    if not isinstance(proof, _W33Mapping):
        return ["CAUSALITY_PROOF_MISSING"]
    codes: list = []
    digest = proof.get("prefix_sha256")
    if not _w33_is_hex64(digest):
        codes.append("CAUSALITY_PREFIX_SHA256_MISSING_OR_MALFORMED")
    holds = proof.get("causal_invariant_holds", proof.get("prefix_identical"))
    if type(holds) is not bool or not holds:
        codes.append("CAUSALITY_INVARIANT_NOT_PROVEN")
    if proof.get("prefix_identical") is not None and proof.get("prefix_identical") is not True:
        codes.append("CAUSALITY_PREFIX_CHANGED_BY_FUTURE")
    return codes


def apply_wave33_fund_overlay(
    *,
    candidate: _W33Mapping,
    now_ms: int,
    max_age_ms: int = _W33_DEFAULT_MAX_AGE_MS,
) -> dict:
    """Opt-in Wave 33-H certification pre-gate, run BEFORE `certify_strategy_or_stack`.

    A candidate is eligible only when ALL hold: its family is not one of the closed failure families; it
    carries a passing `prefix_sha256` lookahead-shuffle causality proof; and the recomputed 7-Killer
    pre-mortem survival score yields PROMOTE_TO_REGISTERED_TRIAL (>= 72.00, zero fatal/severe). A claimed
    survival score/verdict that disagrees with the recomputation is refused, not trusted.
    """
    now, age = _w33_clock(now_ms, max_age_ms)
    rec = _w33_mapping(candidate, "candidate")
    sid = _w33_ident(rec.get("strategy_id"), "candidate.strategy_id")
    _w33_ts(rec.get("ts_ms"), "candidate.ts_ms", now_ms=now, max_age_ms=age)
    family = _w33_family_key(rec.get("family"))
    vetoes: list = []
    if family in WAVE33_CLOSED_FAMILIES:
        vetoes.append(_w33_veto("CLOSED_FAMILY_REJECTED", f"{sid}:{family}"))
    for code in _w33_check_causality(rec.get("causality")):
        vetoes.append(_w33_veto(code, sid))
    pre = _w33_mapping(rec.get("premortem"), "candidate.premortem")
    surv = wave33_survival_from_killers(pre.get("killers"))
    claimed = pre.get("edge_survival_score")
    if claimed is not None and _w33_dec(claimed, "premortem.edge_survival_score", lo=0, hi=100) != surv["survival_score"]:
        vetoes.append(_w33_veto("PREMORTEM_SCORE_CLAIM_MISMATCH", sid))
    claimed_verdict = pre.get("verdict")
    if claimed_verdict is not None and claimed_verdict != surv["verdict"]:
        vetoes.append(_w33_veto("PREMORTEM_VERDICT_CLAIM_MISMATCH", sid))
    if surv["verdict"] != "PROMOTE_TO_REGISTERED_TRIAL":
        vetoes.append(_w33_veto("PREMORTEM_SURVIVAL_GATE_NOT_PASSED", f"{sid}:{surv['verdict']}"))
    eligible = not vetoes
    body = {
        "strategy_id": sid,
        "family": family,
        "closed_family": family in WAVE33_CLOSED_FAMILIES,
        "causality_proven": not _w33_check_causality(rec.get("causality")),
        "premortem": {
            "survival_score": _w33_s(surv["survival_score"], _W33_Q2),
            "verdict": surv["verdict"],
            "fatal_killers": surv["fatal_killers"],
            "severe_killers": surv["severe_killers"],
            "killer_scores": {k: _w33_s(v, _W33_Q2) for k, v in surv["killer_scores"].items()},
        },
        "certification_gate": "ELIGIBLE_FOR_BENCHMARK_CERTIFICATION" if eligible else "BLOCKED",
        "registered_trials_floor": int(REGISTRY_TRIALS),
    }
    return _w33_envelope(now_ms=now, vetoes=vetoes, accepted=1 if eligible else 0, total=1, body=body)


# ======================================================================================================
# WAVE 49-S5 (Pure Lane A) — Exact-Decimal DSR / CSCV PBO / Purged Walk-Forward & Honest Batch Certifier
# Pure stdlib only (zero additional imports; strictly respects ALLOWED_STDLIB_IMPORTS).
# Never mislabels synthetic CI fixtures as real-data proof.
# ======================================================================================================

BATCH_CERT_SCHEMA_VERSION: str = "APEX_REAL_LAKE_BATCH_CERT_V2"
ORIGIN_REAL_LOCAL_LAKE: str = "REAL_LOCAL_LAKE"
ORIGIN_CI_SYNTHETIC_FIXTURE: str = "CI_SYNTHETIC_FIXTURE"
ORIGIN_AWAITING_EXTERNAL_DATA: str = "AWAITING_EXTERNAL_VENUE_DATA"
VALID_BATCH_ORIGINS: Tuple[str, ...] = (
    ORIGIN_REAL_LOCAL_LAKE,
    ORIGIN_CI_SYNTHETIC_FIXTURE,
    ORIGIN_AWAITING_EXTERNAL_DATA,
)

VERDICT_REAL_DATA_VERIFIED: str = "REAL_DATA_VERIFIED"
VERDICT_REAL_DATA_RECORDED_FAILURE: str = "REAL_DATA_RECORDED_FAILURE"
VERDICT_SYNTHETIC_FIXTURE_PLUMBING_ONLY: str = "SYNTHETIC_FIXTURE_PLUMBING_ONLY"
VERDICT_AWAITING_EXTERNAL_VENUE_DATA: str = "AWAITING_EXTERNAL_VENUE_DATA"
VERDICT_FAIL_CAUSALITY_LEAK: str = "FAIL_CAUSALITY_LEAK"

_B49_CTX = _W33Context(prec=50, rounding=ROUND_HALF_EVEN)
_B49_ZERO = Decimal("0")
_B49_ONE = Decimal("1")
_B49_TWO = Decimal("2")
_B49_PI = Decimal("3.1415926535897932384626433832795028841971693993751")
_B49_EULER_GAMMA = Decimal("0.5772156649015328606065120900824024310421593359399")


def _b49_dec(value: Any, name: str) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{name} must be a finite numeric value, got {value!r}")
    if isinstance(value, Decimal):
        out = value
    elif isinstance(value, int):
        out = Decimal(value)
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{name} must be finite, got {value!r}")
        out = Decimal(repr(value))
    elif isinstance(value, str):
        try:
            out = Decimal(value.strip())
        except InvalidOperation as exc:
            raise ValueError(f"{name} is not a valid decimal: {value!r}") from exc
    else:
        raise ValueError(f"{name} has unsupported type {type(value).__name__}")
    if not out.is_finite():
        raise ValueError(f"{name} must be finite, got {value!r}")
    return _B49_ZERO if out == 0 else out


def _b49_q(value: Decimal, quant: Decimal = _DEC_Q6) -> Decimal:
    with _w33_localcontext(_B49_CTX):
        res = value.quantize(quant, rounding=ROUND_HALF_EVEN)
    return _B49_ZERO if res == 0 else res


def _b49_s(value: Optional[Decimal], quant: Decimal = _DEC_Q6) -> Optional[str]:
    if value is None:
        return None
    d = _b49_q(value, quant)
    txt = format(d, "f")
    return "0" if txt.lstrip("-").strip("0.") == "" else txt


def _b49_norm_cdf(x: Decimal) -> Decimal:
    """Exact high-precision standard normal CDF N(x) in Decimal (pure stdlib)."""
    with _w33_localcontext(_W33Context(prec=60, rounding=ROUND_HALF_EVEN)):
        z = x / _B49_TWO.sqrt()
        if z > Decimal("7.5"):
            return _B49_ONE
        if z < Decimal("-7.5"):
            return _B49_ZERO
        term, total, n = z, z, 0
        z2 = z * z
        eps = Decimal(10) ** -45
        while abs(term) > eps and n < 500:
            n += 1
            term = -term * z2 / Decimal(n)
            total += term / Decimal(2 * n + 1)
        erf_val = _B49_TWO / _B49_PI.sqrt() * total
        res = (_B49_ONE + erf_val) / _B49_TWO
        return max(_B49_ZERO, min(_B49_ONE, res))


def _b49_combinations(n: int, k: int) -> List[Tuple[int, ...]]:
    """Pure-Python deterministic C(n, k) index generator (zero itertools import)."""
    if k < 0 or k > n:
        return []
    if k == 0:
        return [()]
    result: List[Tuple[int, ...]] = []
    cur = list(range(k))
    while True:
        result.append(tuple(cur))
        for i in range(k - 1, -1, -1):
            if cur[i] != i + n - k:
                break
        else:
            break
        cur[i] += 1
        for j in range(i + 1, k):
            cur[j] = cur[j - 1] + 1
    return result


def compute_decimal_dsr(
    returns: Sequence[Any],
    *,
    n_trials: int = REGISTRY_TRIALS,
    periods_per_year: int = ANNUALIZATION_PERIODS_CRYPTO,
    var_sr_trials: Optional[Any] = None,
) -> Dict[str, Any]:
    """Exact Decimal Bailey & Lopez de Prado Deflated Sharpe Ratio (DSR) over per-period returns."""
    if isinstance(returns, (str, bytes)) or not isinstance(returns, Sequence):
        raise ValueError("returns must be a sequence of finite numeric values")
    if isinstance(n_trials, bool) or not isinstance(n_trials, int) or n_trials < 1:
        raise ValueError("n_trials must be an int >= 1")
    if isinstance(periods_per_year, bool) or not isinstance(periods_per_year, int) or periods_per_year < 1:
        raise ValueError("periods_per_year must be an int >= 1")

    vals = [_b49_dec(v, f"returns[{i}]") for i, v in enumerate(returns)]
    n = len(vals)
    if n < 3:
        raise ValueError("compute_decimal_dsr requires at least 3 finite observations")

    with _w33_localcontext(_B49_CTX):
        dn = Decimal(n)
        dn1 = Decimal(n - 1)
        mean = sum(vals, _B49_ZERO) / dn
        diffs = [v - mean for v in vals]
        m2_sum = sum((d * d for d in diffs), _B49_ZERO)
        var_sample = m2_sum / dn1
        if var_sample <= _B49_ZERO:
            return {
                "n": n,
                "n_trials": n_trials,
                "mean_return": _b49_q(mean, Decimal("0.00000001")),
                "std_return": _B49_ZERO,
                "per_period_sharpe": _B49_ZERO,
                "annualized_sharpe": _B49_ZERO,
                "skewness": _B49_ZERO,
                "kurtosis": Decimal("3.000000"),
                "benchmark_sr0": _B49_ZERO,
                "dsr": _B49_ZERO,
            }
        std_sample = var_sample.sqrt()
        sr_per = mean / std_sample
        ann_sr = sr_per * Decimal(periods_per_year).sqrt()
        m2_pop = m2_sum / dn
        m3_pop = sum((d * d * d for d in diffs), _B49_ZERO) / dn
        m4_pop = sum((d * d * d * d for d in diffs), _B49_ZERO) / dn
        skew = m3_pop / (m2_pop * m2_pop.sqrt()) if m2_pop > _B49_ZERO else _B49_ZERO
        kurt = m4_pop / (m2_pop * m2_pop) if m2_pop > _B49_ZERO else Decimal("3")

        var_sr = (_B49_ONE / dn1) if var_sr_trials is None else _b49_dec(var_sr_trials, "var_sr_trials")
        if var_sr < _B49_ZERO:
            raise ValueError("var_sr_trials must be >= 0")

        sr0 = _B49_ZERO
        if n_trials > 1 and var_sr > _B49_ZERO:
            tail = 1.0 / float(n_trials)
            z1 = _b49_dec(_STD_NORM.inv_cdf(1.0 - tail), "z1")
            z2 = _b49_dec(_STD_NORM.inv_cdf(1.0 - tail / math.e), "z2")
            z_max = (_B49_ONE - _B49_EULER_GAMMA) * z1 + _B49_EULER_GAMMA * z2
            sr0 = var_sr.sqrt() * z_max

        err_var = _B49_ONE - skew * sr_per + (kurt - _B49_ONE) * sr_per * sr_per / Decimal("4")
        err_floor = max(err_var, Decimal("1e-12"))
        z_stat = (sr_per - sr0) * dn1.sqrt() / err_floor.sqrt()
        dsr_prob = _b49_norm_cdf(z_stat)

    return {
        "n": n,
        "n_trials": n_trials,
        "mean_return": _b49_q(mean, Decimal("0.00000001")),
        "std_return": _b49_q(std_sample, Decimal("0.00000001")),
        "per_period_sharpe": _b49_q(sr_per, _DEC_Q6),
        "annualized_sharpe": _b49_q(ann_sr, _DEC_Q4),
        "skewness": _b49_q(skew, _DEC_Q6),
        "kurtosis": _b49_q(kurt, _DEC_Q6),
        "benchmark_sr0": _b49_q(sr0, _DEC_Q6),
        "dsr": _b49_q(dsr_prob, _DEC_Q6),
    }


def _b49_sample_sr(values: Sequence[Decimal]) -> Decimal:
    n = len(values)
    if n < 2:
        return _B49_ZERO
    with _w33_localcontext(_B49_CTX):
        dn = Decimal(n)
        mean = sum(values, _B49_ZERO) / dn
        var = sum(((v - mean) * (v - mean) for v in values), _B49_ZERO) / Decimal(n - 1)
        if var <= _B49_ZERO:
            return _B49_ZERO
        return mean / var.sqrt()


def compute_decimal_cscv_pbo(
    return_matrix: Sequence[Sequence[Any]],
    *,
    n_splits: int = 8,
) -> Dict[str, Any]:
    """Exact Decimal Combinatorially Symmetric Cross-Validation (CSCV) Probability of Backtest Overfitting."""
    if isinstance(n_splits, bool) or not isinstance(n_splits, int) or n_splits < 4 or n_splits % 2 != 0:
        raise ValueError("n_splits must be an even integer >= 4")
    if isinstance(return_matrix, (str, bytes)) or not isinstance(return_matrix, Sequence) or len(return_matrix) < n_splits:
        raise ValueError("return_matrix must have at least n_splits rows")

    rows: List[Tuple[Decimal, ...]] = []
    n_cols: Optional[int] = None
    for r_idx, row in enumerate(return_matrix):
        if isinstance(row, (str, bytes)) or not isinstance(row, Sequence):
            raise ValueError(f"return_matrix[{r_idx}] must be a sequence")
        parsed = tuple(_b49_dec(v, f"return_matrix[{r_idx}][{c_idx}]") for c_idx, v in enumerate(row))
        if n_cols is None:
            n_cols = len(parsed)
            if n_cols < 2:
                raise ValueError("CSCV PBO requires at least 2 candidate strategy columns")
        elif len(parsed) != n_cols:
            raise ValueError("all rows in return_matrix must have identical length")
        rows.append(parsed)

    assert n_cols is not None
    n_rows = len(rows)
    base_size, rem = divmod(n_rows, n_splits)
    blocks: List[List[Tuple[Decimal, ...]]] = []
    cursor = 0
    for i in range(n_splits):
        size = base_size + (1 if i < rem else 0)
        blocks.append(rows[cursor : cursor + size])
        cursor += size

    combos = _b49_combinations(n_splits, n_splits // 2)
    overfit_sum = _B49_ZERO
    median_rank_threshold = Decimal(n_cols + 1) / _B49_TWO

    with _w33_localcontext(_B49_CTX):
        for sel in combos:
            sel_set = set(sel)
            in_rows = [row for idx in sel for row in blocks[idx]]
            out_rows = [row for idx in range(n_splits) if idx not in sel_set for row in blocks[idx]]
            is_scores = [_b49_sample_sr([r[c] for r in in_rows]) for c in range(n_cols)]
            oos_scores = [_b49_sample_sr([r[c] for r in out_rows]) for c in range(n_cols)]
            max_is = max(is_scores)
            winner_oos = [oos_scores[c] for c in range(n_cols) if is_scores[c] == max_is]
            hit_count = _B49_ZERO
            for w_score in winner_oos:
                less = sum(1 for x in oos_scores if x < w_score)
                equal = sum(1 for x in oos_scores if x == w_score)
                rank = Decimal(less) + Decimal(equal + 1) / _B49_TWO
                if rank <= median_rank_threshold:
                    hit_count += _B49_ONE
            overfit_sum += hit_count / Decimal(len(winner_oos))

        pbo = overfit_sum / Decimal(len(combos))

    return {
        "n_periods": n_rows,
        "n_candidates": n_cols,
        "n_splits": n_splits,
        "combinations_evaluated": len(combos),
        "pbo": _b49_q(pbo, _DEC_Q6),
    }


def compute_decimal_purged_walk_forward(
    returns: Sequence[Any],
    *,
    n_splits: int = 5,
    embargo: int = 2,
    min_train: Optional[int] = None,
    periods_per_year: int = ANNUALIZATION_PERIODS_CRYPTO,
) -> Dict[str, Any]:
    """Exact Decimal expanding purged walk-forward validation with mandatory purge+embargo gap."""
    if isinstance(returns, (str, bytes)) or not isinstance(returns, Sequence):
        raise ValueError("returns must be a sequence")
    vals = [_b49_dec(v, f"returns[{i}]") for i, v in enumerate(returns)]
    n = len(vals)
    if isinstance(n_splits, bool) or not isinstance(n_splits, int) or n_splits < 1:
        raise ValueError("n_splits must be an int >= 1")
    if isinstance(embargo, bool) or not isinstance(embargo, int) or embargo < 1:
        raise ValueError("embargo must be an int >= 1")
    first = max(n // 3, embargo + 3) if min_train is None else min_train
    if isinstance(first, bool) or not isinstance(first, int) or first < embargo + 2:
        raise ValueError("min_train must leave >= 2 training bars after purge+embargo")
    if n - first < n_splits * 2:
        raise ValueError("insufficient observations for requested purged walk-forward splits")

    test_total = n - first
    base_len, rem = divmod(test_total, n_splits)
    folds: List[Dict[str, Any]] = []
    oos_sharpes: List[Decimal] = []
    pos_folds = 0
    cursor = first

    with _w33_localcontext(_B49_CTX):
        ann_factor = Decimal(periods_per_year).sqrt()
        for f_idx in range(n_splits):
            flen = base_len + (1 if f_idx < rem else 0)
            test_start = cursor
            test_end = cursor + flen
            train_end = test_start - embargo
            if train_end < 2:
                raise ValueError("purge and embargo leave fewer than 2 training bars")
            train_slice = vals[:train_end]
            test_slice = vals[test_start:test_end]
            is_sr = _b49_sample_sr(train_slice) * ann_factor
            oos_sr = _b49_sample_sr(test_slice) * ann_factor
            oos_sharpes.append(oos_sr)
            if oos_sr > _B49_ZERO:
                pos_folds += 1
            folds.append(
                {
                    "fold": f_idx + 1,
                    "train_bars": len(train_slice),
                    "embargo_gap_bars": embargo,
                    "test_start": test_start,
                    "test_end": test_end - 1,
                    "test_bars": len(test_slice),
                    "is_ann_sharpe": _b49_s(is_sr, _DEC_Q4),
                    "oos_ann_sharpe": _b49_s(oos_sr, _DEC_Q4),
                }
            )
            cursor = test_end

        mean_oos = sum(oos_sharpes, _B49_ZERO) / Decimal(len(oos_sharpes))
        worst_oos = min(oos_sharpes)
        pos_ratio = Decimal(pos_folds) / Decimal(len(oos_sharpes))

    return {
        "n_bars": n,
        "n_splits": n_splits,
        "embargo_bars": embargo,
        "mean_oos_ann_sharpe": _b49_q(mean_oos, _DEC_Q4),
        "worst_fold_oos_ann_sharpe": _b49_q(worst_oos, _DEC_Q4),
        "positive_fold_ratio": _b49_q(pos_ratio, _DEC_Q4),
        "folds": folds,
    }


@dataclass(frozen=True)
class BatchCertCandidate:
    """Single F01-F08 frontier or P01-P16 pillar specification for deterministic batch certification."""

    spec_id: str
    spec_kind: str  # "FRONTIER" | "PILLAR"
    title: str
    data_origin: str  # REAL_LOCAL_LAKE | CI_SYNTHETIC_FIXTURE | AWAITING_EXTERNAL_VENUE_DATA
    returns: Tuple[Decimal, ...] = ()
    candidate_matrix: Optional[Tuple[Tuple[Decimal, ...], ...]] = None
    causal_proof: Mapping[str, Any] = field(default_factory=dict)
    n_trials: int = REGISTRY_TRIALS
    periods_per_year: int = ANNUALIZATION_PERIODS_CRYPTO
    sharpe_bar: Decimal = Decimal("0.75")
    dsr_bar: Decimal = Decimal("0.50")
    pbo_max_bar: Decimal = Decimal("0.50")


def certify_batch_candidates(
    candidates: Sequence[BatchCertCandidate],
    *,
    certified_at_utc: str = "2026-12-01T00:00:00Z",
    batch_id: str = "w49_s5_batch",
) -> Dict[str, Any]:
    """Deterministic exact-Decimal batch certifier over F01-F08 & P01-P16 specs.

    Strict honesty rule:
      - Synthetic CI fixture runs ALWAYS receive ``SYNTHETIC_FIXTURE_PLUMBING_ONLY`` (never ``REAL_DATA_VERIFIED``).
      - Specs awaiting external venue data receive ``AWAITING_EXTERNAL_VENUE_DATA``.
      - Any failed ``prefix_sha256`` causality proof receives ``FAIL_CAUSALITY_LEAK``.
      - Only a ``REAL_LOCAL_LAKE`` candidate passing causality, purged walk-forward OOS Sharpe,
        exact Decimal DSR, and CSCV PBO earns ``REAL_DATA_VERIFIED``.
    """
    clean_ts = _validate_utc_iso_timestamp(certified_at_utc, "certified_at_utc")
    if not isinstance(batch_id, str) or not batch_id.strip():
        raise ValueError("batch_id must be a non-empty string")

    results: List[Dict[str, Any]] = []
    counts = {
        VERDICT_REAL_DATA_VERIFIED: 0,
        VERDICT_REAL_DATA_RECORDED_FAILURE: 0,
        VERDICT_SYNTHETIC_FIXTURE_PLUMBING_ONLY: 0,
        VERDICT_AWAITING_EXTERNAL_VENUE_DATA: 0,
        VERDICT_FAIL_CAUSALITY_LEAK: 0,
    }

    for cand in candidates:
        if not isinstance(cand, BatchCertCandidate):
            raise ValueError("candidates must contain BatchCertCandidate instances")
        if cand.data_origin not in VALID_BATCH_ORIGINS:
            raise ValueError(f"invalid data_origin {cand.data_origin!r} for {cand.spec_id}")
        if cand.spec_kind not in ("FRONTIER", "PILLAR"):
            raise ValueError(f"invalid spec_kind {cand.spec_kind!r} for {cand.spec_id}")
        if isinstance(cand.n_trials, bool) or not isinstance(cand.n_trials, int) or cand.n_trials < REGISTRY_TRIALS:
            # W66 (R-197): a declared trial count below the firm registry is refused, as in certify_strategy_or_stack
            raise ValueError(f"n_trials={cand.n_trials!r} for {cand.spec_id} is below REGISTRY_TRIALS={REGISTRY_TRIALS}")

        proof = cand.causal_proof if isinstance(cand.causal_proof, Mapping) else {}
        p_sha = proof.get("prefix_sha256")
        p_hex_ok = (isinstance(p_sha, str) and _w33_is_hex64(p_sha)) or (
            isinstance(p_sha, Mapping) and bool(p_sha) and all(_w33_is_hex64(v) for v in p_sha.values())
        )
        neg_ctrl = proof.get("negative_control_detected", True)
        causality_ok = bool(proof.get("passed") is True and p_hex_ok and neg_ctrl is True)

        dsr_block: Optional[Dict[str, Any]] = None
        wf_block: Optional[Dict[str, Any]] = None
        pbo_block: Optional[Dict[str, Any]] = None

        if len(cand.returns) >= 20:
            dsr_raw = compute_decimal_dsr(
                cand.returns,
                n_trials=cand.n_trials,
                periods_per_year=cand.periods_per_year,
            )
            dsr_block = {
                "n": dsr_raw["n"],
                "n_trials": dsr_raw["n_trials"],
                "annualized_sharpe": _b49_s(dsr_raw["annualized_sharpe"], _DEC_Q4),
                "dsr": _b49_s(dsr_raw["dsr"], _DEC_Q6),
                "benchmark_sr0": _b49_s(dsr_raw["benchmark_sr0"], _DEC_Q6),
                "skewness": _b49_s(dsr_raw["skewness"], _DEC_Q4),
                "kurtosis": _b49_s(dsr_raw["kurtosis"], _DEC_Q4),
            }
            n_splits = 5 if len(cand.returns) >= 30 else 3
            wf_raw = compute_decimal_purged_walk_forward(
                cand.returns,
                n_splits=n_splits,
                embargo=2,
                periods_per_year=cand.periods_per_year,
            )
            wf_block = {
                "n_bars": wf_raw["n_bars"],
                "n_splits": wf_raw["n_splits"],
                "embargo_bars": wf_raw["embargo_bars"],
                "mean_oos_ann_sharpe": _b49_s(wf_raw["mean_oos_ann_sharpe"], _DEC_Q4),
                "worst_fold_oos_ann_sharpe": _b49_s(wf_raw["worst_fold_oos_ann_sharpe"], _DEC_Q4),
                "positive_fold_ratio": _b49_s(wf_raw["positive_fold_ratio"], _DEC_Q4),
                "folds": wf_raw["folds"],
            }
        else:
            dsr_raw = None
            wf_raw = None

        if cand.candidate_matrix is not None and len(cand.candidate_matrix) >= 8:
            pbo_raw = compute_decimal_cscv_pbo(cand.candidate_matrix, n_splits=8)
            pbo_block = {
                "n_periods": pbo_raw["n_periods"],
                "n_candidates": pbo_raw["n_candidates"],
                "n_splits": pbo_raw["n_splits"],
                "combinations_evaluated": pbo_raw["combinations_evaluated"],
                "pbo": _b49_s(pbo_raw["pbo"], _DEC_Q6),
            }
        else:
            pbo_raw = None

        if not causality_ok:
            verdict = VERDICT_FAIL_CAUSALITY_LEAK
            real_cert = False
        elif cand.data_origin == ORIGIN_AWAITING_EXTERNAL_DATA or dsr_raw is None or wf_raw is None:
            verdict = VERDICT_AWAITING_EXTERNAL_VENUE_DATA
            real_cert = False
        elif cand.data_origin == ORIGIN_CI_SYNTHETIC_FIXTURE:
            verdict = VERDICT_SYNTHETIC_FIXTURE_PLUMBING_ONLY
            real_cert = False
        else:
            pbo_ok = (pbo_raw is None) or (pbo_raw["pbo"] <= cand.pbo_max_bar)
            passed_all = bool(
                dsr_raw["annualized_sharpe"] > _B49_ZERO
                and wf_raw["mean_oos_ann_sharpe"] > cand.sharpe_bar
                and dsr_raw["dsr"] >= cand.dsr_bar
                and pbo_ok
            )
            verdict = VERDICT_REAL_DATA_VERIFIED if passed_all else VERDICT_REAL_DATA_RECORDED_FAILURE
            real_cert = passed_all

        counts[verdict] += 1
        results.append(
            {
                "spec_id": cand.spec_id,
                "spec_kind": cand.spec_kind,
                "title": cand.title,
                "data_origin": cand.data_origin,
                "real_data_certified": real_cert,
                "verdict": verdict,
                "causality_passed": causality_ok,
                "prefix_sha256": p_sha if isinstance(p_sha, str) else (
                    {str(k): str(v) for k, v in sorted(p_sha.items())} if isinstance(p_sha, Mapping) else None
                ),
                "dsr_metrics": dsr_block,
                "purged_walk_forward": wf_block,
                "cscv_pbo": pbo_block,
            }
        )

    body: Dict[str, Any] = {
        "schema_version": BATCH_CERT_SCHEMA_VERSION,
        "batch_id": batch_id.strip(),
        "certified_at_utc": clean_ts,
        "execution_mode": EXECUTION_MODE_GUARD,
        "paper_shadow_only": True,
        "live_order_capable": False,
        "registry_trials_floor": int(REGISTRY_TRIALS),
        "synthetic_never_certified_as_real": True,
        "summary": {
            "total_specs": len(results),
            "frontiers_count": sum(1 for r in results if r["spec_kind"] == "FRONTIER"),
            "pillars_count": sum(1 for r in results if r["spec_kind"] == "PILLAR"),
            "causality_passed_count": sum(1 for r in results if r["causality_passed"]),
            "real_data_certified_count": sum(1 for r in results if r["real_data_certified"]),
            "by_verdict": counts,
        },
        "results": results,
    }
    raw = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    body["batch_sha256"] = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return body


def verify_batch_certification_report(report: Any) -> bool:
    """Verify canonical batch_sha256 seal, paper posture, and anti-synthetic-mislabeling invariant."""
    if not isinstance(report, Mapping) or report.get("schema_version") != BATCH_CERT_SCHEMA_VERSION:
        return False
    if report.get("paper_shadow_only") is not True or report.get("live_order_capable") is not False:
        return False
    digest = report.get("batch_sha256")
    if not _w33_is_hex64(digest):
        return False
    results = report.get("results")
    if not isinstance(results, list):
        return False
    for row in results:
        if not isinstance(row, Mapping):
            return False
        # Mechanical honesty guard: non-real origins can NEVER carry REAL_DATA_VERIFIED or real_data_certified=True
        if row.get("data_origin") != ORIGIN_REAL_LOCAL_LAKE:
            if row.get("verdict") == VERDICT_REAL_DATA_VERIFIED or row.get("real_data_certified") is True:
                return False
    body = {k: v for k, v in report.items() if k != "batch_sha256"}
    try:
        raw = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    except (TypeError, ValueError):
        return False
    return hashlib.sha256(raw.encode("utf-8")).hexdigest() == digest


__all__ = [
    "ANNUALIZATION_PERIODS_CRYPTO",
    "BATCH_CERT_SCHEMA_VERSION",
    "CANONICAL_CRISIS_SCENARIOS",
    "CERTIFICATION_DOMAIN_TAG",
    "CERTIFICATION_SCHEMA_VERSION",
    "DEFAULT_AUM_TIERS_USD",
    "DEFAULT_COST_MULTIPLIERS",
    "DEFAULT_FIRM_SR_SD",
    "DEFAULT_FIRM_TRIALS",
    "DEFAULT_TARGET_SHARPE_BREAKEVEN",
    "EXECUTION_MODE_GUARD",
    "FLAGSHIP_STACK_IDS",
    "ORIGIN_AWAITING_EXTERNAL_DATA",
    "ORIGIN_CI_SYNTHETIC_FIXTURE",
    "ORIGIN_REAL_LOCAL_LAKE",
    "PILLAR_NAMES",
    "PILLAR_ORDER",
    "PILLAR_STATUSES",
    "PILLAR_WEIGHTS",
    "PREVIEW_MODE_TAG",
    "VERDICT_AWAITING_EXTERNAL_VENUE_DATA",
    "VERDICT_FAIL_CAUSALITY_LEAK",
    "VERDICT_REAL_DATA_RECORDED_FAILURE",
    "VERDICT_REAL_DATA_VERIFIED",
    "VERDICT_SYNTHETIC_FIXTURE_PLUMBING_ONLY",
    "BatchCertCandidate",
    "CapacityPoint",
    "CapacityScalingResult",
    "CertificationReport",
    "CostStressSummary",
    "FeeStressResult",
    "PillarScore",
    "StrategyBenchmarkInput",
    "TailMetrics",
    "audit_pillar_completeness",
    "build_benchmark_dashboard_payload",
    "certify_batch_candidates",
    "certify_strategy_or_stack",
    "check_causal_invariance",
    "compute_aum_capacity_curve",
    "compute_certificate_fingerprint",
    "compute_decimal_cscv_pbo",
    "compute_decimal_dsr",
    "compute_decimal_purged_walk_forward",
    "compute_effective_num_bets",
    "compute_psr_dsr",
    "compute_sleeve_orthogonality",
    "compute_tail_metrics",
    "run_cost_multiplier_stress",
    "verify_batch_certification_report",
    "verify_certificate_integrity",
    "WAVE33_FUND_UPGRADED",
    "Wave33FundOverlayError",
    "apply_wave33_fund_overlay",
    "verify_wave33_overlay_seal",
    "WAVE33_CLOSED_FAMILIES",
    "WAVE33_PREMORTEM_WEIGHTS",
    "wave33_survival_from_killers",
]
