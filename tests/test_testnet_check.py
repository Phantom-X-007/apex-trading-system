"""apex/live/testnet_check.py, with no network: markets are a stub, every HTTP call fails the test, and 'sending' is a recorder."""
import json

import ccxt
import pytest

from apex.live import testnet_check as tc

BTC = {"id": "3", "baseId": "3", "symbol": "BTC/USDC:USDC", "base": "BTC", "quote": "USDC", "settle": "USDC", "baseName": "BTC",
       "type": "swap", "spot": False, "swap": True, "future": False, "option": False, "linear": True, "inverse": False, "contract": True,
       "contractSize": 1.0, "active": True, "precision": {"amount": 1e-05, "price": 1.0},
       "limits": {"cost": {"min": 10.0}, "amount": {}, "price": {}, "leverage": {"max": 40}}, "info": {"szDecimals": 5, "name": "BTC", "baseId": 3}}
MID = 76_000.0


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("a test tried to use the network")
    monkeypatch.setattr(ccxt.hyperliquid, "fetch", boom)
    monkeypatch.setattr("requests.post", boom)
    monkeypatch.setattr("requests.Session.request", boom)


def offline(sent=None, answers=None, open_orders=None):
    """A real ccxt hyperliquid object, with markets from the stub and sends recorded."""
    def factory(cfg):
        ex = ccxt.hyperliquid(cfg)
        ex.fetch_markets = lambda params={}: [dict(BTC)]
        ex.fetch_currencies = lambda params={}: {}
        q = list(answers or [])

        def record(request, *a, **k):
            sent.append(json.loads(json.dumps(request)))
            return q.pop(0)
        ex.privatePostExchange = record
        ex.fetch_open_orders = lambda *a, **k: list(open_orders or [])
        return ex
    return factory


class Mids:
    def raise_for_status(self):
        pass

    def json(self):
        return {"BTC": str(MID), "@1": "1"}


def test_dry_run_signs_a_small_post_only_testnet_order_and_sends_nothing():
    lines = []
    info = tc.dry_run(factory=offline([]), post=lambda *a, **k: Mids(), out=lines.append)
    assert info["tif"] == "Alo" and info["asset"] == 3 and info["px"] < MID
    assert 10.0 <= info["notional"] <= tc.MAX_NOTIONAL_USD
    assert lines[0].startswith("DRY RUN OK") and "Nothing sent" in lines[0]


def test_signature_is_testnet_only_and_check_refuses_a_mainnet_signature():
    addr, key = tc.throwaway_key()
    ex = tc.make_exchange(addr, key, offline([]))
    ex.load_markets()
    req = tc.build_order(ex, "BTC", MID, tc.cloid("x"))
    assert tc.recover_signer(ex, req).lower() == addr.lower()
    assert tc.recover_signer(ex, req, source="a").lower() != addr.lower()
    ex.options["sandboxMode"] = False                                # sign the same order as ccxt would for mainnet
    with pytest.raises(RuntimeError, match="refusing"):
        tc.check_order(ex, tc.build_order(ex, "BTC", MID, tc.cloid("y")), "BTC", MID, addr)


def test_check_refuses_a_large_or_crossing_or_taking_order():
    addr, key = tc.throwaway_key()
    ex = tc.make_exchange(addr, key, offline([]))
    ex.load_markets()
    with pytest.raises(RuntimeError, match="notional"):
        tc.check_order(ex, tc.build_order(ex, "BTC", MID, tc.cloid("a"), notional=500.0), "BTC", MID, addr)
    with pytest.raises(RuntimeError, match="not below the mid"):
        tc.check_order(ex, tc.build_order(ex, "BTC", MID, tc.cloid("b")), "BTC", MID * 0.9, addr)
    gtc = ex.create_orders_request([{"symbol": "BTC/USDC:USDC", "type": "limit", "side": "buy", "amount": 0.00016, "price": 72000,
                                     "params": {"clientOrderId": tc.cloid("c")}}])
    with pytest.raises(RuntimeError, match="post-only"):
        tc.check_order(ex, gtc, "BTC", MID, addr)


