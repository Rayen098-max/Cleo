"""Core orchestration for sharpsell_messenger_gui: start, check-ticks, calibrate, report."""

from __future__ import annotations

import random
import re
import shutil
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from .config import save_local_config
from .db import MessengerDB
from .eligibility import (
    DEFAULT_TEMPLATE,
    build_message,
    check_candidate_eligibility,
    is_within_window,
)
from .input_loader import CRECandidate, load_candidates
from .ui_driver import UiDriver

ACCOUNT_WARNING_TERMS = (
    "account is restricted",
    "temporarily banned",
    "banned from using whatsapp",
    "account has been banned",
    "spam",
    "violation of our terms",
)

UNEXPECTED_SCREEN_TERMS = (
    "phone number shared via url is invalid",
    "is not on whatsapp",
    "qr code",
    "link a device",
    "update available",
    "log in",
)


def _safe_slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "_", (text or "cre").strip()).strip("_") or "cre"


def cleanup_old_screenshots(logs_dir: Path, retention_days: int = 30, now: datetime | None = None) -> int:
    """Delete date folders in logs_dir older than retention_days."""
    if not logs_dir.exists():
        return 0
    cutoff = (now or datetime.now()).date() - timedelta(days=retention_days)
    removed = 0
    for child in logs_dir.iterdir():
        if not child.is_dir():
            continue
        try:
            d = datetime.strptime(child.name, "%Y-%m-%d").date()
        except ValueError:
            continue
        if d < cutoff:
            try:
                shutil.rmtree(child)
                removed += 1
            except OSError:
                pass
    return removed


def _check_stop(stop_flag: dict[str, bool], stop_file: Path) -> bool:
    return bool(stop_flag.get("stopped")) or stop_file.exists()


def _header_matches(header_txt: str, cand: CRECandidate) -> bool:
    """Match chat header by saved contact name OR last-10 phone digits."""
    hdr = (header_txt or "").strip().lower()
    if not hdr:
        return False
    if hdr in {cand.wa_contact.strip().lower(), cand.name.strip().lower()}:
        return True
    cand_digits = "".join(ch for ch in cand.phone if ch.isdigit())[-10:]
    hdr_digits = "".join(ch for ch in hdr if ch.isdigit())
    return bool(cand_digits and len(cand_digits) == 10 and cand_digits in hdr_digits)


def _search_query_for(cand: CRECandidate) -> str:
    """Use explicit wa_contact override if set, otherwise search by phone number."""
    if cand.wa_contact.strip() and cand.wa_contact.strip().lower() != cand.name.strip().lower():
        return cand.wa_contact.strip()
    return cand.phone.strip() or cand.wa_contact.strip()


def _clear_compose_box(driver: UiDriver, shortcuts: dict[str, list[str]]) -> None:
    try:
        driver.press_keys(shortcuts.get("select_all", ["ctrl", "a"]))
        driver.press_keys(shortcuts.get("delete", ["delete"]))
    except Exception:
        pass


def _detect_screen_issue(alerts_text: str) -> tuple[str, str]:
    """Return ('ban'|'unexpected'|'', matched_reason)."""
    low = (alerts_text or "").lower()
    if not low:
        return "", ""
    for term in ACCOUNT_WARNING_TERMS:
        if term in low:
            return "ban", term
    for term in UNEXPECTED_SCREEN_TERMS:
        if term in low:
            return "unexpected", term
    return "", ""


