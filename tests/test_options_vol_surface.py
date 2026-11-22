"""Offline deterministic verification suite for apex/strategies/options_vol_surface.py.

Covers:
1. Exact Raw SVI parameter recovery on synthetic market smiles (RMSE < 1e-4, including
   negative-a put-skew smiles, positive call-skew smiles, and weighted calibration).
2. Gatheral-Jacquier butterfly no-arbitrage checker (catches negative g(k), Roger Lee
   wing-slope violations b*(1+|rho|) > 2, and negative total variance) and calendar-spread
   monotonicity checker (catches w(k, T2) < w(k, T1) crossing).
3. Black-Scholes / Black-76 put-call parity and central finite-difference verification of
   ALL 7 analytical Greeks (delta, gamma, vega, theta, vanna, volga, charm) across calls,
   puts, zero/non-zero rates, and linear vs. Deribit inverse coin-margined contracts.
4. Deribit inverse coin-delta adjustment identity (coin_delta == bs_delta - coin_price)
   and strict inverse put convexity (gamma_coin_put > gamma_bs_put).
5. Surface metrics extraction (ATM IV term structure, RR25, BF25, smile curvature,
   term slope IV_90d - IV_7d, and static arbitrage detection).
6. Carry-book crash-tail hedge optimizer: strictly improves -30%, -40%, and -50% crash
   equity while strictly respecting max_annual_premium_pct theta budget and notional cap.
7. MANDATORY lookahead shuffling test (docs/GROUND_TRUTH.md §6.5): proving signals <= t0
   are bit-for-bit invariant under future surface scrambling, plus shuffled-label null test.
8. Strict JSON-safety (json.dumps(..., allow_nan=False)) and AST purity/safety audit.
"""
from __future__ import annotations

import ast
import copy
import json
import math
from pathlib import Path

import numpy as np
import pytest

from apex.strategies.options_vol_surface import (
    SVIParams,
    VolSurfaceSignalConfig,
    bs_full_greeks,
    calibrate_svi_slice,
    check_butterfly_no_arb,
    check_calendar_no_arb,
    design_crash_tail_hedge,
    extract_surface_metrics,
    generate_vol_surface_signals_causal,
    svi_total_variance,
)

MODULE_PATH = Path(__file__).resolve().parents[1] / "apex" / "strategies" / "options_vol_surface.py"


# ---------------------------------------------------------------------------
# 1. Raw SVI Evaluation & Exact Parameter Recovery
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "true_params,forward,tte_years",
    [
        # Realistic 30d BTC put-skew smile (note a < 0 while w_min > 0!)
        (SVIParams(a=-0.005, b=0.14, rho=-0.42, m=0.04, sigma=0.22), 65_000.0, 30.0 / 365.0),
        # Realistic 90d ETH symmetric-to-call-skew smile
        (SVIParams(a=0.045, b=0.22, rho=0.28, m=-0.05, sigma=0.30), 3_200.0, 90.0 / 365.0),
        # Short-dated 7d steep-wing crypto smile
        (SVIParams(a=0.003, b=0.09, rho=-0.55, m=0.02, sigma=0.11), 100.0, 7.0 / 365.0),
    ],
)
def test_svi_exact_parameter_recovery_on_synthetic_smiles(
    true_params: SVIParams,
    forward: float,
    tte_years: float,
) -> None:
    k_obs = np.linspace(-0.45, 0.45, 19)
    strikes = forward * np.exp(k_obs)
    w_true = np.asarray(svi_total_variance(k_obs, true_params), dtype=np.float64)
    market_ivs = np.sqrt(w_true / tte_years)

    res = calibrate_svi_slice(strikes, forward, tte_years, market_ivs)

    assert res["converged"] is True
    assert res["butterfly_no_arb"] is True
    assert res["lee_wing_ok"] is True
    assert res["rmse_iv"] < 1.0e-4
    assert res["max_err_bp"] < 1.0  # < 1 bp = 1e-4 IV error

    recovered = SVIParams.from_dict(res["params"])
    assert math.isclose(recovered.a, true_params.a, abs_tol=1.0e-4)
    assert math.isclose(recovered.b, true_params.b, abs_tol=1.0e-4)
    assert math.isclose(recovered.rho, true_params.rho, abs_tol=1.0e-4)
    assert math.isclose(recovered.m, true_params.m, abs_tol=1.0e-4)
    assert math.isclose(recovered.sigma, true_params.sigma, abs_tol=1.0e-4)

    # Exact bit-for-bit determinism across repeated calls
    res_repeat = calibrate_svi_slice(strikes, forward, tte_years, market_ivs)
    assert res == res_repeat


