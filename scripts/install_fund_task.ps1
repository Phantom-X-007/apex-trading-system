# Registers the hourly APEX fund task (runs at HH:06:30, only while you are logged on).
# Remove it with:  Unregister-ScheduledTask -TaskName "APEX fund" -Confirm:$false
$root = Split-Path -Parent $PSScriptRoot
$action  = New-ScheduledTaskAction -Execute "C:\Python313\pythonw.exe" -Argument "`"$root\scripts\fund_tick.py`"" -WorkingDirectory $root
$start   = (Get-Date).Date.AddHours((Get-Date).Hour + 1).AddMinutes(6).AddSeconds(30)
$trigger = New-ScheduledTaskTrigger -Once -At $start -RepetitionInterval (New-TimeSpan -Hours 1)
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 45) `
    -RestartCount 1 -RestartInterval (New-TimeSpan -Minutes 5)
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName "APEX fund" `
    -Description "Hourly fund cycle: pods, allocator, risk, execution, shadows and committee. Paper or Hyperliquid testnet only (scripts\fund_tick.py). Log: logs\fund_tick.log" `
    -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Force | Out-Null
Get-ScheduledTask -TaskName "APEX fund" | Get-ScheduledTaskInfo | Format-List NextRunTime, LastRunTime, LastTaskResult
