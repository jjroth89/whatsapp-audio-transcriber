"""End-to-end tests for the installable `wat-sync` CLI workflow."""
from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
import zipfile
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

from tests.data_hub.test_conversation_sync_service import CID, OTHER, Oracle, proposal
from tests.data_hub.test_native_extraction import key as extraction_key, native_pdf
from whatsapp_transcriber.data_hub.cli import main as wat_sync_main
from whatsapp_transcriber.data_hub.client import Client, write_once
from whatsapp_transcriber.data_hub.delta_artifact import validate_delta
from whatsapp_transcriber.data_hub.native_extraction import normalize_native
from whatsapp_transcriber.data_hub.postgres_journal import canonical, digest

try:
    from fastapi.testclient import TestClient  # noqa: F401
    HAS_API = True
except ImportError:
    HAS_API = False


class _PagedOracle(Oracle):
    def cache_lookup(self, cid, key_sha256):
        return self.ledger(cid).cache_lookup(key_sha256)

    def delta_page(self, cid, base, target=None, after_sequence=0, limit=1000):
        full = self.delta(cid, base, target)
        body = json.loads(full["body"])
        selected = [e for e in body["events"] if e["sequence"] > after_sequence]
        page_events = selected[:limit]
        more = len(selected) > limit
        page = {
            "schema": "delta-page-r1",
            "conversation_id": body["conversation_id"],
            "base": body["base_revision"],
            "target": body["target_revision"],
            "after_sequence": after_sequence,
            "has_more": more,
            "next_after_sequence": page_events[-1]["sequence"] if more else None,
            "events": page_events,
            "extractions": body["extractions"],
            "range_sha256": full["sha256"],
        }
        return {**page, "sha256": digest(page)}


class _TestClientProxy(Client):
    """Adapter pointing `Client` HTTP calls at an in-memory FastAPI TestClient."""

    def __init__(self, test_client, token):
        super().__init__("http://127.0.0.1:8080", token)
        self._tc = test_client

    def request(self, cid, suffix, payload=None):
        url = f"/v1/conversations/{cid}/{suffix}"
        headers = {"Authorization": "Bearer " + self.token, "Accept": "application/json"}
        if payload is None:
            resp = self._tc.get(url, headers=headers)
        else:
            resp = self._tc.post(
                url,
                content=canonical(payload).encode("utf-8"),
                headers={**headers, "Content-Type": "application/json"},
            )
        if resp.status_code != 200:
            raise RuntimeError(f"Data Hub request rejected (HTTP {resp.status_code})")
        return resp.json()


class _CountingOcrProcessors:
    """Deterministic synthetic processor double verifying resume never double-computes."""

    def __init__(self, compute_log, *, fail_after_first_compute=False, **kwargs):
        self.kwargs = kwargs
        self.compute_log = compute_log
        self.fail_after_first_compute = fail_after_first_compute

    def key_for(self, cid, row):
        if row["attachment_type"] in ("document", "image"):
            return extraction_key(
                cid,
                row["attachment_sha256"],
                "ocr",
                settings={"lang": self.kwargs["language"], "prompt": self.kwargs["prompt"]},
            )
        return None

    def compute(self, k, path):
        self.compute_log.append((k["content_sha256"], self.kwargs["language"], self.kwargs["prompt"]))
        if self.fail_after_first_compute:
            raise AssertionError("compute should have been reused from stage or cache")
        return normalize_native("ocr", native_pdf(partial=False))


