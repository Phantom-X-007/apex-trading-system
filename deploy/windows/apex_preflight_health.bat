@echo off
setlocal
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0apex_preflight_health.ps1" %*
exit /b %ERRORLEVEL%
