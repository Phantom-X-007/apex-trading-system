"""Execution audit of 2026-11-21 (docs/audit/parts/execution.md): one test per new finding E02-E06, on the mainnet pilot's real path
(the real one_pass, stack_exec.run, MainnetVenue and exch_stops.sync) with only the exchange's answers faked, as tests/test_mainnet_e2e.py.

Every finding here is live-affecting and left for the owner's go (fixes drafted in docs/audit/pending_fixes/), so each test is
xfail(strict=True): it fails today on its own assertion and turns into an error the day the fix lands, to be un-marked then."""
from __future__ import annotations

import pandas as pd
import pytest
import requests

from apex.live import dynamic
from apex.live import exch_stops as xs
from apex.live import mainnet as M
from tests.test_mainnet_e2e import ADDR, World, env_ok, ready, world  # noqa: F401  (world is a fixture)


def _stops_world(w: World) -> list:
    """Give the fake exchange resting trigger orders: create_order with stopLossPrice rests one, cancel_orders removes by client id."""
    events = []
    w.open = []

    def fetch_open_orders(symbol=None, since=None, limit=None, params=None):
        if getattr(w, "down", False):
            raise requests.ConnectionError("network down")
        return [] if (params or {}).get("dex") else [{"clientOrderId": r["cloid"], "info": dict(r)} for r in w.open]

    def cancel_orders(ids, symbol, params):
        if getattr(w, "down", False):
            raise requests.ConnectionError("network down")
        events.append("cancel")
        w.open = [r for r in w.open if r["cloid"] not in params["clientOrderId"]]
    real_create = w.create_order

    def create_order(sym, typ, side, amt, px, params):
        if getattr(w, "down", False):
            raise requests.ConnectionError("network down")
        if "stopLossPrice" in params:
            events.append("stop")
            w.open.append({"coin": sym.split("/")[0], "cloid": params["clientOrderId"], "side": "B" if side == "buy" else "A",
                           "sz": str(amt), "triggerPx": str(px)})
            return {"status": "waitingForTrigger"}
        events.append("order")
        return real_create(sym, typ, side, amt, px, params)
    w.fetch_open_orders, w.cancel_orders, w.create_order = fetch_open_orders, cancel_orders, create_order
    return events


def _armed_with_book(world, monkeypatch, stops: bool = False) -> list:
    ready(world, monkeypatch)
    monkeypatch.setattr(M, "make_exchange", lambda a, k: world)
    events = []
    if stops:
        M.set_config({"exch_stops": True})
        events = _stops_world(world)
    M.one_pass(env=env_ok(), post=world.post)
    assert len(world.pos) == 3
    if stops:
        assert len(world.open) == 3                                         # one resting stop per position
    return events


# ------------------------------------------------------------------------------------------------ E02
@pytest.mark.xfail(strict=True, reason="E02: a FLATTEN pass first needs every read of readiness (5 account reads, open orders) and of the "
                   "watch to succeed, none retried (mainnet.info); one timed-out read returns 'held' and the flatten waits 5 minutes. "
                   "Fix: docs/audit/pending_fixes/E02.md (retry idempotent info reads; let FLATTEN/trip skip the non-safety readiness reads)")
def test_e02_one_timed_out_read_does_not_skip_a_flatten(world, monkeypatch):
    _armed_with_book(world, monkeypatch)
    M.FLATTEN.write_text("x")
    calls = {"n": 0}

    def flaky(url, json=None, timeout=None):
        if json["type"] == "extraAgents" and not calls["n"]:      # one read of the five readiness makes of the account times out once
            calls["n"] += 1
            raise requests.Timeout("Read timed out. (read timeout=15)")
        return world.post(url, json=json, timeout=timeout)
    out = M.one_pass(env=env_ok(), post=flaky, limits_only=True)
    assert out["status"] == "flattened" and world.pos == {}, out


def test_e02_measured_reads_before_the_first_close_of_a_flatten(world, monkeypatch):
    """Not a failure in itself: the count behind E02 (every one of these must succeed, in sequence, before the first close goes)."""
    _armed_with_book(world, monkeypatch)
    M.FLATTEN.write_text("x")
    seen, first = [], {}

    def count(url, json=None, timeout=None):
        seen.append(json["type"])
        return world.post(url, json=json, timeout=timeout)
    real = world.create_order

    def order(sym, typ, side, amt, px, params):
        first.setdefault("at", len(seen))
        return real(sym, typ, side, amt, px, params)
    world.create_order = order
    out = M.one_pass(env=env_ok(), post=count, limits_only=True)
    assert out["status"] == "flattened"
    print(f"\nE02: {first['at']} info reads before the first close: {seen[:first['at']]}")
    assert first["at"] >= 10


# ------------------------------------------------------------------------------------------------ E03
@pytest.mark.xfail(strict=True, reason="E03: a FLATTEN (or a standing trip) cancels every exchange stop BEFORE the first close "
                   "(mainnet.one_pass: _exch_stops(flatten=True)); if the network drops after the cancels the book is left with neither "
                   "closes nor stops. Fix: docs/audit/pending_fixes/E03.md (no pre-cancel; the sync after the pass already cancels the "
                   "stops of the positions it closed)")
