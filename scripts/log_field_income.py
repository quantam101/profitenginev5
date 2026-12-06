#!/usr/bin/env python3
"""Append one completed field-service job to the field income ledger.

The daily revenue tracker reads this ledger (data/field_income.csv) so
Field Nation, WorkMarket and direct-client income shows up in the
daily revenue report.

Examples:
  python3 scripts/log_field_income.py --platform "Field Nation" \
      --client "Retail Tech" --wo 20162091 --amount 130 \
      --desc "Holiday register install, Chandler"
  python3 scripts/log_field_income.py --date 2026-10-21 --platform Direct \
      --client "Acme Clinics" --amount 2000 --status paid --paid-date 2026-10-22 --desc "October retainer"
  python3 scripts/log_field_income.py --mark-paid 20162091 --paid-date 2026-10-26

Keep ledgers with payment dates out of public Git repositories. --push
is only for a legacy ledger with no payment dates; generate cash reports
from a private ledger.
"""

import argparse
import csv
import os
import subprocess
import sys
import tempfile
from datetime import date as calendar_date, datetime
from math import isfinite
from zoneinfo import ZoneInfo

COLUMNS = ["date", "platform", "client", "work_order", "description", "amount_usd", "status", "paid_date"]
STATUSES = ["completed", "approved", "paid", "cancelled"]
DEFAULT_FILE = os.getenv("FIELD_INCOME_FILE", "data/field_income.csv")


def today_phoenix() -> str:
    return datetime.now(ZoneInfo("America/Phoenix")).strftime("%Y-%m-%d")


def ensure_ledger(path: str) -> None:
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow(COLUMNS)


