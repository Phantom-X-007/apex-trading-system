"""Fixture tests for the opt-in archived strategy overlays."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from decimal import Decimal, localcontext
from importlib import import_module

import pytest

from apex.trials import REGISTRY_TRIALS

CONTINUATIONS = ("breakout_strategy", "momentum_strategy", "trend_continuation")
FADES = ("liquidity_sweep", "mean_reversion_strategy", "sr_fibo_wrapper")
THRONE = tuple(f"apex.throne.strategies.{name}" for name in (*CONTINUATIONS, *FADES, "scalping_strategy"))
POLICY = "apex.strategies.hl_mm.policy"
PAPER = "apex.strategies.hl_mm.paper"
MM_STUDY = "apex.strategies.hl_mm.study"
GOLD = "apex.gold_sar.study"
GRID = "apex.strategies.stopgrid_study"
MODULES = (*THRONE, POLICY, PAPER, MM_STUDY, GOLD, GRID)


def overlay(name, **inputs):
    return import_module(name).apply_wave33_infra_overlay(**inputs)


@pytest.mark.parametrize("name", MODULES)
def test_shadow_contract_and_live_refusal(name):
    module = import_module(name)
    assert module.WAVE33_INFRA_UPGRADED is True
    assert module.WAVE34_RESURRECTION_UPGRADED is True
    if name not in THRONE:
        assert module.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
        assert module.PAPER_SHADOW_ONLY is True
        assert module.LIVE_ORDER_CAPABLE is module.live_order_capable is False
    result = overlay(name)
    assert result["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert result["paper_shadow_only"] is True
    assert result["live_order_capable"] is False
    assert result["allowed"] is False
    with pytest.raises(PermissionError):
        overlay(name, live=True, reduce_only=True)


@pytest.mark.parametrize("name", MODULES)
@pytest.mark.parametrize("value", [True, float("nan"), "Infinity", Decimal("-Infinity")])
def test_invalid_numeric_timestamp_raises(name, value):
    with pytest.raises(ValueError, match="now_ms"):
        overlay(name, now_ms=value)


@pytest.mark.parametrize("name", MODULES)
@pytest.mark.parametrize("intent", [
    {"reduce_only": True}, {"reduce_only": True, "order_intent": "EXIT"},
    {"order_intent": " halt "}, {"order_intent": "FLATTEN"},
])
def test_reductions_bypass_even_unusable_telemetry(name, intent):
    result = overlay(name, telemetry_ts_ms=Decimal("NaN"), now_ms=1, **intent)
    assert result["allowed"] is result["risk_reduction_bypass"] is True
    assert result["effective_size_mult"] == "1"
    assert result["veto_reasons"] == []


@pytest.mark.parametrize("name", MODULES)
@pytest.mark.parametrize("observed, reason", [(1001, "FUTURE_TELEMETRY"), (949, "STALE_TELEMETRY")])
def test_unusable_telemetry_fails_closed(name, observed, reason):
    result = overlay(name, now_ms=1000, telemetry_ts_ms=observed, max_age_ms=50)
    assert result["allowed"] is False
    assert result["effective_size_mult"] == "0"
    assert reason in result["veto_reasons"]


THRONE_INPUTS = dict(
    now_ms=1000, telemetry_ts_ms=999, price="100", atr="1.25", side=1,
    btc_price="65000", btc_ma200="60000", r2_box_stress_bp="100",
    bocpd_changepoint_prob="0.2", conformal_halfwidth_bps="1", vpin="0.25",
    o4_manipulation_veto=False, symbol="xyz:XYZ100", hip3_growth_mode=True,
    hl_cancel_priority_rtt_ms="20", expected_edge_bps="20", execution_style="ALO_MAKER",
    round_trip_spread_bps="0.5", round_trip_slippage_bps="0.45", funding_drag_bps="0.1",
)


@pytest.mark.parametrize("name", THRONE)
def test_throne_exact_stop_cost_and_regime(name):
    inputs = dict(THRONE_INPUTS, o2_cascade_side=1 if name.rsplit(".", 1)[1] in CONTINUATIONS else 0)
    result = overlay(name, **inputs)
    assert result["allowed"] is True
    assert Decimal(result["stop_price"]) == Decimal("95")
    assert Decimal(result["stop_distance"]) == Decimal("5")
    assert Decimal(result["maker_fee_bps"]) == Decimal("0.3")
    assert Decimal(result["round_trip_cost_bps"]) == Decimal("3.65")
    assert Decimal(result["minimum_edge_bps"]) == Decimal("7.30")
    assert result["nettable_flow_tag"] == "CENTER_BOOK_NETTABLE"
    assert Decimal(result["regime_size_mult"]) == Decimal("0.5")
    assert 0 < Decimal(result["effective_size_mult"]) < Decimal("0.5")
    with localcontext() as ctx:
        ctx.prec = 3
        assert overlay(name, **inputs) == result
    assert Decimal(overlay(name, **dict(inputs, r2_box_stress_bp=130))["regime_size_mult"]) == Decimal("0.25")
    blocked = overlay(name, **dict(inputs, expected_edge_bps="7.30"))
    assert blocked["allowed"] is False
    assert blocked["nettable_flow_tag"] is None
    assert overlay(name, **dict(inputs, o4_manipulation_veto=True))["allowed"] is False


@pytest.mark.parametrize("name", CONTINUATIONS)
def test_continuation_requires_same_side_cascade(name):
    module = f"apex.throne.strategies.{name}"
    for side in (0, -1):
        assert overlay(module, **THRONE_INPUTS, o2_cascade_side=side)["allowed"] is False
    short = overlay(module, **dict(THRONE_INPUTS, side=-1), o2_cascade_side=-1)
    assert short["allowed"] is True
    assert Decimal(short["stop_price"]) == Decimal("105")


@pytest.mark.parametrize("name", FADES)
def test_fades_veto_any_cascade_or_extreme_vpin(name):
    module = f"apex.throne.strategies.{name}"
    assert overlay(module, **THRONE_INPUTS, o2_cascade_side=1)["allowed"] is False
    assert overlay(module, **dict(THRONE_INPUTS, vpin="0.70"), o2_cascade_side=0)["allowed"] is False


def test_scalping_has_no_taker_fallback_and_stricter_latency():
    name = "apex.throne.strategies.scalping_strategy"
    below = overlay(name, **dict(THRONE_INPUTS, hl_cancel_priority_rtt_ms="20.001"), o2_cascade_side=0)
    assert below["allowed"] is False
    assert below["taker_fallback_allowed"] is False
    assert overlay(name, **dict(THRONE_INPUTS, execution_style="TAKER"), o2_cascade_side=0)["allowed"] is False


POLICY_INPUTS = dict(now_ms=1000, telemetry_ts_ms=999, hl_cancel_priority_rtt_ms="40", vpin="0.6",
                     markout_bps="-1.25", inventory_fraction="0.5", signed_flow_imbalance="0.2",
                     venue="hyperliquid", o4_manipulation_veto=False, symbol="xyz:XYZ100", hip3_growth_mode=True)


def test_mm_policy_skews_and_widens_before_toxicity_halt():
    result = overlay(POLICY, **POLICY_INPUTS)
    assert result["allowed"] and result["cancel_priority_eligible"]
    assert Decimal(result["maker_fee_bps"]) == Decimal("0.3")
    assert Decimal(result["bid_extra_width_bps"]) > Decimal(result["ask_extra_width_bps"]) > 0
    assert overlay(POLICY, **dict(POLICY_INPUTS, vpin="0.70"))["passive_quotes_paused"]
    assert overlay(POLICY, **dict(POLICY_INPUTS, venue="Drift Protocol"))["allowed"] is False
    assert overlay(POLICY, **dict(POLICY_INPUTS, o4_manipulation_veto=True))["allowed"] is False
    assert overlay(POLICY, **dict(POLICY_INPUTS, hl_cancel_priority_rtt_ms="40.001"))["allowed"] is False


def test_paper_tracks_signed_inventory_crossing_and_mature_markouts():
    inputs = dict(now_ms=6000, telemetry_ts_ms=5999, inventory_qty="0.2", fill_qty="0.1",
                  fill_price="100", fill_ts_ms=1000, mid_observations=((2000, "99.5"), (6000, "100.2"), (31000, "300")),
                  desired_delta_qty="0.9", peer_delta_qty="-0.4")
    result = overlay(PAPER, **inputs)
    assert result["allowed"] is True
    assert Decimal(result["inventory_qty"]) == Decimal("0.3")
    assert Decimal(result["internal_crossed_qty"]) == Decimal("0.4")
    assert Decimal(result["external_residual_qty"]) == Decimal("0.5")
    assert result["nettable_flow_tag"] == "CENTER_BOOK_NETTABLE"
    assert [Decimal(result["markouts_bps"][key]) for key in ("1s", "5s")] == [Decimal("-50"), Decimal("20")]
    assert result["markouts_bps"]["30s"] is None
    assert result == overlay(PAPER, **dict(inputs, mid_observations=((2000, "99.5"), (6000, "100.2"), (31000, "55"))))
    stale = overlay(PAPER, **dict(inputs, telemetry_ts_ms=1))
    assert stale["passive_quotes_paused"]
    assert stale["nettable_flow_tag"] is None
    assert Decimal(stale["internal_crossed_qty"]) == 0
    assert Decimal(stale["inventory_qty"]) == Decimal("0.3")


def test_paper_short_markout_and_residual_keep_the_fill_and_flow_signs():
    result = overlay(
        PAPER, now_ms=31_000, telemetry_ts_ms=31_000,
        inventory_qty="0.1", fill_qty="-0.3", fill_price="200", fill_ts_ms=1000,
        mid_observations=((4100, "150"), (31_000, "199.5")),
        desired_delta_qty="-0.7", peer_delta_qty="0.9",
    )
    assert Decimal(result["inventory_qty"]) == Decimal("-0.2")
    assert Decimal(result["internal_crossed_qty"]) == Decimal("-0.7")
    assert Decimal(result["external_residual_qty"]) == 0
    assert result["markouts_bps"]["1s"] is None  # First mid arrived past the permitted horizon lag.
    assert result["markouts_bps"]["5s"] is None
    assert Decimal(result["markouts_bps"]["30s"]) == 25


def timestamp(hour, minute):
    return int(datetime(2026, 11, 30, hour, minute, tzinfo=timezone.utc).timestamp()) * 1000


MARKET = dict(now_ms=1000, telemetry_ts_ms=999, atr="2", hl_cancel_priority_rtt_ms="40", vpin="0.2",
              expected_edge_bps="20", symbol="xyz:GOLD", hip3_growth_mode=False,
              round_trip_spread_bps="0.5", round_trip_slippage_bps="0.5", funding_drag_bps="0.1")
GOLD_INPUTS = dict(MARKET, now_ms=timestamp(15, 30), telemetry_ts_ms=timestamp(15, 30),
                   side=1, trail_anchor_price="2000", previous_stop_price="1995",
                   btc_price="59000", btc_ma200="60000", r2_box_stress_bp="100",
                   local_funding_interval_hours=1, peer_funding_interval_hours=8)
GRID_INPUTS = dict(MARKET, base_grid_spacing="2.5", bocpd_changepoint_prob="0.2")
MM_INPUTS = {key: MARKET[key] for key in ("now_ms", "telemetry_ts_ms", "atr", "hl_cancel_priority_rtt_ms", "vpin")}
PROOF = hashlib.sha256(b"observed prefix").hexdigest()
EVIDENCE = dict(prefix_sha256=PROOF, shuffled_prefix_sha256=PROOF, dsr="0.91", pbo="0.50",
                dsr_trial_count=REGISTRY_TRIALS, purged_walk_forward_passed=True)


@pytest.mark.parametrize("name, inputs", [(MM_STUDY, MM_INPUTS), (GOLD, GOLD_INPUTS), (GRID, GRID_INPUTS)])
def test_study_promotion_requires_separate_causality_and_statistics(name, inputs):
    assert overlay(name, **inputs)["allowed"] is True
    assert overlay(name, **inputs)["promotion_eligible"] is False
    assert overlay(name, **inputs, **EVIDENCE)["promotion_eligible"] is True
    for field, value in (
        ("shuffled_prefix_sha256", "0" * 64), ("dsr", "0.90"), ("pbo", "0.50001"),
        ("dsr_trial_count", REGISTRY_TRIALS - 1), ("purged_walk_forward_passed", False),
    ):
        assert overlay(name, **inputs, **dict(EVIDENCE, **{field: value}))["promotion_eligible"] is False


def test_mm_study_config_fixes_inventory_stop_and_vpin_threshold():
    result = overlay(MM_STUDY, **MM_INPUTS)
    assert Decimal(result["inventory_stop_distance"]) == 8
    assert overlay(MM_STUDY, **dict(MM_INPUTS, vpin="0.70"))["allowed"] is False


def test_gold_trailing_stop_ratchets_and_session_clock_vetoes_settlement():
    result = overlay(GOLD, **GOLD_INPUTS)
    assert result["active_sessions"] == ["LONDON", "NYSE"]
    assert Decimal(result["trailing_stop_price"]) == 1995
    assert Decimal(result["regime_size_mult"]) == Decimal("0.25")
    assert result["h6_schedule_mismatch"] is True
    at_settlement = timestamp(16, 0)
    result = overlay(GOLD, **dict(GOLD_INPUTS, now_ms=at_settlement, telemetry_ts_ms=at_settlement))
    assert result["h5_settlement_window"] is True
    assert result["allowed"] is False
    tokyo = timestamp(4, 30)
    paxg = overlay(GOLD, **dict(GOLD_INPUTS, now_ms=tokyo, telemetry_ts_ms=tokyo, symbol="PAXG"))
    assert paxg["allowed"] is True
    assert paxg["active_sessions"] == ["ASIA"]
    assert Decimal(paxg["maker_fee_bps"]) == Decimal("1.5")


def test_stopgrid_spacing_trend_break_and_causal_prefix():
    traces = [dict(GRID_INPUTS, bocpd_changepoint_prob=p) for p in ("0.1", "0.2", "0.50", "0.75")]
    outcomes = [overlay(GRID, **row) for row in traces]
    assert Decimal(outcomes[0]["grid_spacing"]) == 3
    assert outcomes[0]["nettable_flow_tag"] == "CENTER_BOOK_NETTABLE"
    assert outcomes[2]["allowed"] is False
    assert Decimal(overlay(GRID, **dict(GRID_INPUTS, base_grid_spacing="4.2"))["grid_spacing"]) == Decimal("4.2")
    altered = traces[:2] + [dict(traces[3], atr="10"), dict(traces[2], atr="20")]
    replayed = [overlay(GRID, **row) for row in altered]
    assert prefix_digest(outcomes) == prefix_digest(replayed)
    assert outcomes[2:] != replayed[2:]


def prefix_digest(rows):
    return hashlib.sha256(json.dumps(rows[:2], sort_keys=True).encode()).hexdigest()


@pytest.mark.parametrize("name", THRONE)
def test_throne_future_shuffle_leaves_all_prefix_outputs_unchanged(name):
    cascade = 1 if name.rsplit(".", 1)[1] in CONTINUATIONS else 0
    rows = [dict(THRONE_INPUTS, o2_cascade_side=cascade, atr=atr) for atr in ("0.5", "1", "2", "3")]
    baseline = [overlay(name, **row) for row in rows]
    shuffled = rows[:2] + [dict(rows[3], atr="4"), rows[2]]
    replayed = [overlay(name, **row) for row in shuffled]
    assert prefix_digest(baseline) == prefix_digest(replayed)
    assert baseline[2:] != replayed[2:]


@pytest.mark.parametrize("name, inputs, field", [
    (THRONE[0], dict(THRONE_INPUTS, o2_cascade_side=1), "atr"),
    (POLICY, POLICY_INPUTS, "markout_bps"),
    (PAPER, {}, "inventory_qty"),
    (MM_STUDY, MM_INPUTS, "vpin"),
    (GOLD, GOLD_INPUTS, "funding_drag_bps"),
    (GRID, GRID_INPUTS, "bocpd_changepoint_prob"),
])
@pytest.mark.parametrize("value", [True, Decimal("NaN"), float("inf")])
def test_invalid_overlay_metrics_never_get_coerced(name, inputs, field, value):
    with pytest.raises(ValueError, match=field):
        overlay(name, **dict(inputs, **{field: value}))
