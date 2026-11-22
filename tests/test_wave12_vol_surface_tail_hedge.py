"""Offline test suite for Wave 12: SVI Options Volatility Surface, 25-Delta Skew Arbitrage
& Funding-Financed Tail-Crash Insurance Engine.

Covers:
1. AST pure-stdlib & offline safety audit (zero third-party packages, zero I/O, zero network,
   zero signing/credentials, PAPER_SHADOW_ONLY & live_order_capable == False).
2. BSM Put-Call Parity (C - P = F*df - K*df to < 1e-9) across zero/non-zero rates & carries.
3. Implied Volatility round-trip accuracy (< 1e-6) across ATM & deep wings + fail-closed on
   arbitrage-bound violations.
4. Analytical vs central finite-difference verification of ALL 6 Greeks
   (Delta, Gamma, Vega, Theta, Vanna, Volga) for calls and puts.
5. Gatheral Raw SVI calibration recovery, exact 25d/15d delta resolution, and static
   arbitrage detection (butterfly g(k) < 0, Roger Lee wing bound, calendar dw/dT < 0).
6. 25-Delta Risk-Reversal & Butterfly skew arbitrage signal: friction deduction (no mid fills),
   crisis backwardation guard, and strict causality / stale / NaN fail-closed enforcement.
7. Funding-Financed OTM Put Crash Insurance: <= 25% cap enforcement, zero put purchase when
   funding surplus <= 0, zero principal borrowing, and convex crash payoff verification
   (-40% shock yields net positive protection offset).
8. Causal backtest + Mandatory GROUND_TRUTH §6.5 Lookahead Shuffling Test (bit-identical
   historical signals under shuffled/perturbed future bars and prefix truncation).
9. Clean, secret-free, RFC-8259 JSON dashboard payload for APEX Terminal Markets > Options.
"""
from __future__ import annotations

import ast
from decimal import Decimal
import json
import math
from pathlib import Path
from typing import Any, List

import pytest

import apex.options.vol_surface_tail_hedge as w12
from apex.options.vol_surface_tail_hedge import (
    DERIBIT_FEE_SCHEDULE,
    EXECUTION_MODE,
    LIVE_ORDER_CAPABLE,
    MAX_FUNDING_ALLOC_FRAC,
    OKX_FEE_SCHEDULE,
    PAPER_SHADOW_ONLY,
    SVISlice,
    SkewArbConfig,
    SkewObservation,
    VolSurfaceBar,
    VolTailBacktestConfig,
    bsm_price_and_greeks,
    build_options_dashboard_payload,
    check_static_arbitrage,
    evaluate_skew_arb_signal,
    fit_svi_slice,
    implied_volatility,
    live_order_capable,
    run_vol_tail_backtest,
    size_funding_financed_tail_hedge,
    verify_no_lookahead,
)

MODULE_PATH = (
    Path(__file__).resolve().parents[1] / "apex" / "options" / "vol_surface_tail_hedge.py"
)

ALLOWED_STDLIB_MODULES = frozenset(
    {
        "__future__",
        "dataclasses",
        "datetime",
        "decimal",
        "hashlib",
        "json",
        "math",
        "statistics",
        "typing",
    }
)


# ---------------------------------------------------------------------------
# Helpers for deterministic synthetic surfaces & bar histories
# ---------------------------------------------------------------------------


def _make_clean_slice(
    forward: float = 100_000.0,
    tte: float = 30.0 / 365.0,
    a: float = 0.025,
    b: float = 0.08,
    rho: float = -0.35,
    m: float = 0.01,
    sigma: float = 0.18,
    as_of_ms: int = 1_760_000_000_000,
) -> SVISlice:
    return SVISlice(
        tte=tte,
        forward=forward,
        a=a,
        b=b,
        rho=rho,
        m=m,
        sigma=sigma,
        fit_rmse_iv=0.0,
        butterfly_arb_free=True,
        as_of_ms=as_of_ms,
    )


def _make_synthetic_bars(n_bars: int = 45, include_crash: bool = True) -> List[VolSurfaceBar]:
    """Build deterministic daily UTC-close vol-surface bars with skew regimes & a crash."""
    day_ms = 86_400_000
    base_ms = 1_760_000_000_000
    spot = 100_000.0
    bars: List[VolSurfaceBar] = []

    for i in range(n_bars):
        open_ms = base_ms + i * day_ms
        close_ms = open_ms + day_ms
        event_ms = close_ms
        recv_ms = close_ms + 250  # 250 ms latency (well inside 30s limit)

        # Deterministic spot evolution with optional -35% crash around bar 32
        if include_crash and i == 32:
            spot *= 0.65
        elif include_crash and i == 33:
            spot *= 0.90
        else:
            drift = 0.004 * math.sin(i * 0.45) + 0.001
            spot *= 1.0 + drift

        # Vary SVI skew & curvature smoothly with a retail call-skew spike at bar 20
        if i == 20:
            rho = 0.55  # overpriced call wing -> triggers SHORT_RR25
            b_val = 0.12
            a_val = 0.028
        elif i == 24:
            rho = -0.25
            b_val = 0.22  # rich butterfly wings
            a_val = 0.036
        elif include_crash and i in (32, 33):
            rho = -0.60
            b_val = 0.15
            a_val = 0.060
        else:
            rho = -0.20 + 0.08 * math.cos(i * 0.5)
            b_val = 0.075 + 0.01 * math.sin(i * 0.3)
            a_val = 0.026 + 0.002 * math.sin(i * 0.2)

        sl = SVISlice(
            tte=30.0 / 365.0,
            forward=spot,
            a=a_val,
            b=b_val,
            rho=rho,
            m=0.0,
            sigma=0.20,
            fit_rmse_iv=0.0,
            butterfly_arb_free=True,
            as_of_ms=event_ms,
        )

        # Positive carry funding on calm bars (~3 bp/day), negative briefly during crash
        funding_period = -0.0002 if (include_crash and i in (32, 33)) else 0.0006
        far_iv = sl.iv(0.0) + (0.04 if not (include_crash and i in (32, 33)) else -0.15)

        bars.append(
            VolSurfaceBar(
                bar_open_ms=open_ms,
                bar_close_ms=close_ms,
                event_ms=event_ms,
                recv_ms=recv_ms,
                spot=spot,
                forward=spot,
                svi_slice=sl,
                funding_rate_period=funding_period,
                far_atm_iv=far_iv,
            )
        )
    return bars


