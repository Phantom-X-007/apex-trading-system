"""W62 A-8: a journal the volume refuses (a full disk) no longer stops the live carry runner. The run drops to JOURNAL-LESS REDUCE-ONLY:
margin defense (RED/BLACK), FLATTEN, funding stop and re-hedge reductions still go, nothing that adds exposure leaves, one alert line
says so, and it resumes by itself once a write succeeds (the held records land first, in order, so the journal replays to the book).
A crash before then restarts from an older journal: every reduction sized off that larger book is bounded at the venue (HL reduce-only,
Binance sells capped by the holdings above the baseline; a re-derived Binance client id is accepted again once the earlier order is no
longer open, so it is the cap, not the id, that bounds it), so no duplicate close increases exposure. Any other OSError still stops the
run. The state lock: an empty lock made on a full disk is judged by its modification time (never as heartbeat 0), a failed heartbeat
stamps that time, and a runner whose lock another runner took over stops sending and exits (LOCK_LOST). The backlog is bounded. Deterministic: the two-venue simulator, injected clocks, a monkeypatched volume. No network, no keys, no live orders."""
from __future__ import annotations

import errno
import os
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
    """The backlog is lost: the restart replays a book larger than the venues hold. The boot check clamps it to the venues' legs
    (BOOT_DRIFT_CLAMP, N-001), so the FLATTEN that follows is sized from what the venues hold, re-sends no client id and only reduces."""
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
        assert X.replay(X.Journal(d / X.JOURNAL).read(), c.cfg)[0]["SOL"].spot > bn.free.get("SOL", D(0))   # the older, larger book
        assert c.drift_hold is not None and c.drift_hold["clamp"] is not None     # proposed on the first read (#663 review P1-1)
        assert not any(r.get("event") == X.VENUE_CLAMP for r in c._backlog)       # applied only once a later read agrees
        for _ in range(25):
            c.run_pass()
            seen.append(_exposure(bn, hl))
            clock.advance(500)
        clamp = [r for r in c._backlog if r.get("event") == X.VENUE_CLAMP]
        assert len(clamp) == 1 and int(clamp[0]["seq"]) >= X.CLAMP_SEQ_GAP     # confirmed, and clip numbers past the lost backlog
    finally:
        c.stop()
    spot, short = trimmed
    for s, h in seen:                                         # monotone: no leg ever grows, the short never flips
        assert s <= spot and h <= short and h >= 0 and s >= 0
        assert s >= h                                         # never a naked residual short: spot covers the HL short (#663 P3)
        spot, short = s, h
    assert hl.flip_attempts == 0 and bn.free.get("SOL", D(0)) >= 0
    assert all(n == 1 for n in hl.executions.values()) and all(n == 1 for n in bn.executions.values())
    resent = [k for k, v in {**hl.sends, **bn.sends}.items() if v > 1]
    assert not resent, ("sized from the venues' legs, the restart never re-derives a client id it used journal-less. Were one re-sent, "
                        "Binance spot accepts it once the earlier order is no longer open; the venue bounds (sells capped by holdings "
                        "over the baseline, HL reduce-only) would still keep it from adding exposure")
    mid = D("100")                                            # flat by the engine's own rule: both legs at or under dust_usdc
    assert -hl.pos.get("SOL", D(0)) * mid <= c.cfg.dust_usdc and bn.free.get("SOL", D(0)) * mid <= c.cfg.dust_usdc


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


# ------------------------------------------------------------------------------------------------ the state lock on a full volume
def _lock_bytes_fail(monkeypatch, full):
    """While full["on"], the lock's O_EXCL create succeeds (a directory entry) but its heartbeat bytes cannot be written."""
    real = os.fdopen

    class _NoSpace:
        def __init__(self, f):
            self.f = f

        def __enter__(self):
            return self

        def __exit__(self, *a):
            self.f.close()

        def write(self, *a):
            raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(X.os, "fdopen", lambda fd, *a, **kw: _NoSpace(real(fd, *a, **kw)) if full["on"] else real(fd, *a, **kw))


