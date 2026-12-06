"""Faces: find them, judge how usable each one is, and group the same person across the library.

  python -m vf.faces [<folder or library root>...] [--pass 1|2|group|all]   (no folder = every root)

Pass 1 reads the thumbnails already in the index (512 px, no video decoding): SCRFD finds the faces,
ArcFace turns each into a 512-number fingerprint. A face too small, blurry, turned away, or with a
weak fingerprint is marked "needs closer look", and so is a frame Apple's labels call "people" where
no face was found. Pass 2 opens each clip once (the DJI .LRF light copy when there is one), reads
those moments at full size, finds the face again around where it was, and replaces the entry.
"group" clusters the good faces of the whole library into people (vf.people holds the groups).
"all" (the default, what the app's nightly run does) = 1, then 2, then group.

Models: insightface's buffalo_l (SCRFD-10G + ArcFace R50) on onnxruntime with Core ML. Its licence
allows non-commercial use only: fine for the user's own library, not for a product.
On 500 thumbnails (M-series Mac): Core ML 15 ms/frame, CPU 120 ms/frame.
"""
import argparse
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import warnings
from pathlib import Path

import numpy as np

from . import luts, people, run, store
from .extract import light_copy, tools

MODEL = "buffalo_l"
DET_SIZE = (640, 640)
SCHEMA = """
CREATE TABLE IF NOT EXISTS faces (
  clip_id INTEGER NOT NULL, idx INTEGER NOT NULL, n INTEGER NOT NULL, t REAL NOT NULL,
  x REAL, y REAL, w REAL, h REAL,          -- box, 0-1 of the thumbnail frame
  score REAL, kps TEXT, yaw REAL, sharp REAL, norm REAL, px REAL,
  quality TEXT NOT NULL, why TEXT, pass INTEGER NOT NULL, model TEXT NOT NULL, emb BLOB NOT NULL,
  PRIMARY KEY (clip_id, idx, n));
-- Every frame pass 1 looked at; look=1: Apple says people but no face was found (pass 2 rechecks).
CREATE TABLE IF NOT EXISTS face_frames (
  clip_id INTEGER NOT NULL, idx INTEGER NOT NULL, faces INTEGER NOT NULL, people REAL,
  look INTEGER NOT NULL, pass INTEGER NOT NULL, model TEXT NOT NULL, PRIMARY KEY (clip_id, idx));
"""

# "Needs closer look" when any of these holds. Calibrated on the user's footage (README, Faces):
MIN_PX = 50        # face box narrower than this many pixels of the picture it was found in
MIN_SCORE = 0.70   # SCRFD confidence (it keeps faces from 0.5)
MIN_SHARP = 10.0   # variance of the Laplacian of the aligned 112 px face
MAX_YAW = 0.60     # nose offset from the eyes' middle / eye distance: ~0 frontal, >0.5 profile
MIN_NORM = 17.5    # ArcFace fingerprint length: low = the model isn't sure it's a face it knows
# Apple Vision "people" confidence above which a frame with no face is worth a closer look.
PEOPLE = 0.60

_app = None


def load():
    """The detector and the recogniser (downloaded once to ~/.insightface)."""
    global _app
    if _app is None:
        warnings.filterwarnings("ignore")
        import onnxruntime as ort
        from insightface.app import FaceAnalysis
        ort.set_default_logger_severity(3)
        prov = ["CoreMLExecutionProvider", "CPUExecutionProvider"]
        if os.environ.get("VF_FACES_CPU") or "CoreMLExecutionProvider" not in ort.get_available_providers():
            prov = ["CPUExecutionProvider"]
        app = FaceAnalysis(name=MODEL, providers=prov, allowed_modules=["detection", "recognition"])
        app.prepare(ctx_id=0, det_size=DET_SIZE)
        _app = app
    return _app


def connect(path) -> "sqlite3.Connection":
    db = store.connect(path)
    # The engine reads the same local copy (thumbnails, reloads): wait for it instead of failing.
    db.execute("PRAGMA busy_timeout = 120000")
    db.executescript(SCHEMA)
    return db


