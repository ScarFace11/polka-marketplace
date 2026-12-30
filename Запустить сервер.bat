@echo off
chcp 65001 >nul
cd /d "%~dp0"
set "PORT=5000"

set "PY="
set "PYW="
where python >nul 2>nul && python -c "import sys" >nul 2>nul && set "PY=python"
if defined PY (
  where pythonw >nul 2>nul && set "PYW=pythonw"
) else (
  where py >nul 2>nul && py -3 -c "import sys" >nul 2>nul && set "PY=py -3"
  where pyw >nul 2>nul && set "PYW=pyw -3"
)
if not defined PY (
  echo Python не найден. Установите Python 3.10+ с https://www.python.org/downloads/ и отметьте "Add python.exe to PATH".
  pause
  exit /b 1
)

%PY% -c "import flask, pytest" >nul 2>nul
if errorlevel 1 (
  echo Устанавливаю зависимости из requirements.txt...
  %PY% -m pip install -r requirements.txt
  if errorlevel 1 (
    echo Не удалось установить зависимости. Проверьте подключение к интернету и pip.
    pause
    exit /b 1
  )
)

powershell -NoProfile -Command "try { if ((Invoke-WebRequest -UseBasicParsing 'http://127.0.0.1:%PORT%/' -TimeoutSec 1).StatusCode -eq 200) { exit 0 } } catch {}; exit 1" >nul 2>nul
if not errorlevel 1 (
  start "" "http://127.0.0.1:%PORT%"
  exit /b 0
)

if defined PYW (
  start "" %PYW% -m flask --app app run --port %PORT% --no-reload
) else (
  start "" /min cmd /c "%PY% -m flask --app app run --port %PORT% --no-reload"
)

powershell -NoProfile -Command "$ok=$false; for ($i=0; $i -lt 20; $i++) { try { if ((Invoke-WebRequest -UseBasicParsing 'http://127.0.0.1:%PORT%/' -TimeoutSec 1).StatusCode -eq 200) { $ok=$true; break } } catch {}; Start-Sleep -Milliseconds 500 }; if (-not $ok) { exit 1 }" >nul 2>nul
if errorlevel 1 (
  echo Сервер не ответил на http://127.0.0.1:%PORT%/. Проверьте, что порт свободен и Python работает.
  pause
  exit /b 1
)

start "" "http://127.0.0.1:%PORT%"
exit /b 0
