@echo off
cd /d "%~dp0"
set PYTHONUTF8=1
title asoul-cut watch
.venv\Scripts\asoul-cut.exe watch
if errorlevel 1 pause
