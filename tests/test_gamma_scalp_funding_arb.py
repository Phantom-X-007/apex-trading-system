"""Offline deterministic verification suite for apex/strategies/gamma_scalp_funding_arb.py.

Proves:
1. Exact central finite-difference agreement of ``bs_greeks`` (delta, gamma, vega, theta,
   vanna, volga) and put-call parity across Black-Scholes (zero/non-zero rate & dividend)
   and Black-76 forward pricing, plus zero-expiry and extreme-moneyness numerical stability.
2. Exact Whalley-Wilmott / Zakamouline bandwidth monotonic ``lambda^(1/3)`` scaling law,
   and strict hedge-cost & turnover reduction versus naive bar-by-bar hedging on identical
   high-volatility paths.
3. Honest gamma-scalping economics: realized vol > implied vol generates positive net
   long-gamma PnL; realized vol < implied vol generates negative long-gamma PnL and
   positive capped short-VRP PnL; OTM wings protect capped short VRP during sudden crashes.
4. Optimal delta-hedge instrument selector switches from ``PERP`` to ``QUARTERLY_FUTURE``
   when perp funding drag exceeds future basis roll (both positive call-squeeze and
   negative put-panic regimes), stays in ``PERP`` when perp earns favorable carry, and
   saves realized funding carry inside full path simulation.
5. Exact zero-residual PnL attribution identity across the full simulated path (and at
   every individual step):
       ``gamma_pnl + theta_pnl + vega_pnl + funding_pnl - hedge_tcost_usd == total_pnl``
6. Causal vol skew, butterfly convexity, and funding-carry composite signal behavior
   (``LONG_GAMMA``, ``SHORT_VRP_CAPPED`` with mandatory wings, ``FLAT``, stale guards).
7. Mandatory ``GROUND_TRUTH.md`` §0.2 / §6.5 bit-for-bit lookahead shuffling invariance
   on BOTH signal scoring and path simulation, plus shuffled-label null control.
8. Strict JSON-safety (``allow_nan=False``) and AST zero-network / zero-signing / zero-I/O
   / zero-RNG static purity audit.
"""
from __future__ import annotations

import ast
import copy
import json
import math
from pathlib import Path

import numpy as np
import pytest

from apex.strategies.gamma_scalp_funding_arb import (
    GammaScalpSignalConfig,
    GammaScalpSimConfig,
    annualize_funding_rate,
    bs_greeks,
    compute_whalley_wilmott_band,
    score_vol_skew_and_carry_signal_causal,
    select_optimal_delta_hedge_instrument,
    simulate_gamma_scalp_stream_causal,
)

MODULE_PATH = Path(__file__).resolve().parents[1] / "apex" / "strategies" / "gamma_scalp_funding_arb.py"


# ---------------------------------------------------------------------------
# Helpers for Deterministic Synthetic Price/Vol/Funding Streams
# ---------------------------------------------------------------------------


def _build_deterministic_gbm_bars(
    *,
    n_bars: int = 240,
    s0: float = 50_000.0,
    realized_vol: float = 0.90,
    implied_vol: float = 0.55,
    bar_hours: float = 1.0,
    seed: int = 20261122,
    iv_drift: float = 0.0,
    perp_funding_ann: float = 0.0,
    future_basis_ann: float = 0.0,
) -> list[dict]:
    """Build a deterministic zero-mean log-return path with exact target realized vol."""
    rng = np.random.default_rng(seed)
    dt_years = bar_hours / (365.0 * 24.0)
    z = rng.standard_normal(n_bars - 1)
    # Normalize innovations so path realized volatility matches target exactly with zero drift
    z = z - np.mean(z)
    z = z / np.std(z, ddof=0)
    log_rets = realized_vol * math.sqrt(dt_years) * z

    spots = [s0]
    for r in log_rets:
        spots.append(spots[-1] * math.exp(float(r)))

    base_ms = 1_735_689_600_000  # 2025-01-01T00:00:00Z
    step_ms = int(bar_hours * 3_600_000)
    bars: list[dict] = []
    for i, px in enumerate(spots):
        iv_i = max(0.05, implied_vol + iv_drift * (i / max(1, n_bars - 1)))
        bars.append(
            {
                "timestamp": base_ms + i * step_ms,
                "spot": float(px),
                "iv": float(iv_i),
                "perp_funding_rate_ann": float(perp_funding_ann),
                "future_basis_ann": float(future_basis_ann),
            }
        )
    return bars


