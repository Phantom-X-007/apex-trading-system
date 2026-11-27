"""The PC's one-click installers (lane E2, 2026-11-18). No PowerShell in this container: the scripts are checked as text here, and parsed
by PowerShell's own parser where pwsh exists (test_powershell_parses_every_script)."""
import re
import shutil
import subprocess
from pathlib import Path

import pytest

PS1 = sorted(Path("scripts").glob("*.ps1")) + sorted(Path("deploy").glob("*.ps1"))
BATS = [Path("APEX Install Tasks.bat"), Path("APEX Install Packages.bat"), Path("deploy/pc_handover.bat"), Path("deploy/pc_handover_undo.bat"), Path("APEX Control Center.bat")]
ALL = Path("scripts/install_all_tasks.ps1").read_text(encoding="utf-8")


def _blocks(name: str) -> str:
    """The Install-Task call for one task, through its end."""
    i = ALL.index(f'Install-Task "{name}"')
    return ALL[i:ALL.index("\n\n", i)] if "\n\n" in ALL[i:] else ALL[i:]


def test_the_owner_tasks_run_logged_off_and_the_clock_task_as_system():
    assert "New-ScheduledTaskPrincipal -UserId $User -LogonType S4U -RunLevel Limited" in ALL
    assert "-LogonType Interactive" not in ALL
    for name in ("APEX keepalive", "APEX Control Center", "APEX fund", "APEX recorder", "APEX crypto paper book"):
        assert ALL.count(f'Install-Task "{name}"') == 1, name
    assert _blocks("APEX time sync").rstrip().endswith("-System")


def test_keepalive_is_every_15_minutes_and_at_startup_restarted_and_started_when_available():
    i = ALL.index('$ka = New-ScheduledTaskAction')
    block = ALL[i:ALL.index('$fund = ', i)]
    assert "(Startup 2), (Every 15 " in block and "keepalive.ps1" in block
    assert "-StartWhenAvailable" in block and "-RestartCount 3" in block and "-WakeToRun" in block and "-MultipleInstances IgnoreNew" in block


def test_the_app_starts_at_boot_without_opening_a_browser():
    i = ALL.index("$app = New-ScheduledTaskAction")
    assert '-Argument "-m apex.app"' in ALL[i:i + 200] and "--open" not in ALL[i:i + 200]
    assert "@(Startup 1) $appSet" in ALL


def test_power_and_clock_settings():
    for s in ('"standby-timeout-ac", "0"', '"hibernate-timeout-ac", "0"', '"SUB_SLEEP", "RTCWAKE", "1"', '"/setactive", "SCHEME_CURRENT"'):
        assert s in ALL
    assert "SpecialPollInterval -Value 3600" in ALL and "time.windows.com,0x9" in ALL and "Set-Service -Name W32Time -StartupType Automatic" in ALL


def test_the_real_money_loop_is_never_scheduled_by_any_installer():
    for p in PS1:
        src = p.read_text(encoding="utf-8")
        if p.name in ("keepalive.ps1",):
            continue
        assert "apex.live.mainnet" not in src and "mainnet --loop" not in src and "mainnet_start" not in src, p
        for line in src.splitlines():                                          # no task action or argument names the real-money launcher
            if "New-ScheduledTaskAction" in line or line.lstrip().startswith("-Argument"):
                assert "mainnet" not in line.lower(), (p, line)
    assert 'Row "APEX Mainnet" "NOT scheduled' in ALL


def test_a_handed_over_pc_gets_no_trading_task_but_keeps_the_paper_book():
    i = ALL.index("if (-not $handedOver) {")
    j = ALL.index("} else {", i)
    for name in ("APEX keepalive", "APEX fund", "APEX recorder"):
        assert i < ALL.index(f'Install-Task "{name}"') < j
    for name in ("APEX Control Center", "APEX crypto paper book"):                # neither holds an account; the paper book is not on the server
        assert ALL.index(f'Install-Task "{name}"') > j


def test_the_hourly_passes_are_not_skipped_by_a_reinstall():
    """Review, 2026-11-18: re-registered at HH:03, the fund task's first start was the next hour's 06:30, so this hour's pass was skipped."""
    assert "if ($now.Minute -lt 8) {" in ALL and "Start-Sleep" in ALL[ALL.index("if ($now.Minute -lt 8) {"):ALL.index("function Next-At")]
    assert "(Next-At 6 30)" in ALL and "(Next-At 1 30)" in ALL and "$nextHour" not in ALL
    assert ALL.index("if ($now.Minute -lt 8) {") < ALL.index('Install-Task "APEX keepalive"')


