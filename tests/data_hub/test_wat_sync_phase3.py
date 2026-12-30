"""Synthetic tests for WAT #9 Phase 3: persistent state dir, DPAPI, aliases & flags."""
from __future__ import annotations

import base64
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
import zipfile
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

from tests.data_hub.test_auth_provisioning import AuthOracle
from tests.data_hub.test_wat_sync_cli import HAS_API, _CountingOcrProcessors
from whatsapp_transcriber.data_hub import credentials
from whatsapp_transcriber.data_hub.cli import main as wat_sync_main
from whatsapp_transcriber.data_hub.client import Client
from whatsapp_transcriber.data_hub.postgres_journal import canonical

PRODUCER_TOKEN = "synthetic-phase3-producer-token"
ADMIN_TOKEN = "synthetic-phase3-admin-token"
SYNTHETIC_URL = "https://data-hub.example.invalid"
SYNTHETIC_ACCESS_ID = "synthetic-cf-client-id"
SYNTHETIC_ACCESS_SECRET = "synthetic-cf-client-secret"


def _sha(token: str) -> str:
    return sha256(token.encode("utf-8")).hexdigest()


class _PathTestClientProxy(Client):
    """Adapter routing Client._request_path (including /v1/conversations) to TestClient."""

    def __init__(self, test_client, token: str):
        super().__init__("http://127.0.0.1:8080", token)
        self._tc = test_client
        self.write_calls: list[tuple[str, str]] = []

    def _request_path(self, path, *, method=None, payload=None, ok_statuses=(200,)):
        http_method = method or ("POST" if payload is not None else "GET")
        if http_method != "GET":
            self.write_calls.append((http_method, path))
        headers = {"Authorization": "Bearer " + self.token, "Accept": "application/json"}
        if payload is not None:
            resp = self._tc.request(
                http_method,
                path,
                content=canonical(payload).encode("utf-8"),
                headers={**headers, "Content-Type": "application/json"},
            )
        else:
            resp = self._tc.request(http_method, path, headers=headers)
        if resp.status_code not in ok_statuses:
            raise RuntimeError(f"Data Hub request rejected (HTTP {resp.status_code})")
        return resp.json()


