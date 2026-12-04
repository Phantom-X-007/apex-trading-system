"""W62 A-8: a journal the volume refuses (a full disk) no longer stops the live carry runner. The run drops to JOURNAL-LESS REDUCE-ONLY:
margin defense (RED/BLACK), FLATTEN, funding stop and re-hedge reductions still go, nothing that adds exposure leaves, one alert line
says so, and it resumes by itself once a write succeeds (the held records land first, in order, so the journal replays to the book).
A crash before then restarts from an older journal: every reduction sized off that larger book is bounded at the venue (HL reduce-only,
Binance sells capped by holdings, a re-derived client id refused), so no duplicate close increases exposure. Any other OSError still
stops the run. Deterministic: the two-venue simulator, injected clocks, a monkeypatched volume. No network, no keys, no live orders."""
from __future__ import annotations

import errno
from decimal import Decimal as D

import pytest

from apex import fsutil
from apex.carry_exec import engine as E
from apex.carry_exec import executor as X
from apex.carry_exec import live_runner as LR
from apex.live import inflight
from tests.test_wave60_b8_carry_live_runner import _build_then_disarm, owner_key, passes, runner, sent_opens, world, write_armed  # noqa: F401


def _volume(monkeypatch, err=errno.ENOSPC):
    """A switchable full volume: every journal append, durable write and lock heartbeat raises OSError(err) while full["on"]."""
    full = {"on": False, "hits": 0}

    def guard(real):
        def f(*a, **kw):
            if full["on"]:
                full["hits"] += 1
                raise OSError(err, "No space left on device" if err == errno.ENOSPC else "simulated")
            return real(*a, **kw)
        return f
    monkeypatch.setattr(inflight, "append_lines", guard(inflight.append_lines))
    monkeypatch.setattr(fsutil, "write_durable", guard(fsutil.write_durable))
    monkeypatch.setattr(fsutil, "replace_retry", guard(fsutil.replace_retry))
    return full


def _exposure(bn, hl):
    return bn.free.get("SOL", D(0)), -hl.pos.get("SOL", D(0))


def test_disk_full_drops_to_reduce_only_and_black_defense_still_deleverages(tmp_path, owner_key, monkeypatch):
    clock, m, bn, hl, d, b = _build_then_disarm(tmp_path, owner_key)
    full = _volume(monkeypatch)
    logs = []
    b.log = logs.append
    b.start()
    full["on"] = True
    hl.liq_px_override["SOL"] = D("107")                      # ~1.1 sigma from the mark: BLACK
    short_before = -hl.pos["SOL"]
    try:
        b.run(passes=3)                                       # old code: OSError out of run() and the book had no defense
    finally:
        b.stop()
    assert full["hits"] > 0 and b.journal_down is not None and b.journal_down["reason"] == "ENOSPC"
    assert -hl.pos["SOL"] < short_before and hl.flip_attempts == 0
    assert sum(1 for s in logs if "ALERT JOURNAL DOWN" in s) == 1          # one alert, however many writes failed
    assert b._backlog and any(r.get("event") == "MARGIN_DEFENSE_BLACK" for r in b._backlog)


