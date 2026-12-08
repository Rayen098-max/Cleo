"""Unit tests for Problems 1-6: 40s ring wait, re-dial loop (0 never_attempted),
watchdog recovery from stuck call, and messenger non-pickup + proof saving.
"""

from __future__ import annotations

import random
from datetime import datetime
from pathlib import Path

import dialer
import messenger
from test_p1_single_flight import SimBridgeProc, SimTransport, VirtualClock


def test_ring_wait_never_under_40s():
    opts = dialer.Options()
    assert opts.answer_timeout == 40
    assert opts.between_calls == 10

    clock = VirtualClock(start=0.0)
    # Rings forever (never answers, never drops)
    transport = SimTransport(clock, ring_duration=999.0)
    person = dialer.Person("Asha", "+919876543210", "StoreA")
    transport.dial(person.phone)

    res = dialer.wait_for_answer(
        transport, person, opts, lambda *_: None,
        sleep=clock.sleep, monotonic=clock.monotonic,
    )
    assert res == dialer.STATUS_NO_ANSWER
    # Hangup must NOT happen before 40s
    assert len(transport.hangup_events) == 1
    assert transport.hangup_events[0][0] >= 40.0


def test_redial_loop_ends_with_zero_never_attempted(tmp_path, monkeypatch):
    clock = VirtualClock()
    people = [
        dialer.Person("One", "+919876543210", "S1"),
        dialer.Person("Two", "+919876543211", "S2"),
    ]
    dial_counts = {p.phone: 0 for p in people}

    class FlakyFirstDialTransport(SimTransport):
        def dial(self, phone: str) -> None:
            dial_counts[phone] += 1
            if phone == people[0].phone and dial_counts[phone] == 1:
                raise RuntimeError("transient dial glitch")
            super().dial(phone)

    transport = FlakyFirstDialTransport(clock, ring_duration=1.0, idle_after_hangup=0.5)

    def fake_popen(argv, env=None):
        return SimBridgeProc(clock, env=dict(env), duration_after_go=2.0, outcome="acknowledged")

    monkeypatch.setattr(dialer.subprocess, "Popen", fake_popen)

    store = dialer.StateStore(tmp_path / "s.json")
    logger = dialer.CallLogger(tmp_path / "c.log", echo=False)
    opts = dialer.Options(
        answer_timeout=40,
        poll_interval=0.5,
        between_calls=0,
        max_attempts=2,
        cooldown_minutes=0,
        on_pickup="python interactive_bridge.py",
        runs_dir=str(tmp_path / "runs"),
        settle_seconds=0.0,
    )
    rc = dialer.run_campaign(
        people, transport, store, opts, logger,
        sleep=clock.sleep, monotonic=clock.monotonic,
    )
    assert rc == dialer.EXIT_OK
    summary = dialer.print_final_summary(people, store, logger, 10.0)
    assert summary["never_attempted"] == 0
    assert summary["answered"] == 2


def test_watchdog_recovers_from_stuck_call(tmp_path, monkeypatch):
    clock = VirtualClock()
    transport = SimTransport(clock, ring_duration=1.0, idle_after_hangup=0.5)
    people = [
        dialer.Person("Stuck", "+919876543210", "S1"),
        dialer.Person("Next", "+919876543211", "S2"),
    ]
    procs: list[SimBridgeProc] = []

    def fake_popen(argv, env=None):
        # First bridge hangs for 9999s (stuck!), second finishes in 2s
        dur = 9999.0 if len(procs) == 0 else 2.0
        p = SimBridgeProc(clock, env=dict(env), duration_after_go=dur, outcome="acknowledged")
        procs.append(p)
        return p

    monkeypatch.setattr(dialer.subprocess, "Popen", fake_popen)

    store = dialer.StateStore(tmp_path / "s.json")
    logger = dialer.CallLogger(tmp_path / "c.log", echo=False)
    opts = dialer.Options(
        answer_timeout=40,
        poll_interval=0.5,
        between_calls=0,
        max_attempts=1,
        max_call_seconds=300,
        call_watchdog_seconds=15,
        on_pickup="python interactive_bridge.py",
        runs_dir=str(tmp_path / "runs"),
        settle_seconds=0.0,
    )
    rc = dialer.run_campaign(
        people, transport, store, opts, logger,
        sleep=clock.sleep, monotonic=clock.monotonic,
    )
    assert rc == dialer.EXIT_OK
    assert procs[0].terminated is True  # watchdog terminated stuck bridge
    assert store.status(people[1]) == dialer.STATUS_ACKNOWLEDGED  # moved to next number


class FakeWABridge:
    def __init__(self, fail_first_for: set[str] | None = None) -> None:
        self.sent: list[tuple[str, str]] = []
        self.fail_first_for = set(fail_first_for or set())
        self.proofs: list[Path] = []

    def send(self, phone: str, text: str) -> dict:
        self.sent.append((phone, text))
        if phone in self.fail_first_for:
            self.fail_first_for.remove(phone)
            return {"ok": False, "error": "transient_send_error"}
        return {"ok": True, "message_id": f"m_{phone[-4:]}", "tick_state": "delivered"}

    def proof(self, phone: str, message_id: str, out_path: Path) -> dict:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(b"PNG_FAKE_PROOF")
        self.proofs.append(out_path)
        return {"ok": True, "tick_state": "delivered", "screenshot_path": str(out_path)}


def test_messenger_only_for_non_pickups_and_saves_proof(tmp_path):
    store = dialer.StateStore(tmp_path / "state.json")
    p_ack = dialer.Person("Acked", "+919876543210", "S1", ("WaveX",))
    p_no = dialer.Person("Missed", "+919876543211", "S2", ("Pillow",))
    p_fail = dialer.Person("Failed", "+919876543212", "S3", ("Chair",))

    store.record_attempt(p_ack, dialer.STATUS_ACKNOWLEDGED)
    store.record_attempt(p_no, dialer.STATUS_NO_ANSWER)
    store.record_attempt(p_fail, dialer.STATUS_FAILED)

    # Dry-run first
    dry_counts = messenger.run_after_dialer(
        people=[p_ack, p_no, p_fail],
        store=store,
        live=False,
        proofs_dir=tmp_path / "proofs",
        state_path=tmp_path / "mstate.json",
        printer=lambda *_: None,
    )
    assert dry_counts["dry_run"] == 2  # only Missed + Failed, never Acked

    # Live with FakeWABridge (retries Failed once after transient error)
    fake_bridge = FakeWABridge(fail_first_for={p_fail.phone})
    sleeps: list[float] = []
    live_counts = messenger.run_after_dialer(
        people=[p_ack, p_no, p_fail],
        store=store,
        live=True,
        proofs_dir=tmp_path / "proofs",
        state_path=tmp_path / "mstate.json",
        bridge=fake_bridge,
        sleep=sleeps.append,
        rng=random.Random(1),
        now_fn=lambda: datetime(2026, 12, 8, 12, 0, 0),
        printer=lambda *_: None,
    )
    assert live_counts["sent"] == 2
    assert p_ack.phone not in [ph for ph, _ in fake_bridge.sent]
    assert len(fake_bridge.proofs) == 2
    assert all(p.exists() for p in fake_bridge.proofs)
    # Proof filename has masked number and timestamp
    assert all("xxxxx" in p.name and "20261208_120000" in p.name for p in fake_bridge.proofs)
    # Random 20-60s delay between messages (ban protection, never shortened)
    assert any(20.0 <= s <= 60.0 for s in sleeps)
