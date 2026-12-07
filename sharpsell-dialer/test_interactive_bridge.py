"""Unit tests for interactive_bridge.py and dialer.py two-way acknowledgement integration."""

from __future__ import annotations

import queue
import tempfile
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import dialer
from interactive_bridge import (
    AFFIRMATIVE_KEYWORDS,
    InteractiveSession,
    clean_tokens,
    compose_goodbye,
    compose_greeting,
    compose_reprompt,
    format_modules,
    has_affirmative,
)


# ---------------------------------------------------------------------------
# Formatting and Keyword Spotting Tests
# ---------------------------------------------------------------------------

def test_format_modules():
    assert format_modules("Module 1") == "Module 1"
    assert format_modules("Module 1; Module 2") == "Module 1 and Module 2"
    assert format_modules("Mod 1; Mod 2; Mod 3") == "Mod 1, Mod 2, and Mod 3"
    assert format_modules("") == "your assigned modules"


def test_compose_messages():
    greeting = compose_greeting("Asha Sharma", "Bandra West", "POS Module; Security")
    assert "Asha Sharma" in greeting
    assert "Cleo" in greeting
    assert "Bandra West" in greeting
    assert "POS Module and Security" in greeting
    assert "say Yes" in greeting

    reprompt = compose_reprompt("Asha Sharma")
    assert "Asha Sharma" in reprompt
    assert "say Yes" in reprompt

    goodbye = compose_goodbye("Asha Sharma")
    assert "Asha Sharma" in goodbye
    assert "thank you" in goodbye.lower()


@pytest.mark.parametrize("phrase", [
    "yes", "YES", "yeah", "yep", "yup",
    "haan", "HAAN", "haa",
    "ok", "okay", "OKAY", "sure",
    "theek hai", "theek", "understood", "done",
    "yes sir", "sure I will do it", "haan bilkul", "okay got it"
])
def test_has_affirmative_positive(phrase):
    assert has_affirmative(phrase) is True


@pytest.mark.parametrize("phrase", [
    "no", "nahi", "hello", "who is this", "call me later", "busy", "what training"
])
def test_has_affirmative_negative(phrase):
    assert has_affirmative(phrase) is False


# ---------------------------------------------------------------------------
# Interactive Session Tests with Mocks
# ---------------------------------------------------------------------------

class FakeSpeaker:
    def __init__(self):
        self.spoken = []

    def speak(self, text: str):
        self.spoken.append(text)


class FakeRecognizer:
    def __init__(self, responses: list[tuple[bool, str]], sample_rate: int = 16000):
        self.sample_rate = sample_rate
        self.responses = list(responses)
        self.call_count = 0

    def accept_waveform(self, data: bytes) -> tuple[bool, str]:
        if self.responses:
            return self.responses.pop(0)
        return False, ""

    def final_result(self) -> str:
        return ""


def test_session_acknowledged_first_turn(tmp_path):
    ack_file = tmp_path / "ack.txt"
    speaker = FakeSpeaker()
    # First audio chunk delivers "yes"
    recognizer = FakeRecognizer([(True, "yes")])

    session = InteractiveSession(
        name="Rohan Gupta",
        store="Indiranagar",
        modules="Onboarding",
        speaker=speaker,
        recognizer=recognizer,
        timeout=1.0,
        ack_file=ack_file,
    )

    # Mock RawInputStream to immediately push a dummy byte chunk into audio_q
    fake_stream = MagicMock()
    fake_stream.__enter__.return_value = fake_stream

    def fake_listen(audio_q, timeout):
        return True

    session._listen_for_affirmative = fake_listen
    success = session.run_dialogue()

    assert success is True
    assert ack_file.read_text(encoding="utf-8") == "acknowledged"
    assert any("Indiranagar" in s for s in speaker.spoken)
    assert any("thank you" in s.lower() for s in speaker.spoken)


def test_session_acknowledged_after_reprompt(tmp_path):
    ack_file = tmp_path / "ack.txt"
    speaker = FakeSpeaker()

    session = InteractiveSession(
        name="Pooja Verma",
        store="Connaught Place",
        modules="Fire Safety",
        speaker=speaker,
        recognizer=FakeRecognizer([]),
        timeout=1.0,
        ack_file=ack_file,
    )

    listen_calls = [False, True]  # False on first try, True on reprompt

    def fake_listen(audio_q, timeout):
        return listen_calls.pop(0)

    session._listen_for_affirmative = fake_listen
    success = session.run_dialogue()

    assert success is True
    assert ack_file.read_text(encoding="utf-8") == "acknowledged"
    assert any("Are you still there" in s for s in speaker.spoken)
    assert any("thank you" in s.lower() for s in speaker.spoken)


def test_session_interrupted_on_silence(tmp_path):
    ack_file = tmp_path / "ack.txt"
    speaker = FakeSpeaker()

    session = InteractiveSession(
        name="Amit Patel",
        store="Ahmedabad",
        modules="Sales 101",
        speaker=speaker,
        recognizer=FakeRecognizer([]),
        timeout=1.0,
        ack_file=ack_file,
    )

    def fake_listen(audio_q, timeout):
        return False

    session._listen_for_affirmative = fake_listen
    success = session.run_dialogue()

    assert success is False
    assert ack_file.read_text(encoding="utf-8") in ("reminded_partial", "reminded_full", "interrupted")
    assert any("Are you still there" in s for s in speaker.spoken)
    # Goodbye should NOT be spoken if interrupted
    assert not any("Goodbye" in s for s in speaker.spoken)


