"""Tests for voice_bridge.py - the free one-way voice bridge.

Two kinds of test:

  * unit tests, with a FAKE speech engine, covering what gets spoken, when
    the 'ready' ack is written, and every path that must NOT write an ack
    (engine failure, exception, playback too short, missing ack folder);
  * integration tests that run the real dialer.py dry-run with an --on-pickup
    hook and a fake bridge writing fake ack files, proving the dialer turns
    the ack into handed_off and a silent bridge into handoff_failed.

No real audio is played and no phone is touched. The SAPI engine itself is
exercised separately by hand (`--volume 0`), since it needs real hardware.

Run: python -m pytest test_voice_bridge.py -q
"""

import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

import voice_bridge as vb

PROJECT_ROOT = Path(__file__).resolve().parent


class FakeEngine:
    """Speech engine double: records the text, returns a scripted result."""

    name = "fake"

    def __init__(self, voices=None, seconds=9.0, ok=True, detail="",
                 raise_exc=None):
        self._voices = list(voices or ["Microsoft Zira Desktop - English (US)"])
        self._seconds = seconds
        self._ok = ok
        self._detail = detail
        self._raise = raise_exc
        self.spoken = None
        self.kwargs = None

    def list_voices(self):
        return list(self._voices)

    def speak(self, text, voice=None, rate=0, volume=100, timeout=120):
        self.spoken = text
        self.kwargs = {"voice": voice, "rate": rate, "volume": volume,
                       "timeout": timeout}
        if self._raise is not None:
            raise self._raise
        picked = vb.pick_voice(self._voices, voice) or ""
        return vb.SpeakResult(self._ok, self._seconds, picked, self._detail)


# -- message construction ----------------------------------------------------

def test_message_names_person_store_and_modules():
    text = vb.build_message("Asha Example", "Bandra Store", ["Chair", "Pillow"])
    assert "Hello Asha." in text
    assert "Bandra Store" in text
    assert "2 modules pending" in text
    assert "Chair and Pillow" in text
    assert "SharpSell" in text
    assert "Example" not in text  # first name only


def test_message_single_module_is_singular():
    text = vb.build_message("Ravi", "Koregaon", ["WaveX Foot Massager"])
    assert "1 module pending" in text
    assert "WaveX Foot Massager" in text
    assert "modules pending" not in text


def test_message_caps_long_module_list():
    mods = ["Chair", "Pillow", "WaveX", "Mattress", "Protector", "Bedsheet"]
    text = vb.build_message("Asha", "Store", mods)
    assert "6 modules pending" in text
    assert "Chair, Pillow, WaveX, Mattress" in text
    assert "and 2 more" in text
    assert "Bedsheet" not in text


def test_message_without_store_or_modules():
    text = vb.build_message("", "", [])
    assert text.startswith("Hello.")
    assert "some training modules pending" in text
    assert "  " not in text


def test_message_strips_control_chars_and_markup():
    text = vb.build_message("Asha\r\nCall 100", "Store\t<b>", ["Pillow & Chair"])
    for bad in ("\r", "\n", "\t", "<", ">"):
        assert bad not in text
    assert " and " in text


def test_split_modules_handles_semicolons_and_commas():
    assert vb.split_modules("Chair; Pillow, WaveX") == ["Chair", "Pillow", "WaveX"]
    assert vb.split_modules("") == []
    assert vb.split_modules(" ; ") == []


def test_pick_voice_exact_substring_default_and_missing():
    names = ["Microsoft David Desktop - English (United States)", "Aditi"]
    assert vb.pick_voice(names, "Aditi") == "Aditi"
    assert vb.pick_voice(names, "david") == names[0]
    assert vb.pick_voice(names) == names[0]          # first English
    assert vb.pick_voice(names, "German") is None
    assert vb.pick_voice([], "x") is None


def test_mask_phone():
    assert vb.mask_phone("+919876543210") == "+91*****3210"
    assert vb.mask_phone("123") == "***"


def test_min_play_seconds_scales_with_words_and_rate():
    text = " ".join(["word"] * 30)
    slow = vb.min_play_seconds(text, rate=0)
    fast = vb.min_play_seconds(text, rate=10)
    assert slow > fast > 0
    assert vb.min_play_seconds("hi") >= 0.4


# -- ack writing -------------------------------------------------------------

def test_write_ack_is_ready_and_leaves_no_tmp(tmp_path):
    ack = tmp_path / "ack.txt"
    vb.write_ack(ack, {"engine": "fake", "seconds": "9.00"})
    body = ack.read_text(encoding="utf-8").splitlines()
    assert body[0] == "ready"
    assert "engine=fake" in body
    assert not (tmp_path / "ack.txt.tmp").exists()