def run_round(
    *,
    source_path: str | Path,
    config: dict[str, Any],
    db: MessengerDB,
    driver: UiDriver,
    live: bool = False,
    max_per_round: int | None = None,
    state_path: str | Path | None = None,
    base_dir: Path | None = None,
    now_fn: Callable[[], datetime] = datetime.now,
    input_fn: Callable[[str], str] = input,
    printer: Callable[[str], None] = print,
    rng: random.Random | None = None,
    countdown_seconds: int = 0,
) -> int:
    """Run one reminder round. Dry-run by default; --live requires typing SEND."""
    now = now_fn()
    rng = rng or random.Random()
    work_dir = base_dir or Path.cwd()
    paths_cfg = config.get("paths", {})
    logs_root = work_dir / paths_cfg.get("logs_dir", "logs")
    skip_csv = work_dir / paths_cfg.get("skip_list_csv", "skip_list.csv")
    stop_file = work_dir / "STOP"

    limits = config.get("limits", {})
    retention_days = int(limits.get("screenshot_retention_days", 30))
    cleanup_old_screenshots(logs_root, retention_days=retention_days, now=now)

    # Window check: Mon-Sat, 09:30-20:00
    in_win, win_reason = is_within_window(now, config)
    if not in_win:
        printer(f"[Window] Not sending: {win_reason}. Exiting cleanly.")
        return 0

    candidates = load_candidates(source_path, state_path=state_path, printer=printer)
    cap = max_per_round if max_per_round is not None else int(limits.get("max_per_round", 25))

    msg_cfg = config.get("message", {})
    template = str(msg_cfg.get("template", DEFAULT_TEMPLATE))
    max_mods = int(msg_cfg.get("max_modules_listed", 5))

    eligible_items: list[tuple[CRECandidate, str, str]] = []
    for cand in candidates:
        ok, reason = check_candidate_eligibility(cand, db, config, now, skip_csv_path=skip_csv)
        if ok:
            msg = build_message(cand.name, cand.pending_modules, template=template, max_modules_listed=max_mods)
            eligible_items.append((cand, reason, msg))
            if len(eligible_items) >= cap:
                break

    printer(f"\n=== PREVIEW ({'LIVE' if live else 'DRY-RUN'}) - {len(eligible_items)} eligible (cap={cap}) ===")
    for idx, (cand, reason, msg) in enumerate(eligible_items, start=1):
        printer(f"  {idx}. {cand.name} (WA: {cand.wa_contact}) | {cand.store} | {reason}")
        printer(f"     Msg: {msg}")

    if not eligible_items:
        printer("No eligible CREs for this round.")
        return 0

    if live:
        typed = input_fn("\nType SEND to confirm LIVE sending (anything else aborts): ").strip()
        if typed != "SEND":
            printer("Aborted: confirmation was not SEND.")
            return 1

    # Round folder: logs/YYYY-MM-DD/round-N/
    day_dir = logs_root / now.strftime("%Y-%m-%d")
    day_dir.mkdir(parents=True, exist_ok=True)
    existing_rounds = [d.name for d in day_dir.iterdir() if d.is_dir() and d.name.startswith("round-")]
    round_num = len(existing_rounds) + 1
    round_id = f"{now.strftime('%Y-%m-%d')}-round-{round_num}"
    round_dir = day_dir / f"round-{round_num}"
    round_dir.mkdir(parents=True, exist_ok=True)
    plain_log = round_dir / "round.log"

    def _log(line: str) -> None:
        ts = now_fn().isoformat(timespec="seconds")
        entry = f"{ts}  {line}"
        printer(entry)
        with plain_log.open("a", encoding="utf-8") as fh:
            fh.write(entry + "\n")

    wa_cfg = config.get("whatsapp", {})
    shortcuts = wa_cfg.get("shortcuts", {})
    regions = wa_cfg.get("regions", {})
    max_consec_skips = int(limits.get("stop_after_consecutive_skips", 3))
    min_gap = float(limits.get("min_gap_seconds", 20.0))
    max_gap = float(limits.get("max_gap_seconds", 60.0))

    ok_pre, pre_msg = driver.preflight(wa_cfg.get("window_titles", ["WhatsApp", "WhatsApp Beta"]))
    if not ok_pre:
        _log(f"PREFLIGHT FAILED: {pre_msg}")
        return 1

    baseline_png = round_dir / f"{now_fn().strftime('%H%M%S')}_baseline.png"
    driver.screenshot(baseline_png)
    _log(f"Started round {round_id} ({'LIVE' if live else 'DRY-RUN'}); baseline={baseline_png}")

    if live and countdown_seconds > 0:
        printer("Do not touch the mouse or keyboard. Corner of screen = stop.")
        for s in range(countdown_seconds, 0, -1):
            if stop_file.exists():
                _log("stopped by user (STOP file during countdown)")
                return 1
            printer(f"Starting in {s}...")
            driver.sleep(1.0)

    stop_flag = {"stopped": False}
    driver.register_kill_hotkey(
        str(wa_cfg.get("kill_hotkey", "ctrl+alt+q")),
        lambda: stop_flag.__setitem__("stopped", True),
    )

    consec_skips = 0
    try:
        for idx, (cand, _elig_reason, msg) in enumerate(eligible_items):
            if _check_stop(stop_flag, stop_file):
                _clear_compose_box(driver, shortcuts)
                _log("stopped by user")
                break

            now_step = now_fn()
            in_win_now, win_msg = is_within_window(now_step, config)
            if not in_win_now:
                _log(f"Window closed ({win_msg}); stopping round cleanly.")
                break

            slug = _safe_slug(cand.name)
            ts_tag = now_step.strftime("%H%M%S")
            mods_str = ", ".join(cand.pending_modules)

            def _record(status: str, reason: str, png_path: Path) -> None:
                db.record_send(
                    ts=now_fn().isoformat(timespec="seconds"),
                    cre_key=cand.cre_key,
                    name=cand.name,
                    store=cand.store,
                    modules=mods_str,
                    round_id=round_id,
                    status=status,
                    reason=reason,
                    screenshot_path=str(png_path),
                )
                _log(f"{cand.name} -> {status} ({reason}) [{png_path.name}]")

            try:
                # Step 0b: check for account ban/restriction or unexpected screen
                issue_kind, issue_term = _detect_screen_issue(driver.read_screen_alerts())
                if issue_kind == "ban":
                    ban_png = round_dir / f"{ts_tag}_{slug}_account_warning.png"
                    driver.screenshot(ban_png)
                    _log(f"STOPPED: account warning ({issue_term})")
                    return 2
                if issue_kind == "unexpected":
                    skip_png = round_dir / f"{ts_tag}_{slug}_skipped.png"
                    driver.screenshot(skip_png)
                    _record("skipped", f"unexpected screen: {issue_term}", skip_png)
                    consec_skips += 1
                    if consec_skips >= max_consec_skips:
                        _log(f"STOPPED: {consec_skips} consecutive skips")
                        break
                    continue

                # Step 1: Esc + focus search (Ctrl+F, plus calibrated search_click_xy if set)
                driver.press_keys(shortcuts.get("close_chat", ["esc"]))
                driver.press_keys(shortcuts.get("focus_search", ["ctrl", "f"]))
                search_xy = regions.get("search_click_xy")
                if search_xy and len(search_xy) == 2:
                    driver.click(int(search_xy[0]), int(search_xy[1]))
                    driver.press_keys(shortcuts.get("select_all", ["ctrl", "a"]))
                    driver.press_keys(shortcuts.get("delete", ["delete"]))

                # Step 2: paste contact name or phone number
                search_query = _search_query_for(cand)
                driver.paste_text(search_query)
                driver.sleep(1.2)

                # Step 3: Down, Enter to open first result
                driver.press_keys(["down"])
                driver.press_keys(["enter"])
                driver.sleep(float(wa_cfg.get("open_chat_wait_seconds", 2.0)))

                if _check_stop(stop_flag, stop_file):
                    _clear_compose_box(driver, shortcuts)
                    _log("stopped by user")
                    break

                # Check screen alerts again after opening chat
                issue_kind2, issue_term2 = _detect_screen_issue(driver.read_screen_alerts())
                if issue_kind2 == "ban":
                    ban_png = round_dir / f"{ts_tag}_{slug}_account_warning.png"
                    driver.screenshot(ban_png)
                    _log(f"STOPPED: account warning ({issue_term2})")
                    return 2
                if issue_kind2 == "unexpected":
                    skip_png = round_dir / f"{ts_tag}_{slug}_skipped.png"
                    driver.screenshot(skip_png)
                    _record("skipped", f"unexpected screen: {issue_term2}", skip_png)
                    consec_skips += 1
                    if consec_skips >= max_consec_skips:
                        _log(f"STOPPED: {consec_skips} consecutive skips")
                        break
                    continue

                # Step 4: Verify chat header equals contact name or phone digits
                header_txt = driver.read_chat_header(regions.get("header", [480, 45, 1100, 105])).strip()
                if not _header_matches(header_txt, cand):
                    skip_png = round_dir / f"{ts_tag}_{slug}_skipped.png"
                    driver.screenshot(skip_png)
                    _record("skipped", f"header mismatch: got {header_txt!r}, expected {cand.wa_contact!r} / {cand.phone}", skip_png)
                    consec_skips += 1
                    if consec_skips >= max_consec_skips:
                        _log(f"STOPPED: {consec_skips} consecutive skips")
                        break
                    continue

                # Step 5: Click compose box (calibrated) and paste message
                compose_xy = regions.get("compose_click_xy")
                if compose_xy and len(compose_xy) == 2:
                    driver.click(int(compose_xy[0]), int(compose_xy[1]))
                driver.paste_text(msg)

                compose_png = round_dir / f"{ts_tag}_{slug}_{'dry_run' if not live else 'compose'}.png"
                compose_ocr = driver.ocr_region(regions.get("compose_box", [340, 930, 1750, 1020]), save_path=compose_png)
                first_name = cand.name.strip().split()[0].lower()
                first_mod = cand.pending_modules[0].strip().lower()
                if first_name not in compose_ocr.lower() or first_mod not in compose_ocr.lower():
                    _clear_compose_box(driver, shortcuts)
                    _record("skipped", "compose OCR missing name or first module", compose_png)
                    consec_skips += 1
                    if consec_skips >= max_consec_skips:
                        _log(f"STOPPED: {consec_skips} consecutive skips")
                        break
                    continue

                # Step 6: Dry-run stops here and clears box; Live presses Enter ONCE
                if not live:
                    _clear_compose_box(driver, shortcuts)
                    _record("dry_run", "dry-run preview pasted and cleared (Enter not pressed)", compose_png)
                    consec_skips = 0
                else:
                    if _check_stop(stop_flag, stop_file):
                        _clear_compose_box(driver, shortcuts)
                        _log("stopped by user")
                        break
                    driver.press_keys(shortcuts.get("send", ["enter"]))
                    driver.sleep(float(wa_cfg.get("post_send_wait_seconds", 2.0)))

                    sent_png = round_dir / f"{ts_tag}_{slug}_sent.png"
                    bubble_ocr = driver.ocr_region(regions.get("last_bubble", [900, 760, 1850, 920]), save_path=sent_png)
                    # Step 7: Confirm first 20 chars appear at bottom (never retry!)
                    prefix = msg[:20].strip().lower()
                    if prefix and prefix in bubble_ocr.lower():
                        _record("sent", "confirmed in bottom bubble", sent_png)
                    else:
                        _record("unknown", "sent Enter pressed; bottom bubble unconfirmed (no retry)", sent_png)
                    consec_skips = 0

            except Exception as exc:
                err_name = type(exc).__name__
                err_png = round_dir / f"{ts_tag}_{slug}_skipped.png"
                try:
                    driver.screenshot(err_png)
                except Exception:
                    pass
                _clear_compose_box(driver, shortcuts)
                if "FailSafe" in err_name:
                    _log("stopped by user (PyAutoGUI failsafe)")
                    break
                _record("skipped", f"exception: {err_name}: {exc}", err_png)
                consec_skips += 1
                if consec_skips >= max_consec_skips:
                    _log(f"STOPPED: {consec_skips} consecutive skips")
                    break

            # Step 8: random gap between CREs
            if idx < len(eligible_items) - 1 and not _check_stop(stop_flag, stop_file):
                gap = rng.uniform(min_gap, max_gap)
                _log(f"Waiting {gap:.1f}s before next CRE...")
                driver.sleep(gap)
    finally:
        driver.unregister_kill_hotkey()

    summary_csv = db.export_round_csv(round_id, round_dir / "round_summary.csv")
    _log(f"Round complete. Summary CSV: {summary_csv}")
    return 0


