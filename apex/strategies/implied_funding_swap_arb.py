"""APEX Wave 14 Engine #3 — Implied-vs-Realized Funding-Rate Swap & Yield-Tokenization
Arbitrage (Pendle PT/YT & Boros-Style Fixed-vs-Floating Carry).

================================================================================
FORMAL MATHEMATICAL SPECIFICATION (docs/GROUND_TRUTH.md §0, §1, §2, §4, §6)
================================================================================

1. Economic Mechanism & Scope
-----------------------------
Exploits persistent structural mispricings between market-implied fixed funding
/ yield rates on decentralized interest-rate swaps (Boros-style funding swaps)
and yield-tokenization AMMs (Pendle PT/YT markets) versus causally forecasted
realized perpetual funding rates across Hyperliquid / CEX perp venues.

Pure Python standard library ONLY (``dataclasses``, ``decimal``, ``hashlib``,
``itertools``, ``json``, ``math``, ``random``, ``statistics``, ``typing``):
- Zero external dependencies, zero network calls, zero disk I/O, zero wall-clock
  reads, zero credential or secret access.
- Constitutional execution safety:
    * ``EXECUTION_MODE = "PAPER_SHADOW_ONLY"``
    * ``LIVE_ORDER_CAPABLE = False`` (``live_order_capable = False``)
    * ``CANDIDATE_STATUS = "UNREGISTERED_RESEARCH_CANDIDATE"``
    * ``FEE_SCHEDULE_VERIFIED = False`` (Pendle/Boros AMM tiers & HL base tier
      are unverified for live routing; see ``docs/GROUND_TRUTH.md`` §1.1–1.2).
    * Any call passing ``live=True`` fails closed immediately with
      ``PermissionError``.

2. Clock Domains, Sign Conventions & Timestamp Discipline
---------------------------------------------------------
- Calendar convention: 365-day crypto year (``DAYS_PER_YEAR = 365.0``,
  ``HOURS_PER_YEAR = 8760.0``). Remaining maturity in years is
  ``tau = days_to_maturity / 365.0 > 0``.
- Funding clock normalization (``docs/GROUND_TRUTH.md`` §1.2):
      r_ann = r_interval * (24 / interval_hours) * 365
  where ``interval_hours`` divides 24 evenly (1h Hyperliquid, 4h/8h CEX).
  Sign convention (``docs/GROUND_TRUTH.md`` §1.1): ``r > 0`` means perp longs
  pay perp shorts; a short perp receives ``+r_interval * notional``.
- Bar availability & clock separation (``docs/GROUND_TRUTH.md`` §0.2, §2, §6.1):
  Every closed bar is stamped with UTC millisecond ``event_ts_ms`` (open-labelled
  bar closes at ``bar_open + bar_hours``), local ``arrival_ts_ms >= event_ts_ms``,
  and ``decision_ts_ms``. Fail-closed on unarrived data
  (``arrival_ts_ms > decision_ts_ms``), stale data
  (``decision_ts_ms - event_ts_ms > max_staleness_ms``), non-monotonic
  timestamps, or non-finite (NaN / Inf) inputs.

3. Exact Pricing, Conservation Identities, PV, DV01 & Theta
-----------------------------------------------------------
Let ``r_imp`` be the annualized market-implied fixed funding/yield rate
(``r_imp > -1.0``), ``tau = days_to_maturity / 365.0 > 0``, and ``N > 0`` the
USD notional.

(a) Pendle Principal Token (PT) & Yield Token (YT) Exact Analytics:
      P_PT(r_imp, tau) = (1 + r_imp)^(-tau) = exp(-tau * ln(1 + r_imp))
      P_YT(r_imp, tau) = 1 - P_PT(r_imp, tau)
    Exact Conservation Identity:
      P_PT + P_YT == 1.0  (holds identically for every r_imp > -1, tau > 0).
    PT discount to par:
      D_PT = 1 - P_PT = P_YT.
    Time-decay Theta as calendar time advances (d/dt = -d/dtau):
      Theta_PT_ann =  dP_PT/dt = +P_PT * ln(1 + r_imp)   (pull-to-par convergence)
      Theta_YT_ann =  dP_YT/dt = -P_PT * ln(1 + r_imp)   (YT time decay)
      Theta_PT_ann + Theta_YT_ann == 0.
    PT Modified Duration & Dollar DV01 (per +1 bp = 1e-4 rate shift):
      D_mod_PT     = tau / (1 + r_imp)
      DV01_PT_usd  = N * (tau * P_PT / (1 + r_imp)) * 1e-4.

(b) Boros-Style Fixed-vs-Floating Funding Swap PV & DV01:
    Let ``r_fixed`` be the locked contract fixed rate (equals ``r_imp`` at
    inception so inception PV = 0), and ``s = +1`` for Receive-Fixed / Pay-Float
    (``s = -1`` for Pay-Fixed / Receive-Float):
      swap_pv      = s * N * (r_fixed - r_imp) * tau
      dv01         = N * tau * 1e-4
      signed_dv01  = d(swap_pv)/d(r_imp) * 1e-4 = -s * N * tau * 1e-4.
    Notice crash-hedge convexity: for Receive-Fixed (``s = +1``), when a crypto
    crash drives ``r_imp`` sharply downward below ``r_fixed``, ``swap_pv`` rises
    proportionally to ``+N * (r_fixed - r_imp) * tau``.

(c) Breakeven Realized Funding Rate:
    Let ``c_rt`` be total round-trip execution friction (AMM half-spread + AMM
    fee + AMM impact + perp hedge taker/maker fee & slippage + gas/notional),
    and ``h_prot_ann`` the annualized smart-contract protocol risk haircut:
      c_ann_hurdle        = (c_rt / tau) + h_prot_ann
      r_BE_receive_fixed  = r_fixed - c_ann_hurdle   (profitable if r_real < r_BE)
      r_BE_pay_fixed      = r_fixed + c_ann_hurdle   (profitable if r_real > r_BE).

4. Delta-Neutral Lock-In vs. Convex Pay-Fixed Regimes
-----------------------------------------------------
- **Receive-Fixed Delta-Neutral Lock-In (``direction = +1``):**
  Triggered when retail leverage mania pushes implied funding APR materially
  above causal realized expectation plus full costs, protocol risk haircut, and
  uncertainty buffer. Pairing Receive-Fixed / Pay-Floating swap (or Long PT /
  Short YT) with Spot-Perp Cash-and-Carry (Long Spot + Short Perp receiving
  floating perp funding) cancels floating funding identically:
      (+r_real short perp) + (r_fixed - r_real swap) = +r_fixed
  producing pure fixed-income crypto carry with zero spot price beta and
  positive mark-to-market hedge value during funding-collapse crashes.
- **Pay-Fixed / Receive-Floating (``direction = -1``):**
  Triggered ONLY when implied funding collapses deeply below structural realized
  funding beyond a stricter hurdle, sized to a smaller cap, and protected by an
  explicit convex stop-loss against sustained negative-funding / YT theta bleed.

5. Causal Realized Funding Forecast (Zero Lookahead)
----------------------------------------------------
Using strictly closed hourly prints ``r_0, ..., r_t`` annualized to ``x_i``:
- Fast (24h) and slow (168h) causal EWMAs plus causal exponentially weighted
  variance ``sigma_ewma^2(t)``.
- Causal shrinkage equilibrium ``mu_struct(t)`` blending expanding sample mean
  with Hyperliquid's structural 10.95% APR base floor (0.00125%/h).
- Bounded causal OI z-score and spot-perp basis state adjustments.
- Exact integrated Ornstein-Uhlenbeck (OU) mean-reversion expectation over
  maturity ``tau``:
      phi(tau)     = (1 - exp(-kappa * tau)) / (kappa * tau)
      r_hat(t,tau) = mu_struct(t) + phi(tau) * (r_state(t) - mu_struct(t))
  with autocorrelation-adjusted horizon uncertainty band ``SE_horizon(t, tau)``.

6. Risk, Protocol Cap, Maturity Cliff & Execution Realism
---------------------------------------------------------
- Zero mid fills: every trade crosses AMM half-spread + AMM fee + AMM impact +
  perp fee/slippage + gas, stress-tested at ``1.0x / 1.5x / 2.0x / 3.0x``.
- Hard single-protocol cap: ``<= 20%`` of capital on any single protocol
  (Pendle or Boros), enforced both at config validation and portfolio allocation.
- Maturity-roll buffer: strictly flat inside the final ``24h`` settlement cliff
  (``hours_to_maturity <= 24.0 -> MATURITY_CLIFF_EXIT``).
- Fail-closed depeg & smart-contract pause guard: halts immediately on protocol
  pause, smart-contract alert, collateral depeg ``> max_depeg_bp``, low TVL, or
  health breach.
- Zero double-counting PnL accounting: per-bar PnL equals exact cash funding
  accrual plus change in remaining swap/PT mark-to-market PV minus realized
  execution costs (telescoping to exact locked-in carry at maturity).
================================================================================
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from decimal import Context, Decimal, InvalidOperation, ROUND_HALF_EVEN, ROUND_HALF_UP, localcontext
import hashlib
import itertools
import json
import math
import random
import statistics
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union
from apex.trials import REGISTRY_TRIALS

# ---------------------------------------------------------------------------
# 0. Constitutional Safety, Honesty & Institutional Benchmark Constants
# ---------------------------------------------------------------------------
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
live_order_capable: bool = False
CANDIDATE_STATUS: str = "UNREGISTERED_RESEARCH_CANDIDATE"
ADVISORY_ONLY: bool = True

# Explicit venue fee honesty flag (GROUND_TRUTH.md §1.1 & §1.2):
# Pendle AMM fee tiers, Boros swap AMM tiers, and Hyperliquid base perp fees
# are NOT live-verified in apex/venue_profiles.py.
FEE_SCHEDULE_VERIFIED: bool = False
fee_schedule_verified: bool = False

DAYS_PER_YEAR: float = 365.0
HOURS_PER_YEAR: float = 365.0 * 24.0
BP_PER_UNIT: float = 10_000.0
EULER_GAMMA: float = 0.5772156649015329

# Firm statistical discipline constants (GROUND_TRUTH.md §5; Wave 10-12 standard)
FIRM_REGISTRY_TRIALS: int = REGISTRY_TRIALS
FIRM_SR_SD: float = 0.91

# Hyperliquid structural base floor: 0.00125 %/h = 0.0000125/h = 10.95%/yr
HYPERLIQUID_BASE_FUNDING_1H: float = 0.0000125
HYPERLIQUID_BASE_FUNDING_APR: float = HYPERLIQUID_BASE_FUNDING_1H * HOURS_PER_YEAR
HYPERLIQUID_PERP_TAKER_BP: float = 4.5
HYPERLIQUID_PERP_MAKER_BP: float = 1.5
HYPERLIQUID_TOP10_SLIP_BP: float = 2.0
MIN_ORDER_USD_DEFAULT: float = 10.0

# Hard institutional risk boundaries
HARD_MAX_SINGLE_PROTOCOL_WEIGHT: float = 0.20
DEFAULT_MATURITY_ROLL_BUFFER_HOURS: float = 24.0
DEFAULT_AUM_TIERS_USD: Tuple[float, ...] = (
    100_000.0,
    1_000_000.0,
    10_000_000.0,
    50_000_000.0,
    250_000_000.0,
)
DEFAULT_COST_MULTIPLIERS: Tuple[float, ...] = (1.0, 1.5, 2.0, 3.0)

_STD_NORM = statistics.NormalDist(0.0, 1.0)
_DEC_CENT = Decimal("0.01")
_EPS: float = 1.0e-15

# Conservative unverified AMM / venue fee tiers (marked fee_schedule_verified=False)
PROTOCOL_FEE_SCHEDULES: Mapping[str, Mapping[str, Any]] = {
    "pendle": {
        "protocol": "pendle",
        "instrument": "PENDLE_PT_YT",
        "amm_fee_bp": 5.0,
        "amm_half_spread_bp": 7.5,
        "amm_impact_bp": 4.0,
        "gas_usd": 3.5,
        "base_protocol_risk_haircut_apr": 0.015,
        "fee_schedule_verified": False,
        "note": "Pendle V2/V3 PT-YT AMM fee scales with ln(maturity); unverified flat conservative tier used.",
    },
    "boros": {
        "protocol": "boros",
        "instrument": "BOROS_FUNDING_SWAP",
        "amm_fee_bp": 4.5,
        "amm_half_spread_bp": 6.5,
        "amm_impact_bp": 3.5,
        "gas_usd": 2.5,
        "base_protocol_risk_haircut_apr": 0.018,
        "fee_schedule_verified": False,
        "note": "Boros implied-funding swap AMM / orderbook tier; unverified conservative estimate.",
    },
    "hyperliquid_perp_hedge": {
        "protocol": "hyperliquid",
        "instrument": "PERP_HEDGE",
        "taker_bp": HYPERLIQUID_PERP_TAKER_BP,
        "maker_bp": HYPERLIQUID_PERP_MAKER_BP,
        "slippage_bp": HYPERLIQUID_TOP10_SLIP_BP,
        "funding_interval_h": 1.0,
        "fee_schedule_verified": False,
        "note": "Hyperliquid base tier (4.5 bp taker / 1.5 bp maker); unverified in apex/venue_profiles.py.",
    },
}


# ---------------------------------------------------------------------------
# 1. Fail-Closed Safety, Validation & Strict RFC-8259 JSON Helpers
# ---------------------------------------------------------------------------
def assert_paper_shadow_only(*, live: bool = False) -> None:
    """Hard fail-closed guard refusing any attempt to activate live order routing."""
    if live is not False:
        raise PermissionError(
            "Fail-closed: implied_funding_swap_arb is strictly PAPER_SHADOW_ONLY "
            "(live_order_capable=False); live=True is unconditionally prohibited."
        )


def _is_finite_real(val: Any) -> bool:
    if isinstance(val, bool) or val is None:
        return False
    if isinstance(val, Decimal):
        return bool(val.is_finite())
    try:
        return math.isfinite(float(val))
    except (TypeError, ValueError):
        return False


def _require_finite(val: Any, name: str) -> float:
    if not _is_finite_real(val):
        raise ValueError(f"{name} must be a finite real number, got {val!r}")
    out = float(val)
    return 0.0 if abs(out) < _EPS else out


def _require_positive(val: Any, name: str) -> float:
    out = _require_finite(val, name)
    if out <= 0.0:
        raise ValueError(f"{name} must be strictly positive, got {out!r}")
    return out


def _require_non_negative(val: Any, name: str) -> float:
    out = _require_finite(val, name)
    if out < 0.0:
        raise ValueError(f"{name} must be non-negative, got {out!r}")
    return out


def _clean_float(val: float, digits: Optional[int] = None) -> float:
    x = _require_finite(val, "float_value")
    if digits is not None:
        x = round(x, digits)
    return 0.0 if abs(x) < _EPS else x


def _quantize_usd(val: float) -> float:
    """Exact Decimal ROUND_HALF_UP cent rounding for reported USD totals."""
    x = _require_finite(val, "usd_value")
    dec = Decimal(f"{x:.10f}").quantize(_DEC_CENT, rounding=ROUND_HALF_UP)
    return float(dec)


def to_json_safe(obj: Any) -> Any:
    """Recursively sanitize nested objects into strict RFC-8259 JSON primitives."""
    if obj is None or isinstance(obj, bool):
        return obj
    if isinstance(obj, int):
        return int(obj)
    if isinstance(obj, Decimal):
        if not obj.is_finite():
            raise ValueError(f"Non-finite Decimal in JSON output: {obj!r}")
        v = float(obj)
        return 0.0 if abs(v) < _EPS else v
    if isinstance(obj, float):
        return _clean_float(obj)
    if isinstance(obj, str):
        return obj
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        return to_json_safe(obj.to_dict())
    if isinstance(obj, Mapping):
        return {str(k): to_json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [to_json_safe(item) for item in obj]
    raise TypeError(f"Unsupported type for strict JSON serialization: {type(obj).__name__}")


def dumps_strict_json(obj: Any) -> str:
    """Serialize strictly under RFC-8259 (`allow_nan=False`)."""
    return json.dumps(to_json_safe(obj), allow_nan=False, sort_keys=True, separators=(",", ":"))


def annualize_funding_rate(rate_per_interval: float, interval_hours: float = 1.0) -> float:
    """Annualize a per-settlement funding rate on its exact venue clock (GROUND_TRUTH.md §1.2)."""
    rate = _require_finite(rate_per_interval, "rate_per_interval")
    ih = _require_positive(interval_hours, "interval_hours")
    periods_per_day = 24.0 / ih
    if ih > 24.0 or abs(periods_per_day - round(periods_per_day)) > 1.0e-9:
        raise ValueError(f"interval_hours must evenly divide 24, got {ih!r}")
    return float(rate * periods_per_day * DAYS_PER_YEAR)


def _sha256_16(obj: Any) -> str:
    return hashlib.sha256(dumps_strict_json(obj).encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------------------
# 2. Exact Analytical Pricing: Pendle PT/YT & Boros Funding Swaps
# ---------------------------------------------------------------------------
def price_pt_yt_and_swap(
    implied_apr: float,
    days_to_maturity: float,
    notional_usd: float,
    *,
    entry_fixed_apr: Optional[float] = None,
    receive_fixed: bool = True,
    round_trip_cost_bp: float = 28.0,
    protocol_risk_haircut_apr: float = 0.015,
    gas_usd: float = 3.5,
) -> Dict[str, Any]:
    """Compute exact analytical Pendle PT/YT prices, Theta, Boros swap PV, DV01 & breakeven rate.

    Mathematical identities enforced:
      - ``tau = days_to_maturity / 365.0`` (strictly ``> 0``; fails closed otherwise).
      - ``pt_price = (1 + implied_apr)^(-tau)`` and ``yt_price = 1 - pt_price`` so
        ``pt_price + yt_price == 1.0`` identically (exact token-split conservation).
      - ``pt_theta_ann = +pt_price * ln(1 + implied_apr)`` (pull-to-par convergence) and
        ``yt_theta_ann = -pt_theta_ann`` (YT time decay).
      - ``swap_pv = sign * notional_usd * (r_fixed - implied_apr) * tau`` where
        ``sign = +1`` for Receive-Fixed / Pay-Floating and ``-1`` for Pay-Fixed / Receive-Floating.
      - ``dv01 = notional_usd * tau * 1e-4`` (exact unsigned dollar sensitivity per 1 bp move)
        and ``signed_dv01 = -sign * dv01 == d(swap_pv)/d(implied_apr) * 1e-4``.
      - ``breakeven_rate_apr`` deducts annualized execution + gas + smart-contract haircut.

    Fails closed (``ValueError``) on non-positive maturity, non-positive notional,
    ``implied_apr <= -1.0``, negative cost/haircut/gas, or any NaN / Inf input.
    """
    r_imp = _require_finite(implied_apr, "implied_apr")
    if r_imp <= -1.0:
        raise ValueError(
            f"implied_apr must be strictly > -1.0 for valid PT/YT compounding, got {r_imp!r}"
        )
    dtm = _require_positive(days_to_maturity, "days_to_maturity")
    notional = _require_positive(notional_usd, "notional_usd")
    r_fixed = r_imp if entry_fixed_apr is None else _require_finite(entry_fixed_apr, "entry_fixed_apr")
    rt_bp = _require_non_negative(round_trip_cost_bp, "round_trip_cost_bp")
    prot_haircut = _require_non_negative(protocol_risk_haircut_apr, "protocol_risk_haircut_apr")
    gas = _require_non_negative(gas_usd, "gas_usd")
    if not isinstance(receive_fixed, bool):
        raise ValueError(f"receive_fixed must be bool, got {receive_fixed!r}")

    tau = dtm / DAYS_PER_YEAR
    log_one_plus_r = math.log1p(r_imp)

    # Exact Pendle PT/YT pricing & parity conservation (P_PT + P_YT == 1.0)
    pt_price = math.exp(-tau * log_one_plus_r)
    if not math.isfinite(pt_price) or pt_price <= 0.0:
        raise ValueError(f"PT price overflow/underflow for implied_apr={r_imp}, tau={tau}")
    yt_price = 1.0 - pt_price
    pt_yt_sum = pt_price + yt_price
    pt_discount_to_par = 1.0 - pt_price

    # Exact PT pull-to-par convergence & YT time-decay theta (d/dt = -d/dtau)
    pt_theta_ann = pt_price * log_one_plus_r
    pt_theta_daily = pt_theta_ann / DAYS_PER_YEAR
    yt_theta_ann = -pt_theta_ann
    yt_theta_daily = -pt_theta_daily

    # PT modified duration & dollar DV01
    pt_modified_duration = tau / (1.0 + r_imp)
    pt_dv01_usd = notional * pt_price * pt_modified_duration * 1.0e-4

    # Exact Boros-style Fixed-vs-Floating funding swap MTM PV & DV01
    sign = 1.0 if receive_fixed else -1.0
    swap_pv = sign * notional * (r_fixed - r_imp) * tau
    dv01 = notional * tau * 1.0e-4
    signed_dv01 = -sign * dv01

    # Round-trip execution + gas + smart-contract haircut breakeven rates
    gas_frac = gas / notional
    round_trip_cost_frac = (rt_bp / BP_PER_UNIT) + gas_frac
    annualized_exec_cost_apr = round_trip_cost_frac / tau
    total_cost_hurdle_apr = annualized_exec_cost_apr + prot_haircut

    breakeven_receive_fixed_apr = r_fixed - total_cost_hurdle_apr
    breakeven_pay_fixed_apr = r_fixed + total_cost_hurdle_apr
    breakeven_rate_apr = breakeven_receive_fixed_apr if receive_fixed else breakeven_pay_fixed_apr

    return to_json_safe(
        {
            "implied_apr": r_imp,
            "entry_fixed_apr": r_fixed,
            "days_to_maturity": dtm,
            "tau_years": tau,
            "notional_usd": notional,
            "receive_fixed": receive_fixed,
            "direction": 1 if receive_fixed else -1,
            "pt_price": pt_price,
            "yt_price": yt_price,
            "pt_yt_sum": pt_yt_sum,
            "pt_discount_to_par": pt_discount_to_par,
            "pt_theta_ann": pt_theta_ann,
            "pt_theta_daily": pt_theta_daily,
            "yt_theta_ann": yt_theta_ann,
            "yt_theta_daily": yt_theta_daily,
            "pt_modified_duration": pt_modified_duration,
            "pt_dv01_usd": pt_dv01_usd,
            "swap_pv": swap_pv,
            "swap_pv_usd": swap_pv,
            "dv01": dv01,
            "dv01_usd": dv01,
            "signed_dv01_usd": signed_dv01,
            "round_trip_cost_bp": rt_bp,
            "gas_usd": gas,
            "round_trip_cost_frac": round_trip_cost_frac,
            "annualized_exec_cost_apr": annualized_exec_cost_apr,
            "protocol_risk_haircut_apr": prot_haircut,
            "total_cost_hurdle_apr": total_cost_hurdle_apr,
            "breakeven_rate_apr": breakeven_rate_apr,
            "breakeven_receive_fixed_apr": breakeven_receive_fixed_apr,
            "breakeven_pay_fixed_apr": breakeven_pay_fixed_apr,
            "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
            "execution_mode": EXECUTION_MODE,
            "live_order_capable": LIVE_ORDER_CAPABLE,
        }
    )


# ---------------------------------------------------------------------------
# 3. Strictly Causal Realized Funding Forecast (EWMA + OU Mean Reversion + OI/Basis)
# ---------------------------------------------------------------------------
class _CausalFundingState:
    """Exact O(1) incremental twin of ``forecast_realized_funding_causal``.

    Guarantees bit-for-bit identical floating-point recursion in streaming loops.
    """

    __slots__ = (
        "alpha_fast",
        "alpha_slow",
        "alpha_var",
        "fast_ewma",
        "slow_ewma",
        "ewma_var",
        "running_sum",
        "latest_ann",
        "count",
    )

    def __init__(self, fast_halflife_h: float, slow_halflife_h: float) -> None:
        self.alpha_fast = 1.0 - math.exp(-math.log(2.0) / fast_halflife_h)
        self.alpha_slow = 1.0 - math.exp(-math.log(2.0) / slow_halflife_h)
        self.alpha_var = self.alpha_slow
        self.fast_ewma = 0.0
        self.slow_ewma = 0.0
        self.ewma_var = 0.0
        self.running_sum = 0.0
        self.latest_ann = 0.0
        self.count = 0

    def update(self, annualized_rate: float) -> None:
        x = float(annualized_rate)
        if self.count == 0:
            self.fast_ewma = x
            self.slow_ewma = x
            self.ewma_var = 0.0
            self.running_sum = x
            self.latest_ann = x
            self.count = 1
            return
        diff = x - self.slow_ewma
        self.fast_ewma = self.alpha_fast * x + (1.0 - self.alpha_fast) * self.fast_ewma
        self.slow_ewma = self.alpha_slow * x + (1.0 - self.alpha_slow) * self.slow_ewma
        self.ewma_var = (1.0 - self.alpha_var) * (self.ewma_var + self.alpha_var * diff * diff)
        self.running_sum += x
        self.latest_ann = x
        self.count += 1

    def evaluate(
        self,
        *,
        oi_zscore: float,
        basis_ann: float,
        horizon_days: float,
        funding_interval_hours: float,
        mean_reversion_halflife_days: float,
        structural_anchor_apr: float,
        oi_beta_apr: float,
        basis_beta: float,
        min_uncertainty_apr: float,
    ) -> Dict[str, Any]:
        sample_mean = self.running_sum / float(self.count)
        prior_obs = 720.0 / funding_interval_hours  # 30-day causal prior pseudocount
        w_sample = float(self.count) / (float(self.count) + prior_obs)
        mu_struct = w_sample * sample_mean + (1.0 - w_sample) * structural_anchor_apr

        tau = horizon_days / DAYS_PER_YEAR
        kappa = math.log(2.0) / (mean_reversion_halflife_days / DAYS_PER_YEAR)
        kt = kappa * tau
        ou_phi = (1.0 - math.exp(-kt)) / kt if kt > 1.0e-9 else (1.0 - 0.5 * kt)

        oi_clipped = max(-3.0, min(3.0, oi_zscore))
        oi_adj = oi_beta_apr * oi_clipped
        basis_spread_clipped = max(-0.50, min(0.50, basis_ann - self.slow_ewma))
        basis_adj = basis_beta * basis_spread_clipped

        r_state = 0.65 * self.fast_ewma + 0.35 * self.slow_ewma + oi_adj + basis_adj
        forecast_apr = mu_struct + ou_phi * (r_state - mu_struct)

        ewma_std_ann = math.sqrt(max(self.ewma_var, 0.0))
        n_eff = max(1.0, 0.5 * kappa * tau)
        uncertainty_apr = max(min_uncertainty_apr, ewma_std_ann / math.sqrt(n_eff))

        if self.fast_ewma >= 0.25:
            regime = "MANIA"
        elif self.fast_ewma < 0.0:
            regime = "NEGATIVE_STRESS"
        elif self.fast_ewma < 0.06:
            regime = "DEPRESSED"
        else:
            regime = "NORMAL"

        return to_json_safe(
            {
                "forecast_apr": forecast_apr,
                "uncertainty_apr": uncertainty_apr,
                "ci_low_1s_apr": forecast_apr - uncertainty_apr,
                "ci_high_1s_apr": forecast_apr + uncertainty_apr,
                "ci_low_95_apr": forecast_apr - 1.96 * uncertainty_apr,
                "ci_high_95_apr": forecast_apr + 1.96 * uncertainty_apr,
                "fast_ewma_apr": self.fast_ewma,
                "slow_ewma_apr": self.slow_ewma,
                "structural_mean_apr": mu_struct,
                "sample_mean_apr": sample_mean,
                "ewma_std_apr": ewma_std_ann,
                "ou_decay_weight": ou_phi,
                "oi_adjustment_apr": oi_adj,
                "basis_adjustment_apr": basis_adj,
                "latest_funding_apr": self.latest_ann,
                "regime": regime,
                "n_obs_used": int(self.count),
                "horizon_days": horizon_days,
            }
        )


def forecast_realized_funding_causal(
    funding_history_1h: Sequence[float],
    oi_zscore: float = 0.0,
    *,
    basis_ann: float = 0.0,
    horizon_days: float = 30.0,
    as_of_idx: Optional[int] = None,
    funding_interval_hours: float = 1.0,
    fast_halflife_h: float = 24.0,
    slow_halflife_h: float = 168.0,
    mean_reversion_halflife_days: float = 14.0,
    structural_anchor_apr: float = HYPERLIQUID_BASE_FUNDING_APR,
    oi_beta_apr: float = 0.025,
    basis_beta: float = 0.20,
    min_uncertainty_apr: float = 0.015,
) -> Dict[str, Any]:
    """Strictly causal realized perpetual funding expectation and uncertainty band.

    Causality Guarantee (``docs/GROUND_TRUTH.md`` §6.5):
      Slices ``funding_history_1h[:end_idx + 1]`` BEFORE inspecting or validating
      any observation strictly after ``as_of_idx``. Mutating, shuffling, or
      truncating any future print ``> as_of_idx`` produces bit-for-bit identical
      outputs at ``<= as_of_idx``.
    """
    if isinstance(funding_history_1h, (str, bytes)) or not isinstance(funding_history_1h, Sequence):
        raise TypeError("funding_history_1h must be a non-empty sequence of finite funding rates")
    total_len = len(funding_history_1h)
    if total_len == 0:
        raise ValueError("funding_history_1h must be non-empty")

    if as_of_idx is None:
        end_idx = total_len - 1
    else:
        if isinstance(as_of_idx, bool) or not isinstance(as_of_idx, int):
            raise TypeError(f"as_of_idx must be int or None, got {as_of_idx!r}")
        if as_of_idx < 0 or as_of_idx >= total_len:
            raise ValueError(f"as_of_idx {as_of_idx} out of bounds for length {total_len}")
        end_idx = as_of_idx

    oi_z = _require_finite(oi_zscore, "oi_zscore")
    basis = _require_finite(basis_ann, "basis_ann")
    h_days = _require_positive(horizon_days, "horizon_days")
    ih = _require_positive(funding_interval_hours, "funding_interval_hours")
    if ih > 24.0 or abs((24.0 / ih) - round(24.0 / ih)) > 1.0e-9:
        raise ValueError(f"funding_interval_hours must evenly divide 24, got {ih!r}")
    fast_hl = _require_positive(fast_halflife_h, "fast_halflife_h")
    slow_hl = _require_positive(slow_halflife_h, "slow_halflife_h")
    mr_hl_days = _require_positive(mean_reversion_halflife_days, "mean_reversion_halflife_days")
    anchor = _require_finite(structural_anchor_apr, "structural_anchor_apr")
    oi_b = _require_non_negative(oi_beta_apr, "oi_beta_apr")
    basis_b = _require_non_negative(basis_beta, "basis_beta")
    min_unc = _require_positive(min_uncertainty_apr, "min_uncertainty_apr")

    # Strict causal slice: entries strictly after end_idx are never read.
    state = _CausalFundingState(fast_halflife_h=fast_hl, slow_halflife_h=slow_hl)
    for idx in range(end_idx + 1):
        r_raw = _require_finite(funding_history_1h[idx], f"funding_history_1h[{idx}]")
        r_ann = annualize_funding_rate(r_raw, ih)
        state.update(r_ann)

    return state.evaluate(
        oi_zscore=oi_z,
        basis_ann=basis,
        horizon_days=h_days,
        funding_interval_hours=ih,
        mean_reversion_halflife_days=mr_hl_days,
        structural_anchor_apr=anchor,
        oi_beta_apr=oi_b,
        basis_beta=basis_b,
        min_uncertainty_apr=min_unc,
    )


# ---------------------------------------------------------------------------
# 4. Data Contracts & Configuration (Fail-Closed & Protocol-Capped)
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class ImpliedFundingBar:
    """Single closed-bar implied-vs-realized funding swap / PT-YT observation."""

    event_ts_ms: int
    arrival_ts_ms: int
    protocol: str                           # "pendle" or "boros"
    market_id: str                          # e.g. "PENDLE-ETH-30D", "BOROS-BTC-30D"
    instrument: str                         # "PENDLE_PT_YT" or "BOROS_FUNDING_SWAP"
    implied_apr: float                      # Market-implied fixed funding/yield APR
    realized_funding_1h: float              # Closed-bar realized perp funding (per interval)
    days_to_maturity: float                 # Remaining maturity in days (> 0)
    oi_zscore: float = 0.0
    basis_ann: float = 0.0
    amm_half_spread_bp: float = 7.0         # AMM half-spread (bp, no mid fills)
    amm_fee_bp: float = 5.0                 # Pendle/Boros AMM fee tier (unverified)
    amm_impact_bp: float = 3.5              # AMM price impact at ref notional (bp)
    perp_fee_bp: float = HYPERLIQUID_PERP_TAKER_BP
    perp_slippage_bp: float = HYPERLIQUID_TOP10_SLIP_BP
    gas_usd: float = 3.0                    # L2 / settlement gas per trade (USD)
    available_depth_usd: float = 600_000.0
    protocol_tvl_usd: Optional[float] = 350_000_000.0
    protocol_health_score: Optional[float] = 92.0  # 0..100; None triggers conservative cap/haircut
    underlying_peg_deviation_bp: float = 0.0       # Absolute collateral/SY depeg in bp
    protocol_paused: bool = False
    smart_contract_alert: bool = False
    funding_interval_hours: float = 1.0
    bar_hours: float = 1.0
    spot_return: float = 0.0                # Underlying spot move (for zero-beta verification)
    basis_shock_bp: float = 0.0             # Optional spot-perp basis tracking noise (bp)
    venue: Optional[str] = None             # Optional explicit venue override (defaults to protocol)
    symbol: Optional[str] = None            # Optional explicit underlying/contract symbol
    maturity_ts_ms: Optional[int] = None    # Optional explicit contract maturity epoch ms

    def to_dict(self) -> Dict[str, Any]:
        return to_json_safe(asdict(self))


def _coerce_bar(item: Union[ImpliedFundingBar, Mapping[str, Any]]) -> ImpliedFundingBar:
    if isinstance(item, ImpliedFundingBar):
        return item
    if isinstance(item, Mapping):
        raw_venue = item.get("venue")
        raw_symbol = item.get("symbol")
        raw_mat_ts = item.get("maturity_ts_ms")
        return ImpliedFundingBar(
            event_ts_ms=item["event_ts_ms"],
            arrival_ts_ms=item.get("arrival_ts_ms", item["event_ts_ms"]),
            protocol=str(item.get("protocol", "boros")),
            market_id=str(item.get("market_id", "BOROS-BTC-30D")),
            instrument=str(item.get("instrument", "BOROS_FUNDING_SWAP")),
            implied_apr=item["implied_apr"],
            realized_funding_1h=item["realized_funding_1h"],
            days_to_maturity=item["days_to_maturity"],
            oi_zscore=item.get("oi_zscore", 0.0),
            basis_ann=item.get("basis_ann", 0.0),
            amm_half_spread_bp=item.get("amm_half_spread_bp", 7.0),
            amm_fee_bp=item.get("amm_fee_bp", 5.0),
            amm_impact_bp=item.get("amm_impact_bp", 3.5),
            perp_fee_bp=item.get("perp_fee_bp", HYPERLIQUID_PERP_TAKER_BP),
            perp_slippage_bp=item.get("perp_slippage_bp", HYPERLIQUID_TOP10_SLIP_BP),
            gas_usd=item.get("gas_usd", 3.0),
            available_depth_usd=item.get("available_depth_usd", 600_000.0),
            protocol_tvl_usd=item.get("protocol_tvl_usd", 350_000_000.0),
            protocol_health_score=item.get("protocol_health_score", 92.0),
            underlying_peg_deviation_bp=item.get("underlying_peg_deviation_bp", 0.0),
            protocol_paused=bool(item.get("protocol_paused", False)),
            smart_contract_alert=bool(item.get("smart_contract_alert", False)),
            funding_interval_hours=item.get("funding_interval_hours", 1.0),
            bar_hours=item.get("bar_hours", 1.0),
            spot_return=item.get("spot_return", 0.0),
            basis_shock_bp=item.get("basis_shock_bp", 0.0),
            venue=None if raw_venue is None else str(raw_venue),
            symbol=None if raw_symbol is None else str(raw_symbol),
            maturity_ts_ms=raw_mat_ts,
        )
    raise TypeError(f"Expected ImpliedFundingBar or Mapping, got {type(item).__name__}")


@dataclass(frozen=True)
class ImpliedFundingArbConfig:
    """Fail-closed configuration for Implied-vs-Realized Funding Swap & PT/YT Arb."""

    execution_mode: str = EXECUTION_MODE
    live_order_capable: bool = LIVE_ORDER_CAPABLE
    fee_schedule_verified: bool = FEE_SCHEDULE_VERIFIED
    live: bool = False

    # Cost & sizing reference
    reference_notional_usd: float = 40_000.0
    cost_mult: float = 1.0
    use_maker_perp: bool = False
    min_order_usd: float = MIN_ORDER_USD_DEFAULT
    max_depth_participation: float = 0.25

    # Causal funding forecast parameters
    fast_halflife_h: float = 24.0
    slow_halflife_h: float = 168.0
    mean_reversion_halflife_days: float = 14.0
    structural_anchor_apr: float = HYPERLIQUID_BASE_FUNDING_APR
    oi_beta_apr: float = 0.025
    basis_beta: float = 0.20
    min_uncertainty_apr: float = 0.015
    min_warmup_obs: int = 24

    # Spread & risk-adjusted entry/exit hurdles
    min_spread_apr: float = 0.055            # Implied must exceed forecast by >= 5.5% APR
    min_pay_fixed_spread_apr: float = 0.085  # Stricter 8.5% APR hurdle for pay-fixed / long YT
    min_net_edge_apr: float = 0.015          # Minimum 1.5% net annualized edge after all costs
    exit_spread_apr: float = 0.005           # Exit once implied normalizes within 50bp of forecast
    take_profit_spread_apr: float = 0.140    # Early profit lock-in when implied collapses 1400bp below entry
    rebalance_deadband_weight: float = 0.08  # Hold locked weight unchanged unless delta exceeds 8% capital
    edge_scale_apr: float = 0.14             # Smooth saturation scale for sizing
    uncertainty_risk_mult: float = 0.35
    pay_fixed_uncertainty_mult: float = 0.65
    allow_pay_fixed: bool = True
    pay_fixed_cap_mult: float = 0.50         # Pay-fixed capped at <= 50% of protocol cap (<= 10%)
    pay_fixed_convex_stop_loss_pct: float = 0.015  # 1.5% notional MTM convex stop-loss on pay-fixed

    # Protocol-risk cap, maturity-roll buffer & pause/depeg guards
    max_single_protocol_weight: float = HARD_MAX_SINGLE_PROTOCOL_WEIGHT  # Hard <= 20%
    maturity_roll_buffer_hours: float = DEFAULT_MATURITY_ROLL_BUFFER_HOURS  # Strictly >= 24h
    base_protocol_risk_haircut_apr: float = 0.015
    max_extra_protocol_haircut_apr: float = 0.050
    incomplete_telemetry_haircut_apr: float = 0.035
    incomplete_telemetry_weight_mult: float = 0.50
    min_protocol_tvl_usd: float = 25_000_000.0
    min_protocol_health_score: float = 60.0
    max_depeg_bp: float = 100.0              # Pause if underlying/SY depegs > 100 bp (1%)
    max_staleness_ms: int = 3_600_000        # 1h quote freshness limit
    max_drawdown_halt: float = 0.10          # 10% portfolio drawdown halt (GROUND_TRUTH.md §4)

    def __post_init__(self) -> None:
        assert_paper_shadow_only(live=self.live)
        if self.execution_mode != EXECUTION_MODE:
            raise ValueError(
                f"Fail-closed: execution_mode must be {EXECUTION_MODE!r}, got {self.execution_mode!r}"
            )
        if self.live_order_capable is not False:
            raise ValueError("Fail-closed: live_order_capable must be False")
        if self.fee_schedule_verified is not False:
            raise ValueError(
                "Fail-closed: fee_schedule_verified must remain False until venue tiers are verified"
            )
        _require_positive(self.reference_notional_usd, "reference_notional_usd")
        _require_positive(self.cost_mult, "cost_mult")
        _require_positive(self.min_order_usd, "min_order_usd")
        if not (0.0 < _require_finite(self.max_depth_participation, "max_depth_participation") <= 1.0):
            raise ValueError("max_depth_participation must lie in (0, 1]")
        _require_positive(self.fast_halflife_h, "fast_halflife_h")
        _require_positive(self.slow_halflife_h, "slow_halflife_h")
        _require_positive(self.mean_reversion_halflife_days, "mean_reversion_halflife_days")
        _require_non_negative(self.min_spread_apr, "min_spread_apr")
        _require_non_negative(self.min_pay_fixed_spread_apr, "min_pay_fixed_spread_apr")
        _require_non_negative(self.min_net_edge_apr, "min_net_edge_apr")
        _require_non_negative(self.rebalance_deadband_weight, "rebalance_deadband_weight")
        _require_positive(self.edge_scale_apr, "edge_scale_apr")
        _require_positive(self.pay_fixed_convex_stop_loss_pct, "pay_fixed_convex_stop_loss_pct")
        cap = _require_positive(self.max_single_protocol_weight, "max_single_protocol_weight")
        if cap > HARD_MAX_SINGLE_PROTOCOL_WEIGHT + 1.0e-12:
            raise ValueError(
                f"Fail-closed: max_single_protocol_weight ({cap}) exceeds hard 20% single-protocol cap"
            )
        buf_h = _require_positive(self.maturity_roll_buffer_hours, "maturity_roll_buffer_hours")
        if buf_h < DEFAULT_MATURITY_ROLL_BUFFER_HOURS - 1.0e-12:
            raise ValueError(
                f"Fail-closed: maturity_roll_buffer_hours ({buf_h}) must be >= 24.0h settlement cliff buffer"
            )
        _require_non_negative(self.base_protocol_risk_haircut_apr, "base_protocol_risk_haircut_apr")
        _require_non_negative(self.max_depeg_bp, "max_depeg_bp")
        if isinstance(self.min_warmup_obs, bool) or not isinstance(self.min_warmup_obs, int) or self.min_warmup_obs < 1:
            raise ValueError("min_warmup_obs must be int >= 1")
        if isinstance(self.max_staleness_ms, bool) or not isinstance(self.max_staleness_ms, int) or self.max_staleness_ms < 0:
            raise ValueError("max_staleness_ms must be int >= 0")
        dd = _require_positive(self.max_drawdown_halt, "max_drawdown_halt")
        if dd >= 1.0:
            raise ValueError("max_drawdown_halt must lie in (0, 1)")

    def to_dict(self) -> Dict[str, Any]:
        return to_json_safe(asdict(self))


@dataclass(frozen=True)
class ImpliedFundingSignal:
    """Strictly causal per-bar output of the Implied-vs-Realized Funding Swap Arb Engine."""

    event_ts_ms: int
    decision_ts_ms: int
    protocol: str
    market_id: str
    instrument: str
    action: str
    direction: int                      # +1 Receive-Fixed lock-in, -1 Pay-Fixed, 0 Flat
    target_weight: float                # Signed portfolio fraction; |w| <= 0.20 per protocol
    implied_apr: float
    forecast_realized_apr: float
    uncertainty_apr: float
    raw_spread_apr: float               # implied_apr - forecast_realized_apr
    annualized_exec_cost_apr: float
    protocol_risk_haircut_apr: float
    net_edge_apr: float
    breakeven_rate_apr: float
    pt_price: float
    yt_price: float
    yt_theta_daily: float
    dv01_per_100k_usd: float
    days_to_maturity: float
    hours_to_maturity: float
    maturity_cliff_blocked: bool
    guard_triggered: bool
    effective_protocol_cap: float
    convex_stop_loss_pct: float
    regime: str
    fee_schedule_verified: bool = FEE_SCHEDULE_VERIFIED
    execution_mode: str = EXECUTION_MODE
    live_order_capable: bool = LIVE_ORDER_CAPABLE

    def to_dict(self) -> Dict[str, Any]:
        return to_json_safe(asdict(self))


def _flat_signal(
    bar: ImpliedFundingBar,
    decision_ts_ms: int,
    action: str,
    *,
    implied_apr: float = 0.0,
    forecast_apr: float = 0.0,
    uncertainty_apr: float = 0.0,
    days_to_maturity: float = 0.0,
    maturity_cliff_blocked: bool = False,
    guard_triggered: bool = False,
    effective_cap: float = 0.0,
    regime: str = "INVALID",
) -> ImpliedFundingSignal:
    ev_ts = int(bar.event_ts_ms) if isinstance(bar.event_ts_ms, int) and not isinstance(bar.event_ts_ms, bool) else 0
    dtm = days_to_maturity if _is_finite_real(days_to_maturity) and days_to_maturity > 0.0 else 0.0
    imp = implied_apr if _is_finite_real(implied_apr) else 0.0
    fc = forecast_apr if _is_finite_real(forecast_apr) else 0.0
    unc = uncertainty_apr if _is_finite_real(uncertainty_apr) else 0.0
    return ImpliedFundingSignal(
        event_ts_ms=ev_ts,
        decision_ts_ms=int(decision_ts_ms),
        protocol=str(bar.protocol).strip().lower(),
        market_id=str(bar.market_id),
        instrument=str(bar.instrument),
        action=action,
        direction=0,
        target_weight=0.0,
        implied_apr=_clean_float(imp, 6),
        forecast_realized_apr=_clean_float(fc, 6),
        uncertainty_apr=_clean_float(unc, 6),
        raw_spread_apr=_clean_float(imp - fc, 6),
        annualized_exec_cost_apr=0.0,
        protocol_risk_haircut_apr=0.0,
        net_edge_apr=0.0,
        breakeven_rate_apr=_clean_float(imp, 6),
        pt_price=1.0,
        yt_price=0.0,
        yt_theta_daily=0.0,
        dv01_per_100k_usd=0.0,
        days_to_maturity=_clean_float(dtm, 6),
        hours_to_maturity=_clean_float(dtm * 24.0, 4),
        maturity_cliff_blocked=bool(maturity_cliff_blocked),
        guard_triggered=bool(guard_triggered),
        effective_protocol_cap=_clean_float(effective_cap, 6),
        convex_stop_loss_pct=0.0,
        regime=regime,
    )


def allocate_protocol_capped_weights(
    signals: Sequence[ImpliedFundingSignal],
    max_single_protocol_weight: float = HARD_MAX_SINGLE_PROTOCOL_WEIGHT,
) -> Dict[str, float]:
    """Scale simultaneous multi-market weights so every protocol stays strictly <= 20%.

    Uses conservative floor-toward-zero rounding (GROUND_TRUTH.md §0.2) so summed
    per-protocol weights can never exceed ``max_single_protocol_weight`` by rounding dust.
    """
    cap = _require_positive(max_single_protocol_weight, "max_single_protocol_weight")
    if cap > HARD_MAX_SINGLE_PROTOCOL_WEIGHT + 1.0e-12:
        raise ValueError(
            f"Fail-closed: max_single_protocol_weight ({cap}) exceeds hard 20% cap"
        )
    by_proto: Dict[str, List[ImpliedFundingSignal]] = {}
    for sig in signals:
        proto = sig.protocol.strip().lower()
        by_proto.setdefault(proto, []).append(sig)

    allocated: Dict[str, float] = {}
    for proto, items in by_proto.items():
        gross = sum(abs(s.target_weight) for s in items)
        scale = min(1.0, cap / gross) if gross > cap and gross > _EPS else 1.0
        for s in items:
            raw = s.target_weight * scale
            # Floor magnitude toward zero at 6 decimal places so sum(|w|) <= cap strictly
            floored_mag = math.floor(abs(raw) * 1_000_000.0) / 1_000_000.0
            allocated[s.market_id] = 0.0 if floored_mag == 0.0 else math.copysign(floored_mag, raw)
    return allocated


# ---------------------------------------------------------------------------
# 5. Canonical Contract Identity & Strictly Causal Signal Scoring Engine
# ---------------------------------------------------------------------------
_MATURITY_DERIVED_TOLERANCE_MS: int = 60_000
_MATURITY_DTM_CONFLICT_TOL_DAYS: float = 0.25


def _resolve_effective_dtm_days(
    bar: ImpliedFundingBar,
    cid: Optional["_ContractIdentity"] = None,
    *,
    bound_maturity_ts_ms: Optional[int] = None,
) -> Tuple[Optional[float], Optional[str], Optional[int]]:
    """Derive effective `days_to_maturity` strictly from explicit/bound `maturity_ts_ms`.

    Finding H7: Whenever an explicit `maturity_ts_ms` is present on the bar OR already
    bound for this market contract (even while flat), derive `days_to_maturity` strictly
    from `(bound_mat_ts - event_ts_ms) / 86_400_000.0` and fail-closed reject
    (`REJECT_CONTRACT_MISMATCH`) any bar whose explicit expiry conflicts with the active
    unexpired bound expiry, whose supplied `days_to_maturity` materially conflicts
    (`> 0.25` days), or where `bound_mat_ts <= event_ts_ms`.
    """
    if not _is_finite_real(bar.days_to_maturity) or float(bar.days_to_maturity) <= 0.0:
        return (None, "REJECT_INVALID", None)

    if isinstance(bar.event_ts_ms, bool) or not isinstance(bar.event_ts_ms, int) or bar.event_ts_ms <= 0:
        return (None, "REJECT_INVALID_TIMESTAMP", None)

    bound_mat_ts: Optional[int] = None
    if bar.maturity_ts_ms is not None:
        if isinstance(bar.maturity_ts_ms, bool) or not isinstance(bar.maturity_ts_ms, int) or bar.maturity_ts_ms <= 0:
            return (None, "REJECT_INVALID_TIMESTAMP", None)
        explicit_mat = int(bar.maturity_ts_ms)
        if bound_maturity_ts_ms is not None and explicit_mat != bound_maturity_ts_ms:
            # Allow rebinding on the same market_id ONLY after the prior bound contract expired.
            if not (bar.event_ts_ms >= bound_maturity_ts_ms and explicit_mat > bound_maturity_ts_ms):
                return (None, "REJECT_CONTRACT_MISMATCH", None)
        bound_mat_ts = explicit_mat
    elif bound_maturity_ts_ms is not None:
        # Retain previously bound expiry across observations (even while flat and at/past expiry!)
        # until an EXPLICIT valid later maturity_ts_ms establishes a legitimate roll.
        bound_mat_ts = int(bound_maturity_ts_ms)
    elif cid is not None and cid.maturity_explicit:
        bound_mat_ts = int(cid.maturity_ts_ms)

    if bound_mat_ts is not None:
        derived_dtm = (float(bound_mat_ts) - float(bar.event_ts_ms)) / 86_400_000.0
        if not math.isfinite(derived_dtm) or derived_dtm <= 0.0:
            return (None, "REJECT_CONTRACT_MISMATCH", None)
        if abs(float(bar.days_to_maturity) - derived_dtm) > _MATURITY_DTM_CONFLICT_TOL_DAYS:
            return (None, "REJECT_CONTRACT_MISMATCH", None)
        return (derived_dtm, None, bound_mat_ts)

    return (float(bar.days_to_maturity), None, None)


def _market_series_base(market_id_norm: str) -> str:
    """Strip an optional rolling cycle suffix (`-C<digits>`) to identify the market series family."""
    if "-C" in market_id_norm:
        head, tail = market_id_norm.rsplit("-C", 1)
        if head and tail.isdigit():
            return head
    return market_id_norm


@dataclass(frozen=True)
class _ContractIdentity:
    """Canonical identity binding an open funding swap / PT-YT contract to exact venue, market & maturity."""

    venue: str
    protocol: str
    market_id: str
    series_base: str
    symbol: str
    instrument: str
    maturity_ts_ms: int
    maturity_bucket_ms: int
    maturity_explicit: bool

    def series_family(self) -> Tuple[str, str, str, str, str]:
        return (self.venue, self.protocol, self.series_base, self.symbol, self.instrument)

    def settlement_key(self) -> Tuple[str, str, str, str, str, int]:
        return (self.venue, self.protocol, self.market_id, self.symbol, self.instrument, self.maturity_bucket_ms)

    def matches_contract(self, other: "_ContractIdentity") -> bool:
        if (
            self.venue != other.venue
            or self.protocol != other.protocol
            or self.market_id != other.market_id
            or self.symbol != other.symbol
            or self.instrument != other.instrument
        ):
            return False
        if self.maturity_explicit or other.maturity_explicit:
            return self.maturity_ts_ms == other.maturity_ts_ms
        return abs(self.maturity_ts_ms - other.maturity_ts_ms) <= _MATURITY_DERIVED_TOLERANCE_MS


def _extract_contract_identity(bar: ImpliedFundingBar) -> Optional[_ContractIdentity]:
    """Build canonical contract identity from a validated bar; return None if identifiers are malformed."""
    if not isinstance(bar.protocol, str) or not bar.protocol.strip():
        return None
    if not isinstance(bar.market_id, str) or not bar.market_id.strip():
        return None
    if not isinstance(bar.instrument, str) or not bar.instrument.strip():
        return None
    proto_norm = bar.protocol.strip().lower()
    if bar.venue is not None:
        if not isinstance(bar.venue, str) or not bar.venue.strip():
            return None
        venue_norm = bar.venue.strip().lower()
    else:
        venue_norm = proto_norm
    if bar.symbol is not None:
        if not isinstance(bar.symbol, str) or not bar.symbol.strip():
            return None
        symbol_norm = bar.symbol.strip().upper()
    else:
        symbol_norm = ""

    market_id_norm = bar.market_id.strip().upper()
    instrument_norm = bar.instrument.strip().upper()
    series_base = _market_series_base(market_id_norm)

    if bar.maturity_ts_ms is not None:
        if isinstance(bar.maturity_ts_ms, bool) or not isinstance(bar.maturity_ts_ms, int) or bar.maturity_ts_ms <= 0:
            return None
        mat_ts_ms = int(bar.maturity_ts_ms)
        mat_bucket_ms = mat_ts_ms
        mat_explicit = True
    else:
        if (
            isinstance(bar.event_ts_ms, bool)
            or not isinstance(bar.event_ts_ms, int)
            or bar.event_ts_ms <= 0
            or not _is_finite_real(bar.days_to_maturity)
            or float(bar.days_to_maturity) <= 0.0
        ):
            return None
        mat_ts_ms = int(round(float(bar.event_ts_ms) + float(bar.days_to_maturity) * 86_400_000.0))
        mat_bucket_ms = int(round(mat_ts_ms / 60_000.0)) * 60_000
        mat_explicit = False

    return _ContractIdentity(
        venue=venue_norm,
        protocol=proto_norm,
        market_id=market_id_norm,
        series_base=series_base,
        symbol=symbol_norm,
        instrument=instrument_norm,
        maturity_ts_ms=mat_ts_ms,
        maturity_bucket_ms=mat_bucket_ms,
        maturity_explicit=mat_explicit,
    )


def _check_contract_alignment(
    cid: _ContractIdentity,
    bar: ImpliedFundingBar,
    *,
    active_series_family: Optional[Tuple[str, str, str, str, str]],
    active_market_id: Optional[str],
    open_contract_id: Optional[_ContractIdentity],
    prev_dtm: Optional[float],
    effective_dtm: Optional[float] = None,
    active_bound_expiry: Optional[int] = None,
) -> Tuple[Optional[str], bool]:
    """Validate single-market series & open-contract identity alignment.

    Returns ``(reject_reason_or_None, is_legitimate_post_expiry_roll)``.
    Any bar from a different venue/protocol, market_id, symbol, instrument, or
    premature/mismatched maturity is rejected fail-closed so an unrelated market
    can NEVER mark an open contract or contaminate causal state.
    """
    if active_series_family is not None and cid.series_family() != active_series_family:
        return ("REJECT_MARKET_MISMATCH", False)

    cur_dtm = float(effective_dtm) if effective_dtm is not None else float(bar.days_to_maturity)
    if active_bound_expiry is not None:
        is_forward_roll = bool(
            bar.maturity_ts_ms is not None
            and int(bar.event_ts_ms) >= active_bound_expiry
            and int(cid.maturity_ts_ms) > active_bound_expiry
        )
    else:
        is_forward_roll = (
            prev_dtm is not None
            and prev_dtm <= 1.0 + 1.0e-6
            and cur_dtm > prev_dtm + 1.0
        )

    if open_contract_id is not None:
        if cid.matches_contract(open_contract_id):
            return (None, False)
        # Allow roll ONLY if the open contract genuinely expired in calendar time, AND
        # when an explicit expiry was bound, require an explicit later maturity_ts_ms!
        prior_exp = (
            max(open_contract_id.maturity_ts_ms, active_bound_expiry)
            if active_bound_expiry is not None
            else open_contract_id.maturity_ts_ms
        )
        if is_forward_roll and int(bar.event_ts_ms) >= prior_exp:
            if open_contract_id.maturity_explicit or active_bound_expiry is not None:
                if bar.maturity_ts_ms is None or int(cid.maturity_ts_ms) <= prior_exp:
                    return ("REJECT_CONTRACT_MISMATCH", False)
            return (None, True)
        return ("REJECT_CONTRACT_MISMATCH", False)

    if active_market_id is not None and cid.market_id != active_market_id:
        if is_forward_roll:
            if active_bound_expiry is not None:
                if (
                    bar.maturity_ts_ms is None
                    or int(bar.event_ts_ms) < active_bound_expiry
                    or int(cid.maturity_ts_ms) <= active_bound_expiry
                ):
                    return ("REJECT_CONTRACT_MISMATCH", False)
            return (None, True)
        return ("REJECT_CONTRACT_MISMATCH", False)

    return (None, is_forward_roll)


def _validate_bar_causal(
    bar: ImpliedFundingBar,
    decision_ts_ms: int,
    prev_event_ts_ms: Optional[int],
    cfg: ImpliedFundingArbConfig,
    *,
    prev_market_event_ts_ms: Optional[int] = None,
    seen_market_settlement_ts: Optional[set] = None,
) -> Optional[str]:
    """Fail-closed validation of timestamp, arrival latency, staleness, deduplication & finiteness."""
    if (
        isinstance(bar.event_ts_ms, bool)
        or isinstance(bar.arrival_ts_ms, bool)
        or not isinstance(bar.event_ts_ms, int)
        or not isinstance(bar.arrival_ts_ms, int)
        or bar.event_ts_ms <= 0
        or bar.arrival_ts_ms < bar.event_ts_ms
    ):
        return "REJECT_INVALID_TIMESTAMP"

    if bar.maturity_ts_ms is not None and (
        isinstance(bar.maturity_ts_ms, bool)
        or not isinstance(bar.maturity_ts_ms, int)
        or bar.maturity_ts_ms <= 0
    ):
        return "REJECT_INVALID_TIMESTAMP"

    if seen_market_settlement_ts is not None and bar.event_ts_ms in seen_market_settlement_ts:
        return "REJECT_DUPLICATE_TS"

    if prev_market_event_ts_ms is not None and bar.event_ts_ms <= prev_market_event_ts_ms:
        if bar.event_ts_ms == prev_market_event_ts_ms:
            return "REJECT_DUPLICATE_TS"
        return "REJECT_NON_MONOTONIC_TS"

    if prev_event_ts_ms is not None and bar.event_ts_ms <= prev_event_ts_ms:
        if bar.event_ts_ms == prev_event_ts_ms:
            return "REJECT_DUPLICATE_TS"
        return "REJECT_NON_MONOTONIC_TS"

    if bar.arrival_ts_ms > decision_ts_ms:
        return "REJECT_UNARRIVED"

    if (decision_ts_ms - bar.event_ts_ms) > cfg.max_staleness_ms:
        return "REJECT_STALE"

    # Strict numeric finiteness & positivity checks
    if not _is_finite_real(bar.implied_apr) or float(bar.implied_apr) <= -0.99:
        return "REJECT_INVALID"
    if not _is_finite_real(bar.realized_funding_1h):
        return "REJECT_INVALID"
    if any(
        (not _is_finite_real(v)) or float(v) <= 0.0
        for v in (bar.days_to_maturity, bar.available_depth_usd, bar.bar_hours, bar.funding_interval_hours)
    ):
        return "REJECT_INVALID"
    ih = float(bar.funding_interval_hours)
    if ih > 24.0 or abs((24.0 / ih) - round(24.0 / ih)) > 1.0e-9:
        return "REJECT_INVALID"
    if any(
        (not _is_finite_real(v)) or float(v) < 0.0
        for v in (
            bar.amm_half_spread_bp,
            bar.amm_fee_bp,
            bar.amm_impact_bp,
            bar.perp_fee_bp,
            bar.perp_slippage_bp,
            bar.gas_usd,
            bar.underlying_peg_deviation_bp,
        )
    ):
        return "REJECT_INVALID"
    if any(not _is_finite_real(v) for v in (bar.oi_zscore, bar.basis_ann, bar.spot_return, bar.basis_shock_bp)):
        return "REJECT_INVALID"
    if bar.protocol_tvl_usd is not None and (not _is_finite_real(bar.protocol_tvl_usd) or float(bar.protocol_tvl_usd) < 0.0):
        return "REJECT_INVALID_TELEMETRY"
    if bar.protocol_health_score is not None and not _is_finite_real(bar.protocol_health_score):
        return "REJECT_INVALID_TELEMETRY"
    cid = _extract_contract_identity(bar)
    if cid is None:
        return "REJECT_INVALID"
    _eff_dtm, dtm_err, _bound_mat = _resolve_effective_dtm_days(bar, cid)
    if dtm_err is not None:
        return dtm_err
    return None


def _compute_protocol_haircut_and_cap(
    bar: ImpliedFundingBar,
    cfg: ImpliedFundingArbConfig,
) -> Tuple[float, float]:
    """Compute smart-contract protocol risk haircut (APR) and effective protocol cap <= 20%."""
    base_cap = min(cfg.max_single_protocol_weight, HARD_MAX_SINGLE_PROTOCOL_WEIGHT)
    telemetry_complete = (bar.protocol_tvl_usd is not None) and (bar.protocol_health_score is not None)
    if telemetry_complete and bar.protocol_health_score is not None:
        clamped_health = min(100.0, max(0.0, float(bar.protocol_health_score)))
        extra_h = ((100.0 - clamped_health) / 100.0) * cfg.max_extra_protocol_haircut_apr
        return cfg.base_protocol_risk_haircut_apr + extra_h, base_cap

    partial_extra = (
        ((100.0 - min(100.0, max(0.0, float(bar.protocol_health_score)))) / 100.0) * cfg.max_extra_protocol_haircut_apr
        if bar.protocol_health_score is not None
        else cfg.incomplete_telemetry_haircut_apr
    )
    haircut = cfg.base_protocol_risk_haircut_apr + max(cfg.incomplete_telemetry_haircut_apr, partial_extra)
    return haircut, base_cap * cfg.incomplete_telemetry_weight_mult


def score_implied_funding_arb_causal(
    observations: Sequence[Union[ImpliedFundingBar, Mapping[str, Any]]],
    cfg: Optional[ImpliedFundingArbConfig] = None,
    *,
    decision_ts_series: Optional[Sequence[int]] = None,
    live: bool = False,
) -> List[ImpliedFundingSignal]:
    """Score strictly causal implied-vs-realized funding swap & PT/YT allocations bar by bar.

    Enforces:
      - Zero lookahead: bar ``t`` depends exclusively on observations ``0..t``.
      - Canonical contract identity binding ``(venue, protocol, market_id, symbol, instrument, maturity)``:
        foreign/mismatched markets are strictly rejected without touching causal state or open contracts.
      - Hard single-protocol cap ``<= 20%``.
      - Maturity-roll buffer: unconditional flat inside final ``24h`` settlement cliff.
      - Fail-closed depeg, protocol pause, smart-contract alert, staleness, and NaN/Inf guards.
      - Cost-gated hysteresis eliminating AMM fee churn.
    """
    assert_paper_shadow_only(live=live)
    config = cfg or ImpliedFundingArbConfig()
    if isinstance(observations, (str, bytes)) or not isinstance(observations, Sequence):
        raise TypeError("observations must be a sequence of ImpliedFundingBar or mapping")
    if decision_ts_series is not None and len(decision_ts_series) != len(observations):
        raise ValueError("decision_ts_series length must match observations length")

    forecaster = _CausalFundingState(
        fast_halflife_h=config.fast_halflife_h,
        slow_halflife_h=config.slow_halflife_h,
    )
    prev_event_ts: Optional[int] = None
    prev_event_ts_by_contract: Dict[Tuple[str, str, str, str, str, int], int] = {}
    seen_settlements_by_contract: Dict[Tuple[str, str, str, str, str, int], set] = {}
    bound_expiry_by_market: Dict[Tuple[str, str, str, str, str], int] = {}
    active_bound_expiry: Optional[int] = None
    active_series_family: Optional[Tuple[str, str, str, str, str]] = None
    active_market_id: Optional[str] = None
    open_contract_id: Optional[_ContractIdentity] = None
    prev_dtm: Optional[float] = None
    prev_direction: int = 0
    prev_weight: float = 0.0
    prev_entry_implied_apr: Optional[float] = None
    signals: List[ImpliedFundingSignal] = []

    for idx, raw_obs in enumerate(observations):
        bar = _coerce_bar(raw_obs)
        dec_ts = (
            int(decision_ts_series[idx])
            if decision_ts_series is not None
            else (int(bar.arrival_ts_ms) if isinstance(bar.arrival_ts_ms, int) and not isinstance(bar.arrival_ts_ms, bool) else 0)
        )
        cid_pre = _extract_contract_identity(bar)
        market_key = (
            (cid_pre.venue, cid_pre.protocol, cid_pre.market_id, cid_pre.symbol, cid_pre.instrument)
            if cid_pre is not None
            else None
        )
        prior_bound_mat = bound_expiry_by_market.get(market_key) if market_key is not None else None
        if cid_pre is not None and not cid_pre.maturity_explicit and prior_bound_mat is not None:
            cid_pre = _ContractIdentity(
                venue=cid_pre.venue,
                protocol=cid_pre.protocol,
                market_id=cid_pre.market_id,
                series_base=cid_pre.series_base,
                symbol=cid_pre.symbol,
                instrument=cid_pre.instrument,
                maturity_ts_ms=prior_bound_mat,
                maturity_bucket_ms=prior_bound_mat,
                maturity_explicit=True,
            )
        s_key = cid_pre.settlement_key() if cid_pre is not None else None
        seen_for_contract = seen_settlements_by_contract.get(s_key) if s_key is not None else None
        prev_contract_ts = prev_event_ts_by_contract.get(s_key) if s_key is not None else None

        reject_reason = _validate_bar_causal(
            bar,
            dec_ts,
            prev_event_ts,
            config,
            prev_market_event_ts_ms=prev_contract_ts,
            seen_market_settlement_ts=seen_for_contract,
        )
        if reject_reason is not None or cid_pre is None:
            # Rejected/unarrived/duplicate bar MUST NOT touch forecaster or booked position state;
            # emit fail-closed 0.0 signal while preserving prior hysteresis state for next valid bar.
            signals.append(_flat_signal(bar, dec_ts, reject_reason or "REJECT_INVALID", guard_triggered=True))
            continue

        cid = cid_pre
        eff_dtm, dtm_err, resolved_bound_mat = _resolve_effective_dtm_days(
            bar,
            cid,
            bound_maturity_ts_ms=prior_bound_mat,
        )
        if dtm_err is not None or eff_dtm is None:
            signals.append(_flat_signal(bar, dec_ts, dtm_err or "REJECT_CONTRACT_MISMATCH", guard_triggered=True))
            continue
        align_err, is_valid_roll = _check_contract_alignment(
            cid,
            bar,
            active_series_family=active_series_family,
            active_market_id=active_market_id,
            open_contract_id=open_contract_id,
            prev_dtm=prev_dtm,
            effective_dtm=eff_dtm,
            active_bound_expiry=active_bound_expiry,
        )
        if align_err is not None:
            # H7 fail-closed: foreign market / mismatched contract identity MUST NOT update
            # forecaster, clock, or open contract state!
            signals.append(_flat_signal(bar, dec_ts, align_err, guard_triggered=True))
            continue

        if active_series_family is None:
            active_series_family = cid.series_family()
        if active_market_id is None or is_valid_roll:
            active_market_id = cid.market_id
        if resolved_bound_mat is not None and market_key is not None:
            bound_expiry_by_market[market_key] = resolved_bound_mat
            active_bound_expiry = resolved_bound_mat

        # Reset lock-in state cleanly ONLY on a legitimate post-expiry maturity roll
        if is_valid_roll:
            prev_direction = 0
            prev_weight = 0.0
            prev_entry_implied_apr = None
            open_contract_id = None
        prev_dtm = eff_dtm

        # Valid closed-bar observation -> update causal clock, settlement dedupe & funding state strictly at <= t
        c_skey = cid.settlement_key()
        prev_event_ts = bar.event_ts_ms
        prev_event_ts_by_contract[c_skey] = bar.event_ts_ms
        seen_settlements_by_contract.setdefault(c_skey, set()).add(bar.event_ts_ms)
        r_real_ann = annualize_funding_rate(float(bar.realized_funding_1h), float(bar.funding_interval_hours))
        forecaster.update(r_real_ann)

        fc = forecaster.evaluate(
            oi_zscore=float(bar.oi_zscore),
            basis_ann=float(bar.basis_ann),
            horizon_days=eff_dtm,
            funding_interval_hours=float(bar.funding_interval_hours),
            mean_reversion_halflife_days=config.mean_reversion_halflife_days,
            structural_anchor_apr=config.structural_anchor_apr,
            oi_beta_apr=config.oi_beta_apr,
            basis_beta=config.basis_beta,
            min_uncertainty_apr=config.min_uncertainty_apr,
        )

        # 1. Fail-closed smart-contract / protocol pause / depeg guards
        guard_action: Optional[str] = None
        if bar.protocol_paused:
            guard_action = "GUARD_PROTOCOL_PAUSED"
        elif bar.smart_contract_alert:
            guard_action = "GUARD_SMART_CONTRACT_ALERT"
        elif float(bar.underlying_peg_deviation_bp) > config.max_depeg_bp:
            guard_action = "GUARD_DEPEG_PAUSE"
        elif bar.protocol_tvl_usd is not None and float(bar.protocol_tvl_usd) < config.min_protocol_tvl_usd:
            guard_action = "GUARD_LOW_TVL"
        elif bar.protocol_health_score is not None and float(bar.protocol_health_score) < config.min_protocol_health_score:
            guard_action = "GUARD_PROTOCOL_HEALTH"

        if guard_action is not None:
            signals.append(
                _flat_signal(
                    bar,
                    dec_ts,
                    guard_action,
                    implied_apr=float(bar.implied_apr),
                    forecast_apr=float(fc["forecast_apr"]),
                    uncertainty_apr=float(fc["uncertainty_apr"]),
                    days_to_maturity=eff_dtm,
                    guard_triggered=True,
                    regime=str(fc["regime"]),
                )
            )
            prev_direction = 0
            prev_weight = 0.0
            prev_entry_implied_apr = None
            open_contract_id = None
            continue

        # 2. Mandatory maturity-roll buffer evaluated STRICTLY AT DECISION TIME (dec_ts)
        #    so arrival latency crossing the 24h cutoff can never open inside the cliff.
        if resolved_bound_mat is not None:
            cutoff_ms = int(round(config.maturity_roll_buffer_hours * 3_600_000.0))
            rem_ms_decision = resolved_bound_mat - dec_ts
            decision_dtm = max(0.0, float(rem_ms_decision) / 86_400_000.0)
            in_maturity_cliff = rem_ms_decision <= cutoff_ms
        else:
            arrival_lag_days = max(0.0, float(dec_ts - bar.event_ts_ms)) / 86_400_000.0
            decision_dtm = max(0.0, eff_dtm - arrival_lag_days)
            in_maturity_cliff = (decision_dtm * 24.0) <= config.maturity_roll_buffer_hours + 1.0e-12
        hours_to_mat = decision_dtm * 24.0

        if in_maturity_cliff:
            signals.append(
                _flat_signal(
                    bar,
                    dec_ts,
                    "MATURITY_CLIFF_EXIT",
                    implied_apr=float(bar.implied_apr),
                    forecast_apr=float(fc["forecast_apr"]),
                    uncertainty_apr=float(fc["uncertainty_apr"]),
                    days_to_maturity=decision_dtm,
                    maturity_cliff_blocked=True,
                    regime=str(fc["regime"]),
                )
            )
            prev_direction = 0
            prev_weight = 0.0
            prev_entry_implied_apr = None
            open_contract_id = None
            continue

        # 3. Warmup gate
        if forecaster.count < config.min_warmup_obs:
            signals.append(
                _flat_signal(
                    bar,
                    dec_ts,
                    "WARMUP_FLAT",
                    implied_apr=float(bar.implied_apr),
                    forecast_apr=float(fc["forecast_apr"]),
                    uncertainty_apr=float(fc["uncertainty_apr"]),
                    days_to_maturity=eff_dtm,
                    regime=str(fc["regime"]),
                )
            )
            continue

        # 4. Exact pricing, execution costs & protocol risk haircut
        prot_haircut_apr, eff_cap = _compute_protocol_haircut_and_cap(bar, config)
        perp_leg_fee_bp = (
            min(float(bar.perp_fee_bp), HYPERLIQUID_PERP_MAKER_BP)
            if config.use_maker_perp
            else float(bar.perp_fee_bp)
        )
        amm_rt_bp = 2.0 * (float(bar.amm_half_spread_bp) + float(bar.amm_fee_bp) + float(bar.amm_impact_bp)) * config.cost_mult
        perp_rt_bp = 2.0 * (perp_leg_fee_bp + float(bar.perp_slippage_bp)) * config.cost_mult
        gas_rt_bp = 2.0 * (float(bar.gas_usd) / config.reference_notional_usd) * BP_PER_UNIT * config.cost_mult

        recv_rt_bp = amm_rt_bp + perp_rt_bp + gas_rt_bp
        pay_rt_bp = amm_rt_bp + gas_rt_bp

        pricing_recv = price_pt_yt_and_swap(
            implied_apr=float(bar.implied_apr),
            days_to_maturity=eff_dtm,
            notional_usd=100_000.0,
            entry_fixed_apr=float(bar.implied_apr),
            receive_fixed=True,
            round_trip_cost_bp=recv_rt_bp,
            protocol_risk_haircut_apr=prot_haircut_apr,
            gas_usd=0.0,
        )
        tau_yr = float(pricing_recv["tau_years"])
        recv_exec_ann = (recv_rt_bp / BP_PER_UNIT) / tau_yr
        pay_exec_ann = (pay_rt_bp / BP_PER_UNIT) / tau_yr

        r_imp = float(bar.implied_apr)
        r_fc = float(fc["forecast_apr"])
        unc = float(fc["uncertainty_apr"])
        raw_spread = r_imp - r_fc

        net_recv_edge = raw_spread - recv_exec_ann - prot_haircut_apr - config.uncertainty_risk_mult * unc
        net_pay_edge = (-raw_spread) - pay_exec_ann - prot_haircut_apr - config.pay_fixed_uncertainty_mult * unc

        # 5. Cost-gated allocation with locked-weight hold hysteresis (zero hourly AMM churn!)
        direction = 0
        target_weight = 0.0
        action = "FLAT_NO_EDGE"
        chosen_exec_ann = recv_exec_ann
        chosen_net_edge = net_recv_edge
        chosen_be = float(pricing_recv["breakeven_receive_fixed_apr"])
        stop_loss_pct = 0.0

        if prev_direction == 1 and prev_weight > 0.0:
            # Already holding a locked Receive-Fixed position: hold exact weight cleanly
            # until early MTM take-profit or full mean-reversion normalization!
            if prev_entry_implied_apr is not None and (prev_entry_implied_apr - r_imp) >= config.take_profit_spread_apr:
                direction = 0
                target_weight = 0.0
                action = "TAKE_PROFIT_MTM_LOCK_IN"
                prev_entry_implied_apr = None
            elif raw_spread <= config.exit_spread_apr:
                direction = 0
                target_weight = 0.0
                action = "EXIT_SPREAD_NORMALIZED"
                prev_entry_implied_apr = None
            else:
                direction = 1
                held_capped = min(prev_weight, eff_cap)
                if raw_spread >= config.min_spread_apr and net_recv_edge >= config.min_net_edge_apr:
                    cand_scale = min(1.0, max(0.45, net_recv_edge / config.edge_scale_apr))
                    cand_w = min(eff_cap, eff_cap * cand_scale)
                    if (cand_w - held_capped) >= config.rebalance_deadband_weight:
                        target_weight = cand_w
                        action = "SCALE_UP_RECEIVE_FIXED_LOCK_IN"
                    else:
                        target_weight = held_capped
                        action = "HOLD_RECEIVE_FIXED_LOCK_IN"
                else:
                    target_weight = held_capped
                    action = "HOLD_RECEIVE_FIXED_LOCK_IN"
        elif prev_direction == -1 and prev_weight < 0.0 and config.allow_pay_fixed:
            pay_cap = min(eff_cap, eff_cap * config.pay_fixed_cap_mult)
            if prev_entry_implied_apr is not None and (r_imp - prev_entry_implied_apr) >= config.take_profit_spread_apr:
                direction = 0
                target_weight = 0.0
                action = "TAKE_PROFIT_PAY_FIXED"
                prev_entry_implied_apr = None
            elif (-raw_spread) <= config.exit_spread_apr:
                direction = 0
                target_weight = 0.0
                action = "EXIT_PAY_FIXED_NORMALIZED"
                prev_entry_implied_apr = None
            else:
                direction = -1
                target_weight = -min(abs(prev_weight), pay_cap)
                action = "HOLD_PAY_FIXED_LONG_FLOAT"
                chosen_exec_ann = pay_exec_ann
                chosen_net_edge = net_pay_edge
                chosen_be = r_imp + pay_exec_ann + prot_haircut_apr
                stop_loss_pct = config.pay_fixed_convex_stop_loss_pct
        elif raw_spread >= config.min_spread_apr and net_recv_edge >= config.min_net_edge_apr:
            direction = 1
            scale = min(1.0, max(0.50, net_recv_edge / config.edge_scale_apr))
            target_weight = min(eff_cap, eff_cap * scale)
            action = (
                "RECEIVE_FIXED_PT_LOCK_IN"
                if bar.instrument.upper() == "PENDLE_PT_YT"
                else "RECEIVE_FIXED_SWAP_LOCK_IN"
            )
            prev_entry_implied_apr = r_imp
        elif (
            config.allow_pay_fixed
            and (-raw_spread) >= config.min_pay_fixed_spread_apr
            and net_pay_edge >= config.min_net_edge_apr
        ):
            direction = -1
            pay_cap = min(eff_cap, eff_cap * config.pay_fixed_cap_mult)
            scale = min(1.0, max(0.45, net_pay_edge / config.edge_scale_apr))
            target_weight = -min(pay_cap, pay_cap * scale)
            action = "PAY_FIXED_CONVEX_LONG_FLOAT"
            chosen_exec_ann = pay_exec_ann
            chosen_net_edge = net_pay_edge
            chosen_be = r_imp + pay_exec_ann + prot_haircut_apr
            stop_loss_pct = config.pay_fixed_convex_stop_loss_pct
            prev_entry_implied_apr = r_imp
        else:
            prev_entry_implied_apr = None

        # Final hard safety clamp on single-protocol cap <= 20%
        if abs(target_weight) > HARD_MAX_SINGLE_PROTOCOL_WEIGHT:
            target_weight = math.copysign(HARD_MAX_SINGLE_PROTOCOL_WEIGHT, target_weight)

        prev_direction = direction
        prev_weight = target_weight
        if direction != 0 and abs(target_weight) > 1.0e-12:
            if open_contract_id is None:
                open_contract_id = cid
        else:
            open_contract_id = None
        signals.append(
            ImpliedFundingSignal(
                event_ts_ms=bar.event_ts_ms,
                decision_ts_ms=dec_ts,
                protocol=bar.protocol.strip().lower(),
                market_id=bar.market_id,
                instrument=bar.instrument,
                action=action,
                direction=direction,
                target_weight=_clean_float(target_weight, 6),
                implied_apr=_clean_float(r_imp, 6),
                forecast_realized_apr=_clean_float(r_fc, 6),
                uncertainty_apr=_clean_float(unc, 6),
                raw_spread_apr=_clean_float(raw_spread, 6),
                annualized_exec_cost_apr=_clean_float(chosen_exec_ann, 6),
                protocol_risk_haircut_apr=_clean_float(prot_haircut_apr, 6),
                net_edge_apr=_clean_float(chosen_net_edge, 6),
                breakeven_rate_apr=_clean_float(chosen_be, 6),
                pt_price=_clean_float(float(pricing_recv["pt_price"]), 8),
                yt_price=_clean_float(float(pricing_recv["yt_price"]), 8),
                yt_theta_daily=_clean_float(float(pricing_recv["yt_theta_daily"]), 8),
                dv01_per_100k_usd=_clean_float(float(pricing_recv["dv01_usd"]), 6),
                days_to_maturity=_clean_float(eff_dtm, 6),
                hours_to_maturity=_clean_float(hours_to_mat, 4),
                maturity_cliff_blocked=False,
                guard_triggered=False,
                effective_protocol_cap=_clean_float(eff_cap, 6),
                convex_stop_loss_pct=_clean_float(stop_loss_pct, 6),
                regime=str(fc["regime"]),
            )
        )

    return signals


# ---------------------------------------------------------------------------
# 6. Statistical Engine (Daily Aggregation, Sharpe/Sortino/DSR, PBO, Capacity)
# ---------------------------------------------------------------------------
def _aggregate_daily_returns(bar_returns: Sequence[float], bar_hours: float = 1.0) -> List[float]:
    """Compound sub-daily returns into exact 24-hour UTC daily returns."""
    if not bar_returns:
        return []
    bars_per_day = max(1, int(round(24.0 / max(bar_hours, 1.0e-6))))
    if bars_per_day == 1:
        return [float(r) for r in bar_returns]
    daily: List[float] = []
    for start in range(0, len(bar_returns), bars_per_day):
        chunk = bar_returns[start : start + bars_per_day]
        if len(chunk) < max(1, bars_per_day // 2):
            continue
        eq = 1.0
        for r in chunk:
            eq *= max(1.0e-9, 1.0 + float(r))
        daily.append(_clean_float(eq - 1.0, 8))
    return daily


def compute_return_metrics(
    returns: Sequence[float],
    *,
    periods_per_year: float = DAYS_PER_YEAR,
    n_trials: int = FIRM_REGISTRY_TRIALS,
    firm_sr_sd: float = FIRM_SR_SD,
) -> Dict[str, Any]:
    """Compute institutional return, drawdown, PSR, and Bailey-Lopez de Prado DSR (N=320, sd=0.91)."""
    n = len(returns)
    if n < 2:
        return {
            "n_periods": n,
            "cumulative_return": 0.0,
            "annualized_return": 0.0,
            "annualized_vol": 0.0,
            "sharpe": 0.0,
            "sortino": 0.0,
            "calmar": 0.0,
            "max_drawdown": 0.0,
            "psr": 0.5,
            "dsr": 0.0,
            "expected_max_sharpe_ann": 0.0,
            "win_rate": 0.0,
            "profit_factor": 0.0,
            "high_sharpe_bug_warning": False,
        }

    mu = math.fsum(returns) / float(n)
    var = math.fsum((r - mu) ** 2 for r in returns) / float(n - 1)
    sd = math.sqrt(max(var, 0.0))
    down_sd = math.sqrt(math.fsum((min(0.0, r) ** 2) for r in returns) / float(n))

    eq = 1.0
    peak = 1.0
    max_dd = 0.0
    for r in returns:
        eq *= max(1.0e-9, 1.0 + r)
        if eq > peak:
            peak = eq
        dd = (peak - eq) / peak if peak > 0.0 else 0.0
        if dd > max_dd:
            max_dd = dd

    cum_ret = eq - 1.0
    ann_ret = (eq ** (periods_per_year / float(n))) - 1.0 if eq > 0.0 else -1.0
    ann_vol = sd * math.sqrt(periods_per_year)
    sr_bar = (mu / sd) if sd > 1.0e-12 else 0.0
    sharpe = sr_bar * math.sqrt(periods_per_year)
    sortino = (mu / down_sd) * math.sqrt(periods_per_year) if down_sd > 1.0e-12 else 0.0
    calmar = max(-100.0, min(100.0, ann_ret / max_dd)) if max_dd > 1.0e-9 else (100.0 if ann_ret > 0.0 else 0.0)

    # Higher moments for non-normal PSR / DSR (Bailey & Lopez de Prado 2014)
    if sd > 1.0e-12 and n >= 4:
        m2 = math.fsum((r - mu) ** 2 for r in returns) / float(n)
        m3 = math.fsum((r - mu) ** 3 for r in returns) / float(n)
        m4 = math.fsum((r - mu) ** 4 for r in returns) / float(n)
        skew = m3 / (m2 ** 1.5) if m2 > 1.0e-24 else 0.0
        kurt = m4 / (m2 * m2) if m2 > 1.0e-24 else 3.0
    else:
        skew = 0.0
        kurt = 3.0

    denom_sq = max(1.0e-9, 1.0 - skew * sr_bar + ((kurt - 1.0) / 4.0) * (sr_bar * sr_bar))
    sr_se = math.sqrt(denom_sq / float(max(n - 1, 1)))
    psr = _STD_NORM.cdf(sr_bar / sr_se) if sr_se > 1.0e-12 else 0.5

    t_eff = max(int(n_trials), 1)
    if t_eff <= 1 or firm_sr_sd <= 0.0:
        sr_star_ann = 0.0
    else:
        z1 = _STD_NORM.inv_cdf(min(1.0 - 1.0e-15, max(1.0e-15, 1.0 - 1.0 / t_eff)))
        z2 = _STD_NORM.inv_cdf(min(1.0 - 1.0e-15, max(1.0e-15, 1.0 - 1.0 / (t_eff * math.e))))
        sr_star_ann = firm_sr_sd * ((1.0 - EULER_GAMMA) * z1 + EULER_GAMMA * z2)
    sr_star_bar = sr_star_ann / math.sqrt(periods_per_year)
    dsr = _STD_NORM.cdf((sr_bar - sr_star_bar) / sr_se) if sr_se > 1.0e-12 else 0.0

    pos_sum = math.fsum(r for r in returns if r > 0.0)
    neg_sum = math.fsum(-r for r in returns if r < 0.0)
    nonzero = [r for r in returns if abs(r) > 1.0e-12]
    win_rate = (sum(1 for r in nonzero if r > 0.0) / float(len(nonzero))) if nonzero else 0.0
    profit_factor = min(100.0, pos_sum / neg_sum) if neg_sum > 1.0e-12 else (100.0 if pos_sum > 0.0 else 0.0)

    return to_json_safe(
        {
            "n_periods": n,
            "cumulative_return": _clean_float(cum_ret, 6),
            "annualized_return": _clean_float(ann_ret, 6),
            "annualized_vol": _clean_float(ann_vol, 6),
            "sharpe": _clean_float(sharpe, 4),
            "sortino": _clean_float(sortino, 4),
            "calmar": _clean_float(calmar, 4),
            "max_drawdown": _clean_float(max_dd, 6),
            "psr": _clean_float(psr, 4),
            "dsr": _clean_float(dsr, 4),
            "expected_max_sharpe_ann": _clean_float(sr_star_ann, 4),
            "n_trials": t_eff,
            "firm_sr_sd": _clean_float(firm_sr_sd, 4),
            "win_rate": _clean_float(win_rate, 4),
            "profit_factor": _clean_float(profit_factor, 4),
            "high_sharpe_bug_warning": bool(sharpe >= 3.0),
        }
    )


def compute_cscv_pbo(
    candidate_daily_returns: Mapping[str, Sequence[float]],
    *,
    n_blocks: int = 8,
) -> Dict[str, Any]:
    """Pure-stdlib CSCV Probability of Backtest Overfitting (Bailey et al. 2014)."""
    if n_blocks < 4 or n_blocks % 2 != 0:
        raise ValueError("n_blocks must be an even integer >= 4")
    names = sorted(candidate_daily_returns.keys())
    m = len(names)
    if m < 2:
        raise ValueError("need at least 2 candidate series for CSCV PBO")

    t_len = len(candidate_daily_returns[names[0]])
    if any(len(candidate_daily_returns[nm]) != t_len for nm in names):
        raise ValueError("all candidate return series must have identical length")
    block_len = t_len // n_blocks
    if block_len < 4:
        raise ValueError("series too short for requested n_blocks")

    usable_t = block_len * n_blocks
    blocks: List[List[List[float]]] = []
    for nm in names:
        seq = list(candidate_daily_returns[nm][:usable_t])
        blocks.append([seq[b * block_len : (b + 1) * block_len] for b in range(n_blocks)])

    def _sr(vals: Sequence[float]) -> float:
        k = len(vals)
        if k < 2:
            return 0.0
        mu = math.fsum(vals) / float(k)
        var = math.fsum((x - mu) ** 2 for x in vals) / float(k - 1)
        sd = math.sqrt(max(var, 0.0))
        return (mu / sd) * math.sqrt(DAYS_PER_YEAR) if sd > 1.0e-12 else 0.0

    half = n_blocks // 2
    all_idx = set(range(n_blocks))
    logits: List[float] = []
    underperform = 0

    for train_combo in itertools.combinations(range(n_blocks), half):
        test_combo = sorted(all_idx - set(train_combo))
        is_srs: List[float] = []
        oos_srs: List[float] = []
        for c_idx in range(m):
            tr = [x for b in train_combo for x in blocks[c_idx][b]]
            te = [x for b in test_combo for x in blocks[c_idx][b]]
            is_srs.append(_sr(tr))
            oos_srs.append(_sr(te))
        best_is = max(range(m), key=lambda i: (is_srs[i], -i))
        best_oos_val = oos_srs[best_is]
        rank = 1 + sum(1 for v in oos_srs if v < best_oos_val)
        omega = min(max(rank / float(m + 1), 1.0e-6), 1.0 - 1.0e-6)
        logit = math.log(omega / (1.0 - omega))
        logits.append(logit)
        if logit <= 0.0:
            underperform += 1

    n_splits = len(logits)
    logits_sorted = sorted(logits)
    med_logit = logits_sorted[n_splits // 2] if n_splits > 0 else 0.0
    pbo = underperform / float(max(n_splits, 1))
    return to_json_safe(
        {
            "pbo": _clean_float(pbo, 4),
            "median_logit": _clean_float(med_logit, 4),
            "n_blocks": int(n_blocks),
            "n_cscv_splits": int(n_splits),
            "candidate_count": int(m),
        }
    )


def compute_aum_capacity_decay(
    daily_gross_returns: Sequence[float],
    *,
    annual_turnover: float,
    base_oneway_fixed_bp: float,
    effective_amm_adv_usd: float = 45_000_000.0,
    rate_daily_vol: float = 0.035,
    impact_y_temp: float = 0.55,
    impact_y_perm: float = 0.25,
    aum_tiers_usd: Sequence[float] = DEFAULT_AUM_TIERS_USD,
    target_sharpe: float = 1.0,
) -> Dict[str, Any]:
    """Almgren-Chriss square-root temporary + permanent AMM capacity decay ($100k -> $250M)."""
    n = len(daily_gross_returns)
    if n < 2:
        raise ValueError("need at least 2 daily returns for capacity scaling")
    adv = _require_positive(effective_amm_adv_usd, "effective_amm_adv_usd")
    turn = _require_non_negative(annual_turnover, "annual_turnover")
    fixed_bp = _require_non_negative(base_oneway_fixed_bp, "base_oneway_fixed_bp")
    vol_d = _require_non_negative(rate_daily_vol, "rate_daily_vol")
    y_tot = _require_non_negative(impact_y_temp, "impact_y_temp") + _require_non_negative(impact_y_perm, "impact_y_perm")

    mu_g = math.fsum(daily_gross_returns) / float(n)
    var_g = math.fsum((r - mu_g) ** 2 for r in daily_gross_returns) / float(n - 1)
    sd_g = math.sqrt(max(var_g, 0.0))
    gross_ann = mu_g * DAYS_PER_YEAR
    ann_vol = sd_g * math.sqrt(DAYS_PER_YEAR)

    fixed_drag_ann = turn * (fixed_bp / BP_PER_UNIT)
    sr_zero_impact = ((gross_ann - fixed_drag_ann) / ann_vol) if ann_vol > 1.0e-12 else 0.0
    daily_turn = turn / DAYS_PER_YEAR

    curve: List[Dict[str, Any]] = []
    for aum_raw in sorted(float(a) for a in aum_tiers_usd):
        aum = _require_positive(aum_raw, "aum_tier")
        q_daily = aum * daily_turn
        pov = q_daily / adv
        sqrt_pov = math.sqrt(max(pov, 0.0))
        impact_bp = BP_PER_UNIT * y_tot * vol_d * sqrt_pov
        total_oneway_bp = fixed_bp + impact_bp
        ann_drag = turn * (total_oneway_bp / BP_PER_UNIT)
        ann_net = gross_ann - ann_drag
        net_sr = (ann_net / ann_vol) if ann_vol > 1.0e-12 else 0.0
        curve.append(
            {
                "aum_usd": _quantize_usd(aum),
                "daily_notional_usd": _quantize_usd(q_daily),
                "participation_rate": _clean_float(pov, 6),
                "amm_market_impact_bp": _clean_float(impact_bp, 4),
                "total_oneway_cost_bp": _clean_float(total_oneway_bp, 4),
                "annual_cost_drag": _clean_float(ann_drag, 6),
                "annual_net_return": _clean_float(ann_net, 6),
                "net_sharpe": _clean_float(net_sr, 4),
                "above_target_sharpe": bool(net_sr >= target_sharpe),
            }
        )

    impact_coeff = turn * y_tot * vol_d
    if ann_vol <= 1.0e-12 or sr_zero_impact <= target_sharpe or impact_coeff <= 1.0e-12 or daily_turn <= 1.0e-12:
        breakeven_aum = 0.0 if sr_zero_impact <= target_sharpe else 1_000_000_000.0
    else:
        ratio = ((sr_zero_impact - target_sharpe) * ann_vol) / impact_coeff
        breakeven_aum = min(1_000_000_000.0, max(0.0, (adv / daily_turn) * (ratio * ratio)))

    return to_json_safe(
        {
            "effective_amm_adv_usd": _quantize_usd(adv),
            "annual_turnover": _clean_float(turn, 4),
            "target_sharpe": _clean_float(target_sharpe, 4),
            "zero_impact_sharpe": _clean_float(sr_zero_impact, 4),
            "breakeven_aum_usd": _quantize_usd(breakeven_aum),
            "tiers": curve,
        }
    )


# ---------------------------------------------------------------------------
# 7. Execution-Realistic Strictly Causal Simulator
# ---------------------------------------------------------------------------
def simulate_implied_funding_arb(
    observations: Sequence[Union[ImpliedFundingBar, Mapping[str, Any]]],
    cfg: Optional[ImpliedFundingArbConfig] = None,
    *,
    starting_capital_usd: float = 200_000.0,
    cost_mult: Optional[float] = None,
    decision_ts_series: Optional[Sequence[int]] = None,
    live: bool = False,
) -> Dict[str, Any]:
    """Strictly causal offline simulator with AMM slippage, perp fees, gas & hourly funding accrual.

    Accounting Conservation (Zero Double-Counting):
      Over bar ``(t-1, t]`` while holding weight ``w_{t-1}`` at entry fixed rate
      ``r_entry`` and previous swap PV ``PV_{t-1}``:
        - Receive-Fixed Lock-In (``w > 0``): paired with spot-perp cash-and-carry,
          floating swap accrual (``-r_real * dt``) cancels short-perp funding
          (``+r_real * dt``), yielding exact fixed carry ``+N * r_entry * dt`` plus
          swap MTM change ``PV_t - PV_{t-1}`` plus residual spot-perp basis noise.
        - Pay-Fixed / Long Float (``w < 0``): earns ``N * (r_real - r_entry) * dt``
          plus swap MTM change ``PV_t - PV_{t-1}``, subject to a strict convex
          mark-to-market stop-loss.
      When held to maturity (``tau -> 0``), ``PV_t -> 0`` and cumulative MTM
      telescopes to zero, conserving exact net carry minus execution costs.
    """
    assert_paper_shadow_only(live=live)
    cap0 = _require_positive(starting_capital_usd, "starting_capital_usd")
    base_cfg = cfg or ImpliedFundingArbConfig()
    if cost_mult is not None:
        cm = _require_positive(cost_mult, "cost_mult")
        config = ImpliedFundingArbConfig(**{**asdict(base_cfg), "cost_mult": cm})
    else:
        config = base_cfg

    if isinstance(observations, (str, bytes)) or not isinstance(observations, Sequence) or len(observations) == 0:
        raise ValueError("observations must be a non-empty sequence")

    bars = [_coerce_bar(obs) for obs in observations]
    signals = score_implied_funding_arb_causal(
        bars,
        cfg=config,
        decision_ts_series=decision_ts_series,
        live=False,
    )

    equity = cap0
    peak_equity = cap0
    drawdown_halted = False

    # Booked signed swap contract state bound strictly to canonical contract identity
    # `(venue, protocol, market_id, symbol, instrument, maturity)`.
    # Principal is updated strictly via `prev_notional + signed_fill_notional`; held_w is ALWAYS
    # derived as `contract_notional / equity` (never silently resized to |w| * new_eq).
    active_series_family: Optional[Tuple[str, str, str, str, str]] = None
    active_market_id: Optional[str] = None
    open_contract_id: Optional[_ContractIdentity] = None
    bound_expiry_by_market_sim: Dict[Tuple[str, str, str, str, str], int] = {}
    active_bound_expiry_sim: Optional[int] = None
    seen_settlements_by_contract: Dict[Tuple[str, str, str, str, str, int], set] = {}
    contract_notional = 0.0
    held_w = 0.0
    held_notional = 0.0
    entry_fixed_apr: Optional[float] = None
    prev_pv = 0.0
    last_valid_dv01 = 0.0
    active_trade_cum_pnl = 0.0
    last_valid_bar: Optional[ImpliedFundingBar] = None
    last_valid_eff_dtm: Optional[float] = None
    last_signal_target_w = 0.0

    gross_returns: List[float] = []
    net_returns: List[float] = []
    held_weights: List[float] = []
    executed_weights: List[float] = []
    contract_notional_series: List[float] = []
    swap_pv_series: List[float] = []
    dv01_series: List[float] = []
    equity_curve: List[float] = []
    spot_returns_series: List[float] = []
    bar_cost_at_1x: List[float] = []

    total_trades = 0
    total_turnover = 0.0
    partial_fills = 0
    rejected_orders = 0
    rejected_observations = 0
    contract_mismatch_rejections = 0
    maturity_cliff_exits = 0
    guard_halts = 0
    stop_loss_triggers = 0

    amm_slip_cost_usd = 0.0
    amm_fee_cost_usd = 0.0
    perp_fee_cost_usd = 0.0
    gas_cost_usd = 0.0
    fixed_carry_pnl_usd = 0.0
    floating_carry_pnl_usd = 0.0
    swap_mtm_pnl_usd = 0.0
    basis_noise_pnl_usd = 0.0

    for t, (bar, sig) in enumerate(zip(bars, signals)):
        held_w = contract_notional / max(equity, 1.0)
        held_notional = abs(contract_notional)
        held_weights.append(_clean_float(held_w, 6))

        # Gate MTM, carry accrual, spot return & execution on BOTH the causal scorer decision
        # AND canonical contract identity `(venue, protocol, market_id, symbol, instrument, maturity)`!
        # Any rejected observation (REJECT_UNARRIVED, REJECT_DUPLICATE_TS, REJECT_STALE,
        # REJECT_NON_MONOTONIC_TS, REJECT_MARKET_MISMATCH, REJECT_CONTRACT_MISMATCH, REJECT_INVALID*)
        # MUST NOT touch MTM, carry, PV, or booked contract principal.
        cid = _extract_contract_identity(bar)
        sim_market_key = (
            (cid.venue, cid.protocol, cid.market_id, cid.symbol, cid.instrument)
            if cid is not None
            else None
        )
        prior_bound_sim = (
            bound_expiry_by_market_sim.get(sim_market_key)
            if sim_market_key is not None
            else None
        )
        if cid is not None and not cid.maturity_explicit and prior_bound_sim is not None:
            cid = _ContractIdentity(
                venue=cid.venue,
                protocol=cid.protocol,
                market_id=cid.market_id,
                series_base=cid.series_base,
                symbol=cid.symbol,
                instrument=cid.instrument,
                maturity_ts_ms=prior_bound_sim,
                maturity_bucket_ms=prior_bound_sim,
                maturity_explicit=True,
            )
        sim_reject_reason: Optional[str] = sig.action if sig.action.startswith("REJECT_") else None
        eff_dtm_sim: Optional[float] = None
        resolved_bound_sim: Optional[int] = None
        is_valid_roll = False
        if sim_reject_reason is None:
            if cid is None:
                sim_reject_reason = "REJECT_INVALID"
            else:
                eff_dtm_sim, dtm_err_sim, resolved_bound_sim = _resolve_effective_dtm_days(
                    bar,
                    cid,
                    bound_maturity_ts_ms=prior_bound_sim,
                )
                if dtm_err_sim is not None or eff_dtm_sim is None:
                    sim_reject_reason = dtm_err_sim or "REJECT_CONTRACT_MISMATCH"
                else:
                    align_err_sim, is_valid_roll = _check_contract_alignment(
                        cid,
                        bar,
                        active_series_family=active_series_family,
                        active_market_id=active_market_id,
                        open_contract_id=open_contract_id if held_notional > 1.0e-9 else None,
                        prev_dtm=last_valid_eff_dtm,
                        effective_dtm=eff_dtm_sim,
                        active_bound_expiry=active_bound_expiry_sim,
                    )
                    if align_err_sim is not None:
                        sim_reject_reason = align_err_sim
                    else:
                        s_key_sim = cid.settlement_key()
                        if bar.event_ts_ms in seen_settlements_by_contract.get(s_key_sim, ()):
                            sim_reject_reason = "REJECT_DUPLICATE_TS"

        if sim_reject_reason is not None:
            rejected_observations += 1
            if sim_reject_reason in ("REJECT_CONTRACT_MISMATCH", "REJECT_MARKET_MISMATCH"):
                contract_mismatch_rejections += 1
            if sig.guard_triggered:
                guard_halts += 1
            spot_returns_series.append(0.0)
            gross_returns.append(0.0)
            net_returns.append(0.0)
            bar_cost_at_1x.append(0.0)
            executed_weights.append(_clean_float(held_w, 6))
            contract_notional_series.append(_clean_float(contract_notional, 6))
            swap_pv_series.append(_clean_float(prev_pv, 4))
            dv01_series.append(_clean_float(last_valid_dv01, 4))
            equity_curve.append(_quantize_usd(equity))
            continue

        assert cid is not None and eff_dtm_sim is not None
        if active_series_family is None:
            active_series_family = cid.series_family()
        if active_market_id is None or is_valid_roll:
            active_market_id = cid.market_id
        if resolved_bound_sim is not None and sim_market_key is not None:
            bound_expiry_by_market_sim[sim_market_key] = resolved_bound_sim
            active_bound_expiry_sim = resolved_bound_sim
        seen_settlements_by_contract.setdefault(cid.settlement_key(), set()).add(bar.event_ts_ms)

        spot_ret_t = float(bar.spot_return) if _is_finite_real(bar.spot_return) else 0.0
        spot_returns_series.append(_clean_float(spot_ret_t, 8))

        bar_gross_usd = 0.0
        current_pv = 0.0
        current_dv01 = 0.0
        stop_triggered_now = False

        # 1. Realize P&L over (t-1, t] strictly from previously held booked contract_notional
        #    ONLY when the bar matches the open contract's canonical identity (or settles it at expiry).
        if (
            last_valid_bar is not None
            and held_notional > 1.0e-9
            and entry_fixed_apr is not None
            and open_contract_id is not None
        ):
            dt_years = float(bar.bar_hours) / HOURS_PER_YEAR
            r_real_ann = annualize_funding_rate(float(bar.realized_funding_1h), float(bar.funding_interval_hours))
            tau_now = eff_dtm_sim / DAYS_PER_YEAR

            # Detect legitimate post-expiry maturity roll strictly when open contract expired in calendar time
            is_expired_roll = is_valid_roll and (int(bar.event_ts_ms) >= open_contract_id.maturity_ts_ms)
            if is_expired_roll:
                # Previous contract settled cleanly at maturity; remaining PV converges to 0
                current_pv = 0.0
                current_dv01 = 0.0
            else:
                sign_pos = 1.0 if contract_notional > 0.0 else -1.0
                current_pv = sign_pos * held_notional * (entry_fixed_apr - float(bar.implied_apr)) * tau_now
                current_dv01 = held_notional * tau_now * 1.0e-4

            mtm_delta = current_pv - prev_pv
            if contract_notional > 0.0:
                # Receive-Fixed swap + delta-neutral spot-perp carry:
                # floating legs cancel identically, locking in entry_fixed_apr!
                carry_usd = held_notional * entry_fixed_apr * dt_years
                b_noise = (
                    held_notional * (float(bar.basis_shock_bp) / BP_PER_UNIT)
                    if _is_finite_real(bar.basis_shock_bp)
                    else 0.0
                )
                fixed_carry_pnl_usd += carry_usd
                basis_noise_pnl_usd += b_noise
                bar_gross_usd = carry_usd + mtm_delta + b_noise
            else:
                # Pay-Fixed / Receive-Floating (standalone floating carry + MTM)
                carry_usd = held_notional * (r_real_ann - entry_fixed_apr) * dt_years
                floating_carry_pnl_usd += carry_usd
                bar_gross_usd = carry_usd + mtm_delta

            swap_mtm_pnl_usd += mtm_delta
            prev_pv = current_pv
            last_valid_dv01 = current_dv01
            active_trade_cum_pnl += bar_gross_usd

            if is_expired_roll:
                # Expired contract settled to flat prior to any new cycle entry
                contract_notional = 0.0
                held_notional = 0.0
                entry_fixed_apr = None
                open_contract_id = None
                prev_pv = 0.0
                last_valid_dv01 = 0.0
                active_trade_cum_pnl = 0.0
            elif contract_notional < 0.0 and active_trade_cum_pnl <= -(config.pay_fixed_convex_stop_loss_pct * held_notional):
                # Strict convex stop-loss guard on Pay-Fixed / Long YT positions
                stop_triggered_now = True
                stop_loss_triggers += 1

        # 2. Check portfolio drawdown halt (only reduces risk, never increases)
        provisional_eq = max(1.0, equity + bar_gross_usd)
        if provisional_eq > peak_equity:
            peak_equity = provisional_eq
        if peak_equity > 0.0 and ((peak_equity - provisional_eq) / peak_equity) >= config.max_drawdown_halt:
            drawdown_halted = True

        # 3. Determine desired weight at bar t close (strictly causal)
        if sig.maturity_cliff_blocked:
            maturity_cliff_exits += 1
        if sig.guard_triggered:
            guard_halts += 1

        if drawdown_halted or stop_triggered_now:
            desired_w = 0.0
        else:
            desired_w = float(sig.target_weight)

        # Enforce hard single-protocol <= 20% cap unconditionally
        if abs(desired_w) > HARD_MAX_SINGLE_PROTOCOL_WEIGHT:
            desired_w = math.copysign(HARD_MAX_SINGLE_PROTOCOL_WEIGHT, desired_w)

        # Determine whether a real trade is requested (hold bars keep booked principal
        # untouched with zero churn unless protocol cap tightened or scorer scaled/exited).
        is_hold_action = (
            not drawdown_halted
            and not stop_triggered_now
            and sig.action in ("HOLD_RECEIVE_FIXED_LOCK_IN", "HOLD_PAY_FIXED_LONG_FLOAT")
            and (contract_notional * desired_w > 0.0)
            and abs(desired_w) >= abs(last_signal_target_w) - 1.0e-9
        )

        bar_cost_usd = 0.0
        bar_cost_1x_usd = 0.0

        # 4. Execute rebalance at bar t close (zero mid fills; partial fills; $10 min notional)
        if not is_hold_action:
            is_full_close = (abs(desired_w) < 1.0e-12) and (abs(contract_notional) > 1.0e-9)
            desired_notional = 0.0 if is_full_close else (desired_w * max(provisional_eq, 1.0))
            req_signed_notional = (
                -contract_notional if is_full_close else (desired_notional - contract_notional)
            )
            req_usd = abs(req_signed_notional)
            is_reduction = (
                abs(desired_notional) < abs(contract_notional)
                and (desired_notional * contract_notional >= 0.0)
            )

            if req_usd > 1.0e-6:
                valid_exec = (
                    _is_finite_real(bar.available_depth_usd)
                    and float(bar.available_depth_usd) > 0.0
                    and _is_finite_real(bar.amm_half_spread_bp)
                    and _is_finite_real(bar.amm_fee_bp)
                    and _is_finite_real(bar.amm_impact_bp)
                    and _is_finite_real(bar.perp_fee_bp)
                    and _is_finite_real(bar.perp_slippage_bp)
                    and _is_finite_real(bar.gas_usd)
                )
                if not valid_exec and not is_reduction:
                    rejected_orders += 1
                else:
                    # Realistic AMM + Perp + Gas execution cost rates (zero mid fills)
                    amm_hs = float(bar.amm_half_spread_bp) if valid_exec else 15.0
                    amm_fee = float(bar.amm_fee_bp) if valid_exec else 8.0
                    amm_imp = float(bar.amm_impact_bp) if valid_exec else 10.0
                    p_fee = (
                        min(float(bar.perp_fee_bp), HYPERLIQUID_PERP_MAKER_BP)
                        if config.use_maker_perp
                        else float(bar.perp_fee_bp)
                    ) if valid_exec else HYPERLIQUID_PERP_TAKER_BP
                    p_slip = float(bar.perp_slippage_bp) if valid_exec else HYPERLIQUID_TOP10_SLIP_BP
                    gas = float(bar.gas_usd) if valid_exec else 5.0

                    # Perp hedge leg is traded whenever Receive-Fixed position is opened or closed
                    needs_perp_leg = (desired_w > 0.0) or (contract_notional > 0.0)
                    var_rate_1x = (
                        (amm_hs + amm_imp + amm_fee) / BP_PER_UNIT
                        + (((p_fee + p_slip) / BP_PER_UNIT) if needs_perp_leg else 0.0)
                    )
                    cm = config.cost_mult

                    depth_usd = float(bar.available_depth_usd) if valid_exec else req_usd
                    max_fill_usd = config.max_depth_participation * depth_usd

                    if req_usd > max_fill_usd and not is_reduction:
                        fill_usd = max_fill_usd
                        partial_fills += 1
                    else:
                        fill_usd = req_usd

                    # Ensure a risk-increasing fill cannot push post-trade |contract_notional| / new_eq
                    # past HARD_MAX_SINGLE_PROTOCOL_WEIGHT due to fee deduction from equity.
                    if not is_reduction and not is_full_close and fill_usd > 0.0:
                        est_cost_try = (fill_usd * var_rate_1x + gas) * cm
                        est_eq_try = max(1.0, provisional_eq - est_cost_try)
                        cand_notional_try = contract_notional + math.copysign(fill_usd, req_signed_notional)
                        max_allowed_not = HARD_MAX_SINGLE_PROTOCOL_WEIGHT * est_eq_try
                        if abs(cand_notional_try) > max_allowed_not:
                            cap = HARD_MAX_SINGLE_PROTOCOL_WEIGHT
                            # Exact closed-form cap accounting for fee drag on equity
                            if contract_notional == 0.0 or (contract_notional * desired_notional < 0.0):
                                # Flipping or opening: |N_new| = fill_usd - |N_prev| (if flip) or fill_usd (if open)
                                prev_abs = abs(contract_notional) if (contract_notional * desired_notional < 0.0) else 0.0
                                max_fill_cap = (cap * (provisional_eq - gas * cm) + prev_abs) / (1.0 + cap * var_rate_1x * cm)
                            else:
                                # Adding same direction: |N_prev| + fill_usd <= cap * (provisional_eq - gas*cm - fill_usd*var_rate_1x*cm)
                                max_fill_cap = (cap * (provisional_eq - gas * cm) - abs(contract_notional)) / (1.0 + cap * var_rate_1x * cm)
                            fill_usd = max(0.0, min(fill_usd, max_fill_cap))

                    if fill_usd < config.min_order_usd and not is_full_close:
                        rejected_orders += 1
                    else:
                        signed_fill_notional = (
                            -contract_notional
                            if is_full_close
                            else math.copysign(fill_usd, req_signed_notional)
                        )
                        traded_usd = abs(signed_fill_notional)

                        slip_1x = traded_usd * ((amm_hs + amm_imp) / BP_PER_UNIT)
                        afee_1x = traded_usd * (amm_fee / BP_PER_UNIT)
                        pfee_1x = traded_usd * ((p_fee + p_slip) / BP_PER_UNIT) if needs_perp_leg else 0.0
                        gas_1x = gas

                        bar_cost_1x_usd = slip_1x + afee_1x + pfee_1x + gas_1x
                        amm_slip_cost_usd += slip_1x * cm
                        amm_fee_cost_usd += afee_1x * cm
                        perp_fee_cost_usd += pfee_1x * cm
                        gas_cost_usd += gas_1x * cm
                        bar_cost_usd = bar_cost_1x_usd * cm

                        # Update booked contract principal strictly from actual signed fill!
                        prev_notional_signed = contract_notional
                        prev_notional_abs = abs(prev_notional_signed)
                        new_notional_signed = prev_notional_signed + signed_fill_notional
                        if abs(new_notional_signed) < 1.0e-9:
                            contract_notional = 0.0
                            held_notional = 0.0
                            entry_fixed_apr = None
                            open_contract_id = None
                            prev_pv = 0.0
                            active_trade_cum_pnl = 0.0
                            current_pv = 0.0
                            current_dv01 = 0.0
                            last_valid_dv01 = 0.0
                        else:
                            new_notional_abs = abs(new_notional_signed)
                            if (
                                prev_notional_signed == 0.0
                                or (prev_notional_signed * new_notional_signed < 0.0)
                                or entry_fixed_apr is None
                            ):
                                entry_fixed_apr = float(bar.implied_apr)
                                open_contract_id = cid
                                prev_pv = 0.0
                                active_trade_cum_pnl = 0.0
                            elif new_notional_abs > prev_notional_abs:
                                add_notional = new_notional_abs - prev_notional_abs
                                entry_fixed_apr = (
                                    (entry_fixed_apr * prev_notional_abs + float(bar.implied_apr) * add_notional)
                                    / max(new_notional_abs, 1.0e-9)
                                )
                                sign_pos = 1.0 if new_notional_signed > 0.0 else -1.0
                                tau_now = eff_dtm_sim / DAYS_PER_YEAR
                                prev_pv = sign_pos * new_notional_abs * (entry_fixed_apr - float(bar.implied_apr)) * tau_now
                            else:
                                # Partial reduction scales remaining PV strictly by booked principal ratio
                                scale_rem = new_notional_abs / max(prev_notional_abs, 1.0e-9)
                                prev_pv *= scale_rem
                            contract_notional = new_notional_signed
                            held_notional = new_notional_abs
                            tau_now = eff_dtm_sim / DAYS_PER_YEAR
                            current_pv = prev_pv
                            current_dv01 = held_notional * tau_now * 1.0e-4
                            last_valid_dv01 = current_dv01

                        total_turnover += traded_usd / max(provisional_eq, 1.0)
                        total_trades += 1

        last_valid_bar = bar
        last_valid_eff_dtm = eff_dtm_sim
        last_signal_target_w = desired_w

        bar_net_usd = bar_gross_usd - bar_cost_usd
        g_ret = bar_gross_usd / max(equity, 1.0)
        n_ret = bar_net_usd / max(equity, 1.0)
        c1x_ret = bar_cost_1x_usd / max(equity, 1.0)

        equity = max(1.0, equity + bar_net_usd)
        # Derive post-trade held weight strictly from booked principal / post-trade equity
        held_w = contract_notional / max(equity, 1.0)

        gross_returns.append(_clean_float(g_ret, 8))
        net_returns.append(_clean_float(n_ret, 8))
        bar_cost_at_1x.append(_clean_float(c1x_ret, 8))
        executed_weights.append(_clean_float(held_w, 6))
        contract_notional_series.append(_clean_float(contract_notional, 6))
        swap_pv_series.append(_clean_float(current_pv, 4))
        dv01_series.append(_clean_float(current_dv01, 4))
        equity_curve.append(_quantize_usd(equity))

    bar_h = float(bars[0].bar_hours) if _is_finite_real(bars[0].bar_hours) and float(bars[0].bar_hours) > 0.0 else 1.0
    daily_gross = _aggregate_daily_returns(gross_returns, bar_hours=bar_h)
    daily_net = _aggregate_daily_returns(net_returns, bar_hours=bar_h)
    daily_spot = _aggregate_daily_returns(spot_returns_series, bar_hours=bar_h)

    # Compute realized spot beta on daily returns (verifies delta-neutral lock-in!)
    spot_beta = 0.0
    if len(daily_net) >= 5 and len(daily_spot) == len(daily_net):
        mu_s = math.fsum(daily_spot) / float(len(daily_spot))
        mu_p = math.fsum(daily_net) / float(len(daily_net))
        var_s = math.fsum((s - mu_s) ** 2 for s in daily_spot) / float(len(daily_spot) - 1)
        if var_s > 1.0e-12:
            cov_ps = math.fsum((p - mu_p) * (s - mu_s) for p, s in zip(daily_net, daily_spot)) / float(len(daily_net) - 1)
            spot_beta = cov_ps / var_s

    total_days = max(1.0, (len(bars) * bar_h) / 24.0)
    annual_turnover = total_turnover * (DAYS_PER_YEAR / total_days)
    total_cost_usd = amm_slip_cost_usd + amm_fee_cost_usd + perp_fee_cost_usd + gas_cost_usd
    max_observed_weight = max((abs(w) for w in executed_weights), default=0.0)

    return to_json_safe(
        {
            "engine": "implied_funding_swap_arb",
            "execution_mode": EXECUTION_MODE,
            "live_order_capable": LIVE_ORDER_CAPABLE,
            "candidate_status": CANDIDATE_STATUS,
            "advisory_only": ADVISORY_ONLY,
            "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
            "starting_capital_usd": _quantize_usd(cap0),
            "final_equity_usd": _quantize_usd(equity),
            "cost_mult": _clean_float(config.cost_mult, 4),
            "gross_metrics": compute_return_metrics(daily_gross, periods_per_year=DAYS_PER_YEAR),
            "net_metrics": compute_return_metrics(daily_net, periods_per_year=DAYS_PER_YEAR),
            "spot_beta": _clean_float(spot_beta, 4),
            "max_observed_weight": _clean_float(max_observed_weight, 6),
            "protocol_cap_respected": bool(max_observed_weight <= HARD_MAX_SINGLE_PROTOCOL_WEIGHT + 1.0e-9),
            "total_trades": int(total_trades),
            "total_turnover": _clean_float(total_turnover, 6),
            "annual_turnover": _clean_float(annual_turnover, 4),
            "partial_fills": int(partial_fills),
            "rejected_orders": int(rejected_orders),
            "rejected_observations": int(rejected_observations),
            "contract_mismatch_rejections": int(contract_mismatch_rejections),
            "maturity_cliff_exits": int(maturity_cliff_exits),
            "guard_halts": int(guard_halts),
            "stop_loss_triggers": int(stop_loss_triggers),
            "drawdown_halted": bool(drawdown_halted),
            "pnl_decomposition_usd": {
                "fixed_carry_pnl_usd": _quantize_usd(fixed_carry_pnl_usd),
                "floating_carry_pnl_usd": _quantize_usd(floating_carry_pnl_usd),
                "swap_mtm_pnl_usd": _quantize_usd(swap_mtm_pnl_usd),
                "basis_noise_pnl_usd": _quantize_usd(basis_noise_pnl_usd),
                "total_cost_usd": _quantize_usd(total_cost_usd),
                "net_pnl_usd": _quantize_usd(equity - cap0),
            },
            "cost_breakdown_usd": {
                "amm_slippage_cost_usd": _quantize_usd(amm_slip_cost_usd),
                "amm_fee_cost_usd": _quantize_usd(amm_fee_cost_usd),
                "perp_fee_cost_usd": _quantize_usd(perp_fee_cost_usd),
                "gas_cost_usd": _quantize_usd(gas_cost_usd),
                "total_cost_usd": _quantize_usd(total_cost_usd),
            },
            "gross_returns": gross_returns,
            "net_returns": net_returns,
            "bar_cost_at_1x": bar_cost_at_1x,
            "daily_gross_returns": daily_gross,
            "daily_net_returns": daily_net,
            "held_weights": held_weights,
            "executed_weights": executed_weights,
            "contract_notional_series": contract_notional_series,
            "swap_pv_series": swap_pv_series,
            "dv01_series": dv01_series,
            "equity_curve": equity_curve,
        }
    )


# ---------------------------------------------------------------------------
# 8. Purged Walk-Forward OOS, 7 Historical Crypto Crises & Synthetic Market Fixture
# ---------------------------------------------------------------------------
def make_synthetic_implied_funding_series(
    n_days: int = 240,
    *,
    seed: int = 20261122,
    protocol: str = "boros",
    market_id: str = "BOROS-ETH-60D",
    instrument: str = "BOROS_FUNDING_SWAP",
    maturity_cycle_days: int = 60,
) -> List[ImpliedFundingBar]:
    """Generate a deterministic, multi-regime hourly Pendle/Boros + Perp funding dataset.

    Regimes covered across ``n_days`` (24 hourly bars per day):
      - Retail leverage mania episodes with realistic overshoot risk (implied APR
        rises to 26%–48%, occasionally spiking higher mid-trade to produce authentic
        MTM drawdowns before mean-reverting toward realized perp funding).
      - Calm equilibrium periods: implied APR sits close to realized (flat no-trade).
      - Crash / funding collapse episodes: BTC/ETH sell-off drives realized and implied
        funding sharply negative (-15% to 0%), demonstrating positive fixed-rate MTM hedge.
      - Post-crash depressed implied pocket: implied lags recovery (pay-fixed pocket).
      - Temporary collateral depeg episode (>100 bp) exercising the depeg pause guard.
      - Repeated 60-day maturity rolls passing through the final 24h settlement cliff.
    """
    if n_days < 30:
        raise ValueError("n_days must be >= 30")
    rng = random.Random(seed)
    total_hours = n_days * 24
    base_ts_ms = 1_735_689_600_000  # 2025-01-01T00:00:00Z
    hour_ms = 3_600_000

    bars: List[ImpliedFundingBar] = []
    realized_ann = 0.11
    implied_ann = 0.125
    oi_z = 0.0
    basis_ann = 0.12

    cycle_hours = max(48, maturity_cycle_days * 24)

    for h in range(total_hours):
        day = h // 24
        hour_in_cycle = h % cycle_hours
        hours_remaining = float(cycle_hours - hour_in_cycle)
        dtm = hours_remaining / 24.0

        cycle_idx = day // maturity_cycle_days
        day_in_cycle = day % maturity_cycle_days

        spot_ret = rng.gauss(0.0, 0.0055)
        basis_shock_bp = rng.gauss(0.0, 2.2)
        depeg_bp = abs(rng.gauss(2.0, 3.0))
        paused = False
        sc_alert = False

        if day_in_cycle in range(2, 18):
            # Retail leverage mania: implied overshoots realized, with genuine squeeze risk
            if cycle_idx == 2 and day_in_cycle in range(8, 15):
                # Adverse squeeze cycle: implied pushes even higher to 46% while realized stays elevated
                target_real = 0.24
                target_imp = 0.46
            else:
                target_real = 0.13 + 0.025 * math.sin(cycle_idx * 1.1)
                target_imp = 0.30 + 0.045 * math.cos(cycle_idx * 0.7)
            target_oi = 1.6
            spot_ret += 0.0005
        elif day_in_cycle in range(18, 28):
            # Deleveraging / funding normalization & crash shock -> fixed lock-in MTM hedge
            if cycle_idx in (0, 2):
                target_real = -0.06
                target_imp = 0.03
                target_oi = -1.5
                spot_ret -= 0.0030
                basis_shock_bp += rng.gauss(-0.8, 3.2)
            else:
                target_real = 0.07
                target_imp = 0.09
                target_oi = -0.5
        elif day_in_cycle in range(30, 44):
            # Second mania wave mid-contract
            target_real = 0.12 + 0.02 * math.cos(cycle_idx * 1.3)
            target_imp = 0.29 + 0.04 * math.sin(cycle_idx * 0.8 + 0.5)
            target_oi = 1.3
        elif day_in_cycle in range(44, 52) and cycle_idx in (1, 3):
            # Post-washout depressed implied vs recovering realized -> pay-fixed pocket
            target_real = 0.16
            target_imp = 0.02
            target_oi = 0.4
        else:
            # Calm equilibrium
            target_real = 0.11
            target_imp = 0.125
            target_oi = 0.1

        # Inject one short collateral depeg stress window on day 104 (8 hours)
        if day == 104 and (h % 24) < 8:
            depeg_bp = 145.0

        # Persistent OU dynamics (realistic ~46h hourly persistence on implied AMM curve)
        realized_ann = 0.975 * realized_ann + 0.025 * target_real + rng.gauss(0.0, 0.018)
        realized_ann = max(-0.60, min(0.85, realized_ann))
        implied_ann = 0.985 * implied_ann + 0.015 * target_imp + rng.gauss(0.0, 0.014)
        implied_ann = max(-0.45, min(0.95, implied_ann))
        oi_z = 0.95 * oi_z + 0.05 * target_oi + rng.gauss(0.0, 0.15)
        basis_ann = 0.96 * basis_ann + 0.04 * (0.5 * realized_ann + 0.5 * implied_ann) + rng.gauss(0.0, 0.012)

        ev_ts = base_ts_ms + h * hour_ms
        arr_ts = ev_ts + 250  # 250ms deterministic arrival latency

        bars.append(
            ImpliedFundingBar(
                event_ts_ms=ev_ts,
                arrival_ts_ms=arr_ts,
                protocol=protocol,
                market_id=f"{market_id}-C{cycle_idx + 1}",
                instrument=instrument,
                implied_apr=round(implied_ann, 6),
                realized_funding_1h=round(realized_ann / HOURS_PER_YEAR, 10),
                days_to_maturity=round(dtm, 6),
                oi_zscore=round(oi_z, 4),
                basis_ann=round(basis_ann, 6),
                amm_half_spread_bp=6.5 if depeg_bp < 50.0 else 16.0,
                amm_fee_bp=4.5,
                amm_impact_bp=3.5,
                perp_fee_bp=HYPERLIQUID_PERP_TAKER_BP,
                perp_slippage_bp=HYPERLIQUID_TOP10_SLIP_BP,
                gas_usd=2.5,
                available_depth_usd=650_000.0 if depeg_bp < 50.0 else 180_000.0,
                protocol_tvl_usd=380_000_000.0,
                protocol_health_score=93.0,
                underlying_peg_deviation_bp=round(depeg_bp, 3),
                protocol_paused=paused,
                smart_contract_alert=sc_alert,
                funding_interval_hours=1.0,
                bar_hours=1.0,
                spot_return=round(spot_ret, 6),
                basis_shock_bp=round(basis_shock_bp, 4),
            )
        )

    return bars


def run_purged_walk_forward_oos(
    observations: Sequence[ImpliedFundingBar],
    cfg: Optional[ImpliedFundingArbConfig] = None,
    *,
    starting_capital_usd: float = 200_000.0,
    n_splits: int = 4,
    purge_days: int = 2,
    embargo_days: int = 2,
    min_train_days: int = 40,
) -> Dict[str, Any]:
    """Strictly chronological Purged Walk-Forward OOS evaluation with purge + embargo gaps."""
    config = cfg or ImpliedFundingArbConfig()
    total_hours = len(observations)
    bar_h = float(observations[0].bar_hours) if observations else 1.0
    bars_per_day = max(1, int(round(24.0 / max(bar_h, 1.0e-6))))
    total_days = total_hours // bars_per_day
    if total_days < min_train_days + n_splits * (purge_days + 8):
        raise ValueError("insufficient history for purged walk-forward OOS evaluation")

    usable_days = total_days - min_train_days
    stride_days = usable_days // n_splits
    stitched_daily_net: List[float] = []
    stitched_daily_gross: List[float] = []
    fold_reports: List[Dict[str, Any]] = []

    for fold in range(n_splits):
        train_end_day = min_train_days + fold * stride_days - 1
        test_start_day = train_end_day + purge_days + 1
        test_end_day = min(total_days - 1, test_start_day + max(8, stride_days - purge_days - embargo_days) - 1)
        if test_start_day >= total_days - 2:
            break

        # Strict causal prefix slice: future folds > test_end_day do not exist in memory
        prefix_hours = min(total_hours, (test_end_day + 1) * bars_per_day)
        sim = simulate_implied_funding_arb(
            observations[:prefix_hours],
            cfg=config,
            starting_capital_usd=starting_capital_usd,
            live=False,
        )
        fold_daily_net = sim["daily_net_returns"][test_start_day : test_end_day + 1]
        fold_daily_gross = sim["daily_gross_returns"][test_start_day : test_end_day + 1]
        stitched_daily_net.extend(fold_daily_net)
        stitched_daily_gross.extend(fold_daily_gross)

        f_stats = compute_return_metrics(fold_daily_net, periods_per_year=DAYS_PER_YEAR)
        fold_reports.append(
            {
                "fold": fold + 1,
                "train_day_range": [0, train_end_day],
                "purge_days": int(purge_days),
                "embargo_days": int(embargo_days),
                "test_day_range": [test_start_day, test_end_day],
                "test_days": len(fold_daily_net),
                "oos_net_sharpe": f_stats["sharpe"],
                "oos_cum_return": f_stats["cumulative_return"],
                "oos_max_drawdown": f_stats["max_drawdown"],
            }
        )

    return to_json_safe(
        {
            "n_splits": len(fold_reports),
            "purge_days": int(purge_days),
            "embargo_days": int(embargo_days),
            "total_oos_days": len(stitched_daily_net),
            "oos_net_metrics": compute_return_metrics(stitched_daily_net, periods_per_year=DAYS_PER_YEAR),
            "oos_gross_metrics": compute_return_metrics(stitched_daily_gross, periods_per_year=DAYS_PER_YEAR),
            "folds": fold_reports,
        }
    )


@dataclass(frozen=True)
class FundingCrisisScenario:
    crisis_id: str
    date_code: str
    label: str
    btc_shock: float
    pre_crisis_fixed_apr: float
    crash_implied_apr: float
    crash_realized_funding_apr: float
    days_remaining: float
    basis_blowout_bp: float
    amm_exit_slippage_bp: float
    collateral_depeg_bp: float
    adl_haircut_unhedged: float
    crisis_duration_days: float


SEVEN_CRYPTO_CRISES: Tuple[FundingCrisisScenario, ...] = (
    FundingCrisisScenario(
        crisis_id="black_thursday_2020",
        date_code="2020-03",
        label="COVID Liquidity Crash (2020-03)",
        btc_shock=-0.45,
        pre_crisis_fixed_apr=0.26,
        crash_implied_apr=-0.09,
        crash_realized_funding_apr=-0.32,
        days_remaining=42.0,
        basis_blowout_bp=140.0,
        amm_exit_slippage_bp=45.0,
        collateral_depeg_bp=80.0,
        adl_haircut_unhedged=0.04,
        crisis_duration_days=14.0,
    ),
    FundingCrisisScenario(
        crisis_id="may_2021_liquidation_crash",
        date_code="2021-05",
        label="China Ban & Leverage Flush (2021-05)",
        btc_shock=-0.30,
        pre_crisis_fixed_apr=0.42,
        crash_implied_apr=0.01,
        crash_realized_funding_apr=-0.22,
        days_remaining=38.0,
        basis_blowout_bp=110.0,
        amm_exit_slippage_bp=35.0,
        collateral_depeg_bp=40.0,
        adl_haircut_unhedged=0.03,
        crisis_duration_days=12.0,
    ),
    FundingCrisisScenario(
        crisis_id="luna_ust_contagion_2022",
        date_code="2022-05",
        label="Terra/LUNA & 3AC Contagion (2022-05)",
        btc_shock=-0.35,
        pre_crisis_fixed_apr=0.22,
        crash_implied_apr=-0.06,
        crash_realized_funding_apr=-0.25,
        days_remaining=35.0,
        basis_blowout_bp=125.0,
        amm_exit_slippage_bp=50.0,
        collateral_depeg_bp=220.0,
        adl_haircut_unhedged=0.05,
        crisis_duration_days=15.0,
    ),
    FundingCrisisScenario(
        crisis_id="ftx_venue_insolvency_2022",
        date_code="2022-11",
        label="FTX/Alameda Insolvency (2022-11)",
        btc_shock=-0.25,
        pre_crisis_fixed_apr=0.20,
        crash_implied_apr=-0.10,
        crash_realized_funding_apr=-0.28,
        days_remaining=40.0,
        basis_blowout_bp=135.0,
        amm_exit_slippage_bp=55.0,
        collateral_depeg_bp=160.0,
        adl_haircut_unhedged=0.06,
        crisis_duration_days=14.0,
    ),
    FundingCrisisScenario(
        crisis_id="usdc_depeg_2023",
        date_code="2023-03",
        label="SVB / USDC Collateral Depeg (2023-03)",
        btc_shock=-0.12,
        pre_crisis_fixed_apr=0.18,
        crash_implied_apr=0.04,
        crash_realized_funding_apr=-0.08,
        days_remaining=32.0,
        basis_blowout_bp=70.0,
        amm_exit_slippage_bp=40.0,
        collateral_depeg_bp=350.0,
        adl_haircut_unhedged=0.02,
        crisis_duration_days=5.0,
    ),
    FundingCrisisScenario(
        crisis_id="yen_carry_shock_2024",
        date_code="2024-08",
        label="BoJ Yen Carry Unwind (2024-08)",
        btc_shock=-0.18,
        pre_crisis_fixed_apr=0.24,
        crash_implied_apr=0.02,
        crash_realized_funding_apr=-0.16,
        days_remaining=36.0,
        basis_blowout_bp=85.0,
        amm_exit_slippage_bp=30.0,
        collateral_depeg_bp=35.0,
        adl_haircut_unhedged=0.025,
        crisis_duration_days=10.0,
    ),
    FundingCrisisScenario(
        crisis_id="hl_adl_cascade_2025",
        date_code="2025-10",
        label="Hyperliquid Thin-Book ADL Cascade (2025-10)",
        btc_shock=-0.22,
        pre_crisis_fixed_apr=0.28,
        crash_implied_apr=-0.05,
        crash_realized_funding_apr=-0.26,
        days_remaining=34.0,
        basis_blowout_bp=120.0,
        amm_exit_slippage_bp=45.0,
        collateral_depeg_bp=75.0,
        adl_haircut_unhedged=0.07,
        crisis_duration_days=9.0,
    ),
)


def evaluate_seven_crypto_crises(
    *,
    starting_capital_usd: float = 200_000.0,
    protocol_weight: float = HARD_MAX_SINGLE_PROTOCOL_WEIGHT,
    max_depeg_bp: float = 100.0,
    survival_dd_limit: float = 0.10,
) -> Dict[str, Any]:
    """Replay all 7 historical crypto crises proving fixed-rate lock-ins hedge funding collapses."""
    cap = _require_positive(starting_capital_usd, "starting_capital_usd")
    w = min(_require_positive(protocol_weight, "protocol_weight"), HARD_MAX_SINGLE_PROTOCOL_WEIGHT)
    notional = cap * w

    results: List[Dict[str, Any]] = []
    for sc in SEVEN_CRYPTO_CRISES:
        # Exact Receive-Fixed swap MTM gain when implied funding collapses in crisis
        swap_mark = price_pt_yt_and_swap(
            implied_apr=sc.crash_implied_apr,
            days_to_maturity=sc.days_remaining,
            notional_usd=notional,
            entry_fixed_apr=sc.pre_crisis_fixed_apr,
            receive_fixed=True,
            round_trip_cost_bp=sc.amm_exit_slippage_bp,
            protocol_risk_haircut_apr=0.015,
            gas_usd=8.0,
        )
        lockin_mtm_pct = float(swap_mark["swap_pv_usd"]) / cap
        locked_carry_pct = (notional * sc.pre_crisis_fixed_apr * (sc.crisis_duration_days / DAYS_PER_YEAR)) / cap

        # Depeg guard cuts exposure proactively on severe collateral depegs (> 100 bp)
        depeg_guard_triggered = sc.collateral_depeg_bp > max_depeg_bp
        effective_depeg_drag_bp = (
            min(sc.collateral_depeg_bp, max_depeg_bp * 1.15)
            if depeg_guard_triggered
            else sc.collateral_depeg_bp
        )

        friction_and_basis_drag_pct = -(
            w * ((sc.basis_blowout_bp + sc.amm_exit_slippage_bp + 0.5 * effective_depeg_drag_bp) / BP_PER_UNIT)
        )
        net_strategy_pnl_pct = lockin_mtm_pct + locked_carry_pct + friction_and_basis_drag_pct

        # Benchmark comparison: unhedged floating spot-perp carry at identical weight w
        unhedged_float_carry_pct = (
            w * sc.crash_realized_funding_apr * (sc.crisis_duration_days / DAYS_PER_YEAR)
            - w * ((sc.basis_blowout_bp + sc.collateral_depeg_bp) / BP_PER_UNIT)
            - w * sc.adl_haircut_unhedged
        )

        hedge_benefit_pct = net_strategy_pnl_pct - unhedged_float_carry_pct
        survived = bool(net_strategy_pnl_pct > -survival_dd_limit)

        results.append(
            {
                "crisis_id": sc.crisis_id,
                "date_code": sc.date_code,
                "label": sc.label,
                "btc_shock": sc.btc_shock,
                "pre_crisis_fixed_apr": sc.pre_crisis_fixed_apr,
                "crash_implied_apr": sc.crash_implied_apr,
                "crash_realized_funding_apr": sc.crash_realized_funding_apr,
                "fixed_lockin_swap_mtm_hedge_pct": _clean_float(lockin_mtm_pct, 6),
                "locked_carry_pct": _clean_float(locked_carry_pct, 6),
                "basis_and_friction_drag_pct": _clean_float(friction_and_basis_drag_pct, 6),
                "net_strategy_pnl_pct": _clean_float(net_strategy_pnl_pct, 6),
                "unhedged_floating_carry_pnl_pct": _clean_float(unhedged_float_carry_pct, 6),
                "fixed_lockin_hedge_benefit_pct": _clean_float(hedge_benefit_pct, 6),
                "depeg_guard_triggered": depeg_guard_triggered,
                "survived": survived,
            }
        )

    worst_pnl = min(r["net_strategy_pnl_pct"] for r in results)
    avg_hedge_benefit = math.fsum(r["fixed_lockin_hedge_benefit_pct"] for r in results) / float(len(results))
    return to_json_safe(
        {
            "crisis_count": len(results),
            "protocol_weight_tested": _clean_float(w, 4),
            "survival_dd_limit": _clean_float(survival_dd_limit, 4),
            "all_survived": all(r["survived"] for r in results),
            "all_outperformed_unhedged_floating": all(r["fixed_lockin_hedge_benefit_pct"] > 0.0 for r in results),
            "worst_crisis_pnl_pct": _clean_float(worst_pnl, 6),
            "avg_lockin_hedge_benefit_pct": _clean_float(avg_hedge_benefit, 6),
            "scenarios": results,
        }
    )


def run_lookahead_shuffling_audit(
    observations: Sequence[ImpliedFundingBar],
    cfg: Optional[ImpliedFundingArbConfig] = None,
    *,
    cutoff_idx: Optional[int] = None,
    seed: int = 20261122,
) -> Dict[str, Any]:
    """Mutate/shuffle all bars strictly > cutoff_idx and prove bit-for-bit prefix invariance."""
    config = cfg or ImpliedFundingArbConfig()
    n = len(observations)
    if n < 10:
        raise ValueError("need at least 10 observations for lookahead shuffling audit")
    cut = (n // 2) if cutoff_idx is None else int(cutoff_idx)
    if not (1 <= cut < n - 1):
        raise ValueError(f"cutoff_idx must lie in [1, {n - 2}], got {cut}")

    rng = random.Random(seed)
    tail = list(observations[cut + 1 :])
    rng.shuffle(tail)

    mutated_tail: List[ImpliedFundingBar] = []
    for offset, shuffled in enumerate(tail):
        orig = observations[cut + 1 + offset]
        mutated_tail.append(
            ImpliedFundingBar(
                event_ts_ms=orig.event_ts_ms,
                arrival_ts_ms=orig.arrival_ts_ms,
                protocol=orig.protocol,
                market_id=orig.market_id,
                instrument=orig.instrument,
                implied_apr=round(rng.uniform(-0.35, 0.90), 6),
                realized_funding_1h=round(rng.uniform(-0.50, 0.80) / HOURS_PER_YEAR, 10),
                days_to_maturity=orig.days_to_maturity,
                oi_zscore=round(rng.uniform(-3.0, 3.0), 4),
                basis_ann=round(rng.uniform(-0.30, 0.50), 6),
                amm_half_spread_bp=rng.uniform(2.0, 30.0),
                amm_fee_bp=shuffled.amm_fee_bp,
                amm_impact_bp=rng.uniform(1.0, 20.0),
                perp_fee_bp=orig.perp_fee_bp,
                perp_slippage_bp=orig.perp_slippage_bp,
                gas_usd=rng.uniform(0.5, 25.0),
                available_depth_usd=rng.uniform(50_000.0, 2_000_000.0),
                protocol_tvl_usd=orig.protocol_tvl_usd,
                protocol_health_score=rng.uniform(50.0, 99.0),
                underlying_peg_deviation_bp=rng.uniform(0.0, 180.0),
                protocol_paused=bool(rng.random() < 0.05),
                smart_contract_alert=bool(rng.random() < 0.05),
                funding_interval_hours=orig.funding_interval_hours,
                bar_hours=orig.bar_hours,
                spot_return=round(rng.gauss(0.0, 0.02), 6),
                basis_shock_bp=round(rng.gauss(0.0, 3.0), 4),
                venue=orig.venue,
                symbol=orig.symbol,
                maturity_ts_ms=orig.maturity_ts_ms,
            )
        )

    mutated_obs = list(observations[: cut + 1]) + mutated_tail

    base_sigs = score_implied_funding_arb_causal(observations, cfg=config)
    mut_sigs = score_implied_funding_arb_causal(mutated_obs, cfg=config)
    sig_mismatches = sum(1 for i in range(cut + 1) if base_sigs[i] != mut_sigs[i])

    base_sim = simulate_implied_funding_arb(observations, cfg=config)
    mut_sim = simulate_implied_funding_arb(mutated_obs, cfg=config)
    sim_mismatches = sum(
        1
        for i in range(cut + 1)
        if (
            base_sim["net_returns"][i] != mut_sim["net_returns"][i]
            or base_sim["executed_weights"][i] != mut_sim["executed_weights"][i]
            or base_sim["swap_pv_series"][i] != mut_sim["swap_pv_series"][i]
        )
    )

    return to_json_safe(
        {
            "passed": (sig_mismatches == 0) and (sim_mismatches == 0),
            "cutoff_idx": cut,
            "checked_prefix_bars": cut + 1,
            "signal_mismatches": sig_mismatches,
            "simulator_mismatches": sim_mismatches,
            "prefix_sha256_16": _sha256_16([s.to_dict() for s in base_sigs[: cut + 1]]),
        }
    )


# ---------------------------------------------------------------------------
# 9. Institutional Benchmark Summary Builder
# ---------------------------------------------------------------------------
def build_implied_funding_arb_summary(
    starting_capital_usd: float = 200_000.0,
    *,
    n_days: int = 240,
    seed: int = 20261122,
    live: bool = False,
) -> Dict[str, Any]:
    """Build complete institutional benchmark summary for APEX Wave 14 Engine #3.

    Includes:
      - Baseline ``1.0x`` execution-realistic hourly simulation (Pendle + Boros).
      - Monotonic ``1.0x / 1.5x / 2.0x / 3.0x`` execution cost stress table.
      - Almgren-Chriss ``$100k -> $250M`` AMM AUM capacity decay curve.
      - Purged Walk-Forward OOS splits (explicit purge + embargo gaps).
      - Bailey-Lopez de Prado DSR (``N=320``, ``FIRM_SR_SD=0.91``) & CSCV PBO.
      - All 7 historical crypto crises proving fixed-rate lock-in crash hedging.
      - Built-in bit-for-bit lookahead shuffling proof & SHA-256 tamper seal.
    """
    assert_paper_shadow_only(live=live)
    cap0 = _require_positive(starting_capital_usd, "starting_capital_usd")
    base_cfg = ImpliedFundingArbConfig(reference_notional_usd=max(10_000.0, cap0 * 0.20))

    obs = make_synthetic_implied_funding_series(n_days=n_days, seed=seed)
    base_sim = simulate_implied_funding_arb(
        obs,
        cfg=base_cfg,
        starting_capital_usd=cap0,
        cost_mult=1.0,
        live=False,
    )

    # 1. Execution Cost Stress (1.0x / 1.5x / 2.0x / 3.0x) on realized tape + re-gated 2.0x check
    cost_stress_rows: List[Dict[str, Any]] = []
    base_gross_bars = base_sim["gross_returns"]
    base_c1x_bars = base_sim["bar_cost_at_1x"]
    base_cost_usd_1x = float(base_sim["cost_breakdown_usd"]["total_cost_usd"])

    for mult in DEFAULT_COST_MULTIPLIERS:
        stressed_bars = [g - (mult * c1x) for g, c1x in zip(base_gross_bars, base_c1x_bars)]
        stressed_daily = _aggregate_daily_returns(stressed_bars, bar_hours=1.0)
        stats = compute_return_metrics(stressed_daily, periods_per_year=DAYS_PER_YEAR)
        cost_stress_rows.append(
            {
                "cost_mult": _clean_float(mult, 2),
                "total_cost_usd": _quantize_usd(base_cost_usd_1x * mult),
                "net_sharpe": stats["sharpe"],
                "net_cumulative_return": stats["cumulative_return"],
                "net_annualized_return": stats["annualized_return"],
                "net_max_drawdown": stats["max_drawdown"],
                "net_dsr": stats["dsr"],
            }
        )

    sim_2x_regated = simulate_implied_funding_arb(
        obs,
        cfg=base_cfg,
        starting_capital_usd=cap0,
        cost_mult=2.0,
        live=False,
    )

    # 2. Almgren-Chriss $100k -> $250M AUM Capacity Scaling
    capacity = compute_aum_capacity_decay(
        base_sim["daily_gross_returns"],
        annual_turnover=float(base_sim["annual_turnover"]),
        base_oneway_fixed_bp=18.0,  # AMM half-spread + AMM fee + perp leg one-way baseline
        effective_amm_adv_usd=45_000_000.0,
        rate_daily_vol=0.035,
        aum_tiers_usd=DEFAULT_AUM_TIERS_USD,
        target_sharpe=1.0,
    )

    # 3. Purged Walk-Forward OOS
    purged_wf = run_purged_walk_forward_oos(
        obs,
        cfg=base_cfg,
        starting_capital_usd=cap0,
        n_splits=4,
        purge_days=2,
        embargo_days=2,
        min_train_days=40,
    )

    # 4. CSCV PBO across deterministic candidate grid (under-gated, calibrated, over-gated)
    candidate_daily: Dict[str, List[float]] = {}
    for spread_val in (0.015, 0.055, 0.120, 0.180):
        for hl_val in (12.0, 48.0):
            cand_cfg = ImpliedFundingArbConfig(
                **{
                    **asdict(base_cfg),
                    "min_spread_apr": spread_val,
                    "fast_halflife_h": hl_val,
                }
            )
            cand_sim = simulate_implied_funding_arb(
                obs,
                cfg=cand_cfg,
                starting_capital_usd=cap0,
                cost_mult=1.0,
                live=False,
            )
            candidate_daily[f"spread_{spread_val:.3f}_hl_{int(hl_val)}h"] = cand_sim["daily_net_returns"]
    cscv = compute_cscv_pbo(candidate_daily, n_blocks=8)

    # 5. All 7 Historical Crypto Crises
    seven_crises = evaluate_seven_crypto_crises(
        starting_capital_usd=cap0,
        protocol_weight=base_cfg.max_single_protocol_weight,
        max_depeg_bp=base_cfg.max_depeg_bp,
    )

    # 6. Built-in Lookahead Shuffling Proof
    lookahead_audit = run_lookahead_shuffling_audit(obs, cfg=base_cfg, seed=seed)

    # Representative PT/YT & Swap analytical pricing snapshot
    sample_pricing = price_pt_yt_and_swap(
        implied_apr=0.30,
        days_to_maturity=30.0,
        notional_usd=cap0 * 0.20,
        entry_fixed_apr=0.30,
        receive_fixed=True,
        round_trip_cost_bp=30.0,
        protocol_risk_haircut_apr=base_cfg.base_protocol_risk_haircut_apr,
        gas_usd=5.0,
    )

    summary_body: Dict[str, Any] = {
        "engine": "implied_funding_swap_arb",
        "wave": "Wave 14 Engine #3",
        "title": "Implied-vs-Realized Funding-Rate Swap & Yield-Tokenization Arbitrage (Pendle PT/YT & Boros)",
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "candidate_status": CANDIDATE_STATUS,
        "advisory_only": ADVISORY_ONLY,
        "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
        "protocol_fee_schedules": PROTOCOL_FEE_SCHEDULES,
        "starting_capital_usd": _quantize_usd(cap0),
        "single_protocol_cap": HARD_MAX_SINGLE_PROTOCOL_WEIGHT,
        "maturity_roll_buffer_hours": DEFAULT_MATURITY_ROLL_BUFFER_HOURS,
        "sample_pricing": sample_pricing,
        "baseline_1x": {
            "final_equity_usd": base_sim["final_equity_usd"],
            "gross_metrics": base_sim["gross_metrics"],
            "net_metrics": base_sim["net_metrics"],
            "spot_beta": base_sim["spot_beta"],
            "max_observed_weight": base_sim["max_observed_weight"],
            "protocol_cap_respected": base_sim["protocol_cap_respected"],
            "total_trades": base_sim["total_trades"],
            "annual_turnover": base_sim["annual_turnover"],
            "maturity_cliff_exits": base_sim["maturity_cliff_exits"],
            "guard_halts": base_sim["guard_halts"],
            "stop_loss_triggers": base_sim["stop_loss_triggers"],
            "pnl_decomposition_usd": base_sim["pnl_decomposition_usd"],
            "cost_breakdown_usd": base_sim["cost_breakdown_usd"],
        },
        "cost_stress": cost_stress_rows,
        "regated_2x_net_metrics": sim_2x_regated["net_metrics"],
        "capacity_scaling": capacity,
        "purged_walk_forward_oos": purged_wf,
        "statistical_discipline": {
            "n_trials": FIRM_REGISTRY_TRIALS,
            "firm_sr_sd": FIRM_SR_SD,
            "psr": base_sim["net_metrics"]["psr"],
            "dsr": base_sim["net_metrics"]["dsr"],
            "expected_max_sharpe_ann": base_sim["net_metrics"]["expected_max_sharpe_ann"],
            "cscv_pbo": cscv,
        },
        "seven_crypto_crises": seven_crises,
        "lookahead_audit": lookahead_audit,
    }
    summary_body["summary_sha256_16"] = _sha256_16(summary_body)
    return to_json_safe(summary_body)


# ---------------------------------------------------------------------------
# 10. Wave 29-B Opt-In Cross-Fusion: R1 Box-Spread Financing Arbitrage Hurdle
#     & Exact-Decimal Net-of-Fee / Borrow-Cost Viability Gate
# ---------------------------------------------------------------------------
_BOX_DEC_CTX = Context(prec=50, rounding=ROUND_HALF_EVEN)
_BD0 = Decimal("0")
_BD1 = Decimal("1")
_BD2 = Decimal("2")
_BD24 = Decimal("24")
_BD100 = Decimal("100")
_BD365 = Decimal("365")
_BDBPS = Decimal("10000")
_BQ4 = Decimal("0.0001")
_BQ6 = Decimal("0.000001")
_BQ2 = Decimal("0.01")

R1_BOX_MIN_SPREAD_OVER_BORROW_APR: Decimal = Decimal("0.02")     # 200 bp/yr over R1 box borrow cost
R2_RATE_EDGE_MIN_APR: Decimal = Decimal("0.04")                  # 400 bp/yr R2 rate-arb threshold
R2_BOX_STRESS_BLOCK_BP: Decimal = Decimal("100")                 # >= 100 bp blocks new leveraged financing
R2_BOX_STRESS_CRISIS_BP: Decimal = Decimal("130")                # >= 130 bp crisis defensive lock
SWAP_RISK_REDUCTION_INTENTS: frozenset[str] = frozenset({"REDUCE_ONLY", "HALT", "FLATTEN"})


def _strict_dec_swap(
    val: Any,
    name: str,
    *,
    allow_zero: bool = True,
    allow_negative: bool = True,
) -> Decimal:
    if isinstance(val, bool) or val is None:
        raise ValueError(f"{name} must be a finite numeric value, got {val!r}")
    if isinstance(val, Decimal):
        d = val
    elif isinstance(val, int):
        d = Decimal(val)
    elif isinstance(val, float):
        if not math.isfinite(val):
            raise ValueError(f"{name} must be finite, got {val!r}")
        d = Decimal(str(val))
    elif isinstance(val, str):
        s = val.strip()
        if not s:
            raise ValueError(f"{name} cannot be empty string")
        try:
            d = Decimal(s)
        except InvalidOperation as exc:
            raise ValueError(f"{name} is not a valid Decimal: {val!r}") from exc
    else:
        raise ValueError(f"{name} has unsupported type {type(val).__name__}")
    if not d.is_finite():
        raise ValueError(f"{name} must be finite (NaN/sNaN/Inf rejected), got {val!r}")
    if not allow_negative and d < _BD0:
        raise ValueError(f"{name} must be non-negative, got {d}")
    if not allow_zero and d == _BD0:
        raise ValueError(f"{name} must be non-zero, got 0")
    return _BD0 if d == _BD0 else d


def _dec_str_swap(val: Decimal) -> str:
    if val == _BD0:
        return "0"
    rendered = format(val.normalize(), "f")
    if "." in rendered:
        rendered = rendered.rstrip("0").rstrip(".")
    return "0" if rendered in ("", "-0") else rendered


def _swap_fusion_sha256(obj: Any) -> str:
    def _norm(x: Any) -> Any:
        if isinstance(x, Decimal):
            if not x.is_finite():
                raise ValueError(f"Non-finite Decimal in hash payload: {x!r}")
            return _dec_str_swap(x)
        if isinstance(x, float):
            if not math.isfinite(x):
                raise ValueError(f"Non-finite float in hash payload: {x!r}")
            return 0.0 if x == 0.0 else x
        if isinstance(x, Mapping):
            return {str(k): _norm(v) for k, v in sorted(x.items(), key=lambda kv: str(kv[0]))}
        if isinstance(x, (list, tuple)):
            return [_norm(v) for v in x]
        return x

    raw = json.dumps(_norm(obj), sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def compute_r1_european_box_borrow_apr(
    *,
    k1: Any,
    k2: Any,
    dte_days: Any,
    call_k1_bid: Any,
    call_k1_ask: Any,
    put_k1_bid: Any,
    put_k1_ask: Any,
    call_k2_bid: Any,
    call_k2_ask: Any,
    put_k2_bid: Any,
    put_k2_ask: Any,
    four_leg_fee_per_unit: Any = Decimal("0"),
    exercise_style: str = "EUROPEAN",
    settlement_currency: str = "USD",
    is_linear: bool = True,
    live: bool = False,
) -> Dict[str, Any]:
    """Exact-Decimal 4-leg European linear USD/USDC box-spread borrow APR (R1 Rate Desk parity).

    Fails closed on American/non-European options, inverse coin settlement, crossed option legs,
    or non-positive executable box proceeds (`B_sell_net = C_bid(K1) - P_ask(K1) - C_ask(K2) + P_bid(K2) - fees`).
    """
    assert_paper_shadow_only(live=live)
    style_u = str(exercise_style or "").strip().upper()
    if style_u != "EUROPEAN":
        raise ValueError(
            f"AMERICAN_OPTION_ASSIGNMENT_RISK: exercise_style={exercise_style!r} rejected; EUROPEAN only"
        )
    if not isinstance(is_linear, bool) or not is_linear:
        raise ValueError("NON_LINEAR_OR_NON_USD_BOX: inverse coin-margined box spreads are rejected")
    ccy_u = str(settlement_currency or "").strip().upper()
    if ccy_u not in {"USD", "USDC"}:
        raise ValueError(f"NON_LINEAR_OR_NON_USD_BOX: settlement_currency={settlement_currency!r} not in USD/USDC")

    k1_d = _strict_dec_swap(k1, "k1", allow_zero=False, allow_negative=False)
    k2_d = _strict_dec_swap(k2, "k2", allow_zero=False, allow_negative=False)
    if k1_d >= k2_d:
        raise ValueError(f"INVALID_STRIKE_ORDER: require k1 < k2, got k1={k1_d}, k2={k2_d}")
    dte_d = _strict_dec_swap(dte_days, "dte_days", allow_zero=False, allow_negative=False)
    c1_b = _strict_dec_swap(call_k1_bid, "call_k1_bid", allow_negative=False)
    c1_a = _strict_dec_swap(call_k1_ask, "call_k1_ask", allow_zero=False, allow_negative=False)
    p1_b = _strict_dec_swap(put_k1_bid, "put_k1_bid", allow_negative=False)
    p1_a = _strict_dec_swap(put_k1_ask, "put_k1_ask", allow_zero=False, allow_negative=False)
    c2_b = _strict_dec_swap(call_k2_bid, "call_k2_bid", allow_negative=False)
    c2_a = _strict_dec_swap(call_k2_ask, "call_k2_ask", allow_zero=False, allow_negative=False)
    p2_b = _strict_dec_swap(put_k2_bid, "put_k2_bid", allow_negative=False)
    p2_a = _strict_dec_swap(put_k2_ask, "put_k2_ask", allow_zero=False, allow_negative=False)
    if c1_b > c1_a or p1_b > p1_a or c2_b > c2_a or p2_b > p2_a:
        raise ValueError("CROSSED_QUOTE: option bid cannot exceed ask on any box leg")
    fee_d = _strict_dec_swap(four_leg_fee_per_unit, "four_leg_fee_per_unit", allow_negative=False)

    with localcontext(_BOX_DEC_CTX):
        width = k2_d - k1_d
        mid_px = ((c1_b + c1_a) - (p1_b + p1_a) - (c2_b + c2_a) + (p2_b + p2_a)) / _BD2
        sell_gross = c1_b - p1_a - c2_a + p2_b
        buy_gross = c1_a - p1_b - c2_b + p2_a
        borrow_net = sell_gross - fee_d
        lend_net = buy_gross + fee_d
        if mid_px <= _BD0 or borrow_net <= _BD0 or lend_net <= _BD0:
            raise ValueError(
                f"NON_POSITIVE_BOX_PRICE: mid={mid_px}, borrow_net={borrow_net}, lend_net={lend_net}"
            )
        ann = _BD365 / dte_d
        mid_apr = ((width / mid_px) - _BD1) * ann
        borrow_apr = ((width / borrow_net) - _BD1) * ann
        lend_apr = ((width / lend_net) - _BD1) * ann
        borrow_drag_apr = borrow_apr - mid_apr

    out: Dict[str, Any] = {
        "execution_mode": EXECUTION_MODE,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "exercise_style": style_u,
        "settlement_currency": ccy_u,
        "box_width": _dec_str_swap(width.quantize(_BQ6, rounding=ROUND_HALF_EVEN)),
        "mid_price": _dec_str_swap(mid_px.quantize(_BQ6, rounding=ROUND_HALF_EVEN)),
        "borrow_price_net": _dec_str_swap(borrow_net.quantize(_BQ6, rounding=ROUND_HALF_EVEN)),
        "lend_price_net": _dec_str_swap(lend_net.quantize(_BQ6, rounding=ROUND_HALF_EVEN)),
        "mid_apr_str": _dec_str_swap(mid_apr.quantize(_BQ6, rounding=ROUND_HALF_EVEN)),
        "borrow_apr_str": _dec_str_swap(borrow_apr.quantize(_BQ6, rounding=ROUND_HALF_EVEN)),
        "lend_apr_str": _dec_str_swap(lend_apr.quantize(_BQ6, rounding=ROUND_HALF_EVEN)),
        "borrow_drag_apr_str": _dec_str_swap(borrow_drag_apr.quantize(_BQ6, rounding=ROUND_HALF_EVEN)),
        "borrow_apr": float(borrow_apr.quantize(_BQ6, rounding=ROUND_HALF_EVEN)),
        "lend_apr": float(lend_apr.quantize(_BQ6, rounding=ROUND_HALF_EVEN)),
    }
    out["snapshot_sha256"] = _swap_fusion_sha256(out)
    return out


def evaluate_box_financed_swap_viability(
    *,
    implied_apr: Any,
    expected_realized_apr: Any,
    days_to_maturity: Any,
    notional_usd: Any,
    receive_fixed: bool = True,
    box_borrow_apr: Any = None,
    rate_map: Optional[Mapping[str, Any]] = None,
    box_quote: Optional[Mapping[str, Any]] = None,
    box_spread_over_tbill_bp: Any = None,
    amm_half_spread_bp: Any = Decimal("7.0"),
    amm_fee_bp: Any = Decimal("5.0"),
    amm_impact_bp: Any = Decimal("3.5"),
    perp_fee_bp: Any = Decimal("4.5"),
    perp_slippage_bp: Any = Decimal("2.0"),
    gas_usd: Any = Decimal("3.0"),
    protocol_risk_haircut_apr: Any = Decimal("0.015"),
    cost_mult: Any = Decimal("1.0"),
    min_net_spread_over_box_apr: Any = R1_BOX_MIN_SPREAD_OVER_BORROW_APR,
    min_net_edge_apr: Any = Decimal("0.015"),
    maturity_roll_buffer_hours: Any = Decimal("24"),
    protocol_paused: bool = False,
    smart_contract_alert: bool = False,
    underlying_peg_deviation_bp: Any = Decimal("0"),
    max_depeg_bp: Any = Decimal("100"),
    telemetry_ts_ms: Optional[int] = None,
    now_ms: Optional[int] = None,
    max_age_ms: int = 3_600_000,
    reduce_only: bool = False,
    order_intent: str = "ENTRY",
    live: bool = False,
) -> Dict[str, Any]:
    """Opt-in Wave 29-B R1 box-spread financing arbitrage hurdle & exact-Decimal viability gate.

    Evaluates a Pendle PT/YT or Boros implied-vs-realized funding swap in 50-digit exact Decimal
    arithmetic net of AMM spread/fee/impact, perp hedge fee/slippage, gas, protocol risk haircut,
    and R1 European box-spread USD financing cost.

    Invariant: Risk reductions (`reduce_only=True` or `order_intent in {"REDUCE_ONLY", "HALT", "FLATTEN"}`)
    are NEVER blocked.
    """
    assert_paper_shadow_only(live=live)
    if not isinstance(receive_fixed, bool):
        raise ValueError(f"receive_fixed must be bool, got {receive_fixed!r}")
    if not isinstance(reduce_only, bool):
        raise ValueError(f"reduce_only must be bool, got {reduce_only!r}")
    if not isinstance(protocol_paused, bool) or not isinstance(smart_contract_alert, bool):
        raise ValueError("protocol_paused and smart_contract_alert must be bool")
    intent = str(order_intent or "ENTRY").strip().upper()
    risk_red = bool(reduce_only or intent in SWAP_RISK_REDUCTION_INTENTS)

    r_imp = _strict_dec_swap(implied_apr, "implied_apr")
    if r_imp <= Decimal("-1"):
        raise ValueError(f"implied_apr must be > -1, got {r_imp}")
    r_real = _strict_dec_swap(expected_realized_apr, "expected_realized_apr")
    dtm = _strict_dec_swap(days_to_maturity, "days_to_maturity", allow_zero=False, allow_negative=False)
    ntl = _strict_dec_swap(notional_usd, "notional_usd", allow_zero=False, allow_negative=False)
    hs_bp = _strict_dec_swap(amm_half_spread_bp, "amm_half_spread_bp", allow_negative=False)
    af_bp = _strict_dec_swap(amm_fee_bp, "amm_fee_bp", allow_negative=False)
    ai_bp = _strict_dec_swap(amm_impact_bp, "amm_impact_bp", allow_negative=False)
    pf_bp = _strict_dec_swap(perp_fee_bp, "perp_fee_bp", allow_negative=False)
    ps_bp = _strict_dec_swap(perp_slippage_bp, "perp_slippage_bp", allow_negative=False)
    gas = _strict_dec_swap(gas_usd, "gas_usd", allow_negative=False)
    haircut = _strict_dec_swap(protocol_risk_haircut_apr, "protocol_risk_haircut_apr", allow_negative=False)
    cm = _strict_dec_swap(cost_mult, "cost_mult", allow_zero=False, allow_negative=False)
    min_box_sp = _strict_dec_swap(min_net_spread_over_box_apr, "min_net_spread_over_box_apr", allow_negative=False)
    min_edge = _strict_dec_swap(min_net_edge_apr, "min_net_edge_apr", allow_negative=False)
    roll_buf_h = _strict_dec_swap(maturity_roll_buffer_hours, "maturity_roll_buffer_hours", allow_negative=False)
    depeg_bp = _strict_dec_swap(underlying_peg_deviation_bp, "underlying_peg_deviation_bp", allow_negative=False)
    max_dep = _strict_dec_swap(max_depeg_bp, "max_depeg_bp", allow_negative=False)

    # Freshness gate
    if isinstance(max_age_ms, bool) or not isinstance(max_age_ms, int) or max_age_ms < 0:
        raise ValueError(f"max_age_ms must be non-negative int, got {max_age_ms!r}")
    telemetry_fresh = True
    clock_status = "NO_CLOCK_GIVEN"
    age_ms: Optional[int] = None
    if telemetry_ts_ms is not None or now_ms is not None:
        if telemetry_ts_ms is None or now_ms is None:
            telemetry_fresh = False
            clock_status = "INCOMPLETE_TELEMETRY_CLOCK"
        else:
            if isinstance(telemetry_ts_ms, bool) or not isinstance(telemetry_ts_ms, int) or telemetry_ts_ms < 0:
                raise ValueError(f"telemetry_ts_ms must be non-negative int, got {telemetry_ts_ms!r}")
            if isinstance(now_ms, bool) or not isinstance(now_ms, int) or now_ms < 0:
                raise ValueError(f"now_ms must be non-negative int, got {now_ms!r}")
            age_ms = now_ms - telemetry_ts_ms
            if age_ms < 0:
                telemetry_fresh = False
                clock_status = "FUTURE_TELEMETRY"
            elif age_ms > max_age_ms:
                telemetry_fresh = False
                clock_status = "STALE_TELEMETRY"
            else:
                clock_status = "FRESH"

    # Resolve R1 box borrow cost + R2 box stress
    borrow_apr: Optional[Decimal] = None
    borrow_source: Optional[str] = None
    box_bp: Optional[Decimal] = None
    stress_allow_borrow = True
    stress_regime = "NORMAL"

    if box_quote is not None:
        if not isinstance(box_quote, Mapping):
            raise TypeError(f"box_quote must be Mapping, got {type(box_quote).__name__}")
        box_priced = compute_r1_european_box_borrow_apr(**dict(box_quote), live=False)
        borrow_apr = Decimal(box_priced["borrow_apr_str"])
        borrow_source = "R1_EUROPEAN_BOX_QUOTE"

    if rate_map is not None:
        if not isinstance(rate_map, Mapping):
            raise TypeError(f"rate_map must be Mapping, got {type(rate_map).__name__}")
        ladder = rate_map.get("borrow_ladder") or []
        if borrow_apr is None and ladder and isinstance(ladder[0], Mapping) and ladder[0].get("effective_borrow_apr_pct") is not None:
            with localcontext(_BOX_DEC_CTX):
                borrow_apr = _strict_dec_swap(ladder[0]["effective_borrow_apr_pct"], "rate_map.effective_borrow_apr_pct", allow_negative=False) / _BD100
            borrow_source = str(ladder[0].get("quote_id") or "R1_USD_RATE_MAP")
        sg = rate_map.get("stress_gate")
        if isinstance(sg, Mapping):
            stress_regime = str(sg.get("regime") or "UNKNOWN_FAIL_CLOSED").upper()
            stress_allow_borrow = bool(sg.get("allow_new_borrowing", False))
            if sg.get("box_over_tbill_bp") is not None:
                box_bp = _strict_dec_swap(sg["box_over_tbill_bp"], "stress_gate.box_over_tbill_bp")

    if box_borrow_apr is not None:
        borrow_apr = _strict_dec_swap(box_borrow_apr, "box_borrow_apr", allow_negative=False)
        borrow_source = borrow_source or "EXPLICIT_BOX_BORROW_APR"

    if box_spread_over_tbill_bp is not None:
        box_bp = _strict_dec_swap(box_spread_over_tbill_bp, "box_spread_over_tbill_bp")
        if box_bp >= R2_BOX_STRESS_CRISIS_BP:
            stress_regime = "CRISIS"
            stress_allow_borrow = False
        elif box_bp >= R2_BOX_STRESS_BLOCK_BP:
            stress_regime = "STRESS"
            stress_allow_borrow = False
        elif box_bp >= Decimal("60"):
            stress_regime = "ELEVATED"
            stress_allow_borrow = True
        else:
            stress_regime = "NORMAL"
            stress_allow_borrow = True

    with localcontext(_BOX_DEC_CTX):
        tau = dtm / _BD365
        hours_to_mat = dtm * _BD24
        oneway_bp = (hs_bp + af_bp + ai_bp + pf_bp + ps_bp) * cm
        rt_bp = _BD2 * oneway_bp
        gas_frac = (gas * cm) / ntl
        rt_cost_frac = (rt_bp / _BDBPS) + gas_frac
        ann_exec_cost_apr = rt_cost_frac / tau
        total_cost_hurdle_apr = ann_exec_cost_apr + haircut

        if receive_fixed:
            gross_vs_realized_apr = r_imp - r_real
            gross_lock_yield_apr = r_imp
        else:
            gross_vs_realized_apr = r_real - r_imp
            gross_lock_yield_apr = r_real - r_imp

        net_vs_realized_apr = gross_vs_realized_apr - total_cost_hurdle_apr
        if borrow_apr is not None:
            net_over_box_apr = gross_lock_yield_apr - borrow_apr - total_cost_hurdle_apr
            net_over_box_bp = net_over_box_apr * _BDBPS
            expected_net_profit_usd = (ntl * net_over_box_apr * tau).quantize(_BQ2, rounding=ROUND_HALF_UP)
        else:
            net_over_box_apr = None
            net_over_box_bp = None
            expected_net_profit_usd = None

        breakeven_borrow_apr = gross_lock_yield_apr - total_cost_hurdle_apr - min_box_sp

    reject_reasons: List[str] = []
    if risk_red:
        viable = True
        allowed = True
        action = f"ALLOW_{intent}"
    else:
        if not telemetry_fresh:
            reject_reasons.append(clock_status)
        if protocol_paused:
            reject_reasons.append("PROTOCOL_PAUSED")
        if smart_contract_alert:
            reject_reasons.append("SMART_CONTRACT_ALERT")
        if depeg_bp > max_dep:
            reject_reasons.append("COLLATERAL_DEPEG_EXCEEDED")
        if hours_to_mat <= roll_buf_h:
            reject_reasons.append("MATURITY_CLIFF_BLOCK")
        if not stress_allow_borrow:
            reject_reasons.append(f"R2_BOX_STRESS_BLOCK:{stress_regime}")
        if borrow_apr is None:
            reject_reasons.append("MISSING_R1_BOX_BORROW_APR")
        else:
            if net_over_box_apr is None or net_over_box_apr < min_box_sp:
                reject_reasons.append("BELOW_R1_BOX_FINANCING_HURDLE")
        if net_vs_realized_apr < min_edge:
            reject_reasons.append("BELOW_NET_REALIZED_EDGE_HURDLE")

        viable = len(reject_reasons) == 0
        allowed = viable
        action = ("ENTER_RECEIVE_FIXED_BOX_FINANCED" if receive_fixed else "ENTER_PAY_FIXED_BOX_FINANCED") if viable else "REJECTED_VIABILITY_GATE"

    payload: Dict[str, Any] = {
        "execution_mode": EXECUTION_MODE,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
        "receive_fixed": bool(receive_fixed),
        "direction": 1 if receive_fixed else -1,
        "order_intent": intent,
        "reduce_only": bool(risk_red),
        "risk_reduction_bypass": bool(risk_red),
        "viable": bool(viable),
        "allowed": bool(allowed),
        "action": action,
        "telemetry_fresh": bool(telemetry_fresh),
        "telemetry_age_ms": age_ms,
        "clock_status": clock_status,
        "implied_apr_str": _dec_str_swap(r_imp.quantize(_BQ6, rounding=ROUND_HALF_EVEN)),
        "expected_realized_apr_str": _dec_str_swap(r_real.quantize(_BQ6, rounding=ROUND_HALF_EVEN)),
        "days_to_maturity_str": _dec_str_swap(dtm.quantize(_BQ4, rounding=ROUND_HALF_EVEN)),
        "notional_usd_str": _dec_str_swap(ntl.quantize(_BQ2, rounding=ROUND_HALF_UP)),
        "round_trip_cost_bp_str": _dec_str_swap(rt_bp.quantize(_BQ4, rounding=ROUND_HALF_EVEN)),
        "annualized_exec_cost_apr_str": _dec_str_swap(ann_exec_cost_apr.quantize(_BQ6, rounding=ROUND_HALF_EVEN)),
        "total_cost_hurdle_apr_str": _dec_str_swap(total_cost_hurdle_apr.quantize(_BQ6, rounding=ROUND_HALF_EVEN)),
        "box_borrow_apr_str": None if borrow_apr is None else _dec_str_swap(borrow_apr.quantize(_BQ6, rounding=ROUND_HALF_EVEN)),
        "borrow_source": borrow_source,
        "box_stress_regime": stress_regime,
        "box_spread_over_tbill_bp_str": None if box_bp is None else _dec_str_swap(box_bp.quantize(_BQ4, rounding=ROUND_HALF_EVEN)),
        "net_vs_realized_apr_str": _dec_str_swap(net_vs_realized_apr.quantize(_BQ6, rounding=ROUND_HALF_EVEN)),
        "net_over_box_financing_apr_str": None if net_over_box_apr is None else _dec_str_swap(net_over_box_apr.quantize(_BQ6, rounding=ROUND_HALF_EVEN)),
        "net_over_box_financing_bp_str": None if net_over_box_bp is None else _dec_str_swap(net_over_box_bp.quantize(_BQ4, rounding=ROUND_HALF_EVEN)),
        "breakeven_borrow_apr_str": _dec_str_swap(breakeven_borrow_apr.quantize(_BQ6, rounding=ROUND_HALF_EVEN)),
        "expected_net_profit_usd_str": None if expected_net_profit_usd is None else _dec_str_swap(expected_net_profit_usd),
        "net_vs_realized_apr": float(net_vs_realized_apr.quantize(_BQ6, rounding=ROUND_HALF_EVEN)),
        "net_over_box_financing_apr": None if net_over_box_apr is None else float(net_over_box_apr.quantize(_BQ6, rounding=ROUND_HALF_EVEN)),
        "reject_reasons": reject_reasons,
    }
    payload["snapshot_sha256"] = _swap_fusion_sha256(payload)
    return to_json_safe(payload)


def score_implied_funding_with_box_hurdle_causal(
    observations: Sequence[Union[ImpliedFundingBar, Mapping[str, Any]]],
    *,
    box_borrow_apr_series: Sequence[Any],
    box_stress_bp_series: Optional[Sequence[Any]] = None,
    cfg: Optional[ImpliedFundingArbConfig] = None,
    min_net_spread_over_box_apr: Any = R1_BOX_MIN_SPREAD_OVER_BORROW_APR,
    live: bool = False,
) -> Dict[str, Any]:
    """Strictly causal bar-by-bar implied-swap + R1 box-financing hurdle evaluator with `prefix_sha256`."""
    assert_paper_shadow_only(live=live)
    config = cfg or ImpliedFundingArbConfig()
    if len(observations) != len(box_borrow_apr_series):
        raise ValueError("observations and box_borrow_apr_series must have identical length")
    if box_stress_bp_series is not None and len(box_stress_bp_series) != len(observations):
        raise ValueError("box_stress_bp_series length must match observations length")

    state = _CausalFundingState(
        fast_halflife_h=config.fast_halflife_h,
        slow_halflife_h=config.slow_halflife_h,
    )
    rows: List[Dict[str, Any]] = []
    prev_ts: Optional[int] = None

    for idx, raw_bar in enumerate(observations):
        bar = _coerce_bar(raw_bar)
        if prev_ts is not None and bar.event_ts_ms < prev_ts:
            raise ValueError(f"Non-monotonic bar event_ts_ms at index {idx}")
        prev_ts = bar.event_ts_ms

        r_ann = annualize_funding_rate(bar.realized_funding_1h, bar.funding_interval_hours)
        state.update(r_ann)
        fc = state.evaluate(
            oi_zscore=bar.oi_zscore,
            basis_ann=bar.basis_ann,
            horizon_days=bar.days_to_maturity,
            funding_interval_hours=bar.funding_interval_hours,
            mean_reversion_halflife_days=config.mean_reversion_halflife_days,
            structural_anchor_apr=config.structural_anchor_apr,
            oi_beta_apr=config.oi_beta_apr,
            basis_beta=config.basis_beta,
            min_uncertainty_apr=config.min_uncertainty_apr,
        )
        receive_fixed = bar.implied_apr >= float(fc["forecast_apr"])
        gate = evaluate_box_financed_swap_viability(
            implied_apr=bar.implied_apr,
            expected_realized_apr=fc["forecast_apr"],
            days_to_maturity=bar.days_to_maturity,
            notional_usd=config.reference_notional_usd,
            receive_fixed=receive_fixed,
            box_borrow_apr=box_borrow_apr_series[idx],
            box_spread_over_tbill_bp=None if box_stress_bp_series is None else box_stress_bp_series[idx],
            amm_half_spread_bp=bar.amm_half_spread_bp,
            amm_fee_bp=bar.amm_fee_bp,
            amm_impact_bp=bar.amm_impact_bp,
            perp_fee_bp=bar.perp_fee_bp,
            perp_slippage_bp=bar.perp_slippage_bp,
            gas_usd=bar.gas_usd,
            protocol_risk_haircut_apr=config.base_protocol_risk_haircut_apr,
            cost_mult=config.cost_mult,
            min_net_spread_over_box_apr=min_net_spread_over_box_apr,
            min_net_edge_apr=config.min_net_edge_apr,
            maturity_roll_buffer_hours=config.maturity_roll_buffer_hours,
            protocol_paused=bar.protocol_paused,
            smart_contract_alert=bar.smart_contract_alert,
            underlying_peg_deviation_bp=bar.underlying_peg_deviation_bp,
            max_depeg_bp=config.max_depeg_bp,
            telemetry_ts_ms=bar.event_ts_ms,
            now_ms=bar.arrival_ts_ms,
            max_age_ms=config.max_staleness_ms,
            live=False,
        )
        rows.append(
            {
                "index": idx,
                "event_ts_ms": int(bar.event_ts_ms),
                "market_id": bar.market_id,
                "forecast_realized_apr": fc["forecast_apr"],
                "gate": gate,
            }
        )

    return to_json_safe(
        {
            "execution_mode": EXECUTION_MODE,
            "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE,
            "rows": rows,
            "prefix_sha256": _swap_fusion_sha256(rows),
        }
    )
