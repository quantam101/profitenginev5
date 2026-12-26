# Organic content revenue pilot

Use the existing Content Factory for editorial input and ProfitEngine Daily Ops / daily revenue report for channel and revenue health. This is a zero-spend, local-first, review-only outbox for seven days of three distinct text posts (humor, useful tip, offer); not a new publisher, paid ad engine, or guarantee of revenue. The private campaign JSON is intentionally not committed to the public repository. Do not commit the private SQLite database, approval references, order data, or customer information.

## Setup and recovery

```sh
python -m runtime.organic_content --db /path/to/private/organic.db seed --plan /path/to/private/plan.json --start YYYY-MM-DD
python -m runtime.organic_content --db /path/to/private/organic.db status
python -m runtime.organic_content --db /path/to/private/organic.db show --id POST_ID
python -m runtime.organic_content --db /path/to/private/organic.db backup --destination /path/to/private/backup-new.db
```

Use the same start date on every restart; reseeding is transactional and idempotent. Every scheduled slot has a stable ID and content digest, and the offer links carry first-party attribution tags. The pending queue survives process termination. Have the owner approve exact copy, the Facebook Page identity, and applicable scope; record the digest, account and approval reference via `approve`. The `reserve` command creates a durable intent **before** any authorized external submission. For an approved future slot, `reserve --schedule` allows the native scheduler submission; `confirm-schedule` requires the actual native scheduled ID and evidence. A confirmed scheduled post is not published. The future confirmation count excludes overdue schedules; once their due time arrives, their IDs appear in `reconcile_pending` and `overdue_confirmed_schedules`, with original receipt retained. Direct claims and old in-flight claims without a known mode cannot be confirmed as scheduled; independently reconcile them. Verify the post appears live later, then reconcile; a scheduling timeout must be reconciled rather than retried. Reconcile that intent using actual platform post ID and verification evidence (operator-entered; the tool does not authenticate external evidence). Do not retry an unresolved intent automatically, even after restart. After independently confirming non-delivery on the approved account, use `close-undelivered` with verification evidence to block (not requeue) the intent. On a confirmed future schedule, supply its exact native ID via `--cancelled-schedule-receipt` and evidence of actual cancellation; simply not seeing it published is insufficient. Seed validates the complete plan before initialization, and a missing, uninitialized or unseeded backup source is rejected without creating a destination. Wrong account or digest, future posts, duplicate receipts and changed campaign contents fail closed. Unpublished or unsuccessful intents remain visible for manual resolution. Do not run the legacy social retry path for this campaign.


The private `status` command reports all pending and overdue IDs, with up to 100 detailed unresolved and 100 confirmed-future records (account, due time, original native receipt, intent mode). Use `show --id POST_ID` to inspect any omitted detail or stored schedule evidence. An overdue confirmation remains in reconciliation and must not be submitted again. For ambiguous or overdue schedules, independently verify both that no live post exists and that no native schedule is still pending (or verify actual cancellation of the native schedule); a late delivery remains possible. For a confirmed future schedule, close it only after independently verifying actual cancellation of the matching native schedule on the approved account:

```sh
python -m runtime.organic_content --db /path/to/private/organic.db close-undelivered --id POST_ID --account VERIFIED_PAGE --evidence VERIFIED_CANCELLATION_REFERENCE --cancelled-schedule-receipt EXACT_NATIVE_SCHEDULE_ID
```

These arguments are placeholders, not live evidence. The command records the cancellation locally and blocks the intent; it does not cancel anything on the platform. No automatic retries or requeues.

```sh
python -m runtime.organic_content --db /path/to/private/organic.db record --id POST_ID --day YYYY-MM-DD --source facebook_professional_dashboard --observations '{"qualified_views":123}'
```

Numbers in the example are synthetic. Only record independently observed measurements. Facebook qualified views, estimated earnings, website clicks/leads, and reconciled orders/cash/cost are distinct measures; missing values remain unknown. No automatic sum across overlapping payment channels. This CLI is not connected to Meta or a payment provider. Actual eligibility, approved page credentials, a real receipt and an end-to-end sale must be verified before claiming live operation.

Use Meta's Professional Dashboard / Business Suite Monetization and Content tabs to verify enrollment, account identity, delivered content, and qualified earnings. See [original creator requirements](https://about.fb.com/news/2026/03/rewarding-original-creators-on-facebook/) and [content monetization](https://about.fb.com/news/2026/03/creator-fast-track-grow-your-audience-earn-money-on-facebook/). Do not repost other creators' memes, spam, or use unlicensed assets. Do not turn on paid promotion.

## Failover acceptance

Run the targeted tests `npm run test:organic-content`. These simulate concurrent workers, forced process termination after reservation, backup restore, replay, duplicate receipt, stale approval, future due time, and measurement deduplication. A single-host SQLite database uses WAL only on versions with the [WAL-reset fix](https://sqlite.org/wal.html#the_wal_reset_bug), otherwise conservative rollback journaling. Use the private database file with mode 0600. It has durable committed state on that host; backup integrity does not guarantee zero-loss cross-host replication. A stale backup may omit a prior intent; **never activate publishing from backup until the primary is fenced and external platform receipts have been reconciled after the backup's cutoff**. Use a verified second host and shared synchronous transaction authority before automatic cross-host failover. Keep manual content preparation, existing direct sales/dispatch channels and read-only daily checks available during a social outage. No guarantees of ad views, sales, or cash payout intervals.

## Daily operations

1. Check platform eligibility, existing distribution readiness and actual published receipts; missing/unconfirmed is not successful.
2. Review due drafts; do not mass-replay expired posts. Select useful approved copy for the verified account only, queue new originals when the initial seven-day experiment ends.
3. Measure verified leads, fulfilled paid orders, actual platform-earned amounts and collected contribution profit separately. Use existing ProfitEngine report for non-content channels. Maintain separate source status. Never report unobserved income as zero or estimate it from views.
4. If any channel fails, preserve unsent drafts, route customers through the already-live owned website and approved direct work channels, reconcile ambiguous receipts, then resume. Pause only affected publication lanes. No new bills or live trades.
