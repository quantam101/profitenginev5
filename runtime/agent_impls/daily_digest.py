"""Daily digest: truthful observations and single-host, no-blind-retry delivery.

The operator must configure DIGEST_LEDGER_PATH on verified durable storage and
DIGEST_SINGLE_WRITER_CONFIRMED=1 only after fencing every other sender.
This local SQLite claim is not a distributed failover lease. Never restore a
stale copy as active or start two independent ledgers. All ambiguous deliveries
require manual reconciliation; the digest deliberately does not automatically retry.
"""
from __future__ import annotations
import base64
import hashlib
import json
import os
import smtplib
import sqlite3
import sys
from contextlib import closing
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from email.mime.text import MIMEText
from email.utils import make_msgid
from pathlib import Path
from typing import Any

TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
STRIPE_KEY = os.getenv("STRIPE_SECRET_KEY", "") or os.getenv("STRIPE_API_KEY", "")
BACKEND_URL = os.getenv("BACKEND_URL", "http://backend:8001").rstrip("/")
CORRECTIONS_PATH = os.getenv("GMAOS_CORRECTIONS_PATH", "/data/corrections.jsonl")
GMAIL_USER = os.getenv("GMAIL_USER", "")
GMAIL_PASSWORD = os.getenv("GMAIL_APP_PASSWORD", "")
ALERT_EMAIL = os.getenv("ALERT_EMAIL", "")
DASHBOARD_URL = os.getenv("APP_PUBLIC_URL", "https://app.alreadyherellc.com")
TELEGRAM_API = "https://api.telegram.org"
STRIPE_API = "https://api.stripe.com/v1"


def _get_json(url: str, timeout: int = 8) -> Any:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return json.loads(r.read())
    except Exception:
        return None


def _post_json(url: str, payload: dict, timeout: int = 10) -> tuple[int | None, Any]:
    req = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read())
        except Exception:
            return exc.code, None
    except Exception:
        return None, None


