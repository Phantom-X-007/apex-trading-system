"""APEX Wave 16B Engine #4 — C283 Clone-Guard & Immutable Legacy Challenger Evidence Bridge.

================================================================================
FORMAL MATHEMATICAL SPECIFICATION (docs/GROUND_TRUTH.md §0, §2, §4, §5, §6)
================================================================================

1. Purpose & Archaeology Rank #10 Problem Statement (`gpt-6.2-sol (high)`)
   Live PC forward books over 9-19 Nov 2026 exposed a severe hidden-duplication
   trap: `bayes_band`, `chassis_robot_breakout`, `chassis_refined_gold`, and
   `trend` exhibited pairwise daily return correlations of `0.98 - 1.00`.
   Naive multi-sleeve stacking or naive bandit routing allocates capital across
   all four sleeves as if they were four orthogonal bets (`4 * 20% = 80%`),
   when in reality they represent ONE duplicated trend risk bucket.

   This module provides two strictly causal, offline, pure-stdlib institutional
   mechanisms:
     (A) **C283 Clone-Guard Deduplication & Exact Decimal Bucket Caps**
         (`detect_clone_clusters_causal`, `apply_clone_guard_bucket_caps`):
         Detects correlated clone clusters strictly from causal closed-bar
         returns available on or before `decision_ts_ms`, collapses each clone
         cluster into a single capped risk bucket (`<= max_cluster_weight`,
         default `Decimal("0.200000")`) via exact `decimal.Decimal`
         (`ROUND_HALF_UP`), and exposes hidden duplication via Meucci (2009)
         Principal-Component Effective Number of Bets (`raw_naive_enb` vs
         `true_enb`) using deterministic Jacobi eigendecomposition.
     (B) **Immutable Versioned Legacy Forward-Stream Evidence Bridge**
         (`normalize_legacy_forward_stream`,
          `evaluate_legacy_challenger_vs_control`):
         Normalizes finalized legacy PC forward streams (`hl_core`,
         `bayes_band`, `chassis_robot_breakout`, `chassis_refined_gold`,
         `core_turbo_30`, `whale_exit`, `xyz_orb`, `statarb_shadow`,
         `outcome_taker`, `llm_desk`, `kronos_fwd`, `estate_shadow`,
         `macro_shadow`) with strict causal arrival/clock/monotonicity
         validation, seals each stream with an immutable SHA-256
         `evidence_version`, and evaluates each challenger against its matched
         fixed control (`C281` half-cut control for `whale_exit`, abstention
         control for `llm_desk`, `C33` control for `macro_shadow`, `C283`
         clone-guarded trend bucket for `bayes_band`/chassis, etc.).

2. Constitutional Safety & Purity Boundaries
   - `EXECUTION_MODE = "PAPER_SHADOW_ONLY"`
   - `LIVE_ORDER_CAPABLE = False`
   - `FEE_SCHEDULE_VERIFIED = False`  (base fee schedules remain unverified
     per `apex/venue_profiles.py` and `docs/GROUND_TRUTH.md` §1.1)
   - `ADVISORY_ONLY = True`
   - `CANDIDATE_STATUS = "UNREGISTERED_RESEARCH_CANDIDATE"`
   - Pure Python standard library ONLY (`dataclasses`, `decimal`, `hashlib`,
     `json`, `math`, `random`, `typing`). Zero third-party packages, zero
     network calls, zero filesystem I/O, zero ambient wall-clock reads, zero
     signing/key material, strict RFC-8259 JSON (`allow_nan=False`).
   - Fail-closed `PermissionError` whenever `live=True` (or any non-`False`
     value) is passed to any configuration or engine entry point.
   - Passing offline checks or advisory challenger evaluation NEVER authorizes
     live capital, order submission, or trial-registry mutation.

3. Timestamp, Causal Availability & Sign Conventions (`GROUND_TRUTH.md` §2, §6)
   - All timestamps are naive UTC integer epoch milliseconds (`int`, rejecting
     `bool` and negative values):
       * `bar_open_ts_ms`: bar open timestamp (UTC midnight `00:00:00` for daily
         bars; `bar_duration_ms = 86_400_000`).
       * `event_ts_ms`: bar close timestamp (`event_ts_ms >= bar_open_ts_ms`).
       * `arrival_ts_ms`: receipt / availability timestamp
         (`arrival_ts_ms >= event_ts_ms`, latency = `arrival_ts_ms - event_ts_ms >= 0`).
   - Explicit decision clock `decision_ts_ms` (never ambient wall clock):
       * **Pre-state-mutation validation**: Every candidate record is validated
         BEFORE updating any stream state or statistics. Rejections leave state
         bit-for-bit unchanged:
           1. Unclosed/provisional mark (`finalized is not True`) -> rejected.
           2. Non-int/bool/negative timestamps -> rejected.
           3. Clock inversion (`event_ts_ms < bar_open_ts_ms` or
              `arrival_ts_ms < event_ts_ms`) -> rejected.
           4. Clock skew (`|clock_skew_ms| > max_clock_skew_ms`, default 5 s) -> rejected.
           5. Unarrived / future bar (`arrival_ts_ms > decision_ts_ms` or
              `event_ts_ms > decision_ts_ms`) -> rejected.
           6. Duplicate timestamp (`event_ts_ms` or `bar_open_ts_ms` already
              accepted) -> rejected without overwriting existing state.
           7. Non-monotonic timestamp (`event_ts_ms < last_event_ts_ms` when
              `require_monotonic=True`) -> rejected.
           8. Non-finite / bool numeric fields (`NaN`, `+/-Inf`, `bool`, `None`)
              or invalid execution cost (`cost_return < 0`,
              `net_return > gross_return + 1e-12`, `exposure < 0`, `turnover < 0`)
              -> rejected.
       * **Staleness fail-closed check**: For any stream with latest accepted
         arrival `t_last`, `data_age_ms = decision_ts_ms - t_last`. If
         `data_age_ms > max_data_age_ms` (default 48 h = `172_800_000` ms per
         `GROUND_TRUTH.md` §2), the stream is marked `STALE_DATA_FAIL_CLOSED`,
         excluded from active clustering, and assigned exact `Decimal("0.000000")`.
   - Sign conventions:
       * Returns are fractional per period (`+0.01` = `+1%`); positive loss
         `L_t = -r_t`.
       * Positive funding rate means longs pay shorts.
       * Net returns strictly include realistic execution friction
         (`half_spread_bp + fee_bp + slippage_bp`, no mid-fill optimism).

4. C283 Causal Correlation, Single-Linkage Clustering & Exact Decimal Caps
   - Let `S_i(t)` be the last `W` (default `W = 60`) validated finalized bars
     of sleeve `i` with `arrival_ts_ms <= decision_ts_ms`.
   - For any pair `(i, j)` of active sleeves, let `T_{ij}(t)` be the sorted
     intersection of their shared `event_ts_ms` values (capped to the most
     recent `W` shared bars). If `|T_{ij}(t)| >= min_obs` (default `10`) and
     both sample standard deviations exceed `1e-12`, the causal Pearson
     correlation is:
         rho_{ij}(t) = sum_k (r_{i,k} - rbar_i)(r_{j,k} - rbar_j)
                       / sqrt(sum_k (r_{i,k} - rbar_i)^2 * sum_k (r_{j,k} - rbar_j)^2)
     clamped to `[-1.0, 1.0]`.
   - **Deterministic Single-Linkage Connected Components**:
     Build undirected graph `G_t = (V, E_t)` with edge `(i, j) in E_t` iff
     `rho_{ij}(t) >= clone_corr_threshold` (default `0.85`). Connected
     components are extracted via deterministic Union-Find over
     lexicographically sorted sleeve IDs. Each component `C` is sorted
     lexicographically, and components are ordered by `(-len(C), C)`.
   - **Causal Canonical Representative Selection**:
     Within each cluster `C`, rank members strictly using `<= decision_ts_ms`
     realized net return statistics:
       1. Highest causal annualized net Sharpe (`sqrt(365) * mean / sd`)
       2. Tie-break: lowest causal max drawdown
       3. Tie-break: lexicographically smallest `sleeve_id`
   - **Exact Decimal Bucket Cap Enforcement (`ROUND_HALF_UP`)**:
     Using quantization grid `Q = Decimal("0.000001")` and cap
     `W_cap = Decimal(max_cluster_weight)` (default `Decimal("0.200000")`),
     for every cluster `C` (multi-sleeve clone cluster OR singleton):
         G_raw(C) = sum_{i in C} |w_i^raw|
         B(C)     = min(G_raw(C), W_cap)
     Modes:
       * `canonical_winner`: canonical representative receives `B(C)` (preserving
         canonical sign) and all non-canonical clones receive `Decimal("0.000000")`.
       * `equal_split`: water-filling equal split of `B(C)` across active clones
         bounded individually by `|w_i^raw|` (risk-reduction-only per sleeve).
       * `proportional`: pro-rata scaling by `B(C) / G_raw(C)` when
         `G_raw(C) > W_cap`.
     After `ROUND_HALF_UP` quantization to `1e-6`, deterministic ULP trimming
     guarantees the ironclad exact Decimal invariant:
         sum_{i in C} |w_i^guarded| <= min(G_raw(C), W_cap) <= W_cap
     with zero rounding overshoot even for non-terminating divisions (`0.20 / 3`).

5. Raw Naive ENB vs Post-Clone-Guard True ENB (Jacobi Eigendecomposition)
   - Consistent with APEX Wave 11 (`apex/fund/benchmark_certifier.py`), given
     causal sample covariance matrix `Sigma_t` over active sleeves and active
     weight vector `w` (`|w_i| > 1e-12`), form the weighted-sleeve P&L
     covariance matrix:
         M_t(w) = diag(w) @ Sigma_t @ diag(w)
     and compute its symmetric eigendecomposition `M_t = V diag(lambda) V^T`
     via deterministic pure-stdlib Jacobi rotations.
   - Normalized principal-factor variance shares (`lambda_k^+ = max(lambda_k, 0)`):
         p_k = lambda_k^+ / sum_m lambda_m^+
         ENB(w, Sigma_t) = exp(-sum_{p_k > 1e-15} p_k * ln(p_k)) in [1, K_active].
   - This continuous weighted-covariance eigenvalue entropy avoids the
     degenerate-eigenvector discontinuity of unweighted eigenvector projection
     on near-isotropic orthogonal sleeves while strictly capturing both weight
     concentration and clone correlation rank collapse.
   - Comparing `raw_naive_enb = ENB(w_raw, Sigma_t)` against
     `true_enb = ENB(w_guarded, Sigma_t)` immediately exposes hidden clone
     concentration and verifies post-guard orthogonal diversification gain.

6. Matched-Exposure Legacy Challenger vs Control Evaluation & SHA-256 Sealing
   - Over exact shared closed bars `event_ts_ms` (`arrival_ts_ms <= decision_ts_ms`):
     * Matched-exposure scaling ratio:
       `scale = mean(e_ctrl) / mean(e_chal)` when both mean exposures `> 1e-12`,
       else `1.0` (e.g. abstention control with `e_ctrl == 0`).
     * Evaluates matched-exposure net Sharpe, max drawdown, total return,
       pairwise overlap correlation, turnover delta, paired excess-return
       t-statistic, double-cost (`2x`) net return stress, and the C283 HL_EDGE
       §112 drawdown/return tolerance bar (`dd_chal < dd_ctrl` and
       `ret_chal >= ret_ctrl - 0.10 * |ret_ctrl|`).
     * Seals every normalized stream and paired evaluation with a 64-hex
       tamper-evident SHA-256 `evidence_version` over canonical RFC-8259 JSON.
================================================================================
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import hashlib
import json
import math
import random
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union
from apex.trials import REGISTRY_TRIALS

# ---------------------------------------------------------------------------
# Constitutional Safety & Domain Constants
# ---------------------------------------------------------------------------
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
LIVE_ORDER_CAPABLE: bool = False
FEE_SCHEDULE_VERIFIED: bool = False
ADVISORY_ONLY: bool = True
CANDIDATE_STATUS: str = "UNREGISTERED_RESEARCH_CANDIDATE"

ENGINE_ID: str = "legacy_challenger_bridge"
ENGINE_VERSION: str = "16B.4.0"
SCHEMA_VERSION: str = "APEX_WAVE16B_LEGACY_CHALLENGER_BRIDGE_V1"
EVIDENCE_DOMAIN_TAG: str = "APEX_WAVE16B_LEGACY_BRIDGE_EVIDENCE_V1"
PREVIEW_PROVENANCE_TIER: str = "OFFLINE_CERTIFICATION_PREVIEW"
FORWARD_PROVENANCE_TIER: str = "LIVE_FORWARD_ON_DISK"

DEFAULT_CLONE_CORR_THRESHOLD: float = 0.85
DEFAULT_MIN_OBS: int = 10
DEFAULT_ROLLING_WINDOW: int = 60
DEFAULT_MAX_CLUSTER_WEIGHT: Decimal = Decimal("0.200000")
WEIGHT_QUANT: Decimal = Decimal("0.000001")
DEC_ZERO: Decimal = Decimal("0.000000")
DEC_ONE: Decimal = Decimal("1.000000")

DAY_MS: int = 86_400_000
HOUR_MS: int = 3_600_000
MAX_DATA_AGE_MS: int = 48 * HOUR_MS          # 48h per docs/GROUND_TRUTH.md §2
MAX_CLOCK_SKEW_MS: int = 5_000               # 5s per AGENTS.md §1 Pillar 9 & §4
ANNUALIZATION_DAYS: float = 365.0
FIRM_REGISTRY_TRIALS: int = REGISTRY_TRIALS              # read-only mirror of apex/trials.py
FIRM_SR_SD: float = 0.91                     # docs/GROUND_TRUTH.md §5
C283_RETURN_TOLERANCE: float = 0.10          # HL_EDGE §112: shadow >= fixed - 0.10*|fixed|

# Unverified base execution cost assumptions (GROUND_TRUTH.md §1.1, FEE_SCHEDULE_VERIFIED=False)
DEFAULT_BASE_TAKER_FEE_BP: float = 4.5
DEFAULT_BASE_HALF_SPREAD_BP: float = 1.5
DEFAULT_BASE_SLIPPAGE_BP: float = 2.0

# Deterministic reference epoch: 2026-09-10 00:00:00 UTC (70 daily bars -> 2026-11-19 00:00:00 UTC)
NOV2026_START_EPOCH_MS: int = 1_788_998_400_000

VALID_ALLOCATION_MODES: Tuple[str, ...] = (
    "canonical_winner",
    "equal_split",
    "proportional",
)

# ---------------------------------------------------------------------------
# Canonical Legacy PC Forward Stream & Matched Control Registry
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class LegacyStreamSpec:
    """Immutable metadata contract for a legacy PC forward stream and its matched control."""

    stream_id: str
    display_name: str
    risk_bucket: str
    matched_control_id: str
    matched_control_label: str
    state_source_hint: str
    registration_ref: str
    min_graduation_bars: int
    provenance_tier: str = FORWARD_PROVENANCE_TIER

    def to_dict(self) -> Dict[str, Any]:
        return {
            "stream_id": self.stream_id,
            "display_name": self.display_name,
            "risk_bucket": self.risk_bucket,
            "matched_control_id": self.matched_control_id,
            "matched_control_label": self.matched_control_label,
            "state_source_hint": self.state_source_hint,
            "registration_ref": self.registration_ref,
            "min_graduation_bars": self.min_graduation_bars,
            "provenance_tier": self.provenance_tier,
        }


CANONICAL_LEGACY_STREAMS: Mapping[str, LegacyStreamSpec] = {
    "hl_core": LegacyStreamSpec(
        stream_id="hl_core",
        display_name="Hyperliquid Core Carry",
        risk_bucket="carry_core",
        matched_control_id="fixed_hl_core_baseline",
        matched_control_label="Fixed 1x HL Core Carry Baseline",
        state_source_hint="state/fund/hl_shadow",
        registration_ref="HL_EDGE_CORE",
        min_graduation_bars=56,
    ),
    "bayes_band": LegacyStreamSpec(
        stream_id="bayes_band",
        display_name="Bayesian Band Trend (4h Vol-Targeted)",
        risk_bucket="trend_cluster",
        matched_control_id="c283_clone_guarded_trend_bucket",
        matched_control_label="C283 Clone-Guarded Single Trend Bucket (<=20% cap)",
        state_source_hint="state/fund/estate",
        registration_ref="C283",
        min_graduation_bars=56,
    ),
    "chassis_robot_breakout": LegacyStreamSpec(
        stream_id="chassis_robot_breakout",
        display_name="Chassis Robot Breakout Trend",
        risk_bucket="trend_cluster",
        matched_control_id="c283_clone_guarded_trend_bucket",
        matched_control_label="C283 Clone-Guarded Single Trend Bucket (<=20% cap)",
        state_source_hint="state/fund/estate",
        registration_ref="C283",
        min_graduation_bars=56,
    ),
    "chassis_refined_gold": LegacyStreamSpec(
        stream_id="chassis_refined_gold",
        display_name="Chassis Refined Gold Trend",
        risk_bucket="trend_cluster",
        matched_control_id="c283_clone_guarded_trend_bucket",
        matched_control_label="C283 Clone-Guarded Single Trend Bucket (<=20% cap)",
        state_source_hint="state/fund/estate",
        registration_ref="C283",
        min_graduation_bars=56,
    ),
    "core_turbo_30": LegacyStreamSpec(
        stream_id="core_turbo_30",
        display_name="Core Turbo 30% Vol Carry Lever",
        risk_bucket="carry_core",
        matched_control_id="hl_core_1x_carry_control",
        matched_control_label="Matched 1x hl_core Carry Control (HL_EDGE §77)",
        state_source_hint="state/fund/dynamic",
        registration_ref="HL_EDGE_77",
        min_graduation_bars=56,
    ),
    "whale_exit": LegacyStreamSpec(
        stream_id="whale_exit",
        display_name="Whale Exit Cohort Propagation Overlay",
        risk_bucket="micro_flow",
        matched_control_id="c281_half_cut_control",
        matched_control_label="C281 Matched Random-Hour & Stack-Core Half-Cut Control",
        state_source_hint="state/whale_exit",
        registration_ref="C281",
        min_graduation_bars=84,
    ),
    "xyz_orb": LegacyStreamSpec(
        stream_id="xyz_orb",
        display_name="HIP-3 XYZ Opening-Range Breakout",
        risk_bucket="event_breakout",
        matched_control_id="xyz_orb_random_entry_control",
        matched_control_label="Matched XYZ Session Random-Entry Control",
        state_source_hint="state/xyz_orb",
        registration_ref="HL_EDGE_XYZ_ORB",
        min_graduation_bars=56,
    ),
    "statarb_shadow": LegacyStreamSpec(
        stream_id="statarb_shadow",
        display_name="Cross-Sectional StatArb Shadow",
        risk_bucket="stat_arb",
        matched_control_id="statarb_zero_alpha_cash_control",
        matched_control_label="Matched Beta-Neutral Cash / Flat Control",
        state_source_hint="state/fund/statarb_shadow",
        registration_ref="HL_EDGE_STATARB",
        min_graduation_bars=56,
    ),
    "outcome_taker": LegacyStreamSpec(
        stream_id="outcome_taker",
        display_name="Hyperliquid Outcome Markets Taker",
        risk_bucket="outcome_markets",
        matched_control_id="outcome_fair_unhedged_control",
        matched_control_label="Matched Fair-Value Passive Control (HL_EDGE §70)",
        state_source_hint="state/outcome_taker",
        registration_ref="HL_EDGE_70",
        min_graduation_bars=56,
    ),
    "llm_desk": LegacyStreamSpec(
        stream_id="llm_desk",
        display_name="LLM Multi-Agent Desk Shadow",
        risk_bucket="advisory_llm",
        matched_control_id="llm_abstention_control",
        matched_control_label="Zero-Exposure Abstention Control (No-Trade Baseline)",
        state_source_hint="state/llm_desk",
        registration_ref="HL_EDGE_LLM_DESK",
        min_graduation_bars=56,
    ),
    "kronos_fwd": LegacyStreamSpec(
        stream_id="kronos_fwd",
        display_name="Kronos Foundation Forward Shadow",
        risk_bucket="ml_forecast",
        matched_control_id="kronos_naive_persistence_control",
        matched_control_label="Matched Naive Persistence / Flat Control",
        state_source_hint="state/kronos_fwd",
        registration_ref="HL_EDGE_KRONOS",
        min_graduation_bars=56,
    ),
    "estate_shadow": LegacyStreamSpec(
        stream_id="estate_shadow",
        display_name="Estate Multi-Rule Forward Shadow",
        risk_bucket="estate_multi_rule",
        matched_control_id="estate_equal_weight_fixed_control",
        matched_control_label="Matched Fixed Equal-Weight Estate Control",
        state_source_hint="state/fund/estate_shadow",
        registration_ref="HL_EDGE_ESTATE",
        min_graduation_bars=56,
    ),
    "macro_shadow": LegacyStreamSpec(
        stream_id="macro_shadow",
        display_name="Macro Cross-Asset Perp Shadow",
        risk_bucket="macro_cross_asset",
        matched_control_id="c33_macro_control",
        matched_control_label="C33 Fixed Macro Perp Control (Failed Backtest SR 0.62)",
        state_source_hint="state/fund/macro_shadow",
        registration_ref="C33",
        min_graduation_bars=56,
    ),
}

CANONICAL_TREND_CLONE_CLUSTER: Tuple[str, ...] = (
    "bayes_band",
    "chassis_refined_gold",
    "chassis_robot_breakout",
    "trend",
)


# ---------------------------------------------------------------------------
# Fail-Closed Safety Guards & Strict Validation Primitives
# ---------------------------------------------------------------------------
def _assert_paper_shadow_only(
    *,
    live: Any = False,
    execution_mode: str = EXECUTION_MODE,
    live_order_capable: Any = LIVE_ORDER_CAPABLE,
) -> None:
    """Hard constitutional fail-closed guard refusing any live order authority."""
    if live is not False:
        raise PermissionError(
            "FAIL_CLOSED_LIVE_BLOCKED: apex.fund.legacy_challenger_bridge operates strictly in "
            "PAPER_SHADOW_ONLY mode (live_order_capable=False); live=True is forbidden."
        )
    if live_order_capable is not False:
        raise PermissionError(
            "FAIL_CLOSED_LIVE_BLOCKED: live_order_capable must remain False in PAPER_SHADOW_ONLY mode."
        )
    if execution_mode != EXECUTION_MODE:
        raise PermissionError(
            f"FAIL_CLOSED_MODE_BLOCKED: execution_mode must be {EXECUTION_MODE!r}, got {execution_mode!r}."
        )


def _ensure_strict_int(value: Any, name: str, *, allow_zero: bool = True, allow_negative: bool = False) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an int (not bool), got {type(value).__name__}: {value!r}")
    if not allow_negative and value < 0:
        raise ValueError(f"{name} must be >= 0, got {value!r}")
    if not allow_zero and value == 0:
        raise ValueError(f"{name} must be non-zero, got {value!r}")
    return value


def _ensure_finite_float(value: Any, name: str) -> float:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{name} must be a finite real number (not bool/None), got {value!r}")
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError(f"{name} must be finite, got {value!r}")
        out = float(value)
    else:
        try:
            out = float(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{name} must be a finite real number, got {value!r}") from exc
    if not math.isfinite(out):
        raise ValueError(f"{name} must be finite (no NaN/Inf), got {value!r}")
    return 0.0 if abs(out) < 1e-18 else out


def _to_exact_decimal(value: Any, name: str) -> Decimal:
    """Parse an exact finite Decimal (rejecting bool, None, NaN, Inf)."""
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{name} must be a finite Decimal/number (not bool/None), got {value!r}")
    if isinstance(value, Decimal):
        d = value
    elif isinstance(value, int):
        d = Decimal(value)
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{name} must be finite (no NaN/Inf), got {value!r}")
        d = Decimal(str(value))
    elif isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            raise ValueError(f"{name} must be a non-empty numeric string")
        try:
            d = Decimal(stripped)
        except InvalidOperation as exc:
            raise ValueError(f"{name} is not a valid Decimal string: {value!r}") from exc
    else:
        raise ValueError(f"{name} must be a finite Decimal/number, got {type(value).__name__}: {value!r}")
    if not d.is_finite():
        raise ValueError(f"{name} must be finite (no NaN/Inf), got {value!r}")
    return DEC_ZERO if d == 0 else d


def _quantize_weight(value: Decimal) -> Decimal:
    q = value.quantize(WEIGHT_QUANT, rounding=ROUND_HALF_UP)
    return DEC_ZERO if q == 0 else q


def _clean_float(val: float, digits: Optional[int] = None) -> float:
    x = float(val)
    if not math.isfinite(x):
        raise ValueError(f"Non-finite float encountered during canonical serialization: {val!r}")
    if abs(x) < 1e-15:
        x = 0.0
    if digits is not None:
        x = round(x, digits)
        if abs(x) < 1e-15:
            x = 0.0
    return x


def to_json_safe(obj: Any) -> Any:
    """Convert objects into canonical RFC-8259 JSON-safe primitives with zero NaN/-0.0."""
    if obj is None or isinstance(obj, (bool, str, int)):
        return obj
    if isinstance(obj, Decimal):
        if not obj.is_finite():
            raise ValueError(f"Non-finite Decimal cannot be serialized: {obj!r}")
        return str(DEC_ZERO if obj == 0 else obj)
    if isinstance(obj, float):
        return _clean_float(obj)
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        return to_json_safe(obj.to_dict())
    if isinstance(obj, Mapping):
        return {str(k): to_json_safe(v) for k, v in sorted(obj.items(), key=lambda kv: str(kv[0]))}
    if isinstance(obj, (list, tuple)):
        return [to_json_safe(v) for v in obj]
    raise TypeError(f"Unsupported type for strict RFC-8259 JSON serialization: {type(obj).__name__}")


def dumps_strict_json(obj: Any) -> str:
    """Serialize canonically under strict RFC-8259 (`allow_nan=False`, sorted keys)."""
    return json.dumps(
        to_json_safe(obj),
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _sha256_canonical(domain_tag: str, payload: Any) -> str:
    raw = dumps_strict_json({"domain": domain_tag, "payload": payload}).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


# ---------------------------------------------------------------------------
# Configuration & Data Contracts
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class CloneGuardBridgeConfig:
    """Immutable configuration for C283 Clone-Guard & Legacy Challenger Bridge."""

    clone_corr_threshold: float = DEFAULT_CLONE_CORR_THRESHOLD
    min_obs: int = DEFAULT_MIN_OBS
    rolling_window: int = DEFAULT_ROLLING_WINDOW
    max_cluster_weight: Decimal = DEFAULT_MAX_CLUSTER_WEIGHT
    allocation_mode: str = "canonical_winner"
    max_data_age_ms: int = MAX_DATA_AGE_MS
    max_clock_skew_ms: int = MAX_CLOCK_SKEW_MS
    execution_mode: str = EXECUTION_MODE
    live_order_capable: bool = LIVE_ORDER_CAPABLE
    fee_schedule_verified: bool = FEE_SCHEDULE_VERIFIED
    live: bool = False

    def __post_init__(self) -> None:
        _assert_paper_shadow_only(
            live=self.live,
            execution_mode=self.execution_mode,
            live_order_capable=self.live_order_capable,
        )
        if not isinstance(self.fee_schedule_verified, bool) or self.fee_schedule_verified is not False:
            raise ValueError("fee_schedule_verified must remain False until venue fee schedules are verified")
        thr = _ensure_finite_float(self.clone_corr_threshold, "clone_corr_threshold")
        if thr <= 0.0 or thr > 1.0:
            raise ValueError(f"clone_corr_threshold must be in (0, 1], got {thr!r}")
        _ensure_strict_int(self.min_obs, "min_obs", allow_zero=False)
        if self.min_obs < 3:
            raise ValueError(f"min_obs must be >= 3 for correlation estimation, got {self.min_obs!r}")
        _ensure_strict_int(self.rolling_window, "rolling_window", allow_zero=False)
        if self.rolling_window < self.min_obs:
            raise ValueError("rolling_window must be >= min_obs")
        cap = _to_exact_decimal(self.max_cluster_weight, "max_cluster_weight")
        if cap <= DEC_ZERO or cap > DEC_ONE:
            raise ValueError(f"max_cluster_weight must be in (0, 1], got {cap!r}")
        if self.allocation_mode not in VALID_ALLOCATION_MODES:
            raise ValueError(
                f"allocation_mode must be one of {VALID_ALLOCATION_MODES}, got {self.allocation_mode!r}"
            )
        _ensure_strict_int(self.max_data_age_ms, "max_data_age_ms", allow_zero=False)
        _ensure_strict_int(self.max_clock_skew_ms, "max_clock_skew_ms", allow_zero=True)


@dataclass(frozen=True)
class ForwardObservation:
    """Single finalized causal observation from a legacy forward stream."""

    stream_id: str
    bar_open_ts_ms: int
    event_ts_ms: int
    arrival_ts_ms: int
    net_return: float
    gross_return: Optional[float] = None
    cost_return: float = 0.0
    exposure: float = 1.0
    turnover: float = 0.0
    clock_skew_ms: int = 0
    finalized: bool = False
    bar_duration_ms: Optional[int] = None

    @property
    def bar_close_ts_ms(self) -> int:
        dur = self.bar_duration_ms if self.bar_duration_ms is not None else DAY_MS
        return self.bar_open_ts_ms + dur

    def to_dict(self) -> Dict[str, Any]:
        return {
            "stream_id": self.stream_id,
            "bar_open_ts_ms": self.bar_open_ts_ms,
            "event_ts_ms": self.event_ts_ms,
            "arrival_ts_ms": self.arrival_ts_ms,
            "bar_duration_ms": self.bar_duration_ms,
            "net_return": _clean_float(self.net_return, 10),
            "gross_return": None if self.gross_return is None else _clean_float(self.gross_return, 10),
            "cost_return": _clean_float(self.cost_return, 10),
            "exposure": _clean_float(self.exposure, 8),
            "turnover": _clean_float(self.turnover, 8),
            "clock_skew_ms": self.clock_skew_ms,
            "finalized": self.finalized,
        }


@dataclass(frozen=True)
class RejectedObservation:
    """Audit record for an observation rejected BEFORE mutating causal state."""

    stream_id: str
    record_index: int
    reason_code: str
    detail: str
    raw_event_ts_ms: Optional[Any] = None
    raw_arrival_ts_ms: Optional[Any] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "stream_id": self.stream_id,
            "record_index": self.record_index,
            "reason_code": self.reason_code,
            "detail": self.detail,
            "raw_event_ts_ms": (
                self.raw_event_ts_ms
                if isinstance(self.raw_event_ts_ms, (int, str, bool)) or self.raw_event_ts_ms is None
                else repr(self.raw_event_ts_ms)
            ),
            "raw_arrival_ts_ms": (
                self.raw_arrival_ts_ms
                if isinstance(self.raw_arrival_ts_ms, (int, str, bool)) or self.raw_arrival_ts_ms is None
                else repr(self.raw_arrival_ts_ms)
            ),
        }


@dataclass(frozen=True)
class NormalizedForwardStream:
    """Immutable, causally validated, SHA-256 versioned legacy forward stream."""

    stream_id: str
    decision_ts_ms: int
    matched_control_id: str
    provenance_tier: str
    observations: Tuple[ForwardObservation, ...]
    rejected_records: Tuple[RejectedObservation, ...]
    latest_event_ts_ms: Optional[int]
    latest_arrival_ts_ms: Optional[int]
    data_age_ms: Optional[int]
    is_stale: bool
    freshness_status: str
    evidence_version: str
    execution_mode: str = EXECUTION_MODE
    live_order_capable: bool = LIVE_ORDER_CAPABLE
    advisory_only: bool = ADVISORY_ONLY
    fee_schedule_verified: bool = FEE_SCHEDULE_VERIFIED
    arrival_age_ms: Optional[int] = None
    data_age_h: Optional[float] = None
    arrival_age_h: Optional[float] = None
    latest_bar_close_ts_ms: Optional[int] = None
    bar_close_age_ms: Optional[int] = None
    event_age_ms: Optional[int] = None
    bar_close_age_h: Optional[float] = None
    event_age_h: Optional[float] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "stream_id": self.stream_id,
            "decision_ts_ms": self.decision_ts_ms,
            "matched_control_id": self.matched_control_id,
            "provenance_tier": self.provenance_tier,
            "accepted_count": len(self.observations),
            "rejected_count": len(self.rejected_records),
            "observations": [obs.to_dict() for obs in self.observations],
            "rejected_records": [rej.to_dict() for rej in self.rejected_records],
            "latest_bar_close_ts_ms": self.latest_bar_close_ts_ms,
            "latest_event_ts_ms": self.latest_event_ts_ms,
            "latest_arrival_ts_ms": self.latest_arrival_ts_ms,
            "data_age_ms": self.data_age_ms,
            "bar_close_age_ms": self.bar_close_age_ms,
            "event_age_ms": self.event_age_ms,
            "arrival_age_ms": self.arrival_age_ms,
            "data_age_h": None if self.data_age_h is None else _clean_float(self.data_age_h, 6),
            "bar_close_age_h": None if self.bar_close_age_h is None else _clean_float(self.bar_close_age_h, 6),
            "event_age_h": None if self.event_age_h is None else _clean_float(self.event_age_h, 6),
            "arrival_age_h": None if self.arrival_age_h is None else _clean_float(self.arrival_age_h, 6),
            "is_stale": self.is_stale,
            "freshness_status": self.freshness_status,
            "evidence_version": self.evidence_version,
            "execution_mode": self.execution_mode,
            "live_order_capable": self.live_order_capable,
            "advisory_only": self.advisory_only,
            "fee_schedule_verified": self.fee_schedule_verified,
        }


@dataclass(frozen=True)
class CloneCluster:
    """Single connected component from C283 single-linkage causal clustering."""

    cluster_id: str
    members: Tuple[str, ...]
    is_clone_cluster: bool
    canonical_representative: str
    min_pair_corr: float
    mean_pair_corr: float
    max_pair_corr: float
    canonical_causal_sharpe: float
    canonical_causal_max_dd: float

    def to_dict(self) -> Dict[str, Any]:
        return {
            "cluster_id": self.cluster_id,
            "members": list(self.members),
            "member_count": len(self.members),
            "is_clone_cluster": self.is_clone_cluster,
            "canonical_representative": self.canonical_representative,
            "min_pair_corr": _clean_float(self.min_pair_corr, 6),
            "mean_pair_corr": _clean_float(self.mean_pair_corr, 6),
            "max_pair_corr": _clean_float(self.max_pair_corr, 6),
            "canonical_causal_sharpe": _clean_float(self.canonical_causal_sharpe, 6),
            "canonical_causal_max_dd": _clean_float(self.canonical_causal_max_dd, 6),
        }


@dataclass(frozen=True)
class CloneClusterDetectionResult:
    """Full causal output from `detect_clone_clusters_causal`."""

    decision_ts_ms: int
    clone_corr_threshold: float
    min_obs: int
    rolling_window: int
    sleeve_ids: Tuple[str, ...]
    active_sleeve_ids: Tuple[str, ...]
    insufficient_history_sleeves: Tuple[str, ...]
    stale_sleeves: Tuple[str, ...]
    rejected_records: Tuple[RejectedObservation, ...]
    correlation_matrix: Dict[str, Dict[str, Optional[float]]]
    covariance_matrix: Tuple[Tuple[float, ...], ...]
    clusters: Tuple[CloneCluster, ...]
    clone_clusters: Tuple[CloneCluster, ...]
    sleeve_to_cluster_id: Dict[str, str]
    sleeve_causal_stats: Dict[str, Dict[str, float]]
    state_sha256: str
    execution_mode: str = EXECUTION_MODE
    live_order_capable: bool = LIVE_ORDER_CAPABLE
    advisory_only: bool = ADVISORY_ONLY
    fee_schedule_verified: bool = FEE_SCHEDULE_VERIFIED

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "decision_ts_ms": self.decision_ts_ms,
            "clone_corr_threshold": _clean_float(self.clone_corr_threshold, 6),
            "min_obs": self.min_obs,
            "rolling_window": self.rolling_window,
            "sleeve_ids": list(self.sleeve_ids),
            "active_sleeve_ids": list(self.active_sleeve_ids),
            "insufficient_history_sleeves": list(self.insufficient_history_sleeves),
            "stale_sleeves": list(self.stale_sleeves),
            "rejected_count": len(self.rejected_records),
            "rejected_records": [r.to_dict() for r in self.rejected_records],
            "correlation_matrix": {
                a: {b: (None if v is None else _clean_float(v, 6)) for b, v in row.items()}
                for a, row in sorted(self.correlation_matrix.items())
            },
            "covariance_matrix": [[_clean_float(x, 10) for x in row] for row in self.covariance_matrix],
            "clusters": [c.to_dict() for c in self.clusters],
            "clone_clusters": [c.to_dict() for c in self.clone_clusters],
            "clone_cluster_count": len(self.clone_clusters),
            "sleeve_to_cluster_id": dict(sorted(self.sleeve_to_cluster_id.items())),
            "sleeve_causal_stats": {
                k: {mk: _clean_float(mv, 6) for mk, mv in sorted(v.items())}
                for k, v in sorted(self.sleeve_causal_stats.items())
            },
            "state_sha256": self.state_sha256,
            "execution_mode": self.execution_mode,
            "live_order_capable": self.live_order_capable,
            "advisory_only": self.advisory_only,
            "fee_schedule_verified": self.fee_schedule_verified,
        }


@dataclass(frozen=True)
class ClusterCapAudit:
    """Exact Decimal cap-enforcement audit record for a single risk cluster."""

    cluster_id: str
    members: Tuple[str, ...]
    canonical_representative: str
    allocation_mode: str
    max_cluster_weight: Decimal
    raw_cluster_gross: Decimal
    guarded_cluster_gross: Decimal
    reduction_amount: Decimal
    cap_triggered: bool

    def to_dict(self) -> Dict[str, Any]:
        return {
            "cluster_id": self.cluster_id,
            "members": list(self.members),
            "canonical_representative": self.canonical_representative,
            "allocation_mode": self.allocation_mode,
            "max_cluster_weight": str(self.max_cluster_weight),
            "raw_cluster_gross": str(self.raw_cluster_gross),
            "guarded_cluster_gross": str(self.guarded_cluster_gross),
            "reduction_amount": str(self.reduction_amount),
            "cap_triggered": self.cap_triggered,
        }


@dataclass(frozen=True)
class CloneGuardAllocationResult:
    """Exact Decimal post-clone-guard allocation & ENB comparison output."""

    allocation_mode: str
    max_cluster_weight: Decimal
    raw_weights: Dict[str, Decimal]
    guarded_weights: Dict[str, Decimal]
    raw_total_gross: Decimal
    guarded_total_gross: Decimal
    cluster_audits: Tuple[ClusterCapAudit, ...]
    quarantined_stale_sleeves: Tuple[str, ...]
    raw_naive_enb: Optional[float]
    true_enb: Optional[float]
    enb_gain: Optional[float]
    hidden_duplication_detected: bool
    allocation_sha256: str
    execution_mode: str = EXECUTION_MODE
    live_order_capable: bool = LIVE_ORDER_CAPABLE
    advisory_only: bool = ADVISORY_ONLY
    fee_schedule_verified: bool = FEE_SCHEDULE_VERIFIED

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "allocation_mode": self.allocation_mode,
            "max_cluster_weight": str(self.max_cluster_weight),
            "raw_weights": {k: str(v) for k, v in sorted(self.raw_weights.items())},
            "guarded_weights": {k: str(v) for k, v in sorted(self.guarded_weights.items())},
            "raw_weights_float": {k: _clean_float(float(v), 6) for k, v in sorted(self.raw_weights.items())},
            "guarded_weights_float": {
                k: _clean_float(float(v), 6) for k, v in sorted(self.guarded_weights.items())
            },
            "raw_total_gross": str(self.raw_total_gross),
            "guarded_total_gross": str(self.guarded_total_gross),
            "cluster_audits": [a.to_dict() for a in self.cluster_audits],
            "quarantined_stale_sleeves": list(self.quarantined_stale_sleeves),
            "raw_naive_enb": None if self.raw_naive_enb is None else _clean_float(self.raw_naive_enb, 6),
            "true_enb": None if self.true_enb is None else _clean_float(self.true_enb, 6),
            "enb_gain": None if self.enb_gain is None else _clean_float(self.enb_gain, 6),
            "hidden_duplication_detected": self.hidden_duplication_detected,
            "allocation_sha256": self.allocation_sha256,
            "execution_mode": self.execution_mode,
            "live_order_capable": self.live_order_capable,
            "advisory_only": self.advisory_only,
            "fee_schedule_verified": self.fee_schedule_verified,
        }


@dataclass(frozen=True)
class ChallengerEvaluationResult:
    """Paired matched-exposure challenger vs control advisory evaluation."""

    challenger_id: str
    control_id: str
    decision_ts_ms: int
    overlap_bars: int
    min_graduation_bars: int
    exposure_match_scale: float
    challenger_mean_exposure: float
    control_mean_exposure: float
    challenger_net_sharpe: float
    matched_exposure_challenger_net_sharpe: float
    control_net_sharpe: float
    net_sharpe_delta: float
    challenger_max_dd: float
    matched_exposure_challenger_max_dd: float
    control_max_dd: float
    max_dd_delta: float
    challenger_total_return: float
    matched_exposure_challenger_total_return: float
    control_total_return: float
    return_delta: float
    overlap_correlation: float
    correlation_defined: bool
    challenger_mean_turnover: float
    control_mean_turnover: float
    turnover_delta: float
    excess_return_t_stat: float
    double_cost_challenger_total_return: float
    c283_drawdown_rule_passed: bool
    verdict: str
    graduation_ready: bool
    challenger_evidence_version: str
    control_evidence_version: str
    evidence_version: str
    provenance_tier: str
    advisory_note: str
    execution_mode: str = EXECUTION_MODE
    live_order_capable: bool = LIVE_ORDER_CAPABLE
    advisory_only: bool = ADVISORY_ONLY
    fee_schedule_verified: bool = FEE_SCHEDULE_VERIFIED
    expected_control_id: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "challenger_id": self.challenger_id,
            "control_id": self.control_id,
            "expected_control_id": self.expected_control_id,
            "decision_ts_ms": self.decision_ts_ms,
            "overlap_bars": self.overlap_bars,
            "min_graduation_bars": self.min_graduation_bars,
            "exposure_match_scale": _clean_float(self.exposure_match_scale, 6),
            "challenger_mean_exposure": _clean_float(self.challenger_mean_exposure, 6),
            "control_mean_exposure": _clean_float(self.control_mean_exposure, 6),
            "challenger_net_sharpe": _clean_float(self.challenger_net_sharpe, 6),
            "matched_exposure_challenger_net_sharpe": _clean_float(
                self.matched_exposure_challenger_net_sharpe, 6
            ),
            "control_net_sharpe": _clean_float(self.control_net_sharpe, 6),
            "net_sharpe_delta": _clean_float(self.net_sharpe_delta, 6),
            "challenger_max_dd": _clean_float(self.challenger_max_dd, 6),
            "matched_exposure_challenger_max_dd": _clean_float(
                self.matched_exposure_challenger_max_dd, 6
            ),
            "control_max_dd": _clean_float(self.control_max_dd, 6),
            "max_dd_delta": _clean_float(self.max_dd_delta, 6),
            "challenger_total_return": _clean_float(self.challenger_total_return, 6),
            "matched_exposure_challenger_total_return": _clean_float(
                self.matched_exposure_challenger_total_return, 6
            ),
            "control_total_return": _clean_float(self.control_total_return, 6),
            "return_delta": _clean_float(self.return_delta, 6),
            "overlap_correlation": _clean_float(self.overlap_correlation, 6),
            "correlation_defined": self.correlation_defined,
            "challenger_mean_turnover": _clean_float(self.challenger_mean_turnover, 6),
            "control_mean_turnover": _clean_float(self.control_mean_turnover, 6),
            "turnover_delta": _clean_float(self.turnover_delta, 6),
            "excess_return_t_stat": _clean_float(self.excess_return_t_stat, 6),
            "double_cost_challenger_total_return": _clean_float(
                self.double_cost_challenger_total_return, 6
            ),
            "c283_drawdown_rule_passed": self.c283_drawdown_rule_passed,
            "verdict": self.verdict,
            "graduation_ready": self.graduation_ready,
            "challenger_evidence_version": self.challenger_evidence_version,
            "control_evidence_version": self.control_evidence_version,
            "evidence_version": self.evidence_version,
            "provenance_tier": self.provenance_tier,
            "advisory_note": self.advisory_note,
            "execution_mode": self.execution_mode,
            "live_order_capable": self.live_order_capable,
            "advisory_only": self.advisory_only,
            "fee_schedule_verified": self.fee_schedule_verified,
        }


@dataclass(frozen=True)
class LookaheadShufflingProofResult:
    """Bit-for-bit prefix invariance & shuffled-label null control proof output."""

    passed: bool
    cutoff_ts_ms: int
    checked_prefix_points: int
    mismatches: int
    baseline_prefix_sha256: str
    permuted_future_prefix_sha256: str
    adversarial_future_prefix_sha256: str
    shuffled_null_passed: bool
    shuffled_null_max_clone_corr: float
    shuffled_null_clone_cluster_count: int
    execution_mode: str = EXECUTION_MODE
    live_order_capable: bool = LIVE_ORDER_CAPABLE

    def to_dict(self) -> Dict[str, Any]:
        return {
            "passed": self.passed,
            "cutoff_ts_ms": self.cutoff_ts_ms,
            "checked_prefix_points": self.checked_prefix_points,
            "mismatches": self.mismatches,
            "baseline_prefix_sha256": self.baseline_prefix_sha256,
            "permuted_future_prefix_sha256": self.permuted_future_prefix_sha256,
            "adversarial_future_prefix_sha256": self.adversarial_future_prefix_sha256,
            "shuffled_null_passed": self.shuffled_null_passed,
            "shuffled_null_max_clone_corr": _clean_float(self.shuffled_null_max_clone_corr, 6),
            "shuffled_null_clone_cluster_count": self.shuffled_null_clone_cluster_count,
            "execution_mode": self.execution_mode,
            "live_order_capable": self.live_order_capable,
        }


# ---------------------------------------------------------------------------
# Pure-Stdlib Statistics, Jacobi Eigendecomposition & Meucci ENB
# ---------------------------------------------------------------------------
def _sample_pearson_corr(xs: Sequence[float], ys: Sequence[float]) -> Optional[float]:
    n = len(xs)
    if n < 2 or n != len(ys):
        return None
    mx = sum(xs) / n
    my = sum(ys) / n
    sxx = 0.0
    syy = 0.0
    sxy = 0.0
    for x, y in zip(xs, ys):
        dx = x - mx
        dy = y - my
        sxx += dx * dx
        syy += dy * dy
        sxy += dx * dy
    if sxx <= 1e-24 or syy <= 1e-24:
        return None
    rho = sxy / math.sqrt(sxx * syy)
    if not math.isfinite(rho):
        return None
    return max(-1.0, min(1.0, rho))


def _sample_covariance_pair(xs: Sequence[float], ys: Sequence[float]) -> float:
    n = len(xs)
    if n < 2 or n != len(ys):
        return 0.0
    mx = sum(xs) / n
    my = sum(ys) / n
    cov = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / (n - 1)
    return 0.0 if abs(cov) < 1e-18 else cov


def _series_return_stats(returns: Sequence[float]) -> Dict[str, float]:
    """Compute causal net Sharpe, max drawdown, annualized vol, and total return."""
    n = len(returns)
    if n == 0:
        return {
            "n_obs": 0.0,
            "mean_return": 0.0,
            "total_return": 0.0,
            "ann_vol": 0.0,
            "net_sharpe": 0.0,
            "max_dd": 0.0,
        }
    eq = 1.0
    peak = 1.0
    max_dd = 0.0
    for r in returns:
        eq *= max(1e-9, 1.0 + r)
        if eq > peak:
            peak = eq
        dd = 1.0 - (eq / peak)
        if dd > max_dd:
            max_dd = dd
    total_ret = eq - 1.0
    mu = sum(returns) / n
    if n < 2:
        return {
            "n_obs": float(n),
            "mean_return": _clean_float(mu),
            "total_return": _clean_float(total_ret),
            "ann_vol": 0.0,
            "net_sharpe": 0.0,
            "max_dd": _clean_float(max_dd),
        }
    var = sum((r - mu) ** 2 for r in returns) / (n - 1)
    sd = math.sqrt(max(0.0, var))
    ann_vol = sd * math.sqrt(ANNUALIZATION_DAYS)
    sharpe = (mu / sd) * math.sqrt(ANNUALIZATION_DAYS) if sd > 1e-12 else 0.0
    return {
        "n_obs": float(n),
        "mean_return": _clean_float(mu),
        "total_return": _clean_float(total_ret),
        "ann_vol": _clean_float(ann_vol),
        "net_sharpe": _clean_float(sharpe),
        "max_dd": _clean_float(max_dd),
    }


def jacobi_eigendecomposition(
    sym_matrix: Sequence[Sequence[float]],
    max_rotations: Optional[int] = None,
    tol: float = 1e-13,
) -> Tuple[List[float], List[List[float]]]:
    """Deterministic pure-stdlib Jacobi eigendecomposition for real symmetric matrices.

    Returns `(eigenvalues_desc, eigenvectors_cols)` where `eigenvectors_cols[k]`
    is the unit eigenvector corresponding to `eigenvalues_desc[k]`.
    """
    n = len(sym_matrix)
    if n == 0:
        return [], []
    if n == 1:
        val = max(0.0, _ensure_finite_float(sym_matrix[0][0], "sym_matrix[0][0]"))
        return [val], [[1.0]]

    a = [
        [_ensure_finite_float(sym_matrix[i][j], f"sym_matrix[{i}][{j}]") for j in range(n)]
        for i in range(n)
    ]
    # Symmetrize exact average for numerical hygiene
    for i in range(n):
        for j in range(i + 1, n):
            avg = 0.5 * (a[i][j] + a[j][i])
            a[i][j] = avg
            a[j][i] = avg

    v = [[1.0 if i == j else 0.0 for j in range(n)] for i in range(n)]
    rot_budget = max_rotations if max_rotations is not None else max(250, 12 * n * n)

    for _ in range(rot_budget):
        p, q = 0, 1
        max_off = -1.0
        for i in range(n):
            for j in range(i + 1, n):
                val = abs(a[i][j])
                if val > max_off:
                    max_off = val
                    p, q = i, j
        if max_off <= tol:
            break

        app = a[p][p]
        aqq = a[q][q]
        apq = a[p][q]
        if abs(apq) <= tol:
            break
        tau = (aqq - app) / (2.0 * apq)
        if tau >= 0.0:
            t = 1.0 / (tau + math.sqrt(1.0 + tau * tau))
        else:
            t = -1.0 / (-tau + math.sqrt(1.0 + tau * tau))
        c = 1.0 / math.sqrt(1.0 + t * t)
        s = t * c

        a[p][p] = app - t * apq
        a[q][q] = aqq + t * apq
        a[p][q] = 0.0
        a[q][p] = 0.0
        for k in range(n):
            if k != p and k != q:
                akp = a[k][p]
                akq = a[k][q]
                a[k][p] = c * akp - s * akq
                a[p][k] = a[k][p]
                a[k][q] = s * akp + c * akq
                a[q][k] = a[k][q]

        for k in range(n):
            vkp = v[k][p]
            vkq = v[k][q]
            v[k][p] = c * vkp - s * vkq
            v[k][q] = s * vkp + c * vkq

    pairs: List[Tuple[float, List[float]]] = []
    for k in range(n):
        lam = max(0.0, a[k][k])
        col = [v[i][k] for i in range(n)]
        # Canonicalize eigenvector sign deterministically (first max-abs entry positive)
        pivot_idx = max(range(n), key=lambda idx: abs(col[idx]))
        if col[pivot_idx] < 0.0:
            col = [-x for x in col]
        pairs.append((lam, col))
    pairs.sort(key=lambda item: item[0], reverse=True)
    return [p[0] for p in pairs], [p[1] for p in pairs]


def compute_meucci_enb(
    weights: Sequence[Union[float, Decimal]],
    cov_matrix: Sequence[Sequence[float]],
) -> float:
    """Compute Continuous Principal-Factor Effective Number of Bets (ENB) in [1.0, K_active].

    Uses deterministic Jacobi eigendecomposition of the weighted-sleeve P&L
    covariance matrix `M = diag(w) @ Sigma @ diag(w)` (matching APEX Wave 11
    `apex/fund/benchmark_certifier.py`), avoiding degenerate-eigenvector
    discontinuities on near-isotropic orthogonal sleeves while preserving exact
    weight-concentration and clone-correlation rank sensitivity.
    """
    n = len(weights)
    if n == 0 or len(cov_matrix) != n:
        return 0.0
    w_all = [_ensure_finite_float(w, f"weights[{i}]") for i, w in enumerate(weights)]
    active_idx = [i for i in range(n) if abs(w_all[i]) > 1e-12]
    k_active = len(active_idx)
    if k_active == 0:
        return 0.0
    if k_active == 1:
        return 1.0

    weighted_cov = [
        [
            w_all[i] * w_all[j] * _ensure_finite_float(cov_matrix[i][j], f"cov_matrix[{i}][{j}]")
            for j in active_idx
        ]
        for i in active_idx
    ]
    eigvals, _ = jacobi_eigendecomposition(weighted_cov)
    pos_eigs = [max(0.0, lam) for lam in eigvals]
    total_var = math.fsum(pos_eigs)
    if total_var <= 1e-24:
        return 1.0

    entropy = 0.0
    for lam in pos_eigs:
        p = lam / total_var
        if p > 1e-15:
            entropy -= p * math.log(p)
    enb = math.exp(entropy)
    return _clean_float(max(1.0, min(float(k_active), enb)), 6)


# ---------------------------------------------------------------------------
# Immutable Pre-State-Mutation Observation Validator & Stream Normalizer
# ---------------------------------------------------------------------------
def _validate_candidate_observation(
    stream_id: str,
    record: Any,
    record_index: int,
    *,
    decision_ts_ms: int,
    max_clock_skew_ms: int,
    seen_event_ts: set[int],
    seen_open_ts: set[int],
    last_event_ts: Optional[int],
    require_monotonic: bool,
    bar_duration_ms: Optional[int] = None,
) -> Tuple[Optional[ForwardObservation], Optional[RejectedObservation]]:
    """Validate one observation BEFORE mutating any causal state."""
    if isinstance(record, ForwardObservation):
        raw_map: Mapping[str, Any] = {
            "stream_id": record.stream_id,
            "bar_open_ts_ms": record.bar_open_ts_ms,
            "event_ts_ms": record.event_ts_ms,
            "arrival_ts_ms": record.arrival_ts_ms,
            "bar_duration_ms": record.bar_duration_ms,
            "net_return": record.net_return,
            "gross_return": record.gross_return,
            "cost_return": record.cost_return,
            "exposure": record.exposure,
            "turnover": record.turnover,
            "clock_skew_ms": record.clock_skew_ms,
            "finalized": record.finalized,
        }
    elif isinstance(record, Mapping):
        raw_map = record
    else:
        return None, RejectedObservation(
            stream_id=stream_id,
            record_index=record_index,
            reason_code="INVALID_RECORD_TYPE",
            detail=f"Expected ForwardObservation or Mapping, got {type(record).__name__}",
        )

    raw_event_ts = raw_map.get("event_ts_ms")
    raw_arrival_ts = raw_map.get("arrival_ts_ms")
    raw_open_ts = raw_map.get("bar_open_ts_ms")

    # 0. Explicit per-record stream_id identity guard (never relabel another stream's records!)
    if "stream_id" in raw_map and raw_map["stream_id"] is not None:
        raw_sid = raw_map["stream_id"]
        if not isinstance(raw_sid, str) or not raw_sid.strip() or raw_sid.strip() != stream_id:
            return None, RejectedObservation(
                stream_id=stream_id,
                record_index=record_index,
                reason_code="STREAM_IDENTITY_MISMATCH",
                detail=(
                    f"Record stream_id {raw_sid!r} disagrees with enclosing "
                    f"stream_id {stream_id!r}; relabelling is forbidden"
                ),
                raw_event_ts_ms=raw_event_ts,
                raw_arrival_ts_ms=raw_arrival_ts,
            )

    # 1. Explicit finalized bar gate (missing or non-True finalized NEVER enters causal state)
    finalized = raw_map.get("finalized")
    if not isinstance(finalized, bool) or finalized is not True:
        return None, RejectedObservation(
            stream_id=stream_id,
            record_index=record_index,
            reason_code="PROVISIONAL_UNCLOSED_BAR",
            detail="Explicit finalized=True is required; provisional or unlabelled bars are rejected",
            raw_event_ts_ms=raw_event_ts,
            raw_arrival_ts_ms=raw_arrival_ts,
        )

    # 2. Strict timestamp & cadence duration validation (reject missing, bool, non-int, negative)
    if (
        raw_event_ts is None
        or raw_arrival_ts is None
        or raw_open_ts is None
        or isinstance(raw_open_ts, bool)
        or isinstance(raw_event_ts, bool)
        or isinstance(raw_arrival_ts, bool)
        or not isinstance(raw_open_ts, int)
        or not isinstance(raw_event_ts, int)
        or not isinstance(raw_arrival_ts, int)
        or raw_open_ts < 0
        or raw_event_ts < 0
        or raw_arrival_ts < 0
    ):
        return None, RejectedObservation(
            stream_id=stream_id,
            record_index=record_index,
            reason_code="INVALID_TIMESTAMP",
            detail="bar_open_ts_ms, event_ts_ms, arrival_ts_ms must be non-negative int epoch ms",
            raw_event_ts_ms=raw_event_ts,
            raw_arrival_ts_ms=raw_arrival_ts,
        )

    raw_bar_dur = raw_map.get("bar_duration_ms")
    if raw_bar_dur is not None:
        if isinstance(raw_bar_dur, bool) or not isinstance(raw_bar_dur, int) or raw_bar_dur <= 0:
            return None, RejectedObservation(
                stream_id=stream_id,
                record_index=record_index,
                reason_code="INVALID_BAR_DURATION",
                detail=f"bar_duration_ms must be a positive int (not bool), got {raw_bar_dur!r}",
                raw_event_ts_ms=raw_event_ts,
                raw_arrival_ts_ms=raw_arrival_ts,
            )
        if bar_duration_ms is not None and raw_bar_dur < bar_duration_ms:
            return None, RejectedObservation(
                stream_id=stream_id,
                record_index=record_index,
                reason_code="PROVISIONAL_UNCLOSED_BAR",
                detail=(
                    f"Record bar_duration_ms ({raw_bar_dur}) is shorter than declared "
                    f"cadence bar_duration_ms ({bar_duration_ms})"
                ),
                raw_event_ts_ms=raw_event_ts,
                raw_arrival_ts_ms=raw_arrival_ts,
            )
        eff_bar_dur = raw_bar_dur
    else:
        eff_bar_dur = bar_duration_ms if bar_duration_ms is not None else DAY_MS

    # 3. Causal clock ordering (open <= event <= arrival) and declared cadence close boundary
    if raw_event_ts < raw_open_ts or raw_arrival_ts < raw_event_ts:
        return None, RejectedObservation(
            stream_id=stream_id,
            record_index=record_index,
            reason_code="CAUSAL_CLOCK_VIOLATION",
            detail=(
                f"Clock invariant bar_open_ts_ms ({raw_open_ts}) <= event_ts_ms ({raw_event_ts}) "
                f"<= arrival_ts_ms ({raw_arrival_ts}) violated"
            ),
            raw_event_ts_ms=raw_event_ts,
            raw_arrival_ts_ms=raw_arrival_ts,
        )
    if raw_event_ts < raw_open_ts + eff_bar_dur:
        return None, RejectedObservation(
            stream_id=stream_id,
            record_index=record_index,
            reason_code="PROVISIONAL_UNCLOSED_BAR",
            detail=(
                f"Bar close boundary violated: event_ts_ms ({raw_event_ts}) < "
                f"bar_open_ts_ms ({raw_open_ts}) + bar_duration_ms ({eff_bar_dur})"
            ),
            raw_event_ts_ms=raw_event_ts,
            raw_arrival_ts_ms=raw_arrival_ts,
        )

    # 4. Clock skew validation
    raw_skew = raw_map.get("clock_skew_ms", 0)
    if isinstance(raw_skew, bool) or not isinstance(raw_skew, int):
        return None, RejectedObservation(
            stream_id=stream_id,
            record_index=record_index,
            reason_code="INVALID_CLOCK_SKEW",
            detail=f"clock_skew_ms must be int (not bool), got {raw_skew!r}",
            raw_event_ts_ms=raw_event_ts,
            raw_arrival_ts_ms=raw_arrival_ts,
        )
    if abs(raw_skew) > max_clock_skew_ms:
        return None, RejectedObservation(
            stream_id=stream_id,
            record_index=record_index,
            reason_code="CLOCK_SKEW_EXCEEDED",
            detail=f"|clock_skew_ms|={abs(raw_skew)} exceeds max_clock_skew_ms={max_clock_skew_ms}",
            raw_event_ts_ms=raw_event_ts,
            raw_arrival_ts_ms=raw_arrival_ts,
        )

    # 5. Unarrived / lookahead gate (checked BEFORE monotonicity so future rows never touch state)
    if raw_arrival_ts > decision_ts_ms or raw_event_ts > decision_ts_ms:
        return None, RejectedObservation(
            stream_id=stream_id,
            record_index=record_index,
            reason_code="UNARRIVED_FUTURE_OBSERVATION",
            detail=(
                f"Observation arrival_ts_ms={raw_arrival_ts} / event_ts_ms={raw_event_ts} "
                f"exceeds decision_ts_ms={decision_ts_ms}"
            ),
            raw_event_ts_ms=raw_event_ts,
            raw_arrival_ts_ms=raw_arrival_ts,
        )

    # 6. Duplicate timestamp gate (checked BEFORE state mutation)
    if raw_event_ts in seen_event_ts or raw_open_ts in seen_open_ts:
        return None, RejectedObservation(
            stream_id=stream_id,
            record_index=record_index,
            reason_code="DUPLICATE_TIMESTAMP",
            detail=f"Duplicate timestamp event_ts_ms={raw_event_ts} / bar_open_ts_ms={raw_open_ts}",
            raw_event_ts_ms=raw_event_ts,
            raw_arrival_ts_ms=raw_arrival_ts,
        )

    # 7. Monotonicity gate
    if require_monotonic and last_event_ts is not None and raw_event_ts < last_event_ts:
        return None, RejectedObservation(
            stream_id=stream_id,
            record_index=record_index,
            reason_code="NON_MONOTONIC_TIMESTAMP",
            detail=f"event_ts_ms={raw_event_ts} precedes last accepted event_ts_ms={last_event_ts}",
            raw_event_ts_ms=raw_event_ts,
            raw_arrival_ts_ms=raw_arrival_ts,
        )

    # 8. Strict numeric validation (reject NaN, +/-Inf, bool, None)
    try:
        net_ret = _ensure_finite_float(raw_map.get("net_return"), "net_return")
        raw_gross = raw_map.get("gross_return")
        gross_ret = None if raw_gross is None else _ensure_finite_float(raw_gross, "gross_return")
        cost_ret = _ensure_finite_float(raw_map.get("cost_return", 0.0), "cost_return")
        exposure = _ensure_finite_float(raw_map.get("exposure", 1.0), "exposure")
        turnover = _ensure_finite_float(raw_map.get("turnover", 0.0), "turnover")
    except ValueError as exc:
        return None, RejectedObservation(
            stream_id=stream_id,
            record_index=record_index,
            reason_code="NON_FINITE_OR_BOOL_VALUE",
            detail=str(exc),
            raw_event_ts_ms=raw_event_ts,
            raw_arrival_ts_ms=raw_arrival_ts,
        )

    # 9. Execution cost & exposure sanity (reject negative costs / mid-fill fabrication)
    if cost_ret < 0.0 or exposure < 0.0 or turnover < 0.0:
        return None, RejectedObservation(
            stream_id=stream_id,
            record_index=record_index,
            reason_code="INVALID_EXECUTION_COST",
            detail=f"cost_return ({cost_ret}), exposure ({exposure}), turnover ({turnover}) must be >= 0",
            raw_event_ts_ms=raw_event_ts,
            raw_arrival_ts_ms=raw_arrival_ts,
        )
    if gross_ret is not None and net_ret > gross_ret + 1e-12:
        return None, RejectedObservation(
            stream_id=stream_id,
            record_index=record_index,
            reason_code="INVALID_EXECUTION_COST",
            detail=f"net_return ({net_ret}) exceeds gross_return ({gross_ret}); negative execution friction rejected",
            raw_event_ts_ms=raw_event_ts,
            raw_arrival_ts_ms=raw_arrival_ts,
        )

    return (
        ForwardObservation(
            stream_id=stream_id,
            bar_open_ts_ms=raw_open_ts,
            event_ts_ms=raw_event_ts,
            arrival_ts_ms=raw_arrival_ts,
            net_return=net_ret,
            gross_return=gross_ret,
            cost_return=cost_ret,
            exposure=exposure,
            turnover=turnover,
            clock_skew_ms=raw_skew,
            finalized=True,
            bar_duration_ms=eff_bar_dur,
        ),
        None,
    )


def _compute_stream_evidence_version(
    stream_id: str,
    matched_control_id: str,
    observations: Sequence[ForwardObservation],
) -> str:
    """Compute immutable 64-hex SHA-256 content fingerprint of a normalized forward stream."""
    return _sha256_canonical(
        EVIDENCE_DOMAIN_TAG,
        {
            "kind": "normalized_legacy_forward_stream",
            "stream_id": stream_id,
            "matched_control_id": matched_control_id,
            "observations": [obs.to_dict() for obs in observations],
        },
    )


def verify_stream_evidence_version(stream: NormalizedForwardStream) -> bool:
    """Verify that a NormalizedForwardStream's SHA-256 evidence_version matches its content."""
    expected = _compute_stream_evidence_version(
        stream.stream_id,
        stream.matched_control_id,
        stream.observations,
    )
    return expected == stream.evidence_version


