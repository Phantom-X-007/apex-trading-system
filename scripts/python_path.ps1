# The one place that decides which Python the APEX tasks and scripts use. Dot-source it, then call Get-ApexPython:
#     . (Join-Path $PSScriptRoot "python_path.ps1")
#     $py = Get-ApexPython            # python.exe, for console runs and keepalive's launches
#     $pyw = Get-ApexPython -Windowless   # pythonw.exe beside it, for scheduled tasks (no window flashes up)
#
# Before 2026-11-18 each file chose for itself: keepalive took the first python on PATH, every task installer wrote
# C:\Python313\pythonw.exe, and the Control Center launcher took the first pythonw on PATH. On a PC with two Pythons the loops and the
# hourly tasks could run on different interpreters with different packages, and nothing said so.
#
# Order, first that exists and is 3.11 or newer wins:
#   1. APEX_PYTHON, if set (a full path to python.exe): the owner's explicit choice
#   2. C:\Python313\python.exe: what every task used so far, so an existing PC keeps the interpreter it already has
#   3. python on PATH, except the Microsoft Store stub under WindowsApps (it opens the Store instead of running)
#   4. the py launcher's newest Python 3
# It throws when none is found, with a sentence the owner can act on.

function Test-ApexPython([string]$exe) {
    if (-not $exe -or -not (Test-Path -LiteralPath $exe)) { return $false }
    if ($exe -match '\\WindowsApps\\') { return $false }
    $before = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $v = & $exe -c "import sys; print('%d.%d' % sys.version_info[:2])" 2>$null
        if ($LASTEXITCODE -ne 0 -or -not $v) { return $false }
        $parts = ([string]$v).Trim().Split(".")
        return ([int]$parts[0] -eq 3 -and [int]$parts[1] -ge 11)
    } catch { return $false } finally { $ErrorActionPreference = $before }
}

function Get-ApexPython([switch]$Windowless) {
    $candidates = @()
    if ($env:APEX_PYTHON) { $candidates += $env:APEX_PYTHON }
    $candidates += "C:\Python313\python.exe"
    $onPath = Get-Command python.exe -All -ErrorAction SilentlyContinue | ForEach-Object { $_.Source }
    if ($onPath) { $candidates += $onPath }
    $launcher = (Get-Command py.exe -ErrorAction SilentlyContinue).Source
    if ($launcher) {
        $before = $ErrorActionPreference
        $ErrorActionPreference = "Continue"
        try { $fromPy = & $launcher -3 -c "import sys; print(sys.executable)" 2>$null; if ($LASTEXITCODE -eq 0 -and $fromPy) { $candidates += ([string]$fromPy).Trim() } }
        catch { } finally { $ErrorActionPreference = $before }
    }
    foreach ($c in $candidates) {
        if (Test-ApexPython $c) {
            $exe = [IO.Path]::GetFullPath($c)
            if ($Windowless) {
                $w = Join-Path (Split-Path -Parent $exe) "pythonw.exe"
                if (Test-Path -LiteralPath $w) { return $w }
            }
            return $exe
        }
    }
    throw "Python 3.11 or newer was not found. Install Python 3.13 from python.org into C:\Python313 (tick 'Add to PATH'), or set APEX_PYTHON to the full path of python.exe."
}
