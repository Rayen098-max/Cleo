#!/usr/bin/env python3
"""Post-call WhatsApp messenger for non-pickup numbers.

Runs automatically after dialer.py finishes (or standalone via CLI) for numbers
that did not pick up, declined, or never acknowledged.
Uses wa_bridge/bridge.js (Baileys for fast WS delivery acks) with dry-run by
default.

Ban safety (see README): a per-day cap per sending number, randomised wording
from several variants, a random 20-60s gap between people, and an immediate
stop on any block / rate-limit / logout signal.
"""

from __future__ import annotations

import argparse
import json
import queue
import random
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import dialer

PACKAGE_DIR = Path(__file__).resolve().parent
DEFAULT_MESSAGE_FILE = PACKAGE_DIR / "message.txt"
DEFAULT_PROOFS_DIR = PACKAGE_DIR / "message_proofs"
DEFAULT_MESSENGER_STATE = PACKAGE_DIR / "messenger_state.json"
DEFAULT_CONFIG = PACKAGE_DIR / "messenger_config.json"
DEFAULT_DAILY_CAP = 40
DEFAULT_GAP_SECONDS = (20.0, 60.0)
SEND_TIMEOUT = 45.0
READY_TIMEOUT = 60.0

# Statuses that count as acknowledged. Everyone else with pending training
# gets the follow-up message, including people whose call was never placed.
ACKNOWLEDGED_STATUSES = {
    dialer.STATUS_ACKNOWLEDGED,
    dialer.STATUS_HANDED_OFF,
}


def needs_message(status: str) -> bool:
    """True when the CRE did not acknowledge, so a message is due."""
    return status not in ACKNOWLEDGED_STATUSES and status != dialer.STATUS_COMPLETED

BUILTIN_VARIANTS = (
    "Hi {name}, this is Rayen from The Sleep Company. We tried calling you about "
    "your pending SharpSell training ({module}). Please complete it today. Thank you.",
    "Hello {name}, Rayen here from The Sleep Company. Your SharpSell modules "
    "({module}) are still pending from today's follow-up call. Kindly finish them today.",
    "Hi {name}, we could not reach you by phone regarding the pending SharpSell "
    "training ({module}). Please complete those modules today. - Rayen, The Sleep Company",
)

# Any of these means "stop sending for the rest of the day".
_BLOCK_KEYWORDS = (
    "block",
    "rate limit",
    "rate-limit",
    "ratelimit",
    "too many",
    "logged out",
    "logged_out",
    "logged-out",
    "spam",
    "restricted",
    "banned",
)


def load_config(path: Path | None = None) -> dict[str, Any]:
    """Load messenger_config.json (daily cap, gap, wording variants)."""
    cfg: dict[str, Any] = {
        "daily_cap": DEFAULT_DAILY_CAP,
        "gap_seconds": list(DEFAULT_GAP_SECONDS),
        "variants": list(BUILTIN_VARIANTS),
    }
    p = path or DEFAULT_CONFIG
    if p.exists():
        try:
            loaded = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return cfg
        if not isinstance(loaded, dict):
            return cfg
        if isinstance(loaded.get("daily_cap"), int) and loaded["daily_cap"] > 0:
            cfg["daily_cap"] = loaded["daily_cap"]
        gap = loaded.get("gap_seconds")
        if (isinstance(gap, (list, tuple)) and len(gap) == 2
                and all(isinstance(x, (int, float)) for x in gap) and gap[0] <= gap[1]):
            cfg["gap_seconds"] = [float(gap[0]), float(gap[1])]
        variants = loaded.get("variants")
        if isinstance(variants, list) and variants:
            good = [str(v) for v in variants if isinstance(v, str) and v.strip()]
            if good:
                cfg["variants"] = good
    return cfg


def load_message_template(path: Path | None = None) -> str:
    p = path or DEFAULT_MESSAGE_FILE
    if p.exists():
        txt = p.read_text(encoding="utf-8").strip()
        if txt:
            return txt
    return BUILTIN_VARIANTS[0]


def format_message(person: dialer.Person, template: str) -> str:
    name = person.name.strip() or "there"
    module = person.modules_text or "SharpSell Training"
    return template.replace("{name}", name).replace("{module}", module)


