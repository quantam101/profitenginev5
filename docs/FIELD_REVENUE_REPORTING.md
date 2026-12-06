# Field revenue reporting

Use the Arizona work date for work logged and the actual payment date for
field cash collected. Do not treat a completed or approved work order as a
payment. Existing paid rows without a payment date stay out of dated cash
totals; establish the date from a payment record before backfilling it.
A paid row represents payment in full, not installments. For a verified
payment with no work-order ID, use `--mark-paid-row N` instead of
`--mark-paid`. Count CSV data records from 1, excluding the header. Confirm
the row in the private ledger before updating it. The CLI rejects `--push`
for payment-dated ledgers.

For a private, Stripe-off run, keep the actual ledger outside the public
repository. Work orders and payment evidence must not be pushed to GitHub.

```bash
python3 scripts/log_field_income.py --file /private/field_income.csv \
  --mark-paid YOUR_WORK_ORDER --paid-date YYYY-MM-DD
FIELD_INCOME_FILE=/private/field_income.csv REVENUE_TRACK_STRIPE=0 \
  python3 scripts/daily_revenue_tracker.py
python3 scripts/render_daily_revenue.py daily_revenue_YYYY-MM-DD.json
```

Run these commands in a private checkout or working directory; do not commit
the generated private JSON or Markdown. The scheduled public workflow uses
`REVENUE_PUBLIC_RUN=1` to withhold newly tracked cash totals from logs,
artifacts, committed files and notifications. Its Stripe checks can be
disabled with repository variable `REVENUE_TRACK_STRIPE=0`; private testing
does not change that variable. Gumroad gross sales and Stripe gross charges
are shown separately and are not cash deposited. Unknown, disabled and actual
zero have different statuses. Do not reconcile cash from older reports.
