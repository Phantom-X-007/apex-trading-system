"""Execution audit of 2026-11-21 (docs/audit/parts/execution.md): one test per new finding E02-E06, on the mainnet pilot's real path
(the real one_pass, stack_exec.run, MainnetVenue and exch_stops.sync) with only the exchange's answers faked, as tests/test_mainnet_e2e.py.

Every finding here is live-affecting and left for the owner's go (fixes drafted in docs/audit/pending_fixes/). A finding still open is
xfail(strict=True): it fails today on its own assertion and turns into an error the day the fix lands, to be un-marked then. E02 to E05
have landed behind switches that are OFF (mainnet.SWITCHES, exch_stop_trail); their tests turn the switch on, and a twin checks that
with it off the loop does exactly what it did before."""
from __future__ import annotations

import pandas as pd
import pytest
import requests

from apex.live import dynamic
from apex.live import exch_stops as xs
from apex.live import mainnet as M
from apex.live import oms_switches as sw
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
@pytest.mark.parametrize("retry", [True, False])
def test_e02_one_timed_out_read_does_not_skip_a_flatten(world, monkeypatch, retry):
    """Audit E02: a FLATTEN pass first needs every read of readiness and of the watch to succeed. Without a retry one timed-out read
    returns 'held' and the flatten waits 5 minutes. With info_retry on it is asked again; off, the pass holds exactly as before."""
    _armed_with_book(world, monkeypatch)
    monkeypatch.setattr(sw, "PARTIAL_ACCOUNT_READ", False)   # info_retry alone: with PARTIAL_ACCOUNT_READ (on since the owner's 2026-12-01
    M.set_config({"info_retry": retry})                       # sign-off) a failed extraAgents read never holds a FLATTEN (test_partial_account_read)
    monkeypatch.setattr(M.time, "sleep", lambda s: None)
    monkeypatch.setattr(M, "_net_down_until", 0.0)
    M.FLATTEN.write_text("x")
    calls = {"n": 0}

    def flaky(url, json=None, timeout=None):
        if json["type"] == "extraAgents" and not calls["n"]:      # one read of the five readiness makes of the account times out once
            calls["n"] += 1
            raise requests.Timeout("Read timed out. (read timeout=15)")
        return world.post(url, json=json, timeout=timeout)
    out = M.one_pass(env=env_ok(), post=flaky, limits_only=True)
    if retry:
        assert out["status"] == "flattened" and world.pos == {}, out
    else:
        assert out["status"] == "held" and world.pos, out


class _R:
    def __init__(self, code, j=None):
        self.status_code, self.j = code, j

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(str(self.status_code), response=self)

    def json(self):
        return self.j


