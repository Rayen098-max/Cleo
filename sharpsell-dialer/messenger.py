#!/usr/bin/env python3
"""Post-call WhatsApp messenger for non-pickup numbers (Problems 4 & 5).

Runs automatically after dialer.py finishes (or standalone via CLI) for numbers
that did not pick up (no_answer / not_connected / failed).
Uses wa_bridge/bridge.js (Baileys for fast WS delivery acks + whatsapp-web.js
Puppeteer for real chat screenshots) with dry-run by default.
"""

from __future__ import annotations

import argparse
import json
import random
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import dialer

PACKAGE_DIR = Path(__file__).resolve().parent
DEFAULT_MESSAGE_FILE = PACKAGE_DIR / "message.txt"
DEFAULT_PROOFS_DIR = PACKAGE_DIR / "message_proofs"
DEFAULT_MESSENGER_STATE = PACKAGE_DIR / "messenger_state.json"
DEFAULT_DAILY_CAP = 150
NON_PICKUP_STATUSES = {
    dialer.STATUS_NO_ANSWER,
    dialer.STATUS_NOT_CONNECTED,
    dialer.STATUS_FAILED,
    dialer.STATUS_HANDOFF_FAILED,
}


def load_message_template(path: Path | None = None) -> str:
    p = path or DEFAULT_MESSAGE_FILE
    if p.exists():
        txt = p.read_text(encoding="utf-8").strip()
        if txt:
            return txt
    return (
        "Hi {name}, this is Rayen from The Sleep Company. "
        "Your SharpSell training module ({module}) is still pending. "
        "Please complete it today. Thank you."
    )


def format_message(person: dialer.Person, template: str) -> str:
    name = person.name.strip() or "there"
    module = person.modules_text or "SharpSell Training"
    return template.replace("{name}", name).replace("{module}", module)


def proof_filename(phone: str, now: datetime | None = None) -> str:
    dt = now or datetime.now()
    # Windows-safe masked number (+91xxxxx1234_20261208_120000.png)
    masked = dialer.mask_phone(phone).replace("*", "x")
    return f"{masked}_{dt.strftime('%Y%m%d_%H%M%S')}.png"


class MessengerState:
    """Tracks daily sent count so daily_cap (default 150) is respected."""

    def __init__(self, path: Path | str = DEFAULT_MESSENGER_STATE, now_fn=None) -> None:
        self.path = Path(path)
        self._now = now_fn or datetime.now
        self.data: dict[str, Any] = {"daily_counts": {}, "history": []}
        if self.path.exists():
            try:
                self.data = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                pass
        self.data.setdefault("daily_counts", {})
        self.data.setdefault("history", [])

    def today_count(self) -> int:
        today = self._now().date().isoformat()
        return int(self.data["daily_counts"].get(today, 0))

    def record(self, phone: str, status: str, tick_state: str = "none", proof_path: str = "") -> None:
        dt = self._now()
        today = dt.date().isoformat()
        if status == "sent":
            self.data["daily_counts"][today] = self.today_count() + 1
        self.data["history"].append({
            "ts": dt.isoformat(timespec="seconds"),
            "phone": dialer.mask_phone(phone),
            "status": status,
            "tick_state": tick_state,
            "proof_path": proof_path,
        })
        self.save()

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2), encoding="utf-8")
        tmp.replace(self.path)


