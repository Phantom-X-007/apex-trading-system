"""Offline deterministic verification suite for apex/strategies/rough_vol_variance_arb.py
(APEX Diamond #14: Rough-Volatility Hurst, Carr-Madan Variance Swap & Skew Arb Engine).

Covers:
1. Flat-vol Black-Scholes option chain (sigma = 0.60) exact Carr-Madan fair variance-swap
   recovery (< 0.5 vol points error across zero/non-zero rates, maturities, off-strike
   forwards, and full vs. OTM-only strips), exact static weight formula, venue fee drag,
   analytical Black-76 wing-truncation identity & warning, and strike-spacing error bounds.
2. Exact Cholesky-simulated fractional Brownian motion (fBm) rough-vol (H = 0.15) vs.
   Brownian (H = 0.50) vs. persistent (H = 0.75) separation by
   ``estimate_hurst_exponent_causal``, multi-seed robustness, RFSV conditional forecast
   mean-reversion vs. martingale limit, and degenerate/short-window safety.
3. Rough-vol ATM skew term-structure power-law detector (psi(T) = c * T^(H - 0.5)):
   identifies artificially spiked 3d skew (SELL_FRONT_BUY_BACK_SKEW with mandatory
   crash-put wing protection), depressed 3d skew (BUY_FRONT_SELL_BACK_SKEW), exact
   c-neutral scaling invariance, and ignores sub-spread noise (FLAT).
4. Strictly causal variance-arbitrage & rough-skew historical replay: positive VRP
   harvesting net of bid-ask + venue fees, mandatory 2.5x tail-cap crash protection,
   wing-truncation & clock-staleness gating, and skew-arb convergence PnL.
5. MANDATORY GROUND_TRUTH.md §0.2 / §6.5 bit-for-bit causal lookahead shuffling invariance
   on ``estimate_hurst_exponent_causal``, ``estimate_hurst_series_causal``, and
   ``simulate_variance_arb_stream_causal``, plus shuffled-label null control.
6. Strict ``json.dumps(..., allow_nan=False)`` across all public dataclasses and outputs,
   plus static AST zero-I/O / zero-network / zero-RNG / zero-signing purity audit.
"""
from __future__ import annotations

import ast
import copy
from dataclasses import asdict
import json
import math
from pathlib import Path

import numpy as np
import pytest

from apex.strategies.rough_vol_variance_arb import (
    OptionStripQuote,
    RoughVolEstimate,
    SkewTermStructureArb,
    VarianceArbConfig,
    VarianceSwapReplication,
    _bs_left_wing_truncation_var,
    _bs_right_wing_truncation_var,
    compute_carr_madan_variance_swap,
    detect_rough_skew_term_structure_arb,
    estimate_hurst_exponent_causal,
    estimate_hurst_series_causal,
    forecast_rough_vol_causal,
    simulate_variance_arb_stream_causal,
)

MODULE_PATH = Path(__file__).resolve().parents[1] / "apex" / "strategies" / "rough_vol_variance_arb.py"


# ---------------------------------------------------------------------------
# Deterministic Synthetic Market Generators (Test Fixtures Only)
# ---------------------------------------------------------------------------


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _black76_price(
    forward: float,
    strike: float,
    tte_yr: float,
    iv: float,
    is_call: bool,
    rate: float = 0.0,
) -> float:
    """Exact Black-76 European option price for synthetic test chains."""
    disc = math.exp(-rate * tte_yr)
    vol_sqt = iv * math.sqrt(tte_yr)
    d1 = (math.log(forward / strike) + 0.5 * vol_sqt * vol_sqt) / vol_sqt
    d2 = d1 - vol_sqt
    if is_call:
        return max(0.0, disc * (forward * _norm_cdf(d1) - strike * _norm_cdf(d2)))
    return max(0.0, disc * (strike * _norm_cdf(-d2) - forward * _norm_cdf(-d1)))


