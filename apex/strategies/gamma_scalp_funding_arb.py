"""Volatility-Harvesting Options Skew, Whalley-Wilmott/Zakamouline Gamma-Scalping
& Perp Funding-Convexity Engine.

Pure offline, deterministic quantitative engine (Python stdlib + numpy + scipy only):
- Zero network calls, zero disk I/O, zero RNG, zero signing or exchange credentials.
- Strict JSON-safe outputs (finite Python primitives only; never NaN/Inf/numpy scalars).
- Implements the formal mathematical specification in
  ``docs/pending/STRAT_GAMMA_SCALP_FUNDING_ARB.md`` per ``docs/GROUND_TRUTH.md`` §0, §5, §6.

Core Capabilities
-----------------
1. ``bs_greeks``: Exact generalized Black-Scholes and Black-76 pricing & 1st/2nd-order
   Greeks (``price``, ``delta``, ``gamma``, ``vega``, ``theta``, ``vanna``, ``volga``)
   with zero-expiry and extreme-moneyness numerical stability guards.
2. ``compute_whalley_wilmott_band``: Exact Whalley-Wilmott (1997) / Zakamouline (2006)
   asymptotic delta no-trade bandwidth
   ``((3/2) * exp(-r*tau) * lambda * S * Gamma^2 / gamma_risk)^(1/3)``
   minimizing transaction-cost bleed plus unhedged variance.
3. ``select_optimal_delta_hedge_instrument``: Perp funding vs. dated quarterly-future
   basis-roll carry comparator with amortized execution/switch hysteresis to select the
   cheapest delta-hedge leg across call-skew squeezes and put-panic funding regimes.
4. ``score_vol_skew_and_carry_signal_causal``: Strictly causal IV-vs-RV variance risk
   premium + 25D Risk-Reversal skew + 25D Butterfly convexity + perp funding-convexity
   composite signal outputting ``LONG_GAMMA`` / ``SHORT_VRP_CAPPED`` / ``FLAT``,
   mandatory crash/squeeze wing protection requirements, and exact risk-bounded sizing.
5. ``simulate_gamma_scalp_stream_causal``: Strictly causal discrete-time path simulator
   executing Whalley-Wilmott delta re-hedges ONLY when ``|delta_port| > delta_band``,
   charging realistic spread + fee + perp/future carry, and closing an exact zero-residual
   PnL decomposition (``gamma_pnl + theta_pnl + vega_pnl + funding_pnl - hedge_tcost_usd == total_pnl``).
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import math
from typing import Any, Mapping, Sequence

import numpy as np
from scipy.special import ndtri

DAYS_PER_YEAR: float = 365.0
HOURS_PER_YEAR: float = 365.0 * 24.0
BP_PER_UNIT: float = 10_000.0

_SQRT_2: float = math.sqrt(2.0)
_INV_SQRT_2PI: float = 1.0 / math.sqrt(2.0 * math.pi)
_EXPIRY_EPS: float = 1.0e-12
_D1_PDF_ZERO_CUTOFF: float = 40.0

# Venue execution cost defaults aligned with docs/GROUND_TRUTH.md §1.1 & §1.2
# (Hyperliquid base tier 4.5 bp taker / 1.5 bp maker + 2.0 bp top-10 slippage; unverified in venue_profiles.py).
HL_PERP_TAKER_BP: float = 4.5
HL_PERP_MAKER_BP: float = 1.5
HL_TOP10_SLIP_BP: float = 2.0
HL_REST_SLIP_BP: float = 6.0
DEFAULT_PERP_TCOST_BP: float = HL_PERP_TAKER_BP + HL_TOP10_SLIP_BP  # 6.5 bp one-way
DEFAULT_FUTURE_TCOST_BP: float = 7.5  # conservative dated-future taker + half-spread

# Conservative Deribit-realistic option cost constants (options schedule unverified, GROUND_TRUTH.md §1.2).
DERIBIT_OPT_FEE_UNDER_BP: float = 3.0
DERIBIT_OPT_FEE_PREM_CAP: float = 0.125
DERIBIT_OPT_HALF_SPREAD_PCT: float = 0.03
MIN_ORDER_USD_HL: float = 10.0

_VALID_INSTRUMENTS: frozenset[str] = frozenset({"PERP", "QUARTERLY_FUTURE"})
_VALID_STRUCTURES: frozenset[str] = frozenset(
    {
        "LONG_STRADDLE",
        "SHORT_STRADDLE",
        "SHORT_STRADDLE_CAPPED",
        "LONG_CALL",
        "LONG_PUT",
        "SHORT_CALL",
        "SHORT_PUT",
    }
)
_VALID_REBALANCE_MODES: frozenset[str] = frozenset({"boundary", "center"})


# ---------------------------------------------------------------------------
# Internal Validation, Numerics & Strict JSON-Safety Helpers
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
    if abs(x) > _D1_PDF_ZERO_CUTOFF:
        return 0.0
    return math.exp(-0.5 * x * x) * _INV_SQRT_2PI


def _to_json_safe(obj: Any) -> Any:
    """Recursively convert nested containers into strict JSON-safe Python primitives."""
    if obj is None or isinstance(obj, (bool, str)):
        return obj
    if isinstance(obj, np.bool_):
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


def annualize_funding_rate(rate_per_interval: float, interval_hours: float = 1.0) -> float:
    """Annualize a per-settlement funding rate on its venue's exact clock.

    Per ``docs/GROUND_TRUTH.md`` §1.2, rates across venues must be annualized via
    ``rate * (24 / interval_hours) * 365`` where ``interval_hours`` divides 24
    (e.g. 1h Hyperliquid, 4h/8h Binance/Deribit).
    """
    rate = _require_finite(rate_per_interval, "rate_per_interval")
    ih = _require_positive(interval_hours, "interval_hours")
    periods_per_day = 24.0 / ih
    if abs(periods_per_day - round(periods_per_day)) > 1.0e-9 or ih > 24.0:
        raise ValueError(f"interval_hours must divide 24 evenly, got {ih!r}")
    return float(rate * periods_per_day * DAYS_PER_YEAR)


# ---------------------------------------------------------------------------
# 1. Exact Black-Scholes / Black-76 Pricing & 1st/2nd-Order Greeks
# ---------------------------------------------------------------------------


def bs_greeks(
    spot: float,
    strike: float,
    tte_years: float,
    iv: float,
    is_call: bool = True,
    rate: float = 0.0,
    dividend_yield: float = 0.0,
    black76: bool = False,
) -> dict[str, Any]:
    """Compute exact analytical Black-Scholes / Black-76 option price and Greeks.

    Parameters
    ----------
    spot:
        Underlying spot price ``S > 0`` (or forward price ``F > 0`` when ``black76=True``).
    strike:
        Option strike ``K > 0``.
    tte_years:
        Time to expiration in years (``>= 0``). Values ``<= 1e-12`` evaluate the
        continuous expired intrinsic limit with zero singular division.
    iv:
        Annualized implied volatility ``sigma > 0`` (e.g. ``0.65`` for 65%).
    is_call:
        ``True`` for European call, ``False`` for European put.
    rate:
        Continuously compounded risk-free discount rate ``r``.
    dividend_yield:
        Continuous carry / dividend yield ``q`` for generalized Black-Scholes.
        Must be ``0.0`` when ``black76=True`` (Black-76 fixes ``q = rate``).
    black76:
        If ``True``, evaluates Black-76 on forward ``F = spot`` with discount
        factor ``exp(-rate * tte_years)``. When ``rate == 0.0`` and ``dividend_yield == 0.0``,
        Black-Scholes and Black-76 are algebraically identical.

    Returns
    -------
    dict[str, Any]
        Strictly JSON-safe dictionary containing ``price``, ``delta``, ``gamma``,
        ``vega``, ``theta``, ``vanna``, ``volga``, plus diagnostic fields.
    """
    s = _require_positive(spot, "spot")
    k = _require_positive(strike, "strike")
    tau = _require_non_negative(tte_years, "tte_years")
    sig = _require_positive(iv, "iv")
    r = _require_finite(rate, "rate")
    q_in = _require_finite(dividend_yield, "dividend_yield")
    call = bool(is_call)
    b76 = bool(black76)

    if b76:
        if abs(q_in) > 0.0:
            raise ValueError("dividend_yield must be 0.0 when black76=True (Black-76 fixes q = rate)")
        q = r
    else:
        q = q_in

    dr = math.exp(-r * tau)
    dq = math.exp(-q * tau)
    forward = s if b76 else s * math.exp((r - q) * tau)
    sqt = math.sqrt(tau)
    vol_sqt = sig * sqt

    if tau <= _EXPIRY_EPS or vol_sqt <= _EXPIRY_EPS:
        if call:
            intrinsic = max(0.0, s * dq - k * dr)
            if s * dq > k * dr:
                delta = dq
            elif s * dq < k * dr:
                delta = 0.0
            else:
                delta = 0.5 * dq
        else:
            intrinsic = max(0.0, k * dr - s * dq)
            if s * dq < k * dr:
                delta = -dq
            elif s * dq > k * dr:
                delta = 0.0
            else:
                delta = -0.5 * dq

        return _to_json_safe(
            {
                "price": intrinsic,
                "delta": delta,
                "gamma": 0.0,
                "vega": 0.0,
                "theta": 0.0,
                "vanna": 0.0,
                "volga": 0.0,
                "d1": 0.0,
                "d2": 0.0,
                "forward": forward,
                "theta_per_day": 0.0,
                "vega_per_1vol": 0.0,
                "dollar_gamma_1pct": 0.0,
                "is_call": call,
                "black76": b76,
                "expired": True,
            }
        )

    d1 = (math.log(s / k) + (r - q + 0.5 * sig * sig) * tau) / vol_sqt
    d2 = d1 - vol_sqt
    pdf1 = _norm_pdf(d1)

    if call:
        nd1 = _norm_cdf(d1)
        nd2 = _norm_cdf(d2)
        price = max(0.0, s * dq * nd1 - k * dr * nd2)
        delta = dq * nd1
        theta_carry = q * s * dq * nd1 - r * k * dr * nd2
    else:
        n_neg_d1 = _norm_cdf(-d1)
        n_neg_d2 = _norm_cdf(-d2)
        price = max(0.0, k * dr * n_neg_d2 - s * dq * n_neg_d1)
        delta = -dq * n_neg_d1
        theta_carry = -q * s * dq * n_neg_d1 + r * k * dr * n_neg_d2

    if pdf1 == 0.0:
        gamma = 0.0
        vega = 0.0
        vanna = 0.0
        volga = 0.0
        theta = theta_carry
    else:
        gamma = (dq * pdf1) / (s * vol_sqt)
        vega = s * dq * pdf1 * sqt
        vanna = -dq * pdf1 * (d2 / sig)
        volga = vega * (d1 * d2 / sig)
        theta = -(s * dq * pdf1 * sig) / (2.0 * sqt) + theta_carry

    return _to_json_safe(
        {
            "price": price,
            "delta": delta,
            "gamma": gamma,
            "vega": vega,
            "theta": theta,
            "vanna": vanna,
            "volga": volga,
            "d1": d1,
            "d2": d2,
            "forward": forward,
            "theta_per_day": theta / DAYS_PER_YEAR,
            "vega_per_1vol": vega / 100.0,
            "dollar_gamma_1pct": 0.5 * gamma * (0.01 * s) * (0.01 * s),
            "is_call": call,
            "black76": b76,
            "expired": False,
        }
    )


# ---------------------------------------------------------------------------
# 2. Exact Whalley-Wilmott / Zakamouline Asymptotic No-Trade Bandwidth
# ---------------------------------------------------------------------------


def compute_whalley_wilmott_band(
    spot: float,
    portfolio_gamma: float,
    lambda_cost: float,
    gamma_risk: float,
    rate: float = 0.0,
    tte_years: float = 0.0,
    *,
    iv: float | None = None,
    max_band: float | None = None,
) -> dict[str, Any]:
    """Compute the exact Whalley-Wilmott (1997) / Zakamouline (2006) delta no-trade band.

    Formula:
        delta_band = ((3 / 2) * exp(-rate * tte_years) * lambda_cost * spot * Gamma^2 / gamma_risk)^(1/3)

    Units:
      - ``spot``: USD / coin
      - ``portfolio_gamma``: coin^2 / USD (signed portfolio gamma d^2 V_USD / dS^2)
      - ``lambda_cost``: dimensionless one-way proportional transaction cost (e.g. 6.5e-4 for 6.5 bp)
      - ``gamma_risk``: absolute CARA risk aversion in USD^-1 (A_rel / equity_usd)
      - ``delta_band``: coins (half-width of the optimal reflecting delta corridor)

    If ``iv`` and ``tte_years > 0`` are supplied, also reports Zakamouline's (2006)
    linear finite-horizon offset ``H_0 = lambda_cost / (gamma_risk * spot * iv^2 * tte_years)``
    while keeping ``delta_band`` equal to the exact leading Whalley-Wilmott cube-root law.
    """
    s = _require_positive(spot, "spot")
    gam = _require_finite(portfolio_gamma, "portfolio_gamma")
    lam = _require_non_negative(lambda_cost, "lambda_cost")
    g_risk = _require_positive(gamma_risk, "gamma_risk")
    r = _require_finite(rate, "rate")
    tau = _require_non_negative(tte_years, "tte_years")

    if max_band is not None:
        cap = _require_non_negative(max_band, "max_band")
    else:
        cap = None

    disc = math.exp(-r * tau)
    if lam == 0.0 or gam == 0.0:
        band_uncapped = 0.0
    else:
        arg = 1.5 * disc * lam * s * (gam * gam) / g_risk
        band_uncapped = math.cbrt(arg)

    if iv is not None and tau > _EXPIRY_EPS and lam > 0.0:
        sig = _require_positive(iv, "iv")
        zak_offset = lam / (g_risk * s * sig * sig * tau)
    else:
        if iv is not None:
            _require_positive(iv, "iv")
        zak_offset = 0.0

    capped = False
    band = band_uncapped
    if cap is not None and band > cap:
        band = cap
        capped = True

    return _to_json_safe(
        {
            "delta_band": band,
            "delta_band_uncapped": band_uncapped,
            "delta_band_usd": band * s,
            "zakamouline_linear_offset": zak_offset,
            "zakamouline_band": band_uncapped + zak_offset,
            "discount_factor": disc,
            "lambda_cost": lam,
            "gamma_risk": g_risk,
            "portfolio_gamma": gam,
            "spot": s,
            "capped": capped,
        }
    )


# ---------------------------------------------------------------------------
# 3. Perp vs. Quarterly Future Optimal Delta-Hedge Instrument Selector
# ---------------------------------------------------------------------------


def select_optimal_delta_hedge_instrument(
    hedge_delta_coins: float,
    perp_funding_rate_ann: float | None = None,
    future_basis_ann: float = 0.0,
    *,
    spot: float | None = None,
    perp_tcost_bp: float = DEFAULT_PERP_TCOST_BP,
    future_tcost_bp: float = DEFAULT_FUTURE_TCOST_BP,
    expected_hold_days: float = 7.0,
    current_instrument: str | None = None,
    switch_buffer_ann: float = 0.005,
    perp_funding_rate_per_interval: float | None = None,
    funding_interval_hours: float = 1.0,
) -> dict[str, Any]:
    """Compare perp funding carry against quarterly-future basis roll to pick the cheapest delta-hedge leg.

    Sign Conventions (``docs/GROUND_TRUTH.md`` §1.1):
      - ``hedge_delta_coins > 0``: LONG delta hedge (pays positive funding / contango basis).
      - ``hedge_delta_coins < 0``: SHORT delta hedge (receives positive funding / contango basis;
        pays negative funding / backwardation basis).
      - ``perp_funding_rate_ann``: annualized perp funding rate (positive = longs pay shorts).
      - ``future_basis_ann``: annualized dated-future basis ``(F/S - 1) / T_fut`` (positive = contango).

    Includes amortized round-trip execution friction (for fresh hedges) or full
    close+open switching friction plus ``switch_buffer_ann`` hysteresis (when
    ``current_instrument`` is provided) so tiny carry differentials never churn.
    """
    h_coins = _require_finite(hedge_delta_coins, "hedge_delta_coins")
    basis_ann = _require_finite(future_basis_ann, "future_basis_ann")
    p_bp = _require_non_negative(perp_tcost_bp, "perp_tcost_bp")
    f_bp = _require_non_negative(future_tcost_bp, "future_tcost_bp")
    hold_days = _require_positive(expected_hold_days, "expected_hold_days")
    buf_ann = _require_non_negative(switch_buffer_ann, "switch_buffer_ann")

    if perp_funding_rate_ann is None:
        if perp_funding_rate_per_interval is None:
            raise ValueError(
                "Must supply either perp_funding_rate_ann or perp_funding_rate_per_interval"
            )
        fund_ann = annualize_funding_rate(perp_funding_rate_per_interval, funding_interval_hours)
    else:
        fund_ann = _require_finite(perp_funding_rate_ann, "perp_funding_rate_ann")

    if spot is not None:
        spot_val = _require_positive(spot, "spot")
    else:
        spot_val = None

    cur_inst: str | None
    if current_instrument is None or current_instrument == "NONE":
        cur_inst = None
    else:
        cur_inst = str(current_instrument).upper()
        if cur_inst not in _VALID_INSTRUMENTS:
            raise ValueError(
                f"current_instrument must be one of {sorted(_VALID_INSTRUMENTS)} or None, got {current_instrument!r}"
            )

    hold_years = hold_days / DAYS_PER_YEAR

    if abs(h_coins) <= 1.0e-12:
        out: dict[str, Any] = {
            "selected_instrument": "NONE",
            "hedge_direction": "FLAT",
            "hedge_delta_coins": 0.0,
            "perp_funding_rate_ann": fund_ann,
            "future_basis_ann": basis_ann,
            "perp_carry_cost_ann": 0.0,
            "future_carry_cost_ann": 0.0,
            "perp_exec_cost_ann": 0.0,
            "future_exec_cost_ann": 0.0,
            "perp_all_in_cost_ann": 0.0,
            "future_all_in_cost_ann": 0.0,
            "annualized_carry_saving": 0.0,
            "annualized_net_saving": 0.0,
            "switched": False,
            "reason": "zero_hedge_delta",
        }
        if spot_val is not None:
            out["hedge_notional_usd"] = 0.0
            out["expected_period_saving_usd"] = 0.0
        return _to_json_safe(out)

    sign_h = 1.0 if h_coins > 0.0 else -1.0
    direction = "LONG" if sign_h > 0.0 else "SHORT"

    # Carry cost (+ = we pay carry; - = we receive carry)
    perp_carry_cost = sign_h * fund_ann
    fut_carry_cost = sign_h * basis_ann

    lam_p = p_bp / BP_PER_UNIT
    lam_f = f_bp / BP_PER_UNIT

    if cur_inst is None:
        perp_exec_cost = (2.0 * lam_p) / hold_years
        fut_exec_cost = (2.0 * lam_f) / hold_years
    elif cur_inst == "PERP":
        perp_exec_cost = 0.0
        fut_exec_cost = ((lam_p + lam_f) / hold_years) + buf_ann
    else:  # cur_inst == "QUARTERLY_FUTURE"
        fut_exec_cost = 0.0
        perp_exec_cost = ((lam_f + lam_p) / hold_years) + buf_ann

    perp_all_in = perp_carry_cost + perp_exec_cost
    fut_all_in = fut_carry_cost + fut_exec_cost

    if fut_all_in < perp_all_in:
        selected = "QUARTERLY_FUTURE"
        carry_saving = perp_carry_cost - fut_carry_cost
        net_saving = perp_all_in - fut_all_in
        reason = (
            "future_cheaper_than_positive_perp_funding"
            if sign_h > 0.0
            else "future_avoids_negative_perp_funding_drag"
        )
    else:
        selected = "PERP"
        carry_saving = fut_carry_cost - perp_carry_cost
        net_saving = fut_all_in - perp_all_in
        if cur_inst == "PERP" and fut_carry_cost < perp_carry_cost:
            reason = "hold_perp_within_switch_hysteresis"
        else:
            reason = (
                "perp_collects_or_saves_carry_long"
                if sign_h > 0.0
                else "perp_collects_or_saves_carry_short"
            )

    switched = bool(cur_inst is not None and selected != cur_inst)

    result: dict[str, Any] = {
        "selected_instrument": selected,
        "hedge_direction": direction,
        "hedge_delta_coins": h_coins,
        "perp_funding_rate_ann": fund_ann,
        "future_basis_ann": basis_ann,
        "perp_carry_cost_ann": perp_carry_cost,
        "future_carry_cost_ann": fut_carry_cost,
        "perp_exec_cost_ann": perp_exec_cost,
        "future_exec_cost_ann": fut_exec_cost,
        "perp_all_in_cost_ann": perp_all_in,
        "future_all_in_cost_ann": fut_all_in,
        "annualized_carry_saving": carry_saving,
        "annualized_net_saving": net_saving,
        "switched": switched,
        "reason": reason,
    }
    if spot_val is not None:
        notional = abs(h_coins) * spot_val
        result["hedge_notional_usd"] = notional
        result["expected_period_saving_usd"] = notional * net_saving * hold_years
    return _to_json_safe(result)


# ---------------------------------------------------------------------------
# 4. Strictly Causal Vol Skew, Butterfly Convexity & Funding-Carry Signal
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class GammaScalpSignalConfig:
    """Configuration for ``score_vol_skew_and_carry_signal_causal``."""

    lookback: int = 20
    min_history: int = 5
    rv_window: int = 14
    bar_hours: float = 24.0
    funding_lag: int = 0
    default_equity_usd: float = 100_000.0
    max_vol_notional_frac: float = 0.05  # GROUND_TRUTH.md §4 mainnet 5% single-asset cap
    vrp_scale: float = 0.12
    long_gamma_vrp_threshold: float = 0.02
    short_vrp_threshold: float = 0.04
    long_gamma_score_threshold: float = 0.20
    short_vrp_score_threshold: float = 0.20
    z_skew_trigger: float = 1.25
    z_extreme: float = 2.25
    funding_calm_cap_ann: float = 0.15
    funding_scale_ann: float = 0.40
    funding_extreme_ann: float = 0.50
    backwardation_block_slope: float = -0.02
    wing_put_delta: float = 0.15
    wing_call_delta: float = 0.15
    wing_put_ratio_base: float = 1.25
    wing_put_ratio_cheap_wings: float = 1.50
    wing_call_ratio: float = 1.00
    max_quote_age_ms: float = 30_000.0
    perp_tcost_bp: float = DEFAULT_PERP_TCOST_BP
    future_tcost_bp: float = DEFAULT_FUTURE_TCOST_BP
    expected_hold_days: float = 7.0

    def __post_init__(self) -> None:
        if self.lookback < 2:
            raise ValueError(f"lookback must be >= 2, got {self.lookback!r}")
        if self.min_history < 2 or self.min_history > self.lookback:
            raise ValueError(f"min_history must lie in [2, lookback], got {self.min_history!r}")
        if self.rv_window < 2:
            raise ValueError(f"rv_window must be >= 2, got {self.rv_window!r}")
        if self.funding_lag < 0:
            raise ValueError(f"funding_lag must be >= 0, got {self.funding_lag!r}")
        _require_positive(self.bar_hours, "bar_hours")
        _require_positive(self.default_equity_usd, "default_equity_usd")
        _require_positive(self.max_vol_notional_frac, "max_vol_notional_frac")
        _require_positive(self.vrp_scale, "vrp_scale")
        _require_non_negative(self.long_gamma_vrp_threshold, "long_gamma_vrp_threshold")
        _require_non_negative(self.short_vrp_threshold, "short_vrp_threshold")
        _require_positive(self.long_gamma_score_threshold, "long_gamma_score_threshold")
        _require_positive(self.short_vrp_score_threshold, "short_vrp_score_threshold")
        _require_positive(self.z_skew_trigger, "z_skew_trigger")
        _require_positive(self.z_extreme, "z_extreme")
        _require_non_negative(self.funding_calm_cap_ann, "funding_calm_cap_ann")
        _require_positive(self.funding_scale_ann, "funding_scale_ann")
        _require_positive(self.funding_extreme_ann, "funding_extreme_ann")
        _require_finite(self.backwardation_block_slope, "backwardation_block_slope")
        _require_non_negative(self.max_quote_age_ms, "max_quote_age_ms")
        _require_non_negative(self.perp_tcost_bp, "perp_tcost_bp")
        _require_non_negative(self.future_tcost_bp, "future_tcost_bp")
        _require_positive(self.expected_hold_days, "expected_hold_days")
        if not (0.01 <= self.wing_put_delta <= 0.45):
            raise ValueError(f"wing_put_delta must lie in [0.01, 0.45], got {self.wing_put_delta!r}")
        if not (0.01 <= self.wing_call_delta <= 0.45):
            raise ValueError(f"wing_call_delta must lie in [0.01, 0.45], got {self.wing_call_delta!r}")
        _require_positive(self.wing_put_ratio_base, "wing_put_ratio_base")
        _require_positive(self.wing_put_ratio_cheap_wings, "wing_put_ratio_cheap_wings")
        _require_positive(self.wing_call_ratio, "wing_call_ratio")

    def to_dict(self) -> dict[str, Any]:
        return _to_json_safe(asdict(self))


def _coerce_signal_config(
    config: GammaScalpSignalConfig | Mapping[str, Any] | None,
) -> GammaScalpSignalConfig:
    if config is None:
        return GammaScalpSignalConfig()
    if isinstance(config, GammaScalpSignalConfig):
        return config
    if isinstance(config, Mapping):
        return GammaScalpSignalConfig(**dict(config))
    raise TypeError(
        f"config must be GammaScalpSignalConfig, mapping, or None, got {type(config).__name__}"
    )


def _causal_zscore(current: float, prior_window: Sequence[float], min_history: int) -> float:
    """Strictly causal sample z-score using ONLY observations strictly before index t."""
    if len(prior_window) < min_history:
        return 0.0
    arr = np.asarray(prior_window, dtype=np.float64)
    mu = float(np.mean(arr))
    sd = float(np.std(arr, ddof=1))
    if sd <= 1.0e-12:
        return 0.0
    return float((current - mu) / sd)


def _extract_obs_funding_ann(obs: Mapping[str, Any]) -> float:
    if "perp_funding_rate_ann" in obs and obs["perp_funding_rate_ann"] is not None:
        return _require_finite(obs["perp_funding_rate_ann"], "perp_funding_rate_ann")
    if "perp_funding_rate" in obs and obs["perp_funding_rate"] is not None:
        ih = float(obs.get("funding_interval_hours", 1.0))
        return annualize_funding_rate(float(obs["perp_funding_rate"]), ih)
    return 0.0


def score_vol_skew_and_carry_signal_causal(
    history: Sequence[Mapping[str, Any]],
    config: GammaScalpSignalConfig | Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Score strictly causal IV-vs-RV VRP, 25D skew/butterfly, and perp funding-convexity signals.

    Processes ``history`` in a single chronological pass where output ``t`` depends
    EXCLUSIVELY on observations ``<= t``:
      - Rolling z-scores of ``RR25``, ``BF25``, ``VRP``, and annualized perp funding
        compare bar ``t`` strictly against prior valid bars ``< t``.
      - Separate clock domains (``event_ms`` vs. ``recv_ms``) gate stale observations
        to ``FLAT`` with zero size.
      - ``SHORT_VRP_CAPPED`` ALWAYS mandates OTM wing crash-hedge protection
        (``wing_hedge_required = True``) and is automatically blocked during extreme
        perp funding, term backwardation, or extreme 25D skew stress.
      - Modifying, scrambling, or truncating any bar strictly after ``t0`` leaves
        every output at ``<= t0`` bit-for-bit identical (``GROUND_TRUTH.md`` §6.5).
    """
    cfg = _coerce_signal_config(config)
    if not isinstance(history, Sequence):
        raise TypeError("history must be a sequence of observation mappings")

    ann_factor = math.sqrt(HOURS_PER_YEAR / cfg.bar_hours)

    rr25_buf: list[float] = []
    bf25_buf: list[float] = []
    vrp_buf: list[float] = []
    fund_buf: list[float] = []
    log_ret_buf: list[float] = []
    raw_funding_history: list[float] = []

    prev_spot: float | None = None
    prev_numeric_ts: float | None = None
    outputs: list[dict[str, Any]] = []

    for idx, obs in enumerate(history):
        if not isinstance(obs, Mapping):
            raise TypeError(f"history[{idx}] must be a mapping, got {type(obs).__name__}")

        ts = obs.get("timestamp", obs.get("as_of", obs.get("event_ms", idx)))
        if _is_finite_number(ts):
            ts_num = float(ts)
            if prev_numeric_ts is not None and ts_num < prev_numeric_ts:
                raise ValueError(
                    f"history must be chronologically non-decreasing: "
                    f"index {idx} timestamp {ts_num} < previous {prev_numeric_ts}"
                )
            prev_numeric_ts = ts_num

        # Separate clock-domain staleness guard (GROUND_TRUTH.md §0.2, §6.1)
        event_ms = obs.get("event_ms")
        recv_ms = obs.get("recv_ms")
        is_stale = False
        quote_age_ms = 0.0
        if event_ms is not None and recv_ms is not None:
            ev_f = _require_finite(event_ms, "event_ms")
            rv_f = _require_finite(recv_ms, "recv_ms")
            quote_age_ms = rv_f - ev_f
            if quote_age_ms < 0.0 or quote_age_ms > cfg.max_quote_age_ms:
                is_stale = True

        spot_raw = obs.get("spot")
        iv_raw = obs.get("atm_iv", obs.get("iv"))
        equity_usd = _require_positive(
            obs.get("equity_usd", cfg.default_equity_usd),
            "equity_usd",
        )

        # Record raw funding for causal lag lookup even if quote is stale
        raw_fund_t = _extract_obs_funding_ann(obs) if not is_stale else (
            raw_funding_history[-1] if raw_funding_history else 0.0
        )
        raw_funding_history.append(raw_fund_t)

        if is_stale or not (_is_finite_number(spot_raw) and float(spot_raw) > 0.0) or not (
            _is_finite_number(iv_raw) and float(iv_raw) > 0.0
        ):
            outputs.append(
                _to_json_safe(
                    {
                        "index": idx,
                        "timestamp": ts,
                        "is_valid": False,
                        "is_stale": bool(is_stale),
                        "quote_age_ms": quote_age_ms,
                        "warmup_complete": len(rr25_buf) >= cfg.min_history,
                        "spot": float(spot_raw) if _is_finite_number(spot_raw) else 0.0,
                        "atm_iv": float(iv_raw) if _is_finite_number(iv_raw) else 0.0,
                        "realized_vol": 0.0,
                        "vrp_vol": 0.0,
                        "vrp_var": 0.0,
                        "vrp_ratio": 0.0,
                        "vrp_z": 0.0,
                        "rr25": 0.0,
                        "bf25": 0.0,
                        "rr25_z": 0.0,
                        "bf25_z": 0.0,
                        "skew_regime": "STALE" if is_stale else "INVALID",
                        "rr25_trade_bias": 0.0,
                        "bf25_convexity_score": 0.0,
                        "perp_funding_rate_ann": 0.0,
                        "future_basis_ann": 0.0,
                        "funding_basis_spread_ann": 0.0,
                        "funding_z": 0.0,
                        "funding_stress": 0.0,
                        "skew_funding_coupling": 0.0,
                        "composite_vol_score": 0.0,
                        "target_exposure": "FLAT",
                        "direction": 0,
                        "wing_hedge_required": False,
                        "wing_put_delta": 0.0,
                        "wing_put_ratio": 0.0,
                        "wing_call_delta": 0.0,
                        "wing_call_ratio": 0.0,
                        "equity_usd": equity_usd,
                        "target_weight_of_equity": 0.0,
                        "target_notional_usd": 0.0,
                        "target_contracts": 0.0,
                        "preferred_long_hedge_instrument": "NONE",
                        "preferred_short_hedge_instrument": "NONE",
                        "reason": "stale_quote_guard" if is_stale else "invalid_market_snapshot",
                    }
                )
            )
            continue

        spot = _require_positive(spot_raw, "spot")
        atm_iv = _require_positive(iv_raw, "atm_iv")

        # Update causal log-return buffer for realized vol fallback
        if prev_spot is not None:
            log_ret_buf.append(math.log(spot / prev_spot))
            if len(log_ret_buf) > cfg.rv_window:
                log_ret_buf.pop(0)
        prev_spot = spot

        rv_raw = obs.get("realized_vol")
        if rv_raw is not None:
            rv = _require_non_negative(rv_raw, "realized_vol")
        elif len(log_ret_buf) >= 2:
            rv = float(np.std(np.asarray(log_ret_buf, dtype=np.float64), ddof=1) * ann_factor)
        else:
            rv = atm_iv  # neutral prior during first bar when RV is not supplied

        # Resolve 25D RR & BF either directly or from (iv_25c, iv_25p)
        if "rr25" in obs and obs["rr25"] is not None:
            rr25 = _require_finite(obs["rr25"], "rr25")
        elif "iv_25c" in obs and "iv_25p" in obs:
            rr25 = _require_positive(obs["iv_25c"], "iv_25c") - _require_positive(obs["iv_25p"], "iv_25p")
        else:
            rr25 = 0.0

        if "bf25" in obs and obs["bf25"] is not None:
            bf25 = _require_finite(obs["bf25"], "bf25")
        elif "iv_25c" in obs and "iv_25p" in obs:
            bf25 = 0.5 * (
                _require_positive(obs["iv_25c"], "iv_25c") + _require_positive(obs["iv_25p"], "iv_25p")
            ) - atm_iv
        else:
            bf25 = 0.0

        # Causal lagged funding (supports archive 1-bar publication lag per GROUND_TRUTH.md §6.1)
        fund_idx = idx - cfg.funding_lag
        fund_ann = raw_funding_history[fund_idx] if fund_idx >= 0 else 0.0
        basis_ann = _require_finite(obs.get("future_basis_ann", 0.0), "future_basis_ann")
        term_slope_raw = obs.get("term_slope")
        term_slope = _require_finite(term_slope_raw, "term_slope") if term_slope_raw is not None else None

        vrp_vol = atm_iv - rv
        vrp_var = (atm_iv * atm_iv) - (rv * rv)
        vrp_ratio = vrp_vol / max(atm_iv, 0.05)

        warmup_complete = len(rr25_buf) >= cfg.min_history
        rr25_z = _causal_zscore(rr25, rr25_buf, cfg.min_history)
        bf25_z = _causal_zscore(bf25, bf25_buf, cfg.min_history)
        vrp_z = _causal_zscore(vrp_vol, vrp_buf, cfg.min_history)
        funding_z = _causal_zscore(fund_ann, fund_buf, cfg.min_history)

        # 25D skew regime & convexity sub-signals
        if (warmup_complete and rr25_z >= cfg.z_skew_trigger) or (rr25 >= 0.06 and fund_ann >= 0.25):
            skew_regime = "CALL_SQUEEZE"
        elif (warmup_complete and rr25_z <= -cfg.z_skew_trigger) or (rr25 <= -0.08 and fund_ann <= -0.10):
            skew_regime = "PUT_PANIC"
        else:
            skew_regime = "BALANCED"

        rr25_trade_bias = (-math.tanh(rr25_z / 2.0)) if warmup_complete else 0.0
        bf25_convexity_score = (-math.tanh(bf25_z / 2.0)) if warmup_complete else 0.0

        # Funding-convexity coupling: extreme absolute funding or aligned skew+funding stress
        funding_stress = math.tanh(
            max(0.0, abs(fund_ann) - cfg.funding_calm_cap_ann) / cfg.funding_scale_ann
        )
        if warmup_complete and abs(rr25) > 1.0e-12 and abs(fund_ann) > 1.0e-12:
            align_sign = (1.0 if rr25 > 0.0 else -1.0) * (1.0 if fund_ann > 0.0 else -1.0)
            coupling_mag = math.tanh(min(abs(rr25_z), abs(funding_z)) / 2.0)
            skew_funding_coupling = align_sign * coupling_mag
        else:
            skew_funding_coupling = 0.0

        # Composite score in [-1, +1]: positive = LONG_GAMMA, negative = SHORT_VRP_CAPPED
        vrp_comp = -math.tanh(vrp_vol / cfg.vrp_scale)
        term_comp = (-math.tanh(term_slope / 0.08)) if term_slope is not None else 0.0
        raw_comp = (
            0.55 * vrp_comp
            + 0.15 * bf25_convexity_score
            + 0.20 * funding_stress
            + 0.10 * term_comp
            + 0.05 * max(0.0, skew_funding_coupling)
        )
        composite_score = float(max(-1.0, min(1.0, raw_comp)))

        # Optimal delta-hedge instrument recommendations for long vs short hedge legs
        long_sel = select_optimal_delta_hedge_instrument(
            hedge_delta_coins=1.0,
            perp_funding_rate_ann=fund_ann,
            future_basis_ann=basis_ann,
            perp_tcost_bp=cfg.perp_tcost_bp,
            future_tcost_bp=cfg.future_tcost_bp,
            expected_hold_days=cfg.expected_hold_days,
        )
        short_sel = select_optimal_delta_hedge_instrument(
            hedge_delta_coins=-1.0,
            perp_funding_rate_ann=fund_ann,
            future_basis_ann=basis_ann,
            perp_tcost_bp=cfg.perp_tcost_bp,
            future_tcost_bp=cfg.future_tcost_bp,
            expected_hold_days=cfg.expected_hold_days,
        )

        # Safety gates & target vol exposure classification
        backwardated = term_slope is not None and term_slope < cfg.backwardation_block_slope
        funding_extreme = abs(fund_ann) >= cfg.funding_extreme_ann
        skew_extreme = warmup_complete and abs(rr25_z) >= cfg.z_extreme

        max_notional_usd = equity_usd * cfg.max_vol_notional_frac

        if (
            vrp_vol <= -cfg.long_gamma_vrp_threshold
            or composite_score >= cfg.long_gamma_score_threshold
            or (funding_extreme and vrp_vol <= 0.02)
            or (backwardated and vrp_vol <= 0.02)
        ):
            target_exposure = "LONG_GAMMA"
            direction = 1
            wing_hedge_required = False
            wing_put_delta = 0.0
            wing_put_ratio = 0.0
            wing_call_delta = 0.0
            wing_call_ratio = 0.0

            strength = max(
                abs(composite_score),
                min(1.0, max(0.0, -vrp_vol) / max(cfg.vrp_scale, 1.0e-6)),
            )
            size_frac = float(max(0.25, min(1.0, strength / 0.55)))
            target_notional_usd = max_notional_usd * size_frac
            reason = (
                "rv_exceeds_iv_gamma_scalp"
                if vrp_vol <= -cfg.long_gamma_vrp_threshold
                else "funding_or_convexity_long_gamma"
            )
        elif (
            vrp_vol >= cfg.short_vrp_threshold
            and composite_score <= -cfg.short_vrp_score_threshold
            and not funding_extreme
            and not backwardated
            and not skew_extreme
        ):
            target_exposure = "SHORT_VRP_CAPPED"
            direction = -1
            # Mandatory crash-put + upside-call wings: never permit naked short gamma.
            wing_hedge_required = True
            wing_put_delta = cfg.wing_put_delta
            cheap_wings = warmup_complete and bf25_z <= -0.25
            wing_put_ratio = cfg.wing_put_ratio_cheap_wings if cheap_wings else cfg.wing_put_ratio_base
            wing_call_delta = cfg.wing_call_delta
            wing_call_ratio = cfg.wing_call_ratio

            strength = min(1.0, abs(composite_score) / 0.60)
            stress_haircut = 1.0 - 0.35 * funding_stress
            size_frac = float(max(0.20, min(1.0, strength * stress_haircut)))
            target_notional_usd = max_notional_usd * size_frac
            reason = "calm_positive_vrp_capped_short_vol"
        else:
            target_exposure = "FLAT"
            direction = 0
            wing_hedge_required = False
            wing_put_delta = 0.0
            wing_put_ratio = 0.0
            wing_call_delta = 0.0
            wing_call_ratio = 0.0
            target_notional_usd = 0.0
            if vrp_vol >= cfg.short_vrp_threshold and (funding_extreme or backwardated or skew_extreme):
                reason = "short_vrp_blocked_by_stress_guard"
            else:
                reason = "neutral_vol_edge"

        target_weight = target_notional_usd / equity_usd
        target_contracts = target_notional_usd / spot

        outputs.append(
            _to_json_safe(
                {
                    "index": idx,
                    "timestamp": ts,
                    "is_valid": True,
                    "is_stale": False,
                    "quote_age_ms": quote_age_ms,
                    "warmup_complete": warmup_complete,
                    "spot": spot,
                    "atm_iv": atm_iv,
                    "realized_vol": rv,
                    "vrp_vol": vrp_vol,
                    "vrp_var": vrp_var,
                    "vrp_ratio": vrp_ratio,
                    "vrp_z": vrp_z,
                    "rr25": rr25,
                    "bf25": bf25,
                    "rr25_z": rr25_z,
                    "bf25_z": bf25_z,
                    "skew_regime": skew_regime,
                    "rr25_trade_bias": rr25_trade_bias,
                    "bf25_convexity_score": bf25_convexity_score,
                    "perp_funding_rate_ann": fund_ann,
                    "future_basis_ann": basis_ann,
                    "funding_basis_spread_ann": fund_ann - basis_ann,
                    "funding_z": funding_z,
                    "funding_stress": funding_stress,
                    "skew_funding_coupling": skew_funding_coupling,
                    "composite_vol_score": composite_score,
                    "target_exposure": target_exposure,
                    "direction": direction,
                    "wing_hedge_required": wing_hedge_required,
                    "wing_put_delta": wing_put_delta,
                    "wing_put_ratio": wing_put_ratio,
                    "wing_call_delta": wing_call_delta,
                    "wing_call_ratio": wing_call_ratio,
                    "equity_usd": equity_usd,
                    "target_weight_of_equity": target_weight,
                    "target_notional_usd": target_notional_usd,
                    "target_contracts": target_contracts,
                    "preferred_long_hedge_instrument": long_sel["selected_instrument"],
                    "preferred_short_hedge_instrument": short_sel["selected_instrument"],
                    "reason": reason,
                }
            )
        )

        # Update strictly causal rolling buffers ONLY AFTER emitting bar t
        rr25_buf.append(rr25)
        bf25_buf.append(bf25)
        vrp_buf.append(vrp_vol)
        fund_buf.append(fund_ann)
        if len(rr25_buf) > cfg.lookback:
            rr25_buf.pop(0)
            bf25_buf.pop(0)
            vrp_buf.pop(0)
            fund_buf.pop(0)

    return outputs


