@echo off
REM Start the GoPro agent from source on Windows -- no build needed.
REM
REM   run.bat               window
REM   run.bat --headless    console only
REM
REM First run creates .venv and installs the (small) dependencies; later runs
REM start straight away. Works with any Python 3.9 or newer.
setlocal
cd /d "%~dp0"

set "CHECK=import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)"

REM Existing .venv usable? (A .venv copied from Linux/another PC is not.)
if exist ".venv\Scripts\python.exe" (
  ".venv\Scripts\python.exe" -c "%CHECK%" >nul 2>&1 && goto :deps
  echo Existing .venv is not usable on this PC -- recreating it.
  rmdir /s /q ".venv"
)

REM Find a real Python 3.9+. "python" can be the Microsoft Store stub, which
REM only opens the Store, so every candidate is test-run first.
set "PY="
py -3 -c "%CHECK%" >nul 2>&1 && set "PY=py -3"
if not defined PY python -c "%CHECK%" >nul 2>&1 && set "PY=python"
if not defined PY python3 -c "%CHECK%" >nul 2>&1 && set "PY=python3"
if not defined PY (
  echo.
  echo ERROR: Python 3.9 or newer was not found.
  echo   Install it from https://www.python.org/downloads/  and tick
  echo   "Add python.exe to PATH" during setup. Then run this file again.
  echo   ^(Or: winget install Python.Python.3.12^)
  pause
  exit /b 1
)

echo Creating .venv ...
%PY% -m venv .venv
if errorlevel 1 (
  echo ERROR: could not create .venv with %PY%.
  pause
  exit /b 1
)
if exist ".venv\.deps-installed" del ".venv\.deps-installed"

:deps
set "VPY=.venv\Scripts\python.exe"
REM Reinstall dependencies only when requirements.txt changed.
set "NEED=1"
if exist ".venv\.deps-installed" (
  for /f %%i in ('powershell -NoProfile -Command "if ((Get-Item requirements.txt).LastWriteTime -gt (Get-Item .venv\.deps-installed).LastWriteTime) {1} else {0}"') do set "NEED=%%i"
)
if "%NEED%"=="1" (
  echo Installing dependencies ...
  "%VPY%" -m pip install --disable-pip-version-check -q --upgrade pip
  "%VPY%" -m pip install --disable-pip-version-check -q -r requirements.txt
  if errorlevel 1 (
    echo ERROR: installing dependencies failed - see the messages above.
    echo Check the internet connection / proxy, then run this file again.
    pause
    exit /b 1
  )
  "%VPY%" -m pip install --disable-pip-version-check -q "pillow>=10"
  if errorlevel 1 echo NOTE: Pillow could not be installed - only the "Test camera" window needs it.
  type nul > ".venv\.deps-installed"
)

where ffmpeg >nul 2>&1
if errorlevel 1 if not exist "ffmpeg.exe" if not exist "ffmpeg\bin\ffmpeg.exe" if not defined FFMPEG_PATH (
  echo NOTE: ffmpeg not found - recording works, but live preview and the browser-friendly
  echo       copies need it:  winget install Gyan.FFmpeg   ^(then reopen this window^)
)

"%VPY%" launcher.py %*
if errorlevel 1 pause
