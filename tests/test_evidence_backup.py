"""What the nightly evidence copy takes from state/ and what it must leave (scripts/evidence_backup.py)."""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location("evidence_backup", Path("scripts/evidence_backup.py"))
eb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(eb)


@pytest.mark.parametrize("rel", ["app/token", "app/viewers.json", "app/remote.json", "app/alerts.json", "app/Token", "APP/ALERTS.JSON"])
def test_the_control_centers_credentials_are_never_copied(rel):
    """Security review, 2026-11-18: the copy of 2026-11-17 committed the owner token (it authorises halt, flatten and arm), the team's
    view-only links and the remote-access host to the evidence branch. Nothing excluded them."""
    assert not eb.wanted(Path(rel))


@pytest.mark.parametrize("rel", ["app/desk.json", "app/audit.jsonl", "app/equity_log.jsonl", "fund/token_unlocks.json", "fund/hl_shadow/unlock_hl_daily.parquet",
                                 "app/jobs/20261117T110728-tests_all.log", "mainnet/dry_run.json", "mainnet/readiness.json", "fund/dynamic/day.json"])
def test_the_exclusion_is_those_exact_files_and_evidence_with_a_similar_name_is_still_copied(rel):
    assert eb.wanted(Path(rel))


@pytest.mark.parametrize("rel", ["testnet/run.ps1", "mainnet/run.ps1", "hl_core_exec/stack_combo/testnet/testnet_status.json", "locks/mainnet.lock",
                                 "app/.env", "x/secret_notes.txt", "mainnet/agent.key"])
def test_what_was_already_left_out_still_is(rel):
    assert not eb.wanted(Path(rel))


def test_a_plan_over_a_state_folder_leaves_the_credentials_and_takes_the_rest(tmp_path):
    for rel in ("app/token", "app/viewers.json", "app/remote.json", "app/alerts.json", "app/desk.json", "fund/summary.json"):
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x", encoding="utf-8")
    keep, big = eb.plan(tmp_path)
    assert sorted(r.as_posix() for r, _ in keep) == ["app/desk.json", "fund/summary.json"] and big == []


# ------------------------------------------------------------------------------------------------ the push, its safeguards and its status
import json
import subprocess
from datetime import datetime, timedelta, timezone

UTC = timezone.utc
KEYS = {"ok", "at", "day", "files", "skipped", "refused", "error", "last_ok_at", "baseline"}