# ---------------------------------------------------------------------------
# 5. Strictly Causal Discrete-Time Gamma-Scalping & Funding Path Simulator
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _OptionLeg:
    qty: float
    strike: float
    is_call: bool
    iv_offset: float = 0.0


@dataclass(frozen=True)
class GammaScalpSimConfig:
    """Configuration for ``simulate_gamma_scalp_stream_causal``."""

    position_structure: str = "LONG_STRADDLE"
    contracts: float = 1.0
    initial_tte_days: float = 30.0
    bar_hours: float = 1.0
    strike: float | None = None
    rate: float = 0.0
    black76: bool = False
    gamma_risk: float = 2.0e-5
    perp_fee_bp: float = HL_PERP_TAKER_BP
    perp_half_spread_bp: float = HL_TOP10_SLIP_BP
    future_fee_bp: float = 5.0
    future_half_spread_bp: float = 2.5
    use_whalley_wilmott: bool = True
    rebalance_mode: str = "boundary"
    max_delta_band: float | None = None
    dynamic_hedge_selection: bool = False
    default_hedge_instrument: str = "PERP"
    expected_hold_days: float = 7.0
    switch_buffer_ann: float = 0.005
    min_order_usd: float = 0.0
    wing_put_delta: float = 0.15
    wing_call_delta: float = 0.15
    wing_put_ratio: float = 1.25
    wing_call_ratio: float = 1.00
    wing_iv_offset: float = 0.0
    auto_roll: bool = False
    roll_dte_days: float = 2.0

    def __post_init__(self) -> None:
        struct = str(self.position_structure).upper()
        if struct not in _VALID_STRUCTURES:
            raise ValueError(
                f"position_structure must be one of {sorted(_VALID_STRUCTURES)}, got {self.position_structure!r}"
            )
        object.__setattr__(self, "position_structure", struct)

        inst = str(self.default_hedge_instrument).upper()
        if inst not in _VALID_INSTRUMENTS:
            raise ValueError(
                f"default_hedge_instrument must be one of {sorted(_VALID_INSTRUMENTS)}, "
                f"got {self.default_hedge_instrument!r}"
            )
        object.__setattr__(self, "default_hedge_instrument", inst)

        rmode = str(self.rebalance_mode).lower()
        if rmode not in _VALID_REBALANCE_MODES:
            raise ValueError(
                f"rebalance_mode must be one of {sorted(_VALID_REBALANCE_MODES)}, got {self.rebalance_mode!r}"
            )
        object.__setattr__(self, "rebalance_mode", rmode)

        _require_positive(self.contracts, "contracts")
        _require_positive(self.initial_tte_days, "initial_tte_days")
        _require_positive(self.bar_hours, "bar_hours")
        if self.strike is not None:
            _require_positive(self.strike, "strike")
        _require_finite(self.rate, "rate")
        _require_positive(self.gamma_risk, "gamma_risk")
        _require_non_negative(self.perp_fee_bp, "perp_fee_bp")
        _require_non_negative(self.perp_half_spread_bp, "perp_half_spread_bp")
        _require_non_negative(self.future_fee_bp, "future_fee_bp")
        _require_non_negative(self.future_half_spread_bp, "future_half_spread_bp")
        if self.max_delta_band is not None:
            _require_non_negative(self.max_delta_band, "max_delta_band")
        _require_positive(self.expected_hold_days, "expected_hold_days")
        _require_non_negative(self.switch_buffer_ann, "switch_buffer_ann")
        _require_non_negative(self.min_order_usd, "min_order_usd")
        if not (0.01 <= self.wing_put_delta <= 0.45):
            raise ValueError(f"wing_put_delta must lie in [0.01, 0.45], got {self.wing_put_delta!r}")
        if not (0.01 <= self.wing_call_delta <= 0.45):
            raise ValueError(f"wing_call_delta must lie in [0.01, 0.45], got {self.wing_call_delta!r}")
        _require_non_negative(self.wing_put_ratio, "wing_put_ratio")
        _require_non_negative(self.wing_call_ratio, "wing_call_ratio")
        _require_finite(self.wing_iv_offset, "wing_iv_offset")
        _require_non_negative(self.roll_dte_days, "roll_dte_days")
        if self.auto_roll and self.roll_dte_days >= self.initial_tte_days:
            raise ValueError("roll_dte_days must be strictly less than initial_tte_days when auto_roll=True")

    def to_dict(self) -> dict[str, Any]:
        return _to_json_safe(asdict(self))


