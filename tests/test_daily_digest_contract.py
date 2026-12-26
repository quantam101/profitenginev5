import json
import os
import pathlib
import subprocess
import sqlite3
from contextlib import closing
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
from unittest.mock import patch

from runtime.agent_impls import daily_digest as d

NOW = datetime(2026,12,26,tzinfo=timezone.utc)
Y = NOW - timedelta(days=1)

class Observations(unittest.TestCase):
    def test_stripe_failure_not_zero(self):
        with patch.object(d,'STRIPE_KEY','synthetic'), patch.object(d,'_stripe_get',return_value=None):
            self.assertIsNone(d.collect_revenue(Y,NOW)['gross_usd'])
    def test_stripe_confirmed_empty(self):
        with patch.object(d,'STRIPE_KEY','synthetic'), patch.object(d,'_stripe_get',return_value={'data':[],'has_more':False}):
            self.assertEqual(d.collect_revenue(Y,NOW)['gross_usd'],0)
    def test_stripe_paginate(self):
        pages=[{'data':[{'id':'one','status':'succeeded','currency':'usd','amount':100}], 'has_more':True},
               {'data':[{'id':'two','status':'succeeded','currency':'usd','amount':250}], 'has_more':False}]
        with patch.object(d,'STRIPE_KEY','synthetic'), patch.object(d,'_stripe_get',side_effect=pages) as p:
            self.assertEqual(d.collect_revenue(Y,NOW)['gross_usd'],3.5)
            self.assertEqual(p.call_args.args[1]['starting_after'],'one')
    def test_duplicate_page_rejected(self):
        page={'data':[{'id':'one','status':'succeeded','currency':'usd','amount':100}], 'has_more':True}
        with patch.object(d,'STRIPE_KEY','synthetic'), patch.object(d,'_stripe_get',return_value=page):
            self.assertIsNone(d.collect_revenue(Y,NOW)['gross_usd'])
    def test_collection_unavailable(self):
        with patch.object(d,'_get_json',return_value=None):
            self.assertIsNone(d.collect_approvals()['pending'])
            self.assertIsNone(d.collect_agent_runs(Y)['completed'])
            self.assertEqual(d.collect_proof_of_work()['status'],'unavailable')
    def test_approval_feed_not_authoritative(self):
        with patch.object(d,'_get_json',return_value=[]):
            self.assertEqual(d.collect_approvals()['status'],'observed_decision_feed')
            self.assertEqual(d.collect_agent_runs(Y)['completed'],0)
    def test_stripe_opt_out_both_scopes(self):
        with patch.object(d,'STRIPE_KEY','synthetic'), patch.object(d,'_stripe_get') as get:
            for flag in ('0','false',' NO ','off'):
                with patch.dict(os.environ,{'REVENUE_TRACK_STRIPE':flag}):
                    self.assertEqual(d.collect_revenue(Y,NOW,disable_stripe=False)['source'],'disabled')
            with patch.dict(os.environ,{'REVENUE_TRACK_STRIPE':'1'}):
                self.assertEqual(d.collect_revenue(Y,NOW,disable_stripe=True)['source'],'disabled')
            get.assert_not_called()
            self.assertIn('Stripe reporting disabled',d.build_message('day',{'source':'disabled'},{},{},{},{}))
    def test_backend_decisions_actual_shapes_and_bounded_page(self):
        rows=[{'id':str(i),'approval_id':'a','decision':'approve' if i%2 else 'veto','at':Y.isoformat()} for i in range(50)]
        for page in (rows[:2],rows):
            with patch.object(d,'_get_json',return_value=page):
                result=d.collect_approvals()
                self.assertEqual(result['total'],len(page))
                self.assertEqual(result['approved'],len(page)//2)
                self.assertEqual(result['vetoed'],len(page)//2)
                self.assertIsNone(result['pending'])
                self.assertEqual(result['bounded'],len(page)==50)
                msg=d.build_message('day',{},result,{},{},{})
                self.assertIn('Pending queue not measured',msg)
                if len(page)==50:self.assertIn('latest 50',msg)
        for malformed in ([{'state':'open'}],rows+rows[:1],rows[:1]*2):
            with patch.object(d,'_get_json',return_value=malformed):
                self.assertEqual(d.collect_approvals()['status'],'unavailable')
    def test_actual_correction_writer(self):
        from runtime.lifelong_catch_correct import LifelongCatchCorrect
        with tempfile.TemporaryDirectory() as td:
            path=pathlib.Path(td)/'corrections.jsonl'
            writer=LifelongCatchCorrect(str(path))
            with patch('runtime.lifelong_catch_correct.time.time',return_value=Y.timestamp()+1):
                writer.record('test','issue','fix')
            with patch('runtime.lifelong_catch_correct.time.time',return_value=NOW.timestamp()):
                writer.record('test','issue','fix')
            with path.open('a') as out:
                out.write(json.dumps({'at':Y.isoformat()})+'\n')
            with patch.object(d,'CORRECTIONS_PATH',str(path)):
                self.assertEqual(d.collect_catch_correct(Y),{'status':'observed','count':2})
                with path.open('a') as out:out.write('{"timestamp":true}\n')
                self.assertEqual(d.collect_catch_correct(Y)['status'],'unavailable')
    def test_telegram_wrong_destination(self):
        with patch.object(d,'TELEGRAM_TOKEN','synthetic'),patch.object(d,'TELEGRAM_CHAT_ID','123'),patch.object(d,'_post_json',return_value=(200,{'ok':True,'result':{'message_id':1,'chat':{'id':999}}})):
            self.assertEqual(d.send_telegram('synthetic')['status'],'unconfirmed')
    def test_telegram_receipt(self):
        with patch.object(d,'TELEGRAM_TOKEN','synthetic'),patch.object(d,'TELEGRAM_CHAT_ID','123'),patch.object(d,'_post_json',return_value=(200,{'ok':True,'result':{'message_id':1,'chat':{'id':123}}})):
            self.assertEqual(d.send_telegram('synthetic')['status'],'confirmed')
    def test_telegram_503_ambiguous(self):
        with patch.object(d,'TELEGRAM_TOKEN','synthetic'),patch.object(d,'TELEGRAM_CHAT_ID','123'),patch.object(d,'_post_json',return_value=(503,None)):
            self.assertEqual(d.send_telegram('synthetic')['status'],'unconfirmed')
    def test_telegram_explicit_rejection(self):
        with patch.object(d,'TELEGRAM_TOKEN','synthetic'),patch.object(d,'TELEGRAM_CHAT_ID','123'),patch.object(d,'_post_json',return_value=(400,{'ok':False,'error_code':400})):
            self.assertEqual(d.send_telegram('synthetic')['status'],'rejected')

class DurableClaim(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path=pathlib.Path(self.tmp.name)/'digest.db'
        d.initialize_ledger(self.path)
        self.env=patch.dict(os.environ,{'DIGEST_LEDGER_PATH':str(self.path),'DIGEST_SINGLE_WRITER_CONFIRMED':'1','DIGEST_EMAIL_FALLBACK_ENABLED':'1'})
        self.env.start();self.addCleanup(self.env.stop)
        for name,val in [('_utc_day_range',(Y,NOW)),('collect_revenue',{'source':'unavailable','gross_usd':None}),('collect_approvals',{'status':'unavailable'}),('collect_agent_runs',{'status':'unavailable'}),('collect_catch_correct',{'status':'unavailable'}),('collect_proof_of_work',{'status':'unavailable'})]:
            p=patch.object(d,name,return_value=val);p.start();self.addCleanup(p.stop)
    def test_delete_extra_verified_and_unexpected_mode_fails_closed(self):
        with closing(d._connect_ledger(self.path)) as conn:
            self.assertEqual(conn.execute("PRAGMA synchronous").fetchone(),(3,))
            self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone(),("delete",))
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual(conn.execute("PRAGMA journal_mode=WAL").fetchone(),("wal",))
        with patch.object(d,'send_telegram') as tg:
            self.assertEqual(d.run_digest()['status'],'unavailable')
            tg.assert_not_called()
    def test_concurrent_same_key(self):
        with patch.object(d,'send_telegram',return_value={'status':'confirmed','channel':'telegram','receipt':'1'}) as tr,patch.object(d,'send_email') as em:
            with ThreadPoolExecutor(max_workers=8) as pool:
                results=list(pool.map(lambda _:d.run_digest(),range(20)))
            self.assertEqual(tr.call_count,1)
            self.assertEqual(em.call_count,0)
            self.assertTrue(any(x['status']=='confirmed' for x in results))
            self.assertTrue(d.run_digest()['replayed'])
    def test_process_contention(self):
        script = "from pathlib import Path;from runtime.agent_impls.daily_digest import _claim;import sys;print(_claim(Path(sys.argv[1]),sys.argv[2],'synthetic')[0])"
        with ThreadPoolExecutor(max_workers=8) as pool:
            outputs=list(pool.map(lambda _:subprocess.check_output([os.sys.executable,"-c",script,str(self.path),Y.date().isoformat()],text=True).strip(),range(20)))
        self.assertEqual(outputs.count("True"),1)
        self.assertEqual(outputs.count("False"),19)
    def test_reserved_survives_restart(self):
        self.assertTrue(d._claim(self.path,Y.date().isoformat(),'different')[0])
        with patch.object(d,'send_telegram') as tg:
            self.assertEqual(d.run_digest()['status'],'unconfirmed')
            tg.assert_not_called()
    def test_no_fallback_for_ambiguity(self):
        with patch.object(d,'send_telegram',return_value={'status':'unconfirmed','channel':'telegram'}),patch.object(d,'send_email') as em:
            self.assertEqual(d.run_digest()['status'],'unconfirmed')
            em.assert_not_called()
    def test_fallback_allowed_for_rejection(self):
        with patch.object(d,'send_telegram',return_value={'status':'rejected','channel':'telegram'}),patch.object(d,'send_email',return_value={'status':'confirmed','channel':'email','receipt':'synthetic'}) as em:
            self.assertEqual(d.run_digest()['channel'],'email')
            em.assert_called_once()
    def test_no_send_without_config(self):
        with patch.dict(os.environ,{'DIGEST_SINGLE_WRITER_CONFIRMED':'0'}),patch.object(d,'send_telegram') as tg:
            self.assertEqual(d.run_digest()['status'],'not_configured')
            tg.assert_not_called()
    def test_ledger_failure_no_send(self):
        with patch.dict(os.environ,{'DIGEST_LEDGER_PATH':'relative.db'}),patch.object(d,'send_telegram') as tg:
            self.assertEqual(d.run_digest()['status'],'unavailable')
            tg.assert_not_called()
    def test_missing_ledger_never_recreated(self):
        self.path.unlink()
        with patch.object(d,'send_telegram') as tg:
            self.assertEqual(d.run_digest()['status'],'unavailable')
            self.assertFalse(self.path.exists())
            tg.assert_not_called()
    def test_initialization_does_not_overwrite(self):
        with self.assertRaises(FileExistsError):
            d.initialize_ledger(self.path)
    def test_changed_payload_cannot_replay_receipt(self):
        with patch.object(d,'send_telegram',return_value={'status':'confirmed','channel':'telegram','receipt':'1'}) as tg:
            self.assertEqual(d.run_digest()['status'],'confirmed')
            with patch.object(d,'TELEGRAM_CHAT_ID','changed'):
                self.assertEqual(d.run_digest()['status'],'unconfirmed')
            self.assertEqual(tg.call_count,1)
    def test_persist_receipt_failure_holds(self):
        with patch.object(d,'send_telegram',return_value={'status':'confirmed','channel':'telegram','receipt':'1'}) as tg,patch.object(d,'_complete',side_effect=OSError):
            self.assertEqual(d.run_digest()['status'],'unconfirmed')
            self.assertEqual(d.run_digest()['status'],'unconfirmed')
            self.assertEqual(tg.call_count,1)

class APIContract(unittest.TestCase):
    def test_authenticated_endpoint_accepts_only_receipt(self):
        from fastapi.testclient import TestClient
        from runtime.api import app
        with patch.dict(os.environ, {"PROFITENGINE_WEBHOOK_TOKEN":"synthetic-only"}):
            client = TestClient(app)
            with patch.object(d, "run_digest", return_value={"status":"unconfirmed"}) as run:
                self.assertEqual(client.post("/digest/run").status_code, 401)
                run.assert_not_called()
                r=client.post("/digest/run",headers={"Authorization":"Bearer synthetic-only"})
                self.assertEqual(r.status_code,503)
                self.assertEqual(r.json()["detail"]["status"],"unconfirmed")
                run.assert_called_once_with(disable_stripe=False)
                run.reset_mock()
                self.assertEqual(client.post("/digest/run",headers={"Authorization":"Bearer synthetic-only","X-Digest-Disable-Stripe":"1"}).status_code,503)
                run.assert_called_once_with(disable_stripe=True)
            with patch.object(d,"run_digest",return_value={"status":"confirmed","channel":"telegram"}):
                self.assertEqual(client.post("/digest/run",headers={"Authorization":"Bearer synthetic-only"}).status_code,503)
            with patch.object(d,"run_digest",return_value={"status":"confirmed","channel":"telegram","receipt":"1"}):
                r=client.post("/digest/run",headers={"Authorization":"Bearer synthetic-only"})
                self.assertEqual(r.status_code,200)
                self.assertEqual(r.json()["delivery"]["receipt"],"1")

class Workflow(unittest.TestCase):
    def test_no_success_on_503_or_non_json(self):
        import textwrap
        workflow=pathlib.Path('.github/workflows/daily-ops.yml').read_text()
        block=textwrap.dedent(workflow.split('        name: Trigger digest via runtime API\n        run: |\n',1)[1].split('\n\n  healthcheck:',1)[0])
        cases=[('503','{}',1),('401','{}',1),('200','not-json',1),('200',json.dumps({'ok':True}),1),
               ('200',json.dumps({'ok':True,'service':'profitengine-runtime','ran':'daily_digest','delivery':{'status':'confirmed','channel':'telegram','receipt':'1'}}),0)]
        for code,body,expected in cases:
            with self.subTest(code=code,body=body),tempfile.TemporaryDirectory() as td:
                p=pathlib.Path(td)/'curl'
                p.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$MOCK_ARGS"\nwhile [ "$#" -gt 0 ]; do if [ "$1" = "-o" ]; then shift; printf "%s" "$MOCK_BODY" > "$1"; fi; shift; done\nprintf "%s" "$MOCK_CODE"\n')
                p.chmod(0o700)
                env={**os.environ,'PATH':td+':'+os.environ['PATH'],'RUNTIME_BASE':'https://example.invalid','PROFITENGINE_WEBHOOK_TOKEN':'synthetic','MOCK_CODE':code,'MOCK_BODY':body,'MOCK_ARGS':str(pathlib.Path(td)/'args'),'REVENUE_TRACK_STRIPE':' OFF ','GITHUB_OUTPUT':str(pathlib.Path(td)/'output')}
                result=subprocess.run(['bash','-c',block],env=env,capture_output=True,text=True)
                self.assertEqual(result.returncode,expected,result.stdout+result.stderr)
                self.assertIn("X-Digest-Disable-Stripe: 1",(pathlib.Path(td)/"args").read_text().splitlines())
                output = pathlib.Path(td)/"output"
                self.assertEqual(output.exists(), code == "503")
                if output.exists(): self.assertEqual(output.read_text().strip(), "failover_candidate=true")
    def test_backup_job_is_explicitly_gated(self):
        import yaml
        workflow = yaml.safe_load(pathlib.Path('.github/workflows/daily-ops.yml').read_text())
        backup = workflow["jobs"]["digest-backup"]
        self.assertEqual(backup["needs"],"digest")
        for gate in ("needs.digest.result == 'failure'","needs.digest.outputs.failover_candidate == 'true'",
                     "vars.DIGEST_FAILOVER_ENABLED == '1'","vars.DIGEST_SHARED_LEDGER_VERIFIED == '1'"):
            self.assertIn(gate,backup["if"])
        self.assertEqual(backup["env"]["DIGEST_LEDGER_BACKEND"],"mongo")
        self.assertEqual(backup["env"]["DIGEST_EMAIL_FALLBACK_ENABLED"],"0")

if __name__=='__main__':unittest.main()
