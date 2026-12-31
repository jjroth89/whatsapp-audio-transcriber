"""Synthetic tests for CUDA 12 preflight, fatal-error fail-fast, and parallel process_pending."""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

from tests.data_hub.test_conversation_sync_service import CID, Oracle
from tests.data_hub.test_native_extraction import key as extraction_key, native_audio, native_pdf
from whatsapp_transcriber import hardware
from whatsapp_transcriber.data_hub.client import prepare
from whatsapp_transcriber.data_hub.local_extract import (
    NativeProcessors,
    _is_fatal_extraction_error,
    process_pending,
)
from whatsapp_transcriber.data_hub.native_extraction import normalize_native
from whatsapp_transcriber.data_hub.postgres_journal import canonical


class _MemoryClient:
    """Thread-safe minimal client double for testing concurrent cache & sequential enrich."""

    def __init__(self, oracle: Oracle):
        self.oracle = oracle
        self._lock = threading.Lock()
        self.enrich_order: list[str] = []
        self.enrich_calls = 0

    def submit(self, pending):
        op = {"kind": "import", **pending["operation"]}
        with self._lock:
            return self.oracle.apply(pending["conversation_id"], op)

    def head(self, cid):
        with self._lock:
            return self.oracle.head(cid)

    def cache(self, cid, key):
        from whatsapp_transcriber.data_hub.postgres_journal import digest
        with self._lock:
            return self.oracle.ledger(cid).cache_lookup(digest(key))["attempt"]

    def enrich(self, cid, op):
        with self._lock:
            self.enrich_calls += 1
            self.enrich_order.append(op["extraction_key"]["content_sha256"])
            return self.oracle.apply(cid, {"kind": "enrich", **op})


class _ParallelFakeProcessors:
    def __init__(self, *, error_map=None, delay_s=0.05, stt_workers=4, ocr_workers=2):
        self.error_map = error_map or {}
        self.delay_s = delay_s
        self.stt_workers = stt_workers
        self.ocr_workers = ocr_workers
        self.preflight_calls = []
        self.active = 0
        self.max_active = 0
        self._lock = threading.Lock()

    def preflight(self, kinds):
        self.preflight_calls.append(frozenset(kinds))

    def key_for(self, cid, row):
        if row["attachment_type"] == "audio":
            return extraction_key(cid, row["attachment_sha256"], "stt")
        if row["attachment_type"] in ("document", "image"):
            return extraction_key(cid, row["attachment_sha256"], "ocr")
        return None

    def compute(self, key, path):
        sha = key["content_sha256"]
        if sha in self.error_map:
            raise self.error_map[sha]
        with self._lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        try:
            time.sleep(self.delay_s)
            if key["kind"] == "stt":
                return normalize_native("stt", native_audio(f"tx-{sha[:6]}"))
            return normalize_native("ocr", native_pdf(partial=False))
        finally:
            with self._lock:
                self.active -= 1


class CudaPreflightAndScalingTests(unittest.TestCase):
    def test_recommended_workers_and_batch_size(self):
        p3090 = hardware.HardwareProfile("cuda", "float16", "RTX 3090", 24576, True, 1, "")
        self.assertEqual(hardware.recommended_stt_workers(p3090), 4)
        self.assertEqual(hardware.recommended_batch_size(p3090), 16)
        self.assertEqual(hardware.recommended_stt_workers(p3090, 2), 2)
        self.assertEqual(hardware.recommended_batch_size(p3090, 8), 8)

        p8g = hardware.HardwareProfile("cuda", "float16", "RTX 3070", 8192, True, 1, "")
        self.assertEqual(hardware.recommended_stt_workers(p8g), 2)
        self.assertEqual(hardware.recommended_batch_size(p8g), 8)

        pcpu = hardware.HardwareProfile("cpu", "int8", None, None, False, 0, "")
        self.assertEqual(hardware.recommended_stt_workers(pcpu), 1)
        self.assertEqual(hardware.recommended_batch_size(pcpu), 4)
        self.assertEqual(hardware.recommended_batch_size(pcpu, 16), 4)

    def test_verify_cuda_runtime_missing_cublas_raises_actionable_error(self):
        with patch.object(sys, "platform", "win32"):
            with patch.object(hardware, "configure_system_cuda_paths", return_value=[]):
                with patch.object(hardware.ctypes, "WinDLL", side_effect=OSError("missing"), create=True):
                    with self.assertRaisesRegex(RuntimeError, "cublas64_12.dll"):
                        hardware.verify_cuda_runtime()

    def test_fatal_error_detection(self):
        self.assertTrue(_is_fatal_extraction_error(RuntimeError("Library cublas64_12.dll is not found or cannot be loaded")))
        self.assertTrue(_is_fatal_extraction_error(RuntimeError("CUDA out of memory")))
        self.assertTrue(_is_fatal_extraction_error(MemoryError("oom")))
        self.assertTrue(_is_fatal_extraction_error(ImportError("missing mod")))
        self.assertFalse(_is_fatal_extraction_error(ValueError("corrupt audio frame")))


