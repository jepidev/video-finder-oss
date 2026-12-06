"""Put every camera of a shoot on one timeline, so "the same moment" can be shown from every angle.

Each camera's clock is a little (or an hour) off. One ANCHOR fixes that: two clips from two
cameras and the times in each that show the same moment. That gives the second camera's clock
offset; then every clip of that camera is placed by its recorded start time and refined by
matching its sound against the reference camera (sharp sounds only, so wind doesn't count).

Saved beside the footage as <shoot>/.videofinder-sync.json:
  {"reference": camera, "cameras": {camera: offset s}, "anchors": [...],
   "clips": {"<path relative to the shoot>": {"start": epoch s, "how": "sound"|"clock"}}}

  python -m vf.sync <shoot folder> <clip a> <seconds in a> <clip b> <seconds in b>
"""
import json
import os
import re
import sqlite3
import subprocess
import sys
from datetime import datetime
from functools import lru_cache
from pathlib import Path

import numpy as np

from . import naswalk, store
from .extract import insta_preview, tools

SYNC_NAME = ".videofinder-sync.json"
SR = 16000
STEP = 100        # envelope rate: 10 ms
SEARCH = 25.0     # seconds either side of where the clock says a clip is
CONFIDENT = 3.0   # best sound match must beat any other this many times