def build_variants(template_path: Path | None = None,
                   config: dict[str, Any] | None = None) -> list[str]:
    """message.txt (or the built-in default) plus the configured variants."""
    cfg = config or load_config()
    first = load_message_template(template_path)
    out = [first]
    for v in cfg.get("variants", []):
        if v not in out:
            out.append(v)
    return out


def proof_filename(phone: str, now: datetime | None = None) -> str:
    dt = now or datetime.now()
    # Windows-safe masked number (+91xxxxx1234_20261208_120000.png)
    masked = dialer.mask_phone(phone).replace("*", "x")
    return f"{masked}_{dt.strftime('%Y%m%d_%H%M%S')}.png"


def is_blocking_error(res: dict[str, Any]) -> bool:
    blob = f"{res.get('error', '')} {res.get('warning', '')}".lower()
    return any(k in blob for k in _BLOCK_KEYWORDS)


class MessengerState:
    """Tracks daily sent count so the configured daily cap is respected."""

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

    def halted_today(self) -> str:
        """Reason sending was stopped for the day, if any."""
        today = self._now().date().isoformat()
        return str(self.data.get("halted", {}).get(today, ""))

    def halt(self, reason: str) -> None:
        today = self._now().date().isoformat()
        self.data.setdefault("halted", {})[today] = reason
        self.save()

    def record(self, phone: str, status: str, tick_state: str = "none", proof_path: str = "") -> None:
        dt = self._now()
        today = dt.date().isoformat()
        if status == "sent":
            self.data["daily_counts"][today] = self.today_count() + 1
        self.data["history"].append({
            "ts": dt.isoformat(timespec="seconds"),
            "phone": dialer.mask_phone(phone),
            "key": dialer.phone_digits(phone),
            "status": status,
            "tick_state": tick_state,
            "proof_path": proof_path,
        })
        self.save()

    def messaged_today(self, phone: str) -> bool:
        """True when a message was already sent to this number today."""
        key = dialer.phone_digits(phone)
        today = self._now().date().isoformat()
        for entry in self.data.get("history", []):
            if (str(entry.get("ts", "")).startswith(today)
                    and entry.get("key") == key
                    and entry.get("status") == "sent"):
                return True
        return False

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2), encoding="utf-8")
        tmp.replace(self.path)


