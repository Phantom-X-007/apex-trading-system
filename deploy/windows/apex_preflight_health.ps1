<#
.SYNOPSIS
    APEX Windows 11 Single-Command Local Health & Preflight Check (Wave 49 / S7-A, Pure Lane A).

.DESCRIPTION
    Strictly READ-ONLY operational preflight for Windows 11 workstations.
    - NEVER creates, modifies, or deletes `state/mainnet/ARMED`, `state/paper/GLOBAL_HALT`, or any state/ledger file.
    - NEVER reads `.env*`, `state/app/token*`, `state/app/viewers.json`, `*.key`, `*.pem`, or any secret material.
    - Verifies local toolchains (Python, Node, Git), disarmed environment posture, `apex.security_audit` (7/7 PASS),
      `fleet_supervisor.mjs --dry-run-plan` (11/11 bots disarmed), `verify_image_pins.py`, `mev_bot` 18/18 launch lock,
      optional `rust/apex-napi` native bridge presence, and local disk free space.

.PARAMETER Root
    Repository root directory (defaults to the parent of `deploy/`).

.PARAMETER Json
    Emit structured JSON report to stdout instead of human-readable table.

.PARAMETER SkipSubprocessChecks
    Skip invoking Python/Node verification subprocesses (fast static path check only).

.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File deploy\windows\apex_preflight_health.ps1
    powershell -NoProfile -ExecutionPolicy Bypass -File deploy\windows\apex_preflight_health.ps1 -Json
