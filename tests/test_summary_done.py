"""A done row is set aside, never queued (2026-12-05).

American Hustle (2013) was encoded and recorded kept, its source left beside
it by a `.done-` marker. Both views hide such a row, but `summary()` still
counted it: "1 still queued" over an empty queue table, 70 GiB of originals,
a projected reclaim and a progress goal for work already finished.
"""

import unittest

from pipeline import core

GIB = 1024**3


class DoneRowsAreSetAside(unittest.TestCase):
    def setUp(self):
        self._saved = (core.live_encodes, core.offline_roots, core.low_space, core.staged_detail)
        core.live_encodes = lambda: []
        core.offline_roots = lambda: []
        core.low_space = lambda: (False, 900 * GIB)
        core.staged_detail = lambda: []

    def tearDown(self):
        core.live_encodes, core.offline_roots, core.low_space, core.staged_detail = self._saved

    def test_a_done_row_is_out_of_every_queue_total(self):
        q = [{"title": "American Hustle (2013)", "bytes": 70 * GIB, "done": True}]
        s = core.summary(hist=[], q=q, live=[])
        self.assertEqual(s["queue_count"], 0)
        self.assertEqual(s["queue_waiting"], 0)
        self.assertEqual(s["queue_bytes"], 0)
        self.assertEqual(s["queue_done"], 1)

    def test_live_rows_still_count_beside_a_done_one(self):
        q = [
            {"title": "A (2001)", "bytes": 50 * GIB, "staged": False},
            {"title": "B (2002)", "bytes": 70 * GIB, "done": True},
        ]
        s = core.summary(hist=[], q=q, live=[])
        self.assertEqual(s["queue_waiting"], 1)
        self.assertEqual(s["queue_bytes"], 50 * GIB)

    def test_an_errored_done_row_is_counted_once_as_errored(self):
        q = [{"title": "C (2003)", "bytes": 10 * GIB, "done": True, "error": True}]
        s = core.summary(hist=[], q=q, live=[])
        self.assertEqual((s["queue_errored"], s["queue_done"], s["queue_count"]), (1, 0, 0))


if __name__ == "__main__":
    unittest.main()
