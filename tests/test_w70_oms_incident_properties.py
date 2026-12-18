"""W70: every past order-path incident as a property (docs/OMS_STATE_MACHINE.md names the invariant each one proves).

Each test names its incident and where it is written up. A property is checked over seeded random inputs (no extra library), so a
failure prints its seed and replays exactly. Pure functions and small files only: no network, no key, no exchange object."""
from __future__ import annotations

import json
import math
import random

import pandas as pd
import pytest

from apex import ratelimit
from apex.desk import execution as E
from apex.desk.risk import RiskDecision, flatten_decision
from apex.live import exch_stops as xs
from apex.live import hl_core_exec as hx
from apex.live import inflight
from apex.live import order_gate as og
from apex.live import reconcile as rc

NOW = pd.Timestamp("2026-12-09 10:20")
COINS = ["BTC", "ETH", "SOL", "DOGE", "HYPE", "xyz:CL"]
BAD = [float("nan"), float("inf"), float("-inf"), 0.0, -5.0]
SEEDS = range(40)


class _Venue:
    name, first_open = "paper", None


def _orders(rng, n, reduce_share=0.5):
    out = []
    for k in range(n):
        coin = rng.choice(COINS)
        out.append(E.Order(coin, rng.choice([1, -1]), rng.uniform(0.01, 5.0), rng.random() < reduce_share, rng.uniform(0.5, 500.0),
                           E._cloid(f"c{k}", coin, str(k))))
    return out


# ---------------------------------------------------------------------------------------------------- I7: a flatten on any reading
@pytest.mark.parametrize("seed", SEEDS)
def test_a_flatten_plans_every_close_it_can_size_and_never_an_opening_whatever_the_equity_reads(seed):
    """execution.plan's note: 0 * NaN is NaN, so a FLATTEN on a bad equity read planned a NaN-sized OPENING order (which the gate
    then blocked) instead of the reduce-only close."""
    rng = random.Random(seed)
    pos = {c: rng.choice([rng.uniform(-3, 3), 0.0] + BAD[:3]) for c in COINS}
    mids = {c: rng.choice([rng.uniform(0.5, 500.0)] * 4 + BAD) for c in COINS if rng.random() < 0.9}
    tradable = {c for c in COINS if rng.random() < 0.9}
    equity = rng.choice(BAD + [1e-9, 5000.0, 1e12])
    plan = E.Executioner(_Venue()).plan(flatten_decision("operator flatten", "cyc"), equity, pos, mids, tradable)
    closable = {c for c in COINS if c in tradable and math.isfinite(pos[c]) and pos[c] != 0 and math.isfinite(mids.get(c, float("nan"))) and mids[c] > 0}
    assert {o.coin for o in plan.orders} == closable and len(plan.orders) == len(closable)
    for o in plan.orders:
        assert o.reduce_only and o.qty == abs(pos[o.coin]) and o.side == (1 if pos[o.coin] < 0 else -1) and math.isfinite(o.qty) and o.qty > 0


@pytest.mark.parametrize("seed", SEEDS)
def test_a_target_that_is_not_a_finite_number_never_becomes_an_order(seed):
    rng = random.Random(seed)
    pos = {c: rng.choice([0.0, rng.uniform(-2, 2)]) for c in COINS}
    mids = {c: rng.uniform(0.5, 500.0) for c in COINS}
    targets = {c: rng.choice([rng.uniform(-0.3, 0.3)] + BAD[:3]) for c in COINS}
    equity = rng.choice(BAD[:3] + [5000.0])
    plan = E.Executioner(_Venue()).plan(RiskDecision(True, targets, cycle_id="cyc"), equity, pos, mids, set(COINS))
    for o in plan.orders:
        assert math.isfinite(o.qty) and o.qty > 0 and math.isfinite(o.mid) and o.mid > 0
        if not o.reduce_only:
            assert math.isfinite(targets[o.coin]) and math.isfinite(equity)


