import re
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
        if name != "mainnet":                                     # the keepalive starts every loop but the real-money one: the owner's launcher only
            assert f'"{name}")' in ps
    # The one exception (audit Y13, 2026-11-21): the block that restarts an armed loop through the owner's launcher, only when
    # `python -m apex.live.mainnet_restart due` exits 0, which needs restart_on_boot true (tests/test_mainnet_restart.py guards both).
    # Everywhere else the keepalive still never names the real-money loop.
    start = ps.index("# Opt-in (audit Y13, 2026-11-21)")
    end = ps.index("\n}\n", start) + 3
    gated = ps[start:end]
    assert gated.count("Start-Process") == 1 and gated.index("mainnet_restart due") < gated.index("if ($code -eq 0 -and") < gated.index("Start-Process")
    rest = ps[:start] + ps[end:]
    assert "apex.live.mainnet" not in rest and '"mainnet"' not in rest and "mainnet\\run.ps1" not in rest


def test_every_lock_name_a_loop_asks_for_is_one_the_module_knows(tmp_path, monkeypatch):
    """`python -m apex.live.mainnet --loop` raised "unknown loop 'mainnet'" at its first line until 2026-11-17: the name was asked for
    and never listed, and no test ran the loop's start. Every literal in the code and in the keepalive script is checked here."""
    asked = {}
    for folder in ("apex", "scripts"):
        for f in sorted((REPO / folder).rglob("*.py")):
            for name in re.findall(r'singleton\.(?:hold_or_exit|hold|held)\(\s*"([^"]+)"', f.read_text(encoding="utf-8")):
                asked.setdefault(name, f.name)
    assert {"stack_testnet", "fast_watch", "mainnet"} <= set(asked)                 # the pattern still finds the calls
    assert asked["hl_outcomes_"] == "hl_outcomes.py"                               # a prefix: "hl_outcomes_" + the command
    src = (REPO / "apex/hl_outcomes.py").read_text(encoding="utf-8")
    cmds = re.search(r'if x\.cmd in \(([^)]*)\):[^\n]*\n\s+from \. import singleton', src).group(1)
    names = (set(asked) - {"hl_outcomes_"}) | {"hl_outcomes_" + c for c in re.findall(r'"(\w+)"', cmds)}
    ps = (REPO / "scripts/keepalive.ps1").read_text(encoding="utf-8")
    in_ps = set(re.findall(r'Running "[^"]+" "(\w+)"', ps))
    assert in_ps and len(re.findall(r'\(Running "', ps)) == len(in_ps)              # every loop the keepalive starts is found by its lock
    assert not (names | in_ps) - set(singleton.NAMES), sorted((names | in_ps) - set(singleton.NAMES))
    monkeypatch.setattr(singleton, "ROOT", tmp_path)                               # never this checkout's own locks: a loop may hold or be taking one
    for name in singleton.NAMES:                                                   # and each one answers on the command line the keepalive uses
        assert singleton.main(["held", name]) == 1


def test_the_loops_that_take_their_own_lock_are_seen_by_name(tmp_path, monkeypatch):
    """quiet_alert and fullrate lock state/locks/<name>.lock themselves and twin_exec locks its state folder: `held <name>` reads those files."""
    import os
    from apex import fullrate
    from apex.live import quiet_alert, twin_exec
    monkeypatch.setattr(singleton, "ROOT", tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(quiet_alert, "LOCK", tmp_path / "state" / "locks" / "quiet_alert.lock")
    for name in ("quiet_alert", "fullrate", "twin_exec"):
        assert singleton.main(["held", name]) == 1
    fd = quiet_alert.hold()
    assert singleton.held("quiet_alert") and not singleton.held("fullrate")
    os.close(fd)
    h = fullrate.hold()
    assert singleton.held("fullrate") and not singleton.held("quiet_alert")
    h.release()
    fd = twin_exec.hold_lock(tmp_path / twin_exec.STATE)
    assert singleton.main(["held", "twin_exec"]) == 0 and singleton.hold("twin_exec") is None
    os.close(fd)
    assert not any(singleton.held(n) for n in ("quiet_alert", "fullrate", "twin_exec"))
    assert twin_exec.hold_lock(tmp_path / twin_exec.STATE) is not None             # asking by name did not leave it taken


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


def test_the_probe_answers_held_free_or_unknown_and_an_error_is_never_free(tmp_path, monkeypatch, capsys):
    """Python exits 1 on an uncaught error, which the keepalive script read as "the lock is free" and started a second copy (audit 2026-11-18)."""
    monkeypatch.setattr(singleton, "ROOT", tmp_path)
    assert singleton.main(["held", "fast_watch"]) == 1 and capsys.readouterr().out.strip() == "free"
    h = singleton.hold("fast_watch")
    assert singleton.main(["held", "fast_watch"]) == 0 and capsys.readouterr().out.strip() == "held"
    h.release()

    def broken(name, root=None):
        raise PermissionError("the lock folder cannot be opened")
    monkeypatch.setattr(singleton, "held", broken)
    assert singleton.main(["held", "fast_watch"]) == 2
    out = capsys.readouterr()
    assert out.out == "" and "PermissionError" in out.err


def test_the_probe_run_as_a_program_exits_2_when_the_lock_cannot_be_read(tmp_path):
    """The real command line the keepalive script runs, with a state folder it cannot use: a file where state/locks should be."""
    code = ("import sys, runpy; from pathlib import Path; import apex.singleton as s; s.ROOT = Path(sys.argv[1]); "
            "sys.argv = ['apex.singleton', 'held', 'stack_testnet']; "
            "import apex.singleton; sys.modules['__main__'] = apex.singleton; sys.exit(apex.singleton.main())")
    (tmp_path / "state").write_text("not a folder", encoding="utf-8")
    r = subprocess.run([sys.executable, "-c", code, str(tmp_path)], cwd=REPO, capture_output=True, text=True, timeout=60)
    assert r.returncode == 2 and r.stdout == "" and "could not read the lock" in r.stderr
    r = subprocess.run([sys.executable, "-m", "apex.singleton", "held", "nope"], cwd=REPO, capture_output=True, text=True, timeout=60)
    assert r.returncode == 2
