"""Pets: find the cats in the photos and tell them apart.

1. scan: photos whose picture or description says "cat" are opened at 1024 px, Apple Vision boxes each
   cat (bin/animal-boxes), and each cat is cut out and turned into a vector (DINOv2, which tells
   one animal's coat from another's better than the search model does). Kept in pets/pets.db.
2. train: you name a few cats (pets/labels.json: {"Name": ["<cat id>", ...], "other": [...]}) and a
   small sorter learns them; every cat then gets a name, or none when it's not sure. "_years":
   {"Name": [first, last]} keeps a name to the years that cat lived with you.
   Results go to pets/pets.json: {"Name": [{"photo": id, "path": ..., "cat": cat id, "p": 0.97}]}.

Usage: python -m vf.pets scan | videos | train | all
"""
import io
import json
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

from . import photos as photolib
from . import store

DIR = store.CACHE.parent / "pets"
DB = DIR / "pets.db"
CROPS = DIR / "crops"
LABELS = DIR / "labels.json"
OUT = DIR / "pets.json"
BOXES = Path(__file__).resolve().parent.parent / "bin" / "animal-boxes"
EMBED = "facebook/dinov2-base"
SIZE = 1024           # px the photo is opened at to find and cut out the cats
CAT_SCORE = 0.06      # SigLIP "a photo of a cat" score above which a photo is opened
CAT_WORDS = re.compile(r"\b(cats?|kittens?|kitty|chats?|chatons?)\b", re.I)
SURE = 0.6            # the sorter's confidence needed to name a cat
VIDEO_SURE = 0.7      # video frames are small and often blurred: a bit more

SCHEMA = """
CREATE TABLE IF NOT EXISTS seen (photo TEXT PRIMARY KEY, path TEXT, date TEXT, burst TEXT);
CREATE TABLE IF NOT EXISTS cats (
  id TEXT PRIMARY KEY, photo TEXT NOT NULL, conf REAL, x REAL, y REAL, w REAL, h REAL, emb BLOB);
"""


def connect():
    DIR.mkdir(parents=True, exist_ok=True)
    CROPS.mkdir(exist_ok=True)
    db = sqlite3.connect(DB)
    db.executescript(SCHEMA)
    return db


# ---- which photos to open ---------------------------------------------------------------------

def candidates():
    """[(photo id, path, date, burst)] for photos the search model or the description calls a cat."""
    from . import model
    q = model.embed_text(["a photo of a cat"])[0].astype(np.float32)
    out = []
    for dbp in sorted(photolib.CACHE.glob("*.db")):
        try:
            folder = Path(str(dbp) + ".folder").read_text().strip()
            c = sqlite3.connect(f"file:{dbp}?mode=ro", uri=True)
            rows = {pid: (f, d) for pid, f, d in c.execute("SELECT id, file, date FROM photos")}
            ids, vecs = [], []
            for pid, data in c.execute("SELECT clip_id, data FROM vectors WHERE kind='picture'"):
                ids.append(pid)
                vecs.append(np.frombuffer(data, np.float16))
            said, burst = set(), {}
            for pid, b, data in c.execute("SELECT photo_id, burst, data FROM captions"):
                burst[pid] = b
                if data and CAT_WORDS.search(data):
                    said.add(b if b is not None else pid)
            c.close()
        except (sqlite3.Error, OSError):
            continue
        hit = set()
        if vecs:
            s = np.stack(vecs).astype(np.float32) @ q
            hit = {ids[i] for i in np.where(s > CAT_SCORE)[0]}
        hit |= {pid for pid in rows if burst.get(pid, pid) in said or pid in said}
        stem = dbp.stem
        for pid in sorted(hit):
            if pid in rows:
                f, d = rows[pid]
                out.append((f"p:{stem}:{pid}", f"{folder}/{f}", d or "", f"{stem}:{burst.get(pid, pid)}"))
    return out


# ---- scan: open, box, cut out, embed ----------------------------------------------------------

_model = None


def embedder():
    global _model
    if _model is None:
        import torch
        from transformers import AutoImageProcessor, AutoModel
        dev = "mps" if torch.backends.mps.is_available() else "cpu"
        _model = (AutoImageProcessor.from_pretrained(EMBED), AutoModel.from_pretrained(EMBED).eval().to(dev), dev)
    return _model


