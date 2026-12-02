"""The pre-trade order gate (apex/live/order_gate.py) and the price band on the testnet order paths. Each check blocks or passes, reductions
always go, and missing data blocks. Nothing here reaches a network."""
import json
import math
import random

import pandas as pd
import pytest

from apex.desk import execution as exe
from apex.desk.execution import Executioner, Fill, HyperliquidTestnetVenue, Order, PaperVenue
from apex.desk.risk import RiskDecision, RiskLimits, review
from apex.live import hl_core_exec as hx
from apex.live import order_gate as og
from apex.live import stack_testnet as tn

NOW = pd.Timestamp("2026-11-12 03:20:00")
EQ = 1_000.0


def gate(tmp_path, day_start=EQ, max_day=0.08, spot=0.0, **kw):
    return og.OrderGate(tmp_path, NOW, 1.25, day_start, max_day, "HYPE", spot_qty=spot, venue="test", **kw)


def dec(targets):
    return RiskDecision(True, dict(targets), cycle_id="c1")


def o(coin, side, qty, mid=10.0, reduce=False, cloid=None):
    return Order(coin, side, qty, reduce, mid, cloid or f"0x{coin}{side}{qty}{reduce}")


def run(g, orders, targets, pos=None, equity=EQ):
    return g.check(orders, dec(targets), equity, pos or {})


# ---------------------------------------------------------------- each check

def test_a_normal_cycle_passes_and_every_order_gets_a_ticket_and_a_count(tmp_path):
    orders = [o("ETH", -1, 1.0, reduce=True), o("BTC", 1, 2.0), o("SOL", -1, 3.0)]
    ok, blocked, s = run(gate(tmp_path), orders, {"BTC": 0.02, "SOL": -0.03}, {"ETH": 1.0})
    assert ok == orders and blocked == {} and s["passed"] == 3 and s["sent_today"] == 3
    lines = (tmp_path / og.TICKETS).read_text(encoding="utf-8").splitlines()
    assert len(lines) == 4 and "3 order(s)" in lines[0] and all("PASS" in ln for ln in lines[1:])
    assert "SELL 1 ETH" in lines[1] and "reduce-only, cuts a long" in lines[1] and "opens a long toward +0.0200" in lines[2]
    saved = json.loads((tmp_path / og.GATE_FILE).read_text(encoding="utf-8"))
    assert {k: saved[k] for k in ("day", "orders", "at")} == {"day": "2026-11-12", "orders": 3, "at": NOW.isoformat()}
    assert len(saved["recent"]) == 1 and saved["recent"][0][1] == 3


@pytest.mark.parametrize("bad", [o("BTC", 1, float("nan")), o("BTC", 0, 1.0), o("BTC", 1, 1.0, mid=0.0), o("", 1, 1.0),
                                 o("BTC", -1, float("inf"), reduce=True)])
def test_a_malformed_order_is_blocked_even_a_reduction(tmp_path, bad):
    ok, blocked, _ = run(gate(tmp_path), [bad], {"BTC": 0.02})
    assert ok == [] and "format" in blocked[bad.coin]


def test_no_target_or_a_side_against_it_blocks(tmp_path):
    ok, blocked, _ = run(gate(tmp_path), [o("BTC", 1, 1.0), o("ETH", 1, 1.0), o("SOL", 1, 1.0)], {"ETH": -0.02, "SOL": 0.0})
    assert ok == [] and all("target" in blocked[c] for c in ("BTC", "ETH", "SOL"))


def test_a_position_past_its_target_or_the_coin_cap_blocks(tmp_path):
    ok, blocked, _ = run(gate(tmp_path), [o("BTC", 1, 3.0)], {"BTC": 0.02}, {"BTC": 0.0})                 # 0.03 of equity against 0.02
    assert ok == [] and "past its target" in blocked["BTC"]
    g = og.OrderGate(tmp_path, NOW, 0.30, EQ, 0.08, "HYPE", spot_qty=0.0)
    ok, blocked, _ = run(g, [o("HYPE", 1, 35.0)], {"HYPE": 0.5})
    assert ok == [] and "coin cap" in blocked["HYPE"]
    ok, _, _ = run(gate(tmp_path), [o("BTC", 1, 1.0)], {"BTC": 0.03}, {"BTC": 2.0})                     # 2 held, 1 more: exactly at target
    assert len(ok) == 1


