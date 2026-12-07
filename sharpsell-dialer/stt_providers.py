#!/usr/bin/env python3
"""Speech-to-text provider chain for sharpsell-dialer (P4 + P5).

Ordered fallback chain:
  1. Groq whisper-large-v3-turbo (free tier, OpenAI-compatible endpoint)
  2. Local faster-whisper small (int8, CPU, cached singleton)
  3. Vosk text fallback (labelled low confidence)

Returns: (text, language, provider, error_code)
"""

from __future__ import annotations

import io
import json
import os
import time
import urllib.error
import urllib.request
import uuid
import wave
from pathlib import Path
from typing import Any, Callable, Optional

GROQ_TRANSCRIPTION_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
GROQ_MODEL = "whisper-large-v3-turbo"
LOCAL_WHISPER_MODEL = "small"
HINGLISH_INITIAL_PROMPT = (
    "SharpSell training modules, Pre Assessment, Post Assessment, "
    "AI as a Trainer, yes, okay, haan, theek hai, login issue, app not opening."
)

_WHISPER_CACHE: dict[str, Any] = {}


def load_env_file(env_path: Optional[Path] = None) -> None:
    """Load key=value pairs from .env without overriding existing env vars."""
    candidates = (
        [env_path]
        if env_path is not None
        else [
            Path(__file__).resolve().parent / ".env",
            Path(__file__).resolve().parent.parent / ".env",
        ]
    )
    for p in candidates:
        if not p.exists():
            continue
        try:
            for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
                s = line.strip()
                if not s or s.startswith("#") or "=" not in s:
                    continue
                k, v = s.split("=", 1)
                k = k.strip()
                v = v.strip().strip('"').strip("'")
                if k and k not in os.environ:
                    os.environ[k] = v
        except OSError:
            pass


def get_groq_api_keys() -> list[str]:
    """Return ordered list of Groq API keys from GROQ_API_KEYS or GROQ_API_KEY."""
    load_env_file()
    keys_raw = os.environ.get("GROQ_API_KEYS", "").strip()
    single = os.environ.get("GROQ_API_KEY", "").strip()
    keys: list[str] = []
    if keys_raw:
        for item in keys_raw.split(","):
            k = item.strip()
            if k and k not in keys:
                keys.append(k)
    if single and single not in keys:
        keys.append(single)
    return keys


def save_pcm16_wav(wav_path: Path, pcm_bytes: bytes, sample_rate: int = 16000) -> Path:
    """Save mono int16 PCM bytes to a WAV file."""
    wav_path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    return wav_path


def extract_speech_pcm(
    chunks: list[bytes],
    sample_rate: int = 16000,
    pad_ms: int = 300,
    min_peak: int = 80,
) -> tuple[bytes, int, float, str]:
    """Segment speech from int16 PCM chunks with 300ms padding.

    Returns (speech_pcm_bytes, peak_int16, rms_int16, error_code).
    error_code is '' when speech segments were extracted.
    """
    raw = b"".join(chunks)
    if len(raw) < sample_rate * 2 * 0.15:
        return b"", 0, 0.0, "NO_AUDIO_CAPTURED"

    import numpy as np

    arr = np.frombuffer(raw, dtype=np.int16).astype(np.float32)
    if arr.size == 0:
        return b"", 0, 0.0, "NO_AUDIO_CAPTURED"

    peak = int(np.max(np.abs(arr)))
    rms = float(np.sqrt(np.mean(arr * arr)))
    if peak < min_peak:
        return b"", peak, rms, f"AUDIO_TOO_QUIET (peak={peak})"

    # 20ms frame energy VAD with pad_ms (300ms) padding
    frame_len = max(1, int(sample_rate * 0.02))
    n_frames = arr.size // frame_len
    if n_frames == 0:
        return raw, peak, rms, ""

    pad_frames = max(1, int(round(pad_ms / 20.0)))
    thresh = max(float(min_peak), peak * 0.08)

    active = [False] * n_frames
    for i in range(n_frames):
        seg = arr[i * frame_len:(i + 1) * frame_len]
        if float(np.max(np.abs(seg))) >= thresh:
            lo = max(0, i - pad_frames)
            hi = min(n_frames, i + pad_frames + 1)
            for j in range(lo, hi):
                active[j] = True

    if not any(active):
        return b"", peak, rms, "ONLY_SILENCE_AFTER_VAD"

    kept = [
        arr[i * frame_len:(i + 1) * frame_len].astype(np.int16).tobytes()
        for i, on in enumerate(active) if on
    ]
    return b"".join(kept), peak, rms, ""


