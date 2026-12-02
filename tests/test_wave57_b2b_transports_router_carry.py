"""Wave 57 Batch B2B (lane-b): offline proof tests for all 8 verified P1/P2 defects.

Covers:
  1. Deribit tiered tick grid (0.0001 < 0.005, 0.0005 >= 0.005) in DeribitOptionsRail + DeribitV2SignedTransport
  2. CexSignedTransport clock fallback on reduce_only, place_stop_trigger, cancel_by_cloid, and post-submit/cancel lookup
  3. HLUniversalRouter / CexMultiVenueExecutor: SPOT UNKNOWN no phantom stop / no blind SPOT SELL; PERP + late-stop preserved
  4. carry_exec BinanceSpot RateTracker: CLOSE/reduce_only/HEDGE/UNWIND bypass local caps; 429/418 still throttle
  5. carry_exec HlPerp._leg(): decimal.localcontext() isolation against ccxt precision mutations
  6. carry_exec StateLock.beat(): unique per-pid/tid temp name + fsutil.replace_retry resilience
  7. StrictMainnetHttpClient: HTTP DELETE permitted with full allowlist/HTTPS/allow_network/redaction invariants
  8. Trailing-newline regex rejection in all 3 Wave 51-2 rails + Mt5SymbolSpec.contract_size / mt5_spec_from_symbol_info
"""
from __future__ import annotations

import decimal
import json
import os
import socket
import threading
import urllib.parse
from datetime import date
from decimal import Decimal as D
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlsplit

import pytest

from apex import fsutil
from apex.carry_exec import binance_spot as B
from apex.carry_exec import engine as E
from apex.carry_exec import executor as X
from apex.carry_exec import gate as carry_gate
from apex.carry_exec import hl_perp as HLP
from apex.live import cex_multi_venue_exec as cx
from apex.live import cex_signed_transports as C
from apex.live import deribit_mt5_pred_transports as T
from apex.live import deribit_options_exec as drb
from apex.live import hl_universal_router as hl
from apex.live import mainnet_http_and_probe as P
from apex.live import mt5_gold_fx_exec as mt5
from apex.live import prediction_markets_exec as pm

NOW = 1_800_000_000_000
EXPIRY = date(2027, 3, 26)
CYCLE = "2027-01-15T08"
KEY = "w57-test-api-key-0001"
SECRET = "w57-test-api-secret-not-real-0001"
PASSPHRASE = "w57-test-passphrase-01"


@pytest.fixture(autouse=True)
def _block_real_network(monkeypatch):
    def refuse(*_a, **_k):
        raise AssertionError("real socket call in offline Wave 57 test")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)


# ================================================================================================ 1. Deribit tiered tick grid
class _FakeDeribitHttp:
    def __init__(self):
        self.orders = []

    def __call__(self, req):
        doc = json.loads(req.body.decode("utf-8"), parse_float=D)
        rid, method, params = doc["id"], doc["method"], doc["params"]
        if method == "public/auth":
            return 200, T.dumps_exact({"jsonrpc": "2.0", "id": rid, "result": {"access_token": "tok-w57-test-1234", "expires_in": 900}})
        if method == "private/get_order_state_by_label":
            hits = [o for o in self.orders if o["label"] == params["label"] and o["instrument_name"].startswith(params["currency"])]
            return 200, T.dumps_exact({"jsonrpc": "2.0", "id": rid, "result": hits})
        if method == "private/get_position":
            net = sum((o["filled_amount"] if o["direction"] == "buy" else -o["filled_amount"]
                       for o in self.orders if o["instrument_name"] == params["instrument_name"]), D(0))
            direction = "buy" if net > 0 else "sell" if net < 0 else "zero"
            return 200, T.dumps_exact({"jsonrpc": "2.0", "id": rid,
                                       "result": {"instrument_name": params["instrument_name"], "size": net, "direction": direction}})
        assert method in ("private/buy", "private/sell")
        order = {"order_id": f"drb-{len(self.orders) + 1}", "label": params["label"], "instrument_name": params["instrument_name"],
                 "direction": "buy" if method == "private/buy" else "sell", "order_state": "filled", "amount": params["amount"],
                 "filled_amount": params["amount"], "price": params.get("price", "market_price"), "reduce_only": params["reduce_only"],
                 "post_only": False}
        self.orders.append(order)
        return 200, T.dumps_exact({"jsonrpc": "2.0", "id": rid, "result": {"order": order, "trades": []}})


def test_1_deribit_rail_and_transport_tiered_tick_grid_alignment(tmp_path):
    http = _FakeDeribitHttp()
    transport = T.DeribitV2SignedTransport(client_id="drb-id-w57", client_secret="drb-sec-w57", http=http, allow_network=True,
                                           env={"APEX_DERIBIT_TRANSPORT_ARMED": "1"})
    rail = drb.DeribitOptionsRail(tmp_path / "drb.json", transport=transport, env={drb.FLAG_ENV: "1"},
                                  proof_gate_passed=True, now_ms=lambda: NOW, max_structure_loss_usd="5000")
    put85 = drb.OptionLeg("BTC", EXPIRY, "85000", "P")
    put90 = drb.OptionLeg("BTC", EXPIRY, "90000", "P")

    # Opening BUY below 0.005 uses 0.0001 tick; at/above 0.005 uses 0.0005 tick (rounds DOWN conservatively).
    r_low = rail.submit(drb.OptionOrder(leg=put85, side="BUY", amount="0.5", cycle=CYCLE, tag="low", limit_price="0.00493",
                                        mark_price="0.0049", mark_iv="0.6", underlying_price_usd="90000", quote_recv_ms=NOW - 100))
    assert r_low.status == drb.ACCEPTED and r_low.payload["price"] == D("0.0049")

    r_hi = rail.submit(drb.OptionOrder(leg=put85, side="BUY", amount="0.5", cycle=CYCLE, tag="hi", limit_price="0.0053",
                                       mark_price="0.0050", mark_iv="0.6", underlying_price_usd="90000", quote_recv_ms=NOW - 100))
    assert r_hi.status == drb.ACCEPTED and r_hi.payload["price"] == D("0.0050")

    # Opening SELL with filled wing at >= 0.005 rounds UP onto 0.0005 tick (never rejected PRICE_OFF_TICK).
    r_sell = rail.submit(drb.OptionOrder(leg=put90, side="SELL", amount="0.5", cycle=CYCLE, tag="sh", limit_price="0.0101",
                                         mark_price="0.0105", mark_iv="0.6", underlying_price_usd="90000", quote_recv_ms=NOW - 100,
                                         wing=put85, defined_risk_wing_id=r_hi.cloid))
    assert r_sell.status == drb.ACCEPTED and r_sell.payload["price"] == D("0.0105")

    # Reduce-only BUY (toward fill = UP) crosses 0.005 cleanly and snaps to 0.0005 grid.
    r_red_buy = rail.submit(drb.OptionOrder(leg=put90, side="BUY", amount="0.5", cycle=CYCLE, tag="rb", limit_price="0.00501",
                                            reduce_only=True))
    assert r_red_buy.status == drb.ACCEPTED and r_red_buy.payload["price"] == D("0.0055")

    r_red_cross = rail.submit(drb.OptionOrder(leg=put90, side="BUY", amount="0.5", cycle=CYCLE, tag="rc", limit_price="0.00491",
                                              reduce_only=True))
    assert r_red_cross.status == drb.ACCEPTED and r_red_cross.payload["price"] == D("0.0050")

    # Reduce-only SELL (toward fill = DOWN) above 0.005 snaps to 0.0005 grid.
    r_red_sell = rail.submit(drb.OptionOrder(leg=put85, side="SELL", amount="0.5", cycle=CYCLE, tag="rs", limit_price="0.0104",
                                             reduce_only=True))
    assert r_red_sell.status == drb.ACCEPTED and r_red_sell.payload["price"] == D("0.0100")

    # Grid parity across BTC and ETH around the 0.005 boundary.
    for cur in ("BTC", "ETH"):
        rspec = drb.DEFAULT_CURRENCIES[cur]
        tspec = T.DERIBIT_OPTION_SPECS[cur]
        for raw in ("0.0001", "0.00489", "0.00491", "0.0050", "0.00501", "0.00525", "0.00549", "0.01001", "0.0103", "0.1234"):
            p = D(raw)
            lo = drb.round_option_price(p, rspec, down=True)
            hi = drb.round_option_price(p, rspec, down=False)
            assert T.deribit_price_on_grid(lo, tspec) and T.deribit_price_on_grid(hi, tspec)
            assert lo == T.round_deribit_option_price(p, side="BUY", currency=cur)
            assert hi == T.round_deribit_option_price(p, side="SELL", currency=cur)