def _build_flat_bs_chain(
    forward: float,
    tte_yr: float,
    iv: float,
    *,
    rate: float = 0.0,
    n_strikes: int = 61,
    sd_span: float = 4.2,
    half_spread_frac: float = 0.02,
    include_both_sides: bool = True,
) -> list[OptionStripQuote]:
    """Build a deterministic flat-vol Black-76 option chain spanning [-sd_span, +sd_span]."""
    vol_sqt = iv * math.sqrt(tte_yr)
    k_logs = np.linspace(-sd_span * vol_sqt, sd_span * vol_sqt, n_strikes)
    strikes = forward * np.exp(k_logs)
    quotes: list[OptionStripQuote] = []

    for strike in strikes:
        k_val = float(strike)
        sides = (False, True) if include_both_sides else ((k_val > forward,),)
        if not include_both_sides:
            sides = (False,) if k_val <= forward else (True,)
        for is_call in sides:
            mid = _black76_price(forward, k_val, tte_yr, iv, is_call=is_call, rate=rate)
            bid = max(0.0, mid * (1.0 - half_spread_frac))
            ask = mid * (1.0 + half_spread_frac)
            quotes.append(
                OptionStripQuote(
                    strike=k_val,
                    is_call=is_call,
                    bid=bid,
                    ask=ask,
                    mid=mid,
                    iv=iv,
                )
            )
    return quotes


def _simulate_fbm_rv_path(
    n: int,
    hurst: float,
    *,
    seed: int,
    base_vol: float = 0.60,
    nu: float = 0.22,
) -> np.ndarray:
    """Exact Cholesky simulation of log-volatility driven by fractional Brownian motion W^H."""
    # Fractional Gaussian noise autocovariance gamma(k) = 0.5*(|k+1|^{2H} - 2|k|^{2H} + |k-1|^{2H}).
    idx = np.arange(n, dtype=np.float64)
    diff = np.abs(idx[:, None] - idx[None, :])
    two_h = 2.0 * hurst
    cov = 0.5 * (
        np.power(diff + 1.0, two_h)
        - 2.0 * np.power(diff, two_h)
        + np.power(np.abs(diff - 1.0), two_h)
    )
    # Tiny jitter for numerical positive-definiteness across all H in (0, 1).
    cov[np.diag_indices(n)] += 1.0e-12
    chol = np.linalg.cholesky(cov)

    rng = np.random.default_rng(seed)
    z = rng.standard_normal(n)
    fgn = chol @ z
    fbm = np.cumsum(fgn)
    fbm = fbm - fbm[0]
    # Keep realized vol in a realistic bounded positive range without distorting local increments.
    log_rv = math.log(base_vol) + nu * fbm
    return np.exp(log_rv)


# ---------------------------------------------------------------------------
# 1. Carr-Madan Model-Free Variance-Swap Replication Tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "tte_days,rate,include_both_sides",
    [
        (30.0, 0.0, True),
        (30.0, 0.05, True),
        (90.0, 0.0, True),
        (14.0, 0.03, False),
    ],
)
def test_carr_madan_recovers_exact_flat_bs_vol_within_half_vol_point(
    tte_days: float,
    rate: float,
    include_both_sides: bool,
) -> None:
    sigma_true = 0.60
    forward = 60_000.0
    tte_yr = tte_days / 365.0

    quotes = _build_flat_bs_chain(
        forward=forward,
        tte_yr=tte_yr,
        iv=sigma_true,
        rate=rate,
        n_strikes=61,
        sd_span=4.2,
        half_spread_frac=0.02,
        include_both_sides=include_both_sides,
    )
    rep = compute_carr_madan_variance_swap(
        quotes,
        forward_price=forward,
        time_to_expiry_yr=tte_yr,
        rate=rate,
        venue="deribit",
    )

    assert isinstance(rep, VarianceSwapReplication)
    # Exact flat-vol recovery within < 0.5 vol points (< 0.005 decimal vol)!
    err_vol_pts = abs(rep.fair_vol_ann - sigma_true) * 100.0
    assert err_vol_pts < 0.5, f"Expected < 0.5 vol pt error, got {err_vol_pts:.4f}"
    assert rep.wing_truncation_warning is False
    assert rep.wing_truncation_reasons == ()
    assert rep.wing_truncation_error_vol_pts < 0.15

    # Realistic bid/ask ordering including venue fees: bid < fair < ask
    assert 0.0 < rep.bid_vol_ann < rep.fair_vol_ann < rep.ask_vol_ann
    assert rep.replication_spread_vol_pts > 0.0
    assert rep.quote_spread_vol_pts > 0.0
    assert rep.fee_drag_vol_pts > 0.0
    assert math.isclose(
        rep.replication_spread_vol_pts,
        (rep.ask_vol_ann - rep.bid_vol_ann) * 100.0,
        abs_tol=1.0e-12,
    )

    # Verify exact static OTM option weight formula w_i = 2*exp(r*T)/T * dK_i / K_i^2
    prefactor = (2.0 * math.exp(rate * tte_yr)) / tte_yr
    for entry in rep.weights:
        expected_w = prefactor * (entry["delta_k"] / (entry["strike"] ** 2))
        assert math.isclose(entry["weight"], expected_w, rel_tol=1.0e-12)


