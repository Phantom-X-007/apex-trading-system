"""Comprehensive offline pytest suite for Wave 32-A Universal Autonomous Pod & Composable Multi-Stack Runtime."""
from __future__ import annotations

import ast
import copy
import json
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path

import pytest

from apex import composable_pod_stack_runtime as rt
from apex.composable_pod_stack_runtime import (
    ACTION_FLATTEN,
    ACTION_HALT,
    ACTION_NORMAL,
    ACTION_REDUCE_ONLY,
    AutonomousPodUnit,
    ComposableStackOrchestrator,
    CrossDeskVetoBus,
    DRIFT_PROGRAM_ID,
    KAMINO_U64_MAX,
    MODE_PAUSED,
    MODE_SHADOW_OBSERVE,
    MODE_STACKED_FEDERATED,
    MODE_STANDALONE,
    PRESET_CARRY_FADE_CORE,
    PRESET_CROSS_EXCHANGE_GAP_STACK,
    PRESET_CUSTOM_SELECT,
    PRESET_FULL_10_DESK_MASTER_FUND,
    PRESET_SOLO_POD,
    PRESET_ZERO_CAP_MEV_ARB_STACK,
    PodSafetyRefusalError,
    PodSelfManager,
    PodStackValidationError,
    SAMPLE_NOW_MS,
    SCHEMA,
    STACK_PRESETS,
    STATE_HEALTHY,
    STATE_REDUCE_ONLY_EXIT,
    STATE_SELF_STOPPED_DD,
    STATE_THROTTLED,
    VetoBusInputs,
    build_composable_pod_stack_snapshot,
    discover_apex_estate,
    find_viewer_safety_violations,
    prove_causality_prefix_sha256,
    run_mixed_mode_execution_proof,
    verify_composable_pod_stack_snapshot,
)

NOW = SAMPLE_NOW_MS
ROOT = Path(__file__).resolve().parents[1]


def _make_pod(
    *,
    pod_id: str = "pod_alpha",
    category: str = "strategy",
    desk_id: str = "carry",
    venues: tuple[str, ...] = ("hyperliquid", "binance"),
    allocated_capital_usd: D = D("100000"),
    execution_mode: str = MODE_STANDALONE,
    max_drawdown_pct: D = D("10.0"),
    daily_loss_limit_pct: D = D("3.0"),
    alpha_half_life_sec: D = D("3600"),
    desired_positions: dict[str, D] | None = None,
    current_positions: dict[str, D] | None = None,
    equity_usd: D | None = None,
    peak_equity_usd: D | None = None,
    daily_pnl_usd: D = D("0"),
    max_leverage: D = D("2.0"),
    telemetry_ts_ms: int = NOW - 5_000,
    max_telemetry_age_ms: int = 60_000,
    action_mode: str = ACTION_NORMAL,
    zero_capital_atomic: bool = False,
    atomic_notional_cap_usd: D = D("0"),
    flash_lender: str | None = None,
    flash_fee_bp: D | None = None,
    flash_loan_fee_sf: int | None = None,
    option_exercise_style: str | None = None,
    mt5_account_mode: str | None = None,
    factor_exposures: dict[str, D] | None = None,
) -> AutonomousPodUnit:
    return AutonomousPodUnit(
        pod_id=pod_id,
        display_name=f"Test {pod_id}",
        category=category,
        desk_id=desk_id,
        venues=venues,
        allocated_capital_usd=allocated_capital_usd,
        execution_mode=execution_mode,
        max_drawdown_pct=max_drawdown_pct,
        daily_loss_limit_pct=daily_loss_limit_pct,
        alpha_half_life_sec=alpha_half_life_sec,
        desired_positions={} if desired_positions is None else desired_positions,
        current_positions={} if current_positions is None else current_positions,
        equity_usd=equity_usd,
        peak_equity_usd=peak_equity_usd,
        daily_pnl_usd=daily_pnl_usd,
        max_leverage=max_leverage,
        telemetry_ts_ms=telemetry_ts_ms,
        max_telemetry_age_ms=max_telemetry_age_ms,
        action_mode=action_mode,
        zero_capital_atomic=zero_capital_atomic,
        atomic_notional_cap_usd=atomic_notional_cap_usd,
        flash_lender=flash_lender,
        flash_fee_bp=flash_fee_bp,
        flash_loan_fee_sf=flash_loan_fee_sf,
        option_exercise_style=option_exercise_style,
        mt5_account_mode=mt5_account_mode,
        factor_exposures={} if factor_exposures is None else factor_exposures,
    )


# ---------------------------------------------------------------------------
# 1. Constitutional Lane A Purity & Fail-Closed Validation
# ---------------------------------------------------------------------------


