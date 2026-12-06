"""W67: the kill-status mainnet block shows the loop halted while the fleet's GLOBAL_HALT holds it.

Since #665 the funded mainnet loop treats state/paper/GLOBAL_HALT like its own state/mainnet/HALT
(apex.live.mainnet.halt_in_place). The block read only state/mainnet/HALT, so it showed "not halted" while the loop was held.
"""
from __future__ import annotations

import json
import os

import pandas as pd
import pytest

from apex.app import kill_status as KS

NOW = pd.Timestamp("2026-12-05 12:15:00")


def _touch(path, ts: pd.Timestamp, text: str = "phone") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    epoch = ts.tz_localize("UTC").timestamp()
    os.utime(path, (epoch, epoch))


def _seed(root, *, own_halt_at=None, global_halt_at=None, started=None, alive_halt=None):
    mn = root / "state" / "mainnet"
    mn.mkdir(parents=True, exist_ok=True)
    (mn / "ARMED").write_text(json.dumps({"at": "2026-12-05T00:00:00", "by": "owner", "host": "tokyo-1"}), encoding="utf-8")
    alive = {"ran": (NOW - pd.Timedelta(minutes=1)).isoformat(), "pid": 1, "host": "tokyo-1", "status": "watched"}
    if started is not None:
        alive.update(started=started.isoformat(), halt=alive_halt)
    (mn / "alive.json").write_text(json.dumps(alive), encoding="utf-8")
    if own_halt_at is not None:
        _touch(mn / "HALT", own_halt_at, "owner")
    if global_halt_at is not None:
        _touch(root / "state" / "paper" / "GLOBAL_HALT", global_halt_at)


def test_no_halt_anywhere_is_not_halted(tmp_path):
    _seed(tmp_path)
    mn = KS.snapshot(tmp_path, now=NOW)["mainnet"]
    assert mn["halt"]["active"] is False and mn["halt"]["held_by"] == [] and mn["halt_held_by"] == []
    assert mn["global_halt"] == {"state": "absent", "set_at": None, "error": None}
    assert mn["fail_closed_unknown"] is False and mn["severity"] == "ok"


def test_global_halt_alone_shows_the_mainnet_loop_halted_and_acknowledged(tmp_path):
    gh_at = NOW - pd.Timedelta(minutes=8)
    _seed(tmp_path, global_halt_at=gh_at, started=NOW - pd.Timedelta(minutes=2), alive_halt=True)
    snap = KS.snapshot(tmp_path, now=NOW)
    mn = snap["mainnet"]
    assert not (tmp_path / "state" / "mainnet" / "HALT").exists()
    assert mn["halt"]["active"] is True and mn["halt"]["status"] == "acknowledged"
    assert mn["halt"]["held_by"] == ["fleet GLOBAL_HALT"] and mn["halt_held_by"] == ["fleet GLOBAL_HALT"]
    assert mn["halt"]["set_at"] == gh_at.isoformat(timespec="seconds")
    assert mn["global_halt"]["state"] == "active" and mn["global_halt"]["set_at"].startswith(gh_at.isoformat(timespec="seconds"))
    assert "fleet GLOBAL_HALT" in mn["summary"] and mn["severity"] == "ok"
    assert snap["unified"]["subsystems"]["mainnet"]["halt_active"] is True
    lines, _bad = KS.status_lines(tmp_path, now=NOW)
    assert any("fleet GLOBAL_HALT" in ln for ln in lines)


def test_global_halt_not_yet_read_is_pending_then_an_alarm(tmp_path):
    _seed(tmp_path, global_halt_at=NOW - pd.Timedelta(minutes=3))
    mn = KS.snapshot(tmp_path, now=NOW)["mainnet"]
    assert mn["halt"]["status"] == "pending" and mn["severity"] == "warn" and "fleet GLOBAL_HALT" in mn["summary"]
    _touch(tmp_path / "state" / "paper" / "GLOBAL_HALT", NOW - pd.Timedelta(minutes=14))
    mn = KS.snapshot(tmp_path, now=NOW)["mainnet"]
    assert mn["halt"]["status"] == "unacknowledged_alarm" and mn["severity"] == "critical"
    assert "fleet GLOBAL_HALT" in mn["summary"]


