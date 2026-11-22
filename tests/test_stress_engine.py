"""Deterministic offline test suite for apex.risk.stress_engine.

Covers:
- VaR <= CVaR and alpha-monotonicity across Historical, Parametric Normal, Cornish-Fisher, FHS-EWMA
- Cornish-Fisher fat-tail & negative-skew sensitivity and extreme-moment domain clamping
- Deterministic seeded FHS-EWMA reproducibility and volatility-regime adaptation
- Edge cases: short series (T=1,2,3), zero variance, NaN/Inf rejection
- All 7 historical crypto crisis replay scenarios (FTX venue haircut, USDC depeg, HL ADL haircut,
  over-levered liquidation breach vs conservative survival)
- Cross-venue margin & liquidation ladder (analytical vs grid thresholds, short-book upside breach, ADL bands)
- Ledoit-Wolf PSD eigenvalues (including rank-deficient T < p)
- HRP weight sum, cluster diversification vs IVP, and iterative cap enforcement
- Fractional-Kelly hard cap enforcement (gross, net, per-asset, venue concentration), unconstrained
  exactness, convex optimality vs SLSQP, and monotone turnover drag reduction
- Strict causal integrity (future return perturbation changes nothing at <= t in EWMA & rolling VaR)
- Zero-NaN strict JSON serialization (`json.dumps(..., allow_nan=False)`) across all public outputs
"""
from __future__ import annotations

import json
import math

import numpy as np
import pytest
from scipy.optimize import minimize

from apex.risk.stress_engine import (
    CRISIS_SCENARIOS,
    allocate_fractional_kelly,
    allocate_hrp,
    compute_var_cvar,
    ewma_volatility,
    ledoit_wolf_cov,
    portfolio_risk_dashboard,
    rolling_var_cvar,
    run_crisis_replay,
    venue_margin_liquidation_ladder,
)


def _assert_json_safe(payload) -> str:
    """Assert strict JSON serialization with allow_nan=False (no NaN, Inf, or numpy scalars)."""
    encoded = json.dumps(payload, allow_nan=False)
    decoded = json.loads(encoded)
    assert decoded is not None
    return encoded


# ---------------------------------------------------------------------------
# 1. VaR / CVaR Monotonicity, Cornish-Fisher Sensitivity, FHS Reproducibility, Edge Cases
# ---------------------------------------------------------------------------


def test_var_cvar_monotonicity_all_methods():
    rng = np.random.default_rng(123)
    # Realistic crypto returns: normal core + occasional crash days
    r = rng.normal(0.0005, 0.025, size=400)
    r[50] = -0.18
    r[180] = -0.14
    r[310] = -0.22

    res = compute_var_cvar(r, alphas=(0.95, 0.99), seed=42, n_mc=5000)
    _assert_json_safe(res)

    for method_name in ("historical", "parametric_normal", "cornish_fisher", "fhs_ewma"):
        m = res["methods"][method_name]
        v95, c95 = m["0.95"]["var"], m["0.95"]["cvar"]
        v99, c99 = m["0.99"]["var"], m["0.99"]["cvar"]
        assert v95 <= c95 + 1e-12, f"{method_name}: VaR95 {v95} > CVaR95 {c95}"
        assert v99 <= c99 + 1e-12, f"{method_name}: VaR99 {v99} > CVaR99 {c99}"
        assert v95 <= v99 + 1e-12, f"{method_name}: VaR95 {v95} > VaR99 {v99}"
        assert c95 <= c99 + 1e-12, f"{method_name}: CVaR95 {c95} > CVaR99 {c99}"
        assert v99 > 0.0 and c99 > 0.0


