"""Institutional Options Volatility Surface (Arbitrage-Free SVI), Full 1st/2nd-Order Greeks
& Crypto Options Volatility / Tail-Hedging Engine.

Pure offline quantitative engine (Python stdlib + numpy + scipy only):
- Zero network calls, zero disk I/O, zero RNG, zero signing or exchange credentials.
- Strict JSON-safe outputs (finite Python primitives only; never NaN/Inf/numpy scalars).
- Implements the formal mathematical specification in
  ``docs/pending/OPTIONS_SVI_VOL_SURFACE_SPEC.md`` per ``docs/GROUND_TRUTH.md`` §0, §5, §6.

Modules & Capabilities
----------------------
1. Gatheral (2004) Raw SVI total implied variance parameterization ``w(k)`` over
   log-moneyness ``k = ln(K / F)``, with analytical Gatheral-Jacquier (2014) butterfly
   density ``g(k) >= 0``, Roger Lee (2004) wing-slope bound ``b * (1 + |rho|) <= 2``,
   and calendar-spread monotonicity ``w(k, T2) >= w(k, T1)``.
2. Deterministic two-stage bounded SVI calibration (Zeliade 2009 quasi-explicit global
   seeding + analytical-Jacobian TRF least-squares + conditional arbitrage-free projection).
3. Exact analytical Black-Scholes / Black-76 pricing and complete 1st & 2nd-order Greeks
   (``price``, ``delta``, ``gamma``, ``vega``, ``theta``, ``vanna``, ``volga``, ``charm``)
   for both linear USDC-margined contracts and Deribit inverse coin-margined contracts
   (``coin_delta = bs_delta - coin_price`` with exact inverse PnL convexity).
4. Surface dislocation metrics extractor: variance-interpolated ATM term structure
   (``IV_7d``, ``IV_30d``, ``IV_90d``, ``term_slope_90d_7d``), exact 25-delta Risk
   Reversal (``RR25``), 25-delta Butterfly (``BF25``), ATM skew slope & smile curvature,
   and static butterfly/calendar arbitrage violation auditing.
5. Carry-Book Crash-Tail Hedge Optimizer: deterministic Rockafellar-Uryasev Left-Tail CVaR
   linear program sizing multi-wing OTM crash puts under -30% / -40% / -50% crash scenarios
   within a strict annual premium/theta budget and Deribit-realistic execution friction.
6. Strictly causal vol-surface dislocation signal generator using ONLY slices ``<= t``
   with clock-domain staleness guards and static-arbitrage alerting.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import math
from typing import Any, Mapping, Sequence

import numpy as np
from scipy.optimize import brentq, least_squares, linprog
from scipy.special import ndtri

DAYS_PER_YEAR: float = 365.0
BP_PER_UNIT: float = 10_000.0
_SQRT_2: float = math.sqrt(2.0)
_INV_SQRT_2PI: float = 1.0 / math.sqrt(2.0 * math.pi)
_NEG_G_SENTINEL: float = -1.0e6

# Conservative Deribit-realistic execution friction (see docs/GROUND_TRUTH.md §1.2 & §6.2;
# Deribit options fee schedule is unverified for live trading and modeled conservatively here).
DERIBIT_FEE_UNDER_BP: float = 3.0
DERIBIT_FEE_PREM_CAP: float = 0.125
DERIBIT_OTM_HALF_SPREAD_PCT: float = 0.04
DERIBIT_MIN_TICK_FRAC: float = 1.0e-4  # 0.0001 BTC tick = 1 bp of spot

# Default verification log-moneyness grid spanning deep OTM wings and ATM.
DEFAULT_K_GRID_MIN: float = -1.5
DEFAULT_K_GRID_MAX: float = 1.5
DEFAULT_K_GRID_POINTS: int = 301

# Standard normal quantiles for exact 25-delta forward strikes.
_Z_25_CALL: float = float(ndtri(0.25))  # approx -0.67448975
_Z_25_PUT: float = float(ndtri(0.75))   # approx +0.67448975


# ---------------------------------------------------------------------------
# Internal Numerics & Validation Helpers
# ---------------------------------------------------------------------------


def _is_finite_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float, np.integer, np.floating))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _require_finite(value: Any, name: str) -> float:
    if not _is_finite_number(value):
        raise ValueError(f"{name} must be a finite real number, got {value!r}")
    return float(value)


def _require_positive(value: Any, name: str) -> float:
    val = _require_finite(value, name)
    if val <= 0.0:
        raise ValueError(f"{name} must be strictly positive, got {val!r}")
    return val


def _require_non_negative(value: Any, name: str) -> float:
    val = _require_finite(value, name)
    if val < 0.0:
        raise ValueError(f"{name} must be non-negative, got {val!r}")
    return val


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / _SQRT_2))


def _norm_pdf(x: float) -> float:
    return math.exp(-0.5 * x * x) * _INV_SQRT_2PI


def _to_json_safe(obj: Any) -> Any:
    """Recursively convert nested containers into strict JSON-safe Python primitives."""
    if obj is None or isinstance(obj, (bool, str)):
        return obj
    if isinstance(obj, (np.bool_,)):
        return bool(obj)
    if isinstance(obj, (int, np.integer)):
        return int(obj)
    if isinstance(obj, (float, np.floating)):
        val = float(obj)
        if not math.isfinite(val):
            raise ValueError(f"Non-finite float encountered in JSON serialization: {val!r}")
        return val
    if isinstance(obj, np.ndarray):
        return [_to_json_safe(item) for item in obj.tolist()]
    if isinstance(obj, Mapping):
        return {str(k): _to_json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_to_json_safe(item) for item in obj]
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        return _to_json_safe(obj.to_dict())
    raise TypeError(f"Unsupported type for JSON-safe output: {type(obj).__name__}")


def _coerce_k_grid(k_grid: Sequence[float] | np.ndarray) -> np.ndarray:
    arr = np.asarray(k_grid, dtype=np.float64)
    if arr.ndim != 1 or arr.size == 0:
        raise ValueError("k_grid must be a non-empty 1D sequence of finite log-moneyness values")
    if not np.all(np.isfinite(arr)):
        raise ValueError("k_grid contains non-finite values")
    return arr


# ---------------------------------------------------------------------------
# 1. Gatheral (2004) Raw SVI & Static No-Arbitrage Checks
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SVIParams:
    """Gatheral (2004) Raw SVI parameters for a single expiry slice.

    Total implied variance:
        w(k) = a + b * (rho * (k - m) + sqrt((k - m)^2 + sigma^2))
    where k = ln(K / F) is forward log-moneyness.

    Domain enforced here is the structural mathematical domain (b >= 0, |rho| < 1,
    sigma > 0). Butterfly no-arbitrage (w_min > 0, g(k) >= 0, b*(1 + |rho|) <= 2)
    is deliberately NOT blocked at construction so callers can pass arbitraged slices
    into ``check_butterfly_no_arb`` for verification and detection.
    """

    a: float
    b: float
    rho: float
    m: float
    sigma: float

    def __post_init__(self) -> None:
        a = _require_finite(self.a, "a")
        b = _require_non_negative(self.b, "b")
        rho = _require_finite(self.rho, "rho")
        m = _require_finite(self.m, "m")
        sigma = _require_positive(self.sigma, "sigma")
        if not (-1.0 < rho < 1.0):
            raise ValueError(f"rho must lie strictly in (-1, 1), got {rho!r}")
        object.__setattr__(self, "a", a)
        object.__setattr__(self, "b", b)
        object.__setattr__(self, "rho", rho)
        object.__setattr__(self, "m", m)
        object.__setattr__(self, "sigma", sigma)

    def analytic_min_total_variance(self) -> float:
        """Exact global minimum of w(k) over k in (-inf, +inf)."""
        return float(self.a + self.b * self.sigma * math.sqrt(max(0.0, 1.0 - self.rho * self.rho)))

    def lee_wing_slope(self) -> float:
        """Maximum asymptotic wing slope b * (1 + |rho|); Lee (2004) requires <= 2."""
        return float(self.b * (1.0 + abs(self.rho)))

    def to_dict(self) -> dict[str, float]:
        return {
            "a": float(self.a),
            "b": float(self.b),
            "rho": float(self.rho),
            "m": float(self.m),
            "sigma": float(self.sigma),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "SVIParams":
        return cls(
            a=float(data["a"]),
            b=float(data["b"]),
            rho=float(data["rho"]),
            m=float(data["m"]),
            sigma=float(data["sigma"]),
        )


def _as_svi_params(params: SVIParams | Mapping[str, Any]) -> SVIParams:
    if isinstance(params, SVIParams):
        return params
    if isinstance(params, Mapping):
        if "params" in params and isinstance(params["params"], Mapping):
            return SVIParams.from_dict(params["params"])
        return SVIParams.from_dict(params)
    raise TypeError(f"Expected SVIParams or mapping, got {type(params).__name__}")


def svi_total_variance(
    k: float | Sequence[float] | np.ndarray,
    params: SVIParams | Mapping[str, Any],
) -> float | np.ndarray:
    """Evaluate Raw SVI total implied variance w(k) = sigma_BS(k, T)^2 * T.

    Returns a Python ``float`` for scalar ``k`` and a ``np.ndarray`` (float64)
    for array-like ``k``.
    """
    p = _as_svi_params(params)
    if _is_finite_number(k):
        kf = float(k)
        delta = kf - p.m
        return float(p.a + p.b * (p.rho * delta + math.hypot(delta, p.sigma)))
    k_arr = np.asarray(k, dtype=np.float64)
    if not np.all(np.isfinite(k_arr)):
        raise ValueError("k contains non-finite values")
    delta = k_arr - p.m
    return p.a + p.b * (p.rho * delta + np.hypot(delta, p.sigma))


def svi_derivatives(
    k: Sequence[float] | np.ndarray,
    params: SVIParams | Mapping[str, Any],
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Return exact analytical (w(k), w'(k), w''(k)) arrays for Raw SVI."""
    p = _as_svi_params(params)
    k_arr = np.asarray(k, dtype=np.float64)
    delta = k_arr - p.m
    rad = np.hypot(delta, p.sigma)
    w = p.a + p.b * (p.rho * delta + rad)
    dw = p.b * (p.rho + delta / rad)
    d2w = (p.b * p.sigma * p.sigma) / (rad * rad * rad)
    return w, dw, d2w


def check_butterfly_no_arb(
    k_grid: Sequence[float] | np.ndarray,
    params: SVIParams | Mapping[str, Any],
    *,
    tol: float = 1.0e-9,
) -> dict[str, Any]:
    """Verify Gatheral-Jacquier (2014) butterfly no-arbitrage on a Raw SVI slice.

    Checks:
      1. Strictly positive total variance w(k) > 0 on k_grid and globally (w_min > 0).
      2. Gatheral-Jacquier risk-neutral density factor g(k) >= -tol on k_grid, where
           g(k) = (1 - k * w'(k) / (2 * w(k)))^2
                  - (w'(k)^2 / 4) * (1 / w(k) + 1 / 4)
                  + w''(k) / 2.
      3. Roger Lee (2004) asymptotic wing-slope bound b * (1 + |rho|) <= 2 + tol.

    Returns a strictly JSON-safe diagnostic dictionary.
    """
    p = _as_svi_params(params)
    k_arr = _coerce_k_grid(k_grid)
    tol_f = _require_non_negative(tol, "tol")

    w, dw, d2w = svi_derivatives(k_arr, p)
    pos_mask = w > 0.0

    g = np.full_like(k_arr, _NEG_G_SENTINEL, dtype=np.float64)
    if np.any(pos_mask):
        wp = w[pos_mask]
        kp = k_arr[pos_mask]
        dwp = dw[pos_mask]
        d2wp = d2w[pos_mask]
        term1 = (1.0 - (kp * dwp) / (2.0 * wp)) ** 2
        term2 = 0.25 * (dwp * dwp) * (1.0 / wp + 0.25)
        g[pos_mask] = term1 - term2 + 0.5 * d2wp

    min_w_idx = int(np.argmin(w))
    min_g_idx = int(np.argmin(g))
    min_w = float(w[min_w_idx])
    min_g = float(g[min_g_idx])
    analytic_min_w = p.analytic_min_total_variance()
    lee_slope = p.lee_wing_slope()
    lee_ok = bool(lee_slope <= 2.0 + tol_f)

    viol_mask = (~pos_mask) | (g < -tol_f)
    violation_ks = [float(x) for x in k_arr[viol_mask].tolist()]
    no_arb = bool(
        (not np.any(viol_mask))
        and (analytic_min_w > 0.0)
        and (min_w > 0.0)
        and (min_g >= -tol_f)
        and lee_ok
    )

    return _to_json_safe(
        {
            "no_arbitrage": no_arb,
            "min_g": min_g,
            "min_g_k": float(k_arr[min_g_idx]),
            "min_w": min_w,
            "min_w_k": float(k_arr[min_w_idx]),
            "analytic_min_w": analytic_min_w,
            "lee_wing_slope": lee_slope,
            "lee_wing_ok": lee_ok,
            "n_violations": int(np.sum(viol_mask)),
            "violation_ks": violation_ks,
        }
    )


def check_calendar_no_arb(
    k_grid: Sequence[float] | np.ndarray,
    params_short: SVIParams | Mapping[str, Any],
    params_long: SVIParams | Mapping[str, Any],
    *,
    tol: float = 1.0e-12,
) -> dict[str, Any]:
    """Verify calendar-spread total-variance monotonicity w(k, T2) >= w(k, T1).

    For zero-dividend underlying assets expressed in forward log-moneyness k = ln(K / F_T),
    absence of calendar arbitrage requires w_long(k) - w_short(k) >= -tol across k_grid.
    Also reports asymptotic wing non-crossing diagnostics.
    """
    p_short = _as_svi_params(params_short)
    p_long = _as_svi_params(params_long)
    k_arr = _coerce_k_grid(k_grid)
    tol_f = _require_non_negative(tol, "tol")

    w_short = np.asarray(svi_total_variance(k_arr, p_short), dtype=np.float64)
    w_long = np.asarray(svi_total_variance(k_arr, p_long), dtype=np.float64)
    diff = w_long - w_short

    min_idx = int(np.argmin(diff))
    min_diff = float(diff[min_idx])
    viol_mask = diff < -tol_f
    violation_ks = [float(x) for x in k_arr[viol_mask].tolist()]

    right_slope_diff = p_long.b * (1.0 + p_long.rho) - p_short.b * (1.0 + p_short.rho)
    left_slope_diff = p_long.b * (1.0 - p_long.rho) - p_short.b * (1.0 - p_short.rho)
    asymptotic_wings_ok = bool(right_slope_diff >= -tol_f and left_slope_diff >= -tol_f)

    return _to_json_safe(
        {
            "no_arbitrage": bool(not np.any(viol_mask)),
            "min_diff": min_diff,
            "min_diff_k": float(k_arr[min_idx]),
            "n_violations": int(np.sum(viol_mask)),
            "violation_ks": violation_ks,
            "right_wing_slope_diff": float(right_slope_diff),
            "left_wing_slope_diff": float(left_slope_diff),
            "asymptotic_wings_ok": asymptotic_wings_ok,
        }
    )


