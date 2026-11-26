from dataclasses import replace
from decimal import Decimal as D, localcontext
from itertools import permutations

import pytest

from apex.fund.portfolio_router import (
    LIVE_ORDER_CAPABLE,
    PAPER_SHADOW_ONLY,
    PlaneIsolationConfig,
    SleeveBudget,
    SleeveIntent,
    ThreePlaneIsolationError,
    VenueState,
    assert_three_plane_isolation,
    route_portfolio_cycle,
)


NOW = 1795700000000
ISOLATION = PlaneIsolationConfig("0x" + "ab" * 20, intafaced_builder_address="0x" + "cd" * 20)
SLEEVES = ("cross_venue_arb", "hedge_fund_core", "prop_mm")


def intent(intent_id, sleeve="prop_mm", side="buy", qty="1", **overrides):
    trade = SleeveIntent(intent_id, sleeve, "hl", "BTC", side, D(qty), D("100"), D("100"))
    return replace(trade, **overrides)


def route(intents, **overrides):
    inputs = {
        "isolation": ISOLATION,
        "now_ms": NOW,
        "budgets": {s: SleeveBudget(s, D("10000"), D("1000"), D("1000"), D("5"), {"hl"}) for s in SLEEVES},
        "venues": {"hl": VenueState("hl", D("1000"), D("200"))},
        "sleeve_positions_usd": {s: {} for s in SLEEVES},
        "sleeve_drawdowns_pct": {s: D("0") for s in SLEEVES},
        "fee_rates": {"hl": D("0.00045")},
    }
    return route_portfolio_cycle(intents, **(inputs | overrides))


@pytest.mark.parametrize("overrides", [
    {"intafaced_builder_address": " 0X" + "AB" * 20 + " "},
    {"apex_account_mode": "standard"},
    {"intafaced_builder_mode": "unified"},
    {"apex_trading_address": ""},
    {"apex_trading_address": "0x" + "zz" * 20},
    {"intafaced_builder_address": "unverified"},
])
def test_isolation_rejects_invalid_addresses_and_modes(overrides):
    with pytest.raises(ThreePlaneIsolationError):
        assert_three_plane_isolation(replace(ISOLATION, **overrides))


@pytest.mark.parametrize("key", [
    "customer_order_id", "customer_orders", "user_orders", "retail_flow",
    "client_funds", "customerFunds", "private-key", "privkey", "apiSecret",
    "seed_phrase", "mnemonic",
])
def test_nested_isolation_violation_reports_only_the_key_path(key):
    marker = "must-never-echo-this-value"
    trade = intent("i", reduce_only=True, metadata={"nested": [{"safe": {key: marker}}]})
    with pytest.raises(ThreePlaneIsolationError) as caught:
        route([trade])
    assert str(caught.value) == f"intents[0].metadata.nested[0].safe.{key}"
    assert marker not in str(caught.value)


def test_partial_and_full_cross_conserve_each_intent_and_signed_net():
    assert PAPER_SHADOW_ONLY and not LIVE_ORDER_CAPABLE
    legs = [
        intent("b", qty="0.123456789012345678901234567890123456", limit_px=D("110")),
        intent("s1", "cross_venue_arb", "sell", "0.025", limit_px=D("98")),
        intent("s2", "hedge_fund_core", "sell", "0.075", limit_px=D("99")),
    ]
    with localcontext(prec=5):
        plan = route(legs)
    assert plan.now_ms == NOW
    fills = plan.internal_fills
    assert [(f.buy_intent_id, f.sell_intent_id, f.qty) for f in fills] == [
        ("b", "s1", D("0.025")), ("b", "s2", D("0.075")),
    ]
    assert [f.exec_px for f in fills] == [D("100"), D("100")]
    assert [f.notional_usd for f in fills] == [D("2.5"), D("7.5")]
    assert [f.saved_fee_usd for f in fills] == [D("0.00225"), D("0.00675")]
    (order,) = plan.external_orders
    assert (order.qty, order.side, order.limit_px) == (
        D("0.023456789012345678901234567890123456"), "buy", D("110"),
    )
    assert order.source_intent_ids == ("b",)
    assert order.contributing_sleeves == ("prop_mm",)
    with localcontext(prec=80):
        for leg in legs:
            crossed = sum(f.qty for f in fills if leg.intent_id in (f.buy_intent_id, f.sell_intent_id))
            routed = order.qty if leg.intent_id in order.source_intent_ids else D("0")
            assert crossed + routed == leg.qty
        assert order.qty == legs[0].qty - legs[1].qty - legs[2].qty
    assert not route([replace(legs[0], qty=D("0.10")), *legs[1:]]).external_orders


def test_crossing_respects_limits_even_for_reductions_and_keeps_same_sleeve_external():
    legs = [
        intent("b", qty="3", limit_px=D("99"), reduce_only=True),
        intent("s", "hedge_fund_core", "sell", limit_px=D("101")),
        intent("same-b", qty="1"),
        intent("same-s", side="sell"),
    ]
    plan = route(legs)
    assert not plan.internal_fills
    assert sum(o.qty for o in plan.external_orders) == D("6")
    assert plan.external_orders[0].reduce_only