def _build_synthetic_vol_skew_history(n_steps: int = 45) -> list[dict]:
    """Deterministic multi-regime surface + funding stream: calm VRP -> panic -> squeeze -> recovery."""
    history: list[dict] = []
    base_ms = 1_735_689_600_000
    day_ms = 86_400_000
    spot = 60_000.0

    for t in range(n_steps):
        if t < 18:
            # Calm contango with rich IV > RV -> SHORT_VRP_CAPPED
            spot *= math.exp(0.004 * math.sin(0.8 * t))
            atm_iv = 0.68 + 0.01 * math.cos(0.5 * t)
            rv = 0.44 + 0.01 * math.sin(0.4 * t)
            rr25 = -0.02 + 0.004 * math.sin(0.6 * t)
            bf25 = 0.030 + 0.002 * math.cos(0.7 * t)
            fund_ann = 0.08 + 0.015 * math.sin(0.5 * t)
            basis_ann = 0.07
            term_slope = 0.05
        elif t < 26:
            # Put panic + RV explosion -> LONG_GAMMA
            spot *= math.exp(-0.032 if t % 2 == 0 else 0.022)
            atm_iv = 0.72 + 0.01 * (t - 18)
            rv = 0.98 + 0.02 * (t - 18)
            rr25 = -0.14 - 0.01 * (t - 18)
            bf25 = 0.022
            fund_ann = -0.55 - 0.04 * (t - 18)
            basis_ann = -0.05
            term_slope = -0.06
        elif t < 34:
            # Upside call-skew squeeze with extreme positive perp funding -> LONG_GAMMA
            spot *= math.exp(0.030 if t % 2 == 0 else -0.012)
            atm_iv = 0.70
            rv = 0.88
            rr25 = 0.12 + 0.01 * (t - 26)
            bf25 = 0.025
            fund_ann = 0.65 + 0.05 * (t - 26)
            basis_ann = 0.12
            term_slope = -0.01
        else:
            # Neutral recovery
            spot *= math.exp(0.006 * math.cos(0.9 * t))
            atm_iv = 0.56
            rv = 0.55
            rr25 = -0.02
            bf25 = 0.030
            fund_ann = 0.10
            basis_ann = 0.09
            term_slope = 0.01

        ev_ms = base_ms + t * day_ms
        history.append(
            {
                "timestamp": ev_ms,
                "event_ms": ev_ms,
                "recv_ms": ev_ms + 200,
                "spot": float(spot),
                "atm_iv": float(atm_iv),
                "realized_vol": float(rv),
                "rr25": float(rr25),
                "bf25": float(bf25),
                "perp_funding_rate_ann": float(fund_ann),
                "future_basis_ann": float(basis_ann),
                "term_slope": float(term_slope),
                "equity_usd": 100_000.0,
            }
        )
    return history


# ---------------------------------------------------------------------------
# 1. Exact Black-Scholes / Black-76 Finite-Difference Greeks & Stability
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("is_call", [True, False])
@pytest.mark.parametrize("strike", [75.0, 100.0, 130.0])
@pytest.mark.parametrize(
    "rate,dividend_yield,black76",
    [
        (0.0, 0.0, False),
        (0.05, 0.0, False),
        (0.05, 0.02, False),
        (0.05, 0.0, True),
    ],
)
def test_bs_greeks_exact_finite_difference_agreement(
    is_call: bool,
    strike: float,
    rate: float,
    dividend_yield: float,
    black76: bool,
) -> None:
    spot = 100.0
    tte = 45.0 / 365.0
    iv = 0.68

    g = bs_greeks(
        spot=spot,
        strike=strike,
        tte_years=tte,
        iv=iv,
        is_call=is_call,
        rate=rate,
        dividend_yield=dividend_yield,
        black76=black76,
    )

    ds = 1.0e-4 * spot
    dv = 1.0e-5
    dt = 1.0e-6

    up_s = bs_greeks(spot + ds, strike, tte, iv, is_call, rate, dividend_yield, black76)
    dn_s = bs_greeks(spot - ds, strike, tte, iv, is_call, rate, dividend_yield, black76)
    up_v = bs_greeks(spot, strike, tte, iv + dv, is_call, rate, dividend_yield, black76)
    dn_v = bs_greeks(spot, strike, tte, iv - dv, is_call, rate, dividend_yield, black76)
    up_t = bs_greeks(spot, strike, tte + dt, iv, is_call, rate, dividend_yield, black76)
    dn_t = bs_greeks(spot, strike, tte - dt, iv, is_call, rate, dividend_yield, black76)

    fd_delta = (up_s["price"] - dn_s["price"]) / (2.0 * ds)
    fd_gamma = (up_s["delta"] - dn_s["delta"]) / (2.0 * ds)
    fd_gamma_2nd = (up_s["price"] - 2.0 * g["price"] + dn_s["price"]) / (ds * ds)
    fd_vega = (up_v["price"] - dn_v["price"]) / (2.0 * dv)
    fd_theta = -(up_t["price"] - dn_t["price"]) / (2.0 * dt)
    fd_vanna_dv = (up_v["delta"] - dn_v["delta"]) / (2.0 * dv)
    fd_vanna_ds = (up_s["vega"] - dn_s["vega"]) / (2.0 * ds)
    fd_volga = (up_v["vega"] - dn_v["vega"]) / (2.0 * dv)

    assert math.isclose(g["delta"], fd_delta, rel_tol=1.0e-6, abs_tol=1.0e-7)
    assert math.isclose(g["gamma"], fd_gamma, rel_tol=1.0e-6, abs_tol=1.0e-7)
    assert math.isclose(g["gamma"], fd_gamma_2nd, rel_tol=1.0e-5, abs_tol=1.0e-7)
    assert math.isclose(g["vega"], fd_vega, rel_tol=1.0e-6, abs_tol=1.0e-7)
    assert math.isclose(g["theta"], fd_theta, rel_tol=1.0e-6, abs_tol=1.0e-6)
    assert math.isclose(g["vanna"], fd_vanna_dv, rel_tol=1.0e-6, abs_tol=1.0e-7)
    assert math.isclose(g["vanna"], fd_vanna_ds, rel_tol=1.0e-6, abs_tol=1.0e-7)
    assert math.isclose(g["volga"], fd_volga, rel_tol=1.0e-6, abs_tol=1.0e-6)

    # Exact Black-Scholes / Black-76 PDE identity:
    # Theta + 0.5 * iv^2 * S^2 * Gamma + (r - q) * S * Delta - r * V == 0
    q_eff = rate if black76 else dividend_yield
    pde_res = (
        g["theta"]
        + 0.5 * iv * iv * spot * spot * g["gamma"]
        + (rate - q_eff) * spot * g["delta"]
        - rate * g["price"]
    )
    assert abs(pde_res) < 1.0e-9


