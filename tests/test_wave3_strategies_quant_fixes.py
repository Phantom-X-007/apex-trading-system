"""Regression suite verifying all 8 Wave 3 strategy, microstructure & allocator audit fixes.

Covers Codex GPT-6.2 Wave 3 Audit (`docs/audit/CODEX_GPT62_WAVE3_AUDIT_2026-11-22.md`) probes:
  - W3-01 (MEDIUM): Leverage-loop incremental carry & NPV vs unlevered collateral benchmark.
  - W3-02 (HIGH):   Gate 5 mandatory gas-stress multiple evaluated even on sparse caller grids.
  - W3-03 (HIGH):   Weekend-fade extractor respects GROUND_TRUTH.md §2 open-labelled bar availability.
  - W3-09 (MEDIUM): Dynamic-rebalance backtest includes settled funding in post-bar equity drift.
  - W3-10 (HIGH):   Hawkes causal stream infers n_dims strictly from past events (<= t_eval).
  - W3-11 (HIGH):   Pareto allocator solves overlapping caps + min_gross_weight & audits lower floor.
  - W3-12 (HIGH):   Flashloan stream separates entry cashflow from horizon carry & avoids 90x RoMC inflation.
  - W3-13 (MEDIUM): Weekend-fade daily_volume_usd sums exact 24 elapsed hours across 1h/4h bars.
"""
from __future__ import annotations

import json
import math

import numpy as np
import pandas as pd
import pytest

from apex.fund.dynamic_rebalance_qp import (
    AlphaPredictorSpec,
    simulate_gp_vs_naive_causal,
)
from apex.fund.pareto_capital_allocator import (
    ParetoConfig,
    SleeveSpec,
    _build_constraint_context,
    _compute_constraint_audit,
    optimize_pareto_frontier,
    project_feasible_weights,
)
from apex.micro.hawkes_contagion_engine import (
    PointEvent,
    evaluate_contagion_stream_causal,
)
from apex.strategies.flashloan_master_engine import (
    FlashloanStreamEvent,
    evaluate_atomic_refi_and_loop,
    simulate_flashloan_stream_causal,
)
from apex.strategies.flashloan_safety_verifier import (
    GATE_BLOCK,
    GATE_WARN,
    FlashloanBundleSpec,
    VerifierPolicy,
    gate_5_gas_and_blob_stress,
)
from apex.strategies.legacy_upgrade_synergies import (
    extract_weekend_fade_events_causal,
)


# ---------------------------------------------------------------------------
# W3-01: Incremental leverage-loop economics vs unlevered collateral benchmark
# ---------------------------------------------------------------------------


def test_w3_01_leverage_loop_construct_rejects_negative_incremental_carry() -> None:
    """W3-01: 2x loop at 10% yield & 15% debt APR (-500 bp incremental carry) MUST be rejected."""
    r = evaluate_atomic_refi_and_loop(
        operation="leverage_loop_construct",
        equity_usd=100_000.0,
        target_leverage=2.0,
        collateral_yield_apr=0.10,
        target_borrow_apr=0.15,
        cost_of_capital_apr=0.0,
    )
    unlevered_npv = 100_000.0 * 0.10 * r.holding_horizon_days / 365.0

    assert r.executable is False
    assert r.reject_reason == "non_positive_incremental_carry"
    assert math.isclose(r.incremental_carry_bp, -500.0, rel_tol=1e-12)
    assert math.isclose(r.annual_savings_bp, -500.0, rel_tol=1e-12)
    assert r.incremental_npv_usd < 0.0
    assert math.isclose(r.holding_horizon_npv_usd, r.incremental_npv_usd, rel_tol=1e-12)
    assert math.isclose(r.unlevered_benchmark_npv_usd, unlevered_npv, rel_tol=1e-12)
    assert r.annualized_romc < 0.0
    assert math.isinf(r.breakeven_days)
    json.dumps(r.to_dict(), allow_nan=False)

    # Positive spread too small to clear one-off flash/gas/slippage costs -> rejected on incremental NPV
    r_tiny = evaluate_atomic_refi_and_loop(
        operation="leverage_loop_construct",
        equity_usd=100_000.0,
        target_leverage=2.0,
        collateral_yield_apr=0.1001,
        target_borrow_apr=0.1000,
        holding_horizon_days=90.0,
        cost_of_capital_apr=0.0,
    )
    assert r_tiny.executable is False
    assert r_tiny.incremental_carry_bp > 0.0
    assert r_tiny.incremental_npv_usd < 0.0
    assert r_tiny.reject_reason == "negative_incremental_loop_npv_over_horizon"

    # Genuinely positive incremental spread (+600 bp/x at 3x -> +1200 bp) clears costs and passes
    r_good = evaluate_atomic_refi_and_loop(
        operation="leverage_loop_construct",
        equity_usd=100_000.0,
        target_leverage=3.0,
        collateral_yield_apr=0.12,
        target_borrow_apr=0.06,
        holding_horizon_days=90.0,
        cost_of_capital_apr=0.0,
    )
    assert r_good.executable is True
    assert math.isclose(r_good.incremental_carry_bp, 1_200.0, rel_tol=1e-12)
    expected_inc_npv = (200_000.0 * 0.06 * 90.0 / 365.0) - r_good.one_tx_cost_usd
    assert math.isclose(r_good.incremental_npv_usd, expected_inc_npv, rel_tol=1e-12)
    assert math.isclose(r_good.holding_horizon_npv_usd, expected_inc_npv, rel_tol=1e-12)


