"""The mainnet loop's return after a reboot under HALT (audit Y13): apex/live/restart_on_boot.py, its hook in mainnet.main and the
keepalive block. Every test here fails on feat/agent-desk 978958b (no module, no hook, no block). No network; nothing is started."""
from __future__ import annotations

import json
import re
from pathlib import Path

import pandas as pd
import pytest

from apex.live import mainnet as M
from apex import singleton
from apex.live import restart_on_boot as R

ADDR = "0x" + "a" * 40
AGENT = "0x" + "b" * 40
REPO = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def here(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)                      # every mainnet state path is relative: each test gets its own state/
    monkeypatch.setattr(singleton, "ROOT", tmp_path)  # and its own state/locks: never this checkout's real mainnet lock
    return tmp_path


def arm(**cfg):
    M.set_config({"address": ADDR, "agent_address": AGENT})
    if cfg:
        M.CONFIG.write_text(json.dumps({**json.loads(M.CONFIG.read_text(encoding="utf-8")), **cfg}), encoding="utf-8")
    M.LAUNCHER.parent.mkdir(parents=True, exist_ok=True)
    M.LAUNCHER.write_text("owner's", encoding="utf-8")
    M._save(M.ARMED, {"at": "2026-11-21T08:00:00+00:00", "by": "owner", "cap_usd": 5000.0, "host": M.host_id()})


def test_restart_is_due_only_with_the_switch_on_armed_here_with_a_launcher_and_not_handed_over():
    assert R.restart_due() == (False, "restart_on_boot is off in state/mainnet/config.json")
    arm()
    assert R.restart_due()[0] is False                # armed, switch off: as today, nothing restarts it
    arm(restart_on_boot="yes")
    assert R.restart_due()[0] is False                # only a real true
    arm(restart_on_boot=True)
    assert R.restart_due() == (True, "armed on this machine and its loop is not running")
    M._save(M.ARMED, {"at": "2026-11-21T08:00:00+00:00", "host": "the-server"})
    assert R.restart_due()[0] is False and "the-server" in R.restart_due()[1]
    arm(restart_on_boot=True)
    M.LAUNCHER.unlink()
    assert R.restart_due() == (False, "no launcher at state/mainnet/run.ps1")
    arm(restart_on_boot=True)
    R.HANDED_OVER.write_text("{}", encoding="utf-8")
    assert R.restart_due()[0] is False
    R.HANDED_OVER.unlink()
    M.ARMED.unlink()
    assert R.restart_due() == (False, "mainnet is not armed")


def test_a_loop_keepalive_restarted_comes_back_under_halt_and_the_owner_hears_once(monkeypatch):
    said = []
    monkeypatch.setattr(M, "_alert", lambda m, nid=None: said.append(m) or True)
    assert R.on_restart({R.RESTART_ENV: "keepalive"}) is False and not M.HALT.exists() and said == []     # disarmed meanwhile: nothing
    arm(restart_on_boot=True)
    assert R.on_restart({}) is False and not M.HALT.exists()                                               # the owner's own start
    assert R.on_restart({R.RESTART_ENV: "keepalive"}) is True and M.HALT.exists()
    assert "restarted by keepalive" in M.HALT.read_text(encoding="utf-8")
    assert R.on_restart({R.RESTART_ENV: "keepalive"}) is True and len(said) == 1 and "under HALT" in said[0]   # a crash loop: told once
    M.HALT.unlink()                                                                                         # the owner lifted it; a later restart
    assert R.on_restart({R.RESTART_ENV: "keepalive"}) is True and M.HALT.exists() and len(said) == 2


def test_the_restarted_loops_first_pass_runs_under_halt(monkeypatch):
    """The HALT on_restart writes is the one one_pass reads: the first pass checks the limits and opens nothing."""
    from apex.live import stack_exec as se
    arm(restart_on_boot=True)
    runs = []
    monkeypatch.setattr(M, "_alert", lambda m, nid=None: True)
    monkeypatch.setattr(M, "MainnetVenue", lambda ex, addr, cap, post, builder=None: object())
    monkeypatch.setattr(M, "readiness", lambda now, post, cfg: {"items": []})
    monkeypatch.setattr(se, "run", lambda **k: runs.append(k["limits_only"]) or {"status": "watched"})
    R.on_restart({R.RESTART_ENV: "keepalive"})
    r = M.one_pass(env={"HL_MAINNET_ADDRESS": ADDR, "HL_MAINNET_AGENT_KEY": "k"}, exchange=object())
    assert runs == [True] and "HALT in place" in r["halt"]


def test_the_loop_runs_the_restart_hook_after_its_lock_and_before_its_first_pass(monkeypatch):
    from apex import singleton
    order = []
    monkeypatch.setattr(singleton, "hold_or_exit", lambda name: order.append(("lock", name)))
    monkeypatch.setattr(M, "_release_on_signal", lambda: None)
    monkeypatch.setattr(R, "on_restart", lambda *a, **k: order.append(("restart",)))
    monkeypatch.setattr(M, "one_pass", lambda **k: order.append(("pass",)) or {"status": "off"})
    monkeypatch.setattr(M, "flush_outbox", lambda: None)
    assert M.main(["--loop"]) == 1
    assert order == [("lock", "mainnet"), ("restart",), ("pass",)]