def test_constitutional_lane_a_markers_and_ast_zero_live_imports():
    assert rt.PAPER_SHADOW_ONLY is True
    assert rt.LIVE_ORDER_CAPABLE is False
    assert rt.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert SCHEMA == "apex.composable_pod_stack.v1"

    src = (ROOT / "apex" / "composable_pod_stack_runtime.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    forbidden = {
        "apex.live",
        "ccxt",
        "web3",
        "eth_account",
        "hyperliquid",
        "solana",
        "solders",
        "keyring",
        "subprocess",
        "urllib",
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not any(alias.name == f or alias.name.startswith(f + ".") for f in forbidden), alias.name
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert not any(mod == f or mod.startswith(f + ".") for f in forbidden), mod


def test_fail_closed_validation_rejects_floats_nan_inf_duplicates_and_capital_overalloc():
    # Raw float capital rejected
    bad_float_pod = _make_pod(allocated_capital_usd=10000.0)  # type: ignore[arg-type]
    with pytest.raises(PodStackValidationError) as exc:
        PodSelfManager.evaluate_pod(bad_float_pod, now_ms=NOW)
    assert exc.value.code == "INVALID_DECIMAL_TYPE"

    # NaN / Inf rejected
    for bad_val in (D("NaN"), D("sNaN"), D("Infinity"), D("-Infinity")):
        pod = _make_pod(desired_positions={"BTC": bad_val})
        with pytest.raises(PodStackValidationError) as exc2:
            PodSelfManager.evaluate_pod(pod, now_ms=NOW)
        assert exc2.value.code == "NON_FINITE_DECIMAL"

    # Duplicate pod_id rejected
    p1 = _make_pod(pod_id="dup_pod", desired_positions={"BTC": D("1000")})
    with pytest.raises(PodStackValidationError) as exc3:
        ComposableStackOrchestrator.run_cycle(
            [p1, p1],
            mid_prices_usd={"BTC": D("100000")},
            total_equity_usd=D("500000"),
            now_ms=NOW,
        )
    assert exc3.value.code == "DUPLICATE_POD_ID"

    # Capital conservation violation rejected
    p2 = _make_pod(pod_id="big_pod", allocated_capital_usd=D("120000"), desired_positions={"BTC": D("5000")})
    with pytest.raises(PodStackValidationError) as exc4:
        ComposableStackOrchestrator.run_cycle(
            [p2],
            mid_prices_usd={"BTC": D("100000")},
            total_equity_usd=D("100000"),
            now_ms=NOW,
        )
    assert exc4.value.code == "CAPITAL_CONSERVATION_VIOLATION"

    # Missing verifiable mid price rejected fail-closed
    p3 = _make_pod(pod_id="no_mid_pod", desired_positions={"UNKNOWN_COIN": D("5000")})
    with pytest.raises(PodStackValidationError) as exc5:
        ComposableStackOrchestrator.run_cycle(
            [p3],
            mid_prices_usd={"BTC": D("100000")},
            total_equity_usd=D("100000"),
            now_ms=NOW,
        )
    assert exc5.value.code == "MISSING_VERIFIABLE_MID_PRICE"


# ---------------------------------------------------------------------------
# 2. Standalone Pod Self-Management (DD, Daily Loss, Stale, Leverage, Reduce-Only Immunity)
# ---------------------------------------------------------------------------


def test_pod_self_manager_healthy_and_soft_throttle():
    # Healthy pod passes desires cleanly
    healthy = _make_pod(
        current_positions={"BTC": D("10000")},
        desired_positions={"BTC": D("25000"), "ETH": D("-15000")},
    )
    ev = PodSelfManager.evaluate_pod(healthy, now_ms=NOW)
    assert ev.self_state == STATE_HEALTHY
    assert ev.self_risk_scale == D("1")
    assert ev.approved_deltas == {"BTC": D("15000"), "ETH": D("-15000")}

    # Soft throttle: 6% DD vs 10% limit (>= 50% ratio) -> scales risk additions by 0.50x, keeps reductions 100%!
    throttled = _make_pod(
        allocated_capital_usd=D("100000"),
        peak_equity_usd=D("100000"),
        equity_usd=D("94000"),  # 6% DD
        current_positions={"BTC": D("20000"), "ETH": D("10000")},
        desired_positions={"BTC": D("8000"), "ETH": D("20000")},  # BTC reduces (-12k), ETH adds (+10k)
    )
    ev_t = PodSelfManager.evaluate_pod(throttled, now_ms=NOW)
    assert ev_t.self_state == STATE_THROTTLED
    assert ev_t.self_risk_scale == D("0.50")
    assert ev_t.approved_targets["BTC"] == D("8000")  # Reduction NEVER weakened
    assert ev_t.approved_deltas["BTC"] == D("-12000")
    assert "BTC" in ev_t.reduce_only_symbols
    assert ev_t.approved_targets["ETH"] == D("15000")  # +10k addition throttled by 0.50 -> +5k
    assert ev_t.approved_deltas["ETH"] == D("5000")


def test_pod_self_manager_dd_stop_daily_loss_and_stale_fail_closed_preserve_reduce_only_immunity():
    # 1. Max drawdown breach -> SELF_STOPPED_DD blocks new risk & flips, NEVER blocks reduce_only exits!
    dd_pod = _make_pod(
        allocated_capital_usd=D("100000"),
        peak_equity_usd=D("100000"),
        equity_usd=D("89500"),  # 10.5% DD >= 10% max
        current_positions={"BTC": D("20000"), "ETH": D("10000"), "SOL": D("0")},
        desired_positions={
            "BTC": D("5000"),     # pure reduction (-15k) -> MUST PASS
            "ETH": D("-8000"),    # flip across zero -> clamped to 0 (-10k reduce_only passes, -8k short blocked!)
            "SOL": D("12000"),    # new risk -> BLOCKED (0)
        },
    )
    ev_dd = PodSelfManager.evaluate_pod(dd_pod, now_ms=NOW)
    assert ev_dd.self_state == STATE_SELF_STOPPED_DD
    assert "POD_MAX_DRAWDOWN_BREACH" in ev_dd.reasons
    assert ev_dd.approved_targets["BTC"] == D("5000")
    assert ev_dd.approved_deltas["BTC"] == D("-15000")
    assert ev_dd.approved_targets["ETH"] == D("0")
    assert ev_dd.approved_deltas["ETH"] == D("-10000")
    assert ev_dd.approved_targets["SOL"] == D("0")
    assert "SOL" not in ev_dd.approved_deltas
    assert ev_dd.reduce_only_symbols == frozenset({"BTC", "ETH"})

    # 2. Daily loss breach -> SELF_STOPPED_DD
    daily_pod = _make_pod(
        allocated_capital_usd=D("100000"),
        daily_pnl_usd=D("-3200"),  # 3.2% >= 3.0% daily limit
        current_positions={"BTC": D("-15000")},
        desired_positions={"BTC": D("0"), "ETH": D("10000")},
    )
    ev_dl = PodSelfManager.evaluate_pod(daily_pod, now_ms=NOW)
    assert ev_dl.self_state == STATE_SELF_STOPPED_DD
    assert "POD_DAILY_LOSS_LIMIT_BREACH" in ev_dl.reasons
    assert ev_dl.approved_deltas == {"BTC": D("15000")}  # closing short to 0 unblocked!
    assert "BTC" in ev_dl.reduce_only_symbols

    # 3. Stale telemetry -> fail closed (REDUCE_ONLY_EXIT), blocks additions, NEVER blocks reduce_only
    stale_pod = _make_pod(
        telemetry_ts_ms=NOW - 120_000,
        max_telemetry_age_ms=60_000,
        current_positions={"BTC": D("10000")},
        desired_positions={"BTC": D("0"), "ETH": D("15000")},
    )
    ev_stale = PodSelfManager.evaluate_pod(stale_pod, now_ms=NOW)
    assert ev_stale.stale_fail_closed is True
    assert ev_stale.self_state == STATE_REDUCE_ONLY_EXIT
    assert "STALE_TELEMETRY_FAIL_CLOSED" in ev_stale.reasons
    assert ev_stale.approved_deltas == {"BTC": D("-10000")}
    assert "BTC" in ev_stale.reduce_only_symbols

    # 4. Future-dated telemetry -> fail closed too
    future_pod = _make_pod(
        telemetry_ts_ms=NOW + 5_000,
        desired_positions={"BTC": D("10000")},
    )
    ev_fut = PodSelfManager.evaluate_pod(future_pod, now_ms=NOW)
    assert ev_fut.stale_fail_closed is True
    assert "FUTURE_TELEMETRY_FAIL_CLOSED" in ev_fut.reasons
    assert ev_fut.approved_deltas == {}


def test_halt_flatten_reduce_only_and_leverage_cap_immunity():
    # Global FLATTEN forces full exit to 0 even on PAUSED/stale/DD-breached pod
    stressed_pod = _make_pod(
        execution_mode=MODE_PAUSED,
        equity_usd=D("80000"),
        peak_equity_usd=D("100000"),
        telemetry_ts_ms=NOW - 500_000,
        current_positions={"BTC": D("30000"), "ETH": D("-15000")},
        desired_positions={"BTC": D("40000"), "ETH": D("-20000")},
    )
    ev_flat = PodSelfManager.evaluate_pod(stressed_pod, now_ms=NOW, global_action_mode=ACTION_FLATTEN)
    assert ev_flat.self_state == STATE_REDUCE_ONLY_EXIT
    assert ev_flat.approved_targets == {"BTC": D("0"), "ETH": D("0")}
    assert ev_flat.approved_deltas == {"BTC": D("-30000"), "ETH": D("15000")}
    assert ev_flat.reduce_only_symbols == frozenset({"BTC", "ETH"})

    # Global HALT allows explicit reduce_only trim while blocking additions
    halt_pod = _make_pod(
        current_positions={"BTC": D("20000"), "ETH": D("10000")},
        desired_positions={"BTC": D("5000"), "ETH": D("18000")},
    )
    ev_halt = PodSelfManager.evaluate_pod(halt_pod, now_ms=NOW, global_action_mode=ACTION_HALT)
    assert ev_halt.self_state == STATE_REDUCE_ONLY_EXIT
    assert ev_halt.approved_deltas == {"BTC": D("-15000")}
    assert ev_halt.approved_targets["ETH"] == D("10000")

    # Leverage cap strictly caps risk additions (<= max_gross) without ever shrinking reduce-only exit
    lev_pod = _make_pod(
        allocated_capital_usd=D("50000"),
        max_leverage=D("2.0"),  # max_gross = 100,000
        current_positions={"BTC": D("70000")},
        desired_positions={"BTC": D("40000"), "ETH": D("90000")},  # BTC reduces to 40k (immune), ETH wants 90k -> capped to 60k
    )
    ev_lev = PodSelfManager.evaluate_pod(lev_pod, now_ms=NOW)
    assert "POD_LEVERAGE_CAP_SCALED" in ev_lev.reasons
    assert ev_lev.approved_targets["BTC"] == D("40000")
    assert ev_lev.approved_targets["ETH"] == D("60000")
    assert ev_lev.standalone_post_gross_usd <= D("100000")


# ---------------------------------------------------------------------------
# 3. Stacked Federated Crossing, Exact Decimal Conservation & Attribution
# ---------------------------------------------------------------------------


def test_stacked_federated_exact_decimal_conservation_and_fee_savings():
    # Pod A wants +$60k BTC (half-life 600s), Pod B wants -$40k BTC (1800s), Pod D wants +$20k BTC (3600s)
    # Gross buy = 80k, gross sell = 40k, gross turnover = 120k
    # Internal crossed one-side = 40k (gross crossed = 80k), net external = +40k BUY
    # FIFO by alpha_half_life_sec: Pod A matches 40k against Pod B -> Pod A residual +20k, Pod B residual 0, Pod D residual +20k
    mids = {"BTC": D("100000")}
    pod_a = _make_pod(
        pod_id="pod_fast_alpha",
        execution_mode=MODE_STACKED_FEDERATED,
        venues=("hyperliquid",),
        alpha_half_life_sec=D("600"),
        desired_positions={"BTC": D("60000")},
    )
    pod_b = _make_pod(
        pod_id="pod_short_carry",
        execution_mode=MODE_STACKED_FEDERATED,
        venues=("binance",),
        alpha_half_life_sec=D("1800"),
        desired_positions={"BTC": D("-40000")},
    )
    pod_d = _make_pod(
        pod_id="pod_slow_trend",
        execution_mode=MODE_STACKED_FEDERATED,
        venues=("binance",),
        alpha_half_life_sec=D("3600"),
        desired_positions={"BTC": D("20000")},
    )

    res = ComposableStackOrchestrator.run_cycle(
        [pod_a, pod_b, pod_d],
        mid_prices_usd=mids,
        total_equity_usd=D("400000"),
        now_ms=NOW,
    )
    fed = res["federated_layer"]
    assert res["capital_conservation"]["conserved"] is True
    assert D(fed["gross_turnover_usd"]) == D("120000")
    assert D(fed["internal_crossed_one_side_usd"]) == D("40000")
    assert D(fed["internal_crossed_gross_usd"]) == D("80000")
    assert D(fed["abs_net_external_usd"]) == D("40000")
    assert D(fed["internal_crossed_gross_usd"]) + D(fed["abs_net_external_usd"]) == D(fed["gross_turnover_usd"])
    assert fed["quantity_conservation_ok"] is True
    assert fed["cost_conservation_ok"] is True

    # FIFO priority check: pod_fast_alpha crossed $40k with pod_short_carry
    assert len(fed["internal_cross_fills"]) == 1
    fill = fed["internal_cross_fills"][0]
    assert fill["buy_pod_id"] == "pod_fast_alpha"
    assert fill["sell_pod_id"] == "pod_short_carry"
    assert D(fill["notional_usd"]) == D("40000")
    assert D(fill["quantity"]) == D("0.4")
    assert fill["external_fee_bp"] == "0"

    # Optimal residual venue selected: hyperliquid (6.5 bp) beats binance (7.0 bp) for BTC!
    assert "hyperliquid" in fed["external_tickets_by_venue"]
    assert len(fed["external_tickets_by_venue"]["hyperliquid"]) == 1
    ticket = fed["external_tickets_by_venue"]["hyperliquid"][0]
    assert ticket["side"] == "BUY"
    assert D(ticket["notional_usd"]) == D("40000")
    assert ticket["contributing_pod_ids"] == ["pod_fast_alpha", "pod_slow_trend"]

    # Exact fee/spread math:
    # Standalone costs:
    #   pod_fast_alpha (HL 6.5bp): 60,000 * 6.5 / 10000 = $39.00
    #   pod_short_carry (BN 7.0bp): 40,000 * 7.0 / 10000 = $28.00
    #   pod_slow_trend (BN 7.0bp): 20,000 * 7.0 / 10000 = $14.00
    #   Total standalone = $81.00
    # Crossing savings:
    #   pod_fast_alpha: 40,000 * 6.5 / 10000 = $26.00
    #   pod_short_carry: 40,000 * 7.0 / 10000 = $28.00
    #   Total crossing saved = $54.00
    # Routing savings on residual (pod_slow_trend routed via HL 6.5bp instead of BN 7.0bp):
    #   20,000 * 0.5 / 10000 = $1.00
    # Federated external cost (40,000 on HL 6.5bp) = $26.00
    # Verify exact identity: $54 + $1 + $26 == $81!
    assert D(fed["standalone_estimated_cost_usd"]) == D("81.0000")
    assert D(fed["crossing_fee_spread_saved_usd"]) == D("54.0000")
    assert D(fed["routing_fee_spread_saved_usd"]) == D("1.0000")
    assert D(fed["fee_spread_saved_usd"]) == D("55.0000")
    assert D(fed["federated_external_cost_usd"]) == D("26.0000")

    # Per-pod standalone attribution ledger preserved for every pod
    ledgers = {r["pod_id"]: r for r in res["pod_ledgers"]}
    assert D(ledgers["pod_fast_alpha"]["internal_crossed_usd"]) == D("40000")
    assert D(ledgers["pod_fast_alpha"]["external_residual_usd"]) == D("20000")
    assert D(ledgers["pod_short_carry"]["internal_crossed_usd"]) == D("40000")
    assert D(ledgers["pod_short_carry"]["external_residual_usd"]) == D("0")
    assert D(ledgers["pod_slow_trend"]["internal_crossed_usd"]) == D("0")
    assert D(ledgers["pod_slow_trend"]["external_residual_usd"]) == D("20000")
    assert all(r["per_pod_quantity_conservation_ok"] for r in ledgers.values())

    # Collateral recycling & net leverage reduction > 0
    assert D(fed["net_leverage"]) < D(fed["gross_leverage"])
    assert D(fed["collateral_recycled_usd"]) > D("0")
    assert D(fed["diversification_multiplier"]) > D("1.0000")


def test_federated_emergency_flatten_crosses_opposing_books_and_never_blocks():
    # Pod 1 holds +$30k BTC, Pod 2 holds -$18k BTC; global FLATTEN crosses $18k internally and sells $12k externally as reduce_only=True
    p1 = _make_pod(
        pod_id="flat_long",
        execution_mode=MODE_STACKED_FEDERATED,
        current_positions={"BTC": D("30000")},
        desired_positions={"BTC": D("35000")},
    )
    p2 = _make_pod(
        pod_id="flat_short",
        execution_mode=MODE_STACKED_FEDERATED,
        current_positions={"BTC": D("-18000")},
        desired_positions={"BTC": D("-20000")},
    )
    res = ComposableStackOrchestrator.run_cycle(
        [p1, p2],
        mid_prices_usd={"BTC": D("100000")},
        total_equity_usd=D("250000"),
        now_ms=NOW,
        veto_inputs=VetoBusInputs(global_action_mode=ACTION_FLATTEN),
    )
    fed = res["federated_layer"]
    assert D(fed["internal_crossed_one_side_usd"]) == D("18000")
    assert D(fed["abs_net_external_usd"]) == D("12000")
    ticket = fed["external_tickets_by_venue"]["hyperliquid"][0]
    assert ticket["side"] == "SELL"
    assert ticket["reduce_only"] is True
    for ledger in res["pod_ledgers"]:
        assert ledger["post_positions_usd"] == {}


def test_orthogonal_factor_neutralization_emits_exact_hedge():
    p1 = _make_pod(
        pod_id="fac_1",
        execution_mode=MODE_STACKED_FEDERATED,
        desired_positions={"BTC": D("50000")},
        factor_exposures={"BTC_BETA": D("0.80")},
    )
    p2 = _make_pod(
        pod_id="fac_2",
        execution_mode=MODE_STACKED_FEDERATED,
        desired_positions={"ETH": D("40000")},
        factor_exposures={"BTC_BETA": D("0.50")},
    )
    # Net BTC_BETA exposure = 50k*0.8 + 40k*0.5 = $60,000 vs cap $25,000 -> hedge -$35,000 BTC
    res = ComposableStackOrchestrator.run_cycle(
        [p1, p2],
        mid_prices_usd={"BTC": D("100000"), "ETH": D("3000")},
        total_equity_usd=D("250000"),
        now_ms=NOW,
        veto_inputs=VetoBusInputs(max_net_factor_exposure_usd={"BTC_BETA": D("25000")}),
    )
    fn = res["federated_layer"]["factor_neutralization"]
    assert D(fn["pre_net_factor_exposures_usd"]["BTC_BETA"]) == D("60000")
    assert len(fn["neutralization_hedges"]) == 1
    hedge = fn["neutralization_hedges"][0]
    assert hedge["proxy_symbol"] == "BTC"
    assert hedge["side"] == "SELL"
    assert D(hedge["hedge_signed_notional_usd"]) == D("-35000")
    assert D(fn["post_net_factor_exposures_usd"]["BTC_BETA"]) == D("25000")


# ---------------------------------------------------------------------------
# 4. Shared Cross-Desk Veto Bus (O4, R2 Box Stress, C04/C11, Drift, Kamino 0-bp)
# ---------------------------------------------------------------------------


def test_cross_desk_veto_bus_o4_and_r2_box_stress_100bp_and_130bp():
    mids = {"BTC": D("100000"), "JELLY": D("1"), "ETH": D("3000")}
    pod = _make_pod(
        pod_id="fed_multi",
        execution_mode=MODE_STACKED_FEDERATED,
        current_positions={"JELLY": D("5000"), "BTC": D("10000"), "ETH": D("10000")},
        desired_positions={
            "JELLY": D("9000"),   # O4 attacked -> MUST force flatten to 0 (-5k reduce_only)
            "BTC": D("30000"),    # +20k risk addition -> scaled by R2 multiplier
            "ETH": D("4000"),     # -6k pure reduction -> NEVER scaled or blocked!
        },
    )

    # Stress >= 100 bp -> 0.50x on risk additions, O4 forces JELLY flatten
    res_100 = ComposableStackOrchestrator.run_cycle(
        [pod],
        mid_prices_usd=mids,
        total_equity_usd=D("200000"),
        now_ms=NOW,
        veto_inputs=VetoBusInputs(
            o4_attacked_symbols=frozenset({"JELLY"}),
            r2_box_stress_bp=D("105"),
        ),
    )
    assert res_100["veto_bus"]["summary"]["r2_box_stress_multiplier"] == "0.5000"
    assert res_100["veto_bus"]["summary"]["r2_box_stress_regime"] == "R2_BOX_STRESS_CUT_100BP"
    assert res_100["veto_bus"]["summary"]["r3_box_borrow_auto_cut"] is True
    ledger_100 = res_100["pod_ledgers"][0]
    assert "JELLY" not in ledger_100["post_positions_usd"]  # Flattened to 0!
    assert D(ledger_100["post_positions_usd"]["BTC"]) == D("20000")  # 10k + 20k * 0.50
    assert D(ledger_100["post_positions_usd"]["ETH"]) == D("4000")   # reduction untouched!
    assert "JELLY" in ledger_100["reduce_only_symbols"]
    assert "ETH" in ledger_100["reduce_only_symbols"]

    # Stress >= 130 bp -> 0.25x Oct-2008 crisis cut
    res_130 = ComposableStackOrchestrator.run_cycle(
        [pod],
        mid_prices_usd=mids,
        total_equity_usd=D("200000"),
        now_ms=NOW,
        veto_inputs=VetoBusInputs(
            o4_attacked_symbols=frozenset({"JELLY"}),
            r2_box_stress_bp=D("135"),
        ),
    )
    assert res_130["veto_bus"]["summary"]["r2_box_stress_multiplier"] == "0.2500"
    assert res_130["veto_bus"]["summary"]["r2_box_stress_regime"] == "R2_BOX_STRESS_CRISIS_130BP"
    ledger_130 = res_130["pod_ledgers"][0]
    assert D(ledger_130["post_positions_usd"]["BTC"]) == D("15000")  # 10k + 20k * 0.25
    assert D(ledger_130["post_positions_usd"]["ETH"]) == D("4000")   # reduction still untouched!


def test_drift_hard_block_and_kamino_zero_bp_refusal_and_marginfi_zero_bp_allowed():
    mids = {"SOL": D("200"), "BTC": D("100000")}

    # 1. Drift venue & Drift program ID hard-blocked for risk additions, reduce_only unwind still permitted
    drift_pod = _make_pod(
        pod_id="illegal_drift_pod",
        execution_mode=MODE_STACKED_FEDERATED,
        venues=("drift_v2",),
        current_positions={"SOL": D("5000")},
        desired_positions={"SOL": D("0"), "BTC": D("10000")},  # SOL unwind allowed, BTC open blocked!
    )
    with pytest.raises(PodSafetyRefusalError) as exc_d:
        CrossDeskVetoBus.assert_protocol_safety(drift_pod)
    assert exc_d.value.code == "DRIFT_PROTOCOL_HARD_BLOCKED"

    drift_prog_pod = _make_pod(pod_id="drift_prog", venues=(DRIFT_PROGRAM_ID,))
    with pytest.raises(PodSafetyRefusalError) as exc_dp:
        CrossDeskVetoBus.assert_protocol_safety(drift_prog_pod)
    assert exc_dp.value.code == "DRIFT_PROTOCOL_HARD_BLOCKED"

    res_d = ComposableStackOrchestrator.run_cycle(
        [drift_pod],
        mid_prices_usd=mids,
        total_equity_usd=D("150000"),
        now_ms=NOW,
    )
    ledger_d = res_d["pod_ledgers"][0]
    assert "DRIFT_PROTOCOL_HARD_BLOCKED" in ledger_d["veto_codes"]
    assert ledger_d["post_positions_usd"] == {}  # BTC opening blocked, SOL reduce_only close succeeded!
    assert ledger_d["reduce_only_symbols"] == ["SOL"]

    # 2. Kamino 0-bp flash fee hard-refused (and flash_loan_fee_sf == u64::MAX refused)
    kamino_zero_pod = _make_pod(
        pod_id="illegal_kamino_0bp",
        execution_mode=MODE_STACKED_FEDERATED,
        venues=("solana_jito",),
        allocated_capital_usd=D("0"),
        zero_capital_atomic=True,
        atomic_notional_cap_usd=D("50000"),
        flash_lender="kamino",
        flash_fee_bp=D("0"),
        desired_positions={"SOL": D("10000")},
    )
    with pytest.raises(PodSafetyRefusalError) as exc_k:
        CrossDeskVetoBus.assert_protocol_safety(kamino_zero_pod)
    assert exc_k.value.code == "KAMINO_ZERO_FLASH_FEE_UNVERIFIED"

    res_k = ComposableStackOrchestrator.run_cycle(
        [kamino_zero_pod],
        mid_prices_usd=mids,
        total_equity_usd=D("5000"),
        now_ms=NOW,
    )
    assert "KAMINO_ZERO_FLASH_FEE_UNVERIFIED" in res_k["pod_ledgers"][0]["veto_codes"]
    assert res_k["pod_ledgers"][0]["post_positions_usd"] == {}

    kamino_disabled_pod = replace(kamino_zero_pod, pod_id="kamino_disabled", flash_fee_bp=D("1"), flash_loan_fee_sf=KAMINO_U64_MAX)
    with pytest.raises(PodSafetyRefusalError) as exc_kd:
        CrossDeskVetoBus.assert_protocol_safety(kamino_disabled_pod)
    assert exc_kd.value.code == "KAMINO_FLASH_LOAN_DISABLED"

    # 3. Kamino explicit non-zero reserve fee (>= 1 bp) & verified MarginFi V2 0 bp are ALLOWED!
    kamino_valid = replace(kamino_zero_pod, pod_id="kamino_valid_1bp", flash_fee_bp=D("1"))
    marginfi_valid = replace(
        kamino_zero_pod,
        pod_id="marginfi_v2_0bp",
        flash_lender="solana_marginfi_v2_0bp",
        flash_fee_bp=D("0"),
    )
    CrossDeskVetoBus.assert_protocol_safety(kamino_valid)
    CrossDeskVetoBus.assert_protocol_safety(marginfi_valid)

    # 4. MT5 live & American option guards refused fail-closed
    mt5_live = _make_pod(pod_id="mt5_live_bad", mt5_account_mode="LIVE")
    with pytest.raises(PodSafetyRefusalError) as exc_m:
        CrossDeskVetoBus.assert_protocol_safety(mt5_live)
    assert exc_m.value.code == "LIVE_MT5_FORBIDDEN"

    amer_opt = _make_pod(pod_id="amer_opt_bad", option_exercise_style="AMERICAN")
    with pytest.raises(PodSafetyRefusalError) as exc_a:
        CrossDeskVetoBus.assert_protocol_safety(amer_opt)
    assert exc_a.value.code == "AMERICAN_OPTION_ASSIGNMENT_RISK"


# ---------------------------------------------------------------------------
# 5. Simultaneous Mixed-Mode Execution & Strict Isolation Proof
# ---------------------------------------------------------------------------


def test_mixed_mode_execution_proof_and_adversarial_isolation():
    proof = run_mixed_mode_execution_proof(now_ms=NOW)
    assert proof["capital_conservation_ok"] is True
    assert proof["quantity_conservation_ok"] is True
    assert proof["pod_c_strict_isolation_ok"] is True
    assert proof["federated_crossing_savings_positive"] is True
    assert proof["all_proofs_passed"] is True
    assert proof["pod_c_joint_isolation_digest_sha256"] == proof["pod_c_solo_isolation_digest_sha256"]

    # Adversarial check: hitting the federated group with massive position swings + O4 + R2 stress
    # MUST NOT alter STANDALONE Pod C's isolated digest or tickets!
    mids = {"BTC": D("100000"), "ETH": D("3000"), "SOL": D("200")}
    pod_c = _make_pod(
        pod_id="iso_pod_c",
        execution_mode=MODE_STANDALONE,
        venues=("hyperliquid",),
        allocated_capital_usd=D("50000"),
        desired_positions={"BTC": D("12000"), "SOL": D("-8000")},
    )
    pod_a_calm = _make_pod(
        pod_id="fed_a",
        execution_mode=MODE_STACKED_FEDERATED,
        allocated_capital_usd=D("100000"),
        desired_positions={"BTC": D("-12000"), "ETH": D("15000")},
    )
    pod_a_storm = replace(pod_a_calm, desired_positions={"BTC": D("-95000"), "ETH": D("-40000")})

    run_calm = ComposableStackOrchestrator.run_cycle(
        [pod_a_calm, pod_c],
        mid_prices_usd=mids,
        total_equity_usd=D("200000"),
        now_ms=NOW,
    )
    run_storm = ComposableStackOrchestrator.run_cycle(
        [pod_a_storm, pod_c],
        mid_prices_usd=mids,
        total_equity_usd=D("200000"),
        now_ms=NOW,
        veto_inputs=VetoBusInputs(
            o4_attacked_symbols=frozenset({"BTC"}),
            r2_box_stress_bp=D("140"),
        ),
    )
    c_calm = next(r for r in run_calm["pod_ledgers"] if r["pod_id"] == "iso_pod_c")
    c_storm = next(r for r in run_storm["pod_ledgers"] if r["pod_id"] == "iso_pod_c")
    assert c_calm["isolation_digest_sha256"] == c_storm["isolation_digest_sha256"]
    assert run_calm["standalone_layer"]["tickets_by_pod"]["iso_pod_c"] == run_storm["standalone_layer"]["tickets_by_pod"]["iso_pod_c"]
    assert D(c_storm["internal_crossed_usd"]) == D("0")


# ---------------------------------------------------------------------------
# 6. All 6 Declarative Stack Presets + CUSTOM_SELECT
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "preset_id,min_pods,expect_crossing",
    [
        (PRESET_SOLO_POD, 1, False),
        (PRESET_CARRY_FADE_CORE, 4, True),
        (PRESET_FULL_10_DESK_MASTER_FUND, 10, True),
        (PRESET_ZERO_CAP_MEV_ARB_STACK, 5, True),
        (PRESET_CROSS_EXCHANGE_GAP_STACK, 6, True),
        (PRESET_CUSTOM_SELECT, 5, True),
    ],
)
def test_all_six_presets_run_cleanly_and_conserve_capital_and_quantity(
    preset_id: str, min_pods: int, expect_crossing: bool
):
    assert preset_id in STACK_PRESETS
    pods, mids, tot_eq = ComposableStackOrchestrator.build_preset_pods(preset_id, now_ms=NOW)
    assert len(pods) >= min_pods
    # Every shipped preset must pass constitutional safety (zero Drift, zero Kamino 0-bp, zero MT5 live)
    for pod in pods:
        CrossDeskVetoBus.assert_protocol_safety(pod)

    cycle = ComposableStackOrchestrator.run_cycle(
        pods,
        mid_prices_usd=mids,
        total_equity_usd=tot_eq,
        now_ms=NOW,
        preset_name=preset_id,
    )
    assert cycle["capital_conservation"]["conserved"] is True
    assert cycle["federated_layer"]["quantity_conservation_ok"] is True
    assert cycle["federated_layer"]["cost_conservation_ok"] is True
    if expect_crossing:
        assert D(cycle["federated_layer"]["internal_crossed_gross_usd"]) > D("0")
        assert D(cycle["federated_layer"]["fee_spread_saved_usd"]) > D("0")


