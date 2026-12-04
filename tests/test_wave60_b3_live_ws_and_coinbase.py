"""Wave 60 PR-B3: the mainnet WebSocket multiplexer (apex/live/live_ws_streams.py) and the Coinbase Advanced signed transport
(apex/live/cex_signed_transports.CoinbaseAdvSignedTransport).

Offline only: every frame is a literal, every HTTP answer comes from a fake callable, the runner talks to a fake socket, and an autouse
guard makes any real network connection fail the test. JWT signatures are verified with the public key through `cryptography`, and the
WebSocket auth HMACs are recomputed here, never read back from the module.
"""
from __future__ import annotations

import ast
import asyncio
import base64
import hashlib
import hmac
import json
import pickle
import socket
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlsplit

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

from apex.live import cex_signed_transports as C
from apex.live import live_ws_streams as W
from apex.live.cex_signed_transports import (BinanceSignedTransport, CexCredentials, CexInstrument, CexRoutingTransport,
                                             CoinbaseAdvCredentials, CoinbaseAdvSignedTransport)
from apex.live.hl_universal_transport import DisarmedHttpBlocked, MalformedVenueResponse, PreSendRefusal, VenueUnknownError

ROOT = Path(__file__).resolve().parents[1]
D = Decimal
NOW = 1_796_011_000_000
NOW_S = NOW // 1000


@pytest.fixture(autouse=True)
def _no_internet(monkeypatch):
    real_connect = socket.socket.connect

    def guarded(self, address, *a, **k):
        # asyncio's event loop wakes itself through a loopback socketpair (emulated with connect() on Windows): only that may pass
        host = address[0] if isinstance(address, tuple) else address
        if host in ("127.0.0.1", "::1"):
            return real_connect(self, address, *a, **k)
        raise AssertionError("a test tried to open a real network connection")

    def refuse(*a, **k):
        raise AssertionError("a test tried to open a real network connection")
    monkeypatch.setattr(socket.socket, "connect", guarded)
    monkeypatch.setattr(socket, "create_connection", refuse)


def cloid(n) -> str:
    return "ax" + hashlib.sha256(f"w60b3-{n}".encode()).hexdigest()[:30]


def j(obj) -> str:
    return json.dumps(obj)


# ================================================================================================ URL allowlist
@pytest.mark.parametrize("url,venue", [
    ("wss://api.hyperliquid.xyz/ws", "hyperliquid"),
    ("wss://fstream.binance.com/ws", "binance"),
    ("wss://fstream.binance.com/stream?streams=btcusdt@bookTicker/ethusdt@bookTicker", "binance"),
    ("wss://stream.binance.com:9443/ws", "binance"),
    ("wss://stream.bybit.com/v5/public/linear", "bybit"),
    ("wss://stream.bybit.com/v5/private", "bybit"),
    ("wss://ws.okx.com:8443/ws/v5/public", "okx"),
    ("wss://advanced-trade-ws.coinbase.com", "coinbase_adv"),
    ("wss://www.deribit.com/ws/api/v2", "deribit"),
    ("wss://ws-subscriptions-clob.polymarket.com/ws/market", "polymarket"),
])
def test_mainnet_wss_urls_are_accepted(url, venue):
    assert W.validate_mainnet_wss_url(url) == url
    assert W.validate_mainnet_wss_url(url, venue=venue) == url


@pytest.mark.parametrize("url", [
    "ws://api.hyperliquid.xyz/ws",                                  # plain text
    "https://api.hyperliquid.xyz/ws",
    "wss://api.hyperliquid-testnet.xyz/ws",                         # testnets and demos
    "wss://stream.binancefuture.com/ws",
    "wss://testnet.binance.vision/ws",
    "wss://stream-testnet.bybit.com/v5/public/linear",
    "wss://stream-demo.bybit.com/v5/private",
    "wss://wspap.okx.com:8443/ws/v5/public",
    "wss://ws.okx.com:8443/ws/v5/public?brokerId=9999&simulated=1",
    "wss://test.deribit.com/ws/api/v2",
    "wss://advanced-trade-ws.sandbox.coinbase.com",
    "wss://stream.bybit.com/v5/public/linear?env=testnet",
    "wss://127.0.0.1/ws",                                           # SSRF: private and literal addresses
    "wss://10.0.0.8:443/ws",
    "wss://[::1]/ws",
    "wss://169.254.169.254/latest/meta-data",
    "wss://localhost/ws",
    "wss://user:pw@api.hyperliquid.xyz/ws",                         # userinfo tricks and look-alikes
    "wss://api.hyperliquid.xyz@evil.example/ws",
    "wss://api.hyperliquid.xyz.evil.example/ws",
    "wss://evilapi.hyperliquid.xyz/ws",
    "wss://api.hyperliquid.xyz:1234/ws",                            # odd port
    "wss://api.hyperliquid.xyz/ws#frag",
    "wss://api.hyperliquid.xyz/ws\\..\\x",
    "wss://api.hyperliquid.xyz/ w s",
    "",
    None,
    123,
])
def test_testnet_private_and_lookalike_urls_are_refused(url):
    with pytest.raises(W.WsUrlRefused):
        W.validate_mainnet_wss_url(url)


def test_url_must_belong_to_the_named_venue():
    with pytest.raises(W.WsUrlRefused):
        W.validate_mainnet_wss_url("wss://ws.okx.com:8443/ws/v5/public", venue="bybit")
    assert W.url_host("wss://fstream.binance.com/ws/abcdefghijklmnop1234") == "fstream.binance.com"


# ================================================================================================ cache: freshness, clock, crossed
def quote(venue="binance", symbol="BTCUSDT", bid="97000", ask="97000.1", ts=NOW, market="perp", **kw):
    return W.LiveQuoteSnapshot(venue, symbol, D(bid), D(ask), D("1.5"), D("2"), ts, market=market, **kw)


def test_quote_validation_rejects_nan_inf_nonpositive_crossed_and_floats():
    for bad in ({"bid": "NaN"}, {"ask": "Infinity"}, {"bid": "0"}, {"bid": "-1"}, {"bid": "97000.1"}, {"bid": "97001"}):
        with pytest.raises(W.MalformedFrame):
            kw = {"bid": "97000", "ask": "97000.1", **bad}
            W.LiveQuoteSnapshot("binance", "BTCUSDT", D(kw["bid"]), D(kw["ask"]), D("1"), D("1"), NOW)
    with pytest.raises(W.MalformedFrame):
        W.LiveQuoteSnapshot("binance", "BTCUSDT", 97000.0, D("97001"), D("1"), D("1"), NOW)        # a float is never money
    with pytest.raises(W.MalformedFrame):
        W.LiveQuoteSnapshot("binance", "BTCUSDT", D("1"), D("2"), D("0"), D("1"), NOW)            # an empty level is not a quote
    with pytest.raises(W.MalformedFrame):
        W.LiveQuoteSnapshot("kraken", "BTCUSDT", D("1"), D("2"), D("1"), D("1"), NOW)
    q = quote()
    assert q.mid == D("97000.05") and q.as_dispatcher_quote() == {"bid": "97000", "ask": "97000.1", "recv_ms": NOW,
                                                                  "network": "MAINNET", "venue": "binance", "market": "perp"}


def test_get_fresh_quote_fails_closed_on_missing_stale_future_and_ambiguous():
    c = W.LiveVenueStateCache()
    assert c.get_fresh_quote("binance", "BTCUSDT", NOW) is None                                   # missing
    c.apply_quote(quote())
    assert c.get_fresh_quote("binance", "BTCUSDT", NOW + 3_000).bid == D("97000")                 # 3000 ms old: still fresh
    assert c.get_fresh_quote("binance", "BTCUSDT", NOW + 3_001) is None                           # stale
    assert c.get_fresh_quote("binance", "BTCUSDT", NOW + 9_000, max_age_ms=10_000) is not None
    assert c.get_fresh_quote("binance", "BTCUSDT", NOW - 250) is not None                         # within the same-clock skew
    assert c.get_fresh_quote("binance", "BTCUSDT", NOW - 251) is None                             # stamped in the future
    assert c.get_fresh_quote("binance", "BTCUSDT", 1.5e12) is None                                # a float clock is refused
    c.apply_quote(quote(market="spot", bid="96990", ask="97010"))
    assert c.get_fresh_quote("binance", "BTCUSDT", NOW) is None                                   # perp and spot: name the market
    assert c.get_fresh_quote("binance", "BTCUSDT", NOW, market="spot").ask == D("97010")
    keys = {"BTC-PERP@binance": ("binance", "BTCUSDT", "perp"), "missing": ("okx", "BTC-USDT-SWAP", None)}
    assert c.dispatcher_quotes(NOW, keys) == {"BTC-PERP@binance": quote().as_dispatcher_quote()}


def test_a_crossed_venue_quote_removes_the_last_good_one():
    c = W.LiveVenueStateCache()
    p = W.make_parser("binance")
    c.apply_frame("binance", p.parse(j({"e": "bookTicker", "u": 10, "s": "BTCUSDT", "b": "97000", "B": "1", "a": "97001", "A": "2",
                                        "T": NOW - 5}), NOW))
    assert c.get_fresh_quote("binance", "BTCUSDT", NOW) is not None
    f = p.parse(j({"e": "bookTicker", "u": 11, "s": "BTCUSDT", "b": "97002", "B": "1", "a": "97001", "A": "2", "T": NOW - 4}), NOW + 1)
    assert f.quotes == () and f.invalid_quotes[0][:2] == ("perp", "BTCUSDT") and "crossed" in f.invalid_quotes[0][2]
    c.apply_frame("binance", f)
    assert c.get_fresh_quote("binance", "BTCUSDT", NOW + 1) is None                               # fail closed, not the old price
    assert c.health_snapshot(NOW + 1)["venues"]["binance"]["invalid_quotes"] == 1
    with pytest.raises(MalformedVenueResponse):                                                   # JSON NaN constant: whole frame
        p.parse('{"e":"bookTicker","u":12,"s":"BTCUSDT","b":NaN,"B":"1","a":"1","A":"1"}', NOW)


# ================================================================================================ sequences
def test_detect_sequence_gap_contiguous_monotonic_and_prev():
    c = W.LiveVenueStateCache()
    assert c.detect_sequence_gap("bybit", "s", 100) is False                                      # first: baseline
    assert c.detect_sequence_gap("bybit", "s", 101) is False
    assert c.detect_sequence_gap("bybit", "s", 101) is False                                      # duplicate: stale, not a gap
    assert c.detect_sequence_gap("bybit", "s", 104) is True                                       # 102, 103 missed
    assert c.gapped_streams("bybit") == ("s",)
    assert c.detect_sequence_gap("bybit", "s", 105) is False
    assert c.detect_sequence_gap("binance", "m", 5, contiguous=False) is False
    assert c.detect_sequence_gap("binance", "m", 50, contiguous=False) is False                   # monotonic: jumps are fine
    assert c.detect_sequence_gap("okx", "p", 7) is False
    assert c.detect_sequence_gap("okx", "p", 9, prev_seq=7) is False                              # the venue's own prev matches
    assert c.detect_sequence_gap("okx", "p", 12, prev_seq=10) is True
    c.reset_sequences("bybit")
    assert c.detect_sequence_gap("bybit", "s", 1) is False                                        # a new connection: new baseline
    assert c.health_snapshot(NOW)["venues"]["bybit"]["gaps"] == 1
    with pytest.raises(ValueError):
        c.detect_sequence_gap("bybit", "s", D("3"))


def test_out_of_order_frames_are_dropped():
    c = W.LiveVenueStateCache()
    p = W.make_parser("binance", market="spot")
    c.apply_frame("binance", p.parse(j({"u": 20, "s": "ETHUSDT", "b": "3000", "B": "1", "a": "3000.5", "A": "1"}), NOW))
    c.apply_frame("binance", p.parse(j({"u": 19, "s": "ETHUSDT", "b": "2990", "B": "1", "a": "2990.5", "A": "1"}), NOW + 1))
    assert c.get_fresh_quote("binance", "ETHUSDT", NOW + 1).bid == D("3000")
    assert c.health_snapshot(NOW + 1)["venues"]["binance"]["out_of_order"] == 1
    c.apply_quote(quote(symbol="SOLUSDT", ts=NOW, exch_ts_ms=NOW - 10))
    assert c.apply_quote(quote(symbol="SOLUSDT", bid="1", ask="2", ts=NOW + 5, exch_ts_ms=NOW - 20)) is False   # older venue stamp


