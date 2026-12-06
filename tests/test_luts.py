"""Which LUT a clip gets.  python -m unittest tests.test_luts"""
import unittest

import numpy as np

from vf import luts


class SonyGamma(unittest.TestCase):
    def test_rtmd_codes(self):
        # Read from a6300 clips and a ZV-E1 clip whose XML says s-log3-cine.
        ul = lambda h: bytes.fromhex("060e2b34040101060e060401010104" + h)
        self.assertEqual(luts.SONY_RTMD_GAMMA[ul("09")], "s-log2")
        self.assertEqual(luts.SONY_RTMD_GAMMA[bytes.fromhex("060e2b34040101060e06040101010605")], "s-log3")

    def test_lut_for_each_log(self):
        # _for_clip: the choice, whether or not the maker's LUT file is in luts/.
        self.assertEqual(luts._for_clip("Sony ILCE-6300", "s-log2"), luts.A6300_SLOG2)
        self.assertEqual(luts._for_clip("Sony ILCE-6300", "s-log3"), luts.A6300_SLOG3)
        self.assertEqual(luts._for_clip("Sony FX3", "s-log2"), luts.SLOG2)
        self.assertEqual(luts._for_clip("Sony ZV-E1", "s-log3-cine"), luts.SONY)
        self.assertIsNone(luts._for_clip("Sony ILCE-6300", None))

    def test_missing_lut_file_means_none(self):
        have = (luts.DIR / luts.SONY).exists()
        self.assertEqual(luts.for_clip("Sony ZV-E1", "s-log3"), luts.SONY if have else None)
        self.assertEqual(luts.for_clip("Sony ILCE-6300", "s-log3"), luts.A6300_SLOG3)  # shipped

    @unittest.skipUnless((luts.DIR / luts.SONY).exists() and (luts.DIR / luts.SLOG2).exists(),
                         "Sony's LUTs aren't shipped: see luts/README.md")
    def test_slog2_grey_matches_slog3_grey(self):
        # Middle grey as each camera records it should come out the same through either LUT.
        g2 = luts.apply(np.full(3, (64 + 0.3234 * 876) / 1023), luts.SLOG2)
        g3 = luts.apply(np.full(3, 420 / 1023), luts.SONY)
        np.testing.assert_allclose(g2, g3, atol=0.01)


class YourRules(unittest.TestCase):
    """luts/custom/luts.json (Settings → LUTs, MCP set_lut), in a scratch luts/ folder."""

    def setUp(self):
        import shutil
        import tempfile
        from pathlib import Path
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.saved = (luts.DIR, luts.CUSTOM_DIR, luts.RULES_FILE)
        self.addCleanup(self.restore)
        luts.DIR, luts.CUSTOM_DIR = self.tmp, self.tmp / "custom"
        luts.RULES_FILE = luts.CUSTOM_DIR / "luts.json"
        luts._rules_cache.update(stamp=None, rules=[])
        for name in (luts.SONY, luts.HLG, "dji/Pocket3-DLogM-to-Rec709.cube"):
            (self.tmp / name).parent.mkdir(parents=True, exist_ok=True)
            (self.tmp / name).write_text("LUT_3D_SIZE 2\n")
        self.cube = self.tmp / "outside.cube"
        self.cube.write_text("LUT_3D_SIZE 2\n0 0 0\n")

    def restore(self):
        luts.DIR, luts.CUSTOM_DIR, luts.RULES_FILE = self.saved
        luts._rules_cache.update(stamp=None, rules=[])

    def test_no_rules_is_the_built_in_choice(self):
        self.assertEqual(luts.for_clip("Sony ZV-E1", "s-log3-cine"), luts.SONY)
        self.assertEqual(luts.for_clip("DJI OsmoPocket3", "D-Log M"), "dji/Pocket3-DLogM-to-Rec709.cube")
        self.assertIsNone(luts.for_clip("DJI Mini4Pro", "D-Log M"))  # not in the built-in table

    def test_a_rule_adds_a_camera_and_wins(self):
        name = luts.import_file(self.cube)
        self.assertEqual(name, "custom/outside.cube")
        luts.set_rule("DJI Mini4Pro", "", name)
        self.assertEqual(luts.for_clip("DJI Mini4Pro", "D-Log M"), name)
        self.assertEqual(luts.for_clip("dji mini4pro", None), name)        # any profile, any case
        self.assertEqual(luts.thumb_lut("DJI Mini4Pro", "D-Log M"), name)  # shown on thumbnails too
        self.assertEqual(luts.for_frames("DJI Mini4Pro", "HLG"), name)     # the rule beats HLG's
        luts.set_rule("Sony ZV-E1", "s-log3", "")                          # "" = no LUT at all
        self.assertIsNone(luts.for_clip("Sony ZV-E1", "s-log3-cine"))
        self.assertEqual(luts.for_clip("Sony FX3", "s-log3-cine"), luts.SONY)  # other cameras untouched

    def test_profile_only_rule_and_back_to_built_in(self):
        name = luts.import_file(self.cube)
        luts.set_rule("", "s-log3", name)
        self.assertEqual(luts.for_clip("Sony FX3", "s-log3-cine"), name)
        self.assertTrue(luts.baked("Sony FX3", "s-log3-cine"))        # indexing still bakes Sony's
        self.assertIsNone(luts.thumb_lut("Sony FX3", "s-log3-cine"))  # so thumbnails don't get it twice
        luts.set_rule("", "s-log3", None)
        self.assertEqual(luts.rules(), [])
        self.assertEqual(luts.for_clip("Sony FX3", "s-log3-cine"), luts.SONY)

    def test_bad_rules_are_refused(self):
        with self.assertRaises(ValueError):
            luts.set_rule("Sony ZV-E1", "", "custom/missing.cube")
        with self.assertRaises(ValueError):
            luts.set_rule("", "", luts.SONY)
        with self.assertRaises(ValueError):
            luts.set_rule("Sony ZV-E1", "", "../outside.cube")
        with self.assertRaises(ValueError):
            luts.import_file(self.tmp / "nope.cube")

    def test_import_keeps_names_stable(self):
        a = luts.import_file(self.cube)
        self.assertEqual(luts.import_file(self.cube), a)  # same file: same name
        self.cube.write_text("LUT_3D_SIZE 2\n1 1 1\n")
        self.assertEqual(luts.import_file(self.cube), "custom/outside-2.cube")  # changed: a new name
        self.assertIn("custom/outside-2.cube", luts.files())


if __name__ == "__main__":
    unittest.main()
