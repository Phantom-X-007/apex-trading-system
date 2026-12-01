"""The Binance spot client against a fake HTTP transport: signing, filters, rate-limit headers, the order outcome model (lookup first,
never resend), key hygiene, and the advisory user-data stream. No network."""
from __future__ import annotations

import base64
import json
import urllib.parse
from decimal import Decimal as Dm

import pytest

from apex.carry_exec import binance_spot as B
from apex.carry_exec import engine as E
from apex.carry_exec import gate

SECRET = "NhqPtmdSJYdKjVHjA7PZj4Mge3R5YNiP1e3UZjInClVN65XAbvqqM6A7H5fATj0j"   # Binance's published documentation example
API_KEY = "vmPUZE6mv9SD5VNHk4HlWFsOr6aKE2zvsw0MuIgwCIPy6utIco14y7Ju91duEh8A"   # Binance's published documentation example
T0 = 1_795_654_800_000

SYMBOL = {"symbol": "ZROUSDT", "status": "TRADING", "baseAsset": "ZRO", "quoteAsset": "USDT",
          "filters": [{"filterType": "PRICE_FILTER", "minPrice": "0.0001", "maxPrice": "1000", "tickSize": "0.0001"},
                      {"filterType": "LOT_SIZE", "minQty": "0.1", "maxQty": "90000", "stepSize": "0.1"},
                      {"filterType": "NOTIONAL", "minNotional": "5", "applyMinToMarket": True, "maxNotional": "9000000",
                       "applyMaxToMarket": False, "avgPriceMins": 5}]}


class Fake:
    """Routes (method, path) to a queue of answers; records every request (url, headers)."""

    def __init__(self, clock):
        self.clock = clock
        self.routes = {}
        self.calls = []
        self.server_offset = 0

    def on(self, method, path, *answers):
        self.routes.setdefault((method, path), []).extend(answers)

    def __call__(self, method, url, headers, timeout):
        u = urllib.parse.urlsplit(url)
        q = dict(urllib.parse.parse_qsl(u.query))
        self.calls.append({"method": method, "path": u.path, "q": q, "url": url, "headers": dict(headers)})
        if (method, u.path) == ("GET", "/api/v3/time") and not self.routes.get(("GET", "/api/v3/time")):
            return 200, {"x-mbx-used-weight-1m": "1"}, json.dumps({"serverTime": self.clock[0] + self.server_offset}).encode()
        q_ = self.routes.get((method, u.path))
        if not q_:
            raise AssertionError(f"unexpected {method} {u.path}")
        ans = q_.pop(0)
        if isinstance(ans, Exception):
            raise ans
        status, hdrs, body = ans
        return status, hdrs, json.dumps(body).encode() if not isinstance(body, bytes) else body

    def orders_posted(self):
        return [c for c in self.calls if c["method"] == "POST" and c["path"] == "/api/v3/order"]


@pytest.fixture
def cli():
    clock = [T0]
    fake = Fake(clock)
    c = B.BinanceSpot(gate.BN_TESTNET_REST, API_KEY, B.HmacSigner(SECRET), transport=fake, wall_ms=lambda: clock[0], mono_ms=lambda: clock[0])
    fake.on("GET", "/api/v3/exchangeInfo", (200, {}, {"rateLimits": [], "symbols": [SYMBOL]}))
    c.load_symbols(["ZROUSDT"])
    return c, fake, clock


def intent(cloid="apx-" + "a" * 32, side=E.BUY, qty="50", px="4.0100", role=E.LEAD, ts=T0):
    return E.Intent(cloid, E.BN, "ZRO", "ZROUSDT", side, Dm(qty), Dm("4.0"), Dm(px), Dm("10"), False, role, E.OPEN, 1, 0, ts)


