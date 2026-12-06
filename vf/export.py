"""Downloads for the phone: a clip re-encoded on the Mac at the size the phone asked for, through
its LUT, as an .mp4 the phone can play, save to Photos or AirDrop.

One ffmpeg at a time (VideoToolbox does the work; two at once only share it). Finished files stay
in the cache for a day, keyed by (clip, its mtime and size, quality, LUT), so asking again returns
the same file at once. A job nobody has asked about for 10 minutes is dropped (the phone gave up).

The look matches the thumbnails (and so the app's preview): the same range and matrix handling
before the LUT as vf/extract.py (Sony S-Log3) and vf/luts.py (DJI D-Log M, colored on RGB).
"""
import hashlib
import json
import os
import re
import subprocess
import threading
import time
from pathlib import Path

from . import luts
from .extract import tools

DIR = Path(os.environ.get("VF_EXPORT_DIR", Path.home() / "Library" / "Caches" / "Video Finder" / "exports"))
QUALITIES = ("720", "1080", "2160", "full")
KEEP_SECONDS = 24 * 3600
MAX_BYTES = 20 * 1024 ** 3
ABANDONED = 10 * 60
# What the phone can take as-is; .MTS/.MXF always become an .mp4.
PLAIN = {".mp4", ".mov", ".m4v"}
JOB_ID = re.compile(r"^[0-9a-f]{20}$")


# MARK: Planning (pure, unit tested)

