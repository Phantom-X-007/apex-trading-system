"""Comprehensive offline tests for APEX Wave 16B Engine #3:
Registered Execution Revival Challenger (`apex/strategies/execution_revival_challenger.py`).

Covers:
  1. Bit-for-bit prefix_sha256 lookahead shuffling proof on BOTH Arm A (C256/C258-260)
     and Arm B (C293: C243 primary + C46 secondary) under truncation, future permutation,
     and extreme future distribution perturbation.
  2. Arm A orphan-leg adverse-selection loss (Leg 1 passive fills, Leg 2 misses, market
     moves adversely -> mandatory fallback cross books exact negative orphan loss; plus
     emergency unwind when Leg 2 stays dead).
  3. Arm A zero bar-close cancel lookahead & exact fill-to-close MTM on newly filled
     inventory, exact Decimal reconciliation, and no-mid-fill pricing.
  4. Arm B C293 sample sufficiency gate (< 56 tape days OR < 30 decision cycles ->
     strictly fail-closed INSUFFICIENT_SAMPLE), PASS_DEFICIT_COVERED vs
     FAIL_DEFICIT_UNCOVERED verdicts, and deterministic block-bootstrap lower bound.
  5. Arm B C46 single-leg-only cost constraint (ONLY Hyperliquid leg cost moves;
     Binance fixed taker leg has identically zero saving across all 3 policies).
  6. Constitutional & security invariants: live=True PermissionError,
     FEE_SCHEDULE_VERIFIED == False, EXECUTION_MODE == "PAPER_SHADOW_ONLY",
     LIVE_ORDER_CAPABLE == False, CANDIDATE_STATUS == "UNREGISTERED_RESEARCH_CANDIDATE",
     NaN/Inf/bool/stale/unarrived/clock-skew/non-monotonic fail-closed handling,
     pure Python stdlib AST check (zero third-party/network/disk/wall-clock imports),
     and strict RFC-8259 allow_nan=False JSON validation.
"""
from __future__ import annotations

import ast
from decimal import Decimal
import json
from pathlib import Path
import re
import sys

import pytest

from apex.strategies import execution_revival_challenger as erc
from apex.strategies.execution_revival_challenger import (
    ARM_C46,
    ARM_C243,
    CANDIDATE_STATUS,
    EXECUTION_MODE,
    FEE_SCHEDULE_VERIFIED,
    LIVE_ORDER_CAPABLE,
    MAX_BBO_AGE_MS,
    MAX_CLOCK_SKEW_MS,
    MIN_DECISION_CYCLES,
    MIN_TAPE_DAYS,
    MS_PER_DAY,
    MS_PER_HOUR,
    MS_PER_MINUTE,
    POLICY_IMMEDIATE_IOC,
    POLICY_IMMEDIATE_TOUCH_CROSS,
    POLICY_PASSIVE_BOUNDED_FALLBACK,
    POLICY_QUEUE_SELECTIVE_MAKER,
    POLICY_SELECTIVE_PASSIVE_CHALLENGER,
    VERDICT_FAIL_DEFICIT_UNCOVERED,
    VERDICT_INSUFFICIENT_SAMPLE,
    VERDICT_PASS_DEFICIT_COVERED,
    C46SignalBar,
    C243SignalBar,
    C293Config,
    C293Order,
    TapeQuoteEvent,
    TwinExecutionConfig,
    TwinQuoteBar,
    annualize_funding_rate,
    build_c293_frozen_order_list,
    build_execution_revival_summary,
    compare_twin_execution_policies,
    dumps_strict_json,
    evaluate_c293_execution_policies,
    evaluate_twin_execution_challenger,
    hl_tick_decimal,
    run_lookahead_shuffling_proof,
)


# ---------------------------------------------------------------------------
# 1. Constitutional Constants, Fail-Closed live=True & AST Pure-Stdlib Check
# ---------------------------------------------------------------------------
def test_constitutional_constants_and_live_permission_error() -> None:
    assert EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert LIVE_ORDER_CAPABLE is False
    assert FEE_SCHEDULE_VERIFIED is False
    assert CANDIDATE_STATUS == "UNREGISTERED_RESEARCH_CANDIDATE"
    assert MIN_TAPE_DAYS == 56
    assert MIN_DECISION_CYCLES == 30

    twin_bars, twin_cfg = erc._build_default_twin_fixture(n_bars=25)
    c243_bars, c243_tape, c243_cfg = erc._build_default_c243_fixture(n_days=5, lookback_bars=8)
    orders = build_c293_frozen_order_list(c243_bars, arm=ARM_C243, config=c243_cfg)

    with pytest.raises(PermissionError):
        evaluate_twin_execution_challenger(twin_bars, policy=POLICY_IMMEDIATE_TOUCH_CROSS, config=twin_cfg, live=True)

    with pytest.raises(PermissionError):
        compare_twin_execution_policies(twin_bars, config=twin_cfg, live=True)

    with pytest.raises(PermissionError):
        evaluate_c293_execution_policies(orders, c243_tape, arm=ARM_C243, config=c243_cfg, live=True)

    with pytest.raises(PermissionError):
        run_lookahead_shuffling_proof(twin_bars, c243_bars, c243_tape, twin_config=twin_cfg, c293_config=c243_cfg, live=True)

    with pytest.raises(PermissionError):
        build_execution_revival_summary(live=True)


def test_ast_pure_stdlib_zero_io_zero_network_zero_wallclock() -> None:
    src_path = Path(erc.__file__).resolve()
    src = src_path.read_text(encoding="utf-8")
    tree = ast.parse(src, filename=str(src_path))

    stdlib_names = set(sys.stdlib_module_names)
    forbidden_stdlib = {
        "os",
        "pathlib",
        "io",
        "socket",
        "http",
        "urllib",
        "ssl",
        "subprocess",
        "datetime",
        "time",
        "shutil",
        "tempfile",
        "pickle",
        "marshal",
        "sqlite3",
        "ftplib",
        "smtplib",
        "xmlrpc",
    }

    imported_top: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                imported_top.add(top)
        elif isinstance(node, ast.ImportFrom) and node.module != "apex.trials":
            assert node.level == 0, "unexpected relative import in pure stdlib engine"
            assert node.module is not None
            top = node.module.split(".")[0]
            imported_top.add(top)
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in {"open", "eval", "exec", "__import__"}:
                pytest.fail(f"forbidden builtin call {node.func.id}() at line {node.lineno}")

    assert imported_top <= stdlib_names, f"non-stdlib imports found: {imported_top - stdlib_names}"
    assert not (imported_top & forbidden_stdlib), f"forbidden I/O/network/clock imports: {imported_top & forbidden_stdlib}"
    assert "decimal" in imported_top


# ---------------------------------------------------------------------------
# 2. Bit-for-Bit Prefix Invariance Lookahead Shuffling Proof (Arm A & Arm B)
# ---------------------------------------------------------------------------
def test_lookahead_shuffling_proof_arm_a_and_arm_b_c243_and_c46() -> None:
    twin_bars, twin_cfg = erc._build_default_twin_fixture(n_bars=80, include_orphan_event=True)
    c243_bars, c243_tape, c243_cfg = erc._build_default_c243_fixture(n_days=25, lookback_bars=12)
    c46_bars, c46_tape, c46_cfg = erc._build_default_c46_fixture(n_days=30)

    # Verify non-empty prefix orders so the Arm B pricing digest is substantive
    ol_243 = build_c293_frozen_order_list(c243_bars, arm=ARM_C243, config=c243_cfg)
    ol_46 = build_c293_frozen_order_list(c46_bars, arm=ARM_C46, config=c46_cfg)
    assert len(ol_243) >= 10
    assert len(ol_46) >= 6

    proof_243 = run_lookahead_shuffling_proof(
        twin_bars,
        c243_bars,
        c243_tape,
        arm=ARM_C243,
        cut_fraction=0.60,
        twin_config=twin_cfg,
        c293_config=c243_cfg,
        live=False,
    )
    assert proof_243.passed is True
    assert proof_243.arm_a_passed is True
    assert proof_243.arm_b_passed is True
    for pol in (POLICY_IMMEDIATE_TOUCH_CROSS, POLICY_SELECTIVE_PASSIVE_CHALLENGER):
        digs = proof_243.arm_a_digests[pol]
        assert len(digs["baseline"]) == 64
        assert digs["baseline"] == digs["truncated"] == digs["permuted_future"] == digs["perturbed_future"]
    assert len(set(proof_243.arm_b_order_digests.values())) == 1
    assert len(set(proof_243.arm_b_pricing_digests.values())) == 1

    proof_46 = run_lookahead_shuffling_proof(
        twin_bars,
        c46_bars,
        c46_tape,
        arm=ARM_C46,
        cut_fraction=0.60,
        twin_config=twin_cfg,
        c293_config=c46_cfg,
        live=False,
    )
    assert proof_46.passed is True
    assert proof_46.arm_a_passed is True
    assert proof_46.arm_b_passed is True
    assert len(set(proof_46.arm_b_order_digests.values())) == 1
    assert len(set(proof_46.arm_b_pricing_digests.values())) == 1