def filled(cloid, qty="50", status="FILLED", fills=None, executed=None):
    ex = executed if executed is not None else qty
    return {"symbol": "ZROUSDT", "orderId": 77, "clientOrderId": cloid, "status": status, "executedQty": ex,
            "cummulativeQuoteQty": str(Dm(ex) * Dm("4.005")),
            "fills": fills if fills is not None else ([{"price": "4.005", "qty": ex, "commission": str(Dm(ex) / 1000), "commissionAsset": "ZRO",
                                                         "tradeId": 9}] if Dm(ex) > 0 else [])}


# ------------------------------------------------------------------------------------------------ signing and hygiene
def test_hmac_matches_binances_published_example():
    q = "symbol=LTCBTC&side=BUY&type=LIMIT&timeInForce=GTC&quantity=1&price=0.1&recvWindow=5000&timestamp=1499827319559"
    assert B.HmacSigner(SECRET).sign(q) == "c8db56825ae71d6d79447849e617115f4a920fa2acdcab2b053c4b2838bd6b71"


def test_ed25519_signature_verifies():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    k = Ed25519PrivateKey.generate()
    pem = k.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    s = B.Ed25519Signer(pem)
    sig = s.sign("symbol=ZROUSDT&timestamp=1")
    k.public_key().verify(base64.b64decode(sig), b"symbol=ZROUSDT&timestamp=1")
    assert "redacted" in repr(s)


def test_signed_request_sends_the_signed_query_and_never_leaks_keys(cli):
    c, fake, clock = cli
    fake.on("POST", "/api/v3/order", (200, {"x-mbx-used-weight-1m": "3", "x-mbx-order-count-10s": "1"}, filled("apx-" + "a" * 32)))
    out = c.send(intent())
    call = fake.orders_posted()[0]
    query, sig = call["url"].split("?", 1)[1].rsplit("&signature=", 1)
    assert B.HmacSigner(SECRET).sign(query) == urllib.parse.unquote(sig)
    assert call["q"]["timestamp"] == str(T0) and call["q"]["recvWindow"] == "5000" and call["q"]["newClientOrderId"] == "apx-" + "a" * 32
    assert call["q"]["timeInForce"] == "IOC" and call["q"]["type"] == "LIMIT" and call["q"]["quantity"] == "50"
    assert call["headers"]["X-MBX-APIKEY"] == API_KEY and SECRET not in call["url"]
    text = repr(c) + repr(out) + str(out.reason)
    assert API_KEY not in text and SECRET not in text


def test_base_url_gate():
    with pytest.raises(gate.GateRefused):
        B.BinanceSpot(gate.BN_PRODUCTION_REST, API_KEY, B.HmacSigner(SECRET), transport=lambda *a: None)
    with pytest.raises(gate.GateRefused):
        B.UserStream(gate.BN_PRODUCTION_WS_API, API_KEY, B.HmacSigner(SECRET), lambda: T0)


def test_requests_transport_ignores_the_environment():
    import requests
    s = requests.Session()
    B.requests_transport(s)
    assert s.trust_env is False and s.proxies == {}


def test_filters_are_read_from_exchange_info(cli):
    c, _, _ = cli
    r = c.rules("ZRO", "ZROUSDT")
    assert (r.step, r.min_qty, r.min_notional, r.tick, r.max_qty) == (Dm("0.1"), Dm("0.1"), Dm("5"), Dm("0.0001"), Dm("90000"))
    old = dict(SYMBOL, filters=[f if f["filterType"] != "NOTIONAL" else {"filterType": "MIN_NOTIONAL", "minNotional": "10"} for f in SYMBOL["filters"]])
    assert B.parse_symbol(old).rules.min_notional == Dm("10")
    halted = dict(SYMBOL, status="BREAK")
    c.symbols["ZROUSDT"] = B.parse_symbol(halted)
    with pytest.raises(E.DataError):
        c.rules("ZRO", "ZROUSDT")


