# SharpSell pending-training dialer

Calls CREs with pending SharpSell training modules, one at a time, from a
Windows laptop. **Everything runs on the laptop:** voice calls go through the
WhatsApp Desktop app (a linked device) and follow-up messages through the
Baileys bridge in `wa_bridge/`. **No phone, no USB, no ADB, no emulator.**
When a call is **confirmed** answered, your AI voice setup is started to take
over.

**Default is dry-run. Dry-run writes separate simulation files
(`*.dryrun.json` / `*.dryrun.log`) and never touches the phone or the live
records, so a simulation can never suppress real calls. Nothing dials
without `--live`, and `--live` also requires an `--allowlist` file you have
reviewed.**

## Status semantics (precise)

- `handed_off` means the call was answered AND your bridge acknowledged it
  is ready to talk (see `--bridge-ack-file`). That person is not called
  again the same day; a fresh list on a new day makes them eligible again
  (they may still not have done the training).
- `handoff_unconfirmed` means the call was answered and the bridge command
  was started (or none was configured) but readiness was never confirmed.
  Treated like a reached call for the day - but it is NOT proof anyone
  heard anything.
- `handoff_failed` means the bridge failed to start or never acknowledged.
  The call was placed, so the number is not dialled again the same day.
- None of the handoff statuses is training completion. `completed` means you
  confirmed the training is done (via `mark-completed` or `sync-completed`).
  Completed people are never called again unless you `reset` them.
- `reset` returns a number to pending but keeps its attempt history, so the
  daily attempt cap still applies.

## What this does and does not do

Does:
- Loads the pending list from a CSV you export (no staff data is bundled).
- Dials one person at a time through WhatsApp Desktop on this laptop (free,
  local, no service, no phone attached).
- Confirms pickup only when the phone's telecom dump shows exactly one live
  call, ACTIVE, and that call record's own number matches the number dialed -
  then starts your AI handoff command.
- Logs every attempt to `calls.log` and remembers outcomes in
  `dialer_state.json`.
- Skips people already dialled today, completed, or over the attempt limit.
- Dials each number at most once per day. A placed call is never repeated,
  whatever the outcome (answered, no answer, rejected, busy, dropped).
  Only a dial that never started (crash / call-button error) is retried, once.

Does not (integration gates - open items before going live):
1. **AI voice / audio on the call.** The dialer places the call and fires
   `--on-pickup "<command>"` the moment pickup is confirmed, with the person's
   details in environment variables. A free one-way bridge now exists for this
   (`voice_bridge.py`, see below), but it only speaks - it cannot listen. A
   two-way conversation is still undecided; until then use `--transport
   manual` to test the flow with you dialing.
2. **Answer detection is verified against captured WhatsApp Desktop UI
   fixtures only - NOT against a real call.** Do the "First live check" below
   once before trusting it with the real list.
3. **Completion tracking is manual.** There is no verified SharpSell API.
   When someone finishes their modules, run `mark-completed` (or
   `sync-completed` with a CSV from your report) so they are never called again.
4. **List freshness.** The dialer validates number format only. Export the
   pending list from a current report each run; stale exports mean wrong calls.

## Safety model (fail closed)

- Pickup is claimed only when the phone shows exactly one live call, ACTIVE,
  and that call record's own handle matches the number dialed. A historical
  or disconnected call to the same number cannot confirm someone else's
  active call. A generic "line busy" (offhook) state is never treated as
  pickup, and neither is any state that can't be read.
- Anything ambiguous - an incoming call, a second live call, an ACTIVE call
  that can't be matched, unreadable state - aborts the whole campaign
  immediately, without firing the AI hook and without hanging up.
- The hangup key is sent only for a call confirmed ours by number match.
  The dialer will never drop a call it can't identify.
- It refuses to start (and refuses each next dial) unless the line is idle,
  so a crash or restart mid-call can't trigger another call. A lock file
  blocks two campaigns running at once; unfinished previous runs are flagged.
- Handoff commands run without a shell; person details pass only through
  environment variables, so list data can't be executed as a command.
- Console output masks phone numbers; names stay out of the log file. The
  CSV log keeps full numbers because it's the operational record - keep this
  folder private.
- Live dialing requires every list number to appear in your reviewed
  `--allowlist` file.

## Setup (Windows)

1. Install Python 3.10+ (python.org) and confirm `python --version` works.
2. Install WhatsApp Desktop for Windows from whatsapp.com/download and link it
   to your number once (Linked devices). Keep the window open - it places the
   voice calls. Scanning the link QR is the only thing the phone does; it is
   never connected to the laptop.
3. Install Node.js 18+ and the bridge dependencies:
   `cd wa_bridge` then `npm install`.
4. Confirm the laptop is ready (never dials):

   ```
   python dialer.py check --transport whatsapp
   ```

   It reports `WhatsApp Desktop ready` and the current call state.

