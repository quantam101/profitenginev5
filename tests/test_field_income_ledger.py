"""Field income ledger: tracker reads it, logger writes it, non-errors stay out of errors."""

import csv
import importlib.util
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _ledger(tmp_path, rows, dated=False):
    path = tmp_path / "field_income.csv"
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["date", "platform", "client", "work_order", "description", "amount_usd", "status"] + (["paid_date"] if dated else []))
        w.writerows(rows)
    return path


def _tracker(monkeypatch, path, today="2026-10-21"):
    monkeypatch.setenv("FIELD_INCOME_FILE", str(path))
    mod = _load("daily_revenue_tracker_under_test", "scripts/daily_revenue_tracker.py")
    t = mod.RevenueTracker()
    t.business_date = today
    return t


def test_field_income_totals(tmp_path, monkeypatch):
    path = _ledger(tmp_path, [
        ["2026-10-21", "Field Nation", "Retail Tech", "20162091", "register install", "130.00", "completed"],
        ["2026-10-21", "Direct", "Acme Clinics", "INV-1", "retainer", "2000", "paid"],
        ["2026-10-05", "Field Nation", "ITI", "19999999", "TV swap", "$1,050.50", "approved"],
        ["2026-09-30", "WorkMarket", "Velocity", "WM-1", "printer", "240", "paid"],
        ["2026-10-20", "Field Nation", "ITI", "X", "cancelled job", "500", "cancelled"],
    ])
    t = _tracker(monkeypatch, path)
    field = t.fetch_field_income()
    assert field["last_24h"]["revenue"] == 2130.0
    assert field["total_revenue"] == 2130.0
    assert field["month_to_date"] == 3180.5
    assert field["year_to_date"] == 3420.5
    assert field["jobs_month_to_date"] == 3
    assert field["unpaid_total"] == 1180.5
    assert field["by_platform_mtd"] == {"Field Nation": 1180.5, "Direct": 2000.0}
    assert field["ledger_rows"] == 4
    assert t.errors == []


def test_bad_rows_are_reported_not_counted(tmp_path, monkeypatch):
    path = _ledger(tmp_path, [
        ["2026-10-21", "Field Nation", "Retail Tech", "1", "ok", "100", "completed"],
        ["21/10/2026", "Field Nation", "Retail Tech", "2", "bad date", "100", "completed"],
        ["2026-10-21", "Field Nation", "Retail Tech", "3", "bad amount", "lots", "completed"],
    ])
    t = _tracker(monkeypatch, path)
    field = t.fetch_field_income()
    assert field["last_24h"]["revenue"] == 100.0
    assert len(t.errors) == 2


def test_missing_ledger_is_not_an_error(tmp_path, monkeypatch):
    t = _tracker(monkeypatch, tmp_path / "nope.csv")
    assert t.fetch_field_income() == {}
    assert t.errors == []
    assert any("not found" in s for s in t.skipped)


def test_unconfigured_sources_are_skipped_not_errors(tmp_path, monkeypatch):
    for var in ["GUMROAD_ACCESS_TOKEN", "GUMROAD_API_KEY", "STRIPE_SECRET_KEY", "BEEHIIV_API_KEY",
                "EMAIL_PLATFORM_API_KEY", "BEEHIIV_PUBLICATION_ID", "REVENUE_TRACK_YOUTUBE"]:
        monkeypatch.delenv(var, raising=False)
    path = _ledger(tmp_path, [["2026-10-21", "Field Nation", "Retail Tech", "1", "", "130", "completed"]])
    t = _tracker(monkeypatch, path)
    data = t.aggregate_all_metrics()
    assert "errors" not in data
    assert "youtube" not in data["metrics"]
    assert "affiliates" not in data["metrics"] and "trading" not in data["metrics"]
    c = data["consolidated"]
    assert c["field_work_logged_today"] == 130.0
    assert c["revenue_breakdown"]["field"] == 0
    assert c["revenue_breakdown"]["stripe"] is None
    assert c["source_status"]["stripe"] == "not_configured"
    assert "total_revenue_24h" not in c
    assert len(data["not_configured"]) >= 3


