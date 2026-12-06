"""Where a clip is usable and what kind of shot it is, second by second, for cutting montages.

The index looks at a clip every ~10 s, which is enough to search but not to cut: it can't tell the
steady part of a shot from the seconds where the user picks the camera up, changes a setting or walks
back to the tripod. This pass reads each clip at 6 frames a second (320 px; the DJI .LRF light copy
when there is one) and measures, with OpenCV only (no model):

- camera motion: tracked corners -> a similarity transform per frame pair (pan, zoom, roll).
  `pan` is the smooth part (frame widths per second), `shake` what's left once that is smoothed
  over a second (handheld wobble, fumbling).
- subject motion (`action`): dense flow minus what the camera motion explains (people walking,
  water, a dog...), as the busiest tenth of the picture.
- sharpness (Laplacian variance, relative to the clip's own best) and brightness (exposure jumps =
  a setting being changed).

From those, each second is good or gets a reason it's not (see BAD), and the good runs become
segments with a character a montage can use: `still` (tripod), `pan` (smooth move), `handheld`,
`action`. Stored per clip in the folder's index (`shots` table), like the other passes.

    python -m vf.shots <clip or folder>...     analyse (skips clips already done)
"""
import argparse
import json
import os
import subprocess
import sys
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

from . import run, store
from .extract import light_copy, tools

MODEL = "shots-v1"
FPS = 6
W, H = 320, 180

SCHEMA = """
CREATE TABLE IF NOT EXISTS shots (clip_id INTEGER PRIMARY KEY, model TEXT NOT NULL, data TEXT NOT NULL);
"""

# Thresholds, in frame widths per second unless said otherwise. Tuned on handheld footage
# (a6300/a7 III/a6700 handheld and tripod, iPhone, DJI).
EDGE = 0.7          # s trimmed at both ends: the press of the record button
WHIP = 0.9          # pan faster than this: whip, picking the camera up, turning around
SHAKY = 0.16        # shake above this AND SHAKY_SPIKE x the clip's usual: fumbling
SHAKY_SPIKE = 2.0
SHAKY_MAX = 0.7     # shake above this is never usable
BLUR = 0.30         # sharpness under this share of the clip's own good sharpness
EXPOSURE = 14       # brightness jump (0-255) between two frames 1/6 s apart, with no pan
DARK = 14           # mean brightness under this: lens covered, in the bag
APPROACH = 0.04     # subject motion of someone walking up to a still camera, before grabbing it
BAD = {"edge": "start/end of recording", "whip": "camera whipped or picked up", "shaky": "fumbling",
       "blur": "out of focus / motion blur", "exposure": "exposure or setting change", "dark": "too dark",
       "approach": "walking back to the camera"}


# ---------------------------------------------------------------- reading frames

def source(path: Path) -> Path:
    lc = light_copy(path)
    return lc if lc and lc.suffix.lower() == ".lrf" else path


def frames(path: Path, start: float = 0.0, length: float | None = None):
    """Grey 320x180 frames at 6 fps, as one array (n, H, W); optionally only part of the clip."""
    part = (["-ss", f"{start:.3f}"] if start else []) + (["-t", f"{length:.3f}"] if length else [])
    cmd = [tools()[0], "-v", "error", "-nostdin", "-hwaccel", "videotoolbox", *part, "-i", str(path), "-an",
           "-vf", f"fps={FPS},scale={W}:{H}:flags=area,format=gray", "-f", "rawvideo", "-"]
    out = subprocess.run(cmd, capture_output=True).stdout
    if not out:  # some files refuse the hardware decoder
        cmd.remove("-hwaccel"), cmd.remove("videotoolbox")
        out = subprocess.run(cmd, capture_output=True).stdout
    n = len(out) // (W * H)
    return np.frombuffer(out[:n * W * H], np.uint8).reshape(n, H, W)


# ---------------------------------------------------------------- per frame pair

