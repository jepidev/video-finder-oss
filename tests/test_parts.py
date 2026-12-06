"""The library folder by folder: saved parts, rebasing on assembly, reloads, busy starts.
python -m unittest tests.test_parts  (small made-up folder indexes, no models)"""
import json
import os
import socket
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

from vf import audio, model, parts, server, store

FACES = """CREATE TABLE faces (clip_id INTEGER, idx INTEGER, n INTEGER, t REAL, x REAL, y REAL, w REAL,
           h REAL, quality TEXT, emb BLOB)"""


def make_index(base: Path, name: str, clips: int, faces=True, seed=0):
    """A folder with a footage index; its 'local copy' and stamp in base/cache like store.pull."""
    rng = np.random.default_rng(seed)
    folder = base / "footage" / name
    folder.mkdir(parents=True)
    local = base / "cache" / f"{name}-0123456789abcdef.db"
    local.parent.mkdir(exist_ok=True)
    db = store.connect(local)
    db.execute(FACES)
    for i in range(clips):
        cid = 10 + i
        n = 2 + i % 3
        db.execute("INSERT INTO clips (id, file, duration, date, camera) VALUES (?,?,?,?,?)",
                   (cid, f"C{cid:04}.MP4", 5.0 + i, f"2025-06-0{1 + i % 9}T10:00:00", "Sony ZV-E1"))
        for idx in range(n):
            db.execute("INSERT INTO frames (clip_id, idx, t, labels, sounds) VALUES (?,?,?,?,?)",
                       (cid, idx, idx * 2.0, json.dumps({"dog": 0.9}),
                        json.dumps({"music": 0.8, "rain": 0.9, "bird": 0.55 + 0.1 * idx})))
        store.put_vectors(db, cid, "picture", "/".join(model.MODEL), rng.standard_normal((n, 1152)))
        store.put_vectors(db, cid, "sound", audio.MODEL, rng.standard_normal((n, 512)))
        if faces:
            db.execute("INSERT INTO faces VALUES (?,?,?,?,?,?,?,?,?,?)",
                       (cid, n - 1, 0, 0.0, 0.1, 0.2, 0.3, 0.4, "good" if i % 2 else "low",
                        rng.standard_normal(512).astype(np.float16).tobytes()))
    db.commit()
    db.close()
    local.with_suffix(".stamp").write_text("1:1")
    return local, str(folder)


