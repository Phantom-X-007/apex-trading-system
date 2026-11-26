"""restart_on_boot and quiet_alert read the main checkout's locks from every linked worktree (#181 follow-up W2-B2): fail closed if broken."""
import json
import os

import psutil
import pytest

from apex import singleton
from apex.compact import _unlock
from apex.live import mainnet as M
from apex.live import quiet_alert as qa
from apex.live import restart_on_boot as R


def _linked_worktree(tmp_path):
    """A main checkout and a linked worktree laid out as `git worktree add` leaves them (as tests/test_singleton.py builds them)."""
    primary, wt = tmp_path / "apex-trading-system", tmp_path / "worktrees" / "wt1"
    gitdir = primary / ".git" / "worktrees" / "wt1"
    gitdir.mkdir(parents=True)
    wt.mkdir(parents=True)
    (gitdir / "commondir").write_text("../..\n", encoding="utf-8")
    (gitdir / "gitdir").write_text(f"{(wt / '.git').as_posix()}\n", encoding="utf-8")
    (wt / ".git").write_text(f"gitdir: {gitdir.as_posix()}\n", encoding="utf-8")
    return primary, wt


class _Proc:
    def __init__(self, pid, cwd):
        self.info, self._cwd = {"pid": pid, "cmdline": ["python", "-m", "apex.live.mainnet", "--loop"]}, cwd

    def cwd(self):
        return str(self._cwd)


@pytest.fixture(autouse=True)
def sandbox(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)                                   # mainnet's state paths are relative
    monkeypatch.setattr(psutil, "process_iter", lambda *a, **k: [])  # no real process on this PC answers for the tests
    monkeypatch.setattr(qa, "LOCK", None)                         # the default path, the one under test
    return tmp_path


def test_restart_on_boot_sees_the_main_checkouts_mainnet_lock_from_a_worktree(tmp_path, monkeypatch):
    primary, wt = _linked_worktree(tmp_path)
    monkeypatch.setattr(singleton, "ROOT", primary)
    lock = singleton.hold("mainnet")                              # production's loop, started from the main checkout
    try:
        monkeypatch.setattr(singleton, "ROOT", wt)                # keepalive's check, run from a worktree
        assert R.loop_running() == "its loop holds state/locks/mainnet.lock"
        assert not (wt / "state").exists()
        assert R.loop_running(wt) is None                         # an explicit root is still used as given
    finally:
        lock.release()
    assert R.loop_running() is None


def test_a_loop_starting_from_any_worktree_of_the_checkout_counts_as_running(tmp_path, monkeypatch):
    primary, wt = _linked_worktree(tmp_path)
    monkeypatch.setattr(singleton, "ROOT", primary)
    monkeypatch.setattr(psutil, "process_iter", lambda *a, **k: [_Proc(41, wt)])
    assert R.loop_running() == "its loop is starting (PID 41)"
    assert R.loop_running(primary) is None                        # explicit: only that folder's own processes
    monkeypatch.setattr(psutil, "process_iter", lambda *a, **k: [_Proc(42, tmp_path / "elsewhere")])
    assert R.loop_running() is None


def test_restart_on_boot_fails_closed_on_a_broken_worktree(tmp_path, monkeypatch, capsys):
    _, wt = _linked_worktree(tmp_path)
    (wt / ".git").write_text("garbage\n", encoding="utf-8")
    monkeypatch.setattr(singleton, "ROOT", wt)
    with pytest.raises(singleton.SharedRootError):
        R.loop_running()
    M.set_config({"address": "0x" + "a" * 40, "agent_address": "0x" + "b" * 40})
    M.CONFIG.write_text(json.dumps({**json.loads(M.CONFIG.read_text(encoding="utf-8")), "restart_on_boot": True}), encoding="utf-8")
    M.LAUNCHER.parent.mkdir(parents=True, exist_ok=True)
    M.LAUNCHER.write_text("owner's", encoding="utf-8")
    M._save(M.ARMED, {"at": "2026-11-21T08:00:00+00:00", "by": "owner", "cap_usd": 5000.0, "host": M.host_id()})
    assert R.main(["due"]) == 2 and "SharedRootError" in capsys.readouterr().out   # unknown, never "due": keepalive starts nothing


def test_quiet_alert_takes_the_main_checkouts_lock_from_a_worktree(tmp_path, monkeypatch):
    primary, wt = _linked_worktree(tmp_path)
    monkeypatch.setattr(qa, "ROOT", wt)
    assert qa.lock_path() == primary.resolve() / "state" / "locks" / "quiet_alert.lock"
    fd = qa.hold()
    try:
        assert fd is not None and not (wt / "state").exists()
        monkeypatch.setattr(qa, "ROOT", primary)                  # production's copy cannot start beside it
        assert qa.hold() is None and qa.running()
        monkeypatch.setattr(singleton, "ROOT", primary)           # and keepalive's probe sees it
        assert singleton.held("quiet_alert") and singleton.main(["held", "quiet_alert"]) == 0
    finally:
        _unlock(fd)
        os.close(fd)
    assert not qa.running() and singleton.main(["held", "quiet_alert"]) == 1


def test_quiet_alert_fails_closed_on_a_broken_worktree(tmp_path, monkeypatch):
    _, wt = _linked_worktree(tmp_path)
    (wt / ".git").write_text("gitdir: ../nowhere/.git/worktrees/x\n", encoding="utf-8")
    monkeypatch.setattr(qa, "ROOT", wt)
    with pytest.raises(singleton.SharedRootError):
        qa.hold()                                                 # the loop does not start on a lonely lock
    assert qa.running() is False                                  # and the hourly backstop checks itself rather than trust a watcher
    assert not (wt / "state").exists()


def test_a_set_lock_path_is_used_as_given(tmp_path, monkeypatch):
    _, wt = _linked_worktree(tmp_path)
    monkeypatch.setattr(qa, "ROOT", wt)
    monkeypatch.setattr(qa, "LOCK", tmp_path / "mine.lock")
    assert qa.lock_path() == tmp_path / "mine.lock"