def test_a_flips_opening_leg_is_measured_from_flat(tmp_path):
    orders = [o("BTC", 1, 2.0, reduce=True), o("BTC", 1, 3.0)]                                        # short 2, target long 0.03
    ok, blocked, _ = run(gate(tmp_path), orders, {"BTC": 0.03}, {"BTC": -2.0})
    assert ok == orders and blocked == {}


def test_an_order_over_the_size_cap_blocks_but_the_hedge_is_left_to_the_executioner(tmp_path):
    ok, blocked, _ = run(gate(tmp_path), [o("BTC", 1, 41.0), o("HYPE", -1, 100.0)], {"BTC": 0.41, "HYPE": -1.0})
    assert [x.coin for x in ok] == ["HYPE"] and "size" in blocked["BTC"]
    ok, _, _ = run(gate(tmp_path), [o("BTC", 1, 40.0)], {"BTC": 0.40})
    assert len(ok) == 1                                                                              # at the cap is not over it


def test_duplicates_block(tmp_path):
    a, b = o("BTC", 1, 1.0, cloid="0x1"), o("BTC", 1, 1.0, cloid="0x2")
    ok, blocked, _ = run(gate(tmp_path), [a, b], {"BTC": 0.05})
    assert ok == [a] and "second opening order" in blocked["BTC"]
    r1, r2 = o("ETH", -1, 1.0, reduce=True, cloid="0x9"), o("ETH", -1, 1.0, reduce=True, cloid="0x9")
    ok, blocked, _ = run(gate(tmp_path), [r1, r2], {}, {"ETH": 5.0})
    assert ok == [r1] and "client id" in blocked["ETH"]


def test_a_cycle_past_the_order_cap_is_reductions_only(tmp_path):
    g = gate(tmp_path, max_orders_cycle=3)
    orders = [o("ETH", -1, 1.0, reduce=True)] + [o(c, 1, 1.0) for c in ("A", "B", "C")]
    ok, blocked, _ = run(g, orders, {c: 0.01 for c in "ABC"}, {"ETH": 1.0})
    assert ok == orders[:1] and all("cycle" in blocked[c] for c in "ABC")


def test_the_day_count_stops_new_risk_and_a_new_utc_day_starts_again(tmp_path):
    (tmp_path / og.GATE_FILE).write_text(json.dumps({"day": "2026-11-12", "orders": 9}), encoding="utf-8")
    g = gate(tmp_path, max_orders_day=10)
    orders = [o("ETH", -1, 1.0, reduce=True), o("BTC", 1, 1.0)]
    ok, blocked, s = run(g, orders, {"BTC": 0.01}, {"ETH": 1.0})
    assert ok == orders[:1] and "day count" in blocked["BTC"] and s["sent_today"] == 10               # the reduction went, and counted
    (tmp_path / og.GATE_FILE).write_text(json.dumps({"day": "2026-11-11", "orders": 5000}), encoding="utf-8")
    ok, _, s = run(gate(tmp_path, max_orders_day=10), orders, {"BTC": 0.01}, {"ETH": 1.0})
    assert ok == orders and s["sent_today_before"] == 0


@pytest.mark.parametrize("text", ["{ damaged", json.dumps({"day": "2026-11-12", "orders": "many"}), json.dumps({"day": "2026-11-12", "orders": -1}), "[]"])
def test_an_unreadable_count_is_reductions_only_for_the_rest_of_the_day(tmp_path, text):
    (tmp_path / og.GATE_FILE).write_text(text, encoding="utf-8")
    orders = [o("ETH", -1, 1.0, reduce=True), o("BTC", 1, 1.0)]
    ok, blocked, _ = run(gate(tmp_path), orders, {"BTC": 0.01}, {"ETH": 1.0})
    assert ok == orders[:1] and "unreadable" in blocked["BTC"]
    ok, blocked, _ = run(gate(tmp_path), orders, {"BTC": 0.01}, {"ETH": 1.0})                     # written back at the cap: still held
    assert ok == orders[:1] and "day count" in blocked["BTC"]


