# Evaluation: `PJL-Telecom/freepbx-simple-dialer`

**Repository**: `https://github.com/PJL-Telecom/freepbx-simple-dialer`  
**Decision**: **Do not integrate** the PHP module; **reuse** its scheduling, retry, and progress-tracking patterns in Python (`dialer.py`).

## What it would give us
- **Campaign scheduling**: Immediate or time-scheduled campaigns with a background scheduler daemon that prevents overlapping manual starts.
- **Contact & CSV management**: Single-step CSV upload and campaign binding.
- **Progress view & reporting**: Live status indicators (scheduled / active / completed), 30-second auto-refresh progress bars, and call execution reports with 7-day cleanup.

## What it would cost
- **Server & stack**: Requires a Linux host running **FreePBX 17 / Asterisk**, **PHP 7.4+**, **MySQL/MariaDB**, **Asterisk Manager Interface (AMI)**, `sox`, and an AGI script (`simpledialer_update.php`). It does **not** run natively on a Windows laptop.
- **Telephony**: Requires a **SIP trunk or VoIP line** to place outbound PSTN calls.
- **Setup & maintenance**: Provisioning and securing FreePBX + AMI + SIP routing takes significant setup time compared to plugging an Android phone over USB (`adb`).

## Does it break the free-only rule?
**Yes.** While the PHP module itself is open-source, placing real calls through FreePBX/Asterisk requires a **SIP trunk / VoIP provider** (paid per-minute or monthly channel fees). Our existing ADB + SIM setup (and WhatsApp Desktop) uses the phone's existing SIM plan at **$0 extra cost**.

## What we reused in Python
Instead of integrating the PHP module, we adopted its best ideas natively in `dialer.py`:
- Time-window scheduling (`schedule.json` + `--window`)
- Verification & re-dial loop until all numbers reach a final status or hit the daily cap
- End-of-run summary table (`total`, `called`, `answered`, `not answered`, `failed`, `never attempted`) and automatic old-artifact cleanup