# ------------------------------------------------------------------------------------------------ the order outcome model
def test_full_answer_books_the_fill_net_of_base_commission(cli):
    c, fake, _ = cli
    fake.on("POST", "/api/v3/order", (200, {}, filled("apx-" + "a" * 32)))
    out = c.send(intent())
    assert out.state == E.DONE and out.filled == Dm("50") and out.base_delta == Dm("49.95") and out.status == "FILLED"
    fake.on("POST", "/api/v3/order", (200, {}, filled("apx-" + "b" * 32, qty="50", status="EXPIRED", executed="20")))
    out = c.send(intent("apx-" + "b" * 32))
    assert out.state == E.DONE and out.filled == Dm("20") and out.status == "EXPIRED"     # an IOC part-filled, the rest expired


@pytest.mark.parametrize("status, body, want", [
    (400, {"code": -2010, "msg": "Account has insufficient balance for requested action."}, E.DONE),
    (400, {"code": -1013, "msg": "Filter failure: LOT_SIZE"}, E.DONE),
    (400, {"code": -1021, "msg": "Timestamp for this request is outside of the recvWindow."}, E.DONE),
    (502, b"<html>bad gateway</html>", E.UNKNOWN),
    (503, {"code": -1007, "msg": "Timeout waiting for response from backend server."}, E.UNKNOWN),
    (429, {"code": -1003, "msg": "Too much request weight used"}, E.UNKNOWN),
    (400, {"code": -1015, "msg": "Too many new orders"}, E.UNKNOWN),
])
def test_answers_are_refusals_only_when_binance_says_so(cli, status, body, want):
    c, fake, _ = cli
    fake.on("POST", "/api/v3/order", (status, {"retry-after": "3"}, body))
    out = c.send(intent())
    assert out.state == want
    if want == E.DONE:
        assert out.filled == 0 and out.status == "REJECTED"


def test_a_reset_is_unknown_and_is_looked_up_never_resent(cli):
    c, fake, clock = cli
    it = intent()
    fake.on("POST", "/api/v3/order", B.TransportError("ConnectionError"))
    assert c.send(it).state == E.UNKNOWN
    # inside recvWindow: not found means "may still arrive", never "unsent"
    fake.on("GET", "/api/v3/order", (400, {}, {"code": -2013, "msg": "Order does not exist."}))
    clock[0] = T0 + 3000
    assert c.lookup(it).state == E.UNKNOWN
    # it arrived after all: found, with its trades for the commission
    fake.on("GET", "/api/v3/order", (200, {}, {k: v for k, v in filled(it.cloid).items() if k != "fills"}))
    fake.on("GET", "/api/v3/myTrades", (200, {}, filled(it.cloid)["fills"]))
    out = c.lookup(it)
    assert out.state == E.DONE and out.filled == Dm("50") and out.base_delta == Dm("49.95") and out.via == "lookup"
    assert len(fake.orders_posted()) == 1


def test_not_found_past_recv_window_on_binances_clock_is_unsent(cli):
    c, fake, clock = cli
    it = intent()
    fake.on("GET", "/api/v3/order", (400, {}, {"code": -2013, "msg": "Order does not exist."}))
    clock[0] = T0 + 5000 + B.SETTLE_MS
    fake.server_offset = -500                                           # Binance's clock is behind ours: not past yet
    assert c.lookup(it).state == E.UNKNOWN
    fake.on("GET", "/api/v3/order", (400, {}, {"code": -2013, "msg": "Order does not exist."}))
    fake.server_offset = 0
    out = c.lookup(it)
    assert out.state == E.UNSENT and out.via == "expired"