def test_custom_select_user_mix_3_federated_2_standalone_and_unknown_preset_fail_closed():
    custom_specs = [
        {"pod_id": "carry_sameday", "execution_mode": MODE_STACKED_FEDERATED, "allocated_capital_usd": D("80000")},
        {"pod_id": "bn_carry_atr4x_regime", "execution_mode": MODE_STACKED_FEDERATED, "allocated_capital_usd": D("80000")},
        {"pod_id": "weekend_fade_unfiltered", "execution_mode": MODE_STACKED_FEDERATED, "allocated_capital_usd": D("60000")},
        {"pod_id": "desk_01_trend", "execution_mode": MODE_STANDALONE, "allocated_capital_usd": D("70000")},
        {
            "pod_id": "custom_alpha_bot",
            "category": "bot",
            "venues": ("hyperliquid",),
            "execution_mode": MODE_STANDALONE,
            "allocated_capital_usd": D("40000"),
            "desired_positions": {"ETH": D("12000")},
        },
    ]
    snap = build_composable_pod_stack_snapshot(
        repo_root=ROOT,
        preset=PRESET_CUSTOM_SELECT,
        custom_pod_specs=custom_specs,
        total_equity_usd=D("400000"),
        now_ms=NOW,
    )
    part = snap["active_cycle"]["mode_partition"]
    assert len(part["stacked_federated_pod_ids"]) == 3
    assert len(part["standalone_pod_ids"]) == 2
    assert "custom_alpha_bot" in part["standalone_pod_ids"]
    assert verify_composable_pod_stack_snapshot(snap)["ok"] is True

    with pytest.raises(PodStackValidationError) as exc:
        ComposableStackOrchestrator.build_preset_pods("NON_EXISTENT_PRESET")
    assert exc.value.code == "UNKNOWN_STACK_PRESET"


