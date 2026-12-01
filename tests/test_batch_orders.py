"""B5: a cycle's orders in one signed Hyperliquid action, behind the flag file state/testnet/BATCH (apex/desk/execution.py and
apex/live/stack_testnet.py). With no file every order goes through submit exactly as before. Nothing here reaches a network: the
machinery runs against a real ccxt object whose markets are a stub and whose sends are recorded, the venue against a stand-in exchange."""
import json
import time
from types import SimpleNamespace

import ccxt
import pytest
import requests

from apex.desk import execution as E
from apex.desk.execution import BOOK_SKIP, LEG_FILLED, LEG_REFUSED, TIER_SKIP, LEG_UNCONFIRMED, LEG_UNSENT, VENUE_SKIP, BatchLeg, Executioner, Fill, Order, PaperVenue
from apex.desk.risk import review
from apex.live import oms_switches as sw
from apex.live import stack_testnet as tn
from apex.live import testnet_check as tc
from tests.test_testnet_check import BTC

REAL = ccxt.hyperliquid()                                   # only for handle_errors: what ccxt raises on an answer, with no request made
ADDR = "0x" + "ab" * 20


@pytest.fixture(autouse=True)
def offline(monkeypatch, tmp_path):
    def boom(*a, **k):
        raise AssertionError("a test tried to use the network")
    monkeypatch.setattr(ccxt.hyperliquid, "fetch", boom)
    monkeypatch.setattr(requests.Session, "request", boom)
    monkeypatch.setattr(E, "BATCH_FILE", tmp_path / "BATCH")                 # absent unless a test creates it
    monkeypatch.setattr(tc, "LEVERAGE_SWITCH", tmp_path / "LEVERAGE_AUTO")


def cid(n: int) -> str:
    return "0x" + f"{n:032x}"


def ok_answer(statuses) -> dict:
    return {"status": "ok", "response": {"type": "order", "data": {"statuses": statuses}}}


def as_ccxt(answer: dict) -> dict:
    """The answer as ccxt hands it over: handle_errors raises on the first refused order (or a refused action), else it is returned."""
    body = json.dumps(answer)
    REAL.handle_errors(200, "OK", "https://api.hyperliquid-testnet.xyz/exchange", "POST", {}, body, answer, {}, None)
    return answer


# ---------------------------------------------------------------- the machinery, on a real ccxt object with stub markets

def market(name: str, base_id: int, step: float) -> dict:
    m = json.loads(json.dumps(BTC))
    m.update(id=str(base_id), baseId=str(base_id), symbol=f"{name}/USDC:USDC", base=name, baseName=name)
    m["precision"]["amount"] = step
    m["info"].update(name=name, baseId=base_id)
    return m


def real_exchange(answers):
    """(a guarded testnet exchange as the copy builds it, its address, the requests it 'sent'). answers: one per send, a dict to answer
    with (through ccxt's own error handling) or an exception to raise."""
    sent, queue = [], list(answers)

    def factory(cfg):
        ex = ccxt.hyperliquid(cfg)
        ex.fetch_markets = lambda params={}: [market("BTC", 3, 1e-5), market("ETH", 4, 1e-4), market("SOL", 5, 1e-2)]
        ex.fetch_currencies = lambda params={}: {}

        def post(request, *a, **k):
            sent.append(json.loads(json.dumps(request)))
            a0 = queue.pop(0)
            if isinstance(a0, BaseException):
                raise a0
            return as_ccxt(a0)
        ex.privatePostExchange = post
        return ex
    addr, key = tc.throwaway_key()
    ex = tc.make_exchange(addr, key, factory)
    ex.load_markets()
    return ex, addr, sent


def legs3():
    return [BatchLeg(Order("BTC", 1, 0.001, False, 76_000.0, cid(1)), "BTC/USDC:USDC", 0.001, 76_000.0, "0.005"),
            BatchLeg(Order("ETH", -1, 0.5, True, 3_000.0, cid(2)), "ETH/USDC:USDC", 0.5, 3_000.0, "0.0070"),
            BatchLeg(Order("SOL", -1, 2.0, False, 150.0, cid(3)), "SOL/USDC:USDC", 2.0, 150.0, "0.005")]


class Info:
    """The testnet's info endpoint for the look-ups after a batch with no usable answer. orders: client id -> orderStatus status;
    fills: the account's fills; clock: the exchange's time in ms; down: request types that fail."""

    def __init__(self, orders=None, fills=None, clock=None, down=()):
        self.orders, self.fills, self.clock, self.down, self.calls = dict(orders or {}), list(fills or []), clock, set(down), []

    def __call__(self, body):
        self.calls.append(dict(body))
        t = body["type"]
        if t in self.down:
            raise requests.ConnectionError("info is down")
        if t == "userFillsByTime":
            return list(self.fills)
        if t == "orderStatus":
            st = self.orders.get(body["oid"])
            return {"status": "unknownOid"} if st is None else {"status": "order", "order": {"order": {"oid": int(body["oid"], 16), "cloid": body["oid"]}, "status": st}}
        if t == "clearinghouseState":
            return {"time": self.clock() if callable(self.clock) else self.clock}
        raise AssertionError(t)


def recover(ex, req, source="b") -> str:
    """The address that signed this action with its expiry, under the testnet (b) or mainnet (a) source."""
    from eth_account import Account
    from eth_account.messages import encode_typed_data
    h = ex.action_hash(req["action"], None, req["nonce"], req["expiresAfter"])
    msg = encode_typed_data(full_message={
        "types": {"EIP712Domain": [{"name": "name", "type": "string"}, {"name": "version", "type": "string"},
                                   {"name": "chainId", "type": "uint256"}, {"name": "verifyingContract", "type": "address"}],
                  "Agent": [{"name": "source", "type": "string"}, {"name": "connectionId", "type": "bytes32"}]},
        "primaryType": "Agent",
        "domain": {"name": "Exchange", "version": "1", "chainId": 1337, "verifyingContract": "0x0000000000000000000000000000000000000000"},
        "message": {"source": source, "connectionId": h}})
    s = req["signature"]
    return Account.recover_message(msg, vrs=(int(s["v"]), int(s["r"], 16), int(s["s"], 16)))


def test_the_action_ccxt_builds_carries_each_orders_own_client_id_reduce_only_and_slippage():
    ex, addr, sent = real_exchange([])
    req = E.batch_request(ex, legs3())
    a = req["action"]
    assert a["type"] == "order" and a["grouping"] == "na" and "builder" not in a and len(a["orders"]) == 3 and not sent
    btc, eth, sol = a["orders"]
    assert [o["c"] for o in a["orders"]] == [cid(1), cid(2), cid(3)]
    assert (btc["a"], btc["b"], btc["r"], btc["s"]) == (3, True, False, "0.001") and (eth["a"], eth["b"], eth["r"]) == (4, False, True)
    assert all(o["t"] == {"limit": {"tif": "Ioc"}} for o in a["orders"])
    assert float(btc["p"]) == pytest.approx(76_000 * 1.005) and float(eth["p"]) == pytest.approx(3_000 * (1 - 0.007))     # each order's own slippage
    assert float(sol["p"]) == pytest.approx(150 * (1 - 0.005), rel=1e-4)
    for leg, wire in zip(legs3(), a["orders"]):                               # the same order create_order sends for one
        one = ex.create_orders_request([{"symbol": leg.sym, "type": "market", "side": "buy" if leg.order.side > 0 else "sell", "amount": leg.amount,
                                         "price": leg.price, "params": {"reduceOnly": leg.order.reduce_only, "clientOrderId": leg.order.cloid, "slippage": leg.slippage}}])
        assert one["action"]["orders"] == [wire]


