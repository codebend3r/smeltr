"""Independent stop thresholds per resolution (operator's request, 2026-12-04).

SMELTR_STOP_MBPS_4K is the old SMELTR_STOP_MBPS renamed; the old name is still
read as a fallback for 4K only, so a .env on another machine keeps its value.
SMELTR_STOP_MBPS_1080P is its own number and never borrows the 4K one.
"""

import os
import tempfile
import unittest
from unittest import mock

from pipeline import core

KEYS = ("SMELTR_STOP_MBPS_4K", "SMELTR_STOP_MBPS", "SMELTR_STOP_MBPS_1080P")


class StopMbps(unittest.TestCase):
    def setUp(self):
        self._dir = core.SMELTR_DIR
        self._tmp = tempfile.TemporaryDirectory()
        core.SMELTR_DIR = self._tmp.name
        self._env = mock.patch.dict(os.environ, {}, clear=False)
        self._env.start()
        for k in KEYS:
            os.environ.pop(k, None)

    def tearDown(self):
        self._env.stop()
        core.SMELTR_DIR = self._dir
        self._tmp.cleanup()

    def env_file(self, text):
        with open(os.path.join(self._tmp.name, ".env"), "w", encoding="utf-8") as fh:
            fh.write(text)

    def test_nothing_set_gives_each_tier_its_own_default(self):
        self.assertEqual(core.stop_mbps("4k"), core.DEFAULT_STOP_MBPS_4K)
        self.assertEqual(core.stop_mbps("1080p"), core.DEFAULT_STOP_MBPS_1080P)
        self.assertEqual(core.stop_mbps(), core.DEFAULT_STOP_MBPS_4K, "4K is the default tier")

    def test_the_two_tiers_are_independent(self):
        self.env_file("SMELTR_STOP_MBPS_4K=45\nSMELTR_STOP_MBPS_1080P=28\n")
        self.assertEqual(core.stop_mbps("4k"), 45.0)
        self.assertEqual(core.stop_mbps("1080p"), 28.0)

    def test_the_old_name_still_sets_4k_only(self):
        self.env_file("SMELTR_STOP_MBPS='52'\n")
        self.assertEqual(core.stop_mbps("4k"), 52.0)
        self.assertEqual(
            core.stop_mbps("1080p"), core.DEFAULT_STOP_MBPS_1080P,
            "1080p must never borrow the 4K number",
        )

    def test_the_new_name_beats_the_old_one(self):
        self.env_file("SMELTR_STOP_MBPS=52\nSMELTR_STOP_MBPS_4K=45\n")
        self.assertEqual(core.stop_mbps("4k"), 45.0)

    def test_the_environment_beats_the_file(self):
        self.env_file("SMELTR_STOP_MBPS_4K=45\nSMELTR_STOP_MBPS_1080P=28\n")
        with mock.patch.dict(os.environ, {"SMELTR_STOP_MBPS_4K": "40", "SMELTR_STOP_MBPS_1080P": "25"}):
            self.assertEqual(core.stop_mbps("4k"), 40.0)
            self.assertEqual(core.stop_mbps("1080p"), 25.0)

    def test_a_bad_value_raises_naming_its_key(self):
        self.env_file("SMELTR_STOP_MBPS_1080P=0\n")
        with self.assertRaisesRegex(ValueError, "SMELTR_STOP_MBPS_1080P"):
            core.stop_mbps("1080p")

    def test_an_unknown_tier_raises_naming_the_tiers(self):
        with self.assertRaisesRegex(ValueError, "1080p"):
            core.stop_mbps("720p")


if __name__ == "__main__":
    unittest.main()
