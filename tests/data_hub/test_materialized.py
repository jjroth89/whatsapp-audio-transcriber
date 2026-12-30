"""Real PostgreSQL acceptance for materialized writes, paging and timeout safety."""
import json
import os
import statistics
import time
import unittest
from datetime import datetime,timedelta
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from tempfile import TemporaryDirectory
from pathlib import Path

from tests.data_hub.test_conversation_sync_service import CID,A,B,Oracle,PostgresFixture,HAS_API,proposal
from tests.data_hub.test_native_extraction import key,native_audio,AUDIO,H,live_server
from whatsapp_transcriber.data_hub.native_extraction import normalize_native
from whatsapp_transcriber.data_hub.postgres_journal import PostgresJournal,digest
from whatsapp_transcriber.data_hub.delta_artifact import RangeVerifier,validate_delta,validate_page


@unittest.skipUnless(os.environ.get("MAS_DATA_HUB_TEST_DSN"),"explicit disposable PostgreSQL test DSN required")
class MaterializedTests(PostgresFixture):
    def test_conflict_resolution_and_alias_parity(self):
        oracle=Oracle()
        def both(op):
            result=self.store.apply(CID,op)
            self.assertEqual(result,oracle.apply(CID,op))
            return result
        first=both(proposal(A,0,"first"))
        self.assertEqual(both(proposal(A,1,"alias")),first)
        with self.assertRaises(ValueError):
            self.store.apply(CID,proposal(B,1,"alias"))
        partial=proposal("01/01/2026, 10:00 - Ana: Alterado\n01/01/2026, 10:01 - Bia: Repetido",1,"partial")
        result=both(partial)
        self.assertEqual(len(result["conflict_ids"]),2)
        both({"kind":"resolve","conflict_id":result["conflict_ids"][0],"base":2,
              "action":"revise","message_id":first["new_ids"][0]})
        both({"kind":"resolve","conflict_id":result["conflict_ids"][1],"base":3,
              "action":"link","message_id":first["new_ids"][2]})
        self.assertEqual(self.store.delta(CID,0),oracle.delta(CID,0))
        with self.store.connect() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM conversation_message_version").fetchone()[0],4)
            self.assertEqual(conn.execute("SELECT count(*) FROM conversation_message").fetchone()[0],3)

    def test_5k_ops_without_replay_ceiling(self):
        oracle=Oracle()
        k=key(content=H)
        result=normalize_native("stt",native_audio())
        attempt=None
        timings=[]
        rev=0
        start=time.monotonic()
        def both(op):
            t=time.monotonic()
            got=self.store.apply(CID,op)
            timings.append(time.monotonic()-t)
            self.assertEqual(got,oracle.apply(CID,op))
            return got
        for i in range(1700):
            stamp=(datetime(2026,1,1)+timedelta(minutes=i)).strftime("%d/%m/%Y, %H:%M")
            op=proposal(stamp+" - Ana: A.opus (arquivo anexado)",rev,"import-"+str(i),date_order="dmy")
            op["observations"][0]["attachment_sha256"]=H
            imported=both(op)
            enriched=both({"kind":"enrich","request_key":"extract-"+str(i),"base":rev+1,
                "message_id":imported["new_ids"][0],"message_revision":1,
                "extraction_key":k,"result":result if attempt is None else None,
                "attempt_id":attempt})
            attempt=enriched["attempt_id"]
            expected=oracle.delta(CID,rev,rev+2)
            ack={"kind":"ack","consumer":"hermes","base":rev,"target":rev+2,"sha256":expected["sha256"]}
            self.assertEqual(both(ack),rev+2)
            rev+=2
        self.assertEqual(self.store.head(CID),3400)
        self.assertEqual(self.store.delta(CID,0,rev),oracle.delta(CID,0,rev))
        self.assertEqual(self.store.apply(CID,ack),rev)
        with self.store.connect() as conn:
            self.assertEqual(conn.execute("SELECT command_count,event_count FROM conversation WHERE id=%s",(CID,)).fetchone(),(5100,3400))
            self.assertEqual(conn.execute("SELECT count(*) FROM conversation_message").fetchone()[0],1700)
            self.assertEqual(conn.execute("SELECT count(*) FROM conversation_extraction").fetchone()[0],1)
            size=conn.execute("SELECT sum(pg_total_relation_size(c.oid)) FROM pg_class c JOIN pg_namespace n ON c.relnamespace=n.oid WHERE n.nspname=%s AND c.relkind='r'",(self.schema,)).fetchone()[0]
        early=statistics.median(timings[60:360])
        late=statistics.median(timings[-300:])
        p95=statistics.quantiles(timings,n=100)[94]
        print("WAT_BENCHMARK committed_ops=5100 events=3400 early_p50_ms=%.3f late_p50_ms=%.3f p95_ms=%.3f late_early_ratio=%.3f elapsed_s=%.2f db_bytes=%d"%
              (early*1000,late*1000,p95*1000,late/early,time.monotonic()-start,size),flush=True)
        self.assertLess(late/early,4.0,"late per-op latency should not track total command count")

    def test_paginated_range_and_ack(self):
        oracle=Oracle()
        def both(op):
            got=self.store.apply(CID,op)
            self.assertEqual(got,oracle.apply(CID,op))
            return got
        op=proposal(AUDIO)
        for row in op["observations"]:
            row["attachment_sha256"]=H
        imported=both(op)
        k=key(content=H)
        first=both({"kind":"enrich","request_key":"e1","base":1,"message_id":imported["new_ids"][0],
                    "message_revision":1,"extraction_key":k,"result":normalize_native("stt",native_audio()),"attempt_id":None})
        both({"kind":"enrich","request_key":"e2","base":2,"message_id":imported["new_ids"][1],
                    "message_revision":1,"extraction_key":k,"result":None,"attempt_id":first["attempt_id"]})
        expected=oracle.delta(CID,0,3)["sha256"]
        with RangeVerifier(CID,0) as v:
            page=self.store.delta_page(CID,0,limit=1)
            self.assertTrue(page["has_more"])
            self.assertEqual(page["range_sha256"],expected)
            v.accept(page)
            # A newer import does not alter the pinned historical range.
            both(proposal("02/01/2026, 10:00 - Ana: posterior",3,"later",date_order="dmy"))
            with self.assertRaises(ValueError):
                self.store.delta_page(CID,0,None,v.after,1)
            while not v.final:
                v.accept(self.store.delta_page(CID,0,v.target,v.after,1))
            manifest=v.finish()
        self.assertEqual((manifest["event_count"],manifest["extraction_count"]),(4,1))
        self.assertEqual(manifest["range_sha256"],expected)
        with self.assertRaises(ValueError):
            self.store.apply(CID,{"kind":"ack","consumer":"hermes","base":0,"target":3,"sha256":page["sha256"]})
        self.assertEqual(both({"kind":"ack","consumer":"hermes","base":0,"target":3,"sha256":expected}),3)
        self.assertEqual(self.store.head(CID),4)
        with RangeVerifier(CID,0,3) as v:
            p=self.store.delta_page(CID,0,3,0,1)
            v.accept(p)
            with self.assertRaises(ValueError):
                v.finish()
            bad={**self.store.delta_page(CID,0,3,v.after,1),"range_sha256":"0"*64}
            bad["sha256"]=digest({k:v for k,v in bad.items() if k!="sha256"})
            with self.assertRaises(ValueError):
                v.accept(bad)
        empty=self.store.delta_page(CID,4,4,0,1)
        with RangeVerifier(CID,4,4) as v:
            v.accept(empty)
            self.assertEqual(v.finish()["event_count"],0)

    @unittest.skipUnless(HAS_API,"FastAPI/httpx service test dependencies required")
    def test_http_pages_client_and_pool_timeouts(self):
        from fastapi.testclient import TestClient
        from whatsapp_transcriber.data_hub.conversation_sync_api import create_app,grants_from_json
        import psycopg
        self.store.apply(CID,proposal(A))
        with live_server(self.store) as (client,reader):
            with TemporaryDirectory() as td:
                manifest=reader.fetch_pages(CID,0,1,Path(td),1)
                self.assertEqual(manifest["page_count"],3)
                self.assertEqual(manifest["range_sha256"],self.store.delta(CID,0,1)["sha256"])
                self.assertFalse(manifest["acknowledged"])
                self.assertTrue((Path(td)/"range-manifest.json").is_file())
            with ThreadPoolExecutor(max_workers=8) as pool:
                self.assertEqual(list(pool.map(lambda _:reader.head(CID),range(16))),[1]*16)
        limited=PostgresJournal(self.dsn,self.schema,lock_timeout_ms=100,statement_timeout_ms=250,max_size=2)
        grants=grants_from_json(json.dumps([{"conversation_id":CID,"token_sha256":sha256(b"fixture").hexdigest(),
            "permissions":["read","import"]}]))
        path="/v1/conversations/"+CID+"/operations/import"
        headers={"Authorization":"Bearer fixture"}
        p=proposal(B,1,"locked")
        p.pop("kind")
        with TestClient(create_app(limited,grants)) as client:
            with self.store.connect() as conn:
                conn.execute("SELECT id FROM conversation WHERE id=%s FOR UPDATE",(CID,))
                response=client.post(path,json=p,headers=headers)
                self.assertEqual(response.status_code,503)
                self.assertNotIn("lock",response.text.lower())
            self.assertEqual(self.store.head(CID),1)
            with self.store.connect() as conn:
                conn.execute("CREATE FUNCTION data_hub_sleep() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN PERFORM pg_sleep(1); RETURN NEW; END; $$")
                conn.execute("CREATE TRIGGER slow_command BEFORE INSERT ON conversation_command FOR EACH ROW EXECUTE FUNCTION data_hub_sleep()")
            response=client.post(path,json=p,headers=headers)
            self.assertEqual(response.status_code,503)
            self.assertNotIn("pg_sleep",response.text)
            self.assertEqual(self.store.head(CID),1)
            with self.store.connect() as conn:
                self.assertEqual(conn.execute("SELECT count(*) FROM conversation_message").fetchone()[0],3)
                self.assertEqual(conn.execute("SELECT count(*) FROM conversation_event").fetchone()[0],3)
                conn.execute("DROP TRIGGER slow_command ON conversation_command")
            self.assertEqual(client.post(path,json=p,headers=headers).status_code,200)
        self.assertEqual(self.store.head(CID),2)


if __name__=="__main__":
    unittest.main()
