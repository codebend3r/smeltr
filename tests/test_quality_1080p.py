"""A separate VideoToolbox start for 1080p (operator's request, 2026-12-05).

4K keeps core's CQ 70 untouched; SMELTR_VT_CQ_1080P sets 1080p alone, must be
on the VT menu, and never changes x265 or an explicit per-title override.
"""

import json
import os
import tempfile
import unittest
from unittest import mock

from pipeline import core

KEY = "SMELTR_VT_CQ_1080P"
VT = "vt_h265_10bit"


class Quality1080p(unittest.TestCase):
    def setUp(self):
        self._saved = (core.SMELTR_DIR, core.ENCODER_OVERRIDES)
        self._tmp = tempfile.TemporaryDirectory()
        core.SMELTR_DIR = self._tmp.name
        core.ENCODER_OVERRIDES = os.path.join(self._tmp.name, "encoder_overrides.json")
        # The tier lookup must not reach the live staging drive or index.
        for name, value in (("X9", self._tmp.name), ("load_index", lambda: [])):
            patcher = mock.patch.object(core, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self._env = mock.patch.dict(os.environ, {}, clear=False)
        self._env.start()
        os.environ.pop(KEY, None)

    def tearDown(self):
        self._env.stop()
        core.SMELTR_DIR, core.ENCODER_OVERRIDES = self._saved
        self._tmp.cleanup()

    def env_file(self, text):
        with open(os.path.join(self._tmp.name, ".env"), "w", encoding="utf-8") as fh:
            fh.write(text)

    def test_unset_gives_the_1080p_default_and_leaves_4k_alone(self):
        self.assertEqual(core.default_quality(VT, "1080p"), core.DEFAULT_VT_CQ_1080P)
        self.assertEqual(core.default_quality(VT, "4k"), core.DEFAULT_QUALITIES[VT])
        self.assertEqual(core.encoder_for("Heat (1995)"), (VT, core.DEFAULT_QUALITY))

    def test_the_setting_moves_1080p_only(self):
        self.env_file(f"{KEY}=60\n")
        self.assertEqual(core.encoder_for("Heat (1995)", "1080p"), (VT, 60))
        self.assertEqual(core.encoder_for("Heat (1995)", "4k"), (VT, core.DEFAULT_QUALITY))

    def test_x265_has_no_1080p_split(self):
        self.env_file(f"{KEY}=60\n")
        self.assertEqual(core.default_quality("x265_10bit", "1080p"), core.CRF_DEFAULT)

    def test_an_explicit_override_beats_the_tier_default(self):
        with open(core.ENCODER_OVERRIDES, "w", encoding="utf-8") as fh:
            json.dump({"Heat (1995)": {"encoder": VT, "quality": 80}}, fh)
        self.assertEqual(core.encoder_for("Heat (1995)", "1080p"), (VT, 80))

    def test_an_off_menu_value_raises_naming_its_key(self):
        for bad in ("62", "abc", "0"):
            with self.subTest(bad=bad), mock.patch.dict(os.environ, {KEY: bad}):
                with self.assertRaisesRegex(ValueError, KEY):
                    core.default_quality(VT, "1080p")

    def test_an_unknown_tier_raises(self):
        with self.assertRaisesRegex(ValueError, "1080p"):
            core.default_quality(VT, "720p")


if __name__ == "__main__":
    unittest.main()
