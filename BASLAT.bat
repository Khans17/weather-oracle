@echo off
cd /d "%~dp0"
curl -s -m 1 http://127.0.0.1:8792/api/ping >nul 2>&1
if errorlevel 1 (
  start "" /min "pythonw.exe" "%~dp0hava_server.py"
  timeout /t 3 /nobreak >nul
)
start "" "http://localhost:8792/"
