"""Cut a montage of library clips to a song, locally: music map -> cut points -> shots -> Resolve.

1. music_map(song): beats (librosa), which beat is the bar's "one" (the kick lands there; the
   snare's backbeat is louder and fooled a plain loudness guess), per-bar loudness and drums,
   off-beat accents, sections (4-bar blocks: quiet / mid / loud), builds (the block before a jump
   up), dips (a bar that drops out inside a section) and where the music ends.
2. cut_points(map): where shots change, by section: quiet = long shots cut on the accents; mid =
   2 bars then 1; loud = 1 bar with half-bar pairs on the strongest bars; builds speed up to a cut
   on every beat; a dip is held and cut where the music comes back; the end is one long shot.
3. cast(slots, clips): which part of which clip fills each slot, using vf.shots (good parts and
   their character): calm shots where the music is calm, action where it's busy, long shots for
   long holds, never two from the same outing in a row, and match cuts (same direction of
   motion, similar picture) where they fit.
4. to_resolve(plan, song): the timeline in DaVinci Resolve, with each camera's LUT and the clip
   sound levelled under the music.
"""
import json
import os
import random
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

import numpy as np

from . import luts, shots, store

# ---------------------------------------------------------------- 1. music

def music_map(song: str) -> dict:
    import librosa
    y, sr = librosa.load(song, sr=22050, mono=True)
    hop = 256
    tempo, beats = librosa.beat.beat_track(y=y, sr=sr, units="time")
    ibi = float(np.median(np.diff(beats)))
    _, perc = librosa.effects.hpss(y)
    S = np.abs(librosa.stft(perc, hop_length=hop))
    f = librosa.fft_frequencies(sr=sr)

    def band(lo, hi):
        b = np.log1p(S[(f >= lo) & (f < hi)] * 10)
        return np.concatenate([[0], np.maximum(0, np.diff(b, axis=1)).sum(0)])
    kick, snare = band(30, 150), band(150, 4000)
    onset = librosa.onset.onset_strength(y=y, sr=sr, hop_length=hop)
    t = librosa.frames_to_time(np.arange(len(onset)), sr=sr, hop_length=hop)
    rms = librosa.feature.rms(y=y, hop_length=hop)[0][:len(t)]

    def at(env, times, w=0.05):
        env = env[:len(t)]
        return np.array([env[np.searchsorted(t, x - w):np.searchsorted(t, x + w)].max(initial=0) for x in times])

    # Where the music ends: last moment louder than 2% of the loud parts.
    loud = np.percentile(rms, 90)
    end = float(t[np.nonzero(rms > loud * 0.02)[0][-1]]) if (rms > loud * 0.02).any() else float(t[-1])
    # Beat grid across the whole song (the tracker can stop early in a fade).
    grid = list(beats)
    while grid[-1] + ibi < end:
        grid.append(grid[-1] + ibi)
    while grid[0] - ibi > 0:
        grid.insert(0, grid[0] - ibi)
    grid = np.array(grid)
    k_at = at(kick, grid)
    # The "one": the phase whose beats have the most kick.
    phase = int(np.argmax([k_at[p::4].mean() for p in range(4)]))
    first = grid[phase]
    nbars = int((end - first) / (4 * ibi)) + 1
    bar_t = [first + b * 4 * ibi for b in range(nbars)]

    def span(b):
        return (t >= bar_t[b]) & (t < bar_t[b] + 4 * ibi)
    bars = []
    # Onset strength on every half beat, normalised by the strong ones.
    half = np.arange(first - 0.5 * ibi, end, ibi / 2)
    hs = at(onset, half)
    hs = hs / max(np.percentile(hs, 95), 1e-6)
    for b in range(nbars):
        m = span(b)
        if not m.any():
            break
        # Off-beat accents: a hit half a beat off the grid, as strong as the strong hits and
        # stronger than the beats on either side (a syncopation, not just a busy hi-hat).
        acc = []
        for h in range(4):
            x = bar_t[b] + (h + 0.5) * ibi
            j = int(round((x - half[0]) / (ibi / 2)))
            if 0 < j < len(hs) - 1 and hs[j] > 0.9 and hs[j] > max(hs[j - 1], hs[j + 1]):
                acc.append(round(float(x), 3))
        bars.append({"t": round(float(bar_t[b]), 3), "rms": float(rms[m].mean()),
                     "kick": float(at(kick, [bar_t[b] + i * ibi for i in range(4)]).mean()),
                     "snare": float(at(snare, [bar_t[b] + i * ibi for i in range(4)]).mean()),
                     "accents": acc})
    r = np.array([x["rms"] for x in bars])
    r_n = r / np.percentile(r, 90)
    kk = np.array([x["kick"] for x in bars]); kk = kk / np.percentile(kk, 90)
    for b, x in enumerate(bars):
        x["level"] = round(float(r_n[b]), 3)
        x["kick"] = round(float(kk[b]), 3)
        x.pop("rms")
        x.pop("snare")
    # Sections: 4-bar phrases by loudness. Phrases start where the loudness changes most (a
    # silent bar before the music would otherwise shift every phrase by one bar).
    def cls(e):
        return "quiet" if e < 0.5 else ("loud" if e > 0.85 else "mid")
    jump = np.abs(np.diff(r_n, prepend=r_n[0]))
    off = int(np.argmax([jump[o::4].sum() for o in range(4)]))
    blocks = [{"bar": 0, "level": round(float(np.mean(r_n[0:off])), 3), "kind": cls(float(np.mean(r_n[0:off])))}] if off else []
    for s in range(off, len(bars), 4):
        e = float(np.mean(r_n[s:s + 4]))
        blocks.append({"bar": s, "level": round(e, 3), "kind": cls(e)})
    for i, bl in enumerate(blocks):
        nxt = blocks[i + 1] if i + 1 < len(blocks) else None
        # A build: the block right before the music jumps up a level.
        order = {"quiet": 0, "mid": 1, "loud": 2}
        if nxt and nxt["level"] - bl["level"] > 0.12 and order[nxt["kind"]] >= order[bl["kind"]]:
            bl["build"] = True
    # Dips: a bar much quieter than the bars around it, inside louder music.
    for b in range(1, len(bars) - 1):
        around = (r_n[b - 1] + r_n[b + 1]) / 2
        bars[b]["dip"] = bool(r_n[b] < 0.6 * around and around > 0.6)
    return {"song": song, "tempo": round(60 / ibi, 2), "beat": round(ibi, 5), "phase": phase,
            "end": round(end, 3), "duration": round(len(y) / sr, 3), "bars": bars, "blocks": blocks}


