# Registers "APEX keepalive": at logon and every 15 minutes it runs scripts\keepalive.ps1, which restarts the testnet copy and the
# five-minute limit watch if either has stopped. Runs as the logged-on user, like the other APEX tasks. Remove with:
#   Unregister-ScheduledTask -TaskName "APEX keepalive" -Confirm:$false
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$script = Join-Path $root "scripts\keepalive.ps1"
$action = New-ScheduledTaskAction -Execute "powershell.exe" -WorkingDirectory $root `
    -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$script`""
$atLogon = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$every = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(2) -RepetitionInterval (New-TimeSpan -Minutes 15)
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 5) -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName "APEX keepalive" -Action $action -Trigger $atLogon, $every -Settings $settings -Force | Out-Null
Get-ScheduledTask -TaskName "APEX keepalive" | Select-Object TaskName, State
