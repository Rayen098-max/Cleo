"""P1 simulation tests with a virtual clock: single-flight, Popen lifecycle,
per-call runs/<date>/<call_id>/ folders, >180s bridge calls, and ambiguity abort.
"""

from __future__ import annotations

import json
from pathlib import Path

import dialer


class VirtualClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += max(0.0, seconds)


class SimTransport(dialer.Transport):
    """Fake phone/WhatsApp transport that tracks concurrent active calls."""

    name = "whatsapp"

    def __init__(self, clock: VirtualClock, ring_duration: float = 2.0,
                 idle_after_hangup: float = 1.0,
                 post_pickup_state: str | None = None) -> None:
        self.clock = clock
        self.ring_duration = ring_duration
        self.idle_after_hangup = idle_after_hangup
        self.post_pickup_state = post_pickup_state
        self.active_calls: list[str] = []
        self.max_concurrent_calls = 0
        self.dial_events: list[tuple[float, str]] = []
        self.hangup_events: list[tuple[float, str]] = []
        self._current_phone: str | None = None
        self._dial_at: float = 0.0
        self._hangup_at: float | None = None

    def ensure_device(self) -> str:
        return "SimWhatsApp"

    def dial(self, phone: str) -> None:
        if self._current_phone is not None:
            raise AssertionError(
                f"Overlap! Dialed {phone} while {self._current_phone} is still active"
            )
        self._current_phone = phone
        self._dial_at = self.clock.monotonic()
        self._hangup_at = None
        self.active_calls.append(phone)
        self.max_concurrent_calls = max(self.max_concurrent_calls, len(self.active_calls))
        self.dial_events.append((self._dial_at, phone))

    def snapshot(self) -> dialer.CallSnapshot:
        now = self.clock.monotonic()
        if self._current_phone is None:
            return dialer.CallSnapshot(dialer.CALL_IDLE)
        if self._hangup_at is not None:
            if now - self._hangup_at >= self.idle_after_hangup:
                self.active_calls.clear()
                self._current_phone = None
                return dialer.CallSnapshot(dialer.CALL_IDLE)
            return dialer.CallSnapshot(
                dialer.CALL_ACTIVE,
                (dialer.LiveCall("ACTIVE", frozenset({self._current_phone})),),
            )
        if now - self._dial_at < self.ring_duration:
            return dialer.CallSnapshot(
                dialer.CALL_DIALING,
                (dialer.LiveCall("DIALING", frozenset({self._current_phone})),),
            )
        if self.post_pickup_state is not None:
            return dialer.CallSnapshot(self.post_pickup_state, (), note="simulated ambiguity")
        return dialer.CallSnapshot(
            dialer.CALL_ACTIVE,
            (dialer.LiveCall("ACTIVE", frozenset({self._current_phone})),),
        )

    def confirm_pickup(self, phone: str) -> bool:
        return self._current_phone == phone and self.post_pickup_state is None

    def end_own_call(self, phone: str) -> bool:
        if self._current_phone != phone:
            return False
        self._hangup_at = self.clock.monotonic()
        self.hangup_events.append((self._hangup_at, phone))
        return True


class SimBridgeProc:
    """Fake Popen handle controlled by VirtualClock."""

    def __init__(self, clock: VirtualClock, env: dict[str, str],
                 duration_after_go: float, outcome: str = "acknowledged",
                 write_wrong_call_id: bool = False) -> None:
        self.clock = clock
        self.env = env
        self.duration_after_go = duration_after_go
        self.outcome = outcome
        self.write_wrong_call_id = write_wrong_call_id
        self.started_at = clock.monotonic()
        self.go_at: float | None = None
        self.terminated = False
        self.killed = False
        self.returncode: int | None = None

    def poll(self) -> int | None:
        if self.returncode is not None:
            return self.returncode
        sig = Path(self.env["DIALER_SIGNAL_FILE"])
        if self.go_at is None and sig.exists():
            val = sig.read_text(encoding="utf-8").strip().lower()
            if val == "go":
                self.go_at = self.clock.monotonic()
            elif val == "abort":
                self.returncode = 1
                return self.returncode
        if self.go_at is not None and (self.clock.monotonic() - self.go_at) >= self.duration_after_go:
            res_path = Path(self.env["DIALER_RESULT_FILE"])
            res_path.parent.mkdir(parents=True, exist_ok=True)
            cid = "WRONG_STALE_ID" if self.write_wrong_call_id else self.env["DIALER_CALL_ID"]
            res_path.write_text(json.dumps({
                "call_id": cid,
                "phone": self.env["DIALER_PHONE"],
                "outcome": self.outcome,
                "transcript": f"Transcript for {self.env['DIALER_NAME']}",
            }), encoding="utf-8")
            self.returncode = 0
            return 0
        return None

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = -15

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9

    def wait(self, timeout: float | None = None) -> int:
        if self.returncode is None:
            self.returncode = 0
        return self.returncode


