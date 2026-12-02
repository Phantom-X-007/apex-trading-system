<#
.SYNOPSIS
    Docs-only mirror of APEX brain files (AGENTS.md, CLAUDE.md, HANDOFF.md, docs/) to a Google Drive folder for Gemini web.
.DESCRIPTION
    Dry-run by default. Pass -Apply to perform the copy.
    Hard safety guardrails:
      - Refuses any destination inside the APEX repository checkout.
      - Refuses/skips filesystem reparse points (symlinks/junctions) via ReparsePoint checks and robocopy /SL /XJ.
      - Enforces a strict docs-only extension allowlist (*.md, *.txt) so scripts/code (*.py, *.js, *.mjs, *.ps1, *.sh), .git, state/, data/, reports/, logs/, *.key, *.pem, *.p12, *.pfx, .env*, mainnet.env, run.ps1, and token* are NEVER mirrored.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$Dest,

    [switch]$Apply
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Split-Path -Parent $PSScriptRoot)).Path
$DestFull = [System.IO.Path]::GetFullPath($Dest)

function Test-IsReparsePoint([string]$PathToCheck) {
    if (-not (Test-Path -LiteralPath $PathToCheck)) { return $false }
    $item = Get-Item -LiteralPath $PathToCheck -Force
    return (($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0)
}

function Test-IsSymlinkOrJunction([string]$PathToCheck) {
    if (-not (Test-Path -LiteralPath $PathToCheck)) { return $false }
    $item = Get-Item -LiteralPath $PathToCheck -Force
    if (($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -eq 0) { return $false }
    $lt = $item.LinkType
    return (-not $lt) -or ($lt -eq "SymbolicLink") -or ($lt -eq "Junction")
}

# Hard refusal: never mirror inside the git repository itself (Audit L-04: enforce trailing separator boundary)
$Sep = [System.IO.Path]::DirectorySeparatorChar
$RepoRootNorm = $RepoRoot.TrimEnd('\', '/')
$DestNorm = $DestFull.TrimEnd('\', '/')
$RepoRootPrefix = $RepoRootNorm + $Sep
if ($DestNorm.Equals($RepoRootNorm, [System.StringComparison]::OrdinalIgnoreCase) -or
    $DestNorm.StartsWith($RepoRootPrefix, [System.StringComparison]::OrdinalIgnoreCase)) {
    throw "Refused: destination '$DestFull' is inside the APEX repository '$RepoRoot'."
}

$DocsSrc = Join-Path $RepoRoot "docs"
$DocsDst = Join-Path $DestFull "docs"
$BrainFiles = @("AGENTS.md", "CLAUDE.md", "HANDOFF.md")

# Hard refusal: never follow or write through filesystem reparse points (symlinks/junctions)
if (Test-IsReparsePoint $DocsSrc) {
    throw "Refused: source '$DocsSrc' is a filesystem reparse point (symlink/junction)."
}
if (Test-IsSymlinkOrJunction $DestFull) {
    throw "Refused: destination '$DestFull' is a filesystem reparse point (symlink/junction)."
}
if (Test-IsSymlinkOrJunction $DocsDst) {
    throw "Refused: destination '$DocsDst' is a filesystem reparse point (symlink/junction)."
}

Write-Host "APEX docs-only brain mirror"
Write-Host "  Source : $RepoRoot (AGENTS.md, CLAUDE.md, HANDOFF.md, docs/*.md, docs/*.txt)"
Write-Host "  Dest   : $DestFull"
Write-Host "  Mode   : $(if ($Apply) { 'APPLY' } else { 'DRY-RUN (pass -Apply to write)' })"

if (-not $Apply) {
    foreach ($f in $BrainFiles) {
        $src = Join-Path $RepoRoot $f
        if (Test-Path -LiteralPath $src) {
            if (Test-IsReparsePoint $src) {
                Write-Host "  [DRY-RUN] skip reparse point $f"
            } else {
                Write-Host "  [DRY-RUN] copy $f -> $DestFull\$f"
            }
        }
    }
    robocopy $DocsSrc $DocsDst *.md *.txt /MIR /SL /XJ /L /XF *.key *.pem *.p12 *.pfx .env* mainnet.env token* viewers.json remote.json run.ps1 *.py *.js *.mjs *.ps1 *.sh /XD .git state data | Out-Host
    exit 0
}

New-Item -ItemType Directory -Force -Path $DestFull | Out-Null
New-Item -ItemType Directory -Force -Path $DocsDst | Out-Null

foreach ($f in $BrainFiles) {
    $src = Join-Path $RepoRoot $f
    if (Test-Path -LiteralPath $src) {
        if (Test-IsReparsePoint $src) {
            Write-Host "  [SKIP] reparse point refused: $f"
            continue
        }
        $dstFile = Join-Path $DestFull $f
        if (Test-IsReparsePoint $dstFile) {
            throw "Refused: destination file '$dstFile' is a filesystem reparse point."
        }
        Copy-Item -Force -LiteralPath $src -Destination $dstFile
    }
}

# robocopy returns 0..7 for success (0=no change, 1=copied, 2=extra deleted, etc.); >=8 is an error
robocopy $DocsSrc $DocsDst *.md *.txt /MIR /SL /XJ /R:2 /W:2 /XF *.key *.pem *.p12 *.pfx .env* mainnet.env token* viewers.json remote.json run.ps1 *.py *.js *.mjs *.ps1 *.sh /XD .git state data | Out-Host
if ($LASTEXITCODE -ge 8) {
    throw "robocopy failed with exit code $LASTEXITCODE"
}
Write-Host "Mirror complete (docs-only allowlist *.md/*.txt, zero code/state/secrets, reparse points excluded)."
exit 0
