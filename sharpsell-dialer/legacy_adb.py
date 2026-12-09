#!/usr/bin/env python3
"""LEGACY - not used by the dialer run path.

The dialer is laptop-only now: calls go through WhatsApp Desktop and messages
through the Baileys bridge. A phone is never connected over USB, so there is
no ADB transport in `dialer.py` and nothing on the run path imports this file.

This module is kept only as a reference for the old USB/ADB transport
(`--transport adb`) and its unit tests. Import it explicitly if you ever need
to look at that behaviour again; the dialer itself will not.
"""

from __future__ import annotations

import re

from dialer import (
    CALL_ACTIVE,
    CALL_DIALING,
    CALL_IDLE,
    CALL_MULTIPLE,
    CALL_OFFHOOK,
    CALL_RINGING_IN,
    CALL_UNKNOWN,
    CallSnapshot,
    LiveCall,
    Transport,
    phone_digits,
)


class ShellRunner:
    def run(self, argv: list[str], timeout: int = 15) -> str:
        import subprocess
        proc = subprocess.run(
            argv, capture_output=True, text=True, timeout=timeout,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"{' '.join(argv)} failed ({proc.returncode}): {proc.stderr.strip()}"
            )
        return proc.stdout


# Telecom call states per Android's Call.STATE_* (NEW, DIALING, RINGING,
# ACTIVE, HOLDING, DISCONNECTED, CONNECTING, DISCONNECTING, ...).
_TELECOM_STATE_RE = re.compile(r"\bstate[:=]\s*([A-Z_]+)")
_HANDLE_RE = re.compile(r"tel:\s*([+*0-9a-zA-Z]+)")
_TELECOM_TERMINAL = {"DISCONNECTED", "ABORTED"}
_CALLSTATE_RE = re.compile(r"mCallState=(\d)")
_CALL_HEADER_RE = re.compile(r"(\bCall\s+[A-Za-z0-9@$_-]+:|\bCall\s+id=[A-Za-z0-9@$_-]+)")
_TOP_LEVEL_LINE_RE = re.compile(r"^\S")  # column-0 line starts a new section


