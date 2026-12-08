#!/usr/bin/env python3
"""Audio environment helper for sharpsell-dialer.

1. Lists available audio input/output devices (detects Bluetooth Hands-Free endpoints).
2. Checks or downloads the lightweight Indian English Vosk model (~40MB).
3. Lists available Windows SAPI TTS voices.
"""

from __future__ import annotations

import argparse
import os
import sys
import urllib.request
import zipfile
from pathlib import Path

MODEL_DIR = Path(__file__).resolve().parent / "model"
MODEL_URL = "https://alphacephei.com/vosk/models/vosk-model-small-en-in-0.4.zip"
MODEL_ZIP = Path(__file__).resolve().parent / "model.zip"


VIRTUAL_DEVICE_HINTS = ("cable input", "cable output", "voicemeeter")
PHONE_HEADSET_HINTS = ("bluetooth", "hands-free", "handsfree", "headset", "airpods")


def list_audio_devices() -> None:
    """List this laptop's audio devices.

    The campaign is laptop-only: calls run through WhatsApp Desktop and the AI
    voice path uses the free virtual cables (VB-Cable / Voicemeeter), so a
    Bluetooth phone headset is never part of the setup and is called out as
    unused here.
    """
    print("=== Laptop audio devices (VB-Cable / Voicemeeter) ===")
    try:
        import sounddevice as sd
        devices = sd.query_devices()
        print(f"Total audio endpoints found: {len(devices)}")
        for idx, dev in enumerate(devices):
            name = dev["name"]
            in_ch = dev["max_input_channels"]
            out_ch = dev["max_output_channels"]
            kind = []
            if in_ch > 0:
                kind.append(f"INPUT ({in_ch} ch)")
            if out_ch > 0:
                kind.append(f"OUTPUT ({out_ch} ch)")
            kind_str = " | ".join(kind)
            low = name.lower()
            if any(h in low for h in VIRTUAL_DEVICE_HINTS):
                tag = " [USED BY THE AI VOICE PATH]"
            elif any(h in low for h in PHONE_HEADSET_HINTS):
                tag = " [IGNORED - phone/Bluetooth headset, not part of the laptop path]"
            else:
                tag = ""
            print(f"  [{idx:2d}] {name} -> {kind_str}{tag}")
        print("\nThe dialer only uses CABLE Input / CABLE Output (or Voicemeeter Out B1)")
        print("for the AI voice; no phone or Bluetooth headset is required.")
    except ImportError:
        print("sounddevice not installed. Run: pip install sounddevice")
    except Exception as e:
        print(f"Error querying audio devices: {e}")


def list_tts_voices() -> None:
    print("\n=== Windows SAPI TTS Voices ===")
    try:
        import win32com.client
        speaker = win32com.client.Dispatch("SAPI.SpVoice")
        voices = speaker.GetVoices()
        for idx, v in enumerate(voices):
            desc = v.GetDescription()
            is_indian = any(k in desc.lower() for k in ("india", "heera", "neerja", "ravi", "veena"))
            tag = " [INDIAN ENGLISH]" if is_indian else ""
            print(f"  [{idx}] {desc}{tag}")
    except Exception as e:
        print(f"Error reading SAPI voices: {e}")


def ensure_vosk_model(force_download: bool = False) -> Path:
    if MODEL_DIR.exists() and any(MODEL_DIR.iterdir()) and not force_download:
        print(f"\nVosk model already present at: {MODEL_DIR}")
        return MODEL_DIR

    print(f"\nDownloading lightweight Vosk speech model from:\n{MODEL_URL}...")
    def _progress(count, block_size, total_size):
        percent = int(count * block_size * 100 / total_size) if total_size > 0 else 0
        sys.stdout.write(f"\rDownloading model: {percent}%")
        sys.stdout.flush()

    urllib.request.urlretrieve(MODEL_URL, MODEL_ZIP, _progress)
    print("\nExtracting model archive...")
    with zipfile.ZipFile(MODEL_ZIP, "r") as z:
        top_name = z.namelist()[0].split("/")[0]
        z.extractall(MODEL_DIR.parent)
        extracted_folder = MODEL_DIR.parent / top_name
        if extracted_folder != MODEL_DIR:
            if MODEL_DIR.exists():
                import shutil
                shutil.rmtree(MODEL_DIR)
            extracted_folder.rename(MODEL_DIR)

    if MODEL_ZIP.exists():
        MODEL_ZIP.unlink()

    print(f"Model ready at: {MODEL_DIR}")
    return MODEL_DIR


def ensure_whisper_model(model_size: str = "small") -> bool:
    """Download/load the local faster-whisper model once and print OK/FAIL."""
    print(f"\nChecking faster-whisper model ({model_size}, int8, cpu)...")
    try:
        from faster_whisper import WhisperModel
    except ImportError as exc:
        print(f"FAIL: faster-whisper not installed ({exc}). Run: pip install -r requirements.txt")
        return False
    try:
        _ = WhisperModel(model_size, device="cpu", compute_type="int8")
        print(f"OK: faster-whisper '{model_size}' model loaded.")
        return True
    except Exception as exc:
        print(f"FAIL: faster-whisper '{model_size}' failed to load: {exc}")
        return False


def main() -> None:
    parser = argparse.ArgumentParser(description="Sharpsell audio setup and diagnostics")
    parser.add_argument("--list-devices", action="store_true", help="List sound input/output devices")
    parser.add_argument("--list-voices", action="store_true", help="List Windows TTS voices")
    parser.add_argument("--download-model", action="store_true", help="Download Vosk speech recognition model")
    parser.add_argument("--check-whisper", action="store_true", help="Download and verify faster-whisper model")
    args = parser.parse_args()

    if not (args.list_devices or args.list_voices or args.download_model or args.check_whisper):
        list_audio_devices()
        list_tts_voices()
        ensure_vosk_model()
        if not ensure_whisper_model():
            sys.exit(1)
    else:
        if args.list_devices:
            list_audio_devices()
        if args.list_voices:
            list_tts_voices()
        if args.download_model:
            ensure_vosk_model()
        if args.check_whisper:
            if not ensure_whisper_model():
                sys.exit(1)


if __name__ == "__main__":
    main()
