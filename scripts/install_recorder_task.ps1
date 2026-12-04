# Prefer "APEX Install Tasks.bat" (scripts\install_all_tasks.ps1): it installs this task to run whether or not anyone is logged on.
# Registers the market recorder: starts at logon, restarts if it stops, only one copy at a time. It warns below 20 GB of free disk and skips (exit 3, status file) below 3 GB.
# Public market data only. It has no keys. Remove it with:  Unregister-ScheduledTask -TaskName "APEX recorder" -Confirm:$false
$root = Split-Path -Parent $PSScriptRoot
. (Join-Path $PSScriptRoot "python_path.ps1")
$pyw = Get-ApexPython -Windowless      # the one interpreter choice for every APEX task (scripts\python_path.ps1)
$action  = New-ScheduledTaskAction -Execute $pyw -Argument "-m apex.hl_recorder run" -WorkingDirectory $root
$logon   = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
# Restart settings do not cover a process that dies after it started (tested: it stayed down). So try every 5 minutes; IgnoreNew makes that do nothing while it is running.
$every   = New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes 5)
$trigger = @($logon, $every)
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Days 0)
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName "APEX recorder" `
    -Description "Records Hyperliquid trades, order books, funding and open interest to data\hl\tape. Public data only, no keys, no orders." `
    -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Force | Out-Null
Start-ScheduledTask -TaskName "APEX recorder"
Get-ScheduledTask -TaskName "APEX recorder" | Select-Object TaskName, State | Format-List
