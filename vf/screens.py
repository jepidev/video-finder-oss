"""What's happening on screen in Mac screen recordings ("searching Google for recipes",
"coding in VS Code"). Optional last pass, after descriptions.

The index thumbnails are too small to read a screen, so this reads a few full-size frames from
the original file: only the moments where the screen changed (picture fingerprints already in the
index), 1 to 6 per recording. ~5 s per frame with the 4B model.

  python -m vf.screens [<folder or library root>...]   (no argument = every indexed root)
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import numpy as np

from . import caption, naswalk, run, store
from .extract import tools

VERSION = caption.MODEL + "+screen"  # stored with each row; change it to redo every recording
PROMPT = ("A frame from a screen recording of a computer. For a search index: up to 4 actions = what the person is "
          "doing on the computer, as short phrases that name the app or website (e.g. \"coding in VS Code\", "
          "\"searching Google for recipes\", \"editing video in DaVinci Resolve\", \"chatting with ChatGPT\"), "
          "then up to 10 keywords: apps, websites, and the topic, titles or names visible on screen. "
          'JSON only: {"actions": [...], "keywords": [...]}')
MAX_TOKENS = 200
WIDTH = 1280       # wide enough to read most screen text; 1920 found the same things, twice as slow
SAME = 0.9         # a frame this much like one already read shows the same screen
SCREEN_NAME = re.compile(r"screen ?recording", re.I)


def is_screen(file: str, camera: str | None) -> bool:
    """QuickTime / macOS screenshots name them "Screen Recording …"; their camera reads as the Mac."""
    return bool(SCREEN_NAME.search(file)) or (camera or "").startswith(("Apple Mac", "Mac"))


def pick(times, vecs, duration):
    """Frames where the screen looks different from everything picked so far, in time order."""
    n = int(min(6, max(1, 1 + (duration or 0) // 60)))
    chosen = []
    for i in range(len(times)):
        if vecs is not None and any(float(vecs[i] @ vecs[j]) >= SAME for j in chosen):
            continue
        chosen.append(i)
    if len(chosen) > n:  # spread the picks over the recording
        chosen = [chosen[round(k * (len(chosen) - 1) / (n - 1))] for k in range(n)] if n > 1 else [chosen[len(chosen) // 2]]
    return chosen


def frame(path: Path, t: float, out: str) -> bool:
    p = subprocess.run([tools()[0], "-v", "error", "-nostdin", "-y", "-ss", f"{t:.3f}", "-i", str(path),
                        "-frames:v", "1", "-vf", f"scale='min({WIDTH},iw)':-2", "-q:v", "3", out],
                       capture_output=True)
    return p.returncode == 0 and os.path.getsize(out) > 0


def unique(items, limit):
    seen, out = set(), []
    for x in items:
        k = x.strip().lower()
        if k and k not in seen:
            seen.add(k)
            out.append(x.strip())
    return out[:limit]


def describe(image: str) -> dict | None:
    from mlx_vlm import generate
    from mlx_vlm.prompt_utils import apply_chat_template
    model, proc = caption.load()
    prompt = apply_chat_template(proc, model.config, PROMPT, num_images=1)
    out = generate(model, proc, prompt, [image], max_tokens=MAX_TOKENS, temperature=0.0, verbose=False)
    d = caption.parse(getattr(out, "text", out))
    if not d:
        return None
    # Small models sometimes repeat one word to the end of the answer.
    return {"shot": "screen recording", "actions": unique(d["actions"], 4), "keywords": unique(d["keywords"], 10)}


def screens_folder(folder: Path, log=print):
    with store.Lock(folder) as lock:
        local = store.pull(folder)
        if not local:
            return
        db = store.connect(local)
        done = {cid for (cid,) in db.execute("SELECT DISTINCT clip_id FROM captions WHERE model=?", (VERSION,))}
        todo = [(cid, f, d) for cid, f, d, cam in db.execute("SELECT id, file, duration, camera FROM clips ORDER BY file")
                if cid not in done and is_screen(f, cam)]
        if not todo:
            db.close()
            return
        log(f"{folder}: {len(todo)} screen recordings")
        vecs = store.get_vectors(db, "picture")
        try:
            for n, (cid, file, duration) in enumerate(todo):
                run.check()
                run.progress(running=True, phase="screens", folder=str(folder), done=n, total=len(todo), clip=file)
                t0 = time.time()
                rows = db.execute("SELECT idx, t FROM frames WHERE clip_id=? ORDER BY idx", (cid,)).fetchall()
                v = vecs.get(cid, (None, None))[1]
                v = v if v is not None and len(v) == len(rows) else None
                out = []
                with tempfile.TemporaryDirectory() as tmp:
                    for i in pick([t for _, t in rows], v, duration):
                        idx, t = rows[i]
                        img = f"{tmp}/{idx}.jpg"
                        run.check()
                        if frame(folder / file, t, img) and (d := describe(img)):
                            out.append((idx, {**d, "kind": "screen", "t0": t, "t1": t}))
                if not out:
                    log(f"  {file}: nothing read")
                    continue
                db.execute("DELETE FROM captions WHERE clip_id=?", (cid,))
                db.executemany("INSERT OR REPLACE INTO captions VALUES (?,?,?,?)",
                               [(cid, i, VERSION, json.dumps(d)) for i, d in out])
                db.commit()
                log(f"  {file}: {len(out)} frames, {time.time() - t0:.0f}s · {'; '.join(out[0][1]['actions'][:2])}")
                lock.refresh()
        finally:
            db.commit()
            db.close()
            store.push(folder, local)


def main(args):
    roots = args or json.loads((store.CACHE.parent / "roots.json").read_text())
    run.install()
    try:
        for root in roots:
            for dirpath, dirnames, files in naswalk.walk(root):
                dirnames[:] = [d for d in sorted(dirnames) if not store.skip_dir(d)]
                run.check()
                if store.DB_NAME in files:
                    try:
                        screens_folder(Path(dirpath))
                    except RuntimeError as e:  # locked by another Mac
                        print(f"skip: {e}")
                    except run.Stopped:
                        raise
                    except Exception as e:  # this folder next time; go on with the others
                        print(f"skip: {dirpath}: {type(e).__name__}: {e}", flush=True)
    except run.Stopped:
        print("paused: the next run continues from here")
        run.finished(phase="screens", paused=True)
        return
    run.finished(phase="screens", paused=False)


if __name__ == "__main__":
    main(sys.argv[1:])
