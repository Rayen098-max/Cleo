#!/usr/bin/env python3
"""WhatsApp Desktop transport for sharpsell-dialer.

Uses Windows UI Automation (uiautomation) and the whatsapp:// URI scheme to:
  1. Open a chat for a target phone number in WhatsApp Desktop.
  2. Click the Voice Call button.
  3. Poll the WhatsApp Desktop UI for call state (DIALING, ACTIVE via timer, IDLE).
  4. Click End Call when done.

All UI interactions are abstracted behind a small backend interface so unit tests
can exercise every state transition without needing a live WhatsApp Desktop window.
"""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional

_CALL_TIMER_RE = re.compile(r"\b\d{1,2}:\d{2}\b")
_DIALING_WORDS = ("calling", "ringing", "connecting", "waiting")
_TERMINAL_CALL_WORDS = (
    "unavailable",
    "no answer",
    "declined",
    "call ended",
    "couldn't place call",
    "not on whatsapp",
    "phone number shared via url is invalid",
)
_END_CALL_NAMES = ("end call", "hang up", "leave call", "disconnect")


@dataclass(frozen=True)
class WhatsAppUIState:
    """Observed UI state across WhatsApp Desktop windows."""
    window_found: bool
    has_end_button: bool
    texts: tuple[str, ...] = ()
    call_button_found: bool = False
    has_call_window: bool = False