# ---------------------------------------------------------------------------
# 1. AST Pure-Stdlib, Offline & Execution Safety Invariants
# ---------------------------------------------------------------------------


def test_ast_pure_stdlib_and_offline_safety() -> None:
    source = MODULE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(MODULE_PATH))

    imported_roots = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_roots.add(node.module.split(".")[0])

    unexpected = imported_roots - ALLOWED_STDLIB_MODULES
    assert not unexpected, f"Unexpected non-whitelisted imports: {sorted(unexpected)}"

    # Ensure zero file/network/dynamic execution/wall-clock calls in module AST
    forbidden_calls = {"open", "eval", "exec", "__import__", "compile"}
    forbidden_attrs = {"now", "utcnow", "system", "popen", "urlopen", "create_connection"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                assert node.func.id not in forbidden_calls, f"Forbidden call {node.func.id}()"
            elif isinstance(node.func, ast.Attribute):
                assert node.func.attr not in forbidden_attrs, f"Forbidden attr call .{node.func.attr}()"

    assert EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert PAPER_SHADOW_ONLY is True
    assert LIVE_ORDER_CAPABLE is False
    assert live_order_capable is False
    assert w12.MAX_FUNDING_ALLOC_FRAC == 0.25


# ---------------------------------------------------------------------------
# 2. BSM Put-Call Parity, IV Round-Trip & Analytical vs Finite-Diff Greeks
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "spot,strike,tte,vol,rate,carry",
    [
        (100_000.0, 100_000.0, 30.0 / 365.0, 0.65, 0.0, 0.0),
        (100_000.0, 85_000.0, 90.0 / 365.0, 0.75, 0.05, 0.01),
        (100_000.0, 125_000.0, 14.0 / 365.0, 0.85, 0.04, 0.02),
        (3_200.0, 2_200.0, 180.0 / 365.0, 0.90, 0.03, 0.0),
        (3_200.0, 4_500.0, 7.0 / 365.0, 1.20, 0.0, 0.02),
    ],
)
def test_bsm_put_call_parity(
    spot: float, strike: float, tte: float, vol: float, rate: float, carry: float
) -> None:
    call = bsm_price_and_greeks(spot, strike, tte, vol, "call", rate=rate, carry_yield=carry)
    put = bsm_price_and_greeks(spot, strike, tte, vol, "put", rate=rate, carry_yield=carry)

    lhs = call.price - put.price
    rhs = call.forward * call.discount_factor - strike * call.discount_factor
    assert abs(lhs - rhs) < 1.0e-9, f"Put-call parity error {abs(lhs - rhs)}"


@pytest.mark.parametrize("option_type", ["call", "put"])
@pytest.mark.parametrize(
    "strike,tte,vol,rate,carry",
    [
        (100_000.0, 30.0 / 365.0, 0.55, 0.0, 0.0),
        (80_000.0, 30.0 / 365.0, 0.72, 0.04, 0.01),
        (130_000.0, 60.0 / 365.0, 0.88, 0.05, 0.0),
        (65_000.0, 14.0 / 365.0, 1.35, 0.0, 0.0),  # deep OTM put / deep ITM call wing
        (150_000.0, 14.0 / 365.0, 1.40, 0.02, 0.01),  # deep OTM call wing
        (100_000.0, 365.0 / 365.0, 0.12, 0.03, 0.0),
    ],
)
def test_implied_volatility_round_trip_and_bounds(
    option_type: str, strike: float, tte: float, vol: float, rate: float, carry: float
) -> None:
    spot = 100_000.0
    priced = bsm_price_and_greeks(spot, strike, tte, vol, option_type, rate=rate, carry_yield=carry)
    recovered = implied_volatility(
        priced.price, spot, strike, tte, option_type, rate=rate, carry_yield=carry
    )
    assert abs(recovered - vol) < 1.0e-6, f"IV round-trip error {abs(recovered - vol)}"


def test_implied_volatility_fails_closed_on_arbitrage_bounds_and_nan() -> None:
    spot, strike, tte, rate = 100_000.0, 90_000.0, 30.0 / 365.0, 0.05
    df = math.exp(-rate * tte)
    fwd = spot * math.exp(rate * tte)
    call_intrinsic = fwd * df - strike * df

    # Below intrinsic, at intrinsic, above upper bound, negative, NaN
    with pytest.raises(ValueError):
        implied_volatility(call_intrinsic - 10.0, spot, strike, tte, "call", rate=rate)
    with pytest.raises(ValueError):
        implied_volatility(call_intrinsic, spot, strike, tte, "call", rate=rate)
    with pytest.raises(ValueError):
        implied_volatility(fwd * df + 1.0, spot, strike, tte, "call", rate=rate)
    with pytest.raises(ValueError):
        implied_volatility(strike * df, spot, strike, tte, "put", rate=rate)
    with pytest.raises(ValueError):
        implied_volatility(float("nan"), spot, strike, tte, "call", rate=rate)
    with pytest.raises(ValueError):
        implied_volatility(1000.0, float("inf"), strike, tte, "call", rate=rate)