def normalize_legacy_forward_stream(
    stream_id: str,
    records: Sequence[Union[ForwardObservation, Mapping[str, Any]]],
    *,
    decision_ts_ms: int,
    matched_control_id: Optional[str] = None,
    max_data_age_ms: Optional[int] = MAX_DATA_AGE_MS,
    max_clock_skew_ms: int = MAX_CLOCK_SKEW_MS,
    require_monotonic: bool = True,
    bar_duration_ms: Optional[int] = None,
    provenance_tier: str = FORWARD_PROVENANCE_TIER,
    live: bool = False,
) -> NormalizedForwardStream:
    """Normalize and causally seal a finalized legacy PC forward stream.

    Enforces explicit `finalized=True`, declared cadence close boundary
    (`bar_open_ts_ms + bar_duration_ms <= event_ts_ms <= decision_ts_ms`),
    causal availability (`arrival_ts_ms <= decision_ts_ms`), bar-close data
    freshness (`decision_ts_ms - latest_event_ts_ms <= max_data_age_ms`,
    48h default) SEPARATELY from receipt age (`arrival_age_h`), monotonicity,
    duplicate rejection, NaN/Inf/bool rejection BEFORE state mutation, and
    computes an immutable SHA-256 `evidence_version`.
    """
    _assert_paper_shadow_only(live=live)
    if not isinstance(stream_id, str) or not stream_id.strip():
        raise ValueError("stream_id must be a non-empty string")
    sid = stream_id.strip()
    _ensure_strict_int(decision_ts_ms, "decision_ts_ms", allow_zero=False)
    _ensure_strict_int(max_clock_skew_ms, "max_clock_skew_ms", allow_zero=True)
    if max_data_age_ms is not None:
        _ensure_strict_int(max_data_age_ms, "max_data_age_ms", allow_zero=False)
    if bar_duration_ms is not None:
        _ensure_strict_int(bar_duration_ms, "bar_duration_ms", allow_zero=False)

    spec = CANONICAL_LEGACY_STREAMS.get(sid)
    ctrl_id = (
        matched_control_id
        if matched_control_id is not None
        else (spec.matched_control_id if spec is not None else f"{sid}_matched_control")
    )

    accepted: List[ForwardObservation] = []
    rejected: List[RejectedObservation] = []
    seen_event_ts: set[int] = set()
    seen_open_ts: set[int] = set()
    last_event_ts: Optional[int] = None

    for idx, rec in enumerate(records):
        obs, rej = _validate_candidate_observation(
            sid,
            rec,
            idx,
            decision_ts_ms=decision_ts_ms,
            max_clock_skew_ms=max_clock_skew_ms,
            seen_event_ts=seen_event_ts,
            seen_open_ts=seen_open_ts,
            last_event_ts=last_event_ts,
            require_monotonic=require_monotonic,
            bar_duration_ms=bar_duration_ms,
        )
        if rej is not None:
            rejected.append(rej)
            continue
        assert obs is not None
        accepted.append(obs)
        seen_event_ts.add(obs.event_ts_ms)
        seen_open_ts.add(obs.bar_open_ts_ms)
        if last_event_ts is None or obs.event_ts_ms > last_event_ts:
            last_event_ts = obs.event_ts_ms

    if not require_monotonic and len(accepted) > 1:
        accepted.sort(key=lambda o: (o.event_ts_ms, o.bar_open_ts_ms))

    if not accepted:
        latest_bar_close_ts = None
        latest_event_ts = None
        latest_arrival_ts = None
        bar_close_age_ms = None
        event_age_ms = None
        arrival_age_ms = None
        data_age_ms = None
        bar_close_age_h = None
        event_age_h = None
        arrival_age_h = None
        data_age_h = None
        is_stale = True
        freshness_status = "EMPTY_STREAM"
    else:
        latest_bar_close_ts = max(o.bar_close_ts_ms for o in accepted)
        latest_event_ts = max(o.event_ts_ms for o in accepted)
        latest_arrival_ts = max(o.arrival_ts_ms for o in accepted)
        # Fix #16: Freshness is strictly bar-close age `decision_ts_ms - (bar_open_ts_ms + bar_duration_ms)`,
        # NEVER event_ts_ms or arrival_ts_ms! Report bar_close_age_h, event_age_h, arrival_age_h separately.
        bar_close_age_ms = decision_ts_ms - latest_bar_close_ts
        event_age_ms = decision_ts_ms - latest_event_ts
        arrival_age_ms = decision_ts_ms - latest_arrival_ts
        data_age_ms = bar_close_age_ms
        bar_close_age_h = _clean_float(bar_close_age_ms / HOUR_MS, 6)
        event_age_h = _clean_float(event_age_ms / HOUR_MS, 6)
        arrival_age_h = _clean_float(arrival_age_ms / HOUR_MS, 6)
        data_age_h = bar_close_age_h
        if max_data_age_ms is not None and bar_close_age_ms > max_data_age_ms:
            is_stale = True
            freshness_status = "STALE_DATA_FAIL_CLOSED"
        else:
            is_stale = False
            freshness_status = "FRESH"

    accepted_tuple = tuple(accepted)
    evidence_version = _compute_stream_evidence_version(sid, ctrl_id, accepted_tuple)

    return NormalizedForwardStream(
        stream_id=sid,
        decision_ts_ms=decision_ts_ms,
        matched_control_id=ctrl_id,
        provenance_tier=provenance_tier,
        observations=accepted_tuple,
        rejected_records=tuple(rejected),
        latest_event_ts_ms=latest_event_ts,
        latest_arrival_ts_ms=latest_arrival_ts,
        data_age_ms=data_age_ms,
        arrival_age_ms=arrival_age_ms,
        data_age_h=data_age_h,
        arrival_age_h=arrival_age_h,
        latest_bar_close_ts_ms=latest_bar_close_ts,
        bar_close_age_ms=bar_close_age_ms,
        event_age_ms=event_age_ms,
        bar_close_age_h=bar_close_age_h,
        event_age_h=event_age_h,
        is_stale=is_stale,
        freshness_status=freshness_status,
        evidence_version=evidence_version,
    )