# ================================================================================================ 2. CEX clock fallback
class _FakeCexHttp:
    def __init__(self, routes):
        self.routes = dict(routes)
        self.calls = []

    def __call__(self, method, url, headers, body):
        u = urlsplit(url)
        call = SimpleNamespace(method=method, path=u.path, query=u.query, params=dict(parse_qsl(u.query)),
                               headers=dict(headers), body=body)
        self.calls.append(call)
        ans = self.routes[(method, u.path)]
        ans = ans(call) if callable(ans) else ans
        status, obj = ans if isinstance(ans, tuple) else (200, ans)
        return status, obj if isinstance(obj, str) else json.dumps(obj)


BIN_INST = [C.CexInstrument("binance", "BTCUSDT", "perp", D("0.1"), D("0.001"), D("0.001"), D("100"))]
BYB_INST = [C.CexInstrument("bybit", "BTCUSDT", "perp", D("0.1"), D("0.001"), D("0.001"), D("5"))]
OKX_INST = [C.CexInstrument("okx", "BTC-USDT-SWAP", "perp", D("0.1"), D("0.01"), D("0.01"), ct_val=D("0.01"))]


def _cloid(n: int) -> str:
    return f"ax{n:030x}"


def _order(venue: str, symbol: str, cloid: str, *, reduce_only: bool = False, kind: str = "order", side: str = "buy"):
    if kind == "stop_loss":
        return {"kind": "stop_loss", "venue": venue, "symbol": symbol, "market_type": "perp", "side": "sell", "qty": D("0.01"),
                "trigger": D("95000"), "cloid": cloid, "reduce_only": True, "tpsl": "sl", "is_market": True}
    return {"kind": "order", "venue": venue, "symbol": symbol, "market_type": "perp", "side": side, "qty": D("0.01"),
            "price": D("97000"), "cloid": cloid, "reduce_only": reduce_only, "tif": "Ioc"}


@pytest.mark.parametrize("time_resp,expect_ts", [
    ((503, "Service Unavailable"), NOW),
    ((200, {"serverTime": NOW + 1_100}), NOW + 1_100),
    ((200, {"serverTime": NOW - 1_100}), NOW - 1_100),
])
def test_2_binance_clock_outage_and_skew_block_openings_never_reduce_stop_cancel(time_resp, expect_ts):
    fake = _FakeCexHttp({
        ("GET", "/fapi/v1/time"): time_resp,
        ("POST", "/fapi/v1/order"): {"status": "FILLED", "executedQty": "0.01"},
        ("POST", "/fapi/v1/algoOrder"): {"algoId": 1, "algoStatus": "NEW"},
        ("DELETE", "/fapi/v1/order"): {"status": "CANCELED"},
        ("DELETE", "/fapi/v1/algoOrder"): {"algoId": 1, "code": "200"},
    })
    t = C.BinanceSignedTransport(BIN_INST, creds=C.CexCredentials("binance", KEY, SECRET), http_request=fake,
                                 allow_network=True, armed=True, clock_ms=lambda: NOW, sleep_ms=lambda ms: None)

    # Opening MUST remain strictly blocked.
    opened = t.submit(_order("binance", "BTCUSDT", _cloid(1), reduce_only=False))
    assert opened["status"] == "rejected" and opened["sent"] is False and "CLOCK_UNVERIFIED" in opened["reason"]
    assert all(c.path == "/fapi/v1/time" for c in fake.calls)

    # reduce_only submit MUST succeed.
    red = t.submit(_order("binance", "BTCUSDT", _cloid(2), reduce_only=True, side="sell"))
    assert red["status"] == "filled" and red["sent"] is True
    post_order = [c for c in fake.calls if c.path == "/fapi/v1/order" and c.method == "POST"][-1]
    assert int(post_order.params["timestamp"]) == expect_ts

    # place_stop_trigger MUST succeed.
    stop = t.place_stop_trigger(_order("binance", "BTCUSDT", _cloid(3), kind="stop_loss"))
    assert stop["status"] == "open" and stop["sent"] is True

    # cancel_by_cloid MUST succeed.
    canceled = t.cancel_by_cloid("binance", "BTCUSDT", _cloid(3))
    assert canceled == {"status": "canceled"}

    # Fallback thread-local state cleaned up: a subsequent opening is STILL strictly blocked.
    opened2 = t.submit(_order("binance", "BTCUSDT", _cloid(4), reduce_only=False))
    assert opened2["status"] == "rejected" and opened2["sent"] is False and "CLOCK_UNVERIFIED" in opened2["reason"]