def test_keepalive_starts_the_owners_launcher_only_when_restart_due_says_so():
    ps = (REPO / "scripts" / "keepalive.ps1").read_text(encoding="utf-8")
    i = ps.index("# Opt-in (audit Y13, 2026-11-21)")
    block = ps[i:ps.index("\n}\n", i)]
    assert "if (-not $handedOver)" in block
    assert block.index("-m apex.live.restart_on_boot due") < block.index("if ($code -eq 0) {") < block.index("Start-Process")   # due (exit 0) or nothing
    assert "(Running" not in block and "apex.live.mainnet" not in block          # the loop's lock is restart_on_boot's look, after the switch
    assert re.search(r'\$env:APEX_MAINNET_RESTARTED = "keepalive"\s+Start-Process cmd\.exe -WindowStyle Hidden', block)
    assert "-File state\\mainnet\\run.ps1 >> logs\\mainnet_loop.log" in block and 'Remove-Item -LiteralPath "Env:APEX_MAINNET_RESTARTED"' in block
    assert "} catch { Note" in block                                                       # a fault here never ends the rest of the keepalive
    assert block.index("state\\\\mainnet\\\\run\\.ps1") < block.index("Start-Process") and "a launcher is already running" in block   # never a second launcher
    assert "Get-Content" not in block                                                     # the launcher is run, never read
    assert R.RESTART_ENV == "APEX_MAINNET_RESTARTED"


def test_the_command_line_answers_with_its_exit_code(capsys):
    assert R.main(["due"]) == 1 and "not due" in capsys.readouterr().out
    arm(restart_on_boot=True)
    assert R.main(["due"]) == 0 and capsys.readouterr().out.startswith("due: ")


def test_a_loop_keepalive_started_stays_halted_even_if_the_switch_went_off_as_it_started(monkeypatch):
    monkeypatch.setattr(M, "_alert", lambda m, nid=None: True)
    arm()                                            # restart_on_boot off (or config.json unreadable) by the time the loop reads it
    assert R.on_restart({R.RESTART_ENV: "keepalive"}) is True and M.HALT.exists()


def test_a_broken_check_exits_2_so_keepalive_logs_it(monkeypatch, capsys):
    monkeypatch.setattr(R, "restart_due", lambda: (_ for _ in ()).throw(OSError("disk")))
    assert R.main(["due"]) == 2 and capsys.readouterr().out.startswith("error: OSError")
    ps = (REPO / "scripts" / "keepalive.ps1").read_text(encoding="utf-8")
    assert 'if ($code -ne 0 -and $code -ne 1) { Note "mainnet restart check failed' in ps


def test_no_powershell_script_assigns_lastexitcode():
    """Review round 3 (2026-11-21): `$LASTEXITCODE = ...` in a -File script makes a script-scope copy that shadows the automatic
    variable; every later native call's code then reads $null, and keepalive's Running throws and ends the run, switch on or off."""
    for f in sorted(list((REPO / "scripts").glob("*.ps1")) + list((REPO / "deploy").glob("*.ps1"))):
        bad = [ln for ln in f.read_text(encoding="utf-8", errors="replace").splitlines()
               if re.search(r"(?i)(\$(script:|local:|private:)?\{?LASTEXITCODE\}?\s*[-+*/]?=(?!=)|Set-Variable\b.*\bLASTEXITCODE\b)", ln)
               and not ln.lstrip().startswith("#")]
        assert bad == [], (f.name, bad)


def test_the_owners_own_window_does_not_block_a_restart_after_its_loop_crashed():
    ps = (REPO / "scripts" / "keepalive.ps1").read_text(encoding="utf-8")
    bat = (REPO / "APEX Mainnet.bat").read_text(encoding="utf-8")
    assert "-NoExit -File \"state\\mainnet\\run.ps1\"" in bat                              # the owner's window keeps its powershell open
    i = ps.index("# Opt-in (audit Y13, 2026-11-21)")
    block = ps[i:ps.index("\n}\n", i)]
    assert "-notmatch '-NoExit'" in block                                                 # so that one is not counted as a launcher still starting
    hidden = re.search(r'\$line = "(powershell [^"]*run\.ps1[^"]*)"', block).group(1)
    assert "-NoExit" not in hidden                                                        # keepalive's own launcher is counted


def test_restart_is_not_due_while_the_loop_runs_and_the_switch_off_looks_at_nothing_more():
    """The look at the loop moved from keepalive.ps1 into restart_due, so keepalive never names the real-money loop (the owner's
    invariant, tests/test_service_topology.py). Its order is kept: the switch first, the loop's lock last."""
    looked = []
    def up():
        looked.append(1)
        return "its loop holds state/locks/mainnet.lock"
    assert R.restart_due(running=up)[0] is False and looked == []                  # switch off: the loop is not even looked at
    arm(restart_on_boot=True)
    assert R.restart_due(running=up) == (False, "its loop holds state/locks/mainnet.lock") and looked == [1]
    assert R.restart_due(running=lambda: None) == (True, "armed on this machine and its loop is not running")
    lock = singleton.hold("mainnet")                                                 # the real look: the lock the loop takes first
    try:
        assert R.loop_running() == "its loop holds state/locks/mainnet.lock" and R.main(["due"]) == 1
    finally:
        lock.release()
    assert R.loop_running() is None and R.main(["due"]) == 0


def test_a_loop_look_that_fails_is_unknown_not_free(monkeypatch, capsys):
    arm(restart_on_boot=True)
    monkeypatch.setattr(singleton, "held", lambda *a, **k: (_ for _ in ()).throw(OSError("locks")))
    assert R.main(["due"]) == 2 and capsys.readouterr().out.startswith("error: OSError")   # keepalive logs it and starts nothing
