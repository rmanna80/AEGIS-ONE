#!/usr/bin/env python3
"""Cross-check an AEGIS flight recording against PX4's own flight log(s) (ULog).

  # newest AEGIS session against the simulator's logs from the same time:
  .venv/bin/python scripts/ulog_check.py
  # a given session, saving the report next to it:
  .venv/bin/python scripts/ulog_check.py --session data/generated/sessions/20261220T232807 --save
  # an explicit pair:
  .venv/bin/python scripts/ulog_check.py --recording flight.jsonl --ulog 04_27_55.ulg

PX4 SITL writes its logs under $PX4_DIR/build/px4_sitl_default/rootfs/log/<date>/, one per
arming (a log starts when the vehicle arms). On real hardware they are on the SD card
(/fs/microsd/log); copy them off and pass --log-dir or --ulog.

Exit code: 0 if every check that could be made agreed, 1 if any disagreed, 2 if nothing
could be compared.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "backend"))

from aegis.replay.ulog_check import cross_check, find_logs, to_text  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--session", type=Path, help="AEGIS session folder (default: newest)")
    parser.add_argument("--recording", type=Path, help="a flight.jsonl (instead of --session)")
    parser.add_argument("--ulog", type=Path, action="append", help="PX4 log; repeatable")
    default_logs = Path(os.environ.get("PX4_DIR", Path.home() / "PX4-Autopilot"))
    parser.add_argument(
        "--log-dir",
        type=Path,
        default=default_logs / "build/px4_sitl_default/rootfs/log",
        help="where to look for logs from the same time (default: the SITL log folder)",
    )
    parser.add_argument("--save", action="store_true", help="write ulog_check.json beside it")
    args = parser.parse_args()

    if args.recording is not None:
        recording = args.recording
    else:
        session = args.session
        if session is None:
            sessions = sorted((REPO / "data/generated/sessions").glob("*/flight.jsonl"))
            if not sessions:
                print("No AEGIS sessions under data/generated/sessions.", file=sys.stderr)
                return 2
            session = sessions[-1].parent
        recording = session / "flight.jsonl"
    logs = args.ulog or find_logs(recording, args.log_dir)
    if not logs:
        print(
            f"No PX4 log overlaps {recording} in time (looked in {args.log_dir}).",
            file=sys.stderr,
        )
        return 2

    reports = []
    for log in logs:
        report = cross_check(recording, log)
        reports.append(report)
        print(to_text(report))
        print()
    if args.save:
        out = recording.parent / "ulog_check.json"
        out.write_text(json.dumps(reports, indent=2))
        print(f"Saved {out}")

    statuses = [
        part.get("status")
        for report in reports
        for part in (report.get("positions", {}), report.get("events", {}))
    ]
    if any(s == "DISAGREE" for s in statuses):
        return 1
    return 0 if any(s == "AGREE" for s in statuses) else 2


if __name__ == "__main__":
    raise SystemExit(main())