def test_2_prior_measured_offset_reused_when_time_endpoint_goes_503_across_bybit_and_okx():
    now = [NOW]
    byb_routes = {
        ("GET", "/v5/market/time"): {"retCode": 0, "result": {"timeNano": str((NOW + 350) * 1_000_000)}},
        ("POST", "/v5/order/create"): {"retCode": 0, "result": {"orderId": "1"}},
        ("GET", "/v5/order/realtime"): {"retCode": 0, "result": {"list": [{"orderLinkId": _cloid(10), "orderStatus": "Filled", "cumExecQty": "0.01"}]}},
        ("POST", "/v5/order/cancel"): {"retCode": 0, "result": {"orderLinkId": _cloid(10)}},
    }
    fb = _FakeCexHttp(byb_routes)
    tb = C.BybitV5SignedTransport(BYB_INST, creds=C.CexCredentials("bybit", KEY, SECRET), http_request=fb,
                                  allow_network=True, armed=True, clock_ms=lambda: now[0], sleep_ms=lambda ms: None)
    assert tb.sync_server_time("perp") == 350
    now[0] += 400_000                                                    # expire cached time sync
    fb.routes[("GET", "/v5/market/time")] = (503, "Service Unavailable")  # /time goes 503
    assert tb.submit(_order("bybit", "BTCUSDT", _cloid(9), reduce_only=False))["sent"] is False
    red = tb.submit(_order("bybit", "BTCUSDT", _cloid(10), reduce_only=True, side="sell"))
    assert red["status"] == "filled"
    create_call = [c for c in fb.calls if c.path == "/v5/order/create"][-1]
    assert int(create_call.headers["X-BAPI-TIMESTAMP"]) == now[0] + 350
    assert tb.cancel_by_cloid("bybit", "BTCUSDT", _cloid(10)) == {"status": "canceled"}

    # OKX: 1100ms skew + /time 503 on stop + cancel_by_cloid (including _algo lookup inside _cancel_one)
    okx_routes = {
        ("GET", "/api/v5/public/time"): {"code": "0", "data": [{"ts": str(NOW + 1_100)}]},
        ("POST", "/api/v5/trade/order-algo"): {"code": "0", "data": [{"algoId": "77", "sCode": "0"}]},
        ("GET", "/api/v5/trade/order-algo"): {"code": "0", "data": [{"algoId": "77", "algoClOrdId": _cloid(11), "state": "live"}]},
        ("POST", "/api/v5/trade/cancel-algos"): {"code": "0", "data": [{"algoId": "77", "sCode": "0"}]},
    }
    fo = _FakeCexHttp(okx_routes)
    to = C.OkxV5SignedTransport(OKX_INST, creds=C.CexCredentials("okx", KEY, SECRET, PASSPHRASE), http_request=fo,
                                allow_network=True, armed=True, clock_ms=lambda: NOW, sleep_ms=lambda ms: None)
    assert to.submit(_order("okx", "BTC-USDT-SWAP", _cloid(12), reduce_only=False))["sent"] is False
    stop = to.place_stop_trigger(_order("okx", "BTC-USDT-SWAP", _cloid(11), kind="stop_loss"))
    assert stop["status"] == "open"
    fo.routes[("GET", "/api/v5/public/time")] = (503, "down")
    assert to.cancel_by_cloid("okx", "BTC-USDT-SWAP", _cloid(11)) == {"status": "canceled"}
    cancel_call = [c for c in fo.calls if c.path == "/api/v5/trade/cancel-algos"][-1]
    assert cancel_call.headers["OK-ACCESS-TIMESTAMP"] == C.okx_iso_timestamp(NOW + 1_100)


def test_2_large_skew_updates_last_skew_and_evicts_absurd_values():
    fake = _FakeCexHttp({
        ("GET", "/fapi/v1/time"): {"serverTime": NOW + 4_000},
        ("POST", "/fapi/v1/order"): {"status": "FILLED", "executedQty": "0.01"},
        ("POST", "/fapi/v1/algoOrder"): {"algoId": 1, "algoStatus": "NEW"},
        ("DELETE", "/fapi/v1/order"): {"status": "CANCELED"},
    })
    t = C.BinanceSignedTransport(BIN_INST, creds=C.CexCredentials("binance", KEY, SECRET), http_request=fake,
                                 allow_network=True, armed=True, clock_ms=lambda: NOW, sleep_ms=lambda ms: None)

    # First read measures +4000ms skew (still refuses openings, records +4000).
    with pytest.raises(C.ClockSkewError):
        t.sync_server_time("perp")
    assert t._last_skew[t._clock_key("perp")] == 4_000

    # Clock then drifts to -6000ms (exceeds recvWindow=5000ms, within MAX_FALLBACK_SKEW_MS): must REPLACE +4000, not keep stale +4000!
    fake.routes[("GET", "/fapi/v1/time")] = {"serverTime": NOW - 6_000}
    opened = t.submit(_order("binance", "BTCUSDT", _cloid(20), reduce_only=False))
    assert opened["status"] == "rejected" and opened["sent"] is False
    assert t._last_skew[t._clock_key("perp")] == -6_000

    red = t.submit(_order("binance", "BTCUSDT", _cloid(21), reduce_only=True, side="sell"))
    assert red["status"] == "filled"
    post_order = [c for c in fake.calls if c.path == "/fapi/v1/order" and c.method == "POST"][-1]
    assert int(post_order.params["timestamp"]) == NOW - 6_000

    stop = t.place_stop_trigger(_order("binance", "BTCUSDT", _cloid(22), kind="stop_loss"))
    assert stop["status"] == "open"
    post_algo = [c for c in fake.calls if c.path == "/fapi/v1/algoOrder" and c.method == "POST"][-1]
    assert int(post_algo.params["timestamp"]) == NOW - 6_000

    assert t.cancel_by_cloid("binance", "BTCUSDT", _cloid(21)) == {"status": "canceled"}
    del_order = [c for c in fake.calls if c.path == "/fapi/v1/order" and c.method == "DELETE"][-1]
    assert int(del_order.params["timestamp"]) == NOW - 6_000

    # Absurd /time reading (> MAX_FALLBACK_SKEW_MS) must evict stale _last_skew and fall back to 0 offset.
    fake.routes[("GET", "/fapi/v1/time")] = {"serverTime": NOW + C.MAX_FALLBACK_SKEW_MS + 10_000}
    red2 = t.submit(_order("binance", "BTCUSDT", _cloid(23), reduce_only=True, side="sell"))
    assert red2["status"] == "filled"
    assert t._clock_key("perp") not in t._last_skew
    post_order2 = [c for c in fake.calls if c.path == "/fapi/v1/order" and c.method == "POST"][-1]
    assert int(post_order2.params["timestamp"]) == NOW


