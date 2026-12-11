@echo off
setlocal
rem Launch focus-monopoly with the isolated bci venv.
rem Double-click this file. Close the window to stop the server.

cd /d "%~dp0BCIhomework\focus-monopoly"
if errorlevel 1 (
  echo [ERROR] cannot enter focus-monopoly directory
  pause
  exit /b 1
)

set PYTHONIOENCODING=utf-8
set PYTHONUTF8=1
set PY=C:\Users\ROG\.workbuddy\binaries\python\envs\bci\Scripts\python.exe

echo ==========================================================
echo   focus-monopoly  --^>  http://127.0.0.1:8777
echo   Close this window to stop the server.
echo ==========================================================
echo.

"%PY%" run.py
echo.
echo [server exited] code=%ERRORLEVEL%
pause