# ---------------------------------------------------------------------------------------------------- I4, I9: the order gate
def _gate(tmp_path, rng, **k):
    state = tmp_path / f"g{rng.random()}"
    kind = rng.choice(["ok", "garbage", "full", "future"])
    if kind != "ok":
        state.mkdir(parents=True)
        body = {"garbage": "{not json", "full": json.dumps({"day": str(NOW.date()), "orders": 10 ** 9, "at": "x"}),
                "future": json.dumps({"day": "2999-01-01", "orders": 0, "at": "x"})}[kind]
        (state / og.GATE_FILE).write_text(body, encoding="utf-8")
    kw = dict(max_coin=rng.choice([0.05, float("nan"), float("inf")]), day_start=rng.choice([None, 5000.0, float("nan"), 9000.0]),
              max_day=rng.choice([0.03, float("nan")]))
    kw.update(k)
    return og.OrderGate(state, NOW, kw.pop("max_coin"), kw.pop("day_start"), kw.pop("max_day"), max_orders_cycle=rng.choice([1, 200]),
                        max_orders_minute=rng.choice([0, 200]), max_order_equity=rng.choice([0.4, float("nan")]), **kw), kind


@pytest.mark.parametrize("seed", SEEDS)
def test_reductions_pass_the_gate_whatever_its_state(tmp_path, seed):
    """order_gate.py's first rule ("getting out must always be possible"): an unreadable or full day count, a limit that is NaN, a cycle
    or minute cap already passed, no start of day, a day loss past the soft line, an equity that is not a number: none holds a close."""
    rng = random.Random(seed)
    gate, _ = _gate(tmp_path, rng)
    orders = _orders(rng, rng.randrange(1, 12))
    equity = rng.choice(BAD + [5000.0])
    d = RiskDecision(True, {c: rng.uniform(-0.05, 0.05) for c in COINS}, cycle_id="cyc")
    passed, blocked, summary = gate.check(list(orders), d, equity, {c: rng.uniform(-2, 2) for c in COINS})
    seen = set()
    for o in orders:
        if o.reduce_only and o.cloid not in seen:
            assert o in passed, (o, blocked.get(o.coin))
        seen.add(o.cloid)
    assert all(o in orders for o in passed) and summary["passed"] == len(passed)


@pytest.mark.parametrize("seed", SEEDS)
def test_nothing_opens_on_a_number_the_gate_cannot_trust(tmp_path, seed):
    """Fail closed: equity, the day's start or a limit that is NaN/Inf, an unreadable or future-dated count, compare False against
    everything, which would silently switch a check off."""
    rng = random.Random(seed)
    bad = rng.choice(["equity", "day_start", "max_coin", "max_day", "count"])
    kw = {"max_coin": 0.05, "day_start": 5000.0, "max_day": 0.03}
    equity = 5000.0
    if bad == "equity":
        equity = rng.choice(BAD)
    elif bad == "day_start":
        kw["day_start"] = rng.choice([None, float("nan"), float("inf"), 0.0])
    elif bad in ("max_coin", "max_day"):
        kw[bad] = float("nan")
    state = tmp_path / "g"
    if bad == "count":
        state.mkdir()
        (state / og.GATE_FILE).write_text(rng.choice(["{", json.dumps({"day": "2999-01-01", "orders": 0}), json.dumps({"day": str(NOW.date()), "orders": -1})]), encoding="utf-8")
    gate = og.OrderGate(state, NOW, kw["max_coin"], kw["day_start"], kw["max_day"])
    o = E.Order("BTC", 1, 0.001, False, 100000.0, "0x" + "1" * 32)                     # $100 toward a 5 % target of $5,000: fine on a good day
    passed, blocked, _ = gate.check([o], RiskDecision(True, {"BTC": 0.05}, cycle_id="cyc"), equity, {})
    assert passed == [] and "BTC" in blocked, bad


