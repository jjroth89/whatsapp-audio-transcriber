"""Synthetic contract tests for transactional imports, deltas and acknowledgments."""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from windowed_reconciliation import parse_observations
from ledger_spike import Ledger

C1 = "11111111-1111-4111-8111-111111111111"
C2 = "22222222-2222-4222-8222-222222222222"
START = "15/01/2024 09:00 - Ana: Início"
TWIN = "15/01/2024 09:01 - Bruno: Ainda não recebi"
OMIT = "15/01/2024 09:02 - Ana: <Media omitted>"
PRICE = "15/01/2024 09:04 - Ana: R$ 100,00"
EDIT = "15/01/2024 09:04 - Ana: R$ 120,00 <Mensagem editada>"
END = "15/01/2024 09:05 - Bruno: Fim"
NEXT = "15/01/2024 09:06 - Bruno: Nova mensagem"
BACK = "15/01/2024 09:03 - Carla: Nota atrasada"


def rows(*lines):
    return parse_observations("\n".join(lines))


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.ledger = Ledger(C1)
        self.a = rows(START, TWIN, TWIN, OMIT, PRICE, END)
        self.first = self.ledger.commit_import("A", 0, self.a)

    def test_initial_import_has_distinct_stable_ids(self):
        self.assertEqual(self.ledger.revision, 1)
        self.assertEqual(len(self.ledger.messages), 6)
        self.assertEqual(len(set(self.first.new_ids)), 6)
        self.assertNotEqual(self.first.new_ids[1], self.first.new_ids[2])
        self.assertEqual([e.kind for e in self.ledger.delta(0).events], ["new"] * 6)

    def test_exact_replay_even_at_stale_base(self):
        self.assertEqual(self.ledger.commit_import("A", 0, self.a), self.first)
        self.assertEqual(self.ledger.commit_import("A-alias", 0, self.a), self.first)
        self.assertEqual(self.ledger.revision, 1)
        self.assertEqual(len(self.ledger.delta(1).events), 0)
        self.assertEqual(self.ledger.import_count, 1)
        with self.assertRaises(ValueError):
            self.ledger.commit_import("A-alias", 1, rows(NEXT))

    def test_stale_novel_request_does_not_mutate(self):
        before = self.ledger.delta(0)
        with self.assertRaises(ValueError):
            self.ledger.commit_import("B", 0, rows(NEXT))
        self.assertEqual(self.ledger.delta(0), before)
        self.assertEqual(self.ledger.import_count, 1)
        self.assertEqual(self.ledger.commit_import("B", 1, rows(NEXT)).target, 2)

    def test_partial_overlap_backfill_conflict_and_delta(self):
        b = rows(TWIN, TWIN, OMIT, BACK, EDIT, END, NEXT)
        receipt = self.ledger.commit_import("B", 1, b)
        self.assertEqual((len(receipt.new_ids), len(receipt.conflict_ids), len(receipt.matches)), (2, 1, 4))
        self.assertEqual(len(self.ledger.messages), 8)
        self.assertIn("Início", [m.current.content for m in self.ledger.messages])
        self.assertIn("R$ 100,00", [m.current.content for m in self.ledger.messages])
        delta = self.ledger.delta(1, 2)
        self.assertEqual([e.kind for e in delta.events], ["new", "conflict", "new"])
        self.assertNotIn("Ainda não recebi", delta.body)
        self.assertEqual(delta, self.ledger.delta(1, 2))
        self.assertEqual(json.loads(delta.body)["conversation_id"], C1)

    def test_confirmed_revision_preserves_prior_content_and_identity(self):
        receipt = self.ledger.commit_import("B", 1, rows(TWIN, TWIN, OMIT, EDIT, END))
        cid = receipt.conflict_ids[0]
        mid = self.first.new_ids[4]
        result = self.ledger.resolve(cid, 2, "revise", mid)
        msg = next(m for m in self.ledger.messages if m.message_id == mid)
        self.assertEqual([v.content for v in msg.versions], ["R$ 100,00", "R$ 120,00 <Mensagem editada>"])
        self.assertEqual(len(self.ledger.messages), 6)
        self.assertEqual(self.ledger.pending_conflicts, ())
        self.assertEqual(self.ledger.resolve(cid, 2, "revise", mid), result)
        self.assertEqual(self.ledger.revision, 3)
        self.assertEqual(self.ledger.delta(2, 3).events[0].kind, "revision")
        with self.assertRaises(ValueError):
            self.ledger.resolve(cid, 3, "new")

    def test_partial_twins_need_explicit_resolution(self):
        receipt = self.ledger.commit_import("B", 1, rows(TWIN, OMIT, PRICE, END))
        cid = receipt.conflict_ids[0]
        self.assertEqual(len(self.ledger.messages), 6)
        self.assertEqual(len(self.ledger.pending_conflicts[0].candidate_versions), 2)
        self.ledger.resolve(cid, 2, "link", self.first.new_ids[2])
        self.assertEqual(len(self.ledger.messages), 6)
        self.assertEqual(self.ledger.pending_conflicts, ())

    def test_conflict_cannot_reuse_already_linked_message(self):
        other = Ledger(C2)
        a = other.commit_import("A", 0, rows(START, TWIN, END))
        b = other.commit_import("B", 1, rows(START, TWIN, TWIN, END))
        self.assertEqual(len(b.conflict_ids), 2)
        other.resolve(b.conflict_ids[0], 2, "link", a.new_ids[1])
        with self.assertRaises(ValueError):
            other.resolve(b.conflict_ids[1], 3, "link", a.new_ids[1])
        self.assertEqual(other.revision, 3)
        other.resolve(b.conflict_ids[1], 3, "new")
        self.assertEqual(len(other.messages), 4)

    def test_conflict_candidate_revision_cannot_be_overwritten_stale(self):
        b = self.ledger.commit_import("B", 1, rows(START, EDIT, END))
        c = self.ledger.commit_import("C", 2, rows(START, "15/01/2024 09:04 - Ana: R$ 130,00", END))
        mid = self.first.new_ids[4]
        self.ledger.resolve(b.conflict_ids[0], 3, "revise", mid)
        with self.assertRaises(ValueError):
            self.ledger.resolve(c.conflict_ids[0], 4, "revise", mid)
        self.assertEqual(self.ledger.revision, 4)

    def test_isolated_conversation_identity(self):
        other = Ledger(C2)
        b = other.commit_import("A", 0, self.a)
        self.assertTrue(set(b.new_ids).isdisjoint(self.first.new_ids))
        self.assertEqual(other.revision, 1)
        with self.assertRaises(ValueError):
            Ledger("same title")

    def test_consumer_ack_requires_contiguous_exact_delta(self):
        self.ledger.commit_import("B", 1, rows(NEXT))
        first = self.ledger.delta(0, 1)
        second = self.ledger.delta(1, 2)
        with self.assertRaises(ValueError):
            self.ledger.ack("hermes", 1, 2, second.sha256)
        with self.assertRaises(ValueError):
            self.ledger.ack("hermes", 0, 1, "wrong")
        self.assertEqual(self.ledger.checkpoint("hermes"), 0)
        self.assertEqual(self.ledger.ack("hermes", 0, 1, first.sha256), 1)
        self.assertEqual(self.ledger.ack("hermes", 0, 1, first.sha256), 1)
        self.assertEqual(self.ledger.ack("hermes", 1, 2, second.sha256), 2)
        self.assertEqual(self.ledger.checkpoint("desktop"), 0)

    def test_invalid_payload_no_mutation(self):
        before = self.ledger.delta(0)
        with self.assertRaises((TypeError, ValueError)):
            self.ledger.commit_import("bad", 1, [b"original bytes"])
        with self.assertRaises((TypeError, ValueError)):
            self.ledger.commit_import("bad2", 1, rows(NEXT) + rows(START))
        self.assertEqual(self.ledger.delta(0), before)
        self.assertEqual(self.ledger.import_count, 1)


if __name__ == "__main__":
    unittest.main()
