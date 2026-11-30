"""Extraction cache and native local-worker boundary tests (synthetic only)."""
import json
import os
import socket
import tempfile
import threading
import time
import unittest
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path
from contextlib import contextmanager

from tests.data_hub.test_conversation_sync_service import CID, OTHER, PostgresFixture, HAS_API, proposal
from whatsapp_transcriber.data_hub.ledger import Ledger
from whatsapp_transcriber.data_hub.windowed_reconciliation import parse_observations
from whatsapp_transcriber.data_hub.extraction_cache import ExtractionKey
from whatsapp_transcriber.data_hub.native_extraction import normalize_native, normalize_result
from whatsapp_transcriber.data_hub.postgres_journal import digest
from whatsapp_transcriber.data_hub.delta_artifact import validate_delta, render_markdown
from whatsapp_transcriber.data_hub.client import Client, prepare, sha256_file
from whatsapp_transcriber.data_hub.local_extract import process_pending

H = "a" * 64
AUDIO = "01/01/2026, 10:00 - Ana: A.opus (arquivo anexado)\n01/01/2026, 10:01 - Ana: B.opus (arquivo anexado)"
OCR = "01/01/2026, 10:00 - Ana: Medicao.pdf (arquivo anexado)"


def key(cid=CID, content=H, kind="stt", settings=None):
    return asdict(ExtractionKey.make(cid, content, kind, "synthetic", "1",
        "fixture-model", "pt", settings or {"beam": 5}))


def native_audio(text="Não iniciar pagamento."):
    return {"text": text, "duration": 2.0, "language": "pt", "confidence": .99,
        "engine": "fixture", "alerts": [], "segments": [
            {"start": 0.0, "end": 2.0, "text": text, "avg_logprob": -.1,
             "no_speech_prob": .01, "words": [{"start": 0.0,"end": .4,"word":"Não","probability":.99}]}]}


def native_pdf(partial=True):
    pages = [{"page":1,"status":"extracted","method":"pdf_native","text":"Multa de R$ 2.375,19."}]
    pages.append({"page":2,"status":"failed","method":"rapidocr","text":"","error":"SyntheticPageFailure"} if partial else
                 {"page":2,"status":"extracted","method":"rapidocr","text":"Retenção de 5%."})
    return {"status":"failed" if partial else "extracted", "method":"pdf_native",
            "text":"\n\n".join(p["text"] for p in pages if p["text"]), "pages":pages,"truncated":False}