def _default_groq_post(
    url: str,
    api_key: str,
    wav_bytes: bytes,
    filename: str,
    model: str,
    prompt: str,
    timeout: float = 30.0,
) -> tuple[int, dict[str, str], str]:
    """POST multipart/form-data to Groq Whisper endpoint using stdlib urllib."""
    boundary = f"----CleoBoundary{uuid.uuid4().hex}"
    buf = io.BytesIO()

    def _add_field(name: str, value: str) -> None:
        buf.write(f"--{boundary}\r\n".encode("utf-8"))
        buf.write(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8"))
        buf.write(value.encode("utf-8"))
        buf.write(b"\r\n")

    _add_field("model", model)
    _add_field("prompt", prompt)
    _add_field("response_format", "verbose_json")

    buf.write(f"--{boundary}\r\n".encode("utf-8"))
    buf.write(
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'.encode("utf-8")
    )
    buf.write(b"Content-Type: audio/wav\r\n\r\n")
    buf.write(wav_bytes)
    buf.write(b"\r\n")
    buf.write(f"--{boundary}--\r\n".encode("utf-8"))

    req = urllib.request.Request(
        url,
        data=buf.getvalue(),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            headers = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, headers, resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        headers = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
        body = exc.read().decode("utf-8", errors="replace")
        return exc.code, headers, body


def _get_local_whisper_model(model_name: str = LOCAL_WHISPER_MODEL) -> tuple[Any, str]:
    """Load and cache local faster-whisper model once per process."""
    if model_name in _WHISPER_CACHE:
        return _WHISPER_CACHE[model_name], ""
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        return None, "LIBRARY_MISSING"
    try:
        try:
            m = WhisperModel(model_name, device="cpu", compute_type="int8", local_files_only=True)
        except Exception:
            m = WhisperModel(model_name, device="cpu", compute_type="int8")
        _WHISPER_CACHE[model_name] = m
        return m, ""
    except Exception:
        return None, "MODEL_LOAD_FAILED"


def transcribe(
    wav_path: str | Path,
    fallback_text: str = "",
    groq_post: Optional[Callable[..., tuple[int, dict[str, str], str]]] = None,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[str, str, str, str]:
    """Transcribe a WAV file using the ordered STT provider chain.

    Returns (text, language, provider, error_code).
    """
    p = Path(wav_path)
    if not p.exists():
        fb = fallback_text.strip()
        if fb:
            return fb, "unknown", "vosk (low confidence)", ""
        return "", "", "none", "NO_AUDIO_CAPTURED"

    wav_bytes = p.read_bytes()
    post_fn = groq_post or _default_groq_post
    last_err = ""

    # 1. Groq whisper-large-v3-turbo
    keys = get_groq_api_keys()
    for api_key in keys:
        try:
            status, headers, body = post_fn(
                GROQ_TRANSCRIPTION_URL,
                api_key,
                wav_bytes,
                p.name,
                GROQ_MODEL,
                HINGLISH_INITIAL_PROMPT,
            )
            if status == 429:
                retry_after = float(headers.get("retry-after", "1") or "1")
                sleep(min(max(retry_after, 0.0), 30.0))
                status, headers, body = post_fn(
                    GROQ_TRANSCRIPTION_URL,
                    api_key,
                    wav_bytes,
                    p.name,
                    GROQ_MODEL,
                    HINGLISH_INITIAL_PROMPT,
                )
            if status == 200:
                data = json.loads(body)
                txt = (data.get("text") or "").strip()
                lang = str(data.get("language") or "unknown")
                if txt:
                    return txt, lang, f"groq/{GROQ_MODEL}", ""
                last_err = "HEARD_BUT_UNINTELLIGIBLE"
                continue
            if status == 429:
                last_err = "PROVIDER_RATE_LIMITED"
                continue
            if status in (401, 403):
                last_err = "PROVIDER_ERROR"
                continue
            last_err = "PROVIDER_ERROR"
        except Exception:
            last_err = "PROVIDER_ERROR"

    # 2. Local faster-whisper small (int8, CPU, cached)
    model, load_err = _get_local_whisper_model(LOCAL_WHISPER_MODEL)
    if model is not None:
        try:
            import numpy as np
            with wave.open(str(p), "rb") as wf:
                pcm_raw = wf.readframes(wf.getnframes())
            audio_f32 = np.frombuffer(pcm_raw, dtype=np.int16).astype(np.float32) / 32768.0
            segments, info = model.transcribe(
                audio_f32,
                language=None,
                initial_prompt=HINGLISH_INITIAL_PROMPT,
                vad_filter=True,
                vad_parameters={"min_silence_duration_ms": 500, "threshold": 0.3},
                beam_size=3,
            )
            txt = " ".join((seg.text or "").strip() for seg in segments).strip()
            lang = str(getattr(info, "language", "unknown") or "unknown")
            if txt:
                return txt, lang, f"faster-whisper/{LOCAL_WHISPER_MODEL}", ""
            last_err = last_err or "ONLY_SILENCE_AFTER_VAD"
        except Exception:
            last_err = last_err or "MODEL_LOAD_FAILED"
    elif load_err:
        last_err = last_err or load_err

    # 3. Vosk text as last resort (labelled low confidence)
    fb = fallback_text.strip()
    if fb:
        return fb, "unknown", "vosk (low confidence)", ""

    return "", "", "none", last_err or "HEARD_BUT_UNINTELLIGIBLE"
