@echo off
if exist dialer_state.json del dialer_state.json
start "" "whatsapp://"
timeout /t 2 /nobreak >nul
python dialer.py run --excel "D:\OneDrive - Comfort Grid Technologies Private Limited\Documents\Training_Status-f0091134.xlsx" --live --allow-all --transport whatsapp --answer-timeout 90 --max-attempts 2 --cooldown-minutes 3 --between-calls 15 --on-pickup "python interactive_bridge.py --ack-file ack.txt --audio-mode whatsapp" --bridge-ack-file ack.txt --bridge-ack-timeout 180 --bridge-signal-file signal.txt
