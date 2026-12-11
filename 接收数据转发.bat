@echo off
setlocal
chcp 65001 >nul
rem Listen to the vendor software's "data forwarding" port and report link quality.
rem   Vendor software: main window - Data forwarding - IP 127.0.0.1 - port 20000..30000
rem   This window must be open BEFORE the vendor software starts forwarding
rem   (or click the forward switch again so it reconnects).
rem Usage:
rem   接收数据转发.bat             listen 20000, sample 8 s, print a report
rem   接收数据转发.bat 23456       listen 23456
rem   接收数据转发.bat 23456 watch  keep refreshing contact quality, Ctrl+C to stop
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

set PORT=%~1
if "%PORT%"=="" set PORT=20000

echo ==========================================================
echo   Listen to data forwarding  --^>  127.0.0.1:%PORT%
echo   In the vendor software: Data forwarding, IP 127.0.0.1, port %PORT%
echo   Start forwarding AFTER this window is up.
echo ==========================================================
echo.

if /i "%~2"=="watch" goto do_watch
"%PY%" -m backend.tools.probe_forward --port %PORT%
set RC=%ERRORLEVEL%
goto after

:do_watch
"%PY%" -m backend.tools.probe_forward --port %PORT% --watch --seconds 0
set RC=%ERRORLEVEL%

:after
echo.
echo ==========================================================
rem Do NOT put parentheses inside echo text within an if-block:
rem cmd closes the block at the first ")", the rest becomes a broken command.
if not "%RC%"=="0" goto fwd_fail
echo   Done. If frames / rate / checksum are all OK, start the game with
echo   转发模式启动.bat %PORT%
goto fwd_end
:fwd_fail
echo   Failed with exit code %RC%.
echo   Read the hints printed above. Usual causes:
echo     - vendor software not forwarding, or forwarding to another port
echo     - acquisition not started in the vendor software
echo     - port already taken by a previous receiver window
:fwd_end
echo ==========================================================
pause
