"""Live replica-set test; only an explicitly isolated local cluster is accepted."""
from __future__ import annotations
import hashlib
import os
from concurrent.futures import ThreadPoolExecutor
import subprocess
import sys
import unittest
from unittest.mock import patch
from uuid import uuid4
from pymongo.errors import DuplicateKeyError
from runtime.agent_impls import daily_digest as d
from runtime.agent_impls.digest_mongo_ledger import MongoDigestLedger, CANONICAL_KEY

URI = os.getenv("DIGEST_TEST_MONGO_URI", "")
DAY = "2026-12-25"
HASH = hashlib.sha256(b"sample").hexdigest()
RECEIPT = {"status":"confirmed","channel":"telegram","receipt":"synthetic"}
@unittest.skipUnless(URI, "isolated local replica set not configured")
class SharedStore(unittest.TestCase):
    def setUp(self):
        # Never let these destructive synthetic tests run against a live remote DB.
        if not URI.startswith("mongodb://127.0.0.1:") or any(
            not item.startswith("127.0.0.1:") for item in URI[len("mongodb://"):].split("/")[0].split(",")
        ):
            self.fail("only loopback replica-set fixture allowed")
        self.db = "digest_test_" + uuid4().hex
        self.id = "test_" + uuid4().hex
        self.store = MongoDigestLedger(URI,self.db,self.id)
        self.addCleanup(self.store.close)
        self.addCleanup(self.store.client.drop_database,self.db)
        self.store.initialize(DAY)
    def test_20_process_claim_and_restart(self):
        script = """from runtime.agent_impls.digest_mongo_ledger import MongoDigestLedger
import sys
with MongoDigestLedger(*sys.argv[1:4]) as s:
 print(s.claim(sys.argv[4],sys.argv[5])[0] or 'held')
"""
        def worker(_):
            return subprocess.check_output([sys.executable,"-c",script,URI,self.db,self.id,DAY,HASH],text=True,timeout=45).strip()
        with ThreadPoolExecutor(max_workers=8) as pool:
            results=list(pool.map(worker,range(20)))
        tokens=[x for x in results if x!="held"]
        self.assertEqual(len(tokens),1)
        with MongoDigestLedger(URI,self.db,self.id) as restarted:
            self.assertIsNone(restarted.claim(DAY,HASH)[0])
            with self.assertRaises(RuntimeError):
                restarted.complete(DAY,"wrong-token",RECEIPT)
            restarted.complete(DAY,tokens[0],RECEIPT)
            self.assertEqual(restarted.claim(DAY,HASH)[1],{**RECEIPT,"replayed":True})
            self.assertEqual(restarted.claim(DAY,"f"*64)[1]["status"],"unconfirmed")
    def test_identity_cutover_and_missing_doc(self):
        with self.assertRaises(DuplicateKeyError):
            self.store.initialize(DAY)
        with MongoDigestLedger(URI,self.db,"another_identity_123456") as wrong:
            with self.assertRaises(DuplicateKeyError):
                wrong.initialize(DAY)
            with self.assertRaises(RuntimeError):
                wrong.claim(DAY,HASH)
        with self.assertRaises(RuntimeError):
            self.store.claim("2026-12-24",HASH)
        self.store.collection.delete_one({"_id":CANONICAL_KEY})
        with self.assertRaises(RuntimeError):
            self.store.claim(DAY,HASH)
        self.assertEqual(self.store.collection.count_documents({}),0)
    def test_actual_digest_entrypoint_no_duplicate(self):
        env={"DIGEST_LEDGER_BACKEND":"mongo","DIGEST_MONGO_LEDGER_URI":URI,
             "DIGEST_MONGO_LEDGER_DB":self.db,"DIGEST_MONGO_LEDGER_ID":self.id,
             "DIGEST_SHARED_LEDGER_VERIFIED":"1","DIGEST_LEDGER_PATH":""}
        from datetime import datetime, timezone
        y=datetime(2026,12,25,tzinfo=timezone.utc)
        today=datetime(2026,12,26,tzinfo=timezone.utc)
        with patch.dict(os.environ,env),patch.object(d,"_utc_day_range",return_value=(y,today)),patch.object(d,"build_message",return_value="synthetic"),patch.object(d,"collect_revenue",return_value={}),patch.object(d,"collect_approvals",return_value={}),patch.object(d,"collect_agent_runs",return_value={}),patch.object(d,"collect_catch_correct",return_value={}),patch.object(d,"collect_proof_of_work",return_value={}),patch.object(d,"send_telegram",return_value=RECEIPT) as sender:
            with ThreadPoolExecutor(max_workers=8) as pool:
                results=list(pool.map(lambda _:d.run_digest(),range(20)))
            self.assertEqual(sender.call_count,1)
            self.assertTrue(any(x["status"]=="confirmed" for x in results))
            self.assertTrue(d.run_digest()["replayed"])
            with patch.dict(os.environ,{"DIGEST_LEDGER_PATH":"/tmp/not-used"}):
                self.assertEqual(d.run_digest()["status"],"not_configured")
            self.assertEqual(sender.call_count,1)

if __name__ == "__main__":
    unittest.main()
