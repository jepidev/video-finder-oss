"""Faces: quality verdicts, stable groups, the people file.  python -m unittest tests.test_faces"""
import os
import tempfile
import unittest
from pathlib import Path

import numpy as np

from vf import faces, people


def unit(v):
    v = np.asarray(v, np.float32)
    return v / np.linalg.norm(v)


def around(center, n, spread, rng):
    """n fingerprints near one direction (one person)."""
    return np.stack([unit(center + spread * rng.standard_normal(512)) for _ in range(n)])


class Verdict(unittest.TestCase):
    def test_good_face(self):
        self.assertEqual(faces.verdict(120, 0.85, 80, 0.1, 21), ("good", ""))

    def test_each_reason(self):
        self.assertEqual(faces.verdict(30, 0.85, 80, 0.1, 21), ("low", "small"))
        self.assertEqual(faces.verdict(120, 0.6, 80, 0.1, 21), ("low", "unsure"))
        self.assertEqual(faces.verdict(120, 0.85, 3, 0.1, 21), ("low", "blurry"))
        self.assertEqual(faces.verdict(120, 0.85, 80, -0.9, 21), ("low", "side"))
        self.assertEqual(faces.verdict(120, 0.85, 80, 0.1, 15), ("low", "weak"))
        self.assertEqual(faces.verdict(20, 0.6, 3, 0.9, 15)[1], "small,unsure,blurry,side,weak")

    def test_yaw_ignores_rotation(self):
        frontal = [[30, 40], [70, 40], [50, 60], [35, 80], [65, 80]]
        upside = [[100 - x, 100 - y] for x, y in frontal]
        sideways = [[y, 100 - x] for x, y in frontal]
        for k in (frontal, upside, sideways):
            self.assertAlmostEqual(faces.yaw_of(k), 0.0, places=6)
        turned = [[30, 40], [70, 40], [75, 60], [35, 80], [65, 80]]
        self.assertGreater(abs(faces.yaw_of(turned)), faces.MAX_YAW)


class Groups(unittest.TestCase):
    def setUp(self):
        rng = np.random.default_rng(0)
        self.a, self.b = unit(rng.standard_normal(512)), unit(rng.standard_normal(512))
        self.A, self.B = around(self.a, 20, 0.03, rng), around(self.b, 20, 0.03, rng)
        self.data = people.empty()
        self.data["people"] = {"1": {"name": "Alex", "centroids": [people.pack(self.a)]},
                               "2": {"centroids": [people.pack(self.b)]}}
        self.data["next"] = 3

    def test_assign_good_and_low(self):
        E = np.concatenate([self.A, self.B])
        who = people.assign(E, np.ones(len(E), bool), self.data)
        self.assertEqual(who, ["1"] * 20 + ["2"] * 20)
        # A low-quality face halfway between two people joins neither.
        mid = unit(self.a + self.b)[None]
        self.assertEqual(people.assign(mid, np.array([False]), self.data), [None])
        # A stranger joins nobody.
        self.assertEqual(people.assign(unit(np.ones(512))[None], np.array([True]), self.data), [None])

    def test_merge_keeps_name_and_pools(self):
        keep = people.merge(self.data, ["2", "1"])
        self.assertEqual(keep, "1")  # the named group stays
        who = people.assign(self.B, np.ones(20, bool), self.data)
        self.assertEqual(set(who), {"1"})
        self.assertEqual(people.resolve(self.data, "2"), "1")
        people.name(self.data, "2", "Alexandra")  # naming a merged id names what it joined
        self.assertEqual(self.data["people"]["1"]["name"], "Alexandra")

    def test_hide_and_unhide(self):
        people.merge(self.data, ["2", "1"])
        people.hide(self.data, "2", True)  # hiding a merged id hides what it joined
        self.assertTrue(self.data["people"]["1"]["hidden"])
        people.hide(self.data, "1", False)
        self.assertNotIn("hidden", self.data["people"]["1"])

    def test_not_this_person_and_split(self):
        keys = [f"k{i}" for i in range(20)]
        people.not_person(self.data, "k3", "1")
        who = people.assign(self.A, np.ones(20, bool), self.data, keys)
        self.assertIsNone(who[3])
        self.assertEqual(who[4], "1")
        new = people.split(self.data, "k5", "1", self.A[5])
        who = people.assign(self.A, np.ones(20, bool), self.data, keys)
        self.assertEqual(who[5], new)
        self.assertEqual(new, "3")
        self.assertEqual(self.data["next"], 4)

    def test_tracklets_pool_one_clip(self):
        E = np.concatenate([self.A[:5], self.B[:5]])
        tr = faces.tracklets(E, ["c1"] * 10, list(range(10)))
        self.assertEqual(sorted(len(m) for _, m in tr), [5, 5])


