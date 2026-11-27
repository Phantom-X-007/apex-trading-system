"""Comprehensive tests for apex.execution_alpha_optimizer (Wave 12-T7, pure Lane A)."""

from __future__ import annotations

import ast
import copy
import json
import subprocess
import sys
from dataclasses import asdict, replace
from decimal import Decimal as D, localcontext
from pathlib import Path

import pytest

from apex import execution_alpha_optimizer as opt
from apex.replay_harness import prove_causality


NOW_MS = 1_795_737_600_000
ADDRESS = "0xAbCdEf0123456789aBcDeF0123456789AbCdEf01"
ADDRESS_LOWER = "0x" + "1a" * 20


def _ctx(**overrides) -> opt.OrderExecutionContext:
    base = opt.OrderExecutionContext(
        symbol="BTC",
        side="BUY",
        notional_usd=D("3000"),
        urgency=opt.URGENCY_ROUTINE_REBALANCE,
        spread_bps=D("4.0"),
        l2_depth_10bps_usd=D("200000"),
        volatility_1m_bps=D("5.0"),
        book_imbalance=D("0"),
        alpha_decay_bps_per_min=D("0.5"),
        max_chase_window_s=D("45"),
        timestamp_ms=NOW_MS - 1_000,
        maker_fee_bps=D("1.5"),
        taker_fee_bps=D("4.5"),
        expected_edge_bps=D("20"),
        order_id="ord-001",
    )
    return replace(base, **overrides)


# ---------------------------------------------------------------------------
# 1. Lane A purity, precision isolation, and determinism
# ---------------------------------------------------------------------------


def test_module_lane_a_flags_and_schema():
    assert opt.PAPER_SHADOW_ONLY is True
    assert opt.LIVE_ORDER_CAPABLE is False
    assert opt.THREE_PLANE_ISOLATED is True
    assert opt.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert opt.SCHEMA == "apex.exec_alpha_optimizer.v1"


