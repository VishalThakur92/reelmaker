@echo off
title Reelmaker Studio
rem Starts the latest Studio (launcher\studio_launcher.ps1): updates this checkout, restarts an
rem out-of-date Studio that is idle, and opens the most recent project (or the one passed).
rem The taskbar/Start-menu shortcut does the same: launcher\install_shortcut.ps1 makes it.
rem Close the Studio's window to stop the Studio.
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0launcher\studio_launcher.ps1" %*
