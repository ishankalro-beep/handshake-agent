@echo off
REM Started by Windows Task Scheduler (task "HandshakeSend") at 9:00 AM on weekdays.
REM Sends ONLY the recruiter emails you approved on the dashboard. Output: logs\send-YYYY-MM-DD.log
cd /d "%~dp0"
for /f %%d in ('powershell -NoProfile -Command "Get-Date -Format yyyy-MM-dd"') do set TODAY=%%d
set PYTHONIOENCODING=utf-8
echo ===== %DATE% %TIME% ===== >> logs\send-%TODAY%.log
.venv\Scripts\python.exe -u -m agent.send %* >> logs\send-%TODAY%.log 2>&1
