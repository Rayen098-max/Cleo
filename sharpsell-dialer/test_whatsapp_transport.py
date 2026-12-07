"""Unit tests for WhatsAppDesktopTransport and WhatsApp UI state parsing."""

from __future__ import annotations

from pathlib import Path

import pytest

import dialer
from whatsapp_transport import WhatsAppUIState, parse_whatsapp_ui_state


class FakeUIBackend:
    def __init__(self, states: list[WhatsAppUIState], click_call_ok: bool = True, click_end_ok: bool = True):
        self.states = list(states)
        self.click_call_ok = click_call_ok
        self.click_end_ok = click_end_ok
        self.opened_uris: list[str] = []
        self.end_clicks = 0
        self.call_clicks = 0

    def ensure_ready(self) -> str:
        return "WhatsApp"

    def open_uri(self, uri: str) -> None:
        self.opened_uris.append(uri)

    def click_voice_call(self, timeout: float = 8.0) -> bool:
        self.call_clicks += 1
        return self.click_call_ok

    def click_end_call(self) -> bool:
        self.end_clicks += 1
        return self.click_end_ok

    def inspect_state(self) -> WhatsAppUIState:
        if len(self.states) > 1:
            return self.states.pop(0)
        return self.states[0]


def test_parse_whatsapp_ui_state_variants():
    assert parse_whatsapp_ui_state(WhatsAppUIState(False, False))[0] == "unknown"
    assert parse_whatsapp_ui_state(WhatsAppUIState(True, False))[0] == "idle"
    assert parse_whatsapp_ui_state(WhatsAppUIState(True, False, has_call_window=True))[0] == "dialing"
    assert parse_whatsapp_ui_state(WhatsAppUIState(True, True, ("Calling...",)))[0] == "dialing"
    assert parse_whatsapp_ui_state(WhatsAppUIState(True, True, ("Ringing",)))[0] == "dialing"
    assert parse_whatsapp_ui_state(WhatsAppUIState(True, False, ("• In call",), has_call_window=True))[0] == "active"
    assert parse_whatsapp_ui_state(WhatsAppUIState(True, False, ("In call • Click to return",), has_call_window=True))[0] == "active"
    assert parse_whatsapp_ui_state(WhatsAppUIState(True, True, ("0:05",)))[0] == "active"
    assert parse_whatsapp_ui_state(WhatsAppUIState(True, True, ("Vaibhav", "01:23")))[0] == "active"


def test_whatsapp_transport_dial_confirm_and_hangup():
    backend = FakeUIBackend([
        WhatsAppUIState(True, False),  # initial idle
        WhatsAppUIState(True, True, ("Calling...",)),
        WhatsAppUIState(True, True, ("0:02",)),
        WhatsAppUIState(True, True, ("0:03",)),
        WhatsAppUIState(True, True, ("0:04",)),
    ])
    tr = dialer.WhatsAppDesktopTransport(backend=backend, sleep=lambda _: None)

    assert tr.snapshot().state == dialer.CALL_IDLE
    tr.dial("+917304736454")
    assert backend.opened_uris == ["whatsapp://send?phone=917304736454"]
    assert backend.call_clicks == 1

    assert tr.snapshot().state == dialer.CALL_DIALING
    assert tr.confirm_pickup("+917304736454") is True  # pops 0:02 -> ACTIVE
    assert tr.confirm_pickup("+919999999999") is False  # wrong number
    assert tr.end_own_call("+917304736454") is True
    assert backend.end_clicks == 1


def test_whatsapp_transport_raises_if_call_button_missing():
    backend = FakeUIBackend([WhatsAppUIState(True, False)], click_call_ok=False)
    tr = dialer.WhatsAppDesktopTransport(backend=backend, sleep=lambda _: None)
    with pytest.raises(RuntimeError, match="Voice Call button"):
        tr.dial("+917304736454")


def test_campaign_hangs_up_on_acknowledged_whatsapp_call(tmp_path, monkeypatch):
    ack_file = tmp_path / "ack.txt"

    def fake_hook(cmd, person, event, log, popen=None):
        if event == "pickup":
            ack_file.write_text("acknowledged", encoding="utf-8")
        return True

    monkeypatch.setattr(dialer, "run_hook", fake_hook)

    backend = FakeUIBackend([
        WhatsAppUIState(True, False),  # ensure_line_idle before campaign
        WhatsAppUIState(True, False),  # ensure_line_idle before dial
        WhatsAppUIState(True, True, ("Ringing",)),
        WhatsAppUIState(True, True, ("0:01",)),  # wait_for_answer -> ACTIVE
        WhatsAppUIState(True, True, ("0:02",)),  # confirm_pickup -> ACTIVE
        WhatsAppUIState(True, True, ("0:05",)),  # end_own_call -> not idle, clicks end
        WhatsAppUIState(True, False),            # monitor_call -> IDLE
    ])
    tr = dialer.WhatsAppDesktopTransport(backend=backend, sleep=lambda _: None)
    people = [dialer.Person("Vaibhav", "+917304736454", "Bandra Store", "Mod 1")]
    store = dialer.StateStore(tmp_path / "state.json")
    logger = dialer.CallLogger(tmp_path / "calls.log", echo=False)
    opts = dialer.Options(
        answer_timeout=10,
        poll_interval=0.0,
        between_calls=0,
        max_attempts=1,
        on_pickup="bridge",
        bridge_ack_file=str(ack_file),
        bridge_ack_timeout=5,
    )

    rc = dialer.run_campaign(people, tr, store, opts, logger, sleep=lambda _: None)
    assert rc == 0
    assert store.status(people[0]) == dialer.STATUS_ACKNOWLEDGED
    assert backend.end_clicks == 1


