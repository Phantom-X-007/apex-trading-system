"""Wave 52-2: signed Deribit V2 / MT5 bridge / Polymarket CLOB / Kalshi transports (apex/live/deribit_mt5_pred_transports.py).

Offline only. Every HTTP client is a fake that records what it is handed, the MT5 bridge is a tmp_path folder, and an autouse fixture
makes any socket use fail the test. No secret file is read: the credentials are throwaway strings built below."""
from __future__ import annotations

import ast
import base64
import copy
import hashlib
import hmac
import json
import logging
import math
import os
import pickle
import socket
import sys
from datetime import date, datetime
from decimal import Decimal as D
from fractions import Fraction
from pathlib import Path
from typing import Any, Dict, List

import pytest

from apex.live import deribit_mt5_pred_transports as T

ROOT = Path(__file__).resolve().parents[1]
MODULE = ROOT / "apex" / "live" / "deribit_mt5_pred_transports.py"

# Throwaway credentials made here; none is a real key.
DRB_ID = "drb-client-id-" + "w52two-test"
DRB_SECRET = "drb-client-secret-" + "w52two-not-real"
DRB_TOKEN = "drb-access-token-" + "w52two-not-real"
DRB_REFRESH = "drb-refresh-token-" + "w52two-not-real"
POLY_KEY = "poly-api-key-" + "w52two-not-real"
POLY_SECRET = base64.urlsafe_b64encode(b"poly-hmac-secret-w52two-not-real").decode()
POLY_PASS = "poly-passphrase-" + "w52two-not-real"
POLY_ADDR = "0x" + "ab" * 20
KALSHI_KEY = "kalshi-key-id-" + "w52two-not-real"
SECRETS = (DRB_ID, DRB_SECRET, DRB_TOKEN, DRB_REFRESH, POLY_KEY, POLY_SECRET, POLY_PASS, KALSHI_KEY)

ENV = {
    "deribit": {"APEX_DERIBIT_TRANSPORT_ARMED": "1"},
    "mt5": {"APEX_MT5_BRIDGE_ARMED": "1"},
    "polymarket": {"APEX_POLYMARKET_TRANSPORT_ARMED": "1"},
    "kalshi": {"APEX_KALSHI_TRANSPORT_ARMED": "1"},
}
NOW_MS = 1_800_000_000_000
DRB_CLOID = "apx" + hashlib.sha256(b"w52-deribit").hexdigest()[:29]
MT5_CLOID = "apx" + hashlib.sha256(b"w52-mt5").hexdigest()[:21]
PM_CLOID = "apx" + hashlib.sha256(b"w52-poly").hexdigest()[:29]
KS_CLOID = "apx" + hashlib.sha256(b"w52-kalshi").hexdigest()[:29]


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def refuse(*_a, **_k):
        raise AssertionError("network use in an offline transport test")
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    for flag in ("APEX_DERIBIT_TRANSPORT_ARMED", "APEX_MT5_BRIDGE_ARMED", "APEX_POLYMARKET_TRANSPORT_ARMED",
                 "APEX_KALSHI_TRANSPORT_ARMED"):
        monkeypatch.delenv(flag, raising=False)


class FakeHttp:
    """Records every HttpRequest and answers through handler(req) -> (status, body)."""

    def __init__(self, handler):
        self.handler = handler
        self.requests: List[T.HttpRequest] = []

    def __call__(self, req):
        assert isinstance(req, T.HttpRequest)
        self.requests.append(req)
        return self.handler(req)


def _body(req) -> Any:
    return json.loads(req.body.decode("utf-8"), parse_float=D) if req.body else None


def _reason(exc_info) -> str:
    return exc_info.value.reason


# ===================================================================================================== Deribit

def drb_open(**kw) -> Dict[str, Any]:
    p = {"venue": "deribit", "method": "private/buy", "instrument_name": "BTC-26MAR27-90000-P", "side": "BUY", "amount": D("0.3"),
         "type": "limit", "price": D("0.0055"), "label": DRB_CLOID, "cloid": DRB_CLOID, "reduce_only": False, "risk_action": None,
         "wing_id": None, "wing_instrument": None}
    p.update(kw)
    return p


class DeribitVenue:
    def __init__(self):
        self.orders: List[Dict[str, Any]] = []
        self.position: Dict[str, Any] = {}
        self.auth_calls = 0
        self.error: Any = None

    def __call__(self, req):
        doc = _body(req)
        rid, method, params = doc["id"], doc["method"], doc["params"]
        assert doc["jsonrpc"] == "2.0" and req.path == "/api/v2/" + method
        if method == "public/auth":
            self.auth_calls += 1
            assert params == {"grant_type": "client_credentials", "client_id": DRB_ID, "client_secret": DRB_SECRET}
            assert "Authorization" not in req.headers
            return 200, T.dumps_exact({"jsonrpc": "2.0", "id": rid, "result": {
                "access_token": DRB_TOKEN, "refresh_token": DRB_REFRESH, "expires_in": 900, "token_type": "bearer"}})
        assert req.headers["Authorization"] == "Bearer " + DRB_TOKEN
        if self.error is not None:
            return 400, T.dumps_exact({"jsonrpc": "2.0", "id": rid, "error": self.error})
        if method in ("private/buy", "private/sell"):
            order = {"order_id": f"BTC-{len(self.orders) + 1}", "label": params["label"], "instrument_name": params["instrument_name"],
                     "direction": "buy" if method == "private/buy" else "sell", "order_state": "open", "amount": params["amount"],
                     "filled_amount": D("0"), "price": params.get("price", "market_price"), "reduce_only": params["reduce_only"],
                     "post_only": params.get("post_only", False)}
            self.orders.append(order)
            return 200, T.dumps_exact({"jsonrpc": "2.0", "id": rid, "result": {"order": order, "trades": []}})
        if method == "private/get_order_state_by_label":
            hits = [o for o in self.orders if o["label"] == params["label"] and o["instrument_name"].startswith(params["currency"])]
            return 200, T.dumps_exact({"jsonrpc": "2.0", "id": rid, "result": hits})
        if method == "private/cancel_by_label":
            n = 0
            for o in self.orders:
                if o["label"] == params["label"] and o["order_state"] == "open":
                    o["order_state"], n = "cancelled", n + 1
            return 200, T.dumps_exact({"jsonrpc": "2.0", "id": rid, "result": n})
        if method == "private/get_position":
            return 200, T.dumps_exact({"jsonrpc": "2.0", "id": rid, "result": self.position})
        raise AssertionError(method)


def drb_transport(venue=None, **kw):
    venue = venue or DeribitVenue()
    http = FakeHttp(venue)
    t = T.DeribitV2SignedTransport(client_id=DRB_ID, client_secret=DRB_SECRET, http=http, allow_network=True,
                                   env=dict(ENV["deribit"]), **kw)
    return t, venue, http


def test_deribit_tick_size_steps_boundary():
    r = T.round_deribit_option_price
    assert r("0.0049", side="BUY") == D("0.0049") and r("0.0049", side="SELL") == D("0.0049")
    assert r("0.0050", side="BUY") == D("0.0050") and r("0.0050", side="SELL") == D("0.0050")
    assert r("0.0053", side="BUY") == D("0.0050")              # 0.0005 tick from 0.005 on: down for a buyer
    assert r("0.0053", side="SELL") == D("0.0055")             # up for a seller: never worse than intended
    assert r("0.00491", side="BUY") == D("0.0049") and r("0.00491", side="SELL") == D("0.0050")
    assert r(D("0.1234"), side="BUY", currency="ETH") == D("0.1230") and r(D("0.1234"), side="SELL", currency="ETH") == D("0.1235")
    spec = T.DERIBIT_OPTION_SPECS["BTC"]
    assert T.deribit_tick_for(D("0.0049"), spec) == D("0.0001") and T.deribit_tick_for(D("0.005"), spec) == D("0.0005")
    assert T.deribit_price_on_grid(D("0.0049"), spec) and T.deribit_price_on_grid(D("0.005"), spec)
    assert not T.deribit_price_on_grid(D("0.0053"), spec) and T.deribit_price_on_grid(D("0.0055"), spec)
    for bad, code in ((D("0.00004"), "PRICE_BELOW_MIN_TICK"), (0.0053, "PRICE_INVALID"), (True, "PRICE_INVALID"),
                      ("NaN", "PRICE_INVALID"), (D("NaN"), "PRICE_NOT_FINITE"), ("1e30", "PRICE_OUT_OF_RANGE"),
                      (D(0), "PRICE_NOT_POSITIVE")):
        with pytest.raises(T.TransportInputError) as e:
            r(bad, side="BUY")
        assert _reason(e) == code
    with pytest.raises(TypeError):
        r("0.0053")                                         # side has no default on purpose
    with pytest.raises(T.TransportInputError):
        r("0.0053", side="BUY", currency="SOL")


