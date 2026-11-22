"""Offline deterministic test suite for apex/desk/margin_yield_optimizer.py.

Covers:
1. Dataclass validation, haircut conventions, and default collateral universe integrity.
2. Kinked utilization borrow-rate curve exact math, continuity, and sharp post-kink jump (u > 0.80).
3. Borrow-spike cost stress simulation across utilization grid (annual/daily/hourly shocks).
4. Constrained LP yield improvement over 100% idle USDC while strictly satisfying budget,
   liquid USDC floor, single-issuer cap, sUSDe depeg stress cap, 1.10x IM, and 1.25x -35% stressed MM.
5. Crash-stress regime binding, monotonic yield/crypto rotation under deeper drops, and VM buffer.
6. Rebalance-cost anti-churn guard, zero-turnover optimal steady state, and negative funding exclusion.
7. Fail-closed infeasibility on over-levered IM/MM with exact equity-injection & leverage-cut diagnostics.
8. Multi-venue eligibility filtering (including Hyperliquid USDC-only per GROUND_TRUTH.md) & aggregation.
9. Bit-for-bit determinism, causal future-perturbation invariance, and strict JSON safety (zero NaN/Inf).
10. AST zero-network, zero-disk-I/O, zero-signing, zero-wall-clock static audit.
"""
from __future__ import annotations

import ast
import inspect
import json
import math
from pathlib import Path
import re
from typing import Any

import pytest

from apex.desk import margin_yield_optimizer as myo


# ------------------------------------------------------------------------------------------------ helpers
def _assert_strict_json_safe(obj: Any) -> None:
    """Assert object serializes under RFC 8259 strict JSON (no NaN, no ±Inf, no NumPy scalars)."""
    encoded = json.dumps(obj, allow_nan=False, sort_keys=True)
    decoded = json.loads(encoded)
    assert decoded is not None

    def _walk(node: Any) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                assert isinstance(k, str)
                _walk(v)
        elif isinstance(node, list):
            for item in node:
                _walk(item)
        elif isinstance(node, float):
            assert math.isfinite(node), f"Non-finite float found: {node!r}"
        else:
            assert isinstance(node, (str, int, bool, type(None))), (
                f"Non-JSON primitive leaked: {type(node).__name__}"
            )

    _walk(obj)


# ------------------------------------------------------------------------------------------------ 1. Dataclasses & defaults
def test_default_collateral_assets_and_validation():
    by_sym = {a.symbol: a for a in myo.DEFAULT_COLLATERAL_ASSETS}
    assert set(by_sym.keys()) == {"USDC", "BUIDL", "USDY", "sUSDe", "wstETH", "WBTC"}

    # USDC: 1.00 haircut / 0% base yield / instant zero-haircut liquid buffer
    assert by_sym["USDC"].haircut_factor == 1.00
    assert by_sym["USDC"].gross_yield_apr == 0.0
    assert by_sym["USDC"].is_liquid_usdc is True
    assert by_sym["USDC"].stressed_haircut_factor(0.35, 0.03) == pytest.approx(1.00, abs=1e-12)

    # Tokenized T-Bills: 0.95-0.98 haircut / ~4.5% yield
    assert 0.95 <= by_sym["BUIDL"].haircut_factor <= 0.98
    assert 0.95 <= by_sym["USDY"].haircut_factor <= 0.98
    assert 0.04 <= by_sym["BUIDL"].gross_yield_apr <= 0.055
    assert 0.04 <= by_sym["USDY"].gross_yield_apr <= 0.055

    # sUSDe: 0.85-0.90 haircut / yield-bearing stablecoin with depeg stress cap
    assert 0.85 <= by_sym["sUSDe"].haircut_factor <= 0.90
    assert by_sym["sUSDe"].is_yield_stablecoin is True
    assert by_sym["sUSDe"].max_allocation_frac <= 0.30
    assert by_sym["sUSDe"].stressed_haircut_factor(0.35, 0.03) == pytest.approx(
        by_sym["sUSDe"].haircut_factor * 0.97, rel=1e-12
    )

    # wstETH / WBTC: 0.80-0.90 haircut, strictly 1x delta-hedged by perp short
    for sym in ("wstETH", "WBTC"):
        assert 0.80 <= by_sym[sym].haircut_factor <= 0.90
        assert by_sym[sym].delta_hedged is True
        assert by_sym[sym].crash_beta == 1.0
        expected_stress = (
            by_sym[sym].haircut_factor * (1.0 - 0.35) * (1.0 - by_sym[sym].depeg_stress_pct)
        )
        assert by_sym[sym].stressed_haircut_factor(0.35, 0.03) == pytest.approx(
            expected_stress, rel=1e-12
        )

    # Invalid CollateralAsset configs raise ValueError
    with pytest.raises(ValueError):
        myo.CollateralAsset("BAD", "Bad", "stable", haircut_factor=0.0, gross_yield_apr=0.05)
    with pytest.raises(ValueError):
        myo.CollateralAsset("BAD", "Bad", "stable", haircut_factor=1.05, gross_yield_apr=0.05)
    with pytest.raises(ValueError):
        myo.CollateralAsset(
            "BAD_USDC", "Bad USDC", "liquid_usdc", haircut_factor=0.95, gross_yield_apr=0.0, is_liquid_usdc=True
        )
    with pytest.raises(ValueError):
        myo.CollateralAsset("BAD", "Bad", "stable", haircut_factor=0.90, gross_yield_apr=float("nan"))

    # Invalid BorrowCurve configs raise ValueError
    with pytest.raises(ValueError):
        myo.BorrowCurve(base_apr=-0.01)
    with pytest.raises(ValueError):
        myo.BorrowCurve(kink=1.2)
    with pytest.raises(ValueError):
        myo.BorrowCurve(reserve_factor=1.0)