def _two_runners(tmp_path, owner_key):
    clock, m, bn, hl = world()
    d = tmp_path / "prod"
    write_armed(d, owner_key, clock.wall_ms())
    return clock, bn, hl, d


def _sent(bn, hl):
    return sum(hl.sends.values()) + sum(bn.sends.values())


@pytest.mark.parametrize("usurper_on_full_disk", [True, False])
def test_a_runner_started_on_a_full_disk_keeps_its_empty_lock_and_stops_once_taken_over(tmp_path, owner_key, monkeypatch,
                                                                                       usurper_on_full_disk):
    """The reviewer's probe. Old code read the empty lock as heartbeat 0: the second start took it one second later and both ran."""
    clock, bn, hl, d = _two_runners(tmp_path, owner_key)
    full = _volume(monkeypatch)
    _lock_bytes_fail(monkeypatch, full)
    full["on"] = True
    logs = []
    a = runner(LR.LIVE_MAINNET_CANARY, d, clock, bn, hl)
    a.log = logs.append
    b = runner(LR.LIVE_MAINNET_CANARY, d, clock, bn, hl)
    try:
        a.start()
        assert (d / ".lock").stat().st_size == 0 and a.ex.lock.held and a.journal_down is not None
        clock.advance(1_000)
        with pytest.raises(LR.gate.GateRefused, match="another executor holds"):
            b.start()                                       # an empty lock younger than lock_stale_ms is held
        for _ in range(4):                                  # failed heartbeats stamp the modification time: 80 s later, still held
            a.run_pass()
            clock.advance(20_000)
            with pytest.raises(LR.gate.GateRefused, match="another executor holds"):
                b.start()
        assert a.lock_lost is None
        clock.advance(31_000)                               # the first runner hangs past lock_stale_ms: the second takes over
        full["on"] = usurper_on_full_disk
        b.start()
        assert b.ex.lock.held
        full["on"] = True
        before = _sent(bn, hl)
        with pytest.raises(LR.LockLost):
            a.run_pass()
        with pytest.raises(LR.LockLost):
            a.run_pass()                                    # and every pass after: it never sends again
        assert a.lock_lost and _sent(bn, hl) == before and "lock lost" in a.clip_guard(None)
        assert sum(1 for s in logs if "ALERT LOCK LOST" in s) == 1
        a.stop()
        assert (d / ".lock").exists() and b.ex.lock.owner() == "mine"     # the first never unlinks the second's lock
    finally:
        a.stop()
        b.stop()


class _ReusedInode:
    """A stat result whose (st_dev, st_ino) is another file's: what ext4 reports for a file created right after one was unlinked."""

    def __init__(self, st, dev_ino):
        self._st, (self.st_dev, self.st_ino) = st, dev_ino

    def __getattr__(self, name):
        return getattr(self._st, name)


