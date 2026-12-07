# Cleo

**Cleo** is an automated, fail-closed AI voice follow-up dialer for tracking and reminding staff (CREs) with pending **SharpSell** training modules.

It reads pending trainees from an Excel report or CSV, places calls one at a time through **WhatsApp Desktop** (Windows UI Automation) or **Android ADB**, hands off answered calls to a local two-way **AI voice bridge** (TTS + offline Vosk keyword detection + `faster-whisper` issue transcription), and writes call outcomes and full transcripts back to the Excel sheet.

---

## How It Works

1. **Load Pending List** (`excel_tracker.py` / `dialer.py`)
   - Reads an Excel workbook (e.g. `Training_Status-*.xlsx`) or CSV (`pending.example.csv`).
   - Skips anyone already marked `All Three Completed` or whose `Call Response` is already `yes`.
   - Extracts each person's name, normalized `+91` phone number, store name, and pending modules (`Pre Assessment`, `AI as a Trainer`, `Post Assessment`).

2. **Place & Monitor Call** (`whatsapp_transport.py` / `dialer.py`)
   - Ensures the line is idle and acquires `dialer.lock` so two campaigns cannot run simultaneously.
   - Pre-warms `interactive_bridge.py` before dialing so speech models and audio streams are ready the instant the call connects.
   - Enforces single-flight execution: each call runs in its own `runs/<date>/<call_id>/` folder (`result.json`, `signal.txt`, `turn*_cre.wav`, `issue.wav`), and the next dial waits until the bridge process exits, WhatsApp reports idle for 3 consecutive polls, and the settle delay passes.
   - Respects IST calling windows (`09:00–12:00` Morning, `17:00–18:30` Evening via `schedule.json`), skips Sundays/holidays, and enforces max 1 attempt per person per window (`--window morning|evening|auto`, `--force-window`).

3. **Two-Way AI Voice Conversation** (`interactive_bridge.py` + `stt_providers.py`)
   - Opens the virtual microphone at its native sample rate (resampling to 16 kHz; never silently falling back to a physical microphone) and plays the greeting (`--script-style short|full`) in ~200ms chunks so it stops immediately if the callee hangs up or responds early.
   - Uses peak normalization (`-3 dBFS`, no clipping) and an ordered STT chain from `.env`: **Groq `whisper-large-v3-turbo`** (`GROQ_API_KEYS` with `429` `Retry-After` & key rotation) → local **`faster-whisper` `small`** (`int8`, CPU, cached) → **Vosk** (`low confidence`), logging explicit reason codes (`NO_AUDIO_CAPTURED`, `AUDIO_TOO_QUIET`, `ONLY_SILENCE_AFTER_VAD`, etc.) instead of generic blanks.

4. **Update Excel & State** (`excel_tracker.py` / `dialer.py`)
   - Writes `Call Timestamp`, `Call Response`, `Call Transcript` (with `[STT: <provider>]`), `Call Outcome` (`not_connected`, `reminded_partial`, `reminded_full`, `acknowledged`, `issue_reported`, `technical_failure`), `Reminded`, `Message Heard %`, `Seconds Heard`, `Call Duration (s)`, `Ended By`, `Attempt Window`, `Attempts Today`, and `Failure Reason`.
   - Tracks attempts by date & window in `dialer_state.json` (use `--reset-state` to clear explicitly) and prunes `runs/` folders older than 14 days.

---

## Project Structure

```text
Cleo/
├── .gitignore
├── README.md
└── sharpsell-dialer/
    ├── dialer.py                    # Core campaign runner, state machine, ADB/manual/dry-run transports
    ├── whatsapp_transport.py        # Windows UI Automation transport for WhatsApp Desktop / Beta
    ├── interactive_bridge.py        # Two-way AI voice bridge (chunked greeting, Vosk, WAV capture)
    ├── stt_providers.py             # STT chain: Groq whisper-large-v3-turbo -> faster-whisper small -> Vosk
    ├── schedule.json                # IST calling windows (09:00-12:00 / 17:00-18:30), Sundays & holidays
    ├── voice_bridge.py              # One-way TTS voice bridge (legacy/simpler fallback)
    ├── excel_tracker.py             # Excel (.xlsx) reader and result/transcript writer
    ├── setup_audio.py               # Downloads/verifies offline Vosk speech model and audio devices
    ├── script.txt                   # Spoken prompt template ({name}, {store}, {modules})
    ├── pending.example.csv          # Sample CSV input format
    ├── requirements.txt             # Python dependencies
    ├── run_sheet.bat                # Live WhatsApp campaign launcher (Excel-backed)
    ├── run_test.bat                 # Allowlisted self-test launcher
    ├── README.md                    # Detailed dialer & safety-model reference
    └── test_*.py                    # Unit tests for dialer, transport, bridge, and Excel tracker
```

---

## Virtual Audio Setup (Windows + WhatsApp Desktop)

For silent, automated two-way audio between Cleo and WhatsApp Desktop:

1. **Install [VB-Audio Virtual Cable](https://vb-audio.com/Cable/)** and **[Voicemeeter](https://vb-audio.com/Voicemeeter/)**.
2. **In Voicemeeter**:
   - Enable the **`B`** bus on `VIRTUAL INPUT (Voicemeeter Input)`.
3. **In WhatsApp Desktop → Settings → Video & voice**:
   - **Microphone**: `CABLE Output (VB-Audio Virtual Cable)` *(receives Cleo's TTS from `CABLE Input`)*
   - **Speakers**: `Voicemeeter Input (VB-Audio Voicemeeter VAIO)` *(routes caller audio to `Voicemeeter Out B1` for Vosk/Whisper)*

---

## Quick Start

```powershell
cd sharpsell-dialer
pip install -r requirements.txt
python setup_audio.py
python dialer.py selftest-audio
```

Optional `.env` (git-ignored) for Groq STT:
```env
GROQ_API_KEYS=gsk_your_key_here
```

### Dry-Run (Simulation — No Real Calls)
```powershell
python dialer.py run --list pending.example.csv
```
Writes only to `dialer_state.dryrun.json` and `calls.dryrun.log`.

### Live Self-Test (Allowlisted Numbers)
```bat
run_test.bat
```

### Live Campaign (Excel Workbook)
Close Excel so the `.xlsx` file is unlocked, then run:
```bat
run_sheet.bat
```

---

## Running Tests

```powershell
cd sharpsell-dialer
python -m pytest -q
```

---

## Safety Model

- **Dry-run by default**: Nothing dials without `--live`.
- **Fail-closed attribution**: Pickup is only confirmed on unambiguous call-state signals; ambiguous or multiple-call states abort the campaign without hanging up.
- **No shell execution for hooks**: Handoff commands run without a shell (`subprocess.Popen` with `argv`), passing trainee fields only via sanitized `DIALER_*` environment variables.
- **Privacy**: Operational logs (`calls.log`, `dialer_state.json`, `recordings/`, `*.xlsx`) are excluded via `.gitignore` so phone numbers and transcripts are never committed to GitHub.
