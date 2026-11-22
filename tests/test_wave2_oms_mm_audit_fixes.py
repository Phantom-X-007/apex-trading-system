"""Offline regressions for the Wave 2 CCXT OMS and Intafaced MM audit."""

from dataclasses import replace
from itertools import combinations
from types import SimpleNamespace

import pytest

from apex.desk import ccxt_universe as ccxt
from apex.desk import intafaced_mm_engine as mm
from apex.desk import venue_spine as spine


def adapter(tmp_path, exchange):
    return ccxt.UniversalCcxtAdapter(exchange, ccxt.UniversalSentJournal(tmp_path / "orders.jsonl"))


def test_timeout_empty_listing_keeps_opening_gate_closed(tmp_path, monkeypatch):
    exchange = ccxt.FakeCcxtExchange(has_overrides={"fetchOrder": False})
    venue = adapter(tmp_path, exchange)
    exchange.inject_timeout_after_accept()
    ok, status, _ = venue.submit_order("timeout", "BTC", "buy", 1, 60_000)
    assert not ok and status.startswith("submit_uncertain_")
    resting, = exchange.fetch_open_orders()

    with monkeypatch.context() as missing:
        missing.setattr(exchange, "fetch_open_orders", lambda symbol=None: [])
        outcome, = venue.reconcile_unknown()
        assert outcome.status == "unknown"
        pending, = venue.journal.pending_unknown()
        assert pending["symbol"] == resting["symbol"]
        assert not ccxt.evaluate_live_readiness(venue).checks["sent_journal_clean"]["ok"]
        restarted = adapter(tmp_path, exchange)
        assert restarted.submit_order("new", "ETH", "buy", 1, 4_000)[:2] == (
            False, "unknown_outcome_lookup_required"
        )
    outcome, = restarted.reconcile_unknown()
    assert outcome.status == "open"
    assert restarted.journal.pending_unknown() == []
    assert exchange.create_order_calls == 1


def test_timeout_keeps_reduce_only_exit_available(tmp_path):
    exchange = ccxt.FakeCcxtExchange(
        positions={"ETH": {"contracts": 1}},
        has_overrides={"fetchOrder": False},
    )
    venue = adapter(tmp_path, exchange)
    exchange.inject_timeout_before_accept()
    assert not venue.submit_order("timeout", "BTC", "buy", 1, 70_000)[0]
    assert venue.submit_order("reduce", "ETH", "sell", 1, 3_000, reduce_only=True)[:2] == (True, "filled")
    assert venue.journal.pending_unknown()
    assert exchange.fetch_positions() == []


def test_partial_trade_preserves_cumulative_fill_and_identity_after_restart(tmp_path, monkeypatch):
    exchange = ccxt.FakeCcxtExchange(has_overrides={
        "fetchOrder": False, "fetchOpenOrders": False, "fetchClosedOrders": False,
    })
    venue = adapter(tmp_path, exchange)
    exchange.set_market_depth("BTC", 0.01)
    exchange.inject_timeout_after_accept()
    venue.submit_order("partial", "BTC", "buy", 1, 70_000)
    trade, = exchange.fetch_my_trades()
    monkeypatch.setattr(exchange, "fetch_my_trades", lambda symbol=None: [trade] * 10)
    outcome, = venue.reconcile_unknown()
    assert outcome.status == "partially_filled_unknown"
    assert outcome.filled_qty == pytest.approx(0.1)

    restarted = adapter(tmp_path, exchange)
    pending, = restarted.journal.pending_unknown()
    assert pending["symbol"] == trade["symbol"]
    assert pending["venue_order_id"] == trade["order"]
    assert pending["filled_qty"] == pytest.approx(0.1)
    monkeypatch.setattr(exchange, "fetch_my_trades", lambda symbol=None: [])
    outcome, = restarted.reconcile_unknown()
    assert outcome.status == "partially_filled_unknown"
    assert outcome.filled_qty == pytest.approx(0.1)

    # Once a direct read confirms a terminal cancellation, clear uncertainty.
    exchange.cancel_order(trade["order"])
    exchange.has["fetchOrder"] = True
    restarted = adapter(tmp_path, exchange)
    outcome, = restarted.reconcile_unknown()
    assert outcome.status == "cancelled"
    assert outcome.filled_qty == pytest.approx(0.1)
    assert restarted.journal.pending_unknown() == []