def ingest_legacy_observation(
    stream: NormalizedForwardStream,
    record: Union[ForwardObservation, Mapping[str, Any]],
    *,
    decision_ts_ms: int,
    max_data_age_ms: Optional[int] = MAX_DATA_AGE_MS,
    max_clock_skew_ms: int = MAX_CLOCK_SKEW_MS,
    require_monotonic: bool = True,
    bar_duration_ms: Optional[int] = None,
    live: bool = False,
) -> Tuple[NormalizedForwardStream, Optional[RejectedObservation]]:
    """Pure functional single-record ingestion proving rejection happens BEFORE state mutation.

    If the candidate record fails ANY causal, stream-identity, cadence close-boundary,
    bar-close freshness (> max_data_age_ms measured strictly from bar_open_ts_ms +
    bar_duration_ms even if event_ts_ms / arrival_ts_ms is recent), clock, duplicate,
    monotonicity, or finite-value validation, returns `(stream, RejectedObservation)`
    with the input `stream` untouched (identical `evidence_version` and observations).
    """
    _assert_paper_shadow_only(live=live)
    _ensure_strict_int(decision_ts_ms, "decision_ts_ms", allow_zero=False)
    _ensure_strict_int(max_clock_skew_ms, "max_clock_skew_ms", allow_zero=True)
    if max_data_age_ms is not None:
        _ensure_strict_int(max_data_age_ms, "max_data_age_ms", allow_zero=False)
    if bar_duration_ms is not None:
        _ensure_strict_int(bar_duration_ms, "bar_duration_ms", allow_zero=False)

    seen_event_ts = {o.event_ts_ms for o in stream.observations}
    seen_open_ts = {o.bar_open_ts_ms for o in stream.observations}
    last_event_ts = stream.observations[-1].event_ts_ms if stream.observations else None

    obs, rej = _validate_candidate_observation(
        stream.stream_id,
        record,
        len(stream.observations) + len(stream.rejected_records),
        decision_ts_ms=decision_ts_ms,
        max_clock_skew_ms=max_clock_skew_ms,
        seen_event_ts=seen_event_ts,
        seen_open_ts=seen_open_ts,
        last_event_ts=last_event_ts,
        require_monotonic=require_monotonic,
        bar_duration_ms=bar_duration_ms,
    )
    if rej is not None:
        # Strictly return original state untouched BEFORE any mutation
        return stream, rej

    assert obs is not None
    # Fix #16: Fail closed on stale bar-close age `decision_ts_ms - (bar_open_ts_ms + bar_duration_ms)`
    # even if event_ts_ms or arrival_ts_ms is 1 second ago!
    obs_bar_close_age_ms = decision_ts_ms - obs.bar_close_ts_ms
    if max_data_age_ms is not None and obs_bar_close_age_ms > max_data_age_ms:
        return (
            stream,
            RejectedObservation(
                stream_id=stream.stream_id,
                record_index=len(stream.observations) + len(stream.rejected_records),
                reason_code="STALE_DATA_FAIL_CLOSED",
                detail=(
                    f"Bar-close data age {obs_bar_close_age_ms / HOUR_MS:.6f}h exceeds "
                    f"max_data_age_h={max_data_age_ms / HOUR_MS:.6f}h "
                    f"(event_age_h={(decision_ts_ms - obs.event_ts_ms) / HOUR_MS:.6f}h, "
                    f"arrival_age_h={(decision_ts_ms - obs.arrival_ts_ms) / HOUR_MS:.6f}h)"
                ),
                raw_event_ts_ms=obs.event_ts_ms,
                raw_arrival_ts_ms=obs.arrival_ts_ms,
            ),
        )

    new_obs = stream.observations + (obs,)
    latest_bar_close_ts = max(o.bar_close_ts_ms for o in new_obs)
    latest_event_ts = max(o.event_ts_ms for o in new_obs)
    latest_arrival_ts = max(o.arrival_ts_ms for o in new_obs)
    bar_close_age_ms = decision_ts_ms - latest_bar_close_ts
    event_age_ms = decision_ts_ms - latest_event_ts
    arrival_age_ms = decision_ts_ms - latest_arrival_ts
    data_age_ms = bar_close_age_ms
    bar_close_age_h = _clean_float(bar_close_age_ms / HOUR_MS, 6)
    event_age_h = _clean_float(event_age_ms / HOUR_MS, 6)
    arrival_age_h = _clean_float(arrival_age_ms / HOUR_MS, 6)
    data_age_h = bar_close_age_h
    is_stale = bool(max_data_age_ms is not None and bar_close_age_ms > max_data_age_ms)
    freshness_status = "STALE_DATA_FAIL_CLOSED" if is_stale else "FRESH"
    evidence_version = _compute_stream_evidence_version(
        stream.stream_id, stream.matched_control_id, new_obs
    )
    updated = NormalizedForwardStream(
        stream_id=stream.stream_id,
        decision_ts_ms=decision_ts_ms,
        matched_control_id=stream.matched_control_id,
        provenance_tier=stream.provenance_tier,
        observations=new_obs,
        rejected_records=stream.rejected_records,
        latest_event_ts_ms=latest_event_ts,
        latest_arrival_ts_ms=latest_arrival_ts,
        data_age_ms=data_age_ms,
        arrival_age_ms=arrival_age_ms,
        data_age_h=data_age_h,
        arrival_age_h=arrival_age_h,
        latest_bar_close_ts_ms=latest_bar_close_ts,
        bar_close_age_ms=bar_close_age_ms,
        event_age_ms=event_age_ms,
        bar_close_age_h=bar_close_age_h,
        event_age_h=event_age_h,
        is_stale=is_stale,
        freshness_status=freshness_status,
        evidence_version=evidence_version,
    )
    return updated, None


