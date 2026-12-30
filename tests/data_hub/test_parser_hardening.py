"""Synthetic regression tests for WAT #9 Phase 1: parser hardening & reconciliation.

Covers whole-export DMY/MDY detection, ambiguity and contradiction protection,
persisted conversation date-order reuse across incremental syncs, and bounded
WhatsApp system-event timestamp inversion handling with intact attachment
provenance and receipt reporting.

All fixtures are strictly synthetic (no real names, phone numbers, or private
chat content).
"""
from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

from tests.data_hub.test_conversation_sync_service import CID, Oracle
from tests.data_hub.test_wat_sync_cli import (
    HAS_API,
    _CountingOcrProcessors,
    _PagedOracle,
    _TestClientProxy,
)
from whatsapp_transcriber.data_hub.cli import main as wat_sync_main
from whatsapp_transcriber.data_hub.client import prepare_with_metadata
from whatsapp_transcriber.data_hub.windowed_reconciliation import (
    MAX_SYSTEM_EVENT_INVERSION_SECONDS,
    parse_observations,
    parse_observations_with_metadata,
    propose_windowed,
)
from whatsapp_transcriber.parser import (
    detect_date_order,
    is_recognized_system_event,
    parse_chat_log,
)

HASH_AUDIO = "a" * 64
HASH_DOC = "b" * 64


class DateFormatDetectionTests(unittest.TestCase):
    def test_dmy_export_detection_whole_export_2digit_and_4digit_year(self):
        chat_2y = (
            "03/04/26, 09:00 - Alice: Early April note\n"
            "15/04/26, 10:00 - Bob: Unambiguous DMY date\n"
        )
        self.assertEqual(detect_date_order(chat_2y), "dmy")
        msgs = parse_chat_log(chat_2y)
        self.assertEqual([m.date_iso for m in msgs], ["2026-04-03", "2026-04-15"])

        chat_4y = (
            "03/04/2026, 09:00 - Alice: Early April note\n"
            "15/04/2026, 10:00 - Bob: Unambiguous DMY date\n"
        )
        self.assertEqual(detect_date_order(chat_4y), "dmy")
        msgs_4y = parse_chat_log(chat_4y)
        self.assertEqual([m.date_iso for m in msgs_4y], ["2026-04-03", "2026-04-15"])

    def test_mdy_export_detection_whole_export_2digit_and_4digit_year(self):
        chat_2y = (
            "12/05/26, 9:00 AM - Alice: Early December note\n"
            "12/15/26, 9:05 AM - Bob: Unambiguous MDY date\n"
        )
        self.assertEqual(detect_date_order(chat_2y), "mdy")
        msgs = parse_chat_log(chat_2y)
        self.assertEqual([m.date_iso for m in msgs], ["2026-12-05", "2026-12-15"])

        chat_4y = (
            "[12/05/2026, 09:00:00] Alice: Early December note\n"
            "[12/15/2026, 09:05:10] Bob: Unambiguous MDY date\n"
        )
        self.assertEqual(detect_date_order(chat_4y), "mdy")
        msgs_4y = parse_chat_log(chat_4y)
        self.assertEqual([m.date_iso for m in msgs_4y], ["2026-12-05", "2026-12-15"])

    def test_exclusively_ambiguous_dates_require_explicit_order(self):
        ambiguous_chat = (
            "03/04/26, 09:00 - Alice: First message\n"
            "03/05/26, 09:10 - Bob: Second message\n"
        )
        with self.assertRaisesRegex(ValueError, "--date-order"):
            detect_date_order(ambiguous_chat)
        with self.assertRaisesRegex(ValueError, "--date-order"):
            parse_chat_log(ambiguous_chat)
        with self.assertRaisesRegex(ValueError, "--date-order"):
            parse_observations(ambiguous_chat)

        dmy_msgs = parse_chat_log(ambiguous_chat, date_order="dmy")
        self.assertEqual([m.date_iso for m in dmy_msgs], ["2026-04-03", "2026-05-03"])

        mdy_msgs = parse_chat_log(ambiguous_chat, date_order="mdy")
        self.assertEqual([m.date_iso for m in mdy_msgs], ["2026-03-04", "2026-03-05"])

    def test_contradictory_date_evidence_aborts_cleanly(self):
        contradictory = (
            "15/12/26, 09:00 - Alice: DMY evidence\n"
            "12/15/26, 09:05 - Bob: MDY evidence\n"
        )
        with self.assertRaisesRegex(ValueError, "Contradictory"):
            detect_date_order(contradictory)
        with self.assertRaisesRegex(ValueError, "Contradictory"):
            parse_chat_log(contradictory, date_order="dmy")
        with self.assertRaisesRegex(ValueError, "Contradictory"):
            parse_chat_log(contradictory, date_order="mdy")

        # Explicit date_order contradicting unambiguous export evidence also fails.
        dmy_only = "15/12/26, 09:00 - Alice: DMY evidence\n"
        with self.assertRaisesRegex(ValueError, "contradicts"):
            parse_chat_log(dmy_only, date_order="mdy")