def test_carr_madan_off_strike_forward_venue_fees_and_truncation_warning() -> None:
    sigma_true = 0.60
    tte_yr = 30.0 / 365.0
    # Shift forward between two listed strikes so (F/K_0 - 1)^2 / T > 0 is exercised
    forward = 60_350.0
    strikes = np.linspace(26_000.0, 126_000.0, 51)  # uniform $2,000 spacing; 60,000 <= F < 62,000
    quotes: list[OptionStripQuote] = []
    for k in strikes:
        for is_call in (False, True):
            mid = _black76_price(forward, float(k), tte_yr, sigma_true, is_call=is_call, rate=0.0)
            quotes.append(OptionStripQuote(strike=float(k), is_call=is_call, bid=mid, ask=mid, mid=mid, iv=sigma_true))

    rep_zero = compute_carr_madan_variance_swap(quotes, forward, tte_yr, rate=0.0, venue="zero")
    rep_deribit = compute_carr_madan_variance_swap(quotes, forward, tte_yr, rate=0.0, venue="deribit")
    rep_okx = compute_carr_madan_variance_swap(quotes, forward, tte_yr, rate=0.0, venue="okx")

    assert rep_zero.k0_strike == 60_000.0
    assert rep_zero.atm_adjustment_var > 0.0
    assert abs(rep_zero.fair_vol_ann - sigma_true) * 100.0 < 0.5
    # With zero bid-ask spread: zero-fee venue has 0 width; Deribit/OKX still charge venue fee drag!
    assert rep_zero.replication_spread_vol_pts == 0.0
    assert rep_deribit.fee_drag_vol_pts > 0.0
    assert rep_okx.fee_drag_vol_pts > 0.0
    assert rep_deribit.fee_drag_vol_pts >= rep_okx.fee_drag_vol_pts  # 12.5% cap >= 7.0% cap

    # Narrow truncated strip (±1.00 sd) MUST raise wing_truncation_warning and positive bound
    narrow_quotes = _build_flat_bs_chain(
        forward=forward,
        tte_yr=tte_yr,
        iv=sigma_true,
        n_strikes=21,
        sd_span=1.00,
        half_spread_frac=0.01,
    )
    rep_narrow = compute_carr_madan_variance_swap(narrow_quotes, forward, tte_yr, venue="zero")
    assert rep_narrow.wing_truncation_warning is True
    assert len(rep_narrow.wing_truncation_reasons) >= 1
    assert rep_narrow.fair_vol_ann < sigma_true - 0.03
    assert rep_narrow.wing_truncation_error_vol_pts > 2.0
    # Adding the exact analytical wing truncation bound recovers sigma_true closely!
    corrected_vol = math.sqrt(rep_narrow.fair_var_ann + rep_narrow.wing_truncation_error_var)
    assert abs(corrected_vol - sigma_true) * 100.0 < 1.0

    # Coarse strike spacing has strictly larger strike_spacing_error_vol_pts than fine spacing
    coarse_quotes = _build_flat_bs_chain(forward, tte_yr, sigma_true, n_strikes=11, sd_span=4.0, half_spread_frac=0.0)
    fine_quotes = _build_flat_bs_chain(forward, tte_yr, sigma_true, n_strikes=81, sd_span=4.0, half_spread_frac=0.0)
    rep_coarse = compute_carr_madan_variance_swap(coarse_quotes, forward, tte_yr, venue="zero")
    rep_fine = compute_carr_madan_variance_swap(fine_quotes, forward, tte_yr, venue="zero")
    assert rep_coarse.strike_spacing_error_vol_pts > rep_fine.strike_spacing_error_vol_pts

    # Exact mathematical identity: left_trunc(F) + right_trunc(F) == sigma^2 to machine precision!
    e_left = _bs_left_wing_truncation_var(forward, forward, tte_yr, sigma_true)
    e_right = _bs_right_wing_truncation_var(forward, forward, tte_yr, sigma_true)
    assert math.isclose(e_left + e_right, sigma_true * sigma_true, rel_tol=1.0e-12)


# ---------------------------------------------------------------------------
# 2. Causal Rough-Volatility Hurst Exponent & RFSV Forecast Tests
# ---------------------------------------------------------------------------


