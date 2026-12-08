#!/usr/bin/env python3
"""Free one-way voice bridge for sharpsell-dialer.

Speaks a short reminder about a CRE's pending training modules using the
voices already installed in Windows, then writes 'ready' into the dialer's
--bridge-ack-file ONLY after that speech stream finished playing.

Kept deliberately separate from dialer.py: the dialer places the call and
records outcomes; this script is the plug-in that makes noise. It imports
nothing from the dialer (only the DIALER_* environment contract) so either
side can change without weakening the other.

Contract with dialer.py (unchanged):
  * started via --on-pickup, with person details in the environment:
    DIALER_NAME, DIALER_STORE, DIALER_MODULES, DIALER_PHONE, DIALER_EVENT.
  * writes 'ready' into --ack-file only after a completed playback; the
    dialer turns that ack into status handed_off.
  * on any failure it writes NO ack and exits non-zero, so the dialer
    records handoff_failed / handoff_unconfirmed - never handed_off.

What the ack proves, and what it does NOT:
  proves: a voice existed, an audio output device existed, the reminder was
    synthesized, and the stream played to completion on this laptop.
  does NOT prove: that the person on the phone heard it. This is a one-way,
    acoustic path - the call must be on speakerphone next to the laptop's
    speakers, and the CRE cannot reply or ask anything. Run the owner
    self-test on your own second number before any staff list.

One-way by design: there is no listening here. A two-way AI conversation
would need audio in from the call as well, which the laptop path cannot
provide; see README.md.

Usage (space-free relative paths, run from this folder):

  python voice_bridge.py --list-voices
  python voice_bridge.py --preview --name "Asha Example" --store "Bandra" \
      --modules "Chair; Pillow"
  python voice_bridge.py --ack-file ack.txt --voice Zira --volume 100

As the dialer hook (note: --bridge-ack-timeout must exceed the reminder
length; the script prints the value to use):

  python dialer.py run --list pending.csv --live --allowlist allowlist.txt ^
      --on-pickup "python voice_bridge.py --ack-file ack.txt" ^
      --bridge-ack-file ack.txt --bridge-ack-timeout 45

Python 3.10+ plus pywin32, using Windows' own SAPI speech stack: no account,
key, network or payment. One engine only - a PowerShell System.Speech
fallback was tried and removed (see make_engine) because its startup cost
could vary enough to miss the dialer's ack window after the reminder had
already played.
"""

from __future__ import annotations

import argparse
import math
import os
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

APP_NAME = "voice-bridge"
MAX_TEXT_CHARS = 1200
MAX_MODULES_LISTED = 4      # then "... and N more"
ACK_MARGIN_SECONDS = 15     # added to playback time when suggesting a timeout

EXIT_OK = 0
EXIT_SETUP = 1
EXIT_SPEECH_FAILED = 2

_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")


# --------------------------------------------------------------------------
# Text handling
# --------------------------------------------------------------------------

def clean_text(value: str, limit: int = 200) -> str:
    """Strip control characters and angle brackets from CSV/env-sourced text.

    Brackets are removed because a speech engine may interpret markup; the
    reminder is spoken as plain words only.
    """
    text = _CTRL_RE.sub(" ", value or "")
    text = text.replace("<", " ").replace(">", " ").replace("&", " and ")
    return re.sub(r"\s+", " ", text).strip()[:limit]


def split_modules(raw: str) -> list[str]:
    """Parse a ';'-separated module list (commas tolerated) into names."""
    parts = re.split(r"[;,]", raw or "")
    return [m for m in (clean_text(p, 80) for p in parts) if m]


def mask_phone(raw: str) -> str:
    digits = re.sub(r"\D", "", raw or "")[-10:]
    if len(digits) != 10:
        return "***"
    return "+91*****" + digits[-4:]


def build_message(name: str, store: str, modules: list[str]) -> str:
    """The spoken reminder. Names the CRE and their pending modules."""
    name = clean_text(name, 80)
    store = clean_text(store, 80)
    mods = [clean_text(m, 80) for m in modules if clean_text(m, 80)]

    first = name.split()[0] if name.split() else ""
    parts = [f"Hello {first}." if first else "Hello."]
    if store:
        parts.append(f"This is an automated reminder from {store} about your "
                     f"SharpSell training.")
    else:
        parts.append("This is an automated reminder about your SharpSell "
                     "training.")
    if mods:
        count = len(mods)
        noun = "module" if count == 1 else "modules"
        if count == 1:
            listing = mods[0]
        elif count <= MAX_MODULES_LISTED:
            listing = ", ".join(mods[:-1]) + " and " + mods[-1]
        else:
            listing = (", ".join(mods[:MAX_MODULES_LISTED])
                       + f" and {count - MAX_MODULES_LISTED} more")
        parts.append(f"You still have {count} {noun} pending: {listing}.")
    else:
        parts.append("You still have some training modules pending.")
    parts.append("Please complete them when you get a chance. Thank you.")
    return " ".join(parts)[:MAX_TEXT_CHARS]


