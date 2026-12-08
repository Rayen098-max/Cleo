#!/usr/bin/env python3
"""One entry point for a full laptop-only round.

  1. start the Baileys bridge and wait until it is ready,
  2. run the dialer (which verifies after every round and keeps going until
     every number has a final outcome),
  3. update the Excel sheet (the dialer does this after each call),
  4. run the messenger for people who did not pick up / decline / acknowledge,
     without any pasted commands.

All of it runs on the laptop: WhatsApp Desktop for calls, Baileys for messages.

Examples:
  python orchestrator.py run --excel "C:\\path\\Store_Training_Tracker.xlsx" --live --allow-all
  python orchestrator.py run --excel "C:\\path\\sheet.xlsx" --dry-run
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import dialer
import messenger


def _load_people(excel: str | None, csv_path: str | None) -> list[dialer.Person]:
    if excel:
        from excel_tracker import load_pending_from_excel
        rows, _ = load_pending_from_excel(excel)
        return [
            dialer.Person(
                name=r["name"], phone=r["phone"], store=r["store"],
                pending_modules=tuple(m.strip() for m in r["pending_modules"].split(";") if m.strip()),
            )
            for r in rows
        ]
    if csv_path:
        return dialer.load_pending_list(csv_path)
    return []


def main(argv: list[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    if raw and raw[0] == "run":
        raw = raw[1:]

    own = argparse.ArgumentParser(add_help=False)
    own.add_argument("--skip-messenger", action="store_true")
    own.add_argument("--bridge-ready-timeout", type=float, default=60.0)
    opts, dial_args = own.parse_known_args(raw)
    # The dialer is dry-run unless --live; it has no --dry-run flag of its own.
    dial_args = [a for a in dial_args if a != "--dry-run"]

    meta = argparse.ArgumentParser(add_help=False)
    meta.add_argument("--excel", default=None)
    meta.add_argument("--list", default=None)
    meta.add_argument("--state", default=dialer.DEFAULT_STATE)
    mopts, _ = meta.parse_known_args(dial_args)

    live = "--live" in dial_args
    bridge = None
    if live:
        bridge = messenger.NodeWABridge(engine="auto")
        print("[run_all] starting the Baileys bridge...")
        try:
            bridge.start()
        except FileNotFoundError as exc:
            print(f"[run_all] bridge unavailable: {exc}")
            return 1
        if bridge.wait_ready(opts.bridge_ready_timeout):
            print("[run_all] bridge ready")
        else:
            print("[run_all] bridge not ready yet - if this is the first run, scan "
                  "the QR code once; each send waits up to 60s for it")

    try:
        print("[run_all] 1/2 dialing (verification loop until every number is final)")
        rc = dialer.main(["run", *dial_args, "--no-messenger"])
        if rc != 0:
            print(f"[run_all] dialer exited with {rc}; not messaging.")
            return rc
        if opts.skip_messenger:
            print("[run_all] messenger skipped by --skip-messenger")
            return 0

        print("[run_all] 2/2 messaging the people who did not pick up")
        people = _load_people(mopts.excel, mopts.list)
        state_path = mopts.state if live else dialer._dryrun_path(mopts.state)
        store = dialer.StateStore(state_path)
        messenger.run_after_dialer(
            people=people,
            store=store,
            live=live,
            excel_path=mopts.excel if live else None,
        )
        return 0
    except KeyboardInterrupt:
        print("[run_all] stopped by Ctrl+C")
        return 2
    finally:
        if bridge is not None:
            bridge.close()


if __name__ == "__main__":
    sys.exit(main())