# ---------------------------------------------------------------- 2. cut points

def cut_points(m: dict, min_gap=0.33) -> list:
    """[(time, section kind, pace 0-1)] of each shot's start, the last one ending at m["end"]."""
    ibi, bars = m["beat"], m["bars"]
    bt = lambda b: bars[0]["t"] + b * 4 * ibi  # bar number (fractions ok) -> time
    cuts = [(0.0, "intro", 0.1)]
    blocks = m["blocks"]
    last_loud = max((bl["bar"] + 4 for bl in blocks if bl["kind"] != "quiet"), default=len(bars))
    for i, bl in enumerate(blocks):
        b1 = blocks[i + 1]["bar"] if i + 1 < len(blocks) else len(bars)
        b0 = bl["bar"]
        if b0 >= last_loud:  # the fade: one long last shot
            cuts.append((bt(b0), "outro", 0.05))
            break
        k = bl["kind"]
        if bl["level"] < 0.08:  # silence before the music: part of the first shot
            continue
        nxt = blocks[i + 1] if i + 1 < len(blocks) else None
        has_dip = any(bars[b].get("dip") for b in range(b0, b1))
        # Only the last phrase of a rise gets the speed-up; a stop (dip) is its own build.
        if bl.get("build") and not (nxt and nxt.get("build")) and not has_dip:
            n = b1 - b0
            hard = k != "quiet" or (nxt and nxt["kind"] != "quiet" and nxt["level"] - bl["level"] > 0.3)
            step = 2 if k == "quiet" else 1
            head = [x for x in np.arange(0, max(0, n - 2), step)]
            tail = [n - 2, n - 1.5, n - 1, n - 0.75, n - 0.5, n - 0.25] if hard else [n - 2, n - 1, n - 0.5]
            pts = [p for p in head + tail if 0 <= p < n]
            pts = sorted(set(pts))
            pace = np.linspace(0.35, 1.0 if hard else 0.6, len(pts))
            cuts += [(bt(b0 + p), "build", float(pc)) for p, pc in zip(pts, pace)]
            continue
        if k == "quiet":
            # Long shots, cut on the bar line and on the off-beat accents (at least 2.5 s apart).
            cands = [(bt(b0), 1.0)] + [(a, 0.9) for b in range(b0, b1) for a in bars[b]["accents"]] \
                    + [(bt(b), 0.5) for b in range(b0 + 1, b1)]
            mine = [bt(b0)]
            for tt, _ in sorted(cands[1:], key=lambda c: -c[1]):
                if all(abs(tt - x) >= 2.5 for x in mine) and tt < bt(b1) - 2.0:
                    mine.append(tt)
            cuts += [(tt, "quiet", 0.1) for tt in sorted(mine)]
            continue
        step_bars = 2 if k == "mid" else 1
        b = b0
        while b < b1:
            bar = bars[int(b)] if int(b) < len(bars) else bars[-1]
            if bar.get("dip"):
                cuts.append((bt(b), "dip", 0.2))  # hold through, cut on the way back
                b += 1
                continue
            pace = 0.45 if k == "mid" else 0.75
            cuts.append((bt(b), k, pace))
            strong = bar["kick"] > 1.25 or bar["accents"]
            rel = int(b - b0)
            if k == "loud" and i % 2 == 1 and rel == 0 and b + 2 <= b1:  # every other phrase opens on a 2-bar shot
                b += 2
                continue
            if k == "loud" and (strong or rel % 4 == 3):  # half-bar pairs on strong bars and phrase ends
                cuts.append((bt(b + 0.5), k, 0.9))
            if k == "mid" and step_bars == 2 and bars[min(int(b) + 1, len(bars) - 1)]["kick"] > 1.1:
                cuts.append((bt(b + 1), k, 0.55))
            # accents inside mid sections get a cut too
            for a in bar["accents"]:
                if k == "mid":
                    cuts.append((a, k, 0.6))
            b += step_bars if not (k == "mid" and b + 2 >= b1) else 1
    cuts.sort()
    out = []
    for c in cuts:  # drop cuts too close to the previous one
        if not out or c[0] - out[-1][0] >= min_gap:
            out.append(c)
    return out