def _coerce_sim_config(
    config: GammaScalpSimConfig | Mapping[str, Any] | None,
) -> GammaScalpSimConfig:
    if config is None:
        return GammaScalpSimConfig()
    if isinstance(config, GammaScalpSimConfig):
        return config
    if isinstance(config, Mapping):
        return GammaScalpSimConfig(**dict(config))
    raise TypeError(
        f"config must be GammaScalpSimConfig, mapping, or None, got {type(config).__name__}"
    )


def _strike_for_abs_delta(
    spot: float,
    tte_years: float,
    iv: float,
    abs_delta: float,
    is_call: bool,
    rate: float,
    black76: bool,
) -> float:
    """Closed-form strike K giving |Delta(S, K, tau, iv)| == abs_delta."""
    q = rate if black76 else 0.0
    adj = min(0.999999, max(1.0e-6, abs_delta * math.exp(q * tte_years)))
    d1 = float(ndtri(adj)) if is_call else float(-ndtri(adj))
    vol_sqt = iv * math.sqrt(tte_years)
    return float(spot * math.exp((rate - q + 0.5 * iv * iv) * tte_years - d1 * vol_sqt))


def _build_option_legs(
    spot: float,
    iv: float,
    tte_years: float,
    cfg: GammaScalpSimConfig,
) -> list[_OptionLeg]:
    k_atm = float(cfg.strike) if cfg.strike is not None else spot
    q = float(cfg.contracts)
    st = cfg.position_structure
    if st == "LONG_STRADDLE":
        return [_OptionLeg(q, k_atm, True, 0.0), _OptionLeg(q, k_atm, False, 0.0)]
    if st == "SHORT_STRADDLE":
        return [_OptionLeg(-q, k_atm, True, 0.0), _OptionLeg(-q, k_atm, False, 0.0)]
    if st == "SHORT_STRADDLE_CAPPED":
        legs = [_OptionLeg(-q, k_atm, True, 0.0), _OptionLeg(-q, k_atm, False, 0.0)]
        iv_wing = max(0.05, iv + cfg.wing_iv_offset)
        if cfg.wing_put_ratio > 0.0:
            k_put = _strike_for_abs_delta(
                spot, tte_years, iv_wing, cfg.wing_put_delta, False, cfg.rate, cfg.black76
            )
            legs.append(_OptionLeg(q * cfg.wing_put_ratio, k_put, False, cfg.wing_iv_offset))
        if cfg.wing_call_ratio > 0.0:
            k_call = _strike_for_abs_delta(
                spot, tte_years, iv_wing, cfg.wing_call_delta, True, cfg.rate, cfg.black76
            )
            legs.append(_OptionLeg(q * cfg.wing_call_ratio, k_call, True, cfg.wing_iv_offset))
        return legs
    if st == "LONG_CALL":
        return [_OptionLeg(q, k_atm, True, 0.0)]
    if st == "LONG_PUT":
        return [_OptionLeg(q, k_atm, False, 0.0)]
    if st == "SHORT_CALL":
        return [_OptionLeg(-q, k_atm, True, 0.0)]
    return [_OptionLeg(-q, k_atm, False, 0.0)]


