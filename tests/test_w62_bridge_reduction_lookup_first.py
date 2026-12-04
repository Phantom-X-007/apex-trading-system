"""W62 A-10: a bridge reduction whose last attempt came back UNKNOWN was re-sent under the next attempt id with no lookup first; with a
lagging position read the HYPE hedge was reduced twice (over-closed, net delta up). Now the last attempt's router cloid is looked up
first: filled settles it and the re-send waits for a position read that moved; not found settles it only after the grace; a failed
lookup or an order still open holds it (and the cycle's openings). A FLATTEN is never held. Deterministic, no network, no keys."""
from __future__ import annotations

from decimal import Decimal as D

from apex.live import hl_carry_and_fade_bridge as B
from apex.live import hl_universal_router as R
from tests.test_wave60_b8_carry_live_runner import NOW, carry_doc, inputs, router

GRACE = B.REDUCE_LOOKUP_GRACE_MS


class Venue:
    """Fills reductions it receives. lost: the submit answer is lost (raises) after the venue acted (act) or before it (not act).
    lag: the venue's order lookup does not show it yet. lookup_down: lookups raise."""

    def __init__(self):
        self.orders, self.known = [], {}
        self.lost, self.act, self.lag, self.lookup_down, self.partial = False, True, False, False, None

    def lookup_order_by_cloid(self, venue, symbol, cloid):
        if self.lookup_down:
            raise ConnectionError("info endpoint down")
        return None if self.lag else self.known.get(cloid)

    def submit(self, order):
        self.orders.append(dict(order))
        if order.get("kind") == "stop_loss":
            return {"status": "resting", "filled_qty": "0"}
        qty = D(order["qty"]) if self.partial is None else self.partial
        ans = {"status": "filled" if self.partial is None else "partially_filled", "filled_qty": str(qty)}
        if self.lost:
            if self.act:
                self.known[order["cloid"]] = ans
            raise TimeoutError("answer lost")
        self.known[order["cloid"]] = ans
        return ans

    def cancel_by_cloid(self, venue, symbol, cloid):
        return {"status": "canceled", "filled_qty": "0"}

    def reduces(self):
        return [o for o in self.orders if o.get("kind") == "order" and o["reduce_only"]]


def bridge(tmp_path, v, name="rail.jsonl"):
    """The HYPE hedge: target short 100 (0.03 x 100k / 30) against a 150 short held; the spot covers it."""
    return B.HlCarryAndFadeBridge(router=router(tmp_path, v, name), carry_source=carry_doc(legs={"BTC": 0.0}, perp_hype=-0.03),
                                  fade_source=None, ledger_path=tmp_path / "l.jsonl", netting=False)


def hype(pos):
    return inputs(positions={B.CARRY_STRATEGY_ID: {"HYPE": D(pos)}}, spot=D("0.05"))


def test_an_unknown_reduction_that_filled_is_looked_up_and_never_reduced_twice(tmp_path):
    v = Venue()
    br = bridge(tmp_path, v)
    v.lost, v.lag = True, True                                  # it filled; the answer and the router's own lookup missed it
    c1 = br.cycle(hype("-150"), B.BridgeFlags(), NOW)["results"]
    assert [(r["status"], r["qty"]) for r in c1] == [(R.UNKNOWN, "50")]
    v.lost, v.lag = False, False
    c2 = br.cycle(hype("-150"), B.BridgeFlags(), NOW + 30_000)["results"]          # the position read still lags
    assert [r["status"] for r in c2] == [B.HELD_LOOKUP] and "position read has not moved" in c2[0]["reasons"][0]
    assert len(v.reduces()) == 1                                # old code: a second BUY 50, the hedge over-closed to -50
    c3 = br.cycle(hype("-100"), B.BridgeFlags(), NOW + 60_000)["results"]          # the read caught up: at target, nothing to send
    assert c3 == [] and len(v.reduces()) == 1
    hist = B.DispatchLedger(tmp_path / "l.jsonl").history()
    assert hist.last[(B.CARRY_STRATEGY_ID, "HYPE")]["status"] == R.FILLED