# ---------------------------------------------------------------------------
# Dialer Integration with Acknowledged vs Interrupted
# ---------------------------------------------------------------------------

def test_dialer_read_bridge_ack(tmp_path):
    ack_file = tmp_path / "ack.txt"

    # Ack acknowledged
    ack_file.write_text("acknowledged\n", encoding="utf-8")
    assert dialer.read_bridge_ack(str(ack_file), timeout=1) == "acknowledged"
    assert dialer.wait_bridge_ack(str(ack_file), timeout=1) is True

    # Ack ready
    ack_file.write_text("ready\n", encoding="utf-8")
    assert dialer.read_bridge_ack(str(ack_file), timeout=1) == "ready"
    assert dialer.wait_bridge_ack(str(ack_file), timeout=1) is True

    # Ack interrupted
    ack_file.write_text("interrupted\n", encoding="utf-8")
    assert dialer.read_bridge_ack(str(ack_file), timeout=1) == "interrupted"
    assert dialer.wait_bridge_ack(str(ack_file), timeout=1) is False


def test_dialer_state_store_acknowledged_eligibility(tmp_path):
    store = dialer.StateStore(tmp_path / "state.json")
    person = dialer.Person("Kiran", "+919876543210", "Store A", "Mod 1")

    # Acknowledged should block re-calling today
    store.record_attempt(person, dialer.STATUS_ACKNOWLEDGED)
    assert store.status(person) == dialer.STATUS_ACKNOWLEDGED
    assert store.eligible(person, max_attempts=2) is False

    # Reset allows calling again
    store.reset_person(person.phone)
    assert store.status(person) == dialer.STATUS_PENDING
    # But because 1 attempt was already logged today and max_attempts=2, still has 1 attempt left
    assert store.eligible(person, max_attempts=2) is True


def test_dialer_state_store_interrupted_eligibility(tmp_path):
    store = dialer.StateStore(tmp_path / "state.json")
    person = dialer.Person("Deepak", "+919876543211", "Store B", "Mod 2")

    # Interrupted counts as attempt but remains eligible if under max_attempts
    store.record_attempt(person, dialer.STATUS_INTERRUPTED)
    assert store.status(person) == dialer.STATUS_INTERRUPTED
    assert store.eligible(person, max_attempts=2) is True

    # If max_attempts reached, no longer eligible
    store.record_attempt(person, dialer.STATUS_INTERRUPTED)
    assert store.eligible(person, max_attempts=2) is False


def test_compose_issue_ack():
    from interactive_bridge import compose_issue_ack
    assert has_affirmative("not so sure") is False
    assert has_affirmative("no I have a login issue") is False
    assert has_affirmative("yes but my app is not working") is False
    msg = compose_issue_ack("Asha")
    assert "higher authorities" in msg.lower()
    assert "yes" in msg.lower()


def test_listen_for_response_detects_issue_and_ack():
    import queue
    from interactive_bridge import InteractiveSession

    class FakeRec:
        sample_rate = 16000
        def __init__(self, responses):
            self._responses = list(responses)
        def accept_waveform(self, data):
            if self._responses:
                return self._responses.pop(0)
            return False, ""
        def final_result(self):
            return ""

    # 1. Immediate 'yes' -> acknowledged
    s1 = InteractiveSession("Asha", "Store", "Mod", speaker=None, recognizer=FakeRec([(True, "yes")]))
    q1: queue.Queue[bytes] = queue.Queue()
    q1.put(b"\x00\x00" * 400)
    assert s1._listen_for_response(q1, timeout=0.5, silence_gap=0.1) == "acknowledged"

    # 2. Non-affirmative speech -> waits silence_gap then returns 'issue'
    s2 = InteractiveSession("Asha", "Store", "Mod", speaker=None, recognizer=FakeRec([(True, "my login is not working")]))
    q2: queue.Queue[bytes] = queue.Queue()
    q2.put(b"\x00\x00" * 400)
    assert s2._listen_for_response(q2, timeout=0.5, silence_gap=0.15) == "issue"

    # 3. Pure silence -> 'silence'
    s3 = InteractiveSession("Asha", "Store", "Mod", speaker=None, recognizer=FakeRec([]))
    q3: queue.Queue[bytes] = queue.Queue()
    assert s3._listen_for_response(q3, timeout=0.25, silence_gap=0.1) == "silence"


def test_record_issue_window_stops_on_hangup_signal(tmp_path):
    import queue
    from interactive_bridge import InteractiveSession

    sig_file = tmp_path / "signal.txt"
    sig_file.write_text("hangup", encoding="utf-8")

    class FakeRec:
        sample_rate = 16000
        def accept_waveform(self, data):
            return True, "login issue"
        def final_result(self):
            return ""

    s = InteractiveSession(
        "Asha", "Store", "Mod",
        speaker=None,
        recognizer=FakeRec(),
        wait_signal_file=sig_file,
    )
    q: queue.Queue[bytes] = queue.Queue()
    q.put(b"\x01\x00" * 400)
    chunks, vosk_text = s._record_issue_window(q, duration=10.0)
    # Should exit immediately on 'hangup' without waiting 10s
    assert chunks == []
    assert vosk_text == ""