# ================================================================================================ Hyperliquid
def test_hyperliquid_book_mids_orders_fills_and_margin():
    c, p = W.LiveVenueStateCache(), W.make_parser("hyperliquid")
    book = {"channel": "l2Book", "data": {"coin": "BTC", "time": NOW - 3, "levels": [
        [{"px": "96999", "sz": "1.2", "n": 3}, {"px": "96998", "sz": "4", "n": 1}],
        [{"px": "97001", "sz": "0.5", "n": 2}, {"px": "97002", "sz": "9", "n": 1}]]}}
    c.apply_frame("hyperliquid", p.parse(j(book), NOW))
    q = c.get_fresh_quote("hyperliquid", "BTC", NOW)
    assert (q.bid, q.ask, q.bid_sz, q.ask_sz, q.market, q.exch_ts_ms) == (D("96999"), D("97001"), D("1.2"), D("0.5"), "perp", NOW - 3)
    c.apply_frame("hyperliquid", p.parse(j({"channel": "l2Book", "data": {"coin": "@107", "time": NOW, "levels": [
        [{"px": "21.5", "sz": "3", "n": 1}], [{"px": "21.6", "sz": "1", "n": 1}]]}}), NOW))
    assert c.get_fresh_quote("hyperliquid", "@107", NOW).market == "spot"
    empty = p.parse(j({"channel": "l2Book", "data": {"coin": "BTC", "time": NOW, "levels": [[], [{"px": "1", "sz": "1", "n": 1}]]}}), NOW)
    assert empty.invalid_quotes and not empty.quotes
    mids = p.parse('{"channel":"allMids","data":{"mids":{"BTC":"97000.5","ETH":"3000","BAD":"NaN"}}}', NOW)
    c.apply_frame("hyperliquid", mids)
    assert c.get_fresh_mid("hyperliquid", "BTC", NOW + 100) == D("97000.5") and c.get_fresh_mid("hyperliquid", "BAD", NOW) is None
    assert c.get_fresh_mid("hyperliquid", "BTC", NOW + 3_001) is None
    hl_cloid = "0x" + "ab" * 16
    upd = {"channel": "orderUpdates", "data": [{"order": {"coin": "BTC", "side": "B", "limitPx": "97000", "sz": "0.4", "oid": 77,
                                                          "timestamp": NOW, "origSz": "1", "cloid": hl_cloid},
                                                "status": "open", "statusTimestamp": NOW}]}
    c.apply_frame("hyperliquid", p.parse(j(upd), NOW))
    assert c.get_order_status("hyperliquid", hl_cloid) | {"ts_ms": 0} == {
        "status": "partially_filled", "filled_qty": "0.6", "avg_fill_price": None, "venue_order_id": "77", "ts_ms": 0, "source": "ws",
        "qty_unit": "base", "venue_filled_qty": "0.6"}
    fill = {"channel": "userEvents", "data": {"fills": [{"coin": "BTC", "px": "97000", "sz": "0.4", "side": "B", "time": NOW + 1,
                                                         "oid": 77, "tid": 9001, "hash": "0x00", "cloid": hl_cloid}]}}
    c.apply_frame("hyperliquid", p.parse(j(fill), NOW + 1))
    c.apply_frame("hyperliquid", p.parse(j(fill), NOW + 2))                                       # the same fill twice: once
    upd["data"][0]["status"], upd["data"][0]["order"]["sz"] = "filled", "0"
    c.apply_frame("hyperliquid", p.parse(j(upd), NOW + 3))
    st = c.get_order_status("hyperliquid", hl_cloid)
    assert (st["status"], st["filled_qty"], st["avg_fill_price"]) == ("filled", "1", "97000")
    upd["data"][0]["status"] = "open"
    c.apply_frame("hyperliquid", p.parse(j(upd), NOW + 4))
    assert c.get_order_status("hyperliquid", hl_cloid)["status"] == "filled"                      # a final state is sticky
    assert c.get_order_status("hyperliquid", "77")["status"] == "filled"                          # by venue order id too
    ws = {"channel": "webData2", "data": {"clearinghouseState": {"marginSummary": {"accountValue": "1000.5", "totalMarginUsed": "200"},
                                                                 "time": NOW}}}
    c.apply_frame("hyperliquid", p.parse(j(ws), NOW))
    m = c.get_fresh_margin("hyperliquid", NOW + 10_000)
    assert (m.venue, m.equity_usd, m.used_margin_usd, m.recv_ms) == ("hyperliquid", D("1000.5"), D("200"), NOW)
    assert dict(m.detail)["available_margin"] == "800.5"
    assert c.get_fresh_margin("hyperliquid", NOW + 10_001) is None                                # stale margin: fail closed
    assert c.get_fresh_margin("hyperliquid", NOW - 251) is None
    assert p.parse('{"channel":"pong"}', NOW).control == "pong"


# ================================================================================================ Binance
def test_binance_book_ticker_order_trade_update_and_account_update():
    c, p = W.LiveVenueStateCache(), W.make_parser("binance")
    env = {"stream": "btcusdt@bookTicker", "data": {"e": "bookTicker", "u": 400900217, "E": NOW, "T": NOW - 2, "s": "BTCUSDT",
                                                    "b": "97000.10", "B": "31.21", "a": "97000.20", "A": "40.66"}}
    c.apply_frame("binance", p.parse(j(env), NOW))
    q = c.get_fresh_quote("binance", "BTCUSDT", NOW)
    assert (q.bid, q.ask, q.bid_sz, q.seq) == (D("97000.10"), D("97000.20"), D("31.21"), 400900217)
    otu = {"e": "ORDER_TRADE_UPDATE", "E": NOW, "T": NOW, "o": {"s": "BTCUSDT", "c": cloid(1), "S": "BUY", "o": "LIMIT", "X": "PARTIALLY_FILLED",
                                                                 "i": 8886774, "l": "0.004", "z": "0.004", "L": "97000.1", "t": 555, "x": "TRADE",
                                                                 "T": NOW}}
    f = p.parse(j(otu), NOW)
    assert [e.event for e in f.orders] == ["order", "fill"] and f.orders[1].fill_qty == D("0.004")
    c.apply_frame("binance", f)
    c.apply_frame("binance", f)                                                                   # replayed: fill 555 counted once
    st = c.get_order_status("binance", cloid(1))
    assert (st["status"], st["filled_qty"], st["venue_order_id"]) == ("partially_filled", "0.004", "8886774")
    otu["o"].update({"X": "CANCELED", "x": "CANCELED", "l": "0"})
    c.apply_frame("binance", p.parse(j(otu), NOW + 1))
    assert c.get_order_status("binance", cloid(1))["status"] == "canceled"
    acct = {"e": "ACCOUNT_UPDATE", "E": NOW, "T": NOW, "a": {"m": "ORDER", "B": [{"a": "USDT", "wb": "1200.5", "cw": "1100"},
                                                                                  {"a": "BNB", "wb": "3", "cw": "3"}], "P": []}}
    c.apply_frame("binance", p.parse(j(acct), NOW))
    assert c.get_fresh_margin("binance", NOW) is None                  # balances only: never served as a margin snapshot
    assert p.parse(j({"result": None, "id": 1}), NOW).control == "subscribed"
    assert p.parse(j({"error": {"code": 2, "msg": "Invalid request"}, "id": 1}), NOW).control == "error:2"


# ================================================================================================ Bybit
def bybit_book(kind, u, b, a, sym="BTCUSDT"):
    return j({"topic": f"orderbook.1.{sym}", "type": kind, "ts": NOW, "cts": NOW - 1, "data": {"s": sym, "b": b, "a": a, "u": u, "seq": 7}})


def test_bybit_snapshot_delta_gap_and_snapshot_repair():
    c, p = W.LiveVenueStateCache(), W.make_parser("bybit")
    assert p.parse(bybit_book("delta", 5, [["1", "1"]], []), NOW).quotes == ()                    # a delta before any snapshot
    c.apply_frame("bybit", p.parse(bybit_book("snapshot", 10, [["97000", "1.5"]], [["97000.1", "2"]]), NOW))
    assert c.get_fresh_quote("bybit", "BTCUSDT", NOW).bid == D("97000")
    c.apply_frame("bybit", p.parse(bybit_book("delta", 11, [["97000", "0"], ["96999.9", "3"]], []), NOW + 1))
    q = c.get_fresh_quote("bybit", "BTCUSDT", NOW + 1)
    assert (q.bid, q.bid_sz, q.ask, q.snapshot) == (D("96999.9"), D("3"), D("97000.1"), False)    # merged: ask kept
    gaps = c.apply_frame("bybit", p.parse(bybit_book("delta", 14, [], [["97000.2", "1"]]), NOW + 2))
    assert gaps == ("orderbook.1.BTCUSDT:perp",)
    assert c.get_fresh_quote("bybit", "BTCUSDT", NOW + 2) is None                                 # gapped: refused
    c.apply_frame("bybit", p.parse(bybit_book("delta", 15, [["96999", "1"]], []), NOW + 3))
    assert c.get_fresh_quote("bybit", "BTCUSDT", NOW + 3) is None                                 # a delta never repairs
    c.apply_frame("bybit", p.parse(bybit_book("snapshot", 1, [["96990", "1"]], [["96991", "1"]]), NOW + 4))
    assert c.get_fresh_quote("bybit", "BTCUSDT", NOW + 4).ask == D("96991")                       # snapshot repairs it
    h = c.health_snapshot(NOW + 4)["venues"]["bybit"]
    assert h["gaps"] == 1 and h["gapped_streams"] == 0
    sp = W.make_parser("bybit", market="spot")
    assert sp.parse(bybit_book("snapshot", 3, [["97000", "1"]], [["97001", "1"]]), NOW).quotes[0].market == "spot"


def test_bybit_private_order_execution_wallet_and_controls():
    c, p = W.LiveVenueStateCache(), W.make_parser("bybit")
    order = {"topic": "order", "creationTime": NOW, "data": [{"symbol": "BTCUSDT", "orderId": "f1", "orderLinkId": cloid(2), "side": "Sell",
                                                              "orderStatus": "PartiallyFilled", "cumExecQty": "0.01", "updatedTime": str(NOW)}]}
    execution = {"topic": "execution", "data": [{"symbol": "BTCUSDT", "orderId": "f1", "orderLinkId": cloid(2), "execId": "e-1",
                                                 "execPrice": "97000", "execQty": "0.01", "execTime": str(NOW), "side": "Sell"},
                                                {"symbol": "BTCUSDT", "orderId": "f1", "orderLinkId": cloid(2), "execId": "e-2",
                                                 "execPrice": "96990", "execQty": "0.01", "execTime": str(NOW + 1), "side": "Sell"}]}
    c.apply_frame("bybit", p.parse(j(order), NOW))
    c.apply_frame("bybit", p.parse(j(execution), NOW + 1))
    st = c.get_order_status("bybit", cloid(2))
    assert (st["status"], st["filled_qty"], st["avg_fill_price"]) == ("partially_filled", "0.02", "96995")
    wallet = {"topic": "wallet", "creationTime": NOW, "data": [{"accountType": "UNIFIED", "totalEquity": "5000", "totalMarginBalance": "4900.5",
                                                                "totalInitialMargin": "1000", "totalAvailableBalance": "3900.5"}]}
    c.apply_frame("bybit", p.parse(j(wallet), NOW))
    m = c.get_fresh_margin("bybit", NOW)
    assert (m.equity_usd, m.used_margin_usd) == (D("4900.5"), D("1000"))
    assert p.parse(j({"op": "auth", "success": True, "ret_msg": ""}), NOW).control == "auth_ok"
    assert p.parse(j({"success": True, "ret_msg": "pong", "op": "ping"}), NOW).control == "pong"
    assert p.parse(j({"op": "subscribe", "success": False, "ret_msg": "bad topic"}), NOW).control == "error:subscribe"


