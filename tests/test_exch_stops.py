"""apex/live/exch_stops.py: protective stops resting on the exchange. No network: a stand-in exchange that keeps its own open-order
list, and for the wire format a real ccxt hyperliquid object pointed at the TESTNET with a throwaway key and every send recorded."""
from __future__ import annotations

import json

import ccxt
import pandas as pd
import pytest

from apex.live import exch_stops as xs
from apex.live import mainnet as M
from apex.live import testnet_check as tc

NOW = pd.Timestamp("2026-11-17 12:25")
ON = {"exch_stops": True, "exch_stop_pct": 0.20}


@pytest.fixture(autouse=True)
def here(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    def boom(*a, **k):
        raise AssertionError("a test tried to use the network")
    monkeypatch.setattr(ccxt.hyperliquid, "fetch", boom)
    monkeypatch.setattr("requests.post", boom)
    monkeypatch.setattr("requests.Session.request", boom)
    return tmp_path


class FakeHL:
    """Hyperliquid as exch_stops sees it through ccxt: an open-order list per dex, an order call that rests a trigger order, a cancel by
    client id. Every call is logged in order."""

    def __init__(self):
        self.open, self.log = [], []
        self.reject, self.timeout_landed, self.timeout_lost, self.cancel_fails = {}, set(), set(), set()
        self.read_fails = False

    def coin_to_market_id(self, coin):
        return (coin.replace(":", "-").upper() if ":" in coin else coin) + "/USDC:USDC"

    def _coin(self, sym):
        base = sym.split("/")[0]
        return "xyz:" + base[4:] if base.startswith("XYZ-") else base

    def amount_to_precision(self, sym, q):
        return f"{round(float(q), 4):.4f}"

    def price_to_precision(self, sym, p):
        return f"{float(p):.5g}"

    def fetch_open_orders(self, symbol=None, since=None, limit=None, params=None):
        dex = (params or {}).get("dex", "")
        self.log.append(("read", dex))
        if self.read_fails:
            raise ccxt.NetworkError("no answer")
        return [{"clientOrderId": r.get("cloid"), "info": dict(r)} for r in self.open if (r["coin"].split(":")[0] if ":" in r["coin"] else "") == dex]

    def create_order(self, sym, type_, side, amount, price, params):
        coin = self._coin(sym)
        assert type_ == "market" and params["reduceOnly"] is True and float(params["stopLossPrice"]) == float(price) and params["slippage"] == "0.1"
        assert xs.is_stop_cloid(params["clientOrderId"])
        self.log.append(("place", coin, side, float(amount), float(price), params["clientOrderId"]))
        if coin in self.reject:
            raise ccxt.InvalidOrder(self.reject[coin])
        if coin in self.timeout_lost:
            raise ccxt.RequestTimeout("timed out")
        self.open.append({"coin": coin, "cloid": params["clientOrderId"], "side": "B" if side == "buy" else "A", "sz": str(amount), "triggerPx": str(price),
                          "isTrigger": True, "reduceOnly": True, "orderType": "Stop Market"})
        if coin in self.timeout_landed:
            raise ccxt.RequestTimeout("timed out")
        return {"status": "waitingForTrigger"}

    def cancel_orders(self, ids, symbol, params):
        coin, cloids = self._coin(symbol), list(params["clientOrderId"])
        assert ids == [] and cloids
        self.log.append(("cancel", coin, cloids))
        if coin in self.cancel_fails:
            raise ccxt.ExchangeError("cancel refused")
        self.open = [r for r in self.open if r.get("cloid") not in cloids]
        return [{"status": "success"}]

    def sends(self):
        return [e for e in self.log if e[0] != "read"]


class V:
    def __init__(self, ex=None):
        self.ex = ex or FakeHL()


def run(v, pos, mids, cfg=ON, state="s", now=NOW, **k):
    return xs.sync(v, pos, mids, cfg, state=state, now=now, **k)


# ------------------------------------------------------------------------------------------------ ids and the order's shape
def test_a_stop_id_is_deterministic_and_told_from_every_other_id():
    a = xs.stop_cloid("BTC", -1, 0.01, 80000.0)
    assert a == xs.stop_cloid("BTC", -1, 0.01, 80000.0) and len(a) == 34 and xs.is_stop_cloid(a) and xs.is_stop_cloid(a.upper().replace("0X", "0x"))
    assert a != xs.stop_cloid("BTC", -1, 0.011, 80000.0) != xs.stop_cloid("ETH", -1, 0.01, 80000.0)
    from apex.desk.execution import _cloid
    for other in (_cloid("hlcore-2026-11-17-2026111712", "BTC", "perp"), "0x" + "0" * 32, a[:-1], a + "0", None, 5, "0x" + "g" * 32, xs.STOP_PREFIX):
        assert not xs.is_stop_cloid(other)


def test_only_a_reduce_only_market_stop_loss_under_a_stop_id_is_a_stop_order():
    c = xs.stop_cloid("BTC", -1, 0.01, 80000.0)
    good = {"a": 3, "b": False, "p": "72000", "s": "0.01", "r": True, "t": {"trigger": {"isMarket": True, "triggerPx": "80000", "tpsl": "sl"}}, "c": c}
    assert xs.is_stop_order(good) and not xs.plain_order(good)
    assert xs.plain_order({"a": 3, "b": True, "p": "1", "s": "1", "r": False, "t": {"limit": {"tif": "Ioc"}}})
    for change in ({"r": False}, {"r": 1}, {"c": "0x" + "1" * 32}, {"c": None},
                   {"t": {"trigger": {"isMarket": True, "triggerPx": "80000", "tpsl": "tp"}}},      # a take-profit
                   {"t": {"trigger": {"isMarket": False, "triggerPx": "80000", "tpsl": "sl"}}},     # a stop that rests as a limit: may never fill
                   {"t": {"limit": {"tif": "Gtc"}}}, {"t": {"trigger": {"isMarket": True, "triggerPx": "80000", "tpsl": "sl"}, "limit": {"tif": "Gtc"}}}, {"t": None}):
        assert not xs.is_stop_order({**good, **change})
    assert not xs.is_stop_order(None) and not xs.plain_order(None) and not xs.plain_order({"t": {"trigger": {}}}) and not xs.plain_order({})


def test_the_distance_is_wide_by_default_and_a_config_outside_ten_to_fifty_percent_is_refused():
    assert xs.pct_of({}) == 0.20 and xs.pct_of({"exch_stop_pct": 0.3}) == 0.3
    for bad in (0.05, 0.02, 0.6, 20, -0.2, float("nan"), "wide", None, True):
        with pytest.raises(ValueError):
            xs.pct_of({"exch_stop_pct": bad})


def test_plan_puts_the_stop_below_a_long_and_above_a_short():
    p = xs.plan({"BTC": 0.01, "ETH": -2.0, "DOGE": 0.0, "NOPX": 5.0}, {"BTC": 100000.0, "ETH": 3000.0, "DOGE": 0.2}, 0.20)
    assert [(w.coin, w.side, w.qty, w.trigger) for w in p] == [("BTC", -1, 0.01, pytest.approx(80000.0)), ("ETH", 1, 2.0, pytest.approx(3600.0))]


# ------------------------------------------------------------------------------------------------ the wire format, from the real ccxt
BTC = {"id": "3", "baseId": "3", "symbol": "BTC/USDC:USDC", "base": "BTC", "quote": "USDC", "settle": "USDC", "baseName": "BTC",
       "type": "swap", "spot": False, "swap": True, "future": False, "option": False, "linear": True, "inverse": False, "contract": True,
       "contractSize": 1.0, "active": True, "precision": {"amount": 1e-05, "price": 1.0},
       "limits": {"cost": {"min": 10.0}, "amount": {}, "price": {}, "leverage": {"max": 40}}, "info": {"szDecimals": 5, "name": "BTC", "baseId": 3}}


def real_testnet_ccxt():
    """ccxt 4.5.45's own hyperliquid class, on the testnet, a throwaway key, markets from a stub, the exchange's side played by a list."""
    addr, key = tc.throwaway_key()

    def factory(cfg):
        ex = ccxt.hyperliquid(cfg)
        ex.fetch_markets = lambda params={}: [dict(BTC)]
        ex.fetch_currencies = lambda params={}: {}
        return ex
    ex = tc.make_exchange(addr, key, factory)
    tc.require_testnet(ex)
    ex.load_markets()
    book, sent, reads = [], [], []

    def exchange(request, *a, **k):
        act = json.loads(json.dumps(request["action"]))
        sent.append(act)
        if act["type"] == "order":
            for o in act["orders"]:
                book.append({"children": [], "cloid": o["c"], "coin": "BTC", "isPositionTpsl": False, "isTrigger": True, "limitPx": o["p"], "oid": 100 + len(book),
                             "orderType": "Stop Market", "origSz": o["s"], "reduceOnly": o["r"], "side": "B" if o["b"] else "A", "sz": o["s"], "tif": None,
                             "timestamp": 1763382300000, "triggerCondition": "Price below " + o["t"]["trigger"]["triggerPx"], "triggerPx": o["t"]["trigger"]["triggerPx"]})
            return {"status": "ok", "response": {"type": "order", "data": {"statuses": ["waitingForTrigger" for _ in act["orders"]]}}}
        gone = {c["cloid"] for c in act["cancels"]}
        book[:] = [r for r in book if r["cloid"] not in gone]
        return {"status": "ok", "response": {"type": "cancel", "data": {"statuses": ["success" for _ in act["cancels"]]}}}

    def info(request, *a, **k):
        reads.append(dict(request))
        if request["type"] == "frontendOpenOrders":
            return [dict(r) for r in book] if not request.get("dex") else []
        raise AssertionError(request)                      # anything else ccxt asks on its own (it swallows the failure)
    ex.privatePostExchange, ex.publicPostInfo = exchange, info
    return ex, addr, book, sent, reads


def test_through_the_real_ccxt_a_stop_is_one_reduce_only_sl_market_trigger_and_is_cancelled_by_its_id():
    ex, addr, book, sent, reads = real_testnet_ccxt()
    v = V(ex)
    out = run(v, {"BTC": 0.01234}, {"BTC": 76000.0})
    assert out["placed"] == ["BTC"] and not out["failed"] and len(sent) == 1
    act = sent[0]
    o = act["orders"][0]
    cloid = xs.stop_cloid("BTC", -1, 0.01234, 60800.0)
    assert act == {"type": "order", "grouping": "na", "orders": [
        {"a": 3, "b": False, "p": "54720", "s": "0.01234", "r": True, "t": {"trigger": {"isMarket": True, "triggerPx": "60800", "tpsl": "sl"}}, "c": cloid}]}
    assert xs.is_stop_order(o)
    assert {r["type"] for r in reads if r["type"] != "userAbstraction"} == {"frontendOpenOrders"} and all(r["user"] == addr for r in reads if r["type"] == "frontendOpenOrders")
    assert {r.get("dex", "") for r in reads if r["type"] == "frontendOpenOrders"} == {"", "xyz"}          # both order lists, every time
    assert out["resting"]["BTC"] == {"coin": "BTC", "cloid": cloid, "side": -1, "qty": 0.01234, "trigger": 60800.0}
    assert run(v, {"BTC": 0.01234}, {"BTC": 76500.0})["kept"] == ["BTC"] and len(sent) == 1               # read back through ccxt's own parser: nothing sent
    out = run(v, {}, {"BTC": 76500.0})
    assert out["cancelled"] == ["BTC"] and sent[1] == {"type": "cancelByCloid", "cancels": [{"asset": 3, "cloid": cloid}]} and book == []
    # the same actions at the mainnet signer: the stop passes only with the switch on, the cancel as before
    assert M.trigger_refusal(act) == "a trigger order while exch_stops is off"
    M._save(M.CONFIG, {"exch_stops": True})
    assert M.trigger_refusal(act) is None and M.trigger_refusal(sent[1]) is None
    tp = ex.create_orders_request([{"symbol": "BTC/USDC:USDC", "type": "market", "side": "sell", "amount": 0.01, "price": 90000,
                                    "params": {"takeProfitPrice": 90000, "reduceOnly": True, "clientOrderId": cloid}}])["action"]
    assert tp["orders"][0]["t"]["trigger"]["tpsl"] == "tp" and "not this loop's" in M.trigger_refusal(tp)
    plain = ex.create_orders_request([{"symbol": "BTC/USDC:USDC", "type": "market", "side": "sell", "amount": 0.01, "price": 76000,
                                       "params": {"reduceOnly": True, "clientOrderId": "0x" + "1" * 32, "slippage": "0.005"}}])["action"]
    assert M.trigger_refusal(plain) is None                 # the loop's own market order, as before


# ------------------------------------------------------------------------------------------------ sync
def test_off_by_default_nothing_is_read_and_nothing_is_sent(here):
    v = V()
    for cfg in ({}, {"exch_stops": False}, {"exch_stop_pct": 0.2}):
        assert xs.sync(v, {"BTC": 0.01}, {"BTC": 100000.0}, cfg, state="s") == {"on": False}
    assert v.ex.log == [] and not (here / "s").exists()


def test_every_position_gets_one_reduce_only_stop_on_the_side_that_closes_it():
    v = V()
    out = run(v, {"BTC": 0.01, "ETH": -2.0, "xyz:CL": 3.0, "FLAT": 0.0}, {"BTC": 100000.0, "ETH": 3000.0, "xyz:CL": 60.0, "FLAT": 1.0})
    assert out["on"] and out["placed"] == ["BTC", "ETH", "xyz:CL"] and not out["failed"] and not out["cancelled"]
    placed = {e[1]: e for e in v.ex.sends()}
    assert placed["BTC"][2:5] == ("sell", 0.01, 80000.0) and placed["ETH"][2:5] == ("buy", 2.0, 3600.0) and placed["xyz:CL"][2:5] == ("sell", 3.0, 48.0)
    assert len(v.ex.open) == 3 and all(r["reduceOnly"] for r in v.ex.open)
    assert set(xs.status("s")["resting"]) == {"BTC", "ETH", "xyz:CL"} and xs.status("s")["pct"] == 0.20


def test_a_second_pass_and_a_restart_send_nothing():
    v = V()
    pos, mids = {"BTC": 0.01, "ETH": -2.0}, {"BTC": 100000.0, "ETH": 3000.0}
    run(v, pos, mids)
    n = len(v.ex.sends())
    out = run(v, pos, {"BTC": 101000.0, "ETH": 2990.0})
    assert out["kept"] == ["BTC", "ETH"] and not out["placed"] and len(v.ex.sends()) == n
    out = xs.sync(v, pos, mids, ON, state="another", now=NOW)           # no record at all (a new PC, a wiped state): the exchange's list decides
    assert out["kept"] == ["BTC", "ETH"] and len(v.ex.sends()) == n and len(v.ex.open) == 2
    out = xs.sync(v, pos, mids, ON, now=NOW)                            # and with nowhere to keep a record
    assert out["kept"] == ["BTC", "ETH"] and len(v.ex.sends()) == n


def test_the_stop_moves_only_when_the_mid_has_moved_more_than_a_quarter_of_the_distance():
    v = V()
    pos = {"BTC": 0.01, "ETH": -2.0}
    run(v, pos, {"BTC": 100000.0, "ETH": 3000.0})
    n = len(v.ex.sends())
    for mids in ({"BTC": 104900.0, "ETH": 2860.0}, {"BTC": 95100.0, "ETH": 3140.0}):      # under 5 % either way
        assert run(v, pos, mids)["kept"] == ["BTC", "ETH"] and len(v.ex.sends()) == n
    out = run(v, pos, {"BTC": 106000.0, "ETH": 3000.0})                                  # BTC up 6 %: its stop follows; ETH's stays
    assert out["placed"] == ["BTC"] and out["kept"] == ["ETH"] and out["cancelled"] == ["BTC"]
    assert [r["triggerPx"] for r in v.ex.open if r["coin"] == "BTC"] == ["84800.0"]
    out = run(v, pos, {"BTC": 106000.0, "ETH": 3200.0})                                  # the short's market up 6.7 %: its stop moves up too
    assert out["placed"] == ["ETH"] and [r["triggerPx"] for r in v.ex.open if r["coin"] == "ETH"] == ["3840.0"]
    assert len(v.ex.open) == 2


def test_a_new_size_gets_a_new_stop_and_the_old_one_goes_only_after_the_new_one_rests():
    v = V()
    run(v, {"BTC": 0.01}, {"BTC": 100000.0})
    old = v.ex.open[0]["cloid"]
    v.ex.log.clear()
    out = run(v, {"BTC": 0.006}, {"BTC": 100000.0})
    kinds = [e[0] for e in v.ex.log]
    assert kinds == ["read", "read", "place", "read", "read", "cancel"]                  # read, place, read back, and only then cancel
    assert v.ex.log[-1] == ("cancel", "BTC", [old]) and out["placed"] == ["BTC"] and out["cancelled"] == ["BTC"]
    assert [(r["sz"], r["cloid"] != old) for r in v.ex.open] == [("0.006", True)]


def test_a_closed_position_loses_its_stop_in_the_same_pass_and_a_flipped_one_gets_the_other_side():
    v = V()
    run(v, {"BTC": 0.01, "ETH": -2.0}, {"BTC": 100000.0, "ETH": 3000.0})
    out = run(v, {"ETH": 2.0}, {"BTC": 100000.0, "ETH": 3000.0})
    assert "BTC" in out["cancelled"] and out["placed"] == ["ETH"]
    assert [(r["coin"], r["side"], r["triggerPx"]) for r in v.ex.open] == [("ETH", "A", "2400.0")]
    assert run(v, {}, {})["cancelled"] == ["ETH"] and v.ex.open == [] and xs.status("s")["resting"] == {}


def test_a_rejected_stop_leaves_the_old_one_and_is_tried_again_hourly_or_when_the_position_changes():
    v = V()
    run(v, {"BTC": 0.01}, {"BTC": 100000.0})
    old = v.ex.open[0]["cloid"]
    v.ex.reject["BTC"] = "Order must have minimum value of $10"
    out = run(v, {"BTC": 0.02}, {"BTC": 100000.0})
    assert "minimum value" in out["failed"]["BTC"] and not out["placed"] and not out["cancelled"]
    assert [r["cloid"] for r in v.ex.open] == [old] and "BTC" in xs.status("s")["rejected"]      # the old stop still protects (reduce-only)
    n = len(v.ex.sends())
    out = run(v, {"BTC": 0.02}, {"BTC": 100000.0}, now=NOW + pd.Timedelta(minutes=5))
    assert "rejected 0.1 h ago" in out["failed"]["BTC"] and len(v.ex.sends()) == n               # not sent again five minutes later
    out = run(v, {"BTC": 0.03}, {"BTC": 100000.0}, now=NOW + pd.Timedelta(minutes=10))
    assert len(v.ex.sends()) == n + 1 and "minimum value" in out["failed"]["BTC"]                # a new size is a new question
    v.ex.reject.clear()
    out = run(v, {"BTC": 0.03}, {"BTC": 100000.0}, now=NOW + pd.Timedelta(minutes=75))
    assert out["placed"] == ["BTC"] and out["cancelled"] == ["BTC"] and [r["sz"] for r in v.ex.open] == ["0.03"]
    assert xs.status("s")["rejected"] == {}


def test_a_timed_out_order_is_looked_up_not_sent_again():
    v = V()
    v.ex.timeout_landed.add("BTC")                                      # the answer was lost, the order rests
    out = run(v, {"BTC": 0.01}, {"BTC": 100000.0})
    assert out["placed"] == ["BTC"] and not out["failed"] and len(v.ex.open) == 1
    n = len(v.ex.sends())
    assert run(v, {"BTC": 0.01}, {"BTC": 100000.0})["kept"] == ["BTC"] and len(v.ex.sends()) == n
    w = V()
    w.ex.timeout_lost.add("ETH")                                        # the answer was lost and so was the order
    out = run(w, {"ETH": 1.0}, {"ETH": 3000.0}, state="t")
    assert "RequestTimeout" in out["failed"]["ETH"] and w.ex.open == [] and xs.status("t")["rejected"] == {}
    w.ex.timeout_lost.clear()
    out = run(w, {"ETH": 1.0}, {"ETH": 3000.0}, state="t", now=NOW + pd.Timedelta(minutes=5))    # no exchange refusal: the next pass tries
    assert out["placed"] == ["ETH"] and len(w.ex.open) == 1


def test_with_the_open_orders_unread_nothing_is_sent_and_the_record_of_what_rests_is_kept():
    v = V()
    run(v, {"BTC": 0.01}, {"BTC": 100000.0})
    v.ex.read_fails = True
    n = len(v.ex.sends())
    out = run(v, {"BTC": 0.02, "ETH": 1.0}, {"BTC": 100000.0, "ETH": 3000.0})
    assert "nothing sent" in out["error"] and len(v.ex.sends()) == n and set(xs.status("s")["resting"]) == {"BTC"}
    assert "nothing cancelled" in xs.cancel_all(v, state="s", now=NOW)["error"] and len(v.ex.sends()) == n and set(xs.status("s")["resting"]) == {"BTC"}


def test_the_venues_own_check_stands_before_every_read_order_and_cancel():
    v = V()
    def no():
        raise RuntimeError("not armed or halted")
    out = run(v, {"BTC": 0.01}, {"BTC": 100000.0}, guard=no)
    assert "not armed" in out["error"] and v.ex.log == []
    calls = []
    def third_time():
        calls.append(1)
        if len(calls) >= 2:
            raise RuntimeError("not armed or halted")
    out = run(v, {"BTC": 0.01, "ETH": 1.0}, {"BTC": 100000.0, "ETH": 3000.0}, guard=third_time)   # disarmed between the read and the first order
    assert set(out["failed"]) == {"BTC", "ETH"} and v.ex.sends() == [] and xs.status("s")["rejected"] == {}


def test_a_second_stop_for_one_position_is_cancelled_and_other_orders_are_left_alone():
    v = V()
    run(v, {"BTC": 0.01}, {"BTC": 100000.0})
    keep = v.ex.open[0]["cloid"]
    twin = xs.stop_cloid("BTC", -1, 0.01, 80100.0)
    v.ex.open.append({"coin": "BTC", "cloid": twin, "side": "A", "sz": "0.01", "triggerPx": "80100.0", "isTrigger": True, "reduceOnly": True})
    v.ex.open.append({"coin": "BTC", "cloid": "0x" + "1" * 32, "side": "B", "sz": "0.5", "limitPx": "50000"})       # somebody's resting bid
    v.ex.open.append({"coin": "SOL", "cloid": None, "side": "A", "sz": "3"})
    out = run(v, {"BTC": 0.01}, {"BTC": 100000.0})
    assert out["kept"] == ["BTC"] and out["cancelled"] == ["BTC"] and out["other_orders"] == 2
    assert v.ex.sends()[-1] == ("cancel", "BTC", [twin])
    assert [r["cloid"] for r in v.ex.open] == [keep, "0x" + "1" * 32, None]
    assert len(xs.foreign(v.ex.fetch_open_orders())) == 2 and xs.foreign([]) == [] and xs.foreign(None) == []


def test_one_order_listed_twice_is_one_stop_and_is_not_cancelled_as_its_own_twin():
    v = V()
    run(v, {"BTC": 0.01}, {"BTC": 100000.0})
    n = len(v.ex.sends())
    one = v.ex.fetch_open_orders
    v.ex.fetch_open_orders = lambda *a, **k: one(None, None, None, {})          # every list answers with every order
    out = run(v, {"BTC": 0.01}, {"BTC": 100000.0})
    assert out["kept"] == ["BTC"] and not out["cancelled"] and len(v.ex.sends()) == n and len(v.ex.open) == 1


def test_a_stop_that_left_the_exchange_without_this_loop_is_noted():
    v = V()
    run(v, {"BTC": 0.01, "ETH": 1.0}, {"BTC": 100000.0, "ETH": 3000.0})
    v.ex.open = [r for r in v.ex.open if r["coin"] != "BTC"]            # it fired, or was cancelled by hand
    out = run(v, {"ETH": 1.0}, {"ETH": 3000.0})
    assert out["gone"] == ["BTC"] and out["kept"] == ["ETH"] and not out["cancelled"] and set(out["resting"]) == {"ETH"}
    assert "gone" not in run(v, {"ETH": 1.0}, {"ETH": 3000.0})


def test_a_failed_cancel_is_found_again_next_pass():
    v = V()
    run(v, {"BTC": 0.01}, {"BTC": 100000.0})
    v.ex.cancel_fails.add("BTC")
    out = run(v, {}, {})
    assert "cancel" in out["failed"]["BTC"] and len(v.ex.open) == 1 and set(xs.status("s")["resting"]) == {"BTC"}
    v.ex.cancel_fails.clear()
    assert run(v, {}, {})["cancelled"] == ["BTC"] and v.ex.open == []


def test_a_position_with_no_price_or_no_market_keeps_what_rests_and_does_not_stop_the_others():
    v = V()
    run(v, {"BTC": 0.01, "ETH": 1.0}, {"BTC": 100000.0, "ETH": 3000.0})
    n = len(v.ex.sends())
    v.ex.amount_to_precision = lambda sym, q: (_ for _ in ()).throw(ccxt.BadSymbol("no such market")) if sym.startswith("ETH") else f"{float(q):.4f}"
    out = run(v, {"BTC": 0.01, "ETH": 1.0, "SOL": 2.0}, {"BTC": 100000.0, "ETH": 3000.0})
    assert out["kept"] == ["BTC"] and "BadSymbol" in out["failed"]["ETH"] and any("SOL" in x for x in out["notes"])
    assert len(v.ex.sends()) == n and len(v.ex.open) == 2               # ETH's stop is still there: nothing was cancelled for want of a price


def test_switched_off_with_stops_recorded_they_are_cancelled_and_then_nothing_more_is_read():
    v = V()
    run(v, {"BTC": 0.01, "ETH": -1.0}, {"BTC": 100000.0, "ETH": 3000.0})
    out = xs.sync(v, {"BTC": 0.01, "ETH": -1.0}, {"BTC": 100000.0, "ETH": 3000.0}, {"exch_stops": False}, state="s", now=NOW)
    assert out["on"] is False and out["cancelled"] == ["BTC", "ETH"] and v.ex.open == [] and not out["placed"]
    v.ex.log.clear()
    assert xs.sync(v, {"BTC": 0.01}, {"BTC": 100000.0}, {"exch_stops": False}, state="s", now=NOW) == {"on": False} and v.ex.log == []


def test_a_distance_outside_the_range_places_and_changes_nothing():
    v = V()
    run(v, {"BTC": 0.01}, {"BTC": 100000.0})
    n = len(v.ex.log)
    out = run(v, {"BTC": 0.02}, {"BTC": 100000.0}, cfg={"exch_stops": True, "exch_stop_pct": 0.02})
    assert "outside" in out["error"] and len(v.ex.log) == n and set(out["resting"]) == {"BTC"}


def test_cancel_all_cancels_every_stop_it_reads_and_nothing_else():
    v = V()
    run(v, {"BTC": 0.01, "xyz:CL": 3.0}, {"BTC": 100000.0, "xyz:CL": 60.0})
    v.ex.open.append({"coin": "BTC", "cloid": "0x" + "1" * 32, "side": "B", "sz": "0.5"})
    out = xs.cancel_all(v, state="fresh", now=NOW, why="flatten")       # no record needed: it reads the exchange
    assert out["cancelled"] == ["BTC", "xyz:CL"] and out["resting"] == {} and out["why"] == "flatten"
    assert [r["cloid"] for r in v.ex.open] == ["0x" + "1" * 32]
    assert [e for e in v.ex.sends() if e[0] == "cancel"][-1][1] == "xyz:CL"


# ------------------------------------------------------------------------------------------------ stops sized by weight (off by default)
def test_by_weight_sizes_each_legs_stop_to_lose_at_most_the_leg_loss_and_names_the_legs_too_big_for_it():
    """The owner, 2026-11-20: one position may not lose anything like the 3 % day limit of the whole account; 0.5 % by default."""
    assert xs.LEG_LOSS == 0.005
    pcts, over = xs.weighted_pcts({"BTC": 0.001, "ETH": 0.5, "SOL": 100.0}, {"BTC": 60_000.0, "ETH": 2_000.0, "SOL": 70.0}, 10_000.0, 0.20)
    assert pcts["BTC"] == pytest.approx(0.20)                      # 0.6 % of equity: 0.005 / 0.006 = 83 %, capped at the flat 20 %
    assert pcts["ETH"] == pytest.approx(xs.PCT_MIN)                # 10 % of equity: 5 % would break the hedge, so 10 %, and named
    assert pcts["SOL"] == pytest.approx(xs.PCT_MIN) and over == ["ETH 1.0%", "SOL 7.0%"]
    small, none_over = xs.weighted_pcts({"ADA": 1_000.0}, {"ADA": 0.15}, 10_000.0, 0.20)     # 1.5 % of equity: 0.005 / 0.015 = 33 %, the flat 20 %
    assert small["ADA"] == pytest.approx(0.20) and none_over == []
    mid, _ = xs.weighted_pcts({"ADA": 2_000.0}, {"ADA": 0.15}, 10_000.0, 0.20)             # 3 %: 16.7 % from the mid loses 0.5 %
    assert mid["ADA"] == pytest.approx(0.005 / 0.03)
    assert xs.weighted_pcts({"ETH": 1.0}, {"ETH": 2_000.0}, 0.0, 0.20) == ({}, [])
    with pytest.raises(ValueError):
        xs.leg_loss_of({"exch_stop_leg_loss": 0.03})               # the whole day's limit on one position is refused


def test_by_weight_is_off_unless_the_json_value_true_and_sync_places_the_weighted_trigger():
    assert not xs.by_weight_on({"exch_stop_by_weight": "true"}) and not xs.by_weight_on({})
    with pytest.raises(ValueError):
        xs.leg_loss_of({"exch_stop_leg_loss": 0.02})
    v = V()
    flat = run(V(), {"ETH": 1.0}, {"ETH": 2_000.0}, equity=10_000.0)
    assert "by_weight" not in flat and flat["placed"] == ["ETH"]
    out = run(v, {"ETH": 0.2}, {"ETH": 2_000.0}, cfg={**ON, "exch_stop_by_weight": True}, equity=10_000.0)
    placed = [e for e in v.ex.sends() if e[0] == "place"]                                        # 4 % of equity: 0.005 / 0.04 = 12.5 %
    assert out["by_weight"]["pcts"] == {"ETH": 0.125} and placed[0][4] == pytest.approx(1_750.0)  # 12.5 % under the mid, not 20 %
    again = run(v, {"ETH": 0.2}, {"ETH": 2_000.0}, cfg={**ON, "exch_stop_by_weight": True}, equity=10_000.0)
    assert again["kept"] == ["ETH"]                                # the weighted stop is recognised as fresh next pass
    no_eq = run(V(), {"ETH": 1.0}, {"ETH": 2_000.0}, cfg={**ON, "exch_stop_by_weight": True})
    assert any("no equity" in n for n in no_eq["notes"])