def _git(*args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A trading checkout whose origin is a local bare repository, and an empty evidence folder. No network."""
    origin = tmp_path / "origin.git"
    _git("init", "--bare", "-b", "main", str(origin), cwd=tmp_path)
    checkout = tmp_path / "apex"
    checkout.mkdir()
    _git("init", "-b", "main", cwd=checkout)
    _git("remote", "add", "origin", str(origin), cwd=checkout)
    _git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "--allow-empty", "-m", "code", cwd=checkout)
    monkeypatch.setattr(eb, "ROOT", checkout)
    monkeypatch.setattr(eb, "DEST", tmp_path / "evidence")
    monkeypatch.delenv("APEX_EVIDENCE_REMOTE", raising=False)
    return {"origin": origin, "root": checkout, "dest": tmp_path / "evidence"}


def _files(root: Path, n: int, prefix: str = "ledger/day"):
    for i in range(n):
        p = root / "state" / f"{prefix}{i}.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"line {i}\n", encoding="utf-8")


def _pushed(world) -> list:
    out = subprocess.run(["git", "--git-dir", str(world["origin"]), "ls-tree", "-r", "--name-only", "evidence"], capture_output=True, text=True)
    return out.stdout.split() if out.returncode == 0 else []


NOW = datetime(2026, 11, 18, 2, 0, 30, tzinfo=UTC)


def test_a_push_writes_the_status_contract_and_the_manifest(world):
    _files(world["root"], 10)
    rec = eb.push(NOW)
    assert set(rec) == KEYS and rec["ok"] is True and rec["files"] == 10 and rec["skipped"] == [] and rec["refused"] is None and rec["error"] is None
    assert rec["at"] == "2026-11-18T02:00:30+00:00" and rec["day"] == "2026-11-18" and rec["last_ok_at"] == rec["at"] and rec["baseline"] is None
    assert json.loads((world["root"] / "state" / "app" / "backup_status.json").read_text()) == rec
    assert "manifest.json" in _pushed(world) and sum(1 for p in _pushed(world) if p.startswith("state/")) == 10
    assert "state/app/backup_status.json" not in _pushed(world)           # its own status is not copied: it changes on every try


def test_a_file_over_50_mb_is_reported_and_the_run_fails(world, monkeypatch):
    _files(world["root"], 3)
    monkeypatch.setattr(eb, "MAX_BYTES", 10)
    (world["root"] / "state" / "fund").mkdir(parents=True)
    (world["root"] / "state" / "fund" / "big.parquet").write_bytes(b"x" * 64)
    rec = eb.push(NOW)
    assert rec["ok"] is False and rec["skipped"] == [{"path": "state/fund/big.parquet", "mb": 0.0}]
    assert "over 50 MB" in rec["error"] and "state/fund/big.parquet" in rec["error"]
    assert sum(1 for p in _pushed(world) if p.startswith("state/")) == 3     # the rest is still copied
    assert rec["last_ok_at"] is None


def test_an_emptied_state_is_refused_and_nothing_is_deleted_from_the_copy(world):
    _files(world["root"], 10)
    assert eb.push(NOW)["ok"]
    for p in list((world["root"] / "state" / "ledger").iterdir())[:3]:     # 7 of 10 left: a 30 % drop
        p.unlink()
    rec = eb.push(NOW + timedelta(hours=1))
    assert rec["ok"] is False and rec["baseline"] == 10 and "drop of 30%" in rec["refused"] and "BACKUP_FORCE" in rec["refused"]
    assert sum(1 for p in _pushed(world) if p.startswith("state/")) == 10
    assert rec["last_ok_at"] == NOW.isoformat(timespec="seconds")          # carried over from the last good copy
    # BACKUP_FORCE lets a real drop through once, and is removed afterwards
    force = world["root"] / "state" / "app" / "BACKUP_FORCE"
    force.write_text("", encoding="utf-8")
    rec = eb.push(NOW + timedelta(hours=2))
    assert rec["ok"] and sum(1 for p in _pushed(world) if p.startswith("state/")) == 7 and not force.exists()


def test_a_small_drop_is_not_refused(world):
    _files(world["root"], 10)
    assert eb.push(NOW)["ok"]
    for p in list((world["root"] / "state" / "ledger").iterdir())[:2]:     # 20 %: the limit itself passes
        p.unlink()
    assert eb.push(NOW + timedelta(hours=1))["ok"]


def test_a_new_pc_with_an_empty_state_cannot_mirror_its_emptiness_onto_the_copy(world, tmp_path, monkeypatch):
    """The case the check is for: a restore onto a new PC where state/ has not been copied back yet. The new PC's evidence folder is
    created from the pushed branch, manifest included, before anything is compared."""
    _files(world["root"], 10)
    assert eb.push(NOW)["ok"]
    monkeypatch.setattr(eb, "DEST", tmp_path / "evidence_on_new_pc")
    import shutil
    shutil.rmtree(world["root"] / "state")
    (world["root"] / "state" / "app").mkdir(parents=True)
    rec = eb.push(NOW + timedelta(days=1))
    assert rec["refused"] and rec["baseline"] == 10 and rec["files"] == 0
    assert sum(1 for p in _pushed(world) if p.startswith("state/")) == 10


def test_a_handed_over_pc_does_not_push(world):
    _files(world["root"], 4)
    (world["root"] / "state" / "HANDED_OVER.json").write_text("{}", encoding="utf-8")
    rec = eb.push(NOW)
    assert rec["ok"] is False and "handed over" in rec["refused"] and _pushed(world) == []


def test_a_failed_push_is_recorded_without_the_remote_address(world, monkeypatch):
    _files(world["root"], 2)
    monkeypatch.setenv("APEX_EVIDENCE_REMOTE", "https://user:tok3n@127.0.0.1:9/x.git")
    rec = eb.push(NOW)
    assert rec["ok"] is False and rec["error"] and "tok3n" not in json.dumps(rec)


@pytest.mark.parametrize("status,now,expected", [
    ({}, NOW, True),                                                                                       # never tried
    ({}, NOW.replace(hour=1, minute=59), False),                                                           # before 02:00 UTC
    ({"ok": True, "day": "2026-11-18", "at": "2026-11-18T02:00:30+00:00"}, NOW + timedelta(hours=5), False),   # today's copy is done
    ({"ok": True, "day": "2026-11-17", "at": "2026-11-17T02:00:30+00:00"}, NOW, True),                     # yesterday's: due again
    ({"ok": False, "day": "2026-11-18", "at": "2026-11-18T02:00:30+00:00"}, NOW + timedelta(minutes=45), False),  # failed, retried hourly
    ({"ok": False, "day": "2026-11-18", "at": "2026-11-18T02:00:30+00:00"}, NOW + timedelta(minutes=58), True),
    ({"ok": False, "at": "garbage"}, NOW, True),
])
def test_it_is_due_from_two_until_the_days_copy_succeeded_at_most_hourly(status, now, expected):
    assert eb.due(status, now) is expected


def test_if_due_is_silent_when_nothing_is_due_and_does_not_rewrite_the_status(world, monkeypatch, capsys):
    status = world["root"] / "state" / "app" / "backup_status.json"
    status.parent.mkdir(parents=True)
    today = datetime.now(UTC)
    rec = {"ok": True, "day": today.strftime("%Y-%m-%d"), "at": today.isoformat(timespec="seconds")}
    status.write_text(json.dumps(rec), encoding="utf-8")
    assert eb.main(["--push", "--if-due"]) == 0
    assert capsys.readouterr().out == "" and json.loads(status.read_text()) == rec


def test_a_second_copy_while_one_runs_does_nothing(world):
    lock = world["root"] / "state" / "locks" / "evidence_backup.lock"
    lock.parent.mkdir(parents=True)
    lock.write_text("1 now", encoding="utf-8")
    assert eb.main(["--push", "--if-due"]) in (0,) and not (world["root"] / "state" / "app" / "backup_status.json").exists()
    assert eb.main(["--push"]) == 1


def test_keepalive_hands_every_run_to_the_script_and_never_on_a_handed_over_pc():
    src = Path("scripts/keepalive.ps1").read_text(encoding="utf-8")
    assert "scripts\\evidence_backup.py --push --if-due >> reports\\evidence\\" in src
    assert "if ($utc.Hour -ge 2 -and -not $handedOver) {" in src
    assert "-not (Test-Path $evidenceOut)" not in src                    # the old once-a-day rule: a failed 02:00 meant no copy that day


def test_git_never_waits_for_a_password_and_never_hangs(world, monkeypatch):
    """Review, 2026-11-18: from a scheduled task a credential prompt would wait for ever, holding the lock and every later try. Network
    calls give up below 1 kB/s for a minute; a call past the timeout is killed with its helpers (taskkill /T on Windows)."""
    seen = []
    real = subprocess.Popen

    def spy(cmd, **kw):
        seen.append((cmd, kw))
        return real(cmd, **kw)
    monkeypatch.setattr(eb.subprocess, "Popen", spy)
    eb.git("--version", cwd=world["root"])
    eb.git("ls-remote", "--heads", str(world["origin"]), cwd=world["root"], check=False)
    (local, kw), (remote, _) = seen
    assert kw["env"]["GIT_TERMINAL_PROMPT"] == "0" and kw["env"]["GCM_INTERACTIVE"] == "never" and kw["stdin"] == subprocess.DEVNULL
    assert "http.lowSpeedLimit=1000" not in local and remote[:6] == ["git", "-c", "http.lowSpeedLimit=1000", "-c", "http.lowSpeedTime=60", "ls-remote"]

    killed = []

    class Hung:
        pid = 4242
        returncode = None

        def __init__(self, cmd, **kw):
            self.cmd, self.calls = cmd, 0

        def communicate(self, timeout=None):
            self.calls += 1
            if self.calls == 1:
                assert timeout == eb.GIT_TIMEOUT_S == 600
                raise subprocess.TimeoutExpired(self.cmd, timeout)
            return "", ""

    monkeypatch.setattr(eb.subprocess, "Popen", Hung)
    monkeypatch.setattr(eb, "_kill_tree", lambda p: killed.append(p.pid))
    _files(world["root"], 2)
    rec = eb.push(NOW)
    assert rec["ok"] is False and "no answer in 600 s" in rec["error"] and killed == [4242]


def test_on_windows_the_whole_tree_is_killed(monkeypatch):
    ran = []
    monkeypatch.setattr(eb.os, "name", "nt")
    monkeypatch.setattr(eb.subprocess, "run", lambda cmd, **kw: ran.append(cmd))

    class P:
        pid = 77
    eb._kill_tree(P())
    assert ran == [["taskkill", "/T", "/F", "/PID", "77"]]
