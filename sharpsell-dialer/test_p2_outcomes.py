"""Unit tests for P2: chunked greeting, early hangup % heard, result.json metrics,
new outcome semantics, and Excel columns.
"""

from __future__ import annotations

import json
import sys
from unittest.mock import MagicMock

import openpyxl

import dialer
import interactive_bridge as ib
from excel_tracker import update_excel_result


def test_play_pcm_chunked_stops_early_on_signal(monkeypatch):
    written = []

    class FakeOutStream:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def write(self, data):
            written.append(len(data))

    fake_sd = MagicMock()
    fake_sd.RawOutputStream = FakeOutStream
    monkeypatch.setitem(sys.modules, "sounddevice", fake_sd)

    # 1.0 second of 16kHz mono int16 = 32000 bytes; 200ms chunk = 6400 bytes (5 chunks)
    pcm = b"\x01\x00" * 16000
    calls = {"n": 0}

    def stop_after_two():
        calls["n"] += 1
        return calls["n"] > 3  # allow 2 chunks (400ms), stop before 3rd

    played, total, stopped = ib.play_pcm_chunked(
        16000, 1, pcm, chunk_ms=200, should_stop=stop_after_two,
    )
    assert stopped is True
    assert abs(total - 1.0) < 0.01
    assert abs(played - 0.4) < 0.05


def test_session_hangup_during_greeting_records_reminded_partial_or_full(tmp_path, monkeypatch):
    class FakeStream:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def start(self):
            pass

        def stop(self):
            pass

        def close(self):
            pass

    fake_sd = MagicMock()
    fake_sd.RawInputStream.return_value = FakeStream()
    monkeypatch.setitem(sys.modules, "sounddevice", fake_sd)

    class FakeSpeaker:
        def synthesize(self, text):
            # 1.0s PCM at 16kHz
            return (16000, 1, b"\x00\x00" * 16000)

        def play_pcm(self, sr, ch, pcm, output_device=None):
            pass

    class FakeRec:
        sample_rate = 16000

        def accept_waveform(self, data):
            return (False, "")

        def final_result(self):
            return ""

    # Simulate CRE hanging up at 30% of greeting
    def fake_chunked(sr, ch, pcm, output_device=None, chunk_ms=200, should_stop=None):
        sig_file.write_text("hangup", encoding="utf-8")
        if should_stop:
            should_stop()
        return (3.0, 10.0, True)

    monkeypatch.setattr(ib, "play_pcm_chunked", fake_chunked)

    sig_file = tmp_path / "signal.txt"
    sig_file.write_text("go", encoding="utf-8")
    result_file = tmp_path / "result.json"
    session = ib.InteractiveSession(
        name="Asha",
        store="Store",
        modules="Pre Assessment",
        speaker=FakeSpeaker(),
        recognizer=FakeRec(),
        wait_signal_file=sig_file,
        call_id="call_p2_1",
        result_file=result_file,
    )
    ok = session.run_dialogue()
    assert ok is False
    data = json.loads(result_file.read_text(encoding="utf-8"))
    assert data["outcome"] == "reminded_partial"
    assert data["percent_heard"] == 30.0
    assert data["greeting_seconds_played"] == 3.0
    assert data["greeting_total_seconds"] == 10.0
    assert data["ended_by"] == "cre_hung_up"
    for key in (
        "connected_at", "first_audio_from_cre_at", "greeting_started_at",
        "cre_spoke", "cre_text", "call_seconds", "hangup_at", "peak_audio_level",
    ):
        assert key in data


def test_state_store_reached_outcomes_and_technical_failure(tmp_path):
    store = dialer.StateStore(tmp_path / "state.json")
    for idx, status in enumerate((
        dialer.STATUS_REMINDED_PARTIAL,
        dialer.STATUS_REMINDED_FULL,
        dialer.STATUS_ISSUE_REPORTED,
        dialer.STATUS_ACKNOWLEDGED,
    )):
        p = dialer.Person(f"P{idx}", f"+91987654321{idx}", "Store")
        store.record_attempt(p, status)
        assert not store.eligible(p, max_attempts=5)

    tech_p = dialer.Person("Tech", "+919876543299", "Store")
    # A technical failure before the dial started is not a placed call.
    store.record_attempt(tech_p, dialer.STATUS_TECHNICAL_FAILURE, placed=False)
    assert store.attempts_today(tech_p) == 0
    assert store.eligible(tech_p, max_attempts=1)


def test_excel_writes_all_p2_columns(tmp_path):
    xlsx = tmp_path / "sheet.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Name", "Category", "Phone Number", "Store Name", "Pre Assessment"])
    ws.append(["Asha", "Pending", "9876543210", "Indiranagar", "Pending"])
    wb.save(xlsx)
    wb.close()

    ok = update_excel_result(
        xlsx,
        "+919876543210",
        "yes",
        timestamp="2026-12-07 10:15:00",
        transcript="AI: Hello\nCRE: Yes",
        call_outcome="reminded_full",
        reminded="Yes",
        message_heard_pct=85.0,
        seconds_heard=10.2,
        call_duration=18.5,
        ended_by="cre_hung_up",
        attempt_window="Morning",
        attempts_today=1,
        failure_reason="",
    )
    assert ok is True

    wb2 = openpyxl.load_workbook(xlsx)
    ws2 = wb2.active
    headers = [c.value for c in ws2[1]]
    row = {headers[i]: ws2.cell(row=2, column=i + 1).value for i in range(len(headers))}
    wb2.close()

    assert row["Call Timestamp"] == "2026-12-07 10:15:00"
    assert row["Call Response"] == "yes"
    assert row["Call Outcome"] == "reminded_full"
    assert row["Reminded"] == "Yes"
    assert row["Message Heard %"] == 85.0
    assert row["Seconds Heard"] == 10.2
    assert row["Call Duration (s)"] == 18.5
    assert row["Ended By"] == "cre_hung_up"
    assert row["Attempt Window"] == "Morning"
    assert row["Attempts Today"] == 1
    assert row["Call Transcript"] == "AI: Hello\nCRE: Yes"
    assert "Failure Reason" in headers
