#!/usr/bin/env python3
"""
Batch runner: calls ZAPI-row.py for a range of dates.

Usage:
    python3 ZAPI-sheet.py --days 20              # next 20 days from today
    python3 ZAPI-sheet.py --from 8/1/2026 --to 8/20/2026  # specific range
"""

import argparse
import subprocess
import sys
import time
from datetime import date, datetime, timedelta


ZAPI_ROW = "/opt/clientco-pipeline/bin/ZAPI-row.py"


def parse_date(s: str) -> date:
    """Parse M/D/YYYY to a date object."""
    return datetime.strptime(s, "%m/%d/%Y").date()


def format_date(d: date) -> str:
    """Format date as M/D/YYYY (no zero-padded month/day)."""
    return f"{d.month}/{d.day}/{d.year}"


def date_range(start: date, end: date):
    """Yield dates from start to end inclusive."""
    current = start
    while current <= end:
        yield current
        current += timedelta(days=1)


def run_one(target_date: str) -> bool:
    """Run ZAPI-row.py for a single date. Returns True on success."""
    result = subprocess.run(
        [sys.executable, ZAPI_ROW, "--date", target_date],
    )
    return result.returncode == 0


def main():
    parser = argparse.ArgumentParser(description="Batch ZAPI-row.py runner")
    parser.add_argument(
        "--days",
        type=int,
        default=None,
        help="Number of days from today (inclusive). Default: 1.",
    )
    parser.add_argument(
        "--from",
        type=str,
        dest="from_date",
        default=None,
        help="Start date (M/D/YYYY). Requires --to.",
    )
    parser.add_argument(
        "--to",
        type=str,
        dest="to_date",
        default=None,
        help="End date (M/D/YYYY). Requires --from.",
    )

    args = parser.parse_args()

    # Mutual exclusivity check
    range_mode = args.from_date is not None or args.to_date is not None
    days_mode = args.days is not None

    if range_mode and days_mode:
        print("Error: --days and --from/--to are mutually exclusive.", file=sys.stderr)
        sys.exit(1)

    if bool(args.from_date) != bool(args.to_date):
        print("Error: --from and --to must be used together.", file=sys.stderr)
        sys.exit(1)

    # Determine date list
    if args.from_date and args.to_date:
        start = parse_date(args.from_date)
        end = parse_date(args.to_date)
        if end < start:
            print("Error: --to must be >= --from.", file=sys.stderr)
            sys.exit(1)
        dates = list(date_range(start, end))
    else:
        days = args.days if args.days else 1
        today = date.today()
        dates = [today + timedelta(days=i) for i in range(days)]

    total = len(dates)
    succeeded = 0
    failed = 0

    for i, d in enumerate(dates, start=1):
        date_str = format_date(d)
        print(f"[{i}/{total}] {date_str} ... ", end="", flush=True)
        if run_one(date_str):
            print("done")
            succeeded += 1
        else:
            print("FAILED")
            failed += 1
        time.sleep(5)

    print(f"Done: {succeeded}/{total} succeeded", end="")
    if failed:
        print(f", {failed} failed")
    else:
        print()


if __name__ == "__main__":
    main()