def test_deribit_spec_from_get_instruments_record_matches_table():
    rec = T.parse_json_exact('{"kind":"option","base_currency":"ETH","min_trade_amount":1,"tick_size":0.0001,'
                             '"tick_size_steps":[{"above_price":0.005,"tick_size":0.0005}]}')
    assert T.deribit_spec_from_instrument(rec) == T.DERIBIT_OPTION_SPECS["ETH"]
    btc = T.parse_json_exact('{"kind":"option","base_currency":"BTC","min_trade_amount":0.1,"tick_size":0.0001,'
                             '"tick_size_steps":[{"above_price":0.005,"tick_size":0.0005}]}')
    assert T.deribit_spec_from_instrument(btc) == T.DERIBIT_OPTION_SPECS["BTC"]
    with pytest.raises(T.TransportInputError):
        T.deribit_spec_from_instrument({**rec, "kind": "future"})


def test_deribit_contract_steps_round_down():
    a = T.round_deribit_option_amount
    assert a("0.37") == D("0.3") and a(D("0.1")) == D("0.1") and a("0.05") == D("0")
    assert a("3.9", currency="ETH") == D("3") and a(D("1"), currency="ETH") == D("1") and a("0.9", currency="ETH") == D("0")
    with pytest.raises(T.TransportInputError):
        a("-0.1")
    with pytest.raises(T.TransportInputError):
        a(0.3)
    spec = T.DERIBIT_OPTION_SPECS
    assert (spec["BTC"].contract_step, spec["BTC"].min_amount, spec["ETH"].contract_step, spec["ETH"].min_amount) == \
        (D("0.1"), D("0.1"), D("1"), D("1"))


def test_deribit_instrument_name_no_leading_zero_day():
    name = T.deribit_instrument_name
    assert name("BTC", date(2026, 6, 5), 90000, "P") == "BTC-5JUN26-90000-P"
    assert name("BTC", date(2027, 3, 26), D("90000.0"), "P") == "BTC-26MAR27-90000-P"
    assert name("ETH", datetime(2026, 12, 25, 8), "3500", "C") == "ETH-25DEC26-3500-C"
    assert T.parse_deribit_instrument_name("BTC-5JUN26-90000-P") == ("BTC", date(2026, 6, 5), D(90000), "P")
    for bad in ("BTC-05JUN26-90000-P", "BTC-5Jun26-90000-P", "BTC-5JUN26-90000.5-P", "BTC-31FEB27-90000-P", "BTC-5JUN26-90000-X",
                "btc-5JUN26-90000-P", "BTC-5JUN2026-90000-P", 7):
        with pytest.raises(T.TransportInputError):
            T.parse_deribit_instrument_name(bad)
    with pytest.raises(T.TransportInputError):
        name("BTC", date(2026, 6, 5), D("90000.5"), "P")


def test_deribit_rpc_builders_exact_and_strict():
    method, params = T.build_deribit_order_params(drb_open(post_only=True))
    assert method == "private/buy"
    assert params == {"instrument_name": "BTC-26MAR27-90000-P", "amount": D("0.3"), "type": "limit", "label": DRB_CLOID,
                      "reduce_only": False, "price": D("0.0055"), "post_only": True, "reject_post_only": True}
    text = T.dumps_exact(T.deribit_rpc(method, params, 7))
    assert '"amount":0.3' in text and '"price":0.0055' in text and '"label":"' + DRB_CLOID + '"' in text
    assert text.startswith('{"jsonrpc":"2.0","id":7,"method":"private/buy"')
    m2, p2 = T.build_deribit_order_params(drb_open(side="SELL", method="private/sell", type="market", price=None, reduce_only=True,
                                                   risk_action="FLATTEN", amount=D("0.1")))
    assert m2 == "private/sell" and p2["type"] == "market" and p2["reduce_only"] is True and "price" not in p2
    for kw, code in (({"price": D("0.0053")}, "PRICE_OFF_TICK"), ({"amount": D("0.35")}, "AMOUNT_OFF_STEP"),
                     ({"instrument_name": "ETH-26MAR27-3500-P", "amount": D("0.3")}, "AMOUNT_OFF_STEP"),
                     ({"type": "market", "price": None}, "MARKET_OPENING_REFUSED"), ({"method": "private/sell"}, "METHOD_SIDE_MISMATCH"),
                     ({"label": "other"}, "LABEL_NOT_CLOID"), ({"price": 0.0055}, "PRICE_INVALID"), ({"reduce_only": None}, "REDUCE_ONLY_NOT_BOOL"),
                     ({"venue": "okx"}, "VENUE_MISMATCH"), ({"instrument_name": "SOL-26MAR27-90-P"}, "DERIBIT_CURRENCY_NOT_SUPPORTED")):
        with pytest.raises(T.TransportInputError) as e:
            T.build_deribit_order_params(drb_open(**kw))
        assert _reason(e) == code, kw
    with pytest.raises(T.TransportInputError) as e:
        T.build_deribit_order_params(drb_open(instrument_name="ETH-26MAR27-3500-P", amount=D("0")))
    assert _reason(e) == "AMOUNT_NOT_POSITIVE"
    coarse = {"BTC": T.DeribitOptionSpec("BTC", D("0.1"), D("0.5"), D("0.0001"))}    # a venue minimum above the step
    with pytest.raises(T.TransportInputError) as e:
        T.build_deribit_order_params(drb_open(), coarse)
    assert _reason(e) == "BELOW_MIN_AMOUNT"
    assert T.build_deribit_order_params(drb_open(reduce_only=True, risk_action="HALT"), coarse)[1]["amount"] == D("0.3")


def test_deribit_auth_send_lookup_cancel_flow():
    clock = [1000.0]
    t, venue, http = drb_transport(monotonic=lambda: clock[0])
    ack = t.send(drb_open())
    assert ack["accepted"] is True and ack["status"] == "open" and ack["label"] == DRB_CLOID and ack["amount"] == D("0.3")
    assert venue.auth_calls == 1
    rec = t.lookup(DRB_CLOID)
    assert rec["order_state"] == "open" and rec["direction"] == "BUY" and type(rec["filled_amount"]) is D
    assert rec["filled_amount"] == D("0") and rec["reduce_only"] is False
    lookups = [_body(r)["params"] for r in http.requests if _body(r)["method"] == "private/get_order_state_by_label"]
    assert lookups == [{"currency": "BTC", "label": DRB_CLOID}, {"currency": "ETH", "label": DRB_CLOID}]
    assert venue.auth_calls == 1                                        # token reused while it is valid
    clock[0] += 900
    assert t.lookup("apx-unknown-label") is None and venue.auth_calls == 2   # renewed a minute before expiry
    assert t.cancel(DRB_CLOID) == {"accepted": True, "status": "cancel_requested", "label": DRB_CLOID, "cancelled": 1}
    assert t.lookup(DRB_CLOID)["order_state"] == "cancelled"


def test_deribit_lookup_prefers_working_order_and_dead_is_dead():
    t, venue, _http = drb_transport()
    base = {"label": DRB_CLOID, "instrument_name": "BTC-26MAR27-90000-P", "direction": "buy", "amount": D("0.3"), "price": D("0.0055")}
    venue.orders += [{**base, "order_id": "a", "order_state": "cancelled", "filled_amount": D("0")},
                     {**base, "order_id": "b", "order_state": "open", "filled_amount": D("0.1")}]
    assert t.lookup(DRB_CLOID)["order_id"] == "b"
    venue.orders[1]["order_state"], venue.orders[1]["filled_amount"] = "rejected", D("0")
    assert t.lookup(DRB_CLOID)["status"] in T.DERIBIT_DEAD_STATES


