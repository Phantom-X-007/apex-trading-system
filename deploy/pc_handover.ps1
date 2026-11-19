# The one-machine rule, as a script: once the Tokyo server runs APEX and its status reads healthy, this makes the PC stop running the
# testnet account and the recorders, so two copies never trade one account or write two diverging records (deploy/README.md,
# "After it is running"). Start it by double-clicking deploy\pc_handover.bat; it asks for administrator rights once.
#
# What it does, in order:
#   1. Refuses while this PC is ARMED for real money or its mainnet loop runs: flatten and disarm first (deploy/README.md, "The order").
#   2. Asks you to type YES.
#   3. Takes the runners' state lock (waiting up to 15 minutes for a pass that is placing orders). If it cannot, it stops there and has
#      changed nothing: run it again later.
#   4. Writes state\HANDED_OVER.json first. While it exists, keepalive starts neither testnet loop and makes no evidence copy (the server's
#      is the live one), "APEX Install Tasks.bat" installs no trading task, and the evidence copy refuses to push from this PC.
#   5. Disables the PC tasks the server replaces: APEX keepalive (the testnet copy, the five-minute watch, the evidence copy), APEX fund
#      (the hourly passes, the testnet runners included), APEX recorder, and APEX outcomes / outcome trades / fullrate where installed.
#      The running recorder, outcome and fullrate task instances are stopped; a running "APEX fund" pass is left to finish its hour.
#      The Control Center and the crypto paper book stay: they hold no account. (The paper book does not run on the server.)
#   6. Waits (up to 2 minutes) for a keepalive run in progress to end, then stops the testnet copy and the five-minute watch, and the
#      outcome and full-rate recorders keepalive started, while it holds the lock (scripts\apex_ops.ps1 Stop-ApexLoops), then lets go.
# Undo (the PC takes over again, after the server was stopped the same way):  deploy\pc_handover_undo.bat
# It never touches the real-money loop: that has no task. The lock on the account is the exchange's: one approved API wallet, its key on one machine.
param([switch]$Undo, [string]$Server = "", [switch]$Yes, [switch]$NoPause)
$ErrorActionPreference = "Continue"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
. (Join-Path $root "scripts\python_path.ps1")
. (Join-Path $root "scripts\apex_ops.ps1")
$marker = Join-Path $root "state\HANDED_OVER.json"
$tasks = @("APEX keepalive", "APEX fund", "APEX recorder", "APEX outcomes", "APEX outcome trades", "APEX fullrate")
$stopNow = @("APEX recorder", "APEX outcomes", "APEX outcome trades", "APEX fullrate")      # never "APEX fund": a pass mid-hour finishes

function Done($code, $text) {
    Write-Host ""
    if ($code -eq 0) { Write-Host $text -ForegroundColor Green } else { Write-Host $text -ForegroundColor Red }
    if (-not $NoPause) { Read-Host "Press Enter to close" | Out-Null }
    exit $code
}
function Save-Json($path, $obj) {
    New-Item -ItemType Directory -Force (Split-Path -Parent $path) | Out-Null
    [IO.File]::WriteAllText($path, ($obj | ConvertTo-Json -Depth 4), (New-Object Text.UTF8Encoding $false))   # no BOM: Python reads it
}

$admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $admin) { Done 1 "Not elevated. Double-click deploy\pc_handover.bat instead; it asks for administrator rights." }

if ($Undo) {
    if (-not (Test-Path $marker)) { Done 1 "This PC was not handed over (no state\HANDED_OVER.json). Nothing to undo." }
    $rec = Get-Content $marker -Raw | ConvertFrom-Json
    Write-Host "This gives the PC back the testnet account and the recorders. Do it only after the server's services are stopped"
    Write-Host "(docker compose -f deploy/compose.yml down) and its state was copied back here, or the two will diverge."
    if (-not $Yes -and (Read-Host "Type YES to continue") -ne "YES") { Done 1 "Nothing changed." }
    foreach ($t in @($rec.disabled)) {
        if ($t -and (Get-ScheduledTask -TaskName $t -ErrorAction SilentlyContinue)) { Enable-ScheduledTask -TaskName $t | Out-Null; Write-Host "  enabled  $t" }
    }
    Move-Item -LiteralPath $marker -Destination ($marker + ".undone-" + (Get-Date).ToUniversalTime().ToString("yyyyMMddTHHmmss")) -Force
    Done 0 "Undone. Double-click 'APEX Install Tasks.bat' next, so every task is current."
}