# ---------------------------------------------------------------------------
# C283 Causal Clone-Cluster Detection & Deduplication
# ---------------------------------------------------------------------------
def _merge_rejected_records(
    prior: Tuple[RejectedObservation, ...],
    current: Tuple[RejectedObservation, ...],
) -> Tuple[RejectedObservation, ...]:
    """Preserve prior recorded rejections (including unhashable raw fields) on re-normalization."""
    if not prior:
        return current
    if not current:
        return prior
    merged: List[RejectedObservation] = []
    for item in prior:
        if item not in merged:
            merged.append(item)
    for item in current:
        if item not in merged:
            merged.append(item)
    return tuple(merged)


def _coerce_sleeve_input_to_stream(
    sleeve_id: str,
    series_or_stream: Any,
    *,
    decision_ts_ms: Optional[int],
    max_data_age_ms: Optional[int],
    max_clock_skew_ms: int,
) -> Tuple[NormalizedForwardStream, int]:
    """Normalize either a NormalizedForwardStream, record list, or plain numeric list."""
    if isinstance(series_or_stream, NormalizedForwardStream):
        eff_ts = decision_ts_ms if decision_ts_ms is not None else series_or_stream.decision_ts_ms
        eff_bar_close_ts = (
            max(o.bar_close_ts_ms for o in series_or_stream.observations)
            if series_or_stream.observations
            else None
        )
        # Re-normalize whenever decision clock, bar-close freshness, or stream_id could differ
        expected_stale = (
            True
            if eff_bar_close_ts is None
            else bool(
                max_data_age_ms is not None
                and (eff_ts - eff_bar_close_ts) > max_data_age_ms
            )
        )
        expected_bar_close_age = None if eff_bar_close_ts is None else (eff_ts - eff_bar_close_ts)
        if (
            series_or_stream.stream_id == sleeve_id
            and eff_ts == series_or_stream.decision_ts_ms
            and series_or_stream.is_stale == expected_stale
            and series_or_stream.latest_bar_close_ts_ms == eff_bar_close_ts
            and series_or_stream.bar_close_age_ms == expected_bar_close_age
            and series_or_stream.data_age_ms == expected_bar_close_age
            and all(o.stream_id == sleeve_id for o in series_or_stream.observations)
        ):
            return series_or_stream, eff_ts
        renorm = normalize_legacy_forward_stream(
            sleeve_id,
            series_or_stream.observations,
            decision_ts_ms=eff_ts,
            matched_control_id=series_or_stream.matched_control_id,
            max_data_age_ms=max_data_age_ms,
            max_clock_skew_ms=max_clock_skew_ms,
            provenance_tier=series_or_stream.provenance_tier,
        )
        if series_or_stream.rejected_records:
            renorm = replace(
                renorm,
                rejected_records=_merge_rejected_records(
                    series_or_stream.rejected_records,
                    renorm.rejected_records,
                ),
            )
        return renorm, eff_ts

    if isinstance(series_or_stream, (str, bytes)) or not isinstance(series_or_stream, Sequence):
        raise ValueError(f"sleeve_returns[{sleeve_id!r}] must be a Sequence or NormalizedForwardStream")

    if len(series_or_stream) == 0:
        eff_ts = decision_ts_ms if decision_ts_ms is not None else NOV2026_START_EPOCH_MS + DAY_MS
        return (
            normalize_legacy_forward_stream(
                sleeve_id,
                (),
                decision_ts_ms=eff_ts,
                max_data_age_ms=max_data_age_ms,
                max_clock_skew_ms=max_clock_skew_ms,
            ),
            eff_ts,
        )

    first = series_or_stream[0]
    if isinstance(first, (ForwardObservation, Mapping)):
        if decision_ts_ms is None:
            # Infer deterministic cutoff strictly from max finite valid arrival_ts_ms across records
            valid_arrivals = [
                r.arrival_ts_ms if isinstance(r, ForwardObservation) else r.get("arrival_ts_ms")
                for r in series_or_stream
                if isinstance(r, (ForwardObservation, Mapping))
            ]
            int_arrivals = [
                a for a in valid_arrivals if not isinstance(a, bool) and isinstance(a, int) and a > 0
            ]
            eff_ts = max(int_arrivals) if int_arrivals else (NOV2026_START_EPOCH_MS + DAY_MS)
        else:
            eff_ts = decision_ts_ms
        return (
            normalize_legacy_forward_stream(
                sleeve_id,
                series_or_stream,
                decision_ts_ms=eff_ts,
                max_data_age_ms=max_data_age_ms,
                max_clock_skew_ms=max_clock_skew_ms,
            ),
            eff_ts,
        )

    # Plain numeric sequence: synthesize deterministic daily UTC bar grid starting at NOV2026_START_EPOCH_MS
    n = len(series_or_stream)
    synth_records: List[Dict[str, Any]] = []
    for idx, val in enumerate(series_or_stream):
        bar_open = NOV2026_START_EPOCH_MS + idx * DAY_MS
        event_ts = bar_open + DAY_MS
        synth_records.append(
            {
                "stream_id": sleeve_id,
                "bar_open_ts_ms": bar_open,
                "event_ts_ms": event_ts,
                "arrival_ts_ms": event_ts,
                "net_return": val,
                "exposure": 1.0,
                "turnover": 0.0,
                "finalized": True,
            }
        )
    eff_ts = decision_ts_ms if decision_ts_ms is not None else (NOV2026_START_EPOCH_MS + n * DAY_MS)
    return (
        normalize_legacy_forward_stream(
            sleeve_id,
            synth_records,
            decision_ts_ms=eff_ts,
            max_data_age_ms=max_data_age_ms,
            max_clock_skew_ms=max_clock_skew_ms,
        ),
        eff_ts,
    )


