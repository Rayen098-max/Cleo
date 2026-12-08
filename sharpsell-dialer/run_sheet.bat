@echo off
cd /d "%~dp0"
REM Audio check is skipped automatically when it passed in the last 24 hours.
python dialer.py selftest-audio --if-stale
if errorlevel 1 (
    echo Audio self-test failed. Aborting campaign.
    pause
    exit /b 1
)
start "" "whatsapp://"
timeout /t 2 /nobreak >nul
python dialer.py run --excel "c:\Users\Rayen Pereira\Downloads\Store_Training_Tracker.xlsx" --live --allow-all --transport whatsapp --answer-timeout 40 --max-attempts 0 --between-calls 10 --max-call-seconds 300 --runs-dir runs --on-pickup "python interactive_bridge.py --audio-mode whatsapp"
pause