def _price_and_greeks_legs(
    legs: Sequence[_OptionLeg],
    spot: float,
    iv_atm: float,
    tte_years: float,
    rate: float,
    black76: bool,
) -> dict[str, float]:
    value = 0.0
    delta = 0.0
    gamma = 0.0
    vega = 0.0
    theta = 0.0
    vanna = 0.0
    volga = 0.0
    for leg in legs:
        leg_iv = max(0.01, iv_atm + leg.iv_offset)
        g = bs_greeks(
            spot=spot,
            strike=leg.strike,
            tte_years=tte_years,
            iv=leg_iv,
            is_call=leg.is_call,
            rate=rate,
            black76=black76,
        )
        value += leg.qty * float(g["price"])
        delta += leg.qty * float(g["delta"])
        gamma += leg.qty * float(g["gamma"])
        vega += leg.qty * float(g["vega"])
        theta += leg.qty * float(g["theta"])
        vanna += leg.qty * float(g["vanna"])
        volga += leg.qty * float(g["volga"])
    return {
        "value": value,
        "delta": delta,
        "gamma": gamma,
        "vega": vega,
        "theta": theta,
        "vanna": vanna,
        "volga": volga,
    }


def _estimate_option_legs_tcost(
    legs: Sequence[_OptionLeg],
    spot: float,
    iv_atm: float,
    tte_years: float,
    rate: float,
    black76: bool,
) -> float:
    """Deribit-realistic one-way fee + half-spread cost across all option legs (USD)."""
    total = 0.0
    for leg in legs:
        leg_iv = max(0.01, iv_atm + leg.iv_offset)
        px = float(
            bs_greeks(
                spot=spot,
                strike=leg.strike,
                tte_years=tte_years,
                iv=leg_iv,
                is_call=leg.is_call,
                rate=rate,
                black76=black76,
            )["price"]
        )
        fee = min((DERIBIT_OPT_FEE_UNDER_BP / BP_PER_UNIT) * spot, DERIBIT_OPT_FEE_PREM_CAP * px)
        half_spread = DERIBIT_OPT_HALF_SPREAD_PCT * px
        total += abs(leg.qty) * (fee + half_spread)
    return float(total)


