<#
.SYNOPSIS
    APEX Frontier fast local verification helper (Windows PowerShell 5.1 compatible).

.DESCRIPTION
    Legacy suites (-Suite ui | live | all | custom) run, and stop at the first failure:
      1. `node --check` on `apex/app/static/sw.js` and all `apex/app/static/v2/*.js` files
      2. Targeted or full pytest suite via `python -B -u -X specialize=0 -m pytest -q -p no:cacheprovider`
      3. Static zero-trust security audit (`python -B -u -X specialize=0 -m apex.security_audit --root .`)

    -Suite gate mirrors the CI `Fast Gate (Security, JS, Live & UI)` job of .github/workflows/tests.yml locally.
    Every check runs even after an earlier one failed (unless -FailFast), each records PASS / FAIL / SKIP in a
    summary table, and the script exits 1 if any step failed:
      (a) Two-Lane guard: scripts/check_lane_guard.py --working-tree, plus --base <BaseRef> --head HEAD
      (b) Static security audit (unless -SkipSecurityAudit)
      (c) Launch-kit integrity lock: node mev_bot/verify_launch_lock.mjs (required when mev_bot/ exists)
      (d) Live-signing bot node --test suites (the 10 bot dirs of tests.yml, tests/node, deploy/test);
          a suite directory with zero *.test.mjs files fails closed
      (e) Full-app readiness doctor: the verdict must be READY_DISARMED or ATTENTION_NEEDED (anything else,
          or unparseable JSON, fails closed)
      (f) JS syntax check: node --check sw.js + v2/*.js (unless -SkipNodeCheck)
      (g) Gate pytest: tests/test_lane_guard.py, tests/test_live_reachability.py, tests/test_fast_gate_coverage.py
          and every suite pinned in the tests.yml fast-gate job, then every suite printed by
          `python -B tests/fast_gate_suites.py` (an empty list fails closed)
      (h) ruff check, only with -RunRuff (fails closed when ruff is not installed)
    Not mirrored: the MEV kit `npm ci` + pinned compile + `npm test` step (needs a dependency install); it is
    listed as SKIP with the command to run by hand.

    -Suite changed is the quick pre-push loop: it collects `git diff --name-only <BaseRef>...HEAD`, the
    uncommitted working tree and untracked files, then runs the lane guard, the security audit, `node --check`
    when any JS file changed, and pytest on the changed tests/test_*.py files plus tests/test_<stem>.py (and
    tests/test_<stem>_<ext>.py) for each changed production file, always with tests/test_lane_guard.py and
    tests/test_live_reachability.py. Changed production files with no direct matching test file are printed.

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
.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File scripts\verify.ps1 -Suite gate
.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File scripts\verify.ps1 -Suite changed -BaseRef origin/feat/agent-desk
#>
[CmdletBinding()]
param(
    [ValidateSet("ui", "live", "all", "custom", "gate", "changed")]
    [string]$Suite = "ui",

    [string[]]$Tests = @(),

    [string]$BaseRef = "origin/feat/agent-desk",

    [switch]$SkipNodeCheck,

    [switch]$SkipSecurityAudit,

    [switch]$FailFast,

    [switch]$RunRuff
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

# ---------------------------------------------------------------------- Fast Gate parity constants
# Mirrors of .github/workflows/tests.yml (fast-gate job). tests/test_verify_ps1.py pins each list to the workflow.
$FastGateBotDirs = @(
    "keepers_evm",
    "evm_hidden_edges_bot",
    "oracle_rebase_bot",
    "stablecoin_depeg_bot",
    "univ4_fluid_bot",
    "sol_jito_bot",
    "meme_jito_bot",
    "sui_mev_bot",
    "hypercore_evm_arb",
    "pga_gas_optimizer"
)
$FastGateNodeSuiteDirs = @("tests/node", "deploy/test")
$DoctorAllowedVerdicts = @("READY_DISARMED", "ATTENTION_NEEDED")
$GateRequiredPytest = @(
    "tests/test_lane_guard.py",
    "tests/test_live_reachability.py",
    "tests/test_fast_gate_coverage.py"
)
$ChangedAlwaysPytest = @(
    "tests/test_lane_guard.py",
    "tests/test_live_reachability.py"
)
$PyRunPrefix = @("-B", "-u", "-X", "specialize=0")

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

# ---------------------------------------------------------------------- gate / changed helpers
$script:StepResults = New-Object System.Collections.ArrayList
$script:StepDetail = ""
$script:StopRequested = $false
$script:Py = $null
$script:NodeExe = $null

function Invoke-NativeExit {
    # Runs a native command, streams its stdout to the host (never into the caller's pipeline), returns its exit code.
    param(
        [string]$Exe,
        [string[]]$Arguments = @()
    )
    $prev = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $global:LASTEXITCODE = 0
        & $Exe @Arguments | Out-Host
        return [int]$LASTEXITCODE
    } finally {
        $ErrorActionPreference = $prev
    }
}

function Invoke-NativeCapture {
    # Runs a native command and returns @{ Code; Lines } with its stdout lines (stderr still goes to the console).
    param(
        [string]$Exe,
        [string[]]$Arguments = @()
    )
    $prev = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $global:LASTEXITCODE = 0
        $lines = @(& $Exe @Arguments)
        $code = [int]$LASTEXITCODE
    } finally {
        $ErrorActionPreference = $prev
    }
    return [pscustomobject]@{ Code = $code; Lines = $lines }
}

function Add-StepResult {
    param(
        [string]$Name,
        [string]$Status,
        [double]$Seconds,
        [string]$Detail
    )
    [void]$script:StepResults.Add([pscustomobject]@{
        Step    = $Name
        Status  = $Status
        Seconds = $Seconds
        Detail  = $Detail
    })
}

function Invoke-GateStep {
    # Body returns "PASS", "FAIL" or "SKIP" as its last output and may set $script:StepDetail.
    # An exception or any other return value counts as FAIL (fail closed).
    param(
        [string]$Name,
        [scriptblock]$Body,
        [object[]]$ArgumentList = @()
    )
    if ($script:StopRequested) {
        Add-StepResult -Name $Name -Status "SKIP" -Seconds 0 -Detail "not run: -FailFast after an earlier failure"
        return
    }
    Write-Host ""
    Write-Host "==> $Name" -ForegroundColor Cyan
    $t0 = Get-Date
    $script:StepDetail = ""
    $result = "FAIL"
    try {
        $out = @(& $Body @ArgumentList)
        if ($out.Count -gt 0) {
            $last = [string]$out[$out.Count - 1]
            if (@("PASS", "FAIL", "SKIP") -contains $last) {
                $result = $last
            } else {
                $script:StepDetail = "step returned no status (fail closed)"
            }
        } else {
            $script:StepDetail = "step returned no status (fail closed)"
        }
    } catch {
        $result = "FAIL"
        $script:StepDetail = "error: " + $_.Exception.Message
    }
    $elapsed = ((Get-Date) - $t0).TotalSeconds
    $detail = [string]$script:StepDetail
    Add-StepResult -Name $Name -Status $result -Seconds $elapsed -Detail $detail
    $color = "Green"
    if ($result -eq "FAIL") { $color = "Red" }
    if ($result -eq "SKIP") { $color = "DarkYellow" }
    $suffix = ""
    if ($detail) { $suffix = " - " + $detail }
    Write-Host ("[{0}] {1} ({2:N1}s){3}" -f $result, $Name, $elapsed, $suffix) -ForegroundColor $color
    if ($result -eq "FAIL" -and $FailFast) {
        $script:StopRequested = $true
    }
}

function Write-GateSummary {
    param([string]$Title)
    $failed = @($script:StepResults | Where-Object { $_.Status -eq "FAIL" })
    $passed = @($script:StepResults | Where-Object { $_.Status -eq "PASS" })
    $skipped = @($script:StepResults | Where-Object { $_.Status -eq "SKIP" })
    Write-Host ""
    Write-Host ("==== {0} summary ====" -f $Title) -ForegroundColor Yellow
    Write-Host ("{0,-6} {1,8}  {2}" -f "STATUS", "SECONDS", "STEP")
    foreach ($r in $script:StepResults) {
        $color = "Green"
        if ($r.Status -eq "FAIL") { $color = "Red" }
        if ($r.Status -eq "SKIP") { $color = "DarkYellow" }
        $line = "{0,-6} {1,8:N1}  {2}" -f $r.Status, $r.Seconds, $r.Step
        if ($r.Detail) { $line = $line + "  [" + $r.Detail + "]" }
        Write-Host $line -ForegroundColor $color
    }
    $total = ((Get-Date) - $startedAt).TotalSeconds
    Write-Host ("PASS={0} FAIL={1} SKIP={2} total {3:N1}s" -f $passed.Count, $failed.Count, $skipped.Count, $total)
    return $failed.Count
}

function Get-NodeExe {
    $cmd = Get-Command node -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    return $null
}

function Get-XdistArgs {
    $prevPref = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    $global:LASTEXITCODE = 0
    & $script:Py -B -c "import xdist" 2>$null | Out-Null
    $code = $LASTEXITCODE
    $ErrorActionPreference = $prevPref
    if ($code -eq 0) { return @("-n", "auto", "--dist", "loadscope") }
    return @()
}

function Get-StaticJsFiles {
    # sw.js + apex/app/static/v2/*.js as repo-relative paths; throws when sw.js or every v2 file is missing (fail closed).
    $files = @()
    if (-not (Test-Path -LiteralPath (Join-Path $repoRoot "apex\app\static\sw.js"))) {
        throw "missing apex/app/static/sw.js"
    }
    $files += "apex/app/static/sw.js"
    $v2Dir = Join-Path $repoRoot "apex\app\static\v2"
    $v2 = @()
    if (Test-Path -LiteralPath $v2Dir) {
        $v2 = @(Get-ChildItem -LiteralPath $v2Dir -File | Where-Object { $_.Name -like "*.js" } | Sort-Object Name)
    }
    if ($v2.Count -eq 0) {
        throw "no JS files found in apex/app/static/v2"
    }
    foreach ($item in $v2) { $files += ("apex/app/static/v2/" + $item.Name) }
    return $files
}

function Invoke-NodeCheckFiles {
    param([string[]]$Files)
    if (-not $script:NodeExe) {
        $script:StepDetail = "node not found on PATH (pass -SkipNodeCheck to bypass)"
        return "FAIL"
    }
    $bad = @()
    foreach ($f in $Files) {
        $code = Invoke-NativeExit -Exe $script:NodeExe -Arguments @("--check", $f)
        if ($code -ne 0) { $bad += $f }
    }
    if ($bad.Count -gt 0) {
        $script:StepDetail = "node --check failed: " + ($bad -join ", ")
        return "FAIL"
    }
    $script:StepDetail = ("{0} JS files" -f $Files.Count)
    return "PASS"
}

function Invoke-NodeSuite {
    # Runs `node --test` on every *.test.mjs in <WorkDir>/<TestDir>, from WorkDir (as the CI step does).
    param(
        [string]$WorkDir,
        [string]$TestDir
    )
    if (-not $script:NodeExe) {
        $script:StepDetail = "node not found on PATH (fail closed)"
        return "FAIL"
    }
    $workAbs = Join-Path $repoRoot $WorkDir
    $testAbs = Join-Path $workAbs $TestDir
    $files = @()
    if (Test-Path -LiteralPath $testAbs -PathType Container) {
        $files = @(Get-ChildItem -LiteralPath $testAbs -File |
            Where-Object { $_.Name -like "*.test.mjs" } |
            Sort-Object Name |
            ForEach-Object { $TestDir.TrimEnd("/") + "/" + $_.Name })
    }
    if ($files.Count -eq 0) {
        $script:StepDetail = ("no *.test.mjs suites in {0}/{1} (fail closed)" -f $WorkDir, $TestDir)
        return "FAIL"
    }
    Push-Location -LiteralPath $workAbs
    try {
        $code = Invoke-NativeExit -Exe $script:NodeExe -Arguments (@("--test") + $files)
    } finally {
        Pop-Location
    }
    $script:StepDetail = ("{0} files, exit={1}" -f $files.Count, $code)
    if ($code -ne 0) { return "FAIL" }
    return "PASS"
}

function Invoke-PyStep {
    param([string[]]$Arguments)
    $code = Invoke-NativeExit -Exe $script:Py -Arguments $Arguments
    $script:StepDetail = ("exit={0}" -f $code)
    if ($code -ne 0) { return "FAIL" }
    return "PASS"
}

function Test-BaseRef {
    $probe = Invoke-NativeCapture -Exe "git" -Arguments @("rev-parse", "--verify", "--quiet", ($BaseRef + "^{commit}"))
    return ($probe.Code -eq 0)
}

function Invoke-LaneGuardBranch {
    if (-not (Test-BaseRef)) {
        $script:StepDetail = ("BaseRef '{0}' does not resolve (git fetch origin, or pass -BaseRef)" -f $BaseRef)
        return "FAIL"
    }
    return (Invoke-PyStep -Arguments ($PyRunPrefix + @("scripts/check_lane_guard.py", "--base", $BaseRef, "--head", "HEAD")))
}

function Invoke-SecurityAuditStep {
    if ($SkipSecurityAudit) {
        $script:StepDetail = "-SkipSecurityAudit"
        return "SKIP"
    }
    return (Invoke-PyStep -Arguments ($PyRunPrefix + @("-m", "apex.security_audit", "--root", ".")))
}

function Invoke-PytestTargets {
    param([string[]]$Targets)
    $missing = @($Targets | Where-Object { -not (Test-Path -LiteralPath (Join-Path $repoRoot $_)) })
    if ($missing.Count -gt 0) {
        $script:StepDetail = "missing test files (fail closed): " + ($missing -join ", ")
        return "FAIL"
    }
    $pyArgs = $PyRunPrefix + @("-m", "pytest", "-q", "-p", "no:cacheprovider")
    if ($FailFast) { $pyArgs += "-x" }
    $pyArgs += @(Get-XdistArgs)
    $pyArgs += $Targets
    $code = Invoke-NativeExit -Exe $script:Py -Arguments $pyArgs
    $script:StepDetail = ("{0} files, exit={1}" -f $Targets.Count, $code)
    if ($code -ne 0) { return "FAIL" }
    return "PASS"
}

function Get-WorkflowPinnedTests {
    # Every tests/test_*.py listed in the fast-gate job of .github/workflows/tests.yml, in order, de-duplicated.
    $wf = Join-Path $repoRoot ".github\workflows\tests.yml"
    if (-not (Test-Path -LiteralPath $wf)) { throw "missing .github/workflows/tests.yml" }
    $inJob = $false
    $found = New-Object System.Collections.ArrayList
    foreach ($line in [System.IO.File]::ReadAllLines($wf)) {
        if ($line -match "^  fast-gate:") { $inJob = $true; continue }
        if ($inJob -and $line -match "^  [A-Za-z0-9_-]+:") { break }
        if ($inJob -and $line -match "^\s+(tests/test_[A-Za-z0-9_]+\.py)\s*\\?\s*$") {
            $t = $Matches[1]
            if (-not $found.Contains($t)) { [void]$found.Add($t) }
        }
    }
    return @($found)
}

function Merge-Unique {
    param([string[]]$First, [string[]]$Second)
    $out = New-Object System.Collections.ArrayList
    foreach ($t in (@($First) + @($Second))) {
        if ($t -and -not $out.Contains($t)) { [void]$out.Add($t) }
    }
    return @($out)
}

# ---------------------------------------------------------------------- -Suite gate
function Invoke-GateSuite {
    $ethers = Join-Path $repoRoot "mev_bot\node_modules\ethers\lib.esm\index.js"
    if (Test-Path -LiteralPath $ethers) {
        $env:APEX_ETHERS_MODULE = $ethers
        Write-Host ("APEX_ETHERS_MODULE={0}" -f $ethers)
    } else {
        Write-Host "mev_bot/node_modules/ethers not installed: ethers cross-checks fall back as in their suites (cd mev_bot; npm ci)" -ForegroundColor DarkYellow
    }

    # (a) Two-Lane guard: uncommitted working tree, then the branch diff (CI checks the PR diff).
    Invoke-GateStep -Name "(a) Two-Lane working-tree guard" -Body {
        Invoke-PyStep -Arguments ($PyRunPrefix + @("scripts/check_lane_guard.py", "--working-tree"))
    }
    Invoke-GateStep -Name ("(a) Two-Lane branch guard ({0}...HEAD)" -f $BaseRef) -Body { Invoke-LaneGuardBranch }

    # (b) Static security audit
    Invoke-GateStep -Name "(b) Static security audit (7/7 PASS)" -Body { Invoke-SecurityAuditStep }

    # (c) Launch-kit cryptographic integrity lock
    Invoke-GateStep -Name "(c) Launch-kit integrity lock (mev_bot/verify_launch_lock.mjs)" -Body {
        if (-not (Test-Path -LiteralPath (Join-Path $repoRoot "mev_bot") -PathType Container)) {
            $script:StepDetail = "mev_bot/ not on this branch"
            return "SKIP"
        }
        if (-not $script:NodeExe) {
            $script:StepDetail = "node not found on PATH (fail closed)"
            return "FAIL"
        }
        $code = Invoke-NativeExit -Exe $script:NodeExe -Arguments @("mev_bot/verify_launch_lock.mjs")
        $script:StepDetail = ("exit={0}" -f $code)
        if ($code -ne 0) { return "FAIL" }
        return "PASS"
    }
    Add-StepResult -Name "MEV kit npm ci + pinned compile + npm test" -Status "SKIP" -Seconds 0 `
        -Detail "not mirrored: cd mev_bot; npm ci --ignore-scripts --no-audit --no-fund; npm run compile; node verify_launch_lock.mjs --require-artifact; npm test"

    # (d) Live-signing bot node --test suites + fleet supervisor tests
    foreach ($bot in $FastGateBotDirs) {
        Invoke-GateStep -Name ("(d) node --test {0}/test/unit" -f $bot) -Body {
            param($dir)
            Invoke-NodeSuite -WorkDir $dir -TestDir "test/unit"
        } -ArgumentList @($bot)
    }
    foreach ($nodeDir in $FastGateNodeSuiteDirs) {
        Invoke-GateStep -Name ("(d) node --test {0}" -f $nodeDir) -Body {
            param($dir)
            Invoke-NodeSuite -WorkDir "." -TestDir $dir
        } -ArgumentList @($nodeDir)
    }

    # (e) Full-app readiness doctor: verdict allowlist, fail closed on anything else.
    Invoke-GateStep -Name "(e) Full-app readiness doctor (READY_DISARMED or ATTENTION_NEEDED)" -Body {
        $run = Invoke-NativeCapture -Exe $script:Py -Arguments ($PyRunPrefix + @("-m", "apex.full_app_readiness_doctor", "--json", "--skip-audit"))
        $verdict = ""
        try {
            $report = (@($run.Lines) -join "`n") | ConvertFrom-Json
            $prop = $report.PSObject.Properties["overall_verdict"]
            if ($prop) { $verdict = [string]$prop.Value }
            $stagesProp = $report.PSObject.Properties["stages"]
            if ($stagesProp) {
                foreach ($stage in $stagesProp.Value.PSObject.Properties) {
                    foreach ($c in @($stage.Value.checks)) {
                        if ([string]$c.status -ne "PASS") {
                            $kind = "hard"
                            $hardProp = $c.PSObject.Properties["hard"]
                            if ($hardProp -and -not [bool]$hardProp.Value) { $kind = "advisory" }
                            Write-Host ("{0} {1} {2} - {3}" -f $c.status, $kind, $c.check_id, $c.detail)
                        }
                    }
                }
            }
        } catch {
            $script:StepDetail = ("doctor exit={0}, JSON unparseable (fail closed): {1}" -f $run.Code, $_.Exception.Message)
            return "FAIL"
        }
        $script:StepDetail = ("doctor exit={0} verdict={1}" -f $run.Code, $verdict)
        if ($DoctorAllowedVerdicts -ccontains $verdict) { return "PASS" }
        $script:StepDetail = ("verdict '{0}' not in allowlist {1} (doctor exit={2})" -f $verdict, ($DoctorAllowedVerdicts -join "|"), $run.Code)
        return "FAIL"
    }

    # (f) JavaScript syntax check
    Invoke-GateStep -Name "(f) JS syntax check (sw.js + v2/*.js)" -Body {
        if ($SkipNodeCheck) {
            $script:StepDetail = "-SkipNodeCheck"
            return "SKIP"
        }
        Invoke-NodeCheckFiles -Files (Get-StaticJsFiles)
    }

    # (g) Gate pytest suites
    Invoke-GateStep -Name "(g) Gate pytest: lane guard, reachability, coverage + tests.yml pinned suites" -Body {
        $pinned = @(Get-WorkflowPinnedTests)
        if ($pinned.Count -eq 0) {
            $script:StepDetail = "no tests pinned in the tests.yml fast-gate job (fail closed)"
            return "FAIL"
        }
        Invoke-PytestTargets -Targets (Merge-Unique -First $GateRequiredPytest -Second $pinned)
    }
    Invoke-GateStep -Name "(g) Gate pytest: Wave 58+ suites from tests/fast_gate_suites.py" -Body {
        $listing = Invoke-NativeCapture -Exe $script:Py -Arguments @("-B", "tests/fast_gate_suites.py")
        $suites = @($listing.Lines | ForEach-Object { ([string]$_).Trim() } | Where-Object { $_ })
        if ($listing.Code -ne 0 -or $suites.Count -eq 0) {
            $script:StepDetail = ("tests/fast_gate_suites.py exit={0}, {1} suites (fail closed)" -f $listing.Code, $suites.Count)
            return "FAIL"
        }
        Invoke-PytestTargets -Targets $suites
    }

    # (h) ruff (opt-in)
    Invoke-GateStep -Name "(h) ruff check" -Body {
        if (-not $RunRuff) {
            $script:StepDetail = "pass -RunRuff to run"
            return "SKIP"
        }
        $ruff = Get-Command ruff -ErrorAction SilentlyContinue
        if ($ruff) {
            $code = Invoke-NativeExit -Exe $ruff.Source -Arguments @("check")
        } else {
            $probe = Invoke-NativeCapture -Exe $script:Py -Arguments @("-B", "-c", "import ruff")
            if ($probe.Code -ne 0) {
                $script:StepDetail = "ruff not installed (fail closed): pip install ruff"
                return "FAIL"
            }
            $code = Invoke-NativeExit -Exe $script:Py -Arguments @("-B", "-m", "ruff", "check")
        }
        $script:StepDetail = ("exit={0}" -f $code)
        if ($code -ne 0) { return "FAIL" }
        return "PASS"
    }

    return (Write-GateSummary -Title "Fast Gate parity (-Suite gate)")
}

# ---------------------------------------------------------------------- -Suite changed
function Get-GitPaths {
    # NUL-separated git output (never C-quoted) as repo-relative posix paths; throws on a git error.
    param([string[]]$Arguments)
    $run = Invoke-NativeCapture -Exe "git" -Arguments $Arguments
    if ($run.Code -ne 0) { throw ("git {0} failed (exit={1})" -f ($Arguments -join " "), $run.Code) }
    $joined = @($run.Lines) -join "`n"
    $out = @()
    foreach ($p in $joined.Split([char]0)) {
        $t = $p.Trim()
        if ($t) { $out += $t.Replace("\", "/") }
    }
    return $out
}

function Get-MatchingTests {
    # Direct test files for one changed path: a changed tests/test_*.py is itself; a production file maps to
    # tests/test_<stem>.py and tests/test_<stem>_<ext>.py (a package __init__.py uses its folder name as the stem).
    param([string]$Path)
    $leaf = $Path.Split("/")[-1]
    if ($Path.StartsWith("tests/")) {
        if ($leaf -like "test_*.py" -and (Test-Path -LiteralPath (Join-Path $repoRoot $Path))) { return @($Path) }
        return @()
    }
    $stem = [System.IO.Path]::GetFileNameWithoutExtension($leaf)
    $ext = [System.IO.Path]::GetExtension($leaf).TrimStart(".")
    if ($stem -eq "__init__") {
        $parts = $Path.Split("/")
        if ($parts.Count -ge 2) { $stem = $parts[$parts.Count - 2] }
    }
    $candidates = @("tests/test_" + $stem + ".py")
    if ($ext -and $ext -ne "py") { $candidates += ("tests/test_" + $stem + "_" + $ext + ".py") }
    return @($candidates | Where-Object { Test-Path -LiteralPath (Join-Path $repoRoot $_) })
}

function Test-ProductionPath {
    param([string]$Path)
    if ($Path.StartsWith("tests/") -or $Path.StartsWith("docs/")) { return $false }
    if ($Path -like "*.md" -or $Path -like "*.txt") { return $false }
    return $true
}

function Invoke-ChangedSuite {
    $changed = @()
    $unmapped = @()
    $targets = @($ChangedAlwaysPytest)
    $jsChanged = @()

    Invoke-GateStep -Name ("Collect changed files ({0}...HEAD + working tree + untracked)" -f $BaseRef) -Body {
        if (-not (Test-BaseRef)) {
            $script:StepDetail = ("BaseRef '{0}' does not resolve (git fetch origin, or pass -BaseRef)" -f $BaseRef)
            return "FAIL"
        }
        $all = @(Get-GitPaths -Arguments @("diff", "--name-only", "--no-renames", "-z", ($BaseRef + "...HEAD")))
        $all += @(Get-GitPaths -Arguments @("diff", "--name-only", "--no-renames", "-z", "HEAD"))
        $all += @(Get-GitPaths -Arguments @("ls-files", "--others", "--exclude-standard", "-z"))
        $script:ChangedFiles = @(Merge-Unique -First $all -Second @())
        $script:StepDetail = ("{0} changed files" -f @($script:ChangedFiles).Count)
        return "PASS"
    }
    if (Test-Path variable:script:ChangedFiles) { $changed = @($script:ChangedFiles) }

    Write-Host ""
    Write-Host ("Changed files ({0}):" -f $changed.Count) -ForegroundColor Yellow
    foreach ($p in $changed) {
        Write-Host ("  {0}" -f $p)
        $hits = @(Get-MatchingTests -Path $p)
        $targets = @(Merge-Unique -First $targets -Second $hits)
        if ($hits.Count -eq 0 -and (Test-ProductionPath -Path $p) -and (Test-Path -LiteralPath (Join-Path $repoRoot $p))) {
            $unmapped += $p
        }
        if (($p -like "*.js" -or $p -like "*.mjs" -or $p -like "*.cjs") -and (Test-Path -LiteralPath (Join-Path $repoRoot $p))) {
            $jsChanged += $p
        }
    }

    Invoke-GateStep -Name "Two-Lane working-tree guard" -Body {
        Invoke-PyStep -Arguments ($PyRunPrefix + @("scripts/check_lane_guard.py", "--working-tree"))
    }
    Invoke-GateStep -Name ("Two-Lane branch guard ({0}...HEAD)" -f $BaseRef) -Body { Invoke-LaneGuardBranch }
    Invoke-GateStep -Name "Static security audit (7/7 PASS)" -Body { Invoke-SecurityAuditStep }
    Invoke-GateStep -Name "JS syntax check (changed JS + sw.js + v2/*.js)" -Body {
        param($js)
        if ($SkipNodeCheck) {
            $script:StepDetail = "-SkipNodeCheck"
            return "SKIP"
        }
        if (@($js).Count -eq 0) {
            $script:StepDetail = "no JS file changed"
            return "SKIP"
        }
        Invoke-NodeCheckFiles -Files (Merge-Unique -First @($js) -Second (Get-StaticJsFiles))
    } -ArgumentList @(, $jsChanged)
    Invoke-GateStep -Name "Pytest: changed + matching tests (+ lane guard, reachability)" -Body {
        param($t)
        Invoke-PytestTargets -Targets @($t)
    } -ArgumentList @(, $targets)

    Write-Host ""
    if ($unmapped.Count -gt 0) {
        Write-Host ("Changed production files with no direct matching test file ({0}):" -f $unmapped.Count) -ForegroundColor DarkYellow
        foreach ($p in $unmapped) { Write-Host ("  {0}" -f $p) -ForegroundColor DarkYellow }
    } else {
        Write-Host "Every changed production file has a direct matching test file." -ForegroundColor Green
    }

    return (Write-GateSummary -Title ("Changed-files verify (-Suite changed, base {0})" -f $BaseRef))
}

Push-Location $repoRoot
try {
    $py = Resolve-VerifyPython
    Write-Host ("APEX Verify | suite={0} | python={1}" -f $Suite, $py) -ForegroundColor Yellow

    if ($Suite -eq "gate" -or $Suite -eq "changed") {
        $script:Py = $py
        $script:NodeExe = Get-NodeExe
        if ($Suite -eq "gate") {
            $failedCount = [int](@(Invoke-GateSuite)[-1])
        } else {
            $failedCount = [int](@(Invoke-ChangedSuite)[-1])
        }
        if ($failedCount -gt 0) {
            Write-Host ("APEX Verify FAIL ({0} suite: {1} step(s) failed)" -f $Suite, $failedCount) -ForegroundColor Red
            exit 1
        }
        Write-Host ("APEX Verify PASS ({0} suite)" -f $Suite) -ForegroundColor Green
        exit 0
    }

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