def test_svi_calibration_with_custom_weights_and_arbitraged_market_projection() -> None:
    forward = 50_000.0
    tte = 30.0 / 365.0
    k_obs = np.linspace(-0.40, 0.40, 15)
    strikes = forward * np.exp(k_obs)
    base = SVIParams(a=0.012, b=0.10, rho=-0.30, m=0.02, sigma=0.20)
    base_ivs = np.sqrt(np.asarray(svi_total_variance(k_obs, base)) / tte)

    # Inject a deliberate local butterfly spike (arbitraged quote) at a single strike
    spiked_ivs = base_ivs.copy()
    spiked_ivs[7] += 0.35
    weights = np.ones_like(k_obs)
    weights[7] = 0.25

    res = calibrate_svi_slice(strikes, forward, tte, spiked_ivs, weights=weights)
    assert res["butterfly_no_arb"] is True
    assert res["lee_wing_ok"] is True
    assert res["min_g"] >= -1.0e-9
    assert res["min_total_var"] > 0.0


# ---------------------------------------------------------------------------
# 2. Butterfly & Calendar Static Arbitrage Checkers
# ---------------------------------------------------------------------------


def test_butterfly_no_arb_accepts_valid_and_catches_deliberate_violations() -> None:
    k_grid = np.linspace(-1.5, 1.5, 301)

    valid = SVIParams(a=0.02, b=0.15, rho=-0.35, m=0.02, sigma=0.25)
    chk_ok = check_butterfly_no_arb(k_grid, valid)
    assert chk_ok["no_arbitrage"] is True
    assert chk_ok["min_g"] > 0.0
    assert chk_ok["min_w"] > 0.0
    assert chk_ok["lee_wing_ok"] is True
    assert chk_ok["n_violations"] == 0

    # Violation A: Negative Gatheral-Jacquier g(k) (extreme steep kink, small sigma, high b)
    neg_g_params = SVIParams(a=0.002, b=1.40, rho=-0.80, m=0.0, sigma=0.01)
    chk_neg_g = check_butterfly_no_arb(k_grid, neg_g_params)
    assert chk_neg_g["no_arbitrage"] is False
    assert chk_neg_g["min_g"] < 0.0
    assert chk_neg_g["n_violations"] > 0

    # Violation B: Roger Lee wing slope bound b * (1 + |rho|) > 2
    lee_bad = SVIParams(a=0.20, b=1.60, rho=-0.50, m=0.0, sigma=0.40)  # b*(1+|rho|) = 2.4 > 2
    chk_lee = check_butterfly_no_arb(k_grid, lee_bad)
    assert chk_lee["no_arbitrage"] is False
    assert chk_lee["lee_wing_ok"] is False
    assert chk_lee["lee_wing_slope"] > 2.0

    # Violation C: Negative total variance w(k) < 0 (must stay JSON-safe with no NaN/Inf!)
    neg_w = SVIParams(a=-0.10, b=0.05, rho=0.0, m=0.0, sigma=0.20)
    chk_neg_w = check_butterfly_no_arb(k_grid, neg_w)
    assert chk_neg_w["no_arbitrage"] is False
    assert chk_neg_w["min_w"] < 0.0
    assert chk_neg_w["n_violations"] > 0
    json.dumps(chk_neg_w, allow_nan=False)


def test_calendar_no_arb_accepts_monotonic_and_catches_crossing_slices() -> None:
    k_grid = np.linspace(-1.0, 1.0, 201)

    short_ok = SVIParams(a=0.015, b=0.08, rho=-0.30, m=0.0, sigma=0.20)
    long_ok = SVIParams(a=0.055, b=0.14, rho=-0.25, m=0.0, sigma=0.25)
    chk_ok = check_calendar_no_arb(k_grid, short_ok, long_ok)
    assert chk_ok["no_arbitrage"] is True
    assert chk_ok["min_diff"] > 0.0
    assert chk_ok["n_violations"] == 0

    # Deliberate calendar arbitrage: short slice exceeds long slice near ATM and/or left wing
    short_crossed = SVIParams(a=0.070, b=0.16, rho=-0.40, m=0.0, sigma=0.20)
    chk_bad = check_calendar_no_arb(k_grid, short_crossed, long_ok)
    assert chk_bad["no_arbitrage"] is False
    assert chk_bad["min_diff"] < 0.0
    assert chk_bad["n_violations"] > 0
    assert len(chk_bad["violation_ks"]) == chk_bad["n_violations"]