def _instrument_lambda(instrument: str, cfg: GammaScalpSimConfig) -> float:
    if instrument == "QUARTERLY_FUTURE":
        return (cfg.future_fee_bp + cfg.future_half_spread_bp) / BP_PER_UNIT
    return (cfg.perp_fee_bp + cfg.perp_half_spread_bp) / BP_PER_UNIT


def _extract_bar_dt_years(bar: Mapping[str, Any], default_dt_years: float) -> float:
    if "dt_years" in bar and bar["dt_years"] is not None:
        return _require_positive(bar["dt_years"], "dt_years")
    if "bar_hours" in bar and bar["bar_hours"] is not None:
        return _require_positive(bar["bar_hours"], "bar_hours") / HOURS_PER_YEAR
    return default_dt_years


def _extract_bar_funding_ann(bar: Mapping[str, Any], dt_years: float) -> float:
    if "perp_funding_rate_ann" in bar and bar["perp_funding_rate_ann"] is not None:
        return _require_finite(bar["perp_funding_rate_ann"], "perp_funding_rate_ann")
    if "perp_funding_rate_bar" in bar and bar["perp_funding_rate_bar"] is not None:
        return _require_finite(bar["perp_funding_rate_bar"], "perp_funding_rate_bar") / dt_years
    if "perp_funding_rate" in bar and bar["perp_funding_rate"] is not None:
        ih = float(bar.get("funding_interval_hours", 1.0))
        return annualize_funding_rate(float(bar["perp_funding_rate"]), ih)
    return 0.0