def test_logger_appends_and_marks_paid(tmp_path):
    log = _load("log_field_income_under_test", "scripts/log_field_income.py")
    path = tmp_path / "ledger" / "field_income.csv"
    assert log.main(["--file", str(path), "--date", "2026-10-21", "--platform", "Field Nation",
                     "--client", "Retail Tech", "--wo", "20162091", "--amount", "130",
                     "--desc", "register install"]) == 0
    rows = list(csv.DictReader(open(path, encoding="utf-8")))
    assert rows == [{"date": "2026-10-21", "platform": "Field Nation", "client": "Retail Tech",
                     "work_order": "20162091", "description": "register install",
                     "amount_usd": "130.00", "status": "completed", "paid_date": ""}]
    assert log.main(["--file", str(path), "--mark-paid", "20162091", "--paid-date", "2026-10-23"]) == 0
    assert list(csv.DictReader(open(path, encoding="utf-8")))[0]["status"] == "paid"
    assert log.main(["--file", str(path), "--mark-paid", "nope", "--paid-date", "2026-10-23"]) == 1


def test_logger_rejects_bad_input(tmp_path):
    log = _load("log_field_income_under_test2", "scripts/log_field_income.py")
    path = tmp_path / "f.csv"
    assert log.main(["--file", str(path), "--platform", "FN", "--client", "X"]) == 2
    assert log.main(["--file", str(path), "--platform", "FN", "--client", "X", "--amount", "0"]) == 2
    assert log.main(["--file", str(path), "--platform", "FN", "--client", "X", "--amount", "5",
                     "--date", "10/21/2026"]) == 2
    assert not path.exists() or len(list(csv.reader(open(path)))) <= 1


def test_field_income_uses_arizona_business_day(tmp_path, monkeypatch):
    """At the 06:55 UTC run (23:55 Arizona), the day's Arizona jobs still count."""
    from datetime import datetime, timezone
    path = _ledger(tmp_path, [["2026-10-20", "Field Nation", "Retail Tech", "1", "", "130", "completed"]])
    monkeypatch.setenv("FIELD_INCOME_FILE", str(path))
    mod = _load("daily_revenue_tracker_tz", "scripts/daily_revenue_tracker.py")
    run_at = datetime(2026, 10, 21, 6, 55, tzinfo=timezone.utc)
    assert run_at.astimezone(mod.BUSINESS_TZ).strftime("%Y-%m-%d") == "2026-10-20"
    t = mod.RevenueTracker()
    t.business_date = run_at.astimezone(mod.BUSINESS_TZ).strftime("%Y-%m-%d")
    field = t.fetch_field_income()
    assert field["last_24h"]["revenue"] == 130.0
    assert field["business_date"] == "2026-10-20"


def test_mark_paid_keeps_extra_columns(tmp_path):
    log = _load("log_field_income_extra", "scripts/log_field_income.py")
    path = tmp_path / "field_income.csv"
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["date", "platform", "client", "work_order", "description", "amount_usd", "status", "invoice_url"])
        w.writerow(["2026-10-20", "Direct", "Acme", "INV-1", "retainer", "2000", "completed", "https://inv/1"])
        w.writerow(["2026-10-20", "Field Nation", "ITI", "2", "swap", "150", "completed", "https://inv/2"])
    assert log.main(["--file", str(path), "--mark-paid", "INV-1", "--paid-date", "2026-10-23"]) == 0
    rows = list(csv.DictReader(open(path, encoding="utf-8")))
    assert len(rows) == 2
    assert rows[0]["status"] == "paid" and rows[0]["invoice_url"] == "https://inv/1"
    assert rows[0]["paid_date"] == "2026-10-23"
    assert rows[1]["status"] == "completed" and rows[1]["invoice_url"] == "https://inv/2"
    # appending to a ledger with extra columns keeps the header intact
    assert log.main(["--file", str(path), "--platform", "FN", "--client", "X", "--amount", "50",
                     "--date", "2026-10-21"]) == 0
    rows = list(csv.DictReader(open(path, encoding="utf-8")))
    assert len(rows) == 3 and rows[2]["invoice_url"] == ""
    assert not [p for p in os.listdir(tmp_path) if p.startswith(".field_income.")]


