"""Good parts of a shot and cut points of a song.  python -m unittest tests.test_montage"""
import unittest

from vf import montage, shots


def secs(n, **over):
    """n seconds of a steady tripod shot, with some metrics overridden: {"shake": {3: 0.3}}."""
    s = {k: [v] * n for k, v in dict(pan=0.0, dir=0.0, shake=0.005, zoom=0.0, action=0.01,
                                      sharp=1.0, luma=110.0, jump=0.0).items()}
    for k, at in over.items():
        for i, v in at.items():
            s[k][i] = v
    return s


class GoodParts(unittest.TestCase):
    def test_tripod_shot_is_one_still_part_without_the_ends(self):
        s = secs(20)
        s["bad"] = shots.judge(s, 20.0)
        self.assertEqual(s["bad"][0], "edge")
        self.assertEqual(s["bad"][-1], "edge")
        segs = shots.segments(s, 20.0)
        self.assertEqual(len(segs), 1)
        self.assertEqual(segs[0]["kind"], "still")
        self.assertGreaterEqual(segs[0]["a"], shots.EDGE)

    def test_fumbling_and_setting_change_split_the_shot(self):
        s = secs(20, shake={8: 0.3}, jump={14: 30.0})
        bad = shots.judge(s, 20.0)
        self.assertEqual(bad[8], "shaky")
        self.assertEqual(bad[14], "exposure")
        segs = shots.segments({**s, "bad": bad}, 20.0)
        self.assertEqual(sorted((g["a"], g["b"]) for g in segs), [(1.0, 8.0), (9.0, 14.0), (15.0, 19.0)])

    def test_kinds(self):
        self.assertEqual(shots.kind(0.0, 0.0, 0.01), "still")
        self.assertEqual(shots.kind(0.1, 0.02, 0.01), "pan")
        self.assertEqual(shots.kind(0.1, 0.1, 0.01), "handheld")
        self.assertEqual(shots.kind(0.1, 0.02, 0.2), "action")


def song(levels, beat=0.5):
    """A music map with 4-bar phrases at these loudness levels."""
    bars = [{"t": i * 4 * beat, "kick": 0.8, "accents": [], "level": lv}
            for i, lv in enumerate(x for x in levels for _ in range(4))]
    blocks = []
    for i, lv in enumerate(levels):
        kind = "quiet" if lv < 0.5 else ("loud" if lv > 0.85 else "mid")
        blocks.append({"bar": i * 4, "level": lv, "kind": kind})
    for i in range(len(blocks) - 1):
        if blocks[i + 1]["level"] - blocks[i]["level"] > 0.12:
            blocks[i]["build"] = True
    end = len(bars) * 4 * beat
    return {"beat": beat, "bars": bars, "blocks": blocks, "end": end, "duration": end + 2}


class CutPoints(unittest.TestCase):
    def test_quiet_is_slow_loud_is_fast_and_build_speeds_up(self):
        m = song([0.3, 0.3, 0.95, 0.95, 0.2])
        sl = montage.slots(m, fps=24)
        dur = lambda sec: [(s["b"] - s["a"]) / 24 for s in sl if s["sec"] == sec]
        self.assertGreater(min(dur("quiet")), 2.4)
        self.assertLess(max(dur("loud")), 4.1)
        b = dur("build")
        self.assertEqual(b[-1], 0.5)  # last beat before the drop
        self.assertGreater(b[0], b[-1])
        # cut exactly on the drop
        self.assertIn(round(16 * 0.5 * 24), [s["a"] for s in sl])

    def test_shots_cover_the_song_without_gaps(self):
        sl = montage.slots(song([0.3, 0.7, 0.95, 0.6, 0.95, 0.2]), fps=24)
        self.assertEqual(sl[0]["a"], 0)
        for x, y in zip(sl, sl[1:]):
            self.assertEqual(x["b"], y["a"])
        self.assertGreaterEqual((sl[-1]["b"] - sl[-1]["a"]) / 24, 6.0)


class Focus(unittest.TestCase):
    def test_moments_close_together_make_one_window(self):
        self.assertEqual(montage.focus_windows([10, 12, 30]), [(7.5, 15.5), (27.5, 33.5)])


if __name__ == "__main__":
    unittest.main()