@pytest.mark.parametrize("option_type", ["call", "put"])
@pytest.mark.parametrize(
    "spot,strike,tte,vol,rate,carry",
    [
        (100_000.0, 100_000.0, 30.0 / 365.0, 0.65, 0.0, 0.0),
        (100_000.0, 88_000.0, 45.0 / 365.0, 0.78, 0.05, 0.02),
        (100_000.0, 118_000.0, 60.0 / 365.0, 0.52, 0.03, 0.01),
    ],
)
def test_bsm_analytical_greeks_match_finite_differences(
    option_type: str,
    spot: float,
    strike: float,
    tte: float,
    vol: float,
    rate: float,
    carry: float,
) -> None:
    res = bsm_price_and_greeks(spot, strike, tte, vol, option_type, rate=rate, carry_yield=carry)

    h_s = spot * 1.0e-4
    h_v = 1.0e-4
    h_t = tte * 1.0e-4

    up_s = bsm_price_and_greeks(spot + h_s, strike, tte, vol, option_type, rate=rate, carry_yield=carry)
    dn_s = bsm_price_and_greeks(spot - h_s, strike, tte, vol, option_type, rate=rate, carry_yield=carry)
    up_v = bsm_price_and_greeks(spot, strike, tte, vol + h_v, option_type, rate=rate, carry_yield=carry)
    dn_v = bsm_price_and_greeks(spot, strike, tte, vol - h_v, option_type, rate=rate, carry_yield=carry)
    up_t = bsm_price_and_greeks(spot, strike, tte + h_t, vol, option_type, rate=rate, carry_yield=carry)
    dn_t = bsm_price_and_greeks(spot, strike, tte - h_t, vol, option_type, rate=rate, carry_yield=carry)

    fd_delta = (up_s.price - dn_s.price) / (2.0 * h_s)
    fd_gamma = (up_s.price - 2.0 * res.price + dn_s.price) / (h_s * h_s)
    fd_vega = (up_v.price - dn_v.price) / (2.0 * h_v)
    fd_theta = -(up_t.price - dn_t.price) / (2.0 * h_t)
    fd_vanna = (up_v.delta - dn_v.delta) / (2.0 * h_v)
    fd_volga = (up_v.vega - dn_v.vega) / (2.0 * h_v)

    assert math.isclose(res.delta, fd_delta, rel_tol=1.0e-5, abs_tol=1.0e-7)
    assert math.isclose(res.gamma, fd_gamma, rel_tol=1.0e-4, abs_tol=1.0e-10)
    assert math.isclose(res.vega, fd_vega, rel_tol=1.0e-5, abs_tol=1.0e-5)
    assert math.isclose(res.theta, fd_theta, rel_tol=1.0e-5, abs_tol=1.0e-4)
    assert math.isclose(res.vanna, fd_vanna, rel_tol=1.0e-5, abs_tol=1.0e-7)
    assert math.isclose(res.volga, fd_volga, rel_tol=1.0e-5, abs_tol=1.0e-4)


# ---------------------------------------------------------------------------
# 3. Gatheral SVI Fitting & Static Arbitrage (Butterfly + Calendar) Checks
# ---------------------------------------------------------------------------


def test_svi_calibration_recovers_exact_smile_and_deltas() -> None:
    fwd = 100_000.0
    tte = 30.0 / 365.0
    truth = _make_clean_slice(forward=fwd, tte=tte, a=0.022, b=0.09, rho=-0.40, m=0.02, sigma=0.16)

    k_pts = [-0.45, -0.35, -0.25, -0.15, -0.07, 0.0, 0.07, 0.15, 0.25, 0.35, 0.45]
    strikes = [fwd * math.exp(k) for k in k_pts]
    ivs = [truth.iv(k) for k in k_pts]

    fitted = fit_svi_slice(strikes, ivs, forward=fwd, tte=tte, enforce_no_arb=True)
    assert fitted.butterfly_arb_free is True
    assert fitted.fit_rmse_iv < 1.0e-4

    arb = check_static_arbitrage([fitted])
    assert arb.is_arbitrage_free is True
    assert arb.butterfly_ok is True
    assert arb.min_g_value >= -1.0e-8

    # Exact 25-delta call, 25-delta put, and 15-delta put resolution
    k25c, _, iv25c = fitted.strike_for_delta(0.25, "call")
    k25p, _, iv25p = fitted.strike_for_delta(0.25, "put")
    k15p, _, iv15p = fitted.strike_for_delta(0.15, "put")

    assert abs(bsm_price_and_greeks(fwd, k25c, tte, iv25c, "call").delta - 0.25) < 1.0e-6
    assert abs(bsm_price_and_greeks(fwd, k25p, tte, iv25p, "put").delta + 0.25) < 1.0e-6
    assert abs(bsm_price_and_greeks(fwd, k15p, tte, iv15p, "put").delta + 0.15) < 1.0e-6
    assert k15p < k25p < fwd < k25c


