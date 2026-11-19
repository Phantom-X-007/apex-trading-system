@echo off
rem Hand APEX over to the server: double-click once the server's status reads healthy. The PC then stops running the testnet account,
rem the market recorder and the evidence copy, so one account never has two machines (deploy\README.md). Windows asks for administrator
rem rights; say Yes. It refuses while this PC is armed for real money. To give the PC its role back: double-click pc_handover_undo.bat.
cd /d "%~dp0"
set "MODE=%~1"
if /i "%MODE%"=="elevated" set "MODE=%~2"
net session >nul 2>&1
if %errorlevel% neq 0 (
  if /i "%~1"=="elevated" (
    echo Administrator rights were not granted, so nothing was changed.
    pause
    exit /b 1
  )
  powershell -NoProfile -Command "try { Start-Process -FilePath '%~f0' -ArgumentList 'elevated %MODE%' -Verb RunAs -ErrorAction Stop } catch { Write-Host 'Windows did not give administrator rights, so nothing was changed.'; Read-Host 'Press Enter to close' }"
  exit /b 0
)
if /i "%MODE%"=="undo" (
  powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0pc_handover.ps1" -Undo
) else (
  powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0pc_handover.ps1"
)
