@echo off
rem APEX Install Tasks: double-click once (and again after moving the APEX folder or reinstalling Python). Windows asks for
rem administrator rights; say Yes. It makes APEX start by itself after a restart or a power cut, with nobody logged in,
rem keeps the PC from sleeping on mains power and keeps its clock right. Safe to run again at any time. It never starts the
rem real-money loop. What it did is printed at the end and saved to logs\install_tasks.txt. Details: docs\RUNBOOK.md.
cd /d "%~dp0"
net session >nul 2>&1
if %errorlevel% neq 0 (
  if "%~1"=="elevated" (
    echo Administrator rights were not granted, so nothing was installed.
    pause
    exit /b 1
  )
  powershell -NoProfile -Command "try { Start-Process -FilePath '%~f0' -ArgumentList 'elevated' -Verb RunAs -ErrorAction Stop } catch { Write-Host 'Windows did not give administrator rights, so nothing was installed.'; Read-Host 'Press Enter to close' }"
  exit /b 0
)
rem No account name is passed through the elevation: cmd /c strips the outer quotes of a line with more than two, and a quoted name broke
rem the path (review, 2026-11-18). install_all_tasks.ps1 asks Windows who is signed in at the console instead.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\install_all_tasks.ps1"
