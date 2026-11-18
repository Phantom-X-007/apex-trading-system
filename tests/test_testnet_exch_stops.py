"""The testnet rehearsal of the protective stops that rest on the exchange (apex/live/exch_stops.py, wired into the testnet copy
behind the owner's file state/testnet/EXCH_STOPS). Whole testnet cycles on test_stack_exec's stand-in exchange, which here also keeps
resting trigger orders; the signer through ccxt's own request builder with a throwaway key. Nothing reaches a network."""
import json

import ccxt
import pytest

from apex.live import exch_stops as xs
from apex.live import stack_testnet as tn
from apex.live import testnet_check as tc
from tests import test_stack_exec as X
from tests.test_testnet_check import offline

STATE = ("stack_c", "testnet")


@pytest.fixture(autouse=True)
def no_network(monkeypatch, tmp_path):
    def boom(*a, **k):
        raise AssertionError("a test tried to use the network")
    monkeypatch.setattr(ccxt.hyperliquid, "fetch", boom)
    monkeypatch.setattr("requests.post", boom)
    monkeypatch.setattr("requests.Session.request", boom)
    monkeypatch.setattr(X.s, "margin_modes", lambda *a, **k: {})                        # as test_stack_exec's own fixture: the runner's two
    monkeypatch.setattr(X.s, "usdc_rates", lambda *a, **k: {"supply": 0.03, "borrow": 0.05})   # reads of the venue, and the live state lock
    monkeypatch.setattr(X.s, "LOCK", tmp_path / ".lock")
    for k in ("APEX_STACK_TESTNET", "HL_TESTNET_ADDRESS", "HL_TESTNET_KEY"):
        monkeypatch.delenv(k, raising=False)


