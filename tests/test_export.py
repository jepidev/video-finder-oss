"""Download exports, the command building:  .venv/bin/python -m unittest tests.test_export"""
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from vf import export, luts

OUT = Path("/tmp/out.mp4")
SONY = {"id": "a:1", "path": "/Volumes/p/2025/20250101_C0001.MP4", "log": True, "lut": luts.SONY, "frameLut": luts.SONY}
DJI = {"id": "b:1", "path": "/Volumes/p/DJI_0002_D.MP4", "log": False, "lut": luts.DJI["DJI Mini5Pro"],
       "frameLut": luts.DJI["DJI Mini5Pro"]}
IPHONE = {"id": "c:1", "path": "/Volumes/p/IMG_0001.MOV", "log": False, "lut": None, "frameLut": luts.HLG}
MTS = {"id": "d:1", "path": "/Volumes/p/00087.MTS", "log": False, "lut": None, "frameLut": None}


def probe(w=3840, h=2160, fps=23.976, **kw):
    return {"width": w, "height": h, "fps": fps, "codec": "h264", "pix_fmt": "yuv420p", "space": "bt709",
            "range": "tv", "transfer": "bt709", "interlaced": False, "audio": "aac", "bitrate": 100_000_000,
            "duration": 60.0, "size": 1, **kw}


def arg(cmd, flag):
    return cmd[cmd.index(flag) + 1]


class Fit(unittest.TestCase):
    def test_scales_down_keeping_the_ratio(self):
        self.assertEqual(export.fit(3840, 2160, "1080"), (1920, 1080))
        self.assertEqual(export.fit(3840, 2160, "720"), (1280, 720))
        self.assertEqual(export.fit(3840, 2160, "2160"), (3840, 2160))

    def test_portrait_uses_the_short_side(self):
        self.assertEqual(export.fit(2160, 3840, "1080"), (1080, 1920))

    def test_never_upscales(self):
        self.assertEqual(export.fit(1920, 1080, "2160"), (1920, 1080))
        self.assertEqual(export.fit(1280, 720, "1080"), (1280, 720))

    def test_wide_and_odd_sizes_stay_even(self):
        w, h = export.fit(5760, 2880, "1080")  # 2:1: the long side limits
        self.assertEqual((w, h), (1920, 960))
        w, h = export.fit(4000, 3000, "1080")  # 4:3
        self.assertEqual((w % 2, h % 2, h), (0, 0, 1080))

    def test_full_keeps_the_size(self):
        self.assertEqual(export.fit(5312, 2988, "full"), (5312, 2988))