def test_bs_greeks_put_call_parity_zero_expiry_and_extreme_stability() -> None:
    spot, strike, tte, iv, rate = 60_000.0, 55_000.0, 30.0 / 365.0, 0.72, 0.04
    c_b76 = bs_greeks(spot, strike, tte, iv, is_call=True, rate=rate, black76=True)
    p_b76 = bs_greeks(spot, strike, tte, iv, is_call=False, rate=rate, black76=True)
    disc = math.exp(-rate * tte)
    assert math.isclose(c_b76["price"] - p_b76["price"], (spot - strike) * disc, abs_tol=1.0e-9)
    assert math.isclose(c_b76["delta"] - p_b76["delta"], disc, abs_tol=1.0e-12)

    # Zero-expiry guards (ITM, ATM, OTM for calls and puts)
    c_itm = bs_greeks(110.0, 100.0, 0.0, 0.60, is_call=True)
    c_atm = bs_greeks(100.0, 100.0, 0.0, 0.60, is_call=True)
    c_otm = bs_greeks(90.0, 100.0, 0.0, 0.60, is_call=True)
    p_itm = bs_greeks(90.0, 100.0, 0.0, 0.60, is_call=False)
    assert c_itm["price"] == 10.0 and c_itm["delta"] == 1.0 and c_itm["gamma"] == 0.0 and c_itm["expired"] is True
    assert c_atm["price"] == 0.0 and c_atm["delta"] == 0.5 and c_atm["theta"] == 0.0
    assert c_otm["price"] == 0.0 and c_otm["delta"] == 0.0
    assert p_itm["price"] == 10.0 and p_itm["delta"] == -1.0 and p_itm["vega"] == 0.0

    # Deep OTM / near-expiry extreme stability (|d1| > 40 -> zero NaN/Inf!)
    extreme = bs_greeks(100.0, 1000.0, 1.0e-6, 0.50, is_call=True)
    for k in ("price", "delta", "gamma", "vega", "theta", "vanna", "volga"):
        assert math.isfinite(extreme[k])
    assert extreme["price"] == 0.0 and extreme["vanna"] == 0.0 and extreme["volga"] == 0.0

    # Ultra-tiny tte ATM stability guard
    tiny_atm = bs_greeks(100.0, 100.0, 1.0e-14, 0.50, is_call=True)
    assert tiny_atm["expired"] is True
    assert math.isfinite(tiny_atm["gamma"]) and tiny_atm["gamma"] == 0.0


# ---------------------------------------------------------------------------
# 2. Whalley-Wilmott / Zakamouline Bandwidth Scaling & Hedge Cost Reduction
# ---------------------------------------------------------------------------


def test_whalley_wilmott_band_exact_lambda_cube_root_monotonic_scaling() -> None:
    spot = 50_000.0
    gamma = 9.0e-5
    gamma_risk = 2.0e-5
    rate = 0.04
    tte = 30.0 / 365.0

    b_zero = compute_whalley_wilmott_band(spot, gamma, 0.0, gamma_risk, rate, tte)
    assert b_zero["delta_band"] == 0.0

    lambdas = [1.0e-4, 2.0e-4, 4.0e-4, 8.0e-4, 1.6e-3, 6.4e-3]
    bands = [
        compute_whalley_wilmott_band(spot, gamma, lam, gamma_risk, rate, tte, iv=0.65)["delta_band"]
        for lam in lambdas
    ]

    # Strictly monotonic increasing in transaction cost lambda
    assert all(bands[i] < bands[i + 1] for i in range(len(bands) - 1))

    # Exact lambda^(1/3) scaling: 8x lambda => exactly 2x delta_band!
    assert math.isclose(bands[3] / bands[0], 2.0, rel_tol=1.0e-12)
    assert math.isclose(bands[5] / bands[3], 2.0, rel_tol=1.0e-12)

    # Exact symmetry for short vs long gamma (Gamma^2)
    b_long = compute_whalley_wilmott_band(spot, +gamma, 6.5e-4, gamma_risk, rate, tte)
    b_short = compute_whalley_wilmott_band(spot, -gamma, 6.5e-4, gamma_risk, rate, tte)
    assert math.isclose(b_long["delta_band"], b_short["delta_band"], rel_tol=1.0e-14)

    # Zakamouline finite-horizon linear offset present when iv & tte > 0
    b_zak = compute_whalley_wilmott_band(spot, gamma, 6.5e-4, gamma_risk, rate, tte, iv=0.65)
    assert b_zak["zakamouline_linear_offset"] > 0.0
    assert b_zak["zakamouline_band"] > b_zak["delta_band"]


