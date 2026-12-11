@echo off
setlocal
chcp 65001 >nul
rem Launch the game as an LSL *subscriber*.
rem   Use this when the vendor software owns the amplifier and publishes a stream.
rem   Optional 1st argument = stream name. Without it, the first type=EEG stream is used.
rem   Find the name first: double-click 查找LSL流.bat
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
echo   focus-monopoly  (LSL subscriber)  --^>  http://127.0.0.1:8777
echo   Keep the publisher (vendor software) running.
echo   Close this window to stop the server.
echo ==========================================================
echo.

if "%~1"=="" (
  echo   Stream: first type=EEG stream on the network
  "%PY%" run.py --mode lsl
) else (
  echo   Stream: %~1
  "%PY%" run.py --mode lsl --lsl-name "%~1"
)

echo.
echo [server exited] code=%ERRORLEVEL%
pause
