# Sets this PC up so APEX comes back by itself after a restart or a power cut, with nobody logged in. Safe to run any number of times:
# each task is replaced by the same task, a task the owner disabled stays disabled, and nothing that is running is stopped.
#
# Start it by double-clicking "APEX Install Tasks.bat" in the APEX folder (it asks Windows for administrator rights once).
# By hand, from an administrator PowerShell:  powershell -ExecutionPolicy Bypass -File scripts\install_all_tasks.ps1
#
# What it does:
#   tasks   APEX keepalive          every 15 minutes and at startup, logged on or not (S4U: no password is stored), restarted on failure,
#                                   run as soon as possible after a missed start. It restarts the testnet copy, the five-minute watch,
#                                   the quiet-loop watcher, the outcome feeds and the daily evidence copy (scripts\keepalive.ps1).
#           APEX Control Center     the dashboard (http://127.0.0.1:8765) at startup, logged on or not. The .bat still opens the page.
#           APEX fund               hourly at HH:06:30 (scripts\fund_tick.py), as before, now also logged off
#           APEX recorder           the market tape, at startup and every 5 minutes if it stopped, as before, now also logged off
#           APEX crypto paper book  hourly at HH:01:30 (scripts\paper_tick.py), as before, now also logged off
#           APEX grand paper        hourly at HH:35:00 (apex.fund.grand_main_live_shadow --if-due), paper shadow only, logged off
#           APEX multi-venue feeds  daily at 00:25:00 UTC (scripts\refresh_multi_venue_feeds.py), public read-only REST, logged off
#           APEX edge scanner       every 15 minutes (scripts\scan_edge_opportunities.py), public read-only REST/RPC, logged off
#           APEX frontier refresh fast   every 30 minutes (scripts.refresh_live_master_app --fast-public-only), public read-only, logged off
#           APEX frontier refresh daily  daily at 00:45:00 UTC (scripts.refresh_live_master_app), full read-only refresh, logged off
#           APEX outcomes, APEX outcome trades, APEX fullrate: only if already installed, switched to run logged off
#           APEX time sync          hourly clock resync (as SYSTEM)
#   power   no sleep and no hibernate while on mains power; wake timers allowed, so an hourly task can wake a sleeping PC
#   clock   Windows Time on automatic, polling every hour (SpecialPollInterval 3600)
#
# What it never does: start or schedule the real-money (mainnet) loop. Arming and starting it stay the owner's own act
# ("APEX Mainnet.bat"); see docs\RUNBOOK.md, "After a power cut". It also cannot change the BIOS: see the same section.
# After deploy\pc_handover.ps1 (the server took over) it installs only the Control Center, the crypto paper book, the time sync and the
# power and clock settings.
param(
    [string]$User = "",           # the owner's account; empty: whoever is signed in at the console (an elevated window can be another administrator's)
    [switch]$NoPause
)
$ErrorActionPreference = "Continue"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
. (Join-Path $PSScriptRoot "python_path.ps1")

$rows = New-Object System.Collections.Generic.List[object]
function Row($what, $result) { $rows.Add([pscustomobject]@{ What = $what; Result = $result }) | Out-Null; Write-Host ("  {0,-26} {1}" -f $what, $result) }
function Finish($code) {
    $logDir = Join-Path $root "logs"
    New-Item -ItemType Directory -Force $logDir | Out-Null
    $text = @("APEX install tasks, $((Get-Date).ToUniversalTime().ToString('s'))Z, user $User") + ($rows | ForEach-Object { "{0,-26} {1}" -f $_.What, $_.Result })
    Set-Content -Path (Join-Path $logDir "install_tasks.txt") -Value $text -Encoding utf8
    Write-Host ""
    Write-Host "==================== SUMMARY ===================="
    $rows | Format-Table -AutoSize | Out-String -Width 200 | Write-Host
    $bad = @($rows | Where-Object { $_.Result -like "FAILED*" }).Count
    if ($bad) {
        Write-Host "$bad item(s) FAILED. Send logs\install_tasks.txt to whoever looks after APEX." -ForegroundColor Red
        if ($code -eq 0) { $code = 1 }
    } else { Write-Host "All done. APEX will now start by itself after a restart, without anyone logging in." -ForegroundColor Green }
    Write-Host "Not done by this script, on purpose: the real-money loop is never started automatically. After a power cut, open the"
    Write-Host "Control Center and, only if you had it running, start it again yourself with 'APEX Mainnet.bat' (docs\RUNBOOK.md)."
    Write-Host "Saved to logs\install_tasks.txt."
    if (-not $NoPause) { Write-Host ""; Read-Host "Press Enter to close" | Out-Null }
    exit $code
}

$admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $admin) {
    Row "administrator rights" "FAILED: not elevated. Double-click 'APEX Install Tasks.bat' instead; it asks for them."
    Finish 1
}
if (-not $User) {
    # The account signed in at the console: the owner's, even when the elevation prompt was answered with another administrator's
    # password (then $env:USERNAME is that administrator). Nobody at the console (a remote session): this window's own account.
    try { $User = [string](Get-CimInstance Win32_ComputerSystem -ErrorAction Stop).UserName } catch { $User = "" }
    if (-not $User) { $User = "$env:USERDOMAIN\$env:USERNAME" }
}
Row "account" $User

try { $py = Get-ApexPython; $pyw = Get-ApexPython -Windowless; Row "python" $py }
catch { Row "python" "FAILED: $($_.Exception.Message)"; Finish 1 }

$handedOver = Test-Path (Join-Path $root "state\HANDED_OVER.json")
if ($handedOver) { Row "server handover" "state\HANDED_OVER.json found: the server runs the loops, so this PC gets no trading or recording tasks" }

function Install-Task($name, $description, $action, $triggers, $settings, [switch]$System) {
    try {
        $existing = Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
        $wasDisabled = $existing -and $existing.State -eq "Disabled"
        if ($System) { $principal = New-ScheduledTaskPrincipal -UserId "SYSTEM" -LogonType ServiceAccount -RunLevel Highest }
        else { $principal = New-ScheduledTaskPrincipal -UserId $User -LogonType S4U -RunLevel Limited }
        Register-ScheduledTask -TaskName $name -Description $description -Action $action -Trigger $triggers -Settings $settings `
            -Principal $principal -Force -ErrorAction Stop | Out-Null
        if ($wasDisabled) {
            Disable-ScheduledTask -TaskName $name -ErrorAction Stop | Out-Null
            Row $name "installed, kept DISABLED as you had it (enable it in Task Scheduler to use it)"
        } else {
            $p = (Get-ScheduledTask -TaskName $name).Principal.LogonType
            Row $name ("installed (" + $(if ($existing) { "replaced" } else { "new" }) + ", runs as $p)")
        }
    } catch { Row $name "FAILED: $($_.Exception.Message)" }
}

function Every($minutes, $first) {
    New-ScheduledTaskTrigger -Once -At $first -RepetitionInterval (New-TimeSpan -Minutes $minutes)
}
function Startup($delayMinutes = 1) {
    $t = New-ScheduledTaskTrigger -AtStartup
    $t.Delay = "PT{0}M" -f $delayMinutes            # the network and the disk settle first
    $t
}
# The hourly passes start at HH:01:30 (paper book) and HH:06:30 (fund). Replacing their tasks in those minutes could skip or cut the hour's
# pass, so between HH:00 and HH:08 this waits until HH:08, when both have started under the old definition (a running instance is not
# stopped by the replacement). Each start is then the next one still ahead, never an hour later than needed.
$now = Get-Date
if ($now.Minute -lt 8) {
    $until = $now.Date.AddHours($now.Hour).AddMinutes(8)
    Write-Host ("  waiting until {0:HH:mm} so this hour's fund and paper passes start first ({1:N0} min)..." -f $until, ($until - $now).TotalMinutes)
    Start-Sleep -Seconds ([math]::Ceiling(($until - $now).TotalSeconds))
    $now = Get-Date
}
function Next-At($minute, $second) {
    $t = $now.Date.AddHours($now.Hour).AddMinutes($minute).AddSeconds($second)
    if ($t -le $now.AddSeconds(30)) { $t = $t.AddHours(1) }
    $t
}

if (-not $handedOver) {
    # keepalive: the one that matters most after a reboot. It starts every session loop that is down.
    $ka = New-ScheduledTaskAction -Execute "powershell.exe" -WorkingDirectory $root `
        -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$root\scripts\keepalive.ps1`""
    $kaSet = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -WakeToRun `
        -ExecutionTimeLimit (New-TimeSpan -Minutes 10) -MultipleInstances IgnoreNew -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
    Install-Task "APEX keepalive" "Every 15 minutes and at startup: restarts any APEX session loop that is down (scripts\keepalive.ps1). Testnet and paper only; the mainnet loop only with restart_on_boot on, under HALT." `
        $ka @((Startup 2), (Every 15 $now.AddMinutes(2))) $kaSet

    $fund = New-ScheduledTaskAction -Execute $pyw -Argument "`"$root\scripts\fund_tick.py`"" -WorkingDirectory $root
    $fundSet = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -WakeToRun `
        -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 45) -RestartCount 1 -RestartInterval (New-TimeSpan -Minutes 5)
    Install-Task "APEX fund" "Hourly fund cycle: pods, allocator, risk, execution, shadows and committee. Paper or Hyperliquid testnet only (scripts\fund_tick.py). Log: logs\fund_tick.log" `
        $fund @(New-ScheduledTaskTrigger -Once -At (Next-At 6 30) -RepetitionInterval (New-TimeSpan -Hours 1)) $fundSet

    # A restart setting does not cover a process that dies after it started (tested: it stayed down), so it is also tried every 5 minutes;
    # IgnoreNew makes that do nothing while it runs.
    $rec = New-ScheduledTaskAction -Execute $pyw -Argument "-m apex.hl_recorder run" -WorkingDirectory $root
    $recSet = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
        -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Days 0) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
    Install-Task "APEX recorder" "Records Hyperliquid trades, order books, funding and open interest to data\hl\tape. Public data only, no keys, no orders." `
        $rec @((Startup 1), (Every 5 $now.AddMinutes(1))) $recSet

    # Installed by their own scripts when the owner wanted them: only switched to run logged off here, never added.
    foreach ($name in "APEX outcomes", "APEX outcome trades", "APEX fullrate") {
        $t = Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
        if (-not $t) { Row $name "not installed (optional; keepalive runs the outcome feeds anyway)"; continue }
        try {
            Set-ScheduledTask -TaskName $name -Principal (New-ScheduledTaskPrincipal -UserId $User -LogonType S4U -RunLevel Limited) -ErrorAction Stop | Out-Null
            Row $name "kept, now runs logged off too"
        } catch { Row $name "FAILED: $($_.Exception.Message)" }
    }
} else {
    foreach ($name in "APEX keepalive", "APEX fund", "APEX recorder") { Row $name "skipped: handed over to the server" }
}

# The crypto paper book holds no account and does not run on the server, so it stays on the PC after a handover too (deploy\pc_handover.ps1).
$paper = New-ScheduledTaskAction -Execute $pyw -Argument "`"$root\scripts\paper_tick.py`"" -WorkingDirectory $root
$paperSet = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -WakeToRun `
    -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 30) -RestartCount 2 -RestartInterval (New-TimeSpan -Minutes 5)
Install-Task "APEX crypto paper book" "Hourly paper cycle of the APEX crypto-perp book (scripts\paper_tick.py). Log: logs\paper_tick.log" `
    $paper @(New-ScheduledTaskTrigger -Once -At (Next-At 1 30) -RepetitionInterval (New-TimeSpan -Hours 1)) $paperSet

# Unified multi-engine paper shadow tick (PAPER_SHADOW_ONLY, zero keys, zero live orders): hourly at HH:35:00.
$grandPaper = New-ScheduledTaskAction -Execute $pyw `
    -Argument "-B -X specialize=0 -m apex.fund.grand_main_live_shadow --root `"$root`" --if-due --min-interval-min 55" -WorkingDirectory $root
$grandPaperSet = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -WakeToRun `
    -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 15) -RestartCount 1 -RestartInterval (New-TimeSpan -Minutes 5)
Install-Task "APEX grand paper" "Hourly unified multi-engine paper shadow tick (apex.fund.grand_main_live_shadow --if-due). Paper only, zero keys, zero orders." `
    $grandPaper @(New-ScheduledTaskTrigger -Once -At (Next-At 35 0) -RepetitionInterval (New-TimeSpan -Hours 1)) $grandPaperSet

# Public read-only multi-venue closed-bar feed refresher (zero API keys, zero orders): daily at 00:25:00 UTC in local time.
$utcFeedAt = [DateTime]::SpecifyKind($now.ToUniversalTime().Date.AddMinutes(25), [DateTimeKind]::Utc).ToLocalTime()
$mvFeeds = New-ScheduledTaskAction -Execute $pyw `
    -Argument "-B -X specialize=0 `"$root\scripts\refresh_multi_venue_feeds.py`" --root `"$root`"" -WorkingDirectory $root
$mvFeedsSet = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -WakeToRun `
    -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 15) -RestartCount 2 -RestartInterval (New-TimeSpan -Minutes 5)
Install-Task "APEX multi-venue feeds" "Daily 00:25 UTC read-only public REST closed-bar feed refresh into data\live_multi_venue and data\etf_live (zero keys, zero orders)." `
    $mvFeeds @(New-ScheduledTaskTrigger -Daily -At $utcFeedAt) $mvFeedsSet

# Read-only public multi-chain & cross-venue edge opportunity scanner (zero API keys, zero orders): every 15 minutes.
$edgeScan = New-ScheduledTaskAction -Execute $pyw `
    -Argument "-B -X specialize=0 `"$root\scripts\scan_edge_opportunities.py`" --root `"$root`"" -WorkingDirectory $root
$edgeScanSet = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 5) -RestartCount 1 -RestartInterval (New-TimeSpan -Minutes 2)
Install-Task "APEX edge scanner" "Every-15-min read-only public REST/RPC edge scanner (Hyperliquid, HyperEVM, Solana DEX, Polymarket) into state\paper\edge_scanner\latest.json (zero keys, zero orders)." `
    $edgeScan @(Every 15 $now.AddMinutes(2)) $edgeScanSet

# Read-only public frontier refresh of the Control Center's state files (zero API keys, zero orders, never apex.live): the fast public
# feeds every 30 minutes, and the full refresh daily at 00:45:00 UTC in local time, 20 minutes after the multi-venue feeds.
$frontierFast = New-ScheduledTaskAction -Execute $pyw `
    -Argument "-B -X specialize=0 -m scripts.refresh_live_master_app --fast-public-only" -WorkingDirectory $root