def test_the_action_is_signed_for_the_testnet_only_with_an_expiry_fifteen_seconds_out():
    ex, addr, _ = real_exchange([])
    req = E.batch_request(ex, legs3())
    assert req["expiresAfter"] == req["nonce"] + 15_000 and abs(req["nonce"] - time.time() * 1000) < 5_000
    assert recover(ex, req).lower() == addr.lower()
    assert recover(ex, req, source="a").lower() != addr.lower()               # not a mainnet signature
    plain = ex.create_orders_request([{"symbol": "BTC/USDC:USDC", "type": "market", "side": "buy", "amount": 0.001, "price": 76_000.0,
                                       "params": {"reduceOnly": False, "clientOrderId": cid(1), "slippage": "0.005"}}])
    assert "expiresAfter" not in plain                                        # ccxt's own request has none: the expiry is ours


@pytest.mark.parametrize("spoil,why", [
    (lambda r: r["action"]["orders"][0].update(c=cid(9)), "client id"),
    (lambda r: r["action"]["orders"][1].update(r=False), "reduce-only"),
    (lambda r: r["action"]["orders"][0].update(b=False), "side"),
    (lambda r: r["action"]["orders"][2].update(s="3"), "size"),
    (lambda r: r["action"]["orders"][0].update(p="80000"), "price band"),
    (lambda r: r["action"]["orders"][0].update(t={"limit": {"tif": "Gtc"}}), "immediate-or-cancel"),
    (lambda r: r["action"].update(builder={"b": "0x1", "f": 10}), "plain order"),
    (lambda r: r["action"]["orders"].pop(), "plain order"),
])
def test_an_action_that_is_not_exactly_the_legs_is_not_signed_or_sent(spoil, why):
    ex, _, sent = real_exchange([])
    build = ex.create_orders_request

    def spoiled(raw):
        r = build(raw)
        spoil(r)
        return r
    ex.create_orders_request = spoiled
    with pytest.raises(RuntimeError, match=why):
        E.batch_request(ex, legs3())
    out = E.send_batch(ex, legs3(), lambda: None, Info(), ADDR, sleep=lambda s: pytest.fail("no wait"))
    assert [r.state for r in out] == [LEG_UNSENT] * 3 and all(r.via == "unbuilt" for r in out) and not sent


def test_every_order_filled_maps_one_status_to_each_order_in_order():
    ex, addr, sent = real_exchange([ok_answer([{"filled": {"totalSz": "0.001", "avgPx": "76010", "oid": 11}}, {"filled": {"totalSz": "0.5", "avgPx": "2999", "oid": 12}},
                                               {"filled": {"totalSz": "1.5", "avgPx": "149.9", "oid": 13}}])])
    out = E.send_batch(ex, legs3(), lambda: None, Info(), addr, sleep=lambda s: pytest.fail("no wait"))
    assert [(r.state, r.filled, r.avg, r.oid) for r in out] == [(LEG_FILLED, 0.001, 76010.0, "11"), (LEG_FILLED, 0.5, 2999.0, "12"), (LEG_FILLED, 1.5, 149.9, "13")]
    assert len(sent) == 1 and len(sent[0]["action"]["orders"]) == 3


def test_ccxt_raises_on_the_first_refused_order_and_every_status_is_still_mapped():
    answer = ok_answer([{"filled": {"totalSz": "0.001", "avgPx": "76010", "oid": 11}}, {"error": "Order could not immediately match against any resting orders. asset=4"},
                        {"resting": {"oid": 14}}])
    with pytest.raises(ccxt.InvalidOrder):                                    # what create_orders would have left us with: one error, no statuses
        as_ccxt(answer)
    ex, addr, sent = real_exchange([answer])
    info = Info()
    out = E.send_batch(ex, legs3(), lambda: None, info, addr, sleep=lambda s: pytest.fail("no wait"))
    assert [r.state for r in out] == [LEG_FILLED, LEG_REFUSED, LEG_UNCONFIRMED] and "could not immediately match" in out[1].error and out[2].oid == "14"
    assert len(sent) == 1 and not info.calls                                  # the answer was enough: nothing looked up, nothing sent again


def test_a_timeout_is_never_resent_and_the_client_ids_say_what_landed():
    ex, addr, sent = real_exchange([ccxt.RequestTimeout("hyperliquid POST https://api.hyperliquid-testnet.xyz/exchange")])
    now = [None]
    info = Info(orders={cid(1): "filled", cid(2): "iocCancelRejected"}, clock=lambda: now[0] + 1)
    info.fills = [{"coin": "BTC", "px": "76010", "sz": "0.0006", "fee": "0.02", "cloid": cid(1), "oid": 1, "tid": 1},
                  {"coin": "BTC", "px": "76020", "sz": "0.0004", "fee": "0.01", "cloid": cid(1), "oid": 1, "tid": 2},
                  {"coin": "BTC", "px": "1", "sz": "9", "fee": "9", "cloid": cid(77), "oid": 77, "tid": 3}]            # someone else's
    waits = []

    def sleep(s):
        waits.append(s)
        now[0] = sent[0]["expiresAfter"] + 3_000
    out = E.send_batch(ex, legs3(), lambda: None, info, addr, sleep=sleep, clock_ms=lambda: sent[0]["nonce"] + 10_000)
    assert len(sent) == 1
    assert (out[0].state, out[0].filled, out[0].fee, out[0].via) == (LEG_FILLED, pytest.approx(0.001), pytest.approx(0.03), "lookup")
    assert out[0].avg == pytest.approx((76010 * 0.0006 + 76020 * 0.0004) / 0.001)
    assert (out[1].state, out[1].status) == (LEG_REFUSED, "iocCancelRejected")
    assert (out[2].state, out[2].via) == (LEG_UNSENT, "expired")                  # unknown to the exchange after its expiry: it can go alone
    assert waits == [pytest.approx(8.0)]                                      # 15 s expiry + 3 s, less the 10 s already spent waiting
    asked = [c["oid"] for c in info.calls if c["type"] == "orderStatus"]
    assert asked == [cid(1), cid(2), cid(3), cid(3)]                          # each once, the unknown one again after the expiry


def test_nothing_is_called_unsent_until_the_exchanges_own_clock_is_past_the_expiry(monkeypatch):
    monkeypatch.setattr(E, "BATCH_CLOCK_TRIES", 3)
    ex, addr, sent = real_exchange([ccxt.NetworkError("hyperliquid POST")])
    info = Info(clock=lambda: sent[0]["expiresAfter"] - 1)                    # our clock runs ahead: the exchange is not there yet
    waits = []
    out = E.send_batch(ex, legs3(), lambda: None, info, addr, sleep=waits.append, clock_ms=lambda: sent[0]["nonce"] + 60_000)
    assert [r.state for r in out] == [LEG_UNCONFIRMED] * 3 and all("could not be confirmed" in r.error for r in out)
    assert waits == [0.0, E.BATCH_CLOCK_WAIT_S, E.BATCH_CLOCK_WAIT_S] and len(sent) == 1