def test_whalley_wilmott_reduces_hedge_cost_vs_naive_bar_by_bar_hedging() -> None:
    bars = _build_deterministic_gbm_bars(
        n_bars=240,
        s0=50_000.0,
        realized_vol=0.95,
        implied_vol=0.55,
        bar_hours=1.0,
        seed=777,
    )

    naive = simulate_gamma_scalp_stream_causal(
        bars,
        GammaScalpSimConfig(
            position_structure="LONG_STRADDLE",
            contracts=1.0,
            initial_tte_days=30.0,
            bar_hours=1.0,
            perp_fee_bp=4.5,
            perp_half_spread_bp=2.0,
            use_whalley_wilmott=False,
        ),
    )
    ww = simulate_gamma_scalp_stream_causal(
        bars,
        GammaScalpSimConfig(
            position_structure="LONG_STRADDLE",
            contracts=1.0,
            initial_tte_days=30.0,
            bar_hours=1.0,
            gamma_risk=5.0e-5,
            perp_fee_bp=4.5,
            perp_half_spread_bp=2.0,
            use_whalley_wilmott=True,
            rebalance_mode="boundary",
        ),
    )

    assert naive["n_rehedges"] > ww["n_rehedges"]
    assert ww["n_rehedges"] < 0.5 * naive["n_rehedges"]
    assert ww["hedge_tcost_usd"] < naive["hedge_tcost_usd"]
    assert ww["total_hedge_turnover_usd"] < naive["total_hedge_turnover_usd"]
    # Verify band actually enforced on every bar
    for step in ww["steps"]:
        assert abs(step["post_hedge_port_delta"]) <= step["delta_band"] + 1.0e-9
        if not step["rehedged"]:
            assert step["hedge_trade_coins"] == 0.0
            assert step["hedge_tcost_usd"] == 0.0

    # Hyperliquid $10 minimum notional guard skips tiny dust re-hedges while keeping zero residual
    dust_guard = simulate_gamma_scalp_stream_causal(
        bars[:40],
        GammaScalpSimConfig(
            position_structure="LONG_STRADDLE",
            contracts=0.001,  # tiny position so tiny band re-hedges fall under $10
            initial_tte_days=30.0,
            bar_hours=1.0,
            use_whalley_wilmott=False,
            min_order_usd=10.0,
        ),
    )
    assert abs(dust_guard["attribution_residual_usd"]) < 1.0e-10
    assert dust_guard["n_rehedges"] < 39


# ---------------------------------------------------------------------------
# 3. Honest Gamma-Scalping Economics (RV > IV vs. RV < IV & Crash Wings)
# ---------------------------------------------------------------------------


def test_honest_gamma_scalp_economics_rv_gt_iv_vs_rv_lt_iv() -> None:
    # High realized vol (95%) vs cheap implied vol (50%) -> LONG_STRADDLE prints positive net PnL
    high_rv_bars = _build_deterministic_gbm_bars(
        n_bars=240,
        s0=50_000.0,
        realized_vol=0.95,
        implied_vol=0.50,
        bar_hours=1.0,
        seed=101,
    )
    res_long_win = simulate_gamma_scalp_stream_causal(
        high_rv_bars,
        GammaScalpSimConfig(
            position_structure="LONG_STRADDLE",
            contracts=1.0,
            initial_tte_days=30.0,
            bar_hours=1.0,
            gamma_risk=8.0e-5,
            use_whalley_wilmott=True,
        ),
    )
    assert res_long_win["realized_vol_ann"] > res_long_win["mean_implied_vol_ann"]
    assert res_long_win["gamma_pnl"] > abs(res_long_win["theta_pnl"])
    assert res_long_win["theta_pnl"] < 0.0
    assert res_long_win["total_pnl"] > 0.0

    # Low realized vol (25%) vs rich implied vol (80%) -> LONG_STRADDLE bleeds theta (negative PnL!)
    low_rv_bars = _build_deterministic_gbm_bars(
        n_bars=240,
        s0=50_000.0,
        realized_vol=0.25,
        implied_vol=0.80,
        bar_hours=1.0,
        seed=202,
    )
    res_long_lose = simulate_gamma_scalp_stream_causal(
        low_rv_bars,
        GammaScalpSimConfig(
            position_structure="LONG_STRADDLE",
            contracts=1.0,
            initial_tte_days=30.0,
            bar_hours=1.0,
            gamma_risk=8.0e-5,
            use_whalley_wilmott=True,
        ),
    )
    assert res_long_lose["realized_vol_ann"] < res_long_lose["mean_implied_vol_ann"]
    assert res_long_lose["total_pnl"] < 0.0

    # Same low-RV / rich-IV path on SHORT_STRADDLE_CAPPED -> earns positive VRP carry!
    res_short_win = simulate_gamma_scalp_stream_causal(
        low_rv_bars,
        GammaScalpSimConfig(
            position_structure="SHORT_STRADDLE_CAPPED",
            contracts=1.0,
            initial_tte_days=30.0,
            bar_hours=1.0,
            gamma_risk=8.0e-5,
            use_whalley_wilmott=True,
        ),
    )
    assert res_short_win["theta_pnl"] > 0.0
    assert res_short_win["total_pnl"] > 0.0


