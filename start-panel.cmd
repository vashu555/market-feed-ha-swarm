@echo off
rem ============================================================================
rem  One click: opens the WEB control panel in your browser
rem    - live cards for the Mumbai VM, Hyderabad VM and micro VM
rem    - the same break-and-repair buttons as the PowerShell control panel
rem  Runs only on this PC (http://127.0.0.1:8765, or the next free port).
rem  Needs Python 3 and scripts\.env filled in. Close this window to stop it.
rem ============================================================================
title MARKET LAB WEB PANEL (close to stop)
if not exist "%~dp0scripts\.env" (
  echo Missing scripts\.env - copy scripts\env.example to scripts\.env and fill in the SSH keys and IPs.
  pause
  exit /b 1
)
set "PY=python"
where python >nul 2>&1 || set "PY=py -3"
%PY% "%~dp0scripts\demo\web\panel.py"
pause
