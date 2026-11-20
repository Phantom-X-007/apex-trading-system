@echo off
rem APEX Control Center: double-click to open the dashboard. It runs quietly in the background on this PC only
rem (http://127.0.0.1:8765). Double-clicking again just reopens the page. Stop it with "Stop app" in the side bar.
cd /d "%~dp0"
set "PYW="
for /f "delims=" %%P in ('where pythonw 2^>nul') do if not defined PYW set "PYW=%%P"
if not defined PYW if exist "C:\Python313\pythonw.exe" set "PYW=C:\Python313\pythonw.exe"
if not defined PYW (
  echo Python was not found. Install Python 3.11+ or fix the path in this file.
  pause
  exit /b 1
)
if not exist "state\app" mkdir "state\app"
if exist "state\app\APP_OFF" del "state\app\APP_OFF"
start "" "%PYW%" -m apex.app --open