def test_short_vrp_capped_wings_protect_against_gap_crash() -> None:
    # Sudden -35% overnight crash gap with simultaneous IV spike
    base_ms = 1_735_689_600_000
    crash_bars = [
        {"timestamp": base_ms + 0 * 3_600_000, "spot": 50_000.0, "iv": 0.65},
        {"timestamp": base_ms + 1 * 3_600_000, "spot": 49_800.0, "iv": 0.66},
        {"timestamp": base_ms + 2 * 3_600_000, "spot": 32_500.0, "iv": 1.15},
        {"timestamp": base_ms + 3 * 3_600_000, "spot": 31_000.0, "iv": 1.20},
    ]
    naked = simulate_gamma_scalp_stream_causal(
        crash_bars,
        GammaScalpSimConfig(position_structure="SHORT_STRADDLE", contracts=1.0, initial_tte_days=30.0),
    )
    capped = simulate_gamma_scalp_stream_causal(
        crash_bars,
        GammaScalpSimConfig(
            position_structure="SHORT_STRADDLE_CAPPED",
            contracts=1.0,
            initial_tte_days=30.0,
            wing_put_delta=0.15,
            wing_put_ratio=1.50,
        ),
    )
    assert capped["total_pnl"] > naked["total_pnl"]


# ---------------------------------------------------------------------------
# 4. Perp vs. Dated-Future Delta-Hedge Instrument Selector
# ---------------------------------------------------------------------------


def test_hedge_instrument_selector_switches_perp_to_future_on_adverse_funding() -> None:
    # Case A: LONG hedge during call-skew squeeze (perp funding +45%/yr >> future basis +10%/yr)
    sel_long_squeeze = select_optimal_delta_hedge_instrument(
        hedge_delta_coins=+2.0,
        perp_funding_rate_ann=0.45,
        future_basis_ann=0.10,
        spot=50_000.0,
        current_instrument="PERP",
        expected_hold_days=7.0,
    )
    assert sel_long_squeeze["selected_instrument"] == "QUARTERLY_FUTURE"
    assert sel_long_squeeze["switched"] is True
    assert sel_long_squeeze["annualized_carry_saving"] > 0.30
    assert sel_long_squeeze["expected_period_saving_usd"] > 0.0

    # Case B: SHORT hedge during call-skew squeeze (perp RECEIVES +45%/yr > future +10%/yr) -> stay PERP!
    sel_short_squeeze = select_optimal_delta_hedge_instrument(
        hedge_delta_coins=-2.0,
        perp_funding_rate_ann=0.45,
        future_basis_ann=0.10,
        current_instrument="PERP",
    )
    assert sel_short_squeeze["selected_instrument"] == "PERP"
    assert sel_short_squeeze["switched"] is False
    assert sel_short_squeeze["perp_carry_cost_ann"] < sel_short_squeeze["future_carry_cost_ann"]

    # Case C: SHORT hedge during put-panic (perp funding -50%/yr vs future basis -5%/yr) -> switch FUTURE!
    sel_short_panic = select_optimal_delta_hedge_instrument(
        hedge_delta_coins=-2.0,
        perp_funding_rate_ann=-0.50,
        future_basis_ann=-0.05,
        current_instrument="PERP",
    )
    assert sel_short_panic["selected_instrument"] == "QUARTERLY_FUTURE"
    assert sel_short_panic["switched"] is True
    assert sel_short_panic["annualized_carry_saving"] > 0.40

    # Case D: LONG hedge during put-panic (perp RECEIVES -50%/yr -> -(-50%) = +50% carry) -> stay PERP!
    sel_long_panic = select_optimal_delta_hedge_instrument(
        hedge_delta_coins=+2.0,
        perp_funding_rate_ann=-0.50,
        future_basis_ann=-0.05,
        current_instrument="PERP",
    )
    assert sel_long_panic["selected_instrument"] == "PERP"
    assert sel_long_panic["switched"] is False

    # Case E: Hysteresis prevents churning on tiny carry differential (11% vs 10%)
    sel_hyst = select_optimal_delta_hedge_instrument(
        hedge_delta_coins=+2.0,
        perp_funding_rate_ann=0.11,
        future_basis_ann=0.10,
        current_instrument="PERP",
        expected_hold_days=7.0,
        switch_buffer_ann=0.005,
    )
    assert sel_hyst["selected_instrument"] == "PERP"
    assert sel_hyst["switched"] is False

    # Case F: Venue-clock funding annualization helper (HL 1h floor 0.0000125 -> 10.95%/yr)
    assert math.isclose(annualize_funding_rate(0.0000125, 1.0), 0.1095, rel_tol=1.0e-12)
    assert math.isclose(annualize_funding_rate(0.0001, 8.0), 0.1095, rel_tol=1.0e-12)
    sel_from_1h = select_optimal_delta_hedge_instrument(
        hedge_delta_coins=+1.0,
        perp_funding_rate_ann=None,
        perp_funding_rate_per_interval=0.0001,  # 87.6%/yr on 1h HL clock!
        funding_interval_hours=1.0,
        future_basis_ann=0.10,
    )
    assert sel_from_1h["selected_instrument"] == "QUARTERLY_FUTURE"