# ---------------------------------------------------------------------------
# 7. Real Estate Discovery & Viewer-Safe SHA-256 Sealed Snapshot
# ---------------------------------------------------------------------------


def test_estate_discovery_ci_fallback_and_safe_paper_book_discovery(tmp_path: Path):
    # 1. Offline CI fallback when state/paper is absent
    empty_state = tmp_path / "empty_state"
    est_ci = discover_apex_estate(repo_root=ROOT, state_dir=empty_state)
    assert est_ci["discovery_mode"] == "OFFLINE_CATALOG_FALLBACK"
    assert est_ci["desks_available_count"] == 10
    assert est_ci["standalone_bots_available_count"] == 11
    assert est_ci["paper_books"] == []

    # 2. Safe paper book discovery + secret/mainnet exclusion
    state_dir = tmp_path / "state"
    book_a = state_dir / "paper" / "stack_core"
    book_a.mkdir(parents=True)
    (book_a / "last_run.json").write_text(
        json.dumps({"status": "OK", "equity": "104250.50", "schema": "apex.paper.v1"}),
        encoding="utf-8",
    )
    # Must NEVER inspect state/mainnet or secret filenames
    mainnet_dir = state_dir / "mainnet"
    mainnet_dir.mkdir(parents=True)
    (mainnet_dir / "run.ps1").write_text("SECRET_DO_NOT_READ=1234567890abcdef", encoding="utf-8")
    (state_dir / "paper" / "run.ps1").write_text("SECRET_DO_NOT_READ=1234567890abcdef", encoding="utf-8")

    est_live = discover_apex_estate(repo_root=ROOT, state_dir=state_dir)
    assert est_live["discovery_mode"] == "LIVE_PAPER_STATE_DISCOVERED"
    assert est_live["paper_books_discovered_count"] == 1
    assert est_live["paper_books"][0]["book_id"] == "stack_core"
    assert est_live["paper_books"][0]["equity_usd"] == "104250.50"
    assert find_viewer_safety_violations(est_live) == []


