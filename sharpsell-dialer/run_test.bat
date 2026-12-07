@echo off
start "" "whatsapp://"
timeout /t 2 /nobreak >nul
python dialer.py run --list selftest.csv --live --transport whatsapp --allowlist allowlist.txt --max-attempts 99 --max-call-seconds 300 --runs-dir runs --on-pickup "python interactive_bridge.py --audio-mode whatsapp"
