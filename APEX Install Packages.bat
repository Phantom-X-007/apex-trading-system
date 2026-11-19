@echo off
rem APEX Install Packages: double-click after installing Python, on a new PC, or when told the package list changed.
rem It installs the exact package versions APEX was tested with (requirements.lock) and does nothing if they are already there.
rem Needs the internet. Details: docs\RUNBOOK.md.
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\install_deps.ps1" %*