def test_viewer_safe_canonical_snapshot_sealing_and_tamper_detection():
    snap = build_composable_pod_stack_snapshot(
        repo_root=ROOT,
        state_dir=ROOT / "nonexistent_state_dir_for_ci",
        preset=PRESET_FULL_10_DESK_MASTER_FUND,
        now_ms=NOW,
    )
    assert snap["schema"] == SCHEMA
    assert snap["paper_shadow_only"] is True
    assert snap["live_order_capable"] is False
    assert snap["target_ui_version"] == "v21.12.0"

    # Strict RFC-8259 JSON check (zero NaN/Inf)
    encoded = json.dumps(snap, sort_keys=True, allow_nan=False)
    assert "NaN" not in encoded and "Infinity" not in encoded
    assert "0x" not in encoded

    # Deterministic seal verification
    ver = verify_composable_pod_stack_snapshot(snap)
    assert ver["ok"] is True
    assert ver["reason"] == "VERIFIED"

    # Tampering invalidates SHA-256
    tampered = copy.deepcopy(snap)
    tampered["selected_preset"] = PRESET_SOLO_POD
    ver_bad = verify_composable_pod_stack_snapshot(tampered)
    assert ver_bad["ok"] is False
    assert ver_bad["reason"] == "SHA256_TAMPER_DETECTED"

    # Viewer-safety scanner catches forbidden keys, unmasked addresses, host paths, and raw floats
    bad_payload = {
        "api_key": "should_be_caught",
        "wallet": "0x1234567890abcdef1234567890abcdef12345678",
        "path": "C:\\Users\\User\\secret.txt",
        "num": 1.25,
    }
    viols = find_viewer_safety_violations(bad_payload)
    assert any("FORBIDDEN_KEY" in v for v in viols)
    assert any("UNMASKED_EVM_ADDRESS" in v for v in viols)
    assert any("HOST_PATH_LEAK" in v for v in viols)
    assert any("RAW_FLOAT_DISALLOWED" in v for v in viols)