def test_2_lookup_order_by_cloid_fallback_for_submitted_and_canceled_cloids_only(tmp_path):
    fake = _FakeCexHttp({
        ("GET", "/fapi/v1/time"): {"serverTime": NOW + 1_100},
        ("POST", "/fapi/v1/order"): {"status": "FILLED", "executedQty": "0.01"},
        ("GET", "/fapi/v1/order"): {"status": "CANCELED", "executedQty": "0"},
        ("DELETE", "/fapi/v1/order"): {"status": "CANCELED"},
    })
    t = C.BinanceSignedTransport(BIN_INST, creds=C.CexCredentials("binance", KEY, SECRET), http_request=fake,
                                 allow_network=True, armed=True, clock_ms=lambda: NOW, sleep_ms=lambda ms: None)

    # Unsent cloid MUST still fail pre-wire under +1100ms skew (and under /time 503).
    with pytest.raises(C.ClockSkewError):
        t.lookup_order_by_cloid("binance", "BTCUSDT", _cloid(99))
    assert not [c for c in fake.calls if c.path == "/fapi/v1/order"]

    # Submitted cloid (in self._cloids) succeeds under +1100ms skew AND when /time goes 503.
    assert t.submit(_order("binance", "BTCUSDT", _cloid(30), reduce_only=True, side="sell"))["status"] == "filled"
    ans1 = t.lookup_order_by_cloid("binance", "BTCUSDT", _cloid(30))
    assert ans1 is not None and ans1["status"] == "canceled"
    get1 = [c for c in fake.calls if c.path == "/fapi/v1/order" and c.method == "GET"][-1]
    assert int(get1.params["timestamp"]) == NOW + 1_100

    # Pre-restart cloid never submitted in this process: cancel_by_cloid records it in _canceled_cloids,
    # so the post-cancel lookup succeeds under both +1100ms skew and /time 503!
    fake.routes[("GET", "/fapi/v1/time")] = (503, "Service Unavailable")
    with pytest.raises(C.VenueUnknownError):
        t.lookup_order_by_cloid("binance", "BTCUSDT", _cloid(88))         # still blocked before cancel
    assert t.cancel_by_cloid("binance", "BTCUSDT", _cloid(88)) == {"status": "canceled"}
    ans2 = t.lookup_order_by_cloid("binance", "BTCUSDT", _cloid(88))
    assert ans2 is not None and ans2["status"] == "canceled"
    get2 = [c for c in fake.calls if c.path == "/fapi/v1/order" and c.method == "GET"][-1]
    assert int(get2.params["timestamp"]) == NOW + 1_100

    # End-to-end DualGateRail._cancel() under /time 503 confirms gone=True instead of CANCEL_FAILED!
    rail = cx.CexMultiVenueExecutor({"carry_x": _policy()}, tmp_path / "c2.jsonl", universe={"binance": {"BTCUSDT"}},
                                    transport=C.CexRoutingTransport([t]), armed=True, clock=lambda: NOW)
    gone, st, filled = rail._cancel("binance", "BTCUSDT", _cloid(87))
    assert gone is True and st == hl.REJECTED and filled == D("0")


# ================================================================================================ 3. Router SPOT safety + PERP/late-stop preserved
class _RouterVenue:
    def __init__(self, *, submit_fn=None, lookup_fn=None):
        self.submit_fn = submit_fn
        self.lookup_fn = lookup_fn
        self.sent = []
        self.cancels = []
        self.known = {}

    def lookup_order_by_cloid(self, venue, symbol, cloid):
        if self.lookup_fn is not None:
            return self.lookup_fn(venue, symbol, cloid, self.known)
        return self.known.get(cloid)

    def submit(self, order):
        self.sent.append(dict(order))
        if self.submit_fn is not None:
            ans = self.submit_fn(order)
            if ans is not None:
                self.known[order["cloid"]] = ans
                return ans
        ans = {"status": "resting", "filled_qty": "0"} if order["kind"] == "stop_loss" else {"status": "filled", "filled_qty": str(order["qty"])}
        self.known[order["cloid"]] = ans
        return ans

    def cancel_by_cloid(self, venue, symbol, cloid):
        self.cancels.append(cloid)
        if cloid in self.known:
            self.known[cloid] = {**self.known[cloid], "status": "canceled"}
        return {"status": "canceled"}


def _policy(sid="carry_x"):
    return hl.StrategyPolicy(sid, "carry", frozenset({"hyperliquid", "binance"}), D("5000"), D("3"),
                             proof_gate_passed=True, dsr=D("0.95"), pbo=D("0.20"), forward_record_verified=True)


