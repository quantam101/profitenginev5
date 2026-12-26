"""Authorized synthetic-only proof on the existing Already Here Atlas cluster.

Never query business collections. Never print a credential, URI, database
exception message, customer record, production receipt, or provider response.
Use only the temporary scoped repository secret on the trusted internal PR branch.
"""
from concurrent.futures import ThreadPoolExecutor
import os
from urllib.parse import urlsplit
from uuid import uuid4

from runtime.agent_impls.digest_mongo_ledger import MongoDigestLedger, CANONICAL_KEY

HOST = "profitenginev5.4ccsjgp.mongodb.net"
def main():
    uri = os.environ.get("ATLAS_PROOF_URI", "")
    try:
        parsed = urlsplit(uri)
        if parsed.scheme != "mongodb+srv" or parsed.hostname != HOST or parsed.username != "ah_digest_ledger_proof":
            print("BLOCKED: existing secret does not identify the verified cluster.")
            return 1
    except Exception:
        print("BLOCKED: invalid existing cluster configuration.")
        return 1
    db = "ah_digest_proof_20261226"
    identity = "proof_" + uuid4().hex
    day, digest_hash = "2000-01-01", "b" * 64
    receipt = {"status":"confirmed","channel":"telegram","receipt":"synthetic-atlas-proof"}
    initialized = False
    phase = 'connect/hello'
    try:
        with MongoDigestLedger(uri,db,identity) as store:
            phase = 'initialize synthetic ledger'
            store.initialize(day)
            initialized = True
        phase = 'concurrent synthetic claims'
        def attempt(_):
            with MongoDigestLedger(uri,db,identity) as store:
                return store.claim(day,digest_hash)[0]
        with ThreadPoolExecutor(max_workers=5) as pool:
            tokens = [token for token in pool.map(attempt,range(20)) if token]
        if len(tokens) != 1:
            raise RuntimeError("not exactly one durable claim")
        phase = 'reservation restart and receipt write'
        with MongoDigestLedger(uri,db,identity) as restarted:
            if restarted.claim(day,digest_hash)[0] is not None:
                raise RuntimeError("reservation lost across restart")
            restarted.complete(day,tokens[0],receipt)
        phase = 'receipt readback'
        with MongoDigestLedger(uri,db,identity) as reader:
            if reader.claim(day,digest_hash) != (None,{**receipt,"replayed":True}):
                raise RuntimeError("receipt not preserved")
        print("PASS: exact existing Atlas cluster, TLS, majority journal acknowledgement, 20 contenders, one reservation, receipt retained on reconnect. No provider called.")
    except Exception as exc:
        print("BLOCKED: Atlas proof did not pass at " + phase + " (" + type(exc).__name__ + "; numeric code=" + str(getattr(exc, "code", None)) + ").")
        return 1
    finally:
        if initialized:
            try:
                with MongoDigestLedger(uri,db,identity) as cleaner:
                    # Exact synthetic document only; never remove a prior or production record.
                    result = cleaner.collection.delete_one({"_id": CANONICAL_KEY, "ledger_id": identity})
                    if not result.acknowledged or result.deleted_count != 1:
                        raise RuntimeError("synthetic proof cleanup unconfirmed")
                    print("Synthetic proof document removed.")
            except Exception as exc:
                print("BLOCKED: isolated proof cleanup not verified (" + type(exc).__name__ + ").")
                return 1
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