def min_play_seconds(text: str, rate: int = 0) -> float:
    """Sanity floor for playback length.

    A real playback of this text cannot finish faster than this; a callback
    that returns almost instantly means the engine did nothing. This is a
    floor, not proof of audibility.
    """
    words = max(1, len(text.split()))
    speed = 1.0 + max(0, min(int(rate), 10)) * 0.25
    return max(0.4, words * 0.18 / speed)


# --------------------------------------------------------------------------
# Ack handling
# --------------------------------------------------------------------------

def write_ack(path: str | Path, meta: dict) -> None:
    """Atomically write the 'ready' ack the dialer polls for.

    Written to a temp file and renamed, so the dialer can never read a
    half-written ack. Called only after a completed playback.
    """
    p = Path(path)
    tmp = p.with_name(p.name + ".tmp")
    lines = ["ready"] + [f"{k}={v}" for k, v in meta.items()]
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.replace(tmp, p)


def _log(path: str | None, event: str, phone: str, detail: str) -> None:
    """Optional evidence log. Phone numbers stay masked."""
    line = (f"{datetime.now().isoformat(timespec='seconds')}  {event:<10} "
            f"{mask_phone(phone)}  {clean_text(detail, 300)}")
    print(line)
    if path:
        try:
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError:
            pass


# --------------------------------------------------------------------------
# Speech engines
# --------------------------------------------------------------------------

@dataclass
class SpeakResult:
    ok: bool
    seconds: float
    voice: str = ""
    detail: str = ""


def pick_voice(names: list[str], wanted: str | None = None) -> str | None:
    """Choose a voice by exact name, then substring, else first English."""
    if not names:
        return None
    if wanted:
        w = wanted.strip().lower()
        for n in names:
            if n.lower() == w:
                return n
        for n in names:
            if w in n.lower():
                return n
        return None
    for n in names:
        if "english" in n.lower():
            return n
    return names[0]


class SapiEngine:
    """Windows SAPI through pywin32 (already present on this laptop).

    Completion is verified, not assumed: the utterance is queued
    asynchronously, WaitUntilDone must report it finished inside the timeout,
    and the engine state afterwards must be 'done'. Anything else yields a
    failed result and therefore no ack.
    """

    name = "sapi"
    SVSF_ASYNC = 1
    SVSF_PURGE = 3          # async | purge-before-speak
    SRSEDONE = 1

    def __init__(self):
        import win32com.client  # noqa: PLC0415 - optional dependency
        self._w = win32com.client
        self.voice = self._w.Dispatch("SAPI.SpVoice")

    def list_voices(self) -> list[str]:
        vs = self.voice.GetVoices()
        return [vs.Item(i).GetDescription() for i in range(vs.Count)]

    def audio_outputs(self) -> list[str]:
        outs = self.voice.GetAudioOutputs()
        return [outs.Item(i).GetDescription() for i in range(outs.Count)]

    def speak(self, text: str, voice: str | None = None, rate: int = 0,
              volume: int = 100, timeout: int = 120) -> SpeakResult:
        if not self.audio_outputs():
            return SpeakResult(False, 0.0, "", "no audio output device found")
        names = self.list_voices()
        picked = pick_voice(names, voice)
        if picked is None:
            return SpeakResult(False, 0.0, "",
                               f"no voice matched {voice!r}; "
                               f"available: {', '.join(names) or 'none'}")
        vs = self.voice.GetVoices()
        for i in range(vs.Count):
            if vs.Item(i).GetDescription() == picked:
                self.voice.Voice = vs.Item(i)
                break
        self.voice.Rate = max(-10, min(int(rate), 10))
        self.voice.Volume = max(0, min(int(volume), 100))

        started = time.monotonic()
        self.voice.Speak(text, self.SVSF_ASYNC)
        finished = bool(self.voice.WaitUntilDone(int(timeout * 1000)))
        elapsed = time.monotonic() - started
        if not finished:
            try:
                self.voice.Speak("", self.SVSF_PURGE)  # stop the stream
            except Exception:  # noqa: BLE001 - best-effort cleanup
                pass
            return SpeakResult(False, elapsed, picked,
                               f"did not finish within {timeout}s")
        state = int(self.voice.Status.RunningState)
        if state != self.SRSEDONE:
            return SpeakResult(False, elapsed, picked,
                               f"engine not idle after playback (state {state})")
        return SpeakResult(True, elapsed, picked, "playback completed")