Audio for the AI voice stays on the laptop: VB-Cable and Voicemeeter (both
free) route the reminder in and out. `python setup_audio.py --list-devices`
shows which laptop devices are used and marks Bluetooth phone headsets as
ignored.

## Prepare the list and allowlist

Copy `pending.example.csv` to `pending.csv` and replace the SAMPLE rows with
the current pending CREs from your report export:

```
name,phone,store,pending_modules
Asha Example,+919876543210,Bandra Store,Module 1; Module 2
```

The loader rejects bad numbers and duplicates, so a broken export fails loudly
instead of calling the wrong person.

Create `allowlist.txt` with the numbers you have reviewed and approved for
calling, one per line (`#` starts a comment). Start with only your own second
number for the first live check.

## Use it

Dry-run first (simulates answers, writes state and log, touches nothing):

```
python dialer.py run --list pending.csv
```

First live check (do once, before the real list):

1. Allowlist and CSV contain ONLY your own second number.
2. `python dialer.py run --list selftest.csv --live --allowlist allowlist.txt`
3. Answer the call (then decline, on a second run) on the phone that receives
   it - that phone only rings; it is never connected to the laptop.
4. Confirm the log shows the right outcome (`answered` vs `no answer`) and
   the handoff fired only on answer. If not, answer detection needs work on
   this laptop - stop before calling staff.

Go live with the AI bridge:

```
python dialer.py run --list pending.csv --live --allowlist allowlist.txt ^
    --on-pickup "C:\path\to\ai-bridge.exe --serve"
```

The pickup command runs without a shell and inherits `DIALER_PHONE`,
`DIALER_NAME`, `DIALER_STORE`, `DIALER_MODULES`, `DIALER_EVENT` so your AI
setup knows who answered and what to remind about. Backslash paths like
`C:\tools\ai-bridge.exe` are preserved; prefer paths without spaces, and
for a .bat file use `cmd /c mybridge.bat`. `--on-end` fires when that call
ends.

Starting the command only proves a process launched - not that it can hear
or speak on the call. For a real readiness signal, have your bridge write
`ready` into a file once its audio path is up, and pass
`--bridge-ack-file C:\path\to\ack.txt`. Without an ack, calls are recorded
`handoff_unconfirmed`, never `handed_off`.

While the AI route is undecided, drive it by hand:

```
python dialer.py run --list pending.csv --live --transport manual
```

Useful options: `--answer-timeout 40` (a full ring is always waited out),
`--max-call-seconds 600` (hangup cap after confirmed pickup; `0` = unlimited),
`--between-calls 30`. There is no calling window unless you pass `--window`
explicitly - it is off by default.

Verification asks one question only: **was the dial placed?** It writes
`Call Placed = Yes` with the time, and logs `X of Y calls placed, Z not
placed`. The outcome (answered / no answer / rejected / dropped) is written as
information and never causes a second call. A number is dialled at most once
per day, across restarts and across the morning and evening runs. The only
retry is for a dial that never started, and that retry happens once.

`Call Placed` is saved to `dialer_state.json` the moment the dial starts, not
when the call ends. A crash or a laptop sleep during ringing therefore cannot
dial the same number again. An answered call that is then dropped is still
placed, so it is never re-called. A dial that started and then hit a phone or
ADB error is also placed, not failed.

Every phone number is cleaned the same way in every loader (CSV, Excel,
allowlist): spaces, dashes, brackets, `+91` / `91` / `0` are removed and the
number is stored as `+91XXXXXXXXXX`. One number is one person, so the same CRE
cannot be dialled twice through two formats.

Track completion so nobody gets re-called:

```
python dialer.py mark-completed +919876543210
python dialer.py sync-completed completed.csv   # CSV with a phone column
python dialer.py status
python dialer.py reset +919876543210   # back to pending; attempt history kept
```

## Free one-way voice bridge (`voice_bridge.py`)

An optional, separate plug-in that speaks the reminder on the answered call
using the voices already installed in Windows. No account, key, network or
payment. It talks; it cannot listen, so the CRE cannot reply or ask anything.

```
python voice_bridge.py --preview --name "Asha Example" --store "Bandra" ^
    --modules "Chair; Pillow"        # proof-read the wording, speaks nothing
python voice_bridge.py --list-voices                     # what will speak
```

Wire it into a run (space-free relative paths, started from this folder - a
hook command is split without a shell, so quoted paths containing spaces do
not survive):

```
python dialer.py run --list pending.csv --live --allowlist allowlist.txt ^
    --on-pickup "python voice_bridge.py --ack-file ack.txt --voice Zira" ^
    --bridge-ack-file ack.txt --bridge-ack-timeout 45
```

**Raise `--bridge-ack-timeout`.** The bridge writes `ready` only after the
reminder has finished playing, which typically takes 10-20 seconds, so the
dialer's 10-second default is too short and would record `handoff_failed`
while the reminder is still being spoken. The bridge prints the value to use
(playback length + 15s) when it finishes.

