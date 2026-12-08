"""UiDriver interface with RealDriver (Windows GUI) and FakeDriver (testing/dry-run demo)."""

from __future__ import annotations

import ctypes
import time
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any


class DriverError(RuntimeError):
    """Raised when a GUI step fails or times out."""


class UiDriver(ABC):
    """Abstract UI driver for WhatsApp Desktop automation."""

    @abstractmethod
    def preflight(self, window_titles: list[str]) -> tuple[bool, str]:
        """Check 100% scaling, primary monitor, find/focus/maximize WhatsApp."""

    @abstractmethod
    def register_kill_hotkey(self, hotkey: str, callback: Any) -> None:
        """Register global kill-switch hotkey."""

    @abstractmethod
    def unregister_kill_hotkey(self) -> None:
        """Unregister global kill-switch hotkey."""

    @abstractmethod
    def press_keys(self, keys: list[str]) -> None:
        """Press a single key or hotkey combination."""

    @abstractmethod
    def paste_text(self, text: str) -> None:
        """Copy text to clipboard and paste via Ctrl+V."""

    @abstractmethod
    def click(self, x: int, y: int) -> None:
        """Fallback mouse click at (x, y)."""

    @abstractmethod
    def sleep(self, seconds: float) -> None:
        """Sleep for seconds."""

    @abstractmethod
    def screenshot(self, save_path: Path, region: list[int] | None = None) -> Path:
        """Capture full screen or [x1, y1, x2, y2] region to PNG."""

    @abstractmethod
    def read_chat_header(self, region: list[int]) -> str:
        """Read chat header via UIA if exposed, else OCR."""

    @abstractmethod
    def ocr_region(self, region: list[int], save_path: Path | None = None) -> str:
        """Screenshot and OCR a screen region."""

    @abstractmethod
    def read_screen_alerts(self) -> str:
        """Return visible popup/banner text if any."""

    @abstractmethod
    def classify_tick(self, region: list[int], ticks_dir: Path) -> str:
        """Classify last outgoing message tick: sent / delivered / read / unknown."""


