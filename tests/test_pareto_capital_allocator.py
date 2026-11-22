"""Comprehensive offline deterministic test suite for APEX Diamond #16:
Multi-Objective NSGA-II Pareto Capital Allocator & Diversification-Frontier Optimizer.

Proves:
  1. Exact Meucci (2009) ENB mathematical identities:
     - Concentrated single-sleeve portfolio -> ENB == 1.0
     - Uncorrelated equal-vol equal-weight N sleeves -> ENB == N
     - Heterogeneous diagonal inverse-vol weighting -> ENB == N
     - Scale invariance, correlation degradation, and non-PSD / NaN validation
  2. Exact Deb et al. (2002) Fast Non-Dominated Sorting, Crowding Distance, and Pareto Optimality:
     - ZERO solutions in returned `pareto_front` are dominated by any other frontier point,
       any candidate in the final population, or feasible uniform `1/N`!
  3. Hard Institutional Constraints satisfied to <= 1e-10 on EVERY Pareto solution:
     - w >= 0, w_i <= max_sleeve_weight, w_i <= spec.max_weight, sum(w) <= max_gross_weight
     - Optional per-category caps AND per-venue caps simultaneously enforced to <= 1e-10
  4. Exact bit-for-bit determinism across repeated runs with identical seed
  5. Institutional frontier geometry & regime selection:
     - Knee portfolio achieves strictly better (lower) 99% Tail CVaR & strictly better (higher)
       Meucci ENB than the brittle Max-Sharpe corner, while beating Equal-Weight on Net Sharpe!
     - Regime-conditioned selector (CALM_CARRY, TRENDING, STRESS_DEFENSIVE) exhibits strict
       defensive tail-risk reduction vs trending Sharpe tilt
     - Turnover drag sensitivity & rebalance cost responsiveness when `prev_weights` is passed
  6. MANDATORY GROUND_TRUTH.md §0.6 / §6.5 bit-for-bit causal lookahead shuffling invariance
     on `simulate_pareto_walkforward_causal` across multiple cutoffs, window modes, and selectors
  7. Strict `json.dumps(..., allow_nan=False)` across every public payload AND AST purity audit
     confirming pure stdlib + numpy only with zero network, signing, wall-clock, or disk I/O
"""
from __future__ import annotations

import ast
import json
import math
from pathlib import Path
from typing import List, Tuple

import numpy as np
import pandas as pd
import pytest

from apex.fund import pareto_capital_allocator as pca
from apex.fund.pareto_capital_allocator import (
    ParetoConfig,
    ParetoFrontierResult,
    PortfolioCandidate,
    REGIME_CALM_CARRY,
    REGIME_STRESS_DEFENSIVE,
    REGIME_TRENDING,
    SleeveSpec,
    compute_meucci_enb,
    compute_meucci_risk_contributions,
    crowding_distance,
    evaluate_portfolio_objectives,
    fast_non_dominated_sort,
    optimize_pareto_frontier,
    project_feasible_weights,
    select_knee_portfolio,
    select_regime_portfolio,
    simulate_pareto_walkforward_causal,
)


def _assert_json_safe(payload) -> str:
    """Assert strict JSON serialization with allow_nan=False (zero NaN/Inf/numpy scalars)."""
    encoded = json.dumps(payload, allow_nan=False)
    decoded = json.loads(encoded)
    assert decoded is not None
    return encoded


def _dominates(a: Tuple[float, ...], b: Tuple[float, ...], tol: float = 0.0) -> bool:
    """Return True iff minimization vector a strictly Pareto-dominates b."""
    return all(x <= y + tol for x, y in zip(a, b)) and any(x < y - tol for x, y in zip(a, b))