def test_not_found_waits_out_the_grace_then_resends_from_the_fresh_read(tmp_path):
    v = Venue()
    br = bridge(tmp_path, v)
    v.lost, v.act = True, False                                 # the request never reached the venue
    assert [r["status"] for r in br.cycle(hype("-150"), B.BridgeFlags(), NOW)["results"]] == [R.UNKNOWN]
    v.lost = False
    early = br.cycle(hype("-150"), B.BridgeFlags(), NOW + GRACE - 1)["results"]
    assert [r["status"] for r in early] == [B.HELD_LOOKUP] and "not found yet" in early[0]["reasons"][0]
    assert len(v.reduces()) == 1                                # old code: re-sent at once, without a lookup
    late = br.cycle(hype("-140"), B.BridgeFlags(), NOW + GRACE)["results"]          # sized from this read: 40, not the stale 50
    assert [(r["status"], r["qty"]) for r in late] == [(R.FILLED, "40")] and len(v.reduces()) == 2


def test_a_failed_lookup_or_an_order_still_open_holds_the_reduction_and_the_openings(tmp_path):
    v = Venue()
    br = B.HlCarryAndFadeBridge(router=router(tmp_path, v), carry_source=carry_doc(legs={"BTC": 0.01}, perp_hype=-0.03),
                                fade_source=None, ledger_path=tmp_path / "l.jsonl", netting=False)
    v.lost, v.lag = True, True
    br.cycle(hype("-150"), B.BridgeFlags(), NOW)
    n = len(v.orders)
    v.lost, v.lag, v.lookup_down = False, False, True
    res = br.cycle(hype("-150"), B.BridgeFlags(), NOW + GRACE * 5)["results"]
    assert res[0]["status"] == B.HELD_LOOKUP and "LOOKUP_FIRST_UNAVAILABLE" in res[0]["reasons"][0]
    assert all(r["status"] == B.HELD for r in res[1:]) and len(v.orders) == n    # the BTC opening waits too (B1)
    v.lookup_down = False
    cid = B.DispatchLedger(tmp_path / "l.jsonl").history().last[(B.CARRY_STRATEGY_ID, "HYPE")]["router_cloid"]
    v.known[cid] = {"status": "resting", "filled_qty": "0"}
    res = br.cycle(hype("-150"), B.BridgeFlags(), NOW + GRACE * 6)["results"]
    assert res[0]["status"] == B.HELD_LOOKUP and "RESTING" in res[0]["reasons"][0] and len(v.orders) == n


def test_a_cancelled_attempt_is_terminal_and_the_reduction_goes_at_once(tmp_path):
    v = Venue()
    br = bridge(tmp_path, v)
    v.lost, v.lag = True, True
    br.cycle(hype("-150"), B.BridgeFlags(), NOW)
    v.lost, v.lag = False, False
    cid = B.DispatchLedger(tmp_path / "l.jsonl").history().last[(B.CARRY_STRATEGY_ID, "HYPE")]["router_cloid"]
    v.known[cid] = {"status": "canceled", "filled_qty": "0"}
    res = br.cycle(hype("-150"), B.BridgeFlags(), NOW + 5_000)["results"]
    assert [(r["status"], r["attempt"]) for r in res] == [(R.FILLED, 1)] and len(v.reduces()) == 2


def test_a_partial_fill_with_a_lagging_read_is_not_resent_at_the_stale_size(tmp_path):
    v = Venue()
    br = bridge(tmp_path, v)
    v.partial = D("20")
    assert [r["status"] for r in br.cycle(hype("-150"), B.BridgeFlags(), NOW)["results"]] == [R.PARTIAL]
    v.partial = None
    lagged = br.cycle(hype("-150"), B.BridgeFlags(), NOW + 5_000)["results"]
    assert [r["status"] for r in lagged] == [B.HELD_LOOKUP] and len(v.reduces()) == 1   # old code: BUY 50 again (over-close by 20)
    fresh = br.cycle(hype("-130"), B.BridgeFlags(), NOW + 10_000)["results"]
    assert [(r["status"], r["qty"]) for r in fresh] == [(R.FILLED, "30")] and [o["qty"] for o in v.reduces()] == [D("50"), D("30")]


def test_a_restart_looks_up_the_attempt_its_ledger_names(tmp_path):
    v = Venue()
    v.lost, v.lag = True, True
    bridge(tmp_path, v).cycle(hype("-150"), B.BridgeFlags(), NOW)
    v.lost, v.lag = False, False
    br2 = bridge(tmp_path, v, "rail2.jsonl")                    # a new process: memory gone, the ledger kept the router cloid
    res = br2.cycle(hype("-150"), B.BridgeFlags(), NOW + 30_000)["results"]
    assert [r["status"] for r in res] == [B.HELD_LOOKUP] and len(v.reduces()) == 1


