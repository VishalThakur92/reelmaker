@echo off
title Reelmaker Studio
rem Opens the Studio on its Projects page (or the project you open there).
rem Close this window to stop the Studio.
cd /d "%~dp0"
python -m reelmaker.studio serve %*
pause
