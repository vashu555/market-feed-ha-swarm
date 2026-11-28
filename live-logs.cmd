@echo off
rem ============================================================================
rem  One click: live logs of the whole lab in one window, from all 3 machines.
rem  Extra options pass through, e.g.:  live-logs.cmd --since 10m guard tunnel
rem  Ctrl+C stops it. Needs Git for Windows (Git Bash) and scripts\.env.
rem ============================================================================
set "BASH=%ProgramW6432%\Git\bin\bash.exe"
if not exist "%BASH%" set "BASH=%ProgramFiles%\Git\bin\bash.exe"
if not exist "%BASH%" (
  echo Git Bash was not found. Install Git for Windows, or run scripts/live-logs.sh from WSL.
  pause
  exit /b 1
)
if not exist "%~dp0scripts\.env" (
  echo Missing scripts\.env - copy scripts\env.example to scripts\.env and fill in the SSH keys and IPs.
  pause
  exit /b 1
)
title Market lab - live logs
"%BASH%" "%~dp0scripts\live-logs.sh" %*
pause