class StopEx(X.FakeEx):
    """test_stack_exec's stand-in exchange, which also rests reduce-only stop orders and cancels them by client id. `stop_reads` counts
    the reads exch_stops makes (it names a dex list); the start check's own read of the open orders takes no argument."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.stops, self.log, self.stop_reads, self.own_reads, self.stop_reads_fail = [], [], 0, 0, False

    def fetch_open_orders(self, symbol=None, since=None, limit=None, params=None):
        if params is None:
            self.own_reads += 1
        else:
            self.stop_reads += 1
            if self.stop_reads_fail:
                raise ccxt.NetworkError("no answer")
            if params.get("dex"):
                return []
        return list(self.open) + [{"clientOrderId": r["cloid"], "info": dict(r)} for r in self.stops]

    def create_order(self, sym, kind, side, amount, price, params):
        if "stopLossPrice" not in params:
            return super().create_order(sym, kind, side, amount, price, params)
        assert kind == "market" and params["reduceOnly"] is True and xs.is_stop_cloid(params["clientOrderId"]) and params["slippage"] == "0.1"
        coin = sym.split("/")[0]
        self.log.append(("stop", coin, side, float(amount), float(price)))
        self.stops.append({"coin": coin, "cloid": params["clientOrderId"], "side": "B" if side == "buy" else "A", "sz": str(amount), "triggerPx": str(price)})
        return {"status": "waitingForTrigger"}

    def cancel_orders(self, ids, symbol, params):
        gone = list(params["clientOrderId"])
        assert ids == [] and gone and all(xs.is_stop_cloid(c) for c in gone)
        self.log.append(("cancel", symbol.split("/")[0], len(gone)))
        self.stops = [r for r in self.stops if r["cloid"] not in gone]
        return [{"status": "success"}]


def status(tmp_path):
    return json.loads(tmp_path.joinpath(*STATE, tn.STATUS).read_text(encoding="utf-8"))


def record(tmp_path):
    return xs.status(tmp_path.joinpath(*STATE))


# ------------------------------------------------------------------------------------------------ off by default
def test_with_no_switch_file_a_cycle_reads_and_sends_nothing_for_stops_and_its_records_are_what_they_were(tmp_path, monkeypatch):
    """The default: no EXCH_STOPS file, nothing recorded as resting. The cycle must be the one it was before the stops were wired in."""
    assert not tc.STOPS_SWITCH.exists() and not tn.stops_on()
    plain = X.FakeEx()
    before = X.tn_run(tmp_path / "plain", plain)                   # the stand-in with no stop methods at all: it could not serve one
    for name in ("sync", "cancel_all", "resting", "foreign", "plan"):
        monkeypatch.setattr(xs, name, lambda *a, **k: pytest.fail("the exchange-side stops ran with no EXCH_STOPS file"))
    ex = StopEx()
    r = X.tn_run(tmp_path, ex)
    assert r["status"] == "traded" and r["failed"] == 0 and r["testnet"]["status"] == "ok"
    assert "exch_stops" not in r["testnet"] and "stops_s" not in r["testnet"]["timing"] and "exch_stops" not in status(tmp_path)
    assert not tmp_path.joinpath(*STATE, xs.STATUS).exists() and not ex.stops and not ex.log and ex.stop_reads == 0
    assert ex.own_reads == 2                                       # the start check and the snapshot after the cycle, as before
    assert (r["orders"], r["fills"], r["skipped"], r["equity"], ex.pos, ex.sent) == (before["orders"], before["fills"], before["skipped"], before["equity"], plain.pos, plain.sent)
    assert {k: v for k, v in r["testnet"].items() if k not in ("timing", "ran")} == {k: v for k, v in before["testnet"].items() if k not in ("timing", "ran")}
    assert tn.exch_stops(object(), tmp_path.joinpath(*STATE), X.SAT) is None       # returns before the venue is touched: object() has nothing to read


def test_with_no_switch_file_an_open_order_refuses_the_start_even_under_a_stop_id(tmp_path):
    ex = StopEx()
    ex.open = [{"clientOrderId": xs.stop_cloid("BTC", -1, 1.0, 96.0), "info": {"coin": "BTC", "cloid": xs.stop_cloid("BTC", -1, 1.0, 96.0)}}]
    r = X.tn_run(tmp_path, ex)
    assert r["status"] == "refused" and "open order" in r["reason"] and not ex.sent and ex.stop_reads == 0


# ------------------------------------------------------------------------------------------------ switched on
def test_with_the_switch_file_every_real_position_gets_one_reduce_only_stop_and_the_next_start_accepts_them(tmp_path):
    tc.STOPS_SWITCH.write_text("", encoding="utf-8")
    ex = StopEx()
    r = X.tn_run(tmp_path, ex)
    assert r["status"] == "traded" and r["testnet"]["status"] == "ok"
    st = r["testnet"]["exch_stops"]
    assert st == {"on": True, "ran": X.SAT.isoformat(timespec="seconds"), "resting": 2, "placed": 2, "kept": 0, "cancelled": 0} and "stops_s" in r["testnet"]["timing"]
    assert status(tmp_path)["exch_stops"] == st
    by = {s["coin"]: s for s in ex.stops}
    assert set(by) == {c for c, q in ex.pos.items() if q} == {"BTC", "ETH"}                 # the real perp legs; the paper shadow's legs get none
    assert by["BTC"]["side"] == "A" and float(by["BTC"]["sz"]) == pytest.approx(ex.pos["BTC"]) and float(by["BTC"]["triggerPx"]) == pytest.approx(X.TN_MIDS["BTC"] * 0.8)
    assert by["ETH"]["side"] == "B" and float(by["ETH"]["sz"]) == pytest.approx(-ex.pos["ETH"]) and float(by["ETH"]["triggerPx"]) == pytest.approx(X.TN_MIDS["ETH"] * 1.2)
    assert [e[0] for e in ex.log] == ["stop", "stop"] and set(record(tmp_path)["resting"]) == {"BTC", "ETH"}
    again = X.tn_run(tmp_path, ex, now=X.SAT + X.HOUR)             # two open orders on the account, and the start check accepts them: they are its own stops
    assert again["testnet"]["status"] == "ok" and again["testnet"]["exch_stops"]["kept"] == 2 and len(ex.log) == 2 and len(ex.stops) == 2
    ex.open = [{"clientOrderId": "0x" + "1" * 32, "info": {"coin": "BTC", "cloid": "0x" + "1" * 32}}]
    r = X.tn_run(tmp_path, ex, now=X.SAT + 2 * X.HOUR)             # any other open order still refuses the start, stops or no stops
    assert r["status"] == "refused" and "1 open order" in r["reason"] and len(ex.log) == 2


def test_a_geared_copy_stops_the_real_position_not_the_runners_share_of_it(tmp_path):
    plain = StopEx()
    X.tn_run(tmp_path / "plain", plain)
    tn.GEAR_FILE.write_text("2", encoding="utf-8")
    tc.STOPS_SWITCH.write_text("", encoding="utf-8")
    ex = StopEx()
    r = X.tn_run(tmp_path, ex)
    assert r["testnet"]["gear"] == 2.0 and r["testnet"]["exch_stops"]["placed"] == 2
    assert ex.pos["BTC"] == pytest.approx(2 * plain.pos["BTC"]) and ex.pos["ETH"] == pytest.approx(2 * plain.pos["ETH"])
    by = {s["coin"]: float(s["sz"]) for s in ex.stops}
    assert by["BTC"] == pytest.approx(ex.pos["BTC"]) and by["ETH"] == pytest.approx(-ex.pos["ETH"])      # the whole geared position


def test_removing_the_switch_file_cancels_the_stops_and_then_nothing_more_is_read(tmp_path):
    tc.STOPS_SWITCH.write_text("", encoding="utf-8")
    ex = StopEx()
    X.tn_run(tmp_path, ex)
    assert len(ex.stops) == 2
    tc.STOPS_SWITCH.unlink()
    r = X.tn_run(tmp_path, ex, now=X.SAT + X.HOUR)                 # still recorded as resting: accepted at the start, cancelled after the pass
    assert r["testnet"]["status"] == "ok" and r["testnet"]["exch_stops"] == {"on": False, "ran": (X.SAT + X.HOUR).isoformat(timespec="seconds"), "resting": 0, "placed": 0, "kept": 0, "cancelled": 2}
    assert not ex.stops and [e[0] for e in ex.log] == ["stop", "stop", "cancel", "cancel"] and not record(tmp_path)["resting"]
    reads = ex.stop_reads
    r = X.tn_run(tmp_path, ex, now=X.SAT + 2 * X.HOUR)
    assert r["testnet"]["status"] == "ok" and "exch_stops" not in r["testnet"] and ex.stop_reads == reads and len(ex.log) == 4


def test_a_stop_that_fired_is_the_runners_own_fill_and_a_fill_under_any_other_id_still_refuses(tmp_path):
    tc.STOPS_SWITCH.write_text("", encoding="utf-8")
    for case, cloid_of in (("stop", lambda s: s["cloid"]), ("foreign", lambda s: "0x" + "9" * 32)):
        ex = StopEx()
        X.tn_run(tmp_path / case, ex)
        fired = next(s for s in ex.stops if s["coin"] == "ETH")    # the short's buy stop triggers between passes and closes the position
        ex.fills.append({"coin": "ETH", "sz": fired["sz"], "side": "B", "cloid": cloid_of(fired), "oid": 900, "tid": 900,
                         "time": ex.fills[-1]["time"] + 1, "fee": "0", "feeToken": "USDC"})
        ex.pos["ETH"] = 0.0
        ex.stops.remove(fired)
        r = X.tn_run(tmp_path / case, ex, now=X.SAT + X.HOUR)
        if case == "foreign":
            assert r["status"] == "refused" and "ETH" in r["reason"]
            continue
        assert r["testnet"]["status"] == "ok" and r["testnet"]["exch_stops"]["gone"] == ["ETH"]          # noted, and the copy runs on
        assert "900" in " ".join(json.loads((tmp_path / case).joinpath(*STATE, tn.OWNED).read_text(encoding="utf-8"))["accounted_fill_ids"])


def test_a_fault_in_the_stops_does_not_fail_the_pass_or_its_snapshot(tmp_path):
    tc.STOPS_SWITCH.write_text("", encoding="utf-8")
    ex = StopEx()
    ex.stop_reads_fail = True
    r = X.tn_run(tmp_path, ex)
    assert r["status"] == "traded" and r["testnet"]["status"] == "ok" and not ex.log
    assert "open orders not read, nothing sent" in r["testnet"]["exch_stops"]["error"] and r["testnet"]["exch_stops"]["placed"] == 0
    assert tmp_path.joinpath(*STATE, tn.OWNED).exists()

    class Broken:
        def real_account(self):
            raise RuntimeError("account not read")
    assert tn.exch_stops(Broken(), tmp_path.joinpath(*STATE), X.SAT) == {"on": True, "error": "RuntimeError: account not read"}


def test_the_stops_record_follows_the_account_when_the_copy_changes_runner():
    assert xs.STATUS in tn.HANDOVER_FILES


# ------------------------------------------------------------------------------------------------ the testnet signer
def test_the_testnet_signer_passes_a_trigger_order_only_as_the_copys_reduce_only_stop_and_only_with_the_switch_file(tmp_path, monkeypatch):
    """Built by ccxt 4.5.45's own request builder and sent through testnet_check.make_exchange's wrapper. Until 2026-11-17 the wrapper
    passed any "order" action. It is stricter now, with the one exception the mainnet signer makes."""
    sent = []
    addr, key = tc.throwaway_key()
    ex = tc.make_exchange(addr, key, offline(sent, [{"status": "ok"}] * 20))
    ex.load_markets()
    sym, stop_id = "BTC/USDC:USDC", xs.stop_cloid("BTC", -1, 0.01, 60800.0)

    def req(kind="market", side="sell", price=60800.0, **params):
        return ex.create_orders_request([{"symbol": sym, "type": kind, "side": side, "amount": 0.01, "price": price, "params": params}])

    plain = req(price=76000.0, reduceOnly=False, clientOrderId="0x" + "1" * 32, slippage="0.005")
    alo = req("limit", "buy", 70000.0, postOnly=True, clientOrderId="0x" + "2" * 32)
    stop = req(stopLossPrice=60800.0, reduceOnly=True, clientOrderId=stop_id, slippage="0.1")
    assert xs.is_stop_order(stop["action"]["orders"][0]) and tc.trigger_refusal(plain["action"]) is None and tc.trigger_refusal(alo["action"]) is None
    cancel = ex.cancel_orders_request([], sym, {"clientOrderId": [stop_id]})
    assert cancel["action"]["type"] == "cancelByCloid"
    ex.privatePostExchange(plain)                                  # the copy's own orders: as before
    ex.privatePostExchange(alo)
    with pytest.raises(RuntimeError, match="refusing to send a trigger order while .*EXCH_STOPS is absent"):
        ex.privatePostExchange(stop)                               # no switch file: not even a well-formed stop is signed
    ex.privatePostExchange(cancel)                                 # a cancel by client id always passed, so a stop can always be taken off
    assert len(sent) == 3
    tc.STOPS_SWITCH.write_text("", encoding="utf-8")
    ex.privatePostExchange(stop)
    assert len(sent) == 4 and sent[-1]["action"]["orders"][0]["t"] == {"trigger": {"isMarket": True, "triggerPx": "60800", "tpsl": "sl"}}
    refused = [req(stopLossPrice=60800.0, reduceOnly=False, clientOrderId=stop_id, slippage="0.1"),                    # could open or add
               req(takeProfitPrice=90000.0, reduceOnly=True, clientOrderId=stop_id, slippage="0.1"),                   # a take-profit
               req(stopLossPrice=60800.0, reduceOnly=True, clientOrderId="0x" + "1" * 32, slippage="0.1"),             # not a stop id
               req("limit", stopLossPrice=60800.0, reduceOnly=True, clientOrderId=stop_id),                            # a stop-limit
               {**stop, "action": {**stop["action"], "grouping": "positionTpsl"}},
               {**stop, "action": {**stop["action"], "orders": plain["action"]["orders"] + req(stopLossPrice=60800.0, reduceOnly=False, clientOrderId=stop_id)["action"]["orders"]}}]
    for bad in refused:
        assert not xs.plain_order(bad["action"]["orders"][-1])
        with pytest.raises(RuntimeError, match="refusing"):
            ex.privatePostExchange(bad)
    for kind in ("withdraw3", "usdClassTransfer", "usdSend", "approveAgent", "spotSend", "updateLeverage", "cancel", "modify", "twapOrder", None):
        with pytest.raises(RuntimeError, match="refusing"):        # the switch opens nothing but the stop: every other action as before
            ex.privatePostExchange({"action": {"type": kind, "orders": stop["action"]["orders"]}})
    assert len(sent) == 4
    monkeypatch.setattr(ex, "urls", {"api": {"public": "https://api.hyperliquid.xyz", "private": "https://api.hyperliquid.xyz"}})
    with pytest.raises(RuntimeError, match="not pointed at the Hyperliquid testnet"):
        ex.privatePostExchange(stop)                               # and never anywhere but the testnet
    assert len(sent) == 4


def test_the_testnet_signer_refuses_an_order_action_whose_orders_are_not_a_list(tmp_path, monkeypatch):
    """Security review, 2026-11-18, as the mainnet signer: a tuple goes out exactly as a list does and was not looked at."""
    sent = []
    addr, key = tc.throwaway_key()
    ex = tc.make_exchange(addr, key, offline(sent, [{"status": "ok"}] * 4))
    take_profit = {"a": 3, "b": False, "p": "120000", "s": "0.01", "r": False, "t": {"trigger": {"isMarket": True, "triggerPx": "120000", "tpsl": "tp"}}}
    for switch in (False, True):
        if switch:
            tc.STOPS_SWITCH.parent.mkdir(parents=True, exist_ok=True)
            tc.STOPS_SWITCH.write_text("", encoding="utf-8")
        for orders in ((take_profit,), {"0": take_profit}, "orders", None):
            with pytest.raises(RuntimeError, match="refusing.*not a list"):
                ex.privatePostExchange({"action": {"type": "order", "grouping": "na", "orders": orders}})
    assert sent == []