def test_different_mids_fail_closed_only_for_the_affected_market():
    plan = route([
        intent("first", reduce_only=True),
        intent("other", "hedge_fund_core", "sell", mid_px=D("101")),
        intent("unrelated", symbol="ETH"),
    ])
    assert {(r.intent_id, r.reason) for r in plan.rejections} == {
        ("first", "mid_mismatch"), ("other", "mid_mismatch"),
    }
    assert [o.symbol for o in plan.external_orders] == ["ETH"]


def test_an_over_budget_opening_cannot_block_a_reduction_with_a_different_mid():
    plan = route([
        intent("reduce", reduce_only=True),
        intent("open", "hedge_fund_core", "sell", qty="100", mid_px=D("101")),
    ])
    assert [o.source_intent_ids for o in plan.external_orders] == [("reduce",)]
    assert plan.rejections[0].reason == "gross_cap"


def test_openings_cannot_use_a_net_offset_from_a_rejected_market():
    budget = SleeveBudget("prop_mm", D("1000"), D("1000"), D("100"), D("5"), {"hl"})
    plan = route([
        intent("reduce", reduce_only=True, mid_px=D("101")),
        intent("a-offset", side="sell"),
        intent("b-open", symbol="ETH"),
    ], budgets={"prop_mm": budget}, sleeve_positions_usd={"prop_mm": {("hl", "SOL"): D("100")}})
    assert not plan.external_orders
    assert {(r.intent_id, r.reason) for r in plan.rejections} == {
        ("reduce", "mid_mismatch"), ("a-offset", "mid_mismatch"), ("b-open", "net_cap"),
    }


@pytest.mark.parametrize("mode", ["REDUCE_ONLY", "FLATTEN"])
def test_reductions_pass_closed_opening_gates(mode):
    plan = route(
        [intent("reduce", qty="2", reduce_only=True), intent("open")],
        venues={"hl": VenueState("hl", D("1000"), D("950"), "BLACK", "HALTED")},
        budgets={"prop_mm": SleeveBudget("prop_mm", D("0"), D("0"), D("0"), D("0"), set(), mode)},
        sleeve_drawdowns_pct={"prop_mm": D("95")},
    )
    assert [o.source_intent_ids for o in plan.external_orders] == [("reduce",)]
    assert [r.intent_id for r in plan.rejections] == ["open"]
    assert route([intent("reduce", reduce_only=True)], budgets={}, venues={}).external_orders


@pytest.mark.parametrize(("overrides", "reason"), [
    ({"health": "degraded"}, "venue_health"),
    ({"margin_tier": "RED"}, "margin_tier"),
    ({"margin_tier": "BLACK"}, "margin_tier"),
    ({"margin_used_usd": D("800.01")}, "venue_margin"),
    ({"equity_usd": D("0")}, "venue_telemetry"),
    ({"margin_used_usd": D("NaN")}, "venue_telemetry"),
    ({"max_margin_use": D("Infinity")}, "venue_telemetry"),
    ({"equity_usd": True}, "venue_telemetry"),
])
def test_openings_fail_closed_on_unavailable_or_blocked_venues(overrides, reason):
    state = replace(VenueState("hl", D("1000"), D("200")), **overrides)
    plan = route([intent("open")], venues={"hl": state})
    assert not plan.external_orders
    assert plan.rejections[0].reason == reason


@pytest.mark.parametrize(("field", "value"), [
    ("qty", D("NaN")), ("qty", D("Infinity")), ("qty", True), ("qty", D("0")),
    ("limit_px", D("-1")), ("mid_px", D("sNaN")), ("mid_px", 100.0),
    ("reduce_only", 1), ("side", "both"),
])
def test_structurally_invalid_intents_are_rejected_including_reductions(field, value):
    trade = replace(intent("invalid", reduce_only=True), **{field: value})
    plan = route([trade])
    assert not plan.external_orders
    assert plan.rejections[0].reason == "invalid_intent"


@pytest.mark.parametrize(("overrides", "positions", "drawdown", "reason"), [
    ({"allowed_venues": {"okx"}}, {}, D("0"), "venue_not_allowed"),
    ({"mode": "REDUCE_ONLY"}, {}, D("0"), "sleeve_mode"),
    ({}, {}, D("5.01"), "drawdown"),
    ({}, {}, D("NaN"), "sleeve_telemetry"),
    ({"max_gross_usd": D("150")}, {("okx", "BTC"): D("-100")}, D("0"), "gross_cap"),
    ({"max_net_usd": D("150")}, {("okx", "BTC"): D("100")}, D("0"), "net_cap"),
    ({"capital_usd": D("-1")}, {}, D("0"), "sleeve_budget"),
    ({"max_gross_usd": True}, {}, D("0"), "sleeve_budget"),
    ({"allowed_venues": "hl-spot"}, {}, D("0"), "sleeve_budget"),
    ({"allowed_venues": None}, {}, D("0"), "sleeve_budget"),
])
def test_openings_fail_closed_on_sleeve_limits(overrides, positions, drawdown, reason):
    budget = replace(SleeveBudget("prop_mm", D("500"), D("1000"), D("1000"), D("5"), {"hl"}), **overrides)
    plan = route(
        [intent("i")], budgets={"prop_mm": budget},
        sleeve_positions_usd={"prop_mm": positions}, sleeve_drawdowns_pct={"prop_mm": drawdown},
    )
    assert not plan.external_orders
    assert plan.rejections[0].reason == reason