def test_logger_reminds_to_sync_without_push(tmp_path, capsys):
    log = _load("log_field_income_remind", "scripts/log_field_income.py")
    path = tmp_path / "f.csv"
    assert log.main(["--file", str(path), "--platform", "FN", "--client", "X", "--amount", "5",
                     "--date", "2026-10-21"]) == 0
    assert "--push" in capsys.readouterr().out


def test_logger_push_commits_and_pushes_only_the_ledger(tmp_path):
    log = _load("log_field_income_push", "scripts/log_field_income.py")
    remote = tmp_path / "remote.git"
    work = tmp_path / "work"

    def git(*a, cwd=work):
        return subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True, text=True)

    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    subprocess.run(["git", "clone", "-q", str(remote), str(work)], check=True, capture_output=True)
    git("config", "user.email", "test@alreadyherellc.com")
    git("config", "user.name", "test")
    (work / "data").mkdir()
    ledger = work / "data" / "field_income.csv"
    ledger.write_text("date,platform,client,work_order,description,amount_usd,status\n", encoding="utf-8")
    (work / "other.txt").write_text("base\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-q", "-m", "base")
    git("push", "-q", "origin", "HEAD")
    (work / "other.txt").write_text("unrelated local edit\n", encoding="utf-8")
    git("add", "other.txt")
    assert log.main(["--file", str(ledger), "--platform", "Field Nation", "--client", "Retail Tech",
                     "--wo", "20162091", "--amount", "130", "--date", "2026-10-21", "--push"]) == 0
    pushed = subprocess.run(["git", "--git-dir", str(remote), "show", "HEAD:data/field_income.csv"],
                            check=True, capture_output=True, text=True).stdout
    assert "20162091" in pushed
    files = subprocess.run(["git", "--git-dir", str(remote), "show", "--name-only", "--format=", "HEAD"],
                           check=True, capture_output=True, text=True).stdout.split()
    assert files == ["data/field_income.csv"]


def test_field_collection_date_is_not_job_date(tmp_path, monkeypatch):
    rows = [
        ["2026-10-21", "Test", "Mock", "A", "", "650", "approved", ""],
        ["2026-10-21", "Test", "Mock", "B", "", "150", "paid", "2026-10-22"],
        ["2026-10-20", "Test", "Mock", "C", "", "99", "paid", "2026-10-21"],
        ["2026-10-19", "Test", "Mock", "D", "", "35", "paid", ""],
        ["2026-10-21", "Test", "Mock", "E", "", "25", "void", ""],
    ]
    t = _tracker(monkeypatch, _ledger(tmp_path, rows, dated=True))
    t.collect("field", t.fetch_field_income)
    c = t.calculate_consolidated_metrics()
    assert c["field_work_logged_today"] == 800
    assert c["field_cash_collected_today"] == 99
    assert c["field_undated_paid_total"] == 35
    assert c["field_unpaid_total"] == 650
    assert c["source_status"]["field"] == "partial"


def test_stripe_off_never_calls_api_and_zero_is_distinct(tmp_path, monkeypatch):
    monkeypatch.setenv("REVENUE_TRACK_STRIPE", "0")
    monkeypatch.setenv("STRIPE_SECRET_KEY", "test-only")
    monkeypatch.setattr("requests.get", lambda *a, **k: (_ for _ in ()).throw(AssertionError("unexpected request")))
    t = _tracker(monkeypatch, _ledger(tmp_path, []))
    assert t.fetch_stripe_payments() == {}
    from types import SimpleNamespace
    monkeypatch.setenv("REVENUE_TRACK_STRIPE", "1")
    t = _tracker(monkeypatch, _ledger(tmp_path, []))
    monkeypatch.setattr("requests.get", lambda *a, **k: SimpleNamespace(status_code=200, json=lambda: {"data": []}))
    t.collect("stripe", t.fetch_stripe_payments)
    c = t.calculate_consolidated_metrics()
    assert c["source_status"]["stripe"] == "observed"
    assert c["revenue_breakdown"]["stripe"] == 0