@unittest.skipUnless(HAS_API, "FastAPI/httpx service test dependencies not installed")
class WatSyncCliTests(unittest.TestCase):
    def setUp(self):
        from fastapi.testclient import TestClient
        from whatsapp_transcriber.data_hub.conversation_sync_api import (
            create_app,
            grants_from_json,
        )

        self.oracle = _PagedOracle()
        self.writer_token = "writer-secret-token"
        self.reader_token = "reader-secret-token"
        grants = grants_from_json(
            json.dumps(
                [
                    {
                        "conversation_id": CID,
                        "token_sha256": sha256(self.writer_token.encode()).hexdigest(),
                        "permissions": ["read", "import", "enrich", "cache"],
                    },
                    {
                        "conversation_id": CID,
                        "token_sha256": sha256(self.reader_token.encode()).hexdigest(),
                        "permissions": ["read"],
                    },
                ]
            )
        )
        self.tc = TestClient(create_app(self.oracle, grants))

    @contextlib.contextmanager
    def _env_and_proxy(self, token=None):
        tok = token or self.writer_token
        proxy = _TestClientProxy(self.tc, tok)
        state_dir = getattr(self, "_state_dir", None)
        if state_dir is None:
            self._state_tmp = tempfile.TemporaryDirectory(prefix="wat-cli-state-")
            self.addCleanup(self._state_tmp.cleanup)
            self._state_dir = self._state_tmp.name
        with patch.dict(os.environ, {"WAT_SYNC_STATE_DIR": self._state_dir}, clear=False):
            with patch("whatsapp_transcriber.data_hub.client.Client.from_env", return_value=proxy):
                yield proxy

    def test_update_zip_folder_resume_and_mismatch_guards(self):
        chat_a = "01/01/2026, 10:00 - Ana: Primeiro\n01/01/2026, 10:01 - Bia: PTT-1.opus (arquivo anexado)\n"
        chat_b = chat_a + "01/01/2026, 10:02 - Ana: Novo trecho\n"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            zpath = root / "chat_a.zip"
            with zipfile.ZipFile(zpath, "w") as zf:
                zf.writestr("WhatsApp Chat/_chat.txt", chat_a)
                zf.writestr("WhatsApp Chat/PTT-1.opus", b"binary-audio-not-uploaded")

            work_a = root / "work_a"
            out = io.StringIO()
            with self._env_and_proxy(), contextlib.redirect_stdout(out):
                wat_sync_main(
                    ["update", "--conversation", CID, "--source", str(zpath), "--work-dir", str(work_a)]
                )
            summary = json.loads(out.getvalue())
            self.assertEqual(summary["status"], "completed")
            self.assertEqual(summary["head_before"], 0)
            self.assertEqual(summary["current_revision"], 1)
            self.assertEqual(summary["new_count"], 2)
            self.assertFalse(summary["acknowledged"])
            delta_json = json.loads(Path(summary["delta"]["json_path"]).read_text("utf-8"))
            self.assertEqual(len(validate_delta(delta_json, CID, 0, 1)["events"]), 2)
            self.assertNotIn("binary-audio-not-uploaded", Path(summary["pending_path"]).read_text("utf-8"))

            # Completed --resume returns verified artifacts idempotently without overwriting.
            out_done = io.StringIO()
            with self._env_and_proxy(), contextlib.redirect_stdout(out_done):
                wat_sync_main(
                    ["update", "--conversation", CID, "--work-dir", str(work_a), "--resume"]
                )
            self.assertEqual(json.loads(out_done.getvalue()), summary)

            # Fresh update must refuse non-empty work-dir without overwriting state.
            with self._env_and_proxy(), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as cm:
                    wat_sync_main(
                        ["update", "--conversation", CID, "--source", str(zpath), "--work-dir", str(work_a)]
                    )
                self.assertEqual(cm.exception.code, 1)

            # Pre-commit partial staging state rejected cleanly on --resume.
            work_partial = root / "work_partial"
            work_partial.mkdir()
            (work_partial / "sync-state.json").write_text(
                canonical({"conversation_id": CID, "status": "staging"}), encoding="utf-8"
            )
            partial_err = io.StringIO()
            with self._env_and_proxy(), contextlib.redirect_stderr(partial_err):
                with self.assertRaises(SystemExit):
                    wat_sync_main(
                        ["update", "--conversation", CID, "--work-dir", str(work_partial), "--resume"]
                    )
            self.assertIn("pre-commit staging", partial_err.getvalue())

            # Unknown response during second folder update: submit fails after pending written.
            dir_b = root / "dir_b"
            dir_b.mkdir()
            (dir_b / "_chat.txt").write_text(chat_b, encoding="utf-8")
            (dir_b / "PTT-1.opus").write_bytes(b"binary-audio-not-uploaded")
            work_b = root / "work_b"

            proxy_b = _TestClientProxy(self.tc, self.writer_token)
            with patch("whatsapp_transcriber.data_hub.client.Client.from_env", return_value=proxy_b):
                with patch.object(proxy_b, "submit", side_effect=RuntimeError("network timeout")):
                    with contextlib.redirect_stderr(io.StringIO()):
                        with self.assertRaises(SystemExit):
                            wat_sync_main(
                                ["update", "--conversation", CID, "--source", str(dir_b), "--work-dir", str(work_b)]
                            )
            self.assertTrue((work_b / "pending-import.json").is_file())
            self.assertFalse((work_b / "commit-receipt.json").exists())

            # Same transcript with different attachment bytes rejected on --resume --source!
            tampered_media_dir = root / "tampered_media"
            tampered_media_dir.mkdir()
            (tampered_media_dir / "_chat.txt").write_text(chat_b, encoding="utf-8")
            (tampered_media_dir / "PTT-1.opus").write_bytes(b"MODIFIED-ATTACHMENT-BYTES")
            with self._env_and_proxy(), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    wat_sync_main(
                        [
                            "update",
                            "--conversation",
                            CID,
                            "--source",
                            str(tampered_media_dir),
                            "--work-dir",
                            str(work_b),
                            "--resume",
                        ]
                    )

            # Mismatched conversation rejected on --resume.
            with self._env_and_proxy(), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    wat_sync_main(
                        ["update", "--conversation", OTHER, "--work-dir", str(work_b), "--resume"]
                    )

            # Bare --resume completes cleanly without re-specifying source.
            resumed_out = io.StringIO()
            with self._env_and_proxy(), contextlib.redirect_stdout(resumed_out):
                wat_sync_main(
                    ["update", "--conversation", CID, "--work-dir", str(work_b), "--resume"]
                )
            resumed = json.loads(resumed_out.getvalue())
            self.assertEqual(resumed["head_before"], 1)
            self.assertEqual(resumed["current_revision"], 2)
            self.assertEqual(resumed["new_count"], 1)
            self.assertEqual(resumed["match_count"], 2)
            self.assertEqual(resumed["delta"]["base"], 1)
            self.assertEqual(resumed["delta"]["target"], 2)

    def test_bare_resume_preserves_ocr_prompt_and_pins_delta_across_concurrent_writer(self):
        chat_ocr = "01/01/2026, 10:00 - Ana: Doc.pdf (arquivo anexado)\n"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "src"
            src.mkdir()
            (src / "_chat.txt").write_text(chat_ocr, encoding="utf-8")
            (src / "Doc.pdf").write_bytes(b"%PDF-1.4 synthetic-doc")
            prompt_file = root / "vocab_prompt.txt"
            prompt_file.write_text("Example Construction\n", encoding="utf-8")
            wrong_prompt = root / "wrong_prompt.txt"
            wrong_prompt.write_text("Outro\n", encoding="utf-8")
            work = root / "work_ocr"

            compute_log = []

            def proc_factory(**kw):
                return _CountingOcrProcessors(compute_log, **kw)

            # Step 1: Interrupt right after local compute/stage commit fails on network during enrich!
            proxy = _TestClientProxy(self.tc, self.writer_token)
            with patch("whatsapp_transcriber.data_hub.client.Client.from_env", return_value=proxy):
                with patch(
                    "whatsapp_transcriber.data_hub.local_extract.NativeProcessors",
                    side_effect=proc_factory,
                ):
                    with patch.object(proxy, "enrich", side_effect=RuntimeError("enrich timeout")):
                        with contextlib.redirect_stderr(io.StringIO()):
                            with self.assertRaises(SystemExit):
                                wat_sync_main(
                                    [
                                        "update",
                                        "--conversation",
                                        CID,
                                        "--source",
                                        str(src),
                                        "--work-dir",
                                        str(work),
                                        "--ocr",
                                        "--language",
                                        "en",
                                        "--prompt-file",
                                        str(prompt_file),
                                    ]
                                )
            self.assertEqual(len(compute_log), 1)
            self.assertEqual(compute_log[0][1:], ("en", "Example Construction\n"))

            # Mismatched explicit overrides on --resume must fail before touching server.
            for extra_args in (
                ["--language", "pt"],
                ["--skip-delta"],
                ["--prompt-file", str(wrong_prompt)],
                ["--delta-base", "1"],
            ):
                with self._env_and_proxy(), contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit):
                        wat_sync_main(
                            ["update", "--conversation", CID, "--work-dir", str(work), "--resume", *extra_args]
                        )

            # Step 2: Bare --resume completes extraction reusing staged pending (NO duplicate compute!),
            # pins delta (0->2), and simulate interrupted delta fetch right after pinning!
            def strict_proc_factory(**kw):
                return _CountingOcrProcessors(compute_log, fail_after_first_compute=True, **kw)

            proxy2 = _TestClientProxy(self.tc, self.writer_token)
            with patch("whatsapp_transcriber.data_hub.client.Client.from_env", return_value=proxy2):
                with patch(
                    "whatsapp_transcriber.data_hub.local_extract.NativeProcessors",
                    side_effect=strict_proc_factory,
                ):
                    with patch.object(proxy2, "delta", side_effect=RuntimeError("delta timeout")):
                        with patch.object(proxy2, "fetch_pages", side_effect=RuntimeError("pages timeout")):
                            with contextlib.redirect_stderr(io.StringIO()):
                                with self.assertRaises(SystemExit):
                                    wat_sync_main(
                                        ["update", "--conversation", CID, "--work-dir", str(work), "--resume"]
                                    )
            self.assertEqual(len(compute_log), 1)
            state_pinned = json.loads((work / "sync-state.json").read_text("utf-8"))
            self.assertEqual(state_pinned["status"], "extracted")
            self.assertEqual((state_pinned["pinned_delta_base"], state_pinned["pinned_delta_target"]), (0, 2))

            # Concurrent writer advances remote head from 2 -> 3 BEFORE final resume!
            self.oracle.apply(
                CID,
                proposal("01/01/2026, 10:05 - Ana: Concurrent remote message", 2, "concurrent-1"),
            )
            self.assertEqual(self.oracle.head(CID), 3)

            # Final bare --resume must return pinned range 0->2 (NOT shifted to 0->3!) and no duplicate compute.
            final_out = io.StringIO()
            with self._env_and_proxy(), contextlib.redirect_stdout(final_out):
                wat_sync_main(["update", "--conversation", CID, "--work-dir", str(work), "--resume"])
            summary = json.loads(final_out.getvalue())
            self.assertEqual(summary["current_revision"], 2)
            self.assertEqual((summary["delta"]["base"], summary["delta"]["target"]), (0, 2))
            self.assertEqual(summary["extraction"]["resumed"], 1)
            self.assertEqual(summary["extraction"]["computed"], 0)
            self.assertEqual(len(compute_log), 1)

    def test_low_level_cli_commands_and_sanitized_errors(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            chat = root / "_chat.txt"
            chat.write_text("01/01/2026, 10:00 - Ana: Mensagem 1", encoding="utf-8")
            pending = root / "pending.json"
            receipt = root / "receipt.json"
            djson = root / "delta.json"
            dmd = root / "delta.md"
            pdir = root / "pages"

            with self._env_and_proxy(), contextlib.redirect_stdout(io.StringIO()):
                wat_sync_main(
                    ["prepare", "--conversation", CID, "--base", "0", "--chat", str(chat), "--out", str(pending)]
                )
                wat_sync_main(["submit", "--pending", str(pending), "--receipt", str(receipt)])
                head_out = io.StringIO()
                with contextlib.redirect_stdout(head_out):
                    wat_sync_main(["head", "--conversation", CID, "--json"])
                self.assertEqual(json.loads(head_out.getvalue()), {"conversation_id": CID, "revision": 1})
                wat_sync_main(
                    [
                        "fetch",
                        "--conversation",
                        CID,
                        "--base",
                        "0",
                        "--target",
                        "1",
                        "--json-out",
                        str(djson),
                        "--markdown-out",
                        str(dmd),
                    ]
                )
                wat_sync_main(
                    [
                        "fetch-pages",
                        "--conversation",
                        CID,
                        "--base",
                        "0",
                        "--target",
                        "1",
                        "--page-size",
                        "10",
                        "--out-dir",
                        str(pdir),
                    ]
                )
            self.assertTrue((pdir / "range-manifest.json").is_file())
            self.assertFalse(json.loads((pdir / "range-manifest.json").read_text("utf-8"))["acknowledged"])

        # Reader denied on submit; raw secret & OS paths never leaked in stderr.
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "pending.json"
            write_once(p, json.dumps({"conversation_id": CID, "operation": {}}))
            err = io.StringIO()
            with self._env_and_proxy(token=self.reader_token), contextlib.redirect_stderr(err):
                with self.assertRaises(SystemExit) as cm:
                    wat_sync_main(["submit", "--pending", str(p), "--receipt", str(Path(td) / "r.json")])
            self.assertEqual(cm.exception.code, 1)
            self.assertNotIn(self.reader_token, err.getvalue())
            self.assertIn("wat-sync failed", err.getvalue())

            err_os = io.StringIO()
            with self._env_and_proxy(), contextlib.redirect_stderr(err_os):
                with self.assertRaises(SystemExit):
                    wat_sync_main(["submit", "--pending", str(Path(td) / "nonexistent-secret-dir" / "missing.json"), "--receipt", str(Path(td) / "r2.json")])
            self.assertNotIn("nonexistent-secret-dir", err_os.getvalue())
            self.assertEqual(err_os.getvalue().strip(), "wat-sync failed: FileNotFoundError")