@pytest.mark.parametrize("usurper_on_full_disk", [True, False])
def test_an_empty_lock_taken_over_on_a_reused_inode_is_still_lost(tmp_path, owner_key, monkeypatch, usurper_on_full_disk):
    """Linux Fast Gate (ext4): the takeover unlinks the first runner's empty lock and O_EXCL-creates its own, which gets the freed inode
    number back. Old code judged an empty lock by (st_dev, st_ino) alone, read it as its own and both runners traded one book. The
    reuse is forced here on every volume: after the takeover the lock path stats with the first lock's (st_dev, st_ino)."""
    clock, bn, hl, d = _two_runners(tmp_path, owner_key)
    full = _volume(monkeypatch)
    _lock_bytes_fail(monkeypatch, full)
    full["on"] = True
    lock = d / ".lock"
    a = runner(LR.LIVE_MAINNET_CANARY, d, clock, bn, hl)
    b = runner(LR.LIVE_MAINNET_CANARY, d, clock, bn, hl)
    try:
        a.start()
        a.run_pass()
        first = os.stat(lock)
        assert first.st_size == 0 and a.ex.lock.owner() == "mine"
        clock.advance(121_000)                              # the first runner hangs past lock_stale_ms
        full["on"] = usurper_on_full_disk
        b.start()
        full["on"] = True
        assert b.ex.lock.held and (lock.stat().st_size == 0) == usurper_on_full_disk
        real_stat, reuse = os.stat, {"on": True}
        monkeypatch.setattr(os, "stat", lambda p, *a, **kw: _ReusedInode(real_stat(p, *a, **kw), (first.st_dev, first.st_ino))
                            if reuse["on"] and isinstance(p, (str, os.PathLike)) and os.path.abspath(p) == os.path.abspath(lock)
                            else real_stat(p, *a, **kw))
        assert (os.stat(lock).st_dev, os.stat(lock).st_ino) == (first.st_dev, first.st_ino)   # the inode number came back
        before = _sent(bn, hl)
        with pytest.raises(LR.LockLost):
            a.run_pass()
        with pytest.raises(LR.LockLost):
            a.run_pass()
        assert a.lock_lost and _sent(bn, hl) == before and "lock lost" in a.clip_guard(None)
        a.stop()
        reuse["on"] = False                                 # b recorded its lock's real inode
        assert lock.exists() and b.ex.lock.owner() == "mine"   # the first never unlinks the second's lock
    finally:
        a.stop()
        b.stop()


def test_a_runner_whose_lock_is_taken_over_exits_from_run(tmp_path, owner_key, monkeypatch):
    clock, bn, hl, d = _two_runners(tmp_path, owner_key)
    a = runner(LR.LIVE_MAINNET_CANARY, d, clock, bn, hl)
    b = runner(LR.LIVE_MAINNET_CANARY, d, clock, bn, hl)
    try:
        a.run_pass()
        clock.advance(31_000)
        b.start()                                           # a stale heartbeat: taken over (b holds its own token now)
        with pytest.raises(LR.gate.GateRefused) as ei:
            a.run(passes=5)                                 # old code: a overwrote b's lock with its own heartbeat and ran on
        assert type(ei.value).__name__ == "LockLost"
        assert b.ex.lock.owner() == "mine" and a.passes == 1          # the first pass only
    finally:
        b.stop()


def test_a_written_lock_whose_heartbeat_writes_start_failing_is_not_taken_over(tmp_path, owner_key, monkeypatch):
    """The lock holds beat_ms from before the disk filled; failed heartbeats stamp the modification time, the later of the two counts."""
    clock, bn, hl, d = _two_runners(tmp_path, owner_key)
    full = _volume(monkeypatch)
    a = runner(LR.LIVE_MAINNET_CANARY, d, clock, bn, hl)
    b = runner(LR.LIVE_MAINNET_CANARY, d, clock, bn, hl)
    try:
        a.run_pass()
        full["on"] = True
        for _ in range(4):
            clock.advance(20_000)
            a.run_pass()
        with pytest.raises(LR.gate.GateRefused, match="another executor holds"):
            b.start()                                       # old code: beat_ms 80 s old -> stale -> taken over while a still runs
        assert a.lock_lost is None
    finally:
        a.stop()
        b.stop()


def test_state_lock_judges_an_unreadable_lock_by_its_modification_time(tmp_path):
    clock = {"t": 1_795_654_800_000}
    path = tmp_path / ".lock"

    def wall():
        return clock["t"]
    for body in ("", "{not json", "[]"):
        path.write_text(body, encoding="utf-8")
        ns = (clock["t"] - 5_000) * 1_000_000
        os.utime(path, ns=(ns, ns))
        with pytest.raises(LR.gate.GateRefused):
            X.StateLock(path, wall, 30_000).acquire()       # old code: heartbeat 0, taken over at once
        ns = (clock["t"] - 31_000) * 1_000_000
        os.utime(path, ns=(ns, ns))
        lk = X.StateLock(path, wall, 30_000)
        lk.acquire()                                        # a dead process's empty lock goes stale after lock_stale_ms
        assert lk.held and lk.heartbeat_ms() == clock["t"]
        lk.release()
        assert not path.exists()