# ---------------------------------------------------------------- one picture

def yaw_of(kps) -> float:
    """How far the head is turned, from the 5 landmarks (eyes, nose, mouth corners)."""
    le, re, nose = (np.asarray(kps[i], float) for i in range(3))
    d = re - le
    eyes = float(np.linalg.norm(d)) or 1.0
    # Along the eye line, so a head tilted or upside down (gimbal, 360 camera) still reads frontal.
    return float((nose - (le + re) / 2) @ d / eyes ** 2)


def verdict(px, score, sharp, yaw, norm) -> tuple[str, str]:
    why = [w for w, bad in (("small", px < MIN_PX), ("unsure", score < MIN_SCORE), ("blurry", sharp < MIN_SHARP),
                            ("side", abs(yaw) > MAX_YAW), ("weak", norm < MIN_NORM)) if bad]
    return ("low" if why else "good"), ",".join(why)


def analyze(img: np.ndarray, size=None) -> list[dict]:
    """Faces in one BGR picture: box (pixels), score, landmarks, yaw, sharpness, fingerprint."""
    import cv2
    from insightface.utils import face_align
    app = load()
    boxes, kpss = app.det_model.detect(img, input_size=size or DET_SIZE, max_num=0)
    if boxes is None or not len(boxes):
        return []
    rec = app.models["recognition"]
    crops = [face_align.norm_crop(img, landmark=k, image_size=112) for k in kpss]
    # One face at a time: Core ML rebuilds the model for every new batch size (~1 s each time).
    feats = [rec.get_feat([c])[0] for c in crops]
    out = []
    for b, k, crop, f in zip(boxes, kpss, crops, feats):
        gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
        norm = float(np.linalg.norm(f))
        out.append({"box": [float(v) for v in b[:4]], "score": float(b[4]), "kps": k.astype(float).tolist(),
                    "yaw": yaw_of(k), "sharp": float(cv2.Laplacian(gray, cv2.CV_64F).var()),
                    "norm": norm, "emb": (f / (norm or 1)).astype(np.float16)})
    return out


def turned(img, size=None) -> list[dict]:
    """Faces in a picture filmed sideways or upside down (kayak, gimbal, 360 camera): SCRFD only
    finds upright faces, so look at the picture turned, and give boxes in the original picture."""
    H, W = img.shape[:2]
    back = {1: lambda x, y: (W - 1 - y, x), 2: lambda x, y: (W - 1 - x, H - 1 - y), 3: lambda x, y: (y, H - 1 - x)}
    for k in (2, 1, 3):
        found = analyze(np.ascontiguousarray(np.rot90(img, k)), size)
        for f in found:
            x1, y1, x2, y2 = f["box"]
            (ax, ay), (bx, by) = back[k](x1, y1), back[k](x2, y2)
            f["box"] = [min(ax, bx), min(ay, by), max(ax, bx), max(ay, by)]
            f["kps"] = [list(back[k](px, py)) for px, py in f["kps"]]
        if found:
            return found
    return []


def row(cid, idx, n, t, f, W, H, passno):
    """A face as stored: box and landmarks as 0-1 of the picture, so both passes agree."""
    x1, y1, x2, y2 = f["box"]
    px = x2 - x1
    q, why = verdict(px, f["score"], f["sharp"], f["yaw"], f["norm"])
    kps = [round(v, 4) for p in f["kps"] for v in (p[0] / W, p[1] / H)]
    return (cid, idx, n, t, x1 / W, y1 / H, px / W, (y2 - y1) / H, round(f["score"], 3), json.dumps(kps),
            round(f["yaw"], 3), round(f["sharp"], 1), round(f["norm"], 2), round(px, 1), q, why, passno, MODEL,
            f["emb"].tobytes())


INSERT = "INSERT OR REPLACE INTO faces VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"


_tables = {}


