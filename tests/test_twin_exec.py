"""The twin arbitrage executor: the registered rule decides, both legs go together, and nothing here can reach a signing venue.

No network: the core is fed recorded-shape feed messages and a clock, and the socket loop runs against a scripted connection."""
from __future__ import annotations

import ast
import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pandas as pd
import pytest

from apex import twin_tape as tt
from apex.desk.execution import Fill, Order, Venue
from apex.live import twin_exec as te
from apex.maker_exec import Market

A, B = tt.PAIRS[0]
C, D = tt.PAIRS[1]                                             # KR200 and EWY: EWY takes isolated margin only
KEY, KEY2 = f"{A}|{B}", f"{C}|{D}"
STEP = tt.STEP_MS
T0 = int(pd.Timestamp("2026-11-17 10:00").value // 1_000_000)  # on a 5-minute step
BASE = {p: pd.Series([0.0], index=[pd.Timestamp(T0, unit="ms") - pd.Timedelta(hours=1)]) for p in tt.PAIRS}
GROWTH = {c: True for c in tt.COINS}


def bbo(coin, mid, t, spread=0.01, sz=1000.0):
    """One `bbo` message as the feed sends it and hl_recorder reads it: prices and sizes are strings."""
    lv = lambda px: {"px": f"{px:.4f}", "sz": f"{sz}", "n": 3}
    return {"channel": "bbo", "data": {"coin": coin, "time": t, "bbo": [lv(mid - spread / 2), lv(mid + spread / 2)]}}


def l2(coin, bids, asks, t):
    side = lambda rows: [{"px": f"{px}", "sz": f"{sz}", "n": 1} for px, sz in rows]
    return {"channel": "l2Book", "data": {"coin": coin, "time": t, "levels": [side(bids), side(asks)]}}


def rig(tmp_path, now=T0 - 5_000, fail=None, limits=None, fee_bp=te.PAPER_FEE_BP, venue=te.PaperTwinVenue):
    board = te.Board()
    ex = te.TwinExecutor(venue(tmp_path, board, fee_bp=fee_bp, fail=fail), board, tmp_path, limits=limits, now_ms=now)
    ex.set_inputs(BASE, pd.DataFrame(), GROWTH)
    ex.calls = []
    send = ex.venue.submit_many
    ex.venue.submit_many = lambda orders: (ex.calls.append(list(orders)), send(orders))[1]
    return ex


def quote(ex, now, mids, **k):
    """A fresh quote for each market, stamped by the exchange 50 ms before it arrives."""
    for coin, mid in mids.items():
        ex.on_message(bbo(coin, mid, now - 50, **k), now)


def step(ex, slot, mids, **k):
    """Quotes half a second before a 5-minute step, then the clock passing it."""
    quote(ex, slot - 500, mids, **k)
    ex.on_clock(slot)


def lines(tmp_path, name):
    p = tmp_path / name
    return [json.loads(s) for s in p.read_text(encoding="utf-8").splitlines()] if p.exists() else []


def flat(ex):
    return ex.venue.account()[1] == {}


# ---- the feed as data
def test_the_board_reads_the_recorded_shapes_and_drops_what_it_cannot_trade_on():
    b = te.Board()
    b.now = T0
    assert b.on_message(bbo(A, 100.0, T0 - 10), T0) == A
    q, why = b.fresh(A)
    assert (q.bid, q.ask, q.bid_sz, q.t, q.recv) == (99.995, 100.005, 1000.0, T0 - 10, T0) and why == ""
    assert b.on_message(bbo(A, 90.0, T0 - 500), T0) is None and b.q[A].bid == 99.995           # an older message never replaces a newer quote
    assert b.on_message(bbo("BTC", 1.0, T0), T0) is None and "BTC" not in b.q                   # not a twin market
    assert b.on_message({"channel": "subscriptionResponse", "data": {"method": "subscribe"}}, T0) is None
    assert b.on_message(l2(B, [(99.99, 5), (99.98, 7)], [(100.01, 4), (100.02, 9)], T0), T0) == B
    assert (b.q[B].bid, b.q[B].ask_sz) == (99.99, 4.0) and b.behind(B, 1) == [(100.01, 4.0), (100.02, 9.0)]
    msg = bbo(A, 100.0, T0 + 1)
    msg["data"]["bbo"][0] = None                                                                 # one side of the book empty
    assert b.on_message(msg, T0 + 1) is None and b.fresh(A) == (None, "no quote")
    with pytest.raises(KeyError):
        b.on_message({"channel": "bbo", "data": {"coin": A}}, T0)


def test_a_quote_is_stale_by_its_arrival_and_by_the_feeds_own_delay():
    b = te.Board()
    b.on_message(bbo(A, 100.0, T0), T0)
    b.now = T0 + te.STALE_MS
    assert b.fresh(A)[0] is not None
    b.now = T0 + te.STALE_MS + 1
    assert b.fresh(A)[0] is None and "stale" in b.fresh(A)[1]
    b.on_message(bbo(B, 100.0, T0 - te.MAX_LAG_MS - 1), T0)       # read from the socket now, stamped by the exchange over 5 s ago
    b.now = T0
    assert b.fresh(B)[0] is None and "behind" in b.fresh(B)[1]


def test_an_order_takes_the_touch_then_the_levels_behind_it_and_never_passes_its_limit():
    b = te.Board()
    b.now = T0
    b.on_message(l2(A, [(99.99, 50)], [(100.01, 5), (100.02, 100), (101.0, 100)], T0), T0)
    q = b.q[A]
    got, cost = te.take(q, b.behind(A, 1), 1, 13.0, te.ioc_limit(q.mid, 1))
    assert got == 13.0 and cost == pytest.approx(5 * 100.01 + 8 * 100.02)
    got, _ = te.take(q, b.behind(A, 1), 1, 500.0, te.ioc_limit(q.mid, 1))
    assert got == 105.0                                          # 101.0 is past 0.5 % from the mid: an IOC stops there
    b.now = T0 + te.STALE_MS + 1
    assert b.behind(A, 1) == []                                  # depth as old as a stale quote is not filled against


# ---- the rule decides, the executor sends both legs together
def test_both_legs_go_in_one_call_and_the_pair_is_closed_the_same_way(tmp_path):
    ex = rig(tmp_path)
    step(ex, T0, {A: 100.5, B: 100.0})                           # a is 0.50 % rich: the rule shorts a and buys b
    assert len(ex.calls) == 1 and [(o.coin, o.side, o.reduce_only) for o in ex.calls[0]] == [(A, -1, False), (B, 1, False)]
    qa, qb = tt.LEG_USD / 100.5, tt.LEG_USD / 100.0
    assert ex.venue.account()[1] == pytest.approx({A: -qa, B: qb})
    pos = ex.st["open"][KEY]
    assert pos["sign"] == 1 and pos["t"] == T0 and [g["px"] for g in pos["in"]] == pytest.approx([100.495, 100.005])     # sold at the bid, bought at the ask
    d = lines(tmp_path, "decisions.jsonl")
    assert len(d) == 1 and d[0]["action"] == "enter" and d[0]["gap"] == pytest.approx(pos["gap"])       # the journal's gap is the rule's own

    step(ex, T0 + STEP, {A: 100.2, B: 100.0})                    # 0.20 %: over the 0.10 % exit, held
    assert len(ex.calls) == 1 and lines(tmp_path, "decisions.jsonl")[-1]["action"] == "hold"
    step(ex, T0 + 2 * STEP, {A: 100.05, B: 100.0})               # 0.05 %: out, both legs in one call again
    assert len(ex.calls) == 2 and [(o.coin, o.side, o.reduce_only) for o in ex.calls[1]] == [(A, 1, True), (B, -1, True)]
    assert flat(ex) and not ex.st["open"] and not ex.st["closing"]
    tr = lines(tmp_path, "trades.jsonl")[0]
    assert (tr["pair"], tr["open"], tr["close"], tr["why"], tr["legs"]) == (KEY, T0, T0 + 2 * STEP, "rule", 2)
    assert tr["mid_usd"] == pytest.approx(0.45 * qa) and tr["spread_usd"] == pytest.approx(0.005 * 2 * (qa + qb))
    notional = qa * (100.495 + 100.055) + qb * (100.005 + 99.995)
    assert tr["fee_usd"] == pytest.approx(9e-4 * notional) and tr["fee_reg_usd"] == pytest.approx(0.9e-4 * notional)   # 9 bp a side charged, the registered 0.9 beside it
    assert tr["net_usd"] == pytest.approx(tr["mid_usd"] - tr["spread_usd"] - tr["fee_usd"])
    assert ex.venue.account()[0] == pytest.approx(tt.BOOK_USD + tr["net_usd"])
    fills = lines(tmp_path, "fills.jsonl")
    assert len(fills) == 4 and all(f["ok"] and f["cost_bp"] == pytest.approx(0.5, rel=0.02) for f in fills)
    assert ex.st["counts"]["entered"] == 1 and ex.st["counts"]["closed"] == 1 and ex.st["counts"]["failed_pairs"] == 0


def test_a_step_is_decided_once_however_many_quotes_arrive(tmp_path):
    ex = rig(tmp_path)
    for k in range(20):
        quote(ex, T0 + k * 100, {A: 100.0, B: 100.0})
        ex.on_clock(T0 + k * 100 + 50)
    assert [d["slot"] for d in lines(tmp_path, "decisions.jsonl") if d["pair"] == KEY] == [T0]


def tape(path_a, minutes):
    """test_twin_tape's synthetic tape: a follows path_a(minute), b stays at 100; quotes every 10 s, prints through both sides."""
    rows, trades, tid = {A: [], B: []}, {A: [], B: []}, 0
    for s in range(0, minutes * 60, 10):
        t = T0 + s * 1000
        for c, mid in ((A, path_a(s / 60)), (B, 100.0)):
            rows[c].append({"time": t, "coin": c, "bid": round(mid - 0.005, 4), "bid_sz": 1e6, "ask": round(mid + 0.005, 4), "ask_sz": 1e6})
            if s % 20 == 0:
                for px, side in ((mid - 0.01, "A"), (mid + 0.01, "B")):
                    tid += 1
                    trades[c].append({"time": t + 1, "coin": c, "px": round(px, 4), "sz": 1e6, "side": side, "tid": tid})
    return {c: Market(pd.DataFrame(rows[c]), pd.DataFrame(trades[c])) for c in (A, B)}


def test_entries_exits_and_sums_are_the_registered_rules_on_the_same_prices(tmp_path, monkeypatch):
    path = lambda m: 100.5 if 10 <= m < 60 else (99.5 if 90 <= m < 120 else 100.0)
    M, end = tape(path, 150), T0 + 140 * 60_000
    ex = rig(tmp_path, fee_bp=tt.TAKER_BP[True])
    for t in range(T0, end, STEP):
        quote(ex, t, {A: path((t - T0) / 60_000), B: 100.0}, sz=1e6)
        ex.on_clock(t)
    mine = [t for t in lines(tmp_path, "trades.jsonl") if t["pair"] == KEY]
    registered = tt.Book(te.RULE, GROWTH)                         # twin_tight as registered: resting orders, crossing after 5 minutes
    registered.run(M, BASE, pd.DataFrame(), T0, end)
    theirs = registered.state["trades"]
    assert [(t["open"], t["close"], t["sign"]) for t in mine] == [(t["open"], t["close"], t["sign"]) for t in theirs] and len(mine) == 2
    assert [t["gap_in"] for t in mine] == pytest.approx([t["gap_in"] for t in theirs], abs=1e-6)
    monkeypatch.setitem(tt.RULES, "tight_taker", {**tt.RULES[te.RULE], "policy": "A"})     # the same signals crossed at the decision
    taker = tt.Book("tight_taker", GROWTH)
    taker.run(M, BASE, pd.DataFrame(), T0, end)
    for got, want in zip(mine, taker.state["trades"]):
        for k in ("mid_usd", "spread_usd", "fee_usd", "net_usd"):
            assert got[k] == pytest.approx(want[k], rel=1e-9, abs=1e-9), k


def test_the_rule_and_its_numbers_are_imported_not_restated():
    numbers = {n.value for n in ast.walk(ast.parse(Path(te.__file__).read_text(encoding="utf-8")))
               if isinstance(n, ast.Constant) and isinstance(n.value, (int, float)) and not isinstance(n.value, bool)}
    theirs = {v[k] for v in tt.RULES.values() for k in ("enter", "leave")} | {tt.BASE_BARS, tt.MAX_HOLD_MS, tt.STEP_MS, *tt.TAKER_BP.values()}
    assert not numbers & theirs, numbers & theirs                # entries, exits, baseline, hold limit, step, taker fees: none is typed in again
    assert te.PAPER_FEE_BP == tt.TAKER_BP[False] == 9.0 and te.Limits().total_cap_usd == tt.BOOK_USD and te.Limits().daily_loss_usd == 0.03 * tt.BOOK_USD
    assert te.RULE in tt.RULES and issubclass(te._Asked, tt.Book) and "_step" not in vars(te._Asked)
    assert te.WINDOW_MS == 30_000 and te.STALE_MS == 2_000


def test_the_rules_inputs_load_from_the_builder_bars_as_the_tape_book_loads_them(tmp_path):
    root = tmp_path / "xyz"
    (root / "h4").mkdir(parents=True)
    (root / "funding").mkdir()
    (root / "universe.json").write_text(json.dumps({"xyz": [{"name": A, "growthMode": "enabled"}, {"name": B}], "io": [], "para": []}), encoding="utf-8")
    idx = pd.date_range(end=pd.Timestamp(T0, unit="ms") - pd.Timedelta(hours=6), periods=tt.BASE_MIN + 5, freq="4h")
    for coin, px in ((A, 101.0), (B, 100.0)):
        pd.DataFrame({"c": px}, index=idx).to_parquet(root / "h4" / f"{coin.replace(':', '_')}.parquet")
    pd.DataFrame({"rate": 0.0001}, index=pd.date_range(end=pd.Timestamp(T0, unit="ms"), periods=48, freq="h")).to_parquet(root / "funding" / f"{A.replace(':', '_')}.parquet")
    base, F, growth = te.load_inputs(pd.Timestamp(T0, unit="ms"), root)
    assert list(base) == [(A, B)] and base[(A, B)].iloc[-1] == pytest.approx(0.00995, abs=1e-5)      # a has sat 1 % over b: that is the norm
    assert growth[A] is True and growth[B] is False and growth[C] is True and list(F.columns) == [A]
    ex = rig(tmp_path / "state")
    ex.set_inputs(base, F, growth)
    step(ex, T0, {A: 101.5, B: 100.0})                           # 0.49 % over the norm, but b pays the standard 9 bp: under three round trips
    assert lines(tmp_path / "state", "decisions.jsonl")[0]["action"] == "none" and ex.calls == []
    ex.set_inputs(base, F, {**growth, B: True})
    step(ex, T0 + STEP, {A: 101.5, B: 100.0})
    pos = ex.st["open"][KEY]
    assert pos["gap"] == pytest.approx(0.00493, abs=1e-5) and pos["in"][1]["fee_reg_usd"] == pytest.approx(0.9e-4 * tt.LEG_USD, rel=1e-3)
    step(ex, T0 + STEP + 2 * 3_600_000, {A: 101.0, B: 100.0})     # back at the norm two funding hours later
    tr = lines(tmp_path / "state", "trades.jsonl")[0]
    assert tr["funding_usd"] == pytest.approx(2 * 0.0001 * tt.LEG_USD) and tr["net_usd"] == pytest.approx(tr["mid_usd"] - tr["spread_usd"] - tr["fee_usd"] + tr["funding_usd"])


# ---- leg risk
def test_one_leg_fails_and_the_other_is_closed_at_once(tmp_path):
    ex = rig(tmp_path, fail=lambda o: "exchange refused the order" if o.coin == B and not o.reduce_only else None)
    step(ex, T0, {A: 100.5, B: 100.0})
    assert len(ex.calls) == 2 and [(o.coin, o.side, o.reduce_only) for o in ex.calls[1]] == [(A, 1, True)]     # the entry, then the filled leg bought back
    assert flat(ex) and not ex.st["open"] and not ex.st["closing"] and ex.st["counts"]["failed_pairs"] == 1
    tr = lines(tmp_path, "trades.jsonl")[0]
    qa = tt.LEG_USD / 100.5
    assert tr["why"] == "failed_pair" and tr["legs"] == 1 and tr["net_usd"] == pytest.approx(-0.01 * qa - 9e-4 * qa * (100.495 + 100.505))
    ev = [e for e in lines(tmp_path, "events.jsonl") if e["event"] == "failed_pair"][0]
    assert ev["legs"][1]["error"] == "exchange refused the order" and ev["legs"][1]["filled"] == 0.0
    refused = [f for f in lines(tmp_path, "fills.jsonl") if not f["ok"]]
    assert len(refused) == 1 and refused[0]["coin"] == B and refused[0]["fee_usd"] == 0.0


def test_a_short_fill_is_a_failed_pair_and_both_legs_are_closed(tmp_path):
    class Short(te.PaperTwinVenue):
        def _match(self, o):
            return super()._match(Order(o.coin, o.side, o.qty / 2, o.reduce_only, o.mid, o.cloid) if o.coin == B and not o.reduce_only else o)

    ex = rig(tmp_path, venue=Short)
    step(ex, T0, {A: 100.5, B: 100.0})
    assert flat(ex) and not ex.st["open"] and ex.st["counts"]["failed_pairs"] == 1
    assert sorted(o.coin for o in ex.calls[1]) == [A, B] and all(o.reduce_only for o in ex.calls[1])
    assert lines(tmp_path, "trades.jsonl")[0]["legs"] == 2


def test_a_close_that_fails_is_tried_again_on_the_next_fresh_quote_under_a_new_id(tmp_path):
    refuse_close = [True]

    def fail(o):
        if o.coin == B and not o.reduce_only:
            return "refused"
        if o.reduce_only and refuse_close[0]:
            refuse_close[0] = False
            return "refused"
        return None

    ex = rig(tmp_path, fail=fail)
    step(ex, T0, {A: 100.5, B: 100.0})
    assert ex.venue.account()[1] == pytest.approx({A: -tt.LEG_USD / 100.5}) and ex.st["closing"][KEY]["tries"] == 1
    quote(ex, T0 + 400, {A: 100.5})
    assert len(ex.calls) == 2                                    # under a second since the last try: not yet
    quote(ex, T0 + 1_200, {A: 100.6})
    assert len(ex.calls) == 3 and flat(ex) and not ex.st["closing"]
    assert ex.calls[1][0].cloid != ex.calls[2][0].cloid
    assert lines(tmp_path, "trades.jsonl")[0]["tries"] == 2


def test_a_venue_that_keeps_refusing_a_close_is_asked_at_a_doubling_wait(tmp_path):
    ex = rig(tmp_path, fail=lambda o: "refused" if o.reduce_only or o.coin == B else None)
    step(ex, T0, {A: 100.5, B: 100.0})
    for k in range(1, 21):
        quote(ex, T0 + k * 500, {A: 100.5})
    assert [c[0].reduce_only for c in ex.calls] == [False, True, True, True, True]         # tries at 0, 1, 3 and 7 s, not twenty
    assert ex.st["closing"][KEY]["tries"] == 4 and ex.venue.account()[1] != {}


def test_three_failed_pairs_stop_entries_for_the_day(tmp_path):
    ex = rig(tmp_path, fail=lambda o: "refused" if o.coin == B and not o.reduce_only else None)
    for k in range(4):
        step(ex, T0 + k * STEP, {A: 100.5, B: 100.0})
    assert ex.st["counts"]["failed_pairs"] == 3 and flat(ex)
    last = [d for d in lines(tmp_path, "decisions.jsonl") if d["pair"] == KEY][-1]
    assert last["action"] == "blocked" and "failed pairs today" in last["why"]


def test_a_thin_book_blocks_the_pair_before_either_leg_is_sent(tmp_path):
    ex = rig(tmp_path)
    quote(ex, T0 - 500, {A: 100.5})
    quote(ex, T0 - 500, {B: 100.0}, sz=1.0)                      # 1 shown, about 13 wanted
    ex.on_clock(T0)
    d = lines(tmp_path, "decisions.jsonl")[0]
    assert d["want"] == "enter" and d["action"] == "blocked" and "thin book" in d["why"] and ex.calls == []


def test_the_leg_failure_drill_is_one_shot(tmp_path):
    ex = rig(tmp_path)
    (tmp_path / "DRILL_LEG_FAIL").write_text("", encoding="utf-8")
    step(ex, T0, {A: 100.5, B: 100.0})
    assert not (tmp_path / "DRILL_LEG_FAIL").exists() and ex.st["counts"]["failed_pairs"] == 1 and flat(ex)
    step(ex, T0 + STEP, {A: 100.5, B: 100.0})
    assert KEY in ex.st["open"]                                  # the next pair is not refused


def test_a_venue_that_does_not_say_how_much_filled_is_answered_from_its_positions(tmp_path):
    class Mute(te.PaperTwinVenue):
        def submit_many(self, orders):
            return [Fill(f.coin, True, None, None) if f.ok else f for f in super().submit_many(orders)]

    ex = rig(tmp_path, venue=Mute)
    step(ex, T0, {A: 100.5, B: 100.0})
    assert ex.st["open"][KEY]["qty"] == pytest.approx([tt.LEG_USD / 100.5, tt.LEG_USD / 100.0])
    step(ex, T0 + STEP, {A: 100.0, B: 100.0})
    assert flat(ex) and len(lines(tmp_path, "trades.jsonl")) == 1


# ---- stale quotes, reconnects
def test_a_stale_leg_holds_the_decision_until_both_are_fresh_or_the_step_is_skipped(tmp_path):
    ex = rig(tmp_path)
    quote(ex, T0 - 3_000, {B: 100.0})
    quote(ex, T0 - 100, {A: 100.5})
    ex.on_clock(T0)
    assert lines(tmp_path, "decisions.jsonl") == [] and ex.calls == []       # b's quote is 3 s old: nothing is decided on it
    quote(ex, T0 + 4_900, {A: 100.5})
    quote(ex, T0 + 5_000, {B: 100.0})
    d = lines(tmp_path, "decisions.jsonl")[0]
    assert (d["slot"], d["now"], d["action"]) == (T0, T0 + 5_000, "enter") and ex.st["open"][KEY]["t"] == T0

    quote(ex, T0 + STEP - 100, {A: 100.0})                       # the next step: only a is quoted inside the 30 s
    ex.on_clock(T0 + STEP)
    ex.on_clock(T0 + STEP + te.WINDOW_MS + 1)
    d = [x for x in lines(tmp_path, "decisions.jsonl") if x["pair"] == KEY][-1]
    assert (d["slot"], d["action"]) == (T0 + STEP, "skip") and "stale" in d["why"] and KEY in ex.st["open"]
    quote(ex, T0 + STEP + 60_000, {A: 100.0, B: 100.0})          # fresh again, but mid-step: the rule's cadence is kept
    assert KEY in ex.st["open"] and len(ex.calls) == 1


def test_the_paper_venue_refuses_a_stale_quote_and_a_reduce_only_with_nothing_to_reduce(tmp_path):
    ex = rig(tmp_path)
    quote(ex, T0, {A: 100.0})
    assert ex.venue.submit(Order(A, 1, 1.0, True, 100.0, "0x01")).error == "reduce-only: nothing to reduce"
    ex.board.now = T0 + te.STALE_MS + 1
    f = ex.venue.submit(Order(A, 1, 1.0, False, 100.0, "0x02"))
    assert not f.ok and "stale" in f.error and flat(ex)
    assert ex.venue.submit(Order("BTC", 1, 1.0, False, 100.0, "0x03")).error == "not a twin market"
    assert not ex.venue.submit(Order(B, 1, 1.0, False, 100.0, "0x04")).ok                 # never quoted


def test_a_disconnect_drops_every_quote_and_the_position_is_held_through_it(tmp_path):
    ex = rig(tmp_path)
    ex.on_connect(T0 - 4_000)
    step(ex, T0, {A: 100.5, B: 100.0})
    ex.on_disconnect(T0 + 10_000, "ConnectionError: closed")
    assert ex.board.q == {} and ex.st["counts"]["reconnects"] == 1 and KEY in ex.st["open"]
    ex.on_clock(T0 + STEP)                                       # a converged gap would be an exit, but there is no price to act on
    ex.on_clock(T0 + STEP + te.WINDOW_MS + 1)
    assert [d["action"] for d in lines(tmp_path, "decisions.jsonl") if d["pair"] == KEY] == ["enter", "skip"]
    ex.on_connect(T0 + 2 * STEP - 2_000)
    step(ex, T0 + 2 * STEP, {A: 100.0, B: 100.0})
    assert flat(ex) and ex.write_status(T0 + 2 * STEP)["connected"] is True
    assert [e["event"] for e in lines(tmp_path, "events.jsonl")] == ["connected", "disconnected", "connected"]


class Script:
    """A stand-in for websockets.connect: each connection plays its (seconds later, message) list, then the line drops."""

    def __init__(self, clock, connections):
        self.clock, self.connections, self.sent = clock, list(connections), []

    def __call__(self):
        if not self.connections:
            raise OSError("network unreachable")
        return _Socket(self, self.connections.pop(0))


class _Socket:
    def __init__(self, script, items):
        self.script, self.items = script, list(items)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def send(self, text):
        self.script.sent.append(json.loads(text))

    async def recv(self):
        if not self.items:
            raise ConnectionError("closed")
        dt, msg = self.items.pop(0)
        self.script.clock[0] += dt
        return msg if isinstance(msg, str) else json.dumps(msg)


def test_the_socket_loop_subscribes_trades_and_reconnects_with_a_doubling_wait(tmp_path, monkeypatch):
    monkeypatch.setattr(te, "LOG", tmp_path / "twin_exec.log")
    clock = [T0 / 1000 - 1.0]
    ms = lambda: int(round(clock[0] * 1000))
    first = [(0.0, bbo(A, 100.5, T0 - 1_050)), (0.0, bbo(B, 100.0, T0 - 1_050)), (0.1, "not json"), (1.0, bbo(A, 100.5, T0 + 50))]
    second = [(0.5, bbo(A, 100.5, T0 + 2_000)), (0.0, {"channel": "bbo", "data": {"coin": A}})]
    script = Script(clock, [first, second])
    board = te.Board()
    ex = te.TwinExecutor(te.PaperTwinVenue(tmp_path, board), board, tmp_path, now_ms=ms())
    waits = []

    async def sleep(s):
        waits.append(s)
        clock[0] += s if len(waits) < 4 else 3_600

    out = asyncio.run(te.feed(ex, connect=script, minutes=5, inputs=lambda: (BASE, pd.DataFrame(), GROWTH), clock=lambda: clock[0], sleep=sleep))
    assert waits == [1, 1, 2, 4] and out["reconnects"] == 4       # back to 1 s only after data flowed; a dead line doubles
    subs = [(s["subscription"]["type"], s["subscription"]["coin"]) for s in script.sent]
    assert subs == [(k, c) for c in tt.COINS for k in ("bbo", "l2Book")] * 2 and all(s["method"] == "subscribe" for s in script.sent)
    assert KEY in ex.st["open"] and ex.st["open"][KEY]["t"] == T0  # decided on the message that crossed the step, both legs fresh
    assert ex.st["counts"]["bad_messages"] == 2 and ex.board.q == {}     # the frame that was not JSON and the bbo with no prices
    assert [e["event"] for e in lines(tmp_path, "events.jsonl")].count("bad_message") == 2
    assert json.loads((tmp_path / "status.json").read_text(encoding="utf-8"))["paper"] is True


def test_a_fault_in_the_executor_ends_the_loop_and_is_not_taken_for_a_dropped_line(tmp_path, monkeypatch):
    monkeypatch.setattr(te, "LOG", tmp_path / "twin_exec.log")
    clock = [T0 / 1000 - 1.0]
    script = Script(clock, [[(0.0, bbo(A, 100.5, T0 - 1_050)), (0.0, bbo(B, 100.0, T0 - 1_050)), (1.1, bbo(A, 100.5, T0 + 50))], []])
    board = te.Board()
    ex = te.TwinExecutor(te.PaperTwinVenue(tmp_path, board), board, tmp_path, now_ms=int(clock[0] * 1000))

    def full(name, row):
        raise OSError("disk full")
    ex._append = full
    waits = []

    async def sleep(s):
        waits.append(s)

    with pytest.raises(RuntimeError, match="could not keep its state"):
        asyncio.run(te.feed(ex, connect=script, minutes=5, inputs=lambda: (BASE, pd.DataFrame(), GROWTH), clock=lambda: clock[0], sleep=sleep))
    assert waits == [] and len(script.connections) == 1 and flat(ex)          # no reconnect, and nothing was sent after the journal failed


# ---- HALT, caps, the daily loss stop
def test_halt_stops_entries_and_rule_exits_and_leaves_the_protections_working(tmp_path):
    ex = rig(tmp_path, limits=te.Limits(daily_loss_usd=20.0))
    (tmp_path / "HALT").write_text("", encoding="utf-8")
    step(ex, T0, {A: 100.5, B: 100.0})
    assert ex.calls == [] and lines(tmp_path, "decisions.jsonl")[0]["why"] == "HALT"
    (tmp_path / "HALT").unlink()
    step(ex, T0 + STEP, {A: 100.5, B: 100.0})
    assert KEY in ex.st["open"]
    (tmp_path / "HALT").write_text("", encoding="utf-8")
    step(ex, T0 + 2 * STEP, {A: 100.0, B: 100.0})                # the rule wants out; HALT holds it
    d = [x for x in lines(tmp_path, "decisions.jsonl") if x["pair"] == KEY][-1]
    assert (d["want"], d["action"], d["why"]) == ("exit", "blocked", "HALT") and KEY in ex.st["open"]
    quote(ex, T0 + 2 * STEP + 10_000, {A: 104.0, B: 100.0})      # the short leg runs 3.5 %: about $46 lost on a $20 stop
    quote(ex, T0 + 2 * STEP + 11_100, {A: 104.0, B: 100.0})
    assert flat(ex) and ex.st["counts"]["loss_stops"] == 1       # the stop fires under HALT
    assert ex.write_status(T0 + 2 * STEP + 12_000)["halt"] is True


def test_caps_block_a_pair_and_the_whole_book(tmp_path):
    ex = rig(tmp_path / "pair", limits=te.Limits(pair_cap_usd=2_000.0))
    step(ex, T0, {A: 100.5, B: 100.0})
    d = lines(tmp_path / "pair", "decisions.jsonl")[0]
    assert d["action"] == "blocked" and "pair cap" in d["why"] and ex.calls == []
    ex = rig(tmp_path / "total", limits=te.Limits(total_cap_usd=3_000.0))
    step(ex, T0, {A: 100.5, B: 100.0, C: 201.0, D: 200.0})
    by = {x["pair"]: x for x in lines(tmp_path / "total", "decisions.jsonl")}
    assert by[KEY]["action"] == "enter" and by[KEY2]["action"] == "blocked" and "total cap" in by[KEY2]["why"]
    assert set(ex.venue.account()[1]) == {A, B}
    assert rig(tmp_path / "default").lim == te.Limits() and te.Limits().total_cap_usd >= len(tt.PAIRS) * 2 * tt.LEG_USD     # the defaults let the rule hold all three


def test_limits_come_from_config_and_a_slip_stops_the_start(tmp_path):
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"total_cap_usd": 3000, "daily_loss_usd": 50}), encoding="utf-8")
    assert te.load_limits(cfg) == te.Limits(total_cap_usd=3000.0, daily_loss_usd=50.0)
    board = te.Board()
    assert te.TwinExecutor(te.PaperTwinVenue(tmp_path, board), board, tmp_path, now_ms=T0).lim.total_cap_usd == 3000.0
    for bad in ({"total_cap": 1}, {"total_cap_usd": -1}, {"total_cap_usd": "3000"}, {"daily_loss_usd": float("nan")}, {"enter": 0.001}, {"pair_cap_usd": True}):
        cfg.write_text(json.dumps(bad), encoding="utf-8")
        with pytest.raises(ValueError):
            te.load_limits(cfg)


