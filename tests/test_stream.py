"""Phone streaming (HLS):  .venv/bin/python -m unittest tests.test_stream"""
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from vf import luts, stream

SONY = {"id": "a:1", "path": "/Volumes/p/2025/20250101_C0001.MP4", "log": True, "lut": luts.SONY,
        "frameLut": luts.SONY, "light": None, "duration": 600.0}
DJI = {"id": "b:1", "path": "/Volumes/p/DJI_0002_D.MP4", "log": False, "lut": luts.DJI["DJI Mini5Pro"],
       "frameLut": luts.DJI["DJI Mini5Pro"], "light": "/Volumes/p/DJI_0002_D.LRF", "duration": 30.0}
IPHONE = {"id": "c:1", "path": "/Volumes/p/IMG_0001.MOV", "log": False, "lut": None, "frameLut": luts.HLG,
          "light": None, "duration": 12.5}


def probe(w=3840, h=2160, fps=23.976, **kw):
    return {"width": w, "height": h, "fps": fps, "codec": "h264", "pix_fmt": "yuv420p", "space": "bt709",
            "range": "tv", "transfer": "bt709", "interlaced": False, "audio": "aac", "bitrate": 100_000_000,
            "duration": 600.0, "size": 1, **kw}


def arg(cmd, flag):
    return cmd[cmd.index(flag) + 1]


class Playlist(unittest.TestCase):
    def test_segments_cover_the_clip(self):
        self.assertEqual(stream.durations(6.0), [2.0, 2.0, 2.0])
        self.assertEqual(stream.durations(12.5), [2.0] * 6 + [0.5])
        self.assertEqual(stream.durations(0), [0.1])
        self.assertAlmostEqual(sum(stream.durations(601.37)), 601.37, places=2)

    def test_segment_at(self):
        self.assertEqual(stream.segment_at(0, 60), 0)
        self.assertEqual(stream.segment_at(5.9, 60), 2)
        self.assertEqual(stream.segment_at(300, 600), 150)
        self.assertEqual(stream.segment_at(999, 60), 29)

    def test_vod_playlist_with_start_and_relative_segments(self):
        text = stream.playlist(5.0, "id=a%3A1&q=auto&lut=1", start=3.2)
        lines = text.splitlines()
        self.assertEqual(lines[0], "#EXTM3U")
        self.assertIn("#EXT-X-PLAYLIST-TYPE:VOD", lines)
        self.assertIn("#EXT-X-TARGETDURATION:2", lines)
        self.assertIn("#EXT-X-START:TIME-OFFSET=3.200,PRECISE=YES", lines)
        self.assertEqual([l for l in lines if not l.startswith("#")],
                         ["seg.ts?id=a%3A1&q=auto&lut=1&n=0", "seg.ts?id=a%3A1&q=auto&lut=1&n=1",
                          "seg.ts?id=a%3A1&q=auto&lut=1&n=2"])
        self.assertIn("#EXTINF:1.000,", lines)
        self.assertEqual(lines[-1], "#EXT-X-ENDLIST")

    def test_no_start_tag_at_zero(self):
        self.assertNotIn("EXT-X-START", stream.playlist(5.0, "id=x", start=0))


