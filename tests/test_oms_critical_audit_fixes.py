"""Offline adversarial regressions for the pre-go-live OMS audit."""

from dataclasses import replace

import pytest

from apex.desk import cex_adapters as ca
from apex.desk import intafaced_adapter as ia
from apex.desk import venue_spine as vs


@pytest.fixture(params=["intafaced", "binance"])
def venue(request, tmp_path):
    if request.param == "intafaced":
        transport = ia.FakeIntafacedExchange()
        adapter = ia.IntafacedVenueAdapter(transport, ia.IntafacedSentJournal(tmp_path / "sent.jsonl"))
        return adapter, transport, "list_open_orders", "cancel_order", transport.get_positions, ia.RateLimitError("HTTP 429")
    transport = ca.FakeCexTransport("binance")
    adapter = ca.make_binance_adapter(vs.SentJournal(tmp_path / "sent.jsonl"), transport)
    return adapter, transport, "open_orders", "cancel", transport.positions, ca.RateLimitError("binance")


def test_flatten_cancel_rate_limit_leaves_resting_order_and_reports_error(venue, monkeypatch):
    adapter, transport, _, cancel_method, positions, error = venue
    assert adapter.submit_order("rest", "ETH", "buy", 1, 2_500, tif="GTC")[1] == "open"
    assert positions() == {}

    def fail_cancel(_):
        raise error

    monkeypatch.setattr(transport, cancel_method, fail_cancel)
    result = adapter.flatten("cancel drill")

    assert result["status"] == "flatten_incomplete"
    assert result["flattened"] is False
    assert result["open_order_count"] == len(adapter.open_orders()) == 1
    assert result["cancel_error_count"] == len(result["cancel_errors"]) == 1
    assert "429" in result["cancel_errors"][0]


@pytest.mark.parametrize("fail_on", [1, 2], ids=["enumeration", "verification"])
def test_flatten_open_order_read_429_still_closes_inventory(venue, monkeypatch, fail_on):
    adapter, transport, list_method, _, positions, error = venue
    assert adapter.submit_order("open", "ETH", "buy", 1, 4_000, tif="IOC")[0]
    read_orders = getattr(transport, list_method)
    calls = 0

    def fail_once():
        nonlocal calls
        calls += 1
        if calls == fail_on:
            raise error
        return read_orders()

    monkeypatch.setattr(transport, list_method, fail_once)
    result = adapter.flatten("enumeration drill")

    assert positions() == {}
    assert calls == 2
    assert result["status"] == "flatten_incomplete"
    assert result["open_order_count"] == (0 if fail_on == 1 else None)
    assert result["cancel_error_count"] == 1
    assert "429" in result["cancel_errors"][0]


def test_flatten_verifies_cancel_ack_against_exchange_open_orders(venue, monkeypatch):
    adapter, transport, _, cancel_method, _, _ = venue
    _, _, order = adapter.submit_order("rest", "ETH", "buy", 1, 2_500, tif="GTC")

    def ack_without_cancelling(client_id):
        if adapter.venue_name == "intafaced":
            return ia.CancelReceipt(client_id, True, "cancelled", 0, 0, transport.seq, transport.now_ms)
        return True

    monkeypatch.setattr(transport, cancel_method, ack_without_cancelling)
    result = adapter.flatten("stale cancel acknowledgement")

    assert result["status"] == "flatten_incomplete"
    assert result["cancel_error_count"] == 0
    assert result["open_order_count"] == 1
    assert adapter.open_orders()[0]["client_id"] == order.client_id


def test_flatten_waits_for_ambiguous_send_even_after_position_went_flat(venue, monkeypatch):
    adapter, transport, _, _, positions, error = venue
    assert adapter.submit_order("open", "ETH", "buy", 1, 4_000, tif="IOC")[0]
    if adapter.venue_name == "intafaced":
        transport.fault_timeout_after_execute_next = True
        lookup_method = "lookup_order"
    else:
        transport.inject_timeout_after_accept()
        lookup_method = "lookup"
    ok, status, _ = adapter.submit_order("ambiguous-close", "ETH", "sell", 1, 2_000, reduce_only=True, tif="IOC")
    assert not ok and status.startswith("submit_uncertain_") and positions() == {}

    def fail_lookup(_):
        raise error

    monkeypatch.setattr(transport, lookup_method, fail_lookup)
    result = adapter.flatten("ambiguous send drill")

    assert result["status"] == "flatten_incomplete"
    assert result["open_order_count"] == 0
    assert result["pending_intent_count"] == 1