def test_static_arbitrage_detects_butterfly_and_calendar_violations() -> None:
    fwd = 100_000.0

    # 1. Roger Lee wing slope violation: b * (1 + |rho|) = 1.6 * 1.6 = 2.56 > 2.0
    bad_lee = SVISlice(tte=30.0 / 365.0, forward=fwd, a=0.02, b=1.6, rho=-0.6, m=0.0, sigma=0.2)
    rep_lee = check_static_arbitrage([bad_lee])
    assert rep_lee.is_arbitrage_free is False
    assert rep_lee.butterfly_ok is False
    assert rep_lee.max_lee_wing_slope > 2.0

    # 2. Local butterfly density g(k) < 0 while Roger Lee bound holds (sharp asymmetric kink)
    bad_bf = SVISlice(tte=30.0 / 365.0, forward=fwd, a=0.004, b=0.85, rho=-0.85, m=0.30, sigma=0.015)
    rep_bf = check_static_arbitrage([bad_bf])
    assert rep_bf.is_arbitrage_free is False
    assert rep_bf.butterfly_ok is False
    assert rep_bf.min_g_value < 0.0

    # 3. Calendar-spread total-variance inversion: T1=30d has higher total variance than T2=60d
    near_high = SVISlice(tte=30.0 / 365.0, forward=fwd, a=0.06, b=0.08, rho=-0.2, m=0.0, sigma=0.2)
    far_low = SVISlice(tte=60.0 / 365.0, forward=fwd, a=0.04, b=0.06, rho=-0.2, m=0.0, sigma=0.2)
    rep_cal = check_static_arbitrage([near_high, far_low])
    assert rep_cal.butterfly_ok is True
    assert rep_cal.calendar_ok is False
    assert rep_cal.is_arbitrage_free is False
    assert rep_cal.min_calendar_dw < 0.0

    # 4. Clean arbitrage-free 2-expiry surface passes both butterfly & calendar checks
    clean_30d = SVISlice(tte=30.0 / 365.0, forward=fwd, a=0.025, b=0.07, rho=-0.25, m=0.0, sigma=0.20)
    clean_90d = SVISlice(tte=90.0 / 365.0, forward=fwd, a=0.075, b=0.11, rho=-0.25, m=0.0, sigma=0.25)
    rep_ok = check_static_arbitrage([clean_30d, clean_90d])
    assert rep_ok.is_arbitrage_free is True
    assert rep_ok.butterfly_ok is True
    assert rep_ok.calendar_ok is True
    assert rep_ok.violations == ()


# ---------------------------------------------------------------------------
# 4. 25-Delta Skew Arbitrage Signal: Friction, Guards & Fail-Closed Tests
# ---------------------------------------------------------------------------


def test_skew_arb_signal_emits_short_rr25_net_of_friction_and_guards_backwardation() -> None:
    day_ms = 86_400_000
    base_ms = 1_760_000_000_000
    history: List[SkewObservation] = []
    for i in range(15):
        ts = base_ms + i * day_ms
        history.append(
            SkewObservation(
                event_ms=ts,
                recv_ms=ts + 100,
                spot=100_000.0,
                forward=100_000.0,
                tte_years=30.0 / 365.0,
                atm_iv=0.60,
                iv_25c=0.58 + 0.004 * ((i % 3) - 1),
                iv_25p=0.63 + 0.004 * ((i % 3) - 1),
                realized_vol=0.52,
                far_atm_iv=0.64,
            )
        )

    # Strong retail call-wing euphoria (RR25 jumps to +0.20 vs historical -0.05)
    euphoria_ts = base_ms + 15 * day_ms
    obs_euphoria = SkewObservation(
        event_ms=euphoria_ts,
        recv_ms=euphoria_ts + 200,
        spot=100_000.0,
        forward=100_000.0,
        tte_years=30.0 / 365.0,
        atm_iv=0.65,
        iv_25c=0.80,
        iv_25p=0.60,
        realized_vol=0.52,
        far_atm_iv=0.68,
    )
    sig = evaluate_skew_arb_signal(obs_euphoria, history, fee_schedule=DERIBIT_FEE_SCHEDULE)
    assert sig.is_valid is True
    assert sig.action == "SHORT_RR25"
    assert sig.option_spread_cost_usd > 0.0
    assert sig.option_fee_usd > 0.0
    assert sig.perp_hedge_cost_usd > 0.0
    assert sig.net_expected_edge_usd > 0.0
    assert math.isclose(sig.perp_hedge_coins, -sig.net_delta_coins, abs_tol=1.0e-12)

    # Panic put skew during severe front-end backwardation MUST be blocked (never sell naked panic puts)
    obs_panic = SkewObservation(
        event_ms=euphoria_ts,
        recv_ms=euphoria_ts + 200,
        spot=100_000.0,
        forward=100_000.0,
        tte_years=30.0 / 365.0,
        atm_iv=0.95,
        iv_25c=0.80,
        iv_25p=1.15,
        realized_vol=0.90,
        far_atm_iv=0.72,  # -23 vol pts backwardation
    )
    sig_panic = evaluate_skew_arb_signal(obs_panic, history, fee_schedule=OKX_FEE_SCHEDULE)
    assert sig_panic.action == "HOLD"
    assert sig_panic.reject_reason == "CRISIS_BACKWARDATION_GUARD"


