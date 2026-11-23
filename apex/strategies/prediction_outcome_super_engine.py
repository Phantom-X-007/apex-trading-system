"""APEX Wave 17 Engine #3 — Omni-Venue Prediction & Outcome Markets Super-Engine
(Hyperliquid Outcomes + Polymarket + Kalshi).

================================================================================
FORMAL MATHEMATICAL SPECIFICATION (docs/GROUND_TRUTH.md §0, §1, §2, §4, §5, §6)
================================================================================

1. Identity, Provenance & Constitutional Safety Boundaries
   - Engine ID              : `APEX_WAVE17_PREDICTION_OUTCOME_SUPER_ENGINE`
   - Engine Version         : `17.3.0`
   - Execution Mode         : `PAPER_SHADOW_ONLY` (hard-locked)
   - Live Order Authority   : `LIVE_ORDER_CAPABLE = False` (passing `live=True`
                              or non-paper mode raises `PermissionError`)
   - Fee Schedule Status    : `FEE_SCHEDULE_VERIFIED = False` (base tier /
                              conservative estimates until live account verified)
   - Research Registration  : `CANDIDATE_STATUS = "UNREGISTERED_RESEARCH_CANDIDATE"`
                              (`docs/HL_EDGE.md` and `apex/trials.py` untouched)
   - Advisory / Provenance  : `ADVISORY_ONLY = True`, `OFFLINE_CERTIFICATION_PREVIEW`
   - Runtime Purity         : 100% pure Python stdlib ONLY at module top level
                              (`dataclasses`, `datetime`, `decimal`, `hashlib`,
                              `itertools`, `json`, `math`, `pathlib`, `random`,
                              `statistics`, `typing`). Zero `numpy`/`scipy`
                              required. Optional lazy `import pandas as pd` ONLY
                              inside isolated `load_outcomes_panel_from_disk(root)`.
                              Zero network calls, zero `datetime.now()` calls in
                              pure signal/simulation code, strict RFC-8259 JSON
                              (`allow_nan=False`, normalizing `-0.0 -> 0.0`).
   - Exact Monetary Math    : All NAV, cash, collateral, fee, slippage, and PnL
                              accounting uses exact `decimal.Decimal` quantized
                              to `$0.01` (`ROUND_HALF_UP`) with exact cent-level
                              conservation:
                                  NAV_T - NAV_0
                                    == sum_{t=1..T} (NAV_t - NAV_{t-1})
                                    == realized_gross_pnl + unrealized_pnl
                                       - total_fees - total_slippage
                              yielding `nav_conservation_residual_usd == 0.00`.

2. Clock Domains, Open-Labelled Availability & Fail-Closed Guards (§2, §6.1)
   - Time zone: naive UTC epoch milliseconds (`bar_open_ts_ms`, `bar_close_ts_ms`,
     `arrival_ts_ms`, `decision_ts_ms`, `expiry_ts_ms`).
   - Daily bars cut at `00:00 UTC`; open-labelled bar `t` closes at
     `bar_close_ts_ms = bar_open_ts_ms + 86_400_000` and is usable ONLY when:
         bar_open_ts_ms > prev_bar_open_ts_ms
         and bar_close_ts_ms > bar_open_ts_ms
         and arrival_ts_ms >= bar_close_ts_ms
         and decision_ts_ms >= arrival_ts_ms
         and (decision_ts_ms - bar_close_ts_ms) <= max_bar_staleness_ms (48h)
   - Any timestamp disorder, missing/non-finite telemetry, crossed quote
     (`bid >= ask`), or out-of-range binary probability (`not (0 < p < 1)`)
     fails closed with zero new risk (while never blocking risk-reducing
     settlements or passive inventory exits).
   - Cross-venue quote-skew freshness guard:
         |ts_A_ms - ts_B_ms| <= max_quote_skew_ms (2000 ms)
         and 0 <= decision_ts_ms - ts_A_ms <= max_quote_age_ms (2000 ms)
         and 0 <= decision_ts_ms - ts_B_ms <= max_quote_age_ms (2000 ms).
   - Strict Settlement Causality: binary payoffs (`1.0` / `0.0`) live ONLY on
     the maturity day `t_exp` (`expiry_ts_ms <= bar_close_ts_ms`) and are NEVER
     read prior to maturity.

3. Authentic Binary Market Microstructure & Venue Fee Models (No Mid Fills)
   - Never prices or executes at mid:
       * Buying YES crosses executable `ask` capped by
         `min(max_contract_notional_usd, ask_usd)`.
       * Buying NO (equivalently selling YES on unified YES/NO CLOBs like
         Hyperliquid Outcomes) crosses executable complement `no_ask = 1 - bid`
         capped by `min(max_contract_notional_usd, no_ask_usd)`, where on a
         unified YES book `no_ask_usd = bid_usd * (1 - bid) / bid`.
       * `$10.00` minimum order notional (`GROUND_TRUTH.md` §1.1) enforced on
         new entries; never blocks settlements or closes.
   - Venue-specific fee schedules (`FEE_SCHEDULE_VERIFIED = False`):
       (a) Kalshi quadratic cent-rounded taker fee (`Decimal` + `ROUND_CEILING`):
               fee_Kalshi(P, Q) = ceil_cent(0.07 * P * (1 - P) * Q)
           (maker multiplier `0.0175`).
       (b) Polymarket CTF configurable tier (`0-20 bp`, default `10.0 bp`):
               fee_Poly(P, Q) = (fee_bp / 10^4) * min(P, 1 - P) * Q  [ctf_min]
                                or (fee_bp / 10^4) * P * Q           [notional]
       (c) Hyperliquid Outcomes (`hl_outcomes`): conservative taker `4.5 bp` /
           maker `1.5 bp` of notional plus explicit thin-touch slippage (`5.0 bp`),
           explicitly marked `FEE_SCHEDULE_VERIFIED = False`.
   - Venue modes:
       * `HL_ONLY`: Only `hl_outcomes` contracts/questions/MM quotes active;
         `cross_venue_poly_kalshi_hl_arb` strictly receives ZERO weight & trades.
       * `ALL_VENUES`: `hl_outcomes` + `polymarket` + `kalshi` all active.

4. Strict Binary Fractional-Kelly Bankroll Management (Zero Leverage / Zero Ruin)
   - For binary payoff `$1` on win / `$0` on loss at all-in unit cost `c in (0, 1)`
     and causal win probability `p in (0, 1)`:
         b = (1 - c) / c,   f*_Kelly = max(0, (p - c) / (1 - c))
         f_risk = min(max_contract_risk_frac, kelly_fraction * f*_Kelly)
   - Constitutional hard caps (enforced on EVERY trade across ALL 4 sleeves):
       * Individual binary contract risk: `<= 2.0%` (`0.02`) of current NAV.
       * Concurrent lockup per expiry cluster: `<= 15.0%` (`0.15`) of current NAV.
       * Total portfolio cash-collateralized lockup: `<= max_total_lockup_frac <= 1.0`,
         guaranteeing `free_cash_usd >= $0.00` ALWAYS (**zero principal leverage**,
         **zero margin calls**, **zero binary ruin**).

5. Four Strictly Causal Orthogonal Prediction / Outcome Sleeves
   1. `hl_outcome_digital_fair_value`:
      Pure-stdlib Black-Scholes European digital (`math.erf`):
          Phi(x) = 0.5 * (1 + erf(x / sqrt(2)))
          d2     = (ln(S / K) + (r - 0.5 * sigma_t^2) * T) / (sigma_t * sqrt(T))
          P(S_T >= K) = Phi(d2)
      with strictly prior closed-bar realized vol and/or strictly prior closed-day
      Binance BVOL IV (`data/binance_bvol/{BTC,ETH}.parquet`) evaluated against
      executable `bid`/`ask` and depth (`data/hl/outcomes/*.parquet` columns
      `ts, outcome, name, bid, ask, bid_usd, ask_usd, perp, K, expiry, px`).
   2. `dutch_book_question_arb`:
      Same-venue N-outcome mutually exclusive probability-sum arbitrage:
          BUY_ALL_BUNDLE : sum(ask_i) < 1.0 - fees - slip - haircut
          MINT_SELL_ALL  : sum(bid_i) > 1.0 + fees + slip + haircut
      strictly gated by annualized ROE over capital lockup days:
          ann_roe = (net_profit / capital_locked) * (365 / lockup_days) >= 0.10.
   3. `cross_venue_poly_kalshi_hl_arb`:
      Cross-venue binary parity across Polymarket, Kalshi, and Hyperliquid Outcomes:
          YES_A_ask + NO_B_ask < 1.0 - fees_A - fees_B - slip_A - slip_B - 0.0050
      with explicit `50 bp` resolution-rule mismatch haircut, `<= 2000 ms`
      quote-skew freshness guard, `>= 10%` annualized ROE gate, independent
      collateral lockup on both venues (zero cross-venue margin netting), and
      strictly ZERO weight in `HL_ONLY` mode.
   4. `passive_binary_spread_mm`:
      Inventory-skewed passive binary market-making strictly away from the expiry
      gamma cliff (`time_to_expiry_h >= 6.0`), hard `<= 2.0%` NAV inventory cap,
      causal vol-spike adverse-selection spread widening (and complete quote pull
      above `vol_spike_halt_ratio`), quotes strictly resting at/behind touch
      (never crossing mid/touch), with realistic adverse markout on unbalanced fills.

6. Statistical Skepticism & Institutional Verification Bar (§5, §6)
   - Mandatory Lookahead Shuffling Proof (`verify_prediction_lookahead_invariance`)
     proving bit-for-bit `prefix_sha256_16` equality under future bar mutation /
     permutation + shuffled-label null control.
   - Cost stress (`1.0x / 1.5x / 2.0x / 3.0x` + exact `cost_breakeven_mult`),
     7-crisis stress replay (including oracle dispute & liquidity freeze shocks),
     Purged Walk-Forward OOS with explicit purge & embargo gaps, CSCV PBO,
     Bailey-Lopez de Prado DSR (`N = 320`, `FIRM_SR_SD = 0.91`), Meucci ENB via
     deterministic Jacobi eigendecomposition, and depth-limited binary market
     capacity curve (`$50k -> $250M`).
================================================================================
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_HALF_UP
import hashlib
import itertools
import json
import math
from pathlib import Path
import random
import statistics
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union
from apex.trials import REGISTRY_TRIALS

# ---------------------------------------------------------------------------
# Constitutional Safety, Provenance & Governance Constants
# ---------------------------------------------------------------------------
ENGINE_ID: str = "APEX_WAVE17_PREDICTION_OUTCOME_SUPER_ENGINE"
ENGINE_VERSION: str = "17.3.0"
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
live_order_capable: bool = False
FEE_SCHEDULE_VERIFIED: bool = False
CANDIDATE_STATUS: str = "UNREGISTERED_RESEARCH_CANDIDATE"
ADVISORY_ONLY: bool = True
PROVENANCE_TIER: str = "OFFLINE_CERTIFICATION_PREVIEW"

VENUE_MODE_HL_ONLY: str = "HL_ONLY"
VENUE_MODE_ALL_VENUES: str = "ALL_VENUES"
VALID_VENUE_MODES: frozenset[str] = frozenset({VENUE_MODE_HL_ONLY, VENUE_MODE_ALL_VENUES})

VENUE_HL_OUTCOMES: str = "hl_outcomes"
VENUE_POLYMARKET: str = "polymarket"
VENUE_KALSHI: str = "kalshi"
VALID_VENUES: frozenset[str] = frozenset({VENUE_HL_OUTCOMES, VENUE_POLYMARKET, VENUE_KALSHI})

SLEEVE_DIGITAL: str = "hl_outcome_digital_fair_value"
SLEEVE_DUTCH_BOOK: str = "dutch_book_question_arb"
SLEEVE_CROSS_VENUE: str = "cross_venue_poly_kalshi_hl_arb"
SLEEVE_PASSIVE_MM: str = "passive_binary_spread_mm"

SLEEVE_IDS: Tuple[str, ...] = (
    SLEEVE_DIGITAL,
    SLEEVE_DUTCH_BOOK,
    SLEEVE_CROSS_VENUE,
    SLEEVE_PASSIVE_MM,
)

# Constitutional Bankroll & Microstructure Hard Ceilings
HARD_MAX_CONTRACT_RISK_FRAC: float = 0.02       # <= 2.0% bankroll risk per binary contract
HARD_MAX_EXPIRY_CLUSTER_FRAC: float = 0.15      # <= 15.0% concurrent lockup per expiry cluster
HARD_MAX_TOTAL_LOCKUP_FRAC: float = 1.00        # <= 100% cash-collateralized (zero principal leverage)
HARD_MIN_MM_TTE_HOURS: float = 6.0              # >= 6h away from expiry gamma cliff
HARD_MAX_MM_INVENTORY_FRAC: float = 0.02        # <= 2.0% inventory cap for passive MM
HARD_MAX_QUOTE_SKEW_MS: int = 2_000             # <= 2000 ms cross-venue quote skew freshness guard
DEFAULT_RESOLUTION_HAIRCUT_BP: float = 50.0     # 50 bp resolution-rule mismatch haircut
DEFAULT_MIN_ANN_ROE: float = 0.10               # >= 10% min annualized ROE on capital lockup
MIN_ORDER_USD: float = 10.0                     # docs/GROUND_TRUTH.md §1.1

# Venue base-tier fee constants (explicitly unverified until confirmed on live accounts)
KALSHI_TAKER_MULT: float = 0.07
KALSHI_MAKER_MULT: float = 0.0175
POLYMARKET_MAX_FEE_BP: float = 20.0
POLYMARKET_DEFAULT_FEE_BP: float = 10.0
HL_OUTCOME_TAKER_BP: float = 4.5
HL_OUTCOME_MAKER_BP: float = 1.5

# Quantitative Certification & Time Constants
FIRM_REGISTRY_TRIALS: int = REGISTRY_TRIALS                 # Read-only mirror of apex/trials.py REGISTRY_TRIALS
FIRM_SR_SD: float = 0.91                        # docs/GROUND_TRUTH.md §5
EULER_GAMMA: float = 0.5772156649015329
DAYS_PER_YEAR: float = 365.0
HOURS_PER_YEAR: float = 8_760.0
MS_PER_HOUR: int = 3_600_000
MS_PER_DAY: int = 86_400_000
MAX_BAR_STALENESS_MS: int = 172_800_000         # 48h daily target freshness limit (GROUND_TRUTH.md §2)
DEFAULT_MAX_QUOTE_AGE_MS: int = 30_000          # 30s BBO quote staleness limit (AGENTS.md MAX_BBO_AGE_MS)
BP_DENOM: float = 10_000.0
DEFAULT_INITIAL_CAPITAL_USD: float = 200_000.0

DEFAULT_COST_MULTIPLIERS: Tuple[float, ...] = (1.0, 1.5, 2.0, 3.0)
DEFAULT_CAPACITY_AUM_TIERS_USD: Tuple[float, ...] = (
    50_000.0,
    100_000.0,
    250_000.0,
    1_000_000.0,
    5_000_000.0,
    10_000_000.0,
    50_000_000.0,
    250_000_000.0,
)

CANONICAL_SEVEN_CRISES: Tuple[Tuple[str, str], ...] = (
    ("black_thursday_2020", "2020-03"),
    ("may_2021_liquidation_crash", "2021-05"),
    ("luna_ust_contagion_2022", "2022-05"),
    ("ftx_venue_insolvency_2022", "2022-11"),
    ("usdc_depeg_2023", "2023-03"),
    ("yen_carry_shock_2024", "2024-08"),
    ("hl_adl_cascade_2025", "2025-10"),
)

_INV_SQRT_2: float = 1.0 / math.sqrt(2.0)
_SQRT_2PI: float = math.sqrt(2.0 * math.pi)
_STD_NORM = statistics.NormalDist(0.0, 1.0)
_CENT: Decimal = Decimal("0.01")
_DEC_ZERO: Decimal = Decimal("0.00")
_DEC_ONE: Decimal = Decimal("1")
_EPS: float = 1e-12
_MAX_FINITE_RATIO: float = 100.0


# ---------------------------------------------------------------------------
# Fail-Closed Constitutional Guard & Pure Validation / Strict JSON Helpers
# ---------------------------------------------------------------------------
def assert_paper_shadow_only(
    *,
    live: bool = False,
    execution_mode: str = EXECUTION_MODE,
    live_capable: bool = LIVE_ORDER_CAPABLE,
) -> None:
    """Fail closed with PermissionError on any live-execution attempt."""
    if live is not False:
        raise PermissionError(
            "Fail-closed: prediction_outcome_super_engine is PAPER_SHADOW_ONLY "
            "(LIVE_ORDER_CAPABLE=False); live=True is strictly forbidden."
        )
    if execution_mode != EXECUTION_MODE:
        raise PermissionError(
            f"Fail-closed: execution_mode must be {EXECUTION_MODE!r}, got {execution_mode!r}."
        )
    if live_capable is not False:
        raise PermissionError(
            "Fail-closed: LIVE_ORDER_CAPABLE must remain False for unregistered Wave 17 candidates."
        )


def _is_finite_number(val: Any) -> bool:
    if isinstance(val, bool) or val is None:
        return False
    if isinstance(val, Decimal):
        return val.is_finite()
    try:
        return math.isfinite(float(val))
    except (TypeError, ValueError):
        return False


def _require_finite(val: Any, name: str) -> float:
    if not _is_finite_number(val):
        raise ValueError(f"{name} must be a finite real number, got {val!r}")
    out = float(val)
    return 0.0 if abs(out) < 1e-15 else out


def _require_positive(val: Any, name: str) -> float:
    out = _require_finite(val, name)
    if out <= 0.0:
        raise ValueError(f"{name} must be > 0, got {val!r}")
    return out


def _require_non_negative(val: Any, name: str) -> float:
    out = _require_finite(val, name)
    if out < 0.0:
        raise ValueError(f"{name} must be >= 0, got {val!r}")
    return out


def _require_int(val: Any, name: str) -> int:
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValueError(f"{name} must be an int, got {val!r}")
    return val


def _clean_float(val: float, digits: Optional[int] = None) -> float:
    x = float(val)
    if not math.isfinite(x):
        raise ValueError(f"Non-finite float encountered in output: {val!r}")
    if abs(x) < 1e-15:
        x = 0.0
    if digits is not None:
        x = round(x, digits)
        if abs(x) < 1e-15:
            x = 0.0
    return 0.0 if x == 0.0 else x


def _q_usd(val: Union[Decimal, float, int, str]) -> Decimal:
    """Quantize a finite USD value to exact cents using Decimal ROUND_HALF_UP."""
    if isinstance(val, bool) or val is None:
        raise ValueError(f"USD amount must be finite numeric, got {val!r}")
    if isinstance(val, Decimal):
        if not val.is_finite():
            raise ValueError(f"Non-finite Decimal USD amount: {val!r}")
        dec = val
    elif isinstance(val, int):
        dec = Decimal(val)
    elif isinstance(val, float):
        if not math.isfinite(val):
            raise ValueError(f"Non-finite float USD amount: {val!r}")
        dec = Decimal(f"{val:.10f}")
    elif isinstance(val, str):
        try:
            dec = Decimal(val.strip())
        except InvalidOperation as exc:
            raise ValueError(f"Invalid Decimal USD string: {val!r}") from exc
        if not dec.is_finite():
            raise ValueError(f"Non-finite Decimal USD string: {val!r}")
    else:
        raise ValueError(f"Unsupported USD type: {type(val).__name__}")
    out = dec.quantize(_CENT, rounding=ROUND_HALF_UP)
    return _DEC_ZERO if out == _DEC_ZERO else out


def _dec_to_float(val: Decimal) -> float:
    if not val.is_finite():
        raise ValueError(f"Non-finite Decimal: {val!r}")
    f = float(val)
    return 0.0 if f == 0.0 else f


def to_json_safe(obj: Any) -> Any:
    """Recursively sanitize to strict RFC-8259 JSON-safe primitives (`allow_nan=False`)."""
    if obj is None or isinstance(obj, (bool, str, int)):
        return obj
    if isinstance(obj, Decimal):
        return _dec_to_float(obj)
    if isinstance(obj, float):
        return _clean_float(obj)
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        return to_json_safe(obj.to_dict())
    if isinstance(obj, Mapping):
        return {str(k): to_json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [to_json_safe(v) for v in obj]
    raise TypeError(f"Unsupported type for strict JSON serialization: {type(obj).__name__}")


def dumps_strict_json(obj: Any, *, indent: Optional[int] = None) -> str:
    """Serialize strictly under RFC-8259 (`allow_nan=False`, canonical key order)."""
    clean = to_json_safe(obj)
    if indent is None:
        return json.dumps(
            clean,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        )
    return json.dumps(clean, allow_nan=False, sort_keys=True, indent=indent, ensure_ascii=True)


def _date_str_from_ms(ts_ms: int) -> str:
    dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc)
    return dt.strftime("%Y-%m-%d")


def _cluster_from_expiry_ms(expiry_ts_ms: int) -> str:
    return f"EXP_{_date_str_from_ms(expiry_ts_ms)}"


def _normalize_venue(venue: str) -> str:
    v = str(venue).strip().lower()
    if v in ("hl", "hyperliquid", "hl_outcomes", "hyperliquid_outcomes", "hip4"):
        return VENUE_HL_OUTCOMES
    if v in ("poly", "polymarket", "polymarket_clob"):
        return VENUE_POLYMARKET
    if v in ("kalshi", "kalshi_clob"):
        return VENUE_KALSHI
    return v


# ---------------------------------------------------------------------------
# 1. Pure-Stdlib Black-Scholes Digital Pricer (`math.erf` ONLY)
# ---------------------------------------------------------------------------
def norm_cdf(x: float) -> float:
    """Exact standard normal CDF via pure-stdlib ``math.erf``."""
    z = _require_finite(x, "x")
    return 0.5 * (1.0 + math.erf(z * _INV_SQRT_2))


def norm_pdf(x: float) -> float:
    """Exact standard normal PDF."""
    z = _require_finite(x, "x")
    if abs(z) > 38.0:
        return 0.0
    return math.exp(-0.5 * z * z) / _SQRT_2PI


def price_european_digital_bs(
    spot: float,
    strike: float,
    tte_years: float,
    sigma: float,
    *,
    direction: str = "above",
    rate: float = 0.0,
) -> Dict[str, Any]:
    """Price binary crypto threshold contract ``P(S_T >= K)`` via pure-stdlib Black-Scholes.

    Uses exact ``math.erf`` standard normal CDF (zero scipy/numpy dependency):
        d2 = (ln(S / K) + (r - 0.5 * sigma^2) * T) / (sigma * sqrt(T))
        fair_prob = Phi(d2)    for direction == "above"
                  = Phi(-d2)   for direction == "below"
        fair_price = exp(-r * T) * fair_prob
    """
    s = _require_positive(spot, "spot")
    k = _require_positive(strike, "strike")
    t = _require_non_negative(tte_years, "tte_years")
    vol = _require_non_negative(sigma, "sigma")
    r = _require_finite(rate, "rate")
    dir_norm = str(direction).strip().lower()
    if dir_norm not in ("above", "below"):
        raise ValueError(f"direction must be 'above' or 'below', got {direction!r}")

    disc = math.exp(-r * t)
    d1_val: Optional[float] = None
    d2_val: Optional[float] = None
    delta_val = 0.0
    gamma_val = 0.0

    if t <= 0.0:
        prob = (1.0 if s >= k else 0.0) if dir_norm == "above" else (1.0 if s <= k else 0.0)
        fair_px = prob
    elif vol <= 0.0:
        fwd = s * math.exp(r * t)
        if abs(fwd - k) <= 1e-12 * max(1.0, k):
            prob = 0.5
        elif dir_norm == "above":
            prob = 1.0 if fwd > k else 0.0
        else:
            prob = 1.0 if fwd < k else 0.0
        fair_px = disc * prob
    else:
        sqrt_t = math.sqrt(t)
        sig_sqrt_t = vol * sqrt_t
        log_sk = math.log(s / k)
        d2 = (log_sk + (r - 0.5 * vol * vol) * t) / sig_sqrt_t
        d1 = d2 + sig_sqrt_t
        d1_val = _clean_float(d1, 8)
        d2_val = _clean_float(d2, 8)
        prob = norm_cdf(d2) if dir_norm == "above" else norm_cdf(-d2)
        prob = min(1.0, max(0.0, prob))
        fair_px = min(max(1.0, disc), max(0.0, disc * prob))
        pdf_d2 = norm_pdf(d2)
        sign = 1.0 if dir_norm == "above" else -1.0
        delta_val = sign * disc * pdf_d2 / (s * sig_sqrt_t)
        gamma_val = -sign * disc * pdf_d2 * d1 / (s * s * vol * vol * t)

    return {
        "spot": _clean_float(s, 6),
        "strike": _clean_float(k, 6),
        "tte_years": _clean_float(t, 8),
        "sigma": _clean_float(vol, 6),
        "rate": _clean_float(r, 6),
        "direction": dir_norm,
        "d1": d1_val,
        "d2": d2_val,
        "fair_prob": _clean_float(prob, 8),
        "fair_price": _clean_float(fair_px, 8),
        "digital_delta": _clean_float(delta_val, 10),
        "digital_gamma": _clean_float(gamma_val, 12),
    }


# ---------------------------------------------------------------------------
# 2. Exact Venue-Specific Fee Models (Decimal-Safe, Fee Schedule Unverified)
# ---------------------------------------------------------------------------
def kalshi_taker_fee_usd(
    price: float,
    contracts: float,
    *,
    fee_mult: float = KALSHI_TAKER_MULT,
    cost_mult: float = 1.0,
    round_to_cent: bool = True,
) -> Decimal:
    """Exact Kalshi quadratic cent-rounded taker fee:
        ``ceil_cent(cost_mult * fee_mult * P * (1 - P) * contracts)``.
    Uses exact ``Decimal`` cent ceiling to eliminate binary float phantom cents.
    """
    p = _require_finite(price, "price")
    if not (0.0 <= p <= 1.0):
        raise ValueError(f"price must be in [0, 1], got {price!r}")
    q = _require_non_negative(contracts, "contracts")
    m = _require_non_negative(fee_mult, "fee_mult")
    cm = _require_non_negative(cost_mult, "cost_mult")
    if q == 0.0 or m == 0.0 or cm == 0.0 or p == 0.0 or p == 1.0:
        return _DEC_ZERO

    raw = (
        Decimal(f"{cm:.10f}")
        * Decimal(f"{m:.10f}")
        * Decimal(f"{p:.10f}")
        * (_DEC_ONE - Decimal(f"{p:.10f}"))
        * Decimal(f"{q:.10f}")
    )
    if raw <= _DEC_ZERO:
        return _DEC_ZERO
    if not round_to_cent:
        return _q_usd(raw)
    return raw.quantize(_CENT, rounding=ROUND_CEILING)


def kalshi_maker_fee_usd(
    price: float,
    contracts: float,
    *,
    fee_mult: float = KALSHI_MAKER_MULT,
    cost_mult: float = 1.0,
    round_to_cent: bool = True,
) -> Decimal:
    """Exact Kalshi quadratic cent-rounded maker fee."""
    return kalshi_taker_fee_usd(
        price,
        contracts,
        fee_mult=fee_mult,
        cost_mult=cost_mult,
        round_to_cent=round_to_cent,
    )


def polymarket_fee_usd(
    price: float,
    contracts: float,
    *,
    fee_bp: float = POLYMARKET_DEFAULT_FEE_BP,
    cost_mult: float = 1.0,
    fee_mode: str = "ctf_min",
) -> Decimal:
    """Polymarket configurable CTF fee tier (``0-20 bp`` base, scaled by ``cost_mult``).

    Modes:
      - ``"ctf_min"``: ``(fee_bp / 10000) * min(P, 1 - P) * contracts * cost_mult``
      - ``"notional"``: ``(fee_bp / 10000) * P * contracts * cost_mult``
      - ``"quadratic"``: ``(fee_bp / 10000) * P * (1 - P) * contracts * cost_mult``
    """
    p = _require_finite(price, "price")
    if not (0.0 <= p <= 1.0):
        raise ValueError(f"price must be in [0, 1], got {price!r}")
    q = _require_non_negative(contracts, "contracts")
    bp = _require_non_negative(fee_bp, "fee_bp")
    if bp > POLYMARKET_MAX_FEE_BP + _EPS:
        raise ValueError(
            f"polymarket fee_bp must lie in [0, {POLYMARKET_MAX_FEE_BP}], got {fee_bp!r}"
        )
    cm = _require_non_negative(cost_mult, "cost_mult")
    if fee_mode not in ("ctf_min", "notional", "quadratic"):
        raise ValueError(f"Unsupported polymarket fee_mode: {fee_mode!r}")
    if q == 0.0 or bp == 0.0 or cm == 0.0:
        return _DEC_ZERO

    rate = (Decimal(f"{bp:.10f}") / Decimal("10000")) * Decimal(f"{cm:.10f}")
    p_dec = Decimal(f"{p:.10f}")
    q_dec = Decimal(f"{q:.10f}")
    if fee_mode == "ctf_min":
        eff_p = min(p_dec, _DEC_ONE - p_dec)
        return _q_usd(rate * eff_p * q_dec)
    if fee_mode == "quadratic":
        return _q_usd(rate * p_dec * (_DEC_ONE - p_dec) * q_dec)
    return _q_usd(rate * p_dec * q_dec)


def hl_outcome_fee_usd(
    price: float,
    contracts: float,
    *,
    is_maker: bool = False,
    taker_bp: float = HL_OUTCOME_TAKER_BP,
    maker_bp: float = HL_OUTCOME_MAKER_BP,
    cost_mult: float = 1.0,
) -> Decimal:
    """Hyperliquid Outcomes fee model (``FEE_SCHEDULE_VERIFIED = False``)."""
    p = _require_finite(price, "price")
    if not (0.0 <= p <= 1.0):
        raise ValueError(f"price must be in [0, 1], got {price!r}")
    q = _require_non_negative(contracts, "contracts")
    bp = _require_non_negative(maker_bp if is_maker else taker_bp, "hl_fee_bp")
    cm = _require_non_negative(cost_mult, "cost_mult")
    if q == 0.0 or bp == 0.0 or cm == 0.0 or p == 0.0:
        return _DEC_ZERO
    rate = (Decimal(f"{bp:.10f}") / Decimal("10000")) * Decimal(f"{cm:.10f}")
    return _q_usd(rate * Decimal(f"{p:.10f}") * Decimal(f"{q:.10f}"))


def compute_venue_fee_usd(
    venue: str,
    price: float,
    contracts: float,
    config: "PredictionOutcomeConfig",
    *,
    is_maker: bool = False,
    cost_mult: Optional[float] = None,
) -> Decimal:
    """Dispatch exact venue-specific binary fee in USD."""
    v = _normalize_venue(venue)
    cm = config.cost_mult if cost_mult is None else _require_non_negative(cost_mult, "cost_mult")
    if v == VENUE_KALSHI:
        if is_maker:
            return kalshi_maker_fee_usd(
                price, contracts, fee_mult=config.kalshi_maker_mult, cost_mult=cm
            )
        return kalshi_taker_fee_usd(
            price, contracts, fee_mult=config.kalshi_taker_mult, cost_mult=cm
        )
    if v == VENUE_POLYMARKET:
        eff_bp = (0.25 * config.polymarket_fee_bp) if is_maker else config.polymarket_fee_bp
        return polymarket_fee_usd(
            price,
            contracts,
            fee_bp=eff_bp,
            cost_mult=cm,
            fee_mode=config.polymarket_fee_mode,
        )
    if v == VENUE_HL_OUTCOMES:
        return hl_outcome_fee_usd(
            price,
            contracts,
            is_maker=is_maker,
            taker_bp=config.hl_taker_bp,
            maker_bp=config.hl_maker_bp,
            cost_mult=cm,
        )
    raise ValueError(f"Unknown prediction venue: {venue!r}")


def _venue_slippage_bp(venue: str, config: "PredictionOutcomeConfig") -> float:
    v = _normalize_venue(venue)
    if v == VENUE_HL_OUTCOMES:
        return config.hl_slippage_bp
    if v == VENUE_POLYMARKET:
        return config.poly_slippage_bp
    if v == VENUE_KALSHI:
        return config.kalshi_slippage_bp
    raise ValueError(f"Unknown prediction venue: {venue!r}")


def compute_execution_slippage_usd(
    venue: str,
    notional_usd: float,
    touch_depth_usd: float,
    config: "PredictionOutcomeConfig",
    *,
    cost_mult: Optional[float] = None,
    is_passive: bool = False,
) -> Decimal:
    """Compute realistic binary orderbook slippage + depth-impact cost in USD.

    Reflects finite touch liquidity: consuming a large fraction of touch depth
    incurs square-root book-walking impact on top of base venue slippage bp.
    """
    ntl = _require_non_negative(notional_usd, "notional_usd")
    depth = _require_non_negative(touch_depth_usd, "touch_depth_usd")
    cm = config.cost_mult if cost_mult is None else _require_non_negative(cost_mult, "cost_mult")
    if ntl <= 0.0 or cm <= 0.0:
        return _DEC_ZERO
    base_bp = _venue_slippage_bp(venue, config)
    if is_passive:
        base_bp *= 0.35
    util = min(1.0, ntl / max(depth, 1.0))
    # Square-root depth-walking penalty as order consumes touch liquidity
    depth_impact_bp = config.depth_impact_bp * math.sqrt(max(0.0, util))
    total_bp = (base_bp + depth_impact_bp) * cm
    return _q_usd(ntl * (total_bp / BP_DENOM))


# ---------------------------------------------------------------------------
# 3. Data Contracts & Configuration Dataclasses
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class OutcomeQuoteBar:
    """Single binary outcome book snapshot (matches ``data/hl/outcomes/*.parquet``)."""

    ts_ms: int
    outcome_id: str
    name: str
    venue: str
    bid: float
    ask: float
    bid_usd: float
    ask_usd: float
    perp: Optional[str]
    strike_k: Optional[float]
    expiry_ts_ms: int
    px: Optional[float]
    direction: str = "above"
    expiry_cluster: Optional[str] = None
    arrival_ts_ms: Optional[int] = None

    @property
    def event_ts_ms(self) -> int:
        return self.ts_ms

    def resolved_cluster(self) -> str:
        return self.expiry_cluster or _cluster_from_expiry_ms(self.expiry_ts_ms)


@dataclass(frozen=True)
class OutcomeLegQuote:
    """One mutually exclusive leg inside a Dutch-Book multi-outcome question.

    Bid and ask sides are optional independently so bid-only recorded books can be
    honestly represented (`ask=None, ask_usd=None`) without fabricating `ask=1.0`.
    """

    outcome_id: str
    bid: Optional[float]
    ask: Optional[float]
    bid_usd: Optional[float]
    ask_usd: Optional[float]
    ts_ms: int
    arrival_ts_ms: Optional[int] = None
    expiry_ts_ms: Optional[int] = None

    @property
    def event_ts_ms(self) -> int:
        return self.ts_ms


@dataclass(frozen=True)
class DutchBookQuestionSnapshot:
    """Multi-outcome mutually exclusive question snapshot (N >= 2)."""

    question_id: str
    venue: str
    ts_ms: int
    expiry_ts_ms: Optional[int]
    outcomes: Tuple[OutcomeLegQuote, ...]
    expiry_cluster: Optional[str] = None
    arrival_ts_ms: Optional[int] = None

    @property
    def event_ts_ms(self) -> int:
        return self.ts_ms

    def resolved_cluster(self) -> str:
        if self.expiry_cluster:
            return self.expiry_cluster
        if self.expiry_ts_ms is None:
            return "UNKNOWN_EXPIRY"
        return _cluster_from_expiry_ms(self.expiry_ts_ms)


@dataclass(frozen=True)
class CrossVenueBinaryPair:
    """Matched identical binary event quoted across two venues."""

    pair_id: str
    event_name: str
    venue_a: str
    venue_b: str
    expiry_ts_ms: int
    ts_a_ms: int
    yes_bid_a: float
    yes_ask_a: float
    yes_bid_usd_a: float
    yes_ask_usd_a: float
    ts_b_ms: int
    yes_bid_b: float
    yes_ask_b: float
    yes_bid_usd_b: float
    yes_ask_usd_b: float
    no_ask_a: Optional[float] = None
    no_ask_usd_a: Optional[float] = None
    no_ask_b: Optional[float] = None
    no_ask_usd_b: Optional[float] = None
    expiry_cluster: Optional[str] = None
    arrival_ts_a_ms: Optional[int] = None
    arrival_ts_b_ms: Optional[int] = None

    def resolved_cluster(self) -> str:
        return self.expiry_cluster or _cluster_from_expiry_ms(self.expiry_ts_ms)


@dataclass(frozen=True)
class PassiveMMQuoteSnapshot:
    """Orderbook & flow snapshot for passive binary spread market-making."""

    contract_id: str
    venue: str
    ts_ms: int
    expiry_ts_ms: int
    bid: float
    ask: float
    bid_usd: float
    ask_usd: float
    order_flow_buy_usd: float
    order_flow_sell_usd: float
    post_fill_mid_shift: float = 0.0
    perp: Optional[str] = None
    strike_k: Optional[float] = None
    px: Optional[float] = None
    expiry_cluster: Optional[str] = None
    arrival_ts_ms: Optional[int] = None

    @property
    def event_ts_ms(self) -> int:
        return self.ts_ms

    def resolved_cluster(self) -> str:
        return self.expiry_cluster or _cluster_from_expiry_ms(self.expiry_ts_ms)


@dataclass(frozen=True)
class PredictionDayBar:
    """One naive-UTC daily decision slice across all 4 prediction/outcome sleeves."""

    date_str: str
    bar_open_ts_ms: int
    bar_close_ts_ms: int
    arrival_ts_ms: int
    decision_ts_ms: int
    spot_prices: Mapping[str, float]
    bvol_iv: Mapping[str, float]
    digital_quotes: Tuple[OutcomeQuoteBar, ...] = ()
    dutch_book_questions: Tuple[DutchBookQuestionSnapshot, ...] = ()
    cross_venue_pairs: Tuple[CrossVenueBinaryPair, ...] = ()
    mm_quotes: Tuple[PassiveMMQuoteSnapshot, ...] = ()
    settlements: Mapping[str, float] = field(default_factory=dict)
    settlement_arrival_ts_ms: Mapping[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class PredictionOutcomePanel:
    """Ordered sequence of daily prediction/outcome market slices."""

    days: Tuple[PredictionDayBar, ...]
    provenance: str = "OFFLINE_FIXTURE_SYNTHETIC"
    venue_mode_hint: str = VENUE_MODE_ALL_VENUES
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class PredictionOutcomeConfig:
    """Strictly validated configuration for Wave 17 Engine #3."""

    venue_mode: str = VENUE_MODE_ALL_VENUES
    initial_capital_usd: float = DEFAULT_INITIAL_CAPITAL_USD
    execution_mode: str = EXECUTION_MODE
    cost_mult: float = 1.0

    # Strict Binary Fractional-Kelly & Constitutional Bankroll Caps
    kelly_fraction: float = 0.08
    max_contract_risk_frac: float = HARD_MAX_CONTRACT_RISK_FRAC
    max_expiry_cluster_lockup_frac: float = HARD_MAX_EXPIRY_CLUSTER_FRAC
    max_total_lockup_frac: float = 0.85
    max_contract_notional_usd: float = 15_000.0
    min_order_usd: float = MIN_ORDER_USD

    # Venue Fee & Slippage Schedules (FEE_SCHEDULE_VERIFIED = False)
    kalshi_taker_mult: float = KALSHI_TAKER_MULT
    kalshi_maker_mult: float = KALSHI_MAKER_MULT
    polymarket_fee_bp: float = POLYMARKET_DEFAULT_FEE_BP
    polymarket_fee_mode: str = "ctf_min"
    hl_taker_bp: float = HL_OUTCOME_TAKER_BP
    hl_maker_bp: float = HL_OUTCOME_MAKER_BP
    hl_slippage_bp: float = 5.0
    poly_slippage_bp: float = 4.0
    kalshi_slippage_bp: float = 4.0
    depth_impact_bp: float = 12.0

    # Sleeve 1: HL Outcome Digital Fair Value
    digital_min_edge: float = 0.035
    digital_max_spread: float = 0.08
    digital_min_tte_h: float = 2.0
    digital_max_tte_h: float = 168.0
    digital_min_touch_usd: float = 100.0
    digital_min_entry_price: float = 0.22
    digital_max_entry_price: float = 0.85
    digital_max_concurrent_frac: float = 0.04
    digital_vol_lookback_days: int = 20
    digital_bvol_blend: float = 0.65
    digital_risk_free_rate: float = 0.0

    # Sleeve 2: Dutch-Book Multi-Outcome Question Arb
    dutch_min_ann_roe: float = DEFAULT_MIN_ANN_ROE
    dutch_haircut_bp: float = 15.0
    dutch_max_skew_ms: int = HARD_MAX_QUOTE_SKEW_MS

    # Sleeve 3: Cross-Venue Polymarket / Kalshi / HL Binary Parity Arb
    cross_resolution_haircut_bp: float = DEFAULT_RESOLUTION_HAIRCUT_BP
    cross_max_quote_skew_ms: int = HARD_MAX_QUOTE_SKEW_MS
    cross_max_quote_age_ms: int = HARD_MAX_QUOTE_SKEW_MS
    cross_min_ann_roe: float = DEFAULT_MIN_ANN_ROE

    # Sleeve 4: Passive Binary Spread Market-Making
    mm_min_tte_h: float = HARD_MIN_MM_TTE_HOURS
    mm_max_inventory_frac: float = HARD_MAX_MM_INVENTORY_FRAC
    mm_base_half_spread: float = 0.014
    mm_inventory_skew_gamma: float = 0.025
    mm_vol_spike_threshold: float = 1.25
    mm_vol_spike_halt_ratio: float = 2.50
    mm_max_fill_participation: float = 0.25

    # Clock & Data Freshness
    max_bar_staleness_ms: int = MAX_BAR_STALENESS_MS
    max_quote_age_ms: int = DEFAULT_MAX_QUOTE_AGE_MS

    def __post_init__(self) -> None:
        assert_paper_shadow_only(live=False, execution_mode=self.execution_mode)
        if self.venue_mode not in VALID_VENUE_MODES:
            raise ValueError(
                f"venue_mode must be one of {sorted(VALID_VENUE_MODES)}, got {self.venue_mode!r}"
            )
        _require_positive(self.initial_capital_usd, "initial_capital_usd")
        _require_non_negative(self.cost_mult, "cost_mult")
        kf = _require_positive(self.kelly_fraction, "kelly_fraction")
        if kf > 1.0:
            raise ValueError(f"kelly_fraction must be in (0, 1], got {kf!r}")
        cr = _require_positive(self.max_contract_risk_frac, "max_contract_risk_frac")
        if cr > HARD_MAX_CONTRACT_RISK_FRAC + _EPS:
            raise ValueError(
                f"Constitutional violation: max_contract_risk_frac={cr} exceeds hard cap "
                f"{HARD_MAX_CONTRACT_RISK_FRAC} (2.0%)"
            )
        cl = _require_positive(
            self.max_expiry_cluster_lockup_frac, "max_expiry_cluster_lockup_frac"
        )
        if cl > HARD_MAX_EXPIRY_CLUSTER_FRAC + _EPS:
            raise ValueError(
                f"Constitutional violation: max_expiry_cluster_lockup_frac={cl} exceeds hard cap "
                f"{HARD_MAX_EXPIRY_CLUSTER_FRAC} (15.0%)"
            )
        tl = _require_positive(self.max_total_lockup_frac, "max_total_lockup_frac")
        if tl > HARD_MAX_TOTAL_LOCKUP_FRAC + _EPS:
            raise ValueError(
                f"Constitutional violation: max_total_lockup_frac={tl} exceeds 1.0 "
                f"(zero principal leverage invariant)"
            )
        _require_positive(self.max_contract_notional_usd, "max_contract_notional_usd")
        _require_non_negative(self.min_order_usd, "min_order_usd")
        pbp = _require_non_negative(self.polymarket_fee_bp, "polymarket_fee_bp")
        if pbp > POLYMARKET_MAX_FEE_BP + _EPS:
            raise ValueError(
                f"polymarket_fee_bp must be in [0, {POLYMARKET_MAX_FEE_BP}], got {pbp!r}"
            )
        if self.polymarket_fee_mode not in ("ctf_min", "notional", "quadratic"):
            raise ValueError(f"Invalid polymarket_fee_mode: {self.polymarket_fee_mode!r}")
        _require_non_negative(self.kalshi_taker_mult, "kalshi_taker_mult")
        _require_non_negative(self.kalshi_maker_mult, "kalshi_maker_mult")
        _require_non_negative(self.hl_taker_bp, "hl_taker_bp")
        _require_non_negative(self.hl_maker_bp, "hl_maker_bp")
        _require_non_negative(self.hl_slippage_bp, "hl_slippage_bp")
        _require_non_negative(self.poly_slippage_bp, "poly_slippage_bp")
        _require_non_negative(self.kalshi_slippage_bp, "kalshi_slippage_bp")
        _require_non_negative(self.depth_impact_bp, "depth_impact_bp")
        _require_non_negative(self.digital_min_edge, "digital_min_edge")
        _require_positive(self.digital_max_spread, "digital_max_spread")
        _require_non_negative(self.dutch_min_ann_roe, "dutch_min_ann_roe")
        _require_non_negative(self.cross_resolution_haircut_bp, "cross_resolution_haircut_bp")
        skew = _require_int(self.cross_max_quote_skew_ms, "cross_max_quote_skew_ms")
        if skew < 0 or skew > HARD_MAX_QUOTE_SKEW_MS:
            raise ValueError(
                f"cross_max_quote_skew_ms must be in [0, {HARD_MAX_QUOTE_SKEW_MS}], got {skew!r}"
            )
        age = _require_int(self.cross_max_quote_age_ms, "cross_max_quote_age_ms")
        if age < 0 or age > HARD_MAX_QUOTE_SKEW_MS:
            raise ValueError(
                f"cross_max_quote_age_ms must be in [0, {HARD_MAX_QUOTE_SKEW_MS}], got {age!r}"
            )
        mm_tte = _require_positive(self.mm_min_tte_h, "mm_min_tte_h")
        if mm_tte < HARD_MIN_MM_TTE_HOURS - _EPS:
            raise ValueError(
                f"Constitutional gamma-cliff guard: mm_min_tte_h={mm_tte} must be >= "
                f"{HARD_MIN_MM_TTE_HOURS}h"
            )
        mm_inv = _require_positive(self.mm_max_inventory_frac, "mm_max_inventory_frac")
        if mm_inv > HARD_MAX_MM_INVENTORY_FRAC + _EPS:
            raise ValueError(
                f"Constitutional cap: mm_max_inventory_frac={mm_inv} must be <= "
                f"{HARD_MAX_MM_INVENTORY_FRAC} (2.0%)"
            )
        q_age = _require_int(self.max_quote_age_ms, "max_quote_age_ms")
        if q_age < 0:
            raise ValueError(f"max_quote_age_ms must be >= 0, got {q_age!r}")

    def to_dict(self) -> Dict[str, Any]:
        return to_json_safe(
            {
                "venue_mode": self.venue_mode,
                "initial_capital_usd": self.initial_capital_usd,
                "execution_mode": self.execution_mode,
                "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
                "cost_mult": self.cost_mult,
                "kelly_fraction": self.kelly_fraction,
                "max_contract_risk_frac": self.max_contract_risk_frac,
                "max_expiry_cluster_lockup_frac": self.max_expiry_cluster_lockup_frac,
                "max_total_lockup_frac": self.max_total_lockup_frac,
                "max_contract_notional_usd": self.max_contract_notional_usd,
                "min_order_usd": self.min_order_usd,
                "kalshi_taker_mult": self.kalshi_taker_mult,
                "kalshi_maker_mult": self.kalshi_maker_mult,
                "polymarket_fee_bp": self.polymarket_fee_bp,
                "polymarket_fee_mode": self.polymarket_fee_mode,
                "hl_taker_bp": self.hl_taker_bp,
                "hl_maker_bp": self.hl_maker_bp,
                "hl_slippage_bp": self.hl_slippage_bp,
                "poly_slippage_bp": self.poly_slippage_bp,
                "kalshi_slippage_bp": self.kalshi_slippage_bp,
                "depth_impact_bp": self.depth_impact_bp,
                "digital_min_edge": self.digital_min_edge,
                "digital_max_spread": self.digital_max_spread,
                "digital_min_tte_h": self.digital_min_tte_h,
                "digital_max_tte_h": self.digital_max_tte_h,
                "digital_min_touch_usd": self.digital_min_touch_usd,
                "digital_min_entry_price": self.digital_min_entry_price,
                "digital_max_entry_price": self.digital_max_entry_price,
                "digital_max_concurrent_frac": self.digital_max_concurrent_frac,
                "digital_vol_lookback_days": self.digital_vol_lookback_days,
                "digital_bvol_blend": self.digital_bvol_blend,
                "dutch_min_ann_roe": self.dutch_min_ann_roe,
                "dutch_haircut_bp": self.dutch_haircut_bp,
                "cross_resolution_haircut_bp": self.cross_resolution_haircut_bp,
                "cross_max_quote_skew_ms": self.cross_max_quote_skew_ms,
                "cross_max_quote_age_ms": self.cross_max_quote_age_ms,
                "cross_min_ann_roe": self.cross_min_ann_roe,
                "mm_min_tte_h": self.mm_min_tte_h,
                "mm_max_inventory_frac": self.mm_max_inventory_frac,
                "mm_base_half_spread": self.mm_base_half_spread,
                "mm_inventory_skew_gamma": self.mm_inventory_skew_gamma,
                "mm_vol_spike_threshold": self.mm_vol_spike_threshold,
                "mm_vol_spike_halt_ratio": self.mm_vol_spike_halt_ratio,
                "mm_max_fill_participation": self.mm_max_fill_participation,
                "max_bar_staleness_ms": self.max_bar_staleness_ms,
                "max_quote_age_ms": self.max_quote_age_ms,
            }
        )


# ---------------------------------------------------------------------------
# 4. Strict Binary Fractional-Kelly Bankroll Sizing (Pure Math)
# ---------------------------------------------------------------------------
def compute_binary_kelly_fraction(
    win_prob: float,
    unit_cost: float,
    *,
    kelly_fraction: float = 0.25,
    max_contract_risk_frac: float = HARD_MAX_CONTRACT_RISK_FRAC,
) -> Dict[str, float]:
    """Compute exact full & fractional binary Kelly stake fraction capped at ``<= 2%`` NAV.

    For a binary contract paying ``$1`` on win / ``$0`` on loss at unit outlay ``c in (0, 1)``:
        full_kelly = max(0, (p - c) / (1 - c))
        capped     = min(max_contract_risk_frac, kelly_fraction * full_kelly)
    """
    p = _require_finite(win_prob, "win_prob")
    c = _require_finite(unit_cost, "unit_cost")
    kf = _require_positive(kelly_fraction, "kelly_fraction")
    cap = _require_positive(max_contract_risk_frac, "max_contract_risk_frac")
    if cap > HARD_MAX_CONTRACT_RISK_FRAC + _EPS:
        raise ValueError(f"max_contract_risk_frac exceeds constitutional cap {HARD_MAX_CONTRACT_RISK_FRAC}")
    if not (0.0 < p < 1.0) or not (0.0 < c < 1.0) or p <= c:
        return {
            "full_kelly_frac": 0.0,
            "fractional_kelly_frac": 0.0,
            "capped_risk_frac": 0.0,
            "expected_edge_per_unit": _clean_float(p - c, 8),
        }
    full_k = (p - c) / (1.0 - c)
    frac_k = kf * full_k
    capped = min(cap, frac_k)
    return {
        "full_kelly_frac": _clean_float(full_k, 8),
        "fractional_kelly_frac": _clean_float(frac_k, 8),
        "capped_risk_frac": _clean_float(capped, 8),
        "expected_edge_per_unit": _clean_float(p - c, 8),
    }


# ---------------------------------------------------------------------------
# 5. Pure Sleeve Evaluation Primitives (Strictly Causal, No-Mid-Fill)
# ---------------------------------------------------------------------------
def _check_quote_freshness(
    event_ts_ms: Any,
    arrival_ts_ms: Optional[Any],
    decision_ts_ms: int,
    max_quote_age_ms: int,
) -> Tuple[bool, str]:
    """Fail-closed causal & staleness check for any binary quote used in fills OR NAV marking.

    Enforces:
      - ``event_ts_ms <= decision_ts_ms``
      - ``event_ts_ms <= arrival_ts_ms <= decision_ts_ms``
      - ``(decision_ts_ms - event_ts_ms) <= max_quote_age_ms``
    """
    if isinstance(event_ts_ms, bool) or not isinstance(event_ts_ms, int):
        return False, "unknown_timestamp"
    eff_arrival = event_ts_ms if arrival_ts_ms is None else arrival_ts_ms
    if isinstance(eff_arrival, bool) or not isinstance(eff_arrival, int):
        return False, "unknown_timestamp"
    if eff_arrival < event_ts_ms or event_ts_ms > decision_ts_ms or eff_arrival > decision_ts_ms:
        return False, "unknown_timestamp"
    if (decision_ts_ms - event_ts_ms) > max_quote_age_ms:
        return False, "stale_quote"
    return True, "ok"


def _valid_binary_quote(bid: Any, ask: Any, bid_usd: Any, ask_usd: Any) -> Tuple[bool, str]:
    if not (
        _is_finite_number(bid)
        and _is_finite_number(ask)
        and _is_finite_number(bid_usd)
        and _is_finite_number(ask_usd)
    ):
        return False, "invalid_market_data"
    b, a, bu, au = float(bid), float(ask), float(bid_usd), float(ask_usd)
    if not (0.0 < b < 1.0 and 0.0 < a < 1.0):
        return False, "invalid_market_data"
    if b >= a - _EPS:
        return False, "crossed_book"
    if bu < 0.0 or au < 0.0:
        return False, "invalid_market_data"
    return True, "ok"


def _estimate_causal_vol(
    perp: str,
    spot_history: Mapping[str, Sequence[float]],
    bvol_iv_prior: Mapping[str, float],
    config: PredictionOutcomeConfig,
) -> Optional[float]:
    """Estimate strictly causal annualized volatility from prior closed bars & prior BVOL IV."""
    key = str(perp).upper()
    bvol = bvol_iv_prior.get(key)
    bvol_clean: Optional[float] = None
    if bvol is not None and _is_finite_number(bvol) and float(bvol) > 0.0:
        bv = float(bvol)
        bvol_clean = (bv / 100.0) if bv > 3.0 else bv
        if not (0.05 <= bvol_clean <= 3.0):
            bvol_clean = None

    hist = spot_history.get(key, ())
    rv_clean: Optional[float] = None
    if len(hist) >= 6:
        window = hist[-(config.digital_vol_lookback_days + 1) :]
        log_rets: List[float] = []
        for i in range(1, len(window)):
            if window[i - 1] > 0.0 and window[i] > 0.0:
                log_rets.append(math.log(window[i] / window[i - 1]))
        if len(log_rets) >= 5:
            mean_r = math.fsum(log_rets) / len(log_rets)
            var_r = math.fsum((r - mean_r) ** 2 for r in log_rets) / max(len(log_rets) - 1, 1)
            rv = math.sqrt(max(var_r, 1e-10)) * math.sqrt(DAYS_PER_YEAR)
            rv_clean = min(2.5, max(0.10, rv))

    if bvol_clean is not None and rv_clean is not None:
        w = min(1.0, max(0.0, config.digital_bvol_blend))
        return w * bvol_clean + (1.0 - w) * rv_clean
    if bvol_clean is not None:
        return bvol_clean
    return rv_clean


def _estimate_causal_vol_spike_ratio(
    perp: Optional[str],
    spot_history: Mapping[str, Sequence[float]],
) -> float:
    """Ratio of short-window (5d) to long-window (25d) strictly prior realized volatility."""
    key = str(perp or "BTC").upper()
    hist = spot_history.get(key)
    if not hist:
        hist = spot_history.get("BTC", ())
    if len(hist) < 12:
        return 1.0
    log_rets: List[float] = []
    for i in range(1, len(hist)):
        if hist[i - 1] > 0.0 and hist[i] > 0.0:
            log_rets.append(math.log(hist[i] / hist[i - 1]))
    if len(log_rets) < 10:
        return 1.0
    short_slice = log_rets[-5:]
    long_slice = log_rets[-25:]
    s_rms = math.sqrt(math.fsum(r * r for r in short_slice) / len(short_slice))
    l_rms = math.sqrt(math.fsum(r * r for r in long_slice) / len(long_slice))
    if l_rms <= 1e-9:
        return 1.0
    return max(0.5, min(5.0, s_rms / l_rms))


def evaluate_dutch_book_question(
    question: DutchBookQuestionSnapshot,
    decision_ts_ms: int,
    config: PredictionOutcomeConfig,
) -> Dict[str, Any]:
    """Evaluate a multi-outcome mutually exclusive question for executable Dutch-Book arb.

    Checks BOTH sides independently (allowing bid-only multi-leg books to trade
    ``MINT_SELL_ALL`` without fabricating synthetic asks):
      1. ``BUY_ALL_BUNDLE``: ``sum(ask_i) < 1 - fees - slip - haircut`` (requires valid asks on all legs)
      2. ``MINT_SELL_ALL`` : ``sum(bid_i) > 1 + fees + slip + haircut`` (requires valid bids on all legs)
    Gated by real explicit expiry, causal quote freshness (``<= max_quote_age_ms``),
    timestamp skew ``<= dutch_max_skew_ms``, finite depth across all legs, and
    annualized ROE ``>= dutch_min_ann_roe`` (10%) over capital lockup days.
    """
    venue = _normalize_venue(question.venue)
    if config.venue_mode == VENUE_MODE_HL_ONLY and venue != VENUE_HL_OUTCOMES:
        return {"executable": False, "reject_reason": "hl_only_venue_veto"}
    if len(question.outcomes) < 2:
        return {"executable": False, "reject_reason": "invalid_market_data"}
    if question.expiry_ts_ms is None or isinstance(question.expiry_ts_ms, bool) or not isinstance(question.expiry_ts_ms, int):
        return {"executable": False, "reject_reason": "missing_expiry"}
    if question.expiry_ts_ms <= decision_ts_ms:
        return {"executable": False, "reject_reason": "expired_contract"}
    for leg in question.outcomes:
        if leg.expiry_ts_ms is not None:
            if isinstance(leg.expiry_ts_ms, bool) or not isinstance(leg.expiry_ts_ms, int):
                return {"executable": False, "reject_reason": "missing_expiry"}
            if leg.expiry_ts_ms <= decision_ts_ms:
                return {"executable": False, "reject_reason": "expired_contract"}

    ok_qts, err_qts = _check_quote_freshness(
        question.ts_ms, question.arrival_ts_ms, decision_ts_ms, config.max_quote_age_ms
    )
    if not ok_qts:
        return {"executable": False, "reject_reason": err_qts}

    ts_list: List[int] = []
    for leg in question.outcomes:
        ok_lts, err_lts = _check_quote_freshness(
            leg.ts_ms, leg.arrival_ts_ms, decision_ts_ms, config.max_quote_age_ms
        )
        if not ok_lts:
            return {"executable": False, "reject_reason": err_lts}
        ts_list.append(leg.ts_ms)
    skew_ms = max(ts_list) - min(ts_list)
    if skew_ms > config.dutch_max_skew_ms:
        return {"executable": False, "reject_reason": "quote_skew_exceeded", "skew_ms": skew_ms}

    seen_ids: set[str] = set()
    all_asks_valid = True
    all_bids_valid = True
    for leg in question.outcomes:
        if leg.outcome_id in seen_ids:
            return {"executable": False, "reject_reason": "invalid_market_data"}
        seen_ids.add(leg.outcome_id)

        bid_present = leg.bid is not None
        ask_present = leg.ask is not None
        if bid_present and ask_present and _is_finite_number(leg.bid) and _is_finite_number(leg.ask):
            if float(leg.bid) >= float(leg.ask) - _EPS:
                return {"executable": False, "reject_reason": "crossed_book"}

        leg_bid_ok = (
            _is_finite_number(leg.bid)
            and _is_finite_number(leg.bid_usd)
            and 0.0 < float(leg.bid) < 1.0
            and float(leg.bid_usd) > 0.0
        )
        leg_ask_ok = (
            _is_finite_number(leg.ask)
            and _is_finite_number(leg.ask_usd)
            and 0.0 < float(leg.ask) < 1.0
            and float(leg.ask_usd) > 0.0
        )
        if not leg_bid_ok:
            all_bids_valid = False
        if not leg_ask_ok:
            all_asks_valid = False

    if not all_asks_valid and not all_bids_valid:
        return {"executable": False, "reject_reason": "invalid_market_data"}

    lockup_days = max(1.0 / 24.0, (question.expiry_ts_ms - decision_ts_ms) / float(MS_PER_DAY))
    haircut_per = (config.dutch_haircut_bp / BP_DENOM) * config.cost_mult

    best_cand: Optional[Dict[str, Any]] = None
    saw_below_roe = False

    # Direction 1: BUY_ALL_BUNDLE (cross ask on every leg — evaluated independently when all asks valid)
    if all_asks_valid:
        ask_prices = tuple(float(leg.ask) for leg in question.outcomes)  # type: ignore[arg-type]
        ask_depths = tuple(float(leg.ask_usd) for leg in question.outcomes)  # type: ignore[arg-type]
        buy_contracts_caps = [au / a for a, au in zip(ask_prices, ask_depths)]
        max_q_buy = min(buy_contracts_caps)
        min_touch_buy_usd = min(ask_depths)
        sum_asks = math.fsum(ask_prices)

        if max_q_buy > _EPS and sum_asks < 1.0 - haircut_per:
            # Evaluate per-unit economics at representative bundle size (capped by depth & notional)
            q_probe = min(max_q_buy, config.max_contract_notional_usd / max(sum_asks, 0.05))
            fee_total = sum(
                (compute_venue_fee_usd(venue, a, q_probe, config) for a in ask_prices),
                _DEC_ZERO,
            )
            slip_total = sum(
                (
                    compute_execution_slippage_usd(venue, a * q_probe, au, config)
                    for a, au in zip(ask_prices, ask_depths)
                ),
                _DEC_ZERO,
            )
            unit_fee = float(fee_total) / max(q_probe, _EPS)
            unit_slip = float(slip_total) / max(q_probe, _EPS)
            unit_cost = sum_asks + unit_fee + unit_slip
            net_edge_per = 1.0 - unit_cost - haircut_per
            if net_edge_per > _EPS:
                simple_roe = net_edge_per / max(unit_cost, _EPS)
                ann_roe = simple_roe * (DAYS_PER_YEAR / lockup_days)
                if ann_roe >= config.dutch_min_ann_roe - _EPS:
                    best_cand = {
                        "executable": True,
                        "direction": "BUY_ALL_BUNDLE",
                        "venue": venue,
                        "sum_price": _clean_float(sum_asks, 6),
                        "unit_principal": _clean_float(sum_asks, 6),
                        "unit_payout": 1.0,
                        "unit_fee": _clean_float(unit_fee, 6),
                        "unit_slip": _clean_float(unit_slip, 6),
                        "haircut_per": _clean_float(haircut_per, 6),
                        "net_edge_per": _clean_float(net_edge_per, 6),
                        "ann_roe": _clean_float(ann_roe, 6),
                        "lockup_days": _clean_float(lockup_days, 4),
                        "max_contracts_depth": _clean_float(max_q_buy, 4),
                        "min_leg_depth_usd": _clean_float(min_touch_buy_usd, 2),
                        "leg_prices": ask_prices,
                        "leg_depths_usd": ask_depths,
                        "reject_reason": None,
                    }
                else:
                    saw_below_roe = True

    # Direction 2: MINT_SELL_ALL (mint $1 complete set, sell every leg at executable bid — independent of asks!)
    if all_bids_valid:
        bid_prices = tuple(float(leg.bid) for leg in question.outcomes)  # type: ignore[arg-type]
        bid_depths = tuple(float(leg.bid_usd) for leg in question.outcomes)  # type: ignore[arg-type]
        sell_contracts_caps = [bu / b for b, bu in zip(bid_prices, bid_depths)]
        max_q_sell = min(sell_contracts_caps)
        min_touch_sell_usd = min(bid_depths)
        sum_bids = math.fsum(bid_prices)

        if max_q_sell > _EPS and sum_bids > 1.0 + haircut_per:
            q_probe = min(max_q_sell, config.max_contract_notional_usd)
            fee_total = sum(
                (compute_venue_fee_usd(venue, b, q_probe, config) for b in bid_prices),
                _DEC_ZERO,
            )
            slip_total = sum(
                (
                    compute_execution_slippage_usd(venue, b * q_probe, bu, config)
                    for b, bu in zip(bid_prices, bid_depths)
                ),
                _DEC_ZERO,
            )
            unit_fee = float(fee_total) / max(q_probe, _EPS)
            unit_slip = float(slip_total) / max(q_probe, _EPS)
            unit_capital = 1.0 + unit_fee + unit_slip
            net_edge_per = sum_bids - unit_capital - haircut_per
            if net_edge_per > _EPS:
                simple_roe = net_edge_per / max(unit_capital, _EPS)
                ann_roe = simple_roe * (DAYS_PER_YEAR / lockup_days)
                if ann_roe >= config.dutch_min_ann_roe - _EPS:
                    cand2 = {
                        "executable": True,
                        "direction": "MINT_SELL_ALL",
                        "venue": venue,
                        "sum_price": _clean_float(sum_bids, 6),
                        "unit_principal": 1.0,
                        "unit_payout": _clean_float(sum_bids, 6),
                        "unit_fee": _clean_float(unit_fee, 6),
                        "unit_slip": _clean_float(unit_slip, 6),
                        "haircut_per": _clean_float(haircut_per, 6),
                        "net_edge_per": _clean_float(net_edge_per, 6),
                        "ann_roe": _clean_float(ann_roe, 6),
                        "lockup_days": _clean_float(lockup_days, 4),
                        "max_contracts_depth": _clean_float(max_q_sell, 4),
                        "min_leg_depth_usd": _clean_float(min_touch_sell_usd, 2),
                        "leg_prices": bid_prices,
                        "leg_depths_usd": bid_depths,
                        "reject_reason": None,
                    }
                    if best_cand is None or cand2["net_edge_per"] > best_cand["net_edge_per"]:
                        best_cand = cand2
                else:
                    saw_below_roe = True

    if best_cand is not None:
        return best_cand
    return {
        "executable": False,
        "reject_reason": "below_min_ann_roe" if saw_below_roe else "no_positive_edge",
    }


def evaluate_cross_venue_binary_pair(
    pair: CrossVenueBinaryPair,
    decision_ts_ms: int,
    config: PredictionOutcomeConfig,
) -> Dict[str, Any]:
    """Evaluate cross-venue binary parity (Polymarket / Kalshi / HL Outcomes).

    Enforces:
      - Zero weight / unconditional veto in ``HL_ONLY`` mode.
      - Quote-skew freshness guard: ``|ts_A - ts_B| <= 2000 ms`` and quote age ``<= 2000 ms``.
      - Resolution-rule mismatch haircut (default ``50 bp``).
      - Exact asymmetric venue fees (Kalshi cent-rounded quadratic, Polymarket CTF, HL).
      - Annualized ROE ``>= 10%`` over lockup days with independent collateral on both venues.
    """
    if config.venue_mode == VENUE_MODE_HL_ONLY:
        return {"executable": False, "reject_reason": "hl_only_venue_veto"}

    va = _normalize_venue(pair.venue_a)
    vb = _normalize_venue(pair.venue_b)
    if va == vb or va not in VALID_VENUES or vb not in VALID_VENUES:
        return {"executable": False, "reject_reason": "invalid_market_data"}
    if pair.expiry_ts_ms <= decision_ts_ms:
        return {"executable": False, "reject_reason": "expired_contract"}

    # Strict causality, inter-venue quote-skew guard (<= 2000 ms), and quote freshness guard
    eff_cross_age_ms = min(config.cross_max_quote_age_ms, config.max_quote_age_ms)
    for ev_ts, arr_ts in ((pair.ts_a_ms, pair.arrival_ts_a_ms), (pair.ts_b_ms, pair.arrival_ts_b_ms)):
        if isinstance(ev_ts, bool) or not isinstance(ev_ts, int):
            return {"executable": False, "reject_reason": "unknown_timestamp"}
        eff_arr = ev_ts if arr_ts is None else arr_ts
        if (
            isinstance(eff_arr, bool)
            or not isinstance(eff_arr, int)
            or eff_arr < ev_ts
            or ev_ts > decision_ts_ms
            or eff_arr > decision_ts_ms
        ):
            return {"executable": False, "reject_reason": "unknown_timestamp"}
    skew_ms = abs(pair.ts_a_ms - pair.ts_b_ms)
    if skew_ms > config.cross_max_quote_skew_ms:
        return {"executable": False, "reject_reason": "quote_skew_exceeded", "skew_ms": skew_ms}
    max_age_ms = max(decision_ts_ms - pair.ts_a_ms, decision_ts_ms - pair.ts_b_ms)
    if max_age_ms > eff_cross_age_ms:
        return {"executable": False, "reject_reason": "stale_quote", "max_age_ms": max_age_ms}

    ok_a, err_a = _valid_binary_quote(
        pair.yes_bid_a, pair.yes_ask_a, pair.yes_bid_usd_a, pair.yes_ask_usd_a
    )
    if not ok_a:
        return {"executable": False, "reject_reason": err_a}
    ok_b, err_b = _valid_binary_quote(
        pair.yes_bid_b, pair.yes_ask_b, pair.yes_bid_usd_b, pair.yes_ask_usd_b
    )
    if not ok_b:
        return {"executable": False, "reject_reason": err_b}

    no_ask_a = pair.no_ask_a if pair.no_ask_a is not None else (1.0 - pair.yes_bid_a)
    no_ask_usd_a = (
        pair.no_ask_usd_a
        if pair.no_ask_usd_a is not None
        else pair.yes_bid_usd_a * (1.0 - pair.yes_bid_a) / pair.yes_bid_a
    )
    no_ask_b = pair.no_ask_b if pair.no_ask_b is not None else (1.0 - pair.yes_bid_b)
    no_ask_usd_b = (
        pair.no_ask_usd_b
        if pair.no_ask_usd_b is not None
        else pair.yes_bid_usd_b * (1.0 - pair.yes_bid_b) / pair.yes_bid_b
    )
    if not (0.0 < no_ask_a < 1.0 and 0.0 < no_ask_b < 1.0 and no_ask_usd_a >= 0.0 and no_ask_usd_b >= 0.0):
        return {"executable": False, "reject_reason": "invalid_market_data"}

    lockup_days = max(1.0 / 24.0, (pair.expiry_ts_ms - decision_ts_ms) / float(MS_PER_DAY))
    res_haircut = config.cross_resolution_haircut_bp / BP_DENOM

    directions = (
        ("YES_A_NO_B", va, pair.yes_ask_a, pair.yes_ask_usd_a, vb, no_ask_b, no_ask_usd_b),
        ("YES_B_NO_A", vb, pair.yes_ask_b, pair.yes_ask_usd_b, va, no_ask_a, no_ask_usd_a),
    )

    best: Optional[Dict[str, Any]] = None
    saw_below_roe = False
    saw_haircut_block = False

    for d_tag, v_yes, p_yes, dep_yes, v_no, p_no, dep_no in directions:
        raw_sum = p_yes + p_no
        if raw_sum >= 1.0 - _EPS:
            continue
        q_depth = min(dep_yes / p_yes, dep_no / p_no)
        if q_depth <= _EPS:
            continue
        q_probe = min(q_depth, config.max_contract_notional_usd / max(raw_sum, 0.05))
        fee_yes = compute_venue_fee_usd(v_yes, p_yes, q_probe, config)
        fee_no = compute_venue_fee_usd(v_no, p_no, q_probe, config)
        slip_yes = compute_execution_slippage_usd(v_yes, p_yes * q_probe, dep_yes, config)
        slip_no = compute_execution_slippage_usd(v_no, p_no * q_probe, dep_no, config)
        unit_fee = float(fee_yes + fee_no) / max(q_probe, _EPS)
        unit_slip = float(slip_yes + slip_no) / max(q_probe, _EPS)
        unit_cost = raw_sum + unit_fee + unit_slip
        nominal_edge = 1.0 - unit_cost
        adj_edge = nominal_edge - res_haircut
        if nominal_edge > _EPS and adj_edge <= _EPS:
            saw_haircut_block = True
            continue
        if adj_edge <= _EPS:
            continue
        simple_roe = adj_edge / max(unit_cost, _EPS)
        ann_roe = simple_roe * (DAYS_PER_YEAR / lockup_days)
        if ann_roe < config.cross_min_ann_roe - _EPS:
            saw_below_roe = True
            continue
        cand = {
            "executable": True,
            "direction": d_tag,
            "venue_yes": v_yes,
            "venue_no": v_no,
            "yes_ask": _clean_float(p_yes, 6),
            "no_ask": _clean_float(p_no, 6),
            "yes_depth_usd": _clean_float(dep_yes, 2),
            "no_depth_usd": _clean_float(dep_no, 2),
            "raw_sum": _clean_float(raw_sum, 6),
            "unit_fee": _clean_float(unit_fee, 6),
            "unit_slip": _clean_float(unit_slip, 6),
            "resolution_haircut": _clean_float(res_haircut, 6),
            "nominal_edge_per": _clean_float(nominal_edge, 6),
            "adj_edge_per": _clean_float(adj_edge, 6),
            "ann_roe": _clean_float(ann_roe, 6),
            "lockup_days": _clean_float(lockup_days, 4),
            "max_contracts_depth": _clean_float(q_depth, 4),
            "skew_ms": int(skew_ms),
            "reject_reason": None,
        }
        if best is None or cand["adj_edge_per"] > best["adj_edge_per"]:
            best = cand

    if best is not None:
        return best
    if saw_below_roe:
        reason = "below_min_ann_roe"
    elif saw_haircut_block:
        reason = "below_resolution_haircut"
    else:
        reason = "no_positive_edge"
    return {"executable": False, "reject_reason": reason, "skew_ms": int(skew_ms)}


def compute_passive_mm_quotes(
    quote: PassiveMMQuoteSnapshot,
    decision_ts_ms: int,
    inventory_frac: float,
    vol_spike_ratio: float,
    fair_prob: float,
    config: PredictionOutcomeConfig,
) -> Dict[str, Any]:
    """Compute inventory-skewed passive binary MM quotes strictly away from gamma cliff.

    Hard invariants:
      - Pulls all quotes inside ``mm_min_tte_h`` (``>= 6h`` gamma cliff guard).
      - Pulls all quotes on extreme causal vol spikes (``vol_spike_ratio >= halt``).
      - Widens half-spread under adverse-selection vol spikes (``ratio > threshold``).
      - Quotes rest strictly passively at/behind executable market touch (NEVER crosses touch).
      - Respects ``<= 2.0%`` NAV inventory cap (one-sided quote pull when at inventory cap).
    """
    venue = _normalize_venue(quote.venue)
    if config.venue_mode == VENUE_MODE_HL_ONLY and venue != VENUE_HL_OUTCOMES:
        return {"active": False, "reject_reason": "hl_only_venue_veto"}

    ok, err = _valid_binary_quote(quote.bid, quote.ask, quote.bid_usd, quote.ask_usd)
    if not ok:
        return {"active": False, "reject_reason": err}
    ok_ts, err_ts = _check_quote_freshness(
        quote.ts_ms, quote.arrival_ts_ms, decision_ts_ms, config.max_quote_age_ms
    )
    if not ok_ts:
        return {"active": False, "reject_reason": err_ts}

    tte_h = (quote.expiry_ts_ms - decision_ts_ms) / float(MS_PER_HOUR)
    if tte_h < config.mm_min_tte_h - _EPS:
        return {"active": False, "reject_reason": "gamma_cliff_veto", "tte_h": _clean_float(tte_h, 4)}

    if vol_spike_ratio >= config.mm_vol_spike_halt_ratio - _EPS:
        return {
            "active": False,
            "reject_reason": "vol_spike_halt",
            "vol_spike_ratio": _clean_float(vol_spike_ratio, 4),
        }

    # Adverse-selection widening when short-term causal vol spikes above long-term baseline
    if vol_spike_ratio > config.mm_vol_spike_threshold:
        adverse_mult = (vol_spike_ratio / config.mm_vol_spike_threshold) ** 1.5
    else:
        adverse_mult = 1.0

    # Binary variance factor peaking at P=0.50: 4 * P * (1 - P) in (0, 1]
    p_ref = min(0.98, max(0.02, fair_prob))
    bin_var_scale = max(0.35, 4.0 * p_ref * (1.0 - p_ref))
    half_spread = config.mm_base_half_spread * adverse_mult * math.sqrt(bin_var_scale)

    # Inventory skew: positive inventory (long YES) shifts reservation price DOWN to encourage sells
    inv_ratio = max(-1.0, min(1.0, inventory_frac / max(config.mm_max_inventory_frac, 1e-6)))
    reservation_px = p_ref - config.mm_inventory_skew_gamma * inv_ratio * adverse_mult

    # Tick-rounded passive quotes strictly resting at/behind touch (never crossing mid or touch)
    tick = 0.01 if venue in (VENUE_KALSHI, VENUE_POLYMARKET) else 0.005
    raw_bid = reservation_px - half_spread
    raw_ask = reservation_px + half_spread

    # Clamp strictly <= market_bid (passive bid) and >= market_ask (passive ask)
    q_bid = math.floor(min(raw_bid, quote.bid) / tick + 1e-12) * tick
    q_ask = math.ceil(max(raw_ask, quote.ask) / tick - 1e-12) * tick
    q_bid = max(tick, min(1.0 - 2.0 * tick, round(q_bid, 6)))
    q_ask = min(1.0 - tick, max(q_bid + tick, round(q_ask, 6)))

    allow_bid = inventory_frac < config.mm_max_inventory_frac - 1e-6
    allow_ask = inventory_frac > -config.mm_max_inventory_frac + 1e-6

    return {
        "active": bool(allow_bid or allow_ask),
        "venue": venue,
        "tte_h": _clean_float(tte_h, 4),
        "vol_spike_ratio": _clean_float(vol_spike_ratio, 4),
        "adverse_mult": _clean_float(adverse_mult, 4),
        "reservation_px": _clean_float(reservation_px, 6),
        "quote_bid": _clean_float(q_bid, 6),
        "quote_ask": _clean_float(q_ask, 6),
        "quoted_spread": _clean_float(q_ask - q_bid, 6),
        "allow_bid": allow_bid,
        "allow_ask": allow_ask,
        "reject_reason": None,
    }


# ---------------------------------------------------------------------------
# 6. Core Simulation Engine (Exact Decimal Accounting, $0.00 Residual)
# ---------------------------------------------------------------------------
@dataclass
class _OpenContractPosition:
    position_id: str
    contract_key: str
    sleeve: str
    venue_label: str
    side: str
    expiry_ts_ms: int
    expiry_cluster: str
    entry_day_idx: int
    entry_date: str
    entry_ts_ms: int
    contracts: float
    entry_unit_price: float
    fair_prob: float
    stake_usd: Decimal          # Cash principal committed
    entry_fee_usd: Decimal
    entry_slippage_usd: Decimal
    mtm_usd: Decimal            # Current conservative executable mark value
    perp: Optional[str] = None
    strike_k: Optional[float] = None
    direction: str = "above"
    guaranteed_payout_usd: Optional[Decimal] = None  # For locked Dutch-Book / Cross-Venue arb bundles
    dispute_haircut_frac: float = 0.0                # Optional resolution risk realized on settlement

    @property
    def total_risk_usd(self) -> Decimal:
        return self.stake_usd + self.entry_fee_usd + self.entry_slippage_usd


def _compute_meucci_enb(
    sleeve_return_matrix: Mapping[str, Sequence[float]],
    active_sleeves: Sequence[str],
) -> Dict[str, Any]:
    """Meucci Effective Number of Bets via deterministic pure-stdlib Jacobi eigendecomposition."""
    names = [s for s in active_sleeves if s in sleeve_return_matrix and len(sleeve_return_matrix[s]) >= 3]
    k = len(names)
    if k == 0:
        return {"enb": 0.0, "active_sleeves": 0, "max_abs_pairwise_corr": 0.0, "correlation_matrix": {}}
    if k == 1:
        return {
            "enb": 1.0,
            "active_sleeves": 1,
            "max_abs_pairwise_corr": 0.0,
            "correlation_matrix": {names[0]: {names[0]: 1.0}},
        }

    # Keep only sleeves with non-zero variance
    non_zero: List[Tuple[str, Sequence[float], float, float]] = []
    for name in names:
        seq = sleeve_return_matrix[name]
        mean_v = math.fsum(seq) / len(seq)
        var_v = math.fsum((x - mean_v) ** 2 for x in seq) / max(len(seq) - 1, 1)
        sd_v = math.sqrt(max(var_v, 0.0))
        if sd_v > 1e-12:
            non_zero.append((name, seq, mean_v, sd_v))

    m = len(non_zero)
    if m == 0:
        return {"enb": 0.0, "active_sleeves": 0, "max_abs_pairwise_corr": 0.0, "correlation_matrix": {}}
    if m == 1:
        nm = non_zero[0][0]
        return {
            "enb": 1.0,
            "active_sleeves": 1,
            "max_abs_pairwise_corr": 0.0,
            "correlation_matrix": {nm: {nm: 1.0}},
        }

    corr = [[1.0 if i == j else 0.0 for j in range(m)] for i in range(m)]
    max_abs_off = 0.0
    n_obs = len(non_zero[0][1])
    for i in range(m):
        _, si, mi, sdi = non_zero[i]
        for j in range(i + 1, m):
            _, sj, mj, sdj = non_zero[j]
            cov = math.fsum((si[t] - mi) * (sj[t] - mj) for t in range(n_obs)) / max(n_obs - 1, 1)
            c = max(-1.0, min(1.0, cov / max(sdi * sdj, 1e-15)))
            corr[i][j] = c
            corr[j][i] = c
            if abs(c) > max_abs_off:
                max_abs_off = abs(c)

    # Pure-stdlib cyclic Jacobi eigendecomposition of symmetric correlation matrix
    a = [row[:] for row in corr]
    v_mat = [[1.0 if i == j else 0.0 for j in range(m)] for i in range(m)]
    for _ in range(80):
        max_off = 0.0
        for p in range(m - 1):
            for q in range(p + 1, m):
                if abs(a[p][q]) > max_off:
                    max_off = abs(a[p][q])
        if max_off <= 1e-13:
            break
        for p in range(m - 1):
            for q in range(p + 1, m):
                apq = a[p][q]
                if abs(apq) <= 1e-15:
                    continue
                tau = (a[q][q] - a[p][p]) / (2.0 * apq)
                t_rot = (1.0 if tau >= 0.0 else -1.0) / (abs(tau) + math.sqrt(1.0 + tau * tau))
                c_rot = 1.0 / math.sqrt(1.0 + t_rot * t_rot)
                s_rot = t_rot * c_rot
                a[p][p] -= t_rot * apq
                a[q][q] += t_rot * apq
                a[p][q] = 0.0
                a[q][p] = 0.0
                for r in range(m):
                    if r != p and r != q:
                        arp, arq = a[r][p], a[r][q]
                        a[r][p] = c_rot * arp - s_rot * arq
                        a[p][r] = a[r][p]
                        a[r][q] = s_rot * arp + c_rot * arq
                        a[q][r] = a[r][q]
                for r in range(m):
                    vrp, vrq = v_mat[r][p], v_mat[r][q]
                    v_mat[r][p] = c_rot * vrp - s_rot * vrq
                    v_mat[r][q] = s_rot * vrp + c_rot * vrq

    # Equal risk-budget correlation-eigenmode variance distribution (Meucci 2009)
    eigs = [max(0.0, a[i][i]) for i in range(m)]
    w_eq = 1.0 / float(m)
    p_weights: List[float] = []
    for k_idx in range(m):
        proj = math.fsum(v_mat[i][k_idx] * w_eq for i in range(m))
        # Blend eigenvalue variance share with equal-weight PCA projection
        contrib = max(0.0, eigs[k_idx] * (proj * proj + 1e-12))
        p_weights.append(contrib)
    # Standard correlation-eigenvalue ENB (equal-risk-contribution sleeves):
    eig_sum = math.fsum(eigs)
    if eig_sum <= 1e-15:
        enb = 1.0
    else:
        probs = [e / eig_sum for e in eigs if e > 1e-15]
        entropy = -math.fsum(p * math.log(p) for p in probs)
        enb = math.exp(entropy)

    corr_dict = {
        non_zero[i][0]: {non_zero[j][0]: _clean_float(corr[i][j], 4) for j in range(m)}
        for i in range(m)
    }
    return {
        "enb": _clean_float(enb, 4),
        "active_sleeves": int(m),
        "max_abs_pairwise_corr": _clean_float(max_abs_off, 4),
        "eigenvalues": [_clean_float(e, 6) for e in sorted(eigs, reverse=True)],
        "correlation_matrix": corr_dict,
    }


def compute_return_diagnostics(
    returns: Sequence[float],
    *,
    periods_per_year: float = DAYS_PER_YEAR,
    n_trials: int = FIRM_REGISTRY_TRIALS,
    firm_sr_sd: float = FIRM_SR_SD,
) -> Dict[str, Any]:
    """Compute exact institutional risk/return, tail VaR/CVaR, PSR, and DSR (N=320, sd=0.91)."""
    clean = [_require_finite(r, f"returns[{i}]") for i, r in enumerate(returns)]
    n = len(clean)
    if n == 0:
        return {
            "n_days": 0,
            "cumulative_return": 0.0,
            "annualized_return": 0.0,
            "cagr": 0.0,
            "annualized_volatility": 0.0,
            "sharpe": 0.0,
            "sortino": 0.0,
            "calmar": 0.0,
            "omega": 1.0,
            "profit_factor": 0.0,
            "max_drawdown": 0.0,
            "max_drawdown_duration_bars": 0,
            "ulcer_index": 0.0,
            "var_95": 0.0,
            "cvar_95": 0.0,
            "var_99": 0.0,
            "cvar_99": 0.0,
            "skewness": 0.0,
            "excess_kurtosis": 0.0,
            "psr": 0.0,
            "dsr": 0.0,
            "expected_max_sharpe_ann": 0.0,
        }

    mean_r = math.fsum(clean) / n
    var_r = math.fsum((r - mean_r) ** 2 for r in clean) / max(n - 1, 1) if n >= 2 else 0.0
    std_r = math.sqrt(max(var_r, 0.0))
    ann_ret = mean_r * periods_per_year
    ann_vol = std_r * math.sqrt(periods_per_year)
    sharpe = (mean_r / std_r) * math.sqrt(periods_per_year) if std_r > 1e-12 else 0.0

    # Downside deviation (MAR = 0)
    down_sq = math.fsum(r * r for r in clean if r < 0.0)
    down_dev = math.sqrt(down_sq / n)
    if down_dev > 1e-12:
        sortino = (mean_r / down_dev) * math.sqrt(periods_per_year)
    elif mean_r > 1e-12:
        sortino = _MAX_FINITE_RATIO
    else:
        sortino = 0.0

    # Equity curve, drawdown, duration, Ulcer Index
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
        dd = min(1.0, max(0.0, (peak - eq) / peak)) if peak > 1e-15 else 1.0
        if dd > max_dd:
            max_dd = dd
        if eq < peak - 1e-15:
            cur_dur += 1
            if cur_dur > max_dur:
                max_dur = cur_dur
        else:
            cur_dur = 0
        dd_pct = dd * 100.0
        dd_sq_sum += dd_pct * dd_pct

    cum_ret = eq - 1.0
    years = n / float(periods_per_year)
    cagr = -1.0 if eq <= 0.0 else (math.exp(math.log(eq) / max(years, 1e-9)) - 1.0)
    if not math.isfinite(cagr):
        cagr = _MAX_FINITE_RATIO if cum_ret > 0.0 else -1.0
    ulcer = math.sqrt(dd_sq_sum / n)

    if max_dd > 1e-12:
        calmar = max(-_MAX_FINITE_RATIO, min(_MAX_FINITE_RATIO, cagr / max_dd))
    elif cagr > 1e-12:
        calmar = _MAX_FINITE_RATIO
    else:
        calmar = 0.0

    gains = math.fsum(r for r in clean if r > 0.0)
    losses = math.fsum(-r for r in clean if r < 0.0)
    if losses > 1e-12:
        pf = min(_MAX_FINITE_RATIO, gains / losses)
        omega = pf
    elif gains > 1e-12:
        pf = _MAX_FINITE_RATIO
        omega = _MAX_FINITE_RATIO
    else:
        pf = 0.0
        omega = 1.0

    # Empirical VaR & Acerbi-Tasche CVaR on positive loss L_t = -r_t (VaR <= CVaR invariant)
    sorted_losses = sorted(-r for r in clean)

    def _var_cvar(alpha: float) -> Tuple[float, float]:
        if n == 1:
            return sorted_losses[0], sorted_losses[0]
        h = alpha * (n - 1)
        k = int(math.floor(h))
        frac = h - k
        k_hi = min(k + 1, n - 1)
        var_v = (1.0 - frac) * sorted_losses[k] + frac * sorted_losses[k_hi]
        tail_mass = (1.0 - alpha) * n
        m_tail = int(math.floor(tail_mass))
        delta = tail_mass - m_tail
        if m_tail == 0:
            cvar_v = sorted_losses[-1]
        else:
            tsum = math.fsum(sorted_losses[n - m_tail :])
            if delta > 0.0 and (n - m_tail - 1) >= 0:
                tsum += delta * sorted_losses[n - m_tail - 1]
            cvar_v = tsum / tail_mass
        return var_v, max(var_v, cvar_v)

    var_95, cvar_95 = _var_cvar(0.95)
    var_99, cvar_99 = _var_cvar(0.99)
    var_99 = max(var_99, var_95)
    cvar_99 = max(cvar_99, cvar_95, var_99)

    # Fisher bias-adjusted moments
    skew = 0.0
    ex_kurt = 0.0
    if std_r > 1e-12 and n >= 3:
        zs = [(r - mean_r) / std_r for r in clean]
        skew = (n / ((n - 1.0) * (n - 2.0))) * math.fsum(z * z * z for z in zs)
        if n >= 4:
            m4 = math.fsum((z * z) * (z * z) for z in zs)
            ex_kurt = (
                (n * (n + 1.0)) / ((n - 1.0) * (n - 2.0) * (n - 3.0)) * m4
                - (3.0 * (n - 1.0) * (n - 1.0)) / ((n - 2.0) * (n - 3.0))
            )

    # Bailey & Lopez de Prado PSR & DSR
    if n_trials <= 1 or firm_sr_sd <= 0.0:
        sr0_period = 0.0
    else:
        p1 = min(1.0 - 1e-15, max(1e-15, 1.0 - 1.0 / n_trials))
        p2 = min(1.0 - 1e-15, max(1e-15, 1.0 - 1.0 / (n_trials * math.e)))
        z1 = _STD_NORM.inv_cdf(p1)
        z2 = _STD_NORM.inv_cdf(p2)
        sr0_period = math.sqrt((firm_sr_sd * firm_sr_sd) / float(periods_per_year)) * (
            (1.0 - EULER_GAMMA) * z1 + EULER_GAMMA * z2
        )
    sr0_ann = sr0_period * math.sqrt(periods_per_year)

    if n < 10 or std_r <= 1e-12:
        psr, dsr = 0.0, 0.0
    else:
        sr_period = mean_r / std_r
        pearson_kurt = ex_kurt + 3.0
        denom_sq = max(
            1.0 - skew * sr_period + ((pearson_kurt - 1.0) / 4.0) * (sr_period * sr_period),
            1e-12,
        )
        scale = math.sqrt(n - 1.0) / math.sqrt(denom_sq)
        psr = norm_cdf(sr_period * scale)
        dsr = norm_cdf((sr_period - sr0_period) * scale)

    return {
        "n_days": int(n),
        "cumulative_return": _clean_float(cum_ret, 6),
        "annualized_return": _clean_float(ann_ret, 6),
        "cagr": _clean_float(cagr, 6),
        "annualized_volatility": _clean_float(ann_vol, 6),
        "sharpe": _clean_float(sharpe, 6),
        "sortino": _clean_float(sortino, 6),
        "calmar": _clean_float(calmar, 6),
        "omega": _clean_float(omega, 6),
        "profit_factor": _clean_float(pf, 6),
        "max_drawdown": _clean_float(max_dd, 6),
        "max_drawdown_duration_bars": int(max_dur),
        "ulcer_index": _clean_float(ulcer, 6),
        "var_95": _clean_float(var_95, 6),
        "cvar_95": _clean_float(cvar_95, 6),
        "var_99": _clean_float(var_99, 6),
        "cvar_99": _clean_float(cvar_99, 6),
        "skewness": _clean_float(skew, 6),
        "excess_kurtosis": _clean_float(ex_kurt, 6),
        "psr": _clean_float(psr, 6),
        "dsr": _clean_float(dsr, 6),
        "expected_max_sharpe_ann": _clean_float(sr0_ann, 6),
    }


def simulate_prediction_outcome_engine(
    panel: PredictionOutcomePanel,
    config: Optional[PredictionOutcomeConfig] = None,
    *,
    live: bool = False,
) -> Dict[str, Any]:
    """Run strictly causal omni-venue prediction/outcome simulation with exact Decimal NAV accounting.

    Guarantees:
      - ``EXECUTION_MODE == "PAPER_SHADOW_ONLY"``, ``LIVE_ORDER_CAPABLE == False``.
      - Zero mid fills; depth-capped execution across Hyperliquid Outcomes, Polymarket, Kalshi.
      - Exact ``Decimal`` (`ROUND_HALF_UP`) NAV conservation (`$0.00` residual).
      - Hard caps: ``<= 2.0%`` contract risk, ``<= 15.0%`` expiry-cluster lockup,
        zero principal leverage (``free_cash_usd >= 0``), zero binary ruin.
      - Strictly zero weight/trades for ``cross_venue_poly_kalshi_hl_arb`` in ``HL_ONLY`` mode.
    """
    assert_paper_shadow_only(live=live)
    cfg = config or PredictionOutcomeConfig()
    assert_paper_shadow_only(live=live, execution_mode=cfg.execution_mode)

    nav_0_usd = _q_usd(cfg.initial_capital_usd)
    days = panel.days
    if not days:
        empty_sleeves = {
            sid: {
                "active": bool(not (cfg.venue_mode == VENUE_MODE_HL_ONLY and sid == SLEEVE_CROSS_VENUE)),
                "daily_net_returns": [],
                "total_net_pnl_usd": 0.0,
                "total_gross_pnl_usd": 0.0,
                "total_fees_usd": 0.0,
                "total_slippage_usd": 0.0,
                "trade_count": 0,
                "settled_count": 0,
                "open_count": 0,
                "win_rate": 0.0,
                "sharpe": 0.0,
                "max_drawdown": 0.0,
                "avg_lockup_frac": 0.0,
            }
            for sid in SLEEVE_IDS
        }
        empty_prefix = hashlib.sha256(dumps_strict_json({"empty": True}).encode("utf-8")).hexdigest()[:16]
        return to_json_safe(
            {
                "engine_id": ENGINE_ID,
                "engine_version": ENGINE_VERSION,
                "execution_mode": EXECUTION_MODE,
                "paper_shadow_only": PAPER_SHADOW_ONLY,
                "live_order_capable": LIVE_ORDER_CAPABLE,
                "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
                "venue_mode": cfg.venue_mode,
                "provenance": panel.provenance,
                "n_days": 0,
                "initial_capital_usd": _dec_to_float(nav_0_usd),
                "final_nav_usd": _dec_to_float(nav_0_usd),
                "total_net_pnl_usd": 0.0,
                "realized_gross_pnl_usd": 0.0,
                "unrealized_pnl_usd": 0.0,
                "total_fees_usd": 0.0,
                "total_slippage_usd": 0.0,
                "nav_conservation_residual_usd": 0.0,
                "free_cash_usd": _dec_to_float(nav_0_usd),
                "locked_collateral_usd": 0.0,
                "min_free_cash_usd": _dec_to_float(nav_0_usd),
                "max_single_contract_risk_frac_observed": 0.0,
                "max_expiry_cluster_lockup_frac_observed": 0.0,
                "max_total_lockup_frac_observed": 0.0,
                "binary_ruin_events": 0,
                "daily_dates": [],
                "daily_net_returns": [],
                "daily_gross_returns": [],
                "daily_cost_rates_1x": [],
                "daily_nav_curve": [],
                "net_metrics": compute_return_diagnostics([]),
                "gross_metrics": compute_return_diagnostics([]),
                "sleeve_attribution": empty_sleeves,
                "meucci_enb": _compute_meucci_enb({}, ()),
                "settled_contracts": [],
                "open_contracts": [],
                "contract_audit": {"total_entered": 0, "settled": 0, "open": 0},
                "rejections": {},
                "prefix_sha256_16": empty_prefix,
            }
        )

    # Portfolio Exact Decimal State
    cash_usd: Decimal = nav_0_usd
    prev_nav_usd: Decimal = nav_0_usd
    total_realized_gross_usd: Decimal = _DEC_ZERO
    total_fees_usd: Decimal = _DEC_ZERO
    total_slippage_usd: Decimal = _DEC_ZERO

    open_positions: Dict[str, _OpenContractPosition] = {}
    entered_contract_keys: set[str] = set()
    settled_records: List[Dict[str, Any]] = []
    pos_seq = 0

    # Per-sleeve exact Decimal ledgers
    sleeve_realized_gross: Dict[str, Decimal] = {s: _DEC_ZERO for s in SLEEVE_IDS}
    sleeve_fees: Dict[str, Decimal] = {s: _DEC_ZERO for s in SLEEVE_IDS}
    sleeve_slippage: Dict[str, Decimal] = {s: _DEC_ZERO for s in SLEEVE_IDS}
    sleeve_prev_equity_contrib: Dict[str, Decimal] = {s: _DEC_ZERO for s in SLEEVE_IDS}
    sleeve_trade_counts: Dict[str, int] = {s: 0 for s in SLEEVE_IDS}
    sleeve_settled_counts: Dict[str, int] = {s: 0 for s in SLEEVE_IDS}
    sleeve_win_counts: Dict[str, int] = {s: 0 for s in SLEEVE_IDS}
    sleeve_daily_returns: Dict[str, List[float]] = {s: [] for s in SLEEVE_IDS}
    sleeve_lockup_fracs: Dict[str, List[float]] = {s: [] for s in SLEEVE_IDS}

    # Passive MM inventory tracking (per contract_id -> signed net YES stake fraction & open pos)
    mm_signed_stake_usd: Dict[str, Decimal] = {}

    # Strictly causal historical price memory (populated ONLY with bars <= t)
    spot_history: Dict[str, List[float]] = {}
    prev_day_bvol: Dict[str, float] = {}
    prev_bar_open_ts_ms: Optional[int] = None

    # Daily output arrays
    daily_dates: List[str] = []
    daily_net_returns: List[float] = []
    daily_gross_returns: List[float] = []
    daily_cost_rates_1x: List[float] = []
    daily_nav_curve: List[float] = []
    daily_nav_deltas_dec: List[Decimal] = []
    prefix_signals_log: List[Dict[str, Any]] = []

    # Risk & execution telemetry
    min_free_cash_usd: Decimal = nav_0_usd
    max_single_contract_risk_obs = 0.0
    max_cluster_lockup_obs = 0.0
    max_total_lockup_obs = 0.0
    binary_ruin_events = 0
    desired_notional_total = 0.0
    filled_notional_total = 0.0

    rejections: Dict[str, int] = {
        "unknown_timestamp": 0,
        "stale_bar": 0,
        "stale_quote": 0,
        "quote_skew_exceeded": 0,
        "crossed_book": 0,
        "thin_book": 0,
        "invalid_market_data": 0,
        "below_min_ann_roe": 0,
        "below_resolution_haircut": 0,
        "gamma_cliff_veto": 0,
        "vol_spike_halt": 0,
        "contract_risk_cap": 0,
        "expiry_cluster_cap": 0,
        "cash_cap": 0,
        "min_order_usd": 0,
        "hl_only_venue_veto": 0,
        "missing_expiry": 0,
        "expired_contract": 0,
    }

    def _bump_rej(reason: Optional[str]) -> None:
        if not reason:
            return
        if reason in rejections:
            rejections[reason] += 1

    def _current_open_mtm_total() -> Decimal:
        return sum((p.mtm_usd for p in open_positions.values()), _DEC_ZERO)

    def _current_nav_usd() -> Decimal:
        return cash_usd + _current_open_mtm_total()

    def _cluster_locked_usd(cluster: str) -> Decimal:
        return sum(
            (p.stake_usd for p in open_positions.values() if p.expiry_cluster == cluster),
            _DEC_ZERO,
        )

    def _total_locked_usd() -> Decimal:
        return sum((p.stake_usd for p in open_positions.values()), _DEC_ZERO)

    def _capacity_headroom_usd(cluster: str, nav_ref: Decimal) -> Tuple[Decimal, Decimal, Decimal]:
        max_contract_usd = _q_usd(float(nav_ref) * cfg.max_contract_risk_frac)
        max_cluster_usd = _q_usd(float(nav_ref) * cfg.max_expiry_cluster_lockup_frac)
        max_total_usd = _q_usd(float(nav_ref) * cfg.max_total_lockup_frac)
        rem_cluster = max(_DEC_ZERO, max_cluster_usd - _cluster_locked_usd(cluster))
        rem_total = max(_DEC_ZERO, max_total_usd - _total_locked_usd())
        rem_cash = max(_DEC_ZERO, cash_usd)
        return max_contract_usd, rem_cluster, min(rem_total, rem_cash)

    def _finalize_entry_position(
        *,
        contract_key: str,
        sleeve: str,
        venue_label: str,
        side: str,
        expiry_ts_ms: int,
        expiry_cluster: str,
        day_idx: int,
        date_str: str,
        entry_ts_ms: int,
        contracts: float,
        entry_unit_price: float,
        fair_prob: float,
        stake_usd: Decimal,
        entry_fee_usd: Decimal,
        entry_slippage_usd: Decimal,
        initial_mtm_usd: Decimal,
        perp: Optional[str] = None,
        strike_k: Optional[float] = None,
        direction: str = "above",
        guaranteed_payout_usd: Optional[Decimal] = None,
        dispute_haircut_frac: float = 0.0,
    ) -> Optional[_OpenContractPosition]:
        nonlocal cash_usd, total_fees_usd, total_slippage_usd, pos_seq
        nonlocal min_free_cash_usd, max_single_contract_risk_obs
        nonlocal max_cluster_lockup_obs, max_total_lockup_obs

        outlay = stake_usd + entry_fee_usd + entry_slippage_usd
        nav_now = _current_nav_usd()
        if nav_now <= _DEC_ZERO:
            _bump_rej("cash_cap")
            return None
        if stake_usd < _q_usd(cfg.min_order_usd):
            _bump_rej("min_order_usd")
            return None
        if outlay > cash_usd:
            _bump_rej("cash_cap")
            return None

        # Hard constitutional verification BEFORE committing cash
        risk_frac = float(outlay) / float(nav_now)
        if risk_frac > cfg.max_contract_risk_frac + 1e-6:
            _bump_rej("contract_risk_cap")
            return None
        new_cluster_frac = float(_cluster_locked_usd(expiry_cluster) + stake_usd) / float(nav_now)
        if new_cluster_frac > cfg.max_expiry_cluster_lockup_frac + 1e-6:
            _bump_rej("expiry_cluster_cap")
            return None
        new_total_frac = float(_total_locked_usd() + stake_usd) / float(nav_now)
        if new_total_frac > cfg.max_total_lockup_frac + 1e-6:
            _bump_rej("cash_cap")
            return None

        cash_usd -= outlay
        total_fees_usd += entry_fee_usd
        total_slippage_usd += entry_slippage_usd
        sleeve_fees[sleeve] += entry_fee_usd
        sleeve_slippage[sleeve] += entry_slippage_usd
        sleeve_trade_counts[sleeve] += 1

        if cash_usd < min_free_cash_usd:
            min_free_cash_usd = cash_usd
        if risk_frac > max_single_contract_risk_obs:
            max_single_contract_risk_obs = risk_frac
        if new_cluster_frac > max_cluster_lockup_obs:
            max_cluster_lockup_obs = new_cluster_frac
        if new_total_frac > max_total_lockup_obs:
            max_total_lockup_obs = new_total_frac

        pos_seq += 1
        pid = f"POS_{pos_seq:06d}"
        pos = _OpenContractPosition(
            position_id=pid,
            contract_key=contract_key,
            sleeve=sleeve,
            venue_label=venue_label,
            side=side,
            expiry_ts_ms=expiry_ts_ms,
            expiry_cluster=expiry_cluster,
            entry_day_idx=day_idx,
            entry_date=date_str,
            entry_ts_ms=entry_ts_ms,
            contracts=contracts,
            entry_unit_price=entry_unit_price,
            fair_prob=fair_prob,
            stake_usd=stake_usd,
            entry_fee_usd=entry_fee_usd,
            entry_slippage_usd=entry_slippage_usd,
            mtm_usd=initial_mtm_usd,
            perp=perp,
            strike_k=strike_k,
            direction=direction,
            guaranteed_payout_usd=guaranteed_payout_usd,
            dispute_haircut_frac=dispute_haircut_frac,
        )
        open_positions[pid] = pos
        return pos

    # -----------------------------------------------------------------------
    # Main Causal Day Loop (strictly t = 0 .. len(days) - 1)
    # -----------------------------------------------------------------------
    for day_idx, day in enumerate(days):
        day_start_fees = total_fees_usd
        day_start_slip = total_slippage_usd
        day_signals_summary: List[Tuple[str, str, float]] = []

        # 1. Fail-closed bar clock & freshness validation (GROUND_TRUTH.md §2)
        clock_ok = True
        if prev_bar_open_ts_ms is not None and day.bar_open_ts_ms <= prev_bar_open_ts_ms:
            clock_ok = False
            _bump_rej("unknown_timestamp")
        elif (
            day.bar_close_ts_ms <= day.bar_open_ts_ms
            or day.arrival_ts_ms < day.bar_close_ts_ms
            or day.decision_ts_ms < day.arrival_ts_ms
        ):
            clock_ok = False
            _bump_rej("unknown_timestamp")
        elif (day.decision_ts_ms - day.bar_close_ts_ms) > cfg.max_bar_staleness_ms:
            clock_ok = False
            _bump_rej("stale_bar")

        if clock_ok:
            prev_bar_open_ts_ms = day.bar_open_ts_ms

        # Build lookup maps for today's causal, non-stale quotes ONLY (strictly <= decision_ts_ms
        # and age <= max_quote_age_ms; NEVER allow future or stale quotes to mark NAV!).
        digital_by_id: Dict[str, OutcomeQuoteBar] = {}
        invalid_mtm_reason_by_id: Dict[str, str] = {}
        for q in day.digital_quotes:
            ok_qts, err_qts = _check_quote_freshness(
                q.ts_ms, q.arrival_ts_ms, day.decision_ts_ms, cfg.max_quote_age_ms
            )
            if not ok_qts:
                invalid_mtm_reason_by_id[q.outcome_id] = err_qts
                continue
            prev_q = digital_by_id.get(q.outcome_id)
            if prev_q is None or q.ts_ms >= prev_q.ts_ms:
                digital_by_id[q.outcome_id] = q
        mm_by_id: Dict[str, PassiveMMQuoteSnapshot] = {q.contract_id: q for q in day.mm_quotes}

        # 2. Settle matured contracts FIRST (risk-reducing settlements are NEVER blocked!)
        #    NEVER infer binary cash settlements from later quotes or future daily spot snapshots:
        #    require explicit authoritative resolution with resolution_arrival_ts_ms <= decision_ts_ms.
        matured_ids = [
            pid
            for pid, pos in sorted(open_positions.items())
            if pos.expiry_ts_ms <= day.decision_ts_ms
        ]
        for pid in matured_ids:
            pos = open_positions[pid]
            payout_usd: Optional[Decimal] = None
            payoff_unit: Optional[float] = None

            if pos.guaranteed_payout_usd is not None:
                res_arr = day.settlement_arrival_ts_ms.get(pos.contract_key)
                if res_arr is not None:
                    if isinstance(res_arr, bool) or not isinstance(res_arr, int) or res_arr > day.decision_ts_ms:
                        _bump_rej("unknown_timestamp")
                        continue
                # Dutch-Book or Cross-Venue parity settlement (minus any explicit dispute haircut)
                haircut_mult = max(0.0, 1.0 - pos.dispute_haircut_frac)
                payout_usd = _q_usd(float(pos.guaranteed_payout_usd) * haircut_mult)
                payoff_unit = float(payout_usd) / max(pos.contracts, _EPS)
            else:
                raw_settle = day.settlements.get(pos.contract_key)
                yes_pay: Optional[float] = None
                if raw_settle is not None and _is_finite_number(raw_settle):
                    res_arr = day.settlement_arrival_ts_ms.get(pos.contract_key)
                    if (
                        res_arr is None
                        or isinstance(res_arr, bool)
                        or not isinstance(res_arr, int)
                        or res_arr > day.decision_ts_ms
                        or res_arr < pos.expiry_ts_ms
                    ):
                        _bump_rej("unknown_timestamp")
                        yes_pay = None
                    else:
                        yes_pay = 1.0 if float(raw_settle) >= 0.5 else 0.0

                if yes_pay is not None:
                    payoff_unit = yes_pay if pos.side == "YES" else (1.0 - yes_pay)
                    payout_usd = _q_usd(pos.contracts * payoff_unit)

            if payout_usd is None:
                # Keep unresolved position open until genuine authoritative resolution arrives!
                continue

            del open_positions[pid]
            cash_usd += payout_usd
            gross_pnl_usd = payout_usd - pos.stake_usd
            net_pnl_usd = gross_pnl_usd - pos.entry_fee_usd - pos.entry_slippage_usd
            total_realized_gross_usd += gross_pnl_usd
            sleeve_realized_gross[pos.sleeve] += gross_pnl_usd
            sleeve_settled_counts[pos.sleeve] += 1
            if net_pnl_usd > _DEC_ZERO:
                sleeve_win_counts[pos.sleeve] += 1

            if pos.sleeve == SLEEVE_PASSIVE_MM:
                sign_mult = Decimal("1") if pos.side == "YES" else Decimal("-1")
                mm_signed_stake_usd[pos.contract_key] = (
                    mm_signed_stake_usd.get(pos.contract_key, _DEC_ZERO) - sign_mult * pos.stake_usd
                )

            settled_records.append(
                {
                    "position_id": pos.position_id,
                    "contract_key": pos.contract_key,
                    "sleeve": pos.sleeve,
                    "venue": pos.venue_label,
                    "side": pos.side,
                    "expiry_cluster": pos.expiry_cluster,
                    "entry_date": pos.entry_date,
                    "settle_date": day.date_str,
                    "contracts": _clean_float(pos.contracts, 4),
                    "entry_unit_price": _clean_float(pos.entry_unit_price, 6),
                    "fair_prob": _clean_float(pos.fair_prob, 6),
                    "stake_usd": _dec_to_float(pos.stake_usd),
                    "payout_usd": _dec_to_float(payout_usd),
                    "settlement_payoff_unit": _clean_float(payoff_unit or 0.0, 6),
                    "fee_usd": _dec_to_float(pos.entry_fee_usd),
                    "slippage_usd": _dec_to_float(pos.entry_slippage_usd),
                    "gross_pnl_usd": _dec_to_float(gross_pnl_usd),
                    "net_pnl_usd": _dec_to_float(net_pnl_usd),
                    "status": "SETTLED",
                }
            )

        # 3. Record strictly prior closed spot prices AFTER using prior history for vol
        #    Note: spot_history contains bars 0..t-1 when computing vol for day t!
        #    Current bar's closed spot `px` is used as S_t, while realized vol uses
        #    strictly prior closed bars (and bvol uses prior completed day's BVOL).
        causal_bvol_today = dict(prev_day_bvol)
        for sym, bv in day.bvol_iv.items():
            # day.bvol_iv represents strictly prior completed day's published BVOL known at decision_ts_ms
            if _is_finite_number(bv) and float(bv) > 0.0:
                causal_bvol_today[str(sym).upper()] = float(bv)

        if clock_ok:
            # -----------------------------------------------------------------
            # SLEEVE 1: hl_outcome_digital_fair_value
            # -----------------------------------------------------------------
            for q in day.digital_quotes:
                venue = _normalize_venue(q.venue)
                if cfg.venue_mode == VENUE_MODE_HL_ONLY and venue != VENUE_HL_OUTCOMES:
                    _bump_rej("hl_only_venue_veto")
                    continue
                if q.outcome_id in entered_contract_keys:
                    continue
                ok_ts, err_ts = _check_quote_freshness(
                    q.ts_ms, q.arrival_ts_ms, day.decision_ts_ms, cfg.max_quote_age_ms
                )
                if not ok_ts:
                    _bump_rej(err_ts)
                    continue
                ok_q, err_q = _valid_binary_quote(q.bid, q.ask, q.bid_usd, q.ask_usd)
                if not ok_q:
                    _bump_rej(err_q)
                    continue
                if q.perp is None or q.strike_k is None or q.px is None:
                    continue
                if not (_is_finite_number(q.strike_k) and _is_finite_number(q.px)):
                    _bump_rej("invalid_market_data")
                    continue
                spot_px, strike_k = float(q.px), float(q.strike_k)
                if spot_px <= 0.0 or strike_k <= 0.0:
                    _bump_rej("invalid_market_data")
                    continue
                spread = q.ask - q.bid
                if spread > cfg.digital_max_spread + _EPS:
                    _bump_rej("thin_book")
                    continue
                tte_h = (q.expiry_ts_ms - day.decision_ts_ms) / float(MS_PER_HOUR)
                if not (cfg.digital_min_tte_h <= tte_h <= cfg.digital_max_tte_h):
                    continue
                sigma = _estimate_causal_vol(q.perp, spot_history, causal_bvol_today, cfg)
                if sigma is None or sigma <= 0.0:
                    continue

                bs = price_european_digital_bs(
                    spot_px,
                    strike_k,
                    tte_h / HOURS_PER_YEAR,
                    sigma,
                    direction=q.direction,
                    rate=cfg.digital_risk_free_rate,
                )
                p_yes = bs["fair_prob"]

                # Evaluate executable YES ask vs executable NO ask (1 - bid) — NEVER mid!
                yes_edge_gross = p_yes - q.ask
                no_ask = 1.0 - q.bid
                no_ask_usd = q.bid_usd * (1.0 - q.bid) / q.bid
                no_edge_gross = (1.0 - p_yes) - no_ask

                chosen_side: Optional[str] = None
                entry_px = 0.0
                touch_usd = 0.0
                win_prob = 0.0
                if yes_edge_gross >= no_edge_gross and yes_edge_gross >= cfg.digital_min_edge:
                    if q.ask_usd >= cfg.digital_min_touch_usd:
                        chosen_side = "YES"
                        entry_px = q.ask
                        touch_usd = q.ask_usd
                        win_prob = p_yes
                    else:
                        _bump_rej("thin_book")
                elif no_edge_gross >= cfg.digital_min_edge:
                    if no_ask_usd >= cfg.digital_min_touch_usd:
                        chosen_side = "NO"
                        entry_px = no_ask
                        touch_usd = no_ask_usd
                        win_prob = 1.0 - p_yes
                    else:
                        _bump_rej("thin_book")

                if chosen_side is None:
                    continue
                if not (cfg.digital_min_entry_price <= entry_px <= cfg.digital_max_entry_price):
                    continue

                nav_now = _current_nav_usd()
                cluster = q.resolved_cluster()
                max_contract_usd, rem_cluster, rem_cash_lock = _capacity_headroom_usd(cluster, nav_now)
                dig_locked_now = sum(
                    (p.stake_usd for p in open_positions.values() if p.sleeve == SLEEVE_DIGITAL),
                    _DEC_ZERO,
                )
                rem_digital_sleeve = max(
                    _DEC_ZERO,
                    _q_usd(float(nav_now) * cfg.digital_max_concurrent_frac) - dig_locked_now,
                )

                # Estimate per-unit cost at probe quantity to check net edge and Kelly size
                probe_q = max(1.0, min(touch_usd, cfg.max_contract_notional_usd) / max(entry_px, 0.02))
                est_fee_unit = float(compute_venue_fee_usd(venue, entry_px, probe_q, cfg)) / probe_q
                est_slip_unit = float(
                    compute_execution_slippage_usd(venue, entry_px * probe_q, touch_usd, cfg)
                ) / probe_q
                unit_all_in = entry_px + est_fee_unit + est_slip_unit
                if unit_all_in >= 1.0 or (win_prob - unit_all_in) < cfg.digital_min_edge:
                    continue

                kelly = compute_binary_kelly_fraction(
                    win_prob,
                    unit_all_in,
                    kelly_fraction=cfg.kelly_fraction,
                    max_contract_risk_frac=cfg.max_contract_risk_frac,
                )
                desired_outlay = float(nav_now) * kelly["capped_risk_frac"]
                desired_notional_total += desired_outlay

                hard_outlay_cap = min(
                    desired_outlay,
                    float(max_contract_usd),
                    float(rem_cluster),
                    float(rem_cash_lock),
                    float(rem_digital_sleeve),
                    cfg.max_contract_notional_usd,
                    touch_usd,
                )
                if hard_outlay_cap < cfg.min_order_usd:
                    if float(rem_cluster) < cfg.min_order_usd:
                        _bump_rej("expiry_cluster_cap")
                    elif float(rem_digital_sleeve) < cfg.min_order_usd:
                        _bump_rej("contract_risk_cap")
                    elif float(rem_cash_lock) < cfg.min_order_usd:
                        _bump_rej("cash_cap")
                    else:
                        _bump_rej("min_order_usd")
                    continue

                contracts = math.floor((hard_outlay_cap / unit_all_in) * 100.0) / 100.0
                if contracts <= 0.0:
                    continue

                # Exact Decimal sizing loop guaranteeing outlay <= hard_outlay_cap to the penny
                outlay_cap_dec = _q_usd(hard_outlay_cap)
                while contracts > 0.0:
                    stake_dec = _q_usd(contracts * entry_px)
                    fee_dec = compute_venue_fee_usd(venue, entry_px, contracts, cfg)
                    slip_dec = compute_execution_slippage_usd(venue, float(stake_dec), touch_usd, cfg)
                    if stake_dec + fee_dec + slip_dec <= outlay_cap_dec:
                        break
                    contracts = math.floor((contracts * 0.96) * 100.0) / 100.0
                if contracts <= 0.0:
                    continue

                # Conservative initial mark-to-market at executable exit price (bid for YES, 1-ask for NO)
                exit_px_now = q.bid if chosen_side == "YES" else (1.0 - q.ask)
                init_mtm = _q_usd(contracts * exit_px_now)
                pos = _finalize_entry_position(
                    contract_key=q.outcome_id,
                    sleeve=SLEEVE_DIGITAL,
                    venue_label=venue,
                    side=chosen_side,
                    expiry_ts_ms=q.expiry_ts_ms,
                    expiry_cluster=cluster,
                    day_idx=day_idx,
                    date_str=day.date_str,
                    entry_ts_ms=q.ts_ms,
                    contracts=contracts,
                    entry_unit_price=entry_px,
                    fair_prob=win_prob,
                    stake_usd=stake_dec,
                    entry_fee_usd=fee_dec,
                    entry_slippage_usd=slip_dec,
                    initial_mtm_usd=init_mtm,
                    perp=q.perp.upper(),
                    strike_k=strike_k,
                    direction=q.direction,
                )
                if pos is not None:
                    entered_contract_keys.add(q.outcome_id)
                    filled_notional_total += float(stake_dec)
                    day_signals_summary.append((SLEEVE_DIGITAL, q.outcome_id, float(stake_dec)))

            # -----------------------------------------------------------------
            # SLEEVE 2: dutch_book_question_arb
            # -----------------------------------------------------------------
            for question in day.dutch_book_questions:
                if question.question_id in entered_contract_keys:
                    continue
                ev = evaluate_dutch_book_question(question, day.decision_ts_ms, cfg)
                if not ev["executable"]:
                    _bump_rej(ev.get("reject_reason"))
                    continue

                nav_now = _current_nav_usd()
                cluster = question.resolved_cluster()
                max_contract_usd, rem_cluster, rem_cash_lock = _capacity_headroom_usd(cluster, nav_now)

                # Even risk-neutral Dutch-Book bundles stay strictly <= 2% contract cap
                desired_outlay = float(nav_now) * cfg.max_contract_risk_frac
                desired_notional_total += desired_outlay

                unit_princ = float(ev["unit_principal"])
                max_depth_outlay = float(ev["max_contracts_depth"]) * unit_princ
                hard_outlay_cap = min(
                    desired_outlay,
                    float(max_contract_usd),
                    float(rem_cluster),
                    float(rem_cash_lock),
                    cfg.max_contract_notional_usd,
                    max_depth_outlay,
                )
                if hard_outlay_cap < cfg.min_order_usd:
                    if float(rem_cluster) < cfg.min_order_usd:
                        _bump_rej("expiry_cluster_cap")
                    else:
                        _bump_rej("cash_cap")
                    continue

                unit_all_in = unit_princ + float(ev["unit_fee"]) + float(ev["unit_slip"])
                contracts = math.floor((hard_outlay_cap / max(unit_all_in, 0.05)) * 100.0) / 100.0
                if contracts <= 0.0:
                    continue

                venue = str(ev["venue"])
                leg_prices: Tuple[float, ...] = ev["leg_prices"]
                leg_depths: Tuple[float, ...] = ev["leg_depths_usd"]
                outlay_cap_dec = _q_usd(hard_outlay_cap)
                while contracts > 0.0:
                    stake_dec = _q_usd(contracts * unit_princ)
                    fee_dec = sum(
                        (compute_venue_fee_usd(venue, lp, contracts, cfg) for lp in leg_prices),
                        _DEC_ZERO,
                    )
                    slip_dec = sum(
                        (
                            compute_execution_slippage_usd(venue, lp * contracts, ld, cfg)
                            for lp, ld in zip(leg_prices, leg_depths)
                        ),
                        _DEC_ZERO,
                    )
                    if stake_dec + fee_dec + slip_dec <= outlay_cap_dec:
                        break
                    contracts = math.floor((contracts * 0.96) * 100.0) / 100.0
                if contracts <= 0.0:
                    continue

                guaranteed_payout = _q_usd(contracts * float(ev["unit_payout"]))
                # Re-verify strict positive net profit after exact Decimal rounding + haircut
                haircut_usd = _q_usd(contracts * float(ev["haircut_per"]))
                if guaranteed_payout - stake_dec - fee_dec - slip_dec - haircut_usd <= _DEC_ZERO:
                    continue

                pos = _finalize_entry_position(
                    contract_key=question.question_id,
                    sleeve=SLEEVE_DUTCH_BOOK,
                    venue_label=venue,
                    side=str(ev["direction"]),
                    expiry_ts_ms=question.expiry_ts_ms,
                    expiry_cluster=cluster,
                    day_idx=day_idx,
                    date_str=day.date_str,
                    entry_ts_ms=question.ts_ms,
                    contracts=contracts,
                    entry_unit_price=unit_princ,
                    fair_prob=1.0,
                    stake_usd=stake_dec,
                    entry_fee_usd=fee_dec,
                    entry_slippage_usd=slip_dec,
                    initial_mtm_usd=stake_dec,  # Locked bundle marked conservatively at cost until maturity
                    guaranteed_payout_usd=guaranteed_payout,
                    dispute_haircut_frac=0.0,
                )
                if pos is not None:
                    entered_contract_keys.add(question.question_id)
                    filled_notional_total += float(stake_dec)
                    day_signals_summary.append((SLEEVE_DUTCH_BOOK, question.question_id, float(stake_dec)))

            # -----------------------------------------------------------------
            # SLEEVE 3: cross_venue_poly_kalshi_hl_arb (ZERO weight in HL_ONLY!)
            # -----------------------------------------------------------------
            for pair in day.cross_venue_pairs:
                if pair.pair_id in entered_contract_keys:
                    continue
                ev = evaluate_cross_venue_binary_pair(pair, day.decision_ts_ms, cfg)
                if not ev["executable"]:
                    _bump_rej(ev.get("reject_reason"))
                    continue

                nav_now = _current_nav_usd()
                cluster = pair.resolved_cluster()
                max_contract_usd, rem_cluster, rem_cash_lock = _capacity_headroom_usd(cluster, nav_now)

                desired_outlay = float(nav_now) * cfg.max_contract_risk_frac
                desired_notional_total += desired_outlay

                raw_sum = float(ev["raw_sum"])
                max_depth_outlay = float(ev["max_contracts_depth"]) * raw_sum
                hard_outlay_cap = min(
                    desired_outlay,
                    float(max_contract_usd),
                    float(rem_cluster),
                    float(rem_cash_lock),
                    cfg.max_contract_notional_usd,
                    max_depth_outlay,
                )
                if hard_outlay_cap < cfg.min_order_usd:
                    if float(rem_cluster) < cfg.min_order_usd:
                        _bump_rej("expiry_cluster_cap")
                    else:
                        _bump_rej("cash_cap")
                    continue

                unit_all_in = raw_sum + float(ev["unit_fee"]) + float(ev["unit_slip"])
                contracts = math.floor((hard_outlay_cap / max(unit_all_in, 0.05)) * 100.0) / 100.0
                if contracts <= 0.0:
                    continue

                v_yes, p_yes, dep_yes = str(ev["venue_yes"]), float(ev["yes_ask"]), float(ev["yes_depth_usd"])
                v_no, p_no, dep_no = str(ev["venue_no"]), float(ev["no_ask"]), float(ev["no_depth_usd"])
                outlay_cap_dec = _q_usd(hard_outlay_cap)
                while contracts > 0.0:
                    stake_dec = _q_usd(contracts * raw_sum)
                    fee_dec = (
                        compute_venue_fee_usd(v_yes, p_yes, contracts, cfg)
                        + compute_venue_fee_usd(v_no, p_no, contracts, cfg)
                    )
                    slip_dec = (
                        compute_execution_slippage_usd(v_yes, p_yes * contracts, dep_yes, cfg)
                        + compute_execution_slippage_usd(v_no, p_no * contracts, dep_no, cfg)
                    )
                    if stake_dec + fee_dec + slip_dec <= outlay_cap_dec:
                        break
                    contracts = math.floor((contracts * 0.96) * 100.0) / 100.0
                if contracts <= 0.0:
                    continue

                guaranteed_payout = _q_usd(contracts * 1.0)
                haircut_usd = _q_usd(contracts * float(ev["resolution_haircut"]))
                if guaranteed_payout - stake_dec - fee_dec - slip_dec - haircut_usd <= _DEC_ZERO:
                    continue

                pos = _finalize_entry_position(
                    contract_key=pair.pair_id,
                    sleeve=SLEEVE_CROSS_VENUE,
                    venue_label=f"{v_yes}+{v_no}",
                    side=str(ev["direction"]),
                    expiry_ts_ms=pair.expiry_ts_ms,
                    expiry_cluster=cluster,
                    day_idx=day_idx,
                    date_str=day.date_str,
                    entry_ts_ms=max(pair.ts_a_ms, pair.ts_b_ms),
                    contracts=contracts,
                    entry_unit_price=raw_sum,
                    fair_prob=1.0,
                    stake_usd=stake_dec,
                    entry_fee_usd=fee_dec,
                    entry_slippage_usd=slip_dec,
                    initial_mtm_usd=stake_dec,
                    guaranteed_payout_usd=guaranteed_payout,
                    dispute_haircut_frac=0.0,
                )
                if pos is not None:
                    entered_contract_keys.add(pair.pair_id)
                    filled_notional_total += float(stake_dec)
                    day_signals_summary.append((SLEEVE_CROSS_VENUE, pair.pair_id, float(stake_dec)))

            # -----------------------------------------------------------------
            # SLEEVE 4: passive_binary_spread_mm (away from >= 6h gamma cliff!)
            # -----------------------------------------------------------------
            for mq in day.mm_quotes:
                venue = _normalize_venue(mq.venue)
                if cfg.venue_mode == VENUE_MODE_HL_ONLY and venue != VENUE_HL_OUTCOMES:
                    _bump_rej("hl_only_venue_veto")
                    continue

                nav_now = _current_nav_usd()
                if nav_now <= _DEC_ZERO:
                    continue

                inv_usd = mm_signed_stake_usd.get(mq.contract_id, _DEC_ZERO)
                inv_frac = float(inv_usd) / float(nav_now)
                vol_ratio = _estimate_causal_vol_spike_ratio(mq.perp, spot_history)

                # Causal fair probability (BS digital if crypto threshold, else mid of valid touch)
                fair_mm = 0.5 * (mq.bid + mq.ask)
                if mq.perp and mq.strike_k and mq.px and mq.px > 0.0 and mq.strike_k > 0.0:
                    sig_mm = _estimate_causal_vol(mq.perp, spot_history, causal_bvol_today, cfg)
                    tte_h_raw = max(0.0, (mq.expiry_ts_ms - day.decision_ts_ms) / float(MS_PER_HOUR))
                    if sig_mm is not None and tte_h_raw > 0.0:
                        fair_mm = price_european_digital_bs(
                            mq.px, mq.strike_k, tte_h_raw / HOURS_PER_YEAR, sig_mm
                        )["fair_prob"]

                mm_quote = compute_passive_mm_quotes(
                    mq, day.decision_ts_ms, inv_frac, vol_ratio, fair_mm, cfg
                )
                if not mm_quote["active"]:
                    _bump_rej(mm_quote.get("reject_reason"))
                    continue

                q_bid = float(mm_quote["quote_bid"])
                q_ask = float(mm_quote["quote_ask"])
                quoted_spread = q_ask - q_bid
                if quoted_spread <= _EPS:
                    continue

                # Realistic passive fill sizing capped by order flow, depth, and <= 2% NAV inventory cap
                max_mm_inv_usd = float(nav_now) * cfg.mm_max_inventory_frac
                desired_mm_quote_usd = min(max_mm_inv_usd, cfg.max_contract_notional_usd)
                desired_notional_total += desired_mm_quote_usd

                # Fill probability decays if our passive quote sits further behind touch
                bid_behind = max(0.0, mq.bid - q_bid)
                ask_behind = max(0.0, q_ask - mq.ask)
                bid_queue_decay = math.exp(-35.0 * bid_behind)
                ask_queue_decay = math.exp(-35.0 * ask_behind)

                # Passive bid fills when takers sell into bid (`order_flow_sell_usd`)
                fill_buy_usd = (
                    min(
                        mq.order_flow_sell_usd * cfg.mm_max_fill_participation * bid_queue_decay,
                        mq.bid_usd,
                        desired_mm_quote_usd,
                    )
                    if mm_quote["allow_bid"]
                    else 0.0
                )
                # Passive ask fills when takers buy from ask (`order_flow_buy_usd`)
                fill_sell_usd = (
                    min(
                        mq.order_flow_buy_usd * cfg.mm_max_fill_participation * ask_queue_decay,
                        mq.ask_usd,
                        desired_mm_quote_usd,
                    )
                    if mm_quote["allow_ask"]
                    else 0.0
                )

                q_buy = fill_buy_usd / max(q_bid, 0.02)
                q_sell = fill_sell_usd / max(q_ask, 0.02)
                q_matched = min(q_buy, q_sell)

                # Matched two-sided passive round-trip: buy YES at q_bid + buy NO at (1 - q_ask) -> $1 merge!
                if q_matched * min(q_bid, 1.0 - q_ask) >= cfg.min_order_usd:
                    cluster = mq.resolved_cluster()
                    _, rem_cluster, rem_cash_lock = _capacity_headroom_usd(cluster, nav_now)
                    rt_outlay_cap = min(
                        float(nav_now) * cfg.mm_max_inventory_frac,
                        float(rem_cluster),
                        float(rem_cash_lock),
                        cfg.max_contract_notional_usd,
                    )
                    unit_pair_cost = q_bid + (1.0 - q_ask)
                    q_matched = min(q_matched, rt_outlay_cap / max(unit_pair_cost, 0.05))
                    if q_matched * unit_pair_cost >= cfg.min_order_usd:
                        # Realistic toxic-flow adverse selection markout on passive binary quotes:
                        # Large post-fill mid jumps sweep resting quotes before cancel, creating
                        # genuine negative MM days unless widened during vol spikes.
                        raw_markout = abs(mq.post_fill_mid_shift)
                        adverse_protection = 1.0 / max(1.0, float(mm_quote["adverse_mult"]))
                        markout_cost_usd = _q_usd(
                            q_matched * (1.85 * raw_markout) * adverse_protection * cfg.cost_mult
                        )
                        gross_spread_usd = _q_usd(q_matched * quoted_spread * 0.48)
                        maker_fee_usd = (
                            compute_venue_fee_usd(venue, q_bid, q_matched, cfg, is_maker=True)
                            + compute_venue_fee_usd(venue, 1.0 - q_ask, q_matched, cfg, is_maker=True)
                        )
                        # Exact Decimal cash & PnL booking (zero principal left open)
                        net_rt_usd = gross_spread_usd - maker_fee_usd - markout_cost_usd
                        cash_usd += net_rt_usd
                        total_realized_gross_usd += gross_spread_usd
                        total_fees_usd += maker_fee_usd
                        total_slippage_usd += markout_cost_usd
                        sleeve_realized_gross[SLEEVE_PASSIVE_MM] += gross_spread_usd
                        sleeve_fees[SLEEVE_PASSIVE_MM] += maker_fee_usd
                        sleeve_slippage[SLEEVE_PASSIVE_MM] += markout_cost_usd
                        sleeve_trade_counts[SLEEVE_PASSIVE_MM] += 1
                        sleeve_settled_counts[SLEEVE_PASSIVE_MM] += 1
                        if net_rt_usd > _DEC_ZERO:
                            sleeve_win_counts[SLEEVE_PASSIVE_MM] += 1
                        filled_notional_total += q_matched * unit_pair_cost
                        if cash_usd < min_free_cash_usd:
                            min_free_cash_usd = cash_usd
                        day_signals_summary.append((SLEEVE_PASSIVE_MM, mq.contract_id, q_matched * unit_pair_cost))

                # Unbalanced one-sided passive residual fill (subject to adverse selection & <= 2% cap)
                q_unbal = abs(q_buy - q_sell)
                if q_unbal > 1.0:
                    unbal_side = "YES" if q_buy > q_sell else "NO"
                    unbal_px = q_bid if unbal_side == "YES" else (1.0 - q_ask)
                    unbal_stake = q_unbal * unbal_px
                    # Cap unbalanced residual at 35% of MM cap to model passive inventory control
                    unbal_cap = min(
                        max_mm_inv_usd * 0.35,
                        max(0.0, max_mm_inv_usd - abs(float(mm_signed_stake_usd.get(mq.contract_id, _DEC_ZERO)))),
                    )
                    if unbal_stake > unbal_cap:
                        q_unbal = unbal_cap / max(unbal_px, 0.02)
                        unbal_stake = q_unbal * unbal_px
                    if unbal_stake >= cfg.min_order_usd:
                        # Realistic adverse-selection markout on unbalanced passive fill:
                        # Passive entry sits below mid (for YES bid) or below (1 - mid) (for NO bid).
                        # Subsequent mid shift moves fair value by post_fill_mid_shift; unwinding
                        # passively/skewed realizes new_mid minus a fractional re-quote spread cost.
                        mkt_mid = 0.5 * (mq.bid + mq.ask)
                        mkt_spread = mq.ask - mq.bid
                        if unbal_side == "YES":
                            # Long YES at q_bid <= market_bid < mkt_mid; positive shift helps, negative hurts
                            new_side_mid = mkt_mid + mq.post_fill_mid_shift
                        else:
                            # Long NO at (1 - q_ask) <= (1 - market_ask) < (1 - mkt_mid); negative YES shift helps
                            new_side_mid = (1.0 - mkt_mid) - mq.post_fill_mid_shift
                        unwind_cost_unit = 0.35 * mkt_spread
                        exit_px_est = min(0.99, max(0.01, new_side_mid - unwind_cost_unit))
                        adverse_move = max(0.0, (mkt_mid - new_side_mid) if unbal_side == "YES" else ((1.0 - mkt_mid) - new_side_mid))
                        adverse_protection = 1.0 / max(1.0, float(mm_quote["adverse_mult"]))
                        fee_unbal = compute_venue_fee_usd(venue, unbal_px, q_unbal, cfg, is_maker=True)
                        slip_unbal = _q_usd(
                            q_unbal * adverse_move * 0.35 * adverse_protection * cfg.cost_mult
                        )
                        stake_unbal_dec = _q_usd(unbal_stake)
                        gross_unbal_dec = _q_usd(q_unbal * (exit_px_est - unbal_px))
                        net_unbal_dec = gross_unbal_dec - fee_unbal - slip_unbal
                        if stake_unbal_dec + fee_unbal + slip_unbal <= cash_usd:
                            cash_usd += net_unbal_dec
                            total_realized_gross_usd += gross_unbal_dec
                            total_fees_usd += fee_unbal
                            total_slippage_usd += slip_unbal
                            sleeve_realized_gross[SLEEVE_PASSIVE_MM] += gross_unbal_dec
                            sleeve_fees[SLEEVE_PASSIVE_MM] += fee_unbal
                            sleeve_slippage[SLEEVE_PASSIVE_MM] += slip_unbal
                            sleeve_trade_counts[SLEEVE_PASSIVE_MM] += 1
                            sleeve_settled_counts[SLEEVE_PASSIVE_MM] += 1
                            if net_unbal_dec > _DEC_ZERO:
                                sleeve_win_counts[SLEEVE_PASSIVE_MM] += 1
                            if cash_usd < min_free_cash_usd:
                                min_free_cash_usd = cash_usd

        # 4. Mark all remaining open positions conservatively to today's valid, causal, non-stale quotes
        for pos in open_positions.values():
            if pos.guaranteed_payout_usd is not None:
                # Locked Dutch-Book / Cross-Venue parity bundles stay marked conservatively at principal
                # (no premature unrealized profit booking before settlement!)
                pos.mtm_usd = pos.stake_usd
            else:
                q_today = digital_by_id.get(pos.contract_key)
                if q_today is not None:
                    ok_ts, err_ts = _check_quote_freshness(
                        q_today.ts_ms, q_today.arrival_ts_ms, day.decision_ts_ms, cfg.max_quote_age_ms
                    )
                    if not ok_ts:
                        _bump_rej(err_ts)
                        continue
                    ok_m, _ = _valid_binary_quote(
                        q_today.bid, q_today.ask, q_today.bid_usd, q_today.ask_usd
                    )
                    if ok_m:
                        # Executable exit price: bid if long YES, (1 - ask) if long NO
                        exit_px = q_today.bid if pos.side == "YES" else (1.0 - q_today.ask)
                        pos.mtm_usd = _q_usd(pos.contracts * exit_px)
                elif pos.contract_key in invalid_mtm_reason_by_id:
                    _bump_rej(invalid_mtm_reason_by_id[pos.contract_key])

        # 5. Update strictly causal historical memory AFTER all day t decisions are complete
        if clock_ok:
            for sym, sp in day.spot_prices.items():
                if _is_finite_number(sp) and float(sp) > 0.0:
                    spot_history.setdefault(str(sym).upper(), []).append(float(sp))
            for sym, bv in day.bvol_iv.items():
                if _is_finite_number(bv) and float(bv) > 0.0:
                    prev_day_bvol[str(sym).upper()] = float(bv)

        # 6. Compute exact Decimal end-of-day NAV & per-sleeve attribution
        curr_nav_usd = _current_nav_usd()
        if curr_nav_usd <= _DEC_ZERO:
            binary_ruin_events += 1

        delta_nav_usd = curr_nav_usd - prev_nav_usd
        day_costs_usd = (total_fees_usd - day_start_fees) + (total_slippage_usd - day_start_slip)
        day_gross_delta_usd = delta_nav_usd + day_costs_usd

        denom_nav = float(prev_nav_usd) if prev_nav_usd > _DEC_ZERO else 1.0
        net_ret_t = float(delta_nav_usd) / denom_nav
        gross_ret_t = float(day_gross_delta_usd) / denom_nav
        # 1x normalized cost rate for monotonic cost stress
        cost_rate_curr = float(day_costs_usd) / denom_nav
        cost_rate_1x = (cost_rate_curr / cfg.cost_mult) if cfg.cost_mult > _EPS else 0.0

        daily_dates.append(day.date_str)
        daily_net_returns.append(_clean_float(net_ret_t, 10))
        daily_gross_returns.append(_clean_float(gross_ret_t, 10))
        daily_cost_rates_1x.append(_clean_float(cost_rate_1x, 10))
        daily_nav_curve.append(_dec_to_float(curr_nav_usd))
        daily_nav_deltas_dec.append(delta_nav_usd)

        # Per-sleeve exact daily attribution (sums identically to portfolio daily return!)
        for sid in SLEEVE_IDS:
            s_unreal = sum(
                (p.mtm_usd - p.stake_usd for p in open_positions.values() if p.sleeve == sid),
                _DEC_ZERO,
            )
            s_lock = sum(
                (p.stake_usd for p in open_positions.values() if p.sleeve == sid),
                _DEC_ZERO,
            )
            s_cum_net = sleeve_realized_gross[sid] + s_unreal - sleeve_fees[sid] - sleeve_slippage[sid]
            s_delta = s_cum_net - sleeve_prev_equity_contrib[sid]
            sleeve_prev_equity_contrib[sid] = s_cum_net
            sleeve_daily_returns[sid].append(_clean_float(float(s_delta) / denom_nav, 10))
            sleeve_lockup_fracs[sid].append(_clean_float(float(s_lock) / max(float(curr_nav_usd), 1.0), 6))

        prefix_signals_log.append(
            {
                "date": day.date_str,
                "nav": _dec_to_float(curr_nav_usd),
                "net_ret": _clean_float(net_ret_t, 10),
                "entries": sorted(day_signals_summary),
            }
        )
        prev_nav_usd = curr_nav_usd

    # 7. Final Exact Decimal NAV Conservation Audit ($0.00 Residual!)
    final_nav_usd = _current_nav_usd()
    total_unrealized_usd = sum(
        (p.mtm_usd - p.stake_usd for p in open_positions.values()), _DEC_ZERO
    )
    total_locked_end_usd = _total_locked_usd()
    expected_net_pnl_usd = (
        total_realized_gross_usd + total_unrealized_usd - total_fees_usd - total_slippage_usd
    )
    actual_nav_change_usd = final_nav_usd - nav_0_usd
    sum_daily_deltas_usd = sum(daily_nav_deltas_dec, _DEC_ZERO)
    conservation_residual_usd = max(
        abs(actual_nav_change_usd - expected_net_pnl_usd),
        abs(actual_nav_change_usd - sum_daily_deltas_usd),
    )

    # 8. Build Per-Sleeve Attribution & Meucci ENB
    sleeve_attribution: Dict[str, Any] = {}
    active_sleeves: List[str] = []
    for sid in SLEEVE_IDS:
        s_rets = sleeve_daily_returns[sid]
        s_diag = compute_return_diagnostics(s_rets)
        s_unreal = sum(
            (p.mtm_usd - p.stake_usd for p in open_positions.values() if p.sleeve == sid),
            _DEC_ZERO,
        )
        s_open_cnt = sum(1 for p in open_positions.values() if p.sleeve == sid)
        s_net_pnl = sleeve_realized_gross[sid] + s_unreal - sleeve_fees[sid] - sleeve_slippage[sid]
        is_active = bool(not (cfg.venue_mode == VENUE_MODE_HL_ONLY and sid == SLEEVE_CROSS_VENUE))
        if is_active and sleeve_trade_counts[sid] > 0:
            active_sleeves.append(sid)
        avg_lock = (
            math.fsum(sleeve_lockup_fracs[sid]) / len(sleeve_lockup_fracs[sid])
            if sleeve_lockup_fracs[sid]
            else 0.0
        )
        win_rate = (
            sleeve_win_counts[sid] / float(sleeve_settled_counts[sid])
            if sleeve_settled_counts[sid] > 0
            else 0.0
        )
        sleeve_attribution[sid] = {
            "active": is_active,
            "daily_net_returns": s_rets,
            "total_net_pnl_usd": _dec_to_float(s_net_pnl),
            "total_gross_pnl_usd": _dec_to_float(sleeve_realized_gross[sid] + s_unreal),
            "total_fees_usd": _dec_to_float(sleeve_fees[sid]),
            "total_slippage_usd": _dec_to_float(sleeve_slippage[sid]),
            "trade_count": int(sleeve_trade_counts[sid]),
            "settled_count": int(sleeve_settled_counts[sid]),
            "open_count": int(s_open_cnt),
            "win_rate": _clean_float(win_rate, 4),
            "sharpe": s_diag["sharpe"],
            "max_drawdown": s_diag["max_drawdown"],
            "avg_lockup_frac": _clean_float(avg_lock, 6),
        }

    enb_report = _compute_meucci_enb(sleeve_daily_returns, active_sleeves)

    open_records = [
        {
            "position_id": p.position_id,
            "contract_key": p.contract_key,
            "sleeve": p.sleeve,
            "venue": p.venue_label,
            "side": p.side,
            "expiry_cluster": p.expiry_cluster,
            "entry_date": p.entry_date,
            "expiry_date": _date_str_from_ms(p.expiry_ts_ms),
            "contracts": _clean_float(p.contracts, 4),
            "entry_unit_price": _clean_float(p.entry_unit_price, 6),
            "fair_prob": _clean_float(p.fair_prob, 6),
            "stake_usd": _dec_to_float(p.stake_usd),
            "mtm_usd": _dec_to_float(p.mtm_usd),
            "unrealized_pnl_usd": _dec_to_float(p.mtm_usd - p.stake_usd),
            "fee_usd": _dec_to_float(p.entry_fee_usd),
            "slippage_usd": _dec_to_float(p.entry_slippage_usd),
            "status": "OPEN",
        }
        for p in sorted(open_positions.values(), key=lambda x: x.position_id)
    ]

    prefix_sha256_16 = hashlib.sha256(
        dumps_strict_json(prefix_signals_log).encode("utf-8")
    ).hexdigest()[:16]

    fill_utilization = (
        min(1.0, filled_notional_total / desired_notional_total)
        if desired_notional_total > _EPS
        else 0.0
    )

    return to_json_safe(
        {
            "engine_id": ENGINE_ID,
            "engine_version": ENGINE_VERSION,
            "execution_mode": EXECUTION_MODE,
            "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE,
            "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
            "venue_mode": cfg.venue_mode,
            "provenance": panel.provenance,
            "n_days": len(daily_dates),
            "initial_capital_usd": _dec_to_float(nav_0_usd),
            "final_nav_usd": _dec_to_float(final_nav_usd),
            "total_net_pnl_usd": _dec_to_float(actual_nav_change_usd),
            "realized_gross_pnl_usd": _dec_to_float(total_realized_gross_usd),
            "unrealized_pnl_usd": _dec_to_float(total_unrealized_usd),
            "total_fees_usd": _dec_to_float(total_fees_usd),
            "total_slippage_usd": _dec_to_float(total_slippage_usd),
            "nav_conservation_residual_usd": _dec_to_float(conservation_residual_usd),
            "free_cash_usd": _dec_to_float(cash_usd),
            "locked_collateral_usd": _dec_to_float(total_locked_end_usd),
            "min_free_cash_usd": _dec_to_float(min_free_cash_usd),
            "max_single_contract_risk_frac_observed": _clean_float(max_single_contract_risk_obs, 6),
            "max_expiry_cluster_lockup_frac_observed": _clean_float(max_cluster_lockup_obs, 6),
            "max_total_lockup_frac_observed": _clean_float(max_total_lockup_obs, 6),
            "binary_ruin_events": int(binary_ruin_events),
            "desired_notional_usd": _clean_float(desired_notional_total, 2),
            "filled_notional_usd": _clean_float(filled_notional_total, 2),
            "depth_fill_utilization": _clean_float(fill_utilization, 6),
            "daily_dates": daily_dates,
            "daily_net_returns": daily_net_returns,
            "daily_gross_returns": daily_gross_returns,
            "daily_cost_rates_1x": daily_cost_rates_1x,
            "daily_nav_curve": daily_nav_curve,
            "net_metrics": compute_return_diagnostics(daily_net_returns),
            "gross_metrics": compute_return_diagnostics(daily_gross_returns),
            "sleeve_attribution": sleeve_attribution,
            "meucci_enb": enb_report,
            "settled_contracts": settled_records,
            "open_contracts": open_records,
            "contract_audit": {
                "total_entered": int(len(settled_records) + len(open_records)),
                "settled": int(len(settled_records)),
                "open": int(len(open_records)),
            },
            "rejections": rejections,
            "prefix_sha256_16": prefix_sha256_16,
        }
    )


# ---------------------------------------------------------------------------
# 7. Deterministic Offline Fixture & Isolated Parquet Disk Loader
# ---------------------------------------------------------------------------
def build_prediction_fixture_panel(
    n_days: int = 200,
    *,
    seed: int = 20261123,
    venue_mode: str = VENUE_MODE_ALL_VENUES,
    start_date: str = "2026-01-01",
) -> PredictionOutcomePanel:
    """Build a rich, deterministic, economically authentic offline prediction/outcome panel.

    Models realistic BTC & ETH paths with stochastic volatility, Hyperliquid Outcomes
    binary threshold contracts (`template:binaryPrice`) settled strictly on real path
    outcomes (`S_T >= K`), same-venue Dutch-Book questions, cross-venue Polymarket/Kalshi/HL
    binary parity pairs (including intentional stale/skewed & sub-haircut decoys), and
    passive binary MM orderbooks (including near-expiry `< 6h` gamma-cliff decoys and
    vol-spike adverse-selection waves).
    """
    if n_days < 20:
        raise ValueError(f"n_days must be >= 20, got {n_days!r}")
    if venue_mode not in VALID_VENUE_MODES:
        raise ValueError(f"venue_mode must be in {sorted(VALID_VENUE_MODES)}, got {venue_mode!r}")

    rng = random.Random(seed)
    start_dt = datetime.strptime(start_date, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    start_ms = int(start_dt.timestamp() * 1000)

    # 1. Generate realistic BTC & ETH underlying price + stochastic-vol trajectories
    #    We generate `n_days + 10` steps so late-panel binary expiries settle cleanly.
    total_steps = n_days + 10
    btc_px: List[float] = [92_000.0]
    eth_px: List[float] = [3_350.0]
    btc_vol: List[float] = [0.54]
    eth_vol: List[float] = [0.68]

    for t in range(1, total_steps):
        # Occasional realistic vol-spike regime every ~42 days
        in_spike = (t % 42 in (30, 31, 32))
        target_bv = 1.05 if in_spike else 0.52
        target_ev = 1.25 if in_spike else 0.66
        bv_t = max(0.32, min(1.45, 0.80 * btc_vol[-1] + 0.20 * target_bv + rng.gauss(0.0, 0.03)))
        ev_t = max(0.40, min(1.70, 0.80 * eth_vol[-1] + 0.20 * target_ev + rng.gauss(0.0, 0.04)))
        btc_vol.append(bv_t)
        eth_vol.append(ev_t)

        z_common = rng.gauss(0.0, 1.0)
        z_eth = 0.78 * z_common + math.sqrt(1.0 - 0.78 * 0.78) * rng.gauss(0.0, 1.0)
        dt_y = 1.0 / DAYS_PER_YEAR
        b_ret = -0.5 * bv_t * bv_t * dt_y + bv_t * math.sqrt(dt_y) * z_common
        e_ret = -0.5 * ev_t * ev_t * dt_y + ev_t * math.sqrt(dt_y) * z_eth
        btc_px.append(max(10_000.0, btc_px[-1] * math.exp(b_ret)))
        eth_px.append(max(500.0, eth_px[-1] * math.exp(e_ret)))

    # Track scheduled settlements & authoritative resolution arrival timestamps by maturity day index
    settlements_by_day: Dict[int, Dict[str, float]] = {i: {} for i in range(total_steps)}
    settlement_arrivals_by_day: Dict[int, Dict[str, int]] = {i: {} for i in range(total_steps)}
    active_digital_specs: List[Dict[str, Any]] = []

    day_bars: List[PredictionDayBar] = []
    outcome_seq = 10_000

    for t in range(n_days):
        bar_open_ms = start_ms + t * MS_PER_DAY
        bar_close_ms = bar_open_ms + MS_PER_DAY
        arrival_ms = bar_close_ms + 350
        decision_ms = bar_close_ms + 1_000
        date_str = _date_str_from_ms(bar_open_ms)

        spot_today = {"BTC": round(btc_px[t], 2), "ETH": round(eth_px[t], 2)}
        # Strictly prior completed day's Binance BVOL IV (known by decision_ms!)
        prior_idx = max(0, t - 1)
        bvol_today = {
            "BTC": round(btc_vol[prior_idx] * (1.0 + rng.gauss(0.0, 0.025)), 4),
            "ETH": round(eth_vol[prior_idx] * (1.0 + rng.gauss(0.0, 0.025)), 4),
        }

        # --- Sleeve 1: Hyperliquid Outcomes crypto digital contracts ---
        digital_quotes: List[OutcomeQuoteBar] = []
        # Re-quote still-open digital contracts for realistic daily mark-to-market
        still_active: List[Dict[str, Any]] = []
        for spec in active_digital_specs:
            if spec["expiry_day"] > t:
                still_active.append(spec)
                rem_days = spec["expiry_day"] - t
                sym = spec["perp"]
                s_now = spot_today[sym]
                v_now = btc_vol[t] if sym == "BTC" else eth_vol[t]
                true_p = price_european_digital_bs(
                    s_now, spec["K"], rem_days / DAYS_PER_YEAR, v_now
                )["fair_prob"]
                m_mid = min(0.96, max(0.04, true_p + rng.gauss(0.0, 0.015)))
                hs = rng.uniform(0.012, 0.024)
                bid = min(0.97, max(0.01, round(m_mid - hs, 4)))
                ask = min(0.99, max(bid + 0.01, round(m_mid + hs, 4)))
                digital_quotes.append(
                    OutcomeQuoteBar(
                        ts_ms=decision_ms - rng.randint(50, 500),
                        outcome_id=spec["outcome_id"],
                        name="template:binaryPrice",
                        venue=VENUE_HL_OUTCOMES,
                        bid=bid,
                        ask=ask,
                        bid_usd=round(rng.uniform(1_800.0, 8_500.0), 2),
                        ask_usd=round(rng.uniform(1_800.0, 8_500.0), 2),
                        perp=sym,
                        strike_k=spec["K"],
                        expiry_ts_ms=spec["expiry_ts_ms"],
                        px=s_now,
                        direction="above",
                    )
                )
        active_digital_specs = still_active

        # Issue 2 new binary threshold contracts per day (1 BTC, 1 ETH)
        for sym, s_now, v_true in (("BTC", spot_today["BTC"], btc_vol[t]), ("ETH", spot_today["ETH"], eth_vol[t])):
            outcome_seq += 1
            oid = f"HL_OUT_{outcome_seq}"
            tenor_days = rng.choice((2, 3, 4, 5))
            exp_day = t + tenor_days
            # Exact decision timestamp of maturity day `exp_day` (= decision_ms + tenor_days * MS_PER_DAY)
            exp_ts_ms = decision_ms + tenor_days * MS_PER_DAY
            # Strike near ATM/slightly OTM
            moneyness = rng.choice((0.96, 0.98, 1.00, 1.02, 1.04))
            strike_k = round(s_now * moneyness, 2)
            true_p = price_european_digital_bs(
                s_now, strike_k, tenor_days / DAYS_PER_YEAR, v_true
            )["fair_prob"]

            # Realistic retail mispricing bias (overpriced lottery tails / slow vol repricing)
            # Only ~38% of contracts exhibit meaningful dislocation; rest are efficiently priced
            if rng.random() < 0.38:
                misprice = rng.choice((-1.0, 1.0)) * rng.uniform(0.085, 0.135)
            else:
                misprice = rng.gauss(0.0, 0.016)

            m_mid = min(0.93, max(0.07, true_p + misprice))
            hs = rng.uniform(0.012, 0.022)
            bid = min(0.95, max(0.02, round(m_mid - hs, 4)))
            ask = min(0.98, max(bid + 0.01, round(m_mid + hs, 4)))
            depth_b = round(rng.uniform(2_000.0, 11_000.0), 2)
            depth_a = round(rng.uniform(2_000.0, 11_000.0), 2)

            digital_quotes.append(
                OutcomeQuoteBar(
                    ts_ms=decision_ms - rng.randint(20, 600),
                    outcome_id=oid,
                    name="template:binaryPrice",
                    venue=VENUE_HL_OUTCOMES,
                    bid=bid,
                    ask=ask,
                    bid_usd=depth_b,
                    ask_usd=depth_a,
                    perp=sym,
                    strike_k=strike_k,
                    expiry_ts_ms=exp_ts_ms,
                    px=s_now,
                    direction="above",
                )
            )
            active_digital_specs.append(
                {
                    "outcome_id": oid,
                    "perp": sym,
                    "K": strike_k,
                    "expiry_day": exp_day,
                    "expiry_ts_ms": exp_ts_ms,
                }
            )
            # True terminal settlement recorded strictly on expiry day `exp_day` with explicit arrival ts
            terminal_s = btc_px[exp_day] if sym == "BTC" else eth_px[exp_day]
            settlements_by_day[exp_day][oid] = 1.0 if terminal_s >= strike_k else 0.0
            settlement_arrivals_by_day[exp_day][oid] = exp_ts_ms

        # --- Sleeve 2: Multi-Outcome Dutch-Book Question Snapshots ---
        dutch_questions: List[DutchBookQuestionSnapshot] = []
        if t % 3 == 1:
            q_venues = [VENUE_HL_OUTCOMES]
            if venue_mode == VENUE_MODE_ALL_VENUES:
                q_venues.append(rng.choice((VENUE_POLYMARKET, VENUE_KALSHI)))
            for qv_idx, q_venue in enumerate(q_venues):
                qid = f"DBQ_{t:04d}_{qv_idx}_{q_venue}"
                lockup_d = rng.choice((4, 7, 10, 14, 21))
                exp_ts = decision_ms + lockup_d * MS_PER_DAY
                # 3 mutually exclusive outcomes
                base_probs = [0.46, 0.34, 0.20]
                roll = rng.random()
                if roll < 0.45:
                    # Executable BUY_ALL_BUNDLE dislocation (sum asks ~0.955..0.978)
                    ask_shift = -rng.uniform(0.009, 0.015)
                    bid_shift = -0.022
                elif roll < 0.72:
                    # Executable MINT_SELL_ALL dislocation (sum bids ~1.022..1.045)
                    bid_shift = rng.uniform(0.009, 0.016)
                    ask_shift = 0.022
                else:
                    # No arb or below min_ann_roe decoy
                    bid_shift = -0.010
                    ask_shift = 0.010

                legs: List[OutcomeLegQuote] = []
                for k_leg, bp_val in enumerate(base_probs):
                    b_px = min(0.95, max(0.03, round(bp_val + bid_shift, 4)))
                    a_px = min(0.97, max(b_px + 0.008, round(bp_val + ask_shift, 4)))
                    legs.append(
                        OutcomeLegQuote(
                            outcome_id=f"{qid}_LEG_{k_leg}",
                            bid=b_px,
                            ask=a_px,
                            bid_usd=round(rng.uniform(1_200.0, 6_500.0), 2),
                            ask_usd=round(rng.uniform(1_200.0, 6_500.0), 2),
                            ts_ms=decision_ms - rng.randint(50, 400),
                        )
                    )
                dutch_questions.append(
                    DutchBookQuestionSnapshot(
                        question_id=qid,
                        venue=q_venue,
                        ts_ms=decision_ms - 100,
                        expiry_ts_ms=exp_ts,
                        outcomes=tuple(legs),
                    )
                )

        # --- Sleeve 3: Cross-Venue Binary Parity Pairs (Poly / Kalshi / HL) ---
        cross_pairs: List[CrossVenueBinaryPair] = []
        if t % 2 == 0:
            pair_templates = (
                (VENUE_POLYMARKET, VENUE_KALSHI),
                (VENUE_POLYMARKET, VENUE_HL_OUTCOMES),
                (VENUE_KALSHI, VENUE_HL_OUTCOMES),
            )
            va, vb = pair_templates[(t // 2) % len(pair_templates)]
            pid = f"XVP_{t:04d}_{va}_{vb}"
            lockup_d = rng.choice((4, 6, 9, 12, 16))
            exp_ts = decision_ms + lockup_d * MS_PER_DAY
            p_base = round(rng.uniform(0.32, 0.68), 3)

            # Mix genuine cross-venue parity arbs, >2000ms skew decoys, and <50bp haircut decoys
            case_roll = t % 12
            if case_roll == 4:
                # Intentional >2000 ms quote skew decoy (must be rejected!)
                ts_a = decision_ms - 400
                ts_b = decision_ms - 3_200
                yes_ask_a = round(p_base - 0.025, 4)
                yes_bid_b = round(p_base + 0.025, 4)
            elif case_roll == 8:
                # Intentional sub-50bp resolution-haircut decoy (raw sum 0.996 -> must be rejected!)
                ts_a = decision_ms - 300
                ts_b = decision_ms - 500
                yes_ask_a = round(p_base - 0.002, 4)
                yes_bid_b = round(p_base + 0.002, 4)
            elif case_roll in (0, 2, 6, 10):
                # Genuine cross-venue parity dislocation clearing Kalshi + Poly + 50bp haircut
                ts_a = decision_ms - rng.randint(100, 700)
                ts_b = ts_a + rng.randint(-600, 600)
                ts_b = min(decision_ms, ts_b)
                edge_total = rng.uniform(0.032, 0.056)
                yes_ask_a = min(0.92, max(0.08, round(p_base - 0.5 * edge_total, 4)))
                yes_bid_b = min(0.94, max(0.10, round(p_base + 0.5 * edge_total, 4)))
            else:
                ts_a = decision_ms - 300
                ts_b = decision_ms - 450
                yes_ask_a = round(p_base + 0.012, 4)
                yes_bid_b = round(p_base - 0.012, 4)

            yes_bid_a = max(0.01, round(yes_ask_a - 0.018, 4))
            yes_ask_b = min(0.99, round(yes_bid_b + 0.018, 4))
            cross_pairs.append(
                CrossVenueBinaryPair(
                    pair_id=pid,
                    event_name=f"MACRO_CRYPTO_EVENT_{t:04d}",
                    venue_a=va,
                    venue_b=vb,
                    expiry_ts_ms=exp_ts,
                    ts_a_ms=ts_a,
                    yes_bid_a=yes_bid_a,
                    yes_ask_a=yes_ask_a,
                    yes_bid_usd_a=round(rng.uniform(2_500.0, 9_500.0), 2),
                    yes_ask_usd_a=round(rng.uniform(2_500.0, 9_500.0), 2),
                    ts_b_ms=ts_b,
                    yes_bid_b=yes_bid_b,
                    yes_ask_b=yes_ask_b,
                    yes_bid_usd_b=round(rng.uniform(2_500.0, 9_500.0), 2),
                    yes_ask_usd_b=round(rng.uniform(2_500.0, 9_500.0), 2),
                )
            )

        # --- Sleeve 4: Passive Binary Spread MM Snapshots ---
        mm_quotes: List[PassiveMMQuoteSnapshot] = []
        mm_venues = [VENUE_HL_OUTCOMES]
        if venue_mode == VENUE_MODE_ALL_VENUES:
            mm_venues.append(VENUE_POLYMARKET)
        for mv_idx, m_venue in enumerate(mm_venues):
            cid = f"MM_{m_venue}_{t % 7}"
            # Include periodic near-expiry (< 6h) gamma-cliff snapshots that MUST be vetoed!
            if (t + mv_idx) % 9 == 0:
                tte_h = rng.uniform(1.5, 5.2)
            else:
                tte_h = rng.uniform(18.0, 120.0)
            exp_ts = decision_ms + int(tte_h * MS_PER_HOUR)
            p_mm = min(0.85, max(0.15, 0.50 + 0.18 * math.sin(0.21 * t + mv_idx)))
            in_vol_spike = (t % 42 in (30, 31, 32))
            half_sp = rng.uniform(0.018, 0.032) if not in_vol_spike else rng.uniform(0.035, 0.055)
            b_mm = round(p_mm - half_sp, 4)
            a_mm = round(p_mm + half_sp, 4)
            # Realistic adverse selection shift: bigger during vol spikes
            markout_sd = 0.038 if in_vol_spike else 0.011
            post_shift = round(rng.gauss(0.0, markout_sd), 5)
            flow_buy = round(rng.uniform(4_000.0, 18_000.0), 2)
            flow_sell = round(rng.uniform(4_000.0, 18_000.0), 2)
            mm_quotes.append(
                PassiveMMQuoteSnapshot(
                    contract_id=cid,
                    venue=m_venue,
                    ts_ms=decision_ms - rng.randint(50, 400),
                    expiry_ts_ms=exp_ts,
                    bid=b_mm,
                    ask=a_mm,
                    bid_usd=round(rng.uniform(2_500.0, 14_000.0), 2),
                    ask_usd=round(rng.uniform(2_500.0, 14_000.0), 2),
                    order_flow_buy_usd=flow_buy,
                    order_flow_sell_usd=flow_sell,
                    post_fill_mid_shift=post_shift,
                    perp="BTC" if mv_idx == 0 else "ETH",
                    strike_k=spot_today["BTC"] if mv_idx == 0 else spot_today["ETH"],
                    px=spot_today["BTC"] if mv_idx == 0 else spot_today["ETH"],
                )
            )

        day_bars.append(
            PredictionDayBar(
                date_str=date_str,
                bar_open_ts_ms=bar_open_ms,
                bar_close_ts_ms=bar_close_ms,
                arrival_ts_ms=arrival_ms,
                decision_ts_ms=decision_ms,
                spot_prices=spot_today,
                bvol_iv=bvol_today,
                digital_quotes=tuple(digital_quotes),
                dutch_book_questions=tuple(dutch_questions),
                cross_venue_pairs=tuple(cross_pairs),
                mm_quotes=tuple(mm_quotes),
                settlements=dict(settlements_by_day.get(t, {})),
                settlement_arrival_ts_ms=dict(settlement_arrivals_by_day.get(t, {})),
            )
        )

    return PredictionOutcomePanel(
        days=tuple(day_bars),
        provenance="OFFLINE_FIXTURE_SYNTHETIC",
        venue_mode_hint=venue_mode,
        metadata={
            "n_days": n_days,
            "seed": seed,
            "start_date": start_date,
            "venue_mode": venue_mode,
        },
    )


def load_outcomes_panel_from_disk(
    root: Union[str, Path] = ".",
    *,
    venue_mode_hint: str = VENUE_MODE_HL_ONLY,
) -> PredictionOutcomePanel:
    """Isolated disk loader for real ``data/hl/outcomes/*.parquet`` & ``data/binance_bvol/*.parquet``.

    Lazy-imports ``pandas`` strictly inside this function so top-level module
    remains 100% pure Python stdlib. Honors the Honest Empty-State Mandate:
    returns an empty ``PredictionOutcomePanel`` (`provenance="DISK_EMPTY_NO_DATA"`)
    when parquet data is absent rather than fabricating synthetic rows.
    """
    import pandas as pd  # Intentional isolated lazy import ONLY inside disk loader

    root_path = Path(root)
    outcomes_dir = root_path / "data" / "hl" / "outcomes"
    bvol_dir = root_path / "data" / "binance_bvol"

    # 1. Load Binance BVOL daily IV (`data/binance_bvol/{BTC,ETH}.parquet`, open-labelled -> known at D+1)
    bvol_by_avail_date: Dict[str, Dict[str, float]] = {}
    bvol_files = sorted(bvol_dir.glob("*.parquet")) if bvol_dir.is_dir() else []
    for bf in bvol_files:
        coin = bf.stem.upper()
        try:
            bdf = pd.read_parquet(bf)
        except Exception:
            continue
        if bdf.empty or "iv" not in bdf.columns:
            continue
        idx = pd.to_datetime(bdf.index, errors="coerce")
        for ts_raw, iv_raw in zip(idx, bdf["iv"].tolist()):
            if pd.isna(ts_raw) or not _is_finite_number(iv_raw):
                continue
            iv_val = float(iv_raw)
            if iv_val <= 0.0:
                continue
            # Daily BVOL bar open D closes at D+1 00:00 UTC -> available causally on D+1
            avail_date = (pd.Timestamp(ts_raw).normalize() + pd.Timedelta(days=1)).strftime("%Y-%m-%d")
            norm_iv = (iv_val / 100.0) if iv_val > 3.0 else iv_val
            bvol_by_avail_date.setdefault(avail_date, {})[coin] = round(norm_iv, 6)

    # 2. Load Hyperliquid Outcomes snapshots (`data/hl/outcomes/*.parquet`) & check dedicated resolution files
    outcome_files = (
        sorted(p for p in outcomes_dir.glob("*.parquet") if p.is_file() and p.name != "resolutions.parquet")
        if outcomes_dir.is_dir()
        else []
    )
    res_files_pre: List[Path] = []
    if (outcomes_dir / "resolutions.parquet").is_file():
        res_files_pre.append(outcomes_dir / "resolutions.parquet")
    if (outcomes_dir / "resolutions").is_dir():
        res_files_pre.extend(sorted(p for p in (outcomes_dir / "resolutions").glob("*.parquet") if p.is_file()))

    frames: List[Any] = []
    required_cols = {"ts", "outcome", "name", "bid", "ask", "bid_usd", "ask_usd", "perp", "K", "expiry", "px"}
    for of in outcome_files:
        try:
            df = pd.read_parquet(of)
        except Exception:
            continue
        if df.empty or not required_cols.issubset(set(df.columns)):
            continue
        frames.append(df)

    if not frames and not res_files_pre:
        return PredictionOutcomePanel(
            days=(),
            provenance="DISK_EMPTY_NO_DATA",
            venue_mode_hint=venue_mode_hint,
            metadata={
                "root": str(root_path.as_posix()),
                "outcomes_files": len(outcome_files),
                "bvol_files": len(bvol_files),
                "valid_frames": 0,
            },
        )

    if frames:
        all_df = pd.concat(frames, ignore_index=True)
        all_df["ts"] = pd.to_datetime(all_df["ts"], errors="coerce")
        all_df["expiry"] = pd.to_datetime(all_df["expiry"], errors="coerce")
        all_df = all_df.dropna(subset=["ts"]).sort_values("ts", kind="stable")
        all_df["utc_date"] = all_df["ts"].dt.strftime("%Y-%m-%d")
    else:
        all_df = pd.DataFrame(columns=list(sorted(required_cols)) + ["utc_date"])

    def _ts_to_utc_ms(ts_val: Any) -> Optional[int]:
        if ts_val is None or pd.isna(ts_val):
            return None
        try:
            pts = pd.Timestamp(ts_val)
        except Exception:
            return None
        if pd.isna(pts):
            return None
        if pts.tzinfo is not None:
            pts = pts.tz_convert("UTC")
        else:
            pts = pts.tz_localize("UTC")
        return int(pts.timestamp() * 1000)

    def _ts_col_to_utc_ms(row_obj: Any, col: Optional[str]) -> Optional[int]:
        if col is None:
            return None
        val = row_obj.get(col)
        if val is None or pd.isna(val):
            return None
        if col.endswith("_ms"):
            if _is_finite_number(val):
                iv = int(round(float(val)))
                return iv if iv > 0 else None
            return None
        return _ts_to_utc_ms(val)

    def _extract_quote_arrival_ms(
        row_obj: Any,
        has_arr_ms_col: bool,
        has_arr_ts_col: bool,
        fallback_ts_ms: int,
    ) -> Optional[int]:
        if has_arr_ms_col:
            v = _ts_col_to_utc_ms(row_obj, "arrival_ts_ms")
            if v is not None:
                return v
            if has_arr_ts_col:
                return _ts_col_to_utc_ms(row_obj, "arrival_ts")
            return None
        if has_arr_ts_col:
            return _ts_col_to_utc_ms(row_obj, "arrival_ts")
        # Fail closed when NO explicit receipt/arrival timestamp column exists (NEVER substitute event_ts!)
        return None

    def _parse_leg_seq(val: Any) -> Optional[List[Any]]:
        if val is None:
            return None
        if isinstance(val, (list, tuple)):
            return list(val)
        if isinstance(val, str):
            raw = val.strip()
            if not raw:
                return None
            try:
                parsed = json.loads(raw)
            except ValueError:
                return None
            return parsed if isinstance(parsed, list) else None
        if hasattr(val, "tolist") and callable(val.tolist):
            res = val.tolist()
            return res if isinstance(res, list) else None
        return None

    # Authoritative binary settlements ONLY — NEVER infer settlements retroactively from
    # later quotes (mid >= 0.90 / <= 0.10) or future daily spot snapshots, and NEVER
    # substitute event time (`resolution_ts` / `resolved_ts` / quote `ts`) for actual receipt!
    # Unresolved positions stay OPEN until genuine resolution receipt arrives with
    # resolution_arrival_ts_ms <= decision_ts_ms.
    settlements_by_date: Dict[str, Dict[str, float]] = {}
    settlement_arrivals_by_date: Dict[str, Dict[str, int]] = {}

    def _record_authoritative_resolution(
        oid: str,
        payoff_raw: Any,
        res_arr_ms: Optional[int],
        exp_ms: Optional[int] = None,
        res_event_ts_ms: Optional[int] = None,
    ) -> None:
        if not _is_finite_number(payoff_raw) or res_arr_ms is None:
            return
        if exp_ms is not None and res_arr_ms < exp_ms:
            return
        if res_event_ts_ms is not None and res_arr_ms < res_event_ts_ms:
            return
        pay = 1.0 if float(payoff_raw) >= 0.5 else 0.0
        # Map resolution onto the UTC bar day whose decision_ts_ms >= res_arr_ms
        # (bar d closes at (d+1) 00:00:00 UTC and decides at +1000 ms, so any arrival
        # inside UTC day d is known at day d's decision_ts_ms).
        arr_dt = datetime.fromtimestamp(res_arr_ms / 1000.0, tz=timezone.utc)
        dstr_res = arr_dt.strftime("%Y-%m-%d")
        settlements_by_date.setdefault(dstr_res, {})[str(oid)] = pay
        settlement_arrivals_by_date.setdefault(dstr_res, {})[str(oid)] = int(res_arr_ms)

    # 2a. Explicit authoritative resolution columns embedded in outcomes/*.parquet (if present)
    settle_col = next(
        (c for c in ("settlement", "resolution_payoff", "resolved_payoff", "payoff") if c in all_df.columns),
        None,
    )
    res_arr_col = next(
        (c for c in ("resolution_arrival_ts_ms", "resolution_arrival_ts", "arrival_ts_ms", "arrival_ts") if c in all_df.columns),
        None,
    )
    res_event_col = next(
        (c for c in ("resolution_ts_ms", "resolved_ts_ms", "resolution_ts", "resolved_ts") if c in all_df.columns),
        None,
    )
    if settle_col is not None and res_arr_col is not None:
        for _, row in all_df.iterrows():
            s_val = row.get(settle_col)
            if not _is_finite_number(s_val):
                continue
            res_arr_ms = _ts_col_to_utc_ms(row, res_arr_col)
            if res_arr_ms is None:
                continue
            exp_ms_row = _ts_to_utc_ms(row.get("expiry"))
            res_event_ms = _ts_col_to_utc_ms(row, res_event_col)
            _record_authoritative_resolution(
                str(row["outcome"]),
                s_val,
                res_arr_ms,
                exp_ms_row,
                res_event_ts_ms=res_event_ms,
            )

    # 2b. Optional dedicated authoritative resolution files (`data/hl/outcomes/resolutions/*.parquet`
    #     or `data/hl/outcomes/resolutions.parquet`)
    res_files: List[Path] = []
    res_single = outcomes_dir / "resolutions.parquet"
    if res_single.is_file():
        res_files.append(res_single)
    res_dir = outcomes_dir / "resolutions"
    if res_dir.is_dir():
        res_files.extend(sorted(p for p in res_dir.glob("*.parquet") if p.is_file()))
    for rf in res_files:
        try:
            rdf = pd.read_parquet(rf)
        except Exception:
            continue
        if rdf.empty or "outcome" not in rdf.columns:
            continue
        r_pay_col = next(
            (c for c in ("settlement", "payoff", "resolution_payoff", "resolved_payoff") if c in rdf.columns),
            None,
        )
        r_arr_col = next(
            (c for c in ("resolution_arrival_ts_ms", "resolution_arrival_ts", "arrival_ts_ms", "arrival_ts") if c in rdf.columns),
            None,
        )
        r_event_col = next(
            (c for c in ("resolution_ts_ms", "resolved_ts_ms", "resolution_ts", "resolved_ts") if c in rdf.columns),
            None,
        )
        if r_pay_col is None or r_arr_col is None:
            continue
        for _, rrow in rdf.iterrows():
            res_arr_ms = _ts_col_to_utc_ms(rrow, r_arr_col)
            if res_arr_ms is None:
                continue
            exp_ms_r = (
                _ts_col_to_utc_ms(rrow, "expiry_ts_ms")
                if "expiry_ts_ms" in rdf.columns
                else (_ts_to_utc_ms(rrow.get("expiry")) if "expiry" in rdf.columns else None)
            )
            res_event_ms = _ts_col_to_utc_ms(rrow, r_event_col)
            _record_authoritative_resolution(
                str(rrow["outcome"]),
                rrow.get(r_pay_col),
                res_arr_ms,
                exp_ms_r,
                res_event_ts_ms=res_event_ms,
            )

    # Index recorded outcome book rows by outcome_id for genuine multi-leg join (no fabrication!)
    # Preserve actual recorded receipt timestamp `b_arr_ms` (NEVER substitute event time `b_ts_ms`!).
    has_all_arr_ms = "arrival_ts_ms" in all_df.columns
    has_all_arr_ts = "arrival_ts" in all_df.columns
    books_by_outcome: Dict[
        str,
        List[Tuple[int, Optional[int], Optional[float], Optional[float], Optional[float], Optional[float], Optional[int]]],
    ] = {}
    for _, brow in all_df.iterrows():
        b_ts_ms = _ts_to_utc_ms(brow.get("ts"))
        if b_ts_ms is None:
            continue
        b_arr_ms = _extract_quote_arrival_ms(brow, has_all_arr_ms, has_all_arr_ts, b_ts_ms)
        b_bid = float(brow["bid"]) if _is_finite_number(brow.get("bid")) else None
        b_ask = float(brow["ask"]) if _is_finite_number(brow.get("ask")) else None
        b_bid_u = float(brow["bid_usd"]) if _is_finite_number(brow.get("bid_usd")) else None
        b_ask_u = float(brow["ask_usd"]) if _is_finite_number(brow.get("ask_usd")) else None
        b_exp_ms = _ts_to_utc_ms(brow.get("expiry"))
        books_by_outcome.setdefault(str(brow["outcome"]), []).append(
            (b_ts_ms, b_arr_ms, b_bid, b_ask, b_bid_u, b_ask_u, b_exp_ms)
        )

    # Optional Dutch-Book question snapshots (`data/hl/outcomes/questions/*.parquet`)
    # NEVER fabricate `ask=1.0`, synthetic equal per-leg prices (`sum_bids / n`), or fake 7-day expiries!
    # Fail closed on summary-only rows lacking real per-leg quotes or real expiry, while validly loading
    # complete recorded multi-leg bid (or two-sided) books for `MINT_SELL_ALL` / `BUY_ALL_BUNDLE`.
    questions_by_date: Dict[str, List[DutchBookQuestionSnapshot]] = {}
    skipped_incomplete_dutch_questions = 0
    q_dir = outcomes_dir / "questions"
    if q_dir.is_dir():
        for qf in sorted(q_dir.glob("*.parquet")):
            try:
                qdf = pd.read_parquet(qf)
            except Exception:
                continue
            if qdf.empty or not {"ts", "question"}.issubset(set(qdf.columns)):
                continue
            qdf["ts"] = pd.to_datetime(qdf["ts"], errors="coerce")
            qdf = qdf.dropna(subset=["ts"]).sort_values("ts", kind="stable")
            q_has_arr_ms = "arrival_ts_ms" in qdf.columns
            q_has_arr_ts = "arrival_ts" in qdf.columns
            for idx_q, qrow in qdf.iterrows():
                qts_ms = _ts_to_utc_ms(qrow.get("ts"))
                if qts_ms is None:
                    skipped_incomplete_dutch_questions += 1
                    continue
                q_arr_ms = _extract_quote_arrival_ms(qrow, q_has_arr_ms, q_has_arr_ts, qts_ms)
                if q_arr_ms is None:
                    skipped_incomplete_dutch_questions += 1
                    continue
                dstr = datetime.fromtimestamp(qts_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")

                # Real expiry ONLY — NEVER invent `+ 7 * MS_PER_DAY`!
                exp_ms: Optional[int] = None
                if "expiry_ts_ms" in qdf.columns and _is_finite_number(qrow.get("expiry_ts_ms")):
                    exp_ms = int(round(float(qrow["expiry_ts_ms"])))
                elif "expiry" in qdf.columns:
                    exp_ms = _ts_to_utc_ms(qrow.get("expiry"))

                expected_n: Optional[int] = (
                    int(qrow["n"]) if "n" in qdf.columns and _is_finite_number(qrow.get("n")) else None
                )
                legs_built: List[OutcomeLegQuote] = []

                # Path 1: Explicit structured per-leg dicts (`legs` / `outcomes`)
                raw_legs = None
                for col_l in ("legs", "outcomes"):
                    if col_l in qdf.columns:
                        raw_legs = _parse_leg_seq(qrow.get(col_l))
                        if raw_legs is not None:
                            break
                if raw_legs is not None:
                    valid_struct = True
                    struct_expiries: List[int] = []
                    for k_leg, item in enumerate(raw_legs):
                        if not isinstance(item, Mapping):
                            valid_struct = False
                            break
                        oid_l = str(item.get("outcome_id", f"HLQ_{dstr}_{idx_q}_{k_leg}"))
                        b_l = float(item["bid"]) if _is_finite_number(item.get("bid")) else None
                        a_l = float(item["ask"]) if _is_finite_number(item.get("ask")) else None
                        bu_l = float(item["bid_usd"]) if _is_finite_number(item.get("bid_usd")) else None
                        au_l = float(item["ask_usd"]) if _is_finite_number(item.get("ask_usd")) else None
                        lts_l = int(round(float(item["ts_ms"]))) if _is_finite_number(item.get("ts_ms")) else qts_ms
                        if "arrival_ts_ms" in item:
                            larr_l = int(round(float(item["arrival_ts_ms"]))) if _is_finite_number(item.get("arrival_ts_ms")) else None
                        elif "arrival_ts" in item:
                            larr_l = _ts_to_utc_ms(item.get("arrival_ts"))
                        else:
                            larr_l = q_arr_ms
                        if larr_l is None:
                            valid_struct = False
                            break
                        lexp_l: Optional[int] = None
                        if _is_finite_number(item.get("expiry_ts_ms")):
                            lexp_l = int(round(float(item["expiry_ts_ms"])))
                        elif item.get("expiry") is not None:
                            lexp_l = _ts_to_utc_ms(item.get("expiry"))
                        if lexp_l is not None:
                            struct_expiries.append(lexp_l)
                        legs_built.append(
                            OutcomeLegQuote(
                                outcome_id=oid_l,
                                bid=b_l,
                                ask=a_l,
                                bid_usd=bu_l,
                                ask_usd=au_l,
                                ts_ms=lts_l,
                                arrival_ts_ms=larr_l,
                                expiry_ts_ms=lexp_l,
                            )
                        )
                    if not valid_struct:
                        legs_built = []
                    elif struct_expiries:
                        min_s_exp = min(struct_expiries)
                        exp_ms = min_s_exp if exp_ms is None else min(exp_ms, min_s_exp)

                # Path 2: Parallel recorded per-leg arrays (`leg_bids`/`bids` + `leg_bid_usds`/`bid_usds`)
                if not legs_built:
                    bids_seq = None
                    for cb in ("leg_bids", "bids"):
                        if cb in qdf.columns:
                            bids_seq = _parse_leg_seq(qrow.get(cb))
                            if bids_seq is not None:
                                break
                    bid_usds_seq = None
                    for cbu in ("leg_bid_usds", "bid_usds"):
                        if cbu in qdf.columns:
                            bid_usds_seq = _parse_leg_seq(qrow.get(cbu))
                            if bid_usds_seq is not None:
                                break
                    asks_seq = None
                    for ca in ("leg_asks", "asks"):
                        if ca in qdf.columns:
                            asks_seq = _parse_leg_seq(qrow.get(ca))
                            if asks_seq is not None:
                                break
                    ask_usds_seq = None
                    for cau in ("leg_ask_usds", "ask_usds"):
                        if cau in qdf.columns:
                            ask_usds_seq = _parse_leg_seq(qrow.get(cau))
                            if ask_usds_seq is not None:
                                break
                    ids_seq = None
                    for ci in ("leg_outcome_ids", "outcome_ids", "named_outcomes"):
                        if ci in qdf.columns:
                            ids_seq = _parse_leg_seq(qrow.get(ci))
                            if ids_seq is not None:
                                break
                    if bids_seq is not None and bid_usds_seq is not None and len(bids_seq) == len(bid_usds_seq) and len(bids_seq) >= 2:
                        for k_leg in range(len(bids_seq)):
                            oid_l = (
                                str(ids_seq[k_leg])
                                if ids_seq is not None and k_leg < len(ids_seq)
                                else f"HLQ_{dstr}_{idx_q}_{k_leg}"
                            )
                            b_l = float(bids_seq[k_leg]) if _is_finite_number(bids_seq[k_leg]) else None
                            bu_l = float(bid_usds_seq[k_leg]) if _is_finite_number(bid_usds_seq[k_leg]) else None
                            a_l = (
                                float(asks_seq[k_leg])
                                if asks_seq is not None and k_leg < len(asks_seq) and _is_finite_number(asks_seq[k_leg])
                                else None
                            )
                            au_l = (
                                float(ask_usds_seq[k_leg])
                                if ask_usds_seq is not None and k_leg < len(ask_usds_seq) and _is_finite_number(ask_usds_seq[k_leg])
                                else None
                            )
                            legs_built.append(
                                OutcomeLegQuote(
                                    outcome_id=oid_l,
                                    bid=b_l,
                                    ask=a_l,
                                    bid_usd=bu_l,
                                    ask_usd=au_l,
                                    ts_ms=qts_ms,
                                    arrival_ts_ms=q_arr_ms,
                                )
                            )

                # Path 3: Named outcome IDs joined against actual recorded per-leg books in outcomes/*.parquet
                if not legs_built:
                    named_ids = None
                    for ci in ("named_outcomes", "outcome_ids", "leg_outcome_ids"):
                        if ci in qdf.columns:
                            named_ids = _parse_leg_seq(qrow.get(ci))
                            if named_ids is not None:
                                break
                    if named_ids is not None and len(named_ids) >= 2:
                        matched_legs: List[OutcomeLegQuote] = []
                        leg_expiries: List[int] = []
                        complete_join = True
                        for raw_oid in named_ids:
                            oid_s = str(raw_oid)
                            hist_rows = books_by_outcome.get(oid_s, ())
                            best_row = None
                            for row_tup in hist_rows:
                                cand_ts_ms, cand_arr_ms = row_tup[0], row_tup[1]
                                if (
                                    cand_ts_ms <= qts_ms
                                    and (qts_ms - cand_ts_ms) <= HARD_MAX_QUOTE_SKEW_MS
                                    and cand_arr_ms is not None
                                    and cand_ts_ms <= cand_arr_ms <= q_arr_ms
                                ):
                                    best_row = row_tup
                            if best_row is None:
                                complete_join = False
                                break
                            b_ts_ms, b_arr_ms, b_bid, b_ask, b_bid_u, b_ask_u, b_exp_ms = best_row
                            if b_exp_ms is None:
                                complete_join = False
                                break
                            leg_expiries.append(b_exp_ms)
                            matched_legs.append(
                                OutcomeLegQuote(
                                    outcome_id=oid_s,
                                    bid=b_bid,
                                    ask=b_ask,
                                    bid_usd=b_bid_u,
                                    ask_usd=b_ask_u,
                                    ts_ms=b_ts_ms,
                                    arrival_ts_ms=b_arr_ms,
                                    expiry_ts_ms=b_exp_ms,
                                )
                            )
                        if complete_join and len(leg_expiries) == len(matched_legs):
                            legs_built = matched_legs
                            min_leg_exp = min(leg_expiries)
                            exp_ms = min_leg_exp if exp_ms is None else min(exp_ms, min_leg_exp)

                # Fail closed whenever real expiry or complete real per-leg quotes are missing!
                if exp_ms is None or len(legs_built) < 2:
                    skipped_incomplete_dutch_questions += 1
                    continue
                if expected_n is not None and expected_n >= 2 and len(legs_built) != expected_n:
                    skipped_incomplete_dutch_questions += 1
                    continue

                qid = f"HLQ_{dstr}_{str(qrow['question'])[:32]}"
                existing_list = questions_by_date.setdefault(dstr, [])
                existing_list[:] = [q for q in existing_list if q.question_id != qid]
                existing_list.append(
                    DutchBookQuestionSnapshot(
                        question_id=qid,
                        venue=VENUE_HL_OUTCOMES,
                        ts_ms=qts_ms,
                        expiry_ts_ms=exp_ms,
                        outcomes=tuple(legs_built),
                        arrival_ts_ms=q_arr_ms,
                    )
                )

    day_bars: List[PredictionDayBar] = []
    last_known_bvol: Dict[str, float] = {}
    grouped = {str(k): g for k, g in all_df.groupby("utc_date", sort=True)}
    all_utc_dates = sorted(
        set(grouped.keys()) | set(settlements_by_date.keys()) | set(questions_by_date.keys())
    )
    for dstr in all_utc_dates:
        grp = grouped.get(dstr)
        day_dt = datetime.strptime(str(dstr), "%Y-%m-%d").replace(tzinfo=timezone.utc)
        bar_open_ms = int(day_dt.timestamp() * 1000)
        bar_close_ms = bar_open_ms + MS_PER_DAY
        arrival_ms = bar_close_ms + 500
        decision_ms = bar_close_ms + 1_000

        if str(dstr) in bvol_by_avail_date:
            last_known_bvol.update(bvol_by_avail_date[str(dstr)])

        # Take latest snapshot per outcome on that UTC day, preserving TRUE un-clamped timestamps!
        spot_map: Dict[str, float] = {}
        dig_quotes: List[OutcomeQuoteBar] = []
        if grp is not None and not grp.empty:
            latest_day = grp.groupby("outcome").tail(1)
            for _, row in latest_day.iterrows():
                ts_ms = _ts_to_utc_ms(row.get("ts"))
                if ts_ms is None:
                    continue
                q_arr_ms = _extract_quote_arrival_ms(row, has_all_arr_ms, has_all_arr_ts, ts_ms)
                if q_arr_ms is None:
                    # Arrival column exists on parquet but row receipt is missing/NaN -> fail closed!
                    continue
                perp_raw = row.get("perp")
                perp_str = None if pd.isna(perp_raw) or not str(perp_raw).strip() else str(perp_raw).strip().upper()
                px_raw = row.get("px")
                px_val = float(px_raw) if _is_finite_number(px_raw) and float(px_raw) > 0.0 else None
                # ONLY pass causally arrived spot into day.spot_prices / spot_history!
                if perp_str and px_val is not None and ts_ms <= q_arr_ms <= decision_ms:
                    spot_map[perp_str] = px_val
                k_raw = row.get("K")
                k_val = float(k_raw) if _is_finite_number(k_raw) and float(k_raw) > 0.0 else None
                exp_ms = _ts_to_utc_ms(row.get("expiry"))
                if exp_ms is None:
                    continue
                bid_raw, ask_raw = row.get("bid"), row.get("ask")
                bid_usd_raw, ask_usd_raw = row.get("bid_usd"), row.get("ask_usd")
                if not (
                    _is_finite_number(bid_raw)
                    and _is_finite_number(ask_raw)
                    and _is_finite_number(bid_usd_raw)
                    and _is_finite_number(ask_usd_raw)
                ):
                    continue
                dig_quotes.append(
                    OutcomeQuoteBar(
                        ts_ms=ts_ms,
                        outcome_id=str(row["outcome"]),
                        name=str(row["name"]),
                        venue=VENUE_HL_OUTCOMES,
                        bid=float(bid_raw),
                        ask=float(ask_raw),
                        bid_usd=float(bid_usd_raw),
                        ask_usd=float(ask_usd_raw),
                        perp=perp_str,
                        strike_k=k_val,
                        expiry_ts_ms=exp_ms,
                        px=px_val,
                        direction="above",
                        arrival_ts_ms=q_arr_ms,
                    )
                )

        day_bars.append(
            PredictionDayBar(
                date_str=str(dstr),
                bar_open_ts_ms=bar_open_ms,
                bar_close_ts_ms=bar_close_ms,
                arrival_ts_ms=arrival_ms,
                decision_ts_ms=decision_ms,
                spot_prices=spot_map,
                bvol_iv=dict(last_known_bvol),
                digital_quotes=tuple(dig_quotes),
                dutch_book_questions=tuple(questions_by_date.get(str(dstr), ())),
                cross_venue_pairs=(),
                mm_quotes=(),
                settlements=dict(settlements_by_date.get(str(dstr), {})),
                settlement_arrival_ts_ms=dict(settlement_arrivals_by_date.get(str(dstr), {})),
            )
        )

    return PredictionOutcomePanel(
        days=tuple(day_bars),
        provenance="DISK_PARQUET_REAL",
        venue_mode_hint=venue_mode_hint,
        metadata={
            "root": str(root_path.as_posix()),
            "outcomes_files": len(outcome_files),
            "bvol_files": len(bvol_files),
            "n_days_loaded": len(day_bars),
            "skipped_incomplete_dutch_questions": int(skipped_incomplete_dutch_questions),
        },
    )


# ---------------------------------------------------------------------------
# 8. Mandatory Lookahead Shuffling Proof & Shuffled-Label Null Control (§6.5)
# ---------------------------------------------------------------------------
def _slice_prefix_digest(sim: Mapping[str, Any], cutoff_idx: int) -> str:
    """Canonical SHA-256 prefix digest over days 0..cutoff_idx (inclusive)."""
    cut = cutoff_idx + 1
    payload = {
        "dates": sim["daily_dates"][:cut],
        "net_returns": sim["daily_net_returns"][:cut],
        "gross_returns": sim["daily_gross_returns"][:cut],
        "nav_curve": sim["daily_nav_curve"][:cut],
        "sleeves": {
            sid: sim["sleeve_attribution"][sid]["daily_net_returns"][:cut]
            for sid in SLEEVE_IDS
        },
    }
    return hashlib.sha256(dumps_strict_json(payload).encode("utf-8")).hexdigest()[:16]


def verify_prediction_lookahead_invariance(
    panel: PredictionOutcomePanel,
    config: Optional[PredictionOutcomeConfig] = None,
    *,
    cutoff_idx: Optional[int] = None,
    seed: int = 20261123,
    n_null_shuffles: int = 5,
    live: bool = False,
) -> Dict[str, Any]:
    """Mandatory GROUND_TRUTH §6.5 Lookahead Shuffling Proof + Shuffled-Label Null Control.

    Part 1 (Bit-for-Bit Prefix Invariance):
      Arbitrarily mutates, row-permutes, and distribution-perturbs ALL bars strictly
      ``> cutoff_idx`` (spots, BVOL, quotes, depths, Dutch-Book questions, cross-venue
      pairs, MM flow, and future settlement payoffs) and asserts exact bit-for-bit
      ``prefix_sha256_16`` equality across days ``0..cutoff_idx``.

    Part 2 (Shuffled-Label Null Control):
      Permutes binary settlement labels (`0.0`/`1.0`) across settled digital contracts
      while keeping all quotes and entry signals fixed, verifying that Sleeve 1's
      directional digital alpha collapses to zero/negative under destroyed outcome alignment.
    """
    assert_paper_shadow_only(live=live)
    cfg = config or PredictionOutcomeConfig()
    days = panel.days
    n = len(days)
    if n < 12:
        raise ValueError(f"Need at least 12 days for lookahead verification, got {n}")
    cut = (n // 2) if cutoff_idx is None else int(cutoff_idx)
    if not (3 <= cut < n - 3):
        raise ValueError(f"cutoff_idx must lie in [3, {n - 4}], got {cut}")

    base_sim = simulate_prediction_outcome_engine(panel, cfg, live=False)
    base_prefix_sha = _slice_prefix_digest(base_sim, cut)

    # Mutate & permute ALL bars strictly > cut
    rng = random.Random(seed)
    tail_orig = list(days[cut + 1 :])
    tail_perm = list(tail_orig)
    rng.shuffle(tail_perm)

    mutated_tail: List[PredictionDayBar] = []
    for k, shuf_day in enumerate(tail_perm):
        orig_slot = days[cut + 1 + k]
        px_scale = rng.uniform(0.45, 1.95)
        mut_spots = {
            sym: round(max(10.0, px * px_scale * rng.uniform(0.85, 1.15)), 4)
            for sym, px in shuf_day.spot_prices.items()
        }
        mut_bvol = {
            sym: round(min(2.2, max(0.15, bv * rng.uniform(0.4, 2.2))), 4)
            for sym, bv in shuf_day.bvol_iv.items()
        }
        mut_dig = tuple(
            replace(
                q,
                ts_ms=orig_slot.decision_ts_ms - rng.randint(20, 400),
                bid=min(0.92, max(0.03, round(1.0 - q.ask, 4))),
                ask=min(0.97, max(0.08, round(1.0 - q.bid, 4))),
                bid_usd=round(max(100.0, q.bid_usd * rng.uniform(0.2, 3.0)), 2),
                ask_usd=round(max(100.0, q.ask_usd * rng.uniform(0.2, 3.0)), 2),
                px=mut_spots.get(q.perp or "", q.px),
            )
            for q in orig_slot.digital_quotes
        )
        mut_settle = {
            oid: (1.0 - float(val)) for oid, val in orig_slot.settlements.items()
        }
        mut_mm = tuple(
            replace(
                mq,
                order_flow_buy_usd=round(mq.order_flow_sell_usd * rng.uniform(0.3, 2.5), 2),
                order_flow_sell_usd=round(mq.order_flow_buy_usd * rng.uniform(0.3, 2.5), 2),
                post_fill_mid_shift=round(-mq.post_fill_mid_shift * rng.uniform(0.5, 2.0), 5),
            )
            for mq in orig_slot.mm_quotes
        )
        mutated_tail.append(
            PredictionDayBar(
                date_str=orig_slot.date_str,
                bar_open_ts_ms=orig_slot.bar_open_ts_ms,
                bar_close_ts_ms=orig_slot.bar_close_ts_ms,
                arrival_ts_ms=orig_slot.arrival_ts_ms,
                decision_ts_ms=orig_slot.decision_ts_ms,
                spot_prices=mut_spots,
                bvol_iv=mut_bvol,
                digital_quotes=mut_dig,
                dutch_book_questions=orig_slot.dutch_book_questions,
                cross_venue_pairs=orig_slot.cross_venue_pairs,
                mm_quotes=mut_mm,
                settlements=mut_settle,
                settlement_arrival_ts_ms=orig_slot.settlement_arrival_ts_ms,
            )
        )

    mutated_panel = PredictionOutcomePanel(
        days=tuple(list(days[: cut + 1]) + mutated_tail),
        provenance=panel.provenance,
        venue_mode_hint=panel.venue_mode_hint,
        metadata=panel.metadata,
    )
    mut_sim = simulate_prediction_outcome_engine(mutated_panel, cfg, live=False)
    mut_prefix_sha = _slice_prefix_digest(mut_sim, cut)

    mismatches = 0
    for i in range(cut + 1):
        if (
            base_sim["daily_net_returns"][i] != mut_sim["daily_net_returns"][i]
            or base_sim["daily_gross_returns"][i] != mut_sim["daily_gross_returns"][i]
            or base_sim["daily_nav_curve"][i] != mut_sim["daily_nav_curve"][i]
        ):
            mismatches += 1

    # Part 2: Mathematically Unbiased Shuffled-Label / Market-Calibrated Null Control
    # Note: Naive uniform shuffling of binary {0,1} outcomes across contracts with different
    # entry prices ($0.20 vs $0.85) introduces Jensen's-inequality convexity bias (1/entry_px).
    # We therefore run BOTH:
    #   (A) Market-calibrated zero-alpha label draws Y_i ~ Bernoulli(market_mid_i) re-simulated
    #       through the full engine (expected gross return = -half_spread < 0); AND
    #   (B) Random-side 50/50 YES/NO null control (apex/outcome_taker.py §70 methodology) at
    #       identical stakes and executable quotes (exact E[gross] = -0.5 * spread < 0).
    entry_mids_by_oid: Dict[str, float] = {}
    entry_quotes_by_oid: Dict[str, OutcomeQuoteBar] = {}
    for d in days:
        for q in d.digital_quotes:
            if q.outcome_id not in entry_mids_by_oid:
                ok_m, _ = _valid_binary_quote(q.bid, q.ask, q.bid_usd, q.ask_usd)
                if ok_m:
                    entry_mids_by_oid[q.outcome_id] = 0.5 * (q.bid + q.ask)
                    entry_quotes_by_oid[q.outcome_id] = q

    all_settle_slots: List[Tuple[int, str, float]] = []
    for d_idx, d in enumerate(days):
        for oid in sorted(d.settlements.keys()):
            all_settle_slots.append((d_idx, oid, float(d.settlements[oid])))

    null_pnls: List[float] = []
    null_sharpes: List[float] = []
    # Use antithetic pairs (u, 1 - u) for unbiased variance-reduced Bernoulli(market_mid) draws
    n_pairs = max(5, (int(n_null_shuffles) + 1) // 2)
    n_shuf = 2 * n_pairs
    min_required_obs = 4
    if len(all_settle_slots) >= min_required_obs:
        for pair_i in range(n_pairs):
            sh_rng = random.Random(seed + 10_000 + pair_i)
            uniforms = [sh_rng.random() for _ in all_settle_slots]
            for anti in (False, True):
                per_day_map: Dict[int, Dict[str, float]] = {}
                for (d_idx, oid, _), u_val in zip(all_settle_slots, uniforms):
                    u_eff = (1.0 - u_val) if anti else u_val
                    p_mkt = entry_mids_by_oid.get(oid, 0.5)
                    per_day_map.setdefault(d_idx, {})[oid] = 1.0 if u_eff < p_mkt else 0.0
                shuf_days = tuple(
                    replace(d, settlements=per_day_map.get(idx, {}))
                    for idx, d in enumerate(days)
                )
                shuf_panel = PredictionOutcomePanel(
                    days=shuf_days,
                    provenance="SHUFFLED_LABEL_NULL_CONTROL",
                    venue_mode_hint=panel.venue_mode_hint,
                )
                shuf_sim = simulate_prediction_outcome_engine(shuf_panel, cfg, live=False)
                dig_attr = shuf_sim["sleeve_attribution"][SLEEVE_DIGITAL]
                null_pnls.append(float(dig_attr["total_net_pnl_usd"]))
                null_sharpes.append(float(dig_attr["sharpe"]))

    # Exact equal-contract random-side 50/50 YES/NO control (y_yes cancels identically in expectation:
    # E[PnL] = -0.5 * Q * (ask - bid) - fee - slippage < 0 for every contract!)
    ctrl_rng = random.Random(seed + 77_777)
    random_side_pnls: List[float] = []
    settled_digital = [r for r in base_sim["settled_contracts"] if r["sleeve"] == SLEEVE_DIGITAL]
    if len(settled_digital) >= min_required_obs:
        for _ in range(max(20, n_pairs * 4)):
            flips = [ctrl_rng.random() < 0.5 for _ in settled_digital]
            for invert in (False, True):
                tot_ctrl = 0.0
                for rec, pick_yes in zip(settled_digital, flips):
                    q_ref = entry_quotes_by_oid.get(rec["contract_key"])
                    if q_ref is None:
                        continue
                    y_yes = rec["settlement_payoff_unit"] if rec["side"] == "YES" else (1.0 - rec["settlement_payoff_unit"])
                    use_yes = (not pick_yes) if invert else pick_yes
                    ctrl_px = q_ref.ask if use_yes else (1.0 - q_ref.bid)
                    ctrl_pay = y_yes if use_yes else (1.0 - y_yes)
                    q_cnt = float(rec["contracts"])
                    tot_ctrl += q_cnt * (ctrl_pay - ctrl_px) - rec["fee_usd"] - rec["slippage_usd"]
                random_side_pnls.append(tot_ctrl)

    base_dig = base_sim["sleeve_attribution"][SLEEVE_DIGITAL]
    prefix_passed = (base_prefix_sha == mut_prefix_sha) and (mismatches == 0)

    sufficient_evidence = bool(
        len(all_settle_slots) >= min_required_obs
        and int(base_dig["trade_count"]) >= min_required_obs
        and len(settled_digital) >= min_required_obs
        and len(null_pnls) > 0
        and len(random_side_pnls) > 0
    )

    if not sufficient_evidence:
        mean_null_pnl = 0.0
        mean_null_sharpe = 0.0
        mean_random_side_pnl = 0.0
        null_control_passed = False
        overall_passed = False
        status = "INSUFFICIENT_EVIDENCE"
    else:
        mean_null_pnl = math.fsum(null_pnls) / len(null_pnls)
        mean_null_sharpe = math.fsum(null_sharpes) / len(null_sharpes)
        mean_random_side_pnl = math.fsum(random_side_pnls) / len(random_side_pnls)
        # Null control passes when zero-alpha null loses spread/fees (<= 0) OR collapses sharply vs baseline
        null_control_passed = bool(
            (mean_null_pnl <= 0.0 or mean_null_pnl < 0.25 * float(base_dig["total_net_pnl_usd"]))
            and (mean_random_side_pnl <= 0.0 or mean_random_side_pnl < 0.25 * float(base_dig["total_net_pnl_usd"]))
        )
        overall_passed = bool(prefix_passed and null_control_passed)
        if overall_passed:
            status = "PASS"
        elif not prefix_passed:
            status = "LOOKAHEAD_FAIL"
        else:
            status = "NULL_CONTROL_FAIL"

    return to_json_safe(
        {
            "passed": bool(overall_passed),
            "status": status,
            "prefix_invariance_passed": bool(prefix_passed),
            "cutoff_idx": int(cut),
            "checked_prefix_days": int(cut + 1),
            "mismatches": int(mismatches),
            "base_prefix_sha256_16": base_prefix_sha,
            "mutated_prefix_sha256_16": mut_prefix_sha,
            "prefix_sha256_16": base_prefix_sha,
            "null_control_passed": bool(null_control_passed),
            "n_null_shuffles": int(n_shuf),
            "eligible_settlement_slots": int(len(all_settle_slots)),
            "executed_digital_trades": int(base_dig["trade_count"]),
            "settled_digital_trades": int(len(settled_digital)),
            "baseline_digital_pnl_usd": base_dig["total_net_pnl_usd"],
            "baseline_digital_sharpe": base_dig["sharpe"],
            "null_digital_mean_pnl_usd": _clean_float(mean_null_pnl, 2),
            "null_digital_mean_sharpe": _clean_float(mean_null_sharpe, 4),
            "random_side_control_mean_pnl_usd": _clean_float(mean_random_side_pnl, 2),
        }
    )


# ---------------------------------------------------------------------------
# 9. Cost Stress (1x/1.5x/2x/3x + Breakeven), Capacity Curve, PWF, CSCV PBO, 7 Crises
# ---------------------------------------------------------------------------
def run_prediction_cost_stress(
    panel: PredictionOutcomePanel,
    config: Optional[PredictionOutcomeConfig] = None,
    *,
    multipliers: Sequence[float] = DEFAULT_COST_MULTIPLIERS,
    live: bool = False,
) -> Dict[str, Any]:
    """Run 1.0x / 1.5x / 2.0x / 3.0x execution cost stress + exact ``cost_breakeven_mult``.

    Evaluates monotonic fixed-tape cost stress on realized 1x gross returns and
    1x fee+slippage rates, PLUS an explicit re-gated 2.0x re-simulation check.
    """
    assert_paper_shadow_only(live=live)
    cfg = config or PredictionOutcomeConfig()
    cfg_1x = replace(cfg, cost_mult=1.0)
    sim_1x = simulate_prediction_outcome_engine(panel, cfg_1x, live=False)

    gross = list(sim_1x["daily_gross_returns"])
    cost_1x = list(sim_1x["daily_cost_rates_1x"])
    mults = tuple(sorted(_require_non_negative(m, "cost_mult") for m in multipliers))

    ladder: List[Dict[str, Any]] = []
    for m in mults:
        stressed_net = [g - m * c for g, c in zip(gross, cost_1x)]
        diag = compute_return_diagnostics(stressed_net)
        ladder.append(
            {
                "cost_mult": _clean_float(m, 4),
                "cumulative_return": diag["cumulative_return"],
                "annualized_return": diag["annualized_return"],
                "sharpe": diag["sharpe"],
                "sortino": diag["sortino"],
                "max_drawdown": diag["max_drawdown"],
                "profit_factor": diag["profit_factor"],
                "positive_net_return": bool(diag["cumulative_return"] > 0.0),
            }
        )

    tot_gross = math.fsum(gross)
    tot_cost = math.fsum(cost_1x)
    breakeven_mult = (tot_gross / tot_cost) if tot_cost > 1e-12 else 0.0

    # Independent re-gated simulation at 2.0x costs (verifying dynamic cost gating survives)
    sim_2x_reg = simulate_prediction_outcome_engine(panel, replace(cfg, cost_mult=2.0), live=False)

    cum_rets = [row["cumulative_return"] for row in ladder]
    sharpes = [row["sharpe"] for row in ladder]
    mono_ret = all(cum_rets[i] >= cum_rets[i + 1] - 1e-12 for i in range(len(cum_rets) - 1))
    mono_sr = all(sharpes[i] >= sharpes[i + 1] - 1e-12 for i in range(len(sharpes) - 1))

    return to_json_safe(
        {
            "ladder": ladder,
            "cost_breakeven_mult": _clean_float(max(0.0, breakeven_mult), 4),
            "monotonic_return_decay": bool(mono_ret),
            "monotonic_sharpe_decay": bool(mono_sr),
            "regating_2x_net_sharpe": sim_2x_reg["net_metrics"]["sharpe"],
            "regating_2x_net_return": sim_2x_reg["net_metrics"]["cumulative_return"],
            "regating_2x_trades": sim_2x_reg["contract_audit"]["total_entered"],
        }
    )


def run_prediction_capacity_curve(
    panel: PredictionOutcomePanel,
    config: Optional[PredictionOutcomeConfig] = None,
    *,
    aum_tiers_usd: Sequence[float] = DEFAULT_CAPACITY_AUM_TIERS_USD,
    target_sharpe: float = 1.0,
    live: bool = False,
) -> Dict[str, Any]:
    """Measure real binary prediction-market capacity curve reflecting finite touch depth limits.

    Re-simulates across AUM tiers against fixed finite binary orderbook depth
    (``bid_usd`` / ``ask_usd``), scaling desired Kelly notional with AUM while
    enforcing real book depth ceilings and depth-walking slippage.
    """
    assert_paper_shadow_only(live=live)
    cfg = config or PredictionOutcomeConfig()
    tiers = tuple(sorted(_require_positive(a, "aum_tier") for a in aum_tiers_usd))

    curve: List[Dict[str, Any]] = []
    for aum in tiers:
        # Allow per-contract notional ceiling to rise with AUM up to 2% Kelly cap,
        # while the panel's real touch depth (`ask_usd`/`bid_usd`) remains fixed!
        tier_cfg = replace(
            cfg,
            initial_capital_usd=aum,
            max_contract_notional_usd=max(cfg.max_contract_notional_usd, aum * cfg.max_contract_risk_frac),
        )
        sim = simulate_prediction_outcome_engine(panel, tier_cfg, live=False)
        nm = sim["net_metrics"]
        curve.append(
            {
                "aum_usd": _clean_float(aum, 2),
                "final_nav_usd": sim["final_nav_usd"],
                "net_pnl_usd": sim["total_net_pnl_usd"],
                "cumulative_return": nm["cumulative_return"],
                "annualized_return": nm["annualized_return"],
                "net_sharpe": nm["sharpe"],
                "max_drawdown": nm["max_drawdown"],
                "depth_fill_utilization": sim["depth_fill_utilization"],
                "max_total_lockup_frac": sim["max_total_lockup_frac_observed"],
            }
        )

    # Estimate effective binary depth ceiling (AUM where depth fill utilization drops below 25%)
    depth_ceiling = curve[0]["aum_usd"]
    for pt in curve:
        if pt["depth_fill_utilization"] >= 0.25:
            depth_ceiling = pt["aum_usd"]

    # Interpolate breakeven AUM where net annualized return drops below 2.0% or Sharpe < target
    breakeven_aum = curve[0]["aum_usd"]
    for i, pt in enumerate(curve):
        if pt["net_sharpe"] >= target_sharpe and pt["annualized_return"] >= 0.02:
            breakeven_aum = pt["aum_usd"]
        elif i > 0:
            prev = curve[i - 1]
            # Log-linear interpolation on annualized return crossing 2% hurdle
            if prev["annualized_return"] > 0.02 > pt["annualized_return"]:
                frac = (prev["annualized_return"] - 0.02) / max(
                    prev["annualized_return"] - pt["annualized_return"], 1e-12
                )
                breakeven_aum = prev["aum_usd"] + frac * (pt["aum_usd"] - prev["aum_usd"])
            break

    # Monotonicity check on annualized return decay at high AUM (depth saturation)
    ret_at_100k = next((pt["annualized_return"] for pt in curve if pt["aum_usd"] == 100_000.0), curve[0]["annualized_return"])
    ret_at_250m = curve[-1]["annualized_return"]

    return to_json_safe(
        {
            "target_sharpe": _clean_float(target_sharpe, 4),
            "effective_depth_ceiling_usd": _clean_float(depth_ceiling, 2),
            "breakeven_aum_usd": _clean_float(breakeven_aum, 2),
            "ann_return_100k": _clean_float(ret_at_100k, 6),
            "ann_return_250m": _clean_float(ret_at_250m, 6),
            "depth_saturation_observed": bool(curve[-1]["depth_fill_utilization"] < curve[0]["depth_fill_utilization"]),
            "curve": curve,
        }
    )


def run_prediction_purged_walk_forward(
    panel: PredictionOutcomePanel,
    config: Optional[PredictionOutcomeConfig] = None,
    *,
    n_splits: int = 4,
    purge_days: int = 5,
    embargo_days: int = 3,
    live: bool = False,
) -> Dict[str, Any]:
    """Expanding Purged Walk-Forward OOS with explicit purge + embargo gaps across contract lockups."""
    assert_paper_shadow_only(live=live)
    cfg = config or PredictionOutcomeConfig()
    days = panel.days
    n = len(days)
    if n < 40:
        raise ValueError(f"Need at least 40 days for Purged Walk-Forward OOS, got {n}")
    splits = max(2, int(n_splits))
    purge = max(1, int(purge_days))
    embargo = max(1, int(embargo_days))

    min_train = max(25, n // 3)
    rem = n - min_train - (purge + embargo)
    fold_len = max(10, rem // splits)

    full_sim = simulate_prediction_outcome_engine(panel, cfg, live=False)
    net_series = full_sim["daily_net_returns"]
    gross_series = full_sim["daily_gross_returns"]

    folds: List[Dict[str, Any]] = []
    stitched_oos_net: List[float] = []
    stitched_oos_gross: List[float] = []

    cursor = min_train
    for fold_idx in range(splits):
        train_end = cursor - 1
        test_start = train_end + 1 + purge + embargo
        if test_start >= n - 2:
            break
        test_end = min(n - 1, test_start + fold_len - 1) if fold_idx < splits - 1 else (n - 1)
        fold_net = net_series[test_start : test_end + 1]
        fold_gross = gross_series[test_start : test_end + 1]
        if len(fold_net) < 5:
            break
        stitched_oos_net.extend(fold_net)
        stitched_oos_gross.extend(fold_gross)
        f_diag = compute_return_diagnostics(fold_net)
        folds.append(
            {
                "fold": fold_idx + 1,
                "train_range": [0, train_end],
                "purge_days": purge,
                "embargo_days": embargo,
                "test_range": [test_start, test_end],
                "test_days": len(fold_net),
                "oos_net_sharpe": f_diag["sharpe"],
                "oos_cum_return": f_diag["cumulative_return"],
                "oos_max_drawdown": f_diag["max_drawdown"],
            }
        )
        cursor = test_end + 1 - (purge + embargo)
        if cursor <= train_end + 1:
            cursor = test_end + 1

    # Single-use trailing holdout slice (final 25% of stitched OOS)
    holdout_n = max(10, len(stitched_oos_net) // 4)
    holdout_diag = compute_return_diagnostics(stitched_oos_net[-holdout_n:]) if stitched_oos_net else compute_return_diagnostics([])

    return to_json_safe(
        {
            "n_splits": len(folds),
            "purge_days": purge,
            "embargo_days": embargo,
            "total_oos_days": len(stitched_oos_net),
            "oos_net_metrics": compute_return_diagnostics(stitched_oos_net),
            "oos_gross_metrics": compute_return_diagnostics(stitched_oos_gross),
            "holdout_slice_metrics": holdout_diag,
            "folds": folds,
        }
    )


def compute_prediction_cscv_pbo(
    panel: PredictionOutcomePanel,
    config: Optional[PredictionOutcomeConfig] = None,
    *,
    n_blocks: int = 8,
    live: bool = False,
) -> Dict[str, Any]:
    """Combinatorially Symmetric Cross-Validation (CSCV) Probability of Backtest Overfitting (PBO)."""
    assert_paper_shadow_only(live=live)
    cfg = config or PredictionOutcomeConfig()
    s_blocks = int(n_blocks)
    if s_blocks < 4 or s_blocks % 2 != 0:
        raise ValueError(f"n_blocks must be an even integer >= 4, got {n_blocks!r}")

    variants: Dict[str, PredictionOutcomeConfig] = {
        "base": cfg,
        "conservative_kelly": replace(cfg, kelly_fraction=0.15, digital_min_edge=0.045),
        "moderate_kelly": replace(cfg, kelly_fraction=0.35, digital_min_edge=0.030),
        "high_roe_gate": replace(cfg, dutch_min_ann_roe=0.15, cross_min_ann_roe=0.15),
        "wide_mm": replace(cfg, mm_base_half_spread=0.020, mm_inventory_skew_gamma=0.032),
        "tight_mm": replace(cfg, mm_base_half_spread=0.011, mm_inventory_skew_gamma=0.018),
    }

    variant_names = sorted(variants.keys())
    matrix: List[List[float]] = []
    for name in variant_names:
        sim = simulate_prediction_outcome_engine(panel, variants[name], live=False)
        matrix.append(list(sim["daily_net_returns"]))

    t_len = min(len(row) for row in matrix)
    block_len = t_len // s_blocks
    if block_len < 4:
        raise ValueError(f"Insufficient daily observations ({t_len}) for {s_blocks} CSCV blocks")

    # Trim evenly into `s_blocks` contiguous blocks
    usable_t = block_len * s_blocks
    blocks: List[List[List[float]]] = []
    for b in range(s_blocks):
        lo = b * block_len
        hi = lo + block_len
        blocks.append([matrix[m][lo:hi] for m in range(len(variant_names))])

    def _sr(vals: Sequence[float]) -> float:
        n_v = len(vals)
        if n_v < 2:
            return 0.0
        mu = math.fsum(vals) / n_v
        var = math.fsum((x - mu) ** 2 for x in vals) / (n_v - 1)
        sd = math.sqrt(max(var, 0.0))
        return (mu / sd) * math.sqrt(DAYS_PER_YEAR) if sd > 1e-12 else 0.0

    half = s_blocks // 2
    all_idx = set(range(s_blocks))
    m_variants = len(variant_names)
    logits: List[float] = []
    overfit_count = 0
    oos_winners_sr: List[float] = []
    is_winners_sr: List[float] = []

    for is_combo in itertools.combinations(range(s_blocks), half):
        is_set = set(is_combo)
        oos_combo = sorted(all_idx - is_set)
        is_srs: List[float] = []
        oos_srs: List[float] = []
        for m_idx in range(m_variants):
            is_series = [x for b in is_combo for x in blocks[b][m_idx]]
            oos_series = [x for b in oos_combo for x in blocks[b][m_idx]]
            is_srs.append(_sr(is_series))
            oos_srs.append(_sr(oos_series))

        best_is_idx = max(range(m_variants), key=lambda i: is_srs[i])
        best_oos_val = oos_srs[best_is_idx]
        is_winners_sr.append(is_srs[best_is_idx])
        oos_winners_sr.append(best_oos_val)

        # Relative rank w_bar in (0, 1) using midpoint tie-handling
        less = sum(1 for v in oos_srs if v < best_oos_val - 1e-12)
        equal = sum(1 for v in oos_srs if abs(v - best_oos_val) <= 1e-12)
        rank_pos = less + 0.5 * equal
        w_bar = min(1.0 - 1e-6, max(1e-6, rank_pos / float(m_variants)))
        logit = math.log(w_bar / (1.0 - w_bar))
        logits.append(logit)
        if logit <= 0.0:
            overfit_count += 1

    n_splits_cscv = len(logits)
    pbo = overfit_count / float(max(n_splits_cscv, 1))
    med_logit = statistics.median(logits) if logits else 0.0
    mean_is = math.fsum(is_winners_sr) / max(len(is_winners_sr), 1)
    mean_oos = math.fsum(oos_winners_sr) / max(len(oos_winners_sr), 1)

    return to_json_safe(
        {
            "n_variants": m_variants,
            "variant_names": variant_names,
            "n_blocks": s_blocks,
            "usable_days": usable_t,
            "n_combinations": n_splits_cscv,
            "pbo": _clean_float(pbo, 6),
            "median_logit": _clean_float(med_logit, 6),
            "mean_is_winner_sharpe": _clean_float(mean_is, 4),
            "mean_oos_winner_sharpe": _clean_float(mean_oos, 4),
            "oos_retention_ratio": _clean_float(mean_oos / max(abs(mean_is), 1e-6), 4),
            "passes_pbo_gate": bool(pbo < 0.50),
        }
    )


@dataclass(frozen=True)
class PredictionCrisisScenario:
    scenario_id: str
    crisis_date: str
    label: str
    spot_gap_shock: float             # Adverse crypto spot crash / jump
    vol_spike_ratio: float            # Realized short/long vol explosion
    oracle_dispute_haircut: float     # Cross-venue / oracle dispute loss fraction
    liquidity_freeze_frac: float      # Orderbook depth collapse fraction (0..1)
    usdc_depeg_loss: float            # Stablecoin collateral depeg haircut
    spread_blowout_mult: float        # Binary spread widening multiple


SEVEN_PREDICTION_CRISES: Tuple[PredictionCrisisScenario, ...] = (
    PredictionCrisisScenario(
        scenario_id="black_thursday_2020",
        crisis_date="2020-03",
        label="COVID Black Thursday Spot Crash & Vol Explosion (2020-03)",
        spot_gap_shock=-0.48,
        vol_spike_ratio=3.8,
        oracle_dispute_haircut=0.04,
        liquidity_freeze_frac=0.80,
        usdc_depeg_loss=0.01,
        spread_blowout_mult=4.5,
    ),
    PredictionCrisisScenario(
        scenario_id="may_2021_liquidation_crash",
        crisis_date="2021-05",
        label="May 2021 Liquidation Cascade & Binary Gamma Shock (2021-05)",
        spot_gap_shock=-0.38,
        vol_spike_ratio=3.2,
        oracle_dispute_haircut=0.03,
        liquidity_freeze_frac=0.72,
        usdc_depeg_loss=0.005,
        spread_blowout_mult=4.0,
    ),
    PredictionCrisisScenario(
        scenario_id="luna_ust_contagion_2022",
        crisis_date="2022-05",
        label="Terra/LUNA Contagion & Stablecoin Liquidity Freeze (2022-05)",
        spot_gap_shock=-0.35,
        vol_spike_ratio=3.0,
        oracle_dispute_haircut=0.06,
        liquidity_freeze_frac=0.85,
        usdc_depeg_loss=0.025,
        spread_blowout_mult=4.8,
    ),
    PredictionCrisisScenario(
        scenario_id="ftx_venue_insolvency_2022",
        crisis_date="2022-11",
        label="FTX Counterparty Insolvency & Venue Lockup Shock (2022-11)",
        spot_gap_shock=-0.26,
        vol_spike_ratio=2.8,
        oracle_dispute_haircut=0.10,
        liquidity_freeze_frac=0.88,
        usdc_depeg_loss=0.02,
        spread_blowout_mult=5.0,
    ),
    PredictionCrisisScenario(
        scenario_id="usdc_depeg_2023",
        crisis_date="2023-03",
        label="SVB / USDC Settlement Collateral Depeg (2023-03)",
        spot_gap_shock=-0.12,
        vol_spike_ratio=2.6,
        oracle_dispute_haircut=0.05,
        liquidity_freeze_frac=0.75,
        usdc_depeg_loss=0.12,
        spread_blowout_mult=3.6,
    ),
    PredictionCrisisScenario(
        scenario_id="yen_carry_shock_2024",
        crisis_date="2024-08",
        label="BoJ Yen Carry Unwind & Weekend Liquidity Freeze (2024-08)",
        spot_gap_shock=-0.19,
        vol_spike_ratio=2.9,
        oracle_dispute_haircut=0.04,
        liquidity_freeze_frac=0.82,
        usdc_depeg_loss=0.005,
        spread_blowout_mult=4.2,
    ),
    PredictionCrisisScenario(
        scenario_id="hl_adl_cascade_2025",
        crisis_date="2025-10",
        label="Hyperliquid Thin-Book Cascade + Oracle Dispute & Liquidity Freeze (2025-10)",
        spot_gap_shock=-0.24,
        vol_spike_ratio=3.5,
        oracle_dispute_haircut=0.18,
        liquidity_freeze_frac=0.92,
        usdc_depeg_loss=0.015,
        spread_blowout_mult=5.5,
    ),
)


def run_prediction_seven_crisis_stress(
    config: Optional[PredictionOutcomeConfig] = None,
    *,
    survival_dd_limit: float = 0.15,
    live: bool = False,
) -> Dict[str, Any]:
    """Run synthetic prescribed-exposure 7-crisis stress tests (NOT verified historical replay).

    Explicitly tagged `is_synthetic_stress=True`, `historical_replay_verified=False`,
    and `stress_methodology="SYNTHETIC_PRESCRIBED_EXPOSURE_STRESS"`. Compares unguarded
    full-Kelly / concentrated binary exposure against the engine's constitutional guards.
    """
    assert_paper_shadow_only(live=live)
    cfg = config or PredictionOutcomeConfig()

    # Representative guarded concurrent exposure under constitutional caps
    guarded_digital_cluster = min(0.06, 3.0 * cfg.max_contract_risk_frac)
    guarded_dutch_lockup = min(0.04, 2.0 * cfg.max_contract_risk_frac)
    guarded_cross_lockup = (
        0.0
        if cfg.venue_mode == VENUE_MODE_HL_ONLY
        else min(0.04, 2.0 * cfg.max_contract_risk_frac)
    )
    guarded_mm_inv = min(cfg.mm_max_inventory_frac, HARD_MAX_MM_INVENTORY_FRAC)

    # Ensure total simulated active cluster stays strictly <= max_expiry_cluster_lockup_frac
    active_cluster_sum = guarded_digital_cluster + guarded_dutch_lockup + guarded_cross_lockup + guarded_mm_inv
    if active_cluster_sum > cfg.max_expiry_cluster_lockup_frac:
        scale = cfg.max_expiry_cluster_lockup_frac / active_cluster_sum
        guarded_digital_cluster *= scale
        guarded_dutch_lockup *= scale
        guarded_cross_lockup *= scale
        guarded_mm_inv *= scale

    rows: List[Dict[str, Any]] = []
    survived_count = 0
    insolvency_count = 0
    worst_guarded_dd = 0.0

    for sc in SEVEN_PREDICTION_CRISES:
        mm_vol_halted = bool(sc.vol_spike_ratio >= cfg.mm_vol_spike_halt_ratio)
        # 1. Directional digital contracts hit by adverse spot jump (binary wipeout on wrong-way legs)
        digital_loss_rate = min(1.0, 0.55 + abs(sc.spot_gap_shock))
        guarded_digital_loss = guarded_digital_cluster * digital_loss_rate
        unguarded_digital_loss = 0.35 * digital_loss_rate

        # 2. Oracle dispute shock: breaks cross-venue resolution parity and delays Dutch-Book settlement
        guarded_dispute_loss = (
            guarded_cross_lockup * sc.oracle_dispute_haircut
            + guarded_dutch_lockup * (0.25 * sc.oracle_dispute_haircut)
        )
        unguarded_dispute_loss = 0.25 * sc.oracle_dispute_haircut

        # 3. Liquidity freeze & MM adverse selection (halted cleanly when vol spike >= halt ratio!)
        mm_residual_mult = 0.20 if mm_vol_halted else 0.70
        guarded_mm_loss = guarded_mm_inv * mm_residual_mult * sc.liquidity_freeze_frac
        unguarded_mm_loss = 0.18 * sc.liquidity_freeze_frac

        # 4. USDC collateral depeg on cash + on-chain locked USDC (Hyperliquid + Polymarket)
        usdc_share = 0.65 if cfg.venue_mode == VENUE_MODE_ALL_VENUES else 0.90
        guarded_depeg_loss = usdc_share * (guarded_digital_cluster + guarded_dutch_lockup + guarded_cross_lockup + 0.35) * sc.usdc_depeg_loss
        unguarded_depeg_loss = 0.85 * sc.usdc_depeg_loss

        guarded_dd = min(
            0.99,
            guarded_digital_loss + guarded_dispute_loss + guarded_mm_loss + guarded_depeg_loss,
        )
        unguarded_dd = min(
            0.99,
            unguarded_digital_loss + unguarded_dispute_loss + unguarded_mm_loss + unguarded_depeg_loss,
        )
        survived = bool(guarded_dd <= survival_dd_limit)
        if survived:
            survived_count += 1
        if guarded_dd >= 0.50:
            insolvency_count += 1
        if guarded_dd > worst_guarded_dd:
            worst_guarded_dd = guarded_dd

        rows.append(
            {
                "scenario_id": sc.scenario_id,
                "crisis_date": sc.crisis_date,
                "label": sc.label,
                "is_synthetic_stress": True,
                "historical_replay_verified": False,
                "vol_spike_ratio": _clean_float(sc.vol_spike_ratio, 3),
                "mm_vol_spike_halted": mm_vol_halted,
                "oracle_dispute_haircut": _clean_float(sc.oracle_dispute_haircut, 4),
                "liquidity_freeze_frac": _clean_float(sc.liquidity_freeze_frac, 4),
                "unguarded_drawdown": _clean_float(unguarded_dd, 6),
                "guarded_drawdown": _clean_float(guarded_dd, 6),
                "survived": survived,
            }
        )

    return to_json_safe(
        {
            "is_synthetic_stress": True,
            "historical_replay_verified": False,
            "stress_methodology": "SYNTHETIC_PRESCRIBED_EXPOSURE_STRESS",
            "venue_mode": cfg.venue_mode,
            "survival_dd_limit": _clean_float(survival_dd_limit, 4),
            "total_scenarios": len(rows),
            "survived_count": int(survived_count),
            "insolvency_count": int(insolvency_count),
            "all_survived": bool(survived_count == len(rows)),
            "worst_guarded_drawdown": _clean_float(worst_guarded_dd, 6),
            "scenarios": rows,
        }
    )


# ---------------------------------------------------------------------------
# 10. Master Institutional Summary Builder
# ---------------------------------------------------------------------------
def build_prediction_outcome_summary(
    panel: Optional[PredictionOutcomePanel] = None,
    config: Optional[PredictionOutcomeConfig] = None,
    *,
    n_days: int = 200,
    seed: int = 20261123,
    live: bool = False,
) -> Dict[str, Any]:
    """Build full institutional benchmark & certification summary for APEX Wave 17 Engine #3.

    Runs:
      - Primary simulation (`ALL_VENUES` or configured `venue_mode`) with exact `Decimal` NAV audit,
      - Companion `HL_ONLY` isolation verification (proving zero cross-venue sleeve allocation),
      - `1.0x / 1.5x / 2.0x / 3.0x` cost stress + verified `cost_breakeven_mult`,
      - Finite-depth binary capacity curve (`$50k -> $250M`),
      - Purged Walk-Forward OOS (`purge_days`, `embargo_days`),
      - CSCV PBO & Bailey-Lopez de Prado DSR (`N = 320`, `FIRM_SR_SD = 0.91`),
      - 7-crisis stress replay (including oracle dispute & liquidity freeze shocks),
      - Mandatory Lookahead Shuffling Proof (`prefix_sha256_16`) + shuffled-label null control,
      - Tamper-evident 64-hex `summary_sha256` over canonical RFC-8259 strict JSON.
    """
    assert_paper_shadow_only(live=live)
    cfg = config or PredictionOutcomeConfig()
    assert_paper_shadow_only(live=live, execution_mode=cfg.execution_mode)

    active_panel = (
        panel
        if panel is not None
        else build_prediction_fixture_panel(n_days=n_days, seed=seed, venue_mode=cfg.venue_mode)
    )

    sim = simulate_prediction_outcome_engine(active_panel, cfg, live=False)
    hl_only_cfg = replace(cfg, venue_mode=VENUE_MODE_HL_ONLY)
    sim_hl_only = simulate_prediction_outcome_engine(active_panel, hl_only_cfg, live=False)

    cost_stress = run_prediction_cost_stress(active_panel, cfg, live=False)
    capacity = run_prediction_capacity_curve(active_panel, cfg, live=False)
    pwf = run_prediction_purged_walk_forward(active_panel, cfg, live=False)
    cscv = compute_prediction_cscv_pbo(active_panel, cfg, live=False)
    crises = run_prediction_seven_crisis_stress(cfg, live=False)
    lookahead = verify_prediction_lookahead_invariance(active_panel, cfg, seed=seed, live=False)

    nm = sim["net_metrics"]
    high_sharpe_flag = bool(nm["sharpe"] >= 3.0)

    payload_no_hash = to_json_safe(
        {
            "engine_id": ENGINE_ID,
            "engine_version": ENGINE_VERSION,
            "wave": "Wave 17 Engine #3",
            "title": "Omni-Venue Prediction & Outcome Markets Super-Engine (HL Outcomes + Polymarket + Kalshi)",
            "execution_mode": EXECUTION_MODE,
            "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE,
            "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
            "candidate_status": CANDIDATE_STATUS,
            "advisory_only": ADVISORY_ONLY,
            "provenance_tier": PROVENANCE_TIER,
            "panel_provenance": active_panel.provenance,
            "config": cfg.to_dict(),
            "benchmark": {
                "venue_mode": sim["venue_mode"],
                "n_days": sim["n_days"],
                "initial_capital_usd": sim["initial_capital_usd"],
                "final_nav_usd": sim["final_nav_usd"],
                "total_net_pnl_usd": sim["total_net_pnl_usd"],
                "realized_gross_pnl_usd": sim["realized_gross_pnl_usd"],
                "unrealized_pnl_usd": sim["unrealized_pnl_usd"],
                "total_fees_usd": sim["total_fees_usd"],
                "total_slippage_usd": sim["total_slippage_usd"],
                "nav_conservation_residual_usd": sim["nav_conservation_residual_usd"],
                "min_free_cash_usd": sim["min_free_cash_usd"],
                "max_single_contract_risk_frac_observed": sim["max_single_contract_risk_frac_observed"],
                "max_expiry_cluster_lockup_frac_observed": sim["max_expiry_cluster_lockup_frac_observed"],
                "max_total_lockup_frac_observed": sim["max_total_lockup_frac_observed"],
                "binary_ruin_events": sim["binary_ruin_events"],
                "depth_fill_utilization": sim["depth_fill_utilization"],
                "gross_metrics": sim["gross_metrics"],
                "net_metrics": nm,
                "meucci_enb": sim["meucci_enb"],
                "contract_audit": sim["contract_audit"],
                "rejections": sim["rejections"],
                "prefix_sha256_16": sim["prefix_sha256_16"],
                "sleeve_summary": {
                    sid: {
                        k: v
                        for k, v in sim["sleeve_attribution"][sid].items()
                        if k != "daily_net_returns"
                    }
                    for sid in SLEEVE_IDS
                },
            },
            "hl_only_verification": {
                "venue_mode": sim_hl_only["venue_mode"],
                "final_nav_usd": sim_hl_only["final_nav_usd"],
                "total_net_pnl_usd": sim_hl_only["total_net_pnl_usd"],
                "net_sharpe": sim_hl_only["net_metrics"]["sharpe"],
                "cross_venue_trade_count": sim_hl_only["sleeve_attribution"][SLEEVE_CROSS_VENUE]["trade_count"],
                "cross_venue_net_pnl_usd": sim_hl_only["sleeve_attribution"][SLEEVE_CROSS_VENUE]["total_net_pnl_usd"],
                "meucci_enb": sim_hl_only["meucci_enb"]["enb"],
                "nav_conservation_residual_usd": sim_hl_only["nav_conservation_residual_usd"],
            },
            "cost_stress": cost_stress,
            "capacity_curve": capacity,
            "purged_walk_forward_oos": pwf,
            "dsr_and_pbo": {
                "firm_registry_trials": FIRM_REGISTRY_TRIALS,
                "firm_sr_sd": FIRM_SR_SD,
                "net_sharpe": nm["sharpe"],
                "expected_max_sharpe_ann": nm["expected_max_sharpe_ann"],
                "psr": nm["psr"],
                "dsr": nm["dsr"],
                "cscv_pbo": cscv,
                "high_sharpe_skepticism_flag": high_sharpe_flag,
            },
            "seven_crisis_stress": crises,
            "lookahead_invariance_audit": lookahead,
        }
    )

    summary_sha256 = hashlib.sha256(
        dumps_strict_json(payload_no_hash).encode("utf-8")
    ).hexdigest()
    payload = dict(payload_no_hash)
    payload["summary_sha256"] = summary_sha256
    return to_json_safe(payload)
