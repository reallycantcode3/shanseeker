@echo off
REM Quick-open ShanSeeker UI in the browser.
REM If the server isn't running, it starts the web UI first.
cd /d "%~dp0"

REM Test if server is up by checking if the port responds
powershell -NoProfile -Command "$r = try { (Invoke-WebRequest -Uri 'http://127.0.0.1:5001/' -TimeoutSec 2 -UseBasicParsing).StatusCode } catch { 0 }; exit ($r -eq 200)"
if %errorlevel%==0 (
    echo Server already running.
) else (
    echo Server not up — starting web UI...
    start "Web UI" cmd /k "python web/app.py"
    timeout /t 3 /nobreak >nul
)

start "" "http://127.0.0.1:5001/"
