"""Which LUT turns a clip's flat log picture into normal colour, and applying one to a thumbnail.

Sony S-Log3 thumbnails get their LUT when they're extracted. DJI D-Log M clips are indexed as
recorded and get theirs when shown (thumbnails here, video in the app), so clips indexed before
this existed look right without re-reading the footage.
"""
import io
import json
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


# ---- your own choices: luts/custom/luts.json (Settings → LUTs in the app, or Claude) --------------
#
# {"rules": [{"camera": "DJI Mini4Pro", "gamma": "D-Log M", "lut": "custom/Mini4Pro.cube"}, ...]}
# camera: as the clip's metadata says it ("" = any camera). gamma: the log profile ("" = any; else
# matched without case, "s-log3" matches "s-log3-cine"). lut: a .cube under luts/, or "" for none.
# The first rule that matches wins over the built-in choice below. LUT files you add are copied
# into luts/custom/ (ignored by git), so luts/ keeps everything the apps can load.
CUSTOM_DIR = DIR / "custom"
RULES_FILE = CUSTOM_DIR / "luts.json"
_rules_cache = {"stamp": None, "rules": []}


def rules() -> list:
    """The saved rules (re-read when the file changes)."""
    try:
        st = RULES_FILE.stat()
        stamp = (st.st_mtime_ns, st.st_size)
    except OSError:
        return []
    if stamp != _rules_cache["stamp"]:
        try:
            data = json.loads(RULES_FILE.read_text())
            got = data.get("rules", []) if isinstance(data, dict) else []
        except (OSError, ValueError):
            got = []
        _rules_cache.update(stamp=stamp, rules=[clean_rule(r) for r in got if isinstance(r, dict)])
    return _rules_cache["rules"]


def clean_rule(r: dict) -> dict:
    return {"camera": str(r.get("camera") or "").strip(), "gamma": str(r.get("gamma") or "").strip(),
            "lut": str(r.get("lut") or "").strip()}


def save_rules(new: list) -> list:
    """Replace the rules. Raises ValueError for a LUT file that isn't under luts/."""
    out = []
    for r in map(clean_rule, new):
        if r["lut"] and not lut_exists(r["lut"]):
            raise ValueError(f"no LUT file luts/{r['lut']}")
        if not r["camera"] and not r["gamma"]:
            raise ValueError("a rule needs a camera, a log profile, or both")
        if (r["camera"].lower(), r["gamma"].lower()) not in {(o["camera"].lower(), o["gamma"].lower()) for o in out}:
            out.append(r)
    CUSTOM_DIR.mkdir(parents=True, exist_ok=True)
    tmp = RULES_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps({"rules": out}, indent=1, ensure_ascii=False) + "\n")
    tmp.replace(RULES_FILE)
    return rules()


def set_rule(camera: str, gamma: str = "", lut: str | None = "") -> list:
    """Add or replace the rule for this camera and profile; lut=None removes it (back to built in)."""
    key = (camera.strip().lower(), (gamma or "").strip().lower())
    kept = [r for r in rules() if (r["camera"].lower(), r["gamma"].lower()) != key]
    if lut is not None:
        kept.insert(0, {"camera": camera, "gamma": gamma or "", "lut": lut})
    return save_rules(kept)


def lut_exists(name: str) -> bool:
    p = (DIR / name).resolve()
    return p.suffix.lower() == ".cube" and p.is_file() and DIR.resolve() in p.parents


def files() -> list:
    """Every LUT the apps can use, relative to luts/."""
    return sorted(str(p.relative_to(DIR)) for p in DIR.rglob("*.cube"))


def import_file(src) -> str:
    """Copy a .cube into luts/custom/ and return its name relative to luts/. The same file again
    gives the same name; a different file with that name gets a new one (the apps cache by name)."""
    src = Path(src).expanduser()
    if src.suffix.lower() != ".cube" or not src.is_file():
        raise ValueError(f"not a .cube file: {src}")
    data = src.read_bytes()
    if b"LUT_3D_SIZE" not in data:
        raise ValueError(f"{src.name} isn't a 3D LUT (no LUT_3D_SIZE)")
    CUSTOM_DIR.mkdir(parents=True, exist_ok=True)
    dest, n = CUSTOM_DIR / src.name, 1
    while dest.exists() and dest.read_bytes() != data:
        n += 1
        dest = CUSTOM_DIR / f"{src.stem}-{n}{src.suffix}"
    if not dest.exists():
        dest.write_bytes(data)
    return str(dest.relative_to(DIR))


def _rule(camera: str | None, gamma: str | None):
    cam, g = (camera or "").lower(), (gamma or "").lower()
    for r in rules():
        if (not r["camera"] or r["camera"].lower() == cam) and (not r["gamma"] or r["gamma"].lower() in g):
            return r
    return None


def builtin(camera: str | None, gamma: str | None) -> str | None:
    """The LUT this repo picks on its own (ignoring your rules), if its file is in luts/."""
    name = _for_clip(camera, gamma)
    return name if name and (DIR / name).exists() else None


def for_clip(camera: str | None, gamma: str | None) -> str | None:
    """The LUT file (relative to luts/) this clip plays through, or None: your rule if one
    matches, else the built-in choice (None when that file isn't in luts/: the camera makers'
    LUTs aren't shipped, see luts/README.md)."""
    r = _rule(camera, gamma)
    if r is not None:
        return r["lut"] if r["lut"] and (DIR / r["lut"]).exists() else None
    return builtin(camera, gamma)


def baked(camera: str | None, gamma: str | None) -> bool:
    """Thumbnails made with Sony's S-Log3 LUT already in them (vf/extract.py, at index time)."""
    return builtin(camera, gamma) == SONY


def thumb_lut(camera: str | None, gamma: str | None) -> str | None:
    """The LUT a stored thumbnail still needs when shown: none if one was baked in when indexed."""
    return None if baked(camera, gamma) else for_clip(camera, gamma)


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
    # No gamma yet = indexed before it was read: DJI cameras in this table record D-Log M.
    if camera in DJI and g in ("", "d-log m"):
        return DJI[camera]
    return None


def is_hlg(gamma: str | None) -> bool:
    return "hlg" in (gamma or "").lower()


def for_frames(camera: str | None, gamma: str | None) -> str | None:
    """The LUT a frame read straight from the file needs (Claude's full-size frames): your rule,
    else HLG's for HLG footage, else the clip's."""
    if _rule(camera, gamma) is not None:
        return for_clip(camera, gamma)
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
