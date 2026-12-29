@echo off
cd /d "%~dp0"
set PYTHONUTF8=1
where py >nul 2>nul
if errorlevel 1 goto nopy
py -3.12 --version >nul 2>nul
if errorlevel 1 goto nopy
if not exist .venv py -3.12 -m venv .venv
.venv\Scripts\python -m pip install -U pip
.venv\Scripts\python -m pip install -e .
if errorlevel 1 goto failed
if not exist config.toml copy /y config.example.toml config.toml >nul
if not exist secrets.toml copy /y secrets.example.toml secrets.toml >nul
where ffmpeg >nul 2>nul
if errorlevel 1 winget install --id Gyan.FFmpeg -e --accept-source-agreements --accept-package-agreements
.venv\Scripts\asoul-cut modules
echo.
echo Done. Fill in the API keys on the settings page: double-click start_live.cmd
pause
exit /b 0
:nopy
echo Python 3.12 not found. Install it from https://www.python.org/downloads/ and run this again.
pause
exit /b 1
:failed
echo pip install failed. Check the network and run this again.
pause
exit /b 1