#>
[CmdletBinding()]
param(
    [string]$Root = "",
    [switch]$Json,
    [switch]$SkipSubprocessChecks,
    [double]$MinFreeDiskGb = 1.0
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
if ([string]::IsNullOrWhiteSpace($Root)) {
    $ResolvedRoot = (Resolve-Path (Join-Path $ScriptDir "..\..")).Path
} else {
    $ResolvedRoot = (Resolve-Path $Root).Path
}

function New-CheckResult {
    param(
        [string]$Name,
        [bool]$Ok,
        [string]$Status,
        [string]$Detail
    )
    return [ordered]@{
        name   = $Name
        ok     = $Ok
        status = $Status
        detail = $Detail
    }
}

$checks = New-Object System.Collections.Generic.List[object]

# 1. Read-only posture check: NEVER read or write state/mainnet/ARMED or secret files; existence check only.
$armedPath = Join-Path $ResolvedRoot "state\mainnet\ARMED"
$mainnetArmedPresent = Test-Path -LiteralPath $armedPath
$checks.Add((New-CheckResult -Name "mainnet_disarmed_posture" -Ok (-not $mainnetArmedPresent) `
    -Status $(if ($mainnetArmedPresent) { "ARMED_DETECTED" } else { "DISARMED" }) `
    -Detail $(if ($mainnetArmedPresent) { "state/mainnet/ARMED is present (read-only check; untouched)" } else { "state/mainnet/ARMED absent (disarmed default)" })))

$globalHaltPath = Join-Path $ResolvedRoot "state\paper\GLOBAL_HALT"
$globalHaltPresent = Test-Path -LiteralPath $globalHaltPath
$checks.Add((New-CheckResult -Name "fleet_global_halt_flag" -Ok $true `
    -Status $(if ($globalHaltPresent) { "ACTIVE" } else { "CLEAR" }) `
    -Detail $(if ($globalHaltPresent) { "state/paper/GLOBAL_HALT present (fleet kill switch engaged)" } else { "state/paper/GLOBAL_HALT absent" })))

# 2. Environment arming hygiene: report any *_LIVE_ARMED=1 variable names (never values of secrets)
$armedEnvKeys = @(
    Get-ChildItem Env: |
    Where-Object { $_.Name -match '(?i)_ARMED$' -and $_.Value -eq '1' } |
    Select-Object -ExpandProperty Name |
    Sort-Object
)
$checks.Add((New-CheckResult -Name "env_disarmed_defaults" -Ok ($armedEnvKeys.Count -eq 0) `
    -Status $(if ($armedEnvKeys.Count -eq 0) { "DISARMED" } else { "ARMED_ENV_SET" }) `
    -Detail $(if ($armedEnvKeys.Count -eq 0) { "Zero *_ARMED=1 environment variables set" } else { "Non-zero *_ARMED vars: $($armedEnvKeys -join ', ')" })))

# 3. Toolchain availability (Python, Node, Git)
$pyCmd = Get-Command python -ErrorAction SilentlyContinue
$nodeCmd = Get-Command node -ErrorAction SilentlyContinue
$gitCmd = Get-Command git -ErrorAction SilentlyContinue

$pyVer = if ($pyCmd) { (& python --version 2>&1 | Out-String).Trim() } else { "MISSING" }
$nodeVer = if ($nodeCmd) { (& node --version 2>&1 | Out-String).Trim() } else { "MISSING" }
$gitVer = if ($gitCmd) { (& git --version 2>&1 | Out-String).Trim() } else { "MISSING" }

$checks.Add((New-CheckResult -Name "toolchain_python" -Ok ([bool]$pyCmd) -Status $(if ($pyCmd) { "OK" } else { "MISSING" }) -Detail $pyVer))
$checks.Add((New-CheckResult -Name "toolchain_node" -Ok ([bool]$nodeCmd) -Status $(if ($nodeCmd) { "OK" } else { "MISSING" }) -Detail $nodeVer))
$checks.Add((New-CheckResult -Name "toolchain_git" -Ok ([bool]$gitCmd) -Status $(if ($gitCmd) { "OK" } else { "MISSING" }) -Detail $gitVer))

# 4. Critical deploy artifacts & optional Rust N-API native addon check
$requiredFiles = @(
    "deploy\Dockerfile",
    "deploy\compose.yml",
    "deploy\fleet_supervisor.mjs",
    "deploy\README_VPS_FLEET.md",
    "rust\apex-napi\index.mjs"
)
$missingFiles = @($requiredFiles | Where-Object { -not (Test-Path -LiteralPath (Join-Path $ResolvedRoot $_)) })
$checks.Add((New-CheckResult -Name "deploy_artifacts_present" -Ok ($missingFiles.Count -eq 0) `
    -Status $(if ($missingFiles.Count -eq 0) { "OK" } else { "MISSING" }) `
    -Detail $(if ($missingFiles.Count -eq 0) { "All $($requiredFiles.Count) core deploy artifacts present" } else { "Missing: $($missingFiles -join ', ')" })))

# 5. Local disk headroom check (read-only)
try {
    $driveName = ([System.IO.Path]::GetPathRoot($ResolvedRoot)).TrimEnd('\', ':')
    $psDrive = Get-PSDrive -Name $driveName -ErrorAction Stop
    $freeGb = [Math]::Round(($psDrive.Free / 1GB), 2)
    $diskOk = ($freeGb -ge $MinFreeDiskGb)
    $diskStatus = if (-not $diskOk) { "LOW_DISK" } elseif ($freeGb -lt 5.0) { "LOW_HEADROOM_WARN" } else { "OK" }
    $checks.Add((New-CheckResult -Name "disk_headroom_gb" -Ok $diskOk `
        -Status $diskStatus `
        -Detail "${driveName}: ${freeGb} GB free (hard floor: ${MinFreeDiskGb} GB, recommended: 5 GB)"))
} catch {
    $checks.Add((New-CheckResult -Name "disk_headroom_gb" -Ok $true -Status "SKIPPED" -Detail "Unable to query drive free space"))
}

# 6. Read-only verification subprocesses (no state mutations)
if (-not $SkipSubprocessChecks) {
    Push-Location $ResolvedRoot
    try {
        if ($pyCmd) {
            $secOut = (& python -X specialize=0 -m apex.security_audit --root $ResolvedRoot 2>&1 | Out-String)
            $secOk = ($LASTEXITCODE -eq 0)
            $secSummary = ($secOut -split "`r?`n" | Where-Object { $_ -match 'PASS|FAIL|violations' } | Select-Object -Last 1)
            if ([string]::IsNullOrWhiteSpace($secSummary)) { $secSummary = "exit=$LASTEXITCODE" }
            $checks.Add((New-CheckResult -Name "security_audit_7_of_7" -Ok $secOk -Status $(if ($secOk) { "PASS" } else { "FAIL" }) -Detail $secSummary.Trim()))

            $pinsPath = Join-Path $ResolvedRoot "scripts\verify_image_pins.py"
            if (Test-Path -LiteralPath $pinsPath) {
                $pinOut = (& python -X specialize=0 $pinsPath --root $ResolvedRoot 2>&1 | Out-String).Trim()
                $pinOk = ($LASTEXITCODE -eq 0)
                $checks.Add((New-CheckResult -Name "dockerfile_image_pins" -Ok $pinOk -Status $(if ($pinOk) { "PASS" } else { "FAIL" }) -Detail $pinOut))
            }

            $ledgerDir = Join-Path $ResolvedRoot "state\ledger"
            $ledgerPath = Join-Path $ledgerDir "ledger.jsonl"
            if (Test-Path -LiteralPath $ledgerPath) {
                $ledOut = (& python -X specialize=0 -m apex.fund.ledger_verify $ledgerDir 2>&1 | Out-String).Trim()
                $ledOk = ($LASTEXITCODE -eq 0)
                $checks.Add((New-CheckResult -Name "ledger_verify" -Ok $ledOk -Status $(if ($ledOk) { "PASS" } else { "FAIL" }) -Detail $ledOut))
            } else {
                $checks.Add((New-CheckResult -Name "ledger_verify" -Ok $true -Status "ABSENT_CLEAN_CHECKOUT" -Detail "No state/ledger/ledger.jsonl present (clean checkout)"))
            }
        }

        if ($nodeCmd) {
            $planOut = (& node (Join-Path $ResolvedRoot "deploy\fleet_supervisor.mjs") --dry-run-plan --root $ResolvedRoot 2>&1 | Out-String)
            $planExit = $LASTEXITCODE
            if ($planExit -eq 0) {
                $plan = $planOut | ConvertFrom-Json
                $botCount = [int]$plan.summary.bots
                $armedCount = [int]$plan.summary.live_armed_effective
                $planOk = ($botCount -eq 11 -and $armedCount -eq 0)
                $checks.Add((New-CheckResult -Name "fleet_dry_run_plan" -Ok $planOk `
                    -Status $(if ($planOk) { "PASS" } else { "FAIL" }) `
                    -Detail "bots=$botCount supervised=$($plan.summary.supervised) live_armed_effective=$armedCount"))
            } else {
                $checks.Add((New-CheckResult -Name "fleet_dry_run_plan" -Ok $false -Status "FAIL" -Detail "fleet_supervisor --dry-run-plan exited $planExit"))
            }

            $lockScript = Join-Path $ResolvedRoot "mev_bot\verify_launch_lock.mjs"
            if (Test-Path -LiteralPath $lockScript) {
                $lockOut = (& node $lockScript 2>&1 | Out-String).Trim()
                $lockOk = ($LASTEXITCODE -eq 0)
                $lockLine = ($lockOut -split "`r?`n" | Select-Object -Last 1).Trim()
                $checks.Add((New-CheckResult -Name "mev_launch_lock_18_of_18" -Ok $lockOk -Status $(if ($lockOk) { "PASS" } else { "FAIL" }) -Detail $lockLine))
            }
        }
    } finally {
        Pop-Location
    }
}

$failed = @($checks | Where-Object { -not $_.ok })
$overallOk = ($failed.Count -eq 0)

$report = [ordered]@{
    schema              = "apex.windows_preflight_health.v1"
    read_only           = $true
    writes_state        = $false
    reads_secrets       = $false
    platform            = "windows"
    root                = $ResolvedRoot
    checked_at_utc      = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
    ok                  = $overallOk
    passed_count        = ($checks.Count - $failed.Count)
    failed_count        = $failed.Count
    total_checks        = $checks.Count
    checks              = $checks
}

if ($Json) {
    $report | ConvertTo-Json -Depth 6
} else {
    Write-Host "APEX Windows 11 Local Health & Preflight Check (READ-ONLY)"
    Write-Host "Root: $ResolvedRoot"
    Write-Host ("-" * 76)
    foreach ($c in $checks) {
        $mark = if ($c.ok) { "[PASS]" } else { "[FAIL]" }
        Write-Host ("{0} {1,-28} {2,-22} {3}" -f $mark, $c.name, $c.status, $c.detail)
    }
    Write-Host ("-" * 76)
    Write-Host ("Overall: {0} ({1}/{2} checks passed)" -f $(if ($overallOk) { "PASS" } else { "FAIL" }), $report.passed_count, $report.total_checks)
}

if ($overallOk) { exit 0 } else { exit 1 }
