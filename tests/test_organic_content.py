import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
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
    def test_utm_scope(self):
        items=list(plan_items(self.plan,self.start))
        self.assertEqual(len(items),21)
        for item in items:
            if item['kind']=='offer':
                self.assertIn('utm_source=facebook',item['link'])
                self.assertIn(item['id'],item['link'])
            else:self.assertIsNone(item['link'])

if __name__=='__main__':unittest.main()
