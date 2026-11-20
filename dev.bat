@echo off
rem Backend (8123) + Vite dev server (5173), proxies /api to the backend.
rem Add "lan" to expose Vite on the local network: dev.bat lan
if /i "%~1"=="lan" (
  powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0start.ps1" dev -Lan
) else (
  powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0start.ps1" dev %*
)
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" (
  echo.
  echo [dev] FAILED, exit code %RC%. Read the messages above.
  pause
) else (
  echo.
  echo [dev] done. This window closes in 4 seconds.
  timeout /t 4 /nobreak >nul 2>&1
)
exit /b %RC%
