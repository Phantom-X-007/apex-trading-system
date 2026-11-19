# Starts the session loops if they are not running: the testnet copy of one stack runner, the five-minute limit watch, the
# outcome market trade feed and the outcome book recorder (public data, no key), and the watcher that tells the owner when an armed
# mainnet loop goes quiet (it reads state files and sends alerts; no key). Two more only where the owner asked for them with a RUN
# file: the full-rate quote recorder and the paper twin executor (both public data, no key).
# They used to live in a window the owner kept open, so a restart of the PC ended them without a word (2026-11-11, 05:44).
# Safe to run any number of times: a loop that is already running is left alone. Testnet only; there is no mainnet path in any of them.
#
# The testnet account and key are read from state\testnet\run.ps1 (git-ignored), the same lines the owner already keeps there.
# They are set in this process only, inherited by the loop it starts, and stored nowhere else.
# Run by hand:    powershell -ExecutionPolicy Bypass -File scripts\keepalive.ps1
# Run by itself:  scripts\install_keepalive_task.ps1 registers it at logon and every 15 minutes.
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
    $found =Get-CimInstance Win32_Process -Filter "Name='python.exe' or Name='pythonw.exe'" |
        Where-Object { $_.CommandLine -and $_.CommandLine -match ("(?<!\S)" + [regex]::Escape($what) + "(?!\S)") }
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

$python = (Get-Command python -ErrorAction SilentlyContinue).Source
if (-not $python) { $python = "C:\Python313\python.exe" }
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
        $values["APEX_STACK_TESTNET"] -in @("stack", "stack_c", "stack_n", "stack_max", "stack_lab", "stack_max_1k", "stack_all", "stack_best", "stack_dyn", "stack_combo")) {
        $haveTestnet = $true
    }
}

# A restart the owner asked for: state\testnet\RESTART makes this run stop the testnet copy and the fast watch
# (the PIDs their locks name, only if they are python) so they start again below on the current code, runner.txt and gear.txt. The loops run in the task's
# own session, where an ordinary window cannot stop them (2026-11-15). Never while a pass holds the runners' state lock, so no order
# is cut off mid-cycle; the flag then waits for the next run.
$restartFlag = Join-Path $root "state\testnet\RESTART"
$stateLock = Join-Path $root "state\hl_core_exec\.lock"
if (Test-Path $restartFlag) {
    if (Test-Path $stateLock) {
        Note "restart requested, waiting: a runner pass holds state\hl_core_exec\.lock"
    } else {
        $deferred = $false
        foreach ($n in @("stack_testnet", "fast_watch")) {
            $pidFile = Join-Path $root "state\locks\$n.pid"
            if (-not (Test-Path $pidFile)) { continue }
            $procId = 0
            if (-not [int]::TryParse((Get-Content $pidFile -Raw).Trim(), [ref]$procId)) { continue }
            $p = Get-Process -Id $procId -ErrorAction SilentlyContinue
            if ($p -and $p.ProcessName -match '^pythonw?$') {
                # Looked at again just before each stop: a pass may have taken the lock since the look above (review, 2026-11-18).
                if (Test-Path $stateLock) {
                    $deferred = $true
                    Note "restart requested, waiting: a runner pass took state\hl_core_exec\.lock before $n was stopped"
                    break
                }
                Stop-Process -Id $procId -Force
                Note "stopped $n PID $procId on the owner's restart request"
            }
        }
        if (-not $deferred) {
            Remove-Item -LiteralPath $restartFlag -Force
            Start-Sleep -Seconds 3
        }
    }
}

# Paper limits work without keys; configured testnet limits inherit the same identity as the runner.
if (-not (Running "apex.live.fast_watch --loop" "fast_watch")) {
    Launch "apex.live.fast_watch --loop" "state\testnet\fast_watch.log" $haveTestnet
}

# Always on: it does nothing until mainnet is armed, and then it is the only thing on this PC that notices the mainnet loop has gone
# quiet for 12 minutes (2026-11-17). It must not be the mainnet loop itself, and this script never starts that one.
if (-not (Running "apex.live.quiet_alert --loop" "quiet_alert")) { Launch "apex.live.quiet_alert --loop" "logs\quiet_alert.log" }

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

# The testnet copy starts only when the owner's three lines exist.
if (-not (Running "apex.live.stack_testnet --loop" "stack_testnet")) {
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

# Once a day after 02:00 UTC: copy state\ (no testnet files, no keys) to the evidence branch of the private origin,
# so the forward record survives this PC (owner's approval 2026-11-12). Same once-a-day rule as above.
$evidenceDir = Join-Path $root "reports\evidence"
$evidenceOut = Join-Path $evidenceDir ($utc.ToString("yyyy-MM-dd") + ".txt")
if ($utc.Hour -ge 2 -and -not (Test-Path $evidenceOut)) {
    New-Item -ItemType Directory -Force $evidenceDir | Out-Null
    # Relative and unquoted, as in Launch: cmd /c strips the first and last quote of a line holding more than two, so a quoted
    # output path broke the line and nothing ran, every 15 minutes of 2026-11-13 until it was seen at 06:10 UTC.
    $line = "`"$python`" scripts\evidence_backup.py --push >> reports\evidence\" + $utc.ToString("yyyy-MM-dd") + ".txt 2>&1"
    Start-Process cmd.exe -WindowStyle Hidden -WorkingDirectory $root -ArgumentList "/c", $line
    Note "started evidence backup"
}