def test_openings_reserve_sleeve_capacity_and_fail_closed_on_missing_snapshot():
    trades = [intent("z", qty="6"), intent("a", qty="6")]
    plan = route(trades)
    assert [o.source_intent_ids for o in plan.external_orders] == [("a",)]
    assert plan.rejections[0].reason == "gross_cap"
    assert route(trades, sleeve_positions_usd={}).rejections[0].reason == "sleeve_telemetry"


def test_venue_margin_is_independent_and_amber_uses_accepted_quantity():
    venues = {
        "hl": VenueState("hl", D("100"), D("81"), positions_usd={"BTC": D("-100")}),
        "okx": VenueState("okx", D("10000"), D("0"), "AMBER", positions_usd={"BTC": D("100")}),
    }
    budgets = {"prop_mm": SleeveBudget("prop_mm", D("100"), D("1000"), D("1000"), D("5"), set(venues))}
    legs = [intent("over-cap"), intent("amber", venue="okx", qty="1.23")]
    plan = route(legs, venues=venues, budgets=budgets)
    assert [(o.venue, o.qty) for o in plan.external_orders] == [("okx", D("0.615"))]
    assert [a.qty for a in plan.accepted_intents] == [D("0.615")]
    assert [r.reason for r in plan.rejections] == ["venue_margin"]
    plan = route(legs, venues=venues, budgets=budgets, amber_opening_scale=D("0"))
    assert not plan.external_orders
    assert {r.reason for r in plan.rejections} == {"venue_margin", "amber_no_openings"}


def test_plan_and_route_ids_are_deterministic_and_prioritize_reductions():
    legs = [
        intent("close", reduce_only=True, metadata={"strategy": "diagnostic"}),
        intent("open-a", "cross_venue_arb"),
        intent("open-b", "hedge_fund_core"),
        intent("offer", "hedge_fund_core", "sell", qty="2"),
    ]
    expected = route(legs)
    assert [f.buy_intent_id for f in expected.internal_fills] == ["close", "open-a"]
    assert all(a.metadata is None for a in expected.accepted_intents)
    assert all(route(order) == expected for order in permutations(legs))
    assert len(expected.plan_sha256) == 64
    assert route(legs, now_ms=NOW + 1).plan_sha256 != expected.plan_sha256
    assert route(legs, now_ms=NOW + 1).external_orders[0].route_id != expected.external_orders[0].route_id


def test_external_aggregation_preserves_limit_reduction_and_sleeve_attribution():
    plan = route([
        intent("a", "cross_venue_arb"), intent("b", "hedge_fund_core"),
        intent("tight", limit_px=D("90")), intent("close", reduce_only=True),
    ])
    assert [(o.source_intent_ids, o.qty, o.limit_px, o.reduce_only) for o in plan.external_orders] == [
        (("close",), D("1"), D("100"), True),
        (("a", "b"), D("2"), D("100"), False),
        (("tight",), D("1"), D("90"), False),
    ]
    assert plan.external_orders[1].contributing_sleeves == SLEEVES[:2]


def test_duplicate_ids_fail_closed():
    with pytest.raises(ValueError, match="duplicate intent"):
        route([intent("same"), intent("same", "hedge_fund_core")])


def test_isolation_applies_to_the_cycle_envelope_and_untyped_intents():
    with pytest.raises(ThreePlaneIsolationError, match=r"^payload\.context\.userOrders$"):
        route([], payload={"context": {"userOrders": []}})
    with pytest.raises(ThreePlaneIsolationError, match=r"^intents\[0\]\.metadata\.privateKey$"):
        route([{"metadata": {"privateKey": "fixture"}}])


def test_crossing_does_not_net_across_venues_or_symbols():
    plan = route([
        intent("buy", reduce_only=True),
        intent("other-venue", "hedge_fund_core", "sell", venue="okx", reduce_only=True),
        intent("other-symbol", "cross_venue_arb", "sell", symbol="ETH", reduce_only=True),
    ])
    assert not plan.internal_fills
    assert {(o.venue, o.symbol, o.side) for o in plan.external_orders} == {
        ("hl", "BTC", "buy"), ("okx", "BTC", "sell"), ("hl", "ETH", "sell"),
    }