def test_p1_slow_bridge_over_180s_no_overlap_and_per_call_isolation(tmp_path, monkeypatch):
    clock = VirtualClock()
    transport = SimTransport(clock, ring_duration=2.0, idle_after_hangup=1.0)
    people = [
        dialer.Person("One", "+919876543210", "StoreA"),
        dialer.Person("Two", "+919876543211", "StoreB"),
        dialer.Person("Three", "+919876543212", "StoreC"),
    ]
    procs: list[SimBridgeProc] = []
    # Person 1 takes 210s (>180s!), Person 2 takes 200s, Person 3 takes 15s
    durations = [210.0, 200.0, 15.0]

    def fake_popen(argv, env=None):
        dur = durations[len(procs)]
        p = SimBridgeProc(clock, env=dict(env), duration_after_go=dur, outcome="acknowledged")
        procs.append(p)
        return p

    monkeypatch.setattr(dialer.subprocess, "Popen", fake_popen)

    store = dialer.StateStore(tmp_path / "state.json")
    logger = dialer.CallLogger(tmp_path / "calls.log", echo=False)
    opts = dialer.Options(
        answer_timeout=20,
        poll_interval=0.5,
        between_calls=15,
        max_attempts=1,
        max_call_seconds=300,
        on_pickup="python interactive_bridge.py",
        runs_dir=str(tmp_path / "runs"),
        settle_seconds=2.0,
    )

    rc = dialer.run_campaign(
        people, transport, store, opts, logger,
        sleep=clock.sleep, monotonic=clock.monotonic,
    )
    assert rc == dialer.EXIT_OK
    assert transport.max_concurrent_calls == 1
    assert len(transport.dial_events) == 3
    # Every call had its own unique call_id & folder, and all 3 succeeded despite >180s
    call_ids = [p.env["DIALER_CALL_ID"] for p in procs]
    assert len(set(call_ids)) == 3
    for person in people:
        assert store.status(person) == dialer.STATUS_ACKNOWLEDGED


def test_p1_rejects_mismatched_call_id_in_result_json(tmp_path, monkeypatch):
    clock = VirtualClock()
    transport = SimTransport(clock, ring_duration=1.0, idle_after_hangup=0.5)
    people = [dialer.Person("One", "+919876543210", "StoreA")]

    def fake_popen(argv, env=None):
        return SimBridgeProc(
            clock, env=dict(env), duration_after_go=5.0,
            outcome="acknowledged", write_wrong_call_id=True,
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
    assert rc == dialer.EXIT_OK
    # Mismatched call_id must NOT be accepted as acknowledged
    assert store.status(people[0]) == dialer.STATUS_HANDOFF_UNCONFIRMED


def test_p1_ambiguous_state_after_pickup_waits_60s_and_aborts_without_hangup(tmp_path, monkeypatch):
    clock = VirtualClock()

    class AmbiguousAfterPickupTransport(SimTransport):
        def __init__(self, clock: VirtualClock) -> None:
            super().__init__(clock, ring_duration=1.0)
            self._confirmed_once = False

        def snapshot(self) -> dialer.CallSnapshot:
            if not self._confirmed_once:
                return super().snapshot()
            return dialer.CallSnapshot(dialer.CALL_UNKNOWN, (), note="UI vanished")

        def confirm_pickup(self, phone: str) -> bool:
            if not self._confirmed_once and self._current_phone == phone:
                self._confirmed_once = True
                return True
            return False

    transport = AmbiguousAfterPickupTransport(clock)
    people = [
        dialer.Person("One", "+919876543210", "StoreA"),
        dialer.Person("Two", "+919876543211", "StoreB"),
    ]
    procs: list[SimBridgeProc] = []

    def fake_popen(argv, env=None):
        p = SimBridgeProc(clock, env=dict(env), duration_after_go=5.0, outcome="interrupted")
        procs.append(p)
        return p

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
    assert transport.hangup_events == []  # never hangs up an ambiguous call
    assert len(transport.dial_events) == 1  # second person never dialed
    assert clock.monotonic() >= 1060.0  # waited ~60s before aborting
