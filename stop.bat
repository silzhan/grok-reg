@echo off
setlocal EnableExtensions
title Grok Build Auth - Stop
cd /d "%~dp0"

if not defined WEB_GUI_PORT set "WEB_GUI_PORT=8787"

echo.
echo  Stopping Web GUI on port %WEB_GUI_PORT% ...
echo.

set "FOUND=0"
for /f "tokens=5" %%P in ('netstat -ano 2^>nul ^| findstr ":%WEB_GUI_PORT% " ^| findstr "LISTENING"') do (
  set "FOUND=1"
  echo  Kill PID=%%P
  taskkill /PID %%P /F >nul 2>&1
)

if "%FOUND%"=="0" (
  echo  No process listening on %WEB_GUI_PORT%
) else (
  echo  Done.
)

echo.
pause
