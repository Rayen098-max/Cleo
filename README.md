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
   - Opens the chat in WhatsApp Desktop via `whatsapp://send?phone=...`, clicks **Voice call**, and polls WhatsApp's UI (`Voice call` popup / `• In call` / call timer) to distinguish ringing, active pickup, and unanswered/dropped calls.

3. **Two-Way AI Voice Conversation** (`interactive_bridge.py`)
   - **Speaks** the personalized reminder from `script.txt` into the call's virtual microphone (`CABLE Input`).
   - **Listens** to the callee's response via `Voicemeeter Out B1` using offline **Vosk** speech recognition for affirmative acknowledgements (`yes`, `haan`, `okay`, `sure`, `theek hai`), reprompting once on silence.
   - **Captures & Transcribes Issues**: If the callee reports a problem or difficulty, records their feedback and transcribes it using local **`faster-whisper`**, saving transcripts to `last_transcript.txt` and `recordings/`.

4. **Update Excel & State** (`excel_tracker.py` / `dialer.py`)
   - Writes `Call Timestamp`, `Call Response` (`yes`, `d`, or `nothing`), and `Call Transcript` back to the Excel workbook (make sure Excel is closed during the run).
   - Tracks daily attempts, cooldowns, and final statuses in `dialer_state.json` and `calls.log`.

---

## Project Structure

```text
Cleo/
├── .gitignore
├── README.md
└── sharpsell-dialer/
    ├── dialer.py                    # Core campaign runner, state machine, ADB/manual/dry-run transports
    ├── whatsapp_transport.py        # Windows UI Automation transport for WhatsApp Desktop / Beta
    ├── interactive_bridge.py        # Two-way AI voice bridge (TTS, Vosk affirmative detection, Whisper transcription)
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