@pytest.mark.parametrize("seed", SEEDS)
def test_the_days_count_holds_every_passed_order_before_the_first_goes_and_a_release_never_undercounts(tmp_path, seed):
    """order_gate.record's rule: counted before they go, so a crash part way overcounts, never under."""
    rng = random.Random(seed)
    state = tmp_path / "g"
    gate = og.OrderGate(state, NOW, 0.05, 5000.0, 0.03)
    orders = _orders(rng, rng.randrange(1, 15), reduce_share=1.0)
    passed, _, summary = gate.check(list(orders), RiskDecision(True, {}, cycle_id="cyc"), 5000.0, {c: 9.0 for c in COINS})
    on_disk = json.loads((state / og.GATE_FILE).read_text(encoding="utf-8"))["orders"]
    assert on_disk == len(passed) == summary["sent_today"] and og.OrderGate(state, NOW, 0.05, 5000.0, 0.03).sent_today() == on_disk
    k = rng.randrange(0, len(passed) + 5)
    left = gate.release(k)
    assert left == max(len(passed) - k, 0) == og.OrderGate(state, NOW, 0.05, 5000.0, 0.03).sent_today()
    assert gate.release(10 ** 6) == 0                                                # never below what other cycles counted


# ---------------------------------------------------------------------------------------------------- I5: client ids
@pytest.mark.parametrize("seed", SEEDS)
def test_a_cycle_keeps_its_ids_while_an_order_is_unanswered_and_takes_new_ones_only_once_its_own_are_closed(tmp_path, seed):
    """DST-4 (docs/DST_FINDINGS_2026-11-20.md): a second pass in the same hour re-sent the first pass's ids. And the Track 2 audit of
    2026-11-27: BTC's filled order gave ETH's unanswered one a new id, so the venue could no longer drop its repeat."""
    rng = random.Random(seed)
    coins = rng.sample(COINS, rng.randrange(1, 5))
    base = f"hlcore-2026-12-08-{seed:010d}"
    closed = {c: rng.choice(list(hx._CLOID_LEGS)) for c in coins if rng.random() < 0.5}
    unanswered = {c: rng.choice(list(hx._CLOID_LEGS)) for c in coins if c not in closed and rng.random() < 0.4}
    lines = [inflight.open_line(E._cloid(base, c, leg), c, 1, 1.0, "p", 1) for c, leg in {**closed, **unanswered}.items()]
    lines += [{"c": E._cloid(base, c, leg), "t": 2, "ev": "close", "outcome": rng.choice(["fill", "rest", "reject", "cancel"])} for c, leg in closed.items()]
    if lines:
        inflight.append_lines(tmp_path / inflight.INFLIGHT, lines)
    got = hx._next_cycle_id(base, coins, tmp_path, _Venue())
    assert got == hx._next_cycle_id(base, coins, tmp_path, _Venue())                   # a restart works the same id out again
    if unanswered or not closed:
        assert got == base                                                             # the venue still drops a repeat of the open one
    else:
        assert got != base and got.startswith(base + "-")
        assert not {E._cloid(got, c, leg) for c in coins for leg in hx._CLOID_LEGS} & {E._cloid(base, c, leg) for c, leg in closed.items()}
    flat = hx._next_cycle_id(base, coins, tmp_path, _Venue(), flatten=True)
    assert (flat == base) == (not closed)                                              # a flatten is never held to an unanswered order's id