def test_dynamic_hedge_selector_saves_carry_in_path_simulation() -> None:
    # Long put requires LONG delta hedge (+delta). Extreme +80%/yr perp funding vs +8%/yr future basis!
    bars = _build_deterministic_gbm_bars(
        n_bars=180,
        s0=50_000.0,
        realized_vol=0.65,
        implied_vol=0.60,
        bar_hours=1.0,
        seed=303,
        perp_funding_ann=0.80,
        future_basis_ann=0.08,
    )
    static_perp = simulate_gamma_scalp_stream_causal(
        bars,
        GammaScalpSimConfig(
            position_structure="LONG_PUT",
            contracts=1.0,
            initial_tte_days=30.0,
            dynamic_hedge_selection=False,
            default_hedge_instrument="PERP",
        ),
    )
    dynamic_sel = simulate_gamma_scalp_stream_causal(
        bars,
        GammaScalpSimConfig(
            position_structure="LONG_PUT",
            contracts=1.0,
            initial_tte_days=30.0,
            dynamic_hedge_selection=True,
            default_hedge_instrument="PERP",
        ),
    )
    assert dynamic_sel["future_bars"] > 0
    assert dynamic_sel["funding_pnl"] > static_perp["funding_pnl"]
    assert dynamic_sel["total_pnl"] > static_perp["total_pnl"]


# ---------------------------------------------------------------------------
# 5. Exact Zero-Residual PnL Attribution Identity
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "structure,use_ww,dynamic_sel,iv_drift,auto_roll",
    [
        ("LONG_STRADDLE", True, False, 0.0, False),
        ("LONG_STRADDLE", False, True, +0.18, False),
        ("SHORT_STRADDLE_CAPPED", True, True, -0.15, False),
        ("LONG_CALL", True, True, +0.10, True),
    ],
)
def test_exact_zero_residual_pnl_attribution_identity(
    structure: str,
    use_ww: bool,
    dynamic_sel: bool,
    iv_drift: float,
    auto_roll: bool,
) -> None:
    # Include changing spot, changing IV, time decay, non-zero funding/basis, and optional rolling
    bars = _build_deterministic_gbm_bars(
        n_bars=160,
        s0=60_000.0,
        realized_vol=0.85,
        implied_vol=0.60,
        bar_hours=4.0,
        seed=505,
        iv_drift=iv_drift,
        perp_funding_ann=0.35,
        future_basis_ann=0.10,
    )
    # Vary perp funding mid-stream to force real dynamic switching + carry accrual
    for i, b in enumerate(bars):
        if i >= 60:
            b["perp_funding_rate_ann"] = -0.45
            b["future_basis_ann"] = -0.04

    sim = simulate_gamma_scalp_stream_causal(
        bars,
        GammaScalpSimConfig(
            position_structure=structure,
            contracts=1.5,
            initial_tte_days=20.0,
            bar_hours=4.0,
            gamma_risk=4.0e-5,
            use_whalley_wilmott=use_ww,
            dynamic_hedge_selection=dynamic_sel,
            auto_roll=auto_roll,
            roll_dte_days=3.0,
        ),
    )

    # Exact path-level identity:
    # gamma_pnl + theta_pnl + vega_pnl + funding_pnl - hedge_tcost_usd == total_pnl
    reconstructed_total = (
        sim["gamma_pnl"]
        + sim["theta_pnl"]
        + sim["vega_pnl"]
        + sim["funding_pnl"]
        - sim["hedge_tcost_usd"]
    )
    assert math.isclose(reconstructed_total, sim["total_pnl"], rel_tol=0.0, abs_tol=1.0e-9)
    assert abs(sim["attribution_residual_usd"]) < 1.0e-9
    assert math.isclose(
        sim["perp_funding_pnl"] + sim["future_roll_pnl"],
        sim["funding_pnl"],
        rel_tol=0.0,
        abs_tol=1.0e-10,
    )
    assert math.isclose(
        sim["total_pnl"] - sim["option_tcost_usd"],
        sim["total_pnl_net_all_costs"],
        rel_tol=0.0,
        abs_tol=1.0e-10,
    )

    # Exact step-by-step zero-residual identity and cumulative sum consistency
    running = 0.0
    for step in sim["steps"]:
        step_sum = (
            step["gamma_pnl"]
            + step["theta_pnl"]
            + step["vega_pnl"]
            + step["funding_pnl"]
            - step["hedge_tcost_usd"]
        )
        assert math.isclose(step_sum, step["total_pnl"], rel_tol=0.0, abs_tol=1.0e-9)
        assert abs(step["attribution_residual_usd"]) < 1.0e-9
        running += step["total_pnl"]
        assert math.isclose(running, step["cumulative_total_pnl"], rel_tol=0.0, abs_tol=1.0e-8)

    assert math.isclose(running, sim["total_pnl"], rel_tol=0.0, abs_tol=1.0e-8)
    if iv_drift != 0.0:
        assert abs(sim["vega_pnl"]) > 1.0
    if auto_roll:
        assert sim["n_rolls"] >= 1


# ---------------------------------------------------------------------------
# 6. Causal Vol Skew & Funding-Carry Signal Regimes & Guards
# ---------------------------------------------------------------------------