# ================================================================================================ OKX
def test_okx_bbo_orders_account_and_text_pong():
    c, p = W.LiveVenueStateCache(), W.make_parser("okx", ct_val={"BTC-USDT-SWAP": D("0.01")})
    bbo = {"arg": {"channel": "bbo-tbt", "instId": "BTC-USDT-SWAP"},
           "data": [{"asks": [["97001.1", "12", "0", "3"]], "bids": [["97001", "40", "0", "5"]], "ts": str(NOW - 1), "seqId": 123456}]}
    c.apply_frame("okx", p.parse(j(bbo), NOW))
    q = c.get_fresh_quote("okx", "BTC-USDT-SWAP", NOW)
    assert (q.bid, q.ask, q.ask_sz, q.market, q.seq) == (D("97001"), D("97001.1"), D("12"), "perp", 123456)
    bbo["data"][0]["seqId"] = 123400                                                              # older: dropped
    bbo["data"][0]["bids"] = [["90000", "1", "0", "1"]]
    c.apply_frame("okx", p.parse(j(bbo), NOW + 1))
    assert c.get_fresh_quote("okx", "BTC-USDT-SWAP", NOW + 1).bid == D("97001")
    assert W.okx_market("BTC-USDT") == "spot" and W.okx_market("BTC-USD-261225") == "future"
    assert W.okx_market("BTC-USD-261225-100000-C") == "option"
    orders = {"arg": {"channel": "orders", "instType": "ANY"}, "data": [
        {"instId": "BTC-USDT-SWAP", "ordId": "312269865356374016", "clOrdId": cloid(3), "side": "buy", "state": "partially_filled",
         "accFillSz": "2", "fillSz": "2", "fillPx": "97001.1", "tradeId": "242589207", "uTime": str(NOW), "fillTime": str(NOW)}]}
    c.apply_frame("okx", p.parse(j(orders), NOW))
    orders["data"][0].update({"state": "filled", "accFillSz": "5", "fillSz": "3", "fillPx": "97001.2", "tradeId": "242589208"})
    c.apply_frame("okx", p.parse(j(orders), NOW + 1))
    st = c.get_order_status("okx", cloid(3))
    assert (st["status"], st["filled_qty"], st["qty_unit"]) == ("filled", "0.05", "base")                     # 5 contracts x 0.01
    acct = {"arg": {"channel": "account"}, "data": [{"totalEq": "10000", "adjEq": "9800", "imr": "1200", "uTime": str(NOW)}]}
    c.apply_frame("okx", p.parse(j(acct), NOW))
    m = c.get_fresh_margin("okx", NOW)
    assert (m.equity_usd, m.used_margin_usd, dict(m.detail)["available_margin"]) == (D("9800"), D("1200"), "8600")
    single = {"arg": {"channel": "account"}, "data": [{"totalEq": "10000", "adjEq": "", "imr": "", "uTime": str(NOW + 1)}]}
    assert p.parse(j(single), NOW).margins[0].complete is False
    assert p.parse("pong", NOW).control == "pong"
    assert p.parse(j({"event": "error", "code": "60012", "msg": "Invalid request"}), NOW).control == "error:60012"
    assert p.parse(j({"event": "login", "code": "0", "msg": ""}), NOW).control == "auth_ok"


# ================================================================================================ Deribit
def test_deribit_ticker_orders_trades_portfolio_and_heartbeat():
    c, p = W.LiveVenueStateCache(), W.make_parser("deribit")
    tick = {"jsonrpc": "2.0", "method": "subscription", "params": {"channel": "ticker.BTC-PERPETUAL.100ms", "data": {
        "instrument_name": "BTC-PERPETUAL", "best_bid_price": 97000.5, "best_bid_amount": 12340, "best_ask_price": 97001.0,
        "best_ask_amount": 5000, "timestamp": NOW - 4, "mark_price": 97000.7}}}
    c.apply_frame("deribit", p.parse(j(tick), NOW))
    q = c.get_fresh_quote("deribit", "BTC-PERPETUAL", NOW)
    assert (q.bid, q.ask, q.bid_sz, q.market) == (D("97000.5"), D("97001.0"), D("12340"), "perp")      # JSON floats parsed as Decimal
    assert W.deribit_market("BTC-27DEC26-100000-C") == "option" and W.deribit_market("BTC-27DEC26") == "future"
    assert W.deribit_market("BTC_USDC") == "spot"
    orders = {"jsonrpc": "2.0", "method": "subscription", "params": {"channel": "user.orders.any.btc.raw", "data": {
        "order_id": "ETH-584849853", "label": cloid(4), "order_state": "open", "filled_amount": 0, "direction": "buy",
        "instrument_name": "BTC-PERPETUAL", "last_update_timestamp": NOW}}}
    c.apply_frame("deribit", p.parse(j(orders), NOW))
    trades = {"jsonrpc": "2.0", "method": "subscription", "params": {"channel": "user.trades.any.btc.raw", "data": [
        {"trade_id": "BTC-1", "order_id": "ETH-584849853", "label": cloid(4), "instrument_name": "BTC-PERPETUAL", "direction": "buy",
         "amount": 10, "price": 97000.5, "timestamp": NOW}]}}
    c.apply_frame("deribit", p.parse(j(trades), NOW + 1))
    st = c.get_order_status("deribit", cloid(4))
    assert (st["status"], st["filled_qty"], st["avg_fill_price"]) == ("partially_filled", None, "97000.5")     # inverse: USD
    assert (st["venue_filled_qty"], st["qty_unit"]) == ("10", "usd")
    orders["params"]["data"].update({"order_state": "cancelled", "filled_amount": 10})
    c.apply_frame("deribit", p.parse(j(orders), NOW + 2))
    assert c.get_order_status("deribit", cloid(4))["status"] == "canceled"
    usdc = {"jsonrpc": "2.0", "method": "subscription", "params": {"channel": "user.portfolio.usdc", "data": {
        "currency": "USDC", "equity": 25000.25, "initial_margin": 5000, "available_funds": 20000.25}}}
    c.apply_frame("deribit", p.parse(j(usdc), NOW))
    assert c.get_fresh_margin("deribit", NOW).equity_usd == D("25000.25")
    btc = {"jsonrpc": "2.0", "method": "subscription", "params": {"channel": "user.portfolio.btc", "data": {
        "currency": "BTC", "equity": 1.5, "initial_margin": 0.1, "available_funds": 1.4}}}
    assert p.parse(j(btc), NOW).margins[0].complete is False                                     # BTC-margined: not USD
    hb = p.parse(j({"jsonrpc": "2.0", "method": "heartbeat", "params": {"type": "test_request"}}), NOW)
    assert hb.control == "heartbeat" and json.loads(hb.replies[0])["method"] == "public/test"
    assert p.parse(j({"jsonrpc": "2.0", "id": 3, "error": {"code": 13009, "message": "unauthorized"}}), NOW).control == "error:13009"
    with pytest.raises(W.MalformedFrame):
        p.parse(j({"method": "subscription"}), NOW)                                               # not JSON-RPC 2.0


# ================================================================================================ Polymarket
def test_polymarket_book_price_change_orders_and_trades():
    asset = "71321045679252212594626385532706912750332728571942532289631379312455583992563"
    c, p = W.LiveVenueStateCache(), W.make_parser("polymarket")
    book = [{"event_type": "book", "asset_id": asset, "market": "0xbd31dc8a", "timestamp": str(NOW - 2), "hash": "0x0",
             "bids": [{"price": ".48", "size": "30"}, {"price": ".49", "size": "20"}, {"price": ".50", "size": "15"}],
             "asks": [{"price": ".54", "size": "10"}, {"price": ".53", "size": "60"}, {"price": ".52", "size": "25"}]}]
    c.apply_frame("polymarket", p.parse(j(book), NOW))
    q = c.get_fresh_quote("polymarket", asset, NOW)
    assert (q.bid, q.ask, q.bid_sz, q.ask_sz, q.market) == (D(".50"), D(".52"), D("15"), D("25"), "binary")
    change = {"event_type": "price_change", "market": "0xbd31dc8a", "timestamp": str(NOW), "price_changes": [
        {"asset_id": asset, "price": ".50", "size": "0", "side": "BUY"}, {"asset_id": asset, "price": ".51", "size": "5", "side": "SELL"}]}
    c.apply_frame("polymarket", p.parse(j(change), NOW + 1))
    q = c.get_fresh_quote("polymarket", asset, NOW + 1)
    assert (q.bid, q.ask, q.ask_sz) == (D(".49"), D(".51"), D("5"))
    cross = {"event_type": "price_change", "timestamp": str(NOW), "price_changes": [{"asset_id": asset, "price": ".51", "size": "9",
                                                                                     "side": "BUY"}]}
    f = p.parse(j(cross), NOW + 2)
    assert f.quotes == () and f.invalid_quotes
    c.apply_frame("polymarket", f)
    assert c.get_fresh_quote("polymarket", asset, NOW + 2) is None                                # locked book: fail closed
    assert p.parse(j({"event_type": "price_change", "asset_id": "123", "changes": [{"price": ".4", "side": "BUY", "size": "1"}]}),
                   NOW).quotes == ()                                                              # no snapshot for it yet
    order = {"event_type": "order", "id": "0xff354cd7ca7539dfa9c28d90943ab5779a4eac34b9b37a757d7b32bdfb11790b", "asset_id": asset,
             "side": "BUY", "original_size": "10", "size_matched": "0", "price": "0.57", "type": "PLACEMENT", "timestamp": str(NOW)}
    c.apply_frame("polymarket", p.parse(j(order), NOW))
    trade = {"event_type": "trade", "id": "28c4d2eb", "taker_order_id": order["id"], "asset_id": asset, "side": "BUY", "size": "4",
             "price": "0.57", "status": "MATCHED", "timestamp": str(NOW + 1)}
    c.apply_frame("polymarket", p.parse(j(trade), NOW + 1))
    c.apply_frame("polymarket", p.parse(j({**trade, "status": "CONFIRMED"}), NOW + 2))           # one trade, three statuses
    st = c.get_order_status("polymarket", order["id"])
    assert (st["status"], st["filled_qty"], st["avg_fill_price"]) == ("partially_filled", "4", "0.57")
    c.apply_frame("polymarket", p.parse(j({**order, "type": "UPDATE", "size_matched": "10"}), NOW + 3))
    assert c.get_order_status("polymarket", order["id"])["status"] == "filled"
    assert [e.event for e in p.parse(j({**trade, "id": "x2", "status": "FAILED"}), NOW).orders] == ["fill_failed"]
    assert p.parse("PONG", NOW).control == "pong"


# ================================================================================================ Coinbase WS
def test_coinbase_ticker_user_and_connection_sequence_gap():
    c, p = W.LiveVenueStateCache(), W.make_parser("coinbase_adv")
    t = {"channel": "ticker", "client_id": "", "timestamp": "2026-12-04T10:00:00.123456789Z", "sequence_num": 0, "events": [
        {"type": "snapshot", "tickers": [{"type": "ticker", "product_id": "BTC-USD", "price": "97000", "best_bid": "96999.99",
                                          "best_bid_quantity": "0.5", "best_ask": "97000.01", "best_ask_quantity": "0.25"}]}]}
    c.apply_frame("coinbase_adv", p.parse(j(t), NOW))
    q = c.get_fresh_quote("coinbase_adv", "BTC-USD", NOW)
    assert (q.bid, q.ask, q.market, q.exch_ts_ms) == (D("96999.99"), D("97000.01"), "spot", W.iso_to_ms("2026-12-04T10:00:00.123Z"))
    user = {"channel": "user", "timestamp": "2026-12-04T10:00:01Z", "sequence_num": 1, "events": [{"type": "update", "orders": [
        {"order_id": "0f2c0b1e-aaaa-bbbb-cccc-111122223333", "client_order_id": cloid(5), "cumulative_quantity": "0.001",
         "leaves_quantity": "0.002", "avg_price": "97000", "status": "OPEN", "product_id": "BTC-USD", "order_side": "BUY"}]}]}
    assert c.apply_frame("coinbase_adv", p.parse(j(user), NOW)) == ()
    assert c.get_order_status("coinbase_adv", cloid(5))["status"] == "partially_filled"
    hb = {"channel": "heartbeats", "timestamp": "2026-12-04T10:00:02Z", "sequence_num": 5, "events": []}
    assert c.apply_frame("coinbase_adv", p.parse(j(hb), NOW)) == ("connection",)                 # 2..4 missed
    assert W.iso_to_ms("2026-12-04T10:00:00Z") == 1_796_378_400_000 and W.iso_to_ms("nope") is None


