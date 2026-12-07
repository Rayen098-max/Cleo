@echo off
start "" "whatsapp://"
timeout /t 2 /nobreak >nul
python dialer.py run --list selftest.csv --live --transport whatsapp --allowlist allowlist.txt --max-attempts 99 --on-pickup "python interactive_bridge.py --ack-file ack.txt --audio-mode whatsapp" --bridge-ack-file ack.txt --bridge-ack-timeout 60 --bridge-signal-file signal.txt
