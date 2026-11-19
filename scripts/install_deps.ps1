# Installs the Python packages APEX runs on, at the versions the tests passed with (requirements.lock, made by scripts\make_lock.py).
# Start it by double-clicking "APEX Install Packages.bat". It needs the internet (python.org's package index) and takes a few minutes.
#
# In order:
#   1. Checks what differs; does nothing when everything already matches.
#   2. Refuses while this PC is ARMED for real money or its mainnet loop runs (the same check as deploy\pc_handover.ps1): packages are
#      never swapped under a loop that trades real money.
#   3. Pauses keepalive (state\app\INSTALLING holds this process's PID; keepalive honours it while that PID lives, else 30 minutes),
#      takes the runners' lock, waits for a keepalive run in progress to end, and stops the testnet copy and the five-minute watch, so
#      neither is cut off in the middle of placing orders (scripts\apex_ops.ps1). The lock is held until pip and the check finish.
#   4. Installs. Packages with compiled code (the lock's "# binary-only:" line) come only as ready-made wheels: building one here would
#      need a compiler and could hang. A missing wheel stops the whole install before anything is changed, with a clear message.
#   5. Lifts the pause and sets state\testnet\RESTART, so every loop starts again on the new packages within 15 minutes.
# Optional: -Research also installs statsmodels (apex\pairs_arb.py, research only).
param([switch]$Research, [switch]$NoPause)
$ErrorActionPreference = "Continue"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
. (Join-Path $PSScriptRoot "python_path.ps1")
. (Join-Path $PSScriptRoot "apex_ops.ps1")
$pause = Join-Path $root "state\app\INSTALLING"
function Done($code, $text) {
    Remove-Item -LiteralPath $pause -Force -ErrorAction SilentlyContinue
    Write-Host ""
    if ($code -eq 0) { Write-Host $text -ForegroundColor Green } else { Write-Host $text -ForegroundColor Red }
    if (-not $NoPause) { Read-Host "Press Enter to close" | Out-Null }
    exit $code
}
try { $py = Get-ApexPython } catch { Done 1 $_.Exception.Message }
Write-Host "Python: $py"
& $py scripts\make_lock.py --check
if ($LASTEXITCODE -eq 0 -and -not $Research) { Done 0 "Nothing to do: every package already matches requirements.lock." }

$why = Get-ArmedReason $root $py
if ($why) { Done 1 "REFUSED, nothing was installed: $why" }

$handedOver = Test-Path (Join-Path $root "state\HANDED_OVER.json")
Write-InstallPause $pause                                            # keepalive starts nothing while this process lives
$lock = $null
$failed = $null
try {
    if (-not $handedOver) {
        $lock = Lock-Runners $root 15
        if (-not $lock) { $failed = "A runner pass held the runners' lock for 15 minutes, so nothing was installed. Run this again in a few minutes." }
        else {
            if (-not (Wait-KeepaliveIdle 2)) { $failed = "A keepalive run was still in progress after 2 minutes, so nothing was installed. Run this again." }
            else {
                $stopped = @(Stop-TestnetLoops $root $py)
                if ($stopped.Count) { Start-Sleep -Seconds 3 }        # let Windows release the files they had open
            }
        }
    }
    if (-not $failed) {
        & $py -m pip --version 2>$null | Out-Null
        if ($LASTEXITCODE -ne 0) { & $py -m ensurepip --upgrade }
        $binary = ((Get-Content (Join-Path $root "requirements.lock") | Where-Object { $_ -like "# binary-only:*" } | Select-Object -First 1) -replace '^# binary-only:\s*', '').Trim()
        $args_ = @("-m", "pip", "install", "--prefer-binary", "-r", "requirements.lock")
        if ($binary) { $args_ += @("--only-binary", $binary) }
        if ($Research) { $args_ += @("statsmodels") }
        Write-InstallPause $pause                                    # refreshed: the wait for the lock may have taken minutes
        # Each line as plain text: Windows PowerShell 5.1 shows a native program's stderr (pip's warnings) as red errors otherwise.
        & $py @args_ 2>&1 | ForEach-Object { "$_" } | Tee-Object -Variable lines | Out-Host
        $code = $LASTEXITCODE
        $text = ($lines | Out-String)
        if ($code -ne 0 -and $text -match "No matching distribution|Could not find a version") {
            $failed = ("A package has no ready-made version for this PC's Python ($py). Nothing was changed. APEX needs 64-bit Python 3.13; " +
                       "if that is what is installed, send the text above to whoever looks after APEX (they check it with scripts\check_lock_wheels.py).")
        } elseif ($code -ne 0 -and $text -match "Permission denied|Access is denied|WinError 5") {
            Write-Host "Trying again into your own user folder (the Python folder was not writable)..."
            & $py @($args_ + "--user") 2>&1 | ForEach-Object { "$_" } | Out-Host
        }
        if (-not $failed) {
            & $py scripts\make_lock.py --check
            if ($LASTEXITCODE -ne 0) { $failed = "Some packages still differ (listed above). A program may be holding one open: restart the PC, then run this again." }
        }
    }
} finally {
    Unlock-Runners $lock                                             # held until pip and the check are done: no pass starts on half-installed packages
}
if ($failed) { Done 1 $failed }
if ($handedOver) { Done 0 "Done. (This PC was handed over to the server, so no loop here needs a restart.)" }
New-Item -ItemType Directory -Force (Join-Path $root "state\testnet") | Out-Null
New-Item -ItemType File -Force (Join-Path $root "state\testnet\RESTART") | Out-Null
Done 0 "Done. Keepalive starts the testnet copy and the watch again on the new packages within 15 minutes."
