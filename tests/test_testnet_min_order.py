"""The testnet copy's venue minimum: reductions raised to it (F2), skips reported as skips (F3), and the paper path untouched.
Stand-in exchange and temporary state only; nothing here reaches a network."""
import json
from types import SimpleNamespace

import pytest
import requests

from apex.desk.execution import VENUE_SKIP, Executioner, Order, PaperVenue
from apex.desk.risk import RiskDecision
from apex.live import order_gate as og
from apex.live import stack_testnet as tn


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("network access in an offline test")
    monkeypatch.setattr(requests.Session, "request", refuse)


class Ex:
    """ccxt's hyperliquid as the copy uses it: 6-decimal sizes and prices, a market order fills in full at the price sent."""

    def __init__(self):
        self.sent = []

    def amount_to_precision(self, sym, q):
        return f"{int(q * 1e6) / 1e6:.6f}"                  # truncates, as ccxt does for amounts

    def price_to_precision(self, sym, p):
        return f"{p:.6f}"

    def create_order(self, sym, kind, side, amount, price, params):
        self.sent.append({"sym": sym, "side": side, "amount": amount, "params": dict(params)})
        return {"id": str(len(self.sent)), "filled": amount, "average": price, "fee": {"cost": 0.0}}


def venue(tmp_path, held):
    """A StackTestnetVenue on the stand-in, every coin a real leg, holding `held` (coin: signed qty) on the testnet."""
    ex = Ex()
    v = object.__new__(tn.StackTestnetVenue)
    v.ex, v.real = ex, SimpleNamespace(ex=ex)
    v.state, v.fills_path, v.runner = tmp_path / "testnet", tmp_path / tn.FILLS, "stack_max"
    v.state.mkdir(parents=True)
    v.held = dict(held)
    v.guard = lambda: None
    v.real_coin = lambda c: True
    v.real_account = lambda: (1000.0, dict(v.held))
    v.tradable = lambda: {"AAA", "BBB", "CCC", "DDD"}
    v.mids = lambda: {"AAA": 1.0, "BBB": 1.0, "CCC": 1.0, "DDD": 1.0}
    v.refresh = lambda: None
    v.account = lambda: (1000.0, dict(v.held))
    return v, ex


def skipped_lines(tmp_path):
    p = tmp_path / tn.SKIPPED
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines()] if p.exists() else []


# ---- F2: a reduce-only order of at least half the minimum goes out at the minimum, never past the position

def test_a_five_dollar_reduction_is_raised_to_the_ten_dollar_minimum(tmp_path):
    v, _ = venue(tmp_path, {"AAA": 100.0})
    o = Order("AAA", -1, 5.0, True, 1.0, "0xa")
    new, why = v.venue_order(o, {"AAA": 100.0})
    assert new is not None and new.reduce_only and new.side == -1 and new.cloid == "0xa" and new.mid == 1.0
    assert 10.0 <= new.qty * new.mid <= 10.2                                  # $10 once the sell's limit is 0.5 % under the mid
    assert float(v.ex.amount_to_precision("", new.qty)) * 0.995 >= tn.MIN_ORDER_USD
    assert "raised from $5.00" in why and not skipped_lines(tmp_path)


def test_a_reduction_of_4_99_is_not_raised_and_is_skipped(tmp_path):
    v, _ = venue(tmp_path, {"AAA": 100.0})
    new, why = v.venue_order(Order("AAA", -1, 4.99, True, 1.0, "0xa"), {"AAA": 100.0})
    assert new is None and why.startswith(VENUE_SKIP) and "reduce-only $4.99" in why
    (line,) = skipped_lines(tmp_path)
    assert line["usd"] == 4.99 and line["reduce_only"] is True


def test_a_raised_reduction_never_passes_closing_the_position(tmp_path):
    v, _ = venue(tmp_path, {"AAA": -8.0})                                    # a $8 short; the buy-back is under the minimum
    new, why = v.venue_order(Order("AAA", 1, 6.0, True, 1.0, "0xa"), {"AAA": -8.0})
    assert new.qty == 8.0 and new.reduce_only and new.side == 1 and "whole position" in why
    v, _ = venue(tmp_path / "b", {"AAA": 10.02})                             # raised size would be just past the position: capped at it
    new, _ = v.venue_order(Order("AAA", -1, 6.0, True, 1.0, "0xb"), {"AAA": 10.02})
    assert new.qty == 10.02