def test_skew_arb_fails_closed_on_stale_nan_arb_and_future_history() -> None:
    base_ms = 1_760_000_000_000
    good_obs = SkewObservation(
        event_ms=base_ms,
        recv_ms=base_ms + 100,
        spot=100_000.0,
        forward=100_000.0,
        tte_years=30.0 / 365.0,
        atm_iv=0.60,
        iv_25c=0.58,
        iv_25p=0.63,
        realized_vol=0.50,
    )

    # Stale quote (> 30s)
    stale_obs = SkewObservation(
        event_ms=base_ms,
        recv_ms=base_ms + 45_000,
        spot=100_000.0,
        forward=100_000.0,
        tte_years=30.0 / 365.0,
        atm_iv=0.60,
        iv_25c=0.80,
        iv_25p=0.60,
        realized_vol=0.50,
    )
    sig_stale = evaluate_skew_arb_signal(stale_obs, [])
    assert sig_stale.is_valid is False
    assert sig_stale.action == "HOLD"
    assert sig_stale.reject_reason == "STALE_QUOTE"

    # NaN IV
    nan_obs = SkewObservation(
        event_ms=base_ms,
        recv_ms=base_ms + 100,
        spot=100_000.0,
        forward=100_000.0,
        tte_years=30.0 / 365.0,
        atm_iv=float("nan"),
        iv_25c=0.58,
        iv_25p=0.63,
        realized_vol=0.50,
    )
    sig_nan = evaluate_skew_arb_signal(nan_obs, [])
    assert sig_nan.is_valid is False
    assert sig_nan.action == "HOLD"

    # Arbitrage-violating slice
    arb_obs = SkewObservation(
        event_ms=base_ms,
        recv_ms=base_ms + 100,
        spot=100_000.0,
        forward=100_000.0,
        tte_years=30.0 / 365.0,
        atm_iv=0.60,
        iv_25c=0.58,
        iv_25p=0.63,
        realized_vol=0.50,
        butterfly_arb_free=False,
    )
    sig_arb = evaluate_skew_arb_signal(arb_obs, [])
    assert sig_arb.is_valid is False
    assert sig_arb.reject_reason == "STATIC_ARB_VIOLATION"

    # Future observation injected into history raises strict causal violation
    future_hist_obs = SkewObservation(
        event_ms=base_ms + 1_000,
        recv_ms=base_ms + 1_100,
        spot=100_000.0,
        forward=100_000.0,
        tte_years=30.0 / 365.0,
        atm_iv=0.60,
        iv_25c=0.58,
        iv_25p=0.63,
        realized_vol=0.50,
    )
    with pytest.raises(ValueError, match="Causal violation"):
        evaluate_skew_arb_signal(good_obs, [future_hist_obs])


# ---------------------------------------------------------------------------
# 5. Funding-Financed Tail-Crash Insurance & Convex Crash Payoff Curve
# ---------------------------------------------------------------------------


def test_funding_financed_tail_hedge_budget_cap_and_zero_surplus() -> None:
    sl = _make_clean_slice(forward=100_000.0, tte=30.0 / 365.0)

    # Zero and negative funding surplus MUST result in zero put purchase
    for bad_surplus in (0.0, -1_500.0):
        plan_zero = size_funding_financed_tail_hedge(
            portfolio_equity_usd=100_000.0,
            realized_funding_surplus_usd=bad_surplus,
            spot=100_000.0,
            svi_slice=sl,
        )
        assert plan_zero.is_valid is True
        assert plan_zero.status == "NO_SURPLUS_NO_PURCHASE"
        assert plan_zero.total_contracts == 0.0
        assert plan_zero.total_cost_usd == 0.0
        assert plan_zero.principal_borrowed_usd == 0.0
        assert plan_zero.legs == ()

    # Attempting to allocate > 25% of funding surplus raises hard ValueError
    with pytest.raises(ValueError, match="funding_allocation_frac"):
        size_funding_financed_tail_hedge(
            portfolio_equity_usd=100_000.0,
            realized_funding_surplus_usd=4_000.0,
            spot=100_000.0,
            svi_slice=sl,
            funding_allocation_frac=0.30,
        )

    # Positive surplus: spend <= 25% strictly, zero principal borrowed, net positive carry
    surplus = 8_000.0
    plan = size_funding_financed_tail_hedge(
        portfolio_equity_usd=100_000.0,
        realized_funding_surplus_usd=surplus,
        spot=100_000.0,
        svi_slice=sl,
        funding_allocation_frac=MAX_FUNDING_ALLOC_FRAC,
    )
    assert plan.is_valid is True
    assert plan.status == "ACTIVE_FUNDING_FINANCED"
    assert plan.available_budget_usd <= 0.25 * surplus
    assert plan.total_cost_usd <= plan.available_budget_usd
    assert plan.principal_borrowed_usd == 0.0
    assert plan.net_carry_after_hedge_usd >= 0.75 * surplus - 1.0e-6
    assert plan.total_contracts > 0.0

    # Verify realistic no-mid-fill pricing on every leg
    for leg in plan.legs:
        assert leg.ask_price_usd > leg.mid_price_usd
        assert leg.entry_fee_usd > 0.0
        assert math.isclose(leg.all_in_unit_cost_usd, leg.ask_price_usd + leg.entry_fee_usd)


def test_funding_financed_tail_hedge_convex_crash_payoff_at_40pct_shock() -> None:
    sl = _make_clean_slice(forward=100_000.0, tte=30.0 / 365.0)
    plan = size_funding_financed_tail_hedge(
        portfolio_equity_usd=100_000.0,
        realized_funding_surplus_usd=6_000.0,
        spot=100_000.0,
        svi_slice=sl,
        funding_allocation_frac=0.25,
    )

    by_shock = {round(pt.spot_shock_pct, 2): pt for pt in plan.crash_payoff_curve}
    for req_shock in (-0.10, -0.20, -0.30, -0.40, -0.50):
        assert req_shock in by_shock

    # -40% shock yields large net positive protection offset & strictly lower hedged loss
    pt_40 = by_shock[-0.40]
    assert pt_40.net_protection_payoff_usd > 0.0
    assert pt_40.protection_offset_usd > 0.0
    assert pt_40.hedged_portfolio_loss_usd < pt_40.unhedged_portfolio_loss_usd
    assert pt_40.convexity_multiple > 5.0

    # Convexity check across -10% -> -30% -> -50%: marginal payoff accelerates as crash deepens
    d_low = by_shock[-0.30].net_protection_payoff_usd - by_shock[-0.10].net_protection_payoff_usd
    d_high = by_shock[-0.50].net_protection_payoff_usd - by_shock[-0.30].net_protection_payoff_usd
    assert d_high >= d_low > 0.0


