"""W62 H-2 / E4 / E6 (Lane B): the Control Center's HALT and FLATTEN still land on a full disk, the listen backlog holds a burst, and a
kill-switch overflow slot never runs the pod-control or shutdown routes.

Temporary state folders only (the test_app fixtures): nothing here touches the real state/ or the network."""
from __future__ import annotations

import errno
import json
import os
from pathlib import Path

import pytest

from apex.app import controls as C
from apex.app import data as D
from apex.app import server as S
from tests.test_app import TOKEN, _req, root, server  # noqa: F401  (pytest fixtures)

OWNER_POST = {"X-APEX-Token": TOKEN, "Content-Type": "application/json"}


def _disk_full(monkeypatch, open_too: bool = False, audit_too: bool = True):
    """Every data write fails with ENOSPC (the .tmp is created empty first, as a real full disk does)."""
    def full_write(self, *a, **k):
        open(self, "wb").close()
        raise OSError(errno.ENOSPC, "No space left on device")
    monkeypatch.setattr(Path, "write_text", full_write)
    if audit_too:
        def full_audit(entry):
            raise OSError(errno.ENOSPC, "No space left on device")
        monkeypatch.setattr(C, "audit", full_audit)
    if open_too:
        real = os.open

        def full_open(path, flags, *a, **k):
            if flags & os.O_CREAT:
                raise OSError(errno.ENOSPC, "No space left on device")
            return real(path, flags, *a, **k)
        monkeypatch.setattr(os, "open", full_open)


@pytest.fixture
def fake_mainnet(tmp_path, monkeypatch):
    class FakeMainnet:
        HALT, FLATTEN = tmp_path / "mn" / "HALT", tmp_path / "mn" / "FLATTEN"
    FakeMainnet.HALT.parent.mkdir()
    monkeypatch.setattr(C, "_mn", lambda: FakeMainnet)
    return FakeMainnet


def _no_tmp(folder: Path):
    return not [p.name for p in folder.iterdir() if p.name.endswith(".tmp")]


@pytest.mark.parametrize("action,params,flag", [
    ("mainnet.halt", {"value": True}, "HALT"),
    ("mainnet.flatten", {"value": True, "confirm": "FLATTEN MAINNET"}, "FLATTEN"),
])
def test_mainnet_halt_and_flatten_land_on_a_full_disk(root, fake_mainnet, monkeypatch, action, params, flag):
    _disk_full(monkeypatch)
    res = C.execute(action, params)
    p = getattr(fake_mainnet, flag)
    assert res["ok"], res
    assert p.exists() and p.read_bytes() == b""                       # the empty flag: every loop checks only that it exists
    assert _no_tmp(p.parent)                                          # the 0-byte .tmp is cleaned up
    assert res["audit"].startswith("not written")                    # the owner learns the audit line was lost


@pytest.mark.parametrize("action,params,flag", [
    ("runner.halt", {"target": "stack_max", "value": True}, "HALT"),
    ("runner.flatten", {"target": "stack_max", "value": True, "confirm": "FLATTEN stack_max"}, "FLATTEN"),
])
def test_runner_halt_and_flatten_land_on_a_full_disk(root, monkeypatch, action, params, flag):
    _disk_full(monkeypatch, audit_too=False)
    res = C.execute(action, params)
    p = D.EXEC / "stack_max" / flag
    assert res["ok"] and p.exists() and _no_tmp(p.parent), res


def test_never_reports_a_halt_that_is_not_on_disk(root, fake_mainnet, monkeypatch):
    _disk_full(monkeypatch, open_too=True)
    res = C.execute("mainnet.halt", {"value": True})
    assert not res["ok"] and not fake_mainnet.HALT.exists() and _no_tmp(fake_mainnet.HALT.parent)


def test_a_flag_set_meanwhile_counts_as_set(root, fake_mainnet, monkeypatch):
    def racing_write(self, *a, **k):
        fake_mainnet.HALT.write_bytes(b"other writer\n")              # another HALT lands while this one hits the full disk
        raise OSError(errno.ENOSPC, "No space left on device")
    monkeypatch.setattr(Path, "write_text", racing_write)
    assert C.execute("mainnet.halt", {"value": True})["ok"]
    assert fake_mainnet.HALT.read_bytes() == b"other writer\n"        # create-only: never truncates another writer's flag


def test_a_halt_already_set_is_never_rewritten_or_lifted(root, fake_mainnet, monkeypatch):
    fake_mainnet.HALT.write_text("owner note\n")
    _disk_full(monkeypatch)
    assert C.execute("mainnet.halt", {"value": True})["ok"]
    assert fake_mainnet.HALT.read_text() == "owner note\n"


def test_other_flags_still_fail_closed_on_a_full_disk(root, monkeypatch):
    """Only HALT/FLATTEN get the empty-file fallback; FORCE/RESTART report the failure as before and leave no .tmp."""
    _disk_full(monkeypatch, audit_too=False)
    for action in ("testnet.force", "testnet.restart"):
        res = C.execute(action, {})
        assert not res["ok"] and res["error"] == "OSError", (action, res)
    assert not (D.TESTNET / "FORCE").exists() and not (D.TESTNET / "RESTART").exists() and _no_tmp(D.TESTNET)


def test_listen_backlog_is_128():
    assert S.App.request_queue_size == 128


def test_kill_overflow_slot_refuses_pod_control_and_shutdown_but_not_halt(server, monkeypatch):
    """In production only /api/control and the Telegram relay are ever given an overflow slot; these two refuse it anyway (defence in
    depth). Forced here for every request, the same slot still lets HALT through."""
    orig = server.after_headers
    monkeypatch.setattr(server, "after_headers", lambda sock, owner, kill_ok: (orig(sock, owner, kill_ok), "kill")[1])
    called = []
    from apex.fund import pod_governance as PG
    monkeypatch.setattr(PG, "update_pod_control", lambda *a, **k: called.append(k) or {"stack_id": "x", "after": {}})
    busy = {"ok": False, "error": "server busy: only HALT, FLATTEN and disarm get through right now"}
    code, out, _ = _req(server, "/api/pods/control", "POST", {"stack_id": "x", "halted": False}, OWNER_POST)
    assert code == 503 and json.loads(out) == busy and not called
    code, out, _ = _req(server, "/api/shutdown", "POST", {"restart": False}, OWNER_POST)
    assert code == 503 and json.loads(out) == busy and not (D.STATE / "app" / "APP_OFF").exists()
    code, out, _ = _req(server, "/api/control", "POST", {"action": "runner.halt", "params": {"target": "paper", "value": True}}, OWNER_POST)
    assert code == 200 and json.loads(out)["ok"] and (D.EXEC / "paper" / "HALT").exists()