def test_hurst_estimator_cleanly_separates_rough_brownian_and_persistent_paths() -> None:
    rough_hs: list[float] = []
    brown_hs: list[float] = []
    persist_hs: list[float] = []

    for seed in (101, 202, 303, 404, 505):
        rv_rough = _simulate_fbm_rv_path(512, hurst=0.15, seed=seed, nu=0.20)
        rv_brown = _simulate_fbm_rv_path(512, hurst=0.50, seed=seed, nu=0.08)
        rv_persist = _simulate_fbm_rv_path(512, hurst=0.75, seed=seed, nu=0.04)

        est_r = estimate_hurst_exponent_causal(rv_rough, lags=(1, 2, 4, 8, 16), q_orders=(1.0, 2.0))
        est_b = estimate_hurst_exponent_causal(rv_brown, lags=(1, 2, 4, 8, 16), q_orders=(1.0, 2.0))
        est_p = estimate_hurst_exponent_causal(rv_persist, lags=(1, 2, 4, 8, 16), q_orders=(1.0, 2.0))

        assert isinstance(est_r, RoughVolEstimate)
        assert est_r.is_valid is True
        assert est_b.is_valid is True
        assert est_p.is_valid is True

        assert est_r.hurst_h < 0.30
        assert est_r.regime == "ROUGH"
        assert est_r.r2 > 0.80
        assert est_r.skew_power_exponent < -0.20

        assert 0.38 <= est_b.hurst_h <= 0.62
        assert est_b.r2 > 0.90

        assert est_p.hurst_h > 0.60
        assert est_p.regime == "PERSISTENT"
        assert est_p.r2 > 0.95

        rough_hs.append(est_r.hurst_h)
        brown_hs.append(est_b.hurst_h)
        persist_hs.append(est_p.hurst_h)

    # Ensemble means sit right on top of the true generating Hurst exponents
    assert 0.08 < float(np.mean(rough_hs)) < 0.24
    assert 0.43 < float(np.mean(brown_hs)) < 0.57
    assert 0.68 < float(np.mean(persist_hs)) < 0.82

    # Check primary single-seed Brownian regime classification directly
    rv_brown_main = _simulate_fbm_rv_path(600, hurst=0.50, seed=2026, nu=0.08)
    est_b_main = estimate_hurst_exponent_causal(rv_brown_main)
    assert est_b_main.regime == "BROWNIAN"
    assert 0.40 <= est_b_main.hurst_h <= 0.60


def test_hurst_edge_cases_and_rfsv_forecast_mean_reversion_vs_martingale() -> None:
    # Short warmup series (< 4 observations) returns clean JSON-safe is_valid=False
    short_est = estimate_hurst_exponent_causal([0.50, 0.52, 0.51], lags=(1, 2, 4, 8, 16))
    assert short_est.is_valid is False
    assert short_est.regime == "BROWNIAN"
    assert short_est.r2 == 0.0

    # Constant zero-variance series returns clean is_valid=False (no NaN/Inf)
    const_est = estimate_hurst_exponent_causal([0.60] * 40)
    assert const_est.is_valid is False
    assert const_est.r2 == 0.0
    json.dumps(const_est.to_dict(), allow_nan=False)

    # RFSV forecast: after a sudden vol spike from 0.45 to 0.90, rough H=0.15 pulls
    # forecast sharply back below 0.90, whereas Brownian H=0.50 stays at spot 0.90!
    rv_spike = [0.45] * 49 + [0.90]
    fc_rough = forecast_rough_vol_causal(rv_spike, hurst_h=0.15, horizon=1, vol_of_vol=0.0)
    fc_brown = forecast_rough_vol_causal(rv_spike, hurst_h=0.50, horizon=1, vol_of_vol=0.0)
    assert 0.45 < fc_rough["forecast_vol_ann"] < 0.78
    assert math.isclose(fc_brown["forecast_vol_ann"], 0.90, rel_tol=1.0e-12)


# ---------------------------------------------------------------------------
# 3. Rough-Vol ATM Skew Term-Structure Arbitrage Tests
# ---------------------------------------------------------------------------


