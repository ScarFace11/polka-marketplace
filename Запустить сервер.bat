@echo off
cd /d "%~dp0"
where pythonw >nul 2>nul
if errorlevel 1 (
  start "" /min cmd /c "python -m flask --app app run --port 5000 --no-reload"
) else (
  start "" pythonw -m flask --app app run --port 5000 --no-reload
)
ping -n 3 127.0.0.1 >nul
start "" "http://127.0.0.1:5000"