def _make_apex_multi_sleeve_world(
    n_obs: int = 420,
    seed: int = 20261122,
) -> Tuple[np.ndarray, List[SleeveSpec]]:
    """Build a realistic 6-sleeve APEX hedge fund return panel with distinct risk/cost tradeoffs.

    Sleeves:
      0. brittle_alpha    : Highest raw Sharpe, high turnover, severe fat left-tail crash jumps
      1. hl_carry         : Steady funding carry, low turnover, moderate crisis drawdowns
      2. ts_trend         : Orthogonal trend follower, medium turnover, positive convexity in crises
      3. stat_arb_pca     : Orthogonal market-neutral mean reversion, high turnover, tiny tail risk
      4. liq_cascade_tail : Defensive crash-harvesting sleeve (negatively correlated during crashes!)
      5. noisy_beta_drag  : Weak, high-vol, expensive sleeve that penalizes naive 1/N equal-weight
    """
    rng = np.random.default_rng(seed)
    t = n_obs

    # Latent orthogonal risk factors + sporadic market crash shocks
    f_m = rng.normal(0.0, 1.0, size=t)
    f_carry = rng.normal(0.0, 1.0, size=t)
    f_trend = rng.normal(0.0, 1.0, size=t)
    f_statarb = rng.normal(0.0, 1.0, size=t)
    f_tail = rng.normal(0.0, 1.0, size=t)
    f_beta = rng.normal(0.0, 1.0, size=t)

    # Inject deterministic left-tail liquidity crash episodes (2-day crisis clusters)
    crash_mask = np.zeros(t, dtype=bool)
    crash_days = [45, 130, 215, 300, 380]
    for d in crash_days:
        if d < t:
            crash_mask[d] = True
            if d + 1 < t:
                crash_mask[d + 1] = True

    # 0: Brittle high-Sharpe sleeve (strong calm drift, high turnover, severe 1% tail crash cliffs)
    r_brittle = 0.0026 + 0.0040 * f_m
    r_brittle[crash_mask] -= 0.032

    # 1: HL funding carry (low turnover, steady moderate alpha, mild crash vulnerability)
    r_carry = 0.00040 + 0.0042 * (0.25 * f_m + 0.968 * f_carry)
    r_carry[crash_mask] -= 0.004

    # 2: Time-series trend (orthogonal, low-to-medium turnover, resilient during crashes)
    r_trend = 0.00038 + 0.0050 * f_trend
    r_trend[crash_mask] += 0.002

    # 3: Stat-arb PCA (orthogonal, clean moderate alpha, low tail loss)
    r_statarb = 0.00042 + 0.0044 * f_statarb
    r_statarb[crash_mask] -= 0.001

    # 4: Liquidation cascade / crisis convexity sleeve (low turnover, partial crisis hedge)
    r_tail = 0.00024 + 0.0045 * f_tail
    r_tail[crash_mask] += 0.006

    # 5: Noisy high-beta drag sleeve (hurts naive 1/N equal-weight on both Sharpe and CVaR)
    r_noisy = -0.00040 + 0.0145 * (0.60 * f_m + 0.80 * f_beta)
    r_noisy[crash_mask] -= 0.035

    returns_mat = np.column_stack([r_brittle, r_carry, r_trend, r_statarb, r_tail, r_noisy])
    specs = [
        SleeveSpec(
            name="brittle_alpha",
            category="momentum",
            venue="hyperliquid",
            max_weight=0.70,
            annual_turnover=60.0,
            cost_per_turnover_bp=12.0,
            borrow_funding_annual_bp=120.0,
        ),
        SleeveSpec(
            name="hl_carry",
            category="carry",
            venue="hyperliquid",
            max_weight=0.50,
            annual_turnover=6.0,
            cost_per_turnover_bp=8.0,
            borrow_funding_annual_bp=-20.0,
        ),
        SleeveSpec(
            name="ts_trend",
            category="momentum",
            venue="binance",
            max_weight=0.50,
            annual_turnover=14.0,
            cost_per_turnover_bp=9.0,
            borrow_funding_annual_bp=15.0,
        ),
        SleeveSpec(
            name="stat_arb_pca",
            category="stat_arb",
            venue="binance",
            max_weight=0.50,
            annual_turnover=24.0,
            cost_per_turnover_bp=7.5,
            borrow_funding_annual_bp=25.0,
        ),
        SleeveSpec(
            name="liq_cascade_tail",
            category="tail_hedge",
            venue="hyperliquid",
            max_weight=0.45,
            annual_turnover=8.0,
            cost_per_turnover_bp=10.0,
            borrow_funding_annual_bp=10.0,
        ),
        SleeveSpec(
            name="noisy_beta_drag",
            category="carry",
            venue="okx",
            max_weight=0.40,
            annual_turnover=45.0,
            cost_per_turnover_bp=15.0,
            borrow_funding_annual_bp=150.0,
        ),
    ]
    return returns_mat, specs


# ---------------------------------------------------------------------------
# 1. Exact Meucci (2009) ENB Mathematical Identities
# ---------------------------------------------------------------------------