def test_cli_live_whatsapp_requires_allowlist(tmp_path):
    csv_path = tmp_path / "list.csv"
    csv_path.write_text("name,phone,store,pending_modules\nA,+917304736454,S,M\n", encoding="utf-8")
    rc = dialer.main(["run", "--list", str(csv_path), "--live", "--transport", "whatsapp"])
    assert rc == 1


def test_prewarm_signal_file_go_and_abort(tmp_path, monkeypatch):
    sig_file = tmp_path / "signal.txt"
    ack_file = tmp_path / "ack.txt"
    seen_signals = []

    def fake_hook(cmd, person, event, log, popen=None, signal_file=None):
        if cmd is None:
            return False
        seen_signals.append(signal_file)
        ack_file.write_text("acknowledged", encoding="utf-8")
        return True

    monkeypatch.setattr(dialer, "run_hook", fake_hook)

    backend = FakeUIBackend([
        WhatsAppUIState(True, False),  # ensure_line_idle
        WhatsAppUIState(True, False),  # ensure_line_idle before dial
        WhatsAppUIState(True, True, ("0:01",)),  # wait_for_answer -> ACTIVE
        WhatsAppUIState(True, True, ("0:02",)),  # end_own_call
        WhatsAppUIState(True, False),            # monitor_call -> IDLE
    ])
    tr = dialer.WhatsAppDesktopTransport(backend=backend, sleep=lambda _: None)
    people = [dialer.Person("Vaibhav", "+918767467832", "Bandra Store", "Mod 1")]
    store = dialer.StateStore(tmp_path / "state.json")
    logger = dialer.CallLogger(tmp_path / "calls.log", echo=False)
    opts = dialer.Options(
        answer_timeout=10,
        poll_interval=0.0,
        between_calls=0,
        max_attempts=1,
        on_pickup="bridge",
        bridge_ack_file=str(ack_file),
        bridge_ack_timeout=5,
        bridge_signal_file=str(sig_file),
    )

    rc = dialer.run_campaign(people, tr, store, opts, logger, sleep=lambda _: None)
    assert rc == 0
    assert seen_signals == [str(sig_file)]
    assert sig_file.read_text(encoding="utf-8") == "go"
    assert store.status(people[0]) == dialer.STATUS_ACKNOWLEDGED


def test_parse_whatsapp_screen_status_unavailable_and_ringing():
    st_ring, note_ring = parse_whatsapp_ui_state(
        WhatsAppUIState(True, False, ("Ringing",), has_call_window=True)
    )
    assert st_ring == "dialing"
    assert "ringing" in note_ring

    st_unavail, note_unavail = parse_whatsapp_ui_state(
        WhatsAppUIState(True, False, ("Unavailable",), has_call_window=True)
    )
    assert st_unavail == "idle"
    assert "unavailable" in note_unavail

    st_invalid, _ = parse_whatsapp_ui_state(
        WhatsAppUIState(True, False, ("Phone number shared via url is invalid.",))
    )
    assert st_invalid == "idle"


def test_literal_call_wav_saved_in_recordings_dir(tmp_path):
    import interactive_bridge as ib

    rec_dir = tmp_path / "recordings"

    class FakeSpeaker:
        def speak(self, text, output_device=None):
            pass

    class FakeRec:
        sample_rate = 16000

        def accept_waveform(self, data):
            return (False, "")

        def final_result(self):
            return ""

    session = ib.InteractiveSession(
        name="Saksham",
        store="Store",
        modules="WaveX",
        speaker=FakeSpeaker(),
        recognizer=FakeRec(),
        phone="+919818773420",
        recordings_dir=rec_dir,
    )
    session._full_call_chunks = [b"\x10\x00" * 1600]
    session._save_transcript([("AI", "Hello")], [], 16000, "reminded_full")
    wavs = list(rec_dir.glob("*.wav"))
    txts = list(rec_dir.glob("*.txt"))
    assert len(wavs) == 1
    assert len(txts) == 1
