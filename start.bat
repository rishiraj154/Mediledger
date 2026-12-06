@echo off
setlocal
cd /d "%~dp0"
title MediLedger IoT Launcher

where powershell >nul 2>&1
if errorlevel 1 (
    echo [ERROR] PowerShell is required to run this launcher.
    pause
    exit /b 1
)

powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0start.ps1" %*
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" (
    echo.
    echo MediLedger IoT launcher exited with code %RC%.
    pause
)
exit /b %RC%