def test_lookup_of_a_live_or_inconsistent_order_stays_unknown(cli):
    c, fake, _ = cli
    it = intent()
    fake.on("GET", "/api/v3/order", (200, {}, filled(it.cloid, status="PARTIALLY_FILLED", executed="10")))
    fake.on("GET", "/api/v3/myTrades", (200, {}, filled(it.cloid, executed="10")["fills"]))
    assert c.lookup(it).state == E.UNKNOWN
    fake.on("GET", "/api/v3/order", (200, {}, filled(it.cloid)))
    fake.on("GET", "/api/v3/myTrades", (200, {}, [{"qty": "30", "commission": "0", "commissionAsset": "USDT"}]))
    assert c.lookup(it).state == E.UNKNOWN                              # trades say 30, the order says 50
    fake.on("GET", "/api/v3/order", (200, {}, filled("apx-" + "f" * 32)))
    assert c.lookup(it).state == E.UNKNOWN                              # an answer for another id


def test_minus_1021_asks_for_a_new_clock_offset(cli):
    c, fake, _ = cli
    fake.on("POST", "/api/v3/order", (400, {}, {"code": -1021, "msg": "outside recvWindow"}))
    c.send(intent())
    assert c.need_resync


def test_key_errors_mark_the_venue_unhealthy(cli):
    c, fake, _ = cli
    fake.on("POST", "/api/v3/order", (401, {}, {"code": -2015, "msg": "Invalid API-key, IP, or permissions for action."}))
    assert c.send(intent()).state == E.DONE
    assert not c.healthy()


# ------------------------------------------------------------------------------------------------ rate limits
def test_rate_headers_stop_openings_first_and_retry_after_stops_everything(cli):
    c, fake, clock = cli
    c.rate.set_limits([{"rateLimitType": "REQUEST_WEIGHT", "interval": "MINUTE", "intervalNum": 1, "limit": 100},
                       {"rateLimitType": "ORDERS", "interval": "SECOND", "intervalNum": 10, "limit": 10}])
    fake.on("POST", "/api/v3/order", (200, {"x-mbx-used-weight-1m": "85", "x-mbx-order-count-10s": "1"}, filled("apx-" + "a" * 32)))
    c.send(intent())
    lead = c.send(intent("apx-" + "b" * 32))
    assert lead.state == E.UNSENT and "weight_1m" in lead.reason       # 85 + 1 > 80 % of 100: openings wait
    fake.on("POST", "/api/v3/order", (200, {}, filled("apx-" + "c" * 32)))
    assert c.send(intent("apx-" + "c" * 32, role=E.UNWIND)).state == E.DONE   # a reduction may use up to 95 %
    clock[0] += 60_000                                                  # the next minute: the counter resets
    fake.on("POST", "/api/v3/order", (429, {"retry-after": "30"}, {"code": -1003, "msg": "Too much request weight used"}))
    assert c.send(intent("apx-" + "d" * 32)).state == E.UNKNOWN
    assert not c.healthy()
    out = c.send(intent("apx-" + "e" * 32, role=E.UNWIND))
    assert out.state == E.UNSENT and "rate limited" in out.reason      # not even a reduction goes inside Retry-After
    clock[0] += 31_000
    assert c.healthy()


def test_418_is_a_ban():
    r = B.RateTracker()
    r.update({"Retry-After": "120"}, 418, T0)
    assert r.banned and r.allows(1, True, True, T0 + 1000)


# ------------------------------------------------------------------------------------------------ key rights (production start)
@pytest.mark.parametrize("ans, ok", [
    ({"enableWithdrawals": False, "ipRestrict": True, "enableSpotAndMarginTrading": True}, True),
    ({"enableWithdrawals": True, "ipRestrict": True, "enableSpotAndMarginTrading": True}, False),
    ({"enableWithdrawals": False, "ipRestrict": False, "enableSpotAndMarginTrading": True}, False),
    ({"ipRestrict": True, "enableSpotAndMarginTrading": True}, False),
])
def test_a_key_that_can_withdraw_is_refused(cli, ans, ok):
    c, fake, _ = cli
    fake.on("GET", "/sapi/v1/account/apiRestrictions", (200, {}, ans))
    if ok:
        c.check_key_rights()
    else:
        with pytest.raises(gate.GateRefused):
            c.check_key_rights()