# ------------------------------------------------------------------------------------------------ the backlog bound
def test_backlog_coalesces_repeated_events_and_keeps_every_outcome(tmp_path, owner_key, monkeypatch):
    clock, bn, hl, d = _two_runners(tmp_path, owner_key)
    full = _volume(monkeypatch)
    r = runner(LR.LIVE_MAINNET_CANARY, d, clock, bn, hl)
    monkeypatch.setattr(LR, "BACKLOG_DROPPABLE_MAX", 60, raising=False)   # small, so the fsync'd resume stays quick
    full["on"] = True
    n = 200
    for i in range(n):
        r.journal_append({"k": "event", "event": "INVARIANT", "breaches": ["I2 SOL unhedged"], "wall": i})
        r.journal_append({"k": "event", "event": "INVARIANT", "breaches": [f"I2 SOL gap {i}"], "wall": i})   # distinct each time
        r.journal_append({"k": "event", "event": "DUPLICATE_ID_REFUSED", "coin": "SOL", "cloid": "0x1", "wall": i})
        r.journal_append({"k": "outcome", "cloid": f"0x{i:x}", "coin": "SOL", "state": "UNSENT", "wall": i})
        r.journal_append({"k": "event", "event": "BROKEN", "coin": "SOL", "wall": i})
    held = r._backlog
    assert len(held) <= 2 * n + 60                                        # old code: 5 * n, unbounded
    ev = lambda name: [x for x in held if x.get("event") == name]   # noqa: E731
    assert sum(1 for x in held if x.get("k") == "outcome") == n            # every outcome is held
    assert len(ev("BROKEN")) == n                                          # a replayed event is never coalesced
    assert len([x for x in ev("INVARIANT") if x["breaches"] == ["I2 SOL unhedged"]]) == LR.BACKLOG_REPEAT_KEEP
    assert len(ev("DUPLICATE_ID_REFUSED")) == LR.BACKLOG_REPEAT_KEEP
    assert len(ev("INVARIANT")) + len(ev("DUPLICATE_ID_REFUSED")) <= LR.BACKLOG_DROPPABLE_MAX
    dropped = 3 * n - len(ev("INVARIANT")) - len(ev("DUPLICATE_ID_REFUSED"))
    assert r.journal_down["coalesced"] == dropped
    full["on"] = False
    assert r.flush_journal() is True and not r._backlog
    recs = X.Journal(d / X.JOURNAL).read()
    res = [x for x in recs if x.get("event") == "JOURNAL_RESUMED"]
    assert len(res) == 1 and sum(res[0]["coalesced"].values()) == dropped
    assert sum(1 for x in recs if x.get("k") == "outcome") == n


def test_a_failed_heartbeat_stamp_is_reported_not_silent(tmp_path, owner_key, monkeypatch):
    """#651 review P2: os.utime failing (EROFS/EACCES) left the heartbeat stale with nothing logged; it is now a reported state fault."""
    clock, bn, hl, d = _two_runners(tmp_path, owner_key)
    logs = []
    a = runner(LR.LIVE_MAINNET_CANARY, d, clock, bn, hl)
    a.log = logs.append
    a.start()
    real_utime = os.utime

    def ro(path, *args, **kw):
        if isinstance(path, int) or str(path).endswith(".lock"):    # the stamp goes through the lock's handle where FD_UTIME
            raise OSError(errno.EROFS, "read-only file system")
        return real_utime(path, *args, **kw)

    monkeypatch.setattr(os, "utime", ro)
    a.ex.lock.stamp()
    assert any("state lock stamp write failed" in line for line in logs), logs