def slots(m: dict, fps=24, last_shot=6.0) -> list:
    """Shots in timeline frames from 0. The last one is a long shot (at least `last_shot` s)
    starting on a bar line, held through the fade."""
    pts = cut_points(m)
    end = min(m["duration"], m["end"] + 1.5)
    bar_lines = [b["t"] for b in m["bars"] if b["t"] <= end - last_shot]
    last = max(bar_lines) if bar_lines else pts[-1][0]
    pts = [p for p in pts if p[0] < last] + [(last, "outro", 0.05)]
    frames = [round(p[0] * fps) for p in pts] + [round(end * fps)]
    return [{"a": frames[i], "b": frames[i + 1], "sec": pts[i][1], "pace": pts[i][2]} for i in range(len(pts))]


# ---------------------------------------------------------------- 3. casting

def focus_windows(times, before=2.5, after=3.5) -> list:
    """Merged [(a, b)] around the moments someone is seen (faces are checked every ~2 s)."""
    out = []
    for t in sorted(times):
        a, b = t - before, t + after
        if out and a <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def clip_entries(paths, focus=None) -> list:
    """Every good part of every clip, with its character (vf.shots must have run on them).
    focus={path: [times]}: only the parts around those moments (a person's montage)."""
    out = []
    for p in paths:
        d = shots.get(p)
        if not d or "segments" not in d:
            continue
        wins = focus_windows(focus[p]) if focus and p in focus else None
        for s in d["segments"]:
            parts = [(s["a"], s["b"])] if wins is None else \
                [(max(s["a"], a), min(s["b"], b)) for a, b in wins if min(s["b"], b) - max(s["a"], a) >= 0.8]
            for a, b in parts:
                out.append({"path": str(p), **s, "a": round(a, 2), "b": round(b, 2), "len": b - a,
                            "folder": str(Path(p).parent)})
    return out