def test_3_spot_unknown_no_phantom_stop_no_blind_sell_and_perp_late_stop_preserved(tmp_path):
    pols = {"carry_x": _policy()}

    def timeout_open(order):
        if order["kind"] == "order" and not order["reduce_only"]:
            raise TimeoutError("POST timed out")

    def mk_pair(sub, cv):
        hv = _RouterVenue()
        h = hl.HLUniversalRouter(pols, tmp_path / f"hl_{sub}.jsonl", universe={"hyperliquid": {"BTC"}}, transport=hv, armed=True, clock=lambda: NOW)
        e = cx.CexMultiVenueExecutor(pols, tmp_path / f"cex_{sub}.jsonl", universe={"binance": {"BTCUSDT"}}, transport=cv, armed=True,
                                     hl_router=h, clock=lambda: NOW)
        h.set_margin("hyperliquid", hl.MarginSnapshot(D("10000"), D("1000"), NOW))
        e.set_margin("binance", hl.MarginSnapshot(D("10000"), D("1000"), NOW))
        return hv, h, e

    leg1 = hl.HLUniversalOrderIntent(strategy_id="carry_x", symbol="BTC", side="sell", qty=D("0.01"), price=D("99950"),
                                     nonce_bucket="n1", leverage=D("2"), stop_loss_trigger=D("110000"), bid=D("99990"),
                                     ask=D("100010"), quote_recv_ms=NOW - 100)
    leg2_spot = cx.CexOrderIntent(venue="binance", strategy_id="carry_x", symbol="BTCUSDT", side="buy", qty=D("0.01"), price=D("100050"),
                                  nonce_bucket="n1", market_type="spot", stop_loss_trigger=D("80000"), bid=D("99990"),
                                  ask=D("100010"), quote_recv_ms=NOW - 100)

    # 3a. SPOT timeout with lookup=None: stays UNKNOWN, margin stays reserved, ZERO phantom SPOT STOP_LOSS,
    # ZERO blind SPOT SELL, HL leg1 is flattened, pair reports LEG2_FAILED_FLATTEN_INCOMPLETE + SPOT_FILL_UNCONFIRMED.
    cv_none = _RouterVenue(submit_fn=timeout_open)
    _, _, e_none = mk_pair("none", cv_none)
    res_none = e_none.execute_paired_legs(leg1, leg2_spot)
    assert res_none.status == cx.LEG2_FAILED_INCOMPLETE
    assert res_none.leg2.status == hl.UNKNOWN and res_none.leg2.filled_qty is None and res_none.leg2.stop_cloid == ""
    assert "SPOT_FILL_UNCONFIRMED" in res_none.reasons
    assert [o for o in cv_none.sent if o["kind"] == "stop_loss"] == []     # ZERO phantom SPOT stop-loss
    assert [o for o in cv_none.sent if o["side"] == "sell"] == []          # ZERO blind SPOT SELL unwind
    assert res_none.leg2.cloid in cv_none.cancels                          # canceled/queried before skipping stop
    assert res_none.leg2.cloid in e_none._reservations.get("binance", {})  # margin reservation preserved!
    assert [(c.venue, c.side, c.risk_reducing) for c in res_none.compensation] == [("hyperliquid", "buy", True)]
    assert e_none.execute(leg2_spot).status == hl.DUPLICATE_SUPPRESSED

    # 3b. SPOT timeout with lookup RAISING ConnectionError: STILL zero phantom SPOT stop, zero blind SPOT SELL,
    # HL leg1 flattened, pair reports LEG2_FAILED_FLATTEN_INCOMPLETE + CANCEL_FAILED:entry + SPOT_FILL_UNCONFIRMED.
    cv_err = _RouterVenue(submit_fn=timeout_open,
                          lookup_fn=lambda v, s, c, k: (_ for _ in ()).throw(ConnectionError("lookup down")) if cv_err.sent else None)
    _, _, e_err = mk_pair("err", cv_err)
    res_err = e_err.execute_paired_legs(leg1, leg2_spot)
    assert res_err.status == cx.LEG2_FAILED_INCOMPLETE
    assert res_err.leg2.status == hl.UNKNOWN and res_err.leg2.stop_cloid == ""
    assert "SPOT_FILL_UNCONFIRMED" in res_err.reasons and "CANCEL_FAILED:entry" in res_err.reasons
    assert [o for o in cv_err.sent if o["kind"] == "stop_loss"] == []
    assert [o for o in cv_err.sent if o["side"] == "sell"] == []
    assert [(c.venue, c.side, c.risk_reducing) for c in res_err.compensation] == [("hyperliquid", "buy", True)]

    # 3b2. SPOT venue returns {"status": "filled"} WITHOUT filled_qty: unwind cancels stop, sends ZERO blind SPOT SELL,
    # flattens HL leg1, reports LEG2_FAILED_FLATTEN_INCOMPLETE + SPOT_FILL_UNCONFIRMED.
    cv_nosz = _RouterVenue(submit_fn=lambda o: {"status": "filled"} if o["kind"] == "order" and not o["reduce_only"] else None)
    _, _, e_nosz = mk_pair("nosz", cv_nosz)
    res_nosz = e_nosz.execute_paired_legs(leg1, leg2_spot)
    assert res_nosz.status == cx.LEG2_FAILED_INCOMPLETE and "SPOT_FILL_UNCONFIRMED" in res_nosz.reasons
    assert res_nosz.leg2.stop_cloid in cv_nosz.cancels
    assert [o for o in cv_nosz.sent if o["kind"] == "order" and o["side"] == "sell"] == []
    assert [(c.venue, c.side, c.risk_reducing) for c in res_nosz.compensation] == [("hyperliquid", "buy", True)]

    # 3c. SPOT timeout where _cancel confirms a positive partial fill (0.004): _protect places SPOT stop sized ONLY to 0.004,
    # and execute_paired_legs trims HL leg1 by 0.006 -> PAIRED_TRIMMED.
    def confirm_partial_on_cancel(v, s, c, k):
        if c in cv_part.cancels:
            return {"status": "canceled", "filled_qty": "0.004"}
        return k.get(c)

    cv_part = _RouterVenue(submit_fn=timeout_open, lookup_fn=confirm_partial_on_cancel)
    _, _, e_part = mk_pair("part", cv_part)
    res_part = e_part.execute_paired_legs(leg1, leg2_spot)
    assert res_part.status == cx.PAIRED_TRIMMED
    assert res_part.leg2.status == hl.PARTIAL and res_part.leg2.filled_qty == D("0.004") and res_part.leg2.stop_cloid != ""
    stops = [o for o in cv_part.sent if o["kind"] == "stop_loss"]
    assert len(stops) == 1 and stops[0]["qty"] == D("0.004")
    assert len(res_part.compensation) == 1 and res_part.compensation[0].venue == "hyperliquid" and res_part.compensation[0].qty == D("0.006")

    # 3d. Direct unwind() on SPOT: unconfirmed fill -> cancels stop, appends SPOT_FILL_UNCONFIRMED, ZERO SPOT SELL;
    # confirmed partial fill -> sells ONLY confirmed fill.
    u_none = _RouterVenue()
    u_rail = cx.CexMultiVenueExecutor(pols, tmp_path / "u_none.jsonl", universe={"binance": {"BTCUSDT"}}, transport=u_none,
                                      armed=True, clock=lambda: NOW)
    unk = hl.RailExecResult(hl.UNKNOWN, "binance", "carry_x", "BTCUSDT", "buy", D("0.01"), "ax" + "1" * 30, stop_cloid="ax" + "2" * 30)
    flat, probs = u_rail.unwind(leg2_spot, unk, "manual")
    assert flat == () and probs == ("SPOT_FILL_UNCONFIRMED",) and u_none.sent == []
    assert u_none.cancels == ["ax" + "1" * 30, "ax" + "2" * 30]

    u_conf = _RouterVenue(lookup_fn=lambda v, s, c, k: {"status": "canceled", "filled_qty": "0.004"} if c == "ax" + "1" * 30 else k.get(c))
    u_rail2 = cx.CexMultiVenueExecutor(pols, tmp_path / "u_conf.jsonl", universe={"binance": {"BTCUSDT"}}, transport=u_conf,
                                       armed=True, clock=lambda: NOW)
    flat2, probs2 = u_rail2.unwind(leg2_spot, unk, "manual")
    assert probs2 == () and len(flat2) == 1 and flat2[0].qty == D("0.004") and flat2[0].side == "sell"

    # 3e. PERP (HL and CEX perp) invariants strictly preserved: timeout + lookup=None keeps UNKNOWN,
    # margin reserved, places reduceOnly=True stop-loss, and unwinds PERP with reduce_only=True.
    cv_perp = _RouterVenue(submit_fn=timeout_open)
    _, _, e_perp = mk_pair("perp", cv_perp)
    leg2_perp = cx.CexOrderIntent(venue="binance", strategy_id="carry_x", symbol="BTCUSDT", side="buy", qty=D("0.01"), price=D("100050"),
                                  nonce_bucket="n1", market_type="perp", leverage=D("2"), stop_loss_trigger=D("80000"), bid=D("99990"),
                                  ask=D("100010"), quote_recv_ms=NOW - 100)
    res_perp = e_perp.execute_paired_legs(leg1, leg2_perp)
    assert res_perp.status == cx.LEG2_FAILED and res_perp.leg2.status == hl.UNKNOWN and res_perp.leg2.stop_cloid != ""
    assert res_perp.leg2.cloid in e_perp._reservations.get("binance", {})
    assert len([o for o in cv_perp.sent if o["kind"] == "stop_loss" and o["reduce_only"]]) == 1
    assert [(c.venue, c.side, c.risk_reducing) for c in res_perp.compensation] == [("binance", "sell", True), ("hyperliquid", "buy", True)]

    # 3f. Late-arriving stop safety preserved (PR #455): stop timeout + lookup=None stays STOP_UNKNOWN and cancels the orphan stop.
    class _LateStop(_RouterVenue):
        late = None

        def submit(self, order):
            if order["kind"] == "stop_loss":
                self.sent.append(dict(order))
                self.late = order["cloid"]
                raise TimeoutError("stop timed out")
            return super().submit(order)

        def cancel_by_cloid(self, venue, symbol, cloid):
            if cloid == self.late:
                self.cancels.append(cloid)
                self.known[cloid] = {"status": "resting", "filled_qty": "0"}
                raise ConnectionError("cancel lost")
            return super().cancel_by_cloid(venue, symbol, cloid)

    r_late = hl.HLUniversalRouter(pols, tmp_path / "hl_late.jsonl", universe={"hyperliquid": {"BTC"}}, transport=_LateStop(),
                                  armed=True, clock=lambda: NOW)
    r_late.set_margin("hyperliquid", hl.MarginSnapshot(D("10000"), D("1000"), NOW))
    res_late = r_late.execute(hl.HLUniversalOrderIntent(strategy_id="carry_x", symbol="BTC", side="buy", qty=D("0.01"), price=D("100050"),
                                                        nonce_bucket="n3", leverage=D("2"), stop_loss_trigger=D("90000"), bid=D("99990"),
                                                        ask=D("100010"), quote_recv_ms=NOW - 100))
    assert res_late.status == hl.STOP_FAILED_UNWIND_INCOMPLETE
    assert "STOP_UNKNOWN" in res_late.reasons and "CANCEL_FAILED:stop" in res_late.reasons


