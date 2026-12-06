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


if __name__ == "__main__":
    unittest.main()
