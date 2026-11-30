@echo off
setlocal
cd /d "%~dp0"
REM Publishes a new GoPro Agent release through GitHub Actions.
REM   publish.bat                -> next patch version
REM   publish.bat 2.4.0          -> this version
REM   publish.bat 2.4.0-beta.1   -> a beta
REM   publish.bat --dry-run      -> check only, change nothing
REM See docs\RELEASING.md.

set "PY="
if exist ".venv-build\Scripts\python.exe" set "PY=.venv-build\Scripts\python.exe"
if not defined PY if exist ".venv\Scripts\python.exe" set "PY=.venv\Scripts\python.exe"
if not defined PY set "PY=python"

"%PY%" tools\tag_release.py %*
set "RC=%ERRORLEVEL%"
pause
exit /b %RC%