# ================================================================================================ 4. carry_exec BinanceSpot rate limits
class _FakeWsSock:
    def __init__(self, rate_limits):
        self.rate_limits = rate_limits
        self.sent = []
        self.frames = []

    def send(self, raw):
        req = json.loads(raw)
        self.sent.append(req)
        cloid = req["params"]["newClientOrderId"]
        self.frames.append(json.dumps({
            "id": req["id"], "status": 200, "rateLimits": self.rate_limits,
            "result": {"symbol": "ZROUSDT", "orderId": 1, "clientOrderId": cloid, "status": "FILLED",
                       "executedQty": "10", "cummulativeQuoteQty": "40", "fills": [{"qty": "10", "commission": "0", "commissionAsset": "USDT"}]},
        }))

    def recv(self, timeout=None):
        return self.frames.pop(0)

    def close(self):
        pass


def test_4_carry_exec_binance_close_and_reductions_bypass_local_rate_caps():
    assert carry_gate.LIVE_ORDER_CAPABLE is False                         # gate.py strictly untouched
    r = B.RateTracker()
    r.set_limits([{"rateLimitType": "REQUEST_WEIGHT", "interval": "MINUTE", "intervalNum": 1, "limit": 100},
                  {"rateLimitType": "ORDERS", "interval": "SECOND", "intervalNum": 10, "limit": 10}])
    r.update({"x-mbx-used-weight-1m": "98", "x-mbx-order-count-10s": "10"}, 200, NOW)
    assert r.allows(1, True, False, NOW) is not None                      # openings blocked above 80%
    assert r.allows(1, True, True, NOW) is None                           # reductions bypass 80% AND 95%+ local caps!
    r.update({"Retry-After": "15"}, 429, NOW)
    assert r.allows(1, True, True, NOW + 1_000) is not None               # actual venue 429 throttles until blocked_until_ms
    assert r.allows(1, True, True, NOW + 16_000) is None

    # End-to-end REST & WS: CLOSE lead sell and reduce_only sell go through at 85% and 98% weight!
    posted = []

    def fake_rest(method, url, headers, timeout):
        u = urllib.parse.urlsplit(url)
        q = dict(urllib.parse.parse_qsl(u.query))
        posted.append((method, u.path, q))
        return 200, {"x-mbx-used-weight-1m": "98", "x-mbx-order-count-10s": "10"}, json.dumps({
            "symbol": "ZROUSDT", "orderId": 2, "clientOrderId": q["newClientOrderId"], "status": "FILLED",
            "executedQty": "10", "cummulativeQuoteQty": "40", "fills": [{"qty": "10", "commission": "0", "commissionAsset": "USDT"}],
        }).encode()

    bn = B.BinanceSpot(carry_gate.BN_TESTNET_REST, KEY, B.HmacSigner(SECRET), transport=fake_rest,
                       wall_ms=lambda: NOW, mono_ms=lambda: NOW)
    bn.rate.set_limits([{"rateLimitType": "REQUEST_WEIGHT", "interval": "MINUTE", "intervalNum": 1, "limit": 100},
                        {"rateLimitType": "ORDERS", "interval": "SECOND", "intervalNum": 10, "limit": 10}])
    bn.rate.update({"x-mbx-used-weight-1m": "98", "x-mbx-order-count-10s": "10"}, 200, NOW)

    def _it(cid, *, side=E.SELL, role=E.LEAD, kind=E.CLOSE, reduce_only=False):
        return E.Intent(cid, E.BN, "ZRO", "ZROUSDT", side, D("10"), D("4.0"), D("3.99"), D("10"), reduce_only, role, kind, 1, 0, NOW)

    # REST: OPEN/LEAD blocked; CLOSE/LEAD, reduce_only, HEDGE, UNWIND all pass at 98% weight!
    assert bn.send(_it("apx-open-1", side=E.BUY, role=E.LEAD, kind=E.OPEN, reduce_only=False)).state == E.UNSENT
    assert bn.send(_it("apx-close-1", side=E.SELL, role=E.LEAD, kind=E.CLOSE, reduce_only=False)).state == E.DONE
    assert bn.send(_it("apx-ro-1", side=E.SELL, role=E.LEAD, kind=E.OPEN, reduce_only=True)).state == E.DONE
    assert bn.send(_it("apx-hedge-1", side=E.SELL, role=E.HEDGE, kind=E.OPEN, reduce_only=False)).state == E.DONE
    assert len(posted) == 3

    # WS API path: same behavior at 98% weight!
    ws_sock = _FakeWsSock([{"rateLimitType": "REQUEST_WEIGHT", "interval": "MINUTE", "intervalNum": 1, "limit": 100, "count": 98}])
    bn.enable_ws_orders(carry_gate.BN_TESTNET_WS_API, connect=lambda _u: ws_sock)
    assert bn.warm() is True
    assert bn.send(_it("apx-ws-open", side=E.BUY, role=E.LEAD, kind=E.OPEN, reduce_only=False)).state == E.UNSENT
    assert bn.send(_it("apx-ws-close", side=E.SELL, role=E.LEAD, kind=E.CLOSE, reduce_only=False)).state == E.DONE
    assert bn.send(_it("apx-ws-ro", side=E.SELL, role=E.LEAD, kind=E.OPEN, reduce_only=True)).state == E.DONE
    assert len(ws_sock.sent) == 2


