"""Input loader reusing existing excel_tracker.py / dialer.py loaders."""

from __future__ import annotations

import csv
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import dialer
import excel_tracker


@dataclass(frozen=True)
class CRECandidate:
    cre_key: str
    name: str
    wa_contact: str
    phone: str
    store: str
    pending_modules: tuple[str, ...]
    last_call_outcome: str


def _load_state_outcomes(state_path: Path | None) -> dict[str, str]:
    if not state_path or not state_path.exists():
        return {}
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        return {
            phone: str(rec.get("status") or "")
            for phone, rec in data.get("people", {}).items()
        }
    except (OSError, json.JSONDecodeError):
        return {}


def _read_excel_overrides(xlsx_path: Path) -> tuple[dict[str, dict[str, str]], dict[str, str]]:
    """Read wa_contact override and Call Response / Call Outcome from Excel."""
    import openpyxl

    wb = openpyxl.load_workbook(str(xlsx_path), read_only=True, data_only=True)
    ws = wb.active
    rows = ws.iter_rows(values_only=True)
    hdr = next(rows, None)
    if not hdr:
        wb.close()
        return {}, {}

    hmap = {str(h or "").strip().lower(): i for i, h in enumerate(hdr)}
    mapped = {
        "name": hdr[hmap["name"]] if "name" in hmap else "col 0",
        "phone": hdr[hmap.get("phone number", hmap.get("phone", 2))] if ("phone number" in hmap or "phone" in hmap) else "col 2",
        "store": hdr[hmap.get("store name", hmap.get("store", 3))] if ("store name" in hmap or "store" in hmap) else "col 3",
        "wa_contact": hdr[hmap["wa_contact"]] if "wa_contact" in hmap else "(default = CRE name)",
        "last_call_outcome": hdr[hmap["call outcome"]] if "call outcome" in hmap else (
            hdr[hmap["call response"]] if "call response" in hmap else "(from dialer_state.json)"
        ),
    }

    col_phone = hmap.get("phone number", hmap.get("phone", 2))
    col_wa = hmap.get("wa_contact")
    col_outcome = hmap.get("call outcome")
    col_resp = hmap.get("call response")

    overrides: dict[str, dict[str, str]] = {}
    for row in rows:
        if not row or col_phone >= len(row):
            continue
        raw_p = row[col_phone]
        if raw_p is None:
            continue
        try:
            norm_p = dialer.normalize_phone(str(raw_p))
        except ValueError:
            continue
        wa = str(row[col_wa] or "").strip() if col_wa is not None and col_wa < len(row) else ""
        out = ""
        if col_outcome is not None and col_outcome < len(row) and row[col_outcome]:
            out = str(row[col_outcome]).strip()
        elif col_resp is not None and col_resp < len(row) and row[col_resp]:
            out = str(row[col_resp]).strip()
        overrides[norm_p] = {"wa_contact": wa, "outcome": out}
    wb.close()
    return overrides, mapped


def load_candidates(
    source_path: str | Path,
    state_path: str | Path | None = None,
    printer: Any = print,
) -> list[CRECandidate]:
    """Load CRE candidates from Excel (.xlsx) or CSV using existing dialer loaders."""
    p = Path(source_path)
    state_outcomes = _load_state_outcomes(Path(state_path) if state_path else None)
    candidates: list[CRECandidate] = []

    if p.suffix.lower() in (".xlsx", ".xlsm"):
        rows, _skipped = excel_tracker.load_pending_from_excel(p)
        overrides, mapped = _read_excel_overrides(p)
        printer(f"[Input] Mapped Excel columns: {mapped}")
        for r in rows:
            phone = r["phone"]
            ov = overrides.get(phone, {})
            wa_contact = ov.get("wa_contact") or r["name"]
            outcome = ov.get("outcome") or state_outcomes.get(phone, "not_connected")
            mods = tuple(m.strip() for m in r["pending_modules"].split(";") if m.strip())
            candidates.append(
                CRECandidate(
                    cre_key=phone,
                    name=r["name"],
                    wa_contact=wa_contact,
                    phone=phone,
                    store=r["store"],
                    pending_modules=mods,
                    last_call_outcome=outcome,
                )
            )
        return candidates

    # CSV path via dialer.load_pending_list + optional wa_contact / last_call_outcome columns
    people = dialer.load_pending_list(p)
    csv_extra: dict[str, dict[str, str]] = {}
    with p.open(newline="", encoding="utf-8-sig") as fh:
        reader = csv.DictReader(fh)
        fields = [f.strip().lower() for f in (reader.fieldnames or [])]
        printer(
            f"[Input] Mapped CSV columns: name=name, phone=phone, store=store, "
            f"pending_modules=pending_modules, "
            f"wa_contact={'wa_contact' if 'wa_contact' in fields else '(default = CRE name)'}, "
            f"last_call_outcome={'last_call_outcome' if 'last_call_outcome' in fields else '(from state)'}"
        )
        for row in reader:
            raw_p = (row.get("phone") or "").strip()
            if not raw_p:
                continue
            try:
                norm_p = dialer.normalize_phone(raw_p)
            except ValueError:
                continue
            csv_extra[norm_p] = {
                "wa_contact": (row.get("wa_contact") or "").strip(),
                "outcome": (row.get("last_call_outcome") or "").strip(),
            }

    for person in people:
        ex = csv_extra.get(person.phone, {})
        candidates.append(
            CRECandidate(
                cre_key=person.phone,
                name=person.name,
                wa_contact=ex.get("wa_contact") or person.name,
                phone=person.phone,
                store=person.store,
                pending_modules=tuple(person.pending_modules),
                last_call_outcome=ex.get("outcome") or state_outcomes.get(person.phone, "not_connected"),
            )
        )
    return candidates
