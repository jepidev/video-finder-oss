"""Action keywords for each clip (Qwen3-VL on Apple's MLX), stored in the folder indexes.

Second, slower pass after indexing. Uses the frames already in the index (no NAS reading):

  1. Every clip gets one OVERVIEW picture: one bigger frame (middle of the clip) and small frames
     across the whole clip, more of them for long clips. That's all a talking head needs.
  2. Extra MOMENT pictures only where something happens: a burst of movement that also looks
     different from the rest of the clip (you walk in, the framing changes), or a distinct sound
     (typing, a door, water...). Gestures in a talking head don't count.

Qwen answers with short action phrases + keywords (no sentences): reading the picture is most of
the time, so pictures are small (768 px wide). ~3 s per picture with the 4B model on an Apple Silicon Mac.

  python -m vf.caption [<folder or library root>...]   (no argument = every indexed root)
"""
import io
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path

import numpy as np
from PIL import Image

from . import naswalk, run, store

MODEL = "mlx-community/Qwen3-VL-4B-Instruct-4bit"
VERSION = MODEL + "+overview-moments"  # stored with each row; change it to redo every clip
PROMPT = ("Moments in time order from ONE short video clip (the big picture is the middle one). For a search "
          "index: shot type, then up to 6 key actions = what the person DOES, as short verb phrases (e.g. "
          "\"type on laptop\", \"scroll phone\", \"look outside\", \"pull curtain\"), then up to 8 keywords "
          "for everything else (objects, place, clothing, light). JSON only: "
          '{"shot": "wide/medium/close-up/selfie/pov/talking head", "actions": [...], "keywords": [...]}')
SOUND_HINT = ("\nSounds heard during these moments (often wrong; use them only if they fit what you see): {}.")
MAX_TOKENS = 120       # stops the occasional endless list; a cut-off answer is still read
GAP = 3.0              # frames closer than this belong to the same burst of movement
MIN_BURST = 3          # frames in a burst
LOOKS_DIFFERENT = 0.88 # a burst counts if one of its frames is this far from the clip's usual look
MAX_MOMENT = 25.0      # seconds; longer moments are cut
SAME_AS_LAST = 0.92    # a moment that looks this much like the last one kept is skipped (handheld clips)
DARK = 18              # mean brightness (0-255) under which a frame is skipped
# Sounds that make a moment worth a closer look even if the picture barely changes.
BORING_SOUNDS = {"speech", "music", "silence", "breathing", "sigh", "click", "tick", "rain", "raindrop",
                 "thunder", "thunderstorm", "wind", "wind_noise_microphone", "wind_rustling_leaves",
                 "mechanical_fan", "air_conditioner"}
SOUND_MIN = 0.6
_m = None


def load():
    global _m
    if _m is None:
        from mlx_vlm import load as mlx_load
        _m = mlx_load(MODEL)
    return _m


def describe(picture: Image.Image, sounds: list[str] = ()) -> dict | None:
    return describe_with(picture, PROMPT + (SOUND_HINT.format(", ".join(s.replace("_", " ") for s in sounds))
                                            if sounds else ""))


def describe_with(picture: Image.Image, text: str) -> dict | None:
    """One picture and a prompt asking for {"shot", "actions", "keywords"}."""
    from mlx_vlm import generate
    from mlx_vlm.prompt_utils import apply_chat_template
    model, proc = load()
    with tempfile.NamedTemporaryFile(suffix=".jpg") as f:
        picture.save(f.name, "JPEG", quality=85)
        prompt = apply_chat_template(proc, model.config, text, num_images=1)
        out = generate(model, proc, prompt, [f.name], max_tokens=MAX_TOKENS, temperature=0.0, verbose=False)
    return parse(getattr(out, "text", out))


def parse(text: str) -> dict | None:
    """Read the answer even when the length limit cut it off: every complete item counts."""
    def items(key):
        m = re.search(rf'"{key}"\s*:\s*\[(.*?)(?:\]|$)', text, re.S)
        return re.findall(r'"([^"]+)"', m.group(1)) if m else []
    shot = re.search(r'"shot"\s*:\s*"([^"]*)"', text)
    d = {"actions": items("actions"), "keywords": items("keywords"), "shot": shot.group(1) if shot else ""}
    return d if d["actions"] or d["keywords"] else None