def _stripe_get(path: str, params: dict) -> Any:
    qs = urllib.parse.urlencode(params)
    creds = base64.b64encode(f"{STRIPE_KEY}:".encode()).decode()
    req = urllib.request.Request(f"{STRIPE_API}{path}?{qs}", headers={"Authorization": f"Basic {creds}"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read())
    except Exception:
        return None


def _utc_day_range() -> tuple[datetime, datetime]:
    now = datetime.now(timezone.utc)
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return today - timedelta(days=1), today


def stripe_reporting_disabled() -> bool:
    return os.getenv("REVENUE_TRACK_STRIPE", "1").strip().lower() in {"0", "false", "no", "off"}


def collect_revenue(yesterday: datetime, today: datetime, *, disable_stripe: bool = False) -> dict:
    if disable_stripe or stripe_reporting_disabled():
        return {"source": "disabled", "gross_usd": None, "txn_count": None}
    if not STRIPE_KEY:
        return {"source": "not_configured", "gross_usd": None, "txn_count": None}
    unavailable = {"source": "unavailable", "gross_usd": None, "txn_count": None}
    params = {"created[gte]": int(yesterday.timestamp()), "created[lt]": int(today.timestamp()), "limit": 100}
    seen = set()
    cents = count = 0
    for _ in range(100):
        page = _stripe_get("/charges", params)
        if not isinstance(page, dict) or not isinstance(page.get("data"), list) or type(page.get("has_more")) is not bool:
            return unavailable
        charges = page["data"]
        for c in charges:
            if not isinstance(c, dict):
                return unavailable
            cid, amount, status = c.get("id"), c.get("amount"), c.get("status")
            if not isinstance(cid, str) or not cid or cid in seen or type(amount) is not int or amount < 0 or status not in {"succeeded", "pending", "failed"}:
                return unavailable
            seen.add(cid)
            if status == "succeeded":
                if c.get("currency") != "usd":
                    return unavailable
                cents += amount
                count += 1
        if not page["has_more"]:
            return {"source": "stripe", "gross_usd": cents / 100, "txn_count": count}
        if not charges:
            return unavailable
        params["starting_after"] = charges[-1]["id"]
    return unavailable


def _timestamp(value: Any) -> datetime:
    if type(value) in (int, float):
        return datetime.fromtimestamp(value, timezone.utc)
    if isinstance(value, str):
        ts = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if ts.tzinfo is not None:
            return ts
    raise ValueError("invalid timestamp")


def collect_approvals() -> dict:
    rows = _get_json(f"{BACKEND_URL}/api/approvals")
    unavailable = {"status": "unavailable", "total": None, "pending": None}
    if not isinstance(rows, list) or len(rows) > 50:
        return unavailable
    try:
        seen = set()
        for r in rows:
            if (not isinstance(r, dict) or not isinstance(r.get("id"), str)
                or not r["id"] or r["id"] in seen or not isinstance(r.get("approval_id"), str)
                or not r["approval_id"] or r.get("decision") not in ("approve", "veto")
                or not isinstance(r.get("at"), str)):
                return unavailable
            _timestamp(r["at"])
            seen.add(r["id"])
    except (ValueError, TypeError, OverflowError, OSError):
        return unavailable
    return {"status": "observed_decision_feed", "total": len(rows), "pending": None,
            "approved": sum(r["decision"] == "approve" for r in rows),
            "vetoed": sum(r["decision"] == "veto" for r in rows),
            "bounded": len(rows) == 50}


def collect_agent_runs(yesterday: datetime) -> dict:
    rows = _get_json(f"{BACKEND_URL}/api/agent-runs?limit=200")
    if not isinstance(rows, list) or len(rows) >= 200 or any(not isinstance(r, dict) or not isinstance(r.get("queued_at"), str) or not isinstance(r.get("status"), str) for r in rows):
        return {"status": "unavailable", "completed": None, "errored": None}
    end = yesterday + timedelta(days=1)
    recent = []
    try:
        for r in rows:
            ts = datetime.fromisoformat(r["queued_at"].replace("Z", "+00:00"))
            if ts.tzinfo is None:
                return {"status": "unavailable", "completed": None, "errored": None}
            if yesterday <= ts < end:
                recent.append(r)
    except ValueError:
        return {"status": "unavailable", "completed": None, "errored": None}
    return {"status": "observed", "completed": sum(r["status"] == "completed" for r in recent),
            "errored": sum(r["status"] == "errored" for r in recent)}


def collect_catch_correct(yesterday: datetime) -> dict:
    path = Path(CORRECTIONS_PATH)
    end = yesterday + timedelta(days=1)
    count = 0
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            rec = json.loads(line)
            ts = _timestamp(rec["timestamp"] if "timestamp" in rec else rec.get("at"))
            count += yesterday <= ts < end
    except (OSError, ValueError, TypeError, AttributeError, OverflowError, KeyError):
        return {"status": "unavailable", "count": None}
    return {"status": "observed", "count": count}


def collect_proof_of_work() -> dict:
    data = _get_json(f"{BACKEND_URL}/api/proof-of-work")
    keys = ("score", "uptime_pct", "passed_cycles_24h", "failed_cycles_24h", "guard_blocks_24h")
    if not isinstance(data, dict) or any(type(data.get(k)) not in (int, float) for k in keys):
        return {"status": "unavailable"}
    return {"status": "observed", **{k: data[k] for k in keys}}


def build_message(date_label: str, revenue: dict, approvals: dict, runs: dict, cnc: dict, pow_: dict) -> str:
    rev = revenue.get("gross_usd")
    revenue_text = f"Stripe gross successful charges: ${rev:,.2f} ({revenue['txn_count']} charges); not net profit" if rev is not None else ("Stripe reporting disabled" if revenue.get("source") == "disabled" else "Revenue unavailable / not configured")
    approval_text = f"Approval decision feed: {'latest ' if approvals['bounded'] else ''}{approvals['total']} records; {approvals['approved']} approve / {approvals['vetoed']} veto. Pending queue not measured." if approvals.get("status") == "observed_decision_feed" else "Approvals unavailable; check authoritative queue"
    run_text = f"{runs['completed']} completed / {runs['errored']} errored" if runs.get("status") == "observed" else "Agent runs unavailable or incomplete"
    correction_text = f"{cnc['count']} findings" if cnc.get("status") == "observed" else "Corrections log unavailable"
    health_text = f"Backend-reported PoW {pow_['score']:.2f}; uptime {pow_['uptime_pct']:.2f}%" if pow_.get("status") == "observed" else "System health data unavailable"
    return "\n".join(["ProfitEngine Daily Digest", date_label + " UTC", "", revenue_text, approval_text,
                      run_text, correction_text, health_text, "", DASHBOARD_URL])


def send_telegram(text: str) -> dict:
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        return {"status": "not_configured", "channel": "telegram"}
    code, result = _post_json(f"{TELEGRAM_API}/bot{TELEGRAM_TOKEN}/sendMessage",
                              {"chat_id": TELEGRAM_CHAT_ID, "text": text, "disable_web_page_preview": True})
    if isinstance(result, dict) and code == 200 and result.get("ok") is True:
        r = result.get("result")
        mid = r.get("message_id") if isinstance(r, dict) else None
        chat = r.get("chat") if isinstance(r, dict) else None
        # A receipt must identify this configured numeric destination.
        if type(mid) is int and mid > 0 and isinstance(chat, dict) and str(chat.get("id")) == TELEGRAM_CHAT_ID:
            return {"status": "confirmed", "channel": "telegram", "receipt": str(mid)}
    if code is not None and 400 <= code < 500 and isinstance(result, dict) and result.get("ok") is False and result.get("error_code") == code:
        return {"status": "rejected", "channel": "telegram"}
    return {"status": "unconfirmed", "channel": "telegram"}


def send_email(subject: str, body: str) -> dict:
    if not (GMAIL_USER and GMAIL_PASSWORD and ALERT_EMAIL):
        return {"status": "not_configured", "channel": "email"}
    try:
        msg = MIMEText(body, "plain")
        msg["Subject"], msg["From"], msg["To"] = subject, GMAIL_USER, ALERT_EMAIL
        msg["Message-ID"] = make_msgid()
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=15) as smtp:
            smtp.login(GMAIL_USER, GMAIL_PASSWORD)
            refused = smtp.send_message(msg)
            if not refused:
                # SMTP acceptance, not proof of inbox arrival.
                return {"status": "confirmed", "channel": "email", "receipt": msg["Message-ID"]}
            return {"status": "rejected", "channel": "email"}
    except Exception:
        return {"status": "unconfirmed", "channel": "email"}


