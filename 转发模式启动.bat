@echo off
setlocal
chcp 65001 >nul
rem Launch the game as a *listener* on the vendor software's data-forwarding port.
rem   Vendor software keeps the amplifier and pushes raw frames to 127.0.0.1:PORT.
rem   We never touch the device, so no state-machine conflict.
rem Usage:
rem   转发模式启动.bat             listen 20000
rem   转发模式启动.bat 23456       listen 23456
rem   转发模式启动.bat 23456 udp   force UDP only (default: TCP and UDP together)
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
set PROTO=%~2
if "%PROTO%"=="" set PROTO=auto

echo ==========================================================
echo   focus-monopoly  (data forwarding listener)  --^>  http://127.0.0.1:8777
echo   Listening on 127.0.0.1:%PORT%  proto=%PROTO%
echo   Keep the vendor software running and forwarding to this port.
echo   Close this window to stop the server.
echo ==========================================================
echo.

"%PY%" run.py --mode forward --fwd-port %PORT% --fwd-proto %PROTO%

echo.
echo [server exited] code=%ERRORLEVEL%
pause
