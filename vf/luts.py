"""Which LUT turns a clip's flat log picture into normal colour, and applying one to a thumbnail.

Sony S-Log3 thumbnails get their LUT when they're extracted. DJI D-Log M clips are indexed as
recorded and get theirs when shown (thumbnails here, video in the app), so clips indexed before
this existed look right without re-reading the footage.
"""
import io
from functools import lru_cache
from pathlib import Path

import numpy as np
from PIL import Image

DIR = Path(__file__).resolve().parent.parent / "luts"
SONY = "SLog3SGamut3.CineToLC-709TypeA.cube"
# Sony S-Log2 / S-Gamut (a6300), turned into S-Log3 and through SONY so both look alike.
# Applied when shown, like DJI: those clips were indexed before their gamma was known.
# tools/make_slog2_lut.py.
SLOG2 = "SLog2SGamut-to-LC-709TypeA.cube"
# The a6300's own: its log clips look like its normal ones (Sony's LC-709 TypeA is much softer).
# Applied when shown. tools/make_a6300_luts.py.
A6300 = "Sony ILCE-6300"
A6300_SLOG2 = "a6300-SLog2-to-709.cube"
A6300_SLOG3 = "a6300-SLog3-to-709.cube"
# Rec.2100 HLG (Sony a7 III, iPhone HDR, DJI HLG): baked into thumbnails when indexed. The app plays
# HLG without it, since macOS already shows tagged HLG video correctly. tools/make_hlg_lut.py.
HLG = "HLG-Rec2020-to-Rec709.cube"
# iPhone 15 Pro+ Apple Log (ProRes, Rec.2020, no transfer tag). tools/make_applelog_lut.py.
APPLE_LOG = "AppleLog-to-Rec709.cube"
# DJI's own LUTs (shipped with DaVinci Resolve), one per camera.
DJI = {
    "DJI Mini5Pro": "dji/Mini5Pro-DLogM-to-Rec709.cube",
    "DJI Osmo Nano": "dji/OsmoNano-DLogM-to-Rec709.cube",
    "DJI OsmoPocket3": "dji/Pocket3-DLogM-to-Rec709.cube",
}


# Sony's per-frame metadata track (rtmd) names the gamma with a UL (local tag 0x3210). Cameras
# whose M01.XML has no CaptureGammaEquation (a6300) still write it there; no tag = profile off.
SONY_RTMD_GAMMA = {
    bytes.fromhex("060e2b34040101060e06040101010409"): "s-log2",
    bytes.fromhex("060e2b34040101060e06040101010605"): "s-log3",
}


def apple_gamma(make: str, primaries: str | None, transfer: str | None) -> str | None:
    """Apple Log has Rec.2020 colours and no transfer tag (iPhone HDR says HLG, SDR says Rec.709)."""
    if (make or "").lower() == "apple" and primaries == "bt2020" and transfer in (None, "", "unknown"):
        return "Apple Log"
    return None


def dji_gamma(camera: str | None, pix_fmt: str, transfer: str) -> str | None:
    """D-Log M is only recorded in 10-bit with a Rec.709 tag; 8-bit or HLG is normal colour."""
    if camera not in DJI:
        return None
    if transfer in ("arib-std-b67", "smpte2084"):
        return "HLG"
    return "D-Log M" if "10" in (pix_fmt or "") else "Normal"


def for_clip(camera: str | None, gamma: str | None) -> str | None:
    """The LUT file (relative to luts/) this clip plays through, or None (also when that file
    isn't in luts/: the camera makers' LUTs aren't shipped, see luts/README.md)."""
    name = _for_clip(camera, gamma)
    return name if name and (DIR / name).exists() else None


def _for_clip(camera: str | None, gamma: str | None) -> str | None:
    g = (gamma or "").lower()
    if camera == A6300 and "s-log" in g:
        return A6300_SLOG3 if "s-log3" in g else A6300_SLOG2
    if "s-log3" in g:
        return SONY
    if "s-log2" in g:
        return SLOG2
    if g == "apple log":
        return APPLE_LOG
    # No gamma yet = indexed before it was read: nearly all of this library's DJI footage is D-Log M.
    if camera in DJI and g in ("", "d-log m"):
        return DJI[camera]
    return None


def is_hlg(gamma: str | None) -> bool:
    return "hlg" in (gamma or "").lower()


def for_frames(camera: str | None, gamma: str | None) -> str | None:
    """The LUT a frame read straight from the file needs (Claude's full-size frames)."""
    return HLG if is_hlg(gamma) else for_clip(camera, gamma)


@lru_cache(maxsize=None)
def load(name: str) -> np.ndarray:
    """A .cube as an array indexed [blue, green, red] -> rgb (red runs fastest in the file)."""
    size, rows = 0, []
    for line in (DIR / name).read_text().splitlines():
        p = line.split()
        if p[:1] == ["LUT_3D_SIZE"]:
            size = int(p[1])
        elif len(p) == 3:
            try:
                rows.append([float(x) for x in p])
            except ValueError:
                pass
    return np.asarray(rows, np.float32).reshape(size, size, size, 3)


def apply(rgb: np.ndarray, name: str) -> np.ndarray:
    """Trilinear lookup for float RGB in 0-1, shape (..., 3)."""
    lut = load(name)
    n = lut.shape[0] - 1
    x = np.clip(rgb, 0, 1) * n
    i = np.minimum(x.astype(np.int32), n - 1)
    f = x - i
    r0, g0, b0 = i[..., 0], i[..., 1], i[..., 2]
    fr, fg, fb = f[..., 0:1], f[..., 1:2], f[..., 2:3]
    out = 0
    for db in (0, 1):
        for dg in (0, 1):
            for dr in (0, 1):
                w = (fb if db else 1 - fb) * (fg if dg else 1 - fg) * (fr if dr else 1 - fr)
                out = out + w * lut[b0 + db, g0 + dg, r0 + dr]
    return out


def jpeg(data: bytes, name: str) -> bytes:
    im = np.asarray(Image.open(io.BytesIO(data)).convert("RGB"), np.float32) / 255
    out = Image.fromarray((np.clip(apply(im, name), 0, 1) * 255 + 0.5).astype(np.uint8))
    buf = io.BytesIO()
    out.save(buf, "JPEG", quality=85)
    return buf.getvalue()