class Command(unittest.TestCase):
    def test_sony_auto_is_720p_through_the_lut_on_the_2s_grid(self):
        cmd = stream.command(SONY, probe(), Path(SONY["path"]), "auto", True, 150, Path("/tmp/s"))
        self.assertEqual(arg(cmd, "-ss"), "300.000")
        self.assertLess(cmd.index("-ss"), cmd.index("-i"))  # input seek: fast on the NAS
        self.assertEqual(arg(cmd, "-hwaccel"), "videotoolbox")
        self.assertEqual(arg(cmd, "-output_ts_offset"), "300.000")
        self.assertEqual(arg(cmd, "-start_number"), "150")
        self.assertEqual(arg(cmd, "-c:v"), "h264_videotoolbox")
        self.assertEqual(arg(cmd, "-b:v"), "3000000")
        self.assertEqual(arg(cmd, "-force_key_frames"), "expr:gte(t,n_forced*2)")
        self.assertEqual(arg(cmd, "-hls_time"), "2")
        self.assertEqual(arg(cmd, "-hls_segment_filename"), "/tmp/s/seg%d.ts")
        vf = arg(cmd, "-vf")
        self.assertIn("scale=1280:720:in_range=full", vf)
        self.assertIn(luts.SONY, vf)
        self.assertTrue(vf.endswith("setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709:range=tv"))

    def test_no_seek_from_the_start_and_1080(self):
        cmd = stream.command(SONY, probe(), Path(SONY["path"]), "1080", False, 0, Path("/tmp/s"))
        self.assertNotIn("-ss", cmd)
        self.assertEqual(arg(cmd, "-b:v"), "6000000")
        self.assertIn("scale=1920:1080", arg(cmd, "-vf"))
        self.assertNotIn("lut3d", arg(cmd, "-vf"))

    def test_hlg_is_tone_mapped(self):
        cmd = stream.command(IPHONE, probe(1920, 1080, 30, transfer="arib-std-b67", space="bt2020nc"),
                             Path(IPHONE["path"]), "auto", True, 0, Path("/tmp/s"))
        self.assertIn(luts.HLG, arg(cmd, "-vf"))

    def test_bitrate_more_for_60fps_never_above_source(self):
        self.assertEqual(stream.bitrate("auto", 60, None), 3_900_000)
        self.assertEqual(stream.bitrate("1080", 30, 2_000_000), 2_200_000)

    def test_auto_reads_the_dji_light_copy_1080_the_original(self):
        self.assertEqual(stream.source(DJI, "auto"), Path(DJI["light"]))
        self.assertEqual(stream.source(DJI, "1080"), Path(DJI["path"]))
        self.assertEqual(stream.source(SONY, "auto"), Path(SONY["path"]))


class FakeProc:
    """Writes seg<n>.ts files like ffmpeg would, one every `every` seconds, until killed."""
    def __init__(self, cmd, every=0.02, last=None, **kw):
        self.cmd = cmd
        self.returncode = None
        self.stderr = None
        self.killed = threading.Event()
        out = Path(arg(cmd, "-hls_segment_filename")).parent
        start = int(arg(cmd, "-start_number"))
        self.started_at = start

        def run():
            n = start
            while not self.killed.is_set() and (last is None or n <= last):
                time.sleep(every)
                if self.killed.is_set():
                    break
                try:
                    (out / f"seg{n}.ts").write_bytes(b"ts%d" % n)
                except OSError:  # the session was stopped and its folder deleted
                    break
                n += 1
            if self.returncode is None:
                self.returncode = 0
        threading.Thread(target=run, daemon=True).start()

    def poll(self):
        return self.returncode

    def kill(self):
        self.killed.set()
        self.returncode = -9

    def wait(self):
        self.killed.wait()


