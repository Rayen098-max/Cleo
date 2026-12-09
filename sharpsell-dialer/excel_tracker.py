#!/usr/bin/env python3
"""Excel workbook integration for sharpsell-dialer.

Reads pending trainees from an Excel sheet (e.g. Training_Status-*.xlsx),
skips anyone marked 'All Three Completed' (or already responded 'yes'),
and writes back 'Call Timestamp' and 'Call Response' ('yes', 'nothing', or 'd')
after each call finishes.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any


def _digits(phone: str) -> str:
    d = "".join(ch for ch in str(phone) if ch.isdigit())
    return d[-10:] if len(d) >= 10 else d


def _normalize_indian(raw: Any) -> str:
    """Use the same cleaning rules as the dialer (one number, one key)."""
    if isinstance(raw, float) and raw.is_integer():
        raw = int(raw)
    from dialer import normalize_phone  # lazy: dialer imports this module too
    return normalize_phone(str(raw or ""))


def _header_map(ws: Any) -> dict[str, int]:
    headers: dict[str, int] = {}
    for col_idx, cell in enumerate(ws[1], start=1):
        val = str(cell.value or "").strip()
        if val:
            headers[val.lower()] = col_idx
    return headers


def load_pending_from_excel(xlsx_path: str | Path) -> tuple[list[dict[str, str]], list[str]]:
    """Return (pending_rows, skipped_names) from the Excel workbook.

    Each pending_row has keys: name, phone, store, pending_modules.
    """
    import openpyxl

    wb = openpyxl.load_workbook(str(xlsx_path), read_only=True, data_only=True)
    ws = wb.active
    rows_iter = ws.iter_rows(values_only=True)
    header_row = next(rows_iter, None)
    if not header_row:
        wb.close()
        return [], []

    hmap = {str(h or "").strip().lower(): idx for idx, h in enumerate(header_row)}
    col_name = hmap.get("name", 0)
    col_phone = hmap.get("phone number", hmap.get("phone", 2))
    col_store = hmap.get("store name", hmap.get("store", 3))
    col_pre = hmap.get("pre assessment")
    col_ai = hmap.get("ai as a trainer")
    col_post = hmap.get("post assessment")
    col_cat = hmap.get("category")
    col_resp = hmap.get("call response")
    col_modules_left = hmap.get("modules left")

    # Store_Training_Tracker.xlsx module columns (plus legacy Training_Status columns)
    legacy_module_cols = (
        ("Pre Assessment", col_pre),
        ("AI as a Trainer", col_ai),
        ("Post Assessment", col_post),
    )
    tracker_module_names = (
        "WaveX",
        "Pillow",
        "Chair",
        "FM Attach Mattress",
        "Price-First Chair",
        "Pillow Attach",
    )
    tracker_module_cols = [
        (label, hmap.get(label.lower()))
        for label in tracker_module_names
        if hmap.get(label.lower()) is not None
    ]
    active_module_cols = (
        [(label, idx) for label, idx in legacy_module_cols if idx is not None]
        or tracker_module_cols
    )
    done_or_unassigned = {"completed", "done", "not assigned", "n/a", "na"}

    pending: list[dict[str, str]] = []
    skipped: list[str] = []
    seen_phones: set[str] = set()

    for row in rows_iter:
        if not row or not row[col_name]:
            continue
        name = str(row[col_name]).strip()
        raw_phone = row[col_phone] if col_phone < len(row) else None
        if raw_phone is None or not str(raw_phone).strip():
            skipped.append(name)
            continue
        store = str(row[col_store] or "").strip().replace("_", " ")

        # Skip already completed
        cat = str(row[col_cat] or "").strip().lower() if col_cat is not None and col_cat < len(row) else ""
        if cat == "all three completed":
            skipped.append(name)
            continue

        # Skip if already responded 'yes' in sheet
        prev_resp = str(row[col_resp] or "").strip().lower() if col_resp is not None and col_resp < len(row) else ""
        if prev_resp == "yes":
            skipped.append(name)
            continue

        # Build list of pending modules
        mods: list[str] = []
        for label, cidx in active_module_cols:
            if cidx is not None and cidx < len(row):
                status = str(row[cidx] or "").strip().lower()
                if status and status not in done_or_unassigned:
                    mods.append(label)

        if not mods and cat:
            # If category says not completed but no individual pending column matched
            if "completed" in cat and "all" in cat:
                skipped.append(name)
                continue
            mods.append("SharpSell Training")

        if not mods and col_modules_left is not None and col_modules_left < len(row):
            left_val = row[col_modules_left]
            if isinstance(left_val, (int, float)) and left_val > 0:
                mods.append("SharpSell Training")

        if not mods:
            skipped.append(name)
            continue

        try:
            phone = _normalize_indian(raw_phone)
        except ValueError:
            skipped.append(name)
            continue
        if phone in seen_phones:
            continue
        seen_phones.add(phone)

        pending.append({
            "name": name,
            "phone": phone,
            "store": store,
            "pending_modules": "; ".join(mods),
        })

    wb.close()
    return pending, skipped


def update_excel_result(
    xlsx_path: str | Path,
    phone: str,
    response: str,
    timestamp: str | None = None,
    transcript: str | None = None,
    call_outcome: str | None = None,
    reminded: str | None = None,
    message_heard_pct: float | None = None,
    seconds_heard: float | None = None,
    call_duration: float | None = None,
    ended_by: str | None = None,
    attempt_window: str | None = None,
    attempts_today: int | None = None,
    failure_reason: str | None = None,
    call_placed: str | None = None,
    call_placed_at: str | None = None,
) -> bool:
    """Write Call Timestamp, Call Response, Call Outcome, Reminded, metrics,
    Call Transcript, Failure Reason, and the hard Call Placed signal to the
    matching Excel row."""
    import openpyxl
    from openpyxl.styles import Alignment
    from openpyxl.utils import get_column_letter

    path = Path(xlsx_path)
    wb = openpyxl.load_workbook(str(path))
    ws = wb.active
    hmap = _header_map(ws)

    col_phone = hmap.get("phone number", hmap.get("phone", 3))
    next_col = ws.max_column + 1

    def _ensure_col(header_name: str, width: int | None = None) -> int:
        nonlocal next_col
        idx = hmap.get(header_name.lower())
        if idx is None:
            idx = next_col
            ws.cell(row=1, column=idx, value=header_name)
            hmap[header_name.lower()] = idx
            next_col += 1
            if width is not None:
                ws.column_dimensions[get_column_letter(idx)].width = width
        return idx

    col_ts = _ensure_col("Call Timestamp")
    col_resp = _ensure_col("Call Response")
    col_transcript = _ensure_col("Call Transcript", width=65)
    col_outcome = _ensure_col("Call Outcome")
    col_reminded = _ensure_col("Reminded")
    col_pct = _ensure_col("Message Heard %")
    col_sec_heard = _ensure_col("Seconds Heard")
    col_dur = _ensure_col("Call Duration (s)")
    col_ended = _ensure_col("Ended By")
    col_win = _ensure_col("Attempt Window")
    col_att = _ensure_col("Attempts Today")
    col_fail = _ensure_col("Failure Reason")
    col_placed = _ensure_col("Call Placed")
    col_placed_at = _ensure_col("Call Placed At")

    target_digits = _digits(phone)
    ts_str = timestamp or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    updated = False

    for r_idx in range(2, ws.max_row + 1):
        cell_val = ws.cell(row=r_idx, column=col_phone).value
        if _digits(str(cell_val or "")) == target_digits:
            ws.cell(row=r_idx, column=col_ts, value=ts_str)
            ws.cell(row=r_idx, column=col_resp, value=response)
            if call_outcome is not None:
                ws.cell(row=r_idx, column=col_outcome, value=call_outcome)
            if reminded is not None:
                ws.cell(row=r_idx, column=col_reminded, value=reminded)
            if message_heard_pct is not None:
                ws.cell(row=r_idx, column=col_pct, value=message_heard_pct)
            if seconds_heard is not None:
                ws.cell(row=r_idx, column=col_sec_heard, value=seconds_heard)
            if call_duration is not None:
                ws.cell(row=r_idx, column=col_dur, value=call_duration)
            if ended_by is not None:
                ws.cell(row=r_idx, column=col_ended, value=ended_by)
            if attempt_window is not None:
                ws.cell(row=r_idx, column=col_win, value=attempt_window)
            if attempts_today is not None:
                ws.cell(row=r_idx, column=col_att, value=attempts_today)
            if call_placed is not None:
                ws.cell(row=r_idx, column=col_placed, value=call_placed)
            if call_placed_at is not None:
                ws.cell(row=r_idx, column=col_placed_at, value=call_placed_at)
            if transcript is not None:
                cell = ws.cell(row=r_idx, column=col_transcript, value=transcript)
                cell.alignment = Alignment(wrap_text=True, vertical="top")
            if failure_reason is not None:
                ws.cell(row=r_idx, column=col_fail, value=failure_reason)
            updated = True
            break

    if updated:
        wb.save(str(path))
    wb.close()
    return updated
