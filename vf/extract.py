"""Pull one small frame every few seconds (keyframes only, so it's fast) and the audio out of each clip."""
import json
import os
import re
import subprocess
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PIL import Image

from . import avchd, luts, naswalk, store

ROOT = Path(__file__).resolve().parent.parent


def tool(name: str) -> str:
    """Full path of ffmpeg / ffprobe. Apps opened from the Dock get a minimal PATH without
    Homebrew, so look in Homebrew's usual places too."""
    import shutil
    for p in (shutil.which(name), f"/opt/homebrew/bin/{name}", f"/usr/local/bin/{name}"):
        if p and Path(p).exists():
            return p
    raise RuntimeError(f"{name} not found: install it with  brew install ffmpeg")


FFMPEG, FFPROBE = None, None


def tools():
    global FFMPEG, FFPROBE
    if FFMPEG is None:
        FFMPEG, FFPROBE = tool("ffmpeg"), tool("ffprobe")
    return FFMPEG, FFPROBE
SONY_LUT = ROOT / "luts" / "SLog3SGamut3.CineToLC-709TypeA.cube"
VIDEO_EXT = {".mp4", ".mov", ".mxf", ".m4v", ".mts", ".insv",
             # Older phones and camcorders: ffmpeg reads them; the apps play them through the
             # engine's stream (vf/stream.py), as they already do for AVCHD.
             ".3gp", ".3g2", ".m2ts", ".m2t", ".avi", ".mpg", ".mpeg", ".wmv", ".mkv", ".webm", ".flv",
             ".mod", ".tod", ".dv", ".vob"}
# Frame sampling. Scene score between keyframes (0.5 s apart on the ZV-E1): tripod shots sit
# around 0.003-0.01, handheld walking 0.03-0.1; 0.02 splits them.
MOTION = 0.02
MIN_GAP = 1.5
MAX_GAP = 10.0
WIDTH = 640


def insta_preview(path: Path) -> Path | None:
    """Insta360 records each lens to its own .insv (VID_<date>_<time>_00_<n>, _10_ for the second
    lens) plus a small LRV_<date>_<time>_11_<n>.lrv with both lenses side by side. That preview is
    what we index and play; the .insv files stay the originals."""
    m = re.match(r"VID_(\d{8}_\d{6})_\d{2}_(\d+)\.insv$", path.name, re.I)
    if not m:
        return None
    for name in (f"LRV_{m.group(1)}_11_{m.group(2)}.lrv", f"LRV_{m.group(1)}_01_{m.group(2)}.lrv"):
        for cand in (path.with_name(name), path.with_name(name.replace(".lrv", ".LRV"))):
            if cand.exists():
                return cand
    return None


CALIBRATION = re.compile(rb"2(?:_-?\d+(?:\.\d+)?){33}")


def insta_calibration(path: Path) -> dict | None:
    """Insta360's factory calibration, written near the end of every .insv: for each lens the
    radius (pixels for 90 degrees off its axis), centre x/y and rotation, in the camera's full
    dual-fisheye frame (`width` wide, both lenses side by side). The 360 viewer scales it to the
    preview, so the two lenses meet where they really do."""
    if path.suffix.lower() != ".insv":
        return None
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 4_000_000))
            tail = f.read()
    except OSError:
        return None
    for m in CALIBRATION.finditer(tail):
        v = [float(x) for x in m.group().decode().split("_")[1:]]
        if len(v) < 33 or v[13] < 1000:  # the other (newer) model has a different layout
            continue
        a, b = v[0:16], v[16:32]
        cal = {"width": a[13], "height": a[14],
               "lenses": [{"r": l[0], "cx": l[1], "cy": l[2], "yaw": l[3], "pitch": l[4], "roll": l[5]} for l in (a, b)]}
        # A finer correction measured on this camera's footage (tools/fit_insta_seam.py), if any.
        try:
            fits = json.loads((Path(__file__).parent / "insta_seam.json").read_text())
            key = f"{a[1]:g}_{a[2]:g}_{b[1]:g}_{b[2]:g}"
            if key in fits:
                cal["fit"] = {k: fits[key][k] for k in ("rotate", "scale", "curve", "shift") if k in fits[key]}
        except (OSError, ValueError):
            pass
        return cal
    return None


def light_copy(path: Path) -> Path | None:
    """A small copy the camera wrote beside the clip, for smooth playback when several play at
    once: DJI's .LRF (960 px H.264, same length and colour as the original), Insta360's .lrv."""
    if path.suffix.lower() == ".insv":
        return insta_preview(path)
    for ext in (".LRF", ".lrf"):
        cand = path.with_suffix(ext)
        if cand.exists():
            return cand
    return None