# ================================================================================================ health
def test_health_snapshot_is_counts_only():
    c = W.LiveVenueStateCache()
    listen_key = "pqia91ma19a5s61cv6a81va65sdf19v8a65a1a5s61cv6a81va65sdf19v8a65a1"
    W.MainnetWsStreamRunner(c, "binance", W.binance_user_stream_url(listen_key))
    c.mark_connected("bybit", True, NOW)
    c.mark_connected("bybit", False, NOW + 1)
    c.mark_connected("bybit", True, NOW + 2)
    c.note_message("bybit", NOW + 2)
    c.apply_frame("bybit", W.make_parser("bybit").parse(j({"topic": "order", "data": [
        {"symbol": "BTCUSDT", "orderId": "secret-order-id-1", "orderLinkId": cloid(6), "orderStatus": "New", "cumExecQty": "0"}]}), NOW))
    h = c.health_snapshot(NOW + 3)
    text = json.dumps(h)
    for leak in (listen_key, cloid(6), "secret-order-id-1", "fstream", "wss://"):
        assert leak not in text
    b = h["venues"]["bybit"]
    assert (b["connected"], b["reconnects"], b["messages"], b["stale"], b["orders_tracked"]) == (True, 1, 1, False, 1)
    assert h["venues"]["okx"]["stale"] is True and h["strict_mainnet_only"] is True and h["live_order_capable"] is False
    assert c.health_snapshot(NOW + 2 + 30_001)["venues"]["bybit"]["stale"] is True


# ================================================================================================ subscriptions and auth builders
def test_subscription_builders_for_every_venue():
    addr = "0x" + "12" * 20
    hl = [json.loads(m) for m in W.hyperliquid_subscriptions(["BTC"], all_mids=True, user=addr)]
    assert [m["subscription"]["type"] for m in hl] == ["l2Book", "allMids", "orderUpdates", "userEvents", "webData2"]
    assert json.loads(W.binance_subscriptions(["BTCUSDT", "ETHUSDT"])[0]) == {
        "method": "SUBSCRIBE", "params": ["btcusdt@bookTicker", "ethusdt@bookTicker"], "id": 1}
    assert json.loads(W.bybit_subscriptions(["BTCUSDT"], private=True)[0])["args"] == ["orderbook.1.BTCUSDT", "order", "execution", "wallet"]
    assert json.loads(W.okx_subscriptions(["BTC-USDT-SWAP"], private=True)[0])["args"] == [
        {"channel": "bbo-tbt", "instId": "BTC-USDT-SWAP"}, {"channel": "orders", "instType": "ANY"}, {"channel": "account"}]
    der = [json.loads(m) for m in W.deribit_subscriptions(["BTC-PERPETUAL"], private_currencies=["BTC"])]
    assert [m["method"] for m in der] == ["public/set_heartbeat", "public/subscribe", "private/subscribe"]
    assert der[2]["params"]["channels"] == ["user.orders.any.btc.raw", "user.trades.any.btc.raw", "user.portfolio.btc"]
    assert json.loads(W.polymarket_subscriptions(["123"])[0]) == {"assets_ids": ["123"], "type": "market"}
    assert json.loads(W.polymarket_user_subscription("k", "s", "p", ["0xabc"]))["type"] == "user"
    cb = [json.loads(m) for m in W.coinbase_subscriptions(["BTC-USD"], jwt="aaa.bbb.ccc")]
    assert [m["channel"] for m in cb] == ["heartbeats", "ticker", "user"] and cb[2]["jwt"] == "aaa.bbb.ccc"
    with pytest.raises(ValueError):
        W.coinbase_subscriptions(["BTC-USD"], jwt="not a jwt")
    with pytest.raises(ValueError):
        W.hyperliquid_subscriptions(user="0xnope")
    with pytest.raises(ValueError):
        W.binance_user_stream_url("a" * 20 + "/../x")
    assert W.binance_user_stream_url("A1" * 16, market="spot").startswith("wss://stream.binance.com:9443/ws/")
    assert W.app_ping_message("okx") == "ping" and W.app_ping_message("binance") is None


def test_ws_auth_messages_match_independent_hmacs():
    auth = json.loads(W.bybit_ws_auth("key-1", "sec-1", NOW + 10_000))
    want = hmac.new(b"sec-1", f"GET/realtime{NOW + 10_000}".encode(), hashlib.sha256).hexdigest()
    assert auth == {"op": "auth", "args": ["key-1", NOW + 10_000, want]}
    login = json.loads(W.okx_ws_login("key-2", "sec-2", "pass-2", NOW_S))["args"][0]
    want = base64.b64encode(hmac.new(b"sec-2", f"{NOW_S}GET/users/self/verify".encode(), hashlib.sha256).digest()).decode()
    assert login == {"apiKey": "key-2", "passphrase": "pass-2", "timestamp": str(NOW_S), "sign": want}
    assert json.loads(W.deribit_ws_auth("cid", "csec"))["params"]["grant_type"] == "client_credentials"


# ================================================================================================ the runner (fake socket)
class FakeSocket:
    def __init__(self, frames, *, close_after=True):
        self.frames, self.sent, self.closed, self.close_after = list(frames), [], False, close_after

    async def send(self, m):
        self.sent.append(m)

    async def recv(self):
        if self.frames:
            f = self.frames.pop(0)
            if isinstance(f, BaseException):
                raise f
            if f == "__SILENCE__":
                await asyncio.sleep(3600)
            return f
        if self.close_after:
            raise ConnectionError("closed by venue")
        await asyncio.sleep(3600)

    async def close(self):
        self.closed = True


class FakeConnect:
    def __init__(self, sockets):
        self.sockets, self.calls = list(sockets), []

    def __call__(self, url, **kw):
        self.calls.append((url, kw))
        sock = self.sockets.pop(0)
        outer = self

        class _Ctx:
            async def __aenter__(self_inner):
                if isinstance(sock, BaseException):
                    raise sock
                return sock

            async def __aexit__(self_inner, *a):
                return False
        return _Ctx()


def test_runner_opens_nothing_on_init_and_refuses_without_allow_network():
    c = W.LiveVenueStateCache()
    fake = FakeConnect([])
    r = W.MainnetWsStreamRunner(c, "okx", "wss://ws.okx.com:8443/ws/v5/public", subscriptions=W.okx_subscriptions(["BTC-USDT"]),
                                connect=fake)
    with pytest.raises(W.WsNetworkDisabled):
        asyncio.run(r.run())
    assert fake.calls == [] and isinstance(W.WsNetworkDisabled("x"), DisarmedHttpBlocked)
    assert "okx" in repr(r) and "8443" not in repr(r)
    with pytest.raises(W.WsUrlRefused):
        W.MainnetWsStreamRunner(c, "okx", "wss://wspap.okx.com:8443/ws/v5/public")
    with pytest.raises(W.WsUrlRefused):
        W.MainnetWsStreamRunner(c, "okx", "wss://stream.bybit.com/v5/public/linear")             # another venue's host
    with pytest.raises(ValueError):
        W.MainnetWsStreamRunner(c, "okx", "wss://ws.okx.com:8443/ws/v5/public", allow_network="yes")


def test_runner_subscribes_reads_pings_reconnects_and_stops():
    c = W.LiveVenueStateCache()
    bbo = j({"arg": {"channel": "bbo-tbt", "instId": "BTC-USDT"}, "data": [{"asks": [["97001", "1", "0", "1"]],
                                                                          "bids": [["97000", "1", "0", "1"]], "ts": str(NOW), "seqId": 1}]})
    s1 = FakeSocket([j({"event": "login", "code": "0", "msg": ""}), bbo, "{not json", "pong"])     # then the venue drops it
    s2 = FakeSocket([bbo.replace('"seqId": 1', '"seqId": 2'), "__SILENCE__"], close_after=False)
    fake = FakeConnect([s1, s2])
    clock = iter(range(NOW, NOW + 10_000))
    delays = []
    r = W.MainnetWsStreamRunner(c, "okx", "wss://ws.okx.com:8443/ws/v5/public", subscriptions=W.okx_subscriptions(["BTC-USDT"]),
                                auth_messages=lambda: ['{"op":"login"}'], connect=fake, allow_network=True, clock_ms=lambda: next(clock),
                                ping_interval_ms=20, backoff_base_ms=2, jitter=lambda hi: delays.append(hi) or 0)

    async def main():
        task = asyncio.ensure_future(r.run())
        for _ in range(400):
            await asyncio.sleep(0.005)
            if s2.sent.count("ping") >= 1:
                break
        r.stop()
        await asyncio.wait_for(task, 5)
    asyncio.run(main())
    assert len(fake.calls) == 2 and all(kw["ping_interval"] == 20 and kw["max_size"] == W.MAX_FRAME_CHARS for _, kw in fake.calls)
    assert s1.sent[:2] == ['{"op":"login"}', W.okx_subscriptions(["BTC-USDT"])[0]]               # auth first, then subscribe
    assert "ping" in s2.sent and s2.closed                                                       # app ping on silence; graceful stop
    h = c.health_snapshot(NOW + 5_000)["venues"]["okx"]
    assert (h["connects"], h["reconnects"], h["rejected_frames"], h["connected"]) == (2, 1, 1, False)
    assert h["messages"] == 5 and h["errors"] >= 1 and delays                                    # backoff consulted between them
    assert c.get_fresh_quote("okx", "BTC-USDT", NOW + 50).bid == D("97000")


def test_runner_resyncs_by_reconnecting_on_a_sequence_gap():
    c = W.LiveVenueStateCache()
    s1 = FakeSocket([bybit_book("snapshot", 10, [["97000", "1"]], [["97001", "1"]]),
                     bybit_book("delta", 13, [["96999", "2"]], []), "never read"])
    s2 = FakeSocket([bybit_book("snapshot", 500, [["96000", "1"]], [["96001", "1"]])], close_after=False)
    fake = FakeConnect([s1, s2])
    seen = []
    r = W.MainnetWsStreamRunner(c, "bybit", "wss://stream.bybit.com/v5/public/linear", subscriptions=W.bybit_subscriptions(["BTCUSDT"]),
                                connect=fake, allow_network=True, clock_ms=lambda: NOW, ping_interval_ms=50, backoff_base_ms=1,
                                jitter=lambda hi: 0, on_resync=lambda v, g: seen.append((v, g)))

    async def main():
        task = asyncio.ensure_future(r.run())
        for _ in range(400):
            await asyncio.sleep(0.005)
            if c.get_fresh_quote("bybit", "BTCUSDT", NOW, market="perp") is not None and len(fake.calls) == 2:
                break
        r.stop()
        await asyncio.wait_for(task, 5)
    asyncio.run(main())
    assert seen == [("bybit", ("orderbook.1.BTCUSDT:perp",))] and s1.closed and s1.frames == ["never read"]
    assert c.get_fresh_quote("bybit", "BTCUSDT", NOW).bid == D("96000")                          # the new snapshot repaired it
    assert c.health_snapshot(NOW)["venues"]["bybit"]["resyncs"] == 1


def test_runner_stop_before_run_and_backoff_math():
    c = W.LiveVenueStateCache()
    fake = FakeConnect([])
    r = W.MainnetWsStreamRunner(c, "deribit", "wss://www.deribit.com/ws/api/v2", connect=fake, allow_network=True)
    r.stop()
    asyncio.run(r.run())
    assert fake.calls == [] and r.stopped
    assert [W.backoff_delay_ms(a, base_ms=500, max_ms=30_000, jitter=lambda hi: hi) for a in range(8)] == [
        500, 1000, 2000, 4000, 8000, 16000, 30000, 30000]
    assert W.backoff_delay_ms(3, jitter=lambda hi: 0) == 2000 and W.backoff_delay_ms(3, jitter=lambda hi: 10 ** 9) == 4000
    assert all(250 <= W.backoff_delay_ms(0) <= 500 for _ in range(50))
    with pytest.raises(ValueError):
        W.backoff_delay_ms(-1)