def test_meucci_enb_exact_identities():
    """Concentrated single-sleeve gives ENB == 1.0; equal-vol equal-weight N sleeves gives ENB == N."""
    for n in (2, 4, 6, 10):
        cov_iso = 0.04 * np.eye(n, dtype=np.float64)

        # Concentrated single-sleeve portfolio -> ENB == 1.0 exactly
        for i in range(n):
            w_single = np.zeros(n, dtype=np.float64)
            w_single[i] = 1.0
            enb_single = compute_meucci_enb(w_single, cov_iso)
            assert math.isclose(enb_single, 1.0, rel_tol=0.0, abs_tol=1e-12), (
                f"Single sleeve {i}/{n} expected ENB=1.0, got {enb_single}"
            )

        # Uncorrelated equal-vol equal-weight N sleeves -> ENB == N exactly
        w_eq = np.full(n, 1.0 / float(n), dtype=np.float64)
        enb_eq = compute_meucci_enb(w_eq, cov_iso)
        assert math.isclose(enb_eq, float(n), rel_tol=0.0, abs_tol=1e-12), (
            f"Equal-weight N={n} expected ENB={n}, got {enb_eq}"
        )

        # Positive scale invariance: ENB(c * w, cov) == ENB(w, cov)
        enb_scaled = compute_meucci_enb(2.75 * w_eq, cov_iso)
        assert math.isclose(enb_scaled, float(n), rel_tol=0.0, abs_tol=1e-12)

    # Heterogeneous diagonal vols with inverse-vol weighting -> equal PC risk shares -> ENB == N
    vols = np.array([0.05, 0.10, 0.20, 0.40, 0.80], dtype=np.float64)
    cov_het = np.diag(vols * vols)
    w_ivp = (1.0 / vols) / float(np.sum(1.0 / vols))
    p_shares = compute_meucci_risk_contributions(w_ivp, cov_het)
    np.testing.assert_allclose(p_shares, np.full(5, 0.2), atol=1e-12)
    assert math.isclose(compute_meucci_enb(w_ivp, cov_het), 5.0, abs_tol=1e-12)


def test_meucci_enb_correlation_collapse_and_validation():
    """Perfectly correlated equal-vol sleeves collapse equal-weight ENB to 1.0; invalid inputs raise."""
    n = 5
    # Equicorrelated rho = 0.999 -> equal-weight aligns purely with PC1 (market mode) -> ENB == 1.0
    cov_corr = 0.01 * (0.001 * np.eye(n) + 0.999 * np.ones((n, n)))
    w_eq = np.full(n, 1.0 / n)
    enb_corr = compute_meucci_enb(w_eq, cov_corr)
    assert math.isclose(enb_corr, 1.0, abs_tol=1e-10)

    # General positive-definite covariance stays strictly inside [1.0, N]
    rng = np.random.default_rng(77)
    a = rng.normal(0.0, 0.1, size=(n, n))
    cov_pd = a @ a.T + 0.01 * np.eye(n)
    enb_pd = compute_meucci_enb(w_eq, cov_pd)
    assert 1.0 <= enb_pd <= float(n)

    # Non-PSD covariance must raise ValueError
    bad_cov = np.array([[1.0, 2.0], [2.0, 1.0]], dtype=np.float64)
    with pytest.raises(ValueError, match="positive semi-definite"):
        compute_meucci_enb([0.5, 0.5], bad_cov)

    # NaN weights must raise ValueError
    with pytest.raises(ValueError, match="NaN"):
        compute_meucci_enb([0.5, float("nan")], np.eye(2))


# ---------------------------------------------------------------------------
# 2. Exact Deb et al. (2002) Non-Dominated Sorting, Crowding & Pareto Optimality
# ---------------------------------------------------------------------------


def test_fast_non_dominated_sort_and_crowding_distance_exact():
    """Verify exact multi-front sorting and crowding distance against hand-computed reference."""
    # Minimization objectives (2D):
    # Front 0: idx 0 (1, 5), idx 1 (2, 3), idx 2 (4, 1)
    # Front 1: idx 3 (3, 4), idx 4 (5, 2)
    # Front 2: idx 5 (6, 6)
    objs = np.array(
        [
            [1.0, 5.0],
            [2.0, 3.0],
            [4.0, 1.0],
            [3.0, 4.0],
            [5.0, 2.0],
            [6.0, 6.0],
        ],
        dtype=np.float64,
    )
    fronts = fast_non_dominated_sort(objs)
    assert fronts == [[0, 1, 2], [3, 4], [5]]

    # Crowding distance on Front 0:
    # Endpoints (idx 0 and idx 2) -> +inf
    # Interior idx 1: (4-1)/(4-1) + (5-1)/(5-1) = 1.0 + 1.0 = 2.0
    cd0 = crowding_distance(objs[fronts[0]])
    assert math.isinf(cd0[0]) and math.isinf(cd0[2])
    assert math.isclose(cd0[1], 2.0, abs_tol=1e-12)

    # Verify maximize flag works identically to negating maximized columns
    raw_mixed = np.array(
        [
            [3.0, 0.10],  # high Sharpe, moderate risk (F0)
            [1.5, 0.02],  # moderate Sharpe, low risk (F0)
            [2.0, 0.15],  # dominated by idx 0 (F1)
        ],
        dtype=np.float64,
    )
    assert fast_non_dominated_sort(raw_mixed, maximize=(True, False)) == [[0, 1], [2]]


