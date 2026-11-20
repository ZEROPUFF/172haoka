@echo off
rem One-click launcher. Double-click = production mode (backend on 8123 serves frontend/dist).
rem   start.bat dev      backend + Vite dev server on 5173
rem   start.bat status   show what is running (read only)
rem   start.bat stop     stop backend/vite started by this script
rem   start.bat rebuild  rebuild frontend/dist
rem This script never starts xhs_bot.py.
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0start.ps1" %*
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" (
  echo.
  echo [start] FAILED, exit code %RC%. Read the messages above.
  pause
) else (
  echo.
  echo [start] done. This window closes in 4 seconds.
  timeout /t 4 /nobreak >nul 2>&1
)
exit /b %RC%