def test_deribit_get_position_exact_net_long_and_short():
    t, venue, http = drb_transport()
    name = "BTC-26MAR27-80000-P"
    venue.position = T.parse_json_exact('{"instrument_name":"BTC-26MAR27-80000-P","size":0.3,"direction":"buy","kind":"option"}')
    pos = t.position(name)
    assert pos["net_long_amount"] == D("0.3") and type(pos["net_long_amount"]) is D and pos["net_short_amount"] == D(0)
    assert _body(http.requests[-1])["params"] == {"instrument_name": name}
    venue.position = {"instrument_name": name, "size": D("-0.2"), "direction": "sell"}
    pos = t.position(name)
    assert pos["net_long_amount"] == D(0) and pos["net_short_amount"] == D("0.2")
    venue.position = {"instrument_name": name, "size": D("0"), "direction": "zero"}
    assert t.position(name)["net_long_amount"] == D(0)
    for bad, code in (({"instrument_name": name, "size": D("0.3"), "direction": "sell"}, "DERIBIT_POSITION_DIRECTION_MISMATCH"),
                      ({"instrument_name": "BTC-26MAR27-90000-P", "size": D("0.3"), "direction": "buy"},
                       "DERIBIT_POSITION_INSTRUMENT_MISMATCH"),
                      ({"instrument_name": name, "direction": "buy"}, "DERIBIT_POSITION_INVALID")):
        venue.position = bad
        with pytest.raises(T.TransportError) as e:
            t.position(name)
        assert _reason(e) == code


def test_deribit_venue_errors_and_ambiguous_outcomes():
    t, venue, _http = drb_transport()
    venue.error = {"code": 10009, "message": "not_enough_funds"}
    ack = t.send(drb_open())
    assert ack == {"accepted": False, "status": "VENUE_REJECTED", "reasons": ["DERIBIT_ERROR_10009"]}
    for handler, code in ((lambda req: (502, "<html>bad gateway</html>"), "HTTP_502"),
                          (lambda req: (_ for _ in ()).throw(TimeoutError("timed out talking to host")), "HTTP_CLIENT_RAISED_TimeoutError"),
                          (lambda req: (200, "not json"), "RESPONSE_NOT_JSON"), (lambda req: "oops", "HTTP_RESPONSE_MALFORMED")):
        t2 = T.DeribitV2SignedTransport(client_id=DRB_ID, client_secret=DRB_SECRET, http=FakeHttp(handler), allow_network=True,
                                        env=dict(ENV["deribit"]))
        with pytest.raises(T.TransportError) as e:              # unknown outcome: the rail records SEND_UNKNOWN, never a refusal
            t2.send(drb_open())
        assert _reason(e) == code


# ===================================================================================================== MT5 bridge

def mt5_open(**kw) -> Dict[str, Any]:
    p = {"venue": "icmarkets_mt5", "action": "DEAL", "order_type": "MARKET", "symbol": "XAUUSD", "side": "BUY", "volume": D("0.05"),
         "sl": D("2300.00"), "tp": None, "magic": 52, "comment": MT5_CLOID, "cloid": MT5_CLOID, "reduce_only": False,
         "position_ticket": None, "risk_action": None}
    p.update(kw)
    return p


def mt5_reduce(cloid: str, **kw) -> Dict[str, Any]:
    p = mt5_open(cloid=cloid, comment=cloid, side="SELL", sl=None, reduce_only=True, position_ticket=123456, risk_action="FLATTEN")
    p.update(kw)
    return p


def write_heartbeat(bridge: Path, *, trade_mode="DEMO", margin_mode="HEDGING", mtime_ms=NOW_MS - 1_000, extra=None) -> Path:
    bridge.mkdir(parents=True, exist_ok=True)
    p = bridge / "heartbeat.json"
    p.write_text(json.dumps({"trade_mode": trade_mode, "margin_mode": margin_mode, **(extra or {})}), encoding="utf-8")
    os.utime(p, ns=(mtime_ms * 1_000_000, mtime_ms * 1_000_000))
    return p


def mt5_transport(bridge: Path, **kw):
    return T.Mt5BridgeTransport(bridge_dir=bridge, allow_network=True, env=dict(ENV["mt5"]), clock_ms=lambda: NOW_MS, **kw)


def test_mt5_comment_is_24_ascii_and_deterministic():
    assert len(MT5_CLOID) == 24 and T.mt5_comment(MT5_CLOID) == MT5_CLOID
    for cloid in (DRB_CLOID, "x", "a" * 64, "strategy:cycle.1"):
        c = T.mt5_comment(cloid)
        assert len(c) == T.MT5_COMMENT_LEN <= T.MT5_COMMENT_MAX and c.isascii() and c.startswith("apx") and c == T.mt5_comment(cloid)
    assert T.mt5_comment(DRB_CLOID) != T.mt5_comment(DRB_CLOID + "x")
    odd = "strat:cycle.1-abcdefghij"                                 # 24 characters, but ":" / "." cannot name a bridge file
    assert len(odd) == 24 and T.mt5_comment(odd) != odd and T.mt5_comment(odd).startswith("apx")
    for bad in ("café-cloid", "", "has space", None, 7, "a" * 65):
        with pytest.raises(T.TransportInputError):
            T.mt5_comment(bad)
    assert T.validate_mt5_comment("a" * 31) == "a" * 31
    for bad in ("a" * 32, "bad comment", "café", "a:b", "a.json"):
        with pytest.raises(T.TransportInputError):
            T.validate_mt5_comment(bad)


def test_mt5_symbol_precision_and_rounding():
    s = T.MT5_SYMBOL_SPECS
    assert (s["XAUUSD"].point, s["EURUSD"].point, s["GBPUSD"].point, s["USDJPY"].point) == \
        (D("0.01"), D("0.00001"), D("0.00001"), D("0.001"))
    assert all(x.lot_step == D("0.01") and x.min_lot == D("0.01") for x in s.values())
    assert T.round_mt5_price("2345.678", symbol="XAUUSD", side="BUY") == D("2345.67")
    assert T.round_mt5_price("2345.671", symbol="XAUUSD", side="SELL") == D("2345.68")
    assert T.round_mt5_price("151.2345", symbol="USDJPY", side="BUY") == D("151.234")
    assert T.round_mt5_price("151.2341", symbol="USDJPY", side="SELL") == D("151.235")
    assert T.round_mt5_price("1.084567", symbol="EURUSD", side="BUY") == D("1.08456")
    assert T.round_mt5_lots("0.057", symbol="XAUUSD") == D("0.05") and T.round_mt5_lots("0.009", symbol="USDJPY") == D("0")
    for call in (lambda: T.round_mt5_price(2345.6, symbol="XAUUSD", side="BUY"), lambda: T.round_mt5_lots("1", symbol="BTCUSD"),
                 lambda: T.round_mt5_price("0.001", symbol="XAUUSD", side="BUY")):
        with pytest.raises(T.TransportInputError):
            call()


def test_mt5_send_writes_one_atomic_digested_envelope(tmp_path):
    bridge = tmp_path / "bridge"
    write_heartbeat(bridge)
    t = mt5_transport(bridge)
    ack = t.send(mt5_open())
    assert ack == {"accepted": True, "status": "queued", "cloid": MT5_CLOID, "comment": MT5_CLOID}
    inbox = bridge / "inbox"
    assert sorted(p.name for p in inbox.iterdir()) == [f"{MT5_CLOID}.claim", f"{MT5_CLOID}.json"]   # no .tmp, no .bak left
    cmd = T.parse_json_exact((inbox / f"{MT5_CLOID}.json").read_bytes())
    assert cmd["schema"] == T.MT5_BRIDGE_SCHEMA and cmd["volume"] == "0.05" and cmd["sl"] == "2300" and cmd["tp"] is None
    assert cmd["comment"] == MT5_CLOID and cmd["position_ticket"] is None and cmd["created_ms"] == NOW_MS
    assert cmd["expires_ms"] == NOW_MS + 10_000 and cmd["magic"] == 52 and cmd["action"] == "DEAL"
    digest = cmd.pop("digest")
    assert digest == hashlib.sha256(T.dumps_exact(cmd).encode("utf-8")).hexdigest()
    assert t.send(mt5_open()) == {"accepted": False, "status": "ALREADY_QUEUED", "reasons": ["ALREADY_QUEUED"]}
    assert t.lookup(MT5_CLOID)["status"] == "queued"
    (inbox / f"{MT5_CLOID}.json").unlink()                            # the EA took it
    assert t.lookup(MT5_CLOID)["status"] == "in_flight"               # never "not there": no blind resend
    outbox = bridge / "outbox"
    outbox.mkdir()
    (outbox / f"{MT5_CLOID}.json").write_text('{"comment":"%s","retcode":10009,"volume_filled":0.05,"order":11,"deal":12,'
                                              '"position_ticket":77}' % MT5_CLOID, encoding="utf-8")
    rec = t.lookup(MT5_CLOID)
    assert rec["status"] == "filled" and rec["filled_amount"] == D("0.05") and type(rec["filled_amount"]) is D
    assert rec["position_ticket"] == 77
    (outbox / f"{MT5_CLOID}.json").write_text('{"comment":"other","retcode":10009}', encoding="utf-8")
    with pytest.raises(T.TransportError):
        t.lookup(MT5_CLOID)
    assert t.lookup("apx-never-sent") is None