def test_an_order_that_cannot_be_looked_up_is_unconfirmed_not_unsent():
    ex, addr, sent = real_exchange([ccxt.RequestTimeout("hyperliquid POST"), ccxt.RequestTimeout("hyperliquid POST")])
    out = E.send_batch(ex, legs3(), lambda: None, Info(down={"orderStatus"}, clock=2e15), addr, sleep=lambda s: None)
    assert [r.state for r in out] == [LEG_UNCONFIRMED] * 3 and all("look the order up" in r.error for r in out)
    out = E.send_batch(ex, legs3(), lambda: None, Info(down={"userFillsByTime"}, clock=2e15, orders={cid(1): "filled"}), addr, sleep=lambda s: None)
    assert [r.state for r in out] == [LEG_UNCONFIRMED] * 3                        # no fills read: neither a fill nor its absence is established
    assert len(sent) == 2                                                     # one send for each call, none repeated
    out = E.send_batch(real_exchange([ccxt.RequestTimeout("x")])[0], legs3(), lambda: None)
    assert [r.state for r in out] == [LEG_UNCONFIRMED] * 3                        # no way to look anything up at all


def test_an_action_the_exchange_refused_whole_is_proven_dead_before_anything_goes_alone():
    ex, addr, sent = real_exchange([{"status": "err", "response": "User or API Wallet 0xdead does not exist."}])
    waits = []
    out = E.send_batch(ex, legs3(), lambda: None, Info(clock=2e15), addr, sleep=waits.append, clock_ms=lambda: sent[0]["nonce"] + 200)
    assert [r.state for r in out] == [LEG_UNSENT] * 3 and "does not exist" in out[0].error and len(sent) == 1
    assert waits == [pytest.approx(17.8)]


def test_an_answer_with_the_wrong_number_of_statuses_is_not_trusted():
    ex, addr, sent = real_exchange([ok_answer([{"filled": {"totalSz": "0.001", "avgPx": "76010", "oid": 11}}])])
    info = Info(orders={cid(1): "filled", cid(2): "open", cid(3): "perpMaxPositionRejected"}, clock=2e15,
                fills=[{"coin": "BTC", "px": "76010", "sz": "0.001", "fee": "0.03", "cloid": cid(1).upper().replace("0X", "0x"), "oid": 5}])
    out = E.send_batch(ex, legs3(), lambda: None, info, addr, sleep=lambda s: pytest.fail("every client id is known: no wait"))
    assert [r.state for r in out] == [LEG_FILLED, LEG_UNCONFIRMED, LEG_REFUSED] and out[2].status == "perpMaxPositionRejected" and len(sent) == 1


def test_a_cancelled_order_whose_status_shows_a_part_fill_is_not_called_refused_before_its_fills_are_seen():
    ex, addr, sent = real_exchange([ccxt.RequestTimeout("hyperliquid POST")])
    info = Info(orders={cid(1): "iocCancelRejected", cid(2): "marginCanceled", cid(3): "filled"}, clock=2e15)
    status = info.__call__

    def with_sizes(body):
        r = status(body)
        if body["type"] == "orderStatus" and body["oid"] == cid(2):
            r["order"]["order"].update(origSz="0.5", sz="0.2")                 # 0.3 traded before the rest was cancelled
        return r
    out = E.send_batch(ex, legs3(), lambda: None, with_sizes, addr, sleep=lambda s: pytest.fail("every client id is known: no wait"))
    assert [r.state for r in out] == [LEG_REFUSED, LEG_UNCONFIRMED, LEG_UNCONFIRMED] and "0.3 filled" in out[1].error and len(sent) == 1


def test_a_failed_testnet_check_stops_the_batch_before_anything_is_sent():
    ex, addr, sent = real_exchange([])

    def guard():
        raise RuntimeError("refusing: exchange is not pointed at the Hyperliquid testnet")
    with pytest.raises(RuntimeError, match="testnet"):
        E.send_batch(ex, legs3(), guard, Info(), addr)
    assert not sent
    ex.urls["api"]["private"] = "https://api.hyperliquid.xyz"                 # and the exchange's own guard refuses a mainnet URL at the send
    out = E.send_batch(ex, legs3(), lambda: None, Info(clock=2e15), addr, sleep=lambda s: None)
    assert not sent and [r.state for r in out] == [LEG_UNSENT] * 3


def test_actions_hold_at_most_forty_orders_and_one_order_a_market():
    legs = [(i, BatchLeg(Order(f"C{i}", 1, 1.0, False, 1.0, cid(i)), f"C{i}/USDC:USDC", 1.0, 1.0)) for i in range(85)]
    assert [len(g) for g in E.batch_groups(legs)] == [40, 40, 5]
    flip = [(0, BatchLeg(Order("BTC", 1, 1.0, True, 1.0, cid(1)), "BTC/USDC:USDC", 1.0, 1.0)), (1, BatchLeg(Order("ETH", 1, 1.0, False, 1.0, cid(2)), "ETH/USDC:USDC", 1.0, 1.0)),
            (2, BatchLeg(Order("BTC", 1, 1.0, False, 1.0, cid(3)), "BTC/USDC:USDC", 1.0, 1.0))]
    assert [[i for i, _ in g] for g in E.batch_groups(flip)] == [[0, 1], [2]]


# ---------------------------------------------------------------- the Venue base and the Executioner

class Spy(PaperVenue):
    def __init__(self, state, batching=False):
        super().__init__(state, lambda: {"BTC": 100.0, "ETH": 10.0, "SOL": 1.0}, equity=10_000.0)
        self.batching, self.calls = batching, []

    def batches(self):
        return self.batching

    def submit(self, o):
        self.calls.append(("one", o.coin))
        return super().submit(o)

    def submit_many(self, orders):
        self.calls.append(("many", [o.coin for o in orders]))
        return [PaperVenue.submit(self, o) for o in orders]


def decision(targets):
    return review(targets, {}, 10_000.0, 0.0, cycle_id="c1")


def test_a_venue_that_cannot_batch_takes_submit_many_as_submit_one_by_one(tmp_path):
    v = PaperVenue(tmp_path, lambda: {"BTC": 100.0, "ETH": 10.0}, equity=10_000.0)
    assert v.batches() is False
    fills = v.submit_many([Order("BTC", 1, 1.0, False, 100.0, cid(1)), Order("XXX", 1, 1.0, False, 1.0, cid(2)), Order("ETH", -1, 5.0, False, 10.0, cid(3))])
    assert [(f.coin, f.ok) for f in fills] == [("BTC", True), ("XXX", False), ("ETH", True)]          # a refused order does not stop the rest
    assert v.s["qty"] == {"BTC": 1.0, "ETH": -5.0}


def test_the_executioner_never_calls_submit_many_on_a_venue_that_does_not_batch(tmp_path):
    v = Spy(tmp_path)
    out = Executioner(v, min_notional=1.0).execute(decision({"BTC": 0.1, "ETH": -0.1, "SOL": 0.05}), 10_000.0, {}, v.mids())
    assert v.calls == [("one", "BTC"), ("one", "ETH"), ("one", "SOL")] and out["failed"] == 0


def test_the_executioner_hands_a_batching_venue_its_whole_orders_at_once_with_the_same_result(tmp_path):
    a, b = Spy(tmp_path / "a"), Spy(tmp_path / "b", batching=True)
    d = decision({"BTC": 0.1, "ETH": -0.1, "SOL": 0.05})
    one = Executioner(a, min_notional=1.0).execute(d, 10_000.0, {}, a.mids())
    many = Executioner(b, min_notional=1.0).execute(d, 10_000.0, {}, b.mids())
    assert b.calls == [("many", ["BTC", "ETH", "SOL"])]
    assert many == one and a.s == b.s                                          # the same orders, fills and book either way