def test_cornish_fisher_fat_tail_and_negative_skew_sensitivity():
    rng = np.random.default_rng(7)
    # Heavy-tailed Student-t (df=4) with injected left-tail crashes (negative skew, high kurtosis)
    base = rng.standard_t(df=4.0, size=1000) * 0.015
    crash_idx = np.arange(0, 1000, 40)
    fat_neg_skew = base.copy()
    fat_neg_skew[crash_idx] -= 0.12

    res = compute_var_cvar(fat_neg_skew, alphas=(0.95, 0.99), seed=42, n_mc=3000)
    _assert_json_safe(res)
    assert res["skew"] < -0.5
    assert res["excess_kurtosis"] > 3.0

    norm_var99 = res["methods"]["parametric_normal"]["0.99"]["var"]
    norm_cvar99 = res["methods"]["parametric_normal"]["0.99"]["cvar"]
    cf_var99 = res["methods"]["cornish_fisher"]["0.99"]["var"]
    cf_cvar99 = res["methods"]["cornish_fisher"]["0.99"]["cvar"]

    assert cf_var99 > norm_var99, "Cornish-Fisher 99% VaR must exceed Normal on fat-tailed crash series"
    assert cf_cvar99 > norm_cvar99, "Cornish-Fisher 99% CVaR must exceed Normal on fat-tailed crash series"
    assert cf_var99 <= cf_cvar99


def test_cornish_fisher_extreme_crash_mixture_monotone_clamp():
    # Pathological 2% extreme crash where 4*S^2 > 3*K triggers Maillard domain safeguard
    r = np.zeros(200, dtype=float)
    r[:] = 0.001
    r[::2] = 0.002
    r[0] = -0.35
    r[100] = -0.32
    res = compute_var_cvar(r, alphas=(0.95, 0.99), seed=42, n_mc=2000)
    _assert_json_safe(res)
    cf = res["methods"]["cornish_fisher"]
    assert cf["0.95"]["var"] <= cf["0.95"]["cvar"] + 1e-12
    assert cf["0.99"]["var"] <= cf["0.99"]["cvar"] + 1e-12
    assert cf["0.95"]["var"] <= cf["0.99"]["var"] + 1e-12
    assert cf["0.95"]["cvar"] <= cf["0.99"]["cvar"] + 1e-12


def test_fhs_ewma_deterministic_seed_and_regime_sensitivity():
    rng = np.random.default_rng(99)
    calm = rng.normal(0.0, 0.01, size=200)
    storm = np.concatenate([calm[:170], rng.normal(0.0, 0.06, size=30)])

    res1 = compute_var_cvar(storm, alphas=(0.95, 0.99), seed=2026, n_mc=4000)
    res2 = compute_var_cvar(storm, alphas=(0.95, 0.99), seed=2026, n_mc=4000)
    assert res1 == res2, "Identical seed must yield bit-for-bit identical FHS VaR/CVaR"

    res_calm = compute_var_cvar(calm, alphas=(0.95, 0.99), seed=2026, n_mc=4000)
    assert res1["ewma_forecast_vol"] > 2.0 * res_calm["ewma_forecast_vol"]
    assert res1["methods"]["fhs_ewma"]["0.99"]["var"] > 2.0 * res_calm["methods"]["fhs_ewma"]["0.99"]["var"]


def test_var_cvar_edge_cases_short_zero_var_and_nan_rejection():
    # Zero variance constant returns
    const_res = compute_var_cvar([0.005] * 50, alphas=(0.95, 0.99))
    _assert_json_safe(const_res)
    assert "zero_variance" in const_res["warnings"]
    for m in const_res["methods"].values():
        assert m["0.95"]["var"] == pytest.approx(-0.005)
        assert m["0.95"]["cvar"] == pytest.approx(-0.005)
        assert m["0.99"]["var"] == pytest.approx(-0.005)
        assert m["0.99"]["cvar"] == pytest.approx(-0.005)

    # Short series T=1, T=2, T=3
    for series in ([-0.02], [-0.04, 0.01], [-0.05, 0.01, 0.02]):
        short_res = compute_var_cvar(series, alphas=(0.95, 0.99), seed=42, n_mc=500)
        _assert_json_safe(short_res)
        assert "short_series" in short_res["warnings"]
        for m in short_res["methods"].values():
            assert m["0.95"]["var"] <= m["0.95"]["cvar"] + 1e-12
            assert m["0.99"]["var"] <= m["0.99"]["cvar"] + 1e-12
            assert m["0.95"]["var"] <= m["0.99"]["var"] + 1e-12

    # NaN / Inf / empty rejection
    with pytest.raises(ValueError):
        compute_var_cvar([0.01, float("nan"), -0.02])
    with pytest.raises(ValueError):
        compute_var_cvar([0.01, float("inf"), -0.02])
    with pytest.raises(ValueError):
        compute_var_cvar([])
    with pytest.raises(ValueError):
        compute_var_cvar([0.01, -0.01], alphas=(1.05,))


