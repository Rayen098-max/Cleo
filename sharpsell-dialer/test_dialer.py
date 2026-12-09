"""Tests for dialer.py. Run: python -m pytest test_dialer.py -q

What these tests establish: list/allowlist validation, state and attempt
limits, fail-closed call-state parsing against captured fixtures, handoff
hook safety (no shell, sanitized env), campaign control flow (retry, skip,
abort, lock), and the force-hangup cap - all against FAKE transports and
captured adb text. Nothing here proves behavior on a real phone; the
README "First live check" covers that.
"""

import csv
import json

import pytest

import dialer
from legacy_adb import ADBTransport, ShellRunner
from dialer import (
    CallLogger,
    CallSnapshot,
    CampaignAbort,
    DryRunTransport,
    Options,
    Person,
    RunLock,
    StateStore,
    STATUS_COMPLETED,
    STATUS_FAILED,
    STATUS_HANDED_OFF,
    STATUS_NO_ANSWER,
    CALL_ACTIVE,
    CALL_DIALING,
    CALL_IDLE,
    CALL_MULTIPLE,
    CALL_OFFHOOK,
    CALL_RINGING_IN,
    CALL_UNKNOWN,
    EXIT_ABORTED,
    load_pending_list,
    main,
    mask_phone,
    normalize_phone,
    phone_digits,
    run_campaign,
    run_hook,
)

NO_SLEEP = lambda *_args, **_kw: None


# -- phone normalization -----------------------------------------------------

@pytest.mark.parametrize("raw,expected", [
    ("9876543210", "+919876543210"),
    ("+91 98765 43210", "+919876543210"),
    ("91-9876543210", "+919876543210"),
    ("09876543210", "+919876543210"),
    ("+919876543210", "+919876543210"),
])
def test_normalize_valid(raw, expected):
    assert normalize_phone(raw) == expected


@pytest.mark.parametrize("raw", [
    "", "12345", "5876543210", "+14155552671", "98765432100", "abc",
])
def test_normalize_invalid(raw):
    with pytest.raises(ValueError):
        normalize_phone(raw)


def test_mask_and_digits():
    assert mask_phone("+919876543210") == "+91*****3210"
    assert phone_digits("+91 98765 43210") == "9876543210"


# -- list loading ------------------------------------------------------------

def write_csv(path, rows, header=("name", "phone", "store", "pending_modules")):
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(header)
        w.writerows(rows)


def test_load_pending_list_ok(tmp_path):
    f = tmp_path / "p.csv"
    write_csv(f, [["Asha", "9876543210", "Store X", "M1; M2"]])
    people = load_pending_list(f)
    assert people[0].phone == "+919876543210"
    assert people[0].pending_modules == ["M1", "M2"]


def test_load_pending_list_rejects_bad_phone_and_duplicates(tmp_path):
    f = tmp_path / "p.csv"
    write_csv(f, [
        ["Asha", "9876543210", "Store X", "M1"],
        ["Bad Number", "123", "Store X", "M1"],
        ["Dup", "+919876543210", "Store X", "M1"],
    ])
    with pytest.raises(SystemExit) as exc:
        load_pending_list(f)
    assert "duplicate" in str(exc.value)
    assert "not a valid" in str(exc.value)


def test_load_pending_list_missing_column(tmp_path):
    f = tmp_path / "p.csv"
    write_csv(f, [["Asha", "9876543210"]], header=("name", "phone"))
    with pytest.raises(SystemExit):
        load_pending_list(f)


def test_load_pending_list_sanitizes_control_chars(tmp_path):
    f = tmp_path / "p.csv"
    write_csv(f, [["Asha\r\nOVERWRITE", "9876543210", "Store\tX", "M1"]])
    people = load_pending_list(f)
    assert "\r" not in people[0].name and "\n" not in people[0].name
    assert "\t" not in people[0].store


# -- state store -------------------------------------------------------------