def test_runner_failed_connects_back_off_and_respect_max_reconnects():
    c = W.LiveVenueStateCache()
    fake = FakeConnect([OSError("refused"), OSError("refused"), OSError("refused")])
    halves = []
    r = W.MainnetWsStreamRunner(c, "polymarket", "wss://ws-subscriptions-clob.polymarket.com/ws/market", connect=fake,
                                allow_network=True, backoff_base_ms=2, jitter=lambda hi: halves.append(hi) or 0, max_reconnects=2)
    asyncio.run(r.run())
    assert len(fake.calls) == 3 and halves == [2, 4, 8] and c.health_snapshot(NOW)["venues"]["polymarket"]["errors"] == 3


# ================================================================================================ Coinbase Advanced transport
def ec_pem() -> str:
    k = ec.generate_private_key(ec.SECP256R1())
    return k.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                           serialization.NoEncryption()).decode()


EC_PEM = ec_pem()
KEY_NAME = "organizations/0b6b0c2e-test-org/apiKeys/5d1f-key-id-9a77"
CB_INST = [CexInstrument("coinbase_adv", "BTC-USD", "spot", D("0.01"), D("0.00000001"), D("0.00000001"), D("1")),
           CexInstrument("coinbase_adv", "ETH-USD", "spot", D("0.01"), D("0.00000001"), D("0.00000001"), D("1"))]


class FakeCB:
    """(method, path) -> answer, list (popped in order) or callable(call). Answers are objects (200) or (status, obj|str)."""

    def __init__(self, routes):
        self.routes, self.calls = {k: (list(v) if isinstance(v, list) else v) for k, v in routes.items()}, []

    def __call__(self, method, url, headers, body):
        u = urlsplit(url)
        call = SimpleNamespace(method=method, url=url, host=u.hostname, path=u.path, params=dict(parse_qsl(u.query)),
                               headers=dict(headers), body=None if body is None else json.loads(body))
        self.calls.append(call)
        r = self.routes.get((method, u.path))
        if r is None:
            raise AssertionError(f"unexpected {method} {u.path}")
        ans = r.pop(0) if isinstance(r, list) else r
        ans = ans(call) if callable(ans) else ans
        status, obj = ans if isinstance(ans, tuple) else (200, ans)
        return status, obj if isinstance(obj, str) else json.dumps(obj)

    def to(self, path, method=None):
        return [c for c in self.calls if c.path == path and (method is None or c.method == method)]


TIME = {("GET", "/api/v3/brokerage/time"): {"iso": "2026-12-04T10:00:00Z", "epochSeconds": str(NOW_S), "epochMillis": str(NOW + 30)}}
OID = "11111111-2222-3333-4444-555555555555"


def cb_creds(pem=EC_PEM):
    return CoinbaseAdvCredentials(KEY_NAME, pem)


def cb(fake, *, armed=True, **kw):
    kw.setdefault("clock_ms", lambda: NOW)
    kw.setdefault("creds", cb_creds())
    return CoinbaseAdvSignedTransport(CB_INST, http_request=fake, allow_network=True, armed=armed, sleep_ms=lambda ms: None, **kw)


def cb_order(**kw):
    o = {"kind": "order", "venue": "coinbase_adv", "symbol": "BTC-USD", "market_type": "spot", "side": "buy", "qty": D("0.0123456789"),
         "price": D("97000.077"), "cloid": cloid(10), "reduce_only": False, "tif": "Ioc"}
    o.update(kw)
    return o


def b64d(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def verify_jwt(tok, method, path, pub):
    h, c, s = tok.split(".")
    header, claims, sig = json.loads(b64d(h)), json.loads(b64d(c)), b64d(s)
    if header["alg"] == "ES256":
        assert len(sig) == 64
        der = encode_dss_signature(int.from_bytes(sig[:32], "big"), int.from_bytes(sig[32:], "big"))
        pub.verify(der, f"{h}.{c}".encode(), ec.ECDSA(hashes.SHA256()))
    else:
        pub.verify(sig, f"{h}.{c}".encode())
    assert header["kid"] == KEY_NAME and header["typ"] == "JWT" and len(header["nonce"]) == 32
    assert claims == {"iss": "cdp", "sub": KEY_NAME, "nbf": NOW_S, "exp": NOW_S + 120, "uri": f"{method} api.coinbase.com{path}"}
    return header


def test_coinbase_credentials_env_only_masked_and_unpicklable():
    env_pem = EC_PEM.strip().replace("\n", "\\n")                                                 # as a .env line carries it
    cr = C.read_coinbase_creds_from_env({"COINBASE_API_KEY_NAME": KEY_NAME, "COINBASE_API_PRIVATE_KEY": env_pem})
    assert cr.algorithm == "ES256" and "***" in repr(cr) and KEY_NAME not in repr(cr) and "PRIVATE" not in str(cr)
    with pytest.raises(TypeError):
        pickle.dumps(cr)
    with pytest.raises(AttributeError):
        cr._key_name = "x"
    with pytest.raises(C.MissingCredentials) as e:
        C.read_coinbase_creds_from_env({"COINBASE_API_KEY_NAME": KEY_NAME})
    assert "COINBASE_API_PRIVATE_KEY" in str(e.value) and KEY_NAME not in str(e.value)
    for bad in ("not a key", "-----BEGIN EC PRIVATE KEY-----\nshort\n-----END EC PRIVATE KEY-----", base64.b64encode(b"x" * 40).decode()):
        with pytest.raises(ValueError) as e:
            CoinbaseAdvCredentials(KEY_NAME, bad)
        assert "short" not in str(e.value)
    with pytest.raises(ValueError):
        CoinbaseAdvCredentials("has space in it", EC_PEM)
    assert C.CLOID_RULES["coinbase_adv"][1] == 36 and "coinbase_adv" in C.INSTRUMENT_VENUES


def test_coinbase_jwt_es256_and_eddsa_verify_with_the_public_key():
    key = serialization.load_pem_private_key(EC_PEM.encode(), None)
    tok = C.build_coinbase_jwt(cb_creds(), "POST", "api.coinbase.com", "/api/v3/brokerage/orders", NOW_S, nonce="ab" * 16)
    assert verify_jwt(tok, "POST", "/api/v3/brokerage/orders", key.public_key())["alg"] == "ES256"
    ed = ed25519.Ed25519PrivateKey.generate()
    seed = ed.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption())
    pub = ed.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    ed_creds = CoinbaseAdvCredentials(KEY_NAME, base64.b64encode(seed + pub).decode())
    assert ed_creds.algorithm == "EdDSA"
    tok = C.build_coinbase_jwt(ed_creds, "GET", "api.coinbase.com", "/api/v3/brokerage/accounts", NOW_S, nonce="cd" * 16)
    assert verify_jwt(tok, "GET", "/api/v3/brokerage/accounts", ed.public_key())["alg"] == "EdDSA"
    for bad in (("GET", "api.coinbase.com", "/x?y=1"), ("GET", "api-sandbox.coinbase.com", "/x"), ("PATCH", "api.coinbase.com", "/x")):
        with pytest.raises(ValueError):
            C.build_coinbase_jwt(cb_creds(), *bad, NOW_S)


def test_coinbase_ioc_submit_is_signed_rounded_and_settled_by_lookup():
    fake = FakeCB({**TIME,
                   ("GET", "/api/v3/brokerage/orders/historical/batch"): {"orders": [], "has_next": False, "cursor": ""},
                   ("POST", "/api/v3/brokerage/orders"): {"success": True, "success_response": {
                       "order_id": OID, "product_id": "BTC-USD", "side": "BUY", "client_order_id": cloid(10)}},
                   ("GET", f"/api/v3/brokerage/orders/historical/{OID}"): {"order": {
                       "order_id": OID, "client_order_id": cloid(10), "status": "FILLED", "filled_size": "0.01234567"}}})
    t = cb(fake)
    assert t.lookup_order_by_cloid("coinbase_adv", "BTC-USD", cloid(10)) is None                  # lookup first: unknown at venue
    ans = t.submit(cb_order())
    assert (ans["status"], ans["filled_qty"], ans["sent"]) == ("filled", "0.01234567", True)
    (post,) = fake.to("/api/v3/brokerage/orders", "POST")
    assert post.host == "api.coinbase.com" and post.body == {
        "client_order_id": cloid(10), "product_id": "BTC-USD", "side": "BUY",
        "order_configuration": {"sor_limit_ioc": {"base_size": "0.01234567", "limit_price": "97000.07"}}}   # size down, buy price down
    pub = serialization.load_pem_private_key(EC_PEM.encode(), None).public_key()
    verify_jwt(post.headers["Authorization"].removeprefix("Bearer "), "POST", "/api/v3/brokerage/orders", pub)
    lookup = fake.to("/api/v3/brokerage/orders/historical/batch")[0]
    assert lookup.params == {"product_ids": "BTC-USD", "limit": "100"}
    verify_jwt(lookup.headers["Authorization"][7:], "GET", "/api/v3/brokerage/orders/historical/batch", pub)   # no query in uri
    assert len(fake.to("/api/v3/brokerage/time")) == 1 and "Authorization" not in fake.to("/api/v3/brokerage/time")[0].headers
    assert t.lookup_order_by_cloid("coinbase_adv", "BTC-USD", cloid(10))["status"] == "filled"     # by its order_id now
    assert len(fake.to("/api/v3/brokerage/orders/historical/batch")) == 1


def test_coinbase_post_only_stop_market_reduction_and_arming():
    by_oid = {}

    def create(call):
        oid = f"{len(by_oid):08d}-aaaa-bbbb-cccc-000000000000"
        by_oid[oid] = call.body["client_order_id"]
        fake.routes[("GET", f"/api/v3/brokerage/orders/historical/{oid}")] = {"order": {
            "order_id": oid, "client_order_id": by_oid[oid], "status": "OPEN", "filled_size": "0"}}
        return {"success": True, "success_response": {"order_id": oid}}
    fake = FakeCB({**TIME, ("POST", "/api/v3/brokerage/orders"): create})
    disarmed = cb(fake, armed=False)
    held = disarmed.submit(cb_order(cloid=cloid(20)))
    assert (held["status"], held["sent"]) == ("rejected", False) and "DISARMED" in held["reason"]
    assert fake.to("/api/v3/brokerage/orders", "POST") == []                                      # nothing left for an opening
    red = disarmed.submit(cb_order(side="sell", reduce_only=True, cloid=cloid(21), qty=D("0.5"), price=D("96000.019")))
    assert red["sent"] is True
    body = fake.to("/api/v3/brokerage/orders", "POST")[-1].body
    assert body["side"] == "SELL" and body["order_configuration"] == {"sor_limit_ioc": {"base_size": "0.5", "limit_price": "96000.02"}}
    stop = disarmed.place_stop_trigger(cb_order(kind="stop_loss", side="sell", reduce_only=True, trigger=D("90000.005"),
                                                cloid=cloid(22), qty=D("0.5")))
    assert stop["status"] == "open" and stop["sent"] is True                                      # a resting stop is final
    cfg = fake.to("/api/v3/brokerage/orders", "POST")[-1].body["order_configuration"]
    assert cfg == {"stop_limit_stop_limit_gtc": {"base_size": "0.5", "limit_price": "81000", "stop_price": "90000.01",
                                                 "stop_direction": "STOP_DIRECTION_STOP_DOWN"}}
    mk = disarmed.submit(cb_order(side="sell", reduce_only=True, market=True, cloid=cloid(23), qty=D("0.25")))
    assert mk["sent"] is True
    assert fake.to("/api/v3/brokerage/orders", "POST")[-1].body["order_configuration"] == {"market_market_ioc": {"base_size": "0.25"}}
    no = cb(fake).submit(cb_order(market=True, cloid=cloid(24)))
    assert no["sent"] is False and "MARKET_ONLY_FOR_REDUCTIONS" in no["reason"]
    alo = cb(fake).submit(cb_order(tif="Alo", cloid=cloid(25), price=D("95000")))
    assert alo["status"] == "open"
    assert fake.to("/api/v3/brokerage/orders", "POST")[-1].body["order_configuration"] == {
        "limit_limit_gtc": {"base_size": "0.01234567", "limit_price": "95000", "post_only": True}}
    short = cb(fake).submit(cb_order(side="sell", cloid=cloid(26)))
    assert short["sent"] is False and "SPOT_OPENS_BUY" in short["reason"]                         # spot never shorts


