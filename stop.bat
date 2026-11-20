@echo off
rem Stop only the backend / vite processes that belong to this project.
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0start.ps1" stop %*
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" (
  echo.
  echo [stop] FAILED, exit code %RC%. Read the messages above.
  pause
) else (
  echo.
  echo [stop] done. This window closes in 4 seconds.
  timeout /t 4 /nobreak >nul 2>&1
)
exit /b %RC%