What the ack proves: a voice existed, an audio output device existed, the
reminder was synthesized, and the stream played to completion on this laptop.
It does **not** prove the person heard it. This is an acoustic path - the
phone must be on speakerphone beside the laptop's speakers - so run it
against your own second number before any staff list (see "First live
check"). If the bridge fails for any reason it writes no ack and exits
non-zero, so the dialer records `handoff_failed`, never a false `handed_off`.

`--volume 0` plays silently, for exercising the whole audio path without
noise. `--voice` takes a name or substring (`Zira`, `David`). Speech goes
through Windows SAPI via pywin32, which is already installed on the owner's
laptop. There is deliberately **one** engine: a PowerShell System.Speech
fallback was built, run for real, and then removed, because its startup cost
varied from about 3s to over a minute under load - enough to miss the
dialer's ack window after the reminder had already played, which records
`handoff_failed` for a call the person actually heard. If pywin32 is ever
missing, the bridge says so and writes no ack instead of speaking into a
void. One-way reminders only: understanding an answer would need audio *in*
from the call, which ADB does not provide.

## Tests

Runtime needs only Python 3.10+ stdlib. The test suites need pytest:

```
python -m pip install --user pytest
python -m pytest test_dialer.py -q           # dialer (54 tests)
python -m pytest test_voice_bridge.py -q     # voice bridge (25 tests)
```

Developed and passing with Python 3.10.12 + pytest 9.2.0 (54 tests, ~20s).
Both files pass on Python 3.13.15 + pytest 9.2.0 (54 + 25 tests). The bridge
tests use a fake speech engine and a fake ack-writing bridge, so they play no
audio and never touch a phone.
The suite (prototype only - NOT verified Windows/Android integration) covers number/allowlist validation, state and attempt limits,
per-call-record attribution against captured fixtures (stale/historical
calls to the target number plus an unrelated ACTIVE call, incoming calls,
two live calls, offhook, unsegmentable dumps), registry-fallback confinement,
hook safety (no shell, sanitized env, Windows backslash paths), abort
behavior, dry-run file isolation, the run lock, and the force-hangup cap.
All transports in tests are fakes; on-device behavior is verified only by
the first live check above.

---

## Post-Call WhatsApp Messenger (`messenger.py` + `wa_bridge/`)

`run_all.bat` is the one entry point for a full round: it starts the Baileys
bridge and waits until it is ready, runs the dialer with its verification loop
(the Excel sheet is updated after every call), then starts the messenger by
itself - no pasted commands. `run_sheet.bat` still runs the dialer alone.

After `dialer.py` finishes (40s ring wait, verification rounds, 10s
between-calls idle), `messenger.py` messages the people who did not pick up,
declined, or never acknowledged (`no_answer` / `not_connected` / `failed` /
`interrupted` / `handoff_unconfirmed`), using `message.txt` plus the variants in
`messenger_config.json` (`{name}`, `{module}`). Pass `--no-messenger` to skip
it, or run `python messenger.py --dry-run` standalone.

The messenger skips anyone marked `acknowledged` / `handed_off` (and anyone
marked completed). It also skips a number that already got a message today, and
a number that appears twice in the list, so one person never gets two messages.

When messages went out, a second verifier (`proof_verifier.py`) checks each
chat in WhatsApp Desktop, saves one screenshot per person into
`message_proofs/<date>/`, writes `verified` / `missing` to the sheet's
`Message Verified` column, and re-sends only the missing ones (3 tries max). A
screenshot failure never marks a sent message as failed.

### Windows Setup (Node.js + Python)
```powershell
cd sharpsell-dialer
pip install -r requirements.txt
cd wa_bridge
npm.cmd install
```
*(We installed `@whiskeysockets/baileys` and `whatsapp-web.js` via `npm` in `wa_bridge/` rather than raw git clones so dependencies stay isolated and reproducible.)*

### Baileys vs `whatsapp-web.js` (5-line comparison)
1. **Baileys** (`@whiskeysockets/baileys`) connects over WebSocket with no browser, giving fast `sent`/`delivered`/`read` acks.
2. **`whatsapp-web.js`** drives WhatsApp Web via Puppeteer, which is heavier but can capture real chat screenshots (`message_proofs/`).
3. `wa_bridge/bridge.js` uses **Baileys** as the primary engine for speed & delivery acks, and **`whatsapp-web.js`** for real chat proof screenshots.
4. Your existing `whatsapp_transport.py` remains the last fallback.
5. **Ban risk**: Unofficial WhatsApp automation can get your number banned. `messenger.py` picks one of 3 wording variants at random, keeps a random **20–60s** gap between people (never shortened for speed), enforces a **40/day cap** per sending number (`messenger_config.json`), messages only non-pickups from the current run, and stops all sending for the day on any block / rate-limit / logout signal.
6. **Use a dedicated WhatsApp number, not your personal one**, and only message people who expect it (the CREs on your own team).

See [docs/freepbx-evaluation.md](docs/freepbx-evaluation.md) for why `PJL-Telecom/freepbx-simple-dialer` was not integrated.