def epoch(date: str | None) -> float | None:
    if not date:
        return None
    try:
        return datetime.fromisoformat(date.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def camera_of(clip: dict) -> str:
    """Which clock a clip was recorded with. Exports without a camera tag count per folder; a
    phone's lenses ("Apple iPhone 15 Pro 24mm") are one clock."""
    cam = clip["camera"]
    return re.sub(r"\s+\d+(\.\d+)?mm$", "", cam) if cam else f"? {Path(clip['rel']).parent}"


def shoot_clips(shoot: Path) -> list[dict]:
    """Every indexed clip under the shoot: file, camera, recorded start, length."""
    out = []
    for db_path in sorted(p for p in shoot.rglob(store.DB_NAME) if not store.is_proxy(p.relative_to(shoot))):
        local = store.pull(db_path.parent)
        if not local:
            continue
        db = sqlite3.connect(f"file:{local}?mode=ro", uri=True)
        for file, camera, date, duration in db.execute("SELECT file, camera, date, duration FROM clips"):
            path = db_path.parent / file
            start = epoch(date)
            if start is None or not duration:
                continue
            out.append({"rel": str(path.relative_to(shoot)), "path": path, "camera": camera,
                        "start": start, "duration": float(duration)})
        db.close()
    return out


def sound(path: Path, start: float = 0, length: float | None = None) -> np.ndarray:
    """Onsets of the high-pitched sound (clicks, crinkles, voices' consonants), 10 ms steps."""
    src = insta_preview(path) or path  # Insta360: the preview carries the same sound, much smaller
    cmd = [tools()[0], "-v", "error", "-nostdin", "-ss", f"{max(start, 0):.3f}"]
    if length:
        cmd += ["-t", f"{length:.3f}"]
    cmd += ["-i", str(src), "-map", "0:a:0", "-ac", "1", "-af", "highpass=f=3000,highpass=f=3000",
            "-ar", str(SR), "-f", "f32le", "-"]
    x = np.frombuffer(subprocess.run(cmd, capture_output=True).stdout, np.float32).astype(np.float64)
    if len(x) < SR:
        return np.zeros(0)
    w = SR // STEP
    e = np.sqrt(np.add.reduceat(x * x, np.arange(0, len(x), w)) / w)
    e = np.log(e + 1e-5)
    d = np.diff(e, prepend=e[0])
    d[d < 0] = 0
    return (d - d.mean()) / (d.std() or 1)


@lru_cache(maxsize=2048)
def full_sound(path: Path) -> np.ndarray:
    """A whole clip's onsets, kept for the run (the whole-day search and the per-clip check share it)."""
    return sound(path)


def match(a: np.ndarray, b: np.ndarray, lo: float, hi: float) -> tuple[float, float] | None:
    """Where b starts inside a (seconds, may be negative), searched between lo and hi; with how
    much better the best fit is than the best fit more than 1 s away. None if too little overlap."""
    if not len(a) or not len(b):
        return None
    n = 1 << int(np.ceil(np.log2(len(a) + len(b))))
    cc = np.fft.irfft(np.fft.rfft(a, n) * np.conj(np.fft.rfft(b, n)), n)
    lags = np.arange(int(lo * STEP), int(hi * STEP) + 1)
    over = np.minimum(len(a) - np.maximum(lags, 0), len(b) - np.maximum(-lags, 0))
    ok = over >= 5 * STEP
    if not ok.any():
        return None
    lags, over = lags[ok], over[ok]
    scores = cc[lags % n] / over
    i = int(np.argmax(scores))
    far = np.abs(lags - lags[i]) > STEP
    other = scores[far].max() if far.any() else 0
    ratio = scores[i] / other if other > 0 else 99.0
    return lags[i] / STEP, float(ratio)


def sync(shoot: Path, a_rel: str, ta: float, b_rel: str, tb: float, log=print, search: float = SEARCH) -> dict:
    clips = shoot_clips(shoot)
    by_rel = {c["rel"]: c for c in clips}
    a, b = by_rel[a_rel], by_rel[b_rel]
    if camera_of(a) == camera_of(b):
        raise ValueError("Both clips are from the same camera: pick one from each.")
    old = read(shoot)
    known = dict(old.get("cameras", {}))
    old_placed = old.get("clips", {})
    # The anchor can come from any camera already on the timeline (a 360 that heard the phone);
    # if b is the synced one, swap so b is always the camera being placed.
    if camera_of(b) in known and camera_of(a) not in known:
        a, b, ta, tb = b, a, tb, ta
    if old.get("reference") and camera_of(a) in known:
        ref = old["reference"]
        cameras = known
        shared_a = old_placed.get(a["rel"], {}).get("start", a["start"] + known[camera_of(a)])
    else:  # nothing synced yet (or a's camera isn't): a's camera becomes the reference
        ref = camera_of(a)
        cameras = {ref: 0.0}
        shared_a = a["start"]
        old_placed = {}
    other = camera_of(b)
    # Same moment: shared(a) + ta == b.start + tb + offset(b's camera)
    cameras[other] = shared_a + ta - (b["start"] + tb)
    placed = {rel: v for rel, v in old_placed.items() if rel in by_rel and camera_of(by_rel[rel]) != other}
    for c in clips:
        if camera_of(c) == ref:
            placed[c["rel"]] = {"start": c["start"], "how": "reference"}
    # Sound checks compare against every clip already on the timeline (exact placements only).
    refs = [{**c, "start": placed[c["rel"]]["start"]} for c in clips
            if c["rel"] in placed and placed[c["rel"]]["how"] in ("reference", "sound") and camera_of(c) != other]
    mine = sorted((c for c in clips if camera_of(c) == other), key=lambda c: c["start"])

    def refine(c, offset, search=SEARCH):
        """Where this clip really starts, from its sound against the overlapping reference clip."""
        guess = c["start"] + offset
        best = max(refs, key=lambda r: min(r["start"] + r["duration"], guess + c["duration"]) - max(r["start"], guess),
                   default=None)
        if not best or min(best["start"] + best["duration"], guess + c["duration"]) - max(best["start"], guess) <= 5:
            return None
        lo = max(guess - best["start"] - search, -c["duration"])
        win = max(lo, 0)
        whole = full_sound(best["path"])
        ra = whole[int(win * STEP): int((win + c["duration"] + 2 * search) * STEP)]
        rb = full_sound(c["path"])
        m = match(ra, rb, lo - win, guess - best["start"] + search - win) if len(ra) and len(rb) else None
        return best["start"] + win + m[0] if m and m[1] >= CONFIDENT else None

    # Spot-check first: the first and last clips and a few in between. If they all agree, the
    # camera's clock is steady and every clip goes by it; if not (drift, trimmed exports), each
    # clip is checked on its own.
    sample = [mine[round(k * (len(mine) - 1) / 5)] for k in range(6)] if len(mine) > 8 else []
    sample = list({c["rel"]: c for c in sample}.values())
    if search > SEARCH:
        # A rough offset (from pictures): find the true one on the spot checks over a wide window,
        # then check every clip around it as usual.
        wide = [s0 - (c["start"] + cameras[other]) for c in sample if (s0 := refine(c, cameras[other], search)) is not None]
        groups = sorted(wide)
        best = max(groups, key=lambda d: sum(abs(d - e) <= 1 for e in groups), default=None)
        if best is not None and sum(abs(best - e) <= 1 for e in groups) >= 2:
            close = [e for e in groups if abs(best - e) <= 1]
            cameras[other] += float(np.median(close))
            log(f"  wide search: {len(close)} clips agree, clock corrected by {np.median(close):+.1f}s")
        else:
            log("  wide search: no clips agree; keeping the picture estimate")
    found = [(c, refine(c, cameras[other])) for c in sample]
    deltas = [s0 - (c["start"] + cameras[other]) for c, s0 in found if s0 is not None]
    steady = len(deltas) >= 3 and max(deltas) - min(deltas) <= 0.4
    if steady:
        cameras[other] += float(np.median(deltas))
        log(f"  {len(deltas)} spot checks agree within {max(deltas) - min(deltas):.2f}s: every clip goes by the clock")
    for c in mine:
        guess = c["start"] + cameras[other]
        start = None if steady else refine(c, cameras[other])
        placed[c["rel"]] = {"start": start if start is not None else guess,
                            "how": "checked" if steady else ("sound" if start is not None else "clock")}
        if not steady:
            log(f"  {c['rel']}: " + (f"sound ({start - guess:+.2f}s from its clock)" if start is not None else "clock"))
    out = {"reference": ref, "cameras": cameras, "clips": placed,
           "anchors": [*(x for x in old.get("anchors", []) if old.get("reference") == ref and x.get("b_camera") != other),
                       {"a": a["rel"], "ta": ta, "b": b["rel"], "tb": tb, "b_camera": other}]}
    path = shoot / SYNC_NAME
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(out, indent=1))
    tmp.replace(path)
    return out