class File(unittest.TestCase):
    def test_round_trip(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / people.FILE_NAME
            data = people.empty()
            v = unit(np.arange(512) + 1.0)
            data["people"]["7"] = {"name": "Zoé", "centroids": [people.pack(v)], "faces": 3}
            data["merged"]["8"] = "7"
            data["not"]["a|b.MP4|3|0"] = ["7"]
            people.save(path, data)
            back = people.load(path)
            self.assertEqual(back["people"]["7"]["name"], "Zoé")
            self.assertEqual(back["merged"], {"8": "7"})
            self.assertEqual(back["not"], {"a|b.MP4|3|0": ["7"]})
            self.assertGreater(float(people.unpack(back["people"]["7"]["centroids"][0]) @ v), 0.999)
            self.assertEqual([p.name for p in Path(d).iterdir()], [people.FILE_NAME])  # no temp left

    def test_missing_file_is_empty(self):
        self.assertEqual(people.load(Path("/nonexistent/x.json"))["people"], {})

    def test_library_root(self):
        os.environ.pop("VF_PEOPLE_DIR", None)
        with tempfile.TemporaryDirectory() as d:
            roots = [f"{d}/2024", f"{d}/2025"]
            self.assertEqual(people.library_root(roots), Path(d))
            self.assertEqual(people.library_root([f"{d}/2024"]), Path(d))  # one year: its parent


if __name__ == "__main__":
    unittest.main()


class Aliases(unittest.TestCase):
    def test_nicknames_in_parentheses(self):
        from vf.facelib import aliases
        self.assertEqual(aliases("Jordan (Me)"), ["Jordan (Me)", "Jordan", "Me"])
        self.assertEqual(aliases("Alexandra (Alex, Sasha)")[2:], ["Alex", "Sasha"])
        self.assertEqual(aliases("Noa"), ["Noa"])


class NameParts(unittest.TestCase):
    def test_parts_and_namesakes(self):
        from vf import facelib
        lib = type("L", (), {})()
        lib.people_data = {"people": {"1": {"name": "Marie-Claire Dupont"}, "2": {"name": "Marie-Claire Martin"},
                                      "3": {"name": "Jordan (Me)"}}, "merged": {}}
        lib.person_clips = {"1": {10: [1]}, "2": {11: [2]}, "3": {12: [3]}}
        real, facelib.apply_people = facelib.apply_people, lambda *a, **k: None
        try:
            f, rest = facelib.person_filter(lib, "marie-claire at the beach")
            self.assertEqual((list(f), rest), (["1|2"], "at the beach"))  # either Marie-Claire
            self.assertEqual(list(facelib.person_filter(lib, "marie-claire dupont")[0]), ["1"])
            f, rest = facelib.person_filter(lib, "me and marie-claire dupont")
            self.assertEqual((sorted(f), rest), (["1", "3"], ""))
            self.assertEqual(list(facelib.person_filter(lib, "dupont")[0]), ["1"])
        finally:
            facelib.apply_people = real