# ---------------------------------------------------------------------------
# 2. Deterministic Bounded Raw SVI Slice Calibration
# ---------------------------------------------------------------------------


def _theta_to_svi_params(theta: np.ndarray) -> SVIParams:
    """Convert internal optimizer vector (w_min, b, rho, m, sigma) to SVIParams."""
    w_min, b, rho, m, sigma = (float(x) for x in theta)
    s_rho = math.sqrt(max(1.0e-15, 1.0 - rho * rho))
    a = w_min - b * sigma * s_rho
    return SVIParams(a=a, b=b, rho=rho, m=m, sigma=sigma)


def _zeliade_grid_seeds(
    k: np.ndarray,
    w_mkt: np.ndarray,
    iv_mkt: np.ndarray,
    sqrt_weights: np.ndarray,
    tte_years: float,
    m_lo: float,
    m_hi: float,
    w_min_ub: float,
) -> list[np.ndarray]:
    """Deterministic Zeliade (2009) quasi-explicit 2D grid search over (m, sigma).

    For fixed (m, sigma), w(k) = a + c * sqrt((k-m)^2 + sigma^2) + d * (k-m) is
    linear in (a, c, d), yielding globally accurate starting points with zero RNG.
    """
    m_grid = np.linspace(float(np.min(k)) - 0.15, float(np.max(k)) + 0.15, 11)
    sigma_grid = (0.02, 0.05, 0.10, 0.20, 0.40, 0.80)
    w_floor = max(1.0e-8, 1.0e-4 * float(np.min(w_mkt)))

    scored: list[tuple[float, np.ndarray]] = []
    ones = np.ones_like(k)

    for m_val in m_grid:
        m_clamped = float(np.clip(m_val, m_lo, m_hi))
        delta = k - m_clamped
        for sig_val in sigma_grid:
            rad = np.hypot(delta, sig_val)
            design = np.column_stack((ones, rad, delta))
            weighted_x = design * sqrt_weights[:, None]
            weighted_y = w_mkt * sqrt_weights
            coef, _, _, _ = np.linalg.lstsq(weighted_x, weighted_y, rcond=None)
            a_hat, c_hat, d_hat = float(coef[0]), float(coef[1]), float(coef[2])

            b0 = float(np.clip(c_hat, 1.0e-5, 1.99))
            rho0 = float(np.clip(d_hat / max(b0, 1.0e-8), -0.98, 0.98))
            if b0 * (1.0 + abs(rho0)) > 1.98:
                b0 = 1.98 / (1.0 + abs(rho0))
            s_rho = math.sqrt(max(1.0e-12, 1.0 - rho0 * rho0))
            w_min0 = float(np.clip(a_hat + b0 * sig_val * s_rho, w_floor, w_min_ub))

            w_pred = w_min0 + b0 * (rho0 * delta + rad - sig_val * s_rho)
            iv_pred = np.sqrt(np.maximum(w_pred, 1.0e-12) / tte_years)
            resid = sqrt_weights * (iv_pred - iv_mkt)
            loss = float(np.dot(resid, resid))
            theta = np.array([w_min0, b0, rho0, m_clamped, sig_val], dtype=np.float64)
            scored.append((loss, theta))

    scored.sort(key=lambda item: item[0])

    # Keep top 3 distinct seeds plus a flat ATM-variance baseline seed.
    selected: list[np.ndarray] = []
    for _, cand in scored:
        if all(float(np.linalg.norm(cand - prev)) > 0.05 for prev in selected):
            selected.append(cand)
        if len(selected) >= 3:
            break

    w_atm_seed = float(np.clip(np.median(w_mkt), w_floor, w_min_ub))
    atm_seed = np.array([w_atm_seed, 0.05, -0.1, 0.0, 0.15], dtype=np.float64)
    atm_seed[3] = float(np.clip(atm_seed[3], m_lo, m_hi))
    selected.append(atm_seed)
    return selected


def calibrate_svi_slice(
    strikes: Sequence[float] | np.ndarray,
    forward: float,
    tte_years: float,
    market_ivs: Sequence[float] | np.ndarray,
    weights: Sequence[float] | np.ndarray | None = None,
) -> dict[str, Any]:
    """Deterministically calibrate Raw SVI parameters to an options expiry slice.

    Uses a two-stage bounded SciPy trust-region reflective solver seeded by a
    deterministic Zeliade (2009) quasi-explicit grid search and analytical Jacobian.
    If the unconstrained-butterfly fit exhibits any butterfly or Roger Lee wing-slope
    violation on an extended dense verification grid, Stage 2 solves a smoothly
    penalized refinement to project onto the arbitrage-free SVI manifold.

    Returns a strictly JSON-safe dictionary containing calibrated ``params``,
    ``rmse_iv``, ``rmse_total_var``, ``max_err_bp`` (in basis points of IV,
    1 bp = 1e-4), and explicit no-arbitrage diagnostics.
    """
    fwd = _require_positive(forward, "forward")
    tte = _require_positive(tte_years, "tte_years")

    k_strikes = np.asarray(strikes, dtype=np.float64)
    iv_mkt = np.asarray(market_ivs, dtype=np.float64)
    if k_strikes.ndim != 1 or iv_mkt.ndim != 1 or k_strikes.size != iv_mkt.size:
        raise ValueError("strikes and market_ivs must be 1D sequences of equal length")
    if k_strikes.size < 5:
        raise ValueError(f"At least 5 strikes are required for 5-parameter SVI calibration, got {k_strikes.size}")
    if not (np.all(np.isfinite(k_strikes)) and np.all(k_strikes > 0.0)):
        raise ValueError("All strikes must be strictly positive and finite")
    if not (np.all(np.isfinite(iv_mkt)) and np.all(iv_mkt > 0.0)):
        raise ValueError("All market_ivs must be strictly positive and finite")

    if weights is None:
        w_arr = np.ones_like(iv_mkt, dtype=np.float64)
    else:
        w_arr = np.asarray(weights, dtype=np.float64)
        if w_arr.ndim != 1 or w_arr.size != iv_mkt.size:
            raise ValueError("weights must be a 1D sequence matching strikes length")
        if not (np.all(np.isfinite(w_arr)) and np.all(w_arr >= 0.0)):
            raise ValueError("weights must be non-negative and finite")
        if float(np.sum(w_arr)) <= 0.0:
            raise ValueError("weights must have a strictly positive sum")

    # Normalize weights to sum to N so residual scaling is well-conditioned.
    w_norm = w_arr * (float(w_arr.size) / float(np.sum(w_arr)))
    sqrt_w = np.sqrt(w_norm)

    k = np.log(k_strikes / fwd)
    w_mkt = (iv_mkt * iv_mkt) * tte

    m_lo = float(np.min(k)) - 1.5
    m_hi = float(np.max(k)) + 1.5
    w_min_ub = max(1.0, float(np.max(w_mkt)) * 5.0)
    lb = np.array([1.0e-8, 0.0, -0.999, m_lo, 1.0e-4], dtype=np.float64)
    ub = np.array([w_min_ub, 2.0, 0.999, m_hi, 5.0], dtype=np.float64)

    def _residuals_iv(theta: np.ndarray) -> np.ndarray:
        w_min, b, rho, m, sig = theta
        s_rho = math.sqrt(max(1.0e-15, 1.0 - rho * rho))
        delta = k - m
        rad = np.hypot(delta, sig)
        w_pred = w_min + b * (rho * delta + rad - sig * s_rho)
        iv_pred = np.sqrt(np.maximum(w_pred, 1.0e-14) / tte)
        return sqrt_w * (iv_pred - iv_mkt)

    def _jacobian_iv(theta: np.ndarray) -> np.ndarray:
        w_min, b, rho, m, sig = theta
        s_rho = math.sqrt(max(1.0e-15, 1.0 - rho * rho))
        delta = k - m
        rad = np.hypot(delta, sig)
        w_pred = np.maximum(w_min + b * (rho * delta + rad - sig * s_rho), 1.0e-14)
        iv_pred = np.sqrt(w_pred / tte)
        scale = sqrt_w / (2.0 * tte * iv_pred)

        jac = np.empty((k.size, 5), dtype=np.float64)
        jac[:, 0] = scale
        jac[:, 1] = scale * (rho * delta + rad - sig * s_rho)
        jac[:, 2] = scale * (b * (delta + (sig * rho) / s_rho))
        jac[:, 3] = scale * (-b * (rho + delta / rad))
        jac[:, 4] = scale * (b * (sig / rad - s_rho))
        return jac

    seeds = _zeliade_grid_seeds(k, w_mkt, iv_mkt, sqrt_w, tte, m_lo, m_hi, w_min_ub)

    best_res = None
    best_cost = math.inf
    for x0 in seeds:
        x0_clipped = np.clip(x0, lb + 1.0e-10, ub - 1.0e-10)
        res = least_squares(
            _residuals_iv,
            x0_clipped,
            jac=_jacobian_iv,
            bounds=(lb, ub),
            method="trf",
            ftol=1.0e-13,
            xtol=1.0e-13,
            gtol=1.0e-13,
            max_nfev=2000,
        )
        if res.cost < best_cost:
            best_cost = float(res.cost)
            best_res = res

    assert best_res is not None
    params = _theta_to_svi_params(best_res.x)
    converged = bool(best_res.success)

    # Dense extended grid covering both observed strikes and far wings for static arb check.
    k_check_lo = min(DEFAULT_K_GRID_MIN, float(np.min(k)) - 0.5)
    k_check_hi = max(DEFAULT_K_GRID_MAX, float(np.max(k)) + 0.5)
    k_check = np.linspace(k_check_lo, k_check_hi, 401)
    bfly = check_butterfly_no_arb(k_check, params)

    # Stage 2: conditional arbitrage-free projection if Stage 1 produced any butterfly violation.
    if not bfly["no_arbitrage"]:
        k_pen = np.linspace(k_check_lo, k_check_hi, 121)

        def _penalized_residuals(theta: np.ndarray) -> np.ndarray:
            iv_res = _residuals_iv(theta)
            w_min, b, rho, m, sig = theta
            s_rho = math.sqrt(max(1.0e-15, 1.0 - rho * rho))
            delta = k_pen - m
            rad = np.hypot(delta, sig)
            w_p = w_min + b * (rho * delta + rad - sig * s_rho)
            dw_p = b * (rho + delta / rad)
            d2w_p = (b * sig * sig) / (rad * rad * rad)
            w_safe = np.maximum(w_p, 1.0e-12)
            g_p = (1.0 - (k_pen * dw_p) / (2.0 * w_safe)) ** 2 - 0.25 * (dw_p * dw_p) * (
                1.0 / w_safe + 0.25
            ) + 0.5 * d2w_p

            g_pen = 50.0 * np.maximum(0.0, 1.0e-4 - g_p)
            lee_pen = np.array([100.0 * max(0.0, b * (1.0 + abs(rho)) - 1.99)], dtype=np.float64)
            return np.concatenate((iv_res, g_pen, lee_pen))

        safe_seeds = [best_res.x]
        # Include a guaranteed arbitrage-free flat-variance fallback seed.
        w_med = float(np.clip(np.median(w_mkt), 1.0e-6, w_min_ub))
        safe_seeds.append(np.array([w_med, 0.01, 0.0, float(np.clip(0.0, m_lo, m_hi)), 0.25], dtype=np.float64))

        best_safe_params = params
        best_safe_bfly = bfly
        best_safe_iv_err = math.inf
        best_safe_conv = converged

        for sx0 in safe_seeds:
            sx0_c = np.clip(sx0, lb + 1.0e-10, ub - 1.0e-10)
            sres = least_squares(
                _penalized_residuals,
                sx0_c,
                bounds=(lb, ub),
                method="trf",
                ftol=1.0e-11,
                xtol=1.0e-11,
                gtol=1.0e-11,
                max_nfev=2500,
            )
            cand_params = _theta_to_svi_params(sres.x)
            cand_bfly = check_butterfly_no_arb(k_check, cand_params)
            cand_iv_err = float(np.linalg.norm(_residuals_iv(sres.x)))
            if cand_bfly["no_arbitrage"] and (
                (not best_safe_bfly["no_arbitrage"]) or (cand_iv_err < best_safe_iv_err)
            ):
                best_safe_params = cand_params
                best_safe_bfly = cand_bfly
                best_safe_iv_err = cand_iv_err
                best_safe_conv = bool(sres.success)

        params = best_safe_params
        bfly = best_safe_bfly
        converged = best_safe_conv

    w_fit = np.asarray(svi_total_variance(k, params), dtype=np.float64)
    iv_fit = np.sqrt(np.maximum(w_fit, 0.0) / tte)
    iv_err = iv_fit - iv_mkt
    w_err = w_fit - w_mkt

    rmse_iv = float(np.sqrt(np.mean(iv_err * iv_err)))
    rmse_total_var = float(np.sqrt(np.mean(w_err * w_err)))
    max_err_bp = float(np.max(np.abs(iv_err)) * BP_PER_UNIT)

    return _to_json_safe(
        {
            "params": params.to_dict(),
            "forward": fwd,
            "tte_years": tte,
            "n_points": int(k.size),
            "rmse_iv": rmse_iv,
            "rmse_total_var": rmse_total_var,
            "max_err_bp": max_err_bp,
            "butterfly_no_arb": bool(bfly["no_arbitrage"]),
            "min_g": float(bfly["min_g"]),
            "min_total_var": float(bfly["min_w"]),
            "lee_wing_ok": bool(bfly["lee_wing_ok"]),
            "converged": converged,
            "log_moneyness": k.tolist(),
            "market_ivs": iv_mkt.tolist(),
            "fitted_ivs": iv_fit.tolist(),
        }
    )


# ---------------------------------------------------------------------------
# 3. Full Analytical Black-Scholes / Black-76 Pricing & 1st/2nd-Order Greeks
# ---------------------------------------------------------------------------