def test_a_sliced_order_keeps_its_pauses_and_goes_alone_in_its_place(tmp_path):
    v = Spy(tmp_path, batching=True)
    paused = []
    ex = Executioner(v, min_notional=1.0, slice_usd=600.0, pause=paused.append)
    out = ex.execute(decision({"BTC": 0.1, "ETH": -0.1, "SOL": 0.05}), 10_000.0, {}, v.mids())        # $1,000, $1,000 and $500
    assert v.calls == [("one", "BTC"), ("one", "BTC"), ("one", "ETH"), ("one", "ETH"), ("many", ["SOL"])]
    assert len(paused) == 2 and out["sliced"] == 2 and [o["coin"] for o in out["orders"]] == ["BTC", "BTC", "ETH", "ETH", "SOL"]
    v2 = Spy(tmp_path / "2", batching=True)
    Executioner(v2, min_notional=1.0, slice_usd=600.0, pause=paused.append).execute(decision({"BTC": 0.05, "ETH": -0.1, "SOL": 0.05}), 10_000.0, {}, v2.mids())
    assert v2.calls == [("many", ["BTC"]), ("one", "ETH"), ("one", "ETH"), ("many", ["SOL"])]          # the plan's order is kept


def test_a_venue_that_answers_the_wrong_number_of_fills_stops_the_cycle(tmp_path):
    v = Spy(tmp_path, batching=True)
    v.submit_many = lambda orders: [Fill("BTC", True, 1.0, 100.0)]
    with pytest.raises(RuntimeError, match="1 fills for 2 orders"):
        Executioner(v, min_notional=1.0).execute(decision({"BTC": 0.1, "ETH": -0.1}), 10_000.0, {}, v.mids())


def test_a_venue_whose_switch_cannot_be_read_goes_one_by_one(tmp_path):
    v = Spy(tmp_path)
    v.batches = lambda: (_ for _ in ()).throw(OSError("disk"))
    Executioner(v, min_notional=1.0).execute(decision({"BTC": 0.1, "ETH": -0.1}), 10_000.0, {}, v.mids())
    assert v.calls == [("one", "BTC"), ("one", "ETH")]