# ---------------------------------------------------------------------------
# 3. Black-Scholes / Black-76 Put-Call Parity & All 7 Greeks Finite-Difference Check
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("rate", [0.0, 0.05, -0.02])
@pytest.mark.parametrize("strike", [80.0, 100.0, 125.0])
def test_bs_put_call_parity_linear_and_inverse(rate: float, strike: float) -> None:
    spot = 100.0
    tte = 45.0 / 365.0
    iv = 0.72
    disc = math.exp(-rate * tte)

    c_lin = bs_full_greeks(spot, strike, tte, iv, is_call=True, rate=rate, inverse_coin_margined=False)
    p_lin = bs_full_greeks(spot, strike, tte, iv, is_call=False, rate=rate, inverse_coin_margined=False)

    # Linear USD put-call parity: C - P = S - K * exp(-r * T)
    assert math.isclose(c_lin["price"] - p_lin["price"], spot - strike * disc, abs_tol=1.0e-12)
    assert math.isclose(c_lin["delta"] - p_lin["delta"], 1.0, abs_tol=1.0e-12)
    assert math.isclose(c_lin["gamma"], p_lin["gamma"], rel_tol=1.0e-12)
    assert math.isclose(c_lin["vega"], p_lin["vega"], rel_tol=1.0e-12)
    assert math.isclose(c_lin["vanna"], p_lin["vanna"], abs_tol=1.0e-12)
    assert math.isclose(c_lin["volga"], p_lin["volga"], abs_tol=1.0e-12)
    assert math.isclose(c_lin["charm"], p_lin["charm"], abs_tol=1.0e-12)

    c_inv = bs_full_greeks(spot, strike, tte, iv, is_call=True, rate=rate, inverse_coin_margined=True)
    p_inv = bs_full_greeks(spot, strike, tte, iv, is_call=False, rate=rate, inverse_coin_margined=True)

    # Inverse coin put-call parity: C_coin - P_coin = 1 - (K / S) * exp(-r * T)
    assert math.isclose(c_inv["price"] - p_inv["price"], 1.0 - (strike * disc) / spot, abs_tol=1.0e-12)
    assert math.isclose(c_inv["delta"] - p_inv["delta"], (strike * disc) / spot, abs_tol=1.0e-12)


@pytest.mark.parametrize("is_call", [True, False])
@pytest.mark.parametrize("rate", [0.0, 0.045])
@pytest.mark.parametrize("strike", [75.0, 100.0, 130.0])
def test_bs_all_seven_greeks_match_finite_differences_linear(
    is_call: bool,
    rate: float,
    strike: float,
) -> None:
    spot = 100.0
    tte = 60.0 / 365.0
    iv = 0.68

    g = bs_full_greeks(spot, strike, tte, iv, is_call=is_call, rate=rate, inverse_coin_margined=False)

    ds = 1.0e-4 * spot
    dv = 1.0e-5
    dt = 1.0e-6

    up_s = bs_full_greeks(spot + ds, strike, tte, iv, is_call=is_call, rate=rate)
    dn_s = bs_full_greeks(spot - ds, strike, tte, iv, is_call=is_call, rate=rate)
    up_v = bs_full_greeks(spot, strike, tte, iv + dv, is_call=is_call, rate=rate)
    dn_v = bs_full_greeks(spot, strike, tte, iv - dv, is_call=is_call, rate=rate)
    up_t = bs_full_greeks(spot, strike, tte + dt, iv, is_call=is_call, rate=rate)
    dn_t = bs_full_greeks(spot, strike, tte - dt, iv, is_call=is_call, rate=rate)

    fd_delta = (up_s["price"] - dn_s["price"]) / (2.0 * ds)
    fd_gamma = (up_s["delta"] - dn_s["delta"]) / (2.0 * ds)
    fd_gamma_2nd = (up_s["price"] - 2.0 * g["price"] + dn_s["price"]) / (ds * ds)
    fd_vega = (up_v["price"] - dn_v["price"]) / (2.0 * dv)
    fd_theta = -(up_t["price"] - dn_t["price"]) / (2.0 * dt)
    fd_vanna_dsigma = (up_v["delta"] - dn_v["delta"]) / (2.0 * dv)
    fd_vanna_dspot = (up_s["vega"] - dn_s["vega"]) / (2.0 * ds)
    fd_volga = (up_v["vega"] - dn_v["vega"]) / (2.0 * dv)
    fd_charm_dt = -(up_t["delta"] - dn_t["delta"]) / (2.0 * dt)
    fd_charm_dtheta = (up_s["theta"] - dn_s["theta"]) / (2.0 * ds)

    assert math.isclose(g["delta"], fd_delta, rel_tol=1.0e-6, abs_tol=1.0e-7)
    assert math.isclose(g["gamma"], fd_gamma, rel_tol=1.0e-6, abs_tol=1.0e-7)
    assert math.isclose(g["gamma"], fd_gamma_2nd, rel_tol=1.0e-5, abs_tol=1.0e-7)
    assert math.isclose(g["vega"], fd_vega, rel_tol=1.0e-6, abs_tol=1.0e-7)
    assert math.isclose(g["theta"], fd_theta, rel_tol=1.0e-6, abs_tol=1.0e-6)
    assert math.isclose(g["vanna"], fd_vanna_dsigma, rel_tol=1.0e-6, abs_tol=1.0e-7)
    assert math.isclose(g["vanna"], fd_vanna_dspot, rel_tol=1.0e-6, abs_tol=1.0e-7)
    assert math.isclose(g["volga"], fd_volga, rel_tol=1.0e-6, abs_tol=1.0e-6)
    assert math.isclose(g["charm"], fd_charm_dt, rel_tol=1.0e-6, abs_tol=1.0e-6)
    assert math.isclose(g["charm"], fd_charm_dtheta, rel_tol=1.0e-6, abs_tol=1.0e-6)