def test_state_store_attempts_and_eligibility(tmp_path):
    store = StateStore(tmp_path / "s.json")
    p = Person("Asha", "+919876543210", "Store X")
    assert store.eligible(p, max_attempts=2)
    store.record_attempt(p, STATUS_NO_ANSWER)
    store.record_attempt(p, STATUS_NO_ANSWER)
    assert store.attempts_today(p) == 2
    assert not store.eligible(p, max_attempts=2)

    store2 = StateStore(tmp_path / "s.json")  # persisted across restarts
    assert not store2.eligible(p, max_attempts=2)


def test_reset_keeps_attempt_history(tmp_path):
    store = StateStore(tmp_path / "s.json")
    p = Person("Asha", "+919876543210", "Store X")
    store.record_attempt(p, STATUS_NO_ANSWER)
    store.record_attempt(p, STATUS_NO_ANSWER)
    assert store.reset_person(p.phone)
    # reset clears status but attempts remain, so the cap still blocks
    assert store.status(p) == "pending"
    assert not store.eligible(p, max_attempts=2)


def test_handed_off_blocks_today_but_not_next_day(tmp_path):
    from datetime import datetime
    day1 = datetime(2026, 11, 18, 14, 0)
    store = StateStore(tmp_path / "s.json", now=lambda: day1)
    p = Person("Asha", "+919876543210", "Store X")
    store.record_attempt(p, STATUS_HANDED_OFF)
    assert not store.eligible(p, max_attempts=9)  # reached today: no re-call
    day2 = datetime(2026, 11, 19, 9, 0)
    store2 = StateStore(tmp_path / "s.json", now=lambda: day2)
    assert store2.eligible(p, max_attempts=2)  # fresh day, still not completed
    store2.entry(p)
    store2.mark_completed(p.phone)
    assert not store2.eligible(p, max_attempts=9)  # completed is permanent


def test_completed_sticks(tmp_path):
    store = StateStore(tmp_path / "s.json")
    q = Person("Bala", "+919876543211", "Store X")
    store.entry(q)
    assert store.mark_completed(q.phone)
    assert not store.eligible(q, max_attempts=9)


def test_run_bookkeeping_flags_unfinished(tmp_path):
    store = StateStore(tmp_path / "s.json")
    assert store.begin_run() is False
    store2 = StateStore(tmp_path / "s.json")
    assert store2.begin_run() is True  # previous run never finished
    store2.end_run()
    store3 = StateStore(tmp_path / "s.json")
    assert store3.begin_run() is False


# -- run lock ------------------------------------------------------------------

def test_run_lock_excludes_second_campaign(tmp_path):
    lock_path = tmp_path / "dialer.lock"
    first = RunLock(lock_path)
    first.acquire()
    with pytest.raises(SystemExit):
        RunLock(lock_path).acquire()
    first.release()
    second = RunLock(lock_path)  # free again after release
    second.acquire()
    second.release()


# -- adb output parsing (captured fixtures only) -------------------------------