# ---------------------------------------------------------------------------
# W3-02: Gate 5 mandatory gas-stress multiple enforced on sparse grids
# ---------------------------------------------------------------------------


def test_w3_02_gate5_evaluates_required_gas_stress_multiple_on_sparse_grid() -> None:
    """W3-02: Sparse (2x, 10x) grid MUST still evaluate required 5x stress and BLOCK when 5x is negative."""
    spec = FlashloanBundleSpec(
        "research",
        "ethereum",
        "arb",
        "balancer_v3",
        "USDC",
        10_000.0,
        "private_bundle",
        expected_end_notional_usd=10_040.0,
        base_gas_usd=10.0,
    )
    sparse = gate_5_gas_and_blob_stress(spec, VerifierPolicy(gas_stress_multipliers=(2.0, 10.0)))
    dense = gate_5_gas_and_blob_stress(spec)

    assert dense.status == GATE_BLOCK
    assert sparse.status == GATE_BLOCK
    assert "GAS_SURGE_5X_NEGATIVE" in sparse.blocker_codes
    assert 5.0 in sparse.metrics["evaluated_multipliers"]
    by_mult = {s["multiplier"]: s for s in sparse.metrics["stress_scenarios"]}
    assert math.isclose(by_mult[5.0]["net_profit_usd"], -10.0, abs_tol=1e-12)

    # Custom required multiple (3x -> +$10 profitable, 10x -> safe $0 private revert) yields WARN cleanly
    warn_3x = gate_5_gas_and_blob_stress(
        spec, VerifierPolicy(gas_stress_multipliers=(2.0, 10.0), required_positive_gas_mult=3.0)
    )
    assert warn_3x.status == GATE_WARN
    assert 3.0 in warn_3x.metrics["evaluated_multipliers"]
    assert "GAS_SURGE_10X_SAFE_REVERT_ONLY" in warn_3x.warning_codes


# ---------------------------------------------------------------------------
# W3-03: Weekend-fade extractor open-labelled candle causal availability
# ---------------------------------------------------------------------------


def test_w3_03_weekend_fade_open_labelled_candle_zero_lookahead() -> None:
    """W3-03: Mutating the Sunday 20:00 open-labelled 4h candle MUST cause 0.0 change to the Sun 20:00 signal."""
    idx = pd.date_range("2026-01-01", "2026-01-05 04:00", freq="4h")
    df = pd.DataFrame({"close": 100.0, "volume": 1_000.0}, index=idx)

    a = extract_weekend_fade_events_causal({"X": df}).iloc[0]
    assert a.entry_time == pd.Timestamp("2026-01-04 20:00:00")
    assert a.exit_time == pd.Timestamp("2026-01-05 04:00:00")

    # Mutate the candle that OPENS at Sunday 20:00 (closes Monday 00:00 — strictly future at entry!)
    df_mut = df.copy()
    df_mut.loc[a.entry_time, "close"] = 110.0
    df_mut.loc[a.entry_time, "volume"] = 500_000.0
    b = extract_weekend_fade_events_causal({"X": df_mut}).iloc[0]

    assert a.weekend_move == 0.0
    assert b.weekend_move == 0.0
    assert b.daily_volume_usd == a.daily_volume_usd
    assert b.realized_vol == a.realized_vol
    assert b.vol_regime_z == a.vol_regime_z

    # Conversely, mutating the ALREADY-CLOSED [Sun 16:00, Sun 20:00) candle updates the Sun 20:00 signal
    df_closed = df.copy()
    df_closed.loc[pd.Timestamp("2026-01-04 16:00:00"), "close"] = 110.0
    df_closed.loc[pd.Timestamp("2026-01-05 00:00:00"), "close"] = 104.5
    c = extract_weekend_fade_events_causal({"X": df_closed}).iloc[0]
    assert math.isclose(c.weekend_move, 0.10, rel_tol=1e-12)
    assert math.isclose(c.fade_return, 104.5 / 110.0 - 1.0, rel_tol=1e-12)