@pytest.mark.parametrize("is_call", [True, False])
@pytest.mark.parametrize("rate", [0.0, 0.04])
@pytest.mark.parametrize("strike", [70.0, 100.0, 130.0])
def test_deribit_inverse_coin_delta_identity_convexity_and_fd_greeks(
    is_call: bool,
    rate: float,
    strike: float,
) -> None:
    spot = 100.0
    tte = 30.0 / 365.0
    iv = 0.75

    lin = bs_full_greeks(spot, strike, tte, iv, is_call=is_call, rate=rate, inverse_coin_margined=False)
    inv = bs_full_greeks(spot, strike, tte, iv, is_call=is_call, rate=rate, inverse_coin_margined=True)

    # Exact Deribit inverse coin-delta adjustment identity: coin_delta = bs_delta - coin_price
    assert math.isclose(inv["price"], lin["price"] / spot, rel_tol=1.0e-12)
    assert math.isclose(inv["delta"], lin["delta"] - inv["price"], abs_tol=1.0e-12)
    assert math.isclose(inv["coin_delta"], inv["delta"], abs_tol=1.0e-15)

    # Inverse put convexity: coin-margined put gamma strictly exceeds linear BS gamma!
    if not is_call:
        assert inv["gamma"] > lin["gamma"]

    # Central finite-difference verification of ALL 7 inverse coin-margined Greeks
    ds = 1.0e-4 * spot
    dv = 1.0e-5
    dt = 1.0e-6

    up_s = bs_full_greeks(spot + ds, strike, tte, iv, is_call=is_call, rate=rate, inverse_coin_margined=True)
    dn_s = bs_full_greeks(spot - ds, strike, tte, iv, is_call=is_call, rate=rate, inverse_coin_margined=True)
    up_v = bs_full_greeks(spot, strike, tte, iv + dv, is_call=is_call, rate=rate, inverse_coin_margined=True)
    dn_v = bs_full_greeks(spot, strike, tte, iv - dv, is_call=is_call, rate=rate, inverse_coin_margined=True)
    up_t = bs_full_greeks(spot, strike, tte + dt, iv, is_call=is_call, rate=rate, inverse_coin_margined=True)
    dn_t = bs_full_greeks(spot, strike, tte - dt, iv, is_call=is_call, rate=rate, inverse_coin_margined=True)

    fd_coin_delta = spot * (up_s["price"] - dn_s["price"]) / (2.0 * ds)
    fd_coin_gamma = (up_s["delta"] - dn_s["delta"]) / (2.0 * ds)
    fd_coin_vega = (up_v["price"] - dn_v["price"]) / (2.0 * dv)
    fd_coin_theta = -(up_t["price"] - dn_t["price"]) / (2.0 * dt)
    fd_coin_vanna = (up_v["delta"] - dn_v["delta"]) / (2.0 * dv)
    fd_coin_volga = (up_v["vega"] - dn_v["vega"]) / (2.0 * dv)
    fd_coin_charm = -(up_t["delta"] - dn_t["delta"]) / (2.0 * dt)

    assert math.isclose(inv["delta"], fd_coin_delta, rel_tol=1.0e-6, abs_tol=1.0e-7)
    assert math.isclose(inv["gamma"], fd_coin_gamma, rel_tol=1.0e-6, abs_tol=1.0e-7)
    assert math.isclose(inv["vega"], fd_coin_vega, rel_tol=1.0e-6, abs_tol=1.0e-7)
    assert math.isclose(inv["theta"], fd_coin_theta, rel_tol=1.0e-6, abs_tol=1.0e-7)
    assert math.isclose(inv["vanna"], fd_coin_vanna, rel_tol=1.0e-6, abs_tol=1.0e-7)
    assert math.isclose(inv["volga"], fd_coin_volga, rel_tol=1.0e-6, abs_tol=1.0e-7)
    assert math.isclose(inv["charm"], fd_coin_charm, rel_tol=1.0e-6, abs_tol=1.0e-6)