def run_check_ticks(
    *,
    config: dict[str, Any],
    db: MessengerDB,
    driver: UiDriver,
    base_dir: Path | None = None,
    now_fn: Callable[[], datetime] = datetime.now,
    printer: Callable[[str], None] = print,
) -> int:
    """Best-effort tick inspection for CREs messaged today."""
    now = now_fn()
    today_iso = now.date().isoformat()
    rows = db.sent_today_rows(today_iso)
    if not rows:
        printer("No sent messages today to check ticks for.")
        return 0

    wa_cfg = config.get("whatsapp", {})
    shortcuts = wa_cfg.get("shortcuts", {})
    regions = wa_cfg.get("regions", {})
    work_dir = base_dir or Path.cwd()
    ticks_dir = work_dir / config.get("paths", {}).get("ticks_dir", "assets/ticks")

    ok_pre, pre_msg = driver.preflight(wa_cfg.get("window_titles", ["WhatsApp", "WhatsApp Beta"]))
    if not ok_pre:
        printer(f"PREFLIGHT FAILED: {pre_msg}")
        return 1

    for row in rows:
        contact = row["name"]
        driver.press_keys(shortcuts.get("close_chat", ["esc"]))
        driver.press_keys(shortcuts.get("focus_search", ["ctrl", "alt", "/"]))
        driver.paste_text(contact)
        driver.sleep(1.0)
        driver.press_keys(["down"])
        driver.press_keys(["enter"])
        driver.sleep(float(wa_cfg.get("open_chat_wait_seconds", 2.0)))

        header_txt = driver.read_chat_header(regions.get("header", [320, 40, 900, 110])).strip().lower()
        if header_txt != contact.strip().lower():
            printer(f"  {contact}: skipped tick check (header mismatch {header_txt!r})")
            continue

        tick_state = driver.classify_tick(regions.get("last_tick", [1760, 860, 1840, 910]), ticks_dir)
        db.update_tick_state(row["id"], tick_state, now_fn().isoformat(timespec="seconds"))
        printer(f"  {contact}: tick_state={tick_state}")
    return 0


