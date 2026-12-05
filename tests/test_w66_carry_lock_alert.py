"""W66 (#651 review P2/P3): a lost carry state lock reaches the owner's phone, once, without delaying the stop; a lock state fault does
too; and the heartbeat stamp can no longer adopt another runner's lock (the check and the stamp share one open handle). Deterministic:
the two-venue simulator, injected clocks, a mocked alert and a mocked ntfy post. No network, no keys, no live orders."""
from __future__ import annotations

import errno
import os
import threading

import pytest

from apex.carry_exec import live_runner as LR
from tests.test_w62_carry_journal_failover import _two_runners, _volume
from tests.test_wave60_b8_carry_live_runner import owner_key, runner  # noqa: F401


class _Phone:
    def __init__(self, block: threading.Event = None):
        self.calls, self.block = [], block

    def __call__(self, text, nid):
        if self.block is not None:
            self.block.wait(10)
        self.calls.append((text, nid))
        return True


def _takeover(path, wall_ms):
    """Another runner's empty lock (made on a full disk) at path, stamped later than the first holder: returns its mtime_ns."""
    fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    os.close(fd)
    ns = (wall_ms + 5_000) * 1_000_000
    REAL_UTIME(path, ns=(ns, ns))
    return os.stat(path).st_mtime_ns


REAL_UTIME = os.utime


def test_a_lock_loss_alerts_the_phone_exactly_once(tmp_path, owner_key):
    """Old code: ALERT LOCK LOST was a log line only and nothing restarted the runner."""
    clock, bn, hl, d = _two_runners(tmp_path, owner_key)
    phone = _Phone()
    a = runner(LR.LIVE_MAINNET_CANARY, d, clock, bn, hl, alert=phone)
    b = runner(LR.LIVE_MAINNET_CANARY, d, clock, bn, hl)
    try:
        a.run_pass()
        clock.advance(31_000)
        b.start()
        for _ in range(3):
            with pytest.raises(LR.LockLost):
                a.run_pass()
        a.wait_alerts()
        assert len(phone.calls) == 1
        text, nid = phone.calls[0]
        assert text.startswith("carry_exec (LIVE_MAINNET_CANARY) ALERT LOCK LOST") and nid.startswith("carry_exec:")
        assert a.ex.lock.token not in text + nid
    finally:
        b.stop()


def test_the_alert_never_delays_the_stop(tmp_path, owner_key):
    clock, bn, hl, d = _two_runners(tmp_path, owner_key)
    gate_open = threading.Event()
    phone = _Phone(block=gate_open)
    a = runner(LR.LIVE_MAINNET_CANARY, d, clock, bn, hl, alert=phone)
    b = runner(LR.LIVE_MAINNET_CANARY, d, clock, bn, hl)
    try:
        a.run_pass()
        clock.advance(31_000)
        b.start()
        with pytest.raises(LR.LockLost):
            a.run_pass()                                    # returns while the phone is still "sending"
        assert a.lock_lost and phone.calls == []
        gate_open.set()
        a.wait_alerts()
        assert len(phone.calls) == 1
    finally:
        gate_open.set()
        b.stop()


def test_a_lock_state_fault_reaches_the_phone_once_per_episode(tmp_path, owner_key, monkeypatch):
    clock, bn, hl, d = _two_runners(tmp_path, owner_key)
    phone = _Phone()
    a = runner(LR.LIVE_MAINNET_CANARY, d, clock, bn, hl, alert=phone)
    a.start()
    ro = {"on": True}

    def utime(path, *args, **kw):
        if ro["on"] and (isinstance(path, int) or str(path).endswith(".lock")):
            raise OSError(errno.EROFS, "read-only file system")
        return REAL_UTIME(path, *args, **kw)

    monkeypatch.setattr(os, "utime", utime)
    try:
        a.ex.lock.stamp()
        a.ex.lock.stamp()                                   # the same episode: no second alert
        a._state_fault("status", OSError(errno.ENOSPC, "full"))   # not about the lock: the log line only
        ro["on"] = False
        a.ex.lock.stamp()                                   # works again: the episode ends
        ro["on"] = True
        a.ex.lock.stamp()
        a.wait_alerts()
        assert [t.split(" write failed")[0] for t, _ in phone.calls] == ["carry_exec (LIVE_MAINNET_CANARY) ALERT state lock stamp"] * 2
        assert len({nid for _, nid in phone.calls}) == 2
    finally:
        ro["on"] = False
        a.stop()


def test_a_takeover_between_the_check_and_the_stamp_is_never_adopted(tmp_path, owner_key, monkeypatch):
    """#651 review P3: the heartbeat write fails, verify() passes, B takes the folder over, then the stamp. Old code utime'd B's empty
    lock by path, recorded its identity as its own and judged B's lock "mine": both runners traded one book."""
    clock, bn, hl, d = _two_runners(tmp_path, owner_key)
    phone = _Phone()
    a = runner(LR.LIVE_MAINNET_CANARY, d, clock, bn, hl, alert=phone)
    a.start()
    lock, path = a.ex.lock, d / ".lock"
    full = _volume(monkeypatch)
    real_verify, seen, b_mtime = lock.verify, {"n": 0}, {}

    def verify():
        real_verify()
        seen["n"] += 1
        if seen["n"] == 2:                                  # the re-check after the failed write: B takes over right after it
            os.unlink(path)
            b_mtime["ns"] = _takeover(path, clock.wall_ms())

    monkeypatch.setattr(lock, "verify", verify)
    full["on"] = True
    with pytest.raises(LR.LockLost):
        lock.beat()
    full["on"] = False
    a.wait_alerts()
    assert os.stat(path).st_mtime_ns == b_mtime["ns"]      # B's heartbeat untouched
    assert lock.owner() == "other" and not lock.held and a.lock_lost and len(phone.calls) == 1
    a.stop()
    assert path.exists()                                    # A never unlinks B's lock