def filmed_sideways(path) -> bool:
    """Camera turned on its side (a vertical video without a rotation tag): the faces in it have
    their eyes one above the other. Rotating it back would need a ~3x zoom to fill the frame."""
    p = Path(path)
    local = store.pull(p.parent)
    if not local:
        return False
    db = store.connect(local)
    try:
        r = db.execute("SELECT id FROM clips WHERE file=?", (p.name,)).fetchone()
        if not r or not db.execute("SELECT name FROM sqlite_master WHERE name='faces'").fetchone():
            return False
        ang = []
        for (kps,) in db.execute("SELECT kps FROM faces WHERE clip_id=?", (r[0],)):
            k = json.loads(kps)
            dx, dy = (k[2] - k[0]) * 16, (k[3] - k[1]) * 9  # eye line, in a 16:9 frame
            if abs(dx) + abs(dy) > 0.05:
                ang.append(np.degrees(np.arctan2(dy, dx)))
        return len(ang) >= 2 and float(np.mean(np.abs(np.abs(ang) - 90) < 35)) >= 0.65
    finally:
        db.close()


def picture_vectors(paths) -> dict:
    """{path: (times, unit vectors)} from the index (SigLIP 2, every ~10 s), for match cuts."""
    out = {}
    for folder in {str(Path(p).parent) for p in paths}:
        local = store.pull(Path(folder))
        if not local:
            continue
        db = store.connect(local)
        rows = {f: cid for cid, f in db.execute("SELECT id, file FROM clips")}
        for p in paths:
            if str(Path(p).parent) != folder or Path(p).name not in rows:
                continue
            cid = rows[Path(p).name]
            v = db.execute("SELECT dim, data FROM vectors WHERE clip_id=? AND kind='picture'", (cid,)).fetchone()
            ts = [t for (t,) in db.execute("SELECT t FROM frames WHERE clip_id=? ORDER BY idx", (cid,))]
            if v and ts:
                M = np.frombuffer(v[1], np.float16).astype(np.float32).reshape(-1, v[0])[:len(ts)]
                M /= np.linalg.norm(M, axis=1, keepdims=True) + 1e-6
                out[p] = (np.array(ts[:len(M)]), M)
        db.close()
    return out


def _vec(vecs, path, t):
    if path not in vecs:
        return None
    ts, M = vecs[path]
    return M[int(np.argmin(np.abs(ts - t)))]


SAME_PICTURE = 0.95  # picture-vector likeness of two shots of the same moment