# ---------------------------------------------------------------------------
# 4. Surface Metrics Extraction & Static Arbitrage Detection
# ---------------------------------------------------------------------------


def test_extract_surface_metrics_term_structure_rr25_bf25_and_arb_detection() -> None:
    # Clean contango put-skew surface (7d ~58% < 30d ~68% < 90d ~78% ATM IV,
    # negative rho -> negative RR25, positive BF25, positive smile curvature)
    slices_clean = {
        7.0 / 365.0: SVIParams(a=0.0010, b=0.045, rho=-0.40, m=0.01, sigma=0.12),
        30.0 / 365.0: SVIParams(a=0.0160, b=0.100, rho=-0.35, m=0.02, sigma=0.21),
        90.0 / 365.0: SVIParams(a=0.0950, b=0.180, rho=-0.25, m=0.02, sigma=0.30),
    }
    m = extract_surface_metrics(slices_clean)

    assert m["n_slices"] == 3
    assert m["is_arbitrage_free"] is True
    assert m["has_static_arbitrage"] is False
    assert m["iv_7d"] < m["iv_30d"] < m["iv_90d"]
    assert math.isclose(m["term_slope_90d_7d"], m["iv_90d"] - m["iv_7d"], abs_tol=1.0e-12)
    assert m["term_slope_90d_7d"] > 0.0
    # Negative rho implies OTM puts trade richer than OTM calls (RR25 < 0) and wings > ATM (BF25 > 0)
    assert m["rr25_30d"] < 0.0
    assert m["bf25_30d"] > 0.0
    assert m["smile_curvature_30d"] > 0.0

    # Raw market-quote dict calibration path inside extract_surface_metrics
    fwd = 60_000.0
    k_obs = np.linspace(-0.35, 0.35, 11)
    strikes = fwd * np.exp(k_obs)
    raw_quotes_surface = {
        7.0 / 365.0: {
            "strikes": strikes,
            "forward": fwd,
            "market_ivs": np.sqrt(np.asarray(svi_total_variance(k_obs, slices_clean[7.0 / 365.0])) / (7.0 / 365.0)),
        },
        30.0 / 365.0: {
            "strikes": strikes,
            "forward": fwd,
            "market_ivs": np.sqrt(np.asarray(svi_total_variance(k_obs, slices_clean[30.0 / 365.0])) / (30.0 / 365.0)),
        },
    }
    m_raw = extract_surface_metrics(raw_quotes_surface)
    assert m_raw["is_arbitrage_free"] is True
    assert math.isclose(m_raw["iv_7d"], m["iv_7d"], abs_tol=1.0e-4)
    assert math.isclose(m_raw["iv_30d"], m["iv_30d"], abs_tol=1.0e-4)
    assert math.isclose(m_raw["rr25_30d"], m["rr25_30d"], abs_tol=1.0e-3)

    # Inject calendar arbitrage between 30d and 90d
    slices_cal_arb = dict(slices_clean)
    slices_cal_arb[90.0 / 365.0] = SVIParams(a=0.010, b=0.080, rho=-0.25, m=0.02, sigma=0.25)
    m_arb = extract_surface_metrics(slices_cal_arb)
    assert m_arb["has_static_arbitrage"] is True
    assert m_arb["is_arbitrage_free"] is False
    assert len(m_arb["calendar_violations"]) == 1


# ---------------------------------------------------------------------------
# 5. Carry-Book Crash-Tail Hedge Optimizer
# ---------------------------------------------------------------------------