$frontierFastSet = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 10) -RestartCount 1 -RestartInterval (New-TimeSpan -Minutes 2)
Install-Task "APEX frontier refresh fast" "Every-30-min read-only public fast feed refresh (scripts\refresh_live_master_app.py --fast-public-only) into state\ (zero keys, zero orders)." `
    $frontierFast @(Every 30 $now.AddMinutes(4)) $frontierFastSet

$utcFrontierAt = [DateTime]::SpecifyKind($now.ToUniversalTime().Date.AddMinutes(45), [DateTimeKind]::Utc).ToLocalTime()
$frontierDaily = New-ScheduledTaskAction -Execute $pyw `
    -Argument "-B -X specialize=0 -m scripts.refresh_live_master_app" -WorkingDirectory $root
$frontierDailySet = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -WakeToRun `
    -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 30) -RestartCount 1 -RestartInterval (New-TimeSpan -Minutes 5)
Install-Task "APEX frontier refresh daily" "Daily 00:45 UTC read-only full frontier refresh (scripts\refresh_live_master_app.py) into state\ (zero keys, zero orders)." `
    $frontierDaily @(New-ScheduledTaskTrigger -Daily -At $utcFrontierAt) $frontierDailySet

# No "APEX master all-stacks" task: scripts\keepalive.ps1 already keeps scripts\run_master_all_stacks.py --loop running (every 15 minutes
# inside the loop). A second, scheduled copy would run the same paper meta-executor twice and race on its state files.