def run_calibrate(
    config: dict[str, Any],
    driver: UiDriver,
    calibrate_ticks: bool = False,
    base_dir: Path | None = None,
    input_fn: Callable[[str], str] = input,
    printer: Callable[[str], None] = print,
) -> int:
    """Interactive calibration wizard writing config.local.yaml and optional tick crops."""
    wa_cfg = config.get("whatsapp", {})
    ok, msg = driver.preflight(wa_cfg.get("window_titles", ["WhatsApp", "WhatsApp Beta"]))
    if not ok:
        printer(f"Preflight failed: {msg}")
        return 1

    printer("Preflight OK: WhatsApp focused, maximized, 100% scaling, primary monitor.")
    printer("Testing search shortcut (Esc -> Ctrl+Alt+/)...")
    shortcuts = wa_cfg.get("shortcuts", {})
    driver.press_keys(shortcuts.get("close_chat", ["esc"]))
    driver.press_keys(shortcuts.get("focus_search", ["ctrl", "alt", "/"]))

    local_cfg: dict[str, Any] = {"whatsapp": {"regions": dict(wa_cfg.get("regions", {}))}}
    coords = input_fn("Enter compose_click_xy as 'x,y' (or press Enter to keep default): ").strip()
    if "," in coords:
        xs, ys = coords.split(",", 1)
        local_cfg["whatsapp"]["regions"]["compose_click_xy"] = [int(xs.strip()), int(ys.strip())]

    out_path = save_local_config(local_cfg)
    printer(f"Saved calibrated settings to {out_path}")

    if calibrate_ticks:
        work_dir = base_dir or Path.cwd()
        ticks_dir = work_dir / config.get("paths", {}).get("ticks_dir", "assets/ticks")
        ticks_dir.mkdir(parents=True, exist_ok=True)
        tick_region = local_cfg["whatsapp"]["regions"].get("last_tick", [1760, 860, 1840, 910])
        for name in ("single_grey", "double_grey", "double_blue"):
            input_fn(f"Show a '{name}' tick inside region {tick_region}, then press Enter...")
            driver.screenshot(ticks_dir / f"{name}.png", region=tick_region)
            printer(f"Saved {ticks_dir / f'{name}.png'}")
    return 0