def test_the_soft_day_loss_stops_new_risk_and_missing_data_blocks(tmp_path):
    orders = [o("ETH", -1, 1.0, reduce=True), o("BTC", 1, 1.0)]
    ok, blocked, s = run(gate(tmp_path, day_start=EQ / (1 - 0.04)), orders, {"BTC": 0.01}, {"ETH": 1.0})   # 4 % down, half of 8 %
    assert ok == orders[:1] and "no new risk" in blocked["BTC"] and s["day_loss"] == pytest.approx(0.04)
    ok, _, _ = run(gate(tmp_path, day_start=EQ / (1 - 0.039)), orders, {"BTC": 0.01}, {"ETH": 1.0})
    assert ok == orders
    for start in (None, 0.0, float("nan")):
        ok, blocked, _ = run(gate(tmp_path, day_start=start), orders, {"BTC": 0.01}, {"ETH": 1.0})
        assert ok == orders[:1] and "no start of day" in blocked["BTC"]
    ok, blocked, _ = run(gate(tmp_path), orders, {"BTC": 0.01}, {"ETH": 1.0}, equity=float("nan"))
    assert ok == orders[:1] and "equity" in blocked["BTC"]


def test_the_hedge_short_against_spot_held_is_a_reduction_and_nothing_past_it_is(tmp_path):
    loss = dict(day_start=EQ / (1 - 0.05))                                                            # new risk is stopped
    hedge = o("HYPE", -1, 10.0, mid=33.0)                                                            # 330 short against 10 spot
    ok, _, _ = run(gate(tmp_path, spot=10.0, **loss), [hedge], {"HYPE": -0.33})
    assert ok == [hedge]
    ok, blocked, _ = run(gate(tmp_path, spot=5.0, **loss), [hedge], {"HYPE": -0.33})                 # past flat: new risk
    assert ok == [] and "no new risk" in blocked["HYPE"]
    ok, blocked, _ = run(gate(tmp_path, spot=None, **loss), [hedge], {"HYPE": -0.33})                # spot unknown: not a reduction
    assert ok == [] and "no new risk" in blocked["HYPE"]
    ok, blocked, _ = run(gate(tmp_path, spot=10.0, **loss), [o("HYPE", -1, 10.0, mid=33.0)], {"HYPE": -0.10})
    assert ok == [o("HYPE", -1, 10.0, mid=33.0)] and blocked == {}                                    # risk-reducing hedge sell never blocked by target
    ok, blocked, _ = run(gate(tmp_path, spot=10.0), [o("HYPE", -1, 11.0, mid=33.0)], {"HYPE": -0.10})
    assert ok == [] and "past its target" in blocked["HYPE"]                                          # past spot is non-reducing and still keeps to target


# ---------------------------------------------------------------- in the Executioner

class Spy(PaperVenue):
    """Records, at each submit, whether that order's ticket was already written."""

    def __init__(self, tmp_path, mids):
        super().__init__(tmp_path, lambda: mids, equity=EQ, cost_bp=0.0)
        self.seen = []

    def submit(self, order):
        t = (self.path.parent / og.TICKETS)
        self.seen.append((order.coin, t.exists() and f" {order.coin} at about" in t.read_text(encoding="utf-8")))
        return super().submit(order)


def test_the_executioner_sends_only_what_passes_and_tickets_go_first(tmp_path):
    v = Spy(tmp_path, {"BTC": 100.0, "ETH": 50.0})
    ex = Executioner(v, band=0.0, min_notional=1.0, gate=gate(tmp_path, max_orders_day=1))
    res = ex.execute(dec({"BTC": 0.2, "ETH": -0.1}), EQ, {}, v.mids())
    assert [c for c, _ in v.seen] == ["BTC"] and all(w for _, w in v.seen) and "day count" in res["skipped"]["ETH"]
    assert res["gate"]["blocked"].keys() == {"ETH"}


def test_a_failing_gate_leaves_reductions_only_and_a_gate_cannot_add_orders(tmp_path):
    class Broken:
        def check(self, *a):
            raise OSError("disk full")

    class Adds:
        def check(self, orders, d, equity, pos):
            return orders + [Order("DOGE", 1, 1e6, False, 1.0, "0xbad")], {}, {}
    v = PaperVenue(tmp_path, lambda: {"BTC": 100.0, "ETH": 50.0}, equity=EQ, cost_bp=0.0)
    v.s["qty"] = {"ETH": 4.0}
    res = Executioner(v, band=0.0, min_notional=1.0, gate=Broken()).execute(dec({"BTC": 0.2}), EQ, {"ETH": 4.0}, v.mids())
    assert [x["coin"] for x in res["orders"]] == ["ETH"] and res["orders"][0]["reduce_only"] and "reductions only" in res["skipped"]["BTC"]
    res = Executioner(v, band=0.0, min_notional=1.0, gate=Adds()).execute(dec({"BTC": 0.2}), EQ, {}, v.mids())
    assert [x["coin"] for x in res["orders"]] == ["BTC"]