def lut_table(name: str) -> np.ndarray:
    """The LUT sampled on a 64-step BGR grid as 8-bit BGR: a lookup per pixel instead of the
    trilinear maths (165 -> 20 ms a thumbnail; plenty for finding faces)."""
    if name not in _tables:
        g = np.arange(64, dtype=np.float32) / 63
        b, gg, r = np.meshgrid(g, g, g, indexing="ij")
        rgb = luts.apply(np.stack([r, gg, b], -1), name)
        _tables[name] = (np.clip(rgb, 0, 1) * 255 + 0.5).astype(np.uint8)[..., ::-1]
    return _tables[name]


def decode_thumb(data: bytes, lut: str | None):
    import cv2
    img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    if img is not None and lut:  # DJI D-Log M thumbnails are stored flat
        q = (img.astype(np.uint16) * 63 + 127) // 255
        img = np.ascontiguousarray(lut_table(lut)[q[..., 0], q[..., 1], q[..., 2]])
    return img


def people_score(labels: str | None) -> float:
    try:
        d = json.loads(labels or "{}")
    except ValueError:
        return 0.0
    return float(max(d.get("people", 0), d.get("adult", 0), d.get("child", 0)))


# ---------------------------------------------------------------- pass 1: thumbnails

def pass1_folder(folder: Path, log=print):
    with store.Lock(folder) as lock:
        local = store.pull(folder)
        if not local:
            return
        db = connect(local)
        done = {cid for (cid,) in db.execute("SELECT DISTINCT clip_id FROM face_frames WHERE model=?", (MODEL,))}
        todo = [(cid, f, cam, g) for cid, f, cam, g in db.execute("SELECT id, file, camera, gamma FROM clips ORDER BY file")
                if cid not in done]
        if not todo:
            db.close()
            return
        log(f"{folder}: {len(todo)} clips to look for faces")
        last_push, t0, nf, nfr = time.time(), time.time(), 0, 0
        try:
            for n, (cid, file, camera, gamma) in enumerate(todo):
                run.check()
                run.progress(running=True, phase="faces", folder=str(folder), done=n, total=len(todo), clip=file)
                lut = luts.for_clip(camera, gamma)
                lut = lut if lut and lut != luts.SONY else None  # Sony's is baked into the thumbnails
                faces, frames = [], []
                for idx, t, thumb, labels in db.execute(
                        "SELECT idx, t, thumb, labels FROM frames WHERE clip_id=? ORDER BY idx", (cid,)).fetchall():
                    img = decode_thumb(thumb, lut) if thumb else None
                    found = analyze(img) if img is not None else []
                    ppl = people_score(labels)
                    if img is not None and not found and ppl >= PEOPLE:
                        found = turned(img)
                    H, W = img.shape[:2] if img is not None else (1, 1)
                    found.sort(key=lambda f: f["box"][0])
                    faces += [row(cid, idx, k, t, f, W, H, 1) for k, f in enumerate(found)]
                    frames.append((cid, idx, len(found), ppl, int(not found and ppl >= PEOPLE), 1, MODEL))
                db.execute("DELETE FROM faces WHERE clip_id=?", (cid,))
                db.executemany(INSERT, faces)
                db.executemany("INSERT OR REPLACE INTO face_frames VALUES (?,?,?,?,?,?,?)", frames)
                db.commit()
                nf, nfr = nf + len(faces), nfr + len(frames)
                if time.time() - last_push > 300:
                    store.push(folder, local)
                    lock.refresh()
                    last_push = time.time()
            dt = time.time() - t0
            log(f"  {nfr} frames, {nf} faces, {dt:.0f}s ({1000 * dt / max(nfr, 1):.0f} ms/frame)")
        finally:
            db.commit()
            db.close()
            store.push(folder, local)


# ---------------------------------------------------------------- pass 2: full-size frames