def test_mt5_opening_gates_and_hedging_ticket_close(tmp_path):
    bridge = tmp_path / "bridge"
    t = mt5_transport(bridge)
    assert t.send(mt5_open())["status"] == "BRIDGE_HEARTBEAT_MISSING"
    write_heartbeat(bridge, mtime_ms=NOW_MS - 60_000)
    assert t.send(mt5_open())["status"] == "BRIDGE_HEARTBEAT_STALE"
    write_heartbeat(bridge, trade_mode="REAL")
    assert t.send(mt5_open())["status"] == "MT5_OWNER_POLICY_DEMO_ONLY"
    write_heartbeat(bridge, margin_mode="NETTING")
    assert t.send(mt5_open())["status"] == "MT5_MARGIN_MODE_MISMATCH"
    write_heartbeat(bridge)
    for kw, code in (({"sl": None}, "OPENING_NEEDS_STOP_LOSS"), ({"sl": D("2300.005")}, "SL_OFF_POINT"),
                     ({"volume": D("0.055")}, "VOLUME_OFF_STEP"), ({"volume": D("11")}, "ABOVE_MAX_LOT"),
                     ({"volume": 0.05}, "VOLUME_INVALID"), ({"symbol": "BTCUSD"}, "SYMBOL_NOT_SUPPORTED"),
                     ({"comment": "apx-something-else"}, "COMMENT_MISMATCH"), ({"position_ticket": 5}, "OPENING_TAKES_NO_TICKET"),
                     ({"magic": True}, "MAGIC_INVALID"), ({"action": "PENDING"}, "MT5_ACTION_UNSUPPORTED"),
                     ({"symbol": "USDJPY", "sl": D("151.2345")}, "SL_OFF_POINT")):
        assert t.send(mt5_open(**kw))["status"] == code, kw
    assert t.send(mt5_open(symbol="USDJPY", sl=D("151.235")))["accepted"] is True
    # hedging account: a close must name the position ticket; reductions skip the heartbeat and demo gates
    write_heartbeat(bridge, trade_mode="REAL", mtime_ms=NOW_MS - 600_000)
    rc = "apx" + hashlib.sha256(b"w52-mt5-close").hexdigest()[:21]
    for kw, code in (({"position_ticket": None}, "REDUCE_NEEDS_POSITION_TICKET"), ({"position_ticket": True}, "POSITION_TICKET_INVALID"),
                     ({"position_ticket": -3}, "POSITION_TICKET_INVALID"), ({"sl": D("2400")}, "REDUCE_TAKES_NO_SL_TP")):
        assert t.send(mt5_reduce(rc, **kw))["status"] == code, kw
    assert t.send(mt5_reduce(rc))["accepted"] is True
    cmd = T.parse_json_exact((bridge / "inbox" / f"{rc}.json").read_bytes())
    assert cmd["position_ticket"] == 123456 and cmd["reduce_only"] is True and cmd["expires_ms"] is None and cmd["side"] == "SELL"
    netting = mt5_transport(tmp_path / "netting", hedging_account=False)
    assert netting.send(mt5_reduce("apx" + "1" * 21, position_ticket=None))["accepted"] is True


def test_mt5_heartbeat_age_on_this_pc_clock(tmp_path):
    bridge = tmp_path / "bridge"
    t = mt5_transport(bridge)
    assert t.heartbeat_age_ms() is None                               # missing reads as stale
    write_heartbeat(bridge, mtime_ms=NOW_MS - 2_500, extra={"password": "hb-not-real"})
    assert t.heartbeat_age_ms() == 2_500 and t.heartbeat_recv_ms() == NOW_MS - 2_500
    assert t.heartbeat() == {"trade_mode": "DEMO", "margin_mode": "HEDGING"}           # secret-looking keys never come back
    off = T.Mt5BridgeTransport(bridge_dir=bridge, allow_network=True, env={}, clock_ms=lambda: NOW_MS)
    assert off.heartbeat_age_ms() is None and off.heartbeat() is None


def _make_dir_link(target: Path, link: Path) -> bool:
    try:
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(target), str(link))
        else:
            os.symlink(target, link, target_is_directory=True)
        return True
    except (OSError, ImportError, AttributeError):
        return False


def test_mt5_symlink_and_junction_rejection(tmp_path, monkeypatch):
    bridge, elsewhere = tmp_path / "bridge", tmp_path / "elsewhere"
    write_heartbeat(bridge)
    elsewhere.mkdir()
    t = mt5_transport(bridge)
    assert _make_dir_link(elsewhere, bridge / "inbox")                # a junction on Windows, a symlink elsewhere (CI: ubuntu)
    assert t.send(mt5_open())["status"] == "SYMLINK_REFUSED"
    with pytest.raises(T.TransportError) as e:
        t.lookup(MT5_CLOID)
    assert _reason(e) == "SYMLINK_REFUSED"
    assert list(elsewhere.iterdir()) == []                            # nothing written through the link
    if os.name == "nt":
        os.rmdir(bridge / "inbox")                                    # removes the junction, not its target
    else:
        (bridge / "inbox").unlink()
    real_is_link = T._is_link
    for suffix in (".claim", "heartbeat.json"):
        monkeypatch.setattr(T, "_is_link", lambda p, s=suffix: p.name.endswith(s) or real_is_link(p))
        assert t.send(mt5_open())["status"] == "SYMLINK_REFUSED", suffix
    monkeypatch.setattr(T, "_is_link", lambda p: p.name == "heartbeat.json")
    with pytest.raises(T.TransportError):
        t.heartbeat_age_ms()
    assert not (bridge / "inbox" / f"{MT5_CLOID}.json").exists()


def test_mt5_ipc_channel(tmp_path):
    sent: List[bytes] = []
    results: Dict[str, Any] = {}
    t = T.Mt5BridgeTransport(ipc_send=sent.append, ipc_lookup=results.get, allow_network=True, env=dict(ENV["mt5"]),
                             clock_ms=lambda: NOW_MS)
    assert t.send(mt5_open())["status"] == "BRIDGE_HEARTBEAT_MISSING"         # openings still need the heartbeat folder
    assert t.send(mt5_reduce(MT5_CLOID))["accepted"] is True and len(sent) == 1
    assert T.parse_json_exact(sent[0])["position_ticket"] == 123456
    assert t.lookup(MT5_CLOID) is None
    results[MT5_CLOID] = '{"comment":"%s","retcode":10006}' % MT5_CLOID
    assert t.lookup(MT5_CLOID)["status"] == "rejected"


# ===================================================================================================== Polymarket CLOB

PM_MARKET = T.PolymarketMarket(market_id="0x" + "c" * 64, yes_token_id="1" * 20, no_token_id="2" * 20)
PM_FINE = T.PolymarketMarket(market_id="wx-nyc-high", yes_token_id="3" * 20, no_token_id="4" * 20, tick_size=D("0.001"))


def pm_open(**kw) -> Dict[str, Any]:
    p = {"venue": "polymarket", "market_id": PM_MARKET.market_id, "outcome": "YES", "side": "BUY", "size": D("10"),
         "price": D("0.56"), "order_type": "GTC", "cloid": PM_CLOID, "reduce_only": False, "risk_action": None, "audit": {}}
    p.update(kw)
    return p


def pm_order_hash(order: Dict[str, Any]) -> str:
    return "0x" + hashlib.sha256(json.dumps(order, sort_keys=True).encode("utf-8")).hexdigest()