def pair_motion(a, b):
    """(tx, ty, log scale, roll, action) between two grey frames; tx/ty/action in frame widths."""
    import cv2
    p0 = cv2.goodFeaturesToTrack(a, 250, 0.01, 7)
    m = None
    if p0 is not None and len(p0) >= 12:
        p1, st, _ = cv2.calcOpticalFlowPyrLK(a, b, p0, None, winSize=(21, 21), maxLevel=3)
        ok = st.ravel() == 1
        if ok.sum() >= 10:
            m, _ = cv2.estimateAffinePartial2D(p0[ok], p1[ok], method=cv2.RANSAC, ransacReprojThreshold=2.0)
    small_a, small_b = cv2.resize(a, (160, 90)), cv2.resize(b, (160, 90))
    flow = cv2.calcOpticalFlowFarneback(small_a, small_b, None, 0.5, 3, 13, 3, 5, 1.1, 0) * 2  # 320-px units
    if m is None:  # featureless (sky, blur): the median flow is the camera
        tx, ty = np.median(flow[..., 0]), np.median(flow[..., 1])
        m = np.array([[1, 0, tx], [0, 1, ty]], np.float32)
    ys, xs = np.mgrid[0:90, 0:160].astype(np.float32) * 2
    pred_x = m[0, 0] * xs + m[0, 1] * ys + m[0, 2] - xs
    pred_y = m[1, 0] * xs + m[1, 1] * ys + m[1, 2] - ys
    res = np.hypot(flow[..., 0] - pred_x, flow[..., 1] - pred_y)
    action = float(np.percentile(res, 90))
    scale = float(np.hypot(m[0, 0], m[1, 0]))
    roll = float(np.arctan2(m[1, 0], m[0, 0]))
    return float(m[0, 2]) / W, float(m[1, 2]) / W, float(np.log(max(scale, 1e-3))), roll, action / W


def sample_metrics(fr):
    """Per frame: sharpness, brightness; per pair: motion. Arrays aligned on frames (pair i = i-1 -> i)."""
    import cv2
    n = len(fr)
    sharp = np.array([cv2.Laplacian(f, cv2.CV_32F).var() for f in fr], np.float32)
    luma = fr.reshape(n, -1).mean(1).astype(np.float32)
    mot = np.zeros((n, 5), np.float32)
    for i in range(1, n):
        mot[i] = pair_motion(fr[i - 1], fr[i])
    if n > 1:
        mot[0] = mot[1]
    return {"sharp": sharp, "luma": luma, "tx": mot[:, 0] * FPS, "ty": mot[:, 1] * FPS,
            "zoom": mot[:, 2] * FPS, "roll": mot[:, 3] * FPS, "action": mot[:, 4] * FPS}


# ---------------------------------------------------------------- per second