class Plan(unittest.TestCase):
    def test_1080_is_h264_scaled(self):
        p = export.plan(SONY, probe(), "1080", False, OUT)
        self.assertEqual(p["kind"], "encode")
        self.assertEqual(arg(p["cmd"], "-c:v"), "h264_videotoolbox")
        self.assertIn("scale=1920:1080", arg(p["cmd"], "-vf"))
        self.assertNotIn("lut3d", arg(p["cmd"], "-vf"))
        self.assertIn("+faststart+use_metadata_tags", p["cmd"])
        self.assertEqual(arg(p["cmd"], "-c:a"), "aac")
        self.assertEqual(p["name"], "20250101_C0001_1080p.mp4")

    def test_2160_is_hevc_hvc1(self):
        p = export.plan(SONY, probe(), "2160", False, OUT)
        self.assertEqual(arg(p["cmd"], "-c:v"), "hevc_videotoolbox")
        self.assertEqual(arg(p["cmd"], "-tag:v"), "hvc1")
        self.assertIn("format=p010le", arg(p["cmd"], "-vf"))

    def test_sony_lut_full_range_like_the_thumbnails(self):
        vf = arg(export.plan(SONY, probe(), "1080", True, OUT)["cmd"], "-vf")
        self.assertIn("in_range=full:out_range=full:in_color_matrix=bt709", vf)
        self.assertIn(f"lut3d=file='{luts.DIR / luts.SONY}'", vf)
        self.assertIn("scale=out_color_matrix=bt709:out_range=tv,setsar=1,format=nv12,setparams=color_primaries=bt709", vf)

    def test_dji_lut(self):
        p = export.plan(DJI, probe(codec="hevc", pix_fmt="yuv420p10le"), "1080", True, OUT)
        vf = arg(p["cmd"], "-vf")
        self.assertIn("lut3d=file='%s'" % (luts.DIR / DJI["lut"]), vf)
        self.assertIn("in_color_matrix=bt709:in_range=tv", vf)
        self.assertEqual(p["name"], "DJI_0002_D_1080p_lut.mp4")

    def test_hlg_tone_mapped_in_h264_kept_hdr_in_hevc(self):
        hlg = probe(codec="hevc", pix_fmt="yuv420p10le", space="bt2020nc", transfer="arib-std-b67")
        vf = arg(export.plan(IPHONE, hlg, "1080", True, OUT)["cmd"], "-vf")
        self.assertIn(luts.HLG, vf)
        self.assertIn("in_color_matrix=bt2020", vf)
        p = export.plan(IPHONE, hlg, "2160", True, OUT)
        self.assertNotIn("lut3d", arg(p["cmd"], "-vf"))
        self.assertIn("color_trc=arib-std-b67", arg(p["cmd"], "-vf"))
        self.assertTrue(p["hdr"])

    def test_full_without_lut_is_the_original(self):
        p = export.plan(SONY, probe(), "full", False, OUT)
        self.assertEqual(p, {"kind": "copy", "file": SONY["path"], "name": "20250101_C0001.MP4"})

    def test_full_with_lut_reencodes_hevc_at_full_size(self):
        p = export.plan(SONY, probe(), "full", True, OUT)
        self.assertEqual(p["kind"], "encode")
        self.assertEqual(arg(p["cmd"], "-c:v"), "hevc_videotoolbox")
        self.assertIn("scale=3840:2160", arg(p["cmd"], "-vf"))

    def test_mts_full_is_remuxed_to_mp4(self):
        p = export.plan(MTS, probe(1920, 1080, 59.94, audio="ac3"), "full", True, OUT)
        self.assertEqual(p["kind"], "remux")
        self.assertEqual(arg(p["cmd"], "-c:v"), "copy")
        self.assertEqual(arg(p["cmd"], "-c:a"), "aac")
        self.assertEqual(p["name"], "00087.mp4")

    def test_interlaced_mts_is_deinterlaced(self):
        p = export.plan(MTS, probe(1920, 1080, 29.97, interlaced=True), "full", False, OUT)
        self.assertEqual(p["kind"], "encode")
        self.assertTrue(arg(p["cmd"], "-vf").startswith("yadif"))

    def test_insv_refused(self):
        p = export.plan({"id": "e:1", "path": "/x/VID_1_00_1.insv"}, probe(), "1080", True, OUT)
        self.assertEqual(p["kind"], "error")

    def test_bitrate_never_above_the_source(self):
        self.assertEqual(export.bitrate("1080", 1920, 1080, 30, 4_000_000), 4_400_000)
        self.assertGreater(export.bitrate("1080", 1920, 1080, 60, None), export.bitrate("1080", 1920, 1080, 30, None))


class Keys(unittest.TestCase):
    def test_key_changes_with_every_input(self):
        k = export.key(SONY, 1.0, 10, "1080", True)
        self.assertRegex(k, export.JOB_ID)
        self.assertEqual(k, export.key(SONY, 1.0, 10, "1080", True))
        for other in (export.key(SONY, 2.0, 10, "1080", True), export.key(SONY, 1.0, 11, "1080", True),
                      export.key(SONY, 1.0, 10, "720", True), export.key(SONY, 1.0, 10, "1080", False),
                      export.key(DJI, 1.0, 10, "1080", True)):
            self.assertNotEqual(k, other)


class JobsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.jobs = export.Jobs(self.dir / "exports")

    def tearDown(self):
        self.tmp.cleanup()

    def clip(self, name="C0001.MP4", **kw):
        f = self.dir / name
        f.write_bytes(b"x" * 100)
        return {"id": "a:9", "path": str(f), "log": False, "lut": None, "frameLut": None, **kw}

    def test_full_passthrough_is_done_at_once(self):
        c = self.clip()
        st = self.jobs.start(c, "full", True)  # no LUT on this clip: the original
        self.assertEqual((st["state"], st["size"], st["file"], st["name"]), ("done", 100, c["path"], "C0001.MP4"))
        self.assertEqual(self.jobs.file(st["job"]), (c["path"], "C0001.MP4"))

    def test_insv_is_an_error(self):
        st = self.jobs.start(self.clip("VID_20250101_120000_00_001.insv"), "1080", True)
        self.assertEqual(st["state"], "error")
        self.assertIn("360", st["error"])

    def test_cached_file_survives_a_restart(self):
        c = self.clip()
        st = Path(c["path"]).stat()
        job = export.key(c, st.st_mtime, st.st_size, "1080", False)
        out = self.dir / "exports"
        out.mkdir()
        (out / f"{job}.mp4").write_bytes(b"y" * 7)
        (out / f"{job}.json").write_text('{"name": "C0001_1080p.mp4", "clip": "a:9"}')
        fresh = export.Jobs(out)
        self.assertEqual(fresh.start(c, "1080", False)["state"], "done")
        self.assertEqual(fresh.status(job)["size"], 7)

    def test_unknown_or_bad_job(self):
        self.assertIsNone(self.jobs.status("../../etc/passwd"))
        self.assertIsNone(self.jobs.status("0" * 20))

    def test_clean_drops_old_and_oversize(self):
        out = self.dir / "exports"
        out.mkdir()
        old, new = out / ("a" * 20 + ".mp4"), out / ("b" * 20 + ".mp4")
        old.write_bytes(b"1"), new.write_bytes(b"2")
        t = time.time() - export.KEEP_SECONDS - 10
        import os
        os.utime(old, (t, t))
        self.jobs.clean()
        self.assertFalse(old.exists())
        self.assertTrue(new.exists())
        with mock.patch.object(export, "MAX_BYTES", 0):
            self.jobs.clean()
        self.assertFalse(new.exists())



class Metadata(unittest.TestCase):
    """Downloads keep when, where and with what (Photos and iCloud go by them)."""

    def test_camcorder_date_and_camera_are_written(self):
        tags = export.keep_tags({**MTS, "date": "2019-05-12T16:09:51-04:00", "camera": "Sony HDR-CX110"}, probe(tags={}))
        self.assertIn("creation_time=2019-05-12T20:09:51.000000Z", tags)
        self.assertIn("com.apple.quicktime.creationdate=2019-05-12T16:09:51-04:00", tags)
        self.assertIn("com.apple.quicktime.make=Sony", tags)
        self.assertIn("com.apple.quicktime.model=HDR-CX110", tags)

    def test_the_originals_own_tags_win(self):
        own = {"creation_time": "2024-03-01T15:00:00.000000Z", "com.apple.quicktime.creationdate": "2024-03-01T10:00:00-0500",
               "com.apple.quicktime.make": "Apple"}
        self.assertEqual(export.keep_tags({**IPHONE, "date": "2024-03-01T15:00:00Z", "camera": "Apple iPhone 15 Pro"},
                                          probe(tags=own)), [])

    def test_apple_tags_are_kept(self):
        p = export.plan(IPHONE, probe(), "1080", False, OUT)
        self.assertIn("+faststart+use_metadata_tags", p["cmd"])

if __name__ == "__main__":
    unittest.main()
