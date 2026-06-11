@echo off
REM ============================================================
REM  Mimir publish helper - starts the Flask app + Cloudflare
REM  Tunnel together so the /public/* routes become shareable.
REM
REM  Prereqs (one-time):
REM    1. Python + dependencies installed in this folder.
REM    2. cloudflared on PATH:
REM         winget install --id Cloudflare.cloudflared
REM
REM  After this script prints "Your quick Tunnel has been
REM  created!", copy the trycloudflare.com URL, append /public,
REM  and send it to your friends. Ctrl+C twice to stop.
REM ============================================================

setlocal
cd /d "%~dp0"

echo.
echo [Mimir Publish] Starting Flask app in a new window...
start "Mimir Web" cmd /k "python web\app.py"

echo [Mimir Publish] Waiting 4 seconds for app to bind to 5001...
timeout /t 4 /nobreak >nul

echo [Mimir Publish] Starting Cloudflare Tunnel (Ctrl+C to stop)...
echo.
cloudflared tunnel --url http://127.0.0.1:5001

endlocal
