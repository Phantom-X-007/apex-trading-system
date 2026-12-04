# Starts the session loops if they are not running: the testnet copy of one stack runner, the five-minute limit watch, the
# outcome market trade feed and the outcome book recorder (public data, no key), and the watcher that tells the owner when an armed
# mainnet loop goes quiet (it reads state files and sends alerts; no key). Two more only where the owner asked for them with a RUN
# file: the full-rate quote recorder and the paper twin executor (both public data, no key).
# They used to live in a window the owner kept open, so a restart of the PC ended them without a word (2026-11-11, 05:44).
# Safe to run any number of times: a loop that is already running is left alone. Testnet only, except one opt-in: restart_on_boot (below)
# restarts an armed mainnet loop through the owner's own launcher, under HALT.
#
# The testnet account and key are read from state\testnet\run.ps1 (git-ignored), the same lines the owner already keeps there.
# They are set in this process only, inherited by the loop it starts, and stored nowhere else.
# Run by hand:    powershell -ExecutionPolicy Bypass -File scripts\keepalive.ps1
# Run by itself:  "APEX Install Tasks.bat" (scripts\install_all_tasks.ps1) registers it at startup and every 15 minutes, logged on or not.
# After deploy\pc_handover.ps1 (state\HANDED_OVER.json) the server runs the testnet copy, the watch and the evidence copy: this
# script then starts neither of the first two on this PC and makes no evidence copy, whoever runs it.
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
$log = Join-Path $root "state\testnet\keepalive.log"
New-Item -ItemType Directory -Force (Split-Path -Parent $log) | Out-Null

