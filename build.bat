@echo off
setlocal
cd /d "%~dp0"

REM Builds the ONE file to send people: dist\GoProAgent-Setup-<version>.exe
REM (Windows 10 and 11, 64-bit). Double-clicking it installs and starts the agent.
REM
REM Usage:  build.bat          -> normal build
REM         build.bat debug    -> keeps console windows, for troubleshooting
REM
REM No build needed at all?  run.bat starts the agent straight from source.

set "CHECK=import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)"
set "VENV=.venv-build"

if exist "%VENV%\Scripts\python.exe" (
  "%VENV%\Scripts\python.exe" -c "%CHECK%" >nul 2>&1 && goto :have_venv
  rmdir /s /q "%VENV%"
)
set "PY="
py -3 -c "%CHECK%" >nul 2>&1 && set "PY=py -3"
if not defined PY python -c "%CHECK%" >nul 2>&1 && set "PY=python"
if not defined PY (
  echo ERROR: Python 3.9 or newer was not found. Install it from https://www.python.org/downloads/
  goto :fail
)
echo Creating %VENV% ...
%PY% -m venv %VENV%
if errorlevel 1 goto :fail

:have_venv
set "PY=%VENV%\Scripts\python.exe"
echo Using Python: %PY%

set "OPTS="
if /i "%~1"=="debug" set "OPTS=--debug"

"%PY%" -m pip install --disable-pip-version-check --upgrade pip pyinstaller
if errorlevel 1 goto :fail
"%PY%" -m pip install --disable-pip-version-check -r requirements.txt "pillow>=10"
if errorlevel 1 goto :fail

REM Stop a running copy of a previous build so its files aren't locked.
taskkill /F /IM GoProAgent.exe >nul 2>&1

REM Builds the app, bundles ffmpeg (downloads a small static build if you
REM didn't put ffmpeg.exe next to this script) and packs it all into ONE file.
"%PY%" build_dist.py %OPTS%
if errorlevel 1 goto :fail

echo.
echo Done. Send people the single file in dist\  (GoProAgent-Setup-*.exe)
if /i not "%~2"=="nopause" pause
exit /b 0

:fail
echo.
echo BUILD FAILED - see the messages above.
if /i not "%~2"=="nopause" pause
exit /b 1