# -- main(): the ack gate ----------------------------------------------------

def test_success_writes_ack_only_after_playback(tmp_path, capsys):
    ack = tmp_path / "ack.txt"
    eng = FakeEngine(seconds=11.5)
    rc = vb.main(["--ack-file", str(ack), "--name", "Asha", "--store", "Bandra",
                  "--modules", "Chair; Pillow"], engine=eng)
    assert rc == vb.EXIT_OK
    assert "Chair" in eng.spoken and "Bandra" in eng.spoken
    body = ack.read_text(encoding="utf-8")
    assert body.splitlines()[0] == "ready"
    assert "seconds=11.50" in body
    out = capsys.readouterr().out
    assert "--bridge-ack-timeout" in out      # tells the owner the safe value


def test_env_vars_drive_the_message(tmp_path, monkeypatch):
    monkeypatch.setenv("DIALER_NAME", "Meera Rao")
    monkeypatch.setenv("DIALER_STORE", "Powai")
    monkeypatch.setenv("DIALER_MODULES", "Chair; WaveX Foot Massager")
    monkeypatch.setenv("DIALER_PHONE", "+919876543210")
    eng = FakeEngine()
    rc = vb.main(["--ack-file", str(tmp_path / "ack.txt")], engine=eng)
    assert rc == vb.EXIT_OK
    assert "Hello Meera." in eng.spoken
    assert "Powai" in eng.spoken
    assert "WaveX Foot Massager" in eng.spoken


def test_engine_failure_writes_no_ack(tmp_path):
    ack = tmp_path / "ack.txt"
    eng = FakeEngine(ok=False, detail="did not finish within 5s")
    rc = vb.main(["--ack-file", str(ack)], engine=eng)
    assert rc == vb.EXIT_SPEECH_FAILED
    assert not ack.exists()


def test_too_fast_playback_writes_no_ack(tmp_path):
    """A callback that returns instantly did not play anything."""
    ack = tmp_path / "ack.txt"
    eng = FakeEngine(seconds=0.01)
    rc = vb.main(["--ack-file", str(ack), "--modules", "Chair; Pillow"],
                 engine=eng)
    assert rc == vb.EXIT_SPEECH_FAILED
    assert not ack.exists()


def test_engine_exception_writes_no_ack(tmp_path):
    ack = tmp_path / "ack.txt"
    eng = FakeEngine(raise_exc=RuntimeError("COM exploded"))
    rc = vb.main(["--ack-file", str(ack)], engine=eng)
    assert rc == vb.EXIT_SPEECH_FAILED
    assert not ack.exists()


def test_stale_ack_from_a_previous_call_is_overwritten(tmp_path):
    ack = tmp_path / "ack.txt"
    ack.write_text("ready\nplayed_at=1999-01-01\n", encoding="utf-8")
    rc = vb.main(["--ack-file", str(ack), "--modules", "Chair"], engine=FakeEngine())
    assert rc == vb.EXIT_OK
    assert "1999-01-01" not in ack.read_text(encoding="utf-8")


def test_missing_ack_folder_exits_setup(tmp_path):
    rc = vb.main(["--ack-file", str(tmp_path / "nope" / "ack.txt")],
                 engine=FakeEngine())
    assert rc == vb.EXIT_SETUP


def test_ack_file_required(tmp_path):
    rc = vb.main(["--modules", "Chair"], engine=FakeEngine())
    assert rc == vb.EXIT_SETUP


def test_preview_speaks_nothing_and_writes_no_ack(tmp_path, capsys):
    ack = tmp_path / "ack.txt"
    eng = FakeEngine()
    rc = vb.main(["--preview", "--ack-file", str(ack), "--name", "Asha",
                  "--modules", "Chair; Pillow"], engine=eng)
    assert rc == vb.EXIT_OK
    assert eng.spoken is None
    assert not ack.exists()
    assert "Chair" in capsys.readouterr().out


def test_list_voices_writes_no_ack(tmp_path, capsys):
    ack = tmp_path / "ack.txt"
    rc = vb.main(["--list-voices", "--ack-file", str(ack)], engine=FakeEngine())
    assert rc == vb.EXIT_OK
    assert "Zira" in capsys.readouterr().out
    assert not ack.exists()


