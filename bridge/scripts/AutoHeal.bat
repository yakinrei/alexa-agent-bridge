@echo off
title Alexa Agent Bridge - AutoHeal Watchdog
REM Launches watchdog.ps1 hidden in the background so no windows flash or stay on the taskbar.
REM Use Stop.bat to shut down watchdog, server.py, and cloudflared cleanly.
set "AAB_WD=%~dp0watchdog.ps1"
powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -Command "$q=[char]34; Start-Process -FilePath 'powershell.exe' -ArgumentList @('-NoProfile','-ExecutionPolicy','Bypass','-WindowStyle','Hidden','-File',($q+$env:AAB_WD+$q)) -WindowStyle Hidden"
exit /b 0