# ------------------------------------------------------------------------------------------------ 2. Kinked borrow curve
def test_kinked_borrow_curve_exact_formula_and_sharp_post_kink_spike():
    # Exact formula checks on default parameters: base=0.02, slope1=0.06, slope2=0.80, kink=0.80
    expected = {
        0.00: 0.020,
        0.50: 0.050,
        0.70: 0.062,
        0.80: 0.068,
        0.85: 0.108,
        0.90: 0.148,
        0.95: 0.188,
        0.99: 0.220,
        1.00: 0.228,
    }
    for u, exp_apr in expected.items():
        got = myo.compute_kinked_borrow_apr(u)
        assert got == pytest.approx(exp_apr, rel=1e-12, abs=1e-12)

    # Continuity at kink
    r_left = myo.compute_kinked_borrow_apr(0.80 - 1e-9)
    r_kink = myo.compute_kinked_borrow_apr(0.80)
    r_right = myo.compute_kinked_borrow_apr(0.80 + 1e-9)
    assert abs(r_kink - r_left) < 1e-8
    assert abs(r_right - r_kink) < 1e-7

    # Sharp slope jump past u > 0.80: delta(0.80 -> 0.90) / delta(0.70 -> 0.80) == slope2 / slope1
    pre_kink_step = myo.compute_kinked_borrow_apr(0.80) - myo.compute_kinked_borrow_apr(0.70)
    post_kink_step = myo.compute_kinked_borrow_apr(0.90) - myo.compute_kinked_borrow_apr(0.80)
    assert pre_kink_step == pytest.approx(0.006, abs=1e-12)
    assert post_kink_step == pytest.approx(0.080, abs=1e-12)
    assert post_kink_step / pre_kink_step == pytest.approx(0.80 / 0.06, rel=1e-12)
    assert post_kink_step > 10.0 * pre_kink_step

    # Domain checks
    with pytest.raises(ValueError):
        myo.compute_kinked_borrow_apr(-0.01)
    with pytest.raises(ValueError):
        myo.compute_kinked_borrow_apr(1.01)
    with pytest.raises(ValueError):
        myo.compute_kinked_borrow_apr(float("nan"))