TELECOM_ACTIVE = (
    "Calls: Call TC@1:\n"
    "      state: ACTIVE\n"
    "      handle: tel:+919876543210\n"
)
TELECOM_ACTIVE_OTHER = (
    "Calls: Call TC@1:\n"
    "      state: ACTIVE\n"
    "      handle: tel:+919111111111\n"
)
TELECOM_ACTIVE_NO_HANDLE = "Call TC@1:\n      state: ACTIVE\n"
TELECOM_DIALING = "Call TC@1:\n      state: DIALING\n      handle: tel:+919876543210\n"
TELECOM_TWO_LIVE = (
    "Call TC@1:\n      state: ACTIVE\n"
    "Call TC@2:\n      state: DIALING\n"
)
TELECOM_INCOMING = "Call TC@1:\n      state: RINGING\n      handle: tel:+919222222222\n"
TELECOM_DONE = "Call TC@1:\n      state: DISCONNECTED\nCall TC@2:\n      state: DISCONNECTED\n"
# Regression: an old call to OUR number + a live ACTIVE call to someone else.
TELECOM_STALE_TARGET_PLUS_ACTIVE_OTHER = (
    "Calls: Call TC@1:\n"
    "      state: DISCONNECTED\n"
    "      handle: tel:+919876543210\n"
    "Call TC@2:\n"
    "      state: ACTIVE\n"
    "      handle: tel:+919111111111\n"
)
# Regression: same, but the old call is in a historical section.
TELECOM_HISTORICAL_TARGET_PLUS_ACTIVE_OTHER = (
    "Calls: Call TC@9:\n"
    "      state: ACTIVE\n"
    "      handle: tel:+919111111111\n"
    "Historical Calls:\n"
    "Call TC@3:\n"
    "      state: DISCONNECTED\n"
    "      handle: tel:+919876543210\n"
)
# Positive per-call: the ACTIVE record IS our number.
TELECOM_ACTIVE_OURS_PLUS_DONE_OTHER = (
    "Calls: Call TC@1:\n"
    "      state: DISCONNECTED\n"
    "      handle: tel:+919111111111\n"
    "Call TC@2:\n"
    "      state: ACTIVE\n"
    "      handle: tel:+919876543210\n"
)
# Unsegmentable: states present but no per-call headers -> fail closed.
TELECOM_UNSEGMENTABLE = "some dump text\n      state: ACTIVE\n"
# Explicit empty current-calls evidence -> IDLE.
TELECOM_EMPTY_CALLS = "TelecomManagerState:\nCalls:\n"
# A call record with no state line -> cannot judge liveness -> fail closed.
TELECOM_STATELESS_RECORD = (
    "Calls: Call TC@1:\n"
    "      handle: tel:+919876543210\n"
)
# Historical section must not taint a later current Calls: section.
TELECOM_HISTORICAL_THEN_CURRENT = (
    "Historical Calls:\n"
    "Call TC@1:\n"
    "      state: DISCONNECTED\n"
    "      handle: tel:+919111111111\n"
    "Calls:\n"
    "Call TC@2:\n"
    "      state: ACTIVE\n"
    "      handle: tel:+919876543210\n"
)


def test_parse_telecom_states():
    assert ADBTransport.parse_telecom(TELECOM_ACTIVE).state == CALL_ACTIVE
    assert ADBTransport.parse_telecom(TELECOM_DIALING).state == CALL_DIALING
    assert ADBTransport.parse_telecom(TELECOM_DONE).state == CALL_IDLE
    assert ADBTransport.parse_telecom(TELECOM_TWO_LIVE).state == CALL_MULTIPLE
    assert ADBTransport.parse_telecom(TELECOM_INCOMING).state == CALL_RINGING_IN
    # nonempty dump with no call records and no empty-calls evidence -> UNKNOWN
    assert ADBTransport.parse_telecom("garbage").state == CALL_UNKNOWN
    # states present but no per-call records -> cannot attribute -> fail closed
    assert ADBTransport.parse_telecom(TELECOM_UNSEGMENTABLE).state == CALL_UNKNOWN


def test_parse_telecom_idle_requires_recognized_empty_evidence():
    assert ADBTransport.parse_telecom(TELECOM_EMPTY_CALLS).state == CALL_IDLE
    # record without a state is not silently skipped into a false idle
    assert ADBTransport.parse_telecom(TELECOM_STATELESS_RECORD).state == CALL_UNKNOWN


def test_parse_telecom_historical_section_does_not_taint_current():
    snap = ADBTransport.parse_telecom(TELECOM_HISTORICAL_THEN_CURRENT)
    assert snap.state == CALL_ACTIVE
    assert len(snap.calls) == 1
    t = ADBTransport(shell=FakeShell([TELECOM_HISTORICAL_THEN_CURRENT]))
    assert t.confirm_pickup("+919876543210")


def test_parse_registry_offhook_is_not_pickup():
    assert ADBTransport.parse_registry("mCallState=0").state == CALL_IDLE
    assert ADBTransport.parse_registry("mCallState=1").state == CALL_RINGING_IN
    snap = ADBTransport.parse_registry("mCallState=2")
    assert snap.state == CALL_OFFHOOK
    assert snap.state != CALL_ACTIVE  # never a pickup
    assert ADBTransport.parse_registry("garbage").state == CALL_UNKNOWN


class FakeShell(ShellRunner):
    def __init__(self, outputs):
        self.outputs = list(outputs)
        self.calls = []

    def run(self, argv, timeout=15):
        self.calls.append(argv)
        if not self.outputs:
            raise AssertionError(f"unexpected adb call: {argv}")
        out = self.outputs.pop(0)
        if out == "RAISE":
            raise RuntimeError("adb failed")
        return out


