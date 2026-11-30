"""Wave 12: Pure-Stdlib SVI Options Volatility Surface, 25-Delta Skew Arbitrage
& Funding-Financed Tail-Crash Insurance Engine.

Strictly offline, deterministic, pure Python standard-library implementation
(``math``, ``statistics``, ``decimal``, ``hashlib``, ``json``, ``dataclasses``,
``datetime``, ``typing`` ONLY — zero third-party packages, zero network I/O,
zero disk I/O, zero wall-clock calls, zero RNG imports, zero signing/credentials).

Execution Safety
----------------
- ``EXECUTION_MODE = "PAPER_SHADOW_ONLY"``
- ``PAPER_SHADOW_ONLY = True``
- ``LIVE_ORDER_CAPABLE = False`` / ``live_order_capable = False``
- Formal mathematical specification: ``docs/pending/VOL_SURFACE_TAIL_HEDGE_SPEC.md``
- Quant mandates & venue rules: ``docs/GROUND_TRUTH.md`` (§0, §1, §2, §5, §6).

Core Capabilities
-----------------
1. Exact analytical Black-Scholes-Merton pricing & 1st/2nd-order Greeks
   (``Delta``, ``Gamma``, ``Vega``, ``Theta``, ``Vanna``, ``Volga``) + bounded
   hybrid Newton-Raphson / Brent implied volatility solver (pure ``math.erf``).
2. Gatheral (2004) Raw SVI total-variance parameterization ``w(k)`` with
   pure-stdlib Zeliade (2009) seeding + damped Levenberg-Marquardt calibration
   and strict Gatheral-Jacquier butterfly (``g(k) >= 0``), Roger Lee wing-slope
   (``b * (1 + |rho|) <= 2``), and calendar-spread (``dw/dT >= 0``) checks.
3. Strictly causal 25-delta Risk-Reversal (``RR25``) & Butterfly (``BF25``) skew
   arbitrage signal deducting full bid-ask crossing, venue option fees, and
   initial + dynamic gamma perpetual delta-hedge slippage (no mid fills).
4. Exact ``Decimal``-budgeted Funding-Financed OTM Put Crash Insurance sizing
   15-delta / 25-delta protective puts strictly within ``<= 25%`` of realized
   positive perp funding surplus (zero principal borrowing, zero net carry drag)
   with convex crash payoff curves at ``-10% / -20% / -30% / -40% / -50%`` shocks.
5. Strictly causal bar-lagged backtest engine, mandatory future-shuffling
   Lookahead Audit (``verify_no_lookahead``), and secret-free RFC-8259 JSON
   payload builder for APEX Terminal's ``Markets > Options`` tab.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from decimal import Decimal, ROUND_DOWN
import hashlib
import json
import math
import statistics
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

# ---------------------------------------------------------------------------
# 0. Module-Level Safety & Domain Constants
# ---------------------------------------------------------------------------

EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
live_order_capable: bool = False

DAYS_PER_YEAR: float = 365.0
BP_PER_UNIT: float = 10_000.0
MAX_FUNDING_ALLOC_FRAC: float = 0.25
DEFAULT_MAX_QUOTE_AGE_MS: int = 30_000
DEFAULT_CRASH_SHOCKS: Tuple[float, ...] = (-0.10, -0.20, -0.30, -0.40, -0.50)

_SQRT_2: float = math.sqrt(2.0)
_INV_SQRT_2PI: float = 1.0 / math.sqrt(2.0 * math.pi)
_NEG_G_SENTINEL: float = -1.0e9
_CENT: Decimal = Decimal("0.01")

_FORBIDDEN_PAYLOAD_KEYS = frozenset(
    {
        "api_key",
        "apikey",
        "secret",
        "api_secret",
        "private_key",
        "mnemonic",
        "seed_phrase",
        "password",
        "bearer",
        "access_token",
    }
)


@dataclass(frozen=True)
class OptionFeeSchedule:
    """Conservative crypto options & perp-hedge execution friction schedule.

    Per ``docs/GROUND_TRUTH.md`` §1.2, Deribit and OKX options fee schedules are
    marked UNVERIFIED in ``apex/venue_profiles.py`` and must be confirmed before
    any live or testnet options execution. No fills ever occur at mid.
    """

    venue: str = "deribit"
    fee_schedule_verified: bool = False
    maker_fee_under_bp: float = 3.0
    taker_fee_under_bp: float = 3.0
    premium_fee_cap_frac: float = 0.125
    delivery_fee_under_bp: float = 1.5
    default_half_spread_frac: float = 0.04
    atm_half_spread_frac: float = 0.015
    min_half_spread_under_bp: float = 2.0
    perp_hedge_taker_bp: float = 4.5  # Hyperliquid base perp taker (GROUND_TRUTH §1.1)
    perp_hedge_slippage_bp: float = 2.0  # Major coins backtest slippage (GROUND_TRUTH §1.1)
    min_option_tick_frac: float = 1.0e-4
    min_notional_usd: float = 10.0
    contract_step: float = 0.01

    def option_fee_usd(self, spot: float, fill_price: float, is_maker: bool = False) -> float:
        """One-way venue fee per 1-coin option contract (USD)."""
        s = _require_positive(spot, "spot")
        p = _require_non_negative(fill_price, "fill_price")
        bp = self.maker_fee_under_bp if is_maker else self.taker_fee_under_bp
        return min((bp / BP_PER_UNIT) * s, self.premium_fee_cap_frac * p)

    def delivery_fee_usd(self, settle_spot: float, intrinsic: float) -> float:
        """Conservative expiry / monetization fee per 1-coin contract (USD)."""
        s = _require_positive(settle_spot, "settle_spot")
        intr = _require_non_negative(intrinsic, "intrinsic")
        if intr <= 0.0:
            return 0.0
        return min((self.delivery_fee_under_bp / BP_PER_UNIT) * s, self.premium_fee_cap_frac * intr)

    def synthetic_bid_ask(
        self, spot: float, mid_price: float, is_atm: bool = False
    ) -> Tuple[float, float]:
        """Derive conservative bid/ask around a theoretical mid (never mid fills)."""
        s = _require_positive(spot, "spot")
        mid = _require_non_negative(mid_price, "mid_price")
        tick = self.min_option_tick_frac * s
        frac = self.atm_half_spread_frac if is_atm else self.default_half_spread_frac
        half_spread = max(
            frac * mid,
            (self.min_half_spread_under_bp / BP_PER_UNIT) * s,
        )
        bid = max(tick, mid - half_spread)
        ask = max(bid + tick, mid + half_spread)
        return bid, ask

    def perp_cost_rate(self) -> float:
        """Total one-way perp delta-hedge cost fraction (taker fee + slippage)."""
        return (self.perp_hedge_taker_bp + self.perp_hedge_slippage_bp) / BP_PER_UNIT

    def to_dict(self) -> Dict[str, Any]:
        return _sanitize_json(asdict(self))


DERIBIT_FEE_SCHEDULE = OptionFeeSchedule(
    venue="deribit",
    fee_schedule_verified=False,
    maker_fee_under_bp=3.0,
    taker_fee_under_bp=3.0,
    premium_fee_cap_frac=0.125,
    delivery_fee_under_bp=1.5,
    default_half_spread_frac=0.04,
    min_half_spread_under_bp=2.0,
    perp_hedge_taker_bp=4.5,
    perp_hedge_slippage_bp=2.0,
    min_option_tick_frac=1.0e-4,
    min_notional_usd=10.0,
    contract_step=0.01,
)

OKX_FEE_SCHEDULE = OptionFeeSchedule(
    venue="okx",
    fee_schedule_verified=False,
    maker_fee_under_bp=2.0,
    taker_fee_under_bp=3.0,
    premium_fee_cap_frac=0.070,
    delivery_fee_under_bp=1.5,
    default_half_spread_frac=0.04,
    min_half_spread_under_bp=2.0,
    perp_hedge_taker_bp=5.0,
    perp_hedge_slippage_bp=2.0,
    min_option_tick_frac=1.0e-4,
    min_notional_usd=10.0,
    contract_step=0.01,
)

VENUE_FEE_SCHEDULES: Dict[str, OptionFeeSchedule] = {
    "deribit": DERIBIT_FEE_SCHEDULE,
    "okx": OKX_FEE_SCHEDULE,
}


# ---------------------------------------------------------------------------
# 1. Validation, Pure-Stdlib Math & Strict JSON-Safety Helpers
# ---------------------------------------------------------------------------


def _is_finite_real(value: Any) -> bool:
    return (
        isinstance(value, (int, float, Decimal))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _require_finite(value: Any, name: str) -> float:
    if not _is_finite_real(value):
        raise ValueError(f"{name} must be a finite real number, got {value!r}")
    out = float(value)
    return 0.0 if out == 0.0 else out


def _require_positive(value: Any, name: str) -> float:
    out = _require_finite(value, name)
    if out <= 0.0:
        raise ValueError(f"{name} must be strictly positive, got {out!r}")
    return out


def _require_non_negative(value: Any, name: str) -> float:
    out = _require_finite(value, name)
    if out < 0.0:
        raise ValueError(f"{name} must be non-negative, got {out!r}")
    return out


def _normalize_option_type(option_type: str) -> str:
    if not isinstance(option_type, str):
        raise ValueError(f"option_type must be 'call' or 'put', got {option_type!r}")
    key = option_type.strip().lower()
    if key in ("call", "c"):
        return "call"
    if key in ("put", "p"):
        return "put"
    raise ValueError(f"option_type must be 'call' or 'put', got {option_type!r}")


def _to_decimal(value: float, places: int = 12) -> Decimal:
    val = _require_finite(value, "decimal_input")
    return Decimal(f"{val:.{places}f}")


def _norm_pdf(x: float) -> float:
    return math.exp(-0.5 * x * x) * _INV_SQRT_2PI


def _norm_cdf(x: float) -> float:
    """Standard normal CDF using ``math.erf`` (and ``math.erfc`` in deep left tail)."""
    if x < -6.0:
        return 0.5 * math.erfc(-x / _SQRT_2)
    return 0.5 * (1.0 + math.erf(x / _SQRT_2))


def _norm_inv_cdf(p: float) -> float:
    """Inverse standard normal CDF accurate to <1e-15 (Acklam + Halley refinement)."""
    prob = _require_finite(p, "p")
    if prob <= 0.0 or prob >= 1.0:
        raise ValueError(f"p must lie strictly in (0, 1), got {prob!r}")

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
    p_low = 0.02425
    p_high = 1.0 - p_low

    if prob < p_low:
        q = math.sqrt(-2.0 * math.log(prob))
        x = (
            (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5])
            / ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0)
        )
    elif prob <= p_high:
        q = prob - 0.5
        r = q * q
        x = (
            (((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5]) * q
            / (((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r + 1.0)
        )
    else:
        q = math.sqrt(-2.0 * math.log(1.0 - prob))
        x = -(
            (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5])
            / ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0)
        )

    for _ in range(2):
        pdf = _norm_pdf(x)
        if pdf <= 0.0:
            break
        err = _norm_cdf(x) - prob
        u = err / pdf
        denom = 1.0 + 0.5 * x * u
        if abs(denom) > 1e-12:
            x -= u / denom
    return x


def _solve_linear_system(matrix: List[List[float]], rhs: List[float]) -> Optional[List[float]]:
    """Solve dense n x n linear system via Gaussian elimination with partial pivoting."""
    n = len(rhs)
    if n == 0 or len(matrix) != n:
        return None
    aug = [list(matrix[i]) + [rhs[i]] for i in range(n)]

    for col in range(n):
        pivot_row = col
        pivot_val = abs(aug[col][col])
        for row in range(col + 1, n):
            cand = abs(aug[row][col])
            if cand > pivot_val:
                pivot_val = cand
                pivot_row = row
        if pivot_val < 1.0e-15 or not math.isfinite(pivot_val):
            return None
        if pivot_row != col:
            aug[col], aug[pivot_row] = aug[pivot_row], aug[col]

        pivot = aug[col][col]
        for row in range(col + 1, n):
            factor = aug[row][col] / pivot
            if factor == 0.0:
                continue
            for j in range(col, n + 1):
                aug[row][j] -= factor * aug[col][j]

    sol = [0.0] * n
    for i in range(n - 1, -1, -1):
        acc = aug[i][n]
        for j in range(i + 1, n):
            acc -= aug[i][j] * sol[j]
        diag = aug[i][i]
        if abs(diag) < 1.0e-15:
            return None
        val = acc / diag
        if not math.isfinite(val):
            return None
        sol[i] = val
    return sol


def _brent_root(
    fn: Any,
    a: float,
    b: float,
    tol: float = 1.0e-12,
    max_iter: int = 100,
) -> float:
    """Safeguarded Brent's root-finding algorithm on bracket [a, b]."""
    fa = float(fn(a))
    fb = float(fn(b))
    if not (math.isfinite(fa) and math.isfinite(fb)):
        raise ValueError("Non-finite function value at bracket endpoints")
    if abs(fa) <= tol:
        return a
    if abs(fb) <= tol:
        return b
    if fa * fb > 0.0:
        raise ValueError(f"Root is not bracketed on [{a}, {b}]: f(a)={fa}, f(b)={fb}")

    c = a
    fc = fa
    d = b - a
    e = d

    for _ in range(max_iter):
        if fb * fc > 0.0:
            c = a
            fc = fa
            d = b - a
            e = d
        if abs(fc) < abs(fb):
            a, b, c = b, c, b
            fa, fb, fc = fb, fc, fb

        tol1 = 2.0 * 2.220446049250313e-16 * abs(b) + 0.5 * tol
        xm = 0.5 * (c - b)
        if abs(xm) <= tol1 or abs(fb) <= tol:
            return b

        if abs(e) >= tol1 and abs(fa) > abs(fb):
            s = fb / fa
            if a == c:
                p = 2.0 * xm * s
                q = 1.0 - s
            else:
                q = fa / fc
                r = fb / fc
                p = s * (2.0 * xm * q * (q - r) - (b - a) * (r - 1.0))
                q = (q - 1.0) * (r - 1.0) * (s - 1.0)
            if p > 0.0:
                q = -q
            p = abs(p)
            cond1 = 2.0 * p < min(3.0 * xm * q - abs(tol1 * q), abs(e * q))
            if cond1:
                e = d
                d = p / q
            else:
                d = xm
                e = d
        else:
            d = xm
            e = d

        a = b
        fa = fb
        if abs(d) > tol1:
            b += d
        else:
            b += tol1 if xm >= 0.0 else -tol1
        fb = float(fn(b))
        if not math.isfinite(fb):
            raise ValueError("Non-finite function evaluation during Brent iteration")

    return b


def _sanitize_json(obj: Any) -> Any:
    """Recursively sanitize values into strict RFC-8259 JSON primitives."""
    if obj is None or isinstance(obj, bool):
        return obj
    if isinstance(obj, int):
        return int(obj)
    if isinstance(obj, Decimal):
        val = float(obj)
        if not math.isfinite(val):
            raise ValueError(f"Non-finite Decimal encountered: {obj!r}")
        return 0.0 if val == 0.0 else val
    if isinstance(obj, float):
        if not math.isfinite(obj):
            raise ValueError(f"Non-finite float encountered during JSON sanitization: {obj!r}")
        return 0.0 if obj == 0.0 else obj
    if isinstance(obj, str):
        return obj
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        return _sanitize_json(obj.to_dict())
    if isinstance(obj, Mapping):
        clean: Dict[str, Any] = {}
        for k, v in obj.items():
            key_str = str(k)
            if key_str.lower() in _FORBIDDEN_PAYLOAD_KEYS:
                raise ValueError(f"Forbidden secret-like key in output payload: {key_str!r}")
            clean[key_str] = _sanitize_json(v)
        return clean
    if isinstance(obj, (list, tuple)):
        return [_sanitize_json(item) for item in obj]
    raise TypeError(f"Unsupported type for JSON sanitization: {type(obj).__name__}")