def bs_full_greeks(
    spot: float,
    strike: float,
    tte_years: float,
    iv: float,
    is_call: bool = True,
    rate: float = 0.0,
    inverse_coin_margined: bool = False,
) -> dict[str, Any]:
    """Exact analytical Black-Scholes / Black-76 pricing and all 7 1st/2nd-order Greeks.

    When ``rate == 0.0``, Black-Scholes (spot S) and Black-76 (forward F = S) are
    algebraically identical. For general ``rate`` with zero dividend yield,
    ``F = S * exp(r * T)``.

    Greeks returned (all exact partial derivatives):
      - Linear USDC mode (``inverse_coin_margined=False``):
          price  = V_USD
          delta  = dV_USD / dS
          gamma  = d^2 V_USD / dS^2 = d(delta) / dS
          vega   = dV_USD / d(iv)          (per 1.00 = 100 vol points)
          theta  = dV_USD / dt = -dV_USD / dT  (per year)
          vanna  = d^2 V_USD / (dS d(iv)) = d(delta) / d(iv)
          volga  = d^2 V_USD / d(iv)^2    = d(vega) / d(iv)
          charm  = -d(delta) / dT         = d(theta) / dS  (per year)
      - Deribit Inverse Coin-Margined mode (``inverse_coin_margined=True``):
          price  = V_coin = V_USD / S      (in coins)
          delta  = coin_delta = bs_delta - V_coin = S * dV_coin / dS
          gamma  = d(coin_delta) / dS = bs_gamma - coin_delta / S
          vega   = dV_coin / d(iv) = bs_vega / S
          theta  = -dV_coin / dT   = bs_theta / S
          vanna  = d(coin_delta) / d(iv) = bs_vanna - vega_coin
          volga  = d(vega_coin) / d(iv)  = bs_volga / S
          charm  = -d(coin_delta) / dT   = bs_charm - theta_coin

    Diagnostic fields ``price_usd``, ``price_coin``, ``bs_delta``, and ``coin_delta``
    are always populated for auditability.
    """
    s = _require_positive(spot, "spot")
    k = _require_positive(strike, "strike")
    t = _require_non_negative(tte_years, "tte_years")
    sig = _require_positive(iv, "iv")
    r = _require_finite(rate, "rate")
    call = bool(is_call)
    inv = bool(inverse_coin_margined)

    if t == 0.0:
        if call:
            price_usd = max(0.0, s - k)
            bs_delta = 1.0 if s > k else (0.5 if s == k else 0.0)
        else:
            price_usd = max(0.0, k - s)
            bs_delta = -1.0 if s < k else (-0.5 if s == k else 0.0)
        price_coin = price_usd / s
        coin_delta = bs_delta - price_coin
        return _to_json_safe(
            {
                "price": price_coin if inv else price_usd,
                "delta": coin_delta if inv else bs_delta,
                "gamma": 0.0,
                "vega": 0.0,
                "theta": 0.0,
                "vanna": 0.0,
                "volga": 0.0,
                "charm": 0.0,
                "price_usd": price_usd,
                "price_coin": price_coin,
                "bs_delta": bs_delta,
                "coin_delta": coin_delta,
                "d1": 0.0,
                "d2": 0.0,
                "is_call": call,
                "inverse_coin_margined": inv,
            }
        )

    sqt = math.sqrt(t)
    vol_sqt = sig * sqt
    d1 = (math.log(s / k) + (r + 0.5 * sig * sig) * t) / vol_sqt
    d2 = d1 - vol_sqt
    disc = math.exp(-r * t)
    pdf1 = _norm_pdf(d1)

    if call:
        nd1 = _norm_cdf(d1)
        nd2 = _norm_cdf(d2)
        price_usd = max(0.0, s * nd1 - k * disc * nd2)
        bs_delta = nd1
        bs_theta = -(s * pdf1 * sig) / (2.0 * sqt) - r * k * disc * nd2
    else:
        n_neg_d1 = _norm_cdf(-d1)
        n_neg_d2 = _norm_cdf(-d2)
        price_usd = max(0.0, k * disc * n_neg_d2 - s * n_neg_d1)
        bs_delta = -n_neg_d1
        bs_theta = -(s * pdf1 * sig) / (2.0 * sqt) + r * k * disc * n_neg_d2

    bs_gamma = pdf1 / (s * vol_sqt)
    bs_vega = s * pdf1 * sqt
    bs_vanna = -pdf1 * (d2 / sig)
    bs_volga = bs_vega * (d1 * d2 / sig)
    bs_charm = -pdf1 * (2.0 * r * t - d2 * vol_sqt) / (2.0 * t * vol_sqt)

    price_coin = price_usd / s
    coin_delta = bs_delta - price_coin

    if inv:
        price_out = price_coin
        delta_out = coin_delta
        gamma_out = bs_gamma - coin_delta / s
        vega_out = bs_vega / s
        theta_out = bs_theta / s
        vanna_out = bs_vanna - vega_out
        volga_out = bs_volga / s
        charm_out = bs_charm - theta_out
    else:
        price_out = price_usd
        delta_out = bs_delta
        gamma_out = bs_gamma
        vega_out = bs_vega
        theta_out = bs_theta
        vanna_out = bs_vanna
        volga_out = bs_volga
        charm_out = bs_charm

    return _to_json_safe(
        {
            "price": price_out,
            "delta": delta_out,
            "gamma": gamma_out,
            "vega": vega_out,
            "theta": theta_out,
            "vanna": vanna_out,
            "volga": volga_out,
            "charm": charm_out,
            "price_usd": price_usd,
            "price_coin": price_coin,
            "bs_delta": bs_delta,
            "coin_delta": coin_delta,
            "d1": d1,
            "d2": d2,
            "is_call": call,
            "inverse_coin_margined": inv,
        }
    )


# ---------------------------------------------------------------------------
# 4. Volatility Surface Dislocation Metrics Extractor
# ---------------------------------------------------------------------------


def _coerce_slice_to_svi(tte_years: float, slice_obj: Any) -> SVIParams:
    if isinstance(slice_obj, SVIParams):
        return slice_obj
    if isinstance(slice_obj, Mapping):
        if "params" in slice_obj and isinstance(slice_obj["params"], Mapping):
            return SVIParams.from_dict(slice_obj["params"])
        if all(key in slice_obj for key in ("a", "b", "rho", "m", "sigma")):
            return SVIParams.from_dict(slice_obj)
        if all(key in slice_obj for key in ("strikes", "forward", "market_ivs")):
            cal = calibrate_svi_slice(
                strikes=slice_obj["strikes"],
                forward=float(slice_obj["forward"]),
                tte_years=tte_years,
                market_ivs=slice_obj["market_ivs"],
                weights=slice_obj.get("weights"),
            )
            return SVIParams.from_dict(cal["params"])
    raise TypeError(
        "Each slice must be SVIParams, an SVI parameter dict, a calibrate_svi_slice result, "
        "or a raw quote dict with {'strikes', 'forward', 'market_ivs'}"
    )


def _solve_log_moneyness_for_d1(params: SVIParams, target_d1: float) -> float:
    """Deterministically solve d1(k) = -k/sqrt(w(k)) + 0.5*sqrt(w(k)) = target_d1 on an SVI slice."""

    def _d1_minus_target(kf: float) -> float:
        w_val = float(svi_total_variance(kf, params))
        if w_val <= 1.0e-14:
            # Degenerate/arbitraged negative-variance guard: preserve large-k sign.
            return (1.0e6 if kf <= 0.0 else -1.0e6) - target_d1
        sqw = math.sqrt(w_val)
        return (-kf / sqw + 0.5 * sqw) - target_d1

    # Dynamically expand a symmetric bracket and scan for sign change near ATM first.
    for span in (0.75, 1.5, 3.0, 6.0, 12.0, 24.0):
        grid = np.linspace(-span, span, 97)
        vals = [_d1_minus_target(float(x)) for x in grid]
        # Prefer the crossing closest to ATM (k = 0).
        best_bracket: tuple[float, float] | None = None
        best_mid = math.inf
        for i in range(len(grid) - 1):
            v0, v1 = vals[i], vals[i + 1]
            if v0 == 0.0:
                return float(grid[i])
            if v0 * v1 <= 0.0:
                mid = abs(0.5 * (float(grid[i]) + float(grid[i + 1])))
                if mid < best_mid:
                    best_mid = mid
                    best_bracket = (float(grid[i]), float(grid[i + 1]))
        if best_bracket is not None:
            return float(brentq(_d1_minus_target, best_bracket[0], best_bracket[1], xtol=1.0e-12, rtol=1.0e-12))

    # Fallback approximation if slice is severely arbitraged/degenerate.
    w0 = max(1.0e-8, float(svi_total_variance(0.0, params)))
    sqw0 = math.sqrt(w0)
    return float(0.5 * w0 - target_d1 * sqw0)


def _interp_variance_iv(ttes: list[float], w_atms: list[float], target_tte: float) -> float:
    """Total-variance linear interpolation in T (preserves calendar monotonicity)."""
    if len(ttes) == 1 or target_tte <= ttes[0]:
        return math.sqrt(max(0.0, w_atms[0]) / ttes[0])
    if target_tte >= ttes[-1]:
        return math.sqrt(max(0.0, w_atms[-1]) / ttes[-1])
    for i in range(len(ttes) - 1):
        t0, t1 = ttes[i], ttes[i + 1]
        if t0 <= target_tte <= t1:
            alpha = (target_tte - t0) / (t1 - t0)
            w_interp = (1.0 - alpha) * w_atms[i] + alpha * w_atms[i + 1]
            return math.sqrt(max(0.0, w_interp) / target_tte)
    return math.sqrt(max(0.0, w_atms[-1]) / ttes[-1])


def _interp_scalar_by_tte(ttes: list[float], values: list[float], target_tte: float) -> float:
    if len(ttes) == 1 or target_tte <= ttes[0]:
        return float(values[0])
    if target_tte >= ttes[-1]:
        return float(values[-1])
    for i in range(len(ttes) - 1):
        t0, t1 = ttes[i], ttes[i + 1]
        if t0 <= target_tte <= t1:
            alpha = (target_tte - t0) / (t1 - t0)
            return float((1.0 - alpha) * values[i] + alpha * values[i + 1])
    return float(values[-1])


def extract_surface_metrics(
    slices_by_tte: Mapping[float, Any],
    *,
    k_grid: Sequence[float] | np.ndarray | None = None,
) -> dict[str, Any]:
    """Extract institutional vol-surface metrics and static-arbitrage diagnostics.

    Parameters
    ----------
    slices_by_tte:
        Mapping ``{tte_years: slice_spec}`` where each ``slice_spec`` is an
        ``SVIParams``, an SVI parameter dict, a ``calibrate_svi_slice`` output dict,
        or a raw market-quote dict ``{'strikes', 'forward', 'market_ivs'}``.
    k_grid:
        Optional log-moneyness grid for static butterfly and calendar checks.
        Defaults to ``linspace(-1.5, 1.5, 301)``.
    """
    if not isinstance(slices_by_tte, Mapping) or len(slices_by_tte) == 0:
        raise ValueError("slices_by_tte must be a non-empty mapping of {tte_years: slice}")

    grid = (
        np.linspace(DEFAULT_K_GRID_MIN, DEFAULT_K_GRID_MAX, DEFAULT_K_GRID_POINTS)
        if k_grid is None
        else _coerce_k_grid(k_grid)
    )

    parsed: list[tuple[float, SVIParams]] = []
    for raw_tte, raw_slice in slices_by_tte.items():
        tte = _require_positive(raw_tte, "tte_years")
        parsed.append((tte, _coerce_slice_to_svi(tte, raw_slice)))
    parsed.sort(key=lambda pair: pair[0])

    # Guard against duplicate tenors after float conversion.
    for i in range(len(parsed) - 1):
        if parsed[i + 1][0] <= parsed[i][0]:
            raise ValueError(f"Duplicate or non-increasing tte_years detected: {parsed[i][0]!r}")

    ttes: list[float] = []
    w_atms: list[float] = []
    atm_ivs: list[float] = []
    rr25s: list[float] = []
    bf25s: list[float] = []
    skew_slopes: list[float] = []
    curvatures: list[float] = []
    per_slice: list[dict[str, Any]] = []
    butterfly_violations: list[dict[str, Any]] = []
    calendar_violations: list[dict[str, Any]] = []

    zero_k = np.array([0.0], dtype=np.float64)

    for tte, params in parsed:
        w0_arr, dw0_arr, d2w0_arr = svi_derivatives(zero_k, params)
        w0 = float(w0_arr[0])
        dw0 = float(dw0_arr[0])
        d2w0 = float(d2w0_arr[0])

        atm_iv = math.sqrt(max(0.0, w0) / tte)
        if w0 > 1.0e-14 and atm_iv > 1.0e-12:
            atm_skew_slope = dw0 / (2.0 * tte * atm_iv)
            smile_curvature = (2.0 * w0 * d2w0 - dw0 * dw0) / (4.0 * math.sqrt(tte) * (w0 ** 1.5))
        else:
            atm_skew_slope = 0.0
            smile_curvature = 0.0

        k_25c = _solve_log_moneyness_for_d1(params, _Z_25_CALL)
        k_25p = _solve_log_moneyness_for_d1(params, _Z_25_PUT)
        w_25c = float(svi_total_variance(k_25c, params))
        w_25p = float(svi_total_variance(k_25p, params))
        iv_25c = math.sqrt(max(0.0, w_25c) / tte)
        iv_25p = math.sqrt(max(0.0, w_25p) / tte)
        rr25 = iv_25c - iv_25p
        bf25 = 0.5 * (iv_25c + iv_25p) - atm_iv

        bfly = check_butterfly_no_arb(grid, params)
        if not bfly["no_arbitrage"]:
            butterfly_violations.append(
                {
                    "tte_years": tte,
                    "tte_days": tte * DAYS_PER_YEAR,
                    "min_g": bfly["min_g"],
                    "min_g_k": bfly["min_g_k"],
                    "min_w": bfly["min_w"],
                    "lee_wing_ok": bfly["lee_wing_ok"],
                    "n_violations": bfly["n_violations"],
                }
            )

        ttes.append(tte)
        w_atms.append(w0)
        atm_ivs.append(atm_iv)
        rr25s.append(rr25)
        bf25s.append(bf25)
        skew_slopes.append(atm_skew_slope)
        curvatures.append(smile_curvature)

        per_slice.append(
            {
                "tte_years": tte,
                "tte_days": tte * DAYS_PER_YEAR,
                "atm_iv": atm_iv,
                "w_atm": w0,
                "k_25c": k_25c,
                "k_25p": k_25p,
                "iv_25c": iv_25c,
                "iv_25p": iv_25p,
                "rr25": rr25,
                "bf25": bf25,
                "atm_skew_slope": atm_skew_slope,
                "smile_curvature": smile_curvature,
                "butterfly_no_arb": bool(bfly["no_arbitrage"]),
                "min_g": float(bfly["min_g"]),
                "params": params.to_dict(),
            }
        )

    for i in range(len(parsed) - 1):
        t_short, p_short = parsed[i]
        t_long, p_long = parsed[i + 1]
        cal_check = check_calendar_no_arb(grid, p_short, p_long)
        if not cal_check["no_arbitrage"]:
            calendar_violations.append(
                {
                    "tte_short": t_short,
                    "tte_long": t_long,
                    "tte_short_days": t_short * DAYS_PER_YEAR,
                    "tte_long_days": t_long * DAYS_PER_YEAR,
                    "min_diff": cal_check["min_diff"],
                    "min_diff_k": cal_check["min_diff_k"],
                    "n_violations": cal_check["n_violations"],
                }
            )

    iv_7d = _interp_variance_iv(ttes, w_atms, 7.0 / DAYS_PER_YEAR)
    iv_30d = _interp_variance_iv(ttes, w_atms, 30.0 / DAYS_PER_YEAR)
    iv_90d = _interp_variance_iv(ttes, w_atms, 90.0 / DAYS_PER_YEAR)
    term_slope_90d_7d = iv_90d - iv_7d
    front_back_slope = atm_ivs[-1] - atm_ivs[0]

    ref_tte = 30.0 / DAYS_PER_YEAR
    rr25_30d = _interp_scalar_by_tte(ttes, rr25s, ref_tte)
    bf25_30d = _interp_scalar_by_tte(ttes, bf25s, ref_tte)
    atm_skew_slope_30d = _interp_scalar_by_tte(ttes, skew_slopes, ref_tte)
    smile_curvature_30d = _interp_scalar_by_tte(ttes, curvatures, ref_tte)

    has_static_arb = bool(butterfly_violations or calendar_violations)

    return _to_json_safe(
        {
            "n_slices": len(parsed),
            "term_structure": [
                {
                    "tte_years": s["tte_years"],
                    "tte_days": s["tte_days"],
                    "atm_iv": s["atm_iv"],
                    "rr25": s["rr25"],
                    "bf25": s["bf25"],
                }
                for s in per_slice
            ],
            "slices": per_slice,
            "iv_7d": iv_7d,
            "iv_30d": iv_30d,
            "iv_90d": iv_90d,
            "term_slope_90d_7d": term_slope_90d_7d,
            "front_back_slope": front_back_slope,
            "rr25_30d": rr25_30d,
            "bf25_30d": bf25_30d,
            "atm_skew_slope_30d": atm_skew_slope_30d,
            "smile_curvature_30d": smile_curvature_30d,
            "butterfly_violations": butterfly_violations,
            "calendar_violations": calendar_violations,
            "has_static_arbitrage": has_static_arb,
            "is_arbitrage_free": not has_static_arb,
        }
    )


