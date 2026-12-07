#!/usr/bin/env python3
"""Interactive two-way voice bridge for sharpsell-dialer.

1. Speaks a personalized reminder incorporating the recipient's name, store,
   modules, and attribution to Pranav Khandelwal.
2. Listens for affirmative acknowledgement ('yes', 'haan', 'okay', 'sure', 'theek hai')
   using offline Vosk speech recognition over Bluetooth or chosen audio input.
3. Reprompts once upon silence (8s timeout).
4. On acknowledgement, plays goodbye and writes 'acknowledged' into --ack-file.
5. If disconnected, timed out, or interrupted, writes 'interrupted' into --ack-file
   and exits with code 1 so the dialer can schedule a redial.
"""

from __future__ import annotations

import argparse
import json
import os
import queue
import re
import sys
import time
from pathlib import Path
from typing import Any, Callable, Optional

# Keywords that confirm the recipient heard and acknowledged the message
AFFIRMATIVE_KEYWORDS = {
    "yes", "yeah", "yep", "yup", "yess", "ya", "es",
    "haan", "haa", "han", "ji",
    "ok", "okay", "sure", "right", "correct",
    "theek", "theek hai", "thik", "understood", "done",
}

# Words that indicate negation or an issue explanation rather than pure acknowledgement
NEGATIVE_OR_ISSUE_WORDS = {
    "no", "not", "never", "neither", "nahi", "na", "mat",
    "don't", "dont", "didn't", "didnt", "can't", "cant", "cannot",
    "won't", "wont", "unable", "issue", "issues", "problem", "problems",
    "trouble", "troubles", "error", "errors", "difficulty", "difficulties",
    "but", "however", "except", "actually",
}

RE_WORD = re.compile(r"[a-z0-9']+")


def clean_tokens(text: str) -> set[str]:
    return set(RE_WORD.findall(text.lower()))


def has_affirmative(text: str, word_confidences: Optional[list[float]] = None) -> bool:
    tokens = clean_tokens(text)
    if tokens & NEGATIVE_OR_ISSUE_WORDS:
        return False
    if word_confidences:
        high_conf = sum(1 for c in word_confidences if c > 0.6)
        if high_conf < 1 and len([c for c in word_confidences if c >= 0.5]) < 2:
            return False
    if tokens & AFFIRMATIVE_KEYWORDS:
        return True
    lower = text.lower()
    return any(p in lower for p in ("theek hai", "ji haan", "uh huh"))


def format_modules(modules_raw: str) -> str:
    parts = [p.strip() for p in re.split(r"[;,]", modules_raw) if p.strip()]
    if not parts:
        return "your assigned modules"
    if len(parts) == 1:
        return parts[0]
    if len(parts) == 2:
        return f"{parts[0]} and {parts[1]}"
    return f"{', '.join(parts[:-1])}, and {parts[-1]}"


DEFAULT_SCRIPT_FILE = Path(__file__).resolve().parent / "script.txt"


def load_script_templates(script_path: Optional[Path] = None) -> dict[str, str]:
    """Load [greeting], [reprompt], [goodbye] templates from script.txt."""
    path = script_path or DEFAULT_SCRIPT_FILE
    sections: dict[str, str] = {}
    if not path.exists():
        return sections
    current: Optional[str] = None
    buf: list[str] = []
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if line.startswith("#") and current is None:
            continue
        if line.lower() in ("[greeting]", "[greeting_short]", "[reprompt]", "[issue_ack]", "[goodbye]"):
            if current and buf:
                sections[current] = " ".join(buf).strip()
            current = line[1:-1].lower()
            buf = []
        elif current is not None and line and not line.startswith("#"):
            buf.append(line)
    if current and buf:
        sections[current] = " ".join(buf).strip()
    return sections


def _render_template(template: str, name: str, store: str = "", modules: str = "") -> str:
    return (
        template.replace("{name}", name)
        .replace("{store}", store)
        .replace("{modules}", modules)
    )


def compose_greeting(name: str, store: str, modules: str,
                     script_path: Optional[Path] = None,
                     style: str = "full") -> str:
    spoken_name = name.strip() or "there"
    spoken_store = store.strip() or "your store"
    spoken_modules = format_modules(modules)
    templates = load_script_templates(script_path)
    if style == "short":
        tpl_short = templates.get("greeting_short")
        if tpl_short:
            return _render_template(tpl_short, spoken_name, spoken_store, spoken_modules)
        return (
            f"Hello {spoken_name}, this is Cleo calling regarding {spoken_store}. "
            f"Your SharpSell training for {spoken_modules} is still pending today. "
            "Please complete it at the earliest and say Yes to confirm."
        )
    tpl = templates.get("greeting")
    if tpl:
        return _render_template(tpl, spoken_name, spoken_store, spoken_modules)
    return (
        f"Hello {spoken_name}, I am Cleo a senior AI assistant calling you "
        f"regarding {spoken_store}. Your SharpSell training platform modules for {spoken_modules} "
        "are still pending and the deadline is approaching fast, so please complete them today "
        "at the earliest. If you understood what I told you, just say Yes to acknowledge this message."
    )


def compose_reprompt(name: str, script_path: Optional[Path] = None) -> str:
    spoken_name = name.strip() or "there"
    tpl = load_script_templates(script_path).get("reprompt")
    if tpl:
        return _render_template(tpl, spoken_name)
    return f"Are you still there, {spoken_name}? Please say Yes to confirm you understand."


def compose_issue_ack(name: str, script_path: Optional[Path] = None) -> str:
    spoken_name = name.strip() or "there"
    tpl = load_script_templates(script_path).get("issue_ack")
    if tpl:
        return _render_template(tpl, spoken_name)
    return (
        "I have heard your issue and will report it to the higher authorities. "
        "If you have any more issues, say that, or say Yes to acknowledge this message."
    )


def compose_goodbye(name: str, script_path: Optional[Path] = None) -> str:
    spoken_name = name.strip() or "there"
    tpl = load_script_templates(script_path).get("goodbye")
    if tpl:
        return _render_template(tpl, spoken_name)
    return f"Thank you, {spoken_name}. Have a great day. Goodbye!"


def play_pcm_chunked(
    sr: int,
    ch: int,
    pcm_bytes: bytes,
    output_device: Optional[Any] = None,
    chunk_ms: int = 200,
    should_stop: Optional[Callable[[], bool]] = None,
) -> tuple[float, float, bool]:
    """Play int16 PCM in ~200ms chunks, checking should_stop() between chunks.

    Returns (seconds_played, total_seconds, stopped_early).
    """
    import sounddevice as sd

    bytes_per_sec = sr * ch * 2
    if bytes_per_sec <= 0 or not pcm_bytes:
        return 0.0, 0.0, False
    total_seconds = len(pcm_bytes) / bytes_per_sec
    chunk_bytes = max(ch * 2, int(sr * (chunk_ms / 1000.0)) * ch * 2)
    played_bytes = 0
    stopped_early = False

    with sd.RawOutputStream(samplerate=sr, channels=ch, dtype="int16", device=output_device) as out_stream:
        for offset in range(0, len(pcm_bytes), chunk_bytes):
            if should_stop is not None and should_stop():
                stopped_early = True
                break
            chunk = pcm_bytes[offset:offset + chunk_bytes]
            out_stream.write(chunk)
            played_bytes += len(chunk)
            if should_stop is not None and should_stop():
                stopped_early = True
                break

    return played_bytes / bytes_per_sec, total_seconds, stopped_early