def embed(images):
    import torch
    proc, m, dev = embedder()
    out = []
    with torch.no_grad():
        for k in range(0, len(images), 32):
            o = m(**proc(images=images[k:k + 32], return_tensors="pt").to(dev)).last_hidden_state
            v = torch.cat([o[:, 0], o[:, 1:].mean(1)], 1)
            out.append(torch.nn.functional.normalize(v, dim=1).float().cpu().numpy())
    return np.concatenate(out) if out else np.zeros((0, 1536), np.float32)


def crop(im, a):
    W, H = im.size
    x0, y0, x1, y1 = a["x"] * W, a["y"] * H, (a["x"] + a["w"]) * W, (a["y"] + a["h"]) * H
    px, py = (x1 - x0) * .08, (y1 - y0) * .08
    return im.crop((max(0, x0 - px), max(0, y0 - py), min(W, x1 + px), min(H, y1 + py)))


def scan(limit=None):
    from PIL import Image
    db = connect()
    t0 = time.time()
    todo = [c for c in candidates() if not db.execute("SELECT 1 FROM seen WHERE photo=?", (c[0],)).fetchone()]
    if limit:
        todo = todo[:int(limit)]
    print(f"{len(todo)} photos to open", flush=True)
    tmp = Path(tempfile.mkdtemp(prefix="vf-pets-"))
    done = cats = 0
    for k in range(0, len(todo), 64):
        part = todo[k:k + 64]

        def open_one(c):
            out = tmp / f"{c[0].replace(':', '_')}.jpg"
            r = subprocess.run([str(photolib.TOOL), "--full", str(SIZE), c[1], str(out)], capture_output=True)
            return out if r.returncode == 0 and out.exists() else None

        with ThreadPoolExecutor(8) as ex:
            files = list(ex.map(open_one, part))
        listed = "\n".join(str(f) for f in files if f) + "\n"
        r = subprocess.run([str(BOXES)], input=listed, capture_output=True, text=True)
        boxes = {}
        for line in r.stdout.splitlines():
            try:
                j = json.loads(line)
            except ValueError:
                continue
            boxes[j["file"]] = [a for a in j["animals"] if a["kind"] == "Cat" and a["conf"] > 0.5]
        new, imgs = [], []
        for c, f in zip(part, files):
            if f is None:
                continue
            found = boxes.get(str(f), [])
            if found:
                im = Image.open(f).convert("RGB")
                for n, a in enumerate(found):
                    piece = crop(im, a)
                    if min(piece.size) < 48:
                        continue
                    cid = f"{c[0]}#{n}"
                    small = piece.copy()
                    small.thumbnail((256, 256))
                    small.save(CROPS / f"{cid.replace(':', '_').replace('#', '_')}.jpg", quality=85)
                    new.append((cid, c[0], a))
                    imgs.append(piece)
            f.unlink(missing_ok=True)
        vecs = embed(imgs)
        for (cid, pid, a), v in zip(new, vecs):
            db.execute("INSERT OR REPLACE INTO cats VALUES (?,?,?,?,?,?,?,?)",
                       (cid, pid, a["conf"], a["x"], a["y"], a["w"], a["h"], v.astype(np.float16).tobytes()))
        db.executemany("INSERT OR REPLACE INTO seen VALUES (?,?,?,?)", part)
        db.commit()
        done += len(part)
        cats += len(new)
        el = time.time() - t0
        print(f"  {done}/{len(todo)} photos, {cats} cats, {el:.0f}s ({el / done:.2f} s/photo)", flush=True)
    tmp.rmdir() if not any(tmp.iterdir()) else None


# ---- videos: the frames the analysis kept (vf.store), sorted the same way ----------------------

VSCHEMA = """
CREATE TABLE IF NOT EXISTS vseen (clip TEXT PRIMARY KEY, date TEXT);
CREATE TABLE IF NOT EXISTS vcats (
  id TEXT PRIMARY KEY, clip TEXT NOT NULL, idx INTEGER, conf REAL, x REAL, y REAL, w REAL, h REAL, emb BLOB);
"""
PER_CLIP = 8   # frames looked at per clip, the most cat-like first


