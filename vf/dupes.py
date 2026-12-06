"""Duplicates: the same video saved more than once (copied twice, or re-uploaded to Google Photos
and compressed under another name). Not similar scenes, and not a colour-graded version of a log
clip: those stay.

  python -m vf.dupes [<root>...]     (writes duplicates.json next to the cache; roots are ignored)

1. Candidates from the folder indexes alone (no video read): same length, every picture of one
   has a near-identical picture in the other, and the sound matches.
2. Each candidate pair is checked on the files: byte-identical (same size + same start and end),
   or the same pixels at three moments (small differences = compression; a grade shifts colours).
3. Each group gets its best copy (resolution, then bitrate, then the original over an upload),
   or none when they're identical.

Verdicts are remembered per (file, size) pair, so later runs only check new clips.
"""
import glob
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

from . import luts, run, store
from .extract import tools

SUPPORT = store.CACHE.parent
OUT = SUPPORT / "duplicates.json"
CHECKED = SUPPORT / "duplicates-checked.json"   # pair verdicts from the file check
DECISIONS = SUPPORT / "duplicates-decisions.json"  # groups you said aren't duplicates

PICTURE_MIN = 0.97   # mean best-match similarity of the pictures, both ways
SOUND_MIN = 0.95
PIXEL_MAX = 7.0      # mean difference (0-255) at 64x64 between the same moments of two files
STRUCTURE_MIN = 0.9  # same shapes whatever the colours (see structure)
SIDE = 64


def _norm(m):
    m = np.asarray(m, np.float32)
    return m / (np.linalg.norm(m, axis=1, keepdims=True) + 1e-9)


def load_clips():
    """Every indexed clip with its fingerprints, from this Mac's copies of the folder indexes."""
    clips = []
    for f in glob.glob(str(store.CACHE / "*.db")):
        marker = Path(f + ".folder")
        if not marker.exists():
            continue
        folder = marker.read_text().strip()
        try:
            db = sqlite3.connect(f"file:{f}?mode=ro", uri=True)
            pv, sv = store.get_vectors(db, "picture"), store.get_vectors(db, "sound")
            mids = {}
            for cid, idx in db.execute("SELECT clip_id, idx FROM frames ORDER BY clip_id, idx"):
                mids.setdefault(cid, []).append(idx)
            rows = db.execute("SELECT id, file, size, duration, date, camera, gamma, info FROM clips").fetchall()
        except sqlite3.Error:
            continue
        for cid, file, size, dur, date, camera, gamma, info in rows:
            path = f"{folder}/{file}"
            if cid not in pv or not dur or dur < 1 or store.is_proxy(path):
                continue
            try:
                w = json.loads(info or "{}")
            except ValueError:
                w = {}
            idxs = mids.get(cid) or [0]
            clips.append({"path": path, "folder": folder, "name": file, "size": size or 0,
                          "duration": dur, "date": date, "camera": camera,
                          "log": luts.for_clip(camera, gamma) is not None,
                          "width": w.get("width"), "height": w.get("height"),
                          "thumb": f"/thumb/{Path(f).stem}/{cid}/{idxs[len(idxs) // 2]}",
                          "P": _norm(pv[cid][1]), "S": _norm(sv[cid][1]) if cid in sv else None})
    return clips


def candidates(clips, log=print):
    """Pairs that look and sound the same all the way through, from the fingerprints."""
    clips.sort(key=lambda c: c["duration"])
    durs = np.array([c["duration"] for c in clips])
    means = _norm(np.stack([c["P"].mean(0) for c in clips]))
    out = []
    for i, a in enumerate(clips):
        hi = np.searchsorted(durs, a["duration"] + max(0.6, a["duration"] * 0.01), side="right")
        if hi <= i + 1:
            continue
        # A cheap first look (one number per clip), then frame by frame for the close ones.
        close = i + 1 + np.nonzero(means[i + 1:hi] @ means[i] > 0.95)[0]
        for j in close:
            b = clips[j]
            sim = a["P"] @ b["P"].T
            pic = min(sim.max(1).mean(), sim.max(0).mean())
            if pic < PICTURE_MIN:
                continue
            if a["S"] is not None and b["S"] is not None:
                ss = a["S"] @ b["S"].T
                if min(ss.max(1).mean(), ss.max(0).mean()) < SOUND_MIN:
                    continue
            out.append((a, b))
    log(f"{len(clips)} clips, {len(out)} pairs look the same")
    return out