class StateDirAndDpapiTests(unittest.TestCase):
    def test_default_state_dir_resolution_windows_posix_and_override(self):
        with patch.dict(os.environ, {"WAT_SYNC_STATE_DIR": "/tmp/custom-wat-state"}, clear=True):
            self.assertEqual(credentials.default_state_dir(), Path("/tmp/custom-wat-state"))

        with patch.object(sys, "platform", "win32"):
            with patch.dict(os.environ, {"LOCALAPPDATA": r"C:\Users\Synthetic\AppData\Local"}, clear=True):
                self.assertEqual(
                    credentials.default_state_dir(),
                    Path(r"C:\Users\Synthetic\AppData\Local") / "wat-sync",
                )

        with patch.object(sys, "platform", "linux"):
            with patch.dict(os.environ, {"XDG_CONFIG_HOME": "/home/synthetic/.xdg"}, clear=True):
                self.assertEqual(
                    credentials.default_state_dir(),
                    Path("/home/synthetic/.xdg/wat-sync"),
                )
            with patch.dict(os.environ, {}, clear=True), patch.object(
                Path, "home", return_value=Path("/home/synthetic")
            ):
                self.assertEqual(
                    credentials.default_state_dir(),
                    Path("/home/synthetic") / ".config" / "wat-sync",
                )

    def test_dpapi_loader_formats_mocked_and_env_fallback(self):
        payload = {
            "MAS_DATA_HUB_URL": SYNTHETIC_URL,
            "MAS_DATA_HUB_TOKEN": PRODUCER_TOKEN,
            "MAS_DATA_HUB_CF_ACCESS_CLIENT_ID": SYNTHETIC_ACCESS_ID,
            "MAS_DATA_HUB_CF_ACCESS_CLIENT_SECRET": SYNTHETIC_ACCESS_SECRET,
        }

        def fake_protect(data: bytes, *, description: str = "wat-sync") -> bytes:
            return b"DPAPI-MOCK:" + data[::-1]

        def fake_unprotect(blob: bytes) -> bytes:
            if not blob.startswith(b"DPAPI-MOCK:"):
                raise RuntimeError("invalid mock dpapi blob")
            return blob[len(b"DPAPI-MOCK:") :][::-1]

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state_dir = root / "state"
            cred_file = state_dir / "credentials.dpapi"

            with patch.object(credentials, "dpapi_protect", side_effect=fake_protect):
                with patch.object(credentials, "dpapi_unprotect", side_effect=fake_unprotect):
                    # Store raw DPAPI blob via CLI from env vars; verify zero secret leakage.
                    out = io.StringIO()
                    with patch.dict(os.environ, {**payload, "WAT_SYNC_STATE_DIR": str(state_dir)}, clear=True):
                        with contextlib.redirect_stdout(out):
                            wat_sync_main(["auth", "store"])
                    self.assertNotIn(PRODUCER_TOKEN, out.getvalue())
                    self.assertNotIn(SYNTHETIC_ACCESS_SECRET, out.getvalue())
                    summary = json.loads(out.getvalue())
                    self.assertTrue(summary["stored"])
                    self.assertTrue(summary["has_access_credentials"])
                    self.assertNotIn(PRODUCER_TOKEN.encode(), cred_file.read_bytes())

                    loaded = credentials.load_dpapi_credentials(cred_file)
                    self.assertEqual(loaded, payload)

                    # Store via --from-stdin-json.
                    stdin_file = root / "stdin.dpapi"
                    out2 = io.StringIO()
                    with patch("sys.stdin", io.StringIO(json.dumps(payload))):
                        with contextlib.redirect_stdout(out2):
                            wat_sync_main(
                                ["auth", "store", "--credentials-file", str(stdin_file), "--from-stdin-json"]
                            )
                    self.assertNotIn(PRODUCER_TOKEN, out2.getvalue())
                    self.assertEqual(credentials.load_dpapi_credentials(stdin_file), payload)

                    # PowerShell-style hex-encoded DPAPI blob with UTF-16LE JSON plaintext.
                    utf16_blob = fake_protect(json.dumps(payload).encode("utf-16-le"))
                    hex_file = root / "ps.dpapi"
                    hex_file.write_text(utf16_blob.hex(), encoding="utf-8")
                    self.assertEqual(credentials.load_dpapi_credentials(hex_file), payload)

                    # Base64-wrapped DPAPI blob.
                    b64_file = root / "b64.dpapi"
                    b64_file.write_text(
                        "dpapi-b64:" + base64.b64encode(fake_protect(json.dumps(payload).encode("utf-8"))).decode(),
                        encoding="utf-8",
                    )
                    self.assertEqual(credentials.load_dpapi_credentials(b64_file), payload)

                    # client_from_credentials uses explicit DPAPI file even without env vars.
                    with patch.dict(os.environ, {}, clear=True):
                        c = credentials.client_from_credentials(cred_file)
                        self.assertEqual(c.endpoint, SYNTHETIC_URL)
                        self.assertEqual(c.token, PRODUCER_TOKEN)

                    # On POSIX/CI without explicit DPAPI file, falls back cleanly to env vars.
                    with patch.object(sys, "platform", "linux"):
                        with patch.dict(
                            os.environ,
                            {"MAS_DATA_HUB_URL": "http://127.0.0.1:9000", "MAS_DATA_HUB_TOKEN": "env-tok"},
                            clear=True,
                        ):
                            c_env = credentials.client_from_credentials(state_dir=state_dir)
                            self.assertEqual(c_env.endpoint, "http://127.0.0.1:9000")
                            self.assertEqual(c_env.token, "env-tok")

    def test_real_windows_dpapi_roundtrip_when_on_windows(self):
        if sys.platform != "win32":
            return
        payload = {
            "MAS_DATA_HUB_URL": SYNTHETIC_URL,
            "MAS_DATA_HUB_TOKEN": PRODUCER_TOKEN,
            "MAS_DATA_HUB_CF_ACCESS_CLIENT_ID": SYNTHETIC_ACCESS_ID,
            "MAS_DATA_HUB_CF_ACCESS_CLIENT_SECRET": SYNTHETIC_ACCESS_SECRET,
        }
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "win.dpapi"
            res = credentials.store_dpapi_credentials(target, payload)
            self.assertTrue(res["stored"])
            raw = target.read_bytes()
            self.assertNotIn(PRODUCER_TOKEN.encode(), raw)
            self.assertEqual(credentials.load_dpapi_credentials(target), payload)