@pytest.mark.parametrize(("tif", "price", "detail", "open_count"), [
    (None, 2_500, "ioc_no_liquidity", 0),
    ("IOC", 2_500, "ioc_no_liquidity", 0),
    ("ALO", 4_000, "alo_would_cross_touch", 0),
    ("GTC", 2_500, "accepted", 1),
])
def test_intafaced_routed_time_in_force(tmp_path, tif, price, detail, open_count):
    adapter = ia.IntafacedVenueAdapter(ia.FakeIntafacedExchange(), ia.IntafacedSentJournal(tmp_path / "sent.jsonl"))
    router = ca.MultiVenueDeskRouter([adapter])

    _, _, order = router.route_order("intafaced", "tif", "ETH", "buy", 1, price, tif=tif)

    assert order.detail == detail
    assert order.filled_qty == 0
    assert len(adapter.open_orders()) == open_count


def test_router_rejects_explicit_tif_for_legacy_submit_before_any_send(tmp_path):
    class LegacyAdapter(ia.IntafacedVenueAdapter):
        default_routed_tif = None

        def submit(self, client_id, coin, side, qty, limit_px, reduce_only):
            return super().submit(client_id, coin, side, qty, limit_px, reduce_only)

    exchange = ia.FakeIntafacedExchange()
    adapter = LegacyAdapter(exchange, ia.IntafacedSentJournal(tmp_path / "sent.jsonl"))
    router = ca.MultiVenueDeskRouter([adapter])
    result = router.route_order("intafaced", "explicit-ioc", "ETH", "buy", 1, 2_500, tif="IOC")

    assert result == (False, "venue_does_not_support_explicit_tif", None)
    assert exchange.place_order_calls == 0
    assert adapter.journal.latest_by_id() == {}
    assert router.route_order("intafaced", "default", "ETH", "buy", 1, 2_500)[1] == "open"


def test_cex_flatten_uses_new_close_id_after_restart(tmp_path):
    path = tmp_path / "sent.jsonl"
    transport = ca.FakeCexTransport("binance")
    for cycle in ("before-restart", "after-restart"):
        adapter = ca.make_binance_adapter(vs.SentJournal(path), transport)
        assert adapter.submit_order(cycle, "ETH", "buy", 1, 4_000)[0]
        assert adapter.flatten("restart drill")["flattened"] is True
        assert transport.positions() == {}

    closes = [fill for fill in transport.fills() if fill["reduce_only"]]
    assert len(closes) == len({fill["client_id"] for fill in closes}) == 2


@pytest.mark.parametrize(("name", "depth"), [
    ("binance", 1e-9),
    ("deribit", 1e-9),
    ("deribit", 1 / 3_500),
], ids=["linear-dust", "inverse-dust", "inverse-below-bid-lot"])
def test_cex_flatten_does_not_fill_below_executable_book_lot(tmp_path, name, depth):
    transport = ca.FakeCexTransport(name)
    adapter = ca.ProfiledCexAdapter(name, vs.SentJournal(tmp_path / "sent.jsonl"), transport)
    assert adapter.submit_order("open", "ETH", "buy", 1, 4_000)[0]
    transport.set_depth_qty("ETH", depth)

    result = adapter.flatten("thin depth drill")

    assert result["flattened"] is False
    assert result["closed_orders"][0]["filled_qty"] == 0
    assert transport.positions() == {"ETH": pytest.approx(1)}
    assert len(transport.fills()) == 1


def test_intafaced_book_rejects_future_skew_and_blocks_health_recovery(tmp_path, monkeypatch):
    exchange = ia.FakeIntafacedExchange()
    adapter = ia.IntafacedVenueAdapter(exchange, ia.IntafacedSentJournal(tmp_path / "sent.jsonl"), max_skew_ms=100)
    get_book = exchange.get_book
    offset = 100

    def skewed_book(symbol):
        return replace(get_book(symbol), event_ms=exchange.now_ms + offset)

    monkeypatch.setattr(exchange, "get_book", skewed_book)
    adapter.read_book_checked("BTC")
    assert adapter.health() == vs.VenueHealth.UP

    offset += 1
    adapter.read_book_checked("BTC")

    assert adapter.health() == vs.VenueHealth.DEGRADED
    assert adapter.resync_and_recover(["BTC"]) is False
    monkeypatch.setattr(exchange, "get_book", get_book)
    assert adapter.resync_and_recover(["BTC"]) is True