class UIABackend:
    """Real Windows UI Automation backend for WhatsApp Desktop."""

    def __init__(self) -> None:
        self._prev_hwnd: Optional[int] = None
        self._restored_after_popup: bool = False

    def _capture_foreground(self) -> None:
        """Remember the user's active window before WhatsApp steals focus."""
        try:
            import win32gui
            hwnd = win32gui.GetForegroundWindow()
            if hwnd:
                title = (win32gui.GetWindowText(hwnd) or "").lower()
                cls = (win32gui.GetClassName(hwnd) or "").lower()
                if "whatsapp" not in title and "whatsapp" not in cls:
                    self._prev_hwnd = hwnd
        except Exception:
            pass

    def _send_whatsapp_to_back_and_restore(self, wins: Optional[list[Any]] = None) -> None:
        """Push WhatsApp windows behind other apps and restore the user's window."""
        try:
            import win32con
            import win32gui
            target_wins = wins if wins is not None else self._whatsapp_windows()
            for win in target_wins:
                try:
                    hwnd = getattr(win, "NativeWindowHandle", 0)
                    if hwnd:
                        win32gui.SetWindowPos(
                            hwnd,
                            win32con.HWND_BOTTOM,
                            0, 0, 0, 0,
                            win32con.SWP_NOACTIVATE | win32con.SWP_NOMOVE | win32con.SWP_NOSIZE,
                        )
                except Exception:
                    pass
            if self._prev_hwnd and win32gui.IsWindow(self._prev_hwnd):
                try:
                    win32gui.SetForegroundWindow(self._prev_hwnd)
                except Exception:
                    pass
        except Exception:
            pass

    def open_uri(self, uri: str) -> None:
        self._capture_foreground()
        self._restored_after_popup = False
        os.startfile(uri)  # type: ignore[attr-defined]

    @staticmethod
    def _whatsapp_pids() -> set[int]:
        try:
            import psutil
            return {
                p.info["pid"]
                for p in psutil.process_iter(["pid", "name"])
                if "whatsapp" in (p.info.get("name") or "").lower()
            }
        except Exception:
            return set()

    def _whatsapp_windows(self) -> list[Any]:
        import uiautomation as auto
        root = auto.GetRootControl()
        wa_pids = self._whatsapp_pids()
        wins = []
        for win in root.GetChildren():
            name = (win.Name or "").lower()
            cls = (win.ClassName or "").lower()
            try:
                pid = win.ProcessId
            except Exception:
                pid = None
            if wa_pids:
                matched = (pid is not None and pid in wa_pids)
            else:
                if any(t in name for t in ("cmd.exe", "powershell", "antigravity", "visual studio code")):
                    matched = False
                else:
                    matched = ("whatsapp" in name or "whatsapp" in cls)
            if matched:
                try:
                    rect = win.BoundingRectangle
                    if rect.width() <= 0 or rect.height() <= 0:
                        continue
                except Exception:
                    pass
                wins.append(win)
        return wins

    def ensure_ready(self) -> str:
        wins = self._whatsapp_windows()
        if not wins:
            raise RuntimeError(
                "WhatsApp Desktop window not found. Open WhatsApp Desktop, "
                "sign in, and keep it open on your desktop."
            )
        return wins[0].Name or "WhatsApp"

    @staticmethod
    def _bring_to_front(win: Any) -> None:
        """Ensure a WhatsApp window is restored and in the foreground."""
        try:
            import win32con
            import win32gui
            hwnd = getattr(win, "NativeWindowHandle", 0)
            if hwnd:
                if win32gui.IsIconic(hwnd):
                    win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
                win32gui.SetForegroundWindow(hwnd)
        except Exception:
            pass
        try:
            win.SetFocus()
        except Exception:
            pass

    def open_chat(self, phone: str) -> None:
        """Open (or focus) the chat for a number in WhatsApp Desktop."""
        digits = re.sub(r"\D", "", str(phone or ""))
        if len(digits) == 10:
            digits = "91" + digits
        self._capture_foreground()
        os.startfile(f"whatsapp://send?phone={digits}")  # type: ignore[attr-defined]

    def find_text(self, fragment: str, timeout: float = 5.0) -> bool:
        """True when a WhatsApp window shows text containing `fragment`."""
        needle = " ".join((fragment or "").split()).lower()
        if not needle:
            return False
        try:
            import uiautomation as auto
        except Exception:
            return False
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            auto.SetGlobalSearchTimeout(0.0)
            for win in self._whatsapp_windows():
                texts: list[str] = []
                self._walk_controls(win, texts, max_depth=30)
                if any(needle in t.lower() for t in texts):
                    return True
            time.sleep(0.25)
        return False

    def screenshot(self, out_path: str) -> bool:
        """Save a PNG of the WhatsApp window. Returns False (never raises) when
        Pillow or the window is unavailable - proof is optional."""
        try:
            from PIL import ImageGrab
        except Exception as exc:
            print(f"[Messenger] screenshot skipped (Pillow unavailable): {exc}")
            return False
        wins = self._whatsapp_windows()
        if not wins:
            return False
        try:
            rect = wins[0].BoundingRectangle
            box = (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))
            if box[2] <= box[0] or box[3] <= box[1]:
                box = None
            img = ImageGrab.grab(bbox=box)
            folder = os.path.dirname(out_path)
            if folder:
                os.makedirs(folder, exist_ok=True)
            img.save(out_path)
            return True
        except Exception as exc:
            print(f"[Messenger] screenshot failed (non-fatal): {exc}")
            return False

    def click_voice_call(self, timeout: float = 8.0) -> bool:
        import uiautomation as auto
        auto.SetGlobalSearchTimeout(0.1)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            wins = self._whatsapp_windows()
            for win in wins:
                self._bring_to_front(win)
                for btn_name in ("Voice call", "Audio call"):
                    ctrl = win.ButtonControl(Name=btn_name, searchDepth=25)
                    if ctrl.Exists(0.1, 0.05):
                        self._invoke(ctrl)
                        return True
                btn = self._find_button(win, self._is_voice_call_button, max_depth=24)
                if btn is not None:
                    self._invoke(btn)
                    return True
            time.sleep(0.25)
        return False

    def click_end_call(self) -> bool:
        wins = self._whatsapp_windows()
        ended_clicked = False
        for win in wins:
            self._bring_to_front(win)
            btn = self._find_button(win, self._is_end_call_button)
            if btn is not None:
                self._invoke(btn)
                ended_clicked = True
                break
        if not ended_clicked:
            for win in wins:
                if (win.Name or "").strip().lower() in ("whatsapp", "voice call", "video call"):
                    self._bring_to_front(win)
                    close_btn = self._find_button(
                        win, lambda n, aid: n.lower().strip() == "close", max_depth=5
                    )
                    if close_btn is not None:
                        self._invoke(close_btn)
                        ended_clicked = True
                        break
                    try:
                        win.GetWindowPattern().Close()
                        ended_clicked = True
                        break
                    except Exception:
                        pass
                    try:
                        import win32con
                        import win32gui
                        hwnd = getattr(win, "NativeWindowHandle", 0)
                        if hwnd:
                            win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
                            ended_clicked = True
                            break
                    except Exception:
                        pass
        if not ended_clicked:
            return False
        # Wait briefly (up to 2.0s) for WhatsApp UI to confirm idle
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            st, _ = parse_whatsapp_ui_state(self.inspect_state())
            if st == "idle":
                return True
            time.sleep(0.2)
        return True

    def inspect_state(self) -> WhatsAppUIState:
        import uiautomation as auto
        auto.SetGlobalSearchTimeout(0.0)
        wins = self._whatsapp_windows()
        if not wins:
            return WhatsAppUIState(window_found=False, has_end_button=False)

        has_end = False
        has_call_btn = False
        has_call_win = False
        texts: list[str] = []

        if len(wins) > 1:
            for win in wins:
                try:
                    wname = (win.Name or "").strip().lower()
                    rect = win.BoundingRectangle
                    if wname in ("whatsapp", "voice call", "video call") and rect.width() >= 200 and rect.height() >= 200:
                        has_call_win = True
                        # Read shallow status texts from the call popup (Calling/Ringing/Unavailable/etc.)
                        self._walk_controls(win, texts, max_depth=12)
                        break
                except Exception:
                    pass

        # Fast single native UIA lookup for WhatsApp Beta's live call indicator
        for win in wins:
            try:
                if win.TextControl(Name="• In call", searchDepth=32).Exists(0.01, 0.01):
                    texts.append("• In call")
                    has_call_win = True
                    break
            except Exception:
                pass

        # Also check for "not on whatsapp" / "invalid" dialog text if no popup is open
        if not has_call_win:
            for win in wins:
                try:
                    for term in ("Phone number shared via url is invalid.", "isn't on WhatsApp"):
                        if win.TextControl(Name=term, searchDepth=18).Exists(0.01, 0.01):
                            texts.append(term)
                            break
                except Exception:
                    pass

        # Only check shallow End Call button if no call popup was detected yet
        if not texts and not has_call_win:
            for win in wins:
                if self._find_button(win, self._is_end_call_button, max_depth=6) is not None:
                    has_end = True
                    break

        return WhatsAppUIState(
            window_found=True,
            has_end_button=has_end,
            texts=tuple(texts),
            call_button_found=has_call_btn,
            has_call_window=has_call_win,
        )

    @staticmethod
    def _is_voice_call_button(name: str, auto_id: str) -> bool:
        n = name.lower().strip()
        aid = auto_id.lower().strip()
        if "video" in n or "video" in aid or "end" in n or "miss" in n:
            return False
        if n in ("voice call", "audio call", "call"):
            return True
        if "voice call" in n or "audio call" in n:
            return True
        if "audiocall" in aid or "voicecall" in aid:
            return True
        return False

    @staticmethod
    def _is_end_call_button(name: str, auto_id: str) -> bool:
        n = name.lower().strip()
        aid = auto_id.lower().strip()
        if any(w in n for w in _END_CALL_NAMES):
            return True
        if "endcall" in aid or "hangup" in aid:
            return True
        return False

    @staticmethod
    def _invoke(ctrl: Any) -> None:
        try:
            ctrl.GetInvokePattern().Invoke()
        except Exception:
            ctrl.Click()

    @classmethod
    def _find_button(cls, root: Any, predicate: Callable[[str, str], bool], max_depth: int = 35) -> Optional[Any]:
        stack = [(root, 0)]
        while stack:
            ctrl, depth = stack.pop(0)
            if depth > max_depth:
                continue
            try:
                ctype = ctrl.ControlTypeName
                if ctype in ("ButtonControl", "MenuItemControl"):
                    if predicate(ctrl.Name or "", ctrl.AutomationId or ""):
                        return ctrl
                for ch in ctrl.GetChildren():
                    stack.append((ch, depth + 1))
            except Exception:
                continue
        return None

    @classmethod
    def _walk_controls(cls, root: Any, texts: list[str], max_depth: int = 35) -> None:
        stack = [(root, 0)]
        while stack:
            ctrl, depth = stack.pop(0)
            if depth > max_depth:
                continue
            try:
                if ctrl.ControlTypeName in ("TextControl", "StatusBarControl"):
                    txt = (ctrl.Name or "").strip()
                    if txt:
                        texts.append(txt)
                for ch in ctrl.GetChildren():
                    stack.append((ch, depth + 1))
            except Exception:
                continue


