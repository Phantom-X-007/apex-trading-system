"""APEX Wave 15 System Engine #3 — Total-System Master Orchestrator (All 12 Alpha + Non-Alpha Pillars).

================================================================================
FORMAL MATHEMATICAL SPECIFICATION (docs/GROUND_TRUTH.md §0, §1, §2, §4, §5, §6)
================================================================================

1. Identity, Provenance & Constitutional Safety Boundaries
   - Engine ID              : `APEX_WAVE15_TOTAL_SYSTEM_ORCHESTRATOR`
   - Execution Mode         : `PAPER_SHADOW_ONLY` (hard-locked)
   - Live Order Authority   : `LIVE_ORDER_CAPABLE = False` (passing `live=True`
                              to any public entrypoint raises `PermissionError`)
   - Research Registration  : `CANDIDATE_STATUS = "UNREGISTERED_RESEARCH_CANDIDATE"`
                              (`docs/HL_EDGE.md` and `apex/trials.py` untouched)
   - Fee Schedule Status    : `FEE_SCHEDULE_VERIFIED = False` (venue base tiers
                              per `apex/venue_profiles.py` & `GROUND_TRUTH.md` §1)
   - Advisory / Provenance  : `ADVISORY_ONLY = True`, `OFFLINE_CERTIFICATION_PREVIEW`
   - Runtime Purity         : 100% pure Python standard library ONLY (`math`,
                              `decimal`, `statistics`, `hashlib`, `json`,
                              `itertools`, `random`, `dataclasses`, `typing`).
                              Zero third-party imports, zero network calls,
                              zero disk I/O, zero wall-clock (`datetime.now()`)
                              reads, zero signing or secret access, strict
                              RFC-8259 JSON (`allow_nan=False`, `-0.0 -> 0.0`).
   - Exact Monetary Math    : All treasury/capital/NAV accounting uses exact
                              `decimal.Decimal` (`ROUND_HALF_UP` to `$0.01`,
                              `ROUND_DOWN` for put-hedge funding surplus caps)
                              with cent-exact conservation:
                                  NAV_T - NAV_0 == sum_{t=1..T} net_pnl_usd_t.

2. Time Labels, Causal Availability & Sign Conventions
   - Time zone: naive UTC daily bars cut at `00:00 UTC`.
   - Open-labelled bar availability: bar labelled `bar_open_ts_ms` (`event_ts_ms`,
     00:00 UTC) closes at `bar_close_ts_ms = bar_open_ts_ms + 86_400_000 ms` and
     arrives strictly after close at `arrival_ts_ms >= bar_close_ts_ms`.
   - Strictly causal evaluation: every bar requires explicit clock validation
     (`bar_open_ts_ms > prior`, `bar_close_ts_ms >= bar_open_ts_ms`,
     `arrival_ts_ms >= bar_close_ts_ms`, `arrival_ts_ms <= decision_ts_ms`, and
     age `<= 48h` / `172_800_000 ms`, `GROUND_TRUTH.md` §2) AND raw per-bar
     telemetry validation (rejecting `bool`, `None`, `NaN`, `±Inf`) BEFORE any
     settlement or allocator update. Any violation fails closed (`FAIL_CLOSED_HALT`),
     books zero P&L, and excludes the bar from allocator/bandit history.
   - Sign conventions:
       * Positive funding rate = longs pay shorts (`rate * notional`).
       * Cross-venue funding normalization:
             annualized_rate = rate_interval * (24 / interval_h) * 365
         across `1h` (Hyperliquid), `4h` (select Binance/OKX), and `8h` (CEX
         default). Raw rates across different intervals are never compared.
       * Loss variable for VaR / CVaR: `L_t = -r_t` (positive loss), obeying
         Acerbi-Tasche discrete monotonicity `VaR_a <= CVaR_a`.

3. Unified 12-Pillar Total-System Architecture (3-Layer Portfolio-Margin Treasury)
   Unifies ALL 12 institutional profit engines (non-alpha infrastructure, market
   making, atomic on-chain, yield collateral, options convexity, AND alpha/arb
   stacks) under one `$200,000 -> $250,000,000` portfolio-margin framework:

   [Layer 1 — Yield Collateral Base (Non-Alpha Treasury Floor)]
     1. `yield_collateral_base`     Tokenized T-Bills (BUIDL/USDY) + hedged yield
                                    collateral + liquid USDC buffer; strict 0.90
                                    LTV haircut & instant depeg guard.

   [Layer 2 — Delta-Neutral MM, HFT Rebates, Carry/Basis, Swaps & Atomic Infra]
     2. `intafaced_house_mm`        Avellaneda-Stoikov house market-making spread
                                    + SLA fees on Intafaced Exchange (non-dir).
     3. `maker_rebate_queue_hft`    Post-only cross-venue maker-rebate + queue
                                    spread harvester with VPIN/Hawkes cancel shield.
     5. `cross_venue_funding_basis` Multi-venue CEX/DEX 1h/4h/8h normalized
                                    funding & term-structure basis arbitrage.
     7. `oracle_mark_backstop_arb`  Mark-vs-Oracle dislocation & HLP-style forced
                                    liquidation backstop (convex crisis alpha!).
     8. `onchain_atomic_mev_keeper` Flashloan + HyperEVM + Solana Jito + DeFi
                                    Liquidation Keeper + Intent/RFQ Solver + CLMM LP.
    10. `implied_funding_swaps`     Pendle PT/YT & Boros fixed-vs-floating
                                    funding swap yield lock-in.
    12. `kalman_ecosystem_pairs`    Adaptive 2-state Kalman dynamic hedge-ratio
                                    crypto ecosystem statistical arbitrage pairs.

   [Layer 3 — Tactical Perp Alpha, Breadth, HIP-3 Parity & SVI Crash Convexity]
     4. `hl_core_perp_carry_trend`  Proven HL carry + unlock + breakout/trend
                                    sleeves (`hl_core`, `bayes_band`, `core_turbo_30`).
     6. `svi_options_tail_hedge`    Gatheral SVI 25-delta skew arb + funding-
                                    financed OTM put crash convexity (<= 25% of
                                    realized positive funding surplus, $0 borrow).
     9. `hip3_weekend_gap_arb`      Hyperliquid 24/7 `XYZ` equity/commodity
                                    weekend gap & `MSTR/COIN`-vs-`BTC` parity.
    11. `intraday_breadth_mtf`      `5m/15m/1h` Grinold high-breadth breakout +
                                    cross-asset lead-lag + funding-clock reversion.

   Governance disclosure (`GROUND_TRUTH.md` §1.1 & §4): Hyperliquid live mainnet
   currently refuses exchange-level portfolio margin (`mainnet.py:73-75`), and
   independent venues cannot cross-net margin without prime-brokerage/tri-party
   custody. Unverified cross-venue margin discounts and unverified Layer 1/2
   financing discounts are therefore STRICTLY DISABLED: positions enforce
   undiscounted aggregate standalone margin utilization (`<= max_margin_util`,
   default `<= 80%`, constitutional ceiling `<= 90%`) and per-venue exposure caps
   (`<= 35%` per venue) unless explicit verified same-venue matched offset proofs
   are supplied.

4. Pairwise 12x12 Correlation Model & Crisis Correlation Convergence
   Constructed from an exact multi-factor covariance structure:
       R = B B^T + diag(1 - ||b_i||^2),   ||b_i||^2 <= 0.88
   guaranteeing exact symmetry (`R = R^T`), exact unit diagonal (`R_ii = 1`),
   and strict positive definiteness (`lambda_min >= 0.12 > 0`, exact Cholesky):
   - Normal Regime (`stress_mode = False`):
     6 orthogonal economic factors produce low cross-pillar correlation
     (average off-diagonal ~0.10, Meucci ENB ~7.5–9.5 / 12).
   - Crisis Regime (`stress_mode = True` — Correlation Convergence):
     A dominant contagion/liquidity factor drives pairwise correlations across
     the 8 directional/carry/spread/MM pillars to `0.75–0.85`, while convex
     crisis-offset pillars flip genuinely negative against the crowded cluster:
       * `svi_options_tail_hedge`    : rho ~ -0.60 to -0.66 vs crowded cluster
       * `oracle_mark_backstop_arb`  : rho ~ -0.46 to -0.52 vs crowded cluster
       * `onchain_atomic_mev_keeper` : rho ~ -0.28 to -0.35 vs crowded cluster
     and positively correlated with each other during forced-liquidation spikes.

5. Causal Allocation, Online Bandit Tilt & Dynamic Regime-Vol Ratchet
   At each bar `t` using strictly `<= t` data:
   - Causal trailing shrunk covariance `Sigma_t` (`shrinkage = 0.20`, `L = 45`).
   - Correlation-cluster inverse-volatility risk parity base:
         w_rp,i proportional to 1 / (sigma_i * sum_j max(0, rho_ij))
   - Causal exponentially-weighted online bandit tilt (decay `0.94`, shrunk
     risk-adjusted z-score bounded in `[0.70, 1.38]`): tilts smoothly toward
     pillars with verified trailing risk-adjusted persistence without overfitting.
   - VPIN / Hawkes Cancel Shield: when `vpin_score > 0.65` or `hawkes_score > 0.65`,
     throttles toxic-flow-exposed MM/HFT pillars (`intafaced_house_mm`,
     `maker_rebate_queue_hft`) and shifts risk budget to dislocation/convexity.
   - Hard Polytope Projection:
         0 <= u_i <= single_pillar_cap (0.20)
         sum_{i in venue V} u_i <= single_venue_cap (0.35)
         |{i : u_i >= 0.01}| >= 6
   - Volatility Targeting & 5 Compounding Profiles:
         LP_10V                : 10% target vol, gross [1.2x, 2.0x]
         BALANCED_20V          : 20% target vol, gross [1.8x, 3.0x]
         PROP_35V              : 35% target vol, gross [2.8x, 5.0x]
         MAX_PROP_50V          : 50% target vol, gross [4.0x, 7.0x] (Half-Kelly)
         DYNAMIC_RATCHET_TOTAL : regime-vol ratchet (12%–40% target vol) +
                                 online bandit + 3-layer margin recycling +
                                 SVI funding-financed crash puts + smooth DD brake
   - Risk-Reduction Safety (`GROUND_TRUTH.md` §4): de-risking under stress,
     contagion, margin breach, or drawdown is NEVER blocked by deadbands.

6. Execution Realism, Live-Deployment Haircut & Almgren-Chriss Capacity Scaling
   - No-mid-fill execution on drifted positions: rebalance turnover is measured
     against marked drifted weights `|w_target - w_drifted|` where
     `w_drifted = w_prev * (1 + r_i) / (1 + r_p)`, paying explicit
     `(half_spread_bp + fee_bp + slippage_bp) * cost_mult` per side.
   - Honest Live-Deployment Haircut: explicit pillar-specific real-world alpha
     haircut (`10%–32%`) reflecting implementation shortfall, venue latency,
     queue-position decay, and partial fills (`0.84–0.98` fill efficiency).
   - Per-Period Almgren-Chriss Square-Root Impact (`Y_temp = 0.50`, `Y_perm = 0.20`,
     combined `Y = 0.70`, zero unbooked baseline add-back):
         q_{t,i}        = |w_{t,i}| * (T_i / 365) + |w_{t,i} - w_{t-1,i}|
         C_impact       = 365 * sum_i Y * sigma_{d,i} * mean_t(q_{t,i}^1.5) / sqrt(ADV_i)
         r_net(A)       = r_base - C_impact * sqrt(A)
         A_breakeven    = ((r_base - 1.0 * sigma_ann) / C_impact)^2   (SR_net = 1.0)
         A_zero_alpha   = (r_base / C_impact)^2                       (r_net  = 0.0)
         A_opt_profit   = (2 * r_base / (3 * C_impact))^2 = (4/9) * A_zero_alpha
     solving the exact optimal AUM maximizing annual net dollar profit `A * r_net(A)`.

7. Kelly Variance-Drag & Founder `1%/day` (`+3,678%/yr`) Gap Honesty
   In continuous time, geometric growth is bounded by:
       g(sigma) = SR * sigma - 0.5 * sigma^2 - kurtosis_tail_drag
   with full-Kelly upper bound `g* = 0.5 * SR^2` at `sigma* = SR` (uninvestable
   drawdowns & margin liquidation) and Half-Kelly `g_half = 0.375 * SR^2`.
   Compounding `1.00%/day` every day (`+3,678.34%/yr`, `g = 3.6319/yr`) at an
   exchange-survivable `50%` vol cap would require a post-cost, post-haircut
   Sharpe of `SR >= 7.51` — mathematically impossible at institutional scale
   under Almgren-Chriss capacity limits. This engine reports exact achieved
   compounding, exact gap to `1%/day`, and exact Kelly + capacity bounds honestly.
================================================================================
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_DOWN, ROUND_HALF_UP
import hashlib
import hmac
import importlib
import itertools
import json
import math
import random
import re
import statistics
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union
from apex.trials import REGISTRY_TRIALS

# ---------------------------------------------------------------------------
# Constitutional Safety & Research Governance Constants
# ---------------------------------------------------------------------------
ENGINE_ID: str = "APEX_WAVE15_TOTAL_SYSTEM_ORCHESTRATOR"
ENGINE_VERSION: str = "15.5.0"
PAPER_SHADOW_ONLY: bool = True
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
LIVE_ORDER_CAPABLE: bool = False
ORCHESTRATOR_MATRIX_SCHEMA: str = "apex.total_system_orchestrator.v1"
CANDIDATE_STATUS: str = "UNREGISTERED_RESEARCH_CANDIDATE"
FEE_SCHEDULE_VERIFIED: bool = False
ADVISORY_ONLY: bool = True
PROVENANCE_TIER: str = "OFFLINE_CERTIFICATION_PREVIEW"
MARGIN_OFFSET_PROOF_SCHEMA: str = "APEX_VENUE_MARGIN_OFFSET_PROOF_V1"

MAX_CONSTITUTIONAL_PILLAR_CAP: float = 0.20
MAX_CONSTITUTIONAL_VENUE_CAP: float = 0.35
MAX_CONSTITUTIONAL_MARGIN_UTIL: float = 0.90

FIRM_REGISTRY_TRIALS: int = REGISTRY_TRIALS  # Read-only mirror of apex/trials.py REGISTRY_TRIALS
FIRM_SR_SD: float = 0.91         # docs/GROUND_TRUTH.md §5
EULER_GAMMA: float = 0.5772156649015329
DAYS_PER_YEAR: int = 365
DAY_MS: int = 86_400_000
MAX_DATA_AGE_MS: int = 172_800_000  # 48h daily target freshness limit (GROUND_TRUTH.md §2)

DEFAULT_STARTING_CAPITAL_USD: Decimal = Decimal("200000.00")
_CENT: Decimal = Decimal("0.01")
_DEC_ZERO: Decimal = Decimal("0.00")
_DEC_ONE: Decimal = Decimal("1")
_DEC_PUT_BUDGET_CAP: Decimal = Decimal("0.25")    # <= 25% of settled positive funding surplus
_DEC_PUT_PREMIUM_RATE: Decimal = Decimal("0.05")  # 30-day ~10%-OTM put costs 5% of notional (20x notional/$1)
_DEC_PUT_OTM_FRAC: Decimal = Decimal("0.10")      # 10%-OTM strike (K = 0.90 * S)
PUT_TENOR_DAYS: int = 30
PUT_EXERCISE_CRASH_THRESHOLD: float = -0.08       # Monetize held put contracts on <= -8% BTC crash bar

FOUNDER_TARGET_DAILY_GEO: float = 0.01  # 1.00%/day benchmark
FOUNDER_TARGET_ANNUAL_CAGR: float = (1.0 + FOUNDER_TARGET_DAILY_GEO) ** DAYS_PER_YEAR - 1.0
FOUNDER_TARGET_LOG_ANNUAL: float = DAYS_PER_YEAR * math.log(1.0 + FOUNDER_TARGET_DAILY_GEO)

DEFAULT_AUM_TIERS_USD: Tuple[float, ...] = (
    100_000.0,
    200_000.0,
    1_000_000.0,
    5_000_000.0,
    10_000_000.0,
    25_000_000.0,
    50_000_000.0,
    100_000_000.0,
    250_000_000.0,
)
DEFAULT_COST_MULTIPLIERS: Tuple[float, ...] = (1.0, 1.5, 2.0, 3.0)
IMPACT_Y_TEMP: float = 0.50
IMPACT_Y_PERM: float = 0.20
IMPACT_Y_TOTAL: float = IMPACT_Y_TEMP + IMPACT_Y_PERM

REGIME_CALM_CARRY: str = "CALM_CARRY"
REGIME_TRENDING_MOMENTUM: str = "TRENDING_MOMENTUM"
REGIME_HIGH_VOL_STRESS: str = "HIGH_VOL_STRESS"
REGIME_CRISIS_CONTAGION: str = "CRISIS_CONTAGION"
REGIME_FAIL_CLOSED_HALT: str = "FAIL_CLOSED_HALT"

VALID_ACTIVE_REGIMES: frozenset[str] = frozenset({
    REGIME_CALM_CARRY,
    REGIME_TRENDING_MOMENTUM,
    REGIME_HIGH_VOL_STRESS,
    REGIME_CRISIS_CONTAGION,
})

PILLAR_IDS: Tuple[str, ...] = (
    "yield_collateral_base",
    "intafaced_house_mm",
    "maker_rebate_queue_hft",
    "hl_core_perp_carry_trend",
    "cross_venue_funding_basis",
    "svi_options_tail_hedge",
    "oracle_mark_backstop_arb",
    "onchain_atomic_mev_keeper",
    "hip3_weekend_gap_arb",
    "implied_funding_swaps",
    "intraday_breadth_mtf",
    "kalman_ecosystem_pairs",
)

# Directional / carry / spread / liquidity cluster that converges to rho >= 0.75 in crashes
CROWDED_RISK_CLUSTER_IDS: Tuple[str, ...] = (
    "intafaced_house_mm",
    "maker_rebate_queue_hft",
    "hl_core_perp_carry_trend",
    "cross_venue_funding_basis",
    "hip3_weekend_gap_arb",
    "implied_funding_swaps",
    "intraday_breadth_mtf",
    "kalman_ecosystem_pairs",
)

CONVEX_CRISIS_OFFSET_IDS: Tuple[str, ...] = (
    "svi_options_tail_hedge",
    "oracle_mark_backstop_arb",
    "onchain_atomic_mev_keeper",
)

VOL_PROFILE_IDS: Tuple[str, ...] = (
    "LP_10V",
    "BALANCED_20V",
    "PROP_35V",
    "MAX_PROP_50V",
    "DYNAMIC_RATCHET_TOTAL",
)

CANONICAL_CRISIS_IDS: Tuple[str, ...] = (
    "black_thursday_2020",
    "may_2021_liquidation_crash",
    "luna_ust_contagion_2022",
    "ftx_venue_insolvency_2022",
    "usdc_depeg_2023",
    "yen_carry_shock_2024",
    "hl_adl_cascade_2025",
)

_STD_NORM = statistics.NormalDist(0.0, 1.0)
_EPS: float = 1e-12
_MAX_FINITE_RATIO: float = 100.0


# ---------------------------------------------------------------------------
# Constitutional Fail-Closed Guards & Strict RFC-8259 JSON Helpers
# ---------------------------------------------------------------------------
def guard_paper_shadow_only(live: bool = False) -> None:
    """Fail-closed live-execution boundary guard (`PAPER_SHADOW_ONLY`)."""
    if live is not False:
        raise PermissionError(
            "PAPER_SHADOW_ONLY: live order execution is strictly forbidden "
            "(LIVE_ORDER_CAPABLE=False, CANDIDATE_STATUS=UNREGISTERED_RESEARCH_CANDIDATE, "
            "FEE_SCHEDULE_VERIFIED=False)."
        )


def _is_finite_number(val: Any) -> bool:
    t = type(val)
    if t is float:
        return math.isfinite(val)
    if t is int:
        return True
    if t is bool or val is None:
        return False
    if t is Decimal:
        return val.is_finite()
    if isinstance(val, bool):
        return False
    if isinstance(val, Decimal):
        return val.is_finite()
    try:
        return math.isfinite(float(val))
    except (TypeError, ValueError):
        return False


def _ensure_finite_float(val: Any, name: str) -> float:
    if not _is_finite_number(val):
        raise ValueError(f"{name} must be a finite real number (not bool/NaN/Inf), got {val!r}")
    out = float(val)
    return 0.0 if abs(out) < 1e-15 else out


def _clean_float(val: float, digits: Optional[int] = None) -> float:
    x = _ensure_finite_float(val, "float")
    if digits is not None:
        x = round(x, digits)
        if abs(x) < 1e-15:
            x = 0.0
    return x


def _to_decimal_cents(value: Union[Decimal, int, float, str], *, rounding: str = ROUND_HALF_UP) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"monetary value must be finite numeric, got {value!r}")
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError(f"non-finite Decimal: {value!r}")
        dec = value
    elif isinstance(value, int):
        dec = Decimal(value)
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"non-finite float: {value!r}")
        dec = Decimal(repr(value))
    elif isinstance(value, str):
        dec = Decimal(value.strip())
        if not dec.is_finite():
            raise ValueError(f"non-finite decimal string: {value!r}")
    else:
        raise ValueError(f"unsupported monetary type: {type(value).__name__}")
    q = dec.quantize(_CENT, rounding=rounding)
    return _DEC_ZERO if q == 0 else q


def _to_decimal_exact(value: Union[Decimal, int, float, str]) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"decimal value must be finite numeric, got {value!r}")
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError(f"non-finite Decimal: {value!r}")
        return value
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"non-finite float: {value!r}")
        return Decimal(repr(value))
    dec = Decimal(str(value).strip())
    if not dec.is_finite():
        raise ValueError(f"non-finite Decimal string: {value!r}")
    return dec


def _is_valid_ts_ms(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool) and val >= 0


def _validate_bar_clock(
    *,
    bar_open_ts_ms: Any,
    bar_close_ts_ms: Any,
    arrival_ts_ms: Any,
    decision_ts_ms: Any,
    prior_bar_open_ts_ms: Optional[int] = None,
    prior_decision_ts_ms: Optional[int] = None,
    max_data_age_ms: int = MAX_DATA_AGE_MS,
) -> Tuple[bool, str]:
    """Validate strictly causal bar timestamps and monotonic decision clock before settlement or allocator ingestion."""
    if not _is_valid_ts_ms(bar_open_ts_ms):
        return False, f"missing_or_invalid_bar_open_ts_ms:{bar_open_ts_ms!r}"
    if not _is_valid_ts_ms(bar_close_ts_ms):
        return False, f"missing_or_invalid_bar_close_ts_ms:{bar_close_ts_ms!r}"
    if not _is_valid_ts_ms(arrival_ts_ms):
        return False, f"missing_or_invalid_arrival_ts_ms:{arrival_ts_ms!r}"
    if not _is_valid_ts_ms(decision_ts_ms):
        return False, f"missing_or_invalid_decision_ts_ms:{decision_ts_ms!r}"
    if prior_bar_open_ts_ms is not None:
        if not _is_valid_ts_ms(prior_bar_open_ts_ms):
            return False, f"invalid_prior_bar_open_ts_ms:{prior_bar_open_ts_ms!r}"
        if bar_open_ts_ms <= prior_bar_open_ts_ms:
            return False, (
                f"non_monotonic_or_duplicate_bar_open_ts_ms:"
                f"{bar_open_ts_ms}<={prior_bar_open_ts_ms}"
            )
    if prior_decision_ts_ms is not None:
        if not _is_valid_ts_ms(prior_decision_ts_ms):
            return False, f"invalid_prior_decision_ts_ms:{prior_decision_ts_ms!r}"
        if decision_ts_ms <= prior_decision_ts_ms:
            return False, (
                f"non_monotonic_or_duplicate_decision_ts_ms:"
                f"{decision_ts_ms}<={prior_decision_ts_ms}"
            )
    if bar_close_ts_ms < bar_open_ts_ms:
        return False, f"bar_close_before_bar_open:{bar_close_ts_ms}<{bar_open_ts_ms}"
    if arrival_ts_ms < bar_close_ts_ms:
        return False, f"arrival_before_bar_close:{arrival_ts_ms}<{bar_close_ts_ms}"
    if arrival_ts_ms > decision_ts_ms:
        return False, f"unarrived_bar_after_decision_ts:{arrival_ts_ms}>{decision_ts_ms}"
    age_from_close = decision_ts_ms - bar_close_ts_ms
    age_from_arrival = decision_ts_ms - arrival_ts_ms
    if age_from_close > max_data_age_ms or age_from_arrival > max_data_age_ms:
        return False, (
            f"stale_bar_exceeds_max_age_ms:"
            f"close_age={age_from_close},arrival_age={age_from_arrival},max={max_data_age_ms}"
        )
    return True, ""


def to_json_safe(obj: Any) -> Any:
    """Recursively sanitize to strict RFC-8259 JSON primitives (rejects NaN/Inf, preserves exact Decimal)."""
    if obj is None or isinstance(obj, bool):
        return obj
    if isinstance(obj, int):
        return obj
    if isinstance(obj, Decimal):
        if not obj.is_finite():
            raise ValueError(f"non-finite Decimal in JSON payload: {obj!r}")
        if obj.is_zero():
            exp = obj.as_tuple().exponent
            if isinstance(exp, int) and -12 <= exp < 0:
                return "0." + ("0" * (-exp))
            return "0"
        tup = obj.as_tuple()
        exp = tup.exponent
        if isinstance(exp, int) and -18 <= exp <= 18 and (len(tup.digits) + abs(exp)) <= 50:
            return format(obj, "f")
        return str(obj)
    if isinstance(obj, float):
        if not math.isfinite(obj):
            raise ValueError(f"non-finite float in JSON payload: {obj!r}")
        return 0.0 if abs(obj) < 1e-15 else obj
    if isinstance(obj, str):
        return obj
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        return to_json_safe(obj.to_dict())
    if isinstance(obj, Mapping):
        return {str(k): to_json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [to_json_safe(v) for v in obj]
    raise TypeError(f"unsupported type for strict JSON serialization: {type(obj).__name__}")


def dumps_strict_json(obj: Any, *, indent: Optional[int] = None) -> str:
    """Serialize strictly to RFC-8259 JSON (`allow_nan=False`)."""
    clean = to_json_safe(obj)
    if indent is None:
        return json.dumps(clean, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    return json.dumps(clean, sort_keys=True, indent=indent, ensure_ascii=True, allow_nan=False)


# ---------------------------------------------------------------------------
# Dataclass Specifications: 12 Pillars, 5 Vol Profiles, 7 Crises, Context
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class PillarSpec:
    """Immutable specification for one of APEX's 12 total-system profit pillars."""

    pillar_id: str
    display_name: str
    pillar_type: str               # "non_alpha_infra" | "alpha_arb" | "convex_hedge"
    margin_layer: str              # "layer1_collateral" | "layer2_delta_neutral" | "layer3_tactical_convex"
    primary_venue: str             # Venue bucket for <=35% concentration cap
    venues: Tuple[str, ...]
    funding_interval_h: int        # 1 (HL), 4, 8 (CEX), or 24 (T-bill/daily)
    source_modules: Tuple[str, ...]
    # Realistic pre-haircut research expectations & live-deployment reality
    gross_ann_return_ref: float    # Pre-haircut standalone 1x annualized return
    ann_vol_ref: float             # Standalone 1x annualized volatility
    live_haircut_frac: float       # Honest implementation shortfall / latency haircut
    fill_efficiency: float         # Expected partial-fill completion fraction in (0, 1]
    half_spread_bp: float          # Explicit one-way half bid-ask spread (bp, NO mid fills)
    fee_bp: float                  # Explicit one-way venue fee (bp, UNVERIFIED base tier)
    slippage_bp: float             # Explicit one-way market/execution slippage (bp)
    roundtrip_cost_bp: float       # Exact 2 * (half_spread_bp + fee_bp + slippage_bp), UNVERIFIED
    annual_turnover_ref: float     # Standalone 1x annual one-way turnover multiple
    effective_adv_usd: float       # Effective daily market liquidity for Almgren-Chriss
    asset_daily_vol: float         # Underlying daily price volatility for impact law
    margin_req_rate: float         # Standalone undiscounted venue-local margin rate per $1 gross notional
    delta_neutral_offset: float    # Max eligible offset ONLY if verified venue-local proof supplied [0, 1]
    vpin_sensitivity: float        # Adverse-selection exposure to toxic order flow [0, 1]
    hawkes_sensitivity: float      # Exposure to bursty liquidation order arrival [0, 1]
    generates_funding_surplus: bool
    regime_tilts: Mapping[str, float]
    # Structural 7-crisis stress sensitivities
    crisis_beta: float
    vol_convexity_payoff: float
    basis_sensitivity: float
    venue_concentration: float
    depeg_sensitivity: float
    adl_sensitivity: float
    liquidation_backstop_payoff: float
    fee_schedule_verified: bool = FEE_SCHEDULE_VERIFIED

    @property
    def oneway_cost_bp(self) -> float:
        return self.half_spread_bp + self.fee_bp + self.slippage_bp

    def to_dict(self) -> Dict[str, Any]:
        return to_json_safe({
            "pillar_id": self.pillar_id,
            "display_name": self.display_name,
            "pillar_type": self.pillar_type,
            "margin_layer": self.margin_layer,
            "primary_venue": self.primary_venue,
            "venues": list(self.venues),
            "funding_interval_h": int(self.funding_interval_h),
            "source_modules": list(self.source_modules),
            "gross_ann_return_ref": _clean_float(self.gross_ann_return_ref, 4),
            "ann_vol_ref": _clean_float(self.ann_vol_ref, 4),
            "live_haircut_frac": _clean_float(self.live_haircut_frac, 4),
            "fill_efficiency": _clean_float(self.fill_efficiency, 4),
            "half_spread_bp": _clean_float(self.half_spread_bp, 2),
            "fee_bp": _clean_float(self.fee_bp, 2),
            "slippage_bp": _clean_float(self.slippage_bp, 2),
            "oneway_cost_bp": _clean_float(self.oneway_cost_bp, 2),
            "roundtrip_cost_bp": _clean_float(self.roundtrip_cost_bp, 2),
            "annual_turnover_ref": _clean_float(self.annual_turnover_ref, 2),
            "effective_adv_usd": _clean_float(self.effective_adv_usd, 2),
            "margin_req_rate": _clean_float(self.margin_req_rate, 4),
            "delta_neutral_offset": _clean_float(self.delta_neutral_offset, 4),
            "fee_schedule_verified": bool(self.fee_schedule_verified),
        })


@dataclass(frozen=True)
class VolProfileSpec:
    """Institutional leverage / volatility compounding profile."""

    profile_id: str
    display_name: str
    target_vol_ann: float
    min_gross: float
    max_gross: float
    dd_soft_brake: float
    dd_hard_stop: float
    use_dynamic_ratchet: bool
    use_bandit_tilt: bool
    use_three_layer_margin: bool
    use_svi_put_boost: bool
    base_margin_offset_factor: float   # Unused without explicit verified venue-local offset proof
    financing_spread_ann: float        # Annual borrow/funding cost on excess gross > 1.0
    description: str

    def to_dict(self) -> Dict[str, Any]:
        return to_json_safe({
            "profile_id": self.profile_id,
            "display_name": self.display_name,
            "target_vol_ann": _clean_float(self.target_vol_ann, 4),
            "min_gross": _clean_float(self.min_gross, 2),
            "max_gross": _clean_float(self.max_gross, 2),
            "dd_soft_brake": _clean_float(self.dd_soft_brake, 4),
            "dd_hard_stop": _clean_float(self.dd_hard_stop, 4),
            "use_dynamic_ratchet": bool(self.use_dynamic_ratchet),
            "use_bandit_tilt": bool(self.use_bandit_tilt),
            "use_three_layer_margin": bool(self.use_three_layer_margin),
            "use_svi_put_boost": bool(self.use_svi_put_boost),
            "description": self.description,
        })


@dataclass(frozen=True)
class TotalSystemContextBar:
    """Strictly causal daily telemetry bar (open-labelled naive UTC 00:00).

    Clock invariants enforced prior to settlement and allocator updates:
      - `bar_open_ts_ms` (alias `event_ts_ms`) strictly monotonic unique (`>` prior)
      - `bar_close_ts_ms >= bar_open_ts_ms` (for daily bars: `bar_open_ts_ms + 86_400_000`)
      - `arrival_ts_ms >= bar_close_ts_ms`
      - `arrival_ts_ms <= decision_ts_ms`
      - `decision_ts_ms - bar_close_ts_ms <= 48h` (`MAX_DATA_AGE_MS`)
    """

    event_ts_ms: int
    arrival_ts_ms: int
    regime_label: str
    btc_ret: float
    realized_vol_ann: float
    hawkes_score: float       # [0, 1] bursty liquidation intensity
    vpin_score: float         # [0, 1] order-flow toxicity
    funding_surplus_rate: float  # Daily signed funding rate (positive = longs pay shorts)
    crisis_shock_intensity: float  # 0.0 normal, up to 1.0 severe crash bar
    bar_open_ts_ms: Optional[int] = None
    bar_close_ts_ms: Optional[int] = None
    decision_ts_ms: Optional[int] = None


@dataclass(frozen=True)
class CrisisScenarioSpec:
    """Canonical modeled crypto crisis stress specification (7 mandatory scenarios)."""

    scenario_id: str
    label: str
    date_label: str
    btc_shock: float
    corr_to_one_jump: float
    basis_dislocation_bp: float
    counterparty_haircut: float
    collateral_depeg: float
    adl_haircut: float
    vol_spike_mult: float
    cascade_flush_magnitude: float
    affected_venues: Tuple[str, ...]
    regime_triggered: str


def _build_12_pillar_catalog() -> Tuple[PillarSpec, ...]:
    """Construct the canonical 12-pillar APEX total-system catalog."""
    specs = (
        PillarSpec(
            pillar_id="yield_collateral_base",
            display_name="Layer 1 Tokenized T-Bill & Hedged Yield Collateral",
            pillar_type="non_alpha_infra",
            margin_layer="layer1_collateral",
            primary_venue="treasury_custody",
            venues=("treasury_custody", "hyperliquid", "deribit"),
            funding_interval_h=24,
            source_modules=("apex/desk/margin_yield_optimizer.py", "apex/alpha/lst_peg_yield_arb.py"),
            gross_ann_return_ref=0.055,
            ann_vol_ref=0.018,
            live_haircut_frac=0.10,
            fill_efficiency=0.99,
            half_spread_bp=0.50,
            fee_bp=0.50,
            slippage_bp=0.25,
            roundtrip_cost_bp=2.5,
            annual_turnover_ref=4.0,
            effective_adv_usd=2_500_000_000.0,
            asset_daily_vol=0.004,
            margin_req_rate=0.08,  # 92% LTV -> 8% collateral haircut
            delta_neutral_offset=0.90,
            vpin_sensitivity=0.00,
            hawkes_sensitivity=0.05,
            generates_funding_surplus=False,
            regime_tilts={
                REGIME_CALM_CARRY: 1.00,
                REGIME_TRENDING_MOMENTUM: 0.88,
                REGIME_HIGH_VOL_STRESS: 1.35,
                REGIME_CRISIS_CONTAGION: 1.65,
            },
            crisis_beta=0.02,
            vol_convexity_payoff=0.00,
            basis_sensitivity=0.05,
            venue_concentration=0.15,
            depeg_sensitivity=0.30,  # BUIDL/USDY/USDC reserve buffer mitigates SVB shock
            adl_sensitivity=0.00,
            liquidation_backstop_payoff=0.00,
        ),
        PillarSpec(
            pillar_id="intafaced_house_mm",
            display_name="Intafaced Exchange House Market-Making & SLA",
            pillar_type="non_alpha_infra",
            margin_layer="layer2_delta_neutral",
            primary_venue="intafaced",
            venues=("intafaced", "hyperliquid"),
            funding_interval_h=1,
            source_modules=("apex/desk/intafaced_mm_engine.py", "apex/desk/intafaced_adapter.py"),
            gross_ann_return_ref=0.235,
            ann_vol_ref=0.138,
            live_haircut_frac=0.24,
            fill_efficiency=0.92,
            half_spread_bp=0.75,
            fee_bp=0.50,
            slippage_bp=0.75,
            roundtrip_cost_bp=4.0,  # Maker-dominant spread capture + inventory hedge; UNVERIFIED
            annual_turnover_ref=58.0,
            effective_adv_usd=48_000_000.0,
            asset_daily_vol=0.036,
            margin_req_rate=0.15,
            delta_neutral_offset=0.68,
            vpin_sensitivity=0.78,
            hawkes_sensitivity=0.70,
            generates_funding_surplus=False,
            regime_tilts={
                REGIME_CALM_CARRY: 1.30,
                REGIME_TRENDING_MOMENTUM: 0.88,
                REGIME_HIGH_VOL_STRESS: 0.50,
                REGIME_CRISIS_CONTAGION: 0.30,
            },
            crisis_beta=0.16,
            vol_convexity_payoff=0.00,
            basis_sensitivity=0.24,
            venue_concentration=0.35,
            depeg_sensitivity=0.20,
            adl_sensitivity=0.16,
            liquidation_backstop_payoff=0.02,
        ),
        PillarSpec(
            pillar_id="maker_rebate_queue_hft",
            display_name="Cross-Venue Post-Only Maker Rebate & Queue HFT",
            pillar_type="non_alpha_infra",
            margin_layer="layer2_delta_neutral",
            primary_venue="cex_multi",
            venues=("binance", "okx", "bybit", "hyperliquid"),
            funding_interval_h=8,
            source_modules=("apex/strategies/carry_maker_bounded.py", "apex/strategies/microstructure_alpha.py"),
            gross_ann_return_ref=0.250,
            ann_vol_ref=0.148,
            live_haircut_frac=0.27,
            fill_efficiency=0.90,
            half_spread_bp=0.75,
            fee_bp=0.50,
            slippage_bp=1.00,
            roundtrip_cost_bp=4.5,  # Post-only + partial taker hedge; UNVERIFIED
            annual_turnover_ref=64.0,
            effective_adv_usd=65_000_000.0,
            asset_daily_vol=0.038,
            margin_req_rate=0.15,
            delta_neutral_offset=0.68,
            vpin_sensitivity=0.85,
            hawkes_sensitivity=0.80,
            generates_funding_surplus=False,
            regime_tilts={
                REGIME_CALM_CARRY: 1.25,
                REGIME_TRENDING_MOMENTUM: 0.90,
                REGIME_HIGH_VOL_STRESS: 0.45,
                REGIME_CRISIS_CONTAGION: 0.25,
            },
            crisis_beta=0.14,
            vol_convexity_payoff=0.00,
            basis_sensitivity=0.22,
            venue_concentration=0.30,
            depeg_sensitivity=0.18,
            adl_sensitivity=0.18,
            liquidation_backstop_payoff=0.01,
        ),
        PillarSpec(
            pillar_id="hl_core_perp_carry_trend",
            display_name="HL Core Perp Carry, Unlock & Trend (`hl_core`/`bayes_band`/`core_turbo_30`)",
            pillar_type="alpha_arb",
            margin_layer="layer3_tactical_convex",
            primary_venue="hyperliquid",
            venues=("hyperliquid",),
            funding_interval_h=1,
            source_modules=("apex/fund/hl_shadow.py", "apex/strategies/legacy_upgrade_synergies.py"),
            gross_ann_return_ref=0.245,
            ann_vol_ref=0.198,
            live_haircut_frac=0.22,
            fill_efficiency=0.95,
            half_spread_bp=1.50,  # Explicit half bid-ask spread (no mid fills)
            fee_bp=4.50,          # Hyperliquid base perp taker fee; UNVERIFIED
            slippage_bp=2.00,     # Top-10 liquidity slippage
            roundtrip_cost_bp=16.0,  # 2 * (1.5 half-spread + 4.5 taker + 2.0 slip); UNVERIFIED
            annual_turnover_ref=26.0,
            effective_adv_usd=650_000_000.0,
            asset_daily_vol=0.042,
            margin_req_rate=0.20,
            delta_neutral_offset=0.32,
            vpin_sensitivity=0.25,
            hawkes_sensitivity=0.35,
            generates_funding_surplus=True,
            regime_tilts={
                REGIME_CALM_CARRY: 1.20,
                REGIME_TRENDING_MOMENTUM: 1.38,
                REGIME_HIGH_VOL_STRESS: 0.60,
                REGIME_CRISIS_CONTAGION: 0.35,
            },
            crisis_beta=0.24,
            vol_convexity_payoff=0.00,
            basis_sensitivity=0.36,
            venue_concentration=0.35,
            depeg_sensitivity=0.28,
            adl_sensitivity=0.50,
            liquidation_backstop_payoff=0.00,
        ),
        PillarSpec(
            pillar_id="cross_venue_funding_basis",
            display_name="Cross-Venue CEX/DEX 1h/4h/8h Funding & Basis Arb",
            pillar_type="alpha_arb",
            margin_layer="layer2_delta_neutral",
            primary_venue="cex_multi",
            venues=("hyperliquid", "binance", "okx", "bybit", "deribit"),
            funding_interval_h=8,
            source_modules=("apex/strategies/cross_venue_arb.py", "apex/alpha/basis_term_structure_alpha.py"),
            gross_ann_return_ref=0.195,
            ann_vol_ref=0.128,
            live_haircut_frac=0.20,
            fill_efficiency=0.94,
            half_spread_bp=1.50,
            fee_bp=4.50,
            slippage_bp=2.00,
            roundtrip_cost_bp=16.0,  # Cross-venue half-spread + taker + slip; UNVERIFIED
            annual_turnover_ref=22.0,
            effective_adv_usd=800_000_000.0,
            asset_daily_vol=0.035,
            margin_req_rate=0.16,
            delta_neutral_offset=0.74,
            vpin_sensitivity=0.18,
            hawkes_sensitivity=0.25,
            generates_funding_surplus=True,
            regime_tilts={
                REGIME_CALM_CARRY: 1.30,
                REGIME_TRENDING_MOMENTUM: 1.05,
                REGIME_HIGH_VOL_STRESS: 0.70,
                REGIME_CRISIS_CONTAGION: 0.45,
            },
            crisis_beta=0.12,
            vol_convexity_payoff=0.00,
            basis_sensitivity=0.45,
            venue_concentration=0.32,
            depeg_sensitivity=0.28,
            adl_sensitivity=0.42,
            liquidation_backstop_payoff=0.00,
        ),
        PillarSpec(
            pillar_id="svi_options_tail_hedge",
            display_name="Gatheral SVI 25d Skew Arb & Funding-Financed OTM Put Hedge",
            pillar_type="convex_hedge",
            margin_layer="layer3_tactical_convex",
            primary_venue="deribit",
            venues=("deribit", "hyperliquid"),
            funding_interval_h=8,
            source_modules=("apex/options/vol_surface_tail_hedge.py", "apex/strategies/gamma_scalp_funding_arb.py"),
            gross_ann_return_ref=0.135,
            ann_vol_ref=0.158,
            live_haircut_frac=0.20,
            fill_efficiency=0.92,
            half_spread_bp=2.00,
            fee_bp=5.00,
            slippage_bp=1.00,
            roundtrip_cost_bp=16.0,  # Deribit 5/0 bp + explicit options half-spread + slip; UNVERIFIED
            annual_turnover_ref=16.0,
            effective_adv_usd=220_000_000.0,
            asset_daily_vol=0.045,
            margin_req_rate=0.18,
            delta_neutral_offset=0.55,
            vpin_sensitivity=0.05,
            hawkes_sensitivity=0.00,
            generates_funding_surplus=False,
            regime_tilts={
                REGIME_CALM_CARRY: 0.85,
                REGIME_TRENDING_MOMENTUM: 0.95,
                REGIME_HIGH_VOL_STRESS: 1.65,
                REGIME_CRISIS_CONTAGION: 2.15,
            },
            crisis_beta=-0.18,          # Convex OTM put appreciation in price crashes
            vol_convexity_payoff=0.22,  # Gatheral SVI wing + gamma convexity
            basis_sensitivity=0.06,
            venue_concentration=0.22,
            depeg_sensitivity=0.10,
            adl_sensitivity=0.06,
            liquidation_backstop_payoff=0.03,
        ),
        PillarSpec(
            pillar_id="oracle_mark_backstop_arb",
            display_name="Mark-vs-Oracle Dislocation & HLP Liquidation Backstop",
            pillar_type="convex_hedge",
            margin_layer="layer2_delta_neutral",
            primary_venue="hyperliquid",
            venues=("hyperliquid", "binance", "bybit"),
            funding_interval_h=1,
            source_modules=("apex/alpha/liquidation_cascade_rebound.py", "apex/strategies/liquidation_cascade.py"),
            gross_ann_return_ref=0.225,
            ann_vol_ref=0.168,
            live_haircut_frac=0.25,
            fill_efficiency=0.89,
            half_spread_bp=1.50,
            fee_bp=4.50,
            slippage_bp=2.00,
            roundtrip_cost_bp=16.0,
            annual_turnover_ref=34.0,
            effective_adv_usd=95_000_000.0,
            asset_daily_vol=0.048,
            margin_req_rate=0.16,
            delta_neutral_offset=0.58,
            vpin_sensitivity=0.15,
            hawkes_sensitivity=0.00,
            generates_funding_surplus=False,
            regime_tilts={
                REGIME_CALM_CARRY: 0.80,
                REGIME_TRENDING_MOMENTUM: 0.95,
                REGIME_HIGH_VOL_STRESS: 1.60,
                REGIME_CRISIS_CONTAGION: 1.95,
            },
            crisis_beta=-0.06,
            vol_convexity_payoff=0.08,
            basis_sensitivity=0.14,
            venue_concentration=0.30,
            depeg_sensitivity=0.12,
            adl_sensitivity=0.18,
            liquidation_backstop_payoff=0.18,  # Forced-liquidation backstop alpha
        ),
        PillarSpec(
            pillar_id="onchain_atomic_mev_keeper",
            display_name="Atomic Flashloan, HyperEVM, Solana Jito, Keeper, RFQ & CLMM",
            pillar_type="non_alpha_infra",
            margin_layer="layer2_delta_neutral",
            primary_venue="onchain_defi",
            venues=("hyperevm", "solana", "ethereum", "arbitrum"),
            funding_interval_h=24,
            source_modules=(
                "apex/strategies/flashloan_master_engine.py",
                "apex/strategies/hyperevm_arb.py",
                "apex/strategies/solana_atomic_arb.py",
                "apex/strategies/defi_liquidation_keeper.py",
                "apex/strategies/intent_rfq_solver.py",
                "apex/strategies/clmm_active_lp_engine.py",
            ),
            gross_ann_return_ref=0.285,
            ann_vol_ref=0.178,
            live_haircut_frac=0.32,  # Gas/Jito tip competition & revert reality
            fill_efficiency=0.86,
            half_spread_bp=1.00,
            fee_bp=2.50,
            slippage_bp=1.25,
            roundtrip_cost_bp=9.5,   # Gas + tip + AMM pool fee + spread; UNVERIFIED
            annual_turnover_ref=48.0,
            effective_adv_usd=28_000_000.0,  # Saturates rapidly past $5M-$25M!
            asset_daily_vol=0.045,
            margin_req_rate=0.14,    # Atomic flashloan capital efficiency
            delta_neutral_offset=0.72,
            vpin_sensitivity=0.10,
            hawkes_sensitivity=0.00,
            generates_funding_surplus=False,
            regime_tilts={
                REGIME_CALM_CARRY: 0.92,
                REGIME_TRENDING_MOMENTUM: 1.05,
                REGIME_HIGH_VOL_STRESS: 1.45,
                REGIME_CRISIS_CONTAGION: 1.65,
            },
            crisis_beta=-0.02,
            vol_convexity_payoff=0.06,
            basis_sensitivity=0.08,
            venue_concentration=0.18,
            depeg_sensitivity=0.15,
            adl_sensitivity=0.03,
            liquidation_backstop_payoff=0.12,  # DeFi lending liquidation keeper surges
        ),
        PillarSpec(
            pillar_id="hip3_weekend_gap_arb",
            display_name="HIP-3 24/7 `XYZ` Equity/Commodity Gap & `MSTR/COIN`-BTC Parity",
            pillar_type="alpha_arb",
            margin_layer="layer3_tactical_convex",
            primary_venue="hyperliquid",
            venues=("hyperliquid",),
            funding_interval_h=1,
            source_modules=("apex/strategies/xyz_clientele_tug.py", "apex/strategies/index_rebalance_xyz.py"),
            gross_ann_return_ref=0.200,
            ann_vol_ref=0.164,
            live_haircut_frac=0.24,
            fill_efficiency=0.91,
            half_spread_bp=2.00,
            fee_bp=9.00,
            slippage_bp=1.50,
            roundtrip_cost_bp=25.0,  # Explicit half-spread + HIP-3 builder 9 bp/side + slip; UNVERIFIED
            annual_turnover_ref=24.0,
            effective_adv_usd=42_000_000.0,
            asset_daily_vol=0.040,
            margin_req_rate=0.20,
            delta_neutral_offset=0.40,
            vpin_sensitivity=0.30,
            hawkes_sensitivity=0.35,
            generates_funding_surplus=False,
            regime_tilts={
                REGIME_CALM_CARRY: 1.15,
                REGIME_TRENDING_MOMENTUM: 1.08,
                REGIME_HIGH_VOL_STRESS: 0.70,
                REGIME_CRISIS_CONTAGION: 0.40,
            },
            crisis_beta=0.18,
            vol_convexity_payoff=0.00,
            basis_sensitivity=0.26,
            venue_concentration=0.32,
            depeg_sensitivity=0.20,
            adl_sensitivity=0.28,
            liquidation_backstop_payoff=0.00,
        ),
        PillarSpec(
            pillar_id="implied_funding_swaps",
            display_name="Pendle PT/YT & Boros Fixed-vs-Floating Funding Swaps",
            pillar_type="alpha_arb",
            margin_layer="layer2_delta_neutral",
            primary_venue="onchain_defi",
            venues=("ethereum", "arbitrum", "hyperliquid"),
            funding_interval_h=8,
            source_modules=("apex/strategies/peg_and_yield_arb.py", "apex/strategies/funding_dispersion_carry.py"),
            gross_ann_return_ref=0.172,
            ann_vol_ref=0.118,
            live_haircut_frac=0.20,
            fill_efficiency=0.93,
            half_spread_bp=1.50,
            fee_bp=3.00,
            slippage_bp=1.50,
            roundtrip_cost_bp=12.0,
            annual_turnover_ref=14.0,
            effective_adv_usd=130_000_000.0,
            asset_daily_vol=0.030,
            margin_req_rate=0.16,
            delta_neutral_offset=0.74,
            vpin_sensitivity=0.10,
            hawkes_sensitivity=0.20,
            generates_funding_surplus=True,
            regime_tilts={
                REGIME_CALM_CARRY: 1.25,
                REGIME_TRENDING_MOMENTUM: 1.00,
                REGIME_HIGH_VOL_STRESS: 0.75,
                REGIME_CRISIS_CONTAGION: 0.50,
            },
            crisis_beta=0.12,
            vol_convexity_payoff=0.00,
            basis_sensitivity=0.38,
            venue_concentration=0.24,
            depeg_sensitivity=0.32,
            adl_sensitivity=0.22,
            liquidation_backstop_payoff=0.00,
        ),
        PillarSpec(
            pillar_id="intraday_breadth_mtf",
            display_name="5m/15m/1h Grinold High-Breadth Breakout, Lead-Lag & Clock Reversion",
            pillar_type="alpha_arb",
            margin_layer="layer3_tactical_convex",
            primary_venue="cex_multi",
            venues=("hyperliquid", "binance", "bybit"),
            funding_interval_h=1,
            source_modules=("apex/strategies/lead_lag_micro_alpha.py", "apex/strategies/event_structural_alpha.py"),
            gross_ann_return_ref=0.260,
            ann_vol_ref=0.208,
            live_haircut_frac=0.27,
            fill_efficiency=0.90,
            half_spread_bp=1.50,
            fee_bp=4.50,
            slippage_bp=2.00,
            roundtrip_cost_bp=16.0,
            annual_turnover_ref=44.0,
            effective_adv_usd=480_000_000.0,
            asset_daily_vol=0.044,
            margin_req_rate=0.20,
            delta_neutral_offset=0.36,
            vpin_sensitivity=0.45,
            hawkes_sensitivity=0.40,
            generates_funding_surplus=False,
            regime_tilts={
                REGIME_CALM_CARRY: 1.00,
                REGIME_TRENDING_MOMENTUM: 1.42,
                REGIME_HIGH_VOL_STRESS: 0.75,
                REGIME_CRISIS_CONTAGION: 0.40,
            },
            crisis_beta=0.20,
            vol_convexity_payoff=0.01,
            basis_sensitivity=0.20,
            venue_concentration=0.30,
            depeg_sensitivity=0.18,
            adl_sensitivity=0.30,
            liquidation_backstop_payoff=0.01,
        ),
        PillarSpec(
            pillar_id="kalman_ecosystem_pairs",
            display_name="Adaptive 2-State Kalman Dynamic Hedge-Ratio Ecosystem Pairs",
            pillar_type="alpha_arb",
            margin_layer="layer2_delta_neutral",
            primary_venue="intafaced",
            venues=("hyperliquid", "binance", "intafaced"),
            funding_interval_h=1,
            source_modules=("apex/strategies/stat_arb_pca.py", "apex/fund/statarb_shadow.py"),
            gross_ann_return_ref=0.185,
            ann_vol_ref=0.148,
            live_haircut_frac=0.22,
            fill_efficiency=0.93,
            half_spread_bp=1.50,
            fee_bp=4.50,
            slippage_bp=1.50,
            roundtrip_cost_bp=15.0,
            annual_turnover_ref=28.0,
            effective_adv_usd=310_000_000.0,
            asset_daily_vol=0.039,
            margin_req_rate=0.16,
            delta_neutral_offset=0.70,
            vpin_sensitivity=0.22,
            hawkes_sensitivity=0.30,
            generates_funding_surplus=False,
            regime_tilts={
                REGIME_CALM_CARRY: 1.20,
                REGIME_TRENDING_MOMENTUM: 0.92,
                REGIME_HIGH_VOL_STRESS: 0.65,
                REGIME_CRISIS_CONTAGION: 0.40,
            },
            crisis_beta=0.15,
            vol_convexity_payoff=0.00,
            basis_sensitivity=0.26,
            venue_concentration=0.26,
            depeg_sensitivity=0.18,
            adl_sensitivity=0.24,
            liquidation_backstop_payoff=0.01,
        ),
    )
    assert tuple(s.pillar_id for s in specs) == PILLAR_IDS
    for s in specs:
        assert s.half_spread_bp > 0.0, f"{s.pillar_id} must carry explicit half_spread_bp > 0"
        assert s.fee_bp >= 0.0 and s.slippage_bp >= 0.0
        assert math.isclose(
            s.roundtrip_cost_bp,
            2.0 * (s.half_spread_bp + s.fee_bp + s.slippage_bp),
            rel_tol=0.0,
            abs_tol=1e-9,
        ), f"{s.pillar_id} roundtrip_cost_bp mismatch"
    return specs


PILLAR_CATALOG: Tuple[PillarSpec, ...] = _build_12_pillar_catalog()
PILLAR_BY_ID: Mapping[str, PillarSpec] = {s.pillar_id: s for s in PILLAR_CATALOG}
PILLAR_INDEX: Mapping[str, int] = {s.pillar_id: i for i, s in enumerate(PILLAR_CATALOG)}


def _build_vol_profiles() -> Mapping[str, VolProfileSpec]:
    profiles = (
        VolProfileSpec(
            profile_id="LP_10V",
            display_name="Institutional LP 10% Vol (1.5x–2.0x Gross)",
            target_vol_ann=0.10,
            min_gross=1.20,
            max_gross=2.00,
            dd_soft_brake=0.06,
            dd_hard_stop=0.16,
            use_dynamic_ratchet=False,
            use_bandit_tilt=False,
            use_three_layer_margin=False,
            use_svi_put_boost=False,
            base_margin_offset_factor=0.68,
            financing_spread_ann=0.018,
            description="Conservative institutional allocator tier targeting 10% annualized vol at 1.5x-2.0x gross.",
        ),
        VolProfileSpec(
            profile_id="BALANCED_20V",
            display_name="Balanced Multi-Strategy 20% Vol (2.5x–3.0x Gross)",
            target_vol_ann=0.20,
            min_gross=2.00,
            max_gross=3.00,
            dd_soft_brake=0.09,
            dd_hard_stop=0.24,
            use_dynamic_ratchet=False,
            use_bandit_tilt=False,
            use_three_layer_margin=False,
            use_svi_put_boost=False,
            base_margin_offset_factor=0.60,
            financing_spread_ann=0.022,
            description="Balanced 20% target-vol flagship multi-pillar book at 2.5x-3.0x gross.",
        ),
        VolProfileSpec(
            profile_id="PROP_35V",
            display_name="Prop Desk 35% Vol (4.0x–5.0x Gross)",
            target_vol_ann=0.35,
            min_gross=3.50,
            max_gross=5.00,
            dd_soft_brake=0.14,
            dd_hard_stop=0.34,
            use_dynamic_ratchet=False,
            use_bandit_tilt=True,
            use_three_layer_margin=True,
            use_svi_put_boost=False,
            base_margin_offset_factor=0.50,
            financing_spread_ann=0.028,
            description="Aggressive proprietary trading tier targeting 35% annualized vol at 4.0x-5.0x gross.",
        ),
        VolProfileSpec(
            profile_id="MAX_PROP_50V",
            display_name="Max Prop 50% Vol Half-Kelly (6.0x–7.0x Gross)",
            target_vol_ann=0.50,
            min_gross=5.20,
            max_gross=7.00,
            dd_soft_brake=0.20,
            dd_hard_stop=0.45,
            use_dynamic_ratchet=False,
            use_bandit_tilt=True,
            use_three_layer_margin=True,
            use_svi_put_boost=False,
            base_margin_offset_factor=0.44,
            financing_spread_ann=0.036,
            description="High-octane 50% target-vol Half-Kelly ceiling at 6.0x-7.0x gross; exposed to Kelly variance drag & crisis drawdowns.",
        ),
        VolProfileSpec(
            profile_id="DYNAMIC_RATCHET_TOTAL",
            display_name="APEX Dynamic Ratchet Total (Bandit + 3-Layer Margin + SVI Crash Puts)",
            target_vol_ann=0.38,
            min_gross=1.20,
            max_gross=5.50,
            dd_soft_brake=0.11,
            dd_hard_stop=0.25,
            use_dynamic_ratchet=True,
            use_bandit_tilt=True,
            use_three_layer_margin=True,
            use_svi_put_boost=True,
            base_margin_offset_factor=0.40,
            financing_spread_ann=0.018,
            description="Flagship adaptive 12-pillar orchestrator combining regime-vol ratcheting, causal bandit allocation, 3-layer unified margin recycling, and funding-financed SVI crash puts.",
        ),
    )
    out = {p.profile_id: p for p in profiles}
    assert tuple(out.keys()) == VOL_PROFILE_IDS
    return out


VOL_PROFILES: Mapping[str, VolProfileSpec] = _build_vol_profiles()


SEVEN_CRISIS_SCENARIOS: Tuple[CrisisScenarioSpec, ...] = (
    CrisisScenarioSpec(
        scenario_id="black_thursday_2020",
        label="Black Thursday COVID Liquidity Crash (Mar 2020)",
        date_label="2020-03-12",
        btc_shock=-0.45,
        corr_to_one_jump=0.96,
        basis_dislocation_bp=320.0,
        counterparty_haircut=0.00,
        collateral_depeg=0.01,
        adl_haircut=0.05,
        vol_spike_mult=3.8,
        cascade_flush_magnitude=0.95,
        affected_venues=(),
        regime_triggered=REGIME_CRISIS_CONTAGION,
    ),
    CrisisScenarioSpec(
        scenario_id="may_2021_liquidation_crash",
        label="China Ban & Leverage Flush (May 2021)",
        date_label="2021-05-19",
        btc_shock=-0.30,
        corr_to_one_jump=0.92,
        basis_dislocation_bp=240.0,
        counterparty_haircut=0.00,
        collateral_depeg=0.005,
        adl_haircut=0.05,
        vol_spike_mult=3.0,
        cascade_flush_magnitude=0.90,
        affected_venues=(),
        regime_triggered=REGIME_HIGH_VOL_STRESS,
    ),
    CrisisScenarioSpec(
        scenario_id="luna_ust_contagion_2022",
        label="Terra/LUNA & 3AC Contagion (May 2022)",
        date_label="2022-05-09",
        btc_shock=-0.35,
        corr_to_one_jump=0.94,
        basis_dislocation_bp=280.0,
        counterparty_haircut=0.05,
        collateral_depeg=0.04,
        adl_haircut=0.08,
        vol_spike_mult=3.2,
        cascade_flush_magnitude=0.80,
        affected_venues=(),
        regime_triggered=REGIME_CRISIS_CONTAGION,
    ),
    CrisisScenarioSpec(
        scenario_id="ftx_venue_insolvency_2022",
        label="FTX / Alameda Venue Insolvency (Nov 2022)",
        date_label="2022-11-08",
        btc_shock=-0.25,
        corr_to_one_jump=0.90,
        basis_dislocation_bp=260.0,
        counterparty_haircut=0.25,  # Capped via multi-venue <=35% exposure rule
        collateral_depeg=0.02,
        adl_haircut=0.06,
        vol_spike_mult=2.6,
        cascade_flush_magnitude=0.70,
        affected_venues=("cex_multi",),
        regime_triggered=REGIME_CRISIS_CONTAGION,
    ),
    CrisisScenarioSpec(
        scenario_id="usdc_depeg_2023",
        label="SVB Failure & USDC Collateral Depeg (Mar 2023)",
        date_label="2023-03-11",
        btc_shock=-0.12,
        corr_to_one_jump=0.85,
        basis_dislocation_bp=180.0,
        counterparty_haircut=0.00,
        collateral_depeg=0.13,
        adl_haircut=0.02,
        vol_spike_mult=2.2,
        cascade_flush_magnitude=0.50,
        affected_venues=(),
        regime_triggered=REGIME_HIGH_VOL_STRESS,
    ),
    CrisisScenarioSpec(
        scenario_id="yen_carry_shock_2024",
        label="BoJ Yen Carry Unwind Flash Crash (Aug 2024)",
        date_label="2024-08-05",
        btc_shock=-0.18,
        corr_to_one_jump=0.91,
        basis_dislocation_bp=190.0,
        counterparty_haircut=0.00,
        collateral_depeg=0.005,
        adl_haircut=0.04,
        vol_spike_mult=2.5,
        cascade_flush_magnitude=0.75,
        affected_venues=(),
        regime_triggered=REGIME_HIGH_VOL_STRESS,
    ),
    CrisisScenarioSpec(
        scenario_id="hl_adl_cascade_2025",
        label="Hyperliquid Thin-Book / HLP ADL Cascade (2025)",
        date_label="2025-10-10",
        btc_shock=-0.22,
        corr_to_one_jump=0.93,
        basis_dislocation_bp=250.0,
        counterparty_haircut=0.00,
        collateral_depeg=0.01,
        adl_haircut=0.25,
        vol_spike_mult=2.9,
        cascade_flush_magnitude=0.85,
        affected_venues=("hyperliquid",),
        regime_triggered=REGIME_CRISIS_CONTAGION,
    ),
)
assert tuple(s.scenario_id for s in SEVEN_CRISIS_SCENARIOS) == CANONICAL_CRISIS_IDS


# ---------------------------------------------------------------------------
# Pure-Stdlib Linear Algebra: 12x12 SPD Correlation, Cholesky, Jacobi, ENB
# ---------------------------------------------------------------------------
# Exact 6-factor loadings B (12 x 6) with ||b_i||^2 <= 0.86 guaranteeing
# exact symmetry, unit diagonal, and strict positive definiteness (min_eig >= 0.14).
# Factors: [F0: Market/Contagion, F1: Carry/Rates, F2: Micro/MM-Spread,
#           F3: Trend/Breadth,    F4: Vol/Convexity, F5: On-Chain/Dislocation]
_NORMAL_FACTOR_LOADINGS: Tuple[Tuple[float, ...], ...] = (
    #  F0     F1     F2     F3     F4     F5
    ( 0.04,  0.22,  0.00,  0.00,  0.00,  0.04),  # 0: yield_collateral_base
    ( 0.16,  0.08,  0.52,  0.04, -0.04,  0.06),  # 1: intafaced_house_mm
    ( 0.18,  0.06,  0.54,  0.08, -0.05,  0.08),  # 2: maker_rebate_queue_hft
    ( 0.30,  0.40,  0.06,  0.34, -0.10,  0.04),  # 3: hl_core_perp_carry_trend
    ( 0.14,  0.54,  0.12,  0.05, -0.06,  0.08),  # 4: cross_venue_funding_basis
    (-0.18, -0.10, -0.05,  0.04,  0.56,  0.16),  # 5: svi_options_tail_hedge
    (-0.08,  0.04,  0.12,  0.02,  0.38,  0.46),  # 6: oracle_mark_backstop_arb
    ( 0.04,  0.06,  0.14,  0.04,  0.20,  0.54),  # 7: onchain_atomic_mev_keeper
    ( 0.24,  0.12,  0.12,  0.24, -0.04,  0.08),  # 8: hip3_weekend_gap_arb
    ( 0.12,  0.52,  0.06,  0.04, -0.05,  0.12),  # 9: implied_funding_swaps
    ( 0.24,  0.08,  0.16,  0.50,  0.06,  0.06),  # 10: intraday_breadth_mtf
    ( 0.18,  0.18,  0.22,  0.18, -0.04,  0.06),  # 11: kalman_ecosystem_pairs
)

# Crisis regime: F0 (Systemic Contagion / Liquidity Crunch) dominates the 8 crowded
# risk pillars (loading 0.87–0.91 -> pairwise correlations 0.76–0.83!), while
# svi_options_tail_hedge (-0.72), oracle_mark_backstop_arb (-0.56), and
# onchain_atomic_mev_keeper (-0.38) provide genuine negative crisis correlation!
_CRISIS_FACTOR_LOADINGS: Tuple[Tuple[float, ...], ...] = (
    #  F0     F1     F2     F3     F4     F5
    ( 0.28,  0.18,  0.00,  0.00,  0.00,  0.00),  # 0: yield_collateral_base (depeg mild)
    ( 0.88,  0.06,  0.14,  0.00, -0.04,  0.00),  # 1: intafaced_house_mm
    ( 0.88,  0.06,  0.15,  0.00, -0.04,  0.00),  # 2: maker_rebate_queue_hft
    ( 0.91,  0.10,  0.00,  0.06, -0.05,  0.00),  # 3: hl_core_perp_carry_trend
    ( 0.89,  0.14,  0.04,  0.00, -0.04,  0.00),  # 4: cross_venue_funding_basis
    (-0.72, -0.06,  0.00,  0.00,  0.46,  0.14),  # 5: svi_options_tail_hedge (convex offset!)
    (-0.56,  0.00,  0.00,  0.00,  0.42,  0.34),  # 6: oracle_mark_backstop_arb (crisis alpha!)
    (-0.38,  0.00,  0.00,  0.00,  0.30,  0.46),  # 7: onchain_atomic_mev_keeper (keeper surge!)
    ( 0.87,  0.05,  0.06,  0.06, -0.04,  0.00),  # 8: hip3_weekend_gap_arb
    ( 0.88,  0.14,  0.04,  0.00, -0.04,  0.00),  # 9: implied_funding_swaps
    ( 0.87,  0.05,  0.05,  0.12,  0.00,  0.00),  # 10: intraday_breadth_mtf
    ( 0.88,  0.08,  0.08,  0.05, -0.03,  0.00),  # 11: kalman_ecosystem_pairs
)


def jacobi_eigendecomposition(
    sym_matrix: Sequence[Sequence[float]],
    max_sweeps: int = 100,
    tol: float = 1e-13,
) -> Tuple[List[float], List[List[float]]]:
    """Pure-stdlib exact cyclic Jacobi eigendecomposition for real symmetric matrices.

    Returns `(eigenvalues_desc, eigenvectors_cols)` where `eigenvectors_cols[k]`
    is the unit eigenvector for `eigenvalues_desc[k]`.
    """
    n = len(sym_matrix)
    if n == 0:
        raise ValueError("sym_matrix must be non-empty")
    a = [[0.0] * n for _ in range(n)]
    for i in range(n):
        if len(sym_matrix[i]) != n:
            raise ValueError("sym_matrix must be square")
        for j in range(n):
            a[i][j] = _ensure_finite_float(sym_matrix[i][j], f"sym_matrix[{i}][{j}]")
    for i in range(n):
        for j in range(i + 1, n):
            avg = 0.5 * (a[i][j] + a[j][i])
            a[i][j] = avg
            a[j][i] = avg

    v = [[1.0 if i == j else 0.0 for j in range(n)] for i in range(n)]
    if n == 1:
        return [a[0][0]], [[1.0]]

    for _ in range(max_sweeps):
        max_off = 0.0
        for p in range(n - 1):
            for q in range(p + 1, n):
                val = abs(a[p][q])
                if val > max_off:
                    max_off = val
        if max_off <= tol:
            break

        for p in range(n - 1):
            for q in range(p + 1, n):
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

                for r in range(n):
                    if r != p and r != q:
                        arp = a[r][p]
                        arq = a[r][q]
                        a[r][p] = c * arp - s * arq
                        a[p][r] = a[r][p]
                        a[r][q] = s * arp + c * arq
                        a[q][r] = a[r][q]

                for r in range(n):
                    vrp = v[r][p]
                    vrq = v[r][q]
                    v[r][p] = c * vrp - s * vrq
                    v[r][q] = s * vrp + c * vrq

    pairs = []
    for k in range(n):
        col = [v[i][k] for i in range(n)]
        pairs.append((a[k][k], col))
    pairs.sort(key=lambda item: item[0], reverse=True)
    return [p[0] for p in pairs], [p[1] for p in pairs]


def cholesky_decompose(spd_matrix: Sequence[Sequence[float]]) -> List[List[float]]:
    """Pure-stdlib exact lower-triangular Cholesky decomposition (`A = L L^T`)."""
    n = len(spd_matrix)
    if n == 0:
        raise ValueError("spd_matrix must be non-empty")
    l_mat = [[0.0] * n for _ in range(n)]
    for i in range(n):
        if len(spd_matrix[i]) != n:
            raise ValueError("spd_matrix must be square")
        for j in range(i + 1):
            s = math.fsum(l_mat[i][k] * l_mat[j][k] for k in range(j))
            if i == j:
                diag_val = _ensure_finite_float(spd_matrix[i][i], f"spd[{i}][{i}]") - s
                if diag_val <= 1e-12:
                    raise ValueError(f"matrix is not strictly positive definite at pivot {i}: {diag_val!r}")
                l_mat[i][j] = math.sqrt(diag_val)
            else:
                a_ij = _ensure_finite_float(spd_matrix[i][j], f"spd[{i}][{j}]")
                l_mat[i][j] = (a_ij - s) / l_mat[j][j]
    return l_mat


def build_12_pillar_correlation_matrix(stress_mode: bool = False) -> List[List[float]]:
    """Build the guaranteed symmetric positive-definite 12x12 pillar correlation matrix.

    Args:
        stress_mode: When False, returns normal-regime multi-factor correlations
            (avg off-diagonal ~0.10). When True, returns crisis correlation
            convergence where crowded directional/carry/MM sleeves spike to
            `0.75+` while convex crisis-alpha pillars (`svi_options_tail_hedge`,
            `oracle_mark_backstop_arb`, `onchain_atomic_mev_keeper`) flip
            negatively correlated with the crowded cluster.

    Returns:
        12x12 exact symmetric, unit-diagonal, strictly positive-definite matrix
        ordered by `PILLAR_IDS`.
    """
    if not isinstance(stress_mode, bool):
        raise ValueError(f"stress_mode must be bool, got {stress_mode!r}")

    loadings = _CRISIS_FACTOR_LOADINGS if stress_mode else _NORMAL_FACTOR_LOADINGS
    n = len(PILLAR_IDS)
    corr = [[0.0] * n for _ in range(n)]
    for i in range(n):
        norm_sq = math.fsum(x * x for x in loadings[i])
        if norm_sq >= 0.96:
            raise ValueError(f"factor loading norm^2 too close to 1.0 for pillar {i}: {norm_sq}")
        corr[i][i] = 1.0
        for j in range(i + 1, n):
            dot = math.fsum(loadings[i][k] * loadings[j][k] for k in range(len(loadings[i])))
            val = round(max(-0.95, min(0.95, dot)), 6)
            corr[i][j] = val
            corr[j][i] = val

    # Guarantee SPD even after 6-decimal rounding via spectral floor check
    eigvals, _ = jacobi_eigendecomposition(corr)
    if min(eigvals) <= 0.02:
        raise RuntimeError(f"correlation matrix failed SPD margin check: min_eig={min(eigvals)}")
    return corr


def verify_correlation_matrix_spd(matrix: Sequence[Sequence[float]]) -> Dict[str, Any]:
    """Audit symmetry, unit diagonal, eigenvalues, and Cholesky SPD validity."""
    n = len(matrix)
    max_sym_err = 0.0
    max_diag_err = 0.0
    for i in range(n):
        max_diag_err = max(max_diag_err, abs(float(matrix[i][i]) - 1.0))
        for j in range(i + 1, n):
            max_sym_err = max(max_sym_err, abs(float(matrix[i][j]) - float(matrix[j][i])))

    eigvals, _ = jacobi_eigendecomposition(matrix)
    min_eig = min(eigvals)
    max_eig = max(eigvals)
    cholesky_ok = False
    try:
        _ = cholesky_decompose(matrix)
        cholesky_ok = True
    except ValueError:
        cholesky_ok = False

    crowded_idx = [PILLAR_INDEX[pid] for pid in CROWDED_RISK_CLUSTER_IDS]
    crowded_pairs = [
        float(matrix[i][j])
        for idx_a, i in enumerate(crowded_idx)
        for j in crowded_idx[idx_a + 1 :]
    ]
    avg_crowded_corr = math.fsum(crowded_pairs) / max(len(crowded_pairs), 1)
    min_crowded_corr = min(crowded_pairs) if crowded_pairs else 0.0

    svi_idx = PILLAR_INDEX["svi_options_tail_hedge"]
    oracle_idx = PILLAR_INDEX["oracle_mark_backstop_arb"]
    svi_vs_crowded = math.fsum(float(matrix[svi_idx][j]) for j in crowded_idx) / len(crowded_idx)
    oracle_vs_crowded = math.fsum(float(matrix[oracle_idx][j]) for j in crowded_idx) / len(crowded_idx)

    all_off = [float(matrix[i][j]) for i in range(n) for j in range(i + 1, n)]
    avg_off = math.fsum(all_off) / max(len(all_off), 1)

    return to_json_safe({
        "dimension": n,
        "is_symmetric": bool(max_sym_err <= 1e-12),
        "is_unit_diagonal": bool(max_diag_err <= 1e-12),
        "is_spd": bool(min_eig > 0.0 and cholesky_ok),
        "cholesky_succeeded": bool(cholesky_ok),
        "max_symmetry_error": _clean_float(max_sym_err, 12),
        "max_diagonal_error": _clean_float(max_diag_err, 12),
        "min_eigenvalue": _clean_float(min_eig, 6),
        "max_eigenvalue": _clean_float(max_eig, 6),
        "condition_number": _clean_float(max_eig / max(min_eig, 1e-12), 4),
        "avg_off_diagonal_corr": _clean_float(avg_off, 4),
        "crowded_cluster_avg_corr": _clean_float(avg_crowded_corr, 4),
        "crowded_cluster_min_corr": _clean_float(min_crowded_corr, 4),
        "svi_vs_crowded_avg_corr": _clean_float(svi_vs_crowded, 4),
        "oracle_backstop_vs_crowded_avg_corr": _clean_float(oracle_vs_crowded, 4),
    })


def compute_causal_covariance(
    return_rows: Sequence[Sequence[float]],
    shrinkage: float = 0.20,
) -> Tuple[List[List[float]], List[List[float]], List[float]]:
    """Compute Ledoit-Wolf diagonal-shrunk causal covariance, correlation, and std."""
    t_len = len(return_rows)
    n = len(PILLAR_IDS)
    if t_len == 0:
        default_vars = [(p.ann_vol_ref / math.sqrt(DAYS_PER_YEAR)) ** 2 for p in PILLAR_CATALOG]
        cov = [[default_vars[i] if i == j else 0.0 for j in range(n)] for i in range(n)]
        corr = build_12_pillar_correlation_matrix(stress_mode=False)
        vols = [math.sqrt(v) for v in default_vars]
        return cov, corr, vols

    if t_len < 4:
        # Insufficient sample for sample covariance; blend with prior correlation
        prior_corr = build_12_pillar_correlation_matrix(stress_mode=False)
        vols = [p.ann_vol_ref / math.sqrt(DAYS_PER_YEAR) for p in PILLAR_CATALOG]
        cov = [
            [prior_corr[i][j] * vols[i] * vols[j] for j in range(n)]
            for i in range(n)
        ]
        return cov, prior_corr, vols

    means = [math.fsum(row[i] for row in return_rows) / t_len for i in range(n)]
    cov = [[0.0] * n for _ in range(n)]
    denom = float(t_len - 1)
    for row in return_rows:
        diffs = [row[i] - means[i] for i in range(n)]
        for i in range(n):
            di = diffs[i]
            for j in range(i, n):
                cov[i][j] += di * diffs[j]
    for i in range(n):
        for j in range(i, n):
            val = cov[i][j] / denom
            cov[i][j] = val
            cov[j][i] = val

    s = min(max(float(shrinkage), 0.0), 1.0)
    avg_var = max(1e-9, math.fsum(max(cov[i][i], 1e-9) for i in range(n)) / n)
    for i in range(n):
        prior_v = max(1e-9, (PILLAR_CATALOG[i].ann_vol_ref / math.sqrt(DAYS_PER_YEAR)) ** 2)
        diag_target = 0.70 * prior_v + 0.30 * avg_var
        cov[i][i] = max(1e-9, (1.0 - s) * cov[i][i] + s * diag_target)
        for j in range(n):
            if i != j:
                cov[i][j] *= 1.0 - s

    vols = [math.sqrt(max(cov[i][i], 1e-12)) for i in range(n)]
    corr = [[1.0 if i == j else 0.0 for j in range(n)] for i in range(n)]
    for i in range(n):
        for j in range(i + 1, n):
            rho = cov[i][j] / max(vols[i] * vols[j], 1e-12)
            rho = min(0.995, max(-0.995, rho))
            corr[i][j] = rho
            corr[j][i] = rho
    return cov, corr, vols


def compute_meucci_enb(
    weights: Sequence[float],
    cov_matrix: Sequence[Sequence[float]],
) -> float:
    """Compute Meucci (2009) Principal-Component Effective Number of Bets (ENB) in [1, K]."""
    n = len(weights)
    w = [float(x) for x in weights]
    if sum(abs(x) for x in w) <= _EPS:
        return 0.0
    weighted_cov = [
        [w[i] * w[j] * float(cov_matrix[i][j]) for j in range(n)]
        for i in range(n)
    ]
    eigvals, _ = jacobi_eigendecomposition(weighted_cov)
    pos = [max(lam, 0.0) for lam in eigvals]
    total = math.fsum(pos)
    if total <= 1e-18:
        return 1.0
    entropy = 0.0
    for lam in pos:
        p = lam / total
        if p > 1e-15:
            entropy -= p * math.log(p)
    return _clean_float(min(max(math.exp(entropy), 1.0), float(n)), 4)


# ---------------------------------------------------------------------------
# Pure Causal Portfolio Allocator (`allocate_total_system_causal`)
# ---------------------------------------------------------------------------
def _normalize_history_input(
    pillar_returns_hist: Union[Mapping[str, Sequence[float]], Sequence[Sequence[float]]],
    as_of_index: Optional[int] = None,
    max_window: Optional[int] = None,
) -> Tuple[Optional[List[List[float]]], bool]:
    """Convert mapping or T x 12 matrix into strictly causal window rows up to `as_of_index`.

    Returns `(rows, valid)`. Returns `(None, False)` on NaN/Inf/bool/malformed input.
    """
    n = len(PILLAR_IDS)
    if isinstance(pillar_returns_hist, Mapping):
        if any(pid not in pillar_returns_hist for pid in PILLAR_IDS):
            return None, False
        lengths = {len(pillar_returns_hist[pid]) for pid in PILLAR_IDS}
        if len(lengths) != 1:
            return None, False
        t_len = next(iter(lengths))
        if t_len == 0:
            return [], True
        end_idx = (t_len - 1) if as_of_index is None else int(as_of_index)
        if end_idx < 0 or end_idx >= t_len:
            return None, False
        start_idx = 0 if max_window is None else max(0, end_idx + 1 - max(int(max_window), 1))
        rows: List[List[float]] = []
        for t in range(start_idx, end_idx + 1):
            row: List[float] = []
            for pid in PILLAR_IDS:
                val = pillar_returns_hist[pid][t]
                if not _is_finite_number(val):
                    return None, False
                row.append(float(val))
            rows.append(row)
        return rows, True

    if isinstance(pillar_returns_hist, Sequence) and not isinstance(pillar_returns_hist, (str, bytes)):
        t_len = len(pillar_returns_hist)
        if t_len == 0:
            return [], True
        end_idx = (t_len - 1) if as_of_index is None else int(as_of_index)
        if end_idx < 0 or end_idx >= t_len:
            return None, False
        start_idx = 0 if max_window is None else max(0, end_idx + 1 - max(int(max_window), 1))
        rows = []
        for t in range(start_idx, end_idx + 1):
            raw_row = pillar_returns_hist[t]
            if not isinstance(raw_row, Sequence) or len(raw_row) != n:
                return None, False
            row = []
            for val in raw_row:
                if not _is_finite_number(val):
                    return None, False
                row.append(float(val))
            rows.append(row)
        return rows, True

    return None, False


def _extract_latest_vols(
    pillar_vols_hist: Union[Mapping[str, Any], Sequence[Any]],
    as_of_index: Optional[int] = None,
) -> Tuple[Optional[List[float]], bool]:
    """Extract strictly causal latest per-pillar daily volatilities (length 12)."""
    n = len(PILLAR_IDS)
    if isinstance(pillar_vols_hist, Mapping):
        if any(pid not in pillar_vols_hist for pid in PILLAR_IDS):
            return None, False
        out: List[float] = []
        for pid in PILLAR_IDS:
            entry = pillar_vols_hist[pid]
            if isinstance(entry, Sequence) and not isinstance(entry, (str, bytes)):
                if len(entry) == 0:
                    return None, False
                idx = (len(entry) - 1) if as_of_index is None else int(as_of_index)
                if idx < 0 or idx >= len(entry):
                    return None, False
                val = entry[idx]
            else:
                val = entry
            if not _is_finite_number(val) or float(val) < 0.0:
                return None, False
            out.append(max(float(val), 1e-4))
        return out, True

    if isinstance(pillar_vols_hist, Sequence) and not isinstance(pillar_vols_hist, (str, bytes)):
        if len(pillar_vols_hist) == 0:
            return None, False
        first = pillar_vols_hist[0]
        if isinstance(first, Sequence) and not isinstance(first, (str, bytes)):
            idx = (len(pillar_vols_hist) - 1) if as_of_index is None else int(as_of_index)
            if idx < 0 or idx >= len(pillar_vols_hist):
                return None, False
            row = pillar_vols_hist[idx]
            if len(row) != n:
                return None, False
            out = []
            for val in row:
                if not _is_finite_number(val) or float(val) < 0.0:
                    return None, False
                out.append(max(float(val), 1e-4))
            return out, True
        if len(pillar_vols_hist) == n:
            out = []
            for val in pillar_vols_hist:
                if not _is_finite_number(val) or float(val) < 0.0:
                    return None, False
                out.append(max(float(val), 1e-4))
            return out, True

    return None, False


def _project_unit_weights_polytope(
    raw_weights: Sequence[float],
    single_pillar_cap: float,
    single_venue_cap: float,
    min_active_pillars: int = 6,
) -> Tuple[Optional[List[float]], str]:
    """Deterministically project normalized weights onto pillar, venue, and active caps.

    Returns `(weights, "")` ONLY when all feasibility and post-projection invariants
    hold strictly:
      - `abs(sum(u) - 1.0) <= 1e-9`
      - `0.0 <= u_i <= single_pillar_cap + 1e-9`
      - `sum_{i in venue V} u_i <= single_venue_cap + 1e-9`
      - `|{i : u_i >= 0.01}| >= min_active_pillars`
    Otherwise returns `(None, reason)` so callers fail closed to zero risk.
    """
    n = len(PILLAR_IDS)
    if single_pillar_cap <= 0.0 or single_venue_cap <= 0.0:
        return None, "non_positive_polytope_cap"
    if n * single_pillar_cap < 1.0 - 1e-9:
        return None, (
            f"infeasible_single_pillar_cap:max_sum={n * single_pillar_cap:.6f}<1.0"
        )

    venue_indices: Dict[str, List[int]] = {}
    for i, sp in enumerate(PILLAR_CATALOG):
        venue_indices.setdefault(sp.primary_venue, []).append(i)

    max_feasible_total = math.fsum(
        min(len(idxs) * single_pillar_cap, single_venue_cap)
        for idxs in venue_indices.values()
    )
    if max_feasible_total < 1.0 - 1e-9:
        return None, (
            f"infeasible_venue_cap_capacity:max_sum={max_feasible_total:.6f}<1.0"
        )
    if min_active_pillars > n or (min_active_pillars > 0 and single_pillar_cap < 0.01 - 1e-12):
        return None, "infeasible_min_active_pillars"

    w = [max(0.0, float(x)) for x in raw_weights]
    s0 = math.fsum(w)
    if s0 <= _EPS:
        w = [1.0 / n] * n
    else:
        w = [x / s0 for x in w]

    # Lower bound floor for top min_active_pillars without breaching any venue cap
    ranked = sorted(range(n), key=lambda i: (w[i], -i), reverse=True)
    lb = [0.0] * n
    floor_val = min(0.02, single_pillar_cap * 0.25)
    floor_val = max(floor_val, min(0.01, single_pillar_cap))
    venue_lb_used: Dict[str, float] = {v: 0.0 for v in venue_indices}
    assigned_active = 0
    for idx in ranked:
        if assigned_active >= min_active_pillars:
            break
        v_name = PILLAR_CATALOG[idx].primary_venue
        if venue_lb_used[v_name] + floor_val <= single_venue_cap + 1e-12:
            lb[idx] = floor_val
            venue_lb_used[v_name] += floor_val
            assigned_active += 1
    if assigned_active < min_active_pillars or math.fsum(lb) > 1.0 + 1e-9:
        return None, "infeasible_min_active_pillars_under_caps"

    for _ in range(140):
        # 1. Per-pillar bounds
        for i in range(n):
            if w[i] < lb[i]:
                w[i] = lb[i]
            elif w[i] > single_pillar_cap:
                w[i] = single_pillar_cap

        # 2. Per-venue cap (preserving lower bounds)
        for idxs in venue_indices.values():
            v_sum = math.fsum(w[i] for i in idxs)
            if v_sum > single_venue_cap + 1e-12:
                v_lb = math.fsum(lb[i] for i in idxs)
                excess = v_sum - single_venue_cap
                reducible = v_sum - v_lb
                if reducible > _EPS:
                    scale = max(0.0, 1.0 - excess / reducible)
                    for i in idxs:
                        w[i] = lb[i] + (w[i] - lb[i]) * scale

        # 3. Simplex sum == 1.0 respecting both pillar and venue slack
        total = math.fsum(w)
        diff = 1.0 - total
        if abs(diff) <= 1e-11:
            max_p = max(max(0.0, w[i] - single_pillar_cap) for i in range(n))
            max_v = max(
                max(0.0, math.fsum(w[i] for i in idxs) - single_venue_cap)
                for idxs in venue_indices.values()
            )
            if max_p <= 1e-10 and max_v <= 1e-10:
                break

        if diff > 0.0:
            slacks = [0.0] * n
            for idxs in venue_indices.values():
                v_slack = max(0.0, single_venue_cap - math.fsum(w[i] for i in idxs))
                if v_slack <= _EPS:
                    continue
                p_slacks = [max(0.0, single_pillar_cap - w[i]) for i in idxs]
                p_sum = math.fsum(p_slacks)
                if p_sum <= _EPS:
                    continue
                sc = min(1.0, v_slack / p_sum)
                for k_local, i in enumerate(idxs):
                    slacks[i] = p_slacks[k_local] * sc
            tot_slack = math.fsum(slacks)
            if tot_slack <= _EPS:
                break
            take = min(1.0, diff / tot_slack)
            for i in range(n):
                w[i] += slacks[i] * take
        elif diff < 0.0:
            reds = [max(0.0, w[i] - lb[i]) for i in range(n)]
            tot_red = math.fsum(reds)
            if tot_red <= _EPS:
                break
            cut = min(1.0, (-diff) / tot_red)
            for i in range(n):
                w[i] -= reds[i] * cut

    # Strict post-projection invariant verification (fail closed on any breach)
    w = [0.0 if abs(x) < 1e-15 else x for x in w]
    if any((not _is_finite_number(x)) or x < -1e-12 or x > single_pillar_cap + 1e-9 for x in w):
        return None, "projection_breached_single_pillar_cap"
    if any(math.fsum(w[i] for i in idxs) > single_venue_cap + 1e-9 for idxs in venue_indices.values()):
        return None, "projection_breached_single_venue_cap"
    if abs(math.fsum(w) - 1.0) > 1e-9:
        return None, f"projection_unit_sum_infeasible:sum={math.fsum(w):.8f}"
    if sum(1 for x in w if x >= 0.01 - 1e-9) < min_active_pillars:
        return None, "projection_breached_min_active_pillars"

    return w, ""


def _canonical_proof_float(val: Any) -> float:
    """Canonical exact float representation bound identically in digest AND validation."""
    f = float(val)
    return 0.0 if f == 0.0 else f


def _resolve_margin_proof_pair_field(
    proof: Mapping[str, Any],
    primary_key: str,
    alias_key: str,
    *,
    required: bool,
    require_int_ts: bool = False,
) -> Tuple[Any, bool]:
    """Resolve a canonical margin-proof field and optional alias, validating BOTH before comparing."""
    has_primary = primary_key in proof and proof[primary_key] is not None
    has_alias = alias_key in proof and proof[alias_key] is not None
    if has_primary and has_alias:
        p_val = proof[primary_key]
        a_val = proof[alias_key]
        if require_int_ts:
            if not _is_valid_ts_ms(p_val) or not _is_valid_ts_ms(a_val):
                return None, False
            if int(p_val) != int(a_val):
                return None, False
            return int(p_val), True
        if not _is_finite_number(p_val) or not _is_finite_number(a_val):
            return None, False
        if _canonical_proof_float(p_val) != _canonical_proof_float(a_val):
            return None, False
        return _canonical_proof_float(p_val), True
    if has_primary:
        p_val = proof[primary_key]
        if require_int_ts:
            if not _is_valid_ts_ms(p_val):
                return None, False
            return int(p_val), True
        if not _is_finite_number(p_val):
            return None, False
        return _canonical_proof_float(p_val), True
    if has_alias:
        a_val = proof[alias_key]
        if require_int_ts:
            if not _is_valid_ts_ms(a_val):
                return None, False
            return int(a_val), True
        if not _is_finite_number(a_val):
            return None, False
        return _canonical_proof_float(a_val), True
    if required:
        return None, False
    return None, True


def compute_margin_offset_proof_digest(proof: Mapping[str, Any]) -> str:
    """Compute canonical 64-hex SHA-256 attestation digest binding EVERY validated proof field."""
    schema_val = proof.get("schema", MARGIN_OFFSET_PROOF_SCHEMA)
    if not isinstance(schema_val, str) or schema_val != MARGIN_OFFSET_PROOF_SCHEMA:
        raise ValueError(f"unsupported margin offset proof schema: {schema_val!r}")
    as_of_raw, as_of_ok = _resolve_margin_proof_pair_field(
        proof, "proof_as_of_ts_ms", "as_of_ts_ms", required=True, require_int_ts=True
    )
    if not as_of_ok or not _is_valid_ts_ms(as_of_raw):
        raise ValueError(f"invalid or conflicting proof_as_of_ts_ms: {as_of_raw!r}")
    exp_raw, exp_ok = _resolve_margin_proof_pair_field(
        proof, "proof_expires_ts_ms", "expires_ts_ms", required=False, require_int_ts=True
    )
    if not exp_ok or (exp_raw is not None and not _is_valid_ts_ms(exp_raw)):
        raise ValueError(f"invalid or conflicting proof_expires_ts_ms: {exp_raw!r}")
    matched_raw, matched_ok = _resolve_margin_proof_pair_field(
        proof, "verified_matched_notional_frac", "matched_offset_fraction", required=True
    )
    if not matched_ok or not _is_finite_number(matched_raw):
        raise ValueError(f"invalid or conflicting verified_matched_notional_frac: {matched_raw!r}")
    fin_raw = proof.get("verified_financing_offset_fraction", 0.0)
    if fin_raw is None:
        fin_raw = 0.0
    if not _is_finite_number(fin_raw):
        raise ValueError(f"invalid verified_financing_offset_fraction: {fin_raw!r}")

    canonical = json.dumps(
        {
            "schema": schema_val,
            "proof_id": str(proof["proof_id"]).strip(),
            "account_id": str(proof["account_id"]).strip(),
            "venue": str(proof["venue"]).strip(),
            "long_pillar_id": str(proof["long_pillar_id"]).strip(),
            "short_pillar_id": str(proof["short_pillar_id"]).strip(),
            "long_position_id": str(proof["long_position_id"]).strip(),
            "short_position_id": str(proof["short_position_id"]).strip(),
            "verified_matched_notional_frac": _canonical_proof_float(matched_raw),
            "verified_financing_offset_fraction": _canonical_proof_float(fin_raw),
            "proof_as_of_ts_ms": int(as_of_raw),
            "proof_expires_ts_ms": None if exp_raw is None else int(exp_raw),
            "venue_margin_engine_verified": bool(proof["venue_margin_engine_verified"]),
            "verified": bool(proof.get("verified", False)),
        },
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def build_verified_venue_margin_offset_proof(
    *,
    proof_id: str,
    account_id: str,
    venue: str,
    long_pillar_id: str,
    short_pillar_id: str,
    long_position_id: str,
    short_position_id: str,
    verified_matched_notional_frac: float,
    proof_as_of_ts_ms: int,
    proof_expires_ts_ms: Optional[int] = None,
    verified_financing_offset_fraction: float = 0.0,
    venue_margin_engine_verified: bool = True,
    verified: bool = True,
) -> Dict[str, Any]:
    """Construct a position-, account-, venue-, timestamp-, expiry-, and digest-bound margin offset proof."""
    if not isinstance(proof_id, str) or not proof_id.strip():
        raise ValueError("proof_id must be a non-empty string")
    if not isinstance(account_id, str) or not account_id.strip():
        raise ValueError("account_id must be a non-empty string")
    if not isinstance(venue, str) or not venue.strip():
        raise ValueError("venue must be a non-empty string")
    if long_pillar_id not in PILLAR_BY_ID or short_pillar_id not in PILLAR_BY_ID:
        raise ValueError("long_pillar_id and short_pillar_id must be valid PILLAR_IDS")
    if long_pillar_id == short_pillar_id:
        raise ValueError("long_pillar_id and short_pillar_id must be distinct pillars")
    if not isinstance(long_position_id, str) or not long_position_id.strip():
        raise ValueError("long_position_id must be a non-empty string")
    if not isinstance(short_position_id, str) or not short_position_id.strip():
        raise ValueError("short_position_id must be a non-empty string")
    if long_position_id.strip() == short_position_id.strip():
        raise ValueError("long_position_id and short_position_id must be distinct position IDs")
    if not _is_finite_number(verified_matched_notional_frac) or not (0.0 < float(verified_matched_notional_frac) <= 0.50):
        raise ValueError("verified_matched_notional_frac must be in (0.0, 0.50]")
    if not _is_finite_number(verified_financing_offset_fraction) or not (
        0.0 <= float(verified_financing_offset_fraction) <= 0.50
    ):
        raise ValueError("verified_financing_offset_fraction must be in [0.0, 0.50]")
    if not _is_valid_ts_ms(proof_as_of_ts_ms):
        raise ValueError("proof_as_of_ts_ms must be a valid non-negative integer timestamp")
    if proof_expires_ts_ms is not None:
        if not _is_valid_ts_ms(proof_expires_ts_ms) or proof_expires_ts_ms < proof_as_of_ts_ms:
            raise ValueError("proof_expires_ts_ms must be a valid integer timestamp >= proof_as_of_ts_ms")

    proof: Dict[str, Any] = {
        "schema": MARGIN_OFFSET_PROOF_SCHEMA,
        "proof_id": proof_id.strip(),
        "account_id": account_id.strip(),
        "venue": venue.strip(),
        "long_pillar_id": long_pillar_id,
        "short_pillar_id": short_pillar_id,
        "long_position_id": long_position_id.strip(),
        "short_position_id": short_position_id.strip(),
        "verified_matched_notional_frac": _canonical_proof_float(verified_matched_notional_frac),
        "verified_financing_offset_fraction": _canonical_proof_float(verified_financing_offset_fraction),
        "proof_as_of_ts_ms": int(proof_as_of_ts_ms),
        "proof_expires_ts_ms": None if proof_expires_ts_ms is None else int(proof_expires_ts_ms),
        "venue_margin_engine_verified": bool(venue_margin_engine_verified),
        "verified": bool(verified),
    }
    proof["attestation_sha256"] = compute_margin_offset_proof_digest(proof)
    return proof


def _is_hex_sha256(val: Any) -> bool:
    return isinstance(val, str) and len(val) == 64 and all(ch in "0123456789abcdef" for ch in val)


def _validate_margin_offset_proof_bundle(
    unit_w: Sequence[float],
    verified_venue_margin_offsets: Optional[Union[Mapping[str, Any], Sequence[Mapping[str, Any]]]],
    *,
    decision_ts_ms: Optional[int] = None,
    max_proof_age_ms: int = MAX_DATA_AGE_MS,
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Strictly validate venue-local paired margin offset proofs.

    Fail-closed contract:
      - Requires explicit `decision_ts_ms`, non-empty `proof_id`, non-empty `account_id`,
        matching same-venue `venue`, distinct `long_pillar_id` & `short_pillar_id` both
        active on `venue` with non-zero portfolio weight, distinct non-empty position IDs
        (`long_position_id`, `short_position_id`), `verified_matched_notional_frac` strictly
        bounded by `min(unit_w[long], unit_w[short])` (and remaining unpledged paired weight),
        `proof_as_of_ts_ms <= decision_ts_ms` within `max_proof_age_ms`, digest-bound expiry
        `proof_expires_ts_ms` (`expires_ts_ms`), explicit `verified is True` AND
        `venue_margin_engine_verified is True`, AND valid 64-hex `attestation_sha256`
        matching `compute_margin_offset_proof_digest(proof)`.
      - Rejects duplicate pledging of any `(account_id, venue, position_id)` lot across
        distinct `proof_id`s and any over-pledge of remaining unmatched pillar exposure.
      - Whenever ANY supplied proof fails ANY binding or exceeds actual held paired exposure,
        returns `([], rejection_reasons)` so callers fall back fail-closed to the standalone
        undiscounted margin ceiling (`max_margin_util`).
    """
    if verified_venue_margin_offsets is None:
        return [], []

    raw_items: List[Tuple[Optional[str], Any]] = []
    if isinstance(verified_venue_margin_offsets, Mapping):
        if len(verified_venue_margin_offsets) == 0:
            return [], []
        for k, v in sorted(verified_venue_margin_offsets.items(), key=lambda kv: str(kv[0])):
            raw_items.append((str(k), v))
    elif isinstance(verified_venue_margin_offsets, Sequence) and not isinstance(
        verified_venue_margin_offsets, (str, bytes)
    ):
        if len(verified_venue_margin_offsets) == 0:
            return [], []
        for idx, v in enumerate(verified_venue_margin_offsets):
            raw_items.append((f"idx_{idx}", v))
    else:
        return [], [f"invalid_margin_offsets_container:{type(verified_venue_margin_offsets).__name__}"]

    if not _is_valid_ts_ms(decision_ts_ms):
        return [], ["missing_or_invalid_decision_ts_ms_for_margin_proof"]

    deduped_by_proof_id: Dict[str, Dict[str, Any]] = {}
    reasons: List[str] = []

    for map_key, proof in raw_items:
        tag = map_key or "proof"
        if not isinstance(proof, Mapping):
            reasons.append(f"{tag}:non_mapping_proof")
            continue
        if "schema" in proof and proof["schema"] != MARGIN_OFFSET_PROOF_SCHEMA:
            reasons.append(f"{tag}:invalid_proof_schema")
            continue
        if proof.get("verified") is not True:
            reasons.append(f"{tag}:verified_flag_not_true")
            continue
        if proof.get("venue_margin_engine_verified") is not True:
            reasons.append(f"{tag}:venue_margin_engine_verified_not_true")
            continue
        proof_id = proof.get("proof_id")
        if not isinstance(proof_id, str) or not proof_id.strip():
            reasons.append(f"{tag}:missing_proof_id")
            continue
        account_id = proof.get("account_id")
        if not isinstance(account_id, str) or not account_id.strip():
            reasons.append(f"{tag}:missing_account_id")
            continue
        venue = proof.get("venue")
        if not isinstance(venue, str) or not venue.strip():
            reasons.append(f"{tag}:missing_venue")
            continue
        long_pid = proof.get("long_pillar_id")
        short_pid = proof.get("short_pillar_id")
        if (
            not isinstance(long_pid, str)
            or not isinstance(short_pid, str)
            or long_pid not in PILLAR_BY_ID
            or short_pid not in PILLAR_BY_ID
        ):
            reasons.append(f"{tag}:missing_or_unknown_paired_pillar_ids")
            continue
        if long_pid == short_pid:
            reasons.append(f"{tag}:self_paired_pillar_id_forbidden")
            continue
        if map_key in PILLAR_BY_ID and map_key not in (long_pid, short_pid):
            reasons.append(f"{tag}:key_pillar_not_in_declared_pair")
            continue

        sp_long = PILLAR_BY_ID[long_pid]
        sp_short = PILLAR_BY_ID[short_pid]
        venue_clean = venue.strip()
        if (
            sp_long.primary_venue != venue_clean
            or sp_short.primary_venue != venue_clean
            or venue_clean not in sp_long.venues
            or venue_clean not in sp_short.venues
        ):
            reasons.append(f"{tag}:cross_venue_or_venue_mismatch")
            continue

        long_pos = proof.get("long_position_id")
        short_pos = proof.get("short_position_id")
        if (
            not isinstance(long_pos, str)
            or not long_pos.strip()
            or not isinstance(short_pos, str)
            or not short_pos.strip()
            or long_pos.strip() == short_pos.strip()
        ):
            reasons.append(f"{tag}:missing_or_duplicate_paired_position_ids")
            continue
        long_pos_clean = long_pos.strip()
        short_pos_clean = short_pos.strip()

        proof_ts, as_of_ok = _resolve_margin_proof_pair_field(
            proof, "proof_as_of_ts_ms", "as_of_ts_ms", required=True, require_int_ts=True
        )
        if not as_of_ok or not _is_valid_ts_ms(proof_ts):
            reasons.append(f"{tag}:missing_or_invalid_proof_as_of_ts_ms")
            continue
        if proof_ts > decision_ts_ms:
            reasons.append(f"{tag}:future_proof_as_of_ts_ms:{proof_ts}>{decision_ts_ms}")
            continue
        if (decision_ts_ms - proof_ts) > max_proof_age_ms:
            reasons.append(f"{tag}:stale_proof_exceeds_max_age_ms:{decision_ts_ms - proof_ts}>{max_proof_age_ms}")
            continue

        exp_ts, exp_ok = _resolve_margin_proof_pair_field(
            proof, "proof_expires_ts_ms", "expires_ts_ms", required=False, require_int_ts=True
        )
        if not exp_ok:
            reasons.append(f"{tag}:conflicting_or_invalid_proof_expires_ts_ms")
            continue
        if exp_ts is not None:
            if not _is_valid_ts_ms(exp_ts) or exp_ts < proof_ts or decision_ts_ms > exp_ts:
                reasons.append(f"{tag}:expired_margin_offset_proof")
                continue

        raw_matched, matched_ok = _resolve_margin_proof_pair_field(
            proof, "verified_matched_notional_frac", "matched_offset_fraction", required=True
        )
        if not matched_ok or not _is_finite_number(raw_matched) or not (0.0 < float(raw_matched) <= 0.50):
            reasons.append(f"{tag}:invalid_or_missing_verified_matched_notional_frac")
            continue
        matched_frac = _canonical_proof_float(raw_matched)

        raw_fin_off = proof.get("verified_financing_offset_fraction", 0.0)
        if raw_fin_off is None:
            raw_fin_off = 0.0
        if not _is_finite_number(raw_fin_off) or not (0.0 <= float(raw_fin_off) <= 0.50):
            reasons.append(f"{tag}:invalid_verified_financing_offset_fraction")
            continue
        fin_off = _canonical_proof_float(raw_fin_off)

        attestation = proof.get("attestation_sha256")
        if not _is_hex_sha256(attestation):
            reasons.append(f"{tag}:missing_or_malformed_attestation_sha256")
            continue
        expected_digest = compute_margin_offset_proof_digest(proof)
        if attestation != expected_digest:
            reasons.append(f"{tag}:attestation_sha256_mismatch")
            continue

        idx_long = PILLAR_INDEX[long_pid]
        idx_short = PILLAR_INDEX[short_pid]
        w_long = float(unit_w[idx_long])
        w_short = float(unit_w[idx_short])
        if w_long <= _EPS or w_short <= _EPS:
            reasons.append(f"{tag}:paired_pillar_zero_exposure")
            continue
        paired_cap = min(w_long, w_short)
        if matched_frac > paired_cap + 1e-12:
            reasons.append(
                f"{tag}:matched_notional_exceeds_paired_exposure:{matched_frac:.6f}>{paired_cap:.6f}"
            )
            continue

        proof_id_clean = proof_id.strip()
        account_id_clean = account_id.strip()
        if proof_id_clean in deduped_by_proof_id:
            prev_rec = deduped_by_proof_id[proof_id_clean]
            if (
                prev_rec["attestation_sha256"] != attestation
                or abs(prev_rec["matched_frac"] - matched_frac) > 1e-12
                or prev_rec["account_id"] != account_id_clean
                or prev_rec["venue"] != venue_clean
                or prev_rec["long_position_id"] != long_pos_clean
                or prev_rec["short_position_id"] != short_pos_clean
            ):
                reasons.append(f"{tag}:conflicting_duplicate_proof_binding")
                continue
        else:
            deduped_by_proof_id[proof_id_clean] = {
                "proof_id": proof_id_clean,
                "account_id": account_id_clean,
                "venue": venue_clean,
                "long_idx": idx_long,
                "short_idx": idx_short,
                "long_position_id": long_pos_clean,
                "short_position_id": short_pos_clean,
                "matched_frac": matched_frac,
                "fin_off": fin_off,
                "attestation_sha256": attestation,
            }

    if reasons:
        return [], reasons

    # Verify strict lot-level uniqueness across (account_id, venue, position_id) AND
    # non-overlapping paired pillar capacity across all distinct proof_ids (zero double-pledging!)
    seen_position_lots: Dict[Tuple[str, str, str], str] = {}
    rem_w = [float(x) for x in unit_w]
    accepted: List[Dict[str, Any]] = []
    for pid_key in sorted(deduped_by_proof_id.keys()):
        rec = deduped_by_proof_id[pid_key]
        long_lot_key = (rec["account_id"], rec["venue"], rec["long_position_id"])
        short_lot_key = (rec["account_id"], rec["venue"], rec["short_position_id"])
        if long_lot_key in seen_position_lots:
            return [], [
                f"{rec['proof_id']}:duplicate_position_lot_pledge:"
                f"{rec['venue']}:{rec['account_id']}:{rec['long_position_id']}"
            ]
        if short_lot_key in seen_position_lots:
            return [], [
                f"{rec['proof_id']}:duplicate_position_lot_pledge:"
                f"{rec['venue']}:{rec['account_id']}:{rec['short_position_id']}"
            ]
        seen_position_lots[long_lot_key] = rec["proof_id"]
        seen_position_lots[short_lot_key] = rec["proof_id"]

        li = rec["long_idx"]
        si = rec["short_idx"]
        mf = rec["matched_frac"]
        if mf > min(rem_w[li], rem_w[si]) + 1e-12:
            return [], [f"{rec['proof_id']}:double_pledged_paired_exposure"]
        rem_w[li] = max(0.0, rem_w[li] - mf)
        rem_w[si] = max(0.0, rem_w[si] - mf)
        accepted.append(rec)

    return accepted, []


def _compute_margin_rates(
    unit_w: Sequence[float],
    verified_venue_margin_offsets: Optional[Union[Mapping[str, Any], Sequence[Mapping[str, Any]]]] = None,
    *,
    decision_ts_ms: Optional[int] = None,
    max_proof_age_ms: int = MAX_DATA_AGE_MS,
) -> Tuple[float, float, bool, List[str]]:
    """Compute `(effective_margin_rate, standalone_margin_rate, verified_offset_applied, rejection_reasons)`.

    Unverified cross-venue, unbound, stale, or over-claimed margin discounts are STRICTLY
    FORBIDDEN: whenever ANY binding is missing or exceeds actual held paired exposure,
    `effective_margin_rate` equals the undiscounted standalone venue-local margin requirement.
    """
    n = len(PILLAR_IDS)
    standalone_rate = math.fsum(unit_w[i] * PILLAR_CATALOG[i].margin_req_rate for i in range(n))
    accepted, reasons = _validate_margin_offset_proof_bundle(
        unit_w,
        verified_venue_margin_offsets,
        decision_ts_ms=decision_ts_ms,
        max_proof_age_ms=max_proof_age_ms,
    )
    if not accepted:
        return standalone_rate, standalone_rate, False, reasons

    total_discount = 0.0
    for rec in accepted:
        sp_l = PILLAR_CATALOG[rec["long_idx"]]
        sp_s = PILLAR_CATALOG[rec["short_idx"]]
        pair_min_mr = min(sp_l.margin_req_rate, sp_s.margin_req_rate)
        pair_min_off = min(sp_l.delta_neutral_offset, sp_s.delta_neutral_offset)
        total_discount += rec["matched_frac"] * pair_min_mr * pair_min_off

    eff_rate = max(0.0, standalone_rate - total_discount)
    applied = bool(total_discount > _EPS and eff_rate < standalone_rate - _EPS)
    return (eff_rate if applied else standalone_rate), standalone_rate, applied, []


def _compute_verified_financing_offset(
    held_lev: Mapping[str, float],
    verified_venue_margin_offsets: Optional[Union[Mapping[str, Any], Sequence[Mapping[str, Any]]]],
    *,
    decision_ts_ms: Optional[int] = None,
    max_proof_age_ms: int = MAX_DATA_AGE_MS,
) -> float:
    """Compute strictly verified financing leverage offset bounded by actual held paired exposure."""
    if not verified_venue_margin_offsets:
        return 0.0
    held_gross = math.fsum(abs(float(held_lev.get(pid, 0.0))) for pid in PILLAR_IDS)
    if held_gross <= _EPS:
        return 0.0
    held_unit = [abs(float(held_lev.get(pid, 0.0))) / held_gross for pid in PILLAR_IDS]
    accepted, _ = _validate_margin_offset_proof_bundle(
        held_unit,
        verified_venue_margin_offsets,
        decision_ts_ms=decision_ts_ms,
        max_proof_age_ms=max_proof_age_ms,
    )
    if not accepted:
        return 0.0
    offset = 0.0
    for rec in accepted:
        if rec["fin_off"] > 0.0:
            # Strictly bounded by verified matched paired notional on that same venue/account
            offset += (held_gross * rec["matched_frac"]) * rec["fin_off"]
    return offset


def _allocate_exact_cents_hamilton(
    nav_dec: Decimal,
    contrib_returns: Sequence[float],
    target_gross_pnl_usd: Decimal,
) -> Dict[str, Decimal]:
    """Deterministically allocate `target_gross_pnl_usd` across pillars to the exact $0.01 cent.

    Uses signed largest-remainder (Hamilton) cent allocation over active pillars so
    `sum(out.values(), Decimal("0.00")) == target_gross_pnl_usd` holds with `$0.00` residual.
    """
    n = len(PILLAR_IDS)
    target_cents = int((target_gross_pnl_usd * Decimal("100")).to_integral_value(rounding=ROUND_HALF_UP))
    base_cents: List[int] = [0] * n
    rem_cents: List[Decimal] = [Decimal("0")] * n
    active_indices: List[int] = []

    for i in range(n):
        cr = contrib_returns[i]
        if cr == 0.0:
            continue
        exact_cents = nav_dec * _to_decimal_exact(cr) * Decimal("100")
        rounded_c = int(exact_cents.to_integral_value(rounding=ROUND_HALF_UP))
        base_cents[i] = rounded_c
        rem_cents[i] = exact_cents - Decimal(rounded_c)
        active_indices.append(i)

    diff = target_cents - sum(base_cents)
    if diff != 0 and active_indices:
        if diff > 0:
            order = sorted(active_indices, key=lambda idx: (-rem_cents[idx], idx))
            step = 1
            count = diff
        else:
            order = sorted(active_indices, key=lambda idx: (rem_cents[idx], idx))
            step = -1
            count = -diff
        m = len(order)
        for k in range(count):
            base_cents[order[k % m]] += step

    out: Dict[str, Decimal] = {}
    for i, pid in enumerate(PILLAR_IDS):
        val = (Decimal(base_cents[i]) * _CENT).quantize(_CENT)
        out[pid] = _DEC_ZERO if val == 0 else val
    return out


def _smooth_dd_throttle(current_dd: float, soft_brake: float, hard_stop: float) -> float:
    """Strictly non-increasing smooth drawdown de-risking multiplier in [0.0, 1.0]."""
    if current_dd <= 0.0:
        return 1.0
    if current_dd >= hard_stop:
        return 0.0
    if current_dd <= soft_brake * 0.5:
        return 1.0
    if current_dd <= soft_brake:
        frac = (current_dd - soft_brake * 0.5) / max(soft_brake * 0.5, 1e-9)
        return 1.0 - 0.18 * frac
    frac = (current_dd - soft_brake) / max(hard_stop - soft_brake, 1e-9)
    return max(0.0, 0.82 * (1.0 - frac))


def allocate_total_system_causal(
    pillar_returns_hist: Union[Mapping[str, Sequence[float]], Sequence[Sequence[float]]],
    pillar_vols_hist: Union[Mapping[str, Any], Sequence[Any]],
    regime_label: str,
    hawkes_score: float,
    vpin_score: float,
    current_dd: float,
    profile: Union[str, VolProfileSpec] = "DYNAMIC_RATCHET_TOTAL",
    *,
    prev_weights: Optional[Mapping[str, float]] = None,
    as_of_index: Optional[int] = None,
    bar_open_ts_ms: Optional[int] = None,
    bar_close_ts_ms: Optional[int] = None,
    arrival_ts_ms: Optional[int] = None,
    decision_ts_ms: Optional[int] = None,
    prior_bar_open_ts_ms: Optional[int] = None,
    prior_decision_ts_ms: Optional[int] = None,
    require_clock: bool = False,
    verified_venue_margin_offsets: Optional[Union[Mapping[str, Any], Sequence[Mapping[str, Any]]]] = None,
    cov_lookback_bars: int = 45,
    cov_shrinkage: float = 0.20,
    single_pillar_cap: float = 0.20,
    single_venue_cap: float = 0.35,
    max_margin_util: float = 0.80,
    rebalance_deadband: float = 0.015,
    live: bool = False,
) -> Dict[str, Any]:
    """Strictly causal 12-pillar master allocator with bandit tilt, regime-vol ratchet, and standalone margin caps.

    Guarantees:
      - Raises `PermissionError` if `live` is not False (`PAPER_SHADOW_ONLY`).
      - Rejects cap overrides exceeding constitutional ceilings (`single_pillar_cap <= 0.20`,
        `single_venue_cap <= 0.35`, `max_margin_util <= 0.90`).
      - Uses ONLY history `<= as_of_index` (bit-for-bit prefix invariant).
      - Fails closed (zero risk weights) on clock violations, NaN/Inf/bool-as-number,
        infeasible polytope caps, negative DD/vol, out-of-range VPIN/Hawkes, or
        `FAIL_CLOSED_HALT` / unknown regime.
      - Enforces standalone undiscounted margin utilization (`<= max_margin_util`)
        unless explicit verified same-venue matched offset proofs are supplied.
    """
    guard_paper_shadow_only(live=live)

    prof = VOL_PROFILES[profile] if isinstance(profile, str) and profile in VOL_PROFILES else (
        profile if isinstance(profile, VolProfileSpec) else None
    )
    if prof is None:
        raise ValueError(f"unknown vol profile {profile!r}; expected one of {VOL_PROFILE_IDS}")

    if not _is_finite_number(single_pillar_cap) or not (
        0.0 < float(single_pillar_cap) <= MAX_CONSTITUTIONAL_PILLAR_CAP + 1e-12
    ):
        raise ValueError(
            f"single_pillar_cap must be in (0.0, {MAX_CONSTITUTIONAL_PILLAR_CAP}], got {single_pillar_cap!r}"
        )
    if not _is_finite_number(single_venue_cap) or not (
        0.0 < float(single_venue_cap) <= MAX_CONSTITUTIONAL_VENUE_CAP + 1e-12
    ):
        raise ValueError(
            f"single_venue_cap must be in (0.0, {MAX_CONSTITUTIONAL_VENUE_CAP}], got {single_venue_cap!r}"
        )
    if not _is_finite_number(max_margin_util) or not (
        0.10 <= float(max_margin_util) <= MAX_CONSTITUTIONAL_MARGIN_UTIL + 1e-12
    ):
        raise ValueError(
            f"max_margin_util must be in [0.10, {MAX_CONSTITUTIONAL_MARGIN_UTIL}], got {max_margin_util!r}"
        )

    eff_pillar_cap = min(float(single_pillar_cap), MAX_CONSTITUTIONAL_PILLAR_CAP)
    eff_venue_cap = min(float(single_venue_cap), MAX_CONSTITUTIONAL_VENUE_CAP)
    eff_max_margin = min(float(max_margin_util), MAX_CONSTITUTIONAL_MARGIN_UTIL)

    def _fail_closed_response(reason: str) -> Dict[str, Any]:
        zeros = {pid: 0.0 for pid in PILLAR_IDS}
        return to_json_safe({
            "engine_id": ENGINE_ID,
            "execution_mode": EXECUTION_MODE,
            "live_order_capable": LIVE_ORDER_CAPABLE,
            "candidate_status": CANDIDATE_STATUS,
            "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
            "profile": prof.profile_id,
            "regime_label": REGIME_FAIL_CLOSED_HALT,
            "fail_closed_triggered": True,
            "fail_closed_reason": reason,
            "normalized_weights": dict(zeros),
            "levered_weights": dict(zeros),
            "gross_leverage": 0.0,
            "target_vol_ann": 0.0,
            "ex_ante_vol_ann": 0.0,
            "enb": 0.0,
            "active_pillar_count": 0,
            "max_pillar_share": 0.0,
            "max_venue_share": 0.0,
            "venue_shares": {},
            "layer_allocations": {
                "layer1_collateral": 0.0,
                "layer2_delta_neutral": 0.0,
                "layer3_tactical_convex": 0.0,
            },
            "standalone_margin_util": 0.0,
            "portfolio_margin_util": 0.0,
            "naive_margin_util": 0.0,
            "margin_efficiency_gain": 0.0,
            "margin_estimation_label": "aggregate_standalone_undiscounted_estimate",
            "verified_margin_offset_applied": False,
            "unverified_margin_discount_applied": False,
            "margin_offset_rejection_reasons": [],
            "bandit_tilts": {pid: 1.0 for pid in PILLAR_IDS},
            "vpin_cancel_shield_active": True,
            "hawkes_throttle_factor": 0.0,
            "dd_throttle_factor": 0.0,
        })

    # Clock validation when required or when any timestamp argument is supplied
    any_clock_supplied = any(
        ts is not None
        for ts in (
            bar_open_ts_ms,
            bar_close_ts_ms,
            arrival_ts_ms,
            decision_ts_ms,
            prior_bar_open_ts_ms,
            prior_decision_ts_ms,
        )
    )
    if require_clock or any_clock_supplied:
        clock_ok, clock_reason = _validate_bar_clock(
            bar_open_ts_ms=bar_open_ts_ms,
            bar_close_ts_ms=bar_close_ts_ms,
            arrival_ts_ms=arrival_ts_ms,
            decision_ts_ms=decision_ts_ms,
            prior_bar_open_ts_ms=prior_bar_open_ts_ms,
            prior_decision_ts_ms=prior_decision_ts_ms,
        )
        if not clock_ok:
            return _fail_closed_response(clock_reason)

    # Fail-closed validation of all scalar telemetry inputs
    if not isinstance(regime_label, str) or regime_label not in VALID_ACTIVE_REGIMES:
        return _fail_closed_response(f"halt_or_unknown_regime:{regime_label!r}")
    if not _is_finite_number(hawkes_score) or not (0.0 <= float(hawkes_score) <= 1.0):
        return _fail_closed_response(f"invalid_hawkes_score:{hawkes_score!r}")
    if not _is_finite_number(vpin_score) or not (0.0 <= float(vpin_score) <= 1.0):
        return _fail_closed_response(f"invalid_vpin_score:{vpin_score!r}")
    if not _is_finite_number(current_dd) or not (0.0 <= float(current_dd) <= 1.0):
        return _fail_closed_response(f"invalid_current_dd:{current_dd!r}")

    rows, rows_ok = _normalize_history_input(
        pillar_returns_hist,
        as_of_index=as_of_index,
        max_window=max(int(cov_lookback_bars), 1),
    )
    if not rows_ok or rows is None:
        return _fail_closed_response("invalid_or_nonfinite_pillar_returns_hist")

    latest_vols, vols_ok = _extract_latest_vols(pillar_vols_hist, as_of_index=as_of_index)
    if not vols_ok or latest_vols is None:
        return _fail_closed_response("invalid_or_nonfinite_pillar_vols_hist")

    hawkes = float(hawkes_score)
    vpin = float(vpin_score)
    dd = float(current_dd)
    n = len(PILLAR_IDS)

    # 1. Causal trailing shrunk covariance & correlation matrix (ONLY rows[-cov_lookback_bars:])
    window = rows[-max(int(cov_lookback_bars), 1) :]
    cov_t, corr_t, cov_vols = compute_causal_covariance(window, shrinkage=cov_shrinkage)
    eff_vols = [0.55 * latest_vols[i] + 0.45 * cov_vols[i] for i in range(n)]

    # 2. Causal online bandit tilt (exponentially-weighted trailing risk-adjusted utility)
    bandit_tilts = [1.0] * n
    if prof.use_bandit_tilt and len(window) >= 8:
        decay = 0.94
        for i in range(n):
            w_sum = 0.0
            ew_mean = 0.0
            wt = 1.0
            for t_rev in range(len(window) - 1, -1, -1):
                ew_mean += wt * window[t_rev][i]
                w_sum += wt
                wt *= decay
            ew_mean /= max(w_sum, _EPS)
            # Conservative shrinkage toward zero to suppress noise-chasing
            shrink_n = len(window) / (len(window) + 30.0)
            z_sr = shrink_n * (ew_mean / max(eff_vols[i], 1e-4)) * math.sqrt(DAYS_PER_YEAR)
            tilt = math.exp(0.14 * max(-2.0, min(2.5, z_sr)))
            bandit_tilts[i] = max(0.72, min(1.38, tilt))

    # 3. Correlation-cluster inverse-vol risk parity + regime + VPIN/Hawkes cancel shield
    vpin_shield_active = vpin >= 0.65 or hawkes >= 0.65
    raw_u = [0.0] * n
    for i, sp in enumerate(PILLAR_CATALOG):
        cluster_load = math.fsum(max(0.0, corr_t[i][j]) for j in range(n))
        # Soft dampened inv-vol so tiny-vol Layer-1 T-bills do not starve all risk budget
        vol_adj = max(eff_vols[i], 0.0028)
        inv_vol = 1.0 / vol_adj
        regime_t = float(sp.regime_tilts.get(regime_label, 1.0))

        # VPIN / Hawkes toxic-flow cancel shield throttles MM/HFT adverse selection
        vpin_mult = 1.0 - sp.vpin_sensitivity * max(0.0, (vpin - 0.55) / 0.45) * 0.72
        hawkes_mult = 1.0 - sp.hawkes_sensitivity * max(0.0, (hawkes - 0.55) / 0.45) * 0.65
        shield_mult = max(0.18, vpin_mult * hawkes_mult)

        # SVI put & crisis-backstop boost for DYNAMIC_RATCHET_TOTAL
        convex_boost = 1.0
        if prof.use_svi_put_boost and sp.pillar_id in CONVEX_CRISIS_OFFSET_IDS:
            if regime_label in (REGIME_HIGH_VOL_STRESS, REGIME_CRISIS_CONTAGION) or vpin_shield_active:
                convex_boost = 1.35 if sp.pillar_id == "svi_options_tail_hedge" else 1.20
            else:
                convex_boost = 1.08

        raw_u[i] = (inv_vol / max(cluster_load, 1.0)) * regime_t * bandit_tilts[i] * shield_mult * convex_boost

    # Project normalized risk weights onto hard single-pillar (<=20%) and single-venue (<=35%) polytope
    unit_w, proj_err = _project_unit_weights_polytope(
        raw_u,
        single_pillar_cap=eff_pillar_cap,
        single_venue_cap=eff_venue_cap,
        min_active_pillars=6,
    )
    if unit_w is None:
        return _fail_closed_response(proj_err)

    # 4. Unit-gross ex-ante annualized volatility from causal covariance
    unit_var_daily = 0.0
    for i in range(n):
        wi = unit_w[i]
        for j in range(n):
            unit_var_daily += wi * unit_w[j] * cov_t[i][j]
    unit_vol_ann = math.sqrt(max(unit_var_daily, 1e-10) * DAYS_PER_YEAR)

    # 5. Dynamic regime-vol ratchet & smooth drawdown de-risking ladder
    dd_throttle = _smooth_dd_throttle(dd, prof.dd_soft_brake, prof.dd_hard_stop)
    hawkes_throttle = 1.0 - 0.42 * max(0.0, (hawkes - 0.55) / 0.45)

    if prof.use_dynamic_ratchet:
        if regime_label == REGIME_CALM_CARRY:
            regime_vol_mult = 1.05
            regime_gross_cap = prof.max_gross
        elif regime_label == REGIME_TRENDING_MOMENTUM:
            regime_vol_mult = 1.00
            regime_gross_cap = prof.max_gross * 0.96
        elif regime_label == REGIME_HIGH_VOL_STRESS:
            regime_vol_mult = 0.58
            regime_gross_cap = 2.60
        else:  # REGIME_CRISIS_CONTAGION
            regime_vol_mult = 0.34
            regime_gross_cap = 1.65
        target_vol = prof.target_vol_ann * regime_vol_mult * dd_throttle * hawkes_throttle
    else:
        # Static vol profiles maintain nominal target vol, scaled only by drawdown brake
        regime_gross_cap = prof.max_gross
        target_vol = prof.target_vol_ann * dd_throttle

    if dd_throttle <= _EPS:
        # Hard drawdown stop: flatten all risk sleeves immediately; retain safe cash/collateral
        gross = 0.0
    else:
        raw_gross = target_vol / max(unit_vol_ann, 0.015)
        if prof.use_dynamic_ratchet:
            gross = min(regime_gross_cap, max(0.50 * dd_throttle, raw_gross))
        else:
            eff_min_gross = prof.min_gross * dd_throttle
            gross = min(regime_gross_cap, max(eff_min_gross, raw_gross))

    # 6. Standalone Undiscounted Margin Ceiling (NO unverified cross-venue or unbound discounts!)
    eff_margin_rate, standalone_margin_rate, verified_offsets_applied, margin_reject_reasons = _compute_margin_rates(
        unit_w,
        verified_venue_margin_offsets=verified_venue_margin_offsets,
        decision_ts_ms=decision_ts_ms,
    )
    if gross > _EPS and eff_margin_rate > _EPS:
        max_gross_by_margin = eff_max_margin / eff_margin_rate
        if gross > max_gross_by_margin:
            gross = max_gross_by_margin

    aim_lev = [unit_w[i] * gross for i in range(n)]

    # 7. Turnover-aware partial rebalancing — risk reductions NEVER blocked!
    is_stress = regime_label in (REGIME_HIGH_VOL_STRESS, REGIME_CRISIS_CONTAGION) or dd >= prof.dd_soft_brake
    if prev_weights is not None:
        prev_vec = [float(prev_weights.get(pid, 0.0)) for pid in PILLAR_IDS]
        prev_gross = math.fsum(abs(x) for x in prev_vec)
        if prev_gross > _EPS:
            if gross <= _EPS or is_stress or gross < prev_gross - 1e-6:
                # Immediate unblockable risk reduction (GROUND_TRUTH.md §4)
                final_lev = [min(aim_lev[i], prev_vec[i]) if aim_lev[i] < prev_vec[i] else (
                    prev_vec[i] + 0.50 * (aim_lev[i] - prev_vec[i]) if not (gross <= _EPS) else 0.0
                ) for i in range(n)]
                tot_lev = math.fsum(final_lev)
                if tot_lev > gross + 1e-9 and tot_lev > _EPS:
                    sc = gross / tot_lev
                    final_lev = [x * sc for x in final_lev]
            else:
                # Calm expansion: Garleanu-Pedersen partial adjustment + deadband
                final_lev = []
                for i in range(n):
                    delta = aim_lev[i] - prev_vec[i]
                    if abs(delta) <= rebalance_deadband * max(gross, 1.0):
                        final_lev.append(prev_vec[i])
                    else:
                        alpha_gp = 0.42
                        final_lev.append(max(0.0, prev_vec[i] + alpha_gp * delta))
                tot_lev = math.fsum(final_lev)
                if tot_lev > gross + 1e-9 and tot_lev > _EPS:
                    sc = gross / tot_lev
                    final_lev = [x * sc for x in final_lev]
        else:
            final_lev = aim_lev
    else:
        final_lev = aim_lev

    # Re-enforce exact polytope caps & standalone margin ceiling after smoothing
    final_gross = math.fsum(final_lev)
    if final_gross > _EPS:
        final_unit, final_proj_err = _project_unit_weights_polytope(
            [x / final_gross for x in final_lev],
            single_pillar_cap=eff_pillar_cap,
            single_venue_cap=eff_venue_cap,
            min_active_pillars=6,
        )
        if final_unit is None:
            return _fail_closed_response(final_proj_err)

        final_eff_mr, final_standalone_mr, verified_offsets_applied, margin_reject_reasons = _compute_margin_rates(
            final_unit,
            verified_venue_margin_offsets=verified_venue_margin_offsets,
            decision_ts_ms=decision_ts_ms,
        )
        if final_eff_mr > _EPS and final_gross * final_eff_mr > eff_max_margin:
            final_gross = eff_max_margin / final_eff_mr
        # Guard against 6-decimal rounding nudging standalone/verified margin over ceiling
        final_lev = [final_unit[i] * final_gross for i in range(n)]
        rounded_lev = [_clean_float(x, 6) for x in final_lev]
        rounded_gross = math.fsum(rounded_lev)
        if rounded_gross > _EPS and verified_offsets_applied:
            rounded_unit = [x / rounded_gross for x in rounded_lev]
            r_eff_mr, _, r_verified_ok, r_rejects = _compute_margin_rates(
                rounded_unit,
                verified_venue_margin_offsets=verified_venue_margin_offsets,
                decision_ts_ms=decision_ts_ms,
            )
            if not r_verified_ok:
                verified_offsets_applied = False
                final_eff_mr = final_standalone_mr
                margin_reject_reasons = r_rejects
            else:
                final_eff_mr = r_eff_mr
        rounded_eff_util = math.fsum(
            rounded_lev[i] * PILLAR_CATALOG[i].margin_req_rate
            for i in range(n)
        ) if not verified_offsets_applied else rounded_gross * final_eff_mr
        if rounded_eff_util > eff_max_margin and final_eff_mr > _EPS:
            final_gross = max(0.0, (eff_max_margin - 1e-6) / final_eff_mr)
            final_lev = [final_unit[i] * final_gross for i in range(n)]
            rounded_lev = [_clean_float(x, 6) for x in final_lev]

        # Strict gross reconciliation & cap verification before emitting active weights
        reconciled_gross = math.fsum(rounded_lev)
        if abs(math.fsum(final_unit) - 1.0) > 1e-9:
            return _fail_closed_response("final_unit_sum_reconciliation_failed")
        if abs(reconciled_gross - final_gross) > 1e-4 * max(1.0, final_gross):
            return _fail_closed_response("final_gross_reconciliation_failed")
        final_gross = reconciled_gross
        final_lev = rounded_lev
    else:
        final_unit = [0.0] * n
        final_lev = [0.0] * n
        final_eff_mr = 0.0
        final_standalone_mr = 0.0
        verified_offsets_applied = False
        margin_reject_reasons = []

    # Telemetry & attribution metrics
    venue_shares: Dict[str, float] = {}
    layer_alloc = {
        "layer1_collateral": 0.0,
        "layer2_delta_neutral": 0.0,
        "layer3_tactical_convex": 0.0,
    }
    for i, sp in enumerate(PILLAR_CATALOG):
        venue_shares[sp.primary_venue] = venue_shares.get(sp.primary_venue, 0.0) + final_unit[i]
        layer_alloc[sp.margin_layer] += final_lev[i]

    ex_ante_var = 0.0
    for i in range(n):
        for j in range(n):
            ex_ante_var += final_lev[i] * final_lev[j] * cov_t[i][j]
    ex_ante_vol = math.sqrt(max(ex_ante_var, 0.0) * DAYS_PER_YEAR)
    enb_val = compute_meucci_enb(final_unit, cov_t) if final_gross > _EPS else 0.0

    standalone_util = math.fsum(final_lev[i] * PILLAR_CATALOG[i].margin_req_rate for i in range(n))
    pm_util = final_gross * final_eff_mr if verified_offsets_applied else standalone_util
    margin_gain = (standalone_util - pm_util) / max(standalone_util, _EPS) if standalone_util > _EPS else 0.0
    margin_label = (
        "verified_venue_local_matched_offset_estimate"
        if verified_offsets_applied
        else "aggregate_standalone_undiscounted_estimate"
    )

    return to_json_safe({
        "engine_id": ENGINE_ID,
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "candidate_status": CANDIDATE_STATUS,
        "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
        "profile": prof.profile_id,
        "regime_label": regime_label,
        "fail_closed_triggered": False,
        "fail_closed_reason": "",
        "normalized_weights": {PILLAR_IDS[i]: _clean_float(final_unit[i], 6) for i in range(n)},
        "levered_weights": {PILLAR_IDS[i]: _clean_float(final_lev[i], 6) for i in range(n)},
        "gross_leverage": _clean_float(final_gross, 6),
        "target_vol_ann": _clean_float(target_vol, 4),
        "ex_ante_vol_ann": _clean_float(ex_ante_vol, 4),
        "enb": _clean_float(enb_val, 4),
        "active_pillar_count": int(sum(1 for u in final_unit if u >= 0.01 - 1e-9)),
        "max_pillar_share": _clean_float(max(final_unit) if final_unit else 0.0, 6),
        "max_venue_share": _clean_float(max(venue_shares.values()) if venue_shares else 0.0, 6),
        "venue_shares": {k: _clean_float(v, 6) for k, v in sorted(venue_shares.items())},
        "layer_allocations": {k: _clean_float(v, 4) for k, v in layer_alloc.items()},
        "standalone_margin_util": _clean_float(standalone_util, 4),
        "portfolio_margin_util": _clean_float(pm_util, 4),
        "naive_margin_util": _clean_float(standalone_util, 4),
        "margin_efficiency_gain": _clean_float(max(0.0, margin_gain), 4),
        "margin_estimation_label": margin_label,
        "verified_margin_offset_applied": bool(verified_offsets_applied),
        "unverified_margin_discount_applied": False,
        "margin_offset_rejection_reasons": list(margin_reject_reasons),
        "bandit_tilts": {PILLAR_IDS[i]: _clean_float(bandit_tilts[i], 4) for i in range(n)},
        "vpin_cancel_shield_active": bool(vpin_shield_active),
        "hawkes_throttle_factor": _clean_float(hawkes_throttle, 4),
        "dd_throttle_factor": _clean_float(dd_throttle, 4),
    })


# ---------------------------------------------------------------------------
# Deterministic 730-Day Multi-Regime Panel Generator (Normal + Crisis Corr)
# ---------------------------------------------------------------------------
def generate_total_system_panel(
    n_days: int = 730,
    seed: int = 20261122,
    live_haircut_enabled: bool = True,
) -> Dict[str, Any]:
    """Generate a deterministic, realistic 730-day 12-pillar daily panel with crisis correlation convergence.

    Uses exact Cholesky factorization of `build_12_pillar_correlation_matrix(False)`
    in calm/trending regimes and `build_12_pillar_correlation_matrix(True)` during
    stress/crisis windows, embedding realistic fat tails, funding cycles, and
    convex crisis-offset payoffs on `svi_options_tail_hedge`, `oracle_mark_backstop_arb`,
    and `onchain_atomic_mev_keeper`.
    """
    if isinstance(n_days, bool) or not isinstance(n_days, int) or n_days < 30:
        raise ValueError(f"n_days must be an integer >= 30, got {n_days!r}")

    rng = random.Random(int(seed))
    chol_normal = cholesky_decompose(build_12_pillar_correlation_matrix(stress_mode=False))
    chol_crisis = cholesky_decompose(build_12_pillar_correlation_matrix(stress_mode=True))

    n = len(PILLAR_IDS)
    base_ts_ms = 1_732_233_600_000  # 2024-11-22T00:00:00Z (naive UTC daily open label)

    # Pre-schedule realistic multi-regime windows across 730 days (2 years)
    # including 3 distinct crisis/contagion episodes and 4 high-vol stress windows
    def _regime_for_day(t: int) -> Tuple[str, float]:
        # Scale window coordinates proportionally if n_days != 730
        u = t / float(max(n_days, 1))
        if (0.15 <= u < 0.175) or (0.51 <= u < 0.535) or (0.82 <= u < 0.845):
            return REGIME_CRISIS_CONTAGION, 0.85
        if (0.13 <= u < 0.19) or (0.35 <= u < 0.38) or (0.49 <= u < 0.55) or (0.80 <= u < 0.86):
            return REGIME_HIGH_VOL_STRESS, 0.42
        if (0.22 <= u < 0.33) or (0.58 <= u < 0.72) or (0.88 <= u < 0.96):
            return REGIME_TRENDING_MOMENTUM, 0.0
        return REGIME_CALM_CARRY, 0.0

    pillar_gross_returns: Dict[str, List[float]] = {pid: [] for pid in PILLAR_IDS}
    pillar_net_pre_rebal: Dict[str, List[float]] = {pid: [] for pid in PILLAR_IDS}
    pillar_vols: Dict[str, List[float]] = {pid: [] for pid in PILLAR_IDS}
    settled_funding_cashflows: Dict[str, List[float]] = {pid: [] for pid in PILLAR_IDS}
    context_bars: List[TotalSystemContextBar] = []

    ewma_var = [(sp.ann_vol_ref / math.sqrt(DAYS_PER_YEAR)) ** 2 for sp in PILLAR_CATALOG]
    ewma_lam = 0.94

    for t in range(n_days):
        regime, shock_int = _regime_for_day(t)
        is_crisis = regime == REGIME_CRISIS_CONTAGION
        is_stress = regime in (REGIME_HIGH_VOL_STRESS, REGIME_CRISIS_CONTAGION)
        chol = chol_crisis if is_crisis else chol_normal

        # Draw standard normal vector; apply Student-t-like vol multiplier in crises
        z_indep = [rng.gauss(0.0, 1.0) for _ in range(n)]
        corr_shocks = [
            math.fsum(chol[i][k] * z_indep[k] for k in range(i + 1))
            for i in range(n)
        ]

        # Shared directional crypto shock in stress/crisis regimes
        if is_crisis:
            btc_ret = -0.048 + rng.gauss(0.0, 0.045)
            rv_ann = 0.98 + rng.uniform(0.0, 0.35)
            hawkes = min(1.0, 0.76 + rng.uniform(-0.04, 0.22))
            vpin = min(1.0, 0.74 + rng.uniform(-0.04, 0.22))
            funding_surplus = max(0.0, 0.00004 + rng.uniform(-0.00004, 0.00008))
            vol_mult = 1.95
        elif is_stress:
            btc_ret = -0.016 + rng.gauss(0.0, 0.032)
            rv_ann = 0.74 + rng.uniform(0.0, 0.20)
            hawkes = min(1.0, 0.58 + rng.uniform(-0.06, 0.18))
            vpin = min(1.0, 0.56 + rng.uniform(-0.06, 0.18))
            funding_surplus = max(0.0, 0.00018 + rng.uniform(-0.00008, 0.00015))
            vol_mult = 1.40
        elif regime == REGIME_TRENDING_MOMENTUM:
            btc_ret = 0.0045 + rng.gauss(0.0, 0.024)
            rv_ann = 0.48 + rng.uniform(-0.06, 0.10)
            hawkes = max(0.0, 0.26 + rng.uniform(-0.08, 0.14))
            vpin = max(0.0, 0.28 + rng.uniform(-0.08, 0.14))
            funding_surplus = max(0.0, 0.00052 + rng.uniform(-0.00012, 0.00025))
            vol_mult = 1.05
        else:
            btc_ret = 0.0006 + rng.gauss(0.0, 0.017)
            rv_ann = 0.34 + rng.uniform(-0.05, 0.08)
            hawkes = max(0.0, 0.18 + rng.uniform(-0.06, 0.12))
            vpin = max(0.0, 0.22 + rng.uniform(-0.06, 0.12))
            funding_surplus = max(0.0, 0.00042 + rng.uniform(-0.00010, 0.00020))
            vol_mult = 0.92

        ev_ts = base_ts_ms + t * DAY_MS
        close_ts = ev_ts + DAY_MS
        arrival_ts = close_ts + 400       # Explicit arrival latency AFTER daily bar close
        decision_ts = close_ts + 1_000    # Explicit decision clock >= arrival_ts
        funding_surplus_r = round(funding_surplus, 7)
        context_bars.append(
            TotalSystemContextBar(
                event_ts_ms=ev_ts,
                arrival_ts_ms=arrival_ts,
                regime_label=regime,
                btc_ret=round(btc_ret, 6),
                realized_vol_ann=round(rv_ann, 4),
                hawkes_score=round(hawkes, 4),
                vpin_score=round(vpin, 4),
                funding_surplus_rate=funding_surplus_r,
                crisis_shock_intensity=round(shock_int, 4),
                bar_open_ts_ms=ev_ts,
                bar_close_ts_ms=close_ts,
                decision_ts_ms=decision_ts,
            )
        )

        for i, sp in enumerate(PILLAR_CATALOG):
            # Record causal pre-bar vol estimate BEFORE observing bar t return
            pillar_vols[sp.pillar_id].append(round(math.sqrt(max(ewma_var[i], 1e-9)), 6))

            mu_daily_gross = sp.gross_ann_return_ref / DAYS_PER_YEAR
            sd_daily = (sp.ann_vol_ref / math.sqrt(DAYS_PER_YEAR)) * vol_mult

            # Regime-conditional economic mechanics
            regime_drift_adj = 0.0
            if is_crisis:
                if sp.pillar_id == "svi_options_tail_hedge":
                    # Convex OTM put + skew spike payoff in crashes
                    regime_drift_adj = 0.0095 * shock_int + max(0.0, -btc_ret) * 0.24
                elif sp.pillar_id == "oracle_mark_backstop_arb":
                    # Forced-liquidation HLP backstop & mark/oracle dislocation harvest
                    regime_drift_adj = 0.0072 * shock_int + max(0.0, -btc_ret) * 0.14
                elif sp.pillar_id == "onchain_atomic_mev_keeper":
                    # DeFi lending liquidation keeper & cross-DEX dislocation surge
                    regime_drift_adj = 0.0055 * shock_int + max(0.0, -btc_ret) * 0.10
                elif sp.pillar_id == "yield_collateral_base":
                    # Mild stablecoin depeg noise on collateral
                    regime_drift_adj = -0.0006 * shock_int
                else:
                    # Crowded carry/MM/basis/spread drawdown pressure during correlation spike
                    regime_drift_adj = -0.0042 * shock_int + sp.crisis_beta * btc_ret * 0.65
            elif is_stress:
                if sp.pillar_id in CONVEX_CRISIS_OFFSET_IDS:
                    regime_drift_adj = 0.0022 * shock_int
                elif sp.pillar_id != "yield_collateral_base":
                    regime_drift_adj = -0.0011 * shock_int
            elif regime == REGIME_TRENDING_MOMENTUM:
                if sp.pillar_id in ("hl_core_perp_carry_trend", "intraday_breadth_mtf"):
                    regime_drift_adj = 0.00035
            else:
                if sp.pillar_id in ("intafaced_house_mm", "maker_rebate_queue_hft", "cross_venue_funding_basis", "implied_funding_swaps"):
                    regime_drift_adj = 0.00018

            # Honest live-deployment haircut + partial-fill reality applied to expected alpha
            # edge (NEVER asymmetrically clipping random zero-mean Gaussian noise!).
            raw_edge = mu_daily_gross + regime_drift_adj
            raw_gross = raw_edge + sd_daily * corr_shocks[i]
            if live_haircut_enabled:
                edge_mult = (1.0 - sp.live_haircut_frac) * sp.fill_efficiency
                adj_edge = raw_edge * edge_mult if raw_edge > 0.0 else raw_edge * (1.0 + 0.05)
                vol_scale = math.sqrt(sp.fill_efficiency)
                post_haircut = adj_edge + sd_daily * vol_scale * corr_shocks[i]
            else:
                edge_mult = 1.0
                post_haircut = raw_gross

            post_haircut_r = round(post_haircut, 8)
            pillar_gross_returns[sp.pillar_id].append(round(raw_gross, 8))
            pillar_net_pre_rebal[sp.pillar_id].append(post_haircut_r)

            # Separately booked causal settled funding cash-flow component strictly embedded
            # in and bounded by funding-capable pillars' booked bar returns (separated from price PnL).
            if sp.generates_funding_surplus:
                booked_funding_cf = round(
                    max(0.0, min(funding_surplus_r * edge_mult, post_haircut_r)),
                    8,
                )
            else:
                booked_funding_cf = 0.0
            settled_funding_cashflows[sp.pillar_id].append(booked_funding_cf)

            # Update causal EWMA variance for t + 1
            ewma_var[i] = ewma_lam * ewma_var[i] + (1.0 - ewma_lam) * (post_haircut * post_haircut)

    return {
        "n_days": n_days,
        "seed": int(seed),
        "live_haircut_enabled": bool(live_haircut_enabled),
        "pillar_gross_returns": pillar_gross_returns,
        "pillar_returns": pillar_net_pre_rebal,
        "pillar_vols": pillar_vols,
        "settled_funding_cashflows": settled_funding_cashflows,
        "context_bars": context_bars,
    }


# ---------------------------------------------------------------------------
# Institutional Tail Risk, PSR/DSR & CSCV PBO Statistics (Pure Stdlib)
# ---------------------------------------------------------------------------
def _historical_var_cvar(sorted_losses: Sequence[float], alpha: float) -> Tuple[float, float]:
    n = len(sorted_losses)
    if n == 0:
        return 0.0, 0.0
    if n == 1:
        return sorted_losses[0], sorted_losses[0]
    h = alpha * (n - 1)
    k = int(math.floor(h))
    frac = h - k
    var_val = (1.0 - frac) * sorted_losses[k] + frac * sorted_losses[min(k + 1, n - 1)]

    tail_mass = (1.0 - alpha) * n
    m = int(math.floor(tail_mass))
    delta = tail_mass - m
    if m <= 0:
        cvar_val = sorted_losses[-1]
    else:
        tail_sum = math.fsum(sorted_losses[n - m :])
        if delta > 0.0 and (n - m - 1) >= 0:
            tail_sum += delta * sorted_losses[n - m - 1]
        cvar_val = tail_sum / tail_mass
    return var_val, max(cvar_val, var_val)


def compute_institutional_metrics(
    returns: Sequence[float],
    *,
    periods_per_year: int = DAYS_PER_YEAR,
    n_trials: int = FIRM_REGISTRY_TRIALS,
    firm_sr_sd: float = FIRM_SR_SD,
) -> Dict[str, Any]:
    """Compute exact Sharpe, Sortino, Calmar, Omega, VaR/CVaR 95/99, Ulcer, PSR, DSR."""
    n = len(returns)
    if n < 2:
        return to_json_safe({
            "n_bars": n,
            "cumulative_return": 0.0,
            "annualized_return": 0.0,
            "cagr": 0.0,
            "avg_daily_geo_return": 0.0,
            "annualized_vol": 0.0,
            "sharpe": 0.0,
            "sortino": 0.0,
            "calmar": 0.0,
            "omega": 1.0,
            "max_drawdown": 0.0,
            "max_dd_duration_bars": 0,
            "ulcer_index": 0.0,
            "var_95": 0.0,
            "cvar_95": 0.0,
            "var_99": 0.0,
            "cvar_99": 0.0,
            "skewness": 0.0,
            "excess_kurtosis": 0.0,
            "psr": 0.5,
            "dsr": 0.0,
            "expected_max_sharpe_ann": 0.0,
        })

    clean = [float(r) for r in returns]
    mean_r = math.fsum(clean) / n
    var_r = math.fsum((r - mean_r) ** 2 for r in clean) / (n - 1)
    sd_r = math.sqrt(max(var_r, 0.0))
    ann_ret = mean_r * periods_per_year
    ann_vol = sd_r * math.sqrt(periods_per_year)
    sr_bar = mean_r / sd_r if sd_r > _EPS else 0.0
    sharpe = sr_bar * math.sqrt(periods_per_year)

    down_sd = math.sqrt(math.fsum(r * r for r in clean if r < 0.0) / n)
    sortino = (mean_r / down_sd) * math.sqrt(periods_per_year) if down_sd > _EPS else (
        _MAX_FINITE_RATIO if mean_r > _EPS else 0.0
    )

    eq = 1.0
    peak = 1.0
    max_dd = 0.0
    cur_dur = 0
    max_dur = 0
    dd_sq_sum = 0.0
    for r in clean:
        eq = max(0.0, eq * (1.0 + r))
        if eq > peak:
            peak = eq
        dd = (peak - eq) / peak if peak > _EPS else 1.0
        dd = min(max(dd, 0.0), 1.0)
        if dd > max_dd:
            max_dd = dd
        if eq < peak - _EPS:
            cur_dur += 1
            if cur_dur > max_dur:
                max_dur = cur_dur
        else:
            cur_dur = 0
        dd_sq_sum += (dd * 100.0) ** 2

    years = n / float(periods_per_year)
    if eq <= 0.0:
        cagr = -1.0
        avg_daily_geo = -1.0
    else:
        cagr = math.exp(math.log(eq) / years) - 1.0
        avg_daily_geo = math.exp(math.log(eq) / n) - 1.0
    ulcer = math.sqrt(dd_sq_sum / n)
    calmar = max(-_MAX_FINITE_RATIO, min(_MAX_FINITE_RATIO, cagr / max_dd)) if max_dd > 1e-9 else 0.0

    gains = math.fsum(max(r, 0.0) for r in clean)
    losses_sum = math.fsum(max(-r, 0.0) for r in clean)
    omega = min(_MAX_FINITE_RATIO, gains / losses_sum) if losses_sum > _EPS else _MAX_FINITE_RATIO

    sorted_losses = sorted(-r for r in clean)
    var_95, cvar_95 = _historical_var_cvar(sorted_losses, 0.95)
    var_99, cvar_99 = _historical_var_cvar(sorted_losses, 0.99)
    var_99 = max(var_99, var_95)
    cvar_99 = max(cvar_99, cvar_95, var_99)

    skew = 0.0
    ex_kurt = 0.0
    if sd_r > _EPS and n >= 4:
        z_vals = [(r - mean_r) / sd_r for r in clean]
        m3 = math.fsum(z ** 3 for z in z_vals)
        skew = (n / ((n - 1.0) * (n - 2.0))) * m3
        m4 = math.fsum(z ** 4 for z in z_vals)
        term1 = (n * (n + 1.0)) / ((n - 1.0) * (n - 2.0) * (n - 3.0)) * m4
        term2 = (3.0 * (n - 1.0) ** 2) / ((n - 2.0) * (n - 3.0))
        ex_kurt = term1 - term2

    # Bailey & Lopez de Prado PSR & DSR at firm trial registry (N=320, sigma_SR=0.91)
    if n_trials <= 1 or firm_sr_sd <= 0.0:
        sr0_bar = 0.0
    else:
        p1 = min(1.0 - 1e-15, max(1e-15, 1.0 - 1.0 / n_trials))
        p2 = min(1.0 - 1e-15, max(1e-15, 1.0 - 1.0 / (n_trials * math.e)))
        z1 = _STD_NORM.inv_cdf(p1)
        z2 = _STD_NORM.inv_cdf(p2)
        sr0_bar = (firm_sr_sd / math.sqrt(periods_per_year)) * ((1.0 - EULER_GAMMA) * z1 + EULER_GAMMA * z2)
    sr0_ann = sr0_bar * math.sqrt(periods_per_year)

    if n < 10 or sd_r <= _EPS:
        psr, dsr = 0.5, 0.0
    else:
        pearson_kurt = ex_kurt + 3.0
        denom_sq = max(1e-12, 1.0 - skew * sr_bar + ((pearson_kurt - 1.0) / 4.0) * (sr_bar * sr_bar))
        sr_se = math.sqrt(denom_sq / (n - 1.0))
        psr = _STD_NORM.cdf(sr_bar / sr_se)
        dsr = _STD_NORM.cdf((sr_bar - sr0_bar) / sr_se)

    return to_json_safe({
        "n_bars": int(n),
        "cumulative_return": _clean_float(eq - 1.0, 6),
        "annualized_return": _clean_float(ann_ret, 6),
        "cagr": _clean_float(cagr, 6),
        "avg_daily_geo_return": _clean_float(avg_daily_geo, 6),
        "annualized_vol": _clean_float(ann_vol, 6),
        "sharpe": _clean_float(sharpe, 4),
        "sortino": _clean_float(sortino, 4),
        "calmar": _clean_float(calmar, 4),
        "omega": _clean_float(omega, 4),
        "max_drawdown": _clean_float(max_dd, 6),
        "max_dd_duration_bars": int(max_dur),
        "ulcer_index": _clean_float(ulcer, 4),
        "var_95": _clean_float(var_95, 6),
        "cvar_95": _clean_float(cvar_95, 6),
        "var_99": _clean_float(var_99, 6),
        "cvar_99": _clean_float(cvar_99, 6),
        "skewness": _clean_float(skew, 4),
        "excess_kurtosis": _clean_float(ex_kurt, 4),
        "psr": _clean_float(psr, 4),
        "dsr": _clean_float(dsr, 4),
        "expected_max_sharpe_ann": _clean_float(sr0_ann, 4),
    })


def compute_cscv_pbo(
    candidate_returns: Mapping[str, Sequence[float]],
    n_blocks: int = 8,
) -> Dict[str, Any]:
    """Compute Bailey et al. (2014) Probability of Backtest Overfitting (CSCV PBO)."""
    if n_blocks < 4 or n_blocks % 2 != 0:
        raise ValueError("n_blocks must be an even integer >= 4")
    names = sorted(candidate_returns.keys())
    m = len(names)
    if m < 2:
        raise ValueError("need at least 2 candidate series for CSCV PBO")
    t_len = len(candidate_returns[names[0]])
    if any(len(candidate_returns[nm]) != t_len for nm in names):
        raise ValueError("all candidate series must have identical length")
    block_len = t_len // n_blocks
    if block_len < 4:
        raise ValueError("series too short for requested n_blocks")

    usable_t = block_len * n_blocks
    blocks: List[List[List[float]]] = [
        [list(candidate_returns[nm][b * block_len : (b + 1) * block_len]) for b in range(n_blocks)]
        for nm in names
    ]

    def _sr(vals: Sequence[float]) -> float:
        k = len(vals)
        mu = math.fsum(vals) / k
        var = math.fsum((x - mu) ** 2 for x in vals) / max(k - 1, 1)
        sd = math.sqrt(max(var, 0.0))
        return (mu / sd) * math.sqrt(DAYS_PER_YEAR) if sd > _EPS else 0.0

    half = n_blocks // 2
    all_idx = set(range(n_blocks))
    logits: List[float] = []
    underperform = 0
    for tr_combo in itertools.combinations(range(n_blocks), half):
        te_combo = sorted(all_idx - set(tr_combo))
        is_srs = [_sr([x for b in tr_combo for x in blocks[c][b]]) for c in range(m)]
        oos_srs = [_sr([x for b in te_combo for x in blocks[c][b]]) for c in range(m)]
        best_is = max(range(m), key=lambda i: (is_srs[i], -i))
        best_oos = oos_srs[best_is]
        rank = 1 + sum(1 for v in oos_srs if v < best_oos)
        omega = min(max(rank / float(m + 1), 1e-6), 1.0 - 1e-6)
        logit = math.log(omega / (1.0 - omega))
        logits.append(logit)
        if logit <= 0.0:
            underperform += 1

    n_splits = len(logits)
    logits_sorted = sorted(logits)
    return to_json_safe({
        "pbo": _clean_float(underperform / float(max(n_splits, 1)), 4),
        "median_logit": _clean_float(logits_sorted[n_splits // 2] if logits_sorted else 0.0, 4),
        "n_blocks": int(n_blocks),
        "n_cscv_splits": int(n_splits),
        "candidate_count": int(m),
    })


# ---------------------------------------------------------------------------
# Full 730-Day Strictly Causal Total-System Replay (`simulate_total_apex_system`)
# ---------------------------------------------------------------------------
def _run_total_system_replay(
    *,
    starting_capital_usd: Union[float, int, Decimal],
    cost_mult: float,
    profile: Union[str, VolProfileSpec],
    panel: Mapping[str, Any],
    effective_live_haircut: Union[bool, str],
    decision_timestamps_ms: Optional[Sequence[Optional[int]]] = None,
    verified_venue_margin_offsets: Optional[Union[Mapping[str, Any], Sequence[Mapping[str, Any]]]] = None,
    single_pillar_cap: float = 0.20,
    single_venue_cap: float = 0.35,
    max_margin_util: float = 0.80,
    initial_valid_ret_rows: Optional[Sequence[Sequence[float]]] = None,
    initial_valid_vol_rows: Optional[Sequence[Sequence[float]]] = None,
    initial_prev_lev: Optional[Mapping[str, float]] = None,
    initial_prior_open_ts_ms: Optional[int] = None,
    initial_prior_decision_ts_ms: Optional[int] = None,
    initial_pending_halt_flatten: bool = False,
    min_bars: int = 12,
    return_internal_state: bool = False,
) -> Dict[str, Any]:
    """Core strictly causal multi-pillar replay engine with exact Decimal accounting."""
    start_nav_dec = _to_decimal_cents(starting_capital_usd, rounding=ROUND_HALF_UP)
    if start_nav_dec <= _DEC_ZERO:
        raise ValueError(f"starting_capital_usd must be > 0, got {starting_capital_usd!r}")
    c_mult = _ensure_finite_float(cost_mult, "cost_mult")
    if c_mult <= 0.0:
        raise ValueError(f"cost_mult must be > 0, got {cost_mult!r}")

    prof = VOL_PROFILES[profile] if isinstance(profile, str) and profile in VOL_PROFILES else (
        profile if isinstance(profile, VolProfileSpec) else None
    )
    if prof is None:
        raise ValueError(f"unknown vol profile {profile!r}; expected one of {VOL_PROFILE_IDS}")

    if not _is_finite_number(single_pillar_cap) or not (
        0.0 < float(single_pillar_cap) <= MAX_CONSTITUTIONAL_PILLAR_CAP + 1e-12
    ):
        raise ValueError(
            f"single_pillar_cap must be in (0.0, {MAX_CONSTITUTIONAL_PILLAR_CAP}], got {single_pillar_cap!r}"
        )
    if not _is_finite_number(single_venue_cap) or not (
        0.0 < float(single_venue_cap) <= MAX_CONSTITUTIONAL_VENUE_CAP + 1e-12
    ):
        raise ValueError(
            f"single_venue_cap must be in (0.0, {MAX_CONSTITUTIONAL_VENUE_CAP}], got {single_venue_cap!r}"
        )
    if not _is_finite_number(max_margin_util) or not (
        0.10 <= float(max_margin_util) <= MAX_CONSTITUTIONAL_MARGIN_UTIL + 1e-12
    ):
        raise ValueError(
            f"max_margin_util must be in [0.10, {MAX_CONSTITUTIONAL_MARGIN_UTIL}], got {max_margin_util!r}"
        )

    ctx_bars: Sequence[Any] = panel["context_bars"]
    t_len = len(ctx_bars)
    if t_len < min_bars:
        raise ValueError(f"panel must contain at least {min_bars} bars, got {t_len}")

    p_returns: Mapping[str, Sequence[Any]] = panel["pillar_returns"]
    p_vols: Mapping[str, Sequence[Any]] = panel["pillar_vols"]
    if not isinstance(p_returns, Mapping) or any(pid not in p_returns for pid in PILLAR_IDS):
        raise ValueError("panel['pillar_returns'] must contain all 12 PILLAR_IDS")
    if not isinstance(p_vols, Mapping) or any(pid not in p_vols for pid in PILLAR_IDS):
        raise ValueError("panel['pillar_vols'] must contain all 12 PILLAR_IDS")

    panel_decision_ts = panel.get("decision_timestamps_ms")
    panel_settled_funding_cf = panel.get("settled_funding_cashflows")
    n = len(PILLAR_IDS)
    zero_w: Dict[str, float] = {pid: 0.0 for pid in PILLAR_IDS}

    nav_dec = start_nav_dec
    peak_nav_dec = start_nav_dec

    gross_returns: List[float] = []
    net_returns: List[float] = []
    nav_history_usd: List[str] = []
    daily_net_pnl_usd_list: List[Decimal] = []
    weight_history: List[Dict[str, float]] = []
    levered_weight_history: List[Dict[str, float]] = []
    actual_held_weight_history: List[Dict[str, float]] = []
    actual_held_gross_history: List[float] = []
    pending_halt_flatten_history: List[bool] = []
    halt_flatten_executed_bar_indices: List[int] = []
    regime_history: List[str] = []
    gross_history: List[float] = []
    enb_history: List[float] = []
    margin_util_history: List[float] = []
    standalone_margin_util_history: List[float] = []
    turnover_history: List[float] = []
    naive_turnover_history: List[float] = []
    bandit_tilts_history: List[Dict[str, float]] = []
    held_put_nav_frac_history: List[float] = []
    fail_closed_events: List[Dict[str, Any]] = []
    excluded_bar_indices: List[int] = []

    total_gross_pnl_dec = _DEC_ZERO
    total_exec_cost_dec = _DEC_ZERO
    total_financing_dec = _DEC_ZERO
    total_put_spend_dec = _DEC_ZERO
    total_put_payoff_dec = _DEC_ZERO
    total_raw_funding_indicator_dec = _DEC_ZERO
    total_settled_funding_cf_dec = _DEC_ZERO
    total_reconciled_pos_funding_dec = _DEC_ZERO
    total_purchased_put_notional_dec = _DEC_ZERO
    total_liq_clip_dec = _DEC_ZERO
    principal_borrowed_for_puts_dec = _DEC_ZERO

    pillar_pnl_contrib_dec: Dict[str, Decimal] = {pid: _DEC_ZERO for pid in PILLAR_IDS}
    valid_ret_rows: List[List[float]] = [list(r) for r in initial_valid_ret_rows] if initial_valid_ret_rows else []
    valid_vol_rows: List[List[float]] = [list(r) for r in initial_valid_vol_rows] if initial_valid_vol_rows else []
    last_accepted_bar_open_ts_ms: Optional[int] = initial_prior_open_ts_ms
    last_accepted_decision_ts_ms: Optional[int] = initial_prior_decision_ts_ms
    actual_held_weights: Dict[str, float] = (
        {pid: float(initial_prev_lev.get(pid, 0.0)) for pid in PILLAR_IDS}
        if initial_prev_lev is not None
        else dict(zero_w)
    )
    pending_halt_flatten: bool = bool(initial_pending_halt_flatten)
    any_verified_margin_offset_applied: bool = False
    last_bandit_tilts: Dict[str, float] = {pid: 1.0 for pid in PILLAR_IDS}
    active_put_tranches: List[Dict[str, Any]] = []
    liquidated = False

    yr1_nav_dec: Optional[Decimal] = None
    yr2_nav_dec: Optional[Decimal] = None

    for t in range(t_len):
        ctx = ctx_bars[t]

        # ------------------------------------------------------------------
        # 0. Pre-settlement clock & raw telemetry validation (one bar at a time,
        #    strictly BEFORE any coercion, NAV settlement, or allocator update)
        # ------------------------------------------------------------------
        fail_reason: Optional[str] = None
        bar_open: Any = None
        bar_close: Any = None
        arrival: Any = None
        decision: Any = None

        if not isinstance(ctx, TotalSystemContextBar):
            fail_reason = f"invalid_context_bar_type:{type(ctx).__name__}"
        else:
            raw_bar_open = ctx.bar_open_ts_ms
            raw_event_ts = ctx.event_ts_ms
            if raw_bar_open is not None and raw_event_ts is not None:
                if not (_is_valid_ts_ms(raw_bar_open) and _is_valid_ts_ms(raw_event_ts)) or raw_bar_open != raw_event_ts:
                    fail_reason = f"inconsistent_bar_open_and_event_ts_ms:{raw_bar_open!r}!={raw_event_ts!r}"
                else:
                    bar_open = raw_bar_open
            else:
                bar_open = raw_bar_open if raw_bar_open is not None else raw_event_ts

            bar_close = ctx.bar_close_ts_ms
            arrival = ctx.arrival_ts_ms
            if decision_timestamps_ms is not None:
                decision = decision_timestamps_ms[t] if t < len(decision_timestamps_ms) else None
            elif ctx.decision_ts_ms is not None:
                decision = ctx.decision_ts_ms
            elif isinstance(panel_decision_ts, Sequence) and not isinstance(panel_decision_ts, (str, bytes)) and t < len(panel_decision_ts):
                decision = panel_decision_ts[t]
            else:
                decision = None

            if fail_reason is None:
                clock_ok, clock_reason = _validate_bar_clock(
                    bar_open_ts_ms=bar_open,
                    bar_close_ts_ms=bar_close,
                    arrival_ts_ms=arrival,
                    decision_ts_ms=decision,
                    prior_bar_open_ts_ms=last_accepted_bar_open_ts_ms,
                    prior_decision_ts_ms=last_accepted_decision_ts_ms,
                )
                if not clock_ok:
                    fail_reason = clock_reason

            if fail_reason is None:
                if not isinstance(ctx.regime_label, str) or ctx.regime_label not in VALID_ACTIVE_REGIMES:
                    fail_reason = f"halt_or_unknown_regime:{ctx.regime_label!r}"
                elif not _is_finite_number(ctx.btc_ret) or float(ctx.btc_ret) < -1.0:
                    fail_reason = f"invalid_btc_ret:{ctx.btc_ret!r}"
                elif not _is_finite_number(ctx.realized_vol_ann) or float(ctx.realized_vol_ann) < 0.0:
                    fail_reason = f"invalid_realized_vol_ann:{ctx.realized_vol_ann!r}"
                elif not _is_finite_number(ctx.hawkes_score) or not (0.0 <= float(ctx.hawkes_score) <= 1.0):
                    fail_reason = f"invalid_hawkes_score:{ctx.hawkes_score!r}"
                elif not _is_finite_number(ctx.vpin_score) or not (0.0 <= float(ctx.vpin_score) <= 1.0):
                    fail_reason = f"invalid_vpin_score:{ctx.vpin_score!r}"
                elif not _is_finite_number(ctx.funding_surplus_rate):
                    fail_reason = f"invalid_funding_surplus_rate:{ctx.funding_surplus_rate!r}"
                elif not _is_finite_number(ctx.crisis_shock_intensity) or not (0.0 <= float(ctx.crisis_shock_intensity) <= 1.0):
                    fail_reason = f"invalid_crisis_shock_intensity:{ctx.crisis_shock_intensity!r}"

            if fail_reason is None:
                for pid in PILLAR_IDS:
                    r_seq = p_returns[pid]
                    v_seq = p_vols[pid]
                    if t >= len(r_seq):
                        fail_reason = f"missing_pillar_return:{pid}"
                        break
                    if t >= len(v_seq):
                        fail_reason = f"missing_pillar_vol:{pid}"
                        break
                    raw_r = r_seq[t]
                    raw_v = v_seq[t]
                    if not _is_finite_number(raw_r):
                        fail_reason = f"invalid_pillar_return:{pid}:{raw_r!r}"
                        break
                    if not _is_finite_number(raw_v) or float(raw_v) < 0.0:
                        fail_reason = f"invalid_pillar_vol:{pid}:{raw_v!r}"
                        break

            # Pre-bar validation of separately booked settled_funding_cashflows (if supplied)
            if fail_reason is None and panel_settled_funding_cf is not None:
                if isinstance(panel_settled_funding_cf, Mapping):
                    for pid in PILLAR_IDS:
                        if pid not in panel_settled_funding_cf:
                            continue
                        cf_seq = panel_settled_funding_cf[pid]
                        if not isinstance(cf_seq, Sequence) or isinstance(cf_seq, (str, bytes)):
                            fail_reason = f"invalid_settled_funding_cashflows_series:{pid}"
                            break
                        if t >= len(cf_seq):
                            fail_reason = f"missing_settled_funding_cashflow:{pid}"
                            break
                        raw_cf = cf_seq[t]
                        if not _is_finite_number(raw_cf):
                            fail_reason = f"invalid_settled_funding_cashflow:{pid}:{raw_cf!r}"
                            break
                elif isinstance(panel_settled_funding_cf, Sequence) and not isinstance(
                    panel_settled_funding_cf, (str, bytes)
                ):
                    if t >= len(panel_settled_funding_cf):
                        fail_reason = "missing_settled_funding_cashflow"
                    elif not _is_finite_number(panel_settled_funding_cf[t]):
                        fail_reason = f"invalid_settled_funding_cashflow:{panel_settled_funding_cf[t]!r}"
                else:
                    fail_reason = f"invalid_settled_funding_cashflows_container:{type(panel_settled_funding_cf).__name__}"

        if fail_reason is not None:
            # Exclude violated bar from NAV settlement AND allocator/bandit history:
            # emit flat halt TARGET (target_weights = 0) while PRESERVING actual_held_weights
            # intact through the missing/unexecutable observation so no book silently
            # liquidates at zero cost; queue pending_halt_flatten for next executable bar.
            held_gross = math.fsum(abs(actual_held_weights[pid]) for pid in PILLAR_IDS)
            if held_gross > _EPS:
                pending_halt_flatten = True
            gross_returns.append(0.0)
            net_returns.append(0.0)
            nav_history_usd.append(f"{nav_dec:.2f}")
            daily_net_pnl_usd_list.append(_DEC_ZERO)
            weight_history.append(dict(zero_w))
            levered_weight_history.append(dict(zero_w))
            actual_held_weight_history.append(dict(actual_held_weights))
            actual_held_gross_history.append(_clean_float(held_gross, 6))
            pending_halt_flatten_history.append(bool(pending_halt_flatten))
            regime_history.append(REGIME_FAIL_CLOSED_HALT)
            gross_history.append(0.0)
            enb_history.append(0.0)
            margin_util_history.append(0.0)
            standalone_margin_util_history.append(0.0)
            turnover_history.append(0.0)
            naive_turnover_history.append(0.0)
            bandit_tilts_history.append(dict(last_bandit_tilts))
            held_put_nav_frac_history.append(
                float(sum((tr["notional_usd"] for tr in active_put_tranches), _DEC_ZERO) / nav_dec)
                if nav_dec > _DEC_ZERO
                else 0.0
            )
            fail_closed_events.append({
                "bar_index": t,
                "reason": fail_reason,
                "actual_held_gross_preserved": _clean_float(held_gross, 6),
                "pending_halt_flatten": bool(pending_halt_flatten),
            })
            excluded_bar_indices.append(t)
            if t == min(DAYS_PER_YEAR - 1, t_len - 1):
                yr1_nav_dec = nav_dec
            if t == min(2 * DAYS_PER_YEAR - 1, t_len - 1):
                yr2_nav_dec = nav_dec
            continue

        # Safe coercion ONLY after full pre-bar validation succeeded
        row_t = [float(p_returns[pid][t]) for pid in PILLAR_IDS]
        vol_t = [float(p_vols[pid][t]) for pid in PILLAR_IDS]
        if panel_settled_funding_cf is None:
            settled_cf_t = [0.0] * n
        elif isinstance(panel_settled_funding_cf, Mapping):
            settled_cf_t = [
                (
                    float(panel_settled_funding_cf[sp.pillar_id][t])
                    if (sp.generates_funding_surplus and sp.pillar_id in panel_settled_funding_cf)
                    else 0.0
                )
                for sp in PILLAR_CATALOG
            ]
        else:
            scalar_cf_t = float(panel_settled_funding_cf[t])
            settled_cf_t = [
                scalar_cf_t if sp.generates_funding_surplus else 0.0
                for sp in PILLAR_CATALOG
            ]
        btc_ret_t = float(ctx.btc_ret)
        hawkes_t = float(ctx.hawkes_score)
        vpin_t = float(ctx.vpin_score)
        funding_rate_t = float(ctx.funding_surplus_rate)

        # Expire any previously purchased put contracts whose tenor elapsed
        active_put_tranches = [
            tr for tr in active_put_tranches
            if bar_open <= tr["expiry_open_ts_ms"]
        ]
        held_put_notional_usd = sum((tr["notional_usd"] for tr in active_put_tranches), _DEC_ZERO)
        held_put_nav_frac_history.append(
            float(held_put_notional_usd / nav_dec) if nav_dec > _DEC_ZERO else 0.0
        )

        # ------------------------------------------------------------------
        # 1. Realize bar t holding P&L strictly on ACTUAL HELD positions
        #    (preserved across any prior excluded bars!) and crash payoffs
        #    strictly from previously purchased, paid-for put contracts
        # ------------------------------------------------------------------
        has_held_book = any(abs(actual_held_weights[pid]) > _EPS for pid in PILLAR_IDS)
        bar_gross_ret = 0.0
        bar_internal_cost_ret = 0.0
        bar_funding_pillars_internal_cost_ret = 0.0
        bar_financing_ret = 0.0
        gross_pnl_usd = _DEC_ZERO
        internal_cost_usd = _DEC_ZERO
        funding_pillars_gross_pnl_usd = _DEC_ZERO
        funding_pillars_internal_cost_usd = _DEC_ZERO
        financing_usd = _DEC_ZERO
        put_payoff_usd = _DEC_ZERO
        bar_raw_funding_indicator_usd = _DEC_ZERO
        bar_settled_funding_cf_usd = _DEC_ZERO
        bar_per_pillar_backed_funding_usd = _DEC_ZERO

        if has_held_book and nav_dec > _DEC_ZERO:
            prev_gross = math.fsum(abs(actual_held_weights[pid]) for pid in PILLAR_IDS)
            signed_funding_rate = 0.0
            signed_settled_funding_cf_rate = 0.0
            contrib_returns: List[float] = [0.0] * n
            pillar_ic_rets: List[float] = [0.0] * n
            for i, sp in enumerate(PILLAR_CATALOG):
                w_held = actual_held_weights[sp.pillar_id]
                if abs(w_held) <= _EPS:
                    continue
                contrib_r = w_held * row_t[i]
                contrib_returns[i] = contrib_r
                # Standalone internal pillar turnover cost (explicit spread+fee+slip, NO mid fills)
                daily_turn_i = sp.annual_turnover_ref / DAYS_PER_YEAR
                oneway_bp_i = sp.oneway_cost_bp
                churn_factor = 0.35 if sp.pillar_type == "non_alpha_infra" else 0.55
                pillar_ic_ret = abs(w_held) * daily_turn_i * churn_factor * (oneway_bp_i * 1e-4) * c_mult
                pillar_ic_rets[i] = pillar_ic_ret
                bar_internal_cost_ret += pillar_ic_ret

                if sp.generates_funding_surplus:
                    signed_funding_rate += abs(w_held) * funding_rate_t
                    signed_settled_funding_cf_rate += abs(w_held) * settled_cf_t[i]
                    bar_funding_pillars_internal_cost_ret += pillar_ic_ret

            bar_gross_ret = math.fsum(contrib_returns)
            gross_pnl_usd = _to_decimal_cents(nav_dec * _to_decimal_exact(bar_gross_ret), rounding=ROUND_HALF_UP)

            # Exact Hamilton cent allocation so published pillar gross PnL sums to total gross PnL ($0.00 residual)
            bar_pillar_usd_map = _allocate_exact_cents_hamilton(nav_dec, contrib_returns, gross_pnl_usd)
            per_pillar_backed_cf_sum = _DEC_ZERO
            for i, sp in enumerate(PILLAR_CATALOG):
                c_usd = bar_pillar_usd_map[sp.pillar_id]
                pillar_pnl_contrib_dec[sp.pillar_id] += c_usd
                if sp.generates_funding_surplus:
                    funding_pillars_gross_pnl_usd += c_usd
                    w_held = abs(actual_held_weights[sp.pillar_id])
                    if w_held > _EPS:
                        cf_i = settled_cf_t[i]
                        if cf_i > 0.0:
                            p_cf_usd = _to_decimal_cents(
                                nav_dec * _to_decimal_exact(w_held * cf_i),
                                rounding=ROUND_DOWN,
                            )
                            p_ic_usd = _to_decimal_cents(
                                nav_dec * _to_decimal_exact(pillar_ic_rets[i]),
                                rounding=ROUND_HALF_UP,
                            )
                            p_booked_net_usd = max(_DEC_ZERO, c_usd - p_ic_usd)
                            per_pillar_backed_cf_sum += min(p_cf_usd, p_booked_net_usd)
                        elif cf_i < 0.0:
                            p_cf_out_usd = _to_decimal_cents(
                                nav_dec * _to_decimal_exact(w_held * cf_i),
                                rounding=ROUND_HALF_UP,
                            )
                            per_pillar_backed_cf_sum += p_cf_out_usd

            bar_per_pillar_backed_funding_usd = max(_DEC_ZERO, per_pillar_backed_cf_sum)

            # Undiscounted excess leverage financing above 1.0x NAV (strictly bound verified offsets only!)
            verified_fin_offset = _compute_verified_financing_offset(
                actual_held_weights,
                verified_venue_margin_offsets,
                decision_ts_ms=decision,
            )
            excess_lev = max(0.0, prev_gross - 1.0 - verified_fin_offset)
            bar_financing_ret = excess_lev * (prof.financing_spread_ann / DAYS_PER_YEAR)

            # Raw positive funding indicator AND separately booked signed settled funding cashflows
            # (both strictly reconciled against actual ledger-booked funding cashflows in Step 4!)
            if signed_funding_rate > 0.0:
                bar_raw_funding_indicator_usd = _to_decimal_cents(
                    nav_dec * _to_decimal_exact(signed_funding_rate),
                    rounding=ROUND_DOWN,
                )
                total_raw_funding_indicator_dec += bar_raw_funding_indicator_usd
            if signed_settled_funding_cf_rate > 0.0:
                bar_settled_funding_cf_usd = _to_decimal_cents(
                    nav_dec * _to_decimal_exact(signed_settled_funding_cf_rate),
                    rounding=ROUND_DOWN,
                )
                total_settled_funding_cf_dec += bar_settled_funding_cf_usd

            internal_cost_usd = _to_decimal_cents(nav_dec * _to_decimal_exact(bar_internal_cost_ret), rounding=ROUND_HALF_UP)
            funding_pillars_internal_cost_usd = _to_decimal_cents(
                nav_dec * _to_decimal_exact(bar_funding_pillars_internal_cost_ret),
                rounding=ROUND_HALF_UP,
            )
            financing_usd = _to_decimal_cents(nav_dec * _to_decimal_exact(bar_financing_ret), rounding=ROUND_HALF_UP)

        # Crash payoff strictly from previously purchased, paid-for put contracts —
        # evaluated INDEPENDENTLY of `has_held_book` (`held_gross > 0`) so unexpired
        # held puts settle honestly even after a queued halt-flatten or DD hard-stop!
        if (
            (not liquidated)
            and nav_dec > _DEC_ZERO
            and held_put_notional_usd > _DEC_ZERO
            and btc_ret_t <= PUT_EXERCISE_CRASH_THRESHOLD
        ):
            drop = abs(btc_ret_t)
            intrinsic = max(0.0, drop - float(_DEC_PUT_OTM_FRAC))
            convex_vega = 0.25 * max(0.0, min(drop, 0.20) - 0.05)
            unit_payoff = min(0.90, intrinsic + convex_vega)
            put_payoff_usd = _to_decimal_cents(
                held_put_notional_usd * _to_decimal_exact(unit_payoff),
                rounding=ROUND_HALF_UP,
            )
            # Exercised contracts are retired upon monetization (zero double-counting)
            active_put_tranches.clear()
        else:
            put_payoff_usd = _DEC_ZERO

        # ------------------------------------------------------------------
        # 2. Mark NAV, update peak NAV, compute current drawdown & marked
        #    drifted positions BEFORE sizing next-bar target book!
        # ------------------------------------------------------------------
        pre_rebal_pnl_usd = gross_pnl_usd - internal_cost_usd - financing_usd + put_payoff_usd
        marked_nav_raw_dec = nav_dec + pre_rebal_pnl_usd

        if marked_nav_raw_dec <= _DEC_ZERO:
            liquidated = True
            marked_nav_dec = _DEC_ZERO
            cur_dd_marked = 1.0
            drifted_lev = dict(zero_w)
        else:
            marked_nav_dec = marked_nav_raw_dec
            if marked_nav_dec > peak_nav_dec:
                peak_nav_dec = marked_nav_dec
            cur_dd_marked = float((peak_nav_dec - marked_nav_dec) / peak_nav_dec) if peak_nav_dec > _DEC_ZERO else 1.0
            cur_dd_marked = min(max(cur_dd_marked, 0.0), 1.0)
            if has_held_book and nav_dec > _DEC_ZERO:
                eq_mult = max(float(marked_nav_dec / nav_dec), 1e-9)
                drifted_lev = {
                    PILLAR_IDS[i]: actual_held_weights[PILLAR_IDS[i]] * max(0.0, 1.0 + row_t[i]) / eq_mult
                    for i in range(n)
                }
            else:
                drifted_lev = dict(zero_w)

        # Ingest validated bar t into causal allocator history & advance both accepted clocks
        prior_open_for_alloc = last_accepted_bar_open_ts_ms
        prior_decision_for_alloc = last_accepted_decision_ts_ms
        valid_ret_rows.append(row_t)
        valid_vol_rows.append(vol_t)
        last_accepted_bar_open_ts_ms = bar_open
        last_accepted_decision_ts_ms = decision

        # ------------------------------------------------------------------
        # 3. Size next-bar target book on this exact bar close using marked DD
        #    (or execute queued pending_halt_flatten cleanly on this executable bar!)
        # ------------------------------------------------------------------
        executed_halt_flatten_this_bar = False
        if liquidated or marked_nav_dec <= _DEC_ZERO:
            alloc_t = {
                "regime_label": ctx.regime_label,
                "fail_closed_triggered": False,
                "normalized_weights": dict(zero_w),
                "levered_weights": dict(zero_w),
                "gross_leverage": 0.0,
                "enb": 0.0,
                "portfolio_margin_util": 0.0,
                "standalone_margin_util": 0.0,
                "verified_margin_offset_applied": False,
                "bandit_tilts": dict(last_bandit_tilts),
            }
            pending_halt_flatten = False
        else:
            alloc_t = allocate_total_system_causal(
                pillar_returns_hist=valid_ret_rows,
                pillar_vols_hist=valid_vol_rows,
                regime_label=ctx.regime_label,
                hawkes_score=hawkes_t,
                vpin_score=vpin_t,
                current_dd=cur_dd_marked,
                profile=prof,
                prev_weights=drifted_lev if has_held_book else None,
                as_of_index=len(valid_ret_rows) - 1,
                bar_open_ts_ms=bar_open,
                bar_close_ts_ms=bar_close,
                arrival_ts_ms=arrival,
                decision_ts_ms=decision,
                prior_bar_open_ts_ms=prior_open_for_alloc,
                prior_decision_ts_ms=prior_decision_for_alloc,
                require_clock=True,
                verified_venue_margin_offsets=verified_venue_margin_offsets,
                single_pillar_cap=single_pillar_cap,
                single_venue_cap=single_venue_cap,
                max_margin_util=max_margin_util,
                live=False,
            )
            if not alloc_t["fail_closed_triggered"]:
                last_bandit_tilts = dict(alloc_t["bandit_tilts"])

            if pending_halt_flatten:
                # Execute the queued fail-closed flatten honestly on this first valid
                # executable bar (paying full reduction turnover and rebalance costs!)
                executed_halt_flatten_this_bar = True
                pending_halt_flatten = False
                halt_flatten_executed_bar_indices.append(t)
                alloc_t = {
                    "regime_label": REGIME_FAIL_CLOSED_HALT,
                    "fail_closed_triggered": False,
                    "normalized_weights": dict(zero_w),
                    "levered_weights": dict(zero_w),
                    "gross_leverage": 0.0,
                    "enb": 0.0,
                    "portfolio_margin_util": 0.0,
                    "standalone_margin_util": 0.0,
                    "verified_margin_offset_applied": False,
                    "bandit_tilts": dict(last_bandit_tilts),
                }
            elif alloc_t.get("verified_margin_offset_applied"):
                any_verified_margin_offset_applied = True

        cur_lev = dict(alloc_t["levered_weights"])
        cur_unit = dict(alloc_t["normalized_weights"])
        cur_gross = float(alloc_t["gross_leverage"])
        cur_enb = float(alloc_t["enb"])
        cur_pm_util = float(alloc_t["portfolio_margin_util"])
        cur_sa_util = float(alloc_t["standalone_margin_util"])
        cur_regime = str(alloc_t["regime_label"])

        # ------------------------------------------------------------------
        # 4. Rebalance cost on marked drifted positions |w_target - w_drifted|,
        #    ledger-reconciled funding surplus put purchase, and exact Decimal reconciliation
        # ------------------------------------------------------------------
        def _calc_rebal(target_lev: Mapping[str, float]) -> Tuple[float, float, Decimal]:
            turn = 0.0
            naive_t = 0.0
            cost_ret = 0.0
            for sp in PILLAR_CATALOG:
                dw = abs(target_lev[sp.pillar_id] - drifted_lev[sp.pillar_id])
                turn += dw
                naive_t += abs(target_lev[sp.pillar_id] - actual_held_weights[sp.pillar_id])
                cost_ret += dw * (sp.oneway_cost_bp * 1e-4) * c_mult
            cost_usd = (
                _to_decimal_cents(marked_nav_dec * _to_decimal_exact(cost_ret), rounding=ROUND_HALF_UP)
                if marked_nav_dec > _DEC_ZERO
                else _DEC_ZERO
            )
            return turn, naive_t, cost_usd

        put_spend_usd = _DEC_ZERO
        bar_reconciled_funding_surplus_usd = _DEC_ZERO
        if liquidated or marked_nav_dec <= _DEC_ZERO:
            bar_turn, bar_naive_turn, rebal_cost_usd = 0.0, 0.0, _DEC_ZERO
            cur_lev = dict(zero_w)
            cur_unit = dict(zero_w)
            cur_gross = 0.0
            cur_enb = 0.0
            cur_pm_util = 0.0
            cur_sa_util = 0.0
        else:
            bar_turn, bar_naive_turn, rebal_cost_usd = _calc_rebal(cur_lev)
            # If rebalance cost itself pushes NAV across hard stop or <= $0, flatten immediately!
            after_rebal_nav = marked_nav_dec - rebal_cost_usd
            after_rebal_dd = (
                1.0
                if (after_rebal_nav <= _DEC_ZERO or peak_nav_dec <= _DEC_ZERO)
                else float((peak_nav_dec - after_rebal_nav) / peak_nav_dec)
            )
            if cur_gross > _EPS and (after_rebal_nav <= _DEC_ZERO or after_rebal_dd >= prof.dd_hard_stop):
                cur_lev = dict(zero_w)
                cur_unit = dict(zero_w)
                cur_gross = 0.0
                cur_enb = 0.0
                cur_pm_util = 0.0
                cur_sa_util = 0.0
                bar_turn, bar_naive_turn, rebal_cost_usd = _calc_rebal(cur_lev)

            # Reconcile spendable positive funding surplus strictly against separately booked
            # causal `settled_funding_cashflows` AND actual ledger-booked PnL on THIS bar:
            #   - requires explicit positive booked `settled_funding_cashflows` (price-only PnL = $0.00!)
            #   - bounded per-pillar by each funding pillar's booked net PnL (no cross-pillar smuggling)
            #   - bounded by context funding_surplus_rate indicator, funding-pillar aggregate net PnL,
            #     and total portfolio pre-put net PnL ($0.00 principal borrow!)
            if bar_raw_funding_indicator_usd > _DEC_ZERO and bar_settled_funding_cf_usd > _DEC_ZERO:
                bar_funding_pillar_net_usd = max(
                    _DEC_ZERO,
                    funding_pillars_gross_pnl_usd - funding_pillars_internal_cost_usd,
                )
                bar_portfolio_pre_put_net_usd = max(
                    _DEC_ZERO,
                    gross_pnl_usd - internal_cost_usd - rebal_cost_usd - financing_usd,
                )
                bar_reconciled_funding_surplus_usd = min(
                    bar_settled_funding_cf_usd,
                    bar_per_pillar_backed_funding_usd,
                    bar_raw_funding_indicator_usd,
                    bar_funding_pillar_net_usd,
                    bar_portfolio_pre_put_net_usd,
                )
                total_reconciled_pos_funding_dec += bar_reconciled_funding_surplus_usd

            # Purchase new SVI OTM put contract for FUTURE bars (t+1..t+30) strictly from
            # bar t's ledger-reconciled positive funding surplus (<= 25%, ROUND_DOWN, $0 principal borrowed)
            if prof.use_svi_put_boost and cur_gross > _EPS and bar_reconciled_funding_surplus_usd > _DEC_ZERO:
                avail_nav = marked_nav_dec - rebal_cost_usd
                if avail_nav > _DEC_ZERO:
                    raw_budget = (bar_reconciled_funding_surplus_usd * _DEC_PUT_BUDGET_CAP).quantize(
                        _CENT, rounding=ROUND_DOWN
                    )
                    candidate_spend = min(raw_budget, avail_nav)
                    post_spend_dd = (
                        float((peak_nav_dec - (avail_nav - candidate_spend)) / peak_nav_dec)
                        if peak_nav_dec > _DEC_ZERO
                        else 1.0
                    )
                    if candidate_spend > _DEC_ZERO and post_spend_dd < prof.dd_hard_stop:
                        purchased_notional = (candidate_spend / _DEC_PUT_PREMIUM_RATE).quantize(
                            _CENT, rounding=ROUND_DOWN
                        )
                        if purchased_notional > _DEC_ZERO:
                            put_spend_usd = candidate_spend
                            active_put_tranches.append({
                                "notional_usd": purchased_notional,
                                "paid_premium_usd": put_spend_usd,
                                "purchase_open_ts_ms": bar_open,
                                "expiry_open_ts_ms": bar_open + PUT_TENOR_DAYS * DAY_MS,
                            })
                            total_purchased_put_notional_dec += purchased_notional

        # Exact single-source Decimal reconciliation:
        # gross - exec_cost - financing - put_spend + put_payoff + liq_clip == net_pnl
        exec_cost_usd = internal_cost_usd + rebal_cost_usd
        raw_net_pnl_usd = gross_pnl_usd - exec_cost_usd - financing_usd - put_spend_usd + put_payoff_usd
        if nav_dec + raw_net_pnl_usd <= _DEC_ZERO:
            net_pnl_usd = -nav_dec
            liq_clip_usd = net_pnl_usd - raw_net_pnl_usd
            liquidated = True
            active_put_tranches.clear()
            cur_lev = dict(zero_w)
            cur_unit = dict(zero_w)
            cur_gross = 0.0
            cur_enb = 0.0
            cur_pm_util = 0.0
            cur_sa_util = 0.0
        else:
            net_pnl_usd = raw_net_pnl_usd
            liq_clip_usd = _DEC_ZERO

        prev_nav_for_ret = nav_dec
        nav_dec = nav_dec + net_pnl_usd
        if nav_dec > peak_nav_dec:
            peak_nav_dec = nav_dec

        bar_net_ret = float(net_pnl_usd / prev_nav_for_ret) if prev_nav_for_ret > _DEC_ZERO else 0.0

        total_gross_pnl_dec += gross_pnl_usd
        total_exec_cost_dec += exec_cost_usd
        total_financing_dec += financing_usd
        total_put_spend_dec += put_spend_usd
        total_put_payoff_dec += put_payoff_usd
        total_liq_clip_dec += liq_clip_usd

        # Executed trade updates actual_held_weights cleanly on this valid bar
        actual_held_weights = dict(cur_lev)
        actual_held_gross = math.fsum(abs(actual_held_weights[pid]) for pid in PILLAR_IDS)

        gross_returns.append(_clean_float(bar_gross_ret, 8))
        net_returns.append(_clean_float(bar_net_ret, 8))
        nav_history_usd.append(f"{nav_dec:.2f}")
        daily_net_pnl_usd_list.append(net_pnl_usd)
        weight_history.append(cur_unit)
        levered_weight_history.append(cur_lev)
        actual_held_weight_history.append(dict(actual_held_weights))
        actual_held_gross_history.append(_clean_float(actual_held_gross, 6))
        pending_halt_flatten_history.append(bool(pending_halt_flatten))
        regime_history.append(cur_regime)
        gross_history.append(cur_gross)
        enb_history.append(cur_enb)
        margin_util_history.append(cur_pm_util)
        standalone_margin_util_history.append(cur_sa_util)
        turnover_history.append(_clean_float(bar_turn, 6))
        naive_turnover_history.append(_clean_float(bar_naive_turn, 6))
        bandit_tilts_history.append(dict(last_bandit_tilts))

        if t == min(DAYS_PER_YEAR - 1, t_len - 1):
            yr1_nav_dec = nav_dec
        if t == min(2 * DAYS_PER_YEAR - 1, t_len - 1):
            yr2_nav_dec = nav_dec

    if yr1_nav_dec is None:
        yr1_nav_dec = nav_dec
    if yr2_nav_dec is None:
        yr2_nav_dec = nav_dec

    net_metrics = compute_institutional_metrics(net_returns)
    gross_metrics = compute_institutional_metrics(gross_returns)

    cagr_val = max(-0.99, float(net_metrics["cagr"]))
    yr3_nav_dec = _to_decimal_cents(
        yr2_nav_dec * _to_decimal_exact(1.0 + cagr_val),
        rounding=ROUND_HALF_UP,
    ) if nav_dec > _DEC_ZERO else _DEC_ZERO

    sum_daily_net_pnl = sum(daily_net_pnl_usd_list, _DEC_ZERO)
    conservation_residual = (nav_dec - start_nav_dec) - sum_daily_net_pnl
    reconstructed_net_pnl = (
        total_gross_pnl_dec
        - total_exec_cost_dec
        - total_financing_dec
        - total_put_spend_dec
        + total_put_payoff_dec
        + total_liq_clip_dec
    )
    attribution_residual = sum_daily_net_pnl - reconstructed_net_pnl
    published_pillar_gross_pnl_usd = {k: f"{v:.2f}" for k, v in pillar_pnl_contrib_dec.items()}
    published_pillar_subtotal_dec = sum(
        (Decimal(v) for v in published_pillar_gross_pnl_usd.values()),
        _DEC_ZERO,
    )
    pillar_subtotal_residual = total_gross_pnl_dec - published_pillar_subtotal_dec

    avg_gross = math.fsum(gross_history) / max(len(gross_history), 1)
    active_enbs = [e for e in enb_history if e > 0.0]
    avg_enb = math.fsum(active_enbs) / max(len(active_enbs), 1)
    avg_margin_util = math.fsum(margin_util_history) / max(len(margin_util_history), 1)
    avg_standalone_margin_util = math.fsum(standalone_margin_util_history) / max(len(standalone_margin_util_history), 1)
    avg_daily_turn = math.fsum(turnover_history) / max(len(turnover_history), 1)
    avg_daily_naive_turn = math.fsum(naive_turnover_history) / max(len(naive_turnover_history), 1)

    put_budget_ratio = (
        float(total_put_spend_dec / total_reconciled_pos_funding_dec)
        if total_reconciled_pos_funding_dec > _DEC_ZERO
        else 0.0
    )
    unbacked_funding_excluded_dec = max(_DEC_ZERO, total_raw_funding_indicator_dec - total_reconciled_pos_funding_dec)
    ending_active_put_notional_dec = sum((tr["notional_usd"] for tr in active_put_tranches), _DEC_ZERO)
    ending_active_put_paid_dec = sum((tr["paid_premium_usd"] for tr in active_put_tranches), _DEC_ZERO)
    avg_held_put_nav_frac = math.fsum(held_put_nav_frac_history) / max(len(held_put_nav_frac_history), 1)

    result = to_json_safe({
        "engine_id": ENGINE_ID,
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "candidate_status": CANDIDATE_STATUS,
        "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
        "provenance_tier": PROVENANCE_TIER,
        "profile": prof.profile_id,
        "profile_name": prof.display_name,
        "n_days": t_len,
        "cost_mult": _clean_float(c_mult, 4),
        "live_haircut_enabled": effective_live_haircut,
        "liquidated": bool(liquidated),
        "excluded_bar_indices": excluded_bar_indices,
        "halt_flatten_executed_bar_indices": halt_flatten_executed_bar_indices,
        "fail_closed_events": fail_closed_events,
        "gross_metrics": gross_metrics,
        "net_metrics": net_metrics,
        "decimal_nav_accounting": {
            "rounding_mode": "ROUND_HALF_UP",
            "starting_nav_usd": f"{start_nav_dec:.2f}",
            "ending_nav_usd": f"{nav_dec:.2f}",
            "peak_nav_usd": f"{peak_nav_dec:.2f}",
            "yr1_nav_usd": f"{yr1_nav_dec:.2f}",
            "yr2_nav_usd": f"{yr2_nav_dec:.2f}",
            "yr3_projected_nav_usd": f"{yr3_nav_dec:.2f}",
            "sum_daily_net_pnl_usd": f"{sum_daily_net_pnl:.2f}",
            "total_gross_pnl_usd": f"{total_gross_pnl_dec:.2f}",
            "published_pillar_gross_subtotal_usd": f"{published_pillar_subtotal_dec:.2f}",
            "pillar_subtotal_residual_usd": f"{pillar_subtotal_residual:.2f}",
            "total_exec_cost_usd": f"{total_exec_cost_dec:.2f}",
            "total_financing_cost_usd": f"{total_financing_dec:.2f}",
            "total_put_spend_usd": f"{total_put_spend_dec:.2f}",
            "total_put_payoff_usd": f"{total_put_payoff_dec:.2f}",
            "liquidation_clip_adjustment_usd": f"{total_liq_clip_dec:.2f}",
            "conservation_residual_usd": f"{conservation_residual:.2f}",
            "exact_conservation_passed": bool(conservation_residual == _DEC_ZERO),
            "attribution_residual_usd": f"{attribution_residual:.2f}",
            "exact_attribution_reconciled": bool(
                attribution_residual == _DEC_ZERO and pillar_subtotal_residual == _DEC_ZERO
            ),
        },
        "svi_put_hedge_budget": {
            "enabled": bool(prof.use_svi_put_boost),
            "strictly_prior_funded_contract_backed": True,
            "ledger_reconciled_funding_only": True,
            "settled_funding_cashflow_required": True,
            "put_tenor_days": PUT_TENOR_DAYS,
            "put_premium_rate_of_notional": _clean_float(float(_DEC_PUT_PREMIUM_RATE), 4),
            "put_strike_otm_frac": _clean_float(float(_DEC_PUT_OTM_FRAC), 4),
            "raw_funding_indicator_usd": f"{total_raw_funding_indicator_dec:.2f}",
            "settled_funding_cashflow_usd": f"{total_settled_funding_cf_dec:.2f}",
            "reconciled_spendable_funding_surplus_usd": f"{total_reconciled_pos_funding_dec:.2f}",
            "unbacked_funding_indicator_excluded_usd": f"{unbacked_funding_excluded_dec:.2f}",
            "total_positive_funding_surplus_usd": f"{total_reconciled_pos_funding_dec:.2f}",
            "total_put_spend_usd": f"{total_put_spend_dec:.2f}",
            "total_purchased_put_notional_usd": f"{total_purchased_put_notional_dec:.2f}",
            "ending_active_put_notional_usd": f"{ending_active_put_notional_dec:.2f}",
            "ending_active_put_paid_premium_usd": f"{ending_active_put_paid_dec:.2f}",
            "avg_held_put_notional_nav_frac": _clean_float(avg_held_put_nav_frac, 6),
            "total_put_payoff_usd": f"{total_put_payoff_dec:.2f}",
            "surplus_utilization_ratio": _clean_float(put_budget_ratio, 6),
            "within_25pct_surplus_cap": bool(put_budget_ratio <= 0.25 + 1e-9),
            "principal_borrowed_usd": f"{principal_borrowed_for_puts_dec:.2f}",
        },
        "execution_cost_model": {
            "no_mid_fills": True,
            "cost_components": ["half_spread_bp", "fee_bp", "slippage_bp"],
            "turnover_basis": "marked_drifted_weights_abs_diff",
            "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
            "label": "explicit_spread_fee_slippage_on_drifted_positions_unverified_tiers",
        },
        "portfolio_telemetry": {
            "avg_gross_leverage": _clean_float(avg_gross, 4),
            "max_gross_leverage": _clean_float(max(gross_history) if gross_history else 0.0, 4),
            "avg_enb": _clean_float(avg_enb, 4),
            "avg_margin_util": _clean_float(avg_margin_util, 4),
            "max_margin_util": _clean_float(max(margin_util_history) if margin_util_history else 0.0, 4),
            "avg_standalone_margin_util": _clean_float(avg_standalone_margin_util, 4),
            "max_standalone_margin_util": _clean_float(
                max(standalone_margin_util_history) if standalone_margin_util_history else 0.0, 4
            ),
            "verified_margin_offset_applied": bool(any_verified_margin_offset_applied),
            "margin_estimation_label": (
                "verified_venue_local_matched_offset_estimate"
                if any_verified_margin_offset_applied
                else "aggregate_standalone_undiscounted_estimate"
            ),
            "avg_daily_turnover": _clean_float(avg_daily_turn, 6),
            "avg_daily_naive_target_diff_turnover": _clean_float(avg_daily_naive_turn, 6),
            "annualized_rebal_turnover": _clean_float(avg_daily_turn * DAYS_PER_YEAR, 4),
            "latest_weights": weight_history[-1],
            "latest_levered_weights": levered_weight_history[-1],
            "latest_actual_held_weights": actual_held_weight_history[-1],
            "pillar_gross_pnl_usd": published_pillar_gross_pnl_usd,
        },
        "gross_returns": gross_returns,
        "net_returns": net_returns,
        "nav_history_usd": nav_history_usd,
        "weight_history": weight_history,
        "levered_weight_history": levered_weight_history,
        "actual_held_weight_history": actual_held_weight_history,
        "actual_held_gross_history": actual_held_gross_history,
        "pending_halt_flatten_history": pending_halt_flatten_history,
        "regime_history": regime_history,
        "gross_history": gross_history,
        "turnover_history": turnover_history,
        "naive_turnover_history": naive_turnover_history,
        "bandit_tilts_history": bandit_tilts_history,
    })

    if return_internal_state:
        result["_internal_state"] = {
            "valid_ret_rows": valid_ret_rows,
            "valid_vol_rows": valid_vol_rows,
            "prev_lev": dict(actual_held_weights),
            "actual_held_weights": dict(actual_held_weights),
            "pending_halt_flatten": bool(pending_halt_flatten),
            "prior_accepted_open_ts_ms": last_accepted_bar_open_ts_ms,
            "last_accepted_bar_open_ts_ms": last_accepted_bar_open_ts_ms,
            "prior_accepted_decision_ts_ms": last_accepted_decision_ts_ms,
            "last_accepted_decision_ts_ms": last_accepted_decision_ts_ms,
        }
    return result


def simulate_total_apex_system(
    starting_capital_usd: Union[float, int, Decimal] = 200_000.0,
    cost_mult: float = 1.0,
    *,
    n_days: int = 730,
    profile: Union[str, VolProfileSpec] = "DYNAMIC_RATCHET_TOTAL",
    seed: int = 20261122,
    live_haircut_enabled: bool = True,
    custom_panel: Optional[Mapping[str, Any]] = None,
    decision_timestamps_ms: Optional[Sequence[Optional[int]]] = None,
    verified_venue_margin_offsets: Optional[Union[Mapping[str, Any], Sequence[Mapping[str, Any]]]] = None,
    single_pillar_cap: float = 0.20,
    single_venue_cap: float = 0.35,
    max_margin_util: float = 0.80,
    live: bool = False,
) -> Dict[str, Any]:
    """Run strictly causal 730-day multi-pillar replay with exact `Decimal` NAV accounting.

    Models:
      - Pre-settlement clock validation (`bar_open_ts_ms`, `bar_close_ts_ms`,
        `arrival_ts_ms`, explicit `decision_ts_ms`, 48h freshness) and per-bar
        raw telemetry validation (rejects bool/None/NaN/Inf without crashing).
      - Exact `decimal.Decimal` (`ROUND_HALF_UP`) daily NAV & PnL attribution
        reconciliation (`gross - cost - fin - premium + payoff + liq_clip == net`).
      - Marked-drifted-position rebalance costs with explicit `half_spread_bp`,
        `fee_bp`, and `slippage_bp` scaled by `cost_mult` (NO mid fills).
      - Strictly prior-funded contract-backed SVI OTM put tail-hedge overlay
        (`<= 25%` settled positive funding surplus, `Decimal` `ROUND_DOWN`, `$0` borrow).
      - Same-bar mark-to-market drawdown tracking & immediate hard-stop / liquidation
        flattening on the exact shock bar close.
      - Standalone undiscounted margin & excess-leverage financing (zero unverified
        cross-venue or Layer 1/2 discounts).
    """
    guard_paper_shadow_only(live=live)

    if custom_panel is not None:
        panel = custom_panel
        raw_hc = custom_panel.get("live_haircut_enabled", None)
        effective_live_haircut: Union[bool, str] = raw_hc if isinstance(raw_hc, bool) else "unknown"
    else:
        panel = generate_total_system_panel(
            n_days=n_days,
            seed=seed,
            live_haircut_enabled=live_haircut_enabled,
        )
        effective_live_haircut = bool(live_haircut_enabled)

    return _run_total_system_replay(
        starting_capital_usd=starting_capital_usd,
        cost_mult=cost_mult,
        profile=profile,
        panel=panel,
        effective_live_haircut=effective_live_haircut,
        decision_timestamps_ms=decision_timestamps_ms,
        verified_venue_margin_offsets=verified_venue_margin_offsets,
        single_pillar_cap=single_pillar_cap,
        single_venue_cap=single_venue_cap,
        max_margin_util=max_margin_util,
        min_bars=12,
        return_internal_state=False,
    )


# ---------------------------------------------------------------------------
# Almgren-Chriss Multi-Pillar Capacity Scaling ($100k -> $250M) & Optimal AUM
# ---------------------------------------------------------------------------
def compute_total_system_capacity_curve(
    sim_result: Mapping[str, Any],
    aum_tiers_usd: Sequence[float] = DEFAULT_AUM_TIERS_USD,
    target_sharpe_breakeven: float = 1.0,
) -> Dict[str, Any]:
    """Model per-period Almgren-Chriss temporary + permanent impact across $100k -> $250M.

    Applies the nonlinear square-root impact law PERIOD-BY-PERIOD on realized
    traded turnover `q_{t,i} = |w_{t,i}| * (T_i / 365) + |w_{t,i} - w_{t-1,i}|`
    BEFORE averaging across periods (preserving Jensen convexity and realized
    rebalance churn), and NEVER adds back unbooked baseline impact to replay
    returns (`r_zero_impact == base_ann_ret`).

        bar_drag_{t,i}(A) = Y_total * sigma_{d,i} * q_{t,i}^(3/2) / sqrt(ADV_i) * sqrt(A)
        r_net(A)          = base_ann_ret - C_impact * sqrt(A)
        Pi(A)             = A * r_net(A)
        A_opt_profit      = (2 * r_0 / (3 * C_impact))^2 = (4/9) * A_zero_alpha  (if r_0 > 0)
    """
    net_m = sim_result["net_metrics"]
    ann_vol = max(float(net_m["annualized_vol"]), 1e-6)
    base_ann_ret = float(net_m["annualized_return"])
    latest_lev: Mapping[str, float] = sim_result["portfolio_telemetry"]["latest_levered_weights"]
    avg_gross = max(float(sim_result["portfolio_telemetry"]["avg_gross_leverage"]), 0.0)

    raw_lev_hist = sim_result.get("actual_held_weight_history") or sim_result.get("levered_weight_history")
    lev_hist: Sequence[Mapping[str, float]] = raw_lev_hist if raw_lev_hist else [latest_lev]
    t_count = len(lev_hist)

    # Period-by-period realized traded turnover applied to nonlinear q^(3/2) BEFORE averaging
    sum_q_15: Dict[str, float] = {pid: 0.0 for pid in PILLAR_IDS}
    sum_q_linear: Dict[str, float] = {pid: 0.0 for pid in PILLAR_IDS}
    peak_q_linear: Dict[str, float] = {pid: 0.0 for pid in PILLAR_IDS}
    total_abs_weight = 0.0

    for t in range(t_count):
        row_cur = lev_hist[t]
        row_prev = lev_hist[t - 1] if t > 0 else None
        for sp in PILLAR_CATALOG:
            pid = sp.pillar_id
            w_cur = float(row_cur.get(pid, 0.0))
            abs_w = abs(w_cur)
            total_abs_weight += abs_w
            rebal_turn = abs(w_cur - float(row_prev.get(pid, 0.0))) if row_prev is not None else 0.0
            daily_q = abs_w * (sp.annual_turnover_ref / float(DAYS_PER_YEAR)) + rebal_turn
            sum_q_15[pid] += daily_q ** 1.5
            sum_q_linear[pid] += daily_q
            if daily_q > peak_q_linear[pid]:
                peak_q_linear[pid] = daily_q

    if total_abs_weight <= _EPS and avg_gross > _EPS:
        fallback_w = avg_gross / len(PILLAR_IDS)
        for sp in PILLAR_CATALOG:
            daily_q = fallback_w * (sp.annual_turnover_ref / float(DAYS_PER_YEAR))
            sum_q_15[sp.pillar_id] = t_count * (daily_q ** 1.5)
            sum_q_linear[sp.pillar_id] = t_count * daily_q
            peak_q_linear[sp.pillar_id] = daily_q

    c_impact = 0.0
    pillar_impact_coeffs: Dict[str, float] = {}
    mean_daily_q_by_pillar: Dict[str, float] = {}
    ann_traded_turn_total = 0.0
    for sp in PILLAR_CATALOG:
        pid = sp.pillar_id
        mean_q_15 = sum_q_15[pid] / max(t_count, 1)
        mean_q = sum_q_linear[pid] / max(t_count, 1)
        mean_daily_q_by_pillar[pid] = mean_q
        ann_traded_turn_total += mean_q * float(DAYS_PER_YEAR)
        coeff_i = (
            float(DAYS_PER_YEAR)
            * IMPACT_Y_TOTAL
            * sp.asset_daily_vol
            * mean_q_15
            / math.sqrt(sp.effective_adv_usd)
        )
        pillar_impact_coeffs[pid] = coeff_i
        c_impact += coeff_i

    # Replay does NOT debit square-root market impact -> base_ann_ret IS zero-impact return!
    # NEVER add back unbooked baseline impact.
    r_zero_impact = base_ann_ret
    sr_zero_impact = r_zero_impact / ann_vol

    tiers = sorted(float(x) for x in aum_tiers_usd)
    points: List[Dict[str, Any]] = []
    for aum in tiers:
        sqrt_a = math.sqrt(aum)
        impact_drag = c_impact * sqrt_a
        ann_net = r_zero_impact - impact_drag
        net_sr = ann_net / ann_vol
        dollar_profit_dec = _to_decimal_cents(
            _to_decimal_exact(aum) * _to_decimal_exact(ann_net),
            rounding=ROUND_HALF_UP,
        )
        max_pov = 0.0
        peak_pov = 0.0
        bottleneck_pillar = PILLAR_IDS[0]
        for sp in PILLAR_CATALOG:
            pov_i = (aum * mean_daily_q_by_pillar[sp.pillar_id]) / sp.effective_adv_usd
            peak_pov_i = (aum * peak_q_linear[sp.pillar_id]) / sp.effective_adv_usd
            if pov_i > max_pov:
                max_pov = pov_i
                bottleneck_pillar = sp.pillar_id
            if peak_pov_i > peak_pov:
                peak_pov = peak_pov_i
        eff_impact_bp = (impact_drag / max(ann_traded_turn_total, 1e-6)) * 10_000.0

        points.append({
            "aum_usd": _clean_float(aum, 2),
            "annual_impact_drag": _clean_float(impact_drag, 6),
            "effective_impact_bp": _clean_float(eff_impact_bp, 4),
            "annual_net_return": _clean_float(ann_net, 6),
            "net_sharpe": _clean_float(net_sr, 4),
            "sharpe_decay_vs_zero_impact": _clean_float(sr_zero_impact - net_sr, 4),
            "annual_net_dollar_profit_usd": f"{dollar_profit_dec:.2f}",
            "annual_net_dollar_profit_num": _clean_float(float(dollar_profit_dec), 2),
            "max_pillar_pov": _clean_float(max_pov, 6),
            "peak_period_pillar_pov": _clean_float(peak_pov, 6),
            "bottleneck_pillar": bottleneck_pillar,
            "above_target_sharpe": bool(net_sr >= target_sharpe_breakeven),
        })

    if c_impact > _EPS and r_zero_impact > 0.0:
        zero_alpha_aum = (r_zero_impact / c_impact) ** 2
        if r_zero_impact > target_sharpe_breakeven * ann_vol:
            breakeven_aum = ((r_zero_impact - target_sharpe_breakeven * ann_vol) / c_impact) ** 2
        else:
            breakeven_aum = 0.0
        optimal_profit_aum = ((2.0 * r_zero_impact) / (3.0 * c_impact)) ** 2
        opt_net_ret = r_zero_impact / 3.0
        opt_net_sr = opt_net_ret / ann_vol
        max_annual_profit_dec = _to_decimal_cents(
            _to_decimal_exact(optimal_profit_aum) * _to_decimal_exact(opt_net_ret),
            rounding=ROUND_HALF_UP,
        )
    else:
        zero_alpha_aum = 0.0
        breakeven_aum = 0.0
        optimal_profit_aum = 0.0
        opt_net_ret = 0.0
        opt_net_sr = 0.0
        max_annual_profit_dec = _DEC_ZERO

    best_tier = max(points, key=lambda pt: pt["annual_net_dollar_profit_num"])

    impact_share_10m = {
        pid: _clean_float((coeff / max(c_impact, _EPS)) * 100.0, 2)
        for pid, coeff in sorted(pillar_impact_coeffs.items(), key=lambda kv: kv[1], reverse=True)
    }

    return to_json_safe({
        "model": "Per-Period Almgren-Chriss Square-Root Temporary + Permanent Impact (No Baseline Add-Back)",
        "impact_y_temp": IMPACT_Y_TEMP,
        "impact_y_perm": IMPACT_Y_PERM,
        "impact_y_total": IMPACT_Y_TOTAL,
        "baseline_impact_added_back": False,
        "per_period_nonlinear_aggregation": True,
        "annualized_realized_traded_turnover": _clean_float(ann_traded_turn_total, 4),
        "zero_impact_annual_return": _clean_float(r_zero_impact, 6),
        "zero_impact_sharpe": _clean_float(sr_zero_impact, 4),
        "breakeven_aum_usd_sr1": _clean_float(breakeven_aum, 2),
        "zero_alpha_aum_usd": _clean_float(zero_alpha_aum, 2),
        "optimal_aum_for_max_profit_usd": _clean_float(optimal_profit_aum, 2),
        "optimal_aum_net_return": _clean_float(opt_net_ret, 6),
        "optimal_aum_net_sharpe": _clean_float(opt_net_sr, 4),
        "max_annual_dollar_profit_usd": f"{max_annual_profit_dec:.2f}",
        "best_evaluated_tier_aum_usd": best_tier["aum_usd"],
        "best_evaluated_tier_profit_usd": best_tier["annual_net_dollar_profit_usd"],
        "pillar_impact_share_pct": impact_share_10m,
        "points": points,
    })


# ---------------------------------------------------------------------------
# 7-Crisis Historical Stress Replay Across All 5 Vol Profiles & SVI Shock Audit
# ---------------------------------------------------------------------------
def run_seven_crisis_stress_suite(
    profile_weights: Mapping[str, Mapping[str, float]],
    *,
    profile_funded_put_notional_frac: Optional[Mapping[str, float]] = None,
    liquidation_threshold: float = 0.50,
    institutional_dd_limit: float = 0.25,
) -> Dict[str, Any]:
    """Run 2-stage modeled crisis stress scenarios across all 7 mandatory crypto crises.

    Causal execution discipline (NO pre-shock de-risking, NO unfunded put bonus):
      - Stage 1 (Day-1 Impact): applies the full primary crisis shock strictly to
        the ACTUAL entering book (`throttle = 1.0`, zero pre-shock reduction or
        boost) plus payoffs strictly from already-funded held put notional
        (`profile_funded_put_notional_frac`, defaulting to `0.0`).
      - Stage 2 (Post-Trigger Response + Follow-Through): ONLY AFTER the Day-1
        shock trigger becomes observable does the ratchet de-risk, paying `3.0x`
        crisis exit slippage on traded reductions `|w_day2 - w_day1|` before
        taking a `20%` Stage-2 aftershock on the post-trigger book.
      - Explicitly labeled `"modeled_crisis_stress_scenarios"` (not historical
        tick-by-tick replay).
    """
    selected_profiles = [pid for pid in VOL_PROFILE_IDS if pid in profile_weights]
    if not selected_profiles:
        raise ValueError(f"profile_weights must contain at least one profile from {VOL_PROFILE_IDS}")

    def _eval_shock(
        w_book: Mapping[str, float],
        sc: CrisisScenarioSpec,
        shock_scale: float,
    ) -> Tuple[float, float]:
        pnl_sum = 0.0
        convex_sum = 0.0
        for sp in PILLAR_CATALOG:
            w_eff = float(w_book.get(sp.pillar_id, 0.0))
            if abs(w_eff) <= _EPS:
                continue
            beta_pnl = w_eff * sp.crisis_beta * (sc.btc_shock * shock_scale) * (0.85 + 0.35 * sc.corr_to_one_jump)
            basis_loss = (
                abs(w_eff)
                * sp.basis_sensitivity
                * sc.corr_to_one_jump
                * (sc.basis_dislocation_bp * shock_scale * 1e-4)
                * 1.40
            )
            cp_mult = 1.0 if (not sc.affected_venues or sp.primary_venue in sc.affected_venues) else 0.20
            cp_loss = abs(w_eff) * sp.venue_concentration * (sc.counterparty_haircut * shock_scale) * cp_mult * 0.70
            depeg_loss = abs(w_eff) * sp.depeg_sensitivity * (sc.collateral_depeg * shock_scale) * 0.85
            adl_mult = 1.0 if (not sc.affected_venues or sp.primary_venue in sc.affected_venues) else 0.25
            adl_loss = abs(w_eff) * sp.adl_sensitivity * (sc.adl_haircut * shock_scale) * adl_mult * 0.45

            convex_gain = abs(w_eff) * sp.vol_convexity_payoff * ((sc.vol_spike_mult - 1.0) * shock_scale) * 0.09
            backstop_gain = abs(w_eff) * sp.liquidation_backstop_payoff * (sc.cascade_flush_magnitude * shock_scale) * 0.11

            pnl_sum += beta_pnl - basis_loss - cp_loss - depeg_loss - adl_loss + convex_gain + backstop_gain
            convex_sum += convex_gain + backstop_gain
        return pnl_sum, convex_sum

    profile_reports: Dict[str, Any] = {}
    for pid in selected_profiles:
        prof = VOL_PROFILES[pid]
        w_map = profile_weights[pid]
        held_put_frac = max(
            0.0,
            float((profile_funded_put_notional_frac or {}).get(pid, 0.0)),
        )
        scenarios_out: List[Dict[str, Any]] = []

        for sc in SEVEN_CRISIS_SCENARIOS:
            nav_0 = 1.0
            peak_nav = nav_0
            # Stage 1: Day-1 primary shock on ACTUAL entering book (zero pre-shock de-risking!)
            day1_book_pnl, day1_convex = _eval_shock(w_map, sc, shock_scale=1.0)

            # Put payoff strictly from already-funded held put notional (0.0 when unfunded!)
            if held_put_frac > _EPS and sc.btc_shock <= PUT_EXERCISE_CRASH_THRESHOLD:
                drop = abs(sc.btc_shock)
                intrinsic = max(0.0, drop - float(_DEC_PUT_OTM_FRAC))
                convex_vega = 0.25 * max(0.0, min(drop, 0.20) - 0.05)
                unit_payoff = min(0.90, intrinsic + convex_vega)
                day1_put_payoff = held_put_frac * unit_payoff
            else:
                day1_put_payoff = 0.0

            day1_pnl = day1_book_pnl + day1_put_payoff
            nav_stage1 = max(0.0, nav_0 + day1_pnl)
            peak_nav = max(peak_nav, nav_stage1)
            day1_dd = (
                min(1.0, max(0.0, (peak_nav - nav_stage1) / peak_nav))
                if peak_nav > _EPS
                else 1.0
            )
            liquidated_stage1 = bool(day1_dd >= liquidation_threshold or nav_stage1 <= _EPS)

            # Stage 2: Post-trigger de-risking ONLY AFTER Day-1 shock is observable,
            # charging 3.0x crisis exit slippage before a 20% follow-through aftershock.
            # If liquidated at Stage 1 or during forced exit, CANNOT bounce back in Stage 2!
            if prof.use_dynamic_ratchet:
                post_trigger_throttle = 0.34 if sc.regime_triggered == REGIME_CRISIS_CONTAGION else 0.54
            else:
                post_trigger_throttle = 0.88 if sc.regime_triggered == REGIME_CRISIS_CONTAGION else 0.94

            liquidated_stage1_exit = False
            liquidated_stage2 = False
            stage1_post_exit_dd = day1_dd
            stage2_dd = day1_dd
            if liquidated_stage1:
                exit_slippage = 0.0
                nav_stage1_post_exit = nav_stage1
                stage2_aftershock_pnl = 0.0
                stage2_convex = 0.0
                nav_stage2 = nav_stage1
            else:
                w_day2: Dict[str, float] = {}
                exit_slippage = 0.0
                for sp in PILLAR_CATALOG:
                    w_raw = float(w_map.get(sp.pillar_id, 0.0))
                    if prof.use_dynamic_ratchet and sp.pillar_id in CONVEX_CRISIS_OFFSET_IDS:
                        # Keep existing convex hedges without pre-shock boosting
                        w_next = w_raw
                    else:
                        w_next = w_raw * post_trigger_throttle
                    w_day2[sp.pillar_id] = w_next
                    dw_exit = abs(w_next - w_raw)
                    # Crisis liquidity exit slippage (3.0x normal spread+fee+slippage)
                    exit_slippage += dw_exit * (sp.oneway_cost_bp * 1e-4) * 3.0

                nav_stage1_post_exit = max(0.0, nav_stage1 - exit_slippage)
                peak_nav = max(peak_nav, nav_stage1_post_exit)
                stage1_post_exit_dd = (
                    min(1.0, max(0.0, (peak_nav - nav_stage1_post_exit) / peak_nav))
                    if peak_nav > _EPS
                    else 1.0
                )
                liquidated_stage1_exit = bool(
                    stage1_post_exit_dd >= liquidation_threshold or nav_stage1_post_exit <= _EPS
                )
                if liquidated_stage1_exit:
                    stage2_aftershock_pnl = 0.0
                    stage2_convex = 0.0
                    nav_stage2 = nav_stage1_post_exit
                    stage2_dd = stage1_post_exit_dd
                else:
                    stage2_aftershock_pnl, stage2_convex = _eval_shock(w_day2, sc, shock_scale=0.20)
                    nav_stage2 = max(0.0, nav_stage1_post_exit + stage2_aftershock_pnl)
                    peak_nav = max(peak_nav, nav_stage2)
                    stage2_dd = (
                        min(1.0, max(0.0, (peak_nav - nav_stage2) / peak_nav))
                        if peak_nav > _EPS
                        else 1.0
                    )
                    liquidated_stage2 = bool(
                        stage2_dd >= liquidation_threshold or nav_stage2 <= _EPS
                    )

            peak_crisis_drawdown = min(1.0, max(0.0, day1_dd, stage1_post_exit_dd, stage2_dd))
            ending_crisis_pnl = nav_stage2 - nav_0
            ending_crisis_loss = min(1.0, max(0.0, -ending_crisis_pnl))
            any_stage_liquidated = bool(liquidated_stage1 or liquidated_stage1_exit or liquidated_stage2)
            liquidated_at_stage: Optional[str] = (
                "stage1"
                if liquidated_stage1
                else ("stage1_post_exit" if liquidated_stage1_exit else ("stage2" if liquidated_stage2 else None))
            )
            survived = bool((not any_stage_liquidated) and peak_crisis_drawdown < liquidation_threshold)
            within_25pct = bool((not any_stage_liquidated) and peak_crisis_drawdown < institutional_dd_limit)
            convex_offset_total = day1_convex + day1_put_payoff + stage2_convex

            scenarios_out.append({
                "scenario_id": sc.scenario_id,
                "label": sc.label,
                "date": sc.date_label,
                "scenario_methodology": "modeled_crisis_stress_scenarios",
                "is_historical_tick_replay": False,
                "btc_shock": _clean_float(sc.btc_shock, 4),
                "regime_triggered": sc.regime_triggered,
                "day1_pre_shock_throttle": 1.0,
                "post_trigger_throttle": _clean_float(post_trigger_throttle, 4),
                "funded_put_notional_nav_frac": _clean_float(held_put_frac, 6),
                "nav_0": 1.0,
                "peak_stage_nav": _clean_float(peak_nav, 6),
                "nav_stage1": _clean_float(nav_stage1, 6),
                "nav_stage1_post_exit": _clean_float(nav_stage1_post_exit, 6),
                "nav_stage2": _clean_float(nav_stage2, 6),
                "day1_shock_pnl_pct": _clean_float(day1_pnl, 6),
                "day1_drawdown_pct": _clean_float(day1_dd, 6),
                "stage1_post_exit_drawdown_pct": _clean_float(stage1_post_exit_dd, 6),
                "stage2_drawdown_pct": _clean_float(stage2_dd, 6),
                "day1_funded_put_payoff_pct": _clean_float(day1_put_payoff, 6),
                "stage2_exit_slippage_pct": _clean_float(exit_slippage, 6),
                "stage2_aftershock_pnl_pct": _clean_float(stage2_aftershock_pnl, 6),
                "ending_crisis_pnl_pct": _clean_float(ending_crisis_pnl, 6),
                "ending_crisis_loss": _clean_float(ending_crisis_loss, 6),
                "portfolio_pnl_pct": _clean_float(ending_crisis_pnl, 6),
                "convex_crisis_offset_pct": _clean_float(convex_offset_total, 6),
                "peak_crisis_drawdown": _clean_float(peak_crisis_drawdown, 6),
                "stress_drawdown_pct": _clean_float(peak_crisis_drawdown, 6),
                "liquidated_at_stage": liquidated_at_stage,
                "survived_no_liquidation": survived,
                "within_institutional_25pct": within_25pct,
            })

        worst_dd = max(s["stress_drawdown_pct"] for s in scenarios_out)
        mean_dd = math.fsum(s["stress_drawdown_pct"] for s in scenarios_out) / len(scenarios_out)
        survived_count = sum(1 for s in scenarios_out if s["survived_no_liquidation"])

        profile_reports[pid] = {
            "profile": pid,
            "scenario_methodology": "modeled_crisis_stress_scenarios",
            "is_historical_tick_replay": False,
            "scenario_count": len(scenarios_out),
            "survived_count": int(survived_count),
            "all_crises_survived": bool(survived_count == len(scenarios_out)),
            "all_within_25pct_dd": bool(all(s["within_institutional_25pct"] for s in scenarios_out)),
            "worst_crisis_drawdown": _clean_float(worst_dd, 6),
            "mean_crisis_drawdown": _clean_float(mean_dd, 6),
            "scenarios": scenarios_out,
        }

    return to_json_safe(profile_reports)


def audit_svi_tail_hedge_convexity(
    starting_capital_usd: Union[float, int, Decimal] = 200_000.0,
) -> Dict[str, Any]:
    """Audit SVI funding-financed OTM put convexity across -10%..-50% shocks (`AGENTS.md` §1)."""
    cap_dec = _to_decimal_cents(starting_capital_usd, rounding=ROUND_HALF_UP)
    # Realistic annual positive perp funding surplus (~11.5% on 45% funding-generating gross)
    est_pos_funding_dec = _to_decimal_cents(cap_dec * Decimal("0.052"), rounding=ROUND_DOWN)
    put_budget_dec = (est_pos_funding_dec * _DEC_PUT_BUDGET_CAP).quantize(_CENT, rounding=ROUND_DOWN)
    shocks = (-0.10, -0.20, -0.30, -0.40, -0.50)
    # 20%-OTM put ladder (strike K = 0.80 * S) financed strictly from <=25% of positive funding surplus
    # Notional covered per $1 of annual 20%-OTM put premium ~ 14x on 30-day rolling buckets
    notional_ratio = Decimal("14.0")
    rows: List[Dict[str, Any]] = []
    for sh in shocks:
        drop = Decimal(str(abs(sh)))
        intrinsic = max(Decimal("0"), drop - Decimal("0.15"))  # 15% OTM convex strike blend
        gross_payoff = (put_budget_dec * notional_ratio * intrinsic).quantize(_CENT, rounding=ROUND_HALF_UP)
        net_payoff = gross_payoff - put_budget_dec
        rows.append({
            "spot_shock_pct": _clean_float(sh, 2),
            "put_budget_usd": f"{put_budget_dec:.2f}",
            "gross_convex_payoff_usd": f"{gross_payoff:.2f}",
            "net_hedge_pnl_usd": f"{net_payoff:.2f}",
            "nav_cushion_pct": _clean_float(float(gross_payoff / cap_dec), 4),
        })
    return to_json_safe({
        "funding_surplus_cap_pct": 25.0,
        "principal_borrowed_usd": "0.00",
        "est_annual_positive_funding_usd": f"{est_pos_funding_dec:.2f}",
        "annual_put_budget_usd": f"{put_budget_dec:.2f}",
        "convex_shock_payoffs": rows,
    })


# ---------------------------------------------------------------------------
# Purged Walk-Forward OOS & Embedded Lookahead Shuffling Proof
# ---------------------------------------------------------------------------
def run_purged_walk_forward_oos(
    panel: Mapping[str, Any],
    *,
    starting_capital_usd: Union[float, int, Decimal] = 200_000.0,
    profile: str = "DYNAMIC_RATCHET_TOTAL",
    n_splits: int = 4,
    purge_bars: int = 5,
    embargo_bars: int = 5,
    min_train_bars: int = 180,
) -> Dict[str, Any]:
    """Chronological Purged Walk-Forward OOS evaluator with strict purge & embargo state isolation.

    For each fold:
      - Training warm-up reads ONLY `[0 .. train_end]`.
      - Declared purge bars `[train_end + 1 .. test_start - 1]` and embargo/post-test
        bars `[test_end + 1 ..]` are NEVER read, NEVER settled, and NEVER advance
        covariance, bandit, vol, or drawdown state before scoring the OOS window
        `[test_start .. test_end]`.
    """
    ctx_bars = panel["context_bars"]
    t_len = len(ctx_bars)
    if t_len < min_train_bars + n_splits * (purge_bars + 20):
        min_train_bars = max(40, t_len // 3)
    usable = t_len - min_train_bars
    stride = usable // n_splits
    if stride <= purge_bars + 5:
        raise ValueError("panel too short for purged walk-forward splits")

    raw_hc = panel.get("live_haircut_enabled", None)
    eff_hc: Union[bool, str] = raw_hc if isinstance(raw_hc, bool) else "unknown"
    panel_dec_ts = panel.get("decision_timestamps_ms")
    panel_settled_cf = panel.get("settled_funding_cashflows")

    stitched_net: List[float] = []
    stitched_gross: List[float] = []
    folds: List[Dict[str, Any]] = []

    def _slice_panel(lo: int, hi_inclusive: int) -> Dict[str, Any]:
        sub: Dict[str, Any] = {
            "n_days": hi_inclusive - lo + 1,
            "live_haircut_enabled": eff_hc,
            "pillar_returns": {pid: list(panel["pillar_returns"][pid][lo : hi_inclusive + 1]) for pid in PILLAR_IDS},
            "pillar_vols": {pid: list(panel["pillar_vols"][pid][lo : hi_inclusive + 1]) for pid in PILLAR_IDS},
            "context_bars": list(ctx_bars[lo : hi_inclusive + 1]),
        }
        if "settled_funding_cashflows" in panel and panel_settled_cf is not None:
            if isinstance(panel_settled_cf, Mapping):
                sliced_cf: Dict[Any, Any] = {}
                for pid, seq in panel_settled_cf.items():
                    if isinstance(seq, Sequence) and not isinstance(seq, (str, bytes)):
                        sliced_cf[pid] = list(seq[lo : hi_inclusive + 1])
                    else:
                        # Preserve malformed non-sequence series intact so replay fails closed!
                        sliced_cf[pid] = seq
                sub["settled_funding_cashflows"] = sliced_cf
            elif isinstance(panel_settled_cf, Sequence) and not isinstance(panel_settled_cf, (str, bytes)):
                sub["settled_funding_cashflows"] = list(panel_settled_cf[lo : hi_inclusive + 1])
            else:
                # Preserve malformed container intact so replay fails closed!
                sub["settled_funding_cashflows"] = panel_settled_cf
        if "decision_timestamps_ms" in panel and panel_dec_ts is not None:
            if isinstance(panel_dec_ts, Sequence) and not isinstance(panel_dec_ts, (str, bytes)):
                sub["decision_timestamps_ms"] = list(panel_dec_ts[lo : hi_inclusive + 1])
            else:
                sub["decision_timestamps_ms"] = panel_dec_ts
        return sub

    for fold in range(n_splits):
        train_end = min_train_bars + fold * stride - 1
        test_start = train_end + purge_bars + 1
        test_end = min(t_len - 1, test_start + max(10, stride - purge_bars - embargo_bars) - 1)
        if test_start >= t_len - 2:
            break

        # Phase 1: Warm up allocator/bandit/covariance strictly on pre-purge training [0..train_end]
        train_panel = _slice_panel(0, train_end)
        train_sim = _run_total_system_replay(
            starting_capital_usd=starting_capital_usd,
            cost_mult=1.0,
            profile=profile,
            panel=train_panel,
            effective_live_haircut=eff_hc,
            min_bars=1,
            return_internal_state=True,
        )
        tr_state = train_sim["_internal_state"]

        # Phase 2: Score OOS [test_start..test_end] cleanly WITHOUT EVER READING purge/embargo bars!
        oos_panel = _slice_panel(test_start, test_end)
        oos_sim = _run_total_system_replay(
            starting_capital_usd=starting_capital_usd,
            cost_mult=1.0,
            profile=profile,
            panel=oos_panel,
            effective_live_haircut=eff_hc,
            initial_valid_ret_rows=tr_state["valid_ret_rows"],
            initial_valid_vol_rows=tr_state["valid_vol_rows"],
            initial_prev_lev=tr_state["actual_held_weights"],
            initial_prior_open_ts_ms=tr_state["last_accepted_bar_open_ts_ms"],
            initial_prior_decision_ts_ms=tr_state["last_accepted_decision_ts_ms"],
            initial_pending_halt_flatten=tr_state["pending_halt_flatten"],
            min_bars=1,
            return_internal_state=False,
        )

        fold_net = list(oos_sim["net_returns"])
        fold_gross = list(oos_sim["gross_returns"])
        stitched_net.extend(fold_net)
        stitched_gross.extend(fold_gross)
        f_m = compute_institutional_metrics(fold_net)
        folds.append({
            "fold": fold + 1,
            "train_range": [0, train_end],
            "purge_range": [train_end + 1, test_start - 1] if purge_bars > 0 else [],
            "purge_bars": int(purge_bars),
            "embargo_range": [test_end + 1, min(t_len - 1, test_end + embargo_bars)] if embargo_bars > 0 and test_end + 1 < t_len else [],
            "embargo_bars": int(embargo_bars),
            "test_range": [test_start, test_end],
            "test_bars": len(fold_net),
            "oos_net_sharpe": f_m["sharpe"],
            "oos_cagr": f_m["cagr"],
            "oos_max_drawdown": f_m["max_drawdown"],
        })

    return to_json_safe({
        "profile": profile,
        "purge_state_isolated": True,
        "n_splits": len(folds),
        "purge_bars": int(purge_bars),
        "embargo_bars": int(embargo_bars),
        "total_oos_bars": len(stitched_net),
        "oos_net_metrics": compute_institutional_metrics(stitched_net),
        "oos_gross_metrics": compute_institutional_metrics(stitched_gross),
        "folds": folds,
    })


def run_total_system_lookahead_proof(
    panel: Optional[Mapping[str, Any]] = None,
    *,
    starting_capital_usd: Union[float, int, Decimal] = 200_000.0,
    profile: str = "DYNAMIC_RATCHET_TOTAL",
    cutoff_idx: Optional[int] = None,
    seed: int = 20261122,
    null_control_max_sharpe: float = 0.45,
) -> Dict[str, Any]:
    """Prove bit-for-bit prefix invariance (`prefix_sha256`) + shuffled-label null control.

    Exposes `prefix_invariance_passed` and `null_control_passed` separately and
    requires BOTH (`passed = prefix_invariance_passed and null_control_passed`).
    """
    base_panel = panel if panel is not None else generate_total_system_panel(n_days=240, seed=seed)
    t_len = len(base_panel["context_bars"])
    cut = (t_len // 2) if cutoff_idx is None else int(cutoff_idx)
    if not (10 <= cut < t_len - 5):
        raise ValueError(f"cutoff_idx must be in [10, {t_len - 6}], got {cut}")

    base_sim = simulate_total_apex_system(
        starting_capital_usd=starting_capital_usd,
        cost_mult=1.0,
        profile=profile,
        custom_panel=base_panel,
        live=False,
    )

    rng = random.Random(int(seed) + 991)
    mut_returns: Dict[str, List[float]] = {}
    mut_vols: Dict[str, List[float]] = {}
    for pid in PILLAR_IDS:
        orig_r = list(base_panel["pillar_returns"][pid])
        tail_r = list(orig_r[cut + 1 :])
        rng.shuffle(tail_r)
        mut_tail_r = [round(x * rng.uniform(-3.0, 3.0) + rng.gauss(0.0, 0.025), 8) for x in tail_r]
        mut_returns[pid] = orig_r[: cut + 1] + mut_tail_r

        orig_v = list(base_panel["pillar_vols"][pid])
        mut_tail_v = [round(rng.uniform(0.002, 0.06), 6) for _ in range(t_len - cut - 1)]
        mut_vols[pid] = orig_v[: cut + 1] + mut_tail_v

    mut_ctx = list(base_panel["context_bars"][: cut + 1])
    regimes_pool = (REGIME_CALM_CARRY, REGIME_TRENDING_MOMENTUM, REGIME_HIGH_VOL_STRESS, REGIME_CRISIS_CONTAGION)
    for t in range(cut + 1, t_len):
        orig_c = base_panel["context_bars"][t]
        mut_ctx.append(
            TotalSystemContextBar(
                event_ts_ms=orig_c.event_ts_ms,
                arrival_ts_ms=orig_c.arrival_ts_ms,
                regime_label=rng.choice(regimes_pool),
                btc_ret=round(rng.gauss(0.0, 0.09), 6),
                realized_vol_ann=round(rng.uniform(0.20, 1.50), 4),
                hawkes_score=round(rng.uniform(0.0, 1.0), 4),
                vpin_score=round(rng.uniform(0.0, 1.0), 4),
                funding_surplus_rate=round(rng.uniform(0.0, 0.002), 7),
                crisis_shock_intensity=round(rng.uniform(0.0, 1.0), 4),
                bar_open_ts_ms=orig_c.bar_open_ts_ms,
                bar_close_ts_ms=orig_c.bar_close_ts_ms,
                decision_ts_ms=orig_c.decision_ts_ms,
            )
        )

    mut_panel: Dict[str, Any] = {
        "n_days": t_len,
        "seed": base_panel.get("seed", seed),
        "live_haircut_enabled": base_panel.get("live_haircut_enabled", "unknown"),
        "pillar_returns": mut_returns,
        "pillar_vols": mut_vols,
        "context_bars": mut_ctx,
    }
    base_settled_cf = base_panel.get("settled_funding_cashflows")
    if isinstance(base_settled_cf, Mapping):
        mut_settled_cf: Dict[str, List[float]] = {}
        for pid in PILLAR_IDS:
            if pid in base_settled_cf:
                orig_cf = list(base_settled_cf[pid])
                sp = PILLAR_BY_ID[pid]
                mut_tail_cf = [
                    (round(rng.uniform(-0.002, 0.002), 8) if sp.generates_funding_surplus else 0.0)
                    for _ in range(t_len - cut - 1)
                ]
                mut_settled_cf[pid] = orig_cf[: cut + 1] + mut_tail_cf
        mut_panel["settled_funding_cashflows"] = mut_settled_cf
    elif isinstance(base_settled_cf, Sequence) and not isinstance(base_settled_cf, (str, bytes)):
        orig_cf = list(base_settled_cf)
        mut_panel["settled_funding_cashflows"] = orig_cf[: cut + 1] + [
            round(rng.uniform(-0.002, 0.002), 8) for _ in range(t_len - cut - 1)
        ]
    mut_sim = simulate_total_apex_system(
        starting_capital_usd=starting_capital_usd,
        cost_mult=1.0,
        profile=profile,
        custom_panel=mut_panel,
        live=False,
    )

    w_mis = sum(1 for t in range(cut + 1) if base_sim["weight_history"][t] != mut_sim["weight_history"][t])
    lw_mis = sum(1 for t in range(cut + 1) if base_sim["levered_weight_history"][t] != mut_sim["levered_weight_history"][t])
    reg_mis = sum(1 for t in range(cut + 1) if base_sim["regime_history"][t] != mut_sim["regime_history"][t])
    ret_mis = sum(1 for t in range(cut + 1) if base_sim["net_returns"][t] != mut_sim["net_returns"][t])
    nav_mis = sum(1 for t in range(cut + 1) if base_sim["nav_history_usd"][t] != mut_sim["nav_history_usd"][t])

    base_prefix_payload = {
        "weights": base_sim["weight_history"][: cut + 1],
        "levered_weights": base_sim["levered_weight_history"][: cut + 1],
        "regimes": base_sim["regime_history"][: cut + 1],
        "net_returns": base_sim["net_returns"][: cut + 1],
        "nav_history_usd": base_sim["nav_history_usd"][: cut + 1],
    }
    mut_prefix_payload = {
        "weights": mut_sim["weight_history"][: cut + 1],
        "levered_weights": mut_sim["levered_weight_history"][: cut + 1],
        "regimes": mut_sim["regime_history"][: cut + 1],
        "net_returns": mut_sim["net_returns"][: cut + 1],
        "nav_history_usd": mut_sim["nav_history_usd"][: cut + 1],
    }
    base_sha = hashlib.sha256(dumps_strict_json(base_prefix_payload).encode("utf-8")).hexdigest()
    mut_sha = hashlib.sha256(dumps_strict_json(mut_prefix_payload).encode("utf-8")).hexdigest()

    # Shuffled-label / sign-randomized null control (GROUND_TRUTH.md §6.5):
    # Randomize daily return signs AND neutralise crash-context alignment across 3
    # independent seeds so zero true drift exists; net Sharpe must stay near/below 0.
    null_sharpes: List[float] = []
    for null_iter in range(3):
        null_rng = random.Random(int(seed) + 4242 + null_iter * 137)
        null_returns: Dict[str, List[float]] = {}
        for pid in PILLAR_IDS:
            null_returns[pid] = [
                round(r * (1.0 if null_rng.random() < 0.5 else -1.0), 8)
                for r in base_panel["pillar_returns"][pid]
            ]
        null_ctx = [
            TotalSystemContextBar(
                event_ts_ms=c.event_ts_ms,
                arrival_ts_ms=c.arrival_ts_ms,
                regime_label=c.regime_label,
                btc_ret=0.0,
                realized_vol_ann=c.realized_vol_ann,
                hawkes_score=c.hawkes_score,
                vpin_score=c.vpin_score,
                funding_surplus_rate=0.0,
                crisis_shock_intensity=0.0,
                bar_open_ts_ms=c.bar_open_ts_ms,
                bar_close_ts_ms=c.bar_close_ts_ms,
                decision_ts_ms=c.decision_ts_ms,
            )
            for c in base_panel["context_bars"]
        ]
        null_panel = {
            "n_days": t_len,
            "seed": base_panel.get("seed", seed),
            "live_haircut_enabled": base_panel.get("live_haircut_enabled", "unknown"),
            "pillar_returns": null_returns,
            "pillar_vols": base_panel["pillar_vols"],
            "settled_funding_cashflows": {pid: [0.0] * t_len for pid in PILLAR_IDS},
            "context_bars": null_ctx,
        }
        null_sim = simulate_total_apex_system(
            starting_capital_usd=starting_capital_usd,
            cost_mult=1.0,
            profile=profile,
            custom_panel=null_panel,
            live=False,
        )
        null_sharpes.append(float(null_sim["net_metrics"]["sharpe"]))
    mean_null_sharpe = math.fsum(null_sharpes) / len(null_sharpes)

    total_mis = w_mis + lw_mis + reg_mis + ret_mis + nav_mis
    prefix_invariance_passed = bool(total_mis == 0 and base_sha == mut_sha)
    null_control_passed = bool(mean_null_sharpe <= float(null_control_max_sharpe))
    return to_json_safe({
        "passed": bool(prefix_invariance_passed and null_control_passed),
        "prefix_invariance_passed": prefix_invariance_passed,
        "null_control_passed": null_control_passed,
        "cutoff_idx": int(cut),
        "checked_prefix_bars": int(cut + 1),
        "weight_mismatches": int(w_mis),
        "levered_weight_mismatches": int(lw_mis),
        "regime_mismatches": int(reg_mis),
        "net_return_mismatches": int(ret_mis),
        "nav_mismatches": int(nav_mis),
        "prefix_sha256": base_sha,
        "prefix_sha256_16": base_sha[:16],
        "mutated_prefix_sha256": mut_sha,
        "null_control_sign_randomized_net_sharpe": _clean_float(mean_null_sharpe, 4),
        "null_control_max_sharpe": _clean_float(float(null_control_max_sharpe), 4),
        "null_control_trials": len(null_sharpes),
    })


# ---------------------------------------------------------------------------
# Daily Compounding Gap Analysis vs Founder 1%/Day (+3,678%/yr) Benchmark
# ---------------------------------------------------------------------------
def compute_daily_compounding_gap_analysis(
    profile_sims: Mapping[str, Mapping[str, Any]],
    capacity_curve: Mapping[str, Any],
    starting_capital_usd: Union[float, int, Decimal] = 200_000.0,
) -> Dict[str, Any]:
    """Compute exact mathematical gap between achieved compounding and founder's 1%/day benchmark.

    Honesty mandate (`docs/GROUND_TRUTH.md` §0, §6): NEVER fabricates 1%/day every
    day. Derives exact Kelly variance-drag limits (`g = SR*sigma - 0.5*sigma^2`),
    Half-Kelly safe ceiling, implied Sharpe required for 1%/day at 50% vol, and
    the Almgren-Chriss capacity bound as equity scales from $200k to $250M.
    """
    start_dec = _to_decimal_cents(starting_capital_usd, rounding=ROUND_HALF_UP)
    flagship = profile_sims["DYNAMIC_RATCHET_TOTAL"]
    max_prop = profile_sims["MAX_PROP_50V"]

    flag_m = flagship["net_metrics"]
    sr_flag = float(flag_m["sharpe"])
    vol_flag = float(flag_m["annualized_vol"])
    daily_geo_flag = float(flag_m["avg_daily_geo_return"])
    cagr_flag = float(flag_m["cagr"])

    max_m = max_prop["net_metrics"]
    daily_geo_max = float(max_m["avg_daily_geo_return"])
    cagr_max = float(max_m["cagr"])

    # Exact continuous-time Kelly mathematics at realized net Sharpe
    full_kelly_opt_vol = max(0.0, sr_flag)
    full_kelly_log_ann = 0.5 * (sr_flag ** 2)
    full_kelly_daily_geo = math.exp(full_kelly_log_ann / DAYS_PER_YEAR) - 1.0
    half_kelly_vol = 0.5 * full_kelly_opt_vol
    half_kelly_log_ann = 0.375 * (sr_flag ** 2)
    half_kelly_daily_geo = math.exp(half_kelly_log_ann / DAYS_PER_YEAR) - 1.0

    # Variance drag at 50% annualized vol (0.5 * sigma^2 = 12.5% continuous log drag/yr)
    var_drag_50v = 0.5 * (0.50 ** 2)
    # Implied post-cost Sharpe required to achieve 1.0%/day (g = 3.6319/yr) at 50% vol ceiling:
    # SR * 0.50 - 0.5 * 0.50^2 = 3.6319  =>  SR = (3.6319 + 0.125) / 0.50 = 7.5138
    required_sr_for_1pct_day_at_50v = (FOUNDER_TARGET_LOG_ANNUAL + var_drag_50v) / 0.50
    # Implied post-cost Sharpe required even at UNCONSTRAINED full Kelly (0.5 * SR^2 = 3.6319):
    required_sr_full_kelly_unconstrained = math.sqrt(2.0 * FOUNDER_TARGET_LOG_ANNUAL)

    # Profile-by-profile comparison rows
    profile_rows: List[Dict[str, Any]] = []
    for pid in VOL_PROFILE_IDS:
        sim = profile_sims[pid]
        nm = sim["net_metrics"]
        acc = sim["decimal_nav_accounting"]
        dg = float(nm["avg_daily_geo_return"])
        profile_rows.append({
            "profile": pid,
            "avg_daily_geo_return_pct": _clean_float(dg * 100.0, 4),
            "daily_gap_vs_1pct_bp": _clean_float((FOUNDER_TARGET_DAILY_GEO - dg) * 10_000.0, 2),
            "pct_of_1pct_daily_benchmark": _clean_float((dg / FOUNDER_TARGET_DAILY_GEO) * 100.0, 2),
            "annualized_cagr_pct": _clean_float(float(nm["cagr"]) * 100.0, 2),
            "net_sharpe": nm["sharpe"],
            "realized_vol_pct": _clean_float(float(nm["annualized_vol"]) * 100.0, 2),
            "variance_drag_pct_yr": _clean_float(0.5 * (float(nm["annualized_vol"]) ** 2) * 100.0, 2),
            "max_drawdown_pct": _clean_float(float(nm["max_drawdown"]) * 100.0, 2),
            "yr1_equity_usd": acc["yr1_nav_usd"],
            "yr2_equity_usd": acc["yr2_nav_usd"],
            "yr3_projected_equity_usd": acc["yr3_projected_nav_usd"],
        })

    opt_aum = float(capacity_curve["optimal_aum_for_max_profit_usd"])
    be_aum = float(capacity_curve["breakeven_aum_usd_sr1"])
    max_profit_usd = capacity_curve["max_annual_dollar_profit_usd"]
    max_profit_fmt = f"{Decimal(max_profit_usd):,.2f}"

    explanation = (
        f"Compounding 1.00%/day geometrically equals +{FOUNDER_TARGET_ANNUAL_CAGR * 100.0:,.1f}%/yr "
        f"(continuous log growth g = {FOUNDER_TARGET_LOG_ANNUAL:.4f}/yr). At an honest post-haircut, "
        f"post-cost 12-pillar net Sharpe of {sr_flag:.2f} (DYNAMIC_RATCHET_TOTAL), the continuous-time "
        f"Kelly variance-drag law g(sigma) = SR*sigma - 0.5*sigma^2 caps realized compounding at "
        f"{daily_geo_flag * 100.0:.3f}%/day ({cagr_flag * 100.0:.1f}%/yr CAGR, realized vol {vol_flag * 100.0:.1f}%), "
        f"leaving a gap of {(FOUNDER_TARGET_DAILY_GEO - daily_geo_flag) * 10_000.0:.1f} bps/day below 1%/day. "
        f"Achieving 1.00%/day at a survivable 50% volatility cap (where variance drag alone consumes 12.5%/yr "
        f"before fat-tail kurtosis) would require a post-cost Sharpe of {required_sr_for_1pct_day_at_50v:.2f} "
        f"(or SR >= {required_sr_full_kelly_unconstrained:.2f} even at uninvestable full-Kelly leverage with "
        f"~270% annualized vol and near-certain exchange liquidation). Furthermore, Almgren-Chriss market impact "
        f"(Y=0.70) bounds percentage return as equity grows: total annual dollar profit peaks at "
        f"${opt_aum:,.0f} AUM (${max_profit_fmt}/yr), with SR=1.0 breakeven capacity at ${be_aum:,.0f}."
    )

    return to_json_safe({
        "starting_capital_usd": f"{start_dec:.2f}",
        "founder_benchmark": {
            "target_daily_geo_return": FOUNDER_TARGET_DAILY_GEO,
            "target_daily_geo_pct": 1.0,
            "target_annual_cagr": _clean_float(FOUNDER_TARGET_ANNUAL_CAGR, 4),
            "target_annual_cagr_pct": _clean_float(FOUNDER_TARGET_ANNUAL_CAGR * 100.0, 2),
            "target_continuous_log_growth_yr": _clean_float(FOUNDER_TARGET_LOG_ANNUAL, 4),
        },
        "flagship_achieved_dynamic_ratchet": {
            "avg_daily_geo_return": _clean_float(daily_geo_flag, 6),
            "avg_daily_geo_pct": _clean_float(daily_geo_flag * 100.0, 4),
            "annualized_cagr": _clean_float(cagr_flag, 6),
            "annualized_cagr_pct": _clean_float(cagr_flag * 100.0, 2),
            "daily_gap_bp": _clean_float((FOUNDER_TARGET_DAILY_GEO - daily_geo_flag) * 10_000.0, 2),
            "cagr_gap_pct_points": _clean_float((FOUNDER_TARGET_ANNUAL_CAGR - cagr_flag) * 100.0, 2),
            "yr1_equity_usd": flagship["decimal_nav_accounting"]["yr1_nav_usd"],
            "yr2_equity_usd": flagship["decimal_nav_accounting"]["yr2_nav_usd"],
            "yr3_projected_equity_usd": flagship["decimal_nav_accounting"]["yr3_projected_nav_usd"],
        },
        "max_prop_50v_achieved": {
            "avg_daily_geo_return": _clean_float(daily_geo_max, 6),
            "avg_daily_geo_pct": _clean_float(daily_geo_max * 100.0, 4),
            "annualized_cagr_pct": _clean_float(cagr_max * 100.0, 2),
            "daily_gap_bp": _clean_float((FOUNDER_TARGET_DAILY_GEO - daily_geo_max) * 10_000.0, 2),
        },
        "kelly_variance_drag_bounds": {
            "realized_net_sharpe_flagship": _clean_float(sr_flag, 4),
            "full_kelly_unconstrained_vol_ann": _clean_float(full_kelly_opt_vol, 4),
            "full_kelly_theoretical_daily_geo_pct": _clean_float(full_kelly_daily_geo * 100.0, 4),
            "half_kelly_vol_ann": _clean_float(half_kelly_vol, 4),
            "half_kelly_theoretical_daily_geo_pct": _clean_float(half_kelly_daily_geo * 100.0, 4),
            "variance_drag_at_50pct_vol_ann": _clean_float(var_drag_50v, 4),
            "required_sharpe_for_1pct_day_at_50pct_vol": _clean_float(required_sr_for_1pct_day_at_50v, 4),
            "required_sharpe_for_1pct_day_full_kelly": _clean_float(required_sr_full_kelly_unconstrained, 4),
            "can_honestly_claim_1pct_every_day": False,
        },
        "capacity_bound": {
            "optimal_aum_for_max_profit_usd": _clean_float(opt_aum, 2),
            "max_annual_dollar_profit_usd": max_profit_usd,
            "breakeven_aum_usd_sr1": _clean_float(be_aum, 2),
            "zero_alpha_aum_usd": capacity_curve["zero_alpha_aum_usd"],
        },
        "profiles_comparison": profile_rows,
        "mathematical_explanation": explanation,
    })


def find_verified_cost_breakeven_mult(
    panel: Mapping[str, Any],
    *,
    starting_capital_usd: Union[float, int, Decimal] = 200_000.0,
    profile: str = "DYNAMIC_RATCHET_TOTAL",
    precomputed_points: Optional[Mapping[float, float]] = None,
    max_mult: float = _MAX_FINITE_RATIO,
    tol_mult: float = 0.05,
    max_bisect_iters: int = 8,
) -> Dict[str, Any]:
    """Bracket and refine exact cost breakeven multiplier via actual simulator evaluations.

    Replaces linear extrapolation with true simulator-evaluated bracketing +
    bisection so replaying below `bracket_low_mult` yields `annualized_return > 0`
    and replaying above `bracket_high_mult` yields `annualized_return <= 0`.
    """
    cache: Dict[float, float] = {}
    if precomputed_points:
        for k, v in precomputed_points.items():
            cache[round(float(k), 6)] = float(v)
    eval_count = 0

    def _eval(mult: float) -> float:
        nonlocal eval_count
        key = round(float(mult), 6)
        if key in cache:
            return cache[key]
        sim = simulate_total_apex_system(
            starting_capital_usd=starting_capital_usd,
            cost_mult=key,
            profile=profile,
            custom_panel=panel,
            live=False,
        )
        val = float(sim["net_metrics"]["annualized_return"])
        cache[key] = val
        eval_count += 1
        return val

    r1 = _eval(1.0)
    lo: Optional[float] = None
    r_lo: float = 0.0
    hi: Optional[float] = None
    r_hi: float = 0.0

    if r1 <= 0.0:
        hi, r_hi = 1.0, r1
        for cand in (0.5, 0.25, 0.1, 0.05, 0.01):
            rc = _eval(cand)
            if rc > 0.0:
                lo, r_lo = cand, rc
                break
            hi, r_hi = cand, rc
        if lo is None:
            return to_json_safe({
                "cost_breakeven_mult": 0.0,
                "method": "actual_simulator_bracket_bisection",
                "bracket_verified": False,
                "bracket_low_mult": 0.0,
                "bracket_low_ann_return": _clean_float(r_hi, 6),
                "bracket_high_mult": _clean_float(hi, 4),
                "bracket_high_ann_return": _clean_float(r_hi, 6),
                "evaluations": eval_count,
            })
    else:
        # Use tightest already-evaluated positive/non-positive points
        pos_pts = sorted((m, r) for m, r in cache.items() if r > 0.0)
        neg_pts = sorted((m, r) for m, r in cache.items() if r <= 0.0)
        lo, r_lo = pos_pts[-1]
        above_neg = [(m, r) for m, r in neg_pts if m > lo]
        if above_neg:
            hi, r_hi = above_neg[0]
        else:
            step_mult = lo
            while step_mult < max_mult:
                cand = min(float(max_mult), step_mult * 2.0)
                rc = _eval(cand)
                if rc > 0.0:
                    lo, r_lo = cand, rc
                    step_mult = cand
                else:
                    hi, r_hi = cand, rc
                    break

    if hi is None:
        return to_json_safe({
            "cost_breakeven_mult": _clean_float(float(max_mult), 4),
            "method": "actual_simulator_bracket_bisection",
            "bracket_verified": False,
            "at_max_mult_ceiling": True,
            "bracket_low_mult": _clean_float(lo, 4),
            "bracket_low_ann_return": _clean_float(r_lo, 6),
            "bracket_high_mult": _clean_float(float(max_mult), 4),
            "bracket_high_ann_return": _clean_float(r_lo, 6),
            "evaluations": eval_count,
        })

    for _ in range(max_bisect_iters):
        if (hi - lo) <= tol_mult:
            break
        mid = 0.5 * (lo + hi)
        r_mid = _eval(mid)
        if r_mid > 0.0:
            lo, r_lo = mid, r_mid
        else:
            hi, r_hi = mid, r_mid
        if abs(r_mid) <= 1e-4:
            break

    breakeven = 0.5 * (lo + hi)
    return to_json_safe({
        "cost_breakeven_mult": _clean_float(breakeven, 4),
        "method": "actual_simulator_bracket_bisection",
        "bracket_verified": bool(r_lo > 0.0 and r_hi <= 0.0),
        "bracket_low_mult": _clean_float(lo, 4),
        "bracket_low_ann_return": _clean_float(r_lo, 6),
        "bracket_high_mult": _clean_float(hi, 4),
        "bracket_high_ann_return": _clean_float(r_hi, 6),
        "evaluations": eval_count,
    })


# ---------------------------------------------------------------------------
# Master Orchestrator Summary Builder (`build_total_system_summary`)
# ---------------------------------------------------------------------------
def build_total_system_summary(
    starting_capital_usd: Union[float, int, Decimal] = 200_000.0,
    *,
    n_days: int = 730,
    seed: int = 20261122,
    live: bool = False,
) -> Dict[str, Any]:
    """Build the complete verified Wave 15 12-Pillar Total-System Orchestrator Master Summary.

    Unifies on a single deterministic 730-day panel:
      - Normal vs Crisis 12x12 SPD correlation verification
      - All 5 compounding vol profiles (`LP_10V` .. `DYNAMIC_RATCHET_TOTAL`) from `$200k`
      - Exact `daily_compounding_gap_analysis` vs `1%/day` (`+3,678%/yr`)
      - Cost stress ladder (`1.0x / 1.5x / 2.0x / 3.0x`) + simulator-verified `cost_breakeven_mult`
      - Per-period Almgren-Chriss AUM capacity scaling (`$100k -> $250M`) & optimal AUM profit
      - 7-crisis 2-stage modeled stress scenarios across all 5 profiles + SVI put shock audit
      - State-isolated Purged Walk-Forward OOS (4 splits, purge=5, embargo=5), DSR (N=320), CSCV PBO
      - Embedded bit-for-bit Lookahead Shuffling Proof (`prefix_sha256`) + null control composite gate
      - 64-hex tamper-evident SHA-256 audit seal over canonical RFC-8259 JSON
    """
    guard_paper_shadow_only(live=live)
    start_dec = _to_decimal_cents(starting_capital_usd, rounding=ROUND_HALF_UP)
    if start_dec <= _DEC_ZERO:
        raise ValueError(f"starting_capital_usd must be > 0, got {starting_capital_usd!r}")

    # 1. Correlation structure verification (Normal vs Crisis Correlation Convergence)
    corr_normal = build_12_pillar_correlation_matrix(stress_mode=False)
    corr_crisis = build_12_pillar_correlation_matrix(stress_mode=True)
    corr_audit = {
        "pillar_order": list(PILLAR_IDS),
        "normal_matrix": corr_normal,
        "crisis_matrix": corr_crisis,
        "normal_spd_audit": verify_correlation_matrix_spd(corr_normal),
        "crisis_spd_audit": verify_correlation_matrix_spd(corr_crisis),
    }

    # 2. Generate deterministic 730-day multi-regime panel (honest live haircut ON)
    panel = generate_total_system_panel(n_days=n_days, seed=seed, live_haircut_enabled=True)

    # Standalone post-haircut pillar diagnostics (1x unlevered)
    standalone_pillars: List[Dict[str, Any]] = []
    for sp in PILLAR_CATALOG:
        st = compute_institutional_metrics(panel["pillar_returns"][sp.pillar_id])
        standalone_pillars.append({
            **sp.to_dict(),
            "standalone_post_haircut_ann_return": st["annualized_return"],
            "standalone_post_haircut_cagr": st["cagr"],
            "standalone_post_haircut_vol": st["annualized_vol"],
            "standalone_post_haircut_sharpe": st["sharpe"],
            "standalone_post_haircut_max_dd": st["max_drawdown"],
        })

    # 3. Full 730-day causal simulation across ALL 5 compounding profiles from starting_capital_usd
    profile_sims: Dict[str, Dict[str, Any]] = {}
    profile_avg_lev_weights: Dict[str, Dict[str, float]] = {}
    profile_funded_put_fracs: Dict[str, float] = {}
    cscv_candidates: Dict[str, List[float]] = {}

    for pid in VOL_PROFILE_IDS:
        sim = simulate_total_apex_system(
            starting_capital_usd=start_dec,
            cost_mult=1.0,
            profile=pid,
            custom_panel=panel,
            live=False,
        )
        profile_sims[pid] = sim
        cscv_candidates[pid] = list(sim["net_returns"])
        lev_hist = sim["levered_weight_history"]
        profile_avg_lev_weights[pid] = {
            pl: math.fsum(float(row[pl]) for row in lev_hist) / max(len(lev_hist), 1)
            for pl in PILLAR_IDS
        }
        profile_funded_put_fracs[pid] = float(
            sim["svi_put_hedge_budget"]["avg_held_put_notional_nav_frac"]
        )

    # 4. Execution cost stress ladder (1.0x / 1.5x / 2.0x / 3.0x) on DYNAMIC_RATCHET_TOTAL
    flagship_sim = profile_sims["DYNAMIC_RATCHET_TOTAL"]
    cost_ladder: List[Dict[str, Any]] = []
    precomputed_cost_pts: Dict[float, float] = {}
    for mult in DEFAULT_COST_MULTIPLIERS:
        sim_m = flagship_sim if abs(mult - 1.0) <= 1e-12 else simulate_total_apex_system(
            starting_capital_usd=start_dec,
            cost_mult=mult,
            profile="DYNAMIC_RATCHET_TOTAL",
            custom_panel=panel,
            live=False,
        )
        if abs(mult - 2.0) <= 1e-12:
            cscv_candidates["DYNAMIC_RATCHET_2X_COST"] = list(sim_m["net_returns"])
        nm = sim_m["net_metrics"]
        acc = sim_m["decimal_nav_accounting"]
        precomputed_cost_pts[float(mult)] = float(nm["annualized_return"])
        cost_ladder.append({
            "cost_mult": _clean_float(mult, 2),
            "annualized_net_return": nm["annualized_return"],
            "cagr": nm["cagr"],
            "net_sharpe": nm["sharpe"],
            "max_drawdown": nm["max_drawdown"],
            "ending_nav_usd": acc["ending_nav_usd"],
            "total_exec_cost_usd": acc["total_exec_cost_usd"],
            "passes_positive_return": bool(float(nm["annualized_return"]) > 0.0),
        })

    # Simulator-verified bracket + bisection cost breakeven (replaces linear extrapolation)
    breakeven_audit = find_verified_cost_breakeven_mult(
        panel=panel,
        starting_capital_usd=start_dec,
        profile="DYNAMIC_RATCHET_TOTAL",
        precomputed_points=precomputed_cost_pts,
    )
    cost_breakeven_mult = float(breakeven_audit["cost_breakeven_mult"])

    # 5. Almgren-Chriss AUM capacity scaling ($100k -> $250M) & optimal AUM dollar profit
    capacity_curve = compute_total_system_capacity_curve(
        flagship_sim,
        aum_tiers_usd=DEFAULT_AUM_TIERS_USD,
        target_sharpe_breakeven=1.0,
    )

    # 6. 7-Crisis 2-stage modeled stress suite across ALL 5 profiles + SVI crash put audit
    seven_crisis_suite = run_seven_crisis_stress_suite(
        profile_avg_lev_weights,
        profile_funded_put_notional_frac=profile_funded_put_fracs,
    )
    svi_convexity_audit = audit_svi_tail_hedge_convexity(start_dec)

    # 7. Purged Walk-Forward OOS, DSR (N=320, FIRM_SR_SD=0.91), CSCV PBO, Lookahead Proof
    purged_wf = run_purged_walk_forward_oos(
        panel,
        starting_capital_usd=start_dec,
        profile="DYNAMIC_RATCHET_TOTAL",
        n_splits=4,
        purge_bars=5,
        embargo_bars=5,
        min_train_bars=min(180, n_days // 3),
    )
    # Add two conservative benchmark series so CSCV PBO has 8 diverse candidates
    eq_w_series = [
        math.fsum(panel["pillar_returns"][pid][t] for pid in PILLAR_IDS) / len(PILLAR_IDS)
        for t in range(n_days)
    ]
    cscv_candidates["EQUAL_WEIGHT_1X"] = eq_w_series
    cscv_candidates["CARRY_TREND_ONLY_1X"] = list(panel["pillar_returns"]["hl_core_perp_carry_trend"])
    cscv_pbo = compute_cscv_pbo(cscv_candidates, n_blocks=8)

    lookahead_proof = run_total_system_lookahead_proof(
        panel=panel,
        starting_capital_usd=start_dec,
        profile="DYNAMIC_RATCHET_TOTAL",
        cutoff_idx=n_days // 2,
        seed=seed,
    )

    # 8. Daily Compounding Gap Analysis vs Founder 1%/day (+3,678%/yr)
    gap_analysis = compute_daily_compounding_gap_analysis(
        profile_sims=profile_sims,
        capacity_curve=capacity_curve,
        starting_capital_usd=start_dec,
    )

    # Compact profile benchmark table (without raw 730-day arrays to keep summary crisp & fast)
    profile_benchmark_table: List[Dict[str, Any]] = []
    for pid in VOL_PROFILE_IDS:
        sim = profile_sims[pid]
        nm = sim["net_metrics"]
        acc = sim["decimal_nav_accounting"]
        tel = sim["portfolio_telemetry"]
        cr = seven_crisis_suite[pid]
        profile_benchmark_table.append({
            "profile": pid,
            "display_name": VOL_PROFILES[pid].display_name,
            "target_vol_ann": VOL_PROFILES[pid].target_vol_ann,
            "realized_vol_ann": nm["annualized_vol"],
            "avg_gross_leverage": tel["avg_gross_leverage"],
            "avg_enb": tel["avg_enb"],
            "avg_margin_util": tel["avg_margin_util"],
            "max_standalone_margin_util": tel["max_standalone_margin_util"],
            "avg_daily_geo_return": nm["avg_daily_geo_return"],
            "annualized_return": nm["annualized_return"],
            "cagr": nm["cagr"],
            "net_sharpe": nm["sharpe"],
            "sortino": nm["sortino"],
            "calmar": nm["calmar"],
            "max_drawdown": nm["max_drawdown"],
            "cvar_99": nm["cvar_99"],
            "dsr": nm["dsr"],
            "psr": nm["psr"],
            "starting_nav_usd": acc["starting_nav_usd"],
            "yr1_nav_usd": acc["yr1_nav_usd"],
            "yr2_nav_usd": acc["yr2_nav_usd"],
            "yr3_projected_nav_usd": acc["yr3_projected_nav_usd"],
            "exact_nav_conservation": acc["exact_conservation_passed"],
            "exact_attribution_reconciled": acc["exact_attribution_reconciled"],
            "worst_crisis_drawdown": cr["worst_crisis_drawdown"],
            "all_7_crises_survived": cr["all_crises_survived"],
            "liquidated": sim["liquidated"],
        })

    payload_no_hash: Dict[str, Any] = to_json_safe({
        "schema_version": "apex.wave15.total_system_orchestrator.v2",
        "engine_id": ENGINE_ID,
        "engine_version": ENGINE_VERSION,
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "candidate_status": CANDIDATE_STATUS,
        "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
        "advisory_only": ADVISORY_ONLY,
        "provenance_tier": PROVENANCE_TIER,
        "is_live_data": False,
        "live_claims": False,
        "firm_registry_trials": FIRM_REGISTRY_TRIALS,
        "firm_sr_sd": FIRM_SR_SD,
        "starting_capital_usd": f"{start_dec:.2f}",
        "simulation_days": int(n_days),
        "pillar_count": len(PILLAR_IDS),
        "pillars": standalone_pillars,
        "correlation_audit": corr_audit,
        "vol_profiles": [VOL_PROFILES[pid].to_dict() for pid in VOL_PROFILE_IDS],
        "profile_benchmark_table": profile_benchmark_table,
        "flagship_decimal_accounting": flagship_sim["decimal_nav_accounting"],
        "flagship_svi_put_budget": flagship_sim["svi_put_hedge_budget"],
        "flagship_execution_cost_model": flagship_sim["execution_cost_model"],
        "flagship_latest_weights": flagship_sim["portfolio_telemetry"]["latest_weights"],
        "flagship_latest_levered_weights": flagship_sim["portfolio_telemetry"]["latest_levered_weights"],
        "daily_compounding_gap_analysis": gap_analysis,
        "cost_stress_ladder": {
            "multipliers": list(DEFAULT_COST_MULTIPLIERS),
            "cost_breakeven_mult": _clean_float(cost_breakeven_mult, 4),
            "cost_breakeven_verification": breakeven_audit,
            "results": cost_ladder,
        },
        "aum_capacity_scaling": capacity_curve,
        "seven_crisis_stress_suite": seven_crisis_suite,
        "svi_tail_hedge_audit": svi_convexity_audit,
        "statistical_validation": {
            "purged_walk_forward_oos": purged_wf,
            "flagship_dsr_320_trials": flagship_sim["net_metrics"]["dsr"],
            "flagship_psr": flagship_sim["net_metrics"]["psr"],
            "expected_max_sharpe_ann_320_trials": flagship_sim["net_metrics"]["expected_max_sharpe_ann"],
            "cscv_pbo": cscv_pbo,
            "lookahead_shuffling_proof": lookahead_proof,
        },
        "disclosures": [
            "PAPER_SHADOW_ONLY: zero live order authority (LIVE_ORDER_CAPABLE=False); live=True raises PermissionError.",
            "UNREGISTERED_RESEARCH_CANDIDATE: docs/HL_EDGE.md and apex/trials.py untouched; requires pre-registration & sealed holdout prior to paper promotion.",
            "FEE_SCHEDULE_VERIFIED=False: base-tier venue fees + explicit half-spread + slippage per apex/venue_profiles.py & GROUND_TRUTH.md §1 require live venue verification.",
            "OFFLINE_CERTIFICATION_PREVIEW: deterministic multi-pillar simulation (is_live_data=False, live_claims=False); never conflate with funded mainnet.",
            "Standalone margin enforcement (GROUND_TRUTH.md §1.1 & §4): aggregate standalone undiscounted margin ceiling enforced without unverified cross-venue margin or Layer 1/2 financing discounts.",
            "Seven-crisis scenarios are explicitly modeled_crisis_stress_scenarios (2-stage Day-1 unthrottled impact + post-trigger exit slippage & aftershock), not historical tick replay.",
        ],
    })

    canonical = dumps_strict_json(payload_no_hash)
    summary_sha = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    payload_no_hash["summary_sha256"] = summary_sha
    # Final RFC-8259 strict serialization check
    _ = dumps_strict_json(payload_no_hash)
    return payload_no_hash


# ===========================================================================
# Wave 29-D (Pure Lane A): APEX Neural System Readiness & Coverage Matrix
# Schema: `apex.total_system_orchestrator.v1`
# Strictly `PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`, zero I/O
# in pure composition mode, exact Decimal arithmetic, viewer-safe zero-secret.
# ===========================================================================
_W29D_Q2: Decimal = Decimal("0.01")
_W29D_Q4: Decimal = Decimal("0.0001")
_W29D_ZERO: Decimal = Decimal("0")
_W29D_HUNDRED: Decimal = Decimal("100")

_W29D_URL_RE = re.compile(r"""(?:https?|wss?|ftp)://[^\s<>"'\x60\\)\]}]+""", re.IGNORECASE)
_W29D_HEX64_RE = re.compile(r"\b0x[0-9a-fA-F]{64}\b")
_W29D_EVM_ADDR_RE = re.compile(r"\b0x[0-9a-fA-F]{40}\b")
_W29D_PEM_RE = re.compile(r"-----BEGIN\s+[A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?(?:-----END\s+[A-Z0-9 ]*PRIVATE KEY-----|$)")
_W29D_BEARER_RE = re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{12,}", re.IGNORECASE)
_W29D_API_TOKEN_RE = re.compile(
    r"(?:\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,}\b|\bgh[pousr]_[A-Za-z0-9]{16,}\b|\bAKIA[0-9A-Z]{16}\b)"
)
_W29D_BASE58_RE = re.compile(r"(?<![A-Za-z0-9_/-])[1-9A-HJ-NP-Za-km-z]{32,44}(?![A-Za-z0-9_/-])")
_W29D_HOST_PATH_RE = re.compile(
    r"(?:[A-Za-z]:\\{1,2}(?:Users|Windows|Program Files|Temp)\\[^\s\"']+|"
    r"[A-Za-z]:/(?:Users|Windows|Program Files|Temp)/[^\s\"']+|"
    r"/(?:Users|home|root|var/tmp|tmp)/[^\s\"']+)"
)
_W29D_SENSITIVE_KEY_RE = re.compile(
    r"(?i)(?:private[_-]?key|secret|password|passwd|api[_-]?key|access[_-]?token|refresh[_-]?token|"
    r"auth[_-]?token|bearer|mnemonic|seed[_-]?phrase|cookie|rpc[_-]?url|ws[_-]?url|webhook|"
    r"wallet[_-]?addr|pubkey|signer|deployer[_-]?key|operator[_-]?key|agent[_-]?key|raw[_-]?url)"
)

_W29D_EXPECTED_PAPER_BOOKS: Tuple[str, ...] = (
    "grand_main_stack",
    "live_edge_book",
    "carry_book",
    "omni_market_stack",
    "unified_real_stack",
    "live_marathon",
    "multi_sleeve_stack",
    "master_all_stacks",
    "specialist_matrix",
    "edge_scanner",
    "xarb_engine",
    "onchain_mev",
    "hyperlend_keeper",
    "solana_jito_extractor",
    "bubblemap_alpha",
    "max_profit_blueprint",
    "mev_bot",
    "mev_measured",
    "sol_jito_bot",
    "meme_jito_bot",
    "usd_rate_map",
    "weather_markets",
)


@dataclass(frozen=True)
class MasterDeskSpec:
    """Canonical specification for one of APEX's 10 Master Strategy desks (§9)."""

    desk_id: str
    display_name: str
    domain_tags: Tuple[str, ...]
    anchor_modules: Tuple[str, ...]
    mapped_paper_books: Tuple[str, ...]
    mapped_bots: Tuple[str, ...]
    priority_tier: str


@dataclass(frozen=True)
class StandaloneBotOrchestratorSpec:
    """Canonical specification for one of APEX's 11 standalone bots."""

    bot_id: str
    lane: str
    host_region: str
    desk_id: str
    expected_runner: str
    mapped_paper_book: str


@dataclass(frozen=True)
class CrossDeskCouplingSpec:
    """Canonical specification for one of APEX's 15 Master Strategy cross-desk couplings."""

    coupling_id: str
    section_ref: str
    source_desk_id: str
    target_desk_id: str
    is_safety_veto: bool
    summary: str


MASTER_TEN_DESKS: Tuple[MasterDeskSpec, ...] = (
    MasterDeskSpec(
        desk_id="D01_TREND",
        display_name="1. Trend Desk",
        domain_tags=("alpha", "strategies", "fund", "risk"),
        anchor_modules=("apex/roc_reset.py", "apex/bayes_v2.py", "apex/fund/ma_trend.py", "apex/stop_throttle_study.py"),
        mapped_paper_books=("grand_main_stack", "live_marathon"),
        mapped_bots=(),
        priority_tier="CORE_PRIMARY",
    ),
    MasterDeskSpec(
        desk_id="D02_CARRY",
        display_name="2. Carry Desk",
        domain_tags=("live_lane_b_readonly_count", "fund", "rates"),
        anchor_modules=("apex/live/stack_exec.py", "apex/carry_exec/engine.py", "apex/fund/carry_forward_book.py", "apex/cross_venue.py"),
        mapped_paper_books=("carry_book", "xarb_engine"),
        mapped_bots=(),
        priority_tier="CORE_PRIMARY",
    ),
    MasterDeskSpec(
        desk_id="D03_FADE_SHOCKS",
        display_name="3. Fade & Shocks Desk",
        domain_tags=("strategies", "alpha", "fund"),
        anchor_modules=("apex/fade_forward.py", "apex/fade_cross_only.py", "apex/fade_residual.py", "apex/buy_the_breakers.py"),
        mapped_paper_books=("live_edge_book", "multi_sleeve_stack"),
        mapped_bots=(),
        priority_tier="CORE_PRIMARY",
    ),
    MasterDeskSpec(
        desk_id="D04_MEME",
        display_name="4. Meme Desk (M1-M10 + H1-H2)",
        domain_tags=("meme_desk", "standalone_bots", "rust_speed_stack"),
        anchor_modules=("apex/meme_shield.py", "apex/meme_desk/sniper_engine.py", "apex/meme_desk/copy_grad_rot.py", "apex/meme_desk/shadow_runner.py"),
        mapped_paper_books=("meme_jito_bot", "bubblemap_alpha"),
        mapped_bots=("meme_jito_bot",),
        priority_tier="HIGH_CONVEXITY",
    ),
    MasterDeskSpec(
        desk_id="D05_LIQ_ORACLE",
        display_name="5. Liquidation & Oracle Desk (O1-O4)",
        domain_tags=("liq_desk", "standalone_bots", "rust_speed_stack"),
        anchor_modules=("apex/liq_desk/cascade_and_radar.py", "apex/oev_oracle_engine.py", "apex/mev_liquidation_queue.py", "apex/mev_ops_telemetry.py"),
        mapped_paper_books=("mev_bot", "mev_measured", "onchain_mev", "hyperlend_keeper", "sol_jito_bot", "solana_jito_extractor"),
        mapped_bots=("mev_bot", "sui_mev_bot", "keepers_evm", "evm_hidden_edges_bot", "univ4_fluid_bot", "oracle_rebase_bot", "pga_gas_optimizer", "sol_jito_bot", "hypercore_evm_arb"),
        priority_tier="ZERO_CAP_PRIMARY",
    ),
    MasterDeskSpec(
        desk_id="D06_RATE",
        display_name="6. Rate Desk (R1-R3)",
        domain_tags=("rates", "options"),
        anchor_modules=("apex/rates/usd_rate_map.py", "apex/treasury_yield_engine.py"),
        mapped_paper_books=("usd_rate_map",),
        mapped_bots=(),
        priority_tier="TREASURY_SPINE",
    ),
    MasterDeskSpec(
        desk_id="D07_GROUND_TRUTH",
        display_name="7. Ground-Truth Desk (G1-G3)",
        domain_tags=("ground_truth",),
        anchor_modules=("apex/ground_truth/thermal_and_onchain.py", "apex/onchain_flow_engine.py"),
        mapped_paper_books=("edge_scanner",),
        mapped_bots=(),
        priority_tier="SIGNAL_INTELLIGENCE",
    ),
    MasterDeskSpec(
        desk_id="D08_SESSION",
        display_name="8. Session Desk (S1-S3)",
        domain_tags=("sessions", "execution"),
        anchor_modules=("apex/sessions/session_desk.py", "apex/hour_season.py", "apex/holiday_calendars_global.py"),
        mapped_paper_books=("omni_market_stack", "unified_real_stack"),
        mapped_bots=(),
        priority_tier="STRUCTURAL_ALPHA",
    ),
    MasterDeskSpec(
        desk_id="D09_PREDICTION_WEATHER",
        display_name="9. Prediction & Weather Desk (I2, H16)",
        domain_tags=("ground_truth", "options"),
        anchor_modules=("apex/weather_markets.py", "apex/prediction_arb_engine.py"),
        mapped_paper_books=("weather_markets",),
        mapped_bots=(),
        priority_tier="UNCORRELATED_ALPHA",
    ),
    MasterDeskSpec(
        desk_id="D10_FLOW_DETECTIVE",
        display_name="10. Flow & Detective Desk (H1-H16, TWAP, Depeg)",
        domain_tags=("ground_truth", "micro", "standalone_bots"),
        anchor_modules=("apex/detective_funding_loops.py", "apex/flow_calendar_desk.py", "apex/twap_lifecycle.py", "apex/master_couplings_engine.py"),
        mapped_paper_books=("master_all_stacks", "specialist_matrix", "max_profit_blueprint"),
        mapped_bots=("stablecoin_depeg_bot",),
        priority_tier="CROSS_DESK_FABRIC",
    ),
)

STANDALONE_ELEVEN_BOTS: Tuple[StandaloneBotOrchestratorSpec, ...] = (
    StandaloneBotOrchestratorSpec("mev_bot", "LANE_B", "Tokyo (ap-northeast-1)", "D05_LIQ_ORACLE", "mev_bot/hyperevm_ws_keeper.mjs", "mev_bot"),
    StandaloneBotOrchestratorSpec("sui_mev_bot", "LANE_A", "Tokyo (ap-northeast-1)", "D05_LIQ_ORACLE", "sui_mev_bot/sui_keeper.mjs", "sui_mev_bot"),
    StandaloneBotOrchestratorSpec("keepers_evm", "LANE_A", "Tokyo (ap-northeast-1)", "D05_LIQ_ORACLE", "keepers_evm/keeper_runner.mjs", "keepers_evm"),
    StandaloneBotOrchestratorSpec("evm_hidden_edges_bot", "LANE_A", "Tokyo (ap-northeast-1)", "D05_LIQ_ORACLE", "evm_hidden_edges_bot/hidden_edges_runner.mjs", "evm_hidden_edges_bot"),
    StandaloneBotOrchestratorSpec("univ4_fluid_bot", "LANE_A", "Tokyo (ap-northeast-1)", "D05_LIQ_ORACLE", "univ4_fluid_bot/univ4_fluid_runner.mjs", "univ4_fluid_bot"),
    StandaloneBotOrchestratorSpec("oracle_rebase_bot", "LANE_A", "Tokyo (ap-northeast-1)", "D05_LIQ_ORACLE", "oracle_rebase_bot/oracle_rebase_runner.mjs", "oracle_rebase_bot"),
    StandaloneBotOrchestratorSpec("pga_gas_optimizer", "LANE_A", "Tokyo (ap-northeast-1)", "D05_LIQ_ORACLE", "pga_gas_optimizer/pga_runner.mjs", "pga_gas_optimizer"),
    StandaloneBotOrchestratorSpec("sol_jito_bot", "LANE_A", "Frankfurt/Amsterdam/NY", "D05_LIQ_ORACLE", "sol_jito_bot/sol_jito_runner.mjs", "sol_jito_bot"),
    StandaloneBotOrchestratorSpec("meme_jito_bot", "LANE_A", "Frankfurt/Amsterdam/NY", "D04_MEME", "meme_jito_bot/meme_jito_runner.mjs", "meme_jito_bot"),
    StandaloneBotOrchestratorSpec("stablecoin_depeg_bot", "LANE_A", "Tokyo (ap-northeast-1)", "D10_FLOW_DETECTIVE", "stablecoin_depeg_bot/depeg_runner.mjs", "stablecoin_depeg_bot"),
    StandaloneBotOrchestratorSpec("hypercore_evm_arb", "LANE_A", "Tokyo (ap-northeast-1)", "D05_LIQ_ORACLE", "hypercore_evm_arb/hypercore_arb_runner.mjs", "hypercore_evm_arb"),
)

MASTER_FIFTEEN_COUPLINGS: Tuple[CrossDeskCouplingSpec, ...] = (
    CrossDeskCouplingSpec("C01_SHIELD_X_PERPS", "S8#1", "D04_MEME", "D03_FADE_SHOCKS", False, "Meme Shield rot score -> HL meme perp short"),
    CrossDeskCouplingSpec("C02_ROC_RESET_X_CARRY", "S8#2", "D01_TREND", "D02_CARRY", False, "Trend/MA200 filter gating carry long legs"),
    CrossDeskCouplingSpec("C03_WHALE_X_ROC_RESET", "S8#3", "D04_MEME", "D01_TREND", False, "Vetted wallet-book confluence gating trend entries"),
    CrossDeskCouplingSpec("C04_TWAP_X_FADE_VETO", "S8#4", "D10_FLOW_DETECTIVE", "D03_FADE_SHOCKS", True, "Hard veto blocking weekend fade against active HL TWAP"),
    CrossDeskCouplingSpec("C05_WEATHER_X_ENERGY_XYZ", "S8#5", "D09_PREDICTION_WEATHER", "D08_SESSION", False, "Extreme weather ensemble anomaly -> xyz energy perp bias"),
    CrossDeskCouplingSpec("C06_DISTRESS_X_CARRY", "S8#6", "D10_FLOW_DETECTIVE", "D02_CARRY", False, "Depeg-with-redemption paired with extreme perp funding carry"),
    CrossDeskCouplingSpec("C07_SHIELD_M1_M3_CONFLUENCE", "S8#7", "D04_MEME", "D04_MEME", False, "M1 sniper + M3 smart-wallet same-slot confluence with Shield override"),
    CrossDeskCouplingSpec("C08_M2_INVERSE_FACTORY_BLACKLIST", "S8#8", "D04_MEME", "D04_MEME", True, "M2 factory signature hard never-buy blacklist to M1/M3/M4"),
    CrossDeskCouplingSpec("C09_RATE_X_CARRY", "S8#9", "D06_RATE", "D02_CARRY", False, "European box-financed carry active only when spread >= 2%/yr"),
    CrossDeskCouplingSpec("C10_BOX_STRESS_X_ALL", "S8#10", "D06_RATE", "ALL_DESKS", True, "Box-spread stress spike >= 100 bp cuts leverage across all desks"),
    CrossDeskCouplingSpec("C11_O2_CASCADE_VETO_X_FADE", "S8#11", "D05_LIQ_ORACLE", "D03_FADE_SHOCKS", True, "Hard veto blocking weekend fade into dense HL liquidation clusters"),
    CrossDeskCouplingSpec("C12_G2_X_M5_HIGH_CONVICTION_SHORT", "S8#12", "D07_GROUND_TRUTH", "D04_MEME", False, "On-chain rot + unlock CEX inflow -> high-conviction short"),
    CrossDeskCouplingSpec("C13_S3_X_ROC_RESET", "S8#13", "D08_SESSION", "D01_TREND", False, "Measured session-drift window gating trend entries"),
    CrossDeskCouplingSpec("C14_O1_X_MEME_COLLAPSE_LIQ", "S8#14", "D04_MEME", "D05_LIQ_ORACLE", False, "Memecoin collapse routes into Meme exit + O1 liquidation watch"),
    CrossDeskCouplingSpec("C15_G1_X_S1_THERMAL_OVERNIGHT", "S8#15", "D07_GROUND_TRUTH", "D08_SESSION", False, "Point-in-time AI roof thermal gap entered in overnight session"),
)


def _w29d_pct(numerator: int, denominator: int) -> Decimal:
    if denominator <= 0:
        return Decimal("0.00")
    return ((Decimal(numerator) * _W29D_HUNDRED) / Decimal(denominator)).quantize(_W29D_Q2, rounding=ROUND_HALF_UP)


def _w29d_dec_str(val: Decimal, places: Decimal = _W29D_Q2) -> str:
    q = val.quantize(places, rounding=ROUND_HALF_UP)
    if q == _W29D_ZERO:
        return "0.00" if places == _W29D_Q2 else "0.0000"
    return format(q, "f")


def _w29d_safe_dec(raw: Any, default: Decimal = _W29D_ZERO) -> Decimal:
    if raw is None or isinstance(raw, bool):
        return default
    try:
        d = Decimal(str(raw).strip())
        return d if d.is_finite() else default
    except (InvalidOperation, ValueError):
        return default


def _w29d_looks_like_base58(tok: str) -> bool:
    n = len(tok)
    if n < 32 or n > 44:
        return False
    has_digit = any(ch.isdigit() for ch in tok)
    has_upper = any("A" <= ch <= "Z" for ch in tok)
    has_lower = any("a" <= ch <= "z" for ch in tok)
    return (has_digit and (has_upper or has_lower)) or (n >= 40 and has_upper and has_lower)


def _w29d_scrub_text(text: str) -> str:
    out = _W29D_PEM_RE.sub("[REDACTED_PRIVATE_KEY]", text)
    out = _W29D_URL_RE.sub("[REDACTED_URL]", out)
    out = _W29D_BEARER_RE.sub("Bearer [REDACTED]", out)
    out = _W29D_API_TOKEN_RE.sub("[REDACTED_TOKEN]", out)
    out = _W29D_HEX64_RE.sub("[REDACTED_HEX64]", out)
    out = _W29D_EVM_ADDR_RE.sub(lambda m: m.group(0)[:6] + "..." + m.group(0)[-4:], out)
    out = _W29D_BASE58_RE.sub(
        lambda m: (m.group(0)[:4] + "..." + m.group(0)[-4:]) if _w29d_looks_like_base58(m.group(0)) else m.group(0),
        out,
    )
    out = _W29D_HOST_PATH_RE.sub("<redacted-path>", out)
    return out


def _w29d_sanitize_obj(obj: Any) -> Any:
    if obj is None or isinstance(obj, bool):
        return obj
    if isinstance(obj, int):
        return obj
    if isinstance(obj, Decimal):
        if not obj.is_finite():
            raise ValueError(f"Non-finite Decimal in orchestrator matrix: {obj!r}")
        return format(obj, "f")
    if isinstance(obj, float):
        if not math.isfinite(obj):
            raise ValueError(f"Non-finite float in orchestrator matrix: {obj!r}")
        return 0.0 if abs(obj) < 1e-15 else obj
    if isinstance(obj, str):
        return _w29d_scrub_text(obj)
    if isinstance(obj, Mapping):
        clean: Dict[str, Any] = {}
        for k, v in obj.items():
            ks = str(k)
            if _W29D_SENSITIVE_KEY_RE.search(ks):
                continue
            clean[ks] = _w29d_sanitize_obj(v)
        return clean
    if isinstance(obj, (list, tuple)):
        return [_w29d_sanitize_obj(x) for x in obj]
    return _w29d_scrub_text(str(obj))


def _w29d_assert_viewer_safe(payload_no_hash: Mapping[str, Any]) -> None:
    raw = dumps_strict_json(payload_no_hash)
    if _W29D_URL_RE.search(raw):
        raise ValueError("Viewer safety violation: raw URL detected in orchestrator matrix")
    if _W29D_HEX64_RE.search(raw):
        raise ValueError("Viewer safety violation: 0x64 secret literal detected in orchestrator matrix")
    if _W29D_EVM_ADDR_RE.search(raw):
        raise ValueError("Viewer safety violation: unmasked 0x address detected in orchestrator matrix")
    if _W29D_PEM_RE.search(raw) or _W29D_API_TOKEN_RE.search(raw) or _W29D_BEARER_RE.search(raw):
        raise ValueError("Viewer safety violation: secret credential pattern detected in orchestrator matrix")
    if _W29D_HOST_PATH_RE.search(raw):
        raise ValueError("Viewer safety violation: raw host path detected in orchestrator matrix")
    for m in _W29D_BASE58_RE.finditer(raw):
        if _w29d_looks_like_base58(m.group(0)):
            raise ValueError("Viewer safety violation: unmasked Base58 address detected in orchestrator matrix")


def verify_orchestrator_matrix_integrity(matrix: Mapping[str, Any]) -> bool:
    """Verify the deterministic SHA-256 integrity seal of an `apex.total_system_orchestrator.v1` matrix."""
    expected = matrix.get("matrix_sha256")
    if not isinstance(expected, str) or len(expected) != 64:
        return False
    body = {k: v for k, v in matrix.items() if k != "matrix_sha256"}
    actual = hashlib.sha256(dumps_strict_json(body).encode("utf-8")).hexdigest()
    return hmac.compare_digest(actual, expected)


def build_total_system_orchestrator_matrix(
    estate_snapshot: Optional[Mapping[str, Any]] = None,
    *,
    repo_root: Optional[Any] = None,
    state_dir: Optional[Any] = None,
    now_utc: Optional[Any] = None,
    stale_after_minutes: Union[Decimal, int, str] = "120.00",
    live: bool = False,
) -> Dict[str, Any]:
    """Compose Estate Catalog + Live 22 Paper Books + 10 Desks + 11 Bots + 15 Couplings.

    Returns the canonical viewer-safe **APEX Neural System Readiness & Coverage Matrix**
    (`schema = "apex.total_system_orchestrator.v1"`), strictly `PAPER_SHADOW_ONLY = True`,
    `LIVE_ORDER_CAPABLE = False`, zero order submission.

    When `estate_snapshot` is provided directly, executes 100% pure deterministic logic
    with zero disk I/O or wall-clock access. When `estate_snapshot` is `None`, delegates
    read-only snapshotting to `apex.estate_full_telemetry_harvester.build_total_estate_snapshot`.
    """
    guard_paper_shadow_only(live=live)

    if estate_snapshot is None:
        harvester = importlib.import_module("apex.estate_full_telemetry_harvester")
        snapshot: Mapping[str, Any] = harvester.build_total_estate_snapshot(
            repo_root=repo_root,
            state_dir=state_dir,
            now_utc=now_utc,
            stale_after_minutes=stale_after_minutes,
            live=False,
        )
    else:
        if not isinstance(estate_snapshot, Mapping):
            raise TypeError("estate_snapshot must be a mapping produced by build_total_estate_snapshot")
        snapshot = estate_snapshot

    catalog = snapshot.get("estate_catalog") if isinstance(snapshot.get("estate_catalog"), Mapping) else {}
    paper_books_raw = snapshot.get("live_paper_books") if isinstance(snapshot.get("live_paper_books"), Mapping) else {}

    modules_list = catalog.get("modules") if isinstance(catalog.get("modules"), list) else []
    present_paths: set[str] = {
        str(m.get("rel_path")) for m in modules_list if isinstance(m, Mapping) and m.get("rel_path")
    }
    domain_counts_raw = catalog.get("domain_counts") if isinstance(catalog.get("domain_counts"), Mapping) else {}
    domain_counts = {str(k): int(v) for k, v in sorted(domain_counts_raw.items()) if isinstance(v, int)}
    bot_counts_raw = catalog.get("standalone_bot_counts") if isinstance(catalog.get("standalone_bot_counts"), Mapping) else {}
    bot_counts = {str(k): int(v) for k, v in sorted(bot_counts_raw.items()) if isinstance(v, int)}
    conn = catalog.get("connectivity_graph") if isinstance(catalog.get("connectivity_graph"), Mapping) else {}
    flags = catalog.get("flags_summary") if isinstance(catalog.get("flags_summary"), Mapping) else {}
    lane_b_ro = catalog.get("live_lane_b_readonly_summary") if isinstance(catalog.get("live_lane_b_readonly_summary"), Mapping) else {}

    books_list = paper_books_raw.get("books") if isinstance(paper_books_raw.get("books"), list) else []
    book_by_name: Dict[str, Mapping[str, Any]] = {
        str(b.get("book_name")): b for b in books_list if isinstance(b, Mapping) and b.get("book_name")
    }
    degraded_clean_ci = bool(paper_books_raw.get("degraded_clean_ci", not bool(paper_books_raw.get("state_dir_exists", False))))
    global_halt_present = bool(paper_books_raw.get("global_halt_present", False))
    expected_books = int(paper_books_raw.get("expected_book_count", len(_W29D_EXPECTED_PAPER_BOOKS)))
    hc_raw = paper_books_raw.get("health_counts") if isinstance(paper_books_raw.get("health_counts"), Mapping) else {}
    health_counts = {
        "LIVE_FRESH": int(hc_raw.get("LIVE_FRESH", 0)),
        "STALE": int(hc_raw.get("STALE", 0)),
        "EMPTY_OR_OFFLINE": int(hc_raw.get("EMPTY_OR_OFFLINE", 0)),
        "DATA_CORRUPT": int(hc_raw.get("DATA_CORRUPT", 0)),
    }
    totals_raw = paper_books_raw.get("totals") if isinstance(paper_books_raw.get("totals"), Mapping) else {}
    total_equity = _w29d_safe_dec(totals_raw.get("equity_usd"), _W29D_ZERO)
    total_pnl = _w29d_safe_dec(totals_raw.get("pnl_usd"), _W29D_ZERO)
    total_open_positions = int(totals_raw.get("open_positions", 0))

    # 1. Evaluate 10 Master Strategy Desks
    desks_matrix: List[Dict[str, Any]] = []
    desk_code_ready_map: Dict[str, bool] = {}
    desk_live_fresh_map: Dict[str, bool] = {}
    desks_code_present = 0
    desks_live_wired = 0

    for spec in MASTER_TEN_DESKS:
        present_anchors = [p for p in spec.anchor_modules if p in present_paths]
        missing_anchors = [p for p in spec.anchor_modules if p not in present_paths]
        code_pct = _w29d_pct(len(present_anchors), len(spec.anchor_modules))
        code_ready = len(present_anchors) > 0 and len(missing_anchors) == 0

        mapped_books_status: List[Dict[str, Any]] = []
        fresh_books_n = 0
        stale_books_n = 0
        corrupt_books_n = 0
        for bk_name in spec.mapped_paper_books:
            rec = book_by_name.get(bk_name)
            st = str(rec.get("health_status", "ABSENT")) if rec is not None else "ABSENT"
            if st == "LIVE_FRESH":
                fresh_books_n += 1
            elif st == "STALE":
                stale_books_n += 1
            elif st == "DATA_CORRUPT":
                corrupt_books_n += 1
            mapped_books_status.append({
                "book_name": bk_name,
                "health_status": st,
                "equity_usd": rec.get("equity_usd") if rec is not None else None,
                "pnl_usd": rec.get("pnl_usd") if rec is not None else None,
            })

        live_book_pct = _w29d_pct(fresh_books_n, len(spec.mapped_paper_books))
        readiness_score = (code_pct * Decimal("0.55") + live_book_pct * Decimal("0.45")).quantize(_W29D_Q2, rounding=ROUND_HALF_UP)

        if corrupt_books_n > 0:
            tier = "DEGRADED_DATA_ALERT"
        elif code_ready and fresh_books_n == len(spec.mapped_paper_books) and len(spec.mapped_paper_books) > 0:
            tier = "LIVE_WIRED"
        elif code_ready and fresh_books_n > 0:
            tier = "PARTIAL_LIVE_WIRED"
        elif code_ready and stale_books_n > 0:
            tier = "STALE_TELEMETRY"
        elif code_ready:
            tier = "CODE_READY_NEEDS_TELEMETRY"
        elif len(present_anchors) > 0:
            tier = "PARTIAL_CODE_BUILD"
        else:
            tier = "MISSING"

        desk_code_ready_map[spec.desk_id] = code_ready
        desk_live_fresh_map[spec.desk_id] = fresh_books_n > 0
        if code_ready:
            desks_code_present += 1
        if fresh_books_n > 0:
            desks_live_wired += 1

        desks_matrix.append({
            "desk_id": spec.desk_id,
            "display_name": spec.display_name,
            "priority_tier": spec.priority_tier,
            "domain_tags": list(spec.domain_tags),
            "anchor_modules_expected": len(spec.anchor_modules),
            "anchor_modules_present": len(present_anchors),
            "missing_anchor_modules": missing_anchors,
            "code_presence_pct": _w29d_dec_str(code_pct),
            "mapped_paper_books": mapped_books_status,
            "mapped_bots": list(spec.mapped_bots),
            "live_book_wiring_pct": _w29d_dec_str(live_book_pct),
            "readiness_score_pct": _w29d_dec_str(readiness_score),
            "readiness_tier": tier,
        })

    # 2. Evaluate 11 Standalone Bots
    bots_matrix: List[Dict[str, Any]] = []
    bots_code_present = 0
    bots_telemetry_fresh = 0
    for bspec in STANDALONE_ELEVEN_BOTS:
        src_count = bot_counts.get(bspec.bot_id, 0)
        runner_present = bspec.expected_runner in present_paths
        code_present = src_count > 0 or runner_present
        bk = book_by_name.get(bspec.mapped_paper_book)
        tel_status = str(bk.get("health_status", "ABSENT")) if bk is not None else "ABSENT"
        if code_present:
            bots_code_present += 1
        if tel_status == "LIVE_FRESH":
            bots_telemetry_fresh += 1

        if tel_status == "DATA_CORRUPT":
            bot_tier = "DEGRADED_DATA_ALERT"
        elif code_present and tel_status == "LIVE_FRESH":
            bot_tier = "SHADOW_LIVE_FRESH"
        elif code_present and tel_status == "STALE":
            bot_tier = "STALE_TELEMETRY"
        elif code_present:
            bot_tier = "DISARMED_CODE_READY_NO_TELEMETRY"
        else:
            bot_tier = "MISSING"

        bots_matrix.append({
            "bot_id": bspec.bot_id,
            "lane": bspec.lane,
            "host_region": bspec.host_region,
            "desk_id": bspec.desk_id,
            "expected_runner": bspec.expected_runner,
            "runner_present": runner_present,
            "source_file_count": src_count,
            "code_present": code_present,
            "mapped_paper_book": bspec.mapped_paper_book,
            "telemetry_health": tel_status,
            "readiness_tier": bot_tier,
        })

    # 3. Evaluate 15 Cross-Desk Couplings
    couplings_engine_present = "apex/master_couplings_engine.py" in present_paths
    couplings_matrix: List[Dict[str, Any]] = []
    couplings_code_wired = 0
    couplings_live_backed = 0
    unbacked_safety_vetoes: List[str] = []

    all_desks_ready = desks_code_present == len(MASTER_TEN_DESKS)
    any_desk_fresh = desks_live_wired > 0

    for cspec in MASTER_FIFTEEN_COUPLINGS:
        src_code = desk_code_ready_map.get(cspec.source_desk_id, False)
        tgt_code = all_desks_ready if cspec.target_desk_id == "ALL_DESKS" else desk_code_ready_map.get(cspec.target_desk_id, False)
        code_wired = couplings_engine_present and src_code and tgt_code

        src_live = desk_live_fresh_map.get(cspec.source_desk_id, False)
        tgt_live = any_desk_fresh if cspec.target_desk_id == "ALL_DESKS" else desk_live_fresh_map.get(cspec.target_desk_id, False)
        live_backed = code_wired and src_live and tgt_live

        if code_wired:
            couplings_code_wired += 1
        if live_backed:
            couplings_live_backed += 1
        if cspec.is_safety_veto and not live_backed:
            unbacked_safety_vetoes.append(cspec.coupling_id)

        couplings_matrix.append({
            "coupling_id": cspec.coupling_id,
            "section_ref": cspec.section_ref,
            "source_desk_id": cspec.source_desk_id,
            "target_desk_id": cspec.target_desk_id,
            "is_safety_veto": cspec.is_safety_veto,
            "summary": cspec.summary,
            "engine_present": couplings_engine_present,
            "code_wired": code_wired,
            "telemetry_backed": live_backed,
            "status": "LIVE_BACKED" if live_backed else ("CODE_WIRED_OFFLINE" if code_wired else "PARTIAL_OR_MISSING"),
        })

    # 4. Compute exact Decimal Coverage & Live Wiring %
    books_fresh_pct = _w29d_pct(health_counts["LIVE_FRESH"], expected_books)
    books_discovered_pct = _w29d_pct(len(books_list), expected_books)
    desks_code_pct = _w29d_pct(desks_code_present, len(MASTER_TEN_DESKS))
    desks_live_pct = _w29d_pct(desks_live_wired, len(MASTER_TEN_DESKS))
    bots_code_pct = _w29d_pct(bots_code_present, len(STANDALONE_ELEVEN_BOTS))
    bots_live_pct = _w29d_pct(bots_telemetry_fresh, len(STANDALONE_ELEVEN_BOTS))
    couplings_code_pct = _w29d_pct(couplings_code_wired, len(MASTER_FIFTEEN_COUPLINGS))
    couplings_live_pct = _w29d_pct(couplings_live_backed, len(MASTER_FIFTEEN_COUPLINGS))

    code_arch_coverage_pct = (
        desks_code_pct * Decimal("0.35")
        + bots_code_pct * Decimal("0.35")
        + couplings_code_pct * Decimal("0.30")
    ).quantize(_W29D_Q2, rounding=ROUND_HALF_UP)

    live_wiring_coverage_pct = (
        books_fresh_pct * Decimal("0.40")
        + desks_live_pct * Decimal("0.25")
        + bots_live_pct * Decimal("0.20")
        + couplings_live_pct * Decimal("0.15")
    ).quantize(_W29D_Q2, rounding=ROUND_HALF_UP)

    overall_neural_readiness_pct = (
        code_arch_coverage_pct * Decimal("0.50") + live_wiring_coverage_pct * Decimal("0.50")
    ).quantize(_W29D_Q2, rounding=ROUND_HALF_UP)

    if health_counts["DATA_CORRUPT"] > 0 or health_counts["STALE"] > 0:
        readiness_status = "DEGRADED_STALE_OR_CORRUPT"
    elif live_wiring_coverage_pct >= Decimal("75.00") and code_arch_coverage_pct >= Decimal("90.00"):
        readiness_status = "NEURAL_LIVE_GREEN"
    elif code_arch_coverage_pct >= Decimal("90.00") and live_wiring_coverage_pct == _W29D_ZERO:
        readiness_status = "CODE_COMPLETE_TELEMETRY_OFFLINE"
    elif live_wiring_coverage_pct > _W29D_ZERO:
        readiness_status = "PARTIAL_LIVE_WIRING"
    else:
        readiness_status = "PARTIAL_BUILD"

    # 5. Deterministic Blind-Spot Alerts
    blind_spot_alerts: List[Dict[str, Any]] = []
    if global_halt_present:
        blind_spot_alerts.append({
            "alert_id": "BSA-GLOBAL-HALT",
            "severity": "CRITICAL",
            "category": "SAFETY_HALT",
            "title": "state/paper/GLOBAL_HALT is active",
            "detail": "Fleet-wide paper/shadow GLOBAL_HALT file is present; risk-reduction posture enforced.",
        })
    if health_counts["DATA_CORRUPT"] > 0:
        corrupt_names = sorted(
            str(b.get("book_name")) for b in books_list if isinstance(b, Mapping) and b.get("health_status") == "DATA_CORRUPT"
        )
        blind_spot_alerts.append({
            "alert_id": "BSA-CORRUPT-BOOKS",
            "severity": "CRITICAL",
            "category": "TELEMETRY_INTEGRITY",
            "title": f"{health_counts['DATA_CORRUPT']} paper book(s) failed closed as DATA_CORRUPT",
            "detail": f"Corrupt books: {', '.join(corrupt_names[:10])}. Metrics excluded from totals.",
        })
    if degraded_clean_ci:
        blind_spot_alerts.append({
            "alert_id": "BSA-CLEAN-CI-NO-STATE",
            "severity": "INFO",
            "category": "ENVIRONMENT_POSTURE",
            "title": "state/paper/ directory absent (clean CI or fresh checkout)",
            "detail": f"0/{expected_books} paper books present on disk; live wiring honestly reported at 0.00% without fabrication.",
        })
    if health_counts["STALE"] > 0:
        stale_names = sorted(
            str(b.get("book_name")) for b in books_list if isinstance(b, Mapping) and b.get("health_status") == "STALE"
        )
        blind_spot_alerts.append({
            "alert_id": "BSA-STALE-BOOKS",
            "severity": "HIGH",
            "category": "TELEMETRY_FRESHNESS",
            "title": f"{health_counts['STALE']} paper book(s) exceeded freshness window (STALE)",
            "detail": f"Stale books: {', '.join(stale_names[:10])}. Verify scheduled paper runners.",
        })
    if health_counts["EMPTY_OR_OFFLINE"] > 0:
        empty_names = sorted(
            str(b.get("book_name")) for b in books_list if isinstance(b, Mapping) and b.get("health_status") == "EMPTY_OR_OFFLINE"
        )
        blind_spot_alerts.append({
            "alert_id": "BSA-EMPTY-OFFLINE-BOOKS",
            "severity": "MEDIUM",
            "category": "BOOK_COVERAGE",
            "title": f"{health_counts['EMPTY_OR_OFFLINE']} paper book(s) are EMPTY_OR_OFFLINE",
            "detail": f"Offline/empty books: {', '.join(empty_names[:10])}.",
        })
    missing_canon_n = int(paper_books_raw.get("canonical_books_missing_count", max(0, expected_books - len(books_list))))
    if missing_canon_n > 0 and not degraded_clean_ci:
        missing_canon_list = paper_books_raw.get("canonical_books_missing") or []
        blind_spot_alerts.append({
            "alert_id": "BSA-MISSING-CANONICAL-BOOKS",
            "severity": "MEDIUM",
            "category": "BOOK_COVERAGE",
            "title": f"{missing_canon_n}/{expected_books} canonical state/paper/* books not yet writing telemetry",
            "detail": f"Missing canonical books: {', '.join(str(x) for x in missing_canon_list[:10])}.",
        })
    if unbacked_safety_vetoes:
        blind_spot_alerts.append({
            "alert_id": "BSA-UNBACKED-SAFETY-VETOES",
            "severity": "HIGH" if not degraded_clean_ci else "MEDIUM",
            "category": "COUPLING_SAFETY",
            "title": f"{len(unbacked_safety_vetoes)} safety-veto coupling(s) lack live book telemetry backing",
            "detail": f"Unbacked veto couplings: {', '.join(sorted(unbacked_safety_vetoes))}.",
        })
    iso_py = int(conn.get("isolated_python_modules", 0))
    if iso_py > 0:
        blind_spot_alerts.append({
            "alert_id": "BSA-ISOLATED-MODULES",
            "severity": "INFO",
            "category": "GRAPH_CONNECTIVITY",
            "title": f"{iso_py} Python modules have zero internal AST import edges",
            "detail": "Standalone CLI scripts, research studies, or unlinked engines outside the shared import spine.",
        })
    unwired_desks = [d["desk_id"] for d in desks_matrix if d["readiness_tier"] not in ("LIVE_WIRED", "PARTIAL_LIVE_WIRED")]
    if unwired_desks:
        blind_spot_alerts.append({
            "alert_id": "BSA-DESKS-WITHOUT-LIVE-BOOKS",
            "severity": "MEDIUM" if not degraded_clean_ci else "INFO",
            "category": "DESK_WIRING",
            "title": f"{len(unwired_desks)}/{len(MASTER_TEN_DESKS)} Master Desks lack LIVE_FRESH paper book telemetry",
            "detail": f"Desks needing live paper book ticks: {', '.join(unwired_desks)}.",
        })

    # 6. Prioritized Integration Health Queue (worst health & highest priority first)
    _sev_order = {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2, "LOW": 3, "OK": 4}
    raw_health_items: List[Dict[str, Any]] = []

    for d in desks_matrix:
        tier = d["readiness_tier"]
        if tier == "DEGRADED_DATA_ALERT":
            sev, action = "CRITICAL", f"Repair corrupt telemetry on {d['display_name']} paper books before relying on metrics."
        elif tier == "MISSING" or tier == "PARTIAL_CODE_BUILD":
            sev, action = "HIGH", f"Restore missing anchor modules for {d['display_name']}: {', '.join(d['missing_anchor_modules'])}."
        elif tier == "STALE_TELEMETRY":
            sev, action = "HIGH", f"Refresh stale paper runner ticks for {d['display_name']}."
        elif tier == "CODE_READY_NEEDS_TELEMETRY":
            sev, action = "MEDIUM", f"Start paper/shadow telemetry ticks feeding {d['display_name']}."
        elif tier == "PARTIAL_LIVE_WIRED":
            sev, action = "LOW", f"Wire remaining mapped paper books for {d['display_name']}."
        else:
            sev, action = "OK", f"{d['display_name']} is fully code-present and live-telemetry wired."
        raw_health_items.append({
            "item_id": f"DESK:{d['desk_id']}",
            "component_type": "MASTER_DESK",
            "component_name": d["display_name"],
            "severity": sev,
            "health_score_pct": d["readiness_score_pct"],
            "status": tier,
            "recommended_action": action,
        })

    for b in bots_matrix:
        bt = b["readiness_tier"]
        if bt == "DEGRADED_DATA_ALERT":
            sev, score, action = "CRITICAL", "0.00", f"Repair corrupt telemetry JSON for bot {b['bot_id']}."
        elif bt == "MISSING":
            sev, score, action = "HIGH", "0.00", f"Verify standalone bot directory & runner {b['expected_runner']}."
        elif bt == "STALE_TELEMETRY":
            sev, score, action = "HIGH", "50.00", f"Restart dry-run shadow soak for {b['bot_id']} ({b['host_region']})."
        elif bt == "DISARMED_CODE_READY_NO_TELEMETRY":
            sev, score, action = "MEDIUM", "55.00", f"Provision shadow telemetry runner for disarmed {b['bot_id']} ({b['host_region']})."
        else:
            sev, score, action = "OK", "100.00", f"Bot {b['bot_id']} shadow telemetry is fresh and disarmed-safe."
        raw_health_items.append({
            "item_id": f"BOT:{b['bot_id']}",
            "component_type": "STANDALONE_BOT",
            "component_name": b["bot_id"],
            "severity": sev,
            "health_score_pct": score,
            "status": bt,
            "recommended_action": action,
        })

    raw_health_items.sort(
        key=lambda item: (
            _sev_order.get(item["severity"], 9),
            Decimal(item["health_score_pct"]),
            item["item_id"],
        )
    )
    prioritized_integration_health: List[Dict[str, Any]] = [
        {"priority_rank": idx + 1, **item} for idx, item in enumerate(raw_health_items)
    ]

    matrix_no_hash: Dict[str, Any] = _w29d_sanitize_obj({
        "schema": ORCHESTRATOR_MATRIX_SCHEMA,
        "engine_id": ENGINE_ID,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
        "read_only": True,
        "viewer_safe": True,
        "order_submission_enabled": False,
        "source_estate_schema": str(snapshot.get("schema", "")),
        "source_estate_integrity_sha256": str(snapshot.get("integrity_sha256") or snapshot.get("snapshot_sha256") or ""),
        "as_of_utc": str(snapshot.get("generated_at_utc") or paper_books_raw.get("as_of_utc") or ""),
        "system_readiness_status": readiness_status,
        "coverage_summary": {
            "total_modules_cataloged": int(catalog.get("total_modules", len(modules_list))),
            "apex_python_modules": int(catalog.get("apex_python_modules", 0)),
            "standalone_bot_files": int(catalog.get("standalone_bot_files", 0)),
            "rust_speed_stack_files": int(catalog.get("rust_speed_stack_files", 0)),
            "lane_b_readonly_modules": int(lane_b_ro.get("total_lane_b_modules", 0)),
            "decimal_enabled_modules": int(flags.get("uses_decimal", 0)),
            "cross_domain_connectivity_index": str(conn.get("cross_domain_connectivity_index", "0.0000")),
            "paper_books_expected": expected_books,
            "paper_books_discovered": len(books_list),
            "paper_books_fresh": health_counts["LIVE_FRESH"],
            "paper_books_stale": health_counts["STALE"],
            "paper_books_empty_or_offline": health_counts["EMPTY_OR_OFFLINE"],
            "paper_books_corrupt": health_counts["DATA_CORRUPT"],
            "paper_books_discovery_pct": _w29d_dec_str(books_discovered_pct),
            "paper_books_live_fresh_pct": _w29d_dec_str(books_fresh_pct),
            "total_paper_equity_usd": _w29d_dec_str(total_equity),
            "total_paper_pnl_usd": _w29d_dec_str(total_pnl),
            "total_paper_open_positions": total_open_positions,
            "degraded_clean_ci": degraded_clean_ci,
            "desks_total": len(MASTER_TEN_DESKS),
            "desks_code_present": desks_code_present,
            "desks_live_wired": desks_live_wired,
            "desks_code_coverage_pct": _w29d_dec_str(desks_code_pct),
            "desks_live_wiring_pct": _w29d_dec_str(desks_live_pct),
            "bots_total": len(STANDALONE_ELEVEN_BOTS),
            "bots_code_present": bots_code_present,
            "bots_telemetry_fresh": bots_telemetry_fresh,
            "bots_code_coverage_pct": _w29d_dec_str(bots_code_pct),
            "bots_live_wiring_pct": _w29d_dec_str(bots_live_pct),
            "couplings_total": len(MASTER_FIFTEEN_COUPLINGS),
            "couplings_code_wired": couplings_code_wired,
            "couplings_live_backed": couplings_live_backed,
            "couplings_code_coverage_pct": _w29d_dec_str(couplings_code_pct),
            "couplings_live_backing_pct": _w29d_dec_str(couplings_live_pct),
            "code_architecture_coverage_pct": _w29d_dec_str(code_arch_coverage_pct),
            "live_wiring_coverage_pct": _w29d_dec_str(live_wiring_coverage_pct),
            "overall_neural_readiness_pct": _w29d_dec_str(overall_neural_readiness_pct),
        },
        "estate_domain_counts": domain_counts,
        "paper_books_health": {
            "degraded_clean_ci": degraded_clean_ci,
            "global_halt_present": global_halt_present,
            "health_counts": health_counts,
            "totals": {
                "equity_usd": _w29d_dec_str(total_equity),
                "pnl_usd": _w29d_dec_str(total_pnl),
                "open_positions": total_open_positions,
            },
            "books": [
                {
                    "book_name": b.get("book_name"),
                    "is_canonical_22": bool(b.get("is_canonical_22", False)),
                    "equity_usd": b.get("equity_usd"),
                    "pnl_usd": b.get("pnl_usd"),
                    "return_pct": b.get("return_pct"),
                    "open_positions": int(b.get("open_positions", 0)),
                    "last_updated_utc": b.get("last_updated_utc"),
                    "age_minutes": b.get("age_minutes"),
                    "health_status": b.get("health_status"),
                    "halted": bool(b.get("halted", False)),
                }
                for b in books_list
                if isinstance(b, Mapping)
            ],
        },
        "ten_desks_matrix": desks_matrix,
        "eleven_bots_matrix": bots_matrix,
        "fifteen_couplings_matrix": couplings_matrix,
        "blind_spot_alerts": blind_spot_alerts,
        "prioritized_integration_health": prioritized_integration_health,
    })

    _w29d_assert_viewer_safe(matrix_no_hash)
    digest = hashlib.sha256(dumps_strict_json(matrix_no_hash).encode("utf-8")).hexdigest()
    matrix_no_hash["matrix_sha256"] = digest
    _ = dumps_strict_json(matrix_no_hash)
    return matrix_no_hash


__all__ = [
    "ADVISORY_ONLY",
    "CANONICAL_CRISIS_IDS",
    "CANDIDATE_STATUS",
    "CONVEX_CRISIS_OFFSET_IDS",
    "CROWDED_RISK_CLUSTER_IDS",
    "CrossDeskCouplingSpec",
    "CrisisScenarioSpec",
    "DAYS_PER_YEAR",
    "DEFAULT_AUM_TIERS_USD",
    "DEFAULT_COST_MULTIPLIERS",
    "DEFAULT_STARTING_CAPITAL_USD",
    "ENGINE_ID",
    "ENGINE_VERSION",
    "EXECUTION_MODE",
    "FEE_SCHEDULE_VERIFIED",
    "FIRM_REGISTRY_TRIALS",
    "FIRM_SR_SD",
    "FOUNDER_TARGET_ANNUAL_CAGR",
    "FOUNDER_TARGET_DAILY_GEO",
    "IMPACT_Y_PERM",
    "IMPACT_Y_TEMP",
    "IMPACT_Y_TOTAL",
    "LIVE_ORDER_CAPABLE",
    "MARGIN_OFFSET_PROOF_SCHEMA",
    "MASTER_FIFTEEN_COUPLINGS",
    "MASTER_TEN_DESKS",
    "MAX_CONSTITUTIONAL_MARGIN_UTIL",
    "MAX_CONSTITUTIONAL_PILLAR_CAP",
    "MAX_CONSTITUTIONAL_VENUE_CAP",
    "MasterDeskSpec",
    "ORCHESTRATOR_MATRIX_SCHEMA",
    "PAPER_SHADOW_ONLY",
    "PILLAR_BY_ID",
    "PILLAR_CATALOG",
    "PILLAR_IDS",
    "PILLAR_INDEX",
    "PROVENANCE_TIER",
    "PUT_EXERCISE_CRASH_THRESHOLD",
    "PUT_TENOR_DAYS",
    "PillarSpec",
    "REGIME_CALM_CARRY",
    "REGIME_CRISIS_CONTAGION",
    "REGIME_FAIL_CLOSED_HALT",
    "REGIME_HIGH_VOL_STRESS",
    "REGIME_TRENDING_MOMENTUM",
    "SEVEN_CRISIS_SCENARIOS",
    "STANDALONE_ELEVEN_BOTS",
    "StandaloneBotOrchestratorSpec",
    "TotalSystemContextBar",
    "VOL_PROFILES",
    "VOL_PROFILE_IDS",
    "VolProfileSpec",
    "allocate_total_system_causal",
    "audit_svi_tail_hedge_convexity",
    "build_12_pillar_correlation_matrix",
    "build_total_system_orchestrator_matrix",
    "build_total_system_summary",
    "build_verified_venue_margin_offset_proof",
    "cholesky_decompose",
    "compute_causal_covariance",
    "compute_cscv_pbo",
    "compute_daily_compounding_gap_analysis",
    "compute_institutional_metrics",
    "compute_margin_offset_proof_digest",
    "compute_meucci_enb",
    "compute_total_system_capacity_curve",
    "dumps_strict_json",
    "find_verified_cost_breakeven_mult",
    "generate_total_system_panel",
    "guard_paper_shadow_only",
    "jacobi_eigendecomposition",
    "run_purged_walk_forward_oos",
    "run_seven_crisis_stress_suite",
    "run_total_system_lookahead_proof",
    "simulate_total_apex_system",
    "to_json_safe",
    "verify_correlation_matrix_spd",
    "verify_orchestrator_matrix_integrity",
]