def pm_signer(order: Dict[str, Any], neg_risk: bool) -> Dict[str, str]:
    assert isinstance(neg_risk, bool) and "signature" not in order
    return {"signature": "0x" + "1b" * 65, "order_hash": pm_order_hash(order)}


class PolyVenue:
    def __init__(self):
        self.orders: Dict[str, Dict[str, Any]] = {}
        self.posts = 0
        self.post_status = 200

    def __call__(self, req):
        ts = req.headers["POLY_TIMESTAMP"]
        msg = ts + req.method + req.path + req.body.decode("utf-8")
        want = base64.urlsafe_b64encode(hmac.new(base64.urlsafe_b64decode(POLY_SECRET), msg.encode("utf-8"), hashlib.sha256).digest())
        assert req.headers["POLY_SIGNATURE"] == want.decode() and req.headers["POLY_API_KEY"] == POLY_KEY
        assert req.headers["POLY_PASSPHRASE"] == POLY_PASS and req.headers["POLY_ADDRESS"] == POLY_ADDR
        if req.method == "POST" and req.path == "/order":
            self.posts += 1
            if self.post_status != 200:
                return self.post_status, '{"error":"invalid order"}'
            body = json.loads(req.body)
            order = dict(body["order"])
            order.pop("signature")
            oid = pm_order_hash(order)
            maker, taker = int(order["makerAmount"]), int(order["takerAmount"])
            usdc, shares = (maker, taker) if order["side"] == "BUY" else (taker, maker)
            self.orders[oid] = {"id": oid, "status": "LIVE", "owner": POLY_KEY, "side": order["side"], "asset_id": order["tokenId"],
                                "original_size": str(D(shares) / D(10 ** 6)), "size_matched": "0",
                                "price": str(D(usdc) / D(shares))}
            return 200, json.dumps({"success": True, "errorMsg": "", "orderID": oid, "status": "live"})
        if req.method == "GET" and req.path.startswith("/data/order/"):
            return 200, json.dumps(self.orders.get(req.path.rsplit("/", 1)[1]))
        if req.method == "DELETE" and req.path == "/order":
            oid = json.loads(req.body)["orderID"]
            self.orders[oid]["status"] = "CANCELED"
            return 200, json.dumps({"canceled": [oid], "not_canceled": {}})
        raise AssertionError(req.path)


def pm_transport(tmp_path, venue=None, **kw):
    venue = venue or PolyVenue()
    http = FakeHttp(venue)
    args = dict(address=POLY_ADDR, api_key=POLY_KEY, api_secret=POLY_SECRET, api_passphrase=POLY_PASS,
                markets={PM_MARKET.market_id: PM_MARKET, PM_FINE.market_id: PM_FINE}, http=http, order_signer=pm_signer,
                index_path=tmp_path / "pm" / "index.json", allow_network=True, env=dict(ENV["polymarket"]), clock_s=lambda: 1_800_000_000,
                clock_ms=lambda: NOW_MS)
    args.update(kw)
    return T.PolymarketClobTransport(**args), venue, http


def test_polymarket_l2_hmac_matches_reference_vector_and_headers():
    secret = "A" * 43 + "="                                           # py-clob-client's own HMAC test vector
    assert T.polymarket_hmac_signature(secret, "1000000", "test-sign", "/orders", '{"hash": "0x123"}') == \
        "ZwAdJKvoYRlEKDkNMwd5BuwNNtg93kNaR_oU2HrfVvc="
    h = T.polymarket_l2_headers(address=POLY_ADDR, api_key=POLY_KEY, secret=POLY_SECRET, passphrase=POLY_PASS, timestamp=1_800_000_000,
                                method="DELETE", request_path="/order", body='{"orderID":"x"}')
    assert sorted(h) == ["POLY_ADDRESS", "POLY_API_KEY", "POLY_PASSPHRASE", "POLY_SIGNATURE", "POLY_TIMESTAMP"]
    want = hmac.new(base64.urlsafe_b64decode(POLY_SECRET), b'1800000000DELETE/order{"orderID":"x"}', hashlib.sha256).digest()
    assert h["POLY_SIGNATURE"] == base64.urlsafe_b64encode(want).decode() and h["POLY_TIMESTAMP"] == "1800000000"
    with pytest.raises(T.TransportInputError):
        T.polymarket_hmac_signature("not base64!", 1, "GET", "/x")


def test_polymarket_salt_is_52_bit_js_safe():
    salts = [T.polymarket_salt(f"apx{i:029x}") for i in range(500)]
    assert all(type(s) is int and 0 <= s < 2 ** 52 < 2 ** 53 for s in salts) and len(set(salts)) == 500
    assert T.polymarket_salt(PM_CLOID) == T.polymarket_salt(PM_CLOID)
    t = T.PolymarketClobTransport(address=POLY_ADDR, markets={PM_MARKET.market_id: PM_MARKET})
    order, _m, _c, _ot = t.build_order(pm_open())
    assert order["salt"] == T.polymarket_salt(PM_CLOID)
    rail_salt = int(PM_CLOID[3:16], 16)                                # the Wave 51-2 rail's own salt is used when it sends one
    assert t.build_order(pm_open(salt=rail_salt))[0]["salt"] == rail_salt
    for bad in (2 ** 52, -1, True, "123", D(5)):
        with pytest.raises(T.TransportInputError) as e:
            t.build_order(pm_open(salt=bad))
        assert _reason(e) == "SALT_INVALID"


def test_polymarket_price_bounds_ticks_and_amounts():
    r = T.round_polymarket_price
    assert r("0.567", side="BUY") == D("0.56") and r("0.561", side="SELL") == D("0.57")
    assert r("0.5675", side="BUY", tick="0.001") == D("0.567") and r("0.5671", side="SELL", tick="0.001") == D("0.568")
    assert r("0.01", side="BUY") == D("0.01") and r("0.99", side="SELL") == D("0.99")
    for px, side, tick, code in (("0.991", "SELL", "0.01", "PRICE_OUT_OF_BOUNDS"), ("0.009", "BUY", "0.01", "PRICE_OUT_OF_BOUNDS"),
                                 ("0.0095", "BUY", "0.001", "PRICE_OUT_OF_BOUNDS"), ("0.5", "BUY", "0.1", "POLY_TICK_UNSUPPORTED"),
                                 (0.5, "BUY", "0.01", "PRICE_INVALID")):
        with pytest.raises(T.TransportInputError) as e:
            r(px, side=side, tick=tick)
        assert _reason(e) == code
    assert T.polymarket_order_amounts("BUY", D("0.56"), D("10")) == (5_600_000, 10_000_000)
    assert T.polymarket_order_amounts("SELL", D("0.57"), D("10")) == (10_000_000, 5_700_000)
    assert T.polymarket_order_amounts("BUY", D("0.567"), D("12.34")) == (6_996_780, 12_340_000)
    t = T.PolymarketClobTransport(address=POLY_ADDR, markets={PM_MARKET.market_id: PM_MARKET, PM_FINE.market_id: PM_FINE})
    for kw, code in (({"price": D("0.995")}, "PRICE_OUT_OF_BOUNDS"), ({"price": D("0.005")}, "PRICE_OUT_OF_BOUNDS"),
                     ({"price": D("1")}, "PRICE_OUT_OF_BOUNDS"), ({"price": D("0.555")}, "PRICE_OFF_TICK"),
                     ({"size": D("10.005")}, "SIZE_OFF_STEP"), ({"size": D("4.99")}, "BELOW_MIN_SIZE"),
                     ({"outcome": "MAYBE"}, "OUTCOME_INVALID"), ({"market_id": "unknown"}, "POLY_MARKET_NOT_CONFIGURED"),
                     ({"order_type": "GTD"}, "ORDER_TYPE_INVALID"), ({"venue": "kalshi"}, "VENUE_MISMATCH")):
        with pytest.raises(T.TransportInputError) as e:
            t.build_order(pm_open(**kw))
        assert _reason(e) == code, kw
    order, _m, _c, _ot = t.build_order(pm_open(market_id=PM_FINE.market_id, price=D("0.555"), outcome="NO"))
    assert order["tokenId"] == PM_FINE.no_token_id and order["makerAmount"] == "5550000" and order["takerAmount"] == "10000000"