def video_candidates():
    """[(clip id, date, [(frame idx, thumb jpeg)])] for clips whose frames or descriptions say cat."""
    from . import model
    q = model.embed_text(["a photo of a cat"])[0].astype(np.float32)
    out = []
    for dbp in sorted(store.CACHE.glob("*.db")):
        try:
            c = sqlite3.connect(f"file:{dbp}?mode=ro", uri=True)
            dates = dict(c.execute("SELECT id, date FROM clips"))
            said = {}
            for cid, idx, data in c.execute("SELECT clip_id, idx, data FROM captions"):
                if data and CAT_WORDS.search(data):
                    said.setdefault(cid, set()).add(idx)
            for cid, data, dim in c.execute("SELECT clip_id, data, dim FROM vectors WHERE kind='picture'"):
                m = np.frombuffer(data, np.float16).reshape(-1, dim).astype(np.float32)
                s = m @ q
                pick = [int(i) for i in np.argsort(-s) if s[i] > CAT_SCORE][:PER_CLIP]
                pick += [i for i in sorted(said.get(cid, ())) if i not in pick][:max(0, PER_CLIP - len(pick))]
                if not pick:
                    continue
                rows = c.execute(f"SELECT idx, thumb FROM frames WHERE clip_id=? AND idx IN ({','.join('?' * len(pick))})",
                                 (cid, *pick)).fetchall()
                if rows:
                    out.append((f"{dbp.stem}:{cid}", dates.get(cid) or "", rows))
            c.close()
        except (sqlite3.Error, OSError, ValueError):
            continue
    return out


def scan_videos():
    from PIL import Image
    db = connect()
    db.executescript(VSCHEMA)
    t0 = time.time()
    todo = [c for c in video_candidates() if not db.execute("SELECT 1 FROM vseen WHERE clip=?", (c[0],)).fetchone()]
    print(f"{len(todo)} clips, {sum(len(c[2]) for c in todo)} frames to look at", flush=True)
    tmp = Path(tempfile.mkdtemp(prefix="vf-pets-v-"))
    done = cats = 0
    for k in range(0, len(todo), 100):
        part = todo[k:k + 100]
        files = {}
        for clip, _, rows in part:
            for idx, thumb in rows:
                if thumb:
                    f = tmp / f"{clip.replace(':', '_')}_{idx}.jpg"
                    f.write_bytes(thumb)
                    files[str(f)] = (clip, idx)
        r = subprocess.run([str(BOXES)], input="\n".join(files) + "\n", capture_output=True, text=True)
        new, imgs = [], []
        for line in r.stdout.splitlines():
            try:
                j = json.loads(line)
            except ValueError:
                continue
            clip, idx = files.get(j["file"], (None, None))
            found = [a for a in j["animals"] if a["kind"] == "Cat" and a["conf"] > 0.5]
            if clip is None or not found:
                continue
            im = Image.open(j["file"]).convert("RGB")
            for n, a in enumerate(found):
                piece = crop(im, a)
                if min(piece.size) < 32:
                    continue
                vid = f"v:{clip}:{idx}#{n}"
                small = piece.copy()
                small.thumbnail((256, 256))
                small.save(CROPS / f"{vid.replace(':', '_').replace('#', '_')}.jpg", quality=85)
                new.append((vid, clip, idx, a))
                imgs.append(piece)
        for f in files:
            Path(f).unlink(missing_ok=True)
        vecs = embed(imgs)
        for (vid, clip, idx, a), v in zip(new, vecs):
            db.execute("INSERT OR REPLACE INTO vcats VALUES (?,?,?,?,?,?,?,?,?)",
                       (vid, clip, idx, a["conf"], a["x"], a["y"], a["w"], a["h"], v.astype(np.float16).tobytes()))
        db.executemany("INSERT OR REPLACE INTO vseen VALUES (?,?)", [(c[0], c[1]) for c in part])
        db.commit()
        done += len(part)
        cats += len(new)
        print(f"  {done}/{len(todo)} clips, {cats} cats, {time.time() - t0:.0f}s", flush=True)
    shutil.rmtree(tmp, ignore_errors=True)


# ---- train and sort ---------------------------------------------------------------------------

def load():
    db = connect()
    rows = db.execute("SELECT c.id, c.photo, s.path, s.date, s.burst, c.emb, c.x, c.y, c.w, c.h "
                      "FROM cats c JOIN seen s ON s.photo=c.photo").fetchall()
    meta = [dict(id=r[0], photo=r[1], path=r[2], date=r[3], burst=r[4], box=[round(x, 4) for x in r[6:10]])
            for r in rows]
    vecs = np.stack([np.frombuffer(r[5], np.float16).astype(np.float32) for r in rows]) if rows else np.zeros((0, 1536))
    return meta, vecs


