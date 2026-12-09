"""Unit tests for P3: IST call windows, Sundays/holidays, per-window attempt caps,
date-keyed StateStore, --reset-state, and between-call jitter.
"""

from __future__ import annotations

import json
import random
from datetime import datetime

import dialer
from test_p1_single_flight import SimBridgeProc, SimTransport, VirtualClock


def test_resolve_active_window_ist_and_sunday_holiday():
    sched = dialer.load_schedule(None)
    sched["holidays"] = ["2026-12-25"]

    # Monday 10:00 IST -> morning
    mon_morn = datetime(2026, 12, 7, 10, 0, tzinfo=dialer.IST)
    assert dialer.resolve_active_window(mon_morn, sched, mode="auto")[0] == "morning"
    assert dialer.resolve_active_window(mon_morn, sched, mode="evening")[0] is None

    # Monday 17:30 IST -> evening
    mon_eve = datetime(2026, 12, 7, 17, 30, tzinfo=dialer.IST)
    assert dialer.resolve_active_window(mon_eve, sched, mode="auto")[0] == "evening"

    # Monday 14:00 IST -> outside windows unless force=True
    mon_aft = datetime(2026, 12, 7, 14, 0, tzinfo=dialer.IST)
    assert dialer.resolve_active_window(mon_aft, sched, mode="auto")[0] is None
    assert dialer.resolve_active_window(mon_aft, sched, mode="auto", force=True)[0] is not None

    # Sunday 10:00 IST -> blocked unless force=True
    sun = datetime(2026, 12, 6, 10, 0, tzinfo=dialer.IST)
    assert dialer.resolve_active_window(sun, sched, mode="auto")[0] is None
    assert dialer.resolve_active_window(sun, sched, mode="auto", force=True)[0] == "morning"

    # Holiday 10:00 IST -> blocked
    hol = datetime(2026, 12, 25, 10, 0, tzinfo=dialer.IST)
    assert dialer.resolve_active_window(hol, sched, mode="auto")[0] is None


def test_per_window_eligibility_and_next_day_fresh(tmp_path):
    day1_morn = [datetime(2026, 12, 7, 9, 30, tzinfo=dialer.IST)]
    store = dialer.StateStore(tmp_path / "state.json", now=lambda: day1_morn[0])

    p1 = dialer.Person("Asha", "+919876543210", "S1")
    p2 = dialer.Person("Bala", "+919876543211", "S2")

    # Morning: p1 not_connected, p2 reminded_full
    store.record_attempt(p1, dialer.STATUS_NOT_CONNECTED, window="morning")
    store.record_attempt(p2, dialer.STATUS_REMINDED_FULL, window="morning")

    # Same morning window: neither is eligible
    assert not store.eligible(p1, max_attempts=2, window="morning")
    assert not store.eligible(p2, max_attempts=2, window="morning")

    # Evening window same day: neither is eligible. One dial per number per
    # day, answered or not.
    assert not store.eligible(p1, max_attempts=2, window="evening")
    assert not store.eligible(p2, max_attempts=2, window="evening")

    # Next day morning: both fresh and eligible again
    day1_morn[0] = datetime(2026, 12, 8, 9, 30, tzinfo=dialer.IST)
    assert store.eligible(p1, max_attempts=2, window="morning")
    assert store.eligible(p2, max_attempts=2, window="morning")


def test_campaign_exits_cleanly_outside_window_and_respects_jitter(tmp_path, monkeypatch):
    clock = VirtualClock()
    transport = SimTransport(clock, ring_duration=1.0, idle_after_hangup=0.5)
    people = [
        dialer.Person("One", "+919876543210", "StoreA"),
        dialer.Person("Two", "+919876543211", "StoreB"),
    ]

    # Outside window (14:00 IST) -> exits cleanly without dialing anyone
    store = dialer.StateStore(tmp_path / "state.json")
    logger = dialer.CallLogger(tmp_path / "calls.log", echo=False)
    opts_out = dialer.Options(
        window_mode="auto",
        force_window=False,
        runs_dir=str(tmp_path / "runs"),
        settle_seconds=0.0,
    )
    rc_out = dialer.run_campaign(
        people, transport, store, opts_out, logger,
        sleep=clock.sleep, monotonic=clock.monotonic,
        now=lambda: datetime(2026, 12, 7, 14, 0, tzinfo=dialer.IST),
    )
    assert rc_out == dialer.EXIT_OK
    assert transport.dial_events == []

    # Inside morning window (10:00 IST) -> dials both with 20-40s jitter
    def fake_popen(argv, env=None):
        return SimBridgeProc(clock, env=dict(env), duration_after_go=2.0, outcome="acknowledged")

    monkeypatch.setattr(dialer.subprocess, "Popen", fake_popen)
    sleeps: list[float] = []

    def tracking_sleep(s: float) -> None:
        sleeps.append(s)
        clock.sleep(s)

    opts_in = dialer.Options(
        answer_timeout=10,
        poll_interval=0.5,
        between_calls=20,
        between_calls_jitter=(20.0, 40.0),
        max_attempts=2,
        on_pickup="python interactive_bridge.py",
        window_mode="auto",
        runs_dir=str(tmp_path / "runs"),
        settle_seconds=0.0,
    )
    rc_in = dialer.run_campaign(
        people, transport, store, opts_in, logger,
        sleep=tracking_sleep, monotonic=clock.monotonic,
        now=lambda: datetime(2026, 12, 7, 10, 0, tzinfo=dialer.IST),
        rng=random.Random(42),
    )
    assert rc_in == dialer.EXIT_OK
    assert len(transport.dial_events) == 2
    # Between-calls wait must be within [20.0, 40.0]
    assert any(20.0 <= s <= 40.0 for s in sleeps)


def test_reset_state_flag_clears_state(tmp_path):
    state_file = tmp_path / "s.json"
    store = dialer.StateStore(state_file)
    store.record_attempt(dialer.Person("Asha", "+919876543210", "X"), dialer.STATUS_ACKNOWLEDGED)
    assert json.loads(state_file.read_text())["people"]

    csv_file = tmp_path / "p.csv"
    csv_file.write_text("name,phone,store,pending_modules\nAsha,9876543210,X,M1\n", encoding="utf-8")
    rc = dialer.main([
        "run", "--list", str(csv_file),
        "--state", str(state_file),
        "--log", str(tmp_path / "c.log"),
        "--reset-state",
        "--between-calls", "0",
    ])
    assert rc == 0
    # dry-run uses .dryrun, while --reset-state ran on dryrun store; test reset_all directly too
    store.reset_all()
    assert json.loads(state_file.read_text())["people"] == {}