def test_pareto_front_zero_dominance_against_population_and_uniform_1_over_n():
    """ZERO solutions in pareto_front may be dominated by any frontier peer, population member, or 1/N."""
    returns_mat, specs = _make_apex_multi_sleeve_world(n_obs=360, seed=101)
    cfg = ParetoConfig(
        population_size=64,
        n_generations=45,
        seed=42,
        max_gross_weight=1.0,
        max_sleeve_weight=0.60,
    )
    res = optimize_pareto_frontier(returns_mat, specs, config=cfg)

    assert isinstance(res, ParetoFrontierResult)
    assert len(res.pareto_front) >= 6

    ew_obj = res.equal_weight_benchmark.minimization_objectives
    all_pop_objs = [c.minimization_objectives for c in res.population]

    for i, cand in enumerate(res.pareto_front):
        c_obj = cand.minimization_objectives
        assert cand.pareto_rank == 0

        # 1. Not dominated by ANY other candidate on the Pareto front
        for j, peer in enumerate(res.pareto_front):
            if i == j:
                continue
            assert not _dominates(peer.minimization_objectives, c_obj), (
                f"Pareto front solution {i} dominated by peer {j}: {peer.minimization_objectives} vs {c_obj}"
            )

        # 2. Not dominated by ANY candidate in the entire final population
        for p_idx, p_obj in enumerate(all_pop_objs):
            assert not _dominates(p_obj, c_obj), (
                f"Pareto front solution {i} dominated by population member {p_idx}"
            )

        # 3. Not dominated by uniform 1/N benchmark
        assert not _dominates(ew_obj, c_obj), (
            f"Pareto front solution {i} dominated by uniform 1/N benchmark: {ew_obj} vs {c_obj}"
        )

    # Also verify zero near-duplicate weight clones on the Pareto front
    for i in range(len(res.pareto_front)):
        wi = np.asarray(res.pareto_front[i].weights_vector)
        for j in range(i + 1, len(res.pareto_front)):
            wj = np.asarray(res.pareto_front[j].weights_vector)
            assert float(np.sum(np.abs(wi - wj))) > 1e-9


# ---------------------------------------------------------------------------
# 3. Hard Institutional Constraints Enforcement (<= 1e-10 on EVERY Solution)
# ---------------------------------------------------------------------------


def test_hard_constraints_enforced_to_1e_10_including_category_and_venue_caps():
    """Every Pareto solution must satisfy non-negativity, sleeve, gross, category, and venue caps to 1e-10."""
    returns_mat, specs = _make_apex_multi_sleeve_world(n_obs=300, seed=202)
    cfg = ParetoConfig(
        population_size=56,
        n_generations=35,
        seed=99,
        max_gross_weight=0.95,
        max_sleeve_weight=0.35,
        category_caps={"momentum": 0.45, "carry": 0.40, "tail_hedge": 0.30},
        venue_caps={"hyperliquid": 0.55, "binance": 0.50, "okx": 0.15},
    )
    res = optimize_pareto_frontier(returns_mat, specs, config=cfg)

    assert res.constraint_audit["all_feasible"] is True
    assert res.constraint_audit["max_violation"] <= 1e-10

    tol = 1e-10
    for cand in list(res.pareto_front) + list(res.population):
        w = np.asarray(cand.weights_vector, dtype=np.float64)
        # Non-negativity & per-sleeve bounds
        assert float(np.min(w)) >= -tol
        for idx, spec in enumerate(specs):
            eff_cap = min(cfg.max_sleeve_weight, spec.max_weight)
            assert w[idx] <= eff_cap + tol, f"{spec.name}: {w[idx]} > {eff_cap}"
            assert w[idx] >= spec.min_weight - tol

        # Gross cap
        assert float(np.sum(w)) <= cfg.max_gross_weight + tol

        # Category caps
        for cat, cap in cfg.category_caps.items():
            cat_sum = sum(w[i] for i, s in enumerate(specs) if s.category == cat)
            assert cat_sum <= cap + tol, f"category {cat}: {cat_sum} > {cap}"

        # Venue caps
        for venue, cap in cfg.venue_caps.items():
            venue_sum = sum(w[i] for i, s in enumerate(specs) if s.venue == venue)
            assert venue_sum <= cap + tol, f"venue {venue}: {venue_sum} > {cap}"


def test_tight_caps_sum_below_target_gross_handled_gracefully():
    """When sum of caps < 1.0, exact projection clamps gross cleanly without violation."""
    specs = [
        SleeveSpec("s0", max_weight=0.25),
        SleeveSpec("s1", max_weight=0.25),
        SleeveSpec("s2", max_weight=0.20),
    ]
    cfg = ParetoConfig(max_gross_weight=1.0, max_sleeve_weight=0.25)
    w_proj = project_feasible_weights([0.8, 0.5, 0.4], specs, cfg)
    np.testing.assert_allclose(w_proj, [0.25, 0.25, 0.20], atol=1e-12)
    assert float(np.sum(w_proj)) <= 0.70 + 1e-12