def test_the_daily_loss_stop_goes_flat_holds_flat_and_lifts_the_next_day(tmp_path):
    ex = rig(tmp_path, limits=te.Limits(daily_loss_usd=20.0))
    step(ex, T0, {A: 100.5, B: 100.0, C: 201.0, D: 200.0})
    assert set(ex.st["open"]) == {KEY, KEY2}
    quote(ex, T0 + 10_000, {A: 104.0})                           # one look past the stop
    quote(ex, T0 + 10_200, {A: 100.5})                           # and back: a single bad quote flattens nothing
    quote(ex, T0 + 12_000, {A: 100.5})
    assert set(ex.st["open"]) == {KEY, KEY2} and ex.st["counts"]["loss_stops"] == 0
    quote(ex, T0 + 20_000, {A: 104.0, B: 100.0, C: 201.0, D: 200.0})
    n = len(ex.calls)
    quote(ex, T0 + 21_100, {A: 104.0, B: 100.0, C: 201.0, D: 200.0})    # seen again over a second later: everything is closed
    assert flat(ex) and not ex.st["open"] and ex.st["counts"]["loss_stops"] == 1
    assert [sorted(o.coin for o in c) for c in ex.calls[n:]] == [sorted([A, B]), sorted([C, D])] and all(o.reduce_only for c in ex.calls[n:] for o in c)
    assert {t["why"] for t in lines(tmp_path, "trades.jsonl")} == {"loss_stop"}
    step(ex, T0 + STEP, {A: 100.5, B: 100.0})
    d = [x for x in lines(tmp_path, "decisions.jsonl") if x["pair"] == KEY][-1]
    assert d["action"] == "blocked" and "daily loss stop" in d["why"] and flat(ex)
    assert ex.write_status(T0 + STEP)["stopped"] is True
    tomorrow = T0 + 15 * 3_600_000                               # 01:00 UTC the next day
    step(ex, tomorrow, {A: 100.5, B: 100.0})
    assert KEY in ex.st["open"] and ex.write_status(tomorrow)["stopped"] is False


