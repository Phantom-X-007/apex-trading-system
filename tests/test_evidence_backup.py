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


@pytest.mark.parametrize("rel", ["testnet/run.ps1", "mainnet/run.ps1", "testnet/gear.txt", "locks/mainnet.lock",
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

import numpy as np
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


# ------------------------------------------------------------------------------------------------ audit Y08 and Y09 (2026-11-21)
RECORDS = ["hl_core_exec/stack_core/testnet/journal.jsonl", "hl_core_exec/stack_core/testnet/testnet_fills.jsonl", "hl_core_exec/stack_core/testnet/owned.json",
           "hl_core_exec/stack_core/testnet/reconcile.json", "hl_core_exec/stack_core/testnet/inflight.jsonl", "hl_core_exec/stack_core/testnet/exch_stops.json",
           "hl_core_exec/stack_core/testnet_fills.jsonl", "hl_core_exec/stack_combo/testnet/testnet_status.json"]
# Every file the handover (docs/TEAMMATE_HANDOVER.md, section 1) says holds a key, copies of them, and key-like files dropped into the
# testnet records' own folders, where the old blanket rule used to catch them.
SECRETS = ["testnet/run.ps1", "mainnet/run.ps1", "app/token", "app/token.bak", "app/token_2026-11-17", "app/viewers.json", "app/remote.json",
           "x/agent.key", "mainnet/agent.KEY", "hl_core_exec/stack_core/testnet/run.ps1", "hl_core_exec/stack_core/testnet/run.ps1.bak",
           "hl_core_exec/stack_core/testnet/hl.key", "hl_core_exec/stack_core/testnet/.env", "hl_core_exec/stack_core/testnet/testnet.env.old",
           "hl_core_exec/stack_core/testnet/wallet.pem", "testnet/gear.txt", "testnet/keepalive.log"]
MARK = "KEY-MATERIAL-0xdeadbeef"


@pytest.mark.parametrize("rel", RECORDS)
def test_the_testnet_runners_records_are_copied(rel):
    """Y08: until 2026-11-21 any "testnet" in the path was refused, so the only record of real fills never left the PC."""
    assert eb.wanted(Path(rel))


@pytest.mark.parametrize("rel", SECRETS)
def test_no_key_file_the_handover_lists_is_ever_wanted(rel):
    assert not eb.wanted(Path(rel))


def test_a_push_over_a_tree_with_every_key_file_copies_the_records_and_no_key(world):
    """The whole path, not only wanted(): every key-like file holds a marker, and the marker appears nowhere in what reached the remote."""
    for rel in RECORDS:
        p = world["root"] / "state" / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text('{"fill": 1}\n', encoding="utf-8")
    for rel in SECRETS:
        p = world["root"] / "state" / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"$env:HL_TESTNET_KEY = '{MARK}'\n", encoding="utf-8")
    rec = eb.push(NOW)
    assert rec["ok"] is True and rec["files"] == len(RECORDS)
    assert sorted(p for p in _pushed(world) if p.startswith("state/")) == sorted(f"state/{r}" for r in RECORDS)
    every_blob = subprocess.run(["git", "--git-dir", str(world["origin"]), "log", "-p", "--all", "--format=%H"], capture_output=True, text=True, check=True).stdout
    assert '{"fill": 1}' in every_blob and MARK not in every_blob


def _ledger(world, mb: float) -> bytes:
    p = world["root"] / "state" / "ledger" / "ledger.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    line = b'{"seq": %d, "book": "hl_core", "net": 0.000123, "prev": "ab12cd34ef56", "hash": "0f1e2d3c4b5a6978"}\n'
    body = b"".join(line % i for i in range(int(mb * 2**20 / len(line)) + 1))
    p.write_bytes(body)
    return body


def test_a_ledger_over_50_mb_is_copied_compressed_and_the_run_is_ok(world):
    """Y09: the ledger grows about 0.34 MiB a day; from about 2027-04 it would have been left out of every copy, every day."""
    _files(world["root"], 3)
    body = _ledger(world, 51)
    assert len(body) > eb.MAX_BYTES
    rec = eb.push(NOW)
    assert rec["ok"] is True and rec["skipped"] == [] and rec["error"] is None and rec["files"] == 4
    pushed = _pushed(world)
    assert "state/ledger/ledger.jsonl.evidence.gz" in pushed and "state/ledger/ledger.jsonl" not in pushed
    man = json.loads((world["dest"] / "manifest.json").read_text())
    assert man["compressed"] == ["ledger/ledger.jsonl"] and man["files"] == 4
    import gzip
    assert gzip.decompress((world["dest"] / "state" / "ledger" / "ledger.jsonl.evidence.gz").read_bytes()) == body
    # unchanged state: the same compressed bytes, so no new commit
    head = _git("--git-dir", str(world["origin"]), "rev-parse", "evidence", cwd=world["root"]).stdout
    assert eb.push(NOW + timedelta(hours=1))["ok"]
    assert _git("--git-dir", str(world["origin"]), "rev-parse", "evidence", cwd=world["root"]).stdout == head


def test_a_restore_unpacks_the_compressed_ledger_to_its_own_name(world, tmp_path):
    body = _ledger(world, 51)
    assert eb.push(NOW)["ok"]
    clone = tmp_path / "apex-evidence"
    _git("clone", "-q", "-b", "evidence", str(world["origin"]), str(clone), cwd=tmp_path)
    import shutil
    restored = tmp_path / "new_pc" / "apex" / "state"                     # RUNBOOK step 5: state alone is copied out, the manifest stays behind
    shutil.copytree(clone / "state", restored)
    assert not (restored.parent / "manifest.json").exists() and not (restored / "manifest.json").exists()
    assert eb.main(["--unpack", str(restored)]) == 0
    assert (restored / "ledger" / "ledger.jsonl").read_bytes() == body
    assert not (restored / "ledger" / "ledger.jsonl.evidence.gz").exists()
    assert eb.unpack(restored) == []                                       # a second run finds nothing left to do


def test_a_file_still_over_the_cap_compressed_or_next_to_a_real_gz_is_left_out_and_fails(world, monkeypatch):
    monkeypatch.setattr(eb, "MAX_BYTES", 1000)
    _files(world["root"], 2)
    (world["root"] / "state" / "fund").mkdir(parents=True)
    (world["root"] / "state" / "fund" / "noise.bin").write_bytes(np.random.default_rng(1).bytes(5000))    # does not compress
    (world["root"] / "state" / "fund" / "log.txt").write_bytes(b"a" * 5000)                               # would compress, but
    (world["root"] / "state" / "fund" / "log.txt.evidence.gz").write_bytes(b"its own file")               # its packed name is taken
    rec = eb.push(NOW)
    assert rec["ok"] is False and sorted(s["path"] for s in rec["skipped"]) == ["state/fund/log.txt", "state/fund/noise.bin"]
    assert (world["dest"] / "state" / "fund" / "log.txt.evidence.gz").read_bytes() == b"its own file"