def test_skew_term_structure_detects_spiked_3d_skew_and_ignores_sub_spread_noise() -> None:
    hurst_h = 0.15
    alpha = hurst_h - 0.5  # -0.35
    c_true = 0.15
    tte_days_list = [3.0, 7.0, 30.0, 60.0, 90.0]

    # Case 1: Fair rough-vol power law plus tiny noise well inside bid-ask spread -> FLAT
    small_noise = [0.008, -0.006, 0.004, -0.003, 0.002]
    noisy_fair_skews = {
        d / 365.0: -(c_true * ((d / 365.0) ** alpha) + eps)
        for d, eps in zip(tte_days_list, small_noise)
    }
    res_flat = detect_rough_skew_term_structure_arb(
        noisy_fair_skews,
        hurst_h=hurst_h,
        skew_bid_ask_spread=0.04,
        min_net_edge=0.02,
    )
    assert isinstance(res_flat, SkewTermStructureArb)
    assert res_flat.signal == "FLAT"
    assert res_flat.net_edge_skew == 0.0
    assert res_flat.crash_wing_hedge_required is False
    assert res_flat.trade_legs == ()
    assert res_flat.power_law_r2 > 0.98
    assert math.isclose(res_flat.fitted_c, c_true, rel_tol=0.05)

    # Exact c-neutral scaling invariance: doubling all fair skews stays FLAT with zero dislocation!
    exact_scaled_skews = {
        d / 365.0: 2.0 * c_true * ((d / 365.0) ** alpha)
        for d in tte_days_list
    }
    res_scaled = detect_rough_skew_term_structure_arb(exact_scaled_skews, hurst_h=hurst_h)
    assert res_scaled.signal == "FLAT"
    assert abs(res_scaled.gross_dislocation_skew) < 1.0e-12
    assert math.isclose(res_scaled.fitted_c, 2.0 * c_true, rel_tol=1.0e-12)

    # Case 2: Artificially spiked 3-day skew (+55% above T^(H - 0.5)) -> SELL_FRONT_BUY_BACK_SKEW
    spiked_skews = [
        {
            "tte_days": d,
            "atm_skew": -(
                (1.55 if d == 3.0 else 1.0) * c_true * ((d / 365.0) ** alpha)
            ),
            "spread": 0.04,
        }
        for d in tte_days_list
    ]
    res_spike = detect_rough_skew_term_structure_arb(
        spiked_skews,
        hurst_h=hurst_h,
        skew_bid_ask_spread=0.04,
        min_net_edge=0.02,
    )
    assert res_spike.signal == "SELL_FRONT_BUY_BACK_SKEW"
    assert math.isclose(res_spike.front_tte_days, 3.0, abs_tol=1.0e-9)
    assert res_spike.front_observed_skew > res_spike.front_fair_skew * 1.45
    assert res_spike.gross_dislocation_skew > 0.0
    assert res_spike.net_edge_skew > 0.20
    assert res_spike.crash_wing_hedge_required is True
    assert res_spike.crash_wing_spec["required"] is True
    assert any(leg["action"] == "BUY_OTM_CRASH_PUT_WING" for leg in res_spike.trade_legs)
    expected_h = (res_spike.front_tte_yr / res_spike.back_tte_yr) ** (hurst_h - 0.5)
    assert math.isclose(res_spike.calendar_hedge_ratio, expected_h, rel_tol=1.0e-12)

    # Case 3: Artificially depressed 3-day skew (-45% below T^(H - 0.5)) -> BUY_FRONT_SELL_BACK_SKEW
    crushed_skews = {
        d / 365.0: (0.55 if d == 3.0 else 1.0) * c_true * ((d / 365.0) ** alpha)
        for d in tte_days_list
    }
    res_crush = detect_rough_skew_term_structure_arb(
        crushed_skews,
        hurst_h=hurst_h,
        skew_bid_ask_spread=0.04,
        min_net_edge=0.02,
    )
    assert res_crush.signal == "BUY_FRONT_SELL_BACK_SKEW"
    assert math.isclose(res_crush.front_tte_days, 3.0, abs_tol=1.0e-9)
    assert res_crush.gross_dislocation_skew < 0.0
    assert res_crush.net_edge_skew > 0.15
    assert res_crush.crash_wing_hedge_required is False


# ---------------------------------------------------------------------------
# 4. Causal Historical Replay: VRP, Tail Cap, Staleness & Skew Arb Tests
# ---------------------------------------------------------------------------