# ================================================================================================ 5. HlPerp Decimal context isolation
def test_5_hl_perp_leg_isolates_thread_global_decimal_context():
    class _LeakyCcxt:
        urls = {"api": {"public": "https://api.hyperliquid-testnet.xyz"}}

        def amount_to_precision(self, sym, qty):
            ctx = decimal.getcontext()
            ctx.prec = 4
            ctx.rounding = decimal.ROUND_DOWN
            return f"{qty:.1f}"

        def price_to_precision(self, sym, px):
            ctx = decimal.getcontext()
            ctx.prec = 3
            ctx.traps[decimal.Inexact] = True
            return f"{px:.2f}"

    hp = HLP.HlPerp(_LeakyCcxt(), "0x" + "1" * 40, lambda _b: {})
    before = decimal.getcontext().copy()
    it = E.Intent("0x" + "a" * 32, E.HL, "ZRO", "ZRO", E.SELL, D("10.0"), D("4.123456"), None, D("30"), False, E.LEAD, E.OPEN, 1, 0, NOW)
    leg = hp._leg(it)
    assert leg.price == 4.12
    after = decimal.getcontext()
    assert after.prec == before.prec and after.rounding == before.rounding and after.traps[decimal.Inexact] == before.traps[decimal.Inexact]

    # Even on step mismatch DataError, context is still restored.
    bad = E.Intent("0x" + "b" * 32, E.HL, "ZRO", "ZRO", E.SELL, D("10.05"), D("4.12"), None, D("30"), False, E.LEAD, E.OPEN, 1, 0, NOW)
    with pytest.raises(E.DataError):
        hp._leg(bad)
    after2 = decimal.getcontext()
    assert after2.prec == before.prec and after2.rounding == before.rounding


# ================================================================================================ 6. StateLock.beat() replace_retry + unique tmp
def test_6_state_lock_beat_uses_unique_temp_and_replace_retry(tmp_path, monkeypatch):
    lock_path = tmp_path / ".lock"
    now = [NOW]
    lock = X.StateLock(lock_path, lambda: now[0], stale_ms=30_000)
    lock.acquire()

    seen_srcs = []
    real_replace = os.replace
    attempts = [0]

    def flaky_replace(src, dst):
        seen_srcs.append(os.path.basename(str(src)))
        attempts[0] += 1
        if attempts[0] <= 3:
            raise PermissionError("simulated Windows reader lock")
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", flaky_replace)
    monkeypatch.setattr(fsutil.time, "sleep", lambda _s: None)
    now[0] = NOW + 5_000
    lock.beat()

    expected_tmp = f".{lock_path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    assert attempts[0] == 4 and all(name == expected_tmp for name in seen_srcs)
    assert json.loads(lock_path.read_text(encoding="utf-8"))["beat_ms"] == NOW + 5_000
    assert not (tmp_path / expected_tmp).exists()

    # Persistent failure cleans up temp file cleanly.
    monkeypatch.setattr(fsutil, "replace_retry", lambda s, d: (_ for _ in ()).throw(PermissionError("locked")))
    with pytest.raises(PermissionError):
        lock.beat()
    assert not (tmp_path / expected_tmp).exists()
    lock.release()


# ================================================================================================ 7. StrictMainnetHttpClient HTTP DELETE
class _FakeConnLog:
    def __init__(self, *, fail_request=None):
        self.fail_request = fail_request
        self.requests = []

    def __call__(self, host, ip, *, timeout, context):
        log = self

        class _Conn:
            def connect(self):
                pass

            def request(self, method, target, body=None, headers=None):
                if log.fail_request is not None:
                    raise log.fail_request
                log.requests.append((method, target, body, dict(headers or {})))

            def getresponse(self):
                return SimpleNamespace(status=200, read=lambda _n: b'{"canceled":true}', getheaders=lambda: [("Content-Type", "application/json")])

            def close(self):
                pass

        return _Conn()