def test_adb_dial_command():
    shell = FakeShell(["ok"])
    ADBTransport(shell=shell).dial("+919876543210")
    assert shell.calls[0][:3] == ["adb", "shell", "am"]
    assert "android.intent.action.CALL" in shell.calls[0]
    assert "tel:+919876543210" in shell.calls[0]


def test_confirm_pickup_requires_handle_match():
    t = ADBTransport(shell=FakeShell([TELECOM_ACTIVE]))
    assert t.confirm_pickup("+919876543210")
    t = ADBTransport(shell=FakeShell([TELECOM_ACTIVE_OTHER]))
    assert not t.confirm_pickup("+919876543210")
    t = ADBTransport(shell=FakeShell([TELECOM_ACTIVE_NO_HANDLE]))
    assert not t.confirm_pickup("+919876543210")
    # registry fallback can never confirm (no numbers)
    t = ADBTransport(shell=FakeShell(["", "mCallState=2", "mCallState=2"]))
    assert not t.confirm_pickup("+919876543210")


def test_confirm_pickup_per_call_attribution_regression():
    """A disconnected/historical call to OUR number must not confirm an
    ACTIVE call to someone else."""
    t = ADBTransport(shell=FakeShell([TELECOM_STALE_TARGET_PLUS_ACTIVE_OTHER]))
    assert not t.confirm_pickup("+919876543210")
    t = ADBTransport(shell=FakeShell([TELECOM_HISTORICAL_TARGET_PLUS_ACTIVE_OTHER]))
    assert not t.confirm_pickup("+919876543210")
    # and the positive case still works: ACTIVE record holds our number
    t = ADBTransport(shell=FakeShell([TELECOM_ACTIVE_OURS_PLUS_DONE_OTHER]))
    assert t.confirm_pickup("+919876543210")


def test_registry_never_masks_ambiguous_telecom():
    """When telecom parses but is ambiguous, the registry fallback must NOT
    override it; fallback is only for a failed/empty telecom command."""
    t = ADBTransport(shell=FakeShell([TELECOM_UNSEGMENTABLE]))
    assert t.snapshot().state == CALL_UNKNOWN
    # telecom command fails -> registry used, OFFHOOK is not a pickup
    t = ADBTransport(shell=FakeShell(["RAISE", "mCallState=2"]))
    assert t.snapshot().state == CALL_OFFHOOK
    t = ADBTransport(shell=FakeShell(["RAISE", "mCallState=0"]))
    assert t.snapshot().state == CALL_IDLE
    # end_own_call on OFFHOOK refuses (unattributable)
    t = ADBTransport(shell=FakeShell(["RAISE", "mCallState=2"]))
    assert not t.end_own_call("+919876543210")


def test_end_own_call_refuses_unattributed():
    # active call belongs to someone else: must NOT send ENDCALL
    shell = FakeShell([TELECOM_ACTIVE_OTHER])
    t = ADBTransport(shell=shell)
    assert not t.end_own_call("+919876543210")
    assert not any("ENDCALL" in " ".join(c) for c in shell.calls)
    # active call is ours: ENDCALL sent
    shell = FakeShell([TELECOM_ACTIVE, "ok"])
    t = ADBTransport(shell=shell)
    assert t.end_own_call("+919876543210")
    assert any("KEYCODE_ENDCALL" in " ".join(c) for c in shell.calls)


# -- handoff hook --------------------------------------------------------------

def test_run_hook_no_shell_and_sanitized_env(tmp_path, monkeypatch):
    captured = {}

    class FakeProc:
        def __init__(self, argv, env=None, shell=None):
            captured["argv"] = argv
            captured["env"] = env
            captured["shell"] = shell

    monkeypatch.setattr(dialer.subprocess, "Popen", FakeProc)
    p = Person("Asha\r\n$(touch /tmp/pwned)", "+919876543210",
               "Store X; rm -rf ~", ["M1", "M2"])
    run_hook("bridge --serve 9000", p, "pickup", lambda *_a, **_k: None)
    assert captured["argv"] == ["bridge", "--serve", "9000"]  # argv, no shell
    assert captured["shell"] is None
    # dangerous CSV content survives only as inert env text, sanitized
    assert "\r" not in captured["env"]["DIALER_NAME"]
    assert captured["env"]["DIALER_PHONE"] == "+919876543210"
    assert captured["env"]["DIALER_MODULES"] == "M1; M2"
    assert captured["env"]["DIALER_EVENT"] == "pickup"