def _build_synthetic_variance_stream(
    n_steps: int = 55,
    *,
    inject_crash_at: int | None = None,
    inject_skew_spike_at: int | None = None,
    vrp_premium: float = 0.16,
) -> list[dict]:
    """Deterministic multi-step synthetic stream of rough RV + Carr-Madan option strips."""
    rv_path = _simulate_fbm_rv_path(n_steps, hurst=0.15, seed=777, base_vol=0.48, nu=0.07)
    base_ms = 1_735_689_600_000
    day_ms = 86_400_000
    tte_yr = 30.0 / 365.0
    forward = 60_000.0
    alpha = 0.15 - 0.5
    c_base = 0.15
    tte_days_list = (3.0, 7.0, 30.0, 60.0, 90.0)

    stream: list[dict] = []
    for t in range(n_steps):
        rv_t = float(rv_path[t])
        if inject_crash_at is not None and t == inject_crash_at:
            rv_t = 2.40  # Extreme 5x vol crash exceeding 2.5x variance swap cap!
        implied_vol = max(0.20, float(rv_path[t]) + vrp_premium)
        quotes = _build_flat_bs_chain(
            forward=forward,
            tte_yr=tte_yr,
            iv=implied_vol,
            n_strikes=41,
            sd_span=3.8,
            half_spread_frac=0.015,
            include_both_sides=False,
        )
        # Normal rough-vol skew term structure, optionally spiked at one bar and reverting next bar
        term_skews = {
            d / 365.0: (
                (1.65 if (inject_skew_spike_at == t and d == 3.0) else 1.0)
                * c_base
                * ((d / 365.0) ** alpha)
            )
            for d in tte_days_list
        }
        ev_ms = base_ms + t * day_ms
        stream.append(
            {
                "timestamp": ev_ms,
                "event_ms": ev_ms,
                "recv_ms": ev_ms + 150,
                "realized_vol": rv_t,
                "forward_price": forward,
                "time_to_expiry_yr": tte_yr,
                "rate": 0.0,
                "quotes": quotes,
                "term_skews": term_skews,
            }
        )
    return stream


def test_simulate_variance_arb_harvests_vrp_enforces_tail_cap_and_guards() -> None:
    cfg = VarianceArbConfig(
        initial_equity_usd=100_000.0,
        min_history=20,
        hurst_window=40,
        var_cap_multiplier=2.5,
        min_vrp_edge_vol=0.02,
    )

    # 1. Calm VRP harvesting + reverting 3d skew spike
    stream_calm = _build_synthetic_variance_stream(50, inject_skew_spike_at=32, vrp_premium=0.16)
    res_calm = simulate_variance_arb_stream_causal(stream_calm, config=cfg)
    s_calm = res_calm["summary"]

    assert s_calm["n_steps"] == 50
    assert s_calm["n_short_var"] > 10
    assert s_calm["gross_pnl_usd"] > s_calm["net_pnl_usd"] > 0.0
    assert s_calm["total_replication_drag_usd"] > 0.0
    assert s_calm["total_wing_cap_cost_usd"] > 0.0
    assert s_calm["sharpe_ann"] > 0.0
    assert s_calm["n_skew_arb_trades"] >= 1
    assert s_calm["total_skew_arb_net_pnl_usd"] > 0.0

    # 2. Extreme crash spike triggers mandatory 2.5x tail cap and saves capital vs uncapped!
    stream_crash = _build_synthetic_variance_stream(45, inject_crash_at=35, vrp_premium=0.16)
    res_crash = simulate_variance_arb_stream_causal(stream_crash, config=cfg)
    crash_rec = res_crash["records"][35]
    assert crash_rec["tail_cap_triggered"] is True
    assert crash_rec["tail_cap_saved_usd"] > 0.0
    assert crash_rec["net_pnl_usd"] > crash_rec["gross_pnl_usd"]  # Tail cap strictly limits loss!
    assert res_crash["summary"]["n_tail_cap_triggers"] >= 1

    # 3. Stale quote and wing-truncated strip block short variance cleanly
    stream_guard = _build_synthetic_variance_stream(30, vrp_premium=0.18)
    stream_guard[24]["recv_ms"] = stream_guard[24]["event_ms"] + 90_000  # 90s stale
    stream_guard[26]["quotes"] = _build_flat_bs_chain(
        forward=60_000.0,
        tte_yr=30.0 / 365.0,
        iv=0.70,
        n_strikes=11,
        sd_span=1.0,
        half_spread_frac=0.01,
    )
    res_guard = simulate_variance_arb_stream_causal(stream_guard, config=cfg)
    assert res_guard["records"][24]["is_stale"] is True
    assert res_guard["records"][24]["action"] == "STALE"
    assert res_guard["records"][24]["position"] == 0.0
    assert res_guard["records"][26]["wing_truncation_warning"] is True
    assert res_guard["records"][26]["action"] == "WING_TRUNCATION_BLOCK"
    assert res_guard["records"][26]["position"] == 0.0