def layout(thumbs: list[bytes], n: int) -> Image.Image:
    """One 512x288 frame (the middle moment) + small 256x144 frames in time order, 3 columns.
    The big frame fills the top-left 2x2 cells."""
    im = lambda b, w, h: Image.open(io.BytesIO(b)).convert("RGB").resize((w, h))
    if len(thumbs) == 1:
        return im(thumbs[0], 512, 288)
    n = max(2, min(n, len(thumbs)))
    pick = [round(k * (len(thumbs) - 1) / (n - 1)) for k in range(n)]
    big = pick[len(pick) // 2]
    small = [i for i in pick if i != big]
    cells = [(2, 0), (2, 1)] + [(c, r) for r in range(2, 10) for c in range(3)]
    rows = 2 + max(0, -(-(len(small) - 2) // 3))
    sheet = Image.new("RGB", (768, rows * 144), "black")
    sheet.paste(im(thumbs[big], 512, 288), (0, 0))
    for i, (c, r) in zip(small, cells):
        sheet.paste(im(thumbs[i], 256, 144), (c * 256, r * 144))
    return sheet


def moments(t, vecs, sounds, dark):
    """Index lists of the parts of a clip that deserve their own picture."""
    usual = vecs.mean(axis=0)
    usual /= np.linalg.norm(usual) or 1
    look = vecs @ usual
    distinct = [any(v >= SOUND_MIN and k not in BORING_SOUNDS for k, v in s.items()) for s in sounds]
    runs, cur = [], [0]
    for i in range(1, len(t)):
        if t[i] - t[i - 1] <= GAP:
            cur.append(i)
        else:
            runs.append(cur)
            cur = [i]
    runs.append(cur)
    picked = []
    for r in runs:
        r = [i for i in r if not dark[i]]
        if not r:
            continue
        changes = len(r) >= MIN_BURST and min(look[i] for i in r) < LOOKS_DIFFERENT
        if changes or (len(r) >= 2 and any(distinct[i] for i in r)):
            piece = [r[0]]
            for i in r[1:]:
                if t[i] - t[piece[0]] > MAX_MOMENT:
                    picked.append(piece)
                    piece = [i]
                else:
                    piece.append(i)
            picked.append(piece)
    return picked


def caption_clip(db, cid, duration, log=None):
    rows = db.execute("SELECT idx, t, thumb, sounds FROM frames WHERE clip_id=? ORDER BY idx", (cid,)).fetchall()
    idx = [r[0] for r in rows]
    t = [r[1] for r in rows]
    thumbs = [r[2] for r in rows]
    sounds = [json.loads(r[3] or "{}") for r in rows]
    dark = [np.asarray(Image.open(io.BytesIO(b)).convert("L"), np.float32).mean() < DARK for b in thumbs]
    vecs = store.get_vectors(db, "picture").get(cid, (None, None))[1]
    keep = [i for i in range(len(rows)) if not dark[i]] or list(range(len(rows)))
    out = []
    # 1. Overview: 6 frames for a short clip, up to 12 for a long one.
    n = int(min(12, max(6, 5 + (duration or 0) // 60)))
    def heard(ix):  # distinct sounds over these frames, most confident first
        best = {}
        for i in ix:
            for k, v in sounds[i].items():
                if v >= SOUND_MIN and k not in BORING_SOUNDS and v > best.get(k, 0):
                    best[k] = v
        return sorted(best, key=lambda k: -best[k])[:5]
    run.check()
    if d := describe(layout([thumbs[i] for i in keep], n), heard(keep)):
        mid = keep[len(keep) // 2]
        out.append((idx[mid], {**d, "kind": "overview", "t0": t[keep[0]], "t1": t[keep[-1]]}))
    # 2. Moments where something happens.
    if vecs is not None and len(vecs) == len(rows):
        last = None
        for m in moments(t, vecs, sounds, dark):
            look = vecs[m].mean(axis=0)
            look /= np.linalg.norm(look) or 1
            if last is not None and float(look @ last) >= SAME_AS_LAST:
                continue  # a moving camera makes every moment "different"; these say the same thing
            last = look
            run.check()
            if d := describe(layout([thumbs[i] for i in m], 6), heard(m)):
                out.append((idx[m[0]], {**d, "kind": "moment", "t0": t[m[0]], "t1": t[m[-1]]}))
    return out


def caption_folder(folder: Path, log=print):
    with store.Lock(folder) as lock:
        local = store.pull(folder)
        if not local:
            return
        db = store.connect(local)
        # Screen recordings described by vf.screens keep that description.
        done = {cid for (cid,) in db.execute("SELECT DISTINCT clip_id FROM captions WHERE model IN (?, ?)",
                                               (VERSION, MODEL + "+screen"))}
        # Clips this version found nothing to describe in (very short, dark): not tried again every run.
        done |= {int(k.split(":", 1)[1]) for (k,) in db.execute(
            "SELECT key FROM meta WHERE key LIKE 'nothing:%' AND value=?", (VERSION,))}
        todo = [(cid, f, d) for cid, f, d in db.execute("SELECT id, file, duration FROM clips ORDER BY file")
                if cid not in done]
        log(f"{folder}: {len(todo)} clips to describe")
        last_push = time.time()
        try:
            for n, (cid, file, duration) in enumerate(todo):
                run.check()
                run.progress(running=True, phase="describe", folder=str(folder), done=n, total=len(todo), clip=file)
                t0 = time.time()
                rows = caption_clip(db, cid, duration)  # a pause inside drops this clip: it's redone next time
                db.execute("DELETE FROM captions WHERE clip_id=?", (cid,))
                db.executemany("INSERT OR REPLACE INTO captions VALUES (?,?,?,?)",
                               [(cid, i, VERSION, json.dumps(d)) for i, d in rows])
                if not rows:
                    db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (f"nothing:{cid}", VERSION))
                db.commit()
                log(f"  {file}: {len(rows)} pictures, {time.time() - t0:.0f}s")
                if time.time() - last_push > 300:
                    store.push(folder, local)
                    lock.refresh()
                    last_push = time.time()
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
                        caption_folder(Path(dirpath))
                    except RuntimeError as e:  # locked by another Mac
                        print(f"skip: {e}")
                    except run.Stopped:
                        raise
                    except Exception as e:  # this folder next time; go on with the others
                        print(f"skip: {dirpath}: {type(e).__name__}: {e}", flush=True)
    except run.Stopped:
        print("paused: the next run continues from here")
        run.finished(phase="describe", paused=True)
        return
    run.finished(phase="describe", paused=False)


if __name__ == "__main__":
    main(sys.argv[1:])