class BoundedSystemEventInversionTests(unittest.TestCase):
    def test_recognized_system_event_classifier(self):
        self.assertTrue(is_recognized_system_event("~MemberA added ~MemberB."))
        self.assertTrue(is_recognized_system_event("~MemberA adicionou ~MemberB"))
        self.assertTrue(is_recognized_system_event("Alice joined using this group's invite link"))
        self.assertTrue(is_recognized_system_event("Messages and calls are end-to-end encrypted."))
        self.assertFalse(is_recognized_system_event("Unrecognized custom notice without verb"))
        self.assertFalse(is_recognized_system_event(""))

    def test_bounded_system_event_inversion_preserves_ordinals_and_attachments(self):
        chat = "\n".join([
            "15/12/2026, 10:00 - Alice: Thread start",
            "15/12/2026, 10:25 - ~MemberA added ~MemberB.",
            "15/12/2026, 10:05 - Bob: PTT-20261215-WA0001.opus (file attached)",
            "15/12/2026, 10:06 - Alice: Contract.pdf (file attached)",
        ])
        rows, meta = parse_observations_with_metadata(
            chat,
            attachment_hashes={3: HASH_AUDIO, 4: HASH_DOC},
        )
        self.assertEqual(meta["date_order"], "dmy")
        self.assertEqual(len(rows), 4)

        # Original ordinals, source lines, and raw timestamps remain intact.
        self.assertEqual([r.ordinal for r in rows], [1, 2, 3, 4])
        self.assertEqual([r.source_line for r in rows], [1, 2, 3, 4])
        self.assertEqual(rows[1].raw_timestamp, "15/12/2026 10:25")
        self.assertEqual(rows[1].timestamp, "2026-12-15 10:05:00")
        self.assertTrue(rows[1].is_system)

        # Attachment associations stay bound to their original ordinals.
        self.assertEqual((rows[2].attachment_filename, rows[2].attachment_sha256), ("PTT-20261215-WA0001.opus", HASH_AUDIO))
        self.assertEqual((rows[3].attachment_filename, rows[3].attachment_sha256), ("Contract.pdf", HASH_DOC))

        # Normalization metadata is reported accurately.
        self.assertEqual(len(meta["system_event_normalizations"]), 1)
        norm = meta["system_event_normalizations"][0]
        self.assertEqual(norm["ordinal"], 2)
        self.assertEqual(norm["source_line"], 2)
        self.assertEqual(norm["raw_timestamp"], "15/12/2026 10:25")
        self.assertEqual(norm["original_timestamp"], "2026-12-15 10:25:00")
        self.assertEqual(norm["normalized_timestamp"], "2026-12-15 10:05:00")
        self.assertEqual(norm["delta_seconds"], 1200)
        self.assertEqual(norm["reason"], "bounded_system_event_inversion")

        # Reconciliation against the same export matches cleanly.
        self.assertEqual(
            propose_windowed(rows, rows),
            [("match", (0,)), ("match", (1,)), ("match", (2,)), ("match", (3,))],
        )

    def test_exact_30_minute_boundary_allowed_and_31_minute_rejected(self):
        at_bound = "\n".join([
            "15/12/2026, 10:00 - Alice: Start",
            "15/12/2026, 10:35 - ~MemberA added ~MemberB.",
            "15/12/2026, 10:05 - Bob: Reply",
        ])
        rows, meta = parse_observations_with_metadata(at_bound)
        self.assertEqual(meta["system_event_normalizations"][0]["delta_seconds"], MAX_SYSTEM_EVENT_INVERSION_SECONDS)
        self.assertEqual(rows[1].timestamp, "2026-12-15 10:05:00")

        beyond_bound = "\n".join([
            "15/12/2026, 10:00 - Alice: Start",
            "15/12/2026, 10:36 - ~MemberA added ~MemberB.",
            "15/12/2026, 10:05 - Bob: Reply",
        ])
        with self.assertRaisesRegex(ValueError, "not chronological"):
            parse_observations(beyond_bound)

    def test_out_of_order_ordinary_user_messages_still_rejected(self):
        user_inversion = "\n".join([
            "15/12/2026, 10:00 - Alice: First",
            "15/12/2026, 10:15 - Bob: Second out of order",
            "15/12/2026, 10:05 - Carol: Third earlier",
        ])
        with self.assertRaisesRegex(ValueError, "not chronological"):
            parse_observations(user_inversion)

        # Even when a recognized system event sits between two out-of-order user messages,
        # the underlying user-message inversion is still rejected.
        masked_user_inversion = "\n".join([
            "15/12/2026, 10:10 - Alice: Later user message",
            "15/12/2026, 10:20 - ~MemberA added ~MemberB.",
            "15/12/2026, 10:05 - Bob: Earlier user message",
        ])
        with self.assertRaisesRegex(ValueError, "not chronological"):
            parse_observations(masked_user_inversion)

        # Unrecognized system message inversion is also rejected.
        unrecognized_sys = "\n".join([
            "15/12/2026, 10:00 - Alice: First",
            "15/12/2026, 10:10 - Unrecognized system banner",
            "15/12/2026, 10:05 - Bob: Second",
        ])
        with self.assertRaisesRegex(ValueError, "not chronological"):
            parse_observations(unrecognized_sys)

        # Masked user inversion with right-side system event is still rejected.
        masked_right_user_inversion = "\n".join([
            "15/12/2026, 16:14 - Alice: Later user message",
            "15/12/2026, 16:10 - ~MemberA added ~MemberB.",
            "15/12/2026, 16:12 - Bob: Earlier user message",
        ])
        with self.assertRaisesRegex(ValueError, "not chronological"):
            parse_observations(masked_right_user_inversion)

    def test_right_side_and_bidirectional_system_event_inversions(self):
        chat = "\n".join([
            "15/12/2026, 10:00 - Alice: Thread start",
            "15/12/2026, 10:25 - ~MemberA added ~MemberB.",
            "15/12/2026, 10:05 - Bob: PTT-20261215-WA0001.opus (file attached)",
            "15/12/2026, 16:14 - Carol: Before system add",
            "15/12/2026, 16:13 - ~MemberB added ~MemberC.",
            "15/12/2026, 16:15 - Dave: Contract.pdf (file attached)",
        ])
        rows, meta = parse_observations_with_metadata(
            chat,
            attachment_hashes={3: HASH_AUDIO, 6: HASH_DOC},
        )
        self.assertEqual([r.ordinal for r in rows], [1, 2, 3, 4, 5, 6])
        self.assertEqual(rows[1].raw_timestamp, "15/12/2026 10:25")
        self.assertEqual(rows[1].timestamp, "2026-12-15 10:05:00")
        self.assertEqual(rows[4].raw_timestamp, "15/12/2026 16:13")
        self.assertEqual(rows[4].timestamp, "2026-12-15 16:14:00")
        self.assertEqual((rows[2].attachment_sha256, rows[5].attachment_sha256), (HASH_AUDIO, HASH_DOC))

        norms = meta["system_event_normalizations"]
        self.assertEqual(len(norms), 2)
        self.assertEqual((norms[0]["ordinal"], norms[0]["direction"]), (2, "backward"))
        self.assertEqual((norms[1]["ordinal"], norms[1]["direction"]), (5, "forward"))
        self.assertEqual(norms[1]["delta_seconds"], 60)

        # Right-side 30m boundary allowed, 31m rejected.
        right_at_bound = "\n".join([
            "15/12/2026, 16:30 - Alice: Before",
            "15/12/2026, 16:00 - ~MemberA added ~MemberB.",
            "15/12/2026, 16:31 - Bob: After",
        ])
        rows_b, meta_b = parse_observations_with_metadata(right_at_bound)
        self.assertEqual(rows_b[1].timestamp, "2026-12-15 16:30:00")
        self.assertEqual(meta_b["system_event_normalizations"][0]["delta_seconds"], MAX_SYSTEM_EVENT_INVERSION_SECONDS)

        right_beyond_bound = "\n".join([
            "15/12/2026, 16:31 - Alice: Before",
            "15/12/2026, 16:00 - ~MemberA added ~MemberB.",
            "15/12/2026, 16:32 - Bob: After",
        ])
        with self.assertRaisesRegex(ValueError, "not chronological"):
            parse_observations(right_beyond_bound)

    def test_prepare_with_metadata_preserves_attachment_hashes_with_inversion(self):
        chat = "\n".join([
            "12/15/26, 10:00 - Alice: Start",
            "12/15/26, 10:20 - ~MemberA added ~MemberB.",
            "12/15/26, 10:05 - Bob: AudioNote.opus (file attached)",
            "12/15/26, 10:06 - Alice: Sheet.pdf (file attached)",
        ])
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            chat_path = root / "_chat.txt"
            chat_path.write_text(chat, encoding="utf-8")
            audio_bytes = b"synthetic-audio-bytes"
            pdf_bytes = b"%PDF-1.4 synthetic"
            (root / "AudioNote.opus").write_bytes(audio_bytes)
            (root / "Sheet.pdf").write_bytes(pdf_bytes)

            pending, meta = prepare_with_metadata(CID, 0, chat_path, root)
            obs = pending["operation"]["observations"]
            self.assertEqual(meta["date_order"], "mdy")
            self.assertEqual(len(meta["system_event_normalizations"]), 1)
            self.assertEqual(obs[1]["raw_timestamp"], "12/15/26 10:20")
            self.assertEqual(obs[1]["timestamp"], "2026-12-15 10:05:00")
            self.assertEqual(obs[2]["ordinal"], 3)
            self.assertEqual(obs[2]["attachment_sha256"], sha256(audio_bytes).hexdigest())
            self.assertEqual(obs[3]["ordinal"], 4)
            self.assertEqual(obs[3]["attachment_sha256"], sha256(pdf_bytes).hexdigest())


