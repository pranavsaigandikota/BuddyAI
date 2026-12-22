@echo off
title Buddy AI Installer
echo.
echo   Buddy AI — One-Click Windows Setup
echo   ===================================
echo   This will install Ollama, Python 3.11, Buddy's dependencies,
echo   create a Desktop shortcut, and launch Buddy.
echo.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\install_buddy.ps1"
if errorlevel 1 (
    echo.
    echo   Setup hit an error. See the message above.
    pause
    exit /b 1
)
exit /b 0
