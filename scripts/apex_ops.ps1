# Shared steps for the scripts that stop APEX's testnet loops on the owner's behalf (deploy\pc_handover.ps1, scripts\install_deps.ps1).
# Dot-source it after python_path.ps1:   . (Join-Path $PSScriptRoot "apex_ops.ps1")
#
#   Get-ArmedReason $root $py      why nothing may be stopped or swapped now (this PC is ARMED for real money, or its mainnet loop runs,
#                                  or that cannot be told), else $null
#   Lock-Runners $root $minutes    the runners' state lock, waited for up to $minutes, so no loop is stopped in the middle of a pass that is
#                                  placing orders; $null when it could not be had in time. Release it with Unlock-Runners.
#   Stop-TestnetLoops $root $py    stops the testnet copy and the five-minute watch (Stop-ApexLoops for any names): only a PID that a pid
#                                  file names, that is python, and only while `python -m apex.singleton held <name>` says that loop is alive.
#   Lock-RunnersOs $root $deadline the OS lock alone (keepalive's RESTART, which keeps its own look at the token file)
#   Wait-KeepaliveIdle $minutes    waits until no keepalive run is in progress (bounded)
#   Write-InstallPause $path       writes state\app\INSTALLING for keepalive
#
# The runners' lock exists in two forms while the engine moves from one to the other (apex/live/stack_exec.py state_lock):
#   old   state\hl_core_exec\.lock, created exclusively; whoever creates it holds it (stale after 30 minutes)
#   new   an operating-system lock on byte 0 of state\hl_core_exec\.lock.os.lock (msvcrt.locking, the same Windows LockFile as
#         FileStream.Lock; the file is never removed), with the token file .lock written by the holder ("<pid> <time> <host>") only while
#         held (fix/laneA fd17cce). An earlier draft of that change named the file .lock.os; it is locked too where it exists.
# Lock-Runners takes both: the OS lock (always on .lock.os.lock, created if need be), then the token file exclusively, so a loop on either
# version of the code waits.

function Get-ArmedReason($root, $py) {
    if (Test-Path (Join-Path $root "state\mainnet\ARMED")) {
        return "this PC is ARMED for real money. In the Control Center: Go live, Flatten, wait until the account is flat on Hyperliquid, Disarm. Then run this again."
    }
    $before = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try { Push-Location $root; & $py -m apex.singleton held mainnet 2>$null | Out-Null; $code = $LASTEXITCODE }
    finally { Pop-Location; $ErrorActionPreference = $before }
    if ($code -eq 0) { return "the real-money loop is running on this PC (the 'APEX Mainnet' window). Disarm it in the Control Center and let it end first." }
    if ($code -ne 1) { return "could not tell whether the real-money loop is running (apex.singleton exit $code)." }
    return $null
}

function Lock-RunnersOs($root, [datetime]$deadline) {
    # The engine's OS lock (fix/laneA fd17cce): byte 0 of state\hl_core_exec\.lock.os.lock, a file that is never removed. It is opened with
    # OpenOrCreate and locked whether or not it exists yet: a lock file that a pass creates a moment later must still find this one
    # holding it (review, 2026-11-18). The earlier draft's .lock.os is locked only where it is already there. A handle, or $null at the deadline.
    $dir = Join-Path $root "state\hl_core_exec"
    New-Item -ItemType Directory -Force $dir | Out-Null
    $h = [pscustomobject]@{ Os = @(); Token = $null; TokenPath = (Join-Path $dir ".lock") }
    $said = $false
    try {
        foreach ($osPath in @((Join-Path $dir ".lock.os.lock"), (Join-Path $dir ".lock.os"))) {
            if ($osPath.EndsWith(".lock.os") -and -not (Test-Path -LiteralPath $osPath)) { continue }
            $fs = [IO.File]::Open($osPath, [IO.FileMode]::OpenOrCreate, [IO.FileAccess]::ReadWrite, [IO.FileShare]::ReadWrite)
            $h.Os += $fs                                              # closed by Unlock-Runners whether or not it was locked
            while ($true) {
                try { $fs.Lock(0, 1); break }
                catch [System.IO.IOException] {
                    if ((Get-Date) -ge $deadline) { Unlock-Runners $h; return $null }
                    if (-not $said) { Write-Host "  waiting: a runner pass is placing orders (it holds $osPath)"; $said = $true }
                    Start-Sleep -Seconds 5
                }
            }
        }
    } catch { Unlock-Runners $h; throw }
    return $h
}