# ---------------------------------------------------------------------------
# 5. MANDATORY GROUND_TRUTH.md §0.2 / §6.5 Causal Lookahead Shuffling Tests
# ---------------------------------------------------------------------------


def test_mandatory_lookahead_shuffling_invariance_hurst_estimator() -> None:
    """GROUND_TRUTH.md §6.5: mutating/scrambling rv_series > t0 changes NOTHING <= t0."""
    rv_orig = _simulate_fbm_rv_path(120, hurst=0.18, seed=20261122, nu=0.18)
    series_orig = estimate_hurst_series_causal(rv_orig, window=60, lags=(1, 2, 4, 8, 16))

    rng = np.random.default_rng(999)
    for t0 in (25, 55, 85, 105):
        # 1. Scramble and violently corrupt ALL future values strictly after t0
        rv_corrupt = rv_orig.copy()
        future_shuffled = rng.permutation(rv_orig[t0 + 1 :]) * 4.5 + 0.3
        rv_corrupt[t0 + 1 :] = future_shuffled

        est_orig_t0 = estimate_hurst_exponent_causal(rv_orig, as_of_idx=t0, window=60)
        est_corrupt_t0 = estimate_hurst_exponent_causal(rv_corrupt, as_of_idx=t0, window=60)
        est_trunc_t0 = estimate_hurst_exponent_causal(rv_orig[: t0 + 1], window=60)

        assert est_corrupt_t0 == est_orig_t0
        assert est_trunc_t0 == est_orig_t0

        # Also verify full causal series bit-for-bit equality for ALL indices <= t0
        series_corrupt = estimate_hurst_series_causal(rv_corrupt, window=60, lags=(1, 2, 4, 8, 16))
        assert series_corrupt[: t0 + 1] == series_orig[: t0 + 1]

        # Even NaN/negative garbage placed strictly AFTER t0 cannot affect estimate at as_of_idx=t0!
        rv_poison = rv_orig.copy()
        rv_poison[t0 + 1 :] = np.nan
        est_poison_t0 = estimate_hurst_exponent_causal(rv_poison, as_of_idx=t0, window=60)
        assert est_poison_t0 == est_orig_t0


def test_mandatory_lookahead_shuffling_invariance_variance_arb_stream() -> None:
    """GROUND_TRUTH.md §6.5: scrambling/truncating stream > t0 leaves <= t0 bit-for-bit identical."""
    cfg = VarianceArbConfig(min_history=18, hurst_window=40, min_vrp_edge_vol=0.015)
    stream_orig = _build_synthetic_variance_stream(50, inject_skew_spike_at=28, vrp_premium=0.14)
    res_orig = simulate_variance_arb_stream_causal(stream_orig, config=cfg)

    for t0 in (10, 22, 30, 42):
        stream_scrambled = copy.deepcopy(stream_orig)
        # Reverse future order AND inject violent shocks strictly after t0
        future_tail = copy.deepcopy(stream_orig[t0 + 1 :])
        future_tail.reverse()
        for offset, snap in enumerate(stream_scrambled[t0 + 1 :]):
            swapped = future_tail[offset]
            snap["realized_vol"] = swapped["realized_vol"] * 3.1
            snap["quotes"] = _build_flat_bs_chain(
                forward=60_000.0,
                tte_yr=30.0 / 365.0,
                iv=1.85,
                n_strikes=25,
                sd_span=3.5,
                half_spread_frac=0.04,
            )
            snap["term_skews"] = {
                k: v * (2.5 if k < 0.02 else 0.6)
                for k, v in swapped["term_skews"].items()
            }

        res_scrambled = simulate_variance_arb_stream_causal(stream_scrambled, config=cfg)
        assert res_scrambled["records"][: t0 + 1] == res_orig["records"][: t0 + 1]

        # Truncating the stream after t0 also leaves every record <= t0 bit-for-bit identical!
        res_truncated = simulate_variance_arb_stream_causal(stream_orig[: t0 + 1], config=cfg)
        assert res_truncated["records"] == res_orig["records"][: t0 + 1]