def frame_filter(camera, gamma, src: Path) -> str:
    """Same colour as the thumbnails: the camera's LUT for log / HLG footage (see vf.extract)."""
    lut = luts.for_frames(camera, gamma)
    if src.suffix.lower() == ".lrf":
        lut = None if lut == luts.SONY else lut
    if lut == luts.SONY:
        return f"scale=iw:ih:in_range=full:out_range=full:in_color_matrix=bt709,format=rgb48le,lut3d='{luts.DIR / lut}'"
    if lut:
        return f"format=rgb48le,lut3d='{luts.DIR / lut}'"
    return "null"


def read_frames(src: Path, times, vf: str, tmp: str) -> dict:
    """Full-size frames at these times, one ffmpeg run per 8 moments (input seeking, then exact)."""
    import cv2
    out = {}
    times = sorted(set(times))
    for s in range(0, len(times), 8):
        run.check()
        chunk = times[s:s + 8]
        cmd = [tools()[0], "-v", "error", "-nostdin", "-y"]
        for t in chunk:
            cmd += ["-ss", f"{t:.3f}", "-i", str(src)]
        for k, t in enumerate(chunk):
            cmd += ["-map", f"{k}:v:0", "-frames:v", "1", "-vf", vf, f"{tmp}/{s + k}.bmp"]
        subprocess.run(cmd, capture_output=True)
        for k, t in enumerate(chunk):
            p = f"{tmp}/{s + k}.bmp"
            if os.path.exists(p):
                img = cv2.imread(p)
                os.unlink(p)
                if img is not None:
                    out[t] = img
    return out