class Parts(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        patches = [mock.patch.object(parts, "DIR", base / "library"),
                   mock.patch.object(store, "CACHE", base / "cache"),
                   mock.patch.object(parts, "sound_name_vecs", lambda names: np.zeros((len(names), 512), np.float32))]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.sources = [make_index(base, "2025-06-01-a", 3, seed=1), make_index(base, "2025-06-02-b", 4, seed=2),
                        make_index(base, "2025-06-03-c", 2, faces=False, seed=3)]

    def tearDown(self):
        self.tmp.cleanup()

    def assertSameLibrary(self, a, b):
        self.assertEqual(a.clips, b.clips)
        self.assertEqual(a.rows, b.rows)
        self.assertEqual(a.face_rows, b.face_rows)
        self.assertEqual(a.thumb_luts, b.thumb_luts)
        for k in ("vectors", "sound_vectors", "clip_vecs", "row_clip", "row_index", "face_emb"):
            self.assertTrue(np.array_equal(getattr(a, k), getattr(b, k)), k)
        self.assertEqual(sorted(a.sound_rows), sorted(b.sound_rows))
        for k in a.sound_rows:
            self.assertTrue(np.array_equal(a.sound_rows[k][0], b.sound_rows[k][0]), k)
            self.assertTrue(np.array_equal(a.sound_rows[k][1], b.sound_rows[k][1]), k)

    def test_assembly_rebases_clips_rows_and_faces(self):
        lib = server.Library(self.sources)
        self.assertEqual(len(lib.clips), 9)
        self.assertEqual(len(lib.rows), len(lib.vectors))
        # Every face row points at its own clip after the clips of the folders before it.
        self.assertEqual(len(lib.face_rows), 7)
        for ci, idx, n, box, good, stem, cid in lib.face_rows:
            self.assertEqual(lib.clips[ci]["id"], f"{stem}:{cid}")
            self.assertEqual(idx, len(lib.clips[ci]["frames"]) - 1)
        # Clip i's rows are the frames of clip i; its fingerprint is their average.
        for ci in range(len(lib.clips)):
            r = lib.row_index[ci]
            self.assertEqual(lib.rows[r], (ci, 0))
            v = lib.vectors[lib.row_clip == ci].mean(axis=0)
            self.assertTrue(np.array_equal(lib.clip_vecs[ci], v / np.linalg.norm(v)))
        # Sound tags: unreliable and weak ones dropped, the rest at their rows.
        self.assertNotIn("rain", lib.sound_rows)
        self.assertEqual(list(lib.sound_rows["music"][0]), list(range(len(lib.rows))))
        bird = {lib.rows[r][1] for r in lib.sound_rows["bird"][0]}
        self.assertEqual(bird, {1, 2, 3})  # 0.55 at frame 0 is too weak

    def test_saved_parts_give_the_same_library(self):
        built = server.Library(self.sources)
        got, stale = parts.gather(self.sources, log=lambda *_: None)
        self.assertEqual(stale, set())
        self.assertEqual(len(list(parts.DIR.glob("*.pickle"))), 3)
        with mock.patch.object(parts, "build", side_effect=AssertionError("re-read")):
            got, _ = parts.gather(self.sources)  # all from the saved files
        self.assertSameLibrary(server.Library(self.sources, got), built)

    def test_only_the_changed_folder_is_read_again(self):
        parts.gather(self.sources, log=lambda *_: None)
        self.sources[1][0].with_suffix(".stamp").write_text("2:2")
        real, seen = parts.build, []
        with mock.patch.object(parts, "build", side_effect=lambda l, f: seen.append(l.stem) or real(l, f)):
            parts.gather(self.sources, log=lambda *_: None)
        self.assertEqual(seen, [self.sources[1][0].stem])

    def test_reload_borrows_unchanged_folders_from_the_library_in_use(self):
        got, _ = parts.gather(self.sources, log=lambda *_: None)
        old = server.Library(self.sources, got)
        # A new clip in folder b, indexed on the other Mac.
        local = self.sources[1][0]
        db = sqlite3.connect(local)
        db.execute("INSERT INTO clips (id, file, duration, date) VALUES (99, 'Z.MP4', 1, '2025-06-09')")
        db.execute("INSERT INTO frames (clip_id, idx, t) VALUES (99, 0, 0)")
        store.put_vectors(db, 99, "picture", "/".join(model.MODEL), np.ones((1, 1152)))
        store.put_vectors(db, 99, "sound", audio.MODEL, np.ones((1, 512)))
        db.commit()
        db.close()
        local.with_suffix(".stamp").write_text("3:3")
        real, reads = parts.read, []
        with mock.patch.object(parts, "read", side_effect=lambda s: reads.append(s) or real(s)):
            got, _ = parts.gather(self.sources, old=old, log=lambda *_: None)
        self.assertEqual(reads, [local.stem])  # the others come from memory
        new = server.Library(self.sources, got)
        self.assertSameLibrary(new, server.Library(self.sources))
        self.assertEqual(len(new.clips), len(old.clips) + 1)
        self.assertIs(new.clips[0], old.clips[0])  # shared, not copied
        self.assertIn(f"{local.stem}:99", [c["id"] for c in new.clips])

    def test_code_change_rebuilds_every_folder(self):
        parts.gather(self.sources, log=lambda *_: None)
        seen, real = [], parts.build
        with mock.patch.object(parts, "code_key", return_value="other code"), \
                mock.patch.object(parts, "build", side_effect=lambda l, f: seen.append(l) or real(l, f)):
            parts.gather(self.sources, log=lambda *_: None)
        self.assertEqual(len(seen), 3)

    def test_busy_start_keeps_the_saved_part_and_marks_it_stale(self):
        got, _ = parts.gather(self.sources, log=lambda *_: None)
        before = server.Library(self.sources, got)
        self.sources[2][0].with_suffix(".stamp").write_text("4:4")
        with mock.patch.object(parts, "build", side_effect=AssertionError("read while busy")):
            got, stale = parts.gather(self.sources, busy=True)
        self.assertEqual(stale, {self.sources[2][0].stem})
        lib = server.Library(self.sources, got)
        self.assertSameLibrary(lib, before)
        lib.stale = stale
        self.assertTrue(server.changed(lib))
        # The refresh afterwards (not busy) reads that folder and saves it.
        got, stale = parts.gather(self.sources, old=lib, log=lambda *_: None)
        self.assertEqual(stale, set())
        self.assertEqual(parts.read(self.sources[2][0].stem)[0], parts.part_key(*self.sources[2], parts.code_key()))

    def test_busy_start_still_rebuilds_parts_made_by_other_code(self):
        parts.gather(self.sources, log=lambda *_: None)
        seen, real = [], parts.build
        with mock.patch.object(parts, "code_key", return_value="new code"), \
                mock.patch.object(parts, "build", side_effect=lambda l, f: seen.append(l) or real(l, f)):
            got, stale = parts.gather(self.sources, busy=True, log=lambda *_: None)
        self.assertEqual((len(seen), stale), (3, set()))

    def test_out_of_date(self):
        got, _ = parts.gather(self.sources, log=lambda *_: None)
        lib = server.Library(self.sources, got)
        self.assertFalse(parts.out_of_date(lib, self.sources))
        self.assertTrue(parts.out_of_date(lib, self.sources[:2]))  # a folder gone
        self.sources[0][0].with_suffix(".stamp").write_text("5:5")
        self.assertTrue(parts.out_of_date(lib, self.sources))  # an index changed

    def test_prune_drops_parts_of_folders_gone(self):
        self.assertTrue(str(store.CACHE).startswith(self.tmp.name))  # never the real snapshot
        parts.gather(self.sources, log=lambda *_: None)
        old = store.CACHE.parent / "library.pickle"
        old.write_bytes(b"old snapshot")
        parts.prune([l.stem for l, _ in self.sources[:2]])
        self.assertFalse(old.exists())
        self.assertEqual(sorted(p.stem for p in parts.DIR.glob("*.pickle")), sorted(l.stem for l, _ in self.sources[:2]))


class AnalysisRunning(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        p = mock.patch.object(store, "CACHE", self.base / "cache")
        p.start()
        self.addCleanup(p.stop)
        self.folder = self.base / "f"
        self.folder.mkdir()
        self.sources = [(self.base / "cache" / "x.db", str(self.folder))]

    def tearDown(self):
        self.tmp.cleanup()

    def test_nothing_running(self):
        self.assertFalse(parts.analysis_running(self.sources))

    def test_lock_from_another_mac(self):
        (self.folder / store.LOCK_NAME).write_text(f"other-mac:123 {time.time()}")
        self.assertTrue(parts.analysis_running(self.sources))
        (self.folder / store.LOCK_NAME).write_text(f"other-mac:123 {time.time() - store.LOCK_STALE - 1}")
        self.assertFalse(parts.analysis_running(self.sources))

    def test_lock_of_a_dead_job_here(self):
        (self.folder / store.LOCK_NAME).write_text(f"{socket.gethostname()}:999999 {time.time()}")
        self.assertFalse(parts.analysis_running(self.sources))
        (self.folder / store.LOCK_NAME).write_text(f"{socket.gethostname()}:{os.getpid()} {time.time()}")
        self.assertTrue(parts.analysis_running(self.sources))

    def test_progress_file_between_folders(self):
        prog = self.base / "progress.json"
        prog.write_text(json.dumps({"running": True, "pid": os.getpid()}))
        self.assertTrue(parts.analysis_running(self.sources))
        prog.write_text(json.dumps({"running": False, "paused": True, "pid": os.getpid()}))
        self.assertFalse(parts.analysis_running(self.sources))


class Watcher(unittest.TestCase):
    """While busy the watcher reloads at most every BUSY_RELOAD seconds; right away otherwise."""

    def run_watch(self, busy_seq, ticks):
        clock = [1000.0]
        reloads = []
        lib = mock.Mock(sources=[], stale=set())

        class Done(Exception):
            pass

        def sleep(s):
            clock[0] += s
            if clock[0] > 1000 + ticks * 120 + 15:
                raise Done
        busy = iter(busy_seq)
        with mock.patch.object(server, "LIB", lib), \
                mock.patch.object(server, "changed", return_value=True), \
                mock.patch.object(parts, "analysis_running", side_effect=lambda s: next(busy)), \
                mock.patch.object(server, "reload_library", side_effect=lambda: reloads.append(clock[0]) or 1), \
                mock.patch.object(server.time, "sleep", side_effect=sleep), \
                mock.patch.object(server.time, "time", side_effect=lambda: clock[0]), \
                mock.patch("builtins.print"):
            try:
                server.watch(every=120, first=15)
            except Done:
                pass
        return [r - 1015 for r in reloads]

    def test_busy_batches_reloads(self):
        # 12 ticks of 2 minutes, an analysis running for the first 10 of them.
        got = self.run_watch([True] * 10 + [False] * 2, 12)
        self.assertEqual(got, [0, 600, 1200, 1320])  # every 10 minutes, then at once when it ends

    def test_idle_reloads_every_change(self):
        self.assertEqual(self.run_watch([False] * 3, 3), [0, 120, 240])


if __name__ == "__main__":
    unittest.main()
