"""Wave 62 B17: the Wave 60-61 shadow recorders in the PC's task installer and keepalive (docs/pending/W62_RECORDER_SCHEDULE.md).

The installer and keepalive are read as text here (PowerShell parsing is in test_installers.py). Each task is rebuilt from its
`New-ScheduledTaskAction` / `New-ScheduledTaskSettingsSet` / `Install-Task` lines, so a changed command, cadence or setting shows up as
a diff against the pinned definitions below. The pre-Wave-62 tasks are pinned exactly as they were, so this change cannot alter them.
"""
from __future__ import annotations

import ctypes
import difflib
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

INSTALL = Path("scripts/install_all_tasks.ps1").read_text(encoding="utf-8")
KEEPALIVE = Path("scripts/keepalive.ps1").read_text(encoding="utf-8")
DOC = Path("docs/pending/W62_RECORDER_SCHEDULE.md")


def _logical_lines(text: str) -> list[str]:
    """PowerShell lines with backtick continuations joined."""
    return re.sub(r"[ \t]*`\r?\n[ \t]*", " ", text.replace("\r\n", "\n")).split("\n")


def parse_tasks(text: str) -> dict[str, dict]:
    acts: dict[str, str] = {}
    sets: dict[str, str] = {}
    out: dict[str, dict] = {}
    for line in _logical_lines(text):
        m = re.match(r"\s*\$(\w+) = New-ScheduledTaskAction (.*)$", line)
        if m:
            acts[m.group(1)] = m.group(2).strip()
        m = re.match(r"\s*\$(\w+) = New-ScheduledTaskSettingsSet (.*)$", line)
        if m:
            sets[m.group(1)] = m.group(2).strip()
        m = re.match(r'\s*Install-Task "([^"]+)" "((?:`.|[^"`])*)" \$(\w+) (.*) \$(\w+)( -System)?\s*$', line)
        if m:
            assert m.group(1) not in out, f"task installed twice: {m.group(1)}"
            out[m.group(1)] = {"description": m.group(2), "action": acts[m.group(3)], "triggers": m.group(4).strip(),
                               "settings": sets[m.group(5)], "system": bool(m.group(6))}
    return out


TASKS = parse_tasks(INSTALL)

