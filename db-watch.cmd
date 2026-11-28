@echo off
rem ============================================================================
rem  One click: the trades databases on the cloud VMs, live, in three windows:
rem    top-left = PRIMARY    top-right = REPLICA    bottom = delay per trade
rem  Read-only. Click it again to refresh the layout (e.g. after a failover).
rem  One window only:  db-watch.cmd primary | replica | delay
rem  Needs Git for Windows (Git Bash) and scripts\.env.
rem ============================================================================
set "BASH=%ProgramW6432%\Git\bin\bash.exe"
if not exist "%BASH%" set "BASH=%ProgramFiles%\Git\bin\bash.exe"
if not exist "%BASH%" (
  echo Git Bash was not found. Install Git for Windows, or run scripts/db-watch.sh from WSL.
  pause
  exit /b 1
)
if not exist "%~dp0scripts\.env" (
  echo Missing scripts\.env - copy scripts\env.example to scripts\.env and fill in the SSH keys and IPs.
  pause
  exit /b 1
)
if "%~1"=="" (
  powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\db-watch.ps1" -Cmd "%~f0"
  exit /b 0
)
title DB watch - %1
"%BASH%" "%~dp0scripts\db-watch.sh" %1
pause