# ------------------------------------------------------------------------------------------------ user-data stream
def test_ws_subscribe_signs_the_sorted_params():
    req = B.subscribe_request(1, API_KEY, B.HmacSigner(SECRET), T0)
    p = req["params"]
    assert req["method"] == "userDataStream.subscribe.signature"
    assert p["signature"] == B.HmacSigner(SECRET).sign(f"apiKey={API_KEY}&timestamp={T0}")


def test_execution_reports_parse_wrapped_or_raw():
    ev = {"e": "executionReport", "E": 1, "s": "ZROUSDT", "c": "apx-x", "S": "BUY", "o": "LIMIT", "f": "IOC", "x": "TRADE", "X": "FILLED",
          "i": 5, "l": "50", "z": "50", "L": "4.0", "n": "0.05", "N": "ZRO", "T": 2, "t": 9, "Z": "200", "C": ""}
    for frame in (ev, {"subscriptionId": 0, "event": ev}):
        r = B.parse_execution_report(frame)
        assert r["cloid"] == "apx-x" and r["status"] == "FILLED" and r["commission_asset"] == "ZRO"
    assert B.parse_execution_report({"e": "outboundAccountPosition"}) is None


class FakeWS:
    def __init__(self, frames):
        self.frames, self.sent, self.closed = list(frames), [], False

    def send(self, m):
        self.sent.append(json.loads(m))

    def recv(self):
        if not self.frames:
            raise ConnectionResetError("simulated reset")
        return self.frames.pop(0)

    def close(self):
        self.closed = True


def test_user_stream_subscribes_queues_reports_and_survives_a_reset():
    ws = FakeWS([json.dumps({"id": 1, "status": 200, "result": {"subscriptionId": 0}}),
                 json.dumps({"subscriptionId": 0, "event": {"e": "executionReport", "c": "apx-x", "s": "ZROUSDT", "X": "FILLED"}}),
                 "not json"])
    s = B.UserStream(gate.BN_TESTNET_WS_API, API_KEY, B.HmacSigner(SECRET), lambda: T0, connect=lambda url: ws)
    with pytest.raises(ConnectionResetError):
        s.run_once()
    assert ws.sent[0]["method"] == "userDataStream.subscribe.signature" and ws.closed and not s.up
    assert [r["cloid"] for r in s.poll()] == ["apx-x"]
    assert API_KEY not in repr(s)


# ------------------------------------------------------------------------------------------------ WS API v3 order.place (PR #5)
class FakeWsApi:
    """A WS API socket: answers each request from a script keyed by method. An answer is a dict (sent back with the request's id), a
    list of raw frames (sent as they are, then the answer), "timeout" (TimeoutError on recv), "send_error" or "closed"."""

    def __init__(self, clock):
        self.clock, self.script, self.sent, self.frames, self.closed = clock, [], [], [], False

    def answer(self, *items):
        self.script.extend(items)

    def send(self, m):
        if self.closed:
            raise ConnectionError("socket closed")
        req = json.loads(m)
        self.sent.append(req)
        step = self.script.pop(0) if self.script else "timeout"
        if step == "send_error":
            raise ConnectionResetError("reset while writing")
        if step == "timeout":
            self.frames.append("timeout")
            return
        for extra in step.get("before", ()):
            self.frames.append(json.dumps(extra))
        self.frames.append(json.dumps({**{k: v for k, v in step.items() if k != "before"}, "id": req["id"]}))

    def recv(self, timeout=None):
        if not self.frames or self.frames[0] == "timeout":
            if self.frames:
                self.frames.pop(0)
            self.clock[0] += int((timeout or 0) * 1000)
            raise TimeoutError("no frame")
        return self.frames.pop(0)

    def close(self):
        self.closed = True


WS_LIMITS = [{"rateLimitType": "REQUEST_WEIGHT", "interval": "MINUTE", "intervalNum": 1, "limit": 6000, "count": 12},
             {"rateLimitType": "ORDERS", "interval": "SECOND", "intervalNum": 10, "limit": 50, "count": 1},
             {"rateLimitType": "ORDERS", "interval": "DAY", "intervalNum": 1, "limit": 160000, "count": 1}]


