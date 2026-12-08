# sharpsell_messenger_gui

Windows-only WhatsApp Desktop GUI reminder tool for SharpSell store CREs. Drives WhatsApp Desktop through the screen using free local libraries (no WhatsApp API, no paid services).

---

## Important Warnings & Limitations (Read First)

- **Screen & Laptop Requirements**: Your laptop must be **on, unlocked, and awake**, with **Windows display scaling set to 100%** on the **primary monitor**, and **WhatsApp Desktop open, maximised, and logged in**. **The screen, mouse, and keyboard are taken over during a round.**
- **WhatsApp Account Risk**: WhatsApp's rules prohibit bulk and automated messaging. Your account can be **restricted or banned** even when messaging colleagues. **Use a number that can be lost, keep volume low, and stop immediately at any warning.**
- **Seen Tracking Limitation**: `check-ticks` detects seen status **only via visible ticks** on screen, and **only if both sides have read receipts enabled**. `"read"` can be missing even when a message was seen. Low-confidence matches are marked `"unknown"`.
- **Scope & Opt-outs**: This tool is for internal team training reminders only, sends only to **saved contacts** (no unsaved numbers, no groups), and honours opt-outs via `skip_list.csv` and `skip add`.

---

## Safety Defaults (`config.yaml`)

| Setting | Default | Description |
| --- | --- | --- |
| `dry_run` | `true` | Dry-run by default; never presses Enter without `--live` + typing `SEND` |
| `max_per_round` | `25` | Maximum CREs per round (`--max`) |
| `max_per_cre_per_day` | `4` | Maximum messages per CRE per day |
| `min_hours_between` | `3.0` | Minimum hours between messages to the same CRE |
| `min_gap_seconds` / `max_gap_seconds` | `20`–`60` | Random delay between CREs |
| `window` | `Mon–Sat 09:30–20:00` | Allowed local sending window |
| `stop_after_consecutive_skips` | `3` | Stops the whole run after 3 consecutive skips |
| `screenshot_retention_days` | `30` | Auto-deletes screenshot folders older than 30 days |

---

## Kill Switches (Any of These Stops the Run)

1. Move the mouse cursor to **any corner of the screen** (`pyautogui.FAILSAFE = True`).
2. Press **`Ctrl+Alt+Q`** globally.
3. Create a file named **`STOP`** in the working directory.

---

## Installation & Setup

```powershell
cd sharpsell-dialer
pip install -r sharpsell_messenger_gui\requirements.txt
python -m sharpsell_messenger_gui calibrate
```

---

## Commands

All commands use one entry point (`python -m sharpsell_messenger_gui` from `sharpsell-dialer/`):

- **Calibrate window, shortcuts, message box & tick icons**:
  ```powershell
  python -m sharpsell_messenger_gui calibrate --calibrate-ticks
  ```
- **Dry-run (default — opens chat, pastes text, screenshots, clears box, NEVER presses Enter)**:
  ```powershell
  python -m sharpsell_messenger_gui start --input "c:\Users\Rayen Pereira\Downloads\Store_Training_Tracker.xlsx"
  ```
- **Live send (requires `--live` AND typing `SEND`)**:
  ```powershell
  python -m sharpsell_messenger_gui start --input "c:\Users\Rayen Pereira\Downloads\Store_Training_Tracker.xlsx" --live
  ```
- **Best-effort tick check**:
  ```powershell
  python -m sharpsell_messenger_gui check-ticks
  ```
- **Daily report & CSV export**:
  ```powershell
  python -m sharpsell_messenger_gui report --csv report_today.csv
  ```
- **Manage opt-outs**:
  ```powershell
  python -m sharpsell_messenger_gui skip add "Name or Phone" --reason "opted out"
  python -m sharpsell_messenger_gui skip list
  ```

---

## Optional: Windows Task Scheduler (Default is Manual)

Running by hand is recommended. If you schedule rounds (e.g. `10:00`, `13:00`, `16:00`, `18:30`), **it only works if the laptop is on, unlocked, awake, and nothing else is using the screen**:

```powershell
schtasks /create /tn "CleoMessenger_1000" /tr "cmd /c cd /d D:\OneDrive - Comfort Grid Technologies Private Limited\Documents\Cleo\sharpsell-dialer && python -m sharpsell_messenger_gui start --input \"c:\Users\Rayen Pereira\Downloads\Store_Training_Tracker.xlsx\" --live" /sc daily /st 10:00
```