def is_second_lens(path: Path) -> bool:
    """The _10_ .insv is the same recording as the _00_ one (other lens): one clip, not two."""
    return path.suffix.lower() == ".insv" and "_10_" in path.name and path.with_name(path.name.replace("_10_", "_00_")).exists()


def split_lenses(frames_dir: Path, frames: list) -> list:
    """Each 2:1 frame of an Insta360 preview -> one square frame per lens (same time), so the
    models see two ordinary fisheye pictures instead of one strip."""
    out = []
    for f in frames:
        p = frames_dir / f["file"]
        im = Image.open(p)
        w, h = im.size
        for k, x in enumerate((0, w // 2)):
            name = f"{p.stem}{'ab'[k]}.jpg"
            im.crop((x, 0, x + w // 2, h)).save(frames_dir / name, "JPEG", quality=92)
            out.append({**f, "file": name, "lens": k})
        p.unlink()
    return out


def clip_id(path: Path) -> str:
    # Readable and unique enough: parent folder + file stem.
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", f"{path.parent.name}__{path.stem}")


def embedded_sony_xml(path: Path) -> bytes | None:
    """Sony also stores the same XML inside the MP4 (near the end, sometimes the start), so
    clips copied without their M01.XML still say which camera and gamma they were shot with."""
    try:
        size = path.stat().st_size
        with open(path, "rb") as f:
            chunks = [f.read(4 << 20)]
            f.seek(max(0, size - (4 << 20)))
            chunks.append(f.read())
    except OSError:
        return None
    for buf in reversed(chunks):
        i = buf.find(b"<NonRealTimeMeta")
        if i >= 0:
            j = buf.find(b"</NonRealTimeMeta>", i)
            if j > 0:
                return buf[i:j + len(b"</NonRealTimeMeta>")]
    return None


def sony_xml(path: Path) -> dict:
    """Sony cameras write <stem>M01.XML next to the clip: date, camera, lens, gamma."""
    xml = path.with_name(path.stem + "M01.XML")
    try:
        root = ET.parse(xml).getroot() if xml.exists() else None
        if root is None and path.suffix.lower() == ".mp4" and (data := embedded_sony_xml(path)):
            root = ET.fromstring(data)
    except ET.ParseError:
        return {}
    if root is None:
        return {}
    ns = {"m": root.tag.split("}")[0].strip("{")} if root.tag.startswith("{") else {"m": ""}
    info = {}
    if (d := root.find("m:CreationDate", ns)) is not None:
        info["date"] = d.get("value")
    if (d := root.find("m:Device", ns)) is not None:
        info["camera"] = f"{d.get('manufacturer', '')} {d.get('modelName', '')}".strip()
    if (d := root.find("m:Lens", ns)) is not None:
        info["lens"] = d.get("modelName")
    for item in root.iter("{%s}Item" % ns["m"]):
        if item.get("name") == "CaptureGammaEquation":
            info["gamma"] = item.get("value")
    return info


def sony_rtmd_gamma(path: Path) -> str | None:
    """The gamma from Sony's per-frame metadata track, for clips whose XML doesn't say (a6300)."""
    try:
        data = subprocess.run([tools()[0], "-v", "error", "-i", str(path), "-map", "0:d:0?", "-frames:d", "1",
                               "-c", "copy", "-f", "data", "-"], capture_output=True, timeout=60).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    i = data.find(b"\x32\x10\x00\x10")
    return luts.SONY_RTMD_GAMMA.get(data[i + 4:i + 20]) if i >= 0 else None


def sony_meta(path: Path, camera: str | None) -> dict:
    """sony_xml, plus the gamma from the rtmd track when the XML has none."""
    info = sony_xml(path)
    if not info.get("gamma") and (info.get("camera") or camera or "").startswith("Sony"):
        if g := sony_rtmd_gamma(path):
            info["gamma"] = g
    return info


def probe(path: Path) -> dict:
    out = subprocess.run(
        [tools()[1], "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)],
        capture_output=True, text=True,
    )
    data = json.loads(out.stdout or "{}")
    fmt = data.get("format", {})
    v = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"), {})
    tags = {k.lower(): v for k, v in fmt.get("tags", {}).items()}
    # iPhone: com.apple.quicktime.make/model; others often put it in make/model or encoder.
    make = tags.get("com.apple.quicktime.make") or tags.get("make") or ""
    model = tags.get("com.apple.quicktime.model") or tags.get("model") or ""
    if not model and "dji" in (tags.get("encoder") or "").lower():
        make, model = "DJI", tags["encoder"].replace("DJI", "").strip() or "DJI"
    camera = f"{make} {model}".strip() if model and make.lower() not in model.lower() else model or None
    # Older DJI drones write no camera tags at all; their files are still named DJI_xxxx.
    if not camera and path.name.upper().startswith("DJI_"):
        camera = "DJI"
    if path.suffix.lower() == ".insv":
        camera = "Insta360"
    return {
        "camera": camera,
        "audio": any(s.get("codec_type") == "audio" for s in data.get("streams", [])),
        "gamma": luts.dji_gamma(camera, v.get("pix_fmt"), v.get("color_transfer"))
                 or luts.apple_gamma(make, v.get("color_primaries"), v.get("color_transfer"))
                 or ("HLG" if v.get("color_transfer") == "arib-std-b67" else None),
        "duration": float(fmt.get("duration", 0) or 0),
        "width": v.get("width"),
        "height": v.get("height"),
        # AVCHD camcorders keep it inside the video stream, where ffprobe doesn't look.
        "date": tags.get("creation_time") or (avchd.recorded(path) if path.suffix.lower() in (".mts", ".m2ts") else None),
    }


def extract_clip(path: Path, out_dir: Path) -> dict:
    cid = clip_id(path)
    frames_dir = out_dir / "frames" / cid
    meta_file = frames_dir / "clip.json"
    if meta_file.exists():
        return json.loads(meta_file.read_text())

    meta = {"id": cid, "path": str(path), **probe(path)}
    xml = sony_meta(path, meta.get("camera"))
    meta.update({k: v for k, v in xml.items() if v})
    is_log = luts.baked(meta.get("camera"), meta.get("gamma"))  # built-in choice only: never your rules

    frames_dir.mkdir(parents=True, exist_ok=True)
    # Insta360: read the small preview (both lenses side by side), wider so each lens gets 512 px.
    preview = insta_preview(path) if path.suffix.lower() == ".insv" else None
    source, width = (preview, 1024) if preview else (path, WIDTH)
    # Sony's LUT is "full in, full out": keep the code values as recorded.
    vf = f"scale={width}:-2" + (":in_range=full:out_range=full:in_color_matrix=bt709" if is_log else "")
    if is_log:
        vf += f",format=rgb48le,lut3d='{SONY_LUT}'"
    elif luts.is_hlg(meta.get("gamma")):  # Sony "rec2100-hlg", iPhone HDR: normal colours for the models
        vf += f",format=rgb48le,lut3d='{luts.DIR / luts.HLG}'"
    # Keep a frame when the picture changed (scene score vs the previous keyframe), but no
    # closer than MIN_GAP, and at least every MAX_GAP so static tripod shots still get some.
    vf += (f",select='isnan(prev_selected_t)+gte(t-prev_selected_t\\,{MAX_GAP})"
           f"+gt(scene\\,{MOTION})*gte(t-prev_selected_t\\,{MIN_GAP})',showinfo")
    cmd = [tools()[0], "-v", "info", "-nostats", "-nostdin", "-y", "-skip_frame", "nokey", "-i", str(source),
           "-map", "0:v:0", "-vf", vf, "-fps_mode", "vfr", "-q:v", "4", str(frames_dir / "%05d.jpg")]
    # Same read of the file: mono 48 kHz audio for the sound models. Drones record no sound,
    # and an audio output with nothing to map makes ffmpeg fail the whole clip.
    if meta.get("audio", True):
        cmd += ["-map", "0:a:0", "-ac", "1", "-ar", "48000", "-c:a", "pcm_s16le", str(frames_dir / "audio.wav")]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg failed on {path}: {proc.stderr[-500:]}")
    times = [float(t) for t in re.findall(r"pts_time:([0-9.]+)", proc.stderr)]
    meta["frames"] = [{"file": f"{i + 1:05d}.jpg", "t": round(t, 3)} for i, t in enumerate(times)]
    if preview:
        meta["frames"] = split_lenses(frames_dir, meta["frames"])
        meta["preview"] = str(preview)
    meta_file.write_text(json.dumps(meta, indent=1))
    return meta


def find_videos(folders):
    for folder in folders:
        for dirpath, dirnames, files in naswalk.walk(folder):
            dirnames[:] = [d for d in dirnames if not store.skip_dir(d)]
            for name in sorted(files):
                p = Path(dirpath) / name
                if p.suffix.lower() in VIDEO_EXT and not name.startswith("._") and not is_second_lens(p):
                    yield p


def extract_all(folders, out_dir: Path, jobs=3, log=print):
    videos = list(find_videos(folders))
    log(f"{len(videos)} videos")
    done = []

    def one(p):
        try:
            m = extract_clip(p, out_dir)
            log(f"  {p.name}: {len(m['frames'])} frames")
            return m
        except Exception as e:  # keep going: one bad file shouldn't stop the night
            log(f"  {p.name}: FAILED {e}")
            return None

    with ThreadPoolExecutor(jobs) as pool:
        for m in pool.map(one, videos):
            if m:
                done.append(m)
    return done
