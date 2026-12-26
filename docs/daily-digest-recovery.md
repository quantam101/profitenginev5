# Daily digest: reporting contract and safe recovery

The daily digest now distinguishes a complete observed Stripe gross charge
total from unavailable or incomplete data. It reports approval decision-feed
records (at most the latest 50), not authoritative pending approvals. The scheduled and runtime REVENUE_TRACK_STRIPE opt-outs both suppress Stripe access; the authenticated request can only disable, never override a runtime opt-out. Missing agent, correction and
proof-of-work observations stay unavailable. A Telegram message is confirmed
only when a successful response includes the correct configured numeric chat
ID and message ID. SMTP confirmation is server acceptance, not inbox receipt.
No fallback follows an ambiguous provider response.

The runtime sends nothing unless the operator verifies a single active sender,
explicitly initializes a private durable ledger, and sets the existing host's
configuration. A missing ledger is a blocking error, not an invitation to
recreate it. The daily claim stores a digest hash, never the message or the bot
token. The existing optional email route must be explicitly enabled after
verifying its authorized recipient. No new credentials or destinations required.

## Deployment gate (not an automatic migration)
- Verify the existing host, monthly charges and persistent mount. Do not use
  ephemeral Render free storage for this ledger; no new purchase. Verify DELETE journal mode and EXTRA synchronous mode on actual storage that honors fsync; reject other journal modes.
- Disable/fence older senders and inspect the prior delivery record before
  activation. Confirm the UTC day boundary and reconcile today's prior intent.
- Choose a private absolute ledger path on the verified mount. For a *new*
  installation only, run `python -m runtime.agent_impls.daily_digest --initialize-ledger`
  with `DIGEST_LEDGER_PATH` set. Never run this after loss/restart; restore and
  verify the existing latest ledger instead.
- Set `DIGEST_SINGLE_WRITER_CONFIRMED=1` only after confirming exclusive
  ownership and durable storage. Set `DIGEST_EMAIL_FALLBACK_ENABLED=1`
  only if the existing configured fallback destination is authorized.
- Test the auth route and mock provider in isolation. Never test by posting a
  live digest unless separately authorized. CI checks receipt shape, no blind
  fallback, missing ledger, changed digest and concurrent submissions.
- An ambiguous prior claim requires operator reconciliation. Do not delete rows
  or retry a prior send merely because a network response was missing.
- This SQLite design is a **single-host** guard, not distributed fencing. A
  real backup activation needs a verified latest copy, old host fenced, and
  a coordinated handoff. Do not claim synchronous zero-RPO HA from this change.
- Main scheduled workflow no longer runs merely because code is pushed. CI tests the contract. It fails for required missing/invalid receipt and
  unhealthy endpoints without blocking independent revenue jobs. Do not rerun
  Daily Ops merely to test: other jobs can communicate externally.

Rollback: leave sender fenced, preserve the ledger and receipts, restore the
previous code only under review. Never enable the old unguarded send path to
test recovery.

## Shared replica-set candidate (separate, optional deployment)

A free web host with ephemeral local disk cannot keep the SQLite ledger. The optional
MongoDB mode uses one canonical, explicitly initialized document in an isolated
database, a verified ledger identity and UTC cutover day. Every day is atomically
reserved in that one document using majority write concern with journaling; the
receipt is written only by its matching claim token. Missing documents, uncertain
writes, inconsistent mode configuration, pre-cutover days, or mismatched identities
fail closed. Neither expiry nor stale backup promotion is automatic. The document
must not be deleted, replaced, or restored from a stale backup.

Before activating, verify the actual cluster is active, no extra charge, TLS enabled,
write concern accepted, the same isolated database and identity on all permitted
hosts, and all old unguarded/SQLite senders fenced. Use a scoped DB user, never
place URI or credentials in source/logs. Configure `DIGEST_LEDGER_BACKEND=mongo`,
`DIGEST_MONGO_LEDGER_URI`, `DIGEST_MONGO_LEDGER_DB`, `DIGEST_MONGO_LEDGER_ID`,
and leave `DIGEST_LEDGER_PATH` unset. After verifying the new installation's UTC cutover
and reconciliation only, explicitly initialize with `DIGEST_MONGO_FIRST_DAY` and
`python -m runtime.agent_impls.daily_digest --initialize-mongo-ledger`. Set
`DIGEST_SHARED_LEDGER_VERIFIED=1` only after actual shared storage and isolated
receipt tests pass. This is a safe sender guard across app hosts, not a guarantee
against an entire region or database loss. A prior ambiguous reservation stays held.
Free Atlas has no managed backups: a private external backup and verified
restore/fencing procedure are still required. Never promote a stale copy to send.
The PR CI uses three **local synthetic** replica nodes, not production.

The existing Daily Ops scheduled job can run a GitHub Actions backup sender after
a primary transport failure or HTTP 5xx. It is disabled unless both
`DIGEST_SHARED_LEDGER_VERIFIED` and `DIGEST_FAILOVER_ENABLED` repository variables
are 1, and it uses the same dedicated URI secret/database/identity as the verified
primary. Auth errors and malformed success receipts do not trigger failover.
The successful backup receipt does not conceal an unhealthy primary. Primary
and backup share a single reservation; any ambiguous delivery stays held.
Do not enable without comparing exact destinations, old sender fencing, proof of
the canonical ledger identity, and a verified actual isolated Atlas proof.