# ---------------------------------------------------------------------------
# W3-09: Dynamic-rebalance backtest funding-adjusted equity drift
# ---------------------------------------------------------------------------


def test_w3_09_dynamic_rebalance_includes_settled_funding_in_equity_drift() -> None:
    """W3-09: Settled funding debits/credits adjust post-bar equity denominator for drifted weights."""
    r = simulate_gp_vs_naive_causal(
        np.zeros((5, 2)),
        np.tile([0.02, -0.02], (5, 1)),
        [AlphaPredictorSpec("carry", 10.0)],
        cov_matrix=np.eye(2) * 0.001,
        funding_rates=np.tile([0.01, 0.0], (5, 1)),
    )
    w_before = np.asarray(r.naive_weights_history[0])
    w_target = np.asarray(r.naive_weights_history[1])
    reference = float(np.abs(w_target - w_before / (1.0 + r.naive_gross_returns[1])).sum())

    assert r.naive_gross_returns[1] < 0.0
    assert reference > 0.0
    assert math.isclose(r.naive_turnovers[1], reference, rel_tol=1e-12, abs_tol=1e-15)
    assert r.gp_turnovers[1] > 0.0

    # Symmetric check for a funding credit (negative funding on long -> equity expands, weights shrink)
    r_credit = simulate_gp_vs_naive_causal(
        np.zeros((5, 2)),
        np.tile([0.02, -0.02], (5, 1)),
        [AlphaPredictorSpec("carry", 10.0)],
        cov_matrix=np.eye(2) * 0.001,
        funding_rates=np.tile([-0.01, 0.0], (5, 1)),
    )
    wb_c = np.asarray(r_credit.naive_weights_history[0])
    wt_c = np.asarray(r_credit.naive_weights_history[1])
    ref_c = float(np.abs(wt_c - wb_c / (1.0 + r_credit.naive_gross_returns[1])).sum())
    assert r_credit.naive_gross_returns[1] > 0.0
    assert math.isclose(r_credit.naive_turnovers[1], ref_c, rel_tol=1e-12, abs_tol=1e-15)


# ---------------------------------------------------------------------------
# W3-10: Hawkes causal stream prefix invariance for inferred n_dims
# ---------------------------------------------------------------------------


def test_w3_10_hawkes_stream_never_infers_n_dims_from_future_events() -> None:
    """W3-10: Adding a new dimension at t=11 MUST cause ZERO change to the fitted state at t=10."""
    past = [PointEvent(float(t), 0) for t in (0, 1, 2, 4, 6, 8)]
    kwargs = dict(window_s=20.0, min_events=4, eval_timestamps=[10.0], beta_init=1.0)
    a, alerts_a = evaluate_contagion_stream_causal(past, **kwargs)
    b, alerts_b = evaluate_contagion_stream_causal(past + [PointEvent(11.0, 1)], **kwargs)

    assert len(a) == 1 and len(b) == 1
    assert a[0].to_dict()["params"]["n_dims"] == 1
    assert b[0].to_dict()["params"]["n_dims"] == 1
    assert a == b
    assert alerts_a == alerts_b

    # Multi-step causal expansion: t=10 stays 1D, t=12 expands to 2D, and future dim=2 at t=15 leaves <=12 identical
    stream_2d = past + [PointEvent(11.0, 1)]
    stream_3d = stream_2d + [PointEvent(15.0, 2)]
    s2, al2 = evaluate_contagion_stream_causal(
        stream_2d, window_s=20.0, min_events=4, eval_timestamps=[10.0, 12.0], beta_init=1.0
    )
    s3, al3 = evaluate_contagion_stream_causal(
        stream_3d, window_s=20.0, min_events=4, eval_timestamps=[10.0, 12.0], beta_init=1.0
    )
    assert s2[0].to_dict()["params"]["n_dims"] == 1
    assert s2[1].to_dict()["params"]["n_dims"] == 2
    assert s2[0] == a[0]
    assert s2 == s3
    assert al2 == al3


