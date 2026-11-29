"""Offline fixtures for the Wave 20-C execution and carry model."""

import hashlib
import json
from decimal import Decimal, localcontext

import pytest

from apex import tuesday_execution_alpha_engine as engine

D = Decimal
HOUR = 3_600_000
NOW = 10 * HOUR


def execution(**overrides):
    return {
        "spread_bp": "4", "book_depth_usd": "10000", "realized_vol_bp": "2",
        "order_notional_usd": "100", "tick_size_bp": "0.1", "observed_ms": NOW,
        **overrides,
    }


def optimize(**overrides):
    return engine.optimize_alo_execution(now_ms=NOW, **execution(**overrides))


def funding(*rates, end=NOW):
    return [
        {"timestamp_ms": end - (len(rates) - 1 - i) * HOUR, "funding_rate": rate}
        for i, rate in enumerate(rates)
    ]


def risk(*, ratio="10", rate="0", end=NOW):
    return [
        {"timestamp_ms": end - 120_000, "open_interest_usd": "1000", "book_depth_usd": "100", "funding_rate": "-0.0001"},
        {"timestamp_ms": end - 60_000, "open_interest_usd": "1000", "book_depth_usd": "100", "funding_rate": "0.0001"},
        {"timestamp_ms": end, "open_interest_usd": D(ratio) * 100, "book_depth_usd": "100", "funding_rate": rate},
    ]


def allocate(series, **kwargs):
    return engine.allocate_carry_tilt(series, now_ms=NOW, equity_usd="10000", **kwargs)


def throttle(bars=None, **overrides):
    return engine.compute_cascade_throttle(
        risk() if bars is None else bars, now_ms=NOW, **{"drawdown_pct": "0", **overrides}
    )


def test_calm_deep_book_posts_at_touch():
    actual = optimize()
    assert actual["order_type"] == "ALO_POST_ONLY"
    assert actual["tick_offset"] == 0
    with localcontext() as ctx:
        ctx.prec = 50
        assert actual["expected_savings_usd"] == actual["expected_savings_bp"] / 100


def test_expected_value_and_breakeven_on_hand_calculated_book():
    with localcontext() as ctx:
        ctx.prec = 50
        entry = optimize(realized_vol_bp="0", book_depth_usd="100")["candidates"][0]
        assert entry["fill_probability"] == D("0.5")
        assert entry["half_spread_capture_bp"] == D("2")
        assert entry["chase_slippage_bp"] == D("1")
        assert entry["expected_savings_bp"] == D("2")
        assert entry["breakeven_fill_prob"] == D(1) / 6


def test_large_ticks_can_favor_posting_two_ticks_away():
    actual = optimize(tick_size_bp="30", realized_vol_bp="0")
    assert actual["tick_offset"] == 2
    assert {row["tick_offset"] for row in actual["candidates"]} == {0, 1, 2}


def test_partial_maker_allocation_can_beat_full_maker():
    actual = optimize(book_depth_usd="50", realized_vol_bp="0")
    assert actual["order_type"] == "SPLIT_ALO_IOC"
    assert actual["alo_notional_usd"] == actual["ioc_notional_usd"] == D("50")
    assert actual["expected_savings_bp"] == D("1")


def test_does_not_split_below_venue_clip_minimum():
    actual = optimize(order_notional_usd="19.999", book_depth_usd="10")
    assert all(row["order_type"] == "ALO_POST_ONLY" for row in actual["candidates"])


def test_split_clips_preserve_every_digit_of_the_order_notional():
    notional = D("2000000000000000000000000.000000000000000000000000000000000002")
    actual = optimize(order_notional_usd=notional, book_depth_usd="1e24", realized_vol_bp="0")
    assert actual["order_type"] == "SPLIT_ALO_IOC"
    with localcontext() as ctx:
        ctx.prec = 80
        assert actual["alo_notional_usd"] == notional / 2
        assert actual["alo_notional_usd"] + actual["ioc_notional_usd"] == notional


@pytest.mark.parametrize("attrs", [
    {"realized_vol_bp": "100"}, {"maker_fee_bp": "100"}, {"book_depth_usd": "0"},
])
def test_ioc_wins_when_alo_has_no_positive_edge(attrs):
    actual = optimize(**attrs)
    assert actual["order_type"] == "IOC_TAKER"
    assert actual["expected_savings_bp"] == actual["expected_savings_usd"] == 0