def play_wav_file(wav_path: Path, output_device: Optional[Any] = None) -> None:
    """Play a PCM WAV file to the specified sounddevice output endpoint."""
    import wave
    import sounddevice as sd

    with wave.open(str(wav_path), "rb") as wf:
        sr = wf.getframerate()
        ch = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        frames = wf.readframes(wf.getnframes())

    dtype_map = {1: "int8", 2: "int16", 4: "int32"}
    dtype = dtype_map.get(sampwidth)
    if not dtype:
        raise ValueError(f"Unsupported WAV sample width: {sampwidth} bytes")

    with sd.RawOutputStream(samplerate=sr, channels=ch, dtype=dtype, device=output_device) as out_stream:
        out_stream.write(frames)


def pcm16_stats(chunks: list[bytes]) -> tuple[int, float]:
    """Return (peak_int16, rms_int16) for a list of int16 PCM byte chunks."""
    raw = b"".join(chunks)
    if not raw:
        return 0, 0.0
    import numpy as np
    arr = np.frombuffer(raw, dtype=np.int16).astype(np.float32)
    if arr.size == 0:
        return 0, 0.0
    peak = int(np.max(np.abs(arr)))
    rms = float(np.sqrt(np.mean(arr * arr)))
    return peak, rms


def normalize_pcm16_float(chunks: list[bytes], target_dbfs: float = -3.0):
    """Peak-normalize int16 PCM chunks to target_dbfs (-3 dBFS) without clipping."""
    import numpy as np
    raw = b"".join(chunks)
    if not raw:
        return np.zeros(0, dtype=np.float32)
    arr = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    peak = float(np.max(np.abs(arr))) if arr.size else 0.0
    if peak <= 1e-6:
        return arr
    target_amp = 10.0 ** (target_dbfs / 20.0)
    gain = target_amp / peak
    return np.clip(arr * gain, -1.0, 1.0)


def _boost_pcm16_float(chunks: list[bytes], gain: float = 3.0):
    """Compatibility wrapper: peak-normalize to -3 dBFS without clipping."""
    return normalize_pcm16_float(chunks, target_dbfs=-3.0)


def resample_pcm16(data: bytes, src_rate: int, dst_rate: int = 16000) -> bytes:
    """Resample mono int16 PCM bytes from src_rate to dst_rate."""
    if not data or src_rate <= 0 or src_rate == dst_rate:
        return data
    import numpy as np
    arr = np.frombuffer(data, dtype=np.int16).astype(np.float32)
    if arr.size == 0:
        return data
    dst_len = max(1, int(round(arr.size * dst_rate / src_rate)))
    x_old = np.linspace(0.0, 1.0, num=arr.size, endpoint=False)
    x_new = np.linspace(0.0, 1.0, num=dst_len, endpoint=False)
    resampled = np.interp(x_new, x_old, arr)
    np.clip(resampled, -32768.0, 32767.0, out=resampled)
    return resampled.astype(np.int16).tobytes()


def _open_input_stream(sd, input_device: Optional[Any], target_rate: int,
                       callback, blocksize_ms: float = 125.0):
    """Open input_device at its native sample rate and resample to target_rate.
    Never falls back to a physical microphone when input_device is specified.
    """
    native_rate = target_rate
    if input_device is not None:
        try:
            info = sd.query_devices(input_device, "input")
            sr = int(round(float(info.get("default_samplerate") or target_rate)))
            if sr > 0:
                native_rate = sr
        except Exception:
            native_rate = target_rate

    blocksize = max(256, int(round(native_rate * blocksize_ms / 1000.0)))

    def _wrapped_cb(indata, frames, time_info, status):
        raw = bytes(indata)
        if native_rate != target_rate:
            raw = resample_pcm16(raw, native_rate, target_rate)
        callback(raw, frames, time_info, status)

    return sd.RawInputStream(
        samplerate=native_rate,
        blocksize=blocksize,
        device=input_device,
        dtype="int16",
        channels=1,
        callback=_wrapped_cb,
    )


def transcribe_turn_with_reason(
    chunks: list[bytes],
    sample_rate: int = 16000,
    fallback_text: str = "",
    wav_path: Optional[Path] = None,
) -> tuple[str, str, str]:
    """Segment speech, peak-normalize to -3 dBFS, save WAV if requested,
    and transcribe via stt_providers.transcribe().

    Returns (text, provider, error_code).
    """
    import tempfile
    import numpy as np
    from stt_providers import extract_speech_pcm, save_pcm16_wav, transcribe as stt_transcribe

    speech_pcm, peak, rms, seg_err = extract_speech_pcm(chunks, sample_rate=sample_rate)
    if seg_err:
        # Save raw WAV if any audio exists so user can inspect quiet turns
        raw = b"".join(chunks)
        if wav_path is not None and raw:
            try:
                save_pcm16_wav(wav_path, raw, sample_rate=sample_rate)
            except Exception:
                pass
        fb = fallback_text.strip()
        if fb:
            return fb, "vosk (low confidence)", ""
        return "", "none", seg_err

    # Peak-normalize speech_pcm to -3 dBFS without clipping
    arr = np.frombuffer(speech_pcm, dtype=np.int16).astype(np.float32)
    spk = float(np.max(np.abs(arr))) if arr.size else 0.0
    if spk > 0:
        target_amp = 32767.0 * (10.0 ** (-3.0 / 20.0))
        arr = np.clip(arr * (target_amp / spk), -32768.0, 32767.0)
    norm_pcm = arr.astype(np.int16).tobytes()

    cleanup = False
    target_wav = wav_path
    if target_wav is None:
        fd, tmp_name = tempfile.mkstemp(suffix=".wav", prefix="cleo_turn_")
        os.close(fd)
        target_wav = Path(tmp_name)
        cleanup = True

    try:
        save_pcm16_wav(target_wav, norm_pcm, sample_rate=sample_rate)
        txt, _lang, provider, err = stt_transcribe(target_wav, fallback_text=fallback_text)
        return txt, provider, err
    finally:
        if cleanup and target_wav.exists():
            try:
                target_wav.unlink()
            except OSError:
                pass


def transcribe_pcm_chunks(
    chunks: list[bytes],
    sample_rate: int = 16000,
    fallback_text: str = "",
) -> str:
    """Transcribe recorded int16 PCM audio chunks using stt_providers chain."""
    txt, _provider, _err = transcribe_turn_with_reason(
        chunks, sample_rate=sample_rate, fallback_text=fallback_text
    )
    return txt


def format_call_transcript(
    turns: list[tuple[str, str]],
    name: str = "",
    phone: str = "",
    store: str = "",
    outcome: str = "",
    timestamp: str = "",
    provider: str = "",
) -> tuple[str, str]:
    """Return (full_file_text, clean_excel_text) for a call transcript."""
    from datetime import datetime

    ts = timestamp or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    dialogue_lines = [f"{speaker}: {text}" for speaker, text in turns if text.strip()]
    body = "\n".join(dialogue_lines)
    excel_text = f"[STT: {provider}]\n{body}" if provider else body
    prov_part = f" | STT: {provider}" if provider else ""
    header = (
        f"Call Transcript - {name or 'Team Member'} ({phone or 'unknown'})\n"
        f"Store: {store or 'N/A'} | Time: {ts} | Outcome: {outcome or 'unknown'}{prov_part}\n"
        + "-" * 50
    )
    file_text = f"{header}\n{body}\n"
    return file_text, excel_text