def detect_clone_clusters_causal(
    sleeve_returns: Mapping[str, Any],
    *,
    clone_corr_threshold: float = DEFAULT_CLONE_CORR_THRESHOLD,
    min_obs: int = DEFAULT_MIN_OBS,
    rolling_window: int = DEFAULT_ROLLING_WINDOW,
    decision_ts_ms: Optional[int] = None,
    max_data_age_ms: Optional[int] = MAX_DATA_AGE_MS,
    max_clock_skew_ms: int = MAX_CLOCK_SKEW_MS,
    live: bool = False,
) -> CloneClusterDetectionResult:
    """Strictly causal C283 rolling correlation & single-linkage clone cluster detection.

    Computes rolling pairwise Pearson correlations ONLY over validated finalized
    returns with `arrival_ts_ms <= decision_ts_ms` (rejecting unarrived, stale,
    clock-skewed, duplicate, non-monotonic, NaN/Inf/bool observations BEFORE
    updating state). Clusters any pair with causal rolling correlation
    `>= clone_corr_threshold` via deterministic single-linkage connected components
    and selects each cluster's canonical representative strictly causally by
    highest net Sharpe (tie-broken by lowest max drawdown, then lexicographically).
    """
    _assert_paper_shadow_only(live=live)
    thr = _ensure_finite_float(clone_corr_threshold, "clone_corr_threshold")
    if thr <= 0.0 or thr > 1.0:
        raise ValueError(f"clone_corr_threshold must be in (0, 1], got {thr!r}")
    _ensure_strict_int(min_obs, "min_obs", allow_zero=False)
    if min_obs < 3:
        raise ValueError(f"min_obs must be >= 3, got {min_obs!r}")
    _ensure_strict_int(rolling_window, "rolling_window", allow_zero=False)
    if rolling_window < min_obs:
        raise ValueError("rolling_window must be >= min_obs")
    if decision_ts_ms is not None:
        _ensure_strict_int(decision_ts_ms, "decision_ts_ms", allow_zero=False)
    if max_data_age_ms is not None:
        _ensure_strict_int(max_data_age_ms, "max_data_age_ms", allow_zero=False)
    _ensure_strict_int(max_clock_skew_ms, "max_clock_skew_ms", allow_zero=True)

    sleeve_ids = tuple(sorted(str(k) for k in sleeve_returns.keys()))

    # Determine unified decision_ts_ms if omitted
    resolved_decision_ts = decision_ts_ms
    if resolved_decision_ts is None:
        candidate_ts: List[int] = []
        for sid in sleeve_ids:
            raw = sleeve_returns[sid]
            if isinstance(raw, NormalizedForwardStream):
                candidate_ts.append(raw.decision_ts_ms)
            elif isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)) and len(raw) > 0:
                if isinstance(raw[0], (ForwardObservation, Mapping)):
                    for rec in raw:
                        arr = rec.arrival_ts_ms if isinstance(rec, ForwardObservation) else (
                            rec.get("arrival_ts_ms") if isinstance(rec, Mapping) else None
                        )
                        if not isinstance(arr, bool) and isinstance(arr, int) and arr > 0:
                            candidate_ts.append(arr)
                else:
                    candidate_ts.append(NOV2026_START_EPOCH_MS + len(raw) * DAY_MS)
        resolved_decision_ts = max(candidate_ts) if candidate_ts else (NOV2026_START_EPOCH_MS + DAY_MS)

    streams: Dict[str, NormalizedForwardStream] = {}
    all_rejected: List[RejectedObservation] = []
    for sid in sleeve_ids:
        stream, _ = _coerce_sleeve_input_to_stream(
            sid,
            sleeve_returns[sid],
            decision_ts_ms=resolved_decision_ts,
            max_data_age_ms=max_data_age_ms,
            max_clock_skew_ms=max_clock_skew_ms,
        )
        streams[sid] = stream
        all_rejected.extend(stream.rejected_records)

    # Filter active vs stale vs insufficient-history sleeves
    stale_sleeves: List[str] = []
    insufficient_sleeves: List[str] = []
    active_sleeves: List[str] = []
    window_maps: Dict[str, Dict[int, float]] = {}
    sleeve_stats: Dict[str, Dict[str, float]] = {}

    for sid in sleeve_ids:
        st = streams[sid]
        window_obs = st.observations[-rolling_window:] if rolling_window else st.observations
        ret_vals = [o.net_return for o in window_obs]
        sleeve_stats[sid] = _series_return_stats(ret_vals)
        if st.is_stale:
            stale_sleeves.append(sid)
            continue
        if len(window_obs) < min_obs or sleeve_stats[sid]["ann_vol"] <= 1e-12:
            insufficient_sleeves.append(sid)
            continue
        active_sleeves.append(sid)
        window_maps[sid] = {o.event_ts_ms: o.net_return for o in window_obs}

    # Causal rolling pairwise correlation matrix
    corr_matrix: Dict[str, Dict[str, Optional[float]]] = {
        a: {b: (1.0 if a == b else None) for b in active_sleeves} for a in active_sleeves
    }

    # Deterministic Union-Find for single-linkage connected components
    parent: Dict[str, str] = {s: s for s in active_sleeves}

    def _find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def _union(a: str, b: str) -> None:
        ra, rb = _find(a), _find(b)
        if ra == rb:
            return
        if ra < rb:
            parent[rb] = ra
        else:
            parent[ra] = rb

    for i, sa in enumerate(active_sleeves):
        map_a = window_maps[sa]
        for j in range(i + 1, len(active_sleeves)):
            sb = active_sleeves[j]
            map_b = window_maps[sb]
            shared_ts = sorted(set(map_a.keys()).intersection(map_b.keys()))
            if rolling_window:
                shared_ts = shared_ts[-rolling_window:]
            if len(shared_ts) < min_obs:
                continue
            xs = [map_a[t] for t in shared_ts]
            ys = [map_b[t] for t in shared_ts]
            rho = _sample_pearson_corr(xs, ys)
            if rho is not None:
                corr_matrix[sa][sb] = _clean_float(rho, 8)
                corr_matrix[sb][sa] = _clean_float(rho, 8)
                if rho >= thr:
                    _union(sa, sb)

    # Assemble connected components deterministically
    comp_map: Dict[str, List[str]] = {}
    for sid in active_sleeves:
        root = _find(sid)
        comp_map.setdefault(root, []).append(sid)

    ordered_groups = sorted(
        (tuple(sorted(members)) for members in comp_map.values()),
        key=lambda grp: (-len(grp), grp),
    )

    clusters: List[CloneCluster] = []
    sleeve_to_cluster_id: Dict[str, str] = {}
    for idx, members in enumerate(ordered_groups, start=1):
        # Strictly causal canonical representative: highest net Sharpe, lowest max DD, lex tie-break
        canonical = min(
            members,
            key=lambda m: (
                -round(sleeve_stats[m]["net_sharpe"], 10),
                round(sleeve_stats[m]["max_dd"], 10),
                m,
            ),
        )
        if len(members) == 1:
            min_c = mean_c = max_c = 1.0
        else:
            pair_vals: List[float] = []
            for a_i, ma in enumerate(members):
                for mb in members[a_i + 1 :]:
                    cval = corr_matrix[ma][mb]
                    if cval is not None:
                        pair_vals.append(cval)
            if pair_vals:
                min_c = min(pair_vals)
                mean_c = sum(pair_vals) / len(pair_vals)
                max_c = max(pair_vals)
            else:
                min_c = mean_c = max_c = 0.0

        cid = f"cluster_{idx:02d}_{canonical}"
        c_obj = CloneCluster(
            cluster_id=cid,
            members=members,
            is_clone_cluster=len(members) > 1,
            canonical_representative=canonical,
            min_pair_corr=_clean_float(min_c, 6),
            mean_pair_corr=_clean_float(mean_c, 6),
            max_pair_corr=_clean_float(max_c, 6),
            canonical_causal_sharpe=_clean_float(sleeve_stats[canonical]["net_sharpe"], 6),
            canonical_causal_max_dd=_clean_float(sleeve_stats[canonical]["max_dd"], 6),
        )
        clusters.append(c_obj)
        for m in members:
            sleeve_to_cluster_id[m] = cid

    # Build aligned causal covariance matrix over active_sleeves for Jacobi ENB
    n_act = len(active_sleeves)
    cov_mat: List[List[float]] = [[0.0] * n_act for _ in range(n_act)]
    if n_act > 0:
        common_ts = sorted(set.intersection(*(set(window_maps[s].keys()) for s in active_sleeves)))
        if rolling_window:
            common_ts = common_ts[-rolling_window:]
        if len(common_ts) >= min_obs:
            aligned_series = [[window_maps[s][t] for t in common_ts] for s in active_sleeves]
            for i in range(n_act):
                for j in range(i, n_act):
                    cval = _sample_covariance_pair(aligned_series[i], aligned_series[j])
                    cov_mat[i][j] = cval
                    cov_mat[j][i] = cval
        else:
            for i, sa in enumerate(active_sleeves):
                map_a = window_maps[sa]
                for j in range(i, n_act):
                    sb = active_sleeves[j]
                    map_b = window_maps[sb]
                    shared = sorted(set(map_a.keys()).intersection(map_b.keys()))[-rolling_window:]
                    cval = (
                        _sample_covariance_pair([map_a[t] for t in shared], [map_b[t] for t in shared])
                        if len(shared) >= 2
                        else 0.0
                    )
                    cov_mat[i][j] = cval
                    cov_mat[j][i] = cval

    clusters_tuple = tuple(clusters)
    clone_clusters_tuple = tuple(c for c in clusters_tuple if c.is_clone_cluster)
    cov_tuple = tuple(tuple(_clean_float(x, 12) for x in row) for row in cov_mat)

    state_sha256 = _sha256_canonical(
        EVIDENCE_DOMAIN_TAG,
        {
            "kind": "c283_clone_cluster_detection",
            "decision_ts_ms": resolved_decision_ts,
            "clone_corr_threshold": _clean_float(thr, 6),
            "min_obs": min_obs,
            "rolling_window": rolling_window,
            "active_sleeve_ids": list(active_sleeves),
            "insufficient_history_sleeves": list(insufficient_sleeves),
            "stale_sleeves": list(stale_sleeves),
            "correlation_matrix": corr_matrix,
            "clusters": [c.to_dict() for c in clusters_tuple],
        },
    )

    return CloneClusterDetectionResult(
        decision_ts_ms=resolved_decision_ts,
        clone_corr_threshold=thr,
        min_obs=min_obs,
        rolling_window=rolling_window,
        sleeve_ids=sleeve_ids,
        active_sleeve_ids=tuple(active_sleeves),
        insufficient_history_sleeves=tuple(insufficient_sleeves),
        stale_sleeves=tuple(stale_sleeves),
        rejected_records=tuple(all_rejected),
        correlation_matrix=corr_matrix,
        covariance_matrix=cov_tuple,
        clusters=clusters_tuple,
        clone_clusters=clone_clusters_tuple,
        sleeve_to_cluster_id=sleeve_to_cluster_id,
        sleeve_causal_stats=sleeve_stats,
        state_sha256=state_sha256,
    )


# ---------------------------------------------------------------------------
# Exact Decimal (`ROUND_HALF_UP`) Clone-Guard Bucket Cap Enforcement
# ---------------------------------------------------------------------------
def _trim_allocs_to_exact_cap(
    allocs: Dict[str, Decimal],
    cap: Decimal,
    ordered_members: Sequence[str],
) -> Dict[str, Decimal]:
    """Guarantee exact Decimal sum(|w_i|) <= cap with zero ROUND_HALF_UP overshoot."""
    out = {k: _quantize_weight(v) for k, v in allocs.items()}
    gross = sum((abs(v) for v in out.values()), DEC_ZERO)
    if gross <= cap:
        return out
    excess = gross - cap
    for m in reversed(ordered_members):
        if excess <= DEC_ZERO:
            break
        cur = out[m]
        mag = abs(cur)
        if mag <= DEC_ZERO:
            continue
        cut = min(mag, excess)
        new_mag = _quantize_weight(mag - cut)
        out[m] = -new_mag if cur < DEC_ZERO else new_mag
        excess = _quantize_weight(excess - cut)
    return out


def _equal_split_waterfill_decimal(
    raw_cluster: Mapping[str, Decimal],
    members: Sequence[str],
    cluster_budget: Decimal,
) -> Dict[str, Decimal]:
    """Equal-divide cluster_budget across active clones without ever raising any individual |w_i|."""
    out: Dict[str, Decimal] = {m: DEC_ZERO for m in members}
    active = [m for m in members if abs(raw_cluster[m]) > DEC_ZERO]
    if not active or cluster_budget <= DEC_ZERO:
        return out

    remaining_budget = cluster_budget
    remaining_members = list(active)
    # Water-filling ensures every sleeve respects |w_i^guarded| <= |w_i^raw|
    while remaining_members and remaining_budget > DEC_ZERO:
        k = Decimal(len(remaining_members))
        fair_share = _quantize_weight(remaining_budget / k)
        capped_now = [m for m in remaining_members if abs(raw_cluster[m]) <= fair_share]
        if not capped_now:
            for m in remaining_members:
                sign = Decimal("-1") if raw_cluster[m] < DEC_ZERO else Decimal("1")
                out[m] = _quantize_weight(sign * min(abs(raw_cluster[m]), fair_share))
            break
        for m in capped_now:
            out[m] = _quantize_weight(raw_cluster[m])
            remaining_budget = _quantize_weight(remaining_budget - abs(out[m]))
        remaining_members = [m for m in remaining_members if m not in capped_now]

    return _trim_allocs_to_exact_cap(out, cluster_budget, members)