def test_run_hook_windows_backslash_paths_preserved(monkeypatch):
    captured = {}

    class FakeProc:
        def __init__(self, argv, env=None):
            captured["argv"] = argv

    monkeypatch.setattr(dialer.subprocess, "Popen", FakeProc)
    monkeypatch.setattr(dialer.os, "name", "nt")  # simulate Windows splitting
    p = Person("Asha", "+919876543210", "X")
    run_hook(r"C:\tools\ai-bridge.exe --serve", p, "pickup", lambda *_a, **_k: None)
    assert captured["argv"] == [r"C:\tools\ai-bridge.exe", "--serve"]


# -- campaign flow (fake transports) ---------------------------------------------

class ScriptedTransport:
    """Plays back snapshot sequences per call."""

    name = "scripted"

    def __init__(self, scripts, idle_before=True, confirm=True):
        self.scripts = list(scripts)
        self.dialed = []
        self.hangups = []
        self.confirm = confirm
        self._seq = []
        self._i = 0
        self._idle_before = idle_before

    def dial(self, phone):
        self.dialed.append(phone)
        self._seq = self.scripts.pop(0)
        self._i = 0

    def snapshot(self):
        if not self.dialed:
            return CallSnapshot(CALL_IDLE if self._idle_before else CALL_ACTIVE)
        state = self._seq[min(self._i, len(self._seq) - 1)]
        self._i += 1
        return CallSnapshot(state)

    def confirm_pickup(self, phone):
        return self.confirm

    def end_own_call(self, phone):
        self.hangups.append(phone)
        return True


def make_opts(**kw):
    base = dict(between_calls=0, cooldown_minutes=0, max_attempts=2,
                max_call_seconds=0)
    base.update(kw)
    return Options(**base)


def two_people():
    return [Person("Asha", "+919876543210", "X"),
            Person("Bala", "+919876543211", "Y")]


def test_campaign_hands_off_confirmed_answer(tmp_path):
    transport = ScriptedTransport([
        [CALL_DIALING, CALL_ACTIVE, CALL_ACTIVE, CALL_IDLE],
        [CALL_DIALING, CALL_IDLE],
    ])
    store = StateStore(tmp_path / "s.json")
    logger = CallLogger(tmp_path / "calls.log", echo=False)
    rc = run_campaign(two_people(), transport, store, make_opts(max_attempts=1),
                      logger, sleep=NO_SLEEP)
    assert rc == 0
    assert transport.dialed == ["+919876543210", "+919876543211"]
    # no --on-pickup configured: pickup happened but NO bridge ran, so the
    # outcome is unconfirmed, never handed_off
    assert store.status(Person("", "+919876543210", "")) == "handoff_unconfirmed"
    assert store.status(Person("", "+919876543211", "")) == STATUS_NO_ANSWER


def test_hook_launch_failure_marks_handoff_failed(tmp_path, monkeypatch):
    monkeypatch.setattr(dialer, "run_hook", lambda *a, **k: False)
    people = [Person("Asha", "+919876543210", "X")]
    transport = ScriptedTransport([[CALL_DIALING, CALL_ACTIVE, CALL_IDLE]])
    store = StateStore(tmp_path / "s.json")
    logger = CallLogger(tmp_path / "calls.log", echo=False)
    opts = make_opts(max_attempts=2, on_pickup="bridge")
    rc = run_campaign(people, transport, store, opts, logger, sleep=NO_SLEEP)
    assert rc == 0
    # A failed handoff is never a success, and it stays retryable: the
    # verification loop re-dials it, so the final recorded status is either
    # the handoff failure itself or the retry's dial failure.
    assert store.status(people[0]) in ("handoff_failed", STATUS_FAILED)
    assert store.status(people[0]) != STATUS_HANDED_OFF