def print_chat_id() -> None:
    if not TELEGRAM_TOKEN:
        print("Telegram not configured.")
        return
    data = _get_json(f"{TELEGRAM_API}/bot{TELEGRAM_TOKEN}/getUpdates")
    updates = data.get("result", []) if isinstance(data, dict) else []
    if not updates:
        print("No updates available.")
        return
    msg = updates[-1].get("message") or updates[-1].get("channel_post") or {}
    print("Chat ID:", (msg.get("chat") or {}).get("id"))


def _configure_ledger_durability(conn: sqlite3.Connection) -> None:
    # EXTRA syncs the directory after rollback-journal deletion in DELETE mode.
    # Refuse unexpected modes rather than silently switching a live database.
    if conn.execute("PRAGMA journal_mode").fetchone() != ("delete",):
        raise OSError("unsupported ledger journal mode")
    conn.execute("PRAGMA synchronous=EXTRA")
    if conn.execute("PRAGMA synchronous").fetchone() != (3,):
        raise OSError("durable ledger sync unavailable")


def initialize_ledger(path: Path) -> None:
    """Explicit one-time initialization only; never overwrite or recreate on a run."""
    if not path.is_absolute() or not path.parent.is_dir():
        raise OSError("ledger directory unavailable")
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    os.close(fd)
    with closing(sqlite3.connect(path, timeout=5)) as conn, conn:
        _configure_ledger_durability(conn)
        conn.execute("CREATE TABLE digest_intents (day TEXT PRIMARY KEY, payload_hash TEXT NOT NULL, state TEXT NOT NULL, result TEXT)")
        conn.execute("PRAGMA user_version=1")
    directory_fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def _connect_ledger(path: Path) -> sqlite3.Connection:
    # SQLite URI mode=rw fails if a missing ledger would otherwise be recreated.
    if not path.is_absolute() or not path.is_file() or path.is_symlink() or path.stat().st_mode & 0o077:
        raise OSError("existing private ledger unavailable")
    conn = sqlite3.connect(path.as_uri()+"?mode=rw", uri=True, timeout=5)
    try:
        if conn.execute("PRAGMA user_version").fetchone() != (1,):
            raise OSError("ledger not initialized")
        _configure_ledger_durability(conn)
        return conn
    except Exception:
        conn.close()
        raise


def confirmed_receipt(result: Any) -> bool:
    return (isinstance(result, dict) and result.get("status") == "confirmed"
            and result.get("channel") in ("telegram", "email")
            and isinstance(result.get("receipt"), str) and bool(result["receipt"].strip()))


