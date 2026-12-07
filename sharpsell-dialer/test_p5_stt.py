"""Unit tests for P4 (remaining items 4-7) and P5 (STT provider chain)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta

import numpy as np

import dialer
import interactive_bridge as ib
import stt_providers as stt


def test_extract_speech_pcm_reason_codes_and_vad_trimming():
    # Empty -> NO_AUDIO_CAPTURED
    pcm, pk, rms, err = stt.extract_speech_pcm([], sample_rate=16000)
    assert pcm == b""
    assert err == "NO_AUDIO_CAPTURED"

    # Quiet -> AUDIO_TOO_QUIET (peak=...)
    quiet = (np.ones(4000, dtype=np.int16) * 10).tobytes()
    pcm, pk, rms, err = stt.extract_speech_pcm([quiet], sample_rate=16000)
    assert pcm == b""
    assert err.startswith("AUDIO_TOO_QUIET (peak=")

    # 2s silence + 0.2s speech + 2s silence -> trimmed with 300ms padding
    sil = np.zeros(32000, dtype=np.int16)  # 2.0s
    t = np.linspace(0, 0.2, 3200, False)
    speech = (0.5 * np.sin(2 * np.pi * 440 * t) * 32767).astype(np.int16)
    full = np.concatenate([sil, speech, sil]).tobytes()
    pcm, pk, rms, err = stt.extract_speech_pcm([full], sample_rate=16000, pad_ms=300)
    assert err == ""
    # Kept audio should be ~0.8s (0.2s speech + 0.3s before + 0.3s after), much shorter than 4.2s
    assert len(pcm) < len(full) * 0.4


def test_groq_429_retry_and_key_rotation_then_fallback(tmp_path, monkeypatch):
    wav = stt.save_pcm16_wav(tmp_path / "turn1_cre.wav", b"\x10\x00" * 4000, 16000)
    monkeypatch.setenv("GROQ_API_KEYS", "key_one,key_two")
    sleeps: list[float] = []
    calls: list[str] = []

    def fake_post(url, api_key, wav_bytes, filename, model, prompt):
        calls.append(api_key)
        if api_key == "key_one":
            return 429, {"retry-after": "2"}, '{"error":"rate_limit"}'
        return 200, {}, json.dumps({"text": "Haan yes login issue", "language": "en"})

    txt, lang, provider, err = stt.transcribe(
        wav, fallback_text="yes", groq_post=fake_post, sleep=sleeps.append,
    )
    assert txt == "Haan yes login issue"
    assert provider == f"groq/{stt.GROQ_MODEL}"
    assert err == ""
    # key_one tried twice (429 + retry), then rotated to key_two
    assert calls == ["key_one", "key_one", "key_two"]
    assert sleeps == [2.0]


def test_fallback_to_vosk_low_confidence_when_groq_and_whisper_fail(tmp_path, monkeypatch):
    wav = stt.save_pcm16_wav(tmp_path / "issue.wav", b"\x10\x00" * 4000, 16000)
    monkeypatch.setenv("GROQ_API_KEYS", "bad_key")
    monkeypatch.setattr(stt, "_get_local_whisper_model", lambda *_a: (None, "MODEL_LOAD_FAILED"))

    def fake_post(url, api_key, wav_bytes, filename, model, prompt):
        return 401, {}, '{"error":"unauthorized"}'

    txt, lang, provider, err = stt.transcribe(
        wav, fallback_text="okay yes", groq_post=fake_post, sleep=lambda _: None,
    )
    assert txt == "okay yes"
    assert provider == "vosk (low confidence)"
    assert err == ""

    # No fallback text -> returns reason code
    txt2, lang2, provider2, err2 = stt.transcribe(
        wav, fallback_text="", groq_post=fake_post, sleep=lambda _: None,
    )
    assert txt2 == ""
    assert err2 in ("PROVIDER_ERROR", "MODEL_LOAD_FAILED")


def test_cleanup_old_runs_14_days(tmp_path):
    runs = tmp_path / "runs"
    now = datetime(2026, 12, 7, 12, 0)
    old_dir = runs / (now - timedelta(days=15)).strftime("%Y-%m-%d") / "call_old"
    keep_dir = runs / (now - timedelta(days=5)).strftime("%Y-%m-%d") / "call_new"
    old_dir.mkdir(parents=True)
    keep_dir.mkdir(parents=True)

    removed = dialer.cleanup_old_runs(runs, max_age_days=14, now=now)
    assert removed == 1
    assert not old_dir.parent.exists()
    assert keep_dir.exists()


def test_format_call_transcript_includes_stt_provider_header():
    file_txt, excel_txt = ib.format_call_transcript(
        [("AI", "Hello"), ("CRE", "Yes")],
        name="Asha",
        provider="groq/whisper-large-v3-turbo",
    )
    assert excel_txt.startswith("[STT: groq/whisper-large-v3-turbo]\n")
    assert "STT: groq/whisper-large-v3-turbo" in file_txt