def make_engine():
    """The one speech engine: Windows SAPI through pywin32.

    A PowerShell System.Speech fallback existed here and was removed after
    testing. It worked, but its startup cost varied enough (3s idle, well
    over a minute under load) to miss the dialer's ack window *after* the
    reminder had already played, which records handoff_failed for a call the
    person actually heard. One verified engine is better than two: a missing
    pywin32 now fails loudly, before anything is spoken, and writes no ack.
    """
    try:
        return SapiEngine()
    except Exception as exc:  # noqa: BLE001 - missing pywin32 / COM
        raise SystemExit(
            f"{APP_NAME}: Windows SAPI unavailable ({exc}).\n"
            f"  Install it with: python -m pip install --user pywin32\n"
            f"  Nothing was spoken and no ack was written, so the dialer will "
            f"record handoff_failed rather than a false handed_off.")


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog=APP_NAME,
        description="Speak a pending-training reminder with the Windows "
                    "voices, then write 'ready' to the dialer's ack file only "
                    "once the audio really played.")
    p.add_argument("--ack-file", default=None,
                   help="REQUIRED unless --preview/--list-voices: file the "
                        "dialer polls; 'ready' is written only after a "
                        "completed playback")
    p.add_argument("--voice", default=None,
                   help="voice name or substring, e.g. Zira")
    p.add_argument("--rate", type=int, default=0, help="-10..10 (default 0)")
    p.add_argument("--volume", type=int, default=100,
                   help="0..100 (default 100); 0 plays silently for a "
                        "no-noise test of the audio path")
    p.add_argument("--speak-timeout", type=int, default=120,
                   help="max seconds for one playback (default 120)")
    p.add_argument("--log", default=None,
                   help="optional evidence log file (numbers stay masked)")
    p.add_argument("--preview", action="store_true",
                   help="print the reminder text, speak nothing, write no ack")
    p.add_argument("--list-voices", action="store_true",
                   help="list installed voices and exit")
    p.add_argument("--name", default=None,
                   help="override DIALER_NAME (manual testing)")
    p.add_argument("--store", default=None,
                   help="override DIALER_STORE (manual testing)")
    p.add_argument("--modules", default=None,
                   help="override DIALER_MODULES, ';'-separated (manual testing)")
    return p


def main(argv: list[str] | None = None, engine=None) -> int:
    args = build_parser().parse_args(argv)

    if args.list_voices:
        eng = engine or make_engine()
        try:
            names = eng.list_voices()
        except Exception as exc:  # noqa: BLE001 - engine failure
            print(f"{APP_NAME}: cannot list voices: {exc}", file=sys.stderr)
            return EXIT_SETUP
        if not names:
            print(f"{APP_NAME}: no voices installed", file=sys.stderr)
            return EXIT_SETUP
        for n in names:
            print(n)
        return EXIT_OK

    name = args.name if args.name is not None else os.environ.get("DIALER_NAME", "")
    store = args.store if args.store is not None else os.environ.get("DIALER_STORE", "")
    modules_raw = (args.modules if args.modules is not None
                   else os.environ.get("DIALER_MODULES", ""))
    phone = os.environ.get("DIALER_PHONE", "")
    modules = split_modules(modules_raw)
    text = build_message(name, store, modules)

    if args.preview:
        print(text)
        print(f"({len(text.split())} words; preview only - nothing spoken, "
              f"no ack written)")
        return EXIT_OK

    if not args.ack_file:
        print(f"{APP_NAME}: --ack-file is required (or use --preview / "
              f"--list-voices)", file=sys.stderr)
        return EXIT_SETUP

    ack = Path(args.ack_file)
    if not ack.parent.is_dir():
        print(f"{APP_NAME}: ack folder does not exist: {ack.parent}",
              file=sys.stderr)
        return EXIT_SETUP
    probe = ack.with_name(ack.name + ".writetest")
    try:  # fail before speaking if the ack could never be written
        probe.write_text("x", encoding="utf-8")
        probe.unlink()
    except OSError as exc:
        print(f"{APP_NAME}: cannot write ack file {ack}: {exc}", file=sys.stderr)
        return EXIT_SETUP

    log = lambda ev, detail="": _log(args.log, ev, phone, detail)  # noqa: E731
    eng = engine or make_engine()
    log("start", f"engine={eng.name} words={len(text.split())} "
                 f"modules={len(modules)}")

    try:
        result = eng.speak(text, voice=args.voice, rate=args.rate,
                           volume=args.volume, timeout=args.speak_timeout)
    except Exception as exc:  # noqa: BLE001 - never ack on an exception
        log("error", f"speech raised: {exc}")
        return EXIT_SPEECH_FAILED

    if not result.ok:
        log("error", f"not acknowledging: {result.detail}")
        return EXIT_SPEECH_FAILED

    floor = min_play_seconds(text, args.rate)
    if result.seconds < floor:
        log("error", f"playback reported {result.seconds:.2f}s, below the "
                     f"{floor:.2f}s floor for this text - not acknowledging")
        return EXIT_SPEECH_FAILED

    try:
        write_ack(ack, {
            "played_at": datetime.now().isoformat(timespec="seconds"),
            "engine": eng.name,
            "voice": result.voice,
            "seconds": f"{result.seconds:.2f}",
            "modules": len(modules),
            "one_way": "yes",
        })
    except OSError as exc:
        log("error", f"could not write ack {ack}: {exc}")
        return EXIT_SPEECH_FAILED

    log("ready", f"playback {result.seconds:.2f}s with {result.voice}")
    print(f"{APP_NAME}: spoke {result.seconds:.2f}s; wrote 'ready' to {ack}")
    print(f"{APP_NAME}: pass --bridge-ack-timeout "
          f"{math.ceil(result.seconds) + ACK_MARGIN_SECONDS} to the dialer so "
          f"it waits for the reminder to finish before checking.")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
