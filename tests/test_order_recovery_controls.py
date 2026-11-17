"""Offline recovery faults: exchange acceptance is independent of its reply.

All exchange state lives in this mock and all runner state under tmp_path.
"""
import json
from types import SimpleNamespace

import pytest

from apex.desk.execution import Executioner, Order
from apex.desk.risk import RiskDecision
from apex.live import hl_core_exec as hx
from apex.live import stack_testnet as tn


class MockExchange:
    def __init__(self, state):
        self.state = state
        self.urls = {"api": {"public": tn.HL_TESTNET_API, "private": tn.HL_TESTNET_API}}
        self.options = {"sandboxMode": True}
        self.markets = {"BTC/USDC:USDC": {"swap": True}}
        self.pos, self.fills, self.open, self.calls = {}, [], [], []
        self.reply = "filled"
        self.ratio = 1.0
        self.clock_ms = 1_001

    def amount_to_precision(self, symbol, amount):
        return f"{amount:.6f}"

    def price_to_precision(self, symbol, price):
        return f"{price:.6f}"

    def fetch_open_orders(self):
        return list(self.open)

    def create_order(self, symbol, kind, side, amount, price, params):
        # This assertion executes at the boundary where the venue can accept risk.
        cid = params["clientOrderId"]
        owned = json.loads((self.state / tn.OWNED).read_text(encoding="utf-8"))
        assert cid.lower() in owned["cloids"]
        assert kind == "market" and params["slippage"] == "0.005"
        self.calls.append({"cloid": cid, "qty": amount, "side": side})
        filled = amount * self.ratio
        signed = filled * (1 if side == "buy" else -1)
        self.pos["BTC"] = self.pos.get("BTC", 0.0) + signed
        self.fills.append({"coin": "BTC", "sz": str(filled), "side": "B" if side == "buy" else "A",
                           "cloid": cid, "oid": len(self.calls), "tid": len(self.fills) + 1,
                           "time": self.clock_ms, "fee": "0", "feeToken": "USDC"})
        if self.reply == "timeout":
            raise TimeoutError("reply lost after acceptance")
        if self.reply == "crash":
            raise SystemExit("process stopped after acceptance")
        return {"id": str(len(self.calls)), "filled": filled, "average": price, "fee": {"cost": 0.0}}


class Response:
    def __init__(self, value):
        self.value = value

    def raise_for_status(self):
        pass

    def json(self):
        return self.value


def build(tmp_path, exchange=None):
    state = tmp_path / "testnet"
    state.mkdir(exist_ok=True)
    ex = exchange or MockExchange(state)

    def post(url, json, timeout):
        assert url == tn.HL_TESTNET_API + "/info"
        if json["type"] == "clearinghouseState":
            return Response({"marginSummary": {"accountValue": "1000"}, "assetPositions": [
                {"position": {"coin": c, "szi": str(q)}} for c, q in ex.pos.items() if q]})
        if json["type"] == "userFillsByTime":
            return Response([dict(f) for f in ex.fills if f["time"] >= json["startTime"]])
        if json["type"] == "l2Book":                              # a deep book at the mid: the order goes with the usual slippage
            return Response({"levels": [[{"px": "99.99", "sz": "1000000", "n": 1}], [{"px": "100.01", "sz": "1000000", "n": 1}]]})
        raise AssertionError(json)

    real = SimpleNamespace(ex=ex, _require_testnet=lambda: tn.tc.require_testnet(ex), mids=lambda: {"BTC": 100.0})
    shadow = SimpleNamespace(s={"qty": {}}, rates_fn=lambda: {}, account=lambda: (0.0, {}),
                             mids=lambda: {}, refresh=lambda: None)
    venue = tn.StackTestnetVenue(real, shadow, {"BTC"}, state, tmp_path / "fills.jsonl", "stack_c", "mock-account", post)
    spot = SimpleNamespace(holding=lambda: 0.0)
    return venue, spot, ex


def test_timeout_after_partial_acceptance_recovers_without_blind_retry(tmp_path):
    venue, spot, ex = build(tmp_path)
    ex.ratio, ex.reply = 0.4, "timeout"
    result = venue.submit(Order("BTC", 1, 1.0, False, 100.0, "0xaa"))
    assert not result.ok and "TimeoutError" in result.error
    assert ex.pos["BTC"] == pytest.approx(0.4)
    restarted, _, _ = build(tmp_path, ex)
    tn.check_owned(restarted, spot, restarted.state)
    assert len(ex.calls) == 1


def test_crash_between_acceptance_and_fill_log_recovers_from_owned_id(tmp_path):
    venue, spot, ex = build(tmp_path)
    ex.ratio, ex.reply = 0.25, "crash"
    with pytest.raises(SystemExit, match="after acceptance"):
        venue.submit(Order("BTC", -1, 1.0, False, 100.0, "0xbb"))
    assert not venue.fills_path.exists()
    restarted, _, _ = build(tmp_path, ex)
    tn.check_owned(restarted, spot, restarted.state)
    assert ex.pos["BTC"] == pytest.approx(-0.25) and len(ex.calls) == 1