def test_a_whole_close_under_the_minimum_goes_as_planned(tmp_path):
    v, _ = venue(tmp_path, {"AAA": 3.0})
    o = Order("AAA", -1, 3.0, True, 1.0, "0xa")
    assert v.venue_order(o, {"AAA": 3.0}) == (o, "")


def test_an_opening_order_under_the_minimum_is_skipped_never_enlarged(tmp_path):
    v, _ = venue(tmp_path, {})
    for q in (6.0, 9.99, 10.0):                                              # $10.00 is $9.95 at the sell's limit: still under
        new, why = v.venue_order(Order("AAA", -1, q, False, 1.0, "0xa"), {})
        assert new is None and why.startswith(VENUE_SKIP) and "opening" in why
    o = Order("AAA", 1, 12.0, False, 1.0, "0xb")
    assert v.venue_order(o, {}) == (o, "")


def test_a_shadow_leg_has_no_minimum(tmp_path):
    v, _ = venue(tmp_path, {})
    v.real_coin = lambda c: False
    o = Order("xyz:AAA", 1, 1.0, False, 1.0, "0xa")
    assert v.venue_order(o, {}) == (o, "")


# ---- F3: through the Executioner and the gate

def gate(tmp_path, **k):
    return og.OrderGate(tmp_path / "testnet", __import__("pandas").Timestamp("2026-11-12 10:20"), 1.25, 1000.0, 0.08, "HYPE",
                        label="t", venue="hyperliquid-testnet", **k)


def test_executioner_raises_reductions_skips_the_rest_and_the_gate_counts_only_what_goes(tmp_path):
    held = {"AAA": 100.0, "BBB": 100.0, "CCC": 100.0}
    v, ex = venue(tmp_path, held)
    g = gate(tmp_path)
    exe = Executioner(v, band=0.003, min_notional=10.0, gate=g)
    targets = {"AAA": 0.094, "BBB": 0.096, "CCC": 0.1, "DDD": 0.006}       # AAA -$6 (raised), BBB -$4 (skipped), DDD +$6 (opening, skipped)
    res = exe.execute(RiskDecision(True, targets, cycle_id="c1"), 1000.0, held, v.mids())
    assert [o["coin"] for o in res["orders"]] == ["AAA"] and res["orders"][0]["reduce_only"]
    assert 10.0 <= res["orders"][0]["qty"] <= 10.2
    assert len(ex.sent) == 1 and ex.sent[0]["params"]["reduceOnly"] is True and ex.sent[0]["side"] == "sell"
    assert res["skipped"]["BBB"].startswith(VENUE_SKIP) and res["skipped"]["DDD"] == "below venue minimum 10"
    assert res["failed"] == 0 and res["venue_skipped"] == 1 and "AAA" in res["venue_adjusted"]
    assert res["gate"]["checked"] == 1 and res["gate"]["passed"] == 1 and res["gate"]["venue_skipped"] == 1
    assert json.loads((tmp_path / "testnet" / og.GATE_FILE).read_text(encoding="utf-8"))["orders"] == 1      # the skip is not counted as sent
    tickets = (tmp_path / "testnet" / og.TICKETS).read_text(encoding="utf-8")
    assert "ORDER 1/1 PASS: SELL" in tickets and "reduce-only" in tickets and "SKIP BBB: skipped: under venue minimum" in tickets
    assert "1 skipped by the venue" in tickets


def test_the_gate_still_rules_on_a_raised_reduction_and_an_opening_order(tmp_path):
    held = {"AAA": 100.0}
    v, ex = venue(tmp_path, held)
    g = gate(tmp_path, max_orders_day=1)
    (tmp_path / "testnet").mkdir(exist_ok=True)
    (tmp_path / "testnet" / og.GATE_FILE).write_text(json.dumps({"day": "2026-11-12", "orders": 1}), encoding="utf-8")   # the day's cap is used
    exe = Executioner(v, band=0.003, min_notional=10.0, gate=g)
    res = exe.execute(RiskDecision(True, {"AAA": 0.094, "BBB": 0.05}, cycle_id="c2"), 1000.0, held, v.mids())
    assert [o["coin"] for o in res["orders"]] == ["AAA"]                    # a reduction passes the day cap, as the gate's own rule says
    assert "day count" in res["skipped"]["BBB"]                              # the $50 opening order is blocked on the gate's own rule


