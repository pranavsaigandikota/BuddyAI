@echo off
rem Launch the Buddy app window (starts JARVIS and Ollama if they aren't running).
cd /d "%~dp0"
set PYTHONNOUSERSITE=1
start "" "%~dp0.venv\Scripts\pythonw.exe" "%~dp0main.py" --workspace
