"""What's in the photos: search vectors, faces and descriptions, saved in each folder's photo index.

  python -m vf.photolook [<folder or library root>...] [--pass look|describe]

look      Reads each photo once at ~1500 px (the photo-thumbs helper: RAW files give their
          embedded preview), then SigLIP (picture search, as for video frames) and faces (the same
          detector and fingerprints as videos, so photos join the same people). ~0.15 s a photo.
describe  Qwen3-VL keywords, as for videos, but one photo per burst: photos taken seconds apart
          that look alike share one description. ~3 s a description, so the nightly run does it
          last, newest folders first.

Only folders vf.photos has read (their local copies in photo-cache) are visited: no NAS walk.
"""
import argparse
import base64
import io
import json
import os
import queue
import threading
import time
from datetime import datetime
from pathlib import Path

import numpy as np
from PIL import Image

from . import faces, model, photos, run, store

LOOK_VERSION = "/".join(model.MODEL) + "+" + faces.MODEL
LOOK_SIZE = 1024       # short side of the copy read for search and faces (long side ~1536)
DESCRIBE_SIZE = 512    # short side for Qwen (long side ~768, as video pictures)
BATCH = 32
PUSH_EVERY = 300
BURST_GAP = 90         # seconds between two photos of one burst
BURST_LOOK = 0.85      # and they look at least this much alike (SigLIP, cosine)

SCHEMA = store.SCHEMA[store.SCHEMA.index("CREATE TABLE IF NOT EXISTS vectors"):] + faces.SCHEMA + """
CREATE TABLE IF NOT EXISTS looked (photo_id INTEGER PRIMARY KEY, version TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS captions (
  photo_id INTEGER PRIMARY KEY, version TEXT NOT NULL, burst INTEGER, data TEXT);
"""


def connect(path):
    db = photos.connect(path)
    db.execute("PRAGMA busy_timeout = 120000")  # the engine may be reading the same copy
    db.executescript(SCHEMA)
    return db


def forget_gone(db):
    """A photo re-read or deleted gets a new row id (or none): drop what was saved for the old one."""
    for t, col in (("vectors", "clip_id"), ("faces", "clip_id"), ("face_frames", "clip_id"),
                   ("looked", "photo_id"), ("captions", "photo_id")):
        db.execute(f"DELETE FROM {t} WHERE {col} NOT IN (SELECT id FROM photos)")


def folders(roots):
    """Folders with a photo index under the roots, newest first (year folders sort that way)."""
    out = []
    for marker in photos.CACHE.glob("*.db.folder"):
        f = marker.read_text().strip()
        if any(f == r or f.startswith(r.rstrip("/") + "/") for r in roots):
            out.append(Path(f))
    return sorted(set(out), key=str, reverse=True)


def read_copies(paths, size):
    """{file name: (PIL picture or None)} at `size` on the short side, upright."""
    got = photos.read_batch_sized(paths, size)
    out = {}
    for name, d in got.items():
        try:
            out[name] = Image.open(io.BytesIO(base64.b64decode(d["thumb"]))).convert("RGB") if d.get("thumb") else None
        except Exception:
            out[name] = None
    return out


def prefetched(batches, folder, size):
    """Reads the next batch from the NAS while the current one is analysed."""
    q = queue.Queue(maxsize=2)

    def work():
        for b in batches:
            q.put((b, read_copies([folder / f for _, f in b], size)))
        q.put(None)
    threading.Thread(target=work, daemon=True).start()
    while (item := q.get()) is not None:
        yield item


# ---------------------------------------------------------------- look: search vectors + faces

def look_folder(folder: Path, log=print):
    with photos.Lock(folder) as lock:
        local = photos.pull(folder)
        if not local:
            return
        db = connect(local)
        forget_gone(db)
        done = {i for (i,) in db.execute("SELECT photo_id FROM looked WHERE version=?", (LOOK_VERSION,))}
        todo = [(i, f) for i, f in db.execute("SELECT id, file FROM photos ORDER BY file") if i not in done]
        if not todo:
            db.commit()
            db.close()
            return
        log(f"{folder}: {len(todo)} photos to look at")
        batches = [todo[n:n + BATCH] for n in range(0, len(todo), BATCH)]
        last_push, t0, n = time.time(), time.time(), 0
        try:
            for batch, pics in prefetched(batches, folder, LOOK_SIZE):
                run.check()
                run.progress(running=True, phase="look", folder=str(folder), done=n, total=len(todo), clip=batch[0][1])
                ok = [(i, f, pics[f]) for i, f in batch if pics.get(f) is not None]
                vecs = model.embed_pil([p for _, _, p in ok]) if ok else []
                for (i, f, pic), v in zip(ok, vecs):
                    store.put_vectors(db, i, "picture", "/".join(model.MODEL), v[None])
                    img = np.asarray(pic)[:, :, ::-1].copy()  # BGR, as the detector wants
                    H, W = img.shape[:2]
                    db.execute("DELETE FROM faces WHERE clip_id=?", (i,))
                    found = faces.analyze(img)
                    db.executemany(faces.INSERT, [faces.row(i, 0, k, 0.0, fc, W, H, 2) for k, fc in enumerate(found)])
                    db.execute("INSERT OR REPLACE INTO face_frames VALUES (?,?,?,?,?,?,?)",
                               (i, 0, len(found), None, 0, 2, faces.MODEL))
                for i, f in batch:  # unreadable ones too: not tried again every night
                    db.execute("INSERT OR REPLACE INTO looked VALUES (?,?)", (i, LOOK_VERSION))
                    if pics.get(f) is None:
                        log(f"  {f}: not read")
                db.commit()
                n += len(batch)
                if time.time() - last_push > PUSH_EVERY:
                    photos.push(folder, local)
                    lock.refresh()
                    last_push = time.time()
            log(f"  {len(todo)} in {time.time() - t0:.0f}s")
        finally:
            db.commit()
            db.close()
            photos.push(folder, local)