@pytest.mark.parametrize("urgency", ["EMERGENCY_FLATTEN", "REDUCE_ONLY", "STOP_EXIT"])
@pytest.mark.parametrize("notional", ["9.99", "100"])
def test_risk_reductions_are_immediate_ioc(urgency, notional):
    actual = optimize(urgency=urgency, order_notional_usd=notional)
    assert actual["order_type"] == "IOC_TAKER"
    assert actual["candidates"] == []
    assert actual["ioc_notional_usd"] == D(notional)


def test_subminimum_opening_has_no_order():
    actual = optimize(order_notional_usd="9.99")
    assert actual["status"] == "VENUE_SKIP"
    assert actual["alo_notional_usd"] == actual["ioc_notional_usd"] == 0


@pytest.mark.parametrize("field,bad", [
    ("spread_bp", 1.0), ("spread_bp", True), ("spread_bp", "0"), ("spread_bp", "-1"),
    ("order_notional_usd", "-1"), ("order_notional_usd", "0"), ("book_depth_usd", "-1"),
    ("realized_vol_bp", "NaN"), ("realized_vol_bp", D("sNaN")), ("maker_fee_bp", "-1"),
    ("taker_fee_bp", "Inf"), ("taker_fee_bp", "-Inf"), ("tick_size_bp", "0"),
    ("observed_ms", NOW - 30_001), ("observed_ms", NOW + 1), ("observed_ms", True),
    ("observed_ms", str(NOW)), ("urgency", "FAST"),
])
def test_execution_rejects_invalid_telemetry(field, bad):
    with pytest.raises(ValueError):
        optimize(**{field: bad})


def test_carry_pays_positive_funding_to_shorts_and_annualizes_hourly():
    actual = allocate({"BTC": funding("0.0001", "0.0001"), "ETH": funding("-0.0001", "-0.0001")})
    assert actual["target_weights"] == {"BTC": D("-0.05"), "ETH": D("0.05")}
    assert actual["coins"]["BTC"]["funding_ewma_hourly"] == D("0.0001")
    assert actual["coins"]["BTC"]["gross_annualized_carry"] == D("0.876")
    assert actual["coins"]["BTC"]["net_annualized_carry"] == D("0.8751")


def test_carry_tilts_only_to_persistent_positive_net_carry():
    actual = allocate(
        {"BTC": funding("0.001", "-0.001", "0.001", "0"), "ETH": funding("0.00000001")},
        ewma_alpha="0.5", turnover_drag_bp="10",
    )
    assert actual["coins"]["BTC"]["funding_ewma_hourly"] == D("0.00025")
    assert actual["coins"]["BTC"]["sign_persistence"] == D("0.5")
    assert actual["coins"]["BTC"]["net_annualized_carry"] == D("1.0931")
    assert actual["target_weights"]["ETH"] == 0


def test_balanced_pair_can_be_optimal_under_both_binding_net_caps():
    actual = allocate(
        {"BTC": funding("-0.005"), "SOL": funding("0.004"),
         "DOGE": funding("-0.003"), "ETH": funding("0.0025")},
        max_coin_weight="0.5", max_gross_leverage="0.4", max_net_dollar="0", max_net_alts="0",
    )
    assert actual["target_weights"] == {"BTC": D("0.2"), "DOGE": D(0), "ETH": D("-0.2"), "SOL": D(0)}


def test_best_compensating_pairs_can_open_capacity_without_scaling_best_coin():
    actual = allocate(
        {"BTC": funding("-0.005"), "SOL": funding("-0.004"), "ETH": funding("0.003"), "DOGE": funding("0.0001")},
        max_coin_weight="0.5", max_gross_leverage="1", max_net_dollar="0.1", max_net_alts="0.1",
    )
    assert actual["target_weights"] == {"BTC": D("0.5"), "DOGE": D(0), "ETH": D("-0.45"), "SOL": D("0.05")}


@pytest.mark.parametrize("sign", ["", "-"])
def test_exposure_caps_hold_on_one_sided_books(sign):
    actual = allocate(
        {coin: funding(sign + "0.001") for coin in ("BTC", "ETH", "SOL", "AVAX", "ADA")},
        max_coin_weight="0.1",
    )
    assert actual["gross_leverage"] == D("0.25")
    assert abs(actual["net_dollar"]) == D("0.25")
    assert abs(actual["net_alts"]) <= D("0.25")
    assert max(map(abs, actual["target_weights"].values())) <= D("0.1")