def test_module_imports_zero_live_network_or_float_literals():
    source = Path(opt.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
    forbidden = (
        "apex",
        "requests",
        "urllib",
        "http",
        "socket",
        "ssl",
        "httpx",
        "aiohttp",
        "websocket",
        "websockets",
        "ccxt",
        "hyperliquid",
        "eth_account",
        "web3",
        "numpy",
        "scipy",
        "math",
        "random",
        "time",
        "datetime",
    )
    leaked = [name for name in imported for pref in forbidden if name == pref or name.startswith(pref + ".")]
    assert leaked == []
    float_literals = [
        node.value for node in ast.walk(tree) if isinstance(node, ast.Constant) and isinstance(node.value, float)
    ]
    assert float_literals == []


def test_isolated_localcontext_immune_to_low_ambient_decimal_precision():
    orders = opt.build_sample_stack_core_batch(equity_usd=D("30000"), now_ms=NOW_MS)
    baseline = opt.build_exec_alpha_snapshot(orders, equity_usd=D("30000"), now_ms=NOW_MS)
    with localcontext() as ambient:
        ambient.prec = 4
        low_prec = opt.build_exec_alpha_snapshot(orders, equity_usd=D("30000"), now_ms=NOW_MS)
    assert low_prec == baseline


def test_deterministic_repeatability_across_calls():
    orders = opt.build_sample_stack_core_batch(equity_usd=D("75000"), now_ms=NOW_MS)
    s1 = opt.build_exec_alpha_snapshot(orders, equity_usd=D("75000"), now_ms=NOW_MS)
    s2 = opt.build_exec_alpha_snapshot(orders, equity_usd=D("75000"), now_ms=NOW_MS)
    assert s1 == s2
    assert s1["snapshot_sha256"] == s2["snapshot_sha256"]


# ---------------------------------------------------------------------------
# 2. Hard safety invariant: EMERGENCY_FLATTEN & STOP_LOSS always immediate IOC
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("urgency", [opt.URGENCY_EMERGENCY_FLATTEN, opt.URGENCY_STOP_LOSS])
@pytest.mark.parametrize(
    "overrides",
    [
        {"spread_bps": D("40"), "volatility_1m_bps": D("0"), "alpha_decay_bps_per_min": D("0"), "max_chase_window_s": D("120")},
        {"notional_usd": D("2"), "expected_edge_bps": D("-50")},
        {"notional_usd": D("250000"), "l2_depth_10bps_usd": D("20000")},
        {"side": "SELL", "book_imbalance": D("0"), "maker_fee_bps": D("-1.0")},
    ],
)
def test_emergency_flatten_and_stop_loss_always_select_ioc_immediate_escalate(urgency, overrides):
    decision = opt.select_execution_style(_ctx(urgency=urgency, **overrides), now_ms=NOW_MS)
    assert decision.selected_style == opt.STYLE_IOC_IMMEDIATE_ESCALATE
    assert decision.safety_override is True
    assert decision.recommended_clip_count == 1
    assert decision.recommended_chase_timeout_s == D("0")
    assert decision.expected_cost_bps == decision.baseline_ioc_cost_bps
    assert decision.savings_bps == D("0")
    assert decision.savings_usd == D("0")
    assert decision.suppression_reason is None
    assert decision.tactic_evaluations[opt.STYLE_POST_ONLY_MAKER_CHASE].feasible is False
    assert decision.tactic_evaluations[opt.STYLE_SPLIT_TWAP_IOC].feasible is False
    assert decision.tactic_evaluations[opt.STYLE_DEADBAND_SUPPRESS].feasible is False


# ---------------------------------------------------------------------------
# 3. Deadband suppression & strict risk-reduction protection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("urgency", [opt.URGENCY_ROUTINE_REBALANCE, opt.URGENCY_ALPHA_ENTRY])
def test_deadband_suppresses_non_risk_reducing_order_below_min_order_usd(urgency):
    decision = opt.select_execution_style(_ctx(urgency=urgency, notional_usd=D("9.99")), now_ms=NOW_MS)
    assert decision.selected_style == opt.STYLE_DEADBAND_SUPPRESS
    assert decision.suppression_reason == "BELOW_MIN_ORDER_USD"
    assert decision.recommended_clip_count == 0
    assert decision.recommended_chase_timeout_s == D("0")
    assert decision.expected_cost_bps == D("0")
    assert decision.expected_cost_usd == D("0")
    assert decision.savings_bps == decision.baseline_ioc_cost_bps
    assert decision.savings_usd == decision.baseline_ioc_cost_usd


def test_deadband_suppresses_when_expected_edge_below_round_trip_cost():
    base = opt.select_execution_style(_ctx(expected_edge_bps=None), now_ms=NOW_MS)
    assert base.round_trip_cost_bps > D("0")
    low_edge = base.round_trip_cost_bps - D("0.01")
    decision = opt.select_execution_style(_ctx(expected_edge_bps=low_edge), now_ms=NOW_MS)
    assert decision.selected_style == opt.STYLE_DEADBAND_SUPPRESS
    assert decision.suppression_reason == "EDGE_BELOW_ROUND_TRIP_COST"
    assert decision.recommended_clip_count == 0
    assert decision.expected_cost_usd == D("0")


@pytest.mark.parametrize("edge", [D("0"), D("-5")])
def test_deadband_suppresses_zero_or_negative_expected_edge(edge):
    decision = opt.select_execution_style(
        _ctx(spread_bps=D("12"), expected_edge_bps=edge),
        now_ms=NOW_MS,
    )
    assert decision.selected_style == opt.STYLE_DEADBAND_SUPPRESS
    assert decision.suppression_reason == "EDGE_BELOW_ROUND_TRIP_COST"


def test_deadband_does_not_suppress_when_edge_clears_round_trip_hurdle():
    base = opt.select_execution_style(_ctx(expected_edge_bps=None), now_ms=NOW_MS)
    decision = opt.select_execution_style(_ctx(expected_edge_bps=base.round_trip_cost_bps + D("0.01")), now_ms=NOW_MS)
    assert decision.selected_style != opt.STYLE_DEADBAND_SUPPRESS
    assert decision.suppression_reason is None
    assert decision.recommended_clip_count >= 1


@pytest.mark.parametrize(
    "overrides",
    [
        {"notional_usd": D("1.50"), "expected_edge_bps": D("-100")},
        {"notional_usd": D("5.00"), "expected_edge_bps": D("0")},
        {"notional_usd": D("2500"), "expected_edge_bps": D("-25")},
    ],
)
def test_deadband_never_suppresses_reduce_risk(overrides):
    decision = opt.select_execution_style(_ctx(urgency=opt.URGENCY_REDUCE_RISK, **overrides), now_ms=NOW_MS)
    assert decision.selected_style != opt.STYLE_DEADBAND_SUPPRESS
    assert decision.suppression_reason is None
    assert decision.tactic_evaluations[opt.STYLE_DEADBAND_SUPPRESS].feasible is False
    assert decision.recommended_clip_count >= 1


def test_reduce_risk_sub_minimum_notional_executes_ioc_sweep():
    decision = opt.select_execution_style(
        _ctx(urgency=opt.URGENCY_REDUCE_RISK, notional_usd=D("4.50")),
        now_ms=NOW_MS,
    )
    assert decision.selected_style == opt.STYLE_IOC_SWEEP
    assert decision.recommended_clip_count == 1
    assert decision.recommended_chase_timeout_s == D("0")


# ---------------------------------------------------------------------------
# 4. Microstructure tactics comparison & exact arithmetic verification
# ---------------------------------------------------------------------------


def test_maker_chase_beats_ioc_on_calm_wide_spread_routine_rebalance():
    decision = opt.select_execution_style(
        _ctx(
            urgency=opt.URGENCY_ROUTINE_REBALANCE,
            spread_bps=D("8.0"),
            volatility_1m_bps=D("4.0"),
            book_imbalance=D("0"),
            alpha_decay_bps_per_min=D("0.3"),
            max_chase_window_s=D("60"),
        ),
        now_ms=NOW_MS,
    )
    assert decision.selected_style == opt.STYLE_POST_ONLY_MAKER_CHASE
    assert decision.expected_cost_bps < decision.baseline_ioc_cost_bps
    assert decision.savings_bps > D("4.0")
    assert decision.savings_usd > D("0")
    assert decision.recommended_clip_count == 1
    assert D("5") <= decision.recommended_chase_timeout_s <= D("60")
    assert decision.half_spread_capture_bps > D("0")


def test_maker_chase_beats_ioc_on_calm_tight_spread_routine_rebalance():
    decision = opt.select_execution_style(
        _ctx(
            urgency=opt.URGENCY_ROUTINE_REBALANCE,
            spread_bps=D("2.0"),
            volatility_1m_bps=D("4.0"),
            book_imbalance=D("0"),
            alpha_decay_bps_per_min=D("0.4"),
            max_chase_window_s=D("45"),
        ),
        now_ms=NOW_MS,
    )
    assert decision.selected_style == opt.STYLE_POST_ONLY_MAKER_CHASE
    assert decision.savings_bps > D("2.0")


def test_maker_chase_savings_increase_monotonically_with_spread_width():
    narrow = opt.select_execution_style(_ctx(spread_bps=D("2.0")), now_ms=NOW_MS)
    medium = opt.select_execution_style(_ctx(spread_bps=D("6.0")), now_ms=NOW_MS)
    wide = opt.select_execution_style(_ctx(spread_bps=D("12.0")), now_ms=NOW_MS)
    assert narrow.selected_style == medium.selected_style == wide.selected_style == opt.STYLE_POST_ONLY_MAKER_CHASE
    assert narrow.savings_bps < medium.savings_bps < wide.savings_bps


def test_reduce_risk_respects_tighter_chase_timeout_cap():
    decision = opt.select_execution_style(
        _ctx(
            urgency=opt.URGENCY_REDUCE_RISK,
            notional_usd=D("4000"),
            spread_bps=D("6.0"),
            volatility_1m_bps=D("4.0"),
            max_chase_window_s=D("90"),
        ),
        now_ms=NOW_MS,
    )
    assert decision.selected_style == opt.STYLE_POST_ONLY_MAKER_CHASE
    assert decision.recommended_chase_timeout_s <= D("15")


def test_maker_rebate_improves_maker_chase_expected_cost():
    base = opt.select_execution_style(_ctx(maker_fee_bps=D("1.5")), now_ms=NOW_MS)
    rebate = opt.select_execution_style(_ctx(maker_fee_bps=D("-0.5")), now_ms=NOW_MS)
    assert base.selected_style == rebate.selected_style == opt.STYLE_POST_ONLY_MAKER_CHASE
    assert rebate.expected_cost_bps < base.expected_cost_bps
    assert rebate.savings_bps > base.savings_bps


def test_ioc_beats_maker_chase_under_fast_alpha_decay():
    decision = opt.select_execution_style(
        _ctx(
            urgency=opt.URGENCY_ALPHA_ENTRY,
            spread_bps=D("2.0"),
            volatility_1m_bps=D("8.0"),
            alpha_decay_bps_per_min=D("25.0"),
            max_chase_window_s=D("30"),
            expected_edge_bps=D("40"),
        ),
        now_ms=NOW_MS,
    )
    assert decision.selected_style == opt.STYLE_IOC_SWEEP
    maker_eval = decision.tactic_evaluations[opt.STYLE_POST_ONLY_MAKER_CHASE]
    assert maker_eval.feasible is True
    assert maker_eval.expected_cost_bps > decision.baseline_ioc_cost_bps


def test_ioc_beats_maker_chase_under_adverse_buy_book_imbalance():
    decision = opt.select_execution_style(
        _ctx(
            side="BUY",
            spread_bps=D("2.0"),
            volatility_1m_bps=D("8.0"),
            book_imbalance=D("0.85"),
            alpha_decay_bps_per_min=D("1.5"),
            max_chase_window_s=D("30"),
            expected_edge_bps=D("30"),
        ),
        now_ms=NOW_MS,
    )
    assert decision.selected_style == opt.STYLE_IOC_SWEEP
    assert decision.tactic_evaluations[opt.STYLE_POST_ONLY_MAKER_CHASE].expected_cost_bps > decision.baseline_ioc_cost_bps


def test_ioc_beats_maker_chase_under_adverse_sell_book_imbalance():
    decision = opt.select_execution_style(
        _ctx(
            side="SELL",
            spread_bps=D("2.0"),
            volatility_1m_bps=D("8.0"),
            book_imbalance=D("-0.85"),
            alpha_decay_bps_per_min=D("1.5"),
            max_chase_window_s=D("30"),
            expected_edge_bps=D("30"),
        ),
        now_ms=NOW_MS,
    )
    assert decision.selected_style == opt.STYLE_IOC_SWEEP
    assert decision.tactic_evaluations[opt.STYLE_POST_ONLY_MAKER_CHASE].expected_cost_bps > decision.baseline_ioc_cost_bps


def test_ioc_selected_when_chase_window_is_zero():
    decision = opt.select_execution_style(_ctx(max_chase_window_s=D("0")), now_ms=NOW_MS)
    assert decision.selected_style == opt.STYLE_IOC_SWEEP
    assert decision.tactic_evaluations[opt.STYLE_POST_ONLY_MAKER_CHASE].feasible is False
    assert decision.recommended_chase_timeout_s == D("0")


def test_ioc_selected_when_maker_advantage_is_below_hysteresis_buffer():
    cfg = opt.OptimizerConfig(min_non_ioc_advantage_bps=D("10.0"))
    decision = opt.select_execution_style(_ctx(spread_bps=D("3.0")), now_ms=NOW_MS, cfg=cfg)
    assert decision.selected_style == opt.STYLE_IOC_SWEEP


def test_split_twap_ioc_beats_single_sweep_on_large_notional_vs_thin_l2_depth():
    decision = opt.select_execution_style(
        _ctx(
            urgency=opt.URGENCY_ALPHA_ENTRY,
            notional_usd=D("100000"),
            l2_depth_10bps_usd=D("35000"),
            spread_bps=D("4.0"),
            volatility_1m_bps=D("10.0"),
            book_imbalance=D("0.55"),
            alpha_decay_bps_per_min=D("2.0"),
            max_chase_window_s=D("30"),
            expected_edge_bps=D("120"),
        ),
        now_ms=NOW_MS,
    )
    assert decision.selected_style == opt.STYLE_SPLIT_TWAP_IOC
    assert decision.recommended_clip_count >= 2
    assert decision.expected_cost_bps < decision.baseline_ioc_cost_bps
    assert decision.savings_bps > D("20")
    assert decision.recommended_chase_timeout_s == D("0")


def test_split_twap_ioc_beats_both_ioc_and_maker_on_massive_thin_book_even_when_balanced():
    decision = opt.select_execution_style(
        _ctx(
            urgency=opt.URGENCY_ROUTINE_REBALANCE,
            notional_usd=D("120000"),
            l2_depth_10bps_usd=D("30000"),
            spread_bps=D("4.0"),
            volatility_1m_bps=D("8.0"),
            book_imbalance=D("0"),
            alpha_decay_bps_per_min=D("1.0"),
            max_chase_window_s=D("45"),
            expected_edge_bps=D("150"),
        ),
        now_ms=NOW_MS,
    )
    assert decision.selected_style == opt.STYLE_SPLIT_TWAP_IOC
    assert decision.recommended_clip_count >= 4
    maker_cost = decision.tactic_evaluations[opt.STYLE_POST_ONLY_MAKER_CHASE].expected_cost_bps
    assert maker_cost is not None and decision.expected_cost_bps < maker_cost < decision.baseline_ioc_cost_bps


def test_split_twap_respects_max_clip_count_and_min_clip_notional():
    cfg = opt.OptimizerConfig(max_clip_count=5, min_clip_notional_usd=D("10000"))
    decision = opt.select_execution_style(
        _ctx(
            notional_usd=D("35000"),
            l2_depth_10bps_usd=D("8000"),
            book_imbalance=D("0.70"),
            expected_edge_bps=D("200"),
        ),
        now_ms=NOW_MS,
        cfg=cfg,
    )
    assert decision.selected_style == opt.STYLE_SPLIT_TWAP_IOC
    assert 2 <= decision.recommended_clip_count <= 3


def test_buy_sell_mirror_symmetry_under_negated_book_imbalance():
    buy_dec = opt.select_execution_style(_ctx(side="BUY", book_imbalance=D("0.35")), now_ms=NOW_MS)
    sell_dec = opt.select_execution_style(_ctx(side="SELL", book_imbalance=D("-0.35")), now_ms=NOW_MS)
    assert buy_dec.selected_style == sell_dec.selected_style
    assert buy_dec.expected_cost_bps == sell_dec.expected_cost_bps
    assert buy_dec.baseline_ioc_cost_bps == sell_dec.baseline_ioc_cost_bps
    assert buy_dec.savings_bps == sell_dec.savings_bps
    assert buy_dec.savings_usd == sell_dec.savings_usd
    assert buy_dec.fill_probability == sell_dec.fill_probability
    assert buy_dec.recommended_chase_timeout_s == sell_dec.recommended_chase_timeout_s


def test_exact_ioc_sweep_formula_matches_independent_decimal_check():
    # notional=20_000, depth=100_000 => rho=0.2 => impact = 10*(0.1 + 0.02) = 1.2 bps
    # taker=4.5, half_spread=3.0 => baseline IOC = 8.7 bps
    decision = opt.select_execution_style(
        _ctx(
            notional_usd=D("20000"),
            l2_depth_10bps_usd=D("100000"),
            spread_bps=D("6.0"),
            taker_fee_bps=D("4.5"),
            max_chase_window_s=D("0"),
            expected_edge_bps=D("50"),
        ),
        now_ms=NOW_MS,
    )
    assert decision.half_spread_bps == D("3.000000")
    assert decision.impact_bps == D("1.200000")
    assert decision.baseline_ioc_cost_bps == D("8.700000")
    assert decision.baseline_ioc_cost_usd == D("17.4000000000")


def test_exact_maker_chase_formula_matches_independent_decimal_check():
    # Single candidate window W=5s (cap=5s), calm vol=0, decay=0, imbalance=0, depth_ratio=0.01
    # p_fill = (5/17) * 1 * (1/1.005)
    # half_spread = 3, capture = 2.4, adverse = 0, drift = 0
    # fill_leg = 1.5 - 2.4 = -0.9; miss_leg = 4.5 + 3.0 + 10*(0.005 + 0.00005) = 7.5505
    cfg = opt.OptimizerConfig(min_maker_chase_window_s=D("5"))
    decision = opt.select_execution_style(
        _ctx(
            notional_usd=D("1000"),
            l2_depth_10bps_usd=D("100000"),
            spread_bps=D("6.0"),
            volatility_1m_bps=D("0"),
            book_imbalance=D("0"),
            alpha_decay_bps_per_min=D("0"),
            max_chase_window_s=D("5"),
            expected_edge_bps=D("50"),
        ),
        now_ms=NOW_MS,
        cfg=cfg,
    )
    with localcontext(opt._CTX):
        p_fill = (D("5") / D("17")) * (D("1") / D("1.005"))
        ioc_raw = D("4.5") + D("3.0") + D("10") * (D("0.5") * D("0.01") + D("0.5") * D("0.0001"))
        expected = (p_fill * (D("1.5") - D("2.4")) + (D("1") - p_fill) * ioc_raw).quantize(D("0.000001"))
    assert decision.selected_style == opt.STYLE_POST_ONLY_MAKER_CHASE
    assert decision.expected_cost_bps == expected
    assert decision.baseline_ioc_cost_usd - decision.expected_cost_usd == decision.savings_usd


def test_side_case_insensitive_normalization():
    d_buy = opt.select_execution_style(_ctx(side="buy"), now_ms=NOW_MS)
    d_sell = opt.select_execution_style(_ctx(side="sell"), now_ms=NOW_MS)
    assert d_buy.side == "BUY"
    assert d_sell.side == "SELL"


# ---------------------------------------------------------------------------
# 5. Portfolio turnover & annualized fee-savings forecaster + USD conservation
# ---------------------------------------------------------------------------


def test_forecast_42_order_stack_core_30k_equity_and_exact_usd_conservation():
    orders = opt.build_sample_stack_core_batch(equity_usd=D("30000"), now_ms=NOW_MS)
    assert len(orders) == 42
    fc = opt.forecast_execution_savings(orders, equity_usd=D("30000"), now_ms=NOW_MS)
    assert fc.order_count == 42
    assert fc.usd_conservation_ok is True
    assert fc.baseline_ioc_cost_usd - fc.optimized_cost_usd == fc.net_savings_usd_per_pass
    assert fc.projected_annual_baseline_cost_usd - fc.projected_annual_optimized_cost_usd == fc.projected_annual_savings_usd
    assert fc.total_notional_usd == fc.executed_notional_usd + fc.suppressed_notional_usd
    assert D("2.25") <= fc.daily_turnover_x <= D("2.31")
    # Annualized savings directly into funded account PnL sits cleanly in the +10% to +25% range.
    assert fc.projected_annual_savings_pct >= D("10")
    assert fc.projected_annual_savings_bps == (fc.projected_annual_savings_usd * D("10000") / D("30000")).quantize(D("0.000001"))
    assert fc.safety_override_count == 2
    assert fc.style_counts[opt.STYLE_POST_ONLY_MAKER_CHASE] >= 25
    assert fc.style_counts[opt.STYLE_IOC_IMMEDIATE_ESCALATE] == 2
    assert fc.style_counts[opt.STYLE_DEADBAND_SUPPRESS] >= 4


def test_forecast_42_order_stack_core_250k_equity_shifts_thin_book_orders_to_split_twap():
    orders_30k = opt.build_sample_stack_core_batch(equity_usd=D("30000"), now_ms=NOW_MS)
    orders_250k = opt.build_sample_stack_core_batch(equity_usd=D("250000"), now_ms=NOW_MS)
    fc_30k = opt.forecast_execution_savings(orders_30k, equity_usd=D("30000"), now_ms=NOW_MS)
    fc_250k = opt.forecast_execution_savings(orders_250k, equity_usd=D("250000"), now_ms=NOW_MS)
    assert fc_250k.usd_conservation_ok is True
    assert fc_250k.baseline_ioc_cost_usd - fc_250k.optimized_cost_usd == fc_250k.net_savings_usd_per_pass
    assert fc_250k.style_counts[opt.STYLE_SPLIT_TWAP_IOC] > fc_30k.style_counts[opt.STYLE_SPLIT_TWAP_IOC]
    assert fc_250k.projected_annual_savings_usd > fc_30k.projected_annual_savings_usd


def test_forecast_exact_usd_conservation_across_all_5_styles_and_breakdowns():
    batch = [
        # 1. IOC_IMMEDIATE_ESCALATE
        _ctx(symbol="DOGE", urgency=opt.URGENCY_EMERGENCY_FLATTEN, notional_usd=D("1234.56"), order_id="o1"),
        # 2. IOC_SWEEP
        _ctx(symbol="BTC", urgency=opt.URGENCY_ALPHA_ENTRY, notional_usd=D("4321.09"), alpha_decay_bps_per_min=D("30"), expected_edge_bps=D("50"), order_id="o2"),
        # 3. POST_ONLY_MAKER_CHASE
        _ctx(symbol="ETH", urgency=opt.URGENCY_ROUTINE_REBALANCE, notional_usd=D("5678.91"), spread_bps=D("6.0"), order_id="o3"),
        # 4. SPLIT_TWAP_IOC
        _ctx(symbol="PENDLE", urgency=opt.URGENCY_ALPHA_ENTRY, notional_usd=D("90000.13"), l2_depth_10bps_usd=D("25000"), book_imbalance=D("0.60"), expected_edge_bps=D("200"), order_id="o4"),
        # 5. DEADBAND_SUPPRESS
        _ctx(symbol="OP", urgency=opt.URGENCY_ROUTINE_REBALANCE, notional_usd=D("7.77"), order_id="o5"),
    ]
    fc = opt.forecast_execution_savings(batch, equity_usd=D("100000"), now_ms=NOW_MS)
    assert all(fc.style_counts[style] == 1 for style in opt.EXECUTION_STYLES)
    assert fc.usd_conservation_ok is True
    assert sum((b["savings_usd"] for b in fc.by_style.values()), D("0")) == fc.net_savings_usd_per_pass
    assert sum((b["baseline_ioc_cost_usd"] for b in fc.by_style.values()), D("0")) == fc.baseline_ioc_cost_usd
    assert sum((b["optimized_cost_usd"] for b in fc.by_style.values()), D("0")) == fc.optimized_cost_usd
    assert sum((b["savings_usd"] for b in fc.by_urgency.values()), D("0")) == fc.net_savings_usd_per_pass
    assert sum((b["savings_usd"] for b in fc.by_symbol.values()), D("0")) == fc.net_savings_usd_per_pass


def test_forecast_empty_batch_conserves_zero():
    fc = opt.forecast_execution_savings([], equity_usd=D("50000"), now_ms=NOW_MS)
    assert fc.order_count == 0
    assert fc.total_notional_usd == D("0")
    assert fc.baseline_ioc_cost_usd == D("0")
    assert fc.optimized_cost_usd == D("0")
    assert fc.net_savings_usd_per_pass == D("0")
    assert fc.projected_annual_savings_usd == D("0")
    assert fc.projected_annual_savings_bps == D("0")
    assert fc.usd_conservation_ok is True


def test_forecast_all_emergency_batch_has_zero_savings():
    batch = [
        _ctx(symbol="BTC", urgency=opt.URGENCY_EMERGENCY_FLATTEN, notional_usd=D("10000")),
        _ctx(symbol="ETH", urgency=opt.URGENCY_STOP_LOSS, notional_usd=D("8000")),
    ]
    fc = opt.forecast_execution_savings(batch, equity_usd=D("50000"), now_ms=NOW_MS)
    assert fc.safety_override_count == 2
    assert fc.net_savings_usd_per_pass == D("0")
    assert fc.projected_annual_savings_usd == D("0")
    assert fc.baseline_ioc_cost_usd == fc.optimized_cost_usd


def test_forecast_custom_passes_per_day_and_days_per_year():
    batch = [_ctx(notional_usd=D("3000"), spread_bps=D("6.0"))]
    fc_12 = opt.forecast_execution_savings(batch, equity_usd=D("30000"), now_ms=NOW_MS, passes_per_day=12, days_per_year=365)
    fc_24 = opt.forecast_execution_savings(batch, equity_usd=D("30000"), now_ms=NOW_MS, passes_per_day=24, days_per_year=365)
    assert fc_24.projected_annual_savings_usd == D("2") * fc_12.projected_annual_savings_usd
    assert fc_24.projected_daily_savings_usd == D("2") * fc_12.projected_daily_savings_usd


def test_forecast_accepts_mapping_orders_identically_to_dataclasses():
    dc_orders = opt.build_sample_stack_core_batch(equity_usd=D("30000"), now_ms=NOW_MS)[:6]
    dict_orders = [asdict(o) for o in dc_orders]
    s_dc = opt.build_exec_alpha_snapshot(dc_orders, equity_usd=D("30000"), now_ms=NOW_MS)
    s_dict = opt.build_exec_alpha_snapshot(dict_orders, equity_usd=D("30000"), now_ms=NOW_MS)
    assert s_dc == s_dict


# ---------------------------------------------------------------------------
# 6. Fail-closed validation: stale, future, NaN, Inf, bool, float, range, isolation
# ---------------------------------------------------------------------------


def test_rejects_stale_telemetry():
    stale = _ctx(timestamp_ms=NOW_MS - opt.DEFAULT_MAX_TELEMETRY_AGE_MS - 1)
    with pytest.raises(opt.ExecutionAlphaValidationError, match="stale"):
        opt.select_execution_style(stale, now_ms=NOW_MS)


def test_accepts_exact_boundary_telemetry_age():
    boundary = _ctx(timestamp_ms=NOW_MS - opt.DEFAULT_MAX_TELEMETRY_AGE_MS)
    dec = opt.select_execution_style(boundary, now_ms=NOW_MS)
    assert dec.timestamp_ms == NOW_MS - opt.DEFAULT_MAX_TELEMETRY_AGE_MS


def test_rejects_future_telemetry_timestamp():
    future = _ctx(timestamp_ms=NOW_MS + 1)
    with pytest.raises(opt.ExecutionAlphaValidationError, match="future"):
        opt.select_execution_style(future, now_ms=NOW_MS)


@pytest.mark.parametrize(
    "bad_val",
    [
        D("NaN"),
        D("sNaN"),
        D("Infinity"),
        D("-Infinity"),
        "NaN",
        "Infinity",
        "-Infinity",
        float("nan"),
        float("inf"),
        float("-inf"),
    ],
)
def test_rejects_nan_and_inf_inputs(bad_val):
    with pytest.raises(opt.ExecutionAlphaValidationError):
        opt.select_execution_style(_ctx(spread_bps=bad_val), now_ms=NOW_MS)


@pytest.mark.parametrize(
    "field_name",
    [
        "notional_usd",
        "spread_bps",
        "l2_depth_10bps_usd",
        "volatility_1m_bps",
        "book_imbalance",
        "alpha_decay_bps_per_min",
        "max_chase_window_s",
        "maker_fee_bps",
        "taker_fee_bps",
        "expected_edge_bps",
        "timestamp_ms",
    ],
)
@pytest.mark.parametrize("bad_bool", [True, False])
def test_rejects_bool_inputs_on_all_numeric_order_fields(field_name, bad_bool):
    with pytest.raises(opt.ExecutionAlphaValidationError):
        opt.select_execution_style(_ctx(**{field_name: bad_bool}), now_ms=NOW_MS)


def test_rejects_bool_for_now_ms_and_equity_usd_and_passes():
    with pytest.raises(opt.ExecutionAlphaValidationError):
        opt.select_execution_style(_ctx(), now_ms=True)
    with pytest.raises(opt.ExecutionAlphaValidationError):
        opt.forecast_execution_savings([_ctx()], equity_usd=True, now_ms=NOW_MS)
    with pytest.raises(opt.ExecutionAlphaValidationError):
        opt.forecast_execution_savings([_ctx()], equity_usd=D("30000"), now_ms=NOW_MS, passes_per_day=True)
    with pytest.raises(opt.ExecutionAlphaValidationError):
        opt.forecast_execution_savings([_ctx()], equity_usd=D("30000"), now_ms=NOW_MS, days_per_year=False)


def test_rejects_finite_float_inputs_to_enforce_exact_decimal():
    with pytest.raises(opt.ExecutionAlphaValidationError):
        opt.select_execution_style(_ctx(spread_bps=4.0), now_ms=NOW_MS)
    with pytest.raises(opt.ExecutionAlphaValidationError):
        opt.forecast_execution_savings([_ctx()], equity_usd=30000.0, now_ms=NOW_MS)


@pytest.mark.parametrize("bad_side", ["", "LONG", "SHORT", " BUY ", None, 1])
def test_rejects_invalid_side(bad_side):
    with pytest.raises(opt.ExecutionAlphaValidationError):
        opt.select_execution_style(_ctx(side=bad_side), now_ms=NOW_MS)


@pytest.mark.parametrize("bad_urgency", ["", "URGENT", "MARKET", None, 123])
def test_rejects_invalid_urgency(bad_urgency):
    with pytest.raises(opt.ExecutionAlphaValidationError):
        opt.select_execution_style(_ctx(urgency=bad_urgency), now_ms=NOW_MS)


@pytest.mark.parametrize("bad_imb", [D("-1.0001"), D("1.0001"), D("2"), D("-5")])
def test_rejects_out_of_range_book_imbalance(bad_imb):
    with pytest.raises(opt.ExecutionAlphaValidationError):
        opt.select_execution_style(_ctx(book_imbalance=bad_imb), now_ms=NOW_MS)


@pytest.mark.parametrize(
    "overrides",
    [
        {"notional_usd": D("0")},
        {"notional_usd": D("-100")},
        {"l2_depth_10bps_usd": D("0")},
        {"l2_depth_10bps_usd": D("-5000")},
        {"spread_bps": D("-0.1")},
        {"volatility_1m_bps": D("-1")},
        {"alpha_decay_bps_per_min": D("-0.5")},
        {"max_chase_window_s": D("-1")},
        {"taker_fee_bps": D("-0.5")},
        {"symbol": ""},
        {"symbol": "   "},
        {"symbol": "BTC\nETH"},
    ],
)
def test_rejects_invalid_numeric_bounds_and_symbol(overrides):
    with pytest.raises(opt.ExecutionAlphaValidationError):
        opt.select_execution_style(_ctx(**overrides), now_ms=NOW_MS)


def test_rejects_nonpositive_equity_and_bad_config():
    with pytest.raises(opt.ExecutionAlphaValidationError):
        opt.forecast_execution_savings([_ctx()], equity_usd=D("0"), now_ms=NOW_MS)
    with pytest.raises(opt.ExecutionAlphaValidationError):
        opt.forecast_execution_savings([_ctx()], equity_usd=D("-1000"), now_ms=NOW_MS)
    with pytest.raises(opt.ExecutionAlphaValidationError):
        opt.select_execution_style(_ctx(), now_ms=NOW_MS, cfg=opt.OptimizerConfig(max_clip_count=1))
    with pytest.raises(opt.ExecutionAlphaValidationError):
        opt.select_execution_style(_ctx(), now_ms=NOW_MS, cfg="not-a-config")


@pytest.mark.parametrize("bad_key", ["private_key", "api_secret", "customer_id", "client_order_id", "bearer_token", "kyc_data"])
def test_three_plane_isolation_rejects_forbidden_keys(bad_key):
    with pytest.raises(opt.ThreePlaneIsolationError):
        opt.build_exec_alpha_snapshot([_ctx()], equity_usd=D("30000"), now_ms=NOW_MS, metadata={bad_key: "x"})
    raw_order = {**asdict(_ctx()), bad_key: "x"}
    with pytest.raises(opt.ThreePlaneIsolationError):
        opt.select_execution_style(raw_order, now_ms=NOW_MS)


def test_three_plane_isolation_rejects_embedded_64_hex_private_key():
    fake_priv = "0x" + "de" * 32
    with pytest.raises(opt.ThreePlaneIsolationError):
        opt.select_execution_style(_ctx(order_id=f"ref-{fake_priv}"), now_ms=NOW_MS)
    with pytest.raises(opt.ThreePlaneIsolationError):
        opt.build_exec_alpha_snapshot([_ctx()], equity_usd=D("30000"), now_ms=NOW_MS, metadata={"note": fake_priv})


# ---------------------------------------------------------------------------
# 7. 0x address masking & tamper-evident snapshot verification
# ---------------------------------------------------------------------------


def test_0x_addresses_are_masked_in_symbol_order_id_and_metadata():
    order = _ctx(symbol=f"VAULT-{ADDRESS}", order_id=f"acct-{ADDRESS_LOWER}")
    snap = opt.build_exec_alpha_snapshot(
        [order],
        equity_usd=D("30000"),
        now_ms=NOW_MS,
        metadata={"vault_ref": f"owner={ADDRESS}", "peer": ADDRESS_LOWER},
    )
    serialized = json.dumps(snap)
    assert ADDRESS not in serialized
    assert ADDRESS_LOWER not in serialized
    assert "<masked-address>" in serialized
    assert opt.verify_exec_alpha_snapshot(snap) is True


def test_snapshot_json_round_trip_verifies_with_zero_floats():
    orders = opt.build_sample_stack_core_batch(equity_usd=D("30000"), now_ms=NOW_MS)
    snap = opt.build_exec_alpha_snapshot(orders, equity_usd=D("30000"), now_ms=NOW_MS)
    assert opt.verify_exec_alpha_snapshot(snap) is True
    loaded = json.loads(json.dumps(snap))
    assert opt.verify_exec_alpha_snapshot(loaded) is True

    def _assert_no_floats(obj):
        assert type(obj) is not float
        if isinstance(obj, dict):
            for v in obj.values():
                _assert_no_floats(v)
        elif isinstance(obj, list):
            for v in obj:
                _assert_no_floats(v)

    _assert_no_floats(loaded)


@pytest.mark.parametrize(
    "mutator",
    [
        lambda s: s["summary"].__setitem__("net_savings_usd_per_pass", "999999"),
        lambda s: s["decisions"][0].__setitem__("selected_style", opt.STYLE_IOC_SWEEP),
        lambda s: s.__setitem__("now_ms", s["now_ms"] + 1),
        lambda s: s.__setitem__("equity_usd", "30001"),
        lambda s: s["style_counts"].__setitem__(opt.STYLE_IOC_SWEEP, 999),
    ],
)
def test_verify_detects_sha256_tampering(mutator):
    orders = opt.build_sample_stack_core_batch(equity_usd=D("30000"), now_ms=NOW_MS)[:5]
    snap = opt.build_exec_alpha_snapshot(orders, equity_usd=D("30000"), now_ms=NOW_MS)
    tampered = copy.deepcopy(snap)
    mutator(tampered)
    assert opt.verify_exec_alpha_snapshot(tampered) is False


def test_verify_rejects_tampered_safety_flags_even_when_rehashed():
    snap = opt.build_exec_alpha_snapshot([_ctx()], equity_usd=D("30000"), now_ms=NOW_MS)
    for field_name, bad_val in (
        ("live_order_capable", True),
        ("paper_shadow_only", False),
        ("three_plane_isolated", False),
        ("schema", "apex.fake.v9"),
        ("execution_mode", "LIVE"),
    ):
        tampered = copy.deepcopy(snap)
        tampered.pop("snapshot_sha256")
        tampered[field_name] = bad_val
        tampered["snapshot_sha256"] = opt._sha256_payload(tampered)
        assert opt.verify_exec_alpha_snapshot(tampered) is False


def test_verify_rejects_unmasked_0x_address_even_when_rehashed():
    snap = opt.build_exec_alpha_snapshot([_ctx()], equity_usd=D("30000"), now_ms=NOW_MS, metadata={"tag": "clean"})
    tampered = copy.deepcopy(snap)
    tampered.pop("snapshot_sha256")
    tampered["metadata"]["tag"] = ADDRESS
    tampered["snapshot_sha256"] = opt._sha256_payload(tampered)
    assert opt.verify_exec_alpha_snapshot(tampered) is False


def test_verify_rejects_broken_usd_conservation_even_when_rehashed():
    snap = opt.build_exec_alpha_snapshot([_ctx()], equity_usd=D("30000"), now_ms=NOW_MS)
    tampered = copy.deepcopy(snap)
    tampered.pop("snapshot_sha256")
    tampered["summary"]["net_savings_usd_per_pass"] = "0"
    tampered["snapshot_sha256"] = opt._sha256_payload(tampered)
    assert opt.verify_exec_alpha_snapshot(tampered) is False


@pytest.mark.parametrize(
    "bad_snap",
    [
        None,
        [],
        "not-a-dict",
        {},
        {"schema": opt.SCHEMA, "snapshot_sha256": "short"},
    ],
)
def test_verify_rejects_malformed_snapshots_cleanly(bad_snap):
    assert opt.verify_exec_alpha_snapshot(bad_snap) is False


# ---------------------------------------------------------------------------
# 8. Causal replay proof (prove_causality) & future-drift lookahead negative control
# ---------------------------------------------------------------------------


def _make_causal_frames(count: int = 6) -> list[dict]:
    frames = []
    for idx in range(count):
        ts = NOW_MS + idx * 60_000
        frames.append({
            "now_ms": ts,
            "equity_usd": D("30000") + D(idx * 500),
            "orders": [
                {
                    "symbol": "BTC",
                    "side": "BUY" if idx % 2 == 0 else "SELL",
                    "notional_usd": D("2500") + D(idx * 100),
                    "urgency": opt.URGENCY_ROUTINE_REBALANCE,
                    "spread_bps": D("4.0") + D(idx) * D("0.2"),
                    "l2_depth_10bps_usd": D("200000"),
                    "volatility_1m_bps": D("5.0") + D(idx) * D("0.5"),
                    "book_imbalance": D("0.05") * D(idx - 2),
                    "alpha_decay_bps_per_min": D("0.5"),
                    "max_chase_window_s": D("45"),
                    "timestamp_ms": ts - 1_000,
                    "maker_fee_bps": D("1.5"),
                    "taker_fee_bps": D("4.5"),
                    "expected_edge_bps": D("20"),
                    "order_id": f"causal-{idx}",
                },
            ],
        })
    return frames


def test_prove_causality_passes_on_exec_alpha_digest_series():
    frames = _make_causal_frames(6)
    proof = prove_causality(opt.exec_alpha_digest_series, frames, cuts=[1, 2, 3, 4, 5], seed=42)
    assert proof["passed"] is True
    assert proof["offending_index"] is None
    assert set(proof["prefix_sha256"]) == {1, 2, 3, 4, 5}
    assert all(len(h) == 64 for h in proof["prefix_sha256"].values())


def test_prove_causality_negative_control_catches_future_drift_lookahead():
    frames = _make_causal_frames(6)

    def leaky_future_drift_series(rows):
        # Deliberate lookahead negative control: peek at the next bar's volatility
        # to adjust the current bar's alpha_decay_bps_per_min before scoring.
        adjusted = []
        for idx, row in enumerate(rows):
            item = copy.deepcopy(row)
            if idx + 1 < len(rows):
                nxt_orders = rows[idx + 1].get("orders", [])
                if nxt_orders and isinstance(nxt_orders[0], dict):
                    nxt_vol = nxt_orders[0].get("volatility_1m_bps")
                    if isinstance(nxt_vol, D) and nxt_vol.is_finite() and nxt_vol >= 0:
                        item["orders"][0]["alpha_decay_bps_per_min"] = D("0.5") + nxt_vol
            adjusted.append(item)
        return opt.exec_alpha_digest_series(adjusted)

    proof = prove_causality(leaky_future_drift_series, frames, cuts=[3], seed=42)
    assert proof["passed"] is False
    assert proof["offending_index"] == 2
    assert proof["actual_sha256"] != proof["prefix_sha256"][3]


def test_exec_alpha_digest_series_fails_closed_on_invalid_or_nonmonotonic_frames():
    frames = _make_causal_frames(3)
    bad_frames = [
        frames[0],
        {"now_ms": frames[0]["now_ms"] - 1000, "equity_usd": D("30000"), "orders": frames[0]["orders"]},
        "not-a-mapping",
        frames[2],
    ]
    digests = opt.exec_alpha_digest_series(bad_frames)
    assert len(digests) == 4
    assert digests[1] == digests[2]
    assert digests[0] != digests[1]
    assert digests[3] != digests[1]


def test_exec_alpha_digest_series_refuses_forbidden_keys():
    frames = _make_causal_frames(2)
    frames[1]["metadata"] = {"private_key": "nope"}
    with pytest.raises(opt.ThreePlaneIsolationError):
        opt.exec_alpha_digest_series(frames)


# ---------------------------------------------------------------------------
# 9. Atomic CLI output
# ---------------------------------------------------------------------------


def test_cli_offline_sample_writes_verified_atomic_json(tmp_path):
    out_file = tmp_path / "nested" / "exec_alpha_optimizer.json"
    rc = opt.main(["--offline-sample", "--out", str(out_file)])
    assert rc == 0
    assert out_file.is_file()
    leftovers = list(out_file.parent.glob("*.tmp"))
    assert leftovers == []
    payload = json.loads(out_file.read_text(encoding="utf-8"))
    assert opt.verify_exec_alpha_snapshot(payload) is True
    assert payload["summary"]["order_count"] == 42
    assert payload["summary"]["usd_conservation_ok"] is True


def test_cli_subprocess_execution_windows_safe(tmp_path):
    out_file = tmp_path / "subproc_exec_alpha.json"
    proc = subprocess.run(
        [
            sys.executable,
            "-X",
            "specialize=0",
            "-m",
            "apex.execution_alpha_optimizer",
            "--offline-sample",
            "--out",
            str(out_file),
            "--equity-usd",
            "250000",
        ],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(out_file.read_text(encoding="utf-8"))
    assert opt.verify_exec_alpha_snapshot(payload) is True
    assert payload["equity_usd"] == "250000"


def test_cli_atomic_replace_overwrites_existing_file_cleanly(tmp_path):
    out_file = tmp_path / "exec_alpha_optimizer.json"
    out_file.write_text("stale-prior-content", encoding="utf-8")
    rc = opt.main(["--offline-sample", "--out", str(out_file), "--equity-usd", "50000"])
    assert rc == 0
    payload = json.loads(out_file.read_text(encoding="utf-8"))
    assert opt.verify_exec_alpha_snapshot(payload) is True
    assert payload["equity_usd"] == "50000"
    assert list(tmp_path.glob("*.tmp")) == []


# ---------------------------------------------------------------------------
# 10. Additional edge-case & invariant coverage (>= 55 distinct test functions)
# ---------------------------------------------------------------------------


def test_deadband_exact_boundary_equal_to_round_trip_cost_executes():
    base = opt.select_execution_style(_ctx(expected_edge_bps=None), now_ms=NOW_MS)
    decision = opt.select_execution_style(_ctx(expected_edge_bps=base.round_trip_cost_bps), now_ms=NOW_MS)
    assert decision.selected_style == base.selected_style
    assert decision.suppression_reason is None


def test_reduce_risk_split_twap_respects_reduce_risk_max_clip_cap():
    decision = opt.select_execution_style(
        _ctx(
            urgency=opt.URGENCY_REDUCE_RISK,
            notional_usd=D("120000"),
            l2_depth_10bps_usd=D("25000"),
            book_imbalance=D("0.70"),
            expected_edge_bps=None,
        ),
        now_ms=NOW_MS,
    )
    assert decision.selected_style == opt.STYLE_SPLIT_TWAP_IOC
    assert 2 <= decision.recommended_clip_count <= opt.OptimizerConfig().reduce_risk_max_clip_count


def test_unknown_mapping_fields_and_invalid_orders_container_fail_closed():
    bad_mapping = {**asdict(_ctx()), "unknown_extra_field": D("1")}
    with pytest.raises(opt.ExecutionAlphaValidationError, match="unknown"):
        opt.select_execution_style(bad_mapping, now_ms=NOW_MS)
    with pytest.raises(opt.ExecutionAlphaValidationError):
        opt.forecast_execution_savings("not-a-sequence", equity_usd=D("30000"), now_ms=NOW_MS)
    with pytest.raises(opt.ExecutionAlphaValidationError):
        opt.forecast_execution_savings({"not": "a-list"}, equity_usd=D("30000"), now_ms=NOW_MS)


def test_duplicate_metadata_key_after_0x_masking_fails_closed():
    with pytest.raises(opt.ExecutionAlphaValidationError, match="duplicate key"):
        opt.build_exec_alpha_snapshot(
            [_ctx()],
            equity_usd=D("30000"),
            now_ms=NOW_MS,
            metadata={ADDRESS: "first", ADDRESS_LOWER: "second"},
        )


def test_verify_rejects_injected_float_even_when_rehashed():
    snap = opt.build_exec_alpha_snapshot([_ctx()], equity_usd=D("30000"), now_ms=NOW_MS, metadata={"scale": "1"})
    tampered = copy.deepcopy(snap)
    tampered.pop("snapshot_sha256")
    tampered["metadata"]["scale"] = 1.5
    tampered["snapshot_sha256"] = opt._sha256_payload(tampered)
    assert opt.verify_exec_alpha_snapshot(tampered) is False


def test_verify_rejects_uppercase_or_non_hex_sha256():
    snap = opt.build_exec_alpha_snapshot([_ctx()], equity_usd=D("30000"), now_ms=NOW_MS)
    upper = copy.deepcopy(snap)
    upper["snapshot_sha256"] = str(upper["snapshot_sha256"]).upper()
    assert opt.verify_exec_alpha_snapshot(upper) is False
    nonhex = copy.deepcopy(snap)
    nonhex["snapshot_sha256"] = "z" * 64
    assert opt.verify_exec_alpha_snapshot(nonhex) is False


def test_high_volatility_and_toxic_opposing_imbalance_increase_maker_adverse_fill_cost():
    calm = opt.select_execution_style(
        _ctx(side="BUY", volatility_1m_bps=D("4.0"), book_imbalance=D("0")),
        now_ms=NOW_MS,
    )
    toxic = opt.select_execution_style(
        _ctx(side="BUY", volatility_1m_bps=D("25.0"), book_imbalance=D("-0.85")),
        now_ms=NOW_MS,
    )
    calm_cost = calm.tactic_evaluations[opt.STYLE_POST_ONLY_MAKER_CHASE].expected_cost_bps
    toxic_cost = toxic.tactic_evaluations[opt.STYLE_POST_ONLY_MAKER_CHASE].expected_cost_bps
    assert calm_cost is not None and toxic_cost is not None
    assert toxic_cost > calm_cost


def test_forecast_equity_scaling_from_30k_to_250k_conserves_usd_at_every_tier():
    tiers = (D("30000"), D("75000"), D("150000"), D("250000"))
    forecasts = []
    for eq in tiers:
        batch = opt.build_sample_stack_core_batch(equity_usd=eq, now_ms=NOW_MS)
        fc = opt.forecast_execution_savings(batch, equity_usd=eq, now_ms=NOW_MS)
        assert fc.usd_conservation_ok is True
        assert fc.baseline_ioc_cost_usd - fc.optimized_cost_usd == fc.net_savings_usd_per_pass
        assert fc.projected_annual_savings_usd > D("0")
        forecasts.append(fc)
    # Annual dollar savings scale up monotonically as funded equity grows from $30k -> $250k.
    for lo, hi in zip(forecasts, forecasts[1:]):
        assert hi.projected_annual_savings_usd > lo.projected_annual_savings_usd


def test_negative_zero_decimal_inputs_normalize_cleanly():
    dec = opt.select_execution_style(
        _ctx(book_imbalance=D("-0.0"), alpha_decay_bps_per_min=D("-0.0")),
        now_ms=NOW_MS,
    )
    snap = opt.build_exec_alpha_snapshot([_ctx(book_imbalance=D("-0.0"))], equity_usd=D("30000"), now_ms=NOW_MS)
    assert dec.selected_style == opt.STYLE_POST_ONLY_MAKER_CHASE
    assert opt.verify_exec_alpha_snapshot(snap) is True
    assert '"-0"' not in json.dumps(snap)

