# Superseded on 2026-11-18 by scripts\install_all_tasks.ps1 ("APEX Install Tasks.bat"), which registers "APEX keepalive" to run whether
# or not anyone is logged on, at startup and every 15 minutes, together with the other APEX tasks. This only hands over to it; it needs
# an administrator PowerShell, as the S4U tasks do. Remove the task with:
#   Unregister-ScheduledTask -TaskName "APEX keepalive" -Confirm:$false
& (Join-Path $PSScriptRoot "install_all_tasks.ps1") -NoPause