def test_polymarket_reductions_sell_only_openings_buy_only():
    t = T.PolymarketClobTransport(address=POLY_ADDR, markets={PM_MARKET.market_id: PM_MARKET})
    for kw, code in (({"reduce_only": True, "side": "BUY"}, "REDUCE_MUST_BE_SELL"), ({"side": "SELL"}, "OPENING_MUST_BE_BUY"),
                     ({"reduce_only": "true"}, "REDUCE_ONLY_NOT_BOOL")):
        with pytest.raises(T.TransportInputError) as e:
            t.build_order(pm_open(**kw))
        assert _reason(e) == code
    order, _m, _c, _ot = t.build_order(pm_open(reduce_only=True, side="SELL", size=D("2.5"), price=D("0.57"), risk_action="FLATTEN"))
    assert order["side"] == "SELL" and order["makerAmount"] == "2500000" and order["takerAmount"] == "1425000"


def test_polymarket_send_lookup_cancel_with_durable_index(tmp_path):
    t, venue, http = pm_transport(tmp_path)
    ack = t.send(pm_open())
    assert ack["accepted"] is True and ack["status"] == "live" and ack["reasons"] == [] and "owner" not in ack
    post = http.requests[0]
    body = json.loads(post.body)
    assert post.path == "/order" and body["owner"] == POLY_KEY and body["orderType"] == "GTC"
    o = body["order"]
    assert (o["makerAmount"], o["takerAmount"], o["side"], o["salt"], o["taker"]) == \
        ("5600000", "10000000", "BUY", T.polymarket_salt(PM_CLOID), T.POLY_ZERO_ADDRESS)
    assert (o["maker"], o["signer"], o["tokenId"], o["feeRateBps"], o["signatureType"]) == (POLY_ADDR, POLY_ADDR, "1" * 20, "0", 0)
    index = json.loads((tmp_path / "pm" / "index.json").read_text(encoding="utf-8"))
    assert index["entries"][PM_CLOID]["state"] == "ACKED" and index["entries"][PM_CLOID]["order_id"] == ack["order_id"]
    rec = t.lookup(PM_CLOID)
    assert rec["status"] == "live" and rec["filled_amount"] == D("0") and type(rec["filled_amount"]) is D
    assert rec["original_size"] == D("10") and rec["price"] == D("0.56") and "owner" not in rec
    assert t.send(pm_open())["status"] == "ALREADY_AT_VENUE" and venue.posts == 1    # asked first: no second POST
    assert t.lookup("apx-never-sent") is None
    assert t.cancel(PM_CLOID)["status"] == "canceled" and t.lookup(PM_CLOID)["status"] == "canceled"
    venue.post_status = 400
    rc = "apx" + "e" * 29
    ack = t.send(pm_open(cloid=rc))
    assert ack == {"accepted": False, "status": "VENUE_REJECTED", "reasons": ["VENUE_REJECTED_HTTP_400"]}
    assert t.lookup(rc) == {"venue": "polymarket", "cloid": rc, "status": "rejected", "filled_amount": D(0)}


def test_polymarket_index_symlink_refused(tmp_path, monkeypatch):
    t, venue, _http = pm_transport(tmp_path)
    monkeypatch.setattr(T, "_is_link", lambda p: p.name == "index.json")
    assert t.send(pm_open())["status"] == "SYMLINK_REFUSED" and venue.posts == 0
    with pytest.raises(T.TransportError) as e:
        t.lookup(PM_CLOID)
    assert _reason(e) == "SYMLINK_REFUSED"


def test_polymarket_unresolved_and_damaged_index_fail_closed(tmp_path):
    def boom(req):
        if req.method == "POST":
            raise ConnectionResetError("peer reset")
        return 200, "null"
    t, _venue, _http = pm_transport(tmp_path, venue=boom, order_signer=lambda order, neg: {"signature": "0x" + "1b" * 65})
    with pytest.raises(T.TransportError) as e:
        t.send(pm_open())
    assert _reason(e) == "HTTP_CLIENT_RAISED_ConnectionResetError"
    with pytest.raises(T.LookupUnresolved):                            # no order id known: never "not there"
        t.lookup(PM_CLOID)
    assert t.send(pm_open())["status"] == "SEND_UNRESOLVED"
    t2, _v2, _h2 = pm_transport(tmp_path / "second", venue=boom)
    with pytest.raises(T.TransportError):
        t2.send(pm_open())
    assert t2.lookup(PM_CLOID) is None                                 # the hash is known and the CLOB never got it
    idx = tmp_path / "pm" / "index.json"
    idx.write_bytes(b"\x00" * 16)
    (idx.parent / "index.json.bak").write_bytes(b"{half")
    assert t.send(pm_open(cloid="apx" + "f" * 29))["status"] == "POLY_INDEX_UNREADABLE"
    with pytest.raises(T.TransportError):
        t.lookup(PM_CLOID)


# ===================================================================================================== Kalshi

def ks_open(**kw) -> Dict[str, Any]:
    p = {"venue": "kalshi", "market_id": "KXHIGHNY-26DEC03-B45.5", "outcome": "YES", "side": "BUY", "size": D("10"), "price": D("0.56"),
         "order_type": "GTC", "cloid": KS_CLOID, "reduce_only": False, "risk_action": None, "audit": {}, "client_order_id": KS_CLOID,
         "count": 10, "price_cents": 56}
    p.update(kw)
    return p


def test_kalshi_exact_cents_and_fee_formula():
    assert T.kalshi_price_cents(D("0.56")) == 56 and T.kalshi_price_cents("0.01") == 1 and T.kalshi_price_cents("0.99") == 99
    for bad, code in (("0.565", "PRICE_NOT_WHOLE_CENT"), ("0", "PRICE_OUT_OF_BOUNDS"), ("1.00", "PRICE_OUT_OF_BOUNDS"),
                      (0.56, "PRICE_INVALID"), (True, "PRICE_INVALID")):
        with pytest.raises(T.TransportInputError) as e:
            T.kalshi_price_cents(bad)
        assert _reason(e) == code
    assert T.kalshi_fee_cents(100, 50) == 175 and T.kalshi_fee(100, "0.50") == D("1.75")
    assert T.kalshi_fee_cents(1, 50) == 2 and T.kalshi_fee(1, "0.50") == D("0.02")      # 1.75 cents rounds UP
    assert T.kalshi_fee_cents(10, 1) == 1 and T.kalshi_fee_cents(7, 33) == 11
    for c in range(1, 41):
        for p in range(1, 100):
            exact = Fraction(7, 100) * c * Fraction(p, 100) * Fraction(100 - p, 100)       # dollars
            assert T.kalshi_fee_cents(c, p) == math.ceil(exact * 100), (c, p)
            assert T.kalshi_fee_cents(c, p) <= math.ceil(Fraction(7, 100) * c * 25)
    for bad in ((0, 50), (True, 50), (10, 0), (10, 100), (10, D(50))):
        with pytest.raises(T.TransportInputError):
            T.kalshi_fee_cents(*bad)


def test_kalshi_order_body_rules():
    body = T.build_kalshi_order_body(ks_open())
    assert body == {"ticker": "KXHIGHNY-26DEC03-B45.5", "client_order_id": KS_CLOID, "side": "yes", "action": "buy", "count": 10,
                    "type": "limit", "yes_price": 56, "reduce_only": False}
    close = T.build_kalshi_order_body(ks_open(outcome="NO", side="SELL", reduce_only=True, price=D("0.40"), price_cents=40))
    assert close["side"] == "no" and close["action"] == "sell" and close["no_price"] == 40 and close["reduce_only"] is True
    for kw, code in (({"reduce_only": True}, "REDUCE_MUST_BE_SELL"), ({"side": "SELL"}, "OPENING_MUST_BE_BUY"),
                     ({"size": D("10.5")}, "COUNT_NOT_WHOLE_CONTRACTS"), ({"count": 9}, "COUNT_MISMATCH"),
                     ({"price_cents": 55}, "PRICE_CENTS_MISMATCH"), ({"client_order_id": "other"}, "CLIENT_ORDER_ID_INVALID"),
                     ({"cloid": "has:colon", "client_order_id": "has:colon"}, "CLIENT_ORDER_ID_INVALID"),
                     ({"market_id": "bad ticker"}, "TICKER_INVALID"), ({"price": D("0.565")}, "PRICE_NOT_WHOLE_CENT")):
        with pytest.raises(T.TransportInputError) as e:
            T.build_kalshi_order_body(ks_open(**kw))
        assert _reason(e) == code, kw


