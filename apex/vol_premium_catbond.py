"""Track F #4 — Re-Registered Wing-Hedged Cat-Bond Vol-Selling Desk (`vol_premium`).

Pure, causal, deterministic, exact-`Decimal` offline research & shadow engine
re-registering HL_EDGE #118 (`vol_premium`) per `docs/APEX_MASTER_STRATEGY.md`
Sections 7 & 14C (Top-10 #4) and `docs/pending/vol_premium_deribit_wing_hedge.md`.

Why this exists:
  Original HL_EDGE #118 (`apex/vol_premium.py`) sold 7-day ATM straddles at 1.0x
  notional with only a 10% OTM put hedge (leaving upside calls completely uncapped)
  and zero regime gating. It earned Sharpe 1.13 (+14.6%/yr, book-less-control
  t = 3.81) on BVOL proxy data, failing ONLY on tail drawdown (22.3% maxDD,
  Monte Carlo p95 drawdown 50.0%, 12/110 weeks lost > 5%).

Re-registered Cat-Bond design:
  1. Half the original vol target (`VOL_TARGET_SCALE = 0.50` vs 1.00).
  2. Mandatory 4-leg wing-hedged structure (iron condor / wing-hedged short strangle
     with 10–15 delta long OTM put AND long OTM call wings paid out of short premium),
     proving a strict mathematical single-expiry max-loss cap for ALL ST >= 0.
  3. Strictly causal Calm-Uptrend + Box-Stress Regime Gate: open new tranches ONLY
     when BTC close > rising 200-day MA (MA200_SLOPE > 0) AND Box-spread stress
     < 100 bp over T-bill. Missing/stale stress or warmup bars fail closed.
  4. Realistic Deribit linear (USDC) & inverse (coin) European option fee model
     (3 bp underlying capped at 12.5% of option premium on open; 1.5 bp capped at
     12.5% of intrinsic on ITM expiry; Audit V09 `apex/venue_profiles.py`) plus
     4-leg executable bid/ask spread crossing (zero mid fills).
  5. Strict European-style enforcement: any American or non-European option is
     rejected fail-closed (`AmericanOptionRejectedError`).

Hard invariants:
  - `PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`. Zero `apex.live`,
    zero network I/O, zero key access, zero order paths.
  - Exact `decimal.Decimal` arithmetic (50-digit context); raw `float`, `bool`,
    `NaN`, `sNaN`, `Inf`, `-Inf`, negative vol/prices, crossed quotes, and invalid
    strike ordering fail closed.
  - Development window (`2023-06-01..2025-06-30`) ONLY by default; holdout
    (`2025-07-01..2026-09-30`) stays LOCKED until registration merges into HL_EDGE.
  - BVOL proxy runs are stamped `BVOL_PROXY_NOT_REAL_DERIBIT_CHAIN` (pending owner
    Deribit account for real 4-leg option-chain validation).

CLI:
  python -m apex.vol_premium_catbond [--data-dir path/to/data] [--offline-sample] [--json]
"""
from __future__ import annotations

import argparse
import functools
import hashlib
import hmac
import json
from dataclasses import dataclass
from decimal import Context, Decimal, InvalidOperation, ROUND_HALF_EVEN, localcontext
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from apex.trials import REGISTRY_TRIALS

# --------------------------------------------------------------------------- safety & schema markers
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
SCHEMA: str = "apex.vol_premium_catbond.v1"

DATA_SOURCE_PROXY: str = "BVOL_PROXY_NOT_REAL_DERIBIT_CHAIN"
DATA_SOURCE_DERIBIT: str = "DERIBIT_ORDERBOOK_QUOTES"
BOX_STRESS_SOURCE_PROXY: str = "CAUSAL_VOL_STRESS_PROXY_PENDING_R1_BOX_TAPE"
BOX_STRESS_SOURCE_BASELINE: str = "NY_FED_CALM_35BP_BASELINE_BTC_GATE_ISOLATION"
BOX_STRESS_SOURCE_RECORDED: str = "RECORDED_BOX_SPREAD_TAPE"

PROXY_BANNER: str = (
    "PROXY ONLY (BVOL_PROXY_NOT_REAL_DERIBIT_CHAIN): Black-Scholes priced on Binance BVOL "
    "with explicit wing skew & Deribit 4-leg fee/spread haircuts, NOT real Deribit option-chain "
    "orderbooks. Passing motivates Deribit chain collection once owner opens Deribit account; "
    "never authorizes live orders."
)

# --------------------------------------------------------------------------- numeric context & constants
_CALC_PREC: int = 34
_CALC_CTX = Context(prec=_CALC_PREC)

_ZERO = Decimal("0")
_ONE = Decimal("1")
_TWO = Decimal("2")
_HALF = Decimal("0.5")
_HUNDRED = Decimal("100")
_TEN_THOUSAND = Decimal("10000")
_MAX_ABS = Decimal("1e18")

_Q2 = Decimal("0.01")
_Q4 = Decimal("0.0001")
_Q6 = Decimal("0.000001")
_Q8 = Decimal("0.00000001")

_PI = Decimal("3.1415926535897932384626433832795028841972")
_SQRT2 = Decimal("1.4142135623730950488016887242096980785697")
_SQRT_PI = Decimal("1.7724538509055160272981674833411451827975")
_TWO_OVER_SQRT_PI = Decimal("1.1283791670955125738961589031215451716881")
_INV_SQRT_2PI = Decimal("0.3989422804014326779399460599343818684759")
_EULER_GAMMA = Decimal("0.5772156649015328606065120900824024310422")
_E = Decimal("2.7182818284590452353602874713526624977572")

DAY_COUNT_365 = Decimal("365")
SQRT_365 = _CALC_CTX.sqrt(DAY_COUNT_365)
FIRM_SR_SD = Decimal("0.91")  # docs/GROUND_TRUTH.md §5 (interquartile firm cross-trial SR SD)
FIRM_VAR_SR_DAILY = (FIRM_SR_SD * FIRM_SR_SD) / DAY_COUNT_365

# Splits matching HL_EDGE #118 (holdout strictly locked by default)
DEV_START: str = "2023-06-01"
DEV_END: str = "2025-06-30"
HOLDOUT_START: str = "2025-07-01"
HOLDOUT_END: str = "2026-09-30"

COINS: Tuple[str, ...] = ("BTC", "ETH")
DEFAULT_TENOR_DAYS: int = 7
REALIZED_VOL_WINDOW: int = 30

# Sizing & structure constants (fixed before any run)
LEGACY_VOL_TARGET_SCALE = Decimal("1.00")
HALF_VOL_TARGET_SCALE = Decimal("0.50")       # Half of HL_EDGE #118 vol target
DEFAULT_SHORT_DELTA = Decimal("0.35")         # 35-delta short strangle body
ATM_SHORT_DELTA = Decimal("0.50")             # 50-delta ATM iron butterfly option
DEFAULT_WING_DELTA = Decimal("0.12")          # 12-delta long OTM wings (inside 10-15d band)
WING_DELTA_MIN = Decimal("0.05")
WING_DELTA_MAX = Decimal("0.20")
LEGACY_PUT_OTM_FRAC = Decimal("0.10")         # #118 10% OTM put only
MAX_SINGLE_TRANCHE_LOSS_FRAC = Decimal("0.015")  # <= 1.5% worst-case single coin-tranche loss

# Calm-uptrend + Box-stress regime gate constants
BTC_MA200_WINDOW: int = 200
BTC_MA200_SLOPE_LAG: int = 20                 # MA200[t] / MA200[t-20] - 1 > 0
BOX_STRESS_THRESHOLD_BP = Decimal("100")      # Strict < 100 bp required to sell vol
NY_FED_BASELINE_BOX_STRESS_BP = Decimal("35") # NY Fed 1996-2023 average SPX box over T-bills

# Deribit verified European option fee model (Audit V09, apex/venue_profiles.py:102)
DERIBIT_OPEN_FEE_UNDERLYING_FRAC = Decimal("0.0003")       # 3.0 bp of underlying
DERIBIT_DELIVERY_FEE_UNDERLYING_FRAC = Decimal("0.00015")  # 1.5 bp of underlying (ITM expiry)
DERIBIT_FEE_PREMIUM_CAP_FRAC = Decimal("0.125")            # Capped at 12.5% of option premium / intrinsic
DEFAULT_MAX_QUOTE_AGE_MS: int = 3_600_000                  # 1 hour

# Proxy BVOL 4-leg spread & skew assumptions (explicitly stricter than #118)
PROXY_SELL_IV_HAIRCUT_PTS = Decimal("1.5")     # Vol pts below BVOL for short legs (half-spread)
PROXY_BUY_WING_IV_HAIRCUT_PTS = Decimal("2.5") # Vol pts above wing IV for long wings (wider wing spread)
PROXY_BASE_PUT_SKEW = Decimal("0.15")          # +15% IV skew on OTM put wing in base case
PROXY_BASE_CALL_SKEW = Decimal("0.10")         # +10% IV smile on OTM call wing in base case
PROXY_STRESS_PUT_SKEW = Decimal("0.25")        # +25% put wing skew stress
PROXY_STRESS_CALL_SKEW = Decimal("0.20")       # +20% call wing smile stress

# Pass bar (docs/pending/vol_premium_deribit_wing_hedge.md §2)
DEV_SHARPE_BAR = Decimal("0.75")
DEV_T_VS_CONTROL_BAR = Decimal("2.00")
DEV_MAX_DD_BAR = Decimal("0.12")
DEV_WORST_WEEK_BAR = Decimal("-0.03")

ALLOWED_SETTLEMENT_MODES: frozenset[str] = frozenset({"LINEAR_USDC", "INVERSE_COIN"})
ALLOWED_OPTION_TYPES: frozenset[str] = frozenset({"C", "P"})


