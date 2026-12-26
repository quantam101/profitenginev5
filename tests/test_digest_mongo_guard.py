"""Local contract tests for fail-closed production entry point; no database or network."""
from __future__ import annotations
import os
import unittest
from datetime import datetime, timezone, timedelta
from unittest.mock import MagicMock, patch
from pymongo.errors import AutoReconnect
from runtime.agent_impls import daily_digest as d
from runtime.agent_impls.digest_mongo_ledger import MongoDigestLedger, CANONICAL_KEY

class MongoGuard(unittest.TestCase):
    def setUp(self):
        self.env=patch.dict(os.environ,{"DIGEST_LEDGER_BACKEND":"mongo","DIGEST_MONGO_LEDGER_URI":"synthetic",
            "DIGEST_MONGO_LEDGER_DB":"synthetic","DIGEST_MONGO_LEDGER_ID":"synthetic_identity_1","DIGEST_SHARED_LEDGER_VERIFIED":"1","DIGEST_LEDGER_PATH":""})
        self.env.start();self.addCleanup(self.env.stop)
        today=datetime(2026,12,26,tzinfo=timezone.utc)
        for name,val in [('_utc_day_range',(today-timedelta(days=1),today)),('collect_revenue',{}),('collect_approvals',{}),('collect_agent_runs',{}),('collect_catch_correct',{}),('collect_proof_of_work',{}),('build_message','synthetic')]:
            p=patch.object(d,name,return_value=val);p.start();self.addCleanup(p.stop)
    def test_ambiguous_claim_never_sends(self):
        ledger=MagicMock()
        ledger.claim.side_effect=AutoReconnect("synthetic lost response")
        with patch.object(d,"_mongo_ledger",return_value=ledger),patch.object(d,"send_telegram") as tg:
            self.assertEqual(d.run_digest()["status"],"unavailable")
            tg.assert_not_called()
            ledger.close.assert_called_once()
    def test_receipt_write_error_does_not_retry(self):
        ledger=MagicMock()
        ledger.claim.side_effect=[("claim",{}),(None,{"status":"unconfirmed"})]
        ledger.complete.side_effect=AutoReconnect("synthetic lost response")
        receipt={"status":"confirmed","channel":"telegram","receipt":"mock"}
        with patch.object(d,"_mongo_ledger",return_value=ledger),patch.object(d,"send_telegram",return_value=receipt) as tg:
            self.assertEqual(d.run_digest()["status"],"unconfirmed")
            self.assertEqual(d.run_digest()["status"],"unconfirmed")
            tg.assert_called_once()
    def test_config_must_be_verified_and_exclusive(self):
        for env in ({"DIGEST_SHARED_LEDGER_VERIFIED":"0"},{"DIGEST_LEDGER_PATH":"/var/data/digest.db"},{"DIGEST_MONGO_LEDGER_ID":""},{"DIGEST_LEDGER_BACKEND":"sqlite","DIGEST_SINGLE_WRITER_CONFIRMED":"1","DIGEST_LEDGER_PATH":"/var/data/digest.db"}):
            with patch.dict(os.environ,env),patch.object(d,"_mongo_ledger") as store,patch.object(d,"send_telegram") as tg:
                self.assertEqual(d.run_digest()["status"],"not_configured")
                store.assert_not_called()
                tg.assert_not_called()
    def test_no_upsert_and_majority_journal(self):
        with patch("runtime.agent_impls.digest_mongo_ledger.MongoClient") as cli:
            client=cli.return_value
            client.admin.command.return_value={"setName":"rs"}
            s=MongoDigestLedger("mongodb+srv://example.invalid","synthetic","synthetic_identity_1")
            coll=s.collection
            kwargs=client.__getitem__.return_value.__getitem__.return_value.with_options.call_args.kwargs
            self.assertEqual(kwargs["write_concern"].document["w"],"majority")
            self.assertIs(kwargs["write_concern"].document["j"],True)
            self.assertEqual(kwargs["read_concern"].level,"majority")
            coll.update_one.return_value.acknowledged=True
            coll.update_one.return_value.modified_count=1
            token,_=s.claim("2026-12-25","a"*64)
            self.assertTrue(token)
            query,update=coll.update_one.call_args.args
            self.assertEqual(query["_id"],CANONICAL_KEY)
            self.assertEqual(query["ledger_id"],s.id)
            self.assertFalse(coll.update_one.call_args.kwargs["upsert"])
            self.assertEqual(query["days.2026-12-25"],{"$exists":False})
            self.assertEqual(update["$set"]["days.2026-12-25"]["claim_token"],token)
            s.complete("2026-12-25",token,{"status":"confirmed","channel":"telegram","receipt":"mock"})
            self.assertEqual(coll.update_one.call_args.args[0]["days.2026-12-25.claim_token"],token)
            self.assertFalse(coll.update_one.call_args.kwargs["upsert"])
    def test_remote_tls_required(self):
        for uri in ("mongodb://example.invalid:27017", "mongodb+srv://example.invalid/?tls=false",
                    "mongodb+srv://example.invalid/?tlsAllowInvalidCertificates=true",
                    "mongodb+srv://example.invalid/?tlsAllowInvalidHostnames=true"):
            with patch("runtime.agent_impls.digest_mongo_ledger.MongoClient") as cli:
                with self.assertRaises(ValueError):
                    MongoDigestLedger(uri,"synthetic","synthetic_identity_1")
                cli.assert_not_called()

    def test_standalone_rejected(self):
        with patch("runtime.agent_impls.digest_mongo_ledger.MongoClient") as cli:
            cli.return_value.admin.command.return_value={"ok":1}
            with self.assertRaises(ValueError):
                MongoDigestLedger("mongodb+srv://example.invalid","synthetic","synthetic_identity_1")
            cli.return_value.close.assert_called_once()

if __name__=="__main__":
    unittest.main()