def test_log_records_failure_reason(tmp_path):
    ack = tmp_path / "ack.txt"
    log = tmp_path / "bridge.log"
    eng = FakeEngine(ok=False, detail="no audio output device found")
    rc = vb.main(["--ack-file", str(ack), "--log", str(log),
                  "--modules", "Chair"], engine=eng)
    assert rc == vb.EXIT_SPEECH_FAILED
    text = log.read_text(encoding="utf-8")
    assert "no audio output device found" in text
    assert "ready" not in text


def test_sapi_engine_refuses_without_audio_device(tmp_path, monkeypatch):
    """The real SAPI engine class must fail closed, not ack, with no device."""
    eng = object.__new__(vb.SapiEngine)
    monkeypatch.setattr(eng, "audio_outputs", lambda: [], raising=False)
    monkeypatch.setattr(eng, "list_voices", lambda: ["Zira"], raising=False)
    ack = tmp_path / "ack.txt"
    rc = vb.main(["--ack-file", str(ack)], engine=eng)
    assert rc == vb.EXIT_SPEECH_FAILED
    assert not ack.exists()


# -- single engine, loud failure --------------------------------------------

def test_missing_pywin32_fails_loudly_and_writes_no_ack(tmp_path, monkeypatch):
    """No fallback engine: without SAPI the bridge must say so, not ack."""
    def boom():
        raise ImportError("No module named 'win32com'")

    monkeypatch.setattr(vb, "SapiEngine", boom)
    ack = tmp_path / "ack.txt"
    with pytest.raises(SystemExit) as exc:
        vb.main(["--ack-file", str(ack), "--modules", "Chair"])
    assert "pywin32" in str(exc.value)
    assert not ack.exists()


# -- integration with the real dialer dry-run --------------------------------

def _rm(path: Path) -> None:
    """Remove a test folder, tolerating Windows/OneDrive handle lag.

    A subprocess that just exited, or OneDrive syncing a folder this project
    lives in, can hold a handle for a fraction of a second; deleting then
    raises PermissionError. Retry briefly, then give up quietly.
    """
    for _ in range(10):
        try:
            shutil.rmtree(path)
            return
        except FileNotFoundError:
            return
        except OSError:
            time.sleep(0.3)
    shutil.rmtree(path, ignore_errors=True)


def _dialer_dry_run(work_name: str, bridge_mode: str) -> tuple[Path, Path]:
    """Run dialer.py dry-run against a fake bridge. Returns (workdir, state)."""
    work = PROJECT_ROOT / work_name
    if work.exists():
        _rm(work)
    work.mkdir(parents=True, exist_ok=True)
    csv_path = work / "one.csv"
    csv_path.write_text(
        "name,phone,store,pending_modules\n"
        "Test CRE,+919000000009,Test Store,Chair; Pillow\n",
        encoding="utf-8")
    # Relative, space-free paths: the hook command is split with
    # shlex(posix=False), which keeps quotes in tokens, so quoting a path
    # that contains spaces does not survive. Same form the README documents.
    hook = (f"python tests/fake_bridge.py --mode {bridge_mode} "
            f"--ack-file {work_name}/ack.txt")
    proc = subprocess.run(
        [sys.executable, "dialer.py", "run",
         "--list", str(csv_path),
         "--state", str(work / "state.json"),
         "--log", str(work / "calls.log"),
         "--between-calls", "0",
         "--answer-timeout", "20",
         "--max-attempts", "1",
         "--on-pickup", hook,
         "--bridge-ack-file", f"{work_name}/ack.txt",
         "--bridge-ack-timeout", "20"],
        cwd=str(PROJECT_ROOT), capture_output=True, text=True, timeout=180)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return work, work / "state.dryrun.json"


def _status(state_path: Path, phone: str) -> str:
    data = json.loads(state_path.read_text(encoding="utf-8"))
    return data["people"][phone]["status"]


def test_dialer_marks_handed_off_when_bridge_acks():
    work_name = "_vbtmp_ack"
    try:
        work, state = _dialer_dry_run(work_name, "ack")
        assert _status(state, "+919000000009") == "handed_off"
        assert (work / "ack.txt").read_text(encoding="utf-8").startswith("ready")
    finally:
        _rm(PROJECT_ROOT / work_name)


def test_dialer_marks_handoff_failed_when_bridge_stays_silent():
    work_name = "_vbtmp_noack"
    try:
        work, state = _dialer_dry_run(work_name, "noack")
        assert _status(state, "+919000000009") == "handoff_failed"
        assert not (work / "ack.txt").exists()
    finally:
        _rm(PROJECT_ROOT / work_name)
