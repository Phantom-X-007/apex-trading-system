"""Strategy 5: VRP-Funded Carry Tail-Hedge Overlay (`vol_tail_overlay`).

Addresses the #1 portfolio blind spot in docs/IDEA_TRIAGE.md (line 132) & AUDIT_REPORT.md §10.1:
  "What happens to the whole book in a 2022-style crash or crypto-wide funding flip?"
  "No idea prices an option... the notes ask for premium selling, tail protection for the carry book, and term structure."

Mathematical Specification
--------------------------
Pricing Engine (Pure Deterministic Black-Scholes, Zero External Dependencies):
  For underlying spot S > 0, strike K > 0, time to expiry T > 0 (years), risk-free rate r, implied vol sigma > 0:
    d1 = [ln(S/K) + (r + 0.5*sigma^2)*T] / (sigma*sqrt(T))
    d2 = d1 - sigma*sqrt(T)
    Call = S*N(d1) - K*e^{-rT}*N(d2)
    Put  = K*e^{-rT}*N(-d2) - S*N(-d1)
  Greeks: delta, gamma, vega (per 1.0 vol point), theta (per year).

Strategy Structure (Defined-Risk Convex Tail Collar — NEVER Naked Short Gamma!):
  At daily UTC close `t`, using strictly causal trailing realized vol `RV_30d` and `RV_7d` vs live `IV_30d` & `IV_7d`:
    VRP_t   = IV_30d_t - RV_30d_t
    Slope_t = IV_30d_t / IV_7d_t - 1.0          (>0 contango / calm; <=0 backwardation / panic)
  Regime Decision:
    1. CALM / CONTANGO (`VRP_t >= vrp_min` AND `Slope_t > 0` AND `RV_7d <= stress_rv_ratio * RV_30d`):
         - Sell 1 unit of defined-risk 30-delta / 15-delta OTM put spread (or short 30-delta put funded into
           2x long 10-delta 30-day crash puts — net convex in left tail!).
         - Net premium budget funds crash puts cheaply while collecting VRP in normal markets.
    2. STRESS / BACKWARDATION (`Slope_t <= 0` OR `RV_7d > stress_rv_ratio * RV_30d`):
         - Zero out short-vol exposure immediately (no short gamma during a crash!).
         - Retain ONLY long 10-delta crash puts (monetizing ITM crash puts once |delta| >= 0.45 to lock
           crash profit and recycle capital into carry re-entry).

Execution Friction Model (Deribit-Realistic):
  - Option fee per contract: `min(fee_under_bp * 1e-4 * S, fee_prem_cap * option_price)` (Deribit: 3 bp of underlying, capped at 12.5% of premium).
  - Bid-ask half-spread: `spread_pct * option_price` (default 4% of option premium per side on OTM options!).
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Dict, Literal, Optional, Tuple

import numpy as np
import pandas as pd

DERIBIT_FEE_UNDER_BP = 3.0
DERIBIT_FEE_PREM_CAP = 0.125


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _norm_pdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)


@dataclass(frozen=True)
class Greeks:
    price: float
    delta: float
    gamma: float
    vega: float
    theta: float


def bs_greeks(spot: float, strike: float, T: float, sigma: float, opt_type: Literal["call", "put"], r: float = 0.0) -> Greeks:
    """Exact Black-Scholes price and Greeks with clean expiry/edge handling."""
    if spot <= 0 or strike <= 0 or not (math.isfinite(spot) and math.isfinite(strike)):
        raise ValueError("spot and strike must be finite positive numbers")
    if T <= 0 or sigma <= 0:
        intrinsic = max(0.0, spot - strike) if opt_type == "call" else max(0.0, strike - spot)
        delta = (1.0 if spot > strike else 0.0) if opt_type == "call" else (-1.0 if spot < strike else 0.0)
        return Greeks(price=intrinsic, delta=delta, gamma=0.0, vega=0.0, theta=0.0)
    sqt = math.sqrt(T)
    d1 = (math.log(spot / strike) + (r + 0.5 * sigma * sigma) * T) / (sigma * sqt)
    d2 = d1 - sigma * sqt
    disc = math.exp(-r * T)
    pdf1 = _norm_pdf(d1)
    if opt_type == "call":
        price = spot * _norm_cdf(d1) - strike * disc * _norm_cdf(d2)
        delta = _norm_cdf(d1)
        theta = -(spot * pdf1 * sigma) / (2.0 * sqt) - r * strike * disc * _norm_cdf(d2)
    else:
        price = strike * disc * _norm_cdf(-d2) - spot * _norm_cdf(-d1)
        delta = _norm_cdf(d1) - 1.0
        theta = -(spot * pdf1 * sigma) / (2.0 * sqt) + r * strike * disc * _norm_cdf(-d2)
    gamma = pdf1 / (spot * sigma * sqt)
    vega = spot * pdf1 * sqt
    return Greeks(price=max(0.0, price), delta=delta, gamma=gamma, vega=vega, theta=theta)


def strike_for_put_delta(spot: float, T: float, sigma: float, target_abs_delta: float, r: float = 0.0) -> float:
    """Invert Black-Scholes put delta via monotonic bisection to find K with |delta_put(K)| == target_abs_delta."""
    if not (0.01 <= target_abs_delta <= 0.99):
        raise ValueError("target_abs_delta must be in [0.01, 0.99]")
    lo, hi = spot * 0.15, spot * 1.50
    for _ in range(50):
        mid = 0.5 * (lo + hi)
        d = abs(bs_greeks(spot, mid, T, sigma, "put", r).delta)
        if d < target_abs_delta:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


def option_trade_cost(spot: float, option_price: float, qty: float, *, spread_pct: float = 0.04, cost_mult: float = 1.0) -> float:
    """Deribit-realistic one-way execution cost in USD: half-spread + fee capped at 12.5% of option premium."""
    if qty <= 0 or option_price <= 0:
        return 0.0
    fee_per_unit = min(DERIBIT_FEE_UNDER_BP * 1e-4 * spot, DERIBIT_FEE_PREM_CAP * option_price)
    half_spread = spread_pct * option_price
    return abs(qty) * (fee_per_unit + half_spread) * cost_mult


@dataclass(frozen=True)
class TailOverlayConfig:
    vrp_min: float = 0.05               # require IV_30d - RV_30d >= 5 vol points to sell funding spread
    stress_rv_ratio: float = 1.50       # halt short-vol leg when RV_7d > 1.5 * RV_30d
    short_delta: float = 0.30           # 30-delta put sold in calm contango
    long_wing_delta: float = 0.10       # 2x 10-delta crash put bought (convex left tail!)
    wing_ratio: float = 2.0             # 1x2 put backspread -> net long left-tail convexity
    tenor_days: int = 30
    notional_frac: float = 0.25         # overlay notional as fraction of fund equity
    spread_pct: float = 0.04            # 4% of option premium half-spread
    cost_mult: float = 1.0


def classify_regime(df: pd.DataFrame, cfg: TailOverlayConfig = TailOverlayConfig()) -> pd.DataFrame:
    """Strictly causal daily regime classifier over columns ['close', 'iv_30d', 'iv_7d'].

    Outputs `regime` in {'calm_backspread', 'stress_long_tail', 'flat'} using ONLY data <= bar t.
    """
    log_ret = np.log(df["close"].where(df["close"] > 0)).diff()
    rv_30 = log_ret.rolling(30, min_periods=10).std() * math.sqrt(365.0)
    rv_7 = log_ret.rolling(7, min_periods=5).std() * math.sqrt(365.0)
    vrp = df["iv_30d"] - rv_30
    slope = df["iv_30d"] / df["iv_7d"].replace(0.0, np.nan) - 1.0

    regimes = []
    short_units = []
    long_units = []
    for i in range(len(df)):
        r30, r7, v, sl = rv_30.iloc[i], rv_7.iloc[i], vrp.iloc[i], slope.iloc[i]
        if not all(pd.notna(x) and math.isfinite(float(x)) for x in (r30, r7, v, sl)):
            regimes.append("flat")
            short_units.append(0.0)
            long_units.append(0.0)
        elif sl <= 0.0 or (r30 > 0 and r7 > cfg.stress_rv_ratio * r30):
            # Stress / backwardation: zero short vol, hold ONLY long crash puts!
            regimes.append("stress_long_tail")
            short_units.append(0.0)
            long_units.append(cfg.wing_ratio * cfg.notional_frac)
        elif v >= cfg.vrp_min and sl > 0.0:
            # Calm contango with positive VRP: 1x2 convex put backspread (short 1x 30d, long 2x 10d)
            regimes.append("calm_backspread")
            short_units.append(-1.0 * cfg.notional_frac)
            long_units.append(cfg.wing_ratio * cfg.notional_frac)
        else:
            # Neutral: small standing crash protection only
            regimes.append("flat")
            short_units.append(0.0)
            long_units.append(0.5 * cfg.notional_frac)

    return pd.DataFrame({
        "rv_30d": rv_30,
        "rv_7d": rv_7,
        "vrp": vrp,
        "slope": slope,
        "regime": regimes,
        "short_30d_units": short_units,
        "long_10d_units": long_units,
    }, index=df.index)


def backtest_overlay(df: pd.DataFrame, cfg: TailOverlayConfig = TailOverlayConfig()) -> pd.DataFrame:
    """Strictly causal daily mark-to-market simulation of the VRP-funded tail-hedge overlay.

    Re-marks held strikes each day at `T - 1/365` and rolls when regime changes or tenor reaches 7 DTE.
    """
    sig = classify_regime(df, cfg)
    n = len(df)
    daily_pnl = np.zeros(n, dtype=float)
    daily_cost = np.zeros(n, dtype=float)

    # Open option legs: (strike, remaining_days, signed_units_per_dollar_equity, entry_spot)
    short_leg: Optional[Tuple[float, int, float]] = None
    long_leg: Optional[Tuple[float, int, float]] = None

    for i in range(1, n):
        s_prev = float(df["close"].iloc[i - 1])
        s_now = float(df["close"].iloc[i])
        iv_prev = float(df["iv_30d"].iloc[i - 1])
        iv_now = float(df["iv_30d"].iloc[i])
        if not all(math.isfinite(x) and x > 0 for x in (s_prev, s_now, iv_prev, iv_now)):
            continue

        # 1. Mark-to-market PnL of positions held from t-1 close to t close
        pnl = 0.0
        cost = 0.0
        if short_leg is not None:
            k_s, dte_s, u_s = short_leg
            p_old = bs_greeks(s_prev, k_s, dte_s / 365.0, iv_prev, "put").price
            p_new = bs_greeks(s_now, k_s, max(0, dte_s - 1) / 365.0, iv_now, "put").price
            pnl += (u_s / s_prev) * (p_new - p_old)
            short_leg = (k_s, dte_s - 1, u_s)
        if long_leg is not None:
            k_l, dte_l, u_l = long_leg
            p_old = bs_greeks(s_prev, k_l, dte_l / 365.0, iv_prev, "put").price
            p_new = bs_greeks(s_now, k_l, max(0, dte_l - 1) / 365.0, iv_now, "put").price
            pnl += (u_l / s_prev) * (p_new - p_old)
            long_leg = (k_l, dte_l - 1, u_l)

        # 2. Rebalance / roll at bar i close using ONLY causal signal at bar i (affects i -> i+1)
        want_s = float(sig["short_30d_units"].iloc[i])
        want_l = float(sig["long_10d_units"].iloc[i])

        # Close/roll short leg if target became 0 or DTE <= 7
        if short_leg is not None and (want_s == 0.0 or short_leg[1] <= 7):
            p_close = bs_greeks(s_now, short_leg[0], max(0, short_leg[1]) / 365.0, iv_now, "put").price
            cost += option_trade_cost(s_now, p_close, abs(short_leg[2]) / s_now, spread_pct=cfg.spread_pct, cost_mult=cfg.cost_mult)
            short_leg = None
        if short_leg is None and want_s < 0.0:
            k_new = strike_for_put_delta(s_now, cfg.tenor_days / 365.0, iv_now, cfg.short_delta)
            p_open = bs_greeks(s_now, k_new, cfg.tenor_days / 365.0, iv_now, "put").price
            cost += option_trade_cost(s_now, p_open, abs(want_s) / s_now, spread_pct=cfg.spread_pct, cost_mult=cfg.cost_mult)
            short_leg = (k_new, cfg.tenor_days, want_s)

        # Close/roll long crash put if DTE <= 7, target 0, OR monetize deep ITM crash put (|delta| >= 0.45)!
        monetize = False
        if long_leg is not None and long_leg[1] > 0:
            g_l = bs_greeks(s_now, long_leg[0], long_leg[1] / 365.0, iv_now, "put")
            monetize = abs(g_l.delta) >= 0.45
        if long_leg is not None and (want_l == 0.0 or long_leg[1] <= 7 or monetize):
            p_close = bs_greeks(s_now, long_leg[0], max(0, long_leg[1]) / 365.0, iv_now, "put").price
            cost += option_trade_cost(s_now, p_close, abs(long_leg[2]) / s_now, spread_pct=cfg.spread_pct, cost_mult=cfg.cost_mult)
            long_leg = None
        if long_leg is None and want_l > 0.0:
            k_new = strike_for_put_delta(s_now, cfg.tenor_days / 365.0, iv_now, cfg.long_wing_delta)
            p_open = bs_greeks(s_now, k_new, cfg.tenor_days / 365.0, iv_now, "put").price
            cost += option_trade_cost(s_now, p_open, abs(want_l) / s_now, spread_pct=cfg.spread_pct, cost_mult=cfg.cost_mult)
            long_leg = (k_new, cfg.tenor_days, want_l)

        daily_pnl[i] = pnl
        daily_cost[i] = cost

    out = sig.copy()
    out["gross_pnl"] = daily_pnl
    out["cost"] = daily_cost
    out["net"] = daily_pnl - daily_cost
    return out
