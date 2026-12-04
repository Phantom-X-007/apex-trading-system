"""W62 A-10 second review of B8 (the lookup-first bound): each test here sent a second, double reduction (or held silently, or could
not be released) on 09845f79. Escalation now needs an honest, usable position read; happens at most once per (strategy, symbol)
while an escalated attempt is unresolved; treats the stuck attempt as filled (later reductions sized net of it); re-alerts hourly
while openings stay held; and the owner can settle an attempt by hand (operator_settle). Deterministic, no network, no keys."""
from __future__ import annotations

import json
from decimal import Decimal as D

import pytest

from apex.live import hl_carry_and_fade_bridge as B
from apex.live import hl_universal_router as R
from apex.live import hl_universal_transport as T
from tests.test_w62_bridge_reduction_lookup_first import GRACE, Venue, _fresh, _with_opening, bridge, hype
from tests.test_wave60_b8_carry_live_runner import NOW, carry_doc

BOUND = B.REDUCE_LOOKUP_BOUND_MS
KEY = (B.CARRY_STRATEGY_ID, "HYPE")


def _filled_then_lookups_down(tmp_path, opening=False):
    """BUY 50 of a -150 hedge FILLED at the venue but its answer was lost (and the router's lookup lagged); then lookups go down."""
    v = Venue()
    br = _with_opening(tmp_path, v) if opening else bridge(tmp_path, v)
    v.lost, v.act, v.lag = True, True, True
    c0 = br.cycle(_fresh("-150", NOW), B.BridgeFlags(), NOW)["results"]
    assert [(r["status"], r["qty"]) for r in c0 if r["symbol"] == "HYPE"] == [(R.UNKNOWN, "50")]
    v.lost, v.lag, v.lookup_down = False, False, True
    return v, br


def _run(br, minutes, pos="-150", positions_ms=lambda t: t, step=1):
    alerts, results = [], []
    for i in range(1, minutes + 1, step):
        t = NOW + i * GRACE
        res = br.cycle(_fresh(pos, t, positions_ms(t)), B.BridgeFlags(), t)
        alerts += [(t, a) for a in res["alerts"]]
        results += [(t, r) for r in res["results"]]
    return alerts, results


def _ledger(tmp_path):
    return [json.loads(x) for x in (tmp_path / "l.jsonl").read_text().splitlines() if x.strip()]


def test_P1_1_no_positions_ms_never_escalates_and_says_so(tmp_path):
    """09845f79 took an unset positions_ms as 'read now': a stale read (-150; the venue is at -100) escalated and bought 50 again."""
    v, br = _filled_then_lookups_down(tmp_path)
    alerts, _ = _run(br, 75, positions_ms=lambda t: None)
    assert [o["qty"] for o in v.reduces()] == [D("50")], "old code: [50, 50], the hedge over-closed to -50"
    assert not br._stuck and not [j for j in _ledger(tmp_path) if j.get("k") == "escalate"]
    assert len(alerts) == 2 and all("positions_ms unset" in a for _, a in alerts)      # 09845f79: held silently once past the bound
    assert alerts[0][0] - NOW >= BOUND and alerts[1][0] - alerts[0][0] >= B.BOUND_ALERT_REPEAT_MS


def test_P7_a_future_dated_read_is_unusable(tmp_path):
    v, br = _filled_then_lookups_down(tmp_path)
    t = NOW + BOUND + GRACE
    res = br.cycle(_fresh("-150", t, t + 10 ** 12), B.BridgeFlags(), t)
    assert len(v.reduces()) == 1 and not br._stuck, "old code: escalated on a read stamped 31 years ahead"
    assert len(res["alerts"]) == 1 and "in the future" in res["alerts"][0]
    t2 = t + GRACE                                              # a read at the skew limit is usable
    br.cycle(_fresh("-150", t2, t2 + B.POSITIONS_MAX_FUTURE_SKEW_MS), B.BridgeFlags(), t2)
    assert br._stuck and len(v.reduces()) == 1                  # escalated, and net of the stuck 50 nothing is left


def test_P1_honest_time_but_a_book_without_the_lost_fill_never_reduces_twice(tmp_path):
    """positions_ms fresh, but a per-strategy book built from router answers never saw the lost fill: sized net of the stuck 50."""
    v, br = _filled_then_lookups_down(tmp_path)
    alerts, results = _run(br, 15, positions_ms=lambda t: t - 1_000)
    assert [o["qty"] for o in v.reduces()] == [D("50")], "old code: [50, 50]"
    assert len(alerts) == 1 and "treated as filled" in alerts[0][1]
    assert all(r["status"] == B.HELD_LOOKUP for _, r in results)