# ------------------------------------------------------------------------------------------------ 3. Borrow spike stress
def test_simulate_borrow_spike_stress_cost_shocks():
    rep = myo.simulate_borrow_spike_stress(borrowed_usd=1_000_000.0)
    _assert_strict_json_safe(rep)

    assert rep["execution_mode"] == "DRY_RUN_PLAN_ONLY"
    assert rep["borrowed_usd"] == 1_000_000.0
    assert rep["kink_borrow_apr"] == pytest.approx(0.068, abs=1e-12)
    assert rep["kink_annual_cost_usd"] == pytest.approx(68_000.0, abs=1e-6)
    assert rep["kink_daily_cost_usd"] == pytest.approx(68_000.0 / 365.0, abs=1e-4)
    assert rep["max_utilization"] == pytest.approx(0.99, abs=1e-12)
    assert rep["max_borrow_apr"] == pytest.approx(0.220, abs=1e-12)
    assert rep["max_annual_cost_usd"] == pytest.approx(220_000.0, abs=1e-6)
    assert rep["shock_from_kink_to_max_annual_usd"] == pytest.approx(152_000.0, abs=1e-6)
    assert rep["shock_from_kink_to_max_daily_usd"] == pytest.approx(152_000.0 / 365.0, abs=1e-3)

    scenarios = rep["scenarios"]
    assert len(scenarios) == 7
    # Monotonic increase in borrow APR and annual/daily cost across sorted utilization grid
    for i in range(len(scenarios) - 1):
        assert scenarios[i + 1]["borrow_apr"] > scenarios[i]["borrow_apr"]
        assert scenarios[i + 1]["annual_borrow_cost_usd"] > scenarios[i]["annual_borrow_cost_usd"]
        assert scenarios[i + 1]["daily_borrow_cost_usd"] > scenarios[i]["daily_borrow_cost_usd"]

    # Check exact kink flag transition
    by_u = {row["utilization"]: row for row in scenarios}
    assert by_u[0.80]["above_kink"] is False
    assert by_u[0.85]["above_kink"] is True
    assert by_u[0.99]["borrow_apr_multiple_vs_kink"] == pytest.approx(0.220 / 0.068, rel=1e-5)

    # Custom venue curve (Aave kink at 0.90) & zero borrowed USD edge case
    aave_rep = myo.simulate_borrow_spike_stress(
        borrowed_usd=0.0, curve=myo.DEFAULT_VENUE_BORROW_CURVES["Aave"]
    )
    _assert_strict_json_safe(aave_rep)
    assert aave_rep["max_annual_cost_usd"] == 0.0
    assert aave_rep["curve"]["kink"] == pytest.approx(0.90, abs=1e-12)

    with pytest.raises(ValueError):
        myo.simulate_borrow_spike_stress(borrowed_usd=-100.0)
    with pytest.raises(ValueError):
        myo.simulate_borrow_spike_stress(borrowed_usd=1000.0, utilization_grid=())


# ------------------------------------------------------------------------------------------------ 4. Core LP optimization
def test_optimizer_increases_yield_vs_usdc_and_satisfies_all_constraints():
    treasury = 1_000_000.0
    req_im = 300_000.0
    req_mm = 180_000.0

    plan = myo.optimize_collateral_mix(
        total_treasury_usd=treasury,
        required_initial_margin_usd=req_im,
        required_maint_margin_usd=req_mm,
        min_liquid_usdc_frac=0.25,
        max_single_yield_asset_frac=0.40,
        stress_drop_pct=0.35,
        rebalance_cost_bp=5.0,
    )
    _assert_strict_json_safe(plan)

    assert plan["execution_mode"] == "DRY_RUN_PLAN_ONLY"
    assert plan["feasible"] is True
    assert plan["status"] == "OPTIMAL"
    assert plan["constraints_satisfied"] is True
    assert all(plan["constraint_checks"].values())

    # Strictly beats 100% idle USDC baseline (0% yield)
    assert plan["baseline_usdc_yield_usd"] == 0.0
    assert plan["net_annual_yield_apr"] > 0.04
    assert plan["incremental_annual_yield_apr"] == pytest.approx(plan["net_annual_yield_apr"], abs=1e-6)
    assert plan["incremental_annual_yield_usd"] > 40_000.0

    # Exact budget & non-negativity
    weights = plan["allocation_weights"]
    assert sum(weights.values()) == pytest.approx(1.0, abs=1e-5)
    assert sum(plan["allocation_usd"].values()) == pytest.approx(treasury, abs=1.0)
    assert sum(plan["allocation_pct"].values()) == pytest.approx(100.0, abs=1e-3)
    assert all(w >= 0.0 for w in weights.values())

    # Liquid USDC floor & single-issuer caps (including sUSDe depeg cap = 0.25)
    assert weights["USDC"] >= 0.25 - 1e-6
    assert plan["liquid_usdc_usd"] >= 250_000.0 - 1e-2
    for sym, w in weights.items():
        if sym != "USDC":
            assert w <= 0.40 + 1e-6
    assert weights["sUSDe"] <= 0.25 + 1e-6

    # Normal initial margin >= 1.10x and -35% stressed maintenance margin >= 1.25x
    assert plan["effective_collateral_usd"] >= req_im * 1.10 - 1e-2
    assert plan["normal_initial_margin_coverage_ratio"] >= 1.10 - 1e-6
    assert plan["stressed_effective_collateral_usd"] >= req_mm * 1.25 - 1e-2
    assert plan["stressed_margin_coverage_ratio"] >= 1.25 - 1e-6

    # Weighted haircuts lie strictly in (0, 1] and stressed <= normal
    assert 0.0 < plan["weighted_stressed_haircut"] <= plan["weighted_collateral_haircut"] <= 1.0

    # Accounting identity: net == gross - hedge - rebalance
    assert plan["net_annual_yield_usd"] == pytest.approx(
        plan["gross_annual_yield_usd"] - plan["hedge_cost_usd"] - plan["rebalance_cost_usd"],
        abs=0.05,
    )
    assert plan["rebalance_turnover_frac"] == pytest.approx(1.0 - weights["USDC"], abs=1e-5)
    assert plan["rebalance_cost_usd"] == pytest.approx(
        treasury * plan["rebalance_turnover_frac"] * 5.0 * 1e-4, abs=0.05
    )

    # Matching 1x short perp hedge notional equals allocated delta-hedged crypto USD
    expected_hedge_usd = plan["allocation_usd"]["wstETH"] + plan["allocation_usd"]["WBTC"]
    assert plan["total_perp_hedge_short_usd"] == pytest.approx(expected_hedge_usd, abs=0.05)


