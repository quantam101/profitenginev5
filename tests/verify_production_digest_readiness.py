"""Strictly read-only production configuration check; no provider messages.

Uses already configured encrypted repository credentials inside this job.
Never prints response bodies, tokens, recipient IDs, URIs, or exception messages.
"""
import http.client
import hmac
import json
import os
import re
import ssl
import sys
from urllib.parse import urlencode, urlsplit
from runtime.agent_impls.digest_mongo_ledger import MongoDigestLedger, CANONICAL_KEY

PRIMARY="srv-d99qe21o3t8c73fq2n2g"
SECONDARY="srv-d9a1729o3t8c73855n70"
HOST="profitenginev5.4ccsjgp.mongodb.net"
DB="ah_digest_ledger"
IDENTITY="ah-digest-prod-20261226-v1-b1f31d4"
RUNTIME="https://profitengine-runtime.onrender.com"

def get(host,path,headers=None):
    # Fixed official host, TLS and no redirects. No response bodies on failures.
    con=http.client.HTTPSConnection(host,timeout=20,context=ssl.create_default_context())
    try:
        con.request("GET",path,headers=headers or {})
        r=con.getresponse()
        raw=r.read(1_000_001)
        if len(raw)>1_000_000: raise ValueError("oversized response")
        if r.status!=200:return r.status,None
        return r.status,json.loads(raw)
    finally:con.close()

def main():
    phase="repository ledger configuration"
    try:
        uri=os.environ["DIGEST_MONGO_LEDGER_URI"]
        cfg=urlsplit(uri)
        assert cfg.scheme=="mongodb+srv" and cfg.hostname==HOST and cfg.username=="ah_digest_runtime_service"
        assert os.environ["DIGEST_MONGO_LEDGER_DB"]==DB
        assert os.environ["DIGEST_MONGO_LEDGER_ID"]==IDENTITY
        assert os.environ["DIGEST_SHARED_LEDGER_VERIFIED"]=="0"
        assert os.environ["DIGEST_FAILOVER_ENABLED"]=="0"
        phase="live production marker (majority read)"
        with MongoDigestLedger(uri,DB,IDENTITY) as store:
            row=store.collection.find_one({"_id":CANONICAL_KEY,"ledger_id":IDENTITY,"schema":1})
            assert row and row["first_day"]=="2026-12-26" and row["days"]=={}
        print("PASS: scoped production credential, exact TLS cluster, majority-read canonical identity, correct cutover day, no delivery records.")
        phase="Render API auth and scoped environment comparison"
        hdr={"Authorization":"Bearer "+os.environ["RENDER_API_KEY"],"Accept":"application/json"}
        def env(service,key):
            status,data=get("api.render.com",f"/v1/services/{service}/env-vars/{key}",hdr)
            if status!=200:
                print("Render environment retrieval status:",status,"for",key)
                raise RuntimeError
            if isinstance(data,dict) and "envVar" in data:data=data["envVar"]
            assert isinstance(data,dict) and data.get("key")==key and isinstance(data.get("value"),str)
            return data["value"]
        for key,value in (
            ("DIGEST_MONGO_LEDGER_URI",uri),("DIGEST_MONGO_LEDGER_DB",DB),
            ("DIGEST_MONGO_LEDGER_ID",IDENTITY),("DIGEST_LEDGER_BACKEND","mongo"),
            ("DIGEST_SHARED_LEDGER_VERIFIED","0"),("DIGEST_EMAIL_FALLBACK_ENABLED","0"),
            ("TELEGRAM_BOT_TOKEN",os.environ["TELEGRAM_BOT_TOKEN"]),
            ("TELEGRAM_CHAT_ID",os.environ["TELEGRAM_CHAT_ID"]),
            ("PROFITENGINE_WEBHOOK_TOKEN",os.environ["PROFITENGINE_WEBHOOK_TOKEN"])):
            phase="Render/GitHub comparison: "+key
            assert hmac.compare_digest(env(PRIMARY,key),value)
        phase="secondary sender fenced"
        st,data=get("api.render.com",f"/v1/services/{SECONDARY}/env-vars/DIGEST_SHARED_LEDGER_VERIFIED",hdr)
        assert st==404 or (st==200 and isinstance(data,dict) and data.get("value")=="0")
        assert os.environ["RUNTIME_API_URL"].rstrip("/")==RUNTIME
        print("PASS: primary and backup use exactly the same production URI, identity, bot, recipient and primary auth; both delivery gates remain off and secondary is fenced.")
        phase="Telegram provider read-only verification"
        bot=os.environ["TELEGRAM_BOT_TOKEN"]; chat=os.environ["TELEGRAM_CHAT_ID"]
        assert re.fullmatch(r"\d+:[A-Za-z0-9_-]{20,}",bot) and re.fullmatch(r"-?\d+",chat)
        status,me=get("api.telegram.org",f"/bot{bot}/getMe")
        if status!=200:print("Telegram getMe HTTP",status)
        assert status==200 and me.get("ok") is True and me.get("result",{}).get("is_bot") is True
        status,result=get("api.telegram.org",f"/bot{bot}/getChat?"+urlencode({"chat_id":chat}))
        if status!=200:print("Telegram getChat HTTP",status)
        assert status==200 and result.get("ok") is True and str(result.get("result",{}).get("id"))==chat
        print("PASS: same existing Telegram bot and configured destination accepted by provider; no message sent.")
    except Exception as e:
        print(f"BLOCKED: {phase} ({type(e).__name__}; numeric code={getattr(e,'code',None)}).")
        return 1
    return 0

if __name__=="__main__":
    sys.exit(main())