# ---------------------------------------------------------------------------
# 2. All 7 Historical Crypto Crisis Scenarios & Liquidation Breach Detection
# ---------------------------------------------------------------------------


def test_crisis_scenarios_catalog_and_ftx_usdc_adl_mechanics():
    expected_ids = {
        "black_thursday_2020",
        "may_2021_liquidation_crash",
        "luna_ust_contagion_2022",
        "ftx_venue_insolvency_2022",
        "usdc_depeg_2023",
        "yen_carry_shock_2024",
        "hl_adl_cascade_2025",
    }
    assert set(CRISIS_SCENARIOS.keys()) == expected_ids
    _assert_json_safe(CRISIS_SCENARIOS)

    # Conservative balanced long/short book with explicit FTX allocation
    positions = [
        {"coin": "BTC", "notional_usd": 30_000.0, "venue": "hyperliquid"},
        {"coin": "ETH", "notional_usd": -25_000.0, "venue": "hyperliquid"},
        {"coin": "SOL", "notional_usd": 10_000.0, "venue": "ftx"},
    ]
    equity = 100_000.0
    venues = {"hyperliquid": 0.60, "ftx": 0.40}

    rep = run_crisis_replay(positions, equity_usd=equity, venue_allocations=venues)
    _assert_json_safe(rep)
    assert rep["summary"]["n_scenarios"] == 7
    assert rep["summary"]["all_survived"] is True

    # FTX scenario must charge exact 80% counterparty haircut on 40% FTX equity = $32,000
    ftx = rep["scenarios"]["ftx_venue_insolvency_2022"]
    assert ftx["haircut_target_venues"] == ["ftx"]
    assert ftx["counterparty_insolvency_loss_usd"] == pytest.approx(0.80 * 0.40 * equity)
    assert ftx["venue_haircut_loss_usd"] == pytest.approx(32_000.0)

    # USDC depeg scenario must charge 13% collateral depeg haircut on equity = $13,000
    usdc = rep["scenarios"]["usdc_depeg_2023"]
    assert usdc["collateral_depeg_loss_usd"] == pytest.approx(0.13 * equity)
    assert usdc["venue_haircut_loss_usd"] == pytest.approx(13_000.0)

    # HL ADL cascade must charge 25% ADL haircut on the winning short ETH leg
    hl_adl = rep["scenarios"]["hl_adl_cascade_2025"]
    eth_gain = (-25_000.0) * CRISIS_SCENARIOS["hl_adl_cascade_2025"]["eth_shock"]  # +7,000
    assert eth_gain > 0.0
    assert hl_adl["adl_haircut_loss_usd"] == pytest.approx(0.25 * eth_gain)

    # Modern venues without explicit "ftx" key still get single-venue insolvency stress on largest venue
    rep_modern = run_crisis_replay(
        {"BTC": 20_000.0}, equity_usd=100_000.0, venue_allocations={"hyperliquid": 0.70, "binance": 0.30}
    )
    ftx_modern = rep_modern["scenarios"]["ftx_venue_insolvency_2022"]
    assert ftx_modern["haircut_target_venues"] == ["hyperliquid"]
    assert ftx_modern["counterparty_insolvency_loss_usd"] == pytest.approx(0.80 * 0.70 * 100_000.0)


def test_crisis_replay_overlevered_liquidation_breach_detection():
    # 5x gross long BTC + altcoins -> must breach maintenance margin on severe crashes
    overlevered = {"BTC": 250_000.0, "ETH": 150_000.0, "SOL": 100_000.0}
    rep = run_crisis_replay(overlevered, equity_usd=100_000.0, venue_allocations={"hyperliquid": 1.0})
    _assert_json_safe(rep)

    assert rep["summary"]["all_survived"] is False
    assert "black_thursday_2020" in rep["summary"]["breached_scenarios"]
    assert "may_2021_liquidation_crash" in rep["summary"]["breached_scenarios"]
    bt = rep["scenarios"]["black_thursday_2020"]
    assert bt["survived"] is False
    assert bt["forced_liquidation_fraction"] == pytest.approx(1.0)
    assert bt["forced_liquidation_slippage_usd"] > 0.0
    assert bt["liquidation_distance_pct"] == 0.0
    assert bt["equity_after_usd"] <= bt["maintenance_margin_after_usd"]