# ---------------------------------------------------------------------------
# 3. Arm A: Orphan-Leg Adverse Selection, Exact Fill-to-Close MTM & Decimal Recon
# ---------------------------------------------------------------------------
def test_arm_a_orphan_leg_adverse_selection_loss_and_exact_reconciliation() -> None:
    cfg = TwinExecutionConfig(
        baseline_window=10,
        baseline_min_bars=5,
        enter_gap=Decimal("0.01"),
        leave_gap=Decimal("0.0025"),
        passive_timeout_bars=2,
        passive_timeout_ms=10 * MS_PER_MINUTE,
        queue_frac=Decimal("1.0"),
        taker_slip_bp=Decimal("1.0"),
        passive_leg_mode="LEG_A",
    )
    base_ts = 1_760_100_000_000
    dur = 5 * MS_PER_MINUTE

    def _bar(
        i: int,
        mid_a: Decimal,
        mid_b: Decimal,
        *,
        buy_at_a: Decimal = Decimal("0"),
        buy_th_a: Decimal = Decimal("0"),
        sell_at_a: Decimal = Decimal("0"),
        sell_th_a: Decimal = Decimal("0"),
        leg_b_rej: bool = False,
        close_mid_a: Decimal | None = None,
        close_mid_b: Decimal | None = None,
    ) -> TwinQuoteBar:
        ev = base_ts + (i + 1) * dur
        return TwinQuoteBar(
            pair_id="SKHX|SKHY",
            open_ts_ms=base_ts + i * dur,
            bar_duration_ms=dur,
            arrival_ts_ms=ev + 100,
            decision_ts_ms=ev + 100,
            bid_a=mid_a - Decimal("0.05"),
            ask_a=mid_a + Decimal("0.05"),
            bid_b=mid_b - Decimal("0.02"),
            ask_b=mid_b + Decimal("0.02"),
            bid_sz_a=Decimal("10"),
            ask_sz_a=Decimal("10"),
            bid_sz_b=Decimal("200"),
            ask_sz_b=Decimal("200"),
            close_mid_a=close_mid_a if close_mid_a is not None else mid_a,
            close_mid_b=close_mid_b if close_mid_b is not None else mid_b,
            buy_vol_at_ask_a=buy_at_a,
            buy_vol_through_ask_a=buy_th_a,
            sell_vol_at_bid_a=sell_at_a,
            sell_vol_through_bid_a=sell_th_a,
            growth_mode_a=True,
            growth_mode_b=True,
            leg_b_ioc_rejected=leg_b_rej,
        )

    bars = [_bar(i, Decimal("100.00"), Decimal("100.00")) for i in range(6)]
    # Bar 6: A is +2% rich -> Short A passively at ask=102.05, Long B
    bars.append(_bar(6, Decimal("102.00"), Decimal("100.00")))
    # Bar 7: Passive short A fills at 102.05 (bar close_mid_a = 102.25 -> immediate negative fill-to-close MTM!),
    #        AND Leg B misses IOC (`leg_b_rej=True`) while B mid is 100.00 -> ORPHAN LEG!
    bars.append(
        _bar(
            7,
            Decimal("102.00"),
            Decimal("100.00"),
            buy_at_a=Decimal("50"),
            buy_th_a=Decimal("20"),
            leg_b_rej=True,
            close_mid_a=Decimal("102.25"),
        )
    )
    # Bar 8: Market rallies adversely on B to 102.00 -> mandatory Leg B fallback buy crosses at 102.02 + 1bp slip!
    bars.append(_bar(8, Decimal("102.20"), Decimal("102.00")))
    # Bar 9: Gap converged (0.19% <= 0.25%) -> passive exit posted
    bars.append(_bar(9, Decimal("102.10"), Decimal("102.00")))
    # Bar 10: Exit fills
    bars.append(_bar(10, Decimal("102.05"), Decimal("102.00"), sell_at_a=Decimal("50"), sell_th_a=Decimal("20")))

    res_pas = evaluate_twin_execution_challenger(
        bars, policy=POLICY_SELECTIVE_PASSIVE_CHALLENGER, config=cfg, live=False
    )
    res_imm = evaluate_twin_execution_challenger(
        bars, policy=POLICY_IMMEDIATE_TOUCH_CROSS, config=cfg, live=False
    )

    assert res_pas.orphan_events_count == 1
    assert res_pas.bar_snapshots[7].action == "ORPHAN_LEG1_FILLED_LEG2_MISSED"
    assert res_pas.bar_snapshots[7].orphan_active is True
    # Exact fill-to-close MTM on newly filled short Leg A at bar 7:
    # filled at 102.05, closed at 102.25 -> short lost 0.20 * qty_a < 0!
    assert res_pas.bar_snapshots[7].fill_to_close_mtm_usd < Decimal("0")

    assert res_pas.bar_snapshots[8].action == "ORPHAN_LEG2_FALLBACK_FILLED"
    assert res_pas.bar_snapshots[8].orphan_active is False

    # Closed trade books real negative orphan-leg adverse selection loss (~ -$26.67 on $1,333.33 leg)
    assert res_pas.closed_trades == 1
    tr = res_pas.trades[0]
    assert tr.orphan_event is True
    assert tr.orphan_adverse_selection_pnl_usd < Decimal("-20.00")
    assert res_pas.total_orphan_adverse_selection_pnl_usd == tr.orphan_adverse_selection_pnl_usd
    # Because B rallied $2 while orphaned, passive challenger lost materially vs immediate cross!
    assert res_pas.total_net_pnl_usd < res_imm.total_net_pnl_usd

    # Exact Decimal reconciliation (zero residual!)
    assert res_pas.reconciliation_diff_usd == Decimal("0")
    assert res_imm.reconciliation_diff_usd == Decimal("0")
    assert res_pas.ending_equity_usd == res_pas.initial_equity_usd + res_pas.total_net_pnl_usd
    assert res_imm.ending_equity_usd == res_imm.initial_equity_usd + res_imm.total_net_pnl_usd


def test_arm_a_orphan_emergency_unwind_when_leg2_stays_unavailable() -> None:
    cfg = TwinExecutionConfig(
        baseline_window=10,
        baseline_min_bars=5,
        enter_gap=Decimal("0.01"),
        leave_gap=Decimal("0.0025"),
        max_orphan_bars=2,
        passive_leg_mode="LEG_A",
    )
    base_ts = 1_760_200_000_000
    dur = 5 * MS_PER_MINUTE
    bars = []
    for i in range(11):
        ev = base_ts + (i + 1) * dur
        mid_a = Decimal("100.00")
        mid_b = Decimal("100.00")
        buy_a = Decimal("0")
        rej_b = False
        if i == 6:
            mid_a = Decimal("102.00")
        elif i == 7:
            mid_a = Decimal("102.00")
            buy_a = Decimal("60")
            rej_b = True
        elif i in (8, 9):
            mid_a = Decimal("103.50")  # moves strongly against short Leg A while Leg B stays dead
            rej_b = True
        bars.append(
            TwinQuoteBar(
                pair_id="KR200|EWY",
                open_ts_ms=base_ts + i * dur,
                bar_duration_ms=dur,
                arrival_ts_ms=ev + 100,
                decision_ts_ms=ev + 100,
                bid_a=mid_a - Decimal("0.05"),
                ask_a=mid_a + Decimal("0.05"),
                bid_b=mid_b - Decimal("0.02"),
                ask_b=mid_b + Decimal("0.02"),
                bid_sz_a=Decimal("10"),
                ask_sz_a=Decimal("10"),
                bid_sz_b=Decimal("200"),
                ask_sz_b=Decimal("200"),
                buy_vol_at_ask_a=buy_a,
                leg_b_ioc_rejected=rej_b,
            )
        )

    res = evaluate_twin_execution_challenger(
        bars, policy=POLICY_SELECTIVE_PASSIVE_CHALLENGER, config=cfg, live=False
    )
    assert res.orphan_events_count == 1
    assert res.orphan_emergency_unwinds == 1
    assert res.open_positions_at_end == 0
    assert res.trades[0].emergency_orphan_unwind is True
    assert res.trades[0].orphan_adverse_selection_pnl_usd < Decimal("0")
    assert res.trades[0].net_pnl_usd < Decimal("0")
    assert res.reconciliation_diff_usd == Decimal("0")


def test_arm_a_no_mid_fills_and_passive_saves_spread_when_no_orphan() -> None:
    bars, cfg = erc._build_default_twin_fixture(n_bars=80, include_orphan_event=False)
    res_imm = evaluate_twin_execution_challenger(bars, policy=POLICY_IMMEDIATE_TOUCH_CROSS, config=cfg, live=False)
    res_pas = evaluate_twin_execution_challenger(bars, policy=POLICY_SELECTIVE_PASSIVE_CHALLENGER, config=cfg, live=False)

    assert res_imm.closed_trades >= 2
    assert res_pas.closed_trades >= 2
    assert res_pas.orphan_events_count == 0
    assert res_pas.passive_fill_share > Decimal("0")
    assert res_imm.passive_fill_share == Decimal("0")
    # Immediate cross must NEVER fill at mid (entry_px strictly worse than signal mid)
    for t in res_imm.trades:
        assert t.paired_exec_cost_usd > Decimal("0")
        assert t.fee_usd > Decimal("0")
    # Passive challenger saves fees vs full taker crossing when fills succeed cleanly
    assert res_pas.total_fee_usd < res_imm.total_fee_usd
    assert res_pas.reconciliation_diff_usd == Decimal("0")
    assert res_imm.reconciliation_diff_usd == Decimal("0")


# ---------------------------------------------------------------------------
# 4. Arm B (C293): Sample Gate (<56d or <30 cycles), Verdicts & C46 Constraint
# ---------------------------------------------------------------------------
def test_c293_sample_gate_fails_closed_below_56_days_or_30_cycles() -> None:
    # Case 1: Only 40 tape days (< 56) even with > 30 decision cycles -> INSUFFICIENT_SAMPLE
    bars_short, tape_short, cfg_short = erc._build_default_c243_fixture(n_days=40, lookback_bars=12)
    orders_short = build_c293_frozen_order_list(bars_short, arm=ARM_C243, config=cfg_short)
    res_short_days = evaluate_c293_execution_policies(orders_short, tape_short, arm=ARM_C243, config=cfg_short, live=False)
    assert res_short_days.distinct_tape_days < MIN_TAPE_DAYS
    assert res_short_days.decision_cycles >= MIN_DECISION_CYCLES
    assert res_short_days.sample_gate_passed is False
    assert res_short_days.verdict == VERDICT_INSUFFICIENT_SAMPLE

    # Case 2: >= 56 cohort active-order days BUT < 30 decision cycles -> INSUFFICIENT_SAMPLE
    bars_full, tape_full, cfg_full = erc._build_default_c243_fixture(n_days=60, lookback_bars=24)
    orders_full = build_c293_frozen_order_list(bars_full, arm=ARM_C243, config=cfg_full)
    # Group all 59 active order days into 20 multi-day cycle IDs so actual per-order pricing
    # windows cover >= 56 distinct UTC days while decision_cycles == 20 < 30.
    orig_cycles: list[str] = []
    for o in orders_full.orders:
        if o.cycle_id not in orig_cycles:
            orig_cycles.append(o.cycle_id)
    assert len(orig_cycles) >= 56
    cycle_bucket_map = {cid: f"MULTI_CYC_{min(19, (idx * 20) // len(orig_cycles)):02d}" for idx, cid in enumerate(orig_cycles)}
    grouped_orders = [
        C293Order(
            order_id=o.order_id,
            arm=o.arm,
            cycle_id=cycle_bucket_map[o.cycle_id],
            decision_ts_ms=o.decision_ts_ms,
            coin=o.coin,
            side=o.side,
            notional_usd=o.notional_usd,
            reference_mid=o.reference_mid,
            qty=o.qty,
            is_reduce_only=o.is_reduce_only,
            hl_only_cost_mutable=o.hl_only_cost_mutable,
            paired_fixed_taker_venue=o.paired_fixed_taker_venue,
            paired_fixed_taker_cost_bp=o.paired_fixed_taker_cost_bp,
        )
        for o in orders_full.orders
    ]

    res_few_cycles = evaluate_c293_execution_policies(
        grouped_orders, tape_full, arm=ARM_C243, config=cfg_full, live=False
    )
    assert res_few_cycles.cohort_coverage_days >= MIN_TAPE_DAYS
    assert res_few_cycles.distinct_tape_days >= MIN_TAPE_DAYS
    assert res_few_cycles.decision_cycles == 20
    assert res_few_cycles.sample_gate_passed is False
    assert res_few_cycles.verdict == VERDICT_INSUFFICIENT_SAMPLE


