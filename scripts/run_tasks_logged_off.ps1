# Superseded on 2026-11-18 by scripts\install_all_tasks.ps1 ("APEX Install Tasks.bat"). This file covered only fund, recorder and the
# paper book, so after a reboot with nobody logged in the keepalive task (and with it the testnet copy and the five-minute watch) did not
# run. It now hands over to the full installer. Needs an administrator PowerShell once.
param([string]$Log = "")
$out = & (Join-Path $PSScriptRoot "install_all_tasks.ps1") -NoPause *>&1 | Out-String
if ($Log) { Add-Content -Path $Log -Value $out -Encoding utf8 } else { Write-Output $out }
