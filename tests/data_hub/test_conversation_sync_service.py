"""Service-boundary tests; real PostgreSQL tests require explicit MAS_DATA_HUB_TEST_DSN."""
import json
import os
import sys
import tempfile
import unittest
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path
from uuid import uuid4


from whatsapp_transcriber.data_hub.windowed_reconciliation import parse_observations, PARSER_PROJECTION
from whatsapp_transcriber.data_hub.ledger import Ledger
from whatsapp_transcriber.data_hub.postgres_journal import normalized_operation, execute, PostgresJournal
from whatsapp_transcriber.data_hub.delta_artifact import validate_delta, render_markdown
from whatsapp_transcriber.data_hub.client import prepare, write_once

CID = "12345678-1234-5678-1234-567812345678"
OTHER = "87654321-4321-8765-4321-876543218765"


def proposal(text, base=0, request_key="import-1", *, date_order=None):
    return {"kind": "import", "base": base, "request_key": request_key,
            "source_sha256": sha256(text.encode()).hexdigest(),
            "projection": PARSER_PROJECTION,
            "observations": [asdict(row) for row in parse_observations(text, date_order=date_order)]}


A = "01/01/2026, 10:00 - Ana: Primeiro\n01/01/2026, 10:01 - Bia: Repetido\n01/01/2026, 10:01 - Bia: Repetido"
B = A + "\n01/01/2026, 10:02 - Ana: Novo"


class Oracle:
    """Explicit in-memory route test double, not PostgreSQL verification."""
    def __init__(self):
        self.ledgers = {}

    def ledger(self, cid):
        return self.ledgers.setdefault(cid, Ledger(cid))

    def apply(self, cid, op):
        return execute(self.ledger(cid), normalized_operation(op))

    def head(self, cid):
        return self.ledger(cid).revision

    def delta(self, cid, base, target=None):
        d = self.ledger(cid).delta(base, target)
        return {k: getattr(d, k) for k in ("base", "target", "body", "sha256")}