def test_the_gate_never_blocks_an_order_the_executioner_plans_from_an_approved_review(tmp_path):
    """Random books through the Risk Officer and the Executioner's plan: with no day limits in play the gate passes every order."""
    rnd = random.Random(7)
    coins = [f"C{i}" for i in range(40)] + ["HYPE"]
    lim = RiskLimits(max_gross=6.0, max_coin=1.25, max_turnover=1e9, max_data_age_h=48.0)
    for k in range(300):
        mids = {c: math.exp(rnd.uniform(-6, 9)) for c in coins}
        eq = rnd.uniform(100, 1e6)
        pos = {c: rnd.choice([0.0, rnd.uniform(-0.2, 0.2)]) * eq / mids[c] for c in coins}
        tgt = {c: rnd.choice([0.0, rnd.uniform(-0.39, 0.39)]) for c in coins if rnd.random() < 0.8}
        tgt["HYPE"] = -rnd.uniform(0, 1.2)
        cur = {c: q * mids[c] / eq for c, q in pos.items() if q}
        d = review(tgt, cur, eq, 0.0, cycle_id=f"c{k}", limits=lim)
        plan = Executioner(PaperVenue(tmp_path, lambda: mids), band=0.003, min_notional=10.0, max_order_frac=1.5).plan(d, eq, pos, mids, set(coins))
        g = og.OrderGate(tmp_path / str(k), NOW, lim.max_coin, eq, 0.08, "HYPE", spot_qty=None, max_orders_day=10**9, max_orders_cycle=10**9)
        ok, blocked, _ = g.check(plan.orders, d, eq, pos)
        assert blocked == {}, (k, blocked)


# ---------------------------------------------------------------- in the cycle

def rig(tmp_path, equity=10_000.0):
    m = {"HYPE": 10.0, "BTC": 100.0, "ETH": 50.0}
    return PaperVenue(tmp_path, lambda: m, equity=equity, cost_bp=0.0), hx.PaperSpot(tmp_path, cost_bp=0.0), m


def targets(as_of="2026-11-10"):
    return {"as_of": as_of, "binance_sleeve_perps": {"BTC": -0.03, "ETH": 0.03}, "hype_sleeve": {"spot_HYPE": 1 / 3, "perp_HYPE": -1 / 3}}