class NodeWABridge:
    """Subprocess JSON-line client for wa_bridge/bridge.js.

    Replies are matched by request id, so a late answer to an earlier request
    can never be mistaken for the current one.
    """

    def __init__(self, engine: str = "auto", node_path: str = "node",
                 send_timeout: float = SEND_TIMEOUT,
                 ready_timeout: float = READY_TIMEOUT) -> None:
        self.engine = engine
        self.node_path = node_path
        self.send_timeout = send_timeout
        self.ready_timeout = ready_timeout
        self._proc: subprocess.Popen | None = None
        self._req_id = 0
        self._replies: "queue.Queue[dict[str, Any]]" = queue.Queue()
        self._reader: threading.Thread | None = None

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
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()

    def _read_loop(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        for line in self._proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                self._replies.put(json.loads(line))
            except json.JSONDecodeError:
                continue  # non-protocol output (e.g. a warning) - ignore

    def _call(self, payload: dict[str, Any], timeout: float | None = None) -> dict[str, Any]:
        if self._proc is None or self._proc.stdin is None:
            raise RuntimeError("NodeWABridge not started")
        self._req_id += 1
        req_id = self._req_id
        req = {"id": req_id, **payload}
        try:
            self._proc.stdin.write(json.dumps(req) + "\n")
            self._proc.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            return {"ok": False, "error": f"bridge_unavailable: {exc}"}

        wait_s = self.send_timeout if timeout is None else timeout
        deadline = time.monotonic() + wait_s
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return {"ok": False, "error": "bridge_timeout"}
            if self._proc.poll() is not None and self._replies.empty():
                return {"ok": False, "error": "bridge_exited"}
            try:
                reply = self._replies.get(timeout=min(remaining, 0.5))
            except queue.Empty:
                continue
            if reply.get("id") != req_id:
                continue  # stale reply to an earlier request
            return reply

    def wait_ready(self, timeout: float | None = None) -> bool:
        """Wait until the Baileys socket is open (after a QR scan, 515
        reconnect and all)."""
        wait_s = self.ready_timeout if timeout is None else timeout
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline:
            res = self._call({"cmd": "status"}, timeout=5.0)
            if res.get("baileys_ready"):
                return True
            if res.get("baileys_logged_out"):
                return False
            time.sleep(1.0)
        return False

    def send(self, phone: str, text: str) -> dict[str, Any]:
        return self._call({"cmd": "send", "phone": phone, "text": text})

    def proof(self, phone: str, message_id: str, out_path: Path) -> dict[str, Any]:
        return self._call({
            "cmd": "proof", "phone": phone, "message_id": message_id,
            "out_path": str(out_path),
        })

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
    daily_cap: int | None = None,
    bridge: Any = None,
    sleep: Callable[[float], None] = time.sleep,
    rng: random.Random | None = None,
    now_fn: Callable[[], datetime] = datetime.now,
    printer: Callable[[str], None] = print,
    config: dict[str, Any] | None = None,
    verify_proofs: bool | None = None,
    prover: Any = None,
) -> dict[str, int]:
    """Send WhatsApp follow-up messages to non-pickup numbers from the campaign."""
    printer(
        "WARNING: Unofficial WhatsApp automation can get your number banned. "
        "Use a dedicated number, keep the volume low, and stop at once on any "
        "warning."
    )
    rng = rng or random.Random()
    cfg = config or load_config()
    cap = daily_cap if daily_cap is not None else int(cfg["daily_cap"])
    gap_lo, gap_hi = (float(x) for x in cfg["gap_seconds"])
    variants = build_variants(template_path, cfg)
    proofs_root = proofs_dir or DEFAULT_PROOFS_DIR
    proofs_root.mkdir(parents=True, exist_ok=True)
    mstate = MessengerState(state_path or DEFAULT_MESSENGER_STATE, now_fn=now_fn)

    targets: list[dialer.Person] = []
    seen_keys: set[str] = set()
    for p in people:
        key = dialer.phone_digits(p.phone)
        if not needs_message(store.status(p)):
            continue  # acknowledged or training completed: no message
        if key in seen_keys:
            continue  # same person twice in the list
        if mstate.messaged_today(p.phone):
            continue  # already messaged today: never twice
        seen_keys.add(key)
        targets.append(p)
    if not targets:
        printer("[Messenger] No non-pickup numbers to message.")
        return {"total": 0, "sent": 0, "not_sent": 0, "dry_run": 0, "verified": 0, "missing": 0}

    counts = {"total": len(targets), "sent": 0, "not_sent": 0, "dry_run": 0,
              "verified": 0, "missing": 0}
    if not live:
        for p in targets:
            msg = format_message(p, rng.choice(variants))
            masked = dialer.mask_phone(p.phone)
            printer(f"[Messenger DRY-RUN] {masked} ({p.name}): {msg}")
            mstate.record(p.phone, "dry_run")
            counts["dry_run"] += 1
        return counts

    halted_reason = mstate.halted_today()
    if halted_reason:
        printer(f"[Messenger] Sending already halted today: {halted_reason}")
        return counts

    own_bridge = bridge is None
    if own_bridge:
        bridge = NodeWABridge(engine="auto")
        bridge.start()
        if not bridge.wait_ready():
            printer("[Messenger] Bridge not ready yet; the first send will wait for it.")

    sent: list[tuple[dialer.Person, str]] = []
    unsent: list[dialer.Person] = []
    stopped = False
    try:
        for pass_list, is_retry in ((targets, False), (unsent, True)):
            if not pass_list:
                continue
            if is_retry:
                printer(f"[Messenger] Retrying {len(pass_list)} unsent number(s)...")
            for idx, p in enumerate(pass_list):
                if mstate.messaged_today(p.phone):
                    continue  # never message the same person twice
                if mstate.today_count() >= cap:
                    printer(f"[Messenger] Daily cap ({cap}) reached; stopping. "
                            f"Nothing more will send today.")
                    stopped = True
                    break
                template = rng.choice(variants)
                msg = format_message(p, template)
                masked = dialer.mask_phone(p.phone)
                res = bridge.send(p.phone, msg)
                if is_blocking_error(res):
                    reason = str(res.get("warning") or res.get("error") or "block/rate-limit")
                    printer("!" * 70)
                    printer(f"[Messenger] STOPPED FOR THE DAY: {reason}")
                    printer("[Messenger] WhatsApp sent a block / rate-limit / logout "
                            "signal. Do not send again until you have checked the "
                            "number in WhatsApp.")
                    printer("!" * 70)
                    mstate.halt(reason)
                    stopped = True
                    break

                proof_file = proofs_root / proof_filename(p.phone, now_fn())
                if res.get("ok"):
                    proof_res = bridge.proof(p.phone, str(res.get("message_id") or ""), proof_file)
                    tick = str(proof_res.get("tick_state") or res.get("tick_state") or "sent")
                    saved_ss = str(proof_res.get("screenshot_path") or "")
                    if tick in ("sent", "delivered", "read"):
                        counts["sent"] += 1
                        mstate.record(p.phone, "sent", tick_state=tick, proof_path=saved_ss)
                        sent.append((p, msg))
                        if excel_path:
                            _write_excel_message_status(excel_path, p.phone, "sent", saved_ss)
                        printer(f"[Messenger] {masked} -> sent (tick={tick})")
                    else:
                        # The tick is unknown: the message may have arrived.
                        # Never send a second copy; record it as not confirmed.
                        counts["not_sent"] += 1
                        mstate.record(p.phone, "not_sent", tick_state=tick, proof_path=saved_ss)
                        if excel_path:
                            _write_excel_message_status(excel_path, p.phone, "not_sent", saved_ss)
                        printer(f"[Messenger] {masked} -> not_sent (tick={tick})")
                else:
                    err = res.get("error") or "unknown_error"
                    printer(f"[Messenger] {masked} -> not_sent ({err})")
                    if not is_retry:
                        unsent.append(p)
                    else:
                        counts["not_sent"] += 1
                        mstate.record(p.phone, "not_sent", tick_state="none", proof_path="")
                        if excel_path:
                            _write_excel_message_status(excel_path, p.phone, "not_sent", "")

                if idx < len(pass_list) - 1 and not stopped:
                    # Never shortened for speed: this gap is ban protection.
                    sleep(max(gap_lo, rng.uniform(gap_lo, gap_hi)))
            if stopped:
                break
    except KeyboardInterrupt:
        printer("[Messenger] Stopped by Ctrl+C; state saved.")
        mstate.save()

    # Fix 6: verify from WhatsApp Desktop itself, then re-send only the missing.
    want_verify = bool(live and sent and (verify_proofs if verify_proofs is not None
                                          else excel_path is not None))
    if want_verify:
        try:
            import proof_verifier
            report = proof_verifier.verify_and_resend(
                sent=sent,
                proofs_root=proofs_root,
                bridge=bridge,
                excel_path=excel_path,
                printer=printer,
                now_fn=now_fn,
                sleep=sleep,
                prover=prover,
            )
            counts["verified"] = int(report.get("verified", 0))
            counts["missing"] = int(report.get("missing", 0))
        except Exception as exc:  # noqa: BLE001 - proof must never undo a send
            printer(f"[Messenger] proof verification unavailable: {exc}")

    if own_bridge and bridge is not None:
        bridge.close()

    return counts


def main(argv: list[str] | None = None) -> int:
    cfg = load_config()
    p = argparse.ArgumentParser(description="Post-call WhatsApp messenger for non-pickup CREs")
    p.add_argument("--list", default=None, help="CSV pending list")
    p.add_argument("--excel", default=None, help="Excel workbook")
    p.add_argument("--state", default=dialer.DEFAULT_STATE, help="dialer_state.json")
    p.add_argument("--live", action="store_true", help="actually send via wa_bridge (default: dry-run)")
    p.add_argument("--dry-run", action="store_true", help="preview only (default)")
    p.add_argument("--allowlist", default=None, help="required with --live unless --allow-all")
    p.add_argument("--allow-all", action="store_true")
    p.add_argument("--daily-cap", type=int, default=int(cfg["daily_cap"]),
                   help=f"messages per day (default {cfg['daily_cap']} from messenger_config.json)")
    p.add_argument("--message-file", default=None, help="template with {name} / {module}")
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
        template_path=Path(args.message_file) if args.message_file else None,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