def simulate_gamma_scalp_stream_causal(
    bars: Sequence[Mapping[str, Any]],
    config: GammaScalpSimConfig | Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Strictly causal discrete-time gamma-scalping & funding-carry path simulator.

    Executes delta re-hedges ONLY when ``|delta_port| > delta_band`` (using exact
    Whalley-Wilmott reflecting boundaries by default, or naive bar-by-bar hedging
    when ``use_whalley_wilmott=False``), pays realistic spread + fee + perp/future
    carry on every bar, and reports an exact zero-residual PnL decomposition:

        gamma_pnl + theta_pnl + vega_pnl + funding_pnl - hedge_tcost_usd == total_pnl

    at every single step and in cumulative path totals.
    """
    cfg = _coerce_sim_config(config)
    if not isinstance(bars, Sequence) or len(bars) == 0:
        raise ValueError("bars must be a non-empty sequence of market bar mappings")

    default_dt_years = cfg.bar_hours / HOURS_PER_YEAR
    perp_tcost_bp = cfg.perp_fee_bp + cfg.perp_half_spread_bp
    future_tcost_bp = cfg.future_fee_bp + cfg.future_half_spread_bp
    initial_tte_years = cfg.initial_tte_days / DAYS_PER_YEAR
    roll_tte_years = cfg.roll_dte_days / DAYS_PER_YEAR

    # Validate chronological ordering & initialize at bar 0 strictly causally
    first = bars[0]
    if not isinstance(first, Mapping):
        raise TypeError(f"bars[0] must be a mapping, got {type(first).__name__}")

    s_prev = _require_positive(first["spot"], "bars[0]['spot']")
    iv_prev = _require_positive(first.get("iv", first.get("atm_iv")), "bars[0]['iv']")
    ts0 = first.get("timestamp", first.get("event_ms", 0))
    prev_numeric_ts: float | None = float(ts0) if _is_finite_number(ts0) else None
    dt0 = _extract_bar_dt_years(first, default_dt_years)
    f_ann0 = _extract_bar_funding_ann(first, dt0)
    b_ann0 = _require_finite(first.get("future_basis_ann", 0.0), "bars[0]['future_basis_ann']")

    tte_prev = initial_tte_years
    legs = _build_option_legs(s_prev, iv_prev, tte_prev, cfg)
    g0 = _price_and_greeks_legs(legs, s_prev, iv_prev, tte_prev, cfg.rate, cfg.black76)
    option_tcost_usd = _estimate_option_legs_tcost(legs, s_prev, iv_prev, tte_prev, cfg.rate, cfg.black76)

    # Initial hedge instrument selection
    if cfg.dynamic_hedge_selection and abs(g0["delta"]) > 1.0e-12:
        sel0 = select_optimal_delta_hedge_instrument(
            hedge_delta_coins=-g0["delta"],
            perp_funding_rate_ann=f_ann0,
            future_basis_ann=b_ann0,
            perp_tcost_bp=perp_tcost_bp,
            future_tcost_bp=future_tcost_bp,
            expected_hold_days=cfg.expected_hold_days,
            current_instrument=None,
            switch_buffer_ann=cfg.switch_buffer_ann,
        )
        active_inst = str(sel0["selected_instrument"])
        if active_inst not in _VALID_INSTRUMENTS:
            active_inst = cfg.default_hedge_instrument
    else:
        active_inst = cfg.default_hedge_instrument

    lam0 = _instrument_lambda(active_inst, cfg)
    if cfg.use_whalley_wilmott:
        band0 = float(
            compute_whalley_wilmott_band(
                spot=s_prev,
                portfolio_gamma=g0["gamma"],
                lambda_cost=lam0,
                gamma_risk=cfg.gamma_risk,
                rate=cfg.rate,
                tte_years=tte_prev,
                max_band=cfg.max_delta_band,
            )["delta_band"]
        )
    else:
        band0 = 0.0

    # Initial delta hedge at bar 0 if initial delta breaches band
    h_prev = 0.0
    hedge_trade0 = 0.0
    hedge_tcost0 = 0.0
    rehedged0 = False
    pre_delta0 = g0["delta"]
    if abs(pre_delta0) > band0:
        if cfg.rebalance_mode == "center":
            h_target0 = -g0["delta"]
        else:
            edge0 = band0 if pre_delta0 > 0.0 else -band0
            h_target0 = edge0 - g0["delta"]
        trade0 = h_target0 - h_prev
        if abs(trade0) * s_prev >= cfg.min_order_usd:
            h_prev = h_target0
            hedge_trade0 = trade0
            hedge_tcost0 = abs(trade0) * s_prev * lam0
            rehedged0 = True

    post_delta0 = g0["delta"] + h_prev
    total_pnl0 = -hedge_tcost0

    # Running accumulators
    cum_gamma_pnl = 0.0
    cum_theta_pnl = 0.0
    cum_vega_pnl = 0.0
    cum_funding_pnl = 0.0
    cum_perp_funding_pnl = 0.0
    cum_future_roll_pnl = 0.0
    cum_hedge_tcost = hedge_tcost0
    cum_total_pnl = total_pnl0
    cum_option_mtm = 0.0
    cum_hedge_mtm = 0.0
    cum_gamma_taylor = 0.0
    cum_theta_taylor = 0.0
    cum_vega_taylor = 0.0
    cum_band_delta_pnl = 0.0
    cum_higher_order_spot = 0.0
    total_turnover_usd = abs(hedge_trade0) * s_prev

    n_rehedges = 1 if rehedged0 else 0
    n_rolls = 0
    n_switches = 0
    perp_bars = 1 if active_inst == "PERP" else 0
    future_bars = 1 if active_inst == "QUARTERLY_FUTURE" else 0
    band_sum = band0
    max_abs_res_delta = abs(post_delta0)
    peak_pnl = max(0.0, cum_total_pnl)
    max_drawdown = max(0.0, peak_pnl - cum_total_pnl)

    log_returns: list[float] = []
    dt_list: list[float] = []
    iv_list: list[float] = [iv_prev]

    steps: list[dict[str, Any]] = [
        {
            "index": 0,
            "timestamp": ts0,
            "spot": s_prev,
            "iv": iv_prev,
            "tte_years": tte_prev,
            "option_value_usd": g0["value"],
            "opt_delta": g0["delta"],
            "opt_gamma": g0["gamma"],
            "opt_vega": g0["vega"],
            "opt_theta": g0["theta"],
            "hedge_position_coins": h_prev,
            "pre_hedge_port_delta": pre_delta0,
            "post_hedge_port_delta": post_delta0,
            "delta_band": band0,
            "rehedged": rehedged0,
            "hedge_trade_coins": hedge_trade0,
            "hedge_instrument": active_inst,
            "switched_instrument": False,
            "rolled": False,
            "gamma_pnl": 0.0,
            "theta_pnl": 0.0,
            "vega_pnl": 0.0,
            "funding_pnl": 0.0,
            "hedge_tcost_usd": hedge_tcost0,
            "total_pnl": total_pnl0,
            "cumulative_total_pnl": cum_total_pnl,
            "attribution_residual_usd": 0.0,
        }
    ]

    g_prev = g0

    for idx in range(1, len(bars)):
        bar = bars[idx]
        if not isinstance(bar, Mapping):
            raise TypeError(f"bars[{idx}] must be a mapping, got {type(bar).__name__}")

        ts = bar.get("timestamp", bar.get("event_ms", idx))
        if _is_finite_number(ts):
            ts_num = float(ts)
            if prev_numeric_ts is not None and ts_num < prev_numeric_ts:
                raise ValueError(
                    f"bars must be chronologically non-decreasing: "
                    f"index {idx} timestamp {ts_num} < previous {prev_numeric_ts}"
                )
            prev_numeric_ts = ts_num

        s_curr = _require_positive(bar["spot"], f"bars[{idx}]['spot']")
        iv_curr = _require_positive(bar.get("iv", bar.get("atm_iv")), f"bars[{idx}]['iv']")
        dt_years = _extract_bar_dt_years(bar, default_dt_years)
        f_ann = _extract_bar_funding_ann(bar, dt_years)
        b_ann = _require_finite(bar.get("future_basis_ann", 0.0), f"bars[{idx}]['future_basis_ann']")

        tte_curr = max(0.0, tte_prev - dt_years)
        ds = s_curr - s_prev
        d_iv = iv_curr - iv_prev
        log_returns.append(math.log(s_curr / s_prev))
        dt_list.append(dt_years)
        iv_list.append(iv_curr)

        # Exact zero-residual 3-step sequential repricing on the held option legs
        v_prev = g_prev["value"]
        v_after_time = _price_and_greeks_legs(legs, s_prev, iv_prev, tte_curr, cfg.rate, cfg.black76)["value"]
        v_after_spot = _price_and_greeks_legs(legs, s_curr, iv_prev, tte_curr, cfg.rate, cfg.black76)["value"]
        g_curr_pre_roll = _price_and_greeks_legs(legs, s_curr, iv_curr, tte_curr, cfg.rate, cfg.black76)
        v_curr_pre_roll = g_curr_pre_roll["value"]

        theta_pnl = v_after_time - v_prev
        hedge_mtm = h_prev * ds
        gamma_pnl = (v_after_spot - v_after_time) + hedge_mtm
        vega_pnl = v_curr_pre_roll - v_after_spot
        option_mtm = v_curr_pre_roll - v_prev

        # Taylor attribution diagnostics (for analytical auditability alongside exact repricing)
        gamma_taylor = 0.5 * g_prev["gamma"] * ds * ds
        band_delta_pnl = (g_prev["delta"] + h_prev) * ds
        higher_order_spot = gamma_pnl - gamma_taylor - band_delta_pnl
        theta_taylor = g_prev["theta"] * dt_years
        vega_taylor = g_prev["vega"] * d_iv

        # Carry PnL on held hedge position h_prev over interval (t-1 -> t) using held instrument
        if active_inst == "QUARTERLY_FUTURE":
            funding_pnl = -h_prev * s_curr * (b_ann * dt_years)
            perp_f_pnl = 0.0
            fut_r_pnl = funding_pnl
        else:
            funding_pnl = -h_prev * s_curr * (f_ann * dt_years)
            perp_f_pnl = funding_pnl
            fut_r_pnl = 0.0

        # Optional auto-roll AFTER marking expiring legs cleanly at close of bar t
        rolled = False
        g_curr = g_curr_pre_roll
        if cfg.auto_roll and tte_curr <= roll_tte_years:
            option_tcost_usd += _estimate_option_legs_tcost(
                legs, s_curr, iv_curr, tte_curr, cfg.rate, cfg.black76
            )
            tte_curr = initial_tte_years
            legs = _build_option_legs(s_curr, iv_curr, tte_curr, cfg)
            g_curr = _price_and_greeks_legs(legs, s_curr, iv_curr, tte_curr, cfg.rate, cfg.black76)
            option_tcost_usd += _estimate_option_legs_tcost(
                legs, s_curr, iv_curr, tte_curr, cfg.rate, cfg.black76
            )
            rolled = True
            n_rolls += 1

        # Strictly causal instrument selection for next interval (t -> t+1)
        prev_inst = active_inst
        lam_prev = _instrument_lambda(prev_inst, cfg)
        pre_delta = g_curr["delta"] + h_prev

        # Preview band under current instrument to determine signed hedge exposure direction
        if cfg.use_whalley_wilmott:
            band_preview = float(
                compute_whalley_wilmott_band(
                    spot=s_curr,
                    portfolio_gamma=g_curr["gamma"],
                    lambda_cost=lam_prev,
                    gamma_risk=cfg.gamma_risk,
                    rate=cfg.rate,
                    tte_years=tte_curr,
                    max_band=cfg.max_delta_band,
                )["delta_band"]
            )
        else:
            band_preview = 0.0

        if abs(pre_delta) > band_preview:
            if cfg.rebalance_mode == "center":
                ref_hedge_coins = -g_curr["delta"]
            else:
                edge_p = band_preview if pre_delta > 0.0 else -band_preview
                ref_hedge_coins = edge_p - g_curr["delta"]
        else:
            ref_hedge_coins = h_prev

        if cfg.dynamic_hedge_selection and abs(ref_hedge_coins) > 1.0e-12:
            sel = select_optimal_delta_hedge_instrument(
                hedge_delta_coins=ref_hedge_coins,
                perp_funding_rate_ann=f_ann,
                future_basis_ann=b_ann,
                perp_tcost_bp=perp_tcost_bp,
                future_tcost_bp=future_tcost_bp,
                expected_hold_days=cfg.expected_hold_days,
                current_instrument=prev_inst if abs(h_prev) > 1.0e-12 else None,
                switch_buffer_ann=cfg.switch_buffer_ann,
            )
            cand_inst = str(sel["selected_instrument"])
            new_inst = cand_inst if cand_inst in _VALID_INSTRUMENTS else prev_inst
        else:
            new_inst = prev_inst

        lam_new = _instrument_lambda(new_inst, cfg)
        if cfg.use_whalley_wilmott:
            band_curr = float(
                compute_whalley_wilmott_band(
                    spot=s_curr,
                    portfolio_gamma=g_curr["gamma"],
                    lambda_cost=lam_new,
                    gamma_risk=cfg.gamma_risk,
                    rate=cfg.rate,
                    tte_years=tte_curr,
                    max_band=cfg.max_delta_band,
                )["delta_band"]
            )
        else:
            band_curr = 0.0

        # Execute re-hedge ONLY when |pre_delta| > band_curr (or when switching an active hedge leg)
        switched = bool(new_inst != prev_inst and abs(h_prev) > 1.0e-12)
        need_rehedge = abs(pre_delta) > band_curr

        h_curr = h_prev
        hedge_trade = 0.0
        hedge_tcost = 0.0
        rehedged = False
        turnover_step = 0.0

        if need_rehedge:
            if cfg.rebalance_mode == "center":
                h_target = -g_curr["delta"]
            else:
                edge = band_curr if pre_delta > 0.0 else -band_curr
                h_target = edge - g_curr["delta"]
            trade = h_target - h_prev
            if switched or (abs(trade) * s_curr >= cfg.min_order_usd):
                h_curr = h_target
                hedge_trade = trade
                rehedged = True
                if switched:
                    turnover_step = (abs(h_prev) + abs(h_curr)) * s_curr
                    hedge_tcost = abs(h_prev) * s_curr * lam_prev + abs(h_curr) * s_curr * lam_new
                else:
                    turnover_step = abs(trade) * s_curr
                    hedge_tcost = turnover_step * lam_new
        elif switched:
            # Transfer existing hedge notional from prev_inst to new_inst paying full switch friction
            turnover_step = 2.0 * abs(h_prev) * s_curr
            hedge_tcost = abs(h_prev) * s_curr * (lam_prev + lam_new)

        if switched:
            n_switches += 1
        if rehedged:
            n_rehedges += 1

        active_inst = new_inst
        if active_inst == "PERP":
            perp_bars += 1
        else:
            future_bars += 1

        post_delta = g_curr["delta"] + h_curr
        total_pnl_step = option_mtm + hedge_mtm + funding_pnl - hedge_tcost
        decomp_step = gamma_pnl + theta_pnl + vega_pnl + funding_pnl - hedge_tcost
        residual_step = total_pnl_step - decomp_step

        cum_gamma_pnl += gamma_pnl
        cum_theta_pnl += theta_pnl
        cum_vega_pnl += vega_pnl
        cum_funding_pnl += funding_pnl
        cum_perp_funding_pnl += perp_f_pnl
        cum_future_roll_pnl += fut_r_pnl
        cum_hedge_tcost += hedge_tcost
        cum_total_pnl += total_pnl_step
        cum_option_mtm += option_mtm
        cum_hedge_mtm += hedge_mtm
        cum_gamma_taylor += gamma_taylor
        cum_theta_taylor += theta_taylor
        cum_vega_taylor += vega_taylor
        cum_band_delta_pnl += band_delta_pnl
        cum_higher_order_spot += higher_order_spot
        total_turnover_usd += turnover_step
        band_sum += band_curr
        if abs(post_delta) > max_abs_res_delta:
            max_abs_res_delta = abs(post_delta)
        if cum_total_pnl > peak_pnl:
            peak_pnl = cum_total_pnl
        dd = peak_pnl - cum_total_pnl
        if dd > max_drawdown:
            max_drawdown = dd

        steps.append(
            {
                "index": idx,
                "timestamp": ts,
                "spot": s_curr,
                "iv": iv_curr,
                "tte_years": tte_curr,
                "option_value_usd": g_curr["value"],
                "opt_delta": g_curr["delta"],
                "opt_gamma": g_curr["gamma"],
                "opt_vega": g_curr["vega"],
                "opt_theta": g_curr["theta"],
                "hedge_position_coins": h_curr,
                "pre_hedge_port_delta": pre_delta,
                "post_hedge_port_delta": post_delta,
                "delta_band": band_curr,
                "rehedged": rehedged,
                "hedge_trade_coins": hedge_trade,
                "hedge_instrument": active_inst,
                "switched_instrument": switched,
                "rolled": rolled,
                "gamma_pnl": gamma_pnl,
                "theta_pnl": theta_pnl,
                "vega_pnl": vega_pnl,
                "funding_pnl": funding_pnl,
                "hedge_tcost_usd": hedge_tcost,
                "total_pnl": total_pnl_step,
                "cumulative_total_pnl": cum_total_pnl,
                "attribution_residual_usd": residual_step,
            }
        )

        s_prev = s_curr
        iv_prev = iv_curr
        tte_prev = tte_curr
        h_prev = h_curr
        g_prev = g_curr

    total_time_years = float(sum(dt_list))
    if log_returns and total_time_years > 0.0:
        rv_ann = math.sqrt(sum(r * r for r in log_returns) / total_time_years)
    else:
        rv_ann = 0.0
    mean_iv = float(sum(iv_list) / len(iv_list))

    decomp_total = cum_gamma_pnl + cum_theta_pnl + cum_vega_pnl + cum_funding_pnl - cum_hedge_tcost
    total_residual = cum_total_pnl - decomp_total

    return _to_json_safe(
        {
            "position_structure": cfg.position_structure,
            "use_whalley_wilmott": bool(cfg.use_whalley_wilmott),
            "dynamic_hedge_selection": bool(cfg.dynamic_hedge_selection),
            "n_bars": len(bars),
            "n_rehedges": n_rehedges,
            "n_rolls": n_rolls,
            "n_instrument_switches": n_switches,
            "perp_bars": perp_bars,
            "future_bars": future_bars,
            "gamma_pnl": cum_gamma_pnl,
            "theta_pnl": cum_theta_pnl,
            "vega_pnl": cum_vega_pnl,
            "funding_pnl": cum_funding_pnl,
            "hedge_tcost_usd": cum_hedge_tcost,
            "total_pnl": cum_total_pnl,
            "attribution_residual_usd": total_residual,
            "perp_funding_pnl": cum_perp_funding_pnl,
            "future_roll_pnl": cum_future_roll_pnl,
            "option_mtm_pnl": cum_option_mtm,
            "hedge_mtm_pnl": cum_hedge_mtm,
            "gamma_taylor_pnl": cum_gamma_taylor,
            "theta_taylor_pnl": cum_theta_taylor,
            "vega_taylor_pnl": cum_vega_taylor,
            "band_delta_pnl": cum_band_delta_pnl,
            "higher_order_spot_pnl": cum_higher_order_spot,
            "option_tcost_usd": option_tcost_usd,
            "total_pnl_net_all_costs": cum_total_pnl - option_tcost_usd,
            "total_hedge_turnover_usd": total_turnover_usd,
            "mean_delta_band": band_sum / len(bars),
            "max_abs_residual_delta": max_abs_res_delta,
            "realized_vol_ann": rv_ann,
            "mean_implied_vol_ann": mean_iv,
            "max_drawdown_usd": max_drawdown,
            "steps": steps,
        }
    )