def test_next_cycle_sends_only_actual_remaining_partial_fill(tmp_path):
    venue, spot, ex = build(tmp_path)
    ex.ratio = 0.4
    executor = Executioner(venue, band=0, min_notional=10)
    first = executor.execute(RiskDecision(True, {"BTC": 0.1}, cycle_id="first"), 1000.0, {}, {"BTC": 100.0})
    assert first["fills"][0]["filled_qty"] == pytest.approx(0.4)
    tn.check_owned(venue, spot, venue.state)
    ex.ratio = 1.0
    second = executor.execute(RiskDecision(True, {"BTC": 0.1}, cycle_id="next"), *venue.account(), venue.mids())
    assert second["orders"][0]["qty"] == pytest.approx(0.6)
    assert ex.pos["BTC"] == pytest.approx(1.0)
    assert ex.calls[0]["cloid"] != ex.calls[1]["cloid"]


def test_owned_write_failure_prevents_exchange_submission(tmp_path, monkeypatch):
    venue, _, ex = build(tmp_path)

    def fail(path, data):
        raise OSError("disk unavailable")

    monkeypatch.setattr(hx, "_save", fail)
    result = venue.submit(Order("BTC", 1, 1.0, False, 100.0, "0xaa"))
    assert not result.ok and "disk unavailable" in result.error
    assert not ex.calls and not ex.pos


def test_foreign_fill_cannot_explain_crashed_runner_position(tmp_path):
    venue, spot, ex = build(tmp_path)
    venue.own("0xaa")
    ex.pos["BTC"] = 1.0
    ex.fills = [{"coin": "BTC", "sz": "1", "side": "B", "cloid": "0xff", "time": 1001, "tid": 1}]
    with pytest.raises(tn.Refused, match="BTC held"):
        tn.check_owned(venue, spot, venue.state)
    assert not ex.calls


def test_owned_open_order_after_ambiguous_reply_refuses_restart(tmp_path):
    venue, spot, ex = build(tmp_path)
    venue.own("0xaa")
    ex.open = [{"clientOrderId": "0xaa"}]
    with pytest.raises(tn.Refused, match="open order"):
        tn.check_owned(venue, spot, venue.state)
    assert not ex.calls


def test_checkpoint_does_not_adopt_foreign_activity_since_startup(tmp_path):
    venue, spot, ex = build(tmp_path)
    tn.check_owned(venue, spot, venue.state)  # Account was clean when the cycle began.
    ex.pos["BTC"] = 1.0  # Another actor changes the account during the cycle.
    with pytest.raises(tn.Refused, match="BTC held"):
        tn.save_owned(venue, spot, venue.state)
    assert not (venue.state / tn.OWNED).exists()


@pytest.mark.parametrize("next_fill_ms", [1001, 1010])
def test_checkpoint_replay_excludes_fill_already_in_account_snapshot(tmp_path, monkeypatch, next_fill_ms):
    venue, spot, ex = build(tmp_path)
    # The account read follows at_ms sampling. Its snapshot includes this fill.
    monkeypatch.setattr(tn.time, "time", lambda: 1.0)
    venue.submit(Order("BTC", 1, 1.0, False, 100.0, "0xaa"))
    tn.save_owned(venue, spot, venue.state)
    # A subsequent crash leaves another owned fill outside the saved position.
    ex.clock_ms, ex.reply = next_fill_ms, "crash"
    with pytest.raises(SystemExit):
        venue.submit(Order("BTC", 1, 1.0, False, 100.0, "0xbb"))
    restarted, _, _ = build(tmp_path, ex)
    tn.check_owned(restarted, spot, restarted.state)
    assert ex.pos["BTC"] == pytest.approx(2.0) and len(ex.calls) == 2


def test_checkpoint_never_publishes_unverified_second_account_observation(tmp_path, monkeypatch):
    venue, spot, ex = build(tmp_path)
    real_account = venue.real_account

    def account_then_external_fill():
        observed = real_account()
        # A foreign position appears immediately after the returned observation.
        ex.pos["BTC"] = 1.0
        return observed

    monkeypatch.setattr(venue, "real_account", account_then_external_fill)
    try:
        tn.save_owned(venue, spot, venue.state)
    except tn.Refused:
        pass  # Rechecking and noticing the intervening foreign fill is also safe.
    else:
        owned = json.loads((venue.state / tn.OWNED).read_text(encoding="utf-8"))
        assert not owned["perp"], "an account read after verification must not be adopted"
    assert not ex.calls


def test_the_venue_liquidating_this_runners_own_leg_explains_the_gap(tmp_path):
    venue, spot, ex = build(tmp_path)
    venue.own("0xaa")
    hx._save(venue.state / tn.OWNED, {**hx._load(venue.state / tn.OWNED), "perp": {"BTC": -0.5}, "at_ms": 1000})
    ex.fills = [{"coin": "BTC", "sz": "0.5", "side": "B", "cloid": None, "time": 1001, "tid": 7,
                 "liquidation": {"liquidatedUser": "mock-account", "markPx": "101", "method": "market"}}]
    tn.check_owned(venue, spot, venue.state)


def test_a_liquidation_of_another_account_explains_nothing(tmp_path):
    venue, spot, ex = build(tmp_path)
    venue.own("0xaa")
    hx._save(venue.state / tn.OWNED, {**hx._load(venue.state / tn.OWNED), "perp": {"BTC": -0.5}, "at_ms": 1000})
    ex.fills = [{"coin": "BTC", "sz": "0.5", "side": "B", "cloid": None, "time": 1001, "tid": 7,
                 "liquidation": {"liquidatedUser": "someone-else", "markPx": "101", "method": "market"}}]
    with pytest.raises(tn.Refused, match="BTC held"):
        tn.check_owned(venue, spot, venue.state)
