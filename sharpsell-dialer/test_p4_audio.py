"""Unit tests for P4 items 1-3: no physical-mic fallback, native rate resampling,
peak normalization (-3 dBFS, no clipping), and technical_failure handling.
"""

from __future__ import annotations

import json
import numpy as np

import dialer
import interactive_bridge as ib


def test_normalize_pcm16_float_to_minus3_dbfs_no_clipping():
    # Quiet sine wave (~0.05 peak)
    t = np.linspace(0, 0.2, 3200, False)
    samples = (0.05 * np.sin(2 * np.pi * 440 * t) * 32767.0).astype(np.int16)
    norm = ib.normalize_pcm16_float([samples.tobytes()], target_dbfs=-3.0)
    peak = float(np.max(np.abs(norm)))
    expected = 10.0 ** (-3.0 / 20.0)
    assert abs(peak - expected) < 0.01
    assert peak <= 1.0


def test_resample_pcm16_48k_to_16k():
    src = np.arange(4800, dtype=np.int16).tobytes()  # 0.1s at 48kHz
    dst = ib.resample_pcm16(src, 48000, 16000)
    arr = np.frombuffer(dst, dtype=np.int16)
    assert arr.size == 1600  # 0.1s at 16kHz


def test_no_silent_fallback_to_physical_mic(tmp_path, monkeypatch):
    class FakeSpeaker:
        def speak(self, text, output_device=None):
            pass

    class FakeRec:
        sample_rate = 16000

    class FailingSD:
        @staticmethod
        def query_devices(dev, kind=None):
            return {"default_samplerate": 48000.0}

        @staticmethod
        def RawInputStream(**kwargs):
            raise OSError("Virtual device unavailable")

    monkeypatch.setitem(__import__("sys").modules, "sounddevice", FailingSD)

    result_file = tmp_path / "result.json"
    session = ib.InteractiveSession(
        name="Asha",
        store="Store",
        modules="Pre Assessment",
        speaker=FakeSpeaker(),
        recognizer=FakeRec(),
        input_device=99,
        call_id="call_123",
        result_file=result_file,
    )
    ok = session.run_dialogue()
    assert ok is False
    data = json.loads(result_file.read_text(encoding="utf-8"))
    assert data["outcome"] == "technical_failure"
    assert data["failure_reason"] == "INPUT_DEVICE_FAILED"


def test_dialer_stops_campaign_on_technical_failure(tmp_path, monkeypatch):
    from test_p1_single_flight import SimBridgeProc, SimTransport, VirtualClock

    clock = VirtualClock()
    transport = SimTransport(clock, ring_duration=1.0, idle_after_hangup=0.5)
    people = [
        dialer.Person("One", "+919876543210", "StoreA"),
        dialer.Person("Two", "+919876543211", "StoreB"),
    ]

    def fake_popen(argv, env=None):
        return SimBridgeProc(
            clock, env=dict(env), duration_after_go=2.0, outcome="technical_failure",
        )

    monkeypatch.setattr(dialer.subprocess, "Popen", fake_popen)

    store = dialer.StateStore(tmp_path / "state.json")
    logger = dialer.CallLogger(tmp_path / "calls.log", echo=False)
    opts = dialer.Options(
        answer_timeout=10,
        poll_interval=0.5,
        between_calls=1,
        max_attempts=1,
        max_call_seconds=300,
        on_pickup="python interactive_bridge.py",
        runs_dir=str(tmp_path / "runs"),
        settle_seconds=0.0,
    )
    rc = dialer.run_campaign(
        people, transport, store, opts, logger,
        sleep=clock.sleep, monotonic=clock.monotonic,
    )
    assert rc == dialer.EXIT_ABORTED
    assert len(transport.dial_events) == 1  # stopped before dialing second person