# ---------------------------------------------------------------------------
# 3. Cross-Venue Margin, Liquidation & ADL Stress Ladder
# ---------------------------------------------------------------------------


def test_venue_margin_liquidation_ladder_thresholds_and_adl():
    # Hyperliquid: 5x long BTC ($50k notional, $10k collateral, 5% MMR) -> exact liq at -(10000-2500)/(50000*0.95) = -15.789%
    # Binance: 5x short BTC (-$50k notional, $10k collateral, 5% MMR) -> exact upside liq at +(10000-2500)/(50000*1.05) = +14.286%
    positions_by_venue = {
        "hyperliquid": {"BTC": 50_000.0},
        "binance": {"BTC": -50_000.0},
    }
    collateral_by_venue = {"hyperliquid": 10_000.0, "binance": 10_000.0}

    ladder = venue_margin_liquidation_ladder(positions_by_venue, collateral_by_venue)
    _assert_json_safe(ladder)

    hl = ladder["venues"]["hyperliquid"]
    bn = ladder["venues"]["binance"]

    expected_hl_exact = -(10_000.0 - 2_500.0) / (50_000.0 * 0.95)
    expected_bn_exact = +(10_000.0 - 2_500.0) / (50_000.0 * 1.05)
    assert hl["exact_downside_liquidation_shock"] == pytest.approx(expected_hl_exact, rel=1e-6)
    assert hl["first_downside_liquidation_shock"] == pytest.approx(-0.25)
    assert hl["first_upside_liquidation_shock"] is None

    assert bn["exact_upside_liquidation_shock"] == pytest.approx(expected_bn_exact, rel=1e-6)
    assert bn["first_upside_liquidation_shock"] == pytest.approx(0.25)
    assert bn["first_downside_liquidation_shock"] is None

    # On a +50% rally, the 5x long on HL has huge unrealized gain -> elevated ADL score (WATCH/HIGH)
    assert hl["max_adl_score"] >= 1.5
    assert hl["max_adl_band"] in ("WATCH", "HIGH")
    assert ladder["portfolio"]["first_any_venue_liquidation_shock"] in (-0.25, 0.25)


# ---------------------------------------------------------------------------
# 4. Ledoit-Wolf Shrinkage Covariance (PSD & Conditioning)
# ---------------------------------------------------------------------------


def test_ledoit_wolf_cov_psd_including_rank_deficient():
    rng = np.random.default_rng(11)
    # Rank-deficient case: T=15 observations < p=25 assets, plus exact collinear column
    r_small = rng.normal(0.0, 0.02, size=(15, 25))
    r_small[:, -1] = r_small[:, 0]  # exact linear dependence

    cov, shrinkage = ledoit_wolf_cov(r_small, return_shrinkage=True)
    assert cov.shape == (25, 25)
    assert np.allclose(cov, cov.T, atol=1e-14)
    eigvals = np.linalg.eigvalsh(cov)
    assert float(np.min(eigvals)) >= 0.0, f"Ledoit-Wolf must be PSD, min eig={np.min(eigvals)}"
    assert 0.0 < shrinkage <= 1.0

    # Standard well-posed matrix
    r_std = rng.normal(0.0, 0.02, size=(300, 6))
    cov_std = ledoit_wolf_cov(r_std)
    assert cov_std.shape == (6, 6)
    assert float(np.min(np.linalg.eigvalsh(cov_std))) > 0.0

    with pytest.raises(ValueError):
        bad = r_std.copy()
        bad[3, 2] = np.nan
        ledoit_wolf_cov(bad)


# ---------------------------------------------------------------------------
# 5. Hierarchical Risk Parity (Weight Sum, Diversification vs IVP, Cap Enforcement)
# ---------------------------------------------------------------------------