class Sessions(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.procs = []

        def popen(cmd, **kw):
            p = FakeProc(cmd, every=self.every, last=self.last)
            self.procs.append(p)
            return p
        self.last = None
        self.every = 0.02
        self.s = stream.Streams(Path(self.tmp.name), probe=lambda p: probe(), popen=popen, watchdog=False)

    def tearDown(self):
        for p in self.procs:
            p.kill()
        self.tmp.cleanup()

    def wait_for(self, cond, t=2.0):
        end = time.time() + t
        while time.time() < end and not cond():
            time.sleep(0.01)
        return cond()

    def test_playlist_starts_the_encoder_at_the_matched_moment(self):
        text = self.s.playlist(SONY, "auto", True, 61.0)
        self.assertIn("TIME-OFFSET=61.000", text)
        self.assertTrue(self.wait_for(lambda: self.procs))
        self.assertEqual(self.procs[0].started_at, 30)
        self.assertEqual(self.s.segment(SONY, "auto", True, 30).read_bytes(), b"ts30")
        self.assertEqual(len(self.procs), 1)

    def test_next_segments_wait_for_the_same_run(self):
        self.s.playlist(SONY, "auto", True, 0)
        for n in range(5):
            self.assertIsNotNone(self.s.segment(SONY, "auto", True, n))
        self.assertEqual(len(self.procs), 1)

    def test_seeking_far_ahead_restarts_there(self):
        self.s.playlist(SONY, "auto", True, 0)
        self.assertIsNotNone(self.s.segment(SONY, "auto", True, 1))
        seg = self.s.segment(SONY, "auto", True, 150)  # 5 minutes later
        self.assertEqual(seg.read_bytes(), b"ts150")
        self.assertEqual(len(self.procs), 2)
        self.assertEqual(self.procs[1].started_at, 150)
        self.assertTrue(self.procs[0].killed.is_set())
        # Back to the start: those segments are still there, no new run.
        self.assertEqual(self.s.segment(SONY, "auto", True, 0).read_bytes(), b"ts0")
        self.assertEqual(len(self.procs), 2)

    def test_seeking_back_before_the_run_restarts(self):
        self.s.playlist(SONY, "auto", True, 100)
        self.assertIsNotNone(self.s.segment(SONY, "auto", True, 50))
        self.assertIsNotNone(self.s.segment(SONY, "auto", True, 10))
        self.assertEqual(self.procs[-1].started_at, 10)

    def test_an_abandoned_request_does_not_pull_the_encoder_back(self):
        """After a seek the old spot's request is still waiting; it must not restart the encoder there."""
        self.every = 0.3  # slow encoder: segment 3 is still a second away when the seek comes
        self.s.playlist(SONY, "auto", True, 0)
        self.assertIsNotNone(self.s.segment(SONY, "auto", True, 0))
        old = {}
        t = threading.Thread(target=lambda: old.setdefault("seg", self.s.segment(SONY, "auto", True, 3)))
        t.start()
        time.sleep(0.05)
        self.assertEqual(self.s.segment(SONY, "auto", True, 280).read_bytes(), b"ts280")
        t.join(3)
        self.assertIsNone(old["seg"])
        runs = [p.started_at for p in self.procs]
        self.assertEqual(runs[-1], 280)
        self.assertNotIn(3, runs[1:])  # no run started back at the old spot after the seek

    def test_past_the_end_gives_up(self):
        self.last = 3
        self.assertIsNotNone(self.s.segment(IPHONE, "auto", True, 3))
        self.assertTrue(self.wait_for(lambda: self.procs[-1].poll() == 0))
        self.assertIsNone(self.s.segment(IPHONE, "auto", True, 4, wait=1))

    def test_at_most_two_sessions_the_oldest_stops(self):
        self.s.playlist(SONY, "auto", True, 0)
        self.s.playlist(DJI, "auto", True, 0)
        self.assertTrue(self.wait_for(lambda: len(self.procs) == 2))
        first_dir = self.s.sessions[(SONY["id"], "auto", True)].dir
        self.s.playlist(IPHONE, "auto", True, 0)
        self.assertEqual(list(self.s.sessions), [(DJI["id"], "auto", True), (IPHONE["id"], "auto", True)])
        self.assertTrue(self.procs[0].killed.is_set())
        self.assertFalse(first_dir.exists())

    def test_quality_and_lut_are_separate_sessions(self):
        a = self.s.session(SONY, "auto", True)
        b = self.s.session(SONY, "1080", True)
        self.assertIsNot(a, b)
        self.assertNotEqual(a.dir, b.dir)

    def test_idle_sessions_stop_after_a_minute(self):
        self.s.playlist(SONY, "auto", True, 0)
        self.assertTrue(self.wait_for(lambda: self.procs))
        sess = self.s.sessions[(SONY["id"], "auto", True)]
        self.s.stop_idle(now=time.time() + 30)
        self.assertIn(sess.key, self.s.sessions)
        self.s.stop_idle(now=time.time() + stream.IDLE + 1)
        self.assertNotIn(sess.key, self.s.sessions)
        self.assertTrue(self.procs[0].killed.is_set())
        self.assertFalse(sess.dir.exists())

    def test_stop_all_kills_every_encoder(self):
        self.s.playlist(SONY, "auto", True, 0)
        self.s.playlist(DJI, "auto", True, 0)
        self.assertTrue(self.wait_for(lambda: len(self.procs) == 2))
        self.s.stop_all()
        self.assertTrue(all(p.killed.is_set() for p in self.procs))
        self.assertFalse(self.s.root.exists())

    def test_a_failed_probe_gives_none(self):
        def bad(p):
            raise RuntimeError("no video")
        s = stream.Streams(Path(self.tmp.name) / "x", probe=bad, popen=lambda *a, **k: None, watchdog=False)
        self.assertIsNone(s.segment(SONY, "auto", True, 0, wait=2))
        self.assertIn("no video", s.sessions[(SONY["id"], "auto", True)].error)


if __name__ == "__main__":
    unittest.main()