# ---------------------------------------------------------------------------
# 4. Exact Seeded Bit-for-Bit Reproducibility
# ---------------------------------------------------------------------------


def test_exact_bit_for_bit_reproducibility_with_same_seed():
    """Two runs with the same seed must produce bit-for-bit identical frontiers and knee weights."""
    returns_mat, specs = _make_apex_multi_sleeve_world(n_obs=260, seed=303)
    cfg = ParetoConfig(
        population_size=48,
        n_generations=30,
        seed=20260420,
        max_gross_weight=1.0,
        max_sleeve_weight=0.55,
    )
    res1 = optimize_pareto_frontier(returns_mat, specs, config=cfg)
    res2 = optimize_pareto_frontier(returns_mat, specs, config=cfg)

    assert len(res1.pareto_front) == len(res2.pareto_front)
    assert res1.knee_portfolio.weights_vector == res2.knee_portfolio.weights_vector
    assert res1.knee_portfolio.minimization_objectives == res2.knee_portfolio.minimization_objectives
    assert res1.max_sharpe_portfolio.weights_vector == res2.max_sharpe_portfolio.weights_vector
    assert res1.min_cvar_portfolio.weights_vector == res2.min_cvar_portfolio.weights_vector
    assert res1.max_enb_portfolio.weights_vector == res2.max_enb_portfolio.weights_vector

    for c1, c2 in zip(res1.pareto_front, res2.pareto_front):
        assert c1.weights_vector == c2.weights_vector
        assert c1.minimization_objectives == c2.minimization_objectives

    assert json.dumps(res1.to_dict(), allow_nan=False, sort_keys=True) == json.dumps(
        res2.to_dict(), allow_nan=False, sort_keys=True
    )


# ---------------------------------------------------------------------------
# 5. Knee Portfolio Advantage, Regime Selector & Turnover Cost Responsiveness
# ---------------------------------------------------------------------------


def test_knee_beats_max_sharpe_on_cvar_and_enb_and_beats_equal_weight_on_sharpe():
    """Knee achieves strictly better tail CVaR & ENB than brittle Max-Sharpe corner, and beats 1/N on Net Sharpe."""
    returns_mat, specs = _make_apex_multi_sleeve_world(n_obs=420, seed=20261122)
    cfg = ParetoConfig(
        population_size=72,
        n_generations=55,
        seed=42,
        max_gross_weight=1.0,
        max_sleeve_weight=0.70,
    )
    res = optimize_pareto_frontier(returns_mat, specs, config=cfg)

    knee = res.knee_portfolio
    max_sr = res.max_sharpe_portfolio
    ew = res.equal_weight_benchmark
    min_cvar = res.min_cvar_portfolio
    max_enb = res.max_enb_portfolio

    # Core institutional Pareto geometry invariants
    assert knee.tail_cvar_99 < max_sr.tail_cvar_99, (
        f"Expected knee CVaR ({knee.tail_cvar_99:.5f}) < max-Sharpe CVaR ({max_sr.tail_cvar_99:.5f})"
    )
    assert knee.tail_risk_score < max_sr.tail_risk_score
    assert knee.enb > max_sr.enb, (
        f"Expected knee ENB ({knee.enb:.4f}) > max-Sharpe ENB ({max_sr.enb:.4f})"
    )
    assert knee.net_sharpe > ew.net_sharpe, (
        f"Expected knee Net Sharpe ({knee.net_sharpe:.4f}) > Equal-Weight ({ew.net_sharpe:.4f})"
    )

    # Corner portfolio optimality checks over the entire Pareto front
    for c in res.pareto_front:
        assert max_sr.net_sharpe >= c.net_sharpe - 1e-12
        assert min_cvar.tail_cvar_99 <= c.tail_cvar_99 + 1e-12
        assert max_enb.enb >= c.enb - 1e-12
        assert res.min_turnover_portfolio.turnover_drag_bp <= c.turnover_drag_bp + 1e-12

    # Standalone select_knee_portfolio matches result.knee_portfolio identically
    assert select_knee_portfolio(res.pareto_front) == knee

    # Regime-conditioned frontier selector invariants
    calm = select_regime_portfolio(res, REGIME_CALM_CARRY)
    trend = select_regime_portfolio(res, REGIME_TRENDING)
    stress = select_regime_portfolio(res, REGIME_STRESS_DEFENSIVE)

    assert calm in res.pareto_front
    assert trend in res.pareto_front
    assert stress in res.pareto_front
    assert stress.tail_risk_score < trend.tail_risk_score, (
        f"STRESS_DEFENSIVE tail risk ({stress.tail_risk_score:.5f}) must be < TRENDING ({trend.tail_risk_score:.5f})"
    )
    assert trend.net_sharpe > stress.net_sharpe, (
        f"TRENDING Net Sharpe ({trend.net_sharpe:.4f}) must exceed STRESS_DEFENSIVE ({stress.net_sharpe:.4f})"
    )

    with pytest.raises(ValueError, match="Unknown regime"):
        select_regime_portfolio(res, "NON_EXISTENT_REGIME")


