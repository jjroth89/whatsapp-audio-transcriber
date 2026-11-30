"""Synthetic cache and strict transaction boundary tests."""
import sys
import unittest
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor


from whatsapp_transcriber.data_hub.extraction_cache import ExtractionCache, ExtractionKey, ExtractionResult, Page
from whatsapp_transcriber.data_hub.ledger import Ledger
from whatsapp_transcriber.data_hub.windowed_reconciliation import parse_observations

C1 = "11111111-1111-4111-8111-111111111111"
C2 = "22222222-2222-4222-8222-222222222222"
H1 = "a" * 64
H2 = "b" * 64


def key(scope=C1, content=H1, model="large-v3", settings=None, kind="stt"):
    return ExtractionKey.make(scope, content, kind, "synthetic", "1",
        model, "pt", {"beam_size": 5} if settings is None else settings)


def rows(minute, content):
    return parse_observations(f"15/01/2024 09:{minute} - Ana: {content}")


class CacheTests(unittest.TestCase):
    def test_compatible_hash_reuses_local_worker_result(self):
        cache = ExtractionCache(C1)
        calls = []
        def worker():
            calls.append(1)
            return ExtractionResult("success", "Não iniciar pagamento.")
        first, hit1 = cache.get_or_compute(key(), worker)
        second, hit2 = cache.get_or_compute(key(), worker)
        self.assertEqual((hit1, hit2, len(calls)), (False, True, 1))
        self.assertEqual(first, second)
        # Same bytes in separate messages remain separate occurrences.
        ledger = Ledger(C1)
        data = parse_observations("15/01/2024 09:00 - Ana: A.opus (arquivo anexado)\n"
            "15/01/2024 09:01 - Ana: B.opus (arquivo anexado)", {1: H1, 2: H1})
        receipt = ledger.commit_import("A", 0, data)
        self.assertEqual(len(set(receipt.new_ids)), 2)

    def test_changed_content_model_or_settings_miss(self):
        cache = ExtractionCache(C1)
        result = ExtractionResult("success", "Texto")
        for k in (key(), key(content=H2), key(model="small"), key(settings={"beam_size": 1})):
            _, hit = cache.get_or_compute(k, lambda: result)
            self.assertFalse(hit)
        self.assertEqual(cache.entry_count, 4)
        self.assertTrue(cache.get_or_compute(key(), lambda: self.fail("unexpected computation"))[1])

    def test_failed_and_partial_results_preserved_but_not_reused(self):
        cache = ExtractionCache(C1)
        k = key(kind="ocr")
        partial = ExtractionResult("partial", "", (Page(1, "extracted", "Texto", "pdf_native"),
            Page(2, "failed", "", "rapidocr")))
        cache.get_or_compute(k, lambda: partial)
        result, hit = cache.get_or_compute(k, lambda: ExtractionResult("failed", ""))
        self.assertFalse(hit)
        self.assertEqual(result.status, "failed")
        success = ExtractionResult("success", "", (Page(1, "extracted", "Texto", "pdf_native"),
            Page(2, "extracted", "Retenção", "rapidocr")))
        self.assertFalse(cache.get_or_compute(k, lambda: success)[1])
        self.assertEqual(cache.history(k), (partial, result, success))
        self.assertTrue(cache.get_or_compute(k, lambda: self.fail("unexpected computation"))[1])

    def test_scope_isolation(self):
        cache = ExtractionCache(C1)
        with self.assertRaises(ValueError):
            cache.get_or_compute(key(scope=C2), lambda: self.fail("cross scope compute"))
        self.assertEqual(cache.entry_count, 0)

    def test_text_only_key_result_and_page_validation(self):
        cache = ExtractionCache(C1)
        with self.assertRaises((ValueError, TypeError)):
            key(settings={"original": b"binary"})
        with self.assertRaises((ValueError, TypeError)):
            cache.get_or_compute(key(), lambda: ExtractionResult("success", b"binary"))
        with self.assertRaises(ValueError):
            cache.get_or_compute(key(kind="ocr"), lambda:
                ExtractionResult("success", "", (Page(1, "failed", "", "rapidocr"),)))
        self.assertEqual(cache.entry_count, 0)


class StrictTransactionTests(unittest.TestCase):
    def test_explicit_ack_target_required(self):
        ledger = Ledger(C1)
        ledger.commit_import("A", 0, rows("00", "Início"))
        delta = ledger.delta(0)
        with self.assertRaises(ValueError):
            ledger.ack("hermes", 0, None, delta.sha256)
        self.assertEqual(ledger.checkpoint("hermes"), 0)

    def test_competing_writers_only_one_commit(self):
        ledger = Ledger(C1)
        ledger.commit_import("A", 0, rows("00", "Início"))
        def attempt(i):
            try:
                ledger.commit_import(str(i), 1, rows(f"0{i}", f"Novo {i}"))
                return True
            except ValueError:
                return False
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(attempt, [1, 2]))
        self.assertEqual(sorted(results), [False, True])
        self.assertEqual((ledger.revision, ledger.import_count, len(ledger.messages)), (2, 2, 2))


if __name__ == "__main__":
    unittest.main()