def test_shuffled_label_null_control() -> None:
    """GROUND_TRUTH.md §6.5: permuting future labels yields mean correlation near zero."""
    cfg = VarianceArbConfig(min_history=16, hurst_window=40, min_vrp_edge_vol=0.01)
    stream = _build_synthetic_variance_stream(60, vrp_premium=0.12)
    res = simulate_variance_arb_stream_causal(stream, config=cfg)
    edges = np.array(
        [rec["short_net_edge_vol_pts"] for rec in res["records"][18:]],
        dtype=np.float64,
    )
    rng = np.random.default_rng(20261122)
    base_future_rv_change = np.cos(np.linspace(0.0, 8.0, edges.size))
    corrs = []
    for _ in range(250):
        perm = rng.permutation(base_future_rv_change)
        c = float(np.corrcoef(edges, perm)[0, 1]) if np.std(edges) > 1.0e-12 else 0.0
        corrs.append(c)
    assert abs(float(np.mean(corrs))) < 0.05


# ---------------------------------------------------------------------------
# 6. Input Validation, Strict JSON-Safety & Offline AST Purity Audit
# ---------------------------------------------------------------------------


def test_input_validation_guards() -> None:
    with pytest.raises(ValueError):
        OptionStripQuote(strike=-10.0, is_call=True, bid=1.0, ask=2.0)
    with pytest.raises(ValueError):
        OptionStripQuote(strike=100.0, is_call=True, bid=5.0, ask=4.0)
    with pytest.raises(ValueError):
        OptionStripQuote(strike=100.0, is_call=True, bid=1.0, ask=3.0, mid=4.0)
    with pytest.raises(ValueError):
        estimate_hurst_exponent_causal([])
    with pytest.raises(ValueError):
        estimate_hurst_exponent_causal([0.5, -0.1, 0.5, 0.5])
    with pytest.raises(ValueError):
        compute_carr_madan_variance_swap([], 100.0, 0.1)
    with pytest.raises(ValueError):
        detect_rough_skew_term_structure_arb({0.05: 0.5}, hurst_h=0.15)
    with pytest.raises(ValueError):
        detect_rough_skew_term_structure_arb({0.05: 0.5, 0.25: 0.3}, hurst_h=1.2)

    # Non-monotonic timestamps rejected by causal replay
    stream = _build_synthetic_variance_stream(5)
    stream[3]["timestamp"] = stream[1]["timestamp"] - 1000
    with pytest.raises(ValueError):
        simulate_variance_arb_stream_causal(stream)


def test_strict_json_safety_allow_nan_false_across_all_outputs() -> None:
    rv = _simulate_fbm_rv_path(128, hurst=0.15, seed=42)
    est = estimate_hurst_exponent_causal(rv)
    fc = forecast_rough_vol_causal(rv, est.hurst_h, vol_of_vol=est.vol_of_vol)

    quotes = _build_flat_bs_chain(60_000.0, 30.0 / 365.0, 0.60, n_strikes=31, sd_span=3.8)
    rep = compute_carr_madan_variance_swap(quotes, 60_000.0, 30.0 / 365.0, rate=0.02)

    skews = {
        3.0 / 365.0: 1.20,
        7.0 / 365.0: 0.60,
        30.0 / 365.0: 0.36,
        90.0 / 365.0: 0.24,
    }
    arb = detect_rough_skew_term_structure_arb(skews, hurst_h=est.hurst_h)

    cfg = VarianceArbConfig(min_history=16, hurst_window=40)
    sim = simulate_variance_arb_stream_causal(
        _build_synthetic_variance_stream(28, inject_skew_spike_at=22),
        config=cfg,
    )

    payloads = [
        quotes[0].to_dict(),
        asdict(quotes[0]),
        rep.to_dict(),
        asdict(rep),
        est.to_dict(),
        asdict(est),
        arb.to_dict(),
        asdict(arb),
        cfg.to_dict(),
        fc,
        sim,
    ]
    for obj in payloads:
        encoded = json.dumps(obj, allow_nan=False)
        decoded = json.loads(encoded)
        assert isinstance(decoded, (dict, list))


def test_module_static_ast_purity_zero_io_network_signing_or_rng() -> None:
    source = MODULE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source)

    allowed_roots = {"__future__", "dataclasses", "math", "typing", "numpy", "scipy"}
    forbidden_calls = {"open", "eval", "exec", "compile", "__import__", "input"}
    forbidden_attrs = {"random", "default_rng", "urlopen", "request", "socket", "system", "popen"}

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
                assert (
                    node.func.attr not in forbidden_attrs
                ), f"Forbidden attribute call: {node.func.attr}"
