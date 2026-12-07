@echo off
cd /d "%~dp0"
python dialer.py selftest-audio
if errorlevel 1 (
    echo Audio self-test failed. Aborting campaign.
    pause
    exit /b 1
)
start "" "whatsapp://"
timeout /t 2 /nobreak >nul
python dialer.py run --excel "D:\OneDrive - Comfort Grid Technologies Private Limited\Documents\Training_Status-f0091134.xlsx" --live --allow-all --transport whatsapp --window auto --answer-timeout 90 --max-attempts 2 --between-calls 20 --max-call-seconds 300 --runs-dir runs --on-pickup "python interactive_bridge.py --audio-mode whatsapp"
pause