def test_the_owner_is_found_without_passing_a_name_through_the_elevation():
    assert "(Get-CimInstance Win32_ComputerSystem -ErrorAction Stop).UserName" in ALL
    assert ALL.index("Win32_ComputerSystem") < ALL.index('$User = "$env:USERDOMAIN\\$env:USERNAME"')


def test_a_task_the_owner_disabled_stays_disabled():
    assert "$wasDisabled = $existing -and $existing.State -eq \"Disabled\"" in ALL and "Disable-ScheduledTask -TaskName $name" in ALL


def test_one_python_choice_for_every_installer_and_keepalive():
    for p in PS1:
        src = p.read_text(encoding="utf-8")
        if p.name in ("python_path.ps1", "apex_ops.ps1"):                   # apex_ops.ps1 is handed the interpreter by its callers
            continue
        assert "C:\\Python313" not in src, p                                # only python_path.ps1 names it
        if re.search(r"python|pythonw|\$pyw?\b", src) and p.name not in ("install_keepalive_task.ps1", "run_tasks_logged_off.ps1"):
            assert "python_path.ps1" in src and "Get-ApexPython" in src, p
    ka = Path("scripts/keepalive.ps1").read_text(encoding="utf-8")
    assert "Get-Command python " not in ka and "$python = Get-ApexPython" in ka


def test_the_old_entry_points_hand_over_to_the_full_installer():
    for name in ("install_keepalive_task.ps1", "run_tasks_logged_off.ps1"):
        assert "install_all_tasks.ps1" in (Path("scripts") / name).read_text(encoding="utf-8")


@pytest.mark.parametrize("bat", BATS, ids=lambda p: p.name)
def test_the_double_click_files_are_windows_batch_files(bat):
    raw = bat.read_bytes()
    assert raw.count(b"\r\n") == raw.count(b"\n") and raw.isascii()
    if bat.name not in ("APEX Control Center.bat", "pc_handover_undo.bat"):
        assert b'cd /d "%~dp0"' in raw and b"-ExecutionPolicy Bypass -File" in raw


@pytest.mark.parametrize("bat", ["APEX Install Tasks.bat", "deploy/pc_handover.bat"])
def test_the_elevation_line_carries_no_inner_quotes(bat):
    """Review, 2026-11-18: 'elevated "DOM\\USER"' made cmd /c "<bat path>" %* a line of four quotes; cmd strips the first and the last,
    the path with spaces broke, and nothing installed. The argument list is bare words only."""
    raw = Path(bat).read_text(encoding="ascii")
    line = next(l for l in raw.splitlines() if "-Verb RunAs" in l)
    assert "net session" in raw
    args = re.search(r"-ArgumentList '([^']*)'", line).group(1)
    assert '"' not in args and "\\" not in args and "%USER" not in args
    assert '\\"' not in line


@pytest.mark.parametrize("ps1", PS1, ids=lambda p: p.name)
def test_powershell_files_are_ascii_and_balanced(ps1):
    """Windows PowerShell 5.1 reads a file without a byte-order mark as the ANSI code page: a non-ASCII character can break a string."""
    src = ps1.read_text(encoding="utf-8")
    assert src.isascii()
    strings = re.compile(r'"(?:`.|[^"`])*"|\'[^\']*\'')
    code = "\n".join(strings.sub('""', l).split("#")[0] for l in src.splitlines())
    for a, b in ("{}", "()", "[]"):
        assert code.count(a) == code.count(b), (ps1, a)