# The 11 Install-Task tasks before Wave 62, exactly as defined at origin/feat/agent-desk f5701cf5. Any edit to one of them fails here.
EXISTING = {'APEX keepalive': {'description': 'Every 15 minutes and at startup: restarts any APEX session loop that is down (scripts\\keepalive.ps1). Testnet '
                                   'and paper only; the mainnet loop only with restart_on_boot on, under HALT.',
                    'action': '-Execute "powershell.exe" -WorkingDirectory $root -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass '
                              '-File `"$root\\scripts\\keepalive.ps1`""',
                    'triggers': '@((Startup 2), (Every 15 $now.AddMinutes(2)))',
                    'settings': '-StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -WakeToRun -ExecutionTimeLimit '
                                '(New-TimeSpan -Minutes 10) -MultipleInstances IgnoreNew -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)',
                    'system': False},
 'APEX fund': {'description': 'Hourly fund cycle: pods, allocator, risk, execution, shadows and committee. Paper or Hyperliquid testnet only '
                              '(scripts\\fund_tick.py). Log: logs\\fund_tick.log',
               'action': '-Execute $pyw -Argument "`"$root\\scripts\\fund_tick.py`"" -WorkingDirectory $root',
               'triggers': '@(New-ScheduledTaskTrigger -Once -At (Next-At 6 30) -RepetitionInterval (New-TimeSpan -Hours 1))',
               'settings': '-StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -WakeToRun -MultipleInstances IgnoreNew '
                           '-ExecutionTimeLimit (New-TimeSpan -Minutes 45) -RestartCount 1 -RestartInterval (New-TimeSpan -Minutes 5)',
               'system': False},
 'APEX recorder': {'description': 'Records Hyperliquid trades, order books, funding and open interest to data\\hl\\tape. Public data only, no keys, '
                                  'no orders.',
                   'action': '-Execute $pyw -Argument "-m apex.hl_recorder run" -WorkingDirectory $root',
                   'triggers': '@((Startup 1), (Every 5 $now.AddMinutes(1)))',
                   'settings': '-StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew '
                               '-ExecutionTimeLimit (New-TimeSpan -Days 0) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)',
                   'system': False},
 'APEX crypto paper book': {'description': 'Hourly paper cycle of the APEX crypto-perp book (scripts\\paper_tick.py). Log: logs\\paper_tick.log',
                            'action': '-Execute $pyw -Argument "`"$root\\scripts\\paper_tick.py`"" -WorkingDirectory $root',
                            'triggers': '@(New-ScheduledTaskTrigger -Once -At (Next-At 1 30) -RepetitionInterval (New-TimeSpan -Hours 1))',
                            'settings': '-StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -WakeToRun -MultipleInstances '
                                        'IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 30) -RestartCount 2 -RestartInterval (New-TimeSpan '
                                        '-Minutes 5)',
                            'system': False},
 'APEX grand paper': {'description': 'Hourly unified multi-engine paper shadow tick (apex.fund.grand_main_live_shadow --if-due). Paper only, zero '
                                     'keys, zero orders.',
                      'action': '-Execute $pyw -Argument "-B -X specialize=0 -m apex.fund.grand_main_live_shadow --root `"$root`" --if-due '
                                '--min-interval-min 55" -WorkingDirectory $root',
                      'triggers': '@(New-ScheduledTaskTrigger -Once -At (Next-At 35 0) -RepetitionInterval (New-TimeSpan -Hours 1))',
                      'settings': '-StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -WakeToRun -MultipleInstances IgnoreNew '
                                  '-ExecutionTimeLimit (New-TimeSpan -Minutes 15) -RestartCount 1 -RestartInterval (New-TimeSpan -Minutes 5)',
                      'system': False},
 'APEX multi-venue feeds': {'description': 'Daily 00:25 UTC read-only public REST closed-bar feed refresh into data\\live_multi_venue and '
                                           'data\\etf_live (zero keys, zero orders).',
                            'action': '-Execute $pyw -Argument "-B -X specialize=0 `"$root\\scripts\\refresh_multi_venue_feeds.py`" --root '
                                      '`"$root`"" -WorkingDirectory $root',
                            'triggers': '@(New-ScheduledTaskTrigger -Daily -At $utcFeedAt)',
                            'settings': '-StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -WakeToRun -MultipleInstances '
                                        'IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 15) -RestartCount 2 -RestartInterval (New-TimeSpan '
                                        '-Minutes 5)',
                            'system': False},
 'APEX edge scanner': {'description': 'Every-15-min read-only public REST/RPC edge scanner (Hyperliquid, HyperEVM, Solana DEX, Polymarket) into '
                                      'state\\paper\\edge_scanner\\latest.json (zero keys, zero orders).',
                       'action': '-Execute $pyw -Argument "-B -X specialize=0 `"$root\\scripts\\scan_edge_opportunities.py`" --root `"$root`"" '
                                 '-WorkingDirectory $root',
                       'triggers': '@(Every 15 $now.AddMinutes(2))',
                       'settings': '-StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew '
                                   '-ExecutionTimeLimit (New-TimeSpan -Minutes 5) -RestartCount 1 -RestartInterval (New-TimeSpan -Minutes 2)',
                       'system': False},
 'APEX frontier refresh fast': {'description': 'Every-30-min read-only public fast feed refresh (scripts\\refresh_live_master_app.py '
                                               '--fast-public-only) into state\\ (zero keys, zero orders).',
                                'action': '-Execute $pyw -Argument "-B -X specialize=0 -m scripts.refresh_live_master_app --fast-public-only" '
                                          '-WorkingDirectory $root',
                                'triggers': '@(Every 30 $now.AddMinutes(4))',
                                'settings': '-StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew '
                                            '-ExecutionTimeLimit (New-TimeSpan -Minutes 10) -RestartCount 1 -RestartInterval (New-TimeSpan -Minutes '
                                            '2)',
                                'system': False},
 'APEX frontier refresh daily': {'description': 'Daily 00:45 UTC read-only full frontier refresh (scripts\\refresh_live_master_app.py) into state\\ '
                                                '(zero keys, zero orders).',
                                 'action': '-Execute $pyw -Argument "-B -X specialize=0 -m scripts.refresh_live_master_app" -WorkingDirectory $root',
                                 'triggers': '@(New-ScheduledTaskTrigger -Daily -At $utcFrontierAt)',
                                 'settings': '-StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -WakeToRun -MultipleInstances '
                                             'IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 30) -RestartCount 1 -RestartInterval '
                                             '(New-TimeSpan -Minutes 5)',
                                 'system': False},
 'APEX Control Center': {'description': 'The APEX dashboard at http://127.0.0.1:8765, started at boot whether or not anyone logs on. Reads state\\, '
                                        'holds no key.',
                         'action': '-Execute $pyw -Argument "-m apex.app" -WorkingDirectory $root',
                         'triggers': '@(Startup 1)',
                         'settings': '-StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew '
                                     '-ExecutionTimeLimit (New-TimeSpan -Days 0) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)',
                         'system': False},
 'APEX time sync': {'description': 'Hourly Windows clock resync for APEX (w32tm /resync).',
                    'action': '-Execute "w32tm.exe" -Argument "/resync /nowait"',
                    'triggers': '@((Startup 3), (Every 60 $now.AddMinutes(5)))',
                    'settings': '-StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes '
                                '5) -MultipleInstances IgnoreNew',
                    'system': True}}