def test_coinbase_refusals_unknowns_and_scrubbing():
    def boom(call):
        raise RuntimeError(f"socket died while sending {EC_PEM} for {KEY_NAME}")
    fake = FakeCB({**TIME, ("POST", "/api/v3/brokerage/orders"): [
        {"success": False, "failure_reason": "UNKNOWN_FAILURE_REASON", "error_response": {"error": "INSUFFICIENT_FUND",
                                                                                          "new_order_failure_reason": "INSUFFICIENT_FUND",
                                                                                          "message": f"key {KEY_NAME} lacks funds"}},
        {"success": False, "error_response": {"error": "UNKNOWN_FAILURE_REASON"}},
        (503, "upstream"),
        boom,
        (400, {"error": "INVALID_ARGUMENT", "message": f"bad request from {KEY_NAME}"}),
        {"weird": True}]})
    t = cb(fake)
    a = t.submit(cb_order(cloid=cloid(30)))
    assert (a["status"], a["sent"]) == ("rejected", True) and "INSUFFICIENT_FUND" in a["reason"]
    for n in (31, 32, 33):
        with pytest.raises(VenueUnknownError) as e:
            t.submit(cb_order(cloid=cloid(n)))
        assert KEY_NAME not in str(e.value) and "PRIVATE KEY" not in str(e.value)
    b = t.submit(cb_order(cloid=cloid(34)))
    assert b["sent"] is True and "INVALID_ARGUMENT" in b["reason"] and KEY_NAME not in b["reason"]
    with pytest.raises(VenueUnknownError):
        t.submit(cb_order(cloid=cloid(35)))                                                       # unreadable answer to a write
    msg = str(t._refusal("/x", 400, "c", f"echo {KEY_NAME} and {EC_PEM.splitlines()[1]}"))
    assert KEY_NAME not in msg and EC_PEM.splitlines()[1] not in msg
    assert "***" in repr(t) and KEY_NAME not in repr(t)


def test_coinbase_lookup_paginates_and_never_assumes_absence():
    rows = lambda n, c=None: [{"order_id": f"{i:08d}-0000-0000-0000-000000000000", "client_order_id": cloid(1000 + i), "status": "FILLED",
                               "filled_size": "1"} for i in range(n)] + ([{"order_id": OID, "client_order_id": c, "status": "CANCELLED",
                                                                           "filled_size": "0.5"}] if c else [])
    fake = FakeCB({**TIME, ("GET", "/api/v3/brokerage/orders/historical/batch"): [
        {"orders": rows(3), "has_next": True, "cursor": "p2"}, {"orders": rows(2, cloid(40)), "has_next": False, "cursor": ""},
        {"orders": rows(3), "has_next": True, "cursor": "a"}, {"orders": rows(3), "has_next": True, "cursor": "b"}]})
    t = cb(fake, lookup_max_pages=2)
    got = t.lookup_order_by_cloid("coinbase_adv", "BTC-USD", cloid(40))
    assert (got["status"], got["filled_qty"]) == ("canceled", "0.5")
    assert [c.params.get("cursor") for c in fake.to("/api/v3/brokerage/orders/historical/batch")] == [None, "p2"]
    with pytest.raises(VenueUnknownError):
        t.lookup_order_by_cloid("coinbase_adv", "BTC-USD", cloid(41))                             # pages exhausted: not proven absent
    with pytest.raises(PreSendRefusal):
        t.lookup_order_by_cloid("coinbase_adv", "BTC-USD", "0x" + "ab" * 16)                     # not the rail's cloid form


def test_coinbase_cancel_by_cloid_and_margin_snapshot():
    fake = FakeCB({**TIME,
                   ("GET", "/api/v3/brokerage/orders/historical/batch"): [
                       {"orders": [{"order_id": OID, "client_order_id": cloid(50), "status": "OPEN", "filled_size": "0"}], "has_next": False},
                       {"orders": [], "has_next": False}],
                   ("POST", "/api/v3/brokerage/orders/batch_cancel"): [
                       {"results": [{"success": True, "failure_reason": "UNKNOWN_CANCEL_FAILURE_REASON", "order_id": OID}]}],
                   ("GET", "/api/v3/brokerage/accounts"): [
                       {"accounts": [{"currency": "USD", "available_balance": {"value": "1000.50", "currency": "USD"},
                                      "hold": {"value": "100", "currency": "USD"}},
                                     {"currency": "BTC", "available_balance": {"value": "0.1", "currency": "BTC"},
                                      "hold": {"value": "0.01", "currency": "BTC"}}], "has_next": True, "cursor": "n"},
                       {"accounts": [{"currency": "USDC", "available_balance": {"value": "50", "currency": "USDC"},
                                      "hold": {"value": "0", "currency": "USDC"}},
                                     {"currency": "DOGE", "available_balance": {"value": "10", "currency": "DOGE"},
                                      "hold": {"value": "0", "currency": "DOGE"}}], "has_next": False, "cursor": ""}]})
    t = cb(fake, armed=False, usd_price=lambda cur: {"BTC": D("97000")}.get(cur))
    assert t.cancel_by_cloid("coinbase_adv", "BTC-USD", cloid(50)) == {"status": "canceled"}       # disarmed: cancels still go
    assert fake.to("/api/v3/brokerage/orders/batch_cancel")[0].body == {"order_ids": [OID]}
    gone = t.cancel_by_cloid("coinbase_adv", "BTC-USD", cloid(51))
    assert gone["status"] == "rejected" and "NOT_FOUND" in gone["reason"]
    m = t.fetch_margin_snapshot()
    assert (m.venue, m.equity_usd, m.used_margin_usd, m.recv_ms) == ("coinbase_adv", D("11820.50"), D("1070"), NOW)
    assert dict(m.detail)["unpriced_assets"] == "1"                                              # DOGE: left out, never guessed


def test_coinbase_refuses_testnet_hosts_wireless_calls_and_clock_skew():
    for url in ("https://api-public.sandbox.exchange.coinbase.com", "https://api-sandbox.coinbase.com", "http://api.coinbase.com",
                "https://api.coinbase.com.evil.example", "https://user@api.coinbase.com", "https://api.coinbase.com:8443"):
        with pytest.raises(ValueError):
            CoinbaseAdvSignedTransport(CB_INST, base_url=url)
    with pytest.raises(ValueError):
        CoinbaseAdvSignedTransport([CexInstrument("coinbase_adv", "BTC-PERP-INTX", "perp", D("1"), D("1"), D("1"))])
    with pytest.raises(ValueError):
        CoinbaseAdvSignedTransport(CB_INST, creds=CexCredentials("binance", "apex-key-0001", "apex-secret-0001"))
    plain = CoinbaseAdvSignedTransport(CB_INST, creds=cb_creds())
    assert plain.submit(cb_order())["reason"].startswith("DisarmedHttpBlocked")
    with pytest.raises(DisarmedHttpBlocked):
        plain.fetch_margin_snapshot()
    skew = FakeCB({("GET", "/api/v3/brokerage/time"): {"epochMillis": str(NOW + 5_000)}})
    a = cb(skew).submit(cb_order())
    assert a["sent"] is False and "CLOCK_UNVERIFIED" in a["reason"] and len(skew.calls) == 1
    nocreds = CoinbaseAdvSignedTransport(CB_INST, http_request=FakeCB(TIME), allow_network=True, armed=True, clock_ms=lambda: NOW)
    assert "NO_CREDENTIALS" in nocreds.submit(cb_order())["reason"]


def test_coinbase_injected_jwt_signer_is_used_and_its_failure_is_a_refusal():
    seen = []

    def signer(method, host, path, now_s):
        seen.append((method, host, path, now_s))
        return "aaa.bbb.ccc"
    fake = FakeCB({**TIME, ("POST", "/api/v3/brokerage/orders"): {"success": True, "success_response": {"order_id": OID}},
                   ("GET", f"/api/v3/brokerage/orders/historical/{OID}"): {"order": {"order_id": OID, "client_order_id": cloid(60),
                                                                                     "status": "FILLED", "filled_size": "0.01"}}})
    t = cb(fake, creds=None, jwt_signer=signer)
    assert t.submit(cb_order(cloid=cloid(60)))["status"] == "filled"
    assert seen[0] == ("POST", "api.coinbase.com", "/api/v3/brokerage/orders", NOW_S)
    assert fake.to("/api/v3/brokerage/orders")[0].headers["Authorization"] == "Bearer aaa.bbb.ccc"
    bad = cb(FakeCB(TIME), creds=None, jwt_signer=lambda *a: (_ for _ in ()).throw(RuntimeError(KEY_NAME)))
    r = bad.submit(cb_order(cloid=cloid(61)))
    assert r["sent"] is False and "JWT_SIGNER_FAILED" in r["reason"] and KEY_NAME not in r["reason"]


def test_routing_transport_dispatches_to_coinbase_adv_and_keeps_binance():
    cbf = FakeCB({**TIME, ("POST", "/api/v3/brokerage/orders"): {"success": True, "success_response": {"order_id": OID}},
                  ("GET", f"/api/v3/brokerage/orders/historical/{OID}"): {"order": {"order_id": OID, "client_order_id": cloid(70),
                                                                                    "status": "FILLED", "filled_size": "0.01"}},
                  ("GET", "/api/v3/brokerage/accounts"): {"accounts": [{"currency": "USD", "available_balance": {"value": "10"},
                                                                        "hold": {"value": "1"}}], "has_next": False}})
    bin_calls = []
    binance = BinanceSignedTransport([CexInstrument("binance", "BTCUSDT", "perp", D("0.1"), D("0.001"), D("0.001"), D("100"))],
                                     creds=CexCredentials("binance", "apex-dry-run-key-0001", "apex-dry-run-secret-not-a-credential"),
                                     http_request=lambda *a: bin_calls.append(a) or (200, j({"serverTime": NOW})), allow_network=True,
                                     armed=True, clock_ms=lambda: NOW)
    r = CexRoutingTransport({"binance": binance, "coinbase_adv": cb(cbf)})
    assert set(r.transports) == {"binance", "coinbase_adv"} and "coinbase_adv" in repr(r)
    assert r.submit(cb_order(cloid=cloid(70)))["status"] == "filled" and bin_calls == []
    assert r.lookup_order_by_cloid("coinbase_adv", "BTC-USD", cloid(70))["status"] == "filled"
    assert r.fetch_margin_snapshot("coinbase_adv").equity_usd == D("11")
    assert r.submit({**cb_order(), "venue": "kraken"})["reason"].startswith("PreSendRefusal:NO_TRANSPORT_FOR_VENUE")
    with pytest.raises(ValueError):
        CexRoutingTransport({"coinbase": cb(cbf)})                                               # the key must be its own venue
    assert C.CexRoutingTransport([binance]).transports["binance"] is binance


# ================================================================================================ module flags and hygiene
def test_modules_are_read_only_mainnet_only_float_free_and_unreachable():
    assert W.LIVE_ORDER_CAPABLE is False and W.STRICT_MAINNET_ONLY is True and W.TESTNET_ALLOWED is False
    assert C.LIVE_ORDER_CAPABLE is False and C.EXECUTION_MODE == "DISARMED_UNWIRED"
    for mod in (W, C):
        tree = ast.parse(Path(mod.__file__).read_text(encoding="utf-8"))
        assert not [n.lineno for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, float)]
        assert not [n.lineno for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "float"]
        assert mod.UNVERIFIED_VENUE_SPECS
    src = Path(W.__file__).read_text(encoding="utf-8")
    top_imports = [n for n in ast.parse(src).body if isinstance(n, (ast.Import, ast.ImportFrom))]
    assert not any("websockets" in ast.unparse(n) for n in top_imports)                          # imported only inside run()
    assert W.MAINNET_WSS_HOSTS == frozenset({"api.hyperliquid.xyz", "fstream.binance.com", "stream.binance.com", "stream.bybit.com",
                                             "ws.okx.com", "advanced-trade-ws.coinbase.com", "www.deribit.com",
                                             "ws-subscriptions-clob.polymarket.com"})
    from tests.test_live_reachability import compute_live_reachable
    reach = compute_live_reachable(ROOT)
    assert "apex/live/live_ws_streams.py" not in reach and "apex/live/cex_signed_transports.py" not in reach


