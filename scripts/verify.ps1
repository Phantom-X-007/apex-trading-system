<#
.SYNOPSIS
    APEX Frontier fast local verification helper (Windows PowerShell 5.1 compatible).

.DESCRIPTION
    Runs:
      1. `node --check` on `apex/app/static/sw.js` and all `apex/app/static/v2/*.js` files
      2. Targeted or full pytest suite via `python -B -u -X specialize=0 -m pytest -q -p no:cacheprovider`
      3. Static zero-trust security audit (`python -B -u -X specialize=0 -m apex.security_audit --root .`)

    Sets deterministic single-thread numeric/arrow env vars and disables bytecode + Numba JIT
    for fast, predictable Windows execution.

.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File scripts\verify.ps1 -Suite ui
.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File scripts\verify.ps1 -Suite live
.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File scripts\verify.ps1 -Tests tests/test_phone_app.py
.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File scripts\verify.ps1 -Suite custom -Tests @("tests/test_app_v2.py", "tests/test_phone_app.py")
#>
[CmdletBinding()]
param(
    [ValidateSet("ui", "live", "all", "custom")]
    [string]$Suite = "ui",

    [string[]]$Tests = @(),

    [switch]$SkipNodeCheck,

    [switch]$SkipSecurityAudit,

    [switch]$FailFast
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

# Deterministic Windows Python / BLAS / Arrow runtime hygiene
$env:PYTHONDONTWRITEBYTECODE = "1"
$env:NUMBA_DISABLE_JIT = "1"
$env:OPENBLAS_NUM_THREADS = "1"
$env:OMP_NUM_THREADS = "1"
$env:MKL_NUM_THREADS = "1"
$env:ARROW_NUM_THREADS = "1"
$env:PYARROW_NUM_THREADS = "1"

$repoRoot = Split-Path -Parent $PSScriptRoot
$startedAt = Get-Date

# If caller passes -Tests without explicitly specifying -Suite, default to custom suite.
if ($Tests.Count -gt 0 -and -not $PSBoundParameters.ContainsKey("Suite")) {
    $Suite = "custom"
}

function Resolve-VerifyPython {
    $helper = Join-Path $PSScriptRoot "python_path.ps1"
    if (Test-Path -LiteralPath $helper) {
        . $helper
        return (Get-ApexPython)
    }
    $cmd = Get-Command python.exe -ErrorAction SilentlyContinue
    if ($cmd) {
        return $cmd.Source
    }
    throw "Python executable not found. Install Python 3.11+ or set APEX_PYTHON."
}

function Invoke-Step {
    param(
        [string]$Label,
        [string]$Exe,
        [string[]]$Arguments
    )
    Write-Host ""
    Write-Host "==> $Label" -ForegroundColor Cyan
    $stepStart = Get-Date
    $global:LASTEXITCODE = 0
    & $Exe @Arguments
    $code = $LASTEXITCODE
    $elapsed = ((Get-Date) - $stepStart).TotalSeconds
    if ($code -ne 0) {
        Write-Host ("[FAIL] {0} (exit={1}, {2:N1}s)" -f $Label, $code, $elapsed) -ForegroundColor Red
        exit $code
    }
    Write-Host ("[PASS] {0} ({1:N1}s)" -f $Label, $elapsed) -ForegroundColor Green
}

Push-Location $repoRoot
try {
    $py = Resolve-VerifyPython
    Write-Host ("APEX Verify | suite={0} | python={1}" -f $Suite, $py) -ForegroundColor Yellow

    # ------------------------------------------------------------------ 1. JS syntax check
    if (-not $SkipNodeCheck) {
        $nodeCmd = Get-Command node -ErrorAction SilentlyContinue
        if (-not $nodeCmd) {
            Write-Host "[FAIL] node not found on PATH (pass -SkipNodeCheck to bypass)" -ForegroundColor Red
            exit 127
        }
        Write-Host ""
        Write-Host "==> [1/3] Node syntax check (sw.js + v2/*.js)" -ForegroundColor Cyan
        $jsStart = Get-Date
        $jsFiles = @()
        $swPath = Join-Path $repoRoot "apex\app\static\sw.js"
        if (Test-Path -LiteralPath $swPath) {
            $jsFiles += $swPath
        } else {
            Write-Host "[FAIL] Missing apex/app/static/sw.js" -ForegroundColor Red
            exit 1
        }
        $v2Js = Get-ChildItem -Path (Join-Path $repoRoot "apex\app\static\v2") -Filter "*.js" -File | Sort-Object Name
        if (-not $v2Js -or $v2Js.Count -eq 0) {
            Write-Host "[FAIL] No JS files found in apex/app/static/v2" -ForegroundColor Red
            exit 1
        }
        foreach ($item in $v2Js) {
            $jsFiles += $item.FullName
        }

        foreach ($jsFile in $jsFiles) {
            $global:LASTEXITCODE = 0
            & $nodeCmd.Source --check $jsFile
            if ($LASTEXITCODE -ne 0) {
                Write-Host ("[FAIL] node --check failed on {0} (exit={1})" -f $jsFile, $LASTEXITCODE) -ForegroundColor Red
                exit $LASTEXITCODE
            }
        }
        $jsElapsed = ((Get-Date) - $jsStart).TotalSeconds
        Write-Host ("[PASS] Checked {0} JS files cleanly ({1:N1}s)" -f $jsFiles.Count, $jsElapsed) -ForegroundColor Green
    } else {
        Write-Host ""
        Write-Host "==> [1/3] Node syntax check skipped (-SkipNodeCheck)" -ForegroundColor DarkYellow
    }

    # ------------------------------------------------------------------ 2. Pytest suite
    $uiTests = @(
        "tests/test_app_v2.py",
        "tests/test_wave20_uncapped_and_v18_ui.py",
        "tests/test_phone_app.py",
        "tests/test_sprint5_audits.py"
    )
    $liveTests = @(
        "tests/test_mainnet.py",
        "tests/test_mainnet_e2e.py",
        "tests/test_mainnet_live_path.py",
        "tests/test_stack_exec.py",
        "tests/test_order_gate.py",
        "tests/test_inflight.py",
        "tests/test_reconcile.py",
        "tests/test_exch_stops.py",
        "tests/test_risk_guardrails.py",
        "tests/test_ledger.py"
    )

    $pytestTargets = @()
    switch ($Suite) {
        "ui" {
            $pytestTargets = @($uiTests)
            if ($Tests.Count -gt 0) { $pytestTargets += $Tests }
        }
        "live" {
            $pytestTargets = @($liveTests)
            if ($Tests.Count -gt 0) { $pytestTargets += $Tests }
        }
        "custom" {
            if ($Tests.Count -eq 0) {
                Write-Host "[FAIL] -Suite custom requires at least one test path via -Tests @(...)" -ForegroundColor Red
                exit 2
            }
            $pytestTargets = @($Tests)
        }
        "all" {
            $pytestTargets = @()
        }
    }

    $pytestArgs = @("-B", "-u", "-X", "specialize=0", "-m", "pytest", "-q", "-p", "no:cacheprovider")
    if ($FailFast) {
        $pytestArgs += "-x"
    }
    if ($Suite -eq "all") {
        # Use pytest-xdist when installed to parallelize the full suite cleanly.
        $prevPref = $ErrorActionPreference
        $ErrorActionPreference = "Continue"
        $global:LASTEXITCODE = 0
        & $py -B -u -X specialize=0 -c "import xdist" 2>$null | Out-Null
        $hasXdist = ($LASTEXITCODE -eq 0)
        $ErrorActionPreference = $prevPref
        if ($hasXdist) {
            $pytestArgs += @("-n", "auto", "--dist", "loadscope")
        }
    }
    if ($pytestTargets.Count -gt 0) {
        $pytestArgs += $pytestTargets
    }

    Invoke-Step -Label ("[2/3] Pytest ({0})" -f $Suite) -Exe $py -Arguments $pytestArgs

    # ------------------------------------------------------------------ 3. Security audit
    if (-not $SkipSecurityAudit) {
        $auditArgs = @("-B", "-u", "-X", "specialize=0", "-m", "apex.security_audit", "--root", ".")
        Invoke-Step -Label "[3/3] Static security audit (7/7 PASS)" -Exe $py -Arguments $auditArgs
    } else {
        Write-Host ""
        Write-Host "==> [3/3] Static security audit skipped (-SkipSecurityAudit)" -ForegroundColor DarkYellow
    }

    $totalElapsed = ((Get-Date) - $startedAt).TotalSeconds
    Write-Host ""
    Write-Host ("APEX Verify PASS ({0} suite, total {1:N1}s)" -f $Suite, $totalElapsed) -ForegroundColor Green
    exit 0
} finally {
    Pop-Location
}
