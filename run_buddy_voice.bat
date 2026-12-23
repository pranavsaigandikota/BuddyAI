@echo off
rem Launch Buddy with the small panel and voice. For the full app window use run_buddy.bat.
cd /d "%~dp0"
set PYTHONNOUSERSITE=1
start "" "%~dp0.venv\Scripts\pythonw.exe" "%~dp0main.py"