# ---------------------------------------------------------------------------
# 8. Strict Causal Lookahead-Shuffling Proof (prefix_sha256) & CLI
# ---------------------------------------------------------------------------


def test_causality_prefix_sha256_passes_and_catches_lookahead():
    proof = prove_causality_prefix_sha256(seed=42)
    assert proof["passed"] is True
    assert proof["offending_index"] is None
    assert proof["cuts_checked"] == 5
    assert proof["perturbations_checked"] == ("truncate", "shuffle", "reverse", "negate", "perturb")

    # Negative proof: a deliberately non-causal function that peeks at future frame MUST FAIL!
    def leaky_fn(seq):
        out = []
        last_stress = int(seq[-1]["r2_box_stress_bp"])
        for i, fr in enumerate(seq):
            out.append(int(fr["now_ms"]) + last_stress + i)
        return out

    leaky_proof = prove_causality_prefix_sha256(fn=leaky_fn, seed=42)
    assert leaky_proof["passed"] is False
    assert leaky_proof["offending_index"] == 0


def test_cli_json_and_causality_smoke(capsys):
    rc = rt.main(["--preset", PRESET_CARRY_FADE_CORE, "--json", "--verify-causality"])
    assert rc == 0
    captured = capsys.readouterr()
    doc = json.loads(captured.out)
    assert doc["schema"] == SCHEMA
    assert doc["selected_preset"] == PRESET_CARRY_FADE_CORE
    assert doc["causality_proof"]["passed"] is True
    assert verify_composable_pod_stack_snapshot({k: v for k, v in doc.items() if k != "causality_proof"})["ok"] is True


