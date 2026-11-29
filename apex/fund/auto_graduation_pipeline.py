"""APEX Wave 15 System Engine #2 — Automated Strategy Graduation, Live-Decay Sentinel
& Capital Promotion Pipeline.

================================================================================
FORMAL MATHEMATICAL & GOVERNANCE SPECIFICATION (docs/GROUND_TRUTH.md §0, §2, §4, §5, §6)
================================================================================

0. Constitutional Safety Posture & Execution Boundary
   - Pure Python standard library ONLY (`dataclasses`, `datetime`, `decimal`,
     `enum`, `hashlib`, `json`, `math`, `typing`). Zero third-party packages,
     zero network I/O, zero disk writes, zero wall-clock `datetime.now()` calls,
     zero exchange connectors, zero signing, zero secret reads.
   - Hard execution guard:
       * `EXECUTION_MODE     = "PAPER_SHADOW_ONLY"`
       * `PAPER_SHADOW_ONLY  = True`
       * `LIVE_ORDER_CAPABLE = False`
       * Passing `live=True` to ANY public entry point raises `PermissionError`
         fail-closed.
   - Passing offline certification, forward marathon, testnet verification, or
     graduation board evaluation NEVER arms `state/mainnet/ARMED`, NEVER submits
     orders, and NEVER raises real-money capital caps on its own.
   - All USD capital allocations and ramp caps use exact `decimal.Decimal`
     arithmetic quantized to cents (`Decimal("0.01")`) with `ROUND_HALF_UP`.
   - All serialized JSON outputs satisfy strict RFC-8259 (`allow_nan=False`) with
     `-0.0` normalized to `0.0` and recursive `assert_no_secrets` enforcement.

1. Strict 7-Stage Institutional Strategy Lifecycle
   Every APEX strategy across all 80+ engines occupies exactly one lifecycle stage:

       RESEARCH
         -> OFFLINE_CERTIFIED
         -> PAPER_MARATHON
         -> TESTNET_VERIFIED
         -> STAGED_MAINNET_CANDIDATE
         -> LIVE_ALLOCATED
       (Any active stage or corrupted telemetry -> DECAY_QUARANTINED)

   Transitions are single-step (no stage-skipping) and emit one of four
   deterministic governance decisions:
       `PROMOTE` | `HOLD` | `DEMOTE_QUARANTINE` | `AWAITING_OWNER_SIGNOFF`

   5-Tier Provenance Alignment (AGENTS.md §3):
     - `RESEARCH`, `OFFLINE_CERTIFIED`  -> `OFFLINE_CERTIFICATION_PREVIEW`
     - `PAPER_MARATHON`                 -> `PAPER_SHADOW_ONLY`
     - `TESTNET_VERIFIED`               -> `TESTNET_DEMO`
     - `STAGED_MAINNET_CANDIDATE`       -> `PAPER_SHADOW_ONLY` (human-gated)
     - `LIVE_ALLOCATED`                 -> `PAPER_SHADOW_ONLY` (advisory cap
                                           recommendation; actual mainnet
                                           execution remains separately gated
                                           on `state/mainnet/ARMED`)
     - `DECAY_QUARANTINED`              -> `PAPER_SHADOW_ONLY` (quarantined)

2. Hard Non-Bypassable Promotion Rules
   (a) `RESEARCH -> OFFLINE_CERTIFIED`:
         - `lookahead_shuffling_passed is True`
         - `cost_2x_net_sharpe >= 0.50`
         - `0.0 <= pbo < 0.50`
         - `crises_survived == 7` (all 7 mandatory crypto crises: 2020-03,
           2021-05, 2022-05, 2022-11, 2023-03, 2024-08, 2025-10)
         - `security_audit_passed is True` (7/7 static security audit)
   (b) `OFFLINE_CERTIFIED -> PAPER_MARATHON`:
         - `fee_model_explicit is True` (no mid fills; explicit spread + fee + slip)
         - `paper_runner_attached is True`
   (c) `PAPER_MARATHON -> TESTNET_VERIFIED`:
         - `forward_days >= 14`
         - `forward_trades >= 20`
         - `0.0 <= live_vs_backtest_slippage_ratio <= 2.0`
         - `forward_sharpe >= 0.50`
         - `0.0 <= max_dd_pct <= dd_limit`
   (d) `TESTNET_VERIFIED -> STAGED_MAINNET_CANDIDATE`:
         - `testnet_days >= 14`
         - `reconciliation_breaks == 0`
         - `fee_schedule_verified is True` (explicitly blocks unverified venue
           fee schedules per `docs/GROUND_TRUTH.md` §1.1-1.2 & `apex/venue_profiles.py`)
         - `forward_days >= 28` (4 empirical forward weeks)
         Note: Reaching `STAGED_MAINNET_CANDIDATE` with `owner_signed_approval=False`
         returns decision `AWAITING_OWNER_SIGNOFF` and `live_capital_usd = Decimal("0.00")`.
   (e) `STAGED_MAINNET_CANDIDATE -> LIVE_ALLOCATED` (HUMAN-GATED HARD WALL):
         - Strictly IMPOSSIBLE unless ALL prerequisites hold (`testnet_days >= 14`,
           `reconciliation_breaks == 0`, `fee_schedule_verified is True`,
           `forward_days >= 28`, decay sentinel healthy) AND:
             * `owner_signed_approval is True`
             * `owner_approved_cap_usd > Decimal("0.00")`
         - Automated graduation can NEVER arm mainnet or raise real-money caps
           above `owner_approved_cap_usd`.

3. Staged Mainnet Capital Ramp Ladder & Exact Decimal Conservation
   Empirical forward weeks `W = floor(forward_days / 7)` map to APEX's milestone
   horizons (aligned with `docs/GROUND_TRUTH.md` §3 `28 / 56 / 112 / 182` days
   and §4 `$5,000` initial `HARD_CAP_USD`):
       - `W <  4` (`forward_days <  28`): `$0.00`
       - `4 <= W <  8` (`28..55`  days) : `$5,000.00`
       - `8 <= W < 16` (`56..111` days) : `$25,000.00`
       - `16 <= W < 26` (`112..181` days): `$50,000.00`
       - `W >= 26` (`>= 182` days)      : `$205,000.00`

   For any strategy NOT in `LIVE_ALLOCATED`:
       `live_capital_usd = recommended_usd_cap = Decimal("0.00")`,
       `recommended_weight_cap = 0.0`.

   For an owner-approved `LIVE_ALLOCATED` strategy `i`:
       `cap_i = min(staged_ramp_cap_usd(forward_days_i), owner_approved_cap_usd_i)`
   Inside `run_graduation_board(records, total_capital_usd, max_single_sleeve_weight)`:
       `sleeve_cap = round_half_up(total_capital_usd * max_single_sleeve_weight)`
       `pre_i = min(cap_i, sleeve_cap, total_capital_usd)`
   If `sum_i pre_i > total_capital_usd`, pro-rata scaling with `ROUND_HALF_UP` to
   cents and deterministic 1-cent overshoot shaving guarantees exact conservation:
       `sum_i allocated_i + unallocated_reserve_usd == total_capital_usd`
       `0 <= allocated_i <= pre_i <= owner_approved_cap_usd_i` for every `i`.

4. Real-Time Strictly Causal Live-Decay Quarantine Sentinel
   Evaluated strictly causally on daily open-labelled UTC return bars `r_0, ..., r_{T-1}`
   (bar `t` uses ONLY `0 .. t`, zero future lookahead, bit-for-bit `prefix_sha256`
   invariant under arbitrary mutations/permutations of bars `> t`):

   - Clock & Freshness Fail-Closed Gates (`docs/GROUND_TRUTH.md` §0.2, §2, §6.1):
       * `event_ts_ms <= arrival_ts_ms <= decision_ts_ms` (if provided)
       * `0 <= data_age_hours <= 48.0`
       * `|clock_skew_s| <= 5.0`
       * Any `NaN`, `±Inf`, or bool-as-number at step `t` immediately triggers
         fail-closed quarantine from bar `t` onward while preserving bit-exact
         causal outputs for bars `< t`.
   - Causal Bayesian-Shrunk Predictive Volatility (`F_{t-1}`-measurable):
       `sigma_t = max(sqrt((n_0 * sigma_0^2 + M_{2,t-1}) / (n_0 + n_{t-1})), sigma_min)`
     where `(n_{t-1}, mu_{t-1}, M_{2,t-1})` are Welford running sufficient statistics
     updated AFTER scoring bar `t`.
   - Standardized Return & Page (1954) / Page-Hinkley Downward Sharpe-Decay CUSUM:
       `theta_0 = expected_sharpe / sqrt(365)`
       `z_t     = clip(r_t / sigma_t, -8.0, 6.0)`
       `d_t     = (theta_0 - cusum_slack) - z_t`
       `S_t     = max(0.0, S_{t-1} + d_t)  ==  U_t - min_{0 <= s <= t} U_s`
     where `U_t = sum_{s=0}^t d_s` and `U_{-1} = 0`. Breach when `S_t >= cusum_threshold`.
   - Causal Compounded Drawdown Breach:
       `E_t = E_{t-1} * (1 + r_t)` (with `E_{-1} = 1.0`; `1 + r_t <= 0` => `D_t = 1.0`)
       `D_t = 1.0 - E_t / max_{0 <= s <= t} E_s`
     Breach when `D_t > dd_limit`.
   - Slippage-Drift Detector:
       `slippage_ratio = realized_slippage_bps / modeled_slippage_bps`
     Breach when `slippage_ratio > 2.5` (or `modeled_slippage_bps == 0 < realized_slippage_bps`).
   - Any breach immediately demotes the strategy to `DECAY_QUARANTINED` with
     `recommended_weight = 0.0` and `recommended_cap_usd = Decimal("0.00")`.
================================================================================
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN, ROUND_HALF_UP
from enum import Enum
import hashlib
import hmac
import json
import math
import random
import re
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union
from apex.trials import REGISTRY_TRIALS

# ---------------------------------------------------------------------------
# Constitutional Safety & Domain Constants
# ---------------------------------------------------------------------------
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
live_order_capable: bool = False

SCHEMA_VERSION: str = "APEX_WAVE15_AUTO_GRADUATION_V1"
DOMAIN_TAG: str = "APEX_WAVE15_AUTO_GRADUATION_PIPELINE_V1"
PROVENANCE_OFFLINE_PREVIEW: str = "OFFLINE_CERTIFICATION_PREVIEW"
PROVENANCE_PAPER_SHADOW: str = "PAPER_SHADOW_ONLY"
PROVENANCE_TESTNET_DEMO: str = "TESTNET_DEMO"
PROVENANCE_LIVE_FORWARD_ON_DISK: str = "LIVE_FORWARD_ON_DISK"

FIRM_REGISTRY_TRIALS: int = REGISTRY_TRIALS  # read-only mirror of apex/trials.py
FIRM_SR_SD: float = 0.91         # docs/GROUND_TRUTH.md §5
DAYS_PER_YEAR: float = 365.0

# Hard Non-Bypassable Promotion Thresholds
REQUIRED_CRISES_SURVIVED: int = 7
MIN_RESEARCH_COST_2X_SHARPE: float = 0.50
MAX_RESEARCH_PBO: float = 0.50
MIN_RESEARCH_DSR: float = 0.90
DEFAULT_OFFLINE_CERT_VERSION: str = "APEX_WAVE11_BENCHMARK_CERT_V1"
DEFAULT_AS_OF_UTC: str = "2026-11-22T00:00:00Z"
DEFAULT_SIM_DECISION_TS_MS: int = 1_795_305_600_000  # 2026-11-22T00:00:00Z
DEFAULT_SIM_EVENT_TS_MS: int = 1_795_305_000_000     # 10m before decision_ts_ms
DEFAULT_SIM_ARRIVAL_TS_MS: int = 1_795_305_000_500   # +500ms causal arrival latency
DEFAULT_SIM_EXPIRES_AT_UTC: str = "2026-12-22T00:00:00Z"

MIN_PAPER_FORWARD_DAYS: int = 14
MIN_PAPER_FORWARD_TRADES: int = 20
MAX_PAPER_SLIPPAGE_RATIO: float = 2.0
MIN_PAPER_FORWARD_SHARPE: float = 0.50

MIN_TESTNET_DAYS: int = 14
MIN_STAGED_FORWARD_DAYS: int = 28

# Real-Time Live-Decay Sentinel Defaults
DEFAULT_DD_LIMIT: float = 0.10                    # 10% mainnet stop (GROUND_TRUTH §4)
MAX_SLIPPAGE_DRIFT_QUARANTINE_MULT: float = 2.5   # realized > 2.5x modeled -> quarantine
DEFAULT_CUSUM_SLACK: float = 0.15                 # Page-Hinkley / CUSUM allowance delta
DEFAULT_CUSUM_THRESHOLD: float = 8.0              # Page-Hinkley / CUSUM trigger threshold h
DEFAULT_PRIOR_DAILY_VOL: float = 0.01             # 1% daily (~19.1% ann) Bayesian prior vol
DEFAULT_PRIOR_OBS: int = 10                       # Bayesian prior pseudo-observations
DEFAULT_ROLLING_WINDOW: int = 20                  # Strictly causal diagnostic Sharpe window
MAX_DATA_AGE_HOURS: float = 48.0                  # GROUND_TRUTH §2 max daily target age
MAX_CLOCK_SKEW_S: float = 5.0                     # AGENTS.md §1/§4 max clock skew
MIN_DAILY_VOL: float = 1e-4                       # 1 bp floor to avoid zero-division
MAX_FINITE_RATIO: float = 100.0
_Z_CLIP_LOW: float = -8.0
_Z_CLIP_HIGH: float = 6.0

# Exact Decimal Constants
DecimalLike = Union[Decimal, int, str, float]
_ZERO: Decimal = Decimal("0.00")
_CENT: Decimal = Decimal("0.01")
_ONE: Decimal = Decimal("1")
DEFAULT_TOTAL_CAPITAL_USD: Decimal = Decimal("200000.00")
DEFAULT_MAX_SINGLE_SLEEVE_WEIGHT: Decimal = Decimal("0.20")  # AGENTS.md §1 Pillar 6 (<= 20%)

# Staged Mainnet Capital Ramp Tiers (completed forward weeks -> exact Decimal USD cap)
# Matches GROUND_TRUTH.md §3 milestones (28/56/112/182 days = 4/8/16/26 weeks)
# and §4 initial pilot HARD_CAP_USD ($5,000).
STAGED_RAMP_TIERS: Tuple[Tuple[int, Decimal], ...] = (
    (4, Decimal("5000.00")),
    (8, Decimal("25000.00")),
    (16, Decimal("50000.00")),
    (26, Decimal("205000.00")),
)

_FORBIDDEN_SECRET_KEYS = frozenset(
    {
        "api_key",
        "apikey",
        "secret",
        "api_secret",
        "secret_key",
        "private_key",
        "signing_key",
        "mnemonic",
        "seed_phrase",
        "password",
        "bearer",
        "access_token",
    }
)


# ---------------------------------------------------------------------------
# Lifecycle Stage & Governance Decision Enums
# ---------------------------------------------------------------------------
class GraduationStage(str, Enum):
    """Strict 7-stage institutional strategy lifecycle across APEX engines."""

    RESEARCH = "RESEARCH"
    OFFLINE_CERTIFIED = "OFFLINE_CERTIFIED"
    PAPER_MARATHON = "PAPER_MARATHON"
    TESTNET_VERIFIED = "TESTNET_VERIFIED"
    STAGED_MAINNET_CANDIDATE = "STAGED_MAINNET_CANDIDATE"
    LIVE_ALLOCATED = "LIVE_ALLOCATED"
    DECAY_QUARANTINED = "DECAY_QUARANTINED"


class GraduationDecision(str, Enum):
    """Deterministic gate-evaluation governance outcome."""

    PROMOTE = "PROMOTE"
    HOLD = "HOLD"
    DEMOTE_QUARANTINE = "DEMOTE_QUARANTINE"
    AWAITING_OWNER_SIGNOFF = "AWAITING_OWNER_SIGNOFF"


LIFECYCLE_STAGE_ORDER: Tuple[GraduationStage, ...] = (
    GraduationStage.RESEARCH,
    GraduationStage.OFFLINE_CERTIFIED,
    GraduationStage.PAPER_MARATHON,
    GraduationStage.TESTNET_VERIFIED,
    GraduationStage.STAGED_MAINNET_CANDIDATE,
    GraduationStage.LIVE_ALLOCATED,
    GraduationStage.DECAY_QUARANTINED,
)

ACTIVE_FORWARD_STAGES = frozenset(
    {
        GraduationStage.PAPER_MARATHON,
        GraduationStage.TESTNET_VERIFIED,
        GraduationStage.STAGED_MAINNET_CANDIDATE,
        GraduationStage.LIVE_ALLOCATED,
    }
)

STAGE_SHADOW_WEIGHT_CAPS: Mapping[GraduationStage, float] = {
    GraduationStage.RESEARCH: 0.00,
    GraduationStage.OFFLINE_CERTIFIED: 0.00,
    GraduationStage.PAPER_MARATHON: 0.05,
    GraduationStage.TESTNET_VERIFIED: 0.10,
    GraduationStage.STAGED_MAINNET_CANDIDATE: 0.15,
    GraduationStage.LIVE_ALLOCATED: 0.20,
    GraduationStage.DECAY_QUARANTINED: 0.00,
}

STAGE_PROVENANCE_TIER: Mapping[GraduationStage, str] = {
    GraduationStage.RESEARCH: PROVENANCE_OFFLINE_PREVIEW,
    GraduationStage.OFFLINE_CERTIFIED: PROVENANCE_OFFLINE_PREVIEW,
    GraduationStage.PAPER_MARATHON: PROVENANCE_PAPER_SHADOW,
    GraduationStage.TESTNET_VERIFIED: PROVENANCE_TESTNET_DEMO,
    GraduationStage.STAGED_MAINNET_CANDIDATE: PROVENANCE_PAPER_SHADOW,
    GraduationStage.LIVE_ALLOCATED: PROVENANCE_PAPER_SHADOW,
    GraduationStage.DECAY_QUARANTINED: PROVENANCE_PAPER_SHADOW,
}


# ---------------------------------------------------------------------------
# Constitutional Guards, Finite Math, Exact Decimal & RFC-8259 Helpers
# ---------------------------------------------------------------------------
def assert_paper_shadow_only(*, live: bool = False) -> None:
    """Fail-closed constitutional guard rejecting any live execution attempt."""
    if not isinstance(live, bool) or live is not False:
        raise PermissionError(
            "PAPER_SHADOW_ONLY boundary enforced: auto_graduation_pipeline has "
            "LIVE_ORDER_CAPABLE=False and cannot arm mainnet or execute live orders."
        )


def _is_finite_real(val: Any) -> bool:
    """Return True strictly for non-bool finite numbers (int, float, Decimal)."""
    if isinstance(val, bool) or val is None:
        return False
    if isinstance(val, Decimal):
        return val.is_finite()
    if isinstance(val, (int, float)):
        return math.isfinite(float(val))
    return False


def _is_strict_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _clean_float(val: float, digits: Optional[int] = None) -> float:
    x = float(val)
    if not math.isfinite(x):
        raise ValueError(f"non-finite float encountered: {val!r}")
    if abs(x) < 1e-15:
        x = 0.0
    if digits is not None:
        x = round(x, digits)
        if abs(x) < 1e-15:
            x = 0.0
    return x


def _q_usd(val: Decimal) -> Decimal:
    """Quantize a finite Decimal to USD cents using exact ROUND_HALF_UP."""
    if not val.is_finite():
        raise ValueError(f"cannot quantize non-finite Decimal: {val!r}")
    try:
        q = val.quantize(_CENT, rounding=ROUND_HALF_UP)
    except InvalidOperation as exc:
        raise ValueError(f"USD Decimal out of quantizable range: {val!r}") from exc
    return _ZERO if q == _ZERO else q


def _fmt_usd(val: Decimal) -> str:
    """Format an exact cent-quantized USD Decimal without scientific notation or -0.00."""
    q = _q_usd(val)
    return f"{q:.2f}"


def _parse_usd_decimal(val: Any, name: str, *, allow_zero: bool = True) -> Decimal:
    """Strictly parse a finite, non-negative USD amount into cent-quantized Decimal."""
    if isinstance(val, bool) or val is None:
        raise ValueError(f"{name} must be a finite numeric USD amount, got {val!r}")
    if isinstance(val, Decimal):
        if not val.is_finite():
            raise ValueError(f"{name} must be finite, got {val!r}")
        dec = val
    elif isinstance(val, int):
        dec = Decimal(val)
    elif isinstance(val, float):
        if not math.isfinite(val):
            raise ValueError(f"{name} must be finite, got {val!r}")
        dec = Decimal(str(val))
    elif isinstance(val, str):
        text = val.strip()
        if not text:
            raise ValueError(f"{name} cannot be empty")
        try:
            dec = Decimal(text)
        except InvalidOperation as exc:
            raise ValueError(f"invalid decimal for {name}: {val!r}") from exc
        if not dec.is_finite():
            raise ValueError(f"{name} must be finite, got {val!r}")
    else:
        raise TypeError(f"{name} must be Decimal, int, float, or numeric str, got {type(val).__name__}")

    if allow_zero:
        if dec < Decimal("0"):
            raise ValueError(f"{name} must be >= 0, got {dec}")
    else:
        if dec <= Decimal("0"):
            raise ValueError(f"{name} must be > 0, got {dec}")
    return _q_usd(dec)


def _try_parse_telemetry_usd(val: Any) -> Tuple[Optional[Decimal], bool]:
    """Parse record USD telemetry without crashing; returns (Decimal|None, is_valid)."""
    if isinstance(val, bool) or val is None:
        return None, False
    try:
        dec = _parse_usd_decimal(val, "owner_approved_cap_usd", allow_zero=True)
    except (TypeError, ValueError):
        return None, False
    return dec, True


def _parse_weight_decimal(val: Any, name: str) -> Decimal:
    if isinstance(val, bool) or val is None:
        raise ValueError(f"{name} must be a finite weight in (0, 1], got {val!r}")
    try:
        if isinstance(val, Decimal):
            dec = val
        elif isinstance(val, (int, float)):
            if not math.isfinite(float(val)):
                raise ValueError(f"{name} must be finite, got {val!r}")
            dec = Decimal(str(val))
        elif isinstance(val, str):
            dec = Decimal(val.strip())
        else:
            raise TypeError(f"{name} must be numeric, got {type(val).__name__}")
    except InvalidOperation as exc:
        raise ValueError(f"invalid decimal for {name}: {val!r}") from exc
    if not dec.is_finite() or dec <= Decimal("0") or dec > _ONE:
        raise ValueError(f"{name} must be in (0, 1], got {val!r}")
    return dec


def _parse_stage(val: Union[GraduationStage, str]) -> GraduationStage:
    if isinstance(val, GraduationStage):
        return val
    if isinstance(val, str):
        key = val.strip().upper()
        try:
            return GraduationStage(key)
        except ValueError as exc:
            valid = ", ".join(s.value for s in LIFECYCLE_STAGE_ORDER)
            raise ValueError(f"unknown GraduationStage {val!r}; expected one of: {valid}") from exc
    raise TypeError(f"current_stage must be GraduationStage or str, got {type(val).__name__}")


def _validate_utc_iso(ts: str, name: str = "as_of_utc") -> str:
    if not isinstance(ts, str) or not ts.strip():
        raise ValueError(f"{name} must be a non-empty UTC ISO-8601 string")
    text = ts.strip()
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"invalid ISO-8601 timestamp for {name}: {ts!r}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_utc_iso_dt(ts: Any) -> Optional[datetime]:
    """Parse an ISO-8601 UTC timestamp string into an aware UTC datetime, or None if invalid."""
    if not isinstance(ts, str) or not ts.strip():
        return None
    text = ts.strip()
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _epoch_ms_to_utc_dt(ts_ms: Any) -> Optional[datetime]:
    """Convert a strict positive UTC epoch millisecond int to aware UTC datetime, or None."""
    if not _is_strict_int(ts_ms) or int(ts_ms) <= 0:
        return None
    try:
        return datetime.fromtimestamp(int(ts_ms) / 1000.0, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def _utc_dt_to_epoch_ms(dt: datetime) -> int:
    """Convert an aware or naive UTC datetime to exact integer UTC epoch milliseconds."""
    utc_dt = dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    delta = utc_dt - datetime(1970, 1, 1, tzinfo=timezone.utc)
    return (delta.days * 86_400 + delta.seconds) * 1_000 + (delta.microseconds // 1_000)


def _assert_no_secrets(obj: Any, path: str = "$") -> None:
    """Recursively ensure no credential-like keys ever appear in emitted payloads."""
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            key_l = str(k).strip().lower()
            if key_l in _FORBIDDEN_SECRET_KEYS:
                raise ValueError(f"forbidden secret key {k!r} at {path}")
            _assert_no_secrets(v, f"{path}.{k}")
    elif isinstance(obj, (list, tuple)):
        for idx, item in enumerate(obj):
            _assert_no_secrets(item, f"{path}[{idx}]")


def _sanitize_json(obj: Any) -> Any:
    """Convert nested structures into strict RFC-8259 JSON-safe primitives."""
    if obj is None or isinstance(obj, (bool, str, int)):
        return obj
    if isinstance(obj, Enum):
        return obj.value
    if isinstance(obj, Decimal):
        return _fmt_usd(obj)
    if isinstance(obj, float):
        return _clean_float(obj)
    if isinstance(obj, Mapping):
        return {str(k): _sanitize_json(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize_json(v) for v in obj]
    raise TypeError(f"unsupported type for strict JSON serialization: {type(obj).__name__}")


def _canonical_json_dumps(obj: Any) -> str:
    clean = _sanitize_json(obj)
    _assert_no_secrets(clean)
    return json.dumps(clean, sort_keys=True, separators=(",", ":"), allow_nan=False)


def compute_payload_sha256(payload: Mapping[str, Any], *, domain: str = DOMAIN_TAG) -> str:
    """Compute a deterministic 64-hex SHA-256 fingerprint over canonical RFC-8259 JSON."""
    canonical = _canonical_json_dumps(payload)
    h = hashlib.sha256()
    h.update(domain.encode("utf-8"))
    h.update(b"\x00")
    h.update(canonical.encode("utf-8"))
    return h.hexdigest()


# ---------------------------------------------------------------------------
# Staged Mainnet Capital Ramp Helper
# ---------------------------------------------------------------------------
def compute_staged_ramp_cap_usd(forward_days: int) -> Decimal:
    """Return the empirical staged mainnet USD cap for `forward_days`.

    Follows APEX's empirical week ladder (aligned with GROUND_TRUTH.md §3 & §4):
      - <  4 weeks (<  28 days): $0.00
      - 4..7 weeks ( 28..55 d) : $5,000.00
      - 8..15 wks  ( 56..111 d): $25,000.00
      - 16..25 wks (112..181 d): $50,000.00
      - >= 26 wks  (>= 182 d)  : $205,000.00
    """
    if not _is_strict_int(forward_days) or forward_days < 0:
        return _ZERO
    completed_weeks = forward_days // 7
    cap = _ZERO
    for min_weeks, tier_cap in STAGED_RAMP_TIERS:
        if completed_weeks >= min_weeks:
            cap = tier_cap
    return _q_usd(cap)


# ---------------------------------------------------------------------------
# Core Dataclasses
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class DecaySentinelResult:
    """Output of `evaluate_decay_sentinel_causal` with full causal step history."""

    quarantine_triggered: bool
    fail_closed_triggered: bool
    status: str
    recommended_weight_multiplier: float
    recommended_weight: float
    recommended_cap_usd: Decimal
    trigger_reasons: Tuple[str, ...]
    observations: int
    first_quarantine_bar: Optional[int]
    final_cusum: float
    max_cusum: float
    cusum_threshold: float
    cusum_breached: bool
    max_drawdown_pct: float
    final_drawdown_pct: float
    dd_limit: float
    drawdown_breached: bool
    slippage_ratio: float
    slippage_drift_limit_mult: float
    slippage_breached: bool
    cusum_series: Tuple[float, ...]
    z_score_series: Tuple[float, ...]
    drawdown_series: Tuple[float, ...]
    rolling_sharpe_series: Tuple[float, ...]
    quarantined_series: Tuple[bool, ...]
    weight_multiplier_series: Tuple[float, ...]
    prefix_sha256: str
    prefix_sha256_16: str
    execution_mode: str = EXECUTION_MODE
    live_order_capable: bool = LIVE_ORDER_CAPABLE

    def to_dict(self, *, include_series: bool = False) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "quarantine_triggered": bool(self.quarantine_triggered),
            "fail_closed_triggered": bool(self.fail_closed_triggered),
            "status": self.status,
            "recommended_weight_multiplier": _clean_float(self.recommended_weight_multiplier, 6),
            "recommended_weight": _clean_float(self.recommended_weight, 6),
            "recommended_cap_usd": _fmt_usd(self.recommended_cap_usd),
            "trigger_reasons": list(self.trigger_reasons),
            "observations": int(self.observations),
            "first_quarantine_bar": self.first_quarantine_bar,
            "final_cusum": _clean_float(self.final_cusum, 6),
            "max_cusum": _clean_float(self.max_cusum, 6),
            "cusum_threshold": _clean_float(self.cusum_threshold, 6),
            "cusum_breached": bool(self.cusum_breached),
            "max_drawdown_pct": _clean_float(self.max_drawdown_pct, 6),
            "final_drawdown_pct": _clean_float(self.final_drawdown_pct, 6),
            "dd_limit": _clean_float(self.dd_limit, 6),
            "drawdown_breached": bool(self.drawdown_breached),
            "slippage_ratio": _clean_float(self.slippage_ratio, 6),
            "slippage_drift_limit_mult": _clean_float(self.slippage_drift_limit_mult, 4),
            "slippage_breached": bool(self.slippage_breached),
            "prefix_sha256": self.prefix_sha256,
            "prefix_sha256_16": self.prefix_sha256_16,
            "execution_mode": self.execution_mode,
            "live_order_capable": bool(self.live_order_capable),
        }
        if include_series:
            out["cusum_series"] = [_clean_float(x, 6) for x in self.cusum_series]
            out["z_score_series"] = [_clean_float(x, 6) for x in self.z_score_series]
            out["drawdown_series"] = [_clean_float(x, 6) for x in self.drawdown_series]
            out["rolling_sharpe_series"] = [_clean_float(x, 6) for x in self.rolling_sharpe_series]
            out["quarantined_series"] = [bool(x) for x in self.quarantined_series]
            out["weight_multiplier_series"] = [_clean_float(x, 6) for x in self.weight_multiplier_series]
        return out


@dataclass(frozen=True)
class OwnerApproval:
    """Structured, scope-bound, unexpired owner sign-off artifact.

    A bare boolean (`owner_signed_approval=True`) can NEVER authorize
    `LIVE_ALLOCATED` or non-zero `live_capital_usd`. Approval must bind
    explicitly to `(strategy_id, venue/account, approved_cap_usd,
    evidence_version, expires_at_utc, signoff_ref)` with `verified=True`.
    """

    strategy_id: str
    venue: str
    approved_cap_usd: DecimalLike
    evidence_version: str
    expires_at_utc: str
    signoff_ref: str
    account: str = ""
    verified: bool = True

    def to_dict(self) -> Dict[str, Any]:
        cap_dec, cap_ok = _try_parse_telemetry_usd(self.approved_cap_usd)
        return {
            "strategy_id": str(self.strategy_id),
            "venue": str(self.venue),
            "account": str(self.account),
            "approved_cap_usd": _fmt_usd(cap_dec) if (cap_ok and cap_dec is not None) else "0.00",
            "evidence_version": str(self.evidence_version),
            "expires_at_utc": str(self.expires_at_utc),
            "signoff_ref": str(self.signoff_ref),
            "verified": bool(self.verified is True),
        }


@dataclass(frozen=True)
class StrategyGraduationRecord:
    """Immutable telemetry snapshot for a single APEX strategy under graduation review."""

    strategy_id: str
    display_name: str = ""
    pillar: str = "core_carry_mean_rev"
    venue: str = "hyperliquid"
    account: str = ""
    source_module: str = ""
    current_stage: GraduationStage = GraduationStage.RESEARCH

    # Stage 1 -> 2: RESEARCH -> OFFLINE_CERTIFIED
    lookahead_shuffling_passed: bool = False
    cost_2x_net_sharpe: float = 0.0
    pbo: float = 1.0
    crises_survived: int = 0
    security_audit_passed: bool = False
    dsr: Optional[float] = None
    certification_passed: bool = False
    certification_version: str = ""
    evidence_version: str = ""
    expected_sharpe: float = 1.0

    # Stage 2 -> 3: OFFLINE_CERTIFIED -> PAPER_MARATHON
    fee_model_explicit: bool = False
    paper_runner_attached: bool = False

    # Stage 3 -> 4: PAPER_MARATHON -> TESTNET_VERIFIED
    forward_days: int = 0
    forward_trades: int = 0
    live_vs_backtest_slippage_ratio: float = 1.0
    forward_sharpe: float = 0.0
    max_dd_pct: float = 0.0
    dd_limit: float = DEFAULT_DD_LIMIT

    # Stage 4 -> 5: TESTNET_VERIFIED -> STAGED_MAINNET_CANDIDATE
    testnet_days: int = 0
    reconciliation_breaks: int = 0
    fee_schedule_verified: bool = False

    # Stage 5 -> 6: STAGED_MAINNET_CANDIDATE -> LIVE_ALLOCATED (HUMAN-GATED HARD WALL)
    owner_signed_approval: bool = False
    owner_approved_cap_usd: Optional[DecimalLike] = None
    owner_signoff_ref: str = ""
    owner_approval: Optional[OwnerApproval] = None

    # Real-Time Live-Decay Sentinel Telemetry (fail-closed None defaults — never fabricate healthy 0.0 age!)
    daily_returns: Tuple[Any, ...] = ()
    realized_slippage_bps: float = 2.0
    modeled_slippage_bps: float = 2.0
    data_age_hours: Optional[float] = None
    clock_skew_s: Optional[float] = None
    event_ts_ms: Optional[int] = None
    arrival_ts_ms: Optional[int] = None
    decision_ts_ms: Optional[int] = None
    target_weight: float = 0.15

    def __post_init__(self) -> None:
        if not isinstance(self.strategy_id, str) or not self.strategy_id.strip():
            raise ValueError("strategy_id must be a non-empty string")
        object.__setattr__(self, "strategy_id", self.strategy_id.strip())
        if not self.display_name:
            object.__setattr__(self, "display_name", self.strategy_id)
        parsed_stage = _parse_stage(self.current_stage)
        object.__setattr__(self, "current_stage", parsed_stage)
        if not isinstance(self.daily_returns, tuple):
            object.__setattr__(self, "daily_returns", tuple(self.daily_returns))


@dataclass(frozen=True)
class GraduationEvaluation:
    """Deterministic gate-by-gate evaluation for one strategy."""

    strategy_id: str
    display_name: str
    pillar: str
    venue: str
    source_module: str
    current_stage: GraduationStage
    next_stage: GraduationStage
    decision: GraduationDecision
    blocking_gates: Tuple[str, ...]
    passed_gates: Tuple[str, ...]
    recommended_weight_cap: float
    shadow_weight_cap: float
    recommended_usd_cap: Decimal
    live_capital_usd: Decimal
    eligible_staged_ramp_cap_usd: Decimal
    owner_approved_cap_usd: Decimal
    owner_signed_approval: bool
    fee_schedule_verified: bool
    forward_days: int
    forward_weeks: float
    provenance_tier: str
    decay_sentinel: DecaySentinelResult
    evaluation_sha256: str
    execution_mode: str = EXECUTION_MODE
    live_order_capable: bool = LIVE_ORDER_CAPABLE

    def to_dict(self, *, include_series: bool = False) -> Dict[str, Any]:
        return {
            "strategy_id": self.strategy_id,
            "display_name": self.display_name,
            "pillar": self.pillar,
            "venue": self.venue,
            "source_module": self.source_module,
            "current_stage": self.current_stage.value,
            "next_stage": self.next_stage.value,
            "decision": self.decision.value,
            "blocking_gates": list(self.blocking_gates),
            "passed_gates": list(self.passed_gates),
            "recommended_weight_cap": _clean_float(self.recommended_weight_cap, 6),
            "shadow_weight_cap": _clean_float(self.shadow_weight_cap, 6),
            "recommended_usd_cap": _fmt_usd(self.recommended_usd_cap),
            "live_capital_usd": _fmt_usd(self.live_capital_usd),
            "eligible_staged_ramp_cap_usd": _fmt_usd(self.eligible_staged_ramp_cap_usd),
            "owner_approved_cap_usd": _fmt_usd(self.owner_approved_cap_usd),
            "owner_signed_approval": bool(self.owner_signed_approval),
            "fee_schedule_verified": bool(self.fee_schedule_verified),
            "forward_days": int(self.forward_days),
            "forward_weeks": _clean_float(self.forward_weeks, 4),
            "provenance_tier": self.provenance_tier,
            "decay_sentinel": self.decay_sentinel.to_dict(include_series=include_series),
            "execution_mode": self.execution_mode,
            "live_order_capable": bool(self.live_order_capable),
            "evaluation_sha256": self.evaluation_sha256,
        }


@dataclass(frozen=True)
class GraduationBoardResult:
    """Fleet-wide graduation & exact Decimal capital allocation board result."""

    as_of_utc: Optional[str]
    total_capital_usd: Decimal
    total_allocated_usd: Decimal
    unallocated_reserve_usd: Decimal
    max_single_sleeve_weight: Decimal
    budget_conserved: bool
    scaling_applied: bool
    stage_counts: Dict[str, int]
    decision_counts: Dict[str, int]
    quarantined_ids: Tuple[str, ...]
    awaiting_signoff_ids: Tuple[str, ...]
    live_allocated_ids: Tuple[str, ...]
    evaluations: Tuple[GraduationEvaluation, ...]
    allocations_usd: Dict[str, Decimal]
    weights: Dict[str, float]
    board_sha256: str
    execution_mode: str = EXECUTION_MODE
    live_order_capable: bool = LIVE_ORDER_CAPABLE

    def to_dict(self, *, include_series: bool = False) -> Dict[str, Any]:
        return {
            "as_of_utc": self.as_of_utc,
            "execution_mode": self.execution_mode,
            "live_order_capable": bool(self.live_order_capable),
            "total_capital_usd": _fmt_usd(self.total_capital_usd),
            "total_allocated_usd": _fmt_usd(self.total_allocated_usd),
            "unallocated_reserve_usd": _fmt_usd(self.unallocated_reserve_usd),
            "max_single_sleeve_weight": f"{self.max_single_sleeve_weight:.4f}",
            "budget_conserved": bool(self.budget_conserved),
            "scaling_applied": bool(self.scaling_applied),
            "stage_counts": dict(self.stage_counts),
            "decision_counts": dict(self.decision_counts),
            "quarantined_ids": list(self.quarantined_ids),
            "awaiting_signoff_ids": list(self.awaiting_signoff_ids),
            "live_allocated_ids": list(self.live_allocated_ids),
            "allocations_usd": {k: _fmt_usd(v) for k, v in self.allocations_usd.items()},
            "weights": {k: _clean_float(v, 6) for k, v in self.weights.items()},
            "evaluations": [ev.to_dict(include_series=include_series) for ev in self.evaluations],
            "board_sha256": self.board_sha256,
        }


# ---------------------------------------------------------------------------
# 1. Strictly Causal Online CUSUM / Page-Hinkley Live-Decay Quarantine Sentinel
# ---------------------------------------------------------------------------
def _compute_causal_series_hash(
    cusum_series: Sequence[float],
    z_score_series: Sequence[float],
    drawdown_series: Sequence[float],
    rolling_sharpe_series: Sequence[float],
    quarantined_series: Sequence[bool],
) -> Tuple[str, str]:
    payload = {
        "cusum": [_clean_float(x, 12) for x in cusum_series],
        "z": [_clean_float(x, 12) for x in z_score_series],
        "dd": [_clean_float(x, 12) for x in drawdown_series],
        "rolling_sr": [_clean_float(x, 12) for x in rolling_sharpe_series],
        "quarantined": [bool(x) for x in quarantined_series],
    }
    digest = compute_payload_sha256(payload, domain=f"{DOMAIN_TAG}:CAUSAL_PREFIX")
    return digest, digest[:16]


def evaluate_decay_sentinel_causal(
    daily_returns: Sequence[Any],
    expected_sharpe: float,
    realized_slippage_bps: float,
    modeled_slippage_bps: float,
    *,
    dd_limit: float = DEFAULT_DD_LIMIT,
    slippage_drift_limit_mult: float = MAX_SLIPPAGE_DRIFT_QUARANTINE_MULT,
    cusum_slack: float = DEFAULT_CUSUM_SLACK,
    cusum_threshold: float = DEFAULT_CUSUM_THRESHOLD,
    prior_daily_vol: float = DEFAULT_PRIOR_DAILY_VOL,
    prior_obs: int = DEFAULT_PRIOR_OBS,
    rolling_window: int = DEFAULT_ROLLING_WINDOW,
    data_age_hours: Optional[float] = None,
    max_data_age_hours: float = MAX_DATA_AGE_HOURS,
    clock_skew_s: Optional[float] = None,
    max_clock_skew_s: float = MAX_CLOCK_SKEW_S,
    event_ts_ms: Optional[int] = None,
    arrival_ts_ms: Optional[int] = None,
    decision_ts_ms: Optional[int] = None,
    review_ts_ms: Optional[int] = None,
    require_clock_telemetry: bool = True,
    base_cap_usd: DecimalLike = _ZERO,
    live: bool = False,
) -> DecaySentinelResult:
    """Strictly causal online CUSUM / Page-Hinkley Sharpe-decay & drift sentinel.

    Bit-for-bit lookahead invariant: every step `t` depends strictly on
    `daily_returns[0..t]` and scalar telemetry. Any NaN/±Inf/bool return, stale
    feed (`> 48h`), clock skew (`> 5s`), arrival-latency violation, drawdown
    breach (`> dd_limit`), slippage drift (`> 2.5x modeled`), or CUSUM breach
    (`S_t >= cusum_threshold`) immediately quarantines the strategy to
    `recommended_weight = 0.0` and `recommended_cap_usd = Decimal("0.00")`.
    """
    assert_paper_shadow_only(live=live)

    # Validate static configuration thresholds strictly
    for cfg_name, cfg_val in (
        ("dd_limit", dd_limit),
        ("slippage_drift_limit_mult", slippage_drift_limit_mult),
        ("cusum_threshold", cusum_threshold),
        ("prior_daily_vol", prior_daily_vol),
        ("max_data_age_hours", max_data_age_hours),
        ("max_clock_skew_s", max_clock_skew_s),
    ):
        if not _is_finite_real(cfg_val) or float(cfg_val) <= 0.0:
            raise ValueError(f"{cfg_name} must be finite and > 0, got {cfg_val!r}")
    if not _is_finite_real(cusum_slack) or float(cusum_slack) < 0.0:
        raise ValueError(f"cusum_slack must be finite and >= 0, got {cusum_slack!r}")
    if not _is_strict_int(prior_obs) or prior_obs < 1:
        raise ValueError(f"prior_obs must be int >= 1, got {prior_obs!r}")
    if not _is_strict_int(rolling_window) or rolling_window < 2:
        raise ValueError(f"rolling_window must be int >= 2, got {rolling_window!r}")

    dd_limit_f = float(dd_limit)
    slip_limit_f = float(slippage_drift_limit_mult)
    slack_f = float(cusum_slack)
    thresh_f = float(cusum_threshold)
    prior_vol_f = float(prior_daily_vol)
    max_age_f = float(max_data_age_hours)
    max_skew_f = float(max_clock_skew_s)
    clean_base_cap = _parse_usd_decimal(base_cap_usd, "base_cap_usd", allow_zero=True)

    # Fail-closed scalar telemetry checks (never propagate NaN/Inf into JSON)
    reasons: List[str] = []
    fail_closed = False

    if not _is_finite_real(expected_sharpe):
        fail_closed = True
        reasons.append("telemetry_nan_or_inf_expected_sharpe")
        expected_sr_f = 0.0
    else:
        expected_sr_f = float(expected_sharpe)

    slippage_breached = False
    slippage_ratio = 0.0
    if not _is_finite_real(realized_slippage_bps) or not _is_finite_real(modeled_slippage_bps):
        fail_closed = True
        reasons.append("telemetry_nan_or_inf_slippage")
    else:
        realized_f = float(realized_slippage_bps)
        modeled_f = float(modeled_slippage_bps)
        if realized_f < 0.0 or modeled_f < 0.0:
            fail_closed = True
            reasons.append("telemetry_negative_slippage_bps")
        elif modeled_f == 0.0:
            if realized_f > 0.0:
                slippage_ratio = MAX_FINITE_RATIO
                slippage_breached = True
                reasons.append("slippage_drift_gt_2_5x")
            else:
                slippage_ratio = 0.0
        else:
            slippage_ratio = min(realized_f / modeled_f, MAX_FINITE_RATIO)
            if (realized_f / modeled_f) > slip_limit_f:
                slippage_breached = True
                reasons.append("slippage_drift_gt_2_5x")

    if data_age_hours is None:
        if require_clock_telemetry:
            fail_closed = True
            reasons.append("telemetry_missing_data_age")
    elif not _is_finite_real(data_age_hours) or float(data_age_hours) < 0.0:
        fail_closed = True
        reasons.append("telemetry_invalid_data_age")
    elif float(data_age_hours) > max_age_f:
        fail_closed = True
        reasons.append("telemetry_stale_gt_48h")

    if clock_skew_s is None:
        if require_clock_telemetry:
            fail_closed = True
            reasons.append("telemetry_missing_clock_skew")
    elif not _is_finite_real(clock_skew_s):
        fail_closed = True
        reasons.append("telemetry_invalid_clock_skew")
    elif abs(float(clock_skew_s)) > max_skew_f:
        fail_closed = True
        reasons.append("telemetry_clock_skew_gt_5s")

    any_ts_supplied = (
        event_ts_ms is not None
        or arrival_ts_ms is not None
        or decision_ts_ms is not None
    )
    for ts_name, ts_val in (
        ("event_ts_ms", event_ts_ms),
        ("arrival_ts_ms", arrival_ts_ms),
        ("decision_ts_ms", decision_ts_ms),
    ):
        if ts_val is None:
            if require_clock_telemetry or any_ts_supplied:
                fail_closed = True
                reasons.append(f"telemetry_missing_{ts_name}")
        elif not _is_strict_int(ts_val) or int(ts_val) <= 0:
            fail_closed = True
            reasons.append(f"telemetry_invalid_{ts_name}")

    if review_ts_ms is not None and (not _is_strict_int(review_ts_ms) or int(review_ts_ms) <= 0):
        fail_closed = True
        reasons.append("telemetry_invalid_review_ts_ms")

    valid_event_ts = _is_strict_int(event_ts_ms) and int(event_ts_ms) > 0  # type: ignore[arg-type]
    valid_arrival_ts = _is_strict_int(arrival_ts_ms) and int(arrival_ts_ms) > 0  # type: ignore[arg-type]
    valid_decision_ts = _is_strict_int(decision_ts_ms) and int(decision_ts_ms) > 0  # type: ignore[arg-type]
    valid_review_ts = review_ts_ms is not None and _is_strict_int(review_ts_ms) and int(review_ts_ms) > 0  # type: ignore[arg-type]
    if valid_event_ts and valid_arrival_ts and int(arrival_ts_ms) < int(event_ts_ms):  # type: ignore[arg-type]
        fail_closed = True
        reasons.append("telemetry_arrival_before_event")
    if valid_arrival_ts and valid_decision_ts and int(arrival_ts_ms) > int(decision_ts_ms):  # type: ignore[arg-type]
        fail_closed = True
        reasons.append("telemetry_future_arrival_gt_decision")
    if valid_event_ts and valid_decision_ts:
        if int(decision_ts_ms) < int(event_ts_ms):  # type: ignore[arg-type]
            fail_closed = True
            reasons.append("telemetry_decision_before_event")
        else:
            derived_age_h = (int(decision_ts_ms) - int(event_ts_ms)) / 3_600_000.0  # type: ignore[operator]
            if derived_age_h > max_age_f:
                fail_closed = True
                reasons.append("telemetry_stale_gt_48h")

    # Strict causal review-clock ordering (event_ts <= arrival_ts <= decision_ts <= review_ts)
    # and evidence freshness evaluated at effective review time (H1 fail-closed).
    if valid_review_ts:
        rev_ms = int(review_ts_ms)  # type: ignore[arg-type]
        if valid_event_ts:
            if rev_ms < int(event_ts_ms):  # type: ignore[arg-type]
                fail_closed = True
                reasons.append("telemetry_review_before_event")
            else:
                review_event_age_h = (rev_ms - int(event_ts_ms)) / 3_600_000.0  # type: ignore[arg-type]
                if review_event_age_h > max_age_f:
                    fail_closed = True
                    reasons.append("telemetry_stale_gt_48h")
                    reasons.append("telemetry_stale_at_review_gt_48h")
        if valid_arrival_ts and rev_ms < int(arrival_ts_ms):  # type: ignore[arg-type]
            fail_closed = True
            reasons.append("telemetry_review_before_arrival")
        if valid_decision_ts:
            if rev_ms < int(decision_ts_ms):  # type: ignore[arg-type]
                fail_closed = True
                reasons.append("telemetry_review_before_decision")
            else:
                review_decision_age_h = (rev_ms - int(decision_ts_ms)) / 3_600_000.0  # type: ignore[arg-type]
                if review_decision_age_h > max_age_f:
                    fail_closed = True
                    reasons.append("telemetry_stale_gt_48h")
                    reasons.append("telemetry_decision_stale_at_review_gt_48h")
                elif (
                    data_age_hours is not None
                    and _is_finite_real(data_age_hours)
                    and float(data_age_hours) >= 0.0
                    and (float(data_age_hours) + review_decision_age_h) > max_age_f
                ):
                    fail_closed = True
                    reasons.append("telemetry_stale_gt_48h")
                    reasons.append("telemetry_stale_at_review_gt_48h")

    scalar_quarantine = fail_closed or slippage_breached

    # Strictly causal single-pass state over daily_returns[0..T-1]
    theta_0 = expected_sr_f / math.sqrt(DAYS_PER_YEAR)
    prior_var_weighted = float(prior_obs) * (prior_vol_f * prior_vol_f)

    n_obs = 0
    welford_mean = 0.0
    welford_m2 = 0.0

    cusum = 0.0
    max_cusum = 0.0
    cusum_breached = False

    equity = 1.0
    peak_equity = 1.0
    final_dd = 0.0
    max_dd = 0.0
    dd_breached = False
    nan_in_series = False
    first_quarantine_bar: Optional[int] = None

    window_buf: List[float] = []
    cusum_series: List[float] = []
    z_score_series: List[float] = []
    drawdown_series: List[float] = []
    rolling_sharpe_series: List[float] = []
    quarantined_series: List[bool] = []
    weight_mult_series: List[float] = []

    for idx, raw_ret in enumerate(daily_returns):
        if not _is_finite_real(raw_ret):
            nan_in_series = True
            fail_closed = True
            bar_quarantined = True
            if first_quarantine_bar is None:
                first_quarantine_bar = idx
            cusum_series.append(_clean_float(cusum))
            z_score_series.append(0.0)
            drawdown_series.append(_clean_float(final_dd))
            rolling_sharpe_series.append(0.0)
            quarantined_series.append(True)
            weight_mult_series.append(0.0)
            continue

        r_t = float(raw_ret)

        # 1. Strictly F_{t-1}-measurable Bayesian-shrunk predictive daily volatility
        pred_var = (prior_var_weighted + welford_m2) / float(prior_obs + n_obs)
        sigma_t = max(math.sqrt(max(pred_var, 0.0)), MIN_DAILY_VOL)

        # 2. Standardized return & Page-Hinkley / one-sided CUSUM Sharpe-decay update
        z_t = max(_Z_CLIP_LOW, min(_Z_CLIP_HIGH, r_t / sigma_t))
        d_t = (theta_0 - slack_f) - z_t
        cusum = max(0.0, cusum + d_t)
        if cusum > max_cusum:
            max_cusum = cusum
        if cusum >= thresh_f:
            cusum_breached = True

        # 3. Strictly causal compounded equity & peak-to-trough drawdown
        if 1.0 + r_t <= 0.0:
            equity = 0.0
            dd_t = 1.0
        else:
            equity = equity * (1.0 + r_t)
            if equity > peak_equity:
                peak_equity = equity
            dd_t = max(0.0, 1.0 - (equity / peak_equity))
        final_dd = dd_t
        if dd_t > max_dd:
            max_dd = dd_t
        if dd_t > dd_limit_f:
            dd_breached = True

        # 4. Update Welford running variance AFTER scoring bar t (for bar t+1)
        n_obs += 1
        delta = r_t - welford_mean
        welford_mean += delta / float(n_obs)
        delta2 = r_t - welford_mean
        welford_m2 += delta * delta2

        # 5. Strictly causal diagnostic rolling Sharpe over bars [t-W+1 .. t]
        window_buf.append(r_t)
        if len(window_buf) > rolling_window:
            window_buf.pop(0)
        if len(window_buf) >= 2:
            w_len = float(len(window_buf))
            w_mean = sum(window_buf) / w_len
            w_var = sum((x - w_mean) * (x - w_mean) for x in window_buf) / float(len(window_buf) - 1)
            w_sd = math.sqrt(max(w_var, 0.0))
            if w_sd > 1e-12:
                roll_sr = (w_mean / w_sd) * math.sqrt(DAYS_PER_YEAR)
                roll_sr = max(-MAX_FINITE_RATIO, min(MAX_FINITE_RATIO, roll_sr))
            else:
                roll_sr = 0.0
        else:
            roll_sr = 0.0

        # 6. Causal step-level quarantine decision (sticky once triggered)
        bar_quarantined = bool(scalar_quarantine or nan_in_series or cusum_breached or dd_breached)
        if bar_quarantined and first_quarantine_bar is None:
            first_quarantine_bar = idx

        cusum_series.append(_clean_float(cusum))
        z_score_series.append(_clean_float(z_t))
        drawdown_series.append(_clean_float(dd_t))
        rolling_sharpe_series.append(_clean_float(roll_sr))
        quarantined_series.append(bar_quarantined)
        weight_mult_series.append(0.0 if bar_quarantined else 1.0)

    if nan_in_series:
        reasons.append("telemetry_nan_or_inf_daily_returns")
    if cusum_breached:
        reasons.append("cusum_sharpe_decay_breach")
    if dd_breached:
        reasons.append("drawdown_limit_breach")

    # Preserve deterministic unique ordering of trigger reasons
    unique_reasons = tuple(dict.fromkeys(reasons))
    quarantine_triggered = bool(
        fail_closed or slippage_breached or cusum_breached or dd_breached or nan_in_series
    )
    prefix_sha256, prefix_sha256_16 = _compute_causal_series_hash(
        cusum_series,
        z_score_series,
        drawdown_series,
        rolling_sharpe_series,
        quarantined_series,
    )

    return DecaySentinelResult(
        quarantine_triggered=quarantine_triggered,
        fail_closed_triggered=fail_closed,
        status=GraduationStage.DECAY_QUARANTINED.value if quarantine_triggered else "HEALTHY",
        recommended_weight_multiplier=0.0 if quarantine_triggered else 1.0,
        recommended_weight=0.0 if quarantine_triggered else 1.0,
        recommended_cap_usd=_ZERO if quarantine_triggered else clean_base_cap,
        trigger_reasons=unique_reasons,
        observations=len(daily_returns),
        first_quarantine_bar=first_quarantine_bar,
        final_cusum=_clean_float(cusum),
        max_cusum=_clean_float(max_cusum),
        cusum_threshold=_clean_float(thresh_f),
        cusum_breached=cusum_breached,
        max_drawdown_pct=_clean_float(max_dd),
        final_drawdown_pct=_clean_float(final_dd),
        dd_limit=_clean_float(dd_limit_f),
        drawdown_breached=dd_breached,
        slippage_ratio=_clean_float(slippage_ratio),
        slippage_drift_limit_mult=_clean_float(slip_limit_f),
        slippage_breached=slippage_breached,
        cusum_series=tuple(cusum_series),
        z_score_series=tuple(z_score_series),
        drawdown_series=tuple(drawdown_series),
        rolling_sharpe_series=tuple(rolling_sharpe_series),
        quarantined_series=tuple(quarantined_series),
        weight_multiplier_series=tuple(weight_mult_series),
        prefix_sha256=prefix_sha256,
        prefix_sha256_16=prefix_sha256_16,
        execution_mode=EXECUTION_MODE,
        live_order_capable=LIVE_ORDER_CAPABLE,
    )


def verify_decay_sentinel_no_lookahead(
    daily_returns: Sequence[float],
    expected_sharpe: float,
    realized_slippage_bps: float,
    modeled_slippage_bps: float,
    *,
    cutoffs: Optional[Sequence[int]] = None,
    seed: int = 42,
    dd_limit: float = DEFAULT_DD_LIMIT,
    cusum_slack: float = DEFAULT_CUSUM_SLACK,
    cusum_threshold: float = DEFAULT_CUSUM_THRESHOLD,
    live: bool = False,
) -> Dict[str, Any]:
    """Mandatory Lookahead Shuffling & Future-Perturbation Proof (`prefix_sha256`).

    For every cutoff `t`, verifies bit-for-bit prefix invariance of all causal
    sentinel outputs over indices `[0 .. t]` when all future bars `> t` are:
      1. Truncated completely (`daily_returns[:t+1]`),
      2. Row-permuted AND distribution-perturbed (`* 3.7 - 0.045`), and
      3. Corrupted with future `NaN` values strictly after `t`.
    """
    assert_paper_shadow_only(live=live)
    base_returns = list(daily_returns)
    n = len(base_returns)
    if n < 6:
        raise ValueError(f"daily_returns must have at least 6 bars for lookahead proof, got {n}")

    if cutoffs is None:
        raw_cuts = (max(2, n // 4), max(3, n // 2), max(4, (3 * n) // 4))
        resolved_cutoffs = tuple(sorted({c for c in raw_cuts if 1 <= c < n - 1}))
    else:
        resolved_cutoffs = tuple(int(c) for c in cutoffs)
        if not resolved_cutoffs or any(c < 0 or c >= n - 1 for c in resolved_cutoffs):
            raise ValueError(f"cutoffs must lie in [0, {n - 2}], got {resolved_cutoffs}")

    clock_kwargs: Dict[str, Any] = {
        "data_age_hours": 0.25,
        "clock_skew_s": 0.0,
        "event_ts_ms": DEFAULT_SIM_EVENT_TS_MS,
        "arrival_ts_ms": DEFAULT_SIM_ARRIVAL_TS_MS,
        "decision_ts_ms": DEFAULT_SIM_DECISION_TS_MS,
    }
    baseline = evaluate_decay_sentinel_causal(
        base_returns,
        expected_sharpe,
        realized_slippage_bps,
        modeled_slippage_bps,
        dd_limit=dd_limit,
        cusum_slack=cusum_slack,
        cusum_threshold=cusum_threshold,
        **clock_kwargs,
    )

    rng = random.Random(int(seed))
    checks: List[Dict[str, Any]] = []
    all_passed = True

    for t_cut in resolved_cutoffs:
        k = t_cut + 1
        base_hash, base_hash16 = _compute_causal_series_hash(
            baseline.cusum_series[:k],
            baseline.z_score_series[:k],
            baseline.drawdown_series[:k],
            baseline.rolling_sharpe_series[:k],
            baseline.quarantined_series[:k],
        )

        # 1. Exact truncation at t_cut
        trunc_res = evaluate_decay_sentinel_causal(
            base_returns[:k],
            expected_sharpe,
            realized_slippage_bps,
            modeled_slippage_bps,
            dd_limit=dd_limit,
            cusum_slack=cusum_slack,
            cusum_threshold=cusum_threshold,
            **clock_kwargs,
        )
        trunc_match = trunc_res.prefix_sha256 == base_hash

        # 2. Permuted + distribution-shifted future tail strictly > t_cut
        tail = list(base_returns[k:])
        rng.shuffle(tail)
        perturbed_tail = [float(x) * 3.7 - 0.045 for x in tail]
        mut_res = evaluate_decay_sentinel_causal(
            base_returns[:k] + perturbed_tail,
            expected_sharpe,
            realized_slippage_bps,
            modeled_slippage_bps,
            dd_limit=dd_limit,
            cusum_slack=cusum_slack,
            cusum_threshold=cusum_threshold,
            **clock_kwargs,
        )
        mut_hash, mut_hash16 = _compute_causal_series_hash(
            mut_res.cusum_series[:k],
            mut_res.z_score_series[:k],
            mut_res.drawdown_series[:k],
            mut_res.rolling_sharpe_series[:k],
            mut_res.quarantined_series[:k],
        )
        mut_match = mut_hash == base_hash

        # 3. Future NaN injection strictly > t_cut
        nan_tail = [float("nan")] * (n - k)
        nan_res = evaluate_decay_sentinel_causal(
            base_returns[:k] + nan_tail,
            expected_sharpe,
            realized_slippage_bps,
            modeled_slippage_bps,
            dd_limit=dd_limit,
            cusum_slack=cusum_slack,
            cusum_threshold=cusum_threshold,
            **clock_kwargs,
        )
        nan_hash, _ = _compute_causal_series_hash(
            nan_res.cusum_series[:k],
            nan_res.z_score_series[:k],
            nan_res.drawdown_series[:k],
            nan_res.rolling_sharpe_series[:k],
            nan_res.quarantined_series[:k],
        )
        nan_match = (nan_hash == base_hash) and nan_res.quarantine_triggered and nan_res.fail_closed_triggered

        cutoff_ok = trunc_match and mut_match and nan_match
        if not cutoff_ok:
            all_passed = False
        checks.append(
            {
                "cutoff": t_cut,
                "prefix_sha256_16": base_hash16,
                "mutated_prefix_sha256_16": mut_hash16,
                "truncation_invariant": trunc_match,
                "future_perturbation_invariant": mut_match,
                "future_nan_prefix_invariant": nan_match,
                "passed": cutoff_ok,
            }
        )

    return {
        "passed": all_passed,
        "observations": n,
        "cutoffs_tested": list(resolved_cutoffs),
        "checks": checks,
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": LIVE_ORDER_CAPABLE,
    }


# ---------------------------------------------------------------------------
# 2. Single-Strategy Gate-by-Gate Graduation Evaluator
# ---------------------------------------------------------------------------
def _validate_record_telemetry(record: StrategyGraduationRecord) -> Tuple[List[str], Decimal, bool]:
    """Check all numeric record fields for NaN/Inf/bool-as-number corruption (fail-closed).

    Returns `(corrupt_reasons, parsed_record_cap_usd, record_cap_specified)`.
    """
    corrupt_reasons: List[str] = []

    float_fields = (
        ("cost_2x_net_sharpe", record.cost_2x_net_sharpe),
        ("pbo", record.pbo),
        ("expected_sharpe", record.expected_sharpe),
        ("live_vs_backtest_slippage_ratio", record.live_vs_backtest_slippage_ratio),
        ("forward_sharpe", record.forward_sharpe),
        ("max_dd_pct", record.max_dd_pct),
        ("dd_limit", record.dd_limit),
        ("realized_slippage_bps", record.realized_slippage_bps),
        ("modeled_slippage_bps", record.modeled_slippage_bps),
        ("target_weight", record.target_weight),
    )
    for fname, fval in float_fields:
        if not _is_finite_real(fval):
            corrupt_reasons.append(f"telemetry_nan_or_inf_{fname}")

    if record.data_age_hours is not None and not _is_finite_real(record.data_age_hours):
        corrupt_reasons.append("telemetry_nan_or_inf_data_age_hours")
    if record.clock_skew_s is not None and not _is_finite_real(record.clock_skew_s):
        corrupt_reasons.append("telemetry_nan_or_inf_clock_skew_s")
    if record.dsr is not None and not _is_finite_real(record.dsr):
        corrupt_reasons.append("telemetry_nan_or_inf_dsr")

    if _is_finite_real(record.dd_limit) and float(record.dd_limit) <= 0.0:
        corrupt_reasons.append("telemetry_invalid_dd_limit")
    if _is_finite_real(record.max_dd_pct) and float(record.max_dd_pct) < 0.0:
        corrupt_reasons.append("telemetry_negative_max_dd_pct")
    if _is_finite_real(record.live_vs_backtest_slippage_ratio) and float(record.live_vs_backtest_slippage_ratio) < 0.0:
        corrupt_reasons.append("telemetry_negative_slippage_ratio")
    if _is_finite_real(record.target_weight) and (float(record.target_weight) < 0.0 or float(record.target_weight) > 1.0):
        corrupt_reasons.append("telemetry_invalid_target_weight")

    for iname, ival in (
        ("crises_survived", record.crises_survived),
        ("forward_days", record.forward_days),
        ("forward_trades", record.forward_trades),
        ("testnet_days", record.testnet_days),
        ("reconciliation_breaks", record.reconciliation_breaks),
    ):
        if not _is_strict_int(ival) or int(ival) < 0:
            corrupt_reasons.append(f"telemetry_invalid_{iname}")

    record_cap_specified = record.owner_approved_cap_usd is not None
    if record_cap_specified:
        owner_cap, cap_ok = _try_parse_telemetry_usd(record.owner_approved_cap_usd)
        if not cap_ok or owner_cap is None:
            corrupt_reasons.append("telemetry_invalid_owner_approved_cap_usd")
            owner_cap = _ZERO
    else:
        owner_cap = _ZERO

    if record.owner_approval is not None and isinstance(record.owner_approval, OwnerApproval):
        app_cap, app_cap_ok = _try_parse_telemetry_usd(record.owner_approval.approved_cap_usd)
        if not app_cap_ok or app_cap is None:
            corrupt_reasons.append("telemetry_invalid_owner_approval_cap_usd")

    return corrupt_reasons, owner_cap, record_cap_specified


def _validate_owner_approval(
    record: StrategyGraduationRecord,
    *,
    record_cap_usd: Decimal,
    record_cap_specified: bool,
    as_of_dt: Optional[datetime],
) -> Tuple[bool, Decimal, List[str], List[str], str]:
    """Strictly verify structured, bound, unexpired owner approval.

    NEVER accepts a bare boolean `owner_signed_approval=True` or empty/unverified
    `signoff_ref`. Returns `(approved_valid, effective_cap_usd, human_blocks,
    passed_gates, verified_signoff_ref)`.
    """
    human_blocks: List[str] = []
    passed: List[str] = []

    flag_true = record.owner_signed_approval is True
    if not flag_true:
        human_blocks.append("owner_signed_approval_required")

    approval = record.owner_approval
    if approval is None or not isinstance(approval, OwnerApproval):
        human_blocks.append("owner_approval_artifact_required")
        if not (isinstance(record.owner_signoff_ref, str) and record.owner_signoff_ref.strip()):
            human_blocks.append("owner_signoff_ref_required")
        if (not record_cap_specified) or record_cap_usd <= _ZERO:
            human_blocks.append("owner_approved_cap_usd_must_be_positive")
        return False, (record_cap_usd if record_cap_specified else _ZERO), list(dict.fromkeys(human_blocks)), passed, ""

    if approval.verified is not True:
        human_blocks.append("owner_approval_not_verified")

    signoff_ref = approval.signoff_ref.strip() if isinstance(approval.signoff_ref, str) else ""
    if not signoff_ref:
        human_blocks.append("owner_signoff_ref_required")
    elif isinstance(record.owner_signoff_ref, str) and record.owner_signoff_ref.strip():
        if record.owner_signoff_ref.strip() != signoff_ref:
            human_blocks.append("owner_signoff_ref_mismatch")

    app_sid = approval.strategy_id.strip() if isinstance(approval.strategy_id, str) else ""
    if not app_sid or app_sid != record.strategy_id:
        human_blocks.append("owner_approval_strategy_id_mismatch")

    rec_venue = record.venue.strip().lower() if isinstance(record.venue, str) else ""
    app_venue = approval.venue.strip().lower() if isinstance(approval.venue, str) else ""
    if not rec_venue or not app_venue:
        human_blocks.append("owner_approval_venue_required")
    elif rec_venue != app_venue:
        human_blocks.append("owner_approval_venue_mismatch")

    rec_acct = record.account.strip().lower() if isinstance(record.account, str) else ""
    app_acct = approval.account.strip().lower() if isinstance(approval.account, str) else ""
    if not rec_acct or not app_acct:
        human_blocks.append("owner_approval_account_required")
    elif rec_acct != app_acct:
        human_blocks.append("owner_approval_account_mismatch")

    rec_ev = record.evidence_version.strip() if isinstance(record.evidence_version, str) else ""
    app_ev = approval.evidence_version.strip() if isinstance(approval.evidence_version, str) else ""
    if not rec_ev or not app_ev:
        human_blocks.append("owner_approval_evidence_version_required")
    elif rec_ev != app_ev:
        human_blocks.append("owner_approval_evidence_version_mismatch")

    app_cap, app_cap_ok = _try_parse_telemetry_usd(approval.approved_cap_usd)
    if not app_cap_ok or app_cap is None:
        human_blocks.append("owner_approval_invalid_cap_usd")
        effective_cap = _ZERO
    elif app_cap <= _ZERO:
        human_blocks.append("owner_approved_cap_usd_must_be_positive")
        effective_cap = _ZERO
    else:
        effective_cap = app_cap

    if record_cap_specified:
        if record_cap_usd <= _ZERO:
            human_blocks.append("owner_approved_cap_usd_must_be_positive")
        elif app_cap_ok and app_cap is not None and record_cap_usd != app_cap:
            human_blocks.append("owner_approval_cap_mismatch")

    exp_dt = _parse_utc_iso_dt(approval.expires_at_utc)
    if exp_dt is None:
        human_blocks.append("owner_approval_expires_at_invalid")
    elif as_of_dt is None:
        human_blocks.append("REVIEW_TIMESTAMP_REQUIRED")
        human_blocks.append("owner_approval_as_of_utc_required")
    elif exp_dt <= as_of_dt:
        human_blocks.append("owner_approval_expired")

    dedup_blocks = list(dict.fromkeys(human_blocks))
    if not dedup_blocks:
        passed.extend(
            [
                "owner_signed_approval",
                "owner_approval_verified",
                "owner_approved_cap_usd_positive",
            ]
        )
        return True, effective_cap, [], passed, signoff_ref
    return False, effective_cap, dedup_blocks, passed, ""


def _evaluate_certification_gates(record: StrategyGraduationRecord) -> Tuple[List[str], List[str]]:
    """Evaluate mandatory offline DSR & versioned certification gates (fail-closed)."""
    passed: List[str] = []
    blocks: List[str] = []

    if record.dsr is None:
        blocks.append("dsr_missing")
    elif not _is_finite_real(record.dsr):
        blocks.append("telemetry_nan_or_inf_dsr")
    else:
        dsr_f = float(record.dsr)
        if dsr_f < 0.0 or dsr_f > 1.0:
            blocks.append("dsr_out_of_range")
        elif dsr_f < MIN_RESEARCH_DSR:
            blocks.append("dsr_lt_0_90")
        else:
            passed.append("dsr_ge_0_90")

    if record.certification_passed is True:
        passed.append("certification_passed")
    else:
        blocks.append("certification_not_passed")

    cert_ver = record.certification_version.strip() if isinstance(record.certification_version, str) else ""
    if cert_ver:
        passed.append("certification_version_present")
    else:
        blocks.append("certification_version_missing")

    return passed, blocks


def evaluate_strategy_graduation(
    record: StrategyGraduationRecord,
    *,
    total_capital_usd: Optional[DecimalLike] = None,
    max_single_sleeve_weight: DecimalLike = DEFAULT_MAX_SINGLE_SLEEVE_WEIGHT,
    as_of_utc: Optional[str] = None,
    cusum_slack: float = DEFAULT_CUSUM_SLACK,
    cusum_threshold: float = DEFAULT_CUSUM_THRESHOLD,
    live: bool = False,
) -> GraduationEvaluation:
    """Deterministically evaluate one strategy against APEX's 7-stage lifecycle gates.

    Hard invariants:
      - `live=True` raises `PermissionError` immediately.
      - Any NaN/Inf/stale/clock-skew/arrival-latency violation or missing clock
        telemetry on forward stages fails closed into `DECAY_QUARANTINED`
        (`recommended_weight_cap=0.0`, `recommended_usd_cap=$0.00`,
        `live_capital_usd=$0.00`).
      - Active forward/live strategies triggering CUSUM decay, drawdown breach,
        or slippage drift (`> 2.5x modeled`) are IMMEDIATELY demoted to
        `DECAY_QUARANTINED` (`$0.00` cap, `0.0` weight).
      - `RESEARCH -> OFFLINE_CERTIFIED` strictly requires finite passing
        `dsr >= 0.90`, `certification_passed=True`, and non-empty
        `certification_version`.
      - No strategy can EVER enter or remain in `LIVE_ALLOCATED` (or receive
        `live_capital_usd > Decimal("0.00")`) without a structured, verified,
        unexpired `OwnerApproval` bound to `(strategy_id, venue/account,
        approved_cap_usd, evidence_version, expires_at_utc, signoff_ref)` AND
        `owner_signed_approval is True` AND `fee_schedule_verified is True` AND
        `reconciliation_breaks == 0`.
    """
    assert_paper_shadow_only(live=live)
    if not isinstance(record, StrategyGraduationRecord):
        raise TypeError(f"record must be StrategyGraduationRecord, got {type(record).__name__}")

    max_sleeve_w = _parse_weight_decimal(max_single_sleeve_weight, "max_single_sleeve_weight")
    total_cap_opt: Optional[Decimal] = (
        None if total_capital_usd is None else _parse_usd_decimal(total_capital_usd, "total_capital_usd", allow_zero=True)
    )
    as_of_param_dt: Optional[datetime] = None
    review_ts_ms: Optional[int] = None
    if as_of_utc is not None:
        _validate_utc_iso(as_of_utc, "as_of_utc")
        as_of_param_dt = _parse_utc_iso_dt(as_of_utc)
        if as_of_param_dt is not None:
            review_ts_ms = _utc_dt_to_epoch_ms(as_of_param_dt)

    # H1 fail-closed: NEVER fall back to historical `record.decision_ts_ms` when
    # `as_of_utc` is omitted; live-capital eligibility strictly requires an explicit
    # review timestamp (`as_of_utc`) to verify both evidence freshness and non-expiry.
    effective_as_of_dt: Optional[datetime] = as_of_param_dt

    corrupt_reasons, record_cap_usd, record_cap_specified = _validate_record_telemetry(record)
    safe_dd_limit = (
        float(record.dd_limit)
        if _is_finite_real(record.dd_limit) and float(record.dd_limit) > 0.0
        else DEFAULT_DD_LIMIT
    )
    safe_forward_days = int(record.forward_days) if _is_strict_int(record.forward_days) and record.forward_days >= 0 else 0
    forward_weeks = float(safe_forward_days) / 7.0
    staged_ramp_cap = compute_staged_ramp_cap_usd(safe_forward_days)

    stage = record.current_stage
    active_stage = stage in ACTIVE_FORWARD_STAGES
    any_clock_supplied = (
        record.data_age_hours is not None
        or record.clock_skew_s is not None
        or record.event_ts_ms is not None
        or record.arrival_ts_ms is not None
        or record.decision_ts_ms is not None
    )
    require_clocks = bool(active_stage or len(record.daily_returns) > 0 or any_clock_supplied)

    # Always run the strictly causal decay sentinel (enforcing clock order & freshness at review_ts_ms)
    sentinel = evaluate_decay_sentinel_causal(
        record.daily_returns,
        record.expected_sharpe,
        record.realized_slippage_bps,
        record.modeled_slippage_bps,
        dd_limit=safe_dd_limit,
        cusum_slack=cusum_slack,
        cusum_threshold=cusum_threshold,
        data_age_hours=record.data_age_hours,
        clock_skew_s=record.clock_skew_s,
        event_ts_ms=record.event_ts_ms,
        arrival_ts_ms=record.arrival_ts_ms,
        decision_ts_ms=record.decision_ts_ms,
        review_ts_ms=review_ts_ms,
        require_clock_telemetry=require_clocks,
        base_cap_usd=_ZERO,
        live=False,
    )

    owner_approved, owner_cap_usd, owner_human_blocks, owner_passed_gates, _ = _validate_owner_approval(
        record,
        record_cap_usd=record_cap_usd,
        record_cap_specified=record_cap_specified,
        as_of_dt=effective_as_of_dt,
    )
    fee_verified = record.fee_schedule_verified is True

    # Aggregate fail-closed and active live-decay triggers
    quarantine_reasons: List[str] = list(corrupt_reasons)
    if sentinel.fail_closed_triggered:
        quarantine_reasons.extend(sentinel.trigger_reasons)

    if active_stage or len(record.daily_returns) > 0:
        if sentinel.quarantine_triggered:
            quarantine_reasons.extend(sentinel.trigger_reasons)
        if active_stage:
            if _is_finite_real(record.max_dd_pct) and float(record.max_dd_pct) > safe_dd_limit:
                quarantine_reasons.append("drawdown_limit_breach")
            if (
                _is_finite_real(record.live_vs_backtest_slippage_ratio)
                and float(record.live_vs_backtest_slippage_ratio) > MAX_SLIPPAGE_DRIFT_QUARANTINE_MULT
            ):
                quarantine_reasons.append("slippage_drift_gt_2_5x")
            if stage == GraduationStage.LIVE_ALLOCATED and _is_strict_int(record.reconciliation_breaks) and record.reconciliation_breaks > 0:
                quarantine_reasons.append("live_reconciliation_breaks_gt_0")

    quarantine_reasons = list(dict.fromkeys(quarantine_reasons))

    passed: List[str] = []
    blocking: List[str] = []
    next_stage: GraduationStage
    decision: GraduationDecision
    recommended_usd_cap: Decimal = _ZERO
    live_capital_usd: Decimal = _ZERO
    recommended_weight_cap: float = 0.0

    # Precedence 1: Fail-closed telemetry corruption OR active decay quarantine
    if quarantine_reasons:
        next_stage = GraduationStage.DECAY_QUARANTINED
        decision = (
            GraduationDecision.HOLD
            if stage == GraduationStage.DECAY_QUARANTINED
            else GraduationDecision.DEMOTE_QUARANTINE
        )
        blocking.extend(quarantine_reasons)
        if not sentinel.quarantine_triggered:
            sentinel = replace(
                sentinel,
                quarantine_triggered=True,
                fail_closed_triggered=bool(corrupt_reasons or sentinel.fail_closed_triggered),
                status=GraduationStage.DECAY_QUARANTINED.value,
                recommended_weight_multiplier=0.0,
                recommended_weight=0.0,
                recommended_cap_usd=_ZERO,
                trigger_reasons=tuple(dict.fromkeys(list(sentinel.trigger_reasons) + quarantine_reasons)),
            )

    # Precedence 2: Sticky Quarantine
    elif stage == GraduationStage.DECAY_QUARANTINED:
        next_stage = GraduationStage.DECAY_QUARANTINED
        decision = GraduationDecision.HOLD
        blocking.append("quarantined_requires_full_remediation_and_re_certification")

    # Precedence 3: Stage 1 -> 2 (RESEARCH -> OFFLINE_CERTIFIED)
    elif stage == GraduationStage.RESEARCH:
        if record.lookahead_shuffling_passed is True:
            passed.append("lookahead_shuffling_passed")
        else:
            blocking.append("lookahead_shuffling_not_passed")

        if float(record.cost_2x_net_sharpe) >= MIN_RESEARCH_COST_2X_SHARPE:
            passed.append("cost_2x_net_sharpe_ge_0_50")
        else:
            blocking.append("cost_2x_net_sharpe_lt_0_50")

        if 0.0 <= float(record.pbo) < MAX_RESEARCH_PBO:
            passed.append("pbo_lt_0_50")
        else:
            blocking.append("pbo_ge_0_50_or_invalid")

        if record.crises_survived == REQUIRED_CRISES_SURVIVED:
            passed.append("crises_survived_eq_7")
        else:
            blocking.append("crises_survived_ne_7")

        if record.security_audit_passed is True:
            passed.append("security_audit_passed")
        else:
            blocking.append("security_audit_not_passed")

        cert_passed, cert_blocks = _evaluate_certification_gates(record)
        passed.extend(cert_passed)
        blocking.extend(cert_blocks)

        if not blocking:
            next_stage = GraduationStage.OFFLINE_CERTIFIED
            decision = GraduationDecision.PROMOTE
        else:
            next_stage = GraduationStage.RESEARCH
            decision = GraduationDecision.HOLD

    # Precedence 4: Stage 2 -> 3 (OFFLINE_CERTIFIED -> PAPER_MARATHON)
    elif stage == GraduationStage.OFFLINE_CERTIFIED:
        if record.fee_model_explicit is True:
            passed.append("fee_model_explicit")
        else:
            blocking.append("fee_model_not_explicit")

        if record.paper_runner_attached is True:
            passed.append("paper_runner_attached")
        else:
            blocking.append("paper_runner_not_attached")

        if not blocking:
            next_stage = GraduationStage.PAPER_MARATHON
            decision = GraduationDecision.PROMOTE
        else:
            next_stage = GraduationStage.OFFLINE_CERTIFIED
            decision = GraduationDecision.HOLD

    # Precedence 5: Stage 3 -> 4 (PAPER_MARATHON -> TESTNET_VERIFIED)
    elif stage == GraduationStage.PAPER_MARATHON:
        if record.forward_days >= MIN_PAPER_FORWARD_DAYS:
            passed.append("forward_days_ge_14")
        else:
            blocking.append("forward_days_lt_14")

        if record.forward_trades >= MIN_PAPER_FORWARD_TRADES:
            passed.append("forward_trades_ge_20")
        else:
            blocking.append("forward_trades_lt_20")

        if float(record.live_vs_backtest_slippage_ratio) <= MAX_PAPER_SLIPPAGE_RATIO:
            passed.append("slippage_ratio_le_2_0x")
        else:
            blocking.append("slippage_ratio_gt_2_0x")

        if float(record.forward_sharpe) >= MIN_PAPER_FORWARD_SHARPE:
            passed.append("forward_sharpe_ge_0_50")
        else:
            blocking.append("forward_sharpe_lt_0_50")

        if float(record.max_dd_pct) <= safe_dd_limit:
            passed.append("max_dd_le_dd_limit")
        else:
            blocking.append("drawdown_limit_breach")

        if not blocking:
            next_stage = GraduationStage.TESTNET_VERIFIED
            decision = GraduationDecision.PROMOTE
        else:
            next_stage = GraduationStage.PAPER_MARATHON
            decision = GraduationDecision.HOLD

    # Precedence 6: Stage 4 -> 5 (TESTNET_VERIFIED -> STAGED_MAINNET_CANDIDATE)
    elif stage == GraduationStage.TESTNET_VERIFIED:
        if record.testnet_days >= MIN_TESTNET_DAYS:
            passed.append("testnet_days_ge_14")
        else:
            blocking.append("testnet_days_lt_14")

        if record.reconciliation_breaks == 0:
            passed.append("reconciliation_breaks_eq_0")
        else:
            blocking.append("reconciliation_breaks_gt_0")

        if fee_verified:
            passed.append("fee_schedule_verified")
        else:
            blocking.append("fee_schedule_unverified")

        if record.forward_days >= MIN_STAGED_FORWARD_DAYS:
            passed.append("forward_days_ge_28")
        else:
            blocking.append("forward_days_lt_28")

        if not blocking:
            next_stage = GraduationStage.STAGED_MAINNET_CANDIDATE
            # Reaching STAGED_MAINNET_CANDIDATE hits the HUMAN-GATED HARD WALL:
            # live capital remains strictly $0.00 until verified owner sign-off at staged review.
            if not owner_approved or owner_cap_usd <= _ZERO:
                decision = GraduationDecision.AWAITING_OWNER_SIGNOFF
                blocking.extend(owner_human_blocks)
            else:
                decision = GraduationDecision.PROMOTE
        else:
            next_stage = GraduationStage.TESTNET_VERIFIED
            decision = GraduationDecision.HOLD

    # Precedence 7: Stage 5 -> 6 (STAGED_MAINNET_CANDIDATE -> LIVE_ALLOCATED: HUMAN HARD WALL)
    elif stage == GraduationStage.STAGED_MAINNET_CANDIDATE:
        prereq_blocks: List[str] = []
        if record.lookahead_shuffling_passed is True:
            passed.append("lookahead_shuffling_passed")
        else:
            prereq_blocks.append("lookahead_shuffling_not_passed")

        if record.security_audit_passed is True:
            passed.append("security_audit_passed")
        else:
            prereq_blocks.append("security_audit_not_passed")

        cert_passed, cert_blocks = _evaluate_certification_gates(record)
        passed.extend(cert_passed)
        prereq_blocks.extend(cert_blocks)

        if record.testnet_days >= MIN_TESTNET_DAYS:
            passed.append("testnet_days_ge_14")
        else:
            prereq_blocks.append("testnet_days_lt_14")

        if record.reconciliation_breaks == 0:
            passed.append("reconciliation_breaks_eq_0")
        else:
            prereq_blocks.append("reconciliation_breaks_gt_0")

        if fee_verified:
            passed.append("fee_schedule_verified")
        else:
            prereq_blocks.append("fee_schedule_unverified")

        if record.forward_days >= MIN_STAGED_FORWARD_DAYS and staged_ramp_cap > _ZERO:
            passed.append("forward_days_ge_28")
        else:
            prereq_blocks.append("forward_days_lt_28")

        human_blocks = list(owner_human_blocks)
        other_human_blocks = [
            b for b in human_blocks
            if b not in ("REVIEW_TIMESTAMP_REQUIRED", "owner_approval_as_of_utc_required")
        ]
        if as_of_param_dt is None:
            if not other_human_blocks:
                prereq_blocks.append("REVIEW_TIMESTAMP_REQUIRED")
            elif "REVIEW_TIMESTAMP_REQUIRED" not in human_blocks:
                human_blocks.append("REVIEW_TIMESTAMP_REQUIRED")
        if owner_approved and owner_cap_usd > _ZERO and as_of_param_dt is not None:
            passed.extend(owner_passed_gates)

        if prereq_blocks:
            next_stage = GraduationStage.STAGED_MAINNET_CANDIDATE
            decision = GraduationDecision.HOLD
            blocking.extend(prereq_blocks)
            blocking.extend(human_blocks)
        elif human_blocks or not owner_approved or owner_cap_usd <= _ZERO or as_of_param_dt is None:
            next_stage = GraduationStage.STAGED_MAINNET_CANDIDATE
            decision = GraduationDecision.AWAITING_OWNER_SIGNOFF
            blocking.extend(human_blocks)
        else:
            next_stage = GraduationStage.LIVE_ALLOCATED
            decision = GraduationDecision.PROMOTE
            cap_usd = min(staged_ramp_cap, owner_cap_usd)
            if total_cap_opt is not None:
                sleeve_cap_usd = _q_usd(total_cap_opt * max_sleeve_w)
                cap_usd = min(cap_usd, sleeve_cap_usd, total_cap_opt)
            recommended_usd_cap = _q_usd(cap_usd)
            live_capital_usd = recommended_usd_cap
            if total_cap_opt is not None and total_cap_opt > _ZERO:
                recommended_weight_cap = min(
                    float(recommended_usd_cap / total_cap_opt),
                    float(max_sleeve_w),
                )
            else:
                recommended_weight_cap = min(float(record.target_weight), float(max_sleeve_w))

    # Precedence 8: Stage 6 (LIVE_ALLOCATED continuous governance & cap clamping)
    else:  # GraduationStage.LIVE_ALLOCATED
        prereq_blocks = []
        if record.lookahead_shuffling_passed is True:
            passed.append("lookahead_shuffling_passed")
        else:
            prereq_blocks.append("lookahead_shuffling_not_passed")

        if record.security_audit_passed is True:
            passed.append("security_audit_passed")
        else:
            prereq_blocks.append("security_audit_not_passed")

        cert_passed, cert_blocks = _evaluate_certification_gates(record)
        passed.extend(cert_passed)
        prereq_blocks.extend(cert_blocks)

        if fee_verified:
            passed.append("fee_schedule_verified")
        else:
            prereq_blocks.append("fee_schedule_unverified")

        if record.reconciliation_breaks == 0:
            passed.append("reconciliation_breaks_eq_0")
        else:
            prereq_blocks.append("reconciliation_breaks_gt_0")

        if record.forward_days >= MIN_STAGED_FORWARD_DAYS and staged_ramp_cap > _ZERO:
            passed.append("forward_days_ge_28")
        else:
            prereq_blocks.append("forward_days_lt_28")

        human_blocks = list(owner_human_blocks)
        other_human_blocks = [
            b for b in human_blocks
            if b not in ("REVIEW_TIMESTAMP_REQUIRED", "owner_approval_as_of_utc_required")
        ]
        if as_of_param_dt is None:
            if not other_human_blocks:
                prereq_blocks.append("REVIEW_TIMESTAMP_REQUIRED")
            elif "REVIEW_TIMESTAMP_REQUIRED" not in human_blocks:
                human_blocks.append("REVIEW_TIMESTAMP_REQUIRED")
        if owner_approved and owner_cap_usd > _ZERO and as_of_param_dt is not None:
            passed.extend(owner_passed_gates)

        if prereq_blocks:
            next_stage = GraduationStage.STAGED_MAINNET_CANDIDATE
            decision = GraduationDecision.HOLD
            blocking.extend(prereq_blocks)
            blocking.extend(human_blocks)
        elif human_blocks or not owner_approved or owner_cap_usd <= _ZERO or as_of_param_dt is None:
            next_stage = GraduationStage.STAGED_MAINNET_CANDIDATE
            decision = GraduationDecision.AWAITING_OWNER_SIGNOFF
            blocking.extend(human_blocks)
        else:
            next_stage = GraduationStage.LIVE_ALLOCATED
            decision = GraduationDecision.HOLD
            cap_usd = min(staged_ramp_cap, owner_cap_usd)
            if total_cap_opt is not None:
                sleeve_cap_usd = _q_usd(total_cap_opt * max_sleeve_w)
                cap_usd = min(cap_usd, sleeve_cap_usd, total_cap_opt)
            recommended_usd_cap = _q_usd(cap_usd)
            live_capital_usd = recommended_usd_cap
            if total_cap_opt is not None and total_cap_opt > _ZERO:
                recommended_weight_cap = min(
                    float(recommended_usd_cap / total_cap_opt),
                    float(max_sleeve_w),
                )
            else:
                recommended_weight_cap = min(float(record.target_weight), float(max_sleeve_w))

    blocking = list(dict.fromkeys(blocking))
    passed = list(dict.fromkeys(passed))

    # Hard constitutional assertion: non-LIVE_ALLOCATED NEVER holds real-money capital
    if next_stage != GraduationStage.LIVE_ALLOCATED:
        recommended_usd_cap = _ZERO
        live_capital_usd = _ZERO
        recommended_weight_cap = 0.0

    shadow_weight_cap = STAGE_SHADOW_WEIGHT_CAPS[next_stage]
    provenance_tier = STAGE_PROVENANCE_TIER[next_stage]

    eval_body = {
        "strategy_id": record.strategy_id,
        "current_stage": stage.value,
        "next_stage": next_stage.value,
        "decision": decision.value,
        "blocking_gates": list(blocking),
        "passed_gates": list(passed),
        "recommended_weight_cap": _clean_float(recommended_weight_cap, 6),
        "recommended_usd_cap": _fmt_usd(recommended_usd_cap),
        "live_capital_usd": _fmt_usd(live_capital_usd),
        "eligible_staged_ramp_cap_usd": _fmt_usd(staged_ramp_cap),
        "owner_approved_cap_usd": _fmt_usd(owner_cap_usd),
        "owner_signed_approval": owner_approved,
        "fee_schedule_verified": fee_verified,
        "sentinel_prefix_sha256": sentinel.prefix_sha256,
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": LIVE_ORDER_CAPABLE,
    }
    evaluation_sha256 = compute_payload_sha256(eval_body, domain=f"{DOMAIN_TAG}:EVAL")

    return GraduationEvaluation(
        strategy_id=record.strategy_id,
        display_name=record.display_name,
        pillar=record.pillar,
        venue=record.venue,
        source_module=record.source_module,
        current_stage=stage,
        next_stage=next_stage,
        decision=decision,
        blocking_gates=tuple(blocking),
        passed_gates=tuple(passed),
        recommended_weight_cap=_clean_float(recommended_weight_cap, 6),
        shadow_weight_cap=_clean_float(shadow_weight_cap, 6),
        recommended_usd_cap=recommended_usd_cap,
        live_capital_usd=live_capital_usd,
        eligible_staged_ramp_cap_usd=staged_ramp_cap,
        owner_approved_cap_usd=owner_cap_usd,
        owner_signed_approval=owner_approved,
        fee_schedule_verified=fee_verified,
        forward_days=safe_forward_days,
        forward_weeks=_clean_float(forward_weeks, 4),
        provenance_tier=provenance_tier,
        decay_sentinel=sentinel,
        evaluation_sha256=evaluation_sha256,
        execution_mode=EXECUTION_MODE,
        live_order_capable=LIVE_ORDER_CAPABLE,
    )


# ---------------------------------------------------------------------------
# 3. Fleet Graduation Board & Exact Decimal Capital Conservation
# ---------------------------------------------------------------------------
def _allocate_exact_decimal_caps(
    raw_caps: Mapping[str, Decimal],
    total_capital_usd: Decimal,
    max_single_sleeve_weight: Decimal,
) -> Tuple[Dict[str, Decimal], bool]:
    """Enforce single-sleeve caps and exact cent-level budget conservation.

    Invariants guaranteed:
      1. `0 <= alloc[sid] <= raw_caps[sid]` for every `sid` (never raises any cap).
      2. `alloc[sid] <= round_half_up(total_capital_usd * max_single_sleeve_weight)`.
      3. `sum(alloc.values()) <= total_capital_usd` (exact Decimal, zero overflow).
    """
    sleeve_cap = _q_usd(total_capital_usd * max_single_sleeve_weight)
    clamped: Dict[str, Decimal] = {}
    scaling_applied = False

    for sid, raw_cap in raw_caps.items():
        c = _q_usd(max(_ZERO, raw_cap))
        bounded = min(c, sleeve_cap, total_capital_usd)
        if bounded < c:
            scaling_applied = True
        clamped[sid] = bounded

    total_clamped = sum(clamped.values(), _ZERO)
    if total_clamped <= total_capital_usd or total_clamped == _ZERO:
        return clamped, scaling_applied

    # Pro-rata scale down with ROUND_HALF_UP and deterministic overshoot cent-shave
    scaling_applied = True
    scaled: Dict[str, Decimal] = {}
    for sid, c in clamped.items():
        if c <= _ZERO:
            scaled[sid] = _ZERO
        else:
            prop = _q_usd((c * total_capital_usd) / total_clamped)
            scaled[sid] = min(prop, c, sleeve_cap, total_capital_usd)

    overshoot = sum(scaled.values(), _ZERO) - total_capital_usd
    if overshoot > _ZERO:
        cents_to_shave = int((overshoot / _CENT).to_integral_value(rounding=ROUND_HALF_UP))
        # Deterministic ordering: shave from largest allocation first, tie-break by strategy_id
        while cents_to_shave > 0:
            eligible = sorted(
                (sid for sid, val in scaled.items() if val >= _CENT),
                key=lambda s: (-scaled[s], s),
            )
            if not eligible:
                break
            for sid in eligible:
                if cents_to_shave <= 0:
                    break
                scaled[sid] = _q_usd(scaled[sid] - _CENT)
                cents_to_shave -= 1

    return scaled, scaling_applied


def run_graduation_board(
    records: Sequence[StrategyGraduationRecord],
    total_capital_usd: DecimalLike = DEFAULT_TOTAL_CAPITAL_USD,
    *,
    max_single_sleeve_weight: DecimalLike = DEFAULT_MAX_SINGLE_SLEEVE_WEIGHT,
    as_of_utc: Optional[str] = None,
    cusum_slack: float = DEFAULT_CUSUM_SLACK,
    cusum_threshold: float = DEFAULT_CUSUM_THRESHOLD,
    live: bool = False,
) -> GraduationBoardResult:
    """Evaluate a fleet of APEX strategies and solve exact Decimal live caps.

    Guarantees:
      - `live=True` raises `PermissionError`.
      - Rejects duplicate `strategy_id` entries.
      - Omitting `as_of_utc` (`None`) NEVER falls back to a hardcoded fixed date;
        every live-capital eligibility check fails closed (`REVIEW_TIMESTAMP_REQUIRED`
        and `$0.00` allocation).
      - Zero real-money allocation to any unapproved, quarantined, or non-live engine.
      - Exact cent-level conservation:
        `total_allocated_usd + unallocated_reserve_usd == total_capital_usd`.
    """
    assert_paper_shadow_only(live=live)
    clean_ts: Optional[str] = _validate_utc_iso(as_of_utc, "as_of_utc") if as_of_utc is not None else None
    total_cap = _parse_usd_decimal(total_capital_usd, "total_capital_usd", allow_zero=True)
    max_sleeve_w = _parse_weight_decimal(max_single_sleeve_weight, "max_single_sleeve_weight")

    seen_ids: set[str] = set()
    prelim_evals: List[GraduationEvaluation] = []
    raw_live_caps: Dict[str, Decimal] = {}

    for rec in records:
        if not isinstance(rec, StrategyGraduationRecord):
            raise TypeError(f"every record must be StrategyGraduationRecord, got {type(rec).__name__}")
        if rec.strategy_id in seen_ids:
            raise ValueError(f"duplicate strategy_id in graduation board: {rec.strategy_id!r}")
        seen_ids.add(rec.strategy_id)

        ev = evaluate_strategy_graduation(
            rec,
            total_capital_usd=None,
            max_single_sleeve_weight=max_sleeve_w,
            as_of_utc=clean_ts,
            cusum_slack=cusum_slack,
            cusum_threshold=cusum_threshold,
            live=False,
        )
        prelim_evals.append(ev)
        if ev.next_stage == GraduationStage.LIVE_ALLOCATED:
            raw_live_caps[ev.strategy_id] = ev.live_capital_usd
        else:
            raw_live_caps[ev.strategy_id] = _ZERO

    final_caps, scaling_applied = _allocate_exact_decimal_caps(
        raw_live_caps,
        total_capital_usd=total_cap,
        max_single_sleeve_weight=max_sleeve_w,
    )

    final_evals: List[GraduationEvaluation] = []
    weights: Dict[str, float] = {}
    stage_counts: Dict[str, int] = {s.value: 0 for s in LIFECYCLE_STAGE_ORDER}
    decision_counts: Dict[str, int] = {d.value: 0 for d in GraduationDecision}
    quarantined_ids: List[str] = []
    awaiting_signoff_ids: List[str] = []
    live_allocated_ids: List[str] = []

    for ev in prelim_evals:
        alloc_usd = final_caps[ev.strategy_id] if ev.next_stage == GraduationStage.LIVE_ALLOCATED else _ZERO
        w_cap = _clean_float(float(alloc_usd / total_cap), 6) if (total_cap > _ZERO and alloc_usd > _ZERO) else 0.0

        updated_eval_body = {
            "strategy_id": ev.strategy_id,
            "current_stage": ev.current_stage.value,
            "next_stage": ev.next_stage.value,
            "decision": ev.decision.value,
            "blocking_gates": list(ev.blocking_gates),
            "passed_gates": list(ev.passed_gates),
            "recommended_weight_cap": w_cap,
            "recommended_usd_cap": _fmt_usd(alloc_usd),
            "live_capital_usd": _fmt_usd(alloc_usd),
            "eligible_staged_ramp_cap_usd": _fmt_usd(ev.eligible_staged_ramp_cap_usd),
            "owner_approved_cap_usd": _fmt_usd(ev.owner_approved_cap_usd),
            "owner_signed_approval": ev.owner_signed_approval,
            "fee_schedule_verified": ev.fee_schedule_verified,
            "sentinel_prefix_sha256": ev.decay_sentinel.prefix_sha256,
            "execution_mode": EXECUTION_MODE,
            "live_order_capable": LIVE_ORDER_CAPABLE,
        }
        updated_sha = compute_payload_sha256(updated_eval_body, domain=f"{DOMAIN_TAG}:EVAL")

        final_ev = replace(
            ev,
            recommended_weight_cap=w_cap,
            recommended_usd_cap=alloc_usd,
            live_capital_usd=alloc_usd,
            evaluation_sha256=updated_sha,
        )
        final_evals.append(final_ev)
        weights[final_ev.strategy_id] = w_cap
        stage_counts[final_ev.next_stage.value] += 1
        decision_counts[final_ev.decision.value] += 1

        if final_ev.next_stage == GraduationStage.DECAY_QUARANTINED:
            quarantined_ids.append(final_ev.strategy_id)
        elif final_ev.decision == GraduationDecision.AWAITING_OWNER_SIGNOFF:
            awaiting_signoff_ids.append(final_ev.strategy_id)
        elif final_ev.next_stage == GraduationStage.LIVE_ALLOCATED:
            live_allocated_ids.append(final_ev.strategy_id)

    total_allocated = _q_usd(sum(final_caps.values(), _ZERO))
    unallocated_reserve = _q_usd(total_cap - total_allocated)
    budget_conserved = (
        total_allocated >= _ZERO
        and unallocated_reserve >= _ZERO
        and total_allocated <= total_cap
        and (total_allocated + unallocated_reserve) == total_cap
    )

    board_body = {
        "as_of_utc": clean_ts,
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "total_capital_usd": _fmt_usd(total_cap),
        "total_allocated_usd": _fmt_usd(total_allocated),
        "unallocated_reserve_usd": _fmt_usd(unallocated_reserve),
        "max_single_sleeve_weight": f"{max_sleeve_w:.4f}",
        "budget_conserved": budget_conserved,
        "scaling_applied": scaling_applied,
        "stage_counts": stage_counts,
        "decision_counts": decision_counts,
        "allocations_usd": {k: _fmt_usd(v) for k, v in final_caps.items()},
        "evaluation_hashes": [ev.evaluation_sha256 for ev in final_evals],
    }
    board_sha256 = compute_payload_sha256(board_body, domain=f"{DOMAIN_TAG}:BOARD")

    return GraduationBoardResult(
        as_of_utc=clean_ts,
        total_capital_usd=total_cap,
        total_allocated_usd=total_allocated,
        unallocated_reserve_usd=unallocated_reserve,
        max_single_sleeve_weight=max_sleeve_w,
        budget_conserved=budget_conserved,
        scaling_applied=scaling_applied,
        stage_counts=stage_counts,
        decision_counts=decision_counts,
        quarantined_ids=tuple(quarantined_ids),
        awaiting_signoff_ids=tuple(awaiting_signoff_ids),
        live_allocated_ids=tuple(live_allocated_ids),
        evaluations=tuple(final_evals),
        allocations_usd=dict(final_caps),
        weights=weights,
        board_sha256=board_sha256,
        execution_mode=EXECUTION_MODE,
        live_order_capable=LIVE_ORDER_CAPABLE,
    )


# ---------------------------------------------------------------------------
# 4. Deterministic Multi-Pillar APEX Representative Fleet & Summary Builder
# ---------------------------------------------------------------------------
def _deterministic_daily_returns(
    tag: str,
    n_days: int,
    *,
    daily_mean: float,
    daily_vol: float,
    decay_tail_days: int = 0,
    decay_daily_mean: float = -0.008,
) -> Tuple[float, ...]:
    """Generate a reproducible offline daily return stream (zero wall-clock / OS entropy)."""
    seed_bytes = hashlib.sha256(f"{DOMAIN_TAG}:FLEET:{tag}".encode("utf-8")).digest()
    rng = random.Random(int.from_bytes(seed_bytes[:8], "big"))
    out: List[float] = []
    healthy_days = max(0, n_days - decay_tail_days)
    for _ in range(healthy_days):
        # Bounded symmetric triangular noise centered at daily_mean
        eps = (rng.random() + rng.random() - 1.0) * math.sqrt(6.0) * daily_vol
        out.append(_clean_float(daily_mean + eps, 6))
    for _ in range(decay_tail_days):
        eps = (rng.random() + rng.random() - 1.0) * math.sqrt(6.0) * (daily_vol * 0.5)
        out.append(_clean_float(decay_daily_mean + eps, 6))
    return tuple(out)


def build_representative_fleet() -> Tuple[StrategyGraduationRecord, ...]:
    """Return a deterministic 13-strategy multi-pillar APEX fleet spanning all 7 stages.

    Strictly offline preview records (`OFFLINE_CERTIFICATION_PREVIEW`); contains zero
    live exchange state and zero real-money execution authorization.
    """
    fwd_clock: Dict[str, Any] = {
        "data_age_hours": 0.1667,
        "clock_skew_s": 0.0,
        "event_ts_ms": DEFAULT_SIM_EVENT_TS_MS,
        "arrival_ts_ms": DEFAULT_SIM_ARRIVAL_TS_MS,
        "decision_ts_ms": DEFAULT_SIM_DECISION_TS_MS,
    }
    return (
        # 1. LIVE_ALLOCATED (healthy, owner-signed $25k cap, 14 forward weeks -> $25k ramp tier)
        StrategyGraduationRecord(
            strategy_id="hl_core_carry_v2",
            display_name="HL Core Funding Carry v2",
            pillar="core_carry_mean_rev",
            venue="hyperliquid",
            account="hl_pilot_main",
            source_module="apex/fund/hl_shadow.py",
            current_stage=GraduationStage.LIVE_ALLOCATED,
            lookahead_shuffling_passed=True,
            cost_2x_net_sharpe=1.48,
            pbo=0.14,
            crises_survived=7,
            security_audit_passed=True,
            dsr=0.96,
            certification_passed=True,
            certification_version=DEFAULT_OFFLINE_CERT_VERSION,
            evidence_version="EV_HL_CORE_CARRY_V2_2026_11_22",
            expected_sharpe=1.60,
            fee_model_explicit=True,
            paper_runner_attached=True,
            forward_days=98,
            forward_trades=184,
            live_vs_backtest_slippage_ratio=1.18,
            forward_sharpe=1.52,
            max_dd_pct=0.041,
            dd_limit=0.10,
            testnet_days=42,
            reconciliation_breaks=0,
            fee_schedule_verified=True,
            owner_signed_approval=True,
            owner_approved_cap_usd=Decimal("25000.00"),
            owner_signoff_ref="SIM_OFFLINE_SIGNOFF_PILOT_01",
            owner_approval=OwnerApproval(
                strategy_id="hl_core_carry_v2",
                venue="hyperliquid",
                account="hl_pilot_main",
                approved_cap_usd=Decimal("25000.00"),
                evidence_version="EV_HL_CORE_CARRY_V2_2026_11_22",
                expires_at_utc=DEFAULT_SIM_EXPIRES_AT_UTC,
                signoff_ref="SIM_OFFLINE_SIGNOFF_PILOT_01",
                verified=True,
            ),
            daily_returns=_deterministic_daily_returns("hl_core_carry_v2", 60, daily_mean=0.0009, daily_vol=0.0045),
            realized_slippage_bps=2.3,
            modeled_slippage_bps=2.0,
            target_weight=0.15,
            **fwd_clock,
        ),
        # 2. STAGED_MAINNET_CANDIDATE -> PROMOTE to LIVE_ALLOCATED ($5k pilot ramp tier)
        StrategyGraduationRecord(
            strategy_id="stack_core_carry_3x",
            display_name="Stack Core Carry 3x Pilot",
            pillar="core_carry_mean_rev",
            venue="hyperliquid",
            account="hl_pilot_main",
            source_module="apex/fund/strategy_stack_orchestrator.py",
            current_stage=GraduationStage.STAGED_MAINNET_CANDIDATE,
            lookahead_shuffling_passed=True,
            cost_2x_net_sharpe=1.35,
            pbo=0.18,
            crises_survived=7,
            security_audit_passed=True,
            dsr=0.94,
            certification_passed=True,
            certification_version=DEFAULT_OFFLINE_CERT_VERSION,
            evidence_version="EV_STACK_CORE_CARRY_3X_2026_11_22",
            expected_sharpe=1.45,
            fee_model_explicit=True,
            paper_runner_attached=True,
            forward_days=42,
            forward_trades=76,
            live_vs_backtest_slippage_ratio=1.24,
            forward_sharpe=1.31,
            max_dd_pct=0.036,
            dd_limit=0.10,
            testnet_days=28,
            reconciliation_breaks=0,
            fee_schedule_verified=True,
            owner_signed_approval=True,
            owner_approved_cap_usd=Decimal("5000.00"),
            owner_signoff_ref="SIM_OFFLINE_SIGNOFF_PILOT_02",
            owner_approval=OwnerApproval(
                strategy_id="stack_core_carry_3x",
                venue="hyperliquid",
                account="hl_pilot_main",
                approved_cap_usd=Decimal("5000.00"),
                evidence_version="EV_STACK_CORE_CARRY_3X_2026_11_22",
                expires_at_utc=DEFAULT_SIM_EXPIRES_AT_UTC,
                signoff_ref="SIM_OFFLINE_SIGNOFF_PILOT_02",
                verified=True,
            ),
            daily_returns=_deterministic_daily_returns("stack_core_carry_3x", 42, daily_mean=0.0008, daily_vol=0.0048),
            realized_slippage_bps=2.4,
            modeled_slippage_bps=2.0,
            target_weight=0.10,
            **fwd_clock,
        ),
        # 3. STAGED_MAINNET_CANDIDATE -> AWAITING_OWNER_SIGNOFF (human hard wall blocks $0.00 live)
        StrategyGraduationRecord(
            strategy_id="basis_term_structure_alpha",
            display_name="Basis Term-Structure Roll Alpha",
            pillar="term_structure_yield_arb",
            venue="hyperliquid",
            source_module="apex/alpha/basis_term_structure_alpha.py",
            current_stage=GraduationStage.STAGED_MAINNET_CANDIDATE,
            lookahead_shuffling_passed=True,
            cost_2x_net_sharpe=1.62,
            pbo=0.12,
            crises_survived=7,
            security_audit_passed=True,
            dsr=0.97,
            certification_passed=True,
            certification_version=DEFAULT_OFFLINE_CERT_VERSION,
            evidence_version="EV_BASIS_TERM_2026_11_22",
            expected_sharpe=1.70,
            fee_model_explicit=True,
            paper_runner_attached=True,
            forward_days=70,
            forward_trades=92,
            live_vs_backtest_slippage_ratio=1.15,
            forward_sharpe=1.55,
            max_dd_pct=0.032,
            dd_limit=0.10,
            testnet_days=24,
            reconciliation_breaks=0,
            fee_schedule_verified=True,
            owner_signed_approval=False,
            owner_approved_cap_usd=_ZERO,
            daily_returns=_deterministic_daily_returns("basis_term_structure_alpha", 45, daily_mean=0.0009, daily_vol=0.0042),
            realized_slippage_bps=2.2,
            modeled_slippage_bps=2.0,
            target_weight=0.15,
            **fwd_clock,
        ),
        # 4. TESTNET_VERIFIED -> STAGED_MAINNET_CANDIDATE (AWAITING_OWNER_SIGNOFF, $0.00 live)
        StrategyGraduationRecord(
            strategy_id="weekend_fade_v2_meta",
            display_name="Weekend Fade v2 Meta-Label",
            pillar="core_carry_mean_rev",
            venue="hyperliquid",
            source_module="apex/fund/apex_prime_superstack.py",
            current_stage=GraduationStage.TESTNET_VERIFIED,
            lookahead_shuffling_passed=True,
            cost_2x_net_sharpe=1.12,
            pbo=0.22,
            crises_survived=7,
            security_audit_passed=True,
            dsr=0.92,
            certification_passed=True,
            certification_version=DEFAULT_OFFLINE_CERT_VERSION,
            evidence_version="EV_WEEKEND_FADE_V2_2026_11_22",
            expected_sharpe=1.25,
            fee_model_explicit=True,
            paper_runner_attached=True,
            forward_days=35,
            forward_trades=54,
            live_vs_backtest_slippage_ratio=1.30,
            forward_sharpe=1.10,
            max_dd_pct=0.044,
            dd_limit=0.10,
            testnet_days=21,
            reconciliation_breaks=0,
            fee_schedule_verified=True,
            owner_signed_approval=False,
            owner_approved_cap_usd=_ZERO,
            daily_returns=_deterministic_daily_returns("weekend_fade_v2_meta", 35, daily_mean=0.0007, daily_vol=0.0045),
            realized_slippage_bps=2.5,
            modeled_slippage_bps=2.0,
            target_weight=0.10,
            **fwd_clock,
        ),
        # 5. TESTNET_VERIFIED -> HOLD (blocked by unverified Deribit options fee schedule)
        StrategyGraduationRecord(
            strategy_id="vol_surface_skew_tail_hedge",
            display_name="SVI Skew Arb & Funding Put Hedge",
            pillar="options_tail_hedge",
            venue="deribit",
            source_module="apex/options/vol_surface_tail_hedge.py",
            current_stage=GraduationStage.TESTNET_VERIFIED,
            lookahead_shuffling_passed=True,
            cost_2x_net_sharpe=1.28,
            pbo=0.16,
            crises_survived=7,
            security_audit_passed=True,
            dsr=0.95,
            certification_passed=True,
            certification_version=DEFAULT_OFFLINE_CERT_VERSION,
            evidence_version="EV_VOL_SURFACE_2026_11_22",
            expected_sharpe=1.35,
            fee_model_explicit=True,
            paper_runner_attached=True,
            forward_days=32,
            forward_trades=48,
            live_vs_backtest_slippage_ratio=1.40,
            forward_sharpe=1.18,
            max_dd_pct=0.038,
            dd_limit=0.10,
            testnet_days=18,
            reconciliation_breaks=0,
            fee_schedule_verified=False,  # GROUND_TRUTH §1.2 Deribit options unverified
            owner_signed_approval=False,
            owner_approved_cap_usd=_ZERO,
            daily_returns=_deterministic_daily_returns("vol_surface_skew_tail_hedge", 32, daily_mean=0.0007, daily_vol=0.0046),
            realized_slippage_bps=2.8,
            modeled_slippage_bps=2.0,
            target_weight=0.10,
            **fwd_clock,
        ),
        # 6. PAPER_MARATHON -> PROMOTE to TESTNET_VERIFIED
        StrategyGraduationRecord(
            strategy_id="liquidation_cascade_rebound",
            display_name="Liquidation Cascade Rebound",
            pillar="microstructure_mechanical_flow",
            venue="hyperliquid",
            source_module="apex/alpha/liquidation_cascade_rebound.py",
            current_stage=GraduationStage.PAPER_MARATHON,
            lookahead_shuffling_passed=True,
            cost_2x_net_sharpe=1.31,
            pbo=0.19,
            crises_survived=7,
            security_audit_passed=True,
            dsr=0.93,
            certification_passed=True,
            certification_version=DEFAULT_OFFLINE_CERT_VERSION,
            evidence_version="EV_LIQ_CASCADE_2026_11_22",
            expected_sharpe=1.40,
            fee_model_explicit=True,
            paper_runner_attached=True,
            forward_days=22,
            forward_trades=46,
            live_vs_backtest_slippage_ratio=1.35,
            forward_sharpe=1.42,
            max_dd_pct=0.048,
            dd_limit=0.10,
            testnet_days=0,
            reconciliation_breaks=0,
            fee_schedule_verified=False,
            daily_returns=_deterministic_daily_returns("liquidation_cascade_rebound", 22, daily_mean=0.0008, daily_vol=0.0050),
            realized_slippage_bps=2.7,
            modeled_slippage_bps=2.0,
            target_weight=0.10,
            **fwd_clock,
        ),
        # 7. PAPER_MARATHON -> HOLD (forward_days=10 < 14, forward_trades=14 < 20)
        StrategyGraduationRecord(
            strategy_id="lst_peg_yield_arb",
            display_name="LST Peg & Staking Yield Arb",
            pillar="term_structure_yield_arb",
            venue="hyperevm",
            source_module="apex/alpha/lst_peg_yield_arb.py",
            current_stage=GraduationStage.PAPER_MARATHON,
            lookahead_shuffling_passed=True,
            cost_2x_net_sharpe=1.05,
            pbo=0.21,
            crises_survived=7,
            security_audit_passed=True,
            dsr=0.91,
            certification_passed=True,
            certification_version=DEFAULT_OFFLINE_CERT_VERSION,
            evidence_version="EV_LST_PEG_2026_11_22",
            expected_sharpe=1.15,
            fee_model_explicit=True,
            paper_runner_attached=True,
            forward_days=10,
            forward_trades=14,
            live_vs_backtest_slippage_ratio=1.12,
            forward_sharpe=0.95,
            max_dd_pct=0.022,
            dd_limit=0.10,
            daily_returns=_deterministic_daily_returns("lst_peg_yield_arb", 10, daily_mean=0.0005, daily_vol=0.0032),
            realized_slippage_bps=2.2,
            modeled_slippage_bps=2.0,
            target_weight=0.10,
            **fwd_clock,
        ),
        # 8. OFFLINE_CERTIFIED -> PROMOTE to PAPER_MARATHON
        StrategyGraduationRecord(
            strategy_id="cross_venue_funding_arb",
            display_name="Cross-Venue Funding Dispersion Arb",
            pillar="cross_venue_defi_arb",
            venue="hyperliquid_binance",
            source_module="apex/strategies/cross_venue_arb.py",
            current_stage=GraduationStage.OFFLINE_CERTIFIED,
            lookahead_shuffling_passed=True,
            cost_2x_net_sharpe=1.22,
            pbo=0.17,
            crises_survived=7,
            security_audit_passed=True,
            dsr=0.93,
            certification_passed=True,
            certification_version=DEFAULT_OFFLINE_CERT_VERSION,
            evidence_version="EV_CROSS_VENUE_2026_11_22",
            expected_sharpe=1.30,
            fee_model_explicit=True,
            paper_runner_attached=True,
            target_weight=0.10,
        ),
        # 9. OFFLINE_CERTIFIED -> HOLD (paper runner not yet attached)
        StrategyGraduationRecord(
            strategy_id="rough_vol_variance_arb",
            display_name="Rough-Vol Variance Swap RV",
            pillar="volatility_convexity",
            venue="deribit",
            source_module="apex/strategies/rough_vol_variance_arb.py",
            current_stage=GraduationStage.OFFLINE_CERTIFIED,
            lookahead_shuffling_passed=True,
            cost_2x_net_sharpe=0.92,
            pbo=0.24,
            crises_survived=7,
            security_audit_passed=True,
            dsr=0.91,
            certification_passed=True,
            certification_version=DEFAULT_OFFLINE_CERT_VERSION,
            evidence_version="EV_ROUGH_VOL_2026_11_22",
            expected_sharpe=1.05,
            fee_model_explicit=True,
            paper_runner_attached=False,
            target_weight=0.10,
        ),
        # 10. RESEARCH -> PROMOTE to OFFLINE_CERTIFIED
        StrategyGraduationRecord(
            strategy_id="stat_arb_pca_v2",
            display_name="Orthogonal PCA Stat-Arb v2",
            pillar="trend_structural_event",
            venue="hyperliquid",
            source_module="apex/strategies/stat_arb_pca.py",
            current_stage=GraduationStage.RESEARCH,
            lookahead_shuffling_passed=True,
            cost_2x_net_sharpe=1.18,
            pbo=0.19,
            crises_survived=7,
            security_audit_passed=True,
            dsr=0.92,
            certification_passed=True,
            certification_version=DEFAULT_OFFLINE_CERT_VERSION,
            evidence_version="EV_STAT_ARB_PCA_V2_2026_11_22",
            expected_sharpe=1.25,
            target_weight=0.10,
        ),
        # 11. RESEARCH -> HOLD (fails 2x cost Sharpe, PBO, DSR, certification, and 7-crisis survival)
        StrategyGraduationRecord(
            strategy_id="flashloan_atomic_mev",
            display_name="HyperEVM Atomic Flashloan Candidate",
            pillar="cross_venue_defi_arb",
            venue="hyperevm",
            source_module="apex/strategies/flashloan_master_engine.py",
            current_stage=GraduationStage.RESEARCH,
            lookahead_shuffling_passed=True,
            cost_2x_net_sharpe=0.38,
            pbo=0.54,
            crises_survived=5,
            security_audit_passed=True,
            dsr=0.41,
            certification_passed=False,
            certification_version="",
            expected_sharpe=0.80,
            target_weight=0.05,
        ),
        # 12. LIVE_ALLOCATED -> IMMEDIATE DEMOTE_QUARANTINE via CUSUM regime breakdown + slippage drift
        StrategyGraduationRecord(
            strategy_id="high_freq_ofi_maker_legacy",
            display_name="Legacy OFI Maker (Regime Decay Detected)",
            pillar="microstructure_mechanical_flow",
            venue="hyperliquid",
            account="hl_pilot_main",
            source_module="apex/strategies/microstructure_alpha.py",
            current_stage=GraduationStage.LIVE_ALLOCATED,
            lookahead_shuffling_passed=True,
            cost_2x_net_sharpe=0.96,
            pbo=0.23,
            crises_survived=7,
            security_audit_passed=True,
            dsr=0.91,
            certification_passed=True,
            certification_version=DEFAULT_OFFLINE_CERT_VERSION,
            evidence_version="EV_OFI_LEGACY_2026_11_22",
            expected_sharpe=1.50,
            fee_model_explicit=True,
            paper_runner_attached=True,
            forward_days=64,
            forward_trades=310,
            live_vs_backtest_slippage_ratio=3.10,
            forward_sharpe=-0.45,
            max_dd_pct=0.118,
            dd_limit=0.10,
            testnet_days=28,
            reconciliation_breaks=0,
            fee_schedule_verified=True,
            owner_signed_approval=True,
            owner_approved_cap_usd=Decimal("25000.00"),
            owner_signoff_ref="SIM_OFFLINE_SIGNOFF_LEGACY_03",
            owner_approval=OwnerApproval(
                strategy_id="high_freq_ofi_maker_legacy",
                venue="hyperliquid",
                account="hl_pilot_main",
                approved_cap_usd=Decimal("25000.00"),
                evidence_version="EV_OFI_LEGACY_2026_11_22",
                expires_at_utc=DEFAULT_SIM_EXPIRES_AT_UTC,
                signoff_ref="SIM_OFFLINE_SIGNOFF_LEGACY_03",
                verified=True,
            ),
            daily_returns=_deterministic_daily_returns(
                "high_freq_ofi_maker_legacy",
                50,
                daily_mean=0.0007,
                daily_vol=0.0040,
                decay_tail_days=18,
                decay_daily_mean=-0.0075,
            ),
            realized_slippage_bps=6.2,
            modeled_slippage_bps=2.0,
            target_weight=0.10,
            **fwd_clock,
        ),
        # 13. DECAY_QUARANTINED -> Sticky HOLD at $0.00 / 0.0 weight
        StrategyGraduationRecord(
            strategy_id="carry_momentum_v1_deprecated",
            display_name="Carry Momentum v1 (Quarantined)",
            pillar="trend_structural_event",
            venue="hyperliquid",
            source_module="apex/strategies/funding_persistence.py",
            current_stage=GraduationStage.DECAY_QUARANTINED,
            lookahead_shuffling_passed=True,
            cost_2x_net_sharpe=0.62,
            pbo=0.31,
            crises_survived=7,
            security_audit_passed=True,
            expected_sharpe=1.10,
            forward_days=45,
            forward_trades=88,
            max_dd_pct=0.135,
            dd_limit=0.10,
            owner_signed_approval=False,
            owner_approved_cap_usd=_ZERO,
            realized_slippage_bps=5.4,
            modeled_slippage_bps=2.0,
            target_weight=0.0,
            **fwd_clock,
        ),
    )


def build_graduation_pipeline_summary(
    total_capital_usd: DecimalLike = 200_000.0,
    *,
    as_of_utc: Optional[str] = None,
    max_single_sleeve_weight: DecimalLike = DEFAULT_MAX_SINGLE_SLEEVE_WEIGHT,
    records: Optional[Sequence[StrategyGraduationRecord]] = None,
    live: bool = False,
) -> Dict[str, Any]:
    """Build strict RFC-8259 JSON summary telemetry for the APEX Graduation Pipeline.

    Evaluates the representative multi-pillar APEX fleet (or supplied `records`)
    across all 7 lifecycle stages, verifies exact `Decimal` capital conservation
    and human-gate enforcement, and seals the payload with a 64-hex SHA-256 digest.

    When caller supplies custom `records` and omits `as_of_utc`, NO hardcoded date
    is substituted — live-capital eligibility fails closed (`REVIEW_TIMESTAMP_REQUIRED`
    / `$0.00`). Only the built-in offline representative preview fixture (`records=None`)
    anchors to `DEFAULT_AS_OF_UTC` when `as_of_utc` is omitted.
    """
    assert_paper_shadow_only(live=live)
    if records is None:
        fleet = build_representative_fleet()
        effective_as_of: Optional[str] = DEFAULT_AS_OF_UTC if as_of_utc is None else as_of_utc
    else:
        fleet = tuple(records)
        effective_as_of = as_of_utc
    board = run_graduation_board(
        fleet,
        total_capital_usd=total_capital_usd,
        max_single_sleeve_weight=max_single_sleeve_weight,
        as_of_utc=effective_as_of,
        live=False,
    )

    unapproved_or_quarantined_live_usd = sum(
        (
            ev.live_capital_usd
            for ev in board.evaluations
            if (not ev.owner_signed_approval)
            or (ev.next_stage != GraduationStage.LIVE_ALLOCATED)
            or (ev.next_stage == GraduationStage.DECAY_QUARANTINED)
        ),
        _ZERO,
    )

    payload: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "provenance": PROVENANCE_OFFLINE_PREVIEW,
        "execution_mode": EXECUTION_MODE,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "is_live_data": False,
        "live_claims": False,
        "disclaimer": (
            "OFFLINE_CERTIFICATION_PREVIEW — deterministic strategy graduation & "
            "live-decay governance simulation only. Contains ZERO live order "
            "authority, ZERO armed mainnet claims, and cannot raise real-money caps "
            "without explicit owner sign-off."
        ),
        "as_of_utc": board.as_of_utc,
        "firm_registry_trials": FIRM_REGISTRY_TRIALS,
        "firm_sr_sd": FIRM_SR_SD,
        "lifecycle_stages": [s.value for s in LIFECYCLE_STAGE_ORDER],
        "staged_ramp_ladder_usd": [
            {"min_forward_weeks": wks, "min_forward_days": wks * 7, "cap_usd": _fmt_usd(cap)}
            for wks, cap in STAGED_RAMP_TIERS
        ],
        "fleet_count": len(board.evaluations),
        "stage_counts": dict(board.stage_counts),
        "decision_counts": dict(board.decision_counts),
        "capital_summary": {
            "total_capital_usd": _fmt_usd(board.total_capital_usd),
            "total_allocated_usd": _fmt_usd(board.total_allocated_usd),
            "unallocated_reserve_usd": _fmt_usd(board.unallocated_reserve_usd),
            "max_single_sleeve_weight": f"{board.max_single_sleeve_weight:.4f}",
            "budget_conserved": board.budget_conserved,
            "scaling_applied": board.scaling_applied,
            "unapproved_or_quarantined_live_usd": _fmt_usd(unapproved_or_quarantined_live_usd),
        },
        "quarantined_ids": list(board.quarantined_ids),
        "awaiting_signoff_ids": list(board.awaiting_signoff_ids),
        "live_allocated_ids": list(board.live_allocated_ids),
        "board": board.to_dict(include_series=False),
    }

    summary_sha256 = compute_payload_sha256(payload, domain=f"{DOMAIN_TAG}:SUMMARY")
    payload["summary_sha256"] = summary_sha256
    # Validate strict RFC-8259 serializability before returning
    _canonical_json_dumps(payload)
    return _sanitize_json(payload)


# ---------------------------------------------------------------------------
# Wave 29-C: Strict Graduation V2 (Tight <5% FP Bar, prefix_sha256 Causality,
# Closed-Failure Blocklist, Drift Hard-Blocklist & O4 Self-Defence Freeze)
# ---------------------------------------------------------------------------
SCHEMA_VERSION_V2: str = "APEX_WAVE29C_AUTO_GRADUATION_V2"

TIGHT_MIN_OBS: int = 90
TIGHT_MIN_ACTIVE_OBS: int = 60
TIGHT_MIN_COVERAGE_RATIO: Decimal = Decimal("0.90")
TIGHT_MIN_SHARPE: Decimal = Decimal("0.75")
TIGHT_MIN_T_STAT: Decimal = Decimal("1.80")
TIGHT_MIN_DSR: Decimal = Decimal("0.50")
TIGHT_MAX_DRAWDOWN: Decimal = Decimal("0.20")
TIGHT_MIN_NET_RETURN: Decimal = Decimal("0")
TIGHT_CANDIDATE_POOL_SR_SD: Decimal = Decimal("0.25")
_TIGHT_Q6: Decimal = Decimal("0.000001")
_TIGHT_EULER_GAMMA: float = 0.5772156649015329
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")

CLOSED_FAILURE_FAMILIES: frozenset[str] = frozenset(
    {
        "roc_reset",
        "buy_the_breakers",
        "lead_lag",
        "hour_season",
        "round_numbers",
        "stopgrid",
        "xyz_mom",
        "cascade_fade",
        "futures_delist",
    }
)

DRIFT_PROGRAM_ID: str = "dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH"
DRIFT_HARD_BLOCKLIST: frozenset[str] = frozenset(
    {
        "drift",
        "drift_v2",
        "driftv2",
        "drift-v2",
        "drift_protocol",
        "driftprotocol",
        DRIFT_PROGRAM_ID.lower(),
    }
)


def _v2_norm_cdf(z: float) -> float:
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def _v2_norm_ppf(p: float) -> float:
    p_c = max(1e-12, min(1.0 - 1e-12, float(p)))
    a = (
        -3.969683028665376e01,
        2.209460984245205e02,
        -2.759285104469687e02,
        1.383577518672690e02,
        -3.066479806614716e01,
        2.506628277459239e00,
    )
    b = (
        -5.447609879822406e01,
        1.615858368580409e02,
        -1.556989798598866e02,
        6.680131188771972e01,
        -1.328068155288572e01,
    )
    c = (
        -7.784894002430293e-03,
        -3.223964580411365e-01,
        -2.400758277161838e00,
        -2.549732539343734e00,
        4.374664141464968e00,
        2.938163982698783e00,
    )
    d = (
        7.784695709041462e-03,
        3.224671290700398e-01,
        2.445134137142996e00,
        3.754408661907416e00,
    )
    plow = 0.02425
    phigh = 1.0 - plow
    if p_c < plow:
        q = math.sqrt(-2.0 * math.log(p_c))
        return (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / (
            ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0)
        )
    if p_c > phigh:
        q = math.sqrt(-2.0 * math.log(1.0 - p_c))
        return -(((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / (
            ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0)
        )
    q = p_c - 0.5
    r = q * q
    return (((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5]) * q / (
        (((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r + 1.0)
    )


def _v2_slug(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    return re.sub(r"[^a-z0-9]+", "_", raw.strip().lower()).strip("_")


def match_closed_failure_family(*values: Any) -> Optional[str]:
    """Return canonical closed-failure family name if any identifier matches the blocklist."""
    for val in values:
        if isinstance(val, (list, tuple, set, frozenset)):
            hit = match_closed_failure_family(*val)
            if hit is not None:
                return hit
            continue
        slug = _v2_slug(val)
        if not slug:
            continue
        padded = f"_{slug}_"
        for fam in sorted(CLOSED_FAILURE_FAMILIES):
            if slug == fam or f"_{fam}_" in padded or slug.startswith(f"{fam}_") or slug.endswith(f"_{fam}"):
                return fam
            compact = fam.replace("_", "")
            if compact in slug.replace("_", "") and len(compact) >= 6:
                return fam
    return None


def is_drift_blocked(*values: Any) -> bool:
    """Return True if any venue/strategy/module/program identifier references blocked Drift."""
    for val in values:
        if isinstance(val, (list, tuple, set, frozenset)):
            if any(is_drift_blocked(item) for item in val):
                return True
            continue
        if not isinstance(val, str):
            continue
        raw = val.strip().lower()
        if not raw:
            continue
        if raw in DRIFT_HARD_BLOCKLIST or DRIFT_PROGRAM_ID.lower() in raw:
            return True
        tokens = [tok for tok in re.split(r"[^a-z0-9]+", raw) if tok]
        if any(tok in ("drift", "driftv2", "driftprotocol") for tok in tokens):
            return True
    return False


def _v2_parse_return_decimal(val: Any) -> Optional[Decimal]:
    if isinstance(val, bool) or val is None:
        return None
    try:
        if isinstance(val, Decimal):
            d = val
        elif isinstance(val, int):
            d = Decimal(val)
        elif isinstance(val, float):
            if not math.isfinite(val):
                return None
            d = Decimal(str(val))
        elif isinstance(val, str):
            s = val.strip()
            if not s:
                return None
            d = Decimal(s)
        else:
            return None
    except (InvalidOperation, ValueError):
        return None
    if not d.is_finite() or d <= Decimal("-1"):
        return None
    return d


def _v2_q6(val: Decimal) -> Decimal:
    q = val.quantize(_TIGHT_Q6, rounding=ROUND_HALF_EVEN)
    return Decimal("0.000000") if q == Decimal("0") else q


def compute_tight_admission_metrics(
    daily_returns: Sequence[Any],
    *,
    calendar_span_days: Optional[int] = None,
    n_trials: int = REGISTRY_TRIALS,
    pool_sr_sd: Decimal = TIGHT_CANDIDATE_POOL_SR_SD,
    firm_sr_sd: Decimal = Decimal(str(FIRM_SR_SD)),
    periods_per_year: int = 365,
    prefix_cutoff: Optional[int] = None,
) -> Dict[str, Any]:
    """Strictly causal exact-Decimal tight (<5% FP) admission metrics + prefix_sha256.

    Bar enforced (Audit S07 / Wave 26-E):
      - n_obs >= 90
      - active_obs >= 60
      - coverage_ratio >= 0.90
      - annualized_sharpe >= 0.75
      - t_stat >= 1.80
      - dsr >= 0.50 @ REGISTRY_TRIALS (320)
      - max_drawdown <= 0.20
      - net_return > 0
    """
    if not _is_strict_int(n_trials) or n_trials < 1:
        raise ValueError(f"n_trials must be int >= 1, got {n_trials!r}")
    if not _is_strict_int(periods_per_year) or periods_per_year < 1:
        raise ValueError(f"periods_per_year must be int >= 1, got {periods_per_year!r}")

    returns_seq = tuple(daily_returns) if daily_returns is not None else ()
    failed_checks: List[str] = []
    invalid_telemetry = False

    equity = Decimal("1")
    peak = Decimal("1")
    max_dd = Decimal("0")
    active_obs = 0
    f_vals: List[float] = []
    step_rows: List[Dict[str, Any]] = []

    for idx, raw_r in enumerate(returns_seq):
        d_r = _v2_parse_return_decimal(raw_r)
        if d_r is None:
            invalid_telemetry = True
            failed_checks.append(f"NON_FINITE_OR_INVALID_RETURN_BAR_{idx}")
            step_rows.append({"idx": idx, "invalid": True})
            break
        if d_r != Decimal("0"):
            active_obs += 1
        equity = equity * (Decimal("1") + d_r)
        if equity > peak:
            peak = equity
        dd = (peak - equity) / peak if peak > Decimal("0") else Decimal("1")
        if dd > max_dd:
            max_dd = dd
        f_vals.append(float(d_r))
        step_rows.append(
            {
                "idx": idx,
                "r": str(_v2_q6(d_r)),
                "eq": str(_v2_q6(equity)),
                "dd": str(_v2_q6(dd)),
                "max_dd": str(_v2_q6(max_dd)),
            }
        )

    n_obs = len(f_vals)
    if calendar_span_days is None:
        cal_span = n_obs
    elif not _is_strict_int(calendar_span_days) or calendar_span_days < n_obs or calendar_span_days < 0:
        invalid_telemetry = True
        failed_checks.append("INVALID_CALENDAR_SPAN_DAYS")
        cal_span = max(n_obs, 0)
    else:
        cal_span = int(calendar_span_days)

    coverage_ratio = (
        _v2_q6(Decimal(n_obs) / Decimal(cal_span)) if cal_span > 0 else Decimal("0.000000")
    )
    net_return = _v2_q6(equity - Decimal("1"))
    max_dd_q = _v2_q6(max_dd)

    sr_ann = Decimal("0.000000")
    t_stat = Decimal("0.000000")
    psr_dec = Decimal("0.000000")
    dsr_dec = Decimal("0.000000")
    dsr_firm_dec = Decimal("0.000000")
    daily_vol = Decimal("0.000000")

    if not invalid_telemetry and n_obs >= 2:
        mean_r = math.fsum(f_vals) / float(n_obs)
        var_r = math.fsum((x - mean_r) ** 2 for x in f_vals) / float(n_obs - 1)
        sd_r = math.sqrt(var_r) if var_r > 0.0 else 0.0
        if sd_r > 0.0 and math.isfinite(sd_r):
            daily_vol = _v2_q6(Decimal(str(round(sd_r, 12))))
            sr_period = mean_r / sd_r
            sr_ann_f = sr_period * math.sqrt(float(periods_per_year))
            t_f = sr_period * math.sqrt(float(n_obs))
            sr_ann = _v2_q6(Decimal(str(round(sr_ann_f, 12))))
            t_stat = _v2_q6(Decimal(str(round(t_f, 12))))
            if n_obs >= 10:
                m2 = math.fsum((x - mean_r) ** 2 for x in f_vals) / float(n_obs)
                m3 = math.fsum((x - mean_r) ** 3 for x in f_vals) / float(n_obs)
                m4 = math.fsum((x - mean_r) ** 4 for x in f_vals) / float(n_obs)
                g3 = m3 / (m2 ** 1.5) if m2 > 0.0 else 0.0
                g4 = m4 / (m2 ** 2) if m2 > 0.0 else 3.0
                denom = math.sqrt(max(1.0 - g3 * sr_period + ((g4 - 1.0) / 4.0) * (sr_period ** 2), 1e-12))
                psr_f = _v2_norm_cdf(sr_period * math.sqrt(float(n_obs - 1)) / denom)
                if n_trials <= 1:
                    sr0_pool = 0.0
                    sr0_firm = 0.0
                else:
                    z1 = _v2_norm_ppf(1.0 - 1.0 / float(n_trials))
                    z2 = _v2_norm_ppf(1.0 - 1.0 / (float(n_trials) * math.e))
                    e_max_z = (1.0 - _TIGHT_EULER_GAMMA) * z1 + _TIGHT_EULER_GAMMA * z2
                    sr0_pool = (float(pool_sr_sd) / math.sqrt(float(periods_per_year))) * e_max_z
                    sr0_firm = (float(firm_sr_sd) / math.sqrt(float(periods_per_year))) * e_max_z
                dsr_f = _v2_norm_cdf((sr_period - sr0_pool) * math.sqrt(float(n_obs - 1)) / denom)
                dsr_firm_f = _v2_norm_cdf((sr_period - sr0_firm) * math.sqrt(float(n_obs - 1)) / denom)
                psr_dec = _v2_q6(Decimal(str(round(psr_f, 12))))
                dsr_dec = _v2_q6(Decimal(str(round(dsr_f, 12))))
                dsr_firm_dec = _v2_q6(Decimal(str(round(dsr_firm_f, 12))))

    if n_obs < TIGHT_MIN_OBS:
        failed_checks.append(f"TIGHT_MIN_OBS({n_obs}<{TIGHT_MIN_OBS})")
    if active_obs < TIGHT_MIN_ACTIVE_OBS:
        failed_checks.append(f"TIGHT_MIN_ACTIVE_OBS({active_obs}<{TIGHT_MIN_ACTIVE_OBS})")
    if coverage_ratio < TIGHT_MIN_COVERAGE_RATIO:
        failed_checks.append(f"TIGHT_MIN_COVERAGE({coverage_ratio}<{TIGHT_MIN_COVERAGE_RATIO})")
    if sr_ann < TIGHT_MIN_SHARPE:
        failed_checks.append(f"TIGHT_MIN_SHARPE({sr_ann}<{TIGHT_MIN_SHARPE})")
    if t_stat < TIGHT_MIN_T_STAT:
        failed_checks.append(f"TIGHT_MIN_T_STAT({t_stat}<{TIGHT_MIN_T_STAT})")
    if dsr_dec < TIGHT_MIN_DSR:
        failed_checks.append(f"TIGHT_MIN_DSR({dsr_dec}<{TIGHT_MIN_DSR}@{n_trials})")
    if max_dd_q > TIGHT_MAX_DRAWDOWN:
        failed_checks.append(f"TIGHT_MAX_DD({max_dd_q}>{TIGHT_MAX_DRAWDOWN})")
    if net_return <= TIGHT_MIN_NET_RETURN:
        failed_checks.append(f"TIGHT_NET_RETURN_NON_POSITIVE({net_return}<=0)")

    prefix_payload = {
        "domain": f"{DOMAIN_TAG}:TIGHT_V2_PREFIX",
        "n_obs": n_obs,
        "steps": step_rows,
    }
    prefix_sha256 = hashlib.sha256(
        json.dumps(prefix_payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    ).hexdigest()

    if prefix_cutoff is not None:
        if not _is_strict_int(prefix_cutoff) or prefix_cutoff < 0:
            raise ValueError(f"prefix_cutoff must be int >= 0, got {prefix_cutoff!r}")
        cut_rows = step_rows[: prefix_cutoff + 1]
    else:
        cut_rows = step_rows
    cutoff_payload = {
        "domain": f"{DOMAIN_TAG}:TIGHT_V2_PREFIX",
        "n_obs": len(cut_rows),
        "steps": cut_rows,
    }
    cutoff_prefix_sha256 = hashlib.sha256(
        json.dumps(cutoff_payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    ).hexdigest()

    return {
        "n_obs": n_obs,
        "active_obs": active_obs,
        "calendar_span_days": cal_span,
        "coverage_ratio": str(coverage_ratio),
        "net_return": str(net_return),
        "annualized_sharpe": str(sr_ann),
        "t_stat": str(t_stat),
        "psr": str(psr_dec),
        "dsr": str(dsr_dec),
        "dsr_firm": str(dsr_firm_dec),
        "max_drawdown": str(max_dd_q),
        "daily_vol": str(daily_vol),
        "n_trials": int(n_trials),
        "invalid_telemetry": bool(invalid_telemetry),
        "tight_bar_passed": bool((not invalid_telemetry) and (len(failed_checks) == 0)),
        "failed_checks": list(failed_checks),
        "prefix_sha256": prefix_sha256,
        "cutoff_prefix_sha256": cutoff_prefix_sha256,
    }


def evaluate_graduation_v2(
    record: StrategyGraduationRecord,
    *,
    as_of_utc: Optional[str] = None,
    daily_returns: Optional[Sequence[Any]] = None,
    calendar_span_days: Optional[int] = None,
    family: str = "",
    extra_venues: Sequence[str] = (),
    causality_prefix_sha256: Optional[str] = None,
    causality_verified: Optional[bool] = None,
    o4_manipulation_freeze: bool = False,
    o4_attack_reasons: Sequence[str] = (),
    total_capital_usd: Optional[DecimalLike] = None,
    max_single_sleeve_weight: DecimalLike = DEFAULT_MAX_SINGLE_SLEEVE_WEIGHT,
    n_trials: int = REGISTRY_TRIALS,
    prefix_cutoff: Optional[int] = None,
    live: bool = False,
) -> Dict[str, Any]:
    """Wave 29-C strict graduation evaluator enforcing tight <5% FP bar, prefix_sha256 causality,
    closed-failure blocklist, Drift hard-blocklist, and O4 manipulation self-defence freeze.

    Strictly `PAPER_SHADOW_ONLY` (`LIVE_ORDER_CAPABLE = False`). 100% backwards-compatible
    addition alongside `evaluate_strategy_graduation`.
    """
    assert_paper_shadow_only(live=live)
    if not isinstance(record, StrategyGraduationRecord):
        raise TypeError(f"record must be StrategyGraduationRecord, got {type(record).__name__}")
    if not isinstance(o4_manipulation_freeze, bool):
        o4_frozen = True
        o4_reasons = ["O4_FREEZE_NON_BOOL_FAIL_CLOSED"]
    else:
        o4_frozen = bool(o4_manipulation_freeze)
        o4_reasons = [str(r) for r in o4_attack_reasons]

    legacy_eval = evaluate_strategy_graduation(
        record,
        total_capital_usd=total_capital_usd,
        max_single_sleeve_weight=max_single_sleeve_weight,
        as_of_utc=as_of_utc,
        live=False,
    )

    series = record.daily_returns if daily_returns is None else tuple(daily_returns)
    tight = compute_tight_admission_metrics(
        series,
        calendar_span_days=calendar_span_days,
        n_trials=n_trials,
        prefix_cutoff=prefix_cutoff,
    )
    computed_prefix = str(tight["prefix_sha256"])

    v2_blocks: List[str] = []

    # 1. Closed-Failure Blocklist (mechanically rejects all 9 dead families)
    closed_match = match_closed_failure_family(
        record.strategy_id,
        record.display_name,
        record.source_module,
        record.pillar,
        family,
    )
    closed_blocked = closed_match is not None
    if closed_blocked:
        v2_blocks.append(f"CLOSED_FAILURE_BLOCKLIST:{closed_match}")

    # 2. Drift Hard-Blocklist
    drift_blocked = is_drift_blocked(
        record.venue,
        record.strategy_id,
        record.display_name,
        record.source_module,
        record.account,
        family,
        extra_venues,
    )
    if drift_blocked:
        v2_blocks.append("DRIFT_PROTOCOL_HARD_BLOCKED")

    # 3. O4 Manipulation Self-Defence Freeze
    if o4_frozen:
        v2_blocks.append("O4_MANIPULATION_SELF_DEFENCE_FREEZE")
        for r in o4_reasons:
            if r:
                v2_blocks.append(f"O4_REASON:{r}")

    # 4. Mandatory prefix_sha256 causality verification
    causality_ok = True
    if record.lookahead_shuffling_passed is not True:
        causality_ok = False
        v2_blocks.append("CAUSALITY_LOOKAHEAD_PROOF_MISSING")
    if causality_verified is False or (causality_verified is not None and not isinstance(causality_verified, bool)):
        causality_ok = False
        v2_blocks.append("CAUSALITY_EXPLICITLY_FAILED")
    if causality_prefix_sha256 is not None:
        if not isinstance(causality_prefix_sha256, str) or not _HEX64_RE.match(causality_prefix_sha256.strip().lower()):
            causality_ok = False
            v2_blocks.append("CAUSALITY_PREFIX_SHA256_MALFORMED")
        elif not hmac.compare_digest(causality_prefix_sha256.strip().lower(), computed_prefix):
            causality_ok = False
            v2_blocks.append("CAUSALITY_PREFIX_SHA256_MISMATCH")

    # 5. Tight <5% FP admission bar
    if not tight["tight_bar_passed"]:
        v2_blocks.extend(tight["failed_checks"])

    hard_quarantine = closed_blocked or drift_blocked or o4_frozen
    all_v2_passed = (not hard_quarantine) and causality_ok and bool(tight["tight_bar_passed"])

    if hard_quarantine:
        v2_decision = GraduationDecision.DEMOTE_QUARANTINE.value
        v2_next_stage = GraduationStage.DECAY_QUARANTINED.value
        v2_live_cap = _ZERO
        v2_weight_cap = Decimal("0.000000")
        admitted = False
    elif not all_v2_passed:
        if legacy_eval.decision == GraduationDecision.DEMOTE_QUARANTINE:
            v2_decision = GraduationDecision.DEMOTE_QUARANTINE.value
            v2_next_stage = GraduationStage.DECAY_QUARANTINED.value
        else:
            v2_decision = GraduationDecision.HOLD.value
            v2_next_stage = record.current_stage.value
        v2_live_cap = _ZERO
        v2_weight_cap = Decimal("0.000000")
        admitted = False
    else:
        v2_decision = legacy_eval.decision.value
        v2_next_stage = legacy_eval.next_stage.value
        v2_live_cap = legacy_eval.live_capital_usd
        v2_weight_cap = _v2_q6(Decimal(str(round(legacy_eval.recommended_weight_cap, 8))))
        admitted = legacy_eval.decision != GraduationDecision.DEMOTE_QUARANTINE and len(legacy_eval.blocking_gates) == 0

    merged_blocks = list(dict.fromkeys(list(v2_blocks) + list(legacy_eval.blocking_gates)))

    out: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION_V2,
        "execution_mode": EXECUTION_MODE,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "strategy_id": record.strategy_id,
        "current_stage": record.current_stage.value,
        "next_stage": v2_next_stage,
        "decision": v2_decision,
        "admitted": bool(admitted),
        "tight_admission_passed": bool(tight["tight_bar_passed"]),
        "tight_admission_metrics": tight,
        "causality_verified": bool(causality_ok),
        "prefix_sha256": computed_prefix,
        "closed_failure_blocked": bool(closed_blocked),
        "closed_failure_family": closed_match,
        "drift_blocked": bool(drift_blocked),
        "o4_manipulation_freeze": bool(o4_frozen),
        "apex_self_defence_no_hold": bool(o4_frozen),
        "live_capital_usd": _fmt_usd(v2_live_cap),
        "recommended_weight_cap": str(v2_weight_cap),
        "blocking_gates": merged_blocks,
        "v2_blocking_gates": list(v2_blocks),
        "legacy_evaluation": legacy_eval.to_dict(include_series=False),
    }
    out["evaluation_sha256"] = compute_payload_sha256(out, domain=f"{DOMAIN_TAG}:EVAL_V2")
    _canonical_json_dumps(out)
    return _sanitize_json(out)


def verify_graduation_v2_causality(
    record: StrategyGraduationRecord,
    daily_returns: Sequence[Any],
    *,
    cutoff_idx: Optional[int] = None,
    seed: int = 20261129,
    as_of_utc: Optional[str] = None,
    family: str = "",
    o4_manipulation_freeze: bool = False,
    n_trials: int = REGISTRY_TRIALS,
    live: bool = False,
) -> Dict[str, Any]:
    """Prove bit-for-bit prefix_sha256 invariance for `evaluate_graduation_v2` under future-bar mutation."""
    assert_paper_shadow_only(live=live)
    seq = list(daily_returns)
    if len(seq) < 6:
        raise ValueError("daily_returns must contain at least 6 observations for causality proof")
    cut = (len(seq) // 2) if cutoff_idx is None else int(cutoff_idx)
    if isinstance(cut, bool) or not (1 <= cut < len(seq) - 1):
        raise ValueError(f"cutoff_idx must lie in [1, {len(seq) - 2}], got {cutoff_idx!r}")

    rng = random.Random(int(seed))
    tail = list(seq[cut + 1 :])
    rng.shuffle(tail)
    mutated = list(seq[: cut + 1]) + [
        str(_v2_q6(Decimal(str(round(rng.uniform(-0.08, 0.08), 6))))) for _ in tail
    ]

    full_orig = evaluate_graduation_v2(
        record,
        as_of_utc=as_of_utc,
        daily_returns=seq,
        family=family,
        o4_manipulation_freeze=o4_manipulation_freeze,
        n_trials=n_trials,
        prefix_cutoff=cut,
        live=False,
    )
    full_mut = evaluate_graduation_v2(
        record,
        as_of_utc=as_of_utc,
        daily_returns=mutated,
        family=family,
        o4_manipulation_freeze=o4_manipulation_freeze,
        n_trials=n_trials,
        prefix_cutoff=cut,
        live=False,
    )

    h_before = str(full_orig["tight_admission_metrics"]["cutoff_prefix_sha256"])
    h_after = str(full_mut["tight_admission_metrics"]["cutoff_prefix_sha256"])
    passed = hmac.compare_digest(h_before, h_after)
    return _sanitize_json(
        {
            "passed": bool(passed),
            "cutoff_idx": int(cut),
            "checked_prefix_bars": int(cut + 1),
            "prefix_sha256_before": h_before,
            "prefix_sha256_after": h_after,
            "full_sha256_before": str(full_orig["prefix_sha256"]),
            "full_sha256_after": str(full_mut["prefix_sha256"]),
            "future_mutation_detected": not hmac.compare_digest(
                str(full_orig["prefix_sha256"]), str(full_mut["prefix_sha256"])
            ),
        }
    )


__all__ = [
    "ACTIVE_FORWARD_STAGES",
    "CLOSED_FAILURE_FAMILIES",
    "DAYS_PER_YEAR",
    "DEFAULT_CUSUM_SLACK",
    "DEFAULT_CUSUM_THRESHOLD",
    "DEFAULT_DD_LIMIT",
    "DEFAULT_MAX_SINGLE_SLEEVE_WEIGHT",
    "DEFAULT_PRIOR_DAILY_VOL",
    "DEFAULT_PRIOR_OBS",
    "DEFAULT_ROLLING_WINDOW",
    "DEFAULT_TOTAL_CAPITAL_USD",
    "DOMAIN_TAG",
    "DRIFT_HARD_BLOCKLIST",
    "DRIFT_PROGRAM_ID",
    "EXECUTION_MODE",
    "FIRM_REGISTRY_TRIALS",
    "FIRM_SR_SD",
    "LIFECYCLE_STAGE_ORDER",
    "LIVE_ORDER_CAPABLE",
    "MAX_CLOCK_SKEW_S",
    "MAX_DATA_AGE_HOURS",
    "MAX_PAPER_SLIPPAGE_RATIO",
    "MAX_RESEARCH_PBO",
    "MAX_SLIPPAGE_DRIFT_QUARANTINE_MULT",
    "MIN_PAPER_FORWARD_DAYS",
    "MIN_PAPER_FORWARD_SHARPE",
    "MIN_PAPER_FORWARD_TRADES",
    "MIN_RESEARCH_COST_2X_SHARPE",
    "MIN_RESEARCH_DSR",
    "MIN_STAGED_FORWARD_DAYS",
    "MIN_TESTNET_DAYS",
    "DEFAULT_AS_OF_UTC",
    "DEFAULT_OFFLINE_CERT_VERSION",
    "DEFAULT_SIM_ARRIVAL_TS_MS",
    "DEFAULT_SIM_DECISION_TS_MS",
    "DEFAULT_SIM_EVENT_TS_MS",
    "DEFAULT_SIM_EXPIRES_AT_UTC",
    "PAPER_SHADOW_ONLY",
    "PROVENANCE_LIVE_FORWARD_ON_DISK",
    "PROVENANCE_OFFLINE_PREVIEW",
    "PROVENANCE_PAPER_SHADOW",
    "PROVENANCE_TESTNET_DEMO",
    "REQUIRED_CRISES_SURVIVED",
    "SCHEMA_VERSION",
    "SCHEMA_VERSION_V2",
    "STAGED_RAMP_TIERS",
    "STAGE_PROVENANCE_TIER",
    "STAGE_SHADOW_WEIGHT_CAPS",
    "TIGHT_CANDIDATE_POOL_SR_SD",
    "TIGHT_MAX_DRAWDOWN",
    "TIGHT_MIN_ACTIVE_OBS",
    "TIGHT_MIN_COVERAGE_RATIO",
    "TIGHT_MIN_DSR",
    "TIGHT_MIN_NET_RETURN",
    "TIGHT_MIN_OBS",
    "TIGHT_MIN_SHARPE",
    "TIGHT_MIN_T_STAT",
    "DecaySentinelResult",
    "GraduationBoardResult",
    "GraduationDecision",
    "GraduationEvaluation",
    "GraduationStage",
    "OwnerApproval",
    "StrategyGraduationRecord",
    "assert_paper_shadow_only",
    "build_graduation_pipeline_summary",
    "build_representative_fleet",
    "compute_payload_sha256",
    "compute_staged_ramp_cap_usd",
    "compute_tight_admission_metrics",
    "evaluate_decay_sentinel_causal",
    "evaluate_graduation_v2",
    "evaluate_strategy_graduation",
    "is_drift_blocked",
    "live_order_capable",
    "match_closed_failure_family",
    "run_graduation_board",
    "verify_decay_sentinel_no_lookahead",
    "verify_graduation_v2_causality",
]
