"""Eligibility checks and message template rendering."""

from __future__ import annotations

from datetime import datetime, time as dt_time, timedelta
from pathlib import Path
from typing import Any

from .db import MessengerDB
from .input_loader import CRECandidate

DEFAULT_TEMPLATE = (
    "Hi {name}, this is Rayen from The Sleep Company. "
    "Your SharpSell modules are still pending: {modules}. "
    "Please complete them today. Reply OK if you have seen this. Thank you."
)

BLOCKED_CALL_OUTCOMES = {"yes", "acknowledged"}


def format_modules_list(modules: tuple[str, ...] | list[str], max_items: int = 5) -> str:
    """Join modules with commas; if >5, show first 5 and 'and N more'."""
    cleaned = [m.strip() for m in modules if m and m.strip()]
    if not cleaned:
        return ""
    if len(cleaned) <= max_items:
        return ", ".join(cleaned)
    rest = len(cleaned) - max_items
    return f"{', '.join(cleaned[:max_items])} and {rest} more"


def build_message(
    name: str,
    modules: tuple[str, ...] | list[str],
    template: str = DEFAULT_TEMPLATE,
    max_modules_listed: int = 5,
) -> str:
    """Render the reminder message for a CRE."""
    mods_str = format_modules_list(modules, max_items=max_modules_listed)
    first_name = (name or "").strip() or "there"
    return template.replace("{name}", first_name).replace("{modules}", mods_str)


def is_within_window(now: datetime, config: dict[str, Any]) -> tuple[bool, str]:
    """Check Mon-Sat, 09:30 to 20:00 local time (configurable in config.yaml)."""
    win = config.get("window", {})
    days = {str(d).strip().lower()[:3] for d in win.get("days", ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat"])}
    day_abbr = now.strftime("%a").lower()[:3]
    if day_abbr not in days:
        return False, f"outside allowed days ({now.strftime('%A')})"
    start_s = str(win.get("start", "09:30"))
    end_s = str(win.get("end", "20:00"))
    sh, sm = (int(x) for x in start_s.split(":", 1))
    eh, em = (int(x) for x in end_s.split(":", 1))
    t = now.timetz().replace(tzinfo=None)
    if not (dt_time(sh, sm) <= t < dt_time(eh, em)):
        return False, f"outside window {start_s}-{end_s} (now {now.strftime('%H:%M')})"
    return True, ""


def check_candidate_eligibility(
    cand: CRECandidate,
    db: MessengerDB,
    config: dict[str, Any],
    now: datetime,
    skip_csv_path: Path | None = None,
) -> tuple[bool, str]:
    """Return (eligible, reason) enforcing all rules."""
    if not cand.pending_modules:
        return False, "completed (no pending modules)"
    if cand.last_call_outcome.strip().lower() in BLOCKED_CALL_OUTCOMES:
        return False, f"already reached on call ({cand.last_call_outcome})"
    if db.is_skipped(cand.cre_key, name=cand.name, skip_csv_path=skip_csv_path):
        return False, "on skip_list"

    limits = config.get("limits", {})
    max_per_day = int(limits.get("max_per_cre_per_day", 4))
    min_hours = float(limits.get("min_hours_between", 3.0))

    today_iso = now.date().isoformat()
    sent_today = db.sends_today_count(cand.cre_key, today_iso)
    if sent_today >= max_per_day:
        return False, f"daily limit reached ({sent_today}/{max_per_day})"

    last_ts = db.last_send_time(cand.cre_key)
    if last_ts is not None:
        elapsed = now - last_ts
        if elapsed < timedelta(hours=min_hours):
            mins_left = int((timedelta(hours=min_hours) - elapsed).total_seconds() // 60) + 1
            return False, f"sent recently (<{min_hours:g}h; ~{mins_left}m left)"

    return True, f"pending={len(cand.pending_modules)}, last_call={cand.last_call_outcome}"
