"""Unit tests for P6: short/full greeting, says_done flag, tightened has_affirmative,
and no duplicate play_wav_file definition.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import MagicMock

import interactive_bridge as ib


def test_compose_greeting_short_and_full():
    full = ib.compose_greeting("Asha", "Indiranagar", "Pre Assessment", style="full")
    short = ib.compose_greeting("Asha", "Indiranagar", "Pre Assessment", style="short")
    assert len(short) < len(full)
    assert "Asha" in short
    assert "Indiranagar" in short


def test_has_affirmative_rejects_short_noise_and_low_confidence():
    assert ib.has_affirmative("ha") is False
    assert ib.has_affirmative("na") is False
    assert ib.has_affirmative("haan") is True
    assert ib.has_affirmative("yes", word_confidences=[0.3]) is False
    assert ib.has_affirmative("yes", word_confidences=[0.85]) is True
    assert ib.has_affirmative("yes okay", word_confidences=[0.55, 0.55]) is True


def test_done_keyword_sets_says_done_true(tmp_path, monkeypatch):
    class FakeStream:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

    fake_sd = MagicMock()
    fake_sd.RawInputStream.return_value = FakeStream()
    monkeypatch.setitem(sys.modules, "sounddevice", fake_sd)

    class FakeSpeaker:
        def speak(self, text, output_device=None):
            pass

    class FakeRec:
        sample_rate = 16000
        last_confidences = [0.95]

        def accept_waveform(self, data):
            return (True, "done")

        def final_result(self):
            return ""

    result_file = tmp_path / "result.json"
    session = ib.InteractiveSession(
        name="Asha",
        store="Store",
        modules="Pre Assessment",
        speaker=FakeSpeaker(),
        recognizer=FakeRec(),
        timeout=1.0,
        call_id="call_done",
        result_file=result_file,
    )

    def fake_listen(audio_q, timeout):
        session._last_turn_vosk = ["done"]
        session._last_turn_chunks = [b"\x00\x00" * 400]
        return True

    session._listen_for_affirmative = fake_listen
    ok = session.run_dialogue()
    assert ok is True
    data = json.loads(result_file.read_text(encoding="utf-8"))
    assert data["outcome"] == "acknowledged"
    assert data["says_done"] is True


def test_no_duplicate_play_wav_file():
    src = Path(ib.__file__).read_text(encoding="utf-8")
    assert src.count("def play_wav_file(") == 1