@pytest.fixture
def wscli(cli):
    c, fake, clock = cli
    sock = FakeWsApi(clock)
    opened = []
    c.enable_ws_orders(gate.BN_TESTNET_WS_API, connect=lambda url: opened.append(url) or sock)
    assert c.warm() and opened == [gate.BN_TESTNET_WS_API]
    return c, fake, clock, sock


def test_ws_order_place_is_signed_sent_once_and_booked_without_rest(wscli):
    c, fake, clock, sock = wscli
    it = intent()
    sock.answer({"status": 200, "result": filled(it.cloid), "rateLimits": WS_LIMITS,
                 "before": [{"id": "apx-" + "9" * 32, "status": 200, "result": {}}, {"event": {"e": "serverShutdown"}}]})
    out = c.send(it)
    assert out.state == E.DONE and out.via == "ws" and out.filled == Dm("50") and out.base_delta == Dm("49.95")
    assert fake.orders_posted() == [] and len(sock.sent) == 1
    req = sock.sent[0]
    assert req["id"] == it.cloid and req["method"] == "order.place"
    p = req["params"]
    assert (p["symbol"], p["side"], p["type"], p["timeInForce"], p["quantity"], p["price"]) == ("ZROUSDT", "BUY", "LIMIT", "IOC", "50", "4.01")
    assert p["newClientOrderId"] == it.cloid and p["timestamp"] == T0 and p["recvWindow"] == 5000 and p["newOrderRespType"] == "FULL"
    assert B.HmacSigner(SECRET).sign(B.ws_signature_payload(p)) == p["signature"]
    assert c.rate.used["weight_1m"][0] == 12 and c.rate.limits["orders_10s"] == 50
    text = repr(c) + repr(c.ws_api) + repr(out) + out.reason + json.dumps(c.ws_status())
    assert SECRET not in json.dumps(sock.sent) and API_KEY not in text and SECRET not in text
    assert c.ws_status()["ws_sent"] == 1 and c.ws_status()["ready"] is True


def test_ws_timeout_is_unknown_then_looked_up_by_client_id_never_resent(wscli):
    c, fake, clock, sock = wscli
    it = intent()
    sock.answer("timeout")
    out = c.send(it)
    assert out.state == E.UNKNOWN and out.via == "ws" and "look up" in out.reason
    assert fake.orders_posted() == [] and len(sock.sent) == 1                       # no REST resend under the same id
    assert not c.ws_api.ready() and sock.closed                                   # a socket that did not answer is dropped
    fake.on("GET", "/api/v3/order", (200, {}, {k: v for k, v in filled(it.cloid).items() if k != "fills"}))
    fake.on("GET", "/api/v3/myTrades", (200, {}, filled(it.cloid)["fills"]))
    looked = c.lookup(it)
    assert looked.state == E.DONE and looked.filled == Dm("50") and looked.via == "lookup"
    assert [q["q"]["origClientOrderId"] for q in fake.calls if q["path"] == "/api/v3/order"] == [it.cloid]
    it2 = intent("apx-" + "e" * 32)
    sock2 = FakeWsApi(clock)
    c.ws_api.connect = lambda url: sock2
    sock2.answer("send_error")
    assert c.warm()
    out = c.send(it2)
    assert out.state == E.UNKNOWN and fake.orders_posted() == []
    fake.on("GET", "/api/v3/order", (400, {}, {"code": -2013, "msg": "Order does not exist."}))
    clock[0] = T0 + 5000 + B.SETTLE_MS
    assert c.lookup(it2).state == E.UNSENT                                         # past timestamp + recvWindow on Binance's clock