def test_7_strict_mainnet_http_client_permits_delete_with_all_guards():
    conns = _FakeConnLog()
    client = P.StrictMainnetHttpClient(allow_network=True, resolver=lambda h, p: ["1.1.1.1"], connection_factory=conns)

    # Binance DELETE without body, Kalshi DELETE without body, Polymarket DELETE with JSON body.
    r1 = client.request("DELETE", "https://fapi.binance.com/fapi/v1/order?symbol=BTCUSDT", headers={"X-MBX-APIKEY": KEY})
    r2 = client.request("DELETE", "https://api.elections.kalshi.com/trade-api/v2/portfolio/orders/oid-1")
    r3 = client.request("DELETE", "https://clob.polymarket.com/order", body='{"orderID":"0x' + "a" * 64 + '"}')
    assert (r1.status, r2.status, r3.status) == (200, 200, 200)
    assert [m for m, *_ in conns.requests] == ["DELETE", "DELETE", "DELETE"]
    assert conns.requests[2][2] == ('{"orderID":"0x' + "a" * 64 + '"}').encode("utf-8")

    # allow_network=False still blocks DELETE fail-closed.
    off = P.StrictMainnetHttpClient(allow_network=False, resolver=lambda h, p: ["1.1.1.1"], connection_factory=conns)
    with pytest.raises(P.MainnetNetworkBlocked):
        off.request("DELETE", "https://fapi.binance.com/fapi/v1/order?symbol=BTCUSDT")

    # Host allowlist, testnet block, HTTPS enforcement, method allowlist, and secret redaction stay intact.
    with pytest.raises(P.TestnetRejectedError):
        client.request("DELETE", "https://testnet.binancefuture.com/fapi/v1/order")
    with pytest.raises(P.MainnetUrlRefused):
        client.request("DELETE", "https://evil.example/order")
    with pytest.raises(P.MainnetUrlRefused):
        client.request("DELETE", "http://api.binance.com/api/v3/order")
    with pytest.raises(P.MainnetHttpError) as bad_m:
        client.request("PUT", "https://api.binance.com/api/v3/order")
    assert bad_m.value.code == "METHOD_REFUSED"

    leaky = P.StrictMainnetHttpClient(allow_network=True, resolver=lambda h, p: ["1.1.1.1"],
                                      connection_factory=_FakeConnLog(fail_request=OSError(f"boom {SECRET}")), secret_values=[SECRET])
    with pytest.raises(P.MainnetResponseError) as err:
        leaky.request("DELETE", "https://api.binance.com/api/v3/order?signature=deadbeef", headers={"X-MBX-APIKEY": SECRET})
    assert SECRET not in str(err.value) and "deadbeef" not in str(err.value)


# ================================================================================================ 8. Trailing-\n regex + Mt5SymbolSpec.contract_size
def test_8_trailing_newline_rejected_in_all_three_rails_and_mt5_contract_size(tmp_path):
    # Shared kernel label_ok rejects trailing newline in all 3 rails.
    for mod in (mt5, drb, pm):
        assert mod.label_ok("c1") is True
        assert mod.label_ok("c1\n") is False
        assert mod.label_ok("c1\r\n") is False

    # MT5: "XAUUSD\n" and label "c1\n" strictly rejected.
    mr = mt5.Mt5GoldFxRail(tmp_path / "mt5.json", env={mt5.FLAG_ENV: "1"}, proof_gate_passed=True, now_ms=lambda: NOW)
    r_sym = mr.submit(mt5.Mt5Order(symbol="XAUUSD\n", side="BUY", lots="0.1", cycle=CYCLE, reduce_only=True, position_ticket=1))
    assert r_sym.status == mt5.REJECTED and "SYMBOL_INVALID" in r_sym.reasons
    r_lbl = mr.submit(mt5.Mt5Order(symbol="XAUUSD", side="BUY", lots="0.1", cycle="c1\n", reduce_only=True, position_ticket=1))
    assert r_lbl.status == mt5.REJECTED and "LABEL_INVALID" in r_lbl.reasons

    # Deribit: "BTC\n" currency and "c1\n" cycle strictly rejected.
    with pytest.raises(drb.RailInputError):
        drb.instrument_name(drb.OptionLeg("BTC\n", EXPIRY, "90000", "P"))
    dr = drb.DeribitOptionsRail(tmp_path / "drb.json", env={drb.FLAG_ENV: "1"}, proof_gate_passed=True, now_ms=lambda: NOW)
    r_cur = dr.submit(drb.OptionOrder(leg=drb.OptionLeg("BTC\n", EXPIRY, "90000", "P"), side="BUY", amount="0.1", cycle=CYCLE, reduce_only=True))
    assert r_cur.status == drb.REJECTED and "INSTRUMENT_INVALID" in r_cur.reasons
    r_dc = dr.submit(drb.OptionOrder(leg=drb.OptionLeg("BTC", EXPIRY, "90000", "P"), side="BUY", amount="0.1", cycle="c1\n", reduce_only=True))
    assert r_dc.status == drb.REJECTED and "LABEL_INVALID" in r_dc.reasons

    # Prediction markets: "mkt-1\n" and "c1\n" strictly rejected.
    pr = pm.PredictionMarketsRail(tmp_path / "pm.json", env={pm.FLAG_ENV: "1"}, proof_gate_passed=True, now_ms=lambda: NOW)
    r_mkt = pr.submit(pm.BinaryOrder(venue="polymarket", market_id="mkt-1\n", outcome="YES", side="SELL", shares="10",
                                     limit_price="0.50", cycle=CYCLE, reduce_only=True))
    assert r_mkt.status == pm.REJECTED and "MARKET_INVALID" in r_mkt.reasons
    r_pc = pr.submit(pm.BinaryOrder(venue="polymarket", market_id="mkt-1", outcome="YES", side="SELL", shares="10",
                                    limit_price="0.50", cycle="c1\n", reduce_only=True))
    assert r_pc.status == pm.REJECTED and "LABEL_INVALID" in r_pc.reasons

    # Mt5SymbolSpec.contract_size defaults, validation, and symbol_info builder.
    assert T.MT5_SYMBOL_SPECS["XAUUSD"].contract_size == D("100")
    assert T.MT5_SYMBOL_SPECS["EURUSD"].contract_size == D("100000")
    assert T.MT5_SYMBOL_SPECS["GBPUSD"].contract_size == D("100000")
    assert T.MT5_SYMBOL_SPECS["USDJPY"].contract_size == D("100000")
    for bad_cs in (D("0"), D("-100"), 100.0, True, D("NaN"), D("Infinity")):
        with pytest.raises(T.TransportInputError):
            T.Mt5SymbolSpec("XAUUSD", 2, D("0.01"), contract_size=bad_cs)

    # Built from mapping and SymbolInfo-like object, with safe fallback for known symbol and fail-closed for unknown.
    from_dict = T.mt5_spec_from_symbol_info({"name": "XAGUSD", "digits": 3, "point": "0.001", "volume_step": "0.01",
                                             "volume_min": "0.01", "volume_max": "50", "trade_contract_size": "5000"})
    assert from_dict == T.Mt5SymbolSpec("XAGUSD", 3, D("0.001"), D("0.01"), D("0.01"), D("10"), D("5000"))

    from_obj = T.mt5_spec_from_symbol_info(SimpleNamespace(name="XAUUSD", digits=2, point=D("0.01"), trade_contract_size=D("100")))
    assert from_obj == T.MT5_SYMBOL_SPECS["XAUUSD"]

    fallback_known = T.mt5_spec_from_symbol_info({"symbol": "XAUUSD", "digits": 2})
    assert fallback_known.contract_size == D("100")

    with pytest.raises(T.TransportInputError) as missing:
        T.mt5_spec_from_symbol_info({"symbol": "XAGUSD", "digits": 3})
    assert missing.value.reason == "MT5_CONTRACT_SIZE_MISSING"
