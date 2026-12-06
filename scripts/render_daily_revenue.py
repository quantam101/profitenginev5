#!/usr/bin/env python3
"""Render the current version of a ProfitEngine report for every delivery channel."""
import argparse
from html import escape
import json
from pathlib import Path

LABELS = {
    "field": "Field cash by payment date",
    "gumroad": "Gumroad gross sales (24h)",
    "stripe": "Stripe gross charges (24h)",
    "email": "Beehiiv revenue",
    "youtube": "YouTube revenue",
}
STATES = {
    "observed": "Observed",
    "partial": "Partial",
    "private": "Not published (private ledger)",
    "not_configured": "Not configured",
    "unavailable": "Unavailable",
    "disabled": "Disabled",
    "not_measured": "Not measured",
}


def money(amount):
    return "—" if amount is None else f"${amount:,.2f}"


def render(report):
    c = report["consolidated"]
    states = c["source_status"]  # Refuse to render old reports with ambiguous totals.
    lines = [
        "# Daily Revenue Report",
        "",
        f"**Field business date (Arizona):** {c['field_business_date']}",
        f"**Run date (UTC):** {report['date']}",
        "",
        f"- Work logged on field business date: {money(c['field_work_logged_today'])}",
        f"- Field cash collected on that payment date: {money(c['field_cash_collected_today'])}",
        f"- Field cash collected month to date: {money(c['field_cash_collected_mtd'])}",
        f"- Field work marked unpaid: {money(c['field_unpaid_total'])}",
    ]
    if states["field"] == "private":
        lines.append("- Field payment totals are withheld from this public report.")
    if c["field_ledger_status"] == "partial":
        lines.append("- Field amounts are partial; some ledger information is incomplete.")
    if c["field_ledger_status"] in {"unavailable", "not_configured"}:
        lines.append("- The field ledger could not be read or was not configured.")
    if c["field_undated_paid_count"]:
        lines.append(
            f"- Marked paid, payment date unknown: {money(c['field_undated_paid_total'])}"
            f" across {c['field_undated_paid_count']} ledger row(s). Excluded from dated totals."
        )
    lines += ["", "| Source | Amount | Status |", "|---|---:|---|"]
    for name, amount in c["revenue_breakdown"].items():
        lines.append(f"| {LABELS[name]} | {money(amount)} | {STATES[states[name]]} |")
    lines += ["", "Gross provider activity is not cash deposited. These figures are not added together.",
              f"**Generated (UTC):** {report['timestamp']}"]
    return "\n".join(lines) + "\n"


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("report", type=Path)
    p.add_argument("--output", type=Path, default=Path("DAILY_REVENUE_REPORT.md"))
    args = p.parse_args()
    args.output.write_text(render(json.loads(args.report.read_text(encoding="utf-8"))), encoding="utf-8")


def email_html(markdown):
    return "<pre>" + escape(markdown) + "</pre>"


if __name__ == "__main__":
    main()
