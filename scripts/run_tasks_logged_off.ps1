# Lets the APEX tasks run after a reboot without anyone logging in. S4U stores no password. Needs an elevated prompt once.
# Sleep still stops them: a sleeping PC runs nothing. Undo by re-registering with -LogonType Interactive.
param([string]$Log = "")
function Say($x) { if ($Log) { Add-Content -Path $Log -Value $x -Encoding utf8 } else { Write-Output $x } }
$user = "$env:USERDOMAIN\$env:USERNAME"
foreach ($name in "APEX fund", "APEX recorder", "APEX crypto paper book") {
    try {
        $t = Get-ScheduledTask -TaskName $name -ErrorAction Stop
        $p = New-ScheduledTaskPrincipal -UserId $user -LogonType S4U -RunLevel Limited
        Set-ScheduledTask -TaskName $name -Principal $p -ErrorAction Stop | Out-Null
        Say "$name : now $((Get-ScheduledTask -TaskName $name).Principal.LogonType)"
    } catch { Say "$name : FAILED $($_.Exception.Message)" }
}
Say "done"