def test_ws_down_falls_back_to_rest_only_when_nothing_left(cli):
    c, fake, clock = cli
    c.enable_ws_orders(gate.BN_TESTNET_WS_API, connect=lambda url: (_ for _ in ()).throw(ConnectionRefusedError("down")))
    assert c.warm() is False and c.ws_api.last_error == "connect: ConnectionRefusedError"
    fake.on("POST", "/api/v3/order", (200, {}, filled("apx-" + "a" * 32)))
    out = c.send(intent())
    assert out.state == E.DONE and out.via == "answer" and len(fake.orders_posted()) == 1
    assert c.warm() is False                                                       # inside the backoff: no reconnect storm
    sock = FakeWsApi(clock)
    c.ws_api.connect = lambda url: sock
    clock[0] += 1000
    assert c.warm() is True
    odd = intent("apx-a:b")                                                        # not plain text: one payload is not certain, so REST
    fake.on("POST", "/api/v3/order", (200, {}, filled("apx-a:b")))
    assert c.send(odd).state == E.DONE and sock.sent == [] and len(fake.orders_posted()) == 2
    assert c.ws_counts["ws_fallback_rest"] == 1


@pytest.mark.parametrize("status, err, want, flag", [
    (400, {"code": -2010, "msg": "Account has insufficient balance for requested action."}, E.DONE, None),
    (400, {"code": -1013, "msg": "Filter failure: LOT_SIZE"}, E.DONE, None),
    (400, {"code": -1021, "msg": "Timestamp for this request is outside of the recvWindow."}, E.DONE, "need_resync"),
    (401, {"code": -2015, "msg": "Invalid API-key, IP, or permissions for action."}, E.DONE, "key_trouble"),
    (503, {"code": -1007, "msg": "Timeout waiting for response from backend server."}, E.UNKNOWN, None),
    (400, {"code": -1015, "msg": "Too many new orders"}, E.UNKNOWN, None),
])
def test_ws_errors_are_refusals_only_when_binance_says_so(wscli, status, err, want, flag):
    c, fake, _, sock = wscli
    sock.answer({"status": status, "error": err, "rateLimits": WS_LIMITS})
    out = c.send(intent())
    assert out.state == want and out.via == "ws" and fake.orders_posted() == []
    if want == E.DONE:
        assert out.filled == 0 and out.status == "REJECTED"
    if flag:
        assert getattr(c, flag) is True


def test_ws_429_blocks_until_retry_after_and_local_limits_send_nothing(wscli):
    c, fake, clock, sock = wscli
    sock.answer({"status": 429, "error": {"code": -1003, "msg": "Too much request weight used", "data": {"retryAfter": T0 + 30_000}}})
    assert c.send(intent()).state == E.UNKNOWN
    assert c.rate.blocked_until_ms == T0 + 30_000 and not c.healthy()
    out = c.send(intent("apx-" + "b" * 32, role=E.UNWIND))
    assert out.state == E.UNSENT and out.via == "local" and len(sock.sent) == 1 and fake.orders_posted() == []
    clock[0] += 31_000
    assert c.healthy()
    r = B.RateTracker()
    r.update_ws([{"rateLimitType": "ORDERS", "interval": "SECOND", "intervalNum": 10, "limit": True, "count": "9"}, "junk"], 200, T0)
    assert r.used == {} and r.limits["orders_10s"] == 100                          # malformed counters change nothing


def test_ws_api_url_is_gated_and_holds_no_key():
    with pytest.raises(gate.GateRefused):
        B.BinanceWsApi("wss://ws-api.testnet.binance.vision/ws-api/v3?x=1")
    with pytest.raises(gate.GateRefused):
        B.BinanceWsApi("wss://ws-api.binance.com:443/ws-api/v3")
    api = B.BinanceWsApi(gate.BN_TESTNET_WS_API, connect=lambda url: None)
    assert not api.ready() and "key" not in vars(api) and not any("key" in k.lower() for k in vars(api))
    with pytest.raises(B.WsNotSent):
        api.request("order.place", {}, "x")
