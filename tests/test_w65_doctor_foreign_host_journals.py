"""W65: readiness doctor advisory check owner_foreign_host_journals (state/ copied between machines).

The doctor never imports apex.live at runtime, so it restates host_stamp's host-id rule; this TEST imports apex.live.host_stamp and
pins the doctor's copy equal to it. The check is advisory, never FAIL, read-only, and prints journal names and counts only.
"""
from __future__ import annotations

import json
import socket
from pathlib import Path

import pytest

from apex import full_app_readiness_doctor as DOC
from apex import readiness_doctor_w62 as W62
from apex.live import host_stamp as HS

CID = "owner_foreign_host_journals"
CARRY = "state/bn_hl_pair/production/journal.jsonl"
SECRET_ROW_TEXT = "sk-ant-" + "Q" * 30


def _write_rows(root: Path, rel: str, rows: list) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"".join((r if isinstance(r, bytes) else json.dumps(r).encode()) + b"\n" for r in rows))
    return p


def _run(root: Path, env: dict | None = None) -> tuple[dict, list[str]]:
    actions: list[str] = []
    chk = W62.check_owner_foreign_host_journals(root, actions, {"APEX_HOST_ID": "machine-A"} if env is None else env)
    assert chk["check_id"] == CID and chk["hard"] is False and chk["status"] != DOC.STATUS_FAIL
    return chk, actions


# ---------------------------------------------------------------------------
# host id: the doctor's rule == apex.live.host_stamp.host_id() (and the shared contract constants)
# ---------------------------------------------------------------------------

HOSTNAMES = ("machine-A", "Tokyo-1", "box.example.internal", "BOX.Example.Internal")
ENVS = (
    {}, {"APEX_HOST_ID": "machine-A"}, {"APEX_HOST_ID": " pc "}, {"APEX_HOST_ID": "\ttokyo-1\n"}, {"APEX_HOST_ID": "Tokyo-1"},
    {"APEX_HOST_ID": ""}, {"APEX_HOST_ID": "   "}, {"APEX_HOST_ID": "node.example.internal"}, {"APEX_HOST_ID": "apex-server"},
    {"OTHER": "x"},
)


@pytest.mark.parametrize("hostname", HOSTNAMES)
@pytest.mark.parametrize("env", ENVS)
def test_doctor_host_id_equals_host_stamp_host_id(monkeypatch, env, hostname):
    monkeypatch.setattr(socket, "gethostname", lambda: hostname)
    assert W62.host_id(env) == HS.host_id(env)


def test_doctor_host_id_default_env_equals_host_stamp(monkeypatch):
    monkeypatch.setenv("APEX_HOST_ID", " machine-Z ")
    assert W62.host_id() == HS.host_id() == "machine-Z"
    monkeypatch.delenv("APEX_HOST_ID")
    assert W62.host_id() == HS.host_id() == socket.gethostname()


def test_contract_constants_pinned_to_host_stamp():
    assert W62.HOST_FIELD == HS.HOST_FIELD
    assert W62.SHARED_HOST_IDS == HS.SHARED_HOST_IDS


def test_stamped_journal_paths_are_the_carry_executors_defaults():
    from apex.carry_exec import executor as X
    from apex.carry_exec import live_runner as LR
    carry = {f"{d.as_posix()}/{X.JOURNAL}" for d in LR.DEFAULT_STATE_DIRS.values()}
    carry |= {f"state/bn_hl_pair/{env}/{X.JOURNAL}" for env in ("testnet", "production")}   # scripts/run_bn_hl_pair.py
    assert set(W62.STAMPED_JOURNALS) == carry


# ---------------------------------------------------------------------------
# The check
# ---------------------------------------------------------------------------

def test_no_state_folder_passes_without_scanning(tmp_path: Path):
    chk, actions = _run(tmp_path)
    assert chk["status"] == DOC.STATUS_PASS and chk["details"]["state_present"] is False and actions == []
    assert "fresh worktree" in chk["detail"]


def test_state_without_journals_passes(tmp_path: Path):
    (tmp_path / "state").mkdir()
    chk, _ = _run(tmp_path)
    assert chk["status"] == DOC.STATUS_PASS and chk["details"]["journals_scanned"] == []


def test_same_host_rows_pass(tmp_path: Path):
    _write_rows(tmp_path, CARRY, [{"k": "intent", "cloid": "c1", "host": "machine-A", "boot_id": "b1"},
                                  {"k": "outcome", "host": " machine-A "}, {"k": "baseline"}])
    chk, actions = _run(tmp_path)
    assert chk["status"] == DOC.STATUS_PASS and actions == []
    assert chk["details"]["journals_scanned"] == [CARRY] and chk["details"]["foreign_rows"] == {}
    assert "2 stamped row(s), 0 from another machine" in chk["detail"]