function Lock-Runners($root, [double]$minutes = 15) {
    $deadline = (Get-Date).AddMinutes($minutes)
    $h = Lock-RunnersOs $root $deadline
    if (-not $h) { return $null }
    $tokenPath = $h.TokenPath
    $said = $false
    try {
        while ($true) {
            try {
                $fs = [IO.File]::Open($tokenPath, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write, [IO.FileShare]::None)
                $inv = [Globalization.CultureInfo]::InvariantCulture
                $h.Token = [string]::Format($inv, "{0} {1:F6} pc-script", $PID, [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds() / 1000.0)
                $bytes = [Text.Encoding]::UTF8.GetBytes($h.Token)
                try { $fs.Write($bytes, 0, $bytes.Length) } finally { $fs.Close() }
                return $h
            } catch [System.IO.IOException], [System.UnauthorizedAccessException] {
                # The token file exists (or is being replaced this moment). With the OS lock held, a token naming a host
                # ("<pid> <time> <host>") was left by a holder that is gone; a two-part token is the old code's, which keeps its own rule:
                # free after 30 minutes without a refresh.
                try {
                    $held = ([IO.File]::ReadAllText($tokenPath)).Trim()
                    $age = ((Get-Date) - (Get-Item -LiteralPath $tokenPath).LastWriteTime).TotalMinutes
                    if (($h.Os.Count -gt 0 -and ($held -split '\s+').Count -ge 3) -or $age -gt 30) {
                        Remove-Item -LiteralPath $tokenPath -Force; continue
                    }
                } catch { }
                if ((Get-Date) -ge $deadline) { Unlock-Runners $h; return $null }
                if (-not $said) { Write-Host "  waiting: a runner pass holds the runners' state (state\hl_core_exec\.lock)"; $said = $true }
                Start-Sleep -Seconds 5
            }
        }
    } catch { Unlock-Runners $h; throw }
}

function Unlock-Runners($h) {
    if (-not $h) { return }
    if ($h.Token) {
        try { if (([IO.File]::ReadAllText($h.TokenPath)).Trim() -eq $h.Token) { Remove-Item -LiteralPath $h.TokenPath -Force } } catch { }
        $h.Token = $null
    }
    foreach ($fs in @($h.Os)) {
        try { $fs.Unlock(0, 1) } catch { }
        $fs.Close()
    }
    $h.Os = @()
}

function Stop-TestnetLoops($root, $py) {
    return Stop-ApexLoops $root $py @("stack_testnet", "fast_watch")
}

function Stop-ApexLoops($root, $py, [string[]]$names) {
    # Each named loop (apex.singleton's names), only while `python -m apex.singleton held <name>` says it is alive, by the PID its pid file
    # names, and only if that is a python process. Returns the names stopped.
    $stopped = @()
    foreach ($n in $names) {
        $before = $ErrorActionPreference
        $ErrorActionPreference = "Continue"
        try { Push-Location $root; & $py -m apex.singleton held $n 2>$null | Out-Null; $code = $LASTEXITCODE }
        finally { Pop-Location; $ErrorActionPreference = $before }
        if ($code -ne 0) { continue }                                  # not running (1) or unknown (2): never kill on a guess
        $pidFile = Join-Path $root "state\locks\$n.pid"
        if (-not (Test-Path $pidFile)) { continue }
        $procId = 0
        if (-not [int]::TryParse((Get-Content $pidFile -Raw).Trim(), [ref]$procId)) { continue }
        $p = Get-Process -Id $procId -ErrorAction SilentlyContinue
        if ($p -and $p.ProcessName -match '^pythonw?$') {
            Stop-Process -Id $procId -Force
            $stopped += $n
            Write-Host "  stopped        $n (PID $procId)"
        }
    }
    return $stopped
}

function Wait-KeepaliveIdle([double]$minutes = 2) {
    # After a marker or a pause flag is written, a keepalive run that started just before it may still launch a loop. Waits (bounded)
    # until the "APEX keepalive" task is not running; $true when it is idle (or not installed), $false at the limit.
    $until = (Get-Date).AddMinutes($minutes)
    $said = $false
    while ($true) {
        $t = Get-ScheduledTask -TaskName "APEX keepalive" -ErrorAction SilentlyContinue
        if (-not $t -or $t.State -ne "Running") { return $true }
        if ((Get-Date) -ge $until) { return $false }
        if (-not $said) { Write-Host "  waiting: a keepalive run is in progress"; $said = $true }
        Start-Sleep -Seconds 3
    }
}

function Write-InstallPause($path) {
    # state\app\INSTALLING: "<pid> <time>". keepalive honours it while that PID is alive, else for 30 minutes after it was written.
    New-Item -ItemType Directory -Force (Split-Path -Parent $path) | Out-Null
    [IO.File]::WriteAllText($path, [string]::Format([Globalization.CultureInfo]::InvariantCulture, "{0} {1:s}Z", $PID, (Get-Date).ToUniversalTime()))
}
