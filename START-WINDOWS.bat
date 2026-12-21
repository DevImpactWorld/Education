@echo off
setlocal
cd /d "%~dp0"
where py >nul 2>nul
if errorlevel 1 (
  echo Python 3 is required. Install Python 3.10 or newer from python.org and enable the py launcher.
  pause
  exit /b 1
)
py -3 -c "import sys; raise SystemExit(0 if sys.version_info >= (3,10) else 1)"
if errorlevel 1 (
  echo Education requires Python 3.10 or newer.
  pause
  exit /b 1
)
start "Education Local Server" /min py -3 local_server.py
timeout /t 2 /nobreak >nul
start "" http://127.0.0.1:8765
endlocal
