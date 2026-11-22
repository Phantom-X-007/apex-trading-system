<#
.SYNOPSIS
    Docs-only mirror of APEX brain files (AGENTS.md, CLAUDE.md, HANDOFF.md, docs/) to a Google Drive folder for Gemini web.
.DESCRIPTION
    Dry-run by default. Pass -Apply to perform the copy.
    Hard safety guardrails:
      - Refuses any destination inside the APEX repository checkout.
      - Mirrors ONLY AGENTS.md, CLAUDE.md, HANDOFF.md, and docs/ (never code, .git, state/, data/, reports/, logs/, *.key, *.pem, *.p12, *.pfx, .env*, mainnet.env, run.ps1, or token*).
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

Write-Host "APEX docs-only brain mirror"
Write-Host "  Source : $RepoRoot (AGENTS.md, CLAUDE.md, HANDOFF.md, docs/)"
Write-Host "  Dest   : $DestFull"
Write-Host "  Mode   : $(if ($Apply) { 'APPLY' } else { 'DRY-RUN (pass -Apply to write)' })"

if (-not $Apply) {
    foreach ($f in $BrainFiles) {
        $src = Join-Path $RepoRoot $f
        if (Test-Path $src) {
            Write-Host "  [DRY-RUN] copy $f -> $DestFull\$f"
        }
    }
    robocopy $DocsSrc $DocsDst /MIR /SL /L /XF *.key *.pem *.p12 *.pfx .env* mainnet.env token* viewers.json remote.json run.ps1 /XD .git state data | Out-Host
    exit 0
}

New-Item -ItemType Directory -Force -Path $DestFull | Out-Null
New-Item -ItemType Directory -Force -Path $DocsDst | Out-Null

foreach ($f in $BrainFiles) {
    $src = Join-Path $RepoRoot $f
    if (Test-Path $src) {
        Copy-Item -Force -Path $src -Destination (Join-Path $DestFull $f)
    }
}

# robocopy returns 0..7 for success (0=no change, 1=copied, 2=extra deleted, etc.); >=8 is an error
robocopy $DocsSrc $DocsDst /MIR /SL /R:2 /W:2 /XF *.key *.pem *.p12 *.pfx .env* mainnet.env token* viewers.json remote.json run.ps1 /XD .git state data | Out-Host
if ($LASTEXITCODE -ge 8) {
    throw "robocopy failed with exit code $LASTEXITCODE"
}
Write-Host "Mirror complete (docs-only, zero code/state/secrets)."
exit 0