class ADBTransport(Transport):
    """Dials through a USB-connected Android phone using ADB (LEGACY).

    Dial: ACTION_CALL from the adb shell (places the call immediately).
    State: `dumpsys telecom` parsed into per-call records (state + handles
    from the SAME record). `dumpsys telephony.registry` (mCallState) is used
    only when the telecom command itself is unavailable; it carries no
    numbers, so it can never confirm a pickup, and it never overrides an
    ambiguous telecom state.
    """

    name = "adb"

    def __init__(self, shell: ShellRunner | None = None, adb_path: str = "adb"):
        self.shell = shell or ShellRunner()
        self.adb = adb_path
        self._dialed: str | None = None  # number we last dialed, for ownership

    def _adb(self, *args: str, timeout: int = 15) -> str:
        return self.shell.run([self.adb, *args], timeout=timeout)

    def ensure_device(self) -> str:
        out = self._adb("devices")
        lines = [ln for ln in out.splitlines()[1:] if ln.strip()]
        devices = [ln for ln in lines if ln.split()[-1] == "device"]
        if not devices:
            if any(ln.split()[-1] == "unauthorized" for ln in lines):
                raise RuntimeError(
                    "phone is connected but unauthorized - unlock it and tap "
                    "'Allow USB debugging'")
            raise RuntimeError("no authorized device - check USB cable and debugging")
        return devices[0].split()[0]

    def dial(self, phone: str) -> None:
        # The dial command is sent to the phone here. If ADB returns an error
        # after the tap, the call was still placed, so note it first: a placed
        # call is never re-dialled the same day.
        self._note_dial_started(phone)
        self._adb("shell", "am", "start", "-a", "android.intent.action.CALL",
                  "-d", f"tel:{phone}")
        self._dialed = phone

    @staticmethod
    def parse_telecom(text: str) -> CallSnapshot:
        """Conservative parse of `dumpsys telecom` output.

        Segments the dump into per-call records; a record's handles are only
        ever matched against its own state. Records inside a "historical"
        section and terminal (DISCONNECTED/ABORTED) records are excluded
        from live analysis. Anything unusual yields MULTIPLE/UNKNOWN, never a
        pickup.
        """
        blocks: list[dict] = []
        current: dict | None = None
        historical = False
        saw_calls_section = False
        in_live_calls = False

        for line in text.splitlines():
            is_header = bool(_CALL_HEADER_RE.search(line))
            line_str = line.strip()
            line_lower = line_str.lower()

            if not is_header:
                if line_lower.startswith(("mcalls:", "calls:")):
                    current = None
                    in_live_calls = True
                    saw_calls_section = True
                    historical = False
                    continue
                elif _TOP_LEVEL_LINE_RE.match(line) or (line_str.endswith(":") and not is_header):
                    current = None
                    if "historical" in line_lower or "analytics" in line_lower or "calllog" in line_lower:
                        historical = True
                    elif in_live_calls:
                        in_live_calls = False
                        historical = True
                    elif _TOP_LEVEL_LINE_RE.match(line):
                        historical = "historical" in line_lower
                        if line_lower.startswith("calls:"):
                            saw_calls_section = True
                    continue

            if is_header:
                current = {"states": set(), "handles": set(), "historical": historical or (saw_calls_section and not in_live_calls)}
                blocks.append(current)
            if current is None:
                continue
            current["states"].update(s.upper() for s in _TELECOM_STATE_RE.findall(line))
            current["handles"].update(_HANDLE_RE.findall(line))

        if not blocks:
            # IDLE only on explicit recognized evidence of no current calls;
            # any other nonempty dump is unreadable -> fail closed.
            if saw_calls_section and not _TELECOM_STATE_RE.search(text):
                return CallSnapshot(CALL_IDLE, note="empty current-calls section")
            return CallSnapshot(CALL_UNKNOWN,
                                note="could not segment telecom dump")

        live: list[LiveCall] = []
        for b in blocks:
            if b["historical"]:
                continue
            if not b["states"]:
                return CallSnapshot(CALL_UNKNOWN,
                                    note="call record without a state")
            if len(b["states"]) > 1:
                return CallSnapshot(CALL_UNKNOWN,
                                    note="conflicting states in one call record")
            state = next(iter(b["states"]))
            if state in _TELECOM_TERMINAL:
                continue
            live.append(LiveCall(state, frozenset(b["handles"])))

        if len(live) > 1:
            return CallSnapshot(CALL_MULTIPLE, tuple(live),
                                f"{len(live)} live calls")
        if not live:
            return CallSnapshot(CALL_IDLE)
        only = live[0]
        if only.state == "ACTIVE":
            return CallSnapshot(CALL_ACTIVE, tuple(live))
        if only.state in {"DIALING", "CONNECTING", "NEW", "SELECT_PHONE_ACCOUNT"}:
            return CallSnapshot(CALL_DIALING, tuple(live))
        if only.state == "RINGING":
            return CallSnapshot(CALL_RINGING_IN, tuple(live),
                                "incoming call ringing")
        return CallSnapshot(CALL_UNKNOWN, tuple(live),
                            f"unhandled state {only.state}")

    @staticmethod
    def parse_registry(text: str) -> CallSnapshot:
        """mCallState: 0=idle, 1=incoming ringing, 2=offhook (busy line).

        Handles Dual-SIM devices by checking across all reported SIM slots.
        """
        codes = _CALLSTATE_RE.findall(text)
        if not codes:
            return CallSnapshot(CALL_UNKNOWN, note="registry parse failed")
        if "1" in codes:
            return CallSnapshot(CALL_RINGING_IN, note="registry: incoming ringing")
        if "2" in codes:
            return CallSnapshot(CALL_OFFHOOK, note="registry: line offhook")
        return CallSnapshot(CALL_IDLE)

    def snapshot(self) -> CallSnapshot:
        try:
            out = self._adb("shell", "dumpsys", "telecom")
        except RuntimeError:
            out = ""
        if out.strip():
            # Trust the telecom parse even when it says UNKNOWN - never let the
            # registry mask an ambiguous telecom state.
            return self.parse_telecom(out)
        try:
            out = self._adb("shell", "dumpsys", "telephony.registry")
            return self.parse_registry(out)
        except RuntimeError:
            return CallSnapshot(CALL_UNKNOWN, note="telecom and registry failed")

    def _attributed(self, snap: CallSnapshot, phone: str, states) -> bool:
        """True when the snapshot has exactly one live call in `states` whose
        own record contains the dialed number."""
        if snap.state not in states or len(snap.calls) != 1:
            return False
        target = phone_digits(phone)
        call = snap.calls[0]
        # 1. Exact unmasked match
        if any(phone_digits(h) == target for h in call.handles if phone_digits(h)):
            return True
        # 2. Suffix match (e.g. OEM partially masks leading digits)
        for h in call.handles:
            digits = phone_digits(h)
            if digits and target.endswith(digits):
                return True
        # 3. Privacy-masked OEM handle when this single live call is ours
        if any("*" in h for h in call.handles) and self._dialed and phone_digits(self._dialed) == target:
            return True
        if not call.handles and self._dialed and phone_digits(self._dialed) == target:
            return True
        return False

    def confirm_pickup(self, phone: str) -> bool:
        """Pickup confirmed ONLY if the single live call is ACTIVE and its own
        record's handle matches the number we dialed."""
        return self._attributed(self.snapshot(), phone, {CALL_ACTIVE})

    def end_own_call(self, phone: str) -> bool:
        """Send ENDCALL only when the live call is confirmed ours by
        per-record handle match. Refuses otherwise."""
        snap = self.snapshot()
        if snap.state == CALL_IDLE:
            return True  # nothing to end
        if not self._attributed(snap, phone, {CALL_ACTIVE, CALL_DIALING}):
            return False
        self._adb("shell", "input", "keyevent", "KEYCODE_ENDCALL")
        self._dialed = None
        return True
