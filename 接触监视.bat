@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0BCIhomework\focus-monopoly"
if errorlevel 1 (
  echo [ERROR] cannot find focus-monopoly directory.
  pause
  exit /b 1
)

set PYTHONIOENCODING=utf-8
set PYTHONUTF8=1
set PY=C:\Users\ROG\.workbuddy\binaries\python\envs\bci\Scripts\python.exe

if not exist "%PY%" (
  echo [ERROR] python not found at:
  echo   %PY%
  pause
  exit /b 1
)

echo ==========================================================
echo   Live contact monitor   -   Ctrl+C to stop
echo ==========================================================
echo.

"%PY%" -m backend.tools.calibrate_live watch
set RC=%ERRORLEVEL%

echo.
echo ==========================================================
if "%RC%"=="0" (
  echo   Monitor stopped.
  echo   Good / fair channels can be used for recording right away.
) else (
  echo   Monitor exited with code %RC%.
  echo   Read the reason printed above, fix it, then run again.
)
echo ==========================================================
pause
