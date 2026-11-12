# Starts the session loops if they are not running: the testnet copy of one stack runner, the five-minute limit watch, the
# outcome market trade feed and the outcome book recorder (public data, no key).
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

function Running($what) {
    $found = Get-CimInstance Win32_Process -Filter "Name='python.exe' or Name='pythonw.exe'" |
        Where-Object { $_.CommandLine -and $_.CommandLine -match [regex]::Escape($what) }
    return [bool]$found
}

function Note($text) {
    Add-Content -Path $log -Value ("{0} {1}" -f (Get-Date).ToUniversalTime().ToString("s"), $text) -Encoding utf8
}

# cmd's >> appends the bytes python writes (UTF-8). PowerShell 5.1's *>> would append UTF-16 to a UTF-8 log.
function Launch($what, $logPath) {
    $line = "`"$python`" -m $what >> $logPath 2>&1"
    Start-Process cmd.exe -WindowStyle Hidden -WorkingDirectory $root -ArgumentList "/c", $line
    Note "started $what"
}

$python = (Get-Command python -ErrorAction SilentlyContinue).Source
if (-not $python) { $python = "C:\Python313\python.exe" }
$env:PYTHONIOENCODING = "utf-8"

# The limit watch needs no key.
if (-not (Running "apex.live.fast_watch --loop")) {
    Launch "apex.live.fast_watch --loop" "state\testnet\fast_watch.log"
}

# Missed outcome trades cannot be recovered, and this feed has no scheduled task unless the owner installs one.
if (-not (Running "apex.hl_outcomes trades")) {
    Launch "apex.hl_outcomes trades" "logs\hl_outcome_trades.log"
}

# The 10-minute outcome book recorder: it died at the 2026-11-10 restart and stayed down until the owner asked for it here (2026-11-12).
if (-not (Running "apex.hl_outcomes record")) {
    Launch "apex.hl_outcomes record" "logs\hl_outcomes_record.log"
}

# The testnet copy starts only when the owner's three lines exist.
if (-not (Running "apex.live.stack_testnet --loop")) {
    $envFile = Join-Path $root "state\testnet\run.ps1"
    $lines = @()
    if (Test-Path $envFile) {
        $lines = @(Get-Content $envFile | Where-Object { $_ -match '^\s*\$env:(APEX_STACK_TESTNET|HL_TESTNET_ADDRESS|HL_TESTNET_KEY)\s*=\s*"[^"]*"\s*$' })
    }
    if ($lines.Count -eq 3) {
        foreach ($l in $lines) {
            if ($l -match '^\s*\$env:(\w+)\s*=\s*"([^"]*)"\s*$') { Set-Item -Path ("Env:" + $Matches[1]) -Value $Matches[2] }
        }
        Launch "apex.live.stack_testnet --loop" "state\testnet\loop.log"
        Remove-Item Env:HL_TESTNET_KEY
    } else {
        Note "stack_testnet not started: state\testnet\run.ps1 does not set the three variables"
    }
}