# ------------------------------------------------------------------------------------------------ 5. Crash-stress binding & rotation
def test_crash_stress_binding_rotates_out_of_crypto_into_tbills_and_usdc():
    treasury = 1_000_000.0
    # High maintenance margin: 1.25 * 720k = $900,000 stressed collateral required (weighted h_stress >= 0.90)
    plan_tight = myo.optimize_collateral_mix(
        total_treasury_usd=treasury,
        required_initial_margin_usd=600_000.0,
        required_maint_margin_usd=720_000.0,
        min_liquid_usdc_frac=0.25,
        max_single_yield_asset_frac=0.40,
        stress_drop_pct=0.35,
        rebalance_cost_bp=5.0,
    )
    _assert_strict_json_safe(plan_tight)
    assert plan_tight["feasible"] is True
    assert plan_tight["stressed_effective_collateral_usd"] >= 900_000.0 - 1e-2
    assert plan_tight["stressed_margin_coverage_ratio"] == pytest.approx(1.25, abs=1e-4)
    # Tokenized T-Bills (BUIDL/USDY) should dominate over volatile crypto collateral
    tbill_w = plan_tight["allocation_weights"]["BUIDL"] + plan_tight["allocation_weights"]["USDY"]
    crypto_w = plan_tight["allocation_weights"]["wstETH"] + plan_tight["allocation_weights"]["WBTC"]
    assert tbill_w > crypto_w
    assert plan_tight["incremental_annual_yield_usd"] > 35_000.0

    # Monotonicity sweep across deeper crash shocks
    drops = (0.10, 0.25, 0.35, 0.50, 0.70)
    yields = []
    crypto_weights = []
    for d in drops:
        p = myo.optimize_collateral_mix(
            total_treasury_usd=treasury,
            required_initial_margin_usd=500_000.0,
            required_maint_margin_usd=680_000.0,
            stress_drop_pct=d,
        )
        assert p["feasible"] is True
        assert p["stressed_margin_coverage_ratio"] >= 1.25 - 1e-6
        yields.append(p["net_annual_yield_apr"])
        crypto_weights.append(p["allocation_weights"]["wstETH"] + p["allocation_weights"]["WBTC"])

    assert all(yields[i] >= yields[i + 1] - 1e-6 for i in range(len(yields) - 1))
    assert all(crypto_weights[i] >= crypto_weights[i + 1] - 1e-6 for i in range(len(crypto_weights) - 1))
    assert yields[0] > yields[-1]
    assert crypto_weights[0] > crypto_weights[-1]

    # Explicit variation-margin USDC dollar buffer overrides lower min_liquid_usdc_frac
    plan_vm = myo.optimize_collateral_mix(
        total_treasury_usd=treasury,
        required_initial_margin_usd=300_000.0,
        required_maint_margin_usd=180_000.0,
        min_liquid_usdc_frac=0.25,
        min_variation_margin_usdc_usd=400_000.0,
    )
    assert plan_vm["feasible"] is True
    assert plan_vm["liquid_usdc_usd"] >= 400_000.0 - 1e-2