def test_journal_less_flatten_goes_opens_never_and_resumes_with_a_journal_that_replays_the_book(tmp_path, owner_key, monkeypatch):
    clock, m, bn, hl = world()
    d = tmp_path / "prod"
    write_armed(d, owner_key, clock.wall_ms())
    r = runner(LR.LIVE_MAINNET_CANARY, d, clock, bn, hl, target="1500")
    full = _volume(monkeypatch)
    logs = []
    r.log = logs.append
    try:
        passes(r, clock, 4)
        assert r.ex.pairs["SOL"].spot > 0 and r.journal_down is None
        full["on"] = True
        (d / X.FLATTEN).write_text("", encoding="utf-8")
        reps = passes(r, clock, 20, step=500)
        assert r.journal_down is not None and all(rep["flags"]["reduce_only"] for rep in reps)
        assert not sent_opens(reps) and hl.flip_attempts == 0
        assert hl.pos.get("SOL", D(0)) == 0 and r.ex.pairs["SOL"].spot * D("100") <= r.cfg.dust_usdc
        assert reps[-1]["journal_down"]["backlog"] > 0
        held = len(r._backlog)
        full["on"] = False                                    # space comes back: the next pass writes the backlog first
        rep = r.run_pass()
        assert r.journal_down is None and not r._backlog and rep["journal_down"] is None
        assert sum(1 for s in logs if "JOURNAL RESUMED" in s) == 1 and held > 0
        assert rep["status"]["journal"]["down"] is False
    finally:
        r.stop()
    recs = X.Journal(d / X.JOURNAL).read()
    assert any(x.get("event") == "JOURNAL_RESUMED" for x in recs)
    pairs, _, cloids = X.replay(recs, r.cfg)
    assert pairs["SOL"].spot == r.ex.pairs["SOL"].spot and pairs["SOL"].perp == r.ex.pairs["SOL"].perp
    assert cloids == r.ex.cloids


def test_cap_guard_refuses_anything_that_adds_exposure_while_the_journal_is_down(tmp_path, owner_key):
    clock, m, bn, hl = world()
    d = tmp_path / "prod"
    write_armed(d, owner_key, clock.wall_ms())
    r = runner(LR.LIVE_MAINNET_CANARY, d, clock, bn, hl)
    r.boot = LR.BootReconcile(True, True)
    r.journal_down = {"since_wall_ms": 0, "reason": "ENOSPC", "faults": 1, "written": 0}

    def it(venue, side, role, kind):
        return E.Intent("0x9", venue, "SOL", "SOL", side, D("1"), D("100"), None, D("10"), side == E.BUY and venue == E.HL, role, kind, 1, 0)
    for venue, side, role, kind in ((E.HL, E.SELL, E.HEDGE, E.OPEN), (E.BN, E.BUY, E.UNWIND, E.REPAIR), (E.BN, E.BUY, E.LEAD, E.OPEN)):
        assert "journal down" in r.clip_guard(it(venue, side, role, kind))
    assert r.hl.send(it(E.HL, E.SELL, E.HEDGE, E.OPEN)).state == E.UNSENT and r.bn.send(it(E.BN, E.BUY, E.UNWIND, E.REPAIR)).state == E.UNSENT
    for venue, side in ((E.HL, E.BUY), (E.BN, E.SELL)):
        assert r.clip_guard(it(venue, side, E.UNWIND, E.CLOSE)) == ""
    assert r.ex.flags().reduce_only is True and not hl.sends and not bn.sends


def test_a_crash_while_journal_less_restarts_on_a_full_disk_and_no_duplicate_close_adds_exposure(tmp_path, owner_key, monkeypatch):
    """The backlog is lost: the restart replays a book larger than the venues hold, re-derives the same client ids, and still only reduces."""
    clock, m, bn, hl, d, b = _build_then_disarm(tmp_path, owner_key)
    full = _volume(monkeypatch)
    b.start()
    full["on"] = True
    hl.liq_px_override["SOL"] = D("115")                      # RED: a proportional trim of both legs, journal-less
    passes(b, clock, 4, step=500)
    assert b.journal_down is not None and b._backlog
    trimmed = _exposure(bn, hl)
    b.stop()                                                  # a crash: the held records never land
    hl.liq_px_override.pop("SOL")
    (d / X.FLATTEN).touch()
    c = runner(LR.LIVE_MAINNET_CANARY, d, clock, bn, hl, target="1500")   # the supervisor restart, disk still full
    seen = []
    try:
        c.start()                                             # old code: OSError at the start record, every restart
        assert c.journal_down is not None and c.boot.ok is False and (d / X.HALT).exists()
        assert c.ex.pairs["SOL"].spot > bn.free.get("SOL", D(0))        # the replayed book is the older, larger one
        for _ in range(25):
            c.run_pass()
            seen.append(_exposure(bn, hl))
            clock.advance(500)
    finally:
        c.stop()
    spot, short = trimmed
    for s, h in seen:                                         # monotone: no leg ever grows, the short never flips
        assert s <= spot and h <= short and h >= 0 and s >= 0
        spot, short = s, h
    assert hl.flip_attempts == 0 and bn.free.get("SOL", D(0)) >= 0
    assert all(n == 1 for n in hl.executions.values()) and all(n == 1 for n in bn.executions.values())
    resent = [k for k, v in {**hl.sends, **bn.sends}.items() if v > 1]
    assert resent, "the restart re-derives client ids it already used journal-less; the venue refuses every one of them"
    assert hl.pos.get("SOL", D(0)) == 0


