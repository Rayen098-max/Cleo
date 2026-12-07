"""Unit tests for excel_tracker.py and dialer.py --excel integration."""

from __future__ import annotations

import openpyxl
import pytest

import dialer
from excel_tracker import load_pending_from_excel, update_excel_result


def _make_workbook(path):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    ws.append([
        "Name", "Designation", "Phone Number", "Store Name", "Manager Name",
        "Pre Assessment", "AI as a Trainer", "Post Assessment", "Category",
    ])
    ws.append([
        "Done Person", "CRE", "9876543210", "Done_Store", "Mgr",
        "Completed", "Completed", "Completed", "All Three Completed",
    ])
    ws.append([
        "Pending One", "CRE", "9113024065", "CityCentreMall_Mangalore", "Mgr",
        "Completed", "Completed", "Pending", "Pre + Trainer (no Post)",
    ])
    ws.append([
        "Pending All", "Store Manager", "8971524625", "SangameshwarNagar_Belgaum", "Mgr",
        "Pending", "Pending", "Pending", "Not Started",
    ])
    wb.save(str(path))
    wb.close()


def test_load_pending_from_excel_filters_completed(tmp_path):
    xlsx = tmp_path / "status.xlsx"
    _make_workbook(xlsx)

    pending, skipped = load_pending_from_excel(xlsx)
    assert skipped == ["Done Person"]
    assert len(pending) == 2
    assert pending[0]["name"] == "Pending One"
    assert pending[0]["phone"] == "+919113024065"
    assert pending[0]["store"] == "CityCentreMall Mangalore"
    assert pending[0]["pending_modules"] == "Post Assessment"

    assert pending[1]["name"] == "Pending All"
    assert pending[1]["pending_modules"] == "Pre Assessment; AI as a Trainer; Post Assessment"


def test_update_excel_result_writes_timestamp_and_response(tmp_path):
    xlsx = tmp_path / "status.xlsx"
    _make_workbook(xlsx)

    ok1 = update_excel_result(xlsx, "+919113024065", "yes", timestamp="2026-12-03 17:05:00")
    ok2 = update_excel_result(xlsx, "+918971524625", "d", timestamp="2026-12-03 17:06:00")
    assert ok1 is True
    assert ok2 is True

    wb = openpyxl.load_workbook(str(xlsx))
    ws = wb.active
    assert ws.cell(1, 10).value == "Call Timestamp"
    assert ws.cell(1, 11).value == "Call Response"
    assert ws.cell(3, 10).value == "2026-12-03 17:05:00"
    assert ws.cell(3, 11).value == "yes"
    assert ws.cell(4, 10).value == "2026-12-03 17:06:00"
    assert ws.cell(4, 11).value == "d"
    wb.close()

    # Re-loading should now skip Pending One since Call Response == 'yes'
    pending, skipped = load_pending_from_excel(xlsx)
    assert [p["name"] for p in pending] == ["Pending All"]
    assert "Pending One" in skipped


def test_dry_run_does_not_modify_excel(tmp_path):
    xlsx = tmp_path / "status.xlsx"
    _make_workbook(xlsx)

    rc = dialer.main([
        "run", "--excel", str(xlsx),
        "--state", str(tmp_path / "state.json"),
        "--log", str(tmp_path / "calls.log"),
        "--between-calls", "0",
    ])
    assert rc == 0

    wb = openpyxl.load_workbook(str(xlsx))
    ws = wb.active
    assert ws.max_column == 9  # untouched in dry-run
    wb.close()


def test_update_excel_result_writes_transcript_column(tmp_path):
    from interactive_bridge import format_call_transcript

    xlsx = tmp_path / "status.xlsx"
    _make_workbook(xlsx)

    file_txt, excel_txt = format_call_transcript(
        [
            ("AI", "Hello Pending One, please complete Post Assessment."),
            ("CRE", "Yes, my login was locked earlier, I will do it tonight."),
            ("AI", "Thank you!"),
        ],
        name="Pending One",
        phone="+919113024065",
        store="CityCentreMall Mangalore",
        outcome="acknowledged",
        timestamp="2026-12-03 18:35:00",
    )
    assert "Call Transcript - Pending One (+919113024065)" in file_txt
    assert "AI: Hello Pending One" in excel_txt
    assert "CRE: Yes, my login was locked earlier, I will do it tonight." in excel_txt

    ok = update_excel_result(
        xlsx,
        "+919113024065",
        "yes",
        timestamp="2026-12-03 18:35:00",
        transcript=excel_txt,
    )
    assert ok is True

    wb = openpyxl.load_workbook(str(xlsx))
    ws = wb.active
    assert ws.cell(1, 12).value == "Call Transcript"
    assert ws.cell(3, 12).value == excel_txt
    assert ws.cell(3, 12).alignment.wrap_text is True
    wb.close()


def test_load_pending_from_store_training_tracker_schema(tmp_path):
    xlsx = tmp_path / "Store_Training_Tracker.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Training Tracker"
    ws.append([
        "Name", "Designation", "Phone Number", "Email", "Store Name",
        "WaveX", "Pillow", "Chair", "FM Attach Mattress", "Price-First Chair", "Pillow Attach",
        "Modules Assigned", "Modules Done", "Modules Left",
    ])
    ws.append([
        "Pending User", "Store Manager", "9818773420", "a@b.com", "DwarkaSector12_Delhi",
        "Not started", "Post pending", "Done", "Not assigned", "Not assigned", "Not assigned",
        9, 3, None,
    ])
    ws.append([
        "Done User", "Store Manager", "9844494141", "c@d.com", "NehruNagar_Hubballi",
        "Done", "Done", "Done", "Not assigned", "Not assigned", "Not assigned",
        9, 9, 0,
    ])
    wb.save(xlsx)
    wb.close()

    pending, skipped = load_pending_from_excel(xlsx)
    assert len(pending) == 1
    assert pending[0]["phone"] == "+919818773420"
    assert pending[0]["store"] == "DwarkaSector12 Delhi"
    assert pending[0]["pending_modules"] == "WaveX; Pillow"
    assert "Done User" in skipped
