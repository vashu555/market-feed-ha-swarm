@echo off
title MARKET LAB WATCHER (close to stop)
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" ( echo Run setup.cmd first. & pause & exit /b 1 )
".venv\Scripts\python.exe" watch.py %*
pause
