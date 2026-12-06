"""The library, one folder at a time: each folder index becomes a "part" (its clips, vectors and
faces) saved on its own, so a start or a reload only re-reads the folders that changed.

A part is what Library.__init__ used to build inside its loop, with clip positions counted from
0 in that folder; server.Library assembles the parts in folder order (rebasing those positions)
and does the global steps. Reading one index takes seconds (the NAS checks for light copies and
Insta360 previews); loading its saved part takes milliseconds.
"""
import hashlib
import json
import os
import pickle
import re
import socket
import sqlite3
import time
from datetime import date
from pathlib import Path
from urllib.parse import quote

import numpy as np

from . import audio, facelib, luts, model, store
from .extract import insta_calibration, insta_preview, light_copy

# Bump when a part's contents change shape (code that isn't one of the files in code_key()).
VERSION = 1
# VF_SNAPSHOT: a test engine keeps its own saved parts instead of using the app engine's.
DIR = Path(os.environ.get("VF_SNAPSHOT") or store.CACHE.parent / "library")
if DIR.suffix == ".pickle":  # the variable used to name the single snapshot file
    DIR = DIR.with_suffix("")
SOUND_MIN = 0.6
UNRELIABLE_SOUNDS = {"rain", "raindrop", "thunder", "thunderstorm", "wind_noise_microphone"}
SHOOT_NAME = re.compile(r"^\d{4}-\d{2}")
# While an analysis job runs, the watcher reloads at most this often (and once when it ends).
BUSY_RELOAD = 600


def clip_day(dt):
    """The clip's day, or None when its date can't be read (one Google Photos file says year 157734)."""
    try:
        return date.fromisoformat(dt[:10]) if dt else None
    except ValueError:
        return None


PHOTO_EXT = {".heic", ".jpg", ".jpeg", ".dng"}


def photo_stems(folder):
    """Names (lowercase, no extension) of the photos in a folder, to spot Live Photo videos."""
    try:
        return {os.path.splitext(n)[0].lower() for n in os.listdir(folder)
                if os.path.splitext(n)[1].lower() in PHOTO_EXT}
    except OSError:
        return set()


def is_live(file, duration, stills):
    """An iPhone Live Photo's video (or an Android motion photo's): a clip of a few seconds with a
    photo of the same name beside it (IMG_1234.MOV next to IMG_1234.HEIC)."""
    stem, ext = os.path.splitext(file)
    return ext.lower() in (".mov", ".mp4") and (duration or 99) <= 4.0 and stem.lower() in stills


def shoot_folder(folder):
    """The shoot a clip belongs to: the nearest folder named with a date ("2025-05-01-park-walk"),
    so camera subfolders (zv-e1/, osmo-nano/) count as one shoot. Falls back to the clip's folder."""
    p = Path(folder)
    for q in (p, *p.parents):
        if SHOOT_NAME.match(q.name):
            return str(q)
    return folder


def code_key() -> str:
    """The code a part is made with. A change here rebuilds every part (server.py doesn't: the
    assembly is redone at every start anyway)."""
    here = Path(__file__).parent
    parts = [str(p.stat().st_mtime) for p in (Path(__file__), Path(luts.__file__), here / "extract.py",
                                                here / "insta_seam.json") if p.exists()]
    parts += [str(VERSION), str(facelib.VERSION), "/".join(model.MODEL), audio.MODEL]
    return "|".join(parts)


def part_key(local: Path, folder: str, code: str | None = None) -> str:
    """Same key = the saved part is still right: the index copy (size and time on the NAS), the
    keywords/favorites file beside it, and the code."""
    stamp = local.with_suffix(".stamp")
    parts = [code or code_key(), str(local), folder, stamp.read_text() if stamp.exists() else str(local.stat().st_mtime)]
    try:
        parts.append(str((Path(folder) / store.USER_NAME).stat().st_mtime))
    except OSError:
        parts.append("-")
    return hashlib.sha1("\n".join(parts).encode()).hexdigest()