class NodeWABridge:
    """Subprocess JSON-line client for wa_bridge/bridge.js."""

    def __init__(self, engine: str = "auto", node_path: str = "node") -> None:
        self.engine = engine
        self.node_path = node_path
        self._proc: subprocess.Popen | None = None
        self._req_id = 0

    def start(self) -> None:
        bridge_js = PACKAGE_DIR / "wa_bridge" / "bridge.js"
        if not bridge_js.exists():
            raise FileNotFoundError(f"wa_bridge/bridge.js not found at {bridge_js}")
        self._proc = subprocess.Popen(
            [self.node_path, str(bridge_js), "--engine", self.engine],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=sys.stderr,
            text=True,
            encoding="utf-8",
            bufsize=1,
        )

    def _call(self, payload: dict[str, Any], timeout: float = 35.0) -> dict[str, Any]:
        if self._proc is None or self._proc.stdin is None or self._proc.stdout is None:
            raise RuntimeError("NodeWABridge not started")
        self._req_id += 1
        req = {"id": self._req_id, **payload}
        self._proc.stdin.write(json.dumps(req) + "\n")
        self._proc.stdin.flush()

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            line = self._proc.stdout.readline()
            if line:
                return json.loads(line)
            if self._proc.poll() is not None:
                return {"ok": False, "error": "bridge_exited"}
            time.sleep(0.05)
        return {"ok": False, "error": "bridge_timeout"}

    def send(self, phone: str, text: str) -> dict[str, Any]:
        return self._call({"cmd": "send", "phone": phone, "text": text}, timeout=35.0)

    def proof(self, phone: str, message_id: str, out_path: Path) -> dict[str, Any]:
        return self._call(
            {"cmd": "proof", "phone": phone, "message_id": message_id, "out_path": str(out_path)},
            timeout=35.0,
        )

    def close(self) -> None:
        if self._proc is not None:
            try:
                if self._proc.poll() is None and self._proc.stdin:
                    self._proc.stdin.write(json.dumps({"id": 999999, "cmd": "quit"}) + "\n")
                    self._proc.stdin.flush()
                    self._proc.wait(timeout=3.0)
            except Exception:
                pass
            try:
                if self._proc.poll() is None:
                    self._proc.terminate()
                    self._proc.wait(timeout=3.0)
            except Exception:
                pass
            self._proc = None


def _write_excel_message_status(excel_path: str | Path, phone: str, msg_status: str, proof_path: str) -> None:
    try:
        import openpyxl
        p = Path(excel_path)
        if not p.exists():
            return
        wb = openpyxl.load_workbook(str(p))
        ws = wb.active
        hmap = {str(c.value or "").strip().lower(): i for i, c in enumerate(ws[1], start=1) if c.value}
        col_phone = hmap.get("phone number", hmap.get("phone", 3))
        next_col = ws.max_column + 1
        col_ms = hmap.get("message status")
        if col_ms is None:
            col_ms = next_col
            ws.cell(row=1, column=col_ms, value="Message Status")
            next_col += 1
        col_mp = hmap.get("message proof")
        if col_mp is None:
            col_mp = next_col
            ws.cell(row=1, column=col_mp, value="Message Proof")

        target = dialer.phone_digits(phone)
        for r in range(2, ws.max_row + 1):
            val = ws.cell(row=r, column=col_phone).value
            if dialer.phone_digits(str(val or "")) == target:
                ws.cell(row=r, column=col_ms, value=msg_status)
                ws.cell(row=r, column=col_mp, value=proof_path)
                wb.save(str(p))
                break
        wb.close()
    except Exception:
        pass