def test_hrp_weight_sum_diversification_vs_ivp_and_caps():
    rng = np.random.default_rng(2025)
    t_obs = 1500
    # 3 tightly correlated assets (Cluster A, rho ~ 0.92) + 2 uncorrelated assets (Cluster B)
    # All assets share the same marginal volatility (~0.02) so IVP assigns ~20% each (60% to Cluster A).
    f_a = rng.normal(0.0, 1.0, size=t_obs)
    a1 = 0.02 * (math.sqrt(0.92) * f_a + math.sqrt(0.08) * rng.normal(size=t_obs))
    a2 = 0.02 * (math.sqrt(0.92) * f_a + math.sqrt(0.08) * rng.normal(size=t_obs))
    a3 = 0.02 * (math.sqrt(0.92) * f_a + math.sqrt(0.08) * rng.normal(size=t_obs))
    b1 = 0.02 * rng.normal(size=t_obs)
    b2 = 0.02 * rng.normal(size=t_obs)

    r_mat = np.column_stack([a1, a2, a3, b1, b2])
    names = ["A1", "A2", "A3", "B1", "B2"]

    hrp = allocate_hrp(r_mat, names, max_weight=0.35, gross_cap=2.0)
    _assert_json_safe(hrp)

    w = hrp["weights"]
    assert sum(w.values()) == pytest.approx(1.0, abs=1e-9)
    assert all(0.0 <= val <= 0.35 + 1e-12 for val in w.values())
    assert hrp["gross_weight"] <= 2.0 + 1e-12

    # HRP must allocate strictly less weight to crowded Cluster A than IVP and achieve lower portfolio vol
    cluster_a_hrp = w["A1"] + w["A2"] + w["A3"]
    cluster_a_ivp = hrp["ivp_weights"]["A1"] + hrp["ivp_weights"]["A2"] + hrp["ivp_weights"]["A3"]
    assert cluster_a_hrp < cluster_a_ivp - 0.05
    assert hrp["portfolio_vol"] < hrp["ivp_vol"]

    # Tight cap enforcement (max_weight=0.22, gross_cap=0.80)
    hrp_tight = allocate_hrp(r_mat, names, max_weight=0.22, gross_cap=0.80)
    _assert_json_safe(hrp_tight)
    assert hrp_tight["gross_weight"] == pytest.approx(0.80, abs=1e-9)
    assert max(hrp_tight["weights"].values()) <= 0.22 + 1e-12


# ---------------------------------------------------------------------------
# 6. Capped Fractional-Kelly Allocator (Caps, Optimality, Turnover Drag)
# ---------------------------------------------------------------------------


def test_fractional_kelly_unconstrained_exact_and_hard_caps():
    rng = np.random.default_rng(77)
    p = 12
    a = rng.normal(0.0, 0.015, size=(400, p))
    cov = ledoit_wolf_cov(a)
    mu = np.linspace(0.004, -0.002, p)
    names = [f"COIN_{i}" for i in range(p)]

    # 1. Unconstrained exactness check: matches f_K * cov^{-1} * mu
    uncon = allocate_fractional_kelly(
        mu,
        cov,
        kelly_fraction=0.25,
        prev_weights=None,
        gross_cap=500.0,
        net_cap=500.0,
        max_abs_weight=500.0,
        asset_names=names,
    )
    _assert_json_safe(uncon)
    expected = 0.25 * np.linalg.solve(cov, mu)
    np.testing.assert_allclose(uncon["weights_list"], expected, rtol=1e-4, atol=1e-5)

    # 2. Hard cap enforcement (APEX mainnet pilot caps: max_abs_weight=0.05, net_cap=0.10, gross_cap=0.35)
    venue_map = {names[i]: ("hyperliquid" if i < 6 else "binance") for i in range(p)}
    capped = allocate_fractional_kelly(
        mu * 10.0,  # deliberately strong signal to saturate every cap
        cov,
        kelly_fraction=0.25,
        prev_weights=None,
        gross_cap=0.35,
        net_cap=0.10,
        max_abs_weight=0.05,
        asset_names=names,
        venue_map=venue_map,
        max_venue_gross={"hyperliquid": 0.20, "binance": 0.20},
    )
    _assert_json_safe(capped)
    w = np.array(capped["weights_list"])
    assert capped["caps_respected"] is True
    assert float(np.max(np.abs(w))) <= 0.05 + 1e-9
    assert float(np.sum(np.abs(w))) <= 0.35 + 1e-9
    assert abs(float(np.sum(w))) <= 0.10 + 1e-9
    assert capped["venue_gross_exposure"]["hyperliquid"] <= 0.20 + 1e-9
    assert capped["venue_gross_exposure"]["binance"] <= 0.20 + 1e-9

    # 3. Cross-check constrained objective against independent scipy SLSQP solver (without venue cap)
    res_admm = allocate_fractional_kelly(
        mu,
        cov,
        kelly_fraction=0.25,
        prev_weights=None,
        gross_cap=0.30,
        net_cap=0.08,
        max_abs_weight=0.05,
        asset_names=names,
    )
    # Solve identical convex problem with SLSQP on split variables w = wp - wm
    def neg_obj(x):
        wv = x[:p] - x[p:]
        return float(0.5 / 0.25 * (wv @ cov @ wv) - mu @ wv)

    slsqp = minimize(
        neg_obj,
        np.zeros(2 * p),
        method="SLSQP",
        bounds=[(0.0, 0.05)] * (2 * p),
        constraints=[
            {"type": "ineq", "fun": lambda x: 0.30 - float(np.sum(x))},
            {"type": "ineq", "fun": lambda x: 0.08 - float(np.sum(x[:p] - x[p:]))},
            {"type": "ineq", "fun": lambda x: 0.08 + float(np.sum(x[:p] - x[p:]))},
        ],
        options={"ftol": 1e-12, "maxiter": 500},
    )
    assert slsqp.success
    w_slsqp = slsqp.x[:p] - slsqp.x[p:]
    util_slsqp = float(mu @ w_slsqp - 0.5 / 0.25 * (w_slsqp @ cov @ w_slsqp))
    assert res_admm["net_utility"] == pytest.approx(util_slsqp, abs=1e-5)