@pytest.mark.parametrize("seed", SEEDS)
def test_an_order_and_its_slices_have_ids_of_their_own_fixed_by_the_plan(seed):
    rng = random.Random(seed)
    o = E.Order(rng.choice(COINS), rng.choice([1, -1]), rng.uniform(1, 1e4), rng.random() < 0.5, rng.uniform(0.5, 500), E._cloid(f"cyc{seed}", "BTC", "open"))
    usd = rng.choice([None, 0.0, 50.0, 5e4, 1e9])
    kids = E.slices(o, usd)
    assert kids == E.slices(o, usd) and 1 <= len(kids) <= E.MAX_SLICES and len({k.cloid for k in kids}) == len(kids)
    assert math.isclose(sum(k.qty for k in kids), o.qty, rel_tol=1e-12) and all((k.coin, k.side, k.reduce_only, k.mid) == (o.coin, o.side, o.reduce_only, o.mid) for k in kids)
    if len(kids) > 1:
        assert o.cloid not in {k.cloid for k in kids} and {k.cloid for k in kids} == set(hx._slice_ids(o.cloid)[:len(kids)])


# ---------------------------------------------------------------------------------------------------- T5, T6: what an answer establishes
def test_a_timeout_a_rate_limit_or_a_dropped_connection_is_never_read_as_the_exchanges_refusal():
    """2026-11-18: any failed builder order, a timeout included, turned the builder markets off for good; and a record closed as
    REJECT on a timeout would let the same order go again while the venue may hold its fill."""
    from ccxt.base import errors as ce
    for cls in (ce.NetworkError, ce.RequestTimeout, ce.RateLimitExceeded, ce.ExchangeNotAvailable, ce.DDoSProtection, ce.OnMaintenance):
        assert inflight.refused(cls("hyperliquid POST https://api.hyperliquid.xyz/exchange")) is False, cls
    for e in (TimeoutError("x"), ConnectionError("x"), OSError("x"), RuntimeError("refusing"), ValueError("x"), KeyboardInterrupt()):
        assert inflight.refused(e) is False
    for word in inflight.TRANSIENT_WORDS:
        assert inflight.refused(ce.ExchangeError(f"hyperliquid {{'status':'err','response':'{word.upper()} now'}}")) is False, word
    for text in ("Insufficient margin to place order. asset=4", "Order must have minimum value of $10", "Reduce only order would increase position"):
        assert inflight.refused(ce.ExchangeError("hyperliquid " + text)) is True and inflight.refused(ce.InvalidOrder(text)) is True


@pytest.mark.parametrize("seed", SEEDS)
def test_a_record_is_closed_only_on_an_answer_that_establishes_what_happened(seed):
    rng = random.Random(seed)
    num = lambda: rng.choice([None, "x", float("nan"), float("inf"), 0, 0.0, -1.0, 2.5, "3.5"])       # noqa: E731
    a = {"filled": num(), "average": num(), "status": rng.choice([None, "open", "closed", "canceled", "cancelled", "expired", "rejected", "weird"])}
    got = inflight.outcome_of(a)

    def pos(v):
        try:
            return math.isfinite(float(v)) and float(v) > 0
        except (TypeError, ValueError):
            return False
    if pos(a["filled"]) and pos(a["average"]):
        assert got == inflight.FILL
    elif pos(a["filled"]):
        assert got is None                                                             # something traded, at a price nobody stated
    else:
        assert got == {"open": inflight.REST, "canceled": inflight.CANCEL, "cancelled": inflight.CANCEL, "expired": inflight.CANCEL,
                       "rejected": inflight.REJECT}.get(a["status"])
    assert inflight.outcome_of(rng.choice([None, [], "ok", 5])) is None