def test_alt_cap_excludes_btc_and_eth_and_is_independent_of_net_dollar():
    actual = allocate(
        {"BTC": funding("0.001"), "ETH": funding("0.0009"), "SOL": funding("-0.001"), "ADA": funding("-0.0009")},
        max_coin_weight="0.2", max_gross_leverage="1",
    )
    assert actual["net_alts"] == D("0.25")
    assert actual["net_dollar"] == D("-0.15")


@pytest.mark.parametrize("limit,status", [("0.00099999", "VENUE_SKIP"), ("0.001", "ELIGIBLE"), ("0.00100001", "ELIGIBLE")])
def test_venue_minimum_uses_exact_delta(limit, status):
    actual = allocate({"BTC": funding("0.001")}, max_coin_weight=limit)
    assert actual["coins"]["BTC"]["order_status"] == status
    assert actual["coins"]["BTC"]["desired_delta_usd"] == -D(limit) * 10000
    if status == "VENUE_SKIP":
        assert actual["coins"]["BTC"]["order_delta_usd"] == 0


def test_subminimum_skip_cannot_orphan_an_eligible_hedge_leg():
    actual = allocate(
        {"BTC": funding("-0.001"), "ETH": funding("0.002")},
        current_weights={"BTC": "0.0485", "ETH": "-0.0485", "SOL": "-0.0005"},
        max_net_dollar="0.0005", max_net_alts="0.0005", max_gross_leverage="0.0995",
    )
    assert actual["coins"]["SOL"]["order_status"] == "VENUE_SKIP"
    assert actual["coins"]["ETH"]["order_status"] == "CAP_HOLD"
    assert abs(sum(actual["projected_weights"].values())) <= D("0.0005")


def test_filter_applies_to_changes_from_existing_signed_weights():
    actual = allocate({"SOL": funding("0.001")}, current_weights={"SOL": "-0.0491"})
    assert actual["coins"]["SOL"]["desired_delta_usd"] == D("-9")
    assert actual["coins"]["SOL"]["order_status"] == "VENUE_SKIP"
    assert actual["projected_weights"]["SOL"] == D("-0.0491")


def test_flat_target_closes_eligible_positions_even_with_residual_dust():
    actual = allocate({}, current_weights={"BTC": "-0.04", "SOL": "0.0009"}, max_gross_leverage=0)
    assert actual["target_weights"] == {"BTC": D(0), "SOL": D(0)}
    assert actual["coins"]["BTC"]["order_delta_usd"] == D(400)
    assert actual["coins"]["SOL"]["order_status"] == "VENUE_SKIP"
    assert actual["projected_weights"] == {"BTC": D(0), "SOL": D("0.0009")}
    assert actual["projected_within_caps"] is False


def test_optimum_and_tie_breaking_are_independent_of_universe_insertion_order():
    series = {coin: funding("0.001") for coin in ["SOL", "ADA", "BTC", "ETH"]}
    assert allocate(series, max_gross_leverage="0.07") == allocate(dict(reversed(list(series.items()))), max_gross_leverage="0.07")


@pytest.mark.parametrize("history", [
    [], funding(True), funding(0.01), funding("NaN"), funding("Inf"), funding("0.001", end=NOW+HOUR),
    funding("0.001", end=NOW-HOUR), funding("0.001", end=NOW-1),
    funding("0.001", "0.002")[::-1], [*funding("0"), *funding("0")],
    [*funding("0", end=NOW-2*HOUR), *funding("0")],
    [{"timestamp_ms": NOW, "funding_rate": "0", "available_ms": NOW+1}],
    [{"timestamp_ms": NOW, "funding_rate": "0", "available_ms": NOW-1}],
])
def test_carry_fails_closed_on_bad_settlement_history(history):
    with pytest.raises(ValueError):
        allocate({"BTC": history})


@pytest.mark.parametrize("kwargs", [
    {"ewma_alpha": "0"}, {"ewma_alpha": "1.1"}, {"execution_cost_bp": "-1"},
    {"turnover_drag_bp": False}, {"max_coin_weight": "-0.1"}, {"max_gross_leverage": "NaN"},
    {"max_net_dollar": "-0.01"}, {"max_net_alts": 0.25}, {"current_weights": {"BTC": True}},
])
def test_carry_rejects_invalid_settings(kwargs):
    with pytest.raises(ValueError):
        allocate({"BTC": funding("0")}, **kwargs)