def test_tail_hedge_fails_closed_on_stale_and_arb_surface() -> None:
    sl = _make_clean_slice(as_of_ms=1_760_000_000_000)
    stale = size_funding_financed_tail_hedge(
        portfolio_equity_usd=100_000.0,
        realized_funding_surplus_usd=5_000.0,
        spot=100_000.0,
        svi_slice=sl,
        as_of_ms=1_760_000_060_000,  # 60s old > 30s limit
    )
    assert stale.is_valid is False
    assert stale.reject_reason == "STALE_SURFACE"
    assert stale.total_contracts == 0.0

    bad_sl = SVISlice(tte=30.0 / 365.0, forward=100_000.0, a=0.02, b=1.7, rho=-0.6, m=0.0, sigma=0.2)
    arb_rej = size_funding_financed_tail_hedge(
        portfolio_equity_usd=100_000.0,
        realized_funding_surplus_usd=5_000.0,
        spot=100_000.0,
        svi_slice=bad_sl,
    )
    assert arb_rej.is_valid is False
    assert arb_rej.reject_reason == "STATIC_ARB_VIOLATION"
    assert arb_rej.total_contracts == 0.0


# ---------------------------------------------------------------------------
# 6. Causal Backtest & Mandatory Lookahead Shuffling Test (GROUND_TRUTH §6.5)
# ---------------------------------------------------------------------------


def test_backtest_and_mandatory_lookahead_shuffling_test() -> None:
    bars = _make_synthetic_bars(n_bars=45, include_crash=True)
    cfg = VolTailBacktestConfig(
        initial_equity_usd=100_000.0,
        carry_gross_multiple=2.0,
        funding_allocation_frac=0.25,
        roll_interval_bars=8,
        skew_config=SkewArbConfig(min_history=8, rr_z_entry=1.4, bf_z_entry=1.4),
    )

    res1 = run_vol_tail_backtest(bars, config=cfg)
    res2 = run_vol_tail_backtest(bars, config=cfg)

    # Bit-for-bit determinism
    assert res1.result_hash == res2.result_hash
    assert res1.bars_processed == 45
    assert res1.execution_mode == "PAPER_SHADOW_ONLY"
    assert res1.live_order_capable is False
    assert res1.total_funding_surplus_usd > 0.0
    assert res1.total_tail_hedge_spend_usd > 0.0
    assert res1.tail_hedge_spend_pct_of_funding <= 25.0 + 1.0e-6
    # Crash puts monetized during the -35% shock reduce drawdown vs unhedged carry
    assert res1.total_tail_hedge_payoff_usd > 0.0
    assert res1.max_drawdown_pct < res1.unhedged_max_drawdown_pct

    # Mandatory GROUND_TRUTH §6.5 Lookahead Shuffling Test across multiple split points
    for split_idx in (12, 22, 30):
        audit = verify_no_lookahead(bars, split_index=split_idx, config=cfg, seed=100 + split_idx)
        assert audit.passed is True, f"Lookahead detected: {audit.mismatches}"
        assert audit.prefix_bit_identical is True
        assert audit.truncated_bit_identical is True
        assert audit.max_abs_diff == 0.0
        assert audit.checked_bars == split_idx + 1


def test_backtest_fails_closed_on_stale_or_nan_bars() -> None:
    bars = _make_synthetic_bars(n_bars=15, include_crash=False)
    # Corrupt bar 10 as stale and bar 12 as NaN spot
    b10 = bars[10]
    bars[10] = VolSurfaceBar(
        bar_open_ms=b10.bar_open_ms,
        bar_close_ms=b10.bar_close_ms,
        event_ms=b10.event_ms,
        recv_ms=b10.event_ms + 90_000,  # stale
        spot=b10.spot,
        forward=b10.forward,
        svi_slice=b10.svi_slice,
        funding_rate_period=b10.funding_rate_period,
    )
    b12 = bars[12]
    bars[12] = VolSurfaceBar(
        bar_open_ms=b12.bar_open_ms,
        bar_close_ms=b12.bar_close_ms,
        event_ms=b12.event_ms,
        recv_ms=b12.recv_ms,
        spot=float("nan"),
        forward=b12.forward,
        svi_slice=b12.svi_slice,
        funding_rate_period=b12.funding_rate_period,
    )

    res = run_vol_tail_backtest(bars)
    assert res.rejected_bars_count == 2
    assert res.records[10].is_valid is False
    assert res.records[10].reject_reason == "STALE_QUOTE"
    assert res.records[10].signal_action == "HOLD"
    assert res.records[12].is_valid is False
    assert res.records[12].reject_reason == "NONFINITE_MARKET_DATA"
    assert res.records[12].signal_action == "HOLD"


# ---------------------------------------------------------------------------
# 7. APEX Terminal Markets > Options Dashboard Payload (RFC-8259 JSON)
# ---------------------------------------------------------------------------