def test_no_mainnet_or_paper_venue_batches_whatever_the_flag_file_says(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from apex.live import mainnet as M
    from apex.live import stack_exec as se
    monkeypatch.chdir(tmp_path)                                                # no state/mainnet/config.json: the defaults
    E.BATCH_FILE.write_text("", encoding="utf-8")
    for cls in (PaperVenue, se.FundedPaperVenue):
        assert cls.batches is E.Venue.batches and cls.submit_many is E.Venue.submit_many
    # Mainnet batches only behind its own config switch (mainnet_batch_orders, off by default; tests/test_mainnet_latency_pilot.py),
    # never because of the testnet's flag file.
    assert M.DEFAULTS["mainnet_batch_orders"] is False and M.MainnetVenue.batches(SimpleNamespace(dry=False)) is False
    assert E.Venue.batches(object()) is False
    src = open(M.__file__, encoding="utf-8").read()
    assert "BATCH_FILE" not in src and "batch_on" not in src                   # the mainnet path never reads the testnet's switch
    assert 'BATCH_FILE = Path("state/testnet/BATCH")' in open(E.__file__, encoding="utf-8").read() and tn.REFUSED == "REFUSED"


# ---------------------------------------------------------------- the simple testnet venue (hl_core's)

class SimpleEx:
    """ccxt's hyperliquid as HyperliquidTestnetVenue uses it, with the three calls a batch needs. script: coin -> a status for the batch."""
    urls = {"api": {"public": "https://api.hyperliquid-testnet.xyz", "private": "https://api.hyperliquid-testnet.xyz"}}

    def __init__(self, script=None, fail=None):
        self.script, self.fail, self.single, self.actions, self.raw = dict(script or {}), fail, [], [], {}

    def load_markets(self):
        return {}

    def amount_to_precision(self, sym, q):
        return f"{int(q * 1e6) / 1e6:.6f}"

    def price_to_precision(self, sym, p):
        return f"{p:.6f}"

    def create_order(self, sym, kind, side, amount, price, params):
        self.single.append((sym, side, amount, params["clientOrderId"]))
        return {"id": "s", "filled": amount, "average": price}

    def create_orders_request(self, raw):
        wire = []
        for r in raw:
            sgn = 1 if r["side"] == "buy" else -1
            self.raw[r["params"]["clientOrderId"]] = r
            wire.append({"a": 1, "b": sgn > 0, "p": self.price_to_precision(r["symbol"], r["price"] * (1 + sgn * float(r["params"]["slippage"]))),
                         "s": self.amount_to_precision(r["symbol"], r["amount"]), "r": bool(r["params"]["reduceOnly"]), "t": {"limit": {"tif": "Ioc"}}, "c": r["params"]["clientOrderId"]})
        return {"action": {"type": "order", "orders": wire, "grouping": "na"}, "nonce": int(time.time() * 1000), "signature": "plain"}

    def sign_l1_action(self, action, nonce, vault=None, expires=None):
        return {"expires": expires}

    def privatePostExchange(self, req):
        self.actions.append(req)
        if self.fail:
            raise self.fail
        out = []
        for w in req["action"]["orders"]:
            r = self.raw[w["c"]]
            out.append(self.script.get(r["symbol"].split("/")[0], {"filled": {"totalSz": w["s"], "avgPx": str(r["price"]), "oid": len(out) + 1}}))
        return as_ccxt(ok_answer(out))


def simple_venue(ex):
    v = object.__new__(E.HyperliquidTestnetVenue)
    v.ex, v._post = ex, lambda *a, **k: pytest.fail("no look-up expected")
    return v


ORDERS = [Order("BTC", -1, 0.5, True, 100.0, cid(1)), Order("ETH", 1, 2.0, False, 10.0, cid(2)), Order("DUST", 1, 1e-9, False, 10.0, cid(3)),
          Order("SOL", 1, 3.0, False, 1.0, cid(4))]


def test_the_simple_testnet_venue_goes_one_by_one_without_the_flag(tmp_path):
    ex = SimpleEx()
    v = simple_venue(ex)
    assert v.batches() is False
    fills = v.submit_many(ORDERS)
    assert [c for _, _, _, c in ex.single] == [cid(1), cid(2), cid(4)] and not ex.actions
    assert [f.ok for f in fills] == [True, True, False, True] and fills[2].error == "quantity rounds to zero"


def test_the_simple_testnet_venue_sends_one_action_with_the_flag_and_maps_each_status(tmp_path):
    E.BATCH_FILE.write_text("", encoding="utf-8")
    ex = SimpleEx(script={"ETH": {"error": "Insufficient margin to place order. asset=4"}})
    v = simple_venue(ex)
    assert v.batches() is True
    fills = v.submit_many(ORDERS)
    assert len(ex.actions) == 1 and [w["c"] for w in ex.actions[0]["action"]["orders"]] == [cid(1), cid(2), cid(4)] and not ex.single
    assert [(f.coin, f.ok) for f in fills] == [("BTC", True), ("ETH", False), ("DUST", False), ("SOL", True)]
    assert fills[0].filled_qty == 0.5 and fills[0].avg_px == 100.0 and "Insufficient margin" in fills[1].error and fills[2].error == "quantity rounds to zero"
    assert v.submit_many(ORDERS[:1])[0].ok and len(ex.actions) == 1 and len(ex.single) == 1              # one order is not a batch


def test_the_simple_testnet_venue_does_not_resend_a_batch_it_cannot_look_up(tmp_path):
    E.BATCH_FILE.write_text("", encoding="utf-8")
    ex = SimpleEx(fail=ccxt.RequestTimeout("hyperliquid POST"))
    fills = simple_venue(ex).submit_many(ORDERS)                              # a stand-in with no wallet address: nothing can be established
    assert len(ex.actions) == 1 and not ex.single
    assert [f.ok for f in fills] == [False] * 4 and all("unconfirmed" in f.error for f in (fills[0], fills[1], fills[3]))


# ---------------------------------------------------------------- the stack's testnet venue

MID = {"AAA": 1.0, "BBB": 2.0, "CCC": 5.0, "DDD": 1.0, "EEE": 1.0}


class Ex:
    """ccxt's hyperliquid as StackTestnetVenue uses it: 6-decimal sizes and prices. An order fills in full at its mid plus 3 bp unless
    script says otherwise (coin -> an error text, or ("part", share)). One at a time through create_order, or several through the three
    calls a batch makes; either way the same position, fill record and order id sequence."""
    urls = {"api": {"public": "https://api.hyperliquid-testnet.xyz", "private": "https://api.hyperliquid-testnet.xyz"}}
    options = {"sandboxMode": True}

    def __init__(self, script=None):
        self.script, self.pos, self.fills, self.sent, self.actions, self.raw = dict(script or {}), {}, [], [], [], {}
        self.fail = None                                    # an exception for the next action instead of an answer
        self.lands = True                                   # whether an action that fails still reached the book
        self.markets = {f"{c}/USDC:USDC": {} for c in MID}
        self.statuses = {}                                  # client id -> orderStatus status, for the look-ups

    def amount_to_precision(self, sym, q):
        return f"{int(q * 1e6) / 1e6:.6f}"

    def price_to_precision(self, sym, p):
        return f"{p:.6f}"

    def _take(self, sym, side, amount, price, params) -> dict:
        """One order at the venue: a status as Hyperliquid answers it."""
        coin, sgn = sym.split("/")[0], 1 if side == "buy" else -1
        self.sent.append({"coin": coin, "side": side, "amount": amount, "price": price, "reduceOnly": params["reduceOnly"], "cloid": params["clientOrderId"],
                          "slippage": params["slippage"]})
        how = self.script.get(coin)
        if isinstance(how, str):
            self.statuses[params["clientOrderId"]] = "rejected"
            return {"error": how}
        got = amount * (how[1] if how else 1.0)
        avg, oid = price * (1 + sgn * 3e-4), len(self.sent)
        self.pos[coin] = self.pos.get(coin, 0.0) + sgn * got
        self.fills.append({"coin": coin, "px": str(avg), "sz": str(got), "side": "B" if sgn > 0 else "A", "cloid": params["clientOrderId"], "oid": oid, "tid": oid,
                           "time": int(time.time() * 1000), "fee": str(got * avg * 4.5e-4), "feeToken": "USDC"})
        self.statuses[params["clientOrderId"]] = "filled"
        return {"filled": {"totalSz": str(got), "avgPx": str(avg), "oid": oid}}

    def create_order(self, sym, kind, side, amount, price, params):
        assert kind == "market"
        st = self._take(sym, side, amount, price, params)
        if "error" in st:
            as_ccxt(ok_answer([st]))
        f = st["filled"]
        return {"id": str(f["oid"]), "filled": float(f["totalSz"]), "average": float(f["avgPx"]), "fee": None}

    def create_orders_request(self, raw):
        wire = []
        for r in raw:
            sgn = 1 if r["side"] == "buy" else -1
            self.raw[r["params"]["clientOrderId"]] = r
            wire.append({"a": sorted(MID).index(r["symbol"].split("/")[0]), "b": sgn > 0,
                         "p": self.price_to_precision(r["symbol"], r["price"] * (1 + sgn * float(r["params"]["slippage"]))),
                         "s": self.amount_to_precision(r["symbol"], r["amount"]), "r": bool(r["params"]["reduceOnly"]), "t": {"limit": {"tif": "Ioc"}}, "c": r["params"]["clientOrderId"]})
        return {"action": {"type": "order", "orders": wire, "grouping": "na"}, "nonce": int(time.time() * 1000), "signature": "plain"}

    def sign_l1_action(self, action, nonce, vault=None, expires=None):
        return {"expires": expires}

    def privatePostExchange(self, req):
        self.actions.append(req)
        fail, self.fail = self.fail, None
        if fail is not None and not self.lands:
            raise fail
        out = []
        for w in req["action"]["orders"]:
            r = self.raw[w["c"]]
            out.append(self._take(r["symbol"], r["side"], r["amount"], r["price"], r["params"]))
        if fail is not None:
            raise fail
        return as_ccxt(ok_answer(out))


class InfoEndpoint:
    """The testnet's info endpoint over the stand-in exchange: deep books unless a test thins one, the account's margin, the order and
    fill look-ups, and the exchange's clock."""

    def __init__(self, ex):
        self.ex, self.books, self.calls = ex, {}, []
        self.value, self.used, self.lev, self.margin_down = 10_000.0, 1_000.0, {}, False
        self.clock = lambda: int(time.time() * 1000) + 3_600_000          # well past any expiry, unless a test holds it back

    def __call__(self, url, json, timeout):
        assert url == "https://api.hyperliquid-testnet.xyz/info", url
        t = json["type"]
        self.calls.append(t)
        if t == "l2Book":
            m = MID[json["coin"]]
            book = self.books.get(json["coin"], [[{"px": str(m * 0.9999), "sz": "1000000"}], [{"px": str(m * 1.0001), "sz": "1000000"}]])
            return _Resp({"coin": json["coin"], "levels": book})
        if t == "clearinghouseState":
            if self.margin_down:
                raise requests.ConnectionError("down")
            return _Resp({"time": self.clock(), "marginSummary": {"accountValue": str(self.value), "totalMarginUsed": str(self.used)},
                          "assetPositions": [{"position": {"coin": c, "szi": str(q), "leverage": {"type": "cross", "value": self.lev.get(c, 10)}}}
                                             for c, q in self.ex.pos.items() if q]})
        if t == "userFillsByTime":
            return _Resp(list(self.ex.fills))
        if t == "orderStatus":
            st = self.ex.statuses.get(json["oid"])
            return _Resp({"status": "unknownOid"} if st is None else {"status": "order", "order": {"order": {"cloid": json["oid"]}, "status": st}})
        if t == "activeAssetData":
            return _Resp({"leverage": {"type": "cross", "value": 10}})
        raise AssertionError(t)


class _Resp:
    def __init__(self, j):
        self.j = j

    def raise_for_status(self):
        pass

    def json(self):
        return self.j


def venue(tmp_path, held=None, gear=1.0, script=None, batch=False):
    """A StackTestnetVenue on the stand-ins, every market a real leg. batch: the owner's flag file exists."""
    ex = Ex(script)
    ex.pos = dict(held or {})
    info = InfoEndpoint(ex)
    v = object.__new__(tn.StackTestnetVenue)
    v.ex, v.real = ex, SimpleNamespace(ex=ex, mode=None)
    v.state, v.fills_path, v.runner = tmp_path / "testnet", tmp_path / tn.FILLS, "stack_max"
    v.state.mkdir(parents=True)
    v.address, v._post, v.gear = ADDR, info, gear
    v.guard = lambda: None
    v.real_coin = lambda c: True
    v.real_account = lambda: (info.value, dict(ex.pos))
    if batch:
        E.BATCH_FILE.write_text("", encoding="utf-8")
    return v, ex, info


def lines(path, drop=("t",)):
    if not path.exists():
        return []
    return [{k: v for k, v in json.loads(x).items() if k not in drop} for x in path.read_text(encoding="utf-8").splitlines()]


def trail(tmp_path, v, ex):
    """Everything a pass leaves behind that the two paths must agree on."""
    return {"fills": lines(tmp_path / tn.FILLS), "skipped": lines(tmp_path / tn.SKIPPED), "sent": ex.sent, "pos": ex.pos,
            "owned": sorted(set(tn.hx._load(v.state / tn.OWNED).get("cloids") or [])), "no_book": sorted(tn.hx._load(v.state / tn.NO_BOOK)),
            "partial": sorted(v.partial)}


def book(orders):
    return [Order(c, s, q, r, MID[c], cid(i + 1)) for i, (c, s, q, r) in enumerate(orders)]


MIXED = [("AAA", -1, 30.0, True), ("BBB", 1, 20.0, False), ("CCC", -1, 4.0, False), ("DDD", 1, 3.0, False), ("EEE", 1, 50.0, False)]      # DDD is $3: under the minimum


def test_without_the_flag_file_submit_many_is_submit_order_by_order(tmp_path, monkeypatch):
    v, ex, info = venue(tmp_path / "many", held={"AAA": 100.0})
    w, ex2, _ = venue(tmp_path / "one", held={"AAA": 100.0})
    for name in ("_submit_batch", "_prepare", "_send_legs", "own_many", "_margin_reading"):
        monkeypatch.setattr(tn.StackTestnetVenue, name, lambda *a, **k: pytest.fail("the batch path ran without the flag file"))
    monkeypatch.setattr(tn, "send_batch", lambda *a, **k: pytest.fail("a batch was sent without the flag file"))
    assert not E.BATCH_FILE.exists() and v.batches() is False
    many = v.submit_many(book(MIXED))
    one = [w.submit(o) for o in book(MIXED)]
    assert many == one and trail(tmp_path / "many", v, ex) == trail(tmp_path / "one", w, ex2)
    assert not ex.actions and len(ex.sent) == 4                               # four create_order calls, no action built


def test_with_the_flag_file_the_same_orders_go_in_one_action_and_leave_the_same_trail(tmp_path):
    v, ex, info = venue(tmp_path / "many", held={"AAA": 100.0}, batch=True)
    many = v.submit_many(book(MIXED))
    E.BATCH_FILE.unlink()
    w, ex2, _ = venue(tmp_path / "one", held={"AAA": 100.0})
    one = [w.submit(o) for o in book(MIXED)]
    assert len(ex.actions) == 1 and [o["c"] for o in ex.actions[0]["action"]["orders"]] == [cid(1), cid(2), cid(3), cid(5)]
    assert ex.actions[0]["action"]["orders"][0]["r"] is True and ex.actions[0]["expiresAfter"] == ex.actions[0]["nonce"] + 15_000
    assert many == one                                                        # the same Fill for every order, the skipped one included
    assert many[3].error.startswith(VENUE_SKIP) and [f.ok for f in many] == [True, True, True, False, True]
    assert trail(tmp_path / "many", v, ex) == trail(tmp_path / "one", w, ex2)   # fills journal (price, size, fee, slippage, order id), skips, client ids
    assert info.calls.count("userFillsByTime") == 1                           # one read of the fills for every fee, not one an order
    assert v.batch_log == [{"orders": 4, "s": v.batch_log[0]["s"], "one_by_one": 0, "unconfirmed": 0}]


def test_a_single_order_is_not_a_batch(tmp_path):
    v, ex, _ = venue(tmp_path, batch=True)
    assert v.submit_many(book([("BBB", 1, 20.0, False)]))[0].ok and not ex.actions and len(ex.sent) == 1


@pytest.mark.parametrize("error,mark,skip", [
    ("Order could not immediately match against any resting orders. asset=5", ["BBB"], False),
    ("Order price too far from oracle", ["BBB"], False),
    ("Order would exceed maximum position size for current leverage. asset=5", [], True),
    ("Insufficient margin to place order. asset=5", [], False)])
def test_a_refused_order_in_a_batch_is_handled_as_a_refused_order_alone_and_the_rest_go(tmp_path, error, mark, skip):
    orders = [("AAA", -1, 30.0, True), ("BBB", 1, 20.0, False), ("CCC", 1, 4.0, False)]
    v, ex, _ = venue(tmp_path / "many", held={"AAA": 100.0}, script={"BBB": error}, batch=True)
    many = v.submit_many(book(orders))
    E.BATCH_FILE.unlink()
    w, ex2, _ = venue(tmp_path / "one", held={"AAA": 100.0}, script={"BBB": error})
    one = [w.submit(o) for o in book(orders)]
    assert len(ex.actions) == 1 and [f.ok for f in many] == [f.ok for f in one] == [True, False, True]
    assert many[1].error.startswith(TIER_SKIP) is skip and one[1].error.startswith(TIER_SKIP) is skip
    assert many[1].error == one[1].error if skip else (error[:40] in many[1].error and error[:40] in one[1].error)
    a, b = trail(tmp_path / "many", v, ex), trail(tmp_path / "one", w, ex2)
    assert a["no_book"] == b["no_book"] == mark and a["pos"] == b["pos"] and a["owned"] == b["owned"] and a["skipped"] == b["skipped"]
    strip = lambda rows: [{k: x for k, x in r.items() if k != "error"} for r in rows]
    assert strip(a["fills"]) == strip(b["fills"])


def test_a_refused_reduction_marks_nothing(tmp_path):
    v, ex, _ = venue(tmp_path, held={"AAA": 100.0}, script={"AAA": "Order could not immediately match against any resting orders."}, batch=True)
    fills = v.submit_many(book([("AAA", -1, 30.0, True), ("BBB", 1, 20.0, False)]))
    assert [f.ok for f in fills] == [False, True] and not tn.hx._load(v.state / tn.NO_BOOK)


def test_each_order_reads_its_own_book_and_one_with_nothing_inside_the_limit_is_not_in_the_action(tmp_path):
    orders = [("AAA", 1, 30.0, False), ("BBB", 1, 20.0, False), ("CCC", 1, 4.0, False)]

    def run(d, batch):
        v, ex, info = venue(tmp_path / d, batch=batch)
        info.books["BBB"] = [[{"px": "1.9", "sz": "5"}], [{"px": "2.5", "sz": "5"}]]            # nothing within 0.9 % of 2.0
        info.books["CCC"] = [[{"px": "4.99", "sz": "100"}], [{"px": "5.035", "sz": "100"}]]     # 0.7 % away: reached with more slippage
        return v.submit_many(book(orders)), v, ex, info
    many, v, ex, info = run("many", True)
    E.BATCH_FILE.unlink()
    one, w, ex2, _ = run("one", False)
    assert many == one and many[1].error.startswith(BOOK_SKIP)
    assert [o["c"] for o in ex.actions[0]["action"]["orders"]] == [cid(1), cid(3)] and info.calls.count("l2Book") == 3
    assert [s["slippage"] for s in ex.sent] == [s["slippage"] for s in ex2.sent] == ["0.005", "0.0075"]
    assert trail(tmp_path / "many", v, ex) == trail(tmp_path / "one", w, ex2)


def test_an_opening_order_priced_past_the_band_is_refused_and_the_rest_go(tmp_path):
    v, ex, _ = venue(tmp_path, batch=True)
    ex.price_to_precision = lambda sym, p: f"{p:.6f}" if not sym.startswith("BBB") else f"{round(p, 1):.6f}"      # BBB's tick is coarse: 2.05 goes to 2.0,
    orders = [Order("AAA", 1, 30.0, False, 1.0, cid(1)), Order("BBB", 1, 20.0, False, 2.04, cid(2)), Order("CCC", 1, 4.0, False, 5.0, cid(3))]   # 196 bp from 2.04
    fills = v.submit_many(orders)
    assert [f.ok for f in fills] == [True, False, True] and "price band" in fills[1].error
    assert [o["c"] for o in ex.actions[0]["action"]["orders"]] == [cid(1), cid(3)]
    assert [r["ok"] for r in lines(tmp_path / tn.FILLS)] == [False, True, True]                # the refusal is journalled as _submit journals it


def test_a_part_fill_is_kept_at_its_size_and_marked_for_the_next_pass(tmp_path):
    v, ex, _ = venue(tmp_path, script={"BBB": ("part", 0.5)}, batch=True)
    fills = v.submit_many(book([("AAA", 1, 30.0, False), ("BBB", 1, 20.0, False)]))
    assert fills[1].ok and fills[1].filled_qty == pytest.approx(10.0) and v.partial == {"BBB"}


def test_a_flip_goes_as_two_actions_so_the_opening_order_follows_its_close(tmp_path):
    v, ex, _ = venue(tmp_path, held={"AAA": 100.0}, batch=True)
    orders = [Order("AAA", -1, 100.0, True, 1.0, cid(1)), Order("BBB", 1, 20.0, False, 2.0, cid(2)), Order("AAA", -1, 40.0, False, 1.0, cid(3))]
    assert all(f.ok for f in v.submit_many(orders))
    assert [[o["c"] for o in a["action"]["orders"]] for a in ex.actions] == [[cid(1), cid(2)], [cid(3)]] and ex.pos["AAA"] == pytest.approx(-40.0)


def test_more_than_forty_orders_go_as_several_actions(tmp_path, monkeypatch):
    monkeypatch.setattr(tn, "BATCH_MAX", 2)
    v, ex, _ = venue(tmp_path, batch=True)
    fills = v.submit_many(book([("AAA", 1, 30.0, False), ("BBB", 1, 20.0, False), ("CCC", 1, 4.0, False), ("EEE", 1, 50.0, False), ("DDD", 1, 30.0, False)]))
    assert all(f.ok for f in fills) and [len(a["action"]["orders"]) for a in ex.actions] == [2, 2, 1]


def test_every_client_id_is_owned_before_the_action_goes(tmp_path):
    v, ex, _ = venue(tmp_path, batch=True)
    seen = []
    send = ex.privatePostExchange

    def spy(req):
        seen.append(tn.hx._load(v.state / tn.OWNED).get("cloids"))
        return send(req)
    ex.privatePostExchange = spy
    v.submit_many(book([("AAA", 1, 30.0, False), ("BBB", 1, 20.0, False)]))
    assert seen == [[cid(1), cid(2)]]


def test_a_failed_testnet_check_stops_the_cycle_with_nothing_sent(tmp_path):
    v, ex, _ = venue(tmp_path, batch=True)

    def guard():
        raise RuntimeError("refusing: exchange is not pointed at the Hyperliquid testnet")
    v.guard = guard
    with pytest.raises(RuntimeError, match="testnet"):
        v.submit_many(book([("AAA", 1, 30.0, False), ("BBB", 1, 20.0, False)]))
    assert not ex.actions and not ex.sent


# ---- a batch whose answer never came: nothing is resent until the client ids say what landed

def test_a_timed_out_batch_that_landed_is_read_back_by_client_id_and_never_sent_again(tmp_path, monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda s: pytest.fail("every order is known to the exchange: no wait"))
    v, ex, info = venue(tmp_path, held={"AAA": 100.0}, script={"CCC": "Order could not immediately match against any resting orders."}, batch=True)
    ex.fail = ccxt.RequestTimeout("hyperliquid POST https://api.hyperliquid-testnet.xyz/exchange")
    fills = v.submit_many(book([("AAA", -1, 30.0, True), ("BBB", 1, 20.0, False), ("CCC", 1, 4.0, False)]))
    assert len(ex.actions) == 1 and len(ex.sent) == 3                         # one action, and no order went a second time
    assert [f.ok for f in fills] == [True, True, False] and fills[1].filled_qty == pytest.approx(20.0) and fills[1].avg_px == pytest.approx(2.0006)
    rows = lines(tmp_path / tn.FILLS)
    assert [r["ok"] for r in rows] == [True, True, False] and rows[1]["fee_bp"] == pytest.approx(4.5, abs=0.01) and "order status rejected" in rows[2]["error"]
    assert ex.pos == {"AAA": 70.0, "BBB": 20.0}
    assert v.batch_log[0]["one_by_one"] == 0 and v.batch_log[0]["unconfirmed"] == 0


def test_a_timed_out_batch_that_never_landed_goes_one_by_one_only_after_its_expiry(tmp_path, monkeypatch):
    waits = []
    monkeypatch.setattr(time, "sleep", waits.append)
    v, ex, info = venue(tmp_path, held={"AAA": 100.0}, batch=True)
    ex.fail, ex.lands = ccxt.RequestTimeout("hyperliquid POST https://api.hyperliquid-testnet.xyz/exchange"), False
    orders = book([("AAA", -1, 30.0, True), ("BBB", 1, 20.0, False), ("CCC", 1, 4.0, False)])
    fills = v.submit_many(orders)
    assert len(ex.actions) == 1 and [s["cloid"] for s in ex.sent] == [cid(1), cid(2), cid(3)]            # each sent once, by create_order
    assert all(f.ok for f in fills) and ex.pos == {"AAA": 70.0, "BBB": 20.0, "CCC": 4.0}
    assert len(waits) == 1 and 17.0 < waits[0] <= 18.0                        # the action's 15 s expiry and 3 s more, before anything goes alone
    assert info.calls.count("orderStatus") == 6                               # each client id before the wait and after it
    assert v.batch_log[0]["one_by_one"] == 3 and "expired" in v.batch_log[0]["notes"][0]
    assert len(lines(tmp_path / tn.FILLS)) == 3                               # one fills line an order, written by the path that sent it


def test_a_batch_whose_outcome_cannot_be_established_fails_its_orders_and_resends_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(E, "BATCH_CLOCK_TRIES", 2)
    v, ex, info = venue(tmp_path, held={"AAA": 100.0}, batch=True)
    ex.fail, ex.lands = ccxt.NetworkError("hyperliquid POST"), False
    info.clock = lambda: 0                                                    # the exchange's clock never shows the expiry as passed
    fills = v.submit_many(book([("AAA", -1, 30.0, True), ("BBB", 1, 20.0, False)]))
    assert len(ex.actions) == 1 and not ex.sent and ex.pos == {"AAA": 100.0}
    assert [f.ok for f in fills] == [False, False] and all(f.error.startswith("unconfirmed fill: reconcile owned order before retry") for f in fills)
    assert sorted(tn.hx._load(v.state / tn.OWNED)["cloids"]) == [cid(1), cid(2)]                         # the next start reconciles them by client id
    assert v.batch_log[0]["unconfirmed"] == 2 and v.batch_log[0]["one_by_one"] == 0
    assert [r["ok"] for r in lines(tmp_path / tn.FILLS)] == [False, False]


def test_an_exchange_object_that_cannot_build_an_action_sends_every_order_alone(tmp_path):
    v, ex, _ = venue(tmp_path, batch=True)
    ex.create_orders_request = lambda raw: (_ for _ in ()).throw(ccxt.BadSymbol("hyperliquid does not have market symbol BBB/USDC:USDC"))
    fills = v.submit_many(book([("AAA", 1, 30.0, False), ("BBB", 1, 20.0, False)]))
    assert all(f.ok for f in fills) and not ex.actions and len(ex.sent) == 2 and v.batch_log[0]["one_by_one"] == 2


# ---- the gear and the margin line

def test_a_geared_batch_goes_at_gear_times_and_comes_back_in_runner_units(tmp_path):
    def run(d, batch):
        v, ex, info = venue(tmp_path / d, held={"AAA": 400.0}, gear=4.0, batch=batch)
        return v.submit_many(book([("AAA", -1, 30.0, True), ("BBB", 1, 5.0, False), ("CCC", 1, 2.0, False)])), v, ex
    many, v, ex = run("many", True)
    E.BATCH_FILE.unlink()
    one, w, ex2 = run("one", False)
    assert many == one and [f.filled_qty for f in many] == [pytest.approx(30.0), pytest.approx(5.0), pytest.approx(2.0)]
    assert [float(o["s"]) for o in ex.actions[0]["action"]["orders"]] == [120.0, 20.0, 8.0]
    assert trail(tmp_path / "many", v, ex) == trail(tmp_path / "one", w, ex2)


@pytest.mark.parametrize("used,down", [(8_100.0, False), (1_000.0, True)])
def test_past_the_margin_line_or_with_the_account_unreadable_a_batch_opens_nothing_and_still_reduces(tmp_path, monkeypatch, used, down):
    monkeypatch.setattr(sw, "MARGIN_INCLUDE_ORDER", False)  # the batch margin line as counted before OMS M2; ON (shipped since the
    # owner's 2026-12-01 sign-off) each opening's own margin is judged first: tests/test_sprint8_live_wiring.py test_testnet_m2_and_l2
    def run(d, batch):
        v, ex, info = venue(tmp_path / d, held={"AAA": 400.0}, gear=4.0, batch=batch)
        info.used, info.margin_down = used, down
        return v.submit_many(book([("AAA", -1, 30.0, True), ("BBB", 1, 5.0, False), ("CCC", 1, 2.0, False)])), v, ex
    many, v, ex = run("many", True)
    E.BATCH_FILE.unlink()
    one, w, ex2 = run("one", False)
    assert many == one and [f.ok for f in many] == [True, False, False] and all(f.error.startswith(tn.GEAR_SKIP) for f in many[1:])
    assert [[o["c"] for o in a["action"]["orders"]] for a in ex.actions] == [[cid(1)]]                    # only the reduction went
    assert trail(tmp_path / "many", v, ex) == trail(tmp_path / "one", w, ex2)


def test_orders_that_reach_the_line_on_the_batchs_own_count_are_sent_and_the_account_read_again(tmp_path, monkeypatch):
    monkeypatch.setattr(sw, "MARGIN_INCLUDE_ORDER", False)  # the batch margin line as counted before OMS M2; ON (shipped since the
    # owner's 2026-12-01 sign-off) each opening's own margin is judged first: tests/test_sprint8_live_wiring.py test_testnet_m2_and_l2
    v, ex, info = venue(tmp_path, held={"BBB": 10.0}, gear=4.0, batch=True)
    info.used, info.lev = 5_000.0, {"BBB": 5}                                 # 50 % of 10,000 in use
    orders = book([("BBB", 1, 500.0, False), ("CCC", 1, 150.0, False), ("EEE", 1, 100.0, False), ("AAA", 1, 100.0, False)])
    # BBB is held at 5x: 500 x 4 x $2 / 5 = $800 of margin, to 58 %. CCC is not held, so it counts in full: 150 x 4 x $5 = $3,000, to 88 %.
    # EEE would be judged past the line on that count alone, so the first two go, the account is read again (still 50 % on the stand-in),
    # and EEE and AAA follow. No order is refused: the count only decides where an action ends.
    fills = v.submit_many(orders)
    assert all(f.ok for f in fills)
    assert [[o["c"] for o in a["action"]["orders"]] for a in ex.actions] == [[cid(1), cid(2)], [cid(3), cid(4)]]
    assert info.calls.count("clearinghouseState") == 2 and not lines(tmp_path / tn.SKIPPED)


def test_reductions_go_first_and_the_margin_they_free_lets_the_openings_follow(tmp_path):
    v, ex, info = venue(tmp_path, held={"AAA": 4_000.0}, gear=4.0, batch=True)
    info.used = 8_600.0                                                       # past the line until the reduction has gone
    send = ex.privatePostExchange

    def and_margin_falls(req):
        info.used = 7_000.0
        return send(req)
    ex.privatePostExchange = and_margin_falls
    fills = v.submit_many(book([("AAA", -1, 500.0, True), ("BBB", 1, 5.0, False), ("CCC", 1, 2.0, False)]))
    assert all(f.ok for f in fills) and not lines(tmp_path / tn.SKIPPED)      # as one by one: the opening orders are judged after the reduction
    assert [[o["c"] for o in a["action"]["orders"]] for a in ex.actions] == [[cid(1)], [cid(2), cid(3)]]


def test_a_fresh_reading_past_the_line_refuses_the_rest_of_a_batch(tmp_path, monkeypatch):
    monkeypatch.setattr(sw, "MARGIN_INCLUDE_ORDER", False)  # the batch margin line as counted before OMS M2; ON (shipped since the
    # owner's 2026-12-01 sign-off) each opening's own margin is judged first: tests/test_sprint8_live_wiring.py test_testnet_m2_and_l2
    v, ex, info = venue(tmp_path, gear=4.0, batch=True)
    info.used = 7_900.0
    send = ex.privatePostExchange

    def and_margin_rises(req):
        info.used = 8_500.0                                                   # what the first action took
        return send(req)
    ex.privatePostExchange = and_margin_rises
    fills = v.submit_many(book([("CCC", 1, 150.0, False), ("EEE", 1, 100.0, False), ("AAA", 1, 100.0, False), ("BBB", 1, 50.0, False)]))
    assert [f.ok for f in fills] == [True, False, False, False] and all(f.error.startswith(tn.GEAR_SKIP) and "(85%)" in f.error for f in fills[1:])
    assert len(ex.sent) == 1 and len(lines(tmp_path / tn.SKIPPED)) == 3


def test_an_ungeared_batch_reads_no_margin_as_an_ungeared_order_reads_none(tmp_path):
    v, ex, info = venue(tmp_path, batch=True)
    info.margin_down = True
    assert all(f.ok for f in v.submit_many(book([("AAA", 1, 30.0, False), ("BBB", 1, 20.0, False)]))) and "clearinghouseState" not in info.calls


# ---- the pass's timing line

def test_the_venue_clocks_its_first_and_last_order_on_either_path(tmp_path):
    v, ex, _ = venue(tmp_path / "one")
    assert v.first_order_at is None and v.orders_seen == 0
    for o in book([("AAA", 1, 30.0, False), ("BBB", 1, 20.0, False)]):
        v.submit(o)
    assert v.orders_seen == 2 and v.first_order_at <= v.last_order_at
    w, _, _ = venue(tmp_path / "many", batch=True)
    w.submit_many(book([("AAA", 1, 30.0, False), ("BBB", 1, 20.0, False), ("CCC", 1, 4.0, False)]))
    assert w.orders_seen == 3 and w.first_order_at <= w.last_order_at
