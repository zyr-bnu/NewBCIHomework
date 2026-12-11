@echo off
setlocal
cd /d "%~dp0BCIhomework\focus-monopoly"
if errorlevel 1 (
  echo [ERROR] cannot find focus-monopoly directory.
  pause
  exit /b 1
)

set PYTHONIOENCODING=utf-8
set PYTHONUTF8=1
set PY=C:\Users\ROG\.workbuddy\binaries\python\envs\bci\Scripts\python.exe

rem UTF-8 console so the Chinese printed by Python renders correctly.
chcp 65001 >nul

echo ==========================================================
echo   Device check  -  read only, about 3 seconds
echo ==========================================================
echo.

"%PY%" -m backend.tools.calibrate_live watch --once
set RC=%ERRORLEVEL%

echo.
echo ==========================================================
if "%RC%"=="0" (
  echo [PASS] see the hint above
) else (
  echo [FAIL] fix what is printed above, then rerun this file
)
echo ==========================================================
echo.
pause