def test_both_flags_name_both_holders_and_date_from_the_earlier(tmp_path):
    own_at, gh_at = NOW - pd.Timedelta(minutes=30), NOW - pd.Timedelta(minutes=5)
    _seed(tmp_path, own_halt_at=own_at, global_halt_at=gh_at, started=NOW - pd.Timedelta(minutes=1), alive_halt=True)
    mn = KS.snapshot(tmp_path, now=NOW)["mainnet"]
    assert mn["halt"]["held_by"] == ["mainnet HALT", "fleet GLOBAL_HALT"]
    assert mn["halt"]["set_at"] == own_at.isoformat(timespec="seconds") and mn["halt"]["status"] == "acknowledged"


def test_own_halt_alone_is_unchanged(tmp_path):
    _seed(tmp_path, own_halt_at=NOW - pd.Timedelta(minutes=5), started=NOW - pd.Timedelta(minutes=1), alive_halt=True)
    mn = KS.snapshot(tmp_path, now=NOW)["mainnet"]
    assert mn["halt"]["held_by"] == ["mainnet HALT"] and mn["global_halt"]["state"] == "absent"
    assert mn["halt"]["status"] == "acknowledged" and mn["severity"] == "ok"


def test_global_halt_folder_holds_the_loop_too(tmp_path):
    _seed(tmp_path)
    (tmp_path / "state" / "paper" / "GLOBAL_HALT").mkdir(parents=True)       # mainnet._flag_present: os.stat succeeds -> held
    mn = KS.snapshot(tmp_path, now=NOW)["mainnet"]
    assert mn["halt"]["active"] is True and mn["halt"]["held_by"] == ["fleet GLOBAL_HALT"]


def test_unreadable_global_halt_fails_closed_as_halted(tmp_path, monkeypatch):
    _seed(tmp_path)
    target = os.fspath(tmp_path / "state" / "paper" / "GLOBAL_HALT")
    real_lstat = os.lstat

    def lstat(p, *a, **k):
        if os.fspath(p) == target:
            raise PermissionError(13, "denied", target)
        return real_lstat(p, *a, **k)

    monkeypatch.setattr(KS.os, "lstat", lstat)
    snap = KS.snapshot(tmp_path, now=NOW)
    mn = snap["mainnet"]
    assert mn["halt"]["active"] is True and mn["halt"]["status"] == "unknown"
    assert mn["halt"]["held_by"] == ["fleet GLOBAL_HALT (cannot be checked: fail closed)"]
    assert mn["global_halt"] == {"state": "unknown", "set_at": None, "error": "GLOBAL_HALT_PROBE_ERROR"}
    assert mn["fail_closed_unknown"] is True and mn["severity"] == "warn"
    assert "cannot be checked" in mn["summary"]
    assert "mainnet:GLOBAL_HALT" in snap["unified"]["unknown_targets"] and snap["unified"]["fail_closed_unknown"] is True


def test_unreadable_global_halt_never_hides_an_own_halt_alarm(tmp_path, monkeypatch):
    _seed(tmp_path, own_halt_at=NOW - pd.Timedelta(minutes=14))
    target = os.fspath(tmp_path / "state" / "paper" / "GLOBAL_HALT")
    real_lstat = os.lstat
    monkeypatch.setattr(KS.os, "lstat", lambda p, *a, **k: (_ for _ in ()).throw(OSError(5, "io", target))
                        if os.fspath(p) == target else real_lstat(p, *a, **k))
    mn = KS.snapshot(tmp_path, now=NOW)["mainnet"]
    assert mn["halt"]["status"] == "unacknowledged_alarm" and mn["severity"] == "critical"
    assert mn["halt"]["held_by"] == ["mainnet HALT", "fleet GLOBAL_HALT (cannot be checked: fail closed)"]


def test_symlinked_global_halt_fails_closed(tmp_path):
    _seed(tmp_path)
    real = tmp_path / "elsewhere"
    real.write_text("x", encoding="utf-8")
    link = tmp_path / "state" / "paper" / "GLOBAL_HALT"
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        link.symlink_to(real)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks need extra privileges on this host")
    mn = KS.snapshot(tmp_path, now=NOW)["mainnet"]
    assert mn["halt"]["active"] is True and mn["global_halt"]["error"] == "SYMLINK_FORBIDDEN" and mn["fail_closed_unknown"] is True
