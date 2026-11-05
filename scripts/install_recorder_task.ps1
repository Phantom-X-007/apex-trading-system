# Registers the market recorder: starts at logon, restarts if it stops, only one copy at a time. It stops itself below 20 GB of free disk.
# Public market data only. It has no keys. Remove it with:  Unregister-ScheduledTask -TaskName "APEX recorder" -Confirm:$false
$root = Split-Path -Parent $PSScriptRoot
$action  = New-ScheduledTaskAction -Execute "C:\Python313\pythonw.exe" -Argument "-m apex.hl_recorder run" -WorkingDirectory $root
$trigger = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Days 0) `
    -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 5)
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName "APEX recorder" `
    -Description "Records Hyperliquid trades, order books, funding and open interest to data\hl\tape. Public data only, no keys, no orders." `
    -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Force | Out-Null
Start-ScheduledTask -TaskName "APEX recorder"
Get-ScheduledTask -TaskName "APEX recorder" | Select-Object TaskName, State | Format-List
