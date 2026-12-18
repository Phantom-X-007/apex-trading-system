"""W70 (docs/OMS_STATE_MACHINE.md CX-1): the Executioner sends exactly what the order gate passed.

Executioner.execute re-selects the gate's answer from its own plan, so that a gate can never inject, repeat or reorder an order. It
matched by equality alone: two planned orders that are equal (the same coin, side, size, mid and client id) were BOTH sent when the
gate had passed one and blocked the other as "duplicate: client id already in this cycle". Executioner.plan emits one order per
coin and leg, so no pass produced this; the gate's verdict was simply not what was enforced."""
from __future__ import annotations

import random
from collections import Counter

import pandas as pd
import pytest

from apex.desk import execution as E
from apex.desk.risk import RiskDecision
from apex.live.order_gate import OrderGate

NOW = pd.Timestamp("2026-12-09 10:20")
D = RiskDecision(True, {}, cycle_id="cyc")


class Venue(E.Venue):
    name = "paper"

    def __init__(self):
        self.sent = []

    def account(self):
        return 5000.0, {"BTC": 0.01}

    def mids(self):
        return {"BTC": 100000.0, "ETH": 3500.0, "SOL": 180.0}

    def tradable(self):
        return {"BTC", "ETH", "SOL"}

    def submit(self, o):
        self.sent.append(o)
        return E.Fill(o.coin, True, o.qty, o.mid)


def run(plan, gate):
    v = Venue()
    ex = E.Executioner(v, gate=gate)
    ex.plan = lambda *a, **k: E.Plan(list(plan))
    return v, ex.execute(D, 5000.0, {"BTC": 0.01, "ETH": 1.0, "SOL": 5.0}, v.mids())


def close(coin="BTC", cid="a", qty=0.01):
    return E.Order(coin, -1, qty, True, 100000.0, "0x" + cid * 32)


def test_an_order_the_gate_blocked_as_a_repeated_client_id_is_not_sent(tmp_path):
    """The counterexample, with the real gate: the same reduce-only close twice. Idempotency: one client id, one order."""
    v, out = run([close(), close()], OrderGate(tmp_path, NOW, 0.05, 5000.0, 0.03))
    assert out["gate"]["passed"] == 1 and "duplicate: client id" in out["gate"]["blocked"]["BTC"]
    assert len(v.sent) == 1 and len(out["orders"]) == 1               # before this change: 2


def test_reductions_the_gate_passes_all_go_in_the_plans_order(tmp_path):
    plan = [close("BTC", "a"), close("ETH", "b", 1.0), close("SOL", "c", 5.0)]
    v, out = run(plan, OrderGate(tmp_path, NOW, 0.05, 5000.0, 0.03))
    assert v.sent == plan and out["failed"] == 0


def test_a_gate_that_fails_still_lets_every_reduction_go_once():
    class Broken:
        def check(self, *a, **k):
            raise OSError("order_gate.json cannot be written")
    opening = E.Order("ETH", 1, 0.01, False, 3500.0, "0x" + "d" * 32)
    v, out = run([close(), opening, close("SOL", "c", 5.0)], Broken())
    assert [o.coin for o in v.sent] == ["BTC", "SOL"] and "order gate failed" in out["skipped"]["ETH"]


class Adversary:
    """A gate that answers with anything: a subset, orders of its own, repeats, any order."""

    def __init__(self, rng):
        self.rng, self.answer = rng, []

    def check(self, orders, d, equity, pos, **k):
        rng = self.rng
        self.answer = [o for o in orders if rng.random() < 0.6]
        self.answer += [rng.choice(orders) for _ in range(rng.randrange(0, 3)) if orders]                  # repeats of planned orders
        self.answer += [E.Order("SOL", 1, 99.0, False, 180.0, "0x" + "f" * 32) for _ in range(rng.randrange(0, 2))]      # its own
        rng.shuffle(self.answer)
        return list(self.answer), {}, {"passed": len(self.answer), "blocked": {}}


@pytest.mark.parametrize("seed", range(200))
def test_whatever_a_gate_answers_only_planned_orders_go_in_plan_order_and_none_more_often_than_it_passed(seed):
    rng = random.Random(seed)
    pool = [close(c, k, q) for c, k, q in (("BTC", "a", 0.01), ("ETH", "b", 1.0), ("SOL", "c", 5.0), ("BTC", "a", 0.01), ("ETH", "e", 0.5))]
    plan = [rng.choice(pool) for _ in range(rng.randrange(0, 7))]
    gate = Adversary(rng)
    v, out = run(plan, gate)
    it = iter(plan)
    assert all(any(o is p for p in it) for o in v.sent)                # a sub-sequence of the plan: nothing injected, nothing reordered
    planned, passed, sent = Counter(map(repr, plan)), Counter(map(repr, gate.answer)), Counter(map(repr, v.sent))
    assert all(sent[k] == min(planned[k], passed[k]) for k in planned) and set(sent) <= set(planned)