# ---------------------------------------------------------------- describe: one per burst

PROMPT = ("One photo, for a search index: the shot type, then up to 6 things people or animals in it DO, as "
          "short verb phrases (e.g. \"ride bike\", \"hold coffee\", \"jump in lake\"; none if nobody does "
          "anything), then up to 10 keywords for everything else (objects, place, weather, clothing, light, "
          "occasion). JSON only: "
          '{"shot": "wide/medium/close-up/selfie/portrait/group/landscape/food/document", "actions": [...], '
          '"keywords": [...]}')


def when(d):
    try:
        return datetime.fromisoformat(d).timestamp() if d else None
    except ValueError:
        return None


def bursts(rows, vecs):
    """rows = [(id, file, date)] in shooting order -> [[ids]]: neighbours taken seconds apart that
    look alike (both, so a sunset series 20 s apart that changes subject is two bursts)."""
    out = []
    for i, f, d in rows:
        t, v = when(d), vecs.get(i)
        if out:
            j, tj, vj = out[-1][0], out[-1][1], out[-1][2]
            near = t is not None and tj is not None and abs(t - tj) <= BURST_GAP
            if near and v is not None and vj is not None and float(v @ vj) >= BURST_LOOK:
                out[-1][3].append(i)
                out[-1][1] = t
                continue
        out.append([i, t, v, [i]])
    return [b[3] for b in out]


def describe_folder(folder: Path, version: str, log=print):
    from . import caption
    with photos.Lock(folder) as lock:
        local = photos.pull(folder)
        if not local:
            return
        db = connect(local)
        forget_gone(db)
        rows = db.execute("SELECT id, file, date FROM photos ORDER BY COALESCE(date, ''), file").fetchall()
        have = {i: (b, d) for i, b, d in db.execute("SELECT photo_id, burst, data FROM captions WHERE version=?", (version,))}
        if all(i in have for i, _, _ in rows):
            db.close()
            return
        vecs = {i: m[0] for i, (_, m) in store.get_vectors(db, "picture").items()}
        groups = bursts(rows, vecs)
        names = {i: f for i, f, _ in rows}
        # A burst with one photo described already (a photo added to it later) shares that one.
        todo = []
        for g in groups:
            known = next((have[i] for i in g if i in have), None)
            missing = [i for i in g if i not in have]
            if not missing:
                continue
            if known:
                db.executemany("INSERT OR REPLACE INTO captions VALUES (?,?,?,?)",
                               [(i, version, known[0], known[1]) for i in missing])
            else:
                todo.append(g)
        db.commit()
        if not todo:
            db.close()
            photos.push(folder, local)
            return
        log(f"{folder}: {sum(map(len, todo))} photos, {len(todo)} to describe (one per burst)")
        last_push, t0 = time.time(), time.time()
        try:
            for n, g in enumerate(todo):
                run.check()
                pick = g[len(g) // 2]
                run.progress(running=True, phase="photodescribe", folder=str(folder), done=n, total=len(todo),
                             clip=names[pick])
                pic = read_copies([folder / names[pick]], DESCRIBE_SIZE).get(names[pick])
                d = caption.describe_with(pic, PROMPT) if pic is not None else None
                data = json.dumps({**d, "kind": "photo"}) if d else None
                db.executemany("INSERT OR REPLACE INTO captions VALUES (?,?,?,?)",
                               [(i, version, pick, data) for i in g])
                db.commit()
                if time.time() - last_push > PUSH_EVERY:
                    photos.push(folder, local)
                    lock.refresh()
                    last_push = time.time()
            log(f"  {len(todo)} described in {time.time() - t0:.0f}s")
        finally:
            db.commit()
            db.close()
            photos.push(folder, local)


# ---------------------------------------------------------------- main

def main(argv):
    ap = argparse.ArgumentParser()
    ap.add_argument("roots", nargs="*")
    ap.add_argument("--pass", dest="which", default="look", choices=["look", "describe"])
    a = ap.parse_args(argv)
    roots = [str(Path(r).resolve()) for r in a.roots] or (
        json.loads(photos.ROOTS.read_text()) if photos.ROOTS.exists() else [])
    run.install()
    phase = "look" if a.which == "look" else "photodescribe"
    if a.which == "describe":
        from . import caption
        version = caption.MODEL + "+photo-burst"
    try:
        for folder in folders(roots):
            run.check()
            try:
                if a.which == "look":
                    look_folder(folder, log=lambda s: print(s, flush=True))
                else:
                    describe_folder(folder, version, log=lambda s: print(s, flush=True))
            except RuntimeError as e:  # another Mac is on it
                print(f"skip: {e}", flush=True)
            except run.Stopped:
                raise
            except Exception as e:  # this folder next time; go on with the others
                print(f"skip: {folder}: {type(e).__name__}: {e}", flush=True)
    except run.Stopped:
        print("paused: the next run continues from here", flush=True)
        run.finished(phase=phase, paused=True)
        return
    run.finished(phase=phase, paused=False)


if __name__ == "__main__":
    import sys
    main(sys.argv[1:])