def test_trade_pages_accumulate_distinct_fills_at_the_wire_quantity(tmp_path, monkeypatch):
    exchange = ccxt.FakeCcxtExchange(has_overrides={
        "fetchOrder": False, "fetchOpenOrders": False, "fetchClosedOrders": False,
    })
    venue = adapter(tmp_path, exchange)
    exchange.set_market_depth("BTC", 0.01)
    exchange.inject_timeout_after_accept()
    venue.submit_order("partial-pages", "BTC", "buy", 0.2009, 70_000)
    first, = exchange.fetch_my_trades()
    other = dict(first, id="next-fill", amount=0.1, price=first["price"] + 2)
    outcome, = venue.reconcile_unknown()
    assert outcome.status == "partially_filled_unknown"
    assert float(venue.journal.pending_unknown()[0]["sent_qty"]) == 0.2

    monkeypatch.setattr(exchange, "fetch_my_trades", lambda symbol=None: [other, other])
    restarted = adapter(tmp_path, exchange)
    outcome, = restarted.reconcile_unknown()
    assert outcome.status == "filled"
    assert outcome.filled_qty == pytest.approx(0.2)
    assert outcome.avg_px == pytest.approx(first["price"] + 1)
    assert restarted.journal.pending_unknown() == []


@pytest.mark.parametrize("venue_id_known", [False, True])
def test_native_order_not_found_requires_a_known_venue_order_id(tmp_path, monkeypatch, venue_id_known):
    class OrderNotFound(Exception):
        pass

    exchange = ccxt.FakeCcxtExchange()
    venue = adapter(tmp_path, exchange)
    symbol = venue.instrument("BTC").symbol
    cid = venue.client_id("known-id", "BTC")
    venue.journal.record_intent(venue.venue_name, cid, "BTC", "buy", 1, False, symbol=symbol)
    venue_order_id = "venue-id" if venue_id_known else None
    venue.journal.record_outcome(venue.venue_name, cid, "unknown", venue_order_id=venue_order_id)
    called = []

    def native_read(order_id, symbol, params):
        called.append((order_id, symbol, params))
        raise OrderNotFound(order_id)

    monkeypatch.setattr(exchange, "fetch_order", native_read)
    restarted = adapter(tmp_path, exchange)
    resolved, = restarted.reconcile_unknown()
    params = {} if venue_id_known else {"clientOrderId": cid}
    assert called == [(venue_order_id or cid, symbol, params)]
    assert resolved.status == ("not_found" if venue_id_known else "unknown")
    assert bool(restarted.journal.pending_unknown()) != venue_id_known


def test_flatten_ioc_verifies_residual_contracts_and_notional(tmp_path, monkeypatch):
    exchange = ccxt.FakeCcxtExchange(positions={"BTC": {"contracts": 1}})
    venue = adapter(tmp_path, exchange)
    exchange.set_market_depth("BTC", 0.01)
    original = exchange.create_order
    submitted = []

    def capture(symbol, order_type, side, qty, price, params):
        submitted.append(params)
        return original(symbol, order_type, side, qty, price, params)

    monkeypatch.setattr(exchange, "create_order", capture)
    report = venue.flatten("audit")
    assert submitted[0]["timeInForce"] == "IOC"
    assert submitted[0]["reduceOnly"] is True
    assert report["flattened"] is False
    residual, = report["remaining_positions"]
    assert residual["contracts"] == pytest.approx(0.9)
    assert residual["notional_usd"] == pytest.approx(58_500)
    assert report["open_order_count"] == 0
    exchange.set_market_depth("BTC", 2)
    assert venue.flatten("retry")["flattened"] is True


@pytest.mark.parametrize("capability", ["fetchPositions", "fetchOpenOrders"])
def test_flatten_requires_both_verification_reads(tmp_path, capability):
    venue = adapter(tmp_path, ccxt.FakeCcxtExchange(has_overrides={capability: False}))
    report = venue.flatten("audit")
    assert report["flattened"] is False
    assert report["errors"]


def test_flatten_requires_fresh_open_orders_to_be_empty(tmp_path, monkeypatch):
    exchange = ccxt.FakeCcxtExchange(positions={"BTC": {"contracts": 1}})
    venue = adapter(tmp_path, exchange)
    create = exchange.create_order

    def create_with_working_order(*args):
        result = create(*args)
        # Simulate a venue leaving a working order after the emergency close.
        exchange._orders.append(dict(result, id="working", status="open"))
        return result

    monkeypatch.setattr(exchange, "create_order", create_with_working_order)
    report = venue.flatten("audit")
    assert report["remaining_positions"] == []
    assert report["open_order_count"] == 1
    assert report["flattened"] is False


