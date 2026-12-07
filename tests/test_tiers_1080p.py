"""1080p titles run through the pipeline (operator's rule, 2026-12-06).

A one-off 1080p batch had been run beside the pipeline: nothing showed on the
dashboard and nothing reached the ledger. These pin what the pipeline needs
to carry a 1080p title itself: the tier of a source, the output's name, each
tier's own stop threshold, and the rule for a folder name two libraries share.
"""

import io
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

from pipeline import core, encoder_of

R4K = "/Volumes/Vhagar/Media/4K Movies"
R1080 = "/Volumes/Meleys/Media/Movies"


class TierOf(unittest.TestCase):
    def test_the_1080p_root_is_a_library_root(self):
        self.assertIn(R1080, core.LIBRARY_ROOTS)
        self.assertEqual(core.LIBRARY_ROOT_TIERS[R1080], "1080p")

    def test_the_file_name_outranks_the_root(self):
        self.assertEqual(core.tier_of(R1080 + "/A/A (1)/A (1) Remux-2160p.mkv"), "4k")
        self.assertEqual(core.tier_of(R4K + "/A/A (1)/A (1) WEBDL-1080p.mkv"), "1080p")

    def test_a_bare_name_takes_its_roots_tier_then_4k(self):
        self.assertEqual(core.tier_of(R1080 + "/A/A (1)/A (1).mkv"), "1080p")
        self.assertEqual(core.tier_of(R4K + "/A/A (1)/A (1).mkv"), "4k")
        self.assertEqual(core.tier_of("/somewhere/A (1).mkv"), "4k")

    def test_geometry(self):
        self.assertEqual(core.tier_of_geometry("3840x2160"), "4k")
        self.assertEqual(core.tier_of_geometry("1920x1080"), "1080p")
        self.assertIsNone(core.tier_of_geometry(None))
        self.assertIsNone(core.tier_of_geometry("wide"))


class OutputName(unittest.TestCase):
    def test_each_tier_names_its_own_output(self):
        self.assertEqual(core.output_name("A (1)", "4k"), "A (1) 2160p HEVC.mkv")
        self.assertEqual(core.output_name("A (1)", "1080p"), "A (1) 1080p HEVC.mkv")

    def test_both_outputs_are_outputs_and_no_source_is(self):
        self.assertTrue(core.is_output("A (1) 2160p HEVC.mkv"))
        self.assertTrue(core.is_output("A (1) 1080p HEVC.mkv"))
        for src in ("A (1) Remux-2160p.mkv", "A (1) WEBDL-1080p.mkv", "A (1) 1080p Remux.mkv"):
            self.assertFalse(core.is_output(src), src)


class QueueTiers(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.index = []
        for name, value in (
            ("X9", tmp.name),
            ("offline_roots", lambda: [R4K, R1080]),
            ("live_encodes", lambda: []),
            ("ledger", lambda: []),
            ("load_overrides", lambda: {"skip": [], "priority": [], "crf": {}, "corrupt": False}),
            ("load_index", lambda: self.index),
        ):
            patcher = mock.patch.object(core, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.index = [
            {"path": R4K + "/A/Alpha (2001)/Alpha (2001) Remux-2160p.mkv", "overall_bitrate": 90e6},
            {"path": R1080 + "/B/Beta (2002)/Beta (2002) Remux-1080p.mkv", "overall_bitrate": 40e6},
            {"path": R1080 + "/C/Low (2003)/Low (2003) WEBDL-1080p.mkv", "overall_bitrate": 20e6},
            {"path": R1080 + "/A/Alpha (2001)/Alpha (2001) Remux-1080p.mkv", "overall_bitrate": 45e6},
        ]
        # Offline roots keep only staged rows, so stage every title.
        for name, src in (
            ("Alpha (2001)", "Alpha (2001) Remux-2160p.mkv"),
            ("Beta (2002)", "Beta (2002) Remux-1080p.mkv"),
            ("Low (2003)", "Low (2003) WEBDL-1080p.mkv"),
        ):
            d = os.path.join(tmp.name, "queue", name)
            os.makedirs(d)
            with open(os.path.join(d, src), "w") as fh:
                fh.write("x")

    def rows(self):
        with mock.patch.object(core, "STOP_MBPS_1080P", 35.0):
            return core.queue(min_mbps=45.0)

    def test_a_1080p_title_is_held_to_its_own_threshold(self):
        got = {r["title"]: r["tier"] for r in self.rows()}
        # Beta is 40 Mb/s: under the 4K 45, over the 1080p 35.
        self.assertEqual(got.get("Beta (2002)"), "1080p")
        self.assertNotIn("Low (2003)", got)

    def test_a_name_two_libraries_share_stays_with_the_4k_copy(self):
        alphas = [r for r in self.rows() if r["title"] == "Alpha (2001)"]
        self.assertEqual([r["tier"] for r in alphas], ["4k"])
        self.assertIn(("alpha (2001)", R1080), core.shadowed_folders(self.index))
        self.assertNotIn(("alpha (2001)", R4K), core.shadowed_folders(self.index))

    def test_the_driver_is_told_the_tier_of_a_staged_title(self):
        self.assertEqual(core.tier_of_title("Beta (2002)"), "1080p")
        self.assertEqual(core.tier_of_title("Alpha (2001)"), "4k")
        self.assertEqual(core.tier_of_title("Never Heard Of It (1900)"), "4k")


class EncoderCommand(unittest.TestCase):
    def run_cmd(self, *argv):
        out = io.StringIO()
        with mock.patch("sys.argv", ["encoder_of.py", *argv]), redirect_stdout(out):
            rc = encoder_of.main()
        return rc, out.getvalue().split()

    def test_three_tokens_ending_in_the_output_tag(self):
        with (
            mock.patch.object(core, "load_encoder_overrides", lambda: {"map": {}}),
            mock.patch.object(core, "default_quality", lambda enc, tier="4k": 65 if tier == "1080p" else 70),
        ):
            self.assertEqual(self.run_cmd("A (1)", "1080p"), (0, ["vt_h265_10bit", "65", "1080p"]))
            self.assertEqual(self.run_cmd("A (1)", "4k"), (0, ["vt_h265_10bit", "70", "2160p"]))


class LedgerTier(unittest.TestCase):
    def test_every_history_row_carries_a_tier(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "ledger.jsonl")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write('{"title": "A", "source_geometry": "3840x2160"}\n')
                fh.write('{"title": "B", "source_geometry": "1920x1080"}\n')
                fh.write('{"title": "C", "source_path": "%s/C/C/C 1080p Remux.mkv"}\n' % R1080)
                fh.write('{"title": "D"}\n')
            with mock.patch.object(core, "LEDGER", path):
                self.assertEqual([r["tier"] for r in core.ledger()], ["4k", "1080p", "1080p", "4k"])


if __name__ == "__main__":
    unittest.main()
