# After installing with this script, run "APEX Install Tasks.bat" once: it switches this task to run whether or not anyone is logged on.
# Registers the outcome market recorders: they start at logon, restart if they stop, only one copy of each at a time.
# Public market data only. They have no keys and place no orders. Remove them with:
#   Unregister-ScheduledTask -TaskName "APEX outcomes" -Confirm:$false
#   Unregister-ScheduledTask -TaskName "APEX outcome trades" -Confirm:$false
$root = Split-Path -Parent $PSScriptRoot
. (Join-Path $PSScriptRoot "python_path.ps1")
$pyw = Get-ApexPython -Windowless      # the one interpreter choice for every APEX task (scripts\python_path.ps1)
foreach ($t in @(@("APEX outcomes", "record", "Snapshots Hyperliquid outcome market books every 10 minutes and scores two paper tests."), @("APEX outcome trades", "trades", "Records every Hyperliquid outcome market trade from the public feed."))) {
    $action  = New-ScheduledTaskAction -Execute $pyw -Argument "-m apex.hl_outcomes $($t[1])" -WorkingDirectory $root
    $logon   = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
    # As with the market recorder, a restart setting does not cover a process that dies after it started. So try every 5 minutes; IgnoreNew does nothing while it runs.
    $every   = New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes 5)
    $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Days 0)
    $principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited
    Register-ScheduledTask -TaskName $t[0] -Description "$($t[2]) Public data only, no keys, no orders." -Action $action -Trigger @($logon, $every) -Settings $settings -Principal $principal -Force | Out-Null
    Start-ScheduledTask -TaskName $t[0]
    Get-ScheduledTask -TaskName $t[0] | Select-Object TaskName, State | Format-List
}