def fit(width: int, height: int, quality: str) -> tuple[int, int]:
    """Output size: the short side down to 720/1080/2160 (and the long side to 16:9 of it), never
    up. Portrait clips are handled the same way round. Even sizes, as the encoders want."""
    even = lambda v: max(2, int(v) // 2 * 2)
    if quality == "full":
        return even(width), even(height)
    short = int(quality)
    long_ = round(short * 16 / 9)
    f = min(1.0, short / min(width, height), long_ / max(width, height))
    if f >= 1:
        return even(width), even(height)
    return even(round(width * f / 2) * 2), even(round(height * f / 2) * 2)


def bitrate(quality: str, w: int, h: int, fps: float, source: int | None) -> int:
    """Bits per second. Tuned at 30 fps (H.264 720p 6 Mb/s, 1080p 12 Mb/s, HEVC 4K 40 Mb/s, full 45 Mb/s at 4K),
    a bit more for 50/60 fps, and never more than the source had."""
    base = {"720": 6e6, "1080": 12e6, "2160": 40e6}.get(quality)
    if base is None:  # full: scale 45 Mb/s for 4K by the picture size
        base = max(8e6, 45e6 * (w * h) / (3840 * 2160))
    rate = base * min(2.0, max(0.5, (min(fps or 30, 120) / 30) ** 0.6))
    if source and source > 1_000_000:
        rate = min(rate, source * 1.1)
    return int(rate)


def codec_for(quality: str) -> str:
    return "h264" if quality in ("720", "1080") else "hevc"


def label(quality: str) -> str:
    return {"720": "720p", "1080": "1080p", "2160": "4K", "full": "full"}[quality]


def key(clip: dict, mtime: float, size: int, quality: str, lut: bool, part=None) -> str:
    raw = json.dumps([clip["path"], round(mtime, 3), size, quality, bool(lut), 3]
                     + ([round(part[0], 2), round(part[1], 2)] if part else []))
    return hashlib.sha1(raw.encode()).hexdigest()[:20]


def lut_file(clip: dict) -> str | None:
    """The log LUT this clip plays through (Sony S-Log3, DJI D-Log M), relative to luts/."""
    return clip.get("lut") or (luts.SONY if clip.get("log") else None)


def is_hlg(clip: dict, probe: dict) -> bool:
    return clip.get("frameLut") == luts.HLG or probe.get("transfer") == "arib-std-b67"


def _matrix(probe: dict) -> str:
    return "bt2020" if (probe.get("space") or "").startswith("bt2020") else "bt709"


def _mmss(t: float) -> str:
    t = int(t)
    return f"{t // 60}m{t % 60:02d}s"


def plan(clip: dict, probe: dict, quality: str, lut: bool, out: Path, part=None) -> dict:
    """What to do for one request: {"kind": "copy"|"remux"|"encode"|"error", "cmd", "name", ...}.
    `probe` is probe(path); `out` is where ffmpeg writes. `part` (start, end) in seconds: only that
    stretch, always re-encoded so it starts and ends on the exact frame."""
    path = Path(clip["path"])
    ext = path.suffix.lower()
    stem = path.stem
    if ext == ".insv":
        return {"kind": "error", "error": "360° Insta360 clips can't be downloaded yet."}
    if quality not in QUALITIES:
        return {"kind": "error", "error": f"unknown quality {quality!r}"}
    log_lut = lut_file(clip) if lut else None
    hlg = is_hlg(clip, probe)
    w0, h0 = probe["width"], probe["height"]
    fps = probe.get("fps") or 30
    hevc = codec_for(quality) == "hevc"
    tag = "_lut" if log_lut else ""
    if part:
        tag += f"_{_mmss(part[0])}-{_mmss(part[1])}"
    head = _head(path, part)

    if quality == "full" and not log_lut and not part:
        if ext in PLAIN:
            return {"kind": "copy", "file": str(path), "name": path.name}
        # .MTS/.MXF: rewrap when the phone can decode the video as it is (8-bit 4:2:0 H.264, or HEVC).
        playable = (probe.get("codec") == "h264" and probe.get("pix_fmt") in ("yuv420p", "yuvj420p")) or \
            (probe.get("codec") == "hevc" and probe.get("pix_fmt") in ("yuv420p", "yuv420p10le"))
        if playable and not probe.get("interlaced"):
            audio = ["-c:a", "copy"] if probe.get("audio") == "aac" else ["-c:a", "aac", "-b:a", "192k"]
            cmd = [*head, "-map", "0:v:0", "-map", "0:a:0?", "-c:v", "copy",
                   *(["-tag:v", "hvc1"] if probe.get("codec") == "hevc" else []), *audio, *_tail(out, keep_tags(clip, probe))]
            return {"kind": "remux", "cmd": cmd, "name": f"{stem}.mp4"}

    w, h = fit(w0, h0, quality)
    # HDR (HLG) stays HDR in 10-bit HEVC; H.264 is 8-bit, so there it's tone-mapped with the same
    # HLG -> Rec.709 LUT the thumbnails use. A log LUT always wins (Sony HLG is never log).
    keep_hdr = hlg and hevc and not log_lut
    vf = filters(probe, w, h, log_lut, hlg, hevc)

    rate = bitrate(quality, w, h, fps, probe.get("bitrate"))
    if hevc:
        enc = ["-c:v", "hevc_videotoolbox", "-profile:v", "main10", "-tag:v", "hvc1"]
    else:
        enc = ["-c:v", "h264_videotoolbox", "-profile:v", "high", "-tag:v", "avc1"]
    # Average bitrate only: VideoToolbox reads -maxrate/-bufsize as a hard data-rate cap and then
    # undershoots badly (3 Mb/s for a 9 Mb/s target).
    enc += ["-b:v", str(rate), "-g", str(max(1, round(fps * 2)))]
    cmd = [*head, "-map", "0:v:0", "-map", "0:a:0?", "-vf", ",".join(vf), *enc,
           "-c:a", "aac", "-b:a", "192k", "-ac", "2", *_tail(out, keep_tags(clip, probe))]
    return {"kind": "encode", "cmd": cmd, "name": f"{stem}_{label(quality)}{tag}.mp4",
            "width": w, "height": h, "bitrate": rate, "lut": log_lut, "hdr": keep_hdr}


def filters(probe: dict, w: int, h: int, log_lut: str | None, hlg: bool, hevc: bool) -> list[str]:
    """The -vf chain: scale to w x h, through the log LUT (or HLG -> SDR for 8-bit H.264), tagged.
    Shared with the phone's streams (vf/stream.py) so both look like the thumbnails."""
    keep_hdr = hlg and hevc and not log_lut
    tonemap = hlg and not hevc and not log_lut
    vf = ["yadif=mode=send_frame"] if probe.get("interlaced") else []
    if log_lut == luts.SONY:
        # As vf/extract.py: Sony's LUT is "full in, full out", the code values as recorded.
        vf += [f"scale={w}:{h}:in_range=full:out_range=full:in_color_matrix=bt709",
               "format=rgb48le", f"lut3d=file='{luts.DIR / log_lut}'"]
    elif log_lut or tonemap:
        name = log_lut or luts.HLG
        vf += [f"scale={w}:{h}:in_color_matrix={_matrix(probe)}:in_range={_range(probe)}",
               "format=rgb48le", f"lut3d=file='{luts.DIR / name}'"]
    else:
        vf += [f"scale={w}:{h}:in_color_matrix={_matrix(probe)}:in_range={_range(probe)}"
               + (":out_color_matrix=bt2020:out_range=tv" if keep_hdr else ":out_color_matrix=bt709:out_range=tv")]
    if log_lut or tonemap:
        vf += ["scale=out_color_matrix=bt709:out_range=tv"]
    vf += ["setsar=1"]  # square pixels: players that ignore the pixel shape show it right too
    vf += ["format=p010le" if hevc else "format=nv12"]
    # The tags go on the frames: the encoder takes the frames' own over -color_trc and friends,
    # and the scaler leaves them unknown.
    if keep_hdr:
        vf += ["setparams=color_primaries=bt2020:color_trc=arib-std-b67:colorspace=bt2020nc:range=tv"]
    else:
        vf += ["setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709:range=tv"]
    return vf


def _range(probe: dict) -> str:
    return "full" if probe.get("range") == "pc" else "tv"


def _head(path: Path, part=None) -> list:
    # A part: seek before the input (fast; exact, since it's re-encoded), then its length.
    cut = ["-ss", f"{part[0]:.3f}"] if part else []
    length = ["-t", f"{part[1] - part[0]:.3f}"] if part else []
    return [tools()[0], "-hide_banner", "-nostdin", "-y", "-v", "error", *cut, "-i", str(path), *length]


def keep_tags(clip: dict, probe: dict) -> list:
    """-metadata for what the original knows but an .mp4 wouldn't carry over by itself, so a
    download saved to Photos (and iCloud) lands on the right day, place and camera: the date for
    AVCHD camcorders (it's inside their video stream) or clips dated by their folder, and the
    camera when the index knows it. Apple's own tags (location, local date, make/model) are copied
    by -map_metadata with use_metadata_tags (see _tail)."""
    from datetime import datetime, timezone
    tags = probe.get("tags") or {}
    out = []
    when = clip.get("date")
    t = None
    if when:
        try:
            t = datetime.fromisoformat(str(when).replace("Z", "+00:00"))
            if t.tzinfo is None:
                t = t.astimezone()  # no zone written: this Mac's
        except ValueError:
            t = None
    if t and not tags.get("creation_time"):
        out += ["-metadata", "creation_time=" + t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000000Z")]
    if t and not tags.get("com.apple.quicktime.creationdate"):
        out += ["-metadata", "com.apple.quicktime.creationdate=" + t.isoformat(timespec="seconds")]
    cam = clip.get("camera") or ""
    if cam and not (tags.get("com.apple.quicktime.make") or tags.get("make")):
        make, _, model = cam.partition(" ")
        out += ["-metadata", f"com.apple.quicktime.make={make}", "-metadata", f"com.apple.quicktime.model={model or make}"]
    return out


def _tail(out: Path, extra: list | None = None) -> list:
    # Keep the recording date, place and camera (Photos sorts and groups by them); use_metadata_tags
    # writes Apple's com.apple.quicktime.* keys too, which plain mp4 output drops. -progress for
    # the percentage.
    return ["-map_metadata", "0", *(extra or []), "-movflags", "+faststart+use_metadata_tags",
            "-progress", "pipe:1", "-nostats",
            "-f", "mp4", str(out)]


# MARK: Probing

def probe(path: Path) -> dict:
    """What planning needs about the original: displayed size (rotation applied), frame rate,
    codec, colour, audio codec."""
    out = subprocess.run([tools()[1], "-v", "error", "-print_format", "json", "-show_format",
                          "-show_streams", str(path)], capture_output=True, text=True, timeout=60)
    data = json.loads(out.stdout or "{}")
    streams = data.get("streams", [])
    v = next((s for s in streams if s.get("codec_type") == "video"), None)
    if v is None:
        raise RuntimeError(f"no video in {path.name}")
    a = next((s for s in streams if s.get("codec_type") == "audio"), None)
    w, h = int(v.get("width") or 0), int(v.get("height") or 0)
    # Wide pixels (HDV / AVCHD camcorders: 1440x1080 stored, 16:9 shown): the displayed width.
    sn, _, sd = (v.get("sample_aspect_ratio") or "1:1").partition(":")
    try:
        sar = int(sn) / int(sd)
    except (ValueError, ZeroDivisionError):
        sar = 1.0
    if sar > 0 and abs(sar - 1) > 0.01:
        w = round(w * sar)
    rot = 0
    for sd in v.get("side_data_list", []) or []:
        if "rotation" in sd:
            rot = int(sd["rotation"])
    rot = rot or int((v.get("tags") or {}).get("rotate", 0) or 0)
    if abs(rot) % 180 == 90:
        w, h = h, w
    num, _, den = (v.get("avg_frame_rate") or v.get("r_frame_rate") or "30/1").partition("/")
    try:
        fps = float(num) / float(den or 1)
    except (ValueError, ZeroDivisionError):
        fps = 30.0
    if not 1 <= fps <= 240:
        num, _, den = (v.get("r_frame_rate") or "30/1").partition("/")
        fps = float(num) / float(den or 1) if float(den or 1) else 30.0
    fmt = data.get("format", {})
    br = v.get("bit_rate") or fmt.get("bit_rate")
    return {"width": w, "height": h, "fps": round(fps, 3), "codec": v.get("codec_name"),
            "pix_fmt": v.get("pix_fmt"), "space": v.get("color_space"), "range": v.get("color_range"),
            "transfer": v.get("color_transfer"),
            "interlaced": v.get("field_order") in ("tt", "bb", "tb", "bt"),
            "audio": a.get("codec_name") if a else None,
            "bitrate": int(br) if br else None, "duration": float(fmt.get("duration") or 0),
            "size": int(fmt.get("size") or 0),
            "tags": {k.lower(): str(v) for k, v in (fmt.get("tags") or {}).items()}}


def source(clip: dict) -> dict:
    """For the phone's download sheet: the original's size and what the choices will do."""
    path = Path(clip["path"])
    if path.suffix.lower() == ".insv":
        return {"supported": False, "error": "360° Insta360 clips can't be downloaded yet."}
    try:
        p = probe(path)
    except Exception as e:
        return {"supported": False, "error": f"Couldn't read the clip: {str(e)[:120]}"}
    return {"supported": True, "width": p["width"], "height": p["height"], "fps": p["fps"],
            "codec": p["codec"], "size": p["size"] or None, "duration": p["duration"],
            "hdr": is_hlg(clip, p), "lut": lut_file(clip), "ext": path.suffix.lower().lstrip("."),
            "passthrough": path.suffix.lower() in PLAIN}


# MARK: Jobs

class Jobs:
    def __init__(self, folder: Path = DIR):
        self.dir = folder
        self.lock = threading.Lock()
        self.jobs: dict[str, dict] = {}
        self.queue: list[str] = []
        self.wake = threading.Condition(self.lock)
        threading.Thread(target=self._worker, daemon=True).start()
        threading.Thread(target=self._watchdog, daemon=True).start()

    def public(self, j: dict) -> dict:
        out = {k: j.get(k) for k in ("job", "state", "progress", "size", "name")}
        if j.get("error"):
            out["error"] = j["error"]
        # Where the file is, for the Mac app's phone server (it strips this before the phone sees it).
        if j["state"] == "done":
            out["file"] = j["file"]
            out["clip"] = j.get("clip")
        return out

    def start(self, clip: dict, quality: str, lut: bool, part=None) -> dict:
        """part: (start, end) seconds, for only that stretch of the clip."""
        quality = str(quality)
        if part is not None:
            a, b = float(part[0]), float(part[1])
            if not (0 <= a < b):
                return {"job": None, "state": "error", "progress": 0, "size": None, "name": Path(clip["path"]).name,
                        "error": "The out point has to be after the in point."}
            part = (a, b)
        path = Path(clip["path"])
        if path.suffix.lower() == ".insv":
            return {"job": None, "state": "error", "progress": 0, "size": None, "name": path.name,
                    "error": "360° Insta360 clips can't be downloaded yet."}
        if quality not in QUALITIES:
            return {"job": None, "state": "error", "progress": 0, "size": None, "name": path.name,
                    "error": f"Unknown quality {quality}."}
        try:
            st = path.stat()
        except OSError:
            return {"job": None, "state": "error", "progress": 0, "size": None, "name": path.name,
                    "error": "The clip's file isn't reachable (is the NAS connected?)."}
        use_lut = bool(lut and lut_file(clip))
        job = key(clip, st.st_mtime, st.st_size, quality, use_lut, part)
        with self.lock:
            j = self.jobs.get(job)
            if j and j["state"] != "error":
                j["polled"] = time.time()
                return self.public(j)
        # Passthrough needs no probe: the original as-is.
        if quality == "full" and not use_lut and not part and path.suffix.lower() in PLAIN:
            j = {"job": job, "state": "done", "progress": 1.0, "size": st.st_size, "name": path.name,
                 "file": str(path), "clip": clip["id"], "polled": time.time()}
            with self.lock:
                self.jobs[job] = j
            return self.public(j)
        cached = self._cached(job)
        if cached:
            cached["clip"] = clip["id"]
            with self.lock:
                self.jobs[job] = cached
            return self.public(cached)
        j = {"job": job, "state": "queued", "progress": 0.0, "size": None, "name": f"{path.stem}.mp4",
             "clip": clip["id"], "clip_data": {k: clip.get(k) for k in ("id", "path", "lut", "log", "frameLut")},
             "quality": quality, "lut": use_lut, "part": part, "polled": time.time()}
        with self.lock:
            self.jobs[job] = j
            self.queue.append(job)
            self.wake.notify_all()
        return self.public(j)

    def status(self, job: str) -> dict | None:
        if not JOB_ID.match(job or ""):
            return None
        with self.lock:
            j = self.jobs.get(job)
            if j:
                j["polled"] = time.time()
                return self.public(j)
        cached = self._cached(job)  # finished before the engine restarted
        if cached:
            with self.lock:
                self.jobs[job] = cached
            return self.public(cached)
        return None

    def file(self, job: str) -> tuple[str, str] | None:
        """(path, download name) of a finished job."""
        st = self.status(job)
        if not st or st["state"] != "done":
            return None
        if st["file"].startswith(str(self.dir)):
            try:
                os.utime(st["file"])  # counts as used: the 24 h start again
            except OSError:
                pass
        return st["file"], st["name"]

    def _cached(self, job: str) -> dict | None:
        mp4, meta = self.dir / f"{job}.mp4", self.dir / f"{job}.json"
        if not (mp4.exists() and meta.exists()):
            return None
        try:
            m = json.loads(meta.read_text())
        except (OSError, ValueError):
            return None
        return {"job": job, "state": "done", "progress": 1.0, "size": mp4.stat().st_size,
                "name": m.get("name") or f"{job}.mp4", "file": str(mp4), "clip": m.get("clip"),
                "polled": time.time()}

    def _worker(self):
        while True:
            with self.lock:
                while not self.queue:
                    self.wake.wait()
                job = self.queue.pop(0)
                j = self.jobs.get(job)
                if not j or j["state"] != "queued":
                    continue
                j["state"] = "running"
            try:
                self._run(j)
            except Exception as e:  # never take the worker down
                j.update(state="error", error=str(e)[:300])

    def _run(self, j: dict):
        self.dir.mkdir(parents=True, exist_ok=True)
        self.clean()
        clip = j["clip_data"]
        p = probe(Path(clip["path"]))
        part = self.dir / f"{j['job']}.part.mp4"
        pl = plan(clip, p, j["quality"], j["lut"], part, j.get("part"))
        if pl["kind"] == "error":
            j.update(state="error", error=pl["error"])
            return
        if pl["kind"] == "copy":
            j.update(state="done", progress=1.0, size=Path(pl["file"]).stat().st_size, file=pl["file"], name=pl["name"])
            return
        j["name"] = pl["name"]
        proc = subprocess.Popen(pl["cmd"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        j["proc"] = proc
        err = []
        threading.Thread(target=lambda: err.extend(proc.stderr), daemon=True).start()
        dur = (j["part"][1] - j["part"][0]) if j.get("part") else (p["duration"] or 0)
        for line in proc.stdout:
            k, _, v = line.strip().partition("=")
            if k == "out_time_us" and dur and v.lstrip("-").isdigit():
                j["progress"] = round(max(0.0, min(0.99, int(v) / 1e6 / dur)), 3)
        proc.wait()
        j.pop("proc", None)
        if j.get("abandoned"):
            part.unlink(missing_ok=True)
            return
        if proc.returncode != 0 or not part.exists():
            part.unlink(missing_ok=True)
            msg = "".join(err).strip().splitlines()
            j.update(state="error", error="ffmpeg failed: " + (msg[-1][:200] if msg else f"code {proc.returncode}"))
            return
        final = self.dir / f"{j['job']}.mp4"
        (self.dir / f"{j['job']}.json").write_text(json.dumps({"name": pl["name"], "clip": clip["id"],
                                                               "source": clip["path"]}))
        part.replace(final)
        j.update(state="done", progress=1.0, size=final.stat().st_size, file=str(final))

    def _watchdog(self):
        while True:
            time.sleep(30)
            now = time.time()
            with self.lock:
                for job, j in list(self.jobs.items()):
                    if j["state"] in ("queued", "running") and now - j["polled"] > ABANDONED:
                        j["abandoned"] = True
                        if job in self.queue:
                            self.queue.remove(job)
                        if (proc := j.get("proc")) is not None:
                            proc.kill()
                        del self.jobs[job]
                    elif j["state"] in ("done", "error") and now - j["polled"] > KEEP_SECONDS:
                        del self.jobs[job]

    def clean(self):
        """Files unused for a day go; past 20 GB, the least recently used go first."""
        try:
            files = [(f, f.stat()) for f in self.dir.glob("*.mp4") if not f.name.endswith(".part.mp4")]
        except OSError:
            return
        with self.lock:
            busy = {j["job"] for j in self.jobs.values() if j["state"] in ("queued", "running")}
        now = time.time()
        files.sort(key=lambda fs: fs[1].st_mtime)
        total = sum(s.st_size for _, s in files)
        for f, s in files:
            if f.stem in busy:
                continue
            if now - s.st_mtime > KEEP_SECONDS or total > MAX_BYTES:
                total -= s.st_size
                f.unlink(missing_ok=True)
                f.with_suffix(".json").unlink(missing_ok=True)
        # Leftovers of runs that never finished (the engine stopped mid-encode).
        for f in self.dir.glob("*.part.mp4"):
            if f.name.split(".")[0] not in busy and now - f.stat().st_mtime > 3600:
                f.unlink(missing_ok=True)