def test_a_skip_found_only_at_submit_is_not_ok_not_failed_and_given_back_to_the_day_count(tmp_path):
    held = {"AAA": 100.0}
    v, ex = venue(tmp_path, held)
    v.venue_order = lambda o, pos: (o, "")                                  # the pre-gate look let it through; submit finds it under
    g = gate(tmp_path)
    exe = Executioner(v, band=0.003, min_notional=10.0, gate=g)
    res = exe.execute(RiskDecision(True, {"AAA": 0.094}, cycle_id="c3"), 1000.0, held, v.mids())
    assert not ex.sent and res["fills"][0]["ok"] is False and res["fills"][0]["error"].startswith(VENUE_SKIP)
    assert res["failed"] == 0 and res["venue_skipped"] == 1 and res["skipped"]["AAA"].startswith(VENUE_SKIP)
    assert json.loads((tmp_path / "testnet" / og.GATE_FILE).read_text(encoding="utf-8"))["orders"] == 0


def test_a_real_failure_still_counts_as_failed(tmp_path):
    held = {"AAA": 100.0}
    v, ex = venue(tmp_path, held)

    def boom(*a, **k):
        raise ValueError("venue said no")
    ex.create_order = boom
    res = Executioner(v, band=0.003, min_notional=10.0, gate=gate(tmp_path)).execute(
        RiskDecision(True, {"AAA": 0.05}, cycle_id="c4"), 1000.0, held, v.mids())
    assert res["failed"] == 1 and res["venue_skipped"] == 0


def test_the_executioner_ignores_a_venue_hook_that_would_grow_risk(tmp_path):
    held = {"AAA": 100.0}
    v, ex = venue(tmp_path, held)
    plan_seen = []

    def greedy(o, pos):
        plan_seen.append(o)
        if o.reduce_only:
            return Order(o.coin, o.side, 500.0, True, o.mid, o.cloid), "past the position"     # more than held
        return Order(o.coin, o.side, o.qty * 3, False, o.mid, o.cloid), "bigger"
    v.venue_order = greedy
    exe = Executioner(v, band=0.003, min_notional=10.0, max_order_frac=1.0)
    res = exe.execute(RiskDecision(True, {"AAA": 0.05, "BBB": 0.05}, cycle_id="c5"), 1000.0, held, v.mids())
    qty = {o["coin"]: o["qty"] for o in res["orders"]}
    assert qty == pytest.approx({"AAA": 50.0, "BBB": 50.0}) and res["venue_adjusted"] == {}


def test_a_paper_venue_result_has_no_new_keys(tmp_path):
    v = PaperVenue(tmp_path, lambda: {"AAA": 1.0}, equity=10_000.0)
    res = Executioner(v, band=0.003, min_notional=10.0).execute(RiskDecision(True, {"AAA": 0.1}, cycle_id="p"), 10_000.0, {}, {"AAA": 1.0})
    assert set(res) == {"orders", "fills", "skipped", "failed", "sliced"}


def test_release_never_gives_back_more_than_the_cycle_reserved(tmp_path):
    g = gate(tmp_path)
    (tmp_path / "testnet").mkdir(exist_ok=True)
    (tmp_path / "testnet" / og.GATE_FILE).write_text(json.dumps({"day": "2026-11-12", "orders": 7}), encoding="utf-8")
    assert g.release(3) == 7                                                 # nothing reserved by this gate yet
    o = Order("AAA", -1, 20.0, True, 1.0, "0x1")
    g.check([o], RiskDecision(True, {"AAA": 0.0}, cycle_id="r"), 1000.0, {"AAA": 100.0})
    assert g.sent_today() == 8 and g.release(5) == 7 and g.release(1) == 7