# ------------------------------------------------------------------------------------------------ 6. Anti-churn & negative funding
def test_rebalance_anti_churn_steady_state_and_negative_funding():
    # Tiny 2 bp yield asset with 5 bp rebalance cost -> optimizer refuses to churn out of USDC
    low_yield_assets = (
        myo.DEFAULT_COLLATERAL_ASSETS[0],  # USDC (0%)
        myo.CollateralAsset(
            symbol="LOW_TBILL",
            name="Tiny Yield Bill",
            asset_class="tokenized_tbill",
            haircut_factor=0.98,
            gross_yield_apr=0.0002,  # 2 bp < 5 bp rebalance cost
        ),
    )
    no_churn = myo.optimize_collateral_mix(
        total_treasury_usd=500_000.0,
        required_initial_margin_usd=100_000.0,
        required_maint_margin_usd=50_000.0,
        assets=low_yield_assets,
        rebalance_cost_bp=5.0,
    )
    assert no_churn["feasible"] is True
    assert no_churn["allocation_weights"]["USDC"] == pytest.approx(1.0, abs=1e-6)
    assert no_churn["allocation_weights"]["LOW_TBILL"] == pytest.approx(0.0, abs=1e-6)
    assert no_churn["rebalance_turnover_frac"] == pytest.approx(0.0, abs=1e-6)
    assert no_churn["rebalance_cost_usd"] == 0.0

    # Already holding optimal mix -> zero turnover and zero rebalance cost
    first_plan = myo.optimize_collateral_mix(
        total_treasury_usd=1_000_000.0,
        required_initial_margin_usd=300_000.0,
        required_maint_margin_usd=180_000.0,
        rebalance_cost_bp=5.0,
    )
    steady_plan = myo.optimize_collateral_mix(
        total_treasury_usd=1_000_000.0,
        required_initial_margin_usd=300_000.0,
        required_maint_margin_usd=180_000.0,
        rebalance_cost_bp=5.0,
        current_weights=first_plan["allocation_weights"],
    )
    assert steady_plan["feasible"] is True
    assert steady_plan["rebalance_turnover_frac"] == pytest.approx(0.0, abs=1e-5)
    assert steady_plan["rebalance_cost_usd"] == pytest.approx(0.0, abs=0.05)
    assert steady_plan["net_annual_yield_usd"] > first_plan["net_annual_yield_usd"]

    # Negative funding regime on sUSDe -> optimizer excludes sUSDe (0% allocation)
    neg_susde_assets = tuple(
        myo.CollateralAsset(
            symbol=a.symbol,
            name=a.name,
            asset_class=a.asset_class,
            haircut_factor=a.haircut_factor,
            gross_yield_apr=-0.05 if a.symbol == "sUSDe" else a.gross_yield_apr,
            hedge_cost_apr=a.hedge_cost_apr,
            depeg_stress_pct=a.depeg_stress_pct,
            crash_beta=a.crash_beta,
            is_liquid_usdc=a.is_liquid_usdc,
            is_yield_stablecoin=a.is_yield_stablecoin,
            delta_hedged=a.delta_hedged,
            max_allocation_frac=a.max_allocation_frac,
            redemption_settlement_hours=a.redemption_settlement_hours,
            eligible_venues=a.eligible_venues,
        )
        for a in myo.DEFAULT_COLLATERAL_ASSETS
    )
    neg_plan = myo.optimize_collateral_mix(
        total_treasury_usd=1_000_000.0,
        required_initial_margin_usd=300_000.0,
        required_maint_margin_usd=180_000.0,
        assets=neg_susde_assets,
    )
    assert neg_plan["feasible"] is True
    assert neg_plan["allocation_weights"]["sUSDe"] == pytest.approx(0.0, abs=1e-6)