def apply_clone_guard_bucket_caps(
    raw_weights: Mapping[str, Union[Decimal, float, int, str]],
    clone_clusters: Union[CloneClusterDetectionResult, Sequence[CloneCluster], Sequence[Sequence[str]]],
    *,
    max_cluster_weight: Union[Decimal, float, int, str] = DEFAULT_MAX_CLUSTER_WEIGHT,
    allocation_mode: str = "canonical_winner",
    stale_sleeves: Sequence[str] = (),
    covariance_matrix: Optional[Sequence[Sequence[float]]] = None,
    active_sleeve_ids: Optional[Sequence[str]] = None,
    live: bool = False,
) -> CloneGuardAllocationResult:
    """Enforce C283 single risk-bucket caps in exact `decimal.Decimal` (`ROUND_HALF_UP`).

    Guarantees that for EVERY detected clone cluster (and every standalone
    sleeve), the combined gross allocation satisfies:
        sum_{i in cluster} |w_i^guarded| <= min(sum_{i in cluster} |w_i^raw|, max_cluster_weight)
                                         <= max_cluster_weight
    NEVER allowing 4 correlated trend clones at 20% each to sum to 80%!
    Also computes Raw Naive ENB vs Post-Clone-Guard True ENB via Jacobi
    eigendecomposition whenever a causal covariance matrix is provided.
    """
    _assert_paper_shadow_only(live=live)
    if allocation_mode not in VALID_ALLOCATION_MODES:
        raise ValueError(
            f"allocation_mode must be one of {VALID_ALLOCATION_MODES}, got {allocation_mode!r}"
        )
    cap_dec = _quantize_weight(_to_exact_decimal(max_cluster_weight, "max_cluster_weight"))
    if cap_dec <= DEC_ZERO or cap_dec > DEC_ONE:
        raise ValueError(f"max_cluster_weight must be in (0, 1], got {cap_dec!r}")

    parsed_raw: Dict[str, Decimal] = {}
    for k in sorted(raw_weights.keys()):
        sid = str(k)
        parsed_raw[sid] = _quantize_weight(_to_exact_decimal(raw_weights[k], f"raw_weights[{sid!r}]"))

    # Extract clusters, staleness set, and covariance context
    effective_stale = set(str(s) for s in stale_sleeves)
    eff_cov = covariance_matrix
    eff_active_ids = tuple(active_sleeve_ids) if active_sleeve_ids is not None else None
    cluster_defs: List[Tuple[str, Tuple[str, ...], str]] = []

    if isinstance(clone_clusters, CloneClusterDetectionResult):
        effective_stale.update(clone_clusters.stale_sleeves)
        if eff_cov is None:
            eff_cov = clone_clusters.covariance_matrix
        if eff_active_ids is None:
            eff_active_ids = clone_clusters.active_sleeve_ids
        for c in clone_clusters.clusters:
            members = tuple(sorted(set(str(m) for m in c.members)))
            if members:
                cluster_defs.append((c.cluster_id, members, c.canonical_representative))
    else:
        for idx, item in enumerate(clone_clusters, start=1):
            if isinstance(item, CloneCluster):
                members = tuple(sorted(set(str(m) for m in item.members)))
                if members:
                    cluster_defs.append((item.cluster_id, members, item.canonical_representative))
            elif isinstance(item, Sequence) and not isinstance(item, (str, bytes)):
                members = tuple(sorted(set(str(m) for m in item)))
                if members:
                    cluster_defs.append((f"cluster_{idx:02d}_{members[0]}", members, members[0]))
            else:
                raise ValueError(f"Unsupported clone_clusters element: {type(item).__name__}")

    # Snapshot every original supplied input group for post-allocation cap verification
    supplied_input_groups: List[Tuple[str, ...]] = [
        tuple(sorted(set(m for m in members if m in parsed_raw)))
        for _, members, _ in cluster_defs
    ]

    # Merge any overlapping input cluster definitions into disjoint connected components (Union-Find)
    uf_parent: Dict[str, str] = {}

    def _uf_find(x: str) -> str:
        while uf_parent[x] != x:
            uf_parent[x] = uf_parent[uf_parent[x]]
            x = uf_parent[x]
        return x

    def _uf_union(a: str, b: str) -> None:
        ra, rb = _uf_find(a), _uf_find(b)
        if ra == rb:
            return
        if ra < rb:
            uf_parent[rb] = ra
        else:
            uf_parent[ra] = rb

    for _, members, _ in cluster_defs:
        for m in members:
            if m not in uf_parent:
                uf_parent[m] = m
        first_m = members[0]
        for m in members[1:]:
            _uf_union(first_m, m)

    merged_comp_members: Dict[str, set[str]] = {}
    merged_comp_meta: Dict[str, List[Tuple[int, str, str]]] = {}
    for orig_idx, (cid, members, canonical_rep) in enumerate(cluster_defs):
        root = _uf_find(members[0])
        merged_comp_members.setdefault(root, set()).update(members)
        merged_comp_meta.setdefault(root, []).append((orig_idx, cid, canonical_rep))

    merged_cluster_defs: List[Tuple[str, Tuple[str, ...], Tuple[str, ...]]] = []
    for root, meta_list in sorted(merged_comp_meta.items(), key=lambda kv: kv[1][0][0]):
        comp_members = tuple(sorted(merged_comp_members[root]))
        first_cid = meta_list[0][1]
        cid = first_cid if len(meta_list) == 1 else f"merged_{first_cid}"
        rep_candidates = tuple(rep for _, _, rep in meta_list)
        merged_cluster_defs.append((cid, comp_members, rep_candidates))

    assigned: set[str] = set()
    guarded: Dict[str, Decimal] = {}
    audits: List[ClusterCapAudit] = []
    quarantined_list = tuple(sorted(s for s in parsed_raw if s in effective_stale))

    # 1. Fail-closed zeroing for stale sleeves
    for s in quarantined_list:
        guarded[s] = DEC_ZERO
        assigned.add(s)

    # 2. Enforce single risk-bucket cap on every disjoint connected component
    hidden_dup = False
    for cid, members, rep_candidates in merged_cluster_defs:
        present = tuple(m for m in members if m in parsed_raw and m not in assigned)
        if not present:
            continue
        if len(present) > 1:
            hidden_dup = True
        for m in present:
            assigned.add(m)

        raw_cluster = {m: parsed_raw[m] for m in present}
        raw_gross = _quantize_weight(sum((abs(v) for v in raw_cluster.values()), DEC_ZERO))
        cluster_budget = min(raw_gross, cap_dec)

        # Choose canonical representative among present active members
        chosen_rep: Optional[str] = None
        for cand in rep_candidates:
            if cand in present and abs(raw_cluster[cand]) > DEC_ZERO:
                chosen_rep = cand
                break
        if chosen_rep is None:
            nonzero_present = [m for m in present if abs(raw_cluster[m]) > DEC_ZERO]
            chosen_rep = nonzero_present[0] if nonzero_present else present[0]

        if raw_gross <= DEC_ZERO:
            cluster_out = {m: DEC_ZERO for m in present}
        elif allocation_mode == "canonical_winner":
            cluster_out = {m: DEC_ZERO for m in present}
            sign = Decimal("-1") if raw_cluster[chosen_rep] < DEC_ZERO else Decimal("1")
            cluster_out[chosen_rep] = _quantize_weight(sign * cluster_budget)
        elif allocation_mode == "equal_split":
            cluster_out = _equal_split_waterfill_decimal(raw_cluster, present, cluster_budget)
        else:  # proportional
            if raw_gross <= cap_dec:
                cluster_out = dict(raw_cluster)
            else:
                scaled = {
                    m: _quantize_weight((raw_cluster[m] * cluster_budget) / raw_gross)
                    for m in present
                }
                cluster_out = _trim_allocs_to_exact_cap(scaled, cluster_budget, present)

        cluster_out = _trim_allocs_to_exact_cap(cluster_out, cap_dec, present)
        guarded_gross = _quantize_weight(sum((abs(v) for v in cluster_out.values()), DEC_ZERO))
        assert guarded_gross <= cap_dec, f"Exact Decimal cap invariant violated for {cid}: {guarded_gross} > {cap_dec}"

        for m, w_val in cluster_out.items():
            guarded[m] = w_val

        audits.append(
            ClusterCapAudit(
                cluster_id=cid,
                members=present,
                canonical_representative=chosen_rep,
                allocation_mode=allocation_mode,
                max_cluster_weight=cap_dec,
                raw_cluster_gross=raw_gross,
                guarded_cluster_gross=guarded_gross,
                reduction_amount=_quantize_weight(max(DEC_ZERO, raw_gross - guarded_gross)),
                cap_triggered=(raw_gross > cap_dec) or (len(present) > 1 and allocation_mode == "canonical_winner"),
            )
        )

    # 3. Any remaining unclustered sleeves get individual single-bucket cap enforcement
    for sid in sorted(parsed_raw.keys()):
        if sid in assigned:
            continue
        raw_val = parsed_raw[sid]
        raw_mag = abs(raw_val)
        capped_mag = min(raw_mag, cap_dec)
        out_val = -capped_mag if raw_val < DEC_ZERO else capped_mag
        guarded[sid] = _quantize_weight(out_val)
        audits.append(
            ClusterCapAudit(
                cluster_id=f"singleton_{sid}",
                members=(sid,),
                canonical_representative=sid,
                allocation_mode=allocation_mode,
                max_cluster_weight=cap_dec,
                raw_cluster_gross=raw_mag,
                guarded_cluster_gross=capped_mag,
                reduction_amount=_quantize_weight(max(DEC_ZERO, raw_mag - capped_mag)),
                cap_triggered=raw_mag > cap_dec,
            )
        )

    # Explicit final invariant verification against EVERY supplied input group (exact Decimal)
    for grp in supplied_input_groups:
        if not grp:
            continue
        grp_gross = _quantize_weight(sum((abs(guarded.get(m, DEC_ZERO)) for m in grp), DEC_ZERO))
        assert grp_gross <= cap_dec, (
            f"Exact Decimal cap invariant violated on supplied input group {grp!r}: "
            f"{grp_gross} > {cap_dec}"
        )

    raw_total_gross = _quantize_weight(sum((abs(v) for v in parsed_raw.values()), DEC_ZERO))
    guarded_total_gross = _quantize_weight(sum((abs(v) for v in guarded.values()), DEC_ZERO))

    # 4. Raw Naive ENB vs Post-Clone-Guard True ENB (Jacobi eigendecomposition)
    raw_naive_enb: Optional[float] = None
    true_enb: Optional[float] = None
    enb_gain: Optional[float] = None
    if eff_cov is not None and eff_active_ids is not None and len(eff_active_ids) > 0:
        if len(eff_cov) == len(eff_active_ids):
            w_raw_vec = [float(parsed_raw.get(sid, DEC_ZERO)) for sid in eff_active_ids]
            w_grd_vec = [float(guarded.get(sid, DEC_ZERO)) for sid in eff_active_ids]
            raw_naive_enb = compute_meucci_enb(w_raw_vec, eff_cov)
            true_enb = compute_meucci_enb(w_grd_vec, eff_cov)
            enb_gain = _clean_float(true_enb - raw_naive_enb, 6)

    alloc_sha256 = _sha256_canonical(
        EVIDENCE_DOMAIN_TAG,
        {
            "kind": "c283_clone_guard_allocation",
            "allocation_mode": allocation_mode,
            "max_cluster_weight": str(cap_dec),
            "raw_weights": {k: str(v) for k, v in sorted(parsed_raw.items())},
            "guarded_weights": {k: str(v) for k, v in sorted(guarded.items())},
            "quarantined_stale_sleeves": list(quarantined_list),
            "raw_naive_enb": raw_naive_enb,
            "true_enb": true_enb,
        },
    )

    return CloneGuardAllocationResult(
        allocation_mode=allocation_mode,
        max_cluster_weight=cap_dec,
        raw_weights=dict(sorted(parsed_raw.items())),
        guarded_weights=dict(sorted(guarded.items())),
        raw_total_gross=raw_total_gross,
        guarded_total_gross=guarded_total_gross,
        cluster_audits=tuple(audits),
        quarantined_stale_sleeves=quarantined_list,
        raw_naive_enb=raw_naive_enb,
        true_enb=true_enb,
        enb_gain=enb_gain,
        hidden_duplication_detected=hidden_dup,
        allocation_sha256=alloc_sha256,
    )


# ---------------------------------------------------------------------------
# Immutable Paired Challenger vs Matched Control Evaluation
# ---------------------------------------------------------------------------
def _extract_explicit_record_stream_ids(records: Sequence[Any]) -> Tuple[str, ...]:
    """Collect every explicit per-record stream_id BEFORE normalization/relabelling."""
    observed: List[str] = []
    for rec in records:
        has_sid = False
        raw_sid: Any = None
        if isinstance(rec, ForwardObservation):
            has_sid = True
            raw_sid = rec.stream_id
        elif isinstance(rec, Mapping) and "stream_id" in rec and rec["stream_id"] is not None:
            has_sid = True
            raw_sid = rec["stream_id"]
        if not has_sid:
            continue
        if isinstance(raw_sid, str) and raw_sid.strip():
            label = raw_sid.strip()
        else:
            label = f"<INVALID_STREAM_ID:{raw_sid!r}>"
        if label not in observed:
            observed.append(label)
    return tuple(observed)


def _resolve_stream_arg(
    arg: Any,
    default_id: str,
    *,
    decision_ts_ms: int,
    max_data_age_ms: Optional[int],
    max_clock_skew_ms: int,
    bar_duration_ms: Optional[int] = None,
) -> Tuple[NormalizedForwardStream, Tuple[str, ...]]:
    """Resolve stream input and return `(normalized_stream, observed_record_stream_ids)`."""
    if isinstance(arg, NormalizedForwardStream):
        obs_ids = _extract_explicit_record_stream_ids(arg.observations)
        eff_bar_close_ts = (
            max(o.bar_close_ts_ms for o in arg.observations)
            if arg.observations
            else None
        )
        expected_stale = (
            True
            if eff_bar_close_ts is None
            else bool(max_data_age_ms is not None and (decision_ts_ms - eff_bar_close_ts) > max_data_age_ms)
        )
        expected_bar_close_age = None if eff_bar_close_ts is None else (decision_ts_ms - eff_bar_close_ts)
        if (
            arg.decision_ts_ms == decision_ts_ms
            and arg.is_stale == expected_stale
            and arg.latest_bar_close_ts_ms == eff_bar_close_ts
            and arg.bar_close_age_ms == expected_bar_close_age
            and arg.data_age_ms == expected_bar_close_age
            and bar_duration_ms is None
            and all(oid == arg.stream_id for oid in obs_ids)
        ):
            return arg, obs_ids if obs_ids else (arg.stream_id,)
        norm = normalize_legacy_forward_stream(
            arg.stream_id,
            arg.observations,
            decision_ts_ms=decision_ts_ms,
            matched_control_id=arg.matched_control_id,
            max_data_age_ms=max_data_age_ms,
            max_clock_skew_ms=max_clock_skew_ms,
            bar_duration_ms=bar_duration_ms,
            provenance_tier=arg.provenance_tier,
        )
        if arg.rejected_records:
            norm = replace(
                norm,
                rejected_records=_merge_rejected_records(
                    arg.rejected_records,
                    norm.rejected_records,
                ),
            )
        return norm, obs_ids if obs_ids else (norm.stream_id,)
    if isinstance(arg, Mapping) and "records" in arg:
        sid = str(arg.get("stream_id", default_id)).strip() or default_id
        raw_records = arg["records"]
        if isinstance(raw_records, (str, bytes)) or not isinstance(raw_records, Sequence):
            raise ValueError(f"Mapping['records'] for {sid!r} must be a Sequence")
        obs_ids = _extract_explicit_record_stream_ids(raw_records)
        norm = normalize_legacy_forward_stream(
            sid,
            raw_records,
            decision_ts_ms=decision_ts_ms,
            matched_control_id=arg.get("matched_control_id"),
            max_data_age_ms=max_data_age_ms,
            max_clock_skew_ms=max_clock_skew_ms,
            bar_duration_ms=bar_duration_ms,
            provenance_tier=str(arg.get("provenance_tier", FORWARD_PROVENANCE_TIER)),
        )
        return norm, obs_ids if obs_ids else (norm.stream_id,)
    if isinstance(arg, Sequence) and not isinstance(arg, (str, bytes)):
        obs_ids = _extract_explicit_record_stream_ids(arg)
        resolved_sid = obs_ids[0] if len(obs_ids) == 1 else default_id
        norm = normalize_legacy_forward_stream(
            resolved_sid,
            arg,
            decision_ts_ms=decision_ts_ms,
            max_data_age_ms=max_data_age_ms,
            max_clock_skew_ms=max_clock_skew_ms,
            bar_duration_ms=bar_duration_ms,
        )
        return norm, obs_ids if obs_ids else (norm.stream_id,)
    raise ValueError(f"Unsupported stream argument for {default_id!r}: {type(arg).__name__}")


