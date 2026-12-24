"""Durable, zero-spend organic content outbox; no network or publishing calls.

The operator must verify platform eligibility, destination, and content before
approving. A claim is an intent, not delivery; interrupted intents are held
for reconciliation, never automatically retried. Receipts are operator-
recorded evidence, not independent platform verification.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

TZ = ZoneInfo('America/Phoenix')
OFFERS = {
    'templates': 'https://www.alreadyherellc.com/field-operations-template-library',
    'dispatch': 'https://www.alreadyherellc.com/dispatch',
    'smart-hands': 'https://alreadyhere.gumroad.com/l/iezxvf',
    'assessment': 'https://alreadyhere.gumroad.com/l/rrnqyql',
    'ops-kit': 'https://alreadyhere.gumroad.com/l/dukpvj',
}
SCHEMA = '''
CREATE TABLE IF NOT EXISTS drafts (
  id TEXT PRIMARY KEY, payload TEXT NOT NULL, digest TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'draft' CHECK(state IN ('draft','approved','intent','published','blocked')),
  account TEXT, approval_ref TEXT, receipt TEXT, observed_at TEXT,
  UNIQUE(account, receipt)
);
CREATE TABLE IF NOT EXISTS scheduled_posts (
  id TEXT PRIMARY KEY REFERENCES drafts(id), account TEXT NOT NULL,
  receipt TEXT NOT NULL, evidence TEXT NOT NULL, confirmed_at TEXT NOT NULL,
  UNIQUE(account,receipt)
);
CREATE TABLE IF NOT EXISTS metrics (
  id TEXT NOT NULL REFERENCES drafts(id), day TEXT NOT NULL, source TEXT NOT NULL,
  observations TEXT NOT NULL, PRIMARY KEY(id,day,source)
);
'''


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False)


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def now():
    return datetime.now(timezone.utc).isoformat()


def safe_journal_mode(version):
    # WAL-reset bug fixed since 3.51.3 and specific earlier backports.
    # Conservative rollback journaling on other SQLite versions keeps the
    # tiny pilot workload safe without requiring new packages.
    return 'WAL' if version >= (3,51,3) or version in ((3,44,6),(3,50,7)) else 'DELETE'


def _private_file(path):
    # O_EXCL protects existing backup destinations and mode 0600 prevents
    # accidental exposure to other local users.
    fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    os.close(fd)


def open_db(path, *, create=False):
    path = Path(path)
    created = False
    if create:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            _private_file(path)
            created = True
        except FileExistsError:
            pass
    if path.is_symlink() or not path.is_file() or path.stat().st_mode & 0o077:
        raise ValueError('database must be an existing private, regular file; use seed to initialize')
    conn = sqlite3.connect(path.resolve().as_uri()+'?mode=rw', uri=True, isolation_level=None, timeout=15)
    try:
        conn.row_factory = sqlite3.Row
        if not created:
            tables={r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not {'drafts','metrics'}.issubset(tables):
                raise ValueError('not an initialized content outbox')
        conn.execute('PRAGMA journal_mode='+safe_journal_mode(sqlite3.sqlite_version_info))
        conn.execute('PRAGMA synchronous=FULL')
        conn.execute('PRAGMA foreign_keys=ON')
        conn.executescript(SCHEMA)
        return conn
    except BaseException:
        conn.close()
        raise


@contextmanager
def transaction(conn):
    conn.execute('BEGIN IMMEDIATE')
    try:
        yield
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def plan_items(path, start):
    start = date.fromisoformat(start)
    plan = json.loads(Path(path).read_text(encoding='utf-8'))
    if plan['campaign'] != 'ah-organic-pilot-v1' or len(plan['days']) != 7:
        raise ValueError('expected exactly seven campaign days')
    seen = set()
    for offset, day in enumerate(plan['days']):
        if len(day) != 3 or [row['kind'] for row in day] != ['humor','tip','offer']:
            raise ValueError('each day needs humor, tip, offer')
        for slot, (row, hour) in enumerate(zip(day, (8,12,16))):
            body = row['text'].strip()
            norm = ' '.join(body.lower().split())
            if not body or len(body)>1500 or 'http' in body.lower() or norm in seen:
                raise ValueError('empty, oversize, embedded link, or duplicate copy')
            seen.add(norm)
            key = f"{plan['campaign']}-{start.isoformat()}-{offset+1}-{slot+1}"
            offer = row.get('offer')
            if row['kind'] == 'offer' and offer not in OFFERS:
                raise ValueError('invalid offer')
            if row['kind'] != 'offer' and offer is not None:
                raise ValueError('non-offer slot cannot advertise')
            target = None
            if offer:
                u = urlsplit(OFFERS[offer])
                target = urlunsplit((u.scheme,u.netloc,u.path,urlencode({'utm_source':'facebook','utm_medium':'organic_social','utm_campaign':plan['campaign'],'utm_content':key}),''))
            scheduled = datetime.combine(start+timedelta(days=offset),datetime.min.time(),TZ).replace(hour=hour)
            yield {'id':key,'platform':'facebook','kind':row['kind'],'text':body,'link':target,'due_at':scheduled.isoformat(),'creative_origin':'owned-original-text','requires_review':True}


def seed(conn, path, start):
    items = list(plan_items(path,start))
    with transaction(conn):
        for item in items:
            h = digest(item)
            prior = conn.execute('SELECT digest FROM drafts WHERE id=?',(item['id'],)).fetchone()
            if prior and prior['digest'] != h:
                raise ValueError('campaign payload changed; use a new campaign version')
            conn.execute('INSERT OR IGNORE INTO drafts(id,payload,digest) VALUES (?,?,?)',(item['id'],canonical(item),h))
    return len(items)


def get(conn, key):
    row = conn.execute('SELECT * FROM drafts WHERE id=?',(key,)).fetchone()
    if not row:
        raise ValueError('draft not found')
    return row


def approve(conn, key, exact_digest, account, ref):
    account=account.strip();ref=ref.strip()
    if not account or not ref:
        raise ValueError('account identity and approval evidence required')
    with transaction(conn):
        row = get(conn,key)
        if row['digest'] != exact_digest or row['state'] != 'draft':
            raise ValueError('stale content or invalid state')
        conn.execute("UPDATE drafts SET state='approved',account=?,approval_ref=? WHERE id=?",(account,ref,key))


def reserve(conn, key, exact_digest, account, *, schedule=False):
    """One claimant; once reserved no automatic reset, even after a crash."""
    account=account.strip()
    with transaction(conn):
        row = get(conn,key)
        if row['digest'] != exact_digest or row['account'] != account or row['state'] != 'approved':
            raise ValueError('state, approval, or destination mismatch')
        future=datetime.fromisoformat(json.loads(row['payload'])['due_at']) > datetime.now(timezone.utc)
        if future and not schedule:
            raise ValueError('post not due yet')
        if schedule and not future:
            raise ValueError('scheduling requires future approved slot')
        conn.execute("UPDATE drafts SET state='intent' WHERE id=?",(key,))
        return json.loads(row['payload'])


def confirm_schedule(conn,key,account,receipt,evidence):
    account=account.strip();receipt=receipt.strip();evidence=evidence.strip()
    if not receipt or not evidence:
        raise ValueError('scheduled post receipt and verification reference required')
    with transaction(conn):
        row=get(conn,key)
        if row['state']!='intent' or row['account']!=account:
            raise ValueError('no matching intent')
        prior=conn.execute('SELECT id FROM drafts WHERE account=? AND receipt=?',(account,receipt)).fetchone()
        if prior and prior['id']!=key:
            raise ValueError('receipt already used')
        conn.execute('INSERT INTO scheduled_posts(id,account,receipt,evidence,confirmed_at) VALUES (?,?,?,?,?)',(key,account,receipt,evidence,now()))


def reconcile(conn, key, account, receipt, evidence):
    account=account.strip();receipt=receipt.strip();evidence=evidence.strip()
    if not receipt or not evidence:
        raise ValueError('platform receipt and verification reference required')
    with transaction(conn):
        row = get(conn,key)
        if row['state'] != 'intent' or row['account'] != account:
            raise ValueError('no matching intent')
        scheduled=conn.execute('SELECT id FROM scheduled_posts WHERE account=? AND receipt=?',(account,receipt)).fetchone()
        if scheduled and scheduled['id']!=key:
            raise ValueError('receipt belongs to a different scheduled post')
        conn.execute("UPDATE drafts SET state='published',receipt=?,observed_at=? WHERE id=?",(receipt,now(),key))
        # Approval and evidence references are deliberately stored locally only.
        conn.execute('INSERT INTO metrics(id,day,source,observations) VALUES (?,?,?,?)',(key,datetime.now(TZ).date().isoformat(),'receipt',canonical({'evidence':evidence})))


def close_undelivered(conn,key,account,evidence):
    """Manual verified non-delivery only; never automatically requeue."""
    account=account.strip();evidence=evidence.strip()
    if not evidence:
        raise ValueError('non-delivery verification reference required')
    with transaction(conn):
        row=get(conn,key)
        if row['state'] != 'intent' or row['account'] != account:
            raise ValueError('no matching intent')
        conn.execute("UPDATE drafts SET state='blocked',observed_at=? WHERE id=?",(now(),key))
        conn.execute('INSERT INTO metrics(id,day,source,observations) VALUES (?,?,?,?)',(key,datetime.now(TZ).date().isoformat(),'non_delivery',canonical({'evidence':evidence})))


def record_metrics(conn, key, day, source, observations):
    """Record one source-backed daily observation; never infer missing earnings."""
    date.fromisoformat(day)
    if source not in ('facebook_professional_dashboard', 'website_analytics', 'reconciled_order_ledger'):
        raise ValueError('unknown measurement source')
    allowed = {
        'facebook_professional_dashboard': {'qualified_views', 'estimated_earnings_cents'},
        'website_analytics': {'clicks', 'qualified_leads'},
        'reconciled_order_ledger': {'orders', 'collected_cents', 'direct_cost_cents'},
    }[source]
    if not isinstance(observations, dict) or not observations or set(observations)-allowed:
        raise ValueError('invalid observation fields for source')
    if any(type(v) is not int or v < 0 for v in observations.values()):
        raise ValueError('observation values must be nonnegative integers')
    with transaction(conn):
        if get(conn,key)['state'] != 'published':
            raise ValueError('no verified-by-operator publication receipt')
        previous=conn.execute('SELECT observations FROM metrics WHERE id=? AND day=? AND source=?',(key,day,source)).fetchone()
        data=canonical(observations)
        if previous and previous['observations'] != data:
            raise ValueError('conflicting measurement; reconcile source before changing ledger')
        conn.execute('INSERT OR IGNORE INTO metrics(id,day,source,observations) VALUES (?,?,?,?)',(key,day,source,data))


def status(conn):
    rows = conn.execute('SELECT * FROM drafts ORDER BY id').fetchall()
    states = {s:0 for s in ('draft','approved','intent','published','blocked')}
    due = []
    for row in rows:
        states[row['state']] += 1
        p=json.loads(row['payload'])
        if row['state'] in ('draft','approved') and datetime.fromisoformat(p['due_at']) <= datetime.now(timezone.utc):
            due.append(row['id'])
    measured = [{'id':r['id'],'day':r['day'],'source':r['source'],'observations':json.loads(r['observations'])}
                for r in conn.execute("SELECT * FROM metrics WHERE source NOT IN ('receipt','non_delivery') ORDER BY day,id,source")]
    scheduled = conn.execute("SELECT count(*) FROM scheduled_posts s JOIN drafts d ON s.id=d.id WHERE d.state='intent'").fetchone()[0]
    return {'measurements':measured,'states':states,'scheduled_confirmed':scheduled,'due_for_review_or_execution':due,'reconcile_required':states['intent']-scheduled,'platform_earnings_cents':None,'platform_eligibility':'unknown','cash_collected_cents':None,'note':'Drafts/receipts are local records; earnings require independent source evidence.'}


def backup(conn,path):
    dest=Path(path)
    dest.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
    try:
        _private_file(dest)
    except FileExistsError as exc:
        raise ValueError('backup destination must not already exist') from exc
    with sqlite3.connect(dest) as target:
        conn.backup(target)
        if target.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
            raise RuntimeError('backup integrity check failed')


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db',default='data/organic_content_private.db')
    sub=parser.add_subparsers(dest='cmd',required=True)
    s=sub.add_parser('seed');s.add_argument('--plan',required=True);s.add_argument('--start',required=True)
    s=sub.add_parser('show');s.add_argument('--id',required=True)
    s=sub.add_parser('approve');s.add_argument('--id',required=True);s.add_argument('--digest',required=True);s.add_argument('--account',required=True);s.add_argument('--ref',required=True)
    s=sub.add_parser('reserve');s.add_argument('--id',required=True);s.add_argument('--digest',required=True);s.add_argument('--account',required=True);s.add_argument('--schedule',action='store_true')
    s=sub.add_parser('confirm-schedule');s.add_argument('--id',required=True);s.add_argument('--account',required=True);s.add_argument('--receipt',required=True);s.add_argument('--evidence',required=True)
    s=sub.add_parser('reconcile');s.add_argument('--id',required=True);s.add_argument('--account',required=True);s.add_argument('--receipt',required=True);s.add_argument('--evidence',required=True)
    s=sub.add_parser('close-undelivered');s.add_argument('--id',required=True);s.add_argument('--account',required=True);s.add_argument('--evidence',required=True)
    sub.add_parser('status')
    s=sub.add_parser('record');s.add_argument('--id',required=True);s.add_argument('--day',required=True);s.add_argument('--source',required=True);s.add_argument('--observations',required=True)
    s=sub.add_parser('backup');s.add_argument('--destination',required=True)
    args=parser.parse_args();c=open_db(args.db,create=args.cmd=='seed')
    try:
        if args.cmd=='seed': result={'items':seed(c,args.plan,args.start)}
        elif args.cmd=='show': result=dict(get(c,args.id))
        elif args.cmd=='approve':approve(c,args.id,args.digest,args.account,args.ref);result={'state':'approved'}
        elif args.cmd=='reserve':result=reserve(c,args.id,args.digest,args.account,schedule=args.schedule)
        elif args.cmd=='confirm-schedule':confirm_schedule(c,args.id,args.account,args.receipt,args.evidence);result={'state':'scheduled','evidence':'operator-recorded'}
        elif args.cmd=='reconcile':reconcile(c,args.id,args.account,args.receipt,args.evidence);result={'state':'published','evidence':'operator-recorded'}
        elif args.cmd=='close-undelivered':close_undelivered(c,args.id,args.account,args.evidence);result={'state':'blocked','evidence':'operator-recorded'}
        elif args.cmd=='record':record_metrics(c,args.id,args.day,args.source,json.loads(args.observations));result={'state':'recorded'}
        elif args.cmd=='backup':backup(c,args.destination);result={'backup':'verified integrity'}
        else: result=status(c)
        print(json.dumps(result,indent=2))
    finally:c.close()


if __name__=='__main__':main()
