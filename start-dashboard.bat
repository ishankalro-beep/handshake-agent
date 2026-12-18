@echo off
REM Double-click to start the dashboard, then open http://localhost:8000
REM Close this window to stop it.
cd /d "%~dp0"
start "" http://localhost:8000
.venv\Scripts\uvicorn.exe dashboard.app:app --host 127.0.0.1 --port 8000
