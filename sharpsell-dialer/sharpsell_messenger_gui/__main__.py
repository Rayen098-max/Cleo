"""CLI entry point: python -m sharpsell_messenger_gui <command>."""

from __future__ import annotations

import argparse
import sys
from datetime import datetime
from pathlib import Path

from .config import PACKAGE_DIR, load_config
from .db import MessengerDB
from .messenger import print_report, run_calibrate, run_check_ticks, run_round
from .ui_driver import FakeDriver, RealDriver


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m sharpsell_messenger_gui",
        description="Windows-only WhatsApp Desktop GUI reminder sender (dry-run by default).",
    )
    sub = p.add_subparsers(dest="command", required=True)

    cal = sub.add_parser("calibrate", help="calibrate WhatsApp window, shortcuts, and tick icons")
    cal.add_argument("--calibrate-ticks", action="store_true", help="capture single/double grey/blue tick crops")
    cal.add_argument("--driver", choices=["real", "fake"], default="real")

    st = sub.add_parser("start", help="run one reminder round (dry-run unless --live)")
    st.add_argument("--input", required=True, help="path to Excel (.xlsx) or CSV pending list")
    st.add_argument("--state", default="dialer_state.json", help="optional dialer_state.json for call outcomes")
    st.add_argument("--live", action="store_true", help="actually press Enter to send (requires typing SEND)")
    st.add_argument("--max", type=int, default=None, dest="max_per_round", help="max CREs this round (default 25)")
    st.add_argument("--driver", choices=["real", "fake"], default="real", help="GUI driver (default: real)")
    st.add_argument("--work-dir", type=Path, default=PACKAGE_DIR, help="base directory for messenger.db and logs/")

    ct = sub.add_parser("check-ticks", help="best-effort tick check for today's sent messages")
    ct.add_argument("--driver", choices=["real", "fake"], default="real")
    ct.add_argument("--work-dir", type=Path, default=PACKAGE_DIR)

    rp = sub.add_parser("report", help="show today's sent/skipped/failed counts and tick states")
    rp.add_argument("--csv", type=Path, default=None, help="optional path to export today's report CSV")
    rp.add_argument("--work-dir", type=Path, default=PACKAGE_DIR)

    sk = sub.add_parser("skip", help="manage opt-outs in skip_list")
    sk_sub = sk.add_subparsers(dest="skip_cmd", required=True)
    sk_add = sk_sub.add_parser("add", help="add a CRE name/phone to skip_list")
    sk_add.add_argument("name")
    sk_add.add_argument("--reason", default="manual opt-out")
    sk_add.add_argument("--work-dir", type=Path, default=PACKAGE_DIR)
    sk_list = sk_sub.add_parser("list", help="list opt-outs in skip_list")
    sk_list.add_argument("--work-dir", type=Path, default=PACKAGE_DIR)

    return p


def _make_driver(name: str):
    return FakeDriver() if name == "fake" else RealDriver()


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    config = load_config()
    work_dir = getattr(args, "work_dir", PACKAGE_DIR)
    db_path = work_dir / config.get("paths", {}).get("db_file", "messenger.db")
    db = MessengerDB(db_path)

    try:
        if args.command == "calibrate":
            return run_calibrate(config, _make_driver(args.driver), calibrate_ticks=args.calibrate_ticks, base_dir=work_dir)
        if args.command == "start":
            return run_round(
                source_path=args.input,
                config=config,
                db=db,
                driver=_make_driver(args.driver),
                live=args.live,
                max_per_round=args.max_per_round,
                state_path=args.state,
                base_dir=work_dir,
            )
        if args.command == "check-ticks":
            return run_check_ticks(config=config, db=db, driver=_make_driver(args.driver), base_dir=work_dir)
        if args.command == "report":
            return print_report(db, datetime.now().date().isoformat(), export_csv=args.csv)
        if args.command == "skip":
            if args.skip_cmd == "add":
                db.add_skip(args.name, reason=args.reason)
                print(f"Added to skip_list: {args.name}")
                return 0
            if args.skip_cmd == "list":
                for row in db.list_skips():
                    print(f"{row['cre_key']}  |  {row['reason']}  |  {row['added_at']}")
                return 0
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