@pytest.mark.parametrize("side,touch,offset", [
    ("buy", "best_ask", -0.04),
    ("sell", "best_bid", 0.04),
])
def test_rounding_preserves_caller_price_bound(tmp_path, side, touch, offset):
    venue = adapter(tmp_path, ccxt.FakeCcxtExchange())
    bound = venue.fetch_l2_book("BTC")[touch] + offset
    ok, status, outcome = venue.submit_order("rounding", "BTC", side, 1, bound)
    assert ok and status == "open" and outcome.filled_qty == 0
    price = venue.open_orders()[0]["price"]
    assert price <= bound if side == "buy" else price >= bound


@pytest.mark.parametrize("omit_timestamp", [False, True])
def test_timestamp_missing_fails_clock_readiness(tmp_path, monkeypatch, omit_timestamp):
    exchange = ccxt.FakeCcxtExchange(api_key_permissions={"withdraw": False, "ip_restricted": True})
    original = exchange.fetch_l2_order_book

    def no_timestamp(*args, **kwargs):
        book = original(*args, **kwargs)
        if omit_timestamp:
            book.pop("timestamp")
        else:
            book["timestamp"] = None
        return book

    monkeypatch.setattr(exchange, "fetch_l2_order_book", no_timestamp)
    venue = adapter(tmp_path, exchange)
    book = venue.fetch_l2_book("BTC")
    assert book["exchange_ts_ms"] is None and book["event_ms"] is None
    assert book["recv_ms"] > 0
    assert book["exchange_clock_verified"] is False
    assert book["age_ms"] is None
    report = ccxt.evaluate_live_readiness(venue)
    assert not report.ready_for_live
    assert any("exchange_clock_unverified" in blocker for blocker in report.blockers)


def test_exposures_use_underlying_mark_and_keep_premium_out_of_spot_marks(tmp_path):
    option = "BTC/BTC:BTC-261225-70000-C"
    exchange = ccxt.FakeCcxtExchange("deribit", include_all_verticals=True, positions={
        option: {"contracts": 1, "markPrice": 2_000, "delta": 0.5},
    }, balances={"BTC": {"total": 1}, "USDC": {"total": 100}})
    exchange.set_mid_price("BTC", 60_000)
    exchange.set_mid_price(option, 2_000)
    venue = adapter(tmp_path, exchange)
    raw = venue.read_wallet_raw()
    assert raw["marks"]["BTC"] == 60_000
    report = ccxt.MultiVenueWalletAggregator().aggregate_wallets([venue])
    assert report["exposure_by_vertical_usd"]["option"]["net_usd"] == 30_000
    assert report["exposure_by_vertical_usd"]["spot"]["net_usd"] == 60_000
    assert report["total_net_exposure_usd"] == 90_000


def test_wallet_spot_is_in_every_consolidated_view_once():
    raw = {
        "venue": "coinbase",
        "health": spine.VenueHealth.UP,
        "balance": {"total": {"BTC": 1, "USDC": 500}},
        "marks": {"BTC": 60_000},
        "positions": [],
    }
    venue = SimpleNamespace(read_wallet_raw=lambda: raw)
    report = ccxt.MultiVenueWalletAggregator().aggregate_wallets([venue])
    assert report["total_equity_usd"] == 60_500
    assert report["exposure_by_vertical_usd"]["spot"] == {"net_usd": 60_000, "gross_usd": 60_000}
    assert report["total_net_exposure_usd"] == report["total_gross_exposure_usd"] == 60_000
    assert report["net_exposure_by_asset_usd"] == {"BTC": 60_000}
    assert report["risk_summary"]["total_gross_usd"] == 60_000
    assert report["risk_summary"]["net_by_asset_usd"] == {"BTC": 60_000}


def test_wallet_does_not_double_count_spot_rows_or_net_away_gross():
    raw = {
        "venue": "coinbase",
        "health": spine.VenueHealth.UP,
        "balance": {"total": {"BTC": 1}},
        "marks": {"BTC": 60_000},
        "positions": [
            {"symbol": "BTC/USD", "contracts": 1, "notional": 60_000, "vertical": "spot"},
            {"symbol": "BTC/USD:USD", "contracts": 1, "notional": -60_000, "side": "short"},
        ],
    }
    report = ccxt.MultiVenueWalletAggregator().aggregate_wallets([SimpleNamespace(read_wallet_raw=lambda: raw)])
    assert report["total_net_exposure_usd"] == 0
    assert report["total_gross_exposure_usd"] == 120_000
    assert report["risk_summary"]["total_gross_usd"] == 120_000
    assert report["risk_summary"]["per_venue"]["coinbase"]["gross_usd"] == 120_000