def iou(a, b) -> float:
    ix = max(0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = ix * iy
    return inter / ((a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter or 1)


def recheck_face(img, box):
    """Find the face again around where the thumbnail had it. box: x, y, w, h as 0-1."""
    H, W = img.shape[:2]
    x, y, w, h = box[0] * W, box[1] * H, box[2] * W, box[3] * H
    side = max(w, h) * 3 + 32
    cx, cy = x + w / 2, y + h / 2
    x0, y0 = int(max(0, cx - side / 2)), int(max(0, cy - side / 2))
    x1, y1 = int(min(W, cx + side / 2)), int(min(H, cy + side / 2))
    crop = np.ascontiguousarray(img[y0:y1, x0:x1])
    want = [x - x0, y - y0, x - x0 + w, y - y0 + h]
    found = [f for f in (analyze(crop) or turned(crop)) if iou(f["box"], want) > 0.25]
    if not found:
        return None
    f = max(found, key=lambda f: iou(f["box"], want))
    f["box"] = [f["box"][0] + x0, f["box"][1] + y0, f["box"][2] + x0, f["box"][3] + y0]
    f["kps"] = [[p[0] + x0, p[1] + y0] for p in f["kps"]]
    return f


def pass2_folder(folder: Path, log=print):
    with store.Lock(folder) as lock:
        local = store.pull(folder)
        if not local:
            return
        db = connect(local)
        todo = {}
        for cid, idx, n, t, x, y, w, h in db.execute(
                "SELECT clip_id, idx, n, t, x, y, w, h FROM faces WHERE quality='low' AND pass=1"):
            todo.setdefault(cid, []).append(("face", idx, n, t, (x, y, w, h)))
        for cid, idx, t in db.execute("SELECT f.clip_id, f.idx, fr.t FROM face_frames f JOIN frames fr "
                                      "ON fr.clip_id=f.clip_id AND fr.idx=f.idx WHERE f.look=1 AND f.pass=1"):
            todo.setdefault(cid, []).append(("frame", idx, None, t, None))
        if not todo:
            db.close()
            return
        clips = {cid: (f, cam, g) for cid, f, cam, g in db.execute("SELECT id, file, camera, gamma FROM clips")}
        log(f"{folder}: {sum(map(len, todo.values()))} faces/frames to look at closer in {len(todo)} clips")
        last_push, t0, better, nmom = time.time(), time.time(), 0, 0
        try:
            for k, (cid, items) in enumerate(sorted(todo.items(), key=lambda kv: clips.get(kv[0], ("",))[0])):
                run.check()
                file, camera, gamma = clips.get(cid, (None, None, None))
                run.progress(running=True, phase="faces", folder=str(folder), done=k, total=len(todo), clip=file)
                path = folder / file if file else None
                # Insta360 previews are both lenses side by side: the thumbnails already are the full preview.
                src = None if not path or path.suffix.lower() == ".insv" else (light_copy(path) or path)
                frames = {}
                if src and src.exists():
                    with tempfile.TemporaryDirectory() as tmp:
                        frames = read_frames(src, [it[3] for it in items], frame_filter(camera, gamma, src), tmp)
                if src is not None and not frames:  # NAS gone or unreadable: leave it for the next run
                    log(f"  {file}: couldn't read it, next time")
                    continue
                nmom += len({it[3] for it in items})
                for kind, idx, n, t, box in items:
                    img = frames.get(t)
                    if kind == "face":
                        f = recheck_face(img, box) if img is not None else None
                        if f:
                            H, W = img.shape[:2]
                            r = row(cid, idx, n, t, f, W, H, 2)
                            better += r[14] == "good"
                            db.execute(INSERT, r)
                        else:  # not found again (or no file): keep the thumbnail's face, don't retry
                            db.execute("UPDATE faces SET pass=2 WHERE clip_id=? AND idx=? AND n=?", (cid, idx, n))
                    else:
                        found = []
                        if img is not None:
                            H, W = img.shape[:2]
                            size = (1280, 1280) if W > 1400 else None
                            found = sorted(analyze(img, size) or turned(img, size), key=lambda f: f["box"][0])
                            db.executemany(INSERT, [row(cid, idx, j, t, f, W, H, 2) for j, f in enumerate(found)])
                            better += sum(1 for f in found if verdict(f["box"][2] - f["box"][0], f["score"], f["sharp"],
                                                                      f["yaw"], f["norm"])[0] == "good")
                        db.execute("UPDATE face_frames SET pass=2, faces=? WHERE clip_id=? AND idx=?", (len(found), cid, idx))
                db.commit()
                if time.time() - last_push > 300:
                    store.push(folder, local)
                    lock.refresh()
                    last_push = time.time()
            dt = time.time() - t0
            log(f"  {nmom} moments read, {better} faces now good, {dt:.0f}s ({dt / max(nmom, 1):.2f} s/moment)")
        finally:
            db.commit()
            db.close()
            store.push(folder, local)


# ---------------------------------------------------------------- grouping, whole library

# Faces of one clip this close are the same person seen again: averaged before clustering.
SAME_CLIP = 0.60
# Agglomerative (average linkage, cosine) cut: groups merge while closer than this distance.
CUT = 0.55
MIN_FACES, MIN_CLIPS = 4, 2   # a new group needs at least this many faces, from this many clips
MAX_CENTROIDS = 8


def all_faces(roots, base: Path):
    """Every face of every indexed folder under the roots (local copies of the indexes)."""
    keys, embs, good, clipk = [], [], [], []
    for local, dirpath in sorted(store.pull_all(store.indexed_folders(roots)).items(), key=lambda kv: kv[1]):
        db = connect(local)
        rel = os.path.relpath(dirpath, base)
        files_ = dict(db.execute("SELECT id, file FROM clips"))
        for cid, idx, n, q, e in db.execute("SELECT clip_id, idx, n, quality, emb FROM faces WHERE model=?", (MODEL,)):
            if cid not in files_:
                continue
            keys.append(people.face_key(rel, files_[cid], idx, n))
            embs.append(np.frombuffer(e, np.float16))
            good.append(q == "good")
            clipk.append(f"{rel}|{files_[cid]}")
        db.close()
    # Photos (vf.photolook): a photo shoot counts as one clip, so a crowd of strangers in one
    # race's photos doesn't make groups; people already known pick up their photos anyway.
    from . import photos
    for marker in photos.CACHE.glob("*.db.folder"):
        folder = marker.read_text().strip()
        if not any(folder == r or folder.startswith(r.rstrip("/") + "/") for r in map(str, roots)):
            continue
        # The local copy as it is: the engine and vf.photolook keep it fresh, and copying every
        # photo index from the NAS (thumbnails and all) for each grouping took minutes.
        local = marker.with_suffix("")
        if not local.exists():
            continue
        db = sqlite3.connect(f"file:{local}?mode=ro", uri=True)
        try:
            files_ = dict(db.execute("SELECT id, file FROM photos"))
            rows = db.execute("SELECT clip_id, n, quality, emb FROM faces WHERE model=?", (MODEL,)).fetchall()
        except sqlite3.Error:
            rows = []
        db.close()
        rel = os.path.relpath(folder, base)
        for pid, n, q, e in rows:
            if pid in files_:
                keys.append(people.face_key(rel, files_[pid], 0, n))
                embs.append(np.frombuffer(e, np.float16))
                good.append(q == "good")
                clipk.append(f"{rel}|photos")
    E = np.stack(embs).astype(np.float32) if embs else np.zeros((0, 512), np.float32)
    E /= np.linalg.norm(E, axis=1, keepdims=True).clip(1e-6)
    return keys, E, np.array(good, bool), clipk


def tracklets(E, clipk, idxs):
    """Within each clip, faces this alike are one appearance: (mean vector, member indices)."""
    by = {}
    for i in idxs:
        by.setdefault(clipk[i], []).append(i)
    out = []
    for members in by.values():
        groups = []  # [sum vector, [indices]]
        for i in members:
            best, bs = None, SAME_CLIP
            for g in groups:
                s = float(E[i] @ (g[0] / np.linalg.norm(g[0])))
                if s > bs:
                    best, bs = g, s
            if best is None:
                groups.append([E[i].copy(), [i]])
            else:
                best[0] += E[i]
                best[1].append(i)
        out += [(g[0] / np.linalg.norm(g[0]), g[1]) for g in groups]
    return out


def sub_centroids(vecs: np.ndarray, weights) -> list:
    """A few centroids covering a group (a child grows up, glasses on / off)."""
    k = int(min(MAX_CENTROIDS, max(1, np.ceil(sum(weights) / 60)), len(vecs)))
    if k == 1:
        c = (vecs * np.asarray(weights)[:, None]).sum(0)
        return [c / np.linalg.norm(c)]
    from sklearn.cluster import KMeans
    km = KMeans(k, n_init=3, random_state=0).fit(vecs, sample_weight=weights)
    cs = km.cluster_centers_
    return list(cs / np.linalg.norm(cs, axis=1, keepdims=True))


def group(roots, log=print) -> dict:
    """Update the library's people file: good faces join existing groups, the rest are clustered
    into new groups. Ids and names of existing groups never change."""
    from sklearn.cluster import AgglomerativeClustering
    from sklearn.neighbors import kneighbors_graph
    base = people.library_root(roots)
    path = base / people.FILE_NAME
    data = people.load(path)
    t0 = time.time()
    # Nothing changed since the last grouping (no index rewritten, no one edited the people file):
    # skip reading every face of the library (~70 s over the network).
    token = store.change_token(base)
    if token is None:
        store.mark_changed(base)
        token = store.change_token(base)
    if (token and data.get("grouped_change") == token
            and set(map(str, roots)) <= set(data.get("roots", []))
            and data.get("updated", 0) - data.get("grouped_at", 0) < 5):
        log(f"grouping: no index changed since the last grouping, skipped")
        return data
    log(f"reading the face lists of {len(roots)} roots", flush=True)
    keys, E, good, clipk = all_faces(roots, base)
    log(f"grouping {len(keys)} faces ({int(good.sum())} good) from {len(roots)} roots -> {path}")
    who = people.assign(E, good, data, keys)
    # Refresh existing centroids from the good faces they now hold (follows people as they age).
    members = {}
    for i, p in enumerate(who):
        if p is not None and good[i]:
            members.setdefault(p, []).append(i)
    for pid, idxs in members.items():
        if pid in data["people"] and len(idxs) >= 3:
            tr = tracklets(E, clipk, idxs)
            data["people"][pid]["centroids"] = [people.pack(c) for c in
                                                sub_centroids(np.stack([v for v, _ in tr]), [len(m) for _, m in tr])]
    # New groups from the good faces no group took.
    rest = [i for i in range(len(keys)) if good[i] and who[i] is None]
    tr = tracklets(E, clipk, rest)
    log(f"  {len(rest)} good faces in no group -> {len(tr)} appearances to cluster")
    new = 0
    if len(tr) >= 2:
        V = np.stack([v for v, _ in tr])
        conn = kneighbors_graph(V, min(15, len(V) - 1), metric="cosine", include_self=False)
        lab = AgglomerativeClustering(n_clusters=None, distance_threshold=CUT, metric="cosine", linkage="average",
                                      connectivity=conn).fit_predict(V)
        for c in np.unique(lab):
            sel = np.where(lab == c)[0]
            idxs = [i for s in sel for i in tr[s][1]]
            if len(idxs) < MIN_FACES or len({clipk[i] for i in idxs}) < MIN_CLIPS:
                continue
            pid = str(data["next"])
            data["next"] += 1
            data["people"][pid] = {"centroids": [people.pack(c) for c in
                                                 sub_centroids(V[sel], [len(tr[s][1]) for s in sel])],
                                   "created": time.time()}
            new += 1
    # Counts for the file's readers (the engine recounts with its own assignment).
    who = people.assign(E, good, data, keys)
    for pid, p in data["people"].items():
        p.pop("faces", None), p.pop("clips", None)
    for pid in set(who) - {None}:
        sel = [i for i, p in enumerate(who) if p == pid]
        data["people"][pid]["faces"] = len(sel)
        data["people"][pid]["clips"] = len({clipk[i] for i in sel})
    data["roots"] = sorted(set(data.get("roots", [])) | {str(r) for r in roots})
    data["grouped_change"], data["grouped_at"] = token, time.time()
    people.save(path, data)
    grouped = sum(p is not None for p in who)
    alive = [p for p in data["people"] if p not in data["merged"]]
    log(f"  {new} new groups, {len(alive)} in all; {grouped} of {len(keys)} faces in a group, {time.time() - t0:.0f}s")
    return data


# ---------------------------------------------------------------- CLI

def folders(roots):
    return [Path(f) for f in store.indexed_folders(roots)]


def main(argv):
    ap = argparse.ArgumentParser(prog="vf.faces")
    ap.add_argument("roots", nargs="*")
    ap.add_argument("--pass", dest="which", default="all", choices=["1", "2", "group", "all"])
    a = ap.parse_args(argv)
    saved = json.loads((store.CACHE.parent / "roots.json").read_text())
    roots = a.roots or saved
    run.install()
    try:
        for step, fn in (("1", pass1_folder), ("2", pass2_folder)):
            if a.which not in (step, "all"):
                continue
            for folder in folders(roots):
                run.check()
                try:
                    fn(folder)
                except RuntimeError as e:  # locked by another Mac / job
                    print(f"skip: {e}", flush=True)
                except run.Stopped:
                    raise
                except Exception as e:  # this folder next time; go on with the others
                    print(f"skip: {folder}: {type(e).__name__}: {e}", flush=True)
        if a.which in ("group", "all"):
            run.check()
            # People are library-wide: group over every saved root, not only the ones just analysed.
            group(sorted(set(saved) | set(roots)))
    except run.Stopped:
        print("paused: the next run continues from here")
        run.finished(phase="faces", paused=True)
        return
    run.finished(phase="faces", paused=False)


if __name__ == "__main__":
    sys.stdout.reconfigure(line_buffering=True)
    main(sys.argv[1:])
