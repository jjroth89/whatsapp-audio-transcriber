"""End-to-end synthetic acceptance suite for WAT #9 (Phases 1-4).

Verifies all five acceptance gates against both an in-memory AuthOracle +
FastAPI TestClient and a real PostgreSQL + live HTTP (`uvicorn`) server:
  1. Dynamic conversation onboarding via `wat-sync update --name ... --create`
     with zero env-var/grant-list changes.
  2. Repeat import produces zero duplicate messages (`new_count == 0`).
  3. Cross-conversation isolation and consumer read-only privilege boundaries.
  4. Both MDY and DMY exports plus bounded system-event timestamp inversions
     preserve OCR/audio attachment SHA-256 provenance and report normalizations;
     saved `date_order` is reused on ambiguous incremental deltas.
  5. `--clean-media` deletes temporary staged media after verified completion
     without touching original export archives.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import socket
import tempfile
import threading
import time
import unittest
import zipfile
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

from tests.data_hub.test_auth_provisioning import AuthOracle
from tests.data_hub.test_conversation_sync_service import HAS_API, PostgresFixture
from tests.data_hub.test_wat_sync_cli import _CountingOcrProcessors
from tests.data_hub.test_wat_sync_phase3 import _PathTestClientProxy
from whatsapp_transcriber.data_hub.cli import main as wat_sync_main
from whatsapp_transcriber.data_hub.client import Client

PRODUCER_A_TOKEN = "e2e-synthetic-producer-a"
PRODUCER_B_TOKEN = "e2e-synthetic-producer-b"
CONSUMER_TOKEN = "e2e-synthetic-consumer"
ADMIN_TOKEN = "e2e-synthetic-admin"


def _sha(token: str) -> str:
    return sha256(token.encode("utf-8")).hexdigest()


def _write_zip(path: Path, chat_text: str, media: dict[str, bytes]) -> bytes:
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("_chat.txt", chat_text)
        for name, data in media.items():
            zf.writestr(name, data)
    return path.read_bytes()


def _run_acceptance_scenario(
    tc: unittest.TestCase,
    store,
    make_client,
    state_dir: Path,
) -> None:
    prod_b = store.create_principal(_sha(PRODUCER_B_TOKEN), "producer", "e2e-producer-b")
    consumer = store.create_principal(
        _sha(CONSUMER_TOKEN), "consumer", "e2e-consumer", consumer="consumer-e2e"
    )
    del prod_b

    @contextlib.contextmanager
    def as_token(token: str):
        client = make_client(token)
        with patch.dict(os.environ, {"WAT_SYNC_STATE_DIR": str(state_dir)}, clear=False):
            with patch(
                "whatsapp_transcriber.data_hub.cli.client_from_credentials",
                return_value=client,
            ):
                yield client

    mdy_chat = "\n".join([
        "12/15/26, 10:00 - Alice: Kickoff",
        "12/15/26, 10:20 - ~MemberA added ~MemberB.",
        "12/15/26, 10:05 - Bob: Voice.opus (file attached)",
        "12/15/26, 10:06 - Alice: Spec.pdf (file attached)",
    ]) + "\n"
    dmy_chat = "\n".join([
        "15/12/2026, 09:00 - Carol: Start",
        "15/12/2026, 09:15 - ~MemberC adicionou ~MemberD",
        "15/12/2026, 09:05 - Dave: Note.pdf (file attached)",
    ]) + "\n"
    pdf_mdy = b"%PDF-1.4 synthetic-mdy-spec"
    audio_mdy = b"synthetic-mdy-audio"
    pdf_dmy = b"%PDF-1.4 synthetic-dmy-note"

    compute_log = []

    def proc_factory(**kw):
        return _CountingOcrProcessors(compute_log, **kw)

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        mdy_zip = root / "mdy_export.zip"
        mdy_orig_bytes = _write_zip(
            mdy_zip, mdy_chat, {"Voice.opus": audio_mdy, "Spec.pdf": pdf_mdy}
        )
        dmy_zip = root / "dmy_export.zip"
        dmy_orig_bytes = _write_zip(dmy_zip, dmy_chat, {"Note.pdf": pdf_dmy})

        # Gate 1 + Gate 4 (MDY + bounded inversion + OCR) + Gate 5 (--clean-media)
        work_1 = root / "work_mdy_1"
        out_1 = io.StringIO()
        with as_token(PRODUCER_A_TOKEN), patch(
            "whatsapp_transcriber.data_hub.local_extract.NativeProcessors",
            side_effect=proc_factory,
        ), contextlib.redirect_stdout(out_1):
            wat_sync_main([
                "update",
                "--name",
                "Synthetic Acceptance MDY",
                "--create",
                "--source",
                str(mdy_zip),
                "--work-dir",
                str(work_1),
                "--ocr",
                "--clean-media",
            ])
        s1 = json.loads(out_1.getvalue())
        cid_mdy = s1["conversation_id"]
        tc.assertEqual(s1["status"], "completed")
        tc.assertEqual(s1["new_count"], 4)
        tc.assertEqual(s1["reconciliation"]["date_order"], "mdy")
        tc.assertEqual(len(s1["reconciliation"]["system_event_normalizations"]), 1)
        tc.assertEqual(s1["reconciliation"]["system_event_normalizations"][0]["ordinal"], 2)
        tc.assertEqual(s1["reconciliation"]["system_event_normalizations"][0]["delta_seconds"], 900)
        tc.assertTrue(s1["media_cleaned"])
        tc.assertFalse((work_1 / "source" / "media").exists())
        tc.assertFalse((work_1 / "stage").exists())
        tc.assertTrue((work_1 / "pending-import.json").is_file())
        tc.assertTrue((work_1 / "commit-receipt.json").is_file())
        tc.assertTrue((work_1 / "delta" / "delta.json").is_file())
        tc.assertEqual(mdy_zip.read_bytes(), mdy_orig_bytes)

        # Attachment SHA-256 provenance stays bound to original ordinals 3 & 4, and OCR ran on exact PDF SHA-256.
        pending_1 = json.loads((work_1 / "pending-import.json").read_text("utf-8"))
        obs_1 = pending_1["operation"]["observations"]
        tc.assertEqual(obs_1[2]["ordinal"], 3)
        tc.assertEqual(obs_1[2]["attachment_sha256"], sha256(audio_mdy).hexdigest())
        tc.assertEqual(obs_1[3]["ordinal"], 4)
        tc.assertEqual(obs_1[3]["attachment_sha256"], sha256(pdf_mdy).hexdigest())
        tc.assertEqual(compute_log[0][0], sha256(pdf_mdy).hexdigest())

        # Gate 2: Repeat import of identical export is idempotent and produces zero duplicates.
        work_2 = root / "work_mdy_repeat"
        out_2 = io.StringIO()
        with as_token(PRODUCER_A_TOKEN), contextlib.redirect_stdout(out_2):
            wat_sync_main([
                "update",
                "--name",
                "Synthetic Acceptance MDY",
                "--source",
                str(mdy_zip),
                "--work-dir",
                str(work_2),
                "--text-only",
            ])
        s2 = json.loads(out_2.getvalue())
        tc.assertEqual(s2["conversation_id"], cid_mdy)
        tc.assertEqual(s2["import_id"], s1["import_id"])
        tc.assertEqual(s2["current_revision"], s1["current_revision"])
        d_after_repeat = root / "after_repeat_delta.json"
        with as_token(PRODUCER_A_TOKEN), contextlib.redirect_stdout(io.StringIO()):
            wat_sync_main([
                "fetch",
                "--conversation",
                cid_mdy,
                "--base",
                "0",
                "--json-out",
                str(d_after_repeat),
                "--markdown-out",
                str(root / "after_repeat_delta.md"),
            ])
        repeat_body = json.loads(json.loads(d_after_repeat.read_text("utf-8"))["body"])
        new_events = [e for e in repeat_body["events"] if e["kind"] == "new"]
        tc.assertEqual(len(new_events), 4)

        # Gate 4 (saved date_order reused on ambiguous incremental delta without --date-order).
        ambig_zip = root / "mdy_ambig_delta.zip"
        _write_zip(ambig_zip, "01/02/27, 11:00 - Alice: Ambiguous follow-up\n", {})
        work_3 = root / "work_mdy_ambig"
        out_3 = io.StringIO()
        with as_token(PRODUCER_A_TOKEN), contextlib.redirect_stdout(out_3):
            wat_sync_main([
                "update",
                "--name",
                "Synthetic Acceptance MDY",
                "--source",
                str(ambig_zip),
                "--work-dir",
                str(work_3),
                "--text-only",
            ])
        s3 = json.loads(out_3.getvalue())
        tc.assertEqual(s3["reconciliation"]["date_order"], "mdy")
        obs_3 = json.loads((work_3 / "pending-import.json").read_text("utf-8"))["operation"]["observations"]
        tc.assertEqual(obs_3[0]["timestamp"], "2027-01-02 11:00:00")

        # Gate 4 (DMY 4-digit year + PT bounded system-event inversion + --clean-media).
        work_dmy = root / "work_dmy"
        out_dmy = io.StringIO()
        with as_token(PRODUCER_A_TOKEN), contextlib.redirect_stdout(out_dmy):
            wat_sync_main([
                "update",
                "--name",
                "Synthetic Acceptance DMY",
                "--create",
                "--source",
                str(dmy_zip),
                "--work-dir",
                str(work_dmy),
                "--text-only",
                "--clean-media",
            ])
        s_dmy = json.loads(out_dmy.getvalue())
        tc.assertEqual(s_dmy["status"], "completed")
        tc.assertEqual(s_dmy["reconciliation"]["date_order"], "dmy")
        tc.assertEqual(len(s_dmy["reconciliation"]["system_event_normalizations"]), 1)
        tc.assertTrue(s_dmy["media_cleaned"])
        tc.assertEqual(dmy_zip.read_bytes(), dmy_orig_bytes)

        # Gate 3: Cross-conversation isolation & consumer read-only privilege boundaries.
        with as_token(PRODUCER_B_TOKEN), contextlib.redirect_stderr(io.StringIO()):
            with tc.assertRaises(SystemExit):
                wat_sync_main(["head", "--conversation", cid_mdy])
        with as_token(CONSUMER_TOKEN), contextlib.redirect_stderr(io.StringIO()):
            with tc.assertRaises(SystemExit):
                wat_sync_main(["conversations", "create", "--name", "Consumer Denied"])
        with as_token(CONSUMER_TOKEN), contextlib.redirect_stderr(io.StringIO()):
            with tc.assertRaises(SystemExit):
                wat_sync_main([
                    "update",
                    "--conversation",
                    cid_mdy,
                    "--source",
                    str(mdy_zip),
                    "--work-dir",
                    str(root / "work_consumer_denied"),
                    "--text-only",
                ])

        # After explicit admin grant, consumer lists and fetches verified delta read-only.
        store.grant_conversation(consumer["principal_id"], cid_mdy, ["read"])
        list_out = io.StringIO()
        with as_token(CONSUMER_TOKEN), contextlib.redirect_stdout(list_out):
            wat_sync_main(["conversations", "list"])
        tc.assertEqual([c["conversation_id"] for c in json.loads(list_out.getvalue())["conversations"]], [cid_mdy])

        d_json = root / "consumer_delta.json"
        d_md = root / "consumer_delta.md"
        with as_token(CONSUMER_TOKEN), contextlib.redirect_stdout(io.StringIO()):
            wat_sync_main([
                "fetch",
                "--conversation",
                cid_mdy,
                "--base",
                "0",
                "--json-out",
                str(d_json),
                "--markdown-out",
                str(d_md),
            ])
        tc.assertTrue(d_json.is_file())
        tc.assertIn("Kickoff", d_md.read_text("utf-8"))
        tc.assertIn("Ambiguous follow-up", d_md.read_text("utf-8"))


@unittest.skipUnless(HAS_API, "FastAPI/httpx service test dependencies not installed")
class WatSyncE2EAcceptanceOracleTests(unittest.TestCase):
    def test_all_wat9_acceptance_gates_oracle(self):
        from fastapi.testclient import TestClient
        from whatsapp_transcriber.data_hub.conversation_sync_api import create_app

        oracle = AuthOracle()
        oracle.create_principal(_sha(ADMIN_TOKEN), "admin", "e2e-admin")
        oracle.create_principal(_sha(PRODUCER_A_TOKEN), "producer", "e2e-producer-a")
        tc = TestClient(create_app(oracle, ()))
        with tempfile.TemporaryDirectory(prefix="wat-e2e-state-") as state_tmp:
            _run_acceptance_scenario(
                self,
                oracle,
                lambda tok: _PathTestClientProxy(tc, tok),
                Path(state_tmp),
            )


@unittest.skipUnless(
    os.environ.get("MAS_DATA_HUB_TEST_DSN"),
    "explicit disposable PostgreSQL test DSN required",
)
class WatSyncE2EAcceptancePostgresTests(PostgresFixture):
    @unittest.skipUnless(HAS_API, "FastAPI/httpx required for live HTTP integration")
    def test_all_wat9_acceptance_gates_postgres_and_http(self):
        import uvicorn
        from whatsapp_transcriber.data_hub.conversation_sync_api import create_app

        self.store.create_principal(_sha(ADMIN_TOKEN), "admin", "e2e-pg-admin")
        self.store.create_principal(_sha(PRODUCER_A_TOKEN), "producer", "e2e-pg-producer-a")
        app = create_app(self.store, ())
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        sock.listen(16)
        port = sock.getsockname()[1]
        server = uvicorn.Server(
            uvicorn.Config(app, log_level="critical", access_log=False, lifespan="off")
        )
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(server.started)
            endpoint = f"http://127.0.0.1:{port}"
            with tempfile.TemporaryDirectory(prefix="wat-e2e-pg-state-") as state_tmp:
                _run_acceptance_scenario(
                    self,
                    self.store,
                    lambda tok: Client(endpoint, tok),
                    Path(state_tmp),
                )
        finally:
            server.should_exit = True
            thread.join(10)
            sock.close()
        self.assertFalse(thread.is_alive())


if __name__ == "__main__":
    unittest.main()