# ================================================================================================ PR #506 review regressions
def test_a1_okx_contract_and_deribit_inverse_fills_are_base_units_or_none():
    row = {"instId": "BTC-USDT-SWAP", "clOrdId": cloid(80), "ordId": "9", "state": "filled", "side": "buy", "accFillSz": "3",
           "fillSz": "3", "fillPx": "100000", "tradeId": "77", "uTime": str(NOW)}
    frame = j({"arg": {"channel": "orders"}, "data": [row]})
    c = W.LiveVenueStateCache()
    c.apply_frame("okx", W.make_parser("okx").parse(frame, NOW))                                 # no ctVal: contracts, not base
    st = c.get_order_status("okx", cloid(80))
    assert (st["status"], st["filled_qty"], st["venue_filled_qty"], st["qty_unit"]) == ("filled", None, "3", "contracts")
    c = W.LiveVenueStateCache()
    c.apply_frame("okx", W.make_parser("okx", ct_val={"BTC-USDT-SWAP": D("0.01")}).parse(frame, NOW))
    st = c.get_order_status("okx", cloid(80))
    assert (st["filled_qty"], st["avg_fill_price"], st["qty_unit"]) == ("0.03", "100000", "base")
    inverse = j({"arg": {"channel": "orders"}, "data": [{**row, "instId": "BTC-USD-SWAP"}]})
    c = W.LiveVenueStateCache()
    c.apply_frame("okx", W.make_parser("okx", ct_val={"BTC-USD-SWAP": D("100")}).parse(inverse, NOW))   # USD face value: never base
    assert c.get_order_status("okx", cloid(80))["filled_qty"] is None
    spot = j({"arg": {"channel": "orders"}, "data": [{**row, "instId": "BTC-USDT"}]})
    c = W.LiveVenueStateCache()
    c.apply_frame("okx", W.make_parser("okx").parse(spot, NOW))
    assert c.get_order_status("okx", cloid(80))["filled_qty"] == "3"
    with pytest.raises(ValueError):
        W.make_parser("okx", ct_val={"BTC-USDT-SWAP": "0.01"})
    p = W.make_parser("deribit")
    for name, want in (("BTC-PERPETUAL", None), ("BTC-27DEC26", None), ("BTC_USDC-PERPETUAL", "0.5"), ("BTC-27DEC26-100000-C", "0.5")):
        c = W.LiveVenueStateCache()
        c.apply_frame("deribit", p.parse(j({"jsonrpc": "2.0", "method": "subscription", "params": {
            "channel": "user.orders.any.btc.raw", "data": {"order_id": "o1", "label": cloid(81), "order_state": "filled",
                                                           "filled_amount": "0.5", "instrument_name": name}}}), NOW))
        assert c.get_order_status("deribit", cloid(81))["filled_qty"] == want, name


def test_a2_non_final_orders_from_before_a_reconnect_or_while_down_are_not_served():
    c, p = W.LiveVenueStateCache(), W.make_parser("binance")
    upd = lambda X, z, n: j({"e": "ORDER_TRADE_UPDATE", "E": n, "o": {"s": "BTCUSDT", "c": cloid(82), "i": 5, "S": "BUY", "X": X,
                                                                       "x": X, "z": z, "l": "0", "T": n}})
    c.mark_connected("binance", True, NOW, conn="u1")
    c.apply_frame("binance", p.parse(upd("NEW", "0", 1), NOW), conn="u1")
    assert c.get_order_status("binance", cloid(82))["status"] == "open"
    c.mark_connected("binance", False, NOW + 1, conn="u1")
    assert c.get_order_status("binance", cloid(82)) is None                                      # down: may have changed unseen
    c.mark_connected("binance", True, NOW + 2, conn="u1")
    assert c.get_order_status("binance", cloid(82)) is None                                      # reconnected: still from before
    c.apply_frame("binance", p.parse(upd("PARTIALLY_FILLED", "0.1", 2), NOW + 3), conn="u1")
    assert c.get_order_status("binance", cloid(82))["filled_qty"] == "0.1"                       # a fresh event: served again
    c.apply_frame("binance", p.parse(upd("FILLED", "0.2", 3), NOW + 4), conn="u1")
    c.mark_connected("binance", False, NOW + 5, conn="u1")
    assert c.get_order_status("binance", cloid(82))["status"] == "filled"                        # final: sticky, still served
    # fills without the venue's cumulative that straddle a reconnect: the size is not known
    c.mark_connected("hyperliquid", True, NOW, conn="h1")
    fill = lambda tid: W.LiveOrderEvent("hyperliquid", "BTC", "open", NOW, cloid=cloid(83), event="fill", fill_qty=D("1"),
                                        fill_price=D("100"), fill_id=tid)
    c.apply_order_event(fill("t1"), conn="h1")
    assert c.get_order_status("hyperliquid", cloid(83))["filled_qty"] == "1"
    c.mark_connected("hyperliquid", True, NOW + 1, conn="h1")
    c.apply_order_event(fill("t2"), conn="h1")
    assert c.get_order_status("hyperliquid", cloid(83))["filled_qty"] is None
    # one connection's reconnect never resets another's baselines or its connected flag
    c.mark_connected("bybit", True, NOW, conn="lin")
    c.mark_connected("bybit", True, NOW, conn="spot")
    assert c.detect_sequence_gap("bybit", "s", 10, conn="lin") is False
    c.reset_sequences("bybit", conn="spot")
    c.mark_connected("bybit", False, NOW, conn="spot")
    assert c.detect_sequence_gap("bybit", "s", 12, conn="lin") is True
    h = c.health_snapshot(NOW)["venues"]["bybit"]
    assert (h["connected"], h["connections"], h["connections_up"]) == (True, 2, 1)


def test_a3_polymarket_failed_trades_are_reversed_and_maker_fills_credit_the_maker():
    c, p = W.LiveVenueStateCache(), W.make_parser("polymarket")
    taker, maker = "0x" + "a" * 64, "0x" + "b" * 64
    tr = {"event_type": "trade", "id": "t-1", "taker_order_id": taker, "asset_id": "123", "side": "BUY", "size": "10", "price": "0.5",
          "status": "MATCHED", "maker_orders": [{"order_id": maker, "matched_amount": "4", "price": "0.49", "asset_id": "123"}]}
    c.apply_frame("polymarket", p.parse(j(tr), NOW))
    assert c.get_order_status("polymarket", taker)["filled_qty"] == "10"
    st = c.get_order_status("polymarket", maker)
    assert (st["filled_qty"], st["avg_fill_price"]) == ("4", "0.49")                             # our resting order, as maker
    c.apply_frame("polymarket", p.parse(j({**tr, "status": "FAILED"}), NOW + 1))
    assert c.get_order_status("polymarket", taker)["filled_qty"] == "0"
    assert c.get_order_status("polymarket", maker)["filled_qty"] == "0"
    c.apply_frame("polymarket", p.parse(j({**tr, "status": "CONFIRMED"}), NOW + 2))             # a failed id never counts again
    assert c.get_order_status("polymarket", taker)["filled_qty"] == "0"
    c2 = W.LiveVenueStateCache()
    c2.apply_frame("polymarket", p.parse(j({**tr, "id": "t-2", "status": "FAILED"}), NOW))      # FAILED seen first
    c2.apply_frame("polymarket", p.parse(j({**tr, "id": "t-2", "status": "MATCHED"}), NOW + 1))
    assert c2.get_order_status("polymarket", taker)["filled_qty"] == "0"
    order = {"event_type": "order", "id": taker, "asset_id": "123", "side": "BUY", "original_size": "20", "size_matched": "10",
             "type": "UPDATE"}
    c.apply_frame("polymarket", p.parse(j(order), NOW + 3))                                    # venue says 10 matched, a fill failed
    assert c.get_order_status("polymarket", taker)["filled_qty"] is None
    with pytest.raises(W.MalformedFrame):
        p.parse(j({k: v for k, v in tr.items() if k != "id"}), NOW)


def test_a4_error_frames_are_counted_close_the_connection_and_private_subs_wait_for_auth():
    c = W.LiveVenueStateCache()
    c.apply_frame("okx", W.make_parser("okx").parse(j({"event": "error", "code": "60011", "msg": "Please log in"}), NOW))
    h = c.health_snapshot(NOW)["venues"]["okx"]
    assert (h["errors"], h["control_errors"]) == (1, 1)
    der = W.make_parser("deribit").parse(j({"jsonrpc": "2.0", "id": 9, "result": {"access_token": "tok-secret", "expires_in": 900}}), NOW)
    assert der.control == "auth_ok" and "tok-secret" not in repr(der)
    # auth acknowledged: subscriptions follow it
    s1 = FakeSocket([j({"op": "auth", "success": True, "ret_msg": "", "conn_id": "x"}), "__SILENCE__"], close_after=False)
    r = W.MainnetWsStreamRunner(c, "bybit", "wss://stream.bybit.com/v5/private", auth_messages=lambda: ['{"op":"auth"}'],
                                subscriptions=W.bybit_subscriptions(private=True), connect=FakeConnect([s1]), allow_network=True,
                                clock_ms=lambda: NOW, ping_interval_ms=50)

    async def run_until(runner, cond):
        task = asyncio.ensure_future(runner.run())
        for _ in range(400):
            await asyncio.sleep(0.005)
            if cond():
                break
        runner.stop()
        await asyncio.wait_for(task, 5)
    asyncio.run(run_until(r, lambda: len(s1.sent) >= 2))
    assert s1.sent[:2] == ['{"op":"auth"}', W.bybit_subscriptions(private=True)[0]]
    # auth refused: nothing private subscribed, closed, alerted, backed off
    alerts, halves = [], []
    s2 = FakeSocket([j({"op": "auth", "success": False, "ret_msg": "Invalid apikey key-123", "ret_code": 10003})], close_after=False)
    r2 = W.MainnetWsStreamRunner(c, "bybit", "wss://stream.bybit.com/v5/private", auth_messages=lambda: ['{"op":"auth"}'],
                                 subscriptions=W.bybit_subscriptions(private=True), connect=FakeConnect([s2]), allow_network=True,
                                 clock_ms=lambda: NOW, backoff_base_ms=2, jitter=lambda hi: halves.append(hi) or 0,
                                 on_alert=lambda v, why: alerts.append((v, why)), max_reconnects=0)
    asyncio.run(r2.run())
    assert s2.sent == ['{"op":"auth"}'] and s2.closed and r2.last_outcome == "control_error" and halves == [2]
    assert alerts == [("bybit", "error:auth:10003")] and "key-123" not in repr(alerts)
    # no acknowledgement at all: auth_timeout, nothing private subscribed
    s3 = FakeSocket(["__SILENCE__"], close_after=False)
    r3 = W.MainnetWsStreamRunner(c, "okx", "wss://ws.okx.com:8443/ws/v5/private", auth_messages=lambda: ['{"op":"login"}'],
                                 subscriptions=W.okx_subscriptions(private=True), connect=FakeConnect([s3]), allow_network=True,
                                 clock_ms=lambda: NOW, auth_timeout_ms=30, backoff_base_ms=1, jitter=lambda hi: 0, max_reconnects=0)
    asyncio.run(r3.run())
    assert s3.sent == ['{"op":"login"}'] and r3.last_outcome == "auth_timeout" and r3.failures == 1


class GapSocket(FakeSocket):
    def __init__(self):
        super().__init__([j({"channel": "heartbeats", "sequence_num": 0, "events": []}),
                          j({"channel": "heartbeats", "sequence_num": 5, "events": []})], close_after=False)


def test_a5_gap_driven_reconnects_back_off_and_are_capped_per_minute():
    c = W.LiveVenueStateCache()
    halves, delays = [], []
    r = W.MainnetWsStreamRunner(c, "coinbase_adv", "wss://advanced-trade-ws.coinbase.com", connect=lambda *a, **k: _Ctx(GapSocket()),
                                allow_network=True, clock_ms=lambda: NOW, backoff_base_ms=2, jitter=lambda hi: halves.append(hi) or hi,
                                max_reconnects=4, max_resyncs_per_min=2)

    async def fake_wait(ms):
        delays.append(ms)
    r._wait_stop = fake_wait
    asyncio.run(r.run())
    assert halves == [2, 4, 8, 16, 32]                                                           # each gap-ended connection counts
    assert delays[:2] == [4, 8] and all(d > 50_000 for d in delays[2:])                          # third resync in a minute: waits
    assert c.health_snapshot(NOW)["venues"]["coinbase_adv"]["resyncs"] == 5