@pytest.mark.parametrize(("position", "maker", "taker"), [(1, "sell", "buy"), (-1, "buy", "sell")])
def test_intafaced_resting_reducers_share_live_position_capacity(tmp_path, position, maker, taker):
    exchange = ia.FakeIntafacedExchange()
    adapter = ia.IntafacedVenueAdapter(exchange, ia.IntafacedSentJournal(tmp_path / "sent.jsonl"))
    exchange.set_position("BTC", position)
    price = 101_000 if maker == "sell" else 99_000
    orders = [adapter.submit_order(cycle, "BTC", maker, 1, price, reduce_only=True, tif="ALO")[2]
              for cycle in ("first", "second")]
    assert all(order.status == "open" for order in orders)
    crossing_price = 99_000 if maker == "sell" else 101_000
    _, _, immediate = adapter.submit_order("ioc", "BTC", maker, 0.4, crossing_price, reduce_only=True, tif="IOC")
    assert immediate.filled_qty == pytest.approx(0.4)
    fills = exchange.apply_taker_flow("BTC", taker, 2)

    assert [fill["qty"] for fill in fills] == pytest.approx([0.6])
    assert exchange.get_positions() == {}
    assert adapter.open_orders() == []
    assert adapter.lookup(orders[1].client_id).status == "cancelled"


def test_intafaced_insurance_values_confirmed_residual_at_each_symbol_mark():
    mm = ia.IntafacedHouseMM(insurance_fund_usd=12_000)
    mm.external_hedge_plan({"BTC": 1, "ETH": -2}, 0, ["binance"], 0, mark_prices={"BTC": 100_000, "ETH": 3_000})
    mm.record_external_hedge("binance", "BTC", 0.2)

    guard = mm.desk_snapshot()["insurance_guardrail"]

    assert guard["stressed_loss_usd"] == pytest.approx(17_200)
    assert guard["status"] == "halt_openings"


@pytest.mark.parametrize("field", ["insurance_fund_usd", "net_exposure_usd", "hedge_gap_usd", "daily_drawdown_frac",
                                  "stress_shock_frac", "hard_exposure_cap_usd"])
@pytest.mark.parametrize("value", [float("nan"), float("inf")], ids=["nan", "infinity"])
def test_intafaced_insurance_rejects_nonfinite_fields(field, value):
    inputs = {"insurance_fund_usd": 1_000, "net_exposure_usd": 10, "hedge_gap_usd": 0}
    inputs[field] = value

    guard = ia.check_insurance_guardrail(**inputs)

    assert guard.status == "halt_openings"
    assert any(field in reason for reason in guard.reasons)


def test_intafaced_hedge_plan_requires_a_mark_to_emit_base_qty():
    mm = ia.IntafacedHouseMM()
    with pytest.raises(ValueError, match="mark.*BTC"):
        mm.external_hedge_plan({"BTC": 1}, 0, ["binance"], 100_000, mark_prices={})

    usd_plan = mm.external_hedge_plan(20_000, 0, ["binance"], 100_000)
    assert usd_plan.orders[0].notional_usd == 20_000
    assert usd_plan.orders[0].qty is None


def test_intafaced_hedge_plan_subtracts_confirmed_and_pending_qty():
    mm = ia.IntafacedHouseMM()
    args = (1, 0.2, ["binance"], 100_000)
    marks = {"BTC": 100_000}
    assert mm.external_hedge_plan(*args, mark_prices=marks).orders[0].qty == pytest.approx(0.8)
    mm.record_external_hedge("binance", "BTC", 0.3)
    assert mm.external_hedge_plan(*args, mark_prices=marks).orders[0].qty == pytest.approx(0.5)
    assert mm.external_hedge_plan(*args, mark_prices=marks, pending_external_hedges={"BTC": 0.5}).orders == ()
    assert mm.external_hedge_plan(*args, mark_prices=marks, pending_external_hedges={"BTC": 1}).orders == ()
    mm.record_external_hedge("binance", "BTC", 0.5)
    assert mm.external_hedge_plan(*args, mark_prices=marks).orders == ()


def test_okx_exact_contract_lots_survive_base_to_contract_conversion(tmp_path):
    adapter = ca.make_okx_adapter(vs.SentJournal(tmp_path / "sent.jsonl"))

    ok, _, order = adapter.submit_order("exact-lots", "BTC", "buy", 0.0003, 105_000)

    assert ok
    assert order.filled_qty == pytest.approx(0.0003)
    assert adapter.fills(0)[0]["contracts"] == pytest.approx(0.03)


def test_intafaced_flatten_reports_untradable_dust(tmp_path):
    exchange = ia.FakeIntafacedExchange()
    adapter = ia.IntafacedVenueAdapter(exchange, ia.IntafacedSentJournal(tmp_path / "sent.jsonl"))
    exchange.set_position("BTC", 0.0003)

    result = adapter.flatten("dust drill")

    assert result["status"] == "flatten_incomplete"
    assert result["flattened"] is False
    assert result["unclosed"] == {"BTC": 0.0003}
    assert result["dust_positions"] == {"BTC": 0.0003}