_W62_SET = ("-StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -Priority 8 -MultipleInstances IgnoreNew "
            "-ExecutionTimeLimit (New-TimeSpan -Minutes {m})")
_HOURLY = "@(New-ScheduledTaskTrigger -Once -At (Next-At {mm} 0) -RepetitionInterval (New-TimeSpan -Hours 1))"

# name -> (module or script, exact -Argument, exact triggers, execution limit in minutes)
NEW = {
    "APEX R1 rate map": (
        "apex/rates/r1_supplement_feeds.py",
        '"-B -X specialize=0 -c `"import sys; from apex.rates.r1_supplement_feeds import record_usd_rate_map_with_supplements as r; '
        "sys.exit(0 if r(allow_network=True).get('valid') else 1)`\"\"",
        _HOURLY.format(mm=15), 10),
    "APEX R2 paper book": (
        "apex/rates/r2_paper_book.py",
        '"-B -X specialize=0 -m apex.rates.r2_paper_book --history data\\recorders\\usd_rate_map.jsonl --out state\\paper\\r2_paper_book.json"',
        _HOURLY.format(mm=25), 10),
    "APEX liq map snapshot": (
        "scripts/hl_liq_map.py",
        '"-B -X specialize=0 `"$root\\scripts\\hl_liq_map.py`" snapshot"',
        _HOURLY.format(mm=40), 20),
    "APEX O2 liq map adapter": (
        "apex/liq_desk/o2_liq_map_adapter.py",
        '"-B -X specialize=0 -m apex.liq_desk.o2_liq_map_adapter"',
        _HOURLY.format(mm=45), 10),
    "APEX O3 oracle lag": (
        "apex/liq_desk/o3_oracle_lag_recorder.py",
        '"-B -X specialize=0 -m apex.liq_desk.o3_oracle_lag_recorder --allow-network --once"',
        "@(Every 10 $now.AddMinutes(3))", 5),
    "APEX O1 liquidation shadow": (
        "apex/liq_desk/o1_liquidation_shadow_log.py",
        '"-B -X specialize=0 -m apex.liq_desk.o1_liquidation_shadow_log --allow-network --once"',
        "@(Every 5 $now.AddSeconds(210))", 4),
}

ARM_SET = re.compile(r"(\$env:\w*ARM\w*\s*=|Set-Item\s+[^\n]*Env:\w*ARM|\w*_ARM\w*=|WRITE_LIVE_O4_ALERT|--arm-live|--live-path)")


