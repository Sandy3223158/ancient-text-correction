@echo off
title Guji Text Correction System
cd /d "%~dp0"

echo ==========================================
echo   Guji Text Correction System  Launcher
echo ==========================================
echo.

REM If a ready environment already exists, use it directly (no Python needed)
if exist ".venv\Scripts\python.exe" goto start

REM Otherwise, set up from scratch (requires Python)
where python >nul 2>nul
if %errorlevel% neq 0 goto nopython

echo [Setup] Creating environment (first run)...
python -m venv .venv
if errorlevel 1 goto failvenv

echo [Setup] Installing dependencies (needs internet)...
".venv\Scripts\python.exe" -m pip install --quiet -r requirements.txt
if errorlevel 1 goto failpip

:start
REM Free port 5000 if a previous server is still running
for /f "tokens=5" %%p in ('netstat -ano ^| findstr ":5000" ^| findstr "LISTENING"') do (
    taskkill /F /PID %%p >nul 2>nul
)

REM Config check
if not exist "config.json" (
    echo [Note] config.json not found - OCR disabled.
    echo        Copy config.example.json to config.json and fill in Baidu keys.
    echo.
)

echo Starting server... browser will open http://127.0.0.1:5000
start /b cmd /c "timeout /t 3 /nobreak >nul & start "" http://127.0.0.1:5000"
".venv\Scripts\python.exe" server.py
goto end

:nopython
echo.
echo [Error] Python not found. Please install Python 3.10 or newer:
echo   https://www.python.org/downloads/
echo   (During install, tick "Add Python to PATH")
echo.
pause
goto end

:failvenv
echo [Error] Failed to create environment.
pause
goto end

:failpip
echo [Error] Failed to install dependencies. Check your network and retry.
pause
goto end

:end
echo.
echo Server stopped. You can close this window.
pause