class SAPISpeaker:
    """Windows SAPI text-to-speech engine using pywin32."""

    def __init__(self, voice_hint: Optional[str] = None, volume: int = 100):
        import win32com.client
        self.speaker = win32com.client.Dispatch("SAPI.SpVoice")
        self.speaker.Volume = max(0, min(100, volume))
        if voice_hint:
            self.set_voice(voice_hint)

    def set_voice(self, hint: str) -> bool:
        hint_lower = hint.lower()
        for v in self.speaker.GetVoices():
            desc = v.GetDescription().lower()
            if hint_lower in desc:
                self.speaker.Voice = v
                return True
        return False

    def speak(self, text: str, output_device: Optional[Any] = None) -> None:
        if output_device is None:
            self.speaker.Speak(text, 0)
            return

        import tempfile, win32com.client

        tmp_path = Path(tempfile.gettempdir()) / f"tts_{os.getpid()}_{time.time_ns()}.wav"
        try:
            stream = win32com.client.Dispatch("SAPI.SpFileStream")
            stream.Open(str(tmp_path), 3)  # SSFMCreateForWrite = 3
            self.speaker.AudioOutputStream = stream
            self.speaker.Speak(text, 0)
            stream.Close()
            self.speaker.AudioOutputStream = None

            try:
                play_wav_file(tmp_path, output_device=output_device)
            except Exception as e:
                print(f"[warning] Playback stream error ({e}); falling back to default speaker", file=sys.stderr)
                self.speaker.Speak(text, 0)
        finally:
            if tmp_path.exists():
                tmp_path.unlink()


class NeuralSpeaker:
    """Clear Indian English neural TTS via edge-tts, with SAPI fallback if offline."""

    def __init__(self, voice: str = "en-IN-NeerjaNeural", rate: str = "+15%",
                 fallback_voice: Optional[str] = None, volume: int = 100):
        self.voice = voice
        self.rate = rate
        self._fallback = SAPISpeaker(voice_hint=fallback_voice, volume=volume)

    def synthesize(self, text: str) -> Optional[tuple[int, int, bytes]]:
        """Pre-synthesize text into (sample_rate, channels, int16_pcm_bytes)."""
        import asyncio
        import edge_tts
        import miniaudio

        async def _synth() -> bytes:
            comm = edge_tts.Communicate(text, self.voice, rate=self.rate)
            chunks: list[bytes] = []
            async for chunk in comm.stream():
                if chunk["type"] == "audio":
                    chunks.append(chunk["data"])
            return b"".join(chunks)

        last_err: Exception | None = None
        for attempt in range(2):
            try:
                mp3_bytes = asyncio.run(_synth())
                if not mp3_bytes:
                    raise RuntimeError("empty audio from edge-tts")
                decoded = miniaudio.decode(mp3_bytes, output_format=miniaudio.SampleFormat.SIGNED16)
                return decoded.sample_rate, decoded.nchannels, bytes(decoded.samples)
            except Exception as e:
                last_err = e
                if attempt == 0:
                    time.sleep(0.4)
        print(f"[warning] Neural TTS synthesis failed ({last_err}); will use SAPI fallback", file=sys.stderr)
        return None

    def play_pcm(self, sr: int, ch: int, pcm_bytes: bytes, output_device: Optional[Any] = None) -> None:
        import sounddevice as sd
        with sd.RawOutputStream(samplerate=sr, channels=ch, dtype="int16", device=output_device) as out_stream:
            out_stream.write(pcm_bytes)

    def speak(self, text: str, output_device: Optional[Any] = None) -> None:
        pcm = self.synthesize(text)
        if pcm is not None:
            try:
                self.play_pcm(pcm[0], pcm[1], pcm[2], output_device=output_device)
                return
            except Exception as e:
                print(f"[warning] Neural TTS playback error ({e}); using SAPI fallback", file=sys.stderr)
        self._fallback.speak(text, output_device=output_device)


def normalize_pcm16(data: bytes, target_dbfs: float = -3.0,
                    min_peak: int = 50, max_gain: float = 10.0) -> bytes:
    """Peak-normalize int16 PCM bytes to target_dbfs (-3 dBFS) without clipping."""
    if not data:
        return data
    try:
        import numpy as np
        arr = np.frombuffer(data, dtype=np.int16).astype(np.float32)
        peak = float(np.max(np.abs(arr))) if arr.size else 0.0
        if peak < min_peak:
            return data
        target_amp = 32767.0 * (10.0 ** (target_dbfs / 20.0))
        gain = min(target_amp / peak, max_gain)
        arr *= gain
        np.clip(arr, -32768.0, 32767.0, out=arr)
        return arr.astype(np.int16).tobytes()
    except Exception:
        return data


def _boost_pcm16(data: bytes, gain: float = 3.0) -> bytes:
    """Compatibility wrapper: peak-normalize to -3 dBFS without clipping."""
    return normalize_pcm16(data, target_dbfs=-3.0)


def play_pcm_chunked(
    sr: int,
    ch: int,
    pcm_bytes: bytes,
    output_device: Optional[Any] = None,
    chunk_ms: int = 200,
    should_stop: Optional[Callable[[], bool]] = None,
) -> tuple[float, float, bool]:
    """Play int16 PCM in ~200ms chunks, checking should_stop() between chunks.

    Returns (seconds_played, total_seconds, stopped_early).
    """
    import sounddevice as sd

    bytes_per_sec = sr * ch * 2
    if bytes_per_sec <= 0 or not pcm_bytes:
        return 0.0, 0.0, False
    total_seconds = len(pcm_bytes) / bytes_per_sec
    chunk_bytes = max(ch * 2, int(sr * (chunk_ms / 1000.0)) * ch * 2)
    played_bytes = 0
    stopped_early = False

    with sd.RawOutputStream(samplerate=sr, channels=ch, dtype="int16", device=output_device) as out_stream:
        for offset in range(0, len(pcm_bytes), chunk_bytes):
            if should_stop is not None and should_stop():
                stopped_early = True
                break
            chunk = pcm_bytes[offset:offset + chunk_bytes]
            out_stream.write(chunk)
            played_bytes += len(chunk)
            if should_stop is not None and should_stop():
                stopped_early = True
                break

    return played_bytes / bytes_per_sec, total_seconds, stopped_early


class OfflineRecognizer:
    """Vosk-based offline speech recognizer."""

    def __init__(self, model_path: Optional[Path] = None, sample_rate: int = 16000):
        from vosk import Model, KaldiRecognizer
        if model_path is None or not model_path.exists():
            default_model = Path(__file__).resolve().parent / "model"
            if default_model.exists():
                model_path = default_model
            else:
                raise FileNotFoundError(
                    f"Vosk model not found at {model_path or default_model}. "
                    "Run setup_audio.py --download-model first."
                )
        self.sample_rate = sample_rate
        self.model = Model(str(model_path))
        self.recognizer = KaldiRecognizer(self.model, sample_rate)
        self.recognizer.SetWords(True)
        self.last_confidences: list[float] = []

    def accept_waveform(self, data: bytes) -> tuple[bool, str]:
        if self.recognizer.AcceptWaveform(data):
            res = json.loads(self.recognizer.Result())
            self.last_confidences = [
                float(w.get("conf", 1.0))
                for w in res.get("result", [])
                if isinstance(w, dict) and "conf" in w
            ]
            return True, res.get("text", "")
        else:
            partial = json.loads(self.recognizer.PartialResult())
            self.last_confidences = []
            return False, partial.get("partial", "")

    def final_result(self) -> str:
        res = json.loads(self.recognizer.FinalResult())
        self.last_confidences = [
            float(w.get("conf", 1.0))
            for w in res.get("result", [])
            if isinstance(w, dict) and "conf" in w
        ]
        return res.get("text", "")