# ---------------------------------------------------------------------------
# W3-11: Pareto overlapping caps + min_gross_weight feasibility & audit
# ---------------------------------------------------------------------------


def test_w3_11_pareto_overlapping_caps_gross_floor_projection_and_audit() -> None:
    """W3-11: Projector finds feasible weights on overlapping caps + gross floor, and audit checks min_gross."""
    sleeves = [
        SleeveSpec("A", "x", "one"),
        SleeveSpec("B", "x", "two"),
        SleeveSpec("C", "y", "one"),
    ]
    cfg = ParetoConfig(
        population_size=4,
        n_generations=1,
        min_gross_weight=0.75,
        category_caps={"x": 0.4},
        venue_caps={"one": 0.4},
    )

    w = project_feasible_weights([0.35, 0.35, 0.35], sleeves, cfg)
    assert float(w.sum()) >= 0.75 - 1e-10
    assert float(w[0] + w[1]) <= 0.4 + 1e-10
    assert float(w[0] + w[2]) <= 0.4 + 1e-10
    assert float(np.min(w)) >= -1e-10
    assert float(np.max(w)) <= cfg.max_sleeve_weight + 1e-10
    # Exact Euclidean projection of [0.35, 0.35, 0.35] onto the intersection is [0.05, 0.35, 0.35]
    np.testing.assert_allclose(w, [0.05, 0.35, 0.35], atol=1e-9)

    returns = [
        [0.01, 0.02, -0.01],
        [-0.02, 0.01, 0.03],
        [0.03, -0.01, 0.01],
        [0.01, 0.01, -0.02],
    ]
    out = optimize_pareto_frontier(returns, sleeves, cfg)
    gross = [x.gross_weight for x in out.pareto_front]
    assert min(gross) >= 0.75 - 1e-10
    assert out.constraint_audit["all_feasible"] is True
    assert out.constraint_audit["max_min_gross_violation"] <= 1e-10
    assert out.constraint_audit["max_violation"] <= 1e-10

    # Constraint audit MUST flag all_feasible=False whenever sum(w) < min_gross_weight
    ctx = _build_constraint_context(tuple(sleeves), cfg)
    bad_audit = _compute_constraint_audit(np.array([[0.20, 0.20, 0.20]], dtype=np.float64), ctx, cfg)
    assert bad_audit["all_feasible"] is False
    assert math.isclose(bad_audit["max_min_gross_violation"], 0.15, abs_tol=1e-12)
    assert bad_audit["max_violation"] >= 0.15 - 1e-12

    # Genuinely infeasible min_gross_weight (> exact joint max 0.80 at [0, 0.4, 0.4]) must raise ValueError
    cfg_infeasible = ParetoConfig(
        population_size=4,
        n_generations=1,
        min_gross_weight=0.85,
        category_caps={"x": 0.4},
        venue_caps={"one": 0.4},
    )
    with pytest.raises(ValueError, match="Infeasible min_gross_weight"):
        project_feasible_weights([0.35, 0.35, 0.35], sleeves, cfg_infeasible)


# ---------------------------------------------------------------------------
# W3-12: Refinance/loop stream settlement separates cashflow & horizon carry
# ---------------------------------------------------------------------------


