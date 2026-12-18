@echo off
REM Started by Windows Task Scheduler (task "HandshakeAgent"). You can also double-click it.
REM Each run's output is saved in logs\run-YYYY-MM-DD.log
cd /d "%~dp0"
for /f %%d in ('powershell -NoProfile -Command "Get-Date -Format yyyy-MM-dd"') do set TODAY=%%d
set PYTHONIOENCODING=utf-8
echo ===== %DATE% %TIME% ===== >> logs\run-%TODAY%.log
.venv\Scripts\python.exe -u -m agent.run %* >> logs\run-%TODAY%.log 2>&1