def test_a_flatten_is_never_held_by_an_unsettled_attempt(tmp_path):
    v = Venue()
    br = bridge(tmp_path, v)
    v.lost, v.lag = True, True
    br.cycle(hype("-150"), B.BridgeFlags(), NOW)
    v.lost, v.lag, v.lookup_down = False, False, True
    res = br.cycle(hype("-150"), B.BridgeFlags(flatten=True, flatten_epoch_ms=NOW + 1), NOW + 1_000)["results"]
    assert [(r["status"], r["action"], r["qty"]) for r in res] == [(R.FILLED, R.FLATTEN, "150")]
    assert all(o["reduce_only"] for o in v.reduces())


def test_the_ledger_names_the_router_cloid_the_router_used(tmp_path):
    v = Venue()
    res = bridge(tmp_path, v).cycle(hype("-150"), B.BridgeFlags(), NOW)["results"]
    last = B.DispatchLedger(tmp_path / "l.jsonl").history().last[(B.CARRY_STRATEGY_ID, "HYPE")]
    assert res[0]["router_cloid"] == last["router_cloid"] == v.reduces()[0]["cloid"] and last["from_pos"] == D("-150")


# ------------------------------------------------------------------------------------------------ B8: the lookup-first bound
BOUND = getattr(B, "REDUCE_LOOKUP_BOUND_MS", 10 * GRACE)


def _fresh(pos, t, positions_ms="now"):
    """The HYPE hedge read at wall time t (positions_ms t unless given), with books quoted at t (so the BTC opening is priced)."""
    q = {s: B.Quote(x.bid, x.ask, t - 100) for s, x in inputs().quotes.items()}
    return B.BridgeInputs(positions={B.CARRY_STRATEGY_ID: {"HYPE": D(pos)}}, quotes=q, equity_usd=D("100000"),
                          capital_usd=inputs().capital_usd, spot_held_frac=D("0.05"),
                          positions_ms=t if positions_ms == "now" else positions_ms)


def _with_opening(tmp_path, v):
    return B.HlCarryAndFadeBridge(router=router(tmp_path, v), carry_source=carry_doc(legs={"BTC": 0.01}, perp_hype=-0.03),
                                  fade_source=None, ledger_path=tmp_path / "l.jsonl", netting=False)


def _stuck_then(tmp_path, v, make_unsettleable):
    """An UNKNOWN reduction the venue never placed, then a venue that cannot settle it; 2 hours of 60 s cycles."""
    br = _with_opening(tmp_path, v)
    v.lost, v.act = True, False
    c0 = br.cycle(_fresh("-150", NOW), B.BridgeFlags(), NOW)["results"]
    assert c0[0]["status"] == R.UNKNOWN and c0[0]["qty"] == "50"
    v.lost = False
    make_unsettleable(br)
    pos, cycles = "-150", []
    for i in range(1, 121):
        t = NOW + i * GRACE
        res = br.cycle(_fresh(pos, t), B.BridgeFlags(), t)
        cycles.append((t, res))
        if any(r["status"] == R.FILLED and r["symbol"] == "HYPE" for r in res["results"]):
            pos = "-100"                                     # the read after the fresh reduction filled
    return br, cycles


def _assert_bounded(v, cycles):
    """Escalated once at the bound (one ALERT, then hourly), treated as filled: net of its 50 nothing of the 50 needed is left, so no
    second order goes (a book that never saw a lost fill cannot reduce twice); the openings stay held and keep alerting."""
    hype = [(t, r) for t, res in cycles for r in res["results"] if r["symbol"] == "HYPE"]
    assert hype and all(r["status"] == B.HELD_LOOKUP for t, r in hype)
    late = [(t, r) for t, r in hype if t - NOW >= BOUND]
    assert late and all("net of the unsettled attempt" in " ".join(r["reasons"]) for _, r in late)
    alerts = [(t, a) for t, res in cycles for a in res.get("alerts", [])]
    assert alerts[0][1].startswith("ALERT LOOKUP_FIRST_BOUND ") and "treated as filled" in alerts[0][1] and alerts[0][0] - NOW >= BOUND
    gaps = [b[0] - a[0] for a, b in zip(alerts, alerts[1:])]
    assert len(alerts) == 2 and all(g >= B.BOUND_ALERT_REPEAT_MS for g in gaps)       # hourly, never silent, never every cycle
    assert len(v.reduces()) == 1                                # old code (first B8): a fresh BUY 50 at the bound
    btc = [r for _, res in cycles for r in res["results"] if r["symbol"] == "BTC"]
    assert btc and all(r["status"] == B.HELD for r in btc)  # openings stay held while the old attempt is unsettled