def _canonical_sha256(obj: Any) -> str:
    """Compute deterministic SHA-256 hex digest over canonical RFC-8259 JSON."""
    payload = json.dumps(_sanitize_json(obj), sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# 2. Black-Scholes-Merton Pricing, Full Analytical Greeks & IV Solver
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BSMResult:
    """Exact Black-Scholes-Merton fair value and analytical 1st/2nd-order Greeks."""

    option_type: str
    price: float
    forward: float
    discount_factor: float
    d1: float
    d2: float
    delta: float
    gamma: float
    vega: float
    theta: float
    vanna: float
    volga: float
    intrinsic: float
    time_value: float

    def to_dict(self) -> Dict[str, Any]:
        return _sanitize_json(asdict(self))


def bsm_price_and_greeks(
    spot: float,
    strike: float,
    tte: float,
    vol: float,
    option_type: str = "call",
    rate: float = 0.0,
    carry_yield: float = 0.0,
) -> BSMResult:
    """Compute analytical BSM price and Delta, Gamma, Vega, Theta, Vanna, Volga.

    Units & conventions:
    - ``tte`` in years (365-day crypto calendar); ``vol`` annualized decimal.
    - ``vega`` is exact ``dV / d(vol)`` (per 1.00 vol unit).
    - ``theta`` is exact ``-dV / d(tte)`` (per year).
    - Put-call parity holds to machine precision: ``C - P = F * df - K * df``.
    """
    s = _require_positive(spot, "spot")
    k = _require_positive(strike, "strike")
    t = _require_positive(tte, "tte")
    sigma = _require_positive(vol, "vol")
    r = _require_finite(rate, "rate")
    q = _require_finite(carry_yield, "carry_yield")
    opt = _normalize_option_type(option_type)

    sqrt_t = math.sqrt(t)
    vol_sqrt_t = sigma * sqrt_t
    df = math.exp(-r * t)
    dq = math.exp(-q * t)
    forward = s * math.exp((r - q) * t)

    d1 = (math.log(forward / k) + 0.5 * sigma * sigma * t) / vol_sqrt_t
    d2 = d1 - vol_sqrt_t

    pdf_d1 = _norm_pdf(d1)
    nd1 = _norm_cdf(d1)
    nd2 = _norm_cdf(d2)
    n_neg_d1 = _norm_cdf(-d1)
    n_neg_d2 = _norm_cdf(-d2)

    if opt == "call":
        price = df * (forward * nd1 - k * nd2)
        delta = dq * nd1
        theta = (
            -(s * dq * pdf_d1 * sigma) / (2.0 * sqrt_t)
            + q * s * dq * nd1
            - r * k * df * nd2
        )
        intrinsic = max(forward * df - k * df, 0.0)
    else:
        price = df * (k * n_neg_d2 - forward * n_neg_d1)
        delta = -dq * n_neg_d1
        theta = (
            -(s * dq * pdf_d1 * sigma) / (2.0 * sqrt_t)
            - q * s * dq * n_neg_d1
            + r * k * df * n_neg_d2
        )
        intrinsic = max(k * df - forward * df, 0.0)

    # Guard against tiny negative floating-point dust in deep OTM wings
    price = max(price, 0.0)
    time_value = max(price - intrinsic, 0.0)

    gamma = (dq * pdf_d1) / (s * vol_sqrt_t)
    vega = s * dq * pdf_d1 * sqrt_t
    vanna = -dq * pdf_d1 * (d2 / sigma)
    volga = vega * (d1 * d2 / sigma)

    return BSMResult(
        option_type=opt,
        price=price,
        forward=forward,
        discount_factor=df,
        d1=d1,
        d2=d2,
        delta=delta,
        gamma=gamma,
        vega=vega,
        theta=theta,
        vanna=vanna,
        volga=volga,
        intrinsic=intrinsic,
        time_value=time_value,
    )


def implied_volatility(
    market_price: float,
    spot: float,
    strike: float,
    tte: float,
    option_type: str = "call",
    rate: float = 0.0,
    carry_yield: float = 0.0,
    vol_min: float = 1.0e-6,
    vol_max: float = 10.0,
    tol: float = 1.0e-11,
    max_iter: int = 100,
) -> float:
    """Invert BSM price for implied volatility via safeguarded Newton + Brent.

    Fails closed (raises ``ValueError``) on non-finite inputs, prices violating
    static no-arbitrage bounds, or prices outside ``[bsm(vol_min), bsm(vol_max)]``.
    """
    mkt = _require_positive(market_price, "market_price")
    s = _require_positive(spot, "spot")
    k = _require_positive(strike, "strike")
    t = _require_positive(tte, "tte")
    r = _require_finite(rate, "rate")
    q = _require_finite(carry_yield, "carry_yield")
    v_lo = _require_positive(vol_min, "vol_min")
    v_hi = _require_positive(vol_max, "vol_max")
    if v_lo >= v_hi:
        raise ValueError(f"vol_min ({v_lo}) must be strictly less than vol_max ({v_hi})")
    opt = _normalize_option_type(option_type)

    df = math.exp(-r * t)
    forward = s * math.exp((r - q) * t)
    pv_fwd = forward * df
    pv_k = k * df

    if opt == "call":
        lower_bound = max(pv_fwd - pv_k, 0.0)
        upper_bound = pv_fwd
    else:
        lower_bound = max(pv_k - pv_fwd, 0.0)
        upper_bound = pv_k

    eps_bound = 1.0e-12 * max(1.0, upper_bound)
    if mkt <= lower_bound + eps_bound:
        raise ValueError(
            f"Option market_price {mkt} violates lower static no-arbitrage bound {lower_bound}"
        )
    if mkt >= upper_bound - eps_bound:
        raise ValueError(
            f"Option market_price {mkt} violates upper static no-arbitrage bound {upper_bound}"
        )

    f_lo = bsm_price_and_greeks(s, k, t, v_lo, opt, r, q).price - mkt
    f_hi = bsm_price_and_greeks(s, k, t, v_hi, opt, r, q).price - mkt
    if f_lo > 0.0 or f_hi < 0.0:
        raise ValueError(
            f"Option market_price {mkt} is outside implied-vol bracket [{v_lo}, {v_hi}]"
        )

    # Initial Manaster-Koehler / Brenner-Subrahmanyam guess clamped strictly in (v_lo, v_hi)
    log_m = abs(math.log(forward / k))
    if log_m > 1.0e-3:
        x = math.sqrt(2.0 * log_m / t)
    else:
        x = math.sqrt(2.0 * math.pi / t) * (mkt / max(pv_fwd, 1.0e-12))
    x = min(max(x, max(v_lo * 2.0, 0.05)), min(v_hi * 0.5, 4.0))

    lo = v_lo
    hi = v_hi
    prev_step = hi - lo
    price_tol = tol * max(1.0e-12, mkt)

    for _ in range(max_iter):
        res = bsm_price_and_greeks(s, k, t, x, opt, r, q)
        fx = res.price - mkt
        if fx < 0.0:
            lo = x
        else:
            hi = x

        if abs(fx) <= price_tol or (hi - lo) <= tol * max(1.0, x):
            return x

        vega = res.vega
        used_newton = False
        if vega > 1.0e-14 * max(1.0, pv_fwd):
            step = fx / vega
            cand = x - step
            margin = 1.0e-14 * (hi - lo)
            if lo + margin < cand < hi - margin and abs(step) < 0.9 * prev_step:
                prev_step = abs(step)
                x = cand
                used_newton = True

        if not used_newton:
            # Safeguarded Brent fallback guarantees convergence even when vega ~ 0
            return _brent_root(
                lambda sig: bsm_price_and_greeks(s, k, t, sig, opt, r, q).price - mkt,
                lo,
                hi,
                tol=tol,
                max_iter=max_iter,
            )

    return 0.5 * (lo + hi)


# ---------------------------------------------------------------------------
# 3. Gatheral Raw SVI Surface Parameterization & Static No-Arbitrage
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SVISlice:
    """Gatheral (2004) Raw SVI total-variance slice at a single expiry ``tte``."""

    tte: float
    forward: float
    a: float
    b: float
    rho: float
    m: float
    sigma: float
    fit_rmse_iv: float = 0.0
    butterfly_arb_free: bool = True
    as_of_ms: Optional[int] = None

    def __post_init__(self) -> None:
        _require_positive(self.tte, "tte")
        _require_positive(self.forward, "forward")
        _require_finite(self.a, "a")
        b_val = _require_non_negative(self.b, "b")
        rho_val = _require_finite(self.rho, "rho")
        if abs(rho_val) >= 1.0:
            raise ValueError(f"SVI rho must satisfy |rho| < 1, got {rho_val!r}")
        _require_finite(self.m, "m")
        _require_positive(self.sigma, "sigma")
        _require_non_negative(self.fit_rmse_iv, "fit_rmse_iv")
        _ = b_val

    def total_variance(self, k: float) -> float:
        """Total implied variance w(k) = a + b * (rho*(k - m) + sqrt((k - m)^2 + sigma^2))."""
        kf = _require_finite(k, "k")
        dk = kf - self.m
        return self.a + self.b * (self.rho * dk + math.sqrt(dk * dk + self.sigma * self.sigma))

    def dw_dk(self, k: float) -> float:
        """Exact first derivative w'(k)."""
        kf = _require_finite(k, "k")
        dk = kf - self.m
        r = math.sqrt(dk * dk + self.sigma * self.sigma)
        return self.b * (self.rho + dk / r)

    def d2w_dk2(self, k: float) -> float:
        """Exact second derivative w''(k)."""
        kf = _require_finite(k, "k")
        dk = kf - self.m
        r = math.sqrt(dk * dk + self.sigma * self.sigma)
        return (self.b * self.sigma * self.sigma) / (r * r * r)

    def min_total_variance(self) -> float:
        """Analytical global minimum of w(k) over all real k."""
        return self.a + self.b * self.sigma * math.sqrt(max(0.0, 1.0 - self.rho * self.rho))

    def iv(self, k: float) -> float:
        """Implied volatility sqrt(w(k) / T) at log-moneyness k."""
        w = self.total_variance(k)
        if w <= 0.0:
            raise ValueError(f"Non-positive SVI total variance w({k})={w}")
        return math.sqrt(w / self.tte)

    def iv_at_strike(self, strike: float) -> float:
        """Implied volatility at absolute strike K."""
        k_strike = _require_positive(strike, "strike")
        return self.iv(math.log(k_strike / self.forward))

    def butterfly_density_g(self, k: float) -> float:
        """Gatheral-Jacquier (2014) butterfly density function g(k) >= 0."""
        w = self.total_variance(k)
        if w <= 1.0e-14:
            return _NEG_G_SENTINEL
        wp = self.dw_dk(k)
        wpp = self.d2w_dk2(k)
        term1 = 1.0 - (k * wp) / (2.0 * w)
        term2 = 0.25 * (wp * wp) * (1.0 / w + 0.25)
        return term1 * term1 - term2 + 0.5 * wpp

    def strike_for_delta(
        self, target_abs_delta: float, option_type: str
    ) -> Tuple[float, float, float]:
        """Solve exact forward-delta strike ``(strike, log_moneyness, iv)`` on the SVI smile."""
        delta_mag = _require_finite(target_abs_delta, "target_abs_delta")
        if delta_mag <= 0.0 or delta_mag >= 1.0:
            raise ValueError(f"target_abs_delta must lie in (0, 1), got {delta_mag!r}")
        opt = _normalize_option_type(option_type)

        # Forward Black-76 delta: Call delta = N(d1), Put |delta| = N(-d1)
        z_target = _norm_inv_cdf(delta_mag) if opt == "call" else _norm_inv_cdf(1.0 - delta_mag)

        def residual(k: float) -> float:
            w = self.total_variance(k)
            if w <= 1.0e-12:
                raise ValueError(f"Non-positive total variance at k={k} during delta solve")
            sw = math.sqrt(w)
            d1 = -k / sw + 0.5 * sw
            return d1 - z_target

        lo = -0.5
        hi = 0.5
        for _ in range(12):
            f_lo = residual(lo)
            f_hi = residual(hi)
            if f_lo * f_hi <= 0.0:
                break
            lo *= 1.8
            hi *= 1.8
        else:
            raise ValueError(
                f"Could not bracket target delta {delta_mag} ({opt}) on SVI slice"
            )

        k_star = _brent_root(residual, lo, hi, tol=1.0e-11, max_iter=100)
        strike = self.forward * math.exp(k_star)
        iv_star = self.iv(k_star)
        return strike, k_star, iv_star

    def surface_metrics(self) -> Dict[str, float]:
        """Extract ATM IV, 25d/15d strikes & IVs, RR25, BF25, skew slope, curvature."""
        w0 = self.total_variance(0.0)
        if w0 <= 0.0:
            raise ValueError(f"Non-positive ATM total variance w(0)={w0}")
        atm_iv = math.sqrt(w0 / self.tte)
        wp0 = self.dw_dk(0.0)
        wpp0 = self.d2w_dk2(0.0)
        atm_skew_slope = wp0 / (2.0 * self.tte * atm_iv)
        atm_curvature = (2.0 * w0 * wpp0 - wp0 * wp0) / (
            4.0 * math.sqrt(self.tte) * (w0 ** 1.5)
        )

        strike_25c, k_25c, iv_25c = self.strike_for_delta(0.25, "call")
        strike_25p, k_25p, iv_25p = self.strike_for_delta(0.25, "put")
        strike_15p, k_15p, iv_15p = self.strike_for_delta(0.15, "put")

        rr25 = iv_25c - iv_25p
        bf25 = 0.5 * (iv_25c + iv_25p) - atm_iv
        return {
            "atm_iv": atm_iv,
            "iv_25c": iv_25c,
            "iv_25p": iv_25p,
            "iv_15p": iv_15p,
            "rr25": rr25,
            "bf25": bf25,
            "strike_25c": strike_25c,
            "strike_25p": strike_25p,
            "strike_15p": strike_15p,
            "k_25c": k_25c,
            "k_25p": k_25p,
            "k_15p": k_15p,
            "atm_skew_slope": atm_skew_slope,
            "atm_curvature": atm_curvature,
        }

    def to_dict(self) -> Dict[str, Any]:
        return _sanitize_json(asdict(self))


@dataclass(frozen=True)
class StaticArbitrageReport:
    """Comprehensive butterfly and calendar-spread static no-arbitrage audit."""

    is_arbitrage_free: bool
    butterfly_ok: bool
    calendar_ok: bool
    min_g_value: float
    min_g_k: float
    min_calendar_dw: float
    min_calendar_k: float
    max_lee_wing_slope: float
    violations: Tuple[str, ...]

    def to_dict(self) -> Dict[str, Any]:
        return _sanitize_json(asdict(self))


def check_static_arbitrage(
    slices: Sequence[SVISlice],
    k_min: float = -1.5,
    k_max: float = 1.5,
    grid_points: int = 201,
    tol: float = 1.0e-8,
) -> StaticArbitrageReport:
    """Verify Gatheral-Jacquier butterfly (``g(k) >= 0``), Roger Lee wing bound,
    and calendar-spread total-variance monotonicity (``dw/dT >= 0``).
    """
    if not slices:
        raise ValueError("slices must contain at least one SVISlice")
    k_lo = _require_finite(k_min, "k_min")
    k_hi = _require_finite(k_max, "k_max")
    if k_lo >= k_hi:
        raise ValueError(f"k_min ({k_lo}) must be strictly less than k_max ({k_hi})")
    if grid_points < 11:
        raise ValueError(f"grid_points must be >= 11, got {grid_points}")
    tol_val = _require_non_negative(tol, "tol")

    ordered = sorted(slices, key=lambda sl: sl.tte)
    for idx in range(1, len(ordered)):
        if ordered[idx].tte <= ordered[idx - 1].tte:
            raise ValueError(
                f"Duplicate expiry tte={ordered[idx].tte} in static arbitrage check"
            )

    step = (k_hi - k_lo) / float(grid_points - 1)
    k_grid = [k_lo + i * step for i in range(grid_points)]

    violations: List[str] = []
    butterfly_ok = True
    calendar_ok = True
    min_g = float("inf")
    min_g_k = 0.0
    max_lee = 0.0

    for idx, sl in enumerate(ordered):
        lee_slope = sl.b * (1.0 + abs(sl.rho))
        if lee_slope > max_lee:
            max_lee = lee_slope
        if lee_slope > 2.0 + tol_val:
            butterfly_ok = False
            violations.append(
                f"slice[{idx}] (tte={sl.tte:.6f}): Roger Lee wing slope b*(1+|rho|)={lee_slope:.6f} > 2.0"
            )

        w_min = sl.min_total_variance()
        if w_min <= 0.0:
            butterfly_ok = False
            violations.append(
                f"slice[{idx}] (tte={sl.tte:.6f}): negative/zero global min total variance w_min={w_min:.8f}"
            )

        slice_min_g = float("inf")
        slice_min_k = 0.0
        for k in k_grid:
            g_val = sl.butterfly_density_g(k)
            if g_val < slice_min_g:
                slice_min_g = g_val
                slice_min_k = k
        if slice_min_g < min_g:
            min_g = slice_min_g
            min_g_k = slice_min_k
        if slice_min_g < -tol_val:
            butterfly_ok = False
            violations.append(
                f"slice[{idx}] (tte={sl.tte:.6f}): butterfly violation min g(k)={slice_min_g:.8f} at k={slice_min_k:.4f}"
            )

    min_cal_dw = 0.0
    min_cal_k = 0.0
    if len(ordered) >= 2:
        min_cal_dw = float("inf")
        for idx in range(len(ordered) - 1):
            s1 = ordered[idx]
            s2 = ordered[idx + 1]
            pair_min_dw = float("inf")
            pair_min_k = 0.0
            for k in k_grid:
                dw = s2.total_variance(k) - s1.total_variance(k)
                if dw < pair_min_dw:
                    pair_min_dw = dw
                    pair_min_k = k
            if pair_min_dw < min_cal_dw:
                min_cal_dw = pair_min_dw
                min_cal_k = pair_min_k
            if pair_min_dw < -tol_val:
                calendar_ok = False
                violations.append(
                    f"calendar({s1.tte:.6f}->{s2.tte:.6f}): total variance inversion min dw={pair_min_dw:.8f} at k={pair_min_k:.4f}"
                )

            right_diff = s2.b * (1.0 + s2.rho) - s1.b * (1.0 + s1.rho)
            left_diff = s2.b * (1.0 - s2.rho) - s1.b * (1.0 - s1.rho)
            if right_diff < -tol_val:
                calendar_ok = False
                violations.append(
                    f"calendar({s1.tte:.6f}->{s2.tte:.6f}): right asymptotic wing crossing ({right_diff:.6f})"
                )
            if left_diff < -tol_val:
                calendar_ok = False
                violations.append(
                    f"calendar({s1.tte:.6f}->{s2.tte:.6f}): left asymptotic wing crossing ({left_diff:.6f})"
                )

    if not math.isfinite(min_g):
        min_g = 0.0
    if not math.isfinite(min_cal_dw):
        min_cal_dw = 0.0

    return StaticArbitrageReport(
        is_arbitrage_free=butterfly_ok and calendar_ok,
        butterfly_ok=butterfly_ok,
        calendar_ok=calendar_ok,
        min_g_value=min_g,
        min_g_k=min_g_k,
        min_calendar_dw=min_cal_dw,
        min_calendar_k=min_cal_k,
        max_lee_wing_slope=max_lee,
        violations=tuple(violations),
    )


def _project_svi_params(
    a: float,
    b: float,
    rho: float,
    m: float,
    sigma: float,
    min_w_floor: float,
    k_lo: float,
    k_hi: float,
) -> Tuple[float, float, float, float, float]:
    """Project Raw SVI tuple onto the strictly valid, Roger-Lee-bounded parameter cone."""
    rho_p = max(-0.995, min(0.995, rho))
    max_b = 1.995 / (1.0 + abs(rho_p))
    b_p = max(1.0e-7, min(max_b, b))
    sigma_p = max(1.0e-3, min(5.0, sigma))
    m_bound = max(abs(k_lo), abs(k_hi), 1.5) + 1.0
    m_p = max(-m_bound, min(m_bound, m))
    w_min = a + b_p * sigma_p * math.sqrt(max(0.0, 1.0 - rho_p * rho_p))
    a_p = a
    if w_min < min_w_floor:
        a_p += min_w_floor - w_min
    return a_p, b_p, rho_p, m_p, sigma_p


def _svi_iv_residuals_and_jac(
    params: Tuple[float, float, float, float, float],
    ks: Sequence[float],
    ivs: Sequence[float],
    sqrt_weights: Sequence[float],
    tte: float,
    penalty_ks: Sequence[float] = (),
    penalty_weight: float = 0.0,
) -> Tuple[List[float], List[List[float]]]:
    """Compute weighted IV residuals (plus optional butterfly hinge penalties) & Jacobian."""
    a, b, rho, m, sigma = params
    residuals: List[float] = []
    jac: List[List[float]] = []

    for k, iv_mkt, sw in zip(ks, ivs, sqrt_weights):
        dk = k - m
        r = math.sqrt(dk * dk + sigma * sigma)
        w = max(a + b * (rho * dk + r), 1.0e-12)
        iv_hat = math.sqrt(w / tte)
        residuals.append(sw * (iv_hat - iv_mkt))

        scale = sw / (2.0 * tte * max(iv_hat, 1.0e-8))
        dw_da = 1.0
        dw_db = rho * dk + r
        dw_drho = b * dk
        dw_dm = -b * (rho + dk / r)
        dw_dsigma = (b * sigma) / r
        jac.append(
            [
                scale * dw_da,
                scale * dw_db,
                scale * dw_drho,
                scale * dw_dm,
                scale * dw_dsigma,
            ]
        )

    if penalty_weight > 0.0 and penalty_ks:
        sqrt_mu = math.sqrt(penalty_weight)
        g_target = 5.0e-4
        eps_fd = (1.0e-6, 1.0e-6, 1.0e-6, 1.0e-6, 1.0e-6)
        base_slice = SVISlice(tte=tte, forward=1.0, a=a, b=b, rho=rho, m=m, sigma=sigma)

        for pk in penalty_ks:
            g0 = base_slice.butterfly_density_g(pk)
            hinge = max(0.0, g_target - g0)
            if hinge <= 0.0:
                continue
            residuals.append(sqrt_mu * hinge)
            row = [0.0, 0.0, 0.0, 0.0, 0.0]
            for j in range(5):
                step = eps_fd[j]
                p_plus = list(params)
                p_plus[j] += step
                if j == 1:
                    p_plus[j] = max(1.0e-7, p_plus[j])
                elif j == 2:
                    p_plus[j] = max(-0.999, min(0.999, p_plus[j]))
                elif j == 4:
                    p_plus[j] = max(1.0e-4, p_plus[j])
                s_plus = SVISlice(
                    tte=tte,
                    forward=1.0,
                    a=p_plus[0],
                    b=p_plus[1],
                    rho=p_plus[2],
                    m=p_plus[3],
                    sigma=p_plus[4],
                )
                gp = s_plus.butterfly_density_g(pk)
                dg = (gp - g0) / max(p_plus[j] - params[j], 1.0e-12)
                row[j] = -sqrt_mu * dg
            jac.append(row)

    return residuals, jac


def _run_lm_svi(
    seed: Tuple[float, float, float, float, float],
    ks: Sequence[float],
    ivs: Sequence[float],
    sqrt_weights: Sequence[float],
    tte: float,
    min_w_floor: float,
    k_lo: float,
    k_hi: float,
    max_iter: int = 55,
    penalty_ks: Sequence[float] = (),
    penalty_weight: float = 0.0,
) -> Tuple[Tuple[float, float, float, float, float], float]:
    """Projected damped Levenberg-Marquardt optimizer for Raw SVI (pure stdlib)."""
    params = _project_svi_params(*seed, min_w_floor=min_w_floor, k_lo=k_lo, k_hi=k_hi)
    res, jac = _svi_iv_residuals_and_jac(
        params, ks, ivs, sqrt_weights, tte, penalty_ks=penalty_ks, penalty_weight=penalty_weight
    )
    cost = 0.5 * sum(r * r for r in res)
    lam = 1.0e-2

    for _ in range(max_iter):
        # Build 5 x 5 normal equations J^T J and -J^T r
        jtj = [[0.0] * 5 for _ in range(5)]
        jtr = [0.0] * 5
        for row, r_val in zip(jac, res):
            for i in range(5):
                ri = row[i]
                jtr[i] -= ri * r_val
                for j in range(i, 5):
                    jtj[i][j] += ri * row[j]
        for i in range(5):
            for j in range(i):
                jtj[i][j] = jtj[j][i]

        # Damped LM solve
        lhs = [list(r) for r in jtj]
        for i in range(5):
            lhs[i][i] += lam * max(jtj[i][i], 1.0e-6) + 1.0e-10

        delta = _solve_linear_system(lhs, jtr)
        if delta is None:
            lam *= 10.0
            if lam > 1.0e10:
                break
            continue

        cand = _project_svi_params(
            params[0] + delta[0],
            params[1] + delta[1],
            params[2] + delta[2],
            params[3] + delta[3],
            params[4] + delta[4],
            min_w_floor=min_w_floor,
            k_lo=k_lo,
            k_hi=k_hi,
        )
        cand_res, cand_jac = _svi_iv_residuals_and_jac(
            cand, ks, ivs, sqrt_weights, tte, penalty_ks=penalty_ks, penalty_weight=penalty_weight
        )
        cand_cost = 0.5 * sum(r * r for r in cand_res)

        if cand_cost < cost:
            improvement = cost - cand_cost
            params = cand
            res = cand_res
            jac = cand_jac
            cost = cand_cost
            lam = max(1.0e-7, lam * 0.3)
            if improvement < 1.0e-14 and max(abs(d) for d in delta) < 1.0e-9:
                break
        else:
            lam *= 5.0
            if lam > 1.0e10:
                break

    return params, cost


def fit_svi_slice(
    strikes: Sequence[float],
    ivs: Sequence[float],
    forward: float,
    tte: float,
    weights: Optional[Sequence[float]] = None,
    enforce_no_arb: bool = True,
    as_of_ms: Optional[int] = None,
) -> SVISlice:
    """Calibrate a Gatheral Raw SVI slice to market strikes & IVs in pure stdlib.

    Stage 0: Deterministic Zeliade (2009) quasi-explicit 3x3 global grid seeding.
    Stage 1: Multi-start projected damped Levenberg-Marquardt with exact Jacobian.
    Stage 2: Conditional butterfly hinge-penalty projection when ``enforce_no_arb=True``.
    """
    fwd = _require_positive(forward, "forward")
    t = _require_positive(tte, "tte")

    if len(strikes) != len(ivs) or len(strikes) < 5:
        raise ValueError(
            f"fit_svi_slice requires equal-length strikes and ivs with >= 5 quotes, "
            f"got {len(strikes)} and {len(ivs)}"
        )

    ks: List[float] = []
    clean_ivs: List[float] = []
    for idx, (st, iv_val) in enumerate(zip(strikes, ivs)):
        st_f = _require_positive(st, f"strikes[{idx}]")
        iv_f = _require_positive(iv_val, f"ivs[{idx}]")
        ks.append(math.log(st_f / fwd))
        clean_ivs.append(iv_f)

    if len({round(k, 10) for k in ks}) < 5:
        raise ValueError("fit_svi_slice requires at least 5 distinct strikes")

    if weights is None:
        w_list = [1.0] * len(ks)
    else:
        if len(weights) != len(ks):
            raise ValueError("weights length must match strikes length")
        w_list = [_require_positive(w, f"weights[{i}]") for i, w in enumerate(weights)]

    w_sum = sum(w_list)
    norm_weights = [w / w_sum for w in w_list]
    sqrt_weights = [math.sqrt(w) for w in norm_weights]
    target_w = [iv_v * iv_v * t for iv_v in clean_ivs]

    k_lo = min(ks)
    k_hi = max(ks)
    min_w_floor = max(1.0e-8, 0.05 * min(target_w))

    # Stage 0: Zeliade (2009) quasi-explicit 3x3 seeding over deterministic (m, sigma) grid
    m_min = k_lo - 0.15
    m_max = k_hi + 0.15
    m_grid = [m_min + (m_max - m_min) * i / 12.0 for i in range(13)]
    if 0.0 not in m_grid:
        m_grid.append(0.0)
    sigma_grid = (0.04, 0.08, 0.14, 0.22, 0.35, 0.55, 0.85)

    def weighted_iv_rmse(p: Tuple[float, float, float, float, float]) -> float:
        a_v, b_v, rho_v, m_v, sig_v = p
        err_sq = 0.0
        for k, iv_m, wt in zip(ks, clean_ivs, norm_weights):
            dk = k - m_v
            w_hat = max(a_v + b_v * (rho_v * dk + math.sqrt(dk * dk + sig_v * sig_v)), 1.0e-12)
            diff = math.sqrt(w_hat / t) - iv_m
            err_sq += wt * diff * diff
        return math.sqrt(err_sq)

    scored_seeds: List[Tuple[float, Tuple[float, float, float, float, float]]] = []
    for m_cand in m_grid:
        for sig_cand in sigma_grid:
            # Solve weighted normal equations for w = a + c*R + d*dk
            xtx = [[0.0, 0.0, 0.0], [0.0, 0.0, 0.0], [0.0, 0.0, 0.0]]
            xty = [0.0, 0.0, 0.0]
            for k, wt, w_obs in zip(ks, norm_weights, target_w):
                dk = k - m_cand
                r = math.sqrt(dk * dk + sig_cand * sig_cand)
                phi = (1.0, r, dk)
                for i in range(3):
                    xty[i] += wt * phi[i] * w_obs
                    for j in range(3):
                        xtx[i][j] += wt * phi[i] * phi[j]
            for i in range(3):
                xtx[i][i] += 1.0e-11
            theta = _solve_linear_system(xtx, xty)
            if theta is None:
                continue
            a0, c0, d0 = theta
            b0 = max(c0, 1.0e-6)
            rho0 = max(-0.95, min(0.95, d0 / b0))
            b0 = min(b0, 1.98 / (1.0 + abs(rho0)))
            # Re-center a0 to match weighted mean total variance
            mean_rem = sum(
                wt * (w_obs - b0 * (rho0 * (k - m_cand) + math.sqrt((k - m_cand) ** 2 + sig_cand ** 2)))
                for k, wt, w_obs in zip(ks, norm_weights, target_w)
            )
            p0 = _project_svi_params(
                mean_rem, b0, rho0, m_cand, sig_cand, min_w_floor=min_w_floor, k_lo=k_lo, k_hi=k_hi
            )
            scored_seeds.append((weighted_iv_rmse(p0), p0))

    # Flat-smile fallback seed
    mean_w = sum(wt * w_obs for wt, w_obs in zip(norm_weights, target_w))
    flat_seed = _project_svi_params(
        mean_w, 1.0e-4, 0.0, 0.0, 0.20, min_w_floor=min_w_floor, k_lo=k_lo, k_hi=k_hi
    )
    scored_seeds.append((weighted_iv_rmse(flat_seed), flat_seed))
    scored_seeds.sort(key=lambda item: item[0])

    # Select top 4 distinct seeds
    top_seeds: List[Tuple[float, float, float, float, float]] = []
    for _, cand in scored_seeds:
        if all(
            abs(cand[3] - prev[3]) > 0.03 or abs(cand[4] - prev[4]) > 0.03
            for prev in top_seeds
        ):
            top_seeds.append(cand)
        if len(top_seeds) >= 4:
            break

    # Stage 1: Multi-start damped Levenberg-Marquardt
    best_params = top_seeds[0]
    best_rmse = weighted_iv_rmse(best_params)
    for seed in top_seeds:
        opt_p, _ = _run_lm_svi(
            seed, ks, clean_ivs, sqrt_weights, t, min_w_floor=min_w_floor, k_lo=k_lo, k_hi=k_hi
        )
        rmse = weighted_iv_rmse(opt_p)
        if rmse < best_rmse:
            best_rmse = rmse
            best_params = opt_p

    check_lo = min(-1.5, k_lo - 0.5)
    check_hi = max(1.5, k_hi + 0.5)
    candidate_slice = SVISlice(
        tte=t,
        forward=fwd,
        a=best_params[0],
        b=best_params[1],
        rho=best_params[2],
        m=best_params[3],
        sigma=best_params[4],
        fit_rmse_iv=best_rmse,
        butterfly_arb_free=True,
        as_of_ms=as_of_ms,
    )
    arb = check_static_arbitrage([candidate_slice], k_min=check_lo, k_max=check_hi)

    # Stage 2: Conditional butterfly arbitrage projection
    if enforce_no_arb and not arb.butterfly_ok:
        pen_grid = [check_lo + (check_hi - check_lo) * i / 60.0 for i in range(61)]
        cur_p = best_params
        for mu in (5.0, 50.0, 500.0, 5000.0):
            cur_p, _ = _run_lm_svi(
                cur_p,
                ks,
                clean_ivs,
                sqrt_weights,
                t,
                min_w_floor=min_w_floor,
                k_lo=k_lo,
                k_hi=k_hi,
                max_iter=40,
                penalty_ks=pen_grid,
                penalty_weight=mu,
            )
            test_sl = SVISlice(
                tte=t,
                forward=fwd,
                a=cur_p[0],
                b=cur_p[1],
                rho=cur_p[2],
                m=cur_p[3],
                sigma=cur_p[4],
                fit_rmse_iv=weighted_iv_rmse(cur_p),
                butterfly_arb_free=True,
                as_of_ms=as_of_ms,
            )
            test_arb = check_static_arbitrage([test_sl], k_min=check_lo, k_max=check_hi)
            if test_arb.butterfly_ok:
                best_params = cur_p
                best_rmse = weighted_iv_rmse(cur_p)
                arb = test_arb
                break

        # Guaranteed monotone attenuation fallback if severe raw input quotes persist
        if not arb.butterfly_ok:
            a_v, b_v, rho_v, m_v, sig_v = cur_p
            w0_target = max(mean_w, min_w_floor)
            for scale in (0.85, 0.70, 0.55, 0.40, 0.25, 0.10, 0.01):
                b_try = max(1.0e-7, b_v * scale)
                a_try = w0_target - b_try * (
                    rho_v * (-m_v) + math.sqrt(m_v * m_v + sig_v * sig_v)
                )
                p_try = _project_svi_params(
                    a_try, b_try, rho_v, m_v, sig_v, min_w_floor=min_w_floor, k_lo=k_lo, k_hi=k_hi
                )
                test_sl = SVISlice(
                    tte=t,
                    forward=fwd,
                    a=p_try[0],
                    b=p_try[1],
                    rho=p_try[2],
                    m=p_try[3],
                    sigma=p_try[4],
                    fit_rmse_iv=weighted_iv_rmse(p_try),
                    butterfly_arb_free=True,
                    as_of_ms=as_of_ms,
                )
                test_arb = check_static_arbitrage([test_sl], k_min=check_lo, k_max=check_hi)
                if test_arb.butterfly_ok:
                    best_params = p_try
                    best_rmse = weighted_iv_rmse(p_try)
                    arb = test_arb
                    break

    return SVISlice(
        tte=t,
        forward=fwd,
        a=best_params[0],
        b=best_params[1],
        rho=best_params[2],
        m=best_params[3],
        sigma=best_params[4],
        fit_rmse_iv=best_rmse,
        butterfly_arb_free=arb.butterfly_ok,
        as_of_ms=as_of_ms,
    )


# ---------------------------------------------------------------------------
# 4. 25-Delta Risk-Reversal & Butterfly Skew Arbitrage Signal (Pure Causal)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SkewObservation:
    """Single closed-bar volatility surface snapshot for causal skew evaluation."""

    event_ms: int
    recv_ms: int
    spot: float
    forward: float
    tte_years: float
    atm_iv: float
    iv_25c: float
    iv_25p: float
    realized_vol: float
    strike_25c: Optional[float] = None
    strike_25p: Optional[float] = None
    far_atm_iv: Optional[float] = None
    bid_25c: Optional[float] = None
    ask_25c: Optional[float] = None
    bid_25p: Optional[float] = None
    ask_25p: Optional[float] = None
    bid_atm_c: Optional[float] = None
    ask_atm_c: Optional[float] = None
    bid_atm_p: Optional[float] = None
    ask_atm_p: Optional[float] = None
    butterfly_arb_free: bool = True
    rate: float = 0.0
    carry_yield: float = 0.0

    @property
    def rr25(self) -> float:
        return self.iv_25c - self.iv_25p

    @property
    def bf25(self) -> float:
        return 0.5 * (self.iv_25c + self.iv_25p) - self.atm_iv

    @property
    def vrp(self) -> float:
        return self.atm_iv - self.realized_vol

    def to_dict(self) -> Dict[str, Any]:
        return _sanitize_json(asdict(self))


@dataclass(frozen=True)
class SkewArbConfig:
    """Configuration for 25-delta Risk-Reversal & Butterfly skew arbitrage."""

    min_history: int = 10
    lookback: int = 30
    rr_z_entry: float = 1.50
    bf_z_entry: float = 1.50
    min_vrp_for_short_bf: float = 0.03
    backwardation_halt_vol: float = 0.05
    expected_reversion_frac: float = 0.40
    holding_days: float = 5.0
    rehedges_per_day: float = 4.0
    max_quote_age_ms: int = DEFAULT_MAX_QUOTE_AGE_MS
    min_net_edge_usd: float = 1.0
    notional_coins: float = 1.0
    z_sd_floor: float = 0.005

    def to_dict(self) -> Dict[str, Any]:
        return _sanitize_json(asdict(self))


@dataclass(frozen=True)
class SkewArbSignal:
    """Pure causal 25-delta skew/butterfly arbitrage decision with full friction accounting."""

    action: str  # "HOLD", "SHORT_RR25", "LONG_RR25", "SHORT_BF25", "LONG_BF25"
    is_valid: bool
    reject_reason: Optional[str]
    signal_strength: float  # [-1.0, 1.0]
    event_ms: int
    rr25: float
    bf25: float
    vrp: float
    rr25_z: float
    bf25_z: float
    vrp_z: float
    net_delta_coins: float
    perp_hedge_coins: float
    net_vega_usd: float
    gross_expected_edge_usd: float
    option_spread_cost_usd: float
    option_fee_usd: float
    perp_hedge_cost_usd: float
    total_friction_usd: float
    net_expected_edge_usd: float
    execution_mode: str = EXECUTION_MODE
    live_order_capable: bool = LIVE_ORDER_CAPABLE

    def to_dict(self) -> Dict[str, Any]:
        return _sanitize_json(asdict(self))


def _hold_skew_signal(
    event_ms: int,
    is_valid: bool,
    reject_reason: Optional[str],
    rr25: float = 0.0,
    bf25: float = 0.0,
    vrp: float = 0.0,
    rr25_z: float = 0.0,
    bf25_z: float = 0.0,
    vrp_z: float = 0.0,
    gross_edge: float = 0.0,
    spread_cost: float = 0.0,
    opt_fee: float = 0.0,
    perp_cost: float = 0.0,
) -> SkewArbSignal:
    total_fric = spread_cost + opt_fee + perp_cost
    return SkewArbSignal(
        action="HOLD",
        is_valid=is_valid,
        reject_reason=reject_reason,
        signal_strength=0.0,
        event_ms=int(event_ms),
        rr25=rr25,
        bf25=bf25,
        vrp=vrp,
        rr25_z=rr25_z,
        bf25_z=bf25_z,
        vrp_z=vrp_z,
        net_delta_coins=0.0,
        perp_hedge_coins=0.0,
        net_vega_usd=0.0,
        gross_expected_edge_usd=gross_edge,
        option_spread_cost_usd=spread_cost,
        option_fee_usd=opt_fee,
        perp_hedge_cost_usd=perp_cost,
        total_friction_usd=total_fric,
        net_expected_edge_usd=gross_edge - total_fric,
    )


def _validate_observation(obs: SkewObservation, max_quote_age_ms: int) -> Optional[str]:
    """Fail-closed validation of quote freshness, finiteness, and static arbitrage."""
    if not isinstance(obs.event_ms, int) or not isinstance(obs.recv_ms, int):
        return "INVALID_TIMESTAMPS"
    if obs.recv_ms < obs.event_ms:
        return "CLOCK_INVERSION"
    if obs.recv_ms - obs.event_ms > max_quote_age_ms:
        return "STALE_QUOTE"
    if not obs.butterfly_arb_free:
        return "STATIC_ARB_VIOLATION"

    pos_fields = (
        ("spot", obs.spot),
        ("forward", obs.forward),
        ("tte_years", obs.tte_years),
        ("atm_iv", obs.atm_iv),
        ("iv_25c", obs.iv_25c),
        ("iv_25p", obs.iv_25p),
        ("realized_vol", obs.realized_vol),
    )
    for name, val in pos_fields:
        if not _is_finite_real(val) or float(val) <= 0.0:
            return f"INVALID_{name.upper()}"

    for opt_name, opt_val in (
        ("strike_25c", obs.strike_25c),
        ("strike_25p", obs.strike_25p),
        ("far_atm_iv", obs.far_atm_iv),
    ):
        if opt_val is not None and (not _is_finite_real(opt_val) or float(opt_val) <= 0.0):
            return f"INVALID_{opt_name.upper()}"

    if not _is_finite_real(obs.rate) or not _is_finite_real(obs.carry_yield):
        return "INVALID_RATES"

    quote_pairs = (
        ("25c", obs.bid_25c, obs.ask_25c),
        ("25p", obs.bid_25p, obs.ask_25p),
        ("atm_c", obs.bid_atm_c, obs.ask_atm_c),
        ("atm_p", obs.bid_atm_p, obs.ask_atm_p),
    )
    for tag, bid, ask in quote_pairs:
        if (bid is None) ^ (ask is None):
            return f"INCOMPLETE_QUOTE_{tag.upper()}"
        if bid is not None and ask is not None:
            if not _is_finite_real(bid) or not _is_finite_real(ask):
                return f"NONFINITE_QUOTE_{tag.upper()}"
            if float(bid) <= 0.0 or float(ask) <= 0.0 or float(ask) < float(bid):
                return f"CROSSED_OR_INVALID_QUOTE_{tag.upper()}"

    return None


def _approx_delta_strike(forward: float, tte: float, iv: float, abs_delta: float, opt: str) -> float:
    """Forward Black-76 strike matching target delta at constant smile IV."""
    sw = iv * math.sqrt(tte)
    z = _norm_inv_cdf(abs_delta) if opt == "call" else _norm_inv_cdf(1.0 - abs_delta)
    k = 0.5 * sw * sw - z * sw
    return forward * math.exp(k)


def evaluate_skew_arb_signal(
    current: SkewObservation,
    history: Sequence[SkewObservation],
    config: Optional[SkewArbConfig] = None,
    fee_schedule: Optional[OptionFeeSchedule] = None,
) -> SkewArbSignal:
    """Pure causal 25-delta Risk-Reversal & Butterfly skew arbitrage signal.

    - Strictly lagged: rejects any history item with ``event_ms >= current.event_ms``.
    - Fails closed on stale quotes, NaN/Inf, crossed books, or static arbitrage.
    - Never fills at mid: charges bid/ask spread crossing, option taker fees, and
      initial + dynamic gamma perpetual delta-hedge slippage & fees.
    """
    cfg = config or SkewArbConfig()
    fees = fee_schedule or DERIBIT_FEE_SCHEDULE

    raw_event_ms = current.event_ms if isinstance(current.event_ms, int) else 0
    err = _validate_observation(current, cfg.max_quote_age_ms)
    if err is not None:
        return _hold_skew_signal(raw_event_ms, is_valid=False, reject_reason=err)

    # Strict causality guard: every history bar must precede current bar
    valid_hist: List[SkewObservation] = []
    for h in history:
        if not isinstance(h.event_ms, int):
            return _hold_skew_signal(current.event_ms, is_valid=False, reject_reason="INVALID_HISTORY_TS")
        if h.event_ms >= current.event_ms:
            raise ValueError(
                f"Causal violation: history observation event_ms={h.event_ms} >= current event_ms={current.event_ms}"
            )
        if _validate_observation(h, cfg.max_quote_age_ms) is None:
            valid_hist.append(h)

    window = valid_hist[-cfg.lookback :]
    rr_now = current.rr25
    bf_now = current.bf25
    vrp_now = current.vrp

    if len(window) < cfg.min_history:
        return _hold_skew_signal(
            current.event_ms,
            is_valid=True,
            reject_reason="INSUFFICIENT_HISTORY",
            rr25=rr_now,
            bf25=bf_now,
            vrp=vrp_now,
        )

    rr_hist = [h.rr25 for h in window]
    bf_hist = [h.bf25 for h in window]
    vrp_hist = [h.vrp for h in window]

    rr_mu = statistics.mean(rr_hist)
    bf_mu = statistics.mean(bf_hist)
    vrp_mu = statistics.mean(vrp_hist)

    rr_sd = max(statistics.pstdev(rr_hist), cfg.z_sd_floor)
    bf_sd = max(statistics.pstdev(bf_hist), cfg.z_sd_floor)
    vrp_sd = max(statistics.pstdev(vrp_hist), cfg.z_sd_floor)

    rr_z = (rr_now - rr_mu) / rr_sd
    bf_z = (bf_now - bf_mu) / bf_sd
    vrp_z = (vrp_now - vrp_mu) / vrp_sd

    in_backwardation = (
        current.far_atm_iv is not None
        and (current.far_atm_iv - current.atm_iv) < -cfg.backwardation_halt_vol
    )

    # Determine candidate structure prioritized by larger dislocation magnitude
    candidate_action = "HOLD"
    reject_reason: Optional[str] = None
    rr_excess = abs(rr_z) - cfg.rr_z_entry
    bf_excess = abs(bf_z) - cfg.bf_z_entry

    if rr_excess >= 0.0 and rr_excess >= bf_excess:
        if rr_z >= cfg.rr_z_entry:
            candidate_action = "SHORT_RR25"
        elif rr_z <= -cfg.rr_z_entry:
            if in_backwardation:
                reject_reason = "CRISIS_BACKWARDATION_GUARD"
            else:
                candidate_action = "LONG_RR25"
    elif bf_excess >= 0.0:
        if bf_z >= cfg.bf_z_entry:
            if in_backwardation:
                reject_reason = "CRISIS_BACKWARDATION_GUARD"
            elif vrp_now < cfg.min_vrp_for_short_bf:
                reject_reason = "VRP_TOO_LOW_FOR_SHORT_BF"
            else:
                candidate_action = "SHORT_BF25"
        elif bf_z <= -cfg.bf_z_entry:
            candidate_action = "LONG_BF25"

    if candidate_action == "HOLD":
        return _hold_skew_signal(
            current.event_ms,
            is_valid=True,
            reject_reason=reject_reason,
            rr25=rr_now,
            bf25=bf_now,
            vrp=vrp_now,
            rr25_z=rr_z,
            bf25_z=bf_z,
            vrp_z=vrp_z,
        )

    # Price option legs and compute realistic bid/ask crossing + fees + perp hedge costs
    k_25c = (
        current.strike_25c
        if current.strike_25c is not None
        else _approx_delta_strike(current.forward, current.tte_years, current.iv_25c, 0.25, "call")
    )
    k_25p = (
        current.strike_25p
        if current.strike_25p is not None
        else _approx_delta_strike(current.forward, current.tte_years, current.iv_25p, 0.25, "put")
    )
    k_atm = current.forward

    g_25c = bsm_price_and_greeks(
        current.spot, k_25c, current.tte_years, current.iv_25c, "call", current.rate, current.carry_yield
    )
    g_25p = bsm_price_and_greeks(
        current.spot, k_25p, current.tte_years, current.iv_25p, "put", current.rate, current.carry_yield
    )
    g_atm_c = bsm_price_and_greeks(
        current.spot, k_atm, current.tte_years, current.atm_iv, "call", current.rate, current.carry_yield
    )
    g_atm_p = bsm_price_and_greeks(
        current.spot, k_atm, current.tte_years, current.atm_iv, "put", current.rate, current.carry_yield
    )

    def leg_quote(
        mid_val: float,
        bid_opt: Optional[float],
        ask_opt: Optional[float],
        is_atm: bool = False,
    ) -> Tuple[float, float]:
        if bid_opt is not None and ask_opt is not None:
            return float(bid_opt), float(ask_opt)
        return fees.synthetic_bid_ask(current.spot, mid_val, is_atm=is_atm)

    b_25c, a_25c = leg_quote(g_25c.price, current.bid_25c, current.ask_25c, is_atm=False)
    b_25p, a_25p = leg_quote(g_25p.price, current.bid_25p, current.ask_25p, is_atm=False)
    b_ac, a_ac = leg_quote(g_atm_c.price, current.bid_atm_c, current.ask_atm_c, is_atm=True)
    b_ap, a_ap = leg_quote(g_atm_p.price, current.bid_atm_p, current.ask_atm_p, is_atm=True)

    # Legs expressed as (qty_coins, bsm_result, bid, ask)
    q = cfg.notional_coins
    if candidate_action == "SHORT_RR25":
        legs = [(-q, g_25c, b_25c, a_25c), (q, g_25p, b_25p, a_25p)]
        expected_vol_move = cfg.expected_reversion_frac * max(0.0, rr_now - rr_mu)
        vega_for_edge = 0.5 * q * (g_25c.vega + g_25p.vega)
        raw_strength = -min(1.0, abs(rr_z) / (cfg.rr_z_entry * 2.0))
    elif candidate_action == "LONG_RR25":
        legs = [(q, g_25c, b_25c, a_25c), (-q, g_25p, b_25p, a_25p)]
        expected_vol_move = cfg.expected_reversion_frac * max(0.0, rr_mu - rr_now)
        vega_for_edge = 0.5 * q * (g_25c.vega + g_25p.vega)
        raw_strength = min(1.0, abs(rr_z) / (cfg.rr_z_entry * 2.0))
    elif candidate_action == "SHORT_BF25":
        # Sell 1x 25c + 1x 25p, buy 1x ATM call + 1x ATM put (defined-risk wing mean-reversion)
        legs = [
            (-q, g_25c, b_25c, a_25c),
            (-q, g_25p, b_25p, a_25p),
            (0.5 * q, g_atm_c, b_ac, a_ac),
            (0.5 * q, g_atm_p, b_ap, a_ap),
        ]
        expected_vol_move = cfg.expected_reversion_frac * max(0.0, bf_now - bf_mu)
        vega_for_edge = q * (g_25c.vega + g_25p.vega)
        raw_strength = -min(1.0, abs(bf_z) / (cfg.bf_z_entry * 2.0))
    else:  # LONG_BF25
        legs = [
            (q, g_25c, b_25c, a_25c),
            (q, g_25p, b_25p, a_25p),
            (-0.5 * q, g_atm_c, b_ac, a_ac),
            (-0.5 * q, g_atm_p, b_ap, a_ap),
        ]
        expected_vol_move = cfg.expected_reversion_frac * max(0.0, bf_mu - bf_now)
        vega_for_edge = q * (g_25c.vega + g_25p.vega)
        raw_strength = min(1.0, abs(bf_z) / (cfg.bf_z_entry * 2.0))

    option_spread_cost = 0.0
    option_fee_cost = 0.0
    net_delta = 0.0
    net_gamma = 0.0
    net_vega = 0.0

    for qty, grk, bid, ask in legs:
        abs_q = abs(qty)
        mid_quote = 0.5 * (bid + ask)
        half_sp = max(0.0, ask - mid_quote)
        fill_px = ask if qty > 0.0 else bid
        # Round-trip (entry + exit) bid-ask crossing & venue taker fees
        option_spread_cost += 2.0 * abs_q * half_sp
        option_fee_cost += 2.0 * abs_q * fees.option_fee_usd(current.spot, fill_px, is_maker=False)
        net_delta += qty * grk.delta
        net_gamma += qty * grk.gamma
        net_vega += qty * grk.vega

    # Initial perp delta hedge + expected dynamic gamma re-hedging turnover
    perp_hedge_coins = -net_delta
    init_hedge_notional = abs(perp_hedge_coins) * current.spot
    t_hold = cfg.holding_days / DAYS_PER_YEAR
    n_rebal = max(1.0, cfg.holding_days * cfg.rehedges_per_day)
    rehedge_notional = min(
        abs(net_gamma)
        * (current.spot ** 2)
        * current.realized_vol
        * math.sqrt((2.0 / math.pi) * t_hold * n_rebal),
        4.0 * q * current.spot,
    )
    # Charge entry + unwind of initial hedge plus dynamic re-hedge turnover
    perp_hedge_cost = (2.0 * init_hedge_notional + rehedge_notional) * fees.perp_cost_rate()

    gross_expected_edge = expected_vol_move * vega_for_edge
    total_friction = option_spread_cost + option_fee_cost + perp_hedge_cost
    net_expected_edge = gross_expected_edge - total_friction

    if net_expected_edge <= cfg.min_net_edge_usd:
        return _hold_skew_signal(
            current.event_ms,
            is_valid=True,
            reject_reason="EDGE_BELOW_FRICTION",
            rr25=rr_now,
            bf25=bf_now,
            vrp=vrp_now,
            rr25_z=rr_z,
            bf25_z=bf_z,
            vrp_z=vrp_z,
            gross_edge=gross_expected_edge,
            spread_cost=option_spread_cost,
            opt_fee=option_fee_cost,
            perp_cost=perp_hedge_cost,
        )

    return SkewArbSignal(
        action=candidate_action,
        is_valid=True,
        reject_reason=None,
        signal_strength=raw_strength,
        event_ms=current.event_ms,
        rr25=rr_now,
        bf25=bf_now,
        vrp=vrp_now,
        rr25_z=rr_z,
        bf25_z=bf_z,
        vrp_z=vrp_z,
        net_delta_coins=net_delta,
        perp_hedge_coins=perp_hedge_coins,
        net_vega_usd=net_vega,
        gross_expected_edge_usd=gross_expected_edge,
        option_spread_cost_usd=option_spread_cost,
        option_fee_usd=option_fee_cost,
        perp_hedge_cost_usd=perp_hedge_cost,
        total_friction_usd=total_friction,
        net_expected_edge_usd=net_expected_edge,
    )


# ---------------------------------------------------------------------------
# 5. Funding-Financed OTM Put Crash Insurance Engine (Decimal-Budgeted)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TailHedgeLeg:
    """Single protective OTM put tranche sized strictly from funding surplus."""

    target_delta: float
    strike: float
    log_moneyness: float
    iv: float
    mid_price_usd: float
    ask_price_usd: float
    entry_fee_usd: float
    all_in_unit_cost_usd: float
    contracts: float
    notional_usd: float
    total_cost_usd: float
    delta: float
    gamma: float
    vega: float
    theta_daily: float

    def to_dict(self) -> Dict[str, Any]:
        return _sanitize_json(asdict(self))


@dataclass(frozen=True)
class CrashScenarioPoint:
    """Portfolio & put-insurance payoff at a specified spot-crash shock."""

    spot_shock_pct: float  # e.g., -0.40 for -40%
    shocked_spot: float
    intrinsic_gross_payoff_usd: float
    exit_fee_usd: float
    net_protection_payoff_usd: float
    mtm_vol_spike_payoff_usd: float
    unhedged_portfolio_loss_usd: float
    hedged_portfolio_loss_usd: float
    protection_offset_usd: float
    convexity_multiple: float

    def to_dict(self) -> Dict[str, Any]:
        return _sanitize_json(asdict(self))


@dataclass(frozen=True)
class TailHedgePlan:
    """Funding-financed protective OTM put allocation & convex crash payoff curve."""

    status: str
    is_valid: bool
    reject_reason: Optional[str]
    portfolio_equity_usd: float
    portfolio_gross_multiple: float
    spot: float
    tte_days: float
    realized_funding_surplus_usd: float
    funding_allocation_frac: float
    available_budget_usd: float
    available_budget_usd_dec: str
    total_cost_usd: float
    total_cost_usd_dec: str
    unspent_budget_usd: float
    principal_borrowed_usd: float
    net_carry_after_hedge_usd: float
    total_contracts: float
    total_notional_usd: float
    legs: Tuple[TailHedgeLeg, ...]
    crash_payoff_curve: Tuple[CrashScenarioPoint, ...]
    execution_mode: str = EXECUTION_MODE
    live_order_capable: bool = LIVE_ORDER_CAPABLE

    def to_dict(self) -> Dict[str, Any]:
        return _sanitize_json(asdict(self))


def _unhedged_carry_crash_loss(equity_usd: float, gross_mult: float, shock_frac: float) -> float:
    """Conservative carry/MM book crash drawdown model scaling with gross leverage."""
    d = abs(min(0.0, shock_frac))
    return min(equity_usd, equity_usd * max(gross_mult, 0.0) * (0.12 * d + 0.35 * d * d))


def _build_crash_curve(
    legs: Sequence[TailHedgeLeg],
    total_cost_usd: float,
    equity_usd: float,
    gross_mult: float,
    spot: float,
    tte_years: float,
    rate: float,
    carry_yield: float,
    fee_schedule: OptionFeeSchedule,
    crash_shocks: Sequence[float],
) -> Tuple[CrashScenarioPoint, ...]:
    points: List[CrashScenarioPoint] = []
    for shock in crash_shocks:
        s_val = _require_finite(shock, "crash_shock")
        if s_val <= -1.0 or s_val > 0.0:
            raise ValueError(f"crash_shock must lie in (-1.0, 0.0], got {s_val!r}")
        shocked_spot = spot * (1.0 + s_val)
        gross_intr = 0.0
        exit_fees = 0.0
        mtm_val = 0.0
        rem_tte = max(0.5 * tte_years, 1.0 / DAYS_PER_YEAR)

        for leg in legs:
            intr = max(leg.strike - shocked_spot, 0.0)
            gross_intr += leg.contracts * intr
            exit_fees += leg.contracts * fee_schedule.delivery_fee_usd(shocked_spot, intr)

            stressed_iv = min(5.0, leg.iv * (1.0 + 1.5 * abs(s_val)))
            mtm_res = bsm_price_and_greeks(
                shocked_spot, leg.strike, rem_tte, stressed_iv, "put", rate, carry_yield
            )
            mtm_bid, _ = fee_schedule.synthetic_bid_ask(shocked_spot, mtm_res.price)
            mtm_fee = fee_schedule.option_fee_usd(shocked_spot, mtm_bid, is_maker=False)
            mtm_val += leg.contracts * max(mtm_bid - mtm_fee, 0.0)

        net_payoff = gross_intr - exit_fees - total_cost_usd
        mtm_net = mtm_val - total_cost_usd
        unhedged_loss = _unhedged_carry_crash_loss(equity_usd, gross_mult, s_val)
        hedged_loss = max(0.0, unhedged_loss - net_payoff)
        conv_mult = (gross_intr - exit_fees) / total_cost_usd if total_cost_usd > 0.0 else 0.0

        points.append(
            CrashScenarioPoint(
                spot_shock_pct=s_val,
                shocked_spot=shocked_spot,
                intrinsic_gross_payoff_usd=gross_intr,
                exit_fee_usd=exit_fees,
                net_protection_payoff_usd=net_payoff,
                mtm_vol_spike_payoff_usd=mtm_net,
                unhedged_portfolio_loss_usd=unhedged_loss,
                hedged_portfolio_loss_usd=hedged_loss,
                protection_offset_usd=net_payoff,
                convexity_multiple=conv_mult,
            )
        )
    return tuple(points)


def size_funding_financed_tail_hedge(
    portfolio_equity_usd: float,
    realized_funding_surplus_usd: float,
    spot: float,
    svi_slice: SVISlice,
    funding_allocation_frac: float = MAX_FUNDING_ALLOC_FRAC,
    portfolio_gross_multiple: float = 2.0,
    fee_schedule: Optional[OptionFeeSchedule] = None,
    put_deltas: Tuple[float, float] = (0.15, 0.25),
    max_notional_mult: float = 1.5,
    rate: float = 0.0,
    carry_yield: float = 0.0,
    as_of_ms: Optional[int] = None,
    max_quote_age_ms: int = DEFAULT_MAX_QUOTE_AGE_MS,
    crash_shocks: Sequence[float] = DEFAULT_CRASH_SHOCKS,
) -> TailHedgePlan:
    """Size 15-delta / 25-delta OTM protective puts strictly from realized funding surplus.

    Hard Invariants:
    - ``0.0 <= funding_allocation_frac <= 0.25`` (never allocates more than 25% of funding).
    - Zero put purchase when ``realized_funding_surplus_usd <= 0``.
    - Zero principal borrowing: ``total_cost_usd <= available_budget_usd`` enforced in ``Decimal``.
    - Fails closed on stale or butterfly-arbitrage-violating ``svi_slice``.
    - No mid fills: every put is priced at ``ask + taker fee``.
    """
    equity = _require_positive(portfolio_equity_usd, "portfolio_equity_usd")
    surplus = _require_finite(realized_funding_surplus_usd, "realized_funding_surplus_usd")
    s = _require_positive(spot, "spot")
    alloc_frac = _require_finite(funding_allocation_frac, "funding_allocation_frac")
    if alloc_frac < 0.0 or alloc_frac > MAX_FUNDING_ALLOC_FRAC + 1.0e-12:
        raise ValueError(
            f"funding_allocation_frac must lie in [0.0, {MAX_FUNDING_ALLOC_FRAC}], got {alloc_frac!r}"
        )
    alloc_frac = min(alloc_frac, MAX_FUNDING_ALLOC_FRAC)
    gross_mult = _require_non_negative(portfolio_gross_multiple, "portfolio_gross_multiple")
    notional_mult = _require_positive(max_notional_mult, "max_notional_mult")
    r = _require_finite(rate, "rate")
    q = _require_finite(carry_yield, "carry_yield")
    fees = fee_schedule or DERIBIT_FEE_SCHEDULE
    tte_days = svi_slice.tte * DAYS_PER_YEAR

    def empty_plan(status: str, is_valid: bool, reason: Optional[str]) -> TailHedgePlan:
        curve = _build_crash_curve(
            (), 0.0, equity, gross_mult, s, svi_slice.tte, r, q, fees, crash_shocks
        )
        return TailHedgePlan(
            status=status,
            is_valid=is_valid,
            reject_reason=reason,
            portfolio_equity_usd=equity,
            portfolio_gross_multiple=gross_mult,
            spot=s,
            tte_days=tte_days,
            realized_funding_surplus_usd=surplus,
            funding_allocation_frac=alloc_frac,
            available_budget_usd=0.0,
            available_budget_usd_dec="0.00",
            total_cost_usd=0.0,
            total_cost_usd_dec="0.00",
            unspent_budget_usd=0.0,
            principal_borrowed_usd=0.0,
            net_carry_after_hedge_usd=surplus,
            total_contracts=0.0,
            total_notional_usd=0.0,
            legs=(),
            crash_payoff_curve=curve,
        )

    # Freshness and static no-arbitrage fail-closed checks
    if as_of_ms is not None and svi_slice.as_of_ms is not None:
        if as_of_ms < svi_slice.as_of_ms:
            return empty_plan("REJECTED", False, "CLOCK_INVERSION")
        if as_of_ms - svi_slice.as_of_ms > max_quote_age_ms:
            return empty_plan("REJECTED", False, "STALE_SURFACE")

    arb_report = check_static_arbitrage([svi_slice])
    if not arb_report.butterfly_ok:
        return empty_plan("REJECTED", False, "STATIC_ARB_VIOLATION")

    # Zero put purchase when funding surplus <= 0 or allocation fraction == 0
    if surplus <= 0.0 or alloc_frac <= 0.0:
        return empty_plan("NO_SURPLUS_NO_PURCHASE", True, None)

    surplus_dec = _to_decimal(surplus, 8)
    alloc_dec = _to_decimal(alloc_frac, 8)
    budget_dec = (surplus_dec * alloc_dec).quantize(_CENT, rounding=ROUND_DOWN)
    budget_usd = float(budget_dec)

    if budget_usd < fees.min_notional_usd:
        curve = _build_crash_curve(
            (), 0.0, equity, gross_mult, s, svi_slice.tte, r, q, fees, crash_shocks
        )
        return TailHedgePlan(
            status="BUDGET_BELOW_MIN_ORDER",
            is_valid=True,
            reject_reason="BUDGET_BELOW_MIN_ORDER",
            portfolio_equity_usd=equity,
            portfolio_gross_multiple=gross_mult,
            spot=s,
            tte_days=tte_days,
            realized_funding_surplus_usd=surplus,
            funding_allocation_frac=alloc_frac,
            available_budget_usd=budget_usd,
            available_budget_usd_dec=f"{budget_dec:.2f}",
            total_cost_usd=0.0,
            total_cost_usd_dec="0.00",
            unspent_budget_usd=budget_usd,
            principal_borrowed_usd=0.0,
            net_carry_after_hedge_usd=surplus,
            total_contracts=0.0,
            total_notional_usd=0.0,
            legs=(),
            crash_payoff_curve=curve,
        )

    # Resolve candidate OTM put wings (e.g. 15-delta & 25-delta)
    if len(put_deltas) != 2:
        raise ValueError("put_deltas must be a 2-tuple of target put delta magnitudes")
    d_deep, d_near = sorted(float(d) for d in put_deltas)
    if d_deep <= 0.0 or d_near >= 0.50:
        raise ValueError(f"put_deltas must be OTM puts in (0, 0.50), got {put_deltas!r}")

    wing_specs: List[Dict[str, Any]] = []
    for d_target in (d_deep, d_near):
        k_strike, log_m, iv_val = svi_slice.strike_for_delta(d_target, "put")
        bsm = bsm_price_and_greeks(s, k_strike, svi_slice.tte, iv_val, "put", r, q)
        _, ask_px = fees.synthetic_bid_ask(s, bsm.price)
        entry_fee = fees.option_fee_usd(s, ask_px, is_maker=False)
        unit_cost = ask_px + entry_fee
        wing_specs.append(
            {
                "delta_target": d_target,
                "strike": k_strike,
                "k": log_m,
                "iv": iv_val,
                "bsm": bsm,
                "ask": ask_px,
                "fee": entry_fee,
                "unit_cost": unit_cost,
                "unit_cost_dec": _to_decimal(unit_cost, 8),
            }
        )

    step_dec = _to_decimal(fees.contract_step, 8)
    max_total_contracts = (notional_mult * equity * max(gross_mult, 1.0)) / s
    max_contracts_dec = (
        (_to_decimal(max_total_contracts, 8) / step_dec).to_integral_value(rounding=ROUND_DOWN)
        * step_dec
    )

    def eval_split(w_deep: float) -> Tuple[float, Tuple[Decimal, Decimal], Decimal]:
        b_deep = (budget_dec * _to_decimal(w_deep, 6)).quantize(_CENT, rounding=ROUND_DOWN)

        c0_dec = wing_specs[0]["unit_cost_dec"]
        c1_dec = wing_specs[1]["unit_cost_dec"]

        q0 = (
            ((b_deep / c0_dec) / step_dec).to_integral_value(rounding=ROUND_DOWN) * step_dec
            if c0_dec > 0 and b_deep >= _to_decimal(fees.min_notional_usd, 2)
            else Decimal("0")
        )
        rem_budget = budget_dec - (q0 * c0_dec)
        q1 = (
            ((rem_budget / c1_dec) / step_dec).to_integral_value(rounding=ROUND_DOWN) * step_dec
            if c1_dec > 0 and rem_budget >= _to_decimal(fees.min_notional_usd, 2)
            else Decimal("0")
        )

        # Enforce global underlying notional cap
        if q0 + q1 > max_contracts_dec:
            scale = max_contracts_dec / (q0 + q1)
            q0 = ((q0 * scale) / step_dec).to_integral_value(rounding=ROUND_DOWN) * step_dec
            q1 = ((q1 * scale) / step_dec).to_integral_value(rounding=ROUND_DOWN) * step_dec

        # Re-verify strict ceiling against exact unrounded cost
        exact_cost = q0 * c0_dec + q1 * c1_dec
        while exact_cost > budget_dec and (q0 > 0 or q1 > 0):
            if q1 > 0:
                q1 -= step_dec
            elif q0 > 0:
                q0 -= step_dec
            exact_cost = q0 * c0_dec + q1 * c1_dec

        # Score candidate by weighted net crash payoff across -30%, -40%, -50%
        score = 0.0
        for sh, wt in ((-0.30, 0.35), (-0.40, 0.35), (-0.50, 0.30)):
            s_sh = s * (1.0 + sh)
            pay = 0.0
            for qty_d, spec in ((q0, wing_specs[0]), (q1, wing_specs[1])):
                qf = float(qty_d)
                if qf <= 0.0:
                    continue
                intr = max(spec["strike"] - s_sh, 0.0)
                pay += qf * (intr - fees.delivery_fee_usd(s_sh, intr))
            score += wt * (pay - float(exact_cost))

        # Small diversification tie-breaker favoring two-wing coverage when budget suffices
        if q0 > 0 and q1 > 0:
            score *= 1.01
        return score, (q0, q1), exact_cost

    # Deterministic grid search over 15-delta / 25-delta budget split
    best_score = -1.0e18
    best_qtys = (Decimal("0"), Decimal("0"))
    best_exact_cost = Decimal("0")
    for idx in range(11):
        w_deep = idx / 10.0
        sc, qtys, exact_c = eval_split(w_deep)
        if sc > best_score:
            best_score = sc
            best_qtys = qtys
            best_exact_cost = exact_c

    legs: List[TailHedgeLeg] = []
    for qty_dec, spec in zip(best_qtys, wing_specs):
        qf = float(qty_dec)
        if qf <= 0.0:
            continue
        bsm: BSMResult = spec["bsm"]
        leg_cost = float(qty_dec * spec["unit_cost_dec"])
        legs.append(
            TailHedgeLeg(
                target_delta=spec["delta_target"],
                strike=spec["strike"],
                log_moneyness=spec["k"],
                iv=spec["iv"],
                mid_price_usd=bsm.price,
                ask_price_usd=spec["ask"],
                entry_fee_usd=spec["fee"],
                all_in_unit_cost_usd=spec["unit_cost"],
                contracts=qf,
                notional_usd=qf * s,
                total_cost_usd=leg_cost,
                delta=qf * bsm.delta,
                gamma=qf * bsm.gamma,
                vega=qf * bsm.vega,
                theta_daily=qf * (bsm.theta / DAYS_PER_YEAR),
            )
        )

    total_cost_dec = best_exact_cost.quantize(_CENT, rounding=ROUND_DOWN)
    total_cost_usd = float(best_exact_cost)
    if total_cost_usd > budget_usd + 1.0e-9:
        raise RuntimeError("Invariant breach: tail hedge spend exceeded funding budget")

    unspent_usd = max(0.0, budget_usd - total_cost_usd)
    total_contracts = sum(leg.contracts for leg in legs)
    total_notional = total_contracts * s
    status = "ACTIVE_FUNDING_FINANCED" if legs else "BUDGET_TOO_SMALL_FOR_LOT"

    curve = _build_crash_curve(
        legs, total_cost_usd, equity, gross_mult, s, svi_slice.tte, r, q, fees, crash_shocks
    )

    return TailHedgePlan(
        status=status,
        is_valid=True,
        reject_reason=None if legs else "BUDGET_TOO_SMALL_FOR_LOT",
        portfolio_equity_usd=equity,
        portfolio_gross_multiple=gross_mult,
        spot=s,
        tte_days=tte_days,
        realized_funding_surplus_usd=surplus,
        funding_allocation_frac=alloc_frac,
        available_budget_usd=budget_usd,
        available_budget_usd_dec=f"{budget_dec:.2f}",
        total_cost_usd=total_cost_usd,
        total_cost_usd_dec=f"{total_cost_dec:.2f}",
        unspent_budget_usd=unspent_usd,
        principal_borrowed_usd=0.0,
        net_carry_after_hedge_usd=surplus - total_cost_usd,
        total_contracts=total_contracts,
        total_notional_usd=total_notional,
        legs=tuple(legs),
        crash_payoff_curve=curve,
    )


# ---------------------------------------------------------------------------
# 6. Strictly Causal Backtest Engine & Mandatory Lookahead Shuffling Test
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class VolSurfaceBar:
    """Single closed bar of spot, funding, and calibrated SVI surface state."""

    bar_open_ms: int
    bar_close_ms: int
    event_ms: int
    recv_ms: int
    spot: float
    forward: float
    svi_slice: SVISlice
    funding_rate_period: float = 0.0
    far_atm_iv: Optional[float] = None
    rate: float = 0.0
    carry_yield: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return _sanitize_json(asdict(self))


@dataclass(frozen=True)
class VolTailBacktestConfig:
    """Configuration for causal skew-arbitrage + funding-financed tail-hedge backtest."""

    initial_equity_usd: float = 100_000.0
    carry_gross_multiple: float = 2.0
    funding_allocation_frac: float = MAX_FUNDING_ALLOC_FRAC
    roll_interval_bars: int = 10
    rv_window: int = 14
    max_quote_age_ms: int = DEFAULT_MAX_QUOTE_AGE_MS
    skew_config: SkewArbConfig = SkewArbConfig()
    fee_schedule: OptionFeeSchedule = DERIBIT_FEE_SCHEDULE
    monetize_drop_threshold: float = -0.15

    def to_dict(self) -> Dict[str, Any]:
        return _sanitize_json(asdict(self))


@dataclass(frozen=True)
class BacktestBarRecord:
    """Immutable per-bar causal decision & PnL record."""

    bar_index: int
    bar_close_ms: int
    spot: float
    is_valid: bool
    reject_reason: Optional[str]
    realized_vol: float
    atm_iv: float
    rr25: float
    bf25: float
    rr25_z: float
    bf25_z: float
    signal_action: str
    signal_strength: float
    funding_pnl_usd: float
    skew_arb_pnl_usd: float
    tail_hedge_spend_usd: float
    tail_hedge_payoff_usd: float
    tail_hedge_contracts: float
    equity_usd: float
    unhedged_equity_usd: float

    def to_dict(self) -> Dict[str, Any]:
        return _sanitize_json(asdict(self))


@dataclass(frozen=True)
class VolTailBacktestResult:
    """Full causal backtest summary + immutable bar records."""

    bars_processed: int
    rejected_bars_count: int
    trade_count: int
    initial_equity_usd: float
    final_equity_usd: float
    total_return_pct: float
    annualized_sharpe: float
    max_drawdown_pct: float
    unhedged_max_drawdown_pct: float
    tail_hedge_drawdown_reduction_pct: float
    total_funding_surplus_usd: float
    total_tail_hedge_spend_usd: float
    tail_hedge_spend_pct_of_funding: float
    total_tail_hedge_payoff_usd: float
    total_skew_arb_pnl_usd: float
    total_friction_usd: float
    records: Tuple[BacktestBarRecord, ...]
    config_hash: str
    result_hash: str
    execution_mode: str = EXECUTION_MODE
    live_order_capable: bool = LIVE_ORDER_CAPABLE

    def summary_dict(self) -> Dict[str, Any]:
        raw = asdict(self)
        raw.pop("records", None)
        return _sanitize_json(raw)

    def to_dict(self) -> Dict[str, Any]:
        return _sanitize_json(asdict(self))


@dataclass(frozen=True)
class LookaheadAuditResult:
    """Result of mandatory GROUND_TRUTH §6.5 future-shuffling causality audit."""

    passed: bool
    prefix_bit_identical: bool
    truncated_bit_identical: bool
    split_index: int
    checked_bars: int
    max_abs_diff: float
    mismatches: Tuple[str, ...]

    def to_dict(self) -> Dict[str, Any]:
        return _sanitize_json(asdict(self))


def _compute_max_drawdown(equity_curve: Sequence[float]) -> float:
    peak = 0.0
    max_dd = 0.0
    for eq in equity_curve:
        if eq > peak:
            peak = eq
        if peak > 0.0:
            dd = (peak - eq) / peak
            if dd > max_dd:
                max_dd = dd
    return max_dd


def run_vol_tail_backtest(
    bars: Sequence[VolSurfaceBar],
    config: Optional[VolTailBacktestConfig] = None,
) -> VolTailBacktestResult:
    """Run strictly causal bar-lagged skew-arb & funding-financed tail-hedge backtest.

    Decisions made at closed bar ``t`` use ONLY data with timestamp ``<= t`` and
    earn realized PnL starting at bar ``t + 1``.
    """
    cfg = config or VolTailBacktestConfig()
    if not bars:
        raise ValueError("bars must be non-empty")
    if cfg.funding_allocation_frac < 0.0 or cfg.funding_allocation_frac > MAX_FUNDING_ALLOC_FRAC + 1.0e-12:
        raise ValueError(
            f"funding_allocation_frac must be in [0.0, {MAX_FUNDING_ALLOC_FRAC}]"
        )
    for idx in range(1, len(bars)):
        if bars[idx].bar_close_ms <= bars[idx - 1].bar_close_ms:
            raise ValueError(
                f"bars must be strictly ordered in bar_close_ms at index {idx}: "
                f"{bars[idx].bar_close_ms} <= {bars[idx - 1].bar_close_ms}"
            )

    fees = cfg.fee_schedule
    equity = _require_positive(cfg.initial_equity_usd, "initial_equity_usd")
    unhedged_equity = equity

    # Causal state variables (strictly updated from past closed bars only)
    log_returns: List[float] = []
    prev_spot: Optional[float] = None
    causal_obs_history: List[SkewObservation] = []

    # Active skew position decided on bar t-1: (action, notional_coins, entry_rr25, entry_bf25, vega_usd)
    active_skew: Optional[Tuple[str, float, float, float, float]] = None

    # Active protective puts: list of (strike, contracts, remaining_tte_years, entry_spot, iv)
    active_puts: List[Tuple[float, float, float, float, float]] = []

    # Decimal reserve of unspent positive realized perp funding surplus
    funding_reserve_dec = Decimal("0.00")
    total_pos_funding_usd = 0.0
    total_tail_spend_usd = 0.0
    total_tail_payoff_usd = 0.0
    total_skew_pnl_usd = 0.0
    total_friction_usd = 0.0
    trade_count = 0
    rejected_bars = 0

    records: List[BacktestBarRecord] = []
    equity_curve: List[float] = [equity]
    unhedged_curve: List[float] = [unhedged_equity]
    bar_returns: List[float] = []

    for idx, bar in enumerate(bars):
        prev_eq = equity

        # Validate bar basic finiteness & freshness (fail-closed)
        bar_valid = True
        reject_reason: Optional[str] = None
        if bar.recv_ms < bar.event_ms:
            bar_valid = False
            reject_reason = "CLOCK_INVERSION"
        elif bar.recv_ms - bar.event_ms > cfg.max_quote_age_ms:
            bar_valid = False
            reject_reason = "STALE_QUOTE"
        elif (
            not _is_finite_real(bar.spot)
            or float(bar.spot) <= 0.0
            or not _is_finite_real(bar.forward)
            or float(bar.forward) <= 0.0
            or not _is_finite_real(bar.funding_rate_period)
        ):
            bar_valid = False
            reject_reason = "NONFINITE_MARKET_DATA"
        else:
            arb = check_static_arbitrage([bar.svi_slice])
            if not arb.butterfly_ok:
                bar_valid = False
                reject_reason = "STATIC_ARB_VIOLATION"

        spot_val = float(bar.spot) if (_is_finite_real(bar.spot) and float(bar.spot) > 0.0) else (prev_spot or 1.0)
        dt_years = (
            max((bar.bar_close_ms - bars[idx - 1].bar_close_ms) / (DAYS_PER_YEAR * 86_400_000.0), 1.0 / DAYS_PER_YEAR)
            if idx > 0
            else 1.0 / DAYS_PER_YEAR
        )

        # 1. Realize PnL from bar t-1 positions & carry funding
        funding_pnl = 0.0
        carry_crash_pnl = 0.0
        if prev_spot is not None and bar_valid:
            spot_ret = (spot_val - prev_spot) / prev_spot
            log_returns.append(math.log(spot_val / prev_spot))

            # Positive funding rate => short-perp carry book earns funding
            carry_notional = equity * cfg.carry_gross_multiple
            funding_pnl = carry_notional * float(bar.funding_rate_period)
            if funding_pnl > 0.0:
                total_pos_funding_usd += funding_pnl
                funding_reserve_dec += _to_decimal(funding_pnl, 8).quantize(_CENT, rounding=ROUND_DOWN)
            else:
                # Negative funding reduces reserve toward zero (never goes negative / never borrows)
                funding_reserve_dec = max(
                    Decimal("0.00"),
                    funding_reserve_dec + _to_decimal(funding_pnl, 8).quantize(_CENT, rounding=ROUND_DOWN),
                )

            # Carry book suffers convex crash slippage/basis loss on severe spot drops (< -10%)
            if spot_ret < -0.10:
                carry_crash_pnl = -_unhedged_carry_crash_loss(equity, cfg.carry_gross_multiple, spot_ret)

        # Realize 1-bar delta-hedged skew arb PnL from position entered at bar t-1
        skew_pnl = 0.0
        if active_skew is not None and bar_valid:
            act_prev, q_prev, rr_prev, bf_prev, vega_prev = active_skew
            m_now = bar.svi_slice.surface_metrics()
            if act_prev == "SHORT_RR25":
                gross = -(m_now["rr25"] - rr_prev) * vega_prev
            elif act_prev == "LONG_RR25":
                gross = (m_now["rr25"] - rr_prev) * vega_prev
            elif act_prev == "SHORT_BF25":
                gross = -(m_now["bf25"] - bf_prev) * vega_prev
            else:  # LONG_BF25
                gross = (m_now["bf25"] - bf_prev) * vega_prev

            # Charge conservative 1-bar option & perp re-hedge friction
            fric = q_prev * (fees.perp_cost_rate() * spot_val * 0.5 + fees.option_fee_usd(spot_val, 0.02 * spot_val))
            skew_pnl = gross - fric
            total_friction_usd += fric
            total_skew_pnl_usd += skew_pnl
            active_skew = None

        # Mark / monetize active funding-financed protective puts
        tail_payoff = 0.0
        next_puts: List[Tuple[float, float, float, float, float]] = []
        for k_put, qty_put, rem_t, entry_s, put_iv in active_puts:
            new_rem_t = rem_t - dt_years
            drop_from_entry = (spot_val - entry_s) / entry_s
            if new_rem_t <= 0.0:
                intr = max(k_put - spot_val, 0.0)
                net_intr = qty_put * max(intr - fees.delivery_fee_usd(spot_val, intr), 0.0)
                tail_payoff += net_intr
                total_tail_payoff_usd += net_intr
            elif bar_valid and drop_from_entry <= cfg.monetize_drop_threshold:
                # Monetize protective puts into crash at bid minus taker fee
                stressed_iv = min(5.0, put_iv * (1.0 + 1.2 * abs(drop_from_entry)))
                mtm = bsm_price_and_greeks(
                    spot_val, k_put, max(new_rem_t, 1.0 / DAYS_PER_YEAR), stressed_iv, "put", bar.rate, bar.carry_yield
                )
                bid_px, _ = fees.synthetic_bid_ask(spot_val, mtm.price)
                exit_fee = fees.option_fee_usd(spot_val, bid_px, is_maker=False)
                monetized = qty_put * max(bid_px - exit_fee, 0.0)
                tail_payoff += monetized
                total_tail_payoff_usd += monetized
                total_friction_usd += qty_put * (max(0.0, mtm.price - bid_px) + exit_fee)
            else:
                next_puts.append((k_put, qty_put, new_rem_t, entry_s, put_iv))
        active_puts = next_puts

        equity = max(1.0, equity + funding_pnl + carry_crash_pnl + skew_pnl + tail_payoff)
        unhedged_equity = max(1.0, unhedged_equity + funding_pnl + carry_crash_pnl)

        # 2. Causal Realized Volatility (strictly using returns <= t)
        if len(log_returns) >= 2:
            rv_slice = log_returns[-cfg.rv_window :]
            rv_est = max(0.05, statistics.pstdev(rv_slice) * math.sqrt(DAYS_PER_YEAR))
        else:
            rv_est = bar.svi_slice.iv(0.0) if bar_valid else 0.50

        # 3. Evaluate Causal Skew Arb & Funding-Financed Tail Hedge Decisions for t -> t+1
        tail_spend = 0.0
        if not bar_valid:
            rejected_bars += 1
            records.append(
                BacktestBarRecord(
                    bar_index=idx,
                    bar_close_ms=bar.bar_close_ms,
                    spot=spot_val,
                    is_valid=False,
                    reject_reason=reject_reason,
                    realized_vol=rv_est,
                    atm_iv=0.0,
                    rr25=0.0,
                    bf25=0.0,
                    rr25_z=0.0,
                    bf25_z=0.0,
                    signal_action="HOLD",
                    signal_strength=0.0,
                    funding_pnl_usd=funding_pnl,
                    skew_arb_pnl_usd=skew_pnl,
                    tail_hedge_spend_usd=0.0,
                    tail_hedge_payoff_usd=tail_payoff,
                    tail_hedge_contracts=sum(p[1] for p in active_puts),
                    equity_usd=equity,
                    unhedged_equity_usd=unhedged_equity,
                )
            )
            equity_curve.append(equity)
            unhedged_curve.append(unhedged_equity)
            bar_returns.append((equity - prev_eq) / prev_eq)
            continue

        metrics = bar.svi_slice.surface_metrics()
        obs = SkewObservation(
            event_ms=bar.event_ms,
            recv_ms=bar.recv_ms,
            spot=spot_val,
            forward=float(bar.forward),
            tte_years=bar.svi_slice.tte,
            atm_iv=metrics["atm_iv"],
            iv_25c=metrics["iv_25c"],
            iv_25p=metrics["iv_25p"],
            realized_vol=rv_est,
            strike_25c=metrics["strike_25c"],
            strike_25p=metrics["strike_25p"],
            far_atm_iv=bar.far_atm_iv,
            butterfly_arb_free=True,
            rate=bar.rate,
            carry_yield=bar.carry_yield,
        )

        sig = evaluate_skew_arb_signal(obs, causal_obs_history, config=cfg.skew_config, fee_schedule=fees)
        causal_obs_history.append(obs)

        if sig.action != "HOLD":
            trade_count += 1
            total_friction_usd += sig.option_spread_cost_usd * 0.5 + sig.option_fee_usd * 0.5
            active_skew = (
                sig.action,
                cfg.skew_config.notional_coins,
                sig.rr25,
                sig.bf25,
                max(abs(sig.net_vega_usd), 0.5 * cfg.skew_config.notional_coins * spot_val * math.sqrt(bar.svi_slice.tte) * 0.3),
            )

        # Roll / accumulate funding-financed OTM crash puts strictly from positive funding reserve
        is_roll_bar = (idx % max(1, cfg.roll_interval_bars) == 0) or (not active_puts)
        if is_roll_bar and funding_reserve_dec > Decimal("0.00"):
            hedge_plan = size_funding_financed_tail_hedge(
                portfolio_equity_usd=equity,
                realized_funding_surplus_usd=float(funding_reserve_dec),
                spot=spot_val,
                svi_slice=bar.svi_slice,
                funding_allocation_frac=cfg.funding_allocation_frac,
                portfolio_gross_multiple=cfg.carry_gross_multiple,
                fee_schedule=fees,
                rate=bar.rate,
                carry_yield=bar.carry_yield,
                as_of_ms=bar.recv_ms,
                max_quote_age_ms=cfg.max_quote_age_ms,
            )
            if hedge_plan.is_valid and hedge_plan.legs and hedge_plan.total_cost_usd > 0.0:
                tail_spend = hedge_plan.total_cost_usd
                # Settle this funding accrual epoch so the retained >=75% carry surplus is never double-spent
                funding_reserve_dec = Decimal("0.00")
                equity = max(1.0, equity - tail_spend)
                total_tail_spend_usd += tail_spend
                for leg in hedge_plan.legs:
                    active_puts.append(
                        (leg.strike, leg.contracts, bar.svi_slice.tte, spot_val, leg.iv)
                    )
                    total_friction_usd += leg.contracts * (
                        max(0.0, leg.ask_price_usd - leg.mid_price_usd) + leg.entry_fee_usd
                    )

        prev_spot = spot_val
        records.append(
            BacktestBarRecord(
                bar_index=idx,
                bar_close_ms=bar.bar_close_ms,
                spot=spot_val,
                is_valid=True,
                reject_reason=sig.reject_reason,
                realized_vol=rv_est,
                atm_iv=metrics["atm_iv"],
                rr25=metrics["rr25"],
                bf25=metrics["bf25"],
                rr25_z=sig.rr25_z,
                bf25_z=sig.bf25_z,
                signal_action=sig.action,
                signal_strength=sig.signal_strength,
                funding_pnl_usd=funding_pnl,
                skew_arb_pnl_usd=skew_pnl,
                tail_hedge_spend_usd=tail_spend,
                tail_hedge_payoff_usd=tail_payoff,
                tail_hedge_contracts=sum(p[1] for p in active_puts),
                equity_usd=equity,
                unhedged_equity_usd=unhedged_equity,
            )
        )
        equity_curve.append(equity)
        unhedged_curve.append(unhedged_equity)
        bar_returns.append((equity - prev_eq) / prev_eq)

    total_ret_pct = ((equity - cfg.initial_equity_usd) / cfg.initial_equity_usd) * 100.0
    if len(bar_returns) >= 2:
        sd_ret = statistics.pstdev(bar_returns)
        sharpe = (
            (statistics.mean(bar_returns) / sd_ret) * math.sqrt(DAYS_PER_YEAR)
            if sd_ret > 1.0e-12
            else 0.0
        )
    else:
        sharpe = 0.0

    max_dd = _compute_max_drawdown(equity_curve) * 100.0
    unhedged_dd = _compute_max_drawdown(unhedged_curve) * 100.0
    dd_reduction = max(0.0, unhedged_dd - max_dd)
    spend_pct = (
        (total_tail_spend_usd / total_pos_funding_usd) * 100.0
        if total_pos_funding_usd > 0.0
        else 0.0
    )

    cfg_hash = _canonical_sha256(cfg.to_dict())
    res_hash = _canonical_sha256([r.to_dict() for r in records])

    return VolTailBacktestResult(
        bars_processed=len(bars),
        rejected_bars_count=rejected_bars,
        trade_count=trade_count,
        initial_equity_usd=cfg.initial_equity_usd,
        final_equity_usd=equity,
        total_return_pct=total_ret_pct,
        annualized_sharpe=sharpe,
        max_drawdown_pct=max_dd,
        unhedged_max_drawdown_pct=unhedged_dd,
        tail_hedge_drawdown_reduction_pct=dd_reduction,
        total_funding_surplus_usd=total_pos_funding_usd,
        total_tail_hedge_spend_usd=total_tail_spend_usd,
        tail_hedge_spend_pct_of_funding=spend_pct,
        total_tail_hedge_payoff_usd=total_tail_payoff_usd,
        total_skew_arb_pnl_usd=total_skew_pnl_usd,
        total_friction_usd=total_friction_usd,
        records=tuple(records),
        config_hash=cfg_hash,
        result_hash=res_hash,
    )


def verify_no_lookahead(
    bars: Sequence[VolSurfaceBar],
    split_index: Optional[int] = None,
    config: Optional[VolTailBacktestConfig] = None,
    seed: int = 42,
) -> LookaheadAuditResult:
    """Mandatory GROUND_TRUTH §6.5 Lookahead Shuffling Test.

    Shuffles and strongly perturbs all future bars ``t > split_index`` (and also
    checks truncation to ``bars[:split_index + 1]``). Passes ONLY if every single
    historical bar record ``0 .. split_index`` remains bit-for-bit identical.
    """
    n = len(bars)
    if n < 4:
        raise ValueError(f"verify_no_lookahead requires at least 4 bars, got {n}")
    split = (n // 2) if split_index is None else int(split_index)
    if split < 1 or split >= n - 1:
        raise ValueError(f"split_index must lie in [1, {n - 2}], got {split}")

    base_res = run_vol_tail_backtest(bars, config=config)
    trunc_res = run_vol_tail_backtest(bars[: split + 1], config=config)

    # Deterministic pure-stdlib LCG Fisher-Yates shuffle on future tail (zero random import)
    future_indices = list(range(split + 1, n))
    state = (int(seed) * 1664525 + 1013904223) & 0xFFFFFFFF
    for i in range(len(future_indices) - 1, 0, -1):
        state = (state * 1664525 + 1013904223) & 0xFFFFFFFF
        j = state % (i + 1)
        future_indices[i], future_indices[j] = future_indices[j], future_indices[i]

    perturbed_bars: List[VolSurfaceBar] = list(bars[: split + 1])
    for target_pos, src_idx in zip(range(split + 1, n), future_indices):
        orig_ts = bars[target_pos]
        src = bars[src_idx]
        # Strongly perturb spot, forward, SVI rho/a, and funding while keeping chronological timestamps
        mult = 1.45 if (target_pos % 2 == 0) else 0.62
        pert_spot = src.spot * mult
        pert_fwd = src.forward * mult
        pert_rho = max(-0.85, min(0.85, -src.svi_slice.rho))
        pert_a = max(0.002, src.svi_slice.a * 1.35)
        pert_slice = SVISlice(
            tte=src.svi_slice.tte,
            forward=pert_fwd,
            a=pert_a,
            b=src.svi_slice.b,
            rho=pert_rho,
            m=src.svi_slice.m,
            sigma=src.svi_slice.sigma,
            fit_rmse_iv=src.svi_slice.fit_rmse_iv,
            butterfly_arb_free=src.svi_slice.butterfly_arb_free,
            as_of_ms=orig_ts.event_ms,
        )
        perturbed_bars.append(
            VolSurfaceBar(
                bar_open_ms=orig_ts.bar_open_ms,
                bar_close_ms=orig_ts.bar_close_ms,
                event_ms=orig_ts.event_ms,
                recv_ms=orig_ts.recv_ms,
                spot=pert_spot,
                forward=pert_fwd,
                svi_slice=pert_slice,
                funding_rate_period=-src.funding_rate_period * 2.0,
                far_atm_iv=(src.far_atm_iv * 1.25 if src.far_atm_iv is not None else None),
                rate=src.rate,
                carry_yield=src.carry_yield,
            )
        )

    pert_res = run_vol_tail_backtest(perturbed_bars, config=config)

    mismatches: List[str] = []
    max_abs_diff = 0.0
    prefix_identical = True
    trunc_identical = True

    def compare_prefix(other_res: VolTailBacktestResult, label: str) -> bool:
        nonlocal max_abs_diff
        ok = True
        for i in range(split + 1):
            d_base = base_res.records[i].to_dict()
            d_other = other_res.records[i].to_dict()
            if d_base != d_other:
                ok = False
                for key, v_base in d_base.items():
                    v_other = d_other.get(key)
                    if v_base != v_other:
                        if isinstance(v_base, (int, float)) and isinstance(v_other, (int, float)):
                            diff = abs(float(v_base) - float(v_other))
                            if diff > max_abs_diff:
                                max_abs_diff = diff
                        mismatches.append(
                            f"{label}[bar={i}].{key}: base={v_base!r} != other={v_other!r}"
                        )
        return ok

    prefix_identical = compare_prefix(pert_res, "shuffled_future")
    trunc_identical = compare_prefix(trunc_res, "truncated")

    return LookaheadAuditResult(
        passed=prefix_identical and trunc_identical,
        prefix_bit_identical=prefix_identical,
        truncated_bit_identical=trunc_identical,
        split_index=split,
        checked_bars=split + 1,
        max_abs_diff=max_abs_diff,
        mismatches=tuple(mismatches[:20]),
    )


# ---------------------------------------------------------------------------
# 7. APEX Terminal Dashboard Payload Builder (Markets > Options)
# ---------------------------------------------------------------------------


def build_options_dashboard_payload(
    underlying: str,
    spot: float,
    slices: Sequence[SVISlice],
    as_of_ms: int,
    skew_signal: Optional[SkewArbSignal] = None,
    tail_hedge: Optional[TailHedgePlan] = None,
    backtest: Optional[VolTailBacktestResult] = None,
    venue: str = "deribit",
    lookahead_audit: Optional[LookaheadAuditResult] = None,
) -> Dict[str, Any]:
    """Build a clean, secret-free, strict RFC-8259 JSON payload for APEX Terminal's
    ``Markets > Options`` tab.
    """
    if not isinstance(underlying, str) or not underlying.strip():
        raise ValueError("underlying must be a non-empty symbol string")
    s = _require_positive(spot, "spot")
    if not isinstance(as_of_ms, int) or as_of_ms < 0:
        raise ValueError(f"as_of_ms must be a non-negative integer epoch ms, got {as_of_ms!r}")
    if not slices:
        raise ValueError("slices must contain at least one SVISlice")

    venue_key = venue.strip().lower()
    fee_sched = VENUE_FEE_SCHEDULES.get(venue_key, DERIBIT_FEE_SCHEDULE)
    ordered = sorted(slices, key=lambda sl: sl.tte)
    arb_report = check_static_arbitrage(ordered)

    term_structure: List[Dict[str, Any]] = []
    surface_grid: List[Dict[str, Any]] = []
    k_samples = (-0.60, -0.40, -0.25, -0.15, -0.05, 0.0, 0.05, 0.15, 0.25, 0.40, 0.60)

    for sl in ordered:
        sl_metrics = sl.surface_metrics() if sl.min_total_variance() > 0.0 else {}
        term_structure.append(
            {
                "tte_days": sl.tte * DAYS_PER_YEAR,
                "tte_years": sl.tte,
                "forward": sl.forward,
                "butterfly_arb_free": sl.butterfly_arb_free,
                "fit_rmse_iv": sl.fit_rmse_iv,
                "svi_params": {
                    "a": sl.a,
                    "b": sl.b,
                    "rho": sl.rho,
                    "m": sl.m,
                    "sigma": sl.sigma,
                },
                "metrics": sl_metrics,
            }
        )
        points = []
        for k in k_samples:
            w_val = sl.total_variance(k)
            iv_val = math.sqrt(w_val / sl.tte) if w_val > 0.0 else 0.0
            points.append(
                {
                    "k": k,
                    "strike": sl.forward * math.exp(k),
                    "total_variance": w_val,
                    "iv": iv_val,
                    "butterfly_g": sl.butterfly_density_g(k),
                }
            )
        surface_grid.append(
            {
                "tte_days": sl.tte * DAYS_PER_YEAR,
                "forward": sl.forward,
                "points": points,
            }
        )

    as_of_utc = datetime.fromtimestamp(as_of_ms / 1000.0, tz=timezone.utc).isoformat()

    payload: Dict[str, Any] = {
        "schema_version": "apex.options.v1",
        "tab": "markets.options",
        "execution_mode": EXECUTION_MODE,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "venue": fee_sched.venue,
        "venue_fee_verified": fee_sched.fee_schedule_verified,
        "underlying": underlying.strip().upper(),
        "spot": s,
        "as_of_ms": as_of_ms,
        "as_of_utc": as_of_utc,
        "static_arbitrage": arb_report.to_dict(),
        "term_structure": term_structure,
        "surface_grid": surface_grid,
        "skew_arb_signal": skew_signal.to_dict() if skew_signal is not None else None,
        "tail_hedge_plan": tail_hedge.to_dict() if tail_hedge is not None else None,
        "backtest_summary": backtest.summary_dict() if backtest is not None else None,
        "lookahead_audit": lookahead_audit.to_dict() if lookahead_audit is not None else None,
        "safety_invariants": {
            "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE,
            "max_funding_alloc_frac": MAX_FUNDING_ALLOC_FRAC,
            "no_mid_fills": True,
            "zero_network_io": True,
            "zero_principal_borrowing": True,
        },
    }

    clean_payload = _sanitize_json(payload)
    clean_payload["payload_sha256"] = _canonical_sha256(clean_payload)
    # Final strict RFC-8259 round-trip validation (rejects NaN / Infinity)
    json.dumps(clean_payload, allow_nan=False)
    return clean_payload


# ===========================================================================
# Wave 33-C opt-in infrastructure overlay (Lane A: offline, advisory, PAPER_SHADOW_ONLY)
# ---------------------------------------------------------------------------
# Nothing below places, signs, routes or cancels an order, and nothing here is imported by the live
# money path. The helper is opt-in (no existing function in this module changed), self-contained
# (stdlib only, zero `apex.live.*` import) and fail-closed: a missing (under `strict`), stale,
# future-dated, non-finite or `bool` telemetry block blocks risk-ADDING requests. `reduce_only`,
# `HALT`, `FLATTEN` and the other exit actions bypass every gate unconditionally. Rates, fees and bp
# thresholds are exact `Decimal`; see the helper docstring for the module-specific telemetry blocks.
# ===========================================================================
from decimal import Decimal as _W33_N, InvalidOperation as _W33InvalidOp  # noqa: E402

WAVE33_OVERLAY_SCHEMA = "apex.wave33c.vol_surface_tail_hedge.v1"
WAVE33_OVERLAY_EXECUTION_MODE = "PAPER_SHADOW_ONLY"
WAVE33_OVERLAY_LIVE_ORDER_CAPABLE = False

_W33_ZERO = _W33_N("0")
_W33_ONE = _W33_N("1")
_W33_HUNDRED = _W33_N("100")
_W33_MAX_AGE_MS = 3_600_000
_W33_MAX_TS_MS = 253_402_300_799_999  # 9999-12-31T23:59:59.999Z
_W33_MAX_ABS = _W33_N("1e15")  # bound on any parsed number: keeps later arithmetic from overflowing
_W33_EXIT_ACTIONS = frozenset({"HALT", "FLATTEN", "REDUCE_ONLY", "REDUCE", "CLOSE", "EXIT"})


def _w33_val(value):
    """Strict finite `Decimal` or None: `bool`, None, NaN, +/-Inf and non-numeric input all fail closed."""
    if value is None or isinstance(value, bool):
        return None
    try:
        if isinstance(value, _W33_N):
            out = value
        elif isinstance(value, int):
            out = _W33_N(value)
        elif isinstance(value, float):
            out = _W33_N(repr(value))
        elif isinstance(value, str):
            text = value.strip()
            if not text or len(text) > 64:
                return None
            out = _W33_N(text)
        else:
            return None
    except (_W33InvalidOp, ValueError):
        return None
    return out if out.is_finite() and out.copy_abs() <= _W33_MAX_ABS else None


def _w33_get(obj, key, default=None):
    """Read `key` from a mapping, or the attribute of that name from an object; never raises."""
    getter = getattr(obj, "get", None)
    if callable(getter):
        try:
            return getter(key, default)
        except (TypeError, ValueError):
            return default
    return getattr(obj, key, default)


def _w33_is_map(obj):
    return callable(getattr(obj, "get", None)) and callable(getattr(obj, "keys", None))


def _w33_ts(value):
    """Strict integer epoch-ms or None (no `bool`, no floats, bounded)."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if 0 <= value <= _W33_MAX_TS_MS else None


def _w33_check_age(max_age_ms):
    if isinstance(max_age_ms, bool) or not isinstance(max_age_ms, int) or max_age_ms <= 0:
        raise ValueError("max_age_ms must be a positive int (milliseconds)")
    return max_age_ms


def _w33_block(ctx, name, now_ms, max_age_ms, strict, reasons):
    """The named telemetry block when present and fresh. A stale / future-dated / un-stamped block is a
    fail-closed reason; a missing one is a reason only under `strict`."""
    block = _w33_get(ctx, name)
    tag = name.upper()
    if block is None:
        if strict:
            reasons.append("W33_MISSING_" + tag)
        return None
    ts = _w33_ts(_w33_get(block, "ts_ms")) if _w33_is_map(block) else None
    if ts is None or now_ms is None or ts > now_ms or now_ms - ts > max_age_ms:
        reasons.append("W33_STALE_OR_INVALID_" + tag)
        return None
    return block


def _w33_risk_reducing(ctx):
    """True for `reduce_only=True` (a strict bool) or an exit action: such requests are never gated."""
    if _w33_get(ctx, "reduce_only") is True:
        return True
    action = _w33_get(ctx, "action")
    return isinstance(action, str) and action.strip().upper() in _W33_EXIT_ACTIONS


def _w33_symbol(signal, ctx):
    for src in (ctx, signal):
        for key in ("symbol", "pair"):
            value = _w33_get(src, key)
            if isinstance(value, str) and value.strip():
                return value.strip().upper()
    return None


def _w33_safety_vetoes(ctx, symbol, now_ms, max_age_ms, strict):
    """O4 manipulation-radar self-defence (no hold in an attacked market), Drift hard-block and the
    Kamino 0 bp flash-fee refusal. Returns fail-closed reasons for a risk-adding request."""
    reasons = []
    if strict and symbol is None:
        reasons.append("W33_MISSING_SYMBOL")
    o4 = _w33_block(ctx, "o4", now_ms, max_age_ms, strict, reasons)
    if o4 is not None:
        symbols = _w33_get(o4, "symbols")
        if not isinstance(symbols, (list, tuple, set, frozenset)) or not all(isinstance(s, str) for s in symbols):
            reasons.append("W33_INVALID_O4")
        elif symbol is not None and symbol in {s.strip().upper() for s in symbols}:
            reasons.append("W33_O4_APEX_SELF_DEFENCE_NO_HOLD")
    for key in ("venue", "flash_lender"):
        name = _w33_get(ctx, key)
        if isinstance(name, str) and "drift" in name.strip().lower():
            reasons.append("W33_DRIFT_PROTOCOL_HARD_BLOCKED")
            break
    lender = _w33_get(ctx, "flash_lender")
    if isinstance(lender, str) and "kamino" in lender.strip().lower():
        fee = _w33_val(_w33_get(ctx, "flash_fee_bp"))
        if fee is None or fee < _W33_ONE:
            reasons.append("W33_KAMINO_ZERO_BP_REFUSED")
    return reasons


def _w33_result(module, symbol, risk_reducing, reasons, multiplier, components, **extra):
    """Uniform decision record. Any reason blocks a risk-adding request (size 0); risk reductions pass at 1."""
    reasons = () if risk_reducing else tuple(dict.fromkeys(reasons))
    allowed = not reasons
    if risk_reducing:
        size = _W33_ONE
    elif not allowed:
        size = _W33_ZERO
    else:
        size = min(max(multiplier, _W33_ZERO), _W33_ONE)
    out = {
        "schema": WAVE33_OVERLAY_SCHEMA,
        "module": module,
        "execution_mode": WAVE33_OVERLAY_EXECUTION_MODE,
        "live_order_capable": WAVE33_OVERLAY_LIVE_ORDER_CAPABLE,
        "symbol": symbol,
        "risk_reducing": risk_reducing,
        "allowed": allowed,
        "size_multiplier": size,
        "reasons": reasons,
        "components": components,
    }
    out.update(extra)
    return out

_W33_BOX_TIERS = (
    (_W33_N("130"), _W33_N("0.25"), "CRISIS"),
    (_W33_N("100"), _W33_N("0.50"), "STRESS"),
    (_W33_N("60"), _W33_N("0.75"), "ELEVATED"),
)
_W33_BOX_NO_FINANCE_BP = _W33_N("100")


def _w33_box(ctx, now_ms, max_age_ms, strict, reasons, require_european=False):
    """R2 box-stress throttle (`box_stress` block) -> (multiplier, stress_bp, tier, financing_allowed).
    stress = (box rate - T-bill rate) in bp: >= 60 -> 0.75x, >= 100 -> 0.50x (no new box financing),
    >= 130 -> 0.25x. A block that names a non-European exercise style, or omits it when
    `require_european`, is refused; a malformed one yields a zero multiplier."""
    block = _w33_block(ctx, "box_stress", now_ms, max_age_ms, strict, reasons)
    if block is None:
        return _W33_ONE, None, None, True
    style = _w33_get(block, "exercise_style")
    venue = _w33_get(block, "venue")
    if isinstance(venue, str) and "drift" in venue.strip().lower():
        reasons.append("W33_DRIFT_PROTOCOL_HARD_BLOCKED")
        return _W33_ZERO, None, None, False
    if (style is not None or require_european) and not (
        isinstance(style, str) and style.strip().upper() == "EUROPEAN"
    ):
        reasons.append("W33_BOX_NOT_EUROPEAN")
        return _W33_ZERO, None, None, False
    stress = _w33_val(_w33_get(block, "stress_bp"))
    if stress is None:
        rate = _w33_val(_w33_get(block, "box_rate_ann_pct"))
        bill = _w33_val(_w33_get(block, "tbill_rate_ann_pct"))
        stress = None if rate is None or bill is None else (rate - bill) * _W33_HUNDRED
    if stress is None:
        reasons.append("W33_INVALID_BOX_STRESS")
        return _W33_ZERO, None, None, False
    for floor, mult, tier in _W33_BOX_TIERS:
        if stress >= floor:
            return mult, stress, tier, stress < _W33_BOX_NO_FINANCE_BP
    return _W33_ONE, stress, "NORMAL", True

_W33_HEDGE_ESCALATION = {"CRISIS": _W33_N("2.0"), "STRESS": _W33_N("1.5"), "ELEVATED": _W33_N("1.25")}
_W33_ENTROPY_LOCK_BITS = _W33_N("0.90")  # a binary event this close to a coin flip cannot be priced
_W33_ENTROPY_LOCK_HOURS = _W33_N("24")


def _w33_binary_entropy_bits(p_yes):
    """Shannon entropy (bits) of a binary event with probability `p_yes` in (0, 1)."""
    p = float(p_yes)
    return -(p * math.log2(p) + (1.0 - p) * math.log2(1.0 - p))


def apply_wave33_infra_overlay(signal, context=None, *, strict=False, max_age_ms=_W33_MAX_AGE_MS):
    """Opt-in Wave 33 overlay for a `SkewArbSignal` (risk-adding) or `TailHedgePlan` (protective). Pure and
    advisory: returns a decision record (it never mutates `signal` and places nothing).

    `context` keys (optional; bad blocks fail closed, missing ones only under `strict`):
      * `box_stress`: R2 box stress, European exercise ONLY (an American / unstated style is refused). Risk-adding
        size is throttled 0.75x / 0.50x / 0.25x at 60 / 100 / 130 bp, and the tail-hedge budget escalates
        `hedge_escalation_multiplier` 1.25x / 1.5x / 2.0x (`deleverage_required` from 100 bp);
      * `event_entropy`: a pending binary macro / weather event (`p_yes` in (0, 1), `hours_to_resolution`). At
        >= 0.90 bit within 24 h the book cannot price the jump, so NEW risk-adding skew trades are locked; a
        protective tail hedge (`TailHedgePlan`, or `protective=True`) is not;
      * `o4`, `venue`, `flash_lender`, `flash_fee_bp`: O4 / Drift / Kamino 0 bp safety vetoes.
    `reduce_only=True` or an exit `action` (HALT, FLATTEN, ...) is never gated."""
    max_age_ms = _w33_check_age(max_age_ms)
    ctx = {} if context is None else context
    symbol = _w33_symbol(signal, ctx)
    if _w33_risk_reducing(ctx):
        return _w33_result("vol_surface_tail_hedge", symbol, True, (), _W33_ONE, {}, hedge_escalation_multiplier=_W33_ONE)
    now_ms = _w33_ts(_w33_get(ctx, "now_ms"))
    protective = type(signal).__name__ == "TailHedgePlan" or _w33_get(ctx, "protective") is True
    reasons = _w33_safety_vetoes(ctx, symbol, now_ms, max_age_ms, strict)
    box_mult, stress, tier, _financing = _w33_box(ctx, now_ms, max_age_ms, strict, reasons, require_european=True)
    escalation = _W33_HEDGE_ESCALATION.get(tier, _W33_ONE)
    comps = {"box_stress": {"stress_bp": stress, "tier": tier, "multiplier": box_mult}}
    locked = False
    entropy_bits = None
    event = _w33_block(ctx, "event_entropy", now_ms, max_age_ms, strict, reasons)
    if event is not None:
        p_yes = _w33_val(_w33_get(event, "p_yes"))
        hours = _w33_val(_w33_get(event, "hours_to_resolution"))
        if p_yes is None or not (_W33_ZERO < p_yes < _W33_ONE) or hours is None or hours < _W33_ZERO:
            reasons.append("W33_INVALID_EVENT_ENTROPY")
        else:
            entropy_bits = _W33_N(repr(round(_w33_binary_entropy_bits(p_yes), 6)))
            locked = entropy_bits >= _W33_ENTROPY_LOCK_BITS and hours <= _W33_ENTROPY_LOCK_HOURS
            comps["event_entropy"] = {"bits": entropy_bits, "hours_to_resolution": hours, "locked": locked}
            if locked and not protective:
                reasons.append("W33_EVENT_ENTROPY_LOCK")
    # a protective hedge is escalated by stress, never throttled by it
    size = _W33_ONE if protective else box_mult
    return _w33_result("vol_surface_tail_hedge", symbol, False, reasons, size, comps,
                       protective=protective, hedge_escalation_multiplier=escalation,
                       deleverage_required=stress is not None and stress >= _W33_BOX_NO_FINANCE_BP,
                       event_entropy_bits=entropy_bits, event_locked=locked)
