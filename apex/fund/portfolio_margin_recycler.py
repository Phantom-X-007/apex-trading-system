"""APEX Wave 13 Engine #1 — Unified Yield-Bearing Collateral & Portfolio-Margin
Capital Recycler + Dynamic Regime-Vol Kelly Ratchet.

================================================================================
FORMAL MATHEMATICAL SPECIFICATION (docs/GROUND_TRUTH.md §0, §1, §2, §4, §5, §6)
================================================================================

1. Constitutional Safety Posture & Scope
   - `EXECUTION_MODE        = "PAPER_SHADOW_ONLY"`
   - `LIVE_ORDER_CAPABLE    = False`
   - `CANDIDATE_STATUS      = "UNREGISTERED_RESEARCH_CANDIDATE"`
   - `ADVISORY_ONLY         = True`
   - `FEE_SCHEDULE_VERIFIED = False`  (base-tier venue fees unverified per GROUND_TRUTH §1.1)
   - Passing `live=True` to ANY public entrypoint raises `PermissionError` immediately.
   - Pure Python standard library ONLY (`dataclasses`, `decimal`, `hashlib`,
     `itertools`, `json`, `math`, `random`, `statistics`, `typing`). Zero network
     calls, zero filesystem I/O, zero wall-clock reads, zero signing/key material,
     strict RFC-8259 JSON serialization (`allow_nan=False`).

2. Units, Sign Conventions & Open-Labelled Causal Bar Availability
   - Monetary balances & P&L: exact USD via `decimal.Decimal` quantized with
     `ROUND_HALF_UP` to the cent (`$0.01`) so equity conservation holds to `$0.00`.
   - Annualized rates & volatilities: decimal fractions (`0.045` = 4.5% APY,
     `0.50` = 50% annualized vol); crypto annualization factor = `365` days/yr.
   - Basis points: `1 bp = 1e-4`.
   - Funding sign (GROUND_TRUTH §1.1): positive funding rate means a LONG pays
     `rate * notional` and a SHORT receives. For `WSTETH_HEDGED` (spot wstETH
     hedged 1:1 with a short perp), net APY is modeled honestly as
     `staking_apy - hedge_funding_apy` (where `hedge_funding_apy` represents net
     perp hedge financing cost; negative carry is never floored to zero).
   - Drawdown sign convention: `current_drawdown_pct <= 0.0` (e.g., `0.0` at peak,
     `-0.12` = 12% drawdown below running peak equity).
   - Timestamps: naive UTC epoch milliseconds (`int`). Every bar labelled by its
     open timestamp `bar_ts_ms` with duration `bar_duration_ms` closes and becomes
     available ONLY at:
         bar_available_ts_ms = bar_ts_ms + bar_duration_ms
     Observable arrival time is `max(bar_available_ts_ms, arrival_ts_ms)`.
     A bar is strictly rejected (`UNKNOWN_TIMESTAMP` fail-closed halt) if:
       (a) `bar_ts_ms <= prev_bar_ts_ms` (non-monotonic clock),
       (b) `max(bar_available_ts_ms, arrival_ts_ms) > decision_ts_ms` (future bar),
       (c) `decision_ts_ms - bar_available_ts_ms > max_staleness_ms` (stale data,
           default 48h per GROUND_TRUTH §2 & §4).
   - Bar-t causal timing: decisions taken at the close of bar `t` use ONLY data
     `<= t` and govern positions held across bar `t + 1`.

3. Layer 1 — Yield-Bearing Base Collateral Pool
   Over the unified margin pool equity `E_t` (USD, `Decimal`), allocate weights
   `w_i >= 0`, `sum_i w_i = 1`, across four institutional collateral instruments:
     - `USDC_CASH`           : Tier 1, base APY = 0.0%,   haircut h = 0.00, cap <= 100%, depeg stop 0.970
     - `TBILL_TOKENIZED`     : Tier 1, base APY ~ 4.5%,   haircut h = 0.02, cap <=  65%, depeg stop 0.985
     - `SUSDE_DELTA_NEUTRAL` : Tier 2, variable APY,      haircut h = 0.10, cap <=  25%, depeg stop 0.985
     - `WSTETH_HEDGED`       : Tier 2, staking - funding, haircut h = 0.12, cap <=  20%, depeg stop 0.970
   Fail-closed depeg guard:
     - If any non-USDC asset's peg `p_i < depeg_stop_i`, emergency-rotate that
       asset immediately to `0%` weight into `USDC_CASH`, book the mark-to-market
       depeg loss plus emergency exit slippage (`depeg_exit_slippage_bp`), and
       emit `DEPEG_GUARD_TRIGGERED`.
     - If any input price is missing, NaN, Inf, or `<= 0`, raise `ValueError`
       immediately (never synthesize a healthy default peg of `1.0`).
   Haircut-adjusted effective margin (conservative, never inflated above par):
         M_eff = sum_i V_i * (1 - h_i) * min(1, p_i)
   Daily accrued collateral yield (`Decimal`, `ROUND_HALF_UP`):
         Y_daily = sum_i V_i * (net_apy_i / 365)

4. Layer 2 — Portfolio-Margin Delta-Neutral Netting
   For legs `{k}` with gross notional `|L_k|`, standalone initial margin rate
   `r_IM,k`, and maintenance margin rate `r_MM,k`:
     - Delta-neutral paired legs (`SPOT_PERP_CARRY`, `CROSS_VENUE_FUNDING_ARB`,
       `LST_BASIS_HEDGE`) receive portfolio-margin offset factor
       `f_k in [0.15, 0.35]`, with a HARD FAIL-CLOSED FLOOR `f_k >= 0.15`
       (bounding capital efficiency strictly below `1 / 0.15 = 6.67x` — infinite
       leverage is structurally impossible).
     - Directional / unhedged legs carry `f_k = 1.00`.
     - Standalone vs. netted margin:
           IM_gross = sum_k |L_k| * r_IM,k
           IM_net   = sum_k |L_k| * r_IM,k * f_k
           MM_net   = sum_k |L_k| * r_MM,k * f_k
           Freed    = IM_gross - IM_net >= 0
     - Mandatory solvency & concentration invariants (fail-closed):
       (1) Maintenance margin liquidation cushion >= 30% at all times:
               buffer = (M_eff - MM_net) / M_eff >= 0.30   <=>   MM_net <= 0.70 * M_eff
           and `IM_net <= M_eff`.
       (2) Per-venue concentration cap <= 35% of gross exposure on any single venue.

5. Layer 3 — Dynamic Regime-Vol Kelly Ratchet & Geometric Compounding Bounds
   Under continuous-time geometric Brownian motion with collateral base yield
   `r_coll`, net alpha Sharpe `SR`, and annualized portfolio volatility `sigma`:
     - Exact continuous geometric CAGR with variance drag:
           CAGR_geom(sigma) = exp(r_coll + SR * sigma - 0.5 * sigma^2) - 1
       and pure-alpha geometric growth:
           g_alpha(sigma)   = exp(SR * sigma - 0.5 * sigma^2) - 1
     - Maximizing log-growth yields Full-Kelly volatility `sigma*_Kelly = SR`.
     - Half-Kelly survival bound (`sigma_Half = 0.5 * SR`):
       The exact probability of ever experiencing a fractional drawdown `D in (0, 1)`
       from peak equity is:
           P(DD >= D) = (1 - D)^(2 * SR / sigma - 1)
       At Full Kelly (`sigma = SR`): `P(DD >= D) = 1 - D` (50% chance of -50% DD).
       At Half Kelly (`sigma = 0.5 * SR`): `P(DD >= D) = (1 - D)^3` (12.5% chance
       of -50% DD while retaining 75% of maximal log-growth).
       At Quarter Kelly (`sigma = 0.25 * SR`): `P(DD >= D) = (1 - D)^7` (< 0.8%
       chance of -50% DD).
   Causal regime-vol ratchet (`DYNAMIC_RATCHET` profile, strictly <= t inputs):
     - Hard drawdown circuit breaker: `dd <= -0.20` -> `sigma_tgt = 0.05` (5% vol),
       `max_gross = 0.75x`, `risk_halt = True` (`RISK_HALT`).
     - Immediate stress clamp: if `hawkes >= 0.65` OR `vpin >= 0.70` OR
       `regime == "VOL_SHOCK_CASCADE"` OR `dd < -0.12` -> clamp immediately to
       `sigma_tgt in [0.10, 0.12]` and `max_gross <= 1.50x`.
     - Clean regime expansion: ONLY when `regime in {"CALM_CARRY", "TRENDING_BREAKOUT"}`
       AND `hawkes < 0.30` AND `vpin < 0.45` AND `dd > -0.05` -> scale smoothly
       into `sigma_tgt in [0.48, 0.52]`.
     - Transitional / choppy states interpolate smoothly in `[0.16, 0.36]`.

6. Execution Realism, Cost/Capacity Stress & Statistical Verification
   - No mid fills: every turnover unit pays `half_spread_bp + venue_fee_bp + slippage_bp`
     multiplied by `cost_mult in {1.0, 1.5, 2.0, 3.0}` plus borrow spread on
     recycled excess gross leverage `> 1.0x` and depeg exit slippage when triggered.
   - Almgren-Chriss square-root AUM capacity scaling (`$100k -> $250M`):
         impact_bp(AUM) = 10000 * (Y_temp + Y_perm) * sigma_daily * sqrt(Q / ADV) + half_spread_bp
   - Purged Walk-Forward OOS (chronological splits with purge + embargo gaps),
     Bailey & Lopez de Prado PSR/DSR (`N = 320`, `FIRM_SR_SD = 0.91`), CSCV PBO,
     all 7 historical crypto crisis replays (`2020-03`, `2021-05`, `2022-05`,
     `2022-11`, `2023-03`, `2024-08`, `2025-10`), and automated bit-for-bit
     lookahead shuffling proof.
================================================================================
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation, ROUND_DOWN, ROUND_HALF_EVEN, ROUND_HALF_UP
import hashlib
import itertools
import json
import math
import random
import statistics
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union
from apex.trials import REGISTRY_TRIALS

# ---------------------------------------------------------------------------
# Constitutional Safety Constants
# ---------------------------------------------------------------------------
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
CANDIDATE_STATUS: str = "UNREGISTERED_RESEARCH_CANDIDATE"
ADVISORY_ONLY: bool = True
FEE_SCHEDULE_VERIFIED: bool = False

SCHEMA_VERSION: str = "apex.wave13.portfolio_margin_recycler.v1"
DAYS_PER_YEAR: int = 365
MS_PER_HOUR: int = 3_600_000
MS_PER_DAY: int = 86_400_000
DEFAULT_MAX_STALENESS_MS: int = 48 * MS_PER_HOUR

FIRM_REGISTRY_TRIALS: int = REGISTRY_TRIALS  # read-only mirror of apex/trials.py
FIRM_SR_SD: float = 0.91         # docs/GROUND_TRUTH.md §5
EULER_GAMMA: float = 0.5772156649015329
_STD_NORM = statistics.NormalDist(0.0, 1.0)
_EPS: float = 1e-15

_DEC_ZERO = Decimal("0")
_DEC_ONE = Decimal("1")
_DEC_CENT = Decimal("0.01")
_DEC_Q4 = Decimal("0.0001")
_DEC_Q6 = Decimal("0.000001")
_DEC_DAYS_PER_YEAR = Decimal(str(DAYS_PER_YEAR))

# ---------------------------------------------------------------------------
# Layer 1: Collateral Pool Constants
# ---------------------------------------------------------------------------
ASSET_USDC_CASH: str = "USDC_CASH"
ASSET_TBILL_TOKENIZED: str = "TBILL_TOKENIZED"
ASSET_SUSDE_DELTA_NEUTRAL: str = "SUSDE_DELTA_NEUTRAL"
ASSET_WSTETH_HEDGED: str = "WSTETH_HEDGED"

SUPPORTED_COLLATERAL_ASSETS: Tuple[str, ...] = (
    ASSET_USDC_CASH,
    ASSET_TBILL_TOKENIZED,
    ASSET_SUSDE_DELTA_NEUTRAL,
    ASSET_WSTETH_HEDGED,
)

COLLATERAL_CANONICAL_SPECS: Mapping[str, Mapping[str, Any]] = {
    ASSET_USDC_CASH: {
        "tier": 1,
        "haircut": 0.00,
        "default_gross_apy": 0.000,
        "default_hedge_funding_apy": 0.000,
        "hard_max_weight": 1.00,
        "depeg_stop": 0.970,
    },
    ASSET_TBILL_TOKENIZED: {
        "tier": 1,
        "haircut": 0.02,
        "default_gross_apy": 0.045,
        "default_hedge_funding_apy": 0.000,
        "hard_max_weight": 0.65,
        "depeg_stop": 0.985,
    },
    ASSET_SUSDE_DELTA_NEUTRAL: {
        "tier": 2,
        "haircut": 0.10,
        "default_gross_apy": 0.110,
        "default_hedge_funding_apy": 0.000,
        "hard_max_weight": 0.25,
        "depeg_stop": 0.985,
    },
    ASSET_WSTETH_HEDGED: {
        "tier": 2,
        "haircut": 0.12,
        "default_gross_apy": 0.034,
        "default_hedge_funding_apy": 0.012,
        "hard_max_weight": 0.20,
        "depeg_stop": 0.970,
    },
}

SUSDE_HARD_CAP: float = 0.25
SUSDE_DEPEG_STOP: float = 0.985
WSTETH_HARD_CAP: float = 0.20

# ---------------------------------------------------------------------------
# Layer 2: Portfolio-Margin Netting Constants
# ---------------------------------------------------------------------------
MIN_NET_MARGIN_FACTOR: float = 0.15
MAX_NET_MARGIN_FACTOR: float = 0.35
DEFAULT_NET_MARGIN_FACTOR: float = 0.22
MIN_MAINT_MARGIN_BUFFER: float = 0.30
MAX_SINGLE_VENUE_CONCENTRATION: float = 0.35

DELTA_NEUTRAL_PAIR_TYPES: frozenset[str] = frozenset(
    {
        "SPOT_PERP_CARRY",
        "CROSS_VENUE_FUNDING_ARB",
        "LST_BASIS_HEDGE",
    }
)
# Only same-venue unified-margin opposing pairs can legally receive portfolio-margin relief.
# CROSS_VENUE_FUNDING_ARB spans separate exchanges -> zero cross-venue margin netting (1.0x IM/MM).
ELIGIBLE_SAME_VENUE_NETTING_PAIR_TYPES: frozenset[str] = frozenset(
    {
        "SPOT_PERP_CARRY",
        "LST_BASIS_HEDGE",
    }
)

# ---------------------------------------------------------------------------
# Layer 3: Dynamic Regime-Vol Kelly Ratchet Constants
# ---------------------------------------------------------------------------
REGIME_CALM_CARRY: str = "CALM_CARRY"
REGIME_TRENDING_BREAKOUT: str = "TRENDING_BREAKOUT"
REGIME_CHOPPY_MEAN_REVERT: str = "CHOPPY_MEAN_REVERT"
REGIME_VOL_SHOCK_CASCADE: str = "VOL_SHOCK_CASCADE"

SUPPORTED_REGIMES: Tuple[str, ...] = (
    REGIME_CALM_CARRY,
    REGIME_TRENDING_BREAKOUT,
    REGIME_CHOPPY_MEAN_REVERT,
    REGIME_VOL_SHOCK_CASCADE,
)

PROFILE_LP_10V: str = "LP_10V"
PROFILE_BALANCED_20V: str = "BALANCED_20V"
PROFILE_PROP_35V: str = "PROP_35V"
PROFILE_MAX_PROP_50V: str = "MAX_PROP_50V"
PROFILE_DYNAMIC_RATCHET: str = "DYNAMIC_RATCHET"

SUPPORTED_PROFILES: Tuple[str, ...] = (
    PROFILE_LP_10V,
    PROFILE_BALANCED_20V,
    PROFILE_PROP_35V,
    PROFILE_MAX_PROP_50V,
    PROFILE_DYNAMIC_RATCHET,
)

STATIC_PROFILE_SPECS: Mapping[str, Tuple[float, float]] = {
    # (target_vol_ann, max_gross_leverage)
    PROFILE_LP_10V: (0.10, 1.50),
    PROFILE_BALANCED_20V: (0.20, 2.50),
    PROFILE_PROP_35V: (0.35, 4.00),
    PROFILE_MAX_PROP_50V: (0.50, 5.50),
}

CLEAN_HAWKES_MAX: float = 0.30
CLEAN_VPIN_MAX: float = 0.45
CLEAN_DD_MIN: float = -0.05

STRESS_HAWKES_MIN: float = 0.65
STRESS_VPIN_MIN: float = 0.70
STRESS_DD_MAX: float = -0.12
HARD_CIRCUIT_BREAKER_DD: float = -0.20

RATCHET_CLEAN_VOL_MIN: float = 0.48
RATCHET_CLEAN_VOL_MAX: float = 0.52
RATCHET_STRESS_VOL_MIN: float = 0.10
RATCHET_STRESS_VOL_MAX: float = 0.12
RATCHET_STRESS_MAX_GROSS: float = 1.50
RATCHET_HALT_VOL: float = 0.05
RATCHET_HALT_MAX_GROSS: float = 0.75
MIN_REALIZED_VOL_FLOOR: float = 0.04

# ---------------------------------------------------------------------------
# Cost, Capacity & Crisis Constants
# ---------------------------------------------------------------------------
DEFAULT_STARTING_CAPITAL_USD: float = 200_000.0
DEFAULT_HALF_SPREAD_BP: float = 1.5
DEFAULT_VENUE_FEE_BP: float = 3.5    # blended maker/taker (unverified base tier)
DEFAULT_BASE_SLIPPAGE_BP: float = 2.0
DEFAULT_DEPEG_EXIT_SLIPPAGE_BP: float = 35.0

DEFAULT_COST_MULTIPLIERS: Tuple[float, ...] = (1.0, 1.5, 2.0, 3.0)
DEFAULT_AUM_TIERS_USD: Tuple[float, ...] = (
    100_000.0,
    200_000.0,
    1_000_000.0,
    10_000_000.0,
    50_000_000.0,
    250_000_000.0,
)
DEFAULT_EFFECTIVE_ADV_USD: float = 600_000_000.0
DEFAULT_ASSET_DAILY_VOL: float = 0.042
DEFAULT_IMPACT_Y_TEMP: float = 0.50
DEFAULT_IMPACT_Y_PERM: float = 0.20
MAX_CAPACITY_AUM_USD: float = 1_000_000_000_000.0


# ---------------------------------------------------------------------------
# Strict Validation, Fail-Closed Guards, Decimal & RFC-8259 JSON Helpers
# ---------------------------------------------------------------------------
def _assert_paper_shadow_only(live: bool = False) -> None:
    """Fail closed immediately if `live=True` is passed anywhere."""
    if not isinstance(live, bool):
        raise ValueError(f"live must be a bool, got {type(live).__name__}: {live!r}")
    if live:
        raise PermissionError(
            "PAPER_SHADOW_ONLY violation: live_order_capable=False; "
            "live=True execution is strictly forbidden in portfolio_margin_recycler."
        )


def _ensure_finite_float(value: Any, name: str) -> float:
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
        raise ValueError(f"{name} must lie in [0.0, 1.0], got {out!r}")
    return out


def _ensure_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an int, got {value!r}")
    return value


def _to_decimal(value: Union[float, int, Decimal, str], name: str) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{name} must be a finite decimal number, got {value!r}")
    if isinstance(value, Decimal):
        dec = value
    elif isinstance(value, int):
        dec = Decimal(value)
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{name} must be finite (no NaN/Inf), got {value!r}")
        dec = Decimal(str(value))
    elif isinstance(value, str):
        try:
            dec = Decimal(value.strip())
        except InvalidOperation as exc:
            raise ValueError(f"{name} is not a valid decimal: {value!r}") from exc
    else:
        raise ValueError(f"{name} has unsupported numeric type {type(value).__name__}")
    if not dec.is_finite():
        raise ValueError(f"{name} must be finite (no NaN/Inf), got {value!r}")
    return dec


def _q_usd(value: Decimal) -> Decimal:
    out = value.quantize(_DEC_CENT, rounding=ROUND_HALF_UP)
    return _DEC_ZERO.quantize(_DEC_CENT) if out == _DEC_ZERO else out


def _q6(value: Decimal) -> Decimal:
    out = value.quantize(_DEC_Q6, rounding=ROUND_HALF_UP)
    return _DEC_ZERO.quantize(_DEC_Q6) if out == _DEC_ZERO else out


def _clean_float(value: float, digits: Optional[int] = 6) -> float:
    v = _ensure_finite_float(value, "value")
    if digits is not None:
        v = round(v, digits)
    return 0.0 if abs(v) < 1e-15 else v


def to_json_safe(obj: Any) -> Any:
    """Recursively convert values to strict RFC-8259 JSON primitives (rejects NaN/Inf)."""
    if obj is None or isinstance(obj, (bool, str, int)):
        return obj
    if isinstance(obj, Decimal):
        if not obj.is_finite():
            raise ValueError(f"Non-finite Decimal encountered during JSON sanitization: {obj!r}")
        f = float(obj)
        return 0.0 if abs(f) < 1e-15 else f
    if isinstance(obj, float):
        if not math.isfinite(obj):
            raise ValueError(f"Non-finite float encountered during JSON sanitization: {obj!r}")
        return 0.0 if abs(obj) < 1e-15 else obj
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        return to_json_safe(obj.to_dict())
    if isinstance(obj, Mapping):
        return {str(k): to_json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [to_json_safe(v) for v in obj]
    raise TypeError(f"Unsupported type for strict JSON output: {type(obj).__name__}")


def dumps_strict_json(obj: Any, *, indent: Optional[int] = None) -> str:
    clean = to_json_safe(obj)
    if indent is None:
        return json.dumps(clean, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return json.dumps(clean, sort_keys=True, indent=indent, allow_nan=False)


# ---------------------------------------------------------------------------
# Layer 1 — Yield-Bearing Base Collateral Pool
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class CollateralAllocation:
    """Target allocation specification for a single yield-bearing collateral asset."""

    asset_id: str
    target_weight: float
    peg_price: float = 1.0
    gross_apy: Optional[float] = None
    hedge_funding_apy: Optional[float] = None
    haircut: Optional[float] = None
    depeg_stop: Optional[float] = None
    max_weight_cap: Optional[float] = None
    price_ts_ms: Optional[int] = None

    def __post_init__(self) -> None:
        if not isinstance(self.asset_id, str) or self.asset_id not in COLLATERAL_CANONICAL_SPECS:
            raise ValueError(
                f"Unsupported collateral asset_id {self.asset_id!r}; "
                f"expected one of {SUPPORTED_COLLATERAL_ASSETS}"
            )
        spec = COLLATERAL_CANONICAL_SPECS[self.asset_id]

        w = _ensure_unit_interval(self.target_weight, f"{self.asset_id}.target_weight")
        p = _ensure_positive_float(self.peg_price, f"{self.asset_id}.peg_price")

        g_apy = (
            float(spec["default_gross_apy"])
            if self.gross_apy is None
            else _ensure_finite_float(self.gross_apy, f"{self.asset_id}.gross_apy")
        )
        h_fund = (
            float(spec["default_hedge_funding_apy"])
            if self.hedge_funding_apy is None
            else _ensure_finite_float(self.hedge_funding_apy, f"{self.asset_id}.hedge_funding_apy")
        )
        hc = (
            float(spec["haircut"])
            if self.haircut is None
            else _ensure_finite_float(self.haircut, f"{self.asset_id}.haircut")
        )
        if not (0.0 <= hc < 1.0):
            raise ValueError(f"{self.asset_id}.haircut must lie in [0.0, 1.0), got {hc}")
        if self.asset_id != ASSET_USDC_CASH and hc < float(spec["haircut"]) - 1e-12:
            raise ValueError(
                f"{self.asset_id}.haircut ({hc}) cannot be relaxed below canonical minimum {spec['haircut']}"
            )

        d_stop = (
            float(spec["depeg_stop"])
            if self.depeg_stop is None
            else _ensure_positive_float(self.depeg_stop, f"{self.asset_id}.depeg_stop")
        )
        if d_stop >= 1.0:
            raise ValueError(f"{self.asset_id}.depeg_stop must be < 1.0, got {d_stop}")
        if self.asset_id == ASSET_SUSDE_DELTA_NEUTRAL and d_stop < SUSDE_DEPEG_STOP - 1e-12:
            raise ValueError(
                f"SUSDE_DELTA_NEUTRAL depeg_stop ({d_stop}) cannot be relaxed below {SUSDE_DEPEG_STOP}"
            )

        hard_cap = float(spec["hard_max_weight"])
        cap = hard_cap if self.max_weight_cap is None else _ensure_unit_interval(self.max_weight_cap, f"{self.asset_id}.max_weight_cap")
        if cap > hard_cap + 1e-12:
            raise ValueError(
                f"{self.asset_id}.max_weight_cap ({cap}) exceeds hard institutional ceiling {hard_cap}"
            )

        if self.price_ts_ms is not None:
            _ensure_int(self.price_ts_ms, f"{self.asset_id}.price_ts_ms")

        object.__setattr__(self, "target_weight", w)
        object.__setattr__(self, "peg_price", p)
        object.__setattr__(self, "gross_apy", g_apy)
        object.__setattr__(self, "hedge_funding_apy", h_fund)
        object.__setattr__(self, "haircut", hc)
        object.__setattr__(self, "depeg_stop", d_stop)
        object.__setattr__(self, "max_weight_cap", cap)

    @property
    def tier(self) -> int:
        return int(COLLATERAL_CANONICAL_SPECS[self.asset_id]["tier"])

    @property
    def net_apy(self) -> float:
        return float(self.gross_apy - self.hedge_funding_apy)

    def to_dict(self) -> Dict[str, Any]:
        return to_json_safe(
            {
                "asset_id": self.asset_id,
                "tier": self.tier,
                "target_weight": _clean_float(self.target_weight, 6),
                "peg_price": _clean_float(self.peg_price, 6),
                "gross_apy": _clean_float(float(self.gross_apy), 6),
                "hedge_funding_apy": _clean_float(float(self.hedge_funding_apy), 6),
                "net_apy": _clean_float(self.net_apy, 6),
                "haircut": _clean_float(float(self.haircut), 4),
                "depeg_stop": _clean_float(float(self.depeg_stop), 4),
                "max_weight_cap": _clean_float(float(self.max_weight_cap), 4),
                "price_ts_ms": self.price_ts_ms,
            }
        )


DEFAULT_COLLATERAL_ALLOCATIONS: Tuple[CollateralAllocation, ...] = (
    CollateralAllocation(
        asset_id=ASSET_USDC_CASH,
        target_weight=0.25,
        peg_price=1.0000,
        gross_apy=0.000,
        hedge_funding_apy=0.000,
        haircut=0.00,
    ),
    CollateralAllocation(
        asset_id=ASSET_TBILL_TOKENIZED,
        target_weight=0.40,
        peg_price=1.0000,
        gross_apy=0.045,
        hedge_funding_apy=0.000,
        haircut=0.02,
    ),
    CollateralAllocation(
        asset_id=ASSET_SUSDE_DELTA_NEUTRAL,
        target_weight=0.20,
        peg_price=1.0000,
        gross_apy=0.110,
        hedge_funding_apy=0.000,
        haircut=0.10,
        depeg_stop=SUSDE_DEPEG_STOP,
        max_weight_cap=SUSDE_HARD_CAP,
    ),
    CollateralAllocation(
        asset_id=ASSET_WSTETH_HEDGED,
        target_weight=0.15,
        peg_price=1.0000,
        gross_apy=0.034,
        hedge_funding_apy=0.012,
        haircut=0.12,
        max_weight_cap=WSTETH_HARD_CAP,
    ),
)


@dataclass(frozen=True)
class CollateralAssetState:
    """Exact Decimal accounting breakdown for one collateral asset after guards."""

    asset_id: str
    tier: int
    requested_weight: float
    effective_weight: float
    peg_price: float
    depeg_stop: float
    haircut: float
    gross_apy: float
    hedge_funding_apy: float
    net_apy: float
    notional_usd: Decimal
    effective_margin_usd: Decimal
    daily_accrued_yield_usd: Decimal
    rotated_out: bool
    rotation_reason: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return to_json_safe(
            {
                "asset_id": self.asset_id,
                "tier": int(self.tier),
                "requested_weight": _clean_float(self.requested_weight, 6),
                "effective_weight": _clean_float(self.effective_weight, 6),
                "peg_price": _clean_float(self.peg_price, 6),
                "depeg_stop": _clean_float(self.depeg_stop, 4),
                "haircut": _clean_float(self.haircut, 4),
                "gross_apy": _clean_float(self.gross_apy, 6),
                "hedge_funding_apy": _clean_float(self.hedge_funding_apy, 6),
                "net_apy": _clean_float(self.net_apy, 6),
                "notional_usd": float(self.notional_usd),
                "notional_usd_exact": str(self.notional_usd),
                "effective_margin_usd": float(self.effective_margin_usd),
                "effective_margin_usd_exact": str(self.effective_margin_usd),
                "daily_accrued_yield_usd": float(self.daily_accrued_yield_usd),
                "daily_accrued_yield_usd_exact": str(self.daily_accrued_yield_usd),
                "rotated_out": bool(self.rotated_out),
                "rotation_reason": self.rotation_reason,
            }
        )


@dataclass(frozen=True)
class CollateralPoolReport:
    """Layer 1 evaluation output with exact Decimal equity & margin accounting."""

    execution_mode: str
    live_order_capable: bool
    input_pool_equity_usd: Decimal
    realized_depeg_loss_usd: Decimal
    net_pool_equity_usd: Decimal
    effective_margin_usd: Decimal
    daily_accrued_yield_usd: Decimal
    weighted_net_apy: float
    weighted_haircut: float
    tier1_weight: float
    tier2_weight: float
    depeg_guard_triggered: bool
    fail_closed_halt: bool
    alerts: Tuple[str, ...]
    depeg_events: Tuple[Dict[str, Any], ...]
    assets: Tuple[CollateralAssetState, ...]

    @property
    def effective_weights(self) -> Dict[str, float]:
        return {a.asset_id: a.effective_weight for a in self.assets}

    def to_dict(self) -> Dict[str, Any]:
        return to_json_safe(
            {
                "execution_mode": self.execution_mode,
                "live_order_capable": bool(self.live_order_capable),
                "input_pool_equity_usd": float(self.input_pool_equity_usd),
                "input_pool_equity_usd_exact": str(self.input_pool_equity_usd),
                "realized_depeg_loss_usd": float(self.realized_depeg_loss_usd),
                "realized_depeg_loss_usd_exact": str(self.realized_depeg_loss_usd),
                "net_pool_equity_usd": float(self.net_pool_equity_usd),
                "net_pool_equity_usd_exact": str(self.net_pool_equity_usd),
                "effective_margin_usd": float(self.effective_margin_usd),
                "effective_margin_usd_exact": str(self.effective_margin_usd),
                "daily_accrued_yield_usd": float(self.daily_accrued_yield_usd),
                "daily_accrued_yield_usd_exact": str(self.daily_accrued_yield_usd),
                "weighted_net_apy": _clean_float(self.weighted_net_apy, 6),
                "weighted_haircut": _clean_float(self.weighted_haircut, 6),
                "tier1_weight": _clean_float(self.tier1_weight, 6),
                "tier2_weight": _clean_float(self.tier2_weight, 6),
                "depeg_guard_triggered": bool(self.depeg_guard_triggered),
                "fail_closed_halt": bool(self.fail_closed_halt),
                "alerts": list(self.alerts),
                "depeg_events": [dict(e) for e in self.depeg_events],
                "effective_weights": {a.asset_id: _clean_float(a.effective_weight, 6) for a in self.assets},
                "assets": [a.to_dict() for a in self.assets],
            }
        )


def evaluate_collateral_pool(
    pool_equity_usd: Union[float, int, Decimal, str],
    allocations: Optional[Sequence[CollateralAllocation]] = None,
    *,
    peg_overrides: Optional[Mapping[str, float]] = None,
    apy_overrides: Optional[Mapping[str, float]] = None,
    hedge_funding_overrides: Optional[Mapping[str, float]] = None,
    decision_ts_ms: Optional[int] = None,
    max_staleness_ms: int = DEFAULT_MAX_STALENESS_MS,
    depeg_exit_slippage_bp: float = DEFAULT_DEPEG_EXIT_SLIPPAGE_BP,
    live: bool = False,
) -> CollateralPoolReport:
    """Evaluate Layer 1 yield-bearing collateral pool with exact Decimal accounting & depeg guards."""
    _assert_paper_shadow_only(live)

    input_equity_dec = _q_usd(_to_decimal(pool_equity_usd, "pool_equity_usd"))
    if input_equity_dec <= _DEC_ZERO:
        raise ValueError(f"pool_equity_usd must be > 0, got {pool_equity_usd!r}")

    exit_slip_bp = _ensure_non_negative_float(depeg_exit_slippage_bp, "depeg_exit_slippage_bp")
    exit_slip_dec = _to_decimal(exit_slip_bp, "depeg_exit_slippage_bp") / Decimal("10000")
    if decision_ts_ms is not None:
        _ensure_int(decision_ts_ms, "decision_ts_ms")
    max_stale = _ensure_int(max_staleness_ms, "max_staleness_ms")
    if max_stale < 0:
        raise ValueError(f"max_staleness_ms must be >= 0, got {max_stale}")

    raw_allocs = tuple(DEFAULT_COLLATERAL_ALLOCATIONS if allocations is None else allocations)
    if not raw_allocs:
        raise ValueError("allocations must be non-empty")

    seen: set[str] = set()
    weight_sum = 0.0
    for alloc in raw_allocs:
        if not isinstance(alloc, CollateralAllocation):
            raise ValueError(f"Expected CollateralAllocation, got {type(alloc).__name__}")
        if alloc.asset_id in seen:
            raise ValueError(f"Duplicate collateral asset_id {alloc.asset_id!r}")
        seen.add(alloc.asset_id)
        if alloc.target_weight > float(alloc.max_weight_cap) + 1e-12:
            raise ValueError(
                f"Collateral weight for {alloc.asset_id} ({alloc.target_weight}) "
                f"exceeds cap ({alloc.max_weight_cap})"
            )
        weight_sum += alloc.target_weight

    if abs(weight_sum - 1.0) > 1e-6:
        raise ValueError(f"Collateral target weights must sum to 1.0, got {weight_sum:.8f}")

    # Validate overrides fail-closed before any computation
    clean_pegs: Dict[str, float] = {}
    if peg_overrides is not None:
        for k, v in peg_overrides.items():
            if k not in COLLATERAL_CANONICAL_SPECS:
                raise ValueError(f"Unknown asset in peg_overrides: {k!r}")
            clean_pegs[k] = _ensure_positive_float(v, f"peg_overrides[{k!r}]")

    clean_apys: Dict[str, float] = {}
    if apy_overrides is not None:
        for k, v in apy_overrides.items():
            if k not in COLLATERAL_CANONICAL_SPECS:
                raise ValueError(f"Unknown asset in apy_overrides: {k!r}")
            clean_apys[k] = _ensure_finite_float(v, f"apy_overrides[{k!r}]")

    clean_hedge_fund: Dict[str, float] = {}
    if hedge_funding_overrides is not None:
        for k, v in hedge_funding_overrides.items():
            if k not in COLLATERAL_CANONICAL_SPECS:
                raise ValueError(f"Unknown asset in hedge_funding_overrides: {k!r}")
            clean_hedge_fund[k] = _ensure_finite_float(v, f"hedge_funding_overrides[{k!r}]")

    # Ensure USDC_CASH exists as the safe-haven rotation target
    alloc_list = list(raw_allocs)
    if ASSET_USDC_CASH not in seen:
        alloc_list.insert(
            0,
            CollateralAllocation(asset_id=ASSET_USDC_CASH, target_weight=0.0, peg_price=1.0),
        )

    alerts: List[str] = []
    depeg_events: List[Dict[str, Any]] = []
    depeg_triggered = False
    fail_closed_halt = False

    # Step 1: Inspect pegs & timestamps, execute emergency rotation of tainted collateral
    pre_notional_by_asset: Dict[str, Decimal] = {}
    effective_weights: Dict[str, Decimal] = {}
    rotated_info: Dict[str, Tuple[bool, Optional[str]]] = {}
    resolved_params: Dict[str, Tuple[float, float, float, float, float]] = {}

    # Exact cent allocation of initial requested weights (assign residual cent to USDC_CASH)
    assigned_sum = _DEC_ZERO
    for alloc in alloc_list:
        if alloc.asset_id == ASSET_USDC_CASH:
            continue
        amt = _q_usd(input_equity_dec * _to_decimal(alloc.target_weight, "target_weight"))
        pre_notional_by_asset[alloc.asset_id] = amt
        assigned_sum += amt
    pre_notional_by_asset[ASSET_USDC_CASH] = max(_DEC_ZERO, input_equity_dec - assigned_sum)

    total_depeg_loss_dec = _DEC_ZERO
    rotated_proceeds_to_usdc = _DEC_ZERO
    retained_notionals: Dict[str, Decimal] = {}

    for alloc in alloc_list:
        aid = alloc.asset_id
        peg = clean_pegs.get(aid, alloc.peg_price)
        g_apy = clean_apys.get(aid, float(alloc.gross_apy))
        h_fund = clean_hedge_fund.get(aid, float(alloc.hedge_funding_apy))
        hc = float(alloc.haircut)
        d_stop = float(alloc.depeg_stop)
        resolved_params[aid] = (peg, g_apy, h_fund, hc, d_stop)

        # Timestamp freshness check (fail-closed)
        stale_or_future = False
        stale_reason: Optional[str] = None
        if decision_ts_ms is not None and alloc.price_ts_ms is not None:
            if alloc.price_ts_ms > decision_ts_ms:
                stale_or_future = True
                stale_reason = "UNARRIVED_FUTURE_PRICE_TS"
            elif (decision_ts_ms - alloc.price_ts_ms) > max_stale:
                stale_or_future = True
                stale_reason = "STALE_COLLATERAL_PRICE_TS"

        req_amt = pre_notional_by_asset[aid]
        if stale_or_future:
            if "UNKNOWN_TIMESTAMP" not in alerts:
                alerts.append("UNKNOWN_TIMESTAMP")
            if stale_reason and stale_reason not in alerts:
                alerts.append(stale_reason)
            fail_closed_halt = True
            if aid != ASSET_USDC_CASH and req_amt > _DEC_ZERO:
                rotated_info[aid] = (True, stale_reason)
                exit_loss = _q_usd(req_amt * exit_slip_dec)
                proceeds = max(_DEC_ZERO, req_amt - exit_loss)
                total_depeg_loss_dec += req_amt - proceeds
                rotated_proceeds_to_usdc += proceeds
                retained_notionals[aid] = _DEC_ZERO
            else:
                rotated_info[aid] = (False, stale_reason)
                retained_notionals[aid] = req_amt
            continue

        # Depeg check
        if peg < d_stop:
            depeg_triggered = True
            if "DEPEG_GUARD_TRIGGERED" not in alerts:
                alerts.append("DEPEG_GUARD_TRIGGERED")
            if aid != ASSET_USDC_CASH:
                rotated_info[aid] = (True, "DEPEG_GUARD_TRIGGERED")
                if req_amt > _DEC_ZERO:
                    peg_dec = _to_decimal(peg, "peg")
                    # Realize mark-to-market depeg + emergency exit slippage into USDC
                    gross_exit_val = req_amt * peg_dec
                    net_proceeds = _q_usd(max(_DEC_ZERO, gross_exit_val * (_DEC_ONE - exit_slip_dec)))
                    realized_loss = max(_DEC_ZERO, req_amt - net_proceeds)
                    total_depeg_loss_dec += realized_loss
                    rotated_proceeds_to_usdc += net_proceeds
                    depeg_events.append(
                        {
                            "asset_id": aid,
                            "peg_price": _clean_float(peg, 6),
                            "depeg_stop": _clean_float(d_stop, 4),
                            "prior_weight": _clean_float(alloc.target_weight, 6),
                            "rotated_to": ASSET_USDC_CASH,
                            "realized_loss_usd": float(realized_loss),
                        }
                    )
                retained_notionals[aid] = _DEC_ZERO
            else:
                if "USDC_DEPEG_STRESS" not in alerts:
                    alerts.append("USDC_DEPEG_STRESS")
                rotated_info[aid] = (False, "USDC_DEPEG_STRESS")
                retained_notionals[aid] = req_amt
                depeg_events.append(
                    {
                        "asset_id": aid,
                        "peg_price": _clean_float(peg, 6),
                        "depeg_stop": _clean_float(d_stop, 4),
                        "prior_weight": _clean_float(alloc.target_weight, 6),
                        "rotated_to": None,
                        "realized_loss_usd": 0.0,
                    }
                )
        else:
            rotated_info[aid] = (False, None)
            retained_notionals[aid] = req_amt

    # Add emergency rotated proceeds into USDC_CASH safely
    retained_notionals[ASSET_USDC_CASH] = _q_usd(
        retained_notionals.get(ASSET_USDC_CASH, _DEC_ZERO) + rotated_proceeds_to_usdc
    )
    net_equity_dec = _q_usd(sum(retained_notionals.values(), _DEC_ZERO))
    # Guarantee exact conservation: input_equity_dec - total_depeg_loss_dec == net_equity_dec
    realized_depeg_loss_dec = _q_usd(input_equity_dec - net_equity_dec)

    # Step 2: Compute exact per-asset effective margin, daily yield, and effective weights
    asset_states: List[CollateralAssetState] = []
    total_eff_margin_dec = _DEC_ZERO
    total_daily_yield_dec = _DEC_ZERO
    weighted_apy_sum = 0.0
    weighted_hc_sum = 0.0
    tier1_w = 0.0
    tier2_w = 0.0

    for alloc in alloc_list:
        aid = alloc.asset_id
        peg, g_apy, h_fund, hc, d_stop = resolved_params[aid]
        net_apy = g_apy - h_fund
        notional_dec = retained_notionals[aid]
        eff_w = float(notional_dec / net_equity_dec) if net_equity_dec > _DEC_ZERO else 0.0
        effective_weights[aid] = _to_decimal(eff_w, "eff_w")

        # Conservative peg valuation for margin: min(1.0, peg)
        eff_peg_dec = min(_DEC_ONE, _to_decimal(peg, "peg"))
        hc_dec = _to_decimal(hc, "haircut")
        if fail_closed_halt:
            # Fail closed on unknown/stale timestamp: zero usable margin until fresh data arrives
            eff_margin_dec = _DEC_ZERO.quantize(_DEC_CENT)
        else:
            eff_margin_dec = _q_usd(notional_dec * (_DEC_ONE - hc_dec) * eff_peg_dec)

        daily_yield_dec = _q6(
            notional_dec * (_to_decimal(net_apy, "net_apy") / _DEC_DAYS_PER_YEAR)
        )

        total_eff_margin_dec += eff_margin_dec
        total_daily_yield_dec += daily_yield_dec
        weighted_apy_sum += eff_w * net_apy
        weighted_hc_sum += eff_w * hc
        if alloc.tier == 1:
            tier1_w += eff_w
        else:
            tier2_w += eff_w

        rot_flag, rot_reason = rotated_info[aid]
        asset_states.append(
            CollateralAssetState(
                asset_id=aid,
                tier=alloc.tier,
                requested_weight=alloc.target_weight,
                effective_weight=eff_w,
                peg_price=peg,
                depeg_stop=d_stop,
                haircut=hc,
                gross_apy=g_apy,
                hedge_funding_apy=h_fund,
                net_apy=net_apy,
                notional_usd=notional_dec,
                effective_margin_usd=eff_margin_dec,
                daily_accrued_yield_usd=daily_yield_dec,
                rotated_out=rot_flag,
                rotation_reason=rot_reason,
            )
        )

    total_eff_margin_dec = _q_usd(total_eff_margin_dec)
    total_daily_yield_dec = _q6(total_daily_yield_dec)

    return CollateralPoolReport(
        execution_mode=EXECUTION_MODE,
        live_order_capable=LIVE_ORDER_CAPABLE,
        input_pool_equity_usd=input_equity_dec,
        realized_depeg_loss_usd=realized_depeg_loss_dec,
        net_pool_equity_usd=net_equity_dec,
        effective_margin_usd=total_eff_margin_dec,
        daily_accrued_yield_usd=total_daily_yield_dec,
        weighted_net_apy=weighted_apy_sum,
        weighted_haircut=weighted_hc_sum,
        tier1_weight=tier1_w,
        tier2_weight=tier2_w,
        depeg_guard_triggered=depeg_triggered,
        fail_closed_halt=fail_closed_halt,
        alerts=tuple(alerts),
        depeg_events=tuple(depeg_events),
        assets=tuple(asset_states),
    )


# ---------------------------------------------------------------------------
# Layer 2 — Portfolio-Margin Delta-Neutral Netting
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class MarginLegSpec:
    """Single portfolio sleeve / position leg evaluated for venue-local portfolio-margin netting.

    Portfolio-margin offset (`net_margin_factor < 1.0`) is granted ONLY to verified
    matched opposing exposures (`side=+1` vs `side=-1`, identical `underlying`,
    identical `(venue, account)` unified margin pool, `unified_margin_eligible=True`,
    and `pair_type in ELIGIBLE_SAME_VENUE_NETTING_PAIR_TYPES`). Cross-venue legs
    (`CROSS_VENUE_FUNDING_ARB`), unspecified sides (`side=0`), missing `underlying`,
    or unmatched excess notional ALWAYS carry full un-offset `1.0x` venue-local IM & MM.
    """

    leg_id: str
    venue: str
    notional_usd: float
    is_delta_neutral_pair: bool = False
    pair_type: str = "DIRECTIONAL"
    base_initial_margin_rate: float = 0.20
    base_maint_margin_rate: float = 0.10
    net_margin_factor: Optional[float] = None
    underlying: str = ""
    side: int = 0
    account: str = "default"
    unified_margin_eligible: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.leg_id, str) or not self.leg_id.strip():
            raise ValueError("MarginLegSpec.leg_id must be a non-empty string")
        if not isinstance(self.venue, str) or not self.venue.strip():
            raise ValueError(f"MarginLegSpec({self.leg_id!r}).venue must be a non-empty string")
        if not isinstance(self.underlying, str):
            raise ValueError(f"{self.leg_id}.underlying must be str")
        if not isinstance(self.account, str) or not self.account.strip():
            raise ValueError(f"{self.leg_id}.account must be a non-empty string")
        if isinstance(self.side, bool) or not isinstance(self.side, int) or self.side not in (-1, 0, 1):
            raise ValueError(f"{self.leg_id}.side must be -1, 0, or +1, got {self.side!r}")
        if not isinstance(self.unified_margin_eligible, bool):
            raise ValueError(f"{self.leg_id}.unified_margin_eligible must be bool")
        notional = _ensure_non_negative_float(self.notional_usd, f"{self.leg_id}.notional_usd")
        if not isinstance(self.is_delta_neutral_pair, bool):
            raise ValueError(f"{self.leg_id}.is_delta_neutral_pair must be bool")
        im_r = _ensure_positive_float(self.base_initial_margin_rate, f"{self.leg_id}.base_initial_margin_rate")
        mm_r = _ensure_positive_float(self.base_maint_margin_rate, f"{self.leg_id}.base_maint_margin_rate")
        if im_r > 1.0 or mm_r > im_r + 1e-12:
            raise ValueError(
                f"{self.leg_id}: require 0 < base_maint_margin_rate ({mm_r}) <= base_initial_margin_rate ({im_r}) <= 1.0"
            )
        if self.is_delta_neutral_pair:
            if self.pair_type not in DELTA_NEUTRAL_PAIR_TYPES:
                raise ValueError(
                    f"{self.leg_id}: delta-neutral pair_type must be in {sorted(DELTA_NEUTRAL_PAIR_TYPES)}, "
                    f"got {self.pair_type!r}"
                )
            if self.net_margin_factor is not None:
                nmf = _ensure_finite_float(self.net_margin_factor, f"{self.leg_id}.net_margin_factor")
                if nmf < MIN_NET_MARGIN_FACTOR - 1e-12 or nmf > 1.0:
                    raise ValueError(
                        f"{self.leg_id}.net_margin_factor ({nmf}) violates hard floor "
                        f"[{MIN_NET_MARGIN_FACTOR}, 1.0]"
                    )
                object.__setattr__(self, "net_margin_factor", nmf)
        else:
            if self.net_margin_factor is not None:
                nmf = _ensure_finite_float(self.net_margin_factor, f"{self.leg_id}.net_margin_factor")
                if nmf < 1.0 - 1e-12:
                    raise ValueError(
                        f"Directional leg {self.leg_id!r} cannot receive net_margin_factor < 1.0 (got {nmf})"
                    )
                object.__setattr__(self, "net_margin_factor", 1.0)

        object.__setattr__(self, "leg_id", self.leg_id.strip())
        object.__setattr__(self, "venue", self.venue.strip().lower())
        object.__setattr__(self, "underlying", self.underlying.strip().upper())
        object.__setattr__(self, "account", self.account.strip().lower())
        object.__setattr__(self, "notional_usd", notional)
        object.__setattr__(self, "base_initial_margin_rate", im_r)
        object.__setattr__(self, "base_maint_margin_rate", mm_r)


@dataclass(frozen=True)
class PortfolioMarginReport:
    """Layer 2 venue-local portfolio-margin netting, liquidation cushion & venue concentration report."""

    execution_mode: str
    live_order_capable: bool
    effective_margin_usd: Decimal
    requested_gross_notional_usd: Decimal
    approved_gross_notional_usd: Decimal
    delta_neutral_notional_usd: Decimal
    directional_notional_usd: Decimal
    gross_initial_margin_usd: Decimal
    net_initial_margin_usd: Decimal
    freed_margin_usd: Decimal
    net_maint_margin_usd: Decimal
    liquidation_cushion_usd: Decimal
    margin_buffer_ratio: float
    min_maint_margin_buffer_req: float
    capital_efficiency_multiplier: float
    effective_net_margin_factor: float
    applied_scale_factor: float
    max_recycled_gross_leverage: float
    venue_exposures_usd: Dict[str, float]
    venue_shares: Dict[str, float]
    max_venue_share: float
    venue_cap_req: float
    compliant: bool
    alerts: Tuple[str, ...]
    verified_matched_notional_usd: Decimal = Decimal("0.00")
    unmatched_dn_claim_notional_usd: Decimal = Decimal("0.00")
    venue_collateral_usd: Dict[str, float] = field(default_factory=dict)
    venue_net_initial_margin_usd: Dict[str, float] = field(default_factory=dict)
    venue_net_maint_margin_usd: Dict[str, float] = field(default_factory=dict)
    venue_margin_buffers: Dict[str, float] = field(default_factory=dict)
    min_venue_margin_buffer: float = 0.0
    hypothetical_equal_allocation_scenario: Optional[Dict[str, Any]] = None

    def to_dict(self) -> Dict[str, Any]:
        return to_json_safe(
            {
                "execution_mode": self.execution_mode,
                "live_order_capable": bool(self.live_order_capable),
                "effective_margin_usd": float(self.effective_margin_usd),
                "effective_margin_usd_exact": str(self.effective_margin_usd),
                "requested_gross_notional_usd": float(self.requested_gross_notional_usd),
                "approved_gross_notional_usd": float(self.approved_gross_notional_usd),
                "delta_neutral_notional_usd": float(self.delta_neutral_notional_usd),
                "verified_matched_notional_usd": float(self.verified_matched_notional_usd),
                "unmatched_dn_claim_notional_usd": float(self.unmatched_dn_claim_notional_usd),
                "directional_notional_usd": float(self.directional_notional_usd),
                "gross_initial_margin_usd": float(self.gross_initial_margin_usd),
                "net_initial_margin_usd": float(self.net_initial_margin_usd),
                "freed_margin_usd": float(self.freed_margin_usd),
                "net_maint_margin_usd": float(self.net_maint_margin_usd),
                "liquidation_cushion_usd": float(self.liquidation_cushion_usd),
                "margin_buffer_ratio": _clean_float(self.margin_buffer_ratio, 6),
                "min_venue_margin_buffer": _clean_float(self.min_venue_margin_buffer, 6),
                "min_maint_margin_buffer_req": _clean_float(self.min_maint_margin_buffer_req, 4),
                "capital_efficiency_multiplier": _clean_float(self.capital_efficiency_multiplier, 4),
                "effective_net_margin_factor": _clean_float(self.effective_net_margin_factor, 4),
                "applied_scale_factor": _clean_float(self.applied_scale_factor, 6),
                "max_recycled_gross_leverage": _clean_float(self.max_recycled_gross_leverage, 4),
                "venue_exposures_usd": {k: _clean_float(v, 2) for k, v in sorted(self.venue_exposures_usd.items())},
                "venue_shares": {k: _clean_float(v, 6) for k, v in sorted(self.venue_shares.items())},
                "venue_collateral_usd": {k: _clean_float(v, 2) for k, v in sorted(self.venue_collateral_usd.items())},
                "venue_net_initial_margin_usd": {k: _clean_float(v, 2) for k, v in sorted(self.venue_net_initial_margin_usd.items())},
                "venue_net_maint_margin_usd": {k: _clean_float(v, 2) for k, v in sorted(self.venue_net_maint_margin_usd.items())},
                "venue_margin_buffers": {k: _clean_float(v, 6) for k, v in sorted(self.venue_margin_buffers.items())},
                "max_venue_share": _clean_float(self.max_venue_share, 6),
                "venue_cap_req": _clean_float(self.venue_cap_req, 4),
                "compliant": bool(self.compliant),
                "alerts": list(self.alerts),
                "hypothetical_equal_allocation_scenario": (
                    dict(self.hypothetical_equal_allocation_scenario)
                    if self.hypothetical_equal_allocation_scenario is not None
                    else None
                ),
            }
        )


def _allocate_venue_collateral(
    effective_margin_usd: Decimal,
    venue_weights: Mapping[str, float],
) -> Dict[str, Decimal]:
    """Partition total effective margin into exact cent-conserving venue-local collateral."""
    total_dec = _q_usd(max(_DEC_ZERO, effective_margin_usd))
    canon_weights: Dict[str, float] = {}
    for raw_vn, raw_w in venue_weights.items():
        if not isinstance(raw_vn, str) or not raw_vn.strip():
            raise ValueError(f"venue_weights key must be non-empty str, got {raw_vn!r}")
        vn = raw_vn.strip().lower()
        if vn in canon_weights:
            raise ValueError(
                f"Duplicate canonical venue key in venue_weights: {raw_vn!r} collides with {vn!r}"
            )
        canon_weights[vn] = float(raw_w)

    sorted_venues = sorted(canon_weights.keys())
    if not sorted_venues or total_dec <= _DEC_ZERO:
        return {vn: _DEC_ZERO.quantize(_DEC_CENT) for vn in sorted_venues}

    alloc: Dict[str, Decimal] = {}
    assigned = _DEC_ZERO
    for vn in sorted_venues[:-1]:
        w_dec = _to_decimal(canon_weights[vn], f"venue_weights[{vn!r}]")
        part = _q_usd(total_dec * w_dec)
        alloc[vn] = max(_DEC_ZERO.quantize(_DEC_CENT), part)
        assigned += alloc[vn]
    last_vn = sorted_venues[-1]
    alloc[last_vn] = _q_usd(max(_DEC_ZERO, total_dec - assigned))

    # Defensive overshoot shave guaranteeing sum(alloc.values()) <= total_dec
    overshoot = sum(alloc.values(), _DEC_ZERO) - total_dec
    if overshoot > _DEC_ZERO:
        for vn in reversed(sorted_venues):
            if overshoot <= _DEC_ZERO:
                break
            shave = min(alloc[vn], overshoot)
            alloc[vn] = _q_usd(alloc[vn] - shave)
            overshoot -= shave
    return alloc


def _project_venue_concentration(
    leg_list: Sequence[MarginLegSpec],
    notionals: Sequence[float],
    venue_cap: float,
) -> Tuple[List[float], bool, bool]:
    """Shrink over-concentrated venues strictly downward to satisfy `venue_share <= venue_cap`.

    Returns `(adjusted_notionals, breached, insufficient_diversification)`.
    """
    out = [float(x) for x in notionals]
    tot_g = sum(out)
    if tot_g <= _EPS:
        return out, False, False

    venue_exp: Dict[str, float] = {}
    for leg, n_usd in zip(leg_list, out):
        if n_usd > _EPS:
            venue_exp[leg.venue] = venue_exp.get(leg.venue, 0.0) + n_usd
    if not venue_exp:
        return out, False, False

    max_share = max(val / tot_g for val in venue_exp.values())
    if max_share <= venue_cap + 1e-9:
        return out, False, False

    if len(venue_exp) * venue_cap < 1.0 - 1e-9:
        return [0.0 for _ in out], True, True

    cur_v = dict(venue_exp)
    for _ in range(32):
        tot_v = sum(cur_v.values())
        if tot_v <= _EPS:
            break
        over = [vn for vn, val in cur_v.items() if val > venue_cap * tot_v + 1e-9]
        if not over:
            break
        non_over_sum = sum(val for vn, val in cur_v.items() if vn not in over)
        denom = 1.0 - len(over) * venue_cap
        if denom <= 1e-9:
            break
        target_tot = non_over_sum / denom
        cap_amt = venue_cap * target_tot
        for vn in over:
            cur_v[vn] = min(cur_v[vn], cap_amt)

    for idx, leg in enumerate(leg_list):
        raw_v = venue_exp.get(leg.venue, 0.0)
        if raw_v > _EPS:
            out[idx] = out[idx] * (cur_v[leg.venue] / raw_v)
    return out, True, False


def compute_portfolio_margin_offset(
    effective_margin_usd: Union[float, int, Decimal, str],
    legs: Sequence[MarginLegSpec],
    *,
    venue_collateral_usd: Optional[Mapping[str, Union[float, int, Decimal, str]]] = None,
    default_net_margin_factor: float = DEFAULT_NET_MARGIN_FACTOR,
    min_maint_margin_buffer: float = MIN_MAINT_MARGIN_BUFFER,
    max_single_venue_share: float = MAX_SINGLE_VENUE_CONCENTRATION,
    auto_scale_to_limits: bool = True,
    live: bool = False,
) -> PortfolioMarginReport:
    """Compute Layer 2 venue-local portfolio-margin offset, liquidation cushion, and venue caps.

    Enforces zero cross-venue margin netting:
      - IM and MM are computed strictly per venue against that venue's local collateral.
      - Portfolio-margin relief (`net_margin_factor < 1.0`) is granted ONLY to verified
        matched opposing exposures (`side=+1` vs `side=-1`, same `underlying`, same
        `(venue, account)` unified margin pool, `pair_type in ELIGIBLE_SAME_VENUE_NETTING_PAIR_TYPES`).
      - `CROSS_VENUE_FUNDING_ARB`, single-sided, or unmatched legs ALWAYS carry full `1.0x` IM & MM.
    """
    _assert_paper_shadow_only(live)

    eff_margin_dec = _q_usd(_to_decimal(effective_margin_usd, "effective_margin_usd"))
    if eff_margin_dec < _DEC_ZERO:
        raise ValueError(f"effective_margin_usd must be >= 0, got {effective_margin_usd!r}")

    def_nmf = _ensure_finite_float(default_net_margin_factor, "default_net_margin_factor")
    if def_nmf < MIN_NET_MARGIN_FACTOR - 1e-12 or def_nmf > MAX_NET_MARGIN_FACTOR + 1e-12:
        raise ValueError(
            f"default_net_margin_factor ({def_nmf}) must lie in "
            f"[{MIN_NET_MARGIN_FACTOR}, {MAX_NET_MARGIN_FACTOR}] (fail-closed floor)"
        )

    min_buf = _ensure_finite_float(min_maint_margin_buffer, "min_maint_margin_buffer")
    if min_buf < MIN_MAINT_MARGIN_BUFFER - 1e-12 or min_buf >= 1.0:
        raise ValueError(
            f"min_maint_margin_buffer ({min_buf}) must lie in [{MIN_MAINT_MARGIN_BUFFER}, 1.0)"
        )

    venue_cap = _ensure_finite_float(max_single_venue_share, "max_single_venue_share")
    if venue_cap <= 0.0 or venue_cap > MAX_SINGLE_VENUE_CONCENTRATION + 1e-12:
        raise ValueError(
            f"max_single_venue_share ({venue_cap}) must lie in (0.0, {MAX_SINGLE_VENUE_CONCENTRATION}]"
        )

    leg_list = list(legs)
    for leg in leg_list:
        if not isinstance(leg, MarginLegSpec):
            raise ValueError(f"Expected MarginLegSpec, got {type(leg).__name__}")

    explicit_venue_coll: Optional[Dict[str, Decimal]] = None
    if venue_collateral_usd is not None:
        explicit_venue_coll = {}
        for k, v in venue_collateral_usd.items():
            if not isinstance(k, str) or not k.strip():
                raise ValueError(f"venue_collateral_usd key must be non-empty str, got {k!r}")
            vn = k.strip().lower()
            if vn in explicit_venue_coll:
                raise ValueError(
                    f"Duplicate canonical venue key in venue_collateral_usd: {k!r} collides with {vn!r}"
                )
            v_dec = _q_usd(_to_decimal(v, f"venue_collateral_usd[{k!r}]"))
            if v_dec < _DEC_ZERO:
                raise ValueError(f"venue_collateral_usd[{k!r}] must be >= 0, got {v!r}")
            explicit_venue_coll[vn] = v_dec
        if sum(explicit_venue_coll.values(), _DEC_ZERO) > eff_margin_dec + _DEC_CENT:
            raise ValueError(
                "Sum of venue_collateral_usd exceeds total effective_margin_usd "
                f"({sum(explicit_venue_coll.values(), _DEC_ZERO)} > {eff_margin_dec})"
            )

    alerts: List[str] = []
    req_gross = sum(leg.notional_usd for leg in leg_list)

    if req_gross <= _EPS:
        zero_c = _DEC_ZERO.quantize(_DEC_CENT)
        v_coll_map = {k: float(v) for k, v in sorted(explicit_venue_coll.items())} if explicit_venue_coll else {}
        return PortfolioMarginReport(
            execution_mode=EXECUTION_MODE,
            live_order_capable=LIVE_ORDER_CAPABLE,
            effective_margin_usd=eff_margin_dec,
            requested_gross_notional_usd=zero_c,
            approved_gross_notional_usd=zero_c,
            delta_neutral_notional_usd=zero_c,
            directional_notional_usd=zero_c,
            gross_initial_margin_usd=zero_c,
            net_initial_margin_usd=zero_c,
            freed_margin_usd=zero_c,
            net_maint_margin_usd=zero_c,
            liquidation_cushion_usd=eff_margin_dec,
            margin_buffer_ratio=1.0 if eff_margin_dec > _DEC_ZERO else 0.0,
            min_maint_margin_buffer_req=min_buf,
            capital_efficiency_multiplier=1.0,
            effective_net_margin_factor=1.0,
            applied_scale_factor=1.0,
            max_recycled_gross_leverage=0.0,
            venue_exposures_usd={},
            venue_shares={},
            max_venue_share=0.0,
            venue_cap_req=venue_cap,
            compliant=eff_margin_dec > _DEC_ZERO,
            alerts=tuple(alerts),
            verified_matched_notional_usd=zero_c,
            unmatched_dn_claim_notional_usd=zero_c,
            venue_collateral_usd=v_coll_map,
            venue_net_initial_margin_usd={},
            venue_net_maint_margin_usd={},
            venue_margin_buffers={},
            min_venue_margin_buffer=1.0 if eff_margin_dec > _DEC_ZERO else 0.0,
        )

    # Resolve strict per-venue local collateral (never invent or pool collateral across exchanges)
    active_venues = sorted({leg.venue for leg in leg_list if leg.notional_usd > _EPS})
    local_coll_dec: Dict[str, Decimal] = {}
    hypothetical_scenario: Optional[Dict[str, Any]] = None
    if explicit_venue_coll is not None:
        local_coll_dec.update(explicit_venue_coll)
        for vn in active_venues:
            if vn not in local_coll_dec:
                local_coll_dec[vn] = _DEC_ZERO.quantize(_DEC_CENT)
                if "UNFUNDED_VENUE_EXPOSURE" not in alerts:
                    alerts.append("UNFUNDED_VENUE_EXPOSURE")
    else:
        # Fail closed: omitted venue balances NEVER fabricate equal pro-rata local collateral!
        # Every venue gets $0.00 local collateral -> $0.00 approved allocation.
        for vn in active_venues:
            local_coll_dec[vn] = _DEC_ZERO.quantize(_DEC_CENT)
        alerts.append("MISSING_VENUE_COLLATERAL_BALANCES")
        alerts.append("UNFUNDED_VENUE_EXPOSURE")
        if active_venues:
            equal_w = {vn: 1.0 / float(len(active_venues)) for vn in active_venues}
            hyp_coll = _allocate_venue_collateral(eff_margin_dec, equal_w)
            hypothetical_scenario = {
                "approved": False,
                "executable": False,
                "is_hypothetical": True,
                "reason": (
                    "venue_collateral_usd omitted; informational equal-split preview only "
                    "(zero approved allocation)"
                ),
                "hypothetical_venue_collateral_usd": {vn: float(hyp_coll[vn]) for vn in active_venues},
            }

    # Detect unbacked cross-venue netting claims upfront
    if any(
        leg.is_delta_neutral_pair
        and leg.pair_type == "CROSS_VENUE_FUNDING_ARB"
        and leg.notional_usd > _EPS
        for leg in leg_list
    ):
        alerts.append("CROSS_VENUE_MARGIN_NETTING_DENIED")

    # Step 1: Single-venue concentration check & fail-closed trim
    leg_notionals = [leg.notional_usd for leg in leg_list]
    venue_raw: Dict[str, float] = {}
    for leg in leg_list:
        venue_raw[leg.venue] = venue_raw.get(leg.venue, 0.0) + leg.notional_usd

    venue_cap_breached = False
    max_raw_share = max(v / req_gross for v in venue_raw.values())
    if max_raw_share > venue_cap + 1e-9:
        venue_cap_breached = True
        alerts.append("VENUE_CONCENTRATION_CAP_BREACH")
        if len(venue_raw) * venue_cap < 1.0 - 1e-9:
            alerts.append("INSUFFICIENT_VENUE_DIVERSIFICATION")
        if auto_scale_to_limits:
            leg_notionals, _, _ = _project_venue_concentration(leg_list, leg_notionals, venue_cap)

    # Step 2: Verified same-venue matched opposing exposure & venue-local IM/MM calculation
    eff_margin_f = float(eff_margin_dec)

    def _calc_margin_breakdown(
        notionals: Sequence[float],
    ) -> Tuple[
        float,
        float,
        float,
        float,
        float,
        float,
        float,
        Dict[str, float],
        Dict[str, float],
        Dict[str, float],
    ]:
        # Group ONLY eligible same-venue unified-margin pairs by (venue, account, underlying)
        group_long: Dict[Tuple[str, str, str], float] = {}
        group_short: Dict[Tuple[str, str, str], float] = {}
        eligible_flags: List[bool] = []
        for leg, n_usd in zip(leg_list, notionals):
            elig = bool(
                n_usd > _EPS
                and leg.is_delta_neutral_pair
                and leg.pair_type in ELIGIBLE_SAME_VENUE_NETTING_PAIR_TYPES
                and leg.unified_margin_eligible
                and bool(leg.underlying)
                and leg.side in (-1, 1)
            )
            eligible_flags.append(elig)
            if elig:
                gkey = (leg.venue, leg.account, leg.underlying)
                if leg.side == 1:
                    group_long[gkey] = group_long.get(gkey, 0.0) + n_usd
                else:
                    group_short[gkey] = group_short.get(gkey, 0.0) + n_usd

        tot_g = 0.0
        verified_dn_n = 0.0
        unmatched_dn_n = 0.0
        dir_n = 0.0
        im_g = 0.0
        im_n = 0.0
        mm_n = 0.0
        v_gross: Dict[str, float] = {}
        v_im_n: Dict[str, float] = {}
        v_mm_n: Dict[str, float] = {}

        for leg, n_usd, elig in zip(leg_list, notionals, eligible_flags):
            tot_g += n_usd
            v_gross[leg.venue] = v_gross.get(leg.venue, 0.0) + n_usd
            if elig:
                gkey = (leg.venue, leg.account, leg.underlying)
                l_sum = group_long.get(gkey, 0.0)
                s_sum = group_short.get(gkey, 0.0)
                matched_side = min(l_sum, s_sum)
                side_sum = l_sum if leg.side == 1 else s_sum
                if matched_side > _EPS and side_sum > _EPS:
                    matched_n = n_usd * (matched_side / side_sum)
                    unmatched_n = max(0.0, n_usd - matched_n)
                    factor = max(
                        MIN_NET_MARGIN_FACTOR,
                        def_nmf if leg.net_margin_factor is None else leg.net_margin_factor,
                    )
                else:
                    matched_n = 0.0
                    unmatched_n = n_usd
                    factor = 1.0
            else:
                matched_n = 0.0
                unmatched_n = n_usd
                factor = 1.0

            verified_dn_n += matched_n
            dir_n += unmatched_n
            if leg.is_delta_neutral_pair and unmatched_n > _EPS:
                unmatched_dn_n += unmatched_n

            leg_im_g = n_usd * leg.base_initial_margin_rate
            leg_im_n = (
                matched_n * leg.base_initial_margin_rate * factor
                + unmatched_n * leg.base_initial_margin_rate
            )
            leg_mm_n = (
                matched_n * leg.base_maint_margin_rate * factor
                + unmatched_n * leg.base_maint_margin_rate
            )

            im_g += leg_im_g
            im_n += leg_im_n
            mm_n += leg_mm_n
            v_im_n[leg.venue] = v_im_n.get(leg.venue, 0.0) + leg_im_n
            v_mm_n[leg.venue] = v_mm_n.get(leg.venue, 0.0) + leg_mm_n

        return tot_g, verified_dn_n, unmatched_dn_n, dir_n, im_g, im_n, mm_n, v_gross, v_im_n, v_mm_n

    (
        tot_g,
        dn_n,
        unmatched_dn_n,
        dir_n,
        im_g,
        im_n,
        mm_n,
        v_gross,
        v_im_n,
        v_mm_n,
    ) = _calc_margin_breakdown(leg_notionals)

    if unmatched_dn_n > 1e-6:
        alerts.append("UNMATCHED_DELTA_NEUTRAL_EXPOSURE")

    # Step 3: Per-venue local IM/MM solvency + maintenance buffer (>= 30%) enforcement
    max_allowed_mm = (1.0 - min_buf) * eff_margin_f
    margin_breached = False
    venue_margin_breached = False
    venue_scales: Dict[str, float] = {}

    for vn, vg in v_gross.items():
        if vg <= _EPS:
            venue_scales[vn] = 1.0
            continue
        v_coll = float(local_coll_dec.get(vn, _DEC_ZERO))
        v_max_mm = (1.0 - min_buf) * v_coll
        v_im = v_im_n.get(vn, 0.0)
        v_mm = v_mm_n.get(vn, 0.0)
        v_scale = 1.0
        if v_coll <= _EPS:
            venue_margin_breached = True
            margin_breached = True
            v_scale = 0.0
        else:
            if v_mm > v_max_mm + 1e-9:
                venue_margin_breached = True
                margin_breached = True
                v_scale = min(v_scale, v_max_mm / v_mm)
            if v_im > v_coll + 1e-9:
                venue_margin_breached = True
                margin_breached = True
                v_scale = min(v_scale, v_coll / v_im)
        venue_scales[vn] = max(0.0, min(1.0, v_scale))

    global_scale = 1.0
    if eff_margin_f <= _EPS and tot_g > _EPS:
        margin_breached = True
        global_scale = 0.0
    else:
        if mm_n > max_allowed_mm + 1e-9:
            margin_breached = True
            global_scale = min(global_scale, max_allowed_mm / mm_n)
        if im_n > eff_margin_f + 1e-9:
            margin_breached = True
            global_scale = min(global_scale, eff_margin_f / im_n)

    if venue_margin_breached:
        alerts.append("VENUE_LOCAL_MARGIN_BREACH")
    if margin_breached:
        alerts.append("MARGIN_BUFFER_BREACH")
        if auto_scale_to_limits:
            leg_notionals = [
                n_usd * venue_scales.get(leg.venue, 1.0)
                for leg, n_usd in zip(leg_list, leg_notionals)
            ]
            # Re-project single-venue concentration cap strictly downward if local scaling skewed shares
            leg_notionals, post_v_breach, post_insuff = _project_venue_concentration(
                leg_list, leg_notionals, venue_cap
            )
            if post_v_breach and "VENUE_CONCENTRATION_CAP_BREACH" not in alerts:
                alerts.append("VENUE_CONCENTRATION_CAP_BREACH")
            if post_insuff and "INSUFFICIENT_VENUE_DIVERSIFICATION" not in alerts:
                alerts.append("INSUFFICIENT_VENUE_DIVERSIFICATION")

            (
                tot_g,
                dn_n,
                unmatched_dn_n,
                dir_n,
                im_g,
                im_n,
                mm_n,
                v_gross,
                v_im_n,
                v_mm_n,
            ) = _calc_margin_breakdown(leg_notionals)

            # Final defensive aggregate clamp (never exceeds total effective margin)
            agg_scale = 1.0
            if eff_margin_f <= _EPS and tot_g > _EPS:
                agg_scale = 0.0
            else:
                if mm_n > max_allowed_mm + 1e-9:
                    agg_scale = min(agg_scale, max_allowed_mm / mm_n)
                if im_n > eff_margin_f + 1e-9:
                    agg_scale = min(agg_scale, eff_margin_f / im_n)
            if agg_scale < 1.0 - 1e-12:
                agg_scale = max(0.0, min(1.0, agg_scale))
                leg_notionals = [x * agg_scale for x in leg_notionals]
                (
                    tot_g,
                    dn_n,
                    unmatched_dn_n,
                    dir_n,
                    im_g,
                    im_n,
                    mm_n,
                    v_gross,
                    v_im_n,
                    v_mm_n,
                ) = _calc_margin_breakdown(leg_notionals)

    # Post-scaling venue exposures, shares, local margin & buffers
    post_venue_exp: Dict[str, float] = {}
    for leg, n_usd in zip(leg_list, leg_notionals):
        post_venue_exp[leg.venue] = post_venue_exp.get(leg.venue, 0.0) + n_usd
    post_venue_shares: Dict[str, float] = {
        vn: (val / tot_g if tot_g > _EPS else 0.0) for vn, val in post_venue_exp.items()
    }
    post_max_venue_share = max(post_venue_shares.values(), default=0.0)

    venue_coll_out: Dict[str, float] = {
        vn: float(local_coll_dec.get(vn, _DEC_ZERO)) for vn in sorted(set(local_coll_dec.keys()) | set(post_venue_exp.keys()))
    }
    venue_im_out: Dict[str, float] = {vn: v_im_n.get(vn, 0.0) for vn in sorted(post_venue_exp.keys())}
    venue_mm_out: Dict[str, float] = {vn: v_mm_n.get(vn, 0.0) for vn in sorted(post_venue_exp.keys())}
    venue_buffers: Dict[str, float] = {}
    active_post_venues: List[str] = []
    for vn, exp_val in sorted(post_venue_exp.items()):
        v_coll = venue_coll_out.get(vn, 0.0)
        v_mm = venue_mm_out.get(vn, 0.0)
        if exp_val > _EPS:
            active_post_venues.append(vn)
            if v_coll > _EPS:
                venue_buffers[vn] = (v_coll - v_mm) / v_coll
            else:
                venue_buffers[vn] = -1.0 if v_mm > _EPS else 0.0
        else:
            venue_buffers[vn] = 1.0 if v_coll > _EPS else 0.0

    # Exact Decimal monetary outputs
    req_gross_dec = _q_usd(_to_decimal(req_gross, "req_gross"))
    raw_gross_dec = _q_usd(_to_decimal(tot_g, "approved_gross"))
    dn_dec = _q_usd(_to_decimal(dn_n, "dn_notional"))
    unmatched_dn_dec = _q_usd(_to_decimal(unmatched_dn_n, "unmatched_dn_notional"))
    dir_dec = _q_usd(max(_DEC_ZERO, raw_gross_dec - dn_dec))
    im_g_dec = _q_usd(_to_decimal(im_g, "im_gross"))
    im_n_dec = _q_usd(_to_decimal(im_n, "im_net"))
    freed_dec = _q_usd(max(_DEC_ZERO, im_g_dec - im_n_dec))
    mm_n_dec = _q_usd(_to_decimal(mm_n, "mm_net"))
    cushion_dec = _q_usd(eff_margin_dec - mm_n_dec)

    agg_buf_ratio = float(cushion_dec / eff_margin_dec) if eff_margin_dec > _DEC_ZERO else 0.0
    if active_post_venues:
        min_venue_buf = min(venue_buffers[vn] for vn in active_post_venues)
    elif explicit_venue_coll is None or not any(v > _DEC_ZERO for v in local_coll_dec.values()):
        min_venue_buf = 0.0
    else:
        min_venue_buf = 1.0 if eff_margin_dec > _DEC_ZERO else 0.0
    buf_ratio = min(agg_buf_ratio, min_venue_buf)

    cap_eff = (im_g / im_n) if im_n > _EPS else 1.0
    cap_eff = min(cap_eff, 1.0 / MIN_NET_MARGIN_FACTOR)
    eff_nmf = (im_n / im_g) if im_g > _EPS else 1.0
    applied_scale = (tot_g / req_gross) if req_gross > _EPS else 0.0

    if tot_g > _EPS and eff_margin_f > _EPS:
        mm_per_gross = mm_n / tot_g
        im_per_gross = im_n / tot_g
        max_lev_mm = (1.0 - min_buf) / max(mm_per_gross, 1e-9)
        max_lev_im = 1.0 / max(im_per_gross, 1e-9)
        max_recycled_lev = min(max_lev_mm, max_lev_im)
    else:
        max_recycled_lev = 0.0

    all_venues_locally_solvent = all(
        venue_im_out[vn] <= venue_coll_out[vn] + 0.01
        and venue_buffers[vn] >= min_buf - 1e-6
        for vn in active_post_venues
    )
    dedup_alerts = tuple(dict.fromkeys(alerts))
    compliant = (
        explicit_venue_coll is not None
        and ("MISSING_VENUE_COLLATERAL_BALANCES" not in dedup_alerts)
        and tot_g > _EPS
        and all_venues_locally_solvent
        and buf_ratio >= min_buf - 1e-6
        and im_n_dec <= eff_margin_dec + _DEC_CENT
        and post_max_venue_share <= venue_cap + 1e-6
        and (
            not venue_cap_breached
            or (
                auto_scale_to_limits
                and post_max_venue_share <= venue_cap + 1e-6
                and "INSUFFICIENT_VENUE_DIVERSIFICATION" not in dedup_alerts
            )
        )
        and ("INSUFFICIENT_VENUE_DIVERSIFICATION" not in dedup_alerts)
        and (not margin_breached or auto_scale_to_limits)
    )
    app_gross_dec = raw_gross_dec if compliant else _DEC_ZERO.quantize(_DEC_CENT)
    if explicit_venue_coll is None:
        applied_scale = 0.0

    return PortfolioMarginReport(
        execution_mode=EXECUTION_MODE,
        live_order_capable=LIVE_ORDER_CAPABLE,
        effective_margin_usd=eff_margin_dec,
        requested_gross_notional_usd=req_gross_dec,
        approved_gross_notional_usd=app_gross_dec,
        delta_neutral_notional_usd=dn_dec,
        directional_notional_usd=dir_dec,
        gross_initial_margin_usd=im_g_dec,
        net_initial_margin_usd=im_n_dec,
        freed_margin_usd=freed_dec,
        net_maint_margin_usd=mm_n_dec,
        liquidation_cushion_usd=cushion_dec,
        margin_buffer_ratio=buf_ratio,
        min_maint_margin_buffer_req=min_buf,
        capital_efficiency_multiplier=cap_eff,
        effective_net_margin_factor=eff_nmf,
        applied_scale_factor=applied_scale,
        max_recycled_gross_leverage=max_recycled_lev,
        venue_exposures_usd=post_venue_exp,
        venue_shares=post_venue_shares,
        max_venue_share=post_max_venue_share,
        venue_cap_req=venue_cap,
        compliant=compliant,
        alerts=dedup_alerts,
        verified_matched_notional_usd=dn_dec,
        unmatched_dn_claim_notional_usd=unmatched_dn_dec,
        venue_collateral_usd=venue_coll_out,
        venue_net_initial_margin_usd=venue_im_out,
        venue_net_maint_margin_usd=venue_mm_out,
        venue_margin_buffers=venue_buffers,
        min_venue_margin_buffer=min_venue_buf,
        hypothetical_equal_allocation_scenario=hypothetical_scenario,
    )


# ---------------------------------------------------------------------------
# Layer 3 — Dynamic Regime-Vol Kelly Ratchet (Strictly Causal)
# ---------------------------------------------------------------------------
def compute_continuous_geometric_cagr(
    sharpe_net: float,
    target_vol_ann: float,
    collateral_yield_apy: float = 0.0,
) -> float:
    """Exact continuous-time geometric CAGR: exp(r_coll + SR * sigma - 0.5 * sigma^2) - 1."""
    sr = _ensure_finite_float(sharpe_net, "sharpe_net")
    sig = _ensure_non_negative_float(target_vol_ann, "target_vol_ann")
    r_c = _ensure_finite_float(collateral_yield_apy, "collateral_yield_apy")
    exponent = r_c + sr * sig - 0.5 * sig * sig
    exponent = max(-50.0, min(20.0, exponent))
    return math.exp(exponent) - 1.0


def compute_kelly_drawdown_probability(
    sharpe_net: float,
    target_vol_ann: float,
    drawdown_threshold: float = 0.20,
) -> float:
    """Exact GBM first-passage probability P(max DD >= D) = (1 - D)^(2*SR/sigma - 1)."""
    sr = _ensure_finite_float(sharpe_net, "sharpe_net")
    sig = _ensure_non_negative_float(target_vol_ann, "target_vol_ann")
    dd = _ensure_finite_float(drawdown_threshold, "drawdown_threshold")
    if not (0.0 < dd < 1.0):
        raise ValueError(f"drawdown_threshold must lie strictly in (0, 1), got {dd}")
    if sig <= _EPS:
        return 0.0
    if sr <= 0.0:
        return 1.0
    power = (2.0 * sr / sig) - 1.0
    if power <= 0.0:
        return 1.0
    return min(1.0, max(0.0, (1.0 - dd) ** power))


@dataclass(frozen=True)
class VolRatchetDecision:
    """Causal bar-level volatility target and Kelly survival decision."""

    execution_mode: str
    live_order_capable: bool
    profile: str
    regime_label: str
    ratchet_state: str
    target_vol_ann: float
    realized_vol_ann: float
    max_gross_leverage: float
    leverage_scalar: float
    risk_halt: bool
    hawkes_contagion_score: float
    vpin_toxicity: float
    current_drawdown_pct: float
    estimated_net_sharpe: float
    full_kelly_vol_ann: float
    half_kelly_vol_ann: float
    kelly_fraction_used: float
    variance_drag_ann: float
    expected_alpha_geom_cagr: float
    prob_dd_20pct: float
    alerts: Tuple[str, ...]

    def to_dict(self) -> Dict[str, Any]:
        return to_json_safe(
            {
                "execution_mode": self.execution_mode,
                "live_order_capable": bool(self.live_order_capable),
                "profile": self.profile,
                "regime_label": self.regime_label,
                "ratchet_state": self.ratchet_state,
                "target_vol_ann": _clean_float(self.target_vol_ann, 6),
                "realized_vol_ann": _clean_float(self.realized_vol_ann, 6),
                "max_gross_leverage": _clean_float(self.max_gross_leverage, 4),
                "leverage_scalar": _clean_float(self.leverage_scalar, 6),
                "risk_halt": bool(self.risk_halt),
                "hawkes_contagion_score": _clean_float(self.hawkes_contagion_score, 6),
                "vpin_toxicity": _clean_float(self.vpin_toxicity, 6),
                "current_drawdown_pct": _clean_float(self.current_drawdown_pct, 6),
                "estimated_net_sharpe": _clean_float(self.estimated_net_sharpe, 4),
                "full_kelly_vol_ann": _clean_float(self.full_kelly_vol_ann, 4),
                "half_kelly_vol_ann": _clean_float(self.half_kelly_vol_ann, 4),
                "kelly_fraction_used": _clean_float(self.kelly_fraction_used, 4),
                "variance_drag_ann": _clean_float(self.variance_drag_ann, 6),
                "expected_alpha_geom_cagr": _clean_float(self.expected_alpha_geom_cagr, 6),
                "prob_dd_20pct": _clean_float(self.prob_dd_20pct, 6),
                "alerts": list(self.alerts),
            }
        )


def compute_dynamic_vol_target_causal(
    realized_vol_ann: float,
    hawkes_contagion_score: float,
    vpin_toxicity: float,
    current_drawdown_pct: float,
    regime_label: str,
    profile: str = PROFILE_DYNAMIC_RATCHET,
    *,
    estimated_net_sharpe: float = 1.65,
    bar_ts_ms: Optional[int] = None,
    bar_duration_ms: int = MS_PER_DAY,
    arrival_ts_ms: Optional[int] = None,
    decision_ts_ms: Optional[int] = None,
    prev_bar_ts_ms: Optional[int] = None,
    max_staleness_ms: int = DEFAULT_MAX_STALENESS_MS,
    live: bool = False,
) -> VolRatchetDecision:
    """Strictly causal bar-by-bar volatility-target controller with Kelly survival ratchet."""
    _assert_paper_shadow_only(live)

    rv = _ensure_positive_float(realized_vol_ann, "realized_vol_ann")
    hawkes = _ensure_unit_interval(hawkes_contagion_score, "hawkes_contagion_score")
    vpin = _ensure_unit_interval(vpin_toxicity, "vpin_toxicity")
    dd = _ensure_finite_float(current_drawdown_pct, "current_drawdown_pct")
    if dd > 0.0 or dd < -1.0:
        raise ValueError(
            f"current_drawdown_pct must lie in [-1.0, 0.0] (<= 0 convention), got {dd}"
        )
    if not isinstance(regime_label, str) or regime_label not in SUPPORTED_REGIMES:
        raise ValueError(
            f"Unsupported regime_label {regime_label!r}; expected one of {SUPPORTED_REGIMES}"
        )
    if not isinstance(profile, str) or profile not in SUPPORTED_PROFILES:
        raise ValueError(
            f"Unsupported profile {profile!r}; expected one of {SUPPORTED_PROFILES}"
        )
    sr_est = _ensure_finite_float(estimated_net_sharpe, "estimated_net_sharpe")
    dur_ms = _ensure_int(bar_duration_ms, "bar_duration_ms")
    if dur_ms <= 0:
        raise ValueError(f"bar_duration_ms must be > 0, got {dur_ms}")
    max_stale = _ensure_int(max_staleness_ms, "max_staleness_ms")
    if max_stale < 0:
        raise ValueError(f"max_staleness_ms must be >= 0, got {max_stale}")

    full_kelly_v = max(0.0, sr_est)
    half_kelly_v = 0.5 * full_kelly_v

    # Causal timestamp & freshness verification (open-labelled bar available at bar_ts + bar_duration)
    ts_alerts: List[str] = []
    if bar_ts_ms is not None:
        b_ts = _ensure_int(bar_ts_ms, "bar_ts_ms")
        bar_avail_ts = b_ts + dur_ms
        eff_arr_ts = bar_avail_ts
        if arrival_ts_ms is not None:
            a_ts = _ensure_int(arrival_ts_ms, "arrival_ts_ms")
            if a_ts < bar_avail_ts:
                ts_alerts.extend(["UNKNOWN_TIMESTAMP", "ARRIVAL_BEFORE_BAR_CLOSE"])
            eff_arr_ts = max(bar_avail_ts, a_ts)
        if prev_bar_ts_ms is not None:
            p_ts = _ensure_int(prev_bar_ts_ms, "prev_bar_ts_ms")
            if b_ts <= p_ts:
                ts_alerts.extend(["UNKNOWN_TIMESTAMP", "NON_MONOTONIC_TIMESTAMP"])
        if decision_ts_ms is not None:
            d_ts = _ensure_int(decision_ts_ms, "decision_ts_ms")
            if eff_arr_ts > d_ts:
                ts_alerts.extend(["UNKNOWN_TIMESTAMP", "UNARRIVED_FUTURE_BAR"])
            elif (d_ts - bar_avail_ts) > max_stale:
                ts_alerts.extend(["UNKNOWN_TIMESTAMP", "STALE_BAR_DATA"])

    if ts_alerts:
        dedup_ts_alerts = tuple(dict.fromkeys(ts_alerts + ["RISK_HALT"]))
        return VolRatchetDecision(
            execution_mode=EXECUTION_MODE,
            live_order_capable=LIVE_ORDER_CAPABLE,
            profile=profile,
            regime_label=regime_label,
            ratchet_state="UNKNOWN_TIMESTAMP_HALT",
            target_vol_ann=0.0,
            realized_vol_ann=rv,
            max_gross_leverage=0.0,
            leverage_scalar=0.0,
            risk_halt=True,
            hawkes_contagion_score=hawkes,
            vpin_toxicity=vpin,
            current_drawdown_pct=dd,
            estimated_net_sharpe=sr_est,
            full_kelly_vol_ann=full_kelly_v,
            half_kelly_vol_ann=half_kelly_v,
            kelly_fraction_used=0.0,
            variance_drag_ann=0.0,
            expected_alpha_geom_cagr=0.0,
            prob_dd_20pct=0.0,
            alerts=dedup_ts_alerts,
        )

    alerts: List[str] = []
    risk_halt = False

    # 1. Hard Drawdown Circuit Breaker at -20% (applies to DYNAMIC_RATCHET and protects static profiles)
    if dd <= HARD_CIRCUIT_BREAKER_DD + 1e-12:
        target_vol = RATCHET_HALT_VOL
        max_gross = RATCHET_HALT_MAX_GROSS
        risk_halt = True
        ratchet_state = "RISK_HALT_CIRCUIT_BREAKER"
        alerts.extend(["RISK_HALT", "HARD_DRAWDOWN_CIRCUIT_BREAKER"])
    elif profile != PROFILE_DYNAMIC_RATCHET:
        target_vol, max_gross = STATIC_PROFILE_SPECS[profile]
        ratchet_state = f"STATIC_{profile}"
    else:
        # DYNAMIC_RATCHET mode
        stress_triggered = (
            hawkes >= STRESS_HAWKES_MIN - 1e-12
            or vpin >= STRESS_VPIN_MIN - 1e-12
            or regime_label == REGIME_VOL_SHOCK_CASCADE
            or dd < STRESS_DD_MAX + 1e-12
        )
        clean_eligible = (
            regime_label in (REGIME_CALM_CARRY, REGIME_TRENDING_BREAKOUT)
            and hawkes < CLEAN_HAWKES_MAX
            and vpin < CLEAN_VPIN_MAX
            and dd > CLEAN_DD_MIN
        )

        if stress_triggered:
            # Immediate defensive clamp down to 10% - 12% vol and <= 1.5x gross
            s_hawkes = max(0.0, (hawkes - STRESS_HAWKES_MIN) / (1.0 - STRESS_HAWKES_MIN))
            s_vpin = max(0.0, (vpin - STRESS_VPIN_MIN) / (1.0 - STRESS_VPIN_MIN))
            s_dd = max(0.0, (-dd - abs(STRESS_DD_MAX)) / (abs(HARD_CIRCUIT_BREAKER_DD) - abs(STRESS_DD_MAX)))
            s_reg = 0.70 if regime_label == REGIME_VOL_SHOCK_CASCADE else 0.0
            severity = min(1.0, max(s_hawkes, s_vpin, s_dd, s_reg))

            target_vol = RATCHET_STRESS_VOL_MAX - (RATCHET_STRESS_VOL_MAX - RATCHET_STRESS_VOL_MIN) * severity
            target_vol = min(RATCHET_STRESS_VOL_MAX, max(RATCHET_STRESS_VOL_MIN, target_vol))
            max_gross = min(RATCHET_STRESS_MAX_GROSS, RATCHET_STRESS_MAX_GROSS - 0.35 * severity)
            ratchet_state = "STRESS_DEFENSIVE_CLAMP"
            alerts.append("STRESS_VOL_CLAMP")
        elif clean_eligible:
            # Smooth expansion into 48% - 52% vol ONLY in clean low-toxicity regimes
            c_h = (CLEAN_HAWKES_MAX - hawkes) / CLEAN_HAWKES_MAX
            c_v = (CLEAN_VPIN_MAX - vpin) / CLEAN_VPIN_MAX
            c_d = (abs(CLEAN_DD_MIN) + dd) / abs(CLEAN_DD_MIN)
            cleanliness = min(1.0, max(0.0, (c_h + c_v + c_d) / 3.0))
            regime_bonus = 0.005 if regime_label == REGIME_TRENDING_BREAKOUT else 0.0

            target_vol = RATCHET_CLEAN_VOL_MIN + 0.035 * cleanliness + regime_bonus
            target_vol = min(RATCHET_CLEAN_VOL_MAX, max(RATCHET_CLEAN_VOL_MIN, target_vol))
            max_gross = 4.50
            ratchet_state = "CLEAN_KELLY_EXPANSION"
        else:
            # Smooth transitional / choppy corridor in [0.16, 0.36]
            u_h = min(1.0, max(0.0, (hawkes - CLEAN_HAWKES_MAX) / (STRESS_HAWKES_MIN - CLEAN_HAWKES_MAX)))
            u_v = min(1.0, max(0.0, (vpin - CLEAN_VPIN_MAX) / (STRESS_VPIN_MIN - CLEAN_VPIN_MAX)))
            u_d = min(1.0, max(0.0, (-dd - abs(CLEAN_DD_MIN)) / (abs(STRESS_DD_MAX) - abs(CLEAN_DD_MIN))))
            u_reg = 0.45 if regime_label == REGIME_CHOPPY_MEAN_REVERT else 0.0
            caution = min(1.0, max(u_h, u_v, u_d, u_reg))

            target_vol = 0.36 - 0.20 * caution
            max_gross = 3.20 - 1.40 * caution
            ratchet_state = "TRANSITIONAL_MODERATE"

    leverage_scalar = min(max_gross, target_vol / max(rv, MIN_REALIZED_VOL_FLOOR))
    kelly_frac = (target_vol / full_kelly_v) if full_kelly_v > _EPS else 0.0
    var_drag = 0.5 * target_vol * target_vol
    exp_alpha_cagr = compute_continuous_geometric_cagr(sr_est, target_vol, 0.0)
    prob_dd20 = compute_kelly_drawdown_probability(sr_est, target_vol, 0.20)

    return VolRatchetDecision(
        execution_mode=EXECUTION_MODE,
        live_order_capable=LIVE_ORDER_CAPABLE,
        profile=profile,
        regime_label=regime_label,
        ratchet_state=ratchet_state,
        target_vol_ann=target_vol,
        realized_vol_ann=rv,
        max_gross_leverage=max_gross,
        leverage_scalar=leverage_scalar,
        risk_halt=risk_halt,
        hawkes_contagion_score=hawkes,
        vpin_toxicity=vpin,
        current_drawdown_pct=dd,
        estimated_net_sharpe=sr_est,
        full_kelly_vol_ann=full_kelly_v,
        half_kelly_vol_ann=half_kelly_v,
        kelly_fraction_used=kelly_frac,
        variance_drag_ann=var_drag,
        expected_alpha_geom_cagr=exp_alpha_cagr,
        prob_dd_20pct=prob_dd20,
        alerts=tuple(alerts),
    )


# ---------------------------------------------------------------------------
# Causal Multi-Regime Market Bar Contract & Synthetic Panel Generator
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class CausalMarketBar:
    """One closed daily market bar with open-labelled UTC timestamp and causal indicators."""

    bar_ts_ms: int
    bar_duration_ms: int
    arrival_ts_ms: int
    base_alpha_return: float
    base_alpha_turnover: float
    realized_vol_ann: float
    hawkes_contagion_score: float
    vpin_toxicity: float
    regime_label: str
    susde_peg: float = 1.0000
    wsteth_peg: float = 1.0000
    tbill_peg: float = 1.0000
    usdc_peg: float = 1.0000
    susde_apy: float = 0.110
    tbill_apy: float = 0.045
    wsteth_staking_apy: float = 0.034
    wsteth_hedge_funding_apy: float = 0.012
    borrow_spread_apy: float = 0.015

    def __post_init__(self) -> None:
        _ensure_int(self.bar_ts_ms, "bar_ts_ms")
        dur = _ensure_int(self.bar_duration_ms, "bar_duration_ms")
        if dur <= 0:
            raise ValueError(f"bar_duration_ms must be > 0, got {dur}")
        _ensure_int(self.arrival_ts_ms, "arrival_ts_ms")
        _ensure_finite_float(self.base_alpha_return, "base_alpha_return")
        _ensure_non_negative_float(self.base_alpha_turnover, "base_alpha_turnover")
        _ensure_positive_float(self.realized_vol_ann, "realized_vol_ann")
        _ensure_unit_interval(self.hawkes_contagion_score, "hawkes_contagion_score")
        _ensure_unit_interval(self.vpin_toxicity, "vpin_toxicity")
        if self.regime_label not in SUPPORTED_REGIMES:
            raise ValueError(f"Unsupported regime_label {self.regime_label!r}")
        _ensure_positive_float(self.susde_peg, "susde_peg")
        _ensure_positive_float(self.wsteth_peg, "wsteth_peg")
        _ensure_positive_float(self.tbill_peg, "tbill_peg")
        _ensure_positive_float(self.usdc_peg, "usdc_peg")
        _ensure_finite_float(self.susde_apy, "susde_apy")
        _ensure_finite_float(self.tbill_apy, "tbill_apy")
        _ensure_finite_float(self.wsteth_staking_apy, "wsteth_staking_apy")
        _ensure_finite_float(self.wsteth_hedge_funding_apy, "wsteth_hedge_funding_apy")
        _ensure_non_negative_float(self.borrow_spread_apy, "borrow_spread_apy")


@dataclass(frozen=True)
class RecyclerSimConfig:
    """Configuration for multi-profile recycled-capital causal simulation."""

    starting_capital_usd: float = DEFAULT_STARTING_CAPITAL_USD
    cost_mult: float = 1.0
    half_spread_bp: float = DEFAULT_HALF_SPREAD_BP
    venue_fee_bp: float = DEFAULT_VENUE_FEE_BP
    base_slippage_bp: float = DEFAULT_BASE_SLIPPAGE_BP
    depeg_exit_slippage_bp: float = DEFAULT_DEPEG_EXIT_SLIPPAGE_BP
    delta_neutral_share: float = 0.65
    net_margin_factor: float = DEFAULT_NET_MARGIN_FACTOR
    base_initial_margin_rate: float = 0.20
    base_maint_margin_rate: float = 0.10
    min_maint_margin_buffer: float = MIN_MAINT_MARGIN_BUFFER
    max_single_venue_share: float = MAX_SINGLE_VENUE_CONCENTRATION
    rebalance_deadband_lev: float = 0.15
    max_staleness_ms: int = DEFAULT_MAX_STALENESS_MS
    venue_weights: Mapping[str, float] = field(
        default_factory=lambda: {
            "hyperliquid": 0.30,
            "binance": 0.25,
            "okx": 0.25,
            "bybit": 0.20,
        }
    )

    def __post_init__(self) -> None:
        _ensure_positive_float(self.starting_capital_usd, "starting_capital_usd")
        cm = _ensure_non_negative_float(self.cost_mult, "cost_mult")
        if cm < 0.0:
            raise ValueError(f"cost_mult must be >= 0, got {cm}")
        _ensure_non_negative_float(self.half_spread_bp, "half_spread_bp")
        _ensure_non_negative_float(self.venue_fee_bp, "venue_fee_bp")
        _ensure_non_negative_float(self.base_slippage_bp, "base_slippage_bp")
        _ensure_non_negative_float(self.depeg_exit_slippage_bp, "depeg_exit_slippage_bp")
        _ensure_unit_interval(self.delta_neutral_share, "delta_neutral_share")
        nmf = _ensure_finite_float(self.net_margin_factor, "net_margin_factor")
        if not (MIN_NET_MARGIN_FACTOR <= nmf <= MAX_NET_MARGIN_FACTOR):
            raise ValueError(
                f"net_margin_factor ({nmf}) must lie in [{MIN_NET_MARGIN_FACTOR}, {MAX_NET_MARGIN_FACTOR}]"
            )
        im_r = _ensure_positive_float(self.base_initial_margin_rate, "base_initial_margin_rate")
        mm_r = _ensure_positive_float(self.base_maint_margin_rate, "base_maint_margin_rate")
        if im_r > 1.0 or mm_r > im_r:
            raise ValueError("Require 0 < base_maint_margin_rate <= base_initial_margin_rate <= 1.0")
        mb = _ensure_finite_float(self.min_maint_margin_buffer, "min_maint_margin_buffer")
        if not (MIN_MAINT_MARGIN_BUFFER <= mb < 1.0):
            raise ValueError(f"min_maint_margin_buffer must lie in [{MIN_MAINT_MARGIN_BUFFER}, 1.0)")
        vc = _ensure_finite_float(self.max_single_venue_share, "max_single_venue_share")
        if not (0.0 < vc <= MAX_SINGLE_VENUE_CONCENTRATION):
            raise ValueError(f"max_single_venue_share must lie in (0, {MAX_SINGLE_VENUE_CONCENTRATION}]")
        _ensure_non_negative_float(self.rebalance_deadband_lev, "rebalance_deadband_lev")
        if not self.venue_weights:
            raise ValueError("venue_weights must be non-empty")
        w_sum = 0.0
        seen_venues: set[str] = set()
        for vn, vw in self.venue_weights.items():
            if not isinstance(vn, str) or not vn.strip():
                raise ValueError(f"venue_weights key must be non-empty str, got {vn!r}")
            canon_vn = vn.strip().lower()
            if canon_vn in seen_venues:
                raise ValueError(
                    f"Duplicate canonical venue key in venue_weights: {vn!r} collides with {canon_vn!r}"
                )
            seen_venues.add(canon_vn)
            f_vw = _ensure_positive_float(vw, f"venue_weights[{vn!r}]")
            if f_vw > vc + 1e-9:
                raise ValueError(
                    f"venue_weights[{vn!r}] ({f_vw}) exceeds max_single_venue_share ({vc})"
                )
            w_sum += f_vw
        if abs(w_sum - 1.0) > 1e-6:
            raise ValueError(f"venue_weights must sum to 1.0, got {w_sum}")

    @property
    def base_oneway_cost_bp(self) -> float:
        return float(self.half_spread_bp + self.venue_fee_bp + self.base_slippage_bp)


def generate_synthetic_market_panel(
    n_days: int = 730,
    seed: int = 20261122,
) -> List[CausalMarketBar]:
    """Build deterministic realistic 2-year (730-day) multi-regime crypto panel.

    Calibrated to honest institutional base alpha (10%-vol diversified stack net
    Sharpe ~1.7-2.0, never inflated >= 3.0) with realistic vol clustering,
    contagion cascades (initial shock hit BEFORE ratchet can react, followed by
    aftershocks where causal Hawkes/VPIN clamp protects equity), and a transient
    sUSDe depeg episode exercising Layer 1's emergency rotation guard.
    """
    n = _ensure_int(n_days, "n_days")
    if n < 30:
        raise ValueError(f"n_days must be >= 30, got {n}")
    rng = random.Random(_ensure_int(seed, "seed"))

    base_open_ts = 1_735_689_600_000  # 2025-01-01T00:00:00Z
    bars: List[CausalMarketBar] = []
    hist_rets: List[float] = []

    # Define repeating annual multi-regime episodes across the horizon
    for t in range(n):
        day_in_year = t % 365

        # Determine true underlying market regime at bar t
        is_shock_leadin = day_in_year in (95, 225, 315)
        is_shock_core = (
            (96 <= day_in_year <= 104)
            or (226 <= day_in_year <= 236)
            or (316 <= day_in_year <= 324)
        )
        is_trending = (
            (35 <= day_in_year <= 74)
            or (150 <= day_in_year <= 189)
            or (265 <= day_in_year <= 294)
        )
        is_choppy = (
            (75 <= day_in_year <= 94)
            or (105 <= day_in_year <= 129)
            or (190 <= day_in_year <= 224)
            or (237 <= day_in_year <= 254)
            or (295 <= day_in_year <= 314)
        )

        # Base 10%-vol diversified APEX stack daily return (honest net Sharpe ~1.7-2.2, never >= 3.0)
        if is_shock_leadin:
            # First day of sudden shock: hits BEFORE Hawkes/VPIN were elevated on t-1,
            # then spikes Hawkes & VPIN at bar t close (zero clairvoyance!)
            r_base = -0.0110 + rng.gauss(0.0, 0.0040)
            hawkes = min(0.95, 0.72 + rng.uniform(0.0, 0.14))
            vpin = min(0.95, 0.74 + rng.uniform(0.0, 0.14))
            regime = REGIME_VOL_SHOCK_CASCADE
            turn = 0.080
            borrow_apy = 0.028
        elif is_shock_core:
            # Multi-day liquidation cascade & aftershocks: negative drift, 2.3x vol
            r_base = -0.0020 + rng.gauss(0.0, 0.0108)
            hawkes = min(0.98, 0.76 + rng.uniform(-0.04, 0.18))
            vpin = min(0.98, 0.78 + rng.uniform(-0.04, 0.16))
            regime = REGIME_VOL_SHOCK_CASCADE
            turn = 0.085
            borrow_apy = 0.032
        elif is_trending:
            # Clean trending breakout regime
            r_base = 0.00122 + rng.gauss(0.0, 0.0048)
            hawkes = 0.12 + rng.uniform(0.0, 0.13)
            vpin = 0.20 + rng.uniform(0.0, 0.18)
            regime = REGIME_TRENDING_BREAKOUT
            turn = 0.042
            borrow_apy = 0.012
        elif is_choppy:
            # Choppy mean-reversion / transitional regime
            r_base = 0.00028 + rng.gauss(0.0, 0.0054)
            hawkes = 0.34 + rng.uniform(0.0, 0.22)
            vpin = 0.46 + rng.uniform(0.0, 0.18)
            regime = REGIME_CHOPPY_MEAN_REVERT
            turn = 0.052
            borrow_apy = 0.016
        else:
            # Clean calm carry regime
            r_base = 0.00095 + rng.gauss(0.0, 0.0040)
            hawkes = 0.09 + rng.uniform(0.0, 0.14)
            vpin = 0.16 + rng.uniform(0.0, 0.19)
            regime = REGIME_CALM_CARRY
            turn = 0.032
            borrow_apy = 0.010

        hist_rets.append(r_base)
        # Strictly causal trailing 21-day EWMA/sample realized volatility of the base stack
        win = hist_rets[max(0, len(hist_rets) - 21) :]
        if len(win) >= 5:
            mu_w = math.fsum(win) / len(win)
            var_w = math.fsum((x - mu_w) ** 2 for x in win) / (len(win) - 1)
            rv_ann = max(0.06, min(0.45, math.sqrt(max(var_w, 1e-10)) * math.sqrt(DAYS_PER_YEAR)))
        else:
            rv_ann = 0.10

        # Realistic transient sUSDe depeg episode once per year during core cascade (days 229-231)
        if 229 <= day_in_year <= 231:
            susde_peg = 0.9815 if day_in_year == 230 else 0.9835
            susde_apy = 0.045
        elif is_shock_core:
            susde_peg = 0.9920
            susde_apy = 0.075
        else:
            susde_peg = 1.0000
            susde_apy = 0.115 if regime in (REGIME_CALM_CARRY, REGIME_TRENDING_BREAKOUT) else 0.090

        wsteth_peg = 0.9840 if is_shock_core else 1.0000
        tbill_peg = 1.0000
        usdc_peg = 1.0000
        tbill_apy = 0.045
        wsteth_staking = 0.034
        wsteth_hedge_fund = 0.024 if is_shock_core else 0.012

        open_ts = base_open_ts + t * MS_PER_DAY
        avail_ts = open_ts + MS_PER_DAY + 500  # 500ms causal arrival latency after UTC close

        bars.append(
            CausalMarketBar(
                bar_ts_ms=open_ts,
                bar_duration_ms=MS_PER_DAY,
                arrival_ts_ms=avail_ts,
                base_alpha_return=round(r_base, 8),
                base_alpha_turnover=round(turn, 6),
                realized_vol_ann=round(rv_ann, 6),
                hawkes_contagion_score=round(min(1.0, max(0.0, hawkes)), 6),
                vpin_toxicity=round(min(1.0, max(0.0, vpin)), 6),
                regime_label=regime,
                susde_peg=susde_peg,
                wsteth_peg=wsteth_peg,
                tbill_peg=tbill_peg,
                usdc_peg=usdc_peg,
                susde_apy=susde_apy,
                tbill_apy=tbill_apy,
                wsteth_staking_apy=wsteth_staking,
                wsteth_hedge_funding_apy=wsteth_hedge_fund,
                borrow_spread_apy=borrow_apy,
            )
        )

    return bars


# ---------------------------------------------------------------------------
# Pure-Stdlib Institutional Statistical Primitives (PSR / DSR / Tail / PBO)
# ---------------------------------------------------------------------------
def _sample_mean_std(values: Sequence[float]) -> Tuple[float, float]:
    n = len(values)
    if n == 0:
        return 0.0, 0.0
    mu = math.fsum(values) / n
    if n < 2:
        return mu, 0.0
    var = math.fsum((x - mu) ** 2 for x in values) / (n - 1)
    return mu, math.sqrt(max(var, 0.0))


def _fisher_skew_kurt(values: Sequence[float], mean_v: float, std_v: float) -> Tuple[float, float]:
    n = len(values)
    if std_v <= _EPS or n < 3:
        return 0.0, 0.0
    zs = [(x - mean_v) / std_v for x in values]
    m3 = math.fsum(z * z * z for z in zs)
    skew = (n / ((n - 1.0) * (n - 2.0))) * m3
    kurt = 0.0
    if n >= 4:
        m4 = math.fsum((z * z) * (z * z) for z in zs)
        t1 = (n * (n + 1.0)) / ((n - 1.0) * (n - 2.0) * (n - 3.0)) * m4
        t2 = (3.0 * (n - 1.0) * (n - 1.0)) / ((n - 2.0) * (n - 3.0))
        kurt = t1 - t2
    return skew, kurt


def compute_psr_dsr(
    returns: Sequence[float],
    *,
    n_trials: int = FIRM_REGISTRY_TRIALS,
    firm_sr_sd: float = FIRM_SR_SD,
    periods_per_year: int = DAYS_PER_YEAR,
) -> Dict[str, float]:
    """Bailey & Lopez de Prado (2012, 2014) PSR & Deflated Sharpe Ratio (N=320, sd=0.91)."""
    n = len(returns)
    if n_trials <= 1 or firm_sr_sd <= 0.0:
        sr0_period = 0.0
    else:
        p1 = min(1.0 - 1e-15, max(1e-15, 1.0 - 1.0 / n_trials))
        p2 = min(1.0 - 1e-15, max(1e-15, 1.0 - 1.0 / (n_trials * math.e)))
        z1 = _STD_NORM.inv_cdf(p1)
        z2 = _STD_NORM.inv_cdf(p2)
        var_sr_period = (firm_sr_sd * firm_sr_sd) / float(periods_per_year)
        sr0_period = math.sqrt(var_sr_period) * ((1.0 - EULER_GAMMA) * z1 + EULER_GAMMA * z2)

    sr0_ann = sr0_period * math.sqrt(periods_per_year)
    mu, sd = _sample_mean_std(returns)
    if n < 10 or sd <= _EPS:
        return {
            "psr": 0.0,
            "dsr": 0.0,
            "expected_max_sharpe_ann": _clean_float(sr0_ann, 6),
        }

    sr_p = mu / sd
    skew, ex_kurt = _fisher_skew_kurt(returns, mu, sd)
    pearson_kurt = ex_kurt + 3.0
    denom_sq = max(1.0 - skew * sr_p + ((pearson_kurt - 1.0) / 4.0) * (sr_p * sr_p), 1e-12)
    scale = math.sqrt(n - 1.0) / math.sqrt(denom_sq)
    psr = _STD_NORM.cdf(sr_p * scale)
    dsr = _STD_NORM.cdf((sr_p - sr0_period) * scale)
    return {
        "psr": _clean_float(psr, 6),
        "dsr": _clean_float(dsr, 6),
        "expected_max_sharpe_ann": _clean_float(sr0_ann, 6),
    }


def compute_return_metrics(
    returns: Sequence[float],
    *,
    periods_per_year: int = DAYS_PER_YEAR,
    n_trials: int = FIRM_REGISTRY_TRIALS,
    firm_sr_sd: float = FIRM_SR_SD,
) -> Dict[str, Any]:
    """Compute honest institutional return, risk, drawdown, CVaR 99%, and DSR statistics."""
    n = len(returns)
    if n == 0:
        raise ValueError("returns must be non-empty")
    clean = [_ensure_finite_float(r, f"returns[{i}]") for i, r in enumerate(returns)]

    mu, sd = _sample_mean_std(clean)
    ann_ret = mu * periods_per_year
    ann_vol = sd * math.sqrt(periods_per_year)
    sharpe = (mu / sd) * math.sqrt(periods_per_year) if sd > _EPS else 0.0

    down_sq = math.fsum(r * r for r in clean if r < 0.0)
    down_dev = math.sqrt(down_sq / n)
    sortino = (mu / down_dev) * math.sqrt(periods_per_year) if down_dev > _EPS else (100.0 if mu > _EPS else 0.0)
    sortino = max(-100.0, min(100.0, sortino))

    eq = 1.0
    peak = 1.0
    max_dd = 0.0
    dd_sq_sum = 0.0
    for r in clean:
        eq = max(0.0, eq * (1.0 + r))
        if eq > peak:
            peak = eq
        dd = (peak - eq) / peak if peak > _EPS else 1.0
        dd = min(max(dd, 0.0), 1.0)
        if dd > max_dd:
            max_dd = dd
        dd_sq_sum += (dd * 100.0) ** 2

    years = n / float(periods_per_year)
    cagr = (math.exp(math.log(eq) / years) - 1.0) if eq > 0.0 else -1.0
    calmar = max(-100.0, min(100.0, cagr / max_dd)) if max_dd > 1e-12 else (100.0 if cagr > _EPS else 0.0)
    ulcer = math.sqrt(dd_sq_sum / n)

    sorted_losses = sorted(-r for r in clean)
    tail_mass = max(1, int(math.floor(0.01 * n)))
    cvar_99 = math.fsum(sorted_losses[-tail_mass:]) / tail_mass

    skew, ex_kurt = _fisher_skew_kurt(clean, mu, sd)
    dsr_stats = compute_psr_dsr(clean, n_trials=n_trials, firm_sr_sd=firm_sr_sd, periods_per_year=periods_per_year)
    theo_geom = compute_continuous_geometric_cagr(sharpe, ann_vol, 0.0)

    return {
        "n_bars": n,
        "cumulative_return": _clean_float(eq - 1.0, 6),
        "annualized_return": _clean_float(ann_ret, 6),
        "cagr": _clean_float(cagr, 6),
        "theoretical_geometric_cagr": _clean_float(theo_geom, 6),
        "annualized_vol": _clean_float(ann_vol, 6),
        "sharpe": _clean_float(sharpe, 6),
        "sortino": _clean_float(sortino, 6),
        "calmar": _clean_float(calmar, 6),
        "max_drawdown": _clean_float(max_dd, 6),
        "ulcer_index": _clean_float(ulcer, 6),
        "cvar_99": _clean_float(cvar_99, 6),
        "skewness": _clean_float(skew, 6),
        "excess_kurtosis": _clean_float(ex_kurt, 6),
        "psr": dsr_stats["psr"],
        "dsr": dsr_stats["dsr"],
        "expected_max_sharpe_ann": dsr_stats["expected_max_sharpe_ann"],
    }


def compute_pbo_cscv(
    candidate_returns: Mapping[str, Sequence[float]],
    n_blocks: int = 8,
) -> Dict[str, Any]:
    """Pure-stdlib CSCV Probability of Backtest Overfitting (Bailey et al. 2014)."""
    if n_blocks < 4 or n_blocks % 2 != 0:
        raise ValueError("n_blocks must be an even integer >= 4")
    names = sorted(candidate_returns.keys())
    m = len(names)
    if m < 2:
        raise ValueError("need at least 2 candidate return series for CSCV PBO")

    t_len = len(candidate_returns[names[0]])
    for nm in names:
        if len(candidate_returns[nm]) != t_len:
            raise ValueError("all candidate series must have equal length")
    block_len = t_len // n_blocks
    if block_len < 4:
        raise ValueError("series too short for requested n_blocks")

    usable_t = block_len * n_blocks
    blocks: List[List[List[float]]] = []
    for nm in names:
        seq = list(candidate_returns[nm][:usable_t])
        blocks.append([seq[b * block_len : (b + 1) * block_len] for b in range(n_blocks)])

    def _sr(vals: Sequence[float]) -> float:
        mu, sd = _sample_mean_std(vals)
        return (mu / sd) * math.sqrt(DAYS_PER_YEAR) if sd > _EPS else 0.0

    half = n_blocks // 2
    all_idx = set(range(n_blocks))
    logits: List[float] = []
    underperform = 0
    for train_combo in itertools.combinations(range(n_blocks), half):
        test_combo = sorted(all_idx - set(train_combo))
        is_srs: List[float] = []
        oos_srs: List[float] = []
        for idx in range(m):
            tr_v = [x for b in train_combo for x in blocks[idx][b]]
            te_v = [x for b in test_combo for x in blocks[idx][b]]
            is_srs.append(_sr(tr_v))
            oos_srs.append(_sr(te_v))
        best_is = max(range(m), key=lambda i: (is_srs[i], -i))
        best_oos = oos_srs[best_is]
        rank = 1 + sum(1 for v in oos_srs if v < best_oos)
        omega = min(max(rank / float(m + 1), 1e-6), 1.0 - 1e-6)
        logit = math.log(omega / (1.0 - omega))
        logits.append(logit)
        if logit <= 0.0:
            underperform += 1

    logits_sorted = sorted(logits)
    n_splits = len(logits)
    return {
        "pbo": _clean_float(underperform / float(max(n_splits, 1)), 4),
        "median_logit": _clean_float(logits_sorted[n_splits // 2] if n_splits else 0.0, 4),
        "n_blocks": int(n_blocks),
        "n_cscv_splits": int(n_splits),
        "candidate_count": int(m),
    }


# ---------------------------------------------------------------------------
# Full Multi-Profile Causal Recycled-Capital Simulator
# ---------------------------------------------------------------------------
def _build_multi_venue_legs(
    gross_notional_usd: float,
    cfg: RecyclerSimConfig,
) -> List[MarginLegSpec]:
    """Split proposed gross notional across venues (each <= 35%) into verified matched
    same-venue opposing delta-neutral pairs plus directional legs.
    """
    legs: List[MarginLegSpec] = []
    dn_frac = cfg.delta_neutral_share
    dir_frac = 1.0 - dn_frac
    same_venue_dn_specs = (
        ("SPOT_PERP_CARRY", "BTC"),
        ("LST_BASIS_HEDGE", "ETH"),
    )
    for idx, (venue, v_weight) in enumerate(sorted(cfg.venue_weights.items())):
        v_notional = gross_notional_usd * float(v_weight)
        acct = f"{venue}_unified"
        if dn_frac > 0.0 and v_notional > 0.0:
            pair_type, underlying = same_venue_dn_specs[idx % len(same_venue_dn_specs)]
            half_dn = 0.5 * v_notional * dn_frac
            legs.append(
                MarginLegSpec(
                    leg_id=f"{venue}_dn_long",
                    venue=venue,
                    notional_usd=half_dn,
                    is_delta_neutral_pair=True,
                    pair_type=pair_type,
                    base_initial_margin_rate=cfg.base_initial_margin_rate,
                    base_maint_margin_rate=cfg.base_maint_margin_rate,
                    net_margin_factor=cfg.net_margin_factor,
                    underlying=underlying,
                    side=1,
                    account=acct,
                    unified_margin_eligible=True,
                )
            )
            legs.append(
                MarginLegSpec(
                    leg_id=f"{venue}_dn_short",
                    venue=venue,
                    notional_usd=half_dn,
                    is_delta_neutral_pair=True,
                    pair_type=pair_type,
                    base_initial_margin_rate=cfg.base_initial_margin_rate,
                    base_maint_margin_rate=cfg.base_maint_margin_rate,
                    net_margin_factor=cfg.net_margin_factor,
                    underlying=underlying,
                    side=-1,
                    account=acct,
                    unified_margin_eligible=True,
                )
            )
        if dir_frac > 0.0 and v_notional > 0.0:
            legs.append(
                MarginLegSpec(
                    leg_id=f"{venue}_dir",
                    venue=venue,
                    notional_usd=v_notional * dir_frac,
                    is_delta_neutral_pair=False,
                    pair_type="DIRECTIONAL",
                    base_initial_margin_rate=cfg.base_initial_margin_rate,
                    base_maint_margin_rate=cfg.base_maint_margin_rate,
                    underlying="BTC",
                    side=1,
                    account=acct,
                    unified_margin_eligible=True,
                )
            )
    return legs


def _validate_market_bar_causal(
    bar: CausalMarketBar,
    *,
    decision_ts_ms: int,
    prev_bar_ts_ms: Optional[int],
    max_staleness_ms: int,
) -> Tuple[bool, Tuple[str, ...]]:
    """Fail-closed clock, arrival-latency, monotonicity, and finite-price gate BEFORE any PnL booking."""
    issues: List[str] = []
    if (
        isinstance(bar.bar_ts_ms, bool)
        or not isinstance(bar.bar_ts_ms, int)
        or bar.bar_ts_ms <= 0
        or isinstance(bar.bar_duration_ms, bool)
        or not isinstance(bar.bar_duration_ms, int)
        or bar.bar_duration_ms <= 0
        or isinstance(bar.arrival_ts_ms, bool)
        or not isinstance(bar.arrival_ts_ms, int)
        or bar.arrival_ts_ms <= 0
        or isinstance(decision_ts_ms, bool)
        or not isinstance(decision_ts_ms, int)
        or decision_ts_ms <= 0
    ):
        issues.append("UNKNOWN_TIMESTAMP")
        return False, tuple(issues)

    bar_avail_ts = bar.bar_ts_ms + bar.bar_duration_ms
    if bar.arrival_ts_ms < bar_avail_ts:
        issues.extend(["UNKNOWN_TIMESTAMP", "ARRIVAL_BEFORE_BAR_CLOSE"])
    if prev_bar_ts_ms is not None and bar.bar_ts_ms <= prev_bar_ts_ms:
        issues.extend(["UNKNOWN_TIMESTAMP", "NON_MONOTONIC_TIMESTAMP"])
    eff_arr_ts = max(bar_avail_ts, bar.arrival_ts_ms)
    if eff_arr_ts > decision_ts_ms:
        issues.extend(["UNKNOWN_TIMESTAMP", "UNARRIVED_FUTURE_BAR"])
    elif (decision_ts_ms - bar_avail_ts) > max_staleness_ms:
        issues.extend(["UNKNOWN_TIMESTAMP", "STALE_BAR_DATA"])

    # Verify finite prices/rates in case dataclass immutability was bypassed
    for val, positive_only in (
        (bar.base_alpha_return, False),
        (bar.base_alpha_turnover, False),
        (bar.realized_vol_ann, True),
        (bar.usdc_peg, True),
        (bar.tbill_peg, True),
        (bar.susde_peg, True),
        (bar.wsteth_peg, True),
        (bar.susde_apy, False),
        (bar.tbill_apy, False),
        (bar.wsteth_staking_apy, False),
        (bar.wsteth_hedge_funding_apy, False),
        (bar.borrow_spread_apy, False),
    ):
        if isinstance(val, bool) or val is None or not isinstance(val, (int, float, Decimal)):
            issues.append("INVALID_BAR_DATA")
            break
        fv = float(val)
        if not math.isfinite(fv) or (positive_only and fv <= 0.0):
            issues.append("INVALID_BAR_DATA")
            break
    if not issues and (float(bar.base_alpha_turnover) < 0.0 or float(bar.borrow_spread_apy) < 0.0):
        issues.append("INVALID_BAR_DATA")

    if issues:
        return False, tuple(dict.fromkeys(issues))
    return True, ()


def simulate_recycled_portfolio(
    bars: Sequence[CausalMarketBar],
    profile: str = PROFILE_DYNAMIC_RATCHET,
    *,
    cfg: Optional[RecyclerSimConfig] = None,
    collateral_allocations: Optional[Sequence[CollateralAllocation]] = None,
    decision_ts_series: Optional[Sequence[int]] = None,
    live: bool = False,
) -> Dict[str, Any]:
    """Run strictly causal bar-by-bar simulation integrating Layers 1 + 2 + 3.

    Exact Decimal (`ROUND_HALF_UP`) equity accounting guarantees cent-level
    conservation: `starting_capital + sum(daily_pnl_usd) == ending_equity_usd`.
    All bar clock, arrival-latency (`arrival_ts_ms <= decision_ts_ms`),
    monotonicity, staleness, and finite-price checks run BEFORE any mark-to-market,
    accrual, or PnL booking so unarrived/stale bars book EXACT $0.00 return and
    carry forward the last verified equity bit-for-bit unchanged.
    """
    _assert_paper_shadow_only(live)

    if profile not in SUPPORTED_PROFILES:
        raise ValueError(f"Unsupported profile {profile!r}; expected one of {SUPPORTED_PROFILES}")
    if not bars:
        raise ValueError("bars must be non-empty")
    if decision_ts_series is not None and len(decision_ts_series) != len(bars):
        raise ValueError("decision_ts_series length must match bars length")

    config = cfg or RecyclerSimConfig()
    allocs = tuple(DEFAULT_COLLATERAL_ALLOCATIONS if collateral_allocations is None else collateral_allocations)
    oneway_cost_rate = (config.base_oneway_cost_bp * 1e-4) * config.cost_mult

    start_eq_dec = _q_usd(_to_decimal(config.starting_capital_usd, "starting_capital_usd"))
    equity_dec = start_eq_dec
    peak_equity_dec = start_eq_dec

    # Track held positions decided strictly at close of bar t-1 (start flat on bar 0)
    held_leverage: float = 0.0
    prev_ratchet_state: Optional[str] = None
    held_collateral_pool: Optional[CollateralPoolReport] = None
    prev_bar_ts: Optional[int] = None

    equity_curve_usd: List[float] = []
    daily_pnl_usd_exact: List[str] = []
    gross_returns: List[float] = []
    net_returns: List[float] = []
    target_vol_series: List[float] = []
    leverage_series: List[float] = []
    margin_buffer_series: List[float] = []
    collateral_apy_series: List[float] = []
    ratchet_state_series: List[str] = []
    daily_turnover_series: List[float] = []
    stale_series: List[bool] = []

    depeg_guard_days = 0
    risk_halt_days = 0
    timestamp_halt_days = 0
    total_collateral_yield_dec = _DEC_ZERO
    total_execution_cost_dec = _DEC_ZERO
    total_depeg_loss_dec = _DEC_ZERO

    for t, bar in enumerate(bars):
        if not isinstance(bar, CausalMarketBar):
            raise ValueError(f"bars[{t}] must be a CausalMarketBar")
        dec_ts = _ensure_int(decision_ts_series[t], f"decision_ts_series[{t}]") if decision_ts_series is not None else int(bar.arrival_ts_ms)
        prev_eq_dec = equity_dec

        # 0. STRICT CAUSAL CLOCK & DATA GATE BEFORE ANY MARK-TO-MARKET, ACCRUAL, OR PNL BOOKING!
        bar_valid, _bar_issues = _validate_market_bar_causal(
            bar,
            decision_ts_ms=dec_ts,
            prev_bar_ts_ms=prev_bar_ts,
            max_staleness_ms=config.max_staleness_ms,
        )
        if not bar_valid:
            # Fail closed: book ZERO return/accrual/cost from unarrived/stale/invalid bar,
            # carry forward exact last verified equity & valuation unchanged!
            risk_halt_days += 1
            timestamp_halt_days += 1
            zero_pnl = _DEC_ZERO.quantize(_DEC_CENT)
            equity_curve_usd.append(float(prev_eq_dec))
            daily_pnl_usd_exact.append(str(zero_pnl))
            gross_returns.append(0.0)
            net_returns.append(0.0)
            target_vol_series.append(0.0)
            leverage_series.append(0.0)
            margin_buffer_series.append(1.0 if prev_eq_dec > _DEC_ZERO else 0.0)
            collateral_apy_series.append(0.0)
            ratchet_state_series.append("UNKNOWN_TIMESTAMP_HALT")
            daily_turnover_series.append(0.0)
            stale_series.append(True)
            held_leverage = 0.0
            prev_ratchet_state = "UNKNOWN_TIMESTAMP_HALT"
            continue

        # 1. Realize bar t collateral yield + depeg shock + alpha return on positions held from t-1
        if t > 0 and prev_eq_dec > _DEC_ZERO:
            # Evaluate collateral pool on bar t pegs/APYs to book exact daily yield & any depeg loss
            coll_eval_t = evaluate_collateral_pool(
                prev_eq_dec,
                allocs,
                peg_overrides={
                    ASSET_USDC_CASH: bar.usdc_peg,
                    ASSET_TBILL_TOKENIZED: bar.tbill_peg,
                    ASSET_SUSDE_DELTA_NEUTRAL: bar.susde_peg,
                    ASSET_WSTETH_HEDGED: bar.wsteth_peg,
                },
                apy_overrides={
                    ASSET_TBILL_TOKENIZED: bar.tbill_apy,
                    ASSET_SUSDE_DELTA_NEUTRAL: bar.susde_apy,
                    ASSET_WSTETH_HEDGED: bar.wsteth_staking_apy,
                },
                hedge_funding_overrides={
                    ASSET_WSTETH_HEDGED: bar.wsteth_hedge_funding_apy,
                },
                depeg_exit_slippage_bp=config.depeg_exit_slippage_bp * config.cost_mult,
                live=False,
            )
            if coll_eval_t.depeg_guard_triggered:
                depeg_guard_days += 1

            # Daily yield earned on pre-existing collateral pool held over bar t
            daily_yield_dec = _q_usd(
                held_collateral_pool.daily_accrued_yield_usd
                if held_collateral_pool is not None
                else coll_eval_t.daily_accrued_yield_usd
            )
            # Only charge depeg rotation loss if the pool actually held the depegged asset entering bar t
            if held_collateral_pool is not None and held_collateral_pool.depeg_guard_triggered and coll_eval_t.depeg_guard_triggered:
                # Already rotated to USDC on prior bar -> zero double-charging!
                bar_depeg_loss_dec = _DEC_ZERO.quantize(_DEC_CENT)
            else:
                bar_depeg_loss_dec = coll_eval_t.realized_depeg_loss_usd

            # Alpha sleeve P&L from held leverage decided at bar t-1
            alpha_gross_ret = held_leverage * bar.base_alpha_return
            alpha_gross_usd = _q_usd(prev_eq_dec * _to_decimal(alpha_gross_ret, "alpha_gross_ret"))

            # Ongoing strategy turnover cost + excess leverage borrow spread (no mid fills)
            ongoing_turn = held_leverage * bar.base_alpha_turnover
            ongoing_cost_ret = ongoing_turn * oneway_cost_rate
            borrow_cost_ret = max(0.0, held_leverage - 1.0) * (bar.borrow_spread_apy / float(DAYS_PER_YEAR)) * max(1.0, config.cost_mult)
            ongoing_cost_usd = _q_usd(prev_eq_dec * _to_decimal(ongoing_cost_ret + borrow_cost_ret, "ongoing_cost"))

            bar_gross_usd = daily_yield_dec + alpha_gross_usd
            pre_rebal_eq_dec = max(_DEC_ZERO.quantize(_DEC_CENT), prev_eq_dec + bar_gross_usd - bar_depeg_loss_dec - ongoing_cost_usd)
        else:
            coll_eval_t = evaluate_collateral_pool(
                max(prev_eq_dec, _DEC_CENT),
                allocs,
                peg_overrides={
                    ASSET_USDC_CASH: bar.usdc_peg,
                    ASSET_TBILL_TOKENIZED: bar.tbill_peg,
                    ASSET_SUSDE_DELTA_NEUTRAL: bar.susde_peg,
                    ASSET_WSTETH_HEDGED: bar.wsteth_peg,
                },
                apy_overrides={
                    ASSET_TBILL_TOKENIZED: bar.tbill_apy,
                    ASSET_SUSDE_DELTA_NEUTRAL: bar.susde_apy,
                    ASSET_WSTETH_HEDGED: bar.wsteth_staking_apy,
                },
                hedge_funding_overrides={
                    ASSET_WSTETH_HEDGED: bar.wsteth_hedge_funding_apy,
                },
                depeg_exit_slippage_bp=config.depeg_exit_slippage_bp * config.cost_mult,
                live=False,
            )
            daily_yield_dec = _DEC_ZERO.quantize(_DEC_CENT)
            bar_depeg_loss_dec = _DEC_ZERO.quantize(_DEC_CENT)
            bar_gross_usd = _DEC_ZERO.quantize(_DEC_CENT)
            ongoing_turn = 0.0
            ongoing_cost_usd = _DEC_ZERO.quantize(_DEC_CENT)
            pre_rebal_eq_dec = prev_eq_dec

        # Update causal peak & drawdown strictly using equity realized up to bar t
        if pre_rebal_eq_dec > peak_equity_dec:
            peak_equity_dec = pre_rebal_eq_dec
        dd_t = (
            float((pre_rebal_eq_dec - peak_equity_dec) / peak_equity_dec)
            if peak_equity_dec > _DEC_ZERO
            else -1.0
        )
        dd_t = min(0.0, max(-1.0, dd_t))

        # 2. Layer 3 causal vol-target ratchet using ONLY bar t & past drawdown
        ratchet = compute_dynamic_vol_target_causal(
            realized_vol_ann=bar.realized_vol_ann,
            hawkes_contagion_score=bar.hawkes_contagion_score,
            vpin_toxicity=bar.vpin_toxicity,
            current_drawdown_pct=dd_t,
            regime_label=bar.regime_label,
            profile=profile,
            bar_ts_ms=bar.bar_ts_ms,
            bar_duration_ms=bar.bar_duration_ms,
            arrival_ts_ms=bar.arrival_ts_ms,
            decision_ts_ms=dec_ts,
            prev_bar_ts_ms=prev_bar_ts,
            max_staleness_ms=config.max_staleness_ms,
            live=False,
        )
        if ratchet.risk_halt:
            risk_halt_days += 1
        if "UNKNOWN_TIMESTAMP" in ratchet.alerts:
            timestamp_halt_days += 1

        # 3. Layer 1 + Layer 2 venue-local margin sizing for bar t+1 (strict >= 30% buffer & <= 35% venue cap)
        if pre_rebal_eq_dec > _DEC_ZERO:
            next_coll = evaluate_collateral_pool(
                pre_rebal_eq_dec,
                allocs,
                peg_overrides={
                    ASSET_USDC_CASH: bar.usdc_peg,
                    ASSET_TBILL_TOKENIZED: bar.tbill_peg,
                    ASSET_SUSDE_DELTA_NEUTRAL: bar.susde_peg,
                    ASSET_WSTETH_HEDGED: bar.wsteth_peg,
                },
                apy_overrides={
                    ASSET_TBILL_TOKENIZED: bar.tbill_apy,
                    ASSET_SUSDE_DELTA_NEUTRAL: bar.susde_apy,
                    ASSET_WSTETH_HEDGED: bar.wsteth_staking_apy,
                },
                hedge_funding_overrides={
                    ASSET_WSTETH_HEDGED: bar.wsteth_hedge_funding_apy,
                },
                depeg_exit_slippage_bp=0.0,  # depeg loss already booked above
                live=False,
            )
            proposed_gross = float(pre_rebal_eq_dec) * ratchet.leverage_scalar
            legs = _build_multi_venue_legs(proposed_gross, config)
            venue_coll_t = _allocate_venue_collateral(next_coll.effective_margin_usd, config.venue_weights)
            pm_rep = compute_portfolio_margin_offset(
                next_coll.effective_margin_usd,
                legs,
                venue_collateral_usd=venue_coll_t,
                default_net_margin_factor=config.net_margin_factor,
                min_maint_margin_buffer=config.min_maint_margin_buffer,
                max_single_venue_share=config.max_single_venue_share,
                auto_scale_to_limits=True,
                live=False,
            )
            next_leverage = float(pm_rep.approved_gross_notional_usd / pre_rebal_eq_dec)
            # Asymmetric anti-churn deadband (GROUND_TRUTH §4):
            # - Risk reductions (next_leverage < held_leverage) ALWAYS execute immediately with ZERO deadband!
            # - Small upward/sideways noise within deadband inside the same ratchet state holds steady.
            if (
                prev_ratchet_state == ratchet.ratchet_state
                and next_leverage > held_leverage
                and (next_leverage - held_leverage) < config.rebalance_deadband_lev
                and held_leverage > 0.0
            ):
                next_leverage = held_leverage
            buf_t = pm_rep.margin_buffer_ratio
            coll_apy_t = next_coll.weighted_net_apy
        else:
            next_coll = coll_eval_t
            next_leverage = 0.0
            buf_t = 0.0
            coll_apy_t = 0.0

        # 4. Book leverage-adjustment rebalance cost (no mid fills) at bar t close
        rebal_turn = abs(next_leverage - held_leverage)
        rebal_cost_usd = _q_usd(pre_rebal_eq_dec * _to_decimal(rebal_turn * oneway_cost_rate, "rebal_cost"))
        equity_dec = max(_DEC_ZERO.quantize(_DEC_CENT), _q_usd(pre_rebal_eq_dec - rebal_cost_usd))
        if equity_dec > peak_equity_dec:
            peak_equity_dec = equity_dec

        total_bar_cost_dec = ongoing_cost_usd + rebal_cost_usd
        total_collateral_yield_dec += daily_yield_dec
        total_execution_cost_dec += total_bar_cost_dec
        total_depeg_loss_dec += bar_depeg_loss_dec

        bar_pnl_dec = _q_usd(equity_dec - prev_eq_dec)
        bar_net_ret = float(bar_pnl_dec / prev_eq_dec) if prev_eq_dec > _DEC_ZERO else 0.0
        bar_gross_ret = float(bar_gross_usd / prev_eq_dec) if prev_eq_dec > _DEC_ZERO else 0.0

        equity_curve_usd.append(float(equity_dec))
        daily_pnl_usd_exact.append(str(bar_pnl_dec))
        gross_returns.append(_clean_float(bar_gross_ret, 8))
        net_returns.append(_clean_float(bar_net_ret, 8))
        target_vol_series.append(_clean_float(ratchet.target_vol_ann, 6))
        leverage_series.append(_clean_float(next_leverage, 6))
        margin_buffer_series.append(_clean_float(buf_t, 6))
        collateral_apy_series.append(_clean_float(coll_apy_t, 6))
        ratchet_state_series.append(ratchet.ratchet_state)
        daily_turnover_series.append(_clean_float(ongoing_turn + rebal_turn, 6))
        stale_series.append(False)

        held_leverage = next_leverage
        prev_ratchet_state = ratchet.ratchet_state
        held_collateral_pool = next_coll
        prev_bar_ts = bar.bar_ts_ms

    # Exact Decimal conservation check
    reconstructed_end = _q_usd(start_eq_dec + sum((Decimal(x) for x in daily_pnl_usd_exact), _DEC_ZERO))
    conservation_diff_dec = _q_usd(equity_dec - reconstructed_end)

    gross_stats = compute_return_metrics(gross_returns)
    net_stats = compute_return_metrics(net_returns)

    # Exact 1-year (bar 364 = 365th day) and 2-year (bar 729 = 730th day) equity milestones
    eq_1yr = equity_curve_usd[364] if len(equity_curve_usd) >= 365 else equity_curve_usd[-1]
    eq_2yr = equity_curve_usd[729] if len(equity_curve_usd) >= 730 else equity_curve_usd[-1]

    avg_daily_turn = math.fsum(daily_turnover_series) / len(daily_turnover_series)
    avg_lev = math.fsum(leverage_series) / len(leverage_series)
    max_lev = max(leverage_series)
    min_buf = min(margin_buffer_series)
    avg_coll_apy = math.fsum(collateral_apy_series) / len(collateral_apy_series)

    return to_json_safe(
        {
            "execution_mode": EXECUTION_MODE,
            "live_order_capable": LIVE_ORDER_CAPABLE,
            "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
            "profile": profile,
            "cost_mult": _clean_float(config.cost_mult, 4),
            "starting_capital_usd": float(start_eq_dec),
            "starting_capital_usd_exact": str(start_eq_dec),
            "ending_equity_usd": float(equity_dec),
            "ending_equity_usd_exact": str(equity_dec),
            "equity_1yr_usd": _clean_float(eq_1yr, 2),
            "equity_2yr_usd": _clean_float(eq_2yr, 2),
            "equity_conservation_error_usd_exact": str(conservation_diff_dec),
            "total_collateral_yield_usd": float(_q_usd(total_collateral_yield_dec)),
            "total_execution_cost_usd": float(_q_usd(total_execution_cost_dec)),
            "total_depeg_loss_usd": float(_q_usd(total_depeg_loss_dec)),
            "gross_metrics": gross_stats,
            "net_metrics": net_stats,
            "avg_gross_leverage": _clean_float(avg_lev, 4),
            "max_gross_leverage": _clean_float(max_lev, 4),
            "min_margin_buffer": _clean_float(min_buf, 6),
            "avg_collateral_apy": _clean_float(avg_coll_apy, 6),
            "avg_daily_turnover": _clean_float(avg_daily_turn, 6),
            "annualized_turnover": _clean_float(avg_daily_turn * DAYS_PER_YEAR, 4),
            "depeg_guard_days": int(depeg_guard_days),
            "risk_halt_days": int(risk_halt_days),
            "timestamp_halt_days": int(timestamp_halt_days),
            "stale": bool(timestamp_halt_days > 0),
            "stale_bar_count": int(timestamp_halt_days),
            "stale_series": stale_series,
            "equity_curve_usd": equity_curve_usd,
            "daily_pnl_usd_exact": daily_pnl_usd_exact,
            "gross_returns": gross_returns,
            "net_returns": net_returns,
            "target_vol_series": target_vol_series,
            "leverage_series": leverage_series,
            "margin_buffer_series": margin_buffer_series,
            "ratchet_state_series": ratchet_state_series,
        }
    )


# ---------------------------------------------------------------------------
# Cost Stress Ladder (1.0x / 1.5x / 2.0x / 3.0x)
# ---------------------------------------------------------------------------
def run_cost_stress_ladder(
    bars: Sequence[CausalMarketBar],
    profile: str = PROFILE_DYNAMIC_RATCHET,
    *,
    starting_capital_usd: float = DEFAULT_STARTING_CAPITAL_USD,
    multipliers: Sequence[float] = DEFAULT_COST_MULTIPLIERS,
    base_cfg: Optional[RecyclerSimConfig] = None,
    live: bool = False,
) -> Dict[str, Any]:
    """Run execution cost multiplier stress ladder across 1.0x / 1.5x / 2.0x / 3.0x."""
    _assert_paper_shadow_only(live)
    sorted_mults = tuple(sorted(_ensure_non_negative_float(m, "cost_mult") for m in multipliers))
    if not sorted_mults:
        raise ValueError("multipliers must be non-empty")

    template = base_cfg or RecyclerSimConfig(starting_capital_usd=starting_capital_usd)
    rows: List[Dict[str, Any]] = []
    for mult in sorted_mults:
        c = RecyclerSimConfig(
            starting_capital_usd=template.starting_capital_usd,
            cost_mult=mult,
            half_spread_bp=template.half_spread_bp,
            venue_fee_bp=template.venue_fee_bp,
            base_slippage_bp=template.base_slippage_bp,
            depeg_exit_slippage_bp=template.depeg_exit_slippage_bp,
            delta_neutral_share=template.delta_neutral_share,
            net_margin_factor=template.net_margin_factor,
            base_initial_margin_rate=template.base_initial_margin_rate,
            base_maint_margin_rate=template.base_maint_margin_rate,
            min_maint_margin_buffer=template.min_maint_margin_buffer,
            max_single_venue_share=template.max_single_venue_share,
            rebalance_deadband_lev=template.rebalance_deadband_lev,
            max_staleness_ms=template.max_staleness_ms,
            venue_weights=dict(template.venue_weights),
        )
        sim = simulate_recycled_portfolio(bars, profile=profile, cfg=c, live=False)
        nm = sim["net_metrics"]
        rows.append(
            {
                "cost_multiplier": _clean_float(mult, 4),
                "effective_oneway_cost_bp": _clean_float(c.base_oneway_cost_bp * mult, 4),
                "ending_equity_usd": sim["ending_equity_usd"],
                "cagr": nm["cagr"],
                "annualized_return": nm["annualized_return"],
                "net_sharpe": nm["sharpe"],
                "max_drawdown": nm["max_drawdown"],
                "total_execution_cost_usd": sim["total_execution_cost_usd"],
                "passes_positive_return": bool(nm["cagr"] > 0.0),
            }
        )

    # Monotonicity check: non-increasing CAGR / ending equity as cost increases
    monotone = all(
        rows[i + 1]["cagr"] <= rows[i]["cagr"] + 1e-9
        and rows[i + 1]["ending_equity_usd"] <= rows[i]["ending_equity_usd"] + 0.01
        for i in range(len(rows) - 1)
    )
    return to_json_safe(
        {
            "profile": profile,
            "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
            "baseline_oneway_cost_bp": _clean_float(template.base_oneway_cost_bp, 4),
            "monotone_decay_verified": bool(monotone),
            "tiers": rows,
        }
    )


# ---------------------------------------------------------------------------
# Almgren-Chriss Square-Root AUM Capacity Scaling ($100k -> $250M)
# ---------------------------------------------------------------------------
def run_aum_capacity_ladder(
    net_returns: Sequence[float],
    *,
    annual_turnover: float,
    base_oneway_cost_bp: float = DEFAULT_HALF_SPREAD_BP + DEFAULT_VENUE_FEE_BP + DEFAULT_BASE_SLIPPAGE_BP,
    half_spread_bp: float = DEFAULT_HALF_SPREAD_BP,
    venue_fee_bp: float = DEFAULT_VENUE_FEE_BP,
    effective_adv_usd: float = DEFAULT_EFFECTIVE_ADV_USD,
    asset_daily_vol: float = DEFAULT_ASSET_DAILY_VOL,
    impact_y_temp: float = DEFAULT_IMPACT_Y_TEMP,
    impact_y_perm: float = DEFAULT_IMPACT_Y_PERM,
    aum_tiers_usd: Sequence[float] = DEFAULT_AUM_TIERS_USD,
    target_sharpe_breakeven: float = 1.0,
    live: bool = False,
) -> Dict[str, Any]:
    """Almgren-Chriss square-root temporary + permanent market impact across $100k -> $250M."""
    _assert_paper_shadow_only(live)

    clean = [_ensure_finite_float(r, f"net_returns[{i}]") for i, r in enumerate(net_returns)]
    if len(clean) < 2:
        raise ValueError("net_returns must have at least 2 observations")
    turn = _ensure_non_negative_float(annual_turnover, "annual_turnover")
    base_bp = _ensure_non_negative_float(base_oneway_cost_bp, "base_oneway_cost_bp")
    hspread = _ensure_non_negative_float(half_spread_bp, "half_spread_bp")
    vfee = _ensure_non_negative_float(venue_fee_bp, "venue_fee_bp")
    adv = _ensure_positive_float(effective_adv_usd, "effective_adv_usd")
    vol_d = _ensure_non_negative_float(asset_daily_vol, "asset_daily_vol")
    yt = _ensure_non_negative_float(impact_y_temp, "impact_y_temp")
    yp = _ensure_non_negative_float(impact_y_perm, "impact_y_perm")
    tgt_sr = _ensure_finite_float(target_sharpe_breakeven, "target_sharpe_breakeven")
    tiers = tuple(sorted(_ensure_positive_float(a, "aum_tier") for a in aum_tiers_usd))
    if not tiers:
        raise ValueError("aum_tiers_usd must be non-empty")

    # Reconstruct gross (pre-base-cost) annualized return & volatility
    daily_turn = turn / float(DAYS_PER_YEAR)
    base_bar_drag = daily_turn * (base_bp * 1e-4)
    gross_seq = [r + base_bar_drag for r in clean]
    mu_g, sd_r = _sample_mean_std(gross_seq)
    gross_ann_ret = mu_g * DAYS_PER_YEAR
    ann_vol = sd_r * math.sqrt(DAYS_PER_YEAR)

    fixed_drag_ann = turn * ((vfee + hspread) * 1e-4)
    mu_zero_impact = gross_ann_ret - fixed_drag_ann
    sr_zero_impact = (mu_zero_impact / ann_vol) if ann_vol > _EPS else 0.0
    y_total = yt + yp

    points: List[Dict[str, Any]] = []
    for aum in tiers:
        q_daily = aum * daily_turn
        pov = q_daily / adv
        sqrt_pov = math.sqrt(max(pov, 0.0))
        temp_bp = 10_000.0 * yt * vol_d * sqrt_pov
        perm_bp = 10_000.0 * yp * vol_d * sqrt_pov
        impact_bp = temp_bp + perm_bp + hspread
        total_bp = vfee + impact_bp
        ann_drag = turn * (total_bp * 1e-4)
        ann_net = gross_ann_ret - ann_drag
        net_sr = (ann_net / ann_vol) if ann_vol > _EPS else 0.0
        geom_cagr = compute_continuous_geometric_cagr(net_sr, ann_vol, 0.0) if ann_vol > _EPS else ann_net

        points.append(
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
                "net_cagr_est": _clean_float(geom_cagr, 6),
                "net_sharpe": _clean_float(net_sr, 6),
                "sharpe_decay": _clean_float(sr_zero_impact - net_sr, 6),
                "above_target_sharpe": bool(net_sr >= tgt_sr),
            }
        )

    def _solve_aum(sr_floor: float) -> float:
        if ann_vol <= _EPS or sr_zero_impact <= sr_floor:
            return 0.0
        impact_coeff = turn * y_total * vol_d
        if impact_coeff <= _EPS or daily_turn <= _EPS:
            return MAX_CAPACITY_AUM_USD
        ratio = ((sr_zero_impact - sr_floor) * ann_vol) / impact_coeff
        aum_star = (adv / daily_turn) * (ratio * ratio)
        if not math.isfinite(aum_star) or aum_star > MAX_CAPACITY_AUM_USD:
            return MAX_CAPACITY_AUM_USD
        return max(0.0, aum_star)

    breakeven_aum = _solve_aum(tgt_sr)
    zero_alpha_aum = _solve_aum(0.0)
    monotone = all(
        points[i + 1]["impact_bp"] >= points[i]["impact_bp"] - 1e-12
        and points[i + 1]["net_sharpe"] <= points[i]["net_sharpe"] + 1e-9
        for i in range(len(points) - 1)
    )

    return to_json_safe(
        {
            "effective_adv_usd": _clean_float(adv, 2),
            "annual_turnover": _clean_float(turn, 4),
            "impact_y_total": _clean_float(y_total, 4),
            "zero_impact_sharpe": _clean_float(sr_zero_impact, 6),
            "target_sharpe": _clean_float(tgt_sr, 4),
            "breakeven_aum_usd": _clean_float(breakeven_aum, 2),
            "zero_alpha_aum_usd": _clean_float(zero_alpha_aum, 2),
            "monotone_decay_verified": bool(monotone),
            "tiers": points,
        }
    )


# ---------------------------------------------------------------------------
# Purged Walk-Forward OOS Evaluator
# ---------------------------------------------------------------------------
def run_purged_walk_forward_oos(
    bars: Sequence[CausalMarketBar],
    profile: str = PROFILE_DYNAMIC_RATCHET,
    *,
    cfg: Optional[RecyclerSimConfig] = None,
    n_splits: int = 4,
    purge_bars: int = 5,
    embargo_bars: int = 5,
    min_train_bars: int = 120,
    live: bool = False,
) -> Dict[str, Any]:
    """Chronological Purged Walk-Forward OOS with explicit purge + embargo gaps."""
    _assert_paper_shadow_only(live)

    t_len = len(bars)
    if t_len < min_train_bars + n_splits * (purge_bars + 10):
        raise ValueError("Insufficient bars for purged walk-forward OOS evaluation")

    usable = t_len - min_train_bars
    stride = usable // n_splits
    if stride <= purge_bars + embargo_bars + 4:
        raise ValueError("Walk-forward stride too narrow for purge + embargo gaps")

    stitched_net: List[float] = []
    stitched_gross: List[float] = []
    folds: List[Dict[str, Any]] = []

    for fold in range(n_splits):
        train_end = min_train_bars + fold * stride - 1
        test_start = train_end + purge_bars + 1
        test_end = min(t_len - 1, test_start + (stride - purge_bars - embargo_bars) - 1)
        if test_start >= t_len - 1 or test_end <= test_start:
            break

        # Slice strictly [0 .. test_end] so future folds > test_end do not even exist in memory
        sub_bars = list(bars[: test_end + 1])
        sim = simulate_recycled_portfolio(sub_bars, profile=profile, cfg=cfg, live=False)
        fold_net = sim["net_returns"][test_start : test_end + 1]
        fold_gross = sim["gross_returns"][test_start : test_end + 1]
        stitched_net.extend(fold_net)
        stitched_gross.extend(fold_gross)

        f_stats = compute_return_metrics(fold_net)
        folds.append(
            {
                "fold": fold + 1,
                "train_range": [0, train_end],
                "purge_bars": int(purge_bars),
                "embargo_bars": int(embargo_bars),
                "test_range": [test_start, test_end],
                "test_bars": len(fold_net),
                "oos_net_sharpe": f_stats["sharpe"],
                "oos_cagr": f_stats["cagr"],
                "oos_max_drawdown": f_stats["max_drawdown"],
            }
        )

    return to_json_safe(
        {
            "profile": profile,
            "n_splits": len(folds),
            "purge_bars": int(purge_bars),
            "embargo_bars": int(embargo_bars),
            "total_oos_bars": len(stitched_net),
            "oos_net_metrics": compute_return_metrics(stitched_net),
            "oos_gross_metrics": compute_return_metrics(stitched_gross),
            "folds": folds,
        }
    )


# ---------------------------------------------------------------------------
# 7 Historical Crypto Crisis Stress Scenarios
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class CryptoCrisisScenario:
    crisis_code: str
    scenario_id: str
    label: str
    btc_shock: float
    base_alpha_shock: float
    basis_dislocation_bp: float
    counterparty_venue_loss: float
    adl_haircut: float
    vol_spike_mult: float
    hawkes_contagion: float
    vpin_toxicity: float
    usdc_peg: float
    tbill_peg: float
    susde_peg: float
    wsteth_peg: float
    stressed_mm_mult: float


SEVEN_CRYPTO_CRISES: Tuple[CryptoCrisisScenario, ...] = (
    CryptoCrisisScenario(
        crisis_code="2020-03",
        scenario_id="black_thursday_2020",
        label="COVID Liquidity Crash (2020-03)",
        btc_shock=-0.45,
        base_alpha_shock=-0.042,
        basis_dislocation_bp=320.0,
        counterparty_venue_loss=0.00,
        adl_haircut=0.05,
        vol_spike_mult=3.8,
        hawkes_contagion=0.92,
        vpin_toxicity=0.91,
        usdc_peg=1.000,
        tbill_peg=0.998,
        susde_peg=0.982,
        wsteth_peg=0.975,
        stressed_mm_mult=1.50,
    ),
    CryptoCrisisScenario(
        crisis_code="2021-05",
        scenario_id="may_2021_liquidation_crash",
        label="China Ban & Leverage Flush (2021-05)",
        btc_shock=-0.30,
        base_alpha_shock=-0.034,
        basis_dislocation_bp=240.0,
        counterparty_venue_loss=0.00,
        adl_haircut=0.05,
        vol_spike_mult=3.0,
        hawkes_contagion=0.85,
        vpin_toxicity=0.86,
        usdc_peg=1.000,
        tbill_peg=0.999,
        susde_peg=0.988,
        wsteth_peg=0.980,
        stressed_mm_mult=1.40,
    ),
    CryptoCrisisScenario(
        crisis_code="2022-05",
        scenario_id="luna_ust_contagion_2022",
        label="Terra/LUNA & 3AC Contagion (2022-05)",
        btc_shock=-0.35,
        base_alpha_shock=-0.038,
        basis_dislocation_bp=280.0,
        counterparty_venue_loss=0.05,
        adl_haircut=0.08,
        vol_spike_mult=3.2,
        hawkes_contagion=0.90,
        vpin_toxicity=0.89,
        usdc_peg=1.000,
        tbill_peg=0.999,
        susde_peg=0.960,  # triggers Layer 1 sUSDe depeg stop (< 0.985)
        wsteth_peg=0.955, # triggers Layer 1 wstETH depeg stop (< 0.970)
        stressed_mm_mult=1.45,
    ),
    CryptoCrisisScenario(
        crisis_code="2022-11",
        scenario_id="ftx_venue_insolvency_2022",
        label="FTX / Alameda Venue Insolvency (2022-11)",
        btc_shock=-0.25,
        base_alpha_shock=-0.028,
        basis_dislocation_bp=260.0,
        counterparty_venue_loss=0.25,  # bounded by <= 35% single-venue cap!
        adl_haircut=0.06,
        vol_spike_mult=2.6,
        hawkes_contagion=0.88,
        vpin_toxicity=0.84,
        usdc_peg=1.000,
        tbill_peg=0.999,
        susde_peg=0.978,  # triggers Layer 1 sUSDe depeg stop
        wsteth_peg=0.978,
        stressed_mm_mult=1.40,
    ),
    CryptoCrisisScenario(
        crisis_code="2023-03",
        scenario_id="usdc_depeg_2023",
        label="SVB / USDC Collateral Depeg (2023-03)",
        btc_shock=-0.12,
        base_alpha_shock=-0.019,
        basis_dislocation_bp=180.0,
        counterparty_venue_loss=0.00,
        adl_haircut=0.02,
        vol_spike_mult=2.2,
        hawkes_contagion=0.78,
        vpin_toxicity=0.79,
        usdc_peg=0.880,   # SVB weekend temporary USDC mark-down
        tbill_peg=0.998,
        susde_peg=0.975,  # triggers Layer 1 sUSDe depeg stop
        wsteth_peg=0.990,
        stressed_mm_mult=1.35,
    ),
    CryptoCrisisScenario(
        crisis_code="2024-08",
        scenario_id="yen_carry_shock_2024",
        label="BoJ Yen Carry Unwind (2024-08)",
        btc_shock=-0.18,
        base_alpha_shock=-0.025,
        basis_dislocation_bp=190.0,
        counterparty_venue_loss=0.00,
        adl_haircut=0.04,
        vol_spike_mult=2.5,
        hawkes_contagion=0.76,
        vpin_toxicity=0.77,
        usdc_peg=1.000,
        tbill_peg=1.000,
        susde_peg=0.992,
        wsteth_peg=0.988,
        stressed_mm_mult=1.30,
    ),
    CryptoCrisisScenario(
        crisis_code="2025-10",
        scenario_id="hl_adl_cascade_2025",
        label="Hyperliquid Thin-Book ADL Cascade (2025-10)",
        btc_shock=-0.22,
        base_alpha_shock=-0.032,
        basis_dislocation_bp=250.0,
        counterparty_venue_loss=0.00,
        adl_haircut=0.25,
        vol_spike_mult=2.9,
        hawkes_contagion=0.89,
        vpin_toxicity=0.93,
        usdc_peg=1.000,
        tbill_peg=0.999,
        susde_peg=0.983,  # triggers Layer 1 sUSDe depeg stop
        wsteth_peg=0.982,
        stressed_mm_mult=1.45,
    ),
)


def run_seven_crisis_stress(
    starting_capital_usd: float = DEFAULT_STARTING_CAPITAL_USD,
    profile: str = PROFILE_DYNAMIC_RATCHET,
    *,
    cfg: Optional[RecyclerSimConfig] = None,
    collateral_allocations: Optional[Sequence[CollateralAllocation]] = None,
    live: bool = False,
) -> Dict[str, Any]:
    """Replay all 7 historical crypto crises proving liquidation survival (`min_margin_buffer > 0`)."""
    _assert_paper_shadow_only(live)
    if profile not in SUPPORTED_PROFILES:
        raise ValueError(f"Unsupported profile {profile!r}")

    config = cfg or RecyclerSimConfig(starting_capital_usd=starting_capital_usd)
    allocs = tuple(DEFAULT_COLLATERAL_ALLOCATIONS if collateral_allocations is None else collateral_allocations)
    base_equity_dec = _q_usd(_to_decimal(starting_capital_usd, "starting_capital_usd"))
    base_equity_f = float(base_equity_dec)
    max_venue_w = max(config.venue_weights.values())

    scenario_rows: List[Dict[str, Any]] = []
    for sc in SEVEN_CRYPTO_CRISES:
        # 1. Layer 1 collateral evaluation under crisis pegs
        coll = evaluate_collateral_pool(
            base_equity_dec,
            allocs,
            peg_overrides={
                ASSET_USDC_CASH: sc.usdc_peg,
                ASSET_TBILL_TOKENIZED: sc.tbill_peg,
                ASSET_SUSDE_DELTA_NEUTRAL: sc.susde_peg,
                ASSET_WSTETH_HEDGED: sc.wsteth_peg,
            },
            depeg_exit_slippage_bp=config.depeg_exit_slippage_bp * 2.0,  # 2x stressed exit slippage
            live=False,
        )

        # 2. Layer 3 vol-target controller under crisis Hawkes/VPIN/cascade regime
        stressed_rv = 0.10 * sc.vol_spike_mult
        ratchet = compute_dynamic_vol_target_causal(
            realized_vol_ann=0.12,  # pre-crisis trailing vol entering the shock
            hawkes_contagion_score=sc.hawkes_contagion,
            vpin_toxicity=sc.vpin_toxicity,
            current_drawdown_pct=-0.04,
            regime_label=REGIME_VOL_SHOCK_CASCADE,
            profile=profile,
            live=False,
        )

        # In crisis, DYNAMIC_RATCHET clamps immediately to <= 1.5x gross (10%-12% vol);
        # static profiles enter at their full nominal target leverage
        eff_lev = ratchet.leverage_scalar
        gross_notional = base_equity_f * eff_lev

        # 3. Compute exact crisis shock losses: alpha shock + basis dislocation + ADL + counterparty (capped by venue share) + collateral depeg
        alpha_loss = gross_notional * abs(sc.base_alpha_shock)
        basis_loss = gross_notional * config.delta_neutral_share * (sc.basis_dislocation_bp * 1e-4)
        adl_loss = gross_notional * config.delta_neutral_share * (sc.adl_haircut * 0.08)
        # Single-venue insolvency affects ONLY the fraction of equity parked on the largest single venue (<= 35%)
        cp_loss = base_equity_f * max_venue_w * sc.counterparty_venue_loss
        depeg_loss = float(coll.realized_depeg_loss_usd)

        total_shock_loss = alpha_loss + basis_loss + adl_loss + cp_loss + depeg_loss
        post_equity = max(0.0, base_equity_f - total_shock_loss)
        dd_pct = min(1.0, total_shock_loss / base_equity_f)

        # Post-shock effective collateral (preserving Layer 1 haircut & USDC temporary mark-down)
        eff_margin_ratio = float(coll.effective_margin_usd / coll.net_pool_equity_usd) if coll.net_pool_equity_usd > _DEC_ZERO else 0.0
        post_eff_margin = post_equity * eff_margin_ratio

        # Stressed maintenance margin under crisis margin expansion (stressed_mm_mult)
        legs = _build_multi_venue_legs(gross_notional, config)
        post_eff_dec = _q_usd(_to_decimal(max(post_eff_margin, 0.0), "post_eff_margin"))
        venue_coll_sc = _allocate_venue_collateral(post_eff_dec, config.venue_weights)
        pm = compute_portfolio_margin_offset(
            post_eff_dec,
            legs,
            venue_collateral_usd=venue_coll_sc,
            default_net_margin_factor=config.net_margin_factor,
            min_maint_margin_buffer=config.min_maint_margin_buffer,
            max_single_venue_share=config.max_single_venue_share,
            auto_scale_to_limits=False,  # measure raw pre-liquidation margin buffer honestly!
            live=False,
        )
        stressed_mm = float(pm.net_maint_margin_usd) * sc.stressed_mm_mult
        post_margin_buffer = (post_eff_margin - stressed_mm) / post_eff_margin if post_eff_margin > _EPS else -1.0
        liquidated = bool(post_margin_buffer <= 0.0 or post_equity <= 0.0)

        scenario_rows.append(
            {
                "crisis_code": sc.crisis_code,
                "scenario_id": sc.scenario_id,
                "label": sc.label,
                "target_vol_ann": _clean_float(ratchet.target_vol_ann, 4),
                "effective_gross_leverage": _clean_float(eff_lev, 4),
                "stressed_realized_vol_ann": _clean_float(stressed_rv, 4),
                "depeg_guard_triggered": bool(coll.depeg_guard_triggered),
                "shock_loss_usd": _clean_float(total_shock_loss, 2),
                "stress_drawdown_pct": _clean_float(dd_pct, 6),
                "post_shock_equity_usd": _clean_float(post_equity, 2),
                "post_shock_effective_margin_usd": _clean_float(post_eff_margin, 2),
                "stressed_maint_margin_usd": _clean_float(stressed_mm, 2),
                "post_shock_margin_buffer": _clean_float(post_margin_buffer, 6),
                "liquidated": liquidated,
                "survived": not liquidated,
            }
        )

    min_buf = min(r["post_shock_margin_buffer"] for r in scenario_rows)
    worst_dd = max(r["stress_drawdown_pct"] for r in scenario_rows)
    survived_count = sum(1 for r in scenario_rows if r["survived"])

    return to_json_safe(
        {
            "profile": profile,
            "scenario_count": len(scenario_rows),
            "survived_count": int(survived_count),
            "all_crises_survived": bool(survived_count == len(scenario_rows)),
            "min_margin_buffer": _clean_float(min_buf, 6),
            "worst_crisis_drawdown": _clean_float(worst_dd, 6),
            "scenarios": scenario_rows,
        }
    )


# ---------------------------------------------------------------------------
# Automated Lookahead Shuffling Proof (Bit-for-Bit Prefix Invariance)
# ---------------------------------------------------------------------------
def run_lookahead_shuffling_proof(
    bars: Sequence[CausalMarketBar],
    profile: str = PROFILE_DYNAMIC_RATCHET,
    *,
    cfg: Optional[RecyclerSimConfig] = None,
    cutoff_idx: Optional[int] = None,
    seed: int = 20261122,
    live: bool = False,
) -> Dict[str, Any]:
    """Mutate & shuffle all future bars > cutoff_idx; prove bit-for-bit prefix invariance <= cutoff_idx."""
    _assert_paper_shadow_only(live)

    t_len = len(bars)
    if t_len < 20:
        raise ValueError("Need at least 20 bars for lookahead shuffling proof")
    cut = (t_len // 2) if cutoff_idx is None else _ensure_int(cutoff_idx, "cutoff_idx")
    if not (2 <= cut < t_len - 1):
        raise ValueError(f"cutoff_idx must lie in [2, {t_len - 2}], got {cut}")

    base = simulate_recycled_portfolio(bars, profile=profile, cfg=cfg, live=False)

    rng = random.Random(seed)
    tail = list(bars[cut + 1 :])
    rng.shuffle(tail)
    mutated_bars: List[CausalMarketBar] = list(bars[: cut + 1])
    for idx, orig_pos in enumerate(range(cut + 1, t_len)):
        orig = bars[orig_pos]
        shuf = tail[idx]
        mutated_bars.append(
            CausalMarketBar(
                bar_ts_ms=orig.bar_ts_ms,
                bar_duration_ms=orig.bar_duration_ms,
                arrival_ts_ms=orig.arrival_ts_ms,
                base_alpha_return=round(shuf.base_alpha_return * rng.uniform(-2.5, 2.5) + rng.gauss(0.0, 0.015), 8),
                base_alpha_turnover=round(rng.uniform(0.02, 0.30), 6),
                realized_vol_ann=round(rng.uniform(0.05, 0.85), 6),
                hawkes_contagion_score=round(rng.uniform(0.0, 1.0), 6),
                vpin_toxicity=round(rng.uniform(0.0, 1.0), 6),
                regime_label=rng.choice(SUPPORTED_REGIMES),
                susde_peg=round(rng.uniform(0.95, 1.00), 4),
                wsteth_peg=round(rng.uniform(0.95, 1.00), 4),
                tbill_peg=round(rng.uniform(0.99, 1.00), 4),
                usdc_peg=round(rng.uniform(0.96, 1.00), 4),
                susde_apy=round(rng.uniform(0.01, 0.25), 4),
                tbill_apy=round(rng.uniform(0.02, 0.06), 4),
                wsteth_staking_apy=round(rng.uniform(0.02, 0.05), 4),
                wsteth_hedge_funding_apy=round(rng.uniform(-0.02, 0.06), 4),
                borrow_spread_apy=round(rng.uniform(0.005, 0.08), 4),
            )
        )

    mut = simulate_recycled_portfolio(mutated_bars, profile=profile, cfg=cfg, live=False)

    eq_mismatches = sum(1 for t in range(cut + 1) if base["equity_curve_usd"][t] != mut["equity_curve_usd"][t])
    ret_mismatches = sum(1 for t in range(cut + 1) if base["net_returns"][t] != mut["net_returns"][t])
    vol_mismatches = sum(1 for t in range(cut + 1) if base["target_vol_series"][t] != mut["target_vol_series"][t])
    lev_mismatches = sum(1 for t in range(cut + 1) if base["leverage_series"][t] != mut["leverage_series"][t])
    buf_mismatches = sum(1 for t in range(cut + 1) if base["margin_buffer_series"][t] != mut["margin_buffer_series"][t])
    total_mismatches = eq_mismatches + ret_mismatches + vol_mismatches + lev_mismatches + buf_mismatches

    prefix_hash = hashlib.sha256(
        dumps_strict_json(
            {
                "equity": base["equity_curve_usd"][: cut + 1],
                "net_returns": base["net_returns"][: cut + 1],
                "target_vol": base["target_vol_series"][: cut + 1],
                "leverage": base["leverage_series"][: cut + 1],
                "buffer": base["margin_buffer_series"][: cut + 1],
            }
        ).encode("utf-8")
    ).hexdigest()[:16]

    return to_json_safe(
        {
            "passed": bool(total_mismatches == 0),
            "profile": profile,
            "cutoff_idx": int(cut),
            "checked_prefix_bars": int(cut + 1),
            "equity_mismatches": int(eq_mismatches),
            "return_mismatches": int(ret_mismatches),
            "target_vol_mismatches": int(vol_mismatches),
            "leverage_mismatches": int(lev_mismatches),
            "buffer_mismatches": int(buf_mismatches),
            "prefix_sha256_16": prefix_hash,
        }
    )


# ---------------------------------------------------------------------------
# APEX Terminal Telemetry Summary Builder (Strict RFC-8259 JSON)
# ---------------------------------------------------------------------------
def build_recycler_summary(
    starting_capital_usd: float = DEFAULT_STARTING_CAPITAL_USD,
    *,
    n_days: int = 730,
    seed: int = 20261122,
    bars: Optional[Sequence[CausalMarketBar]] = None,
    live: bool = False,
) -> Dict[str, Any]:
    """Build complete, secret-free, RFC-8259 JSON telemetry payload for APEX Terminal."""
    _assert_paper_shadow_only(live)
    start_cap = _ensure_positive_float(starting_capital_usd, "starting_capital_usd")

    panel = list(bars) if bars is not None else generate_synthetic_market_panel(n_days=n_days, seed=seed)
    base_cfg = RecyclerSimConfig(starting_capital_usd=start_cap)

    # Layer 1 snapshot on starting capital
    coll_snapshot = evaluate_collateral_pool(start_cap, DEFAULT_COLLATERAL_ALLOCATIONS, live=False)

    # Layer 2 snapshot at 3.5x gross recycled notional across 4 venues (each <= 35%)
    sample_legs = _build_multi_venue_legs(start_cap * 3.5, base_cfg)
    sample_venue_coll = _allocate_venue_collateral(coll_snapshot.effective_margin_usd, base_cfg.venue_weights)
    pm_snapshot = compute_portfolio_margin_offset(
        coll_snapshot.effective_margin_usd,
        sample_legs,
        venue_collateral_usd=sample_venue_coll,
        default_net_margin_factor=base_cfg.net_margin_factor,
        min_maint_margin_buffer=base_cfg.min_maint_margin_buffer,
        max_single_venue_share=base_cfg.max_single_venue_share,
        auto_scale_to_limits=True,
        live=False,
    )

    # Layer 3 + full 2-year simulation across ALL 5 vol profiles
    profiles_summary: Dict[str, Dict[str, Any]] = {}
    candidate_net_returns: Dict[str, List[float]] = {}
    ratchet_sim: Optional[Dict[str, Any]] = None

    for prof in SUPPORTED_PROFILES:
        sim = simulate_recycled_portfolio(panel, profile=prof, cfg=base_cfg, live=False)
        crisis = run_seven_crisis_stress(start_cap, profile=prof, cfg=base_cfg, live=False)
        nm = sim["net_metrics"]
        gm = sim["gross_metrics"]
        candidate_net_returns[prof] = list(sim["net_returns"])
        if prof == PROFILE_DYNAMIC_RATCHET:
            ratchet_sim = sim

        profiles_summary[prof] = {
            "profile": prof,
            "starting_capital_usd": sim["starting_capital_usd"],
            "equity_1yr_usd": sim["equity_1yr_usd"],
            "equity_2yr_usd": sim["equity_2yr_usd"],
            "ending_equity_usd": sim["ending_equity_usd"],
            "ending_equity_usd_exact": sim["ending_equity_usd_exact"],
            "equity_conservation_error_usd_exact": sim["equity_conservation_error_usd_exact"],
            "gross_sharpe": gm["sharpe"],
            "net_sharpe": nm["sharpe"],
            "cagr": nm["cagr"],
            "theoretical_geometric_cagr": nm["theoretical_geometric_cagr"],
            "annualized_vol": nm["annualized_vol"],
            "max_drawdown": nm["max_drawdown"],
            "calmar": nm["calmar"],
            "sortino": nm["sortino"],
            "cvar_99": nm["cvar_99"],
            "psr": nm["psr"],
            "dsr": nm["dsr"],
            "expected_max_sharpe_ann": nm["expected_max_sharpe_ann"],
            "avg_gross_leverage": sim["avg_gross_leverage"],
            "max_gross_leverage": sim["max_gross_leverage"],
            "min_margin_buffer": sim["min_margin_buffer"],
            "avg_collateral_apy": sim["avg_collateral_apy"],
            "annualized_turnover": sim["annualized_turnover"],
            "total_collateral_yield_usd": sim["total_collateral_yield_usd"],
            "total_execution_cost_usd": sim["total_execution_cost_usd"],
            "total_depeg_loss_usd": sim["total_depeg_loss_usd"],
            "depeg_guard_days": sim["depeg_guard_days"],
            "risk_halt_days": sim["risk_halt_days"],
            "crisis_survived_count": crisis["survived_count"],
            "crisis_all_survived": crisis["all_crises_survived"],
            "crisis_min_margin_buffer": crisis["min_margin_buffer"],
            "crisis_worst_drawdown": crisis["worst_crisis_drawdown"],
        }

    assert ratchet_sim is not None
    cost_stress = run_cost_stress_ladder(
        panel,
        profile=PROFILE_DYNAMIC_RATCHET,
        starting_capital_usd=start_cap,
        base_cfg=base_cfg,
        live=False,
    )
    aum_capacity = run_aum_capacity_ladder(
        ratchet_sim["net_returns"],
        annual_turnover=ratchet_sim["annualized_turnover"],
        base_oneway_cost_bp=base_cfg.base_oneway_cost_bp,
        half_spread_bp=base_cfg.half_spread_bp,
        venue_fee_bp=base_cfg.venue_fee_bp,
        live=False,
    )
    pwf_oos = run_purged_walk_forward_oos(
        panel,
        profile=PROFILE_DYNAMIC_RATCHET,
        cfg=base_cfg,
        live=False,
    )
    cscv_pbo = compute_pbo_cscv(candidate_net_returns, n_blocks=8)
    seven_crisis_ratchet = run_seven_crisis_stress(
        start_cap,
        profile=PROFILE_DYNAMIC_RATCHET,
        cfg=base_cfg,
        live=False,
    )
    lookahead_proof = run_lookahead_shuffling_proof(
        panel,
        profile=PROFILE_DYNAMIC_RATCHET,
        cfg=base_cfg,
        live=False,
    )

    payload: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "engine_id": "APEX_WAVE13_PORTFOLIO_MARGIN_RECYCLER",
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "candidate_status": CANDIDATE_STATUS,
        "advisory_only": ADVISORY_ONLY,
        "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
        "firm_registry_trials": FIRM_REGISTRY_TRIALS,
        "firm_sr_sd": FIRM_SR_SD,
        "horizon_days": len(panel),
        "starting_capital_usd": _clean_float(start_cap, 2),
        "layer1_collateral_pool": coll_snapshot.to_dict(),
        "layer2_portfolio_margin": pm_snapshot.to_dict(),
        "layer3_vol_profiles": profiles_summary,
        "cost_stress_ladder": cost_stress,
        "aum_capacity_scaling": aum_capacity,
        "purged_walk_forward_oos": pwf_oos,
        "cscv_pbo": cscv_pbo,
        "seven_crisis_stress": seven_crisis_ratchet,
        "lookahead_shuffling_proof": lookahead_proof,
        "disclosures": [
            "PAPER_SHADOW_ONLY: live_order_capable=False; passing live=True raises PermissionError.",
            "UNREGISTERED_RESEARCH_CANDIDATE: docs/HL_EDGE.md and apex/trials.py untouched.",
            "FEE_SCHEDULE_VERIFIED=False: base-tier exchange fee assumptions must be verified prior to live pilot.",
            "DSR is deflated against firm-wide REGISTRY_TRIALS=320 and FIRM_SR_SD=0.91.",
        ],
    }

    digest = hashlib.sha256(dumps_strict_json(payload).encode("utf-8")).hexdigest()
    payload["payload_sha256"] = digest
    # Verify strict RFC-8259 serialization with allow_nan=False before returning
    _ = dumps_strict_json(payload)
    return to_json_safe(payload)


# ---------------------------------------------------------------------------
# Wave 29-C: R1-R3 USD Box Rate Map Margin Recycling & 4x ATR + BTC-MA200/Box
# Regime Throttle (1.0 / 0.5 / 0.25 / 0.0 at >= 25% DD; reduce_only/HALT/FLATTEN exempt)
# ---------------------------------------------------------------------------
SCHEMA_VERSION_V2: str = "apex.wave29c.portfolio_margin_recycler.v2"

R1_MAX_BORROW_TO_EQUITY: Decimal = Decimal("0.50")
R1_AUTO_CUT_MIN_SPREAD_PCT: Decimal = Decimal("2.00")
R1_OFFSHORE_MAX_SHARE: Decimal = Decimal("0.25")
R1_MIN_COLLATERAL_COVERAGE: Decimal = Decimal("1.50")
R1_BOX_STRESS_CUT_BP: Decimal = Decimal("100")
R1_BOX_STRESS_CRISIS_BP: Decimal = Decimal("130")

REGIME_THROTTLE_DD_HALT: Decimal = Decimal("0.25")
REGIME_THROTTLE_CALM: Decimal = Decimal("1.00")
REGIME_THROTTLE_STRESS: Decimal = Decimal("0.50")
REGIME_THROTTLE_CRISIS: Decimal = Decimal("0.25")
REGIME_THROTTLE_HALT: Decimal = Decimal("0.00")

ATR4X_MULTIPLIER: Decimal = Decimal("4.0")
ATR4X_STOP_FLOOR: Decimal = Decimal("0.10")
ATR4X_STOP_CAP: Decimal = Decimal("0.50")

_RISK_REDUCTION_ACTIONS: frozenset[str] = frozenset({"HALT", "FLATTEN", "REDUCE_ONLY"})
_R1_CLOSED_FAILURE_FAMILIES: frozenset[str] = frozenset(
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
_R1_DRIFT_PROGRAM_ID: str = "dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH"
_R1_DRIFT_BLOCKLIST: frozenset[str] = frozenset(
    {
        "drift",
        "drift_v2",
        "driftv2",
        "drift-v2",
        "drift_protocol",
        "driftprotocol",
        _R1_DRIFT_PROGRAM_ID.lower(),
    }
)


def _r1_try_decimal(val: Any) -> Optional[Decimal]:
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
    return Decimal("0") if d == Decimal("0") else d


def _r1_q2_down(val: Decimal) -> Decimal:
    q = val.quantize(_DEC_CENT, rounding=ROUND_DOWN)
    return Decimal("0.00") if q == Decimal("0") else q


def _r1_q4(val: Decimal) -> Decimal:
    q = val.quantize(_DEC_Q4, rounding=ROUND_HALF_EVEN)
    return Decimal("0.0000") if q == Decimal("0") else q


def _r1_tokenize(text: str) -> List[str]:
    toks: List[str] = []
    buf: List[str] = []
    for ch in text.lower():
        if ch.isalnum():
            buf.append(ch)
        else:
            if buf:
                toks.append("".join(buf))
                buf.clear()
    if buf:
        toks.append("".join(buf))
    return toks


def _r1_const_eq(a: str, b: str) -> bool:
    if len(a) != len(b):
        return False
    acc = 0
    for x, y in zip(a, b):
        acc |= ord(x) ^ ord(y)
    return acc == 0


def _r1_is_drift_blocked(*values: Any) -> bool:
    for val in values:
        if isinstance(val, (list, tuple, set, frozenset)):
            if any(_r1_is_drift_blocked(x) for x in val):
                return True
            continue
        if not isinstance(val, str):
            continue
        low = val.strip().lower()
        if not low:
            continue
        if low in _R1_DRIFT_BLOCKLIST or _R1_DRIFT_PROGRAM_ID.lower() in low:
            return True
        toks = _r1_tokenize(low)
        if any(t in ("drift", "driftv2", "driftprotocol") for t in toks):
            return True
    return False


def _r1_match_closed_failure(*values: Any) -> Optional[str]:
    for val in values:
        if not isinstance(val, str):
            continue
        slug = "_".join(_r1_tokenize(val))
        if not slug:
            continue
        padded = f"_{slug}_"
        for fam in sorted(_R1_CLOSED_FAILURE_FAMILIES):
            if slug == fam or f"_{fam}_" in padded or slug.startswith(f"{fam}_") or slug.endswith(f"_{fam}"):
                return fam
            compact = fam.replace("_", "")
            if compact in slug.replace("_", "") and len(compact) >= 6:
                return fam
    return None


def compute_atr4x_stop_pct(atr_20: Any, close_price: Any) -> Decimal:
    """Exact Decimal 4x ATR(20)/close stop distance clamped to [10%, 50%].

    Fail-closed: NaN/Inf/bool/None/non-positive ATR or close falls back to the 10% floor
    and NEVER drops a protective exchange stop.
    """
    atr_d = _r1_try_decimal(atr_20)
    px_d = _r1_try_decimal(close_price)
    if atr_d is None or px_d is None or atr_d <= _DEC_ZERO or px_d <= _DEC_ZERO:
        return ATR4X_STOP_FLOOR
    try:
        ratio = atr_d / px_d
        if not ratio.is_finite() or ratio <= _DEC_ZERO:
            return ATR4X_STOP_FLOOR
        # Clamp before multiplying by 4.0 to prevent Decimal Overflow on huge inputs
        if ratio >= ATR4X_STOP_CAP / ATR4X_MULTIPLIER:
            return ATR4X_STOP_CAP
        dist = ATR4X_MULTIPLIER * ratio
        if dist < ATR4X_STOP_FLOOR:
            return ATR4X_STOP_FLOOR
        if dist > ATR4X_STOP_CAP:
            return ATR4X_STOP_CAP
        return _r1_q4(dist)
    except ArithmeticError:
        return ATR4X_STOP_FLOOR


def compute_regime_throttle_4x_atr(
    *,
    btc_price: Any,
    btc_ma200: Any,
    box_stress_bp: Any,
    current_drawdown_pct: Any,
    atr_20: Any = None,
    close_price: Any = None,
    reduce_only: bool = False,
    action: str = "REBALANCE",
    live: bool = False,
) -> Dict[str, Any]:
    """Exact Decimal Wave 26-E 4x ATR(20) + BTC-MA200/Box regime throttle.

    Scale ladder:
      - reduce_only=True or action in {HALT, FLATTEN, REDUCE_ONLY} -> ALWAYS 1.00 (exempt!)
      - drawdown missing/invalid/negative/NaN/Inf or >= 25% -> 0.00 (HARD HALT)
      - box_stress >= 130 bp OR (BTC < MA200 AND box_stress >= 100 bp) -> 0.25 (CRISIS)
      - missing/NaN/Inf btc_price/btc_ma200/box_stress_bp -> 0.25 (FAIL_CLOSED_FLOOR)
      - box_stress >= 100 bp OR BTC < MA200 -> 0.50 (STRESS)
      - calm (BTC >= MA200 AND box_stress < 100 bp AND DD < 25%) -> 1.00 (CALM)
    """
    _assert_paper_shadow_only(live)
    act_u = str(action or "REBALANCE").strip().upper()
    is_risk_reduction = (reduce_only is True) or (act_u in _RISK_REDUCTION_ACTIONS)
    atr_stop_pct = compute_atr4x_stop_pct(atr_20, close_price)

    if is_risk_reduction:
        return {
            "multiplier": format(REGIME_THROTTLE_CALM, ".2f"),
            "regime": "RISK_REDUCTION_EXEMPT",
            "risk_reduction_exempt": True,
            "allow_execution": True,
            "allow_new_borrowing": False,
            "deleveraging_required": False,
            "atr4x_stop_pct": str(atr_stop_pct),
            "reason": f"Risk reduction ({act_u}, reduce_only={reduce_only}) is ALWAYS exempt from throttle.",
        }

    dd = _r1_try_decimal(current_drawdown_pct)
    if dd is None or dd < _DEC_ZERO:
        return {
            "multiplier": format(REGIME_THROTTLE_HALT, ".2f"),
            "regime": "INVALID_DRAWDOWN_FAIL_CLOSED",
            "risk_reduction_exempt": False,
            "allow_execution": False,
            "allow_new_borrowing": False,
            "deleveraging_required": True,
            "atr4x_stop_pct": str(atr_stop_pct),
            "reason": "Missing, negative, or non-finite drawdown telemetry -> fail closed 0.00x.",
        }
    if dd >= REGIME_THROTTLE_DD_HALT:
        return {
            "multiplier": format(REGIME_THROTTLE_HALT, ".2f"),
            "regime": "DD_HARD_HALT_25PCT",
            "risk_reduction_exempt": False,
            "allow_execution": False,
            "allow_new_borrowing": False,
            "deleveraging_required": True,
            "atr4x_stop_pct": str(atr_stop_pct),
            "reason": f"Drawdown {dd} >= {REGIME_THROTTLE_DD_HALT} -> hard 0.00x halt.",
        }

    btc_px = _r1_try_decimal(btc_price)
    ma200 = _r1_try_decimal(btc_ma200)
    stress_bp = _r1_try_decimal(box_stress_bp)

    if btc_px is None or ma200 is None or stress_bp is None or btc_px <= _DEC_ZERO or ma200 <= _DEC_ZERO:
        return {
            "multiplier": format(REGIME_THROTTLE_CRISIS, ".2f"),
            "regime": "MISSING_TELEMETRY_FLOOR_0_25X",
            "risk_reduction_exempt": False,
            "allow_execution": True,
            "allow_new_borrowing": False,
            "deleveraging_required": True,
            "atr4x_stop_pct": str(atr_stop_pct),
            "reason": "Missing or non-finite BTC-MA200 / box-stress telemetry -> fail closed 0.25x floor.",
        }

    btc_below = btc_px < ma200
    if stress_bp >= R1_BOX_STRESS_CRISIS_BP or (btc_below and stress_bp >= R1_BOX_STRESS_CUT_BP):
        return {
            "multiplier": format(REGIME_THROTTLE_CRISIS, ".2f"),
            "regime": "CRISIS_0_25X",
            "risk_reduction_exempt": False,
            "allow_execution": True,
            "allow_new_borrowing": False,
            "deleveraging_required": True,
            "btc_below_ma200": btc_below,
            "box_stress_bp": str(_r1_q4(stress_bp)),
            "atr4x_stop_pct": str(atr_stop_pct),
            "reason": f"Crisis regime (box_stress={stress_bp}bp, btc_below_ma200={btc_below}) -> 0.25x & 0 borrow.",
        }
    if stress_bp >= R1_BOX_STRESS_CUT_BP or btc_below:
        return {
            "multiplier": format(REGIME_THROTTLE_STRESS, ".2f"),
            "regime": "STRESS_0_50X",
            "risk_reduction_exempt": False,
            "allow_execution": True,
            "allow_new_borrowing": bool(stress_bp < R1_BOX_STRESS_CUT_BP),
            "deleveraging_required": True,
            "btc_below_ma200": btc_below,
            "box_stress_bp": str(_r1_q4(stress_bp)),
            "atr4x_stop_pct": str(atr_stop_pct),
            "reason": f"Stress regime (box_stress={stress_bp}bp, btc_below_ma200={btc_below}) -> 0.50x.",
        }
    return {
        "multiplier": format(REGIME_THROTTLE_CALM, ".2f"),
        "regime": "CALM_1_00X",
        "risk_reduction_exempt": False,
        "allow_execution": True,
        "allow_new_borrowing": True,
        "deleveraging_required": False,
        "btc_below_ma200": False,
        "box_stress_bp": str(_r1_q4(stress_bp)),
        "atr4x_stop_pct": str(atr_stop_pct),
        "reason": f"Calm regime (BTC >= MA200, box_stress={stress_bp}bp < 100bp, DD={dd} < 0.25) -> 1.00x.",
    }


def recycle_margin_with_r1_box_map(
    *,
    pool_equity_usd: Any,
    idle_collateral_usd: Any,
    rate_map_venues: Sequence[Mapping[str, Any]],
    sleeve_requests: Sequence[Mapping[str, Any]],
    box_spread_apr_pct: Any,
    tbill_apr_pct: Any,
    btc_price: Any = None,
    btc_ma200: Any = None,
    current_drawdown_pct: Any = Decimal("0"),
    atr_20: Any = None,
    close_price: Any = None,
    reduce_only: bool = False,
    action: str = "REBALANCE",
    max_borrow_to_equity: Any = R1_MAX_BORROW_TO_EQUITY,
    min_collateral_coverage: Any = R1_MIN_COLLATERAL_COVERAGE,
    now_ms: Optional[int] = None,
    max_quote_age_ms: int = 3_600_000,
    live: bool = False,
) -> Dict[str, Any]:
    """Wave 29-C R1-R3 USD Box Rate Map Margin Recycler + 4x ATR/BTC-MA200/Box Regime Throttle.

    - Routes `idle_collateral_usd` to highest safe net USD yield venues (European boxes, T-bills,
      safe DeFi lending; rejects American options, stale/future quotes, depegged assets, paused
      venues, and Drift hard-blocked protocols; exact Decimal USD conservation to $0.00).
    - Finances passed sleeves strictly under `<= 50%` borrow-to-equity cap (`carry - box >= 2%/yr`,
      excludes closed-failure/Drift/O4-frozen sleeves, enforces `>= 1.50x` collateral coverage).
    - De-leverages immediately on `box_stress >= 100 bp` (0.50x, block new borrow) and
      `box_stress >= 130 bp` (0.25x, cut ALL financed borrowing to $0.00).
    - Integrates exact Decimal 4x ATR(20) + BTC-MA200/Box throttle (`1.0 / 0.5 / 0.25 / 0.0` at
      `>= 25%` DD), with `reduce_only` / `HALT` / `FLATTEN` ALWAYS exempt!
    """
    _assert_paper_shadow_only(live)

    eq_d = _r1_try_decimal(pool_equity_usd)
    idle_d = _r1_try_decimal(idle_collateral_usd)
    cap_ratio = _r1_try_decimal(max_borrow_to_equity)
    min_cov = _r1_try_decimal(min_collateral_coverage)
    if eq_d is None or eq_d <= _DEC_ZERO:
        raise ValueError(f"pool_equity_usd must be finite > 0, got {pool_equity_usd!r}")
    if idle_d is None or idle_d < _DEC_ZERO or idle_d > eq_d:
        raise ValueError(f"idle_collateral_usd must be finite in [0, pool_equity_usd], got {idle_collateral_usd!r}")
    if cap_ratio is None or cap_ratio <= _DEC_ZERO or cap_ratio > R1_MAX_BORROW_TO_EQUITY:
        raise ValueError(
            f"max_borrow_to_equity must be in (0, {R1_MAX_BORROW_TO_EQUITY}], got {max_borrow_to_equity!r}"
        )
    if min_cov is None or min_cov <= _DEC_ZERO:
        raise ValueError(f"min_collateral_coverage must be > 0, got {min_collateral_coverage!r}")
    if now_ms is not None and (isinstance(now_ms, bool) or not isinstance(now_ms, int) or now_ms <= 0):
        raise ValueError(f"now_ms must be positive int or None, got {now_ms!r}")
    if isinstance(max_quote_age_ms, bool) or not isinstance(max_quote_age_ms, int) or max_quote_age_ms < 0:
        raise ValueError(f"max_quote_age_ms must be int >= 0, got {max_quote_age_ms!r}")

    eq_q = _q_usd(eq_d)
    idle_q = _q_usd(idle_d)

    box_apr = _r1_try_decimal(box_spread_apr_pct)
    tbill_apr = _r1_try_decimal(tbill_apr_pct)
    if box_apr is not None and tbill_apr is not None:
        box_stress_bp: Optional[Decimal] = _r1_q4((box_apr - tbill_apr) * Decimal("100"))
    else:
        box_stress_bp = None

    throttle = compute_regime_throttle_4x_atr(
        btc_price=btc_price,
        btc_ma200=btc_ma200,
        box_stress_bp=box_stress_bp,
        current_drawdown_pct=current_drawdown_pct,
        atr_20=atr_20,
        close_price=close_price,
        reduce_only=reduce_only,
        action=action,
        live=False,
    )
    throttle_mult = Decimal(throttle["multiplier"])

    if box_stress_bp is None:
        box_stress_regime = "UNKNOWN_FAIL_CLOSED"
        lend_into_spike = False
    elif box_stress_bp >= R1_BOX_STRESS_CRISIS_BP:
        box_stress_regime = "CRISIS"
        lend_into_spike = True
    elif box_stress_bp >= R1_BOX_STRESS_CUT_BP:
        box_stress_regime = "STRESS"
        lend_into_spike = True
    else:
        box_stress_regime = "NORMAL"
        lend_into_spike = False

    # 1. R1 Idle Collateral Routing to highest safe net USD yield
    eligible_venues: List[Dict[str, Any]] = []
    rejected_venues: List[Dict[str, str]] = []
    for idx, v in enumerate(rate_map_venues):
        if not isinstance(v, Mapping):
            rejected_venues.append({"quote_id": f"venue_{idx}", "reason": "INVALID_VENUE_MAPPING"})
            continue
        qid = str(v.get("quote_id") or v.get("venue") or f"venue_{idx}").strip()
        venue_name = str(v.get("venue") or qid).strip()
        if _r1_is_drift_blocked(qid, venue_name, v.get("protocol"), v.get("program_id")):
            rejected_venues.append({"quote_id": qid, "reason": "DRIFT_PROTOCOL_HARD_BLOCKED"})
            continue
        if v.get("paused") is True:
            rejected_venues.append({"quote_id": qid, "reason": "VENUE_PAUSED"})
            continue
        if v.get("is_safe") is False:
            rejected_venues.append({"quote_id": qid, "reason": "UNSAFE_VENUE_REJECTED"})
            continue
        ex_style = v.get("exercise_style")
        if ex_style is not None and str(ex_style).strip().upper() != "EUROPEAN":
            rejected_venues.append({"quote_id": qid, "reason": "AMERICAN_OPTION_REJECTED"})
            continue
        ts_v = v.get("ts_ms")
        if now_ms is not None and ts_v is not None:
            if isinstance(ts_v, bool) or not isinstance(ts_v, int) or ts_v <= 0:
                rejected_venues.append({"quote_id": qid, "reason": "INVALID_TIMESTAMP"})
                continue
            if ts_v > now_ms:
                rejected_venues.append({"quote_id": qid, "reason": "FUTURE_TIMESTAMP"})
                continue
            if now_ms - ts_v > max_quote_age_ms:
                rejected_venues.append({"quote_id": qid, "reason": "STALE_QUOTE"})
                continue
        peg = _r1_try_decimal(v.get("peg_price", Decimal("1.0")))
        depeg_stop = _r1_try_decimal(v.get("depeg_stop", Decimal("0.985")))
        if peg is None or depeg_stop is None or peg < depeg_stop:
            rejected_venues.append({"quote_id": qid, "reason": "DEPEG_GUARD_REJECTED"})
            continue
        gross_lend = _r1_try_decimal(v.get("lend_apr_pct"))
        exec_cost = _r1_try_decimal(v.get("exec_cost_apr_pct", Decimal("0")))
        avail_liq = _r1_try_decimal(v.get("available_liquidity_usd", idle_q))
        if gross_lend is None or exec_cost is None or exec_cost < _DEC_ZERO or avail_liq is None or avail_liq <= _DEC_ZERO:
            rejected_venues.append({"quote_id": qid, "reason": "INVALID_RATE_OR_LIQUIDITY"})
            continue
        net_lend = _r1_q4(gross_lend - exec_cost)
        if net_lend <= _DEC_ZERO:
            rejected_venues.append({"quote_id": qid, "reason": "NON_POSITIVE_NET_YIELD"})
            continue
        is_offshore = bool(v.get("is_offshore") is True) or (venue_name.lower() == "deribit")
        max_share_raw = _r1_try_decimal(
            v.get("max_allocation_share", R1_OFFSHORE_MAX_SHARE if is_offshore else Decimal("1.0"))
        )
        if max_share_raw is None or max_share_raw <= _DEC_ZERO or max_share_raw > _DEC_ONE:
            rejected_venues.append({"quote_id": qid, "reason": "INVALID_MAX_SHARE"})
            continue
        eff_share = min(max_share_raw, R1_OFFSHORE_MAX_SHARE) if is_offshore else max_share_raw
        eligible_venues.append(
            {
                "quote_id": qid,
                "venue": venue_name,
                "net_lend_apr_pct": net_lend,
                "gross_lend_apr_pct": _r1_q4(gross_lend),
                "exec_cost_apr_pct": _r1_q4(exec_cost),
                "available_liquidity_usd": _r1_q2_down(avail_liq),
                "is_offshore": is_offshore,
                "max_allocation_share": eff_share,
            }
        )

    eligible_venues.sort(key=lambda r: (-r["net_lend_apr_pct"], r["quote_id"]))

    remaining_idle = idle_q
    idle_allocations: List[Dict[str, Any]] = []
    weighted_idle_yield_num = _DEC_ZERO
    for ven in eligible_venues:
        if remaining_idle <= _DEC_ZERO:
            break
        share_cap_usd = _r1_q2_down(idle_q * ven["max_allocation_share"])
        alloc_usd = _r1_q2_down(min(remaining_idle, ven["available_liquidity_usd"], share_cap_usd))
        if alloc_usd <= _DEC_ZERO:
            continue
        remaining_idle -= alloc_usd
        weighted_idle_yield_num += alloc_usd * ven["net_lend_apr_pct"]
        idle_allocations.append(
            {
                "quote_id": ven["quote_id"],
                "venue": ven["venue"],
                "allocated_usd": format(alloc_usd, ".2f"),
                "net_lend_apr_pct": str(ven["net_lend_apr_pct"]),
                "is_offshore": ven["is_offshore"],
            }
        )

    usdc_reserve_usd = _q_usd(remaining_idle)
    total_routed_usd = sum((Decimal(a["allocated_usd"]) for a in idle_allocations), _DEC_ZERO)
    idle_conserved = (total_routed_usd + usdc_reserve_usd) == idle_q
    blended_idle_apy = _r1_q4(weighted_idle_yield_num / idle_q) if idle_q > _DEC_ZERO else Decimal("0.0000")

    # 2. R3 Proven-Sleeve Financing (strict <= 50% borrow cap, immediate stress/crisis de-leverage)
    eff_borrow_apr = box_apr if box_apr is not None else Decimal("999.0000")
    sleeve_plans: List[Dict[str, Any]] = []
    total_approved_borrow = _DEC_ZERO
    for idx, req in enumerate(sleeve_requests):
        if not isinstance(req, Mapping):
            continue
        sid = str(req.get("sleeve_id") or f"sleeve_{idx}").strip()
        family = str(req.get("family") or "").strip()
        venue_s = str(req.get("venue") or "").strip()
        s_eq = _r1_try_decimal(req.get("equity_usd", Decimal("0")))
        s_carry = _r1_try_decimal(req.get("expected_carry_apr_pct", Decimal("0")))
        s_req_b = _r1_try_decimal(req.get("requested_borrow_usd", Decimal("0")))
        s_cur_b = _r1_try_decimal(req.get("current_borrow_usd", Decimal("0")))
        passed_flag = (req.get("passed_admission") is True) or (req.get("is_proven") is True)
        o4_frozen = req.get("o4_manipulation_freeze") is True

        cf_hit = _r1_match_closed_failure(sid, family)
        drift_hit = _r1_is_drift_blocked(sid, family, venue_s)

        if s_eq is None or s_carry is None or s_req_b is None or s_cur_b is None or s_eq < _DEC_ZERO or s_req_b < _DEC_ZERO or s_cur_b < _DEC_ZERO:
            approved_b = Decimal("0.00")
            status = "INVALID_TELEMETRY_FAIL_CLOSED"
            spread_pct = Decimal("0.0000")
        elif cf_hit is not None:
            approved_b = Decimal("0.00")
            status = f"BLOCKED_CLOSED_FAILURE:{cf_hit}"
            spread_pct = _r1_q4(s_carry - eff_borrow_apr)
        elif drift_hit:
            approved_b = Decimal("0.00")
            status = "BLOCKED_DRIFT_PROTOCOL"
            spread_pct = _r1_q4(s_carry - eff_borrow_apr)
        elif o4_frozen:
            approved_b = Decimal("0.00")
            status = "FROZEN_O4_SELF_DEFENCE"
            spread_pct = _r1_q4(s_carry - eff_borrow_apr)
        elif not passed_flag:
            approved_b = Decimal("0.00")
            status = "UNPROVEN_SLEEVE_REJECTED"
            spread_pct = _r1_q4(s_carry - eff_borrow_apr)
        elif box_stress_regime in {"CRISIS", "UNKNOWN_FAIL_CLOSED"} or throttle_mult == REGIME_THROTTLE_HALT:
            approved_b = Decimal("0.00")
            status = "DELEVERAGED_CRISIS_OR_HALT"
            spread_pct = _r1_q4(s_carry - eff_borrow_apr)
        else:
            spread_pct = _r1_q4(s_carry - eff_borrow_apr)
            if spread_pct < R1_AUTO_CUT_MIN_SPREAD_PCT:
                approved_b = Decimal("0.00")
                status = "AUTO_CUT_SPREAD_BELOW_2PCT"
            else:
                hard_cap = _r1_q2_down(s_eq * cap_ratio)
                regime_cap = _r1_q2_down(hard_cap * throttle_mult)
                target = _r1_q2_down(min(s_req_b, regime_cap))
                if not throttle["allow_new_borrowing"]:
                    # Box stress >= 100 bp: block new borrow and immediately de-leverage existing down to regime_cap
                    approved_b = _r1_q2_down(min(s_cur_b, regime_cap))
                    status = "DELEVERAGED_BOX_STRESS_100BP"
                else:
                    approved_b = target
                    status = "APPROVED" if target == _r1_q2_down(s_req_b) else "CAPPED_BORROW_LIMIT"

        total_approved_borrow += approved_b
        sleeve_plans.append(
            {
                "sleeve_id": sid,
                "status": status,
                "approved_borrow_usd": format(approved_b, ".2f"),
                "current_borrow_usd": format(_r1_q2_down(s_cur_b), ".2f") if s_cur_b is not None and s_cur_b >= _DEC_ZERO else "0.00",
                "equity_usd": format(_r1_q2_down(s_eq), ".2f") if s_eq is not None and s_eq >= _DEC_ZERO else "0.00",
                "carry_minus_box_spread_pct": str(spread_pct),
            }
        )

    # Enforce portfolio-level collateral coverage buffer: pool_equity / total_borrow >= min_collateral_coverage
    max_cov_borrow = _r1_q2_down(eq_q / min_cov)
    coverage_scaled = False
    if total_approved_borrow > max_cov_borrow and total_approved_borrow > _DEC_ZERO:
        scale_f = max_cov_borrow / total_approved_borrow
        total_approved_borrow = _DEC_ZERO
        for plan in sleeve_plans:
            b_old = Decimal(plan["approved_borrow_usd"])
            b_new = _r1_q2_down(b_old * scale_f)
            plan["approved_borrow_usd"] = format(b_new, ".2f")
            if b_new < b_old:
                plan["status"] = "CAPPED_COLLATERAL_COVERAGE"
            total_approved_borrow += b_new
        coverage_scaled = True

    prefix_body = {
        "domain": f"{SCHEMA_VERSION_V2}:PREFIX",
        "pool_equity_usd": format(eq_q, ".2f"),
        "idle_collateral_usd": format(idle_q, ".2f"),
        "box_stress_bp": str(box_stress_bp) if box_stress_bp is not None else None,
        "throttle_multiplier": throttle["multiplier"],
        "idle_allocations": idle_allocations,
        "sleeve_plans": sleeve_plans,
    }
    prefix_sha256 = hashlib.sha256(
        json.dumps(prefix_body, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    ).hexdigest()

    out: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION_V2,
        "execution_mode": EXECUTION_MODE,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "pool_equity_usd": format(eq_q, ".2f"),
        "idle_collateral_usd": format(idle_q, ".2f"),
        "routed_idle_usd": format(total_routed_usd, ".2f"),
        "usdc_reserve_usd": format(usdc_reserve_usd, ".2f"),
        "idle_capital_conserved": bool(idle_conserved),
        "blended_idle_net_apy_pct": str(blended_idle_apy),
        "box_stress_bp": str(box_stress_bp) if box_stress_bp is not None else None,
        "box_stress_regime": box_stress_regime,
        "lend_into_box_spike": bool(lend_into_spike),
        "max_borrow_to_equity_cap": str(cap_ratio),
        "total_approved_borrow_usd": format(total_approved_borrow, ".2f"),
        "collateral_coverage_scaled": bool(coverage_scaled),
        "regime_throttle": throttle,
        "idle_allocations": idle_allocations,
        "rejected_venues": rejected_venues,
        "sleeve_financing_plans": sleeve_plans,
        "prefix_sha256": prefix_sha256,
    }
    out["snapshot_sha256"] = hashlib.sha256(
        json.dumps(out, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    ).hexdigest()
    json.dumps(out, allow_nan=False)
    return out


def prove_r1_margin_recycler_causality(
    step_snapshots: Sequence[Mapping[str, Any]],
    *,
    cutoff_idx: Optional[int] = None,
    seed: int = 20261129,
    live: bool = False,
) -> Dict[str, Any]:
    """Prove bit-for-bit prefix_sha256 invariance across chronological R1 margin-recycling steps."""
    _assert_paper_shadow_only(live)
    steps = [dict(s) for s in step_snapshots]
    if len(steps) < 4:
        raise ValueError("Need at least 4 chronological step snapshots for causality proof")
    cut = (len(steps) // 2) if cutoff_idx is None else _ensure_int(cutoff_idx, "cutoff_idx")
    if not (1 <= cut < len(steps) - 1):
        raise ValueError(f"cutoff_idx must lie in [1, {len(steps) - 2}], got {cut}")

    rng = random.Random(int(seed))
    mutated = list(steps[: cut + 1])
    tail = list(steps[cut + 1 :])
    rng.shuffle(tail)
    for row in tail:
        m = dict(row)
        m["box_spread_apr_pct"] = Decimal(str(round(rng.uniform(4.5, 9.5), 4)))
        m["current_drawdown_pct"] = Decimal(str(round(rng.uniform(0.0, 0.30), 4)))
        mutated.append(m)

    def _run_sequence(seq: Sequence[Mapping[str, Any]]) -> Tuple[str, str]:
        step_hashes: List[str] = []
        for row in seq:
            res = recycle_margin_with_r1_box_map(
                pool_equity_usd=row["pool_equity_usd"],
                idle_collateral_usd=row["idle_collateral_usd"],
                rate_map_venues=row["rate_map_venues"],
                sleeve_requests=row["sleeve_requests"],
                box_spread_apr_pct=row["box_spread_apr_pct"],
                tbill_apr_pct=row["tbill_apr_pct"],
                btc_price=row.get("btc_price"),
                btc_ma200=row.get("btc_ma200"),
                current_drawdown_pct=row.get("current_drawdown_pct", Decimal("0")),
                atr_20=row.get("atr_20"),
                close_price=row.get("close_price"),
                reduce_only=bool(row.get("reduce_only", False)),
                action=str(row.get("action", "REBALANCE")),
                now_ms=row.get("now_ms"),
                live=False,
            )
            step_hashes.append(str(res["prefix_sha256"]))
        pref_h = hashlib.sha256(
            json.dumps(step_hashes[: cut + 1], separators=(",", ":"), allow_nan=False).encode("utf-8")
        ).hexdigest()
        full_h = hashlib.sha256(
            json.dumps(step_hashes, separators=(",", ":"), allow_nan=False).encode("utf-8")
        ).hexdigest()
        return pref_h, full_h

    pref_before, full_before = _run_sequence(steps)
    pref_after, full_after = _run_sequence(mutated)
    out = {
        "passed": bool(_r1_const_eq(pref_before, pref_after)),
        "cutoff_idx": int(cut),
        "checked_prefix_steps": int(cut + 1),
        "prefix_sha256_before": pref_before,
        "prefix_sha256_after": pref_after,
        "full_sha256_before": full_before,
        "full_sha256_after": full_after,
        "future_mutation_detected": not _r1_const_eq(full_before, full_after),
    }
    json.dumps(out, allow_nan=False)
    return out