@unittest.skipUnless(HAS_API, "FastAPI/httpx service test dependencies not installed")
class WatSyncPhase3CliTests(unittest.TestCase):
    def setUp(self):
        from fastapi.testclient import TestClient
        from whatsapp_transcriber.data_hub.conversation_sync_api import create_app

        self.oracle = AuthOracle()
        self.admin = self.oracle.create_principal(_sha(ADMIN_TOKEN), "admin", "synthetic-admin")
        self.producer = self.oracle.create_principal(_sha(PRODUCER_TOKEN), "producer", "synthetic-producer")
        self.tc = TestClient(create_app(self.oracle, ()))
        self._state_tmp = tempfile.TemporaryDirectory(prefix="wat-p3-state-")
        self.addCleanup(self._state_tmp.cleanup)
        self.state_dir = Path(self._state_tmp.name)

    @contextlib.contextmanager
    def _proxy(self):
        proxy = _PathTestClientProxy(self.tc, PRODUCER_TOKEN)
        with patch.dict(os.environ, {"WAT_SYNC_STATE_DIR": str(self.state_dir)}, clear=False):
            with patch(
                "whatsapp_transcriber.data_hub.cli.client_from_credentials",
                return_value=proxy,
            ):
                yield proxy

    def test_conversations_commands_alias_resolution_and_ambiguous_rejection(self):
        with self._proxy():
            out1 = io.StringIO()
            with contextlib.redirect_stdout(out1):
                wat_sync_main(["conversations", "create", "--name", "Synthetic Group Alpha"])
            c1 = json.loads(out1.getvalue())
            self.assertTrue(c1["created"])
            cid1 = c1["conversation_id"]

            # Repeating create is idempotent and returns same UUID.
            out2 = io.StringIO()
            with contextlib.redirect_stdout(out2):
                wat_sync_main(["conversations", "create", "--name", "Synthetic Group Alpha"])
            c2 = json.loads(out2.getvalue())
            self.assertFalse(c2["created"])
            self.assertEqual(c2["conversation_id"], cid1)

            # Alias persisted under state_dir.
            aliases = json.loads((self.state_dir / "aliases.json").read_text(encoding="utf-8"))
            self.assertEqual(aliases["aliases"]["synthetic group alpha"]["conversation_id"], cid1)

            listed_out = io.StringIO()
            with contextlib.redirect_stdout(listed_out):
                wat_sync_main(["conversations", "list"])
            self.assertEqual([x["conversation_id"] for x in json.loads(listed_out.getvalue())["conversations"]], [cid1])

        # Update --name resolves existing local alias across different work-dirs.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "src"
            src.mkdir()
            (src / "_chat.txt").write_text("15/12/2026, 10:00 - Alice: Hello\n", encoding="utf-8")
            out = io.StringIO()
            with self._proxy(), contextlib.redirect_stdout(out):
                wat_sync_main([
                    "update",
                    "--name",
                    "Synthetic Group Alpha",
                    "--source",
                    str(src),
                    "--work-dir",
                    str(root / "work_a"),
                ])
            self.assertEqual(json.loads(out.getvalue())["conversation_id"], cid1)

            # Missing local alias falls back to unambiguous remote label match and saves alias.
            (self.state_dir / "aliases.json").unlink()
            out_remote = io.StringIO()
            with self._proxy(), contextlib.redirect_stdout(out_remote):
                wat_sync_main([
                    "update",
                    "--name",
                    "synthetic group alpha",
                    "--source",
                    str(src),
                    "--work-dir",
                    str(root / "work_b"),
                ])
            self.assertEqual(json.loads(out_remote.getvalue())["conversation_id"], cid1)
            self.assertTrue((self.state_dir / "aliases.json").is_file())

            # Unknown name fails cleanly without --create.
            err_unknown = io.StringIO()
            with self._proxy(), contextlib.redirect_stderr(err_unknown):
                with self.assertRaises(SystemExit) as cm:
                    wat_sync_main([
                        "update",
                        "--name",
                        "Brand New Group",
                        "--source",
                        str(src),
                        "--work-dir",
                        str(root / "work_unknown"),
                    ])
            self.assertEqual(cm.exception.code, 1)
            self.assertIn("--create", err_unknown.getvalue())

            # With --create, provisions idempotently and saves alias.
            out_create = io.StringIO()
            with self._proxy(), contextlib.redirect_stdout(out_create):
                wat_sync_main([
                    "update",
                    "--name",
                    "Brand New Group",
                    "--create",
                    "--source",
                    str(src),
                    "--work-dir",
                    str(root / "work_created"),
                ])
            new_cid = json.loads(out_create.getvalue())["conversation_id"]
            self.assertNotEqual(new_cid, cid1)

            # Ambiguous duplicate remote labels must be rejected cleanly (no guessing).
            self.oracle.create_conversation(self.producer["principal_id"], "Duplicate Label", "dup-1")
            self.oracle.create_conversation(self.producer["principal_id"], "duplicate label", "dup-2")
            err_dup = io.StringIO()
            with self._proxy(), contextlib.redirect_stderr(err_dup):
                with self.assertRaises(SystemExit) as cm_dup:
                    wat_sync_main([
                        "update",
                        "--name",
                        "Duplicate Label",
                        "--source",
                        str(src),
                        "--work-dir",
                        str(root / "work_dup"),
                    ])
            self.assertEqual(cm_dup.exception.code, 1)
            self.assertIn("ambiguous", err_dup.getvalue())

    def test_text_only_and_dry_run_flags(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "src"
            src.mkdir()
            chat = "\n".join([
                "15/12/2026, 10:00 - Alice: Start",
                "15/12/2026, 10:15 - ~MemberA added ~MemberB.",
                "15/12/2026, 10:05 - Bob: Doc.pdf (file attached)",
            ])
            (src / "_chat.txt").write_text(chat, encoding="utf-8")
            (src / "Doc.pdf").write_bytes(b"%PDF-1.4 synthetic")
            work = root / "work_dry"

            # --text-only combined with --ocr or --stt-model-dir fails fast.
            for bad_extra in (["--ocr"], ["--stt-model-dir", str(src)]):
                err = io.StringIO()
                with self._proxy(), contextlib.redirect_stderr(err):
                    with self.assertRaises(SystemExit):
                        wat_sync_main([
                            "update",
                            "--name",
                            "Preview Chat",
                            "--create",
                            "--source",
                            str(src),
                            "--work-dir",
                            str(work),
                            "--text-only",
                            *bad_extra,
                        ])
                self.assertIn("--text-only", err.getvalue())

            # --dry-run reports planned create, date_order, normalization, media counts with ZERO remote writes.
            out_dry = io.StringIO()
            with self._proxy() as proxy, contextlib.redirect_stdout(out_dry):
                wat_sync_main([
                    "update",
                    "--name",
                    "Preview Chat",
                    "--create",
                    "--source",
                    str(src),
                    "--work-dir",
                    str(work),
                    "--dry-run",
                    "--ocr",
                    "--clean-media",
                ])
            dry = json.loads(out_dry.getvalue())
            self.assertTrue(dry["dry_run"])
            self.assertEqual(dry["planned_action"], "create")
            self.assertIsNone(dry["conversation_id"])
            self.assertEqual(dry["reconciliation"]["date_order"], "dmy")
            self.assertEqual(len(dry["reconciliation"]["system_event_normalizations"]), 1)
            self.assertEqual(dry["media"]["staged_file_count"], 1)
            self.assertEqual(dry["media"]["attachments_by_type"], {"document": 1})
            self.assertTrue(dry["media"]["planned_ocr"])
            self.assertTrue(dry["media"]["clean_media"])
            self.assertEqual(proxy.write_calls, [])
            self.assertFalse(work.exists())

            # --text-only skips media extraction and completes cleanly.
            out_txt = io.StringIO()
            with self._proxy(), contextlib.redirect_stdout(out_txt):
                wat_sync_main([
                    "update",
                    "--name",
                    "Preview Chat",
                    "--create",
                    "--source",
                    str(src),
                    "--work-dir",
                    str(root / "work_text"),
                    "--text-only",
                ])
            txt_summary = json.loads(out_txt.getvalue())
            self.assertEqual(txt_summary["status"], "completed")
            self.assertIsNone(txt_summary["extraction"])

    def test_clean_media_preserves_on_failure_and_cleans_after_completion(self):
        chat = "15/12/2026, 10:00 - Alice: Doc.pdf (file attached)\n"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            zpath = root / "export.zip"
            with zipfile.ZipFile(zpath, "w") as zf:
                zf.writestr("_chat.txt", chat)
                zf.writestr("Doc.pdf", b"%PDF-1.4 synthetic-clean")
            original_bytes = zpath.read_bytes()
            work = root / "work_clean"

            compute_log = []

            def proc_factory(**kw):
                return _CountingOcrProcessors(compute_log, **kw)

            # Fail during enrich: staged media MUST be preserved for --resume!
            proxy_fail = _PathTestClientProxy(self.tc, PRODUCER_TOKEN)
            with patch.dict(os.environ, {"WAT_SYNC_STATE_DIR": str(self.state_dir)}, clear=False):
                with patch(
                    "whatsapp_transcriber.data_hub.cli.client_from_credentials",
                    return_value=proxy_fail,
                ):
                    with patch(
                        "whatsapp_transcriber.data_hub.local_extract.NativeProcessors",
                        side_effect=proc_factory,
                    ):
                        with patch.object(proxy_fail, "enrich", side_effect=RuntimeError("transient error")):
                            with contextlib.redirect_stderr(io.StringIO()):
                                with self.assertRaises(SystemExit):
                                    wat_sync_main([
                                        "update",
                                        "--name",
                                        "Clean Media Group",
                                        "--create",
                                        "--source",
                                        str(zpath),
                                        "--work-dir",
                                        str(work),
                                        "--ocr",
                                        "--clean-media",
                                    ])
            self.assertTrue((work / "source" / "media" / "Doc.pdf").is_file())
            self.assertTrue((work / "stage").exists())

            # Resume succeeds, cleans staged media, preserves originals & text receipts/deltas.
            out_ok = io.StringIO()
            with self._proxy(), patch(
                "whatsapp_transcriber.data_hub.local_extract.NativeProcessors",
                side_effect=lambda **kw: _CountingOcrProcessors(compute_log, fail_after_first_compute=True, **kw),
            ), contextlib.redirect_stdout(out_ok):
                wat_sync_main([
                    "update",
                    "--name",
                    "Clean Media Group",
                    "--work-dir",
                    str(work),
                    "--resume",
                ])
            summary = json.loads(out_ok.getvalue())
            self.assertEqual(summary["status"], "completed")
            self.assertTrue(summary["media_cleaned"])
            self.assertFalse((work / "source" / "media").exists())
            self.assertFalse((work / "stage").exists())
            self.assertTrue((work / "pending-import.json").is_file())
            self.assertTrue((work / "commit-receipt.json").is_file())
            self.assertTrue((work / "delta" / "delta.json").is_file())
            self.assertEqual(zpath.read_bytes(), original_bytes)

            # Idempotent --resume after media cleanup still returns verified summary.
            out_done = io.StringIO()
            with self._proxy(), contextlib.redirect_stdout(out_done):
                wat_sync_main([
                    "update",
                    "--name",
                    "Clean Media Group",
                    "--work-dir",
                    str(work),
                    "--resume",
                ])
            self.assertEqual(json.loads(out_done.getvalue()), summary)


if __name__ == "__main__":
    unittest.main()
