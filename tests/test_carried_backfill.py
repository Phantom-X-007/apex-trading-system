"""The carried curve before it was first recorded: rebuilt from the shadow's fills and mainnet 5-minute closes (trading.carried_path,
carried_backfill), so the full-stack line covers the whole period since the reset."""
from __future__ import annotations

import json

import pytest

from apex.app import trading as T

S0 = 1_794_967_890_000                   # the reset
M = 60_000
BASE = {"at": "2026-11-18T02:11:30Z", "runner": "stack_x", "equity": 1000.0, "funding_paid": 0.0,
        "positions": {"AAA": [2.0, 100.0]}, "spot": [0.0, 50.0], "spot_net": -10.0}
FILLS = [{"t": S0 + 10 * M, "coin": "BBB", "side": 1, "filled": 10.0, "avg_px": 20.0, "ok": True},
         {"t": S0 + 40 * M, "coin": "BBB", "side": -1, "filled": 10.0, "avg_px": 22.0, "ok": True},
         {"t": S0 + 50 * M, "coin": "AAA", "side": -1, "filled": 1.0, "avg_px": 104.0, "ok": True}]
SPOT = [{"t": S0 + 20 * M, "side": 1, "qty": 4.0, "px": 50.0}]


def flat(px):
    """5-minute candles at one price per coin over the stretch: [[close time, close, open]]."""
    return {c: [[S0 + i * 5 * M, p, p] for i in range(0, 30)] for c, p in px.items()}


def test_the_rebuilt_figure_counts_exactly_like_the_live_one():
    t = S0 + 60 * M
    px = {"AAA": 106.0, "BBB": 22.0, "HYPE": 55.0}
    got = T.carried_path(FILLS, BASE, SPOT, S0, [t], flat(px))
    # what shadow_since says now for the same book, held as the fills leave it, at the same prices (funding left out on both)
    live = T.shadow_since(FILLS, {"AAA": 1.0}, {}, S0, mids=px, base={k: v for k, v in BASE.items() if k not in ("equity", "spot_net")},
                          spot={"qty": 4.0}, spot_orders=SPOT)
    assert got == [[t, pytest.approx(live["total"])]]
    # by hand: AAA long 2 from 100, 1 sold at 104 (+4), 1 left at 106 (+6); BBB +20 round trip; spot 4 bought at 50, now 55 (+20);
    # less the venue's cost on each fill (6.5 bp perp, 9 bp spot)
    cost = (10 * 20 + 10 * 22 + 104) * T.SHADOW_COST_BP * 1e-4 + 200 * T.SPOT_COST_BP * 1e-4
    assert got[0][1] == pytest.approx(4 + 6 + 20 + 20 - cost)


def test_a_time_with_a_held_leg_unpriced_is_left_out_and_fills_after_it_do_not_count():
    px = {"AAA": 100.0, "HYPE": 50.0}                      # no BBB price: BBB is held from 10 to 40 minutes
    got = T.carried_path(FILLS, BASE, SPOT, S0, [S0 + 5 * M, S0 + 15 * M, S0 + 45 * M], flat(px))
    assert [p[0] for p in got] == [S0 + 5 * M, S0 + 45 * M]
    assert got[0][1] == pytest.approx(0.0)                 # nothing traded yet and prices unchanged: nothing made or lost


def test_the_backfill_meets_the_first_recorded_point_and_is_kept_for_its_baseline(tmp_path, monkeypatch):
    monkeypatch.setattr(T.D, "APP", tmp_path)
    px = {"AAA": 106.0, "BBB": 22.0, "HYPE": 55.0}
    asked = []

    def info(body):
        asked.append(body["req"]["coin"])
        return [{"T": t, "c": str(p), "o": str(p)} for t, p in ((r[0], r[1]) for r in flat(px)[body["req"]["coin"]])]
    first_t = S0 + 60 * M
    path = T.carried_path(FILLS, BASE, SPOT, S0, [first_t], flat(px))
    rec = T.carried_backfill("sh:stack_x@k1", FILLS, BASE, SPOT, S0, first_t, path[0][1] + 6.0, info=info)
    assert sorted(asked) == ["AAA", "BBB", "HYPE"]
    pts = rec["points"]
    assert pts[0] == [S0, 0.0] and all(S0 <= t < first_t for t, _ in pts) and rec["gap"] == pytest.approx(6.0)
    # the gap (funding, mid against close) is spread evenly: at 55 minutes, 55/60 of it on top of the rebuilt figure
    at55 = T.carried_path(FILLS, BASE, SPOT, S0, [S0 + 55 * M], flat(px))[0][1]
    assert dict(map(tuple, pts))[S0 + 55 * M] == pytest.approx(at55 + 6.0 * 55 / 60)
    assert json.loads((tmp_path / T.CARRIED_BACKFILL).read_text())["key"] == "sh:stack_x@k1"
    assert T._backfill_points("sh:stack_x@k1") == pts and T._backfill_points("sh:stack_x@other") == []


def test_a_rebuild_that_got_no_prices_is_tried_again_later_and_not_forever(tmp_path, monkeypatch):
    monkeypatch.setattr(T.D, "APP", tmp_path)
    now = [S0 + 4 * 3_600_000]
    monkeypatch.setattr(T.time, "time", lambda: now[0] / 1000)
    dead = lambda body: (_ for _ in ()).throw(OSError("no route"))
    assert T._backfill_due("k")
    rec = T.carried_backfill("k", FILLS, BASE, SPOT, S0, S0 + 60 * M, 1.0, info=dead)
    assert rec["points"] == [] and json.loads((tmp_path / T.CARRIED_BACKFILL).read_text())["tries"] == 1
    assert not T._backfill_due("k")                                     # not again at once
    for i in range(2):
        now[0] += T.BACKFILL_RETRY_MS
        assert T._backfill_due("k")
        T.carried_backfill("k", FILLS, BASE, SPOT, S0, S0 + 60 * M, 1.0, info=dead)
    now[0] += T.BACKFILL_RETRY_MS
    assert not T._backfill_due("k")                                     # three tries, then it stops
    assert T._backfill_due("another baseline")                          # a new baseline starts its own count


START = T._start_backfill                                               # the real function: conftest's autouse stub replaces it in each test


def test_a_rebuild_that_raises_counts_as_a_try(tmp_path, monkeypatch):
    monkeypatch.setattr(T.D, "APP", tmp_path)
    monkeypatch.setattr(T, "carried_backfill", lambda *a, **k: 1 / 0)
    threads = []
    real = T.threading.Thread

    def spy(target, **k):
        t = real(target=target)
        threads.append(t)
        return t
    monkeypatch.setattr(T.threading, "Thread", spy)
    T._BACKFILL_RUNNING.clear()
    START("k", FILLS)
    threads[0].join(2)
    START("k", FILLS)                                                   # the failed try is counted: not started again at once
    assert len(threads) == 1 and json.loads((tmp_path / T.CARRIED_BACKFILL).read_text())["tries"] == 1