# ------------------------------------------------------------------------------------------------ 7. Fail-closed infeasibility
def test_over_levered_infeasible_fails_closed_honestly():
    # Case A: Stressed maintenance margin exceeds 100% treasury (1.25 * 850k = 1,062,500 > 1,000,000)
    infeas_mm = myo.optimize_collateral_mix(
        total_treasury_usd=1_000_000.0,
        required_initial_margin_usd=500_000.0,
        required_maint_margin_usd=850_000.0,
    )
    _assert_strict_json_safe(infeas_mm)
    assert infeas_mm["execution_mode"] == "DRY_RUN_PLAN_ONLY"
    assert infeas_mm["feasible"] is False
    assert infeas_mm["status"] == "INFEASIBLE"
    assert infeas_mm["constraints_satisfied"] is False
    assert infeas_mm["allocations"] == []
    assert all(w == 0.0 for w in infeas_mm["allocation_weights"].values())
    assert infeas_mm["shortfall_stressed_maint_margin_usd"] == pytest.approx(62_500.0, abs=1e-2)
    assert infeas_mm["min_additional_equity_usd"] == pytest.approx(62_500.0, abs=1e-2)
    assert infeas_mm["max_supported_maint_margin_usd"] == pytest.approx(800_000.0, abs=1e-2)
    rec_text = " ".join(infeas_mm["recommendations"]).lower()
    assert "add at least" in rec_text and "equity" in rec_text
    assert "reduce gross leverage" in rec_text

    # Injecting the exact recommended additional equity restores feasibility!
    restored_mm = myo.optimize_collateral_mix(
        total_treasury_usd=1_000_000.0 + infeas_mm["min_additional_equity_usd"],
        required_initial_margin_usd=500_000.0,
        required_maint_margin_usd=850_000.0,
    )
    assert restored_mm["feasible"] is True
    assert restored_mm["stressed_margin_coverage_ratio"] >= 1.25 - 1e-6

    # Case B: Normal initial margin exceeds 100% treasury (1.10 * 950k = 1,045,000 > 1,000,000)
    infeas_im = myo.optimize_collateral_mix(
        total_treasury_usd=1_000_000.0,
        required_initial_margin_usd=950_000.0,
        required_maint_margin_usd=500_000.0,
    )
    _assert_strict_json_safe(infeas_im)
    assert infeas_im["feasible"] is False
    assert infeas_im["shortfall_initial_margin_usd"] == pytest.approx(45_000.0, abs=1e-2)
    assert infeas_im["min_additional_equity_usd"] == pytest.approx(45_000.0, abs=1e-2)

    restored_im = myo.optimize_collateral_mix(
        total_treasury_usd=1_000_000.0 + infeas_im["min_additional_equity_usd"],
        required_initial_margin_usd=950_000.0,
        required_maint_margin_usd=500_000.0,
    )
    assert restored_im["feasible"] is True

    # Case C: Missing liquid USDC asset with positive min_liquid_usdc_frac -> fails closed
    no_usdc = tuple(a for a in myo.DEFAULT_COLLATERAL_ASSETS if not a.is_liquid_usdc)
    infeas_usdc = myo.optimize_collateral_mix(
        total_treasury_usd=500_000.0,
        required_initial_margin_usd=100_000.0,
        required_maint_margin_usd=50_000.0,
        assets=no_usdc,
        min_liquid_usdc_frac=0.25,
    )
    _assert_strict_json_safe(infeas_usdc)
    assert infeas_usdc["feasible"] is False
    assert any("USDC" in r for r in infeas_usdc["infeasibility_reasons"])

    # Case D: Zero-margin flat book stays feasible with None coverage ratios (never inf/NaN)
    flat = myo.optimize_collateral_mix(
        total_treasury_usd=250_000.0,
        required_initial_margin_usd=0.0,
        required_maint_margin_usd=0.0,
    )
    _assert_strict_json_safe(flat)
    assert flat["feasible"] is True
    assert flat["normal_initial_margin_coverage_ratio"] is None
    assert flat["stressed_margin_coverage_ratio"] is None

    # Case E: Exact boundary at 100% USDC (1.25 * 800k == 1M -> feasible; 800_001 -> infeasible)
    exact_edge = myo.optimize_collateral_mix(
        total_treasury_usd=1_000_000.0,
        required_initial_margin_usd=800_000.0,
        required_maint_margin_usd=800_000.0,
    )
    assert exact_edge["feasible"] is True
    assert exact_edge["allocation_weights"]["USDC"] == pytest.approx(1.0, abs=1e-7)
    assert exact_edge["stressed_margin_coverage_ratio"] == pytest.approx(1.25, abs=1e-6)

    just_over = myo.optimize_collateral_mix(
        total_treasury_usd=1_000_000.0,
        required_initial_margin_usd=800_000.0,
        required_maint_margin_usd=800_001.0,
    )
    assert just_over["feasible"] is False
    assert just_over["shortfall_stressed_maint_margin_usd"] == pytest.approx(1.25, abs=1e-2)


