import unittest

from whatsapp_transcriber.data_hub.reconciliation import propose


def row(minute, sender, text):
    return (f'2024-01-15 09:{minute}', sender, text)


START = row('00', 'Ana', 'Início')
TWIN = row('01', 'Bruno', 'Ainda não recebi')
LATE = row('01', 'Ana', 'Nota atrasada')
OMITTED = row('02', 'Ana', '<Media omitted>')
PDF = row('02', 'Ana', 'Medicao.pdf')
AUDIO = row('03', 'Bruno', 'AUD-A')
PRICE = row('04', 'Ana', 'Proponho R$ 100,00')
EDIT = row('04', 'Ana', 'Proponho R$ 120,00')
END = row('05', 'Bruno', 'Fim')
NEXT = row('06', 'Bruno', 'AUD-B')
A = [START, TWIN, TWIN, OMITTED, AUDIO, PRICE, END]


class ReconciliationSpikeTests(unittest.TestCase):
    def test_initial_import_preserves_duplicates(self):
        self.assertEqual(propose([], A), [('new', ())] * 7)

    def test_identical_export(self):
        self.assertEqual(propose(A, A), [('match', (i,)) for i in range(7)])

    def test_overlap_backfill_and_edit_conflict(self):
        incoming = [TWIN, TWIN, LATE, OMITTED, AUDIO, EDIT, END, NEXT]
        self.assertEqual(propose(A, incoming), [
            ('match', (1,)), ('match', (2,)), ('new', ()),
            ('match', (3,)), ('match', (4,)), ('conflict', (5,)),
            ('match', (6,)), ('new', ()),
        ])

    def test_partial_duplicate_and_omitted_replacement_are_ambiguous(self):
        self.assertEqual(propose(A, [TWIN, PDF, AUDIO, PRICE, END]), [
            ('conflict', (1, 2)), ('conflict', (3,)), ('match', (4,)),
            ('match', (5,)), ('match', (6,)),
        ])

    def test_more_identical_occurrences_never_silently_deduplicate(self):
        self.assertEqual(propose([TWIN], [TWIN, TWIN]), [
            ('conflict', (0,)), ('conflict', (0,)),
        ])

    def test_unanchored_historical_overlap_conflicts(self):
        self.assertEqual(propose(A, [LATE]), [('conflict', ())])

    def test_disjoint_later_record_is_new_proposal(self):
        self.assertEqual(propose(A, [NEXT]), [('new', ())])

    def test_out_of_order_input_rejected(self):
        with self.assertRaises(ValueError):
            propose(A, [END, START])

    def test_quadratic_spike_has_explicit_bound(self):
        with self.assertRaises(ValueError):
            propose([TWIN] * 1001, [TWIN] * 1001)


if __name__ == '__main__':
    unittest.main()