def test_crash_tail_hedge_improves_crash_equity_within_theta_budget() -> None:
    equity = 100_000.0
    gross = 2.5
    spot = 60_000.0
    tte_days = 30.0
    atm_iv = 0.65
    skew_slope = -0.25
    max_budget_pct = 0.015  # 1.5% annualized cap

    hedge = design_crash_tail_hedge(
        portfolio_equity_usd=equity,
        portfolio_gross=gross,
        spot=spot,
        tte_days=tte_days,
        atm_iv=atm_iv,
        skew_slope=skew_slope,
        max_annual_premium_pct=max_budget_pct,
    )

    # Strict budget compliance (including Deribit half-spread + fee execution friction!)
    assert hedge["total_cost_usd"] > 0.0
    assert hedge["total_exec_cost_usd"] > 0.0
    assert hedge["total_cost_usd"] <= hedge["period_budget_usd"] + 1.0e-9
    assert hedge["annualized_premium_pct"] <= max_budget_pct + 1.0e-12
    assert len(hedge["wings"]) >= 2  # Multi-wing ladder prevents single-strike pin risk

    # Notional cap respected
    total_notional = sum(w["notional_usd"] for w in hedge["wings"])
    assert total_notional <= equity * gross + 1.0e-6

    # Long OTM put portfolio Greeks have expected signs (negative delta, positive gamma/vega/volga, negative theta)
    pg = hedge["portfolio_greeks"]
    assert pg["delta_coin"] < 0.0
    assert pg["gamma"] > 0.0
    assert pg["vega_usd_per_100vol"] > 0.0
    assert pg["theta_usd_per_year"] < 0.0
    assert pg["volga"] > 0.0

    # Strictly improves -40% crash equity (and -30% and -50% crash equity) and reduces tail CVaR!
    s30 = hedge["scenarios"]["crash_30pct"]
    s40 = hedge["scenarios"]["crash_40pct"]
    s50 = hedge["scenarios"]["crash_50pct"]
    assert s30["hedged_equity_usd"] > s30["unhedged_equity_usd"]
    assert s40["hedged_equity_usd"] > s40["unhedged_equity_usd"]
    assert s50["hedged_equity_usd"] > s50["unhedged_equity_usd"]
    assert s40["equity_improvement_usd"] > 0.0
    assert hedge["hedged_tail_cvar_usd"] < hedge["unhedged_tail_cvar_usd"]
    assert hedge["cvar_reduction_pct"] > 0.0

    # Zero-budget edge case cleanly buys nothing
    zero_hedge = design_crash_tail_hedge(
        portfolio_equity_usd=equity,
        portfolio_gross=gross,
        spot=spot,
        tte_days=tte_days,
        atm_iv=atm_iv,
        skew_slope=skew_slope,
        max_annual_premium_pct=0.0,
    )
    assert zero_hedge["wings"] == []
    assert zero_hedge["total_cost_usd"] == 0.0
    assert zero_hedge["annualized_premium_pct"] == 0.0


@pytest.mark.parametrize(
    "tte_days,atm_iv,skew_slope,budget_pct",
    [
        (14.0, 0.50, -0.20, 0.015),
        (30.0, 0.65, -0.25, 0.015),
        (60.0, 0.80, -0.30, 0.020),
    ],
)
def test_crash_tail_hedge_robust_across_maturities_and_vol_regimes(
    tte_days: float,
    atm_iv: float,
    skew_slope: float,
    budget_pct: float,
) -> None:
    hedge = design_crash_tail_hedge(
        portfolio_equity_usd=250_000.0,
        portfolio_gross=2.0,
        spot=3_500.0,
        tte_days=tte_days,
        atm_iv=atm_iv,
        skew_slope=skew_slope,
        max_annual_premium_pct=budget_pct,
    )
    assert hedge["annualized_premium_pct"] <= budget_pct + 1.0e-12
    assert hedge["scenarios"]["crash_40pct"]["hedged_equity_usd"] > hedge["scenarios"]["crash_40pct"]["unhedged_equity_usd"]
    assert hedge["scenarios"]["crash_50pct"]["hedged_equity_usd"] > hedge["scenarios"]["crash_50pct"]["unhedged_equity_usd"]
    assert hedge["hedged_tail_cvar_usd"] < hedge["unhedged_tail_cvar_usd"]


def test_input_validation_guards() -> None:
    with pytest.raises(ValueError):
        SVIParams(a=0.01, b=-0.1, rho=0.0, m=0.0, sigma=0.1)
    with pytest.raises(ValueError):
        SVIParams(a=0.01, b=0.1, rho=1.0, m=0.0, sigma=0.1)
    with pytest.raises(ValueError):
        SVIParams(a=0.01, b=0.1, rho=0.0, m=0.0, sigma=0.0)
    with pytest.raises(ValueError):
        calibrate_svi_slice([90.0, 100.0, 110.0], 100.0, 0.1, [0.5, 0.5, 0.5])
    with pytest.raises(ValueError):
        bs_full_greeks(spot=0.0, strike=100.0, tte_years=0.1, iv=0.5)
    with pytest.raises(ValueError):
        bs_full_greeks(spot=100.0, strike=100.0, tte_years=-0.01, iv=0.5)
    with pytest.raises(ValueError):
        extract_surface_metrics({})
    # Non-monotonic timestamps rejected by causal signal generator
    h = _build_synthetic_surface_history(4)
    h[2]["timestamp"] = h[0]["timestamp"] - 1000
    with pytest.raises(ValueError):
        generate_vol_surface_signals_causal(h)


# ---------------------------------------------------------------------------
# 6. MANDATORY Lookahead Shuffling Test & Causal Regime Detection
# ---------------------------------------------------------------------------


