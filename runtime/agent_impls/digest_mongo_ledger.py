"""Candidate durable digest claim store for a verified shared replica set.

One pre-initialized document holds every day; claims update an existing field
atomically, with no upsert, expiration, automatic takeover, or recreation.
No message content, recipient, credential or provider token is stored.
"""
from __future__ import annotations

import re
from datetime import date
from uuid import uuid4
from urllib.parse import urlsplit, parse_qsl

from pymongo import MongoClient, ReadPreference
from pymongo.read_concern import ReadConcern
from pymongo.write_concern import WriteConcern

COLLECTION = "digest_delivery_ledger_v1"
CANONICAL_KEY = "canonical-digest-ledger-v1"
VALID_ID = re.compile(r"^[A-Za-z0-9_-]{16,80}$")
VALID_DB = re.compile(r"^[A-Za-z0-9_-]{1,48}$")
VALID_HASH = re.compile(r"^[a-f0-9]{64}$")


class MongoDigestLedger:
    def __init__(self, uri: str, db: str, ledger_id: str):
        if not uri or not VALID_DB.fullmatch(db) or not VALID_ID.fullmatch(ledger_id):
            raise ValueError("missing or invalid digest ledger configuration")
        self.id = ledger_id
        # For remote storage TLS certificate and hostname checks are mandatory.
        parsed = urlsplit(uri)
        loopback = (parsed.scheme == "mongodb" and parsed.netloc and
                    all(re.fullmatch(r"127\.0\.0\.1:[0-9]+", part)
                        for part in parsed.netloc.split(",")))
        if not loopback and parsed.scheme != "mongodb+srv":
            raise ValueError("remote ledger requires a TLS SRV URI")
        prohibited = {"tlsinsecure", "tlsallowinvalidcertificates",
                      "tlsallowinvalidhostnames"}
        for key, val in parse_qsl(parsed.query):
            if key.lower() in prohibited and val.lower() != "false":
                raise ValueError("insecure ledger TLS option")
            if not loopback and key.lower() in ("tls", "ssl") and val.lower() != "true":
                raise ValueError("remote ledger cannot disable TLS")
        tls_options = {} if loopback else {"tls": True, "tlsAllowInvalidCertificates": False,
                                           "tlsAllowInvalidHostnames": False}
        self.client = MongoClient(uri, **tls_options, serverSelectionTimeoutMS=6000,
                                  connectTimeoutMS=6000, socketTimeoutMS=12000,
                                  retryWrites=False, retryReads=False)
        self.collection = self.client[db][COLLECTION].with_options(
            write_concern=WriteConcern(w="majority", j=True, wtimeout=8000),
            read_concern=ReadConcern("majority"),
            read_preference=ReadPreference.PRIMARY)
        try:
            # Reject standalone or an unacknowledged alternate deployment.
            hello = self.client.admin.command("hello")
            if not isinstance(hello.get("setName"), str) or not hello["setName"]:
                raise ValueError("digest ledger requires a replica set")
        except Exception:
            self.close()
            raise

    def close(self):
        self.client.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    @staticmethod
    def _day(day: str) -> str:
        if date.fromisoformat(day).isoformat() != day:
            raise ValueError("invalid digest UTC day")
        return "days." + day

    def initialize(self, first_day: str) -> None:
        self._day(first_day)
        # Explicit initialization only. A prior ledger must never be replaced.
        inserted = self.collection.insert_one(
            {"_id": CANONICAL_KEY, "ledger_id": self.id, "schema": 1, "first_day": first_day, "days": {}})
        if not inserted.acknowledged:
            raise RuntimeError("ledger initialization not acknowledged")

    def claim(self, day: str, digest_hash: str) -> tuple[str | None, dict]:
        field = self._day(day)
        if not VALID_HASH.fullmatch(digest_hash):
            raise ValueError("bad digest hash")
        token = uuid4().hex
        result = self.collection.update_one(
            {"_id": CANONICAL_KEY, "ledger_id": self.id, "schema": 1, "first_day": {"$lte": day},
             "days": {"$type": "object"}, field: {"$exists": False}},
            {"$set": {field: {"payload_hash": digest_hash, "state": "reserved",
                              "claim_token": token}}}, upsert=False)
        if not result.acknowledged:
            raise RuntimeError("claim not acknowledged")
        if result.modified_count == 1:
            return token, {}
        # Never infer a successful claim from a read after an ambiguous write.
        row = self.collection.find_one({"_id": CANONICAL_KEY, "ledger_id": self.id, "schema": 1},
                                       {"first_day": 1, field: 1})
        if not row or not isinstance(row.get("first_day"), str) or row["first_day"] > day:
            raise RuntimeError("ledger missing, wrong schema or before cutover")
        prior = row.get("days", {}).get(day)
        if isinstance(prior, dict) and prior.get("state") == "confirmed" and prior.get("payload_hash") == digest_hash:
            from .daily_digest import confirmed_receipt
            receipt = prior.get("result")
            if confirmed_receipt(receipt):
                return None, {**receipt, "replayed": True}
        return None, {"status": "unconfirmed", "reason": "existing_intent_requires_reconciliation"}

    def complete(self, day: str, token: str, receipt: dict) -> None:
        field = self._day(day)
        if not isinstance(token, str) or not token:
            raise ValueError("missing claim token")
        # Claim token fences stale writers. No overwrite or upsert.
        result = self.collection.update_one(
            {"_id": CANONICAL_KEY, "ledger_id": self.id, "schema": 1, field + ".state": "reserved",
             field + ".claim_token": token},
            {"$set": {field + ".state": receipt["status"],
                      field + ".result": receipt}}, upsert=False)
        if not result.acknowledged or result.modified_count != 1:
            raise RuntimeError("claim no longer reserved or receipt not acknowledged")