def test_e03_a_flatten_that_cannot_close_still_leaves_every_position_its_stop(world, monkeypatch):
    events = _armed_with_book(world, monkeypatch, stops=True)
    M.FLATTEN.write_text("x")
    real = world.create_order

    def drop_after_cancels(sym, typ, side, amt, px, params):
        if "stopLossPrice" not in params:
            world.down = True                                   # the connection is lost as the first close goes out
        return real(sym, typ, side, amt, px, params)
    world.create_order = drop_after_cancels
    gone = {"down": False}
    base_post = world.post

    def post(url, json=None, timeout=None):
        if getattr(world, "down", False):
            gone["down"] = True
            raise requests.ConnectionError("network down")
        return base_post(url, json=json, timeout=timeout)
    try:
        M.one_pass(env=env_ok(), post=post, limits_only=True)
    except Exception:                                           # the pass may fail: what matters is what the account is left with
        pass
    held = {c for c, q in world.pos.items() if q}
    protected = {r["coin"] for r in world.open}
    assert held <= protected, f"held {sorted(held)} with stops only on {sorted(protected)}; events {events}"


# ------------------------------------------------------------------------------------------------ E04
@pytest.mark.xfail(strict=True, reason="E04: a hard readiness failure while armed (here the owner set every share to 0) disarms the loop "
                   "and cancels its reduce-only exchange stops, leaving the positions open with nothing on the PC or the exchange "
                   "managing them. Fix: docs/audit/pending_fixes/E04.md (keep the stops on an automatic disarm; flatten if positions are open)")
def test_e04_an_automatic_disarm_with_positions_open_keeps_their_stops(world, monkeypatch):
    _armed_with_book(world, monkeypatch, stops=True)
    monkeypatch.setattr(dynamic, "mainnet_shares", lambda *a, **k: {"sleeves": {}, "carry": 0.0, "proposals": []})
    out = M.one_pass(env=env_ok(), post=world.post)
    assert out["status"] == "disarmed"                          # this part holds today
    held = {c for c, q in world.pos.items() if q}
    assert held and held <= {r["coin"] for r in world.open}, f"positions {sorted(held)} left open, stops resting: {world.open}"


# ------------------------------------------------------------------------------------------------ E05 (risk committee 1.1, verified)
class _Ex:
    """Just enough of ccxt for exch_stops.sync: precision, an open-order list, and create/cancel recorded."""

    def __init__(self):
        self.markets = {"SOL/USDC:USDC": {"base": "SOL", "swap": True, "quote": "USDC", "info": {"name": "SOL"}}}
        self.open = []

    def amount_to_precision(self, sym, q):
        return round(q, 2)

    def price_to_precision(self, sym, p):
        return round(p, 3)

    def fetch_open_orders(self, symbol=None, since=None, limit=None, params=None):
        return [] if (params or {}).get("dex") else [{"clientOrderId": r["cloid"], "info": dict(r)} for r in self.open]

    def create_order(self, sym, typ, side, amt, px, params):
        self.open.append({"coin": "SOL", "cloid": params["clientOrderId"], "side": "B" if side == "buy" else "A", "sz": str(amt),
                          "triggerPx": str(params["stopLossPrice"])})
        return {"status": "waitingForTrigger"}

    def cancel_orders(self, ids, symbol, params):
        self.open = [r for r in self.open if r["cloid"] not in params["clientOrderId"]]


@pytest.mark.xfail(strict=True, reason="E05 (risk committee 1.1): exch_stops.fresh re-anchors a stop when the mid moves a quarter of its "
                   "distance EITHER way, so a slow fall walks the stop down with it and it never fires while the PC runs. "
                   "Fix: docs/audit/pending_fixes/E05.md (only ever move a stop in the position's favour)")
