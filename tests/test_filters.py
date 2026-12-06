"""Search filters, facets and the same-folder list:  .venv/bin/python -m unittest tests.test_filters

A small library built by hand (no models): only searches without picture words run here.
"""
import unittest
from datetime import date

import numpy as np

from vf import server

SHOOT_A = "/Volumes/p/2025/2025-06-04-park-day"
SHOOT_B = "/Volumes/p/2026/2026-02-10-snow-day"


def clip(i, folder, shoot, dt, camera, duration, favorite=False):
    return {"id": f"x:{i}", "name": f"C{i:04}.MP4", "path": f"{folder}/C{i:04}.MP4", "log": False, "lut": None,
            "preview": None, "light": None, "lens360": None, "date": dt, "duration": duration,
            "camera": camera, "lens": None, "frames": [{"thumb": f"/thumb/x/{i}/0", "t": 1.0, "labels": [], "sounds": {}}],
            "folder": folder, "shoot": shoot, "captions": [], "tags": [], "favorite": favorite, "not": [],
            "day": date.fromisoformat(dt[:10]) if dt else None}


def library():
    lib = server.Library.__new__(server.Library)
    lib.clips = [
        clip(1, SHOOT_A + "/zv-e1", SHOOT_A, "2025-06-04T10:00:00", "Sony ZV-E1", 12.0),
        clip(2, SHOOT_A + "/zv-e1", SHOOT_A, "2025-06-04T09:00:00", "Sony ZV-E1", 400.0, favorite=True),
        clip(3, SHOOT_A + "/osmo", SHOOT_A, "2025-06-04T09:30:00", "DJI Osmo Nano", 60.0),
        clip(4, SHOOT_B, SHOOT_B, "2026-02-10T12:00:00", "DJI Mini5Pro", 25.0, favorite=True),
        clip(5, SHOOT_B, SHOOT_B, "2026-02-11T12:00:00", "Sony ZV-E1", 900.0),
    ]
    lib.rows = [(ci, 0) for ci in range(len(lib.clips))]
    lib.row_clip = np.arange(len(lib.clips))
    return lib


def ids(res):
    return [r["id"] for r in res["results"]]


class Parse(unittest.TestCase):
    def test_reads_every_filter(self):
        f = server.search_filters({"camera": ["Sony ZV-E1,DJI Mini5Pro"], "from": ["2025-01-01"], "to": ["2025-12-31"],
                                   "fav": ["1"], "folder": ["2026-02-10-snow-day"], "year": ["2026"], "len": ["long"]})
        self.assertEqual(f, {"cameras": ["Sony ZV-E1", "DJI Mini5Pro"], "dates": (date(2025, 1, 1), date(2025, 12, 31)),
                             "favorites": True, "folder": "2026-02-10-snow-day", "year": 2026, "length": "long"})

    def test_repeated_camera_params(self):
        self.assertEqual(server.search_filters({"camera": ["A", "B"]})["cameras"], ["A", "B"])

    def test_open_ended_and_swapped_dates(self):
        self.assertEqual(server.search_filters({"from": ["2025-03-01"]})["dates"], (date(2025, 3, 1), date(2999, 12, 31)))
        self.assertEqual(server.search_filters({"from": ["2025-03-01"], "to": ["2025-01-01"]})["dates"],
                         (date(2025, 1, 1), date(2025, 3, 1)))

    def test_date_words_use_the_typed_date_parser(self):
        self.assertEqual(server.search_filters({"date": ["2024"]})["dates"], (date(2024, 1, 1), date(2024, 12, 31)))

    def test_bad_values_are_ignored(self):
        self.assertEqual(server.search_filters({"from": ["soon"], "len": ["medium"], "year": ["x"], "fav": ["0"]}), {})


class Search(unittest.TestCase):
    def setUp(self):
        self.lib = library()

    def test_filters_alone_with_no_words(self):
        res = self.lib.search("", {"cameras": ["DJI Mini5Pro", "DJI Osmo Nano"]})
        self.assertEqual(sorted(ids(res)), ["x:3", "x:4"])

    def test_camera_and_year(self):
        self.assertEqual(ids(self.lib.search("", {"cameras": ["Sony ZV-E1"], "year": 2026})), ["x:5"])

    def test_dates_in_shooting_order_with_a_label(self):
        res = self.lib.search("", {"dates": (date(2025, 6, 1), date(2025, 6, 30))})
        self.assertEqual(ids(res), ["x:2", "x:3", "x:1"])
        self.assertEqual(res["dateLabel"], "Jun 1 – Jun 30, 2025")

    def test_favorites(self):
        self.assertEqual(sorted(ids(self.lib.search("", {"favorites": True}))), ["x:2", "x:4"])

    def test_folder(self):
        self.assertEqual(sorted(ids(self.lib.search("", {"folder": "2026-02-10-snow-day"}))), ["x:4", "x:5"])

    def test_length(self):
        self.assertEqual(ids(self.lib.search("", {"length": "short"})), ["x:4", "x:1"])
        self.assertEqual(sorted(ids(self.lib.search("", {"length": "long"}))), ["x:2", "x:5"])

    def test_filters_combine_with_typed_filters(self):
        # "favorites" typed + a camera chosen
        self.assertEqual(ids(self.lib.search("favorites", {"cameras": ["DJI Mini5Pro"]})), ["x:4"])
        # in:<folder> typed + a length chosen
        self.assertEqual(ids(self.lib.search("in:2025-06-04-park-day", {"length": "long"})), ["x:2"])

    def test_no_filters_unchanged(self):
        self.assertEqual(len(ids(self.lib.search(""))), 5)


class Facets(unittest.TestCase):
    def test_counts(self):
        f = library().facets()
        self.assertEqual(f["cameras"][0], {"name": "Sony ZV-E1", "count": 3})
        self.assertEqual(f["years"], [{"year": 2026, "count": 2}, {"year": 2025, "count": 3}])
        self.assertEqual([(x["name"], x["count"], x["year"]) for x in f["folders"]],
                         [("2026-02-10-snow-day", 2, 2026), ("2025-06-04-park-day", 3, 2025)])
        self.assertEqual(f["lengths"], {"short": 2, "long": 2})
        self.assertEqual(f["favorites"], 2)


class SameFolder(unittest.TestCase):
    def test_whole_shoot_in_recording_order_current_marked(self):
        out = library().same_folder(0)
        self.assertEqual(out["folder"], "2025-06-04-park-day")
        self.assertEqual([c["id"] for c in out["clips"]], ["x:2", "x:3", "x:1"])
        self.assertEqual([c["current"] for c in out["clips"]], [False, False, True])


if __name__ == "__main__":
    unittest.main()