# ---- restarts: what landed is established, nothing is sent twice
def crash_after_send(ex):
    def boom(now, fills):
        raise RuntimeError("the process died after the orders went")
    ex._settle_entry = boom


def again(tmp_path, now, **k):
    return rig(tmp_path, now=now, **k)


def test_a_restart_adopts_a_pair_that_landed_and_sends_nothing_again(tmp_path):
    ex = rig(tmp_path)
    crash_after_send(ex)
    with pytest.raises(RuntimeError):
        step(ex, T0, {A: 100.5, B: 100.0})
    assert json.loads((tmp_path / "book.json").read_text(encoding="utf-8"))["pending"]["key"] == KEY       # the intent was on disk first
    new = again(tmp_path, T0 + 60_000)
    assert new.st["pending"] is None and new.st["open"][KEY]["qty"] == pytest.approx([tt.LEG_USD / 100.5, tt.LEG_USD / 100.0])
    assert new.st["open"][KEY]["in"][0]["px"] == pytest.approx(100.495) and new.st["mismatch"] is None and new.st["counts"]["entered"] == 1
    quote(new, T0 + 61_000, {A: 100.5, B: 100.0})
    new.on_clock(T0 + 62_000)
    assert new.calls == []                                       # the step it was decided in is not decided again
    assert [e["order"] for e in lines(tmp_path, "events.jsonl") if e["event"] == "recovered"] == ["entry"]