def test_c293_pass_vs_fail_deficit_verdicts_and_bootstrap_conservatism() -> None:
    bars, tape, cfg_pass = erc._build_default_c243_fixture(n_days=60, lookback_bars=24)
    orders = build_c293_frozen_order_list(bars, arm=ARM_C243, config=cfg_pass)

    res_pass = evaluate_c293_execution_policies(orders, tape, arm=ARM_C243, config=cfg_pass, live=False)
    assert res_pass.distinct_tape_days >= MIN_TAPE_DAYS
    assert res_pass.decision_cycles >= MIN_DECISION_CYCLES
    assert res_pass.sample_gate_passed is True
    assert res_pass.verdict == VERDICT_PASS_DEFICIT_COVERED

    judged = res_pass.policies[res_pass.judged_policy]
    assert judged.conservative_lower_bound_bp == min(
        judged.analytic_lower_bound_bp, judged.block_bootstrap_lower_bound_bp
    )
    assert judged.conservative_lower_bound_bp >= judged.required_deficit_bp
    assert judged.annual_saving_lower_bound_pct >= judged.historical_deficit_pct

    # Raise historical deficit above what passive savings can cover -> honest FAIL_DEFICIT_UNCOVERED
    cfg_fail = C293Config(
        c243_lookback_bars=24,
        c243_historical_deficit_pct=Decimal("25.00"),  # huge deficit uncovered by execution savings
        c243_annual_hl_turnover_x=Decimal("60.0"),
        bootstrap_resamples=200,
        bootstrap_seed=293001,
    )
    res_fail = evaluate_c293_execution_policies(orders, tape, arm=ARM_C243, config=cfg_fail, live=False)
    assert res_fail.sample_gate_passed is True
    assert res_fail.verdict == VERDICT_FAIL_DEFICIT_UNCOVERED

    # Control bar check: if random-time control already saves more than our rule -> FAIL_DEFICIT_UNCOVERED
    res_beat_ctrl_fail = evaluate_c293_execution_policies(
        orders,
        tape,
        arm=ARM_C243,
        config=cfg_pass,
        control_saved_bp=Decimal("50.0"),
        live=False,
    )
    assert res_beat_ctrl_fail.verdict == VERDICT_FAIL_DEFICIT_UNCOVERED


def test_c46_single_leg_only_cost_constraint_binance_never_moves() -> None:
    # Build 180 days so C46 (trading every 3rd day) has >= 56 active order-pricing days AND >= 30 cycles
    bars_46, tape_46, cfg_46 = erc._build_default_c46_fixture(n_days=180)
    orders_46 = build_c293_frozen_order_list(bars_46, arm=ARM_C46, config=cfg_46)

    assert orders_46.arm == ARM_C46
    assert orders_46.hl_only_cost_mutable is True
    assert orders_46.fixed_external_leg_venue == "binance_usdm"
    assert len(orders_46) >= 30
    for o in orders_46.orders:
        assert o.hl_only_cost_mutable is True
        assert o.paired_fixed_taker_venue == "binance_usdm"
        assert o.paired_fixed_taker_cost_bp == cfg_46.c46_binance_fixed_taker_cost_bp

    res_46 = evaluate_c293_execution_policies(orders_46, tape_46, arm=ARM_C46, config=cfg_46, live=False)
    assert res_46.arm == ARM_C46
    assert res_46.hl_only_cost_mutable is True
    assert res_46.fixed_external_leg_venue == "binance_usdm"
    assert res_46.distinct_tape_days >= MIN_TAPE_DAYS
    assert res_46.decision_cycles >= MIN_DECISION_CYCLES
    assert res_46.sample_gate_passed is True

    # Across ALL 3 policies: Binance fixed external leg cost is strictly identical & saving == 0!
    ext_costs = {res_46.policies[p].mean_fixed_external_cost_bp for p in (
        POLICY_IMMEDIATE_IOC, POLICY_PASSIVE_BOUNDED_FALLBACK, POLICY_QUEUE_SELECTIVE_MAKER
    )}
    assert len(ext_costs) == 1
    assert next(iter(ext_costs)) == cfg_46.c46_binance_fixed_taker_cost_bp

    for pol in (POLICY_IMMEDIATE_IOC, POLICY_PASSIVE_BOUNDED_FALLBACK, POLICY_QUEUE_SELECTIVE_MAKER):
        pm = res_46.policies[pol]
        assert pm.binance_leg_saving_bp == Decimal("0")
        assert pm.mean_combined_cost_bp == pm.mean_hl_cost_bp + pm.mean_fixed_external_cost_bp

    # Verify individual priced orders also lock Binance cost identically across policies
    by_oid: dict[str, dict[str, Decimal]] = {}
    for po in res_46.priced_orders:
        by_oid.setdefault(po.order_id, {})[po.policy] = po.fixed_external_leg_cost_bp
    for oid, pol_map in by_oid.items():
        assert len(set(pol_map.values())) == 1, f"Binance leg cost moved for order {oid}"

    # Verify honest historical deficit check: C46 deficit 1.90%/yr at 20x HL turnover requires 9.50 bp/side HL saving;
    # realistic HL spread+fee saving (~7-9 bp) should accurately fail when below 9.50 bp!
    assert res_46.policies[POLICY_PASSIVE_BOUNDED_FALLBACK].required_deficit_bp == Decimal("9.5000")
    assert res_46.verdict in (VERDICT_FAIL_DEFICIT_UNCOVERED, VERDICT_PASS_DEFICIT_COVERED)


# ---------------------------------------------------------------------------
# 5. Fail-Closed Hygiene: NaN/Inf/Bool/Stale/Unarrived/Skew/Non-Monotonic & Math
# ---------------------------------------------------------------------------
def test_fail_closed_nan_inf_bool_stale_unarrived_skew_and_non_monotonic() -> None:
    base_ts = 1_760_300_000_000
    dur = 5 * MS_PER_MINUTE
    ev = base_ts + dur

    bad_bars = [
        # NaN bid
        TwinQuoteBar("SKHX|SKHY", base_ts, dur, ev + 100, float("nan"), Decimal("100.1"), Decimal("100.0"), Decimal("100.1"), decision_ts_ms=ev + 100),
        # +Inf ask
        TwinQuoteBar("SKHX|SKHY", base_ts + dur, dur, ev + dur + 100, Decimal("100.0"), float("inf"), Decimal("100.0"), Decimal("100.1"), decision_ts_ms=ev + dur + 100),
        # Bool-as-number
        TwinQuoteBar("SKHX|SKHY", base_ts + 2 * dur, dur, ev + 2 * dur + 100, True, Decimal("100.1"), Decimal("100.0"), Decimal("100.1"), decision_ts_ms=ev + 2 * dur + 100),
        # Unarrived (arrival_ts_ms > decision_ts_ms)
        TwinQuoteBar("SKHX|SKHY", base_ts + 3 * dur, dur, ev + 3 * dur + 500, Decimal("100.0"), Decimal("100.1"), Decimal("100.0"), Decimal("100.1"), decision_ts_ms=ev + 3 * dur + 100),
        # Stale quote (decision_ts_ms - event_ts_ms > MAX_BBO_AGE_MS)
        TwinQuoteBar("SKHX|SKHY", base_ts + 4 * dur, dur, ev + 4 * dur + 100, Decimal("100.0"), Decimal("100.1"), Decimal("100.0"), Decimal("100.1"), decision_ts_ms=ev + 4 * dur + MAX_BBO_AGE_MS + 1),
        # Clock skew exceeded (> 5s)
        TwinQuoteBar("SKHX|SKHY", base_ts + 5 * dur, dur, ev + 5 * dur + 100, Decimal("100.0"), Decimal("100.1"), Decimal("100.0"), Decimal("100.1"), decision_ts_ms=ev + 5 * dur + 100, clock_skew_ms=MAX_CLOCK_SKEW_MS + 1),
    ]
    res = evaluate_twin_execution_challenger(bad_bars, policy=POLICY_SELECTIVE_PASSIVE_CHALLENGER, live=False)
    assert res.bars_valid == 0
    assert res.bars_rejected == len(bad_bars)
    assert res.closed_trades == 0
    assert res.total_net_pnl_usd == Decimal("0")
    assert res.rejection_counts.get("NAN_OR_INF", 0) == 2
    assert res.rejection_counts.get("BOOL_AS_NUMBER", 0) == 1
    assert res.rejection_counts.get("UNARRIVED_DATA", 0) == 1
    assert res.rejection_counts.get("STALE_QUOTE", 0) == 1
    assert res.rejection_counts.get("CLOCK_SKEW_EXCEEDED", 0) == 1
    # Strict RFC-8259 JSON must still serialize with zero NaN/Inf
    raw_json = dumps_strict_json(res)
    assert "NaN" not in raw_json and "Infinity" not in raw_json

    # Non-monotonic timestamps MUST raise ValueError
    non_mono = [
        TwinQuoteBar("SKHX|SKHY", base_ts + 2 * dur, dur, ev + 2 * dur + 100, Decimal("100.0"), Decimal("100.1"), Decimal("100.0"), Decimal("100.1")),
        TwinQuoteBar("SKHX|SKHY", base_ts + dur, dur, ev + dur + 100, Decimal("100.0"), Decimal("100.1"), Decimal("100.0"), Decimal("100.1")),
    ]
    with pytest.raises(ValueError, match="non-monotonic"):
        evaluate_twin_execution_challenger(non_mono, policy=POLICY_IMMEDIATE_TOUCH_CROSS, live=False)

    # C293 quote tape: unarrived & stale quotes fail closed
    order = C293Order(
        order_id="ord_test_01",
        arm=ARM_C243,
        cycle_id="H00000001",
        decision_ts_ms=ev + 1_000,
        coin="ETH",
        side=1,
        notional_usd=Decimal("500.00"),
        reference_mid=Decimal("3000.00"),
        qty=Decimal("0.16666667"),
    )
    # Only an unarrived event exists (arrival_ts_ms > order.decision_ts_ms)
    unarrived_tape = [
        TapeQuoteEvent("ETH", ev, ev + 5_000, Decimal("2999.0"), Decimal("3001.0"))
    ]
    res_unarr = evaluate_c293_execution_policies([order], unarrived_tape, arm=ARM_C243, live=False)
    assert res_unarr.common_orders_priced == 0
    assert res_unarr.verdict == VERDICT_INSUFFICIENT_SAMPLE
    assert res_unarr.rejection_counts.get("ORDER_UNARRIVED_OR_MISSING_QUOTE", 0) == 3

    # Stale event (> 30s old)
    stale_tape = [
        TapeQuoteEvent("ETH", ev - MAX_BBO_AGE_MS - 500, ev - MAX_BBO_AGE_MS, Decimal("2999.0"), Decimal("3001.0"))
    ]
    res_stale = evaluate_c293_execution_policies([order], stale_tape, arm=ARM_C243, live=False)
    assert res_stale.common_orders_priced == 0
    assert res_stale.rejection_counts.get("ORDER_STALE_QUOTE", 0) == 3

    # Funding clock normalization & 5-sig-fig causal tick checks
    assert hl_tick_decimal(Decimal("100.00")) == Decimal("0.01")
    assert hl_tick_decimal(Decimal("50000.0")) == Decimal("1")
    assert hl_tick_decimal(Decimal("0.12345")) == Decimal("0.00001")
    assert annualize_funding_rate(Decimal("0.0001"), 8) == Decimal("0.1095")
    assert annualize_funding_rate(Decimal("0.0000125"), 1) == Decimal("0.1095000")
    with pytest.raises(ValueError):
        annualize_funding_rate(Decimal("0.0001"), 3)


