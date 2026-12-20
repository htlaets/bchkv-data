@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0app"
if not exist ".venv\Scripts\python.exe" (
  echo [1/4] Create virtual environment...
  py -3 -m venv .venv
  if errorlevel 1 python -m venv .venv
  if errorlevel 1 (
    echo ERROR: Python missing or virtual environment could not be created.
    pause
    exit /b 1
  )
)
echo [2/4] Install base dependencies...
".venv\Scripts\python.exe" -m pip install -r requirements_minimal.txt
if errorlevel 1 (
  echo ERROR: Failed to install base dependencies.
  pause
  exit /b 1
)
echo [3/4] Try optional formats and PostgreSQL connection...
".venv\Scripts\python.exe" -m pip install -r requirements_optional.txt
if errorlevel 1 echo Optional packages unavailable: CSV/XLSX/JSON/SQLite will still work.
echo [4/4] Start BCHKV_DATA on http://127.0.0.1:8765
echo To stop, press Ctrl+C.
".venv\Scripts\python.exe" app.py
pause