def read(shoot: Path) -> dict:
    try:
        return json.loads((Path(shoot) / SYNC_NAME).read_text())
    except (OSError, ValueError):
        return {}


def anchor_by_sound(a: Path, b: Path, guess: float = 0.0, search: float = 60.0) -> tuple[float, float] | None:
    """Where clip b starts inside clip a, found from their sound alone (no anchor needed)."""
    m = match(sound(a), sound(b), guess - search, guess + search)
    return m


# ---------------------------------------------------------------- automatic (no anchor)

COARSE = 20  # envelope rate for the whole-day match (50 ms)


def _placed(shoot: Path, clips: list[dict]) -> tuple[str | None, dict]:
    """Reference camera and each synced clip's start on the shared timeline."""
    s = read(shoot)
    placed = {rel: v["start"] for rel, v in s.get("clips", {}).items()}
    return s.get("reference"), placed


def _day(clips: list[dict], start_of, log=print) -> tuple[float, np.ndarray]:
    """All clips' sound onsets laid out on one timeline (zeros where nothing was recording)."""
    lo = min(start_of(c) for c in clips)
    hi = max(start_of(c) + c["duration"] for c in clips)
    day = np.zeros(int((hi - lo) * COARSE) + 1)
    for i, c in enumerate(clips):
        e = full_sound(c["path"])
        if not len(e):
            continue
        k = STEP // COARSE
        e = e[: len(e) // k * k].reshape(-1, k).max(axis=1)  # keep the sharp peaks
        a = int((start_of(c) - lo) * COARSE)
        day[a:a + len(e)] = e[: len(day) - a]
        if i % 20 == 19:
            log(f"    listened to {i + 1}/{len(clips)}")
    return lo, day


def _try_offsets(candidates, refs, mine, ref_start, log, window=60.0) -> tuple[float, float, str] | None:
    """Try clock offsets for `mine` in order (each with a label), by sound on the clips that would
    then overlap a synced clip, narrowly (+-window s). The first one where a clip matches clearly,
    or two agree to within a second, wins: (offset, clarity, label)."""
    for guess, label in candidates:
        pairs = []
        for c in mine:
            a = c["start"] + guess
            for r in refs:
                o = min(a + c["duration"], ref_start(r) + r["duration"]) - max(a, ref_start(r))
                if o > 5:
                    pairs.append((o, r, c))
        found = []
        for _, r, c in sorted(pairs, key=lambda p: -p[0])[:20]:
            lag = c["start"] + guess - ref_start(r)
            m = match(full_sound(r["path"]), full_sound(c["path"]), lag - window, lag + window)
            if m and m[1] >= 2.5:
                found.append((ref_start(r) + m[0] - c["start"], m[1]))
        for off, ratio in found:
            agree = [o for o, _ in found if abs(o - off) <= 1]
            if ratio >= 3.5 or len(agree) >= 2:
                best = float(np.median(agree))
                log(f"  {label}: {best:+.2f}s, {len(agree)} clip(s) agree by sound")
                return best, ratio, label
    return None


def _by_hours(refs, mine, ref_start, log) -> tuple[float, float] | None:
    """Clocks hours apart are nearly always a time-zone mix-up: exactly whole hours (give or take
    the clocks' own error). Try 0, +-1 h, +-2 h... by sound, narrowly."""
    r = _try_offsets([(k * 3600.0, f"whole hours ({k:+d} h)") for k in sorted(range(-14, 15), key=abs)],
                     refs, mine, ref_start, log)
    if not r:
        log("  whole hours: no exact hour lines up by sound")
    return r[:2] if r else None


# ---------------------------------------------------------------- clock history

def roots() -> list[str]:
    try:
        return json.loads((store.CACHE.parent / "roots.json").read_text())
    except (OSError, ValueError):
        return []


def history(search=None) -> list[dict]:
    """Every synced shoot's camera clocks, from the sync files beside the footage (so every Mac sees
    the same history): [{"shoot", "date" (epoch, middle of the shoot), "cameras": {camera: offset},
    "exact": [cameras confirmed by sound or an anchor]}]."""
    out = []
    for root in search or roots():
        for dirpath, dirnames, files in naswalk.walk(root):
            dirnames[:] = [d for d in dirnames if not store.skip_dir(d)]
            if dirpath.count(os.sep) - root.rstrip(os.sep).count(os.sep) >= 2:
                dirnames[:] = []  # shoots sit one or two levels down; don't walk every camera folder
            if SYNC_NAME not in files:
                continue
            st = read(Path(dirpath))
            starts = sorted(v["start"] for v in st.get("clips", {}).values())
            if not st.get("cameras") or not starts:
                continue
            exact = {st.get("reference")} | {a.get("b_camera") for a in st.get("anchors", [])}
            out.append({"shoot": dirpath, "date": starts[len(starts) // 2], "cameras": st["cameras"],
                        "exact": sorted(x for x in exact if x)})
    return out


def known_gaps(target: str, synced: dict, when: float, search=None) -> list[tuple[float, str]]:
    """Offsets to try for `target` here, from other shoots where it and a camera synced here were
    both synced; nearest in time first. synced: {camera: its offset in this shoot}."""
    cands = []
    for h in history(search):
        if target not in h["cameras"] or h["date"] == when:
            continue
        for cam, here in synced.items():
            if cam != target and cam in h["cameras"] and not cam.startswith("? ") and not target.startswith("? "):
                gap = h["cameras"][target] - h["cameras"][cam]
                days = abs(h["date"] - when) / 86400
                cands.append((days, here + gap, f"known gap {target} vs {cam}: {gap:+.2f}s "
                                                 f"({Path(h['shoot']).name}, {days:.0f} days away)"))
    out, seen = [], []
    for days, off, label in sorted(cands):
        if all(abs(off - o) > 2 for o in seen):
            seen.append(off)
            out.append((off, label))
    return out[:6]


def _by_sound(refs, mine, ref_start, log) -> tuple[float, float] | None:
    """Clock offset of `mine` (seconds to add to its clock), from the whole day's sound."""
    r0, rd = _day(refs, ref_start, log)
    m0, md = _day(mine, lambda c: c["start"], log)
    n = 1 << int(np.ceil(np.log2(len(rd) + len(md))))
    cc = np.fft.irfft(np.fft.rfft(rd, n) * np.conj(np.fft.rfft(md, n)), n)
    lags = np.r_[np.arange(0, len(rd)), np.arange(-len(md) + 1, 0)]
    vals = np.r_[cc[:len(rd)], cc[n - len(md) + 1:]]
    i = int(np.argmax(vals))
    best = vals[i]
    far = np.abs(lags - lags[i]) > 2 * COARSE
    second = vals[far].max() if far.any() else 0
    offset = r0 + lags[i] / COARSE - m0  # mine's clock + offset = shared time
    ratio = best / second if second > 0 else 99
    log(f"  sound: offset {offset:+.1f}s, {ratio:.1f}x better than any other")
    return (offset, ratio) if ratio >= 1.6 else None


def _vectors(shoot: Path, clips: list[dict]) -> dict:
    """Picture fingerprints of every frame: rel -> (times, vectors)."""
    out = {}
    for db_path in sorted(p for p in shoot.rglob(store.DB_NAME) if not store.is_proxy(p.relative_to(shoot))):
        local = store.pull(db_path.parent)
        if not local:
            continue
        db = sqlite3.connect(f"file:{local}?mode=ro", uri=True)
        vecs = store.get_vectors(db, "picture")
        for cid, file in db.execute("SELECT id, file FROM clips"):
            rel = str((db_path.parent / file).relative_to(shoot))
            if cid in vecs:
                ts = [t for (t,) in db.execute("SELECT t FROM frames WHERE clip_id=? ORDER BY idx", (cid,))]
                v = vecs[cid][1]
                if len(ts) == len(v):
                    out[rel] = (np.asarray(ts), v / (np.linalg.norm(v, axis=1, keepdims=True) + 1e-9))
        db.close()
    return out


def _by_picture(shoot, refs, mine, ref_start, log) -> tuple[float, float] | None:
    """Clock offset from moments that look nearly the same on both cameras."""
    vec = _vectors(shoot, refs + mine)
    def stack(cs, start_of):
        ts, vs = [], []
        for c in cs:
            if c["rel"] in vec:
                t, v = vec[c["rel"]]
                ts.append(t + start_of(c))
                vs.append(v)
        return (np.concatenate(ts), np.concatenate(vs)) if ts else (np.zeros(0), np.zeros((0, 1)))
    rt, rv = stack(refs, ref_start)
    mt, mv = stack(mine, lambda c: c["start"])
    if not len(rt) or not len(mt):
        return None
    votes = {}
    for i in range(0, len(mv), 512):
        sim = mv[i:i + 512] @ rv.T
        for a, b in zip(*np.nonzero(sim >= 0.9)):
            d = round((rt[b] - mt[i + a]) / 10)  # 10 s bins
            votes[d] = votes.get(d, 0) + float(sim[a, b])
    if not votes:
        log("  pictures: no moment looks alike on both cameras")
        return None
    ranked = sorted(votes.items(), key=lambda kv: -kv[1])
    best = ranked[0]
    second = next((v for d, v in ranked[1:] if abs(d - best[0]) > 1), 0)
    ratio = best[1] / second if second else 99
    offset = best[0] * 10.0
    log(f"  pictures: offset {offset:+.0f}s ({best[1]:.1f} votes, {ratio:.1f}x the next)")
    return (offset, ratio) if best[1] >= 3 and ratio >= 1.8 else None


# Words that say how it was filmed or what's absent, not what's there.
FILLER = re.compile(r"^no\b|\bnone\b|\bshot\b|\bstatic\b|^(pov|wide|medium|close-up|closeup|selfie|talking head|"
                    r"outdoor|outdoors|indoor|daytime|daylight|sunny|day|motion blur|camera|video)$")


def _captions(shoot: Path, clips: list[dict]) -> dict:
    """Description words of every clip with when they apply: rel -> [(t0, t1, {words})]."""
    out = {}
    for db_path in sorted(p for p in shoot.rglob(store.DB_NAME) if not store.is_proxy(p.relative_to(shoot))):
        local = store.pull(db_path.parent)
        if not local:
            continue
        db = sqlite3.connect(f"file:{local}?mode=ro", uri=True)
        try:
            rows = db.execute("SELECT c.file, k.data FROM captions k JOIN clips c ON c.id = k.clip_id").fetchall()
        except sqlite3.OperationalError:
            rows = []
        for file, data in rows:
            d = json.loads(data)
            words = {w.strip().lower() for w in d.get("keywords", []) + d.get("actions", []) if isinstance(w, str)}
            words = {w for w in words if w and not FILLER.search(w)}
            rel = str((db_path.parent / file).relative_to(shoot))
            out.setdefault(rel, []).append((float(d.get("t0", 0)), float(d.get("t1", 0)), words))
        db.close()
    return out


def _by_keywords(shoot, refs, mine, ref_start, log) -> tuple[float, float] | None:
    """Clock offset from rare things both cameras describe (a statue, a beach, a bus): works from
    any angle, since it compares what's there, not how it looks."""
    caps = _captions(shoot, refs + mine)
    def moments(cs, start_of):
        per_word, clips_with = {}, {}
        for c in cs:
            for t0, t1, words in caps.get(c["rel"], []):
                for w in words:
                    per_word.setdefault(w, []).append(start_of(c) + (t0 + t1) / 2)
                    clips_with.setdefault(w, set()).add(c["rel"])
        return per_word, clips_with
    rw, rc = moments(refs, ref_start)
    mw, mc = moments(mine, lambda c: c["start"])
    rare = [w for w in set(rw) & set(mw) if len(rc[w]) <= 3 and len(mc[w]) <= 3]
    votes = {}
    for w in rare:
        weight = 1.0 / (len(rw[w]) * len(mw[w]))
        for a in rw[w]:
            for b in mw[w]:
                d = round((a - b) / 30)  # 30 s bins: a description covers a stretch, not an instant
                votes[d] = votes.get(d, 0) + weight
    if not votes:
        log("  keywords: no rare word described on both cameras")
        return None
    # A gap smeared over two bins still counts as one.
    smooth = {d: votes.get(d, 0) + 0.5 * (votes.get(d - 1, 0) + votes.get(d + 1, 0)) for d in votes}
    ranked = sorted(smooth.items(), key=lambda kv: -kv[1])
    best = ranked[0]
    second = next((v for d, v in ranked[1:] if abs(d - best[0]) > 2), 0)
    ratio = best[1] / second if second else 99
    agree = sorted({w for w in rare for a in rw[w] for b in mw[w] if abs(round((a - b) / 30) - best[0]) <= 1})
    log(f"  keywords: offset {best[0] * 30:+.0f}s from {len(agree)} shared rare words ({', '.join(agree[:8])}), "
        f"{ratio:.1f}x the next")
    return (best[0] * 30.0, ratio) if len(agree) >= 3 and ratio >= 1.5 else None


def suggestions(refs, mine, ref_start, n=6) -> list[dict]:
    """Pairs recorded close together by their clocks (allowing a whole-hour time zone mix-up)."""
    def overlap(shift):
        tot = 0.0
        for c in mine:
            a, b = c["start"] + shift, c["start"] + shift + c["duration"]
            for r in refs:
                tot += max(0.0, min(b, ref_start(r) + r["duration"]) - max(a, ref_start(r)))
        return tot
    shift = max((h * 3600.0 for h in range(-14, 15)), key=lambda s: (overlap(s), -abs(s)))
    pairs = []
    for c in mine:
        a = c["start"] + shift
        r = min(refs, key=lambda r: abs(ref_start(r) - a))
        pairs.append({"a": r["rel"], "b": c["rel"], "apart": abs(ref_start(r) - a), "shift_hours": shift / 3600})
    pairs.sort(key=lambda p: p["apart"])
    return pairs[:n]


def main_stretch(clips: list[dict], start_of) -> list[dict]:
    """The biggest run of clips without a 2-hour break (a folder can hold another day's clip)."""
    runs, cur, end = [], [], None
    for c in sorted(clips, key=start_of):
        if end is not None and start_of(c) - end > 7200:
            runs.append(cur)
            cur = []
        cur.append(c)
        end = max(end or 0, start_of(c) + c["duration"])
    runs.append(cur)
    return max(runs, key=len)


def auto(shoot: Path, track: str, log=print) -> dict:
    """Sync one camera to the shoot's reference by itself: sound, then pictures. On failure,
    pairs of clips to line up by hand."""
    clips = shoot_clips(shoot)
    ref, placed = _placed(shoot, clips)
    if ref is None:  # nothing synced yet: a phone leads (network time), else the busiest camera
        counts = {}
        for c in clips:
            counts[camera_of(c)] = counts.get(camera_of(c), 0) + 1
        ref = max((k for k in counts if k != track),
                  key=lambda k: ("iphone" in k.lower() or "pixel" in k.lower(), counts[k]), default=None)
    if ref is None:
        return {"ok": False, "message": "Only one camera in this shoot."}
    ref_start = lambda c: placed.get(c["rel"], c["start"])
    refs = main_stretch([c for c in clips if camera_of(c) == ref], ref_start)
    mine = main_stretch([c for c in clips if camera_of(c) == track], lambda c: c["start"])
    log(f"{shoot.name}: syncing {track} ({len(mine)} clips) to {ref} ({len(refs)} clips)")
    # Every camera already synced can confirm (a 360 next to you hears what the phone hears).
    synced = main_stretch([c for c in clips if c["rel"] in placed and camera_of(c) != track], ref_start) if placed else refs
    # Gaps measured on other shoots first (nearest in time): a camera pair's clocks usually stay put.
    here = dict(read(shoot).get("cameras", {})) or {ref: 0.0}
    when = sorted(ref_start(c) for c in synced)[len(synced) // 2] if synced else 0
    prior = _try_offsets(known_gaps(track, here, when), synced, mine, ref_start, log, window=30)
    found = (prior[:2] if prior else None) or _by_hours(synced, mine, ref_start, log) or _by_sound(refs, mine, ref_start, log)
    rough = False
    if not found:
        # Rough (within a minute or two): sound pins it down after, if any clips overlap.
        found = _by_picture(shoot, refs, mine, ref_start, log) or _by_keywords(shoot, refs, mine, ref_start, log)
        rough = True
    if not found:
        return {"ok": False, "suggestions": suggestions(refs, mine, ref_start),
                "message": f"Couldn't find where {track} and {ref} overlap, by sound or by picture. "
                           "They may not have been recording at the same time; line up two clips by hand."}
    offset, _ = found
    # The pair that overlaps most under that offset becomes the anchor; sync() then places
    # (and refines by sound) every clip of the camera.
    best = None
    for c in mine:
        a = c["start"] + offset
        for r in refs:
            o = min(a + c["duration"], ref_start(r) + r["duration"]) - max(a, ref_start(r))
            if o > 0 and (best is None or o > best[0]):
                best = (o, r, c, max(a, ref_start(r)))
    if not best:
        return {"ok": False, "suggestions": suggestions(refs, mine, ref_start),
                "message": "Found an offset, but no two clips overlap under it."}
    _, r, c, at = best
    sync(shoot, r["rel"], at - r["start"], c["rel"], at - (c["start"] + offset), log, search=300 if rough else SEARCH)
    return {"ok": True, "message": f"{track} synced to {ref}.", "offset": offset}


if __name__ == "__main__" and sys.argv[1:2] == ["--auto"]:
    print(json.dumps(auto(Path(sys.argv[2]), sys.argv[3]), indent=1))
elif __name__ == "__main__":
    shoot, a, ta, b, tb = sys.argv[1:6]
    r = sync(Path(shoot), a, float(ta), b, float(tb))
    counts = {}
    for v in r["clips"].values():
        counts[v["how"]] = counts.get(v["how"], 0) + 1
    print(json.dumps({"cameras": r["cameras"], "placed": counts}, indent=1))
