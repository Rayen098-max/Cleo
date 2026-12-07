#!/usr/bin/env python3
"""Stand-in bridge for tests: pretends to be voice_bridge.py.

Modes:
  ack    -> write 'ready' into --ack-file (simulates a completed playback)
  noack  -> start, do nothing, exit 0 (bridge ran but never confirmed audio)
  fail   -> exit 1 without writing anything

Lets the dialer's ack handling be exercised with fake ack files, without
speaking or touching a phone.
"""

import argparse
import sys
import time


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="fake-bridge")
    p.add_argument("--mode", choices=["ack", "noack", "fail"], default="ack")
    p.add_argument("--ack-file", required=True)
    p.add_argument("--delay", type=float, default=0.0)
    args = p.parse_args(argv)

    if args.mode == "fail":
        print("fake-bridge: simulated start failure", file=sys.stderr)
        return 1
    if args.delay:
        time.sleep(args.delay)
    if args.mode == "noack":
        print("fake-bridge: played nothing, acking nothing")
        return 0
    with open(args.ack_file, "w", encoding="utf-8") as fh:
        fh.write("ready\nfake=1\n")
    print(f"fake-bridge: wrote ready to {args.ack_file}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