# ---------------------------------------------------------------------------------------------------- I8: a fill counts once
@pytest.mark.parametrize("seed", SEEDS)
def test_a_fill_is_counted_once_whatever_order_duplication_or_paging_the_venue_lists_it_in(seed):
    """DST-3: mainnet reconcile's ledger skipped a fill the venue listed after a newer one, and counted one twice when it came again."""
    rng = random.Random(seed)
    armed_ms = 1_000_000
    fills = [{"coin": rng.choice(COINS[:4]), "tid": 7000 + k, "time": armed_ms + rng.randrange(0, 60_000), "side": rng.choice("AB"),
              "sz": str(round(rng.uniform(0.01, 2.0), 4)), "cloid": f"0xours{k:04d}"} for k in range(rng.randrange(1, 40))]
    foreign = [{"coin": "BTC", "tid": 1, "time": armed_ms + 5, "side": "B", "sz": "9", "cloid": "0xnotours"}, {"coin": "@107", "tid": 2, "time": armed_ms + 6, "side": "B", "sz": "9", "cloid": "0xours0000"}]
    want = {}
    for f in fills:
        want[f["coin"]] = want.get(f["coin"], 0.0) + (1 if f["side"] == "B" else -1) * float(f["sz"])
    want = {c: q for c, q in want.items() if abs(q) > 1e-12}
    led, pos = {}, None
    ours = lambda c: c.startswith("0xours")                                            # noqa: E731
    for _ in range(rng.randrange(1, 6)):                                               # several readings, each some of the fills again, in any order
        seen = rng.sample(fills, rng.randrange(1, len(fills) + 1)) + rng.sample(fills, rng.randrange(0, len(fills) + 1)) + foreign
        rng.shuffle(seen)
        pos, led, why = rc.expected_from_fills(led, seen, ours, "0xme", "armed-1", armed_ms)
        assert why == ""
    pos, led, _ = rc.expected_from_fills(led, list(reversed(fills)), ours, "0xme", "armed-1", armed_ms)
    assert set(pos) == set(want) and all(math.isclose(pos[c], want[c], abs_tol=1e-9) for c in want)