def read_rows(path: str):
    ensure_ledger(path)
    with open(path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        header = list(reader.fieldnames or COLUMNS)
        rows = list(reader)
    return header, rows


def append_row(path: str, row: dict) -> None:
    header, rows = read_rows(path)
    if "paid_date" not in header:
        header.append("paid_date")
        write_rows(path, header, [*rows, row])
        return
    with open(path, "a", newline="", encoding="utf-8") as f:
        csv.DictWriter(f, fieldnames=header, extrasaction="ignore", restval="").writerow(row)


def mark_paid(path: str, work_order: str | None, paid_date: str, *, row_number: int | None = None) -> int:
    """Record evidenced payment date; don't overwrite a dated or cancelled row."""
    header, rows = read_rows(path)
    changed = 0
    for index, row in enumerate(rows, start=1):
        row_work_order = (row.get("work_order") or "").strip()
        if row_number is not None:
            if index != row_number or row_work_order:
                continue
        elif not work_order or row_work_order != work_order:
            continue
        status = (row.get("status") or "").strip().lower()
        if status not in {"completed", "approved", "paid"} or row.get("paid_date"):
            continue
        row["status"] = "paid"
        row["paid_date"] = paid_date
        changed += 1
    if changed:
        if "paid_date" not in header:
            header.append("paid_date")
        write_rows(path, header, rows)
    return changed


def write_rows(path: str, header: list, rows: list) -> None:
    """Rewrite the ledger atomically while retaining all other columns."""
    directory = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(prefix=".field_income.", suffix=".csv", dir=directory)
    try:
        with os.fdopen(fd, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=header, restval="")
            writer.writeheader()
            writer.writerows(rows)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def contains_payment_dates(path: str) -> bool:
    if not os.path.exists(path):
        return False
    with open(path, newline="", encoding="utf-8") as f:
        return any((r.get("paid_date") or "").strip() for r in csv.DictReader(f))


def push_ledger(path: str, message: str) -> bool:
    """Commit and push only a legacy ledger without payment dates."""
    if contains_payment_dates(path):
        print("Refusing to push a ledger containing private payment dates.", file=sys.stderr)
        return False
    directory = os.path.dirname(os.path.abspath(path)) or "."

    def git(*args):
        return subprocess.run(["git", *args], cwd=directory, capture_output=True, text=True)

    steps = [
        ("add", git("add", os.path.abspath(path))),
    ]
    if steps[-1][1].returncode == 0:
        steps.append(("commit", git("commit", "--only", os.path.abspath(path), "-m", message)))
    if steps[-1][1].returncode == 0:
        steps.append(("push", git("push")))
    name, result = steps[-1]
    if result.returncode != 0:
        print(f"git {name} failed: {(result.stderr or result.stdout).strip()}", file=sys.stderr)
        return False
    print("Ledger committed and pushed; the next scheduled report will include it.")
    return True


def sync_reminder(path: str) -> None:
    if contains_payment_dates(path):
        print("Saved locally. Keep this payment-dated ledger out of Git.")
    else:
        print(f"Saved locally: {path}. Use --push only for an approved public-safe ledger.")


def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--file", default=DEFAULT_FILE, help="ledger path (default: %(default)s)")
    select = p.add_mutually_exclusive_group()
    select.add_argument("--mark-paid", metavar="WORK_ORDER", help="record a payment by work order")
    select.add_argument("--mark-paid-row", type=int, metavar="N",
                        help="select one legacy row without a work order; data rows start at 1")
    p.add_argument("--paid-date", help="actual payment date YYYY-MM-DD (required with paid/--mark-paid)")
    p.add_argument("--date", default=None, help="work date YYYY-MM-DD (default: today, Arizona time)")
    p.add_argument("--platform", help='e.g. "Field Nation", "WorkMarket", "Direct"')
    p.add_argument("--client", help='e.g. "Retail Tech"')
    p.add_argument("--wo", "--work-order", dest="work_order", default="", help="work order or invoice number")
    p.add_argument("--amount", type=float, help="amount earned in USD")
    p.add_argument("--desc", default="", help="short description of the job")
    p.add_argument("--status", default="completed", choices=STATUSES)
    p.add_argument("--push", action="store_true", help="commit and push the ledger after the change")
    return p.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)

    if args.mark_paid is not None:
        args.mark_paid = args.mark_paid.strip()
        if not args.mark_paid:
            print("Use --mark-paid-row for a legacy row without a work order.", file=sys.stderr)
            return 2
    if args.mark_paid_row is not None and args.mark_paid_row < 1:
        print("--mark-paid-row must be at least 1.", file=sys.stderr)
        return 2
    marking = args.mark_paid is not None or args.mark_paid_row is not None
    is_paid = marking or args.status == "paid"
    if is_paid != bool(args.paid_date):
        print("--paid-date is required with paid/--mark-paid and only valid for payments", file=sys.stderr)
        return 2
    if args.paid_date:
        try:
            if calendar_date.fromisoformat(args.paid_date).isoformat() != args.paid_date or args.paid_date > today_phoenix():
                raise ValueError
        except ValueError:
            print("--paid-date must be an actual date (YYYY-MM-DD), not in the future", file=sys.stderr)
            return 2

    if args.push and (is_paid or contains_payment_dates(args.file)):
        print("Refusing --push for a ledger with private payment dates.", file=sys.stderr)
        return 2
    if marking:
        n = mark_paid(args.file, args.mark_paid, args.paid_date, row_number=args.mark_paid_row)
        print(f"Marked {n} selected row(s) paid")
        if not n:
            return 1
        sync_reminder(args.file)
        return 0

    missing = [name for name in ("platform", "client", "amount") if getattr(args, name) in (None, "")]
    if missing:
        print(f"Missing required option(s): {', '.join('--' + m for m in missing)}", file=sys.stderr)
        return 2
    if not isfinite(args.amount) or args.amount <= 0:
        print("--amount must be greater than 0", file=sys.stderr)
        return 2

    date = args.date or today_phoenix()
    try:
        date = datetime.strptime(date, "%Y-%m-%d").date().isoformat()
    except ValueError:
        print("--date must be YYYY-MM-DD", file=sys.stderr)
        return 2

    row = {
        "date": date,
        "platform": args.platform.strip(),
        "client": args.client.strip(),
        "work_order": str(args.work_order).strip(),
        "description": args.desc.strip(),
        "amount_usd": f"{args.amount:.2f}",
        "status": args.status,
        "paid_date": args.paid_date or "",
    }
    append_row(args.file, row)
    print(f"Logged ${row['amount_usd']} from {row['client']} ({row['platform']}) on {date} to {args.file}")
    if args.push:
        message = f"field income: {row['client']} {row['work_order'] or ''} ${row['amount_usd']} on {date}".replace("  ", " ")
        return 0 if push_ledger(args.file, message) else 3
    sync_reminder(args.file)
    return 0


if __name__ == "__main__":
    sys.exit(main())