def test_kalshi_signing_send_lookup_cancel(tmp_path):
    signed: List[bytes] = []

    def signer(msg: bytes) -> str:
        signed.append(msg)
        return base64.b64encode(hashlib.sha256(b"k" + msg).digest()).decode()

    orders: List[Dict[str, Any]] = [{"order_id": f"o-{i}", "client_order_id": f"other-{i}", "ticker": "X", "status": "resting",
                                     "fill_count": 0} for i in range(3)]

    def venue(req):
        ts = req.headers["KALSHI-ACCESS-TIMESTAMP"]
        assert req.headers["KALSHI-ACCESS-KEY"] == KALSHI_KEY
        assert req.headers["KALSHI-ACCESS-SIGNATURE"] == signer(f"{ts}{req.method}{req.path.split('?')[0]}".encode())
        if req.method == "POST":
            b = _body(req)
            if any(o["client_order_id"] == b["client_order_id"] for o in orders):
                return 409, '{"error":{"code":"order_already_exists"}}'
            orders.append({"order_id": "o-mine", "client_order_id": b["client_order_id"], "ticker": b["ticker"], "status": "resting",
                           "side": b["side"], "action": b["action"], "fill_count": 0, "user_id": "u", "yes_price": b["yes_price"]})
            return 201, json.dumps({"order": orders[-1]})
        if req.method == "GET":
            q = dict(p.split("=", 1) for p in req.path.split("?", 1)[1].split("&"))
            start, limit = int(q.get("cursor", "0")), int(q["limit"])
            page = orders[start:start + limit]
            nxt = str(start + limit) if start + limit < len(orders) else ""
            return 200, json.dumps({"orders": page, "cursor": nxt})
        if req.method == "DELETE":
            mine = next(o for o in orders if o["order_id"] == req.path.rsplit("/", 1)[1])
            mine["status"] = "canceled"
            return 200, json.dumps({"order": mine, "reduced_by": 10})
        raise AssertionError(req.method)

    http = FakeHttp(venue)
    t = T.KalshiRestTransport(key_id=KALSHI_KEY, signer=signer, http=http, allow_network=True, env=dict(ENV["kalshi"]),
                              clock_ms=lambda: NOW_MS, page_limit=2)
    ack = t.send(ks_open())
    assert ack["accepted"] is True and ack["status"] == "resting" and ack["client_order_id"] == KS_CLOID and "user_id" not in ack
    assert signed[-1] == f"{NOW_MS}POST/trade-api/v2/portfolio/orders".encode()
    assert http.requests[-1].path == T.KALSHI_ORDERS_PATH and _body(http.requests[-1])["yes_price"] == 56
    assert t.send(ks_open()) == {"accepted": False, "status": "VENUE_REJECTED", "reasons": ["DUPLICATE_CLIENT_ORDER_ID"]}
    fresh = T.KalshiRestTransport(key_id=KALSHI_KEY, signer=signer, http=http, allow_network=True, env=dict(ENV["kalshi"]),
                                  clock_ms=lambda: NOW_MS, page_limit=2)
    rec = fresh.lookup(KS_CLOID)                                       # a new process pages until it finds the id
    assert rec["order_id"] == "o-mine" and rec["filled_amount"] == D(0) and type(rec["filled_amount"]) is D
    gets = [r for r in http.requests if r.method == "GET"]
    assert gets[0].path == T.KALSHI_ORDERS_PATH + "?limit=2" and "cursor=2" in gets[1].path
    assert all(m.endswith(b"GET/trade-api/v2/portfolio/orders") for m in signed if b"GET" in m)   # query never signed
    assert t.lookup("apx-never-sent") is None
    short = T.KalshiRestTransport(key_id=KALSHI_KEY, signer=signer, http=http, allow_network=True, env=dict(ENV["kalshi"]),
                                  clock_ms=lambda: NOW_MS, page_limit=1, max_lookup_pages=2)
    with pytest.raises(T.LookupUnresolved):
        short.lookup("apx-never-sent")
    assert t.cancel(KS_CLOID)["status"] == "canceled"
    assert http.requests[-1].method == "DELETE" and http.requests[-1].path == T.KALSHI_ORDERS_PATH + "/o-mine"
    broken = T.KalshiRestTransport(key_id=KALSHI_KEY, signer=lambda m: (_ for _ in ()).throw(ValueError("no key")), http=http,
                                   allow_network=True, env=dict(ENV["kalshi"]))
    n = len(http.requests)
    assert broken.send(ks_open(cloid="apx-two", client_order_id="apx-two"))["status"] == "SIGNER_RAISED_ValueError"
    assert len(http.requests) == n


# ===================================================================================================== the gate, for all four

def _all_transports(tmp_path, env_for, allow_network=True, with_client=True):
    calls: List[Any] = []

    def recorder(req):
        calls.append(req)
        return 500, ""

    http = recorder if with_client else None
    bridge = tmp_path / "bridge"
    out = {
        "deribit": (T.DeribitV2SignedTransport(client_id=DRB_ID, client_secret=DRB_SECRET, http=http, allow_network=allow_network,
                                               env=env_for("deribit")), drb_open()),
        "mt5": (T.Mt5BridgeTransport(bridge_dir=bridge if with_client else None, allow_network=allow_network, env=env_for("mt5"),
                                     clock_ms=lambda: NOW_MS), mt5_reduce(MT5_CLOID)),
        "polymarket": (T.PolymarketClobTransport(address=POLY_ADDR, api_key=POLY_KEY, api_secret=POLY_SECRET, api_passphrase=POLY_PASS,
                                                 markets={PM_MARKET.market_id: PM_MARKET}, http=http, order_signer=pm_signer,
                                                 index_path=tmp_path / "pm.json", allow_network=allow_network,
                                                 env=env_for("polymarket")), pm_open()),
        "kalshi": (T.KalshiRestTransport(key_id=KALSHI_KEY, signer=lambda m: "c2ln", http=http, allow_network=allow_network,
                                         env=env_for("kalshi")), ks_open()),
    }
    return out, calls, bridge


@pytest.mark.parametrize("env_value", [None, "", "0", "true", "yes", "1 ", " 1", "01", "TRUE"])
def test_disarmed_unless_flag_is_exactly_one(tmp_path, env_value):
    def env_for(venue):
        flag = next(iter(ENV[venue]))
        return {} if env_value is None else {flag: env_value}
    transports, calls, bridge = _all_transports(tmp_path, env_for)
    for name, (t, payload) in transports.items():
        assert t.armed is False
        assert t.send(payload) == {"accepted": False, "status": "TRANSPORT_DISARMED", "reasons": ["TRANSPORT_DISARMED"]}, name
        with pytest.raises(T.TransportBlocked) as e:
            t.lookup(payload["cloid"])
        assert _reason(e) == "TRANSPORT_DISARMED"
    with pytest.raises(T.TransportBlocked):
        transports["deribit"][0].position("BTC-26MAR27-90000-P")
    assert transports["mt5"][0].heartbeat_age_ms() is None
    assert calls == [] and not bridge.exists() and not (tmp_path / "pm.json").exists()


def test_network_not_allowed_and_no_client_hard_blocks(tmp_path):
    transports, calls, bridge = _all_transports(tmp_path, lambda v: dict(ENV[v]), allow_network=False)
    for name, (t, payload) in transports.items():
        assert t.armed is True and t.send(payload)["status"] == "NETWORK_NOT_ALLOWED", name
        with pytest.raises(T.TransportBlocked):
            t.lookup(payload["cloid"])
    transports, calls2, bridge2 = _all_transports(tmp_path / "b", lambda v: dict(ENV[v]), with_client=False)
    for name, (t, payload) in transports.items():
        assert t.send(payload)["status"] == "NO_CLIENT_INJECTED", name
    assert calls == calls2 == [] and not bridge.exists() and not bridge2.exists()
    for cls in (T.DeribitV2SignedTransport, T.Mt5BridgeTransport, T.PolymarketClobTransport, T.KalshiRestTransport):
        t = cls()                                                       # the defaults: disarmed, offline, no client
        assert t.allow_network is False and t.armed is False and t.block_reason() == "TRANSPORT_DISARMED"
        with pytest.raises(T.TransportInputError):
            cls(allow_network="yes")
    env = dict(ENV["kalshi"])
    t = T.KalshiRestTransport(key_id=KALSHI_KEY, signer=lambda m: "c2ln", http=lambda r: (500, ""), allow_network=True, env=env)
    assert t.block_reason() is None
    env["APEX_KALSHI_TRANSPORT_ARMED"] = "0"                           # read on every call: disarming takes effect at once
    assert t.send(ks_open())["status"] == "TRANSPORT_DISARMED"
    assert T.PolymarketClobTransport(address=POLY_ADDR, api_key=POLY_KEY, api_secret=POLY_SECRET, api_passphrase=POLY_PASS,
                                     http=lambda r: (500, ""), index_path=tmp_path / "i.json", allow_network=True,
                                     env=dict(ENV["polymarket"])).block_reason() == "NO_ORDER_SIGNER"