def test_a_normal_cycle_goes_through_the_gate_with_tickets_and_a_count(tmp_path):
    v, s, _ = rig(tmp_path)
    r = hx.cycle(v, s, targets(), tmp_path, NOW)
    assert r["status"] == "traded" and r["gate"]["blocked"] == {} and r["gate"]["passed"] == 3 and abs(r["hedge_gap"]) < 1e-9
    assert json.loads((tmp_path / og.GATE_FILE).read_text(encoding="utf-8"))["orders"] == 3
    assert "hedge: brings spot plus perp nearer flat" in (tmp_path / og.TICKETS).read_text(encoding="utf-8")
    journal = json.loads((tmp_path / "journal.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert journal["gate"]["sent_today"] == 3


def test_a_soft_day_loss_holds_new_risk_in_the_cycle_and_keeps_the_hedge(tmp_path):
    v, s, m = rig(tmp_path)
    (tmp_path / "risk.json").write_text(json.dumps({"peak": 10_400.0, "day": "2026-11-12", "day_start": 10_400.0}), encoding="utf-8")   # 3.8 % down
    r = hx.cycle(v, s, targets(), tmp_path, NOW, max_day=0.06)                                       # soft limit 3 %, hard 6 %
    assert r["status"] == "traded" and set(r["gate"]["blocked"]) == {"BTC", "ETH"} and any("order gate blocked 2" in n for n in r["notes"])
    assert set(v.account()[1]) == {"HYPE"} and abs(r["hedge_gap"]) < 1e-9                         # the short that backs the spot still went


def test_a_flatten_is_never_held_by_the_gate(tmp_path):
    v, s, _ = rig(tmp_path)
    hx.cycle(v, s, targets(), tmp_path, NOW)
    (tmp_path / og.GATE_FILE).write_text("{ damaged", encoding="utf-8")
    (tmp_path / "FLATTEN").write_text("", encoding="utf-8")
    r = hx.cycle(v, s, targets(), tmp_path, NOW + pd.Timedelta(hours=1))
    assert r["status"] == "flattened" and r["gate"]["blocked"] == {} and v.account()[1] == {} and s.holding() == pytest.approx(0.0)


# ---------------------------------------------------------------- the price band on the testnet paths

class Ex:
    """A stand-in ccxt exchange. tick: price rounding, as a coarse tick would round."""

    def __init__(self, tick=1e-6):
        self.urls = {"api": {"public": "https://api.hyperliquid-testnet.xyz", "private": "https://api.hyperliquid-testnet.xyz"}}
        self.markets = {"BTC/USDC:USDC": {"swap": True, "quote": "USDC", "base": "BTC", "active": True}}
        self.tick, self.sent = tick, []

    def load_markets(self):
        return self.markets

    def amount_to_precision(self, sym, q):
        return f"{q:.6f}"

    def price_to_precision(self, sym, p):
        return repr(round(round(p / self.tick) * self.tick, 12))

    def create_order(self, sym, kind, side, amount, price, params):
        self.sent.append((sym, side, amount, price, params))
        return {"id": "1", "filled": amount, "average": price}


def test_the_sent_price_and_the_band():
    ex = Ex()
    assert exe.sent_price(ex, "BTC/USDC:USDC", 100.0, 1) == pytest.approx(100.5) and exe.sent_price(ex, "BTC/USDC:USDC", 100.0, -1) == pytest.approx(99.5)
    assert exe.price_band_breach(100.0, 100.5) is None and exe.price_band_breach(100.0, 101.0) is None
    assert "101 bp" in exe.price_band_breach(100.0, 101.01)
    for bad in (float("nan"), 0.0, None, "x"):
        assert exe.price_band_breach(bad, 100.0) and exe.price_band_breach(100.0, bad)
    assert exe.price_band_breach(0.0035, exe.sent_price(ex, "s", 0.003485, 1)) is None                # PUMP's price at a 1e-6 tick
    assert exe.MAX_SLIPPAGE == "0.005" and exe.PRICE_BAND_BP == 100.0


def test_the_testnet_venue_does_not_send_an_opening_order_outside_the_band(tmp_path):
    ex = Ex(tick=0.01)
    v = HyperliquidTestnetVenue(exchange=ex)
    f = v.submit(Order("BTC", 1, 1.0, False, 0.495, "0x1"))                                         # rounds to 0.50: 101 bp from the decision mid
    assert not f.ok and "price band" in f.error and ex.sent == []
    assert v.submit(Order("BTC", -1, 1.0, True, 0.5, "0x2")).ok and len(ex.sent) == 1               # a reduction is never held
    assert v.submit(Order("BTC", 1, 1.0, False, 100.0, "0x3")).ok and len(ex.sent) == 2


def stack_venue(tmp_path, ex):
    v = object.__new__(tn.StackTestnetVenue)
    v.ex, v.state, v.fills_path, v.runner = ex, tmp_path, tmp_path / "fills.jsonl", "stack_max"
    v.guard = lambda: None
    v.real_coin = lambda c: True
    v._closes = lambda o: True
    return v


def test_the_stack_testnet_venue_holds_an_opening_order_outside_the_band_before_it_owns_an_id(tmp_path):
    ex = Ex(tick=0.01)
    v = stack_venue(tmp_path, ex)
    f = v.submit(Order("BTC", 1, 100.0, False, 0.495, "0xaa"))
    assert not f.ok and "price band" in f.error and ex.sent == [] and not (tmp_path / tn.OWNED).exists()
    line = json.loads((tmp_path / "fills.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert not line["ok"] and "price band" in line["error"]
    assert v.submit(Order("BTC", -1, 100.0, True, 0.5, "0xab")).ok and len(ex.sent) == 1


def test_a_spot_buy_outside_the_band_is_not_sent_and_a_sale_is(tmp_path):
    ex = Ex(tick=0.01)
    ex.markets["HYPE/USDC"] = {"spot": True}
    spot = hx.TestnetSpot(HyperliquidTestnetVenue(exchange=ex))
    ok, err = spot.trade(1, 10.0, 0.495, "0x1")
    assert not ok and "price band" in err and ex.sent == []
    assert spot.trade(-1, 10.0, 0.5, "0x2") == (True, "") and len(ex.sent) == 1
    rs = object.__new__(tn.RecordedSpot)
    rs.venue, rs.ex, rs.stack = None, ex, stack_venue(tmp_path, ex)
    ok, err = rs.trade(1, 10.0, 0.495, "0x3")
    assert not ok and "price band" in err and len(ex.sent) == 1 and not (tmp_path / tn.OWNED).exists()