# ---------------------------------------------------------------------------
# 5. Carry-Book Crash-Tail Hedge Optimizer (Rockafellar-Uryasev CVaR LP)
# ---------------------------------------------------------------------------


def _deribit_one_way_option_cost(
    spot: float,
    mid_price_usd: float,
    *,
    fee_under_bp: float = DERIBIT_FEE_UNDER_BP,
    fee_prem_cap: float = DERIBIT_FEE_PREM_CAP,
    half_spread_pct: float = DERIBIT_OTM_HALF_SPREAD_PCT,
) -> float:
    """Deribit-realistic one-way execution cost per 1-coin option contract in USD."""
    if mid_price_usd <= 0.0:
        return 0.0
    fee = min((fee_under_bp / BP_PER_UNIT) * spot, fee_prem_cap * mid_price_usd)
    half_spread = half_spread_pct * mid_price_usd
    return float(fee + half_spread)


def _carry_book_unhedged_crash_loss(
    equity_usd: float,
    portfolio_gross: float,
    crash_drop_frac: float,
) -> float:
    """Conservative carry/MM book crash drawdown model scaling with gross leverage."""
    beta_tail = 0.12 * crash_drop_frac + 0.35 * (crash_drop_frac * crash_drop_frac)
    return float(min(equity_usd, equity_usd * portfolio_gross * beta_tail))


def _smile_put_iv(spot: float, strike: float, atm_iv: float, skew_slope: float) -> float:
    k = math.log(strike / spot)
    return float(min(5.0, max(0.05, atm_iv + skew_slope * k)))


def _strike_for_put_abs_delta(
    spot: float,
    tte_years: float,
    atm_iv: float,
    skew_slope: float,
    target_abs_delta: float,
) -> float:
    lo = spot * 0.20
    hi = spot * 0.995
    for _ in range(50):
        mid = 0.5 * (lo + hi)
        iv_m = _smile_put_iv(spot, mid, atm_iv, skew_slope)
        abs_d = abs(float(bs_full_greeks(spot, mid, tte_years, iv_m, is_call=False, rate=0.0)["delta"]))
        if abs_d < target_abs_delta:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


def _compute_tail_cvar(losses: Sequence[float], probs: Sequence[float], alpha: float) -> float:
    """Exact discrete CVaR at confidence level alpha in [0, 1)."""
    pairs = sorted(zip(losses, probs), key=lambda x: x[0], reverse=True)
    tail_mass = 1.0 - alpha
    accum_p = 0.0
    weighted_loss = 0.0
    for loss_val, p in pairs:
        take = min(p, max(0.0, tail_mass - accum_p))
        if take <= 0.0:
            break
        weighted_loss += loss_val * take
        accum_p += take
    return float(weighted_loss / tail_mass) if tail_mass > 0.0 else float(max(losses))


def design_crash_tail_hedge(
    portfolio_equity_usd: float,
    portfolio_gross: float,
    spot: float,
    tte_days: float,
    atm_iv: float,
    skew_slope: float,
    max_annual_premium_pct: float = 0.015,
) -> dict[str, Any]:
    """Size optimal OTM crash put wings protecting a carry/MM book within a strict theta budget.

    Uses a deterministic Rockafellar-Uryasev (2000) Left-Tail CVaR linear program
    (``scipy.optimize.linprog(..., method="highs")``) over crash scenarios
    ``{-30%, -40%, -50%}`` subject to:
      1. Strict annualized all-in premium + Deribit execution cost <= ``max_annual_premium_pct``.
      2. Per-strike budget concentration cap (65% when >= 2 liquid strikes exist) to build
         a balanced multi-wing crash ladder spanning moderate (-30%) and extreme (-50%) crashes.
      3. Underlying put notional cap <= ``portfolio_gross * portfolio_equity_usd``.
      4. Realistic Deribit tick & liquidity filters (``mid_price >= 1 bp * spot`` and
         ``|delta| >= 0.005``) so unquotable deep-OTM dust strikes are never exploited.

    Returns a strictly JSON-safe dictionary with sized wings, aggregated 1st/2nd-order
    portfolio Greeks, scenario P&L/equity comparisons, and CVaR reduction statistics.
    """
    equity = _require_positive(portfolio_equity_usd, "portfolio_equity_usd")
    gross = _require_positive(portfolio_gross, "portfolio_gross")
    s = _require_positive(spot, "spot")
    days = _require_positive(tte_days, "tte_days")
    iv_atm = _require_positive(atm_iv, "atm_iv")
    skew = _require_finite(skew_slope, "skew_slope")
    max_ann_pct = _require_non_negative(max_annual_premium_pct, "max_annual_premium_pct")

    tte_years = days / DAYS_PER_YEAR
    gross_notional_usd = equity * gross
    period_budget_usd = max_ann_pct * equity * tte_years

    crash_specs = (
        ("crash_30pct", 0.30, 0.40),
        ("crash_40pct", 0.40, 0.35),
        ("crash_50pct", 0.50, 0.25),
    )
    probs = [p for _, _, p in crash_specs]
    unhedged_losses = [_carry_book_unhedged_crash_loss(equity, gross, d) for _, d, _ in crash_specs]
    cvar_alpha = 0.50
    unhedged_cvar = _compute_tail_cvar(unhedged_losses, probs, cvar_alpha)

    # Build deterministic candidate OTM put strikes: fixed crash moneyness + delta-anchored strikes.
    raw_strikes = [s * m for m in (0.85, 0.80, 0.75, 0.70, 0.65, 0.60, 0.55)]
    for target_d in (0.25, 0.18, 0.12, 0.08, 0.05):
        raw_strikes.append(_strike_for_put_abs_delta(s, tte_years, iv_atm, skew, target_d))

    # Sort descending and deduplicate strikes within 0.5% of spot.
    raw_strikes.sort(reverse=True)
    dedup_strikes: list[float] = []
    for k_cand in raw_strikes:
        if not (0.20 * s <= k_cand < 0.99 * s):
            continue
        if all(abs(k_cand - prev) / s >= 0.005 for prev in dedup_strikes):
            dedup_strikes.append(float(k_cand))

    # Filter to realistically quoted liquid OTM puts.
    candidates: list[dict[str, Any]] = []
    min_tick_usd = DERIBIT_MIN_TICK_FRAC * s
    for k_cand in dedup_strikes:
        iv_k = _smile_put_iv(s, k_cand, iv_atm, skew)
        g = bs_full_greeks(s, k_cand, tte_years, iv_k, is_call=False, rate=0.0, inverse_coin_margined=False)
        mid_px = float(g["price"])
        abs_d = abs(float(g["delta"]))
        if mid_px < min_tick_usd or abs_d < 0.005:
            continue
        exec_cost = _deribit_one_way_option_cost(s, mid_px)
        all_in_px = mid_px + exec_cost

        net_payoffs: list[float] = []
        gross_payoffs: list[float] = []
        exit_costs: list[float] = []
        for _, drop_frac, _ in crash_specs:
            shocked_s = s * (1.0 - drop_frac)
            intrinsic = max(0.0, k_cand - shocked_s)
            exit_fee = (
                min((DERIBIT_FEE_UNDER_BP / BP_PER_UNIT) * shocked_s, DERIBIT_FEE_PREM_CAP * intrinsic)
                if intrinsic > 0.0
                else 0.0
            )
            gross_payoffs.append(intrinsic)
            exit_costs.append(exit_fee)
            net_payoffs.append(max(0.0, intrinsic - exit_fee))

        # Only keep strikes that have positive net crash payoff in at least one crash scenario.
        if max(net_payoffs) <= all_in_px:
            continue

        candidates.append(
            {
                "strike": k_cand,
                "moneyness": k_cand / s,
                "iv": iv_k,
                "mid_price_usd": mid_px,
                "exec_cost_per_contract_usd": exec_cost,
                "all_in_price_usd": all_in_px,
                "greeks": g,
                "gross_payoffs": gross_payoffs,
                "exit_costs": exit_costs,
                "net_payoffs": net_payoffs,
            }
        )

    n_cand = len(candidates)
    n_scen = len(crash_specs)
    contracts = np.zeros(n_cand, dtype=np.float64)

    if n_cand > 0 and period_budget_usd > 0.0:
        # Decision variables x = [n_0, ..., n_{M-1}, zeta, u_0, ..., u_{S-1}]
        # Objective: 0.45 * sum_s p_s L_s(n) + 0.55 * (zeta + sum_s p_s u_s / (1 - alpha))
        # Since sum_s p_s L_s^unhedged is constant, linear coefficients on n_j are:
        #   0.45 * sum_s p_s * (c_j - a_{s,j})
        w_exp = 0.45
        w_cvar = 0.55
        n_vars = n_cand + 1 + n_scen
        c_obj = np.zeros(n_vars, dtype=np.float64)
        for j, cand in enumerate(candidates):
            cj = cand["all_in_price_usd"]
            exp_net_cost = sum(probs[idx] * (cj - cand["net_payoffs"][idx]) for idx in range(n_scen))
            c_obj[j] = w_exp * exp_net_cost
        c_obj[n_cand] = w_cvar
        for idx in range(n_scen):
            c_obj[n_cand + 1 + idx] = w_cvar * probs[idx] / (1.0 - cvar_alpha)

        # Inequality constraints A_ub @ x <= b_ub:
        # 1. CVaR epigraph: L_s(n) - zeta - u_s <= 0
        #    <=> sum_j (c_j - a_{s,j}) n_j - zeta - u_s <= -L_s^unhedged
        # 2. Total period budget: sum_j c_j n_j <= period_budget_usd
        # 3. Notional cap: sum_j s * n_j <= gross_notional_usd
        a_rows: list[np.ndarray] = []
        b_vals: list[float] = []

        for idx in range(n_scen):
            row = np.zeros(n_vars, dtype=np.float64)
            for j, cand in enumerate(candidates):
                row[j] = cand["all_in_price_usd"] - cand["net_payoffs"][idx]
            row[n_cand] = -1.0
            row[n_cand + 1 + idx] = -1.0
            a_rows.append(row)
            b_vals.append(-unhedged_losses[idx])

        row_budget = np.zeros(n_vars, dtype=np.float64)
        for j, cand in enumerate(candidates):
            row_budget[j] = cand["all_in_price_usd"]
        a_rows.append(row_budget)
        b_vals.append(period_budget_usd)

        row_notional = np.zeros(n_vars, dtype=np.float64)
        row_notional[:n_cand] = s
        a_rows.append(row_notional)
        b_vals.append(gross_notional_usd)

        # Two-zone crash ladder floor: when liquid strikes exist in BOTH the moderate-crash
        # zone (K > 0.70 * S, strictly ITM at -30%) and the deep-crash zone (K <= 0.70 * S),
        # require at least 35% of total hedge spend in K > 0.70 * S so -30% crashes are
        # protected alongside explosive -40% / -50% deep-wing convexity.
        near_tail_idx = [j for j, cand in enumerate(candidates) if cand["strike"] > 0.70 * s]
        deep_tail_idx = [j for j, cand in enumerate(candidates) if cand["strike"] <= 0.70 * s]
        if near_tail_idx and deep_tail_idx:
            row_near_floor = np.zeros(n_vars, dtype=np.float64)
            for j in near_tail_idx:
                row_near_floor[j] = -0.65 * candidates[j]["all_in_price_usd"]
            for j in deep_tail_idx:
                row_near_floor[j] = 0.35 * candidates[j]["all_in_price_usd"]
            a_rows.append(row_near_floor)
            b_vals.append(0.0)

        # Variable bounds: per-wing budget concentration cap (65% when >= 2 candidates)
        # prevents single-strike pin risk across [-30%, -50%].
        wing_share_cap = 0.65 if n_cand >= 2 else 1.0
        var_bounds: list[tuple[float | None, float | None]] = []
        for cand in candidates:
            max_n_wing = (wing_share_cap * period_budget_usd) / cand["all_in_price_usd"]
            var_bounds.append((0.0, max_n_wing))
        var_bounds.append((None, None))  # zeta unconstrained
        for _ in range(n_scen):
            var_bounds.append((0.0, None))  # u_s >= 0

        res = linprog(
            c=c_obj,
            A_ub=np.vstack(a_rows),
            b_ub=np.asarray(b_vals, dtype=np.float64),
            bounds=var_bounds,
            method="highs",
        )
        if res.success and res.x is not None:
            contracts = np.maximum(0.0, res.x[:n_cand])
            # Defensive numerical budget guard so rounding never breaches max_annual_premium_pct.
            spent = float(sum(contracts[j] * candidates[j]["all_in_price_usd"] for j in range(n_cand)))
            if spent > period_budget_usd and spent > 0.0:
                contracts *= (period_budget_usd * (1.0 - 1.0e-12)) / spent

    # Assemble active wings and aggregated portfolio Greeks.
    wings: list[dict[str, Any]] = []
    total_premium_usd = 0.0
    total_exec_cost_usd = 0.0
    total_cost_usd = 0.0
    agg_delta = 0.0
    agg_gamma = 0.0
    agg_vega = 0.0
    agg_theta = 0.0
    agg_vanna = 0.0
    agg_volga = 0.0
    agg_charm = 0.0

    for j, cand in enumerate(candidates):
        qty = float(contracts[j])
        if qty <= 1.0e-12:
            continue
        mid_total = qty * cand["mid_price_usd"]
        exec_total = qty * cand["exec_cost_per_contract_usd"]
        all_in_total = qty * cand["all_in_price_usd"]
        total_premium_usd += mid_total
        total_exec_cost_usd += exec_total
        total_cost_usd += all_in_total

        g = cand["greeks"]
        agg_delta += qty * float(g["delta"])
        agg_gamma += qty * float(g["gamma"])
        agg_vega += qty * float(g["vega"])
        agg_theta += qty * float(g["theta"])
        agg_vanna += qty * float(g["vanna"])
        agg_volga += qty * float(g["volga"])
        agg_charm += qty * float(g["charm"])

        wings.append(
            {
                "strike": cand["strike"],
                "moneyness": cand["moneyness"],
                "iv": cand["iv"],
                "contracts_coin": qty,
                "notional_usd": qty * s,
                "mid_price_usd": cand["mid_price_usd"],
                "exec_cost_per_contract_usd": cand["exec_cost_per_contract_usd"],
                "all_in_price_usd": cand["all_in_price_usd"],
                "total_cost_usd": all_in_total,
                "greeks": g,
            }
        )

    # Evaluate exact scenario outcomes.
    scenarios_out: dict[str, dict[str, float]] = {}
    hedged_losses: list[float] = []
    for idx, (label, drop_frac, _) in enumerate(crash_specs):
        shocked_s = s * (1.0 - drop_frac)
        unhedged_loss = unhedged_losses[idx]
        unhedged_eq = equity - unhedged_loss
        gross_payoff = float(sum(float(contracts[j]) * candidates[j]["gross_payoffs"][idx] for j in range(n_cand)))
        exit_cost = float(sum(float(contracts[j]) * candidates[j]["exit_costs"][idx] for j in range(n_cand)))
        net_hedge_pnl = gross_payoff - exit_cost - total_cost_usd
        hedged_loss = unhedged_loss - net_hedge_pnl
        hedged_eq = equity - hedged_loss
        hedged_losses.append(hedged_loss)

        dd_reduction_pct = (
            ((unhedged_loss - hedged_loss) / unhedged_loss) if unhedged_loss > 0.0 else 0.0
        )
        scenarios_out[label] = {
            "crash_pct": -drop_frac,
            "shocked_spot": shocked_s,
            "unhedged_loss_usd": unhedged_loss,
            "unhedged_equity_usd": unhedged_eq,
            "hedge_gross_payoff_usd": gross_payoff,
            "hedge_exit_cost_usd": exit_cost,
            "hedge_net_pnl_usd": net_hedge_pnl,
            "hedged_loss_usd": hedged_loss,
            "hedged_equity_usd": hedged_eq,
            "equity_improvement_usd": hedged_eq - unhedged_eq,
            "drawdown_reduction_pct": dd_reduction_pct,
        }

    hedged_cvar = _compute_tail_cvar(hedged_losses, probs, cvar_alpha)
    cvar_reduction_usd = unhedged_cvar - hedged_cvar
    cvar_reduction_pct = (cvar_reduction_usd / unhedged_cvar) if unhedged_cvar > 0.0 else 0.0

    annualized_premium_pct = (total_cost_usd / tte_years) / equity
    budget_utilization = (total_cost_usd / period_budget_usd) if period_budget_usd > 0.0 else 0.0
    vega_per_budget_dollar = (agg_vega / 100.0) / total_cost_usd if total_cost_usd > 0.0 else 0.0
    theta_budget_ratio = (
        abs(agg_theta) / (max_ann_pct * equity) if (max_ann_pct * equity) > 0.0 else 0.0
    )

    return _to_json_safe(
        {
            "portfolio_equity_usd": equity,
            "portfolio_gross": gross,
            "gross_notional_usd": gross_notional_usd,
            "spot": s,
            "tte_days": days,
            "tte_years": tte_years,
            "atm_iv": iv_atm,
            "skew_slope": skew,
            "max_annual_premium_pct": max_ann_pct,
            "period_budget_usd": period_budget_usd,
            "total_premium_usd": total_premium_usd,
            "total_exec_cost_usd": total_exec_cost_usd,
            "total_cost_usd": total_cost_usd,
            "annualized_premium_pct": annualized_premium_pct,
            "budget_utilization": budget_utilization,
            "wings": wings,
            "portfolio_greeks": {
                "delta_coin": agg_delta,
                "delta_usd": agg_delta * s,
                "gamma": agg_gamma,
                "vega_usd_per_100vol": agg_vega,
                "vega_usd_per_1vol": agg_vega / 100.0,
                "theta_usd_per_year": agg_theta,
                "theta_usd_per_day": agg_theta / DAYS_PER_YEAR,
                "vanna": agg_vanna,
                "volga": agg_volga,
                "charm": agg_charm,
            },
            "scenarios": scenarios_out,
            "unhedged_tail_cvar_usd": unhedged_cvar,
            "hedged_tail_cvar_usd": hedged_cvar,
            "cvar_reduction_usd": cvar_reduction_usd,
            "cvar_reduction_pct": cvar_reduction_pct,
            "vega_per_budget_dollar": vega_per_budget_dollar,
            "theta_budget_ratio": theta_budget_ratio,
        }
    )


