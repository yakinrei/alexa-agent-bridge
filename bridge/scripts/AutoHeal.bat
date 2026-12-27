@echo off
title Alexa Agent Bridge - AutoHeal Watchdog
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0watchdog.ps1"
echo.
pause