@pytest.mark.parametrize("equity", [0, -1, "NaN", "Inf", True, 10000.0])
def test_carry_rejects_invalid_equity(equity):
    with pytest.raises(ValueError):
        engine.allocate_carry_tilt({"BTC": funding("0")}, now_ms=NOW, equity_usd=equity)


def test_calm_risk_bar_has_full_leverage():
    actual = throttle()
    assert actual["k_eff"] == D("1.00")
    assert actual["oi_to_depth"] == D(10)
    assert actual["funding_skew_zscore"] == 0


@pytest.mark.parametrize("deteriorating", ["oi", "skew", "daily", "peak"])
def test_cascade_throttle_decreases_monotonically(deteriorating):
    results = {
        "oi": lambda n: throttle(risk(ratio=str(10 + n * 10))),
        "skew": lambda n: throttle(risk(rate=D(n) / 10000)),
        "daily": lambda n: throttle(drawdown_pct=D(n) / 1000),
        "peak": lambda n: throttle(peak_drawdown_pct=D(n) / 1000),
    }
    multipliers = [results[deteriorating](n)["k_eff"] for n in (2, 3, 4)]
    assert D("0.25") <= multipliers[2] < multipliers[1] < multipliers[0] < D(1)


@pytest.mark.parametrize("overrides", [
    {"drawdown_pct": "0.027"}, {"drawdown_pct": "0.03"}, {"peak_drawdown_pct": "0.1"},
])
def test_cash_recommendation_at_conservative_daily_or_peak_stop(overrides):
    actual = throttle(**overrides)
    assert actual["k_eff"] == D("0.00")
    assert actual["hard_flat"] is True


def test_cascade_vol_floor_and_throttle_floor_remain_finite():
    bars = risk(ratio="1000000", rate="0.005")
    bars[0]["funding_rate"] = bars[1]["funding_rate"] = "0"
    actual = throttle(bars)
    assert actual["funding_skew_zscore"] > 0
    assert D("0.25") <= actual["k_eff"] < D("0.251")


@pytest.mark.parametrize("bad", [
    {"drawdown_pct": True}, {"drawdown_pct": "-0.01"}, {"drawdown_pct": "Inf"},
    {"peak_drawdown_pct": 0.1}, {"max_age_ms": 0},
])
def test_cascade_rejects_bad_risk_inputs(bad):
    with pytest.raises(ValueError):
        throttle(**bad)


@pytest.mark.parametrize("bars", [risk(end=NOW-60_001), risk(end=NOW+1), risk()[::-1], risk()[:2]])
def test_cascade_rejects_stale_future_unsorted_or_insufficient_bars(bars):
    with pytest.raises(ValueError):
        throttle(bars)


@pytest.mark.parametrize("field,bad", [
    ("book_depth_usd", 0), ("book_depth_usd", "-1"), ("open_interest_usd", True),
    ("open_interest_usd", "NaN"), ("funding_rate", 0.001), ("available_ms", NOW+1),
])
def test_cascade_rejects_invalid_latest_bar(field, bad):
    bars = risk()
    bars[-1][field] = bad
    with pytest.raises(ValueError):
        throttle(bars)


def test_proof_shuffles_only_future_payloads_and_keeps_time_order():
    rows = funding("0.0001", "0.0002", "0.0003", "0.0004")
    observations = []

    def signal(bars, t):
        observations.append(bars)
        decision = bars[t]["timestamp_ms"]
        return engine.allocate_carry_tilt({"BTC": bars[:t+1]}, equity_usd="10000", now_ms=decision)

    result = engine.prove_causal_prefix_invariance(rows, signal, t=1)
    assert result["passed"]
    assert result["prefix_sha256_before"] == result["prefix_sha256_after"] == result["prefix_sha256"]
    assert len(result["prefix_sha256"]) == 64
    shuffled = next(bars for bars in observations[1:] if len(bars) == len(rows))
    assert list(shuffled[:2]) == rows[:2]
    assert [bar["timestamp_ms"] for bar in shuffled] == [bar["timestamp_ms"] for bar in rows]
    assert shuffled[2]["funding_rate"] == rows[3]["funding_rate"]