def _build_synthetic_surface_history(n_steps: int = 35) -> list[dict]:
    """Deterministic multi-regime synthetic vol surface history (contango -> crisis -> recovery)."""
    history: list[dict] = []
    base_ms = 1_735_689_600_000  # 2025-01-01T00:00:00Z
    day_ms = 86_400_000

    for t in range(n_steps):
        if t < 18:
            # Calm contango with mild deterministic drift/oscillation
            osc = 0.002 * math.sin(0.7 * t)
            s7 = SVIParams(a=0.0038 + 0.2 * osc, b=0.045, rho=-0.28 - 0.03 * math.cos(t), m=0.01, sigma=0.14)
            s30 = SVIParams(a=0.0240 + 0.5 * osc, b=0.100, rho=-0.30 - 0.04 * math.sin(0.5 * t), m=0.02, sigma=0.22)
            s90 = SVIParams(a=0.1050 + osc, b=0.165, rho=-0.22, m=0.02, sigma=0.30)
            rv30 = 0.45
        elif t < 24:
            # Crisis backwardation: front-end 7d IV spikes above 90d IV with deep put skew
            shock = (t - 17) / 6.0
            s7 = SVIParams(a=0.0200 + 0.004 * shock, b=0.095, rho=-0.62, m=0.03, sigma=0.14)
            s30 = SVIParams(a=0.0680 + 0.008 * shock, b=0.155, rho=-0.58, m=0.03, sigma=0.20)
            s90 = SVIParams(a=0.1400 + 0.008 * shock, b=0.210, rho=-0.45, m=0.03, sigma=0.28)
            rv30 = 0.95
        else:
            # Recovery back toward calm contango
            rec = (t - 23) / 12.0
            s7 = SVIParams(a=0.0045 + 0.001 * (1.0 - rec), b=0.050, rho=-0.30, m=0.01, sigma=0.15)
            s30 = SVIParams(a=0.0260, b=0.105, rho=-0.28, m=0.02, sigma=0.22)
            s90 = SVIParams(a=0.1100, b=0.170, rho=-0.20, m=0.02, sigma=0.30)
            rv30 = 0.50

        ev_ms = base_ms + t * day_ms
        history.append(
            {
                "timestamp": ev_ms,
                "event_ms": ev_ms,
                "recv_ms": ev_ms + 250,
                "realized_vol_30d": rv30,
                "slices": {
                    7.0 / 365.0: s7,
                    30.0 / 365.0: s30,
                    90.0 / 365.0: s90,
                },
            }
        )
    return history


def test_mandatory_lookahead_shuffling_invariance() -> None:
    """GROUND_TRUTH.md §6.5 mandatory test: scrambling future slices > t0 changes NOTHING <= t0."""
    history_orig = _build_synthetic_surface_history(35)
    cfg = VolSurfaceSignalConfig(lookback=15, min_history=5)
    sig_orig = generate_vol_surface_signals_causal(history_orig, config=cfg)

    assert len(sig_orig) == len(history_orig)
    # Sanity check that the synthetic history actually exercises multiple regimes
    regimes = {s["regime"] for s in sig_orig}
    assert "CALM_CONTANGO" in regimes
    assert "CRISIS_BACKWARDATION" in regimes

    # Verify carry throttle & zero short-vol during crisis backwardation
    crisis_rows = [s for s in sig_orig if s["regime"] == "CRISIS_BACKWARDATION"]
    assert all(r["vol_carry_signal"] == 0.0 for r in crisis_rows)
    assert all(r["carry_risk_scale"] < 0.60 for r in crisis_rows)

    for t0 in (6, 15, 20, 28):
        # 1. Scramble & violently corrupt ALL future surfaces strictly after t0
        history_scrambled = copy.deepcopy(history_orig)
        future_slices = [copy.deepcopy(row["slices"]) for row in history_orig[t0 + 1 :]]
        future_slices.reverse()
        for offset, row in enumerate(history_scrambled[t0 + 1 :]):
            # Reverse order AND inject extreme vol/skew spikes into future slices
            swapped = future_slices[offset]
            row["slices"] = {
                7.0 / 365.0: SVIParams(a=0.045, b=0.14, rho=-0.75, m=0.05, sigma=0.12),
                30.0 / 365.0: swapped[30.0 / 365.0],
                90.0 / 365.0: SVIParams(a=0.220, b=0.25, rho=0.45, m=-0.05, sigma=0.35),
            }
            row["realized_vol_30d"] = 1.80

        sig_scrambled = generate_vol_surface_signals_causal(history_scrambled, config=cfg)

        # Bit-for-bit equality for EVERY index <= t0!
        assert sig_scrambled[: t0 + 1] == sig_orig[: t0 + 1]

        # 2. Truncating the future entirely also leaves <= t0 bit-for-bit identical!
        sig_truncated = generate_vol_surface_signals_causal(history_orig[: t0 + 1], config=cfg)
        assert sig_truncated == sig_orig[: t0 + 1]