def find_virtual_audio_devices() -> tuple[Optional[int], Optional[int]]:
    """Find VB-Cable + Voicemeeter virtual audio endpoints for silent 2-way call routing.

    Pipe 1 (TTS -> WhatsApp Mic): CABLE Input -> CABLE Output
    Pipe 2 (WhatsApp Speaker -> Vosk): VoiceMeeter Input -> Voicemeeter Out B1
    """
    try:
        import sounddevice as sd
        devices = sd.query_devices()
    except Exception:
        return None, None

    in_dev, out_dev = None, None
    # 1. Prefer VB-Cable for TTS output so it stays isolated from Voicemeeter
    for idx, d in enumerate(devices):
        name = d["name"].lower()
        if d["max_output_channels"] > 0:
            if "cable input" in name or ("vb-audio virtual" in name and "16 ch" not in name):
                out_dev = idx
                break
    if out_dev is None:
        for idx, d in enumerate(devices):
            name = d["name"].lower()
            if d["max_output_channels"] > 0 and "voicemeeter input" in name:
                out_dev = idx
                break

    # 2. Prefer Voicemeeter Out B1 (or CABLE-B Output) for silent incoming speech
    for idx, d in enumerate(devices):
        name = d["name"].lower()
        if d["max_input_channels"] > 0:
            if "voicemeeter out b1" in name or "cable-b output" in name:
                in_dev = idx
                break
    if in_dev is None:
        for idx, d in enumerate(devices):
            name = d["name"].lower()
            if d["max_input_channels"] > 0 and "voicemeeter out" in name:
                in_dev = idx
                break

    # 3. Fallback to physical Microphone Array (never CABLE Output)
    if in_dev is None:
        for idx, d in enumerate(devices):
            name = d["name"].lower()
            if d["max_input_channels"] > 0 and "microphone" in name and "cable" not in name:
                in_dev = idx
                break
    return in_dev, out_dev


def find_bluetooth_devices(hint: Optional[str] = None) -> tuple[Optional[int], Optional[int]]:
    try:
        import sounddevice as sd
        devices = sd.query_devices()
    except Exception:
        return None, None

    in_dev, out_dev = None, None
    hint_lower = hint.lower() if hint else None

    # First priority: matching hint (e.g. 'm05' or phone name)
    if hint_lower:
        for idx, d in enumerate(devices):
            name = d["name"].lower()
            if hint_lower in name:
                if d["max_output_channels"] > 0 and out_dev is None:
                    out_dev = idx
                if d["max_input_channels"] > 0 and in_dev is None:
                    in_dev = idx

    if in_dev is not None and out_dev is not None:
        return in_dev, out_dev

    # Second priority: any hands-free Bluetooth audio device
    for idx, d in enumerate(devices):
        name = d["name"].lower()
        if "hands-free" in name or "bthhfenum" in name:
            if d["max_output_channels"] > 0 and out_dev is None:
                out_dev = idx
            if d["max_input_channels"] > 0 and in_dev is None:
                in_dev = idx

    return in_dev, out_dev