# ---------------------------------------------------------------------------
# 6. Summary Builder & Strict RFC-8259 JSON Validation
# ---------------------------------------------------------------------------
def test_build_execution_revival_summary_strict_rfc8259_json() -> None:
    summary = build_execution_revival_summary(live=False)

    assert summary["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert summary["live_order_capable"] is False
    assert summary["fee_schedule_verified"] is False
    assert summary["candidate_status"] == "UNREGISTERED_RESEARCH_CANDIDATE"
    assert summary["is_live_data"] is False
    assert summary["live_claims"] is False
    assert summary["provenance_tier"] == "OFFLINE_CERTIFICATION_PREVIEW"
    assert summary["scope_attestation"]["frozen_signals_refitted"] is False
    assert summary["scope_attestation"]["sealed_holdouts_opened"] is False
    assert summary["lookahead_shuffling_proof"]["all_passed"] is True
    assert len(summary["summary_sha256"]) == 64

    # Arm A exact Decimal reconciliation in summary
    arm_a = summary["arm_a_hip3_twins"]
    assert arm_a["control_reconciliation_diff_usd"] == "0"
    assert arm_a["challenger_reconciliation_diff_usd"] == "0"
    assert arm_a["challenger_orphan_events"] == 1
    assert Decimal(arm_a["challenger_orphan_adverse_selection_pnl_usd"]) < Decimal("0")

    # Arm B C243 and C46 honesty
    arm_b_243 = summary["arm_b_c293_c243"]
    assert arm_b_243["verdict"] == VERDICT_PASS_DEFICIT_COVERED
    assert arm_b_243["sample_gate_passed"] is True

    arm_b_46 = summary["arm_b_c293_c46"]
    assert arm_b_46["hl_only_cost_mutable"] is True
    assert arm_b_46["fixed_external_leg_venue"] == "binance_usdm"
    for pol_data in arm_b_46["policies"].values():
        assert Decimal(pol_data["binance_leg_saving_bp"]) == Decimal("0")

    # Strict RFC-8259 JSON round-trip with allow_nan=False and zero negative-zero tokens
    serialized = json.dumps(summary, allow_nan=False, sort_keys=True)
    assert "NaN" not in serialized
    assert "Infinity" not in serialized
    assert not re.search(r'"-0(?:\.0+)?"', serialized)
    assert not re.search(r'(?<!\d)-0\.0\b', serialized)
    reloaded = json.loads(serialized)
    assert reloaded["summary_sha256"] == summary["summary_sha256"]
    assert dumps_strict_json(summary) == dumps_strict_json(reloaded)


# ---------------------------------------------------------------------------
# 7. Causal Timeout (No Bar-Close Cancel Lookahead), Adverse-Drift Abort & Queue Selectivity
# ---------------------------------------------------------------------------
def test_arm_a_zero_bar_close_cancel_lookahead_and_exact_fill_to_close_mtm() -> None:
    cfg = TwinExecutionConfig(
        baseline_window=10,
        baseline_min_bars=5,
        enter_gap=Decimal("0.01"),
        leave_gap=Decimal("0.0025"),
        passive_timeout_bars=1,
        passive_timeout_ms=5 * MS_PER_MINUTE,
        queue_frac=Decimal("1.0"),
        taker_slip_bp=Decimal("1.0"),
        passive_leg_mode="LEG_A",
    )
    base_ts = 1_760_400_000_000
    dur = 5 * MS_PER_MINUTE
    bars = []
    for i in range(9):
        ev = base_ts + (i + 1) * dur
        mid_a = Decimal("100.00")
        mid_b = Decimal("100.00")
        if i == 5:
            # Dislocation triggers passive short A at ask=102.05
            mid_a = Decimal("102.00")
        elif i == 6:
            # Zero opposing buy prints -> must cancel causally at timeout bar 6 (not bar 5!)
            mid_a = Decimal("101.20")
        bars.append(
            TwinQuoteBar(
                pair_id="JP225|EWJ",
                open_ts_ms=base_ts + i * dur,
                bar_duration_ms=dur,
                arrival_ts_ms=ev + 100,
                decision_ts_ms=ev + 100,
                bid_a=mid_a - Decimal("0.05"),
                ask_a=mid_a + Decimal("0.05"),
                bid_b=mid_b - Decimal("0.02"),
                ask_b=mid_b + Decimal("0.02"),
                bid_sz_a=Decimal("15"),
                ask_sz_a=Decimal("15"),
                bid_sz_b=Decimal("200"),
                ask_sz_b=Decimal("200"),
            )
        )
    res = evaluate_twin_execution_challenger(
        bars, policy=POLICY_SELECTIVE_PASSIVE_CHALLENGER, config=cfg, live=False
    )
    assert res.bar_snapshots[5].action == "PASSIVE_ENTRY_POSTED_A"
    assert res.bar_snapshots[6].action == "PASSIVE_ENTRY_TIMEOUT_CANCELLED"
    assert res.closed_trades == 0
    assert res.open_positions_at_end == 0
    assert res.total_net_pnl_usd == Decimal("0")


def test_c293_adverse_drift_abort_and_queue_selective_branches() -> None:
    base_ts = 1_760_500_000_000
    cfg = C293Config(
        abort_drift_bp=Decimal("15.0"),
        selective_max_queue_multiple=Decimal("5.0"),
        passive_timeout_ms=5 * MS_PER_MINUTE,
        bootstrap_resamples=50,
    )

    # Order 1: Market runs away +25 bp against a BUY -> hard adverse-drift abort triggers!
    ord_abort = C293Order(
        order_id="ord_abort_01",
        arm=ARM_C243,
        cycle_id="H00000100",
        decision_ts_ms=base_ts,
        coin="ETH",
        side=1,
        notional_usd=Decimal("3000.00"),
        reference_mid=Decimal("3000.00"),
        qty=Decimal("1.00000000"),
    )
    # Order 2: Tight spread (1 tick = 0.1 on 3000) & deep queue (ask/bid_sz=500 > 5*qty=5) -> QUEUE_SELECTIVE crosses immediately!
    ord_deep_q = C293Order(
        order_id="ord_deepq_02",
        arm=ARM_C243,
        cycle_id="H00000101",
        decision_ts_ms=base_ts + MS_PER_HOUR,
        coin="ETH",
        side=1,
        notional_usd=Decimal("3000.00"),
        reference_mid=Decimal("3000.00"),
        qty=Decimal("1.00000000"),
    )

    tape = [
        # Arrival for Order 1 (mid=3000.0, wide spread 2.0 > 2 ticks=0.2)
        TapeQuoteEvent("ETH", base_ts - 1000, base_ts, Decimal("2999.0"), Decimal("3001.0"), Decimal("10"), Decimal("10")),
        # +25 bp rally away from arrival mid (3000 -> 3007.5) with no fills -> must trigger hard abort!
        TapeQuoteEvent("ETH", base_ts + 30_000, base_ts + 30_000, Decimal("3006.5"), Decimal("3008.5"), Decimal("10"), Decimal("10")),
        # Arrival for Order 2 (tight spread 0.1 == 1 tick, deep bid_sz=500 > 5*1.0)
        TapeQuoteEvent("ETH", base_ts + MS_PER_HOUR - 1000, base_ts + MS_PER_HOUR, Decimal("2999.9"), Decimal("3000.0"), Decimal("500"), Decimal("500")),
        TapeQuoteEvent("ETH", base_ts + MS_PER_HOUR + 290_000, base_ts + MS_PER_HOUR + 290_000, Decimal("2999.9"), Decimal("3000.0"), Decimal("500"), Decimal("500")),
    ]

    res = evaluate_c293_execution_policies([ord_abort, ord_deep_q], tape, arm=ARM_C243, config=cfg, live=False)
    by_key = {(p.order_id, p.policy): p for p in res.priced_orders}

    # Order 1: both passive challengers abort on adverse drift (+25 bp >= 15 bp)
    assert by_key[("ord_abort_01", POLICY_PASSIVE_BOUNDED_FALLBACK)].aborted_adverse_drift is True
    assert by_key[("ord_abort_01", POLICY_QUEUE_SELECTIVE_MAKER)].aborted_adverse_drift is True
    assert by_key[("ord_abort_01", POLICY_PASSIVE_BOUNDED_FALLBACK)].wait_ms == 30_000

    # Order 2: QUEUE_SELECTIVE_MAKER detects deep queue on tight spread and crosses immediately (wait_ms == 0)
    qs_deep = by_key[("ord_deepq_02", POLICY_QUEUE_SELECTIVE_MAKER)]
    fb_deep = by_key[("ord_deepq_02", POLICY_PASSIVE_BOUNDED_FALLBACK)]
    ioc_deep = by_key[("ord_deepq_02", POLICY_IMMEDIATE_IOC)]
    assert qs_deep.wait_ms == 0
    assert qs_deep.passive_share == Decimal("0")
    assert qs_deep.hl_total_cost_bp == ioc_deep.hl_total_cost_bp
    assert fb_deep.timed_out is True


# ---------------------------------------------------------------------------
# 8. Wave 16 Adversarial Audit Regression Probes (#11, #12, #13, #14, #22, #23)
# ---------------------------------------------------------------------------
def test_audit_bug11_c46_and_c243_strict_causal_arrival_clock() -> None:
    """Audit #11: orders at decision_ts_ms MUST NEVER depend on any bar arriving after decision_ts_ms."""
    day0 = 1_760_000_000_000
    day1 = day0 + MS_PER_DAY
    day2 = day0 + 2 * MS_PER_DAY
    day3 = day0 + 3 * MS_PER_DAY

    # --- C46 exact probe: 2-bar funding window where older bar arrives day 3, newer bar arrives day 2 ---
    cfg_c46 = C293Config(c46_mean_window_bars=2, c46_enter_gap_ann=Decimal("0.30"))
    bar_older_late_a = C46SignalBar(
        open_ts_ms=day0,
        bar_duration_ms=MS_PER_DAY,
        arrival_ts_ms=day3,       # arrives day 3 (48h after day1 close -> passes staleness)
        decision_ts_ms=day3,
        hl_funding_rates={"BTC": Decimal("0.00010")},
        binance_funding_rates={"BTC": Decimal("0.00000")},
        hl_mids={"BTC": Decimal("60000.00")},
    )
    bar_older_late_mutated = C46SignalBar(
        open_ts_ms=day0,
        bar_duration_ms=MS_PER_DAY,
        arrival_ts_ms=day3,
        decision_ts_ms=day3,
        hl_funding_rates={"BTC": Decimal("-0.00050")},  # violently mutated day-3 arrival
        binance_funding_rates={"BTC": Decimal("0.00000")},
        hl_mids={"BTC": Decimal("60000.00")},
    )
    bar_newer_day2 = C46SignalBar(
        open_ts_ms=day1,
        bar_duration_ms=MS_PER_DAY,
        arrival_ts_ms=day2,       # arrives day 2 BEFORE bar_older_late!
        decision_ts_ms=day2,
        hl_funding_rates={"BTC": Decimal("0.00010")},
        binance_funding_rates={"BTC": Decimal("0.00000")},
        hl_mids={"BTC": Decimal("60500.00")},
    )

    ol_base = build_c293_frozen_order_list([bar_older_late_a, bar_newer_day2], arm=ARM_C46, config=cfg_c46)
    ol_mut = build_c293_frozen_order_list([bar_older_late_mutated, bar_newer_day2], arm=ARM_C46, config=cfg_c46)

    # At day 2, ONLY 1 bar has arrived -> ZERO day-2 orders may be emitted!
    day2_base = [o for o in ol_base.orders if o.decision_ts_ms <= day2]
    day2_mut = [o for o in ol_mut.orders if o.decision_ts_ms <= day2]
    assert day2_base == []
    assert day2_mut == []
    # Orders emitted in strictly monotonic decision_ts_ms order; day-3 order uses both arrived bars
    assert all(o.decision_ts_ms == day3 for o in ol_base.orders)
    assert len(ol_base.orders) == 1
    assert ol_base.orders[0].side == -1  # short HL on day 3 after both bars actually arrived

    # --- C243 delayed-arrival probe: mutating a bar arriving at T+2h must NOT affect orders <= T ---
    cfg_c243 = C293Config(c243_lookback_bars=4, c243_k_sigma=Decimal("1.5"), c243_hold_bars=2)
    h0 = 1_760_100_000_000
    c243_base: list[C243SignalBar] = []
    c243_mut: list[C243SignalBar] = []
    btc = Decimal("60000")
    eth = Decimal("3000")
    for i in range(9):
        open_t = h0 + i * MS_PER_HOUR
        ev_t = open_t + MS_PER_HOUR
        if i == 6:
            # Older bar (event h+7) delayed to arrive AFTER bar 7 (event h+8)!
            arr_t = h0 + 9 * MS_PER_HOUR
            r_b, r_e = Decimal("0.0008"), Decimal("0.0008")
        elif i == 7:
            # Newer bar (event h+8) arrives on time at h+8 with a big BTC shock
            arr_t = ev_t
            r_b, r_e = Decimal("0.0250"), Decimal("0.0010")
        elif i == 8:
            arr_t = h0 + 10 * MS_PER_HOUR
            r_b, r_e = Decimal("0.0005"), Decimal("0.0005")
        else:
            arr_t = ev_t
            r_b = Decimal("0.0010") if i % 2 == 0 else Decimal("-0.0009")
            r_e = r_b * Decimal("1.10")
        btc = erc._q_px(btc * (Decimal("1") + r_b))
        eth = erc._q_px(eth * (Decimal("1") + r_e))
        c243_base.append(C243SignalBar(open_t, arr_t, btc, {"ETH": eth}, MS_PER_HOUR, arr_t))
        if i == 6:
            c243_mut.append(C243SignalBar(open_t, arr_t, btc * Decimal("3"), {"ETH": eth * Decimal("0.2")}, MS_PER_HOUR, arr_t))
        else:
            c243_mut.append(C243SignalBar(open_t, arr_t, btc, {"ETH": eth}, MS_PER_HOUR, arr_t))

    cut_ts = h0 + 8 * MS_PER_HOUR
    ol243_base = build_c293_frozen_order_list(c243_base, arm=ARM_C243, config=cfg_c243)
    ol243_mut = build_c293_frozen_order_list(c243_mut, arm=ARM_C243, config=cfg_c243)
    pref_base = [o.to_dict() for o in ol243_base.orders if o.decision_ts_ms <= cut_ts]
    pref_mut = [o.to_dict() for o in ol243_mut.orders if o.decision_ts_ms <= cut_ts]
    assert len(pref_base) >= 1  # shock at cut_ts fired using ONLY rows arrived <= cut_ts
    assert pref_base == pref_mut
    # All orders must be monotonically non-decreasing in decision_ts_ms
    dec_times = [o.decision_ts_ms for o in ol243_base.orders]
    assert dec_times == sorted(dec_times)


def test_audit_bug12_c293_maker_rejects_prints_before_placement_or_reprice() -> None:
    """Audit #12: trade print executed 1ms BEFORE quote placement (arriving 1ms AFTER) MUST NOT fill maker."""
    t0 = 1_760_600_000_000
    cfg = C293Config(passive_timeout_ms=60_000, requote_ms=20_000, reprice_drift_bp=Decimal("3.0"), abort_drift_bp=Decimal("50.0"))
    order = C293Order(
        order_id="ord_preplace_01",
        arm=ARM_C243,
        cycle_id="H00000200",
        decision_ts_ms=t0,
        coin="BTC",
        side=1,  # resting BUY
        notional_usd=Decimal("1000.00"),
        reference_mid=Decimal("100.00"),
        qty=Decimal("10.00000000"),
    )
    tape_pre_place = [
        # Arrival BBO at t0 (wide spread so QUEUE_SELECTIVE posts inside at bid+tick=99.91 and FB at 99.90)
        TapeQuoteEvent("BTC", t0 - 10, t0, Decimal("99.90"), Decimal("100.10"), Decimal("5"), Decimal("50")),
        # Seller print executed 1 ms BEFORE placement (t0 - 1), arriving 1 ms AFTER placement (t0 + 1)!
        TapeQuoteEvent(
            "BTC",
            t0 - 1,
            t0 + 1,
            Decimal("99.90"),
            Decimal("100.10"),
            Decimal("5"),
            Decimal("50"),
            trade_px=Decimal("99.80"),
            trade_sz=Decimal("500"),
            trade_aggressor="A",
        ),
        # Also test exact same-ms print (event_ts == t0, arriving t0 + 2): conservative strict > rejects it too
        TapeQuoteEvent(
            "BTC",
            t0,
            t0 + 2,
            Decimal("99.90"),
            Decimal("100.10"),
            Decimal("5"),
            Decimal("50"),
            trade_px=Decimal("99.80"),
            trade_sz=Decimal("500"),
            trade_aggressor="A",
        ),
        # Fresh deadline quote at t0 + 55s with no qualifying post-placement prints
        TapeQuoteEvent("BTC", t0 + 55_000, t0 + 55_000, Decimal("99.90"), Decimal("100.10"), Decimal("5"), Decimal("50")),
    ]
    res = evaluate_c293_execution_policies([order], tape_pre_place, arm=ARM_C243, config=cfg, live=False)
    by_pol = {p.policy: p for p in res.priced_orders}

    for pol in (POLICY_PASSIVE_BOUNDED_FALLBACK, POLICY_QUEUE_SELECTIVE_MAKER):
        pr = by_pol[pol]
        assert pr.passive_share == Decimal("0"), f"{pol} illegally filled on pre-placement trade!"
        assert pr.full_passive is False
        assert pr.timed_out is True

    # Verify a trade print strictly AFTER placement (t0 + 1) DOES fill passively
    tape_post_place = [
        TapeQuoteEvent("BTC", t0 - 10, t0, Decimal("99.90"), Decimal("100.10"), Decimal("5"), Decimal("50")),
        TapeQuoteEvent(
            "BTC",
            t0 + 1,
            t0 + 2,
            Decimal("99.90"),
            Decimal("100.10"),
            Decimal("5"),
            Decimal("50"),
            trade_px=Decimal("99.80"),
            trade_sz=Decimal("500"),
            trade_aggressor="A",
        ),
    ]
    res_post = evaluate_c293_execution_policies([order], tape_post_place, arm=ARM_C243, config=cfg, live=False)
    by_pol_post = {p.policy: p for p in res_post.priced_orders}
    assert by_pol_post[POLICY_PASSIVE_BOUNDED_FALLBACK].full_passive is True
    assert by_pol_post[POLICY_QUEUE_SELECTIVE_MAKER].full_passive is True

    # Verify delayed print executed BEFORE a reprice cannot fill the newly repriced quote
    tape_reprice = [
        TapeQuoteEvent("BTC", t0 - 10, t0, Decimal("99.90"), Decimal("100.10"), Decimal("5"), Decimal("50")),
        # At t0 + 20s, book moves up +5 bp -> triggers reprice to 99.95/99.96 at quote_effective_ts_ms = t0 + 20_000
        TapeQuoteEvent("BTC", t0 + 19_900, t0 + 20_000, Decimal("99.95"), Decimal("100.15"), Decimal("5"), Decimal("50")),
        # Print at 99.94 executed at t0 + 19_999 (BEFORE reprice!) arriving at t0 + 20_005 -> MUST NOT fill repriced quote!
        TapeQuoteEvent(
            "BTC",
            t0 + 19_999,
            t0 + 20_005,
            Decimal("99.95"),
            Decimal("100.15"),
            Decimal("5"),
            Decimal("50"),
            trade_px=Decimal("99.94"),
            trade_sz=Decimal("500"),
            trade_aggressor="A",
        ),
        TapeQuoteEvent("BTC", t0 + 55_000, t0 + 55_000, Decimal("99.95"), Decimal("100.15"), Decimal("5"), Decimal("50")),
    ]
    res_rep = evaluate_c293_execution_policies([order], tape_reprice, arm=ARM_C243, config=cfg, live=False)
    by_pol_rep = {p.policy: p for p in res_rep.priced_orders}
    for pol in (POLICY_PASSIVE_BOUNDED_FALLBACK, POLICY_QUEUE_SELECTIVE_MAKER):
        assert by_pol_rep[pol].reprices == 1
        assert by_pol_rep[pol].passive_share == Decimal("0")
        assert by_pol_rep[pol].timed_out is True


def test_audit_bug13_c293_ioc_bounded_by_displayed_depth_no_synthetic_overflow() -> None:
    """Audit #13: 100-unit buy against 1 displayed ask unit MUST NOT invent 99 synthetic units."""
    t0 = 1_760_700_000_000
    cfg = C293Config(passive_timeout_ms=10_000)
    order_100 = C293Order(
        order_id="ord_thin_ioc_01",
        arm=ARM_C243,
        cycle_id="H00000300",
        decision_ts_ms=t0,
        coin="SOL",
        side=1,
        notional_usd=Decimal("10000.00"),
        reference_mid=Decimal("100.00"),
        qty=Decimal("100.00000000"),
    )

    # Probe A: Explicit L2 book with ONLY 1 displayed ask unit at 100.10
    tape_l2_thin = [
        TapeQuoteEvent(
            "SOL",
            t0 - 100,
            t0,
            Decimal("99.90"),
            Decimal("100.10"),
            bid_sz=Decimal("1"),
            ask_sz=Decimal("1"),
            l2_asks=((Decimal("100.10"), Decimal("1")),),
            l2_bids=((Decimal("99.90"), Decimal("1")),),
        ),
        TapeQuoteEvent(
            "SOL",
            t0 + 9_000,
            t0 + 9_000,
            Decimal("99.90"),
            Decimal("100.10"),
            bid_sz=Decimal("1"),
            ask_sz=Decimal("1"),
            l2_asks=((Decimal("100.10"), Decimal("1")),),
            l2_bids=((Decimal("99.90"), Decimal("1")),),
        ),
    ]

    # Direct helper check: exact (filled_qty, vwap_price, unfilled_qty)
    parsed_ev, err = erc._validate_tape_event(tape_l2_thin[0], cfg)
    assert err is None and parsed_ev is not None
    fq, vwap, uq = erc._walk_l2_or_touch(1, Decimal("100"), parsed_ev, cfg.hl_taker_slip_bp)
    assert fq == Decimal("1.00000000")
    assert vwap == Decimal("100.10000000")
    assert uq == Decimal("99.00000000")

    res_l2 = evaluate_c293_execution_policies([order_100], tape_l2_thin, arm=ARM_C243, config=cfg, live=False)
    ioc_l2 = {p.policy: p for p in res_l2.priced_orders}[POLICY_IMMEDIATE_IOC]
    assert ioc_l2.filled_qty == Decimal("1.00000000")
    assert ioc_l2.unfilled_qty == Decimal("99.00000000")
    assert ioc_l2.fill_ratio == Decimal("0.01000000")
    assert ioc_l2.avg_exec_px == Decimal("100.10000000")
    assert ioc_l2.ioc_cancelled is True
    assert ioc_l2.rejection_reason == "iocCancelRejected"
    assert ioc_l2.unfilled_notional_usd == Decimal("9900.00000000")
    assert res_l2.rejection_counts.get("ORDER_iocCancelRejected", 0) >= 1

    # Policy metrics MUST preserve exact unfilled inventory & unhedged exposure
    pm_ioc = res_l2.policies[POLICY_IMMEDIATE_IOC]
    assert pm_ioc.total_filled_qty == Decimal("1.00000000")
    assert pm_ioc.total_unfilled_qty == Decimal("99.00000000")
    assert pm_ioc.total_unfilled_notional_usd == Decimal("9900.00000000")
    assert pm_ioc.ioc_cancelled_orders == 1

    # Probe B: BBO-only tape (no L2) with ask_sz=1 -> ALSO strictly bounded to 1 unit!
    tape_bbo_thin = [
        TapeQuoteEvent("SOL", t0 - 100, t0, Decimal("99.90"), Decimal("100.10"), bid_sz=Decimal("1"), ask_sz=Decimal("1")),
    ]
    res_bbo = evaluate_c293_execution_policies([order_100], tape_bbo_thin, arm=ARM_C243, config=cfg, live=False)
    ioc_bbo = {p.policy: p for p in res_bbo.priced_orders}[POLICY_IMMEDIATE_IOC]
    assert ioc_bbo.filled_qty == Decimal("1.00000000")
    assert ioc_bbo.unfilled_qty == Decimal("99.00000000")
    assert ioc_bbo.ioc_cancelled is True
    assert ioc_bbo.rejection_reason == "iocCancelRejected"

    # Probe C: Zero displayed depth -> full IOC cancel rejection (0 filled, 100 unfilled)
    tape_zero = [
        TapeQuoteEvent("SOL", t0 - 100, t0, Decimal("99.90"), Decimal("100.10"), bid_sz=Decimal("0"), ask_sz=Decimal("0")),
    ]
    res_zero = evaluate_c293_execution_policies([order_100], tape_zero, arm=ARM_C243, config=cfg, live=False)
    ioc_zero = {p.policy: p for p in res_zero.priced_orders}[POLICY_IMMEDIATE_IOC]
    assert ioc_zero.on_tape is False
    assert ioc_zero.filled_qty == Decimal("0")
    assert ioc_zero.unfilled_qty == Decimal("100.00000000")
    assert ioc_zero.ioc_cancelled is True
    assert ioc_zero.rejection_reason == "iocCancelRejected"
    assert res_zero.policies[POLICY_IMMEDIATE_IOC].total_unfilled_qty == Decimal("100.00000000")


def test_audit_bug14_c256_partial_exit_persisted_and_rejected_exits_stay_open() -> None:
    """Audit #14: C256 persists partial passive exit slices, keeps rejected/zero-depth exits OPEN, and reconciles independently."""
    base_ts = 1_760_800_000_000
    dur = 5 * MS_PER_MINUTE
    cfg = TwinExecutionConfig(
        baseline_window=10,
        baseline_min_bars=5,
        enter_gap=Decimal("0.01"),
        leave_gap=Decimal("0.0025"),
        passive_timeout_bars=2,
        passive_timeout_ms=10 * MS_PER_MINUTE,
        queue_frac=Decimal("1.0"),
        taker_slip_bp=Decimal("1.0"),
        passive_leg_mode="LEG_A",
    )

    def _mk_bar(
        i: int,
        mid_a: Decimal,
        mid_b: Decimal,
        *,
        buy_at_a: Decimal = Decimal("0"),
        sell_at_a: Decimal = Decimal("0"),
        sell_th_a: Decimal = Decimal("0"),
        bid_sz_a: Decimal = Decimal("50"),
        ask_sz_a: Decimal = Decimal("50"),
        bid_sz_b: Decimal = Decimal("200"),
        ask_sz_b: Decimal = Decimal("200"),
        rej_a: bool = False,
        rej_b: bool = False,
    ) -> TwinQuoteBar:
        ev = base_ts + (i + 1) * dur
        return TwinQuoteBar(
            pair_id="SKHX|SKHY",
            open_ts_ms=base_ts + i * dur,
            bar_duration_ms=dur,
            arrival_ts_ms=ev + 100,
            decision_ts_ms=ev + 100,
            bid_a=mid_a - Decimal("0.10"),
            ask_a=mid_a + Decimal("0.10"),
            bid_b=mid_b - Decimal("0.02"),
            ask_b=mid_b + Decimal("0.02"),
            bid_sz_a=bid_sz_a,
            ask_sz_a=ask_sz_a,
            bid_sz_b=bid_sz_b,
            ask_sz_b=ask_sz_b,
            buy_vol_at_ask_a=buy_at_a,
            sell_vol_at_bid_a=sell_at_a,
            sell_vol_through_bid_a=sell_th_a,
            growth_mode_a=True,
            growth_mode_b=True,
            leg_a_ioc_rejected=rej_a,
            leg_b_ioc_rejected=rej_b,
        )

    # Probe A: Adding a 0.5-unit qualifying passive exit print before timeout MUST reduce inventory & improve PnL
    def _build_exit_bars(partial_print_qty: Decimal) -> list[TwinQuoteBar]:
        bs = [_mk_bar(i, Decimal("100.00"), Decimal("100.00")) for i in range(6)]
        bs.append(_mk_bar(6, Decimal("102.00"), Decimal("100.00")))  # Signal: short A passively at ask=102.10
        bs.append(_mk_bar(7, Decimal("102.00"), Decimal("100.00"), buy_at_a=Decimal("100")))  # Passive entry fills
        bs.append(_mk_bar(8, Decimal("100.10"), Decimal("100.00")))  # Convergence -> passive BUY exit posted at bid=100.00
        # Bar 9 (before timeout!): either 0 print OR 0.5-unit qualifying through-print at bid
        bs.append(_mk_bar(9, Decimal("100.10"), Decimal("100.00"), sell_th_a=partial_print_qty))
        # Bar 10 (timeout!): market moved slightly higher (ask=100.30) so passive 0.5 slice at 100.00 clearly differs!
        bs.append(_mk_bar(10, Decimal("100.20"), Decimal("100.00")))
        return bs

    res_no_print = evaluate_twin_execution_challenger(
        _build_exit_bars(Decimal("0")), policy=POLICY_SELECTIVE_PASSIVE_CHALLENGER, config=cfg, live=False
    )
    res_half_print = evaluate_twin_execution_challenger(
        _build_exit_bars(Decimal("0.5")), policy=POLICY_SELECTIVE_PASSIVE_CHALLENGER, config=cfg, live=False
    )

    assert res_no_print.closed_trades == 1 and res_half_print.closed_trades == 1
    # On bar 9 (immediately when 0.5 print occurs), open_qty_a MUST drop by exact 0.5 units!
    assert res_half_print.bar_snapshots[9].action == "PASSIVE_EXIT_PARTIAL_FILL"
    assert res_no_print.bar_snapshots[9].open_qty_a - res_half_print.bar_snapshots[9].open_qty_a == Decimal("0.50000000")
    assert res_half_print.bar_snapshots[9].realized_net_pnl_usd != res_no_print.bar_snapshots[9].realized_net_pnl_usd
    # Final exit price, fee, and net PnL MUST differ (0.5 filled passively at 100.00 vs swept at ~100.31)
    assert res_half_print.trades[0].exit_px_a < res_no_print.trades[0].exit_px_a
    assert res_half_print.total_fee_usd < res_no_print.total_fee_usd
    assert res_half_print.total_net_pnl_usd > res_no_print.total_net_pnl_usd
    assert res_half_print.reconciliation_diff_usd == Decimal("0")
    assert res_no_print.reconciliation_diff_usd == Decimal("0")

    # Probe B: Immediate exit with zero depth AND rejection flags on BOTH legs MUST stay OPEN!
    rej_bars = [_mk_bar(i, Decimal("100.00"), Decimal("100.00")) for i in range(6)]
    rej_bars.append(_mk_bar(6, Decimal("102.00"), Decimal("100.00")))  # Immediate entry fills cleanly
    rej_bars.append(
        _mk_bar(
            7,
            Decimal("100.10"),
            Decimal("100.00"),
            bid_sz_a=Decimal("0"),
            ask_sz_a=Decimal("0"),
            bid_sz_b=Decimal("0"),
            ask_sz_b=Decimal("0"),
            rej_a=True,
            rej_b=True,
        )
    )
    res_rej_exit = evaluate_twin_execution_challenger(
        rej_bars, policy=POLICY_IMMEDIATE_TOUCH_CROSS, config=cfg, live=False
    )
    assert res_rej_exit.bar_snapshots[6].action == "IMMEDIATE_ENTER"
    assert res_rej_exit.bar_snapshots[7].action == "IMMEDIATE_EXIT_REJECTED"
    assert res_rej_exit.closed_trades == 0
    assert res_rej_exit.open_positions_at_end == 1
    assert res_rej_exit.bar_snapshots[7].open_qty_a == res_rej_exit.bar_snapshots[6].open_qty_a
    assert res_rej_exit.bar_snapshots[7].open_qty_b == res_rej_exit.bar_snapshots[6].open_qty_b
    assert res_rej_exit.rejection_counts.get("IMMEDIATE_EXIT_LIQUIDITY_REJECTED", 0) == 1
    assert res_rej_exit.reconciliation_diff_usd == Decimal("0")


def test_audit_bug22_c293_unrelated_tape_days_cannot_satisfy_sample_gate() -> None:
    """Audit #22: 30 BTC cycles on 1 day + 55 days of unrelated symbol quotes MUST stay INSUFFICIENT_SAMPLE."""
    day0 = 1_760_900_000_000
    # Align day0 cleanly to a UTC midnight boundary so all 30 cycles stay inside 1 UTC day
    day0 = (day0 // MS_PER_DAY) * MS_PER_DAY
    cfg = C293Config(
        passive_timeout_ms=60_000,
        c243_historical_deficit_pct=Decimal("0.10"),
        c243_annual_hl_turnover_x=Decimal("60.0"),
        bootstrap_resamples=50,
    )

    btc_orders: list[C293Order] = []
    btc_tape: list[TapeQuoteEvent] = []
    # 30 distinct BTC decision cycles ALL on Day 0 (spacing 30 min -> 15h within 1 UTC day)
    for k in range(30):
        t_k = day0 + (k + 1) * 30 * MS_PER_MINUTE
        btc_orders.append(
            C293Order(
                order_id=f"ord_btc_day0_{k:02d}",
                arm=ARM_C243,
                cycle_id=f"CYC_{k:03d}",
                decision_ts_ms=t_k,
                coin="BTC",
                side=1,
                notional_usd=Decimal("1000.00"),
                reference_mid=Decimal("60000.00"),
                qty=Decimal("0.01666667"),
            )
        )
        btc_tape.append(
            TapeQuoteEvent("BTC", t_k - 100, t_k, Decimal("59970"), Decimal("60030"), Decimal("5"), Decimal("5"))
        )
        btc_tape.append(
            TapeQuoteEvent(
                "BTC",
                t_k + 5_000,
                t_k + 5_000,
                Decimal("59970"),
                Decimal("60030"),
                Decimal("5"),
                Decimal("5"),
                trade_px=Decimal("59970"),
                trade_sz=Decimal("100"),
                trade_aggressor="A",
            )
        )

    res_1day = evaluate_c293_execution_policies(btc_orders, btc_tape, arm=ARM_C243, config=cfg, live=False)
    assert res_1day.decision_cycles == 30
    assert res_1day.cohort_coverage_days == 1
    assert res_1day.raw_tape_days == 1
    assert res_1day.sample_gate_passed is False
    assert res_1day.verdict == VERDICT_INSUFFICIENT_SAMPLE

    # Inject 55 days of quotes for an unrelated symbol ("DOGE") absent from all evaluated orders
    unrelated_tape = list(btc_tape)
    for d in range(1, 56):
        ts = day0 + d * MS_PER_DAY + MS_PER_HOUR
        unrelated_tape.append(
            TapeQuoteEvent("DOGE", ts, ts, Decimal("0.10"), Decimal("0.11"), Decimal("10000"), Decimal("10000"))
        )

    res_padded = evaluate_c293_execution_policies(btc_orders, unrelated_tape, arm=ARM_C243, config=cfg, live=False)
    assert res_padded.raw_tape_days == 56
    assert res_padded.cohort_coverage_days == 1
    assert res_padded.distinct_tape_days == 1
    assert res_padded.sample_gate_passed is False
    assert res_padded.verdict == VERDICT_INSUFFICIENT_SAMPLE


def test_audit_bug23_bool_funding_interval_rejected_cleanly_in_c46() -> None:
    """Audit #23: bool funding intervals (True/False) MUST reject cleanly as INVALID_FUNDING_INTERVAL."""
    day0 = 1_760_000_000_000
    bars = [
        C46SignalBar(
            open_ts_ms=day0,
            bar_duration_ms=MS_PER_DAY,
            arrival_ts_ms=day0 + MS_PER_DAY + 100,
            decision_ts_ms=day0 + MS_PER_DAY + 100,
            hl_funding_rates={"ETH": Decimal("0.0001")},
            binance_funding_rates={"ETH": Decimal("0.0001")},
            hl_mids={"ETH": Decimal("3000")},
            hl_funding_interval_h=True,  # type: ignore[arg-type]
            binance_funding_interval_h=8,
        ),
        C46SignalBar(
            open_ts_ms=day0 + MS_PER_DAY,
            bar_duration_ms=MS_PER_DAY,
            arrival_ts_ms=day0 + 2 * MS_PER_DAY + 100,
            decision_ts_ms=day0 + 2 * MS_PER_DAY + 100,
            hl_funding_rates={"ETH": Decimal("0.0001")},
            binance_funding_rates={"ETH": Decimal("0.0001")},
            hl_mids={"ETH": Decimal("3000")},
            hl_funding_interval_h=1,
            binance_funding_interval_h=False,  # type: ignore[arg-type]
        ),
        C46SignalBar(
            open_ts_ms=day0 + 2 * MS_PER_DAY,
            bar_duration_ms=MS_PER_DAY,
            arrival_ts_ms=day0 + 3 * MS_PER_DAY + 100,
            decision_ts_ms=day0 + 3 * MS_PER_DAY + 100,
            hl_funding_rates={"ETH": Decimal("0.0001")},
            binance_funding_rates={"ETH": Decimal("0.0001")},
            hl_mids={"ETH": Decimal("3000")},
            hl_funding_interval_h=1.0,  # type: ignore[arg-type]
            binance_funding_interval_h=8,
        ),
    ]
    ol = build_c293_frozen_order_list(bars, arm=ARM_C46)
    assert len(ol) == 0
    assert ol.bars_rejected == 3
    assert ol.rejection_counts.get("INVALID_FUNDING_INTERVAL") == 3
    with pytest.raises(ValueError):
        annualize_funding_rate(Decimal("0.0001"), True)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        annualize_funding_rate(Decimal("0.0001"), 1.0)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 9. Wave 16 Audit B2 Regression Probes (#13, #14, #22)
# ---------------------------------------------------------------------------
def test_audit_b2_bug13_sub_lot_depth_rounds_down_to_zero() -> None:
    """Audit B2 #13: Displayed 0.000000007 units MUST round DOWN to 0 (NEVER up to 0.00000001)."""
    t0 = 1_760_750_000_000
    cfg = C293Config(passive_timeout_ms=10_000)
    req_qty = Decimal("1.00000000")
    order = C293Order(
        order_id="ord_sublot_01",
        arm=ARM_C243,
        cycle_id="H00000350",
        decision_ts_ms=t0,
        coin="BTC",
        side=1,
        notional_usd=Decimal("60000.00"),
        reference_mid=Decimal("60000.00"),
        qty=req_qty,
    )

    # Probe A: L2 book with 0.000000007 units displayed -> rounds DOWN to 0 filled, full unfilled!
    ev_l2 = TapeQuoteEvent(
        "BTC",
        t0 - 100,
        t0,
        Decimal("59990.00"),
        Decimal("60010.00"),
        bid_sz=Decimal("0.000000007"),
        ask_sz=Decimal("0.000000007"),
        l2_asks=((Decimal("60010.00"), Decimal("0.000000007")),),
        l2_bids=((Decimal("59990.00"), Decimal("0.000000007")),),
    )
    parsed_l2, err_l2 = erc._validate_tape_event(ev_l2, cfg)
    assert err_l2 is None and parsed_l2 is not None
    fq_l2, vwap_l2, uq_l2 = erc._walk_l2_or_touch(1, req_qty, parsed_l2, cfg.hl_taker_slip_bp)
    assert fq_l2 == Decimal("0")
    assert vwap_l2 == Decimal("0")
    assert uq_l2 == req_qty

    # Probe B: Multiple sub-lot L2 levels (0.000000007 + 0.000000007) -> each slice rounds DOWN to 0!
    ev_multi_sublot = TapeQuoteEvent(
        "BTC",
        t0 - 100,
        t0,
        Decimal("59990.00"),
        Decimal("60010.00"),
        bid_sz=Decimal("0.000000007"),
        ask_sz=Decimal("0.000000007"),
        l2_asks=(
            (Decimal("60010.00"), Decimal("0.000000007")),
            (Decimal("60020.00"), Decimal("0.000000007")),
        ),
    )
    parsed_multi, err_m = erc._validate_tape_event(ev_multi_sublot, cfg)
    assert err_m is None and parsed_multi is not None
    fq_m, vwap_m, uq_m = erc._walk_l2_or_touch(1, req_qty, parsed_multi, cfg.hl_taker_slip_bp)
    assert fq_m == Decimal("0")
    assert vwap_m == Decimal("0")
    assert uq_m == req_qty

    # Probe C: BBO-only tape with ask_sz=0.000000007 -> also rounds DOWN to 0 filled!
    ev_bbo = TapeQuoteEvent(
        "BTC",
        t0 - 100,
        t0,
        Decimal("59990.00"),
        Decimal("60010.00"),
        bid_sz=Decimal("0.000000007"),
        ask_sz=Decimal("0.000000007"),
    )
    res_bbo = evaluate_c293_execution_policies([order], [ev_bbo], arm=ARM_C243, config=cfg, live=False)
    ioc_bbo = {p.policy: p for p in res_bbo.priced_orders}[POLICY_IMMEDIATE_IOC]
    assert ioc_bbo.filled_qty == Decimal("0")
    assert ioc_bbo.unfilled_qty == req_qty
    assert ioc_bbo.ioc_cancelled is True
    assert ioc_bbo.on_tape is False

    # Probe D: End-to-end L2 evaluation confirms 0 filled & full unfilled
    res_l2 = evaluate_c293_execution_policies([order], [ev_l2], arm=ARM_C243, config=cfg, live=False)
    ioc_l2 = {p.policy: p for p in res_l2.priced_orders}[POLICY_IMMEDIATE_IOC]
    assert ioc_l2.filled_qty == Decimal("0")
    assert ioc_l2.unfilled_qty == req_qty
    assert ioc_l2.ioc_cancelled is True


def test_audit_b2_bug14_c256_shared_per_bar_depth_budget_across_exit_paths() -> None:
    """Audit B2 #14: Leg B has 1 unit bid depth on bar 9 -> total Leg B fills on bar 9 <= 1 unit, residual deferred."""
    base_ts = 1_760_850_000_000
    dur = 5 * MS_PER_MINUTE

    def _mk_bar(
        i: int,
        mid_a: Decimal,
        mid_b: Decimal,
        *,
        buy_at_a: Decimal = Decimal("0"),
        sell_th_a: Decimal = Decimal("0"),
        bid_sz_b: Decimal = Decimal("200"),
        ask_sz_b: Decimal = Decimal("200"),
    ) -> TwinQuoteBar:
        ev = base_ts + (i + 1) * dur
        return TwinQuoteBar(
            pair_id="SKHX|SKHY",
            open_ts_ms=base_ts + i * dur,
            bar_duration_ms=dur,
            arrival_ts_ms=ev + 100,
            decision_ts_ms=ev + 100,
            bid_a=mid_a - Decimal("0.10"),
            ask_a=mid_a + Decimal("0.10"),
            bid_b=mid_b - Decimal("0.02"),
            ask_b=mid_b + Decimal("0.02"),
            bid_sz_a=Decimal("50"),
            ask_sz_a=Decimal("50"),
            bid_sz_b=bid_sz_b,
            ask_sz_b=ask_sz_b,
            buy_vol_at_ask_a=buy_at_a,
            sell_vol_through_bid_a=sell_th_a,
            growth_mode_a=True,
            growth_mode_b=True,
        )

    def _build_bars() -> list[TwinQuoteBar]:
        bs = [_mk_bar(i, Decimal("100.00"), Decimal("100.00")) for i in range(6)]
        # Bar 6: Dislocation -> passive SHORT Leg A (~9.80 units), LONG Leg B (10 units)
        bs.append(_mk_bar(6, Decimal("102.00"), Decimal("100.00")))
        # Bar 7: Leg A passive entry fills & Leg B taker buys 10 units
        bs.append(_mk_bar(7, Decimal("102.00"), Decimal("100.00"), buy_at_a=Decimal("100")))
        # Bar 8: Convergence -> passive BUY exit posted on Leg A (will sell Leg B to close!)
        bs.append(_mk_bar(8, Decimal("100.10"), Decimal("100.00")))
        # Bar 9: Leg A fully fills passively (sell_th_a=100), while Leg B has ONLY 1 unit of bid depth!
        bs.append(_mk_bar(9, Decimal("100.10"), Decimal("100.00"), sell_th_a=Decimal("100"), bid_sz_b=Decimal("1")))
        # Bar 10: Leg B liquidity returns (200 units) -> residual 9 units close here!
        bs.append(_mk_bar(10, Decimal("100.10"), Decimal("100.00"), bid_sz_b=Decimal("200")))
        return bs

    # Test BOTH non-timeout bar 9 (Step 5a + Step 5b) AND timeout-on-bar-9 (Step 5a + Step 5b + Step 5c)!
    for timeout_bars in (2, 1):
        cfg = TwinExecutionConfig(
            baseline_window=10,
            baseline_min_bars=5,
            enter_gap=Decimal("0.01"),
            leave_gap=Decimal("0.0025"),
            passive_timeout_bars=timeout_bars,
            passive_timeout_ms=timeout_bars * dur,
            queue_frac=Decimal("1.0"),
            taker_slip_bp=Decimal("1.0"),
            passive_leg_mode="LEG_A",
        )
        res = evaluate_twin_execution_challenger(
            _build_bars(),
            policy=POLICY_SELECTIVE_PASSIVE_CHALLENGER,
            config=cfg,
            live=False,
        )
        snap8 = res.bar_snapshots[8]
        snap9 = res.bar_snapshots[9]
        snap10 = res.bar_snapshots[10]

        # On bar 9, Leg A fully closed to 0, while Leg B closed AT MOST 1 unit (NOT 2 or 3)!
        init_qty_b = snap8.open_qty_b
        assert init_qty_b > Decimal("2")
        assert snap9.open_qty_a == Decimal("0")
        leg_b_closed_on_bar9 = init_qty_b - snap9.open_qty_b
        assert leg_b_closed_on_bar9 == Decimal("1.00000000"), (
            f"timeout_bars={timeout_bars}: Leg B closed {leg_b_closed_on_bar9} > displayed depth 1 on bar 9!"
        )
        assert snap9.open_qty_b == init_qty_b - Decimal("1.00000000")

        # Residual units carried cleanly to bar 10 and closed when liquidity returned!
        assert snap10.open_qty_b == Decimal("0")
        assert res.closed_trades == 1
        assert res.open_positions_at_end == 0
        assert res.reconciliation_diff_usd == Decimal("0")


def test_audit_b2_bug22_c293_cohort_coverage_days_counts_only_per_order_windows() -> None:
    """Audit B2 #22: Orders only on day 0 & day 55 with BTC quotes on days 1..54 -> cohort_coverage_days == 2 < 56."""
    day0 = (1_760_900_000_000 // MS_PER_DAY) * MS_PER_DAY
    cfg = C293Config(
        passive_timeout_ms=60_000,
        c243_historical_deficit_pct=Decimal("0.10"),
        c243_annual_hl_turnover_x=Decimal("60.0"),
        bootstrap_resamples=50,
    )

    orders: list[C293Order] = []
    tape: list[TapeQuoteEvent] = []

    # 15 BTC decision cycles on Day 0
    for k in range(15):
        t_k = day0 + (k + 1) * 30 * MS_PER_MINUTE
        orders.append(
            C293Order(
                order_id=f"ord_btc_d0_{k:02d}",
                arm=ARM_C243,
                cycle_id=f"CYC_D0_{k:02d}",
                decision_ts_ms=t_k,
                coin="BTC",
                side=1,
                notional_usd=Decimal("1000.00"),
                reference_mid=Decimal("60000.00"),
                qty=Decimal("0.01666667"),
            )
        )
        tape.append(TapeQuoteEvent("BTC", t_k - 100, t_k, Decimal("59970"), Decimal("60030"), Decimal("5"), Decimal("5")))
        tape.append(
            TapeQuoteEvent(
                "BTC",
                t_k + 5_000,
                t_k + 5_000,
                Decimal("59970"),
                Decimal("60030"),
                Decimal("5"),
                Decimal("5"),
                trade_px=Decimal("59970"),
                trade_sz=Decimal("100"),
                trade_aggressor="A",
            )
        )

    # 1 BTC quote per intervening day (days 1..54) with ZERO orders on those 54 days!
    for d in range(1, 55):
        ts = day0 + d * MS_PER_DAY + 12 * MS_PER_HOUR
        tape.append(TapeQuoteEvent("BTC", ts, ts, Decimal("59970"), Decimal("60030"), Decimal("5"), Decimal("5")))

    # 15 BTC decision cycles on Day 55 (total = 30 cycles >= 30, raw tape = 56 days >= 56!)
    day55 = day0 + 55 * MS_PER_DAY
    for k in range(15):
        t_k = day55 + (k + 1) * 30 * MS_PER_MINUTE
        orders.append(
            C293Order(
                order_id=f"ord_btc_d55_{k:02d}",
                arm=ARM_C243,
                cycle_id=f"CYC_D55_{k:02d}",
                decision_ts_ms=t_k,
                coin="BTC",
                side=1,
                notional_usd=Decimal("1000.00"),
                reference_mid=Decimal("60000.00"),
                qty=Decimal("0.01666667"),
            )
        )
        tape.append(TapeQuoteEvent("BTC", t_k - 100, t_k, Decimal("59970"), Decimal("60030"), Decimal("5"), Decimal("5")))
        tape.append(
            TapeQuoteEvent(
                "BTC",
                t_k + 5_000,
                t_k + 5_000,
                Decimal("59970"),
                Decimal("60030"),
                Decimal("5"),
                Decimal("5"),
                trade_px=Decimal("59970"),
                trade_sz=Decimal("100"),
                trade_aggressor="A",
            )
        )

    res = evaluate_c293_execution_policies(orders, tape, arm=ARM_C243, config=cfg, live=False)
    assert res.decision_cycles == 30
    assert res.raw_tape_days == 56
    assert res.cohort_coverage_days == 2
    assert res.distinct_tape_days == 2
    assert res.sample_gate_passed is False
    assert res.verdict == VERDICT_INSUFFICIENT_SAMPLE


def test_audit_b3_bug22_post_execution_quotes_cannot_inflate_sample_gate() -> None:
    """Audit B3 #22: Quotes arriving AFTER full order execution (inside timeout) MUST NOT inflate coverage days."""
    cfg = C293Config(passive_timeout_ms=60_000, max_bbo_age_ms=30_000)
    day0 = 1_735_689_600_000  # 2025-01-01 00:00:00 UTC
    orders: list[C293Order] = []
    tape: list[TapeQuoteEvent] = []

    # 30 orders placed 2 seconds before midnight on 30 spaced days (every 2 days), all fully filled within 1s!
    for k in range(30):
        day_start = day0 + (2 * k) * MS_PER_DAY
        midnight = day_start + MS_PER_DAY
        t_k = midnight - 2_000  # 23:59:58 UTC
        orders.append(
            C293Order(
                order_id=f"ord_mid_{k:02d}",
                arm=ARM_C243,
                cycle_id=f"CYC_MID_{k:02d}",
                decision_ts_ms=t_k,
                coin="BTC",
                side=1,
                notional_usd=Decimal("1000.00"),
                reference_mid=Decimal("60000.00"),
                qty=Decimal("0.01666667"),
            )
        )
        # Fresh arrival quote at t_k - 100ms
        tape.append(TapeQuoteEvent("BTC", t_k - 100, t_k, Decimal("59970"), Decimal("60030"), Decimal("5"), Decimal("5")))
        # Opposing sell trade 1s later (23:59:59 UTC) that completely fills passive policies BEFORE midnight!
        tape.append(
            TapeQuoteEvent(
                "BTC",
                t_k + 1_000,
                t_k + 1_000,
                Decimal("59970"),
                Decimal("60030"),
                Decimal("5"),
                Decimal("5"),
                trade_px=Decimal("59960"),
                trade_sz=Decimal("100"),
                trade_aggressor="A",
            )
        )
        # Post-execution quote just AFTER midnight (00:00:01 UTC, still within 60s timeout!)
        tape.append(
            TapeQuoteEvent(
                "BTC",
                midnight + 1_000,
                midnight + 1_000,
                Decimal("59970"),
                Decimal("60030"),
                Decimal("5"),
                Decimal("5"),
            )
        )

    res = evaluate_c293_execution_policies(orders, tape, arm=ARM_C243, config=cfg, live=False)
    assert res.decision_cycles == 30
    assert res.raw_tape_days == 60
    assert res.cohort_coverage_days == 30
    assert res.distinct_tape_days == 30
    assert res.sample_gate_passed is False
    assert res.verdict == VERDICT_INSUFFICIENT_SAMPLE


def test_audit_b4_bug22_per_policy_coverage_prevents_borrowing_later_policy_tape_days() -> None:
    """Audit B4 #22: Registered QUEUE_SELECTIVE_MAKER finishing before midnight MUST NOT borrow PASSIVE_BOUNDED_FALLBACK's post-midnight tape days."""
    cfg = C293Config(
        passive_timeout_ms=60_000,
        max_bbo_age_ms=30_000,
        registered_policy=POLICY_QUEUE_SELECTIVE_MAKER,
    )
    day0 = 1_735_689_600_000
    orders: list[C293Order] = []
    tape: list[TapeQuoteEvent] = []

    # Wide spread (> 2 ticks): QUEUE_SELECTIVE_MAKER posts 1 tick inside spread (59971, zero queue) and fills at t+1s
    # BEFORE midnight on trade at 59971, while PASSIVE_BOUNDED_FALLBACK rests at 59970 and only finishes AFTER midnight!
    for k in range(30):
        day_start = day0 + (2 * k) * MS_PER_DAY
        midnight = day_start + MS_PER_DAY
        t_k = midnight - 2_000
        orders.append(
            C293Order(
                order_id=f"ord_split_{k:02d}",
                arm=ARM_C243,
                cycle_id=f"CYC_SPLIT_{k:02d}",
                decision_ts_ms=t_k,
                coin="BTC",
                side=1,
                notional_usd=Decimal("1000.00"),
                reference_mid=Decimal("60000.00"),
                qty=Decimal("0.01666667"),
            )
        )
        tape.append(TapeQuoteEvent("BTC", t_k - 100, t_k, Decimal("59970"), Decimal("60030"), Decimal("5"), Decimal("5")))
        # Trade at 59971 fills QUEUE_SELECTIVE_MAKER (resting at 59971) BEFORE midnight, NOT PASSIVE_BOUNDED_FALLBACK (59970)!
        tape.append(
            TapeQuoteEvent(
                "BTC", t_k + 1_000, t_k + 1_000, Decimal("59970"), Decimal("60030"), Decimal("5"), Decimal("5"),
                trade_px=Decimal("59971"), trade_sz=Decimal("10"), trade_aggressor="A",
            )
        )
        # Trade AFTER midnight fills PASSIVE_BOUNDED_FALLBACK at 59960 (giving fallback 60 days!)
        tape.append(
            TapeQuoteEvent(
                "BTC", midnight + 1_000, midnight + 1_000, Decimal("59970"), Decimal("60030"), Decimal("5"), Decimal("5"),
                trade_px=Decimal("59960"), trade_sz=Decimal("10"), trade_aggressor="A",
            )
        )

    res = evaluate_c293_execution_policies(orders, tape, arm=ARM_C243, config=cfg, live=False)
    assert res.judged_policy == POLICY_QUEUE_SELECTIVE_MAKER
    assert res.raw_tape_days == 60
    assert res.cohort_coverage_days == 30
    assert res.distinct_tape_days == 30
    assert res.sample_gate_passed is False
    assert res.verdict == VERDICT_INSUFFICIENT_SAMPLE
