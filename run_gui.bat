@echo off
setlocal
cd /d "%~dp0"

REM Prefer the private environment setup.bat creates; fall back to the Python
REM on PATH when it already has the scraper's packages (e.g. after a Windows
REM reinstall, before setup.bat has been run again).
set "PY="
if exist ".venv\Scripts\python.exe" set "PY=.venv\Scripts\python.exe"
if not defined PY (
  python -c "import playwright, openpyxl" >nul 2>nul && set "PY=python"
)
if not defined PY (
  echo [ERROR] The program is not set up yet.
  echo Please double-click  setup.bat  first ^(only needed once^).
  echo.
  pause
  exit /b 1
)

"%PY%" -m web_crawler.gui
if errorlevel 1 (
  echo.
  echo The program closed with an error. Take a screenshot of the messages
  echo above and send it for support.
  pause
)