class ConversationLedgerTests(unittest.TestCase):
    def test_cache_link_and_standalone_later_delta(self):
        ledger = Ledger(CID)
        receipt = ledger.commit_import("a",0,parse_observations(AUDIO,{1:H,2:H}))
        self.assertEqual(receipt.accepted, ((1,receipt.new_ids[0],1),(2,receipt.new_ids[1],1)))
        k = key()
        result = normalize_native("stt",native_audio())
        first = ledger.enrich("e1",1,receipt.new_ids[0],1,k,result)
        self.assertEqual(first["target"],2)
        hit = ledger.cache_lookup(digest(k))
        self.assertTrue(hit["hit"])
        second = ledger.enrich("e2",2,receipt.new_ids[1],1,k,attempt_id=hit["attempt"]["attempt_id"])
        self.assertEqual(second["attempt_id"],first["attempt_id"])
        self.assertEqual(len(ledger.extraction_records),1)
        d = ledger.delta(2,3)
        data = validate_delta({n:getattr(d,n) for n in ("base","target","body","sha256")})
        self.assertEqual(len(data["events"]),1)
        self.assertEqual(len(data["extractions"]),1)
        self.assertEqual(data["extractions"][0]["result"]["payload"]["segments"][0]["words"][0]["word"],"Não")
        self.assertEqual(ledger.enrich("e2",2,receipt.new_ids[1],1,k,attempt_id=first["attempt_id"]),second)
        self.assertEqual(ledger.ack("hermes",0,3,ledger.delta(0,3).sha256),3)

    def test_partial_evidence_retained_then_success_and_scope_validation(self):
        ledger = Ledger(CID)
        rec = ledger.commit_import("a",0,parse_observations(OCR,{1:H}))
        mid = rec.new_ids[0]
        k = key(kind="ocr")
        first = ledger.enrich("p",1,mid,1,k,normalize_native("ocr",native_pdf()))
        self.assertEqual(first["status"],"partial")
        self.assertFalse(ledger.cache_lookup(digest(k))["hit"])
        second = ledger.enrich("s",2,mid,1,k,normalize_native("ocr",native_pdf(False)))
        self.assertEqual(second["status"],"success")
        self.assertEqual(len(ledger.extraction_records),2)
        self.assertEqual(ledger.cache_lookup(digest(k))["attempt"]["attempt_id"],second["attempt_id"])
        with self.assertRaises(ValueError):
            ledger.enrich("wrong",3,mid,1,key(OTHER,kind="ocr"),normalize_native("ocr",native_pdf(False)))
        with self.assertRaises(ValueError):
            ledger.enrich("stale",3,mid,2,k,attempt_id=second["attempt_id"])
        with self.assertRaises(ValueError):
            ledger.enrich("hash",3,mid,1,key(content="b"*64,kind="ocr"),normalize_native("ocr",native_pdf(False)))
        self.assertEqual(ledger.revision,3)

    def test_reject_original_fields_and_claimed_success(self):
        raw = native_audio()
        raw["original"] = "YWJj"
        with self.assertRaises(ValueError):
            normalize_native("stt",raw)
        with self.assertRaises(ValueError):
            normalize_result("ocr",{"status":"success","payload":native_pdf()})
        bad = native_audio()
        bad["segments"][0]["words"][0]["word"] = b"binary"
        with self.assertRaises(ValueError):
            normalize_native("stt",bad)


@contextmanager
def live_server(store):
    import uvicorn
    from whatsapp_transcriber.data_hub.conversation_sync_api import create_app, grants_from_json
    grants = grants_from_json(json.dumps([
        {"conversation_id":CID,"token_sha256":sha256(b"fixture-worker").hexdigest(),
         "permissions":["read","import","cache","enrich"]},
        {"conversation_id":CID,"token_sha256":sha256(b"fixture-reader").hexdigest(),"permissions":["read"]}]))
    sock = socket.socket()
    sock.bind(("127.0.0.1",0))
    sock.listen(16)
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(create_app(store,grants),log_level="critical",access_log=False,lifespan="off"))
    thread = threading.Thread(target=server.run,kwargs={"sockets":[sock]},daemon=True)
    thread.start()
    try:
        deadline = time.monotonic()+10
        while not server.started and thread.is_alive() and time.monotonic()<deadline:
            time.sleep(.02)
        if not server.started:
            raise RuntimeError("HTTP server did not start")
        yield Client(f"http://127.0.0.1:{port}","fixture-worker"), Client(f"http://127.0.0.1:{port}","fixture-reader")
    finally:
        server.should_exit=True
        thread.join(10)
        sock.close()
        if thread.is_alive():
            raise RuntimeError("HTTP server did not stop")


class FixtureProcessors:
    def __init__(self):
        self.calls = 0

    def key_for(self,cid,row):
        kind = "ocr" if row["attachment_type"] == "document" else "stt"
        return key(cid,row["attachment_sha256"],kind)

    def compute(self,k,path):
        self.calls += 1
        if k["kind"] == "ocr":
            # Actual released native-PDF path; OCR engine must not be needed.
            from whatsapp_transcriber.ocr import extract_media_text
            def no_ocr(_):
                raise AssertionError("unexpected raster OCR in native PDF fixture")
            return normalize_native("ocr",extract_media_text(path,no_ocr))
        return normalize_native("stt",native_audio())


