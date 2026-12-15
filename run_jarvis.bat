@echo off
rem Launch JARVIS (HUD + voice). Use run_jarvis_debug.bat to see the console log.
cd /d "%~dp0"
set PYTHONNOUSERSITE=1
start "" "%~dp0.venv\Scripts\pythonw.exe" "%~dp0main.py"