def test_a_lookup_that_keeps_failing_holds_the_reduction_only_up_to_the_bound(tmp_path):
    v = Venue()

    def down(br):
        v.lookup_down = True
    br, cycles = _stuck_then(tmp_path, v, down)
    _assert_bounded(v, cycles)
    v.lookup_down = False                                    # the venue answers again: the old attempt was never placed
    t = cycles[-1][0] + GRACE
    res = br.cycle(_fresh("-150", t), B.BridgeFlags(), t)["results"]
    assert [(r["status"], r["qty"]) for r in res if r["symbol"] == "HYPE"] == [(R.FILLED, "50")]   # the whole 50 goes now
    assert all(r["status"] != B.HELD for r in res if r["symbol"] == "BTC") and len(v.reduces()) == 2
    assert not br._stuck


def test_an_unmapped_venue_status_is_bounded_like_a_failed_lookup(tmp_path):
    v = Venue()

    def scheduled_cancel(br):
        cid = B.DispatchLedger(tmp_path / "l.jsonl").history().last[(B.CARRY_STRATEGY_ID, "HYPE")]["router_cloid"]
        v.known[cid] = {"status": "scheduledCancel", "filled_qty": "0"}          # the transport maps it to UNKNOWN
    br, cycles = _stuck_then(tmp_path, v, scheduled_cancel)
    _assert_bounded(v, cycles)
    first = [r for t, res in cycles for r in res["results"] if r["symbol"] == "HYPE"][0]
    assert "UNKNOWN at the venue" in first["reasons"][0]


def test_a_restart_keeps_the_escalated_attempt_and_its_openings_held(tmp_path):
    v = Venue()

    def down(br):
        v.lookup_down = True
    _stuck_then(tmp_path, v, down)
    br2 = _with_opening(tmp_path, v)                         # a new process: the ledger's escalate line names the old attempt
    t = NOW + 200 * GRACE
    res = br2.cycle(_fresh("-150", t), B.BridgeFlags(), t)
    assert [r["status"] for r in res["results"] if r["symbol"] == "BTC"] == [B.HELD] and len(v.reduces()) == 1
    assert [r["status"] for r in res["results"] if r["symbol"] == "HYPE"] == [B.HELD_LOOKUP]      # still net of the stuck 50
    assert any("LOOKUP_FIRST_BOUND_HELD" in a for a in res["alerts"])          # a restart re-alerts the held openings


def test_a_known_resting_order_is_never_escalated(tmp_path):
    v = Venue()

    def resting(br):
        cid = B.DispatchLedger(tmp_path / "l.jsonl").history().last[(B.CARRY_STRATEGY_ID, "HYPE")]["router_cloid"]
        v.known[cid] = {"status": "resting", "filled_qty": "0"}
    _, cycles = _stuck_then(tmp_path, v, resting)
    hype = [r for _, res in cycles for r in res["results"] if r["symbol"] == "HYPE"]
    assert all(r["status"] == B.HELD_LOOKUP for r in hype) and len(v.reduces()) == 1


def test_a_flatten_is_never_held_past_or_before_the_bound(tmp_path):
    v = Venue()
    br = bridge(tmp_path, v)
    v.lost, v.act = True, False
    br.cycle(hype("-150"), B.BridgeFlags(), NOW)
    v.lost, v.lookup_down = False, True
    for t in (NOW + GRACE, NOW + BOUND + GRACE):
        res = br.cycle(hype("-150"), B.BridgeFlags(flatten=True, flatten_epoch_ms=t), t)["results"]
        assert [(r["status"], r["action"]) for r in res] == [(R.FILLED, R.FLATTEN)]
    assert all(o["reduce_only"] for o in v.reduces())