def run_after_dialer(
    *,
    people: list[dialer.Person],
    store: dialer.StateStore,
    live: bool = False,
    excel_path: str | Path | None = None,
    template_path: Path | None = None,
    proofs_dir: Path | None = None,
    state_path: Path | None = None,
    daily_cap: int = DEFAULT_DAILY_CAP,
    bridge: Any = None,
    sleep: Callable[[float], None] = time.sleep,
    rng: random.Random | None = None,
    now_fn: Callable[[], datetime] = datetime.now,
    printer: Callable[[str], None] = print,
) -> dict[str, int]:
    """Send WhatsApp follow-up messages to non-pickup numbers from the campaign."""
    printer(
        "WARNING: Unofficial WhatsApp automation can get your number banned; "
        "keep volume low and stop at once on any warning."
    )
    rng = rng or random.Random()
    proofs_root = proofs_dir or DEFAULT_PROOFS_DIR
    proofs_root.mkdir(parents=True, exist_ok=True)
    template = load_message_template(template_path)
    mstate = MessengerState(state_path or DEFAULT_MESSENGER_STATE, now_fn=now_fn)

    targets = [p for p in people if store.status(p) in NON_PICKUP_STATUSES]
    if not targets:
        printer("[Messenger] No non-pickup numbers to message.")
        return {"total": 0, "sent": 0, "not_sent": 0, "dry_run": 0}

    counts = {"total": len(targets), "sent": 0, "not_sent": 0, "dry_run": 0}
    if not live:
        for p in targets:
            msg = format_message(p, template)
            masked = dialer.mask_phone(p.phone)
            printer(f"[Messenger DRY-RUN] {masked} ({p.name}): {msg}")
            mstate.record(p.phone, "dry_run")
            counts["dry_run"] += 1
        return counts

    own_bridge = bridge is None
    if own_bridge:
        bridge = NodeWABridge(engine="auto")
        bridge.start()

    unsent: list[dialer.Person] = []
    try:
        for pass_list, is_retry in ((targets, False), (unsent, True)):
            if not pass_list:
                continue
            if is_retry:
                printer(f"[Messenger] Retrying {len(pass_list)} unsent number(s)...")
            for idx, p in enumerate(pass_list):
                if mstate.today_count() >= daily_cap:
                    printer(f"[Messenger] Daily cap ({daily_cap}) reached; stopping.")
                    break
                msg = format_message(p, template)
                masked = dialer.mask_phone(p.phone)
                res = bridge.send(p.phone, msg)
                if res.get("error") == "logged_out" or res.get("warning"):
                    printer(f"[Messenger] STOPPED: WhatsApp warning/logout ({res.get('warning') or res.get('error')})")
                    break

                proof_file = proofs_root / proof_filename(p.phone, now_fn())
                if res.get("ok"):
                    proof_res = bridge.proof(p.phone, str(res.get("message_id") or ""), proof_file)
                    tick = str(proof_res.get("tick_state") or res.get("tick_state") or "sent")
                    saved_ss = str(proof_res.get("screenshot_path") or proof_file)
                    if tick in ("sent", "delivered", "read"):
                        counts["sent"] += 1
                        mstate.record(p.phone, "sent", tick_state=tick, proof_path=saved_ss)
                        if excel_path:
                            _write_excel_message_status(excel_path, p.phone, "sent", saved_ss)
                        printer(f"[Messenger] {masked} -> sent (tick={tick}) proof={saved_ss}")
                    else:
                        if not is_retry:
                            unsent.append(p)
                        else:
                            counts["not_sent"] += 1
                            mstate.record(p.phone, "not_sent", tick_state=tick, proof_path=saved_ss)
                            if excel_path:
                                _write_excel_message_status(excel_path, p.phone, "not_sent", saved_ss)
                else:
                    if not is_retry:
                        unsent.append(p)
                    else:
                        counts["not_sent"] += 1
                        mstate.record(p.phone, "not_sent", tick_state="none", proof_path="")
                        if excel_path:
                            _write_excel_message_status(excel_path, p.phone, "not_sent", "")
                        printer(f"[Messenger] {masked} -> not_sent ({res.get('error')})")

                if idx < len(pass_list) - 1:
                    delay = rng.uniform(8.0, 20.0)
                    sleep(delay)
    except KeyboardInterrupt:
        printer("[Messenger] Stopped by Ctrl+C; state saved.")
        mstate.save()
    finally:
        if own_bridge and bridge is not None:
            bridge.close()

    return counts


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Post-call WhatsApp messenger for non-pickup CREs")
    p.add_argument("--list", default=None, help="CSV pending list")
    p.add_argument("--excel", default=None, help="Excel workbook")
    p.add_argument("--state", default=dialer.DEFAULT_STATE, help="dialer_state.json")
    p.add_argument("--live", action="store_true", help="actually send via wa_bridge (default: dry-run)")
    p.add_argument("--dry-run", action="store_true", help="preview only (default)")
    p.add_argument("--allowlist", default=None, help="required with --live unless --allow-all")
    p.add_argument("--allow-all", action="store_true")
    p.add_argument("--daily-cap", type=int, default=DEFAULT_DAILY_CAP)
    args = p.parse_args(argv)

    live = bool(args.live and not args.dry_run)
    if args.excel:
        from excel_tracker import load_pending_from_excel
        rows, _ = load_pending_from_excel(args.excel)
        people = [
            dialer.Person(
                name=r["name"], phone=r["phone"], store=r["store"],
                pending_modules=tuple(m.strip() for m in r["pending_modules"].split(";") if m.strip()),
            )
            for r in rows
        ]
    elif args.list:
        people = dialer.load_pending_list(args.list)
    else:
        print("error: provide --list CSV or --excel XLSX")
        return 1

    if live and not args.allow_all:
        if not args.allowlist:
            print("REFUSED: --live requires --allowlist or --allow-all")
            return 1
        allowed = dialer.load_allowlist(args.allowlist)
        bad = [x.phone for x in people if x.phone not in allowed]
        if bad:
            print(f"REFUSED: {len(bad)} number(s) not in allowlist")
            return 1

    state_path = args.state if live else dialer._dryrun_path(args.state)
    store = dialer.StateStore(state_path)
    run_after_dialer(
        people=people,
        store=store,
        live=live,
        excel_path=args.excel if live else None,
        daily_cap=args.daily_cap,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