# --------------------------------------------------------------------------- exceptions
class CatBondValidationError(ValueError):
    """Fail-closed validation error carrying a deterministic machine-readable code."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"[{code}] {message}")


class AmericanOptionRejectedError(CatBondValidationError):
    """Raised unconditionally whenever a non-European option enters pricing or settlement."""

    def __init__(self, style: str, leg_name: str = "option") -> None:
        super().__init__(
            "AMERICAN_OPTION_ASSIGNMENT_RISK",
            f"{leg_name} exercise_style={style!r} rejected fail-closed; European-style options ONLY.",
        )


# --------------------------------------------------------------------------- strict Decimal helpers
def _require_decimal(
    value: Any,
    *,
    name: str,
    allow_zero: bool = True,
    allow_negative: bool = False,
) -> Decimal:
    """Reject raw Python floats, bools, NaN, sNaN, Inf, -Inf, and out-of-range values fail-closed."""
    if isinstance(value, bool):
        raise CatBondValidationError("INVALID_TYPE_BOOL", f"{name} must be Decimal/int/str, got bool.")
    if isinstance(value, float):
        raise CatBondValidationError(
            "RAW_FLOAT_REJECTED",
            f"{name} received raw Python float ({value!r}); pass exact Decimal or str.",
        )
    if isinstance(value, Decimal):
        dec = value
    elif isinstance(value, int):
        dec = Decimal(value)
    elif isinstance(value, str):
        s = value.strip()
        if not s:
            raise CatBondValidationError("EMPTY_DECIMAL_STRING", f"{name} is empty string.")
        try:
            dec = Decimal(s)
        except InvalidOperation as exc:
            raise CatBondValidationError("INVALID_DECIMAL", f"{name}={value!r} is not a valid Decimal.") from exc
    else:
        raise CatBondValidationError("INVALID_TYPE", f"{name} must be Decimal/int/str, got {type(value).__name__}.")

    if dec.is_nan() or dec.is_snan() or dec.is_infinite():
        raise CatBondValidationError("NON_FINITE_DECIMAL", f"{name} is non-finite ({dec!r}).")
    if abs(dec) > _MAX_ABS:
        raise CatBondValidationError("OUT_OF_RANGE_DECIMAL", f"{name}={dec} exceeds safety bound {_MAX_ABS}.")
    if not allow_negative and dec < _ZERO:
        raise CatBondValidationError("NEGATIVE_VALUE", f"{name} must be non-negative, got {dec}.")
    if not allow_zero and dec == _ZERO:
        raise CatBondValidationError("ZERO_VALUE", f"{name} must be strictly positive, got 0.")
    return dec


def _q2(v: Decimal) -> Decimal:
    return v.quantize(_Q2, rounding=ROUND_HALF_EVEN)


def _q4(v: Decimal) -> Decimal:
    return v.quantize(_Q4, rounding=ROUND_HALF_EVEN)


def _q6(v: Decimal) -> Decimal:
    return v.quantize(_Q6, rounding=ROUND_HALF_EVEN)


def _q8(v: Decimal) -> Decimal:
    return v.quantize(_Q8, rounding=ROUND_HALF_EVEN)


def _canonical_sha256(payload: Mapping[str, Any]) -> str:
    """Deterministic SHA-256 over canonical JSON representation (excluding top-level snapshot_sha256)."""
    body = {k: v for k, v in payload.items() if k != "snapshot_sha256"}
    raw = json.dumps(body, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


# --------------------------------------------------------------------------- pure Decimal probability & BS math
def dec_erf(x: Decimal) -> Decimal:
    """Exact pure-Decimal error function erf(x) to >30 significant digits (zero float conversion)."""
    x = _require_decimal(x, name="erf_x", allow_zero=True, allow_negative=True)
    if x == _ZERO:
        return _ZERO
    sign = -_ONE if x < _ZERO else _ONE
    z = abs(x)
    if z >= Decimal("10"):
        return sign

    with localcontext(_CALC_CTX):
        if z <= Decimal("3.5"):
            # Positive-term series: erf(z) = (2/sqrt(pi)) * exp(-z^2) * sum_{k>=0} (2^k z^{2k+1} / (2k+1)!!)
            z2 = _TWO * z * z
            term = z
            total = z
            tol = Decimal("1e-26")
            k = 1
            while True:
                term = term * z2 / Decimal(2 * k + 1)
                total += term
                if term < tol:
                    break
                k += 1
            val = _TWO_OVER_SQRT_PI * (-(z * z)).exp() * total
            if val > _ONE:
                val = _ONE
            return sign * val

        # For 3.5 < z < 10: modified Lentz continued fraction for erfc(z)
        # erfc(z) = (exp(-z^2) / sqrt(pi)) * (1 / (z + (1/2)/(z + (2/2)/(z + ...))))
        tiny = Decimal("1e-32")
        tol = Decimal("1e-24")
        f = z
        c = f
        d = _ZERO
        for n in range(1, 200):
            a_n = Decimal(n) * _HALF
            d = z + a_n * d
            if d == _ZERO:
                d = tiny
            c = z + a_n / c
            if c == _ZERO:
                c = tiny
            d = _ONE / d
            delta = c * d
            f = f * delta
            if abs(delta - _ONE) < tol:
                break
        erfc_z = (-(z * z)).exp() / (_SQRT_PI * f)
        val = _ONE - erfc_z
        if val > _ONE:
            val = _ONE
        if val < _ZERO:
            val = _ZERO
        return sign * val


def dec_norm_cdf(x: Decimal) -> Decimal:
    """Standard normal CDF Phi(x) in exact Decimal."""
    x = _require_decimal(x, name="norm_cdf_x", allow_zero=True, allow_negative=True)
    with localcontext(_CALC_CTX):
        return _HALF * (_ONE + dec_erf(x / _SQRT2))


def dec_norm_pdf(x: Decimal) -> Decimal:
    """Standard normal PDF phi(x) in exact Decimal."""
    x = _require_decimal(x, name="norm_pdf_x", allow_zero=True, allow_negative=True)
    with localcontext(_CALC_CTX):
        return _INV_SQRT_2PI * (-_HALF * x * x).exp()


@functools.lru_cache(maxsize=128)
def _dec_norm_ppf_cached(p: Decimal) -> Decimal:
    with localcontext(_CALC_CTX):
        sign = _ONE if p > _HALF else -_ONE
        q = _ONE - p if p > _HALF else p
        # Abramowitz & Stegun 26.2.23 rational initial guess (strictly in Decimal)
        t = (-_TWO * q.ln()).sqrt()
        c0 = Decimal("2.515517")
        c1 = Decimal("0.802853")
        c2 = Decimal("0.010328")
        d1 = Decimal("1.432788")
        d2 = Decimal("0.189269")
        d3 = Decimal("0.001308")
        x0 = t - (c0 + c1 * t + c2 * t * t) / (_ONE + d1 * t + d2 * t * t + d3 * t * t * t)
        x = sign * x0
        tol = Decimal("1e-22")
        for _ in range(10):
            err = dec_norm_cdf(x) - p
            pdf = dec_norm_pdf(x)
            if pdf == _ZERO:
                break
            step = err / pdf
            x -= step
            if abs(step) < tol:
                break
        return x


def dec_norm_ppf(p: Decimal) -> Decimal:
    """Exact pure-Decimal inverse standard normal CDF Phi^{-1}(p) via Newton-Raphson."""
    p = _require_decimal(p, name="norm_ppf_p", allow_zero=False, allow_negative=False)
    if p >= _ONE:
        raise CatBondValidationError("PROBABILITY_OUT_OF_RANGE", f"norm_ppf requires 0 < p < 1, got {p}.")
    if p == _HALF:
        return _ZERO
    return _dec_norm_ppf_cached(p)


def bs_european_price(
    spot: Decimal,
    strike: Decimal,
    iv: Decimal,
    t_years: Decimal,
    option_type: str,
    *,
    exercise_style: str = "EUROPEAN",
) -> Decimal:
    """Black-Scholes European option price (r = 0, exact Decimal). Rejects American options."""
    if str(exercise_style).strip().upper() != "EUROPEAN":
        raise AmericanOptionRejectedError(str(exercise_style), leg_name=f"bs_{option_type}")
    opt = str(option_type).strip().upper()
    if opt not in ALLOWED_OPTION_TYPES:
        raise CatBondValidationError("INVALID_OPTION_TYPE", f"option_type must be 'C' or 'P', got {option_type!r}.")
    S = _require_decimal(spot, name="spot", allow_zero=False, allow_negative=False)
    K = _require_decimal(strike, name="strike", allow_zero=False, allow_negative=False)
    sig = _require_decimal(iv, name="iv", allow_zero=False, allow_negative=False)
    T = _require_decimal(t_years, name="t_years", allow_zero=False, allow_negative=False)

    with localcontext(_CALC_CTX):
        vol_t = sig * T.sqrt()
        d1 = ((S / K).ln() + _HALF * vol_t * vol_t) / vol_t
        d2 = d1 - vol_t
        if opt == "C":
            px = S * dec_norm_cdf(d1) - K * dec_norm_cdf(d2)
        else:
            px = K * dec_norm_cdf(-d2) - S * dec_norm_cdf(-d1)
        return px if px > _ZERO else _ZERO


def bs_european_delta(
    spot: Decimal,
    strike: Decimal,
    iv: Decimal,
    t_years: Decimal,
    option_type: str,
    *,
    exercise_style: str = "EUROPEAN",
) -> Decimal:
    """Black-Scholes European option delta (r = 0, exact Decimal): Call in (0, 1), Put in (-1, 0)."""
    if str(exercise_style).strip().upper() != "EUROPEAN":
        raise AmericanOptionRejectedError(str(exercise_style), leg_name=f"delta_{option_type}")
    opt = str(option_type).strip().upper()
    if opt not in ALLOWED_OPTION_TYPES:
        raise CatBondValidationError("INVALID_OPTION_TYPE", f"option_type must be 'C' or 'P', got {option_type!r}.")
    S = _require_decimal(spot, name="spot", allow_zero=False, allow_negative=False)
    K = _require_decimal(strike, name="strike", allow_zero=False, allow_negative=False)
    sig = _require_decimal(iv, name="iv", allow_zero=False, allow_negative=False)
    T = _require_decimal(t_years, name="t_years", allow_zero=False, allow_negative=False)

    with localcontext(_CALC_CTX):
        vol_t = sig * T.sqrt()
        d1 = ((S / K).ln() + _HALF * vol_t * vol_t) / vol_t
        return dec_norm_cdf(d1) if opt == "C" else (dec_norm_cdf(d1) - _ONE)


def bs_strike_for_delta(
    spot: Decimal,
    target_abs_delta: Decimal,
    iv: Decimal,
    t_years: Decimal,
    option_type: str,
    *,
    exercise_style: str = "EUROPEAN",
) -> Decimal:
    """Invert zero-rate Black-Scholes delta exactly in Decimal to locate target-delta European strike."""
    if str(exercise_style).strip().upper() != "EUROPEAN":
        raise AmericanOptionRejectedError(str(exercise_style), leg_name=f"strike_for_delta_{option_type}")
    opt = str(option_type).strip().upper()
    if opt not in ALLOWED_OPTION_TYPES:
        raise CatBondValidationError("INVALID_OPTION_TYPE", f"option_type must be 'C' or 'P', got {option_type!r}.")
    S = _require_decimal(spot, name="spot", allow_zero=False, allow_negative=False)
    delta = _require_decimal(target_abs_delta, name="target_abs_delta", allow_zero=False, allow_negative=False)
    if delta >= _ONE:
        raise CatBondValidationError("INVALID_DELTA", f"target_abs_delta must be in (0, 1), got {delta}.")
    sig = _require_decimal(iv, name="iv", allow_zero=False, allow_negative=False)
    T = _require_decimal(t_years, name="t_years", allow_zero=False, allow_negative=False)

    with localcontext(_CALC_CTX):
        if delta == _HALF:
            # ATM straddle convention: strike = spot
            return S
        vol_t = sig * T.sqrt()
        z = dec_norm_ppf(delta)
        # Call: Phi(d1) = delta -> d1 = z -> ln(S/K) = z*vol_t - 0.5*vol_t^2 -> K = S * exp(-z*vol_t + 0.5*vol_t^2)
        # Put:  Phi(-d1) = delta -> d1 = -z -> ln(S/K) = -z*vol_t - 0.5*vol_t^2 -> K = S * exp(z*vol_t + 0.5*vol_t^2)
        if opt == "C":
            return S * (-z * vol_t + _HALF * vol_t * vol_t).exp()
        return S * (z * vol_t + _HALF * vol_t * vol_t).exp()


# --------------------------------------------------------------------------- Deribit European fee model
def deribit_option_open_fee(
    option_price_usd: Decimal,
    spot_usd: Decimal,
    *,
    cost_mult: Decimal = _ONE,
    fee_underlying_frac: Decimal = DERIBIT_OPEN_FEE_UNDERLYING_FRAC,
    fee_premium_cap_frac: Decimal = DERIBIT_FEE_PREMIUM_CAP_FRAC,
) -> Decimal:
    """Deribit opening option fee per 1 underlying unit: min(3 bp * S, 12.5% * premium) * cost_mult."""
    px = _require_decimal(option_price_usd, name="option_price_usd", allow_zero=True, allow_negative=False)
    S = _require_decimal(spot_usd, name="spot_usd", allow_zero=False, allow_negative=False)
    cm = _require_decimal(cost_mult, name="cost_mult", allow_zero=True, allow_negative=False)
    fu = _require_decimal(fee_underlying_frac, name="fee_underlying_frac", allow_zero=True, allow_negative=False)
    fc = _require_decimal(fee_premium_cap_frac, name="fee_premium_cap_frac", allow_zero=True, allow_negative=False)
    with localcontext(_CALC_CTX):
        base = min(fu * S, fc * px)
        return base * cm


def deribit_option_delivery_fee(
    intrinsic_usd: Decimal,
    expiry_spot_usd: Decimal,
    *,
    cost_mult: Decimal = _ONE,
    delivery_underlying_frac: Decimal = DERIBIT_DELIVERY_FEE_UNDERLYING_FRAC,
    fee_cap_frac: Decimal = DERIBIT_FEE_PREMIUM_CAP_FRAC,
) -> Decimal:
    """Deribit ITM expiry delivery/exercise fee: 0 if OTM, else min(1.5 bp * ST, 12.5% * intrinsic) * cost_mult."""
    intr = _require_decimal(intrinsic_usd, name="intrinsic_usd", allow_zero=True, allow_negative=False)
    ST = _require_decimal(expiry_spot_usd, name="expiry_spot_usd", allow_zero=False, allow_negative=False)
    cm = _require_decimal(cost_mult, name="cost_mult", allow_zero=True, allow_negative=False)
    du = _require_decimal(delivery_underlying_frac, name="delivery_underlying_frac", allow_zero=True, allow_negative=False)
    fc = _require_decimal(fee_cap_frac, name="fee_cap_frac", allow_zero=True, allow_negative=False)
    if intr == _ZERO:
        return _ZERO
    with localcontext(_CALC_CTX):
        return min(du * ST, fc * intr) * cm


# --------------------------------------------------------------------------- data structures
@dataclass(frozen=True)
class OptionLegQuote:
    """Validated European option quote (real Deribit orderbook or BVOL proxy)."""
    option_type: str
    strike: Decimal
    bid: Decimal
    ask: Decimal
    exercise_style: str = "EUROPEAN"
    settlement_mode: str = "LINEAR_USDC"
    quote_ts_ms: int = 0
    iv_annual: Optional[Decimal] = None

    def __post_init__(self) -> None:
        style = str(self.exercise_style).strip().upper()
        if style != "EUROPEAN":
            raise AmericanOptionRejectedError(str(self.exercise_style), leg_name=f"OptionLegQuote({self.option_type})")
        opt = str(self.option_type).strip().upper()
        if opt not in ALLOWED_OPTION_TYPES:
            raise CatBondValidationError("INVALID_OPTION_TYPE", f"option_type must be 'C' or 'P', got {self.option_type!r}.")
        smode = str(self.settlement_mode).strip().upper()
        if smode not in ALLOWED_SETTLEMENT_MODES:
            raise CatBondValidationError(
                "INVALID_SETTLEMENT_MODE",
                f"settlement_mode must be one of {sorted(ALLOWED_SETTLEMENT_MODES)}, got {self.settlement_mode!r}.",
            )
        k = _require_decimal(self.strike, name="strike", allow_zero=False, allow_negative=False)
        b = _require_decimal(self.bid, name="bid", allow_zero=True, allow_negative=False)
        a = _require_decimal(self.ask, name="ask", allow_zero=True, allow_negative=False)
        if b > a:
            raise CatBondValidationError("CROSSED_QUOTE", f"Crossed quote: bid={b} > ask={a} at K={k}.")
        if isinstance(self.quote_ts_ms, bool) or not isinstance(self.quote_ts_ms, int) or self.quote_ts_ms < 0:
            raise CatBondValidationError("INVALID_QUOTE_TS", f"quote_ts_ms must be non-negative int, got {self.quote_ts_ms!r}.")
        if self.iv_annual is not None:
            _require_decimal(self.iv_annual, name="iv_annual", allow_zero=False, allow_negative=False)
        object.__setattr__(self, "option_type", opt)
        object.__setattr__(self, "exercise_style", style)
        object.__setattr__(self, "settlement_mode", smode)
        object.__setattr__(self, "strike", k)
        object.__setattr__(self, "bid", b)
        object.__setattr__(self, "ask", a)

    @property
    def mid(self) -> Decimal:
        with localcontext(_CALC_CTX):
            return (self.bid + self.ask) * _HALF

    @property
    def half_spread(self) -> Decimal:
        with localcontext(_CALC_CTX):
            return (self.ask - self.bid) * _HALF


@dataclass(frozen=True)
class IronCondorStructure:
    """Validated 4-leg European wing-hedged short strangle / iron condor with strict max-loss bound."""
    underlying: str
    spot: Decimal
    tenor_days: int
    settlement_mode: str
    data_source: str
    as_of_ms: int
    short_put: OptionLegQuote
    short_call: OptionLegQuote
    long_put_wing: OptionLegQuote
    long_call_wing: OptionLegQuote
    gross_short_credit_usd: Decimal
    wing_hedge_cost_usd: Decimal
    four_leg_half_spread_usd: Decimal
    total_open_fee_usd: Decimal
    net_credit_usd: Decimal
    downside_wing_width: Decimal
    upside_wing_width: Decimal
    max_wing_width: Decimal
    max_delivery_fee_usd: Decimal
    max_single_expiry_loss_usd: Decimal
    max_single_expiry_loss_frac: Decimal
    effective_notional_scale: Decimal
    accepted: bool
    rejection_code: Optional[str] = None


@dataclass(frozen=True)
class SettlementResult:
    """Exact settlement record of a 4-leg wing-hedged structure at expiry spot ST."""
    expiry_spot: Decimal
    gross_payoff_usd: Decimal
    delivery_fee_usd: Decimal
    net_pnl_usd: Decimal
    net_return_on_notional: Decimal
    scaled_tranche_return: Decimal
    wing_hedge_saved_usd: Decimal
    coin_payoff_units: Optional[Decimal]
    within_max_loss_cap: bool


@dataclass(frozen=True)
class RegimeGateState:
    """Strictly causal Calm-Uptrend + Box-Stress regime gate evaluated at UTC day close."""
    date_str: str
    btc_close: Decimal
    btc_ma200: Optional[Decimal]
    btc_ma200_slope: Optional[Decimal]
    btc_above_ma200: bool
    ma200_rising: bool
    box_stress_bp: Optional[Decimal]
    box_stress_calm: bool
    allow_new_tranche: bool
    block_reason: Optional[str]


@dataclass(frozen=True)
class CatBondConfig:
    """Immutable configuration for a Cat-Bond / Vol-Premium study variant."""
    name: str
    use_wing_hedge: bool = True
    use_legacy_put_only_118: bool = False
    use_regime_gate: bool = True
    vol_target_scale: Decimal = HALF_VOL_TARGET_SCALE
    short_delta: Decimal = DEFAULT_SHORT_DELTA
    wing_delta: Decimal = DEFAULT_WING_DELTA
    legacy_put_otm_frac: Decimal = LEGACY_PUT_OTM_FRAC
    tenor_days: int = DEFAULT_TENOR_DAYS
    settlement_mode: str = "LINEAR_USDC"
    cost_mult: Decimal = _ONE
    put_wing_skew: Decimal = PROXY_BASE_PUT_SKEW
    call_wing_skew: Decimal = PROXY_BASE_CALL_SKEW
    sell_iv_haircut_pts: Decimal = PROXY_SELL_IV_HAIRCUT_PTS
    buy_wing_iv_haircut_pts: Decimal = PROXY_BUY_WING_IV_HAIRCUT_PTS
    stale_iv_days: int = 0
    max_single_tranche_loss_frac: Decimal = MAX_SINGLE_TRANCHE_LOSS_FRAC
    box_stress_threshold_bp: Decimal = BOX_STRESS_THRESHOLD_BP
    use_realized_vol_control: bool = False

    def __post_init__(self) -> None:
        if not self.name or not self.name.strip():
            raise CatBondValidationError("EMPTY_NAME", "CatBondConfig.name must be non-empty.")
        if self.use_wing_hedge and self.use_legacy_put_only_118:
            raise CatBondValidationError(
                "CONFLICTING_STRUCTURE",
                "Cannot set both use_wing_hedge=True and use_legacy_put_only_118=True.",
            )
        scale = _require_decimal(self.vol_target_scale, name="vol_target_scale", allow_zero=False, allow_negative=False)
        sd = _require_decimal(self.short_delta, name="short_delta", allow_zero=False, allow_negative=False)
        wd = _require_decimal(self.wing_delta, name="wing_delta", allow_zero=False, allow_negative=False)
        if sd > _HALF:
            raise CatBondValidationError("INVALID_SHORT_DELTA", f"short_delta must be <= 0.50, got {sd}.")
        if self.use_wing_hedge:
            if wd < WING_DELTA_MIN or wd > WING_DELTA_MAX:
                raise CatBondValidationError(
                    "WING_DELTA_OUT_OF_BAND",
                    f"wing_delta={wd} outside safe OTM wing band [{WING_DELTA_MIN}, {WING_DELTA_MAX}].",
                )
            if wd >= sd:
                raise CatBondValidationError(
                    "WING_DELTA_NOT_OTM",
                    f"wing_delta ({wd}) must be strictly smaller than short_delta ({sd}).",
                )
        if isinstance(self.tenor_days, bool) or not isinstance(self.tenor_days, int) or self.tenor_days <= 0:
            raise CatBondValidationError("INVALID_TENOR", f"tenor_days must be positive int, got {self.tenor_days!r}.")
        smode = str(self.settlement_mode).strip().upper()
        if smode not in ALLOWED_SETTLEMENT_MODES:
            raise CatBondValidationError("INVALID_SETTLEMENT_MODE", f"Unsupported settlement_mode={self.settlement_mode!r}.")
        cm = _require_decimal(self.cost_mult, name="cost_mult", allow_zero=True, allow_negative=False)
        ps = _require_decimal(self.put_wing_skew, name="put_wing_skew", allow_zero=True, allow_negative=False)
        cs = _require_decimal(self.call_wing_skew, name="call_wing_skew", allow_zero=True, allow_negative=False)
        sh = _require_decimal(self.sell_iv_haircut_pts, name="sell_iv_haircut_pts", allow_zero=True, allow_negative=False)
        bh = _require_decimal(self.buy_wing_iv_haircut_pts, name="buy_wing_iv_haircut_pts", allow_zero=True, allow_negative=False)
        cap = _require_decimal(self.max_single_tranche_loss_frac, name="max_single_tranche_loss_frac", allow_zero=False, allow_negative=False)
        bth = _require_decimal(self.box_stress_threshold_bp, name="box_stress_threshold_bp", allow_zero=False, allow_negative=False)
        potm = _require_decimal(self.legacy_put_otm_frac, name="legacy_put_otm_frac", allow_zero=False, allow_negative=False)
        if potm >= _ONE:
            raise CatBondValidationError("INVALID_LEGACY_PUT_OTM", f"legacy_put_otm_frac must be < 1, got {potm}.")
        if isinstance(self.stale_iv_days, bool) or not isinstance(self.stale_iv_days, int) or self.stale_iv_days < 0:
            raise CatBondValidationError("INVALID_STALE_DAYS", f"stale_iv_days must be >= 0 int, got {self.stale_iv_days!r}.")

        object.__setattr__(self, "vol_target_scale", scale)
        object.__setattr__(self, "short_delta", sd)
        object.__setattr__(self, "wing_delta", wd)
        object.__setattr__(self, "legacy_put_otm_frac", potm)
        object.__setattr__(self, "settlement_mode", smode)
        object.__setattr__(self, "cost_mult", cm)
        object.__setattr__(self, "put_wing_skew", ps)
        object.__setattr__(self, "call_wing_skew", cs)
        object.__setattr__(self, "sell_iv_haircut_pts", sh)
        object.__setattr__(self, "buy_wing_iv_haircut_pts", bh)
        object.__setattr__(self, "max_single_tranche_loss_frac", cap)
        object.__setattr__(self, "box_stress_threshold_bp", bth)


# --------------------------------------------------------------------------- 4-leg Iron Condor pricer & settler
def price_iron_condor_from_quotes(
    *,
    underlying: str,
    spot: Decimal,
    tenor_days: int,
    short_put: OptionLegQuote,
    short_call: OptionLegQuote,
    long_put_wing: OptionLegQuote,
    long_call_wing: OptionLegQuote,
    as_of_ms: int,
    max_quote_age_ms: int = DEFAULT_MAX_QUOTE_AGE_MS,
    vol_target_scale: Decimal = HALF_VOL_TARGET_SCALE,
    n_tranches: int = DEFAULT_TENOR_DAYS,
    n_coins: int = 2,
    max_single_tranche_loss_frac: Decimal = MAX_SINGLE_TRANCHE_LOSS_FRAC,
    cost_mult: Decimal = _ONE,
    data_source: str = DATA_SOURCE_DERIBIT,
) -> IronCondorStructure:
    """Validate and price a 4-leg European wing-hedged structure from explicit bid/ask quotes.

    Enforces:
      - European exercise style on all 4 legs (rejects American fail-closed).
      - Matching settlement mode across all 4 legs (`LINEAR_USDC` or `INVERSE_COIN`).
      - Strict option types (P, C, P, C) and strike order: 0 < K_lp < K_sp <= K_sc < K_lc.
      - Quote freshness (`0 <= as_of_ms - quote_ts_ms <= max_quote_age_ms`, no future quotes).
      - Zero mid fills: short legs at bid, long wings at ask, plus Deribit 4-leg fees.
      - Positive net credit check and hard single-expiry max-loss sizing cap.
    """
    S0 = _require_decimal(spot, name="spot", allow_zero=False, allow_negative=False)
    scale = _require_decimal(vol_target_scale, name="vol_target_scale", allow_zero=False, allow_negative=False)
    cm = _require_decimal(cost_mult, name="cost_mult", allow_zero=True, allow_negative=False)
    cap_frac = _require_decimal(max_single_tranche_loss_frac, name="max_single_tranche_loss_frac", allow_zero=False, allow_negative=False)

    if isinstance(tenor_days, bool) or not isinstance(tenor_days, int) or tenor_days <= 0:
        raise CatBondValidationError("INVALID_TENOR", f"tenor_days must be positive int, got {tenor_days!r}.")
    if isinstance(as_of_ms, bool) or not isinstance(as_of_ms, int) or as_of_ms < 0:
        raise CatBondValidationError("INVALID_AS_OF_MS", f"as_of_ms must be non-negative int, got {as_of_ms!r}.")
    if isinstance(max_quote_age_ms, bool) or not isinstance(max_quote_age_ms, int) or max_quote_age_ms < 0:
        raise CatBondValidationError("INVALID_MAX_AGE_MS", f"max_quote_age_ms must be non-negative int.")
    if n_tranches <= 0 or n_coins <= 0:
        raise CatBondValidationError("INVALID_BOOK_DIVISOR", "n_tranches and n_coins must be positive ints.")

    legs = (
        ("short_put", short_put, "P"),
        ("short_call", short_call, "C"),
        ("long_put_wing", long_put_wing, "P"),
        ("long_call_wing", long_call_wing, "C"),
    )
    settlement_modes = set()
    for leg_name, leg, expected_opt in legs:
        if not isinstance(leg, OptionLegQuote):
            raise CatBondValidationError("INVALID_LEG_TYPE", f"{leg_name} must be OptionLegQuote.")
        if leg.exercise_style != "EUROPEAN":
            raise AmericanOptionRejectedError(leg.exercise_style, leg_name=leg_name)
        if leg.option_type != expected_opt:
            raise CatBondValidationError(
                "WRONG_LEG_OPTION_TYPE",
                f"{leg_name} must have option_type={expected_opt!r}, got {leg.option_type!r}.",
            )
        if leg.quote_ts_ms > as_of_ms:
            raise CatBondValidationError(
                "FUTURE_QUOTE_TIMESTAMP",
                f"{leg_name} quote_ts_ms={leg.quote_ts_ms} > as_of_ms={as_of_ms}.",
            )
        if as_of_ms - leg.quote_ts_ms > max_quote_age_ms:
            raise CatBondValidationError(
                "STALE_OPTION_QUOTE",
                f"{leg_name} age {as_of_ms - leg.quote_ts_ms}ms > max_quote_age_ms={max_quote_age_ms}ms.",
            )
        settlement_modes.add(leg.settlement_mode)

    if len(settlement_modes) != 1:
        raise CatBondValidationError(
            "MIXED_SETTLEMENT_MODES",
            f"All 4 legs must share settlement_mode; found {sorted(settlement_modes)}.",
        )
    smode = next(iter(settlement_modes))

    # Strict iron-condor / wing-hedged strangle strike ordering: 0 < K_lp < K_sp <= K_sc < K_lc
    if not (long_put_wing.strike < short_put.strike <= short_call.strike < long_call_wing.strike):
        raise CatBondValidationError(
            "INVALID_IRON_CONDOR_STRIKES",
            (
                f"Expected 0 < K_lp < K_sp <= K_sc < K_lc; got "
                f"K_lp={long_put_wing.strike}, K_sp={short_put.strike}, "
                f"K_sc={short_call.strike}, K_lc={long_call_wing.strike}."
            ),
        )

    with localcontext(_CALC_CTX):
        # Executable pricing (no mid fills): sell at bid, buy wings at ask
        gross_short_credit = short_put.bid + short_call.bid
        wing_cost = long_put_wing.ask + long_call_wing.ask
        four_leg_half_spread = (
            short_put.half_spread
            + short_call.half_spread
            + long_put_wing.half_spread
            + long_call_wing.half_spread
        )

        open_fees = (
            deribit_option_open_fee(short_put.bid, S0, cost_mult=cm)
            + deribit_option_open_fee(short_call.bid, S0, cost_mult=cm)
            + deribit_option_open_fee(long_put_wing.ask, S0, cost_mult=cm)
            + deribit_option_open_fee(long_call_wing.ask, S0, cost_mult=cm)
        )
        net_credit = gross_short_credit - wing_cost - open_fees

        w_down = short_put.strike - long_put_wing.strike
        w_up = long_call_wing.strike - short_call.strike
        w_max = max(w_down, w_up)

        # Conservative upper bound on expiry ITM delivery fees (worst-case on either downside or upside cap):
        # At extreme downside (ST -> 0): short_put intrinsic = K_sp, long_put intrinsic = K_lp; delivery fee <= 1.5bp*ST -> 0;
        # Near K_lp: short_put is ITM by W_down, delivery fee <= min(1.5bp * K_lp, 12.5% * W_down) * cost_mult.
        # At extreme upside (ST -> inf): both calls ITM, fee capped at 12.5% * intrinsic or 1.5bp * ST; on a hedged spread
        # Deribit delivery fee on a spread cannot exceed 2 * 12.5% of spread width for conservative linear cap;
        # use explicit exact bound: 2 legs ITM at ST = K_lc * 2 -> cap at min(2 * 1.5bp * max(S0, K_lc), 0.125 * w_max) * cm.
        max_deliv_down = deribit_option_delivery_fee(w_down, short_put.strike, cost_mult=cm)
        max_deliv_up = (
            deribit_option_delivery_fee(w_up, long_call_wing.strike, cost_mult=cm) * _TWO
        )
        max_deliv_fee = max(max_deliv_down, max_deliv_up)

        max_loss_usd = w_max + max_deliv_fee - net_credit
        if max_loss_usd < _ZERO:
            max_loss_usd = _ZERO
        max_loss_frac = max_loss_usd / S0

        if net_credit <= _ZERO:
            return IronCondorStructure(
                underlying=underlying,
                spot=S0,
                tenor_days=tenor_days,
                settlement_mode=smode,
                data_source=data_source,
                as_of_ms=as_of_ms,
                short_put=short_put,
                short_call=short_call,
                long_put_wing=long_put_wing,
                long_call_wing=long_call_wing,
                gross_short_credit_usd=gross_short_credit,
                wing_hedge_cost_usd=wing_cost,
                four_leg_half_spread_usd=four_leg_half_spread,
                total_open_fee_usd=open_fees,
                net_credit_usd=net_credit,
                downside_wing_width=w_down,
                upside_wing_width=w_up,
                max_wing_width=w_max,
                max_delivery_fee_usd=max_deliv_fee,
                max_single_expiry_loss_usd=max_loss_usd,
                max_single_expiry_loss_frac=max_loss_frac,
                effective_notional_scale=_ZERO,
                accepted=False,
                rejection_code="NON_POSITIVE_NET_CREDIT",
            )

        # Enforce hard single-expiry coin-tranche max-loss cap by scaling down if needed
        tranche_div = Decimal(n_tranches * n_coins)
        unclipped_tranche_loss = (scale / tranche_div) * max_loss_frac
        if unclipped_tranche_loss > cap_frac and max_loss_frac > _ZERO:
            eff_scale = (cap_frac * tranche_div) / max_loss_frac
        else:
            eff_scale = scale

        return IronCondorStructure(
            underlying=underlying,
            spot=S0,
            tenor_days=tenor_days,
            settlement_mode=smode,
            data_source=data_source,
            as_of_ms=as_of_ms,
            short_put=short_put,
            short_call=short_call,
            long_put_wing=long_put_wing,
            long_call_wing=long_call_wing,
            gross_short_credit_usd=gross_short_credit,
            wing_hedge_cost_usd=wing_cost,
            four_leg_half_spread_usd=four_leg_half_spread,
            total_open_fee_usd=open_fees,
            net_credit_usd=net_credit,
            downside_wing_width=w_down,
            upside_wing_width=w_up,
            max_wing_width=w_max,
            max_delivery_fee_usd=max_deliv_fee,
            max_single_expiry_loss_usd=max_loss_usd,
            max_single_expiry_loss_frac=max_loss_frac,
            effective_notional_scale=eff_scale,
            accepted=True,
            rejection_code=None,
        )


def build_proxy_iron_condor(
    *,
    underlying: str,
    spot: Decimal,
    iv_pct: Decimal,
    as_of_ms: int,
    config: CatBondConfig,
    n_coins: int = 2,
) -> IronCondorStructure:
    """Construct a 4-leg European wing-hedged Iron Condor from spot & BVOL index (PROXY ONLY)."""
    S0 = _require_decimal(spot, name="spot", allow_zero=False, allow_negative=False)
    iv_p = _require_decimal(iv_pct, name="iv_pct", allow_zero=False, allow_negative=False)
    with localcontext(_CALC_CTX):
        sig = iv_p / _HUNDRED
        T = Decimal(config.tenor_days) / DAY_COUNT_365
        min_iv = Decimal("0.0001")

        # Strikes derived strictly from entry spot & entry IV (causal)
        k_sp = bs_strike_for_delta(S0, config.short_delta, sig, T, "P")
        k_sc = bs_strike_for_delta(S0, config.short_delta, sig, T, "C")
        k_lp = bs_strike_for_delta(S0, config.wing_delta, sig, T, "P")
        k_lc = bs_strike_for_delta(S0, config.wing_delta, sig, T, "C")

        # Fair mid and executable bid/ask with explicit wing skew & 4-leg vol haircuts
        sig_sell = max(sig - (config.sell_iv_haircut_pts * config.cost_mult) / _HUNDRED, min_iv)
        sig_sell_ask = max(sig + (config.sell_iv_haircut_pts * config.cost_mult) / _HUNDRED, min_iv)

        sig_lp_mid = max(sig * (_ONE + config.put_wing_skew), min_iv)
        sig_lp_bid = max(sig_lp_mid - (config.buy_wing_iv_haircut_pts * config.cost_mult) / _HUNDRED, min_iv)
        sig_lp_ask = max(sig_lp_mid + (config.buy_wing_iv_haircut_pts * config.cost_mult) / _HUNDRED, min_iv)

        sig_lc_mid = max(sig * (_ONE + config.call_wing_skew), min_iv)
        sig_lc_bid = max(sig_lc_mid - (config.buy_wing_iv_haircut_pts * config.cost_mult) / _HUNDRED, min_iv)
        sig_lc_ask = max(sig_lc_mid + (config.buy_wing_iv_haircut_pts * config.cost_mult) / _HUNDRED, min_iv)

        sp_bid = bs_european_price(S0, k_sp, sig_sell, T, "P")
        sp_ask = bs_european_price(S0, k_sp, sig_sell_ask, T, "P")
        sc_bid = bs_european_price(S0, k_sc, sig_sell, T, "C")
        sc_ask = bs_european_price(S0, k_sc, sig_sell_ask, T, "C")

        lp_bid = bs_european_price(S0, k_lp, sig_lp_bid, T, "P")
        lp_ask = bs_european_price(S0, k_lp, sig_lp_ask, T, "P")
        lc_bid = bs_european_price(S0, k_lc, sig_lc_bid, T, "C")
        lc_ask = bs_european_price(S0, k_lc, sig_lc_ask, T, "C")

        short_put = OptionLegQuote(
            option_type="P",
            strike=k_sp,
            bid=sp_bid,
            ask=max(sp_bid, sp_ask),
            exercise_style="EUROPEAN",
            settlement_mode=config.settlement_mode,
            quote_ts_ms=as_of_ms,
            iv_annual=sig_sell,
        )
        short_call = OptionLegQuote(
            option_type="C",
            strike=k_sc,
            bid=sc_bid,
            ask=max(sc_bid, sc_ask),
            exercise_style="EUROPEAN",
            settlement_mode=config.settlement_mode,
            quote_ts_ms=as_of_ms,
            iv_annual=sig_sell,
        )
        long_put_wing = OptionLegQuote(
            option_type="P",
            strike=k_lp,
            bid=min(lp_bid, lp_ask),
            ask=lp_ask,
            exercise_style="EUROPEAN",
            settlement_mode=config.settlement_mode,
            quote_ts_ms=as_of_ms,
            iv_annual=sig_lp_ask,
        )
        long_call_wing = OptionLegQuote(
            option_type="C",
            strike=k_lc,
            bid=min(lc_bid, lc_ask),
            ask=lc_ask,
            exercise_style="EUROPEAN",
            settlement_mode=config.settlement_mode,
            quote_ts_ms=as_of_ms,
            iv_annual=sig_lc_ask,
        )
        return price_iron_condor_from_quotes(
            underlying=underlying,
            spot=S0,
            tenor_days=config.tenor_days,
            short_put=short_put,
            short_call=short_call,
            long_put_wing=long_put_wing,
            long_call_wing=long_call_wing,
            as_of_ms=as_of_ms,
            vol_target_scale=config.vol_target_scale,
            n_tranches=config.tenor_days,
            n_coins=n_coins,
            max_single_tranche_loss_frac=config.max_single_tranche_loss_frac,
            cost_mult=config.cost_mult,
            data_source=DATA_SOURCE_PROXY,
        )


def settle_iron_condor(
    structure: IronCondorStructure,
    expiry_spot: Decimal,
    *,
    n_tranches: int = DEFAULT_TENOR_DAYS,
    n_coins: int = 2,
    cost_mult: Decimal = _ONE,
) -> SettlementResult:
    """Settle a validated 4-leg European Iron Condor at expiry_spot ST >= 0 and verify tail cap."""
    ST = _require_decimal(expiry_spot, name="expiry_spot", allow_zero=True, allow_negative=False)
    cm = _require_decimal(cost_mult, name="cost_mult", allow_zero=True, allow_negative=False)
    if not structure.accepted:
        return SettlementResult(
            expiry_spot=ST,
            gross_payoff_usd=_ZERO,
            delivery_fee_usd=_ZERO,
            net_pnl_usd=_ZERO,
            net_return_on_notional=_ZERO,
            scaled_tranche_return=_ZERO,
            wing_hedge_saved_usd=_ZERO,
            coin_payoff_units=_ZERO if structure.settlement_mode == "INVERSE_COIN" else None,
            within_max_loss_cap=True,
        )

    with localcontext(_CALC_CTX):
        sp_intr = max(structure.short_put.strike - ST, _ZERO)
        lp_intr = max(structure.long_put_wing.strike - ST, _ZERO)
        sc_intr = max(ST - structure.short_call.strike, _ZERO)
        lc_intr = max(ST - structure.long_call_wing.strike, _ZERO)

        unhedged_payoff = sp_intr + sc_intr
        wing_recovery = lp_intr + lc_intr
        gross_payoff = unhedged_payoff - wing_recovery

        if ST > _ZERO:
            # Delivery fee charged on ITM legs; on spread, net settlement delivery is capped per Deribit rules
            # by min(1.5bp * ST, 12.5% * intrinsic) per ITM leg; for extreme ST >> K_lc, cap net spread delivery
            # consistently with the conservative structure upper bound.
            raw_deliv = (
                deribit_option_delivery_fee(sp_intr, ST, cost_mult=cm)
                + deribit_option_delivery_fee(lp_intr, ST, cost_mult=cm)
                + deribit_option_delivery_fee(sc_intr, ST, cost_mult=cm)
                + deribit_option_delivery_fee(lc_intr, ST, cost_mult=cm)
            )
            deliv_fee = min(raw_deliv, structure.max_delivery_fee_usd)
        else:
            deliv_fee = _ZERO

        net_pnl_usd = structure.net_credit_usd - gross_payoff - deliv_fee
        net_ret = net_pnl_usd / structure.spot
        tranche_div = Decimal(n_tranches * n_coins)
        scaled_ret = net_ret * structure.effective_notional_scale / tranche_div

        coin_units: Optional[Decimal] = None
        if structure.settlement_mode == "INVERSE_COIN":
            coin_units = (net_pnl_usd / ST) if ST > _ZERO else -structure.max_wing_width / structure.spot

        # Mathematical invariant: gross_payoff <= max_wing_width AND loss <= max_single_expiry_loss_usd
        tol = Decimal("1e-18")
        within_cap = (gross_payoff <= structure.max_wing_width + tol) and (
            -net_pnl_usd <= structure.max_single_expiry_loss_usd + tol
        )

        return SettlementResult(
            expiry_spot=ST,
            gross_payoff_usd=gross_payoff,
            delivery_fee_usd=deliv_fee,
            net_pnl_usd=net_pnl_usd,
            net_return_on_notional=net_ret,
            scaled_tranche_return=scaled_ret,
            wing_hedge_saved_usd=wing_recovery,
            coin_payoff_units=coin_units,
            within_max_loss_cap=within_cap,
        )


# --------------------------------------------------------------------------- causal regime gate & realized vol
def evaluate_calm_uptrend_regime_series(
    dates: Sequence[str],
    btc_closes: Mapping[str, Decimal],
    box_stress_bp: Mapping[str, Optional[Decimal]],
    *,
    ma_window: int = BTC_MA200_WINDOW,
    slope_lag: int = BTC_MA200_SLOPE_LAG,
    box_threshold_bp: Decimal = BOX_STRESS_THRESHOLD_BP,
) -> Dict[str, RegimeGateState]:
    """Strictly causal Calm-Uptrend + Box-Stress gate at each UTC day close.

    Open new vol-selling tranches on day t IFF:
      1. BTC_close[t] > MA200[t]
      2. MA200[t] / MA200[t - slope_lag] - 1 > 0   (rising MA200)
      3. box_stress_bp[t] is present and strictly < box_threshold_bp (default 100 bp)

    Warmup days, missing BTC closes, or missing/NaN box_stress_bp fail closed (`allow_new_tranche=False`).
    """
    bth = _require_decimal(box_threshold_bp, name="box_threshold_bp", allow_zero=False, allow_negative=False)
    if ma_window <= 0 or slope_lag <= 0:
        raise CatBondValidationError("INVALID_MA_PARAMS", "ma_window and slope_lag must be positive ints.")

    out: Dict[str, RegimeGateState] = {}
    close_hist: List[Decimal] = []
    ma_hist: List[Optional[Decimal]] = []
    running_sum = _ZERO

    with localcontext(_CALC_CTX):
        for d in dates:
            if d not in btc_closes:
                raise CatBondValidationError("MISSING_BTC_CLOSE", f"Missing BTC close for date {d!r}.")
            px = _require_decimal(btc_closes[d], name=f"btc_close[{d}]", allow_zero=False, allow_negative=False)
            close_hist.append(px)
            running_sum += px
            if len(close_hist) > ma_window:
                running_sum -= close_hist[len(close_hist) - ma_window - 1]

            ma_val: Optional[Decimal] = None
            slope_val: Optional[Decimal] = None
            if len(close_hist) >= ma_window:
                ma_val = running_sum / Decimal(ma_window)
            ma_hist.append(ma_val)

            idx = len(ma_hist) - 1
            if ma_val is not None and idx >= slope_lag and ma_hist[idx - slope_lag] is not None:
                prev_ma = ma_hist[idx - slope_lag]
                if prev_ma is not None and prev_ma > _ZERO:
                    slope_val = ma_val / prev_ma - _ONE

            raw_stress = box_stress_bp.get(d)
            stress_val: Optional[Decimal] = None
            if raw_stress is not None:
                stress_val = _require_decimal(raw_stress, name=f"box_stress_bp[{d}]", allow_zero=True, allow_negative=True)

            above_ma = ma_val is not None and px > ma_val
            rising_ma = slope_val is not None and slope_val > _ZERO
            calm_box = stress_val is not None and stress_val < bth

            reasons: List[str] = []
            if ma_val is None or slope_val is None:
                reasons.append("MA200_WARMUP")
            else:
                if not above_ma:
                    reasons.append("BTC_BELOW_MA200")
                if not rising_ma:
                    reasons.append("MA200_NOT_RISING")
            if stress_val is None:
                reasons.append("MISSING_BOX_STRESS_FAIL_CLOSED")
            elif not calm_box:
                reasons.append("BOX_STRESS_GE_THRESHOLD")

            allow = above_ma and rising_ma and calm_box
            out[d] = RegimeGateState(
                date_str=d,
                btc_close=px,
                btc_ma200=ma_val,
                btc_ma200_slope=slope_val,
                btc_above_ma200=above_ma,
                ma200_rising=rising_ma,
                box_stress_bp=stress_val,
                box_stress_calm=calm_box,
                allow_new_tranche=allow,
                block_reason=None if allow else "|".join(reasons),
            )
    return out


def compute_causal_realized_vol_series(
    dates: Sequence[str],
    spots: Mapping[str, Decimal],
    *,
    window: int = REALIZED_VOL_WINDOW,
) -> Dict[str, Optional[Decimal]]:
    """Strictly causal 30-day trailing log-return realized volatility in %/yr (sqrt(365))."""
    if window < 2:
        raise CatBondValidationError("INVALID_RV_WINDOW", f"window must be >= 2, got {window}.")
    out: Dict[str, Optional[Decimal]] = {}
    log_rets: List[Decimal] = []
    prev_px: Optional[Decimal] = None

    with localcontext(_CALC_CTX):
        for d in dates:
            raw_px = spots.get(d)
            if raw_px is None:
                out[d] = None
                prev_px = None
                continue
            px = _require_decimal(raw_px, name=f"spot[{d}]", allow_zero=False, allow_negative=False)
            if prev_px is not None:
                lr = (px / prev_px).ln()
                log_rets.append(lr)
            prev_px = px
            if len(log_rets) < window:
                out[d] = None
            else:
                win = log_rets[-window:]
                mean_r = sum(win, _ZERO) / Decimal(window)
                var_r = sum(((r - mean_r) * (r - mean_r) for r in win), _ZERO) / Decimal(window - 1)
                std_r = var_r.sqrt() if var_r > _ZERO else _ZERO
                out[d] = std_r * SQRT_365 * _HUNDRED
    return out


def compute_causal_vol_stress_proxy_bp(
    dates: Sequence[str],
    btc_closes: Mapping[str, Decimal],
    btc_iv_pct: Mapping[str, Optional[Decimal]],
) -> Dict[str, Decimal]:
    """Causal offline box-stress proxy (bp over T-bill) pending live R1 box-spread tape.

    Uses strictly causal information through day t close:
      - Baseline NY Fed 1996-2023 SPX box spread average: 35 bp.
      - Adds linear stress premium when BTC 7-day drawdown exceeds 10% or BTC BVOL > 75%.
      - Crosses >= 100 bp during acute crypto stress spikes (e.g. > 15% 7d crash or BVOL >= 80%).
    Explicitly labeled `BOX_STRESS_SOURCE_PROXY` in all reports.
    """
    out: Dict[str, Decimal] = {}
    hist: List[Decimal] = []
    with localcontext(_CALC_CTX):
        for d in dates:
            px = _require_decimal(btc_closes[d], name=f"btc_close[{d}]", allow_zero=False, allow_negative=False)
            hist.append(px)
            dd7 = _ZERO
            if len(hist) >= 8:
                peak7 = max(hist[-8:])
                if peak7 > _ZERO:
                    dd7 = max(_ZERO, _ONE - px / peak7)
            iv_val = btc_iv_pct.get(d)
            iv_d = _require_decimal(iv_val, name=f"btc_iv[{d}]", allow_zero=False, allow_negative=False) if iv_val is not None else Decimal("55")

            stress = NY_FED_BASELINE_BOX_STRESS_BP
            if dd7 > Decimal("0.10"):
                stress += (dd7 - Decimal("0.10")) * Decimal("1300")  # +65bp at 15% 7d drop -> 100bp
            if iv_d > Decimal("75"):
                stress += (iv_d - Decimal("75")) * Decimal("13")    # +65bp at 80% BVOL -> 100bp
            out[d] = _q2(stress)
    return out


# --------------------------------------------------------------------------- legacy / unhedged single-tranche pricing
def _price_and_settle_unhedged_or_legacy118(
    *,
    spot_entry: Decimal,
    spot_expiry: Decimal,
    iv_pct: Decimal,
    config: CatBondConfig,
    n_coins: int,
) -> Tuple[Decimal, Decimal]:
    """Price & settle either unhedged short straddle or HL_EDGE #118 (short ATM straddle + 10% OTM put only).

    Returns (scaled_tranche_return, raw_return_on_notional).
    """
    S0 = _require_decimal(spot_entry, name="spot_entry", allow_zero=False, allow_negative=False)
    ST = _require_decimal(spot_expiry, name="spot_expiry", allow_zero=True, allow_negative=False)
    iv_p = _require_decimal(iv_pct, name="iv_pct", allow_zero=False, allow_negative=False)
    with localcontext(_CALC_CTX):
        sig = iv_p / _HUNDRED
        T = Decimal(config.tenor_days) / DAY_COUNT_365
        min_iv = Decimal("0.0001")
        sig_sell = max(sig - (config.sell_iv_haircut_pts * config.cost_mult) / _HUNDRED, min_iv)
        call_px = bs_european_price(S0, S0, sig_sell, T, "C")
        put_px = bs_european_price(S0, S0, sig_sell, T, "P")
        premium = call_px + put_px
        fees = (
            deribit_option_open_fee(call_px, S0, cost_mult=config.cost_mult)
            + deribit_option_open_fee(put_px, S0, cost_mult=config.cost_mult)
        )
        payoff = abs(ST - S0)
        put_cost = _ZERO
        if config.use_legacy_put_only_118:
            kp = S0 * (_ONE - config.legacy_put_otm_frac)
            sig_put = max(sig * (_ONE + config.put_wing_skew) + (config.buy_wing_iv_haircut_pts * config.cost_mult) / _HUNDRED, min_iv)
            put_cost = bs_european_price(S0, kp, sig_put, T, "P")
            fees += deribit_option_open_fee(put_cost, S0, cost_mult=config.cost_mult)
            payoff -= max(kp - ST, _ZERO)

        # Expiry ITM delivery fees
        if ST > _ZERO:
            fees += deribit_option_delivery_fee(max(ST - S0, _ZERO), ST, cost_mult=config.cost_mult)
            fees += deribit_option_delivery_fee(max(S0 - ST, _ZERO), ST, cost_mult=config.cost_mult)
            if config.use_legacy_put_only_118:
                kp = S0 * (_ONE - config.legacy_put_otm_frac)
                fees += deribit_option_delivery_fee(max(kp - ST, _ZERO), ST, cost_mult=config.cost_mult)

        raw_ret = (premium - put_cost - payoff - fees) / S0
        scaled_ret = raw_ret * config.vol_target_scale / Decimal(config.tenor_days * n_coins)
        return scaled_ret, raw_ret


# --------------------------------------------------------------------------- pure Decimal performance metrics
def _compute_series_metrics(
    ordered_dates: Sequence[str],
    daily_returns: Mapping[str, Decimal],
) -> Dict[str, Any]:
    """Compute exact Decimal daily & weekly risk/return metrics + DSR using REGISTRY_TRIALS."""
    rets = [daily_returns[d] for d in ordered_dates if d in daily_returns]
    n = len(rets)
    if n < 2:
        return {
            "days": n,
            "cagr_pct": "0.00",
            "sharpe": "0.0000",
            "calmar": "0.0000",
            "max_dd_pct": "0.00",
            "worst_day_pct": "0.00",
            "worst_week_pct": "0.00",
            "best_week_pct": "0.00",
            "weeks": 0,
            "weeks_lost_over_5pct": 0,
            "weeks_lost_over_3pct": 0,
            "psr": "0.0000",
            "dsr": "0.0000",
            "registry_trials": int(REGISTRY_TRIALS),
        }

    with localcontext(_CALC_CTX):
        eq = _ONE
        peak = _ONE
        max_dd = _ZERO
        worst_day = _ZERO
        for r in rets:
            if r < worst_day:
                worst_day = r
            eq = eq * (_ONE + r)
            if eq < _ZERO:
                eq = _ZERO
            if eq > peak:
                peak = eq
            if peak > _ZERO:
                dd = _ONE - eq / peak
                if dd > max_dd:
                    max_dd = dd

        mean_r = sum(rets, _ZERO) / Decimal(n)
        var_r = sum(((r - mean_r) * (r - mean_r) for r in rets), _ZERO) / Decimal(n - 1)
        std_r = var_r.sqrt() if var_r > _ZERO else _ZERO
        sr_daily = (mean_r / std_r) if std_r > _ZERO else _ZERO
        sr_ann = sr_daily * SQRT_365

        years = Decimal(n) / DAY_COUNT_365
        if eq > _ZERO and years > _ZERO:
            cagr = (eq.ln() / years).exp() - _ONE
        else:
            cagr = -_ONE
        calmar = (cagr / max_dd) if max_dd > _ZERO else _ZERO

        # Non-overlapping 7-day weekly sums (matching HL_EDGE #118 overlap-adjusted weekly aggregation)
        weekly_sums: List[Decimal] = []
        for idx in range(0, n, 7):
            chunk = rets[idx : idx + 7]
            if chunk:
                weekly_sums.append(sum(chunk, _ZERO))
        worst_wk = min(weekly_sums) if weekly_sums else _ZERO
        best_wk = max(weekly_sums) if weekly_sums else _ZERO
        wk_over_5 = sum(1 for w in weekly_sums if w < Decimal("-0.05"))
        wk_over_3 = sum(1 for w in weekly_sums if w < Decimal("-0.03"))

        # Exact Decimal PSR & DSR (Bailey & Lopez de Prado 2014) with firm REGISTRY_TRIALS
        psr = _ZERO
        dsr = _ZERO
        if n >= 10 and std_r > _ZERO:
            m3 = sum(((r - mean_r) ** 3 for r in rets), _ZERO) / Decimal(n)
            m4 = sum(((r - mean_r) ** 4 for r in rets), _ZERO) / Decimal(n)
            g3 = m3 / (std_r ** 3)
            g4 = m4 / (std_r ** 4)
            denom_sq = _ONE - g3 * sr_daily + ((g4 - _ONE) / Decimal("4")) * sr_daily * sr_daily
            if denom_sq < Decimal("1e-12"):
                denom_sq = Decimal("1e-12")
            denom = denom_sq.sqrt()
            sqrt_n1 = Decimal(n - 1).sqrt()
            psr = dec_norm_cdf(sr_daily * sqrt_n1 / denom)

            n_tr = Decimal(int(REGISTRY_TRIALS))
            if n_tr > _ONE:
                z1 = dec_norm_ppf(_ONE - _ONE / n_tr)
                z2 = dec_norm_ppf(_ONE - _ONE / (n_tr * _E))
                sr_star = FIRM_VAR_SR_DAILY.sqrt() * ((_ONE - _EULER_GAMMA) * z1 + _EULER_GAMMA * z2)
                dsr = dec_norm_cdf((sr_daily - sr_star) * sqrt_n1 / denom)

        return {
            "days": n,
            "final_equity": str(_q6(eq)),
            "cagr_pct": str(_q2(cagr * _HUNDRED)),
            "sharpe": str(_q4(sr_ann)),
            "calmar": str(_q4(calmar)),
            "max_dd_pct": str(_q2(max_dd * _HUNDRED)),
            "worst_day_pct": str(_q2(worst_day * _HUNDRED)),
            "worst_week_pct": str(_q2(worst_wk * _HUNDRED)),
            "best_week_pct": str(_q2(best_wk * _HUNDRED)),
            "weeks": len(weekly_sums),
            "weeks_lost_over_5pct": wk_over_5,
            "weeks_lost_over_3pct": wk_over_3,
            "psr": str(_q4(psr)),
            "dsr": str(_q4(dsr)),
            "registry_trials": int(REGISTRY_TRIALS),
        }


def _weekly_t_stat(
    ordered_dates: Sequence[str],
    book_daily: Mapping[str, Decimal],
    control_daily: Mapping[str, Decimal],
) -> Decimal:
    """Weekly book-minus-control t-statistic (non-overlapping 7-day blocks to avoid tranche overlap)."""
    common = [d for d in ordered_dates if d in book_daily and d in control_daily]
    diffs = [book_daily[d] - control_daily[d] for d in common]
    wk: List[Decimal] = []
    for idx in range(0, len(diffs), 7):
        chunk = diffs[idx : idx + 7]
        if len(chunk) >= 3:
            wk.append(sum(chunk, _ZERO))
    if len(wk) < 3:
        return _ZERO
    with localcontext(_CALC_CTX):
        m = sum(wk, _ZERO) / Decimal(len(wk))
        v = sum(((x - m) * (x - m) for x in wk), _ZERO) / Decimal(len(wk) - 1)
        if v <= _ZERO:
            return _ZERO
        se = (v / Decimal(len(wk))).sqrt()
        return m / se


# --------------------------------------------------------------------------- core simulator
def simulate_catbond_book(
    *,
    dates: Sequence[str],
    spot_by_coin: Mapping[str, Mapping[str, Decimal]],
    iv_by_coin: Mapping[str, Mapping[str, Optional[Decimal]]],
    btc_closes: Mapping[str, Decimal],
    box_stress_bp: Mapping[str, Optional[Decimal]],
    config: CatBondConfig,
    eval_start: Optional[str] = None,
    eval_end: Optional[str] = None,
    ma_window: int = BTC_MA200_WINDOW,
    slope_lag: int = BTC_MA200_SLOPE_LAG,
) -> Dict[str, Any]:
    """Run strictly causal Cat-Bond / Vol-Premium simulation on exact Decimal daily series.

    Timing invariant (zero lookahead):
      - All decisions at day t close use ONLY spot/IV/BTC/MA200/box_stress <= t.
      - A tranche opened at day t settles at day t + tenor_days on spot[t + tenor_days].
      - Return is booked strictly on the settlement date (t + tenor_days).
      - Evaluation slice [eval_start, eval_end] truncates reporting without leaking future dates.
    """
    ordered = list(dates)
    if len(ordered) <= config.tenor_days:
        raise CatBondValidationError("INSUFFICIENT_DATES", f"Need > {config.tenor_days} dates, got {len(ordered)}.")
    coins = sorted(spot_by_coin.keys())
    if not coins:
        raise CatBondValidationError("EMPTY_UNIVERSE", "spot_by_coin must have at least one coin.")

    regime_map = evaluate_calm_uptrend_regime_series(
        ordered,
        btc_closes,
        box_stress_bp,
        ma_window=ma_window,
        slope_lag=slope_lag,
        box_threshold_bp=config.box_stress_threshold_bp,
    )

    rv_by_coin: Dict[str, Dict[str, Optional[Decimal]]] = {}
    if config.use_realized_vol_control:
        for c in coins:
            rv_by_coin[c] = compute_causal_realized_vol_series(ordered, spot_by_coin[c], window=REALIZED_VOL_WINDOW)

    # Accumulate settled returns by settlement date
    settled_daily: Dict[str, Decimal] = {d: _ZERO for d in ordered}
    tranche_records: List[Dict[str, Any]] = []
    tranches_opened = 0
    tranches_gated_off = 0
    tranches_rejected_credit = 0
    wing_cap_violations = 0
    wing_saved_total = _ZERO
    max_theoretical_tranche_loss = _ZERO
    worst_realized_tranche_ret = _ZERO

    date_to_idx = {d: i for i, d in enumerate(ordered)}
    n_coins = len(coins)

    with localcontext(_CALC_CTX):
        for i, entry_date in enumerate(ordered):
            settle_idx = i + config.tenor_days
            if settle_idx >= len(ordered):
                break
            settle_date = ordered[settle_idx]
            if eval_end is not None and settle_date > eval_end:
                continue
            if eval_start is not None and settle_date < eval_start:
                continue

            gate = regime_map[entry_date]
            if config.use_regime_gate and not gate.allow_new_tranche:
                tranches_gated_off += n_coins
                continue

            iv_idx = i - config.stale_iv_days
            if iv_idx < 0:
                continue
            iv_date = ordered[iv_idx]

            for coin in coins:
                s_map = spot_by_coin[coin]
                if entry_date not in s_map or settle_date not in s_map:
                    continue
                s0 = _require_decimal(s_map[entry_date], name=f"spot[{coin}][{entry_date}]", allow_zero=False, allow_negative=False)
                st = _require_decimal(s_map[settle_date], name=f"spot[{coin}][{settle_date}]", allow_zero=False, allow_negative=False)

                raw_iv = rv_by_coin[coin].get(iv_date) if config.use_realized_vol_control else iv_by_coin.get(coin, {}).get(iv_date)
                if raw_iv is None:
                    continue
                iv_val = _require_decimal(raw_iv, name=f"iv[{coin}][{iv_date}]", allow_zero=False, allow_negative=False)

                if config.use_wing_hedge:
                    struct = build_proxy_iron_condor(
                        underlying=coin,
                        spot=s0,
                        iv_pct=iv_val,
                        as_of_ms=i * 86_400_000,
                        config=config,
                        n_coins=n_coins,
                    )
                    if not struct.accepted:
                        tranches_rejected_credit += 1
                        continue
                    res = settle_iron_condor(
                        struct,
                        st,
                        n_tranches=config.tenor_days,
                        n_coins=n_coins,
                        cost_mult=config.cost_mult,
                    )
                    if not res.within_max_loss_cap:
                        wing_cap_violations += 1
                    tranche_cap = (
                        struct.max_single_expiry_loss_frac
                        * struct.effective_notional_scale
                        / Decimal(config.tenor_days * n_coins)
                    )
                    if tranche_cap > max_theoretical_tranche_loss:
                        max_theoretical_tranche_loss = tranche_cap
                    if res.scaled_tranche_return < worst_realized_tranche_ret:
                        worst_realized_tranche_ret = res.scaled_tranche_return
                    wing_saved_total += res.wing_hedge_saved_usd / s0
                    settled_daily[settle_date] += res.scaled_tranche_return
                    tranches_opened += 1
                    tranche_records.append(
                        {
                            "entry_date": entry_date,
                            "settle_date": settle_date,
                            "coin": coin,
                            "k_lp": str(_q4(struct.long_put_wing.strike)),
                            "k_sp": str(_q4(struct.short_put.strike)),
                            "k_sc": str(_q4(struct.short_call.strike)),
                            "k_lc": str(_q4(struct.long_call_wing.strike)),
                            "net_credit_frac": str(_q6(struct.net_credit_usd / s0)),
                            "max_loss_tranche_frac": str(_q6(tranche_cap)),
                            "scaled_ret": str(_q8(res.scaled_tranche_return)),
                        }
                    )
                else:
                    scaled_ret, _raw_ret = _price_and_settle_unhedged_or_legacy118(
                        spot_entry=s0,
                        spot_expiry=st,
                        iv_pct=iv_val,
                        config=config,
                        n_coins=n_coins,
                    )
                    if scaled_ret < worst_realized_tranche_ret:
                        worst_realized_tranche_ret = scaled_ret
                    settled_daily[settle_date] += scaled_ret
                    tranches_opened += 1
                    tranche_records.append(
                        {
                            "entry_date": entry_date,
                            "settle_date": settle_date,
                            "coin": coin,
                            "scaled_ret": str(_q8(scaled_ret)),
                        }
                    )

    eval_dates = [
        d for d in ordered
        if (eval_start is None or d >= eval_start) and (eval_end is None or d <= eval_end)
        and date_to_idx[d] >= config.tenor_days
    ]
    eval_daily = {d: settled_daily[d] for d in eval_dates}
    metrics = _compute_series_metrics(eval_dates, eval_daily)

    total_eligible = tranches_opened + tranches_gated_off + tranches_rejected_credit
    active_pct = (
        _q2((Decimal(tranches_opened) / Decimal(total_eligible)) * _HUNDRED)
        if total_eligible > 0
        else _ZERO
    )

    return {
        "variant": config.name,
        "use_wing_hedge": config.use_wing_hedge,
        "use_legacy_put_only_118": config.use_legacy_put_only_118,
        "use_regime_gate": config.use_regime_gate,
        "vol_target_scale": str(config.vol_target_scale),
        "short_delta": str(config.short_delta),
        "wing_delta": str(config.wing_delta),
        "settlement_mode": config.settlement_mode,
        "cost_mult": str(config.cost_mult),
        "tranches_opened": tranches_opened,
        "tranches_gated_off": tranches_gated_off,
        "tranches_rejected_credit": tranches_rejected_credit,
        "active_tranche_pct": str(active_pct),
        "wing_cap_violations": wing_cap_violations,
        "max_theoretical_tranche_loss_pct": str(_q4(max_theoretical_tranche_loss * _HUNDRED)),
        "worst_realized_tranche_ret_pct": str(_q4(worst_realized_tranche_ret * _HUNDRED)),
        "metrics": metrics,
        "daily_returns": eval_daily,
        "tranche_records": tranche_records,
        "regime_summary": {
            "eval_days": len(eval_dates),
            "calm_uptrend_days": sum(1 for d in eval_dates if regime_map[d].allow_new_tranche),
            "btc_below_ma200_days": sum(1 for d in eval_dates if not regime_map[d].btc_above_ma200),
            "ma200_falling_days": sum(1 for d in eval_dates if not regime_map[d].ma200_rising),
            "box_stress_blocked_days": sum(1 for d in eval_dates if not regime_map[d].box_stress_calm),
        },
    }


# --------------------------------------------------------------------------- prefix_sha256 causality proof
def compute_catbond_prefix_sha256(
    *,
    dates: Sequence[str],
    spot_by_coin: Mapping[str, Mapping[str, Decimal]],
    iv_by_coin: Mapping[str, Mapping[str, Optional[Decimal]]],
    btc_closes: Mapping[str, Decimal],
    box_stress_bp: Mapping[str, Optional[Decimal]],
    config: CatBondConfig,
    cutoff_date: str,
    ma_window: int = BTC_MA200_WINDOW,
    slope_lag: int = BTC_MA200_SLOPE_LAG,
) -> str:
    """Hash all causal regime gates, strikes, credits, and settled returns up to `cutoff_date` inclusive."""
    ordered = list(dates)
    regime = evaluate_calm_uptrend_regime_series(
        ordered,
        btc_closes,
        box_stress_bp,
        ma_window=ma_window,
        slope_lag=slope_lag,
        box_threshold_bp=config.box_stress_threshold_bp,
    )
    sim = simulate_catbond_book(
        dates=ordered,
        spot_by_coin=spot_by_coin,
        iv_by_coin=iv_by_coin,
        btc_closes=btc_closes,
        box_stress_bp=box_stress_bp,
        config=config,
        eval_end=cutoff_date,
        ma_window=ma_window,
        slope_lag=slope_lag,
    )
    prefix_rows = {
        "cutoff_date": cutoff_date,
        "regime": [
            {
                "d": d,
                "allow": regime[d].allow_new_tranche,
                "ma": str(_q6(regime[d].btc_ma200)) if regime[d].btc_ma200 is not None else None,
                "slope": str(_q6(regime[d].btc_ma200_slope)) if regime[d].btc_ma200_slope is not None else None,
                "reason": regime[d].block_reason,
            }
            for d in ordered
            if d <= cutoff_date
        ],
        "daily_returns": [
            {"d": d, "r": str(_q8(r))}
            for d, r in sorted(sim["daily_returns"].items())
            if d <= cutoff_date
        ],
        "tranches": [t for t in sim["tranche_records"] if t["settle_date"] <= cutoff_date],
    }
    return _canonical_sha256(prefix_rows)


def verify_catbond_causality(
    *,
    dates: Sequence[str],
    spot_by_coin: Mapping[str, Mapping[str, Decimal]],
    iv_by_coin: Mapping[str, Mapping[str, Optional[Decimal]]],
    btc_closes: Mapping[str, Decimal],
    box_stress_bp: Mapping[str, Optional[Decimal]],
    config: CatBondConfig,
    cutoff_date: str,
    ma_window: int = BTC_MA200_WINDOW,
    slope_lag: int = BTC_MA200_SLOPE_LAG,
) -> Dict[str, Any]:
    """Prove strict lookahead invariance: mutating OR truncating ALL data > cutoff_date keeps prefix_sha256 identical."""
    ordered = list(dates)
    h_orig = compute_catbond_prefix_sha256(
        dates=ordered,
        spot_by_coin=spot_by_coin,
        iv_by_coin=iv_by_coin,
        btc_closes=btc_closes,
        box_stress_bp=box_stress_bp,
        config=config,
        cutoff_date=cutoff_date,
        ma_window=ma_window,
        slope_lag=slope_lag,
    )

    # Deterministic hostile future perturbation (wild crashes, melt-ups, extreme vol & box stress > cutoff)
    mut_spot: Dict[str, Dict[str, Decimal]] = {c: dict(m) for c, m in spot_by_coin.items()}
    mut_iv: Dict[str, Dict[str, Optional[Decimal]]] = {c: dict(m) for c, m in iv_by_coin.items()}
    mut_btc = dict(btc_closes)
    mut_box = dict(box_stress_bp)
    future_dates = [d for d in ordered if d > cutoff_date]
    for k, d in enumerate(future_dates):
        mult = Decimal("0.35") if (k % 2 == 0) else Decimal("2.40")
        mut_btc[d] = mut_btc[d] * mult
        mut_box[d] = Decimal("250") if (k % 2 == 0) else Decimal("12")
        for c in mut_spot:
            if d in mut_spot[c]:
                mut_spot[c][d] = mut_spot[c][d] * mult
            if d in mut_iv[c] and mut_iv[c][d] is not None:
                mut_iv[c][d] = Decimal("140") if (k % 2 == 0) else Decimal("18")

    h_mut = compute_catbond_prefix_sha256(
        dates=ordered,
        spot_by_coin=mut_spot,
        iv_by_coin=mut_iv,
        btc_closes=mut_btc,
        box_stress_bp=mut_box,
        config=config,
        cutoff_date=cutoff_date,
        ma_window=ma_window,
        slope_lag=slope_lag,
    )

    trunc_dates = [d for d in ordered if d <= cutoff_date]
    trunc_spot = {c: {d: m[d] for d in trunc_dates if d in m} for c, m in spot_by_coin.items()}
    trunc_iv = {c: {d: m[d] for d in trunc_dates if d in m} for c, m in iv_by_coin.items()}
    trunc_btc = {d: btc_closes[d] for d in trunc_dates}
    trunc_box = {d: box_stress_bp.get(d) for d in trunc_dates}

    h_trunc = compute_catbond_prefix_sha256(
        dates=trunc_dates,
        spot_by_coin=trunc_spot,
        iv_by_coin=trunc_iv,
        btc_closes=trunc_btc,
        box_stress_bp=trunc_box,
        config=config,
        cutoff_date=cutoff_date,
        ma_window=ma_window,
        slope_lag=slope_lag,
    )

    invariant = hmac.compare_digest(h_orig, h_mut) and hmac.compare_digest(h_orig, h_trunc)
    return {
        "cutoff_date": cutoff_date,
        "future_days_mutated": len(future_dates),
        "prefix_sha256_original": h_orig,
        "prefix_sha256_mutated_future": h_mut,
        "prefix_sha256_truncated_future": h_trunc,
        "causality_invariant": invariant,
    }


# --------------------------------------------------------------------------- full comparative study
def run_comparative_catbond_study(
    *,
    dates: Sequence[str],
    spot_by_coin: Mapping[str, Mapping[str, Decimal]],
    iv_by_coin: Mapping[str, Mapping[str, Optional[Decimal]]],
    btc_closes: Mapping[str, Decimal],
    box_stress_bp: Mapping[str, Optional[Decimal]],
    eval_start: str = DEV_START,
    eval_end: str = DEV_END,
    data_source: str = DATA_SOURCE_PROXY,
    box_stress_source: str = BOX_STRESS_SOURCE_PROXY,
    ma_window: int = BTC_MA200_WINDOW,
    slope_lag: int = BTC_MA200_SLOPE_LAG,
) -> Dict[str, Any]:
    """Compare Unhedged Straddle vs Legacy #118 Put-Only vs Wing-Hedged vs Cat-Bond (Wing+Gate)."""
    ordered = list(dates)

    cfg_unhedged = CatBondConfig(
        name="UNHEDGED_STRADDLE_1X",
        use_wing_hedge=False,
        use_legacy_put_only_118=False,
        use_regime_gate=False,
        vol_target_scale=LEGACY_VOL_TARGET_SCALE,
        short_delta=ATM_SHORT_DELTA,
        sell_iv_haircut_pts=Decimal("1.0"),
        put_wing_skew=_ZERO,
        call_wing_skew=_ZERO,
    )
    cfg_legacy118 = CatBondConfig(
        name="LEGACY_118_PUT_ONLY_1X",
        use_wing_hedge=False,
        use_legacy_put_only_118=True,
        use_regime_gate=False,
        vol_target_scale=LEGACY_VOL_TARGET_SCALE,
        short_delta=ATM_SHORT_DELTA,
        sell_iv_haircut_pts=Decimal("1.0"),
        buy_wing_iv_haircut_pts=Decimal("2.0"),
        put_wing_skew=_ZERO,
        call_wing_skew=_ZERO,
    )
    cfg_wing_only = CatBondConfig(
        name="WING_HEDGED_HALF_VOL_NO_GATE",
        use_wing_hedge=True,
        use_regime_gate=False,
        vol_target_scale=HALF_VOL_TARGET_SCALE,
        short_delta=DEFAULT_SHORT_DELTA,
        wing_delta=DEFAULT_WING_DELTA,
    )
    cfg_catbond_matched118 = CatBondConfig(
        name="CATBOND_MATCHED_118_FLAT_BVOL",
        use_wing_hedge=True,
        use_regime_gate=True,
        vol_target_scale=HALF_VOL_TARGET_SCALE,
        short_delta=DEFAULT_SHORT_DELTA,
        wing_delta=DEFAULT_WING_DELTA,
        sell_iv_haircut_pts=Decimal("1.0"),
        buy_wing_iv_haircut_pts=Decimal("2.0"),
        put_wing_skew=_ZERO,
        call_wing_skew=_ZERO,
    )
    cfg_catbond = CatBondConfig(
        name="CATBOND_WING_HEDGED_REGIME_GATED",
        use_wing_hedge=True,
        use_regime_gate=True,
        vol_target_scale=HALF_VOL_TARGET_SCALE,
        short_delta=DEFAULT_SHORT_DELTA,
        wing_delta=DEFAULT_WING_DELTA,
    )
    cfg_catbond_control = CatBondConfig(
        name="CATBOND_REALIZED_VOL_CONTROL",
        use_wing_hedge=True,
        use_regime_gate=True,
        vol_target_scale=HALF_VOL_TARGET_SCALE,
        short_delta=DEFAULT_SHORT_DELTA,
        wing_delta=DEFAULT_WING_DELTA,
        use_realized_vol_control=True,
    )
    cfg_catbond_2x = CatBondConfig(
        name="CATBOND_STRESS_2X_COST",
        use_wing_hedge=True,
        use_regime_gate=True,
        vol_target_scale=HALF_VOL_TARGET_SCALE,
        short_delta=DEFAULT_SHORT_DELTA,
        wing_delta=DEFAULT_WING_DELTA,
        cost_mult=_TWO,
    )
    cfg_catbond_skew = CatBondConfig(
        name="CATBOND_STRESS_SKEW",
        use_wing_hedge=True,
        use_regime_gate=True,
        vol_target_scale=HALF_VOL_TARGET_SCALE,
        short_delta=DEFAULT_SHORT_DELTA,
        wing_delta=DEFAULT_WING_DELTA,
        put_wing_skew=PROXY_STRESS_PUT_SKEW,
        call_wing_skew=PROXY_STRESS_CALL_SKEW,
    )
    cfg_catbond_stale = CatBondConfig(
        name="CATBOND_STRESS_STALE_1D_IV",
        use_wing_hedge=True,
        use_regime_gate=True,
        vol_target_scale=HALF_VOL_TARGET_SCALE,
        short_delta=DEFAULT_SHORT_DELTA,
        wing_delta=DEFAULT_WING_DELTA,
        stale_iv_days=1,
    )

    sims = {}
    for cfg in (
        cfg_unhedged,
        cfg_legacy118,
        cfg_wing_only,
        cfg_catbond_matched118,
        cfg_catbond,
        cfg_catbond_control,
        cfg_catbond_2x,
        cfg_catbond_skew,
        cfg_catbond_stale,
    ):
        sims[cfg.name] = simulate_catbond_book(
            dates=ordered,
            spot_by_coin=spot_by_coin,
            iv_by_coin=iv_by_coin,
            btc_closes=btc_closes,
            box_stress_bp=box_stress_bp,
            config=cfg,
            eval_start=eval_start,
            eval_end=eval_end,
            ma_window=ma_window,
            slope_lag=slope_lag,
        )

    cat_sim = sims[cfg_catbond.name]
    ctrl_sim = sims[cfg_catbond_control.name]
    eval_dates = sorted(cat_sim["daily_returns"].keys())
    t_vs_ctrl = _weekly_t_stat(eval_dates, cat_sim["daily_returns"], ctrl_sim["daily_returns"])

    # Cutoff for causality proof: midpoint of eval_dates
    cutoff_idx = max(ma_window + slope_lag + 10, len(ordered) // 2)
    if cutoff_idx >= len(ordered) - 1:
        cutoff_idx = max(0, len(ordered) - 2)
    causality = verify_catbond_causality(
        dates=ordered,
        spot_by_coin=spot_by_coin,
        iv_by_coin=iv_by_coin,
        btc_closes=btc_closes,
        box_stress_bp=box_stress_bp,
        config=cfg_catbond,
        cutoff_date=ordered[cutoff_idx],
        ma_window=ma_window,
        slope_lag=slope_lag,
    )

    # Evaluate pre-registered development pass bar honestly
    cat_sr = Decimal(cat_sim["metrics"]["sharpe"])
    cat_dd = Decimal(cat_sim["metrics"]["max_dd_pct"]) / _HUNDRED
    cat_wk = Decimal(cat_sim["metrics"]["worst_week_pct"]) / _HUNDRED
    sr_2x = Decimal(sims[cfg_catbond_2x.name]["metrics"]["sharpe"])
    sr_sk = Decimal(sims[cfg_catbond_skew.name]["metrics"]["sharpe"])
    sr_st = Decimal(sims[cfg_catbond_stale.name]["metrics"]["sharpe"])

    passes_dev_bar = (
        cat_sr > DEV_SHARPE_BAR
        and t_vs_ctrl >= DEV_T_VS_CONTROL_BAR
        and cat_dd < DEV_MAX_DD_BAR
        and cat_wk > DEV_WORST_WEEK_BAR
        and min(sr_2x, sr_sk, sr_st) > _ZERO
        and cat_sim["wing_cap_violations"] == 0
        and causality["causality_invariant"]
    )

    def _strip_heavy(s: Dict[str, Any]) -> Dict[str, Any]:
        return {k: v for k, v in s.items() if k not in ("daily_returns", "tranche_records")}

    report: Dict[str, Any] = {
        "schema": SCHEMA,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "data_source": data_source,
        "box_stress_source": box_stress_source,
        "proxy_notice": PROXY_BANNER if data_source == DATA_SOURCE_PROXY else "REAL_DERIBIT_CHAIN",
        "eval_period": {"start": eval_start, "end": eval_end, "holdout_locked": True},
        "registry_trials": int(REGISTRY_TRIALS),
        "variants": {name: _strip_heavy(sim) for name, sim in sims.items()},
        "catbond_vs_control_weekly_t": str(_q4(t_vs_ctrl)),
        "tail_reduction_vs_legacy118": {
            "legacy118_max_dd_pct": sims[cfg_legacy118.name]["metrics"]["max_dd_pct"],
            "catbond_max_dd_pct": cat_sim["metrics"]["max_dd_pct"],
            "legacy118_worst_day_pct": sims[cfg_legacy118.name]["metrics"]["worst_day_pct"],
            "catbond_worst_day_pct": cat_sim["metrics"]["worst_day_pct"],
            "legacy118_worst_week_pct": sims[cfg_legacy118.name]["metrics"]["worst_week_pct"],
            "catbond_worst_week_pct": cat_sim["metrics"]["worst_week_pct"],
            "unhedged_max_dd_pct": sims[cfg_unhedged.name]["metrics"]["max_dd_pct"],
            "unhedged_worst_day_pct": sims[cfg_unhedged.name]["metrics"]["worst_day_pct"],
        },
        "dev_pass_bar": {
            "sharpe_gt_0_75": cat_sr > DEV_SHARPE_BAR,
            "weekly_t_vs_control_ge_2_0": t_vs_ctrl >= DEV_T_VS_CONTROL_BAR,
            "max_dd_lt_12pct": cat_dd < DEV_MAX_DD_BAR,
            "worst_week_gt_neg_3pct": cat_wk > DEV_WORST_WEEK_BAR,
            "all_stresses_positive": min(sr_2x, sr_sk, sr_st) > _ZERO,
            "zero_wing_cap_violations": cat_sim["wing_cap_violations"] == 0,
            "causality_invariant": causality["causality_invariant"],
            "passes_dev_proxy_bar": passes_dev_bar,
        },
        "causality_proof": causality,
    }
    report["snapshot_sha256"] = _canonical_sha256(report)
    return report


# --------------------------------------------------------------------------- local real-data loader (strictly truncated at DEV_END)
def _decimal_from_scalar(val: Any) -> Decimal:
    """Convert numeric parquet scalar at the I/O boundary via clean string formatting (never float inside engine)."""
    s = f"{val:.10f}".rstrip("0").rstrip(".")
    return Decimal(s if s and s != "-0" else "0")


def load_local_bvol_and_spot(
    data_dir: Path,
    *,
    dev_end: str = DEV_END,
) -> Dict[str, Any]:
    """Load local Binance BVOL + BTC/ETH daily spot closes, strictly truncated <= dev_end (holdout LOCKED)."""
    import pandas as pd

    root = Path(data_dir)
    bvol_dir = root / "binance_bvol"
    spot_dir = root / "binance_spot"
    hourly_dir = root / "hourly" / "hours"

    if not bvol_dir.is_dir():
        raise CatBondValidationError("MISSING_BVOL_DIR", f"Missing BVOL directory: {bvol_dir}")

    spot_by_coin: Dict[str, Dict[str, Decimal]] = {}
    iv_by_coin: Dict[str, Dict[str, Optional[Decimal]]] = {}
    common_spot_dates: Optional[set[str]] = None

    for coin in COINS:
        bvol_fp = bvol_dir / f"{coin}.parquet"
        if not bvol_fp.is_file():
            raise CatBondValidationError("MISSING_BVOL_FILE", f"Missing BVOL parquet: {bvol_fp}")
        bdf = pd.read_parquet(bvol_fp)
        bdf.index = pd.to_datetime(bdf.index).normalize()
        bdf = bdf[~bdf.index.duplicated(keep="last")].sort_index()
        bdf = bdf.loc[:dev_end]

        spot_fp = spot_dir / f"{coin}USDT.parquet"
        hourly_fp = hourly_dir / f"{coin}USDT.parquet"
        if spot_fp.is_file():
            sdf = pd.read_parquet(spot_fp)
            sdf.index = pd.to_datetime(sdf.index).normalize()
            sdf = sdf[~sdf.index.duplicated(keep="last")].sort_index()
            s_close = sdf["close"].dropna().loc[:dev_end]
            spot_src = str(spot_fp)
        elif hourly_fp.is_file():
            hdf = pd.read_parquet(hourly_fp)
            hdf.index = pd.to_datetime(hdf.index)
            hdf = hdf.sort_index()
            # Daily UTC close = close of the 23:00 1h bar (GROUND_TRUTH.md §2)
            s_close = hdf["close"].resample("1D").last().dropna().loc[:dev_end]
            spot_src = str(hourly_fp)
        else:
            raise CatBondValidationError("MISSING_SPOT_FILE", f"Neither {spot_fp} nor {hourly_fp} exists.")

        # Warmup window starts >= 250 days before DEV_START for MA200 + 20d slope
        s_close = s_close.loc["2022-09-01":dev_end]
        s_dict = {ts.strftime("%Y-%m-%d"): _decimal_from_scalar(float(v)) for ts, v in s_close.items()}
        iv_dict: Dict[str, Optional[Decimal]] = {
            ts.strftime("%Y-%m-%d"): _decimal_from_scalar(float(v))
            for ts, v in bdf["iv"].dropna().items()
        }
        spot_by_coin[coin] = s_dict
        iv_by_coin[coin] = iv_dict
        dset = set(s_dict.keys())
        common_spot_dates = dset if common_spot_dates is None else (common_spot_dates & dset)

    ordered_dates = sorted(common_spot_dates or set())
    btc_closes = {d: spot_by_coin["BTC"][d] for d in ordered_dates}
    box_proxy = compute_causal_vol_stress_proxy_bp(ordered_dates, btc_closes, iv_by_coin["BTC"])
    box_baseline = {d: NY_FED_BASELINE_BOX_STRESS_BP for d in ordered_dates}

    return {
        "dates": ordered_dates,
        "spot_by_coin": spot_by_coin,
        "iv_by_coin": iv_by_coin,
        "btc_closes": btc_closes,
        "box_stress_proxy_bp": box_proxy,
        "box_stress_baseline_bp": box_baseline,
        "data_root": str(root),
        "bvol_rows": {c: len(iv_by_coin[c]) for c in COINS},
    }


def build_offline_sample_dataset(n_days: int = 340) -> Dict[str, Any]:
    """Deterministic synthetic BTC+ETH+BVOL dataset with calm uptrend + sudden shock windows (no disk I/O)."""
    dates: List[str] = []
    btc: Dict[str, Decimal] = {}
    eth: Dict[str, Decimal] = {}
    btc_iv: Dict[str, Optional[Decimal]] = {}
    eth_iv: Dict[str, Optional[Decimal]] = {}
    box_bp: Dict[str, Optional[Decimal]] = {}

    # Deterministic daily calendar YYYY-MM-DD starting 2024-01-01
    import datetime as dt

    start_d = dt.date(2024, 1, 1)
    p_btc = Decimal("40000")
    p_eth = Decimal("2200")
    with localcontext(_CALC_CTX):
        for i in range(n_days):
            d = (start_d + dt.timedelta(days=i)).isoformat()
            dates.append(d)
            # Calm uptrend for days 0..249, violent crash + chop days 250..285, melt-up shock at day 295, calm thereafter
            if i < 250:
                r_b = Decimal("0.0022") if (i % 3 != 0) else Decimal("-0.0014")
                r_e = Decimal("0.0025") if (i % 3 != 0) else Decimal("-0.0018")
                iv_b = Decimal("52")
                iv_e = Decimal("62")
                b_stress = Decimal("35")
            elif 250 <= i < 285:
                r_b = Decimal("-0.032") if (i % 4 == 0) else Decimal("0.008")
                r_e = Decimal("-0.042") if (i % 4 == 0) else Decimal("0.010")
                iv_b = Decimal("88")
                iv_e = Decimal("98")
                b_stress = Decimal("125")
            elif i == 295:
                # Sudden +32% upside tail event testing call wing cap
                r_b = Decimal("0.32")
                r_e = Decimal("0.36")
                iv_b = Decimal("70")
                iv_e = Decimal("80")
                b_stress = Decimal("45")
            else:
                r_b = Decimal("0.0020") if (i % 2 == 0) else Decimal("-0.0010")
                r_e = Decimal("0.0024") if (i % 2 == 0) else Decimal("-0.0012")
                iv_b = Decimal("55")
                iv_e = Decimal("65")
                b_stress = Decimal("38")

            p_btc = _q4(p_btc * (_ONE + r_b))
            p_eth = _q4(p_eth * (_ONE + r_e))
            btc[d] = p_btc
            eth[d] = p_eth
            btc_iv[d] = iv_b
            eth_iv[d] = iv_e
            box_bp[d] = b_stress

    return {
        "dates": dates,
        "spot_by_coin": {"BTC": btc, "ETH": eth},
        "iv_by_coin": {"BTC": btc_iv, "ETH": eth_iv},
        "btc_closes": btc,
        "box_stress_bp": box_bp,
        "eval_start": dates[225],
        "eval_end": dates[-1],
    }


# --------------------------------------------------------------------------- CLI
def _format_summary(rep: Dict[str, Any]) -> str:
    lines = [
        f"=== Track F #4: Cat-Bond Wing-Hedged vol_premium ({rep['schema']}) ===",
        f"Mode: PAPER_SHADOW_ONLY={rep['paper_shadow_only']} | LIVE_ORDER_CAPABLE={rep['live_order_capable']}",
        f"Data source: {rep['data_source']} | Box stress: {rep['box_stress_source']}",
        f"Period: {rep['eval_period']['start']} .. {rep['eval_period']['end']} (holdout_locked={rep['eval_period']['holdout_locked']})",
        f"Notice: {rep['proxy_notice']}",
        "",
        f"{'Variant':<34s} {'SR':>7s} {'CAGR%':>7s} {'MaxDD%':>7s} {'wDay%':>7s} {'wWk%':>7s} {'Active%':>8s} {'DSR':>7s}",
    ]
    for name, v in rep["variants"].items():
        m = v["metrics"]
        lines.append(
            f"{name:<34s} {m['sharpe']:>7s} {m['cagr_pct']:>7s} {m['max_dd_pct']:>7s} "
            f"{m['worst_day_pct']:>7s} {m['worst_week_pct']:>7s} {v['active_tranche_pct']:>8s} {m['dsr']:>7s}"
        )
    lines.extend(
        [
            "",
            f"Cat-Bond vs Realized-Vol Control weekly t-stat: {rep['catbond_vs_control_weekly_t']}",
            f"Causality prefix_sha256 invariant: {rep['causality_proof']['causality_invariant']} "
            f"(cutoff={rep['causality_proof']['cutoff_date']}, future_days_mutated={rep['causality_proof']['future_days_mutated']})",
            f"Dev proxy pass bar: {rep['dev_pass_bar']['passes_dev_proxy_bar']} ({rep['dev_pass_bar']})",
            f"snapshot_sha256: {rep['snapshot_sha256']}",
        ]
    )
    return "\n".join(lines)


def _resolve_default_data_dir() -> Path:
    local = Path("data")
    if (local / "binance_bvol").is_dir():
        return local
    fallback = Path(r"C:\Users\User\apex-trading-system\data")
    if (fallback / "binance_bvol").is_dir():
        return fallback
    return local


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Track F #4 Cat-Bond Wing-Hedged vol_premium offline study")
    ap.add_argument("--data-dir", type=str, default=None, help="Path to local APEX data/ folder")
    ap.add_argument("--offline-sample", action="store_true", help="Run on deterministic offline sample dataset")
    ap.add_argument(
        "--box-mode",
        choices=("proxy", "baseline35bp"),
        default="proxy",
        help="proxy: causal vol/drawdown stress proxy; baseline35bp: NY Fed 35bp calm baseline (isolates BTC MA200 gate)",
    )
    ap.add_argument("--json", action="store_true", help="Emit full canonical JSON report")
    ap.add_argument("--out", type=str, default=None, help="Optional path to save JSON report")
    args = ap.parse_args(argv)

    if args.offline_sample:
        ds = build_offline_sample_dataset()
        rep = run_comparative_catbond_study(
            dates=ds["dates"],
            spot_by_coin=ds["spot_by_coin"],
            iv_by_coin=ds["iv_by_coin"],
            btc_closes=ds["btc_closes"],
            box_stress_bp=ds["box_stress_bp"],
            eval_start=ds["eval_start"],
            eval_end=ds["eval_end"],
            data_source=DATA_SOURCE_PROXY,
            box_stress_source="SYNTHETIC_SAMPLE",
        )
    else:
        data_root = Path(args.data_dir) if args.data_dir else _resolve_default_data_dir()
        ds = load_local_bvol_and_spot(data_root, dev_end=DEV_END)
        box_series = ds["box_stress_proxy_bp"] if args.box_mode == "proxy" else ds["box_stress_baseline_bp"]
        box_src = BOX_STRESS_SOURCE_PROXY if args.box_mode == "proxy" else BOX_STRESS_SOURCE_BASELINE
        rep = run_comparative_catbond_study(
            dates=ds["dates"],
            spot_by_coin=ds["spot_by_coin"],
            iv_by_coin=ds["iv_by_coin"],
            btc_closes=ds["btc_closes"],
            box_stress_bp=box_series,
            eval_start=DEV_START,
            eval_end=DEV_END,
            data_source=DATA_SOURCE_PROXY,
            box_stress_source=box_src,
        )

    if args.out:
        Path(args.out).write_text(json.dumps(rep, indent=2, sort_keys=True), encoding="utf-8")
    if args.json:
        print(json.dumps(rep, indent=2, sort_keys=True))
    else:
        print(_format_summary(rep))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