def test_soft_throttle_strict_monotonicity_and_shadow_paused_reduce_only():
    # Verify strict continuity & monotonicity of THROTTLED scaling across (-6k, 0, +4k, +10k, +12k, +20k)
    desired_grid = [D("-6000"), D("0"), D("4000"), D("10000"), D("12000"), D("20000")]
    expected_grid = [D("-3000"), D("0"), D("4000"), D("10000"), D("11000"), D("15000")]
    observed = []
    for des in desired_grid:
        pod = _make_pod(
            allocated_capital_usd=D("100000"),
            peak_equity_usd=D("100000"),
            equity_usd=D("94000"),  # 6% DD -> THROTTLED (0.50x)
            current_positions={"BTC": D("10000")},
            desired_positions={"BTC": des},
        )
        ev = PodSelfManager.evaluate_pod(pod, now_ms=NOW)
        assert ev.self_state == STATE_THROTTLED
        observed.append(ev.approved_targets["BTC"])
    assert observed == expected_grid
    assert all(observed[i] <= observed[i + 1] for i in range(len(observed) - 1))

    # SHADOW_OBSERVE & PAUSED emit zero risk additions while preserving reduce_only exits in run_cycle
    shadow_pod = _make_pod(
        pod_id="shadow_pod",
        execution_mode=MODE_SHADOW_OBSERVE,
        current_positions={"BTC": D("10000")},
        desired_positions={"BTC": D("2000"), "ETH": D("15000")},  # BTC reduces (-8k), ETH adds (blocked)
    )
    paused_pod = _make_pod(
        pod_id="paused_pod",
        execution_mode=MODE_PAUSED,
        current_positions={"ETH": D("-12000")},
        desired_positions={"ETH": D("0"), "BTC": D("9000")},  # ETH closes (+12k), BTC adds (blocked)
    )
    res = ComposableStackOrchestrator.run_cycle(
        [shadow_pod, paused_pod],
        mid_prices_usd={"BTC": D("100000"), "ETH": D("3000")},
        total_equity_usd=D("250000"),
        now_ms=NOW,
    )
    ledgers = {r["pod_id"]: r for r in res["pod_ledgers"]}
    assert ledgers["shadow_pod"]["post_positions_usd"] == {"BTC": "2000"}
    assert ledgers["shadow_pod"]["reduce_only_symbols"] == ["BTC"]
    assert ledgers["paused_pod"]["post_positions_usd"] == {}
    assert ledgers["paused_pod"]["reduce_only_symbols"] == ["ETH"]