def test_zero_rebalance_cost_deeper_stable_depeg_and_input_validation():
    # Zero rebalance cost branch (N-variable LP) produces exact zero friction
    zero_cost = myo.optimize_collateral_mix(
        total_treasury_usd=1_000_000.0,
        required_initial_margin_usd=300_000.0,
        required_maint_margin_usd=180_000.0,
        rebalance_cost_bp=0.0,
    )
    _assert_strict_json_safe(zero_cost)
    assert zero_cost["feasible"] is True
    assert zero_cost["rebalance_cost_usd"] == 0.0
    assert zero_cost["net_annual_yield_usd"] == pytest.approx(
        zero_cost["gross_annual_yield_usd"] - zero_cost["hedge_cost_usd"], abs=0.05
    )

    # Deeper yield-bearing stablecoin depeg (-15% vs -3%) shrinks sUSDe under tight stressed MM
    base_depeg = myo.optimize_collateral_mix(
        total_treasury_usd=1_000_000.0,
        required_initial_margin_usd=500_000.0,
        required_maint_margin_usd=755_000.0,  # 1.25x = $943,750
        yield_stable_depeg_pct=0.03,
    )
    severe_depeg = myo.optimize_collateral_mix(
        total_treasury_usd=1_000_000.0,
        required_initial_margin_usd=500_000.0,
        required_maint_margin_usd=755_000.0,
        yield_stable_depeg_pct=0.15,
    )
    assert base_depeg["feasible"] is True and severe_depeg["feasible"] is True
    assert severe_depeg["allocation_weights"]["sUSDe"] < base_depeg["allocation_weights"]["sUSDe"]
    assert severe_depeg["stressed_margin_coverage_ratio"] >= 1.25 - 1e-6

    # Input validation guards
    with pytest.raises(ValueError):
        myo.optimize_collateral_mix(0.0, 100.0, 50.0)
    with pytest.raises(ValueError):
        myo.optimize_collateral_mix(100_000.0, -1.0, 50.0)
    with pytest.raises(ValueError):
        myo.optimize_collateral_mix(100_000.0, 100.0, 50.0, stress_drop_pct=1.0)
    with pytest.raises(ValueError):
        myo.optimize_collateral_mix(100_000.0, 100.0, 50.0, rebalance_cost_bp=-1.0)
    with pytest.raises(ValueError):
        myo.optimize_collateral_mix(100_000.0, 100.0, 50.0, current_weights={"UNKNOWN": 1.0})
    with pytest.raises(ValueError):
        myo.optimize_collateral_mix(100_000.0, 100.0, 50.0, current_weights={"USDC": 0.5})
    with pytest.raises(ValueError):
        myo.optimize_collateral_mix(
            100_000.0, 100.0, 50.0, assets=(myo.DEFAULT_COLLATERAL_ASSETS[0], myo.DEFAULT_COLLATERAL_ASSETS[0])
        )


# ------------------------------------------------------------------------------------------------ 8. Multi-venue optimization
def test_multi_venue_filtering_and_hyperliquid_usdc_only_contract():
    # Hyperliquid unified account only accepts spot USDC per GROUND_TRUTH.md §1.1 / §4
    hl_plan = myo.optimize_collateral_mix(
        total_treasury_usd=100_000.0,
        required_initial_margin_usd=30_000.0,
        required_maint_margin_usd=15_000.0,
        venue="Hyperliquid",
    )
    _assert_strict_json_safe(hl_plan)
    assert hl_plan["feasible"] is True
    assert hl_plan["allocation_weights"] == {"USDC": 1.0}
    assert hl_plan["weighted_collateral_haircut"] == 1.0

    multi = myo.optimize_multi_venue_treasury(
        {
            "Hyperliquid": {
                "total_treasury_usd": 200_000.0,
                "required_initial_margin_usd": 60_000.0,
                "required_maint_margin_usd": 30_000.0,
            },
            "Deribit": {
                "total_treasury_usd": 500_000.0,
                "required_initial_margin_usd": 150_000.0,
                "required_maint_margin_usd": 90_000.0,
            },
            "Binance": {
                "total_treasury_usd": 500_000.0,
                "required_initial_margin_usd": 200_000.0,
                "required_maint_margin_usd": 120_000.0,
            },
            "Intafaced": {
                "total_treasury_usd": 300_000.0,
                "required_initial_margin_usd": 90_000.0,
                "required_maint_margin_usd": 50_000.0,
            },
        }
    )
    _assert_strict_json_safe(multi)
    assert multi["execution_mode"] == "DRY_RUN_PLAN_ONLY"
    assert multi["all_venues_feasible"] is True
    assert multi["total_treasury_usd"] == pytest.approx(1_500_000.0, abs=1e-2)
    assert multi["total_incremental_annual_yield_usd"] > 50_000.0
    assert multi["venue_plans"]["Hyperliquid"]["allocation_weights"] == {"USDC": 1.0}
    assert multi["venue_plans"]["Deribit"]["incremental_annual_yield_usd"] > 0.0
    assert multi["venue_plans"]["Binance"]["incremental_annual_yield_usd"] > 0.0
    assert multi["venue_plans"]["Intafaced"]["incremental_annual_yield_usd"] > 0.0
    assert multi["aggregate_stressed_margin_coverage_ratio"] >= 1.25


