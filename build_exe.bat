@echo off
setlocal
cd /d "%~dp0"

REM ============================================================
REM   build_exe.bat - build dist\TPS-Scraper.exe for the client
REM ============================================================

if not exist ".venv\Scripts\python.exe" (
  echo [ERROR] The environment is not set up yet. Run setup.bat first.
  pause
  exit /b 1
)

echo Installing build dependencies (PyInstaller)...
".venv\Scripts\python.exe" -m pip install -r requirements-dev.txt
if errorlevel 1 (
  echo [ERROR] Could not install build dependencies. & pause & exit /b 1
)

echo.
echo Building TPS-Scraper.exe ...
".venv\Scripts\python.exe" -m PyInstaller --noconfirm --clean tps_scraper.spec
if errorlevel 1 (
  echo [ERROR] Build failed. & pause & exit /b 1
)

echo.
echo ============================================================
echo   Done.  The app is at:  dist\TPS-Scraper.exe
echo.
echo   Give the client BOTH the .exe and a copy of input.csv in the
echo   same folder. On first launch they must install the NopeCHA
echo   extension and log in once (the .chrome-profile folder is
echo   created next to the .exe).
echo ============================================================
pause
