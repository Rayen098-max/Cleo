#!/usr/bin/env python3
"""
SharpSell pending-training follow-up dialer.

Calls people from a pending-training list, one at a time, from a Windows
laptop. Voice calls are placed by the WhatsApp Desktop app (a linked device);
follow-up messages go through the Baileys bridge in wa_bridge/. No phone is
ever connected to the laptop - no USB, no ADB, no emulator. When a call is
CONFIRMED answered, an operator-supplied handoff command (the AI voice setup)
is started. Everything is logged locally. Dry-run is the default and uses
separate simulation files; nothing dials without --live, and --live
additionally requires an --allowlist file.

Safety model (fail closed):
  * Pickup is claimed ONLY when the transport reports exactly one live call
    record, ACTIVE, attributable to the number dialed. A historical or
    disconnected call to the same number can never "confirm" someone else's
    active call.
  * Generic OFFHOOK (registry mCallState=2) means "line busy" and is never a
    pickup. The registry fallback is used only when the telecom dump itself
    is unavailable - never to override an ambiguous telecom state.
  * Any ambiguous state (unknown, held, more than one live call, an incoming
    call, an ACTIVE call that cannot be attributed, a dump that cannot be
    segmented) aborts the whole campaign without firing the handoff and
    without hanging up.
  * The hang-up is sent only for a call confirmed ours.
  * A campaign refuses to start (and refuses each next dial) unless the line
    is idle, so a crash/restart mid-call cannot trigger another call.
  * A lock file prevents two campaigns running at once.
  * Handoff hooks run without a shell; person data reaches the hook only via
    sanitized environment variables.
  * Dry-run never touches the live state/log files, so a simulation can
    never suppress real calls.

Status semantics (precise):
  * handed_off = the call was answered and the AI handoff ran. That person
    is NOT called again the same day. A fresh list on a new day makes them
    eligible again (they may still not have done the training).
  * handed_off is NOT training completion. Completion is recorded only via
    mark-completed / sync-completed and blocks calling permanently (until
    reset).
  * A number is dialled at most once per day. The call is "placed" as soon
    as the dial starts; the outcome (answered / no answer / rejected / busy /
    dropped) is information only and never causes another call. Only a dial
    that never started is retried, once.
  * reset returns a number to pending but keeps its attempt history, so the
    one-call-per-day rule still applies.

Deliberate limits (integration gates, see README.md):
  * The dialer does NOT speak or listen on the call. Audio/AI is external.
  * Answer detection is verified against captured WhatsApp Desktop UI
    fixtures only - NOT against a real call. Do the README "First live
    check" before trusting it.
  * Training completion is not fetched automatically.
  * No staff data is bundled. The list comes from a current CSV export.

Stdlib only. Python 3.10+.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import random
import re
import shlex
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, time as dt_time, timedelta, timezone
from pathlib import Path
from typing import Callable

APP_NAME = "sharpsell-dialer"
DEFAULT_STATE = "dialer_state.json"
DEFAULT_LOG = "calls.log"
DEFAULT_RUNS_DIR = "runs"
DEFAULT_SCHEDULE = "schedule.json"
LOCK_NAME = "dialer.lock"
IST = timezone(timedelta(hours=5, minutes=30))

# Indian mobile: optional +91 / 91 / 0 prefix, then 10 digits starting 6-9.
PHONE_RE = re.compile(r"^(?:\+?91|0)?([6-9]\d{9})$")

STATUS_PENDING = "pending"
STATUS_NO_ANSWER = "no_answer"
STATUS_NOT_CONNECTED = "not_connected"
RESULT_ANSWERED = "answered"  # confirmed pickup; not a stored status
STATUS_HANDED_OFF = "handed_off"  # bridge acknowledged ready - real success
STATUS_ACKNOWLEDGED = "acknowledged"  # recipient acknowledged ("yes"/"haan")
STATUS_REMINDED_PARTIAL = "reminded_partial"  # heard <60% of greeting, no yes
STATUS_REMINDED_FULL = "reminded_full"  # heard >=60% of greeting, no yes
STATUS_ISSUE_REPORTED = "issue_reported"  # reported issue/non-ack with transcript
STATUS_INTERRUPTED = "interrupted"  # recipient hung up or call dropped before ack
STATUS_HANDOFF_UNCONFIRMED = "handoff_unconfirmed"  # bridge started, no ack
STATUS_HANDOFF_FAILED = "handoff_failed"  # bridge failed to start / no ack
STATUS_FAILED = "failed"
STATUS_TECHNICAL_FAILURE = "technical_failure"
STATUS_COMPLETED = "completed"

REACHED_STATUSES = (
    STATUS_HANDED_OFF,
    STATUS_ACKNOWLEDGED,
    STATUS_HANDOFF_UNCONFIRMED,
    STATUS_REMINDED_PARTIAL,
    STATUS_REMINDED_FULL,
    STATUS_ISSUE_REPORTED,
)

# Verification answers ONE question: was the dial PLACED? The outcome
# (answered, no answer, rejected, busy, dropped) is information only and never
# triggers a second call. Each number is dialled at most once per day.


def _final_today(store: "StateStore", person: Person) -> bool:
    """True when a call was already placed for this person today, so a restart
    (or the evening run) continues with the numbers still left."""
    return store.placed_today(person)

# Call states reported by transports.
CALL_IDLE = "idle"
CALL_DIALING = "dialing"
CALL_ACTIVE = "active"
CALL_OFFHOOK = "offhook"        # line busy (registry); never a pickup
CALL_RINGING_IN = "ringing_in"  # incoming call ringing; abort
CALL_MULTIPLE = "multiple"      # more than one live call; abort
CALL_UNKNOWN = "unknown"

EXIT_OK = 0
EXIT_ABORTED = 2

_UNKNOWN_POLL_LIMIT = 3


class CampaignAbort(Exception):
    """Raised when call state cannot be attributed safely. Fail closed."""


# --------------------------------------------------------------------------
# Data model
# --------------------------------------------------------------------------

@dataclass
class Person:
    name: str
    phone: str  # normalized +91XXXXXXXXXX
    store: str
    pending_modules: list[str] = field(default_factory=list)

    @property
    def modules_text(self) -> str:
        return "; ".join(self.pending_modules)


@dataclass
class LiveCall:
    """One non-terminated call record from the telecom dump."""
    state: str
    handles: frozenset = frozenset()  # tel: numbers within THIS call record


@dataclass
class CallSnapshot:
    state: str
    calls: tuple = ()  # tuple[LiveCall] - live calls only
    note: str = ""


def normalize_phone(raw: str) -> str:
    """Normalize an Indian mobile number to +91XXXXXXXXXX. Raises ValueError."""
    digits = re.sub(r"[\s\-().]", "", (raw or "").strip())
    m = PHONE_RE.match(digits)
    if not m:
        raise ValueError(f"not a valid Indian mobile number: {raw!r}")
    return "+91" + m.group(1)


def phone_digits(raw: str) -> str:
    """Last 10 digits, for matching against telecom handles."""
    return re.sub(r"\D", "", raw or "")[-10:]


def mask_phone(raw: str) -> str:
    """Masked for console output, e.g. +91*****3210."""
    digits = phone_digits(raw)
    if len(digits) != 10:
        return "***"
    return "+91*****" + digits[-4:]


def clean_field(value: str) -> str:
    """Strip control characters from CSV-sourced data (logs, env vars)."""
    return re.sub(r"[\x00-\x1f\x7f]", " ", value or "").strip()


REQUIRED_COLUMNS = ("name", "phone", "store", "pending_modules")


def load_pending_list(path: str | Path) -> list[Person]:
    """Load and validate the pending list CSV.

    Columns: name, phone, store, pending_modules (';'-separated).
    Duplicate phones are rejected so one person is never dialed twice
    because of a bad export.
    """
    people: list[Person] = []
    seen: set[str] = set()
    errors: list[str] = []
    with open(path, newline="", encoding="utf-8-sig") as fh:
        reader = csv.DictReader(fh)
        if reader.fieldnames is None:
            raise SystemExit(f"{path}: empty file")
        missing = [c for c in REQUIRED_COLUMNS if c not in (reader.fieldnames or [])]
        if missing:
            raise SystemExit(f"{path}: missing column(s): {', '.join(missing)}")
        for lineno, row in enumerate(reader, start=2):
            name = clean_field(row.get("name") or "")
            store = clean_field(row.get("store") or "")
            modules = [
                clean_field(m)
                for m in (row.get("pending_modules") or "").split(";")
                if m.strip()
            ]
            if not name:
                errors.append(f"line {lineno}: empty name")
                continue
            try:
                phone = normalize_phone(row.get("phone") or "")
            except ValueError as exc:
                errors.append(f"line {lineno}: {exc}")
                continue
            if phone in seen:
                errors.append(f"line {lineno}: duplicate phone {phone}")
                continue
            seen.add(phone)
            people.append(Person(name=name, phone=phone, store=store,
                                 pending_modules=modules))
    if errors:
        raise SystemExit(f"{path}: {len(errors)} problem(s):\n  " + "\n  ".join(errors))
    return people


def load_allowlist(path: str | Path) -> set[str]:
    """One phone number per line; blank lines and # comments ignored."""
    allowed: set[str] = set()
    with open(path, encoding="utf-8-sig") as fh:
        for lineno, line in enumerate(fh, start=1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            try:
                allowed.add(normalize_phone(line))
            except ValueError as exc:
                raise SystemExit(f"{path}: line {lineno}: {exc}")
    if not allowed:
        raise SystemExit(f"{path}: allowlist is empty - refusing to run live")
    return allowed


# --------------------------------------------------------------------------
# Persistent state (so reruns never re-dial someone already handled)
# --------------------------------------------------------------------------

DEFAULT_SCHEDULE_CONFIG = {
    "timezone": "Asia/Kolkata",
    "windows": {
        "morning": ["09:00", "12:00"],
        "evening": ["17:00", "18:30"],
    },
    "skip_weekdays": ["Sunday"],
    "holidays": [],
}


def load_schedule(path: str | Path | None = None) -> dict:
    """Load schedule.json or return default IST morning/evening windows."""
    cfg = {
        "timezone": DEFAULT_SCHEDULE_CONFIG["timezone"],
        "windows": {k: list(v) for k, v in DEFAULT_SCHEDULE_CONFIG["windows"].items()},
        "skip_weekdays": list(DEFAULT_SCHEDULE_CONFIG["skip_weekdays"]),
        "holidays": list(DEFAULT_SCHEDULE_CONFIG["holidays"]),
    }
    p = Path(path) if path else (Path(__file__).resolve().parent / DEFAULT_SCHEDULE)
    if p.exists():
        try:
            loaded = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                if isinstance(loaded.get("windows"), dict):
                    cfg["windows"].update(loaded["windows"])
                if isinstance(loaded.get("skip_weekdays"), list):
                    cfg["skip_weekdays"] = loaded["skip_weekdays"]
                if isinstance(loaded.get("holidays"), list):
                    cfg["holidays"] = loaded["holidays"]
        except (OSError, json.JSONDecodeError):
            pass
    return cfg


def now_ist(now_fn=None) -> datetime:
    """Return current time in IST (Asia/Kolkata)."""
    dt = now_fn() if now_fn is not None else datetime.now(IST)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=IST)
    return dt.astimezone(IST)


