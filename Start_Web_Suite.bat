@echo off
cd /d "%~dp0"
echo ======================================================
echo Starting HostPilot (Local Server)
echo URL: http://127.0.0.1:5005
echo ======================================================
".\venv\Scripts\python.exe" web_app.py
pause
