@echo off
title Finanza Digital Banking — Local Server Launcher
cd /d "%~dp0"

echo ============================================================
echo   FINANZA DIGITAL BANKING PLATFORM — LOCAL LAUNCHER
echo ============================================================

where python >nul 2>nul
if %ERRORLEVEL% NEQ 0 (
    echo [ERROR] Python 3.11+ is not installed or not in your PATH.
    echo Please install Python from https://www.python.org/downloads/
    pause
    exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
    echo [*] Creating local Python virtual environment (.venv)...
    python -m venv .venv
)

echo [*] Installing / verifying dependencies from requirements.txt...
.venv\Scripts\python.exe -m pip install --upgrade pip --quiet
.venv\Scripts\python.exe -m pip install -r requirements.txt

set USE_LOCAL_DB=true
set ENVIRONMENT=development

echo [*] Opening http://127.0.0.1:8000/signin in your default browser in 4 seconds...
start "" cmd /c "timeout /t 4 /nobreak >nul && start http://127.0.0.1:8000/signin"

echo [*] Starting Finanza FastAPI Server on http://127.0.0.1:8000 ...
.venv\Scripts\python.exe -m uvicorn main:app --host 127.0.0.1 --port 8000 --reload
pause