def build(local: Path, folder: str) -> dict:
    """One folder index -> its part. Vectors stay float16, as stored (exact; float32 when assembled)."""
    db = sqlite3.connect(local)
    try:
        pv, sv = store.get_vectors(db, "picture"), store.get_vectors(db, "sound")
        frames = {}
        for cid, idx, t, labels, sounds in db.execute(
                "SELECT clip_id, idx, t, labels, sounds FROM frames ORDER BY clip_id, idx"):
            frames.setdefault(cid, []).append({"thumb": f"/thumb/{quote(local.stem)}/{cid}/{idx}", "t": t,
                                               "labels": list(json.loads(labels or "{}")),
                                               "sounds": json.loads(sounds or "{}")})
        user = store.read_user(Path(folder))["clips"]
        stills = photo_stems(folder)
        caps = {}
        try:
            for cid, idx, data in db.execute("SELECT clip_id, idx, data FROM captions ORDER BY clip_id, idx"):
                caps.setdefault(cid, []).append({"idx": idx, **json.loads(data)})
        except sqlite3.OperationalError:  # index from before descriptions existed
            pass
        clips, pics, snds, thumb_luts = [], [], [], {}
        for cid, file, duration, dt, camera, lens, gamma in db.execute(
                "SELECT id, file, duration, date, camera, lens, gamma FROM clips ORDER BY file"):
            # Fingerprints from another model can't be compared: that clip needs re-indexing.
            if cid not in frames or pv.get(cid, ("",))[0] != "/".join(model.MODEL) \
                    or sv.get(cid, ("",))[0] != audio.MODEL:
                continue
            if dt and not clip_day(dt):
                dt = None
            clips.append({
                "id": f"{local.stem}:{cid}", "name": file, "path": str(Path(folder) / file),
                "log": luts.for_clip(camera, gamma) == luts.SONY, "lut": luts.for_clip(camera, gamma),
                "frameLut": luts.for_frames(camera, gamma),
                # Insta360: the app plays the small dual-fisheye preview as a look-around view.
                "preview": str(lrv) if file.lower().endswith(".insv")
                and (lrv := insta_preview(Path(folder) / file)) else None,
                # A light copy for playing several at once (DJI .LRF, Insta360 .lrv).
                "light": str(lc) if (lc := light_copy(Path(folder) / file)) else None,
                "lens360": insta_calibration(Path(folder) / file) if file.lower().endswith(".insv") else None,
                "date": dt, "duration": duration,
                "camera": camera, "lens": lens, "frames": frames[cid], "folder": folder,
                "shoot": shoot_folder(folder),
                "captions": caps.get(cid, []),
                "tags": user.get(file, {}).get("tags", []),
                "favorite": bool(user.get(file, {}).get("favorite")),
                # Searches you marked "not accurate" for this clip.
                "not": user.get(file, {}).get("not", []),
                "day": clip_day(dt),
                "live": is_live(file, duration, stills)})
            if clips[-1]["lut"] and clips[-1]["lut"] != luts.SONY:
                thumb_luts[clips[-1]["id"]] = clips[-1]["lut"]
            pics.append(pv[cid][1])
            snds.append(sv[cid][1])
        face_rows, face_emb = facelib.load_folder(db, local, clips)
    finally:
        db.close()
    vectors = np.concatenate(pics) if pics else np.zeros((0, 1152), np.float32)
    # One picture fingerprint per clip (average of its frames), for "similar clips".
    row_clip = np.repeat(np.arange(len(clips)), [len(c["frames"]) for c in clips])
    clip_vecs = np.zeros((len(clips), vectors.shape[1]), np.float32)
    for ci in range(len(clips)):
        v = vectors[row_clip == ci].mean(axis=0)
        clip_vecs[ci] = v / (np.linalg.norm(v) or 1)
    # Apple sound tag -> (rows, confidence), for the tags that occur at all.
    sound_rows, r = {}, 0
    for c in clips:
        for f in c["frames"]:
            for k, v in f.get("sounds", {}).items():
                if k in UNRELIABLE_SOUNDS or v < SOUND_MIN:
                    continue
                sound_rows.setdefault(k, ([], []))
                sound_rows[k][0].append(r)
                sound_rows[k][1].append(v)
            r += 1
    return {"stem": local.stem, "local": local, "folder": folder, "clips": clips, "thumb_luts": thumb_luts,
            "pics": vectors.astype(np.float16),
            "snds": (np.concatenate(snds) if snds else np.zeros((0, 512), np.float32)).astype(np.float16),
            "clip_vecs": clip_vecs,
            "sound_rows": {k: (np.array(i, np.int64), np.array(v, np.float32)) for k, (i, v) in sound_rows.items()},
            "face_rows": face_rows, "face_emb": face_emb}


def _path(stem: str) -> Path:
    return DIR / f"{stem}.pickle"


def read(stem: str):
    """(key, part) saved for this folder, or (None, None)."""
    try:
        with open(_path(stem), "rb") as f:
            return pickle.load(f)
    except Exception:
        return None, None


def save(key: str, part: dict):
    try:
        DIR.mkdir(parents=True, exist_ok=True)
        tmp = _path(part["stem"]).with_suffix(f".{os.getpid()}.tmp")  # two engines may save at once
        with open(tmp, "wb") as f:
            pickle.dump((key, part), f, protocol=pickle.HIGHEST_PROTOCOL)
        tmp.replace(_path(part["stem"]))
    except Exception as e:
        print(f"Video Finder: couldn't save the part for {part['stem']}: {e}", flush=True)


def prune(stems):
    """Drop saved parts of folders no longer in the library, and the old one-file snapshot."""
    keep = {f"{s}.pickle" for s in stems}
    for p in DIR.glob("*.pickle"):
        if p.name not in keep:
            p.unlink(missing_ok=True)
    old = store.CACHE.parent / "library.pickle"  # one file for everything, before parts
    if old.exists():
        old.unlink(missing_ok=True)  # 1.6 GB nothing reads any more


