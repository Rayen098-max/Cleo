"""Unit tests for sharpsell_messenger_gui (FakeDriver, no real WhatsApp needed)."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

from sharpsell_messenger_gui.config import load_config
from sharpsell_messenger_gui.db import MessengerDB
from sharpsell_messenger_gui.eligibility import (
    build_message,
    check_candidate_eligibility,
    format_modules_list,
    is_within_window,
)
from sharpsell_messenger_gui.input_loader import CRECandidate
from sharpsell_messenger_gui.messenger import run_round
from sharpsell_messenger_gui.ui_driver import FakeDriver


def _make_csv(path: Path, rows: list[list[str]]) -> Path:
    lines = ["name,phone,store,pending_modules,wa_contact,last_call_outcome"]
    for r in rows:
        lines.append(",".join(r))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_message_builder_commas_and_over_five_modules():
    assert format_modules_list(["M1", "M2", "M3"]) == "M1, M2, M3"
    seven = ["M1", "M2", "M3", "M4", "M5", "M6", "M7"]
    assert format_modules_list(seven) == "M1, M2, M3, M4, M5 and 2 more"
    msg = build_message("Asha", seven)
    assert "Hi Asha, this is Rayen from The Sleep Company." in msg
    assert "M1, M2, M3, M4, M5 and 2 more" in msg


def test_eligibility_rules_3h_4_per_day_skip_and_window(tmp_path):
    cfg = load_config()
    db = MessengerDB(tmp_path / "messenger.db")
    skip_csv = tmp_path / "skip_list.csv"
    skip_csv.write_text("cre_key,reason\n+919876543219,opted out\n", encoding="utf-8")

    # Monday 11:00 -> inside Mon-Sat 09:30-20:00
    mon = datetime(2026, 12, 7, 11, 0)
    assert is_within_window(mon, cfg)[0] is True
    # Sunday 11:00 -> outside
    assert is_within_window(datetime(2026, 12, 6, 11, 0), cfg)[0] is False
    # Monday 20:30 -> outside
    assert is_within_window(datetime(2026, 12, 7, 20, 30), cfg)[0] is False

    cand = CRECandidate("+919876543210", "Asha", "Asha", "+919876543210", "Store1", ("WaveX",), "not_connected")
    assert check_candidate_eligibility(cand, db, cfg, mon, skip_csv)[0] is True

    # Blocked if last call was yes / acknowledged
    acked = CRECandidate("+919876543211", "Bala", "Bala", "+919876543211", "Store1", ("WaveX",), "acknowledged")
    assert check_candidate_eligibility(acked, db, cfg, mon, skip_csv)[0] is False

    # Blocked if on skip_list.csv
    skipped = CRECandidate("+919876543219", "Skip", "Skip", "+919876543219", "Store1", ("WaveX",), "not_connected")
    assert check_candidate_eligibility(skipped, db, cfg, mon, skip_csv)[0] is False

    # 3-hour gap rule
    db.record_send(
        ts=(mon - timedelta(hours=1)).isoformat(timespec="seconds"),
        cre_key=cand.cre_key, name=cand.name, store=cand.store,
        modules="WaveX", round_id="r1", status="sent",
    )
    ok_3h, reason_3h = check_candidate_eligibility(cand, db, cfg, mon, skip_csv)
    assert ok_3h is False and "3h" in reason_3h

    # 4-per-day rule (even if >3h apart, 4 sends today blocks 5th)
    db2 = MessengerDB(tmp_path / "m2.db")
    day_end = datetime(2026, 12, 7, 19, 30)
    for h in (9, 10, 11, 12):
        db2.record_send(
            ts=datetime(2026, 12, 7, h, 0).isoformat(timespec="seconds"),
            cre_key=cand.cre_key, name=cand.name, store=cand.store,
            modules="WaveX", round_id="r1", status="sent",
        )
    ok_4, reason_4 = check_candidate_eligibility(cand, db2, cfg, day_end, skip_csv)
    assert ok_4 is False and "daily limit" in reason_4
    db.close()
    db2.close()


def test_dry_run_never_presses_enter_and_logs_screenshots(tmp_path):
    cfg = load_config()
    cfg["limits"]["min_gap_seconds"] = 0.0
    cfg["limits"]["max_gap_seconds"] = 0.0
    db = MessengerDB(tmp_path / "messenger.db")
    csv_p = _make_csv(tmp_path / "cres.csv", [
        ["Asha", "9876543210", "StoreA", "WaveX", "Asha", "not_connected"],
        ["Bala", "9876543211", "StoreB", "Pillow", "Bala", "no_answer"],
        ["Chitra", "9876543212", "StoreC", "Chair", "Chitra", "busy"],
    ])
    driver = FakeDriver()
    rc = run_round(
        source_path=csv_p,
        config=cfg,
        db=db,
        driver=driver,
        live=False,
        base_dir=tmp_path,
        now_fn=lambda: datetime(2026, 12, 7, 11, 0),
        printer=lambda *_: None,
        countdown_seconds=0,
    )
    assert rc == 0
    # Enter is pressed once per CRE ONLY for opening the chat (Down -> Enter),
    # NEVER after pasting the message (followed by Ctrl+A, Delete instead)!
    for i, keys in enumerate(driver.key_events):
        if keys == ["enter"]:
            assert driver.key_events[i - 1] == ["down"]
    # 3 dry_run rows recorded in SQLite, each with an existing PNG screenshot
    rows = db.today_report("2026-12-07")
    assert len(rows) == 3
    assert all(r["status"] == "dry_run" for r in rows)
    assert all(Path(r["screenshot_path"]).exists() for r in rows)
    db.close()


def test_stop_file_halts_round_immediately(tmp_path):
    cfg = load_config()
    db = MessengerDB(tmp_path / "messenger.db")
    csv_p = _make_csv(tmp_path / "cres.csv", [
        ["Asha", "9876543210", "StoreA", "WaveX", "Asha", "not_connected"],
    ])
    (tmp_path / "STOP").write_text("stop", encoding="utf-8")
    driver = FakeDriver()
    rc = run_round(
        source_path=csv_p,
        config=cfg,
        db=db,
        driver=driver,
        live=False,
        base_dir=tmp_path,
        now_fn=lambda: datetime(2026, 12, 7, 11, 0),
        printer=lambda *_: None,
        countdown_seconds=0,
    )
    assert rc == 0
    assert db.today_report("2026-12-07") == []
    db.close()


def test_three_consecutive_skips_stops_round_and_ban_stops_immediately(tmp_path):
    cfg = load_config()
    cfg["limits"]["min_gap_seconds"] = 0.0
    cfg["limits"]["max_gap_seconds"] = 0.0
    db = MessengerDB(tmp_path / "messenger.db")
    csv_p = _make_csv(tmp_path / "cres.csv", [
        ["Asha", "9876543210", "StoreA", "WaveX", "Asha", "not_connected"],
        ["Bala", "9876543211", "StoreB", "Pillow", "Bala", "not_connected"],
        ["Chitra", "9876543212", "StoreC", "Chair", "Chitra", "not_connected"],
        ["Deepak", "9876543213", "StoreD", "WaveX", "Deepak", "not_connected"],
    ])
    # Header mismatch on all -> 3 consecutive skips stops before Deepak
    driver = FakeDriver(header_override={
        "+919876543210": "Wrong1",
        "+919876543211": "Wrong2",
        "+919876543212": "Wrong3",
    })
    rc = run_round(
        source_path=csv_p,
        config=cfg,
        db=db,
        driver=driver,
        live=False,
        base_dir=tmp_path,
        now_fn=lambda: datetime(2026, 12, 7, 11, 0),
        printer=lambda *_: None,
        countdown_seconds=0,
    )
    assert rc == 0
    rows = db.today_report("2026-12-07")
    assert len(rows) == 3
    assert all(r["status"] == "skipped" for r in rows)

    # Account warning stops immediately with rc == 2
    ban_driver = FakeDriver(alert_text="Your account has been temporarily banned")
    rc_ban = run_round(
        source_path=csv_p,
        config=cfg,
        db=db,
        driver=ban_driver,
        live=False,
        base_dir=tmp_path,
        now_fn=lambda: datetime(2026, 12, 7, 11, 0),
        printer=lambda *_: None,
        countdown_seconds=0,
    )
    assert rc_ban == 2
    db.close()