def test_exchange_must_be_testnet_and_only_orders_and_cancels_can_leave():
    addr, key = tc.throwaway_key()
    with pytest.raises(RuntimeError, match="testnet"):
        def mainnet(cfg):
            return ccxt.hyperliquid(cfg)
        ex = tc.make_exchange(addr, key, mainnet)
        ex.urls["api"]["private"] = "https://api.hyperliquid.xyz"     # re-pointed after start: the send guard re-checks
        ex.privatePostExchange({"action": {"type": "order"}})
    sent = []
    ex = tc.make_exchange(addr, key, offline(sent))
    assert ex.options["builderFee"] is False and ex.options["refSet"] is True
    ex.load_markets()
    for kind in ("setReferrer", "approveBuilderFee", "withdraw3", "usdSend", "updateLeverage"):
        with pytest.raises(RuntimeError, match="refusing to send"):
            ex.privatePostExchange({"action": {"type": kind}})
    assert sent == []


class FakeVenue:
    def __init__(self, ex, positions):
        self.ex, self.positions = ex, list(positions)

    def account(self):
        return 1000.0, self.positions.pop(0) if len(self.positions) > 1 else self.positions[0]

    def mids(self):
        return {"BTC": MID}


def run_send(tmp_path, answers, positions, open_orders=None):
    addr, key = tc.throwaway_key()
    sent = []
    ex = tc.make_exchange("0x" + "11" * 20, key, offline(sent, answers, open_orders))
    ex.load_markets()
    rec = tc.send("BTC", env={"HL_TESTNET_ADDRESS": "0x" + "11" * 20, "HL_TESTNET_KEY": key},
                  venue_factory=lambda: FakeVenue(ex, positions), pause=lambda s: None, out=lambda s: None, state=tmp_path)
    return rec, sent, addr


OK_REST = {"status": "ok", "response": {"type": "order", "data": {"statuses": [{"resting": {"oid": 42}}]}}}
OK_CANCEL = {"status": "ok", "response": {"type": "cancel", "data": {"statuses": ["success"]}}}


def test_send_places_one_order_then_cancels_it_and_logs_no_key(tmp_path):
    rec, sent, addr = run_send(tmp_path, [OK_REST, OK_CANCEL], [{}])
    assert rec["ok"] and [r["action"]["type"] for r in sent] == ["order", "cancelByCloid"]
    order, cancel = sent
    assert order["action"]["orders"][0]["t"] == {"limit": {"tif": "Alo"}}
    assert cancel["action"]["cancels"][0]["cloid"] == order["action"]["orders"][0]["c"]
    log = (tmp_path / "log.jsonl").read_text(encoding="utf-8")
    assert addr.lower() in log.lower() and "HL_TESTNET_KEY" not in log and "privateKey" not in log


def test_send_cancels_even_when_the_order_is_rejected(tmp_path):
    bad = {"status": "ok", "response": {"type": "order", "data": {"statuses": [{"error": "Insufficient margin"}]}}}
    with pytest.raises(RuntimeError, match="rejected"):
        run_send(tmp_path, [bad, OK_CANCEL], [{}])
    assert "Insufficient margin" in (tmp_path / "log.jsonl").read_text(encoding="utf-8")


def test_a_fill_is_undone_with_one_reduce_only_order_and_reported_as_fail(tmp_path):
    unwind = {"status": "ok", "response": {"type": "order", "data": {"statuses": [{"filled": {"oid": 43}}]}}}
    rec, sent, _ = run_send(tmp_path, [OK_REST, OK_CANCEL, unwind], [{}, {"BTC": 0.00017}, {}])
    assert not rec["ok"] and rec["filled"] == 0.00017 and rec["position_after"] == 0.0
    last = sent[-1]["action"]["orders"][0]
    assert last["r"] is True and last["b"] is False and float(last["s"]) == 0.00017


def test_send_refuses_a_busy_account_or_missing_keys(tmp_path):
    with pytest.raises(RuntimeError, match="already holds"):
        run_send(tmp_path, [], [{"BTC": 0.1}])
    with pytest.raises(RuntimeError, match="open BTC orders"):
        run_send(tmp_path, [], [{}], open_orders=[{"id": "1"}])
    with pytest.raises(RuntimeError, match="HL_TESTNET_ADDRESS"):
        tc.send(env={})


def test_cli_is_a_dry_run_unless_told_to_send(monkeypatch):
    called = []
    monkeypatch.setattr(tc, "dry_run", lambda coin: called.append(("dry", coin)))
    monkeypatch.setattr(tc, "send", lambda coin: called.append(("send", coin)) or {"ok": True})
    assert tc.main([]) == 0 and tc.main(["--send"]) == 0
    assert called == [("dry", "BTC"), ("send", "BTC")]