def _parse_hhmm(s: str) -> dt_time:
    hh, mm = str(s).strip().split(":", 1)
    return dt_time(int(hh), int(mm))


def is_blocked_day(dt: datetime, schedule: dict) -> tuple[bool, str]:
    """Return (True, reason) on Sundays or configured holidays."""
    skip_days = {str(d).strip().lower() for d in schedule.get("skip_weekdays", ["Sunday"])}
    day_name = dt.strftime("%A").lower()
    if day_name in skip_days:
        return True, f"skipping {dt.strftime('%A')}"
    holidays = {str(h).strip() for h in schedule.get("holidays", [])}
    date_str = dt.date().isoformat()
    if date_str in holidays:
        return True, f"holiday ({date_str})"
    return False, ""


def resolve_active_window(dt: datetime, schedule: dict,
                          mode: str = "auto",
                          force: bool = False) -> tuple[str | None, str]:
    """Return (active_window_name, reason) for the given IST datetime."""
    blocked, reason = is_blocked_day(dt, schedule)
    if blocked and not force:
        return None, reason

    windows = schedule.get("windows", DEFAULT_SCHEDULE_CONFIG["windows"])
    t = dt.timetz().replace(tzinfo=None)

    def _in_win(wname: str) -> bool:
        bounds = windows.get(wname)
        if not bounds or len(bounds) < 2:
            return False
        start_t = _parse_hhmm(bounds[0])
        end_t = _parse_hhmm(bounds[1])
        return start_t <= t < end_t

    if mode == "morning":
        if _in_win("morning") or force:
            return "morning", ""
        return None, f"outside morning window ({windows.get('morning')})"
    if mode == "evening":
        if _in_win("evening") or force:
            return "evening", ""
        return None, f"outside evening window ({windows.get('evening')})"
    # auto
    for wname in ("morning", "evening"):
        if _in_win(wname):
            return wname, ""
    if force:
        return ("morning" if dt.hour < 14 else "evening"), "forced"
    return None, "outside calling windows (09:00-12:00 / 17:00-18:30 IST)"


class StateStore:
    """JSON file keyed by phone. Tracks status, attempts, last run."""

    def __init__(self, path: str | Path, now=None):
        self.path = Path(path)
        self._now = now or datetime.now
        self.data: dict = {"version": 1, "people": {}, "last_run": None}
        if self.path.exists():
            try:
                self.data = json.loads(self.path.read_text(encoding="utf-8"))
            except json.JSONDecodeError as exc:
                raise SystemExit(f"{self.path}: corrupt state file: {exc}")
            self.data.setdefault("people", {})
            self.data.setdefault("last_run", None)

    def save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def _today(self) -> str:
        return self._now().date().isoformat()

    def entry(self, person: Person) -> dict:
        rec = self.data["people"].setdefault(person.phone, {})
        rec.setdefault("name", person.name)
        rec.setdefault("status", STATUS_PENDING)
        rec.setdefault("attempts", [])
        rec.setdefault("attempts_by_date", {})
        return rec

    def status(self, person: Person) -> str:
        return self.data["people"].get(person.phone, {}).get("status", STATUS_PENDING)

    def attempts_today(self, person: Person) -> int:
        rec = self.data["people"].get(person.phone, {})
        today = self._today()
        by_date = rec.get("attempts_by_date", {})
        if today in by_date:
            return len(by_date[today])
        return sum(1 for a in rec.get("attempts", []) if a.startswith(today))

    def attempted_in_window(self, person: Person, window: str) -> bool:
        rec = self.data["people"].get(person.phone, {})
        today = self._today()
        entries = rec.get("attempts_by_date", {}).get(today, [])
        return any(e.get("window") == window for e in entries)

    def placed_entries_today(self, person: Person) -> list[dict]:
        rec = self.data["people"].get(person.phone, {})
        return list(rec.get("placed_by_date", {}).get(self._today(), []))

    def placed_today(self, person: Person) -> bool:
        """HARD signal: at least one dial for this number started today."""
        return bool(self.placed_entries_today(person))

    def calls_placed_today(self, person: Person) -> int:
        return len(self.placed_entries_today(person))

    def first_call_time_today(self, person: Person) -> str | None:
        entries = self.placed_entries_today(person)
        return entries[0]["ts"] if entries else None

    def last_placed_at(self, person: Person) -> str | None:
        rec = self.data["people"].get(person.phone, {})
        return rec.get("last_call_placed_at")

    def dial_failures_today(self, person: Person) -> int:
        rec = self.data["people"].get(person.phone, {})
        return int(rec.get("dial_failures_by_date", {}).get(self._today(), 0))

    def can_dial_today(self, person: Person) -> bool:
        """One placed call per day. A dial that never started gets one retry."""
        if self.placed_today(person):
            return False
        return self.dial_failures_today(person) <= 1

    def mark_placed(self, person: Person, window: str | None = None) -> None:
        """Store the hard 'dial started' signal at once and save it.

        This runs the moment the dial starts, before the call rings or ends,
        so a crash, a sleep or a restart cannot dial the number again today.
        The final result is added later by ``record_attempt``.
        """
        rec = self.entry(person)
        now_dt = self._now()
        ts = now_dt.isoformat(timespec="seconds")
        today = now_dt.date().isoformat()
        rec.setdefault("placed_by_date", {}).setdefault(today, []).append({
            "ts": ts,
            "window": window or "",
            "result": "dialing",
        })
        rec["call_placed"] = True
        rec["last_call_placed_at"] = ts
        rec.setdefault("first_call_time", ts)
        self.save()

    def eligible(self, person: Person, max_attempts: int,
                 window: str | None = None) -> bool:
        status = self.status(person)
        if status == STATUS_COMPLETED:
            return False  # training done; permanent until reset
        if not self.can_dial_today(person):
            return False  # already dialled today, or the one retry is used
        if max_attempts > 0 and self.attempts_today(person) >= max_attempts:
            return False  # daily cap
        if max_attempts > 0 and window and self.attempted_in_window(person, window):
            return False  # max 1 call per person per window
        return True

    def record_attempt(self, person: Person, result: str,
                       window: str | None = None,
                       placed: bool = True) -> None:
        """Record one dial.

        ``placed`` is the hard signal from the dial command, not an opinion
        about the outcome. A placed call is never repeated the same day. A dial
        that never started is recorded as a failure and may be retried once.
        """
        rec = self.entry(person)
        now_dt = self._now()
        ts = now_dt.isoformat(timespec="seconds")
        today = now_dt.date().isoformat()
        if placed:
            rec["attempts"].append(ts)
            rec["attempts_by_date"].setdefault(today, []).append({
                "ts": ts,
                "window": window or "",
                "status": result,
            })
            # mark_placed may have written the placed entry when the dial
            # started. Keep that one (its timestamp is the dial time) and
            # only add the final result; never add a second placed entry.
            placed_entries = rec.setdefault("placed_by_date", {}).setdefault(today, [])
            if placed_entries:
                placed_entries[-1]["result"] = result
                if window:
                    placed_entries[-1]["window"] = window
            else:
                placed_entries.append({
                    "ts": ts,
                    "window": window or "",
                    "result": result,
                })
            rec["call_placed"] = True
            rec.setdefault("last_call_placed_at", ts)
            rec.setdefault("first_call_time", ts)
            rec["attempts_count"] = int(rec.get("attempts_count", 0)) + 1
        else:
            by_fail = rec.setdefault("dial_failures_by_date", {})
            by_fail[today] = int(by_fail.get(today, 0)) + 1
            rec["attempts_count"] = int(rec.get("attempts_count", 0)) + 1
        rec["status"] = result
        self.save()

    def reset_all(self) -> None:
        self.data["people"] = {}
        self.data["last_run"] = None
        self.save()

    def mark_completed(self, phone: str) -> bool:
        rec = self.data["people"].get(phone)
        if rec is None:
            return False
        rec["status"] = STATUS_COMPLETED
        rec["completed_at"] = self._now().isoformat(timespec="seconds")
        self.save()
        return True

    def reset_person(self, phone: str) -> bool:
        """Clear status back to pending but KEEP the attempt history, so the
        daily attempt cap still applies after a reset."""
        rec = self.data["people"].get(phone)
        if rec is None:
            return False
        rec["status"] = STATUS_PENDING
        rec.pop("completed_at", None)
        self.save()
        return True

    def begin_run(self) -> bool:
        """Record a campaign start. Returns True if a previous run never
        finished (possible crash mid-campaign)."""
        prev = self.data.get("last_run")
        unfinished = bool(prev and not prev.get("finished"))
        self.data["last_run"] = {
            "started": self._now().isoformat(timespec="seconds"),
            "finished": None,
        }
        self.save()
        return unfinished

    def end_run(self) -> None:
        run = self.data.get("last_run")
        if run is not None:
            run["finished"] = self._now().isoformat(timespec="seconds")
            self.save()


