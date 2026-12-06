"""Ask Claude, the parts that don't need the API:  .venv/bin/python -m unittest tests.test_ask"""
import io
import json
import os
import types
import unittest
from unittest import mock

from PIL import Image

from vf import ask


def jpeg(w, h, color=(90, 120, 160)):
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, "JPEG")
    return buf.getvalue()


class FakeLib:
    """Just what vf.ask uses of the engine's Library."""

    def __init__(self, n_frames=20, size=(512, 288)):
        self.size = size
        frames = lambda cid, n: [{"thumb": f"/thumb/db/{cid}/{i}", "t": i * 2.5, "labels": [], "sounds": {}}
                                 for i in range(n)]
        self.clips = [
            {"id": "db:1", "name": "DJI_0001.MP4", "path": "/Volumes/p/Photos/2025/2025-06-04-park/DJI_0001.MP4",
             "folder": "/Volumes/p/Photos/2025/2025-06-04-park", "date": "2025-06-04T19:58:00-04:00",
             "duration": 61.0, "camera": "DJI Mini 4 Pro", "favorite": False, "log": False, "lut": None,
             "preview": None, "light": None, "frames": frames(1, n_frames),
             "captions": [{"idx": 0, "kind": "overview", "t0": 0.0, "t1": 60.0,
                           "description": "Aerial view of a park at sunset, trees and a pond, golden light."},
                          {"idx": 4, "kind": "moment", "t0": 10.0, "t1": 14.0, "actions": ["fly over pond"]}],
             "tags": [], "not": []},
            {"id": "db:2", "name": "C0002.MP4", "path": "/Volumes/p/Photos/2024/2024-01-01/C0002.MP4",
             "folder": "/Volumes/p/Photos/2024/2024-01-01", "date": "2024-01-01T10:00:00-05:00",
             "duration": 12.0, "camera": "Sony ZV-E1", "favorite": True, "log": True, "lut": "x.cube",
             "preview": None, "light": None, "frames": frames(2, 3), "captions": [], "tags": ["coin flip"], "not": []},
        ]

    def summary(self, ci, frames):
        c = self.clips[ci]
        return {k: c[k] for k in ("id", "name", "path", "log", "lut", "preview", "light", "date", "duration",
                                  "camera", "favorite")} | {"lens360": None, "frames": frames}

    def details(self, ci):
        c = self.clips[ci]
        desc = [x["description"] for x in c["captions"] if x.get("description")]
        return {"description": desc[0] if desc else "", "actions": ["flip coin"] if ci else ["fly over pond"],
                "keywords": ["park", "pond"], "sounds": ["wind"], "tags": c["tags"], "favorite": c["favorite"]}

    def search(self, q):
        hits = [{**self.summary(0, [{**self.clips[0]["frames"][5], "why": ["description", "picture"]}]), "group": "match"}]
        maybe = [self.summary(1, [self.clips[1]["frames"][1]])]
        return {"results": hits if "park" in q else [], "maybe": maybe if "park" in q else [], "dateLabel": None}

    def similar(self, ci, n=16):
        return [self.summary(1 - ci, [self.clips[1 - ci]["frames"][0]])]

    def thumb(self, frame):
        return jpeg(*self.size)