def test_shuffled_label_null_control_and_clock_staleness_guard() -> None:
    """Verify shuffled forward returns yield near-zero IC and stale/arb snapshots are gated."""
    history = _build_synthetic_surface_history(45)
    signals = generate_vol_surface_signals_causal(history)
    scores = np.array([s["composite_dislocation_score"] for s in signals[6:]], dtype=np.float64)

    # Shuffled-label control: mean correlation across deterministic permutations must sit near zero.
    rng = np.random.default_rng(20261122)
    base_labels = np.sin(np.linspace(0.0, 6.0, scores.size))
    corrs = []
    for _ in range(200):
        perm = rng.permutation(base_labels)
        c = float(np.corrcoef(scores, perm)[0, 1]) if np.std(scores) > 0 else 0.0
        corrs.append(c)
    assert abs(float(np.mean(corrs))) < 0.05

    # Stale snapshot (recv_ms - event_ms > max_quote_age_ms) must emit STALE and zero signals
    stale_hist = copy.deepcopy(history[:8])
    stale_hist[6]["recv_ms"] = stale_hist[6]["event_ms"] + 120_000  # 120s stale
    stale_sigs = generate_vol_surface_signals_causal(stale_hist)
    assert stale_sigs[6]["is_stale"] is True
    assert stale_sigs[6]["is_valid"] is False
    assert stale_sigs[6]["regime"] == "STALE"
    assert stale_sigs[6]["composite_dislocation_score"] == 0.0
    assert stale_sigs[6]["vol_carry_signal"] == 0.0

    # Static arbitrage snapshot must trigger ARB_ALERT and suppress directional vol carry
    arb_hist = copy.deepcopy(history[:8])
    arb_hist[6]["slices"][90.0 / 365.0] = SVIParams(a=0.001, b=0.02, rho=0.0, m=0.0, sigma=0.20)
    arb_sigs = generate_vol_surface_signals_causal(arb_hist)
    assert arb_sigs[6]["static_arb_alert"] is True
    assert arb_sigs[6]["regime"] == "ARB_ALERT"
    assert arb_sigs[6]["vol_carry_signal"] == 0.0
    assert arb_sigs[6]["composite_dislocation_score"] == 0.0


# ---------------------------------------------------------------------------
# 7. Strict JSON-Safety & Offline AST Purity Audit
# ---------------------------------------------------------------------------


def test_strict_json_safety_across_all_public_outputs() -> None:
    k_grid = np.linspace(-1.2, 1.2, 121)
    p_short = SVIParams(a=0.008, b=0.07, rho=-0.30, m=0.01, sigma=0.16)
    p_long = SVIParams(a=0.045, b=0.14, rho=-0.25, m=0.02, sigma=0.25)

    strikes = 60_000.0 * np.exp(np.linspace(-0.35, 0.35, 11))
    ivs = np.sqrt(np.asarray(svi_total_variance(np.log(strikes / 60_000.0), p_short)) / (14.0 / 365.0))

    payloads = [
        p_short.to_dict(),
        check_butterfly_no_arb(k_grid, p_short),
        check_calendar_no_arb(k_grid, p_short, p_long),
        calibrate_svi_slice(strikes, 60_000.0, 14.0 / 365.0, ivs),
        bs_full_greeks(60_000.0, 50_000.0, 30.0 / 365.0, 0.70, is_call=False, inverse_coin_margined=False),
        bs_full_greeks(60_000.0, 50_000.0, 30.0 / 365.0, 0.70, is_call=False, inverse_coin_margined=True),
        bs_full_greeks(60_000.0, 60_000.0, 0.0, 0.70, is_call=True, inverse_coin_margined=True),
        extract_surface_metrics({14.0 / 365.0: p_short, 90.0 / 365.0: p_long}),
        design_crash_tail_hedge(100_000.0, 2.0, 60_000.0, 30.0, 0.65, -0.25, 0.015),
        generate_vol_surface_signals_causal(_build_synthetic_surface_history(10)),
    ]

    for obj in payloads:
        encoded = json.dumps(obj, allow_nan=False)
        decoded = json.loads(encoded)
        assert decoded == obj


def test_module_static_purity_zero_io_network_or_rng() -> None:
    source = MODULE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source)

    allowed_roots = {"__future__", "dataclasses", "math", "typing", "numpy", "scipy"}
    forbidden_calls = {"open", "eval", "exec", "compile", "__import__"}

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                assert root in allowed_roots, f"Disallowed import: {alias.name}"
        elif isinstance(node, ast.ImportFrom):
            assert node.module is not None
            root = node.module.split(".")[0]
            assert root in allowed_roots, f"Disallowed from-import: {node.module}"
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id not in forbidden_calls, f"Forbidden call: {node.func.id}"