def print_report(db: MessengerDB, today_iso: str, export_csv: Path | None = None, printer: Callable[[str], None] = print) -> int:
    """Print today's sent/skipped/failed counts and each CRE's tick state."""
    rows = db.today_report(today_iso)
    counts: dict[str, int] = {}
    for r in rows:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    printer(f"=== Messenger Report ({today_iso}) ===")
    printer(
        f"sent={counts.get('sent', 0)}  skipped={counts.get('skipped', 0)}  "
        f"failed={counts.get('failed', 0)}  unknown={counts.get('unknown', 0)}  "
        f"dry_run={counts.get('dry_run', 0)}"
    )
    printer("Note: Blue ticks appear only if both sides have read receipts enabled; 'read' can be missing even when seen.")
    for r in rows:
        printer(f"  [{r['ts']}] {r['name']} ({r['store']}) -> {r['status']} | tick={r['tick_state']} | {r['reason']}")
    if export_csv is not None:
        import csv
        export_csv.parent.mkdir(parents=True, exist_ok=True)
        cols = ["id", "ts", "cre_key", "name", "store", "modules", "round_id",
                "status", "reason", "screenshot_path", "tick_state", "tick_checked_at"]
        with export_csv.open("w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(cols)
            for r in rows:
                w.writerow([r[c] for c in cols])
        printer(f"Exported CSV: {export_csv}")
    return 0