@unittest.skipUnless(os.environ.get("MAS_DATA_HUB_TEST_DSN") and HAS_API,"disposable PostgreSQL and HTTP dependencies required")
class DurableExtractionTests(PostgresFixture):
    def test_local_worker_cache_reuse_and_native_pdf_through_http(self):
        import pypdf
        from pypdf.generic import DictionaryObject, NameObject, DecodedStreamObject
        from whatsapp_transcriber.data_hub.postgres_journal import PostgresJournal
        with tempfile.TemporaryDirectory() as td:
            root=Path(td)
            original=b"\x00synthetic audio bytes\xff"
            (root/"A.opus").write_bytes(original)
            (root/"B.opus").write_bytes(original)
            (root/"C.opus").write_bytes(original)
            writer=pypdf.PdfWriter()
            page=writer.add_blank_page(width=300,height=200)
            font=DictionaryObject({NameObject("/Type"):NameObject("/Font"),NameObject("/Subtype"):NameObject("/Type1"),
                                   NameObject("/BaseFont"):NameObject("/Helvetica")})
            page[NameObject("/Resources")]=DictionaryObject({NameObject("/Font"):DictionaryObject({NameObject("/F1"):font})})
            stream=DecodedStreamObject()
            stream.set_data(b"BT /F1 12 Tf 20 150 Td (Multa de R$ 2.375,19.) Tj ET")
            page[NameObject("/Contents")]=writer._add_object(stream)
            with (root/"Medicao.pdf").open("wb") as out:
                writer.write(out)
            chat=root/"_chat.txt"
            text=AUDIO+"\n01/01/2026, 10:02 - Ana: Medicao.pdf (arquivo anexado)"
            chat.write_text(text,encoding="utf-8")
            p=FixtureProcessors()
            with live_server(self.store) as (client,reader):
                pending=prepare(CID,client.head(CID),chat,root)
                counts=process_pending(client,pending,root,root/"stage",p)
                self.assertEqual((counts["computed"],counts["cache_hits"],counts["success"],p.calls),(2,1,3,2))
                first_head=client.head(CID)
                self.assertEqual(first_head,4)
                self.assertEqual(process_pending(client,pending,root,root/"stage",p)["computed"],0)
                self.assertEqual(client.head(CID),first_head)
                self.assertEqual(p.calls,2)
                full=validate_delta(reader.delta(CID,0))
                self.assertEqual(len(full["extractions"]),2)
                self.assertIn("2.375,19",render_markdown(reader.delta(CID,0)))
                self.assertNotIn("synthetic audio bytes",json.dumps(full))
                with self.assertRaises(RuntimeError):
                    reader.cache(CID,key(content=sha256_file(root/"A.opus")))
            # Reopen DB and use a fresh HTTP worker and stage. New occurrence, same bytes.
            reopened=PostgresJournal(self.dsn,self.schema)
            self.addCleanup(reopened.close)
            with live_server(reopened) as (client,reader):
                chat.write_text(text+"\n01/01/2026, 10:03 - Ana: C.opus (arquivo anexado)",encoding="utf-8")
                p2=FixtureProcessors()
                pending2=prepare(CID,client.head(CID),chat,root)
                counts2=process_pending(client,pending2,root,root/"stage2",p2)
                self.assertEqual(p2.calls,0)
                self.assertEqual(counts2["cache_hits"],4)
                d=validate_delta(reader.delta(CID,first_head))
                self.assertEqual([e["kind"] for e in d["events"]],["new","enrichment"])
                self.assertEqual(len(d["extractions"]),1)
                self.assertIn("C.opus",render_markdown(reader.delta(CID,first_head)))
                self.assertNotIn("Medicao.pdf",render_markdown(reader.delta(CID,first_head)))
                message_id=d["events"][0]["payload"]["message_id"]
                history=reader.request(CID,"messages/"+message_id)
                self.assertEqual(history["sha256"],digest(history["body"]))
                self.assertEqual([e["kind"] for e in history["body"]["events"]],["new","enrichment"])
                self.assertEqual(len(history["body"]["extractions"]),1)
                with self.assertRaises(RuntimeError):
                    reader.request(OTHER,"messages/"+message_id)
            with reopened.connect() as conn:
                self.assertEqual(conn.execute("SELECT count(*) FROM conversation_extraction").fetchone()[0],2)
                self.assertEqual(conn.execute("SELECT count(*) FROM conversation_event WHERE kind='enrichment'").fetchone()[0],4)


if __name__=="__main__":
    unittest.main()