def _claim(path: Path, day: str, digest_hash: str) -> tuple[bool, dict]:
    with closing(_connect_ledger(path)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT state,result,payload_hash FROM digest_intents WHERE day=?", (day,)).fetchone()
        if row:
            if row[0] == "confirmed" and row[1] and row[2] == digest_hash:
                result = json.loads(row[1])
                if confirmed_receipt(result):
                    return False, {**result, "replayed": True}
            return False, {"status": "unconfirmed", "reason": "existing_intent_requires_reconciliation"}
        conn.execute("INSERT INTO digest_intents VALUES (?, ?, 'reserved', NULL)", (day, digest_hash))
    return True, {}


def _complete(path: Path, day: str, result: dict) -> None:
    with closing(_connect_ledger(path)) as conn, conn:
        cur = conn.execute("UPDATE digest_intents SET state=?, result=? WHERE day=? AND state='reserved'",
                           (result["status"], json.dumps(result, sort_keys=True), day))
        if cur.rowcount != 1:
            raise RuntimeError("intent not reserved")


def _mongo_ledger():
    from .digest_mongo_ledger import MongoDigestLedger
    return MongoDigestLedger(os.environ["DIGEST_MONGO_LEDGER_URI"],
                             os.environ["DIGEST_MONGO_LEDGER_DB"],
                             os.environ["DIGEST_MONGO_LEDGER_ID"])


def run_digest(*, disable_stripe: bool = False) -> dict:
    setting = os.getenv("DIGEST_LEDGER_PATH", "")
    backend = os.getenv("DIGEST_LEDGER_BACKEND", "sqlite")
    mongo_config = any(os.getenv(k) for k in (
        "DIGEST_MONGO_LEDGER_URI", "DIGEST_MONGO_LEDGER_DB", "DIGEST_MONGO_LEDGER_ID"))
    if backend == "sqlite":
        if mongo_config or not setting or os.getenv("DIGEST_SINGLE_WRITER_CONFIRMED", "") != "1":
            return {"status": "not_configured", "reason": "durable_single_writer_not_verified"}
    elif backend == "mongo":
        if setting or not all(os.getenv(k) for k in (
            "DIGEST_MONGO_LEDGER_URI", "DIGEST_MONGO_LEDGER_DB", "DIGEST_MONGO_LEDGER_ID")) or os.getenv("DIGEST_SHARED_LEDGER_VERIFIED") != "1":
            return {"status": "not_configured", "reason": "canonical_shared_ledger_not_verified"}
    else:
        return {"status": "not_configured", "reason": "unsupported_ledger_backend"}
    yesterday, today = _utc_day_range()
    day = yesterday.date().isoformat()
    message = build_message(day, collect_revenue(yesterday,today,disable_stripe=disable_stripe), collect_approvals(),
                            collect_agent_runs(yesterday), collect_catch_correct(yesterday), collect_proof_of_work())
    digest_hash = hashlib.sha256((day+"\n"+TELEGRAM_CHAT_ID+"\n"+ALERT_EMAIL+"\n"+message).encode()).hexdigest()
    path = Path(setting)
    ledger = None
    token = None
    try:
        try:
            if backend == "mongo":
                ledger = _mongo_ledger()
                token, prior = ledger.claim(day, digest_hash)
                claimed = token is not None
            else:
                claimed, prior = _claim(path, day, digest_hash)
        except Exception:
            return {"status": "unavailable", "reason": "ledger_unavailable"}
        if not claimed:
            return prior
        try:
            result = send_telegram(message)
            if result["status"] in ("not_configured", "rejected") and os.getenv("DIGEST_EMAIL_FALLBACK_ENABLED") == "1":
                result = send_email(f"ProfitEngine Digest — {day}", message)
            if result.get("status") == "confirmed" and not confirmed_receipt(result):
                result = {"status": "unconfirmed", "reason": "missing_or_invalid_receipt"}
            if ledger is not None:
                ledger.complete(day, token, result)
            else:
                _complete(path, day, result)
            return result
        except Exception:
            # Reservation remains durable even if send/receipt persistence is ambiguous.
            return {"status": "unconfirmed", "reason": "delivery_or_receipt_ambiguous"}
    finally:
        if ledger is not None:
            ledger.close()


def main() -> int:
    if "--get-chat-id" in sys.argv:
        print_chat_id()
        return 0
    if "--initialize-mongo-ledger" in sys.argv:
        try:
            if os.getenv("DIGEST_LEDGER_BACKEND") != "mongo" or os.getenv("DIGEST_LEDGER_PATH"):
                raise ValueError("ambiguous ledger backend")
            with _mongo_ledger() as ledger:
                ledger.initialize(os.environ["DIGEST_MONGO_FIRST_DAY"])
            print("Shared digest ledger initialized; no delivery performed.")
            return 0
        except Exception:
            print("Shared ledger initialization refused; verify existing state and cutover.")
            return 1
    if "--initialize-ledger" in sys.argv:
        try:
            initialize_ledger(Path(os.environ["DIGEST_LEDGER_PATH"]))
            print("Digest ledger initialized; no delivery performed.")
            return 0
        except Exception:
            print("Ledger initialization refused; verify path/backup and existing state.")
            return 1
    result = run_digest()
    print(json.dumps({"status": result["status"]}))
    return 0 if confirmed_receipt(result) else 1


if __name__ == "__main__":
    sys.exit(main())