def test_existing_tasks_are_unchanged():
    current = {k: v for k, v in TASKS.items() if k in EXISTING}
    assert set(EXISTING) <= set(TASKS), sorted(set(EXISTING) - set(TASKS))
    assert current == EXISTING


def test_exactly_the_six_new_tasks_are_added():
    assert sorted(set(TASKS) - set(EXISTING)) == sorted(NEW)


@pytest.mark.parametrize("name", sorted(NEW))
def test_new_task_command_cadence_and_settings(name):
    module, argument, triggers, limit = NEW[name]
    t = TASKS[name]
    assert t["action"] == f"-Execute $pyw -Argument {argument} -WorkingDirectory $root"
    assert t["triggers"] == triggers
    assert t["settings"] == _W62_SET.format(m=limit)
    assert not t["system"]                                         # S4U as the owner, never SYSTEM
    assert "-WakeToRun" not in t["settings"]                       # a recorder never wakes a sleeping PC
    assert "zero orders" in t["description"] or "Paper only" in t["description"]
    assert Path(module).is_file(), module


@pytest.mark.parametrize("name", sorted(NEW))
def test_new_task_flags_exist_in_the_module_cli(name):
    module, argument, _, _ = NEW[name]
    src = Path(module).read_text(encoding="utf-8")
    for flag in re.findall(r"(?<!\S)(--[a-z][a-z-]*)", argument):
        assert f'"{flag}"' in src, (module, flag)
    if module.startswith("apex/"):
        assert re.search(r"^PAPER_SHADOW_ONLY(: bool)? = True$", src, re.M), module
        assert re.search(r"^LIVE_ORDER_CAPABLE(: bool)? = False$", src, re.M), module
    else:
        assert "Read-only, public data, no keys, no orders" in src


def test_r1_supplement_entry_point_is_the_one_the_task_calls():
    src = Path("apex/rates/r1_supplement_feeds.py").read_text(encoding="utf-8")
    assert "def record_usd_rate_map_with_supplements(" in src and "allow_network: bool = False" in src
    assert 'out_dir: Path | str | None = Path("state/paper")' in src and 'data_dir: Path | str | None = Path("data/recorders")' in src


def test_hourly_starts_are_staggered_away_from_each_other_and_the_existing_passes():
    minutes = [int(m) for m in re.findall(r"\(Next-At (\d+) \d+\)", INSTALL)]
    assert len(minutes) == len(set(minutes)), minutes                # fund 6, paper 1, grand 35, R1 15, R2 25, liq map 40, O2 45
    assert sorted(minutes) == [1, 6, 15, 25, 35, 40, 45]


def test_no_arming_variable_or_live_target_anywhere():
    for name, src in (("install_all_tasks.ps1", INSTALL), ("keepalive.ps1", KEEPALIVE)):
        for line in src.splitlines():
            if line.lstrip().startswith("#"):
                continue
            assert not ARM_SET.search(line), (name, line)
    for t in TASKS.values():
        assert "ARM" not in t["action"].replace("ARMED", ""), t


def test_keepalive_runs_the_o4_writer_in_shadow_only():
    i = KEEPALIVE.index('Running "apex.liq_desk.o4_alert_writer --allow-network --loop"')
    block = KEEPALIVE[KEEPALIVE.rindex("if (", 0, i):KEEPALIVE.index("\n}", i)]
    assert KEEPALIVE.index("if ($handedOver) { exit 0 }") < i                    # a handed-over PC starts no recorder
    assert 'Test-Path (Join-Path $root "state\\o4_shadow\\STOP")' in block
    line = next(l for l in block.splitlines() if "$o4Line =" in l)
    assert "-m apex.liq_desk.o4_alert_writer --allow-network --loop --interval-s 15 >NUL 2>> logs\\o4_alert_writer.err.log" in line
    assert "--arm-live" not in block and "--live-path" not in block and "--shadow-path" not in block
    rm = block.index('Remove-Item -LiteralPath "Env:APEX_O4_ALERT_WRITER_ARM"')
    assert rm < block.index('Limit-Log "logs\\o4_alert_writer.err.log"') < block.index("Start-Process cmd.exe")
    src = Path("apex/liq_desk/o4_alert_writer.py").read_text(encoding="utf-8")
    assert 'DEFAULT_SHADOW_PATH = Path("state/paper/o4_manipulation_alert.json")' in src
    assert "if not 1.0 <= a.interval_s <= 15.0:" in src                            # 15 s is inside the writer's own bound