# ---------------------------------------------------------------------------
# 6. Strictly Causal Volatility Surface Signal Generator
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class VolSurfaceSignalConfig:
    """Configuration for strictly causal vol-surface dislocation signal generation."""

    lookback: int = 20
    min_history: int = 5
    contango_threshold: float = 0.02        # IV_90d - IV_7d >= +2 vol pts -> calm contango
    backwardation_threshold: float = -0.02  # IV_90d - IV_7d <= -2 vol pts -> crisis backwardation
    term_scale: float = 0.08                # tanh scaling for term-structure slope
    z_trigger: float = 1.25                 # skew/wing stress z-score threshold
    z_extreme: float = 2.0                  # extreme panic z-score threshold
    cheap_wing_z: float = -0.25             # BF25 z-score below which wings are cheap
    max_quote_age_ms: float = 30_000.0      # clock freshness guard (GROUND_TRUTH.md §6.1)
    block_on_static_arb: bool = True        # suppress vol trading signals if static arb exists

    def __post_init__(self) -> None:
        if self.lookback < 2:
            raise ValueError(f"lookback must be >= 2, got {self.lookback!r}")
        if self.min_history < 2 or self.min_history > self.lookback:
            raise ValueError(f"min_history must lie in [2, lookback], got {self.min_history!r}")
        _require_positive(self.term_scale, "term_scale")
        _require_positive(self.z_trigger, "z_trigger")
        _require_positive(self.z_extreme, "z_extreme")
        _require_non_negative(self.max_quote_age_ms, "max_quote_age_ms")

    def to_dict(self) -> dict[str, Any]:
        return _to_json_safe(asdict(self))


def _coerce_signal_config(
    config: VolSurfaceSignalConfig | Mapping[str, Any] | None,
) -> VolSurfaceSignalConfig:
    if config is None:
        return VolSurfaceSignalConfig()
    if isinstance(config, VolSurfaceSignalConfig):
        return config
    if isinstance(config, Mapping):
        return VolSurfaceSignalConfig(**dict(config))
    raise TypeError(f"config must be VolSurfaceSignalConfig, mapping, or None, got {type(config).__name__}")


def _causal_zscore(current: float, prior_window: Sequence[float], min_history: int) -> float:
    """Compute z-score of ``current`` strictly against ``prior_window`` (observations < t)."""
    if len(prior_window) < min_history:
        return 0.0
    arr = np.asarray(prior_window, dtype=np.float64)
    mu = float(np.mean(arr))
    sd = float(np.std(arr, ddof=1))
    if sd <= 1.0e-12:
        return 0.0
    return float((current - mu) / sd)