def _ends_hash(path, size, chunk=4 << 20):
    h = hashlib.sha1(str(size).encode())
    with open(path, "rb") as f:
        h.update(f.read(chunk))
        if size > chunk:
            f.seek(max(chunk, size - chunk))
            h.update(f.read(chunk))
    return h.hexdigest()


def _frames(path, times):
    """Small RGB frames at these times (None for a moment that couldn't be read)."""
    out = []
    for t in times:
        r = subprocess.run([tools()[0], "-v", "error", "-ss", f"{t:.3f}", "-i", path, "-frames:v", "1",
                            "-vf", f"scale={SIDE}:{SIDE}:flags=area", "-pix_fmt", "rgb24", "-f", "rawvideo", "-"],
                           capture_output=True, timeout=120)
        out.append(np.frombuffer(r.stdout, np.uint8).astype(np.float32)
                   if len(r.stdout) == SIDE * SIDE * 3 else None)
    return out


def probe(path):
    """Codec and bitrate of a file (for picking the better copy)."""
    r = subprocess.run([tools()[1], "-v", "error", "-select_streams", "v:0", "-show_entries",
                        "stream=codec_name,width,height,bit_rate:format=bit_rate", "-of", "json", path],
                       capture_output=True, text=True, timeout=60)
    try:
        d = json.loads(r.stdout)
    except ValueError:
        return {}
    s = (d.get("streams") or [{}])[0]
    rate = s.get("bit_rate") or d.get("format", {}).get("bit_rate")
    return {"codec": s.get("codec_name"), "width": s.get("width"), "height": s.get("height"),
            "bitrate": int(rate) if rate else None}


def _gray(x):
    return x.reshape(SIDE, SIDE, 3).mean(2)


def _centre(g, scale):
    if scale == 1:
        return g
    from PIL import Image
    n = int(round(SIDE * scale))
    o = (SIDE - n) // 2
    return np.asarray(Image.fromarray(g[o:o + n, o:o + n].astype(np.float32)).resize((SIDE, SIDE), Image.BILINEAR))


def _corr(a, b):
    a, b = a - a.mean(), b - b.mean()
    return float((a * b).sum() / (np.sqrt((a * a).sum() * (b * b).sum()) + 1e-9))


def structure(x, y):
    """How alike the shapes are, whatever the colours, allowing a slight crop (Google Photos
    stabilises Live Photos): 1 = same picture. Different takes of a scene score 0.3-0.6."""
    gx, gy = _gray(x), _gray(y)
    return max(max(_corr(_centre(gx, s), gy), _corr(gx, _centre(gy, s))) for s in (1, 0.96, 0.93, 0.9))