def fit(meta, vecs, labels):
    """A sorter from {"Name": [cat ids]}; "other" holds cats that are none of yours."""
    from sklearn.linear_model import LogisticRegression
    at = {m["id"]: i for i, m in enumerate(meta)}
    X, y = [], []
    for name, ids in labels.items():
        if name.startswith("_"):
            continue
        for cid in ids:
            if cid in at:
                X.append(vecs[at[cid]])
                y.append(name)
    clf = LogisticRegression(C=2.0, max_iter=2000, class_weight="balanced")
    clf.fit(np.stack(X), y)
    return clf


def sort(meta, vecs, clf):
    """Each cat's name and confidence, nudged by the other cats of its burst (same moment, same cat)."""
    p = clf.predict_proba(vecs)
    by_burst = {}
    for i, m in enumerate(meta):
        by_burst.setdefault(m["burst"], []).append(i)
    smooth = p.copy()
    for ids in by_burst.values():
        if len(ids) > 1:
            smooth[ids] = 0.6 * p[ids] + 0.4 * p[ids].mean(0)
    best = smooth.argmax(1)
    return [(clf.classes_[b], float(smooth[i, b])) for i, b in enumerate(best)]


def train():
    """Names every cat it's sure of; writes pets/pets.json and the library's pets file (vf.petlib)."""
    from . import petlib
    labels = json.loads(LABELS.read_text())
    meta, vecs = load()
    clf = fit(meta, vecs, labels)
    years = labels.get("_years", {})  # {"Name": [first, last or null]}: the years that cat was yours
    out = {n: [] for n in clf.classes_ if n != "other"}
    for m, (name, conf) in zip(meta, sort(meta, vecs, clf)):
        y = int(m["date"][:4]) if m["date"][:4].isdigit() else None
        a, b = (years.get(name) or [None, None])
        if y is not None and ((a and y < a) or (b and y > b)):
            continue
        if name != "other" and conf >= SURE:
            out[name].append({"photo": m["photo"], "k": int(m["id"].rsplit("#", 1)[1]), "box": m["box"],
                              "date": m["date"], "cat": m["id"], "p": round(conf, 3)})
    for v in out.values():
        v.sort(key=lambda r: r["date"], reverse=True)
    OUT.write_text(json.dumps(out, indent=1))
    vids = sort_videos(clf, years)
    if (target := petlib.path()) is not None:
        petlib.save(target, out, vids)
        print("saved to", target)
    print({n: len(v) for n, v in out.items()}, f"of {len(meta)} cats in photos;",
          {n: len(v) for n, v in vids.items()}, "clips")


def sort_videos(clf, years):
    """{"Name": [{"clip": id, "frames": [idx, ...], "p": best}]}: a clip is named for a cat when one of
    its frames is (the frames are what the search shows first)."""
    db = connect()
    db.executescript(VSCHEMA)
    rows = db.execute("SELECT c.id, c.clip, c.idx, s.date, c.emb FROM vcats c JOIN vseen s ON s.clip=c.clip").fetchall()
    if not rows:
        return {}
    vecs = np.stack([np.frombuffer(r[4], np.float16).astype(np.float32) for r in rows])
    meta = [dict(id=r[0], photo=r[1], burst=r[1], date=r[3] or "") for r in rows]  # a clip's frames = one moment
    out = {}
    for r, m, (name, conf) in zip(rows, meta, sort(meta, vecs, clf)):
        y = int(m["date"][:4]) if m["date"][:4].isdigit() else None
        a, b = (years.get(name) or [None, None])
        if name == "other" or conf < VIDEO_SURE or (y is not None and ((a and y < a) or (b and y > b))):
            continue
        hit = out.setdefault(name, {}).setdefault(r[1], {"clip": r[1], "date": m["date"], "frames": set(), "p": 0})
        hit["frames"].add(r[2])
        hit["p"] = max(hit["p"], round(conf, 3))
    return {n: sorted(({**h, "frames": sorted(h["frames"])} for h in v.values()), key=lambda h: h["date"], reverse=True)
            for n, v in out.items()}


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "scan"
    if cmd == "scan":
        scan(sys.argv[2] if len(sys.argv) > 2 else None)
    elif cmd == "videos":
        scan_videos()
    elif cmd == "all":  # the analysis' last step (Analyzer.swift); the folders after it are ignored
        if not LABELS.exists():
            print("pets: no cats named yet (pets/labels.json), nothing to do")
            sys.exit(0)
        scan()
        scan_videos()
        train()
    elif cmd == "train":
        train()