def test_fractional_kelly_turnover_drag_reduces_turnover():
    # Marginal returns 5..8 bp at prev, so 0 bp trades freely, 5 bp partially trims turnover,
    # and 50 bp triggers full no-trade deadband (exact zero turnover).
    cov = np.diag([0.0004, 0.0005, 0.0006, 0.0004])
    mu = np.array([0.0008, -0.0006, 0.0005, -0.0004])
    prev = np.array([0.01, 0.02, -0.02, 0.03])

    low_tc = allocate_fractional_kelly(
        mu, cov, kelly_fraction=0.25, prev_weights=prev, turnover_cost_bp=0.0, gross_cap=2.0, net_cap=0.5, max_abs_weight=0.05
    )
    mid_tc = allocate_fractional_kelly(
        mu, cov, kelly_fraction=0.25, prev_weights=prev, turnover_cost_bp=5.0, gross_cap=2.0, net_cap=0.5, max_abs_weight=0.05
    )
    high_tc = allocate_fractional_kelly(
        mu, cov, kelly_fraction=0.25, prev_weights=prev, turnover_cost_bp=50.0, gross_cap=2.0, net_cap=0.5, max_abs_weight=0.05
    )
    _assert_json_safe(mid_tc)

    assert high_tc["turnover"] < mid_tc["turnover"] < low_tc["turnover"]
    assert high_tc["turnover"] == pytest.approx(0.0, abs=1e-4)

    # Also check strict dollar-neutral cap (net_cap = 0.0)
    neutral = allocate_fractional_kelly(
        mu, cov, kelly_fraction=0.25, prev_weights=None, gross_cap=0.12, net_cap=0.0, max_abs_weight=0.05
    )
    _assert_json_safe(neutral)
    assert neutral["caps_respected"] is True
    assert abs(neutral["net_exposure"]) <= 1e-9
    assert neutral["gross_exposure"] <= 0.12 + 1e-9
    assert neutral["max_abs_weight"] <= 0.05 + 1e-9


# ---------------------------------------------------------------------------
# 7. Strict Causal Check (No Future Return Leakage in EWMA & Rolling VaR)
# ---------------------------------------------------------------------------