def test_build_options_dashboard_payload_is_strict_rfc8259_and_secret_free() -> None:
    as_of_ms = 1_760_500_000_000
    s30 = _make_clean_slice(forward=100_000.0, tte=30.0 / 365.0, a=0.025, b=0.08, rho=-0.30, as_of_ms=as_of_ms)
    s90 = _make_clean_slice(forward=101_000.0, tte=90.0 / 365.0, a=0.075, b=0.11, rho=-0.25, as_of_ms=as_of_ms)

    hedge = size_funding_financed_tail_hedge(
        portfolio_equity_usd=100_000.0,
        realized_funding_surplus_usd=5_000.0,
        spot=100_000.0,
        svi_slice=s30,
        as_of_ms=as_of_ms,
    )
    bars = _make_synthetic_bars(n_bars=25, include_crash=False)
    bt = run_vol_tail_backtest(bars)
    audit = verify_no_lookahead(bars, split_index=12)

    payload = build_options_dashboard_payload(
        underlying="btc",
        spot=100_000.0,
        slices=[s30, s90],
        as_of_ms=as_of_ms,
        tail_hedge=hedge,
        backtest=bt,
        venue="deribit",
        lookahead_audit=audit,
    )

    encoded = json.dumps(payload, allow_nan=False)
    decoded = json.loads(encoded)

    assert decoded["schema_version"] == "apex.options.v1"
    assert decoded["tab"] == "markets.options"
    assert decoded["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert decoded["paper_shadow_only"] is True
    assert decoded["live_order_capable"] is False
    assert decoded["venue_fee_verified"] is False
    assert decoded["underlying"] == "BTC"
    assert decoded["static_arbitrage"]["is_arbitrage_free"] is True
    assert len(decoded["term_structure"]) == 2
    assert len(decoded["surface_grid"]) == 2
    assert decoded["tail_hedge_plan"]["principal_borrowed_usd"] == 0.0
    assert decoded["lookahead_audit"]["passed"] is True
    assert len(decoded["payload_sha256"]) == 64

    # Confirm deterministic digest reproducibility
    payload_again = build_options_dashboard_payload(
        underlying="btc",
        spot=100_000.0,
        slices=[s30, s90],
        as_of_ms=as_of_ms,
        tail_hedge=hedge,
        backtest=bt,
        venue="deribit",
        lookahead_audit=audit,
    )
    assert payload["payload_sha256"] == payload_again["payload_sha256"]

    # Verify zero secret-like keys recursively across the entire JSON payload
    forbidden = {"api_key", "secret", "private_key", "token", "password", "mnemonic"}

    def _walk_keys(obj: Any) -> None:
        if isinstance(obj, dict):
            for k, v in obj.items():
                assert str(k).lower() not in forbidden, f"Secret-like key found: {k}"
                _walk_keys(v)
        elif isinstance(obj, list):
            for item in obj:
                _walk_keys(item)

    _walk_keys(decoded)


def test_svi_calibration_flat_smile_stage2_projection_and_invalid_inputs() -> None:
    fwd = 100_000.0
    tte = 30.0 / 365.0
    ks = [-0.4, -0.3, -0.2, -0.1, -0.05, 0.0, 0.05, 0.1, 0.2, 0.3, 0.4]
    strikes = [fwd * math.exp(k) for k in ks]

    # Flat vol smile
    flat = fit_svi_slice(strikes, [0.60] * len(ks), forward=fwd, tte=tte, enforce_no_arb=True)
    assert flat.butterfly_arb_free is True
    assert flat.fit_rmse_iv < 1.0e-5
    assert check_static_arbitrage([flat]).is_arbitrage_free is True

    # Severely distorted market IVs that tempt butterfly violations -> Stage 2 keeps g(k) >= 0
    kinky_ivs = [1.45, 1.10, 0.62, 0.38, 0.35, 0.42, 0.72, 1.05, 1.35, 1.65, 1.95]
    projected = fit_svi_slice(strikes, kinky_ivs, forward=fwd, tte=tte, enforce_no_arb=True)
    assert projected.butterfly_arb_free is True
    assert check_static_arbitrage([projected]).butterfly_ok is True

    # Fail-closed input validation
    with pytest.raises(ValueError):
        fit_svi_slice(strikes[:4], [0.6] * 4, forward=fwd, tte=tte)
    with pytest.raises(ValueError):
        fit_svi_slice(strikes, [float("nan")] + [0.6] * 10, forward=fwd, tte=tte)
    with pytest.raises(ValueError):
        fit_svi_slice([fwd] * 6, [0.6] * 6, forward=fwd, tte=tte)


def test_skew_arb_all_actions_friction_gate_and_crossed_book() -> None:
    day_ms = 86_400_000
    base_ms = 1_760_000_000_000
    history: List[SkewObservation] = []
    for i in range(15):
        ts = base_ms + i * day_ms
        history.append(
            SkewObservation(
                event_ms=ts,
                recv_ms=ts + 100,
                spot=100_000.0,
                forward=100_000.0,
                tte_years=30.0 / 365.0,
                atm_iv=0.60,
                iv_25c=0.62 + 0.002 * ((i % 3) - 1),
                iv_25p=0.63 + 0.002 * ((i % 3) - 1),
                realized_vol=0.50,
                far_atm_iv=0.64,
            )
        )

    now_ts = base_ms + 15 * day_ms

    # 1. LONG_RR25 (steep put skew in calm contango)
    obs_long_rr = SkewObservation(
        event_ms=now_ts,
        recv_ms=now_ts + 100,
        spot=100_000.0,
        forward=100_000.0,
        tte_years=30.0 / 365.0,
        atm_iv=0.60,
        iv_25c=0.55,
        iv_25p=0.80,
        realized_vol=0.50,
        far_atm_iv=0.65,
    )
    sig_long_rr = evaluate_skew_arb_signal(obs_long_rr, history)
    assert sig_long_rr.action == "LONG_RR25"
    assert sig_long_rr.net_expected_edge_usd > 0.0

    # 2. SHORT_BF25 (rich wings + positive VRP in calm contango)
    obs_short_bf = SkewObservation(
        event_ms=now_ts,
        recv_ms=now_ts + 100,
        spot=100_000.0,
        forward=100_000.0,
        tte_years=30.0 / 365.0,
        atm_iv=0.60,
        iv_25c=0.78,
        iv_25p=0.79,
        realized_vol=0.45,
        far_atm_iv=0.65,
    )
    sig_short_bf = evaluate_skew_arb_signal(obs_short_bf, history)
    assert sig_short_bf.action == "SHORT_BF25"
    assert sig_short_bf.net_expected_edge_usd > 0.0

    # 2b. LONG_BF25 (deeply compressed wings relative to historical BF25)
    rich_bf_hist = [
        SkewObservation(
            event_ms=base_ms + i * day_ms,
            recv_ms=base_ms + i * day_ms + 100,
            spot=100_000.0,
            forward=100_000.0,
            tte_years=30.0 / 365.0,
            atm_iv=0.60,
            iv_25c=0.76 + 0.002 * ((i % 3) - 1),
            iv_25p=0.77 + 0.002 * ((i % 3) - 1),
            realized_vol=0.50,
            far_atm_iv=0.64,
        )
        for i in range(15)
    ]
    obs_long_bf = SkewObservation(
        event_ms=now_ts,
        recv_ms=now_ts + 100,
        spot=100_000.0,
        forward=100_000.0,
        tte_years=30.0 / 365.0,
        atm_iv=0.60,
        iv_25c=0.59,
        iv_25p=0.60,
        realized_vol=0.50,
        far_atm_iv=0.65,
    )
    sig_long_bf = evaluate_skew_arb_signal(obs_long_bf, rich_bf_hist)
    assert sig_long_bf.action == "LONG_BF25"
    assert sig_long_bf.net_expected_edge_usd > 0.0

    # 3. Wide explicit bid-ask spread kills marginal edge -> HOLD (proves NO mid fills)
    obs_wide_spread = SkewObservation(
        event_ms=now_ts,
        recv_ms=now_ts + 100,
        spot=100_000.0,
        forward=100_000.0,
        tte_years=30.0 / 365.0,
        atm_iv=0.60,
        iv_25c=0.65,
        iv_25p=0.61,
        realized_vol=0.50,
        far_atm_iv=0.65,
        bid_25c=1_000.0,
        ask_25c=3_500.0,
        bid_25p=1_000.0,
        ask_25p=3_500.0,
    )
    sig_wide = evaluate_skew_arb_signal(obs_wide_spread, history)
    assert sig_wide.action == "HOLD"
    assert sig_wide.reject_reason == "EDGE_BELOW_FRICTION"
    assert sig_wide.option_spread_cost_usd > 0.0

    # 4. Crossed quote (ask < bid) fails closed
    obs_crossed = SkewObservation(
        event_ms=now_ts,
        recv_ms=now_ts + 100,
        spot=100_000.0,
        forward=100_000.0,
        tte_years=30.0 / 365.0,
        atm_iv=0.60,
        iv_25c=0.75,
        iv_25p=0.60,
        realized_vol=0.50,
        bid_25c=2_500.0,
        ask_25c=2_400.0,
    )
    sig_crossed = evaluate_skew_arb_signal(obs_crossed, history)
    assert sig_crossed.is_valid is False
    assert sig_crossed.action == "HOLD"
    assert sig_crossed.reject_reason == "CROSSED_OR_INVALID_QUOTE_25C"


def test_tail_hedge_okx_schedule_min_order_and_decimal_budget_invariant() -> None:
    sl = _make_clean_slice(forward=100_000.0, tte=30.0 / 365.0)

    # Budget below $10 min order -> zero contracts bought
    tiny = size_funding_financed_tail_hedge(
        portfolio_equity_usd=100_000.0,
        realized_funding_surplus_usd=20.0,  # 25% = $5 < $10 min order
        spot=100_000.0,
        svi_slice=sl,
        fee_schedule=OKX_FEE_SCHEDULE,
    )
    assert tiny.is_valid is True
    assert tiny.status == "BUDGET_BELOW_MIN_ORDER"
    assert tiny.total_contracts == 0.0
    assert tiny.total_cost_usd == 0.0

    # OKX schedule exact Decimal budget enforcement & dashboard payload with skew_signal
    plan_okx = size_funding_financed_tail_hedge(
        portfolio_equity_usd=100_000.0,
        realized_funding_surplus_usd=5_432.19,
        spot=100_000.0,
        svi_slice=sl,
        funding_allocation_frac=0.25,
        fee_schedule=OKX_FEE_SCHEDULE,
    )
    assert plan_okx.is_valid is True
    assert plan_okx.status == "ACTIVE_FUNDING_FINANCED"
    assert Decimal(plan_okx.total_cost_usd_dec) <= Decimal(plan_okx.available_budget_usd_dec)
    assert Decimal(plan_okx.available_budget_usd_dec) <= Decimal("0.25") * Decimal("5432.19")
    assert plan_okx.principal_borrowed_usd == 0.0

    # Dashboard payload accepts OKX venue + populated skew_signal
    sig_dummy = evaluate_skew_arb_signal(
        SkewObservation(
            event_ms=1_760_000_000_000,
            recv_ms=1_760_000_000_100,
            spot=100_000.0,
            forward=100_000.0,
            tte_years=30.0 / 365.0,
            atm_iv=0.60,
            iv_25c=0.58,
            iv_25p=0.63,
            realized_vol=0.52,
        ),
        [],
    )
    dash = build_options_dashboard_payload(
        underlying="ETH",
        spot=3_200.0,
        slices=[_make_clean_slice(forward=3_200.0)],
        as_of_ms=1_760_000_000_100,
        skew_signal=sig_dummy,
        tail_hedge=plan_okx,
        venue="okx",
    )
    assert dash["venue"] == "okx"
    assert dash["skew_arb_signal"]["action"] == "HOLD"
    json.dumps(dash, allow_nan=False)