def smooth(x, k):
    if len(x) < 2:
        return x.copy()
    k = max(1, min(k, len(x)))
    return np.convolve(np.pad(x, (k // 2, k - 1 - k // 2), mode="edge"), np.ones(k) / k, mode="valid")


def seconds(s, duration):
    """Per-second summary of the sample metrics, and why each second is unusable (or "")."""
    n = len(s["luma"])
    tx_s, ty_s = smooth(s["tx"], FPS), smooth(s["ty"], FPS)
    jitter = np.hypot(s["tx"] - tx_s, s["ty"] - ty_s)
    good_sharp = max(np.percentile(s["sharp"], 80), 1e-3) if n else 1
    dl = np.abs(np.diff(s["luma"], prepend=s["luma"][:1]))
    secs = max(1, int(np.ceil(duration)))
    out = defaultdict(list)
    for k in range(secs):
        sl = slice(k * FPS, min(n, (k + 1) * FPS))
        if sl.start >= n:
            sl = slice(max(0, n - FPS), n)
        pan = float(np.hypot(tx_s[sl].mean(), ty_s[sl].mean()))
        shake = float(np.sqrt((jitter[sl] ** 2).mean()))
        rec = {
            "pan": pan, "dir": float(np.degrees(np.arctan2(ty_s[sl].mean(), tx_s[sl].mean()))),
            "shake": shake, "zoom": float(np.abs(s["zoom"][sl]).mean()),
            "action": float(s["action"][sl].mean()),
            "sharp": float(np.median(s["sharp"][sl]) / good_sharp), "luma": float(s["luma"][sl].mean()),
            "jump": float(dl[sl].max()) if pan < 0.3 else 0.0,
        }
        for key, v in rec.items():
            out[key].append(round(v, 4))
    out = dict(out)
    out["bad"] = judge(out, duration)
    return out


def judge(sec, duration) -> list:
    """Why each second is unusable ("" = fine). Separate from the measuring so thresholds can be
    tuned on stored analyses without reading the footage again."""
    bad = []
    # Walking with the camera wobbles evenly all through the clip, and that's a usable (busy)
    # shot. Fumbling is wobble well above the clip's own normal, or chaos.
    usual = float(np.median(sec["shake"])) if sec["shake"] else 0.0
    shaky = lambda s: s > SHAKY_MAX or (s > SHAKY and s > SHAKY_SPIKE * usual)
    for k in range(len(sec["pan"])):
        t = k + 0.5
        bad.append("edge" if t < EDGE or t > duration - EDGE else
                   "dark" if sec["luma"][k] < DARK else
                   "whip" if sec["pan"][k] > WHIP or sec["zoom"][k] > 0.5 else
                   "shaky" if shaky(sec["shake"][k]) else
                   "exposure" if sec["jump"][k] > EXPOSURE else
                   "blur" if sec["sharp"][k] < BLUR else "")
    # Walking back to a camera on a tripod: before it's grabbed (shaky/whip), the picture was
    # still but the subject motion climbs (the user coming closer and closer to the lens).
    calm_action = float(np.median(sec["action"])) if sec["action"] else 0.0
    for k in range(1, len(bad)):
        if bad[k] in ("shaky", "whip") and not bad[k - 1] and sec["shake"][k - 1] < 0.15:
            j = k - 1
            while j >= 0 and not bad[j] and sec["action"][j] > max(APPROACH, 4 * calm_action):
                bad[j] = "approach"
                j -= 1
    return bad


def kind(pan, shake, action):
    if action > 0.06 or pan > 0.35:
        return "action"
    if pan < 0.03 and shake < 0.025:
        return "still"
    if shake < 0.06:
        return "pan"
    return "handheld"


def segments(sec, duration, min_len=1.0):
    """Runs of good seconds: [{a, b, kind, calm, energy, dir, sharp}], best first."""
    bad = sec["bad"]
    out, k = [], 0
    while k < len(bad):
        if bad[k]:
            k += 1
            continue
        j = k
        while j < len(bad) and not bad[j]:
            j += 1
        a, b = max(float(k), EDGE), min(float(j), duration - EDGE)
        if b - a >= min_len:
            r = slice(k, j)
            pan, shake = float(np.mean(sec["pan"][r])), float(np.mean(sec["shake"][r]))
            act, sharp = float(np.mean(sec["action"][r])), float(np.mean(sec["sharp"][r]))
            dirs = np.radians(sec["dir"][r])
            out.append({
                "a": round(a, 2), "b": round(b, 2), "kind": kind(pan, shake, act),
                "calm": round(float(np.exp(-(pan / 0.12 + shake / 0.05 + act / 0.04))), 3),
                "energy": round(float(min(1.0, pan / 0.5 + act / 0.1 + shake / 0.25)), 3),
                "pan": round(pan, 3), "shake": round(shake, 3), "action": round(act, 3),
                "dir": round(float(np.degrees(np.arctan2(np.sin(dirs).mean(), np.cos(dirs).mean()))), 1),
                "sharp": round(sharp, 2),
            })
        k = j
    out.sort(key=lambda s: -(s["b"] - s["a"]) * (0.5 + 0.5 * min(1, s["sharp"])))
    return out


def analyze(path: Path, duration: float | None = None, window: tuple | None = None) -> dict:
    """window=(a, b): only that part of the clip (seconds). Per-second data then starts at
    `offset`; segment times are always clip times."""
    src = source(path)
    a, b = window if window else (0.0, None)
    a = max(0.0, a)
    if duration and b is not None:
        b = min(b, duration)
    fr = frames(src, a, (b - a) if b is not None else None)
    if not len(fr):
        return {"v": 1, "error": "no frames"}
    length = (b - a) if b is not None else (duration or len(fr) / FPS) - a
    s = sample_metrics(fr)
    sec = seconds(s, length)
    return {"v": 1, "fps": FPS, "src": "lrf" if src != path else "original", "duration": round(length, 3),
            "offset": round(a, 3), "clip_duration": duration, "secs": sec, "segments": shift(segments(sec, length), a)}


def shift(segs, offset):
    for g in segs:
        g["a"], g["b"] = round(g["a"] + offset, 2), round(g["b"] + offset, 2)
    return segs


def covers(data, window) -> bool:
    """Does a stored analysis cover this part of the clip (None = all of it)?"""
    if not data or "secs" not in data:
        return False
    a, b = data.get("offset", 0.0), data.get("offset", 0.0) + data["duration"]
    if window is None:
        return a <= 0.5 and b >= (data.get("clip_duration") or b) - 0.5
    return a <= max(0.0, window[0]) + 0.5 and b >= min(window[1], data.get("clip_duration") or window[1]) - 0.5


# ---------------------------------------------------------------- index

def connect(local: Path):
    db = store.connect(local)
    db.executescript(SCHEMA)
    return db


def run_paths(paths, workers=6, log=print, force=False, windows=None) -> dict:
    """Analyse these clips (or every clip in these folders). {path: seconds taken}.
    All clips share one pool of workers, whatever folder they're in (one or two clips per folder
    is common, and folder by folder left most workers idle). Each folder stays locked while its
    clips are worked on; its index is written as results come in and pushed to the NAS once its
    last clip is done."""
    import contextlib
    by_folder = defaultdict(set)
    for p in map(Path, paths):
        if p.is_dir():
            by_folder[p].add(None)
        else:
            by_folder[p.parent].add(p.name)
    took, state, todo = {}, {}, []
    with contextlib.ExitStack() as stack:
        for folder, names in by_folder.items():
            try:
                stack.enter_context(store.Lock(folder))
            except RuntimeError as e:
                log(f"{folder}: {e}, skipped")
                continue
            local = store.pull(folder)
            if not local:
                log(f"{folder}: not indexed, skipped")
                continue
            db = connect(local)
            windows = windows or {}
            done = {cid: json.loads(data) for cid, data in db.execute("SELECT clip_id, data FROM shots WHERE model=?", (MODEL,))}
            mine = [(folder, cid, f, d) for cid, f, d in db.execute("SELECT id, file, duration FROM clips")
                    if (None in names or f in names)
                    and (force or not covers(done.get(cid), windows.get(str(folder / f))))]
            if not mine:
                db.close()
                continue
            state[folder] = {"db": db, "local": local, "left": len(mine)}
            todo += mine
        log(f"{len(todo)} clips in {len(state)} folders, {workers} at a time")

        def one(row):
            run.check()
            folder, cid, f, d = row
            t0 = time.time()
            try:
                data = analyze(folder / f, d, windows.get(str(folder / f)))
            except Exception as e:  # one unreadable file shouldn't stop the others
                data = {"v": 1, "error": str(e)[:200]}
            return folder, cid, f, data, time.time() - t0

        def finish(folder):
            st = state.pop(folder)
            st["db"].commit()
            st["db"].close()
            store.push(folder, st["local"])
        try:
            with ThreadPoolExecutor(workers) as pool:
                for n, (folder, cid, f, data, dt) in enumerate(pool.map(one, todo), 1):
                    db = state[folder]["db"]
                    db.execute("INSERT OR REPLACE INTO shots VALUES (?,?,?)", (cid, MODEL, json.dumps(data)))
                    db.commit()
                    took[str(folder / f)] = dt
                    segs = data.get("segments", [])
                    log(f"  [{n}/{len(todo)}] {f}: {dt:.1f}s, {len(segs)} good part(s)"
                        + (f", best {segs[0]['a']}-{segs[0]['b']}s {segs[0]['kind']}" if segs else ""), flush=True) \
                        if log is print else log(f"  [{n}/{len(todo)}] {f}: {dt:.1f}s")
                    state[folder]["left"] -= 1
                    if not state[folder]["left"]:
                        finish(folder)
        finally:
            for folder in list(state):
                finish(folder)
    return took


def get(path) -> dict | None:
    """The stored analysis of one clip (from the local copy of its folder's index), or None."""
    path = Path(path)
    local = store.pull(path.parent)
    if not local:
        return None
    db = connect(local)
    try:
        r = db.execute("SELECT s.data FROM shots s JOIN clips c ON c.id=s.clip_id WHERE c.file=? AND s.model=?",
                       (path.name, MODEL)).fetchone()
        if not r:
            return None
        data = json.loads(r[0])
        if "secs" in data:  # judged with today's thresholds
            data["secs"]["bad"] = judge(data["secs"], data["duration"])
            data["segments"] = shift(segments(data["secs"], data["duration"]), data.get("offset", 0.0))
        return data
    finally:
        db.close()


def main(argv=None):
    ap = argparse.ArgumentParser(prog="vf.shots", description=__doc__.splitlines()[0])
    ap.add_argument("paths", nargs="+")
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--force", action="store_true", help="analyse again even if done")
    a = ap.parse_args(argv)
    run.install()
    t0 = time.time()
    took = run_paths(a.paths, a.workers, force=a.force)
    print(f"{len(took)} clips in {time.time() - t0:.0f}s")


if __name__ == "__main__":
    main(sys.argv[1:])