def test_c04_twap_c11_cascade_r3_auto_cut_and_r2_flip_through_zero_and_stale_bus():
    mids = {"xyz:NVDA": D("140"), "BTC": D("100000"), "xyz:SPX": D("6000")}
    fade_pod = _make_pod(
        pod_id="weekend_fade_unfiltered",
        desk_id="fade",
        execution_mode=MODE_STACKED_FEDERATED,
        venues=("hyperliquid_xyz", "hyperliquid"),
        current_positions={"xyz:NVDA": D("10000"), "BTC": D("10000")},
        desired_positions={
            "xyz:NVDA": D("-5000"),  # TWAP working -> close to 0 allowed, new short blocked!
            "BTC": D("20000"),       # O2 cascade active -> addition blocked!
        },
    )
    rate_pod = _make_pod(
        pod_id="r1_box_financing",
        desk_id="rate",
        execution_mode=MODE_STACKED_FEDERATED,
        venues=("ibkr", "deribit"),
        option_exercise_style="EUROPEAN",
        current_positions={"xyz:SPX": D("5000")},
        desired_positions={"xyz:SPX": D("15000")},  # blocked by R3 carry-minus-box < 2%
    )
    res = ComposableStackOrchestrator.run_cycle(
        [fade_pod, rate_pod],
        mid_prices_usd=mids,
        total_equity_usd=D("300000"),
        now_ms=NOW,
        veto_inputs=VetoBusInputs(
            r2_box_stress_bp=D("65"),        # elevated 0.75x
            r2_carry_minus_box_pct=D("1.5"), # < 2.00% -> R3 auto-cut!
            twap_working_symbols=frozenset({"xyz:NVDA"}),
            o2_cascade_symbols=frozenset({"BTC"}),
        ),
    )
    assert res["veto_bus"]["summary"]["r2_box_stress_multiplier"] == "0.7500"
    assert res["veto_bus"]["summary"]["r3_box_borrow_auto_cut"] is True
    ledgers = {r["pod_id"]: r for r in res["pod_ledgers"]}
    assert "C04_TWAP_X_FADE_VETO" in ledgers["weekend_fade_unfiltered"]["veto_codes"]
    assert "C11_O2_CASCADE_VETO_X_FADE" in ledgers["weekend_fade_unfiltered"]["veto_codes"]
    assert "xyz:NVDA" not in ledgers["weekend_fade_unfiltered"]["post_positions_usd"]  # closed to 0!
    assert D(ledgers["weekend_fade_unfiltered"]["post_positions_usd"]["BTC"]) == D("10000")
    assert D(ledgers["r1_box_financing"]["post_positions_usd"]["xyz:SPX"]) == D("5000")

    # Flip-through-zero under stale veto bus (fail-closed 0.50x) preserves 100% closing leg, scales only new short
    flip_pod = _make_pod(
        pod_id="flip_pod",
        execution_mode=MODE_STACKED_FEDERATED,
        current_positions={"BTC": D("10000")},
        desired_positions={"BTC": D("-6000")},  # close +10k -> 0 (100% preserved), new -6k * 0.50 = -3k!
    )
    res_stale_bus = ComposableStackOrchestrator.run_cycle(
        [flip_pod],
        mid_prices_usd=mids,
        total_equity_usd=D("200000"),
        now_ms=NOW,
        veto_inputs=VetoBusInputs(
            r2_box_stress_bp=D("30"),
            veto_ts_ms=NOW - 10_000_000,
            max_veto_age_ms=60_000,
        ),
    )
    assert res_stale_bus["veto_bus"]["summary"]["veto_telemetry_stale"] is True
    assert res_stale_bus["veto_bus"]["summary"]["r2_box_stress_multiplier"] == "0.5000"
    assert D(res_stale_bus["pod_ledgers"][0]["post_positions_usd"]["BTC"]) == D("-3000")

    # Missing required R2 stress fails closed to 0.50x
    mult, regime = CrossDeskVetoBus.compute_r2_box_stress_multiplier(None, require_r2_box_stress=True)
    assert mult == D("0.50")
    assert regime == "R2_BOX_STRESS_MISSING_FAIL_CLOSED"


def test_solo_pod_selection_and_standalone_vs_federated_comparison_exact_identity():
    pods_solo, _, _ = ComposableStackOrchestrator.build_preset_pods(
        PRESET_SOLO_POD,
        now_ms=NOW,
        solo_pod_id="desk_03_fade_shocks",
    )
    assert len(pods_solo) == 1
    assert pods_solo[0].pod_id == "desk_03_fade_shocks"
    assert pods_solo[0].execution_mode == MODE_STANDALONE

    with pytest.raises(PodStackValidationError) as exc:
        ComposableStackOrchestrator.build_preset_pods(PRESET_SOLO_POD, solo_pod_id="no_such_pod")
    assert exc.value.code == "UNKNOWN_POD_ID"

    for preset in (
        PRESET_CARRY_FADE_CORE,
        PRESET_FULL_10_DESK_MASTER_FUND,
        PRESET_ZERO_CAP_MEV_ARB_STACK,
        PRESET_CROSS_EXCHANGE_GAP_STACK,
    ):
        pods, mids, eq = ComposableStackOrchestrator.build_preset_pods(preset, now_ms=NOW)
        cmp_res = ComposableStackOrchestrator.compare_standalone_vs_federated(
            pods,
            mid_prices_usd=mids,
            total_equity_usd=eq,
            now_ms=NOW,
            preset_name=preset,
        )
        sa_cost = D(cmp_res["all_standalone"]["external_cost_usd"])
        fed_cost = D(cmp_res["stacked_federated"]["external_cost_usd"])
        saved = D(cmp_res["delta_benefits"]["fee_spread_saved_usd"])
        assert saved > D("0"), preset
        assert abs((sa_cost - fed_cost) - saved) <= D("0.0002"), preset
        assert D(cmp_res["stacked_federated"]["net_leverage"]) < D(cmp_res["all_standalone"]["gross_leverage"]), preset

