@echo off
REM ShanSeeker launcher
REM Starts shanseeker, flow stream, and web UI, then opens the dashboard.

cd /d "%~dp0"

echo Starting ShanSeeker...
echo.

REM Start the GEX snapshot collector
start "ShanSeeker (GEX)" cmd /k "python shanseeker.py"

REM Start the live flow alert consumer
start "Flow Stream" cmd /k "python flow_stream.py"

REM Give the database a moment to initialize
timeout /t 2 /nobreak >nul

REM Start the web UI
start "Web UI" cmd /k "python web/app.py"

REM Push the login-only public site snapshot (shanseeker.vercel.app)
start "Public Push" /min cmd /k "python public_push.py"

REM Mirror the real pages to the friends site (read-only)
start "Public Mirror" /min cmd /k "python public_mirror.py"

REM Wait for Flask to come up
timeout /t 3 /nobreak >nul

REM Open the dashboard in the default browser
start "" "http://127.0.0.1:5001/"

echo.
echo ShanSeeker is running.
echo - Dashboard: http://127.0.0.1:5001/
echo - Five windows opened: ShanSeeker, Flow Stream, Web UI, Public Push, Public Mirror
echo Close those windows to stop the system.
echo.
pause