class RunLock:
    """Exclusive lock file so two campaigns can never run at once."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._fd = None

    def acquire(self) -> None:
        try:
            self._fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            raise SystemExit(
                f"{self.path}: another campaign appears to be running. If the "
                f"previous run crashed, check WhatsApp has no live call, then delete "
                f"this lock file.")
        os.write(self._fd, f"pid={os.getpid()} "
                           f"started={datetime.now().isoformat()}".encode())

    def release(self) -> None:
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None
            try:
                self.path.unlink()
            except FileNotFoundError:
                pass


# --------------------------------------------------------------------------
# Transports
# --------------------------------------------------------------------------

class Transport:
    """A way to place calls and observe call state."""

    name = "base"
    # When True, an idle state with no terminal message right after dialing
    # ends the wait (simulated transports). The WhatsApp Desktop transport
    # sets this False so a real call always gets the full answer timeout.
    trust_plain_idle = True
    # Called with the phone the moment a dial starts (before it can return or
    # raise), so the campaign can save 'placed' to disk at once.
    on_dial_started: Callable[[str], None] | None = None
    _dial_started_phone: str | None = None

    def _note_dial_started(self, phone: str) -> None:
        """Record that the dial command was issued, even if a later step fails."""
        self._dial_started_phone = phone
        cb = getattr(self, "on_dial_started", None)
        if cb is not None:
            cb(phone)

    def dial_started(self, phone: str) -> bool:
        """True when the dial command for this number was already issued."""
        ph = getattr(self, "_dial_started_phone", None)
        return bool(ph) and phone_digits(ph) == phone_digits(phone)

    def snapshot(self) -> CallSnapshot:
        raise NotImplementedError

    def dial(self, phone: str) -> None:
        raise NotImplementedError

    def confirm_pickup(self, phone: str) -> bool:
        """True only when an ACTIVE call can be attributed to `phone`."""
        raise NotImplementedError

    def end_own_call(self, phone: str) -> bool:
        """Hang up ONLY if the live call is confirmed ours. Returns success."""
        raise NotImplementedError


class WhatsAppDesktopTransport(Transport):
    """Dials through WhatsApp Desktop on Windows using URI + UI Automation."""

    name = "whatsapp"
    # WhatsApp's UI can report idle for a moment while the call window loads.
    # Never treat that as "no answer": ring out the full answer timeout.
    trust_plain_idle = False

    def __init__(self, backend=None, sleep=time.sleep):
        if backend is None:
            from whatsapp_transport import UIABackend
            backend = UIABackend()
        self.backend = backend
        self._sleep = sleep
        self._dialed: str | None = None
        self._last_snap: tuple[float, CallSnapshot] | None = None

    def ensure_device(self) -> str:
        return self.backend.ensure_ready()

    def dial(self, phone: str) -> None:
        wa_phone = phone.lstrip("+")
        self.backend.open_uri(f"whatsapp://send?phone={wa_phone}")
        # No fixed wait: click_voice_call polls until the chat's call button
        # appears, so the next step starts as soon as the UI is ready.
        try:
            clicked = self.backend.click_voice_call(timeout=10.0)
        except Exception:
            # The tap may have landed before the UI layer raised. Assume the
            # dial started, so the number is never called twice today.
            self._note_dial_started(phone)
            raise
        if not clicked:
            raise RuntimeError(
                f"could not find WhatsApp Voice Call button for {mask_phone(phone)}"
            )
        self._note_dial_started(phone)
        self._dialed = phone
        self._last_snap = None

    def snapshot(self) -> CallSnapshot:
        now = time.monotonic()
        if (
            self._last_snap is not None
            and self._last_snap[1].state == CALL_ACTIVE
            and (now - self._last_snap[0]) < 0.2
        ):
            return self._last_snap[1]
        from whatsapp_transport import parse_whatsapp_ui_state
        ui = self.backend.inspect_state()
        state, note = parse_whatsapp_ui_state(ui)
        if state == CALL_ACTIVE and self._dialed:
            snap = CallSnapshot(CALL_ACTIVE, (LiveCall("ACTIVE", frozenset({self._dialed})),), note)
        elif state == CALL_DIALING and self._dialed:
            snap = CallSnapshot(CALL_DIALING, (LiveCall("DIALING", frozenset({self._dialed})),), note)
        elif state == CALL_IDLE or (state == CALL_DIALING and not self._dialed and not ui.has_end_button):
            snap = CallSnapshot(CALL_IDLE, note=note)
        else:
            snap = CallSnapshot(CALL_UNKNOWN, note=note)
        self._last_snap = (now, snap)
        return snap

    def confirm_pickup(self, phone: str) -> bool:
        if not self._dialed or phone_digits(self._dialed) != phone_digits(phone):
            return False
        return self.snapshot().state == CALL_ACTIVE

    def end_own_call(self, phone: str) -> bool:
        if not self._dialed or phone_digits(self._dialed) != phone_digits(phone):
            return False
        if self.snapshot().state == CALL_IDLE:
            self._dialed = None
            return True
        ok = self.backend.click_end_call()
        if ok:
            self._dialed = None
        return ok


class ManualTransport(Transport):
    """Operator-driven fallback while the AI audio route is undecided: the
    operator dials and attests outcomes. The script only tracks."""

    name = "manual"

    def __init__(self, input_fn=input):
        self._input = input_fn
        self._state = CALL_IDLE

    def dial(self, phone: str) -> None:
        print(f"\n>>> Dial this number now on your calling setup: {phone}")
        self._input("    Press Enter once it is ringing... ")
        self._state = CALL_DIALING

    def snapshot(self) -> CallSnapshot:
        if self._state == CALL_DIALING:
            answer = self._input("    Answered? [y]es / [n]o answer / [f]ailed: ")
            self._state = CALL_ACTIVE if answer.strip().lower().startswith("y") \
                else CALL_IDLE
        elif self._state == CALL_ACTIVE:
            answer = self._input("    Call ended? [y]es / [n]o: ")
            if answer.strip().lower().startswith("y"):
                self._state = CALL_IDLE
        return CallSnapshot(self._state)

    def confirm_pickup(self, phone: str) -> bool:
        return self._state == CALL_ACTIVE  # operator attested

    def end_own_call(self, phone: str) -> bool:
        self._input("    End the call on your setup, then press Enter... ")
        self._state = CALL_IDLE
        return True


class DryRunTransport(Transport):
    """Simulates calls. Nothing touches the phone."""

    name = "dry-run"

    def __init__(self, script: str = "answer", printer=print):
        self.script = script
        self._print = printer
        self._ticks = 0
        self._phone = ""
        self._dialing = False

    def dial(self, phone: str) -> None:
        self._print(f"[dry-run] would dial {mask_phone(phone)}")
        self._phone = phone
        self._ticks = 0
        self._dialing = True

    def snapshot(self) -> CallSnapshot:
        if not self._dialing:
            return CallSnapshot(CALL_IDLE)
        self._ticks += 1
        if self.script == "answer":
            if self._ticks < 3:
                state = CALL_DIALING
            elif self._ticks < 5:
                state = CALL_ACTIVE
            else:
                state = CALL_IDLE  # simulated call end
        elif self.script == "no-answer":
            state = CALL_DIALING if self._ticks < 6 else CALL_IDLE
        else:  # fail
            state = CALL_IDLE
        calls = ()
        if state != CALL_IDLE:
            calls = (LiveCall(state.upper(), frozenset({self._phone})),)
        return CallSnapshot(state, calls)

    def confirm_pickup(self, phone: str) -> bool:
        return True

    def end_own_call(self, phone: str) -> bool:
        self._print(f"[dry-run] would hang up {mask_phone(phone)}")
        return True


# --------------------------------------------------------------------------
# Handoff hooks
# --------------------------------------------------------------------------

def make_call_id(phone: str, now: datetime | None = None) -> str:
    """Build a unique per-call ID: <timestamp>_<last4>."""
    dt = now or datetime.now()
    last4 = phone_digits(phone)[-4:] or "0000"
    return f"{dt.strftime('%Y%m%d_%H%M%S_%f')}_{last4}"


def make_call_dir(runs_dir: str | Path, call_id: str, now: datetime | None = None) -> Path:
    """Create and return the per-call artifact folder runs/<date>/<call_id>/."""
    dt = now or datetime.now()
    call_dir = Path(runs_dir) / dt.strftime("%Y-%m-%d") / call_id
    call_dir.mkdir(parents=True, exist_ok=True)
    return call_dir


def cleanup_old_runs(runs_dir: str | Path, max_age_days: int = 14,
                     now: datetime | None = None) -> int:
    """Delete per-call date folders in runs_dir older than max_age_days."""
    import shutil
    root = Path(runs_dir)
    if not root.exists():
        return 0
    cutoff = (now or datetime.now()).date() - timedelta(days=max_age_days)
    removed = 0
    for child in root.iterdir():
        if not child.is_dir():
            continue
        try:
            folder_date = datetime.strptime(child.name, "%Y-%m-%d").date()
        except ValueError:
            continue
        if folder_date < cutoff:
            try:
                shutil.rmtree(child)
                removed += 1
            except OSError:
                pass
    return removed


def read_call_result(result_file: str | Path, expected_call_id: str) -> dict | None:
    """Read and validate per-call result.json; reject mismatched call_id."""
    p = Path(result_file)
    if not p.exists():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    if data.get("call_id") != expected_call_id:
        return None
    return data


def _terminate_process(proc, grace_seconds: float = 5.0) -> None:
    """Ensure a Popen-like bridge process is terminated and reaped."""
    if proc is None or isinstance(proc, bool) or not hasattr(proc, "poll"):
        return
    try:
        if proc.poll() is not None:
            return
    except Exception:
        return
    try:
        proc.terminate()
    except Exception:
        pass
    try:
        proc.wait(timeout=grace_seconds)
        return
    except Exception:
        pass
    try:
        proc.kill()
    except Exception:
        pass
    try:
        proc.wait(timeout=5.0)
    except Exception:
        pass


def run_hook(command: str | None, person: Person, event: str, log,
             popen=None, signal_file: str | None = None,
             extra_env: dict[str, str] | None = None):
    """Start the external handoff command (e.g. the AI voice bridge).
    Returns the Popen process handle on success, or None on failure.

    Runs WITHOUT a shell: the command is split into an argv list, so nothing
    in the CSV data can be interpreted by a shell. Person details reach the
    command only through sanitized DIALER_* environment variables. On
    Windows, backslash paths are preserved; prefer paths without spaces, or
    wrap .bat files as: cmd /c mybridge.bat
    """
    if not command:
        return None
    popen = popen or subprocess.Popen
    env = dict(os.environ)
    env.update({
        "DIALER_EVENT": event,
        "DIALER_PHONE": person.phone,
        "DIALER_NAME": clean_field(person.name),
        "DIALER_STORE": clean_field(person.store),
        "DIALER_MODULES": clean_field(person.modules_text),
    })
    if signal_file:
        env["DIALER_SIGNAL_FILE"] = signal_file
    if extra_env:
        env.update(extra_env)
    try:
        argv = shlex.split(command, posix=(os.name != "nt"))
    except ValueError as exc:
        log(f"WARNING: handoff command not parseable for {mask_phone(person.phone)}: {exc}")
        return None
    if not argv:
        return None
    try:
        proc = popen(argv, env=env)
        log(f"handoff hook started for {mask_phone(person.phone)} ({event})")
        return proc
    except OSError as exc:
        log(f"WARNING: handoff hook failed to start for "
            f"{mask_phone(person.phone)}: {exc}")
        return None


def read_bridge_ack(path: str, timeout: int, sleep=time.sleep, on_poll=None) -> str:
    """Wait for the bridge to write an acknowledgement or status to its ack file.

    Returns: 'acknowledged', 'ready', 'interrupted', or '' (timeout/none).
    """
    p = Path(path)
    deadline = time.monotonic() + timeout
    polls = 0
    while time.monotonic() < deadline:
        try:
            content = p.read_text(encoding="utf-8", errors="replace").strip().lower()
            if "acknowledged" in content:
                return "acknowledged"
            if "ready" in content:
                return "ready"
            if "interrupted" in content:
                return "interrupted"
        except OSError:
            pass
        polls += 1
        if on_poll is not None and polls % 10 == 0:
            on_poll()
        sleep(0.1)
    return ""


def wait_bridge_ack(path: str, timeout: int, sleep=time.sleep, on_poll=None) -> bool:
    """Wait for the bridge to write 'ready' or 'acknowledged' to its ack file."""
    ack = read_bridge_ack(path, timeout, sleep, on_poll=on_poll)
    return ack in ("ready", "acknowledged")


# --------------------------------------------------------------------------
# Campaign
# --------------------------------------------------------------------------

@dataclass
class Options:
    answer_timeout: int = 40
    poll_interval: float = 1.0
    between_calls: int = 10
    max_attempts: int = 2
    cooldown_minutes: int = 60
    max_call_seconds: int = 300   # 0 = never force-hangup after pickup
    call_watchdog_seconds: int = 360  # hard per-call watchdog timeout
    on_pickup: str | None = None
    on_end: str | None = None
    bridge_ack_file: str | None = None  # legacy optional ack file
    bridge_ack_timeout: int = 10
    bridge_signal_file: str | None = None  # legacy optional signal file
    runs_dir: str = DEFAULT_RUNS_DIR
    settle_seconds: float = 2.0
    window_mode: str = "off"  # off | morning | evening | auto
    force_window: bool = False
    schedule_path: str | None = None
    between_calls_jitter: tuple[float, float] = (0.0, 0.0)
    excel_path: str | None = None  # optional Excel sheet to update live
    live: bool = False


class CallLogger:
    """CSV call log plus console output.

    The CSV keeps full phone numbers because it is the operational record
    used for completion reconciliation. Names stay OUT of the log; console
    output masks numbers. Keep this folder private.
    """

    def __init__(self, path: str | Path, echo: bool = True):
        self.path = Path(path)
        self.echo = echo
        if not self.path.exists():
            with self.path.open("w", newline="", encoding="utf-8") as fh:
                csv.writer(fh).writerow(["ts", "event", "phone", "store", "detail"])

    def log(self, event: str, person: Person | None = None, detail: str = "") -> None:
        ts = datetime.now().isoformat(timespec="seconds")
        with self.path.open("a", newline="", encoding="utf-8") as fh:
            csv.writer(fh).writerow([
                ts, event,
                person.phone if person else "",
                clean_field(person.store) if person else "",
                clean_field(detail),
            ])
        if self.echo:
            who = mask_phone(person.phone) if person else "-"
            print(f"{ts}  {event:<12} {who}  {clean_field(detail)}")


_TERMINAL_NOTES = (
    "unavailable",
    "declined",
    "not on whatsapp",
    "invalid",
    "no answer",
    "call ended",
    "couldn't place call",
)


def wait_for_answer(transport: Transport, person: Person, opts: Options,
                    log, sleep=time.sleep,
                    monotonic=time.monotonic) -> str:
    """Poll until a CONFIRMED pickup, a full-ring no-answer, or an abort.

    The call is never ended before `opts.answer_timeout` (default 40s) has
    elapsed: the only early exit is an explicit terminal message from the
    transport (declined / unavailable / not on WhatsApp / invalid).
    """
    start_time = monotonic()
    deadline = start_time + opts.answer_timeout
    saw_dialing = False
    warned_late = False
    unknown_streak = 0
    last_status_note = ""
    while monotonic() < deadline:
        snap = transport.snapshot()
        if snap.state == CALL_ACTIVE:
            if transport.confirm_pickup(person.phone):
                log("ring", person,
                    f"answered after {monotonic() - start_time:.1f}s of ringing")
                return RESULT_ANSWERED
            raise CampaignAbort(
                "a call is ACTIVE but could not be attributed to the dialed "
                "number - not firing handoff, not hanging up")
        if snap.state == CALL_RINGING_IN:
            raise CampaignAbort(
                "an incoming call is ringing on the phone - aborting campaign; "
                "handle it in the WhatsApp window")
        if snap.state == CALL_MULTIPLE:
            raise CampaignAbort(
                f"more than one live call in the WhatsApp window ({snap.note}) - "
                "aborting campaign; check the WhatsApp window")
        if snap.state == CALL_UNKNOWN:
            unknown_streak += 1
            if unknown_streak >= _UNKNOWN_POLL_LIMIT:
                raise CampaignAbort(
                    f"call state unreadable ({snap.note}) - aborting campaign; "
                    "check the WhatsApp window")
            sleep(opts.poll_interval)
            continue
        unknown_streak = 0
        if snap.state in (CALL_DIALING, CALL_OFFHOOK):
            saw_dialing = True
            if snap.note and snap.note != last_status_note:
                last_status_note = snap.note
                log("status", person, snap.note)
        elif snap.state == CALL_IDLE:
            note = (snap.note or "").lower()
            if any(k in note for k in _TERMINAL_NOTES):
                # The other side declined / is unreachable - a real, final
                # outcome, not our own early hangup.
                log("call-ended", person,
                    f"{snap.note} after {monotonic() - start_time:.1f}s")
                return STATUS_NO_ANSWER
            if getattr(transport, "trust_plain_idle", True):
                log("call-ended", person,
                    f"{snap.note or 'call ended'} after "
                    f"{monotonic() - start_time:.1f}s")
                return STATUS_NO_ANSWER
            # Idle with no terminal reason is not proof the ring ended: the
            # WhatsApp call window can lag. Keep polling so the call is never
            # cut short of the full answer timeout.
            if not saw_dialing and not warned_late and monotonic() - start_time >= 5.0:
                warned_late = True
                log("status", person,
                    "call window not visible yet; waiting out the full ring")
        sleep(opts.poll_interval)
    # Deadline reached: end the call only if it is confirmed ours.
    ring_s = monotonic() - start_time
    if transport.end_own_call(person.phone):
        log("timeout", person,
            f"no answer after {ring_s:.1f}s of ringing "
            f"(deadline {opts.answer_timeout}s)")
        return STATUS_NO_ANSWER
    raise CampaignAbort(
        "answer timeout but the ringing call could not be confirmed as ours - "
        "not hanging up; check the WhatsApp window")


def _wait_ambiguous_for_idle(transport: Transport, person: Person,
                             poll_interval: float, log,
                             sleep=time.sleep,
                             monotonic=time.monotonic,
                             timeout: float = 60.0) -> None:
    """When state becomes unknown/ambiguous after pickup, wait up to 60s for
    idle without hanging up; abort campaign if it never settles."""
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        try:
            if transport.snapshot().state == CALL_IDLE:
                log("call-ended", person, "line returned to idle after ambiguity")
                return
        except Exception:
            pass
        sleep(max(poll_interval, 0.5))
    raise CampaignAbort(
        "call state remained unknown or ambiguous after pickup for 60s - "
        "aborting campaign; check the WhatsApp window")


def wait_for_idle_streak(transport: Transport, required_streak: int = 3,
                         timeout: float = 60.0, poll_interval: float = 0.3,
                         sleep=time.sleep,
                         monotonic=time.monotonic) -> None:
    """Single-flight guard: require `required_streak` consecutive CALL_IDLE
    polls before allowing the next dial."""
    deadline = monotonic() + timeout
    streak = 0
    last_state = CALL_UNKNOWN
    last_note = ""
    while True:
        try:
            snap = transport.snapshot()
            last_state, last_note = snap.state, snap.note
        except Exception as exc:
            last_state, last_note = CALL_UNKNOWN, str(exc)
        if last_state == CALL_IDLE:
            streak += 1
            if streak >= required_streak:
                return
        else:
            streak = 0
        if monotonic() >= deadline:
            raise CampaignAbort(
                f"line did not settle to idle for {required_streak} consecutive "
                f"polls within {int(timeout)}s (last={last_state} {last_note})")
        sleep(max(poll_interval, 0.1))


def monitor_call(transport: Transport, person: Person, opts: Options,
                 log, sleep=time.sleep,
                 monotonic=time.monotonic) -> None:
    """After a confirmed handoff, wait until the call ends. Hangs up at the
    cap ONLY while the call remains confirmed ours; on any ambiguity it waits
    up to 60s for idle without hanging up, then aborts the campaign."""
    cap_s = opts.max_call_seconds if opts.max_call_seconds > 0 else 0
    if opts.call_watchdog_seconds > 0:
        cap_s = min(cap_s, opts.call_watchdog_seconds) if cap_s > 0 else opts.call_watchdog_seconds
    deadline = monotonic() + cap_s if cap_s > 0 else None
    while True:
        sleep(max(opts.poll_interval, 2.0))
        snap = transport.snapshot()
        if snap.state == CALL_IDLE:
            log("call-ended", person, "line idle")
            return
        if snap.state != CALL_ACTIVE or not transport.confirm_pickup(person.phone):
            log("warning", person,
                f"call state became ambiguous ({snap.state} {snap.note}) - "
                "waiting up to 60s for idle without hanging up")
            _wait_ambiguous_for_idle(
                transport, person, opts.poll_interval, log,
                sleep=sleep, monotonic=monotonic, timeout=60.0,
            )
            return
        if deadline and monotonic() >= deadline:
            if transport.end_own_call(person.phone):
                log("timeout", person,
                    f"max call length {opts.max_call_seconds}s reached; hung up")
            else:
                log("warning", person,
                    "max call length reached but call no longer attributable - "
                    "not hanging up")
            return


def ensure_line_idle(transport: Transport) -> None:
    snap = transport.snapshot()
    if snap.state != CALL_IDLE:
        raise CampaignAbort(
            f"WhatsApp is not idle ({snap.state} {snap.note}) - refusing to "
            "dial; check the WhatsApp window")


def _excel_response_for_outcome(outcome: str, transport: Transport) -> str:
    if outcome in (
        STATUS_ACKNOWLEDGED,
        STATUS_HANDED_OFF,
        STATUS_REMINDED_FULL,
        STATUS_REMINDED_PARTIAL,
        STATUS_ISSUE_REPORTED,
    ):
        return "yes"
    if outcome in (STATUS_NO_ANSWER, STATUS_NOT_CONNECTED, STATUS_FAILED, STATUS_HANDOFF_FAILED):
        return "d"
    if outcome == STATUS_INTERRUPTED:
        try:
            if transport.snapshot().state == CALL_IDLE:
                return "d"
        except Exception:
            pass
        return "nothing"
    return "nothing"


def _excel_outcome_name(outcome: str) -> str:
    if outcome in (STATUS_NO_ANSWER, STATUS_NOT_CONNECTED):
        return STATUS_NOT_CONNECTED
    return outcome


def _maybe_update_excel(opts: Options, transport: Transport, person: Person,
                        outcome: str, logger: CallLogger,
                        transcript: str | None = None,
                        result_data: dict | None = None,
                        attempts_today: int | None = None,
                        attempt_window: str | None = None,
                        call_placed: str | None = None,
                        call_placed_at: str | None = None) -> None:
    if not (opts.excel_path and opts.live):
        return
    resp = _excel_response_for_outcome(outcome, transport)
    call_outcome = _excel_outcome_name(outcome)
    reminded = "Yes" if outcome in REACHED_STATUSES else "No"
    rd = result_data or {}
    win_label = attempt_window or ("Morning" if datetime.now().hour < 14 else "Evening")
    try:
        from excel_tracker import update_excel_result
        if update_excel_result(
            opts.excel_path,
            person.phone,
            resp,
            transcript=transcript,
            call_outcome=call_outcome,
            reminded=reminded,
            message_heard_pct=rd.get("percent_heard"),
            seconds_heard=rd.get("greeting_seconds_played"),
            call_duration=rd.get("call_seconds"),
            ended_by=rd.get("ended_by"),
            attempt_window=win_label,
            attempts_today=attempts_today,
            failure_reason=rd.get("failure_reason"),
            call_placed=call_placed,
            call_placed_at=call_placed_at,
        ):
            logger.log("excel", person, f"updated sheet: response={resp} outcome={call_outcome}")
    except PermissionError:
        logger.log("warning", person,
                   f"could not update {opts.excel_path} (close Excel if it is open!)")
    except Exception as exc:  # noqa: BLE001
        logger.log("warning", person, f"excel update failed: {exc}")


def _wait_for_bridge_process(proc, call_id: str, result_file: Path,
                             signal_file: Path, transport: Transport,
                             person: Person, opts: Options, log,
                             sleep=time.sleep,
                             monotonic=time.monotonic) -> tuple[str, dict | None]:
    """Wait for the bridge Popen process to exit (up to max_call_seconds),
    signaling CRE hangup if the line returns to idle, and validate result.json."""
    cap_s = opts.max_call_seconds if opts.max_call_seconds > 0 else 0
    if opts.call_watchdog_seconds > 0:
        cap_s = min(cap_s, opts.call_watchdog_seconds) if cap_s > 0 else opts.call_watchdog_seconds
    deadline = monotonic() + cap_s if cap_s > 0 else None
    poll_step = min(max(opts.poll_interval, 0.1), 0.5)
    timed_out = False
    while proc.poll() is None:
        try:
            if transport.snapshot().state == CALL_IDLE:
                signal_file.write_text("hangup", encoding="utf-8")
        except Exception:
            pass
        if deadline is not None and monotonic() >= deadline:
            timed_out = True
            _terminate_process(proc)
            if transport.end_own_call(person.phone):
                log("timeout", person,
                    f"max call length {opts.max_call_seconds}s reached; hung up")
            else:
                log("warning", person,
                    "max call length reached but call no longer attributable - "
                    "not hanging up")
            break
        sleep(poll_step)

    result_data = read_call_result(result_file, call_id)
    if result_data is not None:
        raw_out = str(result_data.get("outcome") or "").strip().lower()
        if raw_out == "acknowledged":
            return STATUS_ACKNOWLEDGED, result_data
        if raw_out == "reminded_partial":
            return STATUS_REMINDED_PARTIAL, result_data
        if raw_out == "reminded_full":
            return STATUS_REMINDED_FULL, result_data
        if raw_out == "issue_reported":
            return STATUS_ISSUE_REPORTED, result_data
        if raw_out in ("handed_off", "ready"):
            return STATUS_HANDED_OFF, result_data
        if raw_out == "interrupted":
            return STATUS_INTERRUPTED, result_data
        if raw_out == "technical_failure":
            return STATUS_TECHNICAL_FAILURE, result_data
        return STATUS_HANDOFF_UNCONFIRMED, result_data

    if opts.bridge_ack_file:
        ack_result = read_bridge_ack(opts.bridge_ack_file, 0.1, sleep)
        if ack_result == "acknowledged":
            return STATUS_ACKNOWLEDGED, None
        if ack_result == "ready":
            return STATUS_HANDED_OFF, None
        if ack_result == "interrupted":
            return STATUS_INTERRUPTED, None
        return STATUS_HANDOFF_FAILED, None

    if timed_out:
        return STATUS_INTERRUPTED, None
    rc = proc.poll()
    if rc == 0:
        return STATUS_HANDOFF_UNCONFIRMED, None
    return STATUS_INTERRUPTED, None


def print_final_summary(people: list[Person], store: StateStore, logger: CallLogger, elapsed_s: float) -> dict[str, int]:
    """Print and return final campaign summary table."""
    total = len(people)
    called = 0
    answered = 0
    not_answered = 0
    failed = 0
    never_attempted = 0
    for p in people:
        st = store.status(p)
        if store.placed_today(p):
            called += 1
        else:
            never_attempted += 1
        if st in REACHED_STATUSES or st == STATUS_COMPLETED:
            answered += 1
        elif st in (STATUS_NO_ANSWER, STATUS_NOT_CONNECTED):
            not_answered += 1
        elif st in (STATUS_FAILED, STATUS_HANDOFF_FAILED, STATUS_INTERRUPTED, STATUS_TECHNICAL_FAILURE):
            failed += 1

    table = (
        f"total={total}, called={called}, answered={answered}, "
        f"not_answered={not_answered}, failed={failed}, never_attempted={never_attempted}, "
        f"elapsed={elapsed_s:.1f}s"
    )
    logger.log("done", detail=table)
    print(
        "\n=== FINAL CAMPAIGN SUMMARY ===\n"
        f"  Total           : {total}\n"
        f"  Called          : {called}\n"
        f"  Answered        : {answered}\n"
        f"  Not answered    : {not_answered}\n"
        f"  Failed          : {failed}\n"
        f"  Not placed      : {never_attempted}\n"
        f"  Total run time  : {elapsed_s:.1f}s"
    )
    return {
        "total": total,
        "called": called,
        "answered": answered,
        "not_answered": not_answered,
        "failed": failed,
        "never_attempted": never_attempted,
    }


def run_campaign(people: list[Person], transport: Transport, store: StateStore,
                 opts: Options, logger: CallLogger, sleep=time.sleep,
                 monotonic=time.monotonic, now=None, rng=None) -> int:
    """Dial each eligible person, hand off on confirmed answer. Fail closed."""
    # One number is one person: drop duplicates in any format before dialling,
    # so the same CRE can never get two calls through two spellings.
    unique: list[Person] = []
    seen_phones: set[str] = set()
    for p in people:
        key = phone_digits(p.phone)
        if key in seen_phones:
            continue
        seen_phones.add(key)
        unique.append(p)
    people = unique
    campaign_start = monotonic()
    cleanup_old_runs(opts.runs_dir, max_age_days=14)
    schedule = load_schedule(opts.schedule_path)
    rng = rng or random.Random()
    active_win: str | None = None
    if opts.window_mode != "off":
        active_win, win_reason = resolve_active_window(
            now_ist(now), schedule, mode=opts.window_mode, force=opts.force_window
        )
        if active_win is None:
            logger.log("window", detail=f"not calling ({win_reason}); exiting cleanly")
            return EXIT_OK
        logger.log("window", detail=f"active window={active_win}" + (f" ({win_reason})" if win_reason else ""))

    remaining = [p for p in people
                 if store.eligible(p, opts.max_attempts, window=active_win)
                 and not _final_today(store, p)]
    skipped = len(people) - len(remaining)
    if skipped:
        logger.log("skip", detail=f"{skipped} already completed, reached today, "
                                  f"or attempt limit reached")
    logger.log("start", detail=f"{len(remaining)} to call via {transport.name}")

    try:
        ensure_line_idle(transport)
    except CampaignAbort as exc:
        logger.log("abort", detail=str(exc))
        return EXIT_ABORTED

    round_no = 0
    rounds_by_phone: dict[str, int] = {}
    capped: list[Person] = []
    stage_times = {"dial": 0.0, "ring": 0.0, "bridge": 0.0,
                   "settle": 0.0, "between_calls": 0.0}
    while remaining:
        round_no += 1
        next_round: list[Person] = []
        for idx, person in enumerate(remaining):
            if opts.window_mode != "off":
                active_win, win_reason = resolve_active_window(
                    now_ist(now), schedule, mode=opts.window_mode, force=opts.force_window
                )
                if active_win is None:
                    logger.log("window", detail=f"window ended ({win_reason}); exiting cleanly")
                    return EXIT_OK
            if store.status(person) == STATUS_COMPLETED:
                continue  # completed while we were working
            if store.placed_today(person):
                continue  # hard guard: a placed call is never dialled twice today
            logger.log("dial", person,
                       f"placing call (dial {store.calls_placed_today(person) + 1}); "
                       f"modules: {person.modules_text}")
            rounds_by_phone[person.phone] = rounds_by_phone.get(person.phone, 0) + 1

            call_id = make_call_id(person.phone)
            call_dir = make_call_dir(opts.runs_dir, call_id)
            signal_file = call_dir / "signal.txt"
            result_file = call_dir / "result.json"
            transcript_file = call_dir / "last_transcript.txt"
            if opts.bridge_signal_file:
                signal_file = Path(opts.bridge_signal_file)

            proc = None
            dialed_this_person = False
            aborted = False
            should_prewarm = bool(
                opts.on_pickup and (
                    opts.bridge_signal_file
                    or "interactive_bridge" in opts.on_pickup
                )
            )
            call_env = {
                "DIALER_CALL_ID": call_id,
                "DIALER_CALL_DIR": str(call_dir),
                "DIALER_RESULT_FILE": str(result_file),
                "DIALER_TRANSCRIPT_FILE": str(transcript_file),
            }

            def _launch_pickup_hook(sig: str | None = None):
                try:
                    if sig is not None:
                        return run_hook(
                            opts.on_pickup, person, "pickup", logger.log,
                            signal_file=sig, extra_env=call_env,
                        )
                    return run_hook(
                        opts.on_pickup, person, "pickup", logger.log,
                        extra_env=call_env,
                    )
                except TypeError:
                    if sig is not None:
                        return run_hook(
                            opts.on_pickup, person, "pickup", logger.log,
                            signal_file=sig,
                        )
                    return run_hook(opts.on_pickup, person, "pickup", logger.log)

            try:
                try:
                    ensure_line_idle(transport)
                    if should_prewarm:
                        try:
                            signal_file.unlink(missing_ok=True)
                            if opts.bridge_ack_file:
                                Path(opts.bridge_ack_file).unlink(missing_ok=True)
                            transcript_file.unlink(missing_ok=True)
                        except OSError:
                            pass
                        proc = _launch_pickup_hook(str(signal_file))
                    # Save 'placed' the very moment the dial starts, not when
                    # the call ends: a crash or a laptop sleep must not re-dial.
                    transport.on_dial_started = (
                        lambda _ph, _p=person, _w=active_win:
                        None if store.placed_today(_p) else store.mark_placed(_p, _w)
                    )
                    _t_dial = monotonic()
                    transport.dial(person.phone)
                    stage_times["dial"] += monotonic() - _t_dial
                    dialed_this_person = True
                    if not store.placed_today(person):
                        store.mark_placed(person, active_win)
                    _t_ring = monotonic()
                    result = wait_for_answer(
                        transport, person, opts, logger.log, sleep, monotonic=monotonic
                    )
                    stage_times["ring"] += monotonic() - _t_ring
                except CampaignAbort as exc:
                    aborted = True
                    dialed_this_person = dialed_this_person or store.placed_today(person)
                    try:
                        signal_file.write_text("abort", encoding="utf-8")
                    except OSError:
                        pass
                    store.record_attempt(person, STATUS_FAILED,
                                         placed=dialed_this_person)
                    logger.log("abort", person, str(exc))
                    return EXIT_ABORTED
                except Exception as exc:  # noqa: BLE001 - dial layer failure
                    # The dial may have started and then failed (e.g. an ADB
                    # error after the call command). That is still placed.
                    dialed_this_person = (
                        store.placed_today(person)
                        or dialed_this_person
                        or transport.dial_started(person.phone)
                    )
                    try:
                        signal_file.write_text("abort", encoding="utf-8")
                    except OSError:
                        pass
                    logger.log("error", person, f"dial failed: {exc}")
                    _maybe_update_excel(opts, transport, person, STATUS_FAILED, logger,
                                        call_placed="No" if not dialed_this_person else "Yes")
                    store.record_attempt(person, STATUS_FAILED,
                                         placed=dialed_this_person)
                    continue
                finally:
                    try:
                        transport.on_dial_started = None
                    except Exception:
                        pass

                if result == RESULT_ANSWERED:
                    logger.log("answered", person, "pickup confirmed; starting handoff")
                    if should_prewarm:
                        try:
                            signal_file.write_text("go", encoding="utf-8")
                        except OSError:
                            pass
                    elif opts.on_pickup:
                        if opts.bridge_ack_file:
                            try:
                                Path(opts.bridge_ack_file).unlink(missing_ok=True)
                                transcript_file.unlink(missing_ok=True)
                            except OSError:
                                pass
                        proc = _launch_pickup_hook()

                    result_data: dict | None = None
                    if opts.on_pickup is None:
                        outcome = STATUS_HANDOFF_UNCONFIRMED
                        logger.log("warning", person,
                                   "no --on-pickup bridge configured; "
                                   "the answered call has no AI voice")
                    elif not proc:
                        outcome = STATUS_HANDOFF_FAILED
                        logger.log("warning", person,
                                   "bridge command failed to start")
                    elif hasattr(proc, "poll"):
                        _t_bridge = monotonic()
                        outcome, result_data = _wait_for_bridge_process(
                            proc, call_id, result_file, signal_file,
                            transport, person, opts, logger.log,
                            sleep=sleep, monotonic=monotonic,
                        )
                        stage_times["bridge"] += monotonic() - _t_bridge
                        if outcome == STATUS_ACKNOWLEDGED:
                            logger.log("bridge-ready", person,
                                       f"bridge acknowledged {outcome}")
                        elif outcome == STATUS_INTERRUPTED:
                            logger.log("warning", person,
                                       "call was interrupted or dropped before acknowledgement")
                    elif opts.bridge_ack_file:
                        def _check_cre_hangup() -> None:
                            try:
                                if transport.snapshot().state == CALL_IDLE:
                                    signal_file.write_text("hangup", encoding="utf-8")
                            except Exception:
                                pass

                        if wait_bridge_ack(opts.bridge_ack_file,
                                           opts.bridge_ack_timeout, sleep,
                                           on_poll=_check_cre_hangup):
                            ack_result = read_bridge_ack(opts.bridge_ack_file, 0.1, sleep)
                            outcome = STATUS_ACKNOWLEDGED if ack_result == "acknowledged" else STATUS_HANDED_OFF
                            logger.log("bridge-ready", person,
                                       f"bridge acknowledged {outcome}")
                        else:
                            ack_result = read_bridge_ack(opts.bridge_ack_file, 0.1, sleep)
                            if ack_result == "interrupted":
                                outcome = STATUS_INTERRUPTED
                                logger.log("warning", person,
                                           "call was interrupted or dropped before acknowledgement")
                            else:
                                outcome = STATUS_HANDOFF_FAILED
                                logger.log("warning", person,
                                           f"bridge did not acknowledge within "
                                           f"{opts.bridge_ack_timeout}s")
                    else:
                        outcome = STATUS_HANDOFF_UNCONFIRMED
                        logger.log("warning", person,
                                   "bridge started but readiness is UNCONFIRMED "
                                   "(no --bridge-ack-file)")

                    if outcome == STATUS_ACKNOWLEDGED:
                        if transport.end_own_call(person.phone):
                            logger.log("hangup", person, "call ended after acknowledgement")

                    transcript_text: str | None = None
                    if result_data and result_data.get("transcript"):
                        transcript_text = str(result_data["transcript"]).strip() or None
                    elif (opts.excel_path and opts.live
                            and outcome in (STATUS_ACKNOWLEDGED, STATUS_INTERRUPTED, STATUS_HANDED_OFF)):
                        for _ in range(30):
                            if transcript_file.exists():
                                try:
                                    txt = transcript_file.read_text(encoding="utf-8", errors="replace").strip()
                                    if txt:
                                        transcript_text = txt
                                        break
                                except OSError:
                                    pass
                            sleep(0.1)

                    win_title = active_win.capitalize() if active_win else None
                    store.record_attempt(person, outcome, window=active_win,
                                         placed=True)
                    _maybe_update_excel(
                        opts, transport, person, outcome, logger,
                        transcript=transcript_text,
                        result_data=result_data,
                        attempts_today=store.attempts_today(person),
                        attempt_window=win_title,
                        call_placed="Yes",
                        call_placed_at=store.last_placed_at(person),
                    )
                    if outcome == STATUS_TECHNICAL_FAILURE:
                        reason = (result_data or {}).get("failure_reason", "INPUT_DEVICE_FAILED")
                        aborted = True
                        logger.log("abort", person, f"technical_failure ({reason}); stopping campaign")
                        return EXIT_ABORTED
                    if outcome != STATUS_ACKNOWLEDGED:
                        try:
                            monitor_call(transport, person, opts, logger.log, sleep, monotonic=monotonic)
                        except CampaignAbort as exc:
                            aborted = True
                            logger.log("abort", person, str(exc))
                            return EXIT_ABORTED
                    end_proc = run_hook(opts.on_end, person, "end", logger.log)
                    _terminate_process(end_proc)
                else:
                    try:
                        signal_file.write_text("abort", encoding="utf-8")
                    except OSError:
                        pass
                    win_title = active_win.capitalize() if active_win else None
                    store.record_attempt(person, result, window=active_win,
                                         placed=True)
                    _maybe_update_excel(
                        opts, transport, person, result, logger,
                        attempts_today=store.attempts_today(person),
                        attempt_window=win_title,
                        call_placed="Yes",
                        call_placed_at=store.last_placed_at(person),
                    )
            finally:
                _terminate_process(proc)
                if dialed_this_person and not aborted:
                    _t_settle = monotonic()
                    try:
                        wait_for_idle_streak(
                            transport, required_streak=3, timeout=60.0,
                            poll_interval=opts.poll_interval,
                            sleep=sleep, monotonic=monotonic,
                        )
                    except CampaignAbort as exc:
                        logger.log("abort", person, str(exc))
                        return EXIT_ABORTED
                    if opts.settle_seconds > 0 and idx < len(remaining) - 1:
                        sleep(opts.settle_seconds)
                    stage_times["settle"] += monotonic() - _t_settle

            if idx < len(remaining) - 1:
                _t_gap = monotonic()
                j_lo, j_hi = opts.between_calls_jitter
                if j_hi > 0 and opts.between_calls > 0:
                    wait_s = max(float(opts.between_calls), rng.uniform(j_lo, j_hi))
                    sleep(wait_s)
                else:
                    sleep(opts.between_calls)
                stage_times["between_calls"] += monotonic() - _t_gap
        # --- End-of-round verification -----------------------------------
        # ONE question: was the call placed (dialled)? The outcome is ignored
        # here, so a no-answer / rejected / dropped call is never retried.
        total = len(people)
        placed_count = sum(1 for p in people if store.placed_today(p))
        left = total - placed_count
        logger.log("verify", detail=f"{placed_count} of {total} calls placed, "
                                    f"{left} not placed")
        print(f"[verify] {placed_count} of {total} calls placed, {left} not placed")
        if left == 0:
            logger.log("done", detail=f"all {total} numbers dialled today "
                                       "(one call per number)")
            print(f"All {total} numbers dialled today. One call per number.")
            break

        # Only a dial that never started may be retried, and only once.
        next_round = []
        for p in people:
            if store.placed_today(p):
                continue
            if not store.can_dial_today(p) or rounds_by_phone.get(p.phone, 0) >= 2:
                if p not in capped:
                    capped.append(p)
                    logger.log("cap", p,
                               "dial never started twice; not retried again "
                               f"(left as {store.status(p)})")
                continue
            next_round.append(p)
        remaining = next_round
        if not remaining:
            break
        logger.log("verify", detail=f"round {round_no + 1}: retrying "
                                    f"{len(remaining)} unplaced number(s)")

    if capped:
        logger.log("cap", detail=f"{len(capped)} number(s) hit the per-number "
                                  f"round cap and are not final")
    profile = " | ".join(f"{k}={v:.1f}s" for k, v in stage_times.items())
    logger.log("profile", detail=profile)
    print(f"[profile] {profile}")
    print_final_summary(people, store, logger, monotonic() - campaign_start)
    return EXIT_OK


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def _dryrun_path(path: str) -> str:
    """Isolate simulation records from live ones: x.json -> x.dryrun.json."""
    p = Path(path)
    return str(p.with_name(p.stem + ".dryrun" + p.suffix))


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog=APP_NAME,
        description="Call pending-training CREs one at a time via WhatsApp "
                    "Desktop on this laptop. Dry-run unless --live, and "
                    "--live requires --allowlist.")
    sub = p.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="run the calling campaign")
    run.add_argument("--list", default=None, help="pending list CSV")
    run.add_argument("--excel", default=None, help="pending Training_Status Excel (.xlsx) to read & update")
    run.add_argument("--live", action="store_true",
                     help="actually dial (default is dry-run)")
    run.add_argument("--allowlist", default=None,
                     help="REQUIRED with --live (unless --allow-all): file of numbers "
                          "allowed to be called, one per line.")
    run.add_argument("--allow-all", action="store_true",
                     help="allow calling all valid numbers from --list / --excel without an allowlist file")
    run.add_argument("--transport", choices=["whatsapp", "manual"], default="whatsapp",
                     help="calling transport (default: whatsapp Desktop)")
    run.add_argument("--simulate", choices=["answer", "no-answer", "fail"],
                     default="answer", help="dry-run behavior")
    run.add_argument("--state", default=DEFAULT_STATE,
                     help="live state file (dry-run uses a .dryrun copy)")
    run.add_argument("--log", default=DEFAULT_LOG,
                     help="live call log (dry-run uses a .dryrun copy)")
    run.add_argument("--answer-timeout", type=int, default=40)
    run.add_argument("--between-calls", type=int, default=10)
    run.add_argument("--max-attempts", type=int, default=2)
    run.add_argument("--cooldown-minutes", type=int, default=60)
    run.add_argument("--max-call-seconds", type=int, default=300,
                     help="hard call-length cap after confirmed pickup; "
                          "0 = unlimited")
    run.add_argument("--runs-dir", default=DEFAULT_RUNS_DIR,
                     help="directory for per-call folders runs/<date>/<call_id>/")
    run.add_argument("--settle-seconds", type=float, default=2.0,
                     help="settle delay after 3 consecutive idle polls before next dial")
    run.add_argument("--window", choices=["morning", "evening", "auto"], default=None,
                     help="optional IST calling window (09:00-12:00 / 17:00-18:30); "
                          "OFF unless you pass it explicitly")
    run.add_argument("--force-window", action="store_true",
                     help="allow calling outside configured IST windows / Sundays / holidays")
    run.add_argument("--schedule", default=None,
                     help="path to schedule.json (defaults to sharpsell-dialer/schedule.json)")
    run.add_argument("--reset-state", action="store_true",
                     help="explicitly clear dialer_state.json before starting")
    run.add_argument("--no-messenger", action="store_true",
                     help="skip automatic post-call WhatsApp messenger for non-pickups")
    run.add_argument("--on-pickup", default=None,
                     help="command (no shell) to start on CONFIRMED pickup - "
                          "your AI bridge. Gets DIALER_* env vars. Wrap .bat "
                          "as: cmd /c mybridge.bat")
    run.add_argument("--on-end", default=None,
                     help="command to start when a handed-off call ends")
    run.add_argument("--bridge-ack-file", default=None,
                     help="optional file your bridge writes 'ready' into once "
                          "it can actually hear/speak; without an ack the "
                          "call is recorded handoff_unconfirmed, never "
                          "handed_off")
    run.add_argument("--bridge-ack-timeout", type=int, default=10,
                     help="seconds to wait for the bridge ack")
    run.add_argument("--bridge-signal-file", default=None,
                     help="optional signal file to pre-warm the bridge while ringing "
                          "for instant playback on answer")

    chk = sub.add_parser("check",
                         help="verify WhatsApp Desktop is ready and show call state "
                              "(no dialing)")
    chk.add_argument("--transport", choices=["whatsapp"], default="whatsapp")

    mc = sub.add_parser("mark-completed",
                        help="mark numbers as done; never re-dialed")
    mc.add_argument("phones", nargs="+")
    mc.add_argument("--state", default=DEFAULT_STATE)

    sc = sub.add_parser("sync-completed",
                        help="mark numbers from a CSV (phone column) as done")
    sc.add_argument("csv")
    sc.add_argument("--state", default=DEFAULT_STATE)

    st = sub.add_parser("status", help="show recorded statuses")
    st.add_argument("--state", default=DEFAULT_STATE)

    rs = sub.add_parser("reset",
                        help="set one number back to pending (attempt history "
                             "is kept, so daily caps still apply)")
    rs.add_argument("phone")
    rs.add_argument("--state", default=DEFAULT_STATE)

    st_audio = sub.add_parser("selftest-audio",
                              help="play a test phrase through VB-Cable, record it "
                                   "back, and transcribe it to verify audio + STT")
    st_audio.add_argument("--if-stale", action="store_true",
                          help="skip when the self-test passed in the last 24 hours")
    return p


_AUDIO_SELFTEST_MARKER = Path(__file__).resolve().parent / ".audio_selftest_ok"


def _audio_selftest_fresh(max_age_seconds: float = 24 * 3600) -> bool:
    """True when the audio self-test passed within the last 24 hours."""
    try:
        age = time.time() - _AUDIO_SELFTEST_MARKER.stat().st_mtime
    except OSError:
        return False
    return age < max_age_seconds


def _mark_audio_selftest() -> None:
    try:
        _AUDIO_SELFTEST_MARKER.write_text("pass\n", encoding="utf-8")
    except OSError:
        pass


def selftest_audio() -> int:
    """Play a known test phrase through the virtual cable, record it back,
    and transcribe it. Prints PASS or the exact failing step."""
    import threading
    try:
        import sounddevice as sd
    except Exception as exc:
        print(f"FAIL [import sounddevice]: {exc}")
        return 1

    try:
        from interactive_bridge import (
            SAPISpeaker,
            NeuralSpeaker,
            find_virtual_audio_devices,
            pcm16_stats,
            resample_pcm16,
            transcribe_pcm_chunks,
        )
    except Exception as exc:
        print(f"FAIL [import interactive_bridge]: {exc}")
        return 1

    va_in, va_out = find_virtual_audio_devices()
    if va_out is None:
        print("FAIL [virtual_output_device]: CABLE Input not found")
        return 1
    if va_in is None:
        print("FAIL [virtual_input_device]: Voicemeeter Out B1 / CABLE Output not found")
        return 1

    # Verify the campaign virtual input device can be opened at its native rate
    try:
        in_info = sd.query_devices(va_in, "input")
        in_rate = int(round(float(in_info.get("default_samplerate") or 16000)))
        with sd.RawInputStream(samplerate=in_rate, blocksize=1024, device=va_in,
                               dtype="int16", channels=1):
            pass
    except Exception as exc:
        print(f"FAIL [INPUT_DEVICE_FAILED]: cannot open device {va_in}: {exc}")
        return 1

    # Find CABLE Output specifically for direct loopback from CABLE Input
    cable_out = None
    for idx, d in enumerate(sd.query_devices()):
        name = d["name"].lower()
        if d["max_input_channels"] > 0 and "cable output" in name:
            cable_out = idx
            break
    if cable_out is None:
        print("FAIL [cable_loopback_device]: CABLE Output not found")
        return 1

    phrase = "Yes, I understood the SharpSell training reminder."
    try:
        speaker = NeuralSpeaker(voice="en-IN-NeerjaNeural", fallback_voice=None)
        pcm_tuple = speaker.synthesize(phrase)
        if pcm_tuple is None:
            speaker = SAPISpeaker()
            pcm_tuple = speaker.synthesize(phrase)
        if pcm_tuple is None:
            print("FAIL [tts_synthesize]: could not synthesize test phrase")
            return 1
    except Exception as exc:
        print(f"FAIL [tts_synthesize]: {exc}")
        return 1

    sr_play, ch_play, pcm_bytes = pcm_tuple
    rec_info = sd.query_devices(cable_out, "input")
    rec_rate = int(round(float(rec_info.get("default_samplerate") or 16000)))
    recorded_chunks: list[bytes] = []

    def _rec_cb(indata, frames, time_info, status):
        raw = bytes(indata)
        if rec_rate != 16000:
            raw = resample_pcm16(raw, rec_rate, 16000)
        recorded_chunks.append(raw)

    play_err: list[Exception] = []

    def _play():
        try:
            with sd.RawOutputStream(samplerate=sr_play, channels=ch_play,
                                    dtype="int16", device=va_out) as out_s:
                out_s.write(pcm_bytes)
        except Exception as exc:
            play_err.append(exc)

    try:
        with sd.RawInputStream(samplerate=rec_rate, blocksize=1024,
                               device=cable_out, dtype="int16", channels=1,
                               callback=_rec_cb):
            t = threading.Thread(target=_play, daemon=True)
            t.start()
            t.join(timeout=15.0)
            time.sleep(0.3)
    except Exception as exc:
        print(f"FAIL [loopback_stream]: {exc}")
        return 1

    if play_err:
        print(f"FAIL [playback_stream]: {play_err[0]}")
        return 1

    peak, rms = pcm16_stats(recorded_chunks)
    if peak < 100:
        print(f"FAIL [no_audio_captured]: peak={peak} rms={rms:.1f} on CABLE Output")
        return 1

    text = transcribe_pcm_chunks(recorded_chunks, sample_rate=16000)
    if not text or not any(w in text.lower() for w in ("yes", "understood", "reminder", "sharpsell")):
        print(f"FAIL [transcription]: got {text!r} (peak={peak}, rms={rms:.1f})")
        return 1

    print(f"PASS: audio loopback & transcription OK (peak={peak}, rms={rms:.1f}, text={text!r})")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    if args.command == "selftest-audio":
        if args.if_stale and _audio_selftest_fresh():
            print("SKIP: audio self-test passed within the last 24 hours.")
            return 0
        rc = selftest_audio()
        if rc == 0:
            _mark_audio_selftest()
        return rc

    if args.command == "check":
        transport = WhatsAppDesktopTransport()
        try:
            device = transport.ensure_device()
        except (RuntimeError, FileNotFoundError) as exc:
            print(f"NOT READY: {exc}")
            return 1
        snap = transport.snapshot()
        n_handles = sum(len(c.handles) for c in snap.calls)
        print(f"OK: {args.transport} target {device!r} ready.")
        print(f"current call state: {snap.state} ({snap.note or 'no note'}); "
              f"{len(snap.calls)} live call(s), {n_handles} handle(s) visible. "
              f"No call placed.")
        return 0

    if args.command in ("mark-completed", "sync-completed", "status", "reset"):
        store = StateStore(args.state)
        if args.command == "mark-completed":
            for raw in args.phones:
                try:
                    phone = normalize_phone(raw)
                except ValueError as exc:
                    print(f"skip: {exc}")
                    continue
                store.entry(Person("", phone, ""))
                store.mark_completed(phone)
                print(f"completed: {phone}")
        elif args.command == "sync-completed":
            n = 0
            with open(args.csv, newline="", encoding="utf-8-sig") as fh:
                for row in csv.DictReader(fh):
                    raw = (row.get("phone") or "").strip()
                    if not raw:
                        continue
                    try:
                        phone = normalize_phone(raw)
                    except ValueError:
                        print(f"skip invalid: {raw}")
                        continue
                    store.entry(Person("", phone, ""))
                    store.mark_completed(phone)
                    n += 1
            print(f"marked {n} number(s) completed")
        elif args.command == "status":
            people = store.data["people"]
            if not people:
                print("no state yet")
                return 0
            for phone, rec in sorted(people.items()):
                print(f"{phone}  {rec.get('status', '?'):<11} "
                      f"attempts={len(rec.get('attempts', []))}  "
                      f"{rec.get('name', '')}")
        elif args.command == "reset":
            try:
                phone = normalize_phone(args.phone)
            except ValueError as exc:
                print(f"error: {exc}")
                return 1
            if store.reset_person(phone):
                print("reset to pending (attempt history kept; daily caps "
                      "still apply)")
            else:
                print("not found")
        return 0

    # run
    if not args.list and not args.excel:
        print("error: provide --list CSV or --excel XLSX")
        return 1
    if args.excel:
        from excel_tracker import load_pending_from_excel
        rows, skipped_excel = load_pending_from_excel(args.excel)
        people = [
            Person(
                name=r["name"],
                phone=r["phone"],
                store=r["store"],
                pending_modules=tuple(m.strip() for m in r["pending_modules"].split(";") if m.strip()),
            )
            for r in rows
        ]
        if skipped_excel:
            print(f"excel: {len(people)} pending to call, {len(skipped_excel)} already completed/acknowledged")
    else:
        people = load_pending_list(args.list)

    if args.live and args.transport == "whatsapp" and not args.allow_all:
        if not args.allowlist:
            print("REFUSED: --live requires --allowlist FILE with the numbers "
                  "you have reviewed and approved for calling, one per line.")
            return 1
        allowed = load_allowlist(args.allowlist)
        not_allowed = [p.phone for p in people if p.phone not in allowed]
        if not_allowed:
            print("REFUSED: these list numbers are not in the allowlist; "
                  "review and add them, or fix the list:")
            for ph in not_allowed:
                print(f"  {ph}")
            return 1
        print(f"allowlist OK: {len(people)} number(s) approved for live calling")

    state_path, log_path = args.state, args.log
    if not args.live:
        state_path = _dryrun_path(args.state)
        log_path = _dryrun_path(args.log)

    store = StateStore(state_path)
    if args.reset_state:
        store.reset_all()
    logger = CallLogger(log_path)
    window_mode = args.window or "off"
    opts = Options(
        answer_timeout=args.answer_timeout,
        poll_interval=0.3 if args.transport == "whatsapp" else 1.0,
        between_calls=args.between_calls,
        max_attempts=args.max_attempts,
        cooldown_minutes=args.cooldown_minutes,
        max_call_seconds=args.max_call_seconds,
        on_pickup=args.on_pickup,
        on_end=args.on_end,
        bridge_ack_file=args.bridge_ack_file,
        bridge_ack_timeout=args.bridge_ack_timeout,
        bridge_signal_file=args.bridge_signal_file,
        runs_dir=args.runs_dir,
        settle_seconds=args.settle_seconds,
        window_mode=window_mode,
        force_window=args.force_window,
        schedule_path=args.schedule,
        excel_path=args.excel,
        live=args.live,
    )
    if not args.live:
        transport = DryRunTransport(script=args.simulate)
        logger.log("mode", detail=f"DRY-RUN: no calls will be placed; "
                                 f"simulation records in {state_path} / "
                                 f"{log_path} (live state untouched)")
    elif args.transport == "manual":
        transport = ManualTransport()
        logger.log("mode", detail="LIVE manual: you dial; script tracks")
    elif args.transport == "whatsapp":
        transport = WhatsAppDesktopTransport()
        try:
            win_name = transport.ensure_device()
        except (RuntimeError, FileNotFoundError) as exc:
            print(f"NOT READY: {exc}")
            return 1
        logger.log("mode", detail=f"LIVE whatsapp on window {win_name!r}")

    lock = RunLock(Path(state_path).parent / LOCK_NAME)
    lock.acquire()
    try:
        if store.begin_run():
            logger.log("warning", detail="previous run did not finish cleanly; "
                                         "if it stopped mid-call, check the "
                                         "phone and 'status' before continuing")
        rc = run_campaign(people, transport, store, opts, logger)
        if rc == EXIT_OK and not args.no_messenger:
            try:
                import messenger as post_messenger
                post_messenger.run_after_dialer(
                    people=people,
                    store=store,
                    live=args.live,
                    excel_path=args.excel,
                )
            except ImportError:
                pass
        return rc
    except KeyboardInterrupt:
        logger.log("abort", detail="stopped by Ctrl+C; state saved")
        return EXIT_ABORTED
    finally:
        store.end_run()
        lock.release()


if __name__ == "__main__":
    sys.exit(main())