class ParallelProcessPendingTests(unittest.TestCase):
    def _build_fixture(self, root: Path):
        lines = [
            "15/12/2026, 10:00 - Alice: A1.opus (file attached)",
            "15/12/2026, 10:01 - Bob: A2.opus (file attached)",
            "15/12/2026, 10:02 - Carol: A3.opus (file attached)",
            "15/12/2026, 10:03 - Alice: D1.pdf (file attached)",
        ]
        blobs = {
            "A1.opus": b"audio-one",
            "A2.opus": b"audio-two",
            "A3.opus": b"audio-three",
            "D1.pdf": b"%PDF-1.4 doc-one",
        }
        chat = root / "_chat.txt"
        chat.write_text("\n".join(lines) + "\n", encoding="utf-8")
        media = root / "media"
        media.mkdir()
        for name, data in blobs.items():
            (media / name).write_bytes(data)
        pending = prepare(CID, 0, chat, media)
        hashes = [sha256(blobs[n]).hexdigest() for n in ("A1.opus", "A2.opus", "A3.opus", "D1.pdf")]
        return pending, media, hashes

    def test_fatal_dll_error_aborts_without_poisoning_receipts_or_cache(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pending, media, hashes = self._build_fixture(root)
            stage = root / "stage"
            oracle = Oracle()
            client = _MemoryClient(oracle)
            procs = _ParallelFakeProcessors(
                error_map={hashes[0]: RuntimeError("Library cublas64_12.dll is not found or cannot be loaded")},
                delay_s=0.01,
            )
            with self.assertRaisesRegex(RuntimeError, "cublas64_12.dll"):
                process_pending(client, pending, media, stage, procs)

            # ZERO enrichments committed and ZERO .pending.json / .receipt.json written!
            self.assertEqual(client.enrich_calls, 0)
            self.assertEqual(list(stage.glob("*.pending.json")), [])
            self.assertEqual(list(stage.glob("*.receipt.json")), [])
            self.assertEqual(oracle.head(CID), 1)

    def test_non_fatal_error_records_failed_and_parallel_commits_in_ordinal_order(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pending, media, hashes = self._build_fixture(root)
            stage = root / "stage"
            oracle = Oracle()
            client = _MemoryClient(oracle)
            procs = _ParallelFakeProcessors(
                error_map={hashes[1]: ValueError("corrupt frame")},
                delay_s=0.06,
                stt_workers=3,
                ocr_workers=1,
            )
            counts = process_pending(client, pending, media, stage, procs)
            self.assertEqual(procs.preflight_calls, [frozenset({"stt", "ocr"})])
            self.assertGreaterEqual(procs.max_active, 2)
            self.assertEqual(counts["computed"], 4)
            self.assertEqual(counts["success"], 3)
            self.assertEqual(counts["failed"], 1)
            self.assertEqual(counts["linked_receipts"], 4)
            # Sequential commits MUST preserve exact ordinal order!
            self.assertEqual(client.enrich_order, hashes)

            head_after_first = oracle.head(CID)

            # Re-running resumes all 4 staged items with ZERO recomputes and ZERO revision advance.
            procs2 = _ParallelFakeProcessors(delay_s=0.0)
            counts2 = process_pending(client, pending, media, stage, procs2)
            self.assertEqual(counts2["resumed"], 4)
            self.assertEqual(counts2["computed"], 0)
            self.assertEqual(oracle.head(CID), head_after_first)

    def test_in_batch_duplicate_attachments_computed_once_and_reused(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            dup_bytes = b"identical-forwarded-audio"
            chat = root / "_chat.txt"
            chat.write_text(
                "15/12/2026, 10:00 - Alice: A1.opus (file attached)\n"
                "15/12/2026, 10:01 - Bob: A2.opus (file attached)\n",
                encoding="utf-8",
            )
            media = root / "media"
            media.mkdir()
            (media / "A1.opus").write_bytes(dup_bytes)
            (media / "A2.opus").write_bytes(dup_bytes)
            pending = prepare(CID, 0, chat, media)
            stage = root / "stage"
            oracle = Oracle()
            client = _MemoryClient(oracle)
            procs = _ParallelFakeProcessors(delay_s=0.01, stt_workers=2)
            counts = process_pending(client, pending, media, stage, procs)
            self.assertEqual((counts["computed"], counts["cache_hits"], counts["success"]), (1, 1, 2))


class SemanticCacheKeyStabilityTests(unittest.TestCase):
    def test_stt_cache_key_ignores_runtime_tuning_and_patch_upgrades(self):
        with tempfile.TemporaryDirectory() as td:
            model_dir = Path(td) / "model"
            model_dir.mkdir()
            (model_dir / "model.bin").write_bytes(b"synthetic-weights")
            (model_dir / "config.json").write_text("{}", encoding="utf-8")

            row = {
                "attachment_filename": "PTT-01.opus",
                "attachment_type": "audio",
                "attachment_sha256": "a" * 64,
            }
            gpu_3090 = hardware.HardwareProfile("cuda", "float16", "Synthetic 24G", 24576, True, 1, "gpu")
            cpu_prof = hardware.HardwareProfile("cpu", "int8", None, None, False, 0, "cpu")

            p1 = NativeProcessors(model_dir=model_dir, device="cuda", compute_type="float16", batch_size=8, beam_size=5, language="pt")
            p2 = NativeProcessors(model_dir=model_dir, device="cpu", compute_type="int8", batch_size=16, beam_size=5, language="pt")
            p3 = NativeProcessors(model_dir=model_dir, device="cuda", compute_type="float16", batch_size=16, beam_size=3, language="pt")

            with patch("whatsapp_transcriber.hardware.detect_hardware", return_value=gpu_3090), \
                 patch("whatsapp_transcriber.data_hub.local_extract.version", return_value="1.2.1"):
                k1 = p1.key_for(CID, row)

            with patch("whatsapp_transcriber.hardware.detect_hardware", return_value=cpu_prof), \
                 patch("whatsapp_transcriber.data_hub.local_extract.version", return_value="1.2.9"):
                k2 = p2.key_for(CID, row)

            with patch("whatsapp_transcriber.hardware.detect_hardware", return_value=gpu_3090), \
                 patch("whatsapp_transcriber.data_hub.local_extract.version", return_value="1.2.1"):
                k3 = p3.key_for(CID, row)

            # Hardware, batch_size, compute_type, and patch versions must NOT bust the cache.
            self.assertEqual(k1, k2)
            self.assertEqual(k1["engine_version"], "1.x")
            # Semantic inference changes (beam_size) MUST produce a distinct settings_sha256.
            self.assertNotEqual(k1["settings_sha256"], k3["settings_sha256"])

    def test_ocr_cache_key_ignores_patch_upgrades(self):
        row = {
            "attachment_filename": "Doc.pdf",
            "attachment_type": "document",
            "attachment_sha256": "b" * 64,
        }
        p1 = NativeProcessors(ocr=True)
        p2 = NativeProcessors(ocr=True)
        with patch("whatsapp_transcriber.data_hub.local_extract.version", return_value="1.4.0"):
            k1 = p1.key_for(CID, row)
        with patch("whatsapp_transcriber.data_hub.local_extract.version", return_value="1.4.9"):
            k2 = p2.key_for(CID, row)
        self.assertEqual(k1, k2)
        self.assertEqual(k1["engine_version"], "1.x")


if __name__ == "__main__":
    unittest.main()
