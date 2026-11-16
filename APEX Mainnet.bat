@echo off
rem APEX real-money copy. Runs only if the Control Center shows it ARMED. Keep this window open while it trades.
cd /d "%~dp0"
if not exist "state\mainnet" mkdir "state\mainnet"
if not exist "state\mainnet\run.ps1" (
  copy /y "scripts\mainnet_run.ps1.template" "state\mainnet\run.ps1" >nul
  echo A launcher was created at state\mainnet\run.ps1. Fill in the two values in Notepad, save, then run this again.
  start "" notepad "state\mainnet\run.ps1"
  pause
  exit /b 0
)
powershell -NoProfile -ExecutionPolicy Bypass -NoExit -File "state\mainnet\run.ps1"