# ------------------------------------------------------------------------------------------------ 9. Determinism & causality
def test_determinism_and_causal_future_perturbation_invariance():
    # Bit-for-bit identical across repeated calls
    a = myo.optimize_collateral_mix(1_000_000.0, 420_000.0, 560_000.0)
    b = myo.optimize_collateral_mix(1_000_000.0, 420_000.0, 560_000.0)
    assert json.dumps(a, allow_nan=False, sort_keys=True) == json.dumps(
        b, allow_nan=False, sort_keys=True
    )

    # Multi-period dry-run rebalance sequence: perturbing future steps t' > split changes nothing at <= split
    schedule_base = [
        (1_000_000.0, 250_000.0, 150_000.0, 0.35),
        (1_050_000.0, 400_000.0, 300_000.0, 0.35),
        (980_000.0, 550_000.0, 620_000.0, 0.35),
        (920_000.0, 600_000.0, 680_000.0, 0.45),
        (1_100_000.0, 300_000.0, 200_000.0, 0.30),
    ]
    schedule_future_shocked = schedule_base[:3] + [
        (500_000.0, 490_000.0, 490_000.0, 0.75),
        (2_500_000.0, 100_000.0, 50_000.0, 0.10),
    ]

    def _run_sequence(seq):
        out = []
        w_cur = None
        for t_usd, im_usd, mm_usd, drop in seq:
            p = myo.optimize_collateral_mix(
                total_treasury_usd=t_usd,
                required_initial_margin_usd=im_usd,
                required_maint_margin_usd=mm_usd,
                stress_drop_pct=drop,
                current_weights=w_cur,
            )
            out.append(p)
            if p["feasible"]:
                w_cur = p["allocation_weights"]
        return out

    run_base = _run_sequence(schedule_base)
    run_shock = _run_sequence(schedule_future_shocked)
    assert run_base[:3] == run_shock[:3]


# ------------------------------------------------------------------------------------------------ 10. AST zero-I/O & zero-network audit
def test_ast_zero_network_zero_signing_zero_io_audit():
    src_path = Path(inspect.getsourcefile(myo))
    src = src_path.read_text(encoding="utf-8")
    tree = ast.parse(src)

    allowed_import_roots = {
        "__future__",
        "dataclasses",
        "math",
        "typing",
        "numpy",
        "scipy",
    }
    allowed_scipy_modules = {"scipy.optimize"}

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                assert root in allowed_import_roots, f"Disallowed import: {alias.name!r}"
                if root == "scipy":
                    assert alias.name in allowed_scipy_modules, f"Disallowed scipy import: {alias.name!r}"
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            root = mod.split(".")[0]
            assert root in allowed_import_roots, f"Disallowed from-import: {mod!r}"
            if root == "scipy":
                assert mod in allowed_scipy_modules, f"Disallowed scipy from-import: {mod!r}"
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                assert node.func.id not in {
                    "open",
                    "exec",
                    "eval",
                    "compile",
                    "__import__",
                    "input",
                }, f"Disallowed builtin call: {node.func.id!r}"
            elif isinstance(node.func, ast.Attribute):
                assert node.func.attr not in {
                    "urlopen",
                    "request",
                    "get",
                    "post",
                    "put",
                    "delete",
                    "read_text",
                    "write_text",
                    "read_bytes",
                    "write_bytes",
                    "fsync",
                    "system",
                    "popen",
                    "sign_message",
                    "sign_transaction",
                    "send_raw_transaction",
                    "transfer",
                    "withdraw",
                } or (
                    # Allow dict.get(...) for account dictionary lookup
                    node.func.attr == "get"
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "acct"
                ), f"Disallowed attribute call: .{node.func.attr}(...)"

    for forbidden in (
        "http://",
        "https://",
        "ws://",
        "wss://",
        "private_key",
        "mnemonic",
        "seed_phrase",
        "secret_key",
        "time.time(",
        "datetime.now(",
        "os.environ",
        "ccxt",
        "eth_account",
        "web3",
    ):
        assert forbidden not in src, f"Forbidden token in margin_yield_optimizer.py: {forbidden!r}"

    assert re.search(r"0x[0-9a-fA-F]{40,64}", src) is None