def test_hook_launch_alone_is_unconfirmed_not_success(tmp_path, monkeypatch):
    monkeypatch.setattr(dialer, "run_hook", lambda *a, **k: True)
    people = [Person("Asha", "+919876543210", "X")]
    transport = ScriptedTransport([[CALL_DIALING, CALL_ACTIVE, CALL_IDLE]])
    store = StateStore(tmp_path / "s.json")
    logger = CallLogger(tmp_path / "calls.log", echo=False)
    opts = make_opts(max_attempts=1, on_pickup="bridge")  # no ack file
    run_campaign(people, transport, store, opts, logger, sleep=NO_SLEEP)
    assert store.status(people[0]) == "handoff_unconfirmed"
    # reached today: not re-called same day even though unconfirmed
    assert not store.eligible(people[0], max_attempts=9)


def test_hook_ack_marks_handed_off(tmp_path, monkeypatch):
    monkeypatch.setattr(dialer, "run_hook", lambda *a, **k: True)
    monkeypatch.setattr(dialer, "wait_bridge_ack", lambda *a, **k: True)
    people = [Person("Asha", "+919876543210", "X")]
    transport = ScriptedTransport([[CALL_DIALING, CALL_ACTIVE, CALL_IDLE]])
    store = StateStore(tmp_path / "s.json")
    logger = CallLogger(tmp_path / "calls.log", echo=False)
    opts = make_opts(max_attempts=1, on_pickup="bridge",
                     bridge_ack_file=str(tmp_path / "ack.txt"))
    run_campaign(people, transport, store, opts, logger, sleep=NO_SLEEP)
    assert store.status(people[0]) == STATUS_HANDED_OFF


def test_hook_ack_timeout_marks_handoff_failed(tmp_path, monkeypatch):
    monkeypatch.setattr(dialer, "run_hook", lambda *a, **k: True)
    monkeypatch.setattr(dialer, "wait_bridge_ack", lambda *a, **k: False)
    people = [Person("Asha", "+919876543210", "X")]
    transport = ScriptedTransport([[CALL_DIALING, CALL_ACTIVE, CALL_IDLE]])
    store = StateStore(tmp_path / "s.json")
    logger = CallLogger(tmp_path / "calls.log", echo=False)
    opts = make_opts(max_attempts=1, on_pickup="bridge",
                     bridge_ack_file=str(tmp_path / "ack.txt"))
    run_campaign(people, transport, store, opts, logger, sleep=NO_SLEEP)
    assert store.status(people[0]) == "handoff_failed"


def test_offhook_alone_never_triggers_handoff(tmp_path):
    """Registry OFFHOOK (line busy) must not fire the AI hook."""
    fired = []
    transport = ScriptedTransport([[CALL_OFFHOOK, CALL_IDLE]])
    store = StateStore(tmp_path / "s.json")
    logger = CallLogger(tmp_path / "calls.log", echo=False)
    opts = make_opts(max_attempts=1, on_pickup="bridge")
    import dialer as d
    orig = d.run_hook
    d.run_hook = lambda *a, **k: fired.append(a)
    try:
        rc = run_campaign([Person("Asha", "+919876543210", "X")], transport,
                          store, opts, logger, sleep=NO_SLEEP)
    finally:
        d.run_hook = orig
    assert rc == 0
    assert fired == []  # no handoff happened
    assert store.status(Person("", "+919876543210", "")) == STATUS_NO_ANSWER


def test_unconfirmed_active_aborts_without_hangup(tmp_path):
    """ACTIVE that cannot be attributed: abort campaign, no hook, no hangup."""
    transport = ScriptedTransport(
        [[CALL_ACTIVE, CALL_ACTIVE]], confirm=False)
    store = StateStore(tmp_path / "s.json")
    logger = CallLogger(tmp_path / "calls.log", echo=False)
    rc = run_campaign(two_people(), transport, store,
                      make_opts(max_attempts=1), logger, sleep=NO_SLEEP)
    assert rc == EXIT_ABORTED
    assert transport.hangups == []
    assert transport.dialed == ["+919876543210"]  # second person never dialed
    assert store.status(Person("", "+919876543210", "")) == STATUS_FAILED


