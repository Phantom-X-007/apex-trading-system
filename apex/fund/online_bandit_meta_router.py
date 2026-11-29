"""APEX Wave 14 Engine #5 — Causal Online Bandit & Bayesian Regime-Conditional Strategy Router.

================================================================================
FORMAL MATHEMATICAL SPECIFICATION (docs/GROUND_TRUTH.md §0, §2, §4, §5, §6)
================================================================================

1. Problem Statement & Motivation (Why Static Equal-Weight Leaves Alpha Behind)
   Static equal-weight multi-sleeve stacks hold a constant `1/N` (~12.5% across
   an 8-sleeve stack) allocation forever. In non-stationary crypto markets,
   macro/micro regimes persist for weeks:
     - `CALM_CARRY`        : funding carry (`core_turbo_30`), passive spread
                             capture (`maker_rebate`), oracle/mark dislocation
                             (`oracle_mark_arb`), and `weekend_fade` compound
                             steadily while trend & long-gamma sleeves bleed.
     - `TRENDING_MOMENTUM` : breakout/trend (`bayes_band`), turbo carry
                             (`core_turbo_30`), and `unlock_beta_neutral` thrive
                             while passive makers suffer adverse selection.
     - `HIGH_VOL_STRESS`   : `oracle_mark_arb`, `vol_convexity_hedge`,
                             `cascade_rebound`, and adaptive `bayes_band` harvest
                             dislocations while unhedged carry bleeds.
     - `CRISIS_CONTAGION`  : `vol_convexity_hedge`, `oracle_mark_arb`, and
                             short-event / adaptive trend protect equity while
                             crowded carry and passive makers suffer tail losses.

   Conversely, naive winner-chasing (e.g., putting 100% into yesterday's hottest
   sleeve) overfits 1-day noise, incurs catastrophic turnover friction, and blows
   up when regimes flip. This engine resolves the tradeoff using strictly causal
   **Discounted Multiplicative Weights (Hedge / EXP3)** fused with **Bayesian
   Regime-Conditional Likelihoods** and **exact convex diversification &
   turnover geometry**.

2. Identity, Scope & Constitutional Safety Posture
   - `EXECUTION_MODE       = "PAPER_SHADOW_ONLY"`
   - `LIVE_ORDER_CAPABLE   = False` (`live_order_capable = False`)
   - `CANDIDATE_STATUS     = "UNREGISTERED_RESEARCH_CANDIDATE"`
   - `ADVISORY_ONLY        = True`
   - Pure Python standard library ONLY (`dataclasses`, `decimal`, `hashlib`,
     `itertools`, `json`, `math`, `random`, `statistics`, `typing`).
   - Zero external dependencies, zero network calls, zero disk I/O, zero secret
     reads, strict RFC-8259 JSON serialization (`allow_nan=False`).
   - Any attempt to pass `live=True`, `live_order_capable=True`, or an execution
     mode other than `"PAPER_SHADOW_ONLY"` fails closed with `PermissionError`.
   - Passing offline research checks NEVER authorizes funded capital or edits to
     `docs/HL_EDGE.md` / `apex/trials.py`.

3. Timestamp, Bar Availability & Sign Conventions (docs/GROUND_TRUTH.md §2)
   - Bars are open-labelled at `bar_ts_ms` (UTC epoch ms) and become available
     strictly at bar close `bar_ts_ms + bar_duration_ms`, with arrival latency
     `arrival_ts_ms >= bar_ts_ms`.
   - Decision at bar `t` uses ONLY observations available up to close of bar `t`
     (`r_{i,<=t}`, `sigma_{i,<=t}`, `dd_{i,<=t}`, `regime_t`, `health_t`) to
     determine next-bar weights `w_{t+1}`.
   - Portfolio gross return on bar `t` is earned strictly on weights decided at
     bar `t-1`:
         R_gross,t = sum_{i=1}^N w_{i,t} * r_{i,t}.
   - Drawdown sign convention (default `"signed"`):
         dd_{i,t} = (E_{i,t} - Peak_{i,t}) / Peak_{i,t} <= 0
     so underwater depth is `dd_depth_{i,t} = max(0, -dd_{i,t}) >= 0`.
     (An explicit `"magnitude"` option is also supported for callers providing
     unsigned drawdown fractions in `[0, 1]`.)
   - Missing, stale (`decision_ts_ms - bar_ts_ms > max_staleness_ms`), future
     unarrived (`arrival_ts_ms > decision_ts_ms`), or non-monotonic timestamps
     fail closed to all-zero weights (`halted = True`, `UNKNOWN_TIMESTAMP`).

4. Causal Risk-Adjusted Utility & Discounted Bayesian Hedge / EXP3 Update
   For each healthy sleeve `i` at bar `t`:
       sigma_hat_{i,t} = max(sigma_{i,t}, sigma_floor)
       u_{i,t} = clip(
           r_{i,t} / sigma_hat_{i,t}
           - lambda_dd * max(0, -dd_{i,t})
           - lambda_cost * turn_{i,t},
           -c,
           +c
       )
   where `turn_{i,t} = |w_{i,t} - w_{i,t-1}|` is the realized causal turnover of
   sleeve `i` from the prior rebalance (0 on step 0), `lambda_dd >= 0` penalizes
   underwater drawdown bleed, `lambda_cost >= 0` penalizes churn, and `c > 0`
   prevents single-bar noise outliers from hijacking allocation.

   In full-information shadow mode (`exp3_exploration_eps == 0`), `u_hat_{i,t} = u_{i,t}`.
   In partial/bandit feedback EXP3 mode (`exp3_exploration_eps > 0`),
       u_hat_{i,t} = clip(u_{i,t} / max(w_{i,t}, exp3_exploration_eps), -c, +c).

   Discounted Multiplicative Weights maintain causal log-skill `L_{i,t}` with
   forgetting factor `gamma in (0, 1]` and learning rate `eta > 0`:
       L_{i,t} = gamma * L_{i,t-1} + eta * u_hat_{i,t}
   Equivalently in multiplicative form fused with the Bayesian regime likelihood
   `P(regime_t | sleeve_i) > 0`:
       w_raw_{i,t+1} proportional to w_mw_{i,t}^gamma * exp(eta * u_hat_{i,t}) * P(regime_t | sleeve_i)^beta.

   Static Hedge regret bound over `T` steps with utility bound `c` across `N` sleeves:
       R_T = max_i sum_{t=1}^T u_{i,t} - sum_{t=1}^T sum_i w_{i,t} u_{i,t}
          <= (ln N) / eta + (eta * c^2 * T) / 2.

5. Exact Convex Constraint Projection (`project_simplex_bounded`)
   Let `H = {i : sleeve i is healthy}` with `k = |H|`. Quarantined sleeves
   (`i not in H`) receive exact `0.0` weight immediately fail-closed.
   On healthy sleeves, target weights `w` satisfy the convex intersection:
     (a) Simplex conservation: `sum_{i in H} w_i = 1.0`
     (b) Box bounds:           `w_min <= w_i <= w_max` (default `[0.02, 0.25]`)
     (c) Effective Breadth:    `ENB(w) = 1 / sum(w_i^2) >= min_enb` (default `5.0`)
   Step 1 solves the exact KKT Euclidean projection onto `[w_min, w_max]^k cap Delta_k`
   in `O(k log k)` via breakpoint sorting (zero bisection error):
       w_i^(1) = clip(x_i - tau*, w_min, w_max),   sum_i w_i^(1) = 1.
   Step 2 enforces `||w||_2^2 <= 1 / min_enb` via closed-form shrinkage toward a
   feasible equal-risk (or uniform `u_i = 1/k`) prior `p`:
       w(alpha) = (1 - alpha) * w^(1) + alpha * p,   alpha in [0, 1].
   Because `Delta_k cap [w_min, w_max]^k` is convex and `||w||_2^2` is convex,
   the unique quadratic root `alpha*` preserves simplex sum, box bounds, AND
   `ENB >= min_enb` simultaneously to machine precision (`< 1e-12`).

6. Anti-Whipsaw L1 Turnover Budget & Cold-Sleeve Quarantine
   Let `D = sum_i |w_aim,i - w_prev,i|`. On healthy steps without mandatory
   quarantine exits, setting
       theta = min(1.0, max_rebalance_l1 / max(D, 1e-15))
       w_{t+1} = (1 - theta) * w_prev + theta * w_aim
   simultaneously guarantees:
     - `sum_i |w_{i,t+1} - w_{i,t}| <= max_rebalance_l1`,
     - `sum_i w_{i,t+1} == 1.0`,
     - `w_min <= w_{i,t+1} <= w_max`, and
     - `ENB(w_{t+1}) >= min_enb` (by convexity of `||w||_2^2`).
   Per `docs/GROUND_TRUTH.md §4`, risk reductions / quarantine exits (drawdown
   kill breach, stale/unhealthy telemetry, NaN/Inf) NEVER wait for turnover caps:
   quarantined sleeves drop to `0.0` immediately and redistribute across
   surviving healthy sleeves.

7. Execution Realism, Vol-Targeting ($200k LP/Prop), Capacity & Validation
   - No mid fills: every rebalance leg charges one-way
     `(fee_bp + half_spread_bp + slippage_bp) * cost_mult` with unverified
     schedules explicitly tagged `fee_schedule_verified = False`.
   - Apples-to-apples comparison vs Static Equal-Weight across `$200,000`
     starting capital at `10%` LP vol, `35%` prop vol, and `50%` prop vol using
     strictly causal trailing vol targeting and leverage financing drag.
   - Stress tests: `1.0x / 1.5x / 2.0x / 3.0x` cost multipliers, Purged
     Walk-Forward OOS (purge + embargo), Bailey-Lopez de Prado DSR (`N=320`,
     `FIRM_SR_SD=0.91`), CSCV PBO (`S=8`, `70` splits), Almgren-Chriss AUM
     capacity scaling (`$100k -> $250M`), all 7 historical crypto crises
     (`2020-03`, `2021-05`, `2022-05`, `2022-11`, `2023-03`, `2024-08`,
     `2025-10`), and bit-for-bit lookahead shuffling invariance proof.
================================================================================
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation, ROUND_DOWN, ROUND_HALF_EVEN, ROUND_HALF_UP
import hashlib
import hmac
import itertools
import json
import math
import random
import re
import statistics
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union, overload
from apex.trials import REGISTRY_TRIALS

# ---------------------------------------------------------------------------
# Constitutional Safety & Research Constants
# ---------------------------------------------------------------------------
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
live_order_capable: bool = False
CANDIDATE_STATUS: str = "UNREGISTERED_RESEARCH_CANDIDATE"
ADVISORY_ONLY: bool = True

FIRM_REGISTRY_TRIALS: int = REGISTRY_TRIALS  # Read-only mirror of apex/trials.py REGISTRY_TRIALS
FIRM_SR_SD: float = 0.91         # docs/GROUND_TRUTH.md §5
EULER_GAMMA: float = 0.5772156649015329
DAYS_PER_YEAR: float = 365.0

DEFAULT_STARTING_CAPITAL_USD: float = 200_000.0
DEFAULT_VOL_TARGETS: Tuple[float, ...] = (0.10, 0.35, 0.50)
DEFAULT_COST_MULTIPLIERS: Tuple[float, ...] = (1.0, 1.5, 2.0, 3.0)
DEFAULT_AUM_TIERS_USD: Tuple[float, ...] = (
    100_000.0,
    1_000_000.0,
    10_000_000.0,
    50_000_000.0,
    250_000_000.0,
)

# Canonical Market Regimes
REGIME_CALM_CARRY: str = "CALM_CARRY"
REGIME_TRENDING_MOMENTUM: str = "TRENDING_MOMENTUM"
REGIME_HIGH_VOL_STRESS: str = "HIGH_VOL_STRESS"
REGIME_CRISIS_CONTAGION: str = "CRISIS_CONTAGION"
REGIME_FAIL_CLOSED_HALT: str = "FAIL_CLOSED_HALT"

SUPPORTED_REGIMES: Tuple[str, ...] = (
    REGIME_CALM_CARRY,
    REGIME_TRENDING_MOMENTUM,
    REGIME_HIGH_VOL_STRESS,
    REGIME_CRISIS_CONTAGION,
)

_STD_NORM = statistics.NormalDist(0.0, 1.0)
_DEC_CENT = Decimal("0.01")
_EPS: float = 1e-15
_UNHEALTHY_STATUS_STRINGS = frozenset({
    "UNHEALTHY",
    "STALE",
    "HALT",
    "HALTED",
    "QUARANTINE",
    "QUARANTINED",
    "ERROR",
    "INVALID",
    "COLD",
    "OFFLINE",
    "DEAD",
    "FAIL_CLOSED",
})


# ---------------------------------------------------------------------------
# Fail-Closed Execution Guard & Strict RFC-8259 JSON Helpers
# ---------------------------------------------------------------------------
def enforce_paper_shadow_only(
    *,
    live: bool = False,
    live_order_capable_flag: bool = False,
    execution_mode: str = EXECUTION_MODE,
) -> None:
    """Fail closed with PermissionError on any live or non-PAPER_SHADOW_ONLY request."""
    if not isinstance(live, bool):
        raise PermissionError(f"PAPER_SHADOW_ONLY fail-closed: live must be bool False, got {live!r}")
    if not isinstance(live_order_capable_flag, bool):
        raise PermissionError(
            f"PAPER_SHADOW_ONLY fail-closed: live_order_capable must be bool False, got {live_order_capable_flag!r}"
        )
    if live or live_order_capable_flag or execution_mode != EXECUTION_MODE:
        raise PermissionError(
            "PAPER_SHADOW_ONLY violation: apex.fund.online_bandit_meta_router is strictly "
            "offline/shadow research (live_order_capable=False); live execution is prohibited."
        )


def _is_finite_number(val: Any) -> bool:
    if isinstance(val, bool) or val is None:
        return False
    try:
        return math.isfinite(float(val))
    except (TypeError, ValueError):
        return False


def _clean_float(val: Any, digits: Optional[int] = None) -> float:
    if not _is_finite_number(val):
        raise ValueError(f"non-finite numeric value encountered: {val!r}")
    x = float(val)
    if abs(x) < 1e-15:
        x = 0.0
    if digits is not None:
        x = round(x, digits)
        if abs(x) < 1e-15:
            x = 0.0
    return x


def _quantize_usd(val: float) -> Decimal:
    if not _is_finite_number(val):
        raise ValueError(f"non-finite USD amount: {val!r}")
    return Decimal(str(float(val))).quantize(_DEC_CENT, rounding=ROUND_HALF_UP)


def to_json_safe(obj: Any) -> Any:
    """Recursively sanitize nested structures into strict RFC-8259 JSON primitives."""
    if obj is None or isinstance(obj, bool):
        return obj
    if isinstance(obj, int):
        return obj
    if isinstance(obj, Decimal):
        if not obj.is_finite():
            raise ValueError(f"non-finite Decimal in JSON output: {obj!r}")
        f = float(obj)
        return 0.0 if abs(f) < 1e-15 else f
    if isinstance(obj, float):
        return _clean_float(obj)
    if isinstance(obj, str):
        return obj
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        return to_json_safe(obj.to_dict())
    if isinstance(obj, Mapping):
        return {str(k): to_json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [to_json_safe(v) for v in obj]
    raise TypeError(f"Unsupported type for strict JSON serialization: {type(obj).__name__}")


def dumps_strict_json(obj: Any, *, indent: Optional[int] = None) -> str:
    """Serialize to canonical RFC-8259 strict JSON (`allow_nan=False`)."""
    clean = to_json_safe(obj)
    if indent is None:
        return json.dumps(clean, allow_nan=False, sort_keys=True, separators=(",", ":"))
    return json.dumps(clean, allow_nan=False, sort_keys=True, indent=indent)


# ---------------------------------------------------------------------------
# Canonical 8-Sleeve Strategy Specifications & Regime Likelihood Table
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class BanditSleeveSpec:
    """Immutable specification for a strategy sleeve routed by OnlineBanditMetaRouter."""

    sleeve_id: str
    display_name: str
    family: str
    taker_fee_bp: float
    maker_fee_bp: float
    maker_fraction: float
    half_spread_bp: float
    slippage_bp: float
    regime_likelihoods: Mapping[str, float]
    # Structural stress sensitivities for 7-crisis stress replay
    crisis_beta: float
    basis_sensitivity: float
    venue_concentration: float
    depeg_sensitivity: float
    adl_sensitivity: float
    vol_convexity_payoff: float
    rebound_payoff: float
    fee_schedule_verified: bool = False  # GROUND_TRUTH.md §1.1 base tier unverified
    execution_mode: str = EXECUTION_MODE
    live_order_capable: bool = LIVE_ORDER_CAPABLE

    def __post_init__(self) -> None:
        enforce_paper_shadow_only(
            live_order_capable_flag=self.live_order_capable,
            execution_mode=self.execution_mode,
        )
        if not isinstance(self.sleeve_id, str) or not self.sleeve_id.strip():
            raise ValueError("sleeve_id must be a non-empty string")
        if not (0.0 <= float(self.maker_fraction) <= 1.0):
            raise ValueError("maker_fraction must be in [0, 1]")
        for nm in ("taker_fee_bp", "maker_fee_bp", "half_spread_bp", "slippage_bp"):
            val = float(getattr(self, nm))
            if not math.isfinite(val) or val < 0.0:
                raise ValueError(f"{nm} must be finite >= 0")

    @property
    def oneway_cost_bp(self) -> float:
        """Expected one-way execution cost (no mid fills: fee + half-spread + slippage)."""
        fee = (1.0 - self.maker_fraction) * self.taker_fee_bp + self.maker_fraction * self.maker_fee_bp
        return _clean_float(fee + self.half_spread_bp + self.slippage_bp, 4)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "sleeve_id": self.sleeve_id,
            "display_name": self.display_name,
            "family": self.family,
            "taker_fee_bp": _clean_float(self.taker_fee_bp, 4),
            "maker_fee_bp": _clean_float(self.maker_fee_bp, 4),
            "maker_fraction": _clean_float(self.maker_fraction, 4),
            "half_spread_bp": _clean_float(self.half_spread_bp, 4),
            "slippage_bp": _clean_float(self.slippage_bp, 4),
            "oneway_cost_bp": _clean_float(self.oneway_cost_bp, 4),
            "fee_schedule_verified": bool(self.fee_schedule_verified),
            "regime_likelihoods": {
                str(k): _clean_float(v, 4) for k, v in sorted(self.regime_likelihoods.items())
            },
            "execution_mode": self.execution_mode,
            "live_order_capable": bool(self.live_order_capable),
        }


DEFAULT_BANDIT_SLEEVES: Tuple[BanditSleeveSpec, ...] = (
    BanditSleeveSpec(
        sleeve_id="bayes_band",
        display_name="Bayesian Volatility-Targeted 4h Trend",
        family="trend",
        taker_fee_bp=4.5,
        maker_fee_bp=1.5,
        maker_fraction=0.15,
        half_spread_bp=1.5,
        slippage_bp=2.5,
        regime_likelihoods={
            REGIME_CALM_CARRY: 0.72,
            REGIME_TRENDING_MOMENTUM: 1.55,
            REGIME_HIGH_VOL_STRESS: 1.25,
            REGIME_CRISIS_CONTAGION: 1.30,
        },
        crisis_beta=-0.08,
        basis_sensitivity=0.10,
        venue_concentration=0.35,
        depeg_sensitivity=0.15,
        adl_sensitivity=0.25,
        vol_convexity_payoff=0.06,
        rebound_payoff=0.00,
    ),
    BanditSleeveSpec(
        sleeve_id="core_turbo_30",
        display_name="Hyperliquid Core Carry Turbo 30%",
        family="carry",
        taker_fee_bp=4.5,
        maker_fee_bp=1.5,
        maker_fraction=0.20,
        half_spread_bp=1.5,
        slippage_bp=2.0,
        regime_likelihoods={
            REGIME_CALM_CARRY: 1.55,
            REGIME_TRENDING_MOMENTUM: 1.20,
            REGIME_HIGH_VOL_STRESS: 0.55,
            REGIME_CRISIS_CONTAGION: 0.35,
        },
        crisis_beta=0.16,
        basis_sensitivity=0.38,
        venue_concentration=0.55,
        depeg_sensitivity=0.40,
        adl_sensitivity=0.50,
        vol_convexity_payoff=0.00,
        rebound_payoff=0.00,
    ),
    BanditSleeveSpec(
        sleeve_id="oracle_mark_arb",
        display_name="Oracle-vs-Mark Dislocation & Basis Arb",
        family="arbitrage",
        taker_fee_bp=4.5,
        maker_fee_bp=1.5,
        maker_fraction=0.35,
        half_spread_bp=1.5,
        slippage_bp=2.0,
        regime_likelihoods={
            REGIME_CALM_CARRY: 1.20,
            REGIME_TRENDING_MOMENTUM: 1.00,
            REGIME_HIGH_VOL_STRESS: 1.50,
            REGIME_CRISIS_CONTAGION: 1.25,
        },
        crisis_beta=0.03,
        basis_sensitivity=0.22,
        venue_concentration=0.30,
        depeg_sensitivity=0.25,
        adl_sensitivity=0.25,
        vol_convexity_payoff=0.05,
        rebound_payoff=0.05,
    ),
    BanditSleeveSpec(
        sleeve_id="maker_rebate",
        display_name="Passive Post-Only Spread & Maker Rebate",
        family="microstructure",
        taker_fee_bp=4.5,
        maker_fee_bp=1.5,
        maker_fraction=0.80,
        half_spread_bp=1.0,
        slippage_bp=1.2,
        regime_likelihoods={
            REGIME_CALM_CARRY: 1.50,
            REGIME_TRENDING_MOMENTUM: 0.65,
            REGIME_HIGH_VOL_STRESS: 0.65,
            REGIME_CRISIS_CONTAGION: 0.40,
        },
        crisis_beta=0.11,
        basis_sensitivity=0.18,
        venue_concentration=0.45,
        depeg_sensitivity=0.25,
        adl_sensitivity=0.20,
        vol_convexity_payoff=0.00,
        rebound_payoff=0.02,
    ),
    BanditSleeveSpec(
        sleeve_id="weekend_fade",
        display_name="Weekend Overextension Mean-Reversion Fade",
        family="mean_reversion",
        taker_fee_bp=4.5,
        maker_fee_bp=1.5,
        maker_fraction=0.25,
        half_spread_bp=2.0,
        slippage_bp=3.0,
        regime_likelihoods={
            REGIME_CALM_CARRY: 1.25,
            REGIME_TRENDING_MOMENTUM: 0.68,
            REGIME_HIGH_VOL_STRESS: 0.85,
            REGIME_CRISIS_CONTAGION: 0.55,
        },
        crisis_beta=0.09,
        basis_sensitivity=0.15,
        venue_concentration=0.40,
        depeg_sensitivity=0.20,
        adl_sensitivity=0.20,
        vol_convexity_payoff=0.01,
        rebound_payoff=0.04,
    ),
    BanditSleeveSpec(
        sleeve_id="unlock_beta_neutral",
        display_name="Token Unlock Beta-Neutral Short Event",
        family="event",
        taker_fee_bp=4.5,
        maker_fee_bp=1.5,
        maker_fraction=0.15,
        half_spread_bp=2.0,
        slippage_bp=3.0,
        regime_likelihoods={
            REGIME_CALM_CARRY: 0.95,
            REGIME_TRENDING_MOMENTUM: 1.35,
            REGIME_HIGH_VOL_STRESS: 1.15,
            REGIME_CRISIS_CONTAGION: 1.20,
        },
        crisis_beta=-0.05,
        basis_sensitivity=0.18,
        venue_concentration=0.35,
        depeg_sensitivity=0.18,
        adl_sensitivity=0.30,
        vol_convexity_payoff=0.03,
        rebound_payoff=0.00,
    ),
    BanditSleeveSpec(
        sleeve_id="vol_convexity_hedge",
        display_name="Long-Gamma & Rough-Vol Convexity Hedge",
        family="volatility",
        taker_fee_bp=5.0,
        maker_fee_bp=1.5,
        maker_fraction=0.20,
        half_spread_bp=2.0,
        slippage_bp=2.5,
        regime_likelihoods={
            REGIME_CALM_CARRY: 0.58,
            REGIME_TRENDING_MOMENTUM: 0.90,
            REGIME_HIGH_VOL_STRESS: 1.60,
            REGIME_CRISIS_CONTAGION: 1.85,
        },
        crisis_beta=-0.14,
        basis_sensitivity=0.08,
        venue_concentration=0.25,
        depeg_sensitivity=0.12,
        adl_sensitivity=0.10,
        vol_convexity_payoff=0.15,
        rebound_payoff=0.03,
    ),
    BanditSleeveSpec(
        sleeve_id="cascade_rebound",
        display_name="Post-Cascade Mechanical Liquidation Rebound",
        family="flow",
        taker_fee_bp=4.5,
        maker_fee_bp=1.5,
        maker_fraction=0.20,
        half_spread_bp=2.0,
        slippage_bp=3.0,
        regime_likelihoods={
            REGIME_CALM_CARRY: 0.65,
            REGIME_TRENDING_MOMENTUM: 0.85,
            REGIME_HIGH_VOL_STRESS: 1.55,
            REGIME_CRISIS_CONTAGION: 1.10,
        },
        crisis_beta=0.04,
        basis_sensitivity=0.12,
        venue_concentration=0.35,
        depeg_sensitivity=0.15,
        adl_sensitivity=0.15,
        vol_convexity_payoff=0.06,
        rebound_payoff=0.12,
    ),
)


def build_default_regime_priors(
    sleeves: Sequence[BanditSleeveSpec] = DEFAULT_BANDIT_SLEEVES,
) -> Dict[str, Dict[str, float]]:
    """Build regime -> {sleeve_id: P(regime | sleeve)} lookup table."""
    priors: Dict[str, Dict[str, float]] = {}
    for reg in SUPPORTED_REGIMES:
        priors[reg] = {
            sp.sleeve_id: float(sp.regime_likelihoods.get(reg, 1.0))
            for sp in sleeves
        }
    return priors


# ---------------------------------------------------------------------------
# Pure Math: Exact Bounded Simplex + ENB Floor Projection
# ---------------------------------------------------------------------------
def compute_weight_enb(weights: Union[Sequence[float], Mapping[str, float]]) -> float:
    """Compute weight-space Effective Number of Bets `ENB = 1 / sum(w_i^2)`."""
    vals = list(weights.values()) if isinstance(weights, Mapping) else list(weights)
    if not vals:
        return 0.0
    clean = []
    for v in vals:
        if not _is_finite_number(v):
            raise ValueError(f"non-finite weight in compute_weight_enb: {v!r}")
        clean.append(float(v))
    s = math.fsum(clean)
    if s <= _EPS:
        return 0.0
    ssq = math.fsum((v / s) ** 2 for v in clean)
    if ssq <= _EPS:
        return 0.0
    return float(1.0 / ssq)


def _exact_bounded_simplex_kkt(
    x: Sequence[float],
    w_min: float,
    w_max: float,
) -> List[float]:
    """Exact O(n log n) KKT Euclidean projection onto `{w : sum(w)=1, w_min <= w_i <= w_max}`.

    Solves `f(tau) = sum_i clip(x_i - tau, w_min, w_max) == 1.0` directly across
    its sorted piecewise-linear breakpoints (zero iterative bisection error).
    """
    n = len(x)
    if n == 1:
        return [1.0]
    if abs(n * w_min - 1.0) <= 1e-13:
        return [1.0 / n] * n
    if abs(n * w_max - 1.0) <= 1e-13:
        return [1.0 / n] * n

    # Shift by mean to prevent catastrophic cancellation on huge inputs
    mean_x = math.fsum(x) / n
    xs = [float(v) - mean_x for v in x]

    # Collect all 2n breakpoints where clip(xs_i - tau, w_min, w_max) changes slope
    knots: List[float] = []
    for v in xs:
        knots.append(v - w_max)
        knots.append(v - w_min)
    knots.sort()

    # Deduplicate near-identical knots
    unique_knots: List[float] = [knots[0]]
    for k in knots[1:]:
        if k - unique_knots[-1] > 1e-15:
            unique_knots.append(k)

    def _f(tau: float) -> float:
        return math.fsum(min(w_max, max(w_min, v - tau)) for v in xs)

    # f(tau) is non-increasing: f(unique_knots[0]) = n*w_max >= 1 >= n*w_min = f(unique_knots[-1])
    f_vals = [_f(k) for k in unique_knots]
    tau_star = unique_knots[-1]

    # Check boundary hits
    if f_vals[0] <= 1.0 + 1e-14:
        tau_star = unique_knots[0]
    elif f_vals[-1] >= 1.0 - 1e-14:
        tau_star = unique_knots[-1]
    else:
        # Binary search for bracket [lo, lo + 1] with f(lo) >= 1 >= f(lo + 1)
        lo = 0
        hi = len(unique_knots) - 1
        while hi - lo > 1:
            mid = (lo + hi) // 2
            if f_vals[mid] >= 1.0:
                lo = mid
            else:
                hi = mid
        f_lo = f_vals[lo]
        f_hi = f_vals[hi]
        if abs(f_lo - f_hi) <= 1e-15:
            tau_star = unique_knots[lo]
        else:
            frac = (f_lo - 1.0) / (f_lo - f_hi)
            tau_star = unique_knots[lo] + frac * (unique_knots[hi] - unique_knots[lo])

    w = [min(w_max, max(w_min, v - tau_star)) for v in xs]

    # Polish sub-1e-14 residual strictly on interior (unclamped) coordinates
    resid = 1.0 - math.fsum(w)
    if abs(resid) > 1e-15:
        free_idx = [
            i for i in range(n)
            if (resid > 0.0 and w[i] < w_max - 1e-14) or (resid < 0.0 and w[i] > w_min + 1e-14)
        ]
        if free_idx:
            delta = resid / len(free_idx)
            for i in free_idx:
                w[i] = min(w_max, max(w_min, w[i] + delta))
    return w


def _enforce_enb_floor_convex(
    w: Sequence[float],
    w_min: float,
    w_max: float,
    min_enb: float,
    prior: Optional[Sequence[float]] = None,
) -> List[float]:
    """Enforce `ENB(w) = 1 / sum(w_i^2) >= min_enb` via exact closed-form convex shrinkage.

    Shrinks `w` along the convex segment `w(t) = p + t * (w - p)` (`t in [0, 1]`)
    toward a feasible anchor `p in Delta_n cap [w_min, w_max]^n` with
    `ENB(p) >= min_enb` (default equal-weight uniform `u = (1/n, ..., 1/n)`).
    """
    n = len(w)
    if min_enb <= 1.0 + 1e-15 or n <= 1:
        return list(w)
    if min_enb >= float(n) - 1e-12:
        return [1.0 / n] * n

    h_max = 1.0 / float(min_enb)
    h_cur = math.fsum(v * v for v in w)
    if h_cur <= h_max - 1e-15:
        return list(w)

    # Determine feasible anchor p satisfying bounds and ||p||_2^2 <= h_max
    u = [1.0 / n] * n
    if prior is not None and len(prior) == n:
        p_cand = _exact_bounded_simplex_kkt(prior, w_min, w_max)
        h_p = math.fsum(v * v for v in p_cand)
        if h_p <= h_max - 1e-14:
            p = p_cand
        else:
            # First shrink custom prior toward uniform u so it satisfies ENB >= min_enb
            p = _enforce_enb_floor_convex(p_cand, w_min, w_max, min_enb, prior=None)
    else:
        p = u

    h_p = math.fsum(v * v for v in p)
    # Apply tiny conservative target margin to defeat boundary IEEE-754 rounding
    h_u = 1.0 / float(n)
    h_target = max(h_p, min(h_max, h_max * (1.0 - 1e-12)))
    if h_target <= h_p + 1e-15:
        return list(p)

    # Solve ||p + t * d||_2^2 = h_target for unique root t in [0, 1)
    d = [w[i] - p[i] for i in range(n)]
    dd = math.fsum(di * di for di in d)
    if dd <= 1e-24:
        return list(p)

    pd = math.fsum(p[i] * d[i] for i in range(n))
    disc = max(0.0, pd * pd + dd * (h_target - h_p))
    t_star = (-pd + math.sqrt(disc)) / dd
    t_star = min(1.0, max(0.0, t_star))

    out = [min(w_max, max(w_min, p[i] + t_star * d[i])) for i in range(n)]

    # Final machine-precision simplex polish preserving bounds & ENB
    resid = 1.0 - math.fsum(out)
    if abs(resid) > 1e-14:
        free_idx = [
            i for i in range(n)
            if (resid > 0.0 and out[i] < w_max - 1e-14) or (resid < 0.0 and out[i] > w_min + 1e-14)
        ]
        if free_idx:
            delta = resid / len(free_idx)
            for i in free_idx:
                out[i] = min(w_max, max(w_min, out[i] + delta))

    # Defensive verification: if ULP rounding left ENB infinitesimally below min_enb, nudge toward u
    if math.fsum(v * v for v in out) > h_max and h_u < h_max:
        d_u = [out[i] - u[i] for i in range(n)]
        dd_u = math.fsum(di * di for di in d_u)
        if dd_u > 1e-24:
            t_u = math.sqrt(max(0.0, (h_max * (1.0 - 1e-11) - h_u) / dd_u))
            t_u = min(1.0, max(0.0, t_u))
            out = [u[i] + t_u * d_u[i] for i in range(n)]

    return out


@overload
def project_simplex_bounded(
    raw_weights: Sequence[float],
    w_min: float = 0.02,
    w_max: float = 0.25,
    min_enb: float = 5.0,
    *,
    prior_weights: Optional[Sequence[float]] = None,
) -> List[float]: ...


@overload
def project_simplex_bounded(
    raw_weights: Mapping[str, float],
    w_min: float = 0.02,
    w_max: float = 0.25,
    min_enb: float = 5.0,
    *,
    prior_weights: Optional[Mapping[str, float]] = None,
) -> Dict[str, float]: ...


def project_simplex_bounded(
    raw_weights: Union[Sequence[float], Mapping[str, float]],
    w_min: float = 0.02,
    w_max: float = 0.25,
    min_enb: float = 5.0,
    *,
    prior_weights: Optional[Union[Sequence[float], Mapping[str, float]]] = None,
) -> Union[List[float], Dict[str, float]]:
    """Exact deterministic bounded simplex + ENB floor projection.

    Guarantees on return:
      1. `abs(sum(w) - 1.0) < 1e-12`
      2. `w_min <= w_i <= w_max` for every `i`
      3. `ENB(w) = 1.0 / sum(w_i^2) >= min_enb`

    Accepts either a `Sequence[float]` (returns `List[float]`) or a
    `Mapping[str, float]` (returns `Dict[str, float]` with matching keys).
    Raises `ValueError` fail-closed on non-finite inputs or infeasible bounds.
    """
    is_mapping = isinstance(raw_weights, Mapping)
    if is_mapping:
        keys = list(raw_weights.keys())
        raw_seq = [raw_weights[k] for k in keys]
    else:
        keys = []
        raw_seq = list(raw_weights)

    n = len(raw_seq)
    if n == 0:
        raise ValueError("raw_weights must be non-empty")

    vals: List[float] = []
    for idx, v in enumerate(raw_seq):
        if not _is_finite_number(v):
            raise ValueError(f"raw_weights[{idx}] must be finite, got {v!r}")
        vals.append(float(v))

    lo = _clean_float(w_min)
    hi = _clean_float(w_max)
    enb_req = _clean_float(min_enb)

    if lo < 0.0 or hi > 1.0 + 1e-12 or lo > hi + 1e-12:
        raise ValueError(f"invalid bounds: require 0 <= w_min <= w_max <= 1, got [{lo}, {hi}]")
    hi = min(1.0, hi)
    lo = max(0.0, lo)
    if n * lo > 1.0 + 1e-12:
        raise ValueError(f"infeasible w_min={lo} for n={n} sleeves (n * w_min = {n * lo:.6f} > 1.0)")
    if n * hi < 1.0 - 1e-12:
        raise ValueError(f"infeasible w_max={hi} for n={n} sleeves (n * w_max = {n * hi:.6f} < 1.0)")
    if enb_req < 1.0 - 1e-12 or enb_req > float(n) + 1e-12:
        raise ValueError(f"infeasible min_enb={enb_req} for n={n} sleeves (must be in [1.0, {n}])")
    enb_req = min(float(n), max(1.0, enb_req))

    # Scale-invariant normalization for non-negative unnormalized score vectors
    if all(v >= 0.0 for v in vals):
        s_raw = math.fsum(vals)
        if s_raw > _EPS:
            x = [v / s_raw for v in vals]
        else:
            x = [1.0 / n] * n
    else:
        x = list(vals)

    # Parse optional equal-risk prior
    prior_vec: Optional[List[float]] = None
    if prior_weights is not None:
        if isinstance(prior_weights, Mapping):
            if not is_mapping:
                raise ValueError("prior_weights mapping requires raw_weights mapping")
            p_raw = [prior_weights[k] for k in keys]
        else:
            p_raw = list(prior_weights)
        if len(p_raw) != n:
            raise ValueError(f"prior_weights length {len(p_raw)} != {n}")
        if any(not _is_finite_number(v) for v in p_raw):
            raise ValueError("prior_weights contains non-finite value")
        p_floats = [float(v) for v in p_raw]
        if all(v >= 0.0 for v in p_floats) and math.fsum(p_floats) > _EPS:
            ps = math.fsum(p_floats)
            prior_vec = [v / ps for v in p_floats]
        else:
            prior_vec = p_floats

    # Step 1: exact KKT bounded simplex projection
    w_box = _exact_bounded_simplex_kkt(x, lo, hi)

    # Step 2: exact convex ENB floor enforcement
    w_proj = _enforce_enb_floor_convex(w_box, lo, hi, enb_req, prior=prior_vec)
    w_clean = [0.0 if abs(v) < 1e-15 else float(v) for v in w_proj]

    if is_mapping:
        return {k: w_clean[i] for i, k in enumerate(keys)}
    return w_clean


# ---------------------------------------------------------------------------
# Router Configuration & Step Result Contracts
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class BanditRouterConfig:
    """Configuration for OnlineBanditMetaRouter (strictly PAPER_SHADOW_ONLY)."""

    execution_mode: str = EXECUTION_MODE
    live_order_capable: bool = LIVE_ORDER_CAPABLE
    live: bool = False

    # Discounted Multiplicative Weights / Bayesian Hedge / EXP3 parameters
    gamma: float = 0.96                  # Discount/forgetting factor in (0, 1]
    eta: float = 0.09                    # Anti-noise Hedge learning rate > 0 (avoids chasing 1-day noise)
    exp3_exploration_eps: float = 0.0    # 0.0 = full-info Hedge; >0 = EXP3 importance weighting
    regime_prior_strength: float = 1.6   # Exponent beta on P(regime | sleeve)^beta
    utility_clip: float = 3.0            # Symmetric clip [-c, +c] against single-bar outlier noise
    lambda_dd: float = 2.0               # Underwater drawdown penalty
    lambda_cost: float = 1.5             # Prior-bar turnover penalty
    vol_floor: float = 0.002             # Minimum daily vol denominator floor

    # Convex Diversification & Anti-Whipsaw Constraints
    w_min: float = 0.02                  # Min floor on healthy sleeves (>= 0.02)
    w_max: float = 0.25                  # Max single-sleeve cap (<= 0.25)
    min_enb: float = 5.0                 # Min Effective Number of Bets (1 / sum(w^2) >= 5.0)
    max_rebalance_l1: float = 0.16       # Max L1 turnover budget sum|w_t - w_{t-1}| per step
    min_rebalance_l1: float = 0.025      # L1 no-trade deadband (anti-whipsaw; never blocks quarantine)
    use_equal_risk_prior: bool = True    # Shrink toward causal inverse-vol prior for ENB floor

    # Cold-Sleeve Quarantine & Fail-Closed Freshness
    dd_kill_threshold: float = 0.18      # Quarantine sleeve when trailing drawdown depth >= 18%
    dd_recovery_threshold: float = 0.09  # Hysteresis recovery threshold (< dd_kill_threshold)
    drawdown_convention: str = "signed"  # "signed" (dd <= 0) or "magnitude" (dd >= 0)
    max_staleness_ms: int = 172_800_000  # 48h freshness cap (GROUND_TRUTH.md §2)

    def __post_init__(self) -> None:
        enforce_paper_shadow_only(
            live=self.live,
            live_order_capable_flag=self.live_order_capable,
            execution_mode=self.execution_mode,
        )
        g = _clean_float(self.gamma)
        if not (0.0 < g <= 1.0):
            raise ValueError(f"gamma must be in (0, 1], got {self.gamma!r}")
        e = _clean_float(self.eta)
        if e <= 0.0:
            raise ValueError(f"eta must be > 0, got {self.eta!r}")
        eps = _clean_float(self.exp3_exploration_eps)
        if not (0.0 <= eps < 1.0):
            raise ValueError(f"exp3_exploration_eps must be in [0, 1), got {self.exp3_exploration_eps!r}")
        if _clean_float(self.regime_prior_strength) < 0.0:
            raise ValueError("regime_prior_strength must be >= 0")
        if _clean_float(self.utility_clip) <= 0.0:
            raise ValueError("utility_clip must be > 0")
        if _clean_float(self.lambda_dd) < 0.0 or _clean_float(self.lambda_cost) < 0.0:
            raise ValueError("lambda_dd and lambda_cost must be >= 0")
        if _clean_float(self.vol_floor) <= 0.0:
            raise ValueError("vol_floor must be > 0")
        wmin = _clean_float(self.w_min)
        wmax = _clean_float(self.w_max)
        if not (0.0 <= wmin <= wmax <= 1.0):
            raise ValueError(f"require 0 <= w_min <= w_max <= 1, got [{wmin}, {wmax}]")
        if _clean_float(self.min_enb) < 1.0:
            raise ValueError("min_enb must be >= 1.0")
        if _clean_float(self.max_rebalance_l1) < 0.0 or _clean_float(self.max_rebalance_l1) > 2.0 + 1e-12:
            raise ValueError("max_rebalance_l1 must be in [0.0, 2.0]")
        if _clean_float(self.min_rebalance_l1) < 0.0 or _clean_float(self.min_rebalance_l1) > _clean_float(self.max_rebalance_l1) + 1e-12:
            raise ValueError("min_rebalance_l1 must be in [0.0, max_rebalance_l1]")
        dd_kill = _clean_float(self.dd_kill_threshold)
        dd_rec = _clean_float(self.dd_recovery_threshold)
        if not (0.0 < dd_kill <= 1.0):
            raise ValueError("dd_kill_threshold must be in (0, 1]")
        if not (0.0 <= dd_rec <= dd_kill):
            raise ValueError("dd_recovery_threshold must be in [0, dd_kill_threshold]")
        if self.drawdown_convention not in ("signed", "magnitude"):
            raise ValueError("drawdown_convention must be 'signed' or 'magnitude'")
        if isinstance(self.max_staleness_ms, bool) or not isinstance(self.max_staleness_ms, int) or self.max_staleness_ms <= 0:
            raise ValueError("max_staleness_ms must be a positive int")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "execution_mode": self.execution_mode,
            "live_order_capable": bool(self.live_order_capable),
            "gamma": _clean_float(self.gamma, 6),
            "eta": _clean_float(self.eta, 6),
            "exp3_exploration_eps": _clean_float(self.exp3_exploration_eps, 6),
            "regime_prior_strength": _clean_float(self.regime_prior_strength, 4),
            "utility_clip": _clean_float(self.utility_clip, 4),
            "lambda_dd": _clean_float(self.lambda_dd, 4),
            "lambda_cost": _clean_float(self.lambda_cost, 4),
            "vol_floor": _clean_float(self.vol_floor, 6),
            "w_min": _clean_float(self.w_min, 6),
            "w_max": _clean_float(self.w_max, 6),
            "min_enb": _clean_float(self.min_enb, 4),
            "max_rebalance_l1": _clean_float(self.max_rebalance_l1, 6),
            "min_rebalance_l1": _clean_float(self.min_rebalance_l1, 6),
            "use_equal_risk_prior": bool(self.use_equal_risk_prior),
            "dd_kill_threshold": _clean_float(self.dd_kill_threshold, 4),
            "dd_recovery_threshold": _clean_float(self.dd_recovery_threshold, 4),
            "drawdown_convention": self.drawdown_convention,
            "max_staleness_ms": int(self.max_staleness_ms),
        }


@dataclass(frozen=True)
class BanditStepResult:
    """Strictly causal output of one bar update in OnlineBanditMetaRouter."""

    step_index: int
    regime_label: str
    weights: Dict[str, float]
    aim_weights: Dict[str, float]
    prev_weights: Dict[str, float]
    utilities: Dict[str, float]
    regime_likelihoods: Dict[str, float]
    enb: float
    turnover_l1: float
    quarantined_sleeves: Tuple[str, ...]
    quarantine_reasons: Dict[str, str]
    healthy_count: int
    halted: bool
    halt_reason: Optional[str]
    quarantine_turnover_override: bool
    effective_constraints_relaxed: bool
    realized_router_return: float
    best_fixed_sleeve: str
    best_fixed_sleeve_cum_return: float
    router_cum_return: float
    empirical_return_regret: float
    empirical_utility_regret: float
    theoretical_regret_bound: float
    theoretical_avg_regret_bound: float
    execution_mode: str = EXECUTION_MODE
    live_order_capable: bool = LIVE_ORDER_CAPABLE

    def to_dict(self) -> Dict[str, Any]:
        return {
            "step_index": int(self.step_index),
            "regime_label": self.regime_label,
            "weights": {k: _clean_float(v, 12) for k, v in self.weights.items()},
            "aim_weights": {k: _clean_float(v, 12) for k, v in self.aim_weights.items()},
            "prev_weights": {k: _clean_float(v, 12) for k, v in self.prev_weights.items()},
            "utilities": {k: _clean_float(v, 8) for k, v in self.utilities.items()},
            "regime_likelihoods": {k: _clean_float(v, 6) for k, v in self.regime_likelihoods.items()},
            "enb": _clean_float(self.enb, 8),
            "turnover_l1": _clean_float(self.turnover_l1, 10),
            "quarantined_sleeves": list(self.quarantined_sleeves),
            "quarantine_reasons": dict(self.quarantine_reasons),
            "healthy_count": int(self.healthy_count),
            "halted": bool(self.halted),
            "halt_reason": self.halt_reason,
            "quarantine_turnover_override": bool(self.quarantine_turnover_override),
            "effective_constraints_relaxed": bool(self.effective_constraints_relaxed),
            "realized_router_return": _clean_float(self.realized_router_return, 10),
            "best_fixed_sleeve": self.best_fixed_sleeve,
            "best_fixed_sleeve_cum_return": _clean_float(self.best_fixed_sleeve_cum_return, 8),
            "router_cum_return": _clean_float(self.router_cum_return, 8),
            "empirical_return_regret": _clean_float(self.empirical_return_regret, 8),
            "empirical_utility_regret": _clean_float(self.empirical_utility_regret, 8),
            "theoretical_regret_bound": _clean_float(self.theoretical_regret_bound, 8),
            "theoretical_avg_regret_bound": _clean_float(self.theoretical_avg_regret_bound, 8),
            "execution_mode": self.execution_mode,
            "live_order_capable": bool(self.live_order_capable),
        }


# ---------------------------------------------------------------------------
# Stateful Strictly Causal Online Bandit & Bayesian Regime Router
# ---------------------------------------------------------------------------
def _evaluate_sleeve_health_telemetry(
    health_val: Any,
    max_staleness_ms: int,
) -> Optional[str]:
    """Return quarantine reason string if sleeve health telemetry fails closed, else None."""
    if health_val is None:
        return "MISSING_HEALTH_TELEMETRY"
    if isinstance(health_val, bool):
        return None if health_val else "UNHEALTHY_FLAG"
    if isinstance(health_val, str):
        norm = health_val.strip().upper()
        if not norm or norm in _UNHEALTHY_STATUS_STRINGS:
            return f"UNHEALTHY_STATUS:{norm or 'EMPTY'}"
        return None
    if isinstance(health_val, Mapping):
        if health_val.get("healthy") is False or health_val.get("ok") is False:
            return "UNHEALTHY_TELEMETRY"
        if health_val.get("stale") is True or health_val.get("quarantined") is True:
            return "STALE_OR_QUARANTINED_TELEMETRY"
        status = health_val.get("status")
        if isinstance(status, str) and status.strip().upper() in _UNHEALTHY_STATUS_STRINGS:
            return f"UNHEALTHY_STATUS:{status.strip().upper()}"
        age_ms = health_val.get("age_ms")
        if age_ms is not None:
            if not _is_finite_number(age_ms) or float(age_ms) < 0.0 or float(age_ms) > float(max_staleness_ms):
                return "STALE_AGE_EXCEEDED"
        return None
    if _is_finite_number(health_val):
        return None if float(health_val) >= 0.5 else "LOW_HEALTH_SCORE"
    return "INVALID_HEALTH_TELEMETRY"


class OnlineBanditMetaRouter:
    """Strictly causal Discounted Hedge/EXP3 + Bayesian Regime-Conditional Strategy Router."""

    def __init__(
        self,
        sleeve_names: Optional[Sequence[str]] = None,
        config: Optional[BanditRouterConfig] = None,
        regime_priors: Optional[Mapping[str, Mapping[str, float]]] = None,
        *,
        live: bool = False,
    ) -> None:
        enforce_paper_shadow_only(live=live)
        self.config: BanditRouterConfig = config or BanditRouterConfig()
        enforce_paper_shadow_only(
            live=self.config.live,
            live_order_capable_flag=self.config.live_order_capable,
            execution_mode=self.config.execution_mode,
        )

        if sleeve_names is None:
            names = tuple(sp.sleeve_id for sp in DEFAULT_BANDIT_SLEEVES)
        else:
            names = tuple(str(s).strip() for s in sleeve_names)
        if not names or any(not s for s in names) or len(set(names)) != len(names):
            raise ValueError("sleeve_names must be a non-empty sequence of unique non-empty strings")
        self.sleeve_names: Tuple[str, ...] = names
        self._n: int = len(names)

        if regime_priors is None:
            base_priors = build_default_regime_priors()
            self._regime_priors: Dict[str, Dict[str, float]] = {
                reg: {sid: float(base_priors[reg].get(sid, 1.0)) for sid in names}
                for reg in SUPPORTED_REGIMES
            }
        else:
            cleaned_priors: Dict[str, Dict[str, float]] = {}
            for reg, s_map in regime_priors.items():
                r_key = str(reg).strip()
                cleaned_priors[r_key] = {}
                for sid in names:
                    val = s_map.get(sid, 1.0)
                    if not _is_finite_number(val) or float(val) <= 0.0:
                        raise ValueError(f"regime prior P({r_key}|{sid}) must be finite > 0, got {val!r}")
                    cleaned_priors[r_key][sid] = float(val)
            self._regime_priors = cleaned_priors

        self.execution_mode: str = EXECUTION_MODE
        self.live_order_capable: bool = LIVE_ORDER_CAPABLE
        self.reset()

    def reset(self) -> None:
        """Reset all causal online state to clean uniform prior."""
        n = self._n
        init_w = 1.0 / n
        self._weights: Dict[str, float] = {s: init_w for s in self.sleeve_names}
        self._last_sleeve_turn: Dict[str, float] = {s: 0.0 for s in self.sleeve_names}
        self._log_skill: Dict[str, float] = {s: 0.0 for s in self.sleeve_names}
        self._quarantined: Dict[str, bool] = {s: False for s in self.sleeve_names}
        self._step_count: int = 0
        self._last_bar_ts_ms: Optional[int] = None
        self._last_accepted_decision_ts_ms: Optional[int] = None

        # Regret accounting (strictly causal realized performance)
        self._router_equity: float = 1.0
        self._sleeve_equity: Dict[str, float] = {s: 1.0 for s in self.sleeve_names}
        self._cum_router_util: float = 0.0
        self._cum_sleeve_util: Dict[str, float] = {s: 0.0 for s in self.sleeve_names}

    @property
    def current_weights(self) -> Dict[str, float]:
        return dict(self._weights)

    @property
    def step_count(self) -> int:
        return self._step_count

    @property
    def quarantined_sleeves(self) -> Tuple[str, ...]:
        return tuple(s for s in self.sleeve_names if self._quarantined[s])

    @property
    def router_equity(self) -> float:
        return float(self._router_equity)

    @property
    def sleeve_equities(self) -> Dict[str, float]:
        return dict(self._sleeve_equity)

    @property
    def log_skills(self) -> Dict[str, float]:
        return dict(self._log_skill)

    @property
    def last_bar_ts_ms(self) -> Optional[int]:
        return self._last_bar_ts_ms

    @property
    def last_accepted_decision_ts_ms(self) -> Optional[int]:
        return self._last_accepted_decision_ts_ms

    def _regime_likelihood_vector(self, regime_label: str) -> Dict[str, float]:
        table = self._regime_priors.get(regime_label)
        if table is None:
            return {s: 1.0 for s in self.sleeve_names}
        return {s: float(table.get(s, 1.0)) for s in self.sleeve_names}

    def _compute_dd_depth(self, dd_raw: float) -> Tuple[Optional[float], Optional[str]]:
        if self.config.drawdown_convention == "signed":
            if dd_raw < -1.0 - 1e-9:
                return None, "INVALID_SIGNED_DRAWDOWN_BELOW_MINUS_ONE"
            return max(0.0, -dd_raw), None
        # magnitude convention
        if dd_raw < -1e-9 or dd_raw > 1.0 + 1e-9:
            return None, "INVALID_MAGNITUDE_DRAWDOWN_OUT_OF_RANGE"
        return max(0.0, dd_raw), None

    def _theoretical_regret_bounds(self, t_steps: int) -> Tuple[float, float]:
        t_eff = max(int(t_steps), 1)
        c = self.config.utility_clip
        eta = self.config.eta
        # Freund-Schapire / Hoeffding static Hedge upper bound for u in [-c, +c]
        total_bound = (math.log(max(self._n, 1)) / eta) + 0.5 * eta * (c * c) * float(t_eff)
        avg_bound = total_bound / float(t_eff)
        return float(total_bound), float(avg_bound)

    def _make_halt_result(
        self,
        *,
        step_idx: int,
        regime_label: str,
        prev_w: Dict[str, float],
        reason: str,
        quarantine_reasons: Dict[str, str],
        utilities: Dict[str, float],
        reg_like: Dict[str, float],
        realized_ret: float,
        preserve_learning_state: bool = False,
    ) -> BanditStepResult:
        zero_w = {s: 0.0 for s in self.sleeve_names}
        turn_l1 = math.fsum(abs(zero_w[s] - prev_w[s]) for s in self.sleeve_names)
        if not preserve_learning_state:
            self._last_sleeve_turn = {s: abs(zero_w[s] - prev_w[s]) for s in self.sleeve_names}
        self._weights = zero_w
        for s in self.sleeve_names:
            self._quarantined[s] = True

        best_sid = max(self.sleeve_names, key=lambda s: (self._sleeve_equity[s], s))
        best_cum = self._sleeve_equity[best_sid] - 1.0
        router_cum = self._router_equity - 1.0
        emp_ret_regret = best_cum - router_cum
        best_u = max(self._cum_sleeve_util.values())
        emp_u_regret = best_u - self._cum_router_util
        tot_b, avg_b = self._theoretical_regret_bounds(step_idx)

        return BanditStepResult(
            step_index=step_idx,
            regime_label=regime_label,
            weights=dict(zero_w),
            aim_weights=dict(zero_w),
            prev_weights=dict(prev_w),
            utilities=dict(utilities),
            regime_likelihoods=dict(reg_like),
            enb=0.0,
            turnover_l1=turn_l1,
            quarantined_sleeves=tuple(self.sleeve_names),
            quarantine_reasons=dict(quarantine_reasons),
            healthy_count=0,
            halted=True,
            halt_reason=reason,
            quarantine_turnover_override=(turn_l1 > self.config.max_rebalance_l1 + 1e-12),
            effective_constraints_relaxed=False,
            realized_router_return=realized_ret,
            best_fixed_sleeve=best_sid,
            best_fixed_sleeve_cum_return=best_cum,
            router_cum_return=router_cum,
            empirical_return_regret=emp_ret_regret,
            empirical_utility_regret=emp_u_regret,
            theoretical_regret_bound=tot_b,
            theoretical_avg_regret_bound=avg_b,
        )

    def _validate_step_clock(
        self,
        *,
        bar_ts_ms: Optional[int],
        arrival_ts_ms: Optional[int],
        decision_ts_ms: Optional[int],
        bar_duration_ms: int,
    ) -> Optional[str]:
        """Strictly require valid, monotonic, arrived, fresh clock fields (fail-closed)."""
        if isinstance(bar_duration_ms, bool) or not isinstance(bar_duration_ms, int) or bar_duration_ms < 0:
            return "UNKNOWN_TIMESTAMP"
        for ts_val in (bar_ts_ms, arrival_ts_ms, decision_ts_ms):
            if ts_val is None or isinstance(ts_val, bool) or not isinstance(ts_val, int) or ts_val <= 0:
                return "UNKNOWN_TIMESTAMP"
        assert bar_ts_ms is not None and arrival_ts_ms is not None and decision_ts_ms is not None
        if self._last_bar_ts_ms is not None and bar_ts_ms <= self._last_bar_ts_ms:
            return "NON_MONOTONIC_TIMESTAMP"
        if (
            self._last_accepted_decision_ts_ms is not None
            and decision_ts_ms <= self._last_accepted_decision_ts_ms
        ):
            return "NON_MONOTONIC_DECISION_TIMESTAMP"
        bar_avail_ts = bar_ts_ms + bar_duration_ms
        if arrival_ts_ms < bar_avail_ts:
            return "INVALID_ARRIVAL_TIMESTAMP"
        if max(bar_avail_ts, arrival_ts_ms) > decision_ts_ms:
            return "UNARRIVED_FUTURE_TIMESTAMP"
        if (decision_ts_ms - bar_avail_ts) > self.config.max_staleness_ms:
            return "STALE_TIMESTAMP"
        return None

    def step(
        self,
        sleeve_returns: Mapping[str, float],
        sleeve_vols: Mapping[str, float],
        sleeve_drawdowns: Mapping[str, float],
        regime_label: Optional[str],
        sleeve_health: Optional[Mapping[str, Any]] = None,
        *,
        bar_ts_ms: Optional[int] = None,
        arrival_ts_ms: Optional[int] = None,
        decision_ts_ms: Optional[int] = None,
        bar_duration_ms: int = 0,
        live: bool = False,
    ) -> BanditStepResult:
        """Execute one strictly causal online routing step and return next-bar weights.

        Requires explicit valid clock telemetry (`bar_ts_ms`, `arrival_ts_ms`,
        `decision_ts_ms`). Missing, invalid, non-monotonic, unarrived
        (`arrival_ts_ms > decision_ts_ms`), or stale clocks fail closed BEFORE
        any return booking, equity update, or bandit learning mutation.
        """
        enforce_paper_shadow_only(live=live)
        cfg = self.config
        prev_w = dict(self._weights)

        # 1. Global regime & mandatory clock fail-closed validation BEFORE ANY state/equity mutation!
        halt_reason: Optional[str] = None
        if regime_label is None or not isinstance(regime_label, str) or not regime_label.strip():
            halt_reason = "INVALID_OR_MISSING_REGIME"
            reg_str = REGIME_FAIL_CLOSED_HALT
        else:
            reg_str = regime_label.strip()
            if reg_str == REGIME_FAIL_CLOSED_HALT:
                halt_reason = "REGIME_FAIL_CLOSED_HALT"

        if halt_reason is None:
            halt_reason = self._validate_step_clock(
                bar_ts_ms=bar_ts_ms,
                arrival_ts_ms=arrival_ts_ms,
                decision_ts_ms=decision_ts_ms,
                bar_duration_ms=bar_duration_ms,
            )

        reg_like = self._regime_likelihood_vector(reg_str)

        if halt_reason is not None:
            q_reasons = {s: halt_reason for s in self.sleeve_names}
            zeros_u = {s: 0.0 for s in self.sleeve_names}
            return self._make_halt_result(
                step_idx=self._step_count,
                regime_label=reg_str,
                prev_w=prev_w,
                reason=halt_reason,
                quarantine_reasons=q_reasons,
                utilities=zeros_u,
                reg_like=reg_like,
                realized_ret=0.0,
                preserve_learning_state=True,
            )

        assert bar_ts_ms is not None and decision_ts_ms is not None
        self._last_bar_ts_ms = bar_ts_ms
        self._last_accepted_decision_ts_ms = decision_ts_ms
        self._step_count += 1
        step_idx = self._step_count

        # Compute realized bar return on held prev_w strictly AFTER causal clock verification
        realized_ret = 0.0
        for s in self.sleeve_names:
            r_raw = sleeve_returns.get(s) if isinstance(sleeve_returns, Mapping) else None
            if _is_finite_number(r_raw) and float(r_raw) > -1.0:
                rf = float(r_raw)
                realized_ret += prev_w[s] * rf
                self._sleeve_equity[s] *= max(1e-9, 1.0 + rf)
        self._router_equity *= max(1e-9, 1.0 + realized_ret)

        # 2. Per-sleeve fail-closed validation & Cold-Sleeve Quarantine
        healthy: List[str] = []
        quarantine_reasons: Dict[str, str] = {}
        clean_ret: Dict[str, float] = {}
        clean_vol: Dict[str, float] = {}
        clean_dd_depth: Dict[str, float] = {}

        for s in self.sleeve_names:
            r_raw = sleeve_returns.get(s) if isinstance(sleeve_returns, Mapping) else None
            v_raw = sleeve_vols.get(s) if isinstance(sleeve_vols, Mapping) else None
            d_raw = sleeve_drawdowns.get(s) if isinstance(sleeve_drawdowns, Mapping) else None

            reason: Optional[str] = None
            if not _is_finite_number(r_raw) or float(r_raw) <= -1.0:
                reason = "NAN_OR_INVALID_RETURN"
            elif not _is_finite_number(v_raw) or float(v_raw) <= 0.0:
                reason = "NAN_OR_INVALID_VOL"
            elif not _is_finite_number(d_raw):
                reason = "NAN_OR_INVALID_DRAWDOWN"
            else:
                dd_depth, dd_err = self._compute_dd_depth(float(d_raw))
                if dd_err is not None or dd_depth is None:
                    reason = dd_err or "INVALID_DRAWDOWN"
                else:
                    if sleeve_health is not None:
                        if s not in sleeve_health:
                            reason = "MISSING_HEALTH_TELEMETRY"
                        else:
                            reason = _evaluate_sleeve_health_telemetry(
                                sleeve_health[s], cfg.max_staleness_ms
                            )
                    if reason is None:
                        if dd_depth >= cfg.dd_kill_threshold:
                            reason = "DD_KILL_THRESHOLD_BREACH"
                        elif self._quarantined[s] and dd_depth > cfg.dd_recovery_threshold:
                            reason = "DD_RECOVERY_HYSTERESIS_HOLD"

                    if reason is None:
                        clean_ret[s] = float(r_raw)
                        clean_vol[s] = max(float(v_raw), cfg.vol_floor)
                        clean_dd_depth[s] = dd_depth

            if reason is not None:
                quarantine_reasons[s] = reason
                self._quarantined[s] = True
            else:
                healthy.append(s)
                self._quarantined[s] = False

        if not healthy:
            zeros_u = {s: 0.0 for s in self.sleeve_names}
            return self._make_halt_result(
                step_idx=step_idx,
                regime_label=reg_str,
                prev_w=prev_w,
                reason="ALL_SLEEVES_QUARANTINED",
                quarantine_reasons=quarantine_reasons,
                utilities=zeros_u,
                reg_like=reg_like,
                realized_ret=realized_ret,
            )

        # 3. Causal Risk-Adjusted Utility & Discounted Multiplicative Weights Update
        c = cfg.utility_clip
        utilities: Dict[str, float] = {}
        for s in self.sleeve_names:
            if s in quarantine_reasons:
                utilities[s] = -c
                # Decay skill score safely while quarantined (do not explode negative log-skill)
                self._log_skill[s] = cfg.gamma * self._log_skill[s] - cfg.eta * min(c, 0.5)
                self._cum_sleeve_util[s] += -c
                continue

            r_i = clean_ret[s]
            vol_i = clean_vol[s]
            dd_i = clean_dd_depth[s]
            turn_i = self._last_sleeve_turn[s]

            raw_u = (r_i / vol_i) - (cfg.lambda_dd * dd_i) - (cfg.lambda_cost * turn_i)
            u_i = min(c, max(-c, raw_u))
            utilities[s] = u_i

            if cfg.exp3_exploration_eps > 0.0:
                denom_p = max(prev_w[s], cfg.exp3_exploration_eps)
                u_hat = min(c, max(-c, u_i / denom_p))
            else:
                u_hat = u_i

            self._log_skill[s] = cfg.gamma * self._log_skill[s] + cfg.eta * u_hat
            self._cum_sleeve_util[s] += u_i

        self._cum_router_util += math.fsum(prev_w[s] * utilities[s] for s in self.sleeve_names)

        # 4. Bayesian Regime-Conditional Posterior Scores on Healthy Sleeves
        #    w_{i,t+1} proportional to w_{i,t}^gamma * exp(eta * u_{i,t}) * P(regime_t | sleeve_i)^beta
        max_ls = max(self._log_skill[s] for s in healthy)
        raw_healthy: List[float] = []
        inv_vol_prior: List[float] = []
        for s in healthy:
            mw_score = math.exp(max(-60.0, min(60.0, self._log_skill[s] - max_ls)))
            reg_factor = reg_like[s] ** cfg.regime_prior_strength
            raw_healthy.append(mw_score * reg_factor)
            inv_vol_prior.append(1.0 / clean_vol[s])

        # 5. Exact Bounded Simplex + ENB Floor Projection onto Healthy Sleeves
        k = len(healthy)
        eff_w_min = min(cfg.w_min, 1.0 / k)
        eff_w_max = max(cfg.w_max, 1.0 / k)
        eff_min_enb = min(cfg.min_enb, float(k))
        constraints_relaxed = bool(
            eff_w_min < cfg.w_min - 1e-12
            or eff_w_max > cfg.w_max + 1e-12
            or eff_min_enb < cfg.min_enb - 1e-12
        )

        aim_healthy = project_simplex_bounded(
            raw_healthy,
            w_min=eff_w_min,
            w_max=eff_w_max,
            min_enb=eff_min_enb,
            prior_weights=inv_vol_prior if cfg.use_equal_risk_prior else None,
        )
        aim_w: Dict[str, float] = {s: 0.0 for s in self.sleeve_names}
        for idx, s in enumerate(healthy):
            aim_w[s] = aim_healthy[idx]

        # 6. Anti-Whipsaw L1 Turnover Budget Enforcement (preserving Quarantine, Simplex, Bounds & ENB!)
        quarantine_freed = math.fsum(prev_w[s] for s in quarantine_reasons)
        prev_healthy_vec = [prev_w[s] for s in healthy]
        prev_healthy_sum = math.fsum(prev_healthy_vec)
        prev_healthy_feasible = (
            quarantine_freed <= 1e-12
            and abs(prev_healthy_sum - 1.0) <= 1e-10
            and all(eff_w_min - 1e-12 <= v <= eff_w_max + 1e-12 for v in prev_healthy_vec)
            and compute_weight_enb(prev_healthy_vec) >= eff_min_enb - 1e-10
        )

        quarantine_override = False
        if prev_healthy_feasible:
            # Convex interpolation between prev_w and aim_w preserves EVERY constraint simultaneously!
            l1_aim = math.fsum(abs(aim_w[s] - prev_w[s]) for s in self.sleeve_names)
            if l1_aim <= cfg.min_rebalance_l1 + 1e-12:
                # Inside L1 anti-whipsaw deadband: hold existing feasible weights (zero churn!)
                next_w = dict(prev_w)
            elif l1_aim <= cfg.max_rebalance_l1 + 1e-12:
                next_w = dict(aim_w)
            else:
                theta = cfg.max_rebalance_l1 / l1_aim if l1_aim > _EPS else 1.0
                theta = min(1.0, max(0.0, theta))
                next_w = {
                    s: (1.0 - theta) * prev_w[s] + theta * aim_w[s]
                    for s in self.sleeve_names
                }
        else:
            # Quarantine exit or recovery: drop quarantined sleeves to 0.0 IMMEDIATELY (GROUND_TRUTH.md §4),
            # project prior healthy weights onto surviving feasible set, then apply remaining L1 budget!
            base_healthy = project_simplex_bounded(
                prev_healthy_vec if prev_healthy_sum > _EPS else [1.0 / k] * k,
                w_min=eff_w_min,
                w_max=eff_w_max,
                min_enb=eff_min_enb,
                prior_weights=inv_vol_prior if cfg.use_equal_risk_prior else None,
            )
            base_w: Dict[str, float] = {s: 0.0 for s in self.sleeve_names}
            for idx, s in enumerate(healthy):
                base_w[s] = base_healthy[idx]

            mandatory_l1 = math.fsum(abs(base_w[s] - prev_w[s]) for s in self.sleeve_names)
            if mandatory_l1 >= cfg.max_rebalance_l1 - 1e-12:
                next_w = base_w
                quarantine_override = mandatory_l1 > cfg.max_rebalance_l1 + 1e-12
            else:
                # Cap extra discretionary shift so total L1 stays <= max_rebalance_l1
                # Use exact binary search on convex blend (1-t)*base_w + t*aim_w
                full_l1 = math.fsum(abs(aim_w[s] - prev_w[s]) for s in self.sleeve_names)
                if full_l1 <= cfg.max_rebalance_l1 + 1e-12:
                    next_w = dict(aim_w)
                else:
                    lo_t, hi_t = 0.0, 1.0
                    for _ in range(50):
                        mid_t = 0.5 * (lo_t + hi_t)
                        cand_l1 = math.fsum(
                            abs(((1.0 - mid_t) * base_w[s] + mid_t * aim_w[s]) - prev_w[s])
                            for s in self.sleeve_names
                        )
                        if cand_l1 <= cfg.max_rebalance_l1:
                            lo_t = mid_t
                        else:
                            hi_t = mid_t
                    next_w = {
                        s: (1.0 - lo_t) * base_w[s] + lo_t * aim_w[s]
                        for s in self.sleeve_names
                    }

        # Clean numerical dust while preserving exact 0.0 on quarantined sleeves
        for s in self.sleeve_names:
            if s in quarantine_reasons or abs(next_w[s]) < 1e-15:
                next_w[s] = 0.0

        # Compute realized L1 turnover and ENB
        turn_l1 = math.fsum(abs(next_w[s] - prev_w[s]) for s in self.sleeve_names)
        enb_val = compute_weight_enb([next_w[s] for s in healthy])

        # Commit causal state for next bar
        self._last_sleeve_turn = {s: abs(next_w[s] - prev_w[s]) for s in self.sleeve_names}
        self._weights = dict(next_w)

        # Regret vs best fixed sleeve in hindsight
        best_sid = max(self.sleeve_names, key=lambda s: (self._sleeve_equity[s], s))
        best_cum = self._sleeve_equity[best_sid] - 1.0
        router_cum = self._router_equity - 1.0
        emp_ret_regret = best_cum - router_cum
        best_u = max(self._cum_sleeve_util.values())
        emp_u_regret = best_u - self._cum_router_util
        tot_b, avg_b = self._theoretical_regret_bounds(step_idx)

        return BanditStepResult(
            step_index=step_idx,
            regime_label=reg_str,
            weights=dict(next_w),
            aim_weights=dict(aim_w),
            prev_weights=dict(prev_w),
            utilities=dict(utilities),
            regime_likelihoods=dict(reg_like),
            enb=enb_val,
            turnover_l1=turn_l1,
            quarantined_sleeves=tuple(s for s in self.sleeve_names if s in quarantine_reasons),
            quarantine_reasons=dict(quarantine_reasons),
            healthy_count=k,
            halted=False,
            halt_reason=None,
            quarantine_turnover_override=quarantine_override,
            effective_constraints_relaxed=constraints_relaxed,
            realized_router_return=realized_ret,
            best_fixed_sleeve=best_sid,
            best_fixed_sleeve_cum_return=best_cum,
            router_cum_return=router_cum,
            empirical_return_regret=emp_ret_regret,
            empirical_utility_regret=emp_u_regret,
            theoretical_regret_bound=tot_b,
            theoretical_avg_regret_bound=avg_b,
        )


# ---------------------------------------------------------------------------
# Pure-Stdlib Statistical Validation Primitives (Stats, PSR/DSR, CSCV PBO)
# ---------------------------------------------------------------------------
def compute_psr_dsr(
    returns: Sequence[float],
    *,
    n_trials: int = FIRM_REGISTRY_TRIALS,
    firm_sr_sd: float = FIRM_SR_SD,
    periods_per_year: float = DAYS_PER_YEAR,
) -> Dict[str, float]:
    """Compute Bailey & Lopez de Prado (2012, 2014) PSR and Deflated Sharpe Ratio (DSR)."""
    n = len(returns)
    if n < 4:
        return {
            "psr": 0.5,
            "dsr": 0.0,
            "expected_max_sharpe_ann": 0.0,
            "n_trials": float(n_trials),
            "firm_sr_sd": float(firm_sr_sd),
        }

    mu = math.fsum(returns) / n
    var = math.fsum((r - mu) ** 2 for r in returns) / (n - 1)
    sd = math.sqrt(max(var, 0.0))

    t_eff = max(int(n_trials), 1)
    if t_eff <= 1 or firm_sr_sd <= 0.0:
        sr_star_ann = 0.0
    else:
        p1 = min(1.0 - 1e-15, max(1e-15, 1.0 - 1.0 / t_eff))
        p2 = min(1.0 - 1e-15, max(1e-15, 1.0 - 1.0 / (t_eff * math.e)))
        z1 = _STD_NORM.inv_cdf(p1)
        z2 = _STD_NORM.inv_cdf(p2)
        sr_star_ann = firm_sr_sd * ((1.0 - EULER_GAMMA) * z1 + EULER_GAMMA * z2)

    sr_star_bar = sr_star_ann / math.sqrt(periods_per_year)
    if sd <= 1e-12:
        return {
            "psr": 0.5,
            "dsr": 0.0,
            "expected_max_sharpe_ann": _clean_float(sr_star_ann, 6),
            "n_trials": float(t_eff),
            "firm_sr_sd": float(firm_sr_sd),
        }

    sr_bar = mu / sd
    m2 = math.fsum((r - mu) ** 2 for r in returns) / n
    m3 = math.fsum((r - mu) ** 3 for r in returns) / n
    m4 = math.fsum((r - mu) ** 4 for r in returns) / n
    skew = m3 / (m2 ** 1.5) if m2 > 1e-24 else 0.0
    kurt = m4 / (m2 ** 2) if m2 > 1e-24 else 3.0

    denom_sq = max(1e-9, 1.0 - skew * sr_bar + ((kurt - 1.0) / 4.0) * (sr_bar * sr_bar))
    sr_se = math.sqrt(denom_sq / max(n - 1, 1))
    psr = _STD_NORM.cdf(sr_bar / sr_se)
    dsr = _STD_NORM.cdf((sr_bar - sr_star_bar) / sr_se)

    return {
        "psr": _clean_float(psr, 6),
        "dsr": _clean_float(dsr, 6),
        "expected_max_sharpe_ann": _clean_float(sr_star_ann, 6),
        "n_trials": float(t_eff),
        "firm_sr_sd": _clean_float(firm_sr_sd, 4),
    }


def compute_portfolio_stats(
    returns: Sequence[float],
    *,
    starting_capital_usd: float = DEFAULT_STARTING_CAPITAL_USD,
    periods_per_year: float = DAYS_PER_YEAR,
    n_trials: int = FIRM_REGISTRY_TRIALS,
    firm_sr_sd: float = FIRM_SR_SD,
) -> Dict[str, Any]:
    """Compute honest institutional return, risk, USD equity, PSR, and DSR metrics."""
    n = len(returns)
    cap0 = float(starting_capital_usd)
    if n < 2:
        return {
            "n_bars": int(n),
            "starting_capital_usd": float(_quantize_usd(cap0)),
            "ending_capital_usd": float(_quantize_usd(cap0)),
            "net_pnl_usd": 0.0,
            "cumulative_return": 0.0,
            "cagr": 0.0,
            "annualized_return": 0.0,
            "annualized_vol": 0.0,
            "sharpe": 0.0,
            "sortino": 0.0,
            "max_drawdown": 0.0,
            "calmar": 0.0,
            "psr": 0.5,
            "dsr": 0.0,
            "expected_max_sharpe_ann": 0.0,
            "high_sharpe_skepticism_flag": False,
        }

    mu = math.fsum(returns) / n
    var = math.fsum((r - mu) ** 2 for r in returns) / (n - 1)
    sd = math.sqrt(max(var, 0.0))
    down_sd = math.sqrt(math.fsum(min(0.0, r) ** 2 for r in returns) / n)

    eq = 1.0
    peak = 1.0
    max_dd = 0.0
    for r in returns:
        eq *= max(1e-9, 1.0 + r)
        if eq > peak:
            peak = eq
        dd = (peak - eq) / peak if peak > _EPS else 0.0
        if dd > max_dd:
            max_dd = dd

    cum_ret = eq - 1.0
    years = n / float(periods_per_year)
    cagr = (eq ** (1.0 / years)) - 1.0 if eq > 0.0 and years > 0.0 else -1.0
    ann_ret = mu * periods_per_year
    ann_vol = sd * math.sqrt(periods_per_year)
    sharpe = (mu / sd) * math.sqrt(periods_per_year) if sd > 1e-12 else 0.0
    sortino = (mu / down_sd) * math.sqrt(periods_per_year) if down_sd > 1e-12 else 0.0
    calmar = cagr / max(max_dd, 1e-6) if max_dd > 1e-6 else 0.0

    psr_dsr = compute_psr_dsr(
        returns,
        n_trials=n_trials,
        firm_sr_sd=firm_sr_sd,
        periods_per_year=periods_per_year,
    )
    end_usd = _quantize_usd(cap0 * eq)
    start_usd = _quantize_usd(cap0)
    pnl_usd = (end_usd - start_usd).quantize(_DEC_CENT, rounding=ROUND_HALF_UP)

    return {
        "n_bars": int(n),
        "starting_capital_usd": float(start_usd),
        "ending_capital_usd": float(end_usd),
        "net_pnl_usd": float(pnl_usd),
        "cumulative_return": _clean_float(cum_ret, 6),
        "cagr": _clean_float(cagr, 6),
        "annualized_return": _clean_float(ann_ret, 6),
        "annualized_vol": _clean_float(ann_vol, 6),
        "sharpe": _clean_float(sharpe, 4),
        "sortino": _clean_float(sortino, 4),
        "max_drawdown": _clean_float(max_dd, 6),
        "calmar": _clean_float(calmar, 4),
        "psr": psr_dsr["psr"],
        "dsr": psr_dsr["dsr"],
        "expected_max_sharpe_ann": psr_dsr["expected_max_sharpe_ann"],
        "high_sharpe_skepticism_flag": bool(sharpe >= 3.0),
    }


def compute_cscv_pbo(
    candidate_returns: Mapping[str, Sequence[float]],
    *,
    n_blocks: int = 8,
    periods_per_year: float = DAYS_PER_YEAR,
) -> Dict[str, Any]:
    """Compute Probability of Backtest Overfitting (PBO) via CSCV (Bailey et al. 2014)."""
    if n_blocks < 4 or n_blocks % 2 != 0:
        raise ValueError("n_blocks must be an even integer >= 4")
    names = sorted(candidate_returns.keys())
    m = len(names)
    if m < 2:
        raise ValueError("need at least 2 candidate return series for CSCV PBO")

    t_len = len(candidate_returns[names[0]])
    for name in names:
        if len(candidate_returns[name]) != t_len:
            raise ValueError("all candidate return series must have identical length")
    block_len = t_len // n_blocks
    if block_len < 4:
        raise ValueError("return series too short for requested n_blocks")

    usable = block_len * n_blocks
    blocks: List[List[List[float]]] = []
    for name in names:
        seq = [float(x) for x in candidate_returns[name][:usable]]
        blocks.append([seq[b * block_len : (b + 1) * block_len] for b in range(n_blocks)])

    def _sr(vals: Sequence[float]) -> float:
        k = len(vals)
        if k < 2:
            return 0.0
        mu = math.fsum(vals) / k
        var = math.fsum((x - mu) ** 2 for x in vals) / (k - 1)
        sd = math.sqrt(max(var, 0.0))
        return (mu / sd) * math.sqrt(periods_per_year) if sd > 1e-12 else 0.0

    half = n_blocks // 2
    all_idx = set(range(n_blocks))
    logits: List[float] = []
    underperform = 0

    for train_combo in itertools.combinations(range(n_blocks), half):
        test_combo = sorted(all_idx - set(train_combo))
        is_sr: List[float] = []
        oos_sr: List[float] = []
        for ci in range(m):
            tr_vals = [x for b in train_combo for x in blocks[ci][b]]
            te_vals = [x for b in test_combo for x in blocks[ci][b]]
            is_sr.append(_sr(tr_vals))
            oos_sr.append(_sr(te_vals))

        best_is = max(range(m), key=lambda i: (is_sr[i], -i))
        best_oos = oos_sr[best_is]
        rank = 1 + sum(1 for v in oos_sr if v < best_oos)
        omega = min(max(rank / float(m + 1), 1e-6), 1.0 - 1e-6)
        logit = math.log(omega / (1.0 - omega))
        logits.append(logit)
        if logit <= 0.0:
            underperform += 1

    n_splits = len(logits)
    sorted_logits = sorted(logits)
    med_logit = sorted_logits[n_splits // 2] if n_splits else 0.0
    pbo = underperform / float(max(n_splits, 1))

    return {
        "pbo": _clean_float(pbo, 4),
        "median_logit": _clean_float(med_logit, 4),
        "n_blocks": int(n_blocks),
        "n_cscv_splits": int(n_splits),
        "candidate_count": int(m),
    }


# ---------------------------------------------------------------------------
# Deterministic Multi-Regime Synthetic Panel (8 Canonical Founder Sleeves)
# ---------------------------------------------------------------------------
def build_synthetic_regime_panel(
    n_days: int = 540,
    *,
    seed: int = 20261122,
    sleeves: Sequence[BanditSleeveSpec] = DEFAULT_BANDIT_SLEEVES,
) -> Dict[str, Any]:
    """Generate a realistic, non-stationary multi-regime 8-sleeve daily return panel.

    Regimes persist for realistic 20-65 day blocks (reflecting actual crypto
    carry cycles, directional trends, volatility flushes, and contagion shocks)
    while daily observations contain realistic noise so 1-day chasing fails.
    """
    if n_days < 40:
        raise ValueError("n_days must be >= 40")

    rng = random.Random(seed)
    sleeve_ids = tuple(sp.sleeve_id for sp in sleeves)

    # Construct deterministic multi-regime schedule cycling across all 4 regimes
    regime_cycle: Tuple[Tuple[str, int], ...] = (
        (REGIME_CALM_CARRY, 55),
        (REGIME_TRENDING_MOMENTUM, 50),
        (REGIME_HIGH_VOL_STRESS, 35),
        (REGIME_CALM_CARRY, 55),
        (REGIME_CRISIS_CONTAGION, 25),
        (REGIME_TRENDING_MOMENTUM, 50),
        (REGIME_HIGH_VOL_STRESS, 35),
        (REGIME_CALM_CARRY, 55),
        (REGIME_TRENDING_MOMENTUM, 45),
        (REGIME_CRISIS_CONTAGION, 25),
        (REGIME_CALM_CARRY, 55),
        (REGIME_HIGH_VOL_STRESS, 55),
    )
    regime_labels: List[str] = []
    idx_c = 0
    while len(regime_labels) < n_days:
        reg, dur = regime_cycle[idx_c % len(regime_cycle)]
        regime_labels.extend([reg] * dur)
        idx_c += 1
    regime_labels = regime_labels[:n_days]

    # Regime-conditional daily drift (mu) and daily volatility (sd) per canonical sleeve.
    # Calibrated honestly to APEX sleeve realism: in-regime sleeves earn positive edge while
    # out-of-regime sleeves bleed moderately, giving realistic standalone Sharpes (~0.3 - 1.2)
    # and honest portfolio net Sharpe strictly below the 3.0 high-Sharpe skepticism bar.
    regime_profile: Dict[str, Dict[str, Tuple[float, float]]] = {
        REGIME_CALM_CARRY: {
            "bayes_band": (-0.00030, 0.0088),
            "core_turbo_30": (0.00120, 0.0080),
            "oracle_mark_arb": (0.00080, 0.0060),
            "maker_rebate": (0.00095, 0.0058),
            "weekend_fade": (0.00065, 0.0072),
            "unlock_beta_neutral": (0.00028, 0.0074),
            "vol_convexity_hedge": (-0.00048, 0.0070),
            "cascade_rebound": (-0.00022, 0.0068),
        },
        REGIME_TRENDING_MOMENTUM: {
            "bayes_band": (0.00148, 0.0102),
            "core_turbo_30": (0.00088, 0.0086),
            "oracle_mark_arb": (0.00045, 0.0066),
            "maker_rebate": (-0.00048, 0.0074),
            "weekend_fade": (-0.00040, 0.0082),
            "unlock_beta_neutral": (0.00105, 0.0078),
            "vol_convexity_hedge": (0.00008, 0.0080),
            "cascade_rebound": (0.00008, 0.0076),
        },
        REGIME_HIGH_VOL_STRESS: {
            "bayes_band": (0.00082, 0.0110),
            "core_turbo_30": (-0.00098, 0.0124),
            "oracle_mark_arb": (0.00125, 0.0080),
            "maker_rebate": (-0.00072, 0.0098),
            "weekend_fade": (0.00016, 0.0088),
            "unlock_beta_neutral": (0.00065, 0.0084),
            "vol_convexity_hedge": (0.00138, 0.0098),
            "cascade_rebound": (0.00116, 0.0094),
        },
        REGIME_CRISIS_CONTAGION: {
            "bayes_band": (0.00095, 0.0122),
            "core_turbo_30": (-0.00205, 0.0148),
            "oracle_mark_arb": (0.00092, 0.0094),
            "maker_rebate": (-0.00150, 0.0120),
            "weekend_fade": (-0.00085, 0.0108),
            "unlock_beta_neutral": (0.00074, 0.0090),
            "vol_convexity_hedge": (0.00205, 0.0112),
            "cascade_rebound": (0.00062, 0.0102),
        },
    }

    sleeve_returns: Dict[str, List[float]] = {sid: [] for sid in sleeve_ids}
    base_ts_ms = 1_735_689_600_000  # 2025-01-01T00:00:00Z
    day_ms = 86_400_000
    bar_ts_ms_list: List[int] = []

    for t in range(n_days):
        reg = regime_labels[t]
        bar_ts_ms_list.append(base_ts_ms + t * day_ms)
        # Shared crypto market factor induces realistic mild cross-sleeve correlation
        mkt_shock = rng.gauss(0.0, 0.006 if reg == REGIME_CALM_CARRY else 0.012)
        for sp in sleeves:
            mu, sd = regime_profile[reg].get(sp.sleeve_id, (0.0002, 0.0085))
            r_val = mu + sp.crisis_beta * mkt_shock + rng.gauss(0.0, sd)
            r_val = max(-0.25, min(0.25, r_val))
            sleeve_returns[sp.sleeve_id].append(round(r_val, 8))

    return {
        "n_days": n_days,
        "seed": seed,
        "sleeve_ids": sleeve_ids,
        "regime_labels": regime_labels,
        "sleeve_returns": sleeve_returns,
        "bar_ts_ms": bar_ts_ms_list,
    }


# ---------------------------------------------------------------------------
# Causal Vol-Targeted Simulation: OnlineBanditMetaRouter vs Static Equal-Weight
# ---------------------------------------------------------------------------
def _apply_causal_vol_target(
    base_gross_returns: Sequence[float],
    base_turnovers: Sequence[float],
    base_cost_drags: Sequence[float],
    *,
    target_vol_ann: float,
    max_leverage: float,
    min_leverage: float = 0.25,
    ewma_decay: float = 0.94,
    annual_borrow_rate: float = 0.012,
    periods_per_year: float = DAYS_PER_YEAR,
) -> Dict[str, Any]:
    """Apply strictly causal volatility targeting with realistic leverage financing drag.

    At bar `t`, leverage `L_t` is determined strictly from realized trailing
    variance up to bar `t - 1` (zero lookahead!). Both gross returns AND
    rebalancing transaction costs scale with `L_t`, and excess leverage
    `max(0, L_t - 1)` pays daily financing drag `annual_borrow_rate / 365`.
    """
    n = len(base_gross_returns)
    if n == 0:
        return {"gross_returns": [], "net_returns": [], "leverages": [], "cost_drags": []}

    daily_target_vol = target_vol_ann / math.sqrt(periods_per_year)
    # Warm-start prior variance (~8% annualized unlevered diversified portfolio vol)
    ewma_var = (0.08 / math.sqrt(periods_per_year)) ** 2
    daily_borrow = annual_borrow_rate / float(periods_per_year)

    lev_hist: List[float] = []
    gross_hist: List[float] = []
    net_hist: List[float] = []
    cost_hist: List[float] = []

    for t in range(n):
        # Strictly causal leverage from variance observed through t - 1
        est_daily_vol = math.sqrt(max(ewma_var, 1e-10))
        lev = min(max_leverage, max(min_leverage, daily_target_vol / est_daily_vol))

        bg = float(base_gross_returns[t])
        bc = float(base_cost_drags[t])
        fin_drag = max(0.0, lev - 1.0) * daily_borrow

        g_t = lev * bg
        c_t = lev * bc + fin_drag
        n_t = max(-0.95, g_t - c_t)

        lev_hist.append(_clean_float(lev, 6))
        gross_hist.append(_clean_float(g_t, 8))
        net_hist.append(_clean_float(n_t, 8))
        cost_hist.append(_clean_float(c_t, 8))

        # Update causal EWMA variance AFTER realizing bar t
        if t > 0:
            ewma_var = ewma_decay * ewma_var + (1.0 - ewma_decay) * (bg * bg)

    return {
        "gross_returns": gross_hist,
        "net_returns": net_hist,
        "leverages": lev_hist,
        "cost_drags": cost_hist,
        "avg_leverage": _clean_float(math.fsum(lev_hist) / max(n, 1), 4),
        "annual_cost_drag": _clean_float((math.fsum(cost_hist) / max(n, 1)) * periods_per_year, 6),
    }


def _vol_tier_max_leverage(target_vol_ann: float) -> float:
    """Realistic margin/leverage ceiling by mandate vol target (GROUND_TRUTH.md §4)."""
    if target_vol_ann <= 0.15:
        return 2.0   # 10% LP institutional mandate (mainnet 2.0x cap)
    if target_vol_ann <= 0.40:
        return 4.5   # 35% prop book mandate
    return 6.0       # 50% prop aggressive mandate (stack_max 6.0x cap)


def simulate_bandit_vs_static_equal_weight(
    sleeve_returns: Mapping[str, Sequence[float]],
    regime_labels: Sequence[str],
    *,
    sleeve_vols: Optional[Mapping[str, Sequence[float]]] = None,
    sleeve_drawdowns: Optional[Mapping[str, Sequence[float]]] = None,
    sleeve_health: Optional[Sequence[Mapping[str, Any]]] = None,
    bar_ts_ms: Optional[Sequence[Optional[int]]] = None,
    arrival_ts_ms: Optional[Sequence[Optional[int]]] = None,
    decision_ts_ms: Optional[Sequence[Optional[int]]] = None,
    sleeves: Sequence[BanditSleeveSpec] = DEFAULT_BANDIT_SLEEVES,
    config: Optional[BanditRouterConfig] = None,
    starting_capital_usd: float = DEFAULT_STARTING_CAPITAL_USD,
    vol_targets: Sequence[float] = DEFAULT_VOL_TARGETS,
    cost_mult: float = 1.0,
    live: bool = False,
) -> Dict[str, Any]:
    """Apples-to-apples strictly causal simulation: OnlineBanditMetaRouter vs Static Equal-Weight.

    Evaluates both unlevered (1x) and vol-targeted (`10% LP`, `35% Prop`, `50% Prop`)
    books starting from `starting_capital_usd` (`$200,000` default) under identical
    execution friction (half-spread + venue fee + slippage scaled by `cost_mult`).
    """
    enforce_paper_shadow_only(live=live)
    cfg = config or BanditRouterConfig()
    if not _is_finite_number(cost_mult) or float(cost_mult) <= 0.0:
        raise ValueError(f"cost_mult must be finite > 0, got {cost_mult!r}")
    if not _is_finite_number(starting_capital_usd) or float(starting_capital_usd) <= 0.0:
        raise ValueError(f"starting_capital_usd must be finite > 0, got {starting_capital_usd!r}")

    c_mult = float(cost_mult)
    cap0 = float(starting_capital_usd)

    # Match sleeves to provided sleeve_returns keys
    spec_map = {sp.sleeve_id: sp for sp in sleeves}
    if all(sp.sleeve_id in sleeve_returns for sp in sleeves):
        active_specs = tuple(sleeves)
    else:
        # Allow custom sleeve sets in unit tests
        active_specs = tuple(
            spec_map.get(
                sid,
                BanditSleeveSpec(
                    sleeve_id=sid,
                    display_name=sid,
                    family="custom",
                    taker_fee_bp=4.5,
                    maker_fee_bp=1.5,
                    maker_fraction=0.20,
                    half_spread_bp=1.5,
                    slippage_bp=2.0,
                    regime_likelihoods={reg: 1.0 for reg in SUPPORTED_REGIMES},
                    crisis_beta=0.05,
                    basis_sensitivity=0.20,
                    venue_concentration=0.35,
                    depeg_sensitivity=0.20,
                    adl_sensitivity=0.20,
                    vol_convexity_payoff=0.02,
                    rebound_payoff=0.02,
                ),
            )
            for sid in sorted(sleeve_returns.keys())
        )

    sleeve_ids = tuple(sp.sleeve_id for sp in active_specs)
    n_sleeves = len(sleeve_ids)
    t_len = len(regime_labels)
    if t_len < 2:
        raise ValueError("regime_labels must contain at least 2 bars")
    for sid in sleeve_ids:
        if len(sleeve_returns[sid]) != t_len:
            raise ValueError(f"sleeve {sid!r} length {len(sleeve_returns[sid])} != {t_len}")

    base_sim_ts = 1_735_689_600_000
    day_ms = 86_400_000
    if bar_ts_ms is not None and len(bar_ts_ms) != t_len:
        raise ValueError(f"bar_ts_ms length {len(bar_ts_ms)} != {t_len}")
    if arrival_ts_ms is not None and len(arrival_ts_ms) != t_len:
        raise ValueError(f"arrival_ts_ms length {len(arrival_ts_ms)} != {t_len}")
    if decision_ts_ms is not None and len(decision_ts_ms) != t_len:
        raise ValueError(f"decision_ts_ms length {len(decision_ts_ms)} != {t_len}")

    bar_ts_seq: List[Optional[int]] = (
        list(bar_ts_ms)
        if bar_ts_ms is not None
        else [base_sim_ts + t * day_ms for t in range(t_len)]
    )
    arr_ts_seq: List[Optional[int]] = (
        list(arrival_ts_ms)
        if arrival_ts_ms is not None
        else [(ts + 500 if isinstance(ts, int) and not isinstance(ts, bool) else None) for ts in bar_ts_seq]
    )
    dec_ts_seq: List[Optional[int]] = (
        list(decision_ts_ms)
        if decision_ts_ms is not None
        else list(arr_ts_seq)
    )

    oneway_cost_frac = {sp.sleeve_id: (sp.oneway_cost_bp * 1e-4) * c_mult for sp in active_specs}
    regime_priors = build_default_regime_priors(active_specs)
    router = OnlineBanditMetaRouter(
        sleeve_names=sleeve_ids,
        config=cfg,
        regime_priors=regime_priors,
    )

    # Causal internal vol & rolling-window drawdown trackers (used when explicit series are not supplied)
    ewma_var = {sid: 0.0085 * 0.0085 for sid in sleeve_ids}
    sleeve_eq = {sid: 1.0 for sid in sleeve_ids}
    sleeve_eq_hist: Dict[str, List[float]] = {sid: [1.0] for sid in sleeve_ids}
    dd_window_bars = 90
    ewma_decay = 0.90

    static_target = {sid: 1.0 / n_sleeves for sid in sleeve_ids}
    prev_bandit_w = dict(router.current_weights)
    prev_static_w = dict(static_target)

    bandit_gross: List[float] = []
    bandit_net: List[float] = []
    bandit_turns: List[float] = []
    bandit_costs: List[float] = []
    bandit_weights_hist: List[Dict[str, float]] = []
    bandit_enbs: List[float] = []
    bandit_quarantine_counts: List[int] = []
    bandit_healthy_counts: List[int] = []

    static_gross: List[float] = []
    static_net: List[float] = []
    static_turns: List[float] = []
    static_costs: List[float] = []

    last_step: Optional[BanditStepResult] = None

    for t in range(t_len):
        ret_t = {sid: sleeve_returns[sid][t] for sid in sleeve_ids}
        b_ts_t = bar_ts_seq[t]
        a_ts_t = arr_ts_seq[t]
        d_ts_t = dec_ts_seq[t]

        # 0. Validate causal bar clock BEFORE booking bar returns or mutating vol/DD state!
        clock_err = router._validate_step_clock(
            bar_ts_ms=b_ts_t,
            arrival_ts_ms=a_ts_t,
            decision_ts_ms=d_ts_t,
            bar_duration_ms=0,
        )
        if clock_err is not None:
            health_t = sleeve_health[t] if sleeve_health is not None else None
            vols_placeholder = {sid: math.sqrt(max(ewma_var[sid], cfg.vol_floor * cfg.vol_floor)) for sid in sleeve_ids}
            dds_placeholder = {sid: 0.0 for sid in sleeve_ids}
            step_res = router.step(
                sleeve_returns=ret_t,
                sleeve_vols=vols_placeholder,
                sleeve_drawdowns=dds_placeholder,
                regime_label=regime_labels[t],
                sleeve_health=health_t,
                bar_ts_ms=b_ts_t,
                arrival_ts_ms=a_ts_t,
                decision_ts_ms=d_ts_t,
            )
            last_step = step_res
            next_bandit_w = step_res.weights
            bandit_gross.append(0.0)
            bandit_net.append(0.0)
            bandit_turns.append(0.0)
            bandit_costs.append(0.0)
            bandit_weights_hist.append({sid: 0.0 for sid in sleeve_ids})
            bandit_enbs.append(0.0)
            bandit_quarantine_counts.append(len(step_res.quarantined_sleeves))
            bandit_healthy_counts.append(0)
            static_gross.append(0.0)
            static_net.append(0.0)
            static_turns.append(0.0)
            static_costs.append(0.0)
            prev_bandit_w = next_bandit_w
            continue

        # 1. Realize bar t gross return on weights held from t-1 (bar 0 = initial entry, gross = 0)
        if t == 0:
            b_gross = 0.0
            s_gross = 0.0
            b_drifted = dict(prev_bandit_w)
            s_drifted = dict(prev_static_w)
        else:
            b_gross = math.fsum(
                prev_bandit_w[sid] * float(ret_t[sid])
                for sid in sleeve_ids
                if _is_finite_number(ret_t[sid])
            )
            s_gross = math.fsum(
                prev_static_w[sid] * float(ret_t[sid])
                for sid in sleeve_ids
                if _is_finite_number(ret_t[sid])
            )
            # Drift weights strictly causally using bar t realized returns
            b_denom = max(1e-9, 1.0 + b_gross)
            s_denom = max(1e-9, 1.0 + s_gross)
            b_drifted = {
                sid: prev_bandit_w[sid] * (1.0 + (float(ret_t[sid]) if _is_finite_number(ret_t[sid]) else 0.0)) / b_denom
                for sid in sleeve_ids
            }
            s_drifted = {
                sid: prev_static_w[sid] * (1.0 + (float(ret_t[sid]) if _is_finite_number(ret_t[sid]) else 0.0)) / s_denom
                for sid in sleeve_ids
            }

        # 2. Update strictly causal trailing vol & rolling-window drawdown telemetry up to bar t
        vols_t: Dict[str, float] = {}
        dds_t: Dict[str, float] = {}
        for sid in sleeve_ids:
            r_raw = ret_t[sid]
            if _is_finite_number(r_raw) and float(r_raw) > -1.0:
                rf = float(r_raw)
                ewma_var[sid] = ewma_decay * ewma_var[sid] + (1.0 - ewma_decay) * (rf * rf)
                sleeve_eq[sid] *= max(1e-9, 1.0 + rf)
                sleeve_eq_hist[sid].append(sleeve_eq[sid])
                win_eq = sleeve_eq_hist[sid][-dd_window_bars:]
                rolling_pk = max(win_eq)
                dd_val = (sleeve_eq[sid] - rolling_pk) / max(rolling_pk, 1e-12)
            else:
                dd_val = float("nan")

            if sleeve_vols is not None and sid in sleeve_vols:
                vols_t[sid] = sleeve_vols[sid][t]
            else:
                vols_t[sid] = math.sqrt(max(ewma_var[sid], cfg.vol_floor * cfg.vol_floor))

            if sleeve_drawdowns is not None and sid in sleeve_drawdowns:
                dds_t[sid] = sleeve_drawdowns[sid][t]
            else:
                dds_t[sid] = dd_val if cfg.drawdown_convention == "signed" else (-dd_val if math.isfinite(dd_val) else float("nan"))

        health_t = sleeve_health[t] if sleeve_health is not None else None

        # 3. Causal OnlineBanditMetaRouter step -> next-bar weights
        step_res = router.step(
            sleeve_returns=ret_t,
            sleeve_vols=vols_t,
            sleeve_drawdowns=dds_t,
            regime_label=regime_labels[t],
            sleeve_health=health_t,
            bar_ts_ms=b_ts_t,
            arrival_ts_ms=a_ts_t,
            decision_ts_ms=d_ts_t,
        )
        last_step = step_res
        next_bandit_w = step_res.weights

        # 4. Execution cost on turnover (initial entry at t=0 pays full entry cost for both!)
        if t == 0:
            b_turn = math.fsum(abs(next_bandit_w[sid]) for sid in sleeve_ids)
            b_cost = math.fsum(abs(next_bandit_w[sid]) * oneway_cost_frac[sid] for sid in sleeve_ids)
            s_turn = math.fsum(abs(static_target[sid]) for sid in sleeve_ids)
            s_cost = math.fsum(abs(static_target[sid]) * oneway_cost_frac[sid] for sid in sleeve_ids)
        else:
            b_turn = math.fsum(abs(next_bandit_w[sid] - b_drifted[sid]) for sid in sleeve_ids)
            b_cost = math.fsum(abs(next_bandit_w[sid] - b_drifted[sid]) * oneway_cost_frac[sid] for sid in sleeve_ids)
            s_turn = math.fsum(abs(static_target[sid] - s_drifted[sid]) for sid in sleeve_ids)
            s_cost = math.fsum(abs(static_target[sid] - s_drifted[sid]) * oneway_cost_frac[sid] for sid in sleeve_ids)

        bandit_gross.append(_clean_float(b_gross, 8))
        bandit_net.append(_clean_float(b_gross - b_cost, 8))
        bandit_turns.append(_clean_float(b_turn, 8))
        bandit_costs.append(_clean_float(b_cost, 8))
        bandit_weights_hist.append({sid: _clean_float(next_bandit_w[sid], 8) for sid in sleeve_ids})
        bandit_enbs.append(_clean_float(step_res.enb, 6))
        bandit_quarantine_counts.append(len(step_res.quarantined_sleeves))
        bandit_healthy_counts.append(step_res.healthy_count)

        static_gross.append(_clean_float(s_gross, 8))
        static_net.append(_clean_float(s_gross - s_cost, 8))
        static_turns.append(_clean_float(s_turn, 8))
        static_costs.append(_clean_float(s_cost, 8))

        prev_bandit_w = next_bandit_w
        prev_static_w = dict(static_target)

    # Unlevered (1x) stats
    bandit_1x_net = compute_portfolio_stats(bandit_net, starting_capital_usd=cap0)
    bandit_1x_gross = compute_portfolio_stats(bandit_gross, starting_capital_usd=cap0)
    static_1x_net = compute_portfolio_stats(static_net, starting_capital_usd=cap0)
    static_1x_gross = compute_portfolio_stats(static_gross, starting_capital_usd=cap0)

    # Vol-targeted mandate comparison (10% LP vol, 35% Prop vol, 50% Prop vol) on $200k
    vol_tier_reports: Dict[str, Dict[str, Any]] = {}
    for vt in vol_targets:
        vt_f = _clean_float(vt, 4)
        max_lev = _vol_tier_max_leverage(vt_f)
        tier_label = (
            f"lp_{int(round(vt_f * 100))}pct_vol"
            if vt_f <= 0.15
            else f"prop_{int(round(vt_f * 100))}pct_vol"
        )
        b_vt = _apply_causal_vol_target(
            bandit_gross, bandit_turns, bandit_costs, target_vol_ann=vt_f, max_leverage=max_lev
        )
        s_vt = _apply_causal_vol_target(
            static_gross, static_turns, static_costs, target_vol_ann=vt_f, max_leverage=max_lev
        )
        b_vt_stats = compute_portfolio_stats(b_vt["net_returns"], starting_capital_usd=cap0)
        s_vt_stats = compute_portfolio_stats(s_vt["net_returns"], starting_capital_usd=cap0)

        pnl_uplift = _quantize_usd(b_vt_stats["net_pnl_usd"] - s_vt_stats["net_pnl_usd"])
        vol_tier_reports[tier_label] = {
            "target_vol_ann": vt_f,
            "max_leverage_cap": max_lev,
            "bandit": {
                **b_vt_stats,
                "avg_leverage": b_vt["avg_leverage"],
                "annual_cost_drag": b_vt["annual_cost_drag"],
                "net_returns": b_vt["net_returns"],
            },
            "static_equal_weight": {
                **s_vt_stats,
                "avg_leverage": s_vt["avg_leverage"],
                "annual_cost_drag": s_vt["annual_cost_drag"],
                "net_returns": s_vt["net_returns"],
            },
            "uplift_bandit_minus_static": {
                "sharpe_uplift": _clean_float(b_vt_stats["sharpe"] - s_vt_stats["sharpe"], 4),
                "cagr_uplift": _clean_float(b_vt_stats["cagr"] - s_vt_stats["cagr"], 6),
                "net_pnl_usd_uplift": float(pnl_uplift),
                "max_dd_reduction": _clean_float(s_vt_stats["max_drawdown"] - b_vt_stats["max_drawdown"], 6),
            },
        }

    avg_daily_turn_b = math.fsum(bandit_turns) / max(t_len, 1)
    avg_daily_turn_s = math.fsum(static_turns) / max(t_len, 1)
    active_enbs = [e for e in bandit_enbs if e > 0.0]
    avg_enb = math.fsum(active_enbs) / max(len(active_enbs), 1)
    min_observed_enb = min(active_enbs) if active_enbs else 0.0

    # Regime-averaged weights to verify regime alignment
    regime_avg_weights: Dict[str, Dict[str, float]] = {}
    for reg in sorted(set(regime_labels)):
        idxs = [i for i, r in enumerate(regime_labels) if r == reg]
        if idxs:
            regime_avg_weights[reg] = {
                sid: _clean_float(math.fsum(bandit_weights_hist[i][sid] for i in idxs) / len(idxs), 6)
                for sid in sleeve_ids
            }

    return {
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "candidate_status": CANDIDATE_STATUS,
        "advisory_only": ADVISORY_ONLY,
        "fee_schedule_verified": False,
        "n_bars": t_len,
        "sleeve_ids": list(sleeve_ids),
        "starting_capital_usd": float(_quantize_usd(cap0)),
        "cost_mult": _clean_float(c_mult, 4),
        "config": cfg.to_dict(),
        "bandit_unlevered": {
            "gross_metrics": bandit_1x_gross,
            "net_metrics": bandit_1x_net,
            "avg_daily_turnover": _clean_float(avg_daily_turn_b, 6),
            "annualized_turnover": _clean_float(avg_daily_turn_b * DAYS_PER_YEAR, 4),
            "total_cost_drag": _clean_float(math.fsum(bandit_costs), 6),
            "avg_enb": _clean_float(avg_enb, 4),
            "min_enb": _clean_float(min_observed_enb, 4),
            "quarantine_bar_events": int(sum(bandit_quarantine_counts)),
            "gross_returns": bandit_gross,
            "net_returns": bandit_net,
            "turnovers": bandit_turns,
            "weight_history": bandit_weights_hist,
            "enb_history": bandit_enbs,
            "latest_weights": dict(bandit_weights_hist[-1]),
            "final_regret": {
                "best_fixed_sleeve": last_step.best_fixed_sleeve if last_step else "",
                "best_fixed_sleeve_cum_return": _clean_float(last_step.best_fixed_sleeve_cum_return, 6) if last_step else 0.0,
                "router_cum_return": _clean_float(last_step.router_cum_return, 6) if last_step else 0.0,
                "empirical_return_regret": _clean_float(last_step.empirical_return_regret, 6) if last_step else 0.0,
                "empirical_utility_regret": _clean_float(last_step.empirical_utility_regret, 6) if last_step else 0.0,
                "theoretical_regret_bound": _clean_float(last_step.theoretical_regret_bound, 6) if last_step else 0.0,
                "theoretical_avg_regret_bound": _clean_float(last_step.theoretical_avg_regret_bound, 6) if last_step else 0.0,
            },
        },
        "static_equal_weight_unlevered": {
            "gross_metrics": static_1x_gross,
            "net_metrics": static_1x_net,
            "avg_daily_turnover": _clean_float(avg_daily_turn_s, 6),
            "annualized_turnover": _clean_float(avg_daily_turn_s * DAYS_PER_YEAR, 4),
            "total_cost_drag": _clean_float(math.fsum(static_costs), 6),
            "enb": _clean_float(float(n_sleeves), 4),
            "gross_returns": static_gross,
            "net_returns": static_net,
            "turnovers": static_turns,
        },
        "unlevered_uplift_bandit_minus_static": {
            "sharpe_uplift": _clean_float(bandit_1x_net["sharpe"] - static_1x_net["sharpe"], 4),
            "cagr_uplift": _clean_float(bandit_1x_net["cagr"] - static_1x_net["cagr"], 6),
            "net_pnl_usd_uplift": float(_quantize_usd(bandit_1x_net["net_pnl_usd"] - static_1x_net["net_pnl_usd"])),
            "max_dd_reduction": _clean_float(static_1x_net["max_drawdown"] - bandit_1x_net["max_drawdown"], 6),
        },
        "vol_targeted_comparison": vol_tier_reports,
        "regime_avg_weights": regime_avg_weights,
    }


# ---------------------------------------------------------------------------
# Cost Stress Ladder (1.0x / 1.5x / 2.0x / 3.0x)
# ---------------------------------------------------------------------------
def run_cost_stress_ladder(
    sleeve_returns: Mapping[str, Sequence[float]],
    regime_labels: Sequence[str],
    *,
    sleeves: Sequence[BanditSleeveSpec] = DEFAULT_BANDIT_SLEEVES,
    config: Optional[BanditRouterConfig] = None,
    starting_capital_usd: float = DEFAULT_STARTING_CAPITAL_USD,
    cost_multipliers: Sequence[float] = DEFAULT_COST_MULTIPLIERS,
) -> Dict[str, Any]:
    """Run exact transaction-cost stress ladder across 1.0x / 1.5x / 2.0x / 3.0x multipliers."""
    rows: List[Dict[str, Any]] = []
    for mult in sorted(float(m) for m in cost_multipliers):
        sim = simulate_bandit_vs_static_equal_weight(
            sleeve_returns=sleeve_returns,
            regime_labels=regime_labels,
            sleeves=sleeves,
            config=config,
            starting_capital_usd=starting_capital_usd,
            vol_targets=(0.10, 0.35),
            cost_mult=mult,
        )
        b_net = sim["bandit_unlevered"]["net_metrics"]
        s_net = sim["static_equal_weight_unlevered"]["net_metrics"]
        rows.append(
            {
                "cost_multiplier": _clean_float(mult, 4),
                "bandit_net_sharpe": b_net["sharpe"],
                "bandit_cagr": b_net["cagr"],
                "bandit_cum_return": b_net["cumulative_return"],
                "bandit_max_drawdown": b_net["max_drawdown"],
                "bandit_total_cost_drag": sim["bandit_unlevered"]["total_cost_drag"],
                "static_net_sharpe": s_net["sharpe"],
                "static_cagr": s_net["cagr"],
                "sharpe_uplift_vs_static": _clean_float(b_net["sharpe"] - s_net["sharpe"], 4),
                "passes_positive_net": bool(b_net["cumulative_return"] > 0.0),
            }
        )

    # Estimate linear breakeven cost multiplier from 1.0x gross vs cost drag
    base_sim = simulate_bandit_vs_static_equal_weight(
        sleeve_returns=sleeve_returns,
        regime_labels=regime_labels,
        sleeves=sleeves,
        config=config,
        starting_capital_usd=starting_capital_usd,
        vol_targets=(),
        cost_mult=1.0,
    )
    gross_ann = base_sim["bandit_unlevered"]["gross_metrics"]["annualized_return"]
    base_cost_ann = (base_sim["bandit_unlevered"]["total_cost_drag"] / max(len(regime_labels), 1)) * DAYS_PER_YEAR
    breakeven_mult = (gross_ann / base_cost_ann) if base_cost_ann > 1e-12 else 100.0
    breakeven_mult = min(100.0, max(0.0, breakeven_mult))

    monotonic_sharpe = all(
        rows[i]["bandit_net_sharpe"] >= rows[i + 1]["bandit_net_sharpe"] - 1e-6
        for i in range(len(rows) - 1)
    )
    monotonic_return = all(
        rows[i]["bandit_cum_return"] >= rows[i + 1]["bandit_cum_return"] - 1e-6
        for i in range(len(rows) - 1)
    )

    return {
        "multipliers": [r["cost_multiplier"] for r in rows],
        "rows": rows,
        "cost_breakeven_mult": _clean_float(breakeven_mult, 4),
        "monotonic_net_sharpe": bool(monotonic_sharpe),
        "monotonic_cum_return": bool(monotonic_return),
    }


# ---------------------------------------------------------------------------
# Purged Walk-Forward OOS Evaluator
# ---------------------------------------------------------------------------
def run_purged_walk_forward_oos(
    sleeve_returns: Mapping[str, Sequence[float]],
    regime_labels: Sequence[str],
    *,
    sleeves: Sequence[BanditSleeveSpec] = DEFAULT_BANDIT_SLEEVES,
    config: Optional[BanditRouterConfig] = None,
    starting_capital_usd: float = DEFAULT_STARTING_CAPITAL_USD,
    n_splits: int = 5,
    purge_bars: int = 5,
    embargo_bars: int = 5,
    min_train_bars: int = 120,
) -> Dict[str, Any]:
    """Evaluate strict Purged Walk-Forward OOS with explicit purge & embargo gaps."""
    t_len = len(regime_labels)
    if t_len < min_train_bars + n_splits * (purge_bars + 10):
        raise ValueError("insufficient bars for purged walk-forward OOS")

    usable = t_len - min_train_bars
    stride = usable // n_splits
    if stride <= purge_bars + 4:
        raise ValueError("stride too narrow for purge_bars")

    stitched_bandit: List[float] = []
    stitched_static: List[float] = []
    folds: List[Dict[str, Any]] = []

    for fold in range(n_splits):
        train_end = min_train_bars + fold * stride - 1
        test_start = train_end + purge_bars + 1
        test_end = min(t_len - 1, test_start + max(8, stride - purge_bars - embargo_bars) - 1)
        if test_start >= t_len - 1:
            break

        # Hard prefix slice [0 .. test_end] so future bars > test_end do not exist in memory
        sub_ret = {sid: list(seq[: test_end + 1]) for sid, seq in sleeve_returns.items()}
        sub_reg = list(regime_labels[: test_end + 1])
        sim = simulate_bandit_vs_static_equal_weight(
            sleeve_returns=sub_ret,
            regime_labels=sub_reg,
            sleeves=sleeves,
            config=config,
            starting_capital_usd=starting_capital_usd,
            vol_targets=(),
            cost_mult=1.0,
        )
        fold_b = sim["bandit_unlevered"]["net_returns"][test_start : test_end + 1]
        fold_s = sim["static_equal_weight_unlevered"]["net_returns"][test_start : test_end + 1]
        stitched_bandit.extend(fold_b)
        stitched_static.extend(fold_s)

        b_st = compute_portfolio_stats(fold_b, starting_capital_usd=starting_capital_usd)
        s_st = compute_portfolio_stats(fold_s, starting_capital_usd=starting_capital_usd)
        folds.append(
            {
                "fold": fold + 1,
                "train_range": [0, train_end],
                "purge_gap_bars": int(purge_bars),
                "embargo_bars": int(embargo_bars),
                "test_range": [test_start, test_end],
                "test_bars": len(fold_b),
                "bandit_oos_sharpe": b_st["sharpe"],
                "static_oos_sharpe": s_st["sharpe"],
                "oos_sharpe_uplift": _clean_float(b_st["sharpe"] - s_st["sharpe"], 4),
                "bandit_oos_max_dd": b_st["max_drawdown"],
            }
        )

    oos_b = compute_portfolio_stats(stitched_bandit, starting_capital_usd=starting_capital_usd)
    oos_s = compute_portfolio_stats(stitched_static, starting_capital_usd=starting_capital_usd)

    return {
        "n_splits": len(folds),
        "purge_bars": int(purge_bars),
        "embargo_bars": int(embargo_bars),
        "total_oos_bars": len(stitched_bandit),
        "bandit_oos_metrics": oos_b,
        "static_oos_metrics": oos_s,
        "oos_sharpe_uplift": _clean_float(oos_b["sharpe"] - oos_s["sharpe"], 4),
        "folds": folds,
    }


# ---------------------------------------------------------------------------
# Almgren-Chriss Square-Root AUM Capacity Scaling ($100k -> $250M)
# ---------------------------------------------------------------------------
def compute_aum_capacity_scaling(
    gross_returns: Sequence[float],
    *,
    annual_turnover: float,
    base_fee_bp: float = 4.0,
    half_spread_bp: float = 1.7,
    effective_adv_usd: float = 650_000_000.0,
    asset_daily_vol: float = 0.04,
    impact_y_temp: float = 0.50,
    impact_y_perm: float = 0.20,
    aum_tiers_usd: Sequence[float] = DEFAULT_AUM_TIERS_USD,
    target_sharpe_breakeven: float = 1.0,
    periods_per_year: float = DAYS_PER_YEAR,
) -> Dict[str, Any]:
    """Model Almgren-Chriss square-root temporary + permanent impact across $100k -> $250M."""
    n = len(gross_returns)
    if n < 2:
        raise ValueError("gross_returns must contain at least 2 bars")
    if annual_turnover < 0.0 or effective_adv_usd <= 0.0:
        raise ValueError("invalid turnover or ADV")

    mu = math.fsum(gross_returns) / n
    var = math.fsum((r - mu) ** 2 for r in gross_returns) / (n - 1)
    sd = math.sqrt(max(var, 0.0))
    gross_ann_ret = mu * periods_per_year
    ann_vol = sd * math.sqrt(periods_per_year)

    fixed_drag_ann = annual_turnover * ((base_fee_bp + half_spread_bp) * 1e-4)
    mu_zero_impact = gross_ann_ret - fixed_drag_ann
    sr_zero_impact = (mu_zero_impact / ann_vol) if ann_vol > 1e-12 else 0.0

    y_total = impact_y_temp + impact_y_perm
    daily_turn = annual_turnover / float(periods_per_year)

    tiers_out: List[Dict[str, Any]] = []
    for aum in sorted(float(x) for x in aum_tiers_usd):
        if aum <= 0.0:
            raise ValueError(f"aum tier must be > 0, got {aum!r}")
        q_daily = aum * daily_turn
        pov = q_daily / effective_adv_usd
        sqrt_pov = math.sqrt(max(pov, 0.0))
        temp_bp = 10_000.0 * impact_y_temp * asset_daily_vol * sqrt_pov
        perm_bp = 10_000.0 * impact_y_perm * asset_daily_vol * sqrt_pov
        impact_bp = temp_bp + perm_bp + half_spread_bp
        total_bp = base_fee_bp + impact_bp
        ann_drag = annual_turnover * (total_bp * 1e-4)
        ann_net = gross_ann_ret - ann_drag
        net_sr = (ann_net / ann_vol) if ann_vol > 1e-12 else 0.0
        tiers_out.append(
            {
                "aum_usd": _clean_float(aum, 2),
                "daily_notional_usd": _clean_float(q_daily, 2),
                "participation_rate": _clean_float(pov, 8),
                "temp_impact_bp": _clean_float(temp_bp, 4),
                "perm_impact_bp": _clean_float(perm_bp, 4),
                "impact_bp": _clean_float(impact_bp, 4),
                "total_oneway_cost_bp": _clean_float(total_bp, 4),
                "annual_cost_drag": _clean_float(ann_drag, 6),
                "annual_net_return": _clean_float(ann_net, 6),
                "net_sharpe": _clean_float(net_sr, 4),
                "sharpe_decay": _clean_float(sr_zero_impact - net_sr, 4),
                "above_target_sharpe": bool(net_sr >= target_sharpe_breakeven),
            }
        )

    def _solve_aum(sr_floor: float) -> float:
        if ann_vol <= 1e-12 or sr_zero_impact <= sr_floor:
            return 0.0
        coeff = annual_turnover * y_total * asset_daily_vol
        if coeff <= 1e-15 or daily_turn <= 1e-15:
            return 1_000_000_000_000.0
        ratio = ((sr_zero_impact - sr_floor) * ann_vol) / coeff
        aum_star = (effective_adv_usd / daily_turn) * (ratio * ratio)
        return min(1_000_000_000_000.0, max(0.0, aum_star))

    monotonic_decay = all(
        tiers_out[i]["net_sharpe"] >= tiers_out[i + 1]["net_sharpe"] - 1e-6
        for i in range(len(tiers_out) - 1)
    )

    return {
        "aum_tiers": tiers_out,
        "zero_impact_sharpe": _clean_float(sr_zero_impact, 4),
        "zero_impact_annual_return": _clean_float(mu_zero_impact, 6),
        "breakeven_aum_usd": _clean_float(_solve_aum(target_sharpe_breakeven), 2),
        "zero_alpha_aum_usd": _clean_float(_solve_aum(0.0), 2),
        "target_sharpe_breakeven": _clean_float(target_sharpe_breakeven, 4),
        "effective_adv_usd": _clean_float(effective_adv_usd, 2),
        "monotonic_sharpe_decay": bool(monotonic_decay),
    }


# ---------------------------------------------------------------------------
# All 7 Historical Crypto Crises Stress Replay
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class CrisisScenario:
    scenario_id: str
    crisis_date: str
    label: str
    btc_shock: float
    corr_to_one_jump: float
    basis_dislocation_bp: float
    counterparty_haircut: float
    collateral_depeg: float
    adl_haircut: float
    vol_spike_mult: float
    cascade_flush_magnitude: float
    regime_triggered: str


SEVEN_CRISIS_SCENARIOS: Tuple[CrisisScenario, ...] = (
    CrisisScenario(
        scenario_id="black_thursday_2020",
        crisis_date="2020-03",
        label="COVID Black Thursday Liquidity Crash (2020-03)",
        btc_shock=-0.45,
        corr_to_one_jump=0.96,
        basis_dislocation_bp=320.0,
        counterparty_haircut=0.00,
        collateral_depeg=0.01,
        adl_haircut=0.05,
        vol_spike_mult=3.8,
        cascade_flush_magnitude=0.95,
        regime_triggered=REGIME_CRISIS_CONTAGION,
    ),
    CrisisScenario(
        scenario_id="may_2021_liquidation_crash",
        crisis_date="2021-05",
        label="May 2021 China Ban & Leverage Flush (2021-05)",
        btc_shock=-0.30,
        corr_to_one_jump=0.92,
        basis_dislocation_bp=240.0,
        counterparty_haircut=0.00,
        collateral_depeg=0.005,
        adl_haircut=0.05,
        vol_spike_mult=3.0,
        cascade_flush_magnitude=0.90,
        regime_triggered=REGIME_HIGH_VOL_STRESS,
    ),
    CrisisScenario(
        scenario_id="luna_ust_contagion_2022",
        crisis_date="2022-05",
        label="Terra/LUNA & 3AC Contagion (2022-05)",
        btc_shock=-0.35,
        corr_to_one_jump=0.94,
        basis_dislocation_bp=280.0,
        counterparty_haircut=0.05,
        collateral_depeg=0.04,
        adl_haircut=0.08,
        vol_spike_mult=3.2,
        cascade_flush_magnitude=0.80,
        regime_triggered=REGIME_CRISIS_CONTAGION,
    ),
    CrisisScenario(
        scenario_id="ftx_venue_insolvency_2022",
        crisis_date="2022-11",
        label="FTX / Alameda Venue Insolvency (2022-11)",
        btc_shock=-0.25,
        corr_to_one_jump=0.90,
        basis_dislocation_bp=260.0,
        counterparty_haircut=0.22,
        collateral_depeg=0.02,
        adl_haircut=0.06,
        vol_spike_mult=2.6,
        cascade_flush_magnitude=0.70,
        regime_triggered=REGIME_CRISIS_CONTAGION,
    ),
    CrisisScenario(
        scenario_id="usdc_depeg_2023",
        crisis_date="2023-03",
        label="SVB / USDC Collateral Depeg (2023-03)",
        btc_shock=-0.12,
        corr_to_one_jump=0.85,
        basis_dislocation_bp=180.0,
        counterparty_haircut=0.00,
        collateral_depeg=0.13,
        adl_haircut=0.02,
        vol_spike_mult=2.2,
        cascade_flush_magnitude=0.50,
        regime_triggered=REGIME_HIGH_VOL_STRESS,
    ),
    CrisisScenario(
        scenario_id="yen_carry_shock_2024",
        crisis_date="2024-08",
        label="BoJ Yen Carry Unwind Shock (2024-08)",
        btc_shock=-0.18,
        corr_to_one_jump=0.91,
        basis_dislocation_bp=190.0,
        counterparty_haircut=0.00,
        collateral_depeg=0.005,
        adl_haircut=0.04,
        vol_spike_mult=2.5,
        cascade_flush_magnitude=0.75,
        regime_triggered=REGIME_HIGH_VOL_STRESS,
    ),
    CrisisScenario(
        scenario_id="hl_adl_cascade_2025",
        crisis_date="2025-10",
        label="Hyperliquid Thin-Book ADL Cascade (2025-10)",
        btc_shock=-0.22,
        corr_to_one_jump=0.93,
        basis_dislocation_bp=250.0,
        counterparty_haircut=0.00,
        collateral_depeg=0.01,
        adl_haircut=0.25,
        vol_spike_mult=2.9,
        cascade_flush_magnitude=0.85,
        regime_triggered=REGIME_CRISIS_CONTAGION,
    ),
)


def _eval_crisis_weights_pnl(
    weights: Mapping[str, float],
    spec_map: Mapping[str, BanditSleeveSpec],
    sc: CrisisScenario,
) -> float:
    total_pnl = 0.0
    for sid, w_raw in weights.items():
        sp = spec_map.get(sid)
        if sp is None or abs(w_raw) <= 1e-12:
            continue
        w = float(w_raw)
        beta_pnl = w * sp.crisis_beta * sc.btc_shock
        basis_loss = abs(w) * sp.basis_sensitivity * sc.corr_to_one_jump * (sc.basis_dislocation_bp * 1e-4)
        cp_loss = abs(w) * sp.venue_concentration * sc.counterparty_haircut
        depeg_loss = abs(w) * sp.depeg_sensitivity * sc.collateral_depeg
        adl_loss = abs(w) * sp.adl_sensitivity * sc.adl_haircut * 0.15
        convex_gain = abs(w) * sp.vol_convexity_payoff * (sc.vol_spike_mult - 1.0) * 0.25
        rebound_gain = abs(w) * sp.rebound_payoff * sc.cascade_flush_magnitude * 0.40
        total_pnl += beta_pnl - basis_loss - cp_loss - depeg_loss - adl_loss + convex_gain + rebound_gain
    return float(total_pnl)


def run_seven_crisis_stress(
    bandit_weights_by_regime: Mapping[str, Mapping[str, float]],
    *,
    sleeves: Sequence[BanditSleeveSpec] = DEFAULT_BANDIT_SLEEVES,
    survival_dd_limit: float = 0.20,
) -> Dict[str, Any]:
    """Stress-test Bandit regime-routed weights vs Static Equal-Weight across all 7 crypto crises."""
    spec_map = {sp.sleeve_id: sp for sp in sleeves}
    static_w = {sp.sleeve_id: 1.0 / len(sleeves) for sp in sleeves}
    fallback_b = bandit_weights_by_regime.get(REGIME_CRISIS_CONTAGION, static_w)

    scenarios_out: List[Dict[str, Any]] = []
    for sc in SEVEN_CRISIS_SCENARIOS:
        b_w = bandit_weights_by_regime.get(sc.regime_triggered, fallback_b)
        b_pnl = _eval_crisis_weights_pnl(b_w, spec_map, sc)
        s_pnl = _eval_crisis_weights_pnl(static_w, spec_map, sc)
        b_dd = max(0.0, -b_pnl)
        s_dd = max(0.0, -s_pnl)
        scenarios_out.append(
            {
                "scenario_id": sc.scenario_id,
                "crisis_date": sc.crisis_date,
                "label": sc.label,
                "regime_triggered": sc.regime_triggered,
                "bandit_pnl_pct": _clean_float(b_pnl, 6),
                "bandit_drawdown_pct": _clean_float(b_dd, 6),
                "static_pnl_pct": _clean_float(s_pnl, 6),
                "static_drawdown_pct": _clean_float(s_dd, 6),
                "drawdown_reduction_pct": _clean_float(s_dd - b_dd, 6),
                "bandit_survived": bool(b_dd < survival_dd_limit),
                "static_survived": bool(s_dd < survival_dd_limit),
            }
        )

    worst_b = max(r["bandit_drawdown_pct"] for r in scenarios_out)
    worst_s = max(r["static_drawdown_pct"] for r in scenarios_out)
    mean_b = math.fsum(r["bandit_drawdown_pct"] for r in scenarios_out) / len(scenarios_out)
    mean_s = math.fsum(r["static_drawdown_pct"] for r in scenarios_out) / len(scenarios_out)

    return {
        "scenario_count": len(scenarios_out),
        "survival_dd_limit": _clean_float(survival_dd_limit, 4),
        "all_crises_survived": bool(all(r["bandit_survived"] for r in scenarios_out)),
        "bandit_worst_crisis_drawdown": _clean_float(worst_b, 6),
        "static_worst_crisis_drawdown": _clean_float(worst_s, 6),
        "bandit_mean_crisis_drawdown": _clean_float(mean_b, 6),
        "static_mean_crisis_drawdown": _clean_float(mean_s, 6),
        "worst_dd_improvement": _clean_float(worst_s - worst_b, 6),
        "scenarios": scenarios_out,
    }


# ---------------------------------------------------------------------------
# Mandatory Bit-for-Bit Lookahead Shuffling Proof
# ---------------------------------------------------------------------------
def run_lookahead_shuffling_test(
    sleeve_returns: Mapping[str, Sequence[float]],
    regime_labels: Sequence[str],
    *,
    sleeves: Sequence[BanditSleeveSpec] = DEFAULT_BANDIT_SLEEVES,
    config: Optional[BanditRouterConfig] = None,
    cutoff_idx: Optional[int] = None,
    seed: int = 20261122,
) -> Dict[str, Any]:
    """Prove bit-for-bit prefix invariance at all bars `<= cutoff_idx` when bars `> cutoff_idx` are shuffled/mutated."""
    t_len = len(regime_labels)
    if t_len < 12:
        raise ValueError("need at least 12 bars for lookahead shuffling test")
    cut = (t_len // 2) if cutoff_idx is None else int(cutoff_idx)
    if not (2 <= cut < t_len - 1):
        raise ValueError(f"cutoff_idx must be in [2, {t_len - 2}], got {cut}")

    base = simulate_bandit_vs_static_equal_weight(
        sleeve_returns=sleeve_returns,
        regime_labels=regime_labels,
        sleeves=sleeves,
        config=config,
        vol_targets=DEFAULT_VOL_TARGETS,
        cost_mult=1.0,
    )

    rng = random.Random(seed)
    mut_returns: Dict[str, List[float]] = {}
    for sid, seq in sleeve_returns.items():
        orig = list(seq)
        tail = list(orig[cut + 1 :])
        rng.shuffle(tail)
        mut_tail = [round(float(x) * rng.uniform(-2.5, 2.5) + rng.gauss(0.0, 0.015), 8) for x in tail]
        mut_returns[sid] = orig[: cut + 1] + mut_tail

    mut_regimes = list(regime_labels[: cut + 1]) + [
        rng.choice(SUPPORTED_REGIMES) for _ in range(t_len - (cut + 1))
    ]

    mut = simulate_bandit_vs_static_equal_weight(
        sleeve_returns=mut_returns,
        regime_labels=mut_regimes,
        sleeves=sleeves,
        config=config,
        vol_targets=DEFAULT_VOL_TARGETS,
        cost_mult=1.0,
    )

    w_mis = sum(
        1 for t in range(cut + 1)
        if base["bandit_unlevered"]["weight_history"][t] != mut["bandit_unlevered"]["weight_history"][t]
    )
    r_mis = sum(
        1 for t in range(cut + 1)
        if base["bandit_unlevered"]["net_returns"][t] != mut["bandit_unlevered"]["net_returns"][t]
    )
    e_mis = sum(
        1 for t in range(cut + 1)
        if base["bandit_unlevered"]["enb_history"][t] != mut["bandit_unlevered"]["enb_history"][t]
    )
    vt_mis = 0
    for tier_k, tier_v in base["vol_targeted_comparison"].items():
        mut_tier = mut["vol_targeted_comparison"][tier_k]
        vt_mis += sum(
            1 for t in range(cut + 1)
            if tier_v["bandit"]["net_returns"][t] != mut_tier["bandit"]["net_returns"][t]
        )

    total_mis = w_mis + r_mis + e_mis + vt_mis
    prefix_sha = hashlib.sha256(
        dumps_strict_json(
            {
                "weights": base["bandit_unlevered"]["weight_history"][: cut + 1],
                "net_returns": base["bandit_unlevered"]["net_returns"][: cut + 1],
                "enbs": base["bandit_unlevered"]["enb_history"][: cut + 1],
            }
        ).encode("utf-8")
    ).hexdigest()[:16]

    return {
        "passed": total_mis == 0,
        "cutoff_idx": cut,
        "checked_prefix_bars": cut + 1,
        "weight_mismatches": w_mis,
        "return_mismatches": r_mis,
        "enb_mismatches": e_mis,
        "vol_targeted_return_mismatches": vt_mis,
        "prefix_sha256_16": prefix_sha,
    }


# ---------------------------------------------------------------------------
# Full Institutional Benchmark Summary Builder ($200k LP/Prop + All Gates)
# ---------------------------------------------------------------------------
def build_bandit_router_summary(
    starting_capital_usd: float = DEFAULT_STARTING_CAPITAL_USD,
    *,
    n_days: int = 540,
    seed: int = 20261122,
    config: Optional[BanditRouterConfig] = None,
    sleeves: Sequence[BanditSleeveSpec] = DEFAULT_BANDIT_SLEEVES,
    live: bool = False,
) -> Dict[str, Any]:
    """Build complete institutional benchmark summary for Wave 14 Engine #5.

    Includes:
      - Head-to-head Bandit vs Static Equal-Weight on `starting_capital_usd`
        (`$200k` default) across `10%` LP vol, `35%` prop vol, and `50%` prop vol
      - `1.0x / 1.5x / 2.0x / 3.0x` execution cost stress ladder
      - Purged Walk-Forward OOS validation (purge + embargo)
      - Bailey-Lopez de Prado DSR (`N=320`, `FIRM_SR_SD=0.91`) & CSCV PBO (`S=8`)
      - Almgren-Chriss AUM capacity scaling (`$100k -> $250M`)
      - All 7 historical crypto crises (`2020-03` through `2025-10`)
      - Bit-for-bit lookahead shuffling proof & RFC-8259 strict JSON seal.
    """
    enforce_paper_shadow_only(live=live)
    cfg = config or BanditRouterConfig()
    panel = build_synthetic_regime_panel(n_days=n_days, seed=seed, sleeves=sleeves)
    sleeve_returns = panel["sleeve_returns"]
    regime_labels = panel["regime_labels"]

    sim = simulate_bandit_vs_static_equal_weight(
        sleeve_returns=sleeve_returns,
        regime_labels=regime_labels,
        sleeves=sleeves,
        config=cfg,
        starting_capital_usd=starting_capital_usd,
        vol_targets=DEFAULT_VOL_TARGETS,
        cost_mult=1.0,
    )

    cost_stress = run_cost_stress_ladder(
        sleeve_returns=sleeve_returns,
        regime_labels=regime_labels,
        sleeves=sleeves,
        config=cfg,
        starting_capital_usd=starting_capital_usd,
        cost_multipliers=DEFAULT_COST_MULTIPLIERS,
    )

    purged_wf = run_purged_walk_forward_oos(
        sleeve_returns=sleeve_returns,
        regime_labels=regime_labels,
        sleeves=sleeves,
        config=cfg,
        starting_capital_usd=starting_capital_usd,
        n_splits=5,
        purge_bars=5,
        embargo_bars=5,
        min_train_bars=120,
    )

    # CSCV PBO over 6 realistic router hyperparameter candidates + Static Equal-Weight
    pbo_candidates: Dict[str, Sequence[float]] = {
        "static_equal_weight": sim["static_equal_weight_unlevered"]["net_returns"],
        "bandit_default": sim["bandit_unlevered"]["net_returns"],
    }
    grid_variants = (
        ("bandit_eta006_g095", BanditRouterConfig(eta=0.06, gamma=0.95, min_enb=cfg.min_enb, w_min=cfg.w_min, w_max=cfg.w_max)),
        ("bandit_eta012_g095", BanditRouterConfig(eta=0.12, gamma=0.95, min_enb=cfg.min_enb, w_min=cfg.w_min, w_max=cfg.w_max)),
        ("bandit_eta009_g092", BanditRouterConfig(eta=0.09, gamma=0.92, min_enb=cfg.min_enb, w_min=cfg.w_min, w_max=cfg.w_max)),
        ("bandit_eta009_g098", BanditRouterConfig(eta=0.09, gamma=0.98, min_enb=cfg.min_enb, w_min=cfg.w_min, w_max=cfg.w_max)),
        ("bandit_exp3_eps005", BanditRouterConfig(eta=0.08, gamma=0.96, exp3_exploration_eps=0.05, min_enb=cfg.min_enb, w_min=cfg.w_min, w_max=cfg.w_max)),
    )
    for label, v_cfg in grid_variants:
        v_sim = simulate_bandit_vs_static_equal_weight(
            sleeve_returns=sleeve_returns,
            regime_labels=regime_labels,
            sleeves=sleeves,
            config=v_cfg,
            starting_capital_usd=starting_capital_usd,
            vol_targets=(),
            cost_mult=1.0,
        )
        pbo_candidates[label] = v_sim["bandit_unlevered"]["net_returns"]

    cscv_pbo = compute_cscv_pbo(pbo_candidates, n_blocks=8)

    avg_fee_bp = math.fsum(
        (1.0 - sp.maker_fraction) * sp.taker_fee_bp + sp.maker_fraction * sp.maker_fee_bp
        for sp in sleeves
    ) / len(sleeves)
    avg_spread_bp = math.fsum(sp.half_spread_bp for sp in sleeves) / len(sleeves)
    capacity = compute_aum_capacity_scaling(
        sim["bandit_unlevered"]["gross_returns"],
        annual_turnover=sim["bandit_unlevered"]["annualized_turnover"],
        base_fee_bp=avg_fee_bp,
        half_spread_bp=avg_spread_bp,
        aum_tiers_usd=DEFAULT_AUM_TIERS_USD,
    )

    crisis_stress = run_seven_crisis_stress(
        sim["regime_avg_weights"],
        sleeves=sleeves,
    )

    lookahead = run_lookahead_shuffling_test(
        sleeve_returns=sleeve_returns,
        regime_labels=regime_labels,
        sleeves=sleeves,
        config=cfg,
        cutoff_idx=n_days // 2,
        seed=seed + 99,
    )

    # Compact vol-targeted summaries (strip raw per-bar series for clean JSON report)
    vol_tiers_clean: Dict[str, Any] = {}
    for tk, tv in sim["vol_targeted_comparison"].items():
        b_copy = {k: v for k, v in tv["bandit"].items() if k != "net_returns"}
        s_copy = {k: v for k, v in tv["static_equal_weight"].items() if k != "net_returns"}
        vol_tiers_clean[tk] = {
            "target_vol_ann": tv["target_vol_ann"],
            "max_leverage_cap": tv["max_leverage_cap"],
            "bandit": b_copy,
            "static_equal_weight": s_copy,
            "uplift_bandit_minus_static": tv["uplift_bandit_minus_static"],
        }

    b_unlev = sim["bandit_unlevered"]
    s_unlev = sim["static_equal_weight_unlevered"]

    payload: Dict[str, Any] = {
        "schema_version": "apex.wave14.online_bandit_meta_router.v1",
        "engine_id": "WAVE14_ENGINE5_ONLINE_BANDIT_META_ROUTER",
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "candidate_status": CANDIDATE_STATUS,
        "advisory_only": ADVISORY_ONLY,
        "fee_schedule_verified": False,
        "firm_registry_trials": FIRM_REGISTRY_TRIALS,
        "firm_sr_sd": FIRM_SR_SD,
        "starting_capital_usd": float(_quantize_usd(starting_capital_usd)),
        "n_days": int(n_days),
        "seed": int(seed),
        "config": cfg.to_dict(),
        "sleeves": [sp.to_dict() for sp in sleeves],
        "head_to_head_unlevered": {
            "bandit_net_metrics": b_unlev["net_metrics"],
            "bandit_gross_metrics": b_unlev["gross_metrics"],
            "bandit_avg_daily_turnover": b_unlev["avg_daily_turnover"],
            "bandit_annualized_turnover": b_unlev["annualized_turnover"],
            "bandit_avg_enb": b_unlev["avg_enb"],
            "bandit_min_enb": b_unlev["min_enb"],
            "bandit_latest_weights": b_unlev["latest_weights"],
            "bandit_regret": b_unlev["final_regret"],
            "bandit_quarantine_bar_events": b_unlev["quarantine_bar_events"],
            "static_equal_weight_net_metrics": s_unlev["net_metrics"],
            "static_equal_weight_gross_metrics": s_unlev["gross_metrics"],
            "static_equal_weight_avg_daily_turnover": s_unlev["avg_daily_turnover"],
            "static_equal_weight_enb": s_unlev["enb"],
            "uplift_bandit_minus_static": sim["unlevered_uplift_bandit_minus_static"],
        },
        "vol_targeted_mandates": vol_tiers_clean,
        "regime_avg_weights": sim["regime_avg_weights"],
        "cost_stress_ladder": cost_stress,
        "purged_walk_forward_oos": purged_wf,
        "dsr_validation": {
            "bandit_psr": b_unlev["net_metrics"]["psr"],
            "bandit_dsr": b_unlev["net_metrics"]["dsr"],
            "static_psr": s_unlev["net_metrics"]["psr"],
            "static_dsr": s_unlev["net_metrics"]["dsr"],
            "expected_max_sharpe_ann": b_unlev["net_metrics"]["expected_max_sharpe_ann"],
            "n_trials": FIRM_REGISTRY_TRIALS,
            "firm_sr_sd": FIRM_SR_SD,
        },
        "cscv_pbo": cscv_pbo,
        "aum_capacity_scaling": capacity,
        "seven_crisis_stress": crisis_stress,
        "lookahead_audit": lookahead,
        "disclosures": [
            "PAPER_SHADOW_ONLY: zero live orders, zero exchange connections, live_order_capable=False.",
            "UNREGISTERED_RESEARCH_CANDIDATE: docs/HL_EDGE.md and apex/trials.py untouched.",
            "fee_schedule_verified=False: base-tier Hyperliquid fee/spread assumptions unverified per GROUND_TRUTH.md §1.1.",
            "Statistical skepticism: DSR deflated against firm-wide REGISTRY_TRIALS=320 and FIRM_SR_SD=0.91.",
        ],
    }

    # Tamper-evident SHA-256 fingerprint over strict RFC-8259 canonical JSON
    canonical = dumps_strict_json(payload)
    payload["summary_sha256"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    # Final RFC-8259 strict validation round-trip
    _ = dumps_strict_json(payload)
    return to_json_safe(payload)


# ---------------------------------------------------------------------------
# Wave 29-C: Bandit Meta-Router with Safety Overlays (O4 Zero-Allocation Veto,
# R1 Box-Stress De-Risking, Closed-Failure & Drift Exclusion, Exact Decimal
# Conservation sum <= 1, Fail-Closed NaN/Stale Telemetry & prefix_sha256 Proof)
# ---------------------------------------------------------------------------
SCHEMA_VERSION_V2: str = "apex.wave29c.online_bandit_meta_router.v2"

BANDIT_CLOSED_FAILURE_FAMILIES: frozenset[str] = frozenset(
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
BANDIT_DRIFT_PROGRAM_ID: str = "dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH"
BANDIT_DRIFT_BLOCKLIST: frozenset[str] = frozenset(
    {
        "drift",
        "drift_v2",
        "driftv2",
        "drift-v2",
        "drift_protocol",
        "driftprotocol",
        BANDIT_DRIFT_PROGRAM_ID.lower(),
    }
)
BANDIT_BOX_STRESS_CUT_BP: Decimal = Decimal("100")
BANDIT_BOX_STRESS_CRISIS_BP: Decimal = Decimal("130")
BANDIT_DD_HALT_PCT: Decimal = Decimal("0.25")
_B_Q6 = Decimal("0.000001")
_B_ZERO = Decimal("0")
_B_ONE = Decimal("1")
_BANDIT_RISK_REDUCTION_ACTIONS = frozenset({"HALT", "FLATTEN", "REDUCE_ONLY"})


def _b_try_dec(val: Any) -> Optional[Decimal]:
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
    if not d.is_finite():
        return None
    return _B_ZERO if d == _B_ZERO else d


def _b_match_closed_failure(*values: Any) -> Optional[str]:
    for val in values:
        if not isinstance(val, str):
            continue
        slug = re.sub(r"[^a-z0-9]+", "_", val.strip().lower()).strip("_")
        if not slug:
            continue
        padded = f"_{slug}_"
        for fam in sorted(BANDIT_CLOSED_FAILURE_FAMILIES):
            if slug == fam or f"_{fam}_" in padded or slug.startswith(f"{fam}_") or slug.endswith(f"_{fam}"):
                return fam
            compact = fam.replace("_", "")
            if compact in slug.replace("_", "") and len(compact) >= 6:
                return fam
    return None


def _b_is_drift_blocked(*values: Any) -> bool:
    for val in values:
        if not isinstance(val, str):
            continue
        low = val.strip().lower()
        if not low:
            continue
        if low in BANDIT_DRIFT_BLOCKLIST or BANDIT_DRIFT_PROGRAM_ID.lower() in low:
            return True
        toks = [t for t in re.split(r"[^a-z0-9]+", low) if t]
        if any(t in ("drift", "driftv2", "driftprotocol") for t in toks):
            return True
    return False


def route_bandit_with_safety_overlays(
    *,
    sleeve_returns: Mapping[str, Any],
    regime: Optional[str],
    bar_ts_ms: Optional[int],
    router: Optional[OnlineBanditMetaRouter] = None,
    sleeve_vols: Optional[Mapping[str, Any]] = None,
    sleeve_drawdowns: Optional[Mapping[str, Any]] = None,
    sleeve_health: Optional[Mapping[str, Any]] = None,
    sleeve_families: Optional[Mapping[str, str]] = None,
    sleeve_venues: Optional[Mapping[str, str]] = None,
    arrival_ts_ms: Optional[int] = None,
    decision_ts_ms: Optional[int] = None,
    bar_duration_ms: int = 0,
    max_staleness_ms: int = 48 * 3_600_000,
    o4_vetoed_sleeves: Sequence[str] = (),
    o4_global_freeze: bool = False,
    box_stress_bp: Any = Decimal("35"),
    btc_below_ma200: bool = False,
    portfolio_drawdown_pct: Any = Decimal("0"),
    reduce_only: bool = False,
    action: str = "ROUTE",
    live: bool = False,
) -> Dict[str, Any]:
    """Wave 29-C Bandit Meta-Router with institutional safety overlays:
      - O4 manipulation zero-allocation veto (per-sleeve & global freeze),
      - R1 box-stress de-risking (`1.0 / 0.5 / 0.25 / 0.0` at `>= 25%` DD; `>= 100 bp` / `>= 130 bp`),
      - Closed-failure & Drift hard-blocklist exclusion,
      - Exact `Decimal` weight conservation (`sum(w) <= 1.000000`, `sum(w) + cash == 1.000000`),
      - Fail-closed `NaN` / Inf / bool / stale / future telemetry handling,
      - Risk-reduction (`reduce_only` / `HALT` / `FLATTEN`) exemption,
      - Deterministic causal `prefix_sha256` digest.
    """
    enforce_paper_shadow_only(live=live)
    if not isinstance(sleeve_returns, Mapping) or not sleeve_returns:
        raise ValueError("sleeve_returns must be a non-empty Mapping")

    if router is None:
        sleeve_names = tuple(str(k).strip() for k in sleeve_returns.keys())
        n_s = len(sleeve_names)
        w_min = min(0.02, 0.5 / max(n_s, 1))
        w_max = max(0.25, 1.0 / max(n_s, 1))
        min_enb = min(5.0, float(n_s))
        eff_router = OnlineBanditMetaRouter(
            sleeve_names=sleeve_names,
            config=BanditRouterConfig(
                w_min=w_min,
                w_max=w_max,
                min_enb=min_enb,
                max_staleness_ms=max_staleness_ms if isinstance(max_staleness_ms, int) and max_staleness_ms >= 0 else 48 * 3_600_000,
            ),
        )
    else:
        eff_router = router
        sleeve_names = eff_router.sleeve_names

    act_u = str(action or "ROUTE").strip().upper()
    is_risk_reduction = (reduce_only is True) or (act_u in _BANDIT_RISK_REDUCTION_ACTIONS)

    # Validate global clock & telemetry fail-closed
    fail_closed_reasons: List[str] = []
    if isinstance(bar_duration_ms, bool) or not isinstance(bar_duration_ms, int) or bar_duration_ms < 0:
        fail_closed_reasons.append("INVALID_BAR_DURATION")
    if isinstance(max_staleness_ms, bool) or not isinstance(max_staleness_ms, int) or max_staleness_ms < 0:
        fail_closed_reasons.append("INVALID_MAX_STALENESS")
    if bar_ts_ms is None or isinstance(bar_ts_ms, bool) or not isinstance(bar_ts_ms, int) or bar_ts_ms <= 0:
        fail_closed_reasons.append("MISSING_OR_INVALID_BAR_TS")

    eff_arrival = (bar_ts_ms + bar_duration_ms) if (arrival_ts_ms is None and not fail_closed_reasons and bar_ts_ms is not None) else arrival_ts_ms
    eff_decision = eff_arrival if (decision_ts_ms is None and eff_arrival is not None) else decision_ts_ms

    if not fail_closed_reasons:
        assert bar_ts_ms is not None
        if eff_arrival is None or isinstance(eff_arrival, bool) or not isinstance(eff_arrival, int) or eff_arrival <= 0:
            fail_closed_reasons.append("INVALID_ARRIVAL_TS")
        elif eff_decision is None or isinstance(eff_decision, bool) or not isinstance(eff_decision, int) or eff_decision <= 0:
            fail_closed_reasons.append("INVALID_DECISION_TS")
        else:
            bar_avail = bar_ts_ms + bar_duration_ms
            if eff_arrival < bar_avail:
                fail_closed_reasons.append("INVALID_ARRIVAL_BEFORE_CLOSE")
            elif max(bar_avail, eff_arrival) > eff_decision:
                fail_closed_reasons.append("FUTURE_UNARRIVED_TELEMETRY")
            elif (eff_decision - bar_avail) > max_staleness_ms:
                fail_closed_reasons.append("STALE_TELEMETRY")

    if not isinstance(o4_global_freeze, bool):
        o4_freeze = True
        fail_closed_reasons.append("O4_FREEZE_NON_BOOL_FAIL_CLOSED")
    else:
        o4_freeze = bool(o4_global_freeze)

    if not isinstance(btc_below_ma200, bool):
        fail_closed_reasons.append("BTC_MA200_FLAG_NON_BOOL_FAIL_CLOSED")
        btc_below = True
    else:
        btc_below = bool(btc_below_ma200)

    dd_dec = _b_try_dec(portfolio_drawdown_pct)
    if dd_dec is None or dd_dec < _B_ZERO:
        fail_closed_reasons.append("INVALID_OR_NAN_DRAWDOWN_FAIL_CLOSED")
    stress_dec = _b_try_dec(box_stress_bp)
    if stress_dec is None:
        fail_closed_reasons.append("INVALID_OR_NAN_BOX_STRESS_FAIL_CLOSED")

    # Determine R1 box-stress + DD de-risking scale in exact Decimal
    if is_risk_reduction:
        r1_scale = Decimal("1.00")
        r1_regime = "RISK_REDUCTION_EXEMPT"
    elif fail_closed_reasons:
        r1_scale = Decimal("0.00")
        r1_regime = "FAIL_CLOSED_HALT"
    elif dd_dec is not None and dd_dec >= BANDIT_DD_HALT_PCT:
        r1_scale = Decimal("0.00")
        r1_regime = "DD_HARD_HALT_25PCT"
    elif stress_dec is not None and (
        stress_dec >= BANDIT_BOX_STRESS_CRISIS_BP
        or (btc_below and stress_dec >= BANDIT_BOX_STRESS_CUT_BP)
    ):
        r1_scale = Decimal("0.25")
        r1_regime = "R1_BOX_CRISIS_0_25X"
    elif (stress_dec is not None and stress_dec >= BANDIT_BOX_STRESS_CUT_BP) or btc_below:
        r1_scale = Decimal("0.50")
        r1_regime = "R1_BOX_STRESS_0_50X"
    else:
        r1_scale = Decimal("1.00")
        r1_regime = "R1_CALM_1_00X"

    # Build per-sleeve safety health map (O4 veto, Closed-Failure, Drift, NaN/Inf returns)
    o4_veto_set = frozenset(str(s).strip() for s in o4_vetoed_sleeves if isinstance(s, str) and s.strip())
    fam_map = sleeve_families or {}
    ven_map = sleeve_venues or {}
    base_health = sleeve_health or {}

    o4_vetoed_applied: List[str] = []
    closed_failure_excluded: Dict[str, str] = {}
    drift_excluded: List[str] = []
    invalid_sleeve_telemetry: List[str] = []
    eff_health: Dict[str, Any] = {}
    clean_returns_f: Dict[str, float] = {}
    clean_vols_f: Dict[str, float] = {}
    clean_dds_f: Dict[str, float] = {}

    for sid in sleeve_names:
        cf = _b_match_closed_failure(sid, fam_map.get(sid, ""))
        drift_hit = _b_is_drift_blocked(sid, fam_map.get(sid, ""), ven_map.get(sid, ""))
        o4_hit = o4_freeze or (sid in o4_veto_set)

        r_dec = _b_try_dec(sleeve_returns.get(sid))
        v_raw = sleeve_vols.get(sid) if sleeve_vols is not None else Decimal("0.02")
        v_dec = _b_try_dec(v_raw)
        d_raw = sleeve_drawdowns.get(sid) if sleeve_drawdowns is not None else Decimal("0.0")
        d_dec = _b_try_dec(d_raw)

        bad_tel = (
            r_dec is None
            or r_dec <= Decimal("-1")
            or v_dec is None
            or v_dec <= _B_ZERO
            or d_dec is None
        )
        if bad_tel:
            invalid_sleeve_telemetry.append(sid)

        if cf is not None:
            closed_failure_excluded[sid] = cf
            eff_health[sid] = "QUARANTINED"
        elif drift_hit:
            drift_excluded.append(sid)
            eff_health[sid] = "QUARANTINED"
        elif o4_hit:
            o4_vetoed_applied.append(sid)
            eff_health[sid] = "QUARANTINED"
        elif bad_tel:
            eff_health[sid] = "QUARANTINED"
        else:
            eff_health[sid] = base_health.get(sid, True)

        clean_returns_f[sid] = float(r_dec) if (r_dec is not None and r_dec > Decimal("-1")) else float("nan")
        clean_vols_f[sid] = float(v_dec) if (v_dec is not None and v_dec > _B_ZERO) else float("nan")
        clean_dds_f[sid] = float(d_dec) if d_dec is not None else float("nan")

    # If global fail-closed or O4 global freeze triggered (and not risk reduction), zero all weights without corrupting router state
    if (fail_closed_reasons or o4_freeze) and not is_risk_reduction:
        final_w_dec: Dict[str, Decimal] = {sid: Decimal("0.000000") for sid in sleeve_names}
        halted = True
        halt_reason = (
            "O4_MANIPULATION_GLOBAL_FREEZE"
            if o4_freeze
            else fail_closed_reasons[0]
        )
        step_dict: Optional[Dict[str, Any]] = None
    else:
        step_res = eff_router.step(
            sleeve_returns=clean_returns_f,
            sleeve_vols=clean_vols_f,
            sleeve_drawdowns=clean_dds_f,
            regime_label=regime,
            sleeve_health=eff_health,
            bar_ts_ms=bar_ts_ms,
            arrival_ts_ms=eff_arrival,
            decision_ts_ms=eff_decision,
            bar_duration_ms=bar_duration_ms,
            live=False,
        )
        step_dict = step_res.to_dict()
        halted = bool(step_res.halted or r1_scale == Decimal("0.00"))
        halt_reason = step_res.halt_reason if step_res.halted else (r1_regime if r1_scale == Decimal("0.00") else None)
        final_w_dec = {}
        for sid in sleeve_names:
            if (
                sid in closed_failure_excluded
                or sid in drift_excluded
                or sid in o4_vetoed_applied
                or sid in invalid_sleeve_telemetry
                or halted
            ):
                final_w_dec[sid] = Decimal("0.000000")
            else:
                w_raw = Decimal(str(max(0.0, float(step_res.weights.get(sid, 0.0))))).quantize(
                    _B_Q6, rounding=ROUND_DOWN
                )
                final_w_dec[sid] = (w_raw * r1_scale).quantize(_B_Q6, rounding=ROUND_DOWN)

    # Exact Decimal weight conservation guarantee: sum(w_i) <= 1.000000
    gross_w = sum(final_w_dec.values(), _B_ZERO)
    if gross_w > _B_ONE:
        scale_down = _B_ONE / gross_w
        for sid in sleeve_names:
            final_w_dec[sid] = (final_w_dec[sid] * scale_down).quantize(_B_Q6, rounding=ROUND_DOWN)
        gross_w = sum(final_w_dec.values(), _B_ZERO)
    cash_w = (_B_ONE - gross_w).quantize(_B_Q6, rounding=ROUND_HALF_EVEN)

    prefix_body = {
        "domain": f"{SCHEMA_VERSION_V2}:PREFIX",
        "bar_ts_ms": bar_ts_ms if isinstance(bar_ts_ms, int) and not isinstance(bar_ts_ms, bool) else None,
        "regime": str(regime) if regime is not None else None,
        "r1_regime": r1_regime,
        "r1_scale": format(r1_scale, ".2f"),
        "halted": bool(halted),
        "weights": {sid: str(final_w_dec[sid]) for sid in sorted(sleeve_names)},
        "cash_reserve_weight": str(cash_w),
    }
    prefix_sha256 = hashlib.sha256(
        json.dumps(prefix_body, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    ).hexdigest()

    out: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION_V2,
        "execution_mode": EXECUTION_MODE,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "halted": bool(halted),
        "halt_reason": halt_reason,
        "fail_closed_triggered": bool(len(fail_closed_reasons) > 0),
        "fail_closed_reasons": list(fail_closed_reasons),
        "risk_reduction_exempt": bool(is_risk_reduction),
        "risk_reduction_allowed": True,
        "o4_global_freeze": bool(o4_freeze),
        "apex_self_defence_no_hold": bool(o4_freeze or len(o4_vetoed_applied) > 0),
        "o4_vetoed_sleeves": list(o4_vetoed_applied),
        "closed_failure_excluded": dict(closed_failure_excluded),
        "drift_excluded": list(drift_excluded),
        "invalid_sleeve_telemetry": list(invalid_sleeve_telemetry),
        "r1_box_stress_regime": r1_regime,
        "r1_box_stress_scale": format(r1_scale, ".2f"),
        "box_stress_bp": str(stress_dec) if stress_dec is not None else None,
        "weights": {sid: str(final_w_dec[sid]) for sid in sleeve_names},
        "gross_weight": str(gross_w.quantize(_B_Q6, rounding=ROUND_HALF_EVEN)),
        "cash_reserve_weight": str(cash_w),
        "weight_conserved": bool(gross_w <= _B_ONE and (gross_w + cash_w) == _B_ONE),
        "bandit_step": step_dict,
        "prefix_sha256": prefix_sha256,
    }
    out["snapshot_sha256"] = hashlib.sha256(
        json.dumps(out, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    ).hexdigest()
    json.dumps(out, allow_nan=False)
    return out


def prove_bandit_safety_overlays_causality(
    step_stream: Sequence[Mapping[str, Any]],
    *,
    cutoff_idx: Optional[int] = None,
    seed: int = 20261129,
    live: bool = False,
) -> Dict[str, Any]:
    """Prove bit-for-bit prefix_sha256 invariance of stateful `route_bandit_with_safety_overlays`
    when all bars strictly > cutoff_idx are mutated and shuffled."""
    enforce_paper_shadow_only(live=live)
    steps = [dict(s) for s in step_stream]
    if len(steps) < 4:
        raise ValueError("Need at least 4 steps in step_stream for causality proof")
    cut = (len(steps) // 2) if cutoff_idx is None else int(cutoff_idx)
    if isinstance(cut, bool) or not (1 <= cut < len(steps) - 1):
        raise ValueError(f"cutoff_idx must lie in [1, {len(steps) - 2}], got {cutoff_idx!r}")

    sleeve_names = tuple(str(k).strip() for k in steps[0]["sleeve_returns"].keys())
    rng = random.Random(int(seed))
    mutated = list(steps[: cut + 1])
    for row in steps[cut + 1 :]:
        m = dict(row)
        m["sleeve_returns"] = {
            sid: round(rng.uniform(-0.04, 0.04), 6) for sid in sleeve_names
        }
        m["box_stress_bp"] = Decimal(str(round(rng.uniform(20.0, 160.0), 2)))
        mutated.append(m)

    def _run_stream(seq: Sequence[Mapping[str, Any]]) -> Tuple[str, str]:
        n_s = len(sleeve_names)
        rtr = OnlineBanditMetaRouter(
            sleeve_names=sleeve_names,
            config=BanditRouterConfig(
                w_min=min(0.02, 0.5 / max(n_s, 1)),
                w_max=max(0.25, 1.0 / max(n_s, 1)),
                min_enb=min(5.0, float(n_s)),
            ),
        )
        hashes: List[str] = []
        for row in seq:
            res = route_bandit_with_safety_overlays(
                router=rtr,
                sleeve_returns=row["sleeve_returns"],
                regime=row.get("regime", REGIME_CALM_CARRY),
                bar_ts_ms=row["bar_ts_ms"],
                arrival_ts_ms=row.get("arrival_ts_ms"),
                decision_ts_ms=row.get("decision_ts_ms"),
                sleeve_vols=row.get("sleeve_vols"),
                sleeve_drawdowns=row.get("sleeve_drawdowns"),
                sleeve_health=row.get("sleeve_health"),
                sleeve_families=row.get("sleeve_families"),
                sleeve_venues=row.get("sleeve_venues"),
                o4_vetoed_sleeves=row.get("o4_vetoed_sleeves", ()),
                o4_global_freeze=bool(row.get("o4_global_freeze", False)),
                box_stress_bp=row.get("box_stress_bp", Decimal("35")),
                btc_below_ma200=bool(row.get("btc_below_ma200", False)),
                portfolio_drawdown_pct=row.get("portfolio_drawdown_pct", Decimal("0")),
                live=False,
            )
            hashes.append(str(res["prefix_sha256"]))
        pref_h = hashlib.sha256(
            json.dumps(hashes[: cut + 1], separators=(",", ":"), allow_nan=False).encode("utf-8")
        ).hexdigest()
        full_h = hashlib.sha256(
            json.dumps(hashes, separators=(",", ":"), allow_nan=False).encode("utf-8")
        ).hexdigest()
        return pref_h, full_h

    pref_before, full_before = _run_stream(steps)
    pref_after, full_after = _run_stream(mutated)
    out = {
        "passed": bool(hmac.compare_digest(pref_before, pref_after)),
        "cutoff_idx": int(cut),
        "checked_prefix_steps": int(cut + 1),
        "prefix_sha256_before": pref_before,
        "prefix_sha256_after": pref_after,
        "full_sha256_before": full_before,
        "full_sha256_after": full_after,
        "future_mutation_detected": not hmac.compare_digest(full_before, full_after),
    }
    json.dumps(out, allow_nan=False)
    return out


__all__ = [
    "ADVISORY_ONLY",
    "BANDIT_BOX_STRESS_CRISIS_BP",
    "BANDIT_BOX_STRESS_CUT_BP",
    "BANDIT_CLOSED_FAILURE_FAMILIES",
    "BANDIT_DD_HALT_PCT",
    "BANDIT_DRIFT_BLOCKLIST",
    "BANDIT_DRIFT_PROGRAM_ID",
    "BanditRouterConfig",
    "BanditSleeveSpec",
    "BanditStepResult",
    "CANDIDATE_STATUS",
    "CrisisScenario",
    "DAYS_PER_YEAR",
    "DEFAULT_AUM_TIERS_USD",
    "DEFAULT_BANDIT_SLEEVES",
    "DEFAULT_COST_MULTIPLIERS",
    "DEFAULT_STARTING_CAPITAL_USD",
    "DEFAULT_VOL_TARGETS",
    "EXECUTION_MODE",
    "FIRM_REGISTRY_TRIALS",
    "FIRM_SR_SD",
    "LIVE_ORDER_CAPABLE",
    "OnlineBanditMetaRouter",
    "PAPER_SHADOW_ONLY",
    "REGIME_CALM_CARRY",
    "REGIME_CRISIS_CONTAGION",
    "REGIME_FAIL_CLOSED_HALT",
    "REGIME_HIGH_VOL_STRESS",
    "REGIME_TRENDING_MOMENTUM",
    "SCHEMA_VERSION_V2",
    "SEVEN_CRISIS_SCENARIOS",
    "SUPPORTED_REGIMES",
    "build_bandit_router_summary",
    "build_default_regime_priors",
    "build_synthetic_regime_panel",
    "compute_aum_capacity_scaling",
    "compute_cscv_pbo",
    "compute_portfolio_stats",
    "compute_psr_dsr",
    "compute_weight_enb",
    "dumps_strict_json",
    "enforce_paper_shadow_only",
    "live_order_capable",
    "project_simplex_bounded",
    "prove_bandit_safety_overlays_causality",
    "route_bandit_with_safety_overlays",
    "run_cost_stress_ladder",
    "run_lookahead_shuffling_test",
    "run_purged_walk_forward_oos",
    "run_seven_crisis_stress",
    "simulate_bandit_vs_static_equal_weight",
    "to_json_safe",
]
