#!/usr/bin/env python3
"""Fix 6: proof from WhatsApp Desktop itself, not from the terminal.

For every number the messenger reported as sent, this opens the chat in the
WhatsApp Desktop app on the laptop, checks that the message text is visible,
saves a screenshot into message_proofs/<YYYY-MM-DD>/<masked number>.png and
writes verified/missing back to the Excel sheet. Only the missing ones are
re-sent, at most 3 tries.

A screenshot failure never marks a sent message as failed.
"""

from __future__ import annotations

import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import dialer

MAX_TRIES = 3


class DesktopChatProver:
    """Reads proof out of the WhatsApp Desktop window (UI Automation)."""

    def __init__(self, backend: Any = None, sleep: Callable[[float], None] = time.sleep) -> None:
        if backend is None:
            from whatsapp_transport import UIABackend
            backend = UIABackend()
        self.backend = backend
        self._sleep = sleep

    def open_chat(self, phone: str) -> None:
        if hasattr(self.backend, "open_chat"):
            self.backend.open_chat(phone)
        else:
            digits = dialer.phone_digits(phone)
            self.backend.open_uri(f"whatsapp://send?phone=91{digits}")
        self._sleep(1.5)

    def message_present(self, text: str, timeout: float = 5.0) -> bool:
        fragment = " ".join(text.split())[:40]
        if hasattr(self.backend, "find_text"):
            return bool(self.backend.find_text(fragment, timeout=timeout))
        return False

    def capture(self, out_path: Path) -> bool:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        if hasattr(self.backend, "screenshot"):
            return bool(self.backend.screenshot(str(out_path)))
        return False


def _write_excel_verified(excel_path: str | Path, phone: str, status: str, proof_path: str) -> None:
    try:
        import openpyxl
        p = Path(excel_path)
        if not p.exists():
            return
        wb = openpyxl.load_workbook(str(p))
        ws = wb.active
        hmap = {str(c.value or "").strip().lower(): i for i, c in enumerate(ws[1], start=1) if c.value}
        col_phone = hmap.get("phone number", hmap.get("phone", 3))
        next_col = ws.max_column + 1
        col_v = hmap.get("message verified")
        if col_v is None:
            col_v = next_col
            ws.cell(row=1, column=col_v, value="Message Verified")
            next_col += 1
        col_p = hmap.get("message proof")
        if col_p is None:
            col_p = next_col
            ws.cell(row=1, column=col_p, value="Message Proof")

        target = dialer.phone_digits(phone)
        for r in range(2, ws.max_row + 1):
            if dialer.phone_digits(str(ws.cell(row=r, column=col_phone).value or "")) == target:
                ws.cell(row=r, column=col_v, value=status)
                if proof_path:
                    ws.cell(row=r, column=col_p, value=proof_path)
                wb.save(str(p))
                break
        wb.close()
    except Exception:
        pass


def verify_and_resend(
    *,
    sent: list[tuple[dialer.Person, str]],
    proofs_root: Path,
    bridge: Any,
    excel_path: str | Path | None = None,
    printer: Callable[[str], None] = print,
    now_fn: Callable[[], datetime] = datetime.now,
    sleep: Callable[[float], None] = time.sleep,
    prover: Any = None,
) -> dict[str, Any]:
    """Check each chat in WhatsApp Desktop, screenshot it, re-send the missing."""
    prover = prover or DesktopChatProver(sleep=sleep)
    day_dir = Path(proofs_root) / now_fn().strftime("%Y-%m-%d")
    day_dir.mkdir(parents=True, exist_ok=True)

    verified = 0
    missing_phones: list[str] = []

    for person, text in sent:
        masked = dialer.mask_phone(person.phone)
        proof_path = day_dir / f"{masked.replace('*', 'x')}.png"
        present = False
        for attempt in range(1, MAX_TRIES + 1):
            try:
                prover.open_chat(person.phone)
                present = prover.message_present(text)
            except Exception as exc:  # noqa: BLE001
                printer(f"[Messenger] {masked}: could not read the chat ({exc})")
                present = False
            if present:
                break
            if attempt < MAX_TRIES:
                printer(f"[Messenger] {masked}: not in the chat yet (try {attempt}/{MAX_TRIES}); re-sending")
                res = bridge.send(person.phone, text)
                if not res.get("ok"):
                    printer(f"[Messenger] {masked}: re-send failed ({res.get('error')})")
                sleep(5.0)

        shot_ok = prover.capture(proof_path)
        if present:
            verified += 1
            if excel_path:
                _write_excel_verified(excel_path, person.phone, "verified",
                                      str(proof_path) if shot_ok else "")
            printer(f"[Messenger] {masked}: verified in WhatsApp"
                    + ("" if shot_ok else " (screenshot unavailable)"))
        else:
            missing_phones.append(person.phone)
            if excel_path:
                _write_excel_verified(excel_path, person.phone, "missing",
                                      str(proof_path) if shot_ok else "")
            # Never downgrade the send itself; only the proof is missing.
            printer(f"[Messenger] {masked}: sent, but not confirmed in the chat after "
                    f"{MAX_TRIES} tries")

    if missing_phones:
        printer(f"[Messenger] Could not confirm {len(missing_phones)} chat(s): "
                + ", ".join(dialer.mask_phone(p) for p in missing_phones))

    return {
        "verified": verified,
        "missing": len(missing_phones),
        "missing_phones": missing_phones,
        "proof_dir": str(day_dir),
    }