def test_w3_12_refinance_replay_no_instantaneous_horizon_npv_or_90x_romc() -> None:
    """W3-12: 90-day refi NEVER books 90d NPV on tick 0 or annualizes by 365/1 (90x inflation)."""
    offer = evaluate_atomic_refi_and_loop(holding_horizon_days=90.0)
    r_tick = simulate_flashloan_stream_causal([FlashloanStreamEvent(1_000, offer)])
    e0 = r_tick["events"][0]

    assert e0["status"] == "FILLED"
    assert offer.holding_horizon_npv_usd > 0.0
    # Entry tick realizes ONLY the one-off execution cashflow (-one_tx_cost_usd), NOT 90d future NPV
    assert math.isclose(e0["realized_net_pnl_usd"], -offer.one_tx_cost_usd, rel_tol=1e-12)
    assert math.isclose(e0["execution_cashflow_usd"], -offer.one_tx_cost_usd, rel_tol=1e-12)
    assert e0["accrued_carry_pnl_usd"] == 0.0
    assert math.isclose(e0["modeled_horizon_npv_usd"], offer.holding_horizon_npv_usd, rel_tol=1e-12)
    assert not math.isclose(e0["realized_net_pnl_usd"], offer.holding_horizon_npv_usd)

    # Expected RoMC matches horizon-aware ~22.16% (NOT 1,994.72%); realized RoMC is NOT 90x inflated
    assert math.isclose(r_tick["summary"]["expected_annualized_romc"], offer.annualized_romc, rel_tol=1e-9)
    assert math.isclose(r_tick["summary"]["modeled_horizon_annualized_romc"], offer.annualized_romc, rel_tol=1e-9)
    assert r_tick["summary"]["realized_annualized_romc"] < offer.annualized_romc

    # Over actual 45d and 90d elapsed time, carry accrues pro-rata and reaches exact ~22.16% RoMC at 90d
    day_ms = 86_400_000
    r_45d = simulate_flashloan_stream_causal(
        [FlashloanStreamEvent(1_000, offer)],
        replay_end_ts=1_000 + 45 * day_ms,
    )
    expected_full_carry = offer.holding_horizon_npv_usd + offer.one_tx_cost_usd
    assert math.isclose(r_45d["summary"]["realized_accrued_carry_usd"], 0.5 * expected_full_carry, rel_tol=1e-9)

    r_90d = simulate_flashloan_stream_causal(
        [FlashloanStreamEvent(1_000, offer)],
        replay_end_ts=1_000 + 90 * day_ms,
    )
    assert math.isclose(r_90d["summary"]["realized_net_pnl_usd"], offer.holding_horizon_npv_usd, rel_tol=1e-9)
    assert math.isclose(r_90d["summary"]["realized_annualized_romc"], offer.annualized_romc, rel_tol=1e-9)
    assert math.isclose(r_90d["summary"]["realized_annualized_romc"], 0.221635, abs_tol=1e-4)

    # Past 90d horizon (e.g. 120d), no extra phantom carry accrues beyond holding_horizon_days
    r_120d = simulate_flashloan_stream_causal(
        [FlashloanStreamEvent(1_000, offer)],
        replay_end_ts=1_000 + 120 * day_ms,
    )
    assert math.isclose(r_120d["summary"]["realized_accrued_carry_usd"], expected_full_carry, rel_tol=1e-9)

    # Non-gas one-off execution costs (flashloan fee + swap slippage) are NOT conflated with gas_paid_usd
    loop_offer = evaluate_atomic_refi_and_loop(
        operation="leverage_loop_construct",
        equity_usd=100_000.0,
        target_leverage=3.0,
        collateral_yield_apr=0.14,
        target_borrow_apr=0.05,
        swap_slippage_bp=5.0,
        gas_cost_usd=15.0,
        provider="aave_v3",
        holding_horizon_days=90.0,
    )
    assert loop_offer.executable is True
    r_loop = simulate_flashloan_stream_causal([FlashloanStreamEvent(1_000, loop_offer)])
    ev_loop = r_loop["events"][0]
    assert ev_loop["gas_paid_usd"] < loop_offer.one_tx_cost_usd
    assert math.isclose(ev_loop["gas_paid_usd"], loop_offer.gas_cost_usd, rel_tol=1e-12)
    assert ev_loop["non_gas_execution_cost_usd"] > 0.0
    assert math.isclose(
        ev_loop["gas_paid_usd"] + ev_loop["non_gas_execution_cost_usd"],
        loop_offer.one_tx_cost_usd,
        rel_tol=1e-12,
    )
    assert math.isclose(ev_loop["realized_net_pnl_usd"], -loop_offer.one_tx_cost_usd, rel_tol=1e-12)
    json.dumps(r_90d, allow_nan=False)
    json.dumps(r_loop, allow_nan=False)


# ---------------------------------------------------------------------------
# W3-13: Weekend-fade daily_volume_usd computed over exact 24 elapsed hours
# ---------------------------------------------------------------------------


def test_w3_13_weekend_fade_daily_volume_identical_across_bar_frequencies() -> None:
    """W3-13: Constant-flow 1h, 2h, and 4h resamplings MUST produce identical $2.4M trailing 24h volume."""
    values = []
    for freq in ("1h", "2h", "4h"):
        idx = pd.date_range("2026-01-01", "2026-01-05 04:00", freq=freq)
        hours = int(freq[:-1])
        df = pd.DataFrame({"close": 100.0, "volume": 1_000.0 * hours}, index=idx)
        ev = extract_weekend_fade_events_causal({"X": df}).iloc[0]
        values.append(float(ev.daily_volume_usd))

    assert values == [2_400_000.0, 2_400_000.0, 2_400_000.0]