def test_a_restart_drops_an_entry_that_never_reached_the_venue(tmp_path):
    ex = rig(tmp_path)

    def dead(orders):
        raise RuntimeError("the process died before the orders went")
    ex.venue.submit_many = dead
    with pytest.raises(RuntimeError):
        step(ex, T0, {A: 100.5, B: 100.0})
    new = again(tmp_path, T0 + 60_000)
    assert new.st["pending"] is None and not new.st["open"] and not new.st["closing"] and flat(new) and new.st["mismatch"] is None


def test_a_restart_closes_the_one_leg_that_landed(tmp_path):
    fail = lambda o: "refused" if o.coin == B and not o.reduce_only else None
    ex = rig(tmp_path, fail=fail)
    crash_after_send(ex)
    with pytest.raises(RuntimeError):
        step(ex, T0, {A: 100.5, B: 100.0})
    new = again(tmp_path, T0 + 60_000, fail=fail)
    assert new.st["closing"][KEY]["why"] == "failed_pair" and new.venue.account()[1] == pytest.approx({A: -tt.LEG_USD / 100.5})     # no quote yet to close it on
    quote(new, T0 + 61_000, {A: 100.5})
    assert flat(new) and not new.st["closing"] and new.st["counts"]["failed_pairs"] == 1


def test_a_restart_settles_a_close_whose_answer_was_lost(tmp_path):
    ex = rig(tmp_path)
    step(ex, T0, {A: 100.5, B: 100.0})

    def boom(key, now, fills):
        raise RuntimeError("the process died after the closing orders went")
    ex._settle_close = boom
    with pytest.raises(RuntimeError):
        step(ex, T0 + STEP, {A: 100.0, B: 100.0})
    new = again(tmp_path, T0 + STEP + 60_000)
    assert flat(new) and not new.st["closing"] and new.st["mismatch"] is None and new.calls == []
    tr = lines(tmp_path, "trades.jsonl")
    assert len(tr) == 1 and tr[0]["why"] == "rule" and tr[0]["legs"] == 2