def test_other_host_rows_warn_with_names_and_counts_only(tmp_path: Path):
    _write_rows(tmp_path, CARRY, [
        {"k": "intent", "cloid": "c1", "host": "other-host", "note": SECRET_ROW_TEXT},
        {"k": "intent", "cloid": "c2", "host": "machine-A"},
        {"kind": "submit", "body": {"host": "other-host", "cloid": "0xabc"}},           # router envelope
        {"event": "INTENT", "data": {"host": 7}},                                       # not a name: never this machine's
        {"k": "baseline"},                                                              # unstamped: not counted
    ])
    _write_rows(tmp_path, "state/carry_live/paper/journal.jsonl", [{"host": "machine-A"}])
    chk, actions = _run(tmp_path)
    assert chk["status"] == DOC.STATUS_WARN
    assert chk["details"]["foreign_rows"] == {CARRY: 3}
    assert chk["details"]["journals_scanned"] == [CARRY, "state/carry_live/paper/journal.jsonl"]
    assert f"{CARRY}: 3 row(s) stamped by another machine" in chk["detail"]
    blob = json.dumps(chk)
    assert "other-host" not in blob and SECRET_ROW_TEXT not in blob and "0xabc" not in blob and "c1" not in blob
    assert len(actions) == 1 and "FOREIGN_ORDER" in actions[0]


def test_host_comparison_is_exact_like_the_readers(tmp_path: Path):
    _write_rows(tmp_path, CARRY, [{"host": "Machine-A"}, {"host": "machine-a.example.internal"}])
    chk, _ = _run(tmp_path)
    assert chk["status"] == DOC.STATUS_WARN and chk["details"]["foreign_rows"] == {CARRY: 2}


def test_hostname_fallback_when_no_env(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(socket, "gethostname", lambda: "box-1")
    _write_rows(tmp_path, CARRY, [{"host": "box-1"}])
    assert _run(tmp_path, env={})[0]["status"] == DOC.STATUS_PASS
    monkeypatch.setattr(socket, "gethostname", lambda: "box-2")
    assert _run(tmp_path, env={})[0]["status"] == DOC.STATUS_WARN


def test_shared_own_name_counts_own_stamp_as_none(tmp_path: Path):
    _write_rows(tmp_path, CARRY, [{"host": "apex-server"}])
    chk, _ = _run(tmp_path, env={"APEX_HOST_ID": "apex-server"})
    assert chk["status"] == DOC.STATUS_PASS and chk["details"]["host_id_shared_or_empty"] is True
    _write_rows(tmp_path, CARRY, [{"host": "apex-server"}, {"host": "machine-B"}])
    chk, _ = _run(tmp_path, env={"APEX_HOST_ID": "apex-server"})
    assert chk["status"] == DOC.STATUS_WARN and chk["details"]["foreign_rows"] == {CARRY: 1}


def test_corrupt_lines_are_skipped_and_unreadable_journal_is_soft(tmp_path: Path):
    _write_rows(tmp_path, CARRY, [b"{not json", b"[1, 2]", b"\xff\xfe", {"host": "machine-A"}, b'{"host": "other-host"'])
    chk, _ = _run(tmp_path)
    assert chk["status"] == DOC.STATUS_PASS and chk["details"]["foreign_rows"] == {}
    (tmp_path / "state" / "carry_live" / "production" / "journal.jsonl").mkdir(parents=True)   # a folder, not a file
    chk, _ = _run(tmp_path)
    assert chk["status"] == DOC.STATUS_PASS and chk["details"]["unreadable"] == ["state/carry_live/production/journal.jsonl"]
    assert "1 unreadable (skipped)" in chk["detail"]


def test_bounded_work_caps_lines_and_skips_oversized_lines(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(W62, "JOURNAL_MAX_LINES", 3)
    _write_rows(tmp_path, CARRY, [{"host": "machine-A"}] * 3 + [{"host": "other-host"}] * 5)
    chk, _ = _run(tmp_path)
    assert chk["status"] == DOC.STATUS_PASS and chk["details"]["truncated"] == [CARRY]
    monkeypatch.setattr(W62, "JOURNAL_MAX_LINES", 100)
    monkeypatch.setattr(W62, "JOURNAL_MAX_LINE_BYTES", 64)
    _write_rows(tmp_path, CARRY, [{"host": "other-host", "pad": "x" * 500}, {"host": "other-host"}, {"host": "machine-A"}])
    chk, _ = _run(tmp_path)
    assert chk["details"]["foreign_rows"] == {CARRY: 1} and chk["details"]["truncated"] == []


def test_read_only(tmp_path: Path):
    p = _write_rows(tmp_path, CARRY, [{"host": "other-host"}])
    before = (p.read_bytes(), p.stat().st_mtime_ns)
    _run(tmp_path)
    assert (p.read_bytes(), p.stat().st_mtime_ns) == before
    assert sorted(x.relative_to(tmp_path).as_posix() for x in tmp_path.rglob("*")) == [
        "state", "state/bn_hl_pair", "state/bn_hl_pair/production", CARRY]


def test_wired_into_owner_posture_group(tmp_path: Path):
    _write_rows(tmp_path, CARRY, [{"host": "other-host"}])
    out = W62.run_w62_checks(tmp_path, [], env={"APEX_HOST_ID": "machine-A"}, now=0.0, disk_usage=lambda _p: None)
    ids = [c["check_id"] for c in out["owner_posture"]]
    assert ids[-1] == CID and next(c for c in out["owner_posture"] if c["check_id"] == CID)["status"] == DOC.STATUS_WARN
