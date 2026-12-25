import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
from unittest.mock import patch
from threading import Event
from runtime import organic_content as outbox
from pathlib import Path

from runtime.organic_content import approve, backup, close_undelivered, confirm_schedule, get, open_db, plan_items, reconcile, record_metrics, reserve, safe_journal_mode, seed, status



class TestOutbox(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.path=Path(self.temp.name)/'outbox.db'
        self.c=open_db(self.path,create=True)
        self.start='2024-01-01'
        self.plan=Path(self.temp.name)/'test-plan.json'
        self.plan.write_text(json.dumps({'campaign':'ah-organic-pilot-v1','days':[
            [{'kind':'humor','text':f'Synthetic humor {i}'}, {'kind':'tip','text':f'Synthetic tip {i}'},
             {'kind':'offer','text':f'Synthetic offer {i}','offer':'templates'}] for i in range(7)]}))
        seed(self.c,self.plan,self.start)
        self.key=next(iter(plan_items(self.plan,self.start)))['id']
        self.h=get(self.c,self.key)['digest']
    def tearDown(self):
        self.c.close();self.temp.cleanup()
    def test_sqlite_safe_journal_and_permissions(self):
        self.assertEqual(safe_journal_mode((3,51,2)),'DELETE')
        self.assertEqual(safe_journal_mode((3,51,3)),'WAL')
        self.assertEqual(safe_journal_mode((3,50,7)),'WAL')
        self.assertEqual(self.path.stat().st_mode & 0o777,0o600)
        self.path.chmod(0o644)
        with self.assertRaises(ValueError):open_db(self.path)
        self.path.chmod(0o600)
    def test_journal_transition_busy_only_then_recovers(self):
        if safe_journal_mode(sqlite3.sqlite_version_info)!='WAL':
            self.skipTest('WAL transition test applies only to fixed SQLite versions')
        path=Path(self.temp.name)/'journal-transition.db'
        holder=sqlite3.connect(path,isolation_level=None)
        holder.execute('CREATE TABLE lock_test(id INTEGER)')
        holder.execute('BEGIN IMMEDIATE')
        busy_seen=Event()
        def worker():
            c=sqlite3.connect(path,isolation_level=None,timeout=0.01)
            class Observe:
                def execute(self,sql):
                    try:return c.execute(sql)
                    except sqlite3.OperationalError as exc:
                        if exc.sqlite_errorcode & 0xff == sqlite3.SQLITE_BUSY:
                            busy_seen.set()
                        raise
            try:
                outbox.configure_journal_mode(Observe(),'WAL',retry_seconds=3)
                return c.execute('PRAGMA journal_mode').fetchone()[0]
            finally:c.close()
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                pending=pool.submit(worker)
                try:
                    self.assertTrue(busy_seen.wait(2),'the live SQLite lock must actually cause SQLITE_BUSY')
                    self.assertFalse(pending.done())
                finally:holder.rollback();holder.close()
                self.assertEqual(pending.result(timeout=4),'wal')
        finally:
            # release above even on assertion failure before awaiting worker
            pass

    def test_journal_nonbusy_and_expired_busy_propagate(self):
        class Failing:
            def __init__(self,code):self.code=code;self.calls=0
            def execute(self,sql):
                self.calls+=1
                exc=sqlite3.OperationalError('synthetic failure')
                exc.sqlite_errorcode=self.code
                raise exc
        for code,timeout in ((sqlite3.SQLITE_IOERR,15),(sqlite3.SQLITE_LOCKED,15),(sqlite3.SQLITE_BUSY,0)):
            failing=Failing(code)
            with self.assertRaises(sqlite3.OperationalError):
                outbox.configure_journal_mode(failing,'DELETE',retry_seconds=timeout)
            self.assertEqual(failing.calls,1)

    def test_seed_duplicate_replay(self):
        for _ in range(20): seed(self.c,self.plan,self.start)
        self.assertEqual(status(self.c)['states']['draft'],21)
        self.assertIsNone(status(self.c)['platform_earnings_cents'])
    def test_unapproved_wrong_hash_and_account(self):
        with self.assertRaises(ValueError): reserve(self.c,self.key,self.h,'page-A')
        with self.assertRaises(ValueError): approve(self.c,self.key,'wrong','page-A','review-1')
        approve(self.c,self.key,self.h,'page-A','review-1')
        with self.assertRaises(ValueError): reserve(self.c,self.key,self.h,'page-B')
        with self.assertRaises(ValueError): reserve(self.c,self.key,'wrong','page-A')
    def test_two_workers_and_crash_recover(self):
        approve(self.c,self.key,self.h,'page-A','review-1')
        def race(_):
            c=open_db(self.path)
            try:
                reserve(c,self.key,self.h,'page-A')
                return True
            except ValueError:return False
            finally:c.close()
        with ThreadPoolExecutor(max_workers=8) as pool:
            self.assertEqual(sum(pool.map(race,range(20))),1)
        self.c.close();self.c=open_db(self.path)
        self.assertEqual(status(self.c)['reconcile_required'],1)
        with self.assertRaises(ValueError): reserve(self.c,self.key,self.h,'page-A')
        reconcile(self.c,self.key,'page-A','post-123','manual-test-evidence')
        self.assertEqual(status(self.c)['states']['published'],1)
        self.assertIsNone(status(self.c)['cash_collected_cents'])
    def test_process_killed_after_intent_commit(self):
        approve(self.c,self.key,self.h,'page-A','review')
        cmd=[sys.executable,'-u','-c',
             "import sys,time;from runtime.organic_content import open_db,reserve;c=open_db(sys.argv[1]);reserve(c,sys.argv[2],sys.argv[3],'page-A');print('committed',flush=True);time.sleep(60)",
             str(self.path),self.key,self.h]
        proc=subprocess.Popen(cmd,stdout=subprocess.PIPE,text=True)
        try:
            self.assertEqual(proc.stdout.readline().strip(),'committed')
            proc.kill();proc.wait(timeout=5)
        finally:
            if proc.poll() is None:proc.kill();proc.wait(timeout=5)
            proc.stdout.close()
        self.c.close();self.c=open_db(self.path)
        self.assertEqual(status(self.c)['reconcile_required'],1)
        with self.assertRaises(ValueError):reserve(self.c,self.key,self.h,'page-A')
    def test_backup_preserves_pending_intent(self):
        approve(self.c,self.key,self.h,'page-A','review-1');reserve(self.c,self.key,self.h,'page-A')
        dest=Path(self.temp.name)/'backup.db'; backup(self.c,dest)
        other=open_db(dest)
        try:
            self.assertEqual(status(other)['states']['draft'],20)
            self.assertEqual(status(other)['reconcile_required'],1)
            with self.assertRaises(ValueError): reserve(other,self.key,self.h,'page-A')
        finally:other.close()
    def test_changed_seed_fails_closed(self):
        p=Path(self.temp.name)/'bad.json'
        data=json.loads(self.plan.read_text());data['days'][0][0]['text']='edited'
        p.write_text(json.dumps(data))
        with self.assertRaises(ValueError): seed(self.c,p,self.start)
        self.assertEqual(get(self.c,self.key)['digest'],self.h)
    def test_future_not_dispatched(self):
        seed(self.c,self.plan,'2099-12-01')
        key=next(iter(plan_items(self.plan,'2099-12-01')))['id']
        h=get(self.c,key)['digest'];approve(self.c,key,h,'page-A','approval')
        with self.assertRaises(ValueError):reserve(self.c,key,h,'page-A')
    def test_receipt_duplicate_rejected(self):
        keys=[p['id'] for p in plan_items(self.plan,self.start)][:2]
        for key in keys:
            h=get(self.c,key)['digest'];approve(self.c,key,h,'page-A','review')
            reserve(self.c,key,h,'page-A')
        reconcile(self.c,keys[0],'page-A','post-123','evidence')
        with self.assertRaises(sqlite3.IntegrityError):reconcile(self.c,keys[1],'page-A ',' post-123 ','evidence')
        self.assertEqual(status(self.c)['reconcile_required'],1)
    def test_observations_not_inferred_or_duplicated(self):
        with self.assertRaises(ValueError):
            record_metrics(self.c,self.key,'2024-01-01','facebook_professional_dashboard',{'qualified_views':10})
        approve(self.c,self.key,self.h,'page-A','review');reserve(self.c,self.key,self.h,'page-A')
        reconcile(self.c,self.key,'page-A','post-123','evidence')
        for _ in range(20):
            record_metrics(self.c,self.key,'2024-01-01','facebook_professional_dashboard',{'qualified_views':10})
        report=status(self.c)
        self.assertEqual(len(report['measurements']),1)
        self.assertNotIn('estimated_earnings_cents',report['measurements'][0]['observations'])
        with self.assertRaises(ValueError):
            record_metrics(self.c,self.key,'2024-01-01','facebook_professional_dashboard',{'qualified_views':99})
        with self.assertRaises(ValueError):
            record_metrics(self.c,self.key,'2024-01-02','website_analytics',{'cash_collected_cents':100})
    def test_missing_or_uninitialized_db_not_backed_up(self):
        missing=Path(self.temp.name)/'misspelled.db';dest=Path(self.temp.name)/'backup.db'
        run=subprocess.run([sys.executable,'-m','runtime.organic_content','--db',str(missing),'backup','--destination',str(dest)],capture_output=True)
        self.assertNotEqual(run.returncode,0)
        self.assertFalse(missing.exists());self.assertFalse(dest.exists())
        missing.touch(mode=0o600)
        with self.assertRaises(ValueError):open_db(missing)
    def test_manual_non_delivery_terminal(self):
        approve(self.c,self.key,self.h,'page-A','review');reserve(self.c,self.key,self.h,'page-A')
        with self.assertRaises(ValueError):close_undelivered(self.c,self.key,'page-B','absence-confirmed')
        with self.assertRaises(ValueError):close_undelivered(self.c,self.key,'page-A','  ')
        close_undelivered(self.c,self.key,'page-A','verified correct page and no post')
        self.assertEqual(status(self.c)['states']['blocked'],1)
        self.assertEqual(status(self.c)['reconcile_required'],0)
        with self.assertRaises(ValueError):reserve(self.c,self.key,self.h,'page-A')
    def test_schedule_receipt_not_published_earnings(self):
        seed(self.c,self.plan,'2099-12-01')
        key=next(iter(plan_items(self.plan,'2099-12-01')))['id']
        h=get(self.c,key)['digest'];approve(self.c,key,h,'page-A','review')
        reserve(self.c,key,h,'page-A',schedule=True)
        self.assertEqual(status(self.c)['reconcile_required'],1)
        confirm_schedule(self.c,key,'page-A','scheduled-123','planner verified')
        self.assertEqual(status(self.c)['scheduled_confirmed'],1)
        self.assertEqual(status(self.c)['states']['published'],0)
        self.assertEqual(status(self.c)['reconcile_required'],0)
        with self.assertRaises(ValueError):reserve(self.c,key,h,'page-A',schedule=True)
        reconcile(self.c,key,'page-A','scheduled-123','published planner verified')
        self.assertEqual(status(self.c)['scheduled_confirmed'],0)
        self.assertEqual(status(self.c)['states']['published'],1)
    def test_frozen_schedule_overdue_reconcile_pending(self):
        future='2030-01-01'
        seed(self.c,self.plan,future)
        key=next(iter(plan_items(self.plan,future)))['id']
        due=datetime.fromisoformat(json.loads(get(self.c,key)['payload'])['due_at'])
        h=get(self.c,key)['digest']
        with patch.object(outbox,'current_time',return_value=due-timedelta(seconds=1)):
            approve(self.c,key,h,'page-A','review')
            reserve(self.c,key,h,'page-A',schedule=True)
            self.assertEqual(status(self.c)['ambiguous_intents'],[key])
            confirm_schedule(self.c,key,'page-A','schedule-proof','test evidence')
            self.assertEqual(status(self.c)['scheduled_confirmed'],1)
            self.assertEqual(status(self.c)['reconcile_pending'],[])
            with self.assertRaises(ValueError):close_undelivered(self.c,key,'page-A','not published yet')
            with self.assertRaises(ValueError):close_undelivered(self.c,key,'page-A','cancelled',cancelled_schedule_receipt='other')
        with patch.object(outbox,'current_time',return_value=due):
            report=status(self.c)
            self.assertEqual(report['scheduled_confirmed'],0)
            self.assertEqual(report['reconcile_required'],1)
            self.assertEqual(report['reconcile_pending'],[key])
            self.assertEqual(report['overdue_confirmed_schedules'],[key])
            self.assertEqual(report['reconcile_details'],[{'id':key,'account':'page-A','due_at':due.isoformat(),'intent_mode':'schedule','scheduled_receipt':'schedule-proof'}])
            self.assertEqual(report['ambiguous_intents'],[])
            self.assertNotIn(key,report['due_for_review_or_execution'])
            self.assertEqual(self.c.execute('SELECT receipt FROM scheduled_posts WHERE id=?',(key,)).fetchone()[0],'schedule-proof')
            with self.assertRaises(ValueError):reserve(self.c,key,h,'page-A')
            with self.assertRaises(ValueError):reserve(self.c,key,h,'page-A',schedule=True)
            reconcile(self.c,key,'page-A','published-proof','published independently checked')
            self.assertEqual(status(self.c)['reconcile_required'],0)
            self.assertEqual(self.c.execute('SELECT receipt FROM scheduled_posts WHERE id=?',(key,)).fetchone()[0],'schedule-proof')

    def test_direct_intent_cannot_confirm_schedule(self):
        due=datetime.fromisoformat(json.loads(get(self.c,self.key)['payload'])['due_at'])
        with patch.object(outbox,'current_time',return_value=due):
            approve(self.c,self.key,self.h,'page-A','review')
            with self.assertRaises(ValueError):reserve(self.c,self.key,self.h,'page-A',schedule=True)
            reserve(self.c,self.key,self.h,'page-A')
            self.assertEqual(get(self.c,self.key)['intent_mode'],'direct')
            with self.assertRaises(ValueError):confirm_schedule(self.c,self.key,'page-A','fake','evidence')
            self.assertEqual(status(self.c)['reconcile_pending'],[self.key])

    def test_future_confirmed_cancellation_requires_matching_id(self):
        future='2099-01-01'
        seed(self.c,self.plan,future)
        key=next(iter(plan_items(self.plan,future)))['id']
        h=get(self.c,key)['digest']
        approve(self.c,key,h,'page-A','review')
        reserve(self.c,key,h,'page-A',schedule=True)
        confirm_schedule(self.c,key,'page-A','native-123','planner')
        with self.assertRaises(ValueError):close_undelivered(self.c,key,'page-A','not visible')
        close_undelivered(self.c,key,'page-A','native cancellation independently checked',cancelled_schedule_receipt='native-123')
        self.assertEqual(get(self.c,key)['state'],'blocked')
        self.assertEqual(status(self.c)['reconcile_required'],0)
        self.assertEqual(self.c.execute('SELECT receipt FROM scheduled_posts WHERE id=?',(key,)).fetchone()[0],'native-123')
        with self.assertRaises(ValueError):reserve(self.c,key,h,'page-A',schedule=True)

    def test_cross_table_receipts_rejected_both_directions(self):
        future='2099-01-01'
        seed(self.c,self.plan,future)
        first,second,third=[p['id'] for p in plan_items(self.plan,future)][:3]
        for key in (first,second,third):
            h=get(self.c,key)['digest']
            approve(self.c,key,h,'page-A','review');reserve(self.c,key,h,'page-A',schedule=True)
        confirm_schedule(self.c,first,'page-A','native-1','verified')
        with self.assertRaises(ValueError):reconcile(self.c,second,'page-A','native-1','verified')
        reconcile(self.c,second,'page-A','visible-2','verified')
        with self.assertRaises(ValueError):confirm_schedule(self.c,third,'page-A','visible-2','verified')
        with self.assertRaises(sqlite3.IntegrityError):confirm_schedule(self.c,third,'page-A','native-1','verified')
        self.assertEqual(status(self.c)['reconcile_pending'],[third])

    def test_upgrade_from_legacy_schema_with_concurrent_openings(self):
        path=Path(self.temp.name)/'old.db'
        path.touch(mode=0o600)
        legacy=outbox.SCHEMA.replace("  intent_mode TEXT CHECK(intent_mode IN ('direct','schedule')),\n","")
        c=sqlite3.connect(path)
        c.executescript(legacy)
        first,second=list(plan_items(self.plan,'2099-01-01'))[:2]
        for item in (first,second):
            c.execute("INSERT INTO drafts(id,payload,digest,state,account,approval_ref) VALUES(?,?,?,'intent','page-A','review')",(item['id'],outbox.canonical(item),outbox.digest(item)))
        c.execute("INSERT INTO scheduled_posts VALUES(?,?,?,?,?)",(first['id'],'page-A','old-native','verified','2026-01-01'))
        c.commit();c.close()
        def migrate(_):
            db=open_db(path)
            try:return get(db,first['id'])['intent_mode'],get(db,second['id'])['intent_mode'],status(db)['reconcile_pending']
            finally:db.close()
        with ThreadPoolExecutor(max_workers=8) as pool:
            self.assertEqual(list(pool.map(migrate,range(16))),[('schedule',None,[second['id']])]*16)
        migrated=open_db(path)
        try:
            with self.assertRaises(ValueError):confirm_schedule(migrated,second['id'],'page-A','unknown-native','verified')
            self.assertEqual(migrated.execute('SELECT receipt FROM scheduled_posts').fetchone()[0],'old-native')
            reconcile(migrated,second['id'],'page-A','manual-proof','verified')
        finally:migrated.close()

    def test_cli_invalid_seed_no_file_and_empty_backup_rejected(self):
        path=Path(self.temp.name)/'not-yet-created'/'pilot.db'
        invalid=Path(self.temp.name)/'invalid.json'
        plan=json.loads(self.plan.read_text());plan['days'][-1][-1]['offer']='invalid'
        invalid.write_text(json.dumps(plan))
        def cli(*args):return subprocess.run([sys.executable,'-m','runtime.organic_content','--db',str(path),*args],capture_output=True,text=True)
        self.assertNotEqual(cli('seed','--plan',str(invalid),'--start',self.start).returncode,0)
        self.assertFalse(path.exists());self.assertFalse(path.parent.exists())
        self.assertNotEqual(cli('seed','--plan',str(invalid)+'-missing','--start',self.start).returncode,0)
        self.assertFalse(path.exists())
        # Mimic a process interrupted immediately after exclusive creation.
        path.parent.mkdir();path.touch(mode=0o600)
        dest=Path(self.temp.name)/'backups'/'empty.db'
        self.assertNotEqual(cli('backup','--destination',str(dest)).returncode,0)
        self.assertFalse(dest.exists());self.assertFalse(dest.parent.exists())
        empty=open_db(path,create=True);empty.close()
        self.assertNotEqual(cli('backup','--destination',str(dest)).returncode,0)
        self.assertFalse(dest.exists());self.assertFalse(dest.parent.exists())
        self.assertEqual(cli('seed','--plan',str(self.plan),'--start',self.start).returncode,0)
        self.assertEqual(json.loads(cli('status').stdout)['states']['draft'],21)
        self.assertEqual(cli('backup','--destination',str(dest)).returncode,0)
        self.assertTrue(dest.exists())

    def test_concurrent_first_seed_cli(self):
        path=Path(self.temp.name)/'new.db'
        def seed_process(_):
            r=subprocess.run([sys.executable,'-m','runtime.organic_content','--db',str(path),'seed','--plan',str(self.plan),'--start',self.start],capture_output=True,text=True)
            return r.returncode,r.stderr
        with ThreadPoolExecutor(max_workers=8) as pool:
            results=list(pool.map(seed_process,range(16)))
        self.assertEqual(results,[(0,'')]*16)
        db=open_db(path)
        try:self.assertEqual(status(db)['states']['draft'],21)
        finally:db.close()

    def test_cli_direct_and_schedule_end_to_end(self):
        path=Path(self.temp.name)/'cli.db'
        def cli(*args,ok=True):
            r=subprocess.run([sys.executable,'-m','runtime.organic_content','--db',str(path),*args],capture_output=True,text=True)
            self.assertEqual(r.returncode==0,ok,r.stderr)
            return json.loads(r.stdout) if ok else None
        cli('seed','--plan',str(self.plan),'--start',self.start)
        cli('seed','--plan',str(self.plan),'--start','2099-01-01')
        old=self.key
        new=next(iter(plan_items(self.plan,'2099-01-01')))['id']
        for key in (old,new):
            h=cli('show','--id',key)['digest']
            cli('approve','--id',key,'--digest',h,'--account','page-A','--ref','verified')
            args=['reserve','--id',key,'--digest',h,'--account','page-A']
            if key==new:args.append('--schedule')
            cli(*args)
            cli(*args,ok=False)
        cli('confirm-schedule','--id',old,'--account','page-A','--receipt','wrong','--evidence','this was direct',ok=False)
        cli('confirm-schedule','--id',new,'--account','page-A','--receipt','native-id','--evidence','verified schedule')
        report=cli('status')
        self.assertEqual(report['scheduled_confirmed'],1)
        self.assertEqual(report['scheduled_confirmed_details'][0]['scheduled_receipt'],'native-id')
        self.assertEqual(report['scheduled_confirmed_details'][0]['account'],'page-A')
        self.assertEqual(cli('show','--id',new)['scheduled_receipt'],'native-id')
        self.assertEqual(cli('show','--id',new)['schedule_evidence'],'verified schedule')
        self.assertEqual(report['reconcile_pending'],[old])
        cli('close-undelivered','--id',new,'--account','page-A','--evidence','not published',ok=False)
        cli('close-undelivered','--id',new,'--account','page-A','--evidence','verified cancelled','--cancelled-schedule-receipt','native-id')
        cli('reconcile','--id',old,'--account','page-A','--receipt','native-id','--evidence','wrong receipt',ok=False)
        cli('reconcile','--id',old,'--account','page-A','--receipt','actual-publication','--evidence','verified')
        report=cli('status')
        self.assertEqual(report['states']['published'],1)
        self.assertEqual(report['states']['blocked'],1)
        self.assertEqual(report['reconcile_required'],0)
        self.assertIsNone(report['platform_earnings_cents'])
        self.assertIsNone(report['cash_collected_cents'])

    def test_utm_scope(self):
        items=list(plan_items(self.plan,self.start))
        self.assertEqual(len(items),21)
        for item in items:
            if item['kind']=='offer':
                self.assertIn('utm_source=facebook',item['link'])
                self.assertIn(item['id'],item['link'])
            else:self.assertIsNone(item['link'])

if __name__=='__main__':unittest.main()