def test_the_same_order_id_twice_is_one_order(tmp_path):
    ex = rig(tmp_path)
    quote(ex, T0, {A: 100.0})
    o = Order(A, 1, 2.0, False, 100.0, te.cloid(T0, KEY, A, "in"))
    first, second = ex.venue.submit(o), ex.venue.submit(o)
    assert first == second and ex.venue.account()[1] == {A: 2.0}
    assert ex.venue.fill_of(o.cloid) == first and ex.venue.fill_of("0xnever") is None
    assert te.cloid(T0, KEY, A, "in") == o.cloid != te.cloid(T0 + STEP, KEY, A, "in")


def test_positions_the_book_does_not_know_stop_entries(tmp_path):
    (tmp_path / "paper_venue.json").write_text(json.dumps({"cash": 10_000.0, "qty": {A: 5.0}, "mark": {A: 100.0}, "done": {}}), encoding="utf-8")
    ex = rig(tmp_path)
    assert ex.st["mismatch"] == {A: {"book": 0.0, "venue": 5.0}}
    step(ex, T0, {C: 201.0, D: 200.0})
    d = lines(tmp_path, "decisions.jsonl")[-1]
    assert d["action"] == "blocked" and "positions" in d["why"] and ex.calls == []


# ---- paper only
def test_no_path_to_a_signing_venue():
    """The module builds one venue, the paper one, and neither it nor anything it imports can sign."""
    src = Path(te.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    imported = {n.names[0].name for n in ast.walk(tree) if isinstance(n, ast.Import)} | {n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    assert not any(bad in name for name in imported for bad in ("ccxt", "eth_account", "hyperliquid", "mainnet", "stack_testnet", "requests"))
    for word in ("privateKey", "/exchange", "create_order", "create_orders", "HyperliquidTestnetVenue", "StackTestnetVenue", "MainnetVenue",
                 "HL_TESTNET", "set_sandbox_mode", "walletAddress", "sign_l1", "os.environ", "getenv", ".env", "run.ps1"):
        assert word not in src, word
    made = {n.func.id for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id.endswith("Venue")}
    assert made == {"PaperTwinVenue"} and te.ALLOWED_VENUES == (te.PaperTwinVenue,)
    flags = " ".join(s for s in src.splitlines() if "add_argument" in s)
    assert "mainnet" not in flags and "testnet" not in flags and "--live" not in flags
    loaded = subprocess.run([sys.executable, "-c", "import sys, apex.live.twin_exec; print(' '.join(sorted(sys.modules)))"],
                            capture_output=True, text=True, cwd=Path(te.__file__).resolve().parents[2], check=True).stdout.split()
    assert "apex.live.twin_exec" in loaded
    assert not [m for m in loaded if m.split(".")[0] in ("ccxt", "eth_account", "websockets") or m in ("apex.live.mainnet", "apex.live.stack_testnet")]


def test_the_executor_refuses_any_venue_but_the_paper_one(tmp_path):
    class Other(Venue):
        def account(self):
            return 0.0, {}

        def mids(self):
            return {}

        def tradable(self):
            return set()

        def submit(self, order):
            raise AssertionError("never reached")

    with pytest.raises(PermissionError):
        te.TwinExecutor(Other(), te.Board(), tmp_path, now_ms=T0)
    assert not (tmp_path / "book.json").exists()


def test_the_loop_needs_the_paper_flag_and_one_copy(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(te, "STATE", tmp_path)
    with pytest.raises(SystemExit) as e:
        te.main(["--loop"])
    assert e.value.code == 2 and "--paper" in capsys.readouterr().err
    assert te.main([]) == 0 and "has not run yet" in capsys.readouterr().out
    ran = []

    async def feed(ex, minutes=None):
        ran.append((type(ex.venue), ex.dir, minutes))
        return {"reconnects": 0}
    monkeypatch.setattr(te, "feed", feed)
    monkeypatch.setattr(te, "LOG", tmp_path / "twin_exec.log")
    held = te.hold_lock(tmp_path)
    assert held is not None and te.main(["--paper", "--loop"]) == 3 and ran == []       # a second copy exits without building anything
    os.close(held)
    assert te.main(["--paper", "--loop", "--minutes", "2"]) == 0 and ran == [(te.PaperTwinVenue, tmp_path, 2.0)]
    assert "started on paper" in (tmp_path / "twin_exec.log").read_text(encoding="utf-8")
    assert te.main(["--compare"]) == 0 and "no span" in capsys.readouterr().out


def test_isolated_only_markets_are_marked_on_every_line(tmp_path):
    ex = rig(tmp_path)
    step(ex, T0, {C: 201.0, D: 200.0})
    assert {f["coin"]: f["isolated"] for f in lines(tmp_path, "fills.jsonl")} == {C: False, D: True}
    assert ex.write_status(T0)["isolated_only"] == [D] and te.ISOLATED_ONLY == {"xyz:EWY", "xyz:EWJ"}
    step(ex, T0 + STEP, {C: 200.0, D: 200.0})
    assert lines(tmp_path, "trades.jsonl")[0]["isolated"] == [D]


# ---- this record against the tape's
def test_compare_sets_entries_and_costs_beside_the_tape_record(tmp_path):
    ex = rig(tmp_path, now=T0 - 5_000)
    step(ex, T0, {A: 100.5, B: 100.0})
    step(ex, T0 + STEP, {A: 100.0, B: 100.0})
    step(ex, T0 + 2 * STEP, {C: 201.0, D: 200.0})                # still open at the end
    mine = lines(tmp_path, "trades.jsonl")[0]
    tape_trade = {"pair": KEY, "sign": 1, "open": T0, "close": T0 + 2 * STEP, "spread_usd": -0.10, "fee_usd": 0.20, "net_usd": 5.0}
    books = {te.RULE: {"last_t": T0 + 10 * STEP, "open": {f"{tt.PAIRS[2][0]}|{tt.PAIRS[2][1]}": {"sign": -1, "t": T0 + 3 * STEP}},
                       "trades": [tape_trade, {**tape_trade, "open": T0 - 10 * STEP, "close": T0 - 5 * STEP}]}}       # the second is from before this executor started
    tape = tmp_path / "tape_books.json"
    tape.write_text(json.dumps(books), encoding="utf-8")
    c = te.compare(tmp_path, tape)
    assert (c["tape_entries"], c["exec_entries"], c["matched"]) == (2, 2, 1)
    assert c["tape_only"] == [[f"{tt.PAIRS[2][0]}|{tt.PAIRS[2][1]}", -1, T0 + 3 * STEP]] and c["exec_only"] == [[KEY2, 1, T0 + 2 * STEP]]
    assert c["exec_cost_bp_per_leg"] == pytest.approx((mine["spread_usd"] + mine["fee_usd"]) / tt.LEG_USD / 2 * 1e4, abs=0.01)
    assert c["exec_cost_bp_per_leg_registered_fees"] < c["exec_cost_bp_per_leg"] and c["tape_cost_bp_per_leg"] == pytest.approx(0.1 / tt.LEG_USD / 2 * 1e4, abs=0.01)
    assert c["exec_net_usd"] == pytest.approx(mine["net_usd"], abs=0.01) and c["tape_net_usd"] == 5.0 and c["exec_failed_pairs"] == 0
    assert "no span" in te.compare(tmp_path / "empty", tape)["note"]