@pytest.mark.parametrize("signal", [
    lambda bars, t: bars[-1]["funding_rate"],
    lambda bars, t: sum(D(bar["funding_rate"]) for bar in bars),
])
def test_proof_detects_order_sensitive_and_order_insensitive_lookahead(signal):
    rows = funding("0.0001", "0.0002", "0.0003")
    assert engine.prove_causal_prefix_invariance(rows, signal, t=0)["passed"] is False


def test_late_settlement_is_usable_only_after_its_recorded_arrival():
    bars = funding("0.001", "0.002")
    bars[-1]["available_ms"] = NOW + 200
    with pytest.raises(ValueError, match="not yet available"):
        allocate({"BTC": bars})
    actual = engine.allocate_carry_tilt({"BTC": bars}, now_ms=NOW + 200, equity_usd=10000)
    assert actual["coins"]["BTC"]["funding_ewma_hourly"] == D("0.00125")


def test_full_engine_is_invariant_to_shuffled_future_market_telemetry():
    bars = funding("0.001", "0.002", "-0.001", "0.005", "-0.005", "0.003")
    for i, bar in enumerate(bars, start=1):
        bar.update(open_interest_usd=200 * i, book_depth_usd=1000 - 10 * i)

    def replay(rows, t):
        now = rows[t]["timestamp_ms"]
        known = rows[:t + 1]
        return snapshot(
            now_ms=now, execution_orders=[execution(observed_ms=now)],
            risk_bars=known, funding_by_coin={"BTC": known},
        )

    for t in (2, 3, 4):
        proof = engine.prove_causal_prefix_invariance(bars, replay, t=t, seed=41)
        assert proof["passed"]
        assert proof["prefix_sha256_truncated"] == proof["prefix_sha256_before"]


@pytest.mark.parametrize("rows,t", [(funding("0", "1")[::-1], 0), (funding("0", "1"), True), (funding("0", "1"), 1)])
def test_prefix_proof_rejects_invalid_chronology_or_cut(rows, t):
    with pytest.raises(ValueError):
        engine.prove_causal_prefix_invariance(rows, lambda bars, t: 0, t=t)


def snapshot(**overrides):
    return engine.build_tuesday_alpha_snapshot(**{
        "now_ms": NOW, "execution_orders": [execution()], "risk_bars": risk(),
        "funding_by_coin": {"BTC": funding("0.001"), "ETH": funding("-0.001")},
        "equity_usd": "10000", "drawdown_pct": "0", **overrides,
    })


def test_snapshot_is_canonical_and_independent_of_ambient_decimal_context():
    actual = snapshot()
    with localcontext() as ctx:
        ctx.prec = 5
        assert actual == snapshot(equity_usd=D("10000.00"))
    assert actual["schema"] == "apex.tuesday_execution_alpha.v1"
    assert actual["PAPER_SHADOW_ONLY"] is True and actual["LIVE_ORDER_CAPABLE"] is False
    assert actual["EXECUTION_MODE"] == "PAPER_SHADOW_ONLY"
    assert actual["now_ms"] == NOW
    assert actual["carry"]["target_weights"] == {"BTC": "-0.05", "ETH": "0.05"}
    digest = actual.pop("snapshot_sha256")
    assert digest == hashlib.sha256(json.dumps(actual, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def test_snapshot_binds_execution_inputs_in_output_digest():
    assert snapshot()["snapshot_sha256"] != snapshot(execution_orders=[execution(realized_vol_bp="3")])["snapshot_sha256"]


def test_snapshot_scales_carry_gross_under_stress():
    actual = snapshot(risk_bars=risk(ratio="40"), carry_options={"max_gross_leverage": "0.1"})
    assert D(actual["carry"]["gross_leverage"]) < D("0.1")


def test_snapshot_hard_flat_suppresses_openings_and_preserves_ioc_reductions():
    actual = snapshot(drawdown_pct="0.027", execution_orders=[execution(), execution(urgency="REDUCE_ONLY")])
    assert actual["cascade"]["hard_flat"] is True
    assert actual["carry"]["target_weights"] == {"BTC": "0", "ETH": "0"}
    assert actual["execution"][0]["status"] == "RISK_HOLD"
    assert actual["execution"][0]["order_type"] is None
    assert actual["execution"][1]["order_type"] == "IOC_TAKER"


def test_snapshot_fails_closed_on_invalid_execution_even_at_hard_flat():
    with pytest.raises(ValueError):
        snapshot(drawdown_pct="0.027", execution_orders=[execution(observed_ms=NOW+1)])
