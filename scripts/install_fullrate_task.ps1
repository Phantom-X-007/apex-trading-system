# After installing with this script, run "APEX Install Tasks.bat" once: it switches this task to run whether or not anyone is logged on.
# Registers the full-rate quote recorder (apex.fullrate): starts at logon, restarts if it stops, only one copy at a time.
# It records best bid and offer and trades for six perps on Hyperliquid and Binance futures to data\fullrate, for the tier-3
# measurement (python -m apex.fullrate_study). Public market data only. It has no keys and cannot place orders.
# It is separate from "APEX recorder" and writes none of that recorder's files.
# Bounded: 1.5 GB a day and 21 days kept (state\fullrate\config.json changes both), and it pauses below 25 GB of free disk.
# Stop it cleanly:   New-Item state\fullrate\STOP -ItemType File      (it ends within seconds and stays ended while the file is there)
# Start it again:    Remove-Item state\fullrate\STOP
# Remove it with:    Unregister-ScheduledTask -TaskName "APEX fullrate" -Confirm:$false
$root = Split-Path -Parent $PSScriptRoot
. (Join-Path $PSScriptRoot "python_path.ps1")
$pyw = Get-ApexPython -Windowless      # the one interpreter choice for every APEX task (scripts\python_path.ps1)
$action  = New-ScheduledTaskAction -Execute $pyw -Argument "-m apex.fullrate --loop" -WorkingDirectory $root
$logon   = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
# Restart settings do not cover a process that dies after it started (tested on the recorder task: it stayed down). So try every
# 5 minutes; IgnoreNew makes that do nothing while it is running, and with the STOP file in place each try exits at once.
$every   = New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes 5)
$trigger = @($logon, $every)
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Days 0)
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName "APEX fullrate" `
    -Description "Records full-rate quotes and trades for six perps on Hyperliquid and Binance futures to data\fullrate. Public data only, no keys, no orders." `
    -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Force | Out-Null
Start-ScheduledTask -TaskName "APEX fullrate"
Get-ScheduledTask -TaskName "APEX fullrate" | Select-Object TaskName, State | Format-List