def test_a_takeover_between_the_handle_check_and_the_utime(tmp_path, owner_key, monkeypatch):
    """The narrower window, inside the stamp. POSIX (FD_UTIME): the stamp lands on A's own unlinked file and the next check is LockLost.
    Windows: the checked handle is open without FILE_SHARE_DELETE, so B cannot unlink the lock until the stamp is done."""
    clock, bn, hl, d = _two_runners(tmp_path, owner_key)
    a = runner(LR.LIVE_MAINNET_CANARY, d, clock, bn, hl, alert=_Phone())
    a.start()
    lock, path = a.ex.lock, d / ".lock"
    state = {"armed": True, "blocked": False}

    def utime(target, *args, **kw):
        if state["armed"]:
            state["armed"] = False
            try:
                os.unlink(path)
            except PermissionError:
                state["blocked"] = True
            else:
                state["b_ns"] = _takeover(path, clock.wall_ms())
        return REAL_UTIME(target, *args, **kw)

    monkeypatch.setattr(os, "utime", utime)
    try:
        lock.stamp()
        monkeypatch.setattr(os, "utime", REAL_UTIME)
        if os.utime not in os.supports_fd:                  # Windows: old code held no handle, so B's unlink went through
            assert state["blocked"] and lock.owner() == "mine"   # the takeover waits for the handle
            return
        assert not state["blocked"]
        assert os.stat(path).st_mtime_ns == state["b_ns"]   # old code: B's lock stamped and adopted
        with pytest.raises(LR.LockLost):
            lock.verify()
    finally:
        a.stop()


def test_phone_alert_queues_in_the_mainnet_outbox_and_posts_with_the_token_never_printed(tmp_path, monkeypatch, capsys):
    """The real path, mocked at the HTTP edge: the notice is queued durably (the hourly hl_status.alert flushes the same outbox), sent
    at once to ntfy with alert_config.ntfy_headers, and neither the topic nor the token is printed."""
    from apex import alert_config, hl_status
    from apex.live import mainnet
    import requests

    monkeypatch.setattr(mainnet, "STATE", tmp_path)
    monkeypatch.setattr(mainnet, "OUTBOX", tmp_path / "outbox.jsonl")
    monkeypatch.setattr(mainnet, "OUTBOX_LOCK", tmp_path / "outbox.lock")
    monkeypatch.setattr(hl_status, "ALERT_LOG", tmp_path / "hl_alerts.log")
    monkeypatch.setenv("APEX_NO_SCREEN", "1")
    topic, token = "https://ntfy.invalid/apex-test-topic", "tk_TESTTOKEN_never_printed"
    monkeypatch.setattr(alert_config, "alert_url", lambda *a, **kw: topic)
    monkeypatch.setattr(alert_config, "ntfy_headers", lambda *a, **kw: {"Authorization": f"Bearer {token}"})
    posts = []

    class _Ok:
        status_code = 200

        def raise_for_status(self):
            return None

    def post(url, data=None, headers=None, timeout=None):
        posts.append((url, data, dict(headers or {})))
        return _Ok()

    monkeypatch.setattr(requests, "post", post)
    assert LR.phone_alert("carry_exec (PAPER_SHADOW) ALERT LOCK LOST (test)", "carry_exec:abc") is True
    assert len(posts) == 1 and posts[0][0] == topic and posts[0][2]["Authorization"] == f"Bearer {token}"
    rows = mainnet.outbox_rows()
    assert [r["id"] for r in rows] == ["carry_exec:abc"] and rows[0].get("sent")
    out = capsys.readouterr()
    assert token not in out.out + out.err and topic not in out.out + out.err


def test_the_cli_runner_is_wired_to_the_phone():
    import ast
    import inspect
    src = inspect.getsource(LR._network_runner)
    calls = [n for n in ast.walk(ast.parse(src.lstrip())) if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "CarryLiveRunner"]
    assert len(calls) == 1
    assert any(k.arg == "alert" and getattr(k.value, "id", "") == "phone_alert" for k in calls[0].keywords)


def test_a_partial_lock_write_at_start_is_still_ours_not_lost(tmp_path, owner_key, monkeypatch):
    """#655 review P2: ENOSPC after a few bytes of the lock landed moved its mtime; the runner read its own lock as another's."""
    import builtins
    from tests.test_wave60_b8_carry_live_runner import runner, world, write_armed
    clock, _m, bn, hl = world()
    d = tmp_path / "prod"
    write_armed(d, owner_key, clock.wall_ms())
    real_fdopen = os.fdopen

    class _Partial:
        def __init__(self, f):
            self.f = f
        def write(self, s):
            self.f.write(s[:7])
            self.f.flush()
            st = os.stat(lock_path)                          # the partial write moved the mtime (forced: NTFS defers it)
            os.utime(lock_path, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000))
            raise OSError(errno.ENOSPC, "no space left on device")
        def __enter__(self):
            return self
        def __exit__(self, *a):
            self.f.close()
            return False
        def __getattr__(self, k):
            return getattr(self.f, k)

    def fdopen(fd, *a, **kw):
        f = real_fdopen(fd, *a, **kw)
        return _Partial(f) if "w" in (a[0] if a else kw.get("mode", "r")) else f

    a = runner(LR.LIVE_MAINNET_CANARY, d, clock, bn, hl)
    lock_path = a.ex.lock.path
    monkeypatch.setattr(os, "fdopen", fdopen)
    try:
        a.ex.lock.acquire()
    finally:
        monkeypatch.setattr(os, "fdopen", real_fdopen)
    assert a.ex.lock.held and a.lock_lost is None