def test_causal_vol_skew_signal_regimes_wings_and_staleness_guards() -> None:
    history = _build_synthetic_vol_skew_history(45)
    cfg = GammaScalpSignalConfig(lookback=15, min_history=5)
    signals = score_vol_skew_and_carry_signal_causal(history, config=cfg)

    assert len(signals) == len(history)
    exposures = {s["target_exposure"] for s in signals}
    assert "SHORT_VRP_CAPPED" in exposures
    assert "LONG_GAMMA" in exposures
    assert "FLAT" in exposures

    # Mandatory risk rule: EVERY SHORT_VRP_CAPPED emission MUST require OTM crash/squeeze wings
    for s in signals:
        assert s["target_notional_usd"] <= s["equity_usd"] * cfg.max_vol_notional_frac + 1.0e-9
        if s["target_exposure"] == "SHORT_VRP_CAPPED":
            assert s["wing_hedge_required"] is True
            assert s["wing_put_ratio"] >= 1.0
            assert s["wing_call_ratio"] >= 1.0
            assert abs(s["perp_funding_rate_ann"]) < cfg.funding_extreme_ann
        elif s["target_exposure"] == "LONG_GAMMA":
            assert s["wing_hedge_required"] is False
            assert s["target_contracts"] > 0.0
        else:
            assert s["target_notional_usd"] == 0.0
            assert s["target_contracts"] == 0.0

    # Stale quote guard (recv_ms - event_ms > max_quote_age_ms -> FLAT, zero size)
    stale_hist = copy.deepcopy(history[:10])
    stale_hist[7]["recv_ms"] = stale_hist[7]["event_ms"] + 90_000
    stale_sigs = score_vol_skew_and_carry_signal_causal(stale_hist, config=cfg)
    assert stale_sigs[7]["is_stale"] is True
    assert stale_sigs[7]["is_valid"] is False
    assert stale_sigs[7]["target_exposure"] == "FLAT"
    assert stale_sigs[7]["target_notional_usd"] == 0.0

    # Derive RR25/BF25 from raw 25D quotes, compute causal RV from spot, and apply funding_lag=1
    raw_25d_hist = []
    px = 50_000.0
    for i in range(12):
        px *= math.exp(0.03 if i % 2 == 0 else -0.025)
        raw_25d_hist.append(
            {
                "timestamp": 1_735_689_600_000 + i * 86_400_000,
                "spot": px,
                "atm_iv": 0.60,
                "iv_25c": 0.68,
                "iv_25p": 0.62,
                "perp_funding_rate": 0.00005 * (i + 1),  # 1h HL funding
                "funding_interval_hours": 1.0,
            }
        )
    lagged_sigs = score_vol_skew_and_carry_signal_causal(
        raw_25d_hist,
        config=GammaScalpSignalConfig(funding_lag=1, rv_window=6, min_history=4),
    )
    assert math.isclose(lagged_sigs[5]["rr25"], 0.06, abs_tol=1.0e-12)
    assert math.isclose(lagged_sigs[5]["bf25"], 0.05, abs_tol=1.0e-12)
    assert lagged_sigs[0]["perp_funding_rate_ann"] == 0.0  # lagged bar -1 unavailable
    assert math.isclose(
        lagged_sigs[1]["perp_funding_rate_ann"],
        annualize_funding_rate(0.00005, 1.0),
        rel_tol=1.0e-12,
    )
    assert lagged_sigs[-1]["realized_vol"] > 0.0


# ---------------------------------------------------------------------------
# 7. MANDATORY Lookahead Shuffling Invariance & Shuffled-Label Null Control
# ---------------------------------------------------------------------------


def test_mandatory_lookahead_shuffling_invariance_signal_and_simulator() -> None:
    """GROUND_TRUTH.md §0.2 / §6.5: scrambling or truncating data > t0 changes NOTHING <= t0."""
    # A) Causal signal generator lookahead invariance
    hist_orig = _build_synthetic_vol_skew_history(45)
    sig_cfg = GammaScalpSignalConfig(lookback=15, min_history=5)
    sig_orig = score_vol_skew_and_carry_signal_causal(hist_orig, config=sig_cfg)

    for t0 in (6, 15, 22, 32):
        hist_scrambled = copy.deepcopy(hist_orig)
        future_tail = list(reversed(copy.deepcopy(hist_orig[t0 + 1 :])))
        for k, row in enumerate(hist_scrambled[t0 + 1 :]):
            src = future_tail[k]
            row["spot"] = src["spot"] * 1.45
            row["atm_iv"] = 1.60
            row["realized_vol"] = 0.20
            row["rr25"] = 0.30
            row["bf25"] = 0.12
            row["perp_funding_rate_ann"] = 1.80
            row["future_basis_ann"] = -0.25

        sig_scrambled = score_vol_skew_and_carry_signal_causal(hist_scrambled, config=sig_cfg)
        assert sig_scrambled[: t0 + 1] == sig_orig[: t0 + 1]

        sig_truncated = score_vol_skew_and_carry_signal_causal(hist_orig[: t0 + 1], config=sig_cfg)
        assert sig_truncated == sig_orig[: t0 + 1]

    # B) Causal path simulator lookahead invariance
    bars_orig = _build_deterministic_gbm_bars(
        n_bars=120,
        s0=50_000.0,
        realized_vol=0.80,
        implied_vol=0.60,
        bar_hours=1.0,
        seed=909,
        iv_drift=0.10,
        perp_funding_ann=0.25,
        future_basis_ann=0.08,
    )
    sim_cfg = GammaScalpSimConfig(
        position_structure="LONG_STRADDLE",
        contracts=1.0,
        initial_tte_days=30.0,
        use_whalley_wilmott=True,
        dynamic_hedge_selection=True,
    )
    sim_orig = simulate_gamma_scalp_stream_causal(bars_orig, config=sim_cfg)

    for t0 in (10, 40, 85):
        bars_scrambled = copy.deepcopy(bars_orig)
        for row in bars_scrambled[t0 + 1 :]:
            row["spot"] = row["spot"] * 0.40
            row["iv"] = 1.90
            row["perp_funding_rate_ann"] = -2.0
            row["future_basis_ann"] = 0.50

        sim_scrambled = simulate_gamma_scalp_stream_causal(bars_scrambled, config=sim_cfg)
        assert sim_scrambled["steps"][: t0 + 1] == sim_orig["steps"][: t0 + 1]

        sim_truncated = simulate_gamma_scalp_stream_causal(bars_orig[: t0 + 1], config=sim_cfg)
        assert sim_truncated["steps"] == sim_orig["steps"][: t0 + 1]