def cast(sl: list, entries: list, fps=24, seed=0, vecs=None, opener=None, closer=None) -> list:
    """Choose a clip part for every slot. Greedy in time order with a score. Each clip is used
    once (again only when nothing else fits, from a part at least 8 s away), and never a picture
    that's nearly the same as one already used (exported copies of the same footage)."""
    rnd = random.Random(seed)
    used = {}  # path -> list of (in, out) already used
    used_vecs = []
    plan = []
    vecs = vecs or {}
    # Hiking pictures all look alike to the picture model: a likeness only counts when it's
    # rarer than 1 pair in 50 of this footage.
    allv = [M for _, M in vecs.values()]
    if len(allv) > 1:
        A = np.vstack(allv)
        idx = np.random.default_rng(seed).integers(0, len(A), (4000, 2))
        rare = float(np.percentile((A[idx[:, 0]] * A[idx[:, 1]]).sum(1), 98))
    else:
        rare = 1.0

    def fits(e, d):
        return e["len"] >= d + 0.1

    def place(e, d, pace):
        # where inside the good part: calm shots from the middle, busy ones where they're busiest
        a = e["a"] + max(0.0, (e["len"] - d) * (0.5 if pace < 0.4 else 0.35))
        return round(a, 3)

    for i, s in enumerate(sl):
        d = (s["b"] - s["a"]) / fps
        forced = opener if i == 0 else closer if i == len(sl) - 1 else None
        recent = {p["folder"] for p in plan[-3:]}
        prev = plan[-1] if plan else None
        best, best_score = None, -1e9
        pool = [e for e in entries if fits(e, d)] if not forced else [e for e in entries if forced in e["path"] and fits(e, d)]
        fresh = [e for e in pool if e["path"] not in used]
        pool = fresh if fresh and not forced else pool
        for e in pool:
            if not forced and (e["folder"] in recent or any(x and x in e["path"] for x in (opener, closer))):
                continue
            a = place(e, d, s["pace"])
            if any(abs(a - x) < 8 for x in used.get(e["path"], [])):
                continue
            v = _vec(vecs, e["path"], a + d / 2)
            if v is not None and used_vecs and float(np.max(np.array(used_vecs) @ v)) > SAME_PICTURE:
                continue
            # pace: calm music wants calm shots, busy music wants energy
            want = s["pace"]
            score = -abs(e["energy"] - want) * 2.0
            if want < 0.3:
                score += e["calm"] * 1.5 + (0.6 if e["kind"] == "still" else 0)
            if want > 0.7:
                score += 0.5 if e["kind"] == "action" else 0
            score += 0.4 * min(1.0, e["sharp"])
            score -= 0.3 * min(1.0, e["shake"] / 0.12)
            # don't spend long good parts on tiny slots
            if d < 1.0 and e["len"] > 20:
                score -= 0.3
            # match cuts: motion continuing in the same direction, or a similar picture
            mc, pic = 0.0, 0.0
            chain = len(plan) >= 2 and plan[-1]["flow"] and plan[-2]["flow"]
            if prev:
                if prev["pan"] > 0.1 and e["pan"] > 0.1 and not chain:
                    diff = abs((e["dir"] - prev["dir"] + 180) % 360 - 180)
                    mc += 0.6 * max(0.0, 1 - diff / 30) * min(1.0, min(prev["pan"], e["pan"]) / 0.1)
                va, vb = _vec(vecs, prev["path"], prev["in"] + prev["dur"]), _vec(vecs, e["path"], a)
                if va is not None and vb is not None and prev["folder"] != e["folder"]:
                    sim = float(va @ vb)
                    pic = 1.5 * max(0.0, (sim - rare) / max(1e-3, 1 - rare))
            score += mc + pic
            score += rnd.random() * 0.5  # mix it up
            if score > best_score:
                best, best_score, best_mc, best_pic = e, score, mc, pic
        if not best:
            raise RuntimeError(f"no clip part long enough for slot {i} ({d:.1f}s)")
        a = place(best, d, s["pace"])
        used.setdefault(best["path"], []).append(a)
        v = _vec(vecs, best["path"], a + d / 2)
        if v is not None:
            used_vecs.append(v)
        plan.append({"path": best["path"], "folder": best["folder"], "in": a, "dur": d, "rec_a": s["a"],
                     "rec_b": s["b"], "sec": s["sec"], "pace": s["pace"], "kind": best["kind"],
                     "energy": best["energy"], "pan": best["pan"], "dir": best["dir"],
                     "flow": best_mc > 0.3, "match": round(best_pic, 2)})
    return plan


# ---------------------------------------------------------------- 4. Resolve

RESOLVE_LUTS = Path("/Library/Application Support/Blackmagic Design/DaVinci Resolve/LUT/VideoFinder")


def resolve():
    sys.path.append("/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer/Scripting/Modules")
    import DaVinciResolveScript as dvr
    r = dvr.scriptapp("Resolve")
    if not r:
        raise RuntimeError("DaVinci Resolve isn't running (or external scripting is off)")
    return r


def add_to_bin(paths, bin_path="Video Finder") -> int:
    """Import files into a media pool bin of the open Resolve project ("A/B": bin B inside bin A,
    made if missing). Files already in that bin are skipped. Returns how many were added."""
    import unicodedata
    nfc = lambda s: unicodedata.normalize("NFC", s)
    p = resolve().GetProjectManager().GetCurrentProject()
    if not p:
        raise RuntimeError("No project is open in DaVinci Resolve")
    mp = p.GetMediaPool()
    folder = mp.GetRootFolder()
    for name in [n.strip() for n in bin_path.split("/") if n.strip()]:
        folder = next((f for f in folder.GetSubFolderList() if f.GetName() == name), None) \
            or mp.AddSubFolder(folder, name)
        if not folder:
            raise RuntimeError(f"Couldn't make the bin '{name}' in Resolve")
    have = {nfc(c.GetClipProperty("File Path") or "") for c in folder.GetClipList() or []}
    need = [str(x) for x in paths if nfc(str(x)) not in have]
    if not need:
        return 0
    mp.SetCurrentFolder(folder)
    return len(mp.ImportMedia(need) or [])