def _each(fn, items):
    """fn over items, 16 at a time: each one is a round trip to the NAS (a file check per folder,
    hundreds of folders), which one after the other kept the engine "Loading your library" for minutes
    while the NAS was busy."""
    from concurrent.futures import ThreadPoolExecutor
    items = list(items)
    with ThreadPoolExecutor(16) as pool:
        return list(pool.map(fn, items))


def part_keys(sources, code=None) -> dict:
    """{local copy: part_key} for every source."""
    code = code or code_key()
    sources = list(sources)
    return dict(zip([l for l, _ in sources], _each(lambda s: part_key(s[0], s[1], code), sources)))


def gather(sources, old=None, busy=False, log=print, skip_unsaved=False):
    """A part for every source, as cheaply as possible. Returns (parts, stale stems).

    Each part comes from the library in memory (`old`, same key), else the saved file, else is
    built from the index and saved. When `busy` (an analysis is writing to the indexes), a saved
    part whose folder changed is used anyway and its stem returned in `stale`, to be refreshed
    once the engine is up. busy=None: find out (only when a folder changed: it reads every lock).
    skip_unsaved (the start): a folder with no saved part at all is left out for now (no part for
    it in the list; the caller drops it from its sources) and comes with the refresh after."""
    code = code_key()
    have = getattr(old, "parts", {}) if old is not None else {}
    parts, stale, built, t0 = [], set(), 0, time.time()
    sources = list(sources)
    keys = part_keys(sources, code)
    for local, folder in sources:
        key = keys[local]
        mem = have.get(local.stem)
        if mem is not None and mem["key"] == key:
            parts.append(old.part_data(local.stem))
            continue
        saved_key, part = read(local.stem)
        # Only data that changed can wait: a part made by other code is rebuilt in any case.
        usable = part is not None and part.get("code") == code
        if usable and saved_key != key and busy is None:
            busy = analysis_running(sources)
            if busy:
                log("Video Finder: an analysis is running: folders it changed load as saved, refreshed later")
        if usable and (saved_key == key or busy):
            if saved_key != key:
                stale.add(local.stem)
            part["key"] = saved_key
            parts.append(part)
            continue
        if skip_unsaved and part is None:
            stale.add(local.stem)
            continue
        part = build(local, folder)
        part["code"] = code
        save(key, part)
        part["key"] = key
        parts.append(part)
        built += 1
    if built:
        log(f"Video Finder: read {built} folder index(es) of {len(sources)} in {time.time() - t0:.1f}s")
    return parts, stale


def sound_name_vecs(names):
    """CLAP text vectors of Apple's sound names; saved, since loading CLAP at every start is slow."""
    key = hashlib.sha1(("\n".join(names) + audio.MODEL).encode()).hexdigest()
    path = DIR / "sound-names.npy"
    try:
        saved = np.load(path, allow_pickle=True).item()
        if saved["key"] == key:
            return saved["vecs"]
    except Exception:
        pass
    vecs = audio.embed_text([f"the sound of {n.replace('_', ' ')}" for n in names])
    try:
        DIR.mkdir(parents=True, exist_ok=True)
        with open(path, "wb") as f:
            np.save(f, np.array({"key": key, "vecs": vecs}, dtype=object), allow_pickle=True)
    except Exception:
        pass
    return vecs


# ---------------------------------------------------------------- analysis running?

def _lock_live(folder) -> bool:
    """A fresh lock file in the folder: some Mac's job is in it (same rule as store.Lock)."""
    try:
        owner, when = (Path(folder) / store.LOCK_NAME).read_text().rsplit(" ", 1)
    except (OSError, ValueError):
        return False
    host, _, pid = owner.rpartition(":")
    if host == socket.gethostname() and pid.isdigit() and not store._alive(int(pid)):
        return False
    try:
        return time.time() - float(when) < store.LOCK_STALE
    except ValueError:
        return False


def out_of_date(lib, sources) -> bool:
    """Does the library in memory miss a folder, hold one gone, or hold one whose index changed?"""
    if [l for l, _ in sources] != [l for l, _ in lib.sources]:
        return True
    keys = part_keys(sources)
    return any(lib.parts.get(local.stem, {}).get("key") != keys[local] for local, _ in sources)


def analysis_running(sources) -> bool:
    """Is an analysis (index, descriptions, screens, faces) writing folder indexes right now, on this
    Mac or another one? The folder locks cover both; this Mac's progress file covers the moment
    between two folders."""
    try:
        p = json.loads((store.CACHE.parent / "progress.json").read_text())
        if p.get("running") and p.get("pid") and store._alive(int(p["pid"])):
            return True
    except (OSError, ValueError, TypeError):
        pass
    return any(_each(lambda s: _lock_live(s[1]), sources))