def test_turnover_and_prev_weights_cost_drag_accounting():
    """Verify exact turnover + borrow drag arithmetic and rebalance cost impact of prev_weights."""
    returns_mat, specs = _make_apex_multi_sleeve_world(n_obs=180, seed=55)
    w = np.array([0.20, 0.25, 0.20, 0.15, 0.15, 0.05], dtype=np.float64)

    base = evaluate_portfolio_objectives(w, returns_mat, specs)
    expected_intrinsic = sum(w[i] * specs[i].annual_turnover * specs[i].cost_per_turnover_bp for i in range(6))
    expected_borrow = sum(w[i] * specs[i].borrow_funding_annual_bp for i in range(6))
    assert math.isclose(base["turnover_drag_bp"], expected_intrinsic, rel_tol=0.0, abs_tol=1e-10)
    assert math.isclose(base["borrow_drag_bp"], expected_borrow, rel_tol=0.0, abs_tol=1e-10)

    # Supplying identical prev_weights adds zero rebalance drag
    same_prev = evaluate_portfolio_objectives(w, returns_mat, specs, prev_weights=w)
    assert math.isclose(same_prev["turnover_drag_bp"], base["turnover_drag_bp"], abs_tol=1e-12)
    assert math.isclose(same_prev["net_sharpe"], base["net_sharpe"], abs_tol=1e-12)

    # Supplying distant prev_weights strictly increases turnover_drag_bp and reduces net_sharpe
    far_prev = np.array([0.0, 0.0, 0.0, 0.0, 0.0, 1.0], dtype=np.float64)
    shifted = evaluate_portfolio_objectives(w, returns_mat, specs, prev_weights=far_prev)
    assert shifted["turnover_drag_bp"] > base["turnover_drag_bp"]
    assert shifted["net_sharpe"] < base["net_sharpe"]


# ---------------------------------------------------------------------------
# 6. MANDATORY GROUND_TRUTH.md §0.6 Causal Lookahead Shuffling Invariance Test
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("cutoff_t0", [40, 89, 110, 152, 200])
@pytest.mark.parametrize("rolling_window", [None, 80])
def test_mandatory_ground_truth_0_6_causal_lookahead_shuffling_invariance(
    cutoff_t0: int,
    rolling_window: int | None,
):
    """GROUND_TRUTH.md §0.6 / §6.5: Scrambling ALL future rows > t0 changes NOTHING at <= t0 bit-for-bit."""
    returns_mat, specs = _make_apex_multi_sleeve_world(n_obs=240, seed=808)
    idx = pd.date_range("2025-01-01", periods=returns_mat.shape[0], freq="1D")
    df_orig = pd.DataFrame(returns_mat, index=idx, columns=[s.name for s in specs])

    # Severely corrupt & scramble EVERY row strictly after cutoff_t0
    rng_scramble = np.random.default_rng(9999 + cutoff_t0)
    corrupted_vals = returns_mat.copy()
    future_slice = corrupted_vals[cutoff_t0 + 1 :].copy()
    perm = rng_scramble.permutation(future_slice.shape[0])
    corrupted_vals[cutoff_t0 + 1 :] = -3.5 * future_slice[perm] + rng_scramble.normal(
        0.05, 0.12, size=future_slice.shape
    )
    df_corrupt = pd.DataFrame(corrupted_vals, index=idx, columns=[s.name for s in specs])

    fast_cfg = ParetoConfig(
        population_size=32,
        n_generations=18,
        seed=777,
        max_gross_weight=1.0,
        max_sleeve_weight=0.55,
    )

    res_orig = simulate_pareto_walkforward_causal(
        df_orig,
        specs,
        rebalance_every=21,
        min_train_bars=90,
        rolling_window=rolling_window,
        selector="knee",
        config=fast_cfg,
    )
    res_corrupt = simulate_pareto_walkforward_causal(
        df_corrupt,
        specs,
        rebalance_every=21,
        min_train_bars=90,
        rolling_window=rolling_window,
        selector="knee",
        config=fast_cfg,
    )

    # Bit-for-bit equality for EVERY bar <= cutoff_t0
    np.testing.assert_array_equal(
        np.asarray(res_orig["weights_history"])[: cutoff_t0 + 1],
        np.asarray(res_corrupt["weights_history"])[: cutoff_t0 + 1],
    )
    np.testing.assert_array_equal(
        np.asarray(res_orig["oos_returns"])[: cutoff_t0 + 1],
        np.asarray(res_corrupt["oos_returns"])[: cutoff_t0 + 1],
    )
    np.testing.assert_array_equal(
        np.asarray(res_orig["equity_curve"])[: cutoff_t0 + 1],
        np.asarray(res_corrupt["equity_curve"])[: cutoff_t0 + 1],
    )

    # Benchmarks must also be bit-for-bit identical through cutoff_t0
    for b_name in ("equal_weight", "max_sharpe", "min_cvar", "max_enb"):
        np.testing.assert_array_equal(
            np.asarray(res_orig["benchmarks"][b_name]["oos_returns"])[: cutoff_t0 + 1],
            np.asarray(res_corrupt["benchmarks"][b_name]["oos_returns"])[: cutoff_t0 + 1],
        )
        np.testing.assert_array_equal(
            np.asarray(res_orig["benchmarks"][b_name]["weights_history"])[: cutoff_t0 + 1],
            np.asarray(res_corrupt["benchmarks"][b_name]["weights_history"])[: cutoff_t0 + 1],
        )

    # All rebalance decisions made at decision_index <= cutoff_t0 must match identically
    rebs_orig = [r for r in res_orig["rebalances"] if r["decision_index"] <= cutoff_t0]
    rebs_corrupt = [r for r in res_corrupt["rebalances"] if r["decision_index"] <= cutoff_t0]
    assert rebs_orig == rebs_corrupt