def test_e05_a_stop_is_never_moved_further_away_as_the_price_falls(tmp_path, monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setattr(xs, "_symbol", lambda ex, coin: "SOL/USDC:USDC")
    ex = _Ex()
    venue = SimpleNamespace(ex=ex)
    cfg = {"exch_stops": True, "exch_stop_pct": 0.10}
    first = None
    for mid in (100.0, 97.0, 94.0, 91.0, 88.0):                 # a 12 % grind in 3 % steps against a long; stop 10 % away
        xs.sync(venue, {"SOL": 10.0}, {"SOL": mid}, cfg, state=tmp_path, now=pd.Timestamp("2026-11-21 04:00"))
        trig = float(ex.open[0]["triggerPx"])
        first = trig if first is None else first
    assert trig >= first - 1e-9, f"the stop moved from {first} to {trig}: it chased the price down"


# ------------------------------------------------------------------------------------------------ E06 (D3 / P3, verified on the snapshot)
@pytest.mark.xfail(strict=True, reason="E06 (causality D3): at carry 5x a file weight over 0.04 makes one opening order over the gate's "
                   "MAX_ORDER_EQUITY 0.40, which blocks the whole leg; the snapshot's PAXG (0.04014 -> 0.4014 of equity) is that leg. "
                   "Fix: slice openings larger than the cap into several orders, or cap the multiplier (owner decision D3)")
def test_e06_the_largest_carry_leg_at_5x_opens_from_flat(tmp_path):
    from apex.desk.execution import Order
    from apex.desk.risk import RiskDecision
    from apex.live.order_gate import OrderGate
    now = pd.Timestamp("2026-11-21 04:20")
    gate = OrderGate(tmp_path, now, 1.25, 200_000.0, 0.08)
    d = RiskDecision(True, {"PAXG": -2 * 5.0 * 0.04014}, cycle_id="c")
    o = Order("PAXG", -1, 0.4014 * 200_000.0 / 4000.0, False, 4000.0, "0x" + "1" * 32)
    passed, blocked, _ = gate.check([o], d, 200_000.0, {})
    assert passed, blocked


@pytest.mark.xfail(strict=True, reason="E05: the draft fix's own test; passes once docs/audit/pending_fixes/E05.md is applied")
def test_e05_with_the_trail_switch_a_stop_never_moves_away_and_still_follows_a_rise(tmp_path, monkeypatch):
    """The draft fix's own test (docs/audit/pending_fixes/E05.md): behind exch_stop_trail, a fall leaves the stop where it was, a rise
    pulls it up, and a larger position keeps the nearer trigger."""
    from types import SimpleNamespace
    monkeypatch.setattr(xs, "_symbol", lambda ex, coin: "SOL/USDC:USDC")
    ex = _Ex()
    venue = SimpleNamespace(ex=ex)
    cfg = {"exch_stops": True, "exch_stop_pct": 0.10, "exch_stop_trail": True}
    now = pd.Timestamp("2026-11-21 04:00")
    trig = lambda: float(ex.open[0]["triggerPx"])                 # noqa: E731
    xs.sync(venue, {"SOL": 10.0}, {"SOL": 100.0}, cfg, state=tmp_path, now=now)
    assert trig() == 90.0
    for mid in (97.0, 94.0, 91.0):
        xs.sync(venue, {"SOL": 10.0}, {"SOL": mid}, cfg, state=tmp_path, now=now)
        assert trig() == 90.0 and len(ex.open) == 1              # the fall meets the stop
    xs.sync(venue, {"SOL": 10.0}, {"SOL": 110.0}, cfg, state=tmp_path, now=now)
    assert trig() == 99.0                                         # a rise of more than a quarter of the distance pulls it up
    xs.sync(venue, {"SOL": 12.0}, {"SOL": 105.0}, cfg, state=tmp_path, now=now)
    assert trig() == 99.0 and float(ex.open[0]["sz"]) == 12.0     # a new size at a lower price keeps the nearer trigger
    xs.sync(venue, {"SOL": -5.0}, {"SOL": 100.0}, cfg, state=tmp_path, now=now)
    assert [r["side"] for r in ex.open] == ["B"] and trig() == 110.0     # a short gets its own stop above the price
    xs.sync(venue, {"SOL": -5.0}, {"SOL": 104.0}, cfg, state=tmp_path, now=now)
    assert trig() == 110.0                                        # and a rise against it does not carry it up


# ------------------------------------------------------------------------------------------------ E17 (from the PC's DST seed 3)
@pytest.mark.xfail(strict=True, reason="E17: _foreign_fills reads only the last FILLS_LOOKBACK_H (6 h) back from now, not from its last "
                   "successful read; a loop that could not read fills for longer (the PC's 9-11 h nightly outages, E11) never judges a "
                   "second machine's fills from the gap. Fix: read from the last successful check (kept in foreign_check.json), paged")
def test_e17_a_second_machines_fill_inside_a_long_outage_is_still_judged(tmp_path, monkeypatch):
    from types import SimpleNamespace
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("APEX_HOST_ID", "pc-host")
    monkeypatch.setattr(M, "_alert", lambda msg, nid=None: True)
    t0 = pd.Timestamp("2026-11-25 01:00")
    ms = lambda t: int(t.tz_localize("UTC").timestamp() * 1000)          # noqa: E731
    M._save(M.ARMED, {"at": (t0 - pd.Timedelta(days=1)).tz_localize("UTC").isoformat(), "host": "pc-host"})
    M.STATE.mkdir(parents=True, exist_ok=True)
    M.SENT.write_text(__import__("json").dumps({"since": ms(t0 - pd.Timedelta(days=1))}) + "\n")
    other = M.order_cloid("x", host="machine-b")
    fills = [{"cloid": other, "time": ms(t0 + pd.Timedelta(minutes=10)), "coin": "SOL"}]
    venue = SimpleNamespace(recent_fills=lambda since: [f for f in fills if f["time"] >= since])
    assert M._foreign_fills(SimpleNamespace(recent_fills=lambda since: []), t0) == []      # a clean read at 01:00, then the line goes
    assert M._foreign_fills(venue, t0 + pd.Timedelta(hours=7)) == [other], "the fill at 01:10 was never judged"
    assert M.HALT.exists()
