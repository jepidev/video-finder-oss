"""Streaming for the phone: HLS made on the Mac while you watch.

Sony 4K clips are ~100 Mb/s with the index at the end of the file, so playing the original on the
phone means waiting for the NAS and the network. Here ffmpeg re-encodes them small (720p ~3 Mb/s
or 1080p ~6 Mb/s, VideoToolbox) into 2-second MPEG-TS segments, through the clip's LUT as the
downloads and thumbnails are (vf/export.py), so the phone never applies one itself.

The playlist is a complete VOD playlist from the start (the duration is known), so AVPlayer shows
the whole clip and seeks anywhere. Segments are made on demand: a request for one that the encoder
will reach soon waits for it; a request far from it restarts ffmpeg at that segment. Segment n
always covers [2n, 2n + 2) s of the clip (keyframes forced on that grid, timestamps offset to the
clip's time), so segments from different runs line up. The playlist's EXT-X-START makes the player
begin at the matched moment, and the encoder is already started there when the playlist is asked for.

A session = one (clip, quality, LUT). At most 2 at once (a new one stops the least recently used);
one nobody asked anything of for 60 s is stopped and its files deleted.
"""
import hashlib
import math
import os
import shutil
import subprocess
import tempfile
import threading
import time
from collections import OrderedDict
from pathlib import Path
from urllib.parse import quote

from . import export
from .extract import tools

SEG = 2.0
IDLE = 60
MAX_SESSIONS = 2
WAIT = 25          # seconds a segment request waits for the encoder
AHEAD = 4          # a request up to this many segments past the encoder waits instead of restarting
# quality -> (export size name, bits per second at 30 fps)
# "360" is for a weak connection (cellular with one bar): ~0.8 Mb/s.
QUALITIES = {"auto": ("720", 3_000_000), "1080": ("1080", 6_000_000), "360": ("360", 800_000)}
BASE = Path(os.environ.get("VF_STREAM_DIR", Path(tempfile.gettempdir()) / "video-finder-stream"))


# MARK: Planning (pure, unit tested)

def durations(duration: float) -> list[float]:
    """EXTINF of each segment: 2 s each, the last one what's left."""
    duration = max(float(duration or 0), 0.1)
    n = max(1, math.ceil(duration / SEG - 1e-3))
    return [SEG] * (n - 1) + [round(duration - SEG * (n - 1), 3)]


