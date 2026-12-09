@echo off
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    echo .venv not found. Please run setup first.
    pause
    exit /b 1
)
".venv\Scripts\python.exe" manage_db.py ui
pause