# 1. Real money first: a handover with an armed account or a running loop is the case the eight steps in deploy/README.md exist for.
try { $py = Get-ApexPython } catch { Done 1 $_.Exception.Message }
$why = Get-ArmedReason $root $py
if ($why) { Done 1 "REFUSED: $why" }

if (Test-Path $marker) { Write-Host "Already handed over before; the tasks are disabled again and the marker refreshed." }
if (-not $Server) { $Server = Read-Host "The server's name (its APEX_HOST_ID, e.g. tokyo-1)" }
Write-Host ""
Write-Host "This PC stops running the testnet account, the market recorder and the evidence copy, because the server '$Server' runs them now."
Write-Host "The Control Center and the crypto paper book keep running here."
if (-not $Yes -and (Read-Host "Type YES to continue") -ne "YES") { Done 1 "Nothing changed." }

# 3. The lock, or nothing: a timeout changes nothing on this PC.
$lock = Lock-Runners $root 15
if (-not $lock) { Done 1 "A runner pass held the runners' lock for 15 minutes, so nothing was changed. Run this again in a few minutes." }

$problems = @()
$disabled = @()
$stopped = @()
function Save-Marker { Save-Json $marker ([ordered]@{ at = (Get-Date).ToUniversalTime().ToString("s") + "Z"; server = $Server; by = "$env:USERDOMAIN\$env:USERNAME"; disabled = $disabled; stopped = $stopped }) }
try {
    # 4. The marker first: from here on keepalive (and the app's "Run keepalive now") starts no testnet loop and no recorder.
    Save-Marker
    # 5. The tasks, so nothing restarts what step 6 stops. The marker is saved after each one, so an interruption still leaves a record
    #    of what was disabled (undo reads it).
    foreach ($t in $tasks) {
        $task = Get-ScheduledTask -TaskName $t -ErrorAction SilentlyContinue
        if (-not $task) { Write-Host "  not installed  $t"; continue }
        try { Disable-ScheduledTask -TaskName $t -ErrorAction Stop | Out-Null; $disabled += $t; Write-Host "  disabled       $t"; Save-Marker }
        catch { $problems += "could not disable $t ($($_.Exception.Message))" }
        if ($stopNow -contains $t) {
            try { Stop-ScheduledTask -TaskName $t -ErrorAction Stop; Write-Host "  stopped task   $t" }
            catch { $problems += "could not stop the running $t ($($_.Exception.Message))" }
        }
    }
    # A keepalive run that started before the marker may still be launching a loop: let it end (bounded) before stopping them.
    if (-not (Wait-KeepaliveIdle 2)) { $problems += "a keepalive run was still in progress after 2 minutes; a loop it started may still run (run this again)" }
    # 6. The loops: the testnet copy and the watch, while no pass can be in the middle of placing orders, and the public recorders
    #    keepalive starts (outcome trades and books, full-rate quotes): the server records them now.
    $stopped = @(Stop-ApexLoops $root $py @("stack_testnet", "fast_watch", "hl_outcomes_trades", "hl_outcomes_record", "fullrate"))
    Save-Marker
} catch {
    $problems += $_.Exception.Message
} finally {
    Unlock-Runners $lock
}
if ($problems) {
    Done 1 ("Handed over to '$Server' with problems (state\HANDED_OVER.json is in place, so keepalive starts no testnet loop): " + ($problems -join "; ") + ". Run this again.")
}
Done 0 "Handed over to '$Server'. Use the server's Control Center from now on (deploy/README.md, 'The app, over Tailscale')."