def parse_whatsapp_ui_state(ui: WhatsAppUIState) -> tuple[str, str]:
    """Convert WhatsAppUIState into (call_state, note).

    Returns one of: 'idle', 'dialing', 'active', 'unknown'.
    """
    if not ui.window_found:
        return "unknown", "WhatsApp Desktop window not found"

    joined = " | ".join(ui.texts).lower()
    # WhatsApp Beta shows "• In call" and "In call • Click to return" when answered
    if "• in call" in joined or "in call • click to return" in joined:
        return "active", "WhatsApp call active"

    if ui.has_end_button or ui.has_call_window:
        if _CALL_TIMER_RE.search(joined):
            return "active", "WhatsApp call timer active"
        for term in _TERMINAL_CALL_WORDS:
            if term in joined:
                return "idle", f"WhatsApp call {term}"
        for w in _DIALING_WORDS:
            if w in joined:
                return "dialing", f"WhatsApp call {w}"
        return "dialing", "WhatsApp call window open"

    for term in _TERMINAL_CALL_WORDS:
        if term in joined:
            return "idle", f"WhatsApp {term}"

    return "idle", ""


def dump_whatsapp_ui() -> None:
    backend = UIABackend()
    wins = backend._whatsapp_windows()
    if not wins:
        print("No WhatsApp window found.")
        return
    for w_idx, win in enumerate(wins):
        try:
            rect = win.BoundingRectangle
            offscreen = win.IsOffscreen
        except Exception:
            rect, offscreen = None, None
        print(f"=== Window {w_idx}: {win.Name!r} ({win.ClassName!r}) offscreen={offscreen} rect={rect} ===")
        stack = [(win, 0)]
        seen = 0
        while stack and seen < 250:
            ctrl, depth = stack.pop(0)
            if depth > 35:
                continue
            try:
                ctype = ctrl.ControlTypeName
                name = (ctrl.Name or "").strip()
                aid = (ctrl.AutomationId or "").strip()
                if ctype in ("ButtonControl", "MenuItemControl", "ToggleButtonControl") or (
                    ctype == "TextControl" and any(
                        k in name.lower() for k in ("call", "ring", "connect", ":")
                    )
                ):
                    if name or aid:
                        print(f"  d={depth:2d} {ctype:18s} name={name!r} id={aid!r}")
                        seen += 1
                for ch in ctrl.GetChildren():
                    stack.append((ch, depth + 1))
            except Exception:
                continue


if __name__ == "__main__":
    import sys
    if "--dump-ui" in sys.argv:
        dump_whatsapp_ui()