def test_fills_read_page_by_page_are_each_kept_once_and_an_unfinished_history_is_no_history():
    rows = [{"coin": "BTC", "tid": k, "time": 1000 + k // 3} for k in range(rc.FILL_PAGE * 2 + 50)]

    def info(body):
        return [r for r in rows if r["time"] >= body["startTime"]][:rc.FILL_PAGE]
    got = rc.fills_since(info, "0xme", 0)
    assert got is not None and [r["tid"] for r in got] == [r["tid"] for r in rows]     # pages overlap on their boundary millisecond
    assert rc.fills_since(lambda body: rows[:rc.FILL_PAGE], "0xme", 0, pages=3) is None and rc.fills_since(lambda body: {"oops": 1}, "0xme", 0) is None


# ---------------------------------------------------------------------------------------------------- stops, by machine
@pytest.mark.parametrize("seed", SEEDS)
def test_one_machines_stops_are_never_anothers(seed):
    """2026-11-18: stop ids carried no machine, so two machines on one account each took the other's stops for their own and
    cancelled them."""
    rng = random.Random(seed)
    a, b = f"host-{rng.randrange(10 ** 6)}", f"pc-{rng.randrange(10 ** 6)}"
    args = (rng.choice(COINS), rng.choice([1, -1]), rng.uniform(0.01, 50), rng.uniform(0.5, 500))
    cid = xs.stop_cloid(*args, host=a)
    assert cid == xs.stop_cloid(*args, host=a) != xs.stop_cloid(*args, host=b)          # the same stop always has the same id
    assert xs.is_stop_cloid(cid) and xs.is_own_stop(cid, host=a) and not xs.is_own_stop(cid, host=b) and not xs.is_legacy_stop(cid)
    plain = E._cloid(f"cyc{seed}", "BTC", "open")
    assert not xs.is_stop_cloid(plain) and not xs.is_own_stop(plain, host=a)
    legacy = xs.LEGACY_PREFIX + "0" * (34 - len(xs.LEGACY_PREFIX))
    assert xs.is_own_stop(legacy, host=a) and xs.is_own_stop(legacy, host=b)           # stops from before the change are still cleaned up
    order = {"r": True, "c": cid, "t": {"trigger": {"isMarket": True, "tpsl": "sl", "triggerPx": "1"}}}
    assert xs.is_stop_order(order)
    for broken in ({**order, "r": False}, {**order, "c": plain}, {**order, "t": {"trigger": {"isMarket": True, "tpsl": "tp", "triggerPx": "1"}}},
                   {**order, "t": {"trigger": {"isMarket": False, "tpsl": "sl", "triggerPx": "1"}}}, {**order, "t": {"limit": {"tif": "Ioc"}}}):
        assert not xs.is_stop_order(broken)                                            # only a reduce-only market stop loss is ever one


# ---------------------------------------------------------------------------------------------------- I10: a trip holds
@pytest.mark.parametrize("seed", SEEDS)
def test_a_tripped_limit_stays_tripped_and_a_reading_that_is_not_a_number_moves_nothing(seed):
    """hl_core_exec.check_halt: once tripped it stays tripped until cleared by hand; NaN, Inf, a bool or text never sets a peak, a
    day's start or a trip (the gate holds openings on such a reading instead)."""
    rng = random.Random(seed)
    st, day, tripped_at, peak = {}, "2026-12-09", None, None
    for step in range(40):
        eq = rng.choice([rng.uniform(3000, 7000)] * 5 + [float("nan"), float("inf"), True, "abc", None, -10.0, 0.0])
        before = json.dumps(st, sort_keys=True, default=str)
        why = hx.check_halt(eq, st, day, max_dd=0.10, max_day=0.03)
        good = isinstance(eq, float) and math.isfinite(eq) and eq > 0
        if tripped_at is not None:
            assert why == tripped_at and st["tripped"] == tripped_at                   # whatever is read afterwards
            continue
        if not good and not (isinstance(eq, float) and math.isfinite(eq)):
            assert why is None and json.dumps(st, sort_keys=True, default=str) == before
            continue
        if good:
            peak = eq if peak is None else max(peak, eq)
            assert st["peak"] == peak
        if why:
            tripped_at = why
            assert st["tripped"] == why and ("drawdown" in why or "day loss" in why)


# ---------------------------------------------------------------------------------------------------- the request budget never blocks a trade
@pytest.mark.parametrize("seed", SEEDS)
def test_the_request_budget_never_makes_an_order_or_a_limit_read_wait(tmp_path, monkeypatch, seed):
    """ratelimit.py's rule: priority "trade" never waits and may overdraw; a broken or locked budget file fails open for it."""
    rng = random.Random(seed)
    broken = rng.random() < 0.5
    d = tmp_path / "rl"
    if broken:
        d.write_text("a file where the folder should be", encoding="utf-8")
    monkeypatch.setattr(ratelimit, "DIR", d)
    monkeypatch.setattr(ratelimit, "_BROKEN", {})
    slept = []
    for _ in range(30):
        w = rng.choice([1, 2, 20, 66, 5000, 10 ** 9, 0, -3, float("nan"), float("inf"), True, "x", None])
        assert ratelimit.acquire(w, "trade", bucket=f"b{seed}", sleep=slept.append) is True
    assert slept == []
    if not broken:
        assert ratelimit.level(f"b{seed}") >= ratelimit.DEBT_FLOOR
    assert ratelimit.acquire(float("nan"), "research", sleep=slept.append) is False     # research is refused a weight that is not a number


# ---------------------------------------------------------------------------------------------------- I6: the price band
@pytest.mark.parametrize("seed", SEEDS)
def test_an_opening_priced_outside_the_band_or_from_a_number_that_is_not_one_is_never_sent(seed):
    rng = random.Random(seed)
    mid = rng.uniform(0.0001, 1e5)
    bp = rng.uniform(0, 300)
    px = mid * (1 + rng.choice([1, -1]) * bp * 1e-4)
    why = E.price_band_breach(mid, px)
    assert (why is None) == (abs(px / mid - 1) * 1e4 <= E.PRICE_BAND_BP + 1e-9)
    for bad in BAD + [None, "x"]:
        assert E.price_band_breach(bad, px) and E.price_band_breach(mid, bad)