def evaluate_legacy_challenger_vs_control(
    challenger_stream: Union[NormalizedForwardStream, Mapping[str, Any], Sequence[Any]],
    control_stream: Union[NormalizedForwardStream, Mapping[str, Any], Sequence[Any]],
    *,
    decision_ts_ms: int,
    clone_corr_threshold: float = DEFAULT_CLONE_CORR_THRESHOLD,
    min_graduation_bars: Optional[int] = None,
    min_t_stat: float = 2.0,
    max_data_age_ms: Optional[int] = MAX_DATA_AGE_MS,
    max_clock_skew_ms: int = MAX_CLOCK_SKEW_MS,
    bar_duration_ms: Optional[int] = None,
    enforce_freshness: bool = True,
    live: bool = False,
) -> ChallengerEvaluationResult:
    """Evaluate a finalized legacy challenger stream against its matched fixed control.

    Before scoring or sealing evidence, strictly verifies that:
      - Every explicit per-record `stream_id` inside both challenger and control inputs
        matches its enclosing stream ID (zero silent relabelling via wrapper mappings).
      - The supplied control stream's resolved ID AND every explicit per-record `stream_id`
        match the canonical registered control for known legacy sleeves AND the explicitly
        declared `matched_control_id` for custom challengers — failing closed with
        `CONTROL_MISMATCH_REJECTED` (`STREAM_IDENTITY_MISMATCH`) on any discrepancy.
    """
    _assert_paper_shadow_only(live=live)
    _ensure_strict_int(decision_ts_ms, "decision_ts_ms", allow_zero=False)
    thr = _ensure_finite_float(clone_corr_threshold, "clone_corr_threshold")
    if thr <= 0.0 or thr > 1.0:
        raise ValueError(f"clone_corr_threshold must be in (0, 1], got {thr!r}")
    t_bar = _ensure_finite_float(min_t_stat, "min_t_stat")
    if t_bar < 0.0:
        raise ValueError(f"min_t_stat must be >= 0, got {t_bar!r}")

    chal, chal_observed_ids = _resolve_stream_arg(
        challenger_stream,
        "legacy_challenger",
        decision_ts_ms=decision_ts_ms,
        max_data_age_ms=max_data_age_ms,
        max_clock_skew_ms=max_clock_skew_ms,
        bar_duration_ms=bar_duration_ms,
    )
    ctrl, ctrl_observed_ids = _resolve_stream_arg(
        control_stream,
        chal.matched_control_id,
        decision_ts_ms=decision_ts_ms,
        max_data_age_ms=max_data_age_ms,
        max_clock_skew_ms=max_clock_skew_ms,
        bar_duration_ms=bar_duration_ms,
    )

    spec = CANONICAL_LEGACY_STREAMS.get(chal.stream_id)
    req_bars = (
        _ensure_strict_int(min_graduation_bars, "min_graduation_bars", allow_zero=False)
        if min_graduation_bars is not None
        else (spec.min_graduation_bars if spec is not None else 56)
    )

    provenance = (
        PREVIEW_PROVENANCE_TIER
        if PREVIEW_PROVENANCE_TIER in (chal.provenance_tier, ctrl.provenance_tier)
        else chal.provenance_tier
    )

    # Strict pre-scoring stream & control identity gate (canonical registry + explicit per-record stream_id)
    expected_control_id = spec.matched_control_id if spec is not None else chal.matched_control_id
    mismatch_reasons: List[str] = []
    if len(chal_observed_ids) > 1 or any(oid != chal.stream_id for oid in chal_observed_ids):
        mismatch_reasons.append(
            f"STREAM_IDENTITY_MISMATCH: challenger record stream_ids {list(chal_observed_ids)!r} "
            f"disagree with enclosing challenger stream_id {chal.stream_id!r}"
        )
    if any(r.reason_code == "STREAM_IDENTITY_MISMATCH" for r in chal.rejected_records):
        mismatch_reasons.append(
            f"STREAM_IDENTITY_MISMATCH: challenger rejected mismatched per-record stream_id(s) for {chal.stream_id!r}"
        )
    if spec is not None and chal.matched_control_id != spec.matched_control_id:
        mismatch_reasons.append(
            f"canonical sleeve {chal.stream_id!r} declared matched_control_id={chal.matched_control_id!r} "
            f"instead of registered control {spec.matched_control_id!r}"
        )
    if len(ctrl_observed_ids) > 1:
        mismatch_reasons.append(
            f"STREAM_IDENTITY_MISMATCH: control stream contains mixed stream_ids {list(ctrl_observed_ids)!r}"
        )
    if any(oid != ctrl.stream_id or oid != expected_control_id for oid in ctrl_observed_ids):
        mismatch_reasons.append(
            f"STREAM_IDENTITY_MISMATCH: control record stream_ids {list(ctrl_observed_ids)!r} "
            f"disagree with enclosing control {ctrl.stream_id!r} / expected control {expected_control_id!r}"
        )
    if any(r.reason_code == "STREAM_IDENTITY_MISMATCH" for r in ctrl.rejected_records):
        mismatch_reasons.append(
            f"STREAM_IDENTITY_MISMATCH: control rejected mismatched per-record stream_id(s) for {ctrl.stream_id!r}"
        )
    if ctrl.stream_id != expected_control_id:
        mismatch_reasons.append(
            f"supplied control stream {ctrl.stream_id!r} does not match expected control {expected_control_id!r}"
        )

    if mismatch_reasons:
        verdict = "CONTROL_MISMATCH_REJECTED"
        note = (
            "CONTROL_MISMATCH_REJECTED: "
            + "; ".join(mismatch_reasons)
            + ". Fail-closed before scoring; advisory-only and zero live order authority."
        )
        reject_evidence_version = _sha256_canonical(
            EVIDENCE_DOMAIN_TAG,
            {
                "kind": "legacy_challenger_control_mismatch_rejection",
                "challenger_id": chal.stream_id,
                "expected_control_id": expected_control_id,
                "control_id": ctrl.stream_id,
                "decision_ts_ms": decision_ts_ms,
                "challenger_evidence_version": chal.evidence_version,
                "control_evidence_version": ctrl.evidence_version,
                "verdict": verdict,
                "scoring_aborted": True,
            },
        )
        return ChallengerEvaluationResult(
            challenger_id=chal.stream_id,
            control_id=ctrl.stream_id,
            expected_control_id=expected_control_id,
            decision_ts_ms=decision_ts_ms,
            overlap_bars=0,
            min_graduation_bars=req_bars,
            exposure_match_scale=1.0,
            challenger_mean_exposure=0.0,
            control_mean_exposure=0.0,
            challenger_net_sharpe=0.0,
            matched_exposure_challenger_net_sharpe=0.0,
            control_net_sharpe=0.0,
            net_sharpe_delta=0.0,
            challenger_max_dd=0.0,
            matched_exposure_challenger_max_dd=0.0,
            control_max_dd=0.0,
            max_dd_delta=0.0,
            challenger_total_return=0.0,
            matched_exposure_challenger_total_return=0.0,
            control_total_return=0.0,
            return_delta=0.0,
            overlap_correlation=0.0,
            correlation_defined=False,
            challenger_mean_turnover=0.0,
            control_mean_turnover=0.0,
            turnover_delta=0.0,
            excess_return_t_stat=0.0,
            double_cost_challenger_total_return=0.0,
            c283_drawdown_rule_passed=False,
            verdict=verdict,
            graduation_ready=False,
            challenger_evidence_version=chal.evidence_version,
            control_evidence_version=ctrl.evidence_version,
            evidence_version=reject_evidence_version,
            provenance_tier=provenance,
            advisory_note=note,
        )

    chal_map = {o.event_ts_ms: o for o in chal.observations}
    ctrl_map = {o.event_ts_ms: o for o in ctrl.observations}
    shared_ts = sorted(set(chal_map.keys()).intersection(ctrl_map.keys()))
    n_overlap = len(shared_ts)

    if n_overlap > 0:
        chal_obs = [chal_map[t] for t in shared_ts]
        ctrl_obs = [ctrl_map[t] for t in shared_ts]

        chal_rets = [o.net_return for o in chal_obs]
        ctrl_rets = [o.net_return for o in ctrl_obs]
        chal_exp = sum(o.exposure for o in chal_obs) / n_overlap
        ctrl_exp = sum(o.exposure for o in ctrl_obs) / n_overlap
        chal_turn = sum(o.turnover for o in chal_obs) / n_overlap
        ctrl_turn = sum(o.turnover for o in ctrl_obs) / n_overlap

        # Matched-exposure scale prevents leverage inflation from gaming the control
        if chal_exp > 1e-12 and ctrl_exp > 1e-12:
            exp_scale = ctrl_exp / chal_exp
        else:
            exp_scale = 1.0

        matched_chal_rets = [r * exp_scale for r in chal_rets]
        double_cost_rets = [(o.net_return - o.cost_return) * exp_scale for o in chal_obs]

        chal_stats = _series_return_stats(chal_rets)
        matched_stats = _series_return_stats(matched_chal_rets)
        ctrl_stats = _series_return_stats(ctrl_rets)
        dc_stats = _series_return_stats(double_cost_rets)

        rho = _sample_pearson_corr(matched_chal_rets, ctrl_rets)
        corr_defined = rho is not None
        overlap_corr = 0.0 if rho is None else rho

        excess = [mc - cr for mc, cr in zip(matched_chal_rets, ctrl_rets)]
        if n_overlap >= 2:
            ex_mu = sum(excess) / n_overlap
            ex_var = sum((x - ex_mu) ** 2 for x in excess) / (n_overlap - 1)
            ex_sd = math.sqrt(max(0.0, ex_var))
            t_stat = (ex_mu / (ex_sd / math.sqrt(n_overlap))) if ex_sd > 1e-12 else 0.0
        else:
            t_stat = 0.0
    else:
        chal_exp = ctrl_exp = chal_turn = ctrl_turn = 0.0
        exp_scale = 1.0
        chal_stats = _series_return_stats([])
        matched_stats = _series_return_stats([])
        ctrl_stats = _series_return_stats([])
        dc_stats = _series_return_stats([])
        corr_defined = False
        overlap_corr = 0.0
        t_stat = 0.0

    net_sharpe_delta = matched_stats["net_sharpe"] - ctrl_stats["net_sharpe"]
    max_dd_delta = matched_stats["max_dd"] - ctrl_stats["max_dd"]
    return_delta = matched_stats["total_return"] - ctrl_stats["total_return"]
    turnover_delta = chal_turn - ctrl_turn

    c283_dd_pass = (
        n_overlap > 0
        and matched_stats["max_dd"] < ctrl_stats["max_dd"]
        and matched_stats["total_return"]
        >= ctrl_stats["total_return"] - C283_RETURN_TOLERANCE * abs(ctrl_stats["total_return"])
    )

    # Fail-closed advisory verdict ladder
    if (enforce_freshness and (chal.is_stale or ctrl.is_stale)) or n_overlap == 0:
        verdict = "FAIL_CLOSED_STALE_OR_EMPTY"
        grad_ready = False
        note = (
            "Fail-closed hold: challenger or control stream is empty or exceeds 48h freshness cap. "
            "Advisory-only; zero live order authority."
        )
    elif n_overlap < req_bars:
        verdict = "INSUFFICIENT_FORWARD_EVIDENCE"
        grad_ready = False
        note = (
            f"Thin forward sample ({n_overlap}/{req_bars} matched closed bars). "
            "Continue forward shadow collection; advisory-only."
        )
    elif corr_defined and overlap_corr >= thr and net_sharpe_delta <= 0.15 and max_dd_delta >= -0.01:
        verdict = "CLONE_REDUNDANT_WITH_CONTROL"
        grad_ready = False
        note = (
            f"Clone trap detected (overlap_corr={overlap_corr:.4f} >= {thr:.2f}) without meaningful "
            "risk-adjusted lift; collapse under C283 single bucket cap."
        )
    elif (
        net_sharpe_delta > 0.0
        and t_stat >= t_bar
        and dc_stats["total_return"] > 0.0
    ):
        verdict = "GRADUATION_CANDIDATE_ADVISORY"
        grad_ready = True
        note = (
            "Challenger outperforms matched control on exposure-matched net Sharpe, paired t-stat, "
            "and 2x-cost stress. ADVISORY ONLY — requires owner review and pre-registration; "
            "NEVER authorizes live orders."
        )
    else:
        verdict = "RETAIN_CONTROL"
        grad_ready = False
        note = (
            "Matched control retained: challenger did not clear matched-exposure net Sharpe, "
            "paired t-stat, and 2x-cost survival gates. Advisory-only."
        )

    paired_evidence_version = _sha256_canonical(
        EVIDENCE_DOMAIN_TAG,
        {
            "kind": "legacy_challenger_vs_control_evaluation",
            "challenger_id": chal.stream_id,
            "control_id": ctrl.stream_id,
            "decision_ts_ms": decision_ts_ms,
            "overlap_bars": n_overlap,
            "challenger_evidence_version": chal.evidence_version,
            "control_evidence_version": ctrl.evidence_version,
            "exposure_match_scale": _clean_float(exp_scale, 8),
            "matched_exposure_challenger_net_sharpe": _clean_float(matched_stats["net_sharpe"], 8),
            "control_net_sharpe": _clean_float(ctrl_stats["net_sharpe"], 8),
            "matched_exposure_challenger_max_dd": _clean_float(matched_stats["max_dd"], 8),
            "control_max_dd": _clean_float(ctrl_stats["max_dd"], 8),
            "overlap_correlation": _clean_float(overlap_corr, 8),
            "turnover_delta": _clean_float(turnover_delta, 8),
            "verdict": verdict,
        },
    )

    return ChallengerEvaluationResult(
        challenger_id=chal.stream_id,
        control_id=ctrl.stream_id,
        expected_control_id=expected_control_id,
        decision_ts_ms=decision_ts_ms,
        overlap_bars=n_overlap,
        min_graduation_bars=req_bars,
        exposure_match_scale=_clean_float(exp_scale, 6),
        challenger_mean_exposure=_clean_float(chal_exp, 6),
        control_mean_exposure=_clean_float(ctrl_exp, 6),
        challenger_net_sharpe=_clean_float(chal_stats["net_sharpe"], 6),
        matched_exposure_challenger_net_sharpe=_clean_float(matched_stats["net_sharpe"], 6),
        control_net_sharpe=_clean_float(ctrl_stats["net_sharpe"], 6),
        net_sharpe_delta=_clean_float(net_sharpe_delta, 6),
        challenger_max_dd=_clean_float(chal_stats["max_dd"], 6),
        matched_exposure_challenger_max_dd=_clean_float(matched_stats["max_dd"], 6),
        control_max_dd=_clean_float(ctrl_stats["max_dd"], 6),
        max_dd_delta=_clean_float(max_dd_delta, 6),
        challenger_total_return=_clean_float(chal_stats["total_return"], 6),
        matched_exposure_challenger_total_return=_clean_float(matched_stats["total_return"], 6),
        control_total_return=_clean_float(ctrl_stats["total_return"], 6),
        return_delta=_clean_float(return_delta, 6),
        overlap_correlation=_clean_float(overlap_corr, 6),
        correlation_defined=corr_defined,
        challenger_mean_turnover=_clean_float(chal_turn, 6),
        control_mean_turnover=_clean_float(ctrl_turn, 6),
        turnover_delta=_clean_float(turnover_delta, 6),
        excess_return_t_stat=_clean_float(t_stat, 6),
        double_cost_challenger_total_return=_clean_float(dc_stats["total_return"], 6),
        c283_drawdown_rule_passed=c283_dd_pass,
        verdict=verdict,
        graduation_ready=grad_ready,
        challenger_evidence_version=chal.evidence_version,
        control_evidence_version=ctrl.evidence_version,
        evidence_version=paired_evidence_version,
        provenance_tier=provenance,
        advisory_note=note,
    )


# ---------------------------------------------------------------------------
# Deterministic Offline Fixture Builder (Reproduces 9-19 Nov 2026 Clone Trap)
# ---------------------------------------------------------------------------
def _deterministic_gauss(rng: random.Random, mu: float, sigma: float) -> float:
    return rng.gauss(mu, sigma)


def build_nov2026_clone_trap_fixture(
    *,
    n_days: int = 70,
    seed: int = 20261119,
    start_epoch_ms: int = NOV2026_START_EPOCH_MS,
) -> Tuple[Dict[str, List[ForwardObservation]], Dict[str, Decimal], int]:
    """Build deterministic offline synthetic streams reproducing the 9-19 Nov 2026 clone trap.

    Returns `(sleeve_observations, naive_weights, final_decision_ts_ms)` where:
      - `bayes_band`, `chassis_robot_breakout`, `chassis_refined_gold`, and
        `trend` correlate at ~0.99 (reproducing the 0.98-1.00 live PC trap).
      - `hl_core`, `weekend_fade`, `statarb_shadow`, and `xyz_orb` represent
        four independent orthogonal sleeves (`|rho| < 0.30`).
      - Naive weights assign `0.20` to each sleeve -> the 4 trend clones sum
        to `0.80` (80% in ONE risk bucket!).
    """
    _ensure_strict_int(n_days, "n_days", allow_zero=False)
    if n_days < 20:
        raise ValueError("n_days must be >= 20")
    rng = random.Random(seed)

    # Underlying latent daily factor returns (trend + 4 orthogonal factors)
    f_trend = [_deterministic_gauss(rng, 0.0014, 0.0140) for _ in range(n_days)]
    f_carry = [_deterministic_gauss(rng, 0.0011, 0.0075) for _ in range(n_days)]
    f_fade = [_deterministic_gauss(rng, 0.0009, 0.0085) for _ in range(n_days)]
    f_stat = [_deterministic_gauss(rng, 0.0008, 0.0070) for _ in range(n_days)]
    f_orb = [_deterministic_gauss(rng, 0.0010, 0.0090) for _ in range(n_days)]

    # Exact realistic friction (8 bp = 4.5 fee + 1.5 half-spread + 2.0 slip)
    base_cost_rate = (
        DEFAULT_BASE_TAKER_FEE_BP + DEFAULT_BASE_HALF_SPREAD_BP + DEFAULT_BASE_SLIPPAGE_BP
    ) / 10_000.0

    clone_specs = (
        ("trend", 1.00, 0.00000, 0.0012, 0.22),
        ("bayes_band", 1.02, 0.00035, 0.0013, 0.25),
        ("chassis_robot_breakout", 0.99, -0.00010, 0.0014, 0.28),
        ("chassis_refined_gold", 1.01, 0.00008, 0.0013, 0.26),
    )

    streams: Dict[str, List[ForwardObservation]] = {
        name: []
        for name in (
            "bayes_band",
            "chassis_refined_gold",
            "chassis_robot_breakout",
            "trend",
            "hl_core",
            "weekend_fade",
            "statarb_shadow",
            "xyz_orb",
        )
    }

    for day_idx in range(n_days):
        bar_open = start_epoch_ms + day_idx * DAY_MS
        event_ts = bar_open + DAY_MS
        arrival_ts = event_ts + 60_000  # 1-minute causal arrival latency

        for name, beta, drift, noise_sd, turn in clone_specs:
            gross = beta * f_trend[day_idx] + drift + _deterministic_gauss(rng, 0.0, noise_sd)
            cost = base_cost_rate * turn
            streams[name].append(
                ForwardObservation(
                    stream_id=name,
                    bar_open_ts_ms=bar_open,
                    event_ts_ms=event_ts,
                    arrival_ts_ms=arrival_ts,
                    gross_return=gross,
                    cost_return=cost,
                    net_return=gross - cost,
                    exposure=1.0,
                    turnover=turn,
                    clock_skew_ms=120,
                    finalized=True,
                )
            )

        ortho_specs = (
            ("hl_core", f_carry[day_idx], 0.12),
            ("weekend_fade", f_fade[day_idx], 0.30),
            ("statarb_shadow", f_stat[day_idx], 0.35),
            ("xyz_orb", f_orb[day_idx], 0.28),
        )
        for name, gross, turn in ortho_specs:
            cost = base_cost_rate * turn
            streams[name].append(
                ForwardObservation(
                    stream_id=name,
                    bar_open_ts_ms=bar_open,
                    event_ts_ms=event_ts,
                    arrival_ts_ms=arrival_ts,
                    gross_return=gross,
                    cost_return=cost,
                    net_return=gross - cost,
                    exposure=1.0,
                    turnover=turn,
                    clock_skew_ms=120,
                    finalized=True,
                )
            )

    naive_weights: Dict[str, Decimal] = {name: Decimal("0.200000") for name in sorted(streams.keys())}
    final_decision_ts_ms = start_epoch_ms + n_days * DAY_MS + 120_000
    return streams, naive_weights, final_decision_ts_ms


# ---------------------------------------------------------------------------
# Mandatory Lookahead Shuffling Proof (`prefix_sha256` Bit-for-Bit Invariance)
# ---------------------------------------------------------------------------
def _run_prefix_trace_sha256(
    sleeve_returns: Mapping[str, Sequence[ForwardObservation]],
    raw_weights: Mapping[str, Union[Decimal, float, int, str]],
    eval_timestamps: Sequence[int],
    *,
    clone_corr_threshold: float,
    min_obs: int,
    max_cluster_weight: Decimal,
    allocation_mode: str,
) -> Tuple[str, List[Dict[str, Any]]]:
    trace: List[Dict[str, Any]] = []
    for ts in eval_timestamps:
        det = detect_clone_clusters_causal(
            sleeve_returns,
            clone_corr_threshold=clone_corr_threshold,
            min_obs=min_obs,
            decision_ts_ms=ts,
        )
        alloc = apply_clone_guard_bucket_caps(
            raw_weights,
            det,
            max_cluster_weight=max_cluster_weight,
            allocation_mode=allocation_mode,
        )
        trace.append(
            {
                "decision_ts_ms": ts,
                "detection_sha256": det.state_sha256,
                "allocation_sha256": alloc.allocation_sha256,
                "guarded_weights": {k: str(v) for k, v in sorted(alloc.guarded_weights.items())},
                "clone_clusters": [list(c.members) for c in det.clone_clusters],
            }
        )
    digest = _sha256_canonical(EVIDENCE_DOMAIN_TAG, {"kind": "lookahead_prefix_trace", "trace": trace})
    return digest, trace