def test_mark_paid_requires_verified_date_and_preserves_existing(tmp_path):
    log = _load("log_field_income_dated", "scripts/log_field_income.py")
    path = _ledger(tmp_path, [["2026-10-20", "Test", "Mock", "C", "", "99", "paid", ""],
                              ["2026-10-20", "Test", "Mock", "D", "", "88", "cancelled", ""]], dated=True)
    base = ["--file", str(path), "--mark-paid"]
    assert log.main([*base, "C"]) == 2
    assert log.main([*base, "C", "--paid-date", "2026-10-21"]) == 0
    assert log.main([*base, "C", "--paid-date", "2026-10-22"]) == 1
    assert log.main([*base, "D", "--paid-date", "2026-10-21"]) == 1
    with path.open() as f:
        rows = list(csv.DictReader(f))
    assert [(r["status"], r["paid_date"]) for r in rows] == [("paid", "2026-10-21"), ("cancelled", "")]


def test_public_report_withholds_payment_figures(tmp_path, monkeypatch):
    monkeypatch.setenv("REVENUE_PUBLIC_RUN", "1")
    t = _tracker(monkeypatch, _ledger(tmp_path, [
        ["2026-10-20", "Test", "Mock", "C", "", "99", "paid", "2026-10-21"]
    ], dated=True))
    t.collect("field", t.fetch_field_income)
    t.data["consolidated"] = t.calculate_consolidated_metrics()
    assert t.data["consolidated"]["field_cash_collected_today"] == 99
    out = t.report_for_output()
    assert out["consolidated"]["field_cash_collected_today"] is None
    assert out["consolidated"]["revenue_breakdown"]["field"] is None
    assert "cash_collected_today" not in out["metrics"]["field"]


def test_legacy_work_date_round_trips(tmp_path, monkeypatch):
    log = _load("log_field_legacy_work_date", "scripts/log_field_income.py")
    p = _ledger(tmp_path, [
        ["2026-10-8", "Mock", "Mock", "A", "", "125", "paid", "2026-10-21"],
    ], dated=True)
    args = ["--file", str(p), "--platform", "Mock", "--client", "Mock", "--amount", "10",
            "--date", "2026-10-9", "--status", "paid", "--paid-date", "2026-10-21"]
    assert log.main(args) == 0
    with p.open() as f:
        assert list(csv.DictReader(f))[-1]["date"] == "2026-10-09"
    t = _tracker(monkeypatch, p)
    assert t.fetch_field_income()["cash_collected_today"] == 135


def test_legacy_blank_order_updates_only_selected_row(tmp_path):
    log = _load("log_field_blank_id", "scripts/log_field_income.py")
    p = _ledger(tmp_path, [["2026-10-20", "Mock", "A", "", "", "125", "paid"],
                           ["2026-10-20", "Mock", "B", "", "", "500", "paid"],
                           ["2026-10-20", "Mock", "C", "C", "", "200", "paid"]])
    args = ["--file", str(p), "--paid-date", "2026-10-21"]
    assert log.main([*args, "--mark-paid", ""]) == 2
    assert log.main([*args, "--mark-paid-row", "3"]) == 1
    assert log.main([*args, "--mark-paid-row", "2"]) == 0
    with p.open() as f:
        assert [r["paid_date"] for r in csv.DictReader(f)] == ["", "2026-10-21", ""]


def test_payment_dated_ledger_never_pushes(tmp_path):
    log = _load("log_field_no_push_private", "scripts/log_field_income.py")
    p = _ledger(tmp_path, [["2026-10-20", "Mock", "A", "A", "", "10", "paid", "2026-10-21"]],
                dated=True)
    before = p.read_bytes()
    args = ["--file", str(p), "--push"]
    assert log.main([*args, "--mark-paid", "A", "--paid-date", "2026-10-22"]) == 2
    assert log.main([*args, "--platform", "Mock", "--client", "Mock", "--amount", "10"]) == 2
    assert not log.push_ledger(str(p), "must not publish")
    assert p.read_bytes() == before


if __name__ == "__main__":
    sys.exit(__import__("pytest").main([__file__, "-q"]))