def test_walkforward_regime_adaptive_causality_and_input_equivalence():
    """Verify causal invariance in regime_adaptive mode and identical results for DataFrame/dict/ndarray."""
    returns_mat, specs = _make_apex_multi_sleeve_world(n_obs=210, seed=909)
    idx = pd.date_range("2025-01-01", periods=returns_mat.shape[0], freq="1D")
    # Pass columns in reversed order to prove name-based alignment works cleanly
    df_rev = pd.DataFrame(
        returns_mat[:, ::-1],
        index=idx,
        columns=[s.name for s in reversed(specs)],
    )
    dict_in = {specs[i].name: returns_mat[:, i].tolist() for i in range(len(specs))}

    fast_cfg = ParetoConfig(population_size=28, n_generations=15, seed=314, max_sleeve_weight=0.55)
    res_df = simulate_pareto_walkforward_causal(
        df_rev, specs, rebalance_every=21, min_train_bars=80, selector="regime_adaptive", config=fast_cfg
    )
    res_dict = simulate_pareto_walkforward_causal(
        dict_in, specs, rebalance_every=21, min_train_bars=80, selector="regime_adaptive", config=fast_cfg
    )
    res_arr = simulate_pareto_walkforward_causal(
        returns_mat, specs, rebalance_every=21, min_train_bars=80, selector="regime_adaptive", config=fast_cfg
    )

    np.testing.assert_array_equal(res_df["oos_returns"], res_dict["oos_returns"])
    np.testing.assert_array_equal(res_df["oos_returns"], res_arr["oos_returns"])
    np.testing.assert_array_equal(res_df["weights_history"], res_arr["weights_history"])

    # Verify strict causality in regime_adaptive mode at t0 = 122
    t0 = 122
    corrupt = returns_mat.copy()
    corrupt[t0 + 1 :] = -0.09
    res_corrupt = simulate_pareto_walkforward_causal(
        corrupt, specs, rebalance_every=21, min_train_bars=80, selector="regime_adaptive", config=fast_cfg
    )
    np.testing.assert_array_equal(
        np.asarray(res_arr["weights_history"])[: t0 + 1],
        np.asarray(res_corrupt["weights_history"])[: t0 + 1],
    )
    np.testing.assert_array_equal(
        np.asarray(res_arr["oos_returns"])[: t0 + 1],
        np.asarray(res_corrupt["oos_returns"])[: t0 + 1],
    )

    # Confirm out-of-sample comparison block exists and is finite
    _assert_json_safe(res_df)
    assert res_df["n_rebalances"] >= 5
    assert "comparison_vs_benchmarks" in res_df