def test_multiple_calls_aborts(tmp_path):
    transport = ScriptedTransport([[CALL_MULTIPLE]])
    store = StateStore(tmp_path / "s.json")
    logger = CallLogger(tmp_path / "calls.log", echo=False)
    rc = run_campaign([Person("Asha", "+919876543210", "X")], transport,
                      store, make_opts(), logger, sleep=NO_SLEEP)
    assert rc == EXIT_ABORTED
    assert transport.hangups == []


def test_incoming_call_aborts(tmp_path):
    transport = ScriptedTransport([[CALL_DIALING, CALL_RINGING_IN]])
    store = StateStore(tmp_path / "s.json")
    logger = CallLogger(tmp_path / "calls.log", echo=False)
    rc = run_campaign([Person("Asha", "+919876543210", "X")], transport,
                      store, make_opts(), logger, sleep=NO_SLEEP)
    assert rc == EXIT_ABORTED
    assert transport.hangups == []


def test_unknown_state_aborts_after_retries(tmp_path):
    transport = ScriptedTransport(
        [[CALL_UNKNOWN, CALL_UNKNOWN, CALL_UNKNOWN, CALL_UNKNOWN]])
    store = StateStore(tmp_path / "s.json")
    logger = CallLogger(tmp_path / "calls.log", echo=False)
    rc = run_campaign([Person("Asha", "+919876543210", "X")], transport,
                      store, make_opts(), logger, sleep=NO_SLEEP)
    assert rc == EXIT_ABORTED


def test_busy_line_at_start_aborts_before_any_dial(tmp_path):
    transport = ScriptedTransport([], idle_before=False)  # line busy
    store = StateStore(tmp_path / "s.json")
    logger = CallLogger(tmp_path / "calls.log", echo=False)
    rc = run_campaign(two_people(), transport, store, make_opts(), logger,
                      sleep=NO_SLEEP)
    assert rc == EXIT_ABORTED
    assert transport.dialed == []


def test_campaign_calls_no_answer_once_per_day(tmp_path):
    people = [Person("Asha", "+919876543210", "X")]
    store = StateStore(tmp_path / "s.json")
    logger = CallLogger(tmp_path / "calls.log", echo=False)
    transport = ScriptedTransport([[CALL_DIALING, CALL_IDLE],
                                   [CALL_DIALING, CALL_IDLE]])
    run_campaign(people, transport, store, make_opts(), logger, sleep=NO_SLEEP)
    # The dial was placed, so the unanswered call is NOT retried.
    assert transport.dialed == ["+919876543210"]
    assert store.attempts_today(people[0]) == 1
    assert store.status(people[0]) == STATUS_NO_ANSWER
    assert store.placed_today(people[0])
    # A second run the same day (evening) must not dial again.
    transport2 = ScriptedTransport([[CALL_DIALING, CALL_IDLE]])
    run_campaign(people, transport2, StateStore(tmp_path / "s.json"),
                 make_opts(), logger, sleep=NO_SLEEP)
    assert transport2.dialed == []


def test_campaign_skips_completed(tmp_path):
    store = StateStore(tmp_path / "s.json")
    done = Person("Done", "+919876543299", "Z")
    store.entry(done)
    store.mark_completed(done.phone)
    logger = CallLogger(tmp_path / "calls.log", echo=False)
    transport = ScriptedTransport([])
    run_campaign([done], transport, store, make_opts(), logger, sleep=NO_SLEEP)
    assert transport.dialed == []


def test_campaign_force_hangup_only_when_attributed(tmp_path):
    people = [Person("Asha", "+919876543210", "X")]
    store = StateStore(tmp_path / "s.json")
    logger = CallLogger(tmp_path / "calls.log", echo=False)
    opts = make_opts(max_call_seconds=1, poll_interval=0.01, answer_timeout=5)
    # stays ACTIVE forever and attributable -> cap forces hangup
    transport = ScriptedTransport([[CALL_ACTIVE] * 50], confirm=True)
    run_campaign(people, transport, store, opts, logger)  # real sleep
    assert len(transport.hangups) == 1