# ===================================================================================================== secrets

def test_zero_secret_leakage_across_all_four(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    seen: List[Any] = []
    # Deribit: auth, an order, a lookup, a position, and a venue error that echoes the secret back
    t, venue, http = drb_transport()
    venue.position = {"instrument_name": "BTC-26MAR27-90000-P", "size": D("0.3"), "direction": "buy"}
    seen += [t, t.send(drb_open()), t.lookup(DRB_CLOID), t.position("BTC-26MAR27-90000-P"), *http.requests]
    venue.error = {"code": 13004, "message": "invalid_credentials " + DRB_SECRET + " " + DRB_TOKEN}
    seen.append(t.send(drb_open(cloid="apx-2", label="apx-2")))
    # MT5
    bridge = tmp_path / "bridge"
    write_heartbeat(bridge, extra={"password": "hb-not-real", "login": 5})
    m = mt5_transport(bridge)
    seen += [m, m.send(mt5_open()), m.lookup(MT5_CLOID), m.heartbeat()]
    # Polymarket, including a venue error text that echoes the key
    p, pv, ph = pm_transport(tmp_path)
    seen += [p, p.send(pm_open()), p.lookup(PM_CLOID), *ph.requests]
    p2, _pv2, _ph2 = pm_transport(tmp_path / "x", venue=lambda req: (200, json.dumps(
        {"success": False, "errorMsg": "bad owner " + POLY_KEY + " / " + POLY_PASS, "orderID": ""})))
    seen.append(p2.send(pm_open()))
    # Kalshi
    k = T.KalshiRestTransport(key_id=KALSHI_KEY, signer=lambda msg: "c2ln", allow_network=True, env=dict(ENV["kalshi"]),
                              http=FakeHttp(lambda req: (201, json.dumps({"order": {
                                  "order_id": "o1", "client_order_id": KS_CLOID, "status": "resting", "fill_count": 0,
                                  "ticker": "key " + KALSHI_KEY}}))))
    seen += [k, k.send(ks_open())]
    errors = []
    for call in (lambda: T.DeribitV2SignedTransport(client_id=DRB_ID, client_secret=DRB_SECRET, allow_network=True, env=dict(
            ENV["deribit"]), http=lambda r: (_ for _ in ()).throw(RuntimeError("POST with " + DRB_SECRET))).send(drb_open()),
                 lambda: p.lookup("bad cloid")):
        with pytest.raises(T.TransportError) as e:
            call()
        errors += [str(e.value), repr(e.value)]
    returned = "\n".join([repr(x) for x in seen] + [str(x) for x in seen] + errors + [caplog.text])
    written = "\n".join(f.read_text(encoding="utf-8", errors="replace") for f in tmp_path.rglob("*")
                        if f.is_file() and f.name != "heartbeat.json")              # heartbeat.json is the EA's file, written above
    assert written and "index.json" in {f.name for f in tmp_path.rglob("*")}
    for s in SECRETS:
        assert s not in returned and s not in written, s
    assert "hb-not-real" not in returned
    assert "***" in repr(t) and POLY_ADDR not in repr(p)
    assert seen[-1]["ticker"] == "key ***"
    for obj in (t, m, p, k, T._Secret("x" * 12, "X")):
        with pytest.raises(TypeError):
            pickle.dumps(obj)
        with pytest.raises(TypeError):
            copy.deepcopy(obj)


def test_scrub_drops_every_auth_field():
    doc = {"client_secret": 1, "refresh_token": 2, "access_token": 3, "passphrase": 4, "api_key": 5, "POLY_API_KEY": 6,
           "POLY_SIGNATURE": 7, "POLY_PASSPHRASE": 8, "KALSHI-ACCESS-KEY": 9, "KALSHI-ACCESS-SIGNATURE": 10, "private_key": 11,
           "Authorization": 12, "owner": 13, "nested": [{"X-Api-Key": 14, "token_id": "keep", "note": "has sekret-value-1 inside"}],
           "instrument_name": "BTC-5JUN26-90000-P", "POLY_ADDRESS": "kept", "filled_amount": D("0.1")}
    out = T.scrub(doc, ["sekret-value-1"])
    assert out == {"nested": [{"token_id": "keep", "note": "has *** inside"}], "instrument_name": "BTC-5JUN26-90000-P",
                   "POLY_ADDRESS": "kept", "filled_amount": D("0.1")}
    r = repr(T.HttpRequest("POST", "https://h/x?secret=1", "/x?secret=1", {"POLY_API_KEY": POLY_KEY}, b"body"))
    assert POLY_KEY not in r and "secret=1" not in r and "POLY_API_KEY" in r


# ===================================================================================================== exact numbers and the module itself

def test_decimal_strictness_everywhere():
    assert T.dec("0.1") == D("0.1") and T.dec(5) == D(5) and T.dec(D("1E+3")) == D(1000)
    for bad, code in ((0.1, "X_INVALID"), (True, "X_INVALID"), (None, "X_INVALID"), ("NaN", "X_INVALID"), ("Infinity", "X_INVALID"),
                      (D("Infinity"), "X_NOT_FINITE"), ("1e25", "X_OUT_OF_RANGE"), ("1e-25", "X_OUT_OF_RANGE"),
                      ("1" * 35, "X_OUT_OF_RANGE"), (10 ** 40, "X_OUT_OF_RANGE"), ("0x10", "X_INVALID"), ("1_000", "X_INVALID")):
        with pytest.raises(T.TransportInputError) as e:
            T.dec(bad, "x")
        assert _reason(e) == code, bad
    assert T.dumps_exact({"a": D("0.10"), "b": [1, True, None, "s"], "c": D("1E+2")}) == '{"a":0.1,"b":[1,true,null,"s"],"c":100}'
    with pytest.raises(T.TransportInputError) as e:
        T.dumps_exact({"a": 0.1})
    assert _reason(e) == "FLOAT_REFUSED"
    doc = T.parse_json_exact('{"x":0.1,"y":[1.5e-3],"z":3}')
    assert doc == {"x": D("0.1"), "y": [D("0.0015")], "z": 3} and type(doc["x"]) is D and type(doc["z"]) is int
    for raw in ('{"x":NaN}', '{"x":Infinity}', b"\xff", 5):
        with pytest.raises(T.TransportError):
            T.parse_json_exact(raw)


def test_module_flags_imports_and_live_boundary():
    assert T.LIVE_ORDER_CAPABLE is False and T.EXECUTION_MODE == "DISARMED_TRANSPORT"
    assert T.COUNSEL_ELIGIBILITY_REQUIRED is True and T.OWNER_MT5_POLICY_DISARMED_DEFAULT is True
    src = MODULE.read_text(encoding="utf-8")
    tree = ast.parse(src)
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0
            imported.add(node.module)
            if node.module == "apex":
                assert [a.name for a in node.names] == ["fsutil"]
    forbidden = {"socket", "ssl", "http", "urllib.request", "requests", "httpx", "aiohttp", "websocket", "websockets", "asyncio",
                 "subprocess", "ctypes", "pickle", "importlib", "runpy"}
    for mod in imported:
        top = mod.split(".")[0]
        assert mod not in forbidden and top not in forbidden - {"urllib"}, mod
        assert top == "apex" or top in sys.stdlib_module_names, mod
    assert {m for m in imported if m.startswith("apex")} == {"apex"}
    assert "urllib.parse" in imported and not any(m.startswith("urllib.") and m != "urllib.parse" for m in imported)
    from tests.test_live_reachability import compute_live_reachable
    assert "apex/live/deribit_mt5_pred_transports.py" not in compute_live_reachable(ROOT)