class _Ctx:
    def __init__(self, sock):
        self.sock = sock

    async def __aenter__(self):
        return self.sock

    async def __aexit__(self, *a):
        return False


def test_a6_binance_listen_key_expiry_stops_the_connection_and_urls_resolve_per_connect():
    p = W.make_parser("binance")
    key = "pqia91ma19a5s61cv6a81va65sdf19v8a65a1a5s61cv6a81va65sdf19v8a65a1"
    f = p.parse(j({"e": "listenKeyExpired", "E": NOW, "listenKey": key}), NOW)
    assert f.control == "error:listenKeyExpired" and key not in repr(f)
    keys = iter(["A1" * 16, "B2" * 16])
    s1 = FakeSocket([j({"e": "listenKeyExpired", "E": NOW, "listenKey": "A1" * 16}), "never read"], close_after=False)
    s2 = FakeSocket(["__SILENCE__"], close_after=False)
    fake, alerts = FakeConnect([s1, s2]), []
    c = W.LiveVenueStateCache()
    r = W.MainnetWsStreamRunner(c, "binance", lambda: W.binance_user_stream_url(next(keys)), connect=fake, allow_network=True,
                                clock_ms=lambda: NOW, ping_interval_ms=50, backoff_base_ms=1, jitter=lambda hi: 0,
                                on_alert=lambda v, why: alerts.append(why))
    assert r.host == "?"                                                                         # nothing resolved at construction

    async def main():
        task = asyncio.ensure_future(r.run())
        for _ in range(400):
            await asyncio.sleep(0.005)
            if len(fake.calls) == 2:
                break
        r.stop()
        await asyncio.wait_for(task, 5)
    asyncio.run(main())
    assert [u for u, _ in fake.calls] == ["wss://fstream.binance.com/ws/" + "A1" * 16, "wss://fstream.binance.com/ws/" + "B2" * 16]
    assert alerts == ["error:listenKeyExpired"] and s1.frames == ["never read"] and r.host == "fstream.binance.com"
    assert c.health_snapshot(NOW)["venues"]["binance"]["control_errors"] == 1
    bad = W.MainnetWsStreamRunner(c, "binance", lambda: "wss://testnet.binancefuture.com/ws/x", connect=FakeConnect([]),
                                  allow_network=True, backoff_base_ms=1, jitter=lambda hi: 0, max_reconnects=0)
    asyncio.run(bad.run())
    assert bad.last_outcome == "error"                                                           # refused URL: never connected


def test_b1_coinbase_lookup_and_margin_pagination_fail_closed_and_known_orders_are_never_absent():
    page = lambda **kw: {"orders": [], **kw}
    for bad in (page(), page(has_next="false", cursor=""), page(has_next=True, cursor=""), page(has_next=None)):
        t = cb(FakeCB({**TIME, ("GET", "/api/v3/brokerage/orders/historical/batch"): bad}))
        with pytest.raises(MalformedVenueResponse):
            t.lookup_order_by_cloid("coinbase_adv", "BTC-USD", cloid(90))
    fake = FakeCB({**TIME, ("POST", "/api/v3/brokerage/orders"): {"success": True, "success_response": {"order_id": OID}},
                   ("GET", f"/api/v3/brokerage/orders/historical/{OID}"): (404, {"error": "NOT_FOUND"}),
                   ("GET", "/api/v3/brokerage/orders/historical/batch"): page(has_next=False, cursor=""),
                   ("POST", "/api/v3/brokerage/orders/batch_cancel"): {"results": [{"success": True, "order_id": OID}]}})
    t = cb(fake)
    assert t.submit(cb_order(cloid=cloid(91), tif="Alo", price=D("90000")))["status"] == "accepted"   # created, not yet indexed
    with pytest.raises(VenueUnknownError):
        t.lookup_order_by_cloid("coinbase_adv", "BTC-USD", cloid(91))                            # created: never "absent"
    n_lookups = len(fake.calls)
    assert t.cancel_by_cloid("coinbase_adv", "BTC-USD", cloid(91)) == {"status": "canceled"}
    assert [c.path for c in fake.calls[n_lookups:]] == ["/api/v3/brokerage/orders/batch_cancel"]    # straight to the cancel
    acct = {"accounts": [{"currency": "USD", "available_balance": {"value": "10"}, "hold": {"value": "1"}}]}
    with pytest.raises(MalformedVenueResponse):
        cb(FakeCB({**TIME, ("GET", "/api/v3/brokerage/accounts"): acct})).fetch_margin_snapshot()      # no has_next: not the end


def test_b2_coinbase_quote_in_the_gap_frame_is_refused_and_updates_never_repair():
    c, p = W.LiveVenueStateCache(), W.make_parser("coinbase_adv")
    tick = lambda n, kind, bid: j({"channel": "ticker", "timestamp": "2026-12-04T10:00:00Z", "sequence_num": n, "events": [
        {"type": kind, "tickers": [{"product_id": "BTC-USD", "best_bid": bid, "best_bid_quantity": "1", "best_ask": "97001",
                                    "best_ask_quantity": "1"}]}]})
    c.apply_frame("coinbase_adv", p.parse(tick(0, "snapshot", "97000"), NOW))
    assert c.apply_frame("coinbase_adv", p.parse(tick(5, "update", "96000"), NOW)) == ("connection",)
    assert c.get_fresh_quote("coinbase_adv", "BTC-USD", NOW) is None
    c.apply_frame("coinbase_adv", p.parse(tick(6, "update", "96500"), NOW))
    assert c.get_fresh_quote("coinbase_adv", "BTC-USD", NOW) is None                             # an update never repairs
    c.apply_frame("coinbase_adv", p.parse(tick(7, "snapshot", "96600"), NOW))
    assert c.get_fresh_quote("coinbase_adv", "BTC-USD", NOW).bid == D("96600")


def test_b3_coinbase_market_flatten_without_price_and_a_one_tick_stop_are_never_blocked():
    def create(call):
        fake.routes[("GET", f"/api/v3/brokerage/orders/historical/{OID}")] = {"order": {
            "order_id": OID, "client_order_id": call.body["client_order_id"], "status": "OPEN", "filled_size": "0"}}
        return {"success": True, "success_response": {"order_id": OID}}
    fake = FakeCB({**TIME, ("POST", "/api/v3/brokerage/orders"): create})
    t = cb(fake, armed=False)
    o = {k: v for k, v in cb_order(side="sell", reduce_only=True, market=True, cloid=cloid(92), qty=D("0.25")).items() if k != "price"}
    assert t.submit(o)["sent"] is True
    assert fake.to("/api/v3/brokerage/orders", "POST")[-1].body["order_configuration"] == {"market_market_ioc": {"base_size": "0.25"}}
    stop = t.place_stop_trigger(cb_order(kind="stop_loss", side="sell", reduce_only=True, trigger=D("0.01"), cloid=cloid(93),
                                         qty=D("1")))
    assert stop["sent"] is True
    assert fake.to("/api/v3/brokerage/orders", "POST")[-1].body["order_configuration"]["stop_limit_stop_limit_gtc"]["limit_price"] == "0.01"
    opening = {k: v for k, v in cb_order(market=True, cloid=cloid(94)).items() if k != "price"}
    assert "MARKET_ONLY_FOR_REDUCTIONS" in cb(fake).submit(opening)["reason"]


def test_b4_coinbase_missing_filled_size_or_hold_is_malformed_not_zero():
    with pytest.raises(MalformedVenueResponse):
        C.coinbase_order_answer({"status": "FILLED"})
    assert C.coinbase_order_answer({"status": "OPEN"})["filled_qty"] is None
    assert C.coinbase_order_answer({"status": "FILLED", "filled_size": "0.5"})["filled_qty"] == "0.5"
    acct = {"accounts": [{"currency": "USD", "available_balance": {"value": "10"}}], "has_next": False}
    with pytest.raises(MalformedVenueResponse):
        cb(FakeCB({**TIME, ("GET", "/api/v3/brokerage/accounts"): acct})).fetch_margin_snapshot()


def test_b5_bybit_reordered_delta_never_touches_the_book_and_prev_seq_never_rewinds():
    c, p = W.LiveVenueStateCache(), W.make_parser("bybit")
    c.apply_frame("bybit", p.parse(bybit_book("snapshot", 10, [["97000", "1"]], [["97001", "1"]]), NOW))
    c.apply_frame("bybit", p.parse(bybit_book("delta", 11, [["97000", "0"], ["96999", "2"]], []), NOW))
    c.apply_frame("bybit", p.parse(bybit_book("delta", 11, [["97000.5", "5"]], []), NOW))        # replayed: stale
    c.apply_frame("bybit", p.parse(bybit_book("delta", 12, [], [["97002", "1"]]), NOW))
    q = c.get_fresh_quote("bybit", "BTCUSDT", NOW)
    assert (q.bid, q.bid_sz) == (D("96999"), D("2"))                                             # the stale level never landed
    assert c.health_snapshot(NOW)["venues"]["bybit"]["out_of_order"] == 1
    c2 = W.LiveVenueStateCache()
    assert c2.detect_sequence_gap("okx", "p", 10) is False
    assert c2.detect_sequence_gap("okx", "p", 8, prev_seq=10) is False                           # backwards: stale
    assert c2.detect_sequence_gap("okx", "p", 11) is False                                       # the baseline stayed at 10


def test_b6_gap_marks_clear_on_reconnect_and_id_maps_are_bounded(monkeypatch):
    c, p = W.LiveVenueStateCache(), W.make_parser("bybit")
    c.apply_frame("bybit", p.parse(bybit_book("snapshot", 10, [["97000", "1"]], [["97001", "1"]]), NOW), conn="c9")
    c.apply_frame("bybit", p.parse(bybit_book("delta", 13, [], []), NOW), conn="c9")
    assert c.gapped_streams("bybit") == ("orderbook.1.BTCUSDT:perp",)
    c.reset_sequences("bybit", conn="c9")
    assert c.gapped_streams("bybit") == () and c.get_fresh_quote("bybit", "BTCUSDT", NOW) is None   # mark and pre-gap quote gone
    small = W.LiveVenueStateCache(max_orders=10)
    for i in range(100):
        for oid in (f"x{i}", f"y{i}"):                                                           # one order, two venue ids
            small.apply_order_event(W.LiveOrderEvent("bybit", "BTCUSDT", "open", NOW, cloid=cloid(2000 + i), venue_order_id=oid))
    assert len(small._orders) == 10 and len(small._oid_alias) <= 20
    monkeypatch.setattr(C, "COINBASE_MAX_ORDER_IDS", 3)
    t = cb(FakeCB(TIME))
    for i in range(6):
        t._remember_order_id(cloid(3000 + i), f"{i:08d}-0000-0000-0000-000000000000")
    assert list(t._order_ids) == [cloid(3003), cloid(3004), cloid(3005)]


def test_b7_bybit_auth_text_and_coinbase_bearer_tokens_are_scrubbed():
    f = W.make_parser("bybit").parse(j({"op": "auth", "success": False, "ret_msg": "apikey AKIA-secret-1 invalid"}), NOW)
    assert f.control == "error:auth" and "AKIA" not in f.control
    tok = "eyJhbGciOiJFUzI1NiJ9.eyJzdWIiOiJrZXkifQ.c2lnbmF0dXJlLWJ5dGVz"
    fake = FakeCB({**TIME, ("POST", "/api/v3/brokerage/orders"): (401, {"error": tok, "message": f"bad token {tok}"})})
    t = cb(fake, creds=None, jwt_signer=lambda *a: tok)
    r = t.submit(cb_order(cloid=cloid(95)))
    assert r["sent"] is True and tok[:20] not in r["reason"]
    assert tok not in str(t._refusal("/x", 401, tok, f"echo {tok}"))
    t2 = cb(FakeCB({**TIME, ("GET", "/api/v3/brokerage/orders/historical/batch"): {"orders": [], "has_next": False}}))
    t2.lookup_order_by_cloid("coinbase_adv", "BTC-USD", cloid(96))
    issued = t2._tokens[-1]
    assert issued.count(".") == 2 and issued not in str(t2._refusal("/x", 400, "c", f"echo {issued}"))