@unittest.skipUnless(HAS_API, "FastAPI/httpx service test dependencies not installed")
class WatSyncParserHardeningCliTests(unittest.TestCase):
    def setUp(self):
        from fastapi.testclient import TestClient
        from whatsapp_transcriber.data_hub.conversation_sync_api import (
            create_app,
            grants_from_json,
        )

        self.oracle = _PagedOracle()
        self.writer_token = "writer-secret-token"
        grants = grants_from_json(
            json.dumps(
                [
                    {
                        "conversation_id": CID,
                        "token_sha256": sha256(self.writer_token.encode()).hexdigest(),
                        "permissions": ["read", "import", "enrich", "cache"],
                    }
                ]
            )
        )
        self.tc = TestClient(create_app(self.oracle, grants))

    @contextlib.contextmanager
    def _env_and_proxy(self):
        proxy = _TestClientProxy(self.tc, self.writer_token)
        state_dir = getattr(self, "_state_dir", None)
        if state_dir is None:
            self._state_tmp = tempfile.TemporaryDirectory(prefix="wat-ph-state-")
            self.addCleanup(self._state_tmp.cleanup)
            self._state_dir = self._state_tmp.name
        with patch.dict("os.environ", {"WAT_SYNC_STATE_DIR": self._state_dir}, clear=False):
            with patch("whatsapp_transcriber.data_hub.client.Client.from_env", return_value=proxy):
                yield proxy

    def test_saved_date_order_reused_across_incremental_syncs_and_receipt_reports_inversion(self):
        # First export: MDY with bounded system-event inversion + adjacent OCR attachment.
        export_1 = "\n".join([
            "12/15/26, 10:00 - Alice: Kickoff",
            "12/15/26, 10:18 - ~MemberA added ~MemberB.",
            "12/15/26, 10:05 - Bob: Doc.pdf (file attached)",
        ])
        # Second incremental export: exclusively ambiguous dates (01/02/27 -> 2027-01-02 under saved MDY).
        export_2 = export_1 + "\n01/02/27, 11:00 - Alice: Follow-up on ambiguous date\n"

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src_1 = root / "src_1"
            src_1.mkdir()
            (src_1 / "_chat.txt").write_text(export_1, encoding="utf-8")
            pdf_bytes = b"%PDF-1.4 synthetic-contract"
            (src_1 / "Doc.pdf").write_bytes(pdf_bytes)

            work_1 = root / "work_1"
            compute_log = []

            def proc_factory(**kw):
                return _CountingOcrProcessors(compute_log, **kw)

            out_1 = io.StringIO()
            with self._env_and_proxy(), patch(
                "whatsapp_transcriber.data_hub.local_extract.NativeProcessors",
                side_effect=proc_factory,
            ), contextlib.redirect_stdout(out_1):
                wat_sync_main([
                    "update",
                    "--conversation", CID,
                    "--source", str(src_1),
                    "--work-dir", str(work_1),
                    "--ocr",
                ])

            summary_1 = json.loads(out_1.getvalue())
            self.assertEqual(summary_1["status"], "completed")
            self.assertEqual(summary_1["new_count"], 3)
            self.assertEqual(summary_1["reconciliation"]["date_order"], "mdy")
            self.assertEqual(len(summary_1["reconciliation"]["system_event_normalizations"]), 1)
            norm = summary_1["reconciliation"]["system_event_normalizations"][0]
            self.assertEqual(norm["ordinal"], 2)
            self.assertEqual(norm["original_timestamp"], "2026-12-15 10:18:00")
            self.assertEqual(norm["normalized_timestamp"], "2026-12-15 10:05:00")
            self.assertEqual(norm["delta_seconds"], 780)

            # Commit receipt also records the reconciliation metadata.
            receipt_1 = json.loads(Path(summary_1["receipt_path"]).read_text("utf-8"))
            self.assertEqual(receipt_1["reconciliation"], summary_1["reconciliation"])

            # OCR ran against the exact Doc.pdf SHA-256 at ordinal 3.
            self.assertEqual(len(compute_log), 1)
            self.assertEqual(compute_log[0][0], sha256(pdf_bytes).hexdigest())

            # Second incremental sync with exclusively ambiguous delta succeeds WITHOUT --date-order
            # by reusing the persisted conversation date_order ("mdy").
            src_2 = root / "src_2"
            src_2.mkdir()
            (src_2 / "_chat.txt").write_text(
                "01/02/27, 11:00 - Alice: Follow-up on ambiguous date\n",
                encoding="utf-8",
            )
            work_2 = root / "work_2"
            out_2 = io.StringIO()
            with self._env_and_proxy(), contextlib.redirect_stdout(out_2):
                wat_sync_main([
                    "update",
                    "--conversation", CID,
                    "--source", str(src_2),
                    "--work-dir", str(work_2),
                ])
            summary_2 = json.loads(out_2.getvalue())
            self.assertEqual(summary_2["reconciliation"]["date_order"], "mdy")
            pending_2 = json.loads(Path(summary_2["pending_path"]).read_text("utf-8"))
            self.assertEqual(
                pending_2["operation"]["observations"][0]["timestamp"],
                "2027-01-02 11:00:00",
            )

    def test_ambiguous_export_fails_without_flag_and_succeeds_with_date_order(self):
        ambiguous = "03/04/26, 10:00 - Alice: Ambiguous date only\n"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "src"
            src.mkdir()
            (src / "_chat.txt").write_text(ambiguous, encoding="utf-8")

            err = io.StringIO()
            with self._env_and_proxy(), contextlib.redirect_stderr(err):
                with self.assertRaises(SystemExit) as cm:
                    wat_sync_main([
                        "update",
                        "--conversation", CID,
                        "--source", str(src),
                        "--work-dir", str(root / "work_fail"),
                    ])
            self.assertEqual(cm.exception.code, 1)
            self.assertIn("--date-order", err.getvalue())

            out = io.StringIO()
            with self._env_and_proxy(), contextlib.redirect_stdout(out):
                wat_sync_main([
                    "update",
                    "--conversation", CID,
                    "--source", str(src),
                    "--work-dir", str(root / "work_ok"),
                    "--date-order", "dmy",
                ])
            summary = json.loads(out.getvalue())
            self.assertEqual(summary["reconciliation"]["date_order"], "dmy")
            pending = json.loads(Path(summary["pending_path"]).read_text("utf-8"))
            self.assertEqual(
                pending["operation"]["observations"][0]["timestamp"],
                "2026-04-03 10:00:00",
            )


if __name__ == "__main__":
    unittest.main()
