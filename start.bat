@echo off
setlocal EnableExtensions
title Grok Build Auth - Web GUI
cd /d "%~dp0"

echo.
echo  ========================================
echo   Grok Build Auth  -  One-Click Start
echo  ========================================
echo.

REM Prefer Python 3.12 (curl_cffi may fail on 3.13 alpha)
set "PY_CMD="
where py >nul 2>&1
if %ERRORLEVEL%==0 (
  py -3.12 -c "import sys" >nul 2>&1
  if %ERRORLEVEL%==0 set "PY_CMD=py -3.12"
)
if not defined PY_CMD (
  where python >nul 2>&1
  if %ERRORLEVEL%==0 set "PY_CMD=python"
)
if not defined PY_CMD (
  echo [ERROR] Python not found. Install Python 3.12+
  pause
  exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
  echo [1/4] Creating venv .venv ...
  %PY_CMD% -m venv .venv
  if errorlevel 1 (
    echo [ERROR] Failed to create venv
    pause
    exit /b 1
  )
) else (
  echo [1/4] venv OK
)

set "VENV_PY=%~dp0.venv\Scripts\python.exe"
set "VENV_PIP=%~dp0.venv\Scripts\pip.exe"

echo [2/4] Checking dependencies ...
"%VENV_PY%" -c "import flask, curl_cffi, dotenv, requests" >nul 2>&1
if errorlevel 1 (
  echo       Installing requirements ...
  "%VENV_PIP%" install -r requirements.txt
  if errorlevel 1 (
    echo [ERROR] pip install failed
    pause
    exit /b 1
  )
) else (
  echo       deps OK
)

if not exist ".env" (
  echo [3/4] Creating .env from .env.example ...
  if exist ".env.example" (
    copy /Y ".env.example" ".env" >nul
  ) else (
    type nul > ".env"
  )
  echo       Edit keys in Web UI later
) else (
  echo [3/4] .env OK
)

if not defined WEB_GUI_HOST set "WEB_GUI_HOST=127.0.0.1"
if not defined WEB_GUI_PORT set "WEB_GUI_PORT=8787"
set "URL=http://%WEB_GUI_HOST%:%WEB_GUI_PORT%"

netstat -ano 2>nul | findstr ":%WEB_GUI_PORT% " | findstr "LISTENING" >nul 2>&1
if %ERRORLEVEL%==0 (
  echo.
  echo [INFO] Port %WEB_GUI_PORT% already in use. Opening browser...
  start "" "%URL%"
  echo       If page fails, run stop.bat then start.bat again.
  echo.
  pause
  exit /b 0
)

echo [4/4] Starting Web GUI ...
echo.
echo  --------------------------------------
echo   Open: %URL%
echo   Close this window to stop the server
echo  --------------------------------------
echo.

REM Open browser after short delay (avoid broken nested start quotes)
start /b "" powershell -NoProfile -WindowStyle Hidden -Command "Start-Sleep -Seconds 2; Start-Process '%URL%'"

"%VENV_PY%" web_gui.py
set "EC=%ERRORLEVEL%"

echo.
if not "%EC%"=="0" (
  echo [ERROR] Server exited with code %EC%
) else (
  echo Server stopped.
)
pause
exit /b %EC%