class Formatting(unittest.TestCase):
    def test_search_is_compact_text(self):
        lib, best = FakeLib(), {}
        out = ask.format_search(lib, "park at sunset", best=best)
        self.assertIn("1. db:1 · DJI_0001.MP4 · 2025/2025-06-04-park · 2025-06-04 · DJI Mini 4 Pro · 1:01 · best 12.5s", out)
        self.assertIn("match (description+picture)", out)
        self.assertIn("Aerial view of a park at sunset", out)
        self.assertIn("2. db:2", out)
        self.assertIn("weak", out)
        self.assertIn("the user's keywords: coin flip", out)
        self.assertNotIn("{", out)  # never a JSON blob
        self.assertEqual(best, {"db:1": 12.5, "db:2": 2.5})
        self.assertEqual(ask.format_search(lib, "nothing"), "No clips found for “nothing”.")

    def test_search_limit(self):
        out = ask.format_search(FakeLib(), "park", limit=1)
        self.assertIn("Top 1:", out)
        self.assertNotIn("2. db:2", out)

    def test_details(self):
        out = ask.format_details(FakeLib(), "db:1")
        self.assertIn("description: Aerial view", out)
        self.assertIn("sounds: wind", out)
        self.assertIn("0.0-60.0s (overview)", out)
        self.assertIn("10.0-14.0s (moment): fly over pond", out)
        self.assertIn("No clip with id", ask.format_details(FakeLib(), "nope"))

    def test_similar(self):
        self.assertIn("1. db:2 · C0002.MP4", ask.format_similar(FakeLib(), "db:1"))


class ContactSheet(unittest.TestCase):
    def check(self, size, n_frames):
        lib = FakeLib(n_frames=n_frames, size=size)
        data, times = ask.contact_sheet(lib, "db:1", lib.thumb)
        im = Image.open(io.BytesIO(data))
        self.assertEqual(im.format, "JPEG")
        self.assertLessEqual(max(im.size), ask.SHEET_LONG_SIDE)
        self.assertLessEqual(im.width * im.height, ask.SHEET_MAX_PIXELS)
        self.assertEqual(len(times), min(n_frames, ask.SHEET_FRAMES))
        return im

    def test_landscape(self):
        im = self.check((512, 288), 20)
        self.assertEqual(im.width, 1024)  # 4 x 256

    def test_portrait(self):
        self.check((288, 512), 12)

    def test_few_frames(self):
        self.check((512, 288), 2)

    def test_square_360(self):
        self.check((512, 512), 9)

    def test_spread_over_clip(self):
        lib = FakeLib(n_frames=30)
        _, times = ask.contact_sheet(lib, "db:1", lib.thumb)
        self.assertEqual(times[0], 0.0)
        self.assertEqual(times[-1], 29 * 2.5)

    def test_unknown_clip(self):
        self.assertIsNone(ask.contact_sheet(FakeLib(), "nope", FakeLib().thumb))


class Results(unittest.TestCase):
    def test_mapping_to_summaries(self):
        lib = FakeLib()
        picks = [{"id": "db:1", "t": 11.0, "why": "drone over the pond at sunset"},
                 {"id": "missing", "t": 3, "why": "x"},
                 {"id": "db:1", "t": 40, "why": "repeat"},
                 {"id": "db:2", "t": None, "why": " coin "}]
        out = ask.results_for(lib, picks, best={"db:2": 5.0})
        self.assertEqual([r["id"] for r in out], ["db:1", "db:2"])
        self.assertEqual(out[0]["frames"], [lib.clips[0]["frames"][4]])  # 10.0 is nearest 11
        self.assertEqual(out[1]["frames"], [lib.clips[1]["frames"][2]])  # best moment 5.0
        self.assertEqual(out[1]["why"], "coin")
        # Same keys as an /api/search result (summary + group), plus why.
        self.assertEqual(set(out[0]) - set(lib.summary(0, [])), {"group", "why"})

    def test_no_t_no_best_takes_middle(self):
        lib = FakeLib()
        out = ask.results_for(lib, [{"id": "db:2", "t": None, "why": ""}])
        self.assertEqual(out[0]["frames"], [lib.clips[1]["frames"][1]])

    def test_limit(self):
        out = ask.results_for(FakeLib(), [{"id": "db:1", "t": 0, "why": ""}, {"id": "db:2", "t": 0, "why": ""}], limit=1)
        self.assertEqual(len(out), 1)


