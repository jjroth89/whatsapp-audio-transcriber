"""Synthetic real-parser acceptance for the timestamp-window proposal layer."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from windowed_reconciliation import parse_observations, propose_windowed


def line(minute, sender, content):
    return f"15/01/2024 09:{minute} - {sender}: {content}"


def observations(lines, hashes=None):
    return parse_observations("\n".join(lines), attachment_hashes=hashes)


TWIN = line("01", "Bruno", "Ainda não recebi")
START = line("00", "Ana", "Início")
OMITTED = line("02", "Ana", "<Media omitted>")
AUDIO = line("03", "Bruno", "AUD-A.opus (arquivo anexado)")
PRICE = line("04", "Ana", "Proponho R$ 100,00")
END = line("05", "Bruno", "Fim")
HASH_A = "a" * 64
HASH_B = "b" * 64


class WindowedTests(unittest.TestCase):
    def test_real_parser_preserves_provenance_and_multiline(self):
        rows = observations([START + "\ncontinuação", TWIN, TWIN, OMITTED, AUDIO], {5: HASH_A})
        self.assertEqual(len(rows), 5)
        self.assertEqual(rows[0].content, "Início\ncontinuação")
        self.assertEqual((rows[1].ordinal, rows[1].source_line, rows[2].source_line), (2, 3, 4))
        self.assertEqual(rows[0].raw_timestamp, "15/01/2024 09:00")
        self.assertTrue(rows[3].is_omitted_media)
        self.assertEqual((rows[4].attachment_filename, rows[4].attachment_sha256), ("AUD-A.opus", HASH_A))

    def test_overlap_duplicate_edit_backfill_and_forward(self):
        old = observations([START, TWIN, TWIN, OMITTED, AUDIO, PRICE, END], {5: HASH_A})
        new = observations([TWIN, TWIN, line("01:30", "Ana", "Nota atrasada"),
            OMITTED, AUDIO, line("04", "Ana", "Proponho R$ 120,00 <Mensagem editada>"),
            END, line("06", "Bruno", "AUD-B.opus (arquivo anexado)")], {5: HASH_A, 8: HASH_A})
        self.assertEqual(propose_windowed(old, new), [
            ("match", (1,)), ("match", (2,)), ("new", ()),
            ("match", (3,)), ("match", (4,)), ("conflict", (5,)),
            ("match", (6,)), ("new", ())])

    def test_partial_twins_and_omitted_to_available(self):
        old = observations([START, TWIN, TWIN, OMITTED, PRICE, END])
        new = observations([TWIN, line("02", "Ana", "Medicao.pdf (arquivo anexado)"), PRICE, END], {2: HASH_B})
        self.assertEqual(propose_windowed(old, new), [
            ("conflict", (1, 2)), ("conflict", (3,)), ("match", (4,)), ("match", (5,))])

    def test_filename_collision_or_unverified_hash_not_match(self):
        old = observations([AUDIO], {1: HASH_A})
        self.assertEqual(propose_windowed(old, observations([AUDIO], {1: HASH_B})), [("conflict", (0,))])
        self.assertEqual(propose_windowed(old, observations([AUDIO])), [("conflict", (0,))])
        self.assertEqual(propose_windowed(old, observations([AUDIO], {1: HASH_A})), [("match", (0,))])

    def test_time_precision_change_not_silently_equal(self):
        old = observations([TWIN])
        self.assertEqual(propose_windowed(old, observations([line("01:00", "Bruno", "Ainda não recebi")])), [("conflict", (0,))])

    def test_ios_and_android_same_precision(self):
        old = observations([TWIN])
        new = parse_observations("[15/01/2024, 09:01] Bruno: Ainda não recebi")
        self.assertEqual(propose_windowed(old, new), [("match", (0,))])

    def test_more_than_1000_records_across_windows(self):
        from datetime import datetime, timedelta
        start = datetime(2024, 1, 15, 9)
        data = [f"{(start + timedelta(minutes=i)).strftime('%d/%m/%Y %H:%M')} - Ana: Registro {i}" for i in range(5000)]
        old = observations(data)
        new = observations(data[-1500:] + [f"19/01/2024 09:00 - Ana: Nova mensagem"])
        result = propose_windowed(old, new)
        self.assertEqual(len(result), 1501)
        self.assertEqual(result[:1500], [("match", (i,)) for i in range(3500, 5000)])
        self.assertEqual(result[-1], ("new", ()))

    def test_dense_window_rejects_instead_of_truncating(self):
        rows = observations([TWIN] * 1001)
        with self.assertRaises(ValueError):
            propose_windowed(rows, rows)

    def test_source_order_not_silently_sorted(self):
        with self.assertRaises(ValueError):
            observations([END, START])

    def test_invalid_hash_and_leading_unparsed_content_rejected(self):
        with self.assertRaises(ValueError):
            observations([AUDIO], {1: "not-a-sha"})
        with self.assertRaises(ValueError):
            observations(["unparsed prefix", START])

    def test_unanchored_historical_is_conflict(self):
        self.assertEqual(propose_windowed(observations([START, END]),
            observations([line("03", "Carla", "Sem âncora")])), [("conflict", ())])


if __name__ == "__main__":
    unittest.main()
