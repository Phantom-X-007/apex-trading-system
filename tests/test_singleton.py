import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from apex import singleton

REPO = Path(__file__).resolve().parents[1]


def test_a_second_copy_cannot_take_a_held_loop_lock_and_a_released_one_is_free(tmp_path):
    first = singleton.hold("stack_testnet", tmp_path)
    assert first is not None
    assert singleton.hold("stack_testnet", tmp_path) is None
    assert singleton.held("stack_testnet", tmp_path)
    assert not singleton.held("fast_watch", tmp_path)             # each loop has its own lock
    assert (tmp_path / "state" / "locks" / "stack_testnet.pid").read_text(encoding="utf-8").strip().isdigit()
    first.release()
    first.release()                                               # twice is harmless
    assert not singleton.held("stack_testnet", tmp_path)
    assert not singleton.held("stack_testnet", tmp_path)          # checking does not leave it taken


def test_the_lock_is_seen_from_another_process_and_goes_with_it(tmp_path):
    code = ("import sys; from pathlib import Path; from apex import singleton; "
            "h = singleton.hold('hl_outcomes_trades', Path(sys.argv[1])); print('held' if h else 'busy', flush=True); sys.stdin.read()")
    p = subprocess.Popen([sys.executable, "-c", code, str(tmp_path)], cwd=REPO, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert p.stdout.readline().strip() == "held"
        assert singleton.held("hl_outcomes_trades", tmp_path)
        assert singleton.hold("hl_outcomes_trades", tmp_path) is None
    finally:
        p.stdin.close()
        p.wait(timeout=30)
    assert not singleton.held("hl_outcomes_trades", tmp_path)     # the process ended, so the lock went with it


def test_a_loop_that_finds_its_lock_taken_exits_with_code_3(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(singleton, "ROOT", tmp_path)
    h = singleton.hold_or_exit("fast_watch")
    with pytest.raises(SystemExit) as e:
        singleton.hold_or_exit("fast_watch")
    assert e.value.code == 3 and "another copy of fast_watch" in capsys.readouterr().out
    h.release()


def test_unknown_names_and_bad_cli_arguments_are_refused(tmp_path, monkeypatch):
    with pytest.raises(ValueError):
        singleton.hold("anything", tmp_path)
    monkeypatch.setattr(singleton, "ROOT", tmp_path)
    assert singleton.main(["held"]) == 2
    assert singleton.main(["held", "nope"]) == 2
    assert singleton.main(["held", "stack_testnet"]) == 1
    h = singleton.hold("stack_testnet")
    assert singleton.main(["held", "stack_testnet"]) == 0
    h.release()


def test_the_loops_take_their_lock_before_anything_else_runs():
    for path, name in (("apex/live/stack_testnet.py", "stack_testnet"), ("apex/live/fast_watch.py", "fast_watch")):
        src = (REPO / path).read_text(encoding="utf-8")
        assert f'singleton.hold_or_exit("{name}")' in src
        assert src.index("hold_or_exit") < src.index("runtime_release.record(")
    assert '"hl_outcomes_" + x.cmd' in (REPO / "apex/hl_outcomes.py").read_text(encoding="utf-8")
    ps = (REPO / "scripts/keepalive.ps1").read_text(encoding="utf-8")
    for name in singleton.NAMES:
        assert f'"{name}")' in ps


def test_the_daily_report_reads_the_newest_online_ledger_check(tmp_path, monkeypatch):
    from apex import daily_report as d
    monkeypatch.chdir(tmp_path)
    folder = tmp_path / "reports" / "ledger_online"
    folder.mkdir(parents=True)
    end = datetime(2026, 11, 13, 12, tzinfo=timezone.utc)
    with pytest.raises(FileNotFoundError):
        d.ledger_online(end)
    (folder / "2026-11-12.txt").write_text("Ledger state/ledger: 97 lines, last x\nChain and numbers: OK\nPASS\n", encoding="utf-8")
    assert d.ledger_online(end) == "2026-11-12: PASS; 97 lines, last x"
    (folder / "2026-11-13.txt").write_text("Ledger state/ledger: 99 lines, last y\n", encoding="utf-8")
    assert "unfinished" in d.ledger_online(end) and "alert:" in d.ledger_online(end)
    (folder / "2026-11-13.txt").write_text("Ledger state/ledger: 99 lines, last y\nFAIL\n", encoding="utf-8")
    assert d.ledger_online(end).startswith("2026-11-13: FAIL") and "did not pass" in d.ledger_online(end)
    (folder / "2026-11-14.txt").write_text("PASS\n", encoding="utf-8")   # after the report's day: not read
    assert d.ledger_online(end).startswith("2026-11-13")
    (folder / "2026-11-13.txt").unlink()
    (folder / "2026-11-14.txt").unlink()
    assert "2 days old" in d.ledger_online(datetime(2026, 11, 14, 12, tzinfo=timezone.utc))


def test_the_daily_report_reads_the_newest_evidence_copy(tmp_path, monkeypatch):
    from apex import daily_report as d
    monkeypatch.chdir(tmp_path)
    folder = tmp_path / "reports" / "evidence"
    folder.mkdir(parents=True)
    end = datetime(2026, 11, 13, 12, tzinfo=timezone.utc)
    with pytest.raises(FileNotFoundError):
        d.evidence_copy(end)
    (folder / "2026-11-12.txt").write_text("2837 files, 194.5 MB to x\nCommitted 9 changed files.\nPushed to origin evidence.\n", encoding="utf-8")
    assert d.evidence_copy(end) == "2026-11-12: pushed"
    assert "2 days old" in d.evidence_copy(datetime(2026, 11, 14, 12, tzinfo=timezone.utc))
    (folder / "2026-11-13.txt").write_text("2837 files\npush failed: fatal: could not read Username\n", encoding="utf-8")
    assert "push failed" in d.evidence_copy(end) and "did not reach origin" in d.evidence_copy(end)
    (folder / "2026-11-13.txt").write_text("2837 files\n", encoding="utf-8")
    assert "unfinished" in d.evidence_copy(end)


def test_the_daily_report_counts_corrected_hardware_errors():
    from apex import daily_report as d
    end = datetime(2026, 11, 12, 12, tzinfo=timezone.utc)
    seen = "2026-11-12T03:00:00.1234567Z\n2026-11-09T17:47:13.0000000Z\n\n"
    assert d.machine_errors(end, run=lambda: seen) == "Corrected hardware errors (WHEA): 1 in the last 24h, 2 in 7 days; alert: new errors today"
    assert d.machine_errors(end, run=lambda: "") == "Corrected hardware errors (WHEA): 0 in the last 24h, 0 in 7 days"
