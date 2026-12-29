@echo off
cd /d "%~dp0"
set PYTHONUTF8=1
title Ollama
.venv\Scripts\asoul-cut.exe ollama
if errorlevel 1 pause