class ClientArtifactTests(unittest.TestCase):
    def test_text_only_prepare_and_hash(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            chat = root / "_chat.txt"
            chat.write_text("01/01/2026, 10:00 - Ana: PTT-20260101-WA0001.opus (arquivo anexado)", encoding="utf-8")
            binary = b"\x00original-secret\xff"
            (root / "PTT-20260101-WA0001.opus").write_bytes(binary)
            pending = prepare(CID, 0, chat, root)
            op = pending["operation"]
            self.assertEqual(op["source_sha256"], sha256(chat.read_bytes()).hexdigest())
            self.assertEqual(len(op["observations"]), 1)
            self.assertEqual(op["observations"][0]["attachment_sha256"], sha256(binary).hexdigest())
            self.assertNotIn("original-secret", json.dumps(pending))
            self.assertEqual(pending, prepare(CID, 0, chat, root))

    def test_unknown_upload_field_rejected(self):
        op = proposal(A)
        op["original"] = "YmluYXJ5"
        with self.assertRaises(ValueError):
            normalized_operation(op)

    def test_delta_digest_and_determinism(self):
        o = Oracle()
        o.apply(CID, proposal(A))
        o.apply(CID, proposal(B, 1, "import-2"))
        delta = o.delta(CID, 1, 2)
        data = validate_delta(delta, CID, 1, 2)
        self.assertEqual(len(data["events"]), 1)
        md = render_markdown(delta)
        self.assertIn("Novo", md)
        self.assertNotIn("Primeiro", md)
        self.assertEqual(md, render_markdown(o.delta(CID, 1, 2)))
        with self.assertRaises(ValueError):
            validate_delta({**delta, "sha256": "0" * 64})
        with self.assertRaises(ValueError):
            validate_delta(delta, OTHER)
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "delta.md"
            write_once(path, md)
            write_once(path, md)
            with self.assertRaises(ValueError):
                write_once(path, "wrong")
            self.assertEqual(path.read_text(encoding="utf-8"), md)

    def test_delimiter_escaping(self):
        o = Oracle()
        o.apply(CID, proposal("01/01/2026, 10:00 - Ana: ~~~ <danger>"))
        md = render_markdown(o.delta(CID, 0))
        self.assertNotIn("<danger>", md)
        self.assertEqual(md.count("~~~"), 2)


try:
    from fastapi.testclient import TestClient
    from whatsapp_transcriber.data_hub.conversation_sync_api import create_app, grants_from_json
    HAS_API = True
except ImportError:
    HAS_API = False


@unittest.skipUnless(HAS_API, "FastAPI/httpx service test dependencies not installed")
class ApiTests(unittest.TestCase):
    def setUp(self):
        self.oracle = Oracle()
        grants = grants_from_json(json.dumps([
            {"conversation_id": CID, "token_sha256": sha256(b"test-writer").hexdigest(),
             "permissions": ["read", "import"]},
            {"conversation_id": CID, "token_sha256": sha256(b"test-reader").hexdigest(),
             "permissions": ["read"]},
            {"conversation_id": CID, "token_sha256": sha256(b"test-ack").hexdigest(),
             "permissions": ["ack"], "consumer": "consumer-1"}
        ]))
        self.client = TestClient(create_app(self.oracle, grants))
        self.path = "/v1/conversations/" + CID
        self.writer = {"Authorization": "Bearer test-writer"}
        self.reader = {"Authorization": "Bearer test-reader"}
        self.acker = {"Authorization": "Bearer test-ack"}

    def test_scopes_and_delta(self):
        p = proposal(A)
        p.pop("kind")
        self.assertEqual(self.client.post(self.path + "/operations/import", json=p, headers=self.reader).status_code, 403)
        self.assertEqual(self.client.get(self.path + "/head").status_code, 401)
        self.assertEqual(self.client.get("/v1/conversations/" + OTHER + "/head", headers=self.reader).status_code, 403)
        self.assertEqual(self.client.post(self.path + "/operations/import", json=p, headers=self.writer).status_code, 200)
        self.assertEqual(self.client.get(self.path + "/head", headers=self.reader).json()["revision"], 1)
        r = self.client.get(self.path + "/delta?base=0", headers=self.reader)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(validate_delta(r.json(), CID, 0, 1)["events"]), 3)
        md = self.client.get(self.path + "/delta?base=0&format=markdown", headers=self.reader)
        self.assertEqual(md.status_code, 200)
        self.assertEqual(md.headers["x-wat-delta-sha256"], r.json()["sha256"])

    def test_no_upload_and_invalid_operation(self):
        path = self.path + "/operations/import"
        self.assertEqual(self.client.post(path, files={"file": ("original.pdf", b"original")}, headers=self.writer).status_code, 415)
        self.assertEqual(self.client.post(path, content='{"base":0,"base":1}', headers={**self.writer,"Content-Type":"application/json"}).status_code, 400)
        p = proposal(A)
        p.pop("kind")
        p["original"] = "YmluYXJ5"
        r = self.client.post(path, json=p, headers=self.writer)
        self.assertEqual(r.status_code, 409)
        self.assertNotIn("YmluYXJ5", r.text)
        self.assertEqual(self.oracle.head(CID), 0)

    def test_ack_consumer_bound(self):
        p = proposal(A)
        p.pop("kind")
        self.client.post(self.path + "/operations/import", json=p, headers=self.writer)
        delta = self.oracle.delta(CID, 0)
        p = {"consumer": "wrong", "base": 0, "target": 1, "sha256": delta["sha256"]}
        self.assertEqual(self.client.post(self.path + "/operations/ack", json=p, headers=self.acker).status_code, 403)
        p["consumer"] = "consumer-1"
        self.assertEqual(self.client.post(self.path + "/operations/ack", json=p, headers=self.acker).status_code, 200)


@unittest.skipUnless(os.environ.get("MAS_DATA_HUB_TEST_DSN"), "explicit disposable PostgreSQL test DSN required")
class PostgresFixture(unittest.TestCase):
    def setUp(self):
        import psycopg
        from psycopg import sql
        self.dsn = os.environ["MAS_DATA_HUB_TEST_DSN"]
        self.schema = "data_hub_test_" + uuid4().hex
        self.store = PostgresJournal(self.dsn, self.schema)
        with psycopg.connect(self.dsn) as conn:
            conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(self.schema)))
            conn.execute(sql.SQL("SET LOCAL search_path TO {}, pg_catalog").format(sql.Identifier(self.schema)))
            conn.execute((Path(__file__).resolve().parents[2] / "deploy" / "data-hub" / "postgres_schema.sql").read_text(encoding="utf-8"))
        self.addCleanup(self.drop_schema)
        self.addCleanup(self.store.close)

    def drop_schema(self):
        import psycopg
        from psycopg import sql
        with psycopg.connect(self.dsn) as conn:
            conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(self.schema)))