# The Control Center, on its own: the owner's window onto the PC, and the phones' through Tailscale. No key. "Stop app" in its side bar
# still stops it; it then starts again at the next boot (not before), so stopping it is respected.
$app = New-ScheduledTaskAction -Execute $pyw -Argument "-m apex.app" -WorkingDirectory $root
$appSet = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Days 0) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
Install-Task "APEX Control Center" "The APEX dashboard at http://127.0.0.1:8765, started at boot whether or not anyone logs on. Reads state\, holds no key." `
    $app @(Startup 1) $appSet

# The hourly order passes and the ledger's time-stamps assume a correct clock; Windows' default polls about once a week.
$ts = New-ScheduledTaskAction -Execute "w32tm.exe" -Argument "/resync /nowait"
$tsSet = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 5) -MultipleInstances IgnoreNew
Install-Task "APEX time sync" "Hourly Windows clock resync for APEX (w32tm /resync)." $ts @((Startup 3), (Every 60 $now.AddMinutes(5))) $tsSet -System

# Power: a sleeping PC runs nothing (142 of 336 hours asleep, deploy\README.md). Mains power only: a laptop on battery may still sleep.
$powerOk = $true
foreach ($args_ in @(@("/change", "standby-timeout-ac", "0"), @("/change", "hibernate-timeout-ac", "0"),
                     @("/setacvalueindex", "SCHEME_CURRENT", "SUB_SLEEP", "RTCWAKE", "1"), @("/setactive", "SCHEME_CURRENT"))) {
    & powercfg.exe @args_ 2>&1 | Out-Null
    if ($LASTEXITCODE -ne 0) { $powerOk = $false; Row "power" "FAILED: powercfg $($args_ -join ' ') (exit $LASTEXITCODE)" }
}
if ($powerOk) { Row "power" "never sleeps or hibernates on mains power; wake timers allowed" }

# Clock: the NTP client polls every 3600 s once the peer carries the SpecialInterval flag (0x1; 0x8 = client mode).
try {
    Set-Service -Name W32Time -StartupType Automatic -ErrorAction Stop
    Start-Service -Name W32Time -ErrorAction SilentlyContinue
    & w32tm.exe /config /manualpeerlist:"time.windows.com,0x9" /syncfromflags:manual /update 2>&1 | Out-Null
    Set-ItemProperty -Path "HKLM:\SYSTEM\CurrentControlSet\Services\W32Time\TimeProviders\NtpClient" -Name SpecialPollInterval -Value 3600 -Type DWord -ErrorAction Stop
    & w32tm.exe /config /update 2>&1 | Out-Null
    & w32tm.exe /resync /nowait 2>&1 | Out-Null
    Row "clock" "Windows Time automatic, polls time.windows.com every hour"
} catch { Row "clock" "FAILED: $($_.Exception.Message)" }

Row "APEX Mainnet" "NOT scheduled, on purpose: after a restart it stays off until you start it (docs\RUNBOOK.md)"
Row "BIOS" "check once by hand: 'Restore on AC power loss' = Power On (docs\RUNBOOK.md)"
$failedCount = @($rows | Where-Object { $_.Result -like "FAILED*" }).Count
Finish $(if ($failedCount -gt 0) { 1 } else { 0 })