def test_shuffled_label_null_control() -> None:
    """GROUND_TRUTH.md §6.5: composite score has zero correlation against shuffled future labels."""
    history = _build_synthetic_vol_skew_history(45)
    signals = score_vol_skew_and_carry_signal_causal(history)
    scores = np.array([s["composite_vol_score"] for s in signals[5:]], dtype=np.float64)

    rng = np.random.default_rng(20261122)
    base_labels = np.cos(np.linspace(0.0, 7.0, scores.size))
    corrs = [float(np.corrcoef(scores, rng.permutation(base_labels))[0, 1]) for _ in range(250)]
    assert abs(float(np.mean(corrs))) < 0.05


# ---------------------------------------------------------------------------
# 8. Input Validation, Strict JSON-Safety & Static AST Purity Audit
# ---------------------------------------------------------------------------


def test_input_validation_and_strict_json_safety() -> None:
    with pytest.raises(ValueError):
        bs_greeks(spot=0.0, strike=100.0, tte_years=0.1, iv=0.5)
    with pytest.raises(ValueError):
        bs_greeks(spot=100.0, strike=100.0, tte_years=-0.01, iv=0.5)
    with pytest.raises(ValueError):
        bs_greeks(spot=100.0, strike=100.0, tte_years=0.1, iv=0.5, dividend_yield=0.01, black76=True)
    with pytest.raises(ValueError):
        compute_whalley_wilmott_band(100.0, 0.01, -0.001, 1.0e-5)
    with pytest.raises(ValueError):
        compute_whalley_wilmott_band(100.0, 0.01, 0.001, 0.0)
    with pytest.raises(ValueError):
        annualize_funding_rate(0.0001, interval_hours=5.0)
    with pytest.raises(ValueError):
        simulate_gamma_scalp_stream_causal([])

    bars = _build_deterministic_gbm_bars(n_bars=25, seed=42)
    hist = _build_synthetic_vol_skew_history(12)
    payloads = [
        bs_greeks(50_000.0, 50_000.0, 30.0 / 365.0, 0.65, is_call=True),
        bs_greeks(50_000.0, 50_000.0, 0.0, 0.65, is_call=False, black76=True),
        compute_whalley_wilmott_band(50_000.0, 8.0e-5, 6.5e-4, 2.0e-5, iv=0.65, tte_years=30.0 / 365.0),
        select_optimal_delta_hedge_instrument(1.0, 0.30, 0.08, spot=50_000.0),
        select_optimal_delta_hedge_instrument(0.0, 0.30, 0.08, spot=50_000.0),
        score_vol_skew_and_carry_signal_causal(hist),
        simulate_gamma_scalp_stream_causal(bars, GammaScalpSimConfig(dynamic_hedge_selection=True)),
    ]
    for obj in payloads:
        encoded = json.dumps(obj, allow_nan=False)
        decoded = json.loads(encoded)
        assert decoded == obj


def test_ast_zero_network_zero_signing_zero_io_purity_audit() -> None:
    """Static AST audit enforcing pure stdlib + numpy/scipy only, zero network/signing/I/O/RNG."""
    source = MODULE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source)

    allowed_roots = {"__future__", "dataclasses", "math", "typing", "numpy", "scipy"}
    forbidden_calls = {"open", "eval", "exec", "compile", "__import__", "input", "breakpoint"}
    forbidden_attrs = {
        "urlopen",
        "Request",
        "connect",
        "socket",
        "sign_message",
        "sign_transaction",
        "from_key",
        "system",
        "popen",
        "run",
        "Popen",
        "read_text",
        "write_text",
        "read_bytes",
        "write_bytes",
        "default_rng",
        "RandomState",
    }

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                assert root in allowed_roots, f"Disallowed import: {alias.name}"
        elif isinstance(node, ast.ImportFrom):
            assert node.module is not None
            root = node.module.split(".")[0]
            assert root in allowed_roots, f"Disallowed from-import: {node.module}"
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                assert node.func.id not in forbidden_calls, f"Forbidden call: {node.func.id}"
            elif isinstance(node.func, ast.Attribute):
                assert node.func.attr not in forbidden_attrs, f"Forbidden attribute call: {node.func.attr}"