class RealDriver(UiDriver):
    """Windows-only GUI driver using pygetwindow, pyautogui, pyperclip, pywinauto, pytesseract, cv2."""

    def __init__(self) -> None:
        import pyautogui

        pyautogui.PAUSE = 0.4
        pyautogui.FAILSAFE = True  # Never disable failsafe
        self._pyautogui = pyautogui
        self._hotkey_handle: Any = None
        self._win: Any = None

    @staticmethod
    def _check_dpi_and_primary(win: Any) -> tuple[bool, str]:
        try:
            user32 = ctypes.windll.user32
            try:
                user32.SetProcessDPIAware()
            except Exception:
                pass
            dpi = user32.GetDpiForSystem()
            if dpi != 96:
                pct = int(round(dpi * 100 / 96))
                return (
                    False,
                    f"Display scaling is {pct}% (DPI={dpi}), must be 100%. "
                    "Fix: Windows Settings -> System -> Display -> Scale -> 100%.",
                )
            sw = user32.GetSystemMetrics(0)
            sh = user32.GetSystemMetrics(1)
            cx = win.left + max(1, win.width) // 2
            cy = win.top + max(1, win.height) // 2
            if not (0 <= cx < sw and 0 <= cy < sh):
                return (
                    False,
                    f"WhatsApp window is not on the primary monitor ({sw}x{sh}). "
                    "Move WhatsApp to the primary monitor and re-run.",
                )
        except Exception as exc:
            return False, f"Failed to verify DPI/monitor: {exc}"
        return True, "OK"

    def preflight(self, window_titles: list[str]) -> tuple[bool, str]:
        import pygetwindow as gw

        wins = []
        for t in window_titles:
            wins.extend(gw.getWindowsWithTitle(t))
        wins = [w for w in wins if getattr(w, "title", "").strip()]
        if not wins:
            return (
                False,
                "WhatsApp Desktop window not found. Open WhatsApp Desktop, log in, and try again.",
            )
        win = wins[0]
        self._win = win
        try:
            import win32con
            import win32gui
            hwnd = getattr(win, "_hWnd", 0)
            if hwnd:
                if win32gui.IsIconic(hwnd):
                    win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
                win32gui.ShowWindow(hwnd, win32con.SW_MAXIMIZE)
                try:
                    self._pyautogui.press("alt")
                    win32gui.SetForegroundWindow(hwnd)
                except Exception:
                    win32gui.BringWindowToTop(hwnd)
            else:
                if win.isMinimized:
                    win.restore()
                win.maximize()
                win.activate()
            time.sleep(0.5)
        except Exception as exc:
            return False, f"Could not focus/maximize WhatsApp window: {exc}"
        return self._check_dpi_and_primary(win)

    def register_kill_hotkey(self, hotkey: str, callback: Any) -> None:
        try:
            import keyboard
            self._hotkey_handle = keyboard.add_hotkey(hotkey, callback)
        except Exception:
            self._hotkey_handle = None

    def unregister_kill_hotkey(self) -> None:
        if self._hotkey_handle is not None:
            try:
                import keyboard
                keyboard.remove_hotkey(self._hotkey_handle)
            except Exception:
                pass
            self._hotkey_handle = None

    def press_keys(self, keys: list[str]) -> None:
        if len(keys) == 1:
            self._pyautogui.press(keys[0])
        else:
            self._pyautogui.hotkey(*keys)

    def paste_text(self, text: str) -> None:
        import pyperclip
        pyperclip.copy(text)
        time.sleep(0.1)
        self._pyautogui.hotkey("ctrl", "v")

    def click(self, x: int, y: int) -> None:
        self._pyautogui.click(x, y)

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)

    def screenshot(self, save_path: Path, region: list[int] | None = None) -> Path:
        save_path.parent.mkdir(parents=True, exist_ok=True)
        if region and len(region) == 4:
            x1, y1, x2, y2 = region
            img = self._pyautogui.screenshot(region=(x1, y1, max(1, x2 - x1), max(1, y2 - y1)))
        else:
            img = self._pyautogui.screenshot()
        img.save(str(save_path))
        return save_path

    def read_chat_header(self, region: list[int]) -> str:
        # Try pywinauto UIA first if exposed
        try:
            from pywinauto import Desktop
            if self._win is not None:
                app_win = Desktop(backend="uia").window(title_re=".*WhatsApp.*")
                for ctrl in app_win.descendants(control_type="Text"):
                    txt = (ctrl.window_text() or "").strip()
                    rect = ctrl.rectangle()
                    if txt and region[0] <= rect.left <= region[2] and region[1] <= rect.top <= region[3]:
                        return txt
        except Exception:
            pass
        return self.ocr_region(region)

    def ocr_region(self, region: list[int], save_path: Path | None = None) -> str:
        import os
        import pytesseract
        local_app = os.environ.get("LOCALAPPDATA", "")
        candidates = [
            Path(local_app) / "Programs" / "Tesseract-OCR" / "tesseract.exe" if local_app else None,
            Path.home() / "AppData" / "Local" / "Programs" / "Tesseract-OCR" / "tesseract.exe",
            Path(r"C:\Program Files\Tesseract-OCR\tesseract.exe"),
            Path(r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe"),
        ]
        for cand in candidates:
            if cand is not None and cand.exists():
                pytesseract.pytesseract.tesseract_cmd = str(cand)
                break
        x1, y1, x2, y2 = region
        img = self._pyautogui.screenshot(region=(x1, y1, max(1, x2 - x1), max(1, y2 - y1)))
        if save_path is not None:
            save_path.parent.mkdir(parents=True, exist_ok=True)
            img.save(str(save_path))
        try:
            from PIL import ImageOps
            gray = img.convert("L")
            up = gray.resize((gray.width * 2, gray.height * 2))
            # WhatsApp dark mode has light text on dark background; invert for Tesseract
            mean_val = sum(up.getdata()) / max(1, up.width * up.height)
            if mean_val < 128:
                up = ImageOps.invert(up)
            return (pytesseract.image_to_string(up, config="--psm 6") or "").strip()
        except pytesseract.TesseractNotFoundError as exc:
            raise DriverError(
                "Tesseract OCR is not installed. Run: winget install UB-Mannheim.TesseractOCR"
            ) from exc

    def read_screen_alerts(self) -> str:
        try:
            from pywinauto import Desktop
            app_win = Desktop(backend="uia").window(title_re=".*WhatsApp.*")
            texts = []
            for ctrl in app_win.descendants(control_type="Text"):
                t = (ctrl.window_text() or "").strip()
                if t:
                    texts.append(t)
            return " | ".join(texts)
        except Exception:
            return ""

    def classify_tick(self, region: list[int], ticks_dir: Path) -> str:
        import cv2
        import numpy as np

        x1, y1, x2, y2 = region
        pil_img = self._pyautogui.screenshot(region=(x1, y1, max(1, x2 - x1), max(1, y2 - y1)))
        crop = cv2.cvtColor(np.array(pil_img), cv2.COLOR_RGB2BGR)

        mapping = {
            "sent": ticks_dir / "single_grey.png",
            "delivered": ticks_dir / "double_grey.png",
            "read": ticks_dir / "double_blue.png",
        }
        best_state = "unknown"
        best_score = 0.0
        for state, tpl_path in mapping.items():
            if not tpl_path.exists():
                continue
            tpl = cv2.imread(str(tpl_path))
            if tpl is None or tpl.shape[0] > crop.shape[0] or tpl.shape[1] > crop.shape[1]:
                continue
            res = cv2.matchTemplate(crop, tpl, cv2.TM_CCOEFF_NORMED)
            _, max_val, _, _ = cv2.minMaxLoc(res)
            if max_val > best_score:
                best_score = float(max_val)
                best_state = state
        return best_state if best_score >= 0.75 else "unknown"


class FakeDriver(UiDriver):
    """Deterministic fake UI driver for pytest and headless dry-run demonstrations."""

    def __init__(
        self,
        *,
        preflight_ok: tuple[bool, str] = (True, "OK"),
        header_override: dict[str, str] | None = None,
        compose_override: dict[str, str] | None = None,
        alert_text: str = "",
        tick_map: dict[str, str] | None = None,
    ) -> None:
        self.preflight_ok = preflight_ok
        self.header_override = header_override or {}
        self.compose_override = compose_override or {}
        self.alert_text = alert_text
        self.tick_map = tick_map or {}
        self.key_events: list[list[str]] = []
        self.pasted: list[str] = []
        self.clicks: list[tuple[int, int]] = []
        self.screenshots: list[Path] = []
        self.sleeps: list[float] = []
        self._current_contact = ""
        self._current_message = ""
        self._hotkey_cb: Any = None

    def preflight(self, window_titles: list[str]) -> tuple[bool, str]:
        return self.preflight_ok

    def register_kill_hotkey(self, hotkey: str, callback: Any) -> None:
        self._hotkey_cb = callback

    def unregister_kill_hotkey(self) -> None:
        self._hotkey_cb = None

    def press_keys(self, keys: list[str]) -> None:
        self.key_events.append(list(keys))
        if keys == ["ctrl", "a"]:
            return
        if keys == ["delete"]:
            self._current_message = ""

    def paste_text(self, text: str) -> None:
        self.pasted.append(text)
        # First paste in a turn is search contact; second paste is message body
        if "SharpSell" in text or "Rayen" in text:
            self._current_message = text
        else:
            self._current_contact = text

    def click(self, x: int, y: int) -> None:
        self.clicks.append((x, y))

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)

    def screenshot(self, save_path: Path, region: list[int] | None = None) -> Path:
        from PIL import Image, ImageDraw

        save_path.parent.mkdir(parents=True, exist_ok=True)
        img = Image.new("RGB", (640, 200), color=(24, 34, 41))
        draw = ImageDraw.Draw(img)
        draw.text((16, 16), f"Contact: {self._current_contact}", fill=(230, 230, 230))
        draw.text((16, 48), f"Draft: {self._current_message[:80]}", fill=(180, 240, 180))
        img.save(str(save_path))
        self.screenshots.append(save_path)
        return save_path

    def read_chat_header(self, region: list[int]) -> str:
        return self.header_override.get(self._current_contact, self._current_contact)

    def ocr_region(self, region: list[int], save_path: Path | None = None) -> str:
        if save_path is not None:
            self.screenshot(save_path, region=region)
        if self._current_contact in self.compose_override:
            return self.compose_override[self._current_contact]
        return self._current_message

    def read_screen_alerts(self) -> str:
        return self.alert_text

    def classify_tick(self, region: list[int], ticks_dir: Path) -> str:
        return self.tick_map.get(self._current_contact, "read")
