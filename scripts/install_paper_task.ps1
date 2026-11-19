# Prefer "APEX Install Tasks.bat" (scripts\install_all_tasks.ps1): it installs this task to run whether or not anyone is logged on.
# Registers the hourly APEX crypto paper-book task (runs at HH:01:30, only while you are logged on).
# Remove it with:  Unregister-ScheduledTask -TaskName "APEX crypto paper book" -Confirm:$false
$root = Split-Path -Parent $PSScriptRoot
. (Join-Path $PSScriptRoot "python_path.ps1")
$pyw = Get-ApexPython -Windowless      # the one interpreter choice for every APEX task (scripts\python_path.ps1)
$action  = New-ScheduledTaskAction -Execute $pyw -Argument "`"$root\scripts\paper_tick.py`"" -WorkingDirectory $root
$start   = (Get-Date).Date.AddHours((Get-Date).Hour + 1).AddSeconds(90)
$trigger = New-ScheduledTaskTrigger -Once -At $start -RepetitionInterval (New-TimeSpan -Hours 1)
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 30) `
    -RestartCount 2 -RestartInterval (New-TimeSpan -Minutes 5)
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName "APEX crypto paper book" `
    -Description "Hourly paper cycle of the APEX crypto-perp book (scripts\paper_tick.py). Log: logs\paper_tick.log" `
    -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Force | Out-Null
Get-ScheduledTask -TaskName "APEX crypto paper book" | Get-ScheduledTaskInfo | Format-List NextRunTime, LastRunTime, LastTaskResult