def test_a_restart_on_a_full_disk_starts_journal_less_and_resumes_when_space_returns(tmp_path, owner_key, monkeypatch):
    clock, m, bn, hl, d, b = _build_then_disarm(tmp_path, owner_key)
    b.start()
    b.stop()
    full = _volume(monkeypatch)
    full["on"] = True
    c = runner(LR.LIVE_MAINNET_CANARY, d, clock, bn, hl, target="1500")
    try:
        rep = c.run_pass()
        assert c.journal_down is not None and rep["flags"]["reduce_only"] and not rep["orders"]
        full["on"] = False
        c.run_pass()
        assert c.journal_down is None and c.boot.ok is True
    finally:
        c.stop()
    recs = X.Journal(d / X.JOURNAL).read()
    assert sum(1 for x in recs if x.get("k") == "start") == 3   # the journal-less start record was written once space returned


@pytest.mark.parametrize("err", [errno.ENOENT, errno.EBADF, errno.EINVAL])
def test_an_oserror_that_means_a_bug_still_stops_the_run(tmp_path, owner_key, monkeypatch, err):
    clock, m, bn, hl, d, b = _build_then_disarm(tmp_path, owner_key)
    b.start()
    full = _volume(monkeypatch, err)
    full["on"] = True
    hl.liq_px_override["SOL"] = D("107")
    with pytest.raises(OSError) as ei:
        b.run(passes=2)
    assert ei.value.errno == err and b.journal_down is None and not LR.journal_fault(ei.value)


def test_journal_fault_classification():
    assert LR.journal_fault(OSError(errno.ENOSPC, "full")) and LR.journal_fault(OSError(errno.EIO, "io"))
    assert LR.journal_fault(OSError(errno.EROFS, "ro"))
    assert not LR.journal_fault(OSError(errno.ENOENT, "gone")) and not LR.journal_fault(ConnectionResetError(errno.ECONNRESET, "net"))
    assert not LR.journal_fault(ValueError("x"))


def test_replay_counts_one_outcome_per_client_id(tmp_path):
    """A held record whose bytes landed although its fsync failed is written again on resume: the duplicate never counts twice."""
    it = E.Intent("0xa", E.HL, "SOL", "SOL", E.SELL, D("2"), D("100"), None, D("10"), False, E.LEAD, E.OPEN, 1, 0)
    out = E.Outcome(E.DONE, filled=D("2"), avg_px=D("100"), fee_ccy="USDC", status="filled")
    recs = [{"k": "clip", "coin": "SOL", **E.Clip(1, E.OPEN, E.HL, D("2"), 0).to_json()}, {"k": "intent", **it.to_json()},
            {"k": "outcome", "cloid": "0xa", "coin": "SOL", "wall": 1, **out.to_json()},
            {"k": "outcome", "cloid": "0xa", "coin": "SOL", "wall": 1, **out.to_json()}]
    pairs, _, _ = X.replay(recs, E.Config())
    assert pairs["SOL"].perp == D("-2")