def install_luts():
    """Resolve only applies LUTs from its own folder: copy ours there (once)."""
    import shutil
    for src in luts.DIR.rglob("*.cube"):
        dst = RESOLVE_LUTS / src.relative_to(luts.DIR)
        if not dst.exists():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dst)


def clip_meta(path) -> tuple:
    path = Path(path)
    local = store.pull(path.parent)
    if not local:
        return None, None
    db = store.connect(local)
    r = db.execute("SELECT camera, gamma FROM clips WHERE file=?", (path.name,)).fetchone()
    db.close()
    return r or (None, None)


def mean_db(path, start=None, dur=None) -> float | None:
    from .extract import tools
    cmd = [tools()[0], "-nostats", "-hide_banner"] + (["-ss", str(start), "-t", str(max(dur, 0.5))] if start is not None else []) \
        + ["-i", str(path), "-vn", "-af", "volumedetect", "-f", "null", "-"]
    e = subprocess.run(cmd, capture_output=True, text=True).stderr
    m = re.search(r"mean_volume: ([-\d.]+)", e)
    return float(m.group(1)) if m else None


def to_resolve(plan, song, timeline=None, under_music=12.0, bin_name="Montage", log=print):
    """Put the plan on the named timeline's V1/A1 (the current one if no name), starting at its
    first frame. Clears V1/A1 first. A name that doesn't exist yet makes a new timeline with the
    song on A2."""
    import math
    from concurrent.futures import ThreadPoolExecutor
    r = resolve()
    p = r.GetProjectManager().GetCurrentProject()
    mp = p.GetMediaPool()
    t = p.GetCurrentTimeline()
    if timeline and (not t or t.GetName() != timeline):
        found = [p.GetTimelineByIndex(i) for i in range(1, p.GetTimelineCount() + 1)
                 if p.GetTimelineByIndex(i).GetName() == timeline]
        if found:
            t = found[0]
            p.SetCurrentTimeline(t)
        else:
            mp.SetCurrentFolder(mp.GetRootFolder())
            music = (mp.ImportMedia([song]) or [None])[0]
            t = mp.CreateEmptyTimeline(timeline)
            p.SetCurrentTimeline(t)
            while t.GetTrackCount("audio") < 2:
                t.AddTrack("audio", "stereo")
            if music:
                mp.AppendToTimeline([{"mediaPoolItem": music, "trackIndex": 2, "recordFrame": t.GetStartFrame()}])
            t.SetTrackName("audio", 2, "Music")
            log(f"Resolve: new timeline '{timeline}' with the song on A2")
    t0 = t.GetStartFrame()
    old = (t.GetItemListInTrack("video", 1) or []) + (t.GetItemListInTrack("audio", 1) or [])
    if old:
        t.DeleteClips(old, False)
    root = mp.GetRootFolder()
    folder = next((f for f in root.GetSubFolderList() if f.GetName() == bin_name), None) or mp.AddSubFolder(root, bin_name)
    mp.SetCurrentFolder(folder)
    import unicodedata
    nfc = lambda s: unicodedata.normalize("NFC", s)
    have = {nfc(c.GetClipProperty("File Path")): c for c in folder.GetClipList()}
    need = sorted({x["path"] for x in plan if nfc(x["path"]) not in have})
    for c in (mp.ImportMedia(need) if need else None) or []:
        have[nfc(c.GetClipProperty("File Path"))] = c
    infos = []
    for x in plan:
        mpi = have[nfc(x["path"])]
        fps = float(mpi.GetClipProperty("FPS"))
        s = round(x["in"] * fps)
        n = math.ceil((x["rec_b"] - x["rec_a"]) / 24 * fps)
        infos.append({"mediaPoolItem": mpi, "startFrame": s, "endFrame": s + n, "trackIndex": 1,
                      "recordFrame": t0 + x["rec_a"]})
    mp.AppendToTimeline(infos)
    v = t.GetItemListInTrack("video", 1) or []
    a = t.GetItemListInTrack("audio", 1) or []
    by = {t0 + x["rec_a"]: x for x in plan}
    # LUTs
    install_luts()
    p.RefreshLUTList()
    nl = 0
    for it in v:
        x = by.get(it.GetStart())
        if not x:
            continue
        lut = luts.for_frames(*clip_meta(x["path"]))
        if lut and it.GetNodeGraph().SetLUT(1, str(RESOLVE_LUTS / lut)):
            nl += 1
    # Clip sound: each part levelled to sit `under_music` dB below the song.
    music = mean_db(song, 0, 10 ** 6)
    with ThreadPoolExecutor(8) as pool:
        levels = list(pool.map(lambda x: mean_db(x["path"], x["in"], x["dur"]), plan))
    lv = {t0 + x["rec_a"]: l for x, l in zip(plan, levels)}
    for it in a:
        l = lv.get(it.GetStart())
        it.SetProperty("AudioVolume", -6.0 if l is None else round(max(-6.0, min(15.0, music - under_music - l)), 1))
    t.SetTrackName("video", 1, "Montage")
    t.SetTrackName("audio", 1, "Clip sound (levelled)")
    gaps = sum(1 for x, y in zip(v, v[1:]) if x.GetEnd() != y.GetStart())
    log(f"Resolve: {len(v)} shots on '{t.GetName()}', {nl} with a LUT, {gaps} gaps")
    return {"shots": len(v), "luts": nl, "gaps": gaps}