def test_e02_what_is_retried_and_what_is_not(tmp_path, monkeypatch):
    """429, 5xx, a timeout and a dropped connection are asked again (three tries, pauses 1 s and 3 s); another 4xx is not; off, nothing is."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(M, "_net_down_until", 0.0)
    waits = []
    pause = waits.append
    M.set_config({"info_retry": True})
    for first in (_R(429), _R(502), requests.Timeout("t"), requests.ConnectionError("c")):
        answers = [first, _R(200, {"ok": 1})]

        def post(url, json=None, timeout=None):
            a = answers.pop(0)
            if isinstance(a, Exception):
                raise a
            return a
        assert M.info({"type": "allMids"}, post, pause=pause) == {"ok": 1}
    assert waits == [1.0] * 4
    tries = []

    def bad(url, json=None, timeout=None):
        tries.append(1)
        return _R(400)
    with pytest.raises(requests.HTTPError):
        M.info({"type": "allMids"}, bad, pause=pause)
    assert len(tries) == 1
    del tries[:], waits[:]

    def busy(url, json=None, timeout=None):
        tries.append(1)
        return _R(429)
    with pytest.raises(requests.HTTPError):
        M.info({"type": "allMids"}, busy, pause=pause)
    assert len(tries) == 3 and waits == [1.0, 3.0]                    # three tries, then the error as before
    M.set_config({"info_retry": False})
    del tries[:], waits[:]
    with pytest.raises(requests.HTTPError):
        M.info({"type": "allMids"}, busy, pause=pause)
    assert len(tries) == 1 and waits == []                            # off: one try, as before


def test_e02_a_dead_line_costs_one_reads_retries_not_every_reads(tmp_path, monkeypatch):
    """With the network gone a pass makes some 50 reads: retried each, it would take 50 x 49 s. After one read fails on the connection
    through all its tries, reads for the next NET_DOWN_S fail at once, as they did before the retry; then retries come back."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(M, "_net_down_until", 0.0)
    M.set_config({"info_retry": True})
    clock = {"t": 1000.0}
    monkeypatch.setattr(M.time, "monotonic", lambda: clock["t"])
    tries = []

    def down(url, json=None, timeout=None):
        tries.append(1)
        raise requests.ConnectionError("no route")
    with pytest.raises(requests.ConnectionError):
        M.info({"type": "allMids"}, down, pause=lambda s: None)
    assert len(tries) == 3
    for _ in range(5):
        with pytest.raises(requests.ConnectionError):
            M.info({"type": "allMids"}, down, pause=lambda s: None)
    assert len(tries) == 8                                            # one try each while the line is known down
    clock["t"] += M.NET_DOWN_S + 1
    with pytest.raises(requests.ConnectionError):
        M.info({"type": "allMids"}, down, pause=lambda s: None)
    assert len(tries) == 11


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
def test_e03_a_flatten_that_cannot_close_still_leaves_every_position_its_stop(world, monkeypatch):
    """Audit E03: a FLATTEN (or a standing trip) cancelled every exchange stop BEFORE the first close; the network dropping after the
    cancels left the book with neither closes nor stops. With flatten_keeps_stops on there is no cancel before the closes."""
    events = _armed_with_book(world, monkeypatch, stops=True)
    M.set_config({"flatten_keeps_stops": True})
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
    assert held and "cancel" not in events


@pytest.mark.parametrize("trip", [False, True])
def test_e03_with_the_switch_the_stops_go_only_after_the_book_is_closed(world, monkeypatch, trip):
    """The closes go with the stops resting; the sync after the run cancels the stop of every position closed, so none is left."""
    events = _armed_with_book(world, monkeypatch, stops=True)
    M.set_config({"flatten_keeps_stops": True})
    if trip:
        M._save(M.BOOK / "risk.json", {"tripped": "drawdown 10.2%"})
    else:
        M.FLATTEN.write_text("x")
    del events[:]
    out = M.one_pass(env=env_ok(), post=world.post, limits_only=True)
    assert world.pos == {} and world.open == [] and "order" in events and "cancel" in events, (out, events)
    assert max(i for i, e in enumerate(events) if e == "order") < events.index("cancel") and "stop" not in events


def test_e03_with_the_switch_a_close_that_fills_half_keeps_a_stop_for_what_is_left(world, monkeypatch):
    events = _armed_with_book(world, monkeypatch, stops=True)
    M.set_config({"flatten_keeps_stops": True})
    M.FLATTEN.write_text("x")
    world.half = True
    M.one_pass(env=env_ok(), post=world.post, limits_only=True)
    held = {c for c, q in world.pos.items() if q}
    assert held and held == {r["coin"] for r in world.open}
    assert all(abs(float(r["sz"]) - abs(world.pos[r["coin"]])) < 1e-9 for r in world.open)     # each sized to what is left