def test_walkforward_oos_knee_vs_equal_weight_and_max_sharpe():
    """Out-of-sample walk-forward Knee beats 1/N on Net Sharpe and lowers tail CVaR/MaxDD vs Max-Sharpe corner."""
    returns_mat, specs = _make_apex_multi_sleeve_world(n_obs=420, seed=20261122)
    cfg = ParetoConfig(
        population_size=56,
        n_generations=35,
        seed=42,
        max_gross_weight=1.0,
        max_sleeve_weight=0.70,
    )
    wf = simulate_pareto_walkforward_causal(
        returns_mat,
        specs,
        rebalance_every=21,
        min_train_bars=120,
        selector="knee",
        config=cfg,
    )
    _assert_json_safe(wf)

    sel = wf["summary"]
    ew = wf["benchmarks"]["equal_weight"]["summary"]
    ms = wf["benchmarks"]["max_sharpe"]["summary"]

    assert sel["n_active_oos_bars"] == 300 if "n_active_oos_bars" in sel else sel["n_active_bars"] == 300
    assert sel["net_sharpe"] > ew["net_sharpe"], (
        f"OOS Knee Sharpe ({sel['net_sharpe']:.3f}) should beat 1/N ({ew['net_sharpe']:.3f})"
    )
    assert sel["tail_cvar_99"] < ms["tail_cvar_99"], (
        f"OOS Knee CVaR99 ({sel['tail_cvar_99']:.5f}) should beat Max-Sharpe ({ms['tail_cvar_99']:.5f})"
    )
    assert sel["mean_enb"] > ms["mean_enb"], (
        f"OOS Knee ENB ({sel['mean_enb']:.3f}) should beat Max-Sharpe ({ms['mean_enb']:.3f})"
    )


# ---------------------------------------------------------------------------
# 7. Strict JSON Serialization (allow_nan=False) & AST Zero-I/O Purity Audit
# ---------------------------------------------------------------------------


def test_strict_json_serialization_all_public_outputs():
    """Every public API payload must serialize under strict json.dumps(..., allow_nan=False)."""
    returns_mat, specs = _make_apex_multi_sleeve_world(n_obs=160, seed=404)
    cfg = ParetoConfig(population_size=36, n_generations=20, seed=11, max_sleeve_weight=0.50)

    eval_out = evaluate_portfolio_objectives([1.0 / 6.0] * 6, returns_mat, specs, config=cfg)
    _assert_json_safe(eval_out)

    res = optimize_pareto_frontier(returns_mat, specs, config=cfg)
    _assert_json_safe(res.to_dict())
    _assert_json_safe(res.terminal_payload)
    assert res.terminal_payload["engine"] == "apex_pareto_nsga2_v1"
    assert len(res.terminal_payload["frontier_points"]) == len(res.pareto_front)
    assert set(res.terminal_payload["regime_selections"].keys()) == {
        REGIME_CALM_CARRY,
        REGIME_TRENDING,
        REGIME_STRESS_DEFENSIVE,
    }

    wf = simulate_pareto_walkforward_causal(
        returns_mat, specs, rebalance_every=21, min_train_bars=80, config=cfg
    )
    _assert_json_safe(wf)


def test_ast_zero_network_signing_io_purity_audit():
    """AST audit proving apex/fund/pareto_capital_allocator.py is strictly pure stdlib + numpy only."""
    module_path = Path(pca.__file__).resolve()
    source = module_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(module_path))

    allowed_root_imports = {"__future__", "collections", "dataclasses", "math", "typing", "numpy"}
    forbidden_imports = {
        "os",
        "sys",
        "pathlib",
        "shutil",
        "subprocess",
        "socket",
        "ssl",
        "http",
        "urllib",
        "requests",
        "httpx",
        "aiohttp",
        "websockets",
        "ccxt",
        "web3",
        "eth_account",
        "time",
        "datetime",
        "scipy",
        "pandas",
        "sqlite3",
        "pickle",
        "tempfile",
    }
    forbidden_calls = {"open", "eval", "exec", "__import__", "compile", "input"}

    imported_roots = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                imported_roots.add(root)
                assert root not in forbidden_imports, f"Forbidden import detected: {alias.name}"
                assert root in allowed_root_imports, f"Unexpected non-pure import: {alias.name}"
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "Relative imports not expected in pure standalone allocator"
            root = (node.module or "").split(".")[0]
            imported_roots.add(root)
            assert root not in forbidden_imports, f"Forbidden import-from detected: {node.module}"
            assert root in allowed_root_imports, f"Unexpected non-pure import-from: {node.module}"
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                assert node.func.id not in forbidden_calls, f"Forbidden builtin call: {node.func.id}"
            elif isinstance(node.func, ast.Attribute):
                assert node.func.attr not in {
                    "read_text",
                    "write_text",
                    "read_bytes",
                    "write_bytes",
                    "system",
                    "popen",
                    "urlopen",
                }, f"Forbidden I/O method call: .{node.func.attr}"

    assert "numpy" in imported_roots