def test_P3_no_ladder_while_lookups_stay_down(tmp_path):
    """Every submit answer lost (each filled), lookups down 2 h: 09845f79 sent 13 reduce-only orders and raised 12 alerts."""
    v = Venue()
    br = bridge(tmp_path, v)
    v.lost, v.act, v.lag = True, True, True
    br.cycle(_fresh("-150", NOW), B.BridgeFlags(), NOW)
    v.lookup_down = True
    alerts, _ = _run(br, 120, positions_ms=lambda t: t - 1_000)
    assert len(v.reduces()) == 1 and len(alerts) <= 3
    assert sum(1 for j in _ledger(tmp_path) if j.get("k") == "escalate") == 1


def test_P1_2_a_second_unsettled_attempt_is_never_escalated(tmp_path):
    """The target moves (-100 -> -50) after the escalation: net of the stuck 50, one fresh BUY 50 goes; its answer is lost too.
    It holds for the owner past its own bound; it never escalates while the first attempt is unresolved."""
    v, br = _filled_then_lookups_down(tmp_path)
    _run(br, 11)
    assert br._stuck and len(v.reduces()) == 1
    br.carry_source = carry_doc(legs={"BTC": 0.0}, perp_hype=-0.015)
    v.lost, v.act = True, True
    t = NOW + 12 * GRACE
    res = br.cycle(_fresh("-150", t), B.BridgeFlags(), t)["results"]
    assert [(r["status"], r["qty"]) for r in res] == [(R.UNKNOWN, "50")], "old code: BUY 100 sized gross from a book without the fill"
    v.lost = False
    alerts, results = [], []
    for i in range(13, 13 + 120):
        t = NOW + i * GRACE
        out = br.cycle(_fresh("-150", t), B.BridgeFlags(), t)
        alerts += out["alerts"]
        results += out["results"]
    assert len(v.reduces()) == 2 and len(br._stuck[KEY]) == 1
    assert sum(1 for j in _ledger(tmp_path) if j.get("k") == "escalate") == 1
    assert any("held for the owner" in " ".join(r["reasons"]) for r in results) and 1 <= len(alerts) <= 3


def test_P4b_restart_between_the_escalate_line_and_the_fresh_dispatch_rechecks_the_read(tmp_path):
    v = Venue()
    br = bridge(tmp_path, v)
    v.lost, v.act = True, False
    br.cycle(_fresh("-150", NOW), B.BridgeFlags(), NOW)
    led = B.DispatchLedger(tmp_path / "l.jsonl")
    led.record_escalate(led.history().last[KEY], *KEY, NOW + BOUND)      # then a crash before the fresh order's dispatch line
    v.lost, v.lookup_down = False, True
    br2 = bridge(tmp_path, v, "rail2.jsonl")
    t = NOW + BOUND + 1
    res = br2.cycle(_fresh("-150", t, NOW - 1), B.BridgeFlags(), t)     # an explicitly stale read
    assert [r["status"] for r in res["results"]] == [B.HELD_LOOKUP] and len(v.reduces()) == 1, "old code: re-sent from the stale read"
    assert res["alerts"]
    t2 = t + GRACE
    res2 = br2.cycle(_fresh("-150", t2), B.BridgeFlags(), t2)            # a usable read: still net of the stuck 50
    assert [r["status"] for r in res2["results"]] == [B.HELD_LOOKUP] and len(v.reduces()) == 1


def test_P6_held_openings_re_alert_and_the_owner_releases_them(tmp_path):
    """A permanent unmapped status: 09845f79 held the openings 24 h, silently after the first alert, with no way to release them."""
    v = Venue()
    br = _with_opening(tmp_path, v)
    v.lost, v.act = True, False
    br.cycle(_fresh("-150", NOW), B.BridgeFlags(), NOW)
    v.lost = False
    rc = B.DispatchLedger(tmp_path / "l.jsonl").history().last[KEY]["router_cloid"]
    v.known[rc] = {"status": "scheduledCancel", "filled_qty": None}
    alerts, results = _run(br, 6 * 60, step=10)
    assert all(r["status"] == B.HELD for _, r in results if r["symbol"] == "BTC")
    assert len(alerts) >= 6 and all(b[0] - a[0] >= B.BOUND_ALERT_REPEAT_MS for a, b in zip(alerts, alerts[1:]))
    stuck = next(iter(br._stuck[KEY]))
    t = NOW + 6 * 60 * GRACE
    line = B.operator_settle(tmp_path / "l.jsonl", stuck, R.REJECTED, None, t, owner="owner")
    assert line["via"] == "operator" and B.DispatchLedger(tmp_path / "l.jsonl").history().stuck == {}
    t += GRACE
    res = br.cycle(_fresh("-150", t), B.BridgeFlags(), t)
    assert any("OPERATOR_SETTLED" in a for a in res["alerts"]) and not br._stuck
    assert [(r["status"], r["qty"]) for r in res["results"] if r["symbol"] == "HYPE"] == [(R.FILLED, "50")]
    assert all(r["status"] != B.HELD for r in res["results"] if r["symbol"] == "BTC")