class InteractiveSession:
    """Coordinates dialogue playback and voice acknowledgment."""

    def __init__(
        self,
        name: str,
        store: str,
        modules: str,
        speaker: Any,
        recognizer: Optional[Any] = None,
        timeout: float = 8.0,
        input_device: Optional[Any] = None,
        output_device: Optional[Any] = None,
        ack_file: Optional[Path] = None,
        audio_file: Optional[Path] = None,
        recognizer_getter: Optional[Callable[[], Any]] = None,
        wait_signal_file: Optional[Path] = None,
        phone: str = "",
        recordings_dir: Optional[Path] = None,
        transcript_file: Optional[Path] = None,
        issue_window_seconds: float = 0.0,
        call_id: str = "",
        result_file: Optional[Path] = None,
        script_style: str = "full",
    ):
        self.name = name
        self.store = store
        self.modules = modules
        self.speaker = speaker
        self.recognizer = recognizer
        self._recognizer_getter = recognizer_getter
        self.timeout = timeout
        self.input_device = input_device
        self.output_device = output_device
        self.ack_file = ack_file
        self.audio_file = audio_file
        self.wait_signal_file = wait_signal_file
        self.phone = phone
        self.recordings_dir = recordings_dir
        self.transcript_file = transcript_file
        self.issue_window_seconds = issue_window_seconds
        self.call_id = call_id
        self.result_file = result_file
        self.script_style = script_style
        self.outcome = "unresolved"
        self._last_transcript: str = ""
        self._last_turn_chunks: list[bytes] = []
        self._last_turn_vosk: list[str] = []
        self._instant_hello_text: str = ""

    def _save_transcript(
        self,
        dialogue_slots: list[tuple[str, str]],
        cre_turns: list[tuple[int, list[bytes], str]],
        sample_rate: int,
        outcome: str,
        metrics: Optional[dict[str, Any]] = None,
    ) -> None:
        from datetime import datetime

        turns = list(dialogue_slots)
        cre_texts: list[str] = []
        providers_used: list[str] = []
        turn_errors: list[str] = []
        call_dir = self.result_file.parent if self.result_file is not None else None

        for turn_idx, (slot_idx, chunks, fallback) in enumerate(cre_turns, start=1):
            wav_path = None
            if call_dir is not None:
                is_issue = (turn_idx == len(cre_turns) and self.issue_window_seconds > 0 and outcome == "acknowledged")
                fname = "issue.wav" if is_issue else f"turn{turn_idx}_cre.wav"
                wav_path = call_dir / fname
            cre_text, provider, err_code = transcribe_turn_with_reason(
                chunks, sample_rate=sample_rate, fallback_text=fallback, wav_path=wav_path
            )
            if provider and provider != "none" and provider not in providers_used:
                providers_used.append(provider)
            if cre_text:
                cre_texts.append(cre_text)
                if provider == "vosk (low confidence)":
                    turns[slot_idx] = ("CRE", f"{cre_text} [low confidence]")
                else:
                    turns[slot_idx] = ("CRE", cre_text)
            else:
                reason = err_code or "HEARD_BUT_UNINTELLIGIBLE"
                turn_errors.append(reason)
                turns[slot_idx] = ("CRE", f"[{reason}]")

        ts_human = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        ts_file = datetime.now().strftime("%Y%m%d_%H%M%S")
        provider_label = ", ".join(providers_used) if providers_used else ""
        file_text, excel_text = format_call_transcript(
            turns,
            name=self.name,
            phone=self.phone,
            store=self.store,
            outcome=outcome,
            timestamp=ts_human,
            provider=provider_label,
        )

        if self.recordings_dir is not None:
            try:
                self.recordings_dir.mkdir(parents=True, exist_ok=True)
                safe_name = re.sub(r"[^A-Za-z0-9_-]+", "_", self.name.strip() or "contact").strip("_")
                digits = "".join(ch for ch in self.phone if ch.isdigit())[-10:] or "unknown"
                out_path = self.recordings_dir / f"{safe_name}_{digits}_{ts_file}.txt"
                out_path.write_text(file_text, encoding="utf-8")
                print(f"[Transcript] Saved to {out_path}")
            except Exception as exc:
                print(f"[warning] Failed to save transcript file: {exc}", file=sys.stderr)

        if self.transcript_file is not None:
            try:
                self.transcript_file.parent.mkdir(parents=True, exist_ok=True)
                self.transcript_file.write_text(excel_text, encoding="utf-8")
            except Exception as exc:
                print(f"[warning] Failed to write bridge transcript file: {exc}", file=sys.stderr)
        self._last_transcript = excel_text
        combined_cre = " ".join(t for t in cre_texts if t).strip()
        if metrics is not None:
            metrics["cre_text"] = combined_cre or metrics.get("cre_text", "")
            metrics["cre_spoke"] = bool(metrics.get("cre_spoke") or combined_cre)
            if provider_label:
                metrics["stt_provider"] = provider_label
            if not combined_cre and turn_errors and not metrics.get("failure_reason"):
                metrics["failure_reason"] = turn_errors[-1]
        self.write_result_json(outcome, transcript=excel_text, metrics=metrics)

    def write_result_json(self, outcome: str, transcript: str | None = None,
                          failure_reason: str | None = None,
                          metrics: Optional[dict[str, Any]] = None) -> None:
        if self.result_file is None:
            return
        try:
            self.result_file.parent.mkdir(parents=True, exist_ok=True)
            payload: dict[str, Any] = {
                "call_id": self.call_id,
                "phone": self.phone,
                "outcome": outcome,
                "transcript": transcript if transcript is not None else self._last_transcript,
            }
            if failure_reason:
                payload["failure_reason"] = failure_reason
            if metrics:
                payload.update(metrics)
            tmp = self.result_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            tmp.replace(self.result_file)
        except Exception as exc:
            print(f"[warning] Failed to write result.json: {exc}", file=sys.stderr)

    def write_ack(self, outcome: str, failure_reason: str | None = None,
                  metrics: Optional[dict[str, Any]] = None) -> None:
        self.outcome = outcome
        self.write_result_json(outcome, failure_reason=failure_reason, metrics=metrics)
        if self.ack_file:
            try:
                self.ack_file.parent.mkdir(parents=True, exist_ok=True)
                self.ack_file.write_text(outcome, encoding="utf-8")
            except Exception as e:
                print(f"[warning] Failed to write ack file: {e}", file=sys.stderr)

    def run_dialogue(self) -> bool:
        """Runs prompt -> listen -> reprompt -> listen -> goodbye.

        Returns True if acknowledged, False if interrupted/timeout.
        """
        import sounddevice as sd

        # 1. Pre-synthesize greeting while waiting for pickup signal (if configured)
        pre_pcm = None
        greeting = compose_greeting(self.name, self.store, self.modules, style=self.script_style)
        if self.wait_signal_file is not None:
            if not (self.audio_file and self.audio_file.exists()) and hasattr(self.speaker, "synthesize"):
                pre_pcm = self.speaker.synthesize(greeting)
            if self.recognizer is None and self._recognizer_getter is not None:
                self.recognizer = self._recognizer_getter()
            if not self._wait_for_go_or_hello(self.wait_signal_file):
                print("[Bridge] Call did not connect (abort signal); exiting quietly.")
                return False

        from datetime import datetime
        connected_mono = time.monotonic()
        connected_at = datetime.now().isoformat(timespec="seconds")

        # Pre-synthesize reprompt & goodbye in background so response is instant (<0.05s)
        import threading
        pre_extra: dict[str, Any] = {"reprompt": None, "goodbye": None}
        reprompt_text = compose_reprompt(self.name)
        goodbye_text = compose_goodbye(self.name)

        def _pre_extra() -> None:
            if hasattr(self.speaker, "synthesize"):
                pre_extra["goodbye"] = self.speaker.synthesize(goodbye_text)
                pre_extra["reprompt"] = self.speaker.synthesize(reprompt_text)

        extra_thread = threading.Thread(target=_pre_extra, daemon=True)
        extra_thread.start()

        if self.recognizer is None and self._recognizer_getter is not None:
            self.recognizer = self._recognizer_getter()

        if not self.recognizer:
            print("[warning] No recognizer active; treating as acknowledged in preview mode.")
            self.write_ack("acknowledged")
            return True

        # Open microphone stream BEFORE greeting playback starts (P2 requirement 3)
        audio_q: queue.Queue[bytes] = queue.Queue()

        def _audio_callback(indata, frames, time_info, status):
            if status:
                print(f"[audio status] {status}", file=sys.stderr)
            audio_q.put(bytes(indata))

        sample_rate = self.recognizer.sample_rate
        try:
            stream = _open_input_stream(
                sd, self.input_device, sample_rate, _audio_callback, blocksize_ms=125.0
            )
        except Exception as e:
            print(f"[error] INPUT_DEVICE_FAILED: cannot open input device {self.input_device!r} ({e})", file=sys.stderr)
            self.write_ack("technical_failure", failure_reason="INPUT_DEVICE_FAILED")
            return False

        dialogue_slots: list[tuple[str, str]] = []
        cre_turns: list[tuple[int, list[bytes], str]] = []
        if self._instant_hello_text:
            dialogue_slots.append(("CRE", self._instant_hello_text))
        dialogue_slots.append(("AI", greeting))

        first_audio_from_cre_at: str | None = None
        peak_audio_level = 0
        greeting_started_at = datetime.now().isoformat(timespec="seconds")
        greeting_seconds_played = 0.0
        greeting_total_seconds = 0.0
        hung_up_by_cre = False
        early_acknowledged = False
        early_chunks: list[bytes] = []
        early_vosk: list[str] = []

        def _check_hangup_signal() -> bool:
            if self.wait_signal_file is None:
                return False
            try:
                if self.wait_signal_file.exists():
                    sig = self.wait_signal_file.read_text(encoding="utf-8", errors="replace").strip().lower()
                    return ("hangup" in sig or "abort" in sig)
            except OSError:
                pass
            return False

        def _poll_during_greeting() -> bool:
            nonlocal first_audio_from_cre_at, peak_audio_level, hung_up_by_cre, early_acknowledged
            if _check_hangup_signal():
                hung_up_by_cre = True
                return True
            while not audio_q.empty():
                chunk = audio_q.get_nowait()
                early_chunks.append(chunk)
                cpk, _ = pcm16_stats([chunk])
                if cpk > peak_audio_level:
                    peak_audio_level = cpk
                if cpk >= 150 and first_audio_from_cre_at is None:
                    first_audio_from_cre_at = datetime.now().isoformat(timespec="seconds")
                if self.recognizer is not None:
                    _, txt = self.recognizer.accept_waveform(normalize_pcm16(chunk))
                    if txt and txt.strip():
                        cleaned = txt.strip()
                        early_vosk.append(cleaned)
                        confs = getattr(self.recognizer, "last_confidences", None)
                        if has_affirmative(cleaned, word_confidences=confs):
                            early_acknowledged = True
                            return True
            return False

        acknowledged = False
        heard_issue_turn = False

        with stream:
            # Speak greeting in ~200ms chunks so we can stop immediately on hangup or early ack
            if self.audio_file and self.audio_file.exists():
                print(f"[Audio File] Playing {self.audio_file}")
                t_g = time.monotonic()
                play_wav_file(self.audio_file, output_device=self.output_device)
                greeting_seconds_played = round(time.monotonic() - t_g, 2)
                greeting_total_seconds = max(greeting_seconds_played, 0.1)
            else:
                if pre_pcm is None and hasattr(self.speaker, "synthesize"):
                    pre_pcm = self.speaker.synthesize(greeting)
                if pre_pcm is not None:
                    print(f"[Speaker] {greeting}")
                    greeting_seconds_played, greeting_total_seconds, _ = play_pcm_chunked(
                        pre_pcm[0], pre_pcm[1], pre_pcm[2],
                        output_device=self.output_device,
                        chunk_ms=200,
                        should_stop=_poll_during_greeting,
                    )
                else:
                    print(f"[Speaker] {greeting}")
                    t_g = time.monotonic()
                    self._speak(greeting)
                    greeting_seconds_played = round(time.monotonic() - t_g, 2)
                    greeting_total_seconds = max(greeting_seconds_played, 0.1)

            if early_chunks:
                _poll_during_greeting()

            if early_acknowledged:
                acknowledged = True
                cre_turns.append((len(dialogue_slots), list(early_chunks), " ".join(early_vosk)))
                dialogue_slots.append(("CRE", ""))
            elif not hung_up_by_cre:
                print("[Bridge] Listening for acknowledgement ('Yes' / 'Haan')...")
                acknowledged = self._listen_for_affirmative(audio_q, timeout=self.timeout)
                tpk, _ = pcm16_stats(self._last_turn_chunks)
                if tpk > peak_audio_level:
                    peak_audio_level = tpk
                if tpk >= 150 and first_audio_from_cre_at is None:
                    first_audio_from_cre_at = datetime.now().isoformat(timespec="seconds")
                if self._last_turn_vosk and not acknowledged:
                    heard_issue_turn = True
                cre_turns.append((len(dialogue_slots), list(self._last_turn_chunks), " ".join(self._last_turn_vosk)))
                dialogue_slots.append(("CRE", ""))

                if _check_hangup_signal():
                    hung_up_by_cre = True

                if not acknowledged and not hung_up_by_cre:
                    print(f"[Speaker] {reprompt_text}")
                    dialogue_slots.append(("AI", reprompt_text))
                    while not audio_q.empty():
                        audio_q.get_nowait()
                    extra_thread.join(timeout=2.0)
                    if pre_extra["reprompt"] is not None and hasattr(self.speaker, "play_pcm"):
                        rp = pre_extra["reprompt"]
                        play_pcm_chunked(rp[0], rp[1], rp[2], output_device=self.output_device,
                                         chunk_ms=200, should_stop=_check_hangup_signal)
                    else:
                        self._speak(reprompt_text)
                    if _check_hangup_signal():
                        hung_up_by_cre = True
                    else:
                        print("[Bridge] Listening after reprompt...")
                        acknowledged = self._listen_for_affirmative(audio_q, timeout=self.timeout)
                        tpk2, _ = pcm16_stats(self._last_turn_chunks)
                        if tpk2 > peak_audio_level:
                            peak_audio_level = tpk2
                        if tpk2 >= 150 and first_audio_from_cre_at is None:
                            first_audio_from_cre_at = datetime.now().isoformat(timespec="seconds")
                        if self._last_turn_vosk and not acknowledged:
                            heard_issue_turn = True
                        cre_turns.append((len(dialogue_slots), list(self._last_turn_chunks), " ".join(self._last_turn_vosk)))
                        dialogue_slots.append(("CRE", ""))
                        if _check_hangup_signal():
                            hung_up_by_cre = True

            if acknowledged:
                print(f"[Speaker] {goodbye_text}")
                dialogue_slots.append(("AI", goodbye_text))
                try:
                    extra_thread.join(timeout=2.0)
                    if pre_extra["goodbye"] is not None and hasattr(self.speaker, "play_pcm"):
                        gb = pre_extra["goodbye"]
                        self.speaker.play_pcm(gb[0], gb[1], gb[2], output_device=self.output_device)
                    else:
                        self._speak(goodbye_text)
                except Exception as e:
                    print(f"[warning] Goodbye playback interrupted ({e}); still recording acknowledgement", file=sys.stderr)

                if self.issue_window_seconds > 0:
                    while not audio_q.empty():
                        audio_q.get_nowait()
                    print(f"[Bridge] Listening up to {int(self.issue_window_seconds)}s for any issues (or until call ends)...")
                    issue_chunks, issue_vosk = self._record_issue_window(audio_q, duration=self.issue_window_seconds)
                    ipk, _ = pcm16_stats(issue_chunks)
                    if ipk > peak_audio_level:
                        peak_audio_level = ipk
                    if issue_chunks:
                        cre_turns.append((len(dialogue_slots), issue_chunks, issue_vosk))
                        dialogue_slots.append(("CRE", ""))

        hangup_at = datetime.now().isoformat(timespec="seconds")
        call_seconds = round(time.monotonic() - connected_mono, 2)
        percent_heard = (
            min(100.0, round(100.0 * greeting_seconds_played / greeting_total_seconds, 1))
            if greeting_total_seconds > 0 else 0.0
        )

        if acknowledged:
            outcome = "acknowledged"
            ended_by = "acknowledged"
        elif heard_issue_turn:
            outcome = "issue_reported"
            ended_by = "cre_hung_up" if hung_up_by_cre else "max_time"
        elif percent_heard >= 60.0:
            outcome = "reminded_full"
            ended_by = "cre_hung_up" if hung_up_by_cre else "max_time"
        else:
            outcome = "reminded_partial"
            ended_by = "cre_hung_up" if hung_up_by_cre else "max_time"

        all_cre_tokens = clean_tokens(
            " ".join(early_vosk) + " " + " ".join(self._last_turn_vosk)
        )
        says_done = "done" in all_cre_tokens

        metrics: dict[str, Any] = {
            "connected_at": connected_at,
            "first_audio_from_cre_at": first_audio_from_cre_at,
            "greeting_started_at": greeting_started_at,
            "greeting_seconds_played": round(greeting_seconds_played, 2),
            "greeting_total_seconds": round(greeting_total_seconds, 2),
            "percent_heard": percent_heard,
            "cre_spoke": bool(first_audio_from_cre_at or acknowledged or heard_issue_turn),
            "cre_text": "",
            "says_done": says_done,
            "ended_by": ended_by,
            "call_seconds": call_seconds,
            "hangup_at": hangup_at,
            "peak_audio_level": peak_audio_level,
        }

        print(f"[Bridge] Outcome={outcome} ({percent_heard:.1f}% heard, ended_by={ended_by}).")
        self.write_ack(outcome, metrics=metrics)
        self._save_transcript(dialogue_slots, cre_turns, sample_rate, outcome, metrics=metrics)
        return outcome == "acknowledged"

    def _record_issue_window(self, audio_q: queue.Queue[bytes], duration: float) -> tuple[list[bytes], str]:
        """Record any issues the CRE shares after goodbye until duration expires or call hangs up."""
        deadline = time.monotonic() + duration
        chunks: list[bytes] = []
        vosk_parts: list[str] = []
        last_partial = ""
        while time.monotonic() < deadline:
            if self.wait_signal_file is not None:
                try:
                    if self.wait_signal_file.exists():
                        sig = self.wait_signal_file.read_text(encoding="utf-8", errors="replace").strip().lower()
                        if "hangup" in sig or "abort" in sig:
                            print("[Bridge] Call ended by CRE; finishing issue recording.")
                            break
                except OSError:
                    pass
            try:
                data = audio_q.get(timeout=0.2)
            except queue.Empty:
                continue
            chunks.append(data)
            if self.recognizer is not None:
                boosted = normalize_pcm16(data)
                is_final, text = self.recognizer.accept_waveform(boosted)
                if text:
                    cleaned = text.strip()
                    if cleaned != last_partial:
                        print(f"[Issue Heard] '{cleaned}'")
                        last_partial = cleaned
                    if is_final:
                        vosk_parts.append(cleaned)
        if self.recognizer is not None:
            final_text = self.recognizer.final_result()
            if final_text and final_text.strip():
                vosk_parts.append(final_text.strip())
        peak, rms = pcm16_stats(chunks)
        print(f"[Audio Level] issue turn peak={peak}/32767 rms={rms:.1f}")
        return chunks, " ".join(vosk_parts)

    def _wait_for_go_or_hello(self, signal_file: Path, timeout: float = 90.0) -> bool:
        """Wait for 'go' in signal_file OR instant speech ('hello') from the call audio."""
        start = time.monotonic()
        deadline = start + timeout

        # Open input stream if recognizer + sounddevice are available so we can
        # start speaking the instant the person says 'Hello?' (~0.2s latency!)
        audio_q: queue.Queue[bytes] = queue.Queue()
        stream = None
        if self.recognizer is not None:
            try:
                import sounddevice as sd
                def _cb(indata, frames, time_info, status):
                    audio_q.put(bytes(indata))
                stream = _open_input_stream(
                    sd, self.input_device, self.recognizer.sample_rate, _cb, blocksize_ms=250.0
                )
                stream.start()
            except Exception as exc:
                print(f"[warning] Pre-warm input stream unavailable for {self.input_device!r}: {exc}", file=sys.stderr)
                stream = None

        try:
            while time.monotonic() < deadline:
                try:
                    if signal_file.exists():
                        val = signal_file.read_text(encoding="utf-8", errors="replace").strip().lower()
                        if "go" in val:
                            return True
                        if "abort" in val:
                            return False
                except OSError:
                    pass

                if stream is not None:
                    while not audio_q.empty():
                        chunk = audio_q.get_nowait()
                        # Ignore audio during first 3.5s while WhatsApp is opening/dialing
                        if time.monotonic() - start < 3.5:
                            continue
                        boosted = normalize_pcm16(chunk)
                        _, txt = self.recognizer.accept_waveform(boosted)
                        if txt and len(txt.strip()) >= 2:
                            self._instant_hello_text = txt.strip()
                            print(f"[Instant Pickup] Heard '{txt}' -> starting Cleo immediately!")
                            # Reset recognizer final state before listening for Yes later
                            self.recognizer.final_result()
                            return True
                time.sleep(0.03)
            return False
        finally:
            if stream is not None:
                try:
                    stream.stop()
                    stream.close()
                except Exception:
                    pass

    @staticmethod
    def _wait_for_go_signal(signal_file: Path, timeout: float = 90.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                if signal_file.exists():
                    val = signal_file.read_text(encoding="utf-8", errors="replace").strip().lower()
                    if "go" in val:
                        return True
                    if "abort" in val:
                        return False
            except OSError:
                pass
            time.sleep(0.03)
        return False

    def _speak(self, text: str) -> None:
        try:
            self.speaker.speak(text, output_device=self.output_device)
        except TypeError:
            self.speaker.speak(text)

    def _listen_for_response(
        self,
        audio_q: queue.Queue[bytes],
        timeout: float,
        silence_gap: float = 1.8,
        max_utterance: float = 20.0,
    ) -> str:
        """Listen for CRE response: returns 'acknowledged', 'issue', or 'silence'."""
        start_time = time.time()
        last_partial = ""
        max_peak = 0
        heard_issue = False
        last_speech_time = 0.0
        ack_candidate_time = 0.0
        self._last_turn_chunks = []
        self._last_turn_vosk = []

        while True:
            now = time.time()
            if ack_candidate_time and (now - ack_candidate_time >= 0.45):
                return "acknowledged"
            if not heard_issue:
                if now - start_time >= timeout:
                    break
            else:
                if now - last_speech_time >= silence_gap or now - start_time >= timeout + max_utterance:
                    break

            try:
                data = audio_q.get(timeout=0.2)
            except queue.Empty:
                continue

            self._last_turn_chunks.append(data)

            try:
                import numpy as np
                arr = np.frombuffer(data, dtype=np.int16)
                if arr.size:
                    p = int(np.max(np.abs(arr)))
                    if p > max_peak:
                        max_peak = p
            except Exception:
                pass

            boosted = normalize_pcm16(data)
            is_final, text = self.recognizer.accept_waveform(boosted)
            if text:
                cleaned = text.strip()
                if cleaned != last_partial:
                    print(f"[Heard] '{cleaned}'")
                    last_partial = cleaned
                    last_speech_time = time.time()
                if is_final:
                    self._last_turn_vosk.append(cleaned)
                    last_speech_time = time.time()
                confs = getattr(self.recognizer, "last_confidences", None)
                if not heard_issue and has_affirmative(cleaned, word_confidences=confs) and len(cleaned.split()) <= 3:
                    if is_final:
                        return "acknowledged"
                    if not ack_candidate_time:
                        ack_candidate_time = time.time()
                elif len(cleaned) >= 2 and not has_affirmative(cleaned, word_confidences=confs):
                    heard_issue = True
                    ack_candidate_time = 0.0
                    if last_speech_time == 0.0:
                        last_speech_time = time.time()

        peak, rms = pcm16_stats(self._last_turn_chunks)
        print(f"[Audio Level] turn peak={peak}/32767 rms={rms:.1f}")
        # Check any trailing partial
        final_text = self.recognizer.final_result()
        if final_text:
            cleaned_final = final_text.strip()
            self._last_turn_vosk.append(cleaned_final)
            print(f"[Final Heard] '{cleaned_final}'")
            confs = getattr(self.recognizer, "last_confidences", None)
            if not heard_issue and has_affirmative(cleaned_final, word_confidences=confs):
                return "acknowledged"
            if len(cleaned_final) >= 2:
                heard_issue = True

        return "issue" if heard_issue else "silence"

    def _listen_for_affirmative(self, audio_q: queue.Queue[bytes], timeout: float) -> bool:
        start_time = time.time()
        last_partial = ""
        max_peak = 0
        self._last_turn_chunks = []
        self._last_turn_vosk = []
        while time.time() - start_time < timeout:
            try:
                data = audio_q.get(timeout=0.2)
            except queue.Empty:
                continue

            self._last_turn_chunks.append(data)

            try:
                import numpy as np
                arr = np.frombuffer(data, dtype=np.int16)
                if arr.size:
                    p = int(np.max(np.abs(arr)))
                    if p > max_peak:
                        max_peak = p
            except Exception:
                pass

            boosted = normalize_pcm16(data)
            is_final, text = self.recognizer.accept_waveform(boosted)
            if text:
                cleaned = text.strip()
                if cleaned != last_partial:
                    print(f"[Heard] '{cleaned}'")
                    last_partial = cleaned
                if is_final:
                    self._last_turn_vosk.append(cleaned)
                confs = getattr(self.recognizer, "last_confidences", None)
                if has_affirmative(cleaned, word_confidences=confs):
                    if not is_final:
                        self._last_turn_vosk.append(cleaned)
                    return True
        peak, rms = pcm16_stats(self._last_turn_chunks)
        print(f"[Audio Level] turn peak={peak}/32767 rms={rms:.1f}")
        final_text = self.recognizer.final_result()
        if final_text:
            cleaned_final = final_text.strip()
            self._last_turn_vosk.append(cleaned_final)
            print(f"[Final Heard] '{cleaned_final}'")
            confs = getattr(self.recognizer, "last_confidences", None)
            if has_affirmative(cleaned_final, word_confidences=confs):
                return True
        return False


def main() -> int:
    parser = argparse.ArgumentParser(description="Interactive Voice Bridge for sharpsell-dialer")
    parser.add_argument("--ack-file", type=Path, help="File to write outcome status (acknowledged/interrupted)")
    parser.add_argument("--preview", action="store_true", help="Print dialogue text without playing or listening")
    parser.add_argument("--voice", type=str, default="en-IN-NeerjaNeural",
                        help="TTS voice (e.g. en-IN-NeerjaNeural, en-IN-PrabhatNeural, or SAPI voice)")
    parser.add_argument("--sapi", action="store_true", help="Force offline Windows SAPI voice instead of Neural TTS")
    parser.add_argument("--volume", type=int, default=100, help="Volume 0-100")
    parser.add_argument("--input-device", type=str, default=None, help="Name or index of input audio device (or 'auto')")
    parser.add_argument("--output-device", type=str, default=None, help="Name or index of output audio device (or 'auto')")
    parser.add_argument("--audio-mode", choices=["auto", "whatsapp", "bluetooth"], default="auto",
                        help="Audio routing preference: 'whatsapp' (VB-Cable/Voicemeeter), 'bluetooth', or 'auto'")
    parser.add_argument("--audio-file", type=Path, default=None,
                        help="Optional pre-recorded .wav file of your own voice to play instead of TTS")
    parser.add_argument("--wait-signal", type=Path, default=None,
                        help="Optional signal file; pre-warm audio & Vosk while waiting for 'go'")
    parser.add_argument("--recordings-dir", type=Path, default=Path("recordings"),
                        help="Directory to save structured call transcripts (default: recordings/)")
    parser.add_argument("--transcript-file", type=Path, default=None,
                        help="File where the latest call transcript is written for dialer.py -> Excel")
    parser.add_argument("--call-id", type=str, default=None,
                        help="Per-call ID (defaults to DIALER_CALL_ID)")
    parser.add_argument("--result-file", type=Path, default=None,
                        help="Per-call result.json path (defaults to DIALER_RESULT_FILE)")
    parser.add_argument("--script-style", choices=["short", "full"], default="full",
                        help="Greeting script length: 'short' (~12s) or 'full' (~25s)")
    parser.add_argument("--timeout", type=float, default=8.0, help="Seconds to wait for speech acknowledgement")
    parser.add_argument("--issue-window", type=float, default=120.0,
                        help="Seconds to stay on the line after goodbye to record CRE issues (default: 120)")
    parser.add_argument("--model-path", type=Path, default=None, help="Path to Vosk speech model")

    # Person detail overrides for testing outside dialer.py
    parser.add_argument("--name", type=str, default=None)
    parser.add_argument("--store", type=str, default=None)
    parser.add_argument("--modules", type=str, default=None)
    parser.add_argument("--phone", type=str, default=None)

    args = parser.parse_args()

    name = args.name or os.environ.get("DIALER_NAME", "Team Member")
    store = args.store or os.environ.get("DIALER_STORE", "Store")
    modules = args.modules or os.environ.get("DIALER_MODULES", "SharpSell Training")
    phone = args.phone or os.environ.get("DIALER_PHONE", "")

    if args.preview:
        print("=== DIALOGUE PREVIEW ===")
        print(f"Target: {name} ({phone}) at {store}")
        print(f"\n[Opening Prompt ({args.script_style})]")
        print(compose_greeting(name, store, modules, style=args.script_style))
        print("\n[Reprompt if silent for 8s]")
        print(compose_reprompt(name))
        print("\n[Goodbye on 'Yes'/'Haan']")
        print(compose_goodbye(name))
        print(f"\nRecognized affirmative keywords:\n{sorted(AFFIRMATIVE_KEYWORDS)}")
        return 0

    # Start loading Vosk in a background thread so greeting plays immediately!
    import threading
    rec_box: dict[str, Any] = {"rec": None, "err": None}

    def _load_vosk() -> None:
        try:
            rec_box["rec"] = OfflineRecognizer(model_path=args.model_path)
        except Exception as exc:
            rec_box["err"] = exc

    vosk_thread = threading.Thread(target=_load_vosk, daemon=True)
    vosk_thread.start()

    if args.sapi:
        speaker: Any = SAPISpeaker(voice_hint=args.voice, volume=args.volume)
    else:
        speaker = NeuralSpeaker(voice=args.voice, fallback_voice=None, volume=args.volume)

    def _get_recognizer() -> Any:
        vosk_thread.join()
        if rec_box["err"] is not None:
            raise rec_box["err"]
        return rec_box["rec"]

    input_dev = None
    output_dev = None

    if args.input_device and args.input_device.lower() != "auto":
        try:
            input_dev = int(args.input_device)
        except ValueError:
            input_dev = args.input_device

    if args.output_device and args.output_device.lower() != "auto":
        try:
            output_dev = int(args.output_device)
        except ValueError:
            output_dev = args.output_device

    # Auto-detect audio endpoints based on --audio-mode
    if input_dev is None or output_dev is None:
        if args.audio_mode in ("whatsapp", "auto"):
            va_in, va_out = find_virtual_audio_devices()
            if input_dev is None and va_in is not None:
                input_dev = va_in
            if output_dev is None and va_out is not None:
                output_dev = va_out
        if args.audio_mode in ("bluetooth", "auto") and (input_dev is None or output_dev is None):
            bt_in, bt_out = find_bluetooth_devices(hint="m05")
            if input_dev is None and bt_in is not None:
                input_dev = bt_in
            if output_dev is None and bt_out is not None:
                output_dev = bt_out

    if output_dev is not None:
        print(f"[Audio] Routing in-call speech to audio device: {output_dev}")
    if input_dev is not None:
        print(f"[Audio] Listening for speech from audio device: {input_dev}")

    signal_file = args.wait_signal
    if signal_file is None and os.environ.get("DIALER_SIGNAL_FILE"):
        signal_file = Path(os.environ["DIALER_SIGNAL_FILE"])

    transcript_file = args.transcript_file
    if transcript_file is None and os.environ.get("DIALER_TRANSCRIPT_FILE"):
        transcript_file = Path(os.environ["DIALER_TRANSCRIPT_FILE"])
    elif transcript_file is None and args.ack_file is not None:
        transcript_file = args.ack_file.with_name("last_transcript.txt")

    call_id = args.call_id or os.environ.get("DIALER_CALL_ID", "")
    result_file = args.result_file
    if result_file is None and os.environ.get("DIALER_RESULT_FILE"):
        result_file = Path(os.environ["DIALER_RESULT_FILE"])

    session = InteractiveSession(
        name=name,
        store=store,
        modules=modules,
        speaker=speaker,
        recognizer=None,
        timeout=args.timeout,
        input_device=input_dev,
        output_device=output_dev,
        ack_file=args.ack_file,
        audio_file=args.audio_file,
        recognizer_getter=_get_recognizer,
        wait_signal_file=signal_file,
        phone=phone,
        recordings_dir=args.recordings_dir,
        transcript_file=transcript_file,
        issue_window_seconds=args.issue_window,
        call_id=call_id,
        result_file=result_file,
        script_style=args.script_style,
    )

    try:
        success = session.run_dialogue()
    except FileNotFoundError as e:
        print(f"[error] {e}", file=sys.stderr)
        session.write_result_json("interrupted")
        if args.ack_file:
            args.ack_file.write_text("interrupted", encoding="utf-8")
        return 1
    return 0 if success else 1


if __name__ == "__main__":
    sys.exit(main())
