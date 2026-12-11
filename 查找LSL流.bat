@echo off
setlocal
chcp 65001 >nul
rem List the LSL streams currently published on this machine / network.
rem Needed when the vendor software holds the amplifier and we only subscribe.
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
echo   Scan for LSL streams  (waits about 5 seconds)
echo ==========================================================
echo.

"%PY%" -m backend.tools.probe_lsl --timeout 5
set RC=%ERRORLEVEL%

echo.
echo ==========================================================
rem Do NOT put parentheses inside echo text within an if-block:
rem cmd closes the block at the first ")", the rest becomes a broken command.
if not "%RC%"=="0" goto lsl_fail
echo   Done. Copy the stream name into the launcher.
goto lsl_end
:lsl_fail
echo   No stream found. Exit code %RC%.
echo   Read the hints printed above, fix that, then run again.
:lsl_end
echo ==========================================================
pause