def test_an_owner_settle_releases_a_restarted_process_too_and_is_validated(tmp_path):
    v, br = _filled_then_lookups_down(tmp_path, opening=True)
    _run(br, 11)
    stuck = next(iter(br._stuck[KEY]))
    p = tmp_path / "l.jsonl"
    with pytest.raises(B.BridgeError):
        B.operator_settle(p, stuck, R.FILLED, D("60"), NOW, owner="owner")        # above the attempt's 50
    with pytest.raises(B.BridgeError):
        B.operator_settle(p, stuck, R.UNKNOWN, None, NOW, owner="owner")
    with pytest.raises(B.BridgeError):
        B.operator_settle(p, stuck, R.FILLED, D("50"), NOW, owner=" ")
    with pytest.raises(B.BridgeError):
        B.operator_settle(p, "0x" + "0" * 32, R.REJECTED, None, NOW, owner="owner")
    B.operator_settle(p, stuck, R.FILLED, D("50"), NOW + 12 * GRACE, owner="owner")   # checked at the venue: it filled
    br2 = _with_opening(tmp_path, v)
    t = NOW + 13 * GRACE
    res = br2.cycle(_fresh("-100", t), B.BridgeFlags(), t)
    assert not br2._stuck and all(r["status"] != B.HELD for r in res["results"] if r["symbol"] == "BTC")
    assert len(v.reduces()) == 1


def test_a_stuck_attempt_that_fills_after_a_fresh_reduction_went_alerts(tmp_path):
    v, br = _filled_then_lookups_down(tmp_path)
    _run(br, 11)
    br.carry_source = carry_doc(legs={"BTC": 0.0}, perp_hype=-0.015)    # the target moves: 100 needed, 50 net of the stuck one
    t = NOW + 12 * GRACE
    res = br.cycle(_fresh("-150", t), B.BridgeFlags(), t)["results"]
    assert [(r["status"], r["qty"]) for r in res] == [(R.FILLED, "50")] and "sized net" in " ".join(res[0]["reasons"])
    v.lookup_down = False                                       # the stuck attempt turns out FILLED
    t += GRACE
    out = br.cycle(_fresh("-50", t), B.BridgeFlags(), t)
    assert any("LOOKUP_FIRST_BOUND_LATE_FILL" in a for a in out["alerts"]) and not br._stuck
    assert [o["qty"] for o in v.reduces()] == [D("50"), D("50")]           # -150 -> -50: on target, not over-closed


def test_a_flatten_is_never_held_or_netted_by_a_stuck_attempt(tmp_path):
    v, br = _filled_then_lookups_down(tmp_path)
    _run(br, 11)
    assert br._stuck
    t = NOW + 12 * GRACE
    res = br.cycle(_fresh("-150", t, None), B.BridgeFlags(flatten=True, flatten_epoch_ms=t), t)["results"]
    assert [(r["status"], r["action"], r["qty"]) for r in res] == [(R.FILLED, R.FLATTEN, "150")]
    assert all(o["reduce_only"] for o in v.reduces())


def test_a_known_resting_order_is_never_escalated_even_with_a_usable_read(tmp_path):
    v = Venue()
    br = bridge(tmp_path, v)
    v.lost, v.act = True, False
    br.cycle(_fresh("-150", NOW), B.BridgeFlags(), NOW)
    v.lost = False
    rc = B.DispatchLedger(tmp_path / "l.jsonl").history().last[KEY]["router_cloid"]
    v.known[rc] = T.order_status_answer({"order": {"origSz": "50", "sz": "50"}, "status": "triggered"})
    assert R._answer(v.known[rc])[0] == R.RESTING               # HL triggered maps to RESTING, not UNKNOWN
    _run(br, 30)
    assert len(v.reduces()) == 1 and not br._stuck