def test_monitor_stops_without_hangup_when_attribution_lost(tmp_path):
    people = [Person("Asha", "+919876543210", "X")]
    store = StateStore(tmp_path / "s.json")
    logger = CallLogger(tmp_path / "calls.log", echo=False)
    opts = make_opts(max_call_seconds=60, poll_interval=0.01)
    # confirmed pickup, then state becomes ambiguous mid-call
    transport = ScriptedTransport(
        [[CALL_ACTIVE, CALL_ACTIVE, CALL_UNKNOWN, CALL_UNKNOWN]], confirm=True)
    rc = run_campaign(people, transport, store, opts, logger, sleep=NO_SLEEP)
    assert transport.hangups == []  # never force-hangup an ambiguous call
    assert rc == EXIT_ABORTED  # P1: waits 60s for idle, then aborts campaign


def test_dry_run_transport_needs_no_phone():
    t = DryRunTransport(script="answer", printer=lambda *_a: None)
    t.dial("+919876543210")
    assert t.snapshot().state == CALL_DIALING


# -- CLI -----------------------------------------------------------------------

def test_cli_run_dry_run(tmp_path, capsys):
    f = tmp_path / "p.csv"
    write_csv(f, [["Asha", "9876543210", "X", "M1"]])
    rc = main(["run", "--list", str(f),
               "--state", str(tmp_path / "s.json"),
               "--log", str(tmp_path / "c.log"),
               "--between-calls", "0", "--cooldown-minutes", "0"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "DRY-RUN" in out
    # simulation MUST NOT touch the live state/log files
    assert not (tmp_path / "s.json").exists()
    assert not (tmp_path / "c.log").exists()
    state = json.loads((tmp_path / "s.dryrun.json").read_text())
    assert state["people"]["+919876543210"]["status"] == "handoff_unconfirmed"


def test_cli_live_requires_allowlist(tmp_path, capsys):
    f = tmp_path / "p.csv"
    write_csv(f, [["Asha", "9876543210", "X", "M1"]])
    rc = main(["run", "--list", str(f), "--live",
               "--state", str(tmp_path / "s.json"),
               "--log", str(tmp_path / "c.log")])
    assert rc == 1
    assert "allowlist" in capsys.readouterr().out.lower()


def test_cli_live_rejects_numbers_not_in_allowlist(tmp_path, capsys):
    f = tmp_path / "p.csv"
    write_csv(f, [["Asha", "9876543210", "X", "M1"]])
    allow = tmp_path / "allow.txt"
    allow.write_text("+919111111111\n")  # different number
    rc = main(["run", "--list", str(f), "--live", "--allowlist", str(allow),
               "--state", str(tmp_path / "s.json"),
               "--log", str(tmp_path / "c.log")])
    assert rc == 1
    assert "not in the allowlist" in capsys.readouterr().out


def test_cli_mark_completed_and_status(tmp_path, capsys):
    state = str(tmp_path / "s.json")
    f = tmp_path / "p.csv"
    write_csv(f, [["Asha", "9876543210", "X", "M1"]])
    main(["run", "--list", str(f), "--state", state,
          "--log", str(tmp_path / "c.log"),
          "--between-calls", "0", "--cooldown-minutes", "0"])
    capsys.readouterr()
    main(["mark-completed", "9876543210", "--state", state])
    main(["status", "--state", state])
    out = capsys.readouterr().out
    assert "completed" in out
    assert "+919876543210" in out


def test_log_has_no_names_and_console_masks(tmp_path, capsys):
    f = tmp_path / "p.csv"
    write_csv(f, [["Asha Secretname", "9876543210", "X", "M1"]])
    log_path = tmp_path / "c.log"
    main(["run", "--list", str(f), "--state", str(tmp_path / "s.json"),
          "--log", str(log_path), "--between-calls", "0",
          "--cooldown-minutes", "0"])
    out = capsys.readouterr().out
    assert "+919876543210" not in out        # console masked
    assert "+91*****3210" in out
    log_text = (tmp_path / "c.dryrun.log").read_text()
    assert "Asha Secretname" not in log_text  # names stay out of the log