# ---------------------------------------------------------------- all of it

def make(song, paths, timeline=None, seed=0, opener=None, closer=None, focus=None, log=print) -> dict:
    import time
    times = {}
    t = time.time()
    m = music_map(song)
    times["music"] = time.time() - t
    sl = slots(m)
    t = time.time()
    wins = {p: (max(0.0, min(ts) - 8), max(ts) + 8) for p, ts in (focus or {}).items() if ts}
    missing = [p for p in paths if not shots.covers(shots.get(p), wins.get(p))]
    if missing:
        shots.run_paths(missing, log=log, windows=wins)
    times["shots"] = time.time() - t
    t = time.time()
    side = [p for p in paths if filmed_sideways(p)]
    if side:
        log(f"skipping {len(side)} clips filmed with the camera on its side")
    entries = clip_entries([p for p in paths if p not in side], focus)
    vecs = picture_vectors(paths)
    plan = cast(sl, entries, seed=seed, vecs=vecs, opener=opener, closer=closer)
    times["cast"] = time.time() - t
    t = time.time()
    res = to_resolve(plan, song, timeline, log=log)
    times["resolve"] = time.time() - t
    log("took " + ", ".join(f"{k} {v:.0f}s" for k, v in times.items()))
    return {"map": m, "plan": plan, "resolve": res, "times": times}


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(prog="vf.montage", description="Cut library clips to a song in DaVinci Resolve.")
    ap.add_argument("song")
    ap.add_argument("clips", help="text file with one clip path per line")
    ap.add_argument("--timeline", help="Resolve timeline name (default: the current one)")
    ap.add_argument("--seed", type=int, default=0, help="another seed = another mix of the same clips")
    ap.add_argument("--opener", help="part of the file name of the clip to open on")
    ap.add_argument("--closer", help="part of the file name of the clip to end on")
    ap.add_argument("--save", help="write the plan (JSON) here")
    ap.add_argument("--focus", help="JSON {clip path: [seconds a person is seen]}: only use those moments")
    a = ap.parse_args(argv)
    paths = [l.strip() for l in open(a.clips) if l.strip()]
    focus = json.load(open(a.focus)) if a.focus else None
    out = make(a.song, paths, a.timeline, a.seed, a.opener, a.closer, focus)
    if a.save:
        json.dump({k: out[k] for k in ("map", "plan", "times")}, open(a.save, "w"), indent=1)


if __name__ == "__main__":
    main(sys.argv[1:])