class Cost(unittest.TestCase):
    def test_small_prompt(self):
        u = types.SimpleNamespace(input_tokens=1_000_000, output_tokens=1_000_000,
                                  cache_read_input_tokens=0, cache_creation_input_tokens=0)
        # Over 100K prompt tokens -> the large card ($0.50 / $2.50)
        self.assertAlmostEqual(ask.cost_usd(u), 3.00)
        u = types.SimpleNamespace(input_tokens=10_000, output_tokens=2_000,
                                  cache_read_input_tokens=20_000, cache_creation_input_tokens=4_000)
        expect = (10_000 * 0.10 + 20_000 * 0.01 + 4_000 * 0.125 + 2_000 * 0.50) / 1e6
        self.assertAlmostEqual(ask.cost_usd(u), expect)

    def test_missing_fields(self):
        u = types.SimpleNamespace(input_tokens=100, output_tokens=10,
                                  cache_read_input_tokens=None, cache_creation_input_tokens=None)
        self.assertAlmostEqual(ask.cost_usd(u), (100 * 0.10 + 10 * 0.50) / 1e6)


class Endpoint(unittest.TestCase):
    def setUp(self):
        self.log = mock.patch.object(ask, "USAGE_LOG", ask.Path(os.environ.get("TMPDIR", "/tmp")) / "ask-usage-test.jsonl")
        self.log.start()

    def tearDown(self):
        self.log.stop()

    def test_no_key_is_503(self):
        with mock.patch.object(ask, "api_key", return_value=None):
            self.assertEqual(ask.handle(FakeLib(), {"q": "park"}, None), (503, {"error": "no_key"}))

    def test_empty_question(self):
        self.assertEqual(ask.handle(FakeLib(), {"q": "  "}, None)[0], 400)

    def test_api_failure_is_502(self):
        with mock.patch.object(ask, "ask", side_effect=ask.AskError("Couldn't reach Claude: is the Mac online?")):
            self.assertEqual(ask.handle(FakeLib(), {"q": "park"}, None),
                             (502, {"error": "Couldn't reach Claude: is the Mac online?"}))

    def test_ok_shape(self):
        out = {"answer": "One drone shot.", "picks": [{"id": "db:1", "t": 10, "why": "drone"}], "best": {},
               "rounds": 2, "usage": {"input_tokens": 1, "output_tokens": 2, "cache_read_tokens": 3,
                                      "cache_write_tokens": 4, "cost_usd": 0.0001}}
        with mock.patch.object(ask, "ask", return_value=out):
            code, body = ask.handle(FakeLib(), {"q": "park", "max": 5}, None)
        self.assertEqual(code, 200)
        self.assertEqual(set(body), {"answer", "results", "usage", "model", "seconds"})
        self.assertEqual(set(body["usage"]), {"input_tokens", "output_tokens", "cache_read_tokens", "cost_usd"})
        self.assertEqual(body["model"], "claude-haiku-5-5")
        self.assertEqual(body["results"][0]["why"], "drone")
        last = json.loads(ask.USAGE_LOG.read_text().splitlines()[-1])
        self.assertEqual((last["q"], last["cost_usd"], last["output_tokens"]), ("park", 0.0001, 2))

    def test_key_fallback_to_env(self):
        ask._key.update(value=None, at=0.0)
        fail = types.SimpleNamespace(returncode=44, stdout="")
        with mock.patch.object(ask.subprocess, "run", return_value=fail), \
                mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "test-value"}):
            self.assertEqual(ask.api_key(), "test-value")
        ask._key.update(value=None, at=0.0)


class Prompt(unittest.TestCase):
    def test_system_prompt_is_stable_and_cacheable(self):
        # No date or anything changing in the cached prefix; long enough to cache (512+ tokens with the tools).
        self.assertNotIn("Today", ask.SYSTEM)
        self.assertGreater(len(ask.SYSTEM) + len(json.dumps(ask.TOOLS)), 2500)


if __name__ == "__main__":
    unittest.main()