def test_strict_causality_ewma_and_rolling_var():
    rng = np.random.default_rng(31415)
    r_orig = rng.normal(0.0002, 0.02, size=120)
    cutoff = 80

    # Mutate all future returns strictly after `cutoff` with massive crashes/spikes
    r_perturbed = r_orig.copy()
    r_perturbed[cutoff + 1 :] = np.where(
        np.arange(len(r_orig) - cutoff - 1) % 2 == 0, -0.45, 0.55
    )

    # 1. EWMA volatility series must be bit-for-bit identical through `cutoff`
    ev_orig = ewma_volatility(r_orig, lam=0.94)
    ev_pert = ewma_volatility(r_perturbed, lam=0.94)
    assert ev_orig["vol_series"][: cutoff + 1] == ev_pert["vol_series"][: cutoff + 1]
    assert ev_orig["vol_series"][-1] != ev_pert["vol_series"][-1]

    # 2. Rolling VaR/CVaR (all 4 methods including FHS-EWMA) must be bit-for-bit identical through `cutoff`
    roll_orig = rolling_var_cvar(r_orig, window=40, alphas=(0.95, 0.99), seed=42, n_mc=500)
    roll_pert = rolling_var_cvar(r_perturbed, window=40, alphas=(0.95, 0.99), seed=42, n_mc=500)
    _assert_json_safe(roll_orig)

    pre_orig = [rec for rec in roll_orig["records"] if rec["index"] <= cutoff]
    pre_pert = [rec for rec in roll_pert["records"] if rec["index"] <= cutoff]
    assert len(pre_orig) > 0
    assert pre_orig == pre_pert, "Future return mutation leaked into pre-cutoff rolling VaR/EWMA!"

    # Sanity check: post-cutoff records actually diverged due to the future crash
    assert roll_orig["records"][-1] != roll_pert["records"][-1]


# ---------------------------------------------------------------------------
# 8. Unified APEX Terminal Portfolio Risk Dashboard & Zero-NaN JSON Serialization
# ---------------------------------------------------------------------------


def test_portfolio_risk_dashboard_end_to_end_json_safe():
    rng = np.random.default_rng(555)
    t_obs = 180
    returns_dict = {
        "BTC": rng.normal(0.0006, 0.025, size=t_obs).tolist(),
        "ETH": rng.normal(0.0005, 0.032, size=t_obs).tolist(),
        "SOL": rng.normal(0.0008, 0.045, size=t_obs).tolist(),
        "ARB": rng.normal(0.0002, 0.050, size=t_obs).tolist(),
    }
    positions = [
        {"coin": "BTC", "notional_usd": 4_500.0, "venue": "hyperliquid"},
        {"coin": "ETH", "notional_usd": -3_500.0, "venue": "hyperliquid"},
        {"coin": "SOL", "notional_usd": 2_000.0, "venue": "binance"},
        {"coin": "ARB", "notional_usd": -1_500.0, "venue": "binance"},
    ]
    dash = portfolio_risk_dashboard(
        returns_dict,
        positions=positions,
        equity_usd=100_000.0,
        venue_allocations={"hyperliquid": 0.60, "binance": 0.40},
        seed=42,
        n_mc=2000,
    )
    raw_json = _assert_json_safe(dash)
    assert "NaN" not in raw_json and "Infinity" not in raw_json

    assert dash["schema_version"] == "1.0"
    assert dash["status"] == "OK"
    assert dash["portfolio_summary"]["gross_notional_usd"] == pytest.approx(11_500.0)
    assert dash["crisis_replay"]["summary"]["n_scenarios"] == 7
    assert dash["crisis_replay"]["summary"]["all_survived"] is True
    assert dash["covariance"]["is_psd"] is True
    assert sum(dash["allocators"]["hrp"]["weights"].values()) == pytest.approx(1.0, abs=1e-9)
    assert dash["allocators"]["fractional_kelly"]["caps_respected"] is True

    # Also verify duck-typed DataFrame-like object support (without requiring pandas)
    class _FakeFrame:
        def __init__(self, d):
            self.columns = list(d.keys())
            self._arr = np.column_stack([d[k] for k in self.columns])

        def to_numpy(self):
            return self._arr

    dash_df = portfolio_risk_dashboard(
        _FakeFrame(returns_dict),
        positions=positions,
        equity_usd=100_000.0,
        venue_allocations={"hyperliquid": 0.60, "binance": 0.40},
        seed=42,
        n_mc=2000,
    )
    assert dash_df == dash
