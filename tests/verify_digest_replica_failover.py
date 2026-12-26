"""CI-only loss-of-primary proof. Never run on remote/customer infrastructure."""
from __future__ import annotations
import os
import subprocess
import time
from uuid import uuid4
from pymongo import MongoClient
from runtime.agent_impls.digest_mongo_ledger import MongoDigestLedger

URI = "mongodb://127.0.0.1:27081,127.0.0.1:27082,127.0.0.1:27083/?replicaSet=ah_digest_test"
if os.environ.get("DIGEST_TEST_MONGO_URI") != URI or os.environ.get("CI") != "true":
    raise SystemExit("refusing non-CI replica failover test")
db = "digest_test_" + uuid4().hex
identity = "test_" + uuid4().hex
day1, day2 = "2026-12-25", "2026-12-26"
h = "a" * 64
receipt = {"status":"confirmed","channel":"telegram","receipt":"synthetic-123"}
with MongoDigestLedger(URI,db,identity) as old:
    old.initialize(day1)
    token, _ = old.claim(day1,h)
    assert token
    old.complete(day1,token,receipt)
    reserved, _ = old.claim(day2,h)
    assert reserved
    primary = old.client.primary
    assert primary and primary[0] == "127.0.0.1" and primary[1] in (27081,27082,27083)
    port = primary[1]
# Stop exactly the isolated, locally named fixture primary.
subprocess.run(["docker","stop","ah-digest-"+str(port)],check=True,stdout=subprocess.DEVNULL)
with MongoClient(URI,serverSelectionTimeoutMS=45000) as c:
    c.admin.command("ping")
    assert c.primary and c.primary[1] != port, "no new primary elected"
    print("New primary elected after old primary was stopped.")
with MongoDigestLedger(URI,db,identity) as new:
    assert new.claim(day1,h) == (None,{**receipt,"replayed":True})
    held = new.claim(day2,h)
    assert held[0] is None and held[1]["status"] == "unconfirmed"
    new.complete(day2,reserved,receipt)
    assert new.claim(day2,h)[1]["replayed"]
    # A further host switch must not permit an old claim to overwrite a receipt.
    try:
        new.complete(day1,token,{"status":"rejected","channel":"telegram"})
    except RuntimeError:
        pass
    else:
        raise AssertionError("stale writer overwrote a confirmed receipt")
    new.client.drop_database(db)
print("PASS: majority-confirmed receipt retained, outstanding reservation held, stale writer rejected.")