def probe_duration(path):
    r = subprocess.run([tools()[1], "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
                       capture_output=True, text=True, timeout=60)
    try:
        return float(r.stdout.strip())
    except ValueError:
        return None


def check(a, b):
    """identical: the same bytes. same: the same picture re-encoded (compressed, resized).
    recoloured: the same shots in other colours (a grade, an HDR -> SDR upload, a slight crop).
    different: another take, or an edit."""
    if not (os.path.exists(a["path"]) and os.path.exists(b["path"])):
        return {"verdict": "missing"}
    if a["size"] == b["size"] and _ends_hash(a["path"], a["size"]) == _ends_hash(b["path"], b["size"]):
        return {"verdict": "identical", "diff": 0.0}
    d = min(a["duration"], b["duration"])
    times = [d * 0.2, d * 0.5, d * 0.8]
    pairs = [(x, y) for x, y in zip(_frames(a["path"], times), _frames(b["path"], times))
             if x is not None and y is not None]
    if not pairs:
        return {"verdict": "unreadable"}
    diff = max(float(np.abs(x - y).mean()) for x, y in pairs)
    shape = min(structure(x, y) for x, y in pairs)
    verdict = "same" if diff <= PIXEL_MAX else "recoloured" if shape >= STRUCTURE_MIN else "different"
    return {"verdict": verdict, "diff": round(diff, 2), "structure": round(shape, 3)}


def pair_key(a, b):
    return "|".join(sorted([f"{a['path']}#{a['size']}", f"{b['path']}#{b['size']}"]))


def group_id(paths):
    return hashlib.sha1("\n".join(sorted(paths)).encode()).hexdigest()[:16]


def _read(path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def _write(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data))
    os.replace(tmp, path)


def best_copy(copies, identical):
    """The one to keep: most pixels, then highest bitrate, then not a Google Photos upload."""
    if identical:
        return None
    def score(c):
        return ((c.get("width") or 0) * (c.get("height") or 0), c.get("bitrate") or c["size"] / c["duration"],
                "google-photos" not in c["path"].lower(), bool(c.get("camera")))
    ranked = sorted(copies, key=score, reverse=True)
    return ranked[0]["path"] if score(ranked[0]) != score(ranked[1]) else None


def find(log=lambda m: print(m, flush=True)):
    t0 = time.time()
    clips = load_clips()
    pairs = candidates(clips, log)
    checked = _read(CHECKED, {})
    todo = [(a, b) for a, b in pairs if pair_key(a, b) not in checked]
    log(f"{len(pairs) - len(todo)} pairs checked before, {len(todo)} to check on the files")
    done = 0
    with ThreadPoolExecutor(4) as pool:  # the NAS answers several reads at once
        for (a, b), v in zip(todo, pool.map(lambda p: check(*p), todo)):
            checked[pair_key(a, b)] = v
            done += 1
            if done % 25 == 0 or done == len(todo):
                run.progress(running=True, phase="duplicates", folder="", done=done, total=len(todo),
                             clip=b["name"])
                log(f"Checking the files: {done} of {len(todo)} pairs")
                _write(CHECKED, checked)
            if run.STOP.is_set():
                _write(CHECKED, checked)
                return None
    # Confirmed pairs -> groups (A = B = C).
    parent = {}
    def root(x):
        while parent.get(x, x) != x:
            x = parent[x]
        return x
    by_path = {}
    kinds = {}
    for a, b in pairs:
        v = checked.get(pair_key(a, b), {}).get("verdict")
        # Recoloured log footage = your grade of it: both stay. Otherwise it's an upload's colours.
        if v not in ("identical", "same", "recoloured") or (v == "recoloured" and (a["log"] or b["log"])):
            continue
        by_path[a["path"]], by_path[b["path"]] = a, b
        parent[root(a["path"])] = root(b["path"])
        kinds.setdefault(frozenset((a["path"], b["path"])), v)
    members = {}
    for p in by_path:
        members.setdefault(root(p), []).append(p)
    probes = {}
    log("Reading each copy's quality…")
    need = sorted({p for ps in members.values() for p in ps})
    with ThreadPoolExecutor(4) as pool:
        for p, info in zip(need, pool.map(probe, need)):
            probes[p] = info
    groups = []
    for ps in members.values():
        copies = []
        for p in sorted(ps):
            c = by_path[p]
            info = probes.get(p, {})
            copies.append({k: c[k] for k in ("path", "folder", "name", "size", "duration", "date", "camera", "thumb")}
                          | {"width": info.get("width") or c["width"], "height": info.get("height") or c["height"],
                             "codec": info.get("codec"), "bitrate": info.get("bitrate")})
        mine = [v for k, v in kinds.items() if k <= set(ps)]
        identical = all(v == "identical" for v in mine)
        groups.append({"id": group_id(ps), "identical": identical, "recoloured": "recoloured" in mine,
                       "best": best_copy(copies, identical), "copies": copies})
    groups.sort(key=lambda g: (g["copies"][0]["folder"], g["copies"][0]["name"]))
    _write(OUT, {"updated": time.time(), "groups": groups})
    log(f"{len(groups)} groups of duplicates ({sum(len(g['copies']) - 1 for g in groups)} extra copies), "
        f"{time.time() - t0:.0f}s")
    return groups


SURE_DIFF = 1.0  # the same pixels at every moment checked (a re-save, not a re-encode)
YEAR = re.compile(r"^(19|20)\d\d$")


def year_roots():
    from . import trash
    return [r for r in trash._roots() if YEAR.match(r.name)]


def suggest(g, years, prefer="year"):
    """The copy to keep. prefer="year": the one inside a year folder (2025/…) rather than iCloud,
    Google Photos or a phone backup, when it's as sharp as the best; "quality": the best copy."""
    copies = g["copies"]
    px = lambda c: (c.get("width") or 0) * (c.get("height") or 0)
    rate = lambda c: c.get("bitrate") or c["size"] / max(c["duration"], 0.1)
    plain = lambda c: (" (" not in c["name"], -len(c["path"]))  # IMG_1.MOV over IMG_1 (1).MOV
    top = max(px(c) for c in copies)
    pool = copies if g["identical"] else [c for c in copies if px(c) >= 0.99 * top]
    if prefer == "year":
        mine = [c for c in pool if c["inYear"]]
        if mine:
            return max(mine, key=lambda c: (rate(c), plain(c)))["path"]
    if g.get("best") and any(c["path"] == g["best"] for c in copies):
        return g["best"]
    return max(pool, key=lambda c: (rate(c), c["inYear"], plain(c)))["path"]


def shown_folder(folder, roots):
    """The folder from the library down ("2012/2012-01-01", "iCloud"), not the whole NAS path."""
    for r in roots:
        if Path(folder).is_relative_to(r):
            return str(Path(folder).relative_to(r.parent))
    return folder


def listing(prefer="year"):
    """What the Duplicates window shows: groups not dismissed, with copies still on disk, the
    sure ones marked, and the copy to keep picked."""
    data = _read(OUT, {"groups": []})
    nots = set(_read(DECISIONS, {}).get("not", []))
    checked = _read(CHECKED, {})
    from . import trash
    gone = trash.binned_paths()
    years = year_roots()
    roots = trash._roots()
    out = []
    for g in data["groups"]:
        if g["id"] in nots:
            continue
        copies = [{**c, "inYear": any(Path(c["path"]).is_relative_to(r) for r in years),
                   "where": shown_folder(c["folder"], roots)}
                  for c in g["copies"] if c["path"] not in gone and os.path.exists(c["path"])]  # moved or deleted since
        if len(copies) < 2:
            continue
        verdicts = [checked.get(pair_key(a, b), {}) for i, a in enumerate(copies) for b in copies[i + 1:]]
        known = [v for v in verdicts if v.get("verdict") in ("identical", "same")]
        sure = bool(known) and all(v.get("diff", 99) <= SURE_DIFF for v in known) and not g.get("recoloured")
        h = {**g, "copies": copies, "sure": sure,
             "best": g["best"] if any(c["path"] == g["best"] for c in copies) else None}
        h["keep"] = suggest(h, years, prefer)
        out.append(h)
    return {"updated": data.get("updated"), "groups": out}


def keep_all(keeps, prefer="year"):
    """keeps: {group id: path of the copy to keep}. Each of those groups keeps that copy; its
    other copies go to the Bin."""
    from . import trash
    moves, why = [], {}
    for g in listing(prefer)["groups"]:
        k = keeps.get(g["id"])
        if k and any(c["path"] == k for c in g["copies"]):
            others = [c["path"] for c in g["copies"] if c["path"] != k]
            moves += others
            why.update({p: f"duplicate of {k}" for p in others})
    return trash.move_many(moves, why=why)


def not_duplicate(gid):
    d = _read(DECISIONS, {})
    d["not"] = sorted(set(d.get("not", [])) | {gid})
    _write(DECISIONS, d)


def main(argv):
    run.install()
    done = find()
    run.finished(phase="duplicates", paused=done is None)


if __name__ == "__main__":
    main(sys.argv[1:])
