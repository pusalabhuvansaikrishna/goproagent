@echo off
setlocal
cd /d "%~dp0"

REM Makes ALL the files to share (Windows .exe + Ubuntu .deb) in release\<version>\
REM
REM   release.bat            next version (2.2.0 -> 2.2.1)   <- usual case, just double-click
REM   release.bat 2.3.0      this exact version
REM   release.bat same       rebuild the current version
REM   options: --windows-only  --linux-only  --skip-tests  --no-open
REM
REM Needs: Python 3.9+ and Docker Desktop (started automatically). See release.py.

set "PY="
py -3 -c "import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)" >nul 2>&1 && set "PY=py -3"
if not defined PY python -c "import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)" >nul 2>&1 && set "PY=python"
if not defined PY (
  echo ERROR: Python 3.9 or newer was not found. Install it from https://www.python.org/downloads/
  pause
  exit /b 1
)

%PY% release.py %*
set "RC=%ERRORLEVEL%"
echo.
if "%RC%"=="0" (echo Release finished.) else (echo Release FAILED - see the messages above.)
pause
exit /b %RC%