def run_lookahead_shuffling_proof(
    sleeve_returns: Optional[Mapping[str, Sequence[ForwardObservation]]] = None,
    raw_weights: Optional[Mapping[str, Union[Decimal, float, int, str]]] = None,
    *,
    cutoff_ts_ms: Optional[int] = None,
    clone_corr_threshold: float = DEFAULT_CLONE_CORR_THRESHOLD,
    min_obs: int = DEFAULT_MIN_OBS,
    max_cluster_weight: Union[Decimal, float, int, str] = DEFAULT_MAX_CLUSTER_WEIGHT,
    allocation_mode: str = "canonical_winner",
    seed: int = 20261122,
    live: bool = False,
) -> LookaheadShufflingProofResult:
    """Prove bit-for-bit prefix invariance (`prefix_sha256`) + shuffled-label null control.

    Tests BOTH `detect_clone_clusters_causal` AND `apply_clone_guard_bucket_caps`
    across every evaluated bar `<= cutoff_ts_ms` against:
      1. Permuted + violently perturbed future bars `> cutoff_ts_ms` (including
         injected `NaN` / sign flips / distribution shifts).
      2. Adversarial future correlation regime flip (forcing orthogonal sleeves
         to correlate `0.999` and decorrelating the clone cluster after
         `cutoff_ts_ms`, catching any global correlation/normalization leak).
      3. Shuffled-label null control: independently permuting timestamps across
         the 4 trend clones destroys temporal alignment and collapses clone
         correlation below `clone_corr_threshold`.
    """
    _assert_paper_shadow_only(live=live)
    cap_dec = _quantize_weight(_to_exact_decimal(max_cluster_weight, "max_cluster_weight"))

    if sleeve_returns is None or raw_weights is None:
        fix_streams, fix_weights, _ = build_nov2026_clone_trap_fixture(n_days=70, seed=seed)
        streams_in: Dict[str, List[ForwardObservation]] = {k: list(v) for k, v in fix_streams.items()}
        weights_in: Mapping[str, Union[Decimal, float, int, str]] = (
            raw_weights if raw_weights is not None else fix_weights
        )
    else:
        streams_in = {str(k): list(v) for k, v in sleeve_returns.items()}
        weights_in = raw_weights

    all_arrivals = sorted(
        {
            obs.arrival_ts_ms
            for obs_list in streams_in.values()
            for obs in obs_list
            if isinstance(obs, ForwardObservation)
        }
    )
    if len(all_arrivals) < min_obs + 5:
        raise ValueError(f"Need at least {min_obs + 5} timestamps for lookahead proof, got {len(all_arrivals)}")

    if cutoff_ts_ms is None:
        cutoff_idx = max(min_obs + 2, len(all_arrivals) // 2)
        eff_cutoff = all_arrivals[cutoff_idx]
    else:
        _ensure_strict_int(cutoff_ts_ms, "cutoff_ts_ms", allow_zero=False)
        eff_cutoff = cutoff_ts_ms

    # Evaluate every prefix decision point from bar `min_obs - 1` through `eff_cutoff`
    prefix_arrivals = [t for t in all_arrivals if t <= eff_cutoff]
    if len(prefix_arrivals) < min_obs:
        raise ValueError("cutoff_ts_ms leaves fewer than min_obs observations in the prefix")
    eval_points = prefix_arrivals[min_obs - 1 :]

    rng = random.Random(seed)

    # Mutation 1: Row-permuted + distribution-perturbed future bars (> eff_cutoff)
    permuted_future: Dict[str, List[ForwardObservation]] = {}
    for sid, obs_list in sorted(streams_in.items()):
        past = [o for o in obs_list if o.arrival_ts_ms <= eff_cutoff]
        future = [o for o in obs_list if o.arrival_ts_ms > eff_cutoff]
        future_rets = [o.net_return for o in future]
        rng.shuffle(future_rets)
        mutated_fut: List[ForwardObservation] = []
        for idx, (o, r_shuf) in enumerate(zip(future, future_rets)):
            # Inject extreme shift + a NaN poison bar strictly in the future
            bad_ret = float("nan") if idx == 0 else (-8.5 * r_shuf + 0.17)
            mutated_fut.append(
                ForwardObservation(
                    stream_id=o.stream_id,
                    bar_open_ts_ms=o.bar_open_ts_ms,
                    event_ts_ms=o.event_ts_ms,
                    arrival_ts_ms=o.arrival_ts_ms,
                    net_return=bad_ret,
                    gross_return=None if math.isnan(bad_ret) else bad_ret + o.cost_return,
                    cost_return=o.cost_return,
                    exposure=o.exposure,
                    turnover=o.turnover,
                    clock_skew_ms=o.clock_skew_ms,
                    finalized=True,
                )
            )
        permuted_future[sid] = past + mutated_fut

    # Mutation 2: Adversarial future correlation flip (> eff_cutoff)
    adversarial_future: Dict[str, List[ForwardObservation]] = {}
    future_common_shock = [rng.gauss(0.0, 0.25) for _ in range(len(all_arrivals))]
    for sid, obs_list in sorted(streams_in.items()):
        past = [o for o in obs_list if o.arrival_ts_ms <= eff_cutoff]
        future = [o for o in obs_list if o.arrival_ts_ms > eff_cutoff]
        adv_fut: List[ForwardObservation] = []
        for idx, o in enumerate(future):
            # Force orthogonal sleeves to become 0.999 clones and decorrelate trend clones in future!
            if sid in CANONICAL_TREND_CLONE_CLUSTER:
                new_ret = rng.gauss(0.0, 0.18)
            else:
                new_ret = future_common_shock[idx % len(future_common_shock)] + rng.gauss(0.0, 1e-4)
            adv_fut.append(
                ForwardObservation(
                    stream_id=o.stream_id,
                    bar_open_ts_ms=o.bar_open_ts_ms,
                    event_ts_ms=o.event_ts_ms,
                    arrival_ts_ms=o.arrival_ts_ms,
                    net_return=new_ret,
                    gross_return=new_ret + o.cost_return,
                    cost_return=o.cost_return,
                    exposure=o.exposure,
                    turnover=o.turnover,
                    clock_skew_ms=o.clock_skew_ms,
                    finalized=True,
                )
            )
        adversarial_future[sid] = past + adv_fut

    base_sha, base_trace = _run_prefix_trace_sha256(
        streams_in,
        weights_in,
        eval_points,
        clone_corr_threshold=clone_corr_threshold,
        min_obs=min_obs,
        max_cluster_weight=cap_dec,
        allocation_mode=allocation_mode,
    )
    perm_sha, perm_trace = _run_prefix_trace_sha256(
        permuted_future,
        weights_in,
        eval_points,
        clone_corr_threshold=clone_corr_threshold,
        min_obs=min_obs,
        max_cluster_weight=cap_dec,
        allocation_mode=allocation_mode,
    )
    adv_sha, adv_trace = _run_prefix_trace_sha256(
        adversarial_future,
        weights_in,
        eval_points,
        clone_corr_threshold=clone_corr_threshold,
        min_obs=min_obs,
        max_cluster_weight=cap_dec,
        allocation_mode=allocation_mode,
    )

    mismatches = sum(
        1
        for b, p, a in zip(base_trace, perm_trace, adv_trace)
        if b != p or b != a
    )

    # Shuffled-label null control: independently permute return labels per sleeve on the prefix
    null_rng = random.Random(seed + 99991)
    shuffled_null_streams: Dict[str, List[ForwardObservation]] = {}
    for sid, obs_list in sorted(streams_in.items()):
        past = [o for o in obs_list if o.arrival_ts_ms <= eff_cutoff]
        rets = [o.net_return for o in past]
        null_rng.shuffle(rets)
        shuffled_null_streams[sid] = [
            ForwardObservation(
                stream_id=o.stream_id,
                bar_open_ts_ms=o.bar_open_ts_ms,
                event_ts_ms=o.event_ts_ms,
                arrival_ts_ms=o.arrival_ts_ms,
                net_return=r_shuf,
                gross_return=r_shuf + o.cost_return,
                cost_return=o.cost_return,
                exposure=o.exposure,
                turnover=o.turnover,
                clock_skew_ms=o.clock_skew_ms,
                finalized=True,
            )
            for o, r_shuf in zip(past, rets)
        ]

    null_det = detect_clone_clusters_causal(
        shuffled_null_streams,
        clone_corr_threshold=clone_corr_threshold,
        min_obs=min_obs,
        decision_ts_ms=eff_cutoff,
    )
    null_off_diag = [
        v
        for a, row in null_det.correlation_matrix.items()
        for b, v in row.items()
        if a < b and v is not None
    ]
    null_max_corr = max(null_off_diag) if null_off_diag else 0.0
    shuffled_null_passed = (len(null_det.clone_clusters) == 0) and (null_max_corr < clone_corr_threshold)

    passed = (
        mismatches == 0
        and base_sha == perm_sha == adv_sha
        and shuffled_null_passed
    )

    return LookaheadShufflingProofResult(
        passed=passed,
        cutoff_ts_ms=eff_cutoff,
        checked_prefix_points=len(eval_points),
        mismatches=mismatches,
        baseline_prefix_sha256=base_sha,
        permuted_future_prefix_sha256=perm_sha,
        adversarial_future_prefix_sha256=adv_sha,
        shuffled_null_passed=shuffled_null_passed,
        shuffled_null_max_clone_corr=_clean_float(null_max_corr, 6),
        shuffled_null_clone_cluster_count=len(null_det.clone_clusters),
    )


# ---------------------------------------------------------------------------
# End-to-End Deterministic Summary Builder (Offline Certification Preview)
# ---------------------------------------------------------------------------
def _build_synthetic_challenger_pair(
    challenger_id: str,
    control_id: str,
    *,
    n_days: int,
    start_epoch_ms: int,
    seed: int,
    challenger_edge_daily: float,
    control_edge_daily: float,
    challenger_vol: float,
    control_vol: float,
    shared_factor_weight: float,
    challenger_exposure: float = 1.0,
    control_exposure: float = 1.0,
    challenger_turnover: float = 0.25,
    control_turnover: float = 0.15,
) -> Tuple[NormalizedForwardStream, NormalizedForwardStream, int]:
    rng = random.Random(seed)
    base_cost = (
        DEFAULT_BASE_TAKER_FEE_BP + DEFAULT_BASE_HALF_SPREAD_BP + DEFAULT_BASE_SLIPPAGE_BP
    ) / 10_000.0
    chal_rows: List[ForwardObservation] = []
    ctrl_rows: List[ForwardObservation] = []
    for idx in range(n_days):
        bar_open = start_epoch_ms + idx * DAY_MS
        event_ts = bar_open + DAY_MS
        arrival_ts = event_ts + 60_000
        common = rng.gauss(0.0, 1.0)
        chal_idio = rng.gauss(0.0, 1.0)
        ctrl_idio = rng.gauss(0.0, 1.0)
        rem_w = math.sqrt(max(0.0, 1.0 - shared_factor_weight * shared_factor_weight))
        chal_gross = challenger_edge_daily + challenger_vol * (
            shared_factor_weight * common + rem_w * chal_idio
        )
        ctrl_gross = (
            0.0
            if control_exposure == 0.0
            else (
                control_edge_daily
                + control_vol * (shared_factor_weight * common + rem_w * ctrl_idio)
            )
        )
        chal_cost = base_cost * challenger_turnover
        ctrl_cost = 0.0 if control_exposure == 0.0 else base_cost * control_turnover
        chal_rows.append(
            ForwardObservation(
                stream_id=challenger_id,
                bar_open_ts_ms=bar_open,
                event_ts_ms=event_ts,
                arrival_ts_ms=arrival_ts,
                gross_return=chal_gross,
                cost_return=chal_cost,
                net_return=chal_gross - chal_cost,
                exposure=challenger_exposure,
                turnover=challenger_turnover,
                clock_skew_ms=100,
                finalized=True,
            )
        )
        ctrl_rows.append(
            ForwardObservation(
                stream_id=control_id,
                bar_open_ts_ms=bar_open,
                event_ts_ms=event_ts,
                arrival_ts_ms=arrival_ts,
                gross_return=ctrl_gross,
                cost_return=ctrl_cost,
                net_return=ctrl_gross - ctrl_cost,
                exposure=control_exposure,
                turnover=control_turnover,
                clock_skew_ms=100,
                finalized=True,
            )
        )
    decision_ts = start_epoch_ms + n_days * DAY_MS + 120_000
    chal_stream = normalize_legacy_forward_stream(
        challenger_id,
        chal_rows,
        decision_ts_ms=decision_ts,
        matched_control_id=control_id,
        provenance_tier=PREVIEW_PROVENANCE_TIER,
    )
    ctrl_stream = normalize_legacy_forward_stream(
        control_id,
        ctrl_rows,
        decision_ts_ms=decision_ts,
        matched_control_id=control_id,
        provenance_tier=PREVIEW_PROVENANCE_TIER,
    )
    return chal_stream, ctrl_stream, decision_ts


def build_legacy_challenger_bridge_summary(
    *,
    decision_ts_ms: Optional[int] = None,
    clone_corr_threshold: float = DEFAULT_CLONE_CORR_THRESHOLD,
    max_cluster_weight: Union[Decimal, float, int, str] = DEFAULT_MAX_CLUSTER_WEIGHT,
    live: bool = False,
) -> Dict[str, Any]:
    """Build deterministic offline certification summary reproducing Archaeology Rank #10.

    Demonstrates:
      1. Exact 0.99-correlated 4-clone trend cluster (`bayes_band`,
         `chassis_robot_breakout`, `chassis_refined_gold`, `trend`) collapsing
         from naive 80% (`4 x 20%`) safely down to `<= 20%` single bucket cap
         under BOTH `canonical_winner` and `equal_split` modes in exact Decimal.
      2. Raw Naive ENB vs Post-Clone-Guard True ENB via Jacobi eigendecomposition.
      3. Bit-for-bit Lookahead Shuffling Proof (`prefix_sha256` invariance +
         shuffled-label null control).
      4. Paired immutable SHA-256 legacy challenger vs matched control bridge
         evaluations (`whale_exit` vs `C281`, `llm_desk` vs abstention,
         `macro_shadow` vs `C33`, `bayes_band` vs `C283` clone-guarded bucket,
         `core_turbo_30` vs `hl_core` 1x carry).
    """
    _assert_paper_shadow_only(live=live)
    cap_dec = _quantize_weight(_to_exact_decimal(max_cluster_weight, "max_cluster_weight"))

    streams, naive_weights, fixture_decision_ts = build_nov2026_clone_trap_fixture()
    eff_ts = fixture_decision_ts if decision_ts_ms is None else _ensure_strict_int(
        decision_ts_ms, "decision_ts_ms", allow_zero=False
    )

    detection = detect_clone_clusters_causal(
        streams,
        clone_corr_threshold=clone_corr_threshold,
        min_obs=DEFAULT_MIN_OBS,
        rolling_window=DEFAULT_ROLLING_WINDOW,
        decision_ts_ms=eff_ts,
    )
    alloc_canonical = apply_clone_guard_bucket_caps(
        naive_weights,
        detection,
        max_cluster_weight=cap_dec,
        allocation_mode="canonical_winner",
    )
    alloc_equal = apply_clone_guard_bucket_caps(
        naive_weights,
        detection,
        max_cluster_weight=cap_dec,
        allocation_mode="equal_split",
    )

    trend_naive_sum = _quantize_weight(
        sum((abs(naive_weights[m]) for m in CANONICAL_TREND_CLONE_CLUSTER), DEC_ZERO)
    )
    trend_canonical_sum = _quantize_weight(
        sum((abs(alloc_canonical.guarded_weights[m]) for m in CANONICAL_TREND_CLONE_CLUSTER), DEC_ZERO)
    )
    trend_equal_sum = _quantize_weight(
        sum((abs(alloc_equal.guarded_weights[m]) for m in CANONICAL_TREND_CLONE_CLUSTER), DEC_ZERO)
    )

    proof = run_lookahead_shuffling_proof(
        streams,
        naive_weights,
        clone_corr_threshold=clone_corr_threshold,
        min_obs=DEFAULT_MIN_OBS,
        max_cluster_weight=cap_dec,
        allocation_mode="canonical_winner",
    )

    # Representative paired legacy challenger vs matched control evaluations
    pair_evals: List[Dict[str, Any]] = []

    # 1. chassis_robot_breakout vs c283_clone_guarded_trend_bucket (exact C283 clone trap!)
    chassis_norm = normalize_legacy_forward_stream(
        "chassis_robot_breakout",
        streams["chassis_robot_breakout"],
        decision_ts_ms=eff_ts,
        matched_control_id="c283_clone_guarded_trend_bucket",
        provenance_tier=PREVIEW_PROVENANCE_TIER,
    )
    trend_ctrl_obs = [
        ForwardObservation(
            stream_id="c283_clone_guarded_trend_bucket",
            bar_open_ts_ms=o.bar_open_ts_ms,
            event_ts_ms=o.event_ts_ms,
            arrival_ts_ms=o.arrival_ts_ms,
            net_return=o.net_return,
            gross_return=o.gross_return,
            cost_return=o.cost_return,
            exposure=o.exposure,
            turnover=o.turnover,
            clock_skew_ms=o.clock_skew_ms,
            finalized=o.finalized,
            bar_duration_ms=o.bar_duration_ms,
        )
        for o in streams["trend"]
    ]
    trend_ctrl_norm = normalize_legacy_forward_stream(
        "c283_clone_guarded_trend_bucket",
        trend_ctrl_obs,
        decision_ts_ms=eff_ts,
        matched_control_id="c283_clone_guarded_trend_bucket",
        provenance_tier=PREVIEW_PROVENANCE_TIER,
    )
    pair_evals.append(
        evaluate_legacy_challenger_vs_control(
            chassis_norm,
            trend_ctrl_norm,
            decision_ts_ms=eff_ts,
            clone_corr_threshold=clone_corr_threshold,
        ).to_dict()
    )

    # 1b. bayes_band vs c283_clone_guarded_trend_bucket
    bayes_norm = normalize_legacy_forward_stream(
        "bayes_band",
        streams["bayes_band"],
        decision_ts_ms=eff_ts,
        matched_control_id="c283_clone_guarded_trend_bucket",
        provenance_tier=PREVIEW_PROVENANCE_TIER,
    )
    pair_evals.append(
        evaluate_legacy_challenger_vs_control(
            bayes_norm,
            trend_ctrl_norm,
            decision_ts_ms=eff_ts,
            clone_corr_threshold=clone_corr_threshold,
        ).to_dict()
    )

    # 2. whale_exit vs C281 half-cut control (thin 40-bar forward sample -> INSUFFICIENT_FORWARD_EVIDENCE)
    w_chal, w_ctrl, w_ts = _build_synthetic_challenger_pair(
        "whale_exit",
        "c281_half_cut_control",
        n_days=40,
        start_epoch_ms=NOV2026_START_EPOCH_MS + 30 * DAY_MS,
        seed=28101,
        challenger_edge_daily=0.0012,
        control_edge_daily=0.0005,
        challenger_vol=0.008,
        control_vol=0.009,
        shared_factor_weight=0.65,
    )
    pair_evals.append(
        evaluate_legacy_challenger_vs_control(w_chal, w_ctrl, decision_ts_ms=w_ts).to_dict()
    )

    # 3. llm_desk vs abstention control (zero-exposure baseline)
    l_chal, l_ctrl, l_ts = _build_synthetic_challenger_pair(
        "llm_desk",
        "llm_abstention_control",
        n_days=65,
        start_epoch_ms=NOV2026_START_EPOCH_MS + 5 * DAY_MS,
        seed=28201,
        challenger_edge_daily=0.0003,
        control_edge_daily=0.0,
        challenger_vol=0.011,
        control_vol=0.0,
        shared_factor_weight=0.0,
        challenger_exposure=0.5,
        control_exposure=0.0,
        challenger_turnover=0.45,
        control_turnover=0.0,
    )
    pair_evals.append(
        evaluate_legacy_challenger_vs_control(l_chal, l_ctrl, decision_ts_ms=l_ts).to_dict()
    )

    # 4. macro_shadow vs C33 control
    m_chal, m_ctrl, m_ts = _build_synthetic_challenger_pair(
        "macro_shadow",
        "c33_macro_control",
        n_days=65,
        start_epoch_ms=NOV2026_START_EPOCH_MS + 5 * DAY_MS,
        seed=3301,
        challenger_edge_daily=0.0004,
        control_edge_daily=0.00045,
        challenger_vol=0.009,
        control_vol=0.0085,
        shared_factor_weight=0.72,
    )
    pair_evals.append(
        evaluate_legacy_challenger_vs_control(m_chal, m_ctrl, decision_ts_ms=m_ts).to_dict()
    )

    # 5. core_turbo_30 vs hl_core 1x carry control
    t_chal, t_ctrl, t_ts = _build_synthetic_challenger_pair(
        "core_turbo_30",
        "hl_core_1x_carry_control",
        n_days=65,
        start_epoch_ms=NOV2026_START_EPOCH_MS + 5 * DAY_MS,
        seed=7701,
        challenger_edge_daily=0.0030,
        control_edge_daily=0.0012,
        challenger_vol=0.015,
        control_vol=0.007,
        shared_factor_weight=0.92,
        challenger_exposure=2.0,
        control_exposure=1.0,
        challenger_turnover=0.32,
        control_turnover=0.14,
    )
    pair_evals.append(
        evaluate_legacy_challenger_vs_control(t_chal, t_ctrl, decision_ts_ms=t_ts).to_dict()
    )

    body: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "engine_id": ENGINE_ID,
        "engine_version": ENGINE_VERSION,
        "archaeology_rank": 10,
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
        "advisory_only": ADVISORY_ONLY,
        "candidate_status": CANDIDATE_STATUS,
        "provenance_tier": PREVIEW_PROVENANCE_TIER,
        "is_live_data": False,
        "live_claims": False,
        "decision_ts_ms": eff_ts,
        "clone_trap_reproduction": {
            "window_label": "9-19 Nov 2026 (plus 60d causal history)",
            "trend_clone_members": list(CANONICAL_TREND_CLONE_CLUSTER),
            "naive_trend_bucket_weight": str(trend_naive_sum),
            "post_guard_canonical_trend_bucket_weight": str(trend_canonical_sum),
            "post_guard_equal_split_trend_bucket_weight": str(trend_equal_sum),
            "max_cluster_weight_cap": str(cap_dec),
            "raw_naive_enb": alloc_canonical.raw_naive_enb,
            "true_enb_canonical": alloc_canonical.true_enb,
            "true_enb_equal_split": alloc_equal.true_enb,
            "enb_gain_canonical": alloc_canonical.enb_gain,
            "enb_gain_equal_split": alloc_equal.enb_gain,
        },
        "clone_cluster_detection": detection.to_dict(),
        "clone_guard_allocation_canonical": alloc_canonical.to_dict(),
        "clone_guard_allocation_equal_split": alloc_equal.to_dict(),
        "lookahead_shuffling_proof": proof.to_dict(),
        "legacy_challenger_evaluations": pair_evals,
        "canonical_legacy_stream_registry": {
            k: v.to_dict() for k, v in sorted(CANONICAL_LEGACY_STREAMS.items())
        },
    }
    body["summary_sha256"] = _sha256_canonical(EVIDENCE_DOMAIN_TAG, body)
    return to_json_safe(body)
