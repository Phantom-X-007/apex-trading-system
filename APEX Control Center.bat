@echo off
rem APEX Control Center: double-click to open the dashboard. It runs quietly in the background on this PC only
rem (http://127.0.0.1:8765). Double-clicking again just reopens the page. Stop it with "Stop app" in the side bar.
setlocal
cd /d "%~dp0"
if not exist "state\app" mkdir "state\app"
if exist "state\app\APP_OFF" del /f /q "state\app\APP_OFF"
powershell -NoProfile -ExecutionPolicy Bypass -Command "$ErrorActionPreference='Stop'; $root=(Get-Location).Path; $appDir=Join-Path $root 'state\app'; $crashLog=Join-Path $appDir 'launcher_crash.log'; try { . (Join-Path $root 'scripts\python_path.ps1'); $pyw=Get-ApexPython -Windowless } catch { $msg='['+(Get-Date).ToUniversalTime().ToString('s')+'Z] '+$_.Exception.Message; Add-Content -LiteralPath $crashLog -Value $msg; [Console]::Error.WriteLine($msg); exit 1 }; $stamp=(Get-Date).ToUniversalTime().ToString('yyyyMMdd_HHmmss')+'_'+$PID; $outLog=Join-Path $appDir ('launcher_'+$stamp+'.out.log'); $errLog=Join-Path $appDir ('launcher_'+$stamp+'.err.log'); $p=Start-Process -FilePath $pyw -ArgumentList @('-m','apex.app','--open') -WorkingDirectory $root -WindowStyle Hidden -RedirectStandardOutput $outLog -RedirectStandardError $errLog -PassThru; $null=$p.Handle; if ($p.WaitForExit(1500)) { $code=[int]$p.ExitCode; if ($code -ne 0) { $errText=if (Test-Path -LiteralPath $errLog) { Get-Content -LiteralPath $errLog -Raw } else { '' }; $outText=if (Test-Path -LiteralPath $outLog) { Get-Content -LiteralPath $outLog -Raw } else { '' }; $msg='['+(Get-Date).ToUniversalTime().ToString('s')+'Z] APEX Control Center exited early (exit '+$code+') via '+$pyw+[Environment]::NewLine+$errText+$outText; Add-Content -LiteralPath $crashLog -Value $msg; [Console]::Error.WriteLine($msg); exit $code }; Remove-Item -LiteralPath $outLog,$errLog -ErrorAction SilentlyContinue }; exit 0"
set "RC=%errorlevel%"
if not "%RC%"=="0" (
  echo.
  echo APEX Control Center failed to start ^(exit %RC%^). See state\app\launcher_crash.log for details.
  if not defined APEX_NONINTERACTIVE pause
  exit /b %RC%
)
exit /b 0