def segment_at(t: float, duration: float) -> int:
    return min(max(0, int((t or 0) // SEG)), len(durations(duration)) - 1)


def playlist(duration: float, query: str, start: float | None = None) -> str:
    """The whole clip as a VOD playlist. `query` (id, q, lut) goes on every segment URI, which is
    relative to the playlist: seg.ts?<query>&n=<i>."""
    segs = durations(duration)
    out = ["#EXTM3U", "#EXT-X-VERSION:3", f"#EXT-X-TARGETDURATION:{math.ceil(max(segs))}",
           "#EXT-X-MEDIA-SEQUENCE:0", "#EXT-X-PLAYLIST-TYPE:VOD", "#EXT-X-INDEPENDENT-SEGMENTS"]
    if start and start > 0:
        out.append(f"#EXT-X-START:TIME-OFFSET={min(start, max(0.0, duration - 0.5)):.3f},PRECISE=YES")
    for i, d in enumerate(segs):
        out += [f"#EXTINF:{d:.3f},", f"seg.ts?{query}&n={i}"]
    out.append("#EXT-X-ENDLIST")
    return "\n".join(out) + "\n"


def source(clip: dict, quality: str) -> Path:
    """What to read: for Auto (720p), the DJI .LRF light copy when there is one (7 Mb/s instead of
    100+ off the NAS, same picture and timing); otherwise the original."""
    if quality in ("auto", "360") and clip.get("light") and not clip["path"].lower().endswith(".insv"):
        return Path(clip["light"])
    return Path(clip["path"])


def bitrate(quality: str, fps: float, source_rate: int | None) -> int:
    rate = QUALITIES[quality][1] * (1.3 if (fps or 30) > 40 else 1.0)
    if source_rate and source_rate > 500_000:
        rate = min(rate, source_rate * 1.1)
    return int(rate)


def command(clip: dict, probe: dict, src: Path, quality: str, lut: bool, start: int, out: Path) -> list:
    """ffmpeg for one run: from segment `start` to the end of the clip, into out/seg<n>.ts."""
    size, _ = QUALITIES[quality]
    w, h = export.fit(probe["width"], probe["height"], size)
    log_lut = export.lut_file(clip) if lut else None
    vf = export.filters(probe, w, h, log_lut, export.is_hlg(clip, probe), hevc=False)
    fps = probe.get("fps") or 30
    t0 = start * SEG
    seek = ["-ss", f"{t0:.3f}"] if t0 > 0 else []
    # Hardware decoding when the Mac can (Sony 4K 4:2:2 decodes ~1.5x faster); ffmpeg falls back
    # to software by itself, and the decoded frames are the same.
    return [tools()[0], "-hide_banner", "-nostdin", "-y", "-v", "error", "-hwaccel", "videotoolbox", *seek, "-i", str(src),
            "-map", "0:v:0", "-map", "0:a:0?", "-vf", ",".join(vf),
            "-c:v", "h264_videotoolbox", "-profile:v", "high", "-b:v", str(bitrate(quality, fps, probe.get("bitrate"))),
            # Keyframes on the 2 s grid only, so every segment starts with one at 2n s.
            "-g", str(max(1, round(fps * 10))), "-force_key_frames", f"expr:gte(t,n_forced*{SEG:g})",
            "-c:a", "aac", "-b:a", "128k", "-ac", "2", "-ar", "48000",
            # Timestamps in clip time, so segments of different runs follow on.
            "-output_ts_offset", f"{t0:.3f}",
            "-f", "hls", "-hls_time", f"{SEG:g}", "-hls_list_size", "0", "-hls_segment_type", "mpegts",
            "-hls_flags", "temp_file", "-start_number", str(start),
            "-hls_segment_filename", str(out / "seg%d.ts"), str(out / "ffmpeg.m3u8")]


# MARK: Sessions

class Session:
    def __init__(self, key: tuple, clip: dict, folder: Path):
        self.key, self.clip, self.dir = key, clip, folder
        self.quality, self.lut = key[1], key[2]
        self.proc: subprocess.Popen | None = None
        self.launching = False
        self.run_start = 0
        self.frontier = 0       # first segment from run_start on that isn't there yet
        self.error: str | None = None
        self.used = time.time()
        self.created = time.time()
        self.runs = 0
        self.asks = 0           # segment requests so far: the newest one may restart the encoder

    def seg(self, n: int) -> Path:
        return self.dir / f"seg{n}.ts"

    def running(self) -> bool:
        return self.launching or (self.proc is not None and self.proc.poll() is None)

    def advance(self):
        while self.seg(self.frontier).exists():
            self.frontier += 1


class Streams:
    def __init__(self, base: Path = BASE, probe=export.probe, popen=subprocess.Popen, watchdog=True):
        # One folder per engine: two engines (the app's and a test one) never share files.
        self.root = base / str(os.getpid())
        self._probe, self._popen = probe, popen
        self.lock = threading.RLock()
        self.sessions: "OrderedDict[tuple, Session]" = OrderedDict()
        self.probes: dict[tuple, dict] = {}
        self._clean_stale(base)
        if watchdog:
            threading.Thread(target=self._watchdog, daemon=True).start()

    # The engine's two endpoints.

    def playlist(self, clip: dict, quality: str, lut: bool, start: float | None) -> str:
        """Starts encoding where the player will begin, then answers at once."""
        s = self.session(clip, quality, lut)
        duration = clip.get("duration") or self.probe(source(clip, quality)).get("duration") or 0
        n = segment_at(start or 0, duration)
        with self.lock:
            s.used = time.time()
            s.advance()
            if not s.seg(n).exists() and not (s.running() and s.run_start <= n <= s.frontier + AHEAD):
                self._restart(s, n)
        query = f"id={quote(clip['id'], safe='')}&q={quality}&lut={1 if lut else 0}"
        return playlist(duration, query, start)

    def segment(self, clip: dict, quality: str, lut: bool, n: int, wait: float = WAIT) -> Path | None:
        """The file of segment n once it's made (None: past the end, failed, or too slow)."""
        s = self.session(clip, quality, lut)
        if os.environ.get("VF_STREAM_LOG"):
            print(f"stream {s.key[0]} {s.key[1]}: segment {n} asked", flush=True)
        deadline = time.time() + wait
        restarts = 0
        with self.lock:
            s.asks += 1
            ask = s.asks
        while True:
            with self.lock:
                s.used = time.time()
                if s.seg(n).exists():
                    return s.seg(n)
                s.advance()
                running = s.running()
                # Our own run failed, or ended without making it (past the end of the clip).
                if not running and restarts and (s.error or s.run_start <= n):
                    return None
                if not running or n < s.run_start or n > s.frontier + AHEAD:
                    # Only the newest request moves the encoder: after a seek, the player drops
                    # its request for the old spot, but that one is still waiting here.
                    if ask != s.asks or restarts >= 3:
                        return None
                    self._restart(s, n)
                    restarts += 1
            if time.time() > deadline:
                return None
            time.sleep(0.04)

    # Bookkeeping.

    def session(self, clip: dict, quality: str, lut: bool) -> Session:
        key = (clip["id"], quality, bool(lut))
        with self.lock:
            s = self.sessions.get(key)
            if s:
                self.sessions.move_to_end(key)
                return s
            while len(self.sessions) >= MAX_SESSIONS:
                _, old = self.sessions.popitem(last=False)
                self._stop(old)
            folder = self.root / hashlib.sha1(repr(key).encode()).hexdigest()[:16]
            shutil.rmtree(folder, ignore_errors=True)
            folder.mkdir(parents=True, exist_ok=True)
            s = self.sessions[key] = Session(key, clip, folder)
            return s

    def probe(self, path: Path) -> dict:
        try:
            st = path.stat()
            k = (str(path), st.st_mtime, st.st_size)
        except OSError:
            k = (str(path), 0, 0)
        if k not in self.probes:
            self.probes[k] = self._probe(path)
        return self.probes[k]

    def _restart(self, s: Session, n: int):
        """Kills the run in progress and starts one at segment n (probing off the lock)."""
        if os.environ.get("VF_STREAM_LOG"):
            print(f"stream {s.key[0]} {s.key[1]}: start at segment {n} (was {s.run_start}..{s.frontier})", flush=True)
        self._kill(s)
        s.run_start = s.frontier = n
        s.advance()
        s.error = None
        s.launching = True
        s.runs += 1
        run = s.runs

        def launch():
            try:
                src = source(s.clip, s.quality)
                p = self.probe(src)
                cmd = command(s.clip, p, src, s.quality, s.lut, n, s.dir)
                with self.lock:
                    if run != s.runs or s.key not in self.sessions:
                        return  # superseded while probing
                    s.proc = self._popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
                    proc = s.proc
                threading.Thread(target=self._reap, args=(s, proc, run), daemon=True).start()
            except Exception as e:
                s.error = str(e)[:300]
            finally:
                with self.lock:
                    if run == s.runs:
                        s.launching = False

        threading.Thread(target=launch, daemon=True).start()

    def _reap(self, s: Session, proc, run: int):
        err = proc.stderr.read() if proc.stderr else ""
        proc.wait()
        if proc.returncode not in (0, -9, -15) and run == s.runs:
            lines = (err or "").strip().splitlines()
            s.error = "ffmpeg failed: " + (lines[-1][:200] if lines else f"code {proc.returncode}")
            print(f"Video Finder: stream {s.key[0]} {s.key[1]}: {s.error}", flush=True)

    def _kill(self, s: Session):
        if s.proc is not None and s.proc.poll() is None:
            s.proc.kill()
        s.proc = None

    def _stop(self, s: Session):
        s.runs += 1  # a launch still probing gives up
        self._kill(s)
        shutil.rmtree(s.dir, ignore_errors=True)

    def stop_all(self):
        """The engine is quitting: its encoders go too (they'd run to the end of the clip)."""
        with self.lock:
            for key, s in list(self.sessions.items()):
                del self.sessions[key]
                self._stop(s)
        shutil.rmtree(self.root, ignore_errors=True)

    def stop_idle(self, now: float | None = None):
        now = now or time.time()
        with self.lock:
            for key, s in list(self.sessions.items()):
                if now - s.used > IDLE:
                    del self.sessions[key]
                    self._stop(s)

    def _watchdog(self):
        while True:
            time.sleep(5)
            self.stop_idle()

    @staticmethod
    def _clean_stale(base: Path):
        """Folders left by engines that are gone."""
        try:
            for d in base.iterdir():
                if d.name.isdigit() and int(d.name) != os.getpid():
                    try:
                        os.kill(int(d.name), 0)
                    except ProcessLookupError:
                        shutil.rmtree(d, ignore_errors=True)
                    except PermissionError:
                        pass
        except OSError:
            pass