function Running($what, $lockName = $null) {
    # A loop holds state\locks\<name>.lock while it lives (apex.singleton), which this sees from any Windows session.
    # The command-line check below only covers loops started before they took the lock.
    if ($lockName -and (Test-Path (Join-Path $root "apex\singleton.py"))) {
        $before = $ErrorActionPreference
        $ErrorActionPreference = "Continue"                 # PowerShell 5.1 turns any stderr line into a stop
        try { & $python -m apex.singleton held $lockName 2>$null | Out-Null; $code = $LASTEXITCODE } finally { $ErrorActionPreference = $before }
        if ($code -eq 0) { return $true }
        # 2 (2026-11-18): apex.singleton could not tell (an error, not "free"). Before, any error also exited 1 and read as "free", so a live
        # loop could be started twice. Unknown is not free: nothing is launched for this loop this run, and the other loops still are.
        if ($code -eq 2) { Note "cannot tell whether $lockName is running (apex.singleton exit 2); not starting it this run"; return $true }
        if ($code -ne 1) { throw "Cannot read the $lockName lock (exit $code); refusing a duplicate launch" }
    }
    $found = Get-CimInstance Win32_Process -Filter "Name='python.exe' or Name='pythonw.exe'" |
        Where-Object { $_.CommandLine -and $_.CommandLine -match ("(?<![^\s\\/])" + [regex]::Escape($what) + "(?!\S)") }
    foreach ($candidate in $found) {
        $cwd = & $python -c "import psutil,sys; p=psutil.Process(int(sys.argv[1])); print(p.cwd())" $candidate.ProcessId 2>$null
        if ($LASTEXITCODE -ne 0) { throw "Cannot establish checkout identity for PID $($candidate.ProcessId); refusing a duplicate launch" }
        if ([string]::Equals([IO.Path]::GetFullPath([string]$cwd).TrimEnd('\'), $root.TrimEnd('\'), [StringComparison]::OrdinalIgnoreCase)) {
            return $true
        }
    }
    return $false
}

function Note($text) {
    Add-Content -Path $log -Value ("{0} {1}" -f (Get-Date).ToUniversalTime().ToString("s"), $text) -Encoding utf8
}

# cmd's >> appends the bytes python writes (UTF-8). PowerShell 5.1's *>> would append UTF-16 to a UTF-8 log.
function Launch($what, $logPath, $withTestnet = $false) {
    $line = "`"$python`" -m $what >> $logPath 2>&1"
    try {
        if ($withTestnet) {
            foreach ($name in $values.Keys) { Set-Item -Path ("Env:" + $name) -Value $values[$name] }
        }
        Start-Process cmd.exe -WindowStyle Hidden -WorkingDirectory $root -ArgumentList "/c", $line
    } finally {
        foreach ($name in @("APEX_STACK_TESTNET", "HL_TESTNET_ADDRESS", "HL_TESTNET_KEY")) {
            Remove-Item -LiteralPath ("Env:" + $name) -ErrorAction SilentlyContinue
        }
    }
    Note "started $what"
}

. (Join-Path $PSScriptRoot "python_path.ps1")      # the one interpreter choice shared with the task installers
. (Join-Path $PSScriptRoot "apex_ops.ps1")         # the runners' OS lock, for the restart below
try { $python = Get-ApexPython } catch { Note "not started anything: $($_.Exception.Message)"; exit 1 }
$env:PYTHONIOENCODING = "utf-8"
foreach ($name in @("APEX_STACK_TESTNET", "HL_TESTNET_ADDRESS", "HL_TESTNET_KEY")) {
    Remove-Item -LiteralPath ("Env:" + $name) -ErrorAction SilentlyContinue
}

# Load the testnet identity BEFORE launching either loop: otherwise the watch
# inherits no testnet settings and silently watches only paper runners.
$haveTestnet = $false
$envFile = Join-Path $root "state\testnet\run.ps1"
$lines = @()
if (Test-Path $envFile) {
    $lines = @(Get-Content $envFile | Where-Object { $_ -match '^\s*\$env:(APEX_STACK_TESTNET|HL_TESTNET_ADDRESS|HL_TESTNET_KEY)\s*=\s*"[^"]*"\s*$' })
}
if ($lines.Count -eq 3) {
    $values = @{}
    foreach ($l in $lines) {
        if ($l -match '^\s*\$env:(\w+)\s*=\s*"([^"]*)"\s*$') { $values[$Matches[1]] = $Matches[2] }
    }
    # state\testnet\runner.txt (no secret in it) picks which runner the copy follows, so switching never means editing the key's file.
    $runnerFile = Join-Path $root "state\testnet\runner.txt"
    if ($values.ContainsKey("APEX_STACK_TESTNET") -and (Test-Path $runnerFile)) {
        $chosen = ([string](Get-Content $runnerFile -TotalCount 1)).Trim()
        if ($chosen) { $values["APEX_STACK_TESTNET"] = $chosen }      # an unknown name fails the check below: the copy does not start
    }
    if ($values.Count -eq 3 -and $values.ContainsKey("HL_TESTNET_ADDRESS") -and
        $values.ContainsKey("HL_TESTNET_KEY") -and $values["HL_TESTNET_ADDRESS"] -and $values["HL_TESTNET_KEY"] -and
        $values["APEX_STACK_TESTNET"] -in @("stack", "stack_c", "stack_n", "stack_max", "stack_lab", "stack_max_1k", "stack_all", "stack_best", "stack_dyn", "stack_combo", "stack_core", "stack_omni")) {
        $haveTestnet = $true
    }
}

function Get-ApexLockState($root, $python, $loopName) {
    if (-not (Test-Path -LiteralPath (Join-Path $root "apex\singleton.py"))) { return 2 }
    $before = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try { Push-Location $root; & $python -m apex.singleton held $loopName 2>$null | Out-Null; $code = $LASTEXITCODE }
    finally { Pop-Location; $ErrorActionPreference = $before }
    return $code
}

function Test-ManagedApexProcess($root, $python, $loopName, [int]$procId, $pidFile) {
    # Verify PID still belongs to our managed APEX loop before Stop-Process:
    # lock held, python process, started before/at pidfile write, expected module, and checkout path.
    $expectedModules = @{ "stack_testnet" = "apex.live.stack_testnet"; "fast_watch" = "apex.live.fast_watch" }
    $expectedMod = $expectedModules[$loopName]
    if (-not $expectedMod -or $procId -le 0 -or -not (Test-Path -LiteralPath $pidFile)) { return $false }
    if ((Get-ApexLockState $root $python $loopName) -ne 0) { return $false }
    $p = Get-Process -Id $procId -ErrorAction SilentlyContinue
    if (-not $p -or $p.ProcessName -notmatch '^pythonw?$') { return $false }
    try {
        $pidWriteUtc = (Get-Item -LiteralPath $pidFile -ErrorAction Stop).LastWriteTimeUtc
        if ($p.StartTime.ToUniversalTime() -gt $pidWriteUtc.AddSeconds(5)) { return $false }
    } catch { return $false }
    $cim = Get-CimInstance Win32_Process -Filter "ProcessId = $procId" -ErrorAction SilentlyContinue
    if (-not $cim -or -not $cim.CommandLine) { return $false }
    $modPat = "(?<![^\s\\/])" + [regex]::Escape($expectedMod) + "(?!\S)"
    if ($cim.CommandLine -notmatch $modPat) { return $false }
    $normRoot = [IO.Path]::GetFullPath($root).TrimEnd('\')
    $before = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $cwd = & $python -c "import psutil,sys; print(psutil.Process(int(sys.argv[1])).cwd())" $procId 2>$null
        $cwdCode = $LASTEXITCODE
    } finally { $ErrorActionPreference = $before }
    if ($cwdCode -eq 0 -and $cwd) {
        $firstCwd = ([string]($cwd | Select-Object -First 1)).Trim()
        if ($firstCwd) {
            return [string]::Equals([IO.Path]::GetFullPath($firstCwd).TrimEnd('\'), $normRoot, [StringComparison]::OrdinalIgnoreCase)
        }
    }
    $cmdArgs = $cim.CommandLine.TrimStart()
    if ($cmdArgs.StartsWith('"')) {
        $endQ = $cmdArgs.IndexOf('"', 1)
        $cmdArgs = if ($endQ -gt 0) { $cmdArgs.Substring($endQ + 1) } else { "" }
    } else {
        $cmdArgs = $cmdArgs -replace '^\S+', ''
    }
    $rootPat = '(?<![^\s\x22\x27])' + [regex]::Escape($normRoot) + '(?=[\\/\s\x22\x27]|$)'
    return [bool]($cmdArgs.Replace('/', '\') -match $rootPat)
}

# A restart the owner asked for: state\testnet\RESTART makes this run stop the testnet copy and the fast watch
# (the PIDs their locks name, only after verifying lock, creation time, module and checkout path) so they start again below on the current code, runner.txt and gear.txt. The loops run in the task's
# own session, where an ordinary window cannot stop them (2026-11-15). Never while a pass holds the runners' state lock, so no order
# is cut off mid-cycle; the flag then waits for the next run.
$restartFlag = Join-Path $root "state\testnet\RESTART"
$stateLock = Join-Path $root "state\hl_core_exec\.lock"
if (Test-Path -LiteralPath $restartFlag) {
    if (Test-Path -LiteralPath $stateLock) {
        Note "restart requested, waiting: a runner pass holds state\hl_core_exec\.lock"
    } else {
      # The engine's own lock (byte 0 of state\hl_core_exec\.lock.os.lock, fix/laneA fd17cce): a pass on the new code holds it for its
      # whole run. Held by this run while it stops the loops, so no pass can start in between; the token-file look below stays for
      # loops still on the older code, which take the token file alone.
      $osLock = $null
      try { $osLock = Lock-RunnersOs $root (Get-Date) } catch { Note "restart requested, waiting: the runners' lock file could not be opened ($($_.Exception.GetType().Name))" }
      if (-not $osLock) {
        Note "restart requested, waiting: a runner pass holds state\hl_core_exec\.lock.os.lock (or it could not be opened)"
      } else {
      try {
        $deferred = $false
        foreach ($n in @("stack_testnet", "fast_watch")) {
            $pidFile = Join-Path $root "state\locks\$n.pid"
            $procId = 0
            $havePid = (Test-Path -LiteralPath $pidFile) -and [int]::TryParse((Get-Content -LiteralPath $pidFile -Raw).Trim(), [ref]$procId)
            $stopped = $false
            if ($havePid -and (Test-ManagedApexProcess $root $python $n $procId $pidFile)) {
                # Looked at again just before each stop: a pass may have taken the lock since the look above (review, 2026-11-18).
                if (Test-Path $stateLock) {
                    $deferred = $true
                    Note "restart requested, waiting: a runner pass took state\hl_core_exec\.lock before $n was stopped"
                    break
                }
                try {
                    Stop-Process -Id $procId -Force -ErrorAction Stop
                    $stopped = $true
                    Note "stopped $n PID $procId on the owner's restart request"
                } catch {
                    if (-not (Get-Process -Id $procId -ErrorAction SilentlyContinue)) {
                        $stopped = $true
                        Note "$n PID $procId exited before Stop-Process on the owner's restart request"
                    } else {
                        Note "restart could not stop $n PID ${procId}: $($_.Exception.Message)"
                    }
                }
            } elseif ($havePid -and (Get-Process -Id $procId -ErrorAction SilentlyContinue)) {
                Note "restart skipped $n PID ${procId}: process failed managed APEX identity check"
            }
            if (-not $stopped) {
                $lockState = Get-ApexLockState $root $python $n
                if ($lockState -ne 1) {
                    $deferred = $true
                    Note "restart deferred: $n singleton lock still not free (exit $lockState); keeping RESTART for the owning session"
                }
            }
        }
        if (-not $deferred) {
            Remove-Item -LiteralPath $restartFlag -Force
            Start-Sleep -Seconds 3
        }
      } finally { Unlock-Runners $osLock }
      }
    }
}

# One machine per account (deploy\README.md): once handed over, the server's tick and watch run the account, and a second copy here
# would trade the same testnet book from an older state.
$handedOver = Test-Path (Join-Path $root "state\HANDED_OVER.json")
if ($handedOver) { Note "handed over to the server (state\HANDED_OVER.json): not starting the testnet copy, the watch or the evidence copy" }

# scripts\install_deps.ps1 is replacing packages: a loop started now would load half old, half new files, or hold a file it must replace.
# It writes "<pid> <time>" and removes the flag when done. Honoured while that process lives; without a live PID, for 30 minutes after it
# was written (a crashed install then no longer stops anything).
$installing = Join-Path $root "state\app\INSTALLING"
if (Test-Path $installing) {
    $pauseFor = $null
    try {
        $installer = 0
        if ([int]::TryParse(((Get-Content $installing -Raw) -split '\s+')[0], [ref]$installer) -and $installer -gt 0 -and (Get-Process -Id $installer -ErrorAction SilentlyContinue)) {
            $pauseFor = "the installer (PID $installer) is still running"
        } elseif (((Get-Date) - (Get-Item $installing).LastWriteTime).TotalMinutes -lt 30) {
            $pauseFor = "written under 30 minutes ago"
        }
    } catch { $pauseFor = "unreadable" }
    if ($pauseFor) {
        Note "packages are being installed (state\app\INSTALLING, $pauseFor): nothing started this run"
        exit 0
    }
}

# Paper limits work without keys; configured testnet limits inherit the same identity as the runner.
if (-not $handedOver -and -not (Running "apex.live.fast_watch --loop" "fast_watch")) {
    Launch "apex.live.fast_watch --loop" "state\testnet\fast_watch.log" $haveTestnet
}

# Always on: it does nothing until mainnet is armed, and then it is the only thing on this PC that notices the mainnet loop has gone
# quiet for 12 minutes (2026-11-17). It must not be the mainnet loop itself; that one is started below only with restart_on_boot on.
if (-not (Running "apex.live.quiet_alert --loop" "quiet_alert")) { Launch "apex.live.quiet_alert --loop" "logs\quiet_alert.log" }

# Opt-in (audit Y13, 2026-11-21): with "restart_on_boot": true in state\mainnet\config.json, an armed mainnet loop that is not running
# (a reboot, a crash, a closed window) is started again through the owner's own launcher, state\mainnet\run.ps1, which this script runs
# and never reads. apex.live.restart_on_boot decides (exit 0: due; it checks the switch, ARMED on this machine, the launcher, and that the
# loop is not running: its lock, then its command line). This script still never names the real-money loop. The loop it starts sees
# APEX_MAINNET_RESTARTED and comes back under HALT: limits and FLATTEN run, nothing new opens. Off: never started here.
if (-not $handedOver) {
    # The switch first: with it off this block looks at nothing more and can stop nothing else in this script.
    try {
        $before = $ErrorActionPreference
        $ErrorActionPreference = "Continue"             # PowerShell 5.1 turns any stderr line into a stop
        # Never assign $LASTEXITCODE here: in a -File script that makes a script-scope copy that shadows the automatic variable, and every
        # later Running call would read $null and throw (review, 2026-11-21). A python that cannot start throws, and the catch below logs it.
        try { $why = & $python -m apex.live.restart_on_boot due 2>$null; $code = $LASTEXITCODE } finally { $ErrorActionPreference = $before }
        if ($code -ne 0 -and $code -ne 1) { Note "mainnet restart check failed (exit $code): $why" }
        if ($code -eq 0) {
            # A hidden launcher this script started that is still running without the loop's lock (it waits on something before python
            # starts): never a second one, which would pile up a launcher every 15 minutes. The owner's own window ("APEX Mainnet.bat",
            # powershell -NoExit) is not counted: it stays open after its loop crashed, and its live loop would hold the lock anyway.
            $launchers = @(Get-CimInstance Win32_Process -Filter "Name='powershell.exe' or Name='pwsh.exe'" |
                Where-Object { $_.CommandLine -and $_.CommandLine -match 'state\\mainnet\\run\.ps1' -and $_.CommandLine -notmatch '-NoExit' })
            if ($launchers.Count -gt 0) {
                Note "mainnet restart due, not started: a launcher is already running (PID $($launchers[0].ProcessId)) without the loop's lock"
            } else {
                $line = "powershell -NoProfile -ExecutionPolicy Bypass -File state\mainnet\run.ps1 >> logs\mainnet_loop.log 2>&1"
                try {
                    $env:APEX_MAINNET_RESTARTED = "keepalive"
                    Start-Process cmd.exe -WindowStyle Hidden -WorkingDirectory $root -ArgumentList "/c", $line
                } finally { Remove-Item -LiteralPath "Env:APEX_MAINNET_RESTARTED" -ErrorAction SilentlyContinue }
                Note "started the mainnet launcher (restart_on_boot): $why"
            }
        }
    } catch { Note "mainnet restart not tried: $($_.Exception.GetType().Name)" }
}

# Handed over: the server records the outcome feeds and full-rate quotes and makes the daily checks and the evidence copy. This PC stops
# here; only the quiet-loop watcher above is left (it does nothing unless this PC is armed).
if ($handedOver) { exit 0 }

# Missed outcome trades cannot be recovered, and this feed has no scheduled task unless the owner installs one.
if (-not (Running "apex.hl_outcomes trades" "hl_outcomes_trades")) {
    Launch "apex.hl_outcomes trades" "logs\hl_outcome_trades.log"
}

# The 10-minute outcome book recorder: it died at the 2026-11-10 restart and stayed down until the owner asked for it here (2026-11-12).
if (-not (Running "apex.hl_outcomes record" "hl_outcomes_record")) {
    Launch "apex.hl_outcomes record" "logs\hl_outcomes_record.log"
}

# Opt-in (2026-11-17): the full-rate quote recorder for the cross-venue measurement, only once the owner has put state\fullrate\RUN
# there, and never while state\fullrate\STOP is. Up to 1.5 GB a day of public quotes, so it is not started unasked.
if ((Test-Path (Join-Path $root "state\fullrate\RUN")) -and -not (Test-Path (Join-Path $root "state\fullrate\STOP")) -and -not (Running "apex.fullrate --loop" "fullrate")) {
    Launch "apex.fullrate --loop" "logs\fullrate_loop.log"
}

# Opt-in (2026-11-17): the twin-listing arbitrage executor on paper, only once the owner has put state\twin_exec\RUN there. It has a
# paper venue and no other. state\twin_exec\HALT stops its entries without ending the loop; removing RUN stops this restarting it.
if ((Test-Path (Join-Path $root "state\twin_exec\RUN")) -and -not (Running "apex.live.twin_exec --paper --loop" "twin_exec")) {
    Launch "apex.live.twin_exec --paper --loop" "logs\twin_exec.log"
}

# Wave 62 B17 (docs\pending\W62_RECORDER_SCHEDULE.md): the O4 manipulation alert writer, in SHADOW mode only. It polls public HL info
# reads (shared apex.ratelimit budget, research priority) every 15 s and writes state\paper\o4_manipulation_alert.json, a file no runner
# reads. Never armed here: --arm-live and --live-path are never passed and the arming variable is removed from this process before the
# start, so the loop cannot inherit it. Its per-poll status is in state\paper\o4_manipulation_alert_status.json, so its console output goes
# to NUL and only errors reach the log, which is cut at 8 MB before a start. state\o4_shadow\STOP keeps it from being started again.
function Limit-Log($relPath, [long]$maxBytes = 8MB) {
    $p = Join-Path $root $relPath
    if ((Test-Path -LiteralPath $p) -and (Get-Item -LiteralPath $p).Length -gt $maxBytes) {
        try { Move-Item -LiteralPath $p -Destination ($p + ".1") -Force; Note "rotated $relPath to $relPath.1" }
        catch { Note "could not rotate ${relPath}: $($_.Exception.GetType().Name)" }
    }
}
if (-not (Test-Path (Join-Path $root "state\o4_shadow\STOP")) -and -not (Running "apex.liq_desk.o4_alert_writer --allow-network --loop")) {
    Remove-Item -LiteralPath "Env:APEX_O4_ALERT_WRITER_ARM" -ErrorAction SilentlyContinue
    Limit-Log "logs\o4_alert_writer.err.log"
    $o4Line = "`"$python`" -X specialize=0 -m apex.liq_desk.o4_alert_writer --allow-network --loop --interval-s 15 >NUL 2>> logs\o4_alert_writer.err.log"
    Start-Process cmd.exe -WindowStyle Hidden -WorkingDirectory $root -ArgumentList "/c", $o4Line
    Note "started apex.liq_desk.o4_alert_writer --allow-network --loop (shadow)"
}

# Wave 23: Unified Master All-Stacks & 16-Family Live-Marked Paper Loop (zero keys, zero live orders; auto-heals after reboot).
# Only once the script exists: it lands in a separate change, and without this every pass started a cmd.exe that failed at once.
if ((Test-Path (Join-Path $root "scripts\run_master_all_stacks.py")) -and -not (Running "run_master_all_stacks.py --loop" "master_all_stacks")) {
    $masLine = "`"$python`" -X specialize=0 scripts\run_master_all_stacks.py --loop --interval-min 15 >> logs\master_all_stacks.log 2>&1"
    Start-Process cmd.exe -WindowStyle Hidden -WorkingDirectory $root -ArgumentList "/c", $masLine
    Note "started scripts\run_master_all_stacks.py --loop"
}

# The testnet copy starts only when the owner's three lines exist.
if (-not $handedOver -and -not (Running "apex.live.stack_testnet --loop" "stack_testnet")) {
    if ($haveTestnet) {
        Launch "apex.live.stack_testnet --loop" "state\testnet\loop.log" $true
    } else {
        Note "stack_testnet not started: state\testnet\run.ps1 does not set the three variables"
    }
}

# Once a day after 01:00 UTC: the full online check of the forward ledger (Bitcoin proofs, and every price and funding
# payment against Hyperliquid's public history; about 15 minutes of public reads, no key). The daily report reads the
# newest file. A file that exists is never rerun the same day, finished or not, so a failing check cannot loop.
$utc = (Get-Date).ToUniversalTime()
$verifyDir = Join-Path $root "reports\ledger_online"
$verifyOut = Join-Path $verifyDir ($utc.ToString("yyyy-MM-dd") + ".txt")
if ($utc.Hour -ge 1 -and -not (Test-Path $verifyOut)) {
    New-Item -ItemType Directory -Force $verifyDir | Out-Null
    Launch "apex.fund.ledger_verify --online" ("reports\ledger_online\" + $utc.ToString("yyyy-MM-dd") + ".txt")
}

# From 02:00 UTC: copy state\ (no testnet files, no keys) to the evidence branch of the private origin, so the forward record survives
# this PC (owner's approval 2026-11-12). Until 2026-11-18 it was tried once a day: a day whose 02:00 push failed (no internet, a
# sleeping PC) had no copy at all. Now every run hands it to the script with --if-due, which decides: due from 02:00 until the day's
# copy has succeeded, at most once an hour, and silent otherwise. Its result is in state\app\backup_status.json (the script's docstring).
if ($utc.Hour -ge 2 -and -not $handedOver) {
    $evidenceDir = Join-Path $root "reports\evidence"
    New-Item -ItemType Directory -Force $evidenceDir | Out-Null
    # Relative and unquoted, as in Launch: cmd /c strips the first and last quote of a line holding more than two, so a quoted
    # output path broke the line and nothing ran, every 15 minutes of 2026-11-13 until it was seen at 06:10 UTC.
    $line = "`"$python`" scripts\evidence_backup.py --push --if-due >> reports\evidence\" + $utc.ToString("yyyy-MM-dd") + ".txt 2>&1"
    Start-Process cmd.exe -WindowStyle Hidden -WorkingDirectory $root -ArgumentList "/c", $line
}

# The direction-neutral carry forward book (paper only, no keys, no orders; owner approval 2026-11-26): every run hands it to the
# script with --if-due, which ticks once per exchange hour and is silent otherwise (apex/fund/carry_forward_book.py). Its state is in
# state\paper\carry_book. Not started while a previous tick still runs. Relative, unquoted output path, as for the evidence copy.
if ((Test-Path (Join-Path $root "scripts\run_carry_book.py")) -and -not (Running "run_carry_book.py" "carry_book")) {
    $line = "`"$python`" -X specialize=0 scripts\run_carry_book.py --if-due >> logs\carry_book.log 2>&1"
    Start-Process cmd.exe -WindowStyle Hidden -WorkingDirectory $root -ArgumentList "/c", $line
}

# The Control Center (2026-11-20): started here when it is not running, so a crash, a reboot or a restart for new code brings it back
# within 15 minutes without anyone opening "APEX Control Center.bat". The owner's own "Stop app" writes state\app\APP_OFF and keeps it
# off; the next double-click of the .bat clears it. It serves on 127.0.0.1 only, as when started by hand.
# Verified via /api/ping JSON signature (matching apex/app/server.py _already_running), not a bare TCP connect on port 8765.
function Test-ControlCenterUp([int]$Port = 8765) {
    try {
        $req = [Net.HttpWebRequest]::Create("http://127.0.0.1:$Port/api/ping")
        $req.Timeout = 1500; $req.ReadWriteTimeout = 1000; $req.AllowAutoRedirect = $false; $req.Proxy = $null
        $resp = $req.GetResponse()
        try {
            if ([int]$resp.StatusCode -ne 200 -or $resp.ContentLength -lt 2 -or $resp.ContentLength -gt 16384) { $req.Abort(); return $false }
            $stream = $resp.GetResponseStream(); $ms = New-Object IO.MemoryStream; $buf = New-Object byte[] 4096
            $sw = [Diagnostics.Stopwatch]::StartNew()
            try {
                while (($read = $stream.Read($buf, 0, $buf.Length)) -gt 0) {
                    if (($ms.Length + $read) -gt 16384 -or $sw.ElapsedMilliseconds -gt 1500) { $req.Abort(); return $false }
                    $ms.Write($buf, 0, $read)
                }
                if ($sw.ElapsedMilliseconds -gt 1500 -or $ms.Length -lt 2) { return $false }
                $body = [Text.Encoding]::UTF8.GetString($ms.ToArray()).Trim()
            } finally { $ms.Dispose(); $stream.Dispose() }
        } finally { $resp.Close() }
        if (-not ($body.StartsWith("{") -and $body.EndsWith("}"))) { return $false }
        $ping = $body | ConvertFrom-Json
        return (($ping -is [pscustomobject]) -and ($ping.app -ceq "apex-control-center"))
    } catch { return $false }
}
$appUp = Test-ControlCenterUp 8765
if (-not (Test-Path (Join-Path $root "state\app\APP_OFF")) -and -not $appUp) {
    Note "Control Center not running: starting it"
    Launch "apex.app" "logs\app.log"
}
