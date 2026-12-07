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
    d = _digits(str(raw or ""))
    if len(d) != 10 or d[0] not in "6789":
        raise ValueError(f"invalid Indian mobile number in Excel: {raw!r}")
    return "+91" + d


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
        for label, cidx in (
            ("Pre Assessment", col_pre),
            ("AI as a Trainer", col_ai),
            ("Post Assessment", col_post),
        ):
            if cidx is not None and cidx < len(row):
                status = str(row[cidx] or "").strip().lower()
                if status and status != "completed":
                    mods.append(label)

        if not mods and cat:
            # If category says not completed but no individual pending column matched
            if "completed" in cat and "all" in cat:
                skipped.append(name)
                continue
            mods.append("SharpSell Training")

        if not mods:
            skipped.append(name)
            continue

        phone = _normalize_indian(raw_phone)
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
) -> bool:
    """Write Call Timestamp, Call Response, and optional Call Transcript to the Excel row."""
    import openpyxl
    from openpyxl.styles import Alignment
    from openpyxl.utils import get_column_letter

    path = Path(xlsx_path)
    wb = openpyxl.load_workbook(str(path))
    ws = wb.active
    hmap = _header_map(ws)

    col_phone = hmap.get("phone number", hmap.get("phone", 3))
    col_ts = hmap.get("call timestamp")
    col_resp = hmap.get("call response")
    col_transcript = hmap.get("call transcript")

    next_col = ws.max_column + 1
    if col_ts is None:
        col_ts = next_col
        ws.cell(row=1, column=col_ts, value="Call Timestamp")
        next_col += 1
    if col_resp is None:
        col_resp = next_col
        ws.cell(row=1, column=col_resp, value="Call Response")
        next_col += 1
    if transcript is not None and col_transcript is None:
        col_transcript = next_col
        ws.cell(row=1, column=col_transcript, value="Call Transcript")
        col_letter = get_column_letter(col_transcript)
        ws.column_dimensions[col_letter].width = 65

    target_digits = _digits(phone)
    ts_str = timestamp or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    updated = False

    for r_idx in range(2, ws.max_row + 1):
        cell_val = ws.cell(row=r_idx, column=col_phone).value
        if _digits(str(cell_val or "")) == target_digits:
            ws.cell(row=r_idx, column=col_ts, value=ts_str)
            ws.cell(row=r_idx, column=col_resp, value=response)
            if transcript is not None and col_transcript is not None:
                cell = ws.cell(row=r_idx, column=col_transcript, value=transcript)
                cell.alignment = Alignment(wrap_text=True, vertical="top")
            updated = True
            break

    if updated:
        wb.save(str(path))
    wb.close()
    return updated
