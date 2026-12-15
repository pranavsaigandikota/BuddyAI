@echo off
cd /d "%~dp0"
set PYTHONNOUSERSITE=1
"%~dp0.venv\Scripts\python.exe" "%~dp0main.py"
pause