# ------------------------------------------------------------------------------------------------ E04
@pytest.mark.parametrize("switch", [True, False])
def test_e04_an_automatic_disarm_with_positions_open_keeps_their_stops(world, monkeypatch, switch):
    """Audit E04: a hard readiness failure while armed (here the owner set every share to 0) disarmed the loop and cancelled its
    reduce-only exchange stops, leaving the positions open with nothing on the PC or the exchange managing them. R-017 (audit
    2026-12-05): with positions open it no longer disarms at all, whatever flatten_keeps_stops says: close-only, the stops kept, the
    limits and a FLATTEN still act, and nothing opens."""
    _armed_with_book(world, monkeypatch, stops=True)
    M.set_config({"flatten_keeps_stops": switch})
    monkeypatch.setattr(dynamic, "mainnet_shares", lambda *a, **k: {"sleeves": {}, "carry": 0.0, "proposals": []})
    n = len(world.sent)
    out = M.one_pass(env=env_ok(), post=world.post)
    assert out["status"] != "disarmed" and M.armed() and out.get("close_only_policy") and world.sent[n:] == []
    held = {c for c, q in world.pos.items() if q}
    assert held and held <= {r["coin"] for r in world.open}, f"positions {sorted(held)} left open, stops resting: {world.open}"
    assert len(world.said) == 1 and "CLOSE-ONLY" in world.said[0] and "positions open" in world.said[0]
    assert M.one_pass(env=env_ok(), post=world.post)["status"] != "disarmed" and len(world.said) == 1     # said once


def test_e04_with_the_switch_a_flat_account_still_has_its_stops_cancelled_before_the_disarm(world, monkeypatch):
    _armed_with_book(world, monkeypatch, stops=True)
    M.set_config({"flatten_keeps_stops": True})
    world.pos = {}                                              # flat on the exchange; the three stops rest
    monkeypatch.setattr(dynamic, "mainnet_shares", lambda *a, **k: {"sleeves": {}, "carry": 0.0, "proposals": []})
    assert M.one_pass(env=env_ok(), post=world.post)["status"] == "disarmed" and world.open == []


def test_e04_switch_off_a_flat_account_has_its_stops_cancelled_before_the_disarm_as_before(world, monkeypatch):
    _armed_with_book(world, monkeypatch, stops=True)
    world.pos = {}
    monkeypatch.setattr(dynamic, "mainnet_shares", lambda *a, **k: {"sleeves": {}, "carry": 0.0, "proposals": []})
    assert M.one_pass(env=env_ok(), post=world.post)["status"] == "disarmed" and world.open == []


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


@pytest.mark.parametrize("trail", [True, False])
def test_e05_a_stop_is_never_moved_further_away_as_the_price_falls(tmp_path, monkeypatch, trail):
    """Audit E05 (risk committee 1.1): fresh re-anchored a stop when the mid moved a quarter of its distance EITHER way, so a slow fall
    walked the stop down with it and it never fired while the PC ran. With exch_stop_trail on it stays; off, it follows as before."""
    from types import SimpleNamespace
    monkeypatch.setattr(xs, "_symbol", lambda ex, coin: "SOL/USDC:USDC")
    ex = _Ex()
    venue = SimpleNamespace(ex=ex)
    cfg = {"exch_stops": True, "exch_stop_pct": 0.10, **({"exch_stop_trail": True} if trail else {})}
    first = None
    for mid in (100.0, 97.0, 94.0, 91.0, 88.0):                 # a 12 % grind in 3 % steps against a long; stop 10 % away
        xs.sync(venue, {"SOL": 10.0}, {"SOL": mid}, cfg, state=tmp_path, now=pd.Timestamp("2026-11-21 04:00"))
        trig = float(ex.open[0]["triggerPx"])
        first = trig if first is None else first
    if trail:
        assert trig >= first - 1e-9, f"the stop moved from {first} to {trig}: it chased the price down"
    else:
        assert trig < first                                     # today's behaviour, unchanged while the switch is off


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
# E17: fixed behind oms_switches.FOREIGN_WATERMARK (reads from the last successful check, paged), on since the owner's 2026-12-01
# launch sign-off (was xfail(strict=True))
def test_e17_a_second_machines_fill_inside_a_long_outage_is_still_judged(tmp_path, monkeypatch):
    monkeypatch.setattr(sw, "FOREIGN_WATERMARK", True)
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