def test_hedge_sizes_beta_from_post_direct_inventory():
    config = mm.MarketMakerConfig(
        beta_matrix={"BTC": {"ETH": 1.0}, "ETH": {"BTC": 1.0}},
        portfolio_beta_hedge_band_usd=0,
    )
    signal = mm.MultiAssetQuoter(config).compute_beta_hedge_signal(
        {"BTC": 50_000, "ETH": 2_000}, {"BTC": 100, "ETH": 4}, {"ETH": 25},
    )
    assert signal.portfolio_beta_delta_usd == 50_000
    assert [(o.symbol, o.side, o.notional_usd) for o in signal.orders] == [
        ("ETH", "sell", 20_000), ("BTC", "sell", 30_000),
    ]


@pytest.mark.parametrize("eth_state", [
    None, {}, {"mid": 0}, {"mid": float("nan")}, {"mid": 2_000, "best_bid": 2_001, "best_ask": 2_000},
    {"mid": 2_000, "best_bid": "broken"},
])
def test_mm_flatten_emits_reduce_only_record_for_held_symbol_without_mark(eth_state):
    market = {"BTC": {"mid": 50_000}}
    if eth_state is not None:
        market["ETH"] = eth_state
    batch = mm.MultiAssetQuoter(mm.MarketMakerConfig()).quote_all(
        market, {"ETH": 2}, current_equity_usd=200_000, update_shield=False,
    )
    assert batch.kill_mode == mm.KillGateMode.FLATTEN
    close, = batch.hedge_signal.orders
    assert (close.symbol, close.side, close.qty) == ("ETH", "sell", 2)
    assert close.reduce_only and close.requires_manual_or_fallback_mark
    assert close.notional_usd is None


def test_mm_caps_reserve_each_side_of_the_full_ladder():
    batch = mm.MultiAssetQuoter(mm.MarketMakerConfig(
        max_portfolio_gross_usd=25_000, max_portfolio_net_delta_usd=25_000,
    )).quote_all({"BTC": {"mid": 50_000, "best_bid": 49_999, "best_ask": 50_001}}, {},
                 update_shield=False)
    for levels in (batch.ladders["BTC"].bids, batch.ladders["BTC"].asks):
        assert 1 < len(levels)
        assert sum(level.notional_usd for level in levels) <= 25_000
        assert sum(level.qty * 50_000 for level in levels) <= 25_000


def test_mm_caps_cover_mixed_side_fills_and_pending_hedges():
    defaults = mm.MarketMakerConfig().assets
    config = mm.MarketMakerConfig(
        assets=tuple(replace(asset, direct_hedge_band_usd=50_000) for asset in defaults[:2]),
        beta_matrix={"BTC": {"ETH": 1}, "ETH": {"BTC": 1}},
        portfolio_beta_hedge_band_usd=0, max_portfolio_gross_usd=60_000,
        max_portfolio_net_delta_usd=35_000, ladder_levels=2,
    )
    mids = {"BTC": 50_000, "ETH": 2_000}
    inventory = {"ETH": 10}
    batch = mm.MultiAssetQuoter(config).quote_all(
        {sym: {"mid": mid, "sigma": mid * 0.002} for sym, mid in mids.items()},
        inventory, update_shield=False,
    )
    assert batch.hedge_signal.orders
    assert any(ladder.bids or ladder.asks for ladder in batch.ladders.values())
    orders = [(order.symbol, order.side, order.qty) for order in batch.hedge_signal.orders]
    orders += [
        (ladder.symbol, level.side, level.qty)
        for ladder in batch.ladders.values() for level in ladder.bids + ladder.asks
    ]
    for count in range(len(orders) + 1):
        for fills in combinations(orders, count):
            exposure = {sym: inventory.get(sym, 0) * mid for sym, mid in mids.items()}
            for sym, side, qty in fills:
                exposure[sym] += qty * mids[sym] * (1 if side == "buy" else -1)
            assert sum(abs(value) for value in exposure.values()) <= 60_000 + 1e-8
            assert abs(sum(exposure.values())) <= 35_000 + 1e-8