@pytest.mark.skipif(not shutil.which("pwsh"), reason="pwsh is not installed here; the files were checked as text above")
@pytest.mark.parametrize("ps1", PS1, ids=lambda p: p.name)
def test_powershell_parses_every_script(ps1):
    # The path goes inside the command as a quoted literal. Passed after -Command it was joined into the command, so $args[0] was null
    # and pwsh RAN the script (2026-11-21, GitHub runner: install_all_tasks.ps1 and pc_handover.ps1 stopped only at "not elevated").
    path = "'" + str(ps1.resolve()).replace("'", "''") + "'"
    cmd = (f"$e=$null; [void][System.Management.Automation.Language.Parser]::ParseFile({path}, [ref]$null, [ref]$e); "
           "if ($e) { $e | ForEach-Object { $_.ToString() }; exit 1 }")
    r = subprocess.run(["pwsh", "-NoProfile", "-NonInteractive", "-Command", cmd], capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr


HAND = Path("deploy/pc_handover.ps1").read_text(encoding="utf-8")
OPS = Path("scripts/apex_ops.ps1").read_text(encoding="utf-8")
DEPS = Path("scripts/install_deps.ps1").read_text(encoding="utf-8")


def test_the_handover_changes_nothing_without_the_lock_and_writes_the_marker_before_stopping_anything():
    lock = HAND.index("$lock = Lock-Runners $root 15")
    fail = HAND.index("if (-not $lock) { Done 1", lock)
    marker = HAND.index("Save-Json $marker", lock)
    disable = HAND.index("Disable-ScheduledTask -TaskName $t", lock)
    stop = HAND.index("Stop-ApexLoops $root $py", lock)
    assert HAND.index("    Save-Marker\n", lock) < HAND.index("Disable-ScheduledTask -TaskName $t", lock)
    unlock = HAND.index("Unlock-Runners $lock", stop)
    assert HAND.index("Get-ArmedReason") < lock < fail < marker < disable < stop < unlock
    assert "Save-Json $marker" not in HAND[:lock] and "Disable-ScheduledTask" not in HAND[:lock].split("if ($Undo)")[0]
    assert '$stopNow = @("APEX recorder", "APEX outcomes", "APEX outcome trades", "APEX fullrate")' in HAND and "Stop-ScheduledTask -TaskName $t" in HAND
    assert "finally {\n    Unlock-Runners $lock" in HAND


def test_the_shared_lock_always_takes_the_engines_os_lock_and_a_loop_is_killed_only_when_its_lock_says_it_is_alive():
    # fix/laneA fd17cce: the OS lock is byte 0 of state\\hl_core_exec\\.lock.os.lock, the token file .lock only while held. Review,
    # 2026-11-18: opened with OpenOrCreate and locked even when it does not exist yet; only the old draft's .lock.os is skipped when absent.
    body = OPS[OPS.index("function Lock-RunnersOs"):OPS.index("function Lock-Runners(")]
    assert '(Join-Path $dir ".lock.os.lock"), (Join-Path $dir ".lock.os")' in body
    assert 'if ($osPath.EndsWith(".lock.os") -and -not (Test-Path -LiteralPath $osPath)) { continue }' in body
    assert "[IO.FileMode]::OpenOrCreate, [IO.FileAccess]::ReadWrite, [IO.FileShare]::ReadWrite" in body and "$fs.Lock(0, 1)" in body
    assert "} catch { Unlock-Runners $h; throw }" in body
    engine = Path("apex/live/stack_exec.py").read_text(encoding="utf-8")
    m = re.search(r'p\.name \+ "(\.os(?:\.lock)?)"', engine)
    assert m is None or f'".lock{m.group(1)}"' in body                         # whichever name the engine in this checkout uses is locked
    token = OPS[OPS.index("function Lock-Runners("):OPS.index("function Unlock-Runners(")]
    assert "[IO.FileMode]::CreateNew, [IO.FileAccess]::Write, [IO.FileShare]::None" in token
    assert "catch [System.IO.IOException], [System.UnauthorizedAccessException]" in token and "} catch { Unlock-Runners $h; throw }" in token
    assert "[Globalization.CultureInfo]::InvariantCulture" in token and '"{0} {1:F6} pc-script"' in token
    stop = OPS[OPS.index("function Stop-ApexLoops"):]
    assert stop.index("apex.singleton held $n") < stop.index("if ($code -ne 0) { continue }") < stop.index("Stop-Process")
    assert "ProcessName -match '^pythonw?$'" in stop


def test_the_handover_waits_for_a_running_keepalive_and_stops_the_recorders_keepalive_started():
    body = HAND[HAND.index("$lock = Lock-Runners $root 15"):]
    assert body.index("Disable-ScheduledTask") < body.index("Wait-KeepaliveIdle 2") < body.index("Stop-ApexLoops")
    assert '@("stack_testnet", "fast_watch", "hl_outcomes_trades", "hl_outcomes_record", "fullrate")' in body
    loop = body[body.index("foreach ($t in $tasks)"):body.index("Wait-KeepaliveIdle 2")]
    assert "$disabled += $t; Write-Host \"  disabled       $t\"; Save-Marker" in loop   # the marker after each task
    from apex import singleton
    for n in ("hl_outcomes_trades", "hl_outcomes_record", "fullrate"):
        assert n in singleton.NAMES
    ka = Path("scripts/keepalive.ps1").read_text(encoding="utf-8")
    quiet = ka.index('Launch "apex.live.quiet_alert --loop"')
    assert quiet < ka.index("if ($handedOver) { exit 0 }") < ka.index('Launch "apex.hl_outcomes trades"')


def test_keepalive_restart_holds_the_engines_os_lock_and_keeps_its_token_file_look():
    ka = Path("scripts/keepalive.ps1").read_text(encoding="utf-8")
    block = ka[ka.index("$restartFlag = "):ka.index("# Paper limits work without keys")]
    assert block.index("Lock-RunnersOs $root (Get-Date)") < block.index("foreach") < block.index("Stop-Process") < block.index("} finally { Unlock-Runners $osLock }")
    assert block.index("if (Test-Path $stateLock)", block.index("foreach")) < block.index("Stop-Process")      # fix/laneA's re-check, kept
    assert "if (-not $deferred)" in block and '. (Join-Path $PSScriptRoot "apex_ops.ps1")' in ka


def test_keepalive_honours_the_install_pause_while_its_process_lives():
    ka = Path("scripts/keepalive.ps1").read_text(encoding="utf-8")
    pause = ka[ka.index('$installing = Join-Path $root "state\\app\\INSTALLING"'):ka.index("# Paper limits work without keys")]
    assert "Get-Process -Id $installer" in pause and "TotalMinutes -lt 30" in pause and "exit 0" in pause
    assert "{0} {1:s}Z" in OPS and "$PID" in OPS[OPS.index("function Write-InstallPause"):]


def test_packages_are_never_swapped_under_an_armed_pc_or_a_running_testnet_loop():
    pip = DEPS.index('$args_ = @("-m", "pip", "install"')
    assert DEPS.index("Get-ArmedReason $root $py") < DEPS.index("Write-InstallPause $pause") < DEPS.index("Lock-Runners $root 15")
    assert DEPS.index("Lock-Runners $root 15") < DEPS.index("Wait-KeepaliveIdle 2") < DEPS.index("Stop-TestnetLoops $root $py") < pip
    assert pip < DEPS.rindex("Write-InstallPause $pause") < DEPS.index("& $py @args_")              # refreshed just before pip
    check = DEPS.index("& $py scripts\\make_lock.py --check", pip)
    assert pip < check < DEPS.index("Unlock-Runners $lock") and "} finally {\n    Unlock-Runners $lock" in DEPS   # lock held through the check
    assert pip < DEPS.rindex('state\\testnet\\RESTART')
    assert '& $py @args_ 2>&1 | ForEach-Object { "$_" } | Tee-Object -Variable lines' in DEPS
    assert '$args_ += @("--only-binary", $binary)' in DEPS and "No matching distribution" in DEPS and "Nothing was changed" in DEPS
    ka = Path("scripts/keepalive.ps1").read_text(encoding="utf-8")
    assert ka.index('state\\app\\INSTALLING') < ka.index('Launch "apex.live.fast_watch --loop"')


def test_master_all_stacks_has_one_scheduler_only():
    # keepalive.ps1 keeps `run_master_all_stacks.py --loop` alive; a scheduled 15-minute copy would run the same paper
    # meta-executor twice and race on its state files (held back from the 2026-11-25 authored edit for that reason).
    keepalive = Path("scripts/keepalive.ps1").read_text(encoding="utf-8")
    assert "run_master_all_stacks.py --loop" in keepalive
    assert 'Install-Task "APEX master all-stacks"' not in ALL
    assert 'run_master_all_stacks.py`"' not in ALL                 # no scheduled action runs it


def test_edge_scanner_task_is_read_only_and_bounded():
    assert 'Install-Task "APEX edge scanner"' in ALL
    assert "scan_edge_opportunities.py" in ALL
    assert "-MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 5)" in ALL


def test_keepalive_ticks_the_paper_carry_book_hourly_without_overlap():
    ka = Path("scripts/keepalive.ps1").read_text(encoding="utf-8")
    i = ka.index("run_carry_book.py --if-due")
    block = ka[ka.rindex("if (", 0, i):i]
    assert '-not (Running "run_carry_book.py" "carry_book")' in block                  # never two ticks at once
    assert "--if-due >> logs" in ka and "carry_book.log 2>&1" in ka      # the script decides when an hour is due
    src = Path("apex/fund/carry_forward_book.py").read_text(encoding="utf-8")
    assert 'EXECUTION_MODE = "PAPER_SHADOW_ONLY"' in src and "LIVE_ORDER_CAPABLE = False" in src


def test_keepalive_running_regex_matches_script_paths_and_rejects_partial_names():
    ka = Path("scripts/keepalive.ps1").read_text(encoding="utf-8")
    m = re.search(r'-match\s*\("([^"]+)"\s*\+\s*\[regex\]::Escape\(\$what\)\s*\+\s*"([^"]+)"\)', ka)
    assert m is not None
    pat = re.compile(m.group(1) + re.escape("run_master_all_stacks.py --loop") + m.group(2))
    for good in (r"pythonw.exe C:\repo\scripts\run_master_all_stacks.py --loop", "python scripts/run_master_all_stacks.py --loop", "run_master_all_stacks.py --loop"):
        assert pat.search(good), good
    for bad in (r"pythonw.exe C:\repo\scripts\foo_run_master_all_stacks.py --loop", "python scripts/run_master_all_stacks.py --loop2"):
        assert not pat.search(bad), bad


def test_keepalive_control_center_probe_verifies_apex_ping_signature():
    import http.server, json, threading, time
    from apex.app import server as app_server

    ka = Path("scripts/keepalive.ps1").read_text(encoding="utf-8")
    expected_app = app_server.ping()["app"]
    assert expected_app == "apex-control-center" and "/api/ping" in ka and f'-ceq "{expected_app}"' in ka
    assert "Net.Sockets.TcpClient" not in ka and "AllowAutoRedirect = $false" in ka and "Proxy = $null" in ka
    assert "ContentLength -lt 2" in ka and "Stopwatch" in ka
    shell = shutil.which("pwsh") or shutil.which("powershell.exe")
    if not shell:
        pytest.skip("PowerShell not available for live Test-ControlCenterUp behavioral checks")
    fn_src = ka[ka.index("function Test-ControlCenterUp("):ka.index("\n$appUp = ")]
    mode, stop = {"code": 200, "body": b"{}", "cl": True, "slow": False, "loc": None}, threading.Event()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(mode["code"]); self.send_header("Content-Type", "application/json")
            if mode["loc"]:
                self.send_header("Location", mode["loc"])
            if mode["cl"]:
                self.send_header("Content-Length", str(len(mode["body"])))
            self.end_headers()
            try:
                if mode["slow"]:
                    for b in mode["body"]:
                        self.wfile.write(bytes([b])); self.wfile.flush()
                        if stop.wait(0.8):
                            break
                else:
                    self.wfile.write(mode["body"])
            except OSError:
                pass
        def log_message(self, *args):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    srv.daemon_threads = True
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        cases = [(200, json.dumps(app_server.ping()).encode(), True, False, None, "True"),
                 (200, b'{"status":"ok"}', True, False, None, "False"),
                 (200, b"<html>not apex</html>", True, False, None, "False"),
                 (200, b'[{"app":"apex-control-center"}]', True, False, None, "False"),
                 (302, b'{"app":"apex-control-center"}', True, False, f"http://127.0.0.1:{port}/api/ping", "False"),
                 (200, json.dumps(app_server.ping()).encode(), False, False, None, "False"),
                 (200, b'{"app":"apex-control-center","pad":1}', True, True, None, "False")]
        for code, body, cl, slow, loc, want in cases:
            mode.update(code=code, body=body, cl=cl, slow=slow, loc=loc)
            t0 = time.monotonic()
            r = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-Command", f"{fn_src}\nTest-ControlCenterUp {port}"], capture_output=True, text=True, timeout=15)
            elapsed = time.monotonic() - t0
            assert r.returncode == 0 and r.stdout.strip() == want, (code, cl, slow, r.stdout, r.stderr)
            if slow:
                assert elapsed < 4.0, f"slow-drip probe took {elapsed:.2f}s (must abort in < 4s)"
    finally:
        stop.set(); srv.shutdown(); srv.server_close()