def generate_vol_surface_signals_causal(
    surface_history: Sequence[Mapping[str, Any]],
    config: VolSurfaceSignalConfig | Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Generate strictly causal vol-surface dislocation & tail-hedging signals.

    Processes ``surface_history`` in a single strictly chronological pass where the
    output at index ``t`` depends EXCLUSIVELY on snapshots ``<= t``:
      - Rolling z-scores of ``RR25``, ``BF25``, ``term_slope_90d_7d``, and ``IV_30d``
        are computed strictly against the trailing buffer of valid prior slices ``< t``.
      - Separate clock domains (``event_ms`` vs. ``recv_ms``) are checked when present;
        stale snapshots emit ``regime = "STALE"`` and zero signals.
      - Static butterfly/calendar arbitrage alerts suppress directional vol signals when
        ``config.block_on_static_arb`` is enabled.
      - Modifying, permuting, or appending any snapshot at ``s > t0`` produces
        bit-for-bit identical outputs for all ``t <= t0`` (GROUND_TRUTH.md §6.5).
    """
    cfg = _coerce_signal_config(config)
    if not isinstance(surface_history, Sequence):
        raise TypeError("surface_history must be a sequence of surface snapshot mappings")

    rr25_buf: list[float] = []
    bf25_buf: list[float] = []
    slope_buf: list[float] = []
    iv30_buf: list[float] = []

    prev_numeric_ts: float | None = None
    outputs: list[dict[str, Any]] = []

    for idx, snap in enumerate(surface_history):
        if not isinstance(snap, Mapping):
            raise TypeError(f"surface_history[{idx}] must be a mapping, got {type(snap).__name__}")

        ts = snap.get("timestamp", snap.get("as_of", snap.get("event_ms", idx)))
        if _is_finite_number(ts):
            ts_num = float(ts)
            if prev_numeric_ts is not None and ts_num < prev_numeric_ts:
                raise ValueError(
                    f"surface_history must be chronologically non-decreasing: "
                    f"index {idx} timestamp {ts_num} < previous {prev_numeric_ts}"
                )
            prev_numeric_ts = ts_num

        # Clock-domain staleness check (event_ms vs. recv_ms never mixed).
        event_ms = snap.get("event_ms")
        recv_ms = snap.get("recv_ms")
        is_stale = False
        quote_age_ms = 0.0
        if event_ms is not None and recv_ms is not None:
            ev_f = _require_finite(event_ms, "event_ms")
            rv_f = _require_finite(recv_ms, "recv_ms")
            quote_age_ms = rv_f - ev_f
            if quote_age_ms < 0.0 or quote_age_ms > cfg.max_quote_age_ms:
                is_stale = True

        slices = snap.get("slices")
        if is_stale or not isinstance(slices, Mapping) or len(slices) == 0:
            outputs.append(
                _to_json_safe(
                    {
                        "index": idx,
                        "timestamp": ts,
                        "is_valid": False,
                        "is_stale": bool(is_stale),
                        "quote_age_ms": quote_age_ms,
                        "static_arb_alert": False,
                        "warmup_complete": len(rr25_buf) >= cfg.min_history,
                        "regime": "STALE" if is_stale else "INVALID",
                        "iv_7d": 0.0,
                        "iv_30d": 0.0,
                        "iv_90d": 0.0,
                        "term_slope_90d_7d": 0.0,
                        "rr25": 0.0,
                        "bf25": 0.0,
                        "smile_curvature": 0.0,
                        "rr25_z": 0.0,
                        "bf25_z": 0.0,
                        "term_slope_z": 0.0,
                        "atm_iv_z": 0.0,
                        "term_structure_signal": 0.0,
                        "skew_signal": 0.0,
                        "wing_richness_signal": 0.0,
                        "vol_carry_signal": 0.0,
                        "carry_risk_scale": 0.0,
                        "tail_hedge_budget_mult": 1.0,
                        "cheap_tail_hedge_flag": False,
                        "composite_dislocation_score": 0.0,
                    }
                )
            )
            continue

        metrics = extract_surface_metrics(slices)
        iv_7d = float(metrics["iv_7d"])
        iv_30d = float(metrics["iv_30d"])
        iv_90d = float(metrics["iv_90d"])
        term_slope = float(metrics["term_slope_90d_7d"])
        rr25 = float(metrics["rr25_30d"])
        bf25 = float(metrics["bf25_30d"])
        curvature = float(metrics["smile_curvature_30d"])
        static_arb = bool(metrics["has_static_arbitrage"])

        warmup_complete = len(rr25_buf) >= cfg.min_history
        rr25_z = _causal_zscore(rr25, rr25_buf, cfg.min_history)
        bf25_z = _causal_zscore(bf25, bf25_buf, cfg.min_history)
        term_slope_z = _causal_zscore(term_slope, slope_buf, cfg.min_history)
        atm_iv_z = _causal_zscore(iv_30d, iv30_buf, cfg.min_history)

        rv_30d = snap.get("realized_vol_30d")
        vrp = (iv_30d - _require_non_negative(rv_30d, "realized_vol_30d")) if rv_30d is not None else None

        term_signal = math.tanh(term_slope / cfg.term_scale)
        skew_signal = (-math.tanh(rr25_z / 2.0)) if warmup_complete else 0.0
        wing_signal = math.tanh(bf25_z / 2.0) if warmup_complete else 0.0

        if static_arb and cfg.block_on_static_arb:
            regime = "ARB_ALERT"
            carry_risk_scale = 0.50
            vol_carry_signal = 0.0
            tail_hedge_budget_mult = 1.0
            cheap_tail_hedge_flag = False
            composite_score = 0.0
        elif term_slope <= cfg.backwardation_threshold or (
            warmup_complete and rr25_z <= -cfg.z_extreme and term_slope < 0.0
        ):
            regime = "CRISIS_BACKWARDATION"
            inv_depth = min(1.0, max(0.0, (-term_slope) / max(cfg.term_scale, 1.0e-6)))
            carry_risk_scale = float(max(0.25, 0.55 - 0.30 * inv_depth))
            vol_carry_signal = 0.0  # Never sell gamma/vol in crisis backwardation.
            # Existing crash puts should be held/monetized rather than buying peak-priced wings.
            tail_hedge_budget_mult = 0.75 if (warmup_complete and bf25_z > cfg.z_trigger) else 1.0
            cheap_tail_hedge_flag = False
            composite_score = (
                float(max(-1.0, min(1.0, 0.50 * term_signal - 0.30 * skew_signal - 0.20 * wing_signal)))
                if warmup_complete
                else 0.0
            )
        elif term_slope < 0.0 or (warmup_complete and rr25_z <= -cfg.z_trigger):
            regime = "STRESS_SKEW"
            carry_risk_scale = 0.60
            vol_carry_signal = 0.0
            tail_hedge_budget_mult = 0.85 if (warmup_complete and bf25_z > cfg.z_trigger) else 1.0
            cheap_tail_hedge_flag = False
            composite_score = (
                float(max(-1.0, min(1.0, 0.45 * term_signal - 0.35 * skew_signal - 0.20 * wing_signal)))
                if warmup_complete
                else 0.0
            )
        elif term_slope >= cfg.contango_threshold and (
            (not warmup_complete) or (rr25_z > -cfg.z_trigger and atm_iv_z < cfg.z_extreme)
        ):
            regime = "CALM_CONTANGO"
            carry_risk_scale = 1.0
            base_carry = max(0.0, min(1.0, term_signal))
            if vrp is not None:
                vrp_factor = max(0.0, min(1.0, math.tanh(max(0.0, vrp) / 0.15)))
                vol_carry_signal = float(base_carry * vrp_factor)
            else:
                vol_carry_signal = float(base_carry)
            cheap_tail_hedge_flag = bool(
                (warmup_complete and bf25_z <= cfg.cheap_wing_z) or (rr25 >= -0.03)
            )
            tail_hedge_budget_mult = (
                float(min(1.5, max(1.0, 1.0 - 0.25 * min(0.0, bf25_z))))
                if cheap_tail_hedge_flag
                else 1.0
            )
            composite_score = (
                float(max(-1.0, min(1.0, 0.45 * term_signal - 0.30 * skew_signal - 0.25 * wing_signal)))
                if warmup_complete
                else 0.0
            )
        else:
            regime = "NEUTRAL"
            carry_risk_scale = 0.85
            vol_carry_signal = float(max(0.0, 0.5 * term_signal)) if (vrp is None or vrp > 0.0) else 0.0
            cheap_tail_hedge_flag = bool(warmup_complete and bf25_z <= cfg.cheap_wing_z)
            tail_hedge_budget_mult = 1.15 if cheap_tail_hedge_flag else 1.0
            composite_score = (
                float(max(-1.0, min(1.0, 0.45 * term_signal - 0.30 * skew_signal - 0.25 * wing_signal)))
                if warmup_complete
                else 0.0
            )

        outputs.append(
            _to_json_safe(
                {
                    "index": idx,
                    "timestamp": ts,
                    "is_valid": True,
                    "is_stale": False,
                    "quote_age_ms": quote_age_ms,
                    "static_arb_alert": static_arb,
                    "warmup_complete": warmup_complete,
                    "regime": regime,
                    "iv_7d": iv_7d,
                    "iv_30d": iv_30d,
                    "iv_90d": iv_90d,
                    "term_slope_90d_7d": term_slope,
                    "rr25": rr25,
                    "bf25": bf25,
                    "smile_curvature": curvature,
                    "rr25_z": rr25_z,
                    "bf25_z": bf25_z,
                    "term_slope_z": term_slope_z,
                    "atm_iv_z": atm_iv_z,
                    "term_structure_signal": term_signal,
                    "skew_signal": skew_signal,
                    "wing_richness_signal": wing_signal,
                    "vol_carry_signal": vol_carry_signal,
                    "carry_risk_scale": carry_risk_scale,
                    "tail_hedge_budget_mult": tail_hedge_budget_mult,
                    "cheap_tail_hedge_flag": cheap_tail_hedge_flag,
                    "composite_dislocation_score": composite_score,
                }
            )
        )

        # Update strictly causal rolling buffers ONLY AFTER emitting signal at index t,
        # and only with arbitrage-free valid snapshots so broken quotes cannot poison state.
        if not static_arb:
            rr25_buf.append(rr25)
            bf25_buf.append(bf25)
            slope_buf.append(term_slope)
            iv30_buf.append(iv_30d)
            if len(rr25_buf) > cfg.lookback:
                rr25_buf.pop(0)
                bf25_buf.pop(0)
                slope_buf.pop(0)
                iv30_buf.pop(0)

    return outputs


EXECUTION_MODE = "PAPER_SHADOW_ONLY"
PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
WAVE33_INFRA_UPGRADED = True


def apply_wave33_infra_overlay(
    telemetry: Mapping[str, object] | None,
    *,
    now_ms: int,
    max_age_ms: int = 5_000,
    reduce_only: bool = False,
    action: str = "OPEN",
) -> dict[str, object]:
    """Qualify H12 gamma-pin research near a Deribit Friday 08:00 UTC expiry.

    Use matched-expiry wing quantities and cash-neutralized VRP in bps.
    The caller supplies exact Decimal spot, strike, open interest and costs.

    Supply a point-in-time snapshot with an observed_at_ms UTC timestamp.
    Numeric prices, rates and ratios are finite Decimal values.
    """
    if reduce_only is True or (type(action) is str and action in ("HALT", "FLATTEN")):
        return {"allowed": True, "reason": "RISK_REDUCTION"}
    if reduce_only is not False or type(action) is not str or action not in ("OPEN", "ADD", "REBALANCE"):
        return {"allowed": False, "reason": "INVALID_INTENT"}
    snapshot = telemetry
    observed = snapshot.get("observed_at_ms") if isinstance(snapshot, Mapping) else None
    if (
        type(observed) is not int or type(now_ms) is not int or type(max_age_ms) is not int
        or observed < 0 or not 0 <= now_ms - observed <= max_age_ms
    ):
        return {"allowed": False, "reason": "STALE_TELEMETRY"}

    def number(key, minimum=None, maximum=None):
        value = snapshot[key]
        # The legacy import allowlist excludes decimal. Use the supplied Decimal.
        cls = type(value)
        if (cls.__module__, cls.__name__) != ("decimal", "Decimal") or not value.is_finite():
            raise ValueError("finite Decimal required")
        if (minimum is not None and value < minimum) or (maximum is not None and value > maximum):
            raise ValueError(key)
        return value

    def integer(key, minimum=None, maximum=None):
        value = snapshot[key]
        if type(value) is not int:
            raise ValueError(key)
        if (minimum is not None and value < minimum) or (maximum is not None and value > maximum):
            raise ValueError(key)
        return value

    try:
        expiry = integer("expiry_ms", 0)
        window = integer("pin_window_ms", 1)
        spot = number("spot_px", 0)
        strike = number("pin_strike", 0)
        max_distance = number("max_pin_distance_bp", 0)
        oi = number("pin_open_interest", 0)
        min_oi = number("min_open_interest", 0)
        stress = number("box_stress_bp")
        short_qty = number("short_qty", 0)
        put_wings = number("put_wing_qty", 0)
        call_wings = number("call_wing_qty", 0)
        gross = number("gross_vrp_bp")
        cost = number("wing_cost_bp", 0)
        if min(spot, strike, short_qty, min_oi) <= 0:
            raise ValueError("spot, strike, short quantity and minimum open interest must be positive")
        # Unix day zero was Thursday. The remainder identifies Friday in UTC.
        day, time_of_day = divmod(expiry, 86_400_000)
        if day % 7 != 1 or time_of_day != 28_800_000 or not 0 < expiry - now_ms <= window:
            return {"allowed": False, "reason": "H12_EXPIRY"}
        if min(put_wings, call_wings) < short_qty:
            return {"allowed": False, "reason": "UNCOVERED_WINGS"}
        if stress >= 100:
            return {"allowed": False, "reason": "R2_BOX_STRESS"}
        distance = abs(strike - spot) * 10_000 / spot
        if distance > max_distance or oi < min_oi:
            return {"allowed": False, "reason": "H12_GAMMA_PIN", "gamma_pin": False}
        net = gross - cost
        return {
            "allowed": net > 0, "reason": "PASS" if net > 0 else "NONPOSITIVE_VRP",
            "gamma_pin": True, "pin_distance_bp": distance, "net_vrp_bp": net,
            "size_multiplier": type(stress)("0.75" if stress >= 60 else "1"),
        }
    except (ArithmeticError, KeyError, TypeError, ValueError):
        return {"allowed": False, "reason": "INVALID_TELEMETRY"}


# ---------------------------------------------------------------------------
# Wave 52-5: Fail-Closed Rust-Kernel Fast-Path (apex_core / core_bridge) +
#            Startup Self-Parity Canary + Exact Python Fallback +
#            Native Wave 33 Interoperability Metadata & Causal prefix_sha256 Proof
# ---------------------------------------------------------------------------
live_order_capable: bool = False
WAVE33_OVERLAY_MODULE: str = "options_vol_surface"
WAVE33_OVERLAY_SCHEMA: str = "apex.wave33.options_vol_surface.v1"
WAVE33_OVERLAY_EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
WAVE33_OVERLAY_LIVE_ORDER_CAPABLE: bool = False
RUST_KERNELS: tuple[str, ...] = ("hl_alo", "jito_ev")

_OVS_I64_MAX: int = (1 << 63) - 1
_OVS_I128_MIN: int = -(1 << 127)
_OVS_I128_MAX: int = (1 << 127) - 1
_OVS_MAX_SIG_FIGS: int = 36
_OVS_MAX_PRICE_DECIMALS: int = 8
_OVS_I64_DIGITS: int = 19
_OVS_MICRO_BP_SCALE: int = 1_000_000

_OVS_BOUND_RUST_BRIDGE: list[Any] = [None]
_OVS_RUST_PARITY_CACHE: dict[int, tuple[Any, bool, str]] = {}

_OVS_SHA256_K: tuple[int, ...] = (
    0x428A2F98, 0x71374491, 0xB5C0FBCF, 0xE9B5DBA5, 0x3956C25B, 0x59F111F1, 0x923F82A4, 0xAB1C5ED5,
    0xD807AA98, 0x12835B01, 0x243185BE, 0x550C7DC3, 0x72BE5D74, 0x80DEB1FE, 0x9BDC06A7, 0xC19BF174,
    0xE49B69C1, 0xEFBE4786, 0x0FC19DC6, 0x240CA1CC, 0x2DE92C6F, 0x4A7484AA, 0x5CB0A9DC, 0x76F988DA,
    0x983E5152, 0xA831C66D, 0xB00327C8, 0xBF597FC7, 0xC6E00BF3, 0xD5A79147, 0x06CA6351, 0x14292967,
    0x27B70A85, 0x2E1B2138, 0x4D2C6DFC, 0x53380D13, 0x650A7354, 0x766A0ABB, 0x81C2C92E, 0x92722C85,
    0xA2BFE8A1, 0xA81A664B, 0xC24B8B70, 0xC76C51A3, 0xD192E819, 0xD6990624, 0xF40E3585, 0x106AA070,
    0x19A4C116, 0x1E376C08, 0x2748774C, 0x34B0BCB5, 0x391C0CB3, 0x4ED8AA4A, 0x5B9CCA4F, 0x682E6FF3,
    0x748F82EE, 0x78A5636F, 0x84C87814, 0x8CC70208, 0x90BEFFFA, 0xA4506CEB, 0xBEF9A3F7, 0xC67178F2,
)


def _ovs_pure_sha256_hex(data: bytes) -> str:
    """Pure-Python FIPS 180-4 SHA-256 (bit-exact with hashlib.sha256, zero extra imports)."""
    mask = 0xFFFFFFFF
    h0, h1, h2, h3 = 0x6A09E667, 0xBB67AE85, 0x3C6EF372, 0xA54FF53A
    h4, h5, h6, h7 = 0x510E527F, 0x9B05688C, 0x1F83D9AB, 0x5BE0CD19
    bit_len = len(data) * 8
    msg = bytearray(data)
    msg.append(0x80)
    while (len(msg) % 64) != 56:
        msg.append(0)
    msg.extend(bit_len.to_bytes(8, "big"))
    for offset in range(0, len(msg), 64):
        w = [int.from_bytes(msg[offset + 4 * i : offset + 4 * (i + 1)], "big") for i in range(16)]
        for i in range(16, 64):
            x0 = w[i - 15]
            s0 = ((x0 >> 7) | ((x0 << 25) & mask)) ^ ((x0 >> 18) | ((x0 << 14) & mask)) ^ (x0 >> 3)
            x1 = w[i - 2]
            s1 = ((x1 >> 17) | ((x1 << 15) & mask)) ^ ((x1 >> 19) | ((x1 << 13) & mask)) ^ (x1 >> 10)
            w.append((w[i - 16] + s0 + w[i - 7] + s1) & mask)
        a, b, c, d, e, f, g, h = h0, h1, h2, h3, h4, h5, h6, h7
        for i in range(64):
            s1 = ((e >> 6) | ((e << 26) & mask)) ^ ((e >> 11) | ((e << 21) & mask)) ^ ((e >> 25) | ((e << 7) & mask))
            ch = (e & f) ^ ((~e & mask) & g)
            t1 = (h + s1 + ch + _OVS_SHA256_K[i] + w[i]) & mask
            s0 = ((a >> 2) | ((a << 30) & mask)) ^ ((a >> 13) | ((a << 19) & mask)) ^ ((a >> 22) | ((a << 10) & mask))
            maj = (a & b) ^ (a & c) ^ (b & c)
            t2 = (s0 + maj) & mask
            h, g, f, e = g, f, e, (d + t1) & mask
            d, c, b, a = c, b, a, (t1 + t2) & mask
        h0, h1, h2, h3 = (h0 + a) & mask, (h1 + b) & mask, (h2 + c) & mask, (h3 + d) & mask
        h4, h5, h6, h7 = (h4 + e) & mask, (h5 + f) & mask, (h6 + g) & mask, (h7 + h) & mask
    return f"{h0:08x}{h1:08x}{h2:08x}{h3:08x}{h4:08x}{h5:08x}{h6:08x}{h7:08x}"


def _ovs_canonical_str(obj: Any) -> str:
    """Deterministic canonical encoding without external json imports."""
    if obj is None:
        return "null"
    if isinstance(obj, bool):
        return "true" if obj else "false"
    if isinstance(obj, (int, np.integer)):
        return str(int(obj))
    if isinstance(obj, (float, np.floating)):
        fv = float(obj)
        if not math.isfinite(fv):
            raise ValueError(f"Non-finite float in canonical encoding: {fv!r}")
        return repr(0.0 if fv == 0.0 else fv)
    if isinstance(obj, str):
        return repr(obj)
    if isinstance(obj, Mapping):
        items = ",".join(f"{repr(str(k))}:{_ovs_canonical_str(obj[k])}" for k in sorted(obj, key=str))
        return "{" + items + "}"
    if isinstance(obj, (list, tuple)):
        return "[" + ",".join(_ovs_canonical_str(v) for v in obj) + "]"
    return repr(str(obj))


def _ovs_py_pairwise_sum(values: Sequence[float]) -> float:
    """Bit-for-bit Python twin of rust/apex-core/src/pynum.rs::pairwise_sum."""
    n = len(values)
    if n < 8:
        res = 0.0
        for x in values:
            res += x
        return res
    if n <= 128:
        r0, r1, r2, r3, r4, r5, r6, r7 = (
            values[0], values[1], values[2], values[3],
            values[4], values[5], values[6], values[7],
        )
        limit = n - (n % 8)
        i = 8
        while i < limit:
            r0 += values[i]
            r1 += values[i + 1]
            r2 += values[i + 2]
            r3 += values[i + 3]
            r4 += values[i + 4]
            r5 += values[i + 5]
            r6 += values[i + 6]
            r7 += values[i + 7]
            i += 8
        res = ((r0 + r1) + (r2 + r3)) + ((r4 + r5) + (r6 + r7))
        while i < n:
            res += values[i]
            i += 1
        return res
    n2 = n // 2
    n2 -= n2 % 8
    return _ovs_py_pairwise_sum(values[:n2]) + _ovs_py_pairwise_sum(values[n2:])


def _ovs_parse_scaled_int(value: Any, name: str, decimals: int, *, allow_negative: bool = False) -> int:
    """Parse exact Decimal/int/str into exact integer units of 10^-decimals (zero decimal import)."""
    if isinstance(value, bool) or value is None or isinstance(value, (float, np.floating)):
        raise ValueError(f"{name} must be exact Decimal, int, or decimal string")
    cls = type(value)
    if isinstance(value, (int, np.integer)):
        s = str(int(value))
    elif (cls.__module__, cls.__name__) == ("decimal", "Decimal"):
        if not value.is_finite():
            raise ValueError(f"{name} must be finite")
        s = format(value, "f")
    elif isinstance(value, str):
        s = value.strip()
    else:
        raise ValueError(f"{name} has unsupported exact numeric type {cls.__name__}")
    if not s:
        raise ValueError(f"{name} is empty")
    neg = False
    if s[0] in "+-":
        neg = s[0] == "-"
        s = s[1:]
    if not s:
        raise ValueError(f"{name} is invalid decimal text")
    exp = 0
    if "e" in s or "E" in s:
        idx = s.lower().find("e")
        mant, exp_s = s[:idx], s[idx + 1 :]
        exp = int(exp_s)
    else:
        mant = s
    if mant.count(".") > 1:
        raise ValueError(f"{name} has multiple decimal points")
    int_p, frac_p = mant.split(".", 1) if "." in mant else (mant, "")
    digits = int_p + frac_p
    if not digits or not digits.isdigit():
        raise ValueError(f"{name} is not valid decimal text")
    shift = decimals + exp - len(frac_p)
    raw = int(digits)
    if shift >= 0:
        scaled = raw * (10**shift)
    else:
        denom = 10 ** (-shift)
        if raw % denom != 0:
            raise ValueError(f"{name} has more than {decimals} fractional decimals")
        scaled = raw // denom
    out = -scaled if neg else scaled
    if not allow_negative and out < 0:
        raise ValueError(f"{name} must be non-negative")
    return out


def _ovs_format_scaled_int(units: int, decimals: int) -> str:
    neg = units < 0
    mag = abs(units)
    scale = 10**decimals
    whole, frac = divmod(mag, scale)
    prefix = "-" if (neg and mag != 0) else ""
    if frac == 0:
        return f"{prefix}{whole}"
    return f"{prefix}{whole}.{frac:0{decimals}d}".rstrip("0")


def _ovs_py_jito_ev(gross: int, c1: int, c2: int, c3: int, floor: int) -> tuple[bool, int]:
    """Exact i128 Python twin of apex_core.eval_jito_ev_lamports."""
    for v in (gross, c1, c2, c3, floor):
        if isinstance(v, bool) or not isinstance(v, int) or v < _OVS_I128_MIN or v > _OVS_I128_MAX:
            return False, _OVS_I128_MIN
    if min(c1, c2, c3, floor) < 0:
        return False, _OVS_I128_MIN
    net = gross - c1 - c2 - c3
    if net <= _OVS_I128_MIN:
        return False, _OVS_I128_MIN
    return net > floor, net


def _ovs_py_hl_alo_maker_price(
    best_bid: Any,
    best_ask: Any,
    is_buy: bool,
    tick: Any,
    sig_figs: int,
    max_decimals: int,
) -> str:
    """Bit-for-bit Python twin of apex_core.hl_alo_maker_price_str."""
    if not isinstance(is_buy, bool):
        raise ValueError("is_buy must be bool")
    if isinstance(sig_figs, bool) or not isinstance(sig_figs, int) or not (1 <= sig_figs <= _OVS_MAX_SIG_FIGS):
        raise ValueError(f"sig_figs must be int in 1..{_OVS_MAX_SIG_FIGS}")
    if (
        isinstance(max_decimals, bool)
        or not isinstance(max_decimals, int)
        or not (0 <= max_decimals <= _OVS_MAX_PRICE_DECIMALS)
    ):
        raise ValueError(f"max_decimals must be int in 0..{_OVS_MAX_PRICE_DECIMALS}")
    bid = _ovs_parse_scaled_int(best_bid, "best_bid", _OVS_MAX_PRICE_DECIMALS)
    ask = _ovs_parse_scaled_int(best_ask, "best_ask", _OVS_MAX_PRICE_DECIMALS)
    step_tick = _ovs_parse_scaled_int(tick, "tick", _OVS_MAX_PRICE_DECIMALS)
    if min(bid, ask, step_tick) <= 0 or max(bid, ask, step_tick) > _OVS_I64_MAX:
        raise ValueError("prices and tick must be positive within i64 price bounds")
    if ask <= bid:
        raise ValueError("best_ask must be strictly greater than best_bid")
    decimals_step = 10 ** (_OVS_MAX_PRICE_DECIMALS - max_decimals)

    def _class_step(digits: int) -> int:
        fig_step = 10 ** min(max(digits - sig_figs, 0), _OVS_MAX_PRICE_DECIMALS)
        return math.lcm(step_tick, max(decimals_step, fig_step))

    snapped: int | None = None
    if is_buy:
        for digits in range(len(str(bid)), 0, -1):
            top = min(bid, 10**digits - 1)
            q = top - (top % _class_step(digits))
            if q >= 10 ** (digits - 1):
                snapped = q
                break
        if snapped is None:
            raise ValueError("snapped price must be positive")
    else:
        for digits in range(len(str(ask)), _OVS_I64_DIGITS + 1):
            bottom = max(ask, 10 ** (digits - 1))
            st = _class_step(digits)
            q = bottom + ((-bottom) % st)
            if q < 10**digits:
                if q > _OVS_I64_MAX:
                    raise ValueError("snapped price out of range")
                snapped = q
                break
        if snapped is None:
            raise ValueError("snapped price out of range")
    return _ovs_format_scaled_int(snapped, _OVS_MAX_PRICE_DECIMALS)


def _ovs_extract_rust_handles(bridge: Any) -> tuple[dict[str, Any] | None, str]:
    """Inspect a bound apex.core_bridge object; return compiled Rust callables or reason."""
    if bridge is None:
        return None, "python: rust bridge not bound (call bind_rust_kernel_bridge(core_bridge))"
    try:
        avail_fn = getattr(bridge, "available", None)
        if not callable(avail_fn) or not avail_fn():
            return None, "python: apex_core not built or switched off (APEX_RUST_CORE=0)"
        core = getattr(bridge, "_core", None)
        speed_route = getattr(bridge, "_speed_route", None)
        if core is None or not callable(speed_route):
            return None, "python: bridge missing required apex_core routing interface"
        hl_alo_fn, hl_why = speed_route("hl_alo")
        if hl_alo_fn is None:
            return None, f"python: hl_alo route inactive ({hl_why})"
        jito_ev_fn, jito_why = speed_route("jito_ev")
        if jito_ev_fn is None:
            return None, f"python: jito_ev route inactive ({jito_why})"
        pw_sum_fn = getattr(core, "pairwise_sum", None)
        if not callable(pw_sum_fn):
            return None, "python: apex_core.pairwise_sum missing"
        ver_fn = getattr(bridge, "version", None)
        ver = ver_fn() if callable(ver_fn) else None
        return {
            "core": core,
            "pairwise_sum": pw_sum_fn,
            "hl_alo": hl_alo_fn,
            "jito_ev": jito_ev_fn,
            "rust_version": ver,
        }, "rust"
    except Exception as exc:
        return None, f"python: rust bridge inspection error ({type(exc).__name__})"


def verify_rust_kernel_parity(bridge: Any) -> dict[str, Any]:
    """Run deterministic 0-tolerance startup self-parity canary across options_vol_surface Rust kernels."""
    handles, why = _ovs_extract_rust_handles(bridge)
    if handles is None:
        return {
            "parity_verified": False,
            "rust_kernel_used": False,
            "engine": "python",
            "kernels": list(RUST_KERNELS),
            "reason": why,
            "vectors_checked": 0,
        }
    vectors_checked = 0
    try:
        pw_vectors = (
            [],
            [0.04],
            [0.0004 * (i + 1) for i in range(7)],
            [(0.94**i) * ((0.015 * math.sin(i + 1)) ** 2) for i in range(32)],
            [(0.94 ** (i % 40)) * ((0.02 * math.cos(i * 0.23)) ** 2) for i in range(180)],
        )
        for vec in pw_vectors:
            buf = np.ascontiguousarray(np.asarray(vec, dtype=np.float64), dtype="<f8").tobytes()
            got = float(handles["pairwise_sum"](buf))
            exp = _ovs_py_pairwise_sum(vec)
            vectors_checked += 1
            if got != exp:
                return {
                    "parity_verified": False,
                    "rust_kernel_used": False,
                    "engine": "python",
                    "kernels": list(RUST_KERNELS),
                    "reason": "python: parity canary mismatch on pairwise_sum",
                    "vectors_checked": vectors_checked,
                }

        alo_vectors = (
            ("0.0415", "0.0425", True, "0.0005", 5, 4),
            ("0.0415", "0.0425", False, "0.0005", 5, 4),
            ("2450.5", "2455.5", True, "0.5", 5, 2),
            ("2450.5", "2455.5", False, "0.5", 5, 2),
        )
        for bid_s, ask_s, is_buy, tick_s, sig_f, max_d in alo_vectors:
            got_s = str(handles["hl_alo"](bid_s, ask_s, is_buy, tick_s, sig_f, max_d))
            exp_s = _ovs_py_hl_alo_maker_price(bid_s, ask_s, is_buy, tick_s, sig_f, max_d)
            vectors_checked += 1
            if got_s != exp_s:
                return {
                    "parity_verified": False,
                    "rust_kernel_used": False,
                    "engine": "python",
                    "kernels": list(RUST_KERNELS),
                    "reason": "python: parity canary mismatch on hl_alo",
                    "vectors_checked": vectors_checked,
                }

        ev_vectors = (
            (20_010_000, 7_100_000, 3_000_000, 500_000, 0),
            (10_600_000, 7_100_000, 3_000_000, 500_000, 0),
            (9_000_000, 7_100_000, 3_000_000, 500_000, 0),
        )
        for gross, c1, c2, c3, floor in ev_vectors:
            got_p, got_n = handles["jito_ev"](gross, c1, c2, c3, floor)
            exp_p, exp_n = _ovs_py_jito_ev(gross, c1, c2, c3, floor)
            vectors_checked += 1
            if (bool(got_p), int(got_n)) != (exp_p, exp_n):
                return {
                    "parity_verified": False,
                    "rust_kernel_used": False,
                    "engine": "python",
                    "kernels": list(RUST_KERNELS),
                    "reason": "python: parity canary mismatch on jito_ev",
                    "vectors_checked": vectors_checked,
                }
    except Exception as exc:
        return {
            "parity_verified": False,
            "rust_kernel_used": False,
            "engine": "python",
            "kernels": list(RUST_KERNELS),
            "reason": f"python: parity canary exception ({type(exc).__name__})",
            "vectors_checked": vectors_checked,
        }

    return {
        "parity_verified": True,
        "rust_kernel_used": True,
        "engine": "rust",
        "rust_version": handles["rust_version"],
        "kernels": list(RUST_KERNELS),
        "reason": "rust",
        "vectors_checked": vectors_checked,
    }


def _ovs_resolve_active_rust(
    rust_bridge: Any = None,
    use_rust: bool = True,
) -> tuple[dict[str, Any] | None, str]:
    if not isinstance(use_rust, bool):
        raise ValueError(f"use_rust must be bool, got {type(use_rust).__name__}")
    if not use_rust:
        return None, "python: exact fallback forced (use_rust=False)"
    bridge = rust_bridge if rust_bridge is not None else _OVS_BOUND_RUST_BRIDGE[0]
    handles, why = _ovs_extract_rust_handles(bridge)
    if handles is None:
        return None, why
    core = handles["core"]
    cached = _OVS_RUST_PARITY_CACHE.get(id(core))
    if cached is not None and cached[0] is core:
        ok, reason = cached[1], cached[2]
    else:
        report = verify_rust_kernel_parity(bridge)
        ok = bool(report["parity_verified"])
        reason = str(report["reason"])
        _OVS_RUST_PARITY_CACHE[id(core)] = (core, ok, reason)
    if not ok:
        return None, reason
    return handles, "rust"


def bind_rust_kernel_bridge(bridge: Any) -> dict[str, Any]:
    """Bind apex.core_bridge and execute mandatory startup self-parity check (fail-closed)."""
    if bridge is None:
        _OVS_BOUND_RUST_BRIDGE[0] = None
        return rust_kernel_status()
    report = verify_rust_kernel_parity(bridge)
    core = getattr(bridge, "_core", None)
    if core is not None:
        _OVS_RUST_PARITY_CACHE[id(core)] = (core, bool(report["parity_verified"]), str(report["reason"]))
    if report["parity_verified"]:
        _OVS_BOUND_RUST_BRIDGE[0] = bridge
    else:
        _OVS_BOUND_RUST_BRIDGE[0] = None
    return report


def unbind_rust_kernel_bridge() -> dict[str, Any]:
    """Clear bound Rust bridge and parity cache (restoring exact Python fallback)."""
    _OVS_BOUND_RUST_BRIDGE[0] = None
    _OVS_RUST_PARITY_CACHE.clear()
    return rust_kernel_status()


def rust_kernel_status(rust_bridge: Any = None) -> dict[str, Any]:
    """Report current options_vol_surface Rust-kernel fast-path availability and parity status."""
    handles, reason = _ovs_resolve_active_rust(rust_bridge=rust_bridge, use_rust=True)
    used = handles is not None
    return {
        "module": WAVE33_OVERLAY_MODULE,
        "engine": "rust" if used else "python",
        "rust_kernel_used": used,
        "rust_version": handles["rust_version"] if used else None,
        "kernels": list(RUST_KERNELS),
        "reason": reason,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
    }


def fast_ewma_vol_and_surface_variance(
    returns: Sequence[float] | np.ndarray,
    *,
    lam: float = 0.94,
    annualization: float = DAYS_PER_YEAR,
    svi_params: SVIParams | Mapping[str, Any] | None = None,
    k_grid: Sequence[float] | np.ndarray | None = None,
    rust_bridge: Any = None,
    use_rust: bool = True,
) -> dict[str, Any]:
    """Rust-accelerated EWMA/realized variance & SVI arbitrage-free surface check (0-tolerance fallback)."""
    arr = np.asarray(returns, dtype=np.float64)
    if arr.ndim != 1 or arr.size < 2 or not np.all(np.isfinite(arr)):
        raise ValueError("returns must be a 1D sequence of >= 2 finite real numbers")
    lam_f = _require_positive(lam, "lam")
    if lam_f >= 1.0:
        raise ValueError(f"lam must lie strictly in (0, 1), got {lam_f!r}")
    ann_f = _require_positive(annualization, "annualization")

    n = int(arr.size)
    sq_list = [float(x * x) for x in arr.tolist()]
    weights_list = [lam_f ** (n - 1 - i) for i in range(n)]
    weighted_sq_list = [weights_list[i] * sq_list[i] for i in range(n)]

    handles, reason = _ovs_resolve_active_rust(rust_bridge=rust_bridge, use_rust=use_rust)
    used_rust = False

    def _sum(seq: Sequence[float]) -> float:
        nonlocal used_rust
        if handles is not None:
            try:
                buf = np.ascontiguousarray(np.asarray(seq, dtype=np.float64), dtype="<f8").tobytes()
                val = float(handles["pairwise_sum"](buf))
                used_rust = True
                return val
            except Exception:
                pass
        return _ovs_py_pairwise_sum(seq)

    realized_var_period = _sum(sq_list) / float(n)
    ewma_weight_sum = _sum(weights_list)
    ewma_var_period = _sum(weighted_sq_list) / ewma_weight_sum
    realized_var_ann = realized_var_period * ann_f
    ewma_var_ann = ewma_var_period * ann_f
    realized_vol_ann = math.sqrt(max(0.0, realized_var_ann))
    ewma_vol_ann = math.sqrt(max(0.0, ewma_var_ann))

    svi_check: dict[str, Any] | None = None
    svi_mean_total_var: float | None = None
    if svi_params is not None:
        grid = (
            np.linspace(DEFAULT_K_GRID_MIN, DEFAULT_K_GRID_MAX, DEFAULT_K_GRID_POINTS)
            if k_grid is None
            else _coerce_k_grid(k_grid)
        )
        svi_check = check_butterfly_no_arb(grid, svi_params)
        w_vals = np.asarray(svi_total_variance(grid, svi_params), dtype=np.float64).tolist()
        svi_mean_total_var = _sum(w_vals) / float(len(w_vals))

    return _to_json_safe(
        {
            "module": WAVE33_OVERLAY_MODULE,
            "schema": WAVE33_OVERLAY_SCHEMA,
            "engine": "rust" if used_rust else "python",
            "rust_kernel_used": used_rust,
            "rust_kernels_invoked": ["pairwise_sum"] if used_rust else [],
            "engine_reason": "rust" if used_rust else reason,
            "n_obs": n,
            "lam": lam_f,
            "realized_var_period": realized_var_period,
            "realized_var_ann": realized_var_ann,
            "realized_vol_ann": realized_vol_ann,
            "ewma_var_period": ewma_var_period,
            "ewma_var_ann": ewma_var_ann,
            "ewma_vol_ann": ewma_vol_ann,
            "svi_butterfly_check": svi_check,
            "svi_mean_total_var": svi_mean_total_var,
            "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE,
        }
    )


def fast_option_quote_and_vrp_gate(
    *,
    best_bid: Any,
    best_ask: Any,
    is_buy: bool,
    tick: Any,
    gross_vrp_bp: Any,
    wing_cost_bp: Any,
    venue_fee_bp: Any,
    slip_bp: Any = "0",
    min_net_vrp_bp: Any = "0",
    sig_figs: int = 5,
    max_decimals: int = 6,
    rust_bridge: Any = None,
    use_rust: bool = True,
) -> dict[str, Any]:
    """Snap passive Deribit option quote via Rust ``hl_alo`` and gate net VRP via Rust ``jito_ev``."""
    bid_u = _ovs_parse_scaled_int(best_bid, "best_bid", _OVS_MAX_PRICE_DECIMALS)
    ask_u = _ovs_parse_scaled_int(best_ask, "best_ask", _OVS_MAX_PRICE_DECIMALS)
    tick_u = _ovs_parse_scaled_int(tick, "tick", _OVS_MAX_PRICE_DECIMALS)
    bid_s = _ovs_format_scaled_int(bid_u, _OVS_MAX_PRICE_DECIMALS)
    ask_s = _ovs_format_scaled_int(ask_u, _OVS_MAX_PRICE_DECIMALS)
    tick_s = _ovs_format_scaled_int(tick_u, _OVS_MAX_PRICE_DECIMALS)

    gross_u = _ovs_parse_scaled_int(gross_vrp_bp, "gross_vrp_bp", 6, allow_negative=True)
    wing_u = _ovs_parse_scaled_int(wing_cost_bp, "wing_cost_bp", 6, allow_negative=False)
    fee_u = _ovs_parse_scaled_int(venue_fee_bp, "venue_fee_bp", 6, allow_negative=False)
    slip_u = _ovs_parse_scaled_int(slip_bp, "slip_bp", 6, allow_negative=False)
    floor_u = _ovs_parse_scaled_int(min_net_vrp_bp, "min_net_vrp_bp", 6, allow_negative=False)

    handles, reason = _ovs_resolve_active_rust(rust_bridge=rust_bridge, use_rust=use_rust)
    invoked: list[str] = []

    passive_price: str | None = None
    if handles is not None:
        try:
            passive_price = str(handles["hl_alo"](bid_s, ask_s, bool(is_buy), tick_s, int(sig_figs), int(max_decimals)))
            invoked.append("hl_alo")
        except Exception:
            passive_price = None
    if passive_price is None:
        passive_price = _ovs_py_hl_alo_maker_price(bid_s, ask_s, bool(is_buy), tick_s, int(sig_figs), int(max_decimals))

    vrp_passed: bool | None = None
    net_u: int | None = None
    if handles is not None:
        try:
            p_raw, n_raw = handles["jito_ev"](gross_u, wing_u, fee_u, slip_u, floor_u)
            vrp_passed, net_u = bool(p_raw), int(n_raw)
            invoked.append("jito_ev")
        except Exception:
            vrp_passed = None
    if vrp_passed is None or net_u is None:
        vrp_passed, net_u = _ovs_py_jito_ev(gross_u, wing_u, fee_u, slip_u, floor_u)

    used_rust = len(invoked) == 2
    return {
        "module": WAVE33_OVERLAY_MODULE,
        "schema": WAVE33_OVERLAY_SCHEMA,
        "engine": "rust" if used_rust else "python",
        "rust_kernel_used": used_rust,
        "rust_kernels_invoked": invoked,
        "engine_reason": "rust" if used_rust else reason,
        "passive_price": passive_price,
        "vrp_passed": bool(vrp_passed),
        "net_vrp_ubp": int(net_u),
        "net_vrp_bp": _ovs_format_scaled_int(int(net_u), 6),
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
    }


def prove_wave33_causality(
    surface_history: Sequence[Mapping[str, Any]] | None = None,
    *,
    cutoff_index: int | None = None,
    rust_bridge: Any = None,
    use_rust: bool = True,
) -> dict[str, Any]:
    """Causal lookahead-shuffling ``prefix_sha256`` proof + leaky negative control."""
    if surface_history is None:
        base_ts = 1_796_000_000_000
        series: list[dict[str, Any]] = []
        for i in range(10):
            iv_base = 0.55 + 0.015 * math.sin(i * 0.7)
            rho_val = -0.35 - 0.02 * (i % 3)
            slices = {}
            for tte_days in (7.0, 30.0, 90.0):
                tte = tte_days / DAYS_PER_YEAR
                iv_t = iv_base + (0.04 if tte_days == 90.0 else (0.02 if tte_days == 30.0 else 0.0))
                w_min = iv_t * iv_t * tte
                b_val = 0.12 * tte
                s_rho = math.sqrt(max(1.0e-12, 1.0 - rho_val * rho_val))
                a_val = w_min - b_val * 0.15 * s_rho
                slices[tte] = SVIParams(a=a_val, b=b_val, rho=rho_val, m=0.0, sigma=0.15)
            series.append({
                "timestamp": base_ts + i * 3_600_000,
                "event_ms": base_ts + i * 3_600_000 - 200,
                "recv_ms": base_ts + i * 3_600_000,
                "slices": slices,
                "realized_vol_30d": 0.48 + 0.01 * (i % 4),
            })
    else:
        series = [dict(s) for s in surface_history]
    if len(series) < 3:
        raise ValueError("prove_wave33_causality requires at least 3 snapshots")
    cut = len(series) // 2 if cutoff_index is None else int(cutoff_index)
    if not (0 <= cut <= len(series) - 2):
        raise ValueError(f"cutoff_index out of range: {cut}")

    mutated = [dict(s) for s in series]
    for idx_off, snap in enumerate(reversed(mutated[cut + 1 :])):
        orig = series[cut + 1 + idx_off]
        shocked = dict(snap)
        shocked["timestamp"] = orig["timestamp"]
        if "event_ms" in orig:
            shocked["event_ms"] = orig["event_ms"]
        if "recv_ms" in orig:
            shocked["recv_ms"] = orig["recv_ms"]
        shocked["realized_vol_30d"] = float(orig.get("realized_vol_30d", 0.50)) + 0.35
        mutated[cut + 1 + idx_off] = shocked

    cfg = VolSurfaceSignalConfig(lookback=10, min_history=3)
    base_sig = generate_vol_surface_signals_causal(series, config=cfg)
    mut_sig = generate_vol_surface_signals_causal(mutated, config=cfg)

    def _ewma_prefix_tag(sigs: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
        ivs = [float(r["iv_30d"]) for r in sigs]
        out = []
        for idx in range(len(sigs)):
            row = dict(sigs[idx])
            if idx >= 2:
                rets = [math.log(max(ivs[j], 1e-6) / max(ivs[j - 1], 1e-6)) for j in range(1, idx + 1)]
                row["ewma_vol_fast"] = fast_ewma_vol_and_surface_variance(
                    rets, rust_bridge=rust_bridge, use_rust=use_rust
                )["ewma_vol_ann"]
            out.append(row)
        return out

    base_full = _ewma_prefix_tag(base_sig)
    mut_full = _ewma_prefix_tag(mut_sig)

    prefix_base = _ovs_pure_sha256_hex(_ovs_canonical_str(base_full[: cut + 1]).encode("utf-8"))
    prefix_mut = _ovs_pure_sha256_hex(_ovs_canonical_str(mut_full[: cut + 1]).encode("utf-8"))
    full_base = _ovs_pure_sha256_hex(_ovs_canonical_str(base_full).encode("utf-8"))
    full_mut = _ovs_pure_sha256_hex(_ovs_canonical_str(mut_full).encode("utf-8"))

    def _leaky_prefix(seq: Sequence[Mapping[str, Any]]) -> str:
        peak = max(float(s.get("realized_vol_30d", 0.5)) for s in seq)
        scaled = [round(float(s.get("realized_vol_30d", 0.5)) / max(peak, 1e-9), 8) for s in seq[: cut + 1]]
        return _ovs_pure_sha256_hex(_ovs_canonical_str(scaled).encode("utf-8"))

    leaky_base = _leaky_prefix(series)
    leaky_mut = _leaky_prefix(mutated)
    prefix_identical = prefix_base == prefix_mut
    full_changed = full_base != full_mut
    leak_detected = leaky_base != leaky_mut
    return _to_json_safe(
        {
            "schema": WAVE33_OVERLAY_SCHEMA,
            "module": WAVE33_OVERLAY_MODULE,
            "causal_invariant_holds": prefix_identical and full_changed,
            "prefix_identical": prefix_identical,
            "full_changed": full_changed,
            "negative_control_detects_lookahead": leak_detected,
            "proof_has_power": prefix_identical and full_changed and leak_detected,
            "cutoff_index": cut,
            "frame_count": len(series),
            "prefix_sha256": prefix_base,
            "full_base_sha256": full_base,
            "full_mutated_sha256": full_mut,
            "leaky_prefix_base_sha256": leaky_base,
            "leaky_prefix_mutated_sha256": leaky_mut,
        }
    )
