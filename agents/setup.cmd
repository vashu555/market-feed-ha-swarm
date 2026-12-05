@echo off
rem ============================================================================
rem  One-time setup for the lab agents: a private Python environment (.venv) with ADK installed.
rem    setup.cmd                          ADK from D:\Downloads\rem-ai-adk\rem-ai-adk.zip
rem    setup.cmd "C:\path\to\rem-ai-adk.zip"   or a folder that holds pyproject.toml
rem  Needs Python 3.12 or newer.
rem ============================================================================
setlocal
cd /d "%~dp0"
set "SRC=%~1"
if "%SRC%"=="" set "SRC=D:\Downloads\rem-ai-adk\rem-ai-adk.zip"
if not exist "%SRC%" ( echo ADK not found at %SRC% & exit /b 1 )

if not exist ".venv\Scripts\python.exe" (
  py -3.13 -m venv .venv 2>nul || py -3.12 -m venv .venv 2>nul || python -m venv .venv || ( echo Could not create .venv & exit /b 1 )
)
set "PY=.venv\Scripts\python.exe"
"%PY%" -c "import sys; sys.exit(0 if sys.version_info >= (3,12) else 1)" || ( echo ADK needs Python 3.12 or newer. & exit /b 1 )

set "PKG=%SRC%"
if /i "%SRC:~-4%"==".zip" (
  if exist ".venv\adk-src" rmdir /s /q ".venv\adk-src"
  "%PY%" -m zipfile -e "%SRC%" ".venv\adk-src" || exit /b 1
  set "PKG=.venv\adk-src\rem-ai-adk"
)
"%PY%" -m pip install --upgrade pip >nul
"%PY%" -m pip install "%PKG%" || ( echo Installing ADK failed. & exit /b 1 )
echo.
echo Done. Next: watch.cmd (alerts), or ask.cmd "how is the lab?" once a model key is set.