def test_keepalive_log_rotation_is_bounded():
    i = KEEPALIVE.index("function Limit-Log(")
    fn = KEEPALIVE[i:KEEPALIVE.index("\n}", i)]
    assert "[long]$maxBytes = 8MB" in fn and '-Destination ($p + ".1") -Force' in fn


def _removed_lines(base: str, new: str) -> list[str]:
    a = base.replace("\r\n", "\n").splitlines()
    b = new.replace("\r\n", "\n").splitlines()
    return [l for l in difflib.ndiff(a, b) if l.startswith("- ")]


def _git_base(path: str) -> str | None:
    git = shutil.which("git")
    if not git:
        return None
    for ref in ("origin/feat/agent-desk", "feat/agent-desk"):
        r = subprocess.run([git, "show", f"{ref}:{path}"], capture_output=True, timeout=30)
        if r.returncode == 0:
            return r.stdout.decode("utf-8")
    return None


def test_keepalive_change_is_insert_only():
    base = _git_base("scripts/keepalive.ps1")
    if base is None or "o4_alert_writer" in base:
        pytest.skip("no pre-Wave-62 base keepalive to compare with")
    assert _removed_lines(base, KEEPALIVE) == []


def test_dry_run_registers_and_changes_nothing():
    assert '[Alias("WhatIf")][switch]$DryRun' in INSTALL
    i = INSTALL.index("function Install-Task(")
    body = INSTALL[i:INSTALL.index("\n}", i)]
    assert body.index("if ($DryRun) {") < body.index("return") < body.index("Register-ScheduledTask")
    assert INSTALL.index('if ($DryRun) { Row $name "DRY RUN, would switch it to run logged off"; continue }') < INSTALL.index("Set-ScheduledTask -TaskName $name")
    guard = INSTALL.index('Row "power" "DRY RUN, would set:')
    assert guard < INSTALL.index("Finish 0", guard) < INSTALL.index("& powercfg.exe") < INSTALL.index("& w32tm.exe /config")
    assert "Start-Sleep -Seconds" in INSTALL[INSTALL.index("else {", INSTALL.index("if ($now.Minute -lt 8) {")):]
    assert '"install_tasks_dryrun.txt"' in INSTALL                     # the last real install's log is never overwritten by a preview


def _is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())          # type: ignore[attr-defined]
    except (AttributeError, OSError):
        return True


@pytest.mark.skipif(os.name != "nt" or not shutil.which("powershell") or _is_admin(),
                    reason="the dry run is exercised only on Windows, unelevated (it then cannot register a task even by mistake)")
def test_dry_run_lists_every_new_task_on_windows():
    r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File",
                        "scripts/install_all_tasks.ps1", "-WhatIf", "-NoPause"], capture_output=True, text=True, timeout=180)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "DRY RUN: nothing was registered, changed or stopped." in r.stdout
    for name in NEW:
        row = next(l for l in r.stdout.splitlines() if l.strip().startswith(name + " ") and "DRY RUN, would install" in l)
        assert "priority 8" in row, row
    assert "FAILED" not in r.stdout


def test_schedule_doc_lists_every_task_and_how_to_remove_it():
    doc = DOC.read_text(encoding="utf-8")
    for name in NEW:
        assert f"`{name}`" in doc, name
        assert f'Unregister-ScheduledTask -TaskName "{name}" -Confirm:$false' in doc, name
    assert "state\\o4_shadow\\STOP" in doc and "APEX_O4_ALERT_WRITER_ARM" in doc
    for blocked in ("listing_recorder", "shield_outcomes", "twap_event_counter"):
        assert blocked in doc, blocked