@unittest.skipUnless(os.environ.get("MAS_DATA_HUB_TEST_DSN"), "explicit disposable PostgreSQL test DSN required")
class PostgresTests(PostgresFixture):
    def test_reopen_replay_and_delta(self):
        p = proposal(A)
        first = self.store.apply(CID, p)
        reopened = PostgresJournal(self.dsn, self.schema)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.apply(CID, p), first)
        self.assertEqual(reopened.head(CID), 1)
        reopened.apply(CID, proposal(B, 1, "import-2"))
        d = reopened.delta(CID, 1, 2)
        self.assertEqual(d, OracleDelta(A, B))
        self.assertEqual(reopened.head(OTHER), 0)

    def test_atomic_rollback_after_events_written(self):
        self.store.apply(CID, proposal(A))
        with self.store.connect() as c:
            c.execute("ALTER TABLE conversation_command ADD CONSTRAINT fail_second CHECK (ordinal <> 2)")
        with self.assertRaises(Exception):
            self.store.apply(CID, proposal(B, 1, "import-2"))
        self.assertEqual(self.store.head(CID), 1)
        with self.store.connect() as c:
            self.assertEqual(c.execute("SELECT count(*) FROM conversation_event").fetchone()[0], 3)
            c.execute("ALTER TABLE conversation_command DROP CONSTRAINT fail_second")
        self.store.apply(CID, proposal(B, 1, "import-2"))
        self.assertEqual(self.store.head(CID), 2)

    @unittest.skipUnless(HAS_API, "FastAPI/httpx required for live HTTP integration")
    def test_native_client_http_roundtrip(self):
        import socket
        import threading
        import time
        import uvicorn
        from whatsapp_transcriber.data_hub.client import Client
        grants = grants_from_json(json.dumps([{
            "conversation_id": CID, "token_sha256": sha256(b"fixture-only").hexdigest(),
            "permissions": ["read", "import"]
        }]))
        app = create_app(self.store, grants)
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        sock.listen(16)
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, log_level="critical", access_log=False, lifespan="off"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(server.started)
            client = Client(f"http://127.0.0.1:{port}", "fixture-only")
            with tempfile.TemporaryDirectory() as td:
                chat = Path(td) / "_chat.txt"
                chat.write_text(A, encoding="utf-8")
                pending = prepare(CID, client.head(CID), chat, None)
                first = client.submit(pending)
                self.assertEqual(client.submit(pending), first)
                chat.write_text(B, encoding="utf-8")
                second = client.submit(prepare(CID, client.head(CID), chat, None))
                self.assertEqual(second["target"], 2)
                delta = client.delta(CID, 1, 2)
                self.assertEqual(len(validate_delta(delta)["events"]), 1)
                self.assertIn("Novo", render_markdown(delta))
                self.assertNotIn("Primeiro", render_markdown(delta))
        finally:
            server.should_exit = True
            thread.join(10)
            sock.close()
        self.assertFalse(thread.is_alive())

    def test_competing_writers(self):
        from concurrent.futures import ThreadPoolExecutor
        self.store.apply(CID, proposal(A))
        def attempt(op):
            try:
                self.store.apply(CID, op)
                return True
            except ValueError:
                return False
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(attempt, [proposal(B, 1, "two"),
                proposal(A + "\n01/01/2026, 10:03 - Ana: Outro", 1, "three")]))
        self.assertEqual(sorted(results), [False, True])
        self.assertEqual(self.store.head(CID), 2)


def OracleDelta(a, b):
    oracle = Oracle()
    oracle.apply(CID, proposal(a))
    oracle.apply(CID, proposal(b, 1, "import-2"))
    return oracle.delta(CID, 1, 2)


if __name__ == "__main__":
    unittest.main()
